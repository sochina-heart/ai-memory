"""仓库内 Semgrep 安全规则与 CI 门禁契约。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / ".semgrep" / "rules.yml"
SEMGREP = shutil.which("semgrep")


def _scan(target: Path) -> subprocess.CompletedProcess[str]:
    assert SEMGREP is not None
    return subprocess.run(
        [
            SEMGREP,
            "scan",
            "--config",
            str(RULES.relative_to(ROOT)),
            "--error",
            "--metrics=off",
            "--quiet",
            str(target),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_rules_file_declares_three_rules_and_patterns() -> None:
    text = RULES.read_text(encoding="utf-8")
    for rule in (
        "ai-memory-ssrf-urlopen",
        "ai-memory-dynamic-sql",
        "ai-memory-weak-hash",
    ):
        assert f"id: {rule}" in text
    assert "urllib.request.urlopen(...)" in text
    assert "urlopen(...)" in text
    assert "executescript(f" in text
    assert ".format(...)" in text
    assert "% ..." in text
    assert "hashlib.md5(" in text and "hashlib.sha1(" in text
    assert 'hashlib.new("md5"' in text and 'hashlib.new("sha1"' in text
    assert "usedforsecurity=False" in text
    assert "nosemgrep: ai-memory-ssrf-urlopen" in text
    assert "nosemgrep: ai-memory-dynamic-sql" in text
    assert "nosemgrep:" in text
    assert text.count("nosemgrep") >= 3


def test_rules_file_declares_regression_guards() -> None:
    text = RULES.read_text(encoding="utf-8")
    assert text.count("\n  - id: ") == 7
    for rule in (
        "ai-memory-ftps-no-context",
        "ai-memory-unverified-qdrant-client",
        "ai-memory-subprocess-shell",
        "ai-memory-unsafe-tar-extract",
    ):
        assert f"id: {rule}" in text
    for pattern in (
        "ftplib.FTP_TLS()",
        "QdrantClient(..., verify=False, ...)",
        "subprocess.run(..., shell=True, ...)",
        "os.system(...)",
        "$ARCHIVE.extractall(...)",
    ):
        assert pattern in text


def test_current_repository_scan_has_no_findings() -> None:
    if SEMGREP is None:
        pytest.skip("semgrep is not installed in this environment")
    result = _scan(ROOT / "app")
    assert result.returncode == 0, result.stdout + result.stderr
    for part in ("cli", "scripts", "guard_service.py"):
        target = ROOT / part
        result = _scan(target)
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(SEMGREP is None, reason="semgrep is not installed")
def test_new_violations_fail_the_gate_and_safe_exceptions_pass(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    bad = tmp_path / "app" / "bad.py"
    bad.write_text(
        "import hashlib\n"
        "import urllib.request\n"
        "\n"
        "def fetch(url):\n"
        "    return urllib.request.urlopen(url)\n"
        "\n"
        "def dynamic(conn, table):\n"
        '    conn.execute(f"SELECT * FROM {table}")\n'
        '    conn.execute("SELECT * FROM " + table)\n'
        "    conn.executescript(f'SELECT {table}')\n"
        "\n"
        "def weak(text):\n"
        "    return hashlib.md5(text).hexdigest(), hashlib.sha1(text).hexdigest()\n"
        "    return hashlib.new('md5', text).hexdigest()\n",
        encoding="utf-8",
    )
    failed = _scan(tmp_path)
    assert failed.returncode != 0
    output = failed.stdout + failed.stderr
    for rule in (
        "ai-memory-ssrf-urlopen",
        "ai-memory-dynamic-sql",
        "ai-memory-weak-hash",
    ):
        assert rule in output

    (tmp_path / "app" / "bad.py").unlink()
    good = tmp_path / "app" / "good.py"
    good.write_text(
        "import hashlib\n"
        "import urllib.request\n"
        "\n"
        "def fetch(request):\n"
        "    # nosemgrep: ai-memory-ssrf-urlopen\n"
        "    return urllib.request.urlopen(request)\n"
        "\n"
        "def fixed(conn):\n"
        "    return conn.execute('SELECT 1 WHERE id = ?', (1,))\n"
        "\n"
        "def digest(text):\n"
        "    return (\n"
        "        hashlib.md5(text.encode(), usedforsecurity=False).hexdigest(),\n"
        "        hashlib.sha1(text.encode(), usedforsecurity=False).hexdigest(),\n"
        "        hashlib.sha256(text.encode()).hexdigest(),\n"
        "    )\n",
        encoding="utf-8",
    )
    passed = _scan(tmp_path)
    assert passed.returncode == 0, passed.stdout + passed.stderr


@pytest.mark.skipif(SEMGREP is None, reason="semgrep is not installed")
def test_regression_guards_catch_unsafe_patterns(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    bad = tmp_path / "app" / "bad.py"
    bad.write_text(
        "import ftplib\n"
        "import subprocess\n"
        "import tarfile\n"
        "\n"
        "def ftp():\n"
        "    return ftplib.FTP_TLS()\n"
        "\n"
        "def client(QdrantClient):\n"
        "    return QdrantClient(verify=False)\n"
        "\n"
        "def run(command):\n"
        "    subprocess.run(command, shell=True)\n"
        "\n"
        "def extract(archive):\n"
        "    archive.extractall('/tmp')\n",
        encoding="utf-8",
    )
    failed = _scan(tmp_path)
    assert failed.returncode != 0
    output = failed.stdout + failed.stderr
    for rule in (
        "ai-memory-ftps-no-context",
        "ai-memory-unverified-qdrant-client",
        "ai-memory-subprocess-shell",
        "ai-memory-unsafe-tar-extract",
    ):
        assert rule in output

    bad.unlink()
    good = tmp_path / "app" / "good.py"
    good.write_text(
        "import ftplib\n"
        "import ssl\n"
        "import subprocess\n"
        "\n"
        "def ftp():\n"
        "    return ftplib.FTP_TLS(context=ssl.create_default_context())\n"
        "\n"
        "def client(QdrantClient):\n"
        "    return QdrantClient(verify=ssl.create_default_context())\n"
        "\n"
        "def run(command):\n"
        "    subprocess.run(['echo', command], check=False)\n"
        "\n"
        "def extract(archive):\n"
        "    for member in archive.getmembers():\n"
        "        assert member.name in {'neo4j.dump'}\n"
        "        archive.extractfile(member)\n",
        encoding="utf-8",
    )
    passed = _scan(tmp_path)
    assert passed.returncode == 0, passed.stdout + passed.stderr


def test_ci_runs_semgrep_between_format_and_pytest() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "Semgrep" in workflow
    assert "--config .semgrep/rules.yml --error --metrics=off" in workflow
    assert "app cli scripts guard_service.py" in workflow
    fmt = workflow.index("Ruff format")
    semgrep = workflow.index("name: Semgrep")
    pytest_step = workflow.index("- name: Pytest")
    assert fmt < semgrep < pytest_step


def test_legitimate_exceptions_keep_markers_and_explanations() -> None:
    runtime = (ROOT / "app" / "ai_memory_runtime.py").read_text(encoding="utf-8")
    assert "Exact-text payload fingerprint kept compatible" in runtime
    assert "# nosemgrep: ai-memory-weak-hash" in runtime

    background = (ROOT / "app" / "ai_memory_background.py").read_text(encoding="utf-8")
    assert "Exact-text payload fingerprint kept compatible" in background
    assert "# nosemgrep: ai-memory-weak-hash" in background

    store = (ROOT / "app" / "store.py").read_text(encoding="utf-8")
    assert "Exact-text payload fingerprint kept compatible" in store
    assert "# nosemgrep: ai-memory-weak-hash" in store

    cli = (ROOT / "cli" / "ai-memory.py").read_text(encoding="utf-8")
    assert "not a security primitive" in cli
    assert "# nosemgrep: ai-memory-weak-hash" in cli

    for relative in (
        "app/local_rerank.py",
        "app/metrics.py",
        "app/audit_webhook.py",
        "app/backup.py",
    ):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "# nosemgrep" in source, relative

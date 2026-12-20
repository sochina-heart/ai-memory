"""Optional local small-model provider for background LLM tasks.

Two providers share one interface:
- `openai`: any local OpenAI-compatible endpoint (vLLM, llama.cpp server, ...).
- `onnx`: an in-process causal-LM ONNX export (KV-cache loop) for 100-200 MB
  int8 models where a separate llama.cpp/Ollama service is unnecessary.

Routing is off by default. Background tasks opt in by task name, only a
configurable ratio of eligible calls goes to the small model, and failures
fall back to the primary model by default. This never changes the embedding
model or the retrieval default path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app import ai_memory_runtime as rt
from app import onnx_support

logger = logging.getLogger("ai-memory-mcp")

_MODEL_FILES = (
    "model_int8.onnx",
    "model_quantized.onnx",
    "model_q4f16.onnx",
    "model_q4.onnx",
    "model.onnx",
)
_TOKENIZER_FILE = "tokenizer.json"
_CONFIG_FILE = "config.json"
_TOKENIZER_CONFIG = "tokenizer_config.json"
_PAST_RE = re.compile(r"^past_key_values\.(\d+)\.(key|value)$")
_STOP_FALLBACK_IDS = frozenset({2})

_RUNNER = onnx_support.BoundedRunner("small llm")
_PROVIDER_LOCK = threading.Lock()
_PROVIDER: tuple[tuple[Any, ...], Any] | None = None


def model_ready(directory: str | Path) -> bool:
    return onnx_support.model_ready(
        directory, model_names=_MODEL_FILES, tokenizer_file=_TOKENIZER_FILE
    )


def _format_messages(
    messages: Sequence[dict[str, str]], chat_format: str, *, prefer_chatml: bool
) -> str:
    if chat_format == "plain" or (chat_format == "auto" and not prefer_chatml):
        parts: list[str] = []
        for message in messages:
            role = str(message.get("role") or "user")
            content = str(message.get("content") or "")
            if role == "system":
                parts.append(content)
            elif role == "user":
                parts.append(content)
            else:
                parts.append(content)
        return "\n\n".join(part for part in parts if part) + "\n"
    rendered: list[str] = []
    for message in messages:
        role = str(message.get("role") or "user")
        if role == "assistant":
            role = "assistant"
        content = str(message.get("content") or "")
        rendered.append(f"<|im_start|>{role}\n{content}<|im_end|>\n")
    rendered.append("<|im_start|>assistant\n")
    return "".join(rendered)


class OnnxCausalLLM:
    """Minimal single-sequence KV-cache decoder over an ONNX causal LM export."""

    def __init__(self, directory: Path) -> None:
        if not model_ready(directory):
            raise RuntimeError(
                f"local ONNX LLM directory must contain model_int8.onnx/model.onnx "
                f"and tokenizer.json: {directory}"
            )
        model_path = onnx_support.model_file(directory, _MODEL_FILES)
        if model_path is None:  # pragma: no cover - checked by model_ready
            raise RuntimeError(f"local ONNX LLM model missing in {directory}")
        try:
            config = json.loads((directory / _CONFIG_FILE).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            config = {}
        if not isinstance(config, dict):
            config = {}
        try:
            tokenizer_config = json.loads(
                (directory / _TOKENIZER_CONFIG).read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            tokenizer_config = {}
        if not isinstance(tokenizer_config, dict):
            tokenizer_config = {}
        self._config = config
        self._tokenizer_config = tokenizer_config
        self._onnx = onnx_support.open_session(model_path, threads=4)
        self._tokenizer = onnx_support.open_tokenizer(directory / _TOKENIZER_FILE)
        self.name = directory.name
        heads = int(config.get("num_attention_heads") or 0)
        hidden = int(config.get("hidden_size") or 0)
        self._kv_heads = max(1, int(config.get("num_key_value_heads") or heads or 1))
        self._head_dim = max(1, hidden // heads) if heads else 64
        self._past_inputs = sorted(
            name for name in self._onnx.input_names if _PAST_RE.match(name)
        )
        output_names = set(self._onnx.output_names)
        self._past_pairs: list[tuple[str, str]] = []
        for name in self._past_inputs:
            match = _PAST_RE.match(name)
            if match is None:
                continue
            index, kind = match.groups()
            out_name = f"present.{index}.{kind}"
            if out_name not in output_names:
                candidates = [
                    item
                    for item in self._onnx.output_names
                    if item.endswith(f".{index}.{kind}") or item.endswith(f"_{index}_{kind}")
                ]
                if not candidates:
                    raise RuntimeError(
                        f"ONNX LLM output for {name} not found (expected {out_name})"
                    )
                out_name = candidates[0]
            self._past_pairs.append((name, out_name))
        self._stop_ids = self._find_stop_ids()
        template = str(tokenizer_config.get("chat_template") or "")
        self._prefer_chatml = "<|im_start|>" in template or "<|im_start|>" in (
            str(tokenizer_config.get("bos_token") or "")
            + str(tokenizer_config.get("eos_token") or "")
        )
        self._context_limit = max(
            256, int(config.get("max_position_embeddings") or 2048)
        )

    def _find_stop_ids(self) -> frozenset[int]:
        found: set[int] = set(_STOP_FALLBACK_IDS)
        raw = self._config.get("eos_token_id")
        if isinstance(raw, int):
            found.add(raw)
        elif isinstance(raw, list):
            found.update(int(item) for item in raw if isinstance(item, int))
        for key in ("eos_token", "pad_token"):
            token = self._tokenizer_config.get(key)
            if isinstance(token, str) and token:
                token_id = self._tokenizer.token_to_id(token)
                if isinstance(token_id, int) and token_id >= 0:
                    found.add(token_id)
        return frozenset(found)

    def generate(
        self,
        messages: Sequence[dict[str, str]],
        *,
        max_tokens: int,
    ) -> str:
        text = _format_messages(
            messages,
            str(getattr(rt, "SMALL_LLM_CHAT_FORMAT", "auto")),
            prefer_chatml=self._prefer_chatml,
        )
        encoded = self._tokenizer.encode(text)
        ids = [int(token) for token in encoded.ids]
        if not ids:
            return ""
        limit = max(1, int(max_tokens))
        if len(ids) > self._context_limit - limit:
            keep = max(64, self._context_limit - limit)
            ids = ids[-keep:]
        np = self._onnx.np
        input_ids = np.array([ids], dtype=np.int64)
        attention = np.ones_like(input_ids)
        feed: dict[str, Any] = {
            "input_ids": input_ids,
            "attention_mask": attention,
        }
        if "position_ids" in self._onnx.input_names:
            feed["position_ids"] = np.arange(len(ids), dtype=np.int64)[None, :]
        for name in self._past_inputs:
            feed[name] = np.zeros(
                (1, self._kv_heads, 0, self._head_dim), dtype=np.float32
            )
        outputs = self._run(feed)
        logits = self._logits(outputs)
        next_id = int(self._onnx.np.asarray(logits)[0, -1].argmax())
        generated: list[int] = []
        past = self._past_from(outputs)
        total = len(ids)
        for _step in range(limit):
            if next_id in self._stop_ids:
                break
            generated.append(next_id)
            if len(generated) >= limit:
                break
            step_feed: dict[str, Any] = {
                "input_ids": self._onnx.np.array([[next_id]], dtype=np.int64),
                "attention_mask": self._onnx.np.ones((1, total + 1), dtype=np.int64),
            }
            if "position_ids" in self._onnx.input_names:
                step_feed["position_ids"] = self._onnx.np.array([[total]], dtype=np.int64)
            step_feed.update(past)
            outputs = self._run(step_feed)
            next_id = int(self._onnx.np.asarray(self._logits(outputs))[0, -1].argmax())
            past = self._past_from(outputs)
            total += 1
        if not generated:
            return ""
        return self._tokenizer.decode(generated, skip_special_tokens=True).strip()

    def _run(self, feed: dict[str, Any]) -> dict[str, Any]:
        session_feed = {
            key: value
            for key, value in feed.items()
            if key in self._onnx.input_names
        }
        values = self._onnx.session.run(None, session_feed)
        names = [item.name for item in self._onnx.session.get_outputs()]
        return dict(zip(names, values, strict=False))

    def _logits(self, outputs: dict[str, Any]) -> Any:
        if "logits" in outputs:
            return outputs["logits"]
        return outputs[self._onnx.output_names[0]]

    def _past_from(self, outputs: dict[str, Any]) -> dict[str, Any]:
        return {inp: outputs[out] for inp, out in self._past_pairs if out in outputs}


class OpenAICompatSmallLLM:
    """Thin adapter over the existing OpenAI-compatible client."""

    def __init__(self, *, base_url: str, api_key: str, model: str) -> None:
        from app import store as store_lib

        timeout = max(1.0, float(getattr(rt, "SMALL_LLM_TIMEOUT_MS", 30000)) / 1000.0)
        self.name = model
        self._client = store_lib.OpenAICompatLLM(
            base_url=base_url,
            api_key=api_key,
            model=model,
            max_tokens=int(getattr(rt, "SMALL_LLM_MAX_TOKENS", 512)),
            timeout=timeout,
        )

    def generate(
        self, messages: Sequence[dict[str, str]], *, max_tokens: int
    ) -> str:
        if max_tokens != self._client.max_tokens:
            self._client.max_tokens = max_tokens
        return self._client.generate_response(list(messages))


def _provider_key() -> tuple[Any, ...] | None:
    if not bool(getattr(rt, "SMALL_LLM", False)):
        return None
    provider = str(getattr(rt, "SMALL_LLM_PROVIDER", "openai") or "openai")
    if provider == "onnx":
        directory = str(getattr(rt, "SMALL_LLM_DIR", "") or "").strip()
        if not directory:
            return None
        return ("onnx", directory)
    base_url = str(getattr(rt, "SMALL_LLM_BASE_URL", "") or "").strip()
    model = str(getattr(rt, "SMALL_LLM_MODEL", "") or "").strip()
    if not base_url or not model:
        return None
    api_key = str(getattr(rt, "SMALL_LLM_API_KEY", "") or "")
    return ("openai", base_url, model, hashlib.sha256(api_key.encode()).hexdigest())


def _load_provider(key: tuple[Any, ...]) -> Any:
    provider = key[0]
    if provider == "onnx":
        directory = Path(str(key[1])).expanduser()
        if not model_ready(directory):
            logger.warning("small LLM ONNX model files are missing in %s", directory)
            return None
        try:
            client = OnnxCausalLLM(directory)
            logger.info("small LLM provider=onnx model=%s dir=%s", client.name, directory)
            return client
        except Exception as exc:  # noqa: BLE001 - fallback stays available
            logger.warning("small LLM ONNX load failed: %s", exc)
            return None
    try:
        client = OpenAICompatSmallLLM(
            base_url=str(key[1]),
            api_key=str(getattr(rt, "SMALL_LLM_API_KEY", "")),
            model=str(key[2]),
        )
        logger.info("small LLM provider=openai model=%s base_url=%s", client.name, key[1])
        return client
    except Exception as exc:  # noqa: BLE001
        logger.warning("small LLM OpenAI provider setup failed: %s", exc)
        return None


def get_provider(*, load: bool = True) -> Any | None:
    global _PROVIDER
    key = _provider_key()
    if key is None:
        return None
    with _PROVIDER_LOCK:
        if _PROVIDER is not None and _PROVIDER[0] == key:
            return _PROVIDER[1]
        if not load:
            return None
        client = _load_provider(key)
        _PROVIDER = (key, client)
        return client


def reset_provider() -> None:
    global _PROVIDER
    with _PROVIDER_LOCK:
        _PROVIDER = None


def should_route(task: str, *, sample: str = "") -> bool:
    if not bool(getattr(rt, "SMALL_LLM", False)):
        return False
    if not task or task not in getattr(rt, "SMALL_LLM_TASKS", ()):
        return False
    ratio = float(getattr(rt, "SMALL_LLM_RATIO", 0.25))
    if ratio <= 0.0:
        return False
    return ratio >= 1.0 or _ratio_bucket(task, sample) < ratio


def _ratio_bucket(task: str, sample: str) -> float:
    payload = (
        f"{task}:{getattr(rt, 'SMALL_LLM_MODEL', '')}:"
        f"{getattr(rt, 'SMALL_LLM_DIR', '')}:{sample}"
    )
    digest = hashlib.sha256(payload.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") / float(1 << 32)


def maybe_generate(
    messages: Sequence[dict[str, str]], *, task: str
) -> str | None:
    """Return a small-model answer, or None when the caller should use primary."""
    sample = "\n".join(str(item.get("content") or "") for item in messages)[:2000]
    if not should_route(task, sample=sample):
        return None
    provider = get_provider()
    if provider is None:
        _record(task, "unavailable")
        if bool(getattr(rt, "SMALL_LLM_FALLBACK", True)):
            _fallback(task)
            return None
        raise RuntimeError("本地小模型不可用且未开启回退")
    max_tokens = int(getattr(rt, "SMALL_LLM_MAX_TOKENS", 512))
    timeout_ms = int(getattr(rt, "SMALL_LLM_TIMEOUT_MS", 30000))
    output = _RUNNER.run(
        lambda: provider.generate(messages, max_tokens=max_tokens),
        timeout_ms=timeout_ms,
    )
    outcome = str(_RUNNER.stats().get("last_outcome") or "error")
    if isinstance(output, str) and output.strip():
        _record(task, "ok")
        return output.strip()
    if outcome == "ok":
        outcome = "empty"
    _record(task, outcome)
    logger.warning("small LLM %s for task=%s", outcome, task)
    if bool(getattr(rt, "SMALL_LLM_FALLBACK", True)):
        _fallback(task)
        return None
    raise RuntimeError(f"本地小模型调用失败：{outcome}")


def _record(task: str, outcome: str) -> None:
    try:
        from app import metrics

        metrics.record_small_llm(task, outcome)
    except Exception:
        logger.debug("small LLM metric failed", exc_info=True)


def _fallback(task: str) -> None:
    try:
        from app import metrics

        metrics.record_small_llm_fallback(task)
    except Exception:
        logger.debug("small LLM fallback metric failed", exc_info=True)


def status() -> dict[str, Any]:
    provider = str(getattr(rt, "SMALL_LLM_PROVIDER", "openai") or "openai")
    directory = str(getattr(rt, "SMALL_LLM_DIR", "") or "").strip()
    base_url = str(getattr(rt, "SMALL_LLM_BASE_URL", "") or "").strip()
    model = str(getattr(rt, "SMALL_LLM_MODEL", "") or "").strip()
    if provider == "onnx":
        ready = bool(directory) and model_ready(directory)
    else:
        ready = bool(base_url and model)
    cached = get_provider(load=False)
    return {
        "enabled": bool(getattr(rt, "SMALL_LLM", False)),
        "provider": provider,
        "model": model or (Path(directory).name if directory else ""),
        "base_url": base_url,
        "directory": directory,
        "chat_format": str(getattr(rt, "SMALL_LLM_CHAT_FORMAT", "auto")),
        "ready": ready,
        "loaded": cached is not None,
        "ratio": float(getattr(rt, "SMALL_LLM_RATIO", 0.25)),
        "tasks": list(getattr(rt, "SMALL_LLM_TASKS", ())),
        "timeout_ms": int(getattr(rt, "SMALL_LLM_TIMEOUT_MS", 30000)),
        "fallback": bool(getattr(rt, "SMALL_LLM_FALLBACK", True)),
        "max_tokens": int(getattr(rt, "SMALL_LLM_MAX_TOKENS", 512)),
    }
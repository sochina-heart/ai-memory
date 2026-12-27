#!/usr/bin/env python3
"""AstrLink Guard as a local HTTP service (INT8 / CPU).

Endpoints:
  GET  /health
  POST /v1/detect   {"text": "...", "min_score": 0.8}
  POST /v1/redact   {"text": "...", "min_score": 0.8}
  POST /v1/restore  {"text": "...", "map": {"‹EMAIL_1›": "a@b.com"}}
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import logging
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

BASE = os.path.dirname(os.path.abspath(__file__))
MODEL_DIR = os.environ.get("GUARD_MODEL_DIR", os.path.join(BASE, "model-int8"))
HOST = os.environ.get("GUARD_HOST", "127.0.0.1")
PORT = int(os.environ.get("GUARD_PORT", "8390"))
TOKEN = os.environ.get("GUARD_ACCESS_TOKEN", "")
MIN_SCORE = float(os.environ.get("GUARD_MIN_SCORE", "0.8"))
MAX_BODY = int(os.environ.get("GUARD_MAX_BODY", str(2 * 1024 * 1024)))
MAX_TEXT = int(os.environ.get("GUARD_MAX_TEXT", "100000"))
INTRA_THREADS = int(os.environ.get("GUARD_INTRA_THREADS", "2"))
INTER_THREADS = int(os.environ.get("GUARD_INTER_THREADS", "1"))
WARMUP = os.environ.get("GUARD_WARMUP", "true").lower() not in ("0", "false", "no")
AUTH_FAIL_LIMIT = int(os.environ.get("GUARD_AUTH_FAIL_LIMIT", "10"))
AUTH_FAIL_WINDOW = float(os.environ.get("GUARD_AUTH_FAIL_WINDOW", "60"))
_AUTH_FAILS: dict[str, list[float]] = {}
_AUTH_LOCK = threading.Lock()

WINDOW = 512
CONTENT = WINDOW - 2
STRIDE = 128

LABEL_PREFIX = {
    "email": "EMAIL",
    "phone": "PHONE",
    "account": "ACCOUNT",
    "payment_card": "CARD",
    "ip_address": "IP",
    "url": "URL",
    "common_secret": "SECRET",
    "private_address": "ADDRESS",
    "private_date": "DATE",
    "private_person": "PERSON",
}

IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
URL_RE = re.compile(r"https?://[^\s<>\"'\u3002\uff0c\uff1b]+", re.IGNORECASE)
TRAILING = ".,;:!?)]}\u3002\uff0c\uff1b\uff01\uff1f"
LOG = logging.getLogger("guard")

# Synthetic samples only; never logged. Two short samples warm the common
# request path, the long one warms the sliding-window / multi-window merge path.
WARMUP_TEXTS = (
    "预热样本：请联系张伟，邮箱 zhangwei@example.com，电话 13812345678。",
    "Warmup sample: Contact Jane Doe at jane.doe@example.org, "
    "server 10.0.3.17, api_key q7Vt2LmX9pRk4sWz8bNc3yHd6fJg1aE5.",
    (
        "这是一段用于预热的普通文本，包含中文和 English 混合内容，"
        "用来触发长文本的滑动窗口和跨窗口合并路径。"
    )
    * 80,
)


def softmax(x: np.ndarray) -> np.ndarray:
    x = x - x.max(axis=-1, keepdims=True)
    e = np.exp(x)
    return e / e.sum(axis=-1, keepdims=True)


class Engine:
    def __init__(self) -> None:
        with open(
            os.path.join(MODEL_DIR, "id2label.json")
            if os.path.exists(os.path.join(MODEL_DIR, "id2label.json"))
            else os.path.join(MODEL_DIR, "labels.json"),
            encoding="utf-8",
        ) as f:
            self.id2label = json.load(f)["id2label"]
        self.tokenizer = Tokenizer.from_file(os.path.join(MODEL_DIR, "tokenizer.json"))
        self.bos = self.tokenizer.token_to_id("<s>")
        self.eos = self.tokenizer.token_to_id("</s>")
        if self.bos is None or self.eos is None:
            raise RuntimeError("tokenizer missing <s>/</s>")

        options = ort.SessionOptions()
        options.intra_op_num_threads = INTRA_THREADS
        options.inter_op_num_threads = INTER_THREADS
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        try:
            # Idle threads wait on a condition instead of spinning on CPU.
            options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        except Exception:  # noqa: BLE001 - older ORT builds may not expose it
            LOG.debug("session.spinning config unavailable")
        self.session = ort.InferenceSession(
            os.path.join(MODEL_DIR, "model_int8.onnx"), options, providers=["CPUExecutionProvider"]
        )
        self.input_names = [i.name for i in self.session.get_inputs()]
        self.output_name = self.session.get_outputs()[0].name
        self.lock = threading.Lock()
        self.warmed = False
        self.warmup_ms: float | None = None
        LOG.info(
            "model loaded: %s | inputs=%s output=%s | threads=%d/%d",
            MODEL_DIR,
            self.input_names,
            self.output_name,
            INTRA_THREADS,
            INTER_THREADS,
        )

    def warmup(self) -> None:
        """Run the inference path before accepting traffic.

        First-call cost on this model is ~200 ms (ORT kernel setup, allocator,
        CPU dispatch); steady state is ~10 ms. Failures are non-fatal: the
        model itself is already loaded, so the service still starts.
        """
        if not WARMUP:
            LOG.info("warmup disabled")
            return
        began = time.monotonic()
        try:
            for text in WARMUP_TEXTS:
                self.detect(text)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("warmup failed (%s); service will still start", type(exc).__name__)
        else:
            self.warmed = True
        self.warmup_ms = round((time.monotonic() - began) * 1000, 1)
        LOG.info("warmup %s in %s ms", "ok" if self.warmed else "failed", self.warmup_ms)

    def _run_window(self, ids: list[int]) -> tuple[np.ndarray, np.ndarray]:
        feed = {
            "input_ids": np.asarray([ids], dtype=np.int64),
            "attention_mask": np.ones((1, len(ids)), dtype=np.int64),
        }
        if "token_type_ids" in self.input_names:
            feed["token_type_ids"] = np.zeros((1, len(ids)), dtype=np.int64)
        with self.lock:
            logits = self.session.run([self.output_name], feed)[0][0]
        probs = softmax(logits.astype(np.float32))
        return probs.argmax(axis=-1), probs.max(axis=-1)

    def detect(self, text: str, min_score: float | None = None) -> list[dict]:
        min_score = MIN_SCORE if min_score is None else float(min_score)
        enc = self.tokenizer.encode(text, add_special_tokens=False)
        ids, offsets = list(enc.ids), list(enc.offsets)
        n = len(ids)
        if n == 0:
            return []

        raw: list[dict] = []
        start = 0
        while start < n:
            end = min(start + CONTENT, n)
            chunk_ids = ids[start:end]
            chunk_offsets = offsets[start:end]
            window_ids = [self.bos] + chunk_ids + [self.eos]
            window_offsets = [(0, 0)] + chunk_offsets + [(0, 0)]
            labels, scores = self._run_window(window_ids)
            current: dict | None = None
            paired = zip(labels, scores, window_offsets, strict=False)
            for label_id, score, (char_s, char_e) in paired:
                if char_s == char_e:  # special tokens
                    current = None
                    continue
                label = self.id2label.get(str(int(label_id)), "O")
                tag, _, kind = label.partition("-")
                if tag == "O":
                    current = None
                elif tag == "B" or current is None or current["label"] != kind:
                    current = {"label": kind, "start": char_s, "end": char_e, "score": float(score)}
                    raw.append(current)
                else:
                    current["end"] = char_e
                    current["score"] = min(current["score"], float(score))
            if end == n:
                break
            start = end - STRIDE

        # BIO spans from overlapping windows can repeat; merge by character offsets.
        raw.sort(key=lambda s: (s["start"], s["end"]))
        merged: list[dict] = []
        for span in raw:
            if (
                merged
                and span["label"] == merged[-1]["label"]
                and span["start"] <= merged[-1]["end"]
            ):
                prev = merged[-1]
                prev["end"] = max(prev["end"], span["end"])
                prev["score"] = min(prev["score"], span["score"])
            else:
                merged.append(span)

        spans = []
        for span in merged:
            if span["score"] < min_score:
                continue
            s, e = span["start"], span["end"]
            piece = text[s:e]
            if span["label"] == "ip_address":
                match = IPV4.search(piece)
                if match:
                    s += match.start()
                    e = s + len(match.group(0))
            elif span["label"] == "url":
                match = URL_RE.search(piece)
                if match:
                    value = match.group(0).rstrip(TRAILING)
                    s += match.start()
                    e = s + len(value)
            if e <= s:
                continue
            spans.append(
                {
                    "label": span["label"],
                    "text": text[s:e],
                    "start": s,
                    "end": e,
                    "score": round(span["score"], 6),
                }
            )
        return spans

    def redact(self, text: str, min_score: float | None = None) -> dict:
        spans = self.detect(text, min_score)
        counters: dict[str, int] = {}
        mapping: dict[str, str] = {}
        replacements: list[tuple[int, int, str]] = []
        for span in spans:
            prefix = LABEL_PREFIX.get(span["label"], span["label"].upper())
            counters[prefix] = counters.get(prefix, 0) + 1
            placeholder = f"\u2039{prefix}_{counters[prefix]}\u203a"
            mapping[placeholder] = span["text"]
            replacements.append((span["start"], span["end"], placeholder))
        out = text
        for start, end, placeholder in reversed(replacements):
            out = out[:start] + placeholder + out[end:]
        return {"text": out, "map": mapping, "spans": spans}


def restore(text: str, mapping: dict[str, str]) -> str:
    for placeholder in sorted(mapping, key=len, reverse=True):
        text = text.replace(placeholder, mapping[placeholder])
    return text


ENGINE: Engine | None = None


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _auth_blocked(client: str) -> bool:
    now = time.monotonic()
    with _AUTH_LOCK:
        recent = [stamp for stamp in _AUTH_FAILS.get(client, []) if now - stamp < AUTH_FAIL_WINDOW]
        if recent:
            _AUTH_FAILS[client] = recent
        else:
            _AUTH_FAILS.pop(client, None)
        return len(recent) >= AUTH_FAIL_LIMIT


def _record_auth_failure(client: str) -> None:
    now = time.monotonic()
    with _AUTH_LOCK:
        recent = [stamp for stamp in _AUTH_FAILS.get(client, []) if now - stamp < AUTH_FAIL_WINDOW]
        recent.append(now)
        _AUTH_FAILS[client] = recent
        if len(_AUTH_FAILS) > 1024:
            for key, stamps in list(_AUTH_FAILS.items()):
                if not stamps or now - stamps[-1] >= AUTH_FAIL_WINDOW:
                    _AUTH_FAILS.pop(key, None)


def _clear_auth_failures(client: str) -> None:
    with _AUTH_LOCK:
        _AUTH_FAILS.pop(client, None)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "AstrLinkGuard/1.0"

    def log_message(self, fmt: str, *args) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not TOKEN:
            return _is_loopback(HOST)
        header = self.headers.get("Authorization", "")
        return header.startswith("Bearer ") and hmac.compare_digest(header[7:], TOKEN)

    def _body(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._reply(400, {"error": "bad_content_length"})
            return None
        if length <= 0 or length > MAX_BODY:
            self._reply(413, {"error": "body_too_large", "limit": MAX_BODY})
            return None
        try:
            data = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._reply(400, {"error": "invalid_json"})
            return None
        if not isinstance(data, dict):
            self._reply(400, {"error": "expected_object"})
            return None
        return data

    @staticmethod
    def _check_text(data: dict) -> str | None:
        text = data.get("text")
        if not isinstance(text, str) or not text:
            return None
        if len(text) > MAX_TEXT:
            return None
        return text

    def do_GET(self) -> None:
        if self.path.split("?", 1)[0] == "/health":
            ready = ENGINE is not None and ENGINE.warmed
            self._reply(
                200,
                {
                    "status": "ok" if ready else "warming",
                    "model": "astrlink-guard-int8-v0.1.3",
                    "warmed": ready,
                    "warmup_ms": ENGINE.warmup_ms if ENGINE else None,
                    "min_score": MIN_SCORE,
                    "labels": sorted(LABEL_PREFIX),
                },
            )
        else:
            self._reply(404, {"error": "not_found"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path not in ("/v1/detect", "/v1/redact", "/v1/restore"):
            self._reply(404, {"error": "not_found"})
            return
        client = str(self.client_address[0])
        if _auth_blocked(client):
            self._reply(429, {"error": "too_many_auth_failures"})
            return
        if not self._authorized():
            _record_auth_failure(client)
            self._reply(401, {"error": "unauthorized"})
            return
        _clear_auth_failures(client)
        data = self._body()
        if data is None:
            return
        began = time.monotonic()
        try:
            if path == "/v1/restore":
                text, mapping = data.get("text"), data.get("map")
                if not isinstance(text, str) or not isinstance(mapping, dict):
                    self._reply(400, {"error": "invalid_request"})
                    return
                self._reply(
                    200,
                    {
                        "text": restore(text, mapping),
                        "elapsed_ms": round((time.monotonic() - began) * 1000, 1),
                    },
                )
                return

            text = self._check_text(data)
            if text is None:
                self._reply(400, {"error": "invalid_text", "max_chars": MAX_TEXT})
                return
            min_score = data.get("min_score", MIN_SCORE)
            try:
                min_score = float(min_score)
            except (TypeError, ValueError):
                self._reply(400, {"error": "invalid_min_score"})
                return
            if not 0.0 <= min_score <= 1.0:
                self._reply(400, {"error": "invalid_min_score"})
                return

            if path == "/v1/detect":
                spans = ENGINE.detect(text, min_score)
                self._reply(
                    200,
                    {
                        "spans": spans,
                        "count": len(spans),
                        "elapsed_ms": round((time.monotonic() - began) * 1000, 1),
                    },
                )
            else:
                result = ENGINE.redact(text, min_score)
                result["count"] = len(result["spans"])
                result["elapsed_ms"] = round((time.monotonic() - began) * 1000, 1)
                self._reply(200, result)
        except Exception as exc:  # noqa: BLE001
            LOG.exception("request failed: %s", type(exc).__name__)
            self._reply(500, {"error": "inference_failed"})


def main() -> None:
    global ENGINE
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if not TOKEN:
        if not _is_loopback(HOST):
            raise SystemExit("GUARD_ACCESS_TOKEN is required when GUARD_HOST is not loopback")
        LOG.warning("GUARD_ACCESS_TOKEN is not set; serving unauthenticated API on loopback only")
    ENGINE = Engine()
    ENGINE.warmup()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    LOG.info("listening on http://%s:%d", HOST, PORT)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

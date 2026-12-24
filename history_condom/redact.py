"""Secret redaction for indexed history.

Primary scanner is Shengcun's gitleaks port (shengcun secrets --stdin --redact).
A short list of high-confidence patterns supplements it for token families the
scanner leaves alone (OpenCode keys, Telegram bot tokens, PEM blocks).
"""
from __future__ import annotations

import re
import shutil
import subprocess
import uuid

SHENG = shutil.which("shengcun") or "/home/roni-saguey/.local/bin/shengcun"
MAX_CHUNK = 4_000_000

_SUPPLEMENT = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[REDACTED-PEM]"),
    (re.compile(r"\boc_sk_[A-Za-z0-9_\-]{8,}"), "[REDACTED]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"\b(?:sk|pk|rk)-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{16,}"), "[REDACTED]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer [REDACTED]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_\-]{30,}\b"), "[REDACTED]"),
]


def _supplement(text: str) -> str:
    for rx, repl in _SUPPLEMENT:
        text = rx.sub(repl, text)
    return text


def _sheng(text: str) -> str:
    if not text:
        return text
    try:
        proc = subprocess.run(
            [SHENG, "secrets", "--stdin", "--redact"],
            input=text,
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = proc.stdout
        if proc.returncode in (0, 1) and out:
            # shengcun echoes via print(), which appends one newline the input lacked.
            if out.endswith("\n") and not text.endswith("\n"):
                out = out[:-1]
            return out
    except Exception:
        pass
    return text


def redact(text: str) -> str:
    """Redact one string: Shengcun scanner first, then supplementary patterns."""
    return _supplement(_sheng(text))


def redact_batch(texts: list[str]) -> list[str]:
    """Redact many strings; one Shengcun call per chunk with per-item fallback."""
    if not texts:
        return []
    results: list[str | None] = [None] * len(texts)
    batch: list[str] = []
    batch_idx: list[int] = []
    size = 0

    def flush() -> None:
        nonlocal batch, batch_idx, size
        if not batch:
            return
        sep = "\n__HCONDOM_SEP_" + uuid.uuid4().hex + "__\n"
        while any(sep in t for t in batch):
            sep = "\n__HCONDOM_SEP_" + uuid.uuid4().hex + "__\n"
        payload = sep.join(batch)
        out = _sheng(payload)
        parts = out.split(sep)
        if len(parts) == len(batch):
            for i, part in zip(batch_idx, parts):
                results[i] = _supplement(part)
        else:
            for i, t in zip(batch_idx, batch):
                results[i] = redact(t)
        batch, batch_idx, size = [], [], 0

    for idx, text in enumerate(texts):
        if not text:
            results[idx] = ""
            continue
        if batch and size + len(text) > MAX_CHUNK:
            flush()
        batch.append(text)
        batch_idx.append(idx)
        size += len(text) + 40
    flush()
    return [r if r is not None else "" for r in results]

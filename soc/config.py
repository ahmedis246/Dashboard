"""Configuration helpers: tiny .env loader/saver (no extra dependency) + secret hygiene.

Lookup order for a setting: process environment -> .env file -> Streamlit secrets.
Secrets are never logged: use mask() for display and redact() before showing any error text.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def load_env() -> None:
    """Load KEY=VALUE pairs from .env into os.environ (existing variables win)."""
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"'))


def get(name: str, default: str = "") -> str:
    """Read a setting from env / .env / st.secrets. Returns `default` when unset or empty."""
    load_env()
    value = os.environ.get(name)
    if value:
        return value
    try:  # optional: Streamlit secrets (.streamlit/secrets.toml, git-ignored)
        import streamlit as st

        secret = st.secrets.get(name)
        if isinstance(secret, str) and secret:
            return secret
    except Exception:
        pass
    return default


def _quote(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("Value must be a single line")
    return f'"{value}"' if re.search(r"[\s#'\"]", value) else value


def save_env(updates: dict[str, str]) -> None:
    """Create/update keys in .env (other lines are preserved) and apply them to this process."""
    lines = ENV_PATH.read_text(encoding="utf-8").splitlines() if ENV_PATH.exists() else []
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        s = line.strip()
        if s and not s.startswith("#") and "=" in s:
            key = s.split("=", 1)[0].strip()
            if key in remaining:
                out.append(f"{key}={_quote(remaining.pop(key))}")
                continue
        out.append(line)
    for key, val in remaining.items():
        out.append(f"{key}={_quote(val)}")
    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    for key, val in updates.items():
        os.environ[key] = val


def mask(secret: str) -> str:
    """Show only the last 4 characters of a secret."""
    if not secret:
        return "not set"
    return "••••" if len(secret) <= 8 else "••••" + secret[-4:]


_PATTERNS = [
    (re.compile(r"bot\d{5,}:[\w-]{20,}"), "bot***"),          # Telegram token inside a URL
    (re.compile(r"(?i)(key=)[\w-]{8,}"), r"\1***"),           # ?key=... query strings
]


def redact(text: object, *secrets: str) -> str:
    """Remove known secrets (and token-shaped strings) from text that may be logged or displayed."""
    out = str(text)
    for s in secrets:
        if s and len(s) >= 4:
            out = out.replace(s, "***")
    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)
    return out

"""Keep secrets out of anything the gate stores or shows."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

SECRET_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASS|PWD|CREDENTIAL|WEBHOOK|DSN|AUTH(?!OR(?!I))", re.IGNORECASE
)
NOT_SECRET = {"PWD", "OLDPWD"}  # the current folder
KEY_OR_ACCOUNT = re.compile(r"\b(gsk|sk|org|ghp|ghs|github_pat)[_-][A-Za-z0-9_-]{16,}")
URL_LOGIN = re.compile(r"(?<=://)[^\s/@]+(?=@)")


def redact(text: str, env: Mapping[str, str]) -> str:
    """Remove secret environment variables, and keys or account ids from provider errors."""
    values = [v for name, v in env.items() if SECRET_NAME.search(name) and name not in NOT_SECRET]
    # Line by line too: a saved secret often ends in a newline, and a key file has many lines.
    parts = {part.strip() for value in values for part in (value, *value.splitlines())}
    for secret in sorted(parts, key=len, reverse=True):
        if len(secret) >= 8:
            text = text.replace(secret, "[hidden]")
    return KEY_OR_ACCOUNT.sub("[hidden]", URL_LOGIN.sub("[hidden]", text))


def redact_all(value: Any, env: Mapping[str, str]) -> Any:
    """Redact every string inside lists and dicts."""
    if isinstance(value, str):
        return redact(value, env)
    if isinstance(value, dict):
        return {redact(str(key), env): redact_all(item, env) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_all(item, env) for item in value]
    return value

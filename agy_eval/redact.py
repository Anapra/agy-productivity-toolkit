"""Redaction scrubber for anything that may be shared (scorecards, fixtures, judge prompts)."""
from __future__ import annotations

import re
from typing import Any, Iterable

_PLACEHOLDER = "<REDACTED>"

# name -> regex. Order matters: PEM blocks first, then tokens, then paths.
_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("openai_style_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("secret_env_assignment", re.compile(
        r"\b([A-Z][A-Z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|CREDS)[A-Z0-9_]*)=(?!<REDACTED>)(\S+)")),
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("home_path_posix", re.compile(r"(?:/home|/Users)/[^/\s\"'`:;,)]+")),
    ("home_path_windows", re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`]+")),
]

_SUBS = {
    "secret_env_assignment": lambda m: f"{m.group(1)}={_PLACEHOLDER}",
    "email": lambda m: "<EMAIL>",
    "home_path_posix": lambda m: "<HOME>",
    "home_path_windows": lambda m: "<HOME>",
}


def redact_text(text: str, extra_usernames: Iterable[str] = ()) -> str:
    out = text
    for name, pat in _PATTERNS:
        sub = _SUBS.get(name)
        out = pat.sub(sub if sub else _PLACEHOLDER, out)
    for user in extra_usernames:
        if user:
            out = re.sub(re.escape(user), "<USER>", out)
    return out


def redact_obj(obj: Any, extra_usernames: Iterable[str] = ()) -> Any:
    """Recursively redact string values (dict keys are left untouched)."""
    names = tuple(extra_usernames)
    if isinstance(obj, str):
        return redact_text(obj, names)
    if isinstance(obj, list):
        return [redact_obj(x, names) for x in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(x, names) for x in obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v, names) for k, v in obj.items()}
    return obj


def scan_for_leaks(text: str, extra_usernames: Iterable[str] = ()) -> list[str]:
    """Return names of leak patterns still present in text (empty list == clean)."""
    hits = [name for name, pat in _PATTERNS if pat.search(text)]
    hits += [f"username:{u}" for u in extra_usernames if u and u in text]
    return hits


class LeakError(RuntimeError):
    """Raised when shareable output still contains sensitive material after redaction."""


def assert_clean(text: str, extra_usernames: Iterable[str] = ()) -> None:
    hits = scan_for_leaks(text, extra_usernames)
    if hits:
        raise LeakError("refusing to emit shareable output; leaks remain: " + ", ".join(hits))

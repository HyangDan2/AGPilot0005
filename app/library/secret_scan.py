"""WO-R33: refuse customisation content that carries a credential.

The Library, project memory, learned skills and MCP definitions are all text that may end up
in Git, in an export bundle or in a model prompt, so none of them may hold a secret.  The
scan is conservative (well-known token shapes and ``key = value`` assignments to secret-looking
names); a credential is referenced by *name* (``credential_ref``) and resolved by the
deployment instead.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, List

__all__ = ["find_secrets", "SECRET_KEY_NAMES"]

SECRET_KEY_NAMES = ("api_key", "apikey", "secret", "password", "passwd", "token", "access_key",
                    "private_key", "client_secret", "authorization", "bearer")

_TOKEN_SHAPES = (
    ("anthropic_or_openai_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer_header", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{20,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}")),
)
_ASSIGNMENT = re.compile(
    r"(?i)[\"']?\b(" + "|".join(SECRET_KEY_NAMES) + r")\b[\"']?\s*[:=]\s*[\"']?([^\s\"',}]{8,})"
)
_PLACEHOLDER = re.compile(r"(?i)^(\$\{?[A-Z0-9_]+\}?|<[^>]+>|x{4,}|\*{4,}|example|changeme|redacted|none|null|true|false)$")


def find_secrets(text: str) -> List[str]:
    """Return finding codes (never the matched value) for ``text``."""
    findings: List[str] = []
    for code, pattern in _TOKEN_SHAPES:
        if pattern.search(text or ""):
            findings.append(code)
    for match in _ASSIGNMENT.finditer(text or ""):
        name, value = match.group(1).lower(), match.group(2)
        if _PLACEHOLDER.match(value) or value.lower().endswith("_ref"):
            continue
        findings.append(f"secret_assignment:{name}")
    return sorted(set(findings))


def scan_values(values: Iterable[Any]) -> List[str]:
    found: List[str] = []
    for value in values:
        found.extend(find_secrets(value if isinstance(value, str) else str(value)))
    return sorted(set(found))

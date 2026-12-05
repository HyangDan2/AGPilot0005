"""Conservative source-linked transitions for explicit natural-language value changes."""
from __future__ import annotations

from dataclasses import dataclass
import os
import re

_CHANGE_EN = re.compile(
    r"^(?P<subject>[^?.!]{3,100}?)\s+(?:(?:has|have|was|were)\s+)?(?:changed|moved|shifted|switched)\s+"
    r"from\s+(?P<old>[^,;?!]{1,90}?)\s+to\s+(?P<new>[^,;?!]{1,90})[.!]?$", re.I)
_CHANGE_KO = re.compile(
    r"^(?P<subject>[^?.!]{3,100}?)(?:은|는|을|를)\s+(?:기존\s+)?(?P<old>[^,;?!]{1,90}?)(?:에서|부터)\s+"
    r"(?P<new>[^,;?!]{1,90}?)(?:으로|로)\s+(?:변경|옮겼|전환|교체|조정)[가-힣\s]*[.!]?$")
_UNCERTAIN = re.compile(r"\b(?:might|may|should|could|if|proposed|tentative|would|unapproved)\b|가능성|예정|검토|제안|가정", re.I)


@dataclass(frozen=True)
class Revision:
    subject: str
    previous_value: str
    current_value: str
    tentative: bool

    @property
    def claim(self) -> str:
        return f"{self.subject}: {self.current_value}"


def enabled() -> bool:
    return os.environ.get("AGCORE_NATURAL_MEMORY_ENABLED", "").lower() in {"1", "true", "yes"}


def parse_revision(sentence: str) -> Revision | None:
    match = _CHANGE_EN.fullmatch(sentence) or _CHANGE_KO.fullmatch(sentence)
    if not match:
        return None
    subject, previous, current = (match[name].strip(" .\t") for name in ("subject", "old", "new"))
    if not all((subject, previous, current)) or previous.casefold() == current.casefold():
        return None
    return Revision(subject, previous, current, bool(_UNCERTAIN.search(sentence)))


def matches_previous(assertion: str, previous_value: str) -> bool:
    value = re.escape(previous_value.casefold())
    boundary = r"[a-z0-9]"
    return bool(re.search(rf"(?<!{boundary}){value}(?!{boundary})", assertion.casefold()))

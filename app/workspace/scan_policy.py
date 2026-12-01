"""WO-PRERELEASE-01 WP-06: what a workspace scan looks at.

A source-code folder connected as a workspace showed every file as FAILED: the browser walk spent
its whole file budget inside ``.git`` and no file content reached the server. Exclusions decide
only what is *scanned and indexed*; they are not an access rule. A file the user names directly
is still read through the normal path checks, and ``.gitignore`` itself is an ordinary text file.

Rules applied, in order:

* fixed names: VCS metadata, dependency folders, caches (``DEFAULT_EXCLUDES``) and OS clutter
  files (``EXCLUDED_FILE_NAMES``);
* ``.gitignore`` files met during the walk (the subset of gitignore syntax used in practice:
  ``*``, ``?``, ``**``, a leading ``/`` anchor, a trailing ``/`` for folders, ``!`` negation and
  ``#`` comments). A rule applies below the folder that holds its ``.gitignore``.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence, Tuple

DEFAULT_EXCLUDES: Tuple[str, ...] = (
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".venv",
    "venv",
    ".gradle",
    ".next",
    ".nuxt",
    ".parcel-cache",
    ".turbo",
    ".cache",
    ".idea",
    "dist",
    "build",
)
EXCLUDED_FILE_NAMES: Tuple[str, ...] = (".DS_Store", "Thumbs.db", "desktop.ini")
EXCLUDED_SUFFIXES: Tuple[str, ...] = (".pyc", ".pyo")


@dataclass(frozen=True)
class _Rule:
    base: str  # folder (relative, "" for the root) holding the .gitignore
    regex: "re.Pattern[str]"
    negate: bool
    dir_only: bool


def _translate(pattern: str) -> str:
    """gitignore glob → regex over a path relative to the rule's folder."""

    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
                continue
            if pattern[i:i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(c))
            else:
                out.append(fnmatch.translate(pattern[i:end + 1])[4:-3])
                i = end
        else:
            out.append(re.escape(c))
        i += 1
    return "".join(out)


def parse_gitignore(text: str, base: str = "") -> List[_Rule]:
    rules: List[_Rule] = []
    for raw in (text or "").splitlines():
        line = raw.rstrip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        if negate:
            line = line[1:]
        if line.startswith("\\"):
            line = line[1:]
        dir_only = line.endswith("/")
        line = line.strip("/") if dir_only else line
        if not line:
            continue
        anchored = line.startswith("/") or "/" in line
        line = line.lstrip("/")
        body = _translate(line)
        regex = re.compile(("^" if anchored else "^(?:.*/)?") + body + "(?:/.*)?$")
        rules.append(_Rule(base=base.strip("/"), regex=regex, negate=negate, dir_only=dir_only))
    return rules


@dataclass
class ScanPolicy:
    excludes: Sequence[str] = DEFAULT_EXCLUDES
    rules: List[_Rule] = field(default_factory=list)

    def add_gitignore(self, text: str, base: str = "") -> None:
        self.rules.extend(parse_gitignore(text, base))

    def excluded(self, relative_path: str, *, is_dir: bool = False) -> bool:
        rel = (relative_path or "").strip("/")
        if not rel:
            return False
        parts = rel.split("/")
        names = set(self.excludes)
        if any(part in names for part in (parts if is_dir else parts[:-1])):
            return True
        leaf = parts[-1]
        if is_dir and leaf in names:
            return True
        if not is_dir and (leaf in EXCLUDED_FILE_NAMES or leaf.endswith(EXCLUDED_SUFFIXES)):
            return True
        if leaf == ".gitignore":
            return False  # readable like any text file
        return self._ignored(rel, is_dir)

    def _ignored(self, rel: str, is_dir: bool) -> bool:
        ignored = False
        for rule in self.rules:
            if rule.base:
                if not rel.startswith(rule.base + "/"):
                    continue
                local = rel[len(rule.base) + 1:]
            else:
                local = rel
            if rule.dir_only and not is_dir:
                # "build/" also hides files below build/: test the parent folders.
                folders = local.split("/")[:-1]
                hit = any(rule.regex.match("/".join(folders[: i + 1])) for i in range(len(folders)))
            else:
                hit = bool(rule.regex.match(local))
            if hit:
                ignored = not rule.negate
        return ignored


def policy_for_entries(entries: Iterable[Tuple[str, Optional[str]]], excludes: Sequence[str] = DEFAULT_EXCLUDES) -> ScanPolicy:
    """Build a policy from (relative_path, text) pairs, reading every ``.gitignore`` among them."""

    policy = ScanPolicy(excludes=tuple(excludes))
    for path, text in sorted(entries, key=lambda item: item[0].count("/")):
        rel = (path or "").strip("/")
        if rel.rsplit("/", 1)[-1] == ".gitignore" and isinstance(text, str):
            policy.add_gitignore(text, rel.rsplit("/", 1)[0] if "/" in rel else "")
    return policy

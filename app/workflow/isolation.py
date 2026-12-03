"""FIX-07 MCP & tool isolation policy.

MCP servers are third-party processes and endpoints.  Three boundaries are enforced here,
in one place so the API, the manager and the tests cannot drift apart:

* **Administrator-only management** — :func:`require_mcp_admin` gates server registration,
  removal and global settings on an administrator credential (``admin``/``admiral``).
* **Scope isolation** — a server belongs to a tenant/owner/service (or is explicitly
  ``shared``); :func:`server_access_allowed` refuses cross-tenant discovery, description and
  calls, and :func:`mask_endpoint` keeps credentials/hosts out of diagnostics.
* **Egress policy** — :func:`validate_endpoint` (scheme + SSRF/private-network + host
  allowlist + **real DNS resolution** of the host, so a name pointing at a private /
  loopback / link-local / reserved address is refused) and :func:`validate_command`
  (trusted interpreter allowlist, resolved real path, dangerous inline-execution flags,
  no shell metacharacters) decide what may be started at all.
* **Child-process isolation** — :func:`sanitize_child_env` (whitelist of harmless variables,
  sensitive secrets stripped) and :func:`limit_child_process` (resource limits) run in the
  child; see :mod:`app.workflow.transport` for the process-group lifecycle.

Nothing here trusts an MCP server's self-description: annotations are handled by
``app.workflow.mcp`` and only ever *fill a gap* when the server policy declares nothing.
"""
from __future__ import annotations

import dataclasses
import ipaddress
import os
import platform
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlsplit, urlunsplit

from app.workflow.safety import ExecutionContext, ScopeViolation

__all__ = [
    "MCPSecurityError",
    "DEFAULT_COMMAND_ALLOWLIST",
    "BLOCKED_HOSTNAMES",
    "DANGEROUS_ARG_FLAGS",
    "SENSITIVE_ENV_PREFIXES",
    "SAFE_ENV_KEYS",
    "validate_endpoint",
    "validate_command",
    "resolve_host_addresses",
    "resolve_pinned_address",
    "assert_egress_target",
    "resolve_executable",
    "trusted_bin_dirs",
    "validate_exec_arguments",
    "is_sensitive_env_key",
    "sanitize_child_env",
    "limit_child_process",
    "mask_endpoint",
    "MCPServerAccess",
    "server_access_allowed",
    "assert_server_access",
    "require_mcp_admin",
    "MANAGEMENT_TOOL_ROLES",
    "SandboxCapability",
    "probe_sandbox",
    "build_sandboxed_argv",
    "sandbox_read_paths",
    "protected_paths",
    "protected_overlap",
    "assert_not_protected",
    "validate_resource_root",
    "validate_allowed_root",
    "create_sandbox_workdir",
    "validate_workdir",
    "stdio_allowed_without_sandbox",
    "unsandboxed_stdio_forbidden_in_production",
]

#: Interpreter/launcher names an operator may start over stdio.  Everything else (a shell,
#: a package manager that can run arbitrary post-install scripts, …) is refused.
DEFAULT_COMMAND_ALLOWLIST: Tuple[str, ...] = (
    "python",
    "python3",
    "python3.11",
    "python3.12",
    "node",
    "deno",
    "bun",
    "uvx",
    "uv",
    "ruby",
    "java",
    "dotnet",
    "go",
    "mcp-server",
)

_VERSIONED_PYTHON = re.compile(r"python3\.\d{1,2}")


def launcher_allowed(name: str, trusted: Iterable[str]) -> bool:
    """Is ``name`` an allowlisted launcher? (WO-R3.2)

    A versioned CPython (``python3.13``) is the same program as ``python3`` and is what a
    ``python``/``python3`` launcher resolves to on Homebrew, Debian 13 and the python.org
    installers; it is accepted whenever ``python`` or ``python3`` is allowlisted, instead of
    hard-coding the minor versions a given host happened to ship. On Windows the ``.exe``
    suffix is ignored.
    """
    lowered = (name or "").strip().lower()
    if os.name == "nt" and lowered.endswith(".exe"):
        lowered = lowered[:-4]
    names = {str(item).strip().lower() for item in trusted}
    if lowered in names:
        return True
    return bool(_VERSIONED_PYTHON.fullmatch(lowered)) and bool(names & {"python", "python3"})


BLOCKED_HOSTNAMES: Tuple[str, ...] = (
    "localhost",
    "localhost.localdomain",
    "metadata",
    "metadata.google.internal",
    "instance-data",
)

_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)

_SHELL_METACHARS = re.compile(r"[;&|`$<>\n\r\\]")
#: WO-R3.2: on Windows the backslash is the path separator, not an escape; cmd.exe's own
#: metacharacters (``^``, ``%``) are refused instead.
_SHELL_METACHARS_WINDOWS = re.compile(r"[;&|`$<>\n\r^%]")


def split_command(target: str) -> List[str]:
    """Split a declared stdio command the way this OS writes paths (WO-R3.2).

    POSIX ``shlex`` treats ``C:\\Python\\python.exe`` as escapes and returned
    ``C:Pythonpython.exe``; on Windows the command is split without escape processing and only
    surrounding double quotes are removed.
    """
    if os.name != "nt":
        return shlex.split(target)
    parts = shlex.split(target, posix=False)
    return [part[1:-1] if len(part) >= 2 and part[0] == part[-1] == '"' else part for part in parts]


def shell_metacharacters(target: str) -> bool:
    return bool((_SHELL_METACHARS_WINDOWS if os.name == "nt" else _SHELL_METACHARS).search(target))
_ALLOWED_SCHEMES = ("http", "https")

#: Interpreter flags that execute code supplied on the command line (or open an
#: interactive session).  An MCP server declaration never needs them.
DANGEROUS_ARG_FLAGS: Tuple[str, ...] = (
    "-c", "--code", "--command",
    "-e", "--eval", "-p", "--print",
    "--require", "-r", "--import", "--loader", "--experimental-loader",
    "--inspect", "--inspect-brk", "-i", "--interactive", "--exec", "--system",
)
_SHORT_FLAG_CLUSTER = re.compile(r"^-[A-Za-z]{1,6}$")

#: Mandatory native options that no environment whitelist may re-enable: they change the
#: loader/exec path of the child before its own code runs.
_FORBIDDEN_ENV_KEYS = frozenset(
    {
        "LD_PRELOAD", "LD_LIBRARY_PATH", "LD_AUDIT", "LD_DEBUG",
        "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH",
        "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
        "NODE_OPTIONS", "NODE_PATH", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS",
        "BASH_ENV", "ENV", "IFS",
    }
)

#: Environment variables that never reach a third-party server process.
SENSITIVE_ENV_PREFIXES: Tuple[str, ...] = (
    "AWS_", "AZURE_", "AZ_", "GCP_", "GOOGLE_", "OCI_",
    "OPENAI_", "ANTHROPIC_", "OPENROUTER_", "HUGGINGFACE_", "HF_",
    "GITHUB_", "GITLAB_", "GH_", "DATABASE_", "DB_", "REDIS_",
    "SMTP_", "MAIL_", "SENDGRID_", "STRIPE_", "SLACK_", "DISCORD_",
    "NAVER_", "KAKAO_", "TWILIO_", "TELEGRAM_", "PICKLE_",
)
_SENSITIVE_ENV_NAMES = frozenset(
    {
        "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "DATABASE_URL",
        "REDIS_URL", "SECRET_KEY", "PRIVATE_KEY", "APPROVAL_SECRET", "AGCORE_APPROVAL_SECRET",
        "CREDENTIAL_SCOPES_JSON", "CREDENTIAL_SECRETS_JSON", "TRUSTED_PROXY_SECRET",
        "AUTHORIZATION", "COOKIE", "SESSION", "PASSWORD", "API_KEY", "TOKEN", "ACCESS_KEY",
    }
)
_SENSITIVE_ENV_SUFFIXES = ("_TOKEN", "_SECRET", "_PASSWORD", "_PASSWD", "_API_KEY", "_CREDENTIAL", "_CREDENTIALS")

#: Variables a server process may inherit (a launcher needs no more than these).
SAFE_ENV_KEYS = frozenset(
    {
        "PATH", "HOME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
        "TZ", "TERM", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC",
        "PYTHONIOENCODING", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE", "PYTHONUTF8",
        "NODE_ENV", "VIRTUAL_ENV", "CONDA_PREFIX",
    }
)
_MAX_RESOLVED_ADDRESSES = 16


class MCPSecurityError(ValueError):
    """A server declaration violates the isolation/egress policy."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(code if not detail else f"{code}: {detail}")


def _is_blocked_ip(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return False
    if address.is_loopback or address.is_private or address.is_link_local or address.is_reserved:
        return True
    if address.is_multicast or address.is_unspecified:
        return True
    return any(address in network for network in _BLOCKED_NETWORKS)


def resolve_host_addresses(host: str, *, port: Optional[int] = None) -> List[str]:
    """Resolve ``host`` to every address it currently points at (FIX-02 P1).

    Used to judge the *real* destination instead of the URL string: a name that looks
    public but resolves to ``127.0.0.1`` / ``169.254.169.254`` / an RFC1918 address is an
    SSRF, and DNS rebinding must be re-checked at connect time as well as at declaration
    time.  Returns an empty list when the name does not resolve at all.
    """
    name = (host or "").strip().strip("[]")
    if not name:
        return []
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        pass
    else:
        return [str(ip)]
    try:
        infos = socket.getaddrinfo(name, port or 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return []
    addresses: List[str] = []
    for info in infos[:_MAX_RESOLVED_ADDRESSES]:
        try:
            address = str(ipaddress.ip_address(info[4][0].split("%")[0]))
        except (IndexError, ValueError):  # pragma: no cover - defensive
            continue
        if address not in addresses:
            addresses.append(address)
    return addresses


def _blocked_resolved_address(
    host: str, *, port: Optional[int] = None, resolver: Optional[Callable[..., List[str]]] = None,
) -> Optional[str]:
    addresses = resolver(host) if resolver is not None else resolve_host_addresses(host, port=port)
    for address in addresses:
        if _is_blocked_ip(address):
            return address
    return None


def validate_endpoint(
    url: str,
    *,
    allowed_hosts: Iterable[str] = (),
    allow_private_network: bool = False,
    resolve_dns: bool = True,
    resolver: Optional[Callable[..., List[str]]] = None,
) -> str:
    """Validate an HTTP(S) MCP endpoint against the egress policy (SSRF defence).

    Beyond scheme/userinfo/allowlist checks this resolves the host and refuses it when any
    address it points at is loopback, private, link-local, multicast, reserved or a known
    cloud metadata address.  ``allow_private_network=True`` is the explicit test/local
    opt-in and is never the default.  A host that does not resolve is refused at connect
    time (:func:`assert_egress_target`), not silently trusted here, so a declaration can
    still be stored while its DNS is temporarily unavailable.
    """
    target = (url or "").strip()
    if not target:
        raise MCPSecurityError("mcp_target_required")
    parts = urlsplit(target)
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        raise MCPSecurityError("mcp_scheme_not_allowed", parts.scheme or "<none>")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise MCPSecurityError("mcp_host_required")
    if parts.username or parts.password:
        raise MCPSecurityError("mcp_url_credentials_forbidden")
    if host in BLOCKED_HOSTNAMES:
        raise MCPSecurityError("mcp_private_endpoint_blocked", host)
    allowlist = {str(item).strip().lower() for item in allowed_hosts if str(item).strip()}
    if allowlist and host not in allowlist and not any(host.endswith("." + item) for item in allowlist):
        raise MCPSecurityError("mcp_host_not_allowlisted", host)
    if not allow_private_network and _is_blocked_ip(host):
        raise MCPSecurityError("mcp_private_endpoint_blocked", host)
    if not allow_private_network and resolve_dns:
        blocked = _blocked_resolved_address(host, port=parts.port, resolver=resolver)
        if blocked is not None:
            raise MCPSecurityError("mcp_private_endpoint_blocked", f"{host} -> {blocked}")
    return target


def assert_egress_target(
    url: str,
    *,
    allowed_hosts: Iterable[str] = (),
    allow_private_network: bool = False,
    resolver: Optional[Callable[..., List[str]]] = None,
) -> str:
    """Re-validate an endpoint immediately before a request (DNS-rebinding defence).

    Redirects are refused by the transport itself: an MCP endpoint answers JSON-RPC, so a
    ``3xx`` is treated as an attempted egress pivot instead of being followed.
    """
    target = validate_endpoint(
        url, allowed_hosts=allowed_hosts, allow_private_network=allow_private_network,
    )
    if not allow_private_network:
        parts = urlsplit(target)
        host = (parts.hostname or "").lower()
        addresses = resolver(host) if resolver is not None else resolve_host_addresses(host, port=parts.port)
        if not addresses:
            raise MCPSecurityError("mcp_host_unresolvable", host)
        for address in addresses:
            if _is_blocked_ip(address):
                raise MCPSecurityError("mcp_private_endpoint_blocked", f"{host} -> {address}")
    return target


#: Directories a stdio launcher may be resolved from (absolute-path allowlist, FIX-04).
#: ``PATH`` of the parent process is deliberately *not* one of them: an attacker who can
#: prepend a directory to PATH must not be able to choose the interpreter an MCP server runs.
_STATIC_TRUSTED_BIN_DIRS: Tuple[str, ...] = (
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/local/sbin",
    "/usr/sbin",
    "/sbin",
    "/opt/homebrew/bin",
    "/opt/local/bin",
)


def trusted_bin_dirs(extra: Iterable[str] = ()) -> Tuple[str, ...]:
    """Absolute directories an MCP stdio launcher may live in.

    The running interpreter's own directory is trusted as well (it is the deployment's
    interpreter, not a directory chosen by a request), plus whatever an operator adds.
    """
    dirs: List[str] = []
    candidates = list(_STATIC_TRUSTED_BIN_DIRS)
    candidates.append(os.path.dirname(os.path.realpath(sys.executable)))
    candidates.append(os.path.dirname(os.path.abspath(sys.executable)))
    candidates.extend(str(item) for item in extra if str(item).strip())
    for item in candidates:
        cleaned = os.path.realpath(os.path.expanduser(str(item).strip())) if str(item).strip() else ""
        if cleaned and os.path.isdir(cleaned) and cleaned not in dirs:
            dirs.append(cleaned)
    return tuple(dirs)


def _under_dirs(path: str, dirs: Sequence[str]) -> bool:
    real = os.path.realpath(path)
    for directory in dirs:
        base = os.path.realpath(directory)
        if real == base or real.startswith(base.rstrip(os.sep) + os.sep):
            return True
    return False


def resolve_executable(
    argv0: str,
    *,
    allowlist: Iterable[str] = (),
    search_path: Optional[Mapping[str, str]] = None,
    trusted_dirs: Optional[Iterable[str]] = None,
    require_trusted_dir: bool = True,
) -> str:
    """Resolve a stdio launcher to its real absolute path and check it against the allowlist.

    FIX-04 closes the gaps of a plain ``PATH`` lookup:

    * a **relative** launcher (``./python``, ``bin/python``, ``../x/python``) is refused;
    * a bare name is searched only in :func:`trusted_bin_dirs`, never in the caller's
      ``PATH`` (a request can no longer pick the interpreter by prepending a directory);
    * the resolved file must still be an allowlisted interpreter name (a symlink or
      shadowing wrapper that points at ``/bin/sh`` is refused) and must live in a trusted
      directory.
    """
    declared = (argv0 or "").strip()
    if not declared:
        raise MCPSecurityError("mcp_command_required")
    if "\x00" in declared or "\n" in declared or "\r" in declared:
        raise MCPSecurityError("mcp_command_invalid", "control character")
    trusted = {str(item).strip().lower() for item in (allowlist or DEFAULT_COMMAND_ALLOWLIST) if str(item).strip()}
    declared_name = os.path.basename(declared).lower()
    if not launcher_allowed(declared_name, trusted):
        raise MCPSecurityError("mcp_command_not_allowlisted", declared_name)
    has_separator = os.sep in declared or (os.altsep is not None and os.altsep in declared)
    if has_separator and not os.path.isabs(declared):
        # A relative program path is resolved against the (attacker-influenced) cwd.
        raise MCPSecurityError("mcp_command_relative_path_forbidden", declared[:120])
    dirs = tuple(trusted_dirs) if trusted_dirs is not None else trusted_bin_dirs()
    if has_separator:
        resolved = os.path.realpath(declared)
    else:
        resolved = ""
        names = [declared]
        if os.name == "nt" and not os.path.splitext(declared)[1]:
            names += [declared + ext for ext in (".exe", ".cmd", ".bat")]  # PATHEXT, fixed order
        for directory in dirs:
            candidate = next((os.path.join(directory, name) for name in names
                              if os.path.isfile(os.path.join(directory, name))), "")
            if candidate and os.access(candidate, os.X_OK):
                resolved = os.path.realpath(candidate)
                break
        if not resolved and search_path:
            # Explicit injection is only honoured for a trusted caller (tests); the value
            # is still filtered through the same trusted-directory check below.
            found = shutil.which(declared, path=search_path.get("PATH"))
            resolved = os.path.realpath(found) if found else ""
        if not resolved:
            raise MCPSecurityError("mcp_command_not_found", declared_name)
    if not os.path.isfile(resolved):
        raise MCPSecurityError("mcp_command_not_a_file", resolved[:200])
    if not os.access(resolved, os.X_OK):
        raise MCPSecurityError("mcp_command_not_executable", resolved[:200])
    resolved_name = os.path.basename(resolved).lower()
    # A symlink/shadow that resolves to a different, non-allowlisted program is refused.
    if not launcher_allowed(resolved_name, trusted):
        raise MCPSecurityError("mcp_command_path_escape", f"{declared_name} -> {resolved_name}")
    if require_trusted_dir and not _under_dirs(resolved, dirs):
        raise MCPSecurityError("mcp_command_untrusted_location", resolved[:200])
    return resolved


_PATH_ESCAPE = re.compile(r"(^|/)\.\.(/|$)")


def validate_exec_arguments(
    argv: Sequence[str],
    *,
    script_roots: Iterable[str] = (),
    protected: Optional[Iterable[str]] = None,
) -> None:
    """Refuse inline-code flags, path-escaping arguments and protected-path arguments.

    Beyond ``-c`` / ``-e`` / ``--eval`` style inline execution this refuses an argument that
    walks out of its directory (``../``), uses a home shortcut (``~``), carries control
    characters, or names an existing script outside the declared ``script_roots``.

    WO-INT-01 Mandatory #4 also covers the two *path* allowlists an MCP declaration carries:

    * the declared ``script_roots`` themselves are checked with :func:`protected_overlap`,
      so a root that is, contains or lives inside a protected tree (the repository root, a
      parent mount, a symlink to one) is refused instead of authorising scripts there;
    * an **argument** that names an absolute path (``/x/y`` or ``--config=/x/y``) is resolved
      and refused when it overlaps a protected path - a declared argument is a declaration to
      read that file, and ``data/*.db``, credentials or another workspace must not be named.
    """
    roots: List[str] = []
    for item in script_roots:
        if not str(item or "").strip():
            continue
        roots.append(validate_allowed_root(item, role="script_roots"))
    for argument in argv:
        text = str(argument or "").strip()
        if "\x00" in text or "\n" in text or "\r" in text:
            raise MCPSecurityError("mcp_command_invalid", "control character in argument")
        if text.startswith("~"):
            raise MCPSecurityError("mcp_command_path_escape", text[:120])
        if _PATH_ESCAPE.search(text):
            raise MCPSecurityError("mcp_command_path_escape", text[:120])
        candidate_value = text.split("=", 1)[-1] if text.startswith("-") else text
        if candidate_value and os.path.isabs(candidate_value):
            overlap = protected_overlap(candidate_value, protected)
            if overlap is not None:
                raise MCPSecurityError(
                    "mcp_command_path_forbidden",
                    f"{os.path.realpath(candidate_value)[:160]} ({overlap})",
                )
        if not text.startswith("-") and roots:
            candidate = text.split("=", 1)[-1]
            if os.path.exists(candidate):
                real = os.path.realpath(candidate)
                if not any(real == root or real.startswith(root.rstrip(os.sep) + os.sep) for root in roots):
                    raise MCPSecurityError("mcp_command_script_outside_root", real[:200])
        lowered = text.lower()
        if not lowered.startswith("-"):
            continue
        flag = lowered.split("=", 1)[0]
        if flag in DANGEROUS_ARG_FLAGS:
            raise MCPSecurityError("mcp_command_inline_code_forbidden", flag)
        if _SHORT_FLAG_CLUSTER.match(lowered) and any(ch in lowered for ch in "cepir"):
            raise MCPSecurityError("mcp_command_inline_code_forbidden", lowered)



def validate_command(
    command: str,
    *,
    allowlist: Iterable[str] = (),
    extra_env_denied: Sequence[str] = (),
    check_executable: bool = True,
    trusted_dirs: Optional[Iterable[str]] = None,
    script_roots: Iterable[str] = (),
    protected: Optional[Iterable[str]] = None,
) -> str:
    """Validate a stdio command: trusted launcher only, no shell, no inline code.

    Checks, in order: shell metacharacters, argv shape, the launcher's *resolved* real path
    against the interpreter allowlist (symlink/path escape), and dangerous interpreter flags
    (``-c``/``-e``/``--eval``/``-m``-style inline execution and interactive sessions).
    """
    target = (command or "").strip()
    if not target:
        raise MCPSecurityError("mcp_command_required")
    if shell_metacharacters(target):
        raise MCPSecurityError("mcp_command_shell_forbidden", target[:80])
    try:
        argv = split_command(target)
    except ValueError as exc:
        raise MCPSecurityError("mcp_command_unparsable", str(exc)) from exc
    if not argv:
        raise MCPSecurityError("mcp_command_required")
    launcher = os.path.basename(argv[0]).lower()
    trusted = {str(item).strip().lower() for item in (allowlist or DEFAULT_COMMAND_ALLOWLIST) if str(item).strip()}
    if not launcher_allowed(launcher, trusted):
        raise MCPSecurityError("mcp_command_not_allowlisted", launcher)
    validate_exec_arguments(argv[1:], script_roots=script_roots, protected=protected)
    for denied in extra_env_denied:
        if not str(denied).strip():
            raise MCPSecurityError("mcp_command_env_denied_invalid")
    if check_executable:
        resolve_executable(argv[0], allowlist=trusted, trusted_dirs=trusted_dirs)
    return target


# --------------------------------------------------------------------------------------
# FIX-04: platform sandbox capability + working-directory containment
# --------------------------------------------------------------------------------------
@dataclasses.dataclass(frozen=True)
class SandboxCapability:
    """What the host can actually enforce for a third-party stdio server process."""

    platform: str
    mechanism: Optional[str] = None
    network_isolation: bool = False
    filesystem_isolation: bool = False
    process_isolation: bool = False
    detail: str = ""

    @property
    def available(self) -> bool:
        return bool(self.mechanism)

    @property
    def confines_reads(self) -> bool:
        """FIX-02: only a mechanism that confines *file reads* may run stdio."""
        return bool(self.mechanism) and bool(self.filesystem_isolation)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "platform": self.platform,
            "mechanism": self.mechanism,
            "network_isolation": self.network_isolation,
            "filesystem_isolation": self.filesystem_isolation,
            "process_isolation": self.process_isolation,
            "available": self.available,
            "detail": self.detail,
        }


_SANDBOX_CACHE: Optional[SandboxCapability] = None


def _which(name: str) -> Optional[str]:
    for directory in trusted_bin_dirs(("/usr/local/bin", "/usr/bin", "/bin", "/sbin")):
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.realpath(candidate)
    return None


def _unshare_usable() -> bool:
    """True only when an unprivileged network namespace can actually be created here."""
    executable = _which("unshare")
    if executable is None:
        return False
    try:
        completed = subprocess.run(
            [executable, "--user", "--map-root-user", "--net", "true"],
            capture_output=True, timeout=3, check=False,
        )
        return completed.returncode == 0
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - platform dependent
        return False


#: Read-only system paths a launcher genuinely needs.  Everything else on the host - the
#: repository, ``data/*.db``, credentials, other workspaces - is deliberately absent from a
#: sandboxed child (FIX-02): a third-party MCP server must not be able to read them.
_MINIMAL_READ_PATHS: Tuple[str, ...] = (
    "/usr/lib",
    "/usr/lib64",
    "/usr/local/lib",
    "/usr/share/zoneinfo",
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/passwd",
    "/etc/group",
    "/etc/nsswitch.conf",
    "/etc/localtime",
    "/etc/ssl/certs",
    "/etc/ca-certificates",
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/hostname",
)

#: Host paths a stdio child must never be able to read, whatever it was asked to expose.
#: The list is checked twice: while building the allowlist and again right before the bind.
_PROTECTED_SUFFIX_PATHS: Tuple[str, ...] = (
    "/.ssh",
    "/.aws",
    "/.gnupg",
    "/.config",
    "/.netrc",
    "/.git-credentials",
    "/.docker",
    "/.kube",
)
_PROTECTED_FILES: Tuple[str, ...] = ("/etc/shadow", "/etc/gshadow", "/etc/sudoers")


def protected_paths() -> Tuple[str, ...]:
    """Paths no MCP child may read: repo data, credentials, workspace roots, home secrets.

    ``AGCORE_MCP_PROTECTED_PATHS`` (``os.pathsep``-separated) adds deployment-specific
    roots; the repository's own ``data/`` directory and the managed workspace root are
    always included because that is where checkpoints, ledgers and user documents live.
    """
    roots: List[str] = []
    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    roots.append(os.path.join(repo_root, "data"))
    for env_key in ("AGCORE_WORKSPACE_ROOT", "AGCORE_R2_WORKSPACE_ROOT"):
        value = (os.environ.get(env_key) or "").strip()
        if value:
            roots.append(os.path.expanduser(value))
    roots.append(os.path.join(repo_root, "workspace"))
    extra = (os.environ.get("AGCORE_MCP_PROTECTED_PATHS") or "").strip()
    if extra:
        roots.extend(item.strip() for item in extra.split(os.pathsep) if item.strip())
    home = os.path.expanduser("~")
    if home and home != "~":
        roots.extend(home + suffix for suffix in _PROTECTED_SUFFIX_PATHS)
    roots.extend(_PROTECTED_FILES)
    cleaned: List[str] = []
    for item in roots:
        real = os.path.realpath(item)
        if real and real not in cleaned:
            cleaned.append(real)
    return tuple(cleaned)


def protected_overlap(path: str, protected: Optional[Iterable[str]] = None) -> Optional[str]:
    """How ``path`` overlaps a protected root, or ``None`` when it is disjoint (FIX-05).

    An exact/prefix test alone only catches a declared path *inside* a protected tree.  A
    declared root that is an **ancestor** of one (the repository root, ``/``, a bind of the
    whole home directory) exposes the protected tree just as well through a parent mount,
    and a symlink does the same while its spelling looks harmless.  Every declared path is
    therefore resolved with :func:`os.path.realpath` first and then compared in both
    directions:

    * ``"protected"`` - the path *is* a protected root;
    * ``"descendant"`` - the path lies inside a protected root;
    * ``"ancestor"``   - a protected root lies inside the path (a parent mount);
    * ``None``         - disjoint, safe to expose.
    """
    real = os.path.realpath(str(path or "")) if str(path or "").strip() else ""
    if not real:
        return None
    roots = tuple(protected) if protected is not None else protected_paths()
    for item in roots:
        base = os.path.realpath(str(item or "")) if str(item or "").strip() else ""
        if not base:
            continue
        if real == base:
            return "protected"
        if real.startswith(base.rstrip(os.sep) + os.sep):
            return "descendant"
        if base.startswith(real.rstrip(os.sep) + os.sep):
            return "ancestor"
    return None


def assert_not_protected(
    path: str,
    protected: Optional[Iterable[str]] = None,
    *,
    allow_ancestor: bool = False,
) -> str:
    """Refuse a path that overlaps a protected root (``mcp_resource_path_forbidden``).

    Returns the real (symlink-resolved) path so a caller binds exactly what was checked.
    """
    real = os.path.realpath(os.path.expanduser(str(path or "")))
    overlap = protected_overlap(real, protected)
    if overlap is None or (overlap == "ancestor" and allow_ancestor):
        return real
    raise MCPSecurityError("mcp_resource_path_forbidden", f"{real[:180]} ({overlap})")


def validate_resource_root(path: str, *, protected: Optional[Iterable[str]] = None) -> str:
    """A declared ``resource_roots`` entry must be absolute and disjoint from protection.

    Used at server-registration time, so it also works for a directory an operator has not
    created yet: the protected comparison is on the resolved absolute path, and the
    existence of a declared root is re-checked when the sandbox is built.
    """
    text = str(path or "").strip()
    if not text:
        raise MCPSecurityError("mcp_resource_path_missing", "")
    if not os.path.isabs(os.path.expanduser(text)):
        raise MCPSecurityError("mcp_resource_path_relative_forbidden", text[:180])
    return assert_not_protected(text, protected)


def validate_allowed_root(
    path: str,
    *,
    role: str = "allowed_paths",
    protected: Optional[Iterable[str]] = None,
) -> str:
    """Any other *declared* path allowlist entry (WO-INT-01 Mandatory #4).

    ``resource_roots``, ``working_dir`` and ``workdir_root`` were already checked; an MCP
    declaration carries more allowlists that grant a child process access to a directory:

    * ``script_roots`` - arguments may name a script only inside these;
    * ``trusted_bin_dirs`` - the launcher is resolved here;
    * an API-discovered ``allowed_paths`` list, which is the same shape.

    Every one of them goes through the same rule as a resource root: absolute, and disjoint
    from every protected path in **both** directions (the path itself, inside one, or a parent
    that carries one).  ``role`` names the list in the error, so a refusal says which
    declaration granted the path.  Returns the real (symlink-resolved) path.
    """
    text = str(path or "").strip()
    if not text:
        raise MCPSecurityError("mcp_allowed_path_missing", role)
    if not os.path.isabs(os.path.expanduser(text)):
        raise MCPSecurityError("mcp_allowed_path_relative_forbidden", f"{role}: {text[:160]}")
    real = os.path.realpath(os.path.expanduser(text))
    overlap = protected_overlap(real, protected)
    if overlap is not None:
        raise MCPSecurityError("mcp_resource_path_forbidden", f"{role}: {real[:160]} ({overlap})")
    return real


#: Top-level merged-/usr compatibility links recreated inside the bwrap sandbox.
_MERGED_USR_LINKS = ("/lib", "/lib64", "/lib32", "/bin", "/sbin")


def _python_runtime_dirs(executable: str, resolved: str) -> List[str]:
    """The standard library of a Python launcher that lives outside ``/usr`` (WO-R3.2).

    A venv only holds site-packages; its stdlib and ``libpython`` stay in the base install
    named by ``pyvenv.cfg`` (``home = <base>/bin``). On Debian that base is ``/usr`` and was
    already exposed, but a Homebrew, python.org, pyenv or conda interpreter keeps it in
    ``<base>/lib``; without it every sandboxed Python server aborted at start-up (macOS).
    """
    name = os.path.basename(resolved or executable).lower()
    if not (name in ("python", "python3") or _VERSIONED_PYTHON.fullmatch(name)):
        return []
    bases: List[str] = []
    cfg = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(executable))), "pyvenv.cfg")
    if os.path.isfile(cfg):
        try:
            for line in open(cfg, encoding="utf-8", errors="replace"):
                key, sep, value = line.partition("=")
                if sep and key.strip().lower() == "home" and value.strip():
                    bases.append(os.path.dirname(os.path.realpath(value.strip())))
        except OSError:
            pass
    if resolved:
        bases.append(os.path.dirname(os.path.dirname(resolved)))
    runtime = [os.path.join(base, "lib") for base in bases if os.path.isdir(os.path.join(base, "lib"))]
    if platform.system() == "Darwin":
        # A framework launcher can resolve into Resources/Python.app. Expose the selected
        # install's launcher directory, stdlib and binary, not the whole Frameworks tree.
        for candidate in (resolved, *bases):
            if not candidate:
                continue
            for version in Path(candidate).parents:
                if version.parent.name == "Versions" and version.parent.parent.name == "Python.framework":
                    runtime.extend(str(directory) for directory in (version / "bin", version / "lib")
                                   if directory.is_dir())
                    library = version / "Python"
                    if library.is_file():
                        runtime.append(str(library))
                    break
    return runtime


def sandbox_read_paths(
    executable: str,
    *,
    extra_read: Iterable[str] = (),
    protected: Optional[Iterable[str]] = None,
) -> Tuple[str, ...]:
    """The minimal set of host paths a sandboxed stdio child may read (FIX-02/FIX-05).

    Only the launcher's own directory, the shared library/runtime directories and a short
    list of system configuration *files* are exposed.  An explicitly declared resource
    root is honoured only when it exists and neither *is*, *contains* nor is *contained by* a
    protected path (after symlink resolution); a declaration that does is refused
    (``mcp_resource_path_forbidden``) instead of being silently included, so a parent
    directory can no longer be mounted to reach ``data/*.db``, credentials or another
    workspace underneath it.
    """
    blocked = tuple(protected) if protected is not None else protected_paths()
    candidates: List[str] = []
    resolved_executable = os.path.realpath(executable) if executable else ""
    if resolved_executable:
        candidates.append(os.path.dirname(resolved_executable))
    if executable:
        # WO-INT-03: bwrap execs the *unresolved* launcher. A virtualenv's bin/python is a
        # symlink into /usr/bin, so exposing only the resolved directory left the venv (its
        # bin/ entry point and site-packages) outside the sandbox and every stdio server
        # died with "execvp ... No such file". Expose the venv root read-only.
        venv_root = os.path.dirname(os.path.dirname(os.path.abspath(executable)))
        if os.path.isfile(os.path.join(venv_root, "pyvenv.cfg")):
            candidates.append(venv_root)
        candidates.extend(_python_runtime_dirs(executable, resolved_executable))
    candidates.extend(_MINIMAL_READ_PATHS)
    for item in extra_read:
        text = str(item or "").strip()
        if not text:
            continue
        real = os.path.realpath(os.path.expanduser(text))
        if not os.path.exists(real):
            raise MCPSecurityError("mcp_resource_path_missing", real[:200])
        assert_not_protected(real, blocked)
        candidates.append(real)
    exposed: List[str] = []
    for item in candidates:
        real = os.path.realpath(item)
        if real in exposed or not os.path.exists(real):
            continue
        # WO-INT-01 Mandatory #4: the final allowlist is filtered in both directions, so a
        # candidate that *is*, lives inside, or is a parent of a protected root never
        # reaches the sandbox argv.  Declared roots were already refused (above); this also
        # covers the launcher directory and the fixed system list.
        if _under_dirs(real, blocked) or protected_overlap(real, blocked) is not None:
            continue
        exposed.append(real)
    return tuple(exposed)


def unsandboxed_stdio_forbidden_in_production() -> bool:
    """True when an unsandboxed stdio opt-in must be refused outright (FIX-02).

    ``production``/``prod``/``live`` never accept the test/local escape hatch, whatever the
    server declaration or the environment variable says.
    """
    try:
        from app.config import settings

        environment = str(getattr(settings, "ENVIRONMENT", "") or "")
    except Exception:  # noqa: BLE001 - a missing config module is not a production claim
        environment = os.environ.get("AGCORE_ENV", "")
    return environment.strip().lower() in ("production", "prod", "live")


def probe_sandbox(*, refresh: bool = False) -> SandboxCapability:
    """Probe the host for a sandbox that can isolate a stdio MCP server (FIX-04/FIX-02).

    A mechanism only counts when it can cut **network** access *and* confine **file reads**.
    ``unshare`` gives a network namespace but leaves the whole host file system readable, and
    ``firejail`` needs an operator-reviewed profile before its read rules can be trusted, so
    neither is reported as read-confining: stdio then stays disabled (fail-closed) instead
    of handing a third-party server the repository, credentials and databases.  The result
    is cached: probing spawns a process and must not happen on every call.
    """
    global _SANDBOX_CACHE
    if _SANDBOX_CACHE is not None and not refresh:
        return _SANDBOX_CACHE
    system = platform.system().lower()
    result: SandboxCapability
    if system == "linux":
        if _which("bwrap"):
            result = SandboxCapability(
                platform=system, mechanism="bwrap", network_isolation=True,
                filesystem_isolation=True, process_isolation=True,
            )
        elif _which("firejail"):
            result = SandboxCapability(
                platform=system, mechanism="firejail", network_isolation=True,
                filesystem_isolation=False, process_isolation=True,
                detail="firejail needs an reviewed profile for read isolation",
            )
        elif _unshare_usable():
            result = SandboxCapability(
                platform=system, mechanism="unshare", network_isolation=True,
                filesystem_isolation=False, process_isolation=True,
                detail="network namespace only; host file system stays readable",
            )
        else:
            result = SandboxCapability(
                platform=system, detail="no bwrap/usable user+net namespace",
            )
    elif system == "darwin":
        executable = _which("sandbox-exec")
        result = SandboxCapability(
            platform=system, mechanism="sandbox-exec" if executable else None,
            network_isolation=bool(executable), filesystem_isolation=bool(executable),
            process_isolation=False,
            detail="" if executable else "sandbox-exec unavailable",
        )
    elif system == "windows":
        result = SandboxCapability(
            platform=system, detail="job objects confine resources but not network/file system",
        )
    else:
        result = SandboxCapability(platform=system or "unknown", detail="unsupported platform")
    _SANDBOX_CACHE = result
    return result


def _windows() -> bool:
    return os.name == "nt"


def stdio_allowed_without_sandbox(*, allow_unsandboxed: Optional[bool] = None) -> bool:
    """Whether stdio may run without a sandbox.  Default: never (fail-closed).

    The only opt-in is explicit: ``allow_unsandboxed=True`` on the server declaration / client
    (test and local-development use) or ``AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED=true`` in the
    process environment.  Neither is derived from a request, and **production never accepts
    either** (FIX-02): there the answer is always ``False``.
    """
    if unsandboxed_stdio_forbidden_in_production():
        return False
    if _windows():
        # WO-R3.2: Windows has no read-confining sandbox and no POSIX process groups, so even the
        # development opt-in is refused there (the child could not be confined or reaped).
        return False
    if allow_unsandboxed is not None:
        return bool(allow_unsandboxed)
    return str(os.environ.get("AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED", "")).strip().lower() in (
        "1", "true", "yes", "on",
    )


def build_sandboxed_argv(
    capability: SandboxCapability,
    executable: str,
    argv: Sequence[str],
    *,
    workdir: str,
    allow_network: bool = False,
    read_only_paths: Iterable[str] = (),
    protected: Optional[Iterable[str]] = None,
) -> List[str]:
    """Wrap ``executable + argv`` with the probed sandbox (FIX-04, FIX-02 confidentiality).

    The child sees a **minimal** file system: the launcher's directory, the runtime/library
    directories and a short list of system configuration files, plus its own private work
    directory (read-write).  A host-wide ``--ro-bind / /`` is gone: it let every stdio server
    read the repository, ``data/*.db``, credentials and every other workspace.

    ``read_only_paths`` adds explicitly declared resource roots; a path that resolves inside
    :func:`protected_paths` is refused.  Raises ``MCPSecurityError("mcp_sandbox_unavailable")``
    when there is no mechanism that also confines reads - a caller that reaches this point
    must fail closed instead of spawning a raw process.
    """
    if not capability.confines_reads:
        raise MCPSecurityError(
            "mcp_sandbox_read_isolation_unavailable",
            capability.detail or capability.mechanism or capability.platform,
        )
    work = os.path.realpath(workdir)
    blocked = tuple(protected) if protected is not None else protected_paths()
    if protected_overlap(work, blocked) is not None:  # pragma: no cover - the caller's root
        raise MCPSecurityError("mcp_resource_path_forbidden", work[:200])
    exposed = sandbox_read_paths(executable, extra_read=read_only_paths, protected=blocked)
    if capability.mechanism == "bwrap":
        bwrap = _which("bwrap")
        if bwrap is None:  # pragma: no cover - probe/exec race
            raise MCPSecurityError("mcp_sandbox_unavailable", "bwrap")
        wrapper = [
            bwrap, "--die-with-parent", "--new-session",
            "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
            "--dev", "/dev", "--proc", "/proc",
            "--tmpfs", "/tmp",
        ]
        for path in exposed:
            wrapper.extend(["--ro-bind", path, path])
        # WO-INT-03: on merged-/usr hosts (Debian 12, Raspberry Pi OS) /lib, /bin, ... are
        # symlinks into /usr. The ELF interpreter is addressed as /lib/ld-linux-*.so, so without
        # the link every dynamically linked launcher fails with "execvp: No such file".
        for link in _MERGED_USR_LINKS:
            if os.path.islink(link):
                wrapper.extend(["--symlink", os.readlink(link), link])
        wrapper.extend(["--bind", work, work, "--chdir", work])
        if not allow_network:
            wrapper.append("--unshare-net")
        return wrapper + [executable, *argv]
    if capability.mechanism == "sandbox-exec":
        sandbox = _which("sandbox-exec")
        if sandbox is None:  # pragma: no cover
            raise MCPSecurityError("mcp_sandbox_unavailable", "sandbox-exec")
        network = "(allow network-outbound)" if allow_network else "(deny network*)"
        reads = "".join(
            f'(allow file-read* (subpath "{path}"))' if os.path.isdir(path)
            else f'(allow file-read* (literal "{path}"))'
            for path in exposed
        )
        # Framework Python canonicalizes its launcher directory with realpath(). Permit
        # metadata for the exact ancestors only. Content access still uses the filtered roots.
        launcher = Path(executable).absolute()
        resolved_launcher = launcher.resolve()
        metadata = ""
        if "Python.framework" in resolved_launcher.parts:
            ancestors = list(dict.fromkeys((*launcher.parents, *resolved_launcher.parents)))
            metadata = "".join(
                f'(allow file-read-metadata (literal "{path}"))'
                for path in ancestors if path != Path("/") and protected_overlap(str(path), blocked) is None
            )
        # dyld reads the root entry; the isolated work directory is the child's cwd.
        profile = (
            "(version 1)(deny default)(allow process-exec)(allow process-fork)"
            + '(allow file-read* (literal "/"))'
            + metadata
            + reads
            + '(allow file-read* file-write* (subpath "' + work + '"))'
            + network
        )
        return [sandbox, "-p", profile, executable, *argv]
    raise MCPSecurityError(
        "mcp_sandbox_read_isolation_unavailable", capability.mechanism or "unknown",
    )


def validate_workdir(
    path: Optional[str],
    *,
    root: Optional[str] = None,
    protected: Optional[Iterable[str]] = None,
) -> Optional[str]:
    """An explicitly configured working directory must be absolute, inside ``root`` and
    disjoint from every protected path (FIX-05).

    The working directory is bound read-write into the sandbox, so a declaration that names
    a protected root, a directory inside one, or a parent of one (which would carry
    ``data/*.db`` / credentials / other workspaces along with it) is refused with
    ``mcp_resource_path_forbidden``.  Symlinks are resolved before the comparison.
    """
    if not path:
        return None
    if not os.path.isabs(path):
        raise MCPSecurityError("mcp_workdir_relative_forbidden", path[:160])
    real = os.path.realpath(path)
    if root and not _under_dirs(real, [os.path.realpath(root)]):
        raise MCPSecurityError("mcp_workdir_outside_root", real[:200])
    assert_not_protected(real, protected)
    if not os.path.isdir(real):
        raise MCPSecurityError("mcp_workdir_not_a_directory", real[:200])
    return real


def create_sandbox_workdir(
    *,
    root: Optional[str] = None,
    prefix: str = "mcp-",
    protected: Optional[Iterable[str]] = None,
) -> str:
    """Create a private per-server working directory (0700) for the child process.

    A root that *is* a protected path or lies inside one is refused: the private directory
    would be created in the middle of checkpoints, databases or user documents.
    """
    base = os.path.realpath(root) if root else None
    if base is not None and not os.path.isdir(base):
        raise MCPSecurityError("mcp_workdir_root_missing", base[:200])
    if base is not None:
        overlap = protected_overlap(base, protected)
        if overlap in ("protected", "descendant"):
            raise MCPSecurityError("mcp_resource_path_forbidden", f"{base[:180]} ({overlap})")
    created = tempfile.mkdtemp(prefix=prefix, dir=base)
    return assert_not_protected(created, protected, allow_ancestor=True)


def resolve_pinned_address(
    url: str,
    *,
    resolver: Optional[Callable[..., List[str]]] = None,
    allowed_hosts: Iterable[str] = (),
    allow_private_network: bool = False,
) -> Optional[str]:
    """Resolve an endpoint to **one** vetted IP that the connection must use (FIX-03).

    Returning the address lets the transport connect to exactly the IP that was checked, so
    a second DNS answer (DNS rebinding / TOCTOU) cannot redirect the request after the
    policy check.  ``None`` means pinning is disabled (explicit private-network opt-in).
    """
    if allow_private_network:
        return None
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise MCPSecurityError("mcp_host_required")
    addresses = resolver(host) if resolver is not None else resolve_host_addresses(host, port=parts.port)
    if not addresses:
        raise MCPSecurityError("mcp_host_unresolvable", host)
    allowed = [address for address in addresses if not _is_blocked_ip(address)]
    if not allowed:
        raise MCPSecurityError("mcp_private_endpoint_blocked", f"{host} -> {addresses[0]}")
    return allowed[0]


def is_sensitive_env_key(key: str) -> bool:
    """True for variables that carry a secret or change the loader and must never reach a child."""
    name = str(key or "").strip().upper()
    if not name:
        return True
    if name in _FORBIDDEN_ENV_KEYS:
        return True
    if name in _SENSITIVE_ENV_NAMES:
        return True
    if any(name.startswith(prefix) for prefix in SENSITIVE_ENV_PREFIXES):
        return True
    return any(name.endswith(suffix) for suffix in _SENSITIVE_ENV_SUFFIXES)


def sanitize_child_env(
    env: Optional[Mapping[str, str]] = None,
    *,
    extra_allow: Iterable[str] = (),
    base: Optional[Mapping[str, str]] = None,
) -> Dict[str, str]:
    """Build the environment of a server process from a whitelist (FIX-02 P1).

    With ``env=None`` the process inherits only :data:`SAFE_ENV_KEYS` from the current
    environment.  An explicit ``env`` may add variables, but every key is still filtered:\n    ``OPENAI_API_KEY``, ``GITHUB_TOKEN``, ``AWS_*``, ``DATABASE_URL`` and the credential /
    approval secrets of this service never reach a third-party MCP server.
    """
    allow = {str(item).strip().upper() for item in extra_allow if str(item).strip()}
    allowed_keys = SAFE_ENV_KEYS | allow
    source = base if base is not None else os.environ
    result: Dict[str, str] = {}
    for key in allowed_keys:
        value = source.get(key)
        if value is not None and not is_sensitive_env_key(key):
            result[key] = str(value)
    for key, value in (env or {}).items():
        name = str(key or "").strip()
        if not name or name.upper() in _FORBIDDEN_ENV_KEYS or is_sensitive_env_key(name):
            continue
        if name.upper() not in allowed_keys:
            continue
        result[name] = str(value)
    result.setdefault("PATH", source.get("PATH") or "/usr/local/bin:/usr/bin:/bin")
    return result


def limit_child_process(
    *,
    cpu_seconds: Optional[int] = None,
    address_space_bytes: Optional[int] = None,
    max_open_files: Optional[int] = None,
) -> Callable[[], None]:
    """Return a ``preexec_fn`` that caps a child process (POSIX only, no-op elsewhere)."""
    def _apply() -> None:  # pragma: no cover - runs in the forked child
        try:
            import resource
        except ImportError:
            return
        for name, limit in (
            ("RLIMIT_CPU", cpu_seconds),
            ("RLIMIT_AS", address_space_bytes),
            ("RLIMIT_NOFILE", max_open_files),
            ("RLIMIT_CORE", 0),
        ):
            which = getattr(resource, name, None)
            if which is None or limit is None:
                continue
            try:
                soft, hard = resource.getrlimit(which)
                target = int(limit)
                if hard != resource.RLIM_INFINITY:
                    target = min(target, hard)
                resource.setrlimit(which, (target, hard))
            except (ValueError, OSError):  # pragma: no cover - best effort per limit
                continue

    return _apply


def mask_endpoint(value: str) -> str:
    """Render an endpoint for diagnostics: no userinfo, no query secrets, no env values."""
    target = (value or "").strip()
    if not target:
        return ""
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{6,}", r"\1[REDACTED]", target)
    text = re.sub(r"(?i)((?:token|key|secret|password|sig|signature)=)[^&\s]+", r"\1[REDACTED]", text)
    parts = urlsplit(text) if "://" in text else None
    if parts is not None and (parts.username or parts.password):
        netloc = parts.hostname or ""
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        text = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return text[:300]


class MCPServerAccess:
    """Who a server belongs to (``None`` means 'platform-wide' for that dimension)."""

    __slots__ = ("tenant_id", "owner_id", "service_id", "shared")

    def __init__(
        self,
        *,
        tenant_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        service_id: Optional[str] = None,
        shared: bool = False,
    ) -> None:
        self.tenant_id = tenant_id
        self.owner_id = owner_id
        self.service_id = service_id
        self.shared = bool(shared)

    def as_dict(self) -> dict:
        return {
            "tenant_id": self.tenant_id,
            "owner_id": self.owner_id,
            "service_id": self.service_id,
            "shared": self.shared,
        }

    def matches(self, context: Optional[ExecutionContext]) -> bool:
        if self.shared or context is None:
            return True
        if self.tenant_id is not None and str(self.tenant_id) != str(context.tenant_id):
            return False
        if self.owner_id is not None and str(self.owner_id) != str(context.owner_id):
            return False
        if self.service_id is not None and context.service_id is not None and str(self.service_id) != str(context.service_id):
            return False
        return True


def server_access_allowed(access: MCPServerAccess, context: Optional[ExecutionContext]) -> bool:
    return access.matches(context)


def assert_server_access(access: MCPServerAccess, context: Optional[ExecutionContext], *, server_id: str = "?") -> None:
    if not access.matches(context):
        raise ScopeViolation("mcp_server_not_accessible", detail=f"{server_id}: scope mismatch")


#: Roles that may never act as an interactive approver or as an MCP administrator.
MANAGEMENT_TOOL_ROLES = frozenset({"service", "tool", "ai", "assistant", "automation", "system", "guest"})


def require_mcp_admin(scope: Any, *, environment: Optional[str] = None) -> None:
    """Server registration/removal/global settings are administrator actions, always.

    Unlike the R2 admin gate this is *not* relaxed for ordinary users in development:
    managing MCP servers is what grants everyone else new tools, so the credential must be
    administrative wherever the process runs.

    The single exception is the local operator credential (``auth_source="dev_local"``: the
    in-process ASGI TestClient, or a developer's process that runs with no auth gate
    configured), and only outside production.  A reverse-proxy request is labelled
    ``trusted_proxy`` in every environment — production or not (QP-11) — so a proxied
    ``role=user`` never reaches this gate's exception.  A delegated ``credential_scope``
    principal - the shape a real client presents - must always carry the
    ``admin``/``admiral`` role.
    """
    from app.config import settings

    if not getattr(scope, "authenticated", False):
        raise ScopeViolation("unauthenticated_scope")
    role = str(getattr(scope, "role", "") or "").lower()
    if role in ("admin", "admiral"):
        return
    auth_source = str(getattr(scope, "auth_source", "") or "")
    production = str(getattr(settings, "ENVIRONMENT", "") or "").lower() in ("production", "prod", "live")
    if auth_source == "dev_local" and not production:
        return
    raise ScopeViolation("mcp_admin_required", detail=f"role={role or 'unknown'}")


def scope_for_declaration(
    tenant_id: Optional[str],
    owner_id: Optional[str],
    service_id: Optional[str],
    *,
    shared: bool = False,
) -> MCPServerAccess:
    return MCPServerAccess(
        tenant_id=tenant_id, owner_id=owner_id, service_id=service_id, shared=shared,
    )


def access_from_mapping(payload: Mapping[str, Any]) -> MCPServerAccess:
    return MCPServerAccess(
        tenant_id=payload.get("tenant_id"),
        owner_id=payload.get("owner_id"),
        service_id=payload.get("service_id"),
        shared=bool(payload.get("shared", False)),
    )

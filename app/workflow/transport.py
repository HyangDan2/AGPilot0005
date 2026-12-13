"""FIX-03 Real MCP transports (JSON-RPC 2.0).

Two transports implement the MCP client side without the optional ``mcp`` SDK, which is
not installed in the R3 environment:

``StdioMCPClient``
    Spawns the server with :func:`asyncio.create_subprocess_exec` and speaks
    newline-delimited JSON-RPC on stdin/stdout (``initialize`` ->
    ``notifications/initialized`` -> ``tools/list`` / ``tools/call`` /
    ``resources/*`` / ``prompts/*``).  Closing terminates the process (SIGTERM) and kills
    it if it does not exit.

``StreamableHTTPMCPClient``
    POSTs JSON-RPC to one endpoint with ``httpx.AsyncClient``, accepts either a JSON body
    or a ``text/event-stream`` response, carries the ``Mcp-Session-Id`` returned by
    ``initialize`` on every later request (and the ``MCP-Protocol-Version`` header), and
    ``DELETE``s the session when it closes.

Both raise :class:`MCPTransportError` (or :class:`MCPTransportTimeout` for a lost answer)
so the manager can degrade a server instead of crashing a workflow.  The module holds no
credentials: an :class:`CredentialStore` reference is resolved by
``app.workflow.mcp`` and passed in as a header mapping.
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
from collections import deque
from contextlib import asynccontextmanager
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence

from app.workflow.isolation import (
    MCPSecurityError,
    SandboxCapability,
    assert_egress_target,
    build_sandboxed_argv,
    create_sandbox_workdir,
    limit_child_process,
    mask_endpoint,
    probe_sandbox,
    resolve_executable,
    resolve_pinned_address,
    sanitize_child_env,
    split_command,
    stdio_allowed_without_sandbox,
    unsandboxed_stdio_forbidden_in_production,
    validate_allowed_root,
    validate_exec_arguments,
    validate_workdir,
)

__all__ = [
    "MCPTransportError",
    "MCPTransportTimeout",
    "JsonRpcSession",
    "StdioMCPClient",
    "StreamableHTTPMCPClient",
    "PROTOCOL_VERSION",
    "CLIENT_INFO",
]

PROTOCOL_VERSION = "2025-11-25"
_SUPPORTED_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", PROTOCOL_VERSION}
CLIENT_INFO: Dict[str, str] = {"name": "agcore-r3-workflow", "version": "1.0.0"}


class MCPTransportError(RuntimeError):
    """A JSON-RPC level failure (transport closed, server error, malformed frame)."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


class MCPTransportTimeout(MCPTransportError):
    """The request was sent but no answer arrived: the remote side may have run it."""

    def __init__(self, detail: str = "") -> None:
        super().__init__("mcp_timeout", detail)


class JsonRpcSession:
    """Bookkeeping shared by both transports (ids, initialize handshake state)."""

    def __init__(self) -> None:
        self._next_id = 100
        self.initialized = False
        self.server_info: Dict[str, Any] = {}
        self.server_capabilities: Dict[str, Any] = {}
        self.protocol_version: Optional[str] = None
        self.on_list_changed = None
        self.on_disconnect = None

    def next_id(self) -> int:
        self._next_id += 1
        return self._next_id

    @staticmethod
    def initialize_params() -> Dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"roots": {"listChanged": False}, "sampling": {}},
            "clientInfo": dict(CLIENT_INFO),
        }

    def accept_initialize(self, result: Any) -> None:
        if not isinstance(result, Mapping):
            raise MCPTransportError("invalid_initialize_result", type(result).__name__)
        self.protocol_version = str(result.get("protocolVersion") or PROTOCOL_VERSION)
        if self.protocol_version not in _SUPPORTED_VERSIONS:
            raise MCPTransportError("mcp_protocol_version_unsupported", self.protocol_version)
        self.server_info = dict(result.get("serverInfo") or {})
        self.server_capabilities = dict(result.get("capabilities") or {})
        self.initialized = True

    @property
    def tool_notifications(self) -> bool:
        tools = self.server_capabilities.get("tools")
        return isinstance(tools, Mapping) and tools.get("listChanged") is True

    def receive(self, message: Mapping[str, Any]) -> None:
        if ("id" not in message and message.get("method") == "notifications/tools/list_changed"
                and self.tool_notifications and self.on_list_changed is not None):
            self.on_list_changed()

    def disconnected(self) -> None:
        if self.on_disconnect is not None:
            self.on_disconnect()

    @staticmethod
    def raise_for_error(message: Mapping[str, Any]) -> None:
        error = message.get("error")
        if not error:
            return
        if isinstance(error, Mapping):
            code = str(error.get("code") or "mcp_server_error")
            detail = str(error.get("message") or "")[:400]
        else:  # pragma: no cover - nonconforming server
            code, detail = "mcp_server_error", str(error)[:400]
        raise MCPTransportError(f"mcp_rpc_{code}", detail)


async def _list_all_tools(request) -> Sequence[Mapping[str, Any]]:
    tools = []
    params = {}
    seen = set()
    while True:
        page = await request("tools/list", params)
        entries = page.get("tools")
        if not isinstance(entries, list):
            raise MCPTransportError("mcp_invalid_tool_catalogue", "missing tools array")
        tools.extend(entries)
        if "nextCursor" not in page:
            return tools
        cursor = page["nextCursor"]
        if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 1024:
            raise MCPTransportError("mcp_invalid_tool_catalogue", "invalid pagination cursor")
        seen.add(cursor)
        params = {"cursor": cursor}


def _text_content(payload: Any) -> Any:
    """Normalise an MCP ``tools/call`` result into plain Python data.

    The wire format is ``{"content":[{"type":"text","text":"..."}], "isError": bool}``.
    Text parts that contain JSON are decoded so the trajectory stays structured; anything
    else keeps the raw envelope.
    """
    if not isinstance(payload, Mapping):
        return payload
    if payload.get("isError"):
        raise MCPTransportError("mcp_tool_error", jsonlib_dumps(payload.get("content"))[:400])
    content = payload.get("content")
    if not isinstance(content, list):
        return dict(payload)
    if len(content) == 1 and isinstance(content[0], Mapping) and content[0].get("type") == "text":
        text = content[0].get("text")
        if isinstance(text, str):
            stripped = text.strip()
            if stripped[:1] in ("{", "["):
                try:
                    return json.loads(stripped)
                except json.JSONDecodeError:
                    return text
            return text
    return {"content": list(content), "structuredContent": payload.get("structuredContent")}


def jsonlib_dumps(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):  # pragma: no cover - defensive
        return str(value)


class StdioMCPClient:
    """MCP client over a child process' stdin/stdout (newline-delimited JSON-RPC).

    FIX-02/FIX-04 process isolation:

    * the launcher is resolved to its **real absolute path** from a trusted directory
      allowlist (a relative path, a shadowing ``PATH`` entry or a symlink to another program
      is refused);
    * dangerous inline-execution flags (``-c``/``-e``/``--eval`` …) and path-escaping
      arguments (``../``, ``~``, scripts outside ``script_roots``) are refused;
    * the child gets a **sanitized environment** (whitelist, no ``*_API_KEY`` / ``AWS_*`` /
      ``DATABASE_URL`` / loader variables / this service's credentials) instead of the
      parent's ``os.environ``;
    * it runs in a **fresh private working directory** (not the process cwd) under the
      probed platform sandbox.  The sandbox must confine **file reads**: only the launcher's
      directory, the runtime/library directories, a short list of system configuration files
      and explicitly declared resource roots are visible (a host-wide ``--ro-bind /`` is
      gone), so the repository, ``data/*.db``, credentials and other workspaces stay
      unreadable.  When no read-confining sandbox exists the client refuses to start unless
      the caller made an explicit test-only opt-in (``allow_unsandboxed_stdio=True``), and
      production refuses that opt-in outright;
    * it runs in its own session/process group (``start_new_session=True``) with optional
      rlimits, and closing kills the whole group, so a server that forked children cannot
      outlive the workflow.
    """

    def __init__(
        self,
        command: str,
        *,
        timeout_seconds: float = 15.0,
        env: Optional[Mapping[str, str]] = None,
        cwd: Optional[str] = None,
        workdir_root: Optional[str] = None,
        max_stderr_lines: int = 200,
        command_allowlist: Iterable[str] = (),
        env_allowlist: Iterable[str] = (),
        start_new_session: bool = True,
        memory_limit_bytes: Optional[int] = 2 * 1024 * 1024 * 1024,
        max_open_files: int = 1024,
        sandbox: Optional[SandboxCapability] = None,
        require_sandbox: bool = True,
        allow_unsandboxed_stdio: Optional[bool] = None,
        allow_network: bool = False,
        script_roots: Iterable[str] = (),
        trusted_bin_dirs: Optional[Iterable[str]] = None,
        read_only_paths: Iterable[str] = (),
        protected_paths: Optional[Iterable[str]] = None,
    ) -> None:
        self.command = command
        self.timeout = float(timeout_seconds)
        self._env = dict(env) if env else None
        self._cwd = cwd
        self._workdir_root = workdir_root
        self._max_stderr_lines = max_stderr_lines
        self._command_allowlist = tuple(command_allowlist or ())
        self._env_allowlist = tuple(env_allowlist or ())
        self._start_new_session = bool(start_new_session)
        self._memory_limit_bytes = memory_limit_bytes
        self._max_open_files = max_open_files
        self._sandbox = sandbox
        self._require_sandbox = bool(require_sandbox)
        self._allow_unsandboxed = allow_unsandboxed_stdio
        self._allow_network = bool(allow_network)
        self._script_roots = tuple(str(item) for item in script_roots if str(item).strip())
        self._trusted_bin_dirs = tuple(trusted_bin_dirs or ()) or None
        #: FIX-02: explicitly declared resource roots the child may read (nothing else).
        self._read_only_paths = tuple(str(item) for item in read_only_paths if str(item).strip())
        self._protected_paths = tuple(protected_paths) if protected_paths is not None else None
        self.session = JsonRpcSession()
        self._process: Optional[asyncio.subprocess.Process] = None
        self._pgid: Optional[int] = None
        self._stderr: Deque[str] = deque(maxlen=max_stderr_lines)
        self._stderr_task: Optional[asyncio.Task] = None
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        self._reader_task: Optional[asyncio.Task] = None
        self._pending: Dict[int, asyncio.Future] = {}
        self.resolved_command: Optional[str] = None
        #: The private working directory the child runs in (created on first start).
        self.workdir: Optional[str] = None
        self._owns_workdir = False
        #: The sandbox that was actually applied (``None`` when running unsandboxed).
        self.applied_sandbox: Optional[str] = None
        #: Exit status of the server process once :meth:`close` returned (None = still running).
        self.returncode: Optional[int] = None

    def sandbox_report(self) -> Dict[str, Any]:
        capability = self._sandbox or probe_sandbox()
        return {
            **capability.as_dict(),
            "confines_reads": capability.confines_reads,
            "applied": self.applied_sandbox,
            "unsandboxed_opt_in": bool(stdio_allowed_without_sandbox(allow_unsandboxed=self._allow_unsandboxed))
            and not capability.confines_reads,
            "read_only_paths": list(self._read_only_paths),
        }

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    # -- lifecycle ---------------------------------------------------------------------
    @property
    def pid(self) -> Optional[int]:
        return self._process.pid if self._process is not None else None

    @property
    def stderr_tail(self) -> List[str]:
        return list(self._stderr)

    async def _ensure_process(self) -> asyncio.subprocess.Process:
        if self._process is not None and self._process.returncode is None:
            return self._process
        argv = split_command(self.command)  # WO-R3.2: Windows paths
        if not argv:
            raise MCPTransportError("mcp_command_required")
        capability = self._sandbox or probe_sandbox()
        self._sandbox = capability
        # FIX-02: the sandbox must confine *reads* too.  A mechanism that only cuts the
        # network (``unshare``) or that needs an operator-reviewed profile (``firejail``)
        # leaves the host file system readable, so it does not count as isolation here.
        if not capability.confines_reads:
            if unsandboxed_stdio_forbidden_in_production() and (
                self._allow_unsandboxed is not None
                or str(os.environ.get("AGCORE_MCP_STDIO_ALLOW_UNSANDBOXED", "")).strip().lower() in ("1", "true", "yes", "on")
            ):
                # FIX-02: production refuses an unsandboxed opt-in outright - a declaration
                # cannot turn it into one, and neither can the process environment.
                raise MCPTransportError(
                    "mcp_unsandboxed_stdio_forbidden",
                    "production requires a read-confining sandbox for stdio servers",
                )
            if not stdio_allowed_without_sandbox(allow_unsandboxed=self._allow_unsandboxed):
                # FIX-04: no verifiable isolation -> no process.  A test/local deployment
                # must opt in explicitly; nothing in a request can turn this on.
                raise MCPTransportError(
                    "mcp_sandbox_unavailable",
                    f"{capability.platform}: {capability.detail or 'no read-confining sandbox'}"
                    " (set allow_unsandboxed_stdio for tests)",
                )
        try:
            validate_exec_arguments(argv[1:], script_roots=self._script_roots,
                                    protected=self._protected_paths)
            # WO-INT-01 Mandatory #4: the declared launcher directories are an allowed path
            # list too; a directory that overlaps a protected root never gets used.
            for directory in self._trusted_bin_dirs or ():
                validate_allowed_root(directory, role="trusted_bin_dirs", protected=self._protected_paths)
            executable = resolve_executable(
                argv[0], allowlist=self._command_allowlist or None,
                trusted_dirs=self._trusted_bin_dirs,
            )
            workdir = validate_workdir(
                self._cwd, root=self._workdir_root, protected=self._protected_paths,
            )
        except MCPSecurityError as exc:
            raise MCPTransportError(exc.code, str(exc)) from exc
        if workdir is None:
            try:
                workdir = create_sandbox_workdir(
                    root=self._workdir_root, protected=self._protected_paths,
                )
                self._owns_workdir = True
            except (MCPSecurityError, OSError) as exc:
                raise MCPTransportError("mcp_workdir_unavailable", str(exc)) from exc
        self.workdir = workdir
        self.resolved_command = executable
        env = sanitize_child_env(self._env, extra_allow=self._env_allowlist)
        if capability.confines_reads:
            try:
                # WO-R3.1 WO-07: the server's own script(s) named in its configured command must be
                # readable inside the sandbox (otherwise python exits 2 with "can't open file").
                # A script under a protected path is refused by sandbox_read_paths, by name.
                scripts = tuple(
                    os.path.realpath(os.path.join(workdir, a) if not os.path.isabs(a) else a)
                    for a in argv[1:]
                    if isinstance(a, str) and not a.startswith("-")
                    and os.path.isfile(os.path.join(workdir, a) if not os.path.isabs(a) else a)
                )
                launch = build_sandboxed_argv(
                    capability, executable, argv[1:], workdir=workdir, allow_network=self._allow_network,
                    read_only_paths=tuple(self._read_only_paths or ()) + scripts, protected=self._protected_paths,
                )
            except MCPSecurityError as exc:
                raise MCPTransportError(exc.code, str(exc)) from exc
            program, program_args = launch[0], launch[1:]
            self.applied_sandbox = capability.mechanism
        else:
            program, program_args = executable, list(argv[1:])
            self.applied_sandbox = None
        kwargs: Dict[str, Any] = {}
        if os.name == "posix":
            kwargs["start_new_session"] = self._start_new_session
            cpu_seconds = int(max(30.0, self.timeout * 10))
            kwargs["preexec_fn"] = limit_child_process(
                cpu_seconds=cpu_seconds,
                address_space_bytes=self._memory_limit_bytes,
                max_open_files=self._max_open_files,
            )
        try:
            self._process = await asyncio.create_subprocess_exec(
                program, *program_args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=workdir,
                **kwargs,
            )
        except (OSError, ValueError) as exc:
            raise MCPTransportError("mcp_command_failed", f"{argv[0]}: {type(exc).__name__}") from exc
        if self._process.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(self._process.stderr))
        try:
            self._pgid = os.getpgid(self._process.pid)
        except (ProcessLookupError, OSError):  # pragma: no cover - already gone
            self._pgid = self._process.pid
        return self._process

    def _signal_group(self, process: asyncio.subprocess.Process, sig: int) -> None:
        """Signal the child's whole process group (it runs in its own session)."""
        pgid = self._pgid
        if os.name == "posix" and self._start_new_session and pgid and pgid != os.getpgid(0):
            try:
                os.killpg(pgid, sig)
                return
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            process.send_signal(sig)
        except (ProcessLookupError, RuntimeError):
            pass

    def _kill_group_remainder(self) -> None:
        """Kill anything the server left behind in its own process group."""
        pgid = self._pgid
        if os.name != "posix" or not self._start_new_session or not pgid:
            return
        if pgid == os.getpgid(0):  # pragma: no cover - never signal ourselves
            return
        try:
            os.killpg(pgid, getattr(signal, "SIGKILL", signal.SIGTERM))
        except (ProcessLookupError, PermissionError, OSError):
            pass

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        try:
            while True:
                line = await stream.readline()
                if not line:
                    return
                self._stderr.append(line.decode("utf-8", "replace").rstrip("\n")[:400])
        except Exception:  # noqa: BLE001 - diagnostics only
            return

    async def initialize(self) -> Dict[str, Any]:
        result = await self._request("initialize", self.session.initialize_params())
        self.session.accept_initialize(result)
        await self._notify("notifications/initialized", {})
        return self.session.server_info

    async def close(self) -> None:
        process = self._process
        self._process = None
        if self._reader_task is not None:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
            self._reader_task = None
        if process is None:
            return
        try:
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()
        except Exception:  # noqa: BLE001
            pass
        if process.returncode is None:
            self._signal_group(process, signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), timeout=3.0)
            except (asyncio.TimeoutError, ProcessLookupError):
                self._signal_group(process, getattr(signal, "SIGKILL", signal.SIGTERM))
                try:
                    await asyncio.wait_for(process.wait(), timeout=3.0)
                except asyncio.TimeoutError:  # pragma: no cover
                    pass
        # A server that forked helpers cannot outlive the workflow: clean the group.
        self._kill_group_remainder()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            self._stderr_task = None
        self.returncode = process.returncode
        if self._owns_workdir and self.workdir:
            try:
                import shutil

                shutil.rmtree(self.workdir, ignore_errors=True)
            except OSError:  # pragma: no cover - best effort cleanup
                pass
            self._owns_workdir = False
            self.workdir = None

    # -- frames ------------------------------------------------------------------------
    async def _write(self, payload: Mapping[str, Any]) -> None:
        async with self._start_lock:
            process = await self._ensure_process()
            if self._reader_task is None:
                self._reader_task = asyncio.create_task(self._read_replies(process))
        if process.stdin is None:  # pragma: no cover - subprocess without stdin
            raise MCPTransportError("mcp_stdin_unavailable")
        blob = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            process.stdin.write(blob)
            try:
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise MCPTransportError("mcp_stdin_closed", type(exc).__name__) from exc

    async def _read_replies(self, process: asyncio.subprocess.Process) -> None:
        failure = MCPTransportError("mcp_stream_closed")
        try:
            while line := await process.stdout.readline():
                if not line.strip():
                    continue
                message = _decode_frame(line)
                if message is None:
                    failure = MCPTransportError("mcp_invalid_frame")
                    break
                self.session.receive(message)
                reply_id = message.get("id")
                pending = self._pending.get(reply_id) if type(reply_id) is int else None
                if pending is not None and not pending.done():
                    pending.set_result(message)
        except (OSError, ValueError):
            failure = MCPTransportError("mcp_invalid_frame")
        finally:
            for pending in self._pending.values():
                if not pending.done():
                    pending.set_exception(failure)
            self.session.disconnected()

    async def _send(self, payload: Mapping[str, Any], *, expect_id: Optional[int]) -> Dict[str, Any]:
        if expect_id is None:
            await self._write(payload)
            return {}
        pending = asyncio.get_running_loop().create_future()
        self._pending[expect_id] = pending
        try:
            await self._write(payload)
            message = await asyncio.wait_for(pending, timeout=self.timeout)
            self.session.raise_for_error(message)
            result = message.get("result")
            if not isinstance(result, dict):
                raise MCPTransportError("mcp_invalid_frame", "expected JSON-RPC result object")
            return result
        except asyncio.TimeoutError as exc:
            raise MCPTransportTimeout(f"{payload.get('method')} after {self.timeout}s") from exc
        finally:
            self._pending.pop(expect_id, None)
            # A broken write can race EOF before the request starts waiting.
            if pending.done() and not pending.cancelled():
                pending.exception()

    async def _request(self, method: str, params: Mapping[str, Any]) -> Any:
        request_id = self.session.next_id()
        message = await self._send(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)},
            expect_id=request_id,
        )
        return message

    async def _notify(self, method: str, params: Mapping[str, Any]) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": dict(params)}, expect_id=None)

    # -- MCP surface -------------------------------------------------------------------
    async def list_tools(self) -> Sequence[Mapping[str, Any]]:
        return await _list_all_tools(self._request)

    async def list_resources(self) -> Sequence[Mapping[str, Any]]:
        result = await self._request("resources/list", {})
        return list((result or {}).get("resources") or ())

    async def list_prompts(self) -> Sequence[Mapping[str, Any]]:
        result = await self._request("prompts/list", {})
        return list((result or {}).get("prompts") or ())

    async def read_resource(self, uri: str) -> Any:
        result = await self._request("resources/read", {"uri": uri})
        return result

    async def get_prompt(self, name: str, arguments: Optional[Mapping[str, Any]] = None) -> Any:
        return await self._request("prompts/get", {"name": name, "arguments": dict(arguments or {})})

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        return _text_content(await self.call_tool_result(name, arguments))

    async def call_tool_result(self, name: str, arguments: Mapping[str, Any]) -> Any:
        return await self._request("tools/call", {"name": name, "arguments": dict(arguments or {})})

    async def ping(self) -> bool:
        try:
            await self._request("ping", {})
        except MCPTransportError:
            return False
        return True


class _PinnedNetworkBackend:  # pragma: no cover - thin httpcore adapter
    """``httpcore`` network backend that dials one already-vetted IP (FIX-03).

    Only the TCP peer is replaced.  The request URL keeps the original hostname, so the
    ``Host`` header and the TLS SNI/certificate name stay the declared endpoint while the
    socket cannot be re-resolved to an internal address between the policy check and the
    connection (DNS rebinding / TOCTOU).
    """

    def __init__(self, pinned_ip: str, port: int) -> None:
        import httpcore

        self._ip = pinned_ip
        self._port = int(port)
        self._backend = httpcore.AnyIOBackend()

    async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
        if int(port) != self._port:
            raise ConnectionError("pinned_port_mismatch")
        return await self._backend.connect_tcp(
            self._ip, port, timeout=timeout, local_address=local_address, socket_options=socket_options,
        )

    async def connect_unix_socket(self, path=None, timeout=None, socket_options=None):
        raise ConnectionError("unix_socket_not_allowed")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class StreamableHTTPMCPClient:
    """MCP ``streamable-http`` client (JSON body or SSE framed JSON-RPC).

    FIX-03 egress hardening, applied identically to **every** verb (POST / GET / DELETE):

    * the endpoint is re-validated (scheme, host allowlist) and resolved **once** before each
      request; the connection is pinned to the vetted IP while the URL hostname is kept for
      the ``Host`` header and TLS SNI (no DNS rebinding window);
    * redirects are never followed — a ``3xx`` is reported as ``mcp_redirect_blocked``
      instead of becoming an egress pivot, on POST and DELETE alike;
    * the client ignores proxy environment variables (``trust_env=False``), so
      ``HTTP(S)_PROXY`` cannot route an MCP call around the egress policy.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float = 15.0,
        headers: Optional[Mapping[str, str]] = None,
        client: Any = None,
        allow_private_network: bool = False,
        allowed_hosts: Iterable[str] = (),
        validate_target: bool = True,
        pin_resolved_address: bool = True,
    ) -> None:
        self.url = url
        self.timeout = float(timeout_seconds)
        self.session = JsonRpcSession()
        self._headers = {str(k): str(v) for k, v in (headers or {}).items()}
        self._client = client
        self._owns_client = client is None
        self._allow_private_network = bool(allow_private_network)
        self._allowed_hosts = tuple(allowed_hosts or ())
        self._validate_target = bool(validate_target)
        self._pin_resolved_address = bool(pin_resolved_address)
        self.session_id: Optional[str] = None
        self._notification_task: Optional[asyncio.Task] = None
        #: The IP the last request was actually dialled at (diagnostics / tests).
        self.last_pinned_ip: Optional[str] = None

    async def _http(self) -> Any:
        if self._client is None:
            import httpx

            # Redirects are refused and proxies are ignored: neither can move an MCP call
            # off the vetted destination.
            self._client = httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=False, trust_env=False,
            )
        return self._client

    async def _egress_plan(self) -> Optional[str]:
        """Return the IP to dial, or ``None`` when pinning does not apply."""
        if not self._validate_target or not self._owns_client or not self._pin_resolved_address:
            return None
        try:
            from app.workflow.isolation import validate_endpoint

            # String-level policy first (scheme / userinfo / host allowlist), then exactly
            # one DNS resolution whose answer is pinned for the request.
            await asyncio.to_thread(
                validate_endpoint, self.url,
                allowed_hosts=self._allowed_hosts,
                allow_private_network=self._allow_private_network,
                resolve_dns=False,
            )
            return await asyncio.to_thread(
                resolve_pinned_address, self.url,
                allowed_hosts=self._allowed_hosts,
                allow_private_network=self._allow_private_network,
            )
        except MCPSecurityError as exc:
            raise MCPTransportError("mcp_egress_blocked", exc.code) from exc

    def _request_headers(self) -> Dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": self.session.protocol_version or PROTOCOL_VERSION,
        }
        headers.update(self._headers)
        if self.session_id:
            headers["mcp-session-id"] = self.session_id
        return headers

    async def initialize(self) -> Dict[str, Any]:
        request_id = self.session.next_id()
        result, response_headers = await self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": "initialize", "params": self.session.initialize_params()},
            request_id=request_id,
        )
        self.session.accept_initialize(result)
        session_id = _header(response_headers, "mcp-session-id")
        if session_id:
            self.session_id = session_id
        # The spec's notification carries no id; servers that answer it with 202 are fine.
        await self._post(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, request_id=None,
        )
        if self.session.tool_notifications:
            self._notification_task = asyncio.create_task(self._listen_for_notifications())
        return self.session.server_info

    async def close(self) -> None:
        if self._notification_task is not None:
            self._notification_task.cancel()
            await asyncio.gather(self._notification_task, return_exceptions=True)
            self._notification_task = None
        try:
            # A session teardown is an outbound call too: same egress policy, same 3xx ban.
            await self._send("DELETE")
        except Exception:  # noqa: BLE001 - cleanup must never raise
            pass
        finally:
            if self._owns_client and self._client is not None:
                try:
                    await self._client.aclose()
                except Exception:  # noqa: BLE001
                    pass
                self._client = None
            self.session_id = None

    # -- transport ---------------------------------------------------------------------
    async def _send(self, method: str, payload: Optional[Mapping[str, Any]] = None, *, request_id: Optional[int] = None) -> tuple:
        import httpx

        pinned_ip = await self._egress_plan()
        self.last_pinned_ip = pinned_ip
        headers = self._request_headers()
        try:
            if pinned_ip is not None:
                response = await self._pinned_request(method, pinned_ip, payload, headers)
            else:
                client = await self._http()
                response = await client.request(
                    method, self.url,
                    json=(dict(payload) if payload is not None else None),
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise MCPTransportTimeout(f"{method} after {self.timeout}s") from exc
        except asyncio.TimeoutError as exc:
            raise MCPTransportTimeout(f"{method} after {self.timeout}s") from exc
        except MCPTransportError:
            raise
        except Exception as exc:  # noqa: BLE001 - httpcore + httpx share the error vocabulary
            raise MCPTransportError("mcp_http_error", type(exc).__name__) from exc

        if 300 <= int(response.status_code) < 400:
            location = response.headers.get("location") or ""
            raise MCPTransportError("mcp_redirect_blocked", mask_endpoint(location)[:120])
        if response.status_code >= 500:
            raise MCPTransportError("mcp_http_unavailable", f"status={response.status_code}")
        if response.status_code >= 400:
            raise MCPTransportError("mcp_http_rejected", f"status={response.status_code}")
        if request_id is None or method != "POST":
            return {}, response.headers
        content_type = (response.headers.get("content-type") or "").lower()
        if "text/event-stream" in content_type:
            result = _parse_sse_result(response.text, request_id, self.session)
            return result, response.headers
        try:
            message = response.json()
        except ValueError as exc:
            raise MCPTransportError("mcp_invalid_frame", response.text[:200]) from exc
        if isinstance(message, list):
            for item in message:
                if isinstance(item, Mapping):
                    self.session.receive(item)
            message = next((item for item in message if isinstance(item, Mapping) and item.get("id") == request_id), None)
        if not isinstance(message, Mapping) or message.get("id") != request_id:
            raise MCPTransportError("mcp_invalid_frame", "response_without_matching_id")
        self.session.raise_for_error(message)
        result = message.get("result")
        if not isinstance(result, dict):
            raise MCPTransportError("mcp_invalid_frame", "expected JSON-RPC result object")
        return result, response.headers

    async def _listen_for_notifications(self) -> None:
        import httpx

        try:
            pinned = await self._egress_plan()
            headers = {**self._request_headers(), "accept": "text/event-stream"}
            if pinned:
                stream = self._pinned_stream("GET", pinned, None, headers, read_timeout=None)
            else:
                client = await self._http()
                stream = client.stream("GET", self.url, headers=headers,
                                       timeout=httpx.Timeout(self.timeout, read=None))
            async with stream as response:
                status = response.status if pinned else response.status_code
                if status == 405:
                    return  # POST response streams remain supported on servers without GET
                headers = dict(response.headers) if pinned else response.headers
                media_type = headers.get(b"content-type", b"").decode() if pinned else headers.get("content-type", "")
                if status != 200 or "text/event-stream" not in media_type.lower():
                    raise MCPTransportError("mcp_notification_stream_unavailable")
                chunks = response.aiter_stream() if pinned else response.aiter_bytes()
                buffer = b""
                data = []
                async for chunk in chunks:
                    buffer += chunk
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        line = line.rstrip(b"\r")
                        if not line and data:
                            message = _decode_frame(b"\n".join(data))
                            data.clear()
                            if message is not None:
                                self.session.receive(message)
                        elif line.startswith(b"data:"):
                            data.append(line[5:].lstrip())
                    if len(buffer) + sum(map(len, data)) > 1024 * 1024:
                        raise MCPTransportError("mcp_notification_frame_too_large")
        except asyncio.CancelledError:
            raise
        except Exception:
            self.session.disconnected()
        else:
            self.session.disconnected()

    async def _pinned_request(self, method: str, pinned_ip: str, payload: Optional[Mapping[str, Any]], headers: Mapping[str, str]) -> Any:
        import httpx

        async with self._pinned_stream(method, pinned_ip, payload, headers, read_timeout=self.timeout) as response:
            raw = await response.aread()
            return httpx.Response(response.status, headers=response.headers, content=raw,
                                  request=httpx.Request(method, self.url))

    @asynccontextmanager
    async def _pinned_stream(self, method, pinned_ip, payload, headers, *, read_timeout):
        """Send one request over a connection pinned to ``pinned_ip`` (hostname kept)."""
        import httpcore
        import httpx
        from urllib.parse import urlsplit

        parts = urlsplit(self.url)
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8") if payload is not None else b""
        pinned_headers = dict(headers)
        # httpcore does not derive Host: keep the declared endpoint name (not the pinned IP),
        # which is also what TLS SNI uses above.
        if not any(str(key).lower() == "host" for key in pinned_headers):
            default_port = 443 if parts.scheme.lower() == "https" else 80
            pinned_headers["host"] = host if port == default_port else f"{host}:{port}"
        if payload is not None:
            pinned_headers["content-length"] = str(len(body))
        request_headers = [(str(k).lower().encode(), str(v).encode()) for k, v in pinned_headers.items()]
        if parts.scheme.lower() == "https":
            ssl_context = httpx.create_ssl_context()
        else:
            ssl_context = None
        backend = _PinnedNetworkBackend(pinned_ip, port)
        pool = httpcore.AsyncConnectionPool(ssl_context=ssl_context, network_backend=backend)
        try:
            url = httpcore.URL(scheme=parts.scheme.encode(), host=host.encode(), port=port, target=target.encode())
            timeouts = {"connect": self.timeout, "pool": self.timeout,
                        "write": self.timeout, "read": read_timeout}
            async with pool.stream(method, url, headers=request_headers, content=body,
                                   extensions={"timeout": timeouts}) as response:
                yield response
        finally:
            try:
                await pool.aclose()
            except Exception:  # noqa: BLE001
                pass

    async def _get(self, payload: Optional[Mapping[str, Any]] = None) -> tuple:
        return await self._send("GET", payload)

    async def _delete(self) -> tuple:
        return await self._send("DELETE")

    async def _post(self, payload: Mapping[str, Any], *, request_id: Optional[int]) -> tuple:
        return await self._send("POST", payload, request_id=request_id)

    async def _request(self, method: str, params: Mapping[str, Any]) -> Any:
        request_id = self.session.next_id()
        result, _headers = await self._post(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}, request_id=request_id,
        )
        return result

    # -- MCP surface -------------------------------------------------------------------
    async def list_tools(self) -> Sequence[Mapping[str, Any]]:
        return await _list_all_tools(self._request)

    async def list_resources(self) -> Sequence[Mapping[str, Any]]:
        return list((await self._request("resources/list", {}) or {}).get("resources") or ())

    async def list_prompts(self) -> Sequence[Mapping[str, Any]]:
        return list((await self._request("prompts/list", {}) or {}).get("prompts") or ())

    async def read_resource(self, uri: str) -> Any:
        return await self._request("resources/read", {"uri": uri})

    async def get_prompt(self, name: str, arguments: Optional[Mapping[str, Any]] = None) -> Any:
        return await self._request("prompts/get", {"name": name, "arguments": dict(arguments or {})})

    async def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Any:
        return _text_content(await self.call_tool_result(name, arguments))

    async def call_tool_result(self, name: str, arguments: Mapping[str, Any]) -> Any:
        return await self._request("tools/call", {"name": name, "arguments": dict(arguments or {})})

    async def ping(self) -> bool:
        try:
            await self._request("ping", {})
        except MCPTransportError:
            return False
        return True


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    for key, value in (headers or {}).items():
        if str(key).lower() == name:
            return str(value)
    return None


def _parse_sse_result(text: str, request_id: int, session: Optional[JsonRpcSession] = None) -> Dict[str, Any]:
    """Read the answer and dispatch notifications from the same finite SSE response."""
    data: List[str] = []
    result = None
    for line in [*text.splitlines(), ""]:
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
        elif not line and data:
            message = _decode_frame("\n".join(data))
            data.clear()
            if message is None:
                continue
            if session is not None:
                session.receive(message)
            if message.get("id") == request_id:
                JsonRpcSession.raise_for_error(message)
                result = message.get("result")
    if not isinstance(result, dict):
        raise MCPTransportError("mcp_stream_without_result", f"id={request_id}")
    return result


def _decode_frame(payload: str) -> Optional[Dict[str, Any]]:
    try:
        value = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return dict(value) if isinstance(value, Mapping) else None

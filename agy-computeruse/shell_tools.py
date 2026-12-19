"""Controlled local shell execution tool (`shell_run`) for remote HTTPS MCP.

Registered exclusively by ``remote_https.py`` (never injected into ``server.py``
stdio mode). Enforces global Esc emergency stop, destructive command blocking,
timeout clamping with full process-tree termination, UTF-8 encoding setup, and
head+tail output truncation.
"""

from __future__ import annotations

import asyncio
import atexit
import base64
import ctypes
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any, Literal

try:
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - allows pure-Python unit tests without mcp
    MCPServer = Any  # type: ignore[misc, assignment]

    class ToolError(Exception):
        """Fallback ToolError when the mcp package is not installed."""

import fs_tools

MIN_TIMEOUT_S = 1
DEFAULT_TIMEOUT_S = 30
MAX_TIMEOUT_S = 180
DEFAULT_MAX_KB = 8
MAX_MAX_KB = 128
MAX_OUTPUT_BYTES = MAX_MAX_KB * 1024

_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _clean_shell_output(text: str) -> str:
    """Strip PowerShell table trailing spaces and collapse 3+ consecutive blank lines."""
    if not text:
        return ""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "\n".join(line.rstrip(" \t") for line in norm.split("\n"))
    return _MULTI_BLANK_RE.sub("\n\n", cleaned)

PS_UTF8_PREAMBLE = (
    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$OutputEncoding = [System.Text.Encoding]::UTF8; "
)

# Single precompiled regex matching all blocked destructive commands at token boundaries.
_DANGEROUS_RE = re.compile(
    r"(?i)(?:^|[;&|\r\n]\s*|\s)"
    r"(format(?:\.com|\.exe)?|format-volume|diskpart(?:\.exe)?|clear-disk|"
    r"initialize-disk|set-disk|shutdown(?:\.exe)?|stop-computer|restart-computer|"
    r"runas(?:\.exe)?)"
    r"(?=\s|$|[;&|\r\n])"
)


def _check_stop(stop_guard: Any | None) -> None:
    fs_tools.check_stop(stop_guard)


def clamp_timeout(
    timeout_s: int | None,
    default_s: int = DEFAULT_TIMEOUT_S,
    max_s: int = MAX_TIMEOUT_S,
) -> int:
    """Clamp requested timeout into [1, effective_max] (upper-bounded by 180s)."""
    effective_max = max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, int(max_s)))
    raw = int(default_s) if timeout_s is None else int(timeout_s)
    return max(MIN_TIMEOUT_S, min(effective_max, raw))


def clamp_max_kb(max_kb: int | None) -> int:
    raw = DEFAULT_MAX_KB if max_kb is None else int(max_kb)
    return max(1, min(MAX_MAX_KB, raw))


def check_dangerous_command(command: str) -> str | None:
    """Return the matched dangerous rule name if command is blocked, else None."""
    if not command:
        return None
    m = _DANGEROUS_RE.search(command)
    if not m:
        return None
    matched = m.group(1).lower()
    for suffix in (".exe", ".com"):
        if matched.endswith(suffix):
            return matched[: -len(suffix)]
    return matched


def validate_command(command: str) -> None:
    """Validate that command is non-empty and not blocked by safety rules."""
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command must not be empty")
    blocked = check_dangerous_command(command)
    if blocked is not None:
        raise ToolError(
            f"Command blocked by safety policy (matched forbidden rule: {blocked})"
        )


def _resolve_cwd(cwd: str | None, allowed_roots: list[Path] | None) -> str | None:
    if cwd is None or not cwd.strip():
        return None
    target = fs_tools.resolve_allowed_path(cwd, allowed_roots, label="cwd")
    if not target.is_dir():
        raise ToolError(f"Working directory does not exist: {target}")
    return str(target)


def _decode_head_utf8(raw: bytes) -> str:
    return raw.decode("utf-8", errors="ignore")


def _decode_tail_utf8(raw: bytes) -> str:
    # Skip leading UTF-8 continuation bytes (0x80..0xBF) so tail slicing never starts mid-character.
    i = 0
    limit = min(4, len(raw))
    while i < limit and (raw[i] & 0xC0) == 0x80:
        i += 1
    return raw[i:].decode("utf-8", errors="ignore")


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8", errors="replace")
    total = len(encoded)
    if total <= max_bytes:
        return text, False
    if max_bytes <= 0:
        return "", True
    if max_bytes < 64:
        return _decode_head_utf8(encoded[:max_bytes]), True

    # Keep head 25% + tail 75% (UTF-8 boundary safe) so trailing error stacks stay intact.
    head_budget = max(16, int(max_bytes * 0.25))
    marker_est = 36
    tail_budget = max(16, max_bytes - head_budget - marker_est)
    if head_budget + tail_budget >= total:
        tail_budget = max(0, total - head_budget - 1)
    omitted = max(1, total - head_budget - tail_budget)
    marker = f"\n...[omitted {omitted} bytes]...\n"
    head_str = _decode_head_utf8(encoded[:head_budget])
    tail_str = _decode_tail_utf8(encoded[total - tail_budget :]) if tail_budget > 0 else ""
    return f"{head_str}{marker}{tail_str}", True


def truncate_output(
    stdout: str,
    stderr: str,
    max_bytes: int = DEFAULT_MAX_KB * 1024,
) -> tuple[str, str, bool]:
    """Enforce combined UTF-8 byte ceiling across stdout and stderr."""
    out_bytes = stdout.encode("utf-8", errors="replace")
    err_bytes = stderr.encode("utf-8", errors="replace")
    if len(out_bytes) + len(err_bytes) <= max_bytes:
        return stdout, stderr, False

    if len(out_bytes) >= max_bytes:
        err_budget = min(len(err_bytes), max(256, max_bytes // 8)) if err_bytes else 0
        out_budget = max(0, max_bytes - err_budget)
        new_out, _ = _truncate_utf8(stdout, out_budget)
        new_err, _ = _truncate_utf8(stderr, err_budget)
        return new_out, new_err, True

    err_budget = max(0, max_bytes - len(out_bytes))
    new_err, _ = _truncate_utf8(stderr, err_budget)
    return stdout, new_err, True


def format_shell_result(res: dict[str, Any]) -> str:
    """Format structured shell result into compact unescaped text."""
    if res.get("timed_out"):
        status = "TIMEOUT"
    elif res.get("ok"):
        status = "OK"
    else:
        status = "ERR"
    rc = res.get("exit_code")
    header = f"{status} rc={rc} {res.get('duration_ms', 0)}ms"
    if res.get("truncated"):
        header += " TRUNC"

    parts = [header]
    stdout = res.get("stdout") or ""
    stderr = res.get("stderr") or ""
    if stdout:
        parts.append(stdout.rstrip("\r\n"))
    if stderr:
        parts.append(f"---STDERR---\n{stderr.rstrip('\r\n')}")
    return "\n".join(parts)


def _build_argv(engine: Literal["powershell", "cmd"], command: str) -> list[str]:
    if engine == "powershell":
        return [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            PS_UTF8_PREAMBLE + command,
        ]
    if engine == "cmd":
        return [
            "cmd.exe",
            "/d",
            "/c",
            f"chcp 65001>nul & {command}",
        ]
    raise ToolError(f"Unsupported shell engine: {engine!r}")


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Forcefully terminate the child process and all of its descendants."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
                creationflags=creationflags,
            )
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return

    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except OSError:
            pass


_CHILD_JOB_HANDLE: Any = None
_JOB_LOCK = threading.Lock()


def bind_pid_to_kill_job(pid: int) -> None:
    """Bind child process to a Win32 Job Object with KILL_ON_JOB_CLOSE so orphans never linger."""
    global _CHILD_JOB_HANDLE
    if os.name != "nt" or pid <= 0:
        return
    try:
        from ctypes import wintypes as wt

        with _JOB_LOCK:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            if _CHILD_JOB_HANDLE is None:
                class _BASIC_LIMIT(ctypes.Structure):
                    _fields_ = [
                        ("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wt.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wt.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wt.DWORD),
                        ("SchedulingClass", wt.DWORD),
                    ]

                class _IO_COUNTERS(ctypes.Structure):
                    _fields_ = [
                        ("ReadOperationCount", ctypes.c_uint64),
                        ("WriteOperationCount", ctypes.c_uint64),
                        ("OtherOperationCount", ctypes.c_uint64),
                        ("ReadTransferCount", ctypes.c_uint64),
                        ("WriteTransferCount", ctypes.c_uint64),
                        ("OtherTransferCount", ctypes.c_uint64),
                    ]

                class _EXT_LIMIT(ctypes.Structure):
                    _fields_ = [
                        ("BasicLimitInformation", _BASIC_LIMIT),
                        ("IoInfo", _IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t),
                    ]

                k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
                k32.CreateJobObjectW.restype = ctypes.c_void_p
                k32.SetInformationJobObject.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_int,
                    ctypes.c_void_p,
                    wt.DWORD,
                ]
                k32.SetInformationJobObject.restype = wt.BOOL
                h_job = k32.CreateJobObjectW(None, None)
                if not h_job:
                    return
                info = _EXT_LIMIT()
                info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not k32.SetInformationJobObject(h_job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                    return
                _CHILD_JOB_HANDLE = h_job

            k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = wt.BOOL
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = wt.BOOL
            h_proc = k32.OpenProcess(0x0100 | 0x0001, False, int(pid))
            if h_proc:
                try:
                    k32.AssignProcessToJobObject(_CHILD_JOB_HANDLE, h_proc)
                finally:
                    k32.CloseHandle(h_proc)
    except Exception:
        pass


_PS_WORKER_LOOP = (
    "$ProgressPreference='SilentlyContinue'; "
    "$private:__agyUtf8=[System.Text.UTF8Encoding]::new($false); "
    "[Console]::InputEncoding=$private:__agyUtf8; "
    "[Console]::OutputEncoding=$private:__agyUtf8; "
    "$OutputEncoding=$private:__agyUtf8; "
    "$private:__agyIdle=[IO.Path]::GetTempPath(); "
    "Write-Output '' | Out-Null; "
    "[Console]::Out.WriteLine('__AGY_READY__'); [Console]::Out.Flush(); "
    "while ($true) { "
    "  $private:__agyLine=[Console]::In.ReadLine(); "
    "  if ($null -eq $private:__agyLine) { break } "
    "  $private:__agyParts=$private:__agyLine.Split('|', 3); "
    "  if ($private:__agyParts.Length -lt 3) { continue } "
    "  $private:__agyTok=$private:__agyParts[0]; "
    "  $private:__agyCwd=$private:__agyUtf8.GetString([Convert]::FromBase64String($private:__agyParts[1])); "
    "  $private:__agyCmd=$private:__agyUtf8.GetString([Convert]::FromBase64String($private:__agyParts[2])); "
    "  $private:__agyRc=0; $global:LASTEXITCODE=0; $Error.Clear(); "
    "  $ErrorActionPreference='Continue'; $ProgressPreference='SilentlyContinue'; "
    "  try { "
    "    if ($private:__agyCwd) { "
    "      Set-Location -LiteralPath $private:__agyCwd; "
    "      [Environment]::CurrentDirectory=(Get-Location -PSProvider FileSystem).ProviderPath "
    "    } "
    "    $private:__agySb=[scriptblock]::Create($private:__agyCmd); "
    "    & $private:__agySb | Out-Default; "
    "    if ($null -ne $global:LASTEXITCODE -and $global:LASTEXITCODE -ne 0) { $private:__agyRc=[int]$global:LASTEXITCODE } "
    "    elseif (-not $? -or $Error.Count -gt 0) { $private:__agyRc=1 } "
    "  } catch { "
    "    [Console]::Error.WriteLine(($_ | Out-String).TrimEnd()); "
    "    $private:__agyRc = if ($null -ne $global:LASTEXITCODE -and $global:LASTEXITCODE -ne 0) { [int]$global:LASTEXITCODE } else { 1 } "
    "  } finally { "
    "    try { Set-Location -LiteralPath $private:__agyIdle; [Environment]::CurrentDirectory=$private:__agyIdle } catch {} "
    "  } "
    "  [Console]::Out.Write([char]10 + '__AGY_O_' + $private:__agyTok + ':' + $private:__agyRc + '__' + [char]10); "
    "  [Console]::Out.Flush(); "
    "  [Console]::Error.Write([char]10 + '__AGY_E_' + $private:__agyTok + '__' + [char]10); "
    "  [Console]::Error.Flush() "
    "}"
)

_RAW_CAPTURE_CAP = 2 * 1024 * 1024


class _ActivePSReq:
    __slots__ = (
        "out_prefix",
        "err_marker",
        "out_chunks",
        "err_chunks",
        "out_bytes",
        "err_bytes",
        "rc",
        "out_sentinel",
        "err_sentinel",
        "out_done",
        "err_done",
    )

    def __init__(self, token: str) -> None:
        tok_b = token.encode("ascii")
        self.out_prefix = b"__AGY_O_" + tok_b + b":"
        self.err_marker = b"__AGY_E_" + tok_b + b"__"
        self.out_chunks: list[bytes] = []
        self.err_chunks: list[bytes] = []
        self.out_bytes = 0
        self.err_bytes = 0
        self.rc: int | None = None
        self.out_sentinel = False
        self.err_sentinel = False
        self.out_done = threading.Event()
        self.err_done = threading.Event()


class _PSWorker:
    """Persistent background powershell.exe worker with concurrent stdout/stderr draining."""

    def __init__(self) -> None:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        self.proc = subprocess.Popen(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-InputFormat",
                "Text",
                "-OutputFormat",
                "Text",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                _PS_WORKER_LOOP,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=tempfile.gettempdir(),
            creationflags=creationflags,
        )
        bind_pid_to_kill_job(self.proc.pid)
        self.ready = threading.Event()
        self.dead = False
        self._req_lock = threading.Lock()
        self._active: _ActivePSReq | None = None
        threading.Thread(target=self._read_stdout, name="ps-worker-out", daemon=True).start()
        threading.Thread(target=self._read_stderr, name="ps-worker-err", daemon=True).start()

    def _read_stdout(self) -> None:
        pipe = self.proc.stdout
        if pipe is None:
            self.dead = True
            self.ready.set()
            return
        seen_ready = False
        while True:
            try:
                line = pipe.readline()
            except Exception:
                line = b""
            if not line:
                self.dead = True
                self.ready.set()
                with self._req_lock:
                    req = self._active
                if req is not None:
                    req.out_done.set()
                break
            stripped = line.rstrip(b"\r\n")
            if not seen_ready:
                if stripped == b"__AGY_READY__":
                    seen_ready = True
                    self.ready.set()
                continue
            with self._req_lock:
                req = self._active
            if req is None or req.out_done.is_set():
                continue
            if stripped.startswith(req.out_prefix) and stripped.endswith(b"__"):
                rc_raw = stripped[len(req.out_prefix) : -2]
                try:
                    req.rc = int(rc_raw.decode("ascii"))
                except ValueError:
                    req.rc = 1
                req.out_sentinel = True
                req.out_done.set()
            else:
                if req.out_bytes < _RAW_CAPTURE_CAP:
                    req.out_chunks.append(line)
                req.out_bytes += len(line)

    def _read_stderr(self) -> None:
        pipe = self.proc.stderr
        if pipe is None:
            return
        while True:
            try:
                line = pipe.readline()
            except Exception:
                line = b""
            if not line:
                self.dead = True
                with self._req_lock:
                    req = self._active
                if req is not None:
                    req.err_done.set()
                break
            if not self.ready.is_set():
                continue
            stripped = line.rstrip(b"\r\n")
            with self._req_lock:
                req = self._active
            if req is None or req.err_done.is_set():
                continue
            if stripped == req.err_marker:
                req.err_sentinel = True
                req.err_done.set()
            else:
                if req.err_bytes < _RAW_CAPTURE_CAP:
                    req.err_chunks.append(line)
                req.err_bytes += len(line)

    def is_alive(self) -> bool:
        return (not self.dead) and (self.proc.poll() is None)

    def kill(self) -> None:
        self.dead = True
        self.ready.set()
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except Exception:
            pass
        _kill_process_tree(self.proc)


_ps_pool_lock = threading.Lock()
_ps_exec_lock = threading.Lock()
_ps_worker: _PSWorker | None = None
_ps_pool_closed = False


def _get_or_spawn_ps_worker() -> _PSWorker | None:
    global _ps_worker
    if os.name != "nt" or _ps_pool_closed:
        return None
    with _ps_pool_lock:
        if _ps_worker is not None and _ps_worker.is_alive():
            return _ps_worker
        try:
            _ps_worker = _PSWorker()
        except OSError:
            _ps_worker = None
        return _ps_worker


def warmup_ps_worker_async() -> None:
    """Asynchronously pre-warm the persistent PowerShell worker in a background thread."""
    if os.name != "nt" or _ps_pool_closed:
        return

    def _bg() -> None:
        w = _get_or_spawn_ps_worker()
        if w is not None:
            w.ready.wait(timeout=10.0)

    threading.Thread(target=_bg, name="ps-worker-warmup", daemon=True).start()


def close_ps_worker() -> None:
    """Terminate the persistent PowerShell worker cleanly on server exit."""
    global _ps_worker
    with _ps_pool_lock:
        w = _ps_worker
        _ps_worker = None
    if w is not None:
        w.kill()


atexit.register(close_ps_worker)


def _evict_and_respawn_worker(bad_worker: _PSWorker) -> None:
    global _ps_worker
    with _ps_pool_lock:
        if _ps_worker is bad_worker:
            _ps_worker = None
    bad_worker.kill()
    warmup_ps_worker_async()


def _run_warm_ps_sync(
    command: str,
    resolved_cwd: str | None,
    timeout_s: int,
    stop_guard: Any | None,
    max_bytes: int,
) -> dict[str, Any] | None:
    """Execute PowerShell command on the warm worker, or return None to fall back to cold spawn."""
    if os.name != "nt" or _ps_pool_closed:
        return None
    if not _ps_exec_lock.acquire(timeout=0.08):
        return None
    try:
        worker = _get_or_spawn_ps_worker()
        if worker is None:
            return None
        started = time.monotonic()
        deadline = started + timeout_s

        while not worker.ready.is_set():
            _check_stop(stop_guard)
            rem = deadline - time.monotonic()
            if rem <= 0:
                _evict_and_respawn_worker(worker)
                return {
                    "ok": False,
                    "engine": "powershell",
                    "exit_code": None,
                    "timed_out": True,
                    "timeout_s": timeout_s,
                    "duration_ms": int((time.monotonic() - started) * 1000),
                    "truncated": False,
                    "stdout": "",
                    "stderr": "",
                }
            worker.ready.wait(timeout=min(0.05, rem))

        if not worker.is_alive() or worker.proc.stdin is None:
            _evict_and_respawn_worker(worker)
            return None

        eff_cwd = resolved_cwd if resolved_cwd is not None else os.getcwd()
        token = secrets.token_hex(6)
        req = _ActivePSReq(token)
        with worker._req_lock:
            worker._active = req

        cwd_b64 = base64.b64encode(eff_cwd.encode("utf-8")).decode("ascii")
        cmd_b64 = base64.b64encode(command.encode("utf-8")).decode("ascii")
        payload = f"{token}|{cwd_b64}|{cmd_b64}\n".encode("ascii")

        # Start timer after worker warmup so pre-warm boot never inflates command duration_ms.
        cmd_started = time.monotonic()
        cmd_deadline = cmd_started + timeout_s
        try:
            worker.proc.stdin.write(payload)
            worker.proc.stdin.flush()
        except OSError:
            with worker._req_lock:
                worker._active = None
            _evict_and_respawn_worker(worker)
            return None

        timed_out = False
        while not (req.out_done.is_set() and req.err_done.is_set()):
            if stop_guard is not None and getattr(stop_guard, "is_stopped", False):
                with worker._req_lock:
                    worker._active = None
                _evict_and_respawn_worker(worker)
                _check_stop(stop_guard)
            rem = cmd_deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                _evict_and_respawn_worker(worker)
                req.out_done.wait(timeout=0.3)
                req.err_done.wait(timeout=0.3)
                break
            if not req.out_done.is_set():
                req.out_done.wait(timeout=min(0.04, rem))
            else:
                req.err_done.wait(timeout=min(0.04, rem))

        with worker._req_lock:
            worker._active = None

        duration_ms = int((time.monotonic() - cmd_started) * 1000)
        out_raw = b"".join(req.out_chunks)
        if req.out_sentinel and out_raw.endswith(b"\n"):
            out_raw = out_raw[:-1]
        err_raw = b"".join(req.err_chunks)
        if req.err_sentinel and err_raw.endswith(b"\n"):
            err_raw = err_raw[:-1]

        if timed_out:
            exit_code: int | None = None
        elif req.rc is not None:
            exit_code = req.rc
        else:
            # Command explicitly exited powershell.exe (e.g. `exit 3`)
            try:
                exit_code = worker.proc.wait(timeout=1.0)
            except Exception:
                exit_code = worker.proc.poll()
            _evict_and_respawn_worker(worker)

        stdout_text = _clean_shell_output(out_raw.decode("utf-8", errors="replace"))
        stderr_text = _clean_shell_output(err_raw.decode("utf-8", errors="replace"))
        stdout_text, stderr_text, truncated = truncate_output(
            stdout_text, stderr_text, max_bytes
        )
        return {
            "ok": (not timed_out) and (exit_code == 0),
            "engine": "powershell",
            "exit_code": exit_code,
            "timed_out": timed_out,
            "timeout_s": timeout_s,
            "duration_ms": duration_ms,
            "truncated": truncated,
            "stdout": stdout_text,
            "stderr": stderr_text,
        }
    finally:
        _ps_exec_lock.release()


def _run_shell_sync(
    engine: Literal["powershell", "cmd"],
    command: str,
    cwd: str | None,
    timeout_s: int,
    stop_guard: Any | None = None,
    allowed_roots: list[Path] | None = None,
    max_bytes: int = DEFAULT_MAX_KB * 1024,
) -> dict[str, Any]:
    _check_stop(stop_guard)
    if engine not in ("powershell", "cmd"):
        raise ToolError(f"Unsupported shell engine: {engine!r} (expected 'powershell' or 'cmd')")
    validate_command(command)
    resolved_cwd = _resolve_cwd(cwd, allowed_roots)
    if engine == "powershell":
        warm_res = _run_warm_ps_sync(command, resolved_cwd, timeout_s, stop_guard, max_bytes)
        if warm_res is not None:
            return warm_res
    argv = _build_argv(engine, command)

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "cwd": resolved_cwd,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True

    started = time.monotonic()
    try:
        proc = subprocess.Popen(argv, **popen_kwargs)
    except OSError as exc:
        raise ToolError(f"Failed to start {engine}: {exc}") from exc

    timed_out = False
    try:
        out_raw, err_raw = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
        try:
            out_raw, err_raw = proc.communicate(timeout=3)
        except Exception:
            out_raw, err_raw = b"", b""

    duration_ms = int((time.monotonic() - started) * 1000)
    stdout_text = _clean_shell_output((out_raw or b"").decode("utf-8", errors="replace"))
    stderr_text = _clean_shell_output((err_raw or b"").decode("utf-8", errors="replace"))
    stdout_text, stderr_text, truncated = truncate_output(
        stdout_text, stderr_text, max_bytes
    )

    exit_code = None if timed_out else proc.returncode
    return {
        "ok": (not timed_out) and (exit_code == 0),
        "engine": engine,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "timeout_s": timeout_s,
        "duration_ms": duration_ms,
        "truncated": truncated,
        "stdout": stdout_text,
        "stderr": stderr_text,
    }


def register_shell_tools(
    mcp: MCPServer,
    *,
    stop_guard: Any | None = None,
    default_timeout_s: int = DEFAULT_TIMEOUT_S,
    max_timeout_s: int = MAX_TIMEOUT_S,
    allowed_roots: list[Path] | None = None,
) -> None:
    """Register the controlled ``shell_run`` tool on the given MCPServer."""
    eff_default = clamp_timeout(default_timeout_s, DEFAULT_TIMEOUT_S, MAX_TIMEOUT_S)
    eff_max = clamp_timeout(max_timeout_s, MAX_TIMEOUT_S, MAX_TIMEOUT_S)
    warmup_ps_worker_async()

    @mcp.tool()
    async def shell_run(
        engine: Literal["powershell", "cmd"],
        command: str,
        cwd: str | None = None,
        timeout_s: int = eff_default,
        max_kb: int = DEFAULT_MAX_KB,
    ) -> str:
        """Run PowerShell or CMD command with UTF-8 output and timeout."""
        _check_stop(stop_guard)
        clamped = clamp_timeout(
            timeout_s if timeout_s is not None else eff_default,
            default_s=eff_default,
            max_s=eff_max,
        )
        max_bytes = clamp_max_kb(max_kb) * 1024
        result = await asyncio.to_thread(
            _run_shell_sync,
            engine,
            command,
            cwd,
            clamped,
            stop_guard,
            allowed_roots,
            max_bytes,
        )
        return format_shell_result(result)

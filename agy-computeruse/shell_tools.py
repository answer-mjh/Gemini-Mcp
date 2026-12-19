"""Controlled local shell execution tool (`shell_run`) for remote HTTPS MCP.

Registered exclusively by ``remote_https.py`` (never injected into ``server.py``
stdio mode). Enforces global Esc emergency stop, destructive command blocking,
timeout clamping with full process-tree termination, UTF-8 encoding setup, and
head+tail output truncation.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import signal
import subprocess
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

"""Lightweight local filesystem tools for unified remote MCP."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
from typing import Any

try:
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - allows pure-Python unit tests without mcp
    MCPServer = Any  # type: ignore[misc, assignment]

    class ToolError(Exception):
        """Fallback ToolError when the mcp package is not installed."""


MAX_READ_BYTES = 10 * 1024 * 1024
DEFAULT_READ_TRUNC_BYTES = 64 * 1024
DEFAULT_READ_HEAD_LINES = 300

_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:(?:[\\/]|$)")

_PROTECTED_WIN_TOP_DIRS = {
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "system32",
    "users",
}

_PROTECTED_WIN_SYSTEM_SUBDIRS = {
    "system32",
    "syswow64",
}

_PROTECTED_POSIX_DIRS = {
    "/",
    "/bin",
    "/boot",
    "/etc",
    "/home",
    "/lib",
    "/root",
    "/sbin",
    "/usr",
    "/var",
}


def check_stop(stop_guard: Any | None) -> None:
    if stop_guard is not None and getattr(stop_guard, "is_stopped", False):
        raise ToolError(
            "Emergency stop is active (Esc pressed). Call resume_control to continue."
        )


_check_stop = check_stop


def _normalize_roots(allowed_roots: list[Path] | None) -> list[Path] | None:
    if not allowed_roots:
        return None
    return [Path(r).expanduser().resolve() for r in allowed_roots]


def _is_within_root(target: Path, root: Path) -> bool:
    if os.name == "nt":
        return Path(os.path.normcase(str(target))).is_relative_to(
            Path(os.path.normcase(str(root)))
        )
    return target.is_relative_to(root)


def resolve_allowed_path(
    raw: str,
    roots: list[Path] | None,
    *,
    label: str = "path",
) -> Path:
    if not raw or not raw.strip():
        raise ToolError(f"{label} is required")
    target = Path(raw).expanduser().resolve()
    norm_roots = _normalize_roots(roots)
    if norm_roots and not any(_is_within_root(target, root) for root in norm_roots):
        raise ToolError(f"Access denied: {label} {target} is outside allowed roots")
    return target


def _resolve_path(raw: str, allowed_roots: list[Path] | None) -> Path:
    return resolve_allowed_path(raw, allowed_roots, label="path")


def _is_protected_windows_str(path_str: str) -> bool:
    """Check whether a Windows-style path string targets a drive root or system dir."""
    cleaned = path_str.strip()
    if not _WIN_DRIVE_RE.match(cleaned):
        return False
    # Normalize forward slashes so PureWindowsPath parses segments consistently on POSIX too.
    wp = PureWindowsPath(cleaned.replace("/", "\\"))
    parts = [p for p in wp.parts if p not in ("", "\\", "/")]
    # Drive root such as C:\ or D:\ or bare C:
    if len(parts) <= 1:
        return True
    first_dir = parts[1].casefold()
    if len(parts) == 2 and first_dir in _PROTECTED_WIN_TOP_DIRS:
        return True
    if (
        len(parts) == 3
        and first_dir == "windows"
        and parts[2].casefold() in _PROTECTED_WIN_SYSTEM_SUBDIRS
    ):
        return True
    return False


def is_protected_path(raw: str, resolved: Path | None = None) -> bool:
    """Return True if raw or resolved path is a drive root or protected system directory."""
    if raw:
        cleaned = raw.strip()
        if _is_protected_windows_str(cleaned):
            return True
        if cleaned.startswith("/"):
            norm_raw = cleaned.rstrip("/") or "/"
            if norm_raw in _PROTECTED_POSIX_DIRS:
                return True
    if resolved is not None:
        if resolved == resolved.parent:
            return True
        if os.name == "nt":
            if _is_protected_windows_str(str(resolved)):
                return True
        else:
            norm = str(resolved).rstrip("/") or "/"
            if norm in _PROTECTED_POSIX_DIRS:
                return True
    return False


def _read_sync(
    path: str,
    start_line: int | None,
    end_line: int | None,
    roots: list[Path] | None,
) -> str:
    p = _resolve_path(path, roots)
    if not p.is_file():
        raise ToolError(f"Not a file: {p}")
    size = p.stat().st_size
    if size > MAX_READ_BYTES:
        raise ToolError(f"File too large ({size} bytes, max {MAX_READ_BYTES})")
    text = p.read_text(encoding="utf-8", errors="replace")
    if start_line is None and end_line is None:
        if size > DEFAULT_READ_TRUNC_BYTES:
            lines = text.splitlines()
            head = "\n".join(lines[:DEFAULT_READ_HEAD_LINES])
            return (
                f"{head}\n[truncated: total {len(lines)} lines, {size} bytes; "
                f"pass start_line/end_line to read more]"
            )
        return text
    lines = text.splitlines()
    s = max(1, start_line or 1)
    e = min(len(lines), end_line or len(lines))
    if s > e:
        return ""
    return "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))


def _write_sync(
    path: str,
    content: str,
    append: bool,
    roots: list[Path] | None,
    stop_guard: Any | None = None,
) -> str:
    _check_stop(stop_guard)
    p = _resolve_path(path, roots)
    p.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with p.open(mode, encoding="utf-8", newline="") as f:
        f.write(content)
    return f"OK {'appended' if append else 'wrote'} {len(content.encode('utf-8'))} bytes -> {p}"


def _edit_sync(
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool,
    roots: list[Path] | None,
    stop_guard: Any | None = None,
) -> str:
    _check_stop(stop_guard)
    if not old_text:
        raise ToolError("old_text must not be empty")
    p = _resolve_path(path, roots)
    if not p.is_file():
        raise ToolError(f"Not a file: {p}")
    with p.open("r", encoding="utf-8", newline="") as f:
        raw = f.read()
    search_old, search_new = old_text, new_text
    if search_old not in raw and "\r\n" in raw:
        crlf_old = old_text.replace("\r\n", "\n").replace("\n", "\r\n")
        if crlf_old in raw:
            search_old = crlf_old
            search_new = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
    count = raw.count(search_old)
    if count == 0:
        raise ToolError("old_text not found in file")
    if count > 1 and not replace_all:
        raise ToolError(
            f"old_text matched {count} times; set replace_all=true or provide more context"
        )
    updated = (
        raw.replace(search_old, search_new)
        if replace_all
        else raw.replace(search_old, search_new, 1)
    )
    with p.open("w", encoding="utf-8", newline="") as f:
        f.write(updated)
    return f"OK replaced {count if replace_all else 1} occurrence(s) in {p}"


def _fmt_size(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        kb = size / 1024.0
        return f"{kb:.1f}K" if kb < 10 else f"{int(round(kb))}K"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024.0 * 1024.0):.1f}M"
    return f"{size / (1024.0 * 1024.0 * 1024.0):.1f}G"


def _list_sync(path: str, show_hidden: bool, roots: list[Path] | None) -> str:
    p = _resolve_path(path or ".", roots)
    if not p.is_dir():
        raise ToolError(f"Not a directory: {p}")
    dirs, files = [], []
    for entry in p.iterdir():
        if not show_hidden and entry.name.startswith("."):
            continue
        if entry.is_dir():
            dirs.append(f"D {entry.name}/")
        else:
            try:
                sz = entry.stat().st_size
            except OSError:
                sz = 0
            files.append(f"F {entry.name} {_fmt_size(sz)}")
    dirs.sort(key=str.casefold)
    files.sort(key=str.casefold)
    return "\n".join([f"DIR {p}"] + dirs + files)


def _mkdir_sync(
    path: str,
    roots: list[Path] | None,
    stop_guard: Any | None = None,
) -> str:
    _check_stop(stop_guard)
    p = _resolve_path(path, roots)
    if p.exists() and not p.is_dir():
        raise ToolError(f"Path exists and is not a directory: {p}")
    p.mkdir(parents=True, exist_ok=True)
    return f"OK created directory -> {p}"


def _move_sync(
    source: str,
    destination: str,
    overwrite: bool,
    roots: list[Path] | None,
    stop_guard: Any | None = None,
) -> str:
    _check_stop(stop_guard)
    if not source or not source.strip():
        raise ToolError("source is required")
    if not destination or not destination.strip():
        raise ToolError("destination is required")
    if is_protected_path(source):
        raise ToolError(f"Refusing to move protected system/root path: {source}")
    if is_protected_path(destination):
        raise ToolError(f"Refusing to overwrite protected system/root path: {destination}")

    src = _resolve_path(source, roots)
    dst = _resolve_path(destination, roots)

    if is_protected_path(source, src):
        raise ToolError(f"Refusing to move protected system/root path: {src}")
    if is_protected_path(destination, dst):
        raise ToolError(f"Refusing to overwrite protected system/root path: {dst}")
    if not src.exists() and not src.is_symlink():
        raise ToolError(f"Source path not found: {src}")
    if src == dst:
        return f"OK unchanged (source equals destination): {dst}"

    # Prevent moving a directory into one of its own subdirectories.
    if src.is_dir():
        try:
            dst.relative_to(src)
            raise ToolError(f"Cannot move directory into itself: {src} -> {dst}")
        except ValueError:
            pass

    if dst.exists() or dst.is_symlink():
        if not overwrite:
            raise ToolError(
                f"Destination already exists: {dst}; set overwrite=True to replace"
            )
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        else:
            dst.unlink()

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    return f"OK moved {src} -> {dst}"


def _delete_sync(
    path: str,
    confirm: bool,
    recursive: bool,
    roots: list[Path] | None,
    stop_guard: Any | None = None,
) -> str:
    _check_stop(stop_guard)
    if not confirm:
        raise ToolError("delete_path requires confirm=True to proceed")
    if not path or not path.strip():
        raise ToolError("path is required")
    if is_protected_path(path):
        raise ToolError(f"Refusing to delete protected system or root path: {path}")

    p = _resolve_path(path, roots)
    if is_protected_path(path, p):
        raise ToolError(f"Refusing to delete protected system or root path: {p}")
    if not p.exists() and not p.is_symlink():
        raise ToolError(f"Path not found: {p}")

    if p.is_dir() and not p.is_symlink():
        has_children = any(p.iterdir())
        if has_children and not recursive:
            raise ToolError(
                f"Directory is not empty: {p}; set recursive=True to delete recursively"
            )
        if has_children:
            shutil.rmtree(p)
        else:
            p.rmdir()
        return f"OK deleted directory -> {p}"

    p.unlink()
    return f"OK deleted file -> {p}"


def register_fs_tools(
    mcp: MCPServer,
    allowed_roots: list[Path] | None = None,
    stop_guard: Any | None = None,
) -> None:
    """Register all 7 local filesystem tools on the given MCPServer."""
    normalized_roots = _normalize_roots(allowed_roots)

    @mcp.tool()
    async def read_file(
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """Read a UTF-8 local text file, optionally specifying 1-based inclusive start_line/end_line."""
        return await asyncio.to_thread(_read_sync, path, start_line, end_line, normalized_roots)

    @mcp.tool()
    async def write_file(path: str, content: str, append: bool = False) -> str:
        """Create/overwrite or append to a local UTF-8 file (parent directories created automatically)."""
        return await asyncio.to_thread(
            _write_sync, path, content, append, normalized_roots, stop_guard
        )

    @mcp.tool()
    async def edit_file(
        path: str,
        old_text: str,
        new_text: str,
        replace_all: bool = False,
    ) -> str:
        """Replace exact text inside a local file (handles CRLF automatically)."""
        return await asyncio.to_thread(
            _edit_sync, path, old_text, new_text, replace_all, normalized_roots, stop_guard
        )

    @mcp.tool()
    async def list_directory(path: str = ".", show_hidden: bool = True) -> str:
        """List files and subdirectories in a local directory."""
        return await asyncio.to_thread(_list_sync, path, show_hidden, normalized_roots)

    @mcp.tool()
    async def mkdir(path: str) -> str:
        """Create a local directory recursively (equivalent to mkdir -p)."""
        return await asyncio.to_thread(_mkdir_sync, path, normalized_roots, stop_guard)

    @mcp.tool()
    async def move_path(
        source: str,
        destination: str,
        overwrite: bool = False,
    ) -> str:
        """Move or rename a local file or directory."""
        return await asyncio.to_thread(
            _move_sync, source, destination, overwrite, normalized_roots, stop_guard
        )

    @mcp.tool()
    async def delete_path(
        path: str,
        confirm: bool = False,
        recursive: bool = False,
    ) -> str:
        """Delete a local file or directory (requires confirm=True; protects drive roots and Windows system directories)."""
        return await asyncio.to_thread(
            _delete_sync, path, confirm, recursive, normalized_roots, stop_guard
        )

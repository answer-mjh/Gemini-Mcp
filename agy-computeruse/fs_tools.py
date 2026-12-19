"""Lightweight local filesystem tools for unified remote MCP."""

from __future__ import annotations

import asyncio
import fnmatch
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
DEFAULT_READ_TRUNC_BYTES = 24 * 1024
DEFAULT_READ_HEAD_LINES = 200
MAX_SEARCH_FILE_BYTES = 2 * 1024 * 1024
MAX_SEARCH_FILES_SCANNED = 5000
MAX_SEARCH_RESULTS = 200
MAX_SEARCH_OUTPUT_BYTES = 32 * 1024
MAX_SEARCH_LINE_CHARS = 240
MAX_BATCH_PATHS = 20
DEFAULT_BATCH_MAX_LINES = 200
DEFAULT_BATCH_MAX_KB = 48
MAX_BATCH_KB = 128

_SKIP_SEARCH_DIRS = frozenset(
    {".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache"}
)
_SLICE_SPEC_RE = re.compile(r"^(.*?):(\d+)(?:-(\d+))?$")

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
    lines = text.splitlines()
    if start_line is None and end_line is None:
        if len(lines) > DEFAULT_READ_HEAD_LINES or size > DEFAULT_READ_TRUNC_BYTES:
            head = "\n".join(lines[:DEFAULT_READ_HEAD_LINES])
            head_bytes = head.encode("utf-8", errors="replace")
            if len(head_bytes) > DEFAULT_READ_TRUNC_BYTES:
                head = head_bytes[:DEFAULT_READ_TRUNC_BYTES].decode("utf-8", errors="ignore")
            return (
                f"{head}\n[truncated: total {len(lines)} lines, {size} bytes; "
                f"pass start_line/end_line to read more]"
            )
        return text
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


def _match_glob(rel_posix: str, filename: str, pattern: str, case_sensitive: bool) -> bool:
    if not pattern or pattern == "*":
        return True
    if case_sensitive and os.name != "nt":
        return fnmatch.fnmatchcase(rel_posix, pattern) or fnmatch.fnmatchcase(filename, pattern)
    pat_cf = pattern.casefold()
    return fnmatch.fnmatchcase(rel_posix.casefold(), pat_cf) or fnmatch.fnmatchcase(
        filename.casefold(), pat_cf
    )


def _search_files_sync(
    path: str,
    query: str | None,
    glob: str,
    regex: bool,
    case_sensitive: bool,
    max_results: int,
    roots: list[Path] | None,
) -> str:
    root = _resolve_path(path or ".", roots)
    if not root.is_dir():
        raise ToolError(f"Not a directory: {root}")
    limit = max(1, min(MAX_SEARCH_RESULTS, int(max_results)))
    norm_roots = _normalize_roots(roots)

    compiled: re.Pattern[str] | None = None
    compiled_bytes: re.Pattern[bytes] | None = None
    if query:
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            compiled = re.compile(query if regex else re.escape(query), flags)
        except re.error as exc:
            raise ToolError(f"Invalid regex: {exc}") from exc
        if query.isascii() or case_sensitive or (not regex and query.lower() == query.upper()):
            try:
                q_bytes = query.encode("utf-8")
                compiled_bytes = re.compile(q_bytes if regex else re.escape(q_bytes), flags)
            except re.error:
                compiled_bytes = None

    rows: list[str] = []
    out_bytes = 0
    files_scanned = 0
    truncated = False

    stack: list[tuple[str, str]] = [(str(root), "")]
    while stack and not truncated:
        cur_dir_str, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir_str) as it:
                entries = list(it)
        except OSError:
            continue

        subdirs: list[tuple[str, str]] = []
        file_entries: list[os.DirEntry[str]] = []
        for entry in entries:
            name = entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if name not in _SKIP_SEARCH_DIRS:
                    child_rel = f"{rel_prefix}/{name}" if rel_prefix else name
                    subdirs.append((entry.path, child_rel))
            else:
                file_entries.append(entry)

        subdirs.sort(key=lambda item: item[1].casefold(), reverse=True)
        stack.extend(subdirs)
        file_entries.sort(key=lambda e: e.name.casefold())

        for entry in file_entries:
            if files_scanned >= MAX_SEARCH_FILES_SCANNED:
                truncated = True
                break
            fname = entry.name
            rel_posix = f"{rel_prefix}/{fname}" if rel_prefix else fname
            if not _match_glob(rel_posix, fname, glob, case_sensitive):
                continue
            if norm_roots and entry.is_symlink():
                try:
                    resolved_file = Path(entry.path).resolve()
                except OSError:
                    continue
                if not any(_is_within_root(resolved_file, r) for r in norm_roots):
                    continue
            files_scanned += 1

            try:
                sz = entry.stat(follow_symlinks=True).st_size
            except OSError:
                if compiled is not None:
                    continue
                sz = 0

            if compiled is None:
                line_out = f"{rel_posix} {_fmt_size(sz)}"
                line_bytes = len(line_out.encode("utf-8", errors="replace")) + 1
                if len(rows) >= limit or (rows and out_bytes + line_bytes > MAX_SEARCH_OUTPUT_BYTES):
                    truncated = True
                    break
                rows.append(line_out)
                out_bytes += line_bytes
                continue

            if sz > MAX_SEARCH_FILE_BYTES:
                continue
            try:
                with open(entry.path, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            if b"\x00" in raw[:8192]:
                continue
            if compiled_bytes is not None and not compiled_bytes.search(raw):
                continue
            text = raw.decode("utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), start=1):
                if compiled.search(line):
                    snippet = line.rstrip("\r\n")
                    if len(snippet) > MAX_SEARCH_LINE_CHARS:
                        snippet = snippet[:MAX_SEARCH_LINE_CHARS] + "..."
                    line_out = f"{rel_posix}:{lineno}: {snippet}"
                    line_bytes = len(line_out.encode("utf-8", errors="replace")) + 1
                    if len(rows) >= limit or (
                        rows and out_bytes + line_bytes > MAX_SEARCH_OUTPUT_BYTES
                    ):
                        truncated = True
                        break
                    rows.append(line_out)
                    out_bytes += line_bytes
            if truncated:
                break

    mode = "content" if compiled is not None else "files"
    suffix = " truncated" if truncated else ""
    header = f"SEARCH {root} mode={mode} matches={len(rows)}{suffix}"
    return "\n".join([header] + rows)


def _parse_batch_entry(raw: str) -> tuple[str, int | None, int | None]:
    cleaned = raw.strip()
    m = _SLICE_SPEC_RE.match(cleaned)
    if m:
        candidate_path = m.group(1)
        if candidate_path and not (len(candidate_path) == 1 and os.name == "nt"):
            try:
                exact_exists = Path(cleaned).expanduser().is_file()
            except OSError:
                exact_exists = False
            if not exact_exists:
                start_line = int(m.group(2))
                end_line = int(m.group(3)) if m.group(3) is not None else start_line
                return candidate_path, start_line, end_line
    return cleaned, None, None


def _read_files_batch_sync(
    paths: list[str],
    max_lines_per_file: int,
    max_total_kb: int,
    roots: list[Path] | None,
) -> str:
    if not isinstance(paths, list) or not paths:
        raise ToolError("paths must be a non-empty list of file paths")
    if len(paths) > MAX_BATCH_PATHS:
        raise ToolError(f"Too many paths ({len(paths)}, max {MAX_BATCH_PATHS})")

    line_cap = max(1, min(1000, int(max_lines_per_file)))
    total_budget = max(4, min(MAX_BATCH_KB, int(max_total_kb))) * 1024

    sections: list[str] = []
    used_bytes = 0

    for idx, raw_entry in enumerate(paths):
        raw_path, start_line, end_line = _parse_batch_entry(str(raw_entry))
        try:
            p = _resolve_path(raw_path, roots)
            if not p.is_file():
                raise ToolError(f"Not a file: {p}")
            size = p.stat().st_size
            if size > MAX_READ_BYTES:
                raise ToolError(f"File too large ({size} bytes, max {MAX_READ_BYTES})")
            text = p.read_text(encoding="utf-8", errors="replace")
        except ToolError as exc:
            sec = f"=== {raw_entry} [ERR: {exc}] ==="
            sec_bytes = len(sec.encode("utf-8", errors="replace")) + 2
            sections.append(sec)
            used_bytes += sec_bytes
            continue
        except OSError as exc:
            sec = f"=== {raw_entry} [ERR: {exc}] ==="
            sec_bytes = len(sec.encode("utf-8", errors="replace")) + 2
            sections.append(sec)
            used_bytes += sec_bytes
            continue

        lines = text.splitlines()
        total_lines = len(lines)
        file_truncated = False
        if start_line is not None:
            s = max(1, start_line)
            req_e = total_lines if end_line is None else min(total_lines, end_line)
            if req_e >= s and (req_e - s + 1) > line_cap:
                e = s + line_cap - 1
                file_truncated = True
            else:
                e = req_e
            if s > e:
                body = ""
                span = f"lines {s}-{e}/{total_lines}"
            else:
                body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
                span = f"lines {s}-{e}/{total_lines}"
        else:
            if total_lines > line_cap:
                body = "\n".join(lines[:line_cap])
                file_truncated = True
                span = f"lines 1-{line_cap}/{total_lines}"
            else:
                body = text
                span = f"lines 1-{total_lines}/{total_lines}"

        header = f"=== {p} ({span}{', truncated' if file_truncated else ''}) ==="
        sec = f"{header}\n{body}" if body else header
        sec_encoded = sec.encode("utf-8", errors="replace")
        remaining = total_budget - used_bytes
        if remaining <= 0:
            skipped = len(paths) - idx
            sections.append(
                f"[truncated: total batch budget ({total_budget} bytes) reached; {skipped} file(s) skipped]"
            )
            break
        if len(sec_encoded) > remaining:
            clipped = sec_encoded[:remaining].decode("utf-8", errors="ignore")
            skipped = len(paths) - idx - 1
            tail_note = (
                f"\n[truncated: total batch budget ({total_budget} bytes) reached"
                + (f"; {skipped} remaining file(s) skipped]" if skipped else "]")
            )
            sections.append(clipped + tail_note)
            break
        sections.append(sec)
        used_bytes += len(sec_encoded) + 2

    return "\n\n".join(sections)


def register_fs_tools(
    mcp: MCPServer,
    allowed_roots: list[Path] | None = None,
    stop_guard: Any | None = None,
) -> None:
    """Register all 9 local filesystem tools on the given MCPServer."""
    normalized_roots = _normalize_roots(allowed_roots)

    @mcp.tool()
    async def read_file(
        path: str,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> str:
        """Read UTF-8 file (optional 1-based start_line/end_line)."""
        return await asyncio.to_thread(_read_sync, path, start_line, end_line, normalized_roots)

    @mcp.tool()
    async def write_file(path: str, content: str, append: bool = False) -> str:
        """Write or append UTF-8 file (auto-creates parent dirs)."""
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
        """Replace exact text in file (CRLF-aware)."""
        return await asyncio.to_thread(
            _edit_sync, path, old_text, new_text, replace_all, normalized_roots, stop_guard
        )

    @mcp.tool()
    async def list_directory(path: str = ".", show_hidden: bool = True) -> str:
        """List directory entries."""
        return await asyncio.to_thread(_list_sync, path, show_hidden, normalized_roots)

    @mcp.tool()
    async def mkdir(path: str) -> str:
        """Create directory recursively."""
        return await asyncio.to_thread(_mkdir_sync, path, normalized_roots, stop_guard)

    @mcp.tool()
    async def move_path(
        source: str,
        destination: str,
        overwrite: bool = False,
    ) -> str:
        """Move or rename file/directory."""
        return await asyncio.to_thread(
            _move_sync, source, destination, overwrite, normalized_roots, stop_guard
        )

    @mcp.tool()
    async def delete_path(
        path: str,
        confirm: bool = False,
        recursive: bool = False,
    ) -> str:
        """Delete file/directory (requires confirm=True; blocks system roots)."""
        return await asyncio.to_thread(
            _delete_sync, path, confirm, recursive, normalized_roots, stop_guard
        )

    @mcp.tool()
    async def search_files(
        path: str = ".",
        query: str | None = None,
        glob: str = "*",
        regex: bool = False,
        case_sensitive: bool = False,
        max_results: int = 50,
    ) -> str:
        """Search files by glob and/or text/regex content."""
        return await asyncio.to_thread(
            _search_files_sync,
            path,
            query,
            glob,
            regex,
            case_sensitive,
            max_results,
            normalized_roots,
        )

    @mcp.tool()
    async def read_files_batch(
        paths: list[str],
        max_lines_per_file: int = DEFAULT_BATCH_MAX_LINES,
        max_total_kb: int = DEFAULT_BATCH_MAX_KB,
    ) -> str:
        """Read multiple files in 1 call (supports 'path:start-end' slices)."""
        return await asyncio.to_thread(
            _read_files_batch_sync,
            paths,
            max_lines_per_file,
            max_total_kb,
            normalized_roots,
        )

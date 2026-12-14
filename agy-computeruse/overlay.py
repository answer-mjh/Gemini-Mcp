"""Non-intrusive screen edge glow + floating status pill (Codex Computer Use style).

Renders true per-pixel alpha Win32 layered windows (UpdateLayeredWindow):
- Rich, softly breathing inward-fading edge glow around all four screen edges (seamless corners)
- Centered anti-aliased glassmorphic pill at the top with pulsing status dot, large crisp text,
  smooth light shimmer sweep, and styled "按 [Esc] 取消" keycap badge
- Click-through & non-activating (WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST)
- Excluded from screen capture (WDA_EXCLUDEFROMCAPTURE) so screenshots/OCR never see it
- State-driven auto-hide after activity ends; instant hide on Esc / emergency_stop
"""

from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
import json
import math
import os
from pathlib import Path
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PIL import Image, ImageDraw, ImageFont

import win_api

OVERLAY_CLASS_NAME = "GeminiComputerUseOverlay"

# Exact OpenAI Codex Windows accent blue (#0169CC)
_DEFAULT_HEX_COLOR = "#0169CC"
_DEFAULT_PRIMARY_TEXT = "Gemini 正在使用你的电脑"
_DEFAULT_CANCEL_TEXT = "按 Esc 取消"

_BASE_GLOW_DEPTH_PX = 75
_BASE_PILL_TOP_MARGIN = 22
_BASE_PILL_HEIGHT = 56
_BASE_PILL_PAD_X = 24
_BASE_PILL_ITEM_GAP = 14
_BASE_PILL_SHADOW_PAD = 28
_ANIM_FRAMES = 28
_ANIM_INTERVAL_S = 0.045  # ~22 fps (~1.26s full cycle: smooth sweep + pulse)
_FLASH_FRAMES = 10
_FLASH_INTERVAL_S = 0.032  # ~320ms total click ripple
_BASE_FLASH_SIZE = 64
_CURSOR_GLIDE_S = 0.20  # ~200ms cubic ease-out glide
_CURSOR_PRESS_S = 0.12  # ~120ms tactile click press
_CURSOR_INTERVAL_S = 0.016  # ~60fps while gliding
_BASE_CURSOR_SIZE = 44
_LINGER_S = 2.5

_WS_POPUP = 0x80000000
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOACTIVATE = 0x08000000
_OVERLAY_EX_STYLE = (
    _WS_EX_TOPMOST
    | _WS_EX_TRANSPARENT
    | _WS_EX_TOOLWINDOW
    | _WS_EX_LAYERED
    | _WS_EX_NOACTIVATE
)

_ULW_ALPHA = 0x00000002
_AC_SRC_OVER = 0x00
_AC_SRC_ALPHA = 0x01
_DIB_RGB_COLORS = 0
_BI_RGB = 0

_SW_HIDE = 0
_SW_SHOWNOACTIVATE = 4
_HWND_TOPMOST = ct.c_void_p(-1)
_SWP_NOACTIVATE = 0x0010
_SWP_SHOWWINDOW = 0x0040
_WDA_EXCLUDEFROMCAPTURE = 0x00000011
_GWL_EXSTYLE = -20

_WM_QUIT = 0x0012
_WM_APP_SHOW = 0x8001
_WM_APP_HIDE = 0x8002
_WM_APP_CLOSE = 0x8003
_WM_APP_FLASH = 0x8004
_WM_APP_CURSOR = 0x8005
_QS_ALLINPUT = 0x04FF

_GA_ROOT = 2
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_MONITOR_DEFAULTTONEAREST = 2
_MDT_EFFECTIVE_DPI = 0
_CREATE_NO_WINDOW = 0x08000000
_ANIMATOR_OWNER = "agy"
_ANIMATOR_TIMEOUT_MS = 1200
_ANIMATOR_RESTART_COOLDOWN_S = 5.0
_ANIMATOR_DEFAULT_REL_PATH = (
    Path("Programs")
    / "DeepSeek Harness"
    / "resources"
    / "app.asar.unpacked"
    / "dsh"
    / "node_modules"
    / "@deepseek-ai"
    / "dsh-cua-animations"
    / "native"
    / "bin"
    / "win32-x64"
    / "dsh-cua-animator.exe"
)

_LRESULT = ct.c_ssize_t
_WNDPROC = ct.WINFUNCTYPE(_LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class _WNDCLASSEXW(ct.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ct.c_int),
        ("cbWndExtra", ct.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class _SIZE(ct.Structure):
    _fields_ = [("cx", wt.LONG), ("cy", wt.LONG)]


class _POINT(ct.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class _BLENDFUNCTION(ct.Structure):
    _fields_ = [
        ("BlendOp", wt.BYTE),
        ("BlendFlags", wt.BYTE),
        ("SourceConstantAlpha", wt.BYTE),
        ("AlphaFormat", wt.BYTE),
    ]


# Overlay-specific Win32 bindings (reusing win_api DLL handles, _fn, BITMAPINFO, and common funcs)
_def_wnd_proc = win_api._fn(win_api.user32, "DefWindowProcW", _LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_reg_class_ex = win_api._fn(win_api.user32, "RegisterClassExW", wt.ATOM, ct.POINTER(_WNDCLASSEXW))
_create_window_ex = win_api._fn(
    win_api.user32,
    "CreateWindowExW",
    wt.HWND,
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ct.c_int, ct.c_int, ct.c_int, ct.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
)
_destroy_window = win_api._fn(win_api.user32, "DestroyWindow", wt.BOOL, wt.HWND)
_show_window = win_api._fn(win_api.user32, "ShowWindow", wt.BOOL, wt.HWND, ct.c_int)
_set_window_pos = win_api._fn(
    win_api.user32, "SetWindowPos", wt.BOOL,
    wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT,
)
_update_layered_window = win_api._fn(
    win_api.user32, "UpdateLayeredWindow", wt.BOOL,
    wt.HWND, wt.HDC, ct.POINTER(_POINT), ct.POINTER(_SIZE),
    wt.HDC, ct.POINTER(_POINT), wt.COLORREF, ct.POINTER(_BLENDFUNCTION), wt.DWORD,
)
_set_display_affinity = win_api._fn(win_api.user32, "SetWindowDisplayAffinity", wt.BOOL, wt.HWND, wt.DWORD)
_set_window_long_ptr = win_api._fn(
    win_api.user32,
    "SetWindowLongPtrW" if ct.sizeof(ct.c_void_p) == 8 else "SetWindowLongW",
    ct.c_ssize_t,
    wt.HWND,
    ct.c_int,
    ct.c_ssize_t,
)
_get_cursor_pos = win_api._fn(win_api.user32, "GetCursorPos", wt.BOOL, ct.POINTER(_POINT))
_set_thread_dpi_ctx = (
    win_api._fn(win_api.user32, "SetThreadDpiAwarenessContext", ct.c_void_p, ct.c_void_p)
    if hasattr(win_api.user32, "SetThreadDpiAwarenessContext")
    else None
)
_get_dc = win_api._fn(win_api.user32, "GetDC", wt.HDC, wt.HWND)
_wait_message = win_api._fn(win_api.user32, "WaitMessage", wt.BOOL)
_msg_wait = win_api._fn(
    win_api.user32, "MsgWaitForMultipleObjects", wt.DWORD,
    wt.DWORD, ct.c_void_p, wt.BOOL, wt.DWORD, wt.DWORD,
)
_translate_msg = win_api._fn(win_api.user32, "TranslateMessage", wt.BOOL, ct.POINTER(wt.MSG))
_dispatch_msg = win_api._fn(win_api.user32, "DispatchMessageW", _LRESULT, ct.POINTER(wt.MSG))
_create_dib_section = win_api._fn(
    win_api.gdi32, "CreateDIBSection", wt.HBITMAP,
    wt.HDC, ct.POINTER(win_api.BITMAPINFO), wt.UINT,
    ct.POINTER(ct.c_void_p), wt.HANDLE, wt.DWORD,
)
_get_module_handle = win_api._fn(win_api.kernel32, "GetModuleHandleW", wt.HMODULE, wt.LPCWSTR)
_window_from_point = win_api._fn(win_api.user32, "WindowFromPoint", wt.HWND, _POINT)
_get_ancestor = win_api._fn(win_api.user32, "GetAncestor", wt.HWND, wt.HWND, wt.UINT)
_monitor_from_window = win_api._fn(win_api.user32, "MonitorFromWindow", wt.HMONITOR, wt.HWND, wt.DWORD)
_get_class_name = win_api._fn(win_api.user32, "GetClassNameW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)

try:
    _dwmapi = ct.WinDLL("dwmapi", use_last_error=True)
    _dwm_get_window_attr = win_api._fn(
        _dwmapi, "DwmGetWindowAttribute", ct.c_long, wt.HWND, wt.DWORD, ct.c_void_p, wt.DWORD
    )
except Exception:
    _dwm_get_window_attr = None

try:
    _shcore = ct.WinDLL("shcore", use_last_error=True)
    _get_dpi_for_monitor = win_api._fn(
        _shcore,
        "GetDpiForMonitor",
        ct.c_long,
        wt.HMONITOR,
        ct.c_int,
        ct.POINTER(wt.UINT),
        ct.POINTER(wt.UINT),
    )
except Exception:
    _get_dpi_for_monitor = None


def _resolve_native_animator_exe() -> Path | None:
    """Locate dsh-cua-animator.exe unless explicitly disabled via DESKTOP_LITE_NATIVE_ANIMATOR."""
    env = os.environ.get("DESKTOP_LITE_NATIVE_ANIMATOR", "").strip()
    if env:
        if env.lower() in {"0", "false", "no", "off"}:
            return None
        p = Path(env)
        return p if p.is_file() else None
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app_data:
        return None
    candidate = Path(local_app_data) / _ANIMATOR_DEFAULT_REL_PATH
    return candidate if candidate.is_file() else None


def _native_window_bounds(hwnd: int) -> tuple[tuple[int, int, int, int], float] | None:
    """Return ((left, top, right, bottom), scale) matching dsh-cua-animator's drawable checks."""
    if not hwnd:
        return None
    if not win_api._is_window(hwnd) or not win_api._is_visible(hwnd) or win_api._is_iconic(hwnd):
        return None
    if _dwm_get_window_attr is not None:
        cloaked = ct.c_int(0)
        if _dwm_get_window_attr(hwnd, _DWMWA_CLOAKED, ct.byref(cloaked), ct.sizeof(cloaked)) == 0:
            if cloaked.value != 0:
                return None
    rect = wt.RECT()
    got_rect = False
    if _dwm_get_window_attr is not None:
        if (
            _dwm_get_window_attr(
                hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ct.byref(rect), ct.sizeof(rect)
            )
            == 0
        ):
            got_rect = True
    if not got_rect and not win_api._get_window_rect(hwnd, ct.byref(rect)):
        return None
    scale = 1.0
    if _get_dpi_for_monitor is not None:
        hmon = _monitor_from_window(hwnd, _MONITOR_DEFAULTTONEAREST)
        if hmon:
            dx = wt.UINT(96)
            dy = wt.UINT(96)
            if _get_dpi_for_monitor(hmon, _MDT_EFFECTIVE_DPI, ct.byref(dx), ct.byref(dy)) == 0 and dx.value > 0:
                scale = dx.value / 96.0
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width < 80.0 * scale or height < 80.0 * scale:
        return None
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)), scale


def _is_overlay_hwnd(hwnd: int) -> bool:
    buf = ct.create_unicode_buffer(128)
    if _get_class_name(hwnd, buf, 128) > 0 and buf.value == OVERLAY_CLASS_NAME:
        return True
    return False


def _resolve_native_cursor_target(
    x: int, y: int, preferred_hwnd: int | None
) -> tuple[int, tuple[int, int, int, int]] | None:
    """Resolve an animator-compatible HWND and its extended frame rect containing (x, y)."""
    candidates: list[int] = []
    if preferred_hwnd:
        candidates.append(int(preferred_hwnd))
    pt_hwnd = _window_from_point(_POINT(int(x), int(y)))
    if pt_hwnd:
        root_hwnd = _get_ancestor(pt_hwnd, _GA_ROOT) or pt_hwnd
        root_int = int(root_hwnd)
        if root_int and root_int not in candidates:
            candidates.append(root_int)
    for cand in candidates:
        if _is_overlay_hwnd(cand):
            continue
        res = _native_window_bounds(cand)
        if res is None:
            continue
        bounds, _scale = res
        left, top, right, bottom = bounds
        if left <= x <= right and top <= y <= bottom:
            return cand, bounds
    return None


class _NativeAnimatorClient:
    """Persistent stdin/stdout NDJSON client for dsh-cua-animator.exe (pointer-only, no border)."""

    def __init__(self, exe_path: Path | None = None) -> None:
        self._exe_path = exe_path if exe_path is not None else _resolve_native_animator_exe()
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader: threading.Thread | None = None
        self._next_id = 0
        self._closed = False
        self._has_active_pointer = False
        self._last_window: int | None = None
        self._retry_after = 0.0

    @property
    def available(self) -> bool:
        return self._exe_path is not None and not self._closed

    def start(self) -> bool:
        with self._lock:
            return self._ensure_proc_locked()

    def _ensure_proc_locked(self) -> bool:
        if self._closed or self._exe_path is None:
            return False
        if self._proc is not None and self._proc.poll() is None:
            return True
        now = time.monotonic()
        if now < self._retry_after:
            return False
        self._proc = None
        self._has_active_pointer = False
        self._last_window = None
        try:
            proc = subprocess.Popen(
                [str(self._exe_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            self._retry_after = now + _ANIMATOR_RESTART_COOLDOWN_S
            return False
        self._proc = proc
        self._reader = threading.Thread(
            target=self._drain_stdout, args=(proc,), name="gemini-animator-stdout", daemon=True
        )
        self._reader.start()
        if not self._write_locked({"method": "configure", "reducedMotion": False}):
            self._retry_after = now + _ANIMATOR_RESTART_COOLDOWN_S
            return False
        return True

    def _drain_stdout(self, proc: subprocess.Popen[str]) -> None:
        stdout = proc.stdout
        if stdout is None:
            return
        try:
            for _line in stdout:
                pass
        except Exception:
            pass

    def _write_locked(self, payload: dict[str, Any]) -> bool:
        proc = self._proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            self._proc = None
            return False
        self._next_id += 1
        msg = {"id": self._next_id, **payload}
        try:
            proc.stdin.write(json.dumps(msg, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            return True
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
            self._proc = None
            self._has_active_pointer = False
            self._last_window = None
            self._retry_after = time.monotonic() + _ANIMATOR_RESTART_COOLDOWN_S
            return False

    def point(
        self,
        hwnd: int,
        rel_x: float,
        rel_y: float,
        *,
        gesture: dict[str, Any],
        timeout_ms: int = _ANIMATOR_TIMEOUT_MS,
    ) -> bool:
        with self._lock:
            if not self._ensure_proc_locked():
                return False
            # Clear previous window's pointer immediately when switching target windows
            # so two native pointers never appear on screen simultaneously.
            if self._has_active_pointer and self._last_window is not None and self._last_window != hwnd:
                self._write_locked({"method": "configure", "reducedMotion": True})
                self._write_locked({"method": "clear", "owner": _ANIMATOR_OWNER})
                self._write_locked({"method": "configure", "reducedMotion": False})
                self._has_active_pointer = False
                self._last_window = None
            ok = self._write_locked(
                {
                    "method": "point",
                    "owner": _ANIMATOR_OWNER,
                    "window": str(int(hwnd)),
                    "pointer": {
                        "x": float(rel_x),
                        "y": float(rel_y),
                        "gesture": gesture,
                    },
                    "timeoutMs": max(100, int(timeout_ms)),
                }
            )
            if ok:
                self._has_active_pointer = True
                self._last_window = int(hwnd)
            return ok

    def clear(self, *, instant: bool = False) -> bool:
        with self._lock:
            if not self._has_active_pointer or self._proc is None or self._proc.poll() is not None:
                self._has_active_pointer = False
                self._last_window = None
                return False
            if instant:
                self._write_locked({"method": "configure", "reducedMotion": True})
                self._write_locked({"method": "clear", "owner": _ANIMATOR_OWNER})
                self._write_locked({"method": "configure", "reducedMotion": False})
            else:
                self._write_locked({"method": "clear", "owner": _ANIMATOR_OWNER})
            self._has_active_pointer = False
            self._last_window = None
            return True

    def close(self) -> None:
        with self._lock:
            self._closed = True
            proc = self._proc
            if proc is not None and proc.poll() is None:
                if self._has_active_pointer:
                    self._write_locked({"method": "configure", "reducedMotion": True})
                    self._write_locked({"method": "clear", "owner": _ANIMATOR_OWNER})
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except Exception:
                    pass
            self._proc = None
            self._has_active_pointer = False
            self._last_window = None
        if proc is not None:
            try:
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _parse_rgb(hex_str: str) -> tuple[int, int, int]:
    s = hex_str.strip().lstrip("#")
    if len(s) != 6:
        s = _DEFAULT_HEX_COLOR.lstrip("#")
    try:
        return int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)
    except ValueError:
        return 1, 105, 204


def _clamp8(v: float) -> int:
    return max(0, min(255, int(round(v))))


def _mix_rgb(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        _clamp8(a[0] + (b[0] - a[0]) * t),
        _clamp8(a[1] + (b[1] - a[1]) * t),
        _clamp8(a[2] + (b[2] - a[2]) * t),
    )


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def _lin(c: int) -> float:
        s = c / 255.0
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(rgb[0]) + 0.7152 * _lin(rgb[1]) + 0.0722 * _lin(rgb[2])


def _enabled_by_env() -> bool:
    val = os.environ.get("DESKTOP_LITE_OVERLAY", "1").strip().lower()
    return val not in {"0", "false", "off", "no"}


def _ui_scale(sh: int) -> float:
    """Scale overlay geometry smoothly for 1080p / 1440p / 4K displays."""
    return max(1.0, min(1.85, sh / 1080.0))


def _font_search_dirs() -> list[Path]:
    dirs = [Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        dirs.append(Path(local_app) / "Microsoft" / "Windows" / "Fonts")
    return dirs


def _find_font_file(names: tuple[str, ...]) -> Path | None:
    dirs = _font_search_dirs()
    for name in names:
        for d in dirs:
            path = d / name
            if path.exists():
                return path
    return None


def _load_ui_font(
    size: int,
    candidates: tuple[str, ...],
    *,
    weight: int,
    var_names: tuple[str, ...] = (),
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont | None:
    """Shared TrueType/Variable font loader with optional variation axis configuration."""
    from PIL import ImageFont

    found = _find_font_file(candidates)
    if found is None:
        return None
    try:
        font = ImageFont.truetype(str(found), size)
        fname = found.name.lower()
        if fname in var_names:
            try:
                if fname == "seguivar.ttf":
                    axes = font.get_variation_axes()
                    if len(axes) >= 2:
                        font.set_variation_by_axes([max(8, min(36, size // 2)), weight])
                else:
                    font.set_variation_by_axes([weight])
            except Exception:
                pass
        return font
    except Exception:
        return None


def _load_font(
    size: int, bold: bool = False, weight: int | None = None
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a modern CJK-capable sans-serif font (prefers Noto Sans SC Variable like Codex UI)."""
    from PIL import ImageFont

    target_w = weight if weight is not None else (540 if bold else 420)
    vf_names = ("NotoSansSC-VF.ttf", "NotoSansCJKsc-VF.ttf", "SourceHanSansSC-VF.ttf")
    vf_font = _load_ui_font(
        size, vf_names, weight=target_w, var_names=tuple(n.lower() for n in vf_names)
    )
    if vf_font is not None:
        return vf_font
    fallbacks = (
        ("YuGothM.ttc", "msyh.ttc", "seguisb.ttf", "msyhbd.ttc")
        if target_w >= 500
        else ("YuGothR.ttc", "msyhl.ttc", "msyh.ttc", "segoeui.ttf")
    )
    return _load_ui_font(size, fallbacks, weight=target_w) or ImageFont.load_default()


def _load_latin_font(size: int, weight: int = 540) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load crisp native Latin UI font (Segoe UI Variable / Segoe UI SemiBold, matching Codex Windows)."""
    candidates = (
        ("SegUIVar.ttf", "seguisb.ttf", "segoeui.ttf", "arialbd.ttf")
        if weight >= 500
        else ("SegUIVar.ttf", "segoeui.ttf", "seguisb.ttf", "arial.ttf")
    )
    font = _load_ui_font(size, candidates, weight=weight, var_names=("seguivar.ttf",))
    return font if font is not None else _load_font(size, weight=weight)


def _split_script_runs(text: str) -> list[tuple[bool, str]]:
    """Split text into contiguous (is_ascii, substring) runs for clean Latin/CJK font pairing."""
    if not text:
        return []
    runs: list[tuple[bool, str]] = []
    cur_ascii = ord(text[0]) < 128
    buf = [text[0]]
    for ch in text[1:]:
        is_asc = ord(ch) < 128
        if is_asc == cur_ascii:
            buf.append(ch)
        else:
            runs.append((cur_ascii, "".join(buf)))
            cur_ascii = is_asc
            buf = [ch]
    runs.append((cur_ascii, "".join(buf)))
    return runs


def _measure_runs(
    draw: ImageDraw.ImageDraw,
    text: str,
    latin_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    cjk_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> tuple[int, int, int, int, float]:
    """Measure mixed-script text on a shared baseline (anchor='ls'). Returns (x0, y0, x1, y1, advance)."""
    x = 0.0
    min_x, min_y, max_x, max_y = 10**9, 10**9, -(10**9), -(10**9)
    for is_asc, seg in _split_script_runs(text):
        font = latin_font if is_asc else cjk_font
        box = draw.textbbox((x, 0), seg, font=font, anchor="ls")
        min_x = min(min_x, box[0])
        min_y = min(min_y, box[1])
        max_x = max(max_x, box[2])
        max_y = max(max_y, box[3])
        x += draw.textlength(seg, font=font)
    if min_x > max_x:
        return 0, 0, 0, 0, 0.0
    return int(math.floor(min_x)), int(math.floor(min_y)), int(math.ceil(max_x)), int(math.ceil(max_y)), x


def _draw_runs(
    draw: ImageDraw.ImageDraw,
    x: float,
    baseline_y: float,
    text: str,
    latin_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    cjk_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: object,
) -> None:
    """Draw mixed-script text on a shared baseline (anchor='ls') with Latin/CJK font pairing."""
    cur_x = x
    for is_asc, seg in _split_script_runs(text):
        font = latin_font if is_asc else cjk_font
        draw.text((cur_x, baseline_y), seg, font=font, fill=fill, anchor="ls")
        cur_x += draw.textlength(seg, font=font)


def _rgba_to_premul_bgra(img: Image.Image) -> bytes:
    """Convert PIL RGBA image to premultiplied BGRA bytes expected by UpdateLayeredWindow."""
    from PIL import Image, ImageChops

    rgba = img.convert("RGBA")
    r, g, b, a = rgba.split()
    r_p = ImageChops.multiply(r, a)
    g_p = ImageChops.multiply(g, a)
    b_p = ImageChops.multiply(b, a)
    return Image.merge("RGBA", (b_p, g_p, r_p, a)).tobytes()


def _glow_alpha_and_rgb(
    d: int, depth: int, accent: tuple[int, int, int]
) -> tuple[tuple[int, int, int], float]:
    """Luminous multi-stage Codex edge rim + wide soft inward bloom."""
    rim_rgb = _mix_rgb(accent, (150, 220, 255), 0.45)
    inner_rim = _mix_rgb(accent, (110, 195, 255), 0.22)
    if d == 0:
        return rim_rgb, 0.94
    if d == 1:
        return _mix_rgb(rim_rgb, inner_rim, 0.40), 0.84
    if d == 2:
        return inner_rim, 0.72
    if d == 3:
        return _mix_rgb(inner_rim, accent, 0.55), 0.60
    t = (d - 3) / max(1.0, depth - 3)
    # Smooth two-stage falloff: vibrant near edge, airy soft bloom inward
    alpha = 0.56 * ((1.0 - t) ** 2.25)
    rgb = _mix_rgb(inner_rim, accent, min(1.0, t * 2.2))
    return rgb, alpha


def _pack_premul_bgra(rgb: tuple[int, int, int], alpha: float) -> bytes:
    a = _clamp8(alpha * 255.0)
    b = (rgb[2] * a + 127) // 255
    g = (rgb[1] * a + 127) // 255
    r = (rgb[0] * a + 127) // 255
    return bytes((b, g, r, a))


def _build_edge_buffers(
    sw: int,
    sh: int,
    accent: tuple[int, int, int],
    depth: int | None = None,
    *,
    origin: tuple[int, int] = (0, 0),
    min_depth: int = 12,
) -> list[tuple[int, int, int, int, bytes]]:
    """Build 4 seamless edge-glow buffers around (origin, sw, sh): (x, y, w, h, premul_bgra)."""
    scale = _ui_scale(sh)
    target_depth = depth if depth is not None else int(round(_BASE_GLOW_DEPTH_PX * scale))
    d = max(min_depth, min(target_depth, sw // 4, sh // 4))
    profile = [_glow_alpha_and_rgb(i, d, accent) for i in range(d)]
    px_bytes = [_pack_premul_bgra(rgb, a) for rgb, a in profile]

    # Smooth corner blend via screen/over compositing: a = 1 - (1 - ax) * (1 - ay).
    # At y == d-1 (ay -> 0), a == ax so top/bottom strips join left/right with zero seam.
    def _corner_px(dx: int, dy: int) -> bytes:
        rgb_x, ax = profile[dx]
        rgb_y, ay = profile[dy]
        a = 1.0 - (1.0 - ax) * (1.0 - ay)
        rgb = rgb_x if ax >= ay else rgb_y
        return _pack_premul_bgra(rgb, a)

    # Top strip: (x0, y0, sw, d)
    top_rows = bytearray()
    for y in range(d):
        row = bytearray(px_bytes[y] * sw)
        for x in range(d):
            p = _corner_px(x, y)
            row[x * 4 : x * 4 + 4] = p
            rx = sw - 1 - x
            row[rx * 4 : rx * 4 + 4] = p
        top_rows.extend(row)

    # Bottom strip: (x0, y0+sh-d, sw, d) — exact vertical mirror of top strip by row slices
    top_bytes = bytes(top_rows)
    row_stride = sw * 4
    bot_bytes = b"".join(
        top_bytes[(d - 1 - y) * row_stride : (d - y) * row_stride] for y in range(d)
    )

    mid_h = max(1, sh - 2 * d)
    left_row = b"".join(px_bytes[x] for x in range(d))
    right_row = b"".join(px_bytes[d - 1 - x] for x in range(d))
    x0, y0 = origin

    return [
        (x0, y0, sw, d, top_bytes),
        (x0, y0 + sh - d, sw, d, bot_bytes),
        (x0, y0 + d, d, mid_h, left_row * mid_h),
        (x0 + sw - d, y0 + d, d, mid_h, right_row * mid_h),
    ]


class _FlashAnimator:
    """Lazy-cached expanding click-point highlight ripple (premultiplied BGRA)."""

    def __init__(self, accent: tuple[int, int, int], scale: float = 1.0) -> None:
        sz = max(48, int(round(_BASE_FLASH_SIZE * scale)))
        if sz % 2 == 1:
            sz += 1
        self.size = sz
        self.frame_count = _FLASH_FRAMES
        self._accent = accent
        self._scale = scale
        self._frames: list[bytes | None] = [None] * _FLASH_FRAMES

    def get_frame(self, idx: int) -> bytes:
        idx = max(0, min(self.frame_count - 1, idx))
        cached = self._frames[idx]
        if cached is not None:
            return cached
        from PIL import Image, ImageDraw, ImageFilter

        sz = self.size
        half = sz / 2.0
        t = idx / max(1, self.frame_count - 1)
        img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)

        max_r = half - max(3.0, 3.5 * self._scale)
        min_r = max(4.0, 5.0 * self._scale)
        ring_r = min_r + (max_r - min_r) * (1.0 - (1.0 - t) ** 2)
        ring_a = _clamp8(235.0 * ((1.0 - t) ** 1.35))
        rim_rgb = _mix_rgb(self._accent, (170, 228, 255), 0.55)
        stroke_w = max(2, int(round((3.2 - 1.4 * t) * self._scale)))
        draw.ellipse(
            (half - ring_r, half - ring_r, half + ring_r, half + ring_r),
            outline=(*rim_rgb, ring_a),
            width=stroke_w,
        )
        if t < 0.65:
            core_t = t / 0.65
            core_r = max(2.0, (5.5 * (1.0 - 0.55 * core_t)) * self._scale)
            core_a = _clamp8(210.0 * ((1.0 - core_t) ** 1.5))
            draw.ellipse(
                (half - core_r, half - core_r, half + core_r, half + core_r),
                fill=(255, 255, 255, core_a),
            )
        glow = img.filter(ImageFilter.GaussianBlur(radius=1.4 * self._scale))
        combined = Image.alpha_composite(glow, img)
        packed = _rgba_to_premul_bgra(combined)
        self._frames[idx] = packed
        return packed


class _CursorRenderer:
    """2x-supersampled dsh-style gliding virtual pointer (normal + click-pressed premultiplied BGRA)."""

    _ARROW_PTS: tuple[tuple[float, float], ...] = (
        (0.0, 0.0),
        (0.0, 21.5),
        (5.2, 16.8),
        (8.6, 23.8),
        (11.6, 22.4),
        (8.3, 15.6),
        (15.4, 15.2),
    )

    def __init__(self, accent: tuple[int, int, int], scale: float = 1.0) -> None:
        sz = max(36, int(round(_BASE_CURSOR_SIZE * scale)))
        if sz % 2 == 1:
            sz += 1
        self.size = sz
        self.hot_x = max(5, int(round(7.0 * scale)))
        self.hot_y = max(5, int(round(7.0 * scale)))
        self._accent = accent
        self._scale = scale
        self._frames: dict[bool, bytes] = {}

    def get_frame(self, pressed: bool = False) -> bytes:
        cached = self._frames.get(pressed)
        if cached is not None:
            return cached
        from PIL import Image, ImageDraw, ImageFilter

        ss = 2
        sz = self.size
        W = sz * ss
        hx = self.hot_x * ss
        hy = self.hot_y * ss
        k = self._scale * ss * (0.86 if pressed else 1.0)
        pts = [(hx + px * k, hy + py * k) for px, py in self._ARROW_PTS]

        # 1. Soft drop shadow + subtle accent halo
        shadow = Image.new("RGBA", (W, W), (0, 0, 0, 0))
        sd = ImageDraw.Draw(shadow)
        off_x = 1.3 * self._scale * ss
        off_y = 2.1 * self._scale * ss
        sd.polygon([(x + off_x, y + off_y) for x, y in pts], fill=(6, 18, 42, 138))
        sd.polygon(pts, fill=(*self._accent, 92))
        shadow = shadow.filter(ImageFilter.GaussianBlur(radius=2.0 * self._scale * ss))

        # 2. Uniform rounded white outer stroke via morphological dilation of arrow mask
        mask = Image.new("L", (W, W), 0)
        ImageDraw.Draw(mask).polygon(pts, fill=255)
        dilate_r = max(2, int(round(1.9 * self._scale * ss)))
        dilate_k = dilate_r * 2 + 1
        if dilate_k % 2 == 0:
            dilate_k += 1
        border_mask = mask.filter(ImageFilter.MaxFilter(size=dilate_k))
        border_layer = Image.new("RGBA", (W, W), (255, 255, 255, 250))
        border_layer.putalpha(border_mask)

        # 3. Accent body fill with subtle top-left luminous sheen
        base_rgb = (
            _mix_rgb(self._accent, (125, 210, 255), 0.30) if pressed else self._accent
        )
        top_rgb = _mix_rgb(base_rgb, (255, 255, 255), 0.24)
        grad_strip = Image.new("RGBA", (1, W), (0, 0, 0, 0))
        gpx = grad_strip.load()
        span_y = max(1.0, 24.0 * k)
        for y in range(W):
            t = max(0.0, min(1.0, (y - hy) / span_y))
            rgb = _mix_rgb(top_rgb, base_rgb, t)
            gpx[0, y] = (*rgb, 255)
        body_layer = grad_strip.resize((W, W), Image.Resampling.NEAREST)
        body_layer.putalpha(mask)

        canvas = Image.alpha_composite(shadow, border_layer)
        canvas = Image.alpha_composite(canvas, body_layer)

        # Subtle bright tip highlight on click press
        if pressed:
            tip_layer = Image.new("RGBA", (W, W), (0, 0, 0, 0))
            tr = max(2.0, 3.0 * self._scale * ss)
            tip_rgb = _mix_rgb(self._accent, (215, 245, 255), 0.65)
            ImageDraw.Draw(tip_layer).ellipse(
                (hx - tr, hy - tr, hx + tr, hy + tr),
                fill=(*tip_rgb, 185),
            )
            tip_layer = tip_layer.filter(ImageFilter.GaussianBlur(radius=0.8 * self._scale * ss))
            canvas = Image.alpha_composite(canvas, tip_layer)

        down = canvas.resize((sz, sz), Image.Resampling.LANCZOS)
        packed = _rgba_to_premul_bgra(down)
        self._frames[pressed] = packed
        return packed


def _shimmer_strip(
    win_w: int,
    win_h: int,
    center_x: float,
    band: float,
    base_rgba: tuple[int, int, int, int],
    pixel_fn: Any,
) -> Image.Image:
    """Build a 1D cosine-windowed horizontal shimmer strip stretched vertically."""
    from PIL import Image

    strip = Image.new("RGBA", (win_w, 1), base_rgba)
    px = strip.load()
    x0 = max(0, int(center_x - band))
    x1 = min(win_w, int(center_x + band) + 1)
    for x in range(x0, x1):
        dist = abs(x - center_x) / band
        if dist < 1.0:
            boost = 0.5 * (1.0 + math.cos(dist * math.pi))
            px[x, 0] = pixel_fn(boost)
    return strip.resize((win_w, win_h), Image.Resampling.NEAREST)


class _PillAnimator:
    """Renders 2x-supersampled Codex-style pill with instant frame-0 and lazy frame caching."""

    def __init__(
        self,
        primary_text: str,
        cancel_text: str,
        accent: tuple[int, int, int],
        scale: float = 1.0,
    ) -> None:
        from PIL import Image, ImageDraw, ImageFilter

        ss = 2
        pad = int(round(_BASE_PILL_SHADOW_PAD * scale))
        h = int(round(_BASE_PILL_HEIGHT * scale))
        pad_x = int(round(_BASE_PILL_PAD_X * scale))
        item_gap = int(round(_BASE_PILL_ITEM_GAP * scale))

        # High-contrast foreground selection (WCAG 4.5+ white on Codex #0169CC)
        lum = _relative_luminance(accent)
        dark_text = lum > 0.42
        fg_rgb = (15, 23, 42) if dark_text else (255, 255, 255)
        cancel_alpha = 224 if dark_text else 232
        sep_alpha = 88 if dark_text else 96
        rim_rgb = (15, 23, 42) if dark_text else (255, 255, 255)

        # Larger, crisp Codex-style typography: Segoe UI (Latin) + Noto Sans SC Medium/Regular (CJK)
        primary_px = max(19, int(round(20 * scale)))
        cancel_px = max(15, int(round(16 * scale)))
        keycap_px = max(13, int(round(14 * scale)))

        font_primary_cjk = _load_font(primary_px * ss, weight=530)
        font_primary_lat = _load_latin_font(primary_px * ss, weight=600)
        font_cancel_cjk = _load_font(cancel_px * ss, weight=430)
        font_cancel_lat = _load_latin_font(cancel_px * ss, weight=450)
        font_keycap = _load_latin_font(keycap_px * ss, weight=600)

        probe = ImageDraw.Draw(Image.new("RGBA", (8, 8)))
        p_box = _measure_runs(probe, primary_text, font_primary_lat, font_primary_cjk)
        p_w = p_box[2] - p_box[0]

        # Support styled [Esc] keycap when cancel_text contains "Esc"
        has_keycap = "Esc" in cancel_text
        if has_keycap:
            c_pre, c_post = cancel_text.split("Esc", 1)
            c_pre = c_pre.strip()
            c_post = c_post.strip()
            pre_box = (
                _measure_runs(probe, c_pre, font_cancel_lat, font_cancel_cjk)
                if c_pre
                else (0, 0, 0, 0, 0.0)
            )
            key_box = probe.textbbox((0, 0), "Esc", font=font_keycap)
            post_box = (
                _measure_runs(probe, c_post, font_cancel_lat, font_cancel_cjk)
                if c_post
                else (0, 0, 0, 0, 0.0)
            )
            pre_w = pre_box[2] - pre_box[0]
            key_text_w = key_box[2] - key_box[0]
            post_w = post_box[2] - post_box[0]
            key_pad_x = int(round(9 * scale)) * ss
            key_w = key_text_w + key_pad_x * 2
            key_h = int(round(26 * scale)) * ss
            key_gap = int(round(6 * scale)) * ss
            cancel_total_w = (
                (pre_w + key_gap if c_pre else 0)
                + key_w
                + (key_gap + post_w if c_post else 0)
            )
        else:
            c_box = _measure_runs(probe, cancel_text, font_cancel_lat, font_cancel_cjk)
            cancel_total_w = c_box[2] - c_box[0]

        # Pulsing status dot slot on the left
        dot_slot_w = int(round(18 * scale)) * ss
        dot_gap = int(round(11 * scale)) * ss

        pill_w = max(
            int(round(320 * scale)),
            pad_x * 2
            + math.ceil((dot_slot_w + dot_gap + p_w) / ss)
            + item_gap * 2
            + 2
            + math.ceil(cancel_total_w / ss),
        )
        pill_w = min(pill_w, int(round(980 * scale)))
        win_w = pill_w + pad * 2
        win_h = h + pad * 2

        W, H = win_w * ss, win_h * ss
        P = pad * ss
        PW, PH = pill_w * ss, h * ss
        R = PH // 2

        # 1. Multi-layered soft floating drop shadow at 1x (4x faster, identical smooth blur)
        ambient_rgb = (5, 14, 30)
        r_1x = h // 2
        ambient_shadow = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
        ImageDraw.Draw(ambient_shadow).rounded_rectangle(
            (pad, pad + int(round(7 * scale)), pad + pill_w, pad + h + int(round(7 * scale))),
            radius=r_1x,
            fill=(*ambient_rgb, 96),
        )
        ambient_shadow = ambient_shadow.filter(ImageFilter.GaussianBlur(radius=12 * scale))

        blue_glow = Image.new("RGBA", (win_w, win_h), (0, 0, 0, 0))
        ImageDraw.Draw(blue_glow).rounded_rectangle(
            (pad - 2, pad + int(round(2 * scale)), pad + pill_w + 2, pad + h + int(round(4 * scale))),
            radius=r_1x,
            fill=(*accent, 88),
        )
        blue_glow = blue_glow.filter(ImageFilter.GaussianBlur(radius=9 * scale))

        shadow_1x = Image.alpha_composite(ambient_shadow, blue_glow)

        # 2. Rich vertical gradient pill body at 2x SSAA
        top_rgb = _mix_rgb(accent, (120, 200, 255), 0.22)
        mid_rgb = accent
        bot_rgb = _mix_rgb(accent, (0, 18, 48), 0.22)
        grad = Image.new("RGBA", (PW, PH), (0, 0, 0, 0))
        gd = ImageDraw.Draw(grad)
        for y in range(PH):
            t = y / max(1, PH - 1)
            if t < 0.45:
                col = _mix_rgb(top_rgb, mid_rgb, t / 0.45)
            else:
                col = _mix_rgb(mid_rgb, bot_rgb, (t - 0.45) / 0.55)
            gd.line([(0, y), (PW, y)], fill=(*col, 248))

        # Subtle glass top-half sheen inside the pill
        sheen = Image.new("RGBA", (PW, PH), (0, 0, 0, 0))
        sd = ImageDraw.Draw(sheen)
        for y in range(PH // 2):
            t = y / max(1, PH // 2 - 1)
            a = _clamp8(36 * ((1.0 - t) ** 1.8))
            sd.line([(0, y), (PW, y)], fill=(255, 255, 255, a))
        grad = Image.alpha_composite(grad, sheen)

        pill_mask = Image.new("L", (PW, PH), 0)
        ImageDraw.Draw(pill_mask).rounded_rectangle((0, 0, PW - 1, PH - 1), radius=R, fill=255)

        pill_hi = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        pill_hi.paste(grad, (P, P), pill_mask)

        # Crisp outer dark hairline + inner bright specular rim
        bd = ImageDraw.Draw(pill_hi)
        bd.rounded_rectangle(
            (P, P, P + PW - 1, P + PH - 1),
            radius=R,
            outline=(0, 24, 58, 72),
            width=max(1, ss),
        )
        bd.rounded_rectangle(
            (P + ss, P + ss, P + PW - 1 - ss, P + PH - 1 - ss),
            radius=max(1, R - ss),
            outline=(*rim_rgb, 68 if not dark_text else 42),
            width=max(1, ss),
        )

        # 3. Layout coordinates
        cy = P + PH // 2
        dot_cx = P + pad_x * ss + dot_slot_w // 2
        primary_left = P + pad_x * ss + dot_slot_w + dot_gap
        primary_x = primary_left - p_box[0]
        primary_y = cy - (p_box[1] + p_box[3]) // 2

        sep_x = primary_left + p_w + item_gap * ss
        sep_h = int(round(20 * scale)) * ss
        sep_y0 = cy - sep_h // 2
        bd.rectangle((sep_x, sep_y0, sep_x + ss, sep_y0 + sep_h), fill=(*fg_rgb, sep_alpha))

        cur_x = sep_x + ss + item_gap * ss
        if has_keycap:
            if c_pre:
                pre_y = cy - (pre_box[1] + pre_box[3]) // 2
                _draw_runs(
                    bd,
                    cur_x - pre_box[0],
                    pre_y,
                    c_pre,
                    font_cancel_lat,
                    font_cancel_cjk,
                    (*fg_rgb, cancel_alpha),
                )
                cur_x += pre_w + key_gap

            kx0 = cur_x
            ky0 = cy - key_h // 2
            kx1 = kx0 + key_w
            ky1 = ky0 + key_h
            k_rad = int(round(7 * scale)) * ss
            key_fill = (*fg_rgb, 44 if not dark_text else 28)
            key_outline = (*fg_rgb, 118 if not dark_text else 86)
            bd.rounded_rectangle((kx0, ky0, kx1, ky1), radius=k_rad, fill=key_fill, outline=key_outline, width=max(1, ss))
            key_tx = kx0 + (key_w - key_text_w) // 2 - key_box[0]
            key_ty = cy - (key_box[1] + key_box[3]) // 2
            bd.text((key_tx, key_ty), "Esc", font=font_keycap, fill=(*fg_rgb, 248))
            cur_x = kx1 + key_gap

            if c_post:
                post_y = cy - (post_box[1] + post_box[3]) // 2
                _draw_runs(
                    bd,
                    cur_x - post_box[0],
                    post_y,
                    c_post,
                    font_cancel_lat,
                    font_cancel_cjk,
                    (*fg_rgb, cancel_alpha),
                )
        else:
            c_y = cy - (c_box[1] + c_box[3]) // 2
            _draw_runs(
                bd,
                cur_x - c_box[0],
                c_y,
                cancel_text,
                font_cancel_lat,
                font_cancel_cjk,
                (*fg_rgb, cancel_alpha),
            )

        # 4. Downsample static pill + masks once
        text_mask_hi = Image.new("L", (W, H), 0)
        _draw_runs(
            ImageDraw.Draw(text_mask_hi),
            primary_x,
            primary_y,
            primary_text,
            font_primary_lat,
            font_primary_cjk,
            255,
        )

        pill_mask_full_hi = Image.new("L", (W, H), 0)
        pill_mask_full_hi.paste(pill_mask, (P, P))

        self.win_w = win_w
        self.win_h = win_h
        self.frame_count = _ANIM_FRAMES
        self._pad = pad
        self._pill_w = pill_w
        self._scale = scale
        self._fg_rgb = fg_rgb
        self._shimmer_rgb = (255, 255, 255) if not dark_text else (0, 0, 0)
        self._base_text_alpha = 240 if not dark_text else 232
        self._base_1x = Image.alpha_composite(
            shadow_1x, pill_hi.resize((win_w, win_h), Image.Resampling.LANCZOS)
        )
        self._text_mask_1x = text_mask_hi.resize((win_w, win_h), Image.Resampling.LANCZOS)
        self._pill_mask_1x = pill_mask_full_hi.resize((win_w, win_h), Image.Resampling.LANCZOS)

        self._dot_r_core = 4.6 * scale
        self._text_x0 = primary_left / ss
        self._text_span = max(1, math.ceil(p_w / ss))
        self._shimmer_band = max(56, int(self._text_span * 0.48))
        self._sweep_frames = 20

        halo_box = max(24, int(round(32 * scale)))
        if halo_box % 2 == 1:
            halo_box += 1
        self._halo_box = halo_box
        self._dot_x0 = int(round(dot_cx / ss)) - halo_box // 2
        self._dot_y0 = int(round(cy / ss)) - halo_box // 2
        self._dot_half = halo_box / 2.0

        self._frames: list[bytes | None] = [None] * _ANIM_FRAMES
        # Pre-render frame 0 only so first show is instant (<30ms)
        self.get_frame(0)

    def _make_dot_patch(self, pulse: float) -> Image.Image:
        from PIL import Image, ImageDraw, ImageFilter

        patch = Image.new("RGBA", (self._halo_box, self._halo_box), (0, 0, 0, 0))
        halo_r = self._dot_r_core + (2.0 + 4.8 * pulse) * self._scale
        halo_a = _clamp8(128.0 * (1.0 - 0.65 * pulse))
        dd = ImageDraw.Draw(patch)
        dd.ellipse(
            (self._dot_half - halo_r, self._dot_half - halo_r, self._dot_half + halo_r, self._dot_half + halo_r),
            fill=(*self._fg_rgb, halo_a),
        )
        patch = patch.filter(ImageFilter.GaussianBlur(radius=1.8 * self._scale))
        ImageDraw.Draw(patch).ellipse(
            (
                self._dot_half - self._dot_r_core,
                self._dot_half - self._dot_r_core,
                self._dot_half + self._dot_r_core,
                self._dot_half + self._dot_r_core,
            ),
            fill=(*self._fg_rgb, 252),
        )
        return patch

    def get_frame(self, idx: int) -> bytes:
        idx %= self.frame_count
        cached = self._frames[idx]
        if cached is not None:
            return cached

        from PIL import Image, ImageChops

        win_w, win_h = self.win_w, self.win_h
        frame = self._base_1x.copy()
        phase = idx / self.frame_count

        # (a) Subtle translucent light sweep across the pill body
        if idx < self._sweep_frames:
            progress = idx / max(1, self._sweep_frames - 1)
            sweep_x = self._pad - self._shimmer_band * 0.6 + progress * (self._pill_w + self._shimmer_band * 1.2)
            body_sweep = _shimmer_strip(
                win_w,
                win_h,
                sweep_x,
                self._shimmer_band,
                (255, 255, 255, 0),
                lambda b: (255, 255, 255, _clamp8(26 * (b ** 1.4))),
            )
            r_b, g_b, b_b, a_b = body_sweep.split()
            body_sweep = Image.merge("RGBA", (r_b, g_b, b_b, ImageChops.multiply(a_b, self._pill_mask_1x)))
            frame = Image.alpha_composite(frame, body_sweep)

        # (b) Pulsing live indicator dot + soft expanding halo
        pulse = 0.5 * (1.0 - math.cos(phase * 2.0 * math.pi))
        frame.alpha_composite(self._make_dot_patch(pulse), dest=(self._dot_x0, self._dot_y0))

        # (c) Crisp primary text with smooth bright shimmer highlight
        if idx < self._sweep_frames:
            progress = idx / max(1, self._sweep_frames - 1)
            center_x = self._text_x0 - self._shimmer_band * 0.5 + progress * (self._text_span + self._shimmer_band * 1.0)
            text_layer = _shimmer_strip(
                win_w,
                win_h,
                center_x,
                self._shimmer_band,
                (*self._fg_rgb, self._base_text_alpha),
                lambda b: (
                    *_mix_rgb(self._fg_rgb, self._shimmer_rgb, 0.70 * b),
                    _clamp8(self._base_text_alpha + (255 - self._base_text_alpha) * b),
                ),
            )
        else:
            text_layer = Image.new("RGBA", (win_w, win_h), (*self._fg_rgb, self._base_text_alpha))

        r_t, g_t, b_t, a_t = text_layer.split()
        masked_a = ImageChops.multiply(a_t, self._text_mask_1x)
        frame = Image.alpha_composite(frame, Image.merge("RGBA", (r_t, g_t, b_t, masked_a)))

        packed = _rgba_to_premul_bgra(frame)
        self._frames[idx] = packed
        return packed


def _build_pill_frames(
    primary_text: str,
    cancel_text: str,
    accent: tuple[int, int, int],
    scale: float = 1.0,
) -> tuple[int, int, list[bytes]]:
    anim = _PillAnimator(primary_text, cancel_text, accent, scale=scale)
    return anim.win_w, anim.win_h, [anim.get_frame(i) for i in range(anim.frame_count)]


class ActivityOverlay:
    """Thread-safe Win32 Codex-style screen glow + status pill shown during active MCP control."""

    def __init__(self, color_hex: str | None = None, linger_s: float = _LINGER_S) -> None:
        self._accent_rgb = _parse_rgb(
            color_hex or os.environ.get("DESKTOP_LITE_OVERLAY_COLOR", _DEFAULT_HEX_COLOR)
        )
        self._linger_s = max(0.2, float(linger_s))
        self._lock = threading.Lock()
        self._active_count = 0
        self._want_visible = False
        self._hide_deadline = 0.0
        self._visible = False
        self._closed = False
        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._ready = threading.Event()
        self._init_ok = False
        self._badge_text = _DEFAULT_PRIMARY_TEXT
        self._badge_dirty = False
        self._target_hwnd: int | None = None
        self._target_dirty = False
        self._force_hide = False
        self._pending_flash: tuple[int, int, str] | None = None
        self._flash_visible = False
        self._pending_cursor: tuple[
            int, int, bool, str, int | None, tuple[int, int] | None
        ] | None = None
        self._cursor_visible = False
        self._cursor_pos: tuple[int, int] = (0, 0)
        self._cursor_pressed = False
        self._cursor_gliding = False
        self._cursor_backend = "none"
        self._native_animator = _NativeAnimatorClient()

    def _ensure_started(self) -> bool:
        if self._closed or os.name != "nt" or not _enabled_by_env():
            return False
        with self._lock:
            if self._thread is not None:
                return self._init_ok
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._ui_loop, name="gemini-overlay-ui", daemon=True
            )
            self._thread.start()
        self._ready.wait(timeout=2.5)
        return self._init_ok

    def begin_activity(self, label: str | None = None, *, target_hwnd: int | None = None) -> None:
        if not self._ensure_started():
            return
        with self._lock:
            self._active_count += 1
            self._want_visible = True
            self._force_hide = False
            self._hide_deadline = 0.0
            if label and label != self._badge_text:
                self._badge_text = label
                self._badge_dirty = True
            if target_hwnd != self._target_hwnd:
                self._target_hwnd = target_hwnd
                self._target_dirty = True
            tid = self._tid
        if tid:
            self._post(tid, _WM_APP_SHOW)

    def move_cursor(
        self,
        x: int,
        y: int,
        *,
        click: bool = False,
        kind: str = "move",
        hwnd: int | None = None,
        to_pos: tuple[int, int] | None = None,
    ) -> None:
        """Glide the virtual cursor to (x, y) with optional click press/ripple or drag."""
        if not self._ensure_started():
            return
        norm_hwnd = int(hwnd) if isinstance(hwnd, int) and not isinstance(hwnd, bool) and hwnd > 0 else None
        norm_to = (int(to_pos[0]), int(to_pos[1])) if to_pos is not None else None
        with self._lock:
            self._force_hide = False
            self._pending_cursor = (int(x), int(y), bool(click), str(kind), norm_hwnd, norm_to)
            tid = self._tid
        if tid:
            self._post(tid, _WM_APP_CURSOR)

    def flash_point(self, x: int, y: int, *, kind: str = "click") -> None:
        self.move_cursor(x, y, click=(kind != "move"), kind=kind)

    def clear_native_pointer_for_capture(self) -> None:
        """Instantly clear any lingering native DSH pointer before full-screen capture (keeps pill/glow)."""
        if self._native_animator.clear(instant=True):
            time.sleep(0.03)

    def end_activity(self) -> None:
        with self._lock:
            if self._active_count > 0:
                self._active_count -= 1
            if self._active_count == 0 and self._want_visible:
                self._hide_deadline = time.monotonic() + self._linger_s

    def hide_now(self) -> None:
        with self._lock:
            self._active_count = 0
            self._want_visible = False
            self._force_hide = True
            self._hide_deadline = 0.0
            self._target_hwnd = None
            self._target_dirty = False
            self._pending_flash = None
            self._pending_cursor = None
            tid = self._tid
        if tid:
            self._post(tid, _WM_APP_HIDE)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._active_count = 0
            self._want_visible = False
            self._force_hide = True
            self._hide_deadline = 0.0
            self._target_hwnd = None
            self._target_dirty = False
            self._pending_flash = None
            self._pending_cursor = None
            tid = self._tid
            t = self._thread
        if tid:
            self._post(tid, _WM_APP_CLOSE)
        if t and t.is_alive():
            t.join(timeout=1.5)
        self._native_animator.close()

    @staticmethod
    def _post(tid: int, msg: int) -> None:
        try:
            win_api._post_thread_msg(tid, msg, 0, 0)
        except Exception:
            pass

    def _ui_loop(self) -> None:
        try:
            # Always keep overlay UI thread Per-Monitor V2 DPI-aware so pill/cursor never
            # jump 1.25x-1.5x in size when invoked from a DPI-unaware caller.
            if _set_thread_dpi_ctx is not None:
                try:
                    _set_thread_dpi_ctx(ct.c_void_p(-4))
                except Exception:
                    pass
            hinst = _get_module_handle(None)

            @_WNDPROC
            def wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                return _def_wnd_proc(hwnd, msg, wparam, lparam)

            wc = _WNDCLASSEXW()
            wc.cbSize = ct.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = wndproc
            wc.hInstance = hinst
            wc.lpszClassName = OVERLAY_CLASS_NAME
            _reg_class_ex(ct.byref(wc))

            # 4 seamless edge-glow strips + 1 centered top pill + 1 click-point ripple + 1 virtual cursor
            # Note: On Win11, SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE) fails with ERROR_NOT_ENOUGH_MEMORY
            # if WS_EX_LAYERED is already set before the affinity call. Create without WS_EX_LAYERED, apply
            # WDA_EXCLUDEFROMCAPTURE first, then add WS_EX_LAYERED so UpdateLayeredWindow works AND screenshots
            # never capture the pill, edge glow, or fallback cursor.
            hwnds: list[int] = []
            base_ex_style = _OVERLAY_EX_STYLE & ~_WS_EX_LAYERED
            for _ in range(7):
                hwnd = _create_window_ex(
                    base_ex_style,
                    OVERLAY_CLASS_NAME,
                    "",
                    _WS_POPUP,
                    0, 0, 1, 1,
                    None, None, hinst, None,
                )
                if not hwnd:
                    continue
                try:
                    _set_display_affinity(hwnd, _WDA_EXCLUDEFROMCAPTURE)
                except Exception:
                    pass
                try:
                    _set_window_long_ptr(hwnd, _GWL_EXSTYLE, _OVERLAY_EX_STYLE)
                except Exception:
                    pass
                hwnds.append(int(hwnd))

            # Persistent GDI DIB cache per layered window: hwnd -> (mem_dc, hbmp, old_bmp, bits_ptr, w, h)
            dib_cache: dict[int, tuple[int, int, int, int, int, int]] = {}

            def _release_dib(hwnd: int) -> None:
                entry = dib_cache.pop(hwnd, None)
                if entry is None:
                    return
                mem_dc, hbmp, old_bmp, _bits_ptr, _w, _h = entry
                if mem_dc and old_bmp:
                    win_api._select_obj(mem_dc, old_bmp)
                if hbmp:
                    win_api._delete_obj(hbmp)
                if mem_dc:
                    win_api._delete_dc(mem_dc)

            def _release_all_dibs() -> None:
                for h_key in list(dib_cache.keys()):
                    _release_dib(h_key)

            def _present_layered(
                hwnd: int, x: int, y: int, w: int, h: int, bgra: bytes, alpha: int = 255
            ) -> None:
                screen_dc = _get_dc(None)
                if not screen_dc:
                    return
                try:
                    entry = dib_cache.get(hwnd)
                    if entry is None or entry[4] != w or entry[5] != h:
                        _release_dib(hwnd)
                        mem_dc = win_api._create_compat_dc(screen_dc)
                        if not mem_dc:
                            return
                        bmi = win_api.BITMAPINFO()
                        bmi.bmiHeader.biSize = ct.sizeof(win_api.BITMAPINFOHEADER)
                        bmi.bmiHeader.biWidth = w
                        bmi.bmiHeader.biHeight = -h  # top-down DIB
                        bmi.bmiHeader.biPlanes = 1
                        bmi.bmiHeader.biBitCount = 32
                        bmi.bmiHeader.biCompression = _BI_RGB
                        bits_ptr = ct.c_void_p()
                        hbmp = _create_dib_section(
                            screen_dc, ct.byref(bmi), _DIB_RGB_COLORS, ct.byref(bits_ptr), None, 0
                        )
                        if not hbmp or not bits_ptr.value:
                            if hbmp:
                                win_api._delete_obj(hbmp)
                            win_api._delete_dc(mem_dc)
                            return
                        old_bmp = win_api._select_obj(mem_dc, hbmp)
                        entry = (int(mem_dc), int(hbmp), int(old_bmp), int(bits_ptr.value), w, h)
                        dib_cache[hwnd] = entry

                    mem_dc, _hbmp, _old_bmp, bits_val, _w, _h = entry
                    ct.memmove(bits_val, bgra, len(bgra))
                    pt_dst = _POINT(x, y)
                    sz = _SIZE(w, h)
                    pt_src = _POINT(0, 0)
                    blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, _clamp8(alpha), _AC_SRC_ALPHA)
                    _update_layered_window(
                        hwnd,
                        screen_dc,
                        ct.byref(pt_dst),
                        ct.byref(sz),
                        mem_dc,
                        ct.byref(pt_src),
                        0,
                        ct.byref(blend),
                        _ULW_ALPHA,
                    )
                finally:
                    win_api._release_dc(None, screen_dc)

            def _set_layered_alpha(hwnd: int, alpha: int) -> None:
                """Fast zero-copy alpha-only update for breathing edge glow."""
                blend = _BLENDFUNCTION(_AC_SRC_OVER, 0, _clamp8(alpha), _AC_SRC_ALPHA)
                _update_layered_window(
                    hwnd, None, None, None, None, None, 0, ct.byref(blend), _ULW_ALPHA
                )

            def _move_layered(hwnd: int, x: int, y: int) -> None:
                """Fast zero-copy position-only update for smooth virtual cursor glide."""
                pt_dst = _POINT(x, y)
                _update_layered_window(
                    hwnd, None, ct.byref(pt_dst), None, None, None, 0, None, 0
                )

            cached_screen: tuple[int, int] = (0, 0)
            cached_scale: float = 1.0
            cached_edge_key: tuple[Any, ...] = ()
            cached_edges: list[tuple[int, int, int, int, bytes]] = []
            cached_pill_text: str = ""
            cached_pill: _PillAnimator | None = None
            cached_flash: _FlashAnimator | None = None
            cached_cursor: _CursorRenderer | None = None
            anim_idx = 0
            next_anim_at = 0.0
            flash_active = False
            flash_pos = (0, 0)
            flash_idx = 0
            next_flash_at = 0.0
            cursor_visible = False
            cursor_has_pos = False
            cursor_x = 0.0
            cursor_y = 0.0
            glide_active = False
            glide_start_x = 0.0
            glide_start_y = 0.0
            glide_end_x = 0.0
            glide_end_y = 0.0
            glide_start_at = 0.0
            glide_duration = _CURSOR_GLIDE_S
            glide_click_on_arrive = False
            next_cursor_at = 0.0
            cursor_pressed = False
            cursor_press_until = 0.0
            cursor_hide_at = 0.0
            cursor_rendered_pressed: bool | None = None
            native_cursor_active = False
            cursor_backend = "none"

            def _resolve_edge_spec(
                target_hwnd: int | None, sw: int, sh: int
            ) -> tuple[str, tuple[int, int, int, int]]:
                if target_hwnd:
                    try:
                        info = win_api.window_info(int(target_hwnd))
                    except Exception:
                        info = None
                    if info and not info["minimized"] and info["width"] >= 80 and info["height"] >= 80:
                        rx1, ry1, rx2, ry2 = info["rect"]
                        cx1 = max(0, min(sw, int(rx1)))
                        cy1 = max(0, min(sh, int(ry1)))
                        cx2 = max(0, min(sw, int(rx2)))
                        cy2 = max(0, min(sh, int(ry2)))
                        if (cx2 - cx1) >= 80 and (cy2 - cy1) >= 80:
                            return "window", (cx1, cy1, cx2, cy2)
                return "screen", (0, 0, sw, sh)

            def _ensure_assets(text: str, target_hwnd: int | None = None) -> tuple[int, int]:
                nonlocal cached_screen, cached_scale, cached_edge_key, cached_edges
                nonlocal cached_pill_text, cached_pill, cached_flash, cached_cursor
                nonlocal anim_idx, cursor_rendered_pressed
                sw = max(320, int(win_api._get_sys_metrics(0)))
                sh = max(240, int(win_api._get_sys_metrics(1)))
                scale = _ui_scale(sh)
                screen_changed = (sw, sh) != cached_screen
                if screen_changed:
                    cached_screen = (sw, sh)
                    cached_scale = scale
                    cached_flash = None
                    cached_cursor = None
                    cursor_rendered_pressed = None

                mode, rect = _resolve_edge_spec(target_hwnd, sw, sh)
                edge_key = (mode, rect, sw, sh)
                if edge_key != cached_edge_key or not cached_edges:
                    if mode == "window":
                        x1, y1, x2, y2 = rect
                        win_depth = max(6, min(10, int(round(8 * scale))))
                        cached_edges = _build_edge_buffers(
                            x2 - x1,
                            y2 - y1,
                            self._accent_rgb,
                            depth=win_depth,
                            origin=(x1, y1),
                            min_depth=6,
                        )
                    else:
                        cached_edges = _build_edge_buffers(sw, sh, self._accent_rgb)
                    cached_edge_key = edge_key

                if screen_changed or text != cached_pill_text or cached_pill is None:
                    cached_pill = _PillAnimator(
                        text, _DEFAULT_CANCEL_TEXT, self._accent_rgb, scale=scale
                    )
                    cached_pill_text = text
                    anim_idx = 0
                if cached_flash is None:
                    cached_flash = _FlashAnimator(self._accent_rgb, scale=scale)
                if cached_cursor is None:
                    cached_cursor = _CursorRenderer(self._accent_rgb, scale=scale)
                    cached_cursor.get_frame(False)
                    cached_cursor.get_frame(True)
                return sw, sh

            def _render_edges() -> None:
                for hwnd, (x, y, w, h, bgra) in zip(hwnds[:4], cached_edges):
                    _present_layered(hwnd, x, y, w, h, bgra, alpha=255)
                    _set_window_pos(
                        hwnd, _HWND_TOPMOST, x, y, w, h, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
                    )
                    _show_window(hwnd, _SW_SHOWNOACTIVATE)

            def _render_pill(sw: int, show: bool = False) -> None:
                if cached_pill is None or len(hwnds) < 5:
                    return
                pw, ph = cached_pill.win_w, cached_pill.win_h
                px = (sw - pw) // 2
                top_margin = int(round(_BASE_PILL_TOP_MARGIN * cached_scale))
                shadow_pad = int(round(_BASE_PILL_SHADOW_PAD * cached_scale))
                py = max(0, top_margin - shadow_pad)
                _present_layered(hwnds[4], px, py, pw, ph, cached_pill.get_frame(anim_idx))
                if show:
                    _set_window_pos(
                        hwnds[4],
                        _HWND_TOPMOST,
                        px,
                        py,
                        pw,
                        ph,
                        _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
                    )
                    _show_window(hwnds[4], _SW_SHOWNOACTIVATE)

            def _render_flash(fx: int, fy: int, idx: int, show: bool = False) -> None:
                if cached_flash is None or len(hwnds) < 6:
                    return
                sz = cached_flash.size
                px = fx - sz // 2
                py = fy - sz // 2
                _present_layered(hwnds[5], px, py, sz, sz, cached_flash.get_frame(idx), alpha=255)
                if show:
                    _set_window_pos(
                        hwnds[5], _HWND_TOPMOST, px, py, sz, sz, _SWP_NOACTIVATE | _SWP_SHOWWINDOW
                    )
                    _show_window(hwnds[5], _SW_SHOWNOACTIVATE)

            def _hide_flash() -> None:
                nonlocal flash_active
                if len(hwnds) >= 6:
                    _show_window(hwnds[5], _SW_HIDE)
                flash_active = False
                with self._lock:
                    self._flash_visible = False

            def _trigger_flash(fx: int, fy: int, now: float) -> None:
                nonlocal flash_active, flash_pos, flash_idx, next_flash_at
                flash_pos = (fx, fy)
                flash_idx = 0
                flash_active = True
                _render_flash(fx, fy, 0, show=True)
                next_flash_at = now + _FLASH_INTERVAL_S
                with self._lock:
                    self._flash_visible = True

            def _render_cursor(
                cx: float,
                cy: float,
                pressed: bool,
                *,
                show: bool = False,
                force_bitmap: bool = False,
            ) -> None:
                nonlocal cursor_rendered_pressed
                if cached_cursor is None or len(hwnds) < 7:
                    return
                sz = cached_cursor.size
                px = int(round(cx)) - cached_cursor.hot_x
                py = int(round(cy)) - cached_cursor.hot_y
                if show or force_bitmap or cursor_rendered_pressed != pressed:
                    _present_layered(
                        hwnds[6], px, py, sz, sz, cached_cursor.get_frame(pressed), alpha=255
                    )
                    cursor_rendered_pressed = pressed
                    if show:
                        _set_window_pos(
                            hwnds[6],
                            _HWND_TOPMOST,
                            px,
                            py,
                            sz,
                            sz,
                            _SWP_NOACTIVATE | _SWP_SHOWWINDOW,
                        )
                        _show_window(hwnds[6], _SW_SHOWNOACTIVATE)
                else:
                    _move_layered(hwnds[6], px, py)

            def _sync_cursor_snapshot() -> None:
                with self._lock:
                    self._cursor_visible = cursor_visible
                    self._cursor_pos = (int(round(cursor_x)), int(round(cursor_y)))
                    self._cursor_pressed = cursor_pressed
                    self._cursor_gliding = glide_active
                    self._cursor_backend = cursor_backend

            def _hide_cursor(*, clear_pos: bool = False, instant: bool = False) -> None:
                nonlocal cursor_visible, cursor_has_pos, glide_active
                nonlocal cursor_pressed, cursor_press_until, cursor_hide_at, cursor_rendered_pressed
                nonlocal native_cursor_active
                if native_cursor_active:
                    self._native_animator.clear(instant=instant)
                    native_cursor_active = False
                if len(hwnds) >= 7:
                    _show_window(hwnds[6], _SW_HIDE)
                cursor_visible = False
                if clear_pos:
                    cursor_has_pos = False
                glide_active = False
                cursor_pressed = False
                cursor_press_until = 0.0
                cursor_hide_at = 0.0
                cursor_rendered_pressed = None
                _sync_cursor_snapshot()

            def _breathe_edges() -> None:
                phase = (anim_idx % _ANIM_FRAMES) / _ANIM_FRAMES
                alpha = int(round(178 + 77 * (0.5 * (1.0 + math.cos(phase * 2.0 * math.pi)))))
                for hwnd in hwnds[:4]:
                    _set_layered_alpha(hwnd, alpha)

            def _layout_and_show(text: str, target_hwnd: int | None) -> None:
                nonlocal anim_idx, next_anim_at
                sw, _ = _ensure_assets(text, target_hwnd)
                _render_edges()
                anim_idx = 0
                _render_pill(sw, show=True)
                next_anim_at = time.monotonic() + _ANIM_INTERVAL_S
                with self._lock:
                    self._visible = True

            def _hide_all(*, instant: bool = False) -> None:
                nonlocal flash_active, cursor_visible, cursor_has_pos, glide_active
                nonlocal cursor_pressed, cursor_press_until, cursor_hide_at, cursor_rendered_pressed
                nonlocal native_cursor_active
                self._native_animator.clear(instant=instant)
                native_cursor_active = False
                for hwnd in hwnds:
                    _show_window(hwnd, _SW_HIDE)
                flash_active = False
                cursor_visible = False
                cursor_has_pos = False
                glide_active = False
                cursor_pressed = False
                cursor_press_until = 0.0
                cursor_hide_at = 0.0
                cursor_rendered_pressed = None
                with self._lock:
                    self._visible = False
                    self._flash_visible = False
                    self._cursor_visible = False
                    self._cursor_pressed = False
                    self._cursor_gliding = False

            def _sync_state() -> None:
                nonlocal anim_idx, next_anim_at, flash_active, flash_pos, flash_idx, next_flash_at
                nonlocal cursor_visible, cursor_has_pos, cursor_x, cursor_y
                nonlocal glide_active, glide_start_x, glide_start_y, glide_end_x, glide_end_y
                nonlocal glide_start_at, glide_duration, glide_click_on_arrive, next_cursor_at
                nonlocal cursor_pressed, cursor_press_until, cursor_hide_at, cursor_rendered_pressed
                nonlocal native_cursor_active, cursor_backend
                now = time.monotonic()
                with self._lock:
                    if self._want_visible and self._active_count == 0:
                        if self._hide_deadline <= 0.0:
                            # Defensive fallback: never leave idle overlay without a hide deadline.
                            self._hide_deadline = now + self._linger_s
                        elif now >= self._hide_deadline:
                            self._want_visible = False
                            self._hide_deadline = 0.0
                    want = self._want_visible
                    is_vis = self._visible
                    force_hide = self._force_hide
                    self._force_hide = False
                    dirty = self._badge_dirty
                    self._badge_dirty = False
                    target_dirty = self._target_dirty
                    self._target_dirty = False
                    target_hwnd = self._target_hwnd
                    text = self._badge_text
                    pending_flash = self._pending_flash
                    self._pending_flash = None
                    pending_cursor = self._pending_cursor
                    self._pending_cursor = None

                if force_hide:
                    _hide_all(instant=True)
                    return

                if want:
                    if not is_vis:
                        _layout_and_show(text, target_hwnd)
                    elif dirty or target_dirty:
                        sw, _ = _ensure_assets(text, target_hwnd)
                        if target_dirty:
                            _render_edges()
                        if dirty:
                            _render_pill(sw, show=True)
                        next_anim_at = now + _ANIM_INTERVAL_S
                    elif now >= next_anim_at and cached_pill is not None:
                        anim_idx = (anim_idx + 1) % cached_pill.frame_count
                        _render_pill(cached_screen[0], show=False)
                        _breathe_edges()
                        next_anim_at = now + _ANIM_INTERVAL_S
                elif is_vis:
                    _hide_all(instant=False)

                if pending_cursor is not None:
                    tx, ty, want_click, _kind, explicit_hwnd, to_pos = pending_cursor
                    used_native = False
                    if self._native_animator.available:
                        preferred_hwnd = explicit_hwnd if explicit_hwnd is not None else target_hwnd
                        resolved = _resolve_native_cursor_target(tx, ty, preferred_hwnd)
                        if resolved is not None:
                            nat_hwnd, (nat_l, nat_t, _nat_r, _nat_b) = resolved
                            if to_pos is not None:
                                gesture: dict[str, Any] = {
                                    "kind": "drag",
                                    "toX": float(to_pos[0] - nat_l),
                                    "toY": float(to_pos[1] - nat_t),
                                    "durationMs": 250,
                                }
                                end_x, end_y = float(to_pos[0]), float(to_pos[1])
                            elif want_click:
                                gesture = {"kind": "click", "count": 1, "holdMs": 0}
                                end_x, end_y = float(tx), float(ty)
                            else:
                                gesture = {"kind": "move"}
                                end_x, end_y = float(tx), float(ty)
                            if self._native_animator.point(
                                nat_hwnd,
                                float(tx - nat_l),
                                float(ty - nat_t),
                                gesture=gesture,
                            ):
                                if len(hwnds) >= 7:
                                    _show_window(hwnds[6], _SW_HIDE)
                                if flash_active:
                                    _hide_flash()
                                native_cursor_active = True
                                cursor_backend = "native"
                                cursor_x, cursor_y = end_x, end_y
                                cursor_has_pos = True
                                cursor_visible = True
                                glide_active = False
                                cursor_pressed = False
                                cursor_press_until = 0.0
                                cursor_rendered_pressed = None
                                cursor_hide_at = now + self._linger_s
                                _sync_cursor_snapshot()
                                used_native = True

                    if not used_native:
                        if native_cursor_active:
                            self._native_animator.clear(instant=True)
                            native_cursor_active = False
                        cursor_backend = "pil"
                        if cached_cursor is None or cached_flash is None:
                            _ensure_assets(text, target_hwnd)
                        sw, sh = cached_screen
                        if to_pos is not None:
                            sx, sy = float(tx), float(ty)
                            tx, ty = to_pos[0], to_pos[1]
                            want_click = False
                        elif cursor_visible or cursor_has_pos:
                            sx, sy = cursor_x, cursor_y
                        else:
                            pt = _POINT()
                            if _get_cursor_pos(ct.byref(pt)):
                                sx = float(max(0, min(sw - 1, int(pt.x))))
                                sy = float(max(0, min(sh - 1, int(pt.y))))
                            else:
                                off = 36.0 * cached_scale
                                sx = float(max(0, min(sw - 1, int(round(tx + off)))))
                                sy = float(max(0, min(sh - 1, int(round(ty + off)))))
                        cursor_has_pos = True
                        dist = math.hypot(tx - sx, ty - sy)
                        if dist <= 2.0:
                            cursor_x, cursor_y = float(tx), float(ty)
                            glide_active = False
                            if want_click:
                                cursor_pressed = True
                                cursor_press_until = now + _CURSOR_PRESS_S
                                _trigger_flash(tx, ty, now)
                            else:
                                cursor_pressed = False
                                cursor_press_until = 0.0
                            _render_cursor(
                                cursor_x,
                                cursor_y,
                                cursor_pressed,
                                show=True,
                                force_bitmap=True,
                            )
                            cursor_visible = True
                            cursor_hide_at = (
                                (cursor_press_until if cursor_pressed else now) + self._linger_s
                            )
                        else:
                            glide_start_x, glide_start_y = sx, sy
                            glide_end_x, glide_end_y = float(tx), float(ty)
                            glide_start_at = now
                            glide_duration = _CURSOR_GLIDE_S
                            glide_click_on_arrive = want_click
                            glide_active = True
                            cursor_pressed = False
                            cursor_press_until = 0.0
                            cursor_x, cursor_y = sx, sy
                            _render_cursor(cursor_x, cursor_y, False, show=not cursor_visible)
                            cursor_visible = True
                            next_cursor_at = now + _CURSOR_INTERVAL_S
                            cursor_hide_at = (
                                now
                                + glide_duration
                                + (_CURSOR_PRESS_S if want_click else 0.0)
                                + self._linger_s
                            )
                        _sync_cursor_snapshot()
                elif glide_active and now >= next_cursor_at:
                    elapsed = now - glide_start_at
                    t = min(1.0, max(0.0, elapsed / max(0.001, glide_duration)))
                    ease = 1.0 - (1.0 - t) ** 3
                    cursor_x = glide_start_x + (glide_end_x - glide_start_x) * ease
                    cursor_y = glide_start_y + (glide_end_y - glide_start_y) * ease
                    if t >= 1.0:
                        cursor_x, cursor_y = glide_end_x, glide_end_y
                        glide_active = False
                        if glide_click_on_arrive:
                            cursor_pressed = True
                            cursor_press_until = now + _CURSOR_PRESS_S
                            _trigger_flash(int(round(cursor_x)), int(round(cursor_y)), now)
                            _render_cursor(
                                cursor_x, cursor_y, True, show=True, force_bitmap=True
                            )
                            cursor_hide_at = cursor_press_until + self._linger_s
                        else:
                            _render_cursor(cursor_x, cursor_y, False, show=False)
                            cursor_hide_at = now + self._linger_s
                    else:
                        _render_cursor(cursor_x, cursor_y, False, show=False)
                        next_cursor_at = now + _CURSOR_INTERVAL_S
                    _sync_cursor_snapshot()

                if cursor_pressed and now >= cursor_press_until:
                    cursor_pressed = False
                    cursor_press_until = 0.0
                    if cursor_visible:
                        _render_cursor(
                            cursor_x, cursor_y, False, show=False, force_bitmap=True
                        )
                    _sync_cursor_snapshot()

                if pending_flash is not None:
                    if cached_flash is None:
                        _ensure_assets(text, target_hwnd)
                    _trigger_flash(pending_flash[0], pending_flash[1], now)
                elif flash_active and now >= next_flash_at:
                    flash_idx += 1
                    if cached_flash is None or flash_idx >= cached_flash.frame_count:
                        _hide_flash()
                    else:
                        _render_flash(flash_pos[0], flash_pos[1], flash_idx, show=False)
                        next_flash_at = now + _FLASH_INTERVAL_S

                if (
                    cursor_visible
                    and not want
                    and not glide_active
                    and not cursor_pressed
                    and cursor_hide_at > 0.0
                    and now >= cursor_hide_at
                ):
                    _hide_cursor(clear_pos=True)

            # Pre-warm default assets on UI thread so first show is instant
            _ensure_assets(self._badge_text)
            if self._native_animator.available:
                self._native_animator.start()

            # Force message queue creation before publishing tid
            msg = wt.MSG()
            win_api._peek_msg(ct.byref(msg), None, 0, 0, 0)
            self._tid = int(win_api._get_curr_tid())
            self._init_ok = len(hwnds) == 7
            self._ready.set()

            try:
                should_exit = False
                while not should_exit:
                    while win_api._peek_msg(ct.byref(msg), None, 0, 0, 1):
                        if msg.message in (_WM_QUIT, _WM_APP_CLOSE):
                            should_exit = True
                            break
                        if msg.message in (
                            _WM_APP_SHOW,
                            _WM_APP_HIDE,
                            _WM_APP_FLASH,
                            _WM_APP_CURSOR,
                        ):
                            continue
                        _translate_msg(ct.byref(msg))
                        _dispatch_msg(ct.byref(msg))
                    if should_exit:
                        break

                    _sync_state()

                    with self._lock:
                        want = self._want_visible
                        is_vis = self._visible
                        force_hide = self._force_hide
                        deadline = self._hide_deadline
                        dirty = self._badge_dirty or self._target_dirty
                        has_pending_flash = self._pending_flash is not None
                        has_pending_cursor = self._pending_cursor is not None

                    if (
                        force_hide
                        or dirty
                        or has_pending_flash
                        or has_pending_cursor
                        or (want and not is_vis)
                        or (not want and is_vis)
                    ):
                        continue

                    if (
                        not want
                        and not is_vis
                        and deadline <= 0.0
                        and not flash_active
                        and not cursor_visible
                    ):
                        # Hidden idle state: block with 0 wakeups/sec until next message.
                        _wait_message()
                        continue

                    now = time.monotonic()
                    wake_at = now + 0.5
                    if want and cached_pill is not None:
                        wake_at = min(wake_at, next_anim_at)
                    if flash_active:
                        wake_at = min(wake_at, next_flash_at)
                    if glide_active:
                        wake_at = min(wake_at, next_cursor_at)
                    if cursor_pressed and cursor_press_until > 0.0:
                        wake_at = min(wake_at, cursor_press_until)
                    if (
                        cursor_visible
                        and not want
                        and not glide_active
                        and not cursor_pressed
                        and cursor_hide_at > 0.0
                    ):
                        wake_at = min(wake_at, cursor_hide_at)
                    if deadline > 0.0:
                        wake_at = min(wake_at, deadline)
                    wait_s = wake_at - now
                    if wait_s > 0.0:
                        wait_ms = max(1, min(1000, int(math.ceil(wait_s * 1000.0))))
                        _msg_wait(0, None, False, wait_ms, _QS_ALLINPUT)
            finally:
                self._native_animator.close()
                _release_all_dibs()
                for hwnd in hwnds:
                    _destroy_window(hwnd)
        except Exception:
            self._init_ok = False
            self._ready.set()

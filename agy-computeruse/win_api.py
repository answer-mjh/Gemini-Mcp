"""Lightweight Win32 primitives: DPI, windows, capture, input, clipboard, hotkey stop."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes as ct
from ctypes import wintypes as wt
from io import BytesIO
import os
import subprocess
import threading
import time
from typing import Any

user32 = ct.WinDLL("user32", use_last_error=True)
gdi32 = ct.WinDLL("gdi32", use_last_error=True)
kernel32 = ct.WinDLL("kernel32", use_last_error=True)
try:
    dwmapi: Any = ct.WinDLL("dwmapi", use_last_error=True)
except Exception:
    dwmapi = None


def _fn(dll: Any, name: str, restype: Any, *argtypes: Any) -> Any:
    fn = getattr(dll, name)
    fn.restype = restype
    fn.argtypes = list(argtypes)
    return fn


_dwm_get_attr = (
    _fn(dwmapi, "DwmGetWindowAttribute", ct.c_long, wt.HWND, wt.DWORD, ct.c_void_p, wt.DWORD)
    if dwmapi is not None
    else None
)


# --- Win32 bindings ---
_ENUM_CB = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
_enum_windows = _fn(user32, "EnumWindows", wt.BOOL, _ENUM_CB, wt.LPARAM)
_is_window = _fn(user32, "IsWindow", wt.BOOL, wt.HWND)
_is_visible = _fn(user32, "IsWindowVisible", wt.BOOL, wt.HWND)
_is_iconic = _fn(user32, "IsIconic", wt.BOOL, wt.HWND)
_is_zoomed = _fn(user32, "IsZoomed", wt.BOOL, wt.HWND)
_get_fg = _fn(user32, "GetForegroundWindow", wt.HWND)
_set_fg = _fn(user32, "SetForegroundWindow", wt.BOOL, wt.HWND)
_show_win = _fn(user32, "ShowWindowAsync", wt.BOOL, wt.HWND, ct.c_int)
_post_msg = _fn(user32, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_get_text_len = _fn(user32, "GetWindowTextLengthW", ct.c_int, wt.HWND)
_get_text = _fn(user32, "GetWindowTextW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)
_get_class = _fn(user32, "GetClassNameW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int)
_get_rect = _fn(user32, "GetWindowRect", wt.BOOL, wt.HWND, ct.POINTER(wt.RECT))
_get_client_rect = _fn(user32, "GetClientRect", wt.BOOL, wt.HWND, ct.POINTER(wt.RECT))
_screen_to_client = _fn(user32, "ScreenToClient", wt.BOOL, wt.HWND, ct.POINTER(wt.POINT))
_window_from_point = _fn(user32, "WindowFromPoint", wt.HWND, wt.POINT)
_child_win_from_pt_ex = _fn(user32, "ChildWindowFromPointEx", wt.HWND, wt.HWND, wt.POINT, wt.UINT)
_get_class_long = _fn(
    user32,
    "GetClassLongPtrW" if ct.sizeof(ct.c_void_p) == 8 else "GetClassLongW",
    ct.c_size_t,
    wt.HWND,
    ct.c_int,
)
_get_tid_pid = _fn(user32, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ct.POINTER(wt.DWORD))
_get_sys_metrics = _fn(user32, "GetSystemMetrics", ct.c_int, ct.c_int)
_get_window_dc = _fn(user32, "GetWindowDC", wt.HDC, wt.HWND)
_release_dc = _fn(user32, "ReleaseDC", ct.c_int, wt.HWND, wt.HDC)
_print_window = _fn(user32, "PrintWindow", wt.BOOL, wt.HWND, wt.HDC, wt.UINT)
_set_cursor_pos = _fn(user32, "SetPhysicalCursorPos", wt.BOOL, ct.c_int, ct.c_int)
_get_phys_cursor_pos = _fn(user32, "GetPhysicalCursorPos", wt.BOOL, ct.POINTER(wt.POINT))
_get_cursor_pos = _fn(user32, "GetCursorPos", wt.BOOL, ct.POINTER(wt.POINT))
_get_async_key = _fn(user32, "GetAsyncKeyState", wt.SHORT, ct.c_int)
_open_clip = _fn(user32, "OpenClipboard", wt.BOOL, wt.HWND)
_close_clip = _fn(user32, "CloseClipboard", wt.BOOL)
_empty_clip = _fn(user32, "EmptyClipboard", wt.BOOL)
_clip_avail = _fn(user32, "IsClipboardFormatAvailable", wt.BOOL, wt.UINT)
_get_clip = _fn(user32, "GetClipboardData", wt.HANDLE, wt.UINT)
_set_clip = _fn(user32, "SetClipboardData", wt.HANDLE, wt.UINT, wt.HANDLE)
_reg_hotkey = _fn(user32, "RegisterHotKey", wt.BOOL, wt.HWND, ct.c_int, wt.UINT, wt.UINT)
_unreg_hotkey = _fn(user32, "UnregisterHotKey", wt.BOOL, wt.HWND, ct.c_int)
_peek_msg = _fn(user32, "PeekMessageW", wt.BOOL, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
_get_msg = _fn(user32, "GetMessageW", ct.c_int, ct.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_translate_msg = _fn(user32, "TranslateMessage", wt.BOOL, ct.POINTER(wt.MSG))
_dispatch_msg = _fn(user32, "DispatchMessageW", ct.c_ssize_t, ct.POINTER(wt.MSG))
_post_thread_msg = _fn(user32, "PostThreadMessageW", wt.BOOL, wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)

_LRESULT = ct.c_ssize_t
_HOOKPROC = ct.WINFUNCTYPE(_LRESULT, ct.c_int, wt.WPARAM, wt.LPARAM)
_set_windows_hook = _fn(user32, "SetWindowsHookExW", wt.HANDLE, ct.c_int, _HOOKPROC, wt.HINSTANCE, wt.DWORD)
_unhook_windows_hook = _fn(user32, "UnhookWindowsHookEx", wt.BOOL, wt.HANDLE)
_call_next_hook = _fn(user32, "CallNextHookEx", _LRESULT, wt.HANDLE, ct.c_int, wt.WPARAM, wt.LPARAM)

_create_compat_dc = _fn(gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
_create_compat_bmp = _fn(gdi32, "CreateCompatibleBitmap", wt.HBITMAP, wt.HDC, ct.c_int, ct.c_int)
_select_obj = _fn(gdi32, "SelectObject", wt.HGDIOBJ, wt.HDC, wt.HGDIOBJ)
_delete_obj = _fn(gdi32, "DeleteObject", wt.BOOL, wt.HGDIOBJ)
_delete_dc = _fn(gdi32, "DeleteDC", wt.BOOL, wt.HDC)
_get_di_bits = _fn(gdi32, "GetDIBits", ct.c_int, wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ct.c_void_p, ct.c_void_p, wt.UINT)

_open_proc = _fn(kernel32, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_close_handle = _fn(kernel32, "CloseHandle", wt.BOOL, wt.HANDLE)
_query_proc_name = _fn(kernel32, "QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD))
_global_alloc = _fn(kernel32, "GlobalAlloc", wt.HANDLE, wt.UINT, ct.c_size_t)
_global_size = _fn(kernel32, "GlobalSize", ct.c_size_t, wt.HANDLE)
_global_lock = _fn(kernel32, "GlobalLock", ct.c_void_p, wt.HANDLE)
_global_unlock = _fn(kernel32, "GlobalUnlock", wt.BOOL, wt.HANDLE)
_global_free = _fn(kernel32, "GlobalFree", wt.HANDLE, wt.HANDLE)
_get_curr_tid = _fn(kernel32, "GetCurrentThreadId", wt.DWORD)


class BITMAPINFOHEADER(ct.Structure):
    _fields_ = [
        ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ct.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class MouseInput(ct.Structure):
    _fields_ = [
        ("dx", wt.LONG), ("dy", wt.LONG), ("data", wt.DWORD),
        ("flags", wt.DWORD), ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


class KeyInput(ct.Structure):
    _fields_ = [
        ("key", wt.WORD), ("scan", wt.WORD), ("flags", wt.DWORD),
        ("time", wt.DWORD), ("extra", ct.c_size_t),
    ]


class InputUnion(ct.Union):
    _fields_ = [("mouse", MouseInput), ("key", KeyInput)]


class Input(ct.Structure):
    _fields_ = [("type", wt.DWORD), ("data", InputUnion)]


class LASTINPUTINFO(ct.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


class _KBDLLHOOKSTRUCT(ct.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ct.c_size_t),
    ]


_WH_KEYBOARD_LL = 13
_WM_KEYDOWN = 0x0100
_WM_SYSKEYDOWN = 0x0104
_WM_APP_STOP = 0x8010
_VK_ESCAPE = 0x1B
_SYNTHETIC_EXTRA_INFO = 0x41475943  # "AGYC" tag so synthetic press_keys("esc") won't self-trip StopGuard


_send_input = _fn(user32, "SendInput", wt.UINT, wt.UINT, ct.POINTER(Input), ct.c_int)
_get_last_input_info = _fn(user32, "GetLastInputInfo", wt.BOOL, ct.POINTER(LASTINPUTINFO))
_get_tick_count = _fn(kernel32, "GetTickCount", wt.DWORD)


def enable_dpi_awareness() -> None:
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext(ct.c_void_p(-4))
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


# --- Global Esc Emergency Stop ---
class StopGuard:
    """Tracks emergency stop state and listens for global Esc across concurrent processes.

    Uses WH_KEYBOARD_LL so multiple processes (e.g. remote_https.py + local stdio server.py)
    all receive Esc simultaneously without RegisterHotKey contention or swallowing Esc from
    normal apps. Falls back to RegisterHotKey if WH_KEYBOARD_LL is unavailable.
    """

    def __init__(self) -> None:
        self._stopped = threading.Event()
        self._shutdown = threading.Event()
        self._thread: threading.Thread | None = None
        self._tid: int | None = None
        self.hotkey_registered = False
        self._mode = "none"
        self._hook_proc_ref: Any = None
        self._on_stop: Any = None

    def set_on_stop(self, callback: Any) -> None:
        self._on_stop = callback

    def _fire_on_stop(self) -> None:
        cb = self._on_stop
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return self.hotkey_registered
        self._shutdown.clear()
        ready = threading.Event()

        def loop() -> None:
            self._tid = int(_get_curr_tid())
            msg = wt.MSG()
            # Ensure thread message queue exists before ready.set() so WM_QUIT from close() is never lost.
            _peek_msg(ct.byref(msg), None, 0, 0, 0)

            hook_handle = 0

            @_HOOKPROC
            def hook_proc(n_code: int, wparam: int, lparam: int) -> int:
                if n_code >= 0 and wparam in (_WM_KEYDOWN, _WM_SYSKEYDOWN) and lparam:
                    kb = ct.cast(lparam, ct.POINTER(_KBDLLHOOKSTRUCT)).contents
                    if kb.vkCode == _VK_ESCAPE and int(kb.dwExtraInfo) != _SYNTHETIC_EXTRA_INFO:
                        was_stopped = self._stopped.is_set()
                        self._stopped.set()
                        if not was_stopped and self._tid:
                            _post_thread_msg(self._tid, _WM_APP_STOP, 0, 0)
                return int(_call_next_hook(hook_handle, n_code, wparam, lparam))

            self._hook_proc_ref = hook_proc
            hook = _set_windows_hook(_WH_KEYBOARD_LL, hook_proc, None, 0)
            if hook:
                hook_handle = int(hook)
                self._mode = "ll_hook"
                self.hotkey_registered = True
            else:
                # Fallback: MOD_NOREPEAT = 0x4000, VK_ESCAPE = 0x1B
                self.hotkey_registered = bool(_reg_hotkey(None, 1, 0x4000, _VK_ESCAPE))
                self._mode = "hotkey" if self.hotkey_registered else "none"
            ready.set()
            try:
                while not self._shutdown.is_set():
                    ret = _get_msg(ct.byref(msg), None, 0, 0)
                    if ret <= 0:  # 0 = WM_QUIT, -1 = error
                        break
                    if msg.message == _WM_APP_STOP:
                        self._fire_on_stop()
                    elif msg.message == 0x0312 and msg.wParam == 1:  # WM_HOTKEY fallback
                        self._stopped.set()
                        self._fire_on_stop()
                    else:
                        _translate_msg(ct.byref(msg))
                        _dispatch_msg(ct.byref(msg))
            finally:
                if hook_handle:
                    _unhook_windows_hook(hook_handle)
                elif self._mode == "hotkey":
                    _unreg_hotkey(None, 1)
                self._hook_proc_ref = None

        self._thread = threading.Thread(target=loop, name="esc-stop-guard", daemon=True)
        self._thread.start()
        ready.wait(timeout=1.5)
        return self.hotkey_registered

    def close(self) -> None:
        self._shutdown.set()
        if self._tid:
            _post_thread_msg(self._tid, 0x0012, 0, 0)  # WM_QUIT
        if self._thread:
            self._thread.join(timeout=1.0)

    def stop(self) -> None:
        self._stopped.set()
        self._fire_on_stop()

    def resume(self) -> None:
        self._stopped.clear()

    @property
    def is_stopped(self) -> bool:
        return self._stopped.is_set()

    def check(self) -> None:
        if self._stopped.is_set():
            raise RuntimeError("Emergency stop is active (Esc pressed). Call resume_control to continue.")


# --- Window enumeration & state ---
_PID_CACHE_TTL_S = 30.0
_MAX_PID_CACHE = 256
_pid_cache_lock = threading.Lock()
_pid_name_cache: dict[int, tuple[float, str]] = {}


def _process_name(pid: int) -> str:
    if pid <= 0:
        return ""
    now = time.monotonic()
    with _pid_cache_lock:
        cached = _pid_name_cache.get(pid)
        if cached is not None and (now - cached[0]) < _PID_CACHE_TTL_S:
            return cached[1]
    handle = _open_proc(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buf = ct.create_unicode_buffer(512)
        size = wt.DWORD(len(buf))
        name = os.path.basename(buf.value) if _query_proc_name(handle, 0, buf, ct.byref(size)) else ""
    finally:
        _close_handle(handle)
    if name:
        with _pid_cache_lock:
            _pid_name_cache.pop(pid, None)
            _pid_name_cache[pid] = (now, name)
            while len(_pid_name_cache) > _MAX_PID_CACHE:
                _pid_name_cache.pop(next(iter(_pid_name_cache)), None)
    return name


def foreground_hwnd() -> int:
    return int(_get_fg() or 0)


def window_info(hwnd: int) -> dict[str, Any] | None:
    if not hwnd or not _is_window(hwnd):
        return None
    length = _get_text_len(hwnd)
    title_buf = ct.create_unicode_buffer(length + 1)
    if length > 0:
        _get_text(hwnd, title_buf, length + 1)
    cls_buf = ct.create_unicode_buffer(128)
    _get_class(hwnd, cls_buf, 128)
    rect = wt.RECT()
    _get_rect(hwnd, ct.byref(rect))
    pid = wt.DWORD()
    _get_tid_pid(hwnd, ct.byref(pid))
    return {
        "hwnd": int(hwnd),
        "title": title_buf.value,
        "class_name": cls_buf.value,
        "pid": int(pid.value),
        "process": _process_name(int(pid.value)),
        "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
        "width": max(0, int(rect.right - rect.left)),
        "height": max(0, int(rect.bottom - rect.top)),
        "minimized": bool(_is_iconic(hwnd)),
        "maximized": bool(_is_zoomed(hwnd)),
        "foreground": foreground_hwnd() == int(hwnd),
    }


_DWMWA_CLOAKED = 14
_EXCLUDED_WINDOW_CLASSES = frozenset({"geminicomputeruseoverlay", "windows.ui.core.corewindow"})


def _is_excluded_window_class(cls_name: str) -> bool:
    return cls_name.casefold() in _EXCLUDED_WINDOW_CLASSES


def _is_window_cloaked(hwnd: int) -> bool:
    if _dwm_get_attr is None:
        return False
    cloaked = wt.DWORD(0)
    try:
        hr = _dwm_get_attr(hwnd, _DWMWA_CLOAKED, ct.byref(cloaked), ct.sizeof(cloaked))
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def list_windows(include_untitled: bool = False) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    fg = foreground_hwnd()
    pid_cache: dict[int, str] = {}
    cls_buf = ct.create_unicode_buffer(128)
    rect = wt.RECT()
    pid = wt.DWORD()

    @_ENUM_CB
    def callback(hwnd: int, _lparam: int) -> bool:
        if not _is_visible(hwnd):
            return True
        length = _get_text_len(hwnd)
        if not include_untitled and length <= 0:
            return True
        _get_class(hwnd, cls_buf, 128)
        cls_name = cls_buf.value
        if _is_excluded_window_class(cls_name) or _is_window_cloaked(hwnd):
            return True
        if length > 0:
            title_buf = ct.create_unicode_buffer(length + 1)
            _get_text(hwnd, title_buf, length + 1)
            title = title_buf.value
        else:
            title = ""
        if not include_untitled and not title.strip():
            return True
        _get_rect(hwnd, ct.byref(rect))
        width = max(0, int(rect.right - rect.left))
        height = max(0, int(rect.bottom - rect.top))
        minimized = bool(_is_iconic(hwnd))
        if width <= 0 and height <= 0 and not minimized:
            return True
        _get_tid_pid(hwnd, ct.byref(pid))
        pid_val = int(pid.value)
        proc_name = pid_cache.get(pid_val)
        if proc_name is None:
            proc_name = _process_name(pid_val)
            pid_cache[pid_val] = proc_name
        results.append({
            "hwnd": int(hwnd),
            "title": title,
            "class_name": cls_name,
            "pid": pid_val,
            "process": proc_name,
            "rect": [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)],
            "width": width,
            "height": height,
            "minimized": minimized,
            "maximized": bool(_is_zoomed(hwnd)),
            "foreground": int(hwnd) == fg,
        })
        return True

    _enum_windows(callback, 0)
    results.sort(key=lambda w: (not w["foreground"], w["minimized"], w["title"].casefold()))
    return results


def resolve_window(hwnd: int | None = None, title_contains: str | None = None, process: str | None = None) -> dict[str, Any]:
    if hwnd is not None:
        info = window_info(hwnd)
        if not info:
            raise ValueError(f"Window hwnd={hwnd} does not exist.")
        return info
    windows = list_windows(include_untitled=False)
    if title_contains or process:
        t_q = (title_contains or "").casefold()
        p_q = (process or "").casefold()
        for w in windows:
            if t_q and t_q not in w["title"].casefold():
                continue
            if p_q and p_q not in w["process"].casefold():
                continue
            return w
        raise ValueError(f"No matching window found (title_contains={title_contains!r}, process={process!r}).")
    fg = window_info(foreground_hwnd())
    if not fg:
        raise ValueError("No active foreground window found.")
    return fg


def _wait_window_predicate(pred: Any, timeout_s: float = 0.06, step_s: float = 0.01) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if pred():
                return
        except Exception:
            return
        time.sleep(step_s)


def set_window_state(hwnd: int, state: str) -> dict[str, Any]:
    info = window_info(hwnd)
    if not info:
        raise ValueError(f"Window hwnd={hwnd} not found.")
    before_fg = foreground_hwnd()
    s = state.lower()
    h_int = int(hwnd)
    if s == "focus":
        if info["minimized"]:
            _show_win(hwnd, 9)  # SW_RESTORE
            _wait_window_predicate(lambda: not _is_iconic(hwnd))
        if foreground_hwnd() != h_int:
            _set_fg(hwnd)
            _wait_window_predicate(lambda: foreground_hwnd() == h_int)
    elif s == "minimize":
        if not info["minimized"]:
            _show_win(hwnd, 6)  # SW_MINIMIZE
            _wait_window_predicate(lambda: bool(_is_iconic(hwnd)))
    elif s == "maximize":
        if not info["maximized"]:
            _show_win(hwnd, 3)  # SW_MAXIMIZE
            _wait_window_predicate(lambda: bool(_is_zoomed(hwnd)))
    elif s == "restore":
        if info["minimized"] or info["maximized"]:
            _show_win(hwnd, 9)  # SW_RESTORE
            _wait_window_predicate(lambda: not _is_iconic(hwnd) and not _is_zoomed(hwnd))
    elif s == "restore_bg":
        if info["minimized"]:
            _show_win(hwnd, 4)  # SW_SHOWNOACTIVATE
            _wait_window_predicate(lambda: not _is_iconic(hwnd))
        else:
            _show_win(hwnd, 4)
    elif s == "close":
        _post_msg(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        return {**info, "requested_state": "close", "foreground_changed": foreground_hwnd() != before_fg}
    else:
        raise ValueError(f"Unsupported window state: {state!r}. Use focus/minimize/maximize/restore/restore_bg/close.")
    after = window_info(hwnd) or info
    return {**after, "foreground_changed": foreground_hwnd() != before_fg}


# --- Capture (supports background PrintWindow) ---
def _is_bgra_black(buf: bytes | bytearray | memoryview, w: int, h: int) -> bool:
    """Fast stride-sampled check to detect solid-black PrintWindow captures without scanning 4K pixels."""
    total_px = w * h
    if total_px <= 0:
        return True
    mv = memoryview(buf)
    stride_px = max(1, total_px // 1024)
    step = stride_px * 4
    # Check B, G, R channels only (ignore alpha channel which may be 0 or 255).
    return not (any(mv[0::step]) or any(mv[1::step]) or any(mv[2::step]))


def _capture_window_printwindow_bgra(
    hwnd: int, info: dict[str, Any] | None = None
) -> tuple[bytes, int, int] | None:
    if info is None:
        info = window_info(hwnd)
    if not info or info["minimized"] or info["width"] <= 0 or info["height"] <= 0:
        return None
    w, h = info["width"], info["height"]
    hdc_win = _get_window_dc(hwnd)
    if not hdc_win:
        return None
    hdc_mem = _create_compat_dc(hdc_win)
    hbmp = _create_compat_bmp(hdc_win, w, h)
    old = _select_obj(hdc_mem, hbmp)
    try:
        # PW_RENDERFULLCONTENT = 2
        ok = _print_window(hwnd, hdc_mem, 2) or _print_window(hwnd, hdc_mem, 0)
        if not ok:
            return None
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ct.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        buf = ct.create_string_buffer(w * h * 4)
        lines = _get_di_bits(hdc_mem, hbmp, 0, h, buf, ct.byref(bmi), 0)
        if lines != h:
            return None
        raw = buf.raw
        if _is_bgra_black(raw, w, h):
            return None
        return raw, w, h
    finally:
        _select_obj(hdc_mem, old)
        _delete_obj(hbmp)
        _delete_dc(hdc_mem)
        _release_dc(hwnd, hdc_win)


def _capture_window_printwindow(hwnd: int, info: dict[str, Any] | None = None) -> Any | None:
    res = _capture_window_printwindow_bgra(hwnd, info=info)
    if res is None:
        return None
    from PIL import Image

    bgra, w, h = res
    return Image.frombuffer("RGB", (w, h), bgra, "raw", "BGRX", 0, 1)


def _pil_to_bgra(img: Any) -> bytes:
    if img.mode == "RGB":
        return img.tobytes("raw", "BGRX")
    if img.mode == "RGBA":
        return img.tobytes("raw", "BGRA")
    return img.convert("RGB").tobytes("raw", "BGRX")


def capture_bgra(hwnd: int | None = None) -> tuple[bytes, int, int, tuple[int, int]]:
    """Capture a window or primary screen directly as 32-bit top-down BGRA bytes."""
    if hwnd is not None:
        info = window_info(hwnd)
        if not info or info["minimized"]:
            raise ValueError(f"Window hwnd={hwnd} is unavailable or minimized.")
        origin = (info["rect"][0], info["rect"][1])
        res = _capture_window_printwindow_bgra(hwnd, info=info)
        if res is not None:
            bgra, w, h = res
            return bgra, w, h, origin
        from PIL import ImageGrab

        left, top, right, bottom = info["rect"]
        img = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
        w, h = img.size
        return _pil_to_bgra(img), w, h, origin

    from PIL import ImageGrab

    img = ImageGrab.grab(all_screens=False)
    w, h = img.size
    return _pil_to_bgra(img), w, h, (0, 0)


_MAX_COORD_SNAPSHOTS = 16
_screenshot_lock = threading.Lock()
_screenshot_cache: dict[int, dict[str, Any]] = {}


def default_webp_method(default: int = 0) -> int:
    raw = os.environ.get("DESKTOP_LITE_WEBP_METHOD")
    if raw is not None:
        try:
            val = int(raw.strip())
            return max(0, min(6, val))
        except ValueError:
            pass
    return max(0, min(6, int(default)))


def capture_image(
    hwnd: int | None = None,
    *,
    max_edge: int = 896,
    fmt: str = "webp",
    quality: int = 58,
    webp_method: int | None = None,
    region: list[int] | None = None,
) -> dict[str, Any]:
    from PIL import Image, ImageGrab

    win_size: tuple[int, int] | None = None
    if hwnd is not None:
        info = window_info(hwnd)
        if not info or info["minimized"]:
            raise ValueError(f"Window hwnd={hwnd} is unavailable or minimized.")
        win_size = (info["width"], info["height"])
        img = _capture_window_printwindow(hwnd, info=info)
        if img is None:
            left, top, right, bottom = info["rect"]
            img = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
            if img.mode != "RGB":
                img = img.convert("RGB")
        origin = (info["rect"][0], info["rect"][1])
    else:
        img = ImageGrab.grab(all_screens=False)
        if img.mode != "RGB":
            img = img.convert("RGB")
        origin = (0, 0)

    orig_w, orig_h = img.size
    reg_offset = (0, 0)
    if region is not None:
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            raise ValueError("region must be a 4-element [x1, y1, x2, y2] list.")
        rx1, ry1, rx2, ry2 = (int(v) for v in region)
        x1 = max(0, min(orig_w, rx1))
        y1 = max(0, min(orig_h, ry1))
        x2 = max(0, min(orig_w, rx2))
        y2 = max(0, min(orig_h, ry2))
        if x2 <= x1 or y2 <= y1:
            raise ValueError(f"Invalid region {region!r} for capture size {orig_w}x{orig_h}.")
        img = img.crop((x1, y1, x2, y2))
        reg_offset = (x1, y1)
        origin = (origin[0] + x1, origin[1] + y1)
        orig_w, orig_h = img.size

    scale = 1.0
    if max_edge > 0 and max(orig_w, orig_h) > max_edge:
        scale = max_edge / float(max(orig_w, orig_h))
        img = img.resize((max(1, int(orig_w * scale)), max(1, int(orig_h * scale))), Image.Resampling.BILINEAR)

    out = BytesIO()
    fmt_lower = fmt.lower()
    if fmt_lower == "png":
        img.save(out, format="PNG", optimize=True)
        mime = "image/png"
    elif fmt_lower == "jpeg" or fmt_lower == "jpg":
        img.save(out, format="JPEG", quality=max(30, min(95, quality)))
        mime = "image/jpeg"
    else:
        eff_method = (
            default_webp_method(0)
            if webp_method is None
            else max(0, min(6, int(webp_method)))
        )
        img.save(out, format="WEBP", quality=max(30, min(95, quality)), method=eff_method)
        mime = "image/webp"

    key = int(hwnd) if hwnd is not None else 0
    snap = {
        "hwnd": key,
        "origin": (origin[0], origin[1]),
        "region_offset": reg_offset,
        "original_size": (orig_w, orig_h),
        "encoded_size": (img.size[0], img.size[1]),
        "window_size": win_size,
    }
    with _screenshot_lock:
        _screenshot_cache.pop(key, None)
        _screenshot_cache[key] = snap
        while len(_screenshot_cache) > _MAX_COORD_SNAPSHOTS:
            oldest = next(iter(_screenshot_cache))
            _screenshot_cache.pop(oldest, None)

    return {
        "bytes": out.getvalue(),
        "mime": mime,
        "origin": list(origin),
        "original_size": [orig_w, orig_h],
        "encoded_size": list(img.size),
        "scale": scale,
    }


def resolve_point(
    x: int | float,
    y: int | float,
    *,
    hwnd: int | None = None,
    coord_space: str = "screen",
) -> tuple[int, int]:
    if coord_space == "screen":
        return int(round(x)), int(round(y))
    if coord_space == "screenshot":
        key = int(hwnd) if hwnd is not None else 0
        with _screenshot_lock:
            snap = _screenshot_cache.get(key)
        if snap is None:
            raise ValueError("SCREENSHOT_REQUIRED: Take a fresh screenshot before using screenshot coordinates.")
        info: dict[str, Any] | None = None
        if hwnd is not None:
            info = window_info(hwnd)
            if not info or info["minimized"]:
                raise ValueError(f"Window hwnd={hwnd} is unavailable or minimized.")
            if (info["width"], info["height"]) != snap["window_size"]:
                with _screenshot_lock:
                    _screenshot_cache.pop(key, None)
                raise ValueError("WINDOW_CHANGED: Target window resized since last screenshot; take a fresh screenshot.")
        enc_w, enc_h = snap["encoded_size"]
        if x < 0 or y < 0 or x >= enc_w or y >= enc_h:
            raise ValueError(f"INVALID_ARGUMENT: Coordinate ({x}, {y}) is outside latest screenshot {enc_w}x{enc_h}.")
        orig_w, orig_h = snap["original_size"]
        dx = max(0, min(orig_w - 1, int(round(x * orig_w / enc_w)))) if orig_w > 0 else 0
        dy = max(0, min(orig_h - 1, int(round(y * orig_h / enc_h)))) if orig_h > 0 else 0
        if info is not None:
            reg_x, reg_y = snap["region_offset"]
            base_x = info["rect"][0] + reg_x
            base_y = info["rect"][1] + reg_y
        else:
            base_x, base_y = snap["origin"]
        return base_x + dx, base_y + dy
    if coord_space == "relative":
        if x < 0 or x > 999 or y < 0 or y > 999:
            raise ValueError("INVALID_ARGUMENT: Relative coordinates must be within 0..999.")
        if hwnd is not None:
            info = window_info(hwnd)
            if not info or info["minimized"]:
                raise ValueError(f"Window hwnd={hwnd} is unavailable or minimized.")
            left, top = info["rect"][0], info["rect"][1]
            width, height = info["width"], info["height"]
        else:
            left, top = 0, 0
            width, height = screen_size()
        px = left + int(min(x / 1000.0 * width, max(0, width - 1)))
        py = top + int(min(y / 1000.0 * height, max(0, height - 1)))
        return px, py
    raise ValueError(f"Unsupported coord_space: {coord_space!r}. Use screen/screenshot/relative.")


# --- Mouse & Keyboard via SendInput ---
_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_KEY_EXTENDED = 0x0001
_KEY_UP = 0x0002
_KEY_UNICODE = 0x0004
_MOUSE_WHEEL = 0x0800
_MOUSE_HWHEEL = 0x1000
_CWP_SKIP_ALL = 0x0001 | 0x0002 | 0x0004  # CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT
_GCL_STYLE = -26
_CS_DBLCLKS = 0x0008
_WM_MOUSEMOVE = 0x0200
_WM_MOUSEWHEEL = 0x020A
_WM_MOUSEHWHEEL = 0x020E
_WIN_MOUSE_HOLD_S = 0.045
_WIN_MOUSE_BUTTONS = {
    "left": (0x0201, 0x0202, 0x0203, 0x0001),    # WM_LBUTTONDOWN/UP/DBLCLK, MK_LBUTTON
    "right": (0x0204, 0x0205, 0x0206, 0x0002),   # WM_RBUTTONDOWN/UP/DBLCLK, MK_RBUTTON
    "middle": (0x0207, 0x0208, 0x0209, 0x0010),  # WM_MBUTTONDOWN/UP/DBLCLK, MK_MBUTTON
}
_OVERLAY_CLASS_NAMES = frozenset({"GeminiComputerUseOverlay"})
_BUTTONS = {
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
}
_VK_MAP: dict[str, int] = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12, "menu": 0x12,
    "pause": 0x13, "capslock": 0x14, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "page_up": 0x21, "pageup": 0x21, "page_down": 0x22, "pagedown": 0x22,
    "end": 0x23, "home": 0x24, "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "printscreen": 0x2C, "insert": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "lwin": 0x5B, "rwin": 0x5C, "apps": 0x5D,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{str(d): 0x30 + d for d in range(10)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    "minus": 0xBD, "-": 0xBD, "equal": 0xBB, "=": 0xBB,
    "comma": 0xBC, ",": 0xBC, "period": 0xBE, ".": 0xBE, "slash": 0xBF, "/": 0xBF,
}
_EXTENDED = {"page_up", "pageup", "page_down", "pagedown", "end", "home", "left", "up", "right", "down", "insert", "delete", "del", "win", "lwin", "rwin"}


_input_tick_lock = threading.Lock()
_last_synthetic_tick: int | None = None


def _mark_synthetic_input() -> None:
    global _last_synthetic_tick
    try:
        tick = int(_get_tick_count())
    except Exception:
        return
    with _input_tick_lock:
        _last_synthetic_tick = tick


def idle_input_ms() -> int:
    if os.name != "nt":
        return 60000
    try:
        lii = LASTINPUTINFO()
        lii.cbSize = ct.sizeof(LASTINPUTINFO)
        if not _get_last_input_info(ct.byref(lii)):
            return 60000
        now = int(_get_tick_count())
        last_time = int(lii.dwTime)
        with _input_tick_lock:
            synth = _last_synthetic_tick
        if synth is not None:
            if ((last_time - synth) & 0xFFFFFFFF) <= 80 or ((synth - last_time) & 0xFFFFFFFF) <= 80:
                return 60000
        return (now - last_time) & 0xFFFFFFFF
    except Exception:
        return 60000


def default_input_gap_ms(default: int = 500) -> int:
    raw = os.environ.get("DESKTOP_LITE_INPUT_GAP_MS")
    if raw is not None:
        try:
            val = int(raw.strip())
            if val >= 0:
                return val
        except ValueError:
            pass
    return default


def wait_for_input_gap(
    quiet_ms: int | None = None,
    max_wait_ms: int = 1500,
    *,
    poll_ms: int = 20,
    stop_guard: StopGuard | None = None,
) -> None:
    target_quiet = default_input_gap_ms(500) if quiet_ms is None else max(0, int(quiet_ms))
    if target_quiet <= 0:
        return
    deadline = time.monotonic() + max(0, int(max_wait_ms)) / 1000.0
    sleep_s = max(0.01, poll_ms / 1000.0)
    while True:
        if stop_guard is not None:
            stop_guard.check()
        if idle_input_ms() >= target_quiet:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("USER_ACTIVE: User input detected; wait for idle or pass wait_idle_ms=0.")
        time.sleep(sleep_s)


def _send(events: list[Input]) -> None:
    if not events:
        return
    arr = (Input * len(events))(*events)
    sent = _send_input(len(arr), arr, ct.sizeof(Input))
    if sent != len(events):
        raise RuntimeError(f"SendInput delivered {sent}/{len(events)} events (target window may be elevated/UAC).")
    _mark_synthetic_input()


def _pack_lparam(x: int, y: int) -> int:
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


def _use_system_mouse_forced() -> bool:
    return os.environ.get("DESKTOP_LITE_SYSTEM_MOUSE", "").strip().lower() in {"1", "true", "yes", "on"}


def _get_cursor_xy() -> tuple[int, int] | None:
    pt = wt.POINT()
    if _get_phys_cursor_pos(ct.byref(pt)):
        return int(pt.x), int(pt.y)
    if _get_cursor_pos(ct.byref(pt)):
        return int(pt.x), int(pt.y)
    return None


@contextmanager
def _preserve_physical_cursor(
    target_x: int | None = None,
    target_y: int | None = None,
    *,
    last_pos: list[int] | None = None,
):
    """Restore user's physical cursor position after fallback SendInput unless user moved it."""
    orig = _get_cursor_xy()
    try:
        yield
    finally:
        if orig is not None:
            time.sleep(0.012)
            cur = _get_cursor_xy()
            tx = last_pos[0] if last_pos is not None else target_x
            ty = last_pos[1] if last_pos is not None else target_y
            if cur is None or tx is None or ty is None or (
                abs(cur[0] - int(tx)) <= 6 and abs(cur[1] - int(ty)) <= 6
            ):
                _set_cursor_pos(orig[0], orig[1])
                _mark_synthetic_input()


def _resolve_mouse_recipient(
    x: int,
    y: int,
    hwnd: int | None = None,
    *,
    require_client_bounds: bool = True,
) -> tuple[int, int, int] | None:
    """Resolve deepest child HWND and client (cx, cy) at screen (x, y) for PostMessage mouse input."""
    if _use_system_mouse_forced():
        return None
    sx, sy = int(x), int(y)
    cur = 0
    if hwnd is not None and hwnd > 0:
        if _is_window(hwnd) and _is_visible(hwnd) and not _is_iconic(hwnd):
            cur = int(hwnd)
    if not cur:
        hit = _window_from_point(wt.POINT(sx, sy))
        if hit and _is_window(hit):
            cur = int(hit)
    if not cur:
        return None

    cls_buf = ct.create_unicode_buffer(128)
    if _get_class(cur, cls_buf, 128) > 0 and cls_buf.value in _OVERLAY_CLASS_NAMES:
        return None

    # Descend child windows at (sx, sy) like DSH MouseRecipient (ChildWindowFromPointEx).
    for _ in range(32):
        pt = wt.POINT(sx, sy)
        if not _screen_to_client(cur, ct.byref(pt)):
            return None
        child = _child_win_from_pt_ex(cur, pt, _CWP_SKIP_ALL)
        if not child or int(child) == cur:
            break
        if _get_class(child, cls_buf, 128) > 0 and cls_buf.value in _OVERLAY_CLASS_NAMES:
            break
        cur = int(child)

    cpt = wt.POINT(sx, sy)
    if not _screen_to_client(cur, ct.byref(cpt)):
        return None
    if require_client_bounds:
        crect = wt.RECT()
        if not _get_client_rect(cur, ct.byref(crect)):
            return None
        if cpt.x < 0 or cpt.y < 0 or cpt.x >= crect.right or cpt.y >= crect.bottom:
            return None
    return cur, int(cpt.x), int(cpt.y)


def mouse_move(x: int, y: int, *, hwnd: int | None = None) -> None:
    resolved = _resolve_mouse_recipient(x, y, hwnd=hwnd)
    if resolved is not None:
        recipient, cx, cy = resolved
        if _post_msg(recipient, _WM_MOUSEMOVE, 0, _pack_lparam(cx, cy)):
            return
    _set_cursor_pos(int(x), int(y))
    _mark_synthetic_input()


def mouse_click(
    x: int,
    y: int,
    button: str = "left",
    clicks: int = 1,
    *,
    hwnd: int | None = None,
    stop_guard: StopGuard | None = None,
) -> None:
    btn = button.lower()
    if btn not in _BUTTONS:
        raise ValueError(f"Unsupported button: {button!r}. Use left/right/middle.")
    resolved = _resolve_mouse_recipient(x, y, hwnd=hwnd)
    if resolved is not None:
        recipient, cx, cy = resolved
        down_msg, up_msg, dbl_msg, mk_flag = _WIN_MOUSE_BUTTONS[btn]
        lp = _pack_lparam(cx, cy)
        supports_dbl = bool(_get_class_long(recipient, _GCL_STYLE) & _CS_DBLCLKS)
        ok = bool(_post_msg(recipient, _WM_MOUSEMOVE, 0, lp))
        if ok:
            time.sleep(0.012)
            for i in range(max(1, clicks)):
                if stop_guard is not None:
                    stop_guard.check()
                msg_down = dbl_msg if (i > 0 and (i % 2 == 1) and supports_dbl) else down_msg
                if not _post_msg(recipient, msg_down, mk_flag, lp):
                    ok = False
                    break
                up_posted = False
                try:
                    time.sleep(_WIN_MOUSE_HOLD_S)
                finally:
                    # Re-assert pointer inside target before UP in case a top-level overlay show
                    # caused win32k to synthesize an out-of-bounds WM_MOUSEMOVE during capture.
                    _post_msg(recipient, _WM_MOUSEMOVE, mk_flag, lp)
                    up_posted = bool(_post_msg(recipient, up_msg, 0, lp))
                if not up_posted:
                    ok = False
                    break
                if i + 1 < clicks:
                    time.sleep(0.05)
        if ok:
            return

    down, up = _BUTTONS[btn]
    with _preserve_physical_cursor(int(x), int(y)):
        _set_cursor_pos(int(x), int(y))
        time.sleep(0.015)
        for i in range(max(1, clicks)):
            if stop_guard is not None:
                stop_guard.check()
            _send([
                Input(_INPUT_MOUSE, InputUnion(mouse=MouseInput(0, 0, 0, down, 0, 0))),
                Input(_INPUT_MOUSE, InputUnion(mouse=MouseInput(0, 0, 0, up, 0, 0))),
            ])
            if i + 1 < clicks:
                time.sleep(0.05)


def mouse_drag(
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    button: str = "left",
    steps: int = 12,
    *,
    hwnd: int | None = None,
    stop_guard: StopGuard | None = None,
) -> None:
    btn = button.lower()
    if btn not in _BUTTONS:
        raise ValueError(f"Unsupported button: {button!r}.")
    resolved = _resolve_mouse_recipient(x1, y1, hwnd=hwnd)
    if resolved is not None:
        recipient, cx1, cy1 = resolved
        down_msg, up_msg, _dbl_msg, mk_flag = _WIN_MOUSE_BUTTONS[btn]
        lp1 = _pack_lparam(cx1, cy1)
        if _post_msg(recipient, _WM_MOUSEMOVE, 0, lp1):
            time.sleep(0.015)
            if stop_guard is not None:
                stop_guard.check()
            if _post_msg(recipient, down_msg, mk_flag, lp1):
                last_lp = lp1
                try:
                    n = max(2, steps)
                    for i in range(1, n + 1):
                        if stop_guard is not None:
                            stop_guard.check()
                        nx = int(round(x1 + (x2 - x1) * i / n))
                        ny = int(round(y1 + (y2 - y1) * i / n))
                        pt = wt.POINT(nx, ny)
                        if _screen_to_client(recipient, ct.byref(pt)):
                            last_lp = _pack_lparam(int(pt.x), int(pt.y))
                        _post_msg(recipient, _WM_MOUSEMOVE, mk_flag, last_lp)
                        time.sleep(0.012)
                finally:
                    # Release at the last actually reached coordinate (matches DSH Input.cs unwind).
                    _post_msg(recipient, up_msg, 0, last_lp)
                return

    down, up = _BUTTONS[btn]
    last_pos = [int(x1), int(y1)]
    with _preserve_physical_cursor(last_pos=last_pos):
        _set_cursor_pos(int(x1), int(y1))
        time.sleep(0.02)
        if stop_guard is not None:
            stop_guard.check()
        _send([Input(_INPUT_MOUSE, InputUnion(mouse=MouseInput(0, 0, 0, down, 0, 0)))])
        aborted = False
        try:
            n = max(2, steps)
            for i in range(1, n + 1):
                if stop_guard is not None:
                    stop_guard.check()
                nx = int(round(x1 + (x2 - x1) * i / n))
                ny = int(round(y1 + (y2 - y1) * i / n))
                _set_cursor_pos(nx, ny)
                last_pos[0], last_pos[1] = nx, ny
                time.sleep(0.012)
        except BaseException:
            aborted = True
            raise
        finally:
            try:
                _send([Input(_INPUT_MOUSE, InputUnion(mouse=MouseInput(0, 0, 0, up, 0, 0)))])
            except Exception:
                if not aborted:
                    raise


def mouse_scroll(
    delta: int,
    x: int | None = None,
    y: int | None = None,
    horizontal: bool = False,
    *,
    hwnd: int | None = None,
) -> None:
    target_xy = (int(x), int(y)) if (x is not None and y is not None) else _get_cursor_xy()
    if target_xy is not None:
        resolved = _resolve_mouse_recipient(target_xy[0], target_xy[1], hwnd=hwnd)
        if resolved is not None:
            recipient, _cx, _cy = resolved
            msg = _WM_MOUSEHWHEEL if horizontal else _WM_MOUSEWHEEL
            wp = ((int(delta) * 120) & 0xFFFF) << 16
            lp = _pack_lparam(target_xy[0], target_xy[1])  # WM_MOUSEWHEEL uses screen coords
            if _post_msg(recipient, msg, wp, lp):
                return

    flag = _MOUSE_HWHEEL if horizontal else _MOUSE_WHEEL
    amount = int(delta) * 120
    if x is not None and y is not None:
        with _preserve_physical_cursor(int(x), int(y)):
            _set_cursor_pos(int(x), int(y))
            time.sleep(0.015)
            _send([Input(_INPUT_MOUSE, InputUnion(mouse=MouseInput(0, 0, amount & 0xFFFFFFFF, flag, 0, 0)))])
    else:
        _send([Input(_INPUT_MOUSE, InputUnion(mouse=MouseInput(0, 0, amount & 0xFFFFFFFF, flag, 0, 0)))])


def type_text(text: str) -> None:
    events: list[Input] = []
    for ch in text:
        if ch == "\n":
            events.append(Input(_INPUT_KEYBOARD, InputUnion(key=KeyInput(0x0D, 0, 0, 0, 0))))
            events.append(Input(_INPUT_KEYBOARD, InputUnion(key=KeyInput(0x0D, 0, _KEY_UP, 0, 0))))
            continue
        if ch == "\t":
            events.append(Input(_INPUT_KEYBOARD, InputUnion(key=KeyInput(0x09, 0, 0, 0, 0))))
            events.append(Input(_INPUT_KEYBOARD, InputUnion(key=KeyInput(0x09, 0, _KEY_UP, 0, 0))))
            continue
        encoded = ch.encode("utf-16-le")
        for idx in range(0, len(encoded), 2):
            code_unit = int.from_bytes(encoded[idx:idx + 2], "little")
            events.append(Input(_INPUT_KEYBOARD, InputUnion(key=KeyInput(0, code_unit, _KEY_UNICODE, 0, 0))))
            events.append(Input(_INPUT_KEYBOARD, InputUnion(key=KeyInput(0, code_unit, _KEY_UNICODE | _KEY_UP, 0, 0))))
    # Send in chunks to avoid huge SendInput arrays
    for i in range(0, len(events), 128):
        _send(events[i:i + 128])


def press_keys(combo: str) -> None:
    parts = [p.strip().lower() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("Key combination must not be empty.")
    down_events: list[Input] = []
    up_events: list[Input] = []
    for part in parts:
        if part not in _VK_MAP:
            raise ValueError(f"Unknown key name: {part!r}.")
        vk = _VK_MAP[part]
        ext = _KEY_EXTENDED if part in _EXTENDED else 0
        down_events.append(
            Input(_INPUT_KEYBOARD, InputUnion(key=KeyInput(vk, 0, ext, 0, _SYNTHETIC_EXTRA_INFO)))
        )
        up_events.insert(
            0,
            Input(
                _INPUT_KEYBOARD,
                InputUnion(key=KeyInput(vk, 0, ext | _KEY_UP, 0, _SYNTHETIC_EXTRA_INFO)),
            ),
        )
    events = down_events + up_events
    arr = (Input * len(events))(*events)
    sent = _send_input(len(arr), arr, ct.sizeof(Input))
    if sent == len(events):
        _mark_synthetic_input()
        return
    # Best-effort LIFO release for any keys whose down event was delivered before partial failure.
    if sent > 0:
        k = len(down_events)
        missing_ups = up_events[k - sent:] if sent <= k else up_events[sent - k:]
        if missing_ups:
            rem_arr = (Input * len(missing_ups))(*missing_ups)
            _send_input(len(rem_arr), rem_arr, ct.sizeof(Input))
        _mark_synthetic_input()
    raise RuntimeError(f"SendInput delivered {sent}/{len(events)} events (target window may be elevated/UAC).")


# --- Clipboard ---
_PROTECTED_PROCS = ("1password", "keepass", "bitwarden", "lastpass", "credentialuibroker", "consent", "dashlane")
_CF_UNICODETEXT = 13


@contextmanager
def _clipboard_open():
    for _ in range(5):
        if _open_clip(None):
            break
        time.sleep(0.02)
    else:
        raise RuntimeError("Windows clipboard is busy.")
    try:
        yield
    finally:
        _close_clip()


def read_clipboard() -> str:
    fg = window_info(foreground_hwnd())
    if fg and any(p in fg["process"].casefold() for p in _PROTECTED_PROCS):
        raise RuntimeError("Clipboard read blocked while a password manager or UAC prompt is active.")
    with _clipboard_open():
        if not _clip_avail(_CF_UNICODETEXT):
            return ""
        handle = _get_clip(_CF_UNICODETEXT)
        if not handle:
            return ""
        size = int(_global_size(handle))
        ptr = _global_lock(handle)
        if not ptr:
            return ""
        try:
            raw = ct.string_at(ptr, size - (size % 2)).decode("utf-16-le", errors="replace")
            return raw.split("\x00", 1)[0]
        finally:
            _global_unlock(handle)


def write_clipboard(text: str) -> None:
    data = (text + "\x00").encode("utf-16-le")
    hmem = _global_alloc(0x0002, len(data))  # GMEM_MOVEABLE
    if not hmem:
        raise RuntimeError("GlobalAlloc failed for clipboard.")
    ptr = _global_lock(hmem)
    if not ptr:
        _global_free(hmem)
        raise RuntimeError("GlobalLock failed for clipboard.")
    try:
        ct.memmove(ptr, data, len(data))
    finally:
        _global_unlock(hmem)
    try:
        with _clipboard_open():
            _empty_clip()
            if not _set_clip(_CF_UNICODETEXT, hmem):
                raise RuntimeError("SetClipboardData failed.")
            hmem = None  # OS owns memory on success
    finally:
        if hmem:
            _global_free(hmem)


# --- Launch App ---
def launch_app(target: str, args: list[str] | None = None) -> dict[str, Any]:
    if not target or not target.strip():
        raise ValueError("target must not be empty.")
    if args:
        proc = subprocess.Popen([target, *args], close_fds=True)
        return {"launched": target, "args": args, "pid": proc.pid}
    os.startfile(target)  # type: ignore[attr-defined]
    return {"launched": target}


def screen_size() -> tuple[int, int]:
    return int(_get_sys_metrics(0)), int(_get_sys_metrics(1))

"""End-to-end stdio MCP verification for agy-computeruse."""

from __future__ import annotations

import asyncio
import ctypes as ct
from ctypes import wintypes as wt
import json
import os
from pathlib import Path
import sys
import threading
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SERVER_SCRIPT = str(Path(__file__).resolve().with_name("server.py"))


class _TempWin32Window:
    """Minimal native Win32 test window with a Static label, Edit box, and Button."""

    def __init__(self, title: str = "DesktopLiteE2ETest") -> None:
        self.title = title
        self.hwnd: int = 0
        self.clicked = threading.Event()
        self.wheel_received = threading.Event()
        self.mousemove_received = threading.Event()
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._wndproc_ref = None

    def start(self) -> int:
        self._thread.start()
        assert self._ready.wait(timeout=3.0), "Failed to create temporary Win32 test window"
        return self.hwnd

    def close(self) -> None:
        self._stop.set()
        if self.hwnd:
            ct.windll.user32.PostMessageW(self.hwnd, 0x0010, 0, 0)  # WM_CLOSE
        self._thread.join(timeout=2.0)

    def _run(self) -> None:
        u = ct.WinDLL("user32", use_last_error=True)
        k = ct.WinDLL("kernel32", use_last_error=True)
        hinst = k.GetModuleHandleW(None)
        WNDPROC = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WNDCLASSW(ct.Structure):
            _fields_ = [
                ("style", wt.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ct.c_int),
                ("cbWndExtra", ct.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR),
            ]

        u.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        u.DefWindowProcW.restype = ct.c_ssize_t

        def wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == 0x0111 and (wparam & 0xFFFF) == 101:  # WM_COMMAND for button id=101
                self.clicked.set()
                return 0
            if msg == 0x020A:  # WM_MOUSEWHEEL
                self.wheel_received.set()
                return 0
            if msg == 0x0200:  # WM_MOUSEMOVE
                self.mousemove_received.set()
                return 0
            if msg == 0x0002:  # WM_DESTROY
                u.PostQuitMessage(0)
                return 0
            return u.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc_ref = WNDPROC(wndproc)
        cls_name = f"DesktopLiteTestCls_{int(time.time() * 1000)}"
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.hbrBackground = 6  # COLOR_WINDOW + 1
        wc.lpszClassName = cls_name
        u.RegisterClassW(ct.byref(wc))

        WS_OVERLAPPEDWINDOW = 0x00CF0000
        WS_VISIBLE = 0x10000000
        WS_CHILD = 0x40000000
        WS_BORDER = 0x00800000

        hwnd = u.CreateWindowExW(
            0, cls_name, self.title, WS_OVERLAPPEDWINDOW | WS_VISIBLE,
            80, 80, 480, 260, None, None, hinst, None,
        )
        u.CreateWindowExW(
            0, "STATIC", "DesktopLite OCR Ready", WS_CHILD | WS_VISIBLE,
            20, 20, 320, 32, hwnd, wt.HMENU(100), hinst, None,
        )
        u.CreateWindowExW(
            0, "EDIT", "initial", WS_CHILD | WS_VISIBLE | WS_BORDER,
            20, 65, 280, 30, hwnd, wt.HMENU(102), hinst, None,
        )
        u.CreateWindowExW(
            0, "BUTTON", "RunAction", WS_CHILD | WS_VISIBLE,
            20, 115, 140, 36, hwnd, wt.HMENU(101), hinst, None,
        )
        u.ShowWindow(hwnd, 5)
        u.UpdateWindow(hwnd)
        self.hwnd = int(hwnd)
        self._ready.set()

        msg = wt.MSG()
        while not self._stop.is_set() and u.GetMessageW(ct.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ct.byref(msg))
            u.DispatchMessageW(ct.byref(msg))


def _text(result) -> str:
    assert not result.is_error, f"Tool call failed: {result.content}"
    texts = [c.text for c in result.content if getattr(c, "type", None) == "text"]
    assert texts, f"No text content returned: {result.content}"
    return texts[0]


async def run_tests() -> None:
    test_win = _TempWin32Window()
    hwnd = test_win.start()
    try:
        params = StdioServerParameters(command=sys.executable, args=[SERVER_SCRIPT])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                # 1. Tool list + slim schema invariants (no outputSchema/title/default:null; types/enums/items preserved)
                tools_res = await session.list_tools()
                tool_names = sorted(t.name for t in tools_res.tools)
                expected = sorted([
                    "batch_actions", "click_text", "clipboard", "emergency_stop",
                    "get_status", "keyboard_action", "launch_app", "list_windows",
                    "mouse_action", "observe_window", "read_ocr", "resume_control",
                    "screenshot", "set_window_state", "uia_action", "wait_text",
                ])
                assert tool_names == expected, f"Tool mismatch: {tool_names}"

                def _assert_slim_node(node: object, path: str) -> None:
                    if isinstance(node, dict):
                        assert "title" not in node, f"Unexpected 'title' in {path}: {node}"
                        assert not ("default" in node and node["default"] is None), (
                            f"Unexpected 'default: null' in {path}: {node}"
                        )
                        for k, v in node.items():
                            _assert_slim_node(v, f"{path}.{k}")
                    elif isinstance(node, list):
                        for i, v in enumerate(node):
                            _assert_slim_node(v, f"{path}[{i}]")

                tools_by_name = {t.name: t.model_dump(by_alias=True, exclude_none=False) for t in tools_res.tools}
                for tname, tdict in tools_by_name.items():
                    assert tdict.get("outputSchema") is None, f"Expected outputSchema stripped on {tname}: {tdict}"
                    schema = tdict["inputSchema"]
                    assert schema.get("type") == "object", f"Missing object type on {tname}: {schema}"
                    _assert_slim_node(schema, tname)

                ma_props = tools_by_name["mouse_action"]["inputSchema"]["properties"]
                assert ma_props["action"]["type"] == "string" and set(ma_props["action"]["enum"]) == {
                    "click", "move", "drag", "scroll"
                }
                assert ma_props["coord_space"]["default"] == "screen" and set(ma_props["coord_space"]["enum"]) == {
                    "screen", "screenshot", "relative"
                }
                assert ma_props["horizontal"]["type"] == "boolean" and "default" not in ma_props["horizontal"]
                assert ma_props["x"]["type"] == "integer" and "default" not in ma_props["x"]
                assert set(ma_props["after"]["enum"]) == {"observe", "ocr", "screenshot"}
                assert set(tools_by_name["keyboard_action"]["inputSchema"]["properties"]["after"]["enum"]) == {
                    "observe", "ocr", "screenshot"
                }
                assert set(tools_by_name["set_window_state"]["inputSchema"]["properties"]["after"]["enum"]) == {
                    "observe", "ocr", "screenshot"
                }
                shot_props = tools_by_name["screenshot"]["inputSchema"]["properties"]
                assert shot_props["fmt"]["enum"] == ["webp", "jpeg", "png"]
                assert shot_props["max_edge"]["default"] == 896
                assert shot_props["region"]["type"] == "array" and shot_props["region"]["items"]["type"] == "integer"
                ba_props = tools_by_name["batch_actions"]["inputSchema"]["properties"]
                assert ba_props["steps"]["type"] == "array" and ba_props["steps"]["items"]["type"] == "object"
                print(f"[PASS] list_tools ({len(tool_names)} tools, slim schema verified)")

                # 2. get_status
                status = json.loads(_text(await session.call_tool("get_status", {})))
                assert status["server"] == "agy-computeruse"
                assert status["screen"][0] > 0 and status["screen"][1] > 0
                assert status["ocr"]["available"] is True, f"WinRT OCR unavailable: {status}"
                assert status["esc_hotkey_active"] is True, f"Expected shared Esc hook active: {status}"
                print(f"[PASS] get_status (screen={status['screen']}, ocr={status['ocr']['language']}, esc_hotkey={status['esc_hotkey_active']})")

                # 3. list_windows (compact pipe DSL)
                wins_text = _text(await session.call_tool("list_windows", {}))
                win_lines = wins_text.splitlines()
                assert win_lines and win_lines[0].startswith("WINS count="), f"Bad list_windows header: {wins_text}"
                matching = [ln for ln in win_lines[1:] if ln.startswith(f"{hwnd}|")]
                assert matching, f"Temp window hwnd={hwnd} not found in list_windows:\n{wins_text}"
                print(f"[PASS] list_windows ({win_lines[0]}, found test window hwnd={hwnd})")

                # 4. observe_window (compact UIA DSL + WebP screenshot + delta diff)
                obs_res = await session.call_tool(
                    "observe_window",
                    {"hwnd": hwnd, "max_nodes": 40, "include_screenshot": True},
                )
                obs_text = _text(obs_res)
                imgs = [c for c in obs_res.content if getattr(c, "type", None) == "image"]
                assert len(imgs) == 1 and imgs[0].mime_type == "image/webp" and len(imgs[0].data) > 50
                assert "\nIMG " in obs_text and "->" in obs_text, f"Expected compact IMG meta in observe_window:\n{obs_text}"
                btn_ref = edit_ref = None
                for line in obs_text.splitlines():
                    parts = line.split("|")
                    if len(parts) >= 4 and parts[0].startswith("e"):
                        if parts[1] == "btn" and parts[2] == "RunAction":
                            btn_ref = parts[0]
                        elif parts[1] == "inp":
                            edit_ref = parts[0]
                assert btn_ref and edit_ref, f"Expected btn & inp in DSL:\n{obs_text}"

                delta_text = _text(await session.call_tool("observe_window", {"hwnd": hwnd, "max_nodes": 40}))
                assert delta_text == f"WIN hwnd={hwnd} (delta: no changes)", f"Expected compact delta no-change output:\n{delta_text}"
                print(f"[PASS] observe_window DSL+WebP+delta (btn={btn_ref}, edit={edit_ref}, dsl_chars={len(obs_text)}, delta_chars={len(delta_text)})")

                # 5. uia_action (background set_value + invoke without stealing mouse)
                pt_before = wt.POINT()
                pt_after = wt.POINT()
                ct.windll.user32.GetCursorPos(ct.byref(pt_before))
                set_res = _text(await session.call_tool(
                    "uia_action", {"hwnd": hwnd, "ref": edit_ref, "action": "set_value", "value": "hello-mcp"}
                ))
                assert set_res == "OK", f"Unexpected uia_action set_value result: {set_res!r}"
                inv_res = _text(await session.call_tool(
                    "uia_action", {"hwnd": hwnd, "ref": btn_ref, "action": "invoke"}
                ))
                assert inv_res == "OK", f"Unexpected uia_action invoke result: {inv_res!r}"
                assert test_win.clicked.wait(timeout=2.0), "Button WM_COMMAND was not triggered by background UIA invoke"

                # Verify single-turn post-action observation (uia_action after='observe' + batch_actions after='screenshot')
                test_win.clicked.clear()
                closed_obs = _text(await session.call_tool(
                    "uia_action",
                    {
                        "hwnd": hwnd,
                        "ref": edit_ref,
                        "action": "set_value",
                        "value": "closed-loop-ok",
                        "after": "observe",
                        "settle_ms": 20,
                    },
                ))
                assert closed_obs.startswith("OK\nWIN hwnd="), f"Expected closed-loop observe output: {closed_obs!r}"

                batch_shot = await session.call_tool(
                    "batch_actions",
                    {
                        "steps": [
                            {"action": "uia", "hwnd": hwnd, "ref": btn_ref, "op": "invoke"},
                        ],
                        "after": "screenshot",
                        "settle_ms": 20,
                    },
                )
                batch_shot_txt = _text(batch_shot)
                batch_shot_imgs = [c for c in batch_shot.content if getattr(c, "type", None) == "image"]
                assert test_win.clicked.wait(timeout=2.0), "batch_actions UIA invoke did not trigger button"
                assert batch_shot_txt.startswith("OK 1/1\nIMG ") and len(batch_shot_imgs) == 1 and batch_shot_imgs[0].mime_type == "image/webp", (
                    f"Expected closed-loop WebP screenshot from batch_actions: {batch_shot_txt!r}"
                )
                ct.windll.user32.GetCursorPos(ct.byref(pt_after))
                # Verify uia_action did not warp the physical cursor onto the test window (allow tiny human mouse jitter)
                if not (80 <= pt_before.x <= 560 and 80 <= pt_before.y <= 340):
                    assert not (80 <= pt_after.x <= 560 and 80 <= pt_after.y <= 340), (
                        f"uia_action warped physical mouse into test window: {(pt_before.x, pt_before.y)} -> {(pt_after.x, pt_after.y)}"
                    )
                print("[PASS] uia_action (background set_value + invoke verified, physical mouse untouched)")

                # 6. screenshot (WebP + compact IMG meta + region crop) + read_ocr (compact WinRT OCR)
                shot_res = await session.call_tool("screenshot", {"hwnd": hwnd, "max_edge": 800})
                shot_text = _text(shot_res)
                assert shot_text.startswith("IMG ") and "->" in shot_text and " s=" in shot_text, f"Unexpected screenshot meta: {shot_text!r}"
                shot_imgs = [c for c in shot_res.content if getattr(c, "type", None) == "image"]
                assert len(shot_imgs) == 1 and shot_imgs[0].mime_type == "image/webp" and len(shot_imgs[0].data) > 50

                crop_res = await session.call_tool("screenshot", {"hwnd": hwnd, "region": [20, 20, 220, 120]})
                crop_text = _text(crop_res)
                assert " 200x100->200x100 s=1.000" in crop_text, f"Unexpected region screenshot meta: {crop_text!r}"
                crop_imgs = [c for c in crop_res.content if getattr(c, "type", None) == "image"]
                assert len(crop_imgs) == 1 and crop_imgs[0].mime_type == "image/webp"
                import base64
                from io import BytesIO
                from PIL import Image
                with Image.open(BytesIO(base64.b64decode(crop_imgs[0].data))) as crop_im:
                    assert crop_im.size == (200, 100), f"Unexpected cropped image size: {crop_im.size}"

                ocr_text = _text(await session.call_tool("read_ocr", {"hwnd": hwnd}))
                assert ocr_text.startswith("OCR lang="), f"Unexpected OCR output:\n{ocr_text}"
                assert "DesktopLite" in ocr_text or "RunAction" in ocr_text or "nunAction" in ocr_text, f"OCR missed text:\n{ocr_text}"
                ocr_lines = [ln for ln in ocr_text.splitlines()[1:] if "|" in ln]
                assert ocr_lines and len(ocr_lines[0].rsplit("|", 1)[1].split(",")) == 2, (
                    f"Expected compact text|cx,cy OCR format:\n{ocr_text}"
                )
                # Second unchanged read_ocr hits frame cache and returns compact delta
                t_ocr2 = time.monotonic()
                ocr_delta = _text(await session.call_tool("read_ocr", {"hwnd": hwnd}))
                ocr2_ms = (time.monotonic() - t_ocr2) * 1000.0
                assert "(delta: no changes)" in ocr_delta and len(ocr_delta) < 100, (
                    f"Expected compact OCR delta: {ocr_delta!r}"
                )
                ocr_box = _text(await session.call_tool("read_ocr", {"hwnd": hwnd, "delta": False, "box": True}))
                box_lines = [ln for ln in ocr_box.splitlines()[1:] if "|" in ln]
                assert box_lines and len(box_lines[0].rsplit("|", 1)[1].split(",")) == 4, (
                    f"Expected text|x1,y1,x2,y2 when box=True:\n{ocr_box}"
                )
                # Verify closed-loop mouse_action after='ocr' and UIA unreadable field presence
                ma_ocr_txt = _text(
                    await session.call_tool(
                        "mouse_action",
                        {
                            "action": "move",
                            "x": 100,
                            "y": 100,
                            "hwnd": hwnd,
                            "coord_space": "relative",
                            "wait_idle_ms": 0,
                            "after": "ocr",
                            "settle_ms": 10,
                        },
                    )
                )
                assert ma_ocr_txt.startswith("OK\nOCR lang="), f"Unexpected mouse_action after='ocr': {ma_ocr_txt!r}"
                import uia_ocr as uia_mod
                obs_raw = uia_mod.inspect_window_uia(hwnd, max_nodes=20)
                assert "unreadable" in obs_raw and isinstance(obs_raw["unreadable"], int), (
                    f"Missing unreadable field in inspect_window_uia: {obs_raw.keys()}"
                )
                print(
                    f"[PASS] screenshot (WebP + region=200x100) + read_ocr "
                    f"(compact={len(ocr_text)}B, delta={len(ocr_delta)}B in {ocr2_ms:.1f}ms, after=ocr ok)"
                )

                # 7. emergency_stop & resume_control
                stopped = json.loads(_text(await session.call_tool("emergency_stop", {})))
                assert stopped["stopped"] is True
                blocked = await session.call_tool("clipboard", {"action": "read"})
                assert blocked.is_error, "Expected action to be rejected during emergency stop"
                resumed = json.loads(_text(await session.call_tool("resume_control", {})))
                assert resumed["stopped"] is False
                print("[PASS] emergency_stop / resume_control")

                # 8. clipboard round-trip (preserving original clipboard content)
                orig_clip = _text(await session.call_tool("clipboard", {"action": "read"}))
                try:
                    sample = "windows-desktop-lite-验证-OK"
                    write_ack = _text(await session.call_tool("clipboard", {"action": "write", "text": sample}))
                    assert write_ack == "OK", f"Unexpected clipboard write ack: {write_ack!r}"
                    got = _text(await session.call_tool("clipboard", {"action": "read"}))
                    assert got == sample, f"Clipboard mismatch: {got!r}"
                    print("[PASS] clipboard read/write round-trip")
                finally:
                    await session.call_tool("clipboard", {"action": "write", "text": orig_clip})

                # 9. overlay auto-hide regression + window-level glow + click flash + UIA _ref_cache eviction bound
                import overlay as activity_overlay
                import uia_ocr as uia_mod
                import win_api as win_mod

                # Verify _ref_cache evicts oldest entries when exceeding _MAX_CACHED_WINDOWS
                with uia_mod._cache_lock:
                    uia_mod._ref_cache.clear()
                    for fake_hwnd in range(1, uia_mod._MAX_CACHED_WINDOWS + 4):
                        uia_mod._ref_cache[fake_hwnd] = {"e1": {"element": None}}
                uia_mod.inspect_window_uia(hwnd, max_nodes=20)
                with uia_mod._cache_lock:
                    assert len(uia_mod._ref_cache) <= uia_mod._MAX_CACHED_WINDOWS, (
                        f"_ref_cache exceeded cap: {len(uia_mod._ref_cache)} > {uia_mod._MAX_CACHED_WINDOWS}"
                    )
                    assert 1 not in uia_mod._ref_cache and hwnd in uia_mod._ref_cache, (
                        "Oldest hwnd was not evicted from _ref_cache"
                    )

                ov = activity_overlay.ActivityOverlay(linger_s=0.25)
                try:
                    # Fast call: end_activity happens before UI thread processes _WM_APP_SHOW
                    ov.begin_activity("fast-call")
                    ov.end_activity()
                    time.sleep(0.1)
                    assert ov._visible is True, "Overlay should show for fast call"
                    time.sleep(0.45)
                    assert ov._visible is False, f"Overlay stuck visible after fast call (deadline={ov._hide_deadline})"

                    # Immediate hide_now race: begin_activity immediately followed by hide_now
                    ov.begin_activity("cancelled-call")
                    ov.hide_now()
                    time.sleep(0.15)
                    assert ov._visible is False, "Overlay re-appeared after hide_now()"

                    # Back-to-back calls: stays visible across gap < linger_s, then auto-hides
                    ov.begin_activity("step-1")
                    ov.end_activity()
                    time.sleep(0.1)
                    ov.begin_activity("step-2")
                    time.sleep(0.25)
                    assert ov._visible is True, "Overlay hid while second call was still active"
                    ov.end_activity()
                    time.sleep(0.45)
                    assert ov._visible is False, "Overlay failed to auto-hide after second call"

                    # Window-level glow + virtual cursor (native dsh-cua-animator when installed) + auto-hide
                    win_info_ov = win_mod.window_info(hwnd)
                    assert win_info_ov is not None
                    wl, wt_, wr, wb = win_info_ov["rect"]
                    wcx, wcy = (wl + wr) // 2, (wt_ + wb) // 2
                    ov.begin_activity("win-target", target_hwnd=hwnd)
                    ov.move_cursor(wcx, wcy, click=True, kind="click", hwnd=hwnd)
                    time.sleep(0.08)
                    assert ov._init_ok is True, "Overlay failed to initialize 7 layered windows"
                    assert ov._visible is True, "Window-level overlay should be visible"
                    ov_wda_hwnd = ct.windll.user32.FindWindowW(activity_overlay.OVERLAY_CLASS_NAME, None)
                    assert ov_wda_hwnd, "Expected GeminiComputerUseOverlay HWND"
                    ov_aff = wt.DWORD(0)
                    assert ct.windll.user32.GetWindowDisplayAffinity(wt.HWND(ov_wda_hwnd), ct.byref(ov_aff))
                    assert ov_aff.value == 0x11, (
                        f"Overlay missing WDA_EXCLUDEFROMCAPTURE: got 0x{ov_aff.value:x}"
                    )
                    assert ov._cursor_visible is True, "Virtual cursor should be visible during glide"
                    if ov._native_animator.available:
                        assert ov._cursor_backend == "native", (
                            f"Expected native animator backend, got {ov._cursor_backend!r}"
                        )
                    time.sleep(0.24)
                    assert ov._cursor_pos == (wcx, wcy), f"Virtual cursor did not reach target: {ov._cursor_pos}"
                    ov.end_activity()
                    time.sleep(0.5)
                    assert ov._visible is False, "Window-level overlay failed to auto-hide"
                    assert ov._flash_visible is False, "Click pulse window failed to auto-hide"
                    assert ov._cursor_visible is False, "Virtual cursor failed to auto-hide"

                    # Standalone virtual cursor glide + immediate hide_now() + auto-hide
                    ov.move_cursor(wcx + 20, wcy + 20, click=True, kind="uia:invoke", hwnd=hwnd)
                    time.sleep(0.06)
                    assert ov._cursor_visible is True, "Standalone virtual cursor should be visible"
                    ov.hide_now()
                    time.sleep(0.1)
                    assert ov._cursor_visible is False, "Virtual cursor remained visible after hide_now()"

                    ov.move_cursor(wcx - 20, wcy - 20, click=False, kind="move", hwnd=hwnd)
                    time.sleep(0.28)
                    assert ov._cursor_pos == (wcx - 20, wcy - 20), (
                        f"Standalone cursor glide missed target: {ov._cursor_pos}"
                    )
                    time.sleep(0.45)
                    assert ov._cursor_visible is False, "Standalone virtual cursor failed to auto-hide"

                    # PIL fallback verification when native animator is explicitly disabled
                    prev_native_env = os.environ.get("DESKTOP_LITE_NATIVE_ANIMATOR")
                    os.environ["DESKTOP_LITE_NATIVE_ANIMATOR"] = "0"
                    ov_pil = activity_overlay.ActivityOverlay(linger_s=0.25)
                    try:
                        ov_pil.move_cursor(240, 200, click=True, kind="click")
                        time.sleep(0.06)
                        assert ov_pil._cursor_visible is True, "PIL fallback cursor should be visible"
                        assert ov_pil._cursor_backend == "pil", (
                            f"Expected PIL fallback backend, got {ov_pil._cursor_backend!r}"
                        )
                        time.sleep(0.26)
                        assert ov_pil._cursor_pos == (240, 200), (
                            f"PIL fallback cursor missed target: {ov_pil._cursor_pos}"
                        )
                        ov_pil.hide_now()
                        time.sleep(0.1)
                        assert ov_pil._cursor_visible is False, "PIL fallback cursor did not hide"
                    finally:
                        ov_pil.close()
                        if prev_native_env is None:
                            os.environ.pop("DESKTOP_LITE_NATIVE_ANIMATOR", None)
                        else:
                            os.environ["DESKTOP_LITE_NATIVE_ANIMATOR"] = prev_native_env
                    print(
                        f"[PASS] overlay auto-hide (fast call + hide_now race + back-to-back + window-level + virtual cursor={ov._cursor_backend} + pil fallback)"
                    )
                finally:
                    ov.close()

                # 10. Phase 3: Coordinate mapping & resize invalidation
                info_before = win_mod.window_info(hwnd)
                assert info_before is not None
                orig_l, orig_t = info_before["rect"][0], info_before["rect"][1]
                orig_w, orig_h = info_before["width"], info_before["height"]

                cap_s = win_mod.capture_image(hwnd, max_edge=240, fmt="webp")
                enc_w, enc_h = cap_s["encoded_size"]
                sx, sy = win_mod.resolve_point(enc_w // 2, enc_h // 2, hwnd=hwnd, coord_space="screenshot")
                assert abs(sx - (orig_l + orig_w // 2)) <= 3 and abs(sy - (orig_t + orig_h // 2)) <= 3, (
                    f"Screenshot coord mapping drift: got {(sx, sy)} vs expected {(orig_l + orig_w // 2, orig_t + orig_h // 2)}"
                )
                rx, ry = win_mod.resolve_point(500, 500, hwnd=hwnd, coord_space="relative")
                assert abs(rx - (orig_l + orig_w // 2)) <= 2 and abs(ry - (orig_t + orig_h // 2)) <= 2, (
                    f"Relative coord mapping drift: got {(rx, ry)}"
                )

                # Translate window without resizing -> old screenshot mapping tracks new origin
                ct.windll.user32.MoveWindow(hwnd, orig_l + 40, orig_t + 30, orig_w, orig_h, True)
                time.sleep(0.06)
                sx_moved, sy_moved = win_mod.resolve_point(enc_w // 2, enc_h // 2, hwnd=hwnd, coord_space="screenshot")
                assert abs(sx_moved - (orig_l + 40 + orig_w // 2)) <= 3 and abs(sy_moved - (orig_t + 30 + orig_h // 2)) <= 3, (
                    f"Translated window mapping failed: got {(sx_moved, sy_moved)}"
                )

                # Out-of-bounds screenshot coordinate -> INVALID_ARGUMENT
                try:
                    win_mod.resolve_point(enc_w + 5, 10, hwnd=hwnd, coord_space="screenshot")
                    raise AssertionError("Expected INVALID_ARGUMENT for out-of-bounds screenshot coord")
                except ValueError as exc:
                    assert "INVALID_ARGUMENT" in str(exc), f"Unexpected error: {exc}"

                # Uncaptured hwnd -> SCREENSHOT_REQUIRED
                try:
                    win_mod.resolve_point(10, 10, hwnd=99999999, coord_space="screenshot")
                    raise AssertionError("Expected SCREENSHOT_REQUIRED for uncaptured hwnd")
                except ValueError as exc:
                    assert "SCREENSHOT_REQUIRED" in str(exc), f"Unexpected error: {exc}"

                # Resize window -> WINDOW_CHANGED
                ct.windll.user32.MoveWindow(hwnd, orig_l, orig_t, orig_w + 24, orig_h + 16, True)
                time.sleep(0.06)
                try:
                    win_mod.resolve_point(10, 10, hwnd=hwnd, coord_space="screenshot")
                    raise AssertionError("Expected WINDOW_CHANGED after window resize")
                except ValueError as exc:
                    assert "WINDOW_CHANGED" in str(exc), f"Unexpected error: {exc}"
                finally:
                    ct.windll.user32.MoveWindow(hwnd, orig_l, orig_t, orig_w, orig_h, True)
                    time.sleep(0.05)
                print("[PASS] coord_space mapping (screenshot + relative + translate + resize/bounds/missing guards)")

                # 11. Phase 3: Input gap yielding + synthetic self-exemption
                idle_val = win_mod.idle_input_ms()
                assert isinstance(idle_val, int) and idle_val >= 0, f"Invalid idle_input_ms: {idle_val}"
                win_mod.wait_for_input_gap(quiet_ms=0, max_wait_ms=50)

                orig_idle_fn = win_mod.idle_input_ms
                try:
                    win_mod.idle_input_ms = lambda: 10  # type: ignore[assignment]
                    try:
                        win_mod.wait_for_input_gap(quiet_ms=500, max_wait_ms=150, poll_ms=25)
                        raise AssertionError("Expected USER_ACTIVE when user input is active")
                    except RuntimeError as exc:
                        assert "USER_ACTIVE" in str(exc), f"Unexpected error: {exc}"
                finally:
                    win_mod.idle_input_ms = orig_idle_fn  # type: ignore[assignment]

                # Verify synthetic input self-exemption does not block back-to-back calls
                win_mod._mark_synthetic_input()
                with win_mod._input_tick_lock:
                    synth_tick = win_mod._last_synthetic_tick
                assert synth_tick is not None
                orig_get_lii = win_mod._get_last_input_info
                try:
                    def _fake_lii(ptr) -> int:
                        ptr._obj.dwTime = synth_tick
                        return 1
                    win_mod._get_last_input_info = _fake_lii  # type: ignore[assignment]
                    assert win_mod.idle_input_ms() >= 60000, "Synthetic input should be exempted from idle check"
                finally:
                    win_mod._get_last_input_info = orig_get_lii  # type: ignore[assignment]
                # Verify DESKTOP_LITE_INPUT_GAP_MS env override & capture_image webp_method/env
                prev_gap_env = os.environ.get("DESKTOP_LITE_INPUT_GAP_MS")
                prev_webp_env = os.environ.get("DESKTOP_LITE_WEBP_METHOD")
                try:
                    os.environ["DESKTOP_LITE_INPUT_GAP_MS"] = "0"
                    assert win_mod.default_input_gap_ms() == 0
                    orig_idle_fn2 = win_mod.idle_input_ms
                    try:
                        win_mod.idle_input_ms = lambda: 5  # type: ignore[assignment]
                        win_mod.wait_for_input_gap(quiet_ms=None, max_wait_ms=20)
                    finally:
                        win_mod.idle_input_ms = orig_idle_fn2  # type: ignore[assignment]
                    os.environ["DESKTOP_LITE_INPUT_GAP_MS"] = "75"
                    assert win_mod.default_input_gap_ms() == 75

                    os.environ["DESKTOP_LITE_WEBP_METHOD"] = "0"
                    assert win_mod.default_webp_method() == 0
                    cap_m0 = win_mod.capture_image(hwnd, max_edge=240, fmt="webp", webp_method=0)
                    assert cap_m0["mime"] == "image/webp" and len(cap_m0["bytes"]) > 30
                finally:
                    if prev_gap_env is None:
                        os.environ.pop("DESKTOP_LITE_INPUT_GAP_MS", None)
                    else:
                        os.environ["DESKTOP_LITE_INPUT_GAP_MS"] = prev_gap_env
                    if prev_webp_env is None:
                        os.environ.pop("DESKTOP_LITE_WEBP_METHOD", None)
                    else:
                        os.environ["DESKTOP_LITE_WEBP_METHOD"] = prev_webp_env
                print("[PASS] input gap (idle_input_ms + USER_ACTIVE + quiet_ms=0 + env override + synthetic exemption + webp_method)")

                # 12. Phase 3: UIA delta bloat fallback + unreadable header + restore_bg
                fake_hwnd_dsl = 77777777
                base_win = {"hwnd": fake_hwnd_dsl, "process": "demo.exe", "rect": [0, 0, 400, 300], "title": "Demo"}
                obs1 = {
                    "window": base_win,
                    "count": 3,
                    "truncated": False,
                    "unreadable": 0,
                    "elements": [
                        {"ref": "e1", "type": "Button", "name": "OldA", "rect": [0, 0, 10, 10], "enabled": True},
                        {"ref": "e2", "type": "Button", "name": "OldB", "rect": [0, 0, 10, 10], "enabled": True},
                        {"ref": "e3", "type": "Button", "name": "OldC", "rect": [0, 0, 10, 10], "enabled": True},
                    ],
                }
                obs2 = {
                    "window": base_win,
                    "count": 3,
                    "truncated": False,
                    "unreadable": 2,
                    "elements": [
                        {"ref": "e1", "type": "Button", "name": "NewA", "rect": [10, 10, 20, 20], "enabled": True},
                        {"ref": "e2", "type": "Button", "name": "NewB", "rect": [10, 10, 20, 20], "enabled": True},
                        {"ref": "e4", "type": "Button", "name": "NewD", "rect": [10, 10, 20, 20], "enabled": True},
                    ],
                }
                try:
                    uia_mod.format_uia_dsl(obs1, delta=True)
                    dsl2 = uia_mod.format_uia_dsl(obs2, delta=True)
                    assert "[delta]" not in dsl2, f"Expected full-tree fallback when delta bloats:\n{dsl2}"
                    assert "unreadable=2" in dsl2.splitlines()[0], f"Expected unreadable=2 in header:\n{dsl2}"
                finally:
                    with uia_mod._cache_lock:
                        uia_mod._dsl_prev.pop(fake_hwnd_dsl, None)

                restore_bg_ack = _text(await session.call_tool("set_window_state", {"hwnd": hwnd, "state": "restore_bg"}))
                assert restore_bg_ack in (
                    f"OK hwnd={hwnd} restore_bg",
                    f"OK hwnd={hwnd} restore_bg fg_changed=1",
                ), f"Unexpected restore_bg output: {restore_bg_ack!r}"
                print(f"[PASS] uia delta bloat fallback + unreadable header + restore_bg ({restore_bg_ack})")

                # 13. Virtual cursor UIA center metadata + shared multi-process Esc StopGuard
                obs_u = uia_mod.inspect_window_uia(hwnd, max_nodes=20)
                local_edit_ref = next(
                    (el["ref"] for el in obs_u["elements"] if el["type"] == "Edit"),
                    None,
                )
                assert local_edit_ref is not None, f"Edit ref not found in direct UIA inspect: {obs_u}"
                uia_res = uia_mod.uia_action(hwnd, local_edit_ref, "set_value", value="hello-cursor")
                assert "rect" in uia_res and "center" in uia_res, f"uia_action missing rect/center: {uia_res}"
                cx, cy = uia_res["center"]
                r = uia_res["rect"]
                assert r[2] > r[0] and r[3] > r[1] and r[0] <= cx <= r[2] and r[1] <= cy <= r[3], (
                    f"Invalid uia_action center {uia_res['center']} for rect {r}"
                )

                sg1 = win_mod.StopGuard()
                sg2 = win_mod.StopGuard()
                try:
                    ok1 = sg1.start()
                    ok2 = sg2.start()
                    assert ok1 is True and ok2 is True, f"Dual StopGuard conflict: sg1={ok1}, sg2={ok2}"
                    assert sg1._mode == "ll_hook" and sg2._mode == "ll_hook", (
                        f"Expected WH_KEYBOARD_LL mode: sg1={sg1._mode}, sg2={sg2._mode}"
                    )
                    hits = []
                    sg1.set_on_stop(lambda: hits.append("sg1"))
                    sg2.set_on_stop(lambda: hits.append("sg2"))
                    sg1.stop()
                    sg2.stop()
                    assert sg1.is_stopped and sg2.is_stopped and hits == ["sg1", "sg2"]
                    sg1.resume()
                    sg2.resume()
                    assert not sg1.is_stopped and not sg2.is_stopped
                finally:
                    sg1.close()
                    sg2.close()
                print(f"[PASS] uia_action rect/center ({uia_res['center']}) + dual shared Esc StopGuard (ll_hook)")

                # 14. DSH-style PostMessage mouse click/move/scroll: zero physical cursor movement
                obs_pmv2 = _text(await session.call_tool(
                    "observe_window", {"hwnd": hwnd, "max_nodes": 40, "delta": False}
                ))
                btn_cx = btn_cy = None
                for ln in obs_pmv2.splitlines():
                    parts = ln.split("|")
                    if len(parts) >= 4 and parts[1] == "btn" and parts[2] == "RunAction":
                        xy = parts[3].split(",")
                        btn_cx, btn_cy = int(xy[0]), int(xy[1])
                        break
                assert btn_cx is not None and btn_cy is not None, f"Button missing in MCP observe_window:\n{obs_pmv2}"
                win_rect_pmv2 = None
                wins_pmv2 = _text(await session.call_tool("list_windows", {}))
                for ln in wins_pmv2.splitlines()[1:]:
                    if ln.startswith(f"{hwnd}|"):
                        win_rect_pmv2 = [int(v) for v in ln.split("|")[3].split(",")]
                        break
                assert win_rect_pmv2 is not None, f"Window missing in MCP list_windows:\n{wins_pmv2}"

                test_win.clicked.clear()
                test_win.wheel_received.clear()
                test_win.mousemove_received.clear()

                p_before = wt.POINT()
                p_after = wt.POINT()
                ct.windll.user32.GetCursorPos(ct.byref(p_before))
                click_ack = _text(await session.call_tool(
                    "mouse_action",
                    {"action": "click", "x": btn_cx, "y": btn_cy, "hwnd": hwnd, "wait_idle_ms": 0},
                ))
                assert click_ack == "OK", f"Unexpected mouse_action click ack: {click_ack!r}"
                assert test_win.clicked.wait(timeout=2.0), (
                    f"PostMessage mouse_click did not trigger Button WM_COMMAND "
                    f"(hwnd={hwnd}, btn={(btn_cx, btn_cy)}, win_rect={win_rect_pmv2}, "
                    f"fg={ct.windll.user32.GetForegroundWindow()}, cur={(p_before.x, p_before.y)})"
                )

                move_ack = _text(await session.call_tool(
                    "mouse_action",
                    {"action": "move", "x": 900, "y": 900, "hwnd": hwnd, "coord_space": "relative", "wait_idle_ms": 0},
                ))
                assert move_ack == "OK"
                assert test_win.mousemove_received.wait(timeout=2.0), "PostMessage mouse_move did not deliver WM_MOUSEMOVE"

                scroll_ack = _text(await session.call_tool(
                    "mouse_action",
                    {"action": "scroll", "delta": -3, "x": 900, "y": 900, "hwnd": hwnd, "coord_space": "relative", "wait_idle_ms": 0},
                ))
                assert scroll_ack == "OK"
                assert test_win.wheel_received.wait(timeout=2.0), "PostMessage mouse_scroll did not deliver WM_MOUSEWHEEL"

                ct.windll.user32.GetCursorPos(ct.byref(p_after))
                if not (win_rect_pmv2[0] <= p_before.x <= win_rect_pmv2[2] and win_rect_pmv2[1] <= p_before.y <= win_rect_pmv2[3]):
                    assert not (win_rect_pmv2[0] <= p_after.x <= win_rect_pmv2[2] and win_rect_pmv2[1] <= p_after.y <= win_rect_pmv2[3]), (
                        f"PostMessage mouse actions warped physical cursor into test window: {(p_before.x, p_before.y)} -> {(p_after.x, p_after.y)}"
                    )
                print(f"[PASS] window-message mouse click/move/scroll (physical cursor untouched: {(p_before.x, p_before.y)} -> {(p_after.x, p_after.y)})")

                # 15. DSH rc.3 parity: CoreWindow/cloaked filter + interrupted drag/click/chord release guards
                assert win_mod._is_excluded_window_class("Windows.UI.Core.CoreWindow")
                assert win_mod._is_excluded_window_class("windows.ui.core.corewindow")
                assert win_mod._is_excluded_window_class("GeminiComputerUseOverlay")
                live_wins = win_mod.list_windows()
                assert all(
                    w["class_name"].casefold() != "windows.ui.core.corewindow"
                    and not win_mod._is_window_cloaked(w["hwnd"])
                    for w in live_wins
                ), f"Excluded CoreWindow or cloaked window leaked into list_windows: {live_wins}"

                # Interrupted PostMessage drag must unwind WM_LBUTTONUP at last reached point, not unreached x2/y2.
                posted_log: list[tuple[int, int, int, int]] = []
                sg_drag = win_mod.StopGuard()
                orig_resolve = win_mod._resolve_mouse_recipient
                orig_post = win_mod._post_msg
                orig_s2c = win_mod._screen_to_client
                try:
                    win_mod._resolve_mouse_recipient = lambda x, y, hwnd=None, **kw: (9999, int(x), int(y))

                    def _fake_s2c(_h: int, pt_ptr: Any) -> int:
                        return 1

                    def _fake_post(h: int, msg: int, wp: int, lp: int) -> int:
                        posted_log.append((int(h), int(msg), int(wp), int(lp)))
                        # Trigger emergency stop after 2nd drag step WM_MOUSEMOVE with MK_LBUTTON
                        if msg == win_mod._WM_MOUSEMOVE and wp == 0x0001 and sum(
                            1 for _, m, w, _ in posted_log if m == win_mod._WM_MOUSEMOVE and w == 0x0001
                        ) == 2:
                            sg_drag.stop()
                        return 1

                    win_mod._screen_to_client = _fake_s2c
                    win_mod._post_msg = _fake_post
                    drag_stopped = False
                    try:
                        win_mod.mouse_drag(10, 10, 110, 10, steps=10, hwnd=9999, stop_guard=sg_drag)
                    except RuntimeError as exc:
                        drag_stopped = "Emergency stop" in str(exc)
                    assert drag_stopped, f"Expected StopGuard to abort drag, posted={posted_log}"
                    up_entries = [e for e in posted_log if e[1] == 0x0202]
                    assert len(up_entries) == 1, f"Expected single WM_LBUTTONUP on abort: {posted_log}"
                    up_x = up_entries[0][3] & 0xFFFF
                    assert up_x == 30, f"Expected WM_LBUTTONUP at last reached x=30 (not 110), got x={up_x}"
                finally:
                    win_mod._resolve_mouse_recipient = orig_resolve
                    win_mod._post_msg = orig_post
                    win_mod._screen_to_client = orig_s2c

                # Partial SendInput in press_keys must send reverse LIFO ups for delivered downs.
                sent_batches: list[list[tuple[int, int]]] = []
                orig_send_input = win_mod._send_input
                try:
                    def _fake_send_input(count: int, arr: Any, _size: int) -> int:
                        batch = [(int(arr[i].data.key.key), int(arr[i].data.key.flags)) for i in range(count)]
                        sent_batches.append(batch)
                        return 2 if len(sent_batches) == 1 else count

                    win_mod._send_input = _fake_send_input
                    chord_failed = False
                    try:
                        win_mod.press_keys("ctrl+shift+a")
                    except RuntimeError as exc:
                        chord_failed = "delivered 2/6" in str(exc)
                    assert chord_failed, f"Expected partial SendInput RuntimeError, batches={sent_batches}"
                    assert len(sent_batches) == 2, f"Expected recovery release batch, got {sent_batches}"
                    # Ctrl (0x11) and Shift (0x10) were pressed -> release Shift then Ctrl
                    assert [vk for vk, _ in sent_batches[1]] == [0x10, 0x11], f"Wrong LIFO release order: {sent_batches[1]}"
                    assert all(flags & win_mod._KEY_UP for _, flags in sent_batches[1]), f"Expected KEYEVENTF_KEYUP: {sent_batches[1]}"
                finally:
                    win_mod._send_input = orig_send_input

                print(f"[PASS] CoreWindow/cloaked filter ({len(live_wins)} visible) + interrupted drag/chord LIFO release")

                print("ALL 15 E2E CHECKS PASSED")
    finally:
        test_win.close()


if __name__ == "__main__":
    asyncio.run(run_tests())

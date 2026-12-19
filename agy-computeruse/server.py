"""Ultra-lightweight Windows desktop control MCP server (pure stdio, zero installer)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any, Literal

# Allow direct execution from any cwd without PYTHONPATH setup.
_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

import overlay as activity_overlay
import uia_ocr
import win_api

logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

stop_guard = win_api.StopGuard()
overlay = activity_overlay.ActivityOverlay()
stop_guard.set_on_stop(overlay.hide_now)

_QUIET_TOOLS = frozenset({"get_status", "resume_control"})


async def _overlay_middleware(ctx: Any, call_next: Any) -> Any:
    if getattr(ctx, "method", None) != "tools/call":
        return await call_next(ctx)
    params = getattr(ctx, "params", None) or {}
    tool_name = str(params.get("name") or "")
    if tool_name == "emergency_stop":
        overlay.hide_now()
        return await call_next(ctx)
    if not tool_name or tool_name in _QUIET_TOOLS:
        return await call_next(ctx)
    arguments = params.get("arguments")
    target_hwnd: int | None = None
    if isinstance(arguments, dict):
        raw_hwnd = arguments.get("hwnd")
        if isinstance(raw_hwnd, int) and not isinstance(raw_hwnd, bool):
            target_hwnd = raw_hwnd
    overlay.begin_activity(target_hwnd=target_hwnd)
    try:
        return await call_next(ctx)
    finally:
        overlay.end_activity()


_TRIVIAL_DEFAULTS = frozenset({"", ".", "*"})
_SLIM_TOOLS_CACHE: dict[tuple[str, ...], list[Any]] = {}


def _is_trivial_default(v: Any) -> bool:
    if v is None or v is False:
        return True
    if isinstance(v, int) and not isinstance(v, bool) and v == 0:
        return True
    return isinstance(v, str) and v in _TRIVIAL_DEFAULTS


def _slim_schema(node: Any) -> Any:
    """Recursively strip redundant JSON Schema 'title' and trivial defaults, and fold nullable anyOf."""
    if isinstance(node, list):
        return [_slim_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    working = node
    any_of = working.get("anyOf")
    if isinstance(any_of, list) and len(any_of) == 2:
        non_null = [b for b in any_of if not (isinstance(b, dict) and b == {"type": "null"})]
        if len(non_null) == 1 and isinstance(non_null[0], dict):
            merged = dict(non_null[0])
            for k, v in working.items():
                if k != "anyOf":
                    merged[k] = v
            working = merged

    out: dict[str, Any] = {}
    for k, v in working.items():
        if k == "title":
            continue
        if k == "default" and _is_trivial_default(v):
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {prop_name: _slim_schema(prop_schema) for prop_name, prop_schema in v.items()}
        elif k in ("$defs", "definitions") and isinstance(v, dict):
            out[k] = {def_name: _slim_schema(def_schema) for def_name, def_schema in v.items()}
        else:
            out[k] = _slim_schema(v)
    return out


async def _slim_tools_middleware(ctx: Any, call_next: Any) -> Any:
    """Shrink and cache tools/list payloads (drop outputSchema/title/trivial defaults)."""
    result = await call_next(ctx)
    if getattr(ctx, "method", None) != "tools/list":
        return result
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        raw_tools = result["tools"]
        cache_key = tuple(str(t.get("name", "")) if isinstance(t, dict) else "" for t in raw_tools)
        cached = _SLIM_TOOLS_CACHE.get(cache_key)
        if cached is None:
            slim_tools: list[Any] = []
            for tool in raw_tools:
                if isinstance(tool, dict):
                    slim_tool = {k: v for k, v in tool.items() if k != "outputSchema"}
                    if isinstance(slim_tool.get("inputSchema"), dict):
                        slim_tool["inputSchema"] = _slim_schema(slim_tool["inputSchema"])
                    slim_tools.append(slim_tool)
                else:
                    slim_tools.append(tool)
            _SLIM_TOOLS_CACHE[cache_key] = slim_tools
            cached = slim_tools
        return {**result, "tools": list(cached)}
    return result


server = MCPServer(
    name="agy-computeruse",
    title="agy-computeruse",
    version="1.0.0",
    middleware=[_overlay_middleware, _slim_tools_middleware],
    instructions=(
        "Local Windows desktop MCP. Minimize turns: skip list_windows when title_contains/process is known; "
        "pass after='observe'|'ocr'|'screenshot' on action tools (batch_actions/uia_action/click_text/mouse_action/keyboard_action/set_window_state) "
        "to get updated UI in 1 turn; batch multi-step GUI work with batch_actions and file work with search_files/read_files_batch. "
        "Prefer observe_window + uia_action (fallback: click_text/read_ocr, or screenshot + coord_space='screenshot'). "
        "Press Esc anytime for emergency stop."
    ),
)


def _check_stop() -> None:
    if stop_guard.is_stopped:
        raise ToolError("Emergency stop is active (Esc pressed). Call resume_control to continue.")


def _wait_input_gap(wait_idle_ms: int | None = None) -> None:
    try:
        win_api.wait_for_input_gap(quiet_ms=wait_idle_ms, stop_guard=stop_guard)
    except RuntimeError as exc:
        raise ToolError(str(exc)) from exc


def _json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def _text_and_image(text: str, raw_bytes: bytes, mime: str) -> list[TextContent | ImageContent]:
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return [
        TextContent(type="text", text=text),
        ImageContent(type="image", data=b64, mimeType=mime),
    ]


def _resolve_target_hwnd(
    hwnd: int | None,
    title_contains: str | None,
    process: str | None,
    full_screen: bool = False,
) -> int | None:
    if not full_screen and (hwnd is not None or title_contains or process):
        return win_api.resolve_window(hwnd, title_contains, process)["hwnd"]
    return None


def _format_img_meta(cap: dict[str, Any]) -> str:
    return (
        f"IMG {cap['origin'][0]},{cap['origin'][1]} "
        f"{cap['original_size'][0]}x{cap['original_size'][1]}->"
        f"{cap['encoded_size'][0]}x{cap['encoded_size'][1]} s={cap['scale']:.3f}"
    )


def warmup_engines() -> None:
    """Pre-warm UIA COM apartment, WinRT OCR engine, and Pillow WebP encoder."""
    try:
        uia_ocr.run_uia(uia_ocr._get_uia)
    except Exception:
        pass
    try:
        uia_ocr._get_ocr_engine()
    except Exception:
        pass
    try:
        from io import BytesIO
        from PIL import Image

        buf = BytesIO()
        Image.new("RGB", (2, 2)).save(buf, format="WEBP", quality=58, method=0)
    except Exception:
        pass


_AfterMode = Literal["observe", "ocr", "screenshot"]


async def _append_after_state(
    ack: str,
    after: _AfterMode | None,
    target_hwnd: int | None,
    settle_ms: int = 80,
) -> str | list[TextContent | ImageContent]:
    if not after:
        return ack
    delay = max(0, min(2000, int(settle_ms)))
    if delay > 0:
        await asyncio.sleep(delay / 1000.0)
    if after == "observe":
        def _obs() -> str:
            obs_hwnd = target_hwnd
            if obs_hwnd is None:
                obs_hwnd = win_api.foreground_hwnd() or None
            if obs_hwnd is None:
                raise ValueError("No target or foreground window available for after='observe'.")
            obs = uia_ocr.inspect_window_uia(obs_hwnd)
            return uia_ocr.format_uia_dsl(obs, delta=True)

        dsl = await uia_ocr.run_uia_async(_obs)
        return f"{ack}\n{dsl}"
    if after == "ocr":
        def _ocr() -> str:
            ocr_hwnd = target_hwnd
            if ocr_hwnd is not None:
                info = win_api.window_info(ocr_hwnd)
                if not info or info["minimized"]:
                    ocr_hwnd = None
            else:
                fg = win_api.foreground_hwnd() or None
                if fg is not None:
                    info = win_api.window_info(fg)
                    if info and not info["minimized"]:
                        ocr_hwnd = fg
            if ocr_hwnd is None:
                overlay.clear_native_pointer_for_capture()
            res = uia_ocr.read_ocr(ocr_hwnd)
            return uia_ocr.format_ocr_dsl(res, hwnd=ocr_hwnd, delta=True, box=False)

        ocr_dsl = await asyncio.to_thread(_ocr)
        return f"{ack}\n{ocr_dsl}"
    if after == "screenshot":
        def _cap() -> dict[str, Any]:
            cap_hwnd = target_hwnd
            if cap_hwnd is not None:
                info = win_api.window_info(cap_hwnd)
                if not info or info["minimized"]:
                    cap_hwnd = None
            if cap_hwnd is None:
                overlay.clear_native_pointer_for_capture()
            return win_api.capture_image(cap_hwnd, max_edge=800, fmt="webp", quality=58)

        cap = await asyncio.to_thread(_cap)
        return _text_and_image(f"{ack}\n{_format_img_meta(cap)}", cap["bytes"], cap["mime"])
    raise ValueError(f"Unsupported after={after!r} (expected 'observe', 'ocr', or 'screenshot').")


@server.tool()
async def get_status() -> str:
    """Screen size, foreground window, OCR status, and stop state."""
    def _run() -> dict[str, Any]:
        w, h = win_api.screen_size()
        fg = win_api.window_info(win_api.foreground_hwnd())
        return {
            "server": "agy-computeruse",
            "screen": [w, h],
            "stopped": stop_guard.is_stopped,
            "esc_hotkey_active": stop_guard.hotkey_registered,
            "ocr": uia_ocr.ocr_status(),
            "foreground_window": fg,
        }
    return _json(await asyncio.to_thread(_run))


@server.tool()
async def emergency_stop() -> str:
    """Halt all actions until resume_control."""
    stop_guard.stop()
    return _json({"stopped": True})


@server.tool()
async def resume_control() -> str:
    """Clear emergency stop."""
    stop_guard.resume()
    return _json({"stopped": False})


@server.tool()
async def list_windows(include_untitled: bool = False) -> str:
    """List visible top-level windows (hwnd|process|title|rect|flags)."""
    windows = await asyncio.to_thread(win_api.list_windows, include_untitled)
    rows = [f"WINS count={len(windows)}"]
    for w in windows:
        title = w["title"].replace("\r", " ").replace("\n", " ").replace("|", "/").strip()
        r = w["rect"]
        flags: list[str] = []
        if w.get("foreground"):
            flags.append("fg")
        if w.get("maximized"):
            flags.append("max")
        if w.get("minimized"):
            flags.append("min")
        line = f"{w['hwnd']}|{w['process']}|{title}|{r[0]},{r[1]},{r[2]},{r[3]}"
        if flags:
            line += "|" + ",".join(flags)
        rows.append(line)
    return "\n".join(rows)


@server.tool()
async def set_window_state(
    state: Literal["focus", "minimize", "maximize", "restore", "restore_bg", "close"],
    hwnd: int | None = None,
    title_contains: str | None = None,
    process: str | None = None,
    wait_idle_ms: int | None = None,
    after: _AfterMode | None = None,
    settle_ms: int = 80,
) -> str | list[TextContent | ImageContent]:
    """Change window state (focus/minimize/maximize/restore/restore_bg/close); optional after."""
    _check_stop()
    def _run() -> tuple[int, str]:
        if state == "focus":
            _wait_input_gap(wait_idle_ms)
        target = win_api.resolve_window(hwnd, title_contains, process)
        target_hwnd = target["hwnd"]
        res = win_api.set_window_state(target_hwnd, state)
        suffix = " fg_changed=1" if state == "restore_bg" and res.get("foreground_changed") else ""
        return target_hwnd, f"OK hwnd={target_hwnd} {state}{suffix}"
    target_hwnd, ack = await asyncio.to_thread(_run)
    after_hwnd = None if state in ("minimize", "close") else target_hwnd
    return await _append_after_state(ack, after, after_hwnd, settle_ms=settle_ms)


@server.tool()
async def observe_window(
    hwnd: int | None = None,
    title_contains: str | None = None,
    process: str | None = None,
    max_nodes: int = 120,
    max_depth: int = 8,
    delta: bool = True,
    include_screenshot: bool = False,
    max_edge: int = 896,
) -> str | list[TextContent | ImageContent]:
    """Inspect window UIA tree (eN|type|name|cx,cy) with delta diff; optional WebP screenshot."""
    def _run_uia() -> tuple[int, str]:
        target = win_api.resolve_window(hwnd, title_contains, process)
        target_hwnd = target["hwnd"]
        obs = uia_ocr.inspect_window_uia(target_hwnd, max_nodes=max_nodes, max_depth=max_depth)
        dsl = uia_ocr.format_uia_dsl(obs, delta=delta)
        return target_hwnd, dsl

    target_hwnd, dsl = await uia_ocr.run_uia_async(_run_uia)
    if not include_screenshot:
        return dsl
    cap = await asyncio.to_thread(win_api.capture_image, target_hwnd, max_edge=max_edge, fmt="webp")
    return _text_and_image(f"{dsl}\n{_format_img_meta(cap)}", cap["bytes"], cap["mime"])


@server.tool()
async def screenshot(
    hwnd: int | None = None,
    title_contains: str | None = None,
    process: str | None = None,
    full_screen: bool = False,
    max_edge: int = 896,
    fmt: Literal["webp", "jpeg", "png"] = "webp",
    region: list[int] | None = None,
) -> list[TextContent | ImageContent]:
    """Capture window (PrintWindow) or screen (WebP default); optional region=[x1,y1,x2,y2]."""
    def _run() -> dict[str, Any]:
        target_hwnd = _resolve_target_hwnd(hwnd, title_contains, process, full_screen)
        if target_hwnd is None:
            overlay.clear_native_pointer_for_capture()
        return win_api.capture_image(target_hwnd, max_edge=max_edge, fmt=fmt, region=region)

    cap = await asyncio.to_thread(_run)
    return _text_and_image(_format_img_meta(cap), cap["bytes"], cap["mime"])


def _show_uia_cursor(res: dict[str, Any], action: str, hwnd: int | None = None) -> None:
    """Glide virtual cursor to background UIA control center without moving the physical mouse."""
    center = res.get("center")
    if not (isinstance(center, (list, tuple)) and len(center) == 2):
        rect = res.get("rect")
        if (
            isinstance(rect, (list, tuple))
            and len(rect) == 4
            and int(rect[2]) > int(rect[0])
            and int(rect[3]) > int(rect[1])
        ):
            center = [(int(rect[0]) + int(rect[2])) // 2, (int(rect[1]) + int(rect[3])) // 2]
        else:
            return
    act = action.lower().strip()
    overlay.move_cursor(
        int(center[0]), int(center[1]), click=(act != "scroll"), kind=f"uia:{act}", hwnd=hwnd
    )


@server.tool()
async def uia_action(
    hwnd: int,
    ref: str,
    action: Literal["invoke", "set_value", "toggle", "expand", "collapse", "scroll", "focus"],
    value: str | None = None,
    direction: Literal["up", "down", "left", "right"] | None = None,
    after: _AfterMode | None = None,
    settle_ms: int = 80,
) -> str | list[TextContent | ImageContent]:
    """Operate background UIA control by ref; optional after='observe'|'ocr'|'screenshot'."""
    _check_stop()
    res = await uia_ocr.run_uia_async(
        uia_ocr.uia_action, hwnd, ref, action, value=value, direction=direction
    )
    _show_uia_cursor(res, action, hwnd=hwnd)
    ack = f"OK toggle={res['toggle_state']}" if "toggle_state" in res else "OK"
    return await _append_after_state(ack, after, hwnd, settle_ms=settle_ms)


@server.tool()
async def read_ocr(
    hwnd: int | None = None,
    title_contains: str | None = None,
    process: str | None = None,
    full_screen: bool = False,
    delta: bool = True,
    box: bool = False,
    include_words: bool = False,
) -> str:
    """WinRT OCR on window/screen; returns text|cx,cy with delta diff (box=True for x1,y1,x2,y2; include_words for JSON)."""
    def _run() -> str:
        target_hwnd = _resolve_target_hwnd(hwnd, title_contains, process, full_screen)
        if target_hwnd is None:
            overlay.clear_native_pointer_for_capture()
        res = uia_ocr.read_ocr(target_hwnd)
        if include_words:
            res["hwnd"] = target_hwnd
            return _json(res)
        return uia_ocr.format_ocr_dsl(res, hwnd=target_hwnd, delta=delta, box=box)
    return await asyncio.to_thread(_run)


@server.tool()
async def click_text(
    query: str,
    hwnd: int | None = None,
    title_contains: str | None = None,
    process: str | None = None,
    full_screen: bool = False,
    index: int = 0,
    button: Literal["left", "right", "middle"] = "left",
    clicks: int = 1,
    wait_idle_ms: int | None = None,
    after: _AfterMode | None = None,
    settle_ms: int = 80,
) -> str | list[TextContent | ImageContent]:
    """Find visible text via OCR and click it; optional after='observe'|'ocr'|'screenshot'."""
    _check_stop()
    def _run() -> tuple[int | None, dict[str, Any]]:
        _wait_input_gap(wait_idle_ms)
        target_hwnd = _resolve_target_hwnd(hwnd, title_contains, process, full_screen)
        if target_hwnd is None:
            overlay.clear_native_pointer_for_capture()
        matches = uia_ocr.find_text_matches(query, target_hwnd)
        if not matches:
            raise ValueError(f"Text {query!r} not found via OCR.")
        if index < 0 or index >= len(matches):
            raise ValueError(f"Match index {index} out of range (found {len(matches)} matches).")
        hit = matches[index]
        cx, cy = hit["center"]
        overlay.move_cursor(cx, cy, click=True, kind="click", hwnd=target_hwnd)
        win_api.mouse_click(cx, cy, button=button, clicks=clicks, hwnd=target_hwnd, stop_guard=stop_guard)
        return target_hwnd, {"clicked": hit, "total_matches": len(matches), "button": button, "clicks": clicks}
    resolved_hwnd, payload = await asyncio.to_thread(_run)
    return await _append_after_state(_json(payload), after, resolved_hwnd, settle_ms=settle_ms)


@server.tool()
async def wait_text(
    query: str,
    state: Literal["appear", "disappear"] = "appear",
    timeout_ms: int = 5000,
    interval_ms: int = 300,
    hwnd: int | None = None,
    title_contains: str | None = None,
    process: str | None = None,
    full_screen: bool = False,
) -> str:
    """Wait until OCR detects text appearing or disappearing."""
    def _run() -> dict[str, Any]:
        target_hwnd = _resolve_target_hwnd(hwnd, title_contains, process, full_screen)
        deadline = time.monotonic() + max(0.1, timeout_ms / 1000.0)
        sleep_s = max(0.1, interval_ms / 1000.0)
        while True:
            _check_stop()
            if target_hwnd is None:
                overlay.clear_native_pointer_for_capture()
            matches = uia_ocr.find_text_matches(query, target_hwnd)
            if state == "appear" and matches:
                return {"matched": True, "state": state, "matches": matches[:5]}
            if state == "disappear" and not matches:
                return {"matched": True, "state": state}
            if time.monotonic() >= deadline:
                return {"matched": False, "state": state, "timeout_ms": timeout_ms}
            time.sleep(sleep_s)
    return _json(await asyncio.to_thread(_run))


def _exec_mouse_sync(
    action: str,
    *,
    x: int | None = None,
    y: int | None = None,
    x2: int | None = None,
    y2: int | None = None,
    button: str = "left",
    clicks: int = 1,
    delta: int = -3,
    horizontal: bool = False,
    hwnd: int | None = None,
    coord_space: str = "screen",
) -> None:
    if action == "click":
        if x is None or y is None:
            raise ValueError("x and y are required for click.")
        sx, sy = win_api.resolve_point(x, y, hwnd=hwnd, coord_space=coord_space)
        overlay.move_cursor(sx, sy, click=True, kind="click", hwnd=hwnd)
        win_api.mouse_click(sx, sy, button=button, clicks=clicks, hwnd=hwnd, stop_guard=stop_guard)
    elif action == "move":
        if x is None or y is None:
            raise ValueError("x and y are required for move.")
        sx, sy = win_api.resolve_point(x, y, hwnd=hwnd, coord_space=coord_space)
        overlay.move_cursor(sx, sy, click=False, kind="move", hwnd=hwnd)
        win_api.mouse_move(sx, sy, hwnd=hwnd)
    elif action == "drag":
        if None in (x, y, x2, y2):
            raise ValueError("x, y, x2, y2 are required for drag.")
        sx1, sy1 = win_api.resolve_point(x, y, hwnd=hwnd, coord_space=coord_space)  # type: ignore[arg-type]
        sx2, sy2 = win_api.resolve_point(x2, y2, hwnd=hwnd, coord_space=coord_space)  # type: ignore[arg-type]
        overlay.move_cursor(sx1, sy1, click=True, kind="drag", hwnd=hwnd, to_pos=(sx2, sy2))
        win_api.mouse_drag(sx1, sy1, sx2, sy2, button=button, hwnd=hwnd, stop_guard=stop_guard)
    elif action == "scroll":
        sx, sy = (
            win_api.resolve_point(x, y, hwnd=hwnd, coord_space=coord_space)
            if x is not None and y is not None
            else (None, None)
        )
        if sx is not None and sy is not None:
            overlay.move_cursor(sx, sy, click=False, kind="scroll", hwnd=hwnd)
        win_api.mouse_scroll(delta, x=sx, y=sy, horizontal=horizontal, hwnd=hwnd)
    else:
        raise ValueError(f"Unsupported mouse action: {action!r}.")


def _exec_step_sync(step: dict[str, Any], idx: int) -> int | None:
    act = str(step.get("action", "")).lower()
    if act == "uia":
        op = str(step.get("op", "invoke"))
        step_hwnd = int(step["hwnd"])
        res = uia_ocr.uia_action(
            step_hwnd, str(step["ref"]), op, value=step.get("value"), direction=step.get("direction")
        )
        _show_uia_cursor(res, op, hwnd=step_hwnd)
        return step_hwnd
    if act in ("click", "move", "drag", "scroll"):
        step_hwnd = int(step["hwnd"]) if step.get("hwnd") is not None else None
        _exec_mouse_sync(
            act,
            x=step.get("x"),
            y=step.get("y"),
            x2=step.get("x2"),
            y2=step.get("y2"),
            button=str(step.get("button", "left")),
            clicks=int(step.get("clicks", 1)),
            delta=int(step.get("delta", -3)),
            horizontal=bool(step.get("horizontal", False)),
            hwnd=step_hwnd,
            coord_space=str(step.get("coord_space", "screen")),
        )
        return step_hwnd
    if act == "click_text":
        step_hwnd = _resolve_target_hwnd(
            int(step["hwnd"]) if step.get("hwnd") is not None else None,
            step.get("title_contains"),
            step.get("process"),
            bool(step.get("full_screen", False)),
        )
        if step_hwnd is None:
            overlay.clear_native_pointer_for_capture()
        matches = uia_ocr.find_text_matches(str(step["query"]), step_hwnd)
        if not matches:
            raise ValueError(f"Step {idx}: text {step['query']!r} not found via OCR.")
        m_idx = int(step.get("index", 0))
        if m_idx < 0 or m_idx >= len(matches):
            raise ValueError(f"Step {idx}: match index {m_idx} out of range ({len(matches)}).")
        cx, cy = matches[m_idx]["center"]
        overlay.move_cursor(cx, cy, click=True, kind="click", hwnd=step_hwnd)
        win_api.mouse_click(
            cx, cy,
            button=str(step.get("button", "left")),
            clicks=int(step.get("clicks", 1)),
            hwnd=step_hwnd,
            stop_guard=stop_guard,
        )
        return step_hwnd
    if act == "type":
        win_api.type_text(str(step["text"]))
        return None
    if act == "keys":
        win_api.press_keys(str(step["keys"]))
        return None
    if act == "focus":
        step_hwnd = (
            int(step["hwnd"])
            if step.get("hwnd") is not None
            else win_api.resolve_window(None, step.get("title_contains"), step.get("process"))["hwnd"]
        )
        win_api.set_window_state(step_hwnd, "focus")
        return step_hwnd
    if act == "wait":
        ms = max(0, min(15000, int(step.get("ms", 200))))
        time.sleep(ms / 1000.0)
        return None
    raise ValueError(f"Step {idx}: unsupported action {act!r}.")


@server.tool()
async def mouse_action(
    action: Literal["click", "move", "drag", "scroll"],
    x: int | None = None,
    y: int | None = None,
    x2: int | None = None,
    y2: int | None = None,
    button: Literal["left", "right", "middle"] = "left",
    clicks: int = 1,
    delta: int = -3,
    horizontal: bool = False,
    hwnd: int | None = None,
    coord_space: Literal["screen", "screenshot", "relative"] = "screen",
    wait_idle_ms: int | None = None,
    after: _AfterMode | None = None,
    settle_ms: int = 80,
) -> str | list[TextContent | ImageContent]:
    """Mouse click/move/drag/scroll (coord_space='screenshot' for screenshot coords); optional after."""
    _check_stop()
    def _run() -> str:
        _wait_input_gap(wait_idle_ms)
        _exec_mouse_sync(
            action, x=x, y=y, x2=x2, y2=y2, button=button, clicks=clicks,
            delta=delta, horizontal=horizontal, hwnd=hwnd, coord_space=coord_space,
        )
        return "OK"
    ack = await asyncio.to_thread(_run)
    return await _append_after_state(ack, after, hwnd, settle_ms=settle_ms)


@server.tool()
async def keyboard_action(
    action: Literal["type", "keys"],
    text: str | None = None,
    keys: str | None = None,
    hwnd: int | None = None,
    wait_idle_ms: int | None = None,
    after: _AfterMode | None = None,
    settle_ms: int = 80,
) -> str | list[TextContent | ImageContent]:
    """Type Unicode text or press key chord (e.g. 'ctrl+c', 'enter'); optional after."""
    _check_stop()
    def _run() -> str:
        _wait_input_gap(wait_idle_ms)
        if action == "type":
            if text is None:
                raise ValueError("text is required for action='type'.")
            win_api.type_text(text)
            return "OK"
        if action == "keys":
            if not keys:
                raise ValueError("keys is required for action='keys'.")
            win_api.press_keys(keys)
            return "OK"
        raise ValueError(f"Unsupported keyboard action: {action!r}.")
    ack = await asyncio.to_thread(_run)
    return await _append_after_state(ack, after, hwnd, settle_ms=settle_ms)


@server.tool()
async def batch_actions(
    steps: list[dict[str, Any]],
    after: _AfterMode | None = None,
    settle_ms: int = 80,
) -> str | list[TextContent | ImageContent]:
    """Run steps in 1 turn: uia/click/move/drag/click_text/type/keys/scroll/focus/wait; optional after='observe'|'ocr'|'screenshot'."""
    _check_stop()
    def _run() -> tuple[str, int | None]:
        if any(
            str(s.get("action", "")).lower() in {"click", "move", "drag", "click_text", "type", "keys", "scroll", "focus"}
            for s in steps
        ):
            _wait_input_gap(None)
        completed = 0
        last_hwnd: int | None = None
        for idx, step in enumerate(steps):
            _check_stop()
            step_hwnd = _exec_step_sync(step, idx)
            if step_hwnd is not None:
                last_hwnd = step_hwnd
            completed += 1
        return f"OK {completed}/{len(steps)}", last_hwnd
    ack, last_hwnd = await asyncio.to_thread(_run)
    return await _append_after_state(ack, after, last_hwnd, settle_ms=settle_ms)


@server.tool()
async def clipboard(
    action: Literal["read", "write"],
    text: str | None = None,
) -> str:
    """Read or write Windows clipboard text."""
    _check_stop()
    def _run() -> str:
        if action == "read":
            return win_api.read_clipboard()
        if action == "write":
            if text is None:
                raise ValueError("text is required for clipboard write.")
            win_api.write_clipboard(text)
            return "OK"
        raise ValueError(f"Unsupported clipboard action: {action!r}.")
    return await asyncio.to_thread(_run)


@server.tool()
async def launch_app(target: str, args: list[str] | None = None) -> str:
    """Launch app, file, or URL."""
    _check_stop()
    res = await asyncio.to_thread(win_api.launch_app, target, args)
    if res.get("pid") is not None:
        return f"OK pid={res['pid']}"
    return "OK"


def main() -> None:
    win_api.enable_dpi_awareness()
    stop_guard.start()
    try:
        server.run("stdio")
    finally:
        overlay.close()
        stop_guard.close()


if __name__ == "__main__":
    main()

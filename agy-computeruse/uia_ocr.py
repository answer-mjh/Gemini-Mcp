"""Lightweight Windows UI Automation (background-capable) and WinRT OCR."""

from __future__ import annotations

from array import array
import asyncio
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from io import BytesIO
import threading
from typing import Any, Callable, TypeVar
import zlib

from win_api import capture_bgra, window_info

_T = TypeVar("_T")

_CLSID_CUIAutomation = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
_CONTROL_TYPE_NAMES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox",
    50004: "Edit", 50005: "Hyperlink", 50006: "Image", 50007: "ListItem",
    50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar",
    50015: "Slider", 50016: "Spinner", 50017: "StatusBar", 50018: "Tab",
    50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip",
    50023: "Tree", 50024: "TreeItem", 50025: "Custom", 50026: "Group",
    50027: "Thumb", 50028: "DataGrid", 50029: "DataItem", 50030: "Document",
    50031: "SplitButton", 50032: "Window", 50033: "Pane", 50034: "Header",
    50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator",
}
_INTERACTIVE_TYPES = {
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem",
    "MenuItem", "RadioButton", "Slider", "SplitButton", "TabItem", "TreeItem",
    "DataItem", "Document",
}
_SHORT_TYPE = {
    "Button": "btn", "SplitButton": "btn", "Edit": "inp", "Document": "doc",
    "Text": "txt", "Hyperlink": "lnk", "CheckBox": "chk", "RadioButton": "rad",
    "ComboBox": "cmb", "TabItem": "tab", "MenuItem": "mnu", "ListItem": "lst",
    "TreeItem": "tree", "DataItem": "item", "Slider": "sld", "Window": "win",
}

# Dedicated single-threaded STA COM executor so cached IUIAutomationElement objects
# are always created and accessed on the exact same COM apartment thread.
_UIA_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="uia-com")
_MAX_CACHED_WINDOWS = 16
_tls = threading.local()
_cache_lock = threading.Lock()
_ref_cache: dict[int, dict[str, dict[str, Any]]] = {}
_dsl_prev: dict[int, dict[str, str]] = {}


def _uia_thread_call(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    _tls.is_uia_thread = True
    return fn(*args, **kwargs)


def run_uia(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Execute a UIA callable synchronously on the dedicated single-threaded COM worker."""
    if getattr(_tls, "is_uia_thread", False):
        return fn(*args, **kwargs)
    return _UIA_EXECUTOR.submit(_uia_thread_call, fn, *args, **kwargs).result()


async def run_uia_async(fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
    """Execute a UIA callable asynchronously on the dedicated single-threaded COM worker."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _UIA_EXECUTOR, partial(_uia_thread_call, fn, *args, **kwargs)
    )


def _get_uia() -> tuple[Any, Any, Any]:
    triple = getattr(_tls, "uia", None)
    if triple is None:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        mod = comtypes.client.GetModule("UIAutomationCore.dll")
        auto = comtypes.client.CreateObject(_CLSID_CUIAutomation, interface=mod.IUIAutomation)
        cache_req = auto.CreateCacheRequest()
        for prop_id in (
            mod.UIA_ControlTypePropertyId,
            mod.UIA_NamePropertyId,
            mod.UIA_AutomationIdPropertyId,
            mod.UIA_IsOffscreenPropertyId,
            mod.UIA_IsEnabledPropertyId,
            mod.UIA_IsPasswordPropertyId,
            mod.UIA_BoundingRectanglePropertyId,
            mod.UIA_RuntimeIdPropertyId,
        ):
            cache_req.AddProperty(prop_id)
        triple = (auto, mod, cache_req)
        _tls.uia = triple
    return triple


def _safe_rect(el: Any) -> list[int]:
    try:
        r = el.CurrentBoundingRectangle
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    except Exception:
        return [0, 0, 0, 0]


def _safe_cached_rect(el: Any) -> list[int]:
    try:
        r = el.CachedBoundingRectangle
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    except Exception:
        return _safe_rect(el)


def _safe_runtime_id(el: Any) -> list[int]:
    try:
        rid = el.GetRuntimeId()
        return [int(v) for v in rid] if rid else []
    except Exception:
        return []


def _safe_cached_runtime_id(el: Any, mod: Any) -> list[int]:
    try:
        rid = el.GetCachedPropertyValue(mod.UIA_RuntimeIdPropertyId)
        if rid:
            return [int(v) for v in rid]
    except Exception:
        pass
    return _safe_runtime_id(el)


def _inspect_window_uia_impl(
    hwnd: int,
    *,
    max_nodes: int = 120,
    max_depth: int = 8,
    include_offscreen: bool = False,
) -> dict[str, Any]:
    info = window_info(hwnd)
    if not info or info["minimized"]:
        raise ValueError(f"Window hwnd={hwnd} is unavailable or minimized.")

    auto, mod, cache_req = _get_uia()
    root = auto.ElementFromHandleBuildCache(int(hwnd), cache_req)
    walker = auto.ControlViewWalker

    elements: list[dict[str, Any]] = []
    cache_entries: dict[str, dict[str, Any]] = {}
    queue: deque[tuple[Any, int]] = deque([(root, 0)])
    visited = 0
    truncated = False
    unreadable = 0

    while queue:
        node, depth = queue.popleft()
        if visited >= max_nodes * 4 or len(elements) >= max_nodes:
            truncated = True
            break
        visited += 1

        try:
            ctype_id = int(node.CachedControlType)
            ctype = _CONTROL_TYPE_NAMES.get(ctype_id, str(ctype_id))
            name = (node.CachedName or "").strip()
            aid = (node.CachedAutomationId or "").strip()
            offscreen = bool(node.CachedIsOffscreen)
            enabled = bool(node.CachedIsEnabled)
            is_password = bool(node.CachedIsPassword)
            rect = _safe_cached_rect(node)
        except Exception:
            unreadable += 1
            continue

        has_area = (rect[2] - rect[0]) > 0 and (rect[3] - rect[1]) > 0
        keep = (
            depth > 0
            and (include_offscreen or not offscreen)
            and (ctype in _INTERACTIVE_TYPES or bool(name))
            and (has_area or include_offscreen)
        )

        if keep:
            rid = _safe_cached_runtime_id(node, mod)
            if rid:
                ref = f"e{len(elements) + 1}"
                entry: dict[str, Any] = {
                    "ref": ref,
                    "type": ctype,
                    "name": "[password]" if is_password else name[:120],
                    "rect": rect,
                    "enabled": enabled,
                }
                if aid:
                    entry["automation_id"] = aid[:80]
                if offscreen:
                    entry["offscreen"] = True
                elements.append(entry)
                cache_entries[ref] = {
                    "runtime_id": rid,
                    "type": ctype,
                    "name": entry["name"],
                    "rect": rect,
                    "password": is_password,
                    "element": node,
                }

        # Do not prune offscreen containers: Electron/WPF parents may report IsOffscreen=True
        # while still containing visible descendant controls.
        if depth < max_depth:
            try:
                child = walker.GetFirstChildElementBuildCache(node, cache_req)
                while child:
                    queue.append((child, depth + 1))
                    child = walker.GetNextSiblingElementBuildCache(child, cache_req)
            except Exception:
                pass

    hwnd_key = int(hwnd)
    evicted: list[dict[str, dict[str, Any]]] = []
    with _cache_lock:
        old_entries = _ref_cache.pop(hwnd_key, None)
        if old_entries is not None:
            evicted.append(old_entries)
        _ref_cache[hwnd_key] = cache_entries
        while len(_ref_cache) > _MAX_CACHED_WINDOWS:
            oldest_hwnd = next(iter(_ref_cache))
            dropped = _ref_cache.pop(oldest_hwnd, None)
            if dropped is not None:
                evicted.append(dropped)
            _dsl_prev.pop(oldest_hwnd, None)
    # Release evicted COM IUIAutomationElement references on the owning UIA STA thread.
    for bucket in evicted:
        for item in bucket.values():
            item["element"] = None
        bucket.clear()

    return {
        "window": info,
        "count": len(elements),
        "truncated": truncated,
        "unreadable": unreadable,
        "elements": elements,
    }


def inspect_window_uia(
    hwnd: int,
    *,
    max_nodes: int = 120,
    max_depth: int = 8,
    include_offscreen: bool = False,
) -> dict[str, Any]:
    return run_uia(
        _inspect_window_uia_impl,
        hwnd,
        max_nodes=max_nodes,
        max_depth=max_depth,
        include_offscreen=include_offscreen,
    )


def _dsl_line(el: dict[str, Any]) -> str:
    st = _SHORT_TYPE.get(el["type"], el["type"][:4].lower())
    name = el["name"].replace("\r", " ").replace("\n", " ").replace("|", "/").strip()
    r = el["rect"]
    cx, cy = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
    parts = [el["ref"], st, name, f"{cx},{cy}"]
    if not el.get("enabled", True):
        parts.append("disabled")
    if el.get("offscreen"):
        parts.append("offscreen")
    return "|".join(parts)


def format_uia_dsl(obs: dict[str, Any], *, delta: bool = True) -> str:
    """Encode UIA observation into ultra-compact line DSL with optional per-window delta diff."""
    w = obs["window"]
    hwnd = int(w["hwnd"])
    r = w["rect"]
    trunc = " truncated=1" if obs["truncated"] else ""
    unreadable_cnt = int(obs.get("unreadable", 0) or 0)
    unreadable_tag = f" unreadable={unreadable_cnt}" if unreadable_cnt > 0 else ""
    header = (
        f"WIN hwnd={hwnd} proc={w['process']} rect={r[0]},{r[1]},{r[2]},{r[3]} "
        f"title={w['title'][:40]} count={obs['count']}{trunc}{unreadable_tag}"
    )

    current_map = {el["ref"]: _dsl_line(el) for el in obs["elements"]}
    with _cache_lock:
        prev_map = _dsl_prev.get(hwnd)
        _dsl_prev[hwnd] = current_map

    full_text = f"{header}\n(no UIA elements)" if not current_map else header + "\n" + "\n".join(current_map.values())

    if delta and prev_map is not None:
        changes: list[str] = []
        for ref, line in current_map.items():
            old = prev_map.get(ref)
            if old is None:
                changes.append(f"+{line}")
            elif old != line:
                changes.append(f"~{line}")
        for ref in prev_map:
            if ref not in current_map:
                changes.append(f"-{ref}")
        if not changes:
            return f"WIN hwnd={hwnd} (delta: no changes)"
        delta_text = f"{header} [delta]\n" + "\n".join(changes)
        if len(delta_text) >= len(full_text):
            return full_text
        return delta_text

    return full_text


def _find_element_by_runtime_id(hwnd: int, entry: dict[str, Any], ref: str) -> tuple[Any, Any]:
    auto, mod, _cache_req = _get_uia()
    root = auto.ElementFromHandle(int(hwnd))
    cond = auto.CreatePropertyCondition(mod.UIA_RuntimeIdPropertyId, array("i", entry["runtime_id"]))
    found = root.FindFirst(mod.TreeScope_Subtree, cond)
    if not found:
        raise ValueError(
            f"Control {ref!r} ({entry['type']} {entry['name']!r}) is no longer present; re-run observe_window."
        )
    return found, mod


def _resolve_action_rect(el: Any, entry: dict[str, Any]) -> list[int]:
    rect = _safe_rect(el)
    if rect[2] > rect[0] and rect[3] > rect[1]:
        return rect
    cached = entry.get("rect")
    if isinstance(cached, (list, tuple)) and len(cached) == 4:
        cr = [int(cached[0]), int(cached[1]), int(cached[2]), int(cached[3])]
        if cr[2] > cr[0] and cr[3] > cr[1]:
            return cr
    return rect


def _with_rect_meta(payload: dict[str, Any], rect: list[int]) -> dict[str, Any]:
    out = dict(payload)
    out["rect"] = rect
    if len(rect) == 4 and rect[2] > rect[0] and rect[3] > rect[1]:
        out["center"] = [(rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2]
    return out


def _perform_uia_action(
    el: Any,
    mod: Any,
    entry: dict[str, Any],
    ref: str,
    act: str,
    *,
    value: str | None = None,
    direction: str | None = None,
) -> dict[str, Any]:
    rect = _resolve_action_rect(el, entry)

    if act == "invoke":
        for pat_id, iface_name, method in (
            (mod.UIA_InvokePatternId, "IUIAutomationInvokePattern", "Invoke"),
            (mod.UIA_SelectionItemPatternId, "IUIAutomationSelectionItemPattern", "Select"),
            (mod.UIA_TogglePatternId, "IUIAutomationTogglePattern", "Toggle"),
        ):
            pat = el.GetCurrentPattern(pat_id)
            if pat:
                getattr(pat.QueryInterface(getattr(mod, iface_name)), method)()
                return _with_rect_meta(
                    {"ok": True, "ref": ref, "action": act, "pattern": method}, rect
                )
        raise ValueError(
            f"Control {ref!r} does not support background Invoke/Select/Toggle. "
            f"Use mouse_action click at center of rect={rect}."
        )

    if act == "set_value":
        if entry.get("password") or bool(el.CurrentIsPassword):
            raise ValueError("Refusing to write to a password field via background UIA.")
        if value is None:
            raise ValueError("value is required for set_value.")
        pat = el.GetCurrentPattern(mod.UIA_ValuePatternId)
        if not pat:
            raise ValueError(f"Control {ref!r} does not support ValuePattern; click and type_text instead.")
        pat.QueryInterface(mod.IUIAutomationValuePattern).SetValue(str(value))
        return _with_rect_meta(
            {"ok": True, "ref": ref, "action": act, "length": len(str(value))}, rect
        )

    if act == "toggle":
        pat = el.GetCurrentPattern(mod.UIA_TogglePatternId)
        if not pat:
            raise ValueError(f"Control {ref!r} does not support TogglePattern.")
        tp = pat.QueryInterface(mod.IUIAutomationTogglePattern)
        tp.Toggle()
        return _with_rect_meta(
            {"ok": True, "ref": ref, "action": act, "toggle_state": int(tp.CurrentToggleState)},
            rect,
        )

    if act in ("expand", "collapse"):
        pat = el.GetCurrentPattern(mod.UIA_ExpandCollapsePatternId)
        if not pat:
            raise ValueError(f"Control {ref!r} does not support ExpandCollapsePattern.")
        ec = pat.QueryInterface(mod.IUIAutomationExpandCollapsePattern)
        ec.Expand() if act == "expand" else ec.Collapse()
        return _with_rect_meta({"ok": True, "ref": ref, "action": act}, rect)

    if act == "scroll":
        pat = el.GetCurrentPattern(mod.UIA_ScrollPatternId)
        if not pat:
            raise ValueError(f"Control {ref!r} does not support ScrollPattern.")
        sp = pat.QueryInterface(mod.IUIAutomationScrollPattern)
        d = (direction or "down").lower()
        no_amt = mod.ScrollAmount_NoAmount
        h_amt, v_amt = no_amt, no_amt
        if d == "down":
            v_amt = mod.ScrollAmount_LargeIncrement
        elif d == "up":
            v_amt = mod.ScrollAmount_LargeDecrement
        elif d == "right":
            h_amt = mod.ScrollAmount_LargeIncrement
        elif d == "left":
            h_amt = mod.ScrollAmount_LargeDecrement
        else:
            raise ValueError(f"Invalid scroll direction: {direction!r}. Use up/down/left/right.")
        sp.Scroll(h_amt, v_amt)
        return _with_rect_meta({"ok": True, "ref": ref, "action": act, "direction": d}, rect)

    if act == "focus":
        el.SetFocus()
        return _with_rect_meta({"ok": True, "ref": ref, "action": act}, rect)

    raise ValueError(f"Unknown uia_action {act!r}. Use invoke/set_value/toggle/expand/collapse/scroll/focus.")


def _uia_action_impl(
    hwnd: int,
    ref: str,
    action: str,
    *,
    value: str | None = None,
    direction: str | None = None,
) -> dict[str, Any]:
    with _cache_lock:
        entry = _ref_cache.get(int(hwnd), {}).get(ref)
    if not entry:
        raise ValueError(f"Unknown ref {ref!r} for hwnd={hwnd}. Call observe_window first.")

    act = action.lower().strip()
    _auto, mod, _cache_req = _get_uia()
    cached_el = entry.get("element")

    if cached_el is not None:
        try:
            return _perform_uia_action(
                cached_el, mod, entry, ref, act, value=value, direction=direction
            )
        except ValueError:
            raise
        except Exception:
            # Cached COM element became stale (e.g. COMError); fall back to RuntimeId lookup.
            entry["element"] = None

    found, mod = _find_element_by_runtime_id(hwnd, entry, ref)
    entry["element"] = found
    return _perform_uia_action(found, mod, entry, ref, act, value=value, direction=direction)


def uia_action(
    hwnd: int,
    ref: str,
    action: str,
    *,
    value: str | None = None,
    direction: str | None = None,
) -> dict[str, Any]:
    return run_uia(
        _uia_action_impl,
        hwnd,
        ref,
        action,
        value=value,
        direction=direction,
    )


# --- WinRT Native OCR ---
def _get_ocr_engine() -> tuple[Any, int] | None:
    if hasattr(_tls, "ocr_engine"):
        return _tls.ocr_engine
    try:
        from winrt.windows.media.ocr import OcrEngine
    except ImportError:
        _tls.ocr_engine = None
        return None
    langs = list(OcrEngine.available_recognizer_languages)
    preferred = sorted(
        (l for l in langs if l.language_tag.casefold().startswith(("zh-hans", "en"))),
        key=lambda l: (l.language_tag.casefold() != "zh-hans-cn", l.language_tag),
    ) or langs
    selected = None
    for lang in preferred:
        eng = OcrEngine.try_create_from_language(lang)
        if eng is not None:
            selected = (eng, int(OcrEngine.max_image_dimension))
            break
    _tls.ocr_engine = selected
    return selected


def _get_ocr_loop() -> asyncio.AbstractEventLoop:
    loop = getattr(_tls, "ocr_loop", None)
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        _tls.ocr_loop = loop
    return loop


def ocr_status() -> dict[str, Any]:
    eng = _get_ocr_engine()
    if not eng:
        return {"available": False, "language": None}
    return {"available": True, "language": eng[0].recognizer_language.language_tag, "max_dim": eng[1]}


async def _run_winrt_ocr(engine: Any, bitmap: Any) -> Any:
    return await asyncio.wait_for(engine.recognize_async(bitmap), timeout=5.0)


def ocr_bgra(
    bgra: bytes,
    w: int,
    h: int,
    origin: tuple[int, int] = (0, 0),
) -> dict[str, Any]:
    selected = _get_ocr_engine()
    if selected is None:
        raise RuntimeError("Windows WinRT OCR is unavailable on this machine.")
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import Buffer

    engine, max_dim = selected
    scale = 1.0
    pixels = bgra
    if max(w, h) > max_dim:
        from PIL import Image

        scale = max_dim / float(max(w, h))
        nw = max(1, int(w * scale))
        nh = max(1, int(h * scale))
        src = Image.frombuffer("RGBA", (w, h), bgra, "raw", "BGRA", 0, 1)
        resized = src.resize((nw, nh), Image.Resampling.BILINEAR)
        w, h = resized.size
        pixels = resized.tobytes("raw", "BGRA")

    buf = Buffer(len(pixels))
    buf.length = len(pixels)
    memoryview(buf)[:] = pixels

    with SoftwareBitmap.create_copy_from_buffer(
        buf, BitmapPixelFormat.BGRA8, w, h, BitmapAlphaMode.IGNORE
    ) as bitmap:
        result = _get_ocr_loop().run_until_complete(_run_winrt_ocr(engine, bitmap))

    ox, oy = origin
    inv = 1.0 / scale
    lines_out: list[dict[str, Any]] = []
    for line in result.lines:
        words_out: list[dict[str, Any]] = []
        lx1, ly1, lx2, ly2 = 10**9, 10**9, -10**9, -10**9
        for word in line.words:
            b = word.bounding_rect
            x1 = int(round(ox + b.x * inv))
            y1 = int(round(oy + b.y * inv))
            x2 = int(round(ox + (b.x + b.width) * inv))
            y2 = int(round(oy + (b.y + b.height) * inv))
            lx1, ly1, lx2, ly2 = min(lx1, x1), min(ly1, y1), max(lx2, x2), max(ly2, y2)
            words_out.append({"text": word.text, "rect": [x1, y1, x2, y2]})
        if words_out:
            lines_out.append({"text": line.text, "rect": [lx1, ly1, lx2, ly2], "words": words_out})

    return {
        "language": engine.recognizer_language.language_tag,
        "text": "\n".join(item["text"] for item in lines_out),
        "lines": lines_out,
    }


def ocr_png_bytes(png_bytes: bytes, origin: tuple[int, int] = (0, 0)) -> dict[str, Any]:
    from PIL import Image

    with Image.open(BytesIO(png_bytes)) as src:
        w, h = src.size
        if src.mode == "RGB":
            bgra = src.tobytes("raw", "BGRX")
        elif src.mode == "RGBA":
            bgra = src.tobytes("raw", "BGRA")
        else:
            bgra = src.convert("RGBA").tobytes("raw", "BGRA")
    return ocr_bgra(bgra, w, h, origin)


_MAX_OCR_FRAME_CACHE = 8
_MAX_OCR_PREV = 16
_ocr_cache_lock = threading.Lock()
_ocr_frame_cache: dict[tuple[int, int, int, int, int, int], dict[str, Any]] = {}
_ocr_prev: dict[tuple[int, bool], list[str]] = {}


def _bgra_fingerprint(bgra: bytes) -> int:
    """Fast exact C-level CRC32 fingerprint for zero-false-hit OCR frame reuse."""
    return zlib.crc32(bgra)


def read_ocr(hwnd: int | None = None) -> dict[str, Any]:
    bgra, w, h, origin = capture_bgra(hwnd)
    key = (int(hwnd) if hwnd is not None else 0, w, h, origin[0], origin[1], _bgra_fingerprint(bgra))
    with _ocr_cache_lock:
        cached = _ocr_frame_cache.get(key)
        if cached is not None:
            _ocr_frame_cache.pop(key, None)
            _ocr_frame_cache[key] = cached
            return {**cached, "cached": True}
    res = ocr_bgra(bgra, w, h, origin)
    with _ocr_cache_lock:
        _ocr_frame_cache.pop(key, None)
        _ocr_frame_cache[key] = res
        while len(_ocr_frame_cache) > _MAX_OCR_FRAME_CACHE:
            _ocr_frame_cache.pop(next(iter(_ocr_frame_cache)), None)
    return {**res, "cached": False}


def format_ocr_dsl(
    res: dict[str, Any],
    *,
    hwnd: int | None = None,
    delta: bool = True,
    box: bool = False,
) -> str:
    """Format OCR lines into compact pipe DSL (`text|cx,cy` by default) with optional per-window delta diff."""
    lines_fmt: list[str] = []
    for line in res["lines"]:
        r = line["rect"]
        clean = line["text"].replace("\r", " ").replace("\n", " ").replace("|", "/").strip()
        if not clean:
            continue
        if box:
            lines_fmt.append(f"{clean}|{r[0]},{r[1]},{r[2]},{r[3]}")
        else:
            cx, cy = (r[0] + r[2]) // 2, (r[1] + r[3]) // 2
            lines_fmt.append(f"{clean}|{cx},{cy}")

    header = f"OCR lang={res['language']} hwnd={hwnd} lines={len(lines_fmt)}"
    full_text = header if not lines_fmt else header + "\n" + "\n".join(lines_fmt)

    prev_key = (int(hwnd) if hwnd is not None else 0, bool(box))
    with _ocr_cache_lock:
        prev_lines = _ocr_prev.get(prev_key)
        _ocr_prev.pop(prev_key, None)
        _ocr_prev[prev_key] = lines_fmt
        while len(_ocr_prev) > _MAX_OCR_PREV:
            _ocr_prev.pop(next(iter(_ocr_prev)), None)

    if delta and prev_lines is not None:
        prev_rem = Counter(prev_lines)
        added: list[str] = []
        for ln in lines_fmt:
            if prev_rem[ln] > 0:
                prev_rem[ln] -= 1
            else:
                added.append(f"+{ln}")
        cur_rem = Counter(lines_fmt)
        removed: list[str] = []
        for ln in prev_lines:
            if cur_rem[ln] > 0:
                cur_rem[ln] -= 1
            else:
                removed.append(f"-{ln}")
        changes = added + removed
        if not changes:
            return f"OCR lang={res['language']} hwnd={hwnd} (delta: no changes)"
        delta_text = f"{header} [delta]\n" + "\n".join(changes)
        if len(delta_text) >= len(full_text):
            return full_text
        return delta_text

    return full_text


def find_text_matches(query: str, hwnd: int | None = None) -> list[dict[str, Any]]:
    q = query.strip()
    if not q:
        raise ValueError("query must not be empty.")
    q_norm = "".join(q.casefold().split())
    ocr = read_ocr(hwnd)
    matches: list[dict[str, Any]] = []

    for line in ocr["lines"]:
        # 1. Try single-word match first (tighter bounding box)
        word_hit = False
        for w in line["words"]:
            if q.casefold() in w["text"].casefold():
                r = w["rect"]
                matches.append({
                    "text": w["text"],
                    "rect": r,
                    "center": [(r[0] + r[2]) // 2, (r[1] + r[3]) // 2],
                })
                word_hit = True
        if word_hit:
            continue
        # 2. Fall back to line-level match (handles Chinese spacing differences)
        line_norm = "".join(line["text"].casefold().split())
        if q_norm in line_norm:
            r = line["rect"]
            matches.append({
                "text": line["text"],
                "rect": r,
                "center": [(r[0] + r[2]) // 2, (r[1] + r[3]) // 2],
            })

    return matches

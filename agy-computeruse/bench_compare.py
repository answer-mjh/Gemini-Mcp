"""Reproducible comparison benchmark: original Gemini-computeruse vs agy-computeruse."""

from __future__ import annotations

import asyncio
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import time
from PIL import Image, ImageDraw

LITE_DIR = Path(__file__).resolve().parent
_ORIG_ENV = os.environ.get("ORIG_COMPUTERUSE_ROOT", "").strip()
ORIG_ROOT = Path(_ORIG_ENV) if _ORIG_ENV else None
ORIG_SRC = (ORIG_ROOT / "src") if ORIG_ROOT is not None else None

sys.path.insert(0, str(LITE_DIR))
if ORIG_SRC is not None and ORIG_SRC.exists():
    sys.path.insert(0, str(ORIG_SRC))

import uia_ocr  # noqa: E402
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402


def count_lines(root: Path, suffixes: tuple[str, ...]) -> tuple[int, int]:
    if not root.exists():
        return 0, 0
    files = 0
    lines = 0
    for p in root.rglob("*"):
        if p.is_file() and p.suffix.lower() in suffixes:
            if any(part in {".venv", "bin", "obj", "node_modules", "__pycache__"} for part in p.parts):
                continue
            files += 1
            try:
                lines += len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
            except OSError:
                pass
    return files, lines


async def measure_stdio_server(
    label: str,
    args: list[str],
    cwd: str | None = None,
    env_extra: dict[str, str] | None = None,
) -> dict:
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    params = StdioServerParameters(
        command=sys.executable,
        args=args,
        cwd=cwd,
        env=env,
    )
    t0 = time.perf_counter()
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            t_init = (time.perf_counter() - t0) * 1000.0
            res = await s.list_tools()
            t_list = (time.perf_counter() - t0) * 1000.0
            raw = json.dumps(
                [t.model_dump(exclude_none=True) for t in res.tools],
                ensure_ascii=False,
            )
            return {
                "label": label,
                "tools": len(res.tools),
                "chars": len(raw),
                "est_tokens": round(len(raw) / 3.8),
                "init_ms": round(t_init, 1),
                "total_ms": round(t_list, 1),
            }


def bench_uia_and_media() -> dict:
    elems_lite = []
    elems_orig = []
    types = ["Button", "Edit", "Text", "CheckBox", "MenuItem", "ListItem", "TabItem", "Hyperlink"]
    for i in range(1, 81):
        ct = types[i % len(types)]
        rect = [20 + (i % 8) * 140, 40 + (i // 8) * 40, 150 + (i % 8) * 140, 72 + (i // 8) * 40]
        elems_lite.append({
            "ref": f"e{i}", "type": ct, "name": f"Action Item {i} 设置",
            "rect": rect, "enabled": True, "automation_id": f"ctrl_{i}",
        })
        elems_orig.append({
            "ref": f"e{i}", "control_type": ct, "name": f"Action Item {i} 设置",
            "rect": rect, "enabled": True, "automation_id": f"ctrl_{i}",
        })

    obs = {
        "window": {"hwnd": 999999, "process": "app.exe", "rect": [0, 0, 1280, 800], "title": "Demo Desktop App"},
        "count": 80, "truncated": False, "elements": elems_lite,
    }
    before_json = json.dumps(obs, ensure_ascii=False, indent=2)
    after_dsl_full = uia_ocr.format_uia_dsl(obs, delta=False)

    obs_changed = json.loads(json.dumps(obs))
    obs_changed["elements"][3]["name"] = "Action Item 4 已完成"
    after_dsl_delta1 = uia_ocr.format_uia_dsl(obs_changed, delta=True)
    after_dsl_delta0 = uia_ocr.format_uia_dsl(obs_changed, delta=True)

    uia_res = {
        "before_indent2_json": {"chars": len(before_json), "est_tokens": round(len(before_json) / 3.8)},
        "lite_uia_dsl_full": {"chars": len(after_dsl_full), "est_tokens": round(len(after_dsl_full) / 3.8)},
        "lite_delta_1_change": {"chars": len(after_dsl_delta1), "est_tokens": round(len(after_dsl_delta1) / 3.8)},
        "lite_delta_0_change": {"chars": len(after_dsl_delta0), "est_tokens": round(len(after_dsl_delta0) / 3.8)},
    }
    if ORIG_SRC is not None and ORIG_SRC.exists():
        from gemini_computer_use import uia_dsl as orig_dsl

        orig_cache = orig_dsl.UIADeltaCache()
        orig_out = orig_cache.encode("bench-lease", {"window": obs["window"], "elements": elems_orig}, full_tree=True)
        orig_str = json.dumps(orig_out, ensure_ascii=False, separators=(",", ":"))
        uia_res["orig_uia_dsl_full"] = {"chars": len(orig_str), "est_tokens": round(len(orig_str) / 3.8)}

    # Synthetic 1280x800 UI screenshot
    img = Image.new("RGB", (1280, 800), (245, 247, 250))
    d = ImageDraw.Draw(img)
    for y in range(20, 780, 48):
        d.rectangle([20, y, 1260, y + 38], fill=(255, 255, 255), outline=(210, 215, 224))
        d.rectangle([32, y + 8, 120, y + 30], fill=(37, 99, 235))
        d.text((140, y + 12), f"Row {y}: Settings panel option item / Config", fill=(30, 41, 59))

    img_res = {}
    for fmt, kw in [
        ("PNG", {"format": "PNG", "optimize": True}),
        ("JPEG_q80", {"format": "JPEG", "quality": 80}),
        ("WEBP_q75", {"format": "WEBP", "quality": 75, "method": 4}),
    ]:
        b = BytesIO()
        img.save(b, **kw)
        sz = len(b.getvalue())
        img_res[fmt] = {"bytes": sz, "kb": round(sz / 1024, 1)}

    png_b = BytesIO()
    img.save(png_b, format="PNG")
    ocr = uia_ocr.ocr_png_bytes(png_b.getvalue())
    ocr_full_json = json.dumps(ocr, ensure_ascii=False, indent=2)
    lang = ocr["language"]
    lines = ocr["lines"]
    ocr_compact = "\n".join(
        [f"OCR lang={lang} lines={len(lines)}"]
        + [f"{l['text']}|{l['rect'][0]},{l['rect'][1]},{l['rect'][2]},{l['rect'][3]}" for l in lines]
    )
    ocr_res = {
        "lines": len(lines),
        "before_full_json": {"chars": len(ocr_full_json), "est_tokens": round(len(ocr_full_json) / 3.8)},
        "after_compact_lines": {"chars": len(ocr_compact), "est_tokens": round(len(ocr_compact) / 3.8)},
    }
    return {"uia": uia_res, "image": img_res, "ocr": ocr_res}


async def main() -> None:
    print("=== 1. Codebase Scale ===")
    lite_core_files = ("win_api.py", "uia_ocr.py", "server.py")
    lite_lines = sum(len((LITE_DIR / f).read_text(encoding="utf-8").splitlines()) for f in lite_core_files)
    for f in lite_core_files:
        n = len((LITE_DIR / f).read_text(encoding="utf-8").splitlines())
        print(f"  lite/{f:12s}: {n} lines")
    print(f"  lite CORE TOTAL  : {len(lite_core_files)} files, {lite_lines} lines")

    if ORIG_ROOT is not None and ORIG_ROOT.exists():
        orig_py_f, orig_py_l = count_lines(ORIG_ROOT / "src" / "gemini_computer_use", (".py",))
        orig_cs_f, orig_cs_l = count_lines(ORIG_ROOT / "desktop", (".cs", ".xaml"))
        orig_ext_f, orig_ext_l = count_lines(ORIG_ROOT / "extension", (".js", ".ts", ".json", ".html", ".css"))
        orig_nh_f, orig_nh_l = count_lines(ORIG_ROOT / "native_host", (".py", ".cs", ".js", ".cmd", ".ps1"))
        print(f"  orig Python src  : {orig_py_f} files, {orig_py_l} lines")
        print(f"  orig C#/WPF      : {orig_cs_f} files, {orig_cs_l} lines")
        print(f"  orig Extension   : {orig_ext_f} files, {orig_ext_l} lines")
        print(f"  orig NativeHost  : {orig_nh_f} files, {orig_nh_l} lines")

    print("\n=== 2. Static Schema & Cold-Start (Real Stdio MCP) ===")
    lite_m = await measure_stdio_server("agy-computeruse", [str(LITE_DIR / "server.py")])
    print(f"  {lite_m}")
    if ORIG_ROOT is not None and ORIG_ROOT.exists():
        for prof in ("full", "lean"):
            try:
                m = await asyncio.wait_for(
                    measure_stdio_server(
                        f"orig_{prof}",
                        ["-m", "gemini_computer_use", "--stdio", "--no-bridge"],
                        cwd=str(ORIG_ROOT),
                        env_extra={"GEMINI_MCP_TOOL_PROFILE": prof},
                    ),
                    timeout=20.0,
                )
                print(f"  {m}")
            except Exception as e:
                print(f"  orig_{prof}: failed ({type(e).__name__}: {e})")

    print("\n=== 3. Runtime Token & Payload Benchmarks ===")
    media = await asyncio.to_thread(bench_uia_and_media)
    print(json.dumps(media, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

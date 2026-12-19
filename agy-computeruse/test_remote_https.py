"""End-to-end test for remote_https.py (OAuth 2.1 + PKCE + DCR + Streamable HTTP /mcp)."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from hashlib import sha256
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

LITE_DIR = Path(__file__).resolve().parent


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(
    url: str,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    opener = build_opener(_NoRedirect())
    req = Request(url, data=data, headers=headers or {}, method=method)
    try:
        with opener.open(req, timeout=15) as r:
            return r.status, dict(r.headers.items()), r.read()
    except HTTPError as e:
        return e.code, dict(e.headers.items()), e.read()


def _wait_port(port: int, timeout: float = 12.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return
        except OSError:
            time.sleep(0.15)
    raise RuntimeError(f"Port {port} did not open")


def _parse_mcp_json(body: bytes) -> dict[str, Any]:
    raw_txt = body.decode("utf-8", errors="replace")
    json_line = next(
        (ln[5:].strip() for ln in raw_txt.splitlines() if ln.startswith("data:")),
        raw_txt,
    )
    return json.loads(json_line)


def _mcp_init(
    base: str,
    host: str,
    access_token: str,
    endpoint: str = "/mcp",
    expected_name: str = "gemini-mcp",
) -> dict[str, str]:
    mcp_headers = {
        "Host": host,
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    init_req = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        }
    ).encode("utf-8")
    st, hdrs, body = _http(f"{base}{endpoint}", method="POST", data=init_req, headers=mcp_headers)
    assert st == 200, f"mcp init {endpoint} failed: {st} {body}"
    init_info = _parse_mcp_json(body)["result"]["serverInfo"]
    assert init_info.get("name") == expected_name, f"unexpected serverInfo.name: {init_info}"
    assert init_info.get("title") == expected_name, f"unexpected serverInfo.title: {init_info}"
    icon_srcs = [item.get("src") for item in init_info.get("icons") or [] if isinstance(item, dict)]
    assert f"https://{host}/icon.png" in icon_srcs, f"missing icon.png in serverInfo.icons: {init_info}"
    if endpoint == "/mcp":
        for icon_path, expect_mime in (
            ("/icon.png", "image/png"),
            ("/favicon.ico", "image/x-icon"),
            ("/icon.svg", "image/svg+xml"),
        ):
            ist, ihdrs, ibody = _http(f"{base}{icon_path}")
            ct = ihdrs.get("content-type") or ihdrs.get("Content-Type") or ""
            assert ist == 200 and expect_mime in ct and len(ibody) > 100, (
                f"icon route {icon_path} failed: {ist} {ct} len={len(ibody)}"
            )
    sid = hdrs.get("mcp-session-id") or hdrs.get("Mcp-Session-Id")
    if sid:
        mcp_headers["mcp-session-id"] = sid

    notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
    st, _, _ = _http(f"{base}{endpoint}", method="POST", data=notif, headers=mcp_headers)
    assert st in (200, 202), f"initialized notif {endpoint} failed: {st}"
    return mcp_headers


def _call_tool_raw(
    base: str,
    mcp_headers: dict[str, str],
    req_id: int,
    name: str,
    arguments: dict[str, Any],
    endpoint: str = "/mcp",
) -> tuple[bool, list[dict[str, Any]], dict[str, Any]]:
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    ).encode("utf-8")
    st, _, body = _http(f"{base}{endpoint}", method="POST", data=payload, headers=mcp_headers)
    assert st == 200, f"tools/call {name} on {endpoint} HTTP {st}: {body}"
    msg = _parse_mcp_json(body)
    if "error" in msg:
        return True, [{"type": "text", "text": json.dumps(msg["error"], ensure_ascii=False)}], msg
    result = msg.get("result", {})
    is_error = bool(result.get("isError") or result.get("is_error"))
    content = [item for item in result.get("content", []) if isinstance(item, dict)]
    return is_error, content, result


def _call_tool(
    base: str,
    mcp_headers: dict[str, str],
    req_id: int,
    name: str,
    arguments: dict[str, Any],
    endpoint: str = "/mcp",
) -> tuple[bool, str]:
    is_error, content, _ = _call_tool_raw(base, mcp_headers, req_id, name, arguments, endpoint=endpoint)
    texts = [item.get("text", "") for item in content if item.get("type") == "text"]
    return is_error, "\n".join(texts)


def _start_server(
    port: int,
    origin: str,
    pin: str,
    data_root: Path,
    dummy_cfg: Path,
) -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [
            sys.executable,
            str(LITE_DIR / "remote_https.py"),
            "--no-tunnel",
            "--no-mutex",
            "--config",
            str(dummy_cfg),
            "--port",
            str(port),
            "--origin",
            origin,
            "--pin",
            pin,
            "--data-root",
            str(data_root),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    _wait_port(port)
    return proc


def _stop_server(proc: subprocess.Popen[str] | None, port: int | None = None) -> None:
    if proc is None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=4)
    except subprocess.TimeoutExpired:
        proc.kill()
    if port is not None:
        deadline = time.time() + 3.0
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    time.sleep(0.05)
            except OSError:
                break


def main() -> None:
    port = 18801
    host = "your-gateway.example.ts.net"
    origin = f"https://{host}"
    base = f"http://127.0.0.1:{port}"
    pin = "246810"
    state_bak = None
    state_file = LITE_DIR / ".remote_oauth.json"
    if state_file.exists():
        state_bak = state_file.read_bytes()
        state_file.unlink()

    proc: subprocess.Popen[str] | None = None
    with tempfile.TemporaryDirectory() as sandbox_root, tempfile.TemporaryDirectory() as outside_root:
        allowed_dir = Path(sandbox_root).resolve()
        outside_dir = Path(outside_root).resolve()
        dummy_cfg = allowed_dir / "nonexistent_remote_config.json"

        try:
            proc = _start_server(port, origin, pin, allowed_dir, dummy_cfg)

            # 1. Unauthenticated /mcp -> 401 + WWW-Authenticate
            st, hdrs, _ = _http(f"{base}/mcp", headers={"Host": host})
            assert st == 401, f"expected 401, got {st}"
            www = hdrs.get("www-authenticate") or hdrs.get("WWW-Authenticate") or ""
            assert f"{origin}/.well-known/oauth-protected-resource" in www, (
                f"bad WWW-Authenticate: {www}"
            )
            print("[PASS] 401 + WWW-Authenticate discovery")

            # 2. Well-known metadata
            st, _, body = _http(f"{base}/.well-known/oauth-protected-resource")
            assert st == 200
            prm = json.loads(body)
            assert prm["resource"] == f"{origin}/mcp" and origin in prm["authorization_servers"]
            st, _, body = _http(f"{base}/.well-known/oauth-authorization-server")
            assert st == 200
            asm = json.loads(body)
            assert asm["issuer"] == origin and "S256" in asm["code_challenge_methods_supported"]
            print("[PASS] RFC 9728 & RFC 8414 metadata")

            # 3. Dynamic Client Registration (RFC 7591)
            redirect_uri = "https://oauth-redirect.googleusercontent.com/r/gemini-test"
            reg_body = json.dumps(
                {
                    "client_name": "Gemini App Test",
                    "redirect_uris": [redirect_uri],
                    "token_endpoint_auth_method": "none",
                }
            ).encode("utf-8")
            st, _, body = _http(
                f"{base}/register",
                method="POST",
                data=reg_body,
                headers={"Content-Type": "application/json"},
            )
            assert st == 201, f"register failed: {st} {body}"
            client_id = json.loads(body)["client_id"]
            print(f"[PASS] RFC 7591 DCR (client_id={client_id})")

            # 4. PKCE + /authorize (wrong PIN rejected, right PIN redirects with code & iss)
            verifier = secrets.token_urlsafe(48)
            challenge = (
                urlsafe_b64encode(sha256(verifier.encode("ascii")).digest())
                .decode("ascii")
                .rstrip("=")
            )
            auth_params = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "mcp:tools",
                "state": "xyz-123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": f"{origin}/mcp",
            }
            st, _, body = _http(f"{base}/authorize?{urlencode(auth_params)}")
            assert st == 200 and "PIN" in body.decode("utf-8")
            bad_form = urlencode({**auth_params, "pin": "000000", "decision": "approve"}).encode(
                "utf-8"
            )
            st, _, body = _http(
                f"{base}/authorize",
                method="POST",
                data=bad_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 200 and "不正确" in body.decode("utf-8")
            good_form = urlencode({**auth_params, "pin": pin, "decision": "approve"}).encode("utf-8")
            st, hdrs, _ = _http(
                f"{base}/authorize",
                method="POST",
                data=good_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 302, f"expected 302, got {st}"
            loc = hdrs.get("location") or hdrs.get("Location") or ""
            qs = parse_qs(urlsplit(loc).query)
            assert qs["state"] == ["xyz-123"] and qs["iss"] == [origin]
            code = qs["code"][0]
            print("[PASS] /authorize PIN validation & PKCE redirect")

            # 5. /token exchange + refresh_token rotation
            tok_form = urlencode(
                {
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": verifier,
                }
            ).encode("utf-8")
            st, _, body = _http(
                f"{base}/token",
                method="POST",
                data=tok_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 200, f"token failed: {st} {body}"
            tok = json.loads(body)
            access_token, refresh_token = tok["access_token"], tok["refresh_token"]

            ref_form = urlencode(
                {
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": refresh_token,
                }
            ).encode("utf-8")
            st, _, body = _http(
                f"{base}/token",
                method="POST",
                data=ref_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 200, f"refresh failed: {st} {body}"
            ref_tok = json.loads(body)
            access_token = ref_tok["access_token"]
            persisted_refresh_token = ref_tok["refresh_token"]
            print("[PASS] /token exchange & refresh rotation")

            # 6. Authenticated Streamable HTTP MCP initialize + tools/list (26 tools) + slim schema checks
            mcp_headers = _mcp_init(base, host, access_token)
            list_req = json.dumps(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
            ).encode("utf-8")
            st, list_hdrs, body = _http(f"{base}/mcp", method="POST", data=list_req, headers=mcp_headers)
            assert st == 200
            list_ct = (list_hdrs.get("content-type") or list_hdrs.get("Content-Type") or "").lower()
            assert "application/json" in list_ct, f"expected direct application/json response, got {list_ct!r}"
            raw_tools = _parse_mcp_json(body)["result"]["tools"]
            full_tools_chars = len(json.dumps(raw_tools, ensure_ascii=False, separators=(",", ":")))
            tools = [t["name"] for t in raw_tools]
            assert len(tools) == 26, f"expected 26 tools, got {len(tools)}: {tools}"
            for expected in (
                "observe_window",
                "get_status",
                "emergency_stop",
                "resume_control",
                "read_file",
                "write_file",
                "edit_file",
                "list_directory",
                "mkdir",
                "move_path",
                "delete_path",
                "search_files",
                "read_files_batch",
                "shell_run",
            ):
                assert expected in tools, f"missing expected tool: {expected}"

            def _assert_slim(node: Any, ctx_path: str) -> None:
                if isinstance(node, dict):
                    assert "title" not in node, f"title leaked at {ctx_path}: {node}"
                    assert not ("default" in node and node["default"] is None), (
                        f"default:null leaked at {ctx_path}: {node}"
                    )
                    for k, v in node.items():
                        _assert_slim(v, f"{ctx_path}.{k}")
                elif isinstance(node, list):
                    for i, v in enumerate(node):
                        _assert_slim(v, f"{ctx_path}[{i}]")

            by_name = {t["name"]: t for t in raw_tools}
            for tname, tdef in by_name.items():
                assert "outputSchema" not in tdef, f"outputSchema leaked on {tname}: {tdef}"
                _assert_slim(tdef["inputSchema"], tname)
            assert set(by_name["shell_run"]["inputSchema"]["properties"]["engine"]["enum"]) == {
                "powershell",
                "cmd",
            }
            rfb_paths = by_name["read_files_batch"]["inputSchema"]["properties"]["paths"]
            assert rfb_paths["type"] == "array" and rfb_paths["items"]["type"] == "string"
            print(
                f"[PASS] Streamable HTTP MCP tools/list ({len(tools)} tools, {full_tools_chars} chars, slim schema verified)"
            )

            # 7. fs_tools full CRUD + safety guards (mkdir, write, read, move, delete, allowed_roots)
            nested_dir = allowed_dir / "alpha" / "beta"
            err, txt = _call_tool(base, mcp_headers, 10, "mkdir", {"path": str(nested_dir)})
            assert not err and nested_dir.is_dir(), f"mkdir failed: {txt}"

            file_a = nested_dir / "hello.txt"
            err, txt = _call_tool(
                base,
                mcp_headers,
                11,
                "write_file",
                {"path": str(file_a), "content": "remote-mcp-ok"},
            )
            assert not err, f"write_file failed: {txt}"

            err, txt = _call_tool(base, mcp_headers, 12, "read_file", {"path": str(file_a)})
            assert not err and "remote-mcp-ok" in txt, f"read_file failed: {txt}"

            # list_directory compact format
            err, txt = _call_tool(base, mcp_headers, 120, "list_directory", {"path": str(nested_dir)})
            assert not err and txt.startswith("DIR ") and "F hello.txt " in txt, f"list_directory compact format failed: {txt}"

            # read_file default 200-line / 24KB truncation (both >24KB and <24KB >200-line files) + explicit tail read
            big_file = nested_dir / "big.txt"
            big_lines = [f"LINE-{i:04d} " + ("x" * 180) for i in range(1, 501)]
            big_file.write_text("\n".join(big_lines), encoding="utf-8")
            assert big_file.stat().st_size > 24576
            err, txt = _call_tool(base, mcp_headers, 121, "read_file", {"path": str(big_file)})
            assert not err and "LINE-0001 " in txt and "LINE-0201 " not in txt, (
                f"Expected 200-line/24KB head truncation on large file: tail={txt[-200:]!r}"
            )
            assert "[truncated: total 500 lines," in txt and "pass start_line/end_line to read more]" in txt, (
                f"Missing truncation notice: {txt[-200:]!r}"
            )
            err, txt = _call_tool(
                base, mcp_headers, 122, "read_file", {"path": str(big_file), "start_line": 495, "end_line": 500}
            )
            assert not err and "495: LINE-0495 " in txt and "500: LINE-0500 " in txt, (
                f"Expected explicit tail range read: {txt!r}"
            )
            big_file.unlink()

            many_lines_file = nested_dir / "many_short.txt"
            many_lines_file.write_text("\n".join(f"S-{i:03d}" for i in range(1, 261)), encoding="utf-8")
            assert many_lines_file.stat().st_size < 24576
            err, txt = _call_tool(base, mcp_headers, 123, "read_file", {"path": str(many_lines_file)})
            assert not err and "S-001" in txt and "S-200" in txt and "S-201" not in txt, (
                f"Expected 200-line guard on <24KB file: tail={txt[-120:]!r}"
            )
            assert "[truncated: total 260 lines," in txt
            many_lines_file.unlink()

            file_b = nested_dir / "renamed.txt"
            err, txt = _call_tool(
                base,
                mcp_headers,
                13,
                "move_path",
                {"source": str(file_a), "destination": str(file_b)},
            )
            assert not err and file_b.is_file() and not file_a.exists(), f"move_path failed: {txt}"

            # delete_path confirm=False rejected
            err, txt = _call_tool(
                base,
                mcp_headers,
                14,
                "delete_path",
                {"path": str(file_b), "confirm": False},
            )
            assert err and "confirm=True" in txt, f"expected confirm=False rejection, got: {err} {txt}"

            # delete_path non-empty dir without recursive=True rejected
            err, txt = _call_tool(
                base,
                mcp_headers,
                15,
                "delete_path",
                {"path": str(nested_dir), "confirm": True, "recursive": False},
            )
            assert err and "not empty" in txt, f"expected non-empty rejection, got: {err} {txt}"

            # delete_path protected system/drive root rejected
            for protected in (r"C:\\", r"C:\Windows", r"C:\Users"):
                err, txt = _call_tool(
                    base,
                    mcp_headers,
                    16,
                    "delete_path",
                    {"path": protected, "confirm": True, "recursive": True},
                )
                assert err, f"expected protected path rejection for {protected}, got: {txt}"

            # allowed_roots out-of-bounds rejected
            outside_file = outside_dir / "escape.txt"
            err, txt = _call_tool(
                base,
                mcp_headers,
                17,
                "write_file",
                {"path": str(outside_file), "content": "nope"},
            )
            assert err and "outside allowed roots" in txt, f"expected allowed_roots rejection: {txt}"

            # delete_path recursive=True succeeds
            err, txt = _call_tool(
                base,
                mcp_headers,
                18,
                "delete_path",
                {"path": str(allowed_dir / "alpha"), "confirm": True, "recursive": True},
            )
            assert not err and not (allowed_dir / "alpha").exists(), f"recursive delete failed: {txt}"
            print("[PASS] Remote MCP fs_tools (mkdir/write/read/move/delete + safety guards)")

            # 7b. Compound fs tools: search_files (glob + content + regex + skip dirs) & read_files_batch (slices + budget + partial error)
            search_root = allowed_dir / "search_lab"
            (search_root / "sub").mkdir(parents=True)
            (search_root / ".git").mkdir(parents=True)
            (search_root / ".git" / "ignored.py").write_text("NEEDLE_TOKEN inside git", encoding="utf-8")
            sf1 = search_root / "a.py"
            sf2 = search_root / "sub" / "b.txt"
            sf1.write_text("line1\nNEEDLE_TOKEN alpha\nline3\nline4\n", encoding="utf-8")
            sf2.write_text("hello\nneedle_token beta\nworld\n", encoding="utf-8")

            err, txt = _call_tool(
                base,
                mcp_headers,
                190,
                "search_files",
                {"path": str(search_root), "glob": "*.py"},
            )
            assert not err and "mode=files matches=1" in txt and "a.py " in txt and "ignored.py" not in txt, (
                f"search_files glob mode failed: {txt!r}"
            )

            err, txt = _call_tool(
                base,
                mcp_headers,
                191,
                "search_files",
                {"path": str(search_root), "query": "NEEDLE_TOKEN"},
            )
            assert (
                not err
                and "mode=content matches=2" in txt
                and "a.py:2: NEEDLE_TOKEN alpha" in txt
                and "sub/b.txt:2: needle_token beta" in txt
                and "ignored.py" not in txt
            ), f"search_files content mode failed: {txt!r}"

            err, txt = _call_tool(
                base,
                mcp_headers,
                192,
                "search_files",
                {"path": str(search_root), "query": r"alpha|gamma", "regex": True, "case_sensitive": True},
            )
            assert not err and "matches=1" in txt and "a.py:2:" in txt, (
                f"search_files regex mode failed: {txt!r}"
            )

            err, txt = _call_tool(
                base,
                mcp_headers,
                193,
                "read_files_batch",
                {
                    "paths": [
                        f"{sf1}:2-3",
                        str(sf2),
                        str(outside_dir / "nope.txt"),
                    ]
                },
            )
            assert (
                not err
                and "2: NEEDLE_TOKEN alpha" in txt
                and "3: line3" in txt
                and "needle_token beta" in txt
                and "outside allowed roots" in txt
            ), f"read_files_batch failed: {txt!r}"
            print("[PASS] Remote MCP search_files & read_files_batch")

            # 8. shell_run normal, timeout, head+tail truncation, dangerous command block, emergency_stop & resume_control
            err, txt = _call_tool(
                base,
                mcp_headers,
                20,
                "shell_run",
                {
                    "engine": "powershell",
                    "command": "Write-Output 'shell-ps-ok'",
                    "cwd": str(allowed_dir),
                    "timeout_s": 10,
                },
            )
            assert not err, f"shell_run powershell failed: {txt}"
            assert txt.startswith("OK rc=0 ") and "shell-ps-ok" in txt, f"unexpected ps_res: {txt!r}"

            err, txt = _call_tool(
                base,
                mcp_headers,
                21,
                "shell_run",
                {
                    "engine": "cmd",
                    "command": "echo shell-cmd-ok",
                    "cwd": str(allowed_dir),
                    "timeout_s": 10,
                },
            )
            assert not err, f"shell_run cmd failed: {txt}"
            assert txt.startswith("OK rc=0 ") and "shell-cmd-ok" in txt, f"unexpected cmd_res: {txt!r}"

            # Trailing whitespace stripping + collapsing 3+ blank lines
            err, txt = _call_tool(
                base,
                mcp_headers,
                211,
                "shell_run",
                {
                    "engine": "cmd",
                    "command": "echo col1   & echo. & echo. & echo. & echo col2   ",
                    "cwd": str(allowed_dir),
                    "timeout_s": 10,
                },
            )
            assert not err and "col1\n\ncol2" in txt and "col1   " not in txt and "\n\n\n" not in txt, (
                f"Expected shell output noise cleanup: {txt!r}"
            )

            # Head+tail truncation when exceeding max_kb
            err, txt = _call_tool(
                base,
                mcp_headers,
                210,
                "shell_run",
                {
                    "engine": "powershell",
                    "command": "Write-Output 'HEAD-MARK'; 1..200 | ForEach-Object { Write-Output ('MID-' + $_ + '-' + ('a' * 30)) }; Write-Output 'TAIL-MARK'",
                    "cwd": str(allowed_dir),
                    "timeout_s": 10,
                    "max_kb": 1,
                },
            )
            assert not err, f"shell_run truncation call errored: {txt}"
            head_line = txt.splitlines()[0]
            assert head_line.startswith("OK rc=0 ") and " TRUNC" in head_line, f"expected TRUNC header: {head_line!r}"
            assert "HEAD-MARK" in txt and "...[omitted " in txt and "TAIL-MARK" in txt, (
                f"expected head+omitted+tail markers in truncated output: {txt[:200]!r} ... {txt[-200:]!r}"
            )

            # Timeout termination
            err, txt = _call_tool(
                base,
                mcp_headers,
                22,
                "shell_run",
                {
                    "engine": "powershell",
                    "command": "Start-Sleep -Seconds 10",
                    "cwd": str(allowed_dir),
                    "timeout_s": 1,
                },
            )
            assert not err, f"shell_run timeout call errored unexpectedly: {txt}"
            assert txt.startswith("TIMEOUT rc=None "), f"expected TIMEOUT output: {txt!r}"

            # Dangerous commands blocked
            for bad_cmd in ("format C:", "shutdown /s /t 0", "diskpart", "Clear-Disk -Number 0"):
                err, txt = _call_tool(
                    base,
                    mcp_headers,
                    23,
                    "shell_run",
                    {"engine": "powershell", "command": bad_cmd},
                )
                assert err and "blocked" in txt.lower(), f"expected block for {bad_cmd}: {txt}"

            # emergency_stop blocks shell_run, resume_control restores it
            err, _ = _call_tool(base, mcp_headers, 24, "emergency_stop", {})
            assert not err
            err, txt = _call_tool(
                base,
                mcp_headers,
                25,
                "shell_run",
                {"engine": "cmd", "command": "echo blocked-by-stop"},
            )
            assert err and "emergency stop" in txt.lower(), f"expected emergency stop block: {txt}"

            err, _ = _call_tool(base, mcp_headers, 26, "resume_control", {})
            assert not err
            err, txt = _call_tool(
                base,
                mcp_headers,
                27,
                "shell_run",
                {"engine": "cmd", "command": "echo resumed-ok"},
            )
            assert not err and txt.startswith("OK rc=0 ") and "resumed-ok" in txt, f"unexpected resumed output: {txt!r}"
            print("[PASS] Remote MCP shell_run (normal/truncation/timeout/blocklist/emergency_stop/resume)")

            # 9. Desktop get_status + remote screenshot ImageContent verification
            err, txt = _call_tool(base, mcp_headers, 30, "get_status", {})
            assert not err and "agy-computeruse" in txt
            err, shot_content, _ = _call_tool_raw(
                base, mcp_headers, 301, "screenshot", {"full_screen": True, "max_edge": 320}
            )
            assert not err, f"remote screenshot failed: {shot_content}"
            shot_texts = [c.get("text", "") for c in shot_content if c.get("type") == "text"]
            shot_imgs = [c for c in shot_content if c.get("type") == "image"]
            assert shot_texts and shot_texts[0].startswith("IMG "), f"bad remote screenshot meta: {shot_content}"
            assert len(shot_imgs) == 1 and shot_imgs[0].get("mimeType") == "image/webp" and len(shot_imgs[0].get("data", "")) > 50, (
                f"expected WebP ImageContent from remote screenshot: {shot_content}"
            )
            err, ba_content, _ = _call_tool_raw(
                base,
                mcp_headers,
                302,
                "batch_actions",
                {"steps": [{"action": "wait", "ms": 10}], "after": "screenshot", "settle_ms": 0},
            )
            assert not err, f"remote batch_actions after=screenshot failed: {ba_content}"
            assert any(c.get("type") == "image" and c.get("mimeType") == "image/webp" for c in ba_content), (
                f"expected closed-loop WebP image from remote batch_actions: {ba_content}"
            )
            print("[PASS] Remote MCP desktop get_status + screenshot + closed-loop batch_actions ImageContent")

            # 9b. Confirm /mcp-fs is removed (404) and /health exposes only /mcp
            st, _, _ = _http(f"{base}/mcp-fs", headers={"Host": host})
            assert st == 404, f"expected 404 on removed /mcp-fs, got {st}"
            st, _, body = _http(f"{base}/health")
            health_obj = json.loads(body)
            assert st == 200 and health_obj.get("mcp") == f"{origin}/mcp" and "mcp_fs" not in health_obj

            # 10. OAuth Refresh Token persistence across server process restarts
            _stop_server(proc, port=port)
            proc = None
            proc = _start_server(port, origin, pin, allowed_dir, dummy_cfg)

            ref_form2 = urlencode(
                {
                    "grant_type": "refresh_token",
                    "client_id": client_id,
                    "refresh_token": persisted_refresh_token,
                }
            ).encode("utf-8")
            st, _, body = _http(
                f"{base}/token",
                method="POST",
                data=ref_form2,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 200, f"post-restart refresh failed: {st} {body}"
            new_access_token = json.loads(body)["access_token"]
            mcp_headers2 = _mcp_init(base, host, new_access_token)
            err, txt = _call_tool(base, mcp_headers2, 31, "get_status", {})
            assert not err and "agy-computeruse" in txt
            print("[PASS] OAuth refresh_token persistence across server restart")

            print("ALL 11 REMOTE HTTPS E2E CHECKS PASSED")
        finally:
            _stop_server(proc)
            if state_bak is not None:
                state_file.write_bytes(state_bak)
            elif state_file.exists():
                state_file.unlink()


if __name__ == "__main__":
    main()

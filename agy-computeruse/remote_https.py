"""Ultra-lightweight remote HTTPS MCP (Desktop + Local FS + Shell) with OAuth 2.1 & SSH tunnel.

Exposes a single Streamable HTTP endpoint:
- /mcp (26 tools): 16 agy-computeruse desktop + 9 local filesystem + 1 shell_run

Protected by standard MCP OAuth 2.1 (RFC 9728/8414/7591 + PKCE S256 + CIMD +
6-digit pairing PIN + 30-day persistent refresh tokens) and designed for silent
headless execution under Windows pythonw.exe.
"""

from __future__ import annotations

import argparse
import asyncio
from base64 import urlsafe_b64encode
from contextlib import asynccontextmanager
import ctypes
from hashlib import sha256
import html
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

_DIR = Path(__file__).resolve().parent
if str(_DIR) not in sys.path:
    sys.path.insert(0, str(_DIR))

import uvicorn  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.datastructures import Headers  # noqa: E402
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response  # noqa: E402

try:
    from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
    from mcp.types import Icon  # noqa: E402
except ImportError:  # pragma: no cover - allows pure-Python unit tests without mcp
    TransportSecuritySettings = None  # type: ignore[misc, assignment]
    Icon = None  # type: ignore[misc, assignment]

import fs_tools  # noqa: E402
import shell_tools  # noqa: E402

try:
    import server as desktop_server  # noqa: E402
except (ImportError, AttributeError, OSError):  # pragma: no cover - non-Windows import guard
    desktop_server = None  # type: ignore[assignment]

DEFAULT_GATEWAY_DIR = Path(
    os.environ.get("REMOTE_MCP_GATEWAY_DIR", str(_DIR / ".state" / "ssh-v2"))
)
DEFAULT_CONFIG_PATH = _DIR / "remote_config.json"
STATE_PATH = _DIR / ".remote_oauth.json"
LOG_PATH = _DIR / "remote.log"
MUTEX_NAME = r"Local\AgyComputerUseRemoteMCP"
MAX_LOG_BYTES_CAP = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 2

MCP_SCOPE = "mcp:tools"
REMOTE_SERVER_NAME = "gemini-mcp"
REMOTE_SERVER_INSTRUCTIONS = (
    "Windows desktop, local FS, and shell MCP (gemini-mcp). "
    "Minimize turns: skip list_windows when title_contains/process is known; "
    "pass after='observe' or 'screenshot' on batch_actions/uia_action/click_text to get post-action UI in the same turn; "
    "prefer search_files + read_files_batch for files, batch_actions for multi-step GUI, and shell_run for commands. "
    "For desktop prefer observe_window + uia_action (fallback: click_text, or screenshot with coord_space='screenshot' "
    "+ mouse/keyboard_action). Press Esc anytime for emergency stop."
)
ACCESS_TTL = 24 * 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 180
REFRESH_GRACE = 60

_EXTRA_TOOLS_REGISTERED = False

DEFAULT_CONFIG: dict[str, Any] = {
    "gateway_dir": str(DEFAULT_GATEWAY_DIR),
    "origin": None,
    "port": 8001,
    "remote_port": 18001,
    "data_roots": [],
    "shell_default_timeout_s": shell_tools.DEFAULT_TIMEOUT_S,
    "shell_max_timeout_s": shell_tools.MAX_TIMEOUT_S,
    "log_max_bytes": MAX_LOG_BYTES_CAP,
}

logger = logging.getLogger("agy_computeruse.remote")

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-~+/]+=*"), r"\1[REDACTED]"),
    (re.compile(r"\bwdl(?:[ar]_|s-)[A-Za-z0-9_\-]{8,}\b"), "[REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b(pin|client_secret|refresh_token|access_token)\s*[:=]\s*['\"]?[^\s,'\"&;]+['\"]?"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
]


def redact_secrets(text: str) -> str:
    """Mask sensitive credentials (PIN, tokens, secrets, private keys) from log strings."""
    masked = text
    for pattern, repl in _SECRET_PATTERNS:
        masked = pattern.sub(repl, masked)
    return masked


class _SecretRedactingFilter(logging.Filter):
    """Defense-in-depth logging filter preventing secrets from reaching remote.log."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = redact_secrets(rendered)
        record.args = ()
        return True


_SDK_LOGGERS = (
    "mcp.server.streamable_http_manager",
    "mcp.server.streamable_http",
    "mcp.server.runner",
)


def setup_logging(log_path: Path = LOG_PATH, max_bytes: int = MAX_LOG_BYTES_CAP) -> logging.Logger:
    """Configure rotating file logging (<= 2 MB, 2 backups) safe for pythonw.exe."""
    clamped_bytes = max(65536, min(MAX_LOG_BYTES_CAP, int(max_bytes)))
    log_path.parent.mkdir(parents=True, exist_ok=True)

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    logger.setLevel(logging.INFO)
    logger.propagate = False

    file_handler = RotatingFileHandler(
        filename=str(log_path),
        maxBytes=clamped_bytes,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    )
    file_handler.addFilter(_SecretRedactingFilter())
    logger.addHandler(file_handler)

    for sdk_name in _SDK_LOGGERS:
        sdk_log = logging.getLogger(sdk_name)
        for h in list(sdk_log.handlers):
            if getattr(h, "_wdl_remote_file", False):
                sdk_log.removeHandler(h)
        file_handler._wdl_remote_file = True  # type: ignore[attr-defined]
        sdk_log.addHandler(file_handler)
        sdk_log.setLevel(logging.WARNING)
        sdk_log.propagate = False
    return logger


def _console_print(msg: str) -> None:
    """Write to stdout only when an interactive console is attached (safe under pythonw.exe)."""
    if sys.stdout is None:
        return
    try:
        print(msg, flush=True)
    except OSError:
        pass


class SingleInstanceMutex:
    """Windows Named Mutex guard preventing duplicate background instances."""

    ERROR_ALREADY_EXISTS = 183

    def __init__(self, name: str = MUTEX_NAME) -> None:
        self.name = name
        self._handle: Any = None
        self._kernel32: Any = None

    def acquire(self) -> bool:
        if os.name != "nt":
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool

        handle = kernel32.CreateMutexW(None, False, self.name)
        if not handle:
            return False
        last_err = ctypes.get_last_error()
        if last_err == self.ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False
        self._kernel32 = kernel32
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(self._handle)
            except Exception:
                pass
        self._handle = None
        self._kernel32 = None


def _is_placeholder(val: Any) -> bool:
    return isinstance(val, str) and "<YOUR_" in val


def load_remote_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load remote_config.json if present, merging with safe defaults."""
    cfg = dict(DEFAULT_CONFIG)
    cfg["data_roots"] = list(DEFAULT_CONFIG["data_roots"])
    if not config_path.is_file():
        return cfg
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to parse config %s: %s; using defaults", config_path, exc)
        return cfg
    if not isinstance(raw, dict):
        return cfg

    if raw.get("gateway_dir") and not _is_placeholder(raw["gateway_dir"]):
        cfg["gateway_dir"] = str(raw["gateway_dir"])
    if raw.get("origin") and not _is_placeholder(raw["origin"]):
        cfg["origin"] = str(raw["origin"]).strip()
    if raw.get("port") is not None:
        cfg["port"] = int(raw["port"])
    if raw.get("remote_port") is not None:
        cfg["remote_port"] = int(raw["remote_port"])
    if isinstance(raw.get("data_roots"), list):
        cfg["data_roots"] = [
            str(item).strip()
            for item in raw["data_roots"]
            if isinstance(item, str) and item.strip() and not _is_placeholder(item)
        ]
    if raw.get("shell_default_timeout_s") is not None:
        cfg["shell_default_timeout_s"] = int(raw["shell_default_timeout_s"])
    if raw.get("shell_max_timeout_s") is not None:
        cfg["shell_max_timeout_s"] = int(raw["shell_max_timeout_s"])
    if raw.get("log_max_bytes") is not None:
        cfg["log_max_bytes"] = int(raw["log_max_bytes"])
    return cfg


def _sha256(val: str) -> str:
    return sha256(val.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    return urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


def _valid_redirect(uri: str) -> bool:
    try:
        p = urlsplit(uri)
    except ValueError:
        return False
    if p.fragment:
        return False
    if p.scheme == "https" and bool(p.hostname):
        return True
    if p.scheme == "http" and p.hostname in {"127.0.0.1", "localhost", "::1"}:
        return True
    return False


class LiteOAuth:
    """Minimal, persistent OAuth 2.1 (PKCE S256 + DCR + CIMD) for Gemini App."""

    def __init__(self, origin: str, state_path: Path, pin_override: str | None = None) -> None:
        self.origin = origin.rstrip("/")
        self.resource = f"{self.origin}/mcp"
        self.state_path = state_path
        self._lock = threading.Lock()
        self._codes: dict[str, dict[str, Any]] = {}
        self._cimd_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._state = self._load(pin_override)

    def _load(self, pin_override: str | None) -> dict[str, Any]:
        data: dict[str, Any] = {"pin": "", "clients": {}, "access": {}, "refresh": {}}
        if self.state_path.is_file():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data.update({k: loaded.get(k, data[k]) for k in data})
            except (OSError, json.JSONDecodeError):
                pass
        if pin_override:
            data["pin"] = pin_override.strip()
        elif not data.get("pin"):
            data["pin"] = f"{secrets.randbelow(900000) + 100000}"
        self._save_data(data)
        return data

    def _save_data(self, data: dict[str, Any]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    def _save(self) -> None:
        self._save_data(self._state)

    @property
    def pin(self) -> str:
        return str(self._state["pin"])

    def www_authenticate(self, resource_path: str = "/mcp") -> str:
        suffix = "" if resource_path == "/mcp" else resource_path
        return (
            f'Bearer resource_metadata="{self.origin}/.well-known/oauth-protected-resource{suffix}", '
            f'scope="{MCP_SCOPE}"'
        )

    def prm(self, resource_path: str = "/mcp") -> dict[str, Any]:
        return {
            "resource": f"{self.origin}{resource_path}",
            "authorization_servers": [self.origin],
            "scopes_supported": [MCP_SCOPE],
            "bearer_methods_supported": ["header"],
        }

    def asm(self) -> dict[str, Any]:
        return {
            "issuer": self.origin,
            "authorization_endpoint": f"{self.origin}/authorize",
            "token_endpoint": f"{self.origin}/token",
            "registration_endpoint": f"{self.origin}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            "scopes_supported": [MCP_SCOPE],
            "authorization_response_iss_parameter_supported": True,
            "client_id_metadata_document_supported": True,
        }

    def _fetch_cimd(self, client_id: str) -> dict[str, Any] | None:
        try:
            req = Request(
                client_id,
                headers={"Accept": "application/json", "User-Agent": REMOTE_SERVER_NAME},
            )
            with urlopen(req, timeout=5) as resp:
                doc = json.loads(resp.read(65536).decode("utf-8"))
            uris = doc.get("redirect_uris")
            if (
                doc.get("client_id") == client_id
                and isinstance(uris, list)
                and uris
                and all(_valid_redirect(u) for u in uris)
            ):
                return {
                    "client_id": client_id,
                    "client_name": str(doc.get("client_name") or client_id)[:120],
                    "redirect_uris": uris,
                    "auth_method": doc.get("token_endpoint_auth_method", "none"),
                    "secret_hash": None,
                }
        except Exception:
            return None
        return None

    async def _resolve_client(self, client_id: str) -> dict[str, Any] | None:
        if not client_id:
            return None
        with self._lock:
            c = self._state["clients"].get(client_id)
            if c is not None:
                return c
            cached = self._cimd_cache.get(client_id)
            if cached and cached[0] > time.time():
                return cached[1]
        if client_id.startswith("https://"):
            rec = await asyncio.to_thread(self._fetch_cimd, client_id)
            if rec is not None:
                with self._lock:
                    self._cimd_cache[client_id] = (time.time() + 300, rec)
                return rec
        return None

    def check_bearer(self, auth_header: str) -> tuple[bool, str]:
        """Single-pass bearer auth check (1 SHA-256, 1 lock, in-memory expiry eviction)."""
        if not auth_header:
            return False, "missing"
        if not auth_header.startswith("Bearer "):
            return False, f"scheme:{auth_header.split(' ', 1)[0][:16]}"
        token = auth_header[7:].strip()
        if not token:
            return False, "empty"
        h = _sha256(token)
        now = time.time()
        with self._lock:
            rec = self._state["access"].get(h)
            if not rec:
                return False, "unknown"
            if rec.get("exp", 0) <= now:
                # Evict expired token in memory without blocking hot auth path on disk I/O.
                self._state["access"].pop(h, None)
                return False, "expired"
            return True, "ok"

    def auth_failure_reason(self, auth_header: str) -> str:
        _ok, reason = self.check_bearer(auth_header)
        return reason

    def authenticate_bearer(self, auth_header: str) -> bool:
        ok, _reason = self.check_bearer(auth_header)
        return ok

    async def _read_body(self, receive: Any, limit: int = 65536) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            msg = await receive()
            if msg["type"] != "http.request":
                continue
            b = msg.get("body", b"")
            total += len(b)
            if total > limit:
                raise ValueError("body too large")
            chunks.append(b)
            if not msg.get("more_body", False):
                break
        return b"".join(chunks)

    def handles(self, path: str) -> bool:
        return path in {
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
            "/.well-known/oauth-authorization-server",
            "/register",
            "/authorize",
            "/token",
        }

    async def handle(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope["path"]
        method = scope["method"].upper()
        if path in {
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        }:
            resp = JSONResponse(self.prm("/mcp")) if method in {"GET", "HEAD"} else Response(status_code=405)
        elif path == "/.well-known/oauth-authorization-server":
            resp = JSONResponse(self.asm()) if method in {"GET", "HEAD"} else Response(status_code=405)
        elif path == "/register":
            resp = await self._register(receive) if method == "POST" else Response(status_code=405)
        elif path == "/authorize":
            if method == "GET":
                resp = await self._authorize_get(scope)
            elif method == "POST":
                resp = await self._authorize_post(receive)
            else:
                resp = Response(status_code=405)
        elif path == "/token":
            resp = await self._token(receive) if method == "POST" else Response(status_code=405)
        else:
            resp = Response(status_code=404)
        logger.info("OAUTH %s %s -> %s", method, path, getattr(resp, "status_code", 0))
        await resp(scope, receive, send)

    async def _register(self, receive: Any) -> Response:
        try:
            payload = json.loads((await self._read_body(receive)).decode("utf-8"))
        except Exception:
            return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
        uris = payload.get("redirect_uris")
        if (
            not isinstance(uris, list)
            or not uris
            or not all(isinstance(u, str) and _valid_redirect(u) for u in uris)
        ):
            return JSONResponse({"error": "invalid_redirect_uri"}, status_code=400)
        auth_method = payload.get("token_endpoint_auth_method", "none")
        if auth_method not in {"none", "client_secret_post"}:
            return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
        client_id = f"wdl-{secrets.token_urlsafe(16)}"
        client_secret = f"wdls-{secrets.token_urlsafe(24)}" if auth_method == "client_secret_post" else None
        client_name = str(payload.get("client_name") or "Gemini MCP Client").strip()[:120]
        rec = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": uris,
            "auth_method": auth_method,
            "secret_hash": _sha256(client_secret) if client_secret else None,
            "issued_at": int(time.time()),
        }
        with self._lock:
            self._state["clients"][client_id] = rec
            self._save()
        logger.info("Registered OAuth client_id=%s name=%s", client_id, client_name)
        out: dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": rec["issued_at"],
            "client_name": client_name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
        }
        if client_secret:
            out["client_secret"] = client_secret
            out["client_secret_expires_at"] = 0
        return JSONResponse(out, status_code=201)

    def _render_consent(self, params: dict[str, str], client_name: str, err: str = "") -> HTMLResponse:
        hidden = "".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
            for k, v in params.items()
        )
        err_html = f'<p style="color:#dc2626;font-weight:600">{html.escape(err)}</p>' if err else ""
        page = (
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<link rel="icon" href="/icon.png" type="image/png">'
            "<title>授权连接本地电脑 MCP</title>\n"
            "<style>body{font-family:system-ui,-apple-system,sans-serif;background:#f8fafc;"
            "display:flex;justify-content:center;padding:48px 16px}\n"
            ".card{background:#fff;border:1px solid #e2e8f0;border-radius:14px;max-width:420px;"
            "width:100%;padding:28px;box-shadow:0 6px 24px rgba(15,23,42,.08)}\n"
            "input[type=password]{width:100%;box-sizing:border-box;padding:12px;font-size:18px;"
            "letter-spacing:2px;border:1px solid #cbd5e1;border-radius:8px;margin:10px 0 18px}\n"
            "button{width:100%;padding:12px;border:0;border-radius:8px;font-size:15px;"
            "font-weight:600;cursor:pointer}\n"
            ".ok{background:#2563eb;color:#fff}.no{background:#e2e8f0;color:#334155;margin-top:10px}"
            "</style></head>\n"
            '<body><div class="card"><h2 style="margin:0 0 8px">授权远程 MCP 完全访问</h2>\n'
            '<p style="color:#475569;font-size:14px;line-height:1.5">'
            f"客户端 <b>{html.escape(client_name)}</b> 请求连接本机 "
            f"<code>{REMOTE_SERVER_NAME}</code>"
            "（桌面操控 + 本地文件管理 + 受控终端命令）。请输入本机 6 位配对 PIN 码（只需授权一次）：</p>\n"
            f'{err_html}<form method="post" action="/authorize">{hidden}\n'
            '<input type="password" name="pin" placeholder="输入 6 位配对 PIN 码" autofocus required>\n'
            '<button class="ok" type="submit" name="decision" value="approve">允许授权</button>\n'
            '<button class="no" type="submit" name="decision" value="deny" formnovalidate>拒绝</button>\n'
            "</form></div></body></html>"
        )
        return HTMLResponse(page, headers={"Cache-Control": "no-store"})

    async def _validate_auth_params(self, q: dict[str, str]) -> tuple[dict[str, Any] | None, str | None]:
        client = await self._resolve_client(q.get("client_id", ""))
        if not client:
            return None, "invalid_client"
        ru = q.get("redirect_uri", "")
        if ru not in client["redirect_uris"]:
            return None, "invalid_redirect_uri"
        if q.get("response_type") != "code":
            return None, "unsupported_response_type"
        if not q.get("code_challenge") or q.get("code_challenge_method") != "S256":
            return None, "invalid_request (PKCE S256 required)"
        return client, None

    async def _authorize_get(self, scope: dict[str, Any]) -> Response:
        q = dict(parse_qsl(scope.get("query_string", b"").decode("utf-8"), keep_blank_values=True))
        client, err = await self._validate_auth_params(q)
        if err or not client:
            return HTMLResponse(
                f"<h3>OAuth Error: {html.escape(err or 'invalid_request')}</h3>",
                status_code=400,
            )
        keep = {
            k: q[k]
            for k in (
                "client_id",
                "redirect_uri",
                "response_type",
                "scope",
                "state",
                "code_challenge",
                "code_challenge_method",
                "resource",
            )
            if k in q
        }
        return self._render_consent(keep, client["client_name"])

    async def _authorize_post(self, receive: Any) -> Response:
        body = (await self._read_body(receive)).decode("utf-8", errors="replace")
        form = dict(parse_qsl(body, keep_blank_values=True))
        client, err = await self._validate_auth_params(form)
        if err or not client:
            return HTMLResponse(
                f"<h3>OAuth Error: {html.escape(err or 'invalid_request')}</h3>",
                status_code=400,
            )
        ru = form["redirect_uri"]
        state = form.get("state")
        if form.get("decision") != "approve":
            qs = {"error": "access_denied", "iss": self.origin}
            if state is not None:
                qs["state"] = state
            return RedirectResponse(_append_query(ru, qs), status_code=302)
        if not secrets.compare_digest(form.get("pin", "").strip(), self.pin):
            keep = {
                k: form[k]
                for k in (
                    "client_id",
                    "redirect_uri",
                    "response_type",
                    "scope",
                    "state",
                    "code_challenge",
                    "code_challenge_method",
                    "resource",
                )
                if k in form
            }
            logger.warning("Rejected /authorize attempt with invalid PIN for client_id=%s", form["client_id"])
            return self._render_consent(
                keep,
                client["client_name"],
                "PIN 码不正确，请核对本机显示的 6 位数字。",
            )
        code = secrets.token_urlsafe(32)
        with self._lock:
            self._codes[code] = {
                "client_id": form["client_id"],
                "redirect_uri": ru,
                "code_challenge": form["code_challenge"],
                "exp": time.time() + CODE_TTL,
            }
        logger.info("Approved /authorize for client_id=%s", form["client_id"])
        qs = {"code": code, "iss": self.origin}
        if state is not None:
            qs["state"] = state
        return RedirectResponse(_append_query(ru, qs), status_code=302)

    async def _token(self, receive: Any) -> Response:
        body = (await self._read_body(receive)).decode("utf-8", errors="replace")
        form = dict(parse_qsl(body, keep_blank_values=True))
        grant = form.get("grant_type", "")
        client_id = form.get("client_id", "")
        client = await self._resolve_client(client_id)
        if not client:
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        if client.get("auth_method") == "client_secret_post":
            sec = form.get("client_secret", "")
            if not client.get("secret_hash") or not secrets.compare_digest(
                _sha256(sec), client["secret_hash"]
            ):
                return JSONResponse({"error": "invalid_client"}, status_code=401)
        now = time.time()
        if grant == "authorization_code":
            code = form.get("code", "")
            verifier = form.get("code_verifier", "")
            with self._lock:
                rec = self._codes.pop(code, None)
            if not rec or rec["exp"] <= now or rec["client_id"] != client_id:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            if form.get("redirect_uri") != rec["redirect_uri"]:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            if not verifier or not secrets.compare_digest(_pkce_s256(verifier), rec["code_challenge"]):
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            logger.info("Issued token pair via authorization_code for client_id=%s", client_id)
            return JSONResponse(self._issue_tokens(client_id), headers={"Cache-Control": "no-store"})
        if grant == "refresh_token":
            rt = form.get("refresh_token", "")
            rh = _sha256(rt)
            with self._lock:
                rec = self._state["refresh"].get(rh)
                if not rec or rec["client_id"] != client_id or rec["exp"] <= now:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                if rec.get("used_at") and (now - rec["used_at"]) > REFRESH_GRACE:
                    return JSONResponse({"error": "invalid_grant"}, status_code=400)
                rec["used_at"] = now
            logger.info("Rotated token pair via refresh_token for client_id=%s", client_id)
            return JSONResponse(self._issue_tokens(client_id), headers={"Cache-Control": "no-store"})
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    def _issue_tokens(self, client_id: str) -> dict[str, Any]:
        now = time.time()
        at = f"wdla_{secrets.token_urlsafe(32)}"
        rt = f"wdlr_{secrets.token_urlsafe(32)}"
        with self._lock:
            self._state["access"][_sha256(at)] = {"client_id": client_id, "exp": now + ACCESS_TTL}
            self._state["refresh"][_sha256(rt)] = {"client_id": client_id, "exp": now + REFRESH_TTL}
            self._save()
        return {
            "access_token": at,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL,
            "refresh_token": rt,
            "scope": MCP_SCOPE,
        }


def _append_query(uri: str, extra: dict[str, str]) -> str:
    p = urlsplit(uri)
    q = parse_qsl(p.query, keep_blank_values=True) + list(extra.items())
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))


def _is_google_client(headers: Any) -> bool:
    if not headers:
        return False
    return any(
        name.lower() == "user-agent" and str(value).strip().lower() == "google"
        for name, value in headers.items()
    )


async def _google_compatibility(ctx: Any, call_next: Any) -> Any:
    """Strip outputSchema / structuredContent for Google's Connected Apps MCP client."""
    result = await call_next(ctx)
    req = getattr(ctx, "request", None)
    if not isinstance(result, dict) or not _is_google_client(getattr(req, "headers", None)):
        return result
    if ctx.method == "tools/call":
        return {k: v for k, v in result.items() if k != "structuredContent"}
    if ctx.method == "tools/list" and isinstance(result.get("tools"), list):
        tools = [{k: v for k, v in t.items() if k != "outputSchema"} for t in result["tools"]]
        return {**result, "tools": tools}
    return result


def _load_icon_assets() -> dict[str, tuple[str, bytes]]:
    assets: dict[str, tuple[str, bytes]] = {}
    for route, filename, mime in (
        ("/icon.png", "icon.png", "image/png"),
        ("/apple-touch-icon.png", "icon.png", "image/png"),
        ("/favicon.ico", "favicon.ico", "image/x-icon"),
        ("/icon.svg", "icon.svg", "image/svg+xml"),
    ):
        fpath = _DIR / filename
        if fpath.is_file():
            assets[route] = (mime, fpath.read_bytes())
    return assets


def build_app(
    origin: str,
    bind_host: str,
    bind_port: int,
    remote_port: int = 18001,
    pin: str | None = None,
    allowed_roots: list[Path] | None = None,
    shell_default_timeout_s: int = shell_tools.DEFAULT_TIMEOUT_S,
    shell_max_timeout_s: int = shell_tools.MAX_TIMEOUT_S,
    state_path: Path = STATE_PATH,
):
    global _EXTRA_TOOLS_REGISTERED
    if desktop_server is None or TransportSecuritySettings is None:
        raise RuntimeError(
            "desktop_server and mcp packages are required to build the Streamable HTTP MCP app"
        )

    icon_assets = _load_icon_assets()
    icons: list[Any] = []
    if Icon is not None:
        if "/icon.png" in icon_assets:
            icons.append(Icon(src=f"{origin}/icon.png", mime_type="image/png", sizes=["128x128"]))
        if "/icon.svg" in icon_assets:
            icons.append(Icon(src=f"{origin}/icon.svg", mime_type="image/svg+xml", sizes=["any"]))

    lowlevel = getattr(desktop_server.server, "_lowlevel_server", None)
    if lowlevel is not None:
        lowlevel.name = REMOTE_SERVER_NAME
        lowlevel.title = REMOTE_SERVER_NAME
        lowlevel.instructions = REMOTE_SERVER_INSTRUCTIONS
        if icons:
            lowlevel.icons = icons

    if not _EXTRA_TOOLS_REGISTERED:
        fs_tools.register_fs_tools(
            desktop_server.server,
            allowed_roots=allowed_roots,
            stop_guard=desktop_server.stop_guard,
        )
        shell_tools.register_shell_tools(
            desktop_server.server,
            stop_guard=desktop_server.stop_guard,
            default_timeout_s=shell_default_timeout_s,
            max_timeout_s=shell_max_timeout_s,
            allowed_roots=allowed_roots,
        )
        if _google_compatibility not in desktop_server.server.middleware:
            desktop_server.server.middleware.append(_google_compatibility)
        _EXTRA_TOOLS_REGISTERED = True

    pub_host = urlsplit(origin).netloc
    hosts = [
        f"{bind_host}:{bind_port}",
        f"localhost:{bind_port}",
        f"{bind_host}:{remote_port}",
        f"localhost:{remote_port}",
        pub_host,
        f"{pub_host}:443",
    ]
    origins = [origin, f"http://{bind_host}:{bind_port}", f"http://localhost:{bind_port}"]
    security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)
    mcp_http = desktop_server.server.streamable_http_app(
        json_response=True,
        stateless_http=True,
        transport_security=security,
        max_request_body_size=512 * 1024,
    )
    oauth = LiteOAuth(origin, state_path, pin_override=pin)

    @asynccontextmanager
    async def lifespan(_: Any):
        async with mcp_http.router.lifespan_context(mcp_http):
            yield

    lifecycle = Starlette(lifespan=lifespan)

    async def _serve_mcp(
        target_app: Any,
        canonical_path: str,
        scope: dict[str, Any],
        receive: Any,
        send: Any,
    ) -> None:
        path = scope["path"]
        headers = Headers(scope=scope)
        method = scope["method"].upper()
        host_hdr = headers.get("host", "-")
        origin_hdr = headers.get("origin", "-")
        ua_hdr = headers.get("user-agent", "-")[:60]
        pv_hdr = headers.get("mcp-protocol-version", "-")[:32]
        sid_in_raw = headers.get("mcp-session-id", "")
        sid_in = sid_in_raw[:8] if sid_in_raw else "-"
        auth_hdr = headers.get("authorization", "")
        ok, reason = oauth.check_bearer(auth_hdr)
        if not ok:
            logger.info(
                "MCP %s %s -> 401 (auth=fail:%s sid_in=%s pv=%s host=%s origin=%s ua=%s)",
                method,
                path,
                reason,
                sid_in,
                pv_hdr,
                host_hdr,
                origin_hdr,
                ua_hdr,
            )
            await Response(
                status_code=401,
                headers={
                    "WWW-Authenticate": oauth.www_authenticate(canonical_path),
                    "Cache-Control": "no-store",
                },
            )(scope, receive, send)
            return
        if path != canonical_path:
            scope = {**scope, "path": canonical_path}
        t_start = time.perf_counter()
        body_buf = bytearray() if method == "POST" else None
        rpc_method = "-"

        async def _observing_receive() -> dict[str, Any]:
            nonlocal body_buf, rpc_method
            msg = await receive()
            if body_buf is not None and msg.get("type") == "http.request":
                chunk = msg.get("body", b"")
                if len(body_buf) + len(chunk) <= 4096:
                    body_buf.extend(chunk)
                    if not msg.get("more_body", False):
                        try:
                            obj = json.loads(body_buf.decode("utf-8"))
                            if isinstance(obj, dict) and isinstance(obj.get("method"), str):
                                m_name = obj["method"][:48]
                                params = obj.get("params")
                                if (
                                    m_name == "tools/call"
                                    and isinstance(params, dict)
                                    and isinstance(params.get("name"), str)
                                ):
                                    rpc_method = f"tools/call:{params['name'][:40]}"
                                else:
                                    rpc_method = m_name
                        except Exception:
                            pass
                        body_buf = None
                else:
                    body_buf = None
            return msg

        status_holder: dict[str, Any] = {
            "code": 0,
            "sid_out": "-",
            "resp_bytes": 0,
            "err_buf": bytearray(),
        }

        async def _logging_send(message: dict[str, Any]) -> None:
            mtype = message.get("type")
            if mtype == "http.response.start":
                status_holder["code"] = int(message.get("status", 0))
                for k, v in message.get("headers", ()):
                    if k.lower() == b"mcp-session-id":
                        status_holder["sid_out"] = v.decode("latin-1", errors="replace")[:8]
            elif mtype == "http.response.body":
                chunk_out = message.get("body", b"")
                status_holder["resp_bytes"] += len(chunk_out)
                if status_holder["code"] >= 400:
                    buf = status_holder["err_buf"]
                    if len(buf) < 240:
                        buf.extend(chunk_out[: 240 - len(buf)])
            await send(message)

        await target_app(scope, _observing_receive, _logging_send)
        dur_ms = (time.perf_counter() - t_start) * 1000.0
        err_tail = ""
        if status_holder["err_buf"]:
            err_txt = (
                status_holder["err_buf"]
                .decode("utf-8", errors="replace")
                .replace("\r", " ")
                .replace("\n", " ")
                .strip()
            )
            err_tail = f" err={err_txt}"
        logger.info(
            "MCP %s %s -> %s (auth=ok rpc=%s dur=%.1fms bytes=%s sid_in=%s sid_out=%s pv=%s host=%s origin=%s ua=%s%s)",
            method,
            path,
            status_holder["code"],
            rpc_method,
            dur_ms,
            status_holder["resp_bytes"],
            sid_in,
            status_holder["sid_out"],
            pv_hdr,
            host_hdr,
            origin_hdr,
            ua_hdr,
            err_tail,
        )

    async def asgi_app(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await lifecycle(scope, receive, send)
            return
        path = scope["path"]
        if oauth.handles(path):
            await oauth.handle(scope, receive, send)
            return
        if path in {"/", "/health"}:
            await JSONResponse(
                {
                    "ok": True,
                    "server": REMOTE_SERVER_NAME,
                    "tools_mode": "full-access",
                    "mcp": f"{origin}/mcp",
                }
            )(scope, receive, send)
            return
        if path in icon_assets and scope["method"].upper() in {"GET", "HEAD"}:
            mime, data = icon_assets[path]
            body = b"" if scope["method"].upper() == "HEAD" else data
            await Response(
                content=body,
                status_code=200,
                media_type=mime,
                headers={
                    "Cache-Control": "public, max-age=86400",
                    "Access-Control-Allow-Origin": "*",
                },
            )(scope, receive, send)
            return
        if path in {"/mcp", "/mcp/"}:
            await _serve_mcp(mcp_http, "/mcp", scope, receive, send)
            return
        logger.info("HTTP 404 %s %s", scope["method"].upper(), path)
        await Response(status_code=404)(scope, receive, send)

    return asgi_app, oauth


def load_gateway(gw_dir: Path) -> dict[str, Any]:
    cfg = json.loads((gw_dir / "gateway.json").read_text(encoding="utf-8-sig"))
    cfg["identity"] = gw_dir / "id_ed25519"
    cfg["known_hosts"] = gw_dir / "known_hosts"
    return cfg


_CHILD_JOB_HANDLE: Any = None


def _bind_child_to_kill_job(pid: int) -> None:
    """Bind child process (ssh.exe) to a Win32 Job Object with KILL_ON_JOB_CLOSE so orphans never linger."""
    global _CHILD_JOB_HANDLE
    if os.name != "nt" or pid <= 0:
        return
    try:
        from ctypes import wintypes as wt

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if _CHILD_JOB_HANDLE is None:
            class _BASIC_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wt.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wt.DWORD),
                    ("SchedulingClass", wt.DWORD),
                ]

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _EXT_LIMIT(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _BASIC_LIMIT),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.SetInformationJobObject.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                wt.DWORD,
            ]
            k32.SetInformationJobObject.restype = wt.BOOL
            h_job = k32.CreateJobObjectW(None, None)
            if not h_job:
                return
            info = _EXT_LIMIT()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(h_job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                return
            _CHILD_JOB_HANDLE = h_job

        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = wt.BOOL
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = wt.BOOL
        h_proc = k32.OpenProcess(0x0100 | 0x0001, False, int(pid))
        if h_proc:
            try:
                k32.AssignProcessToJobObject(_CHILD_JOB_HANDLE, h_proc)
            finally:
                k32.CloseHandle(h_proc)
    except Exception:
        pass


def start_ssh_tunnel(
    gw: dict[str, Any],
    local_port: int,
    remote_port: int,
    stop_ev: threading.Event,
) -> threading.Thread:
    ssh_exe = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "OpenSSH" / "ssh.exe"
    cmd = [
        str(ssh_exe),
        "-F",
        "NUL",
        "-p",
        str(gw["port"]),
        "-i",
        str(gw["identity"]),
        "-N",
        "-T",
        "-o",
        "Compression=yes",
        "-o",
        "BatchMode=yes",
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        "PreferredAuthentications=publickey",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "TCPKeepAlive=yes",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        "CheckHostIP=no",
        "-o",
        "HostKeyAlgorithms=ssh-ed25519",
        "-o",
        "GlobalKnownHostsFile=NUL",
        "-o",
        f'UserKnownHostsFile="{Path(gw["known_hosts"]).as_posix()}"',
        "-R",
        f"127.0.0.1:{remote_port}:127.0.0.1:{local_port}",
        f"{gw['account']}@{gw['host']}",
    ]

    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    def _worker() -> None:
        while not stop_ev.is_set():
            try:
                proc = subprocess.Popen(cmd, **popen_kwargs)
            except OSError as exc:
                logger.error("Failed to launch ssh.exe: %s; retrying in 5s", exc)
                stop_ev.wait(5.0)
                continue
            _bind_child_to_kill_job(proc.pid)
            msg = f"[tunnel] SSH reverse tunnel started -> {gw['origin']}/mcp (pid={proc.pid})"
            logger.info(msg)
            _console_print(msg)
            while proc.poll() is None and not stop_ev.is_set():
                time.sleep(0.5)
            if stop_ev.is_set() and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            err = (proc.stderr.read() if proc.stderr else "").strip()
            disc = f"[tunnel] disconnected (rc={proc.returncode}): {err[:180]}; retrying in 3s..."
            logger.warning(disc)
            _console_print(disc)
            stop_ev.wait(3.0)

    t = threading.Thread(target=_worker, name="ssh-tunnel", daemon=True)
    t.start()
    return t


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Lightweight remote HTTPS MCP (Desktop + Local FS + Shell)"
    )
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    ap.add_argument("--gateway-dir", type=Path, default=None)
    ap.add_argument("--origin", type=str, default=None, help="Override public https:// origin")
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--remote-port", type=int, default=None)
    ap.add_argument(
        "--data-root",
        action="append",
        dest="data_roots",
        default=None,
        help="Allowed root directory for file/shell access (repeatable)",
    )
    ap.add_argument("--shell-default-timeout", type=int, default=None)
    ap.add_argument("--shell-max-timeout", type=int, default=None)
    ap.add_argument("--log-max-bytes", type=int, default=None)
    ap.add_argument("--pin", type=str, default=os.environ.get("REMOTE_MCP_PIN"))
    ap.add_argument("--no-tunnel", action="store_true")
    ap.add_argument("--no-mutex", action="store_true", help="Disable Windows single-instance mutex")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    cfg = load_remote_config(args.config)

    log_max_bytes = (
        args.log_max_bytes if args.log_max_bytes is not None else int(cfg["log_max_bytes"])
    )
    setup_logging(LOG_PATH, max_bytes=log_max_bytes)

    mutex = SingleInstanceMutex(MUTEX_NAME)
    if not args.no_mutex and not mutex.acquire():
        msg = "Another remote_https.py instance is already running (mutex locked); exiting."
        logger.warning(msg)
        _console_print(msg)
        return

    gateway_dir = Path(args.gateway_dir) if args.gateway_dir is not None else Path(cfg["gateway_dir"])
    port = args.port if args.port is not None else int(cfg["port"])
    remote_port = args.remote_port if args.remote_port is not None else int(cfg["remote_port"])
    origin_override = args.origin if args.origin is not None else cfg.get("origin")
    shell_default_timeout = (
        args.shell_default_timeout
        if args.shell_default_timeout is not None
        else int(cfg["shell_default_timeout_s"])
    )
    shell_max_timeout = (
        args.shell_max_timeout
        if args.shell_max_timeout is not None
        else int(cfg["shell_max_timeout_s"])
    )
    raw_roots = args.data_roots if args.data_roots is not None else cfg.get("data_roots", [])
    allowed_roots = [Path(r) for r in raw_roots if r] or None

    stop_ev = threading.Event()
    stop_guard_started = False
    try:
        gw = None if (args.no_tunnel and origin_override) else load_gateway(gateway_dir)
        origin = (origin_override or gw["origin"]).rstrip("/")

        if desktop_server is not None and os.name == "nt":
            os.environ.setdefault("DESKTOP_LITE_INPUT_GAP_MS", "120")
            desktop_server.win_api.enable_dpi_awareness()
            desktop_server.stop_guard.start()
            stop_guard_started = True
            threading.Thread(
                target=desktop_server.warmup_engines,
                name="engine-warmup",
                daemon=True,
            ).start()

        app, oauth = build_app(
            origin=origin,
            bind_host="127.0.0.1",
            bind_port=port,
            remote_port=remote_port,
            pin=args.pin,
            allowed_roots=allowed_roots,
            shell_default_timeout_s=shell_default_timeout,
            shell_max_timeout_s=shell_max_timeout,
        )

        logger.info(
            "Starting remote HTTPS MCP on 127.0.0.1:%s (origin=%s/mcp [26 tools], roots=%s)",
            port,
            origin,
            len(allowed_roots) if allowed_roots else "unrestricted",
        )
        _console_print("=" * 64)
        _console_print("  agy-computeruse + local-fs + shell_run Remote HTTPS MCP")
        _console_print(f"  Gemini MCP URL : {origin}/mcp")
        _console_print(f"  Pairing PIN    : {oauth.pin}")
        _console_print(f"  Local Listen   : http://127.0.0.1:{port}/mcp")
        _console_print("  Emergency Stop : Press Esc anytime (desktop / fs / shell)")
        _console_print("=" * 64)

        if not args.no_tunnel and gw:
            start_ssh_tunnel(gw, port, remote_port, stop_ev)

        def _on_sig(*_: Any) -> None:
            stop_ev.set()
            raise KeyboardInterrupt

        signal.signal(signal.SIGINT, _on_sig)
        signal.signal(signal.SIGTERM, _on_sig)

        headless = sys.stdout is None or sys.stderr is None
        run_kwargs: dict[str, Any] = {
            "host": "127.0.0.1",
            "port": port,
            "log_level": "warning",
        }
        if headless:
            run_kwargs["log_config"] = None
            run_kwargs["access_log"] = False

        uvicorn.run(app, **run_kwargs)
    finally:
        stop_ev.set()
        if stop_guard_started and desktop_server is not None:
            try:
                desktop_server.overlay.close()
            except Exception:
                pass
            try:
                desktop_server.stop_guard.close()
            except Exception:
                pass
        mutex.release()
        logger.info("Remote HTTPS MCP stopped cleanly.")


if __name__ == "__main__":
    main()

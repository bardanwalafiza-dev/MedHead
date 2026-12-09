"""Dependency-free HTTP server with CSRF defenses, security headers, and JSON API."""

import hashlib
import json
import mimetypes
import os
import re
import secrets
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .core import ApiError, Platform

WEB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web")
MAX_BODY = 5 * 1024 * 1024
ALLOWED_ORIGIN = os.environ.get("MEDFLOW_ALLOWED_ORIGIN", "https://medhead-web.vercel.app").rstrip("/")
ID_PARAM_RE = re.compile(r"[A-Za-z0-9]{1,8}")
REF_ID_RE = re.compile(r"[A-Za-z0-9\-]{1,40}")

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'"
    ),
}

DEFAULT_ROLES = {
    "pharmacy": "Chief Pharmacist",
    "hospital": "Pharmacy Director",
}


def _accounts_file(platform: Platform) -> str:
    base = os.path.dirname(os.path.abspath(platform.path)) if platform.path else os.getcwd()
    return os.path.join(base, "accounts.json")


def _load_accounts(path: str) -> Dict[str, Any]:
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                if isinstance(data, dict):
                    return data
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    return {}


def _save_accounts(path: str, accounts: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(accounts, fh, indent=2)
    os.replace(tmp, path)


def _hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000
    ).hex()


def _public_user(user: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in user.items() if k not in ("salt", "pw_hash")}


def make_handler(platform: Platform):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MedFlow/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            if os.environ.get("MEDFLOW_QUIET") != "1":
                BaseHTTPRequestHandler.log_message(self, fmt, *args)

        def _send(
            self,
            status: int,
            body: Any,
            ctype: str = "application/json",
            extra: Optional[Dict[str, str]] = None,
            head_only: bool = False,
        ) -> None:
            if isinstance(body, (dict, list)):
                payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
            elif isinstance(body, str):
                payload = body.encode("utf-8")
            else:
                payload = body
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, HEAD, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            if not head_only:
                self.wfile.write(payload)

        def _check_csrf_and_json(self) -> None:
            origin = (self.headers.get("Origin") or "").rstrip("/")
            host = self.headers.get("Host")
            same_origin_ok = True
            if origin and host:
                parsed = urlparse(origin)
                same_origin_ok = (parsed.netloc == host) or (origin == ALLOWED_ORIGIN)
            fetch_site = (self.headers.get("Sec-Fetch-Site") or "").lower()
            if fetch_site and fetch_site not in ("same-origin", "same-site", "none"):
                if not (fetch_site == "cross-site" and origin == ALLOWED_ORIGIN):
                    raise ApiError(403, "Cross-site request blocked")
            if not same_origin_ok:
                raise ApiError(403, "Origin mismatch")
            ctype = (self.headers.get("Content-Type") or "").lower()
            if "application/json" not in ctype:
                raise ApiError(415, "Content-Type must be application/json")

        def _json_body(self) -> Dict[str, Any]:
            self._check_csrf_and_json()
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError as exc:
                raise ApiError(400, "Invalid Content-Length") from exc
            if n < 0 or n > MAX_BODY:
                raise ApiError(413, "Request too large")
            if n == 0:
                return {}
            try:
                data = json.loads(self.rfile.read(n).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ApiError(400, "Body must be valid JSON") from exc
            if not isinstance(data, dict):
                raise ApiError(400, "Body must be a JSON object")
            return data

        def _guard(self, fn: Callable[[], None]) -> None:
            try:
                fn()
            except ApiError as e:
                self._send(e.status, {"error": e.message})
            except Exception:
                traceback.print_exc()
                self._send(500, {"error": "Internal error. See server log."})

        def do_OPTIONS(self) -> None:
            self._send(204, b"")

        def do_HEAD(self) -> None:
            self._guard(lambda: self._get(head_only=True))

        def do_GET(self) -> None:
            self._guard(lambda: self._get(head_only=False))

        def do_POST(self) -> None:
            self._guard(self._post)

        def _send_csv_export(self, filename: str, content: str, head_only: bool) -> None:
            self._send(
                200,
                content,
                "text/csv; charset=utf-8",
                {"Content-Disposition": f"attachment; filename={filename}"},
                head_only=head_only,
            )

        def _get(self, head_only: bool = False) -> None:
            parsed = urlparse(self.path)
            path, query = parsed.path, parse_qs(parsed.query)

            if path == "/api/snapshot":
                return self._send(200, platform.snapshot(), head_only=head_only)
            if path == "/api/cell":
                fac_id = (query.get("f") or [""])[0]
                med_id = (query.get("m") or [""])[0]
                if not ID_PARAM_RE.fullmatch(fac_id) or not ID_PARAM_RE.fullmatch(med_id):
                    raise ApiError(400, "f and m are required")
                return self._send(200, platform.cell_detail(fac_id, med_id), head_only=head_only)
            if path == "/api/export/inventory.csv":
                return self._send_csv_export("inventory.csv", platform.export_inventory(), head_only)
            if path == "/api/export/consumption.csv":
                return self._send_csv_export("consumption.csv", platform.export_consumption(), head_only)
            if path == "/api/health":
                return self._send(200, {"ok": True}, head_only=head_only)
            if path.startswith("/api/"):
                raise ApiError(404, "Unknown endpoint")
            return self._static(path, head_only=head_only)

        def _handle_register(self, body: Dict[str, Any]) -> None:
            org_type = str(body.get("org_type") or "").strip().lower()
            if org_type not in ("hospital", "pharmacy"):
                raise ApiError(400, "Account type must be Hospital or Pharmacy")
            org_name = str(body.get("org_name") or "").strip()[:80]
            license_id = str(body.get("license_id") or "").strip()[:40]
            email = str(body.get("email") or "").strip().lower()[:100]
            full_name = str(body.get("full_name") or "").strip()[:60]
            role = str(body.get("role") or "").strip()[:40]
            password = str(body.get("password") or "")
            if not org_name or not email or not full_name or len(password) < 6:
                raise ApiError(400, "Complete all required fields (password min 6 chars)")

            acc_path = _accounts_file(platform)
            with platform.lock:
                accounts = _load_accounts(acc_path)
                if email in accounts:
                    raise ApiError(409, "An account with this email already exists")
                salt = secrets.token_hex(16)
                user = {
                    "email": email,
                    "full_name": full_name,
                    "org_type": org_type,
                    "org_name": org_name,
                    "license_id": license_id,
                    "role": role or DEFAULT_ROLES[org_type],
                    "salt": salt,
                    "pw_hash": _hash_pw(password, salt),
                }
                accounts[email] = user
                _save_accounts(acc_path, accounts)
            self._send(200, {"user": _public_user(user)})

        def _handle_login(self, body: Dict[str, Any]) -> None:
            email = str(body.get("email") or "").strip().lower()[:100]
            password = str(body.get("password") or "")
            org_type = str(body.get("org_type") or "").strip().lower()
            acc_path = _accounts_file(platform)
            with platform.lock:
                accounts = _load_accounts(acc_path)
                user = accounts.get(email)
            if not user or _hash_pw(password, user["salt"]) != user["pw_hash"]:
                raise ApiError(401, "Invalid email or password")
            if org_type and user.get("org_type") != org_type:
                raise ApiError(
                    403,
                    f"This email is registered as a {user.get('org_type')}, not a {org_type}",
                )
            self._send(200, {"user": _public_user(user)})

        def _post(self) -> None:
            path = urlparse(self.path).path
            body = self._json_body()

            if path == "/api/auth/register":
                return self._handle_register(body)
            if path == "/api/auth/login":
                return self._handle_login(body)

            by = str(body.get("by") or "")[:60]
            transfer_match = re.fullmatch(r"/api/transfers/(" + REF_ID_RE.pattern + r")/(approve|reject)", path)
            if transfer_match:
                action_fn = (
                    platform.approve_transfer if transfer_match.group(2) == "approve" else platform.reject_transfer
                )
                return self._send(200, action_fn(transfer_match.group(1), by))

            order_match = re.fullmatch(r"/api/orders/(" + REF_ID_RE.pattern + r")/approve", path)
            if order_match:
                return self._send(200, platform.approve_po(order_match.group(1), by))

            if path == "/api/approve-all":
                return self._send(
                    200,
                    platform.approve_all(
                        str(body.get("kind", "all")),
                        str(body.get("min_priority", "ok")),
                        by,
                    ),
                )
            if path == "/api/scenario":
                return self._send(
                    200,
                    platform.set_scenario(
                        body.get("demand_mult", 1.0),
                        str(body.get("facility", "")),
                        body.get("lead_delay", 0),
                    ),
                )
            if path == "/api/advance":
                return self._send(200, platform.advance(body.get("days", 1)))
            if path == "/api/shock":
                return self._send(
                    200,
                    platform.shock(
                        str(body.get("facility", "")),
                        str(body.get("medicine", "*")),
                        body.get("multiplier", 1.5),
                    ),
                )
            if path == "/api/reset":
                return self._send(
                    200,
                    platform.reset(str(body.get("profile", "network")), body.get("seed", 7)),
                )
            if path == "/api/import":
                inv_csv = body.get("inventory_csv", "")
                con_csv = body.get("consumption_csv", "")
                if not isinstance(inv_csv, str) or not isinstance(con_csv, str):
                    raise ApiError(400, "CSV payloads must be strings")
                return self._send(200, platform.import_csv(inv_csv, con_csv))
            raise ApiError(404, "Unknown endpoint")

        def _static(self, p: str, head_only: bool = False) -> None:
            if p in ("", "/"):
                p = "/index.html"
            rel = os.path.normpath(p.lstrip("/"))
            full = os.path.realpath(os.path.join(WEB_DIR, rel))
            if not full.startswith(os.path.realpath(WEB_DIR) + os.sep) or not os.path.isfile(full):
                raise ApiError(404, "Not found")
            ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
            with open(full, "rb") as fh:
                data = fh.read()
            suffix = "; charset=utf-8" if ctype.startswith("text/") or "javascript" in ctype else ""
            self._send(200, data, ctype + suffix, head_only=head_only)

    return Handler


def serve(
    host: str = "0.0.0.0",
    port: Optional[int] = None,
    data_path: Optional[str] = None,
) -> Tuple[ThreadingHTTPServer, Platform]:
    resolved_port = int(port if port is not None else os.environ.get("PORT", 8000))
    platform = Platform(path=data_path)
    httpd = ThreadingHTTPServer((host, resolved_port), make_handler(platform))
    return httpd, platform

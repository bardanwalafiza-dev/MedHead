import hashlib
import json
import os
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from medflow.core import ApiError, Platform  # noqa: E402

STATE_PATH = "/tmp/medflow_state.json"
ACCOUNTS_PATH = "/tmp/medflow_accounts.json"
MAX_BODY = 5 * 1024 * 1024

PLATFORM = Platform(path=STATE_PATH)


def _load_accounts() -> dict:
    if os.path.exists(ACCOUNTS_PATH):
        try:
            with open(ACCOUNTS_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def _save_accounts(accounts: dict) -> None:
    tmp = ACCOUNTS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(accounts, fh, indent=2)
    os.replace(tmp, ACCOUNTS_PATH)


def _hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000
    ).hex()


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_csv(self, filename: str, content: str) -> None:
        body = content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f"attachment; filename={filename}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Invalid Content-Length")
        if length < 0 or length > MAX_BODY:
            raise ApiError(413, "Request too large")
        if length == 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ApiError(400, "Body must be valid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "Body must be a JSON object")
        return data

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path == "/api/snapshot":
                return self._send_json(200, PLATFORM.snapshot())
            if path == "/api/health":
                return self._send_json(200, {"ok": True})
            if path == "/api/cell":
                f = (query.get("f") or [""])[0]
                m = (query.get("m") or [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9]{1,8}", f) or not re.fullmatch(r"[A-Za-z0-9]{1,8}", m):
                    raise ApiError(400, "f and m are required")
                return self._send_json(200, PLATFORM.cell_detail(f, m))
            if path == "/api/export/inventory.csv":
                return self._send_csv("inventory.csv", PLATFORM.export_inventory())
            if path == "/api/export/consumption.csv":
                return self._send_csv("consumption.csv", PLATFORM.export_consumption())
            raise ApiError(404, "Unknown endpoint")
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path
            body = self._read_json()
            by = str(body.get("by") or "")[:60]

            if path == "/api/auth/register":
                org_type = str(body.get("org_type") or "").strip().lower()
                org_name = str(body.get("org_name") or "").strip()[:80]
                license_id = str(body.get("license_id") or "").strip()[:40]
                email = str(body.get("email") or "").strip().lower()[:100]
                full_name = str(body.get("full_name") or "").strip()[:60]
                role = str(body.get("role") or "").strip()[:40]
                password = str(body.get("password") or "")
                if org_type not in ("hospital", "pharmacy") or not org_name or not email or not full_name or len(password) < 6:
                    raise ApiError(400, "Complete all required fields (password min 6 chars)")
                with PLATFORM.lock:
                    accounts = _load_accounts()
                    if email in accounts:
                        raise ApiError(409, "An account with this email already exists")
                    salt = secrets.token_hex(16)
                    user = {
                        "email": email,
                        "full_name": full_name,
                        "org_type": org_type,
                        "org_name": org_name,
                        "license_id": license_id,
                        "role": role or ("Chief Pharmacist" if org_type == "pharmacy" else "Pharmacy Director"),
                        "salt": salt,
                        "pw_hash": _hash_pw(password, salt),
                    }
                    accounts[email] = user
                    _save_accounts(accounts)
                pub = {k: v for k, v in user.items() if k not in ("salt", "pw_hash")}
                return self._send_json(200, {"user": pub})

            if path == "/api/auth/login":
                email = str(body.get("email") or "").strip().lower()[:100]
                password = str(body.get("password") or "")
                org_type = str(body.get("org_type") or "").strip().lower()
                with PLATFORM.lock:
                    user = _load_accounts().get(email)
                if not user or _hash_pw(password, user["salt"]) != user["pw_hash"]:
                    raise ApiError(401, "Invalid email or password")
                if org_type and user.get("org_type") != org_type:
                    raise ApiError(403, f"This email is registered as a {user.get('org_type')}, not a {org_type}")
                pub = {k: v for k, v in user.items() if k not in ("salt", "pw_hash")}
                return self._send_json(200, {"user": pub})

            m = re.fullmatch(r"/api/transfers/([A-Za-z0-9\-]{1,40})/(approve|reject)", path)
            if m:
                fn = PLATFORM.approve_transfer if m.group(2) == "approve" else PLATFORM.reject_transfer
                return self._send_json(200, fn(m.group(1), by))
            m = re.fullmatch(r"/api/orders/([A-Za-z0-9\-]{1,40})/approve", path)
            if m:
                return self._send_json(200, PLATFORM.approve_po(m.group(1), by))
            if path == "/api/approve-all":
                return self._send_json(200, PLATFORM.approve_all(str(body.get("kind", "all")), str(body.get("min_priority", "ok")), by))
            if path == "/api/scenario":
                return self._send_json(200, PLATFORM.set_scenario(body.get("demand_mult", 1.0), str(body.get("facility", "")), body.get("lead_delay", 0)))
            if path == "/api/advance":
                return self._send_json(200, PLATFORM.advance(body.get("days", 1)))
            if path == "/api/shock":
                return self._send_json(200, PLATFORM.shock(str(body.get("facility", "")), str(body.get("medicine", "*")), body.get("multiplier", 1.5)))
            if path == "/api/reset":
                return self._send_json(200, PLATFORM.reset(str(body.get("profile", "network")), body.get("seed", 7)))
            if path == "/api/import":
                if not isinstance(body.get("inventory_csv", ""), str) or not isinstance(body.get("consumption_csv", ""), str):
                    raise ApiError(400, "CSV payloads must be strings")
                return self._send_json(200, PLATFORM.import_csv(body.get("inventory_csv", ""), body.get("consumption_csv", "")))
            raise ApiError(404, "Unknown endpoint")
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:
            self._send_json(500, {"error": str(exc)})

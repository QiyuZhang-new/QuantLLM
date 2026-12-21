"""Local session auth, HttpOnly SameSite=Strict cookies, CSRF, Origin validation, Bearer tokens, and RBAC (§10.1)."""
from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass
class SessionInfo:
    session_id: str
    role: str  # "observer", "trader", "operator"
    actor_id: str
    bound_account_id: Optional[str]
    csrf_token: str
    created_at: float
    expires_at: float
    is_bearer: bool = False


class AuthManager:
    """Manages startup local credentials and short-lived sessions without leaking secrets to logs."""

    def __init__(self, default_trader_account: str = "DEMO", ttl_seconds: int = 8 * 3600):
        self._lock = threading.RLock()
        self.ttl_seconds = ttl_seconds
        self.default_trader_account = default_trader_account
        # Startup random local credentials (displayed ONLY on private startup terminal)
        self.credentials: Dict[str, Dict[str, Optional[str]]] = {
            f"op-{secrets.token_urlsafe(12)}": {"role": "operator", "actor_id": "operator-local", "account_id": default_trader_account},
            f"tr-{secrets.token_urlsafe(12)}": {"role": "trader", "actor_id": default_trader_account, "account_id": default_trader_account},
            f"ob-{secrets.token_urlsafe(12)}": {"role": "observer", "actor_id": "observer-local", "account_id": None},
        }
        self._sessions: Dict[str, SessionInfo] = {}

    def get_credential_by_role(self, role: str) -> str:
        for tok, meta in self.credentials.items():
            if meta["role"] == role:
                return tok
        raise KeyError(f"Unknown role: {role}")

    def register_trader_credential(self, account_id: str) -> str:
        with self._lock:
            tok = f"tr-{account_id}-{secrets.token_urlsafe(10)}"
            self.credentials[tok] = {"role": "trader", "actor_id": account_id, "account_id": account_id}
            return tok

    def create_session(self, credential: str, account_override: Optional[str] = None) -> Optional[SessionInfo]:
        with self._lock:
            meta = self.credentials.get(credential)
            if not meta:
                return None
            now = time.time()
            sid = secrets.token_urlsafe(24)
            csrf = secrets.token_urlsafe(20)
            role = str(meta["role"])
            acct = meta["account_id"]
            if role == "operator" and account_override:
                acct = account_override
            sess = SessionInfo(
                session_id=sid,
                role=role,
                actor_id=str(meta["actor_id"]),
                bound_account_id=acct,
                csrf_token=csrf,
                created_at=now,
                expires_at=now + self.ttl_seconds,
                is_bearer=False,
            )
            self._sessions[sid] = sess
            return sess

    def delete_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def authenticate(
        self,
        cookie_header: Optional[str],
        auth_header: Optional[str],
    ) -> Optional[SessionInfo]:
        """Authenticate via Bearer credential/session or HttpOnly cookie (NEVER URL query token!)."""
        if auth_header and auth_header.startswith("Bearer "):
            tok = auth_header[7:].strip()
            with self._lock:
                # Allow direct local credential as CLI Bearer token
                meta = self.credentials.get(tok)
                if meta:
                    return SessionInfo(
                        session_id=f"bearer:{meta['actor_id']}",
                        role=str(meta["role"]),
                        actor_id=str(meta["actor_id"]),
                        bound_account_id=meta["account_id"],
                        csrf_token="",
                        created_at=time.time(),
                        expires_at=time.time() + 3600,
                        is_bearer=True,
                    )
                sess = self._sessions.get(tok)
                if sess and sess.expires_at > time.time():
                    return sess
            return None

        if cookie_header:
            sid = self._extract_cookie(cookie_header, "tokenx_sid")
            if sid:
                with self._lock:
                    sess = self._sessions.get(sid)
                    if sess and sess.expires_at > time.time():
                        return sess
                    if sess:
                        self._sessions.pop(sid, None)
        return None

    @staticmethod
    def _extract_cookie(header: str, name: str) -> Optional[str]:
        for part in header.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip() == name:
                    return v.strip()
        return None

    @staticmethod
    def is_valid_origin(origin: Optional[str], host: Optional[str]) -> bool:
        """Allow empty Origin (non-browser CLI) or same-origin loopback origins."""
        if not origin:
            return True
        if origin.startswith("http://127.0.0.1") or origin.startswith("http://localhost"):
            if host and (origin == f"http://{host}" or origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:")):
                return True
        return False

    def verify_write_csrf(self, sess: SessionInfo, csrf_header: Optional[str], origin: Optional[str], host: Optional[str]) -> Tuple[bool, str]:
        if not self.is_valid_origin(origin, host):
            return False, "BAD_ORIGIN"
        if sess.is_bearer:
            return True, "OK"
        if not csrf_header or not secrets.compare_digest(csrf_header, sess.csrf_token):
            return False, "BAD_CSRF"
        return True, "OK"

    def resolve_target_account(self, sess: SessionInfo, requested_account: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
        """Return (effective_account_id, error_code) enforcing strict RBAC boundaries."""
        if sess.role == "observer":
            return None, "FORBIDDEN"
        if sess.role == "trader":
            if requested_account and requested_account != sess.bound_account_id:
                return None, "FORBIDDEN"
            return sess.bound_account_id, None
        # Operator may explicitly act on behalf of a selected participant account
        return (requested_account or sess.bound_account_id or self.default_trader_account), None

    def can_view_account(self, sess: SessionInfo, account_id: str) -> bool:
        if sess.role == "operator":
            return True
        if sess.role == "trader":
            return sess.bound_account_id == account_id
        return False

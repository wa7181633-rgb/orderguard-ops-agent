"""Owner Authentication & HMAC Signing Boundary for OrderGuard Ops Agent.

Separates:
1. Secret loading (fail-fast in production; ephemeral CSPRNG secret in dev/test).
2. Owner console session authentication (bearer token issued only after passcode check).
3. HMAC-SHA256 approval token signing & constant-time verification.
"""
import hashlib
import hmac
import os
import secrets
import time
from typing import Dict, Optional, Tuple

WEAK_SECRETS = {
    "",
    "orderguard-dev-hmac-secret",
    "change_me_local_dev_secret",
    "changeme",
    "secret",
    "dev",
}


def is_production_env() -> bool:
    env = os.getenv("ORDERGUARD_ENV", "").strip().lower()
    if env in {"prod", "production"}:
        return True
    return bool(os.getenv("RAILWAY_ENVIRONMENT") or os.getenv("SPACE_ID"))


def resolve_owner_secret(explicit_secret: Optional[str] = None) -> str:
    """Resolve HMAC signing secret; fail fast in production if missing or weak."""
    raw = (explicit_secret if explicit_secret is not None else os.getenv("OWNER_APPROVAL_SECRET", "")).strip()
    if raw and raw not in WEAK_SECRETS and len(raw) >= 16:
        return raw
    if is_production_env():
        raise RuntimeError(
            "OWNER_APPROVAL_SECRET must be set to a strong secret (>=16 chars) in production."
        )
    if raw and raw not in WEAK_SECRETS:
        return raw
    return secrets.token_hex(32)


def resolve_owner_passcode(explicit_passcode: Optional[str] = None) -> str:
    """Resolve owner console login passcode; fail fast in production if unset."""
    raw = (explicit_passcode if explicit_passcode is not None else os.getenv("OWNER_CONSOLE_PASSCODE", "")).strip()
    if raw:
        return raw
    if is_production_env():
        raise RuntimeError("OWNER_CONSOLE_PASSCODE must be set in production.")
    return secrets.token_urlsafe(24)


class OwnerAuthManager:
    """Manages authenticated owner sessions and HMAC approval signing."""

    def __init__(
        self,
        signing_secret: Optional[str] = None,
        owner_passcode: Optional[str] = None,
        session_ttl_seconds: int = 3600,
    ):
        self._signing_secret = resolve_owner_secret(signing_secret)
        self._owner_passcode = resolve_owner_passcode(owner_passcode)
        self._session_ttl = session_ttl_seconds
        self._sessions: Dict[str, Tuple[str, float]] = {}

    @property
    def signing_secret(self) -> str:
        return self._signing_secret

    def authenticate_owner(self, owner_id: str, passcode: str) -> Optional[Dict[str, object]]:
        clean_owner = (owner_id or "").strip()
        if not clean_owner or len(clean_owner) > 64:
            return None
        if not hmac.compare_digest(passcode or "", self._owner_passcode):
            return None
        token = secrets.token_urlsafe(32)
        expires_at = time.time() + self._session_ttl
        self._sessions[token] = (clean_owner, expires_at)
        return {
            "owner_id": clean_owner,
            "session_token": token,
            "expires_at": expires_at,
        }

    def verify_session_token(self, token: Optional[str]) -> Optional[str]:
        if not token:
            return None
        rec = self._sessions.get(token.strip())
        if not rec:
            return None
        owner_id, expires_at = rec
        if time.time() > expires_at:
            self._sessions.pop(token.strip(), None)
            return None
        return owner_id

    def sign_approval(self, approval_id: str, nonce: str, owner_id: str) -> str:
        msg = f"{approval_id}:{nonce}:{owner_id}".encode("utf-8")
        return hmac.new(self._signing_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()

    def verify_approval_signature(
        self, approval_id: str, nonce: str, owner_id: str, signature: str
    ) -> bool:
        if not signature:
            return False
        expected = self.sign_approval(approval_id, nonce, owner_id)
        return hmac.compare_digest(expected, signature)

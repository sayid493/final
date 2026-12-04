import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Optional

from fastapi import Depends, HTTPException, Request, status

from . import config as cfg
from .database import db_execute, get_db


def hash_password(password: str, salt: Optional[str] = None) -> str:
    if salt is None:
        salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, salt, hex_digest = stored_hash.split("$", 2)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
        return hmac.compare_digest(dk.hex(), hex_digest)
    except Exception:
        return False


# Precomputed dummy hash to equalize PBKDF2 timing when an account does not exist
DUMMY_PASSWORD_HASH = hash_password("BedrockVault_Dummy_Timing_Pad_!2026")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def create_access_token(user_id: int, username: str, role: str, token_version: int = 1) -> str:
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode("utf-8"))
    now = int(time.time())
    payload = _b64url_encode(
        json.dumps(
            {
                "sub": user_id,
                "username": username,
                "role": role,
                "tv": int(token_version),
                "jti": secrets.token_hex(16),
                "iat": now,
                "exp": now + cfg.TOKEN_EXPIRE_SECONDS,
            }
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(cfg.SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def decode_access_token(token: str) -> Optional[dict]:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        header_b64, payload_b64, sig_b64 = parts

        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        if not isinstance(header, dict):
            return None
        # Strictly require fixed HS256 algorithm; never select algorithm dynamically from header
        if header.get("alg") != "HS256":
            return None
        if "typ" in header and header.get("typ") != "JWT":
            return None

        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(cfg.SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            return None

        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if not isinstance(payload, dict):
            return None

        sub = payload.get("sub")
        if not isinstance(sub, int) or isinstance(sub, bool) or sub <= 0:
            return None

        tv = payload.get("tv")
        if not isinstance(tv, int) or isinstance(tv, bool) or tv < 1:
            return None

        iat = payload.get("iat")
        exp = payload.get("exp")
        if (
            not isinstance(iat, (int, float))
            or isinstance(iat, bool)
            or not isinstance(exp, (int, float))
            or isinstance(exp, bool)
        ):
            return None

        if exp < int(time.time()):
            return None
        return payload
    except Exception:
        return None


def _extract_token(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:].strip()
    cookie_token = request.cookies.get("mcpe_token")
    if cookie_token:
        return cookie_token.strip()
    return None


def get_current_user_optional(request: Request) -> Optional[dict]:
    token = _extract_token(request)
    if not token:
        return None
    payload = decode_access_token(token)
    if not payload:
        return None
    user_id = payload.get("sub")
    with get_db() as conn:
        row = db_execute(
            conn,
            "SELECT id, username, email, role, is_active, token_version, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
    if not row or not row["is_active"]:
        return None
    if payload.get("tv") != row["token_version"]:
        return None
    return dict(row)


def bump_user_token_version(user_id: int) -> None:
    with get_db() as conn:
        db_execute(
            conn,
            "UPDATE users SET token_version = token_version + 1 WHERE id = ?",
            (user_id,),
        )


def require_user(user: Optional[dict] = Depends(get_current_user_optional)) -> dict:
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Oturum açmanız gerekiyor.",
        )
    return user


def require_admin(user: Optional[dict] = Depends(get_current_user_optional)) -> dict:
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin girişi gerekiyor.",
        )
    if user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Bu işlem için yalnızca admin yetkisi gereklidir.",
        )
    return user

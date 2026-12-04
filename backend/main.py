import hmac
import io
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import quote, urlparse

from PIL import Image
from typing import List, Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config as cfg
from .auth import (
    DUMMY_PASSWORD_HASH,
    bump_user_token_version,
    create_access_token,
    get_current_user_optional,
    hash_password,
    require_admin,
    verify_password,
)
from .config import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_MOD_EXTENSIONS,
    DEFAULT_MC_VERSIONS,
    IMAGES_STORAGE_DIR,
    MAX_IMAGE_FILE_SIZE,
    MAX_MOD_FILE_SIZE,
    MODS_STORAGE_DIR,
    STATIC_DIR,
    TEMPLATES_DIR,
    UPLOAD_CHUNK_SIZE,
)
from .database import (
    begin_write_tx,
    close_db_pool,
    db_execute,
    get_db,
    init_db,
    init_db_pool,
    insert_returning_id,
    utc_now_sql,
)
import logging
from .r2_storage import (
    build_object_key,
    delete_stored_object,
    enqueue_r2_delete,
    is_r2_enabled,
    open_r2_stream,
    process_r2_delete_queue_batch,
    start_r2_delete_worker,
    stop_r2_delete_worker,
    store_validated_file,
    validate_r2_runtime_config,
)
from .utils import (
    atomic_move_no_overwrite,
    extract_youtube_id,
    format_file_size,
    resolve_safe_storage_path,
    safe_filename,
    slugify,
    validate_and_reencode_image,
    validate_mod_archive,
)

app = FastAPI(
    title="BedrockVault - MCPE Mod Platformu",
    description="Modern, reklamsız Minecraft Pocket Edition (Bedrock) mod indirme platformu.",
    version="1.0.0",
)

allowed_origins = [o.strip() for o in os.environ.get("MCPE_ALLOWED_ORIGINS", "").split(",") if o.strip()]
if allowed_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Content-Type", "Authorization", "X-CSRF-Token"],
    )


@app.middleware("http")
async def csrf_and_security_headers(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        host = request.headers.get("host")
        if origin and host:
            parsed_origin = urlparse(origin)
            if parsed_origin.netloc and parsed_origin.netloc.lower() != host.lower():
                if origin not in allowed_origins:
                    return JSONResponse(status_code=403, content={"detail": "Geçersiz Origin (CSRF engellendi)."})

        # Enforce double-submit CSRF token for cookie-authenticated mutating requests
        if request.cookies.get("mcpe_token") and not request.headers.get("authorization", "").startswith("Bearer "):
            if request.url.path not in ("/api/auth/login", "/api/auth/admin-login", "/api/auth/register"):
                csrf_cookie = request.cookies.get("mcpe_csrf", "")
                csrf_header = request.headers.get("x-csrf-token", "")
                if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
                    return JSONResponse(status_code=403, content={"detail": "CSRF doğrulaması başarısız."})

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; frame-src 'self' https://www.youtube.com https://www.youtube-nocookie.com; "
        "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'",
    )
    if cfg.IS_PRODUCTION and _is_https_request(request):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response

# Mount static frontend assets
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={"detail": "Beklenmeyen bir sunucu hatası oluştu."},
    )


_storage_logger = logging.getLogger("bedrockvault.storage")


@app.on_event("startup")
def on_startup() -> None:
    if cfg.IS_PRODUCTION:
        validate_r2_runtime_config(require_in_production=True)
    init_db_pool()
    init_db()
    start_r2_delete_worker()


@app.on_event("shutdown")
def on_shutdown() -> None:
    stop_r2_delete_worker()
    close_db_pool()


# ---------- Pydantic Schemas ----------
class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    email: str = Field(..., min_length=5, max_length=120)
    password: str = Field(..., min_length=8, max_length=128)


class LoginRequest(BaseModel):
    identifier: str = Field(..., min_length=2, max_length=120)
    password: str = Field(..., min_length=1, max_length=128)


class CategoryCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=60)
    description: str = Field(default="", max_length=400)


# ---------- Helper Serializers ----------
def _serialize_category(row) -> dict:
    d = dict(row)
    d["image_url"] = f"/api/media/images/{d['image_filename']}" if d.get("image_filename") else None
    return d


def _serialize_mod(conn, row, include_details: bool = True) -> dict:
    d = dict(row)
    mod_id = d["id"]

    # Parse features JSON
    try:
        d["features"] = json.loads(d.get("features") or "[]")
    except Exception:
        d["features"] = []

    # Booleans
    for key in ("is_featured", "is_popular", "is_new", "is_published"):
        d[key] = bool(d.get(key, 0))

    # Category info
    if d.get("category_id"):
        cat = db_execute(
            conn,
            "SELECT id, name, slug, image_filename FROM categories WHERE id = ?",
            (d["category_id"],),
        ).fetchone()
        d["category"] = _serialize_category(cat) if cat else None
    else:
        d["category"] = None

    # Versions
    versions_rows = db_execute(
        conn,
        "SELECT version FROM mod_versions WHERE mod_id = ? ORDER BY version DESC",
        (mod_id,),
    ).fetchall()
    d["versions"] = [r["version"] for r in versions_rows]

    # Media URLs
    d["cover_image_url"] = f"/api/media/images/{d['cover_image']}" if d.get("cover_image") else None
    d["thumbnail_image_url"] = (
        f"/api/media/images/{d['thumbnail_image']}"
        if d.get("thumbnail_image")
        else d["cover_image_url"]
    )
    d["mod_file_size_formatted"] = format_file_size(d.get("mod_file_size") or 0)
    d["has_file"] = bool(d.get("mod_filename"))
    d["download_url"] = f"/api/mods/{mod_id}/download" if d["has_file"] else None

    if include_details:
        gallery_rows = db_execute(
            conn,
            "SELECT id, image_filename, caption, sort_order FROM mod_images WHERE mod_id = ? ORDER BY sort_order ASC, id ASC",
            (mod_id,),
        ).fetchall()
        d["gallery"] = [
            {
                "id": g["id"],
                "image_filename": g["image_filename"],
                "image_url": f"/api/media/images/{g['image_filename']}",
                "caption": g["caption"],
            }
            for g in gallery_rows
        ]
    return d


async def _save_upload_file(
    upload: UploadFile,
    target_dir: Path,
    allowed_exts: set,
    max_bytes: int,
    prefix: str = "",
) -> tuple[str, str, int, str]:
    orig_name = Path((upload.filename or "upload").replace("\x00", "").replace("\\", "/")).name
    ext = Path(orig_name).suffix.lower()
    if ext not in allowed_exts:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=f"Desteklenmeyen dosya türü ({ext or 'yok'}). İzin verilenler: {', '.join(sorted(allowed_exts))}",
        )

    tmp_path = target_dir / f".tmp_{secrets.token_hex(16)}_{os.getpid()}.part"
    size = 0

    try:
        with open(tmp_path, "wb") as tmp_file:
            while True:
                chunk = await upload.read(UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(
                        status_code=getattr(status, "HTTP_413_CONTENT_TOO_LARGE", 413),
                        detail=f"Dosya boyutu çok büyük. Maksimum: {format_file_size(max_bytes)}",
                    )
                tmp_file.write(chunk)

        if size == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Boş dosya yüklenemez.",
            )

        clean_orig = safe_filename(orig_name)
        unique_name = f"{prefix}{secrets.token_hex(16)}_{clean_orig}"
        dest_path = (target_dir / unique_name).resolve()
        if dest_path.parent != target_dir.resolve():
            raise HTTPException(status_code=400, detail="Geçersiz dosya yolu.")
        if dest_path.exists():
            raise HTTPException(status_code=500, detail="Dosya adı çakışması oluştu.")

        r2_active = is_r2_enabled()
        reenc_tmp: Optional[Path] = None
        try:
            if allowed_exts == ALLOWED_IMAGE_EXTENSIONS:
                img_mime, _ = mimetypes.guess_type(unique_name)
                if r2_active:
                    reenc_tmp = target_dir / f".reenc_out_{secrets.token_hex(16)}{ext}"
                    final_size = validate_and_reencode_image(tmp_path, ext, reenc_tmp)
                    store_validated_file(
                        reenc_tmp,
                        target_dir,
                        cfg.R2_IMAGES_PREFIX,
                        unique_name,
                        content_type=img_mime or "image/png",
                    )
                else:
                    final_size = validate_and_reencode_image(tmp_path, ext, dest_path)
            elif allowed_exts == ALLOWED_MOD_EXTENSIONS:
                validate_mod_archive(tmp_path)
                mod_mime = "application/zip" if ext == ".zip" else "application/octet-stream"
                store_validated_file(
                    tmp_path,
                    target_dir,
                    cfg.R2_MODS_PREFIX,
                    unique_name,
                    content_type=mod_mime,
                )
                final_size = size
            else:
                raise HTTPException(status_code=415, detail="Desteklenmeyen dosya türü.")
        finally:
            if reenc_tmp is not None and reenc_tmp.exists():
                try:
                    reenc_tmp.unlink()
                except OSError:
                    pass

        return unique_name, orig_name, final_size, ext
    finally:
        await upload.close()
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _storage_prefix_for_dir(target_dir: Path) -> str:
    return cfg.R2_MODS_PREFIX if target_dir == MODS_STORAGE_DIR else cfg.R2_IMAGES_PREFIX


def _delete_stored_file(target_dir: Path, filename: Optional[str]) -> bool:
    if not filename:
        return True
    return delete_stored_object(target_dir, _storage_prefix_for_dir(target_dir), filename)


def _enqueue_deletes_in_tx(conn, items: list[tuple[Path, Optional[str]]]) -> None:
    for directory, fn in items:
        if not fn:
            continue
        key = build_object_key(_storage_prefix_for_dir(directory), fn)
        enqueue_r2_delete(conn, key)


def _cleanup_failed_upload_files(items: list[tuple[Path, Optional[str]]]) -> None:
    for directory, fn in items:
        if not fn:
            continue
        if _delete_stored_file(directory, fn):
            continue
        try:
            if is_r2_enabled():
                key = build_object_key(_storage_prefix_for_dir(directory), fn)
                with get_db() as conn:
                    enqueue_r2_delete(conn, key)
        except Exception as exc:
            _storage_logger.error(
                "Rollback R2 cleanup and DB outbox enqueue failed for file=%s error=%s",
                fn,
                type(exc).__name__,
            )


def _is_trusted_proxy(ip_str: str) -> bool:
    if not ip_str or not cfg.TRUSTED_PROXIES:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for entry in cfg.TRUSTED_PROXIES:
        try:
            if "/" in entry:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            elif addr == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def _get_client_ip(request: Request) -> str:
    direct_ip = request.client.host if request.client and request.client.host else "unknown"
    if _is_trusted_proxy(direct_ip):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            valid_ips: list[str] = []
            for part in parts:
                try:
                    valid_ips.append(str(ipaddress.ip_address(part)))
                except ValueError:
                    continue
            for candidate in reversed(valid_ips):
                if not _is_trusted_proxy(candidate):
                    return candidate
            if valid_ips:
                return valid_ips[0]
    return direct_ip


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    direct_ip = request.client.host if request.client and request.client.host else ""
    if _is_trusted_proxy(direct_ip):
        xfp = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        if xfp == "https":
            return True
    return False


def _is_secure_cookie(request: Request) -> bool:
    env_flag = os.environ.get("MCPE_COOKIE_SECURE", "").strip().lower()
    if env_flag == "true":
        return True
    if _is_https_request(request):
        return True
    if cfg.IS_PRODUCTION and env_flag != "false":
        return True
    return False


def _set_auth_cookie(request: Request, response: Response, token: str) -> None:
    secure = _is_secure_cookie(request)
    max_age = cfg.TOKEN_EXPIRE_SECONDS
    response.set_cookie(
        key="mcpe_token",
        value=token,
        httponly=True,
        samesite="lax",
        secure=secure,
        max_age=max_age,
        path="/",
    )
    csrf_token = secrets.token_urlsafe(32)
    response.set_cookie(
        key="mcpe_csrf",
        value=csrf_token,
        httponly=False,
        samesite="lax",
        secure=secure,
        max_age=max_age,
        path="/",
    )


def _now_ts() -> int:
    return int(time.time())


_RATE_LIMIT_CLEANUP_LOCK = threading.Lock()
_LAST_RATE_LIMIT_CLEANUP_TS = 0
_RATE_LIMIT_CLEANUP_INTERVAL = 60


def _cleanup_expired_rate_limits(now: int, force: bool = False) -> int:
    global _LAST_RATE_LIMIT_CLEANUP_TS
    with _RATE_LIMIT_CLEANUP_LOCK:
        if not force and (now - _LAST_RATE_LIMIT_CLEANUP_TS) < _RATE_LIMIT_CLEANUP_INTERVAL:
            return 0
        max_window = max(
            cfg.AUTH_RATE_LIMIT_USER_WINDOW,
            cfg.AUTH_RATE_LIMIT_ADMIN_WINDOW,
            cfg.AUTH_RATE_LIMIT_REGISTER_WINDOW,
        )
        cutoff_window = now - max_window
        deleted = 0
        with get_db() as conn:
            begin_write_tx(conn)
            if not force:
                meta_row = db_execute(
                    conn,
                    "SELECT meta_value FROM auth_rate_limit_meta WHERE meta_key = 'last_cleanup_ts'",
                ).fetchone()
                if meta_row is not None:
                    db_last_ts = int(meta_row["meta_value"])
                    if (now - db_last_ts) < _RATE_LIMIT_CLEANUP_INTERVAL:
                        _LAST_RATE_LIMIT_CLEANUP_TS = db_last_ts
                        return 0
            cur = db_execute(
                conn,
                "DELETE FROM auth_rate_limits WHERE blocked_until <= ? AND window_start <= ?",
                (now, cutoff_window),
            )
            deleted = cur.rowcount
            db_execute(
                conn,
                """
                INSERT INTO auth_rate_limit_meta (meta_key, meta_value)
                VALUES ('last_cleanup_ts', ?)
                ON CONFLICT(meta_key) DO UPDATE SET meta_value = excluded.meta_value
                """,
                (now,),
            )
        _LAST_RATE_LIMIT_CLEANUP_TS = now
        return deleted


def _check_auth_rate_limit(
    ip_buckets: list[str],
    max_attempts: int,
    window_seconds: int,
    acct_bucket: Optional[str] = None,
    ip_acct_bucket: Optional[str] = None,
) -> None:
    now = _now_ts()
    with get_db() as conn:
        ip_acct_fails = 0
        for bkey in ip_buckets:
            row = db_execute(
                conn,
                "SELECT fail_count, window_start, blocked_until FROM auth_rate_limits WHERE bucket_key = ?",
                (bkey,),
            ).fetchone()
            if not row:
                continue
            if row["blocked_until"] > now:
                retry_after = max(1, int(row["blocked_until"] - now))
                raise HTTPException(
                    status_code=429,
                    detail="Çok fazla başarısız deneme. Lütfen daha sonra tekrar deneyin.",
                    headers={"Retry-After": str(retry_after)},
                )
            if (now - row["window_start"]) < window_seconds and bkey == ip_acct_bucket:
                ip_acct_fails = int(row["fail_count"])

        # Distributed account protection: allow at least 1 local typo from a clean IP
        # before enforcing global acct_bucket 429, scaling threshold with max_attempts.
        acct_trigger_fails = max(2, max_attempts // 2)
        if acct_bucket and ip_acct_fails >= acct_trigger_fails:
            arow = db_execute(
                conn,
                "SELECT fail_count, window_start, blocked_until FROM auth_rate_limits WHERE bucket_key = ?",
                (acct_bucket,),
            ).fetchone()
            if arow and arow["blocked_until"] > now:
                retry_after = max(1, int(arow["blocked_until"] - now))
                raise HTTPException(
                    status_code=429,
                    detail="Çok fazla başarısız deneme. Lütfen daha sonra tekrar deneyin.",
                    headers={"Retry-After": str(retry_after)},
                )


def _record_auth_failure(buckets: list[str], max_attempts: int, window_seconds: int) -> None:
    now = _now_ts()
    with get_db() as conn:
        begin_write_tx(conn)
        for bkey in buckets:
            db_execute(
                conn,
                """
                INSERT INTO auth_rate_limits (bucket_key, fail_count, window_start, blocked_until, updated_at)
                VALUES (?, 1, ?, CASE WHEN ? <= 1 THEN (? + ?) ELSE 0 END, ?)
                ON CONFLICT(bucket_key) DO UPDATE SET
                    fail_count = CASE
                        WHEN (? - auth_rate_limits.window_start) >= ? THEN 1
                        ELSE auth_rate_limits.fail_count + 1
                    END,
                    window_start = CASE
                        WHEN (? - auth_rate_limits.window_start) >= ? THEN ?
                        ELSE auth_rate_limits.window_start
                    END,
                    blocked_until = CASE
                        WHEN (? - auth_rate_limits.window_start) >= ? THEN
                            CASE WHEN ? <= 1 THEN (? + ?) ELSE 0 END
                        WHEN (auth_rate_limits.fail_count + 1) >= ? THEN (? + ?)
                        ELSE auth_rate_limits.blocked_until
                    END,
                    updated_at = ?
                """,
                (
                    bkey, now, max_attempts, now, window_seconds, now,
                    now, window_seconds,
                    now, window_seconds, now,
                    now, window_seconds, max_attempts, now, window_seconds,
                    max_attempts, now, window_seconds,
                    now,
                ),
            )
    _cleanup_expired_rate_limits(now)


def _reset_auth_buckets(buckets: list[str]) -> None:
    if not buckets:
        return
    with get_db() as conn:
        begin_write_tx(conn)
        for bkey in buckets:
            db_execute(conn, "DELETE FROM auth_rate_limits WHERE bucket_key = ?", (bkey,))


COMMON_WEAK_PASSWORDS = {
    "12345678",
    "123456789",
    "1234567890",
    "password",
    "password123",
    "qwerty123",
    "admin123",
    "admin1234",
    "letmein123",
    "iloveyou",
    "welcome1",
    "bedrock1",
}


def _validate_password_strength(password: str, username: str, email: str) -> None:
    pw_lower = password.strip().lower()
    email_local = email.split("@", 1)[0].strip().lower()
    if pw_lower in COMMON_WEAK_PASSWORDS:
        raise HTTPException(status_code=400, detail="Bu şifre çok yaygın ve güvensizdir. Daha güçlü bir şifre seçin.")
    if len(set(password)) < 4:
        raise HTTPException(status_code=400, detail="Şifre çok basit tekrarlar içeriyor.")
    if pw_lower == username.strip().lower() or (email_local and pw_lower == email_local):
        raise HTTPException(status_code=400, detail="Şifre kullanıcı adınız veya e-posta adresinizle aynı olamaz.")
    has_letter = any(c.isalpha() for c in password)
    has_digit_or_sym = any(c.isdigit() or not c.isalnum() for c in password)
    if not (has_letter and has_digit_or_sym):
        raise HTTPException(
            status_code=400,
            detail="Şifre en az bir harf ve en az bir rakam veya özel karakter içermelidir.",
        )


def _build_content_disposition(filename: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f/\\]", "", (filename or "download.mcaddon")).strip()
    cleaned = cleaned.replace('"', "")
    if not cleaned:
        cleaned = "download.mcaddon"
    ascii_fallback = cleaned.encode("ascii", "ignore").decode("ascii").strip() or "download.mcaddon"
    encoded_utf8 = quote(cleaned, safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_utf8}"


# ---------- Health & Config ----------
@app.get("/api/health")
def health_check():
    return {"status": "ok", "platform": "BedrockVault"}


@app.get("/api/meta/versions")
def get_available_versions():
    with get_db() as conn:
        db_versions = [
            r["version"]
            for r in db_execute(conn, "SELECT DISTINCT version FROM mod_versions ORDER BY version DESC").fetchall()
        ]
    combined = list(dict.fromkeys(DEFAULT_MC_VERSIONS + db_versions))
    return {"versions": combined}


# ---------- Auth Routes ----------
@app.post("/api/auth/register")
def register_user(payload: RegisterRequest, request: Request, response: Response):
    client_ip = _get_client_ip(request)
    reg_buckets = [f"register:ip:{client_ip}"]
    _check_auth_rate_limit(reg_buckets, cfg.AUTH_RATE_LIMIT_REGISTER_MAX, cfg.AUTH_RATE_LIMIT_REGISTER_WINDOW)

    username = payload.username.strip()
    email = payload.email.strip().lower()
    if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", username):
        _record_auth_failure(reg_buckets, cfg.AUTH_RATE_LIMIT_REGISTER_MAX, cfg.AUTH_RATE_LIMIT_REGISTER_WINDOW)
        raise HTTPException(status_code=400, detail="Kullanıcı adı yalnızca harf, rakam ve _ . - içerebilir.")
    if "@" not in email or "." not in email:
        _record_auth_failure(reg_buckets, cfg.AUTH_RATE_LIMIT_REGISTER_MAX, cfg.AUTH_RATE_LIMIT_REGISTER_WINDOW)
        raise HTTPException(status_code=400, detail="Geçerli bir e-posta adresi girin.")

    try:
        _validate_password_strength(payload.password, username, email)
    except HTTPException:
        _record_auth_failure(reg_buckets, cfg.AUTH_RATE_LIMIT_REGISTER_MAX, cfg.AUTH_RATE_LIMIT_REGISTER_WINDOW)
        raise

    pw_hash = hash_password(payload.password)
    with get_db() as conn:
        exists = db_execute(
            conn,
            "SELECT id FROM users WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)",
            (username, email),
        ).fetchone()
        if exists:
            _record_auth_failure(reg_buckets, cfg.AUTH_RATE_LIMIT_REGISTER_MAX, cfg.AUTH_RATE_LIMIT_REGISTER_WINDOW)
            raise HTTPException(status_code=409, detail="Bu kullanıcı adı veya e-posta zaten kayıtlı.")

        # Always force role='user' on public registration
        user_id = insert_returning_id(
            conn,
            "INSERT INTO users (username, email, password_hash, role, token_version) VALUES (?, ?, ?, 'user', 1)",
            (username, email, pw_hash),
        )

    _record_auth_failure(reg_buckets, cfg.AUTH_RATE_LIMIT_REGISTER_MAX, cfg.AUTH_RATE_LIMIT_REGISTER_WINDOW)
    token = create_access_token(user_id, username, "user", token_version=1)
    _set_auth_cookie(request, response, token)
    return {
        "user": {"id": user_id, "username": username, "email": email, "role": "user"},
    }


@app.post("/api/auth/login")
def login_user(payload: LoginRequest, request: Request, response: Response):
    ident = payload.identifier.strip()
    client_ip = _get_client_ip(request)
    ip_bucket = f"login:ip:{client_ip}"
    ip_acct_bucket = f"login:ip_acct:{client_ip}:{ident.lower()}" if ident else None
    acct_bucket = f"login:acct:{ident.lower()}" if ident else None
    ip_buckets = [b for b in (ip_bucket, ip_acct_bucket) if b]
    all_buckets = [b for b in (ip_bucket, ip_acct_bucket, acct_bucket) if b]
    _check_auth_rate_limit(
        ip_buckets,
        cfg.AUTH_RATE_LIMIT_USER_MAX,
        cfg.AUTH_RATE_LIMIT_USER_WINDOW,
        acct_bucket=acct_bucket,
        ip_acct_bucket=ip_acct_bucket,
    )

    with get_db() as conn:
        row = db_execute(
            conn,
            "SELECT id, username, email, password_hash, role, is_active, token_version FROM users WHERE LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)",
            (ident, ident),
        ).fetchone()

    stored_hash = row["password_hash"] if row else DUMMY_PASSWORD_HASH
    pw_ok = verify_password(payload.password, stored_hash)

    if not row or not pw_ok or not row["is_active"] or row["role"] == "admin":
        _record_auth_failure(all_buckets, cfg.AUTH_RATE_LIMIT_USER_MAX, cfg.AUTH_RATE_LIMIT_USER_WINDOW)
        raise HTTPException(status_code=401, detail="Kullanıcı adı/e-posta veya şifre hatalı.")

    _reset_auth_buckets([b for b in (ip_acct_bucket, acct_bucket) if b])
    token = create_access_token(row["id"], row["username"], row["role"], token_version=row["token_version"])
    _set_auth_cookie(request, response, token)
    return {
        "user": {"id": row["id"], "username": row["username"], "email": row["email"], "role": row["role"]},
    }


@app.post("/api/auth/admin-login")
def login_admin(payload: LoginRequest, request: Request, response: Response):
    ident = payload.identifier.strip()
    client_ip = _get_client_ip(request)
    ip_bucket = f"admin_login:ip:{client_ip}"
    ip_acct_bucket = f"admin_login:ip_acct:{client_ip}:{ident.lower()}" if ident else None
    acct_bucket = f"admin_login:acct:{ident.lower()}" if ident else None
    ip_buckets = [b for b in (ip_bucket, ip_acct_bucket) if b]
    all_buckets = [b for b in (ip_bucket, ip_acct_bucket, acct_bucket) if b]
    _check_auth_rate_limit(
        ip_buckets,
        cfg.AUTH_RATE_LIMIT_ADMIN_MAX,
        cfg.AUTH_RATE_LIMIT_ADMIN_WINDOW,
        acct_bucket=acct_bucket,
        ip_acct_bucket=ip_acct_bucket,
    )

    with get_db() as conn:
        row = db_execute(
            conn,
            "SELECT id, username, email, password_hash, role, is_active, token_version FROM users WHERE (LOWER(username) = LOWER(?) OR LOWER(email) = LOWER(?)) AND role = 'admin'",
            (ident, ident),
        ).fetchone()

    stored_hash = row["password_hash"] if row else DUMMY_PASSWORD_HASH
    pw_ok = verify_password(payload.password, stored_hash)

    if not row or not pw_ok or not row["is_active"]:
        _record_auth_failure(all_buckets, cfg.AUTH_RATE_LIMIT_ADMIN_MAX, cfg.AUTH_RATE_LIMIT_ADMIN_WINDOW)
        raise HTTPException(status_code=401, detail="Admin kimlik bilgileri hatalı.")

    _reset_auth_buckets([b for b in (ip_acct_bucket, acct_bucket) if b])
    token = create_access_token(row["id"], row["username"], "admin", token_version=row["token_version"])
    _set_auth_cookie(request, response, token)
    return {
        "user": {"id": row["id"], "username": row["username"], "email": row["email"], "role": "admin"},
    }


@app.post("/api/auth/logout")
def logout_user(request: Request, response: Response, user: Optional[dict] = Depends(get_current_user_optional)):
    if user:
        bump_user_token_version(user["id"])
    response.delete_cookie("mcpe_token", path="/")
    response.delete_cookie("mcpe_csrf", path="/")
    return {"message": "Çıkış yapıldı."}


@app.get("/api/auth/me")
def get_me(request: Request, response: Response, user: Optional[dict] = Depends(get_current_user_optional)):
    if user and not request.cookies.get("mcpe_csrf"):
        response.set_cookie(
            key="mcpe_csrf",
            value=secrets.token_urlsafe(32),
            httponly=False,
            samesite="lax",
            secure=_is_secure_cookie(request),
            max_age=cfg.TOKEN_EXPIRE_SECONDS,
            path="/",
        )
    return {"user": user}


# ---------- Public Categories ----------
@app.get("/api/categories")
def list_categories():
    with get_db() as conn:
        rows = db_execute(
            conn,
            """
            SELECT c.*,
                   (SELECT COUNT(*) FROM mods m WHERE m.category_id = c.id AND m.is_published = 1) AS mod_count
            FROM categories c
            ORDER BY c.name ASC
            """
        ).fetchall()
    return {"categories": [_serialize_category(r) for r in rows]}


# ---------- Public Mods & Search ----------
@app.get("/api/mods")
def list_mods(
    q: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    version: Optional[str] = Query(default=None),
    section: Optional[str] = Query(default=None, description="featured | popular | latest"),
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    where_clauses = ["m.is_published = 1"]
    params: list = []

    if q and q.strip():
        like = f"%{q.strip()}%"
        where_clauses.append("(LOWER(m.title) LIKE LOWER(?) OR LOWER(m.short_description) LIKE LOWER(?) OR LOWER(m.detailed_description) LIKE LOWER(?))")
        params.extend([like, like, like])

    if category and category.strip() and category.strip().lower() != "all":
        cat_val = category.strip()
        if cat_val.isdigit():
            where_clauses.append("m.category_id = ?")
            params.append(int(cat_val))
        else:
            where_clauses.append("m.category_id IN (SELECT id FROM categories WHERE slug = ? OR LOWER(name) = LOWER(?))")
            params.extend([cat_val, cat_val])

    if version and version.strip() and version.strip().lower() != "all":
        where_clauses.append("EXISTS (SELECT 1 FROM mod_versions mv WHERE mv.mod_id = m.id AND mv.version = ?)")
        params.append(version.strip())

    order_by = "m.created_at DESC, m.id DESC"
    if section == "featured":
        where_clauses.append("m.is_featured = 1")
        order_by = "m.updated_at DESC, m.id DESC"
    elif section == "popular":
        where_clauses.append("(m.is_popular = 1 OR m.download_count > 0)")
        order_by = "m.is_popular DESC, m.download_count DESC, m.id DESC"
    elif section == "latest":
        order_by = "m.is_new DESC, m.created_at DESC, m.id DESC"

    where_sql = " AND ".join(where_clauses)
    with get_db() as conn:
        total = db_execute(conn, f"SELECT COUNT(*) AS cnt FROM mods m WHERE {where_sql}", params).fetchone()["cnt"]
        rows = db_execute(
            conn,
            f"SELECT m.* FROM mods m WHERE {where_sql} ORDER BY {order_by} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        mods = [_serialize_mod(conn, r, include_details=False) for r in rows]

    return {"mods": mods, "total": total}


@app.get("/api/mods/search")
def instant_search_mods(
    q: str = Query(default=""),
    category: Optional[str] = Query(default=None),
    version: Optional[str] = Query(default=None),
    limit: int = Query(default=8, ge=1, le=20),
):
    return list_mods(q=q, category=category, version=version, limit=limit, offset=0)


@app.get("/api/mods/{slug_or_id}")
def get_mod_detail(slug_or_id: str, user: Optional[dict] = Depends(get_current_user_optional)):
    is_admin = bool(user and user.get("role") == "admin")
    with get_db() as conn:
        if slug_or_id.isdigit():
            row = db_execute(conn, "SELECT * FROM mods WHERE id = ?", (int(slug_or_id),)).fetchone()
        else:
            row = db_execute(conn, "SELECT * FROM mods WHERE slug = ?", (slug_or_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Mod bulunamadı.")
        if not row["is_published"] and not is_admin:
            raise HTTPException(status_code=404, detail="Mod şu anda yayında değil.")
        return {"mod": _serialize_mod(conn, row, include_details=True)}


# ---------- Direct Server Download ----------
@app.get("/api/mods/{mod_id}/download")
def direct_download_mod(mod_id: int, user: Optional[dict] = Depends(get_current_user_optional)):
    is_admin = bool(user and user.get("role") == "admin")
    r2_active = is_r2_enabled()
    stream_iter = None
    stream_len = None
    file_path = None

    with get_db() as conn:
        row = db_execute(conn, "SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Mod bulunamadı.")
        if not row["is_published"] and not is_admin:
            raise HTTPException(status_code=404, detail="Mod yayında değil.")
        if not row["mod_filename"]:
            raise HTTPException(status_code=404, detail="Bu moda ait yüklenmiş bir dosya bulunamadı.")

        download_name = row["mod_original_filename"] or f"{row['slug']}{row['mod_file_ext'] or '.mcaddon'}"
        # Ensure exact extension is preserved for Android & Minecraft import
        ext = (row["mod_file_ext"] or Path(download_name).suffix).lower()
        if ext and not download_name.lower().endswith(ext):
            download_name = f"{download_name}{ext}"

        if r2_active:
            stream_iter, stream_len, _ = open_r2_stream(cfg.R2_MODS_PREFIX, row["mod_filename"])
        else:
            file_path = resolve_safe_storage_path(MODS_STORAGE_DIR, row["mod_filename"])
            if not file_path or not file_path.exists():
                raise HTTPException(status_code=404, detail="Mod dosyası sunucuda bulunamadı.")

        db_execute(conn, "UPDATE mods SET download_count = download_count + 1 WHERE id = ?", (mod_id,))
        fallback_size = row["mod_file_size"]

    # Android/Mobile compatible direct download headers
    mime_map = {
        ".mcaddon": "application/octet-stream",
        ".mcpack": "application/octet-stream",
        ".mcworld": "application/octet-stream",
        ".zip": "application/zip",
    }
    media_type = mime_map.get(ext, "application/octet-stream")
    headers = {
        "Content-Disposition": _build_content_disposition(download_name),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    }
    if r2_active:
        effective_len = stream_len if stream_len is not None else (fallback_size or None)
        if effective_len is not None:
            headers["Content-Length"] = str(effective_len)
        return StreamingResponse(stream_iter, media_type=media_type, headers=headers)

    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        filename=download_name,
        headers=headers,
    )


# ---------- Media Serving ----------
@app.get("/api/media/images/{filename}")
def serve_image(filename: str):
    if is_r2_enabled():
        stream_iter, stream_len, r2_ct = open_r2_stream(cfg.R2_IMAGES_PREFIX, filename)
        mime, _ = mimetypes.guess_type(filename)
        headers = {
            "Cache-Control": "public, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        }
        if stream_len is not None:
            headers["Content-Length"] = str(stream_len)
        return StreamingResponse(
            stream_iter,
            media_type=mime or r2_ct or "image/png",
            headers=headers,
        )

    file_path = resolve_safe_storage_path(IMAGES_STORAGE_DIR, filename)
    if not file_path or not file_path.exists():
        raise HTTPException(status_code=404, detail="Görsel bulunamadı.")
    mime, _ = mimetypes.guess_type(str(file_path))
    return FileResponse(
        path=str(file_path),
        media_type=mime or "image/png",
        headers={"Cache-Control": "public, max-age=86400"},
    )


# ---------- ADMIN ROUTES (Strictly Server-Side Role Verified) ----------
@app.get("/api/admin/stats")
def admin_stats(_admin: dict = Depends(require_admin)):
    with get_db() as conn:
        total_mods = db_execute(conn, "SELECT COUNT(*) AS cnt FROM mods").fetchone()["cnt"]
        published_mods = db_execute(conn, "SELECT COUNT(*) AS cnt FROM mods WHERE is_published = 1").fetchone()["cnt"]
        total_categories = db_execute(conn, "SELECT COUNT(*) AS cnt FROM categories").fetchone()["cnt"]
        total_downloads = db_execute(conn, "SELECT COALESCE(SUM(download_count), 0) AS total_dl FROM mods").fetchone()["total_dl"]
        total_users = db_execute(conn, "SELECT COUNT(*) AS cnt FROM users WHERE role = 'user'").fetchone()["cnt"]
    return {
        "stats": {
            "total_mods": total_mods,
            "published_mods": published_mods,
            "total_categories": total_categories,
            "total_downloads": total_downloads,
            "total_users": total_users,
        }
    }


@app.get("/api/admin/mods")
def admin_list_mods(_admin: dict = Depends(require_admin)):
    with get_db() as conn:
        rows = db_execute(conn, "SELECT * FROM mods ORDER BY updated_at DESC, id DESC").fetchall()
        mods = [_serialize_mod(conn, r, include_details=True) for r in rows]
    return {"mods": mods}


@app.post("/api/admin/mods", status_code=201)
async def admin_create_mod(
    title: str = Form(...),
    short_description: str = Form(""),
    detailed_description: str = Form(""),
    features: str = Form("[]"),
    install_instructions: str = Form(""),
    category_id: Optional[int] = Form(None),
    versions: str = Form("[]"),
    youtube_url: str = Form(""),
    is_featured: bool = Form(False),
    is_popular: bool = Form(False),
    is_new: bool = Form(True),
    is_published: bool = Form(True),
    cover_image: Optional[UploadFile] = File(None),
    thumbnail_image: Optional[UploadFile] = File(None),
    gallery_images: List[UploadFile] = File(default=[]),
    mod_file: Optional[UploadFile] = File(None),
    _admin: dict = Depends(require_admin),
):
    clean_title = title.strip()
    if len(clean_title) < 2:
        raise HTTPException(status_code=400, detail="Mod adı en az 2 karakter olmalıdır.")

    base_slug = slugify(clean_title)
    yt_url = youtube_url.strip() or None
    yt_id = extract_youtube_id(yt_url) if yt_url else None
    if yt_url and not yt_id:
        raise HTTPException(status_code=400, detail="Geçersiz YouTube video bağlantısı.")

    try:
        features_list = json.loads(features) if features.strip().startswith("[") else [
            line.strip() for line in features.splitlines() if line.strip()
        ]
    except Exception:
        features_list = [line.strip() for line in features.splitlines() if line.strip()]

    try:
        versions_list = json.loads(versions) if versions.strip().startswith("[") else [
            v.strip() for v in versions.split(",") if v.strip()
        ]
    except Exception:
        versions_list = [v.strip() for v in versions.split(",") if v.strip()]

    cover_fn = None
    thumb_fn = None
    mod_fn = None
    mod_orig_fn = None
    mod_size = 0
    mod_ext = None
    saved_gallery: list[str] = []

    try:
        if cover_image and cover_image.filename:
            cover_fn, _, _, _ = await _save_upload_file(
                cover_image, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="cover_"
            )
        if thumbnail_image and thumbnail_image.filename:
            thumb_fn, _, _, _ = await _save_upload_file(
                thumbnail_image, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="thumb_"
            )
        for g_img in gallery_images:
            if g_img and g_img.filename:
                g_fn, _, _, _ = await _save_upload_file(
                    g_img, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="gal_"
                )
                saved_gallery.append(g_fn)
        if mod_file and mod_file.filename:
            mod_fn, mod_orig_fn, mod_size, mod_ext = await _save_upload_file(
                mod_file, MODS_STORAGE_DIR, ALLOWED_MOD_EXTENSIONS, MAX_MOD_FILE_SIZE, prefix="mod_"
            )

        with get_db() as conn:
            slug = base_slug
            suffix = 1
            while db_execute(conn, "SELECT id FROM mods WHERE slug = ?", (slug,)).fetchone():
                slug = f"{base_slug}-{suffix}"
                suffix += 1

            mod_id = insert_returning_id(
                conn,
                """
                INSERT INTO mods (
                    title, slug, short_description, detailed_description, features, install_instructions,
                    category_id, cover_image, thumbnail_image, youtube_url, youtube_id,
                    mod_filename, mod_original_filename, mod_file_size, mod_file_ext,
                    is_featured, is_popular, is_new, is_published
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    clean_title,
                    slug,
                    short_description.strip(),
                    detailed_description.strip(),
                    json.dumps(features_list, ensure_ascii=False),
                    install_instructions.strip(),
                    category_id if category_id else None,
                    cover_fn,
                    thumb_fn,
                    yt_url,
                    yt_id,
                    mod_fn,
                    mod_orig_fn,
                    mod_size,
                    mod_ext,
                    int(is_featured),
                    int(is_popular),
                    int(is_new),
                    int(is_published),
                ),
            )

            for ver in dict.fromkeys(versions_list):
                if ver:
                    db_execute(
                        conn,
                        "INSERT INTO mod_versions (mod_id, version) VALUES (?, ?) ON CONFLICT (mod_id, version) DO NOTHING",
                        (mod_id, ver),
                    )
            for idx, g_fn in enumerate(saved_gallery):
                db_execute(
                    conn,
                    "INSERT INTO mod_images (mod_id, image_filename, sort_order) VALUES (?, ?, ?)",
                    (mod_id, g_fn, idx),
                )

            created_row = db_execute(conn, "SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
            return {"mod": _serialize_mod(conn, created_row, include_details=True)}
    except Exception:
        # Rollback uploaded files on error
        rollback_items: list[tuple[Path, Optional[str]]] = [
            (IMAGES_STORAGE_DIR, cover_fn),
            (IMAGES_STORAGE_DIR, thumb_fn),
            (MODS_STORAGE_DIR, mod_fn),
            *[(IMAGES_STORAGE_DIR, g_fn) for g_fn in saved_gallery],
        ]
        _cleanup_failed_upload_files(rollback_items)
        raise


@app.put("/api/admin/mods/{mod_id}")
async def admin_update_mod(
    mod_id: int,
    title: str = Form(...),
    short_description: str = Form(""),
    detailed_description: str = Form(""),
    features: str = Form("[]"),
    install_instructions: str = Form(""),
    category_id: Optional[int] = Form(None),
    versions: str = Form("[]"),
    youtube_url: str = Form(""),
    clear_youtube: bool = Form(False),
    is_featured: bool = Form(False),
    is_popular: bool = Form(False),
    is_new: bool = Form(False),
    is_published: bool = Form(True),
    cover_image: Optional[UploadFile] = File(None),
    thumbnail_image: Optional[UploadFile] = File(None),
    gallery_images: List[UploadFile] = File(default=[]),
    mod_file: Optional[UploadFile] = File(None),
    _admin: dict = Depends(require_admin),
):
    with get_db() as conn:
        existing = db_execute(conn, "SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Mod bulunamadı.")

    clean_title = title.strip()
    if len(clean_title) < 2:
        raise HTTPException(status_code=400, detail="Mod adı en az 2 karakter olmalıdır.")

    if clear_youtube:
        yt_url = None
        yt_id = None
    else:
        yt_url = youtube_url.strip() or None
        yt_id = extract_youtube_id(yt_url) if yt_url else None
        if yt_url and not yt_id:
            raise HTTPException(status_code=400, detail="Geçersiz YouTube video bağlantısı.")

    try:
        features_list = json.loads(features) if features.strip().startswith("[") else [
            line.strip() for line in features.splitlines() if line.strip()
        ]
    except Exception:
        features_list = [line.strip() for line in features.splitlines() if line.strip()]

    try:
        versions_list = json.loads(versions) if versions.strip().startswith("[") else [
            v.strip() for v in versions.split(",") if v.strip()
        ]
    except Exception:
        versions_list = [v.strip() for v in versions.split(",") if v.strip()]

    cover_fn = existing["cover_image"]
    thumb_fn = existing["thumbnail_image"]
    mod_fn = existing["mod_filename"]
    mod_orig_fn = existing["mod_original_filename"]
    mod_size = existing["mod_file_size"]
    mod_ext = existing["mod_file_ext"]

    old_to_delete = []
    newly_saved: list[tuple[Path, str]] = []
    try:
        if cover_image and cover_image.filename:
            new_cover, _, _, _ = await _save_upload_file(
                cover_image, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="cover_"
            )
            newly_saved.append((IMAGES_STORAGE_DIR, new_cover))
            if cover_fn:
                old_to_delete.append((IMAGES_STORAGE_DIR, cover_fn))
            cover_fn = new_cover

        if thumbnail_image and thumbnail_image.filename:
            new_thumb, _, _, _ = await _save_upload_file(
                thumbnail_image, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="thumb_"
            )
            newly_saved.append((IMAGES_STORAGE_DIR, new_thumb))
            if thumb_fn:
                old_to_delete.append((IMAGES_STORAGE_DIR, thumb_fn))
            thumb_fn = new_thumb

        if mod_file and mod_file.filename:
            new_mod_fn, new_orig_fn, new_size, new_ext = await _save_upload_file(
                mod_file, MODS_STORAGE_DIR, ALLOWED_MOD_EXTENSIONS, MAX_MOD_FILE_SIZE, prefix="mod_"
            )
            newly_saved.append((MODS_STORAGE_DIR, new_mod_fn))
            if mod_fn:
                old_to_delete.append((MODS_STORAGE_DIR, mod_fn))
            mod_fn, mod_orig_fn, mod_size, mod_ext = new_mod_fn, new_orig_fn, new_size, new_ext

        saved_gallery: list[str] = []
        for g_img in gallery_images:
            if g_img and g_img.filename:
                g_fn, _, _, _ = await _save_upload_file(
                    g_img, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="gal_"
                )
                newly_saved.append((IMAGES_STORAGE_DIR, g_fn))
                saved_gallery.append(g_fn)
        with get_db() as conn:
            db_execute(
                conn,
                f"""
                UPDATE mods SET
                    title = ?, short_description = ?, detailed_description = ?, features = ?,
                    install_instructions = ?, category_id = ?, cover_image = ?, thumbnail_image = ?,
                    youtube_url = ?, youtube_id = ?, mod_filename = ?, mod_original_filename = ?,
                    mod_file_size = ?, mod_file_ext = ?, is_featured = ?, is_popular = ?,
                    is_new = ?, is_published = ?, updated_at = {utc_now_sql(conn)}
                WHERE id = ?
                """,
                (
                    clean_title,
                    short_description.strip(),
                    detailed_description.strip(),
                    json.dumps(features_list, ensure_ascii=False),
                    install_instructions.strip(),
                    category_id if category_id else None,
                    cover_fn,
                    thumb_fn,
                    yt_url,
                    yt_id,
                    mod_fn,
                    mod_orig_fn,
                    mod_size,
                    mod_ext,
                    int(is_featured),
                    int(is_popular),
                    int(is_new),
                    int(is_published),
                    mod_id,
                ),
            )

            db_execute(conn, "DELETE FROM mod_versions WHERE mod_id = ?", (mod_id,))
            for ver in dict.fromkeys(versions_list):
                if ver:
                    db_execute(
                        conn,
                        "INSERT INTO mod_versions (mod_id, version) VALUES (?, ?) ON CONFLICT (mod_id, version) DO NOTHING",
                        (mod_id, ver),
                    )

            if saved_gallery:
                max_order = db_execute(
                    conn,
                    "SELECT COALESCE(MAX(sort_order), -1) AS max_ord FROM mod_images WHERE mod_id = ?",
                    (mod_id,),
                ).fetchone()["max_ord"]
                for idx, g_fn in enumerate(saved_gallery, start=max_order + 1):
                    db_execute(
                        conn,
                        "INSERT INTO mod_images (mod_id, image_filename, sort_order) VALUES (?, ?, ?)",
                        (mod_id, g_fn, idx),
                    )

            if old_to_delete and is_r2_enabled():
                _enqueue_deletes_in_tx(conn, old_to_delete)

            updated_row = db_execute(conn, "SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
            result = _serialize_mod(conn, updated_row, include_details=True)
    except Exception:
        _cleanup_failed_upload_files(newly_saved)
        raise

    if old_to_delete:
        if is_r2_enabled():
            process_r2_delete_queue_batch()
        else:
            for directory, fn in old_to_delete:
                _delete_stored_file(directory, fn)
    return {"mod": result}


@app.patch("/api/admin/mods/{mod_id}/flags")
def admin_toggle_mod_flags(
    mod_id: int,
    payload: dict,
    _admin: dict = Depends(require_admin),
):
    allowed_fields = {"is_featured", "is_popular", "is_new", "is_published"}
    updates = {k: int(bool(v)) for k, v in payload.items() if k in allowed_fields}
    if not updates:
        raise HTTPException(status_code=400, detail="Güncellenecek alan belirtilmedi.")

    with get_db() as conn:
        set_sql = ", ".join(f"{k} = ?" for k in updates) + f", updated_at = {utc_now_sql(conn)}"
        row = db_execute(conn, "SELECT id FROM mods WHERE id = ?", (mod_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Mod bulunamadı.")
        db_execute(conn, f"UPDATE mods SET {set_sql} WHERE id = ?", [*updates.values(), mod_id])
        updated = db_execute(conn, "SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
        return {"mod": _serialize_mod(conn, updated, include_details=True)}


@app.delete("/api/admin/mods/{mod_id}")
def admin_delete_mod(mod_id: int, _admin: dict = Depends(require_admin)):
    r2_active = is_r2_enabled()
    with get_db() as conn:
        row = db_execute(conn, "SELECT * FROM mods WHERE id = ?", (mod_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Mod bulunamadı.")
        gallery = db_execute(conn, "SELECT image_filename FROM mod_images WHERE mod_id = ?", (mod_id,)).fetchall()
        to_delete: list[tuple[Path, Optional[str]]] = [
            (IMAGES_STORAGE_DIR, row["cover_image"]),
            (IMAGES_STORAGE_DIR, row["thumbnail_image"]),
            (MODS_STORAGE_DIR, row["mod_filename"]),
            *[(IMAGES_STORAGE_DIR, g["image_filename"]) for g in gallery],
        ]
        if r2_active:
            _enqueue_deletes_in_tx(conn, to_delete)
        db_execute(conn, "DELETE FROM mods WHERE id = ?", (mod_id,))

    if r2_active:
        process_r2_delete_queue_batch()
    else:
        for directory, fn in to_delete:
            _delete_stored_file(directory, fn)

    return {"message": "Mod ve ilişkili dosyalar kalıcı olarak silindi."}


@app.delete("/api/admin/mods/{mod_id}/gallery/{image_id}")
def admin_delete_gallery_image(mod_id: int, image_id: int, _admin: dict = Depends(require_admin)):
    r2_active = is_r2_enabled()
    with get_db() as conn:
        row = db_execute(
            conn,
            "SELECT id, image_filename FROM mod_images WHERE id = ? AND mod_id = ?",
            (image_id, mod_id),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Galeri görseli bulunamadı.")
        if r2_active:
            _enqueue_deletes_in_tx(conn, [(IMAGES_STORAGE_DIR, row["image_filename"])])
        db_execute(conn, "DELETE FROM mod_images WHERE id = ?", (image_id,))
    if r2_active:
        process_r2_delete_queue_batch()
    else:
        _delete_stored_file(IMAGES_STORAGE_DIR, row["image_filename"])
    return {"message": "Görsel silindi."}


# ---------- Admin Category CRUD ----------
@app.post("/api/admin/categories", status_code=201)
async def admin_create_category(
    name: str = Form(...),
    description: str = Form(""),
    image: Optional[UploadFile] = File(None),
    _admin: dict = Depends(require_admin),
):
    clean_name = name.strip()
    if len(clean_name) < 2:
        raise HTTPException(status_code=400, detail="Kategori adı en az 2 karakter olmalıdır.")
    slug = slugify(clean_name)
    img_fn = None
    if image and image.filename:
        img_fn, _, _, _ = await _save_upload_file(
            image, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="cat_"
        )

    try:
        with get_db() as conn:
            exists = db_execute(
                conn,
                "SELECT id FROM categories WHERE LOWER(name) = LOWER(?) OR slug = ?",
                (clean_name, slug),
            ).fetchone()
            if exists:
                raise HTTPException(status_code=409, detail="Bu isimde bir kategori zaten var.")
            new_cat_id = insert_returning_id(
                conn,
                "INSERT INTO categories (name, slug, description, image_filename) VALUES (?, ?, ?, ?)",
                (clean_name, slug, description.strip(), img_fn),
            )
            cat_row = db_execute(conn, "SELECT * FROM categories WHERE id = ?", (new_cat_id,)).fetchone()
            return {"category": _serialize_category(cat_row)}
    except Exception:
        _cleanup_failed_upload_files([(IMAGES_STORAGE_DIR, img_fn)])
        raise


@app.put("/api/admin/categories/{cat_id}")
async def admin_update_category(
    cat_id: int,
    name: str = Form(...),
    description: str = Form(""),
    image: Optional[UploadFile] = File(None),
    _admin: dict = Depends(require_admin),
):
    with get_db() as conn:
        existing = db_execute(conn, "SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Kategori bulunamadı.")

    clean_name = name.strip()
    if len(clean_name) < 2:
        raise HTTPException(status_code=400, detail="Kategori adı en az 2 karakter olmalıdır.")
    slug = slugify(clean_name)
    img_fn = existing["image_filename"]
    old_img = None
    new_img = None

    if image and image.filename:
        new_img, _, _, _ = await _save_upload_file(
            image, IMAGES_STORAGE_DIR, ALLOWED_IMAGE_EXTENSIONS, MAX_IMAGE_FILE_SIZE, prefix="cat_"
        )
        old_img = img_fn
        img_fn = new_img

    try:
        with get_db() as conn:
            dup = db_execute(
                conn,
                "SELECT id FROM categories WHERE (LOWER(name) = LOWER(?) OR slug = ?) AND id != ?",
                (clean_name, slug, cat_id),
            ).fetchone()
            if dup:
                raise HTTPException(status_code=409, detail="Bu isimde başka bir kategori zaten var.")
            db_execute(
                conn,
                "UPDATE categories SET name = ?, slug = ?, description = ?, image_filename = ? WHERE id = ?",
                (clean_name, slug, description.strip(), img_fn, cat_id),
            )
            if old_img and is_r2_enabled():
                _enqueue_deletes_in_tx(conn, [(IMAGES_STORAGE_DIR, old_img)])
            cat_row = db_execute(conn, "SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
    except Exception:
        if new_img:
            _cleanup_failed_upload_files([(IMAGES_STORAGE_DIR, new_img)])
        raise

    if old_img:
        if is_r2_enabled():
            process_r2_delete_queue_batch()
        else:
            _delete_stored_file(IMAGES_STORAGE_DIR, old_img)
    return {"category": _serialize_category(cat_row)}


@app.delete("/api/admin/categories/{cat_id}")
def admin_delete_category(cat_id: int, _admin: dict = Depends(require_admin)):
    r2_active = is_r2_enabled()
    with get_db() as conn:
        existing = db_execute(conn, "SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Kategori bulunamadı.")
        if r2_active and existing["image_filename"]:
            _enqueue_deletes_in_tx(conn, [(IMAGES_STORAGE_DIR, existing["image_filename"])])
        db_execute(conn, "DELETE FROM categories WHERE id = ?", (cat_id,))
    if r2_active and existing["image_filename"]:
        process_r2_delete_queue_batch()
    else:
        _delete_stored_file(IMAGES_STORAGE_DIR, existing["image_filename"])
    return {"message": "Kategori silindi."}


# ---------- SEO Routes ----------
@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return "User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /api/admin/\nSitemap: /sitemap.xml\n"


@app.get("/sitemap.xml")
def sitemap_xml(request: Request):
    base = str(request.base_url).rstrip("/")
    urls = [f"{base}/", f"{base}/mods", f"{base}/categories"]
    with get_db() as conn:
        mods = db_execute(conn, "SELECT slug, updated_at FROM mods WHERE is_published = 1").fetchall()
        for m in mods:
            urls.append(f"{base}/mod/{m['slug']}")
    xml_items = "\n".join(f"  <url><loc>{u}</loc></url>" for u in urls)
    xml = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{xml_items}\n</urlset>'
    return Response(content=xml, media_type="application/xml")


# ---------- SPA Frontend Catch-All ----------
@app.get("/{full_path:path}", response_class=HTMLResponse)
def serve_spa(full_path: str):
    if full_path.startswith("api/"):
        raise HTTPException(status_code=404, detail="API endpoint bulunamadı.")
    index_file = TEMPLATES_DIR / "index.html"
    if not index_file.exists():
        return HTMLResponse("<h1>BedrockVault yükleniyor...</h1>", status_code=200)
    return HTMLResponse(content=index_file.read_text(encoding="utf-8"))

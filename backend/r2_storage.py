import logging
import secrets
import threading
import time
from pathlib import Path
from typing import Iterator, Optional

from fastapi import HTTPException

from . import config as cfg
from .database import begin_write_tx, db_execute, get_db, is_postgres_conn
from .utils import atomic_move_no_overwrite, resolve_safe_storage_path

logger = logging.getLogger("bedrockvault.storage")

_R2_CLIENT_LOCK = threading.Lock()
_R2_CLIENT = None
_R2_CLIENT_SIG: Optional[tuple[str, str, str, str, str]] = None

_DELETE_WORKER_LOCK = threading.Lock()
_DELETE_WORKER_THREAD: Optional[threading.Thread] = None
_DELETE_WORKER_STOP = threading.Event()

R2_DELETE_BASE_BACKOFF_SECONDS = 15
R2_DELETE_MAX_BACKOFF_SECONDS = 3600
R2_DELETE_LEASE_SECONDS = 60


def _r2_env_tuple() -> tuple[str, str, str, str, str]:
    return (
        (cfg.R2_ENDPOINT_URL or "").strip(),
        (cfg.R2_BUCKET_NAME or "").strip(),
        (cfg.R2_ACCESS_KEY_ID or "").strip(),
        (cfg.R2_SECRET_ACCESS_KEY or "").strip(),
        (cfg.R2_REGION or "auto").strip() or "auto",
    )


def validate_r2_runtime_config(require_in_production: bool = False) -> bool:
    """Validate R2 configuration. Returns True if R2 is enabled, False for local disk fallback."""
    endpoint, bucket, access_key, secret_key, _region = _r2_env_tuple()
    values = {
        "R2_ENDPOINT_URL": endpoint,
        "R2_BUCKET_NAME": bucket,
        "R2_ACCESS_KEY_ID": access_key,
        "R2_SECRET_ACCESS_KEY": secret_key,
    }
    set_count = sum(1 for v in values.values() if v)
    if set_count == 0:
        if require_in_production or cfg.IS_PRODUCTION:
            raise RuntimeError(
                "Production ortamında Cloudflare R2 yapılandırması zorunludur; "
                "R2_ENDPOINT_URL, R2_BUCKET_NAME, R2_ACCESS_KEY_ID ve R2_SECRET_ACCESS_KEY ayarlanmalıdır."
            )
        return False

    if set_count < len(values):
        missing = [k for k, v in values.items() if not v]
        raise RuntimeError(
            f"Eksik Cloudflare R2 yapılandırması: {', '.join(missing)} ayarlanmalıdır."
        )

    if not endpoint.startswith(("https://", "http://")):
        raise RuntimeError("R2_ENDPOINT_URL geçerli bir http(s):// adresi olmalıdır.")

    return True


def is_r2_enabled() -> bool:
    return validate_r2_runtime_config(require_in_production=False)


def _create_s3_client(endpoint: str, access_key: str, secret_key: str, region: str):
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
        config=Config(signature_version="s3v4"),
    )


def get_r2_client():
    global _R2_CLIENT, _R2_CLIENT_SIG
    endpoint, bucket, access_key, secret_key, region = _r2_env_tuple()
    sig = (endpoint, bucket, access_key, secret_key, region)
    with _R2_CLIENT_LOCK:
        if _R2_CLIENT is None or _R2_CLIENT_SIG != sig:
            _R2_CLIENT = _create_s3_client(endpoint, access_key, secret_key, region)
            _R2_CLIENT_SIG = sig
        return _R2_CLIENT


def reset_r2_client_cache() -> None:
    global _R2_CLIENT, _R2_CLIENT_SIG
    with _R2_CLIENT_LOCK:
        _R2_CLIENT = None
        _R2_CLIENT_SIG = None


def build_object_key(prefix: str, filename: str) -> str:
    clean_name = Path((filename or "").replace("\x00", "").replace("\\", "/")).name
    if not clean_name or clean_name in (".", ".."):
        raise HTTPException(status_code=400, detail="Geçersiz dosya adı.")
    clean_prefix = prefix.strip("/")
    return f"{clean_prefix}/{clean_name}" if clean_prefix else clean_name


def _is_not_found_error(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        err = resp.get("Error", {}) if isinstance(resp.get("Error"), dict) else {}
        code = str(err.get("Code", ""))
        meta = resp.get("ResponseMetadata", {}) if isinstance(resp.get("ResponseMetadata"), dict) else {}
        status_code = meta.get("HTTPStatusCode")
        if code in ("NoSuchKey", "404", "NotFound") or status_code == 404:
            return True
    return False


def _sanitize_r2_error(exc: Exception) -> str:
    """Return a secret-free error summary suitable for DB storage and logs."""
    resp = getattr(exc, "response", None)
    if isinstance(resp, dict):
        err = resp.get("Error", {}) if isinstance(resp.get("Error"), dict) else {}
        code = str(err.get("Code", "")).strip()
        if code:
            return f"{type(exc).__name__}:{code}"[:120]
    return type(exc).__name__[:120]


def store_validated_file(
    src_path: Path,
    local_dir: Path,
    prefix: str,
    unique_name: str,
    content_type: str = "application/octet-stream",
) -> None:
    """Persist an already-validated temporary file to R2 (streaming from disk) or local disk."""
    if is_r2_enabled():
        client = get_r2_client()
        key = build_object_key(prefix, unique_name)
        try:
            client.upload_file(
                str(src_path),
                cfg.R2_BUCKET_NAME,
                key,
                ExtraArgs={"ContentType": content_type},
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("R2 upload failed for key=%s error=%s", key, _sanitize_r2_error(exc))
            raise HTTPException(
                status_code=503,
                detail="Depolama servisine dosya yüklenemedi. Lütfen tekrar deneyin.",
            )
        return

    dest_path = (local_dir / unique_name).resolve()
    if dest_path.parent != local_dir.resolve():
        raise HTTPException(status_code=400, detail="Geçersiz dosya yolu.")
    if dest_path.exists():
        raise HTTPException(status_code=500, detail="Dosya adı çakışması oluştu.")
    atomic_move_no_overwrite(src_path, dest_path)


def open_r2_stream(prefix: str, filename: str) -> tuple[Iterator[bytes], Optional[int], Optional[str]]:
    """Open a streaming response body from R2 without buffering the object in RAM."""
    client = get_r2_client()
    key = build_object_key(prefix, filename)
    try:
        obj = client.get_object(Bucket=cfg.R2_BUCKET_NAME, Key=key)
    except HTTPException:
        raise
    except Exception as exc:
        if _is_not_found_error(exc):
            raise HTTPException(status_code=404, detail="Dosya depolama alanında bulunamadı.")
        logger.error("R2 get_object failed for key=%s error=%s", key, _sanitize_r2_error(exc))
        raise HTTPException(
            status_code=503,
            detail="Depolama servisine şu anda erişilemiyor.",
        )

    body = obj["Body"]
    content_length = obj.get("ContentLength")
    content_type = obj.get("ContentType")

    def _iter_chunks() -> Iterator[bytes]:
        try:
            for chunk in body.iter_chunks(chunk_size=cfg.UPLOAD_CHUNK_SIZE):
                if chunk:
                    yield chunk
        finally:
            close_fn = getattr(body, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    return _iter_chunks(), int(content_length) if content_length is not None else None, content_type


def _delete_r2_key_once(object_key: str) -> tuple[bool, str]:
    """Attempt a single idempotent R2 delete, catching client creation and S3 errors safely."""
    try:
        client = get_r2_client()
        client.delete_object(Bucket=cfg.R2_BUCKET_NAME, Key=object_key)
        return True, ""
    except Exception as exc:
        if _is_not_found_error(exc):
            return True, ""
        safe_err = _sanitize_r2_error(exc)
        logger.warning("R2 delete_object failed for key=%s error=%s", object_key, safe_err)
        return False, safe_err


def delete_stored_object(local_dir: Path, prefix: str, filename: Optional[str]) -> bool:
    """Delete a stored object from R2 or local disk. Returns True if deleted/absent, False on failure."""
    if not filename:
        return True
    try:
        r2_active = is_r2_enabled()
    except Exception as exc:
        logger.warning("R2 config check failed during delete error=%s", _sanitize_r2_error(exc))
        return False

    if r2_active:
        try:
            key = build_object_key(prefix, filename)
        except Exception as exc:
            logger.warning("Invalid object key during delete error=%s", _sanitize_r2_error(exc))
            return False
        ok, _ = _delete_r2_key_once(key)
        return ok

    p = resolve_safe_storage_path(local_dir, filename)
    if p and p.exists() and p.is_file():
        try:
            p.unlink()
        except Exception:
            return False
    return True


def compute_retry_delay(attempts: int) -> int:
    exp = max(0, attempts - 1)
    return min(R2_DELETE_MAX_BACKOFF_SECONDS, R2_DELETE_BASE_BACKOFF_SECONDS * (2 ** min(exp, 10)))


def _now_ts() -> int:
    return int(time.time())


def enqueue_r2_delete(conn, object_key: str, now: Optional[int] = None) -> None:
    """Enqueue an R2 object key for deletion inside the caller's active DB transaction."""
    ts = _now_ts() if now is None else int(now)
    db_execute(
        conn,
        """
        INSERT INTO r2_delete_queue (object_key, attempts, next_attempt_at, lease_until, lease_token, last_error, created_at, updated_at)
        VALUES (?, 0, ?, 0, '', '', ?, ?)
        ON CONFLICT(object_key) DO NOTHING
        """,
        (object_key, ts, ts, ts),
    )


def _claim_r2_delete_tasks(
    batch_size: int = 20,
    lease_seconds: int = R2_DELETE_LEASE_SECONDS,
    now: Optional[int] = None,
) -> list[tuple[int, str, int, str, int]]:
    """Atomically claim due tasks with unique per-claim lease tokens."""
    claim_ts = _now_ts() if now is None else int(now)
    claimed: list[tuple[int, str, int, str, int]] = []
    with get_db() as conn:
        begin_write_tx(conn)
        rows = db_execute(
            conn,
            """
            SELECT id, object_key, attempts
            FROM r2_delete_queue
            WHERE next_attempt_at <= ? AND lease_until <= ?
            ORDER BY next_attempt_at ASC, id ASC
            LIMIT ?
            """,
            (claim_ts, claim_ts, batch_size),
            pg_sql="""
            SELECT id, object_key, attempts
            FROM r2_delete_queue
            WHERE next_attempt_at <= %s AND lease_until <= %s
            ORDER BY next_attempt_at ASC, id ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
            """,
        ).fetchall()
        for row in rows:
            lease_token = secrets.token_hex(16)
            cur = db_execute(
                conn,
                """
                UPDATE r2_delete_queue
                SET lease_until = ?, lease_token = ?, updated_at = ?
                WHERE id = ? AND lease_until <= ?
                """,
                (claim_ts + lease_seconds, lease_token, claim_ts, row["id"], claim_ts),
            )
            if cur.rowcount == 1:
                claimed.append(
                    (int(row["id"]), str(row["object_key"]), int(row["attempts"]), lease_token, claim_ts)
                )
    return claimed


def _commit_r2_delete_results(
    deleted_items: list[tuple[int, str]],
    retry_items: list[tuple[int, str, int, int, str, int]],
) -> tuple[int, int]:
    """Persist task results only if the worker still owns the matching lease_token."""
    deleted_count = 0
    retried_count = 0
    with get_db() as conn:
        begin_write_tx(conn)
        for row_id, lease_token in deleted_items:
            cur = db_execute(
                conn,
                "DELETE FROM r2_delete_queue WHERE id = ? AND lease_token = ?",
                (row_id, lease_token),
            )
            deleted_count += cur.rowcount
        for row_id, lease_token, new_attempts, next_ts, safe_err, done_ts in retry_items:
            cur = db_execute(
                conn,
                """
                UPDATE r2_delete_queue
                SET attempts = ?, next_attempt_at = ?, lease_until = 0, lease_token = '', last_error = ?, updated_at = ?
                WHERE id = ? AND lease_token = ?
                """,
                (new_attempts, next_ts, safe_err, done_ts, row_id, lease_token),
            )
            retried_count += cur.rowcount
    return deleted_count, retried_count


def process_r2_delete_queue_batch(
    batch_size: int = 20,
    lease_seconds: int = R2_DELETE_LEASE_SECONDS,
    now: Optional[int] = None,
) -> dict:
    """Atomically claim due R2 delete tasks, execute deletes outside the DB lock, and update state."""
    if not is_r2_enabled():
        return {"claimed": 0, "deleted": 0, "retried": 0}

    claimed = _claim_r2_delete_tasks(batch_size=batch_size, lease_seconds=lease_seconds, now=now)
    if not claimed:
        return {"claimed": 0, "deleted": 0, "retried": 0}

    deleted_items: list[tuple[int, str]] = []
    retry_items: list[tuple[int, str, int, int, str, int]] = []

    for row_id, object_key, prev_attempts, lease_token, claim_ts in claimed:
        ok, safe_err = _delete_r2_key_once(object_key)
        if ok:
            deleted_items.append((row_id, lease_token))
        else:
            done_ts = _now_ts() if now is None else int(now)
            effective_done_ts = max(claim_ts, done_ts)
            new_attempts = prev_attempts + 1
            next_ts = effective_done_ts + compute_retry_delay(new_attempts)
            retry_items.append((row_id, lease_token, new_attempts, next_ts, safe_err, effective_done_ts))

    deleted_count, retried_count = _commit_r2_delete_results(deleted_items, retry_items)
    return {"claimed": len(claimed), "deleted": deleted_count, "retried": retried_count}


def _r2_delete_worker_loop(poll_interval: float) -> None:
    while not _DELETE_WORKER_STOP.is_set():
        try:
            if is_r2_enabled():
                process_r2_delete_queue_batch()
        except Exception as exc:
            logger.warning("R2 delete worker cycle error=%s", _sanitize_r2_error(exc))
        _DELETE_WORKER_STOP.wait(poll_interval)


def start_r2_delete_worker(poll_interval: float = 5.0) -> None:
    global _DELETE_WORKER_THREAD
    with _DELETE_WORKER_LOCK:
        if _DELETE_WORKER_THREAD is not None and _DELETE_WORKER_THREAD.is_alive():
            return
        _DELETE_WORKER_STOP.clear()
        _DELETE_WORKER_THREAD = threading.Thread(
            target=_r2_delete_worker_loop,
            args=(poll_interval,),
            name="r2-delete-outbox-worker",
            daemon=True,
        )
        _DELETE_WORKER_THREAD.start()


def stop_r2_delete_worker(timeout: float = 5.0) -> None:
    global _DELETE_WORKER_THREAD
    with _DELETE_WORKER_LOCK:
        thread = _DELETE_WORKER_THREAD
        _DELETE_WORKER_STOP.set()
        _DELETE_WORKER_THREAD = None
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)

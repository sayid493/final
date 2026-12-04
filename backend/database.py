import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional, Sequence
from urllib.parse import parse_qs, urlsplit

from . import config as cfg

_INITIAL_DB_PATH = cfg.DB_PATH
_INITIAL_CATEGORIES_ORIG = cfg.INITIAL_CATEGORIES
_INITIAL_ADMIN_USERNAME = cfg.ADMIN_USERNAME
_INITIAL_ADMIN_EMAIL = cfg.ADMIN_EMAIL
_INITIAL_ADMIN_PASSWORD = cfg.ADMIN_PASSWORD

DB_PATH = cfg.DB_PATH
INITIAL_CATEGORIES = cfg.INITIAL_CATEGORIES
ADMIN_USERNAME = cfg.ADMIN_USERNAME
ADMIN_EMAIL = cfg.ADMIN_EMAIL
ADMIN_PASSWORD = cfg.ADMIN_PASSWORD


def _hash_password_inline(password: str) -> str:
    import hashlib
    import secrets

    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


_PG_POOL_LOCK = threading.Lock()
_PG_POOL: Any = None
_PG_POOL_SIG: Optional[tuple[str, int, int, int]] = None


def is_postgres_enabled() -> bool:
    return bool((cfg.DATABASE_URL or "").strip())


def is_postgres_conn(conn: Any) -> bool:
    return getattr(conn, "dialect", "sqlite") == "postgres"


def adapt_placeholders(sql: str) -> str:
    """Convert SQLite '?' placeholders to PostgreSQL '%s' outside string literals and comments."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line_comment:
            out.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue

        if in_block_comment:
            out.append(ch)
            if ch == "*" and nxt == "/":
                out.append("/")
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue

        if in_single:
            out.append(ch)
            if ch == "'" and nxt == "'":
                out.append("'")
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue

        if in_double:
            out.append(ch)
            if ch == '"' and nxt == '"':
                out.append('"')
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "-" and nxt == "-":
            out.append("--")
            in_line_comment = True
            i += 2
            continue

        if ch == "/" and nxt == "*":
            out.append("/*")
            in_block_comment = True
            i += 2
            continue

        if ch == "'":
            out.append(ch)
            in_single = True
            i += 1
            continue

        if ch == '"':
            out.append(ch)
            in_double = True
            i += 1
            continue

        if ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
        i += 1

    return "".join(out)


def db_execute(
    conn: Any,
    sqlite_sql: str,
    params: Sequence[Any] = (),
    *,
    pg_sql: Optional[str] = None,
):
    if is_postgres_conn(conn):
        target_sql = pg_sql if pg_sql is not None else adapt_placeholders(sqlite_sql)
        return conn.execute(target_sql, params)
    return conn.execute(sqlite_sql, params)


def insert_returning_id(
    conn: Any,
    sqlite_sql: str,
    params: Sequence[Any] = (),
    *,
    pg_sql: Optional[str] = None,
) -> int:
    if is_postgres_conn(conn):
        target_sql = pg_sql if pg_sql is not None else f"{adapt_placeholders(sqlite_sql).rstrip().rstrip(';')} RETURNING id"
        row = conn.execute(target_sql, params).fetchone()
        return int(row["id"])
    cur = conn.execute(sqlite_sql, params)
    return int(cur.lastrowid)


def begin_write_tx(conn: Any) -> None:
    if not is_postgres_conn(conn):
        conn.execute("BEGIN IMMEDIATE;")


def utc_now_sql(conn: Any) -> str:
    if is_postgres_conn(conn):
        return "to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')"
    return "datetime('now')"


class PGConnectionWrapper:
    """Thin wrapper around a psycopg 3 connection exposing a consistent DB interface."""

    dialect = "postgres"

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def execute(self, sql: str, params: Sequence[Any] = ()):
        return self._conn.execute(sql, params)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        """No-op: pooled connection lifecycle is managed by get_db() and ConnectionPool."""
        return None


def _build_pg_conn_kwargs(database_url: str) -> dict[str, Any]:
    parsed = urlsplit(database_url)
    query = parse_qs(parsed.query)
    kwargs: dict[str, Any] = {}
    if "sslmode" not in query:
        kwargs["sslmode"] = "require"
    if "connect_timeout" not in query:
        kwargs["connect_timeout"] = int(cfg.DB_CONNECT_TIMEOUT)
    return kwargs


def init_db_pool() -> None:
    global _PG_POOL, _PG_POOL_SIG
    if not is_postgres_enabled():
        return

    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    db_url = cfg.DATABASE_URL.strip()
    min_size = int(cfg.DB_POOL_MIN_SIZE)
    max_size = int(cfg.DB_POOL_MAX_SIZE)
    timeout = int(cfg.DB_CONNECT_TIMEOUT)
    sig = (db_url, min_size, max_size, timeout)

    with _PG_POOL_LOCK:
        if _PG_POOL is not None and _PG_POOL_SIG == sig:
            return
        if _PG_POOL is not None:
            try:
                _PG_POOL.close()
            except Exception:
                pass
            _PG_POOL = None
            _PG_POOL_SIG = None

        conn_kwargs = _build_pg_conn_kwargs(db_url)
        conn_kwargs["row_factory"] = dict_row
        pool = ConnectionPool(
            conninfo=db_url,
            min_size=min_size,
            max_size=max_size,
            timeout=float(timeout),
            check=ConnectionPool.check_connection,
            kwargs=conn_kwargs,
            open=True,
        )
        _PG_POOL = pool
        _PG_POOL_SIG = sig


def close_db_pool() -> None:
    global _PG_POOL, _PG_POOL_SIG
    with _PG_POOL_LOCK:
        pool = _PG_POOL
        _PG_POOL = None
        _PG_POOL_SIG = None
    if pool is not None:
        try:
            pool.close()
        except Exception:
            pass


def _get_pg_pool():
    init_db_pool()
    with _PG_POOL_LOCK:
        return _PG_POOL


@contextmanager
def get_db() -> Iterator[Any]:
    if is_postgres_enabled():
        pool = _get_pg_pool()
        with pool.connection() as raw_conn:
            wrapped = PGConnectionWrapper(raw_conn)
            try:
                yield wrapped
                raw_conn.commit()
            except Exception:
                raw_conn.rollback()
                raise
        return

    db_path = DB_PATH if DB_PATH != _INITIAL_DB_PATH else cfg.DB_PATH
    conn = sqlite3.connect(str(db_path), timeout=10.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


_PG_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        username TEXT NOT NULL,
        email TEXT NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('user', 'admin')),
        is_active INTEGER NOT NULL DEFAULT 1,
        token_version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_lower ON users (LOWER(username))",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower ON users (LOWER(email))",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_single_admin ON users(role) WHERE role = 'admin'",
    """
    CREATE TABLE IF NOT EXISTS categories (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        name TEXT NOT NULL,
        slug TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL DEFAULT '',
        image_filename TEXT DEFAULT NULL,
        created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_categories_name_lower ON categories (LOWER(name))",
    """
    CREATE TABLE IF NOT EXISTS mods (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        title TEXT NOT NULL,
        slug TEXT NOT NULL UNIQUE,
        short_description TEXT NOT NULL DEFAULT '',
        detailed_description TEXT NOT NULL DEFAULT '',
        features TEXT NOT NULL DEFAULT '[]',
        install_instructions TEXT NOT NULL DEFAULT '',
        category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
        cover_image TEXT DEFAULT NULL,
        thumbnail_image TEXT DEFAULT NULL,
        youtube_url TEXT DEFAULT NULL,
        youtube_id TEXT DEFAULT NULL,
        mod_filename TEXT DEFAULT NULL,
        mod_original_filename TEXT DEFAULT NULL,
        mod_file_size BIGINT NOT NULL DEFAULT 0,
        mod_file_ext TEXT DEFAULT NULL,
        download_count INTEGER NOT NULL DEFAULT 0,
        is_featured INTEGER NOT NULL DEFAULT 0,
        is_popular INTEGER NOT NULL DEFAULT 0,
        is_new INTEGER NOT NULL DEFAULT 1,
        is_published INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS')),
        updated_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mods_category ON mods(category_id)",
    "CREATE INDEX IF NOT EXISTS idx_mods_published ON mods(is_published)",
    """
    CREATE TABLE IF NOT EXISTS mod_versions (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
        version TEXT NOT NULL,
        UNIQUE(mod_id, version)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mod_versions_version ON mod_versions(version)",
    """
    CREATE TABLE IF NOT EXISTS mod_images (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
        image_filename TEXT NOT NULL,
        caption TEXT NOT NULL DEFAULT '',
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT (to_char(NOW() AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS auth_rate_limits (
        bucket_key TEXT PRIMARY KEY,
        fail_count INTEGER NOT NULL DEFAULT 0,
        window_start BIGINT NOT NULL,
        blocked_until BIGINT NOT NULL DEFAULT 0,
        updated_at BIGINT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_auth_rate_limits_cleanup ON auth_rate_limits(blocked_until, window_start)",
    """
    CREATE TABLE IF NOT EXISTS auth_rate_limit_meta (
        meta_key TEXT PRIMARY KEY,
        meta_value BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS r2_delete_queue (
        id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        object_key TEXT NOT NULL UNIQUE,
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at BIGINT NOT NULL DEFAULT 0,
        lease_until BIGINT NOT NULL DEFAULT 0,
        lease_token TEXT NOT NULL DEFAULT '',
        last_error TEXT NOT NULL DEFAULT '',
        created_at BIGINT NOT NULL,
        updated_at BIGINT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_r2_delete_queue_due ON r2_delete_queue(next_attempt_at, lease_until)",
)


def _seed_initial_data(conn: Any) -> None:
    categories_list = INITIAL_CATEGORIES if INITIAL_CATEGORIES is not _INITIAL_CATEGORIES_ORIG else cfg.INITIAL_CATEGORIES
    admin_user = ADMIN_USERNAME if ADMIN_USERNAME != _INITIAL_ADMIN_USERNAME else cfg.ADMIN_USERNAME
    admin_email = ADMIN_EMAIL if ADMIN_EMAIL != _INITIAL_ADMIN_EMAIL else cfg.ADMIN_EMAIL
    admin_pw = ADMIN_PASSWORD if ADMIN_PASSWORD != _INITIAL_ADMIN_PASSWORD else cfg.ADMIN_PASSWORD

    cat_count = db_execute(conn, "SELECT COUNT(*) AS cnt FROM categories").fetchone()["cnt"]
    if cat_count == 0:
        for cat in categories_list:
            db_execute(
                conn,
                "INSERT INTO categories (name, slug, description) VALUES (?, ?, ?)",
                (cat["name"], cat["slug"], cat["description"]),
            )

    existing_admin = db_execute(
        conn,
        "SELECT id FROM users WHERE role = 'admin' LIMIT 1",
    ).fetchone()
    if not existing_admin:
        if not (admin_user and admin_email and admin_pw):
            raise RuntimeError(
                "İlk admin hesabı için MCPE_ADMIN_USERNAME, MCPE_ADMIN_EMAIL ve "
                "MCPE_ADMIN_PASSWORD ortam değişkenleri ayarlanmalıdır."
            )
        if len(admin_pw) < 16:
            raise RuntimeError("MCPE_ADMIN_PASSWORD en az 16 karakter olmalıdır.")
        db_execute(
            conn,
            """
            INSERT INTO users (username, email, password_hash, role, is_active)
            VALUES (?, ?, ?, 'admin', 1)
            """,
            (admin_user, admin_email, _hash_password_inline(admin_pw)),
        )


def _init_postgres_db() -> None:
    init_db_pool()
    with get_db() as conn:
        for stmt in _PG_SCHEMA_STATEMENTS:
            conn.execute(stmt)

        user_cols = {
            r["column_name"]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s",
                ("users",),
            ).fetchall()
        }
        if "token_version" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")

        queue_cols = {
            r["column_name"]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = %s",
                ("r2_delete_queue",),
            ).fetchall()
        }
        if "lease_token" not in queue_cols:
            conn.execute("ALTER TABLE r2_delete_queue ADD COLUMN lease_token TEXT NOT NULL DEFAULT ''")

        _seed_initial_data(conn)


def _init_sqlite_db() -> None:
    with get_db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('user', 'admin')),
                is_active INTEGER NOT NULL DEFAULT 1,
                token_version INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                slug TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                image_filename TEXT DEFAULT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS mods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                slug TEXT NOT NULL UNIQUE,
                short_description TEXT NOT NULL DEFAULT '',
                detailed_description TEXT NOT NULL DEFAULT '',
                features TEXT NOT NULL DEFAULT '[]',
                install_instructions TEXT NOT NULL DEFAULT '',
                category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
                cover_image TEXT DEFAULT NULL,
                thumbnail_image TEXT DEFAULT NULL,
                youtube_url TEXT DEFAULT NULL,
                youtube_id TEXT DEFAULT NULL,
                mod_filename TEXT DEFAULT NULL,
                mod_original_filename TEXT DEFAULT NULL,
                mod_file_size INTEGER NOT NULL DEFAULT 0,
                mod_file_ext TEXT DEFAULT NULL,
                download_count INTEGER NOT NULL DEFAULT 0,
                is_featured INTEGER NOT NULL DEFAULT 0,
                is_popular INTEGER NOT NULL DEFAULT 0,
                is_new INTEGER NOT NULL DEFAULT 1,
                is_published INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE TABLE IF NOT EXISTS mod_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
                version TEXT NOT NULL,
                UNIQUE(mod_id, version)
            );

            CREATE TABLE IF NOT EXISTS mod_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mod_id INTEGER NOT NULL REFERENCES mods(id) ON DELETE CASCADE,
                image_filename TEXT NOT NULL,
                caption TEXT NOT NULL DEFAULT '',
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            );

            CREATE INDEX IF NOT EXISTS idx_mods_slug ON mods(slug);
            CREATE INDEX IF NOT EXISTS idx_mods_category ON mods(category_id);
            CREATE INDEX IF NOT EXISTS idx_mods_published ON mods(is_published);
            CREATE INDEX IF NOT EXISTS idx_mod_versions_version ON mod_versions(version);

            -- Permit at most one admin account in the database.
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_single_admin
            ON users(role)
            WHERE role = 'admin';

            CREATE TABLE IF NOT EXISTS auth_rate_limits (
                bucket_key TEXT PRIMARY KEY,
                fail_count INTEGER NOT NULL DEFAULT 0,
                window_start INTEGER NOT NULL,
                blocked_until INTEGER NOT NULL DEFAULT 0,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_auth_rate_limits_cleanup
            ON auth_rate_limits(blocked_until, window_start);

            CREATE TABLE IF NOT EXISTS auth_rate_limit_meta (
                meta_key TEXT PRIMARY KEY,
                meta_value INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS r2_delete_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                object_key TEXT NOT NULL UNIQUE,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at INTEGER NOT NULL DEFAULT 0,
                lease_until INTEGER NOT NULL DEFAULT 0,
                lease_token TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_r2_delete_queue_due
            ON r2_delete_queue(next_attempt_at, lease_until);
            """
        )

        # Backward-compatible migration for existing databases lacking token_version
        user_cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "token_version" not in user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 1")

        # Backward-compatible migration for existing r2_delete_queue lacking lease_token
        queue_cols = {r[1] for r in conn.execute("PRAGMA table_info(r2_delete_queue)").fetchall()}
        if "lease_token" not in queue_cols:
            conn.execute("ALTER TABLE r2_delete_queue ADD COLUMN lease_token TEXT NOT NULL DEFAULT ''")

        _seed_initial_data(conn)


def init_db() -> None:
    if is_postgres_enabled():
        _init_postgres_db()
    else:
        _init_sqlite_db()
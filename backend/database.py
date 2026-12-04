import sqlite3
from contextlib import contextmanager
from typing import Iterator
from .config import DB_PATH, INITIAL_CATEGORIES, ADMIN_USERNAME, ADMIN_EMAIL, ADMIN_PASSWORD


def _hash_password_inline(password: str) -> str:
    import hashlib
    import secrets

    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0, check_same_thread=False)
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


def init_db() -> None:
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

        # Seed initial categories if table is empty
        cat_count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        if cat_count == 0:
            for cat in INITIAL_CATEGORIES:
                conn.execute(
                    "INSERT INTO categories (name, slug, description) VALUES (?, ?, ?)",
                    (cat["name"], cat["slug"], cat["description"]),
                )

        # Ensure the single admin account exists
        existing_admin = conn.execute(
            "SELECT id FROM users WHERE role = 'admin' LIMIT 1"
        ).fetchone()
        if not existing_admin:
            if not (ADMIN_USERNAME and ADMIN_EMAIL and ADMIN_PASSWORD):
                raise RuntimeError(
                    "İlk admin hesabı için MCPE_ADMIN_USERNAME, MCPE_ADMIN_EMAIL ve "
                    "MCPE_ADMIN_PASSWORD ortam değişkenleri ayarlanmalıdır."
                )
            if len(ADMIN_PASSWORD) < 16:
                raise RuntimeError("MCPE_ADMIN_PASSWORD en az 16 karakter olmalıdır.")
            conn.execute(
                """
                INSERT INTO users (username, email, password_hash, role, is_active)
                VALUES (?, ?, ?, 'admin', 1)
                """,
                (ADMIN_USERNAME, ADMIN_EMAIL, _hash_password_inline(ADMIN_PASSWORD)),
            )
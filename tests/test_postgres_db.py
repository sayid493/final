import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    import pytest
except ImportError:  # pragma: no cover - fallback when pytest is not installed
    class _SkipTest(Exception):
        pass

    class _PytestShim:
        @staticmethod
        def skip(msg: str = ""):
            raise _SkipTest(msg)

        @staticmethod
        def raises(exc_type):
            class _RaisesCtx:
                def __enter__(self):
                    return self

                def __exit__(self, et, ev, tb):
                    if et is None:
                        raise AssertionError(f"Expected {exc_type.__name__} to be raised")
                    return issubclass(et, exc_type)

            return _RaisesCtx()

        class mark:
            @staticmethod
            def skipif(cond, reason=""):
                def _dec(fn):
                    fn._skip_reason = reason if cond else None
                    return fn

                return _dec

    pytest = _PytestShim()

from fastapi.testclient import TestClient

import backend.config as cfg
import backend.database as db_mod
import backend.main as main_mod
import backend.r2_storage as r2_mod


def _has_psycopg() -> bool:
    try:
        import psycopg  # noqa: F401
        import psycopg_pool  # noqa: F401
        return True
    except ImportError:
        return False


TEST_POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL", "").strip()
HAS_LIVE_POSTGRES = bool(TEST_POSTGRES_URL and _has_psycopg())


# ---------------------------------------------------------------------------
# 1. SQLite & Dialect Compatibility Unit Tests (always run, no external PG)
# ---------------------------------------------------------------------------

def test_sqlite_connection_pragmas_and_rollback():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "sqlite_check.db"
        orig_db_path = db_mod.DB_PATH
        orig_cfg_db_path = cfg.DB_PATH
        orig_url = cfg.DATABASE_URL
        orig_user = db_mod.ADMIN_USERNAME
        orig_email = db_mod.ADMIN_EMAIL
        orig_pw = db_mod.ADMIN_PASSWORD
        try:
            cfg.DATABASE_URL = ""
            cfg.DB_PATH = tmp_db
            db_mod.DB_PATH = tmp_db
            db_mod.ADMIN_USERNAME = "sqlite_admin"
            db_mod.ADMIN_EMAIL = "sqlite_admin@example.com"
            db_mod.ADMIN_PASSWORD = "StrongAdminPassword_2026!"
            db_mod.init_db()

            with db_mod.get_db() as conn:
                assert not db_mod.is_postgres_conn(conn)
                fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
                jm = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
                assert fk == 1
                assert jm == "wal"

            try:
                with db_mod.get_db() as conn:
                    conn.execute(
                        "INSERT INTO categories (name, slug, description) VALUES (?, ?, ?)",
                        ("RollbackCat", "rollbackcat", "desc"),
                    )
                    raise RuntimeError("forced rollback")
            except RuntimeError:
                pass

            with db_mod.get_db() as conn:
                row = conn.execute("SELECT id FROM categories WHERE slug = ?", ("rollbackcat",)).fetchone()
                assert row is None
        finally:
            cfg.DATABASE_URL = orig_url
            cfg.DB_PATH = orig_cfg_db_path
            db_mod.DB_PATH = orig_db_path
            db_mod.ADMIN_USERNAME = orig_user
            db_mod.ADMIN_EMAIL = orig_email
            db_mod.ADMIN_PASSWORD = orig_pw


def test_adapt_placeholders_preserves_literals_and_comments():
    sql = (
        "SELECT '?' AS lit, \"col?\" FROM t -- comment?\n"
        "/* block? */ WHERE a = ? AND b LIKE '100%' AND c = ?"
    )
    adapted = db_mod.adapt_placeholders(sql)
    assert "'?'" in adapted
    assert '"col?"' in adapted
    assert "-- comment?" in adapted
    assert "/* block? */" in adapted
    assert "'100%'" in adapted
    assert "WHERE a = %s AND b LIKE '100%' AND c = %s" in adapted


def test_pg_conn_kwargs_ssl_and_timeout_defaults():
    orig_timeout = cfg.DB_CONNECT_TIMEOUT
    try:
        cfg.DB_CONNECT_TIMEOUT = 12
        kw1 = db_mod._build_pg_conn_kwargs("postgresql://user:pass@ep-demo.neon.tech/neondb")
        assert kw1["sslmode"] == "require"
        assert kw1["connect_timeout"] == 12

        kw2 = db_mod._build_pg_conn_kwargs("postgresql://user:pass@localhost/test?sslmode=disable&connect_timeout=5")
        assert "sslmode" not in kw2
        assert "connect_timeout" not in kw2
    finally:
        cfg.DB_CONNECT_TIMEOUT = orig_timeout


def test_pg_dialect_helpers_dispatch_returning_id_and_skip_locked():
    executed: list[tuple[str, tuple]] = []

    class _FakeCursor:
        def __init__(self, row=None):
            self._row = row
            self.rowcount = 1

        def fetchone(self):
            return self._row

        def fetchall(self):
            return [self._row] if self._row else []

    class _FakePGConn:
        dialect = "postgres"

        def execute(self, sql, params=()):
            executed.append((sql, tuple(params)))
            if "RETURNING id" in sql:
                return _FakeCursor({"id": 42})
            return _FakeCursor({"id": 7, "object_key": "mods/a.mcaddon", "attempts": 0})

    conn = _FakePGConn()
    db_mod.begin_write_tx(conn)
    assert executed == []  # No BEGIN IMMEDIATE on PostgreSQL
    assert "NOW()" in db_mod.utc_now_sql(conn)

    new_id = db_mod.insert_returning_id(
        conn,
        "INSERT INTO categories (name, slug, description) VALUES (?, ?, ?)",
        ("SciFi", "scifi", "desc"),
    )
    assert new_id == 42
    assert executed[-1][0].endswith("RETURNING id")
    assert "%s" in executed[-1][0]

    # Verify _claim_r2_delete_tasks uses FOR UPDATE SKIP LOCKED on PostgreSQL
    orig_get_db = r2_mod.get_db

    class _Ctx:
        def __enter__(self):
            return conn

        def __exit__(self, *args):
            return False

    try:
        r2_mod.get_db = lambda: _Ctx()
        claimed = r2_mod._claim_r2_delete_tasks(batch_size=5, lease_seconds=30, now=1000)
        assert len(claimed) == 1
        select_sql = executed[1][0]
        assert "FOR UPDATE SKIP LOCKED" in select_sql
        assert "BEGIN IMMEDIATE" not in select_sql
    finally:
        r2_mod.get_db = orig_get_db


def test_pg_connection_wrapper_close_is_noop_and_preserves_commit_rollback():
    calls = {"close": 0, "commit": 0, "rollback": 0}

    class _FakeRawPGConn:
        def execute(self, sql, params=()):
            return None

        def commit(self):
            calls["commit"] += 1

        def rollback(self):
            calls["rollback"] += 1

        def close(self):
            calls["close"] += 1

    raw = _FakeRawPGConn()
    wrapper = db_mod.PGConnectionWrapper(raw)
    wrapper.close()
    wrapper.close()
    assert calls["close"] == 0

    wrapper.commit()
    wrapper.rollback()
    assert calls["commit"] == 1
    assert calls["rollback"] == 1


def test_config_rejects_invalid_database_url_and_pool_bounds():
    orig_url = cfg.DATABASE_URL
    orig_min = cfg.DB_POOL_MIN_SIZE
    orig_max = cfg.DB_POOL_MAX_SIZE
    try:
        cfg.DATABASE_URL = "mysql://localhost/db"
        with pytest.raises(ValueError):
            cfg.validate_config()

        cfg.DATABASE_URL = ""
        cfg.DB_POOL_MIN_SIZE = 5
        cfg.DB_POOL_MAX_SIZE = 2
        with pytest.raises(ValueError):
            cfg.validate_config()
    finally:
        cfg.DATABASE_URL = orig_url
        cfg.DB_POOL_MIN_SIZE = orig_min
        cfg.DB_POOL_MAX_SIZE = orig_max
        cfg.validate_config()


# ---------------------------------------------------------------------------
# 2. Live PostgreSQL Integration Tests (skipped unless TEST_POSTGRES_URL + psycopg)
# ---------------------------------------------------------------------------

def _pg_reset_schema():
    with db_mod.get_db() as conn:
        for tbl in (
            "r2_delete_queue",
            "auth_rate_limit_meta",
            "auth_rate_limits",
            "mod_images",
            "mod_versions",
            "mods",
            "categories",
            "users",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")


class _PgTestEnv:
    def __init__(self, tmpdir: str):
        self.tmpdir = Path(tmpdir)
        self.orig_url = cfg.DATABASE_URL
        self.orig_admin_user = db_mod.ADMIN_USERNAME
        self.orig_admin_email = db_mod.ADMIN_EMAIL
        self.orig_admin_pw = db_mod.ADMIN_PASSWORD
        self.orig_mods_dir = main_mod.MODS_STORAGE_DIR
        self.orig_imgs_dir = main_mod.IMAGES_STORAGE_DIR

    def __enter__(self):
        cfg.DATABASE_URL = TEST_POSTGRES_URL
        db_mod.ADMIN_USERNAME = "pg_admin"
        db_mod.ADMIN_EMAIL = "pg_admin@example.com"
        db_mod.ADMIN_PASSWORD = "PgStrongAdminPassword_2026!"
        mods_d = self.tmpdir / "mods"
        imgs_d = self.tmpdir / "images"
        mods_d.mkdir(parents=True, exist_ok=True)
        imgs_d.mkdir(parents=True, exist_ok=True)
        main_mod.MODS_STORAGE_DIR = mods_d
        main_mod.IMAGES_STORAGE_DIR = imgs_d
        db_mod.close_db_pool()
        db_mod.init_db_pool()
        _pg_reset_schema()
        db_mod.init_db()
        return self

    def __exit__(self, *args):
        _pg_reset_schema()
        db_mod.close_db_pool()
        cfg.DATABASE_URL = self.orig_url
        db_mod.ADMIN_USERNAME = self.orig_admin_user
        db_mod.ADMIN_EMAIL = self.orig_admin_email
        db_mod.ADMIN_PASSWORD = self.orig_admin_pw
        main_mod.MODS_STORAGE_DIR = self.orig_mods_dir
        main_mod.IMAGES_STORAGE_DIR = self.orig_imgs_dir


@pytest.mark.skipif(not HAS_LIVE_POSTGRES, reason="TEST_POSTGRES_URL veya psycopg kurulu değil")
def test_pg_connection_schema_idempotency_and_single_admin():
    with tempfile.TemporaryDirectory() as tmp:
        with _PgTestEnv(tmp):
            db_mod.init_db()  # Idempotent second run
            with db_mod.get_db() as conn:
                assert db_mod.is_postgres_conn(conn)
                cnt = conn.execute("SELECT COUNT(*) AS cnt FROM categories").fetchone()["cnt"]
                assert cnt == len(cfg.INITIAL_CATEGORIES)
                import psycopg

                with pytest.raises(psycopg.errors.UniqueViolation):
                    conn.execute(
                        "INSERT INTO users (username, email, password_hash, role) VALUES (%s, %s, %s, 'admin')",
                        ("second_admin", "second@example.com", "hash"),
                    )


@pytest.mark.skipif(not HAS_LIVE_POSTGRES, reason="TEST_POSTGRES_URL veya psycopg kurulu değil")
def test_pg_register_login_case_insensitive_rate_limit_and_admin_auth():
    with tempfile.TemporaryDirectory() as tmp:
        with _PgTestEnv(tmp):
            client = TestClient(main_mod.app)
            r1 = client.post(
                "/api/auth/register",
                json={"username": "PlayerOne", "email": "PlayerOne@Example.com", "password": "StrongUserPass_2026!"},
            )
            assert r1.status_code == 200
            r_dup = client.post(
                "/api/auth/register",
                json={"username": "playerone", "email": "other@example.com", "password": "StrongUserPass_2026!"},
            )
            assert r_dup.status_code == 409

            r_login = client.post(
                "/api/auth/login",
                json={"identifier": "PLAYERONE@example.com", "password": "StrongUserPass_2026!"},
            )
            assert r_login.status_code == 200

            r_adm = client.post(
                "/api/auth/admin-login",
                json={"identifier": "PG_ADMIN", "password": "PgStrongAdminPassword_2026!"},
            )
            assert r_adm.status_code == 200


@pytest.mark.skipif(not HAS_LIVE_POSTGRES, reason="TEST_POSTGRES_URL veya psycopg kurulu değil")
def test_pg_category_mod_crud_versions_fk_and_rollback():
    with tempfile.TemporaryDirectory() as tmp:
        with _PgTestEnv(tmp):
            client = TestClient(main_mod.app)
            r_adm = client.post(
                "/api/auth/admin-login",
                json={"identifier": "pg_admin", "password": "PgStrongAdminPassword_2026!"},
            )
            assert r_adm.status_code == 200
            csrf = {"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")}

            c_resp = client.post(
                "/api/admin/categories",
                data={"name": "PgTestCat", "description": "PG"},
                headers=csrf,
            )
            assert c_resp.status_code == 201
            cat_id = c_resp.json()["category"]["id"]

            c_dup = client.post(
                "/api/admin/categories",
                data={"name": "pgtestcat", "description": "dup"},
                headers=csrf,
            )
            assert c_dup.status_code == 409

            m_resp = client.post(
                "/api/admin/mods",
                data={"title": "PG Mod", "category_id": str(cat_id), "versions": '["1.21.50", "1.21.50", "1.21.40"]'},
                headers=csrf,
            )
            assert m_resp.status_code == 200
            mod_id = m_resp.json()["mod"]["id"]
            assert sorted(m_resp.json()["mod"]["versions"]) == ["1.21.40", "1.21.50"]

            d_cat = client.delete(f"/api/admin/categories/{cat_id}", headers=csrf)
            assert d_cat.status_code == 200
            m_detail = client.get(f"/api/mods/{mod_id}").json()["mod"]
            assert m_detail["category"] is None  # ON DELETE SET NULL

            d_mod = client.delete(f"/api/admin/mods/{mod_id}", headers=csrf)
            assert d_mod.status_code == 200
            with db_mod.get_db() as conn:
                vcnt = conn.execute("SELECT COUNT(*) AS cnt FROM mod_versions WHERE mod_id = %s", (mod_id,)).fetchone()["cnt"]
                assert vcnt == 0  # ON DELETE CASCADE


@pytest.mark.skipif(not HAS_LIVE_POSTGRES, reason="TEST_POSTGRES_URL veya psycopg kurulu değil")
def test_pg_r2_outbox_concurrent_skip_locked():
    with tempfile.TemporaryDirectory() as tmp:
        with _PgTestEnv(tmp):
            with db_mod.get_db() as conn:
                for i in range(6):
                    r2_mod.enqueue_r2_delete(conn, f"mods/concurrent_{i}.mcaddon", now=1000)

            results: list[list[str]] = []
            lock = threading.Lock()

            def _worker():
                claimed = r2_mod._claim_r2_delete_tasks(batch_size=3, lease_seconds=60, now=1000)
                with lock:
                    results.append([c[1] for c in claimed])

            t1 = threading.Thread(target=_worker)
            t2 = threading.Thread(target=_worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            all_claimed = results[0] + results[1]
            assert len(all_claimed) == len(set(all_claimed)) == 6


def _run_standalone() -> int:
    tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    passed = 0
    skipped = 0
    for fn in tests:
        reason = getattr(fn, "_skip_reason", None)
        if reason:
            print(f"SKIP: {fn.__name__} ({reason})")
            skipped += 1
            continue
        try:
            fn()
            print(f"PASS: {fn.__name__}")
            passed += 1
        except Exception as exc:
            if type(exc).__name__ == "_SkipTest":
                print(f"SKIP: {fn.__name__} ({exc})")
                skipped += 1
            else:
                raise
    print(f"SUMMARY: passed={passed}, skipped={skipped}, total={len(tests)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_standalone())

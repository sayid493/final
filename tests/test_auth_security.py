import base64
import hashlib
import hmac
import io
import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

try:
    import pytest  # type: ignore
except ModuleNotFoundError:  # pragma: no cover - fallback when pytest is not installed
    class _PytestShim:
        @staticmethod
        def fixture(*args, **_kwargs):
            if args and callable(args[0]):
                return args[0]
            def _decorator(fn):
                return fn
            return _decorator

    pytest = _PytestShim()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import backend.auth as auth_mod
import backend.config as cfg
import backend.database as db_mod
import backend.main as main_mod


@pytest.fixture
def isolated_auth_env(tmp_path: Path):
    db_path = tmp_path / "auth_test.db"
    mods_dir = tmp_path / "mods"
    images_dir = tmp_path / "images"
    mods_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)

    orig = {
        "env_db": os.environ.get("MCPE_DB_PATH"),
        "env_user": os.environ.get("MCPE_ADMIN_USERNAME"),
        "env_mail": os.environ.get("MCPE_ADMIN_EMAIL"),
        "env_pass": os.environ.get("MCPE_ADMIN_PASSWORD"),
        "cfg_db": cfg.DB_PATH,
        "db_db": db_mod.DB_PATH,
        "cfg_mods": cfg.MODS_STORAGE_DIR,
        "cfg_imgs": cfg.IMAGES_STORAGE_DIR,
        "main_mods": main_mod.MODS_STORAGE_DIR,
        "main_imgs": main_mod.IMAGES_STORAGE_DIR,
        "cfg_user": cfg.ADMIN_USERNAME,
        "cfg_mail": cfg.ADMIN_EMAIL,
        "cfg_pass": cfg.ADMIN_PASSWORD,
        "db_user": db_mod.ADMIN_USERNAME,
        "db_mail": db_mod.ADMIN_EMAIL,
        "db_pass": db_mod.ADMIN_PASSWORD,
    }

    try:
        os.environ["MCPE_DB_PATH"] = str(db_path)
        os.environ["MCPE_ADMIN_USERNAME"] = "secadmin"
        os.environ["MCPE_ADMIN_EMAIL"] = "secadmin@bedrockvault.local"
        os.environ["MCPE_ADMIN_PASSWORD"] = "SecAdminPass!2026"

        cfg.DB_PATH = db_path
        db_mod.DB_PATH = db_path
        cfg.MODS_STORAGE_DIR = mods_dir
        cfg.IMAGES_STORAGE_DIR = images_dir
        main_mod.MODS_STORAGE_DIR = mods_dir
        main_mod.IMAGES_STORAGE_DIR = images_dir
        cfg.ADMIN_USERNAME = "secadmin"
        cfg.ADMIN_EMAIL = "secadmin@bedrockvault.local"
        cfg.ADMIN_PASSWORD = "SecAdminPass!2026"
        db_mod.ADMIN_USERNAME = "secadmin"
        db_mod.ADMIN_EMAIL = "secadmin@bedrockvault.local"
        db_mod.ADMIN_PASSWORD = "SecAdminPass!2026"

        main_mod._LAST_RATE_LIMIT_CLEANUP_TS = 0
        db_mod.init_db()
        with TestClient(main_mod.app) as client:
            yield {
                "client": client,
                "db_path": db_path,
                "mods_dir": mods_dir,
                "images_dir": images_dir,
                "tmp_path": tmp_path,
            }
    finally:
        for env_key, orig_key in (
            ("MCPE_DB_PATH", "env_db"),
            ("MCPE_ADMIN_USERNAME", "env_user"),
            ("MCPE_ADMIN_EMAIL", "env_mail"),
            ("MCPE_ADMIN_PASSWORD", "env_pass"),
        ):
            if orig[orig_key] is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = orig[orig_key]

        cfg.DB_PATH = orig["cfg_db"]
        db_mod.DB_PATH = orig["db_db"]
        cfg.MODS_STORAGE_DIR = orig["cfg_mods"]
        cfg.IMAGES_STORAGE_DIR = orig["cfg_imgs"]
        main_mod.MODS_STORAGE_DIR = orig["main_mods"]
        main_mod.IMAGES_STORAGE_DIR = orig["main_imgs"]
        cfg.ADMIN_USERNAME = orig["cfg_user"]
        cfg.ADMIN_EMAIL = orig["cfg_mail"]
        cfg.ADMIN_PASSWORD = orig["cfg_pass"]
        db_mod.ADMIN_USERNAME = orig["db_user"]
        db_mod.ADMIN_EMAIL = orig["db_mail"]
        db_mod.ADMIN_PASSWORD = orig["db_pass"]


def _register_user(client: TestClient, username: str, email: str, password: str = "PlayerPass!2026"):
    return client.post(
        "/api/auth/register",
        json={"username": username, "email": email, "password": password},
    )


def test_rate_limit_reached_and_resets_after_window(isolated_auth_env):
    client = isolated_auth_env["client"]
    assert _register_user(client, "alice", "alice@example.com").status_code == 200
    client.post("/api/auth/logout", headers={"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")})

    fake_now = [1_700_000_000]
    with patch.object(main_mod, "_now_ts", side_effect=lambda: fake_now[0]), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 3), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_WINDOW", 60):
        for _ in range(3):
            r = client.post("/api/auth/login", json={"identifier": "alice", "password": "WrongPassword1!"})
            assert r.status_code == 401

        r_blocked = client.post("/api/auth/login", json={"identifier": "alice", "password": "PlayerPass!2026"})
        assert r_blocked.status_code == 429
        assert int(r_blocked.headers.get("Retry-After", "0")) > 0

        # Advance controlled clock past 60s window -> limit resets
        fake_now[0] += 61
        r_ok = client.post("/api/auth/login", json={"identifier": "alice", "password": "PlayerPass!2026"})
        assert r_ok.status_code == 200


def test_rate_limit_ip_and_account_buckets_and_trusted_proxy(isolated_auth_env):
    client = isolated_auth_env["client"]
    assert _register_user(client, "userA", "usera@example.com").status_code == 200
    assert _register_user(client, "userB", "userb@example.com").status_code == 200
    client.post("/api/auth/logout", headers={"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")})

    fake_now = [1_700_000_100]
    # Untrusted X-Forwarded-For must be ignored when TRUSTED_PROXIES is empty
    with patch.object(main_mod, "_now_ts", side_effect=lambda: fake_now[0]), \
         patch.object(cfg, "TRUSTED_PROXIES", []), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 2), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_WINDOW", 120):
        for i in range(2):
            r = client.post(
                "/api/auth/login",
                json={"identifier": "userA", "password": "BadPassword1!"},
                headers={"X-Forwarded-For": f"198.51.100.{i + 10}"},
            )
            assert r.status_code == 401
        # Different spoofed XFF still hits direct client IP bucket -> 429
        r_spoof = client.post(
            "/api/auth/login",
            json={"identifier": "userB", "password": "PlayerPass!2026"},
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
        assert r_spoof.status_code == 429

    # Attacker on IP .1 fails on userA -> IP .1 is blocked, while legitimate userA on clean IP .2 succeeds (no DoS!)
    fake_now[0] += 200
    with patch.object(main_mod, "_now_ts", side_effect=lambda: fake_now[0]), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 4), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_WINDOW", 120), \
         patch.object(main_mod, "_get_client_ip", side_effect=[
             "198.51.100.1", "198.51.100.1", "198.51.100.1", "198.51.100.1", "198.51.100.1",  # IP .1 attacks userA (4x) then tries userB
             "198.51.100.3", "198.51.100.3", "198.51.100.3",                                   # Distributed bot IP .3 tries userA (2 fails -> 3rd blocked at max//2=2)
             "198.51.100.2",                                                                   # Clean IP .2 legitimate userA
         ]):
        for _ in range(4):
            assert client.post("/api/auth/login", json={"identifier": "userA", "password": "BadPassword1!"}).status_code == 401
        # IP .1 is now blocked for any account (429 + Retry-After)
        r_ip1_block = client.post("/api/auth/login", json={"identifier": "userB", "password": "PlayerPass!2026"})
        assert r_ip1_block.status_code == 429 and int(r_ip1_block.headers.get("Retry-After", "0")) > 0
        # Distributed bot IP .3 hits acct_trigger_fails (max(2, 4//2) = 2) -> 3rd attempt blocked early by acct_bucket
        assert client.post("/api/auth/login", json={"identifier": "userA", "password": "BadPassword1!"}).status_code == 401
        assert client.post("/api/auth/login", json={"identifier": "userA", "password": "BadPassword1!"}).status_code == 401
        assert client.post("/api/auth/login", json={"identifier": "userA", "password": "BadPassword1!"}).status_code == 429
        # Legitimate userA from clean IP .2 (0 failures on ip_acct) is NOT locked out
        assert client.post("/api/auth/login", json={"identifier": "userA", "password": "PlayerPass!2026"}).status_code == 200


def test_rate_limit_persists_across_app_restart(isolated_auth_env):
    client = isolated_auth_env["client"]
    with patch.object(cfg, "AUTH_RATE_LIMIT_ADMIN_MAX", 2), \
         patch.object(cfg, "AUTH_RATE_LIMIT_ADMIN_WINDOW", 300):
        assert client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "Wrong1!"}).status_code == 401
        assert client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "Wrong2!"}).status_code == 401

        # Simulate app restart with a brand new TestClient backed by the same SQLite DB
        with TestClient(main_mod.app) as restarted_client:
            r_after_restart = restarted_client.post(
                "/api/auth/admin-login",
                json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
            )
            assert r_after_restart.status_code == 429
            assert int(r_after_restart.headers.get("Retry-After", "0")) > 0


def test_logout_revokes_existing_cookie_and_bearer_token(isolated_auth_env):
    client = isolated_auth_env["client"]
    r_login = client.post(
        "/api/auth/admin-login",
        json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
    )
    assert r_login.status_code == 200
    old_token = client.cookies.get("mcpe_token")
    assert old_token
    csrf = {"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")}

    assert client.get("/api/admin/stats").status_code == 200
    assert client.post("/api/auth/logout", headers=csrf).status_code == 200

    # Replaying old Bearer token or old cookie after logout must fail
    with TestClient(main_mod.app) as clean_client:
        r_bearer = clean_client.get("/api/admin/stats", headers={"Authorization": f"Bearer {old_token}"})
        assert r_bearer.status_code == 401

        clean_client.cookies.set("mcpe_token", old_token)
        r_cookie = clean_client.get("/api/admin/stats")
        assert r_cookie.status_code == 401
        assert clean_client.get("/api/auth/me").json()["user"] is None


def test_token_version_bump_and_legacy_db_migration(isolated_auth_env):
    client = isolated_auth_env["client"]
    assert client.post(
        "/api/auth/admin-login",
        json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
    ).status_code == 200
    old_token = client.cookies.get("mcpe_token")

    with db_mod.get_db() as conn:
        admin_id = conn.execute("SELECT id FROM users WHERE username = 'secadmin'").fetchone()["id"]
    auth_mod.bump_user_token_version(admin_id)

    assert client.get("/api/admin/stats").status_code == 401
    assert client.get("/api/auth/me").json()["user"] is None

    # Verify legacy DB without token_version column migrates cleanly
    legacy_db = isolated_auth_env["tmp_path"] / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            email TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        )
        """
    )
    conn.execute(
        "INSERT INTO users (username, email, password_hash, role) VALUES ('legacyadmin', 'l@x.com', ?, 'admin')",
        (auth_mod.hash_password("LegacyAdminPass!2026"),),
    )
    conn.commit()
    conn.close()

    with patch.object(db_mod, "DB_PATH", legacy_db):
        db_mod.init_db()
        with db_mod.get_db() as c2:
            cols = {r[1] for r in c2.execute("PRAGMA table_info(users)").fetchall()}
            assert "token_version" in cols
            tv = c2.execute("SELECT token_version FROM users WHERE username = 'legacyadmin'").fetchone()[0]
            assert tv == 1


def _craft_signed_jwt(header_obj: dict, payload_obj: dict) -> str:
    def b64(obj: dict) -> str:
        raw = json.dumps(obj).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    h = b64(header_obj)
    p = b64(payload_obj)
    sig = hmac.new(cfg.SECRET_KEY.encode("utf-8"), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest()
    s = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{h}.{p}.{s}"


def test_jwt_rejects_invalid_alg_and_typ_headers(isolated_auth_env):
    import time
    now = int(time.time())
    base_payload = {"sub": 1, "username": "secadmin", "role": "admin", "tv": 1, "iat": now, "exp": now + 3600}

    bad_none = _craft_signed_jwt({"alg": "none", "typ": "JWT"}, base_payload)
    bad_hs512 = _craft_signed_jwt({"alg": "HS512", "typ": "JWT"}, base_payload)
    bad_typ = _craft_signed_jwt({"alg": "HS256", "typ": "ACCESS"}, base_payload)
    missing_tv = _craft_signed_jwt({"alg": "HS256", "typ": "JWT"}, {"sub": 1, "iat": now, "exp": now + 3600})

    for tok in (bad_none, bad_hs512, bad_typ, missing_tv):
        assert auth_mod.decode_access_token(tok) is None
        r = isolated_auth_env["client"].get("/api/admin/stats", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 401


def test_production_rejects_short_and_weak_secret_keys(isolated_auth_env):
    repo_root = PROJECT_ROOT
    for bad_secret in ("", "short-secret-123", "changeme", "a" * 40):
        env = os.environ.copy()
        env["MCPE_ENV"] = "production"
        env["MCPE_SECRET_KEY"] = bad_secret
        env["MCPE_DB_PATH"] = str(isolated_auth_env["tmp_path"] / "sec_fail.db")
        proc = subprocess.run(
            [sys.executable, "-c", "import backend.main"],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0, f"Weak secret {bad_secret!r} should fail production startup"

    env_ok = os.environ.copy()
    env_ok["MCPE_ENV"] = "production"
    env_ok["MCPE_SECRET_KEY"] = "K9mP2xQ7vL4nR8wZ1cB5tY0hJ6fD3sA9"
    env_ok["MCPE_DB_PATH"] = str(isolated_auth_env["tmp_path"] / "sec_ok.db")
    proc_ok = subprocess.run(
        [sys.executable, "-c", "import backend.main; print('OK')"],
        cwd=str(repo_root),
        env=env_ok,
        capture_output=True,
        text=True,
    )
    assert proc_ok.returncode == 0, proc_ok.stderr


def test_token_not_exposed_in_auth_json_responses(isolated_auth_env):
    client = isolated_auth_env["client"]
    r_reg = _register_user(client, "cookieuser", "cookieuser@example.com")
    assert r_reg.status_code == 200
    assert "token" not in r_reg.json()
    assert client.cookies.get("mcpe_token")
    assert client.cookies.get("mcpe_csrf")

    client.post("/api/auth/logout", headers={"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")})

    r_login = client.post("/api/auth/login", json={"identifier": "cookieuser", "password": "PlayerPass!2026"})
    assert r_login.status_code == 200
    assert "token" not in r_login.json()

    r_admin = client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "SecAdminPass!2026"})
    assert r_admin.status_code == 200
    assert "token" not in r_admin.json()


def test_cookie_secure_and_expiration_alignment(isolated_auth_env):
    with patch.object(cfg, "TOKEN_EXPIRE_SECONDS", 3600), \
         patch.object(cfg, "IS_PRODUCTION", True), \
         patch.object(cfg, "R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com"), \
         patch.object(cfg, "R2_BUCKET_NAME", "bedrockvault-mods"), \
         patch.object(cfg, "R2_ACCESS_KEY_ID", "test-ak"), \
         patch.object(cfg, "R2_SECRET_ACCESS_KEY", "test-sk"):
        with TestClient(main_mod.app, base_url="https://testserver") as https_client:
            r = https_client.post(
                "/api/auth/admin-login",
                json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
            )
            assert r.status_code == 200
            set_cookies = r.headers.get_list("set-cookie")
            token_cookie = next(c for c in set_cookies if c.startswith("mcpe_token="))
            csrf_cookie = next(c for c in set_cookies if c.startswith("mcpe_csrf="))
            assert "httponly" in token_cookie.lower()
            assert "secure" in token_cookie.lower()
            assert "samesite=lax" in token_cookie.lower()
            assert "max-age=3600" in token_cookie.lower()
            assert "secure" in csrf_cookie.lower()
            assert "max-age=3600" in csrf_cookie.lower()

    # Untrusted X-Forwarded-Proto: https in development must NOT mark cookie Secure
    with patch.object(cfg, "IS_PRODUCTION", False), \
         patch.object(cfg, "TRUSTED_PROXIES", []), \
         patch.dict(os.environ, {"MCPE_COOKIE_SECURE": ""}, clear=False):
        r_dev = isolated_auth_env["client"].post(
            "/api/auth/admin-login",
            json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert r_dev.status_code == 200
        token_cookie_dev = next(c for c in r_dev.headers.get_list("set-cookie") if c.startswith("mcpe_token="))
        assert "secure" not in token_cookie_dev.lower()


def test_login_responses_do_not_leak_account_existence_or_status(isolated_auth_env):
    client = isolated_auth_env["client"]
    assert _register_user(client, "activeuser", "active@example.com").status_code == 200
    assert _register_user(client, "disableduser", "disabled@example.com").status_code == 200
    with db_mod.get_db() as conn:
        conn.execute("UPDATE users SET is_active = 0 WHERE username = 'disableduser'")

    with patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 50), \
         patch.object(cfg, "AUTH_RATE_LIMIT_ADMIN_MAX", 50):
        r_missing = client.post("/api/auth/login", json={"identifier": "nobody", "password": "SomePassword1!"})
        r_wrong_pw = client.post("/api/auth/login", json={"identifier": "activeuser", "password": "WrongPassword1!"})
        r_disabled = client.post("/api/auth/login", json={"identifier": "disableduser", "password": "PlayerPass!2026"})
        r_admin_on_user = client.post("/api/auth/login", json={"identifier": "secadmin", "password": "SecAdminPass!2026"})

        for r in (r_missing, r_wrong_pw, r_disabled, r_admin_on_user):
            assert r.status_code == 401
            assert r.json()["detail"] == "Kullanıcı adı/e-posta veya şifre hatalı."

        r_adm_missing = client.post("/api/auth/admin-login", json={"identifier": "nobody", "password": "SomePassword1!"})
        r_adm_normal = client.post("/api/auth/admin-login", json={"identifier": "activeuser", "password": "PlayerPass!2026"})
        for r in (r_adm_missing, r_adm_normal):
            assert r.status_code == 401
            assert r.json()["detail"] == "Admin kimlik bilgileri hatalı."


def test_weak_passwords_rejected_on_register(isolated_auth_env):
    client = isolated_auth_env["client"]
    with patch.object(cfg, "AUTH_RATE_LIMIT_REGISTER_MAX", 20):
        for bad_pw in ("12345678", "password", "aaaaaaaa", "weakuser", "onlyletters"):
            r = _register_user(client, "weakuser", "weakuser@example.com", password=bad_pw)
            assert r.status_code == 400, f"Weak password {bad_pw!r} should be rejected"

        r_ok = _register_user(client, "stronguser", "stronguser@example.com", password="StrongUser!2026")
        assert r_ok.status_code == 200


def test_content_disposition_sanitization_and_unicode(isolated_auth_env):
    cd_inj = main_mod._build_content_disposition('evil"\r\nX-Injected: yes.mcaddon')
    assert "\r" not in cd_inj and "\n" not in cd_inj and "X-Injected" in cd_inj  # safely quoted, no CRLF
    assert cd_inj.count('"') == 2

    cd_uni = main_mod._build_content_disposition("Şüper Mod.mcpack")
    assert "filename*=UTF-8''" in cd_uni
    assert "%C5%9E%C3%BCper%20Mod.mcpack" in cd_uni

    # Also test real download endpoint header
    client = isolated_auth_env["client"]
    assert client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "SecAdminPass!2026"}).status_code == 200
    csrf = {"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", "{}")
    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Unicode Download Mod", "is_published": "true"},
        files=[("mod_file", ("Şüper Mod.mcpack", buf.getvalue(), "application/octet-stream"))],
        headers=csrf,
    )
    assert r_up.status_code == 201
    mod_id = r_up.json()["mod"]["id"]
    r_dl = client.get(f"/api/mods/{mod_id}/download")
    assert r_dl.status_code == 200
    assert "filename*=UTF-8''" in r_dl.headers.get("content-disposition", "")


def test_csp_and_hsts_headers_in_production(isolated_auth_env):
    with patch.object(cfg, "IS_PRODUCTION", True), \
         patch.object(cfg, "R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com"), \
         patch.object(cfg, "R2_BUCKET_NAME", "bedrockvault-mods"), \
         patch.object(cfg, "R2_ACCESS_KEY_ID", "test-ak"), \
         patch.object(cfg, "R2_SECRET_ACCESS_KEY", "test-sk"):
        with TestClient(main_mod.app, base_url="https://testserver") as https_client:
            r_https = https_client.get("/api/health")
            assert r_https.status_code == 200
            assert "default-src 'self'" in r_https.headers.get("content-security-policy", "")
            assert r_https.headers.get("strict-transport-security") == "max-age=31536000; includeSubDomains"
            assert r_https.headers.get("x-content-type-options") == "nosniff"
            assert r_https.headers.get("x-frame-options") == "SAMEORIGIN"

        with TestClient(main_mod.app, base_url="http://testserver") as http_client:
            r_http = http_client.get("/api/health")
            assert r_http.status_code == 200
            assert "default-src 'self'" in r_http.headers.get("content-security-policy", "")
            assert "strict-transport-security" not in {k.lower() for k in r_http.headers.keys()}


def test_rate_limit_batch_cleanup_removes_expired_and_keeps_active(isolated_auth_env):
    t0 = 1_700_010_000
    with patch.object(main_mod, "_now_ts", return_value=t0):
        for i in range(25):
            main_mod._record_auth_failure([f"login:acct:rand_{i}"], max_attempts=5, window_seconds=60)

    # Advance past max_window (900s) and add both an active unblocked and an active blocked bucket
    t1 = t0 + 1000
    with patch.object(main_mod, "_now_ts", return_value=t1):
        main_mod._record_auth_failure(["login:ip:active_unblocked"], max_attempts=5, window_seconds=300)
        for _ in range(5):
            main_mod._record_auth_failure(["login:ip:active_blocked"], max_attempts=5, window_seconds=300)

    with db_mod.get_db() as conn:
        keys = {r["bucket_key"] for r in conn.execute("SELECT bucket_key FROM auth_rate_limits").fetchall()}
    # All 25 expired random buckets must be batch-cleaned, while active buckets remain
    assert not any(k.startswith("login:acct:rand_") for k in keys)
    assert "login:ip:active_unblocked" in keys
    assert "login:ip:active_blocked" in keys


def test_rate_limit_concurrent_failures_do_not_lose_increments(isolated_auth_env):
    n_threads = 8
    barrier = threading.Barrier(n_threads)
    errors = []

    def worker():
        try:
            barrier.wait(timeout=10)
            main_mod._record_auth_failure(["conc:ip:192.0.2.50"], max_attempts=20, window_seconds=300)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"Concurrent SQLite errors: {errors}"
    with db_mod.get_db() as conn:
        row = conn.execute(
            "SELECT fail_count FROM auth_rate_limits WHERE bucket_key = ?",
            ("conc:ip:192.0.2.50",),
        ).fetchone()
    assert row is not None and row["fail_count"] == n_threads

    # Also verify concurrent HTTP failed logins via separate TestClients
    n_http = 6
    http_barrier = threading.Barrier(n_http)
    http_errors = []

    def http_worker():
        try:
            with TestClient(main_mod.app) as c:
                http_barrier.wait(timeout=10)
                r = c.post("/api/auth/login", json={"identifier": "conc_user", "password": "Wrong1!"})
                assert r.status_code == 401
        except Exception as exc:
            http_errors.append(exc)

    with patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 20),          patch.object(main_mod, "_get_client_ip", return_value="192.0.2.60"):
        h_threads = [threading.Thread(target=http_worker) for _ in range(n_http)]
        for t in h_threads:
            t.start()
        for t in h_threads:
            t.join(timeout=15)

    assert not http_errors, f"Concurrent HTTP errors: {http_errors}"
    with db_mod.get_db() as conn:
        h_row = conn.execute(
            "SELECT fail_count FROM auth_rate_limits WHERE bucket_key = ?",
            ("login:ip:192.0.2.60",),
        ).fetchone()
    assert h_row is not None and h_row["fail_count"] == n_http


def test_rate_limit_window_expiry_resets_counter_in_atomic_upsert(isolated_auth_env):
    fake_now = [1_700_020_000]
    with patch.object(main_mod, "_now_ts", side_effect=lambda: fake_now[0]):
        main_mod._record_auth_failure(["win:ip:1.1.1.1"], max_attempts=3, window_seconds=60)
        main_mod._record_auth_failure(["win:ip:1.1.1.1"], max_attempts=3, window_seconds=60)
        fake_now[0] += 61
        main_mod._record_auth_failure(["win:ip:1.1.1.1"], max_attempts=3, window_seconds=60)

    with db_mod.get_db() as conn:
        row = conn.execute(
            "SELECT fail_count, window_start, blocked_until FROM auth_rate_limits WHERE bucket_key = ?",
            ("win:ip:1.1.1.1",),
        ).fetchone()
    assert row["fail_count"] == 1
    assert row["window_start"] == 1_700_020_061
    assert row["blocked_until"] == 0


def test_admin_login_protected_without_clean_ip_lockout(isolated_auth_env):
    client = isolated_auth_env["client"]
    with patch.object(cfg, "AUTH_RATE_LIMIT_ADMIN_MAX", 2),          patch.object(cfg, "AUTH_RATE_LIMIT_ADMIN_WINDOW", 600),          patch.object(main_mod, "_get_client_ip", side_effect=[
             "198.51.100.5", "198.51.100.5", "198.51.100.5",
             "198.51.100.6",
         ]):
        assert client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "Wrong1!"}).status_code == 401
        assert client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "Wrong2!"}).status_code == 401
        r_atk = client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "SecAdminPass!2026"})
        assert r_atk.status_code == 429 and int(r_atk.headers.get("Retry-After", "0")) > 0

        # Real admin from clean IP .6 can still log in
        r_real = client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "SecAdminPass!2026"})
        assert r_real.status_code == 200


def test_register_rate_limit_counts_success_and_weak_password_rejections(isolated_auth_env):
    client = isolated_auth_env["client"]
    with patch.object(cfg, "AUTH_RATE_LIMIT_REGISTER_MAX", 3),          patch.object(cfg, "AUTH_RATE_LIMIT_REGISTER_WINDOW", 900),          patch.object(main_mod, "_get_client_ip", return_value="198.51.100.77"):
        # 1) Weak password rejection counts toward IP register limit
        r_weak = _register_user(client, "regu1", "regu1@example.com", password="password")
        assert r_weak.status_code == 400
        # 2) & 3) Successful registrations also count toward IP register limit
        assert _register_user(client, "regu1", "regu1@example.com").status_code == 200
        assert _register_user(client, "regu2", "regu2@example.com").status_code == 200
        # 4) 4th attempt from same IP is rate-limited with 429 + Retry-After
        r_limit = _register_user(client, "regu3", "regu3@example.com")
        assert r_limit.status_code == 429
        assert int(r_limit.headers.get("Retry-After", "0")) > 0



def _make_asgi_client(client_ip: str) -> TestClient:
    async def _asgi_wrapper(scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope)
            scope["client"] = (client_ip, 12345)
        await main_mod.app(scope, receive, send)

    return TestClient(_asgi_wrapper)


def test_clean_ip_single_typo_succeeds_when_account_bucket_full(isolated_auth_env):
    with _make_asgi_client("198.51.100.10") as setup_client:
        assert _register_user(setup_client, "targetuser", "target@example.com").status_code == 200

    with patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 4), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_WINDOW", 300):
        # Attacker fills global acct_bucket from another IP
        with _make_asgi_client("203.0.113.90") as atk_client:
            for _ in range(4):
                assert atk_client.post(
                    "/api/auth/login",
                    json={"identifier": "targetuser", "password": "WrongPassword!"},
                ).status_code == 401

        # Legitimate user on clean IP makes 1 typo, then enters correct password -> must succeed (no DoS)
        with _make_asgi_client("198.51.100.55") as user_client:
            r_typo = user_client.post(
                "/api/auth/login",
                json={"identifier": "targetuser", "password": "TypoPassword!"},
            )
            assert r_typo.status_code == 401
            r_ok = user_client.post(
                "/api/auth/login",
                json={"identifier": "targetuser", "password": "PlayerPass!2026"},
            )
            assert r_ok.status_code == 200

    with db_mod.get_db() as conn:
        acct_row = conn.execute(
            "SELECT * FROM auth_rate_limits WHERE bucket_key = ?",
            ("login:acct:targetuser",),
        ).fetchone()
        ip_acct_row = conn.execute(
            "SELECT * FROM auth_rate_limits WHERE bucket_key = ?",
            ("login:ip_acct:198.51.100.55:targetuser",),
        ).fetchone()
    assert acct_row is None and ip_acct_row is None


def test_admin_login_single_typo_succeeds_when_account_bucket_full(isolated_auth_env):
    with patch.object(cfg, "AUTH_RATE_LIMIT_ADMIN_MAX", 3), \
         patch.object(cfg, "AUTH_RATE_LIMIT_ADMIN_WINDOW", 600):
        # Attacker fills admin acct_bucket from another IP
        with _make_asgi_client("203.0.113.91") as atk_client:
            for _ in range(3):
                assert atk_client.post(
                    "/api/auth/admin-login",
                    json={"identifier": "secadmin", "password": "WrongAdminPass!"},
                ).status_code == 401

        # Real admin on clean IP makes 1 typo, then logs in with correct password -> must succeed
        with _make_asgi_client("198.51.100.66") as admin_client:
            r_typo = admin_client.post(
                "/api/auth/admin-login",
                json={"identifier": "secadmin", "password": "WrongOnce!"},
            )
            assert r_typo.status_code == 401
            r_ok = admin_client.post(
                "/api/auth/admin-login",
                json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
            )
            assert r_ok.status_code == 200


def test_cleanup_does_not_update_timestamp_on_db_error_and_retries(isolated_auth_env):
    t0 = 1_700_030_000
    with patch.object(main_mod, "_now_ts", return_value=t0):
        main_mod._record_auth_failure(["stale:ip:1.2.3.4"], max_attempts=5, window_seconds=60)

    t1 = t0 + 2000
    orig_get_db = main_mod.get_db
    fail_once = {"triggered": False}

    class _FailingConnProxy:
        def __init__(self, real_conn):
            self._real = real_conn

        def execute(self, sql, *args, **kwargs):
            if "DELETE FROM auth_rate_limits" in sql and not fail_once["triggered"]:
                fail_once["triggered"] = True
                raise sqlite3.OperationalError("simulated disk busy during cleanup")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    from contextlib import contextmanager

    @contextmanager
    def _flaky_get_db():
        with orig_get_db() as real_conn:
            yield _FailingConnProxy(real_conn)

    # First cleanup attempt fails -> _LAST_RATE_LIMIT_CLEANUP_TS must NOT be updated
    with patch.object(main_mod, "get_db", side_effect=_flaky_get_db):
        try:
            main_mod._cleanup_expired_rate_limits(t1)
            assert False, "Expected sqlite3.OperationalError"
        except sqlite3.OperationalError:
            pass

    assert main_mod._LAST_RATE_LIMIT_CLEANUP_TS == t0
    with db_mod.get_db() as conn:
        stale_row = conn.execute(
            "SELECT bucket_key FROM auth_rate_limits WHERE bucket_key = ?",
            ("stale:ip:1.2.3.4",),
        ).fetchone()
        meta_row = conn.execute(
            "SELECT meta_value FROM auth_rate_limit_meta WHERE meta_key = 'last_cleanup_ts'"
        ).fetchone()
    assert stale_row is not None
    assert meta_row is not None and int(meta_row["meta_value"]) == t0

    # Next eligible request retries cleanup automatically (within <60s of t1) and succeeds
    t2 = t1 + 5
    with patch.object(main_mod, "_now_ts", return_value=t2):
        main_mod._record_auth_failure(["fresh:ip:5.6.7.8"], max_attempts=5, window_seconds=60)

    assert main_mod._LAST_RATE_LIMIT_CLEANUP_TS == t2
    with db_mod.get_db() as conn:
        stale_after = conn.execute(
            "SELECT bucket_key FROM auth_rate_limits WHERE bucket_key = ?",
            ("stale:ip:1.2.3.4",),
        ).fetchone()
        fresh_after = conn.execute(
            "SELECT bucket_key FROM auth_rate_limits WHERE bucket_key = ?",
            ("fresh:ip:5.6.7.8",),
        ).fetchone()
        meta_after = conn.execute(
            "SELECT meta_value FROM auth_rate_limit_meta WHERE meta_key = 'last_cleanup_ts'"
        ).fetchone()
    assert stale_after is None
    assert fresh_after is not None
    assert meta_after is not None and int(meta_after["meta_value"]) == t2


def test_xff_valid_and_malformed_ips_with_real_asgi_client(isolated_auth_env):
    with patch.object(cfg, "TRUSTED_PROXIES", ["10.0.0.0/8"]), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 2), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_WINDOW", 300):
        with _make_asgi_client("10.0.0.1") as proxy_client:
            # 1) Valid XFF with trailing trusted proxy hop -> uses 203.0.113.50
            for _ in range(2):
                r = proxy_client.post(
                    "/api/auth/login",
                    json={"identifier": "nobody", "password": "BadPassword1!"},
                    headers={"X-Forwarded-For": "203.0.113.50, 10.0.0.2"},
                )
                assert r.status_code == 401
            r_blocked = proxy_client.post(
                "/api/auth/login",
                json={"identifier": "nobody", "password": "BadPassword1!"},
                headers={"X-Forwarded-For": "203.0.113.50, 10.0.0.2"},
            )
            assert r_blocked.status_code == 429

            # 2) Malformed XFF must be ignored and fall back to direct ASGI IP 10.0.0.1
            r_bad = proxy_client.post(
                "/api/auth/login",
                json={"identifier": "nobody", "password": "BadPassword1!"},
                headers={"X-Forwarded-For": "not-an-ip, <invalid>"},
            )
            assert r_bad.status_code == 401

            # 3) Mixed XFF (valid + malformed) -> ignores malformed token, uses 203.0.113.60
            r_mixed = proxy_client.post(
                "/api/auth/login",
                json={"identifier": "nobody", "password": "BadPassword1!"},
                headers={"X-Forwarded-For": "203.0.113.60, bad-ip-token"},
            )
            assert r_mixed.status_code == 401

    with db_mod.get_db() as conn:
        keys = {r["bucket_key"] for r in conn.execute("SELECT bucket_key FROM auth_rate_limits").fetchall()}
    assert "login:ip:203.0.113.50" in keys
    assert "login:ip:10.0.0.1" in keys
    assert "login:ip:203.0.113.60" in keys
    assert not any("not-an-ip" in k or "bad-ip-token" in k for k in keys)


def test_untrusted_proxy_ignores_spoofed_xff_with_real_asgi_client(isolated_auth_env):
    with patch.object(cfg, "TRUSTED_PROXIES", ["10.0.0.0/8"]), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_MAX", 2), \
         patch.object(cfg, "AUTH_RATE_LIMIT_USER_WINDOW", 300):
        # Direct ASGI IP 198.51.100.44 is NOT in 10.0.0.0/8 -> XFF must be ignored
        with _make_asgi_client("198.51.100.44") as direct_client:
            assert direct_client.post(
                "/api/auth/login",
                json={"identifier": "nobody", "password": "BadPassword1!"},
                headers={"X-Forwarded-For": "203.0.113.1"},
            ).status_code == 401
            assert direct_client.post(
                "/api/auth/login",
                json={"identifier": "nobody", "password": "BadPassword1!"},
                headers={"X-Forwarded-For": "203.0.113.2"},
            ).status_code == 401
            r_3 = direct_client.post(
                "/api/auth/login",
                json={"identifier": "nobody", "password": "BadPassword1!"},
                headers={"X-Forwarded-For": "203.0.113.3"},
            )
            assert r_3.status_code == 429

    with db_mod.get_db() as conn:
        keys = {r["bucket_key"] for r in conn.execute("SELECT bucket_key FROM auth_rate_limits").fetchall()}
    assert "login:ip:198.51.100.44" in keys
    assert not any(ip in keys for ip in ("login:ip:203.0.113.1", "login:ip:203.0.113.2", "login:ip:203.0.113.3"))

if __name__ == "__main__":
    test_fns = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    random.shuffle(test_fns)
    for fn in test_fns:
        tmp_dir = Path(tempfile.mkdtemp(prefix="mcpe_auth_iso_"))
        gen = isolated_auth_env(tmp_dir)
        env = next(gen)
        try:
            fn(env)
            print(f"PASS: {fn.__name__}")
        finally:
            try:
                next(gen)
            except StopIteration:
                pass
            shutil.rmtree(tmp_dir, ignore_errors=True)
    print(f"TOTAL PASSED (shuffled order): {len(test_fns)}/{len(test_fns)}")

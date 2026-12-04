import io
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image

try:
    import pytest  # type: ignore
except ModuleNotFoundError:  # pragma: no cover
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

import backend.config as cfg
import backend.database as db_mod
import backend.main as main_mod
import backend.r2_storage as r2_mod


class _FakeS3Error(Exception):
    def __init__(self, code: str, status_code: int, message: str = "S3 error"):
        super().__init__(message)
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status_code},
        }


class _FakeStreamingBody:
    def __init__(self, data: bytes):
        self._data = data
        self.iter_chunks_calls: list[int] = []
        self.closed = False

    def iter_chunks(self, chunk_size: int = 1024 * 1024):
        self.iter_chunks_calls.append(chunk_size)
        for i in range(0, len(self._data), chunk_size):
            yield self._data[i : i + chunk_size]

    def close(self):
        self.closed = True


class _FakeR2Client:
    def __init__(self):
        self.objects: dict[str, dict] = {}
        self.upload_calls: list[dict] = []
        self.get_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.last_stream_body: _FakeStreamingBody | None = None
        self.fail_upload: Exception | None = None
        self.fail_get: Exception | None = None
        self.fail_delete: Exception | None = None
        self.fail_delete_keys: set[str] = set()
        self._lock = threading.Lock()

    def upload_file(self, filename: str, bucket: str, key: str, ExtraArgs=None):
        self.upload_calls.append({"filename": filename, "bucket": bucket, "key": key, "ExtraArgs": ExtraArgs})
        if self.fail_upload is not None:
            raise self.fail_upload
        # Reads directly from validated temp file path on disk
        data = Path(filename).read_bytes()
        self.objects[key] = {
            "body": data,
            "content_type": (ExtraArgs or {}).get("ContentType", "application/octet-stream"),
        }

    def get_object(self, Bucket: str, Key: str):
        self.get_calls.append(Key)
        if self.fail_get is not None:
            raise self.fail_get
        if Key not in self.objects:
            raise _FakeS3Error("NoSuchKey", 404, "The specified key does not exist.")
        entry = self.objects[Key]
        body = _FakeStreamingBody(entry["body"])
        self.last_stream_body = body
        return {
            "Body": body,
            "ContentLength": len(entry["body"]),
            "ContentType": entry["content_type"],
        }

    def delete_object(self, Bucket: str, Key: str):
        with self._lock:
            self.delete_calls.append(Key)
            if self.fail_delete is not None:
                raise self.fail_delete
            if Key in self.fail_delete_keys:
                raise _FakeS3Error("ServiceUnavailable", 503, "R2 delete temporary error fake-secret-access-key-never-logged")
            self.objects.pop(Key, None)
            return {"ResponseMetadata": {"HTTPStatusCode": 204}}


def _make_png(color=(16, 185, 129)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _make_mcaddon(payload_name: str = "manifest.json", content: bytes = b'{"format_version":2}') -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(payload_name, content)
    return buf.getvalue()


@pytest.fixture
def r2_test_env(tmp_path: Path):
    db_path = tmp_path / "r2_test.db"
    mods_dir = tmp_path / "mods"
    images_dir = tmp_path / "images"
    mods_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)

    orig = {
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
        "r2_ep": cfg.R2_ENDPOINT_URL,
        "r2_bkt": cfg.R2_BUCKET_NAME,
        "r2_ak": cfg.R2_ACCESS_KEY_ID,
        "r2_sk": cfg.R2_SECRET_ACCESS_KEY,
        "r2_reg": cfg.R2_REGION,
    }

    fake_client = _FakeR2Client()
    create_calls = {"count": 0}

    def _fake_create_client(endpoint, access_key, secret_key, region):
        create_calls["count"] += 1
        return fake_client

    try:
        cfg.DB_PATH = db_path
        db_mod.DB_PATH = db_path
        cfg.MODS_STORAGE_DIR = mods_dir
        cfg.IMAGES_STORAGE_DIR = images_dir
        main_mod.MODS_STORAGE_DIR = mods_dir
        main_mod.IMAGES_STORAGE_DIR = images_dir
        cfg.ADMIN_USERNAME = "r2admin"
        cfg.ADMIN_EMAIL = "r2admin@bedrockvault.local"
        cfg.ADMIN_PASSWORD = "R2AdminPassword!2026"
        db_mod.ADMIN_USERNAME = "r2admin"
        db_mod.ADMIN_EMAIL = "r2admin@bedrockvault.local"
        db_mod.ADMIN_PASSWORD = "R2AdminPassword!2026"

        cfg.R2_ENDPOINT_URL = "https://c0709b90778f77c88d09dd7aaa20621b.r2.cloudflarestorage.com"
        cfg.R2_BUCKET_NAME = "bedrockvault-mods"
        cfg.R2_ACCESS_KEY_ID = "fake-access-key-id"
        cfg.R2_SECRET_ACCESS_KEY = "fake-secret-access-key-never-logged"
        cfg.R2_REGION = "auto"
        r2_mod.reset_r2_client_cache()
        db_mod.init_db()

        with patch.object(r2_mod, "_create_s3_client", side_effect=_fake_create_client):
            with TestClient(main_mod.app) as client:
                r = client.post(
                    "/api/auth/admin-login",
                    json={"identifier": "r2admin", "password": "R2AdminPassword!2026"},
                )
                assert r.status_code == 200
                csrf = {"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")}
                yield {
                    "client": client,
                    "csrf": csrf,
                    "fake_r2": fake_client,
                    "create_calls": create_calls,
                    "mods_dir": mods_dir,
                    "images_dir": images_dir,
                    "tmp_path": tmp_path,
                }
    finally:
        r2_mod.reset_r2_client_cache()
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
        cfg.R2_ENDPOINT_URL = orig["r2_ep"]
        cfg.R2_BUCKET_NAME = orig["r2_bkt"]
        cfg.R2_ACCESS_KEY_ID = orig["r2_ak"]
        cfg.R2_SECRET_ACCESS_KEY = orig["r2_sk"]
        cfg.R2_REGION = orig["r2_reg"]


def test_r2_upload_success_and_client_caching(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    mcaddon = _make_mcaddon()
    png = _make_png()

    r = client.post(
        "/api/admin/mods",
        data={"title": "R2 Upload Mod", "is_published": "true"},
        files=[
            ("cover_image", ("cover.png", png, "image/png")),
            ("mod_file", ("r2-pack.mcaddon", mcaddon, "application/octet-stream")),
        ],
        headers=r2_test_env["csrf"],
    )
    assert r.status_code == 201, r.text
    mod = r.json()["mod"]
    mod_key = f"mods/{mod['mod_filename']}"
    cover_key = f"images/{mod['cover_image']}"
    assert mod_key in fake_r2.objects
    assert cover_key in fake_r2.objects
    assert fake_r2.objects[mod_key]["body"] == mcaddon
    # Local disk must NOT retain uploaded mod or image files when R2 is active
    assert list(r2_test_env["mods_dir"].glob("*")) == []
    assert list(r2_test_env["images_dir"].glob("*")) == []
    # S3 client must be cached and reused across uploads
    assert r2_test_env["create_calls"]["count"] == 1


def test_r2_upload_failure_returns_503_without_leaking_secrets(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    fake_r2.fail_upload = RuntimeError("R2 connection failed: fake-secret-access-key-never-logged")

    r = client.post(
        "/api/admin/mods",
        data={"title": "R2 Fail Mod", "is_published": "true"},
        files=[("mod_file", ("fail.mcaddon", _make_mcaddon(), "application/octet-stream"))],
        headers=r2_test_env["csrf"],
    )
    assert r.status_code == 503
    assert "fake-secret-access-key-never-logged" not in r.text
    assert "fake-access-key-id" not in r.text
    with db_mod.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM mods").fetchone()[0] == 0
    assert list(r2_test_env["mods_dir"].glob("*")) == []


def test_r2_download_streaming_and_headers(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    mcaddon = _make_mcaddon()

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "R2 Stream Mod", "is_published": "true"},
        files=[("mod_file", ("stream-mod.mcaddon", mcaddon, "application/octet-stream"))],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod_id = r_up.json()["mod"]["id"]

    r_dl = client.get(f"/api/mods/{mod_id}/download", follow_redirects=False)
    assert r_dl.status_code == 200
    assert r_dl.content == mcaddon
    assert "attachment" in r_dl.headers.get("content-disposition", "")
    assert r_dl.headers.get("content-length") == str(len(mcaddon))
    assert r_dl.headers.get("x-content-type-options") == "nosniff"
    assert r_dl.headers.get("cache-control") == "no-store"
    assert fake_r2.last_stream_body is not None and fake_r2.last_stream_body.closed

    detail = client.get(f"/api/mods/{mod_id}").json()["mod"]
    assert detail["download_count"] == 1


def test_r2_download_not_found_returns_404_and_no_counter_increment(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Missing R2 Object Mod", "is_published": "true"},
        files=[("mod_file", ("gone.mcaddon", _make_mcaddon(), "application/octet-stream"))],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod = r_up.json()["mod"]
    fake_r2.objects.pop(f"mods/{mod['mod_filename']}")

    r_dl = client.get(f"/api/mods/{mod['id']}/download")
    assert r_dl.status_code == 404
    detail = client.get(f"/api/mods/{mod['id']}").json()["mod"]
    assert detail["download_count"] == 0


def test_r2_download_access_error_returns_503_and_no_counter_increment(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "R2 Error Mod", "is_published": "true"},
        files=[("mod_file", ("err.mcaddon", _make_mcaddon(), "application/octet-stream"))],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod_id = r_up.json()["mod"]["id"]

    fake_r2.fail_get = _FakeS3Error("InternalError", 500, "secret=fake-secret-access-key-never-logged")
    r_dl = client.get(f"/api/mods/{mod_id}/download")
    assert r_dl.status_code == 503
    assert "fake-secret-access-key-never-logged" not in r_dl.text
    detail = client.get(f"/api/mods/{mod_id}").json()["mod"]
    assert detail["download_count"] == 0


def test_r2_db_failure_cleans_up_new_r2_objects(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    orig_get_db = main_mod.get_db
    from contextlib import contextmanager

    class _FailInsertConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args, **kwargs):
            if "INSERT INTO mods" in sql:
                raise sqlite3.OperationalError("simulated db insert failure")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    @contextmanager
    def _failing_db():
        with orig_get_db() as real:
            yield _FailInsertConn(real)

    with patch.object(main_mod, "get_db", side_effect=_failing_db):
        try:
            r = client.post(
                "/api/admin/mods",
                data={"title": "DB Rollback Mod", "is_published": "true"},
                files=[
                    ("cover_image", ("cover.png", _make_png(), "image/png")),
                    ("mod_file", ("rollback.mcaddon", _make_mcaddon(), "application/octet-stream")),
                ],
                headers=r2_test_env["csrf"],
            )
            assert r.status_code >= 500
        except sqlite3.OperationalError:
            pass

    assert fake_r2.objects == {}
    assert any(k.startswith("mods/") for k in fake_r2.delete_calls)
    assert any(k.startswith("images/") for k in fake_r2.delete_calls)


def test_r2_update_mod_preserves_old_on_db_error_and_replaces_on_success(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    old_bytes = _make_mcaddon("manifest.json", b'{"v":1}')
    new_bytes = _make_mcaddon("manifest.json", b'{"v":2}')

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Update Target Mod", "is_published": "true"},
        files=[
            ("cover_image", ("old.png", _make_png((10, 20, 30)), "image/png")),
            ("mod_file", ("v1.mcaddon", old_bytes, "application/octet-stream")),
        ],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod = r_up.json()["mod"]
    mod_id = mod["id"]
    old_mod_key = f"mods/{mod['mod_filename']}"
    old_cover_key = f"images/{mod['cover_image']}"

    # 1) DB update fails -> old R2 objects MUST stay intact, new R2 objects cleaned up
    orig_get_db = main_mod.get_db
    from contextlib import contextmanager

    class _FailUpdateConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args, **kwargs):
            if "UPDATE mods SET" in sql:
                raise sqlite3.OperationalError("simulated update failure")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    @contextmanager
    def _failing_update_db():
        with orig_get_db() as real:
            yield _FailUpdateConn(real)

    with patch.object(main_mod, "get_db", side_effect=_failing_update_db):
        try:
            client.put(
                f"/api/admin/mods/{mod_id}",
                data={"title": "Update Target Mod"},
                files=[
                    ("cover_image", ("new.png", _make_png((200, 10, 10)), "image/png")),
                    ("mod_file", ("v2.mcaddon", new_bytes, "application/octet-stream")),
                ],
                headers=r2_test_env["csrf"],
            )
        except sqlite3.OperationalError:
            pass

    assert old_mod_key in fake_r2.objects
    assert old_cover_key in fake_r2.objects
    assert len(fake_r2.objects) == 2

    # 2) Successful update -> old R2 objects deleted, new R2 objects stored
    r_ok = client.put(
        f"/api/admin/mods/{mod_id}",
        data={"title": "Update Target Mod v2"},
        files=[
            ("cover_image", ("new.png", _make_png((200, 10, 10)), "image/png")),
            ("mod_file", ("v2.mcaddon", new_bytes, "application/octet-stream")),
        ],
        headers=r2_test_env["csrf"],
    )
    assert r_ok.status_code == 200
    updated = r_ok.json()["mod"]
    assert old_mod_key not in fake_r2.objects
    assert old_cover_key not in fake_r2.objects
    assert f"mods/{updated['mod_filename']}" in fake_r2.objects
    assert f"images/{updated['cover_image']}" in fake_r2.objects


def test_r2_delete_mod_removes_mod_and_images(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Delete Me Mod", "is_published": "true"},
        files=[
            ("cover_image", ("c.png", _make_png(), "image/png")),
            ("thumbnail_image", ("t.png", _make_png(), "image/png")),
            ("gallery_images", ("g.png", _make_png(), "image/png")),
            ("mod_file", ("del.mcaddon", _make_mcaddon(), "application/octet-stream")),
        ],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod_id = r_up.json()["mod"]["id"]
    assert len(fake_r2.objects) == 4

    r_del = client.delete(f"/api/admin/mods/{mod_id}", headers=r2_test_env["csrf"])
    assert r_del.status_code == 200
    assert fake_r2.objects == {}


def test_r2_image_upload_serve_and_delete(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    png = _make_png((99, 102, 241))

    # Category image upload & serve
    r_cat = client.post(
        "/api/admin/categories",
        data={"name": "R2 Cat", "description": "R2 category"},
        files={"image": ("cat.png", png, "image/png")},
        headers=r2_test_env["csrf"],
    )
    assert r_cat.status_code == 201
    cat = r_cat.json()["category"]
    cat_key = f"images/{cat['image_filename']}"
    assert cat_key in fake_r2.objects

    r_img = client.get(cat["image_url"])
    assert r_img.status_code == 200
    assert r_img.headers["content-type"].startswith("image/png")
    assert len(r_img.content) > 0

    # Delete category -> R2 image deleted
    assert client.delete(f"/api/admin/categories/{cat['id']}", headers=r2_test_env["csrf"]).status_code == 200
    assert cat_key not in fake_r2.objects
    assert client.get(cat["image_url"]).status_code == 404

    # Gallery image upload & individual gallery delete
    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Gallery R2 Mod", "is_published": "true"},
        files=[("gallery_images", ("gal.png", png, "image/png"))],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod = r_up.json()["mod"]
    gal_item = mod["gallery"][0]
    gal_key = f"images/{gal_item['image_filename']}"
    assert gal_key in fake_r2.objects
    assert client.get(gal_item["image_url"]).status_code == 200

    assert client.delete(
        f"/api/admin/mods/{mod['id']}/gallery/{gal_item['id']}",
        headers=r2_test_env["csrf"],
    ).status_code == 200
    assert gal_key not in fake_r2.objects


def test_production_requires_r2_config_and_refuses_local_fallback(r2_test_env):
    # 1) Runtime check with IS_PRODUCTION=True and missing R2 vars must raise RuntimeError
    with patch.object(cfg, "IS_PRODUCTION", True), \
         patch.object(cfg, "R2_ENDPOINT_URL", ""), \
         patch.object(cfg, "R2_BUCKET_NAME", ""), \
         patch.object(cfg, "R2_ACCESS_KEY_ID", ""), \
         patch.object(cfg, "R2_SECRET_ACCESS_KEY", ""):
        raised = False
        try:
            r2_mod.is_r2_enabled()
        except RuntimeError:
            raised = True
        assert raised

    # 2) Partial R2 config in validate_config() must raise ValueError
    with patch.object(cfg, "R2_ENDPOINT_URL", "https://example.r2.cloudflarestorage.com"), \
         patch.object(cfg, "R2_BUCKET_NAME", ""), \
         patch.object(cfg, "R2_ACCESS_KEY_ID", "ak"), \
         patch.object(cfg, "R2_SECRET_ACCESS_KEY", "sk"):
        raised_partial = False
        try:
            cfg.validate_config()
        except ValueError:
            raised_partial = True
        assert raised_partial

    # 3) Real production app startup (TestClient triggers on_startup) without R2 must fail
    env = os.environ.copy()
    env["MCPE_ENV"] = "production"
    env["MCPE_SECRET_KEY"] = "K9mP2xQ7vL4nR8wZ1cB5tY0hJ6fD3sA9"
    env["MCPE_DB_PATH"] = str(r2_test_env["tmp_path"] / "prod_no_r2.db")
    for k in ("R2_ENDPOINT_URL", "R2_BUCKET_NAME", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        env.pop(k, None)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from fastapi.testclient import TestClient; import backend.main as m; TestClient(m.app).__enter__()",
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0


def test_local_disk_fallback_when_r2_unconfigured_in_dev(r2_test_env):
    with patch.object(cfg, "IS_PRODUCTION", False), \
         patch.object(cfg, "R2_ENDPOINT_URL", ""), \
         patch.object(cfg, "R2_BUCKET_NAME", ""), \
         patch.object(cfg, "R2_ACCESS_KEY_ID", ""), \
         patch.object(cfg, "R2_SECRET_ACCESS_KEY", ""):
        assert r2_mod.is_r2_enabled() is False
        client = r2_test_env["client"]
        mcaddon = _make_mcaddon()
        r_up = client.post(
            "/api/admin/mods",
            data={"title": "Local Fallback Mod", "is_published": "true"},
            files=[("mod_file", ("local.mcaddon", mcaddon, "application/octet-stream"))],
            headers=r2_test_env["csrf"],
        )
        assert r_up.status_code == 201
        mod = r_up.json()["mod"]
        assert (r2_test_env["mods_dir"] / mod["mod_filename"]).exists()
        r_dl = client.get(f"/api/mods/{mod['id']}/download")
        assert r_dl.status_code == 200 and r_dl.content == mcaddon


def test_large_file_streams_without_full_ram_buffering(r2_test_env):
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    # > 2.5 MB archive so multiple 1 MB UPLOAD_CHUNK_SIZE chunks are streamed
    payload = b"BedrockVaultStreamBlock" * 120_000  # ~2.76 MB raw -> compressible but multi-chunk on stream
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr("level.dat", payload)
    large_mod = buf.getvalue()
    assert len(large_mod) > cfg.UPLOAD_CHUNK_SIZE * 2

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Large Stream Mod", "is_published": "true"},
        files=[("mod_file", ("large.mcworld", large_mod, "application/octet-stream"))],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod = r_up.json()["mod"]

    # Verify upload_file received a real filesystem path (no BytesIO full buffering)
    assert len(fake_r2.upload_calls) == 1
    assert isinstance(fake_r2.upload_calls[0]["filename"], str)

    r_dl = client.get(f"/api/mods/{mod['id']}/download")
    assert r_dl.status_code == 200
    assert len(r_dl.content) == len(large_mod)
    assert fake_r2.last_stream_body is not None
    assert fake_r2.last_stream_body.iter_chunks_calls == [cfg.UPLOAD_CHUNK_SIZE]
    assert fake_r2.last_stream_body.closed



def test_production_startup_fails_with_environment_or_mcpe_env_without_r2(r2_test_env):
    for env_var in ("ENVIRONMENT", "MCPE_ENV"):
        env = os.environ.copy()
        env.pop("MCPE_ENV", None)
        env.pop("ENVIRONMENT", None)
        env[env_var] = "production"
        env["MCPE_SECRET_KEY"] = "K9mP2xQ7vL4nR8wZ1cB5tY0hJ6fD3sA9"
        env["MCPE_DB_PATH"] = str(r2_test_env["tmp_path"] / f"prod_no_r2_{env_var.lower()}.db")
        for k in ("R2_ENDPOINT_URL", "R2_BUCKET_NAME", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
            env.pop(k, None)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from fastapi.testclient import TestClient; import backend.main as m; TestClient(m.app).__enter__()",
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0, f"{env_var}=production without R2 should fail startup"


def test_outbox_delete_success_removes_queue_task(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    fake_r2 = r2_test_env["fake_r2"]
    fake_r2.objects["mods/mod_ok.mcaddon"] = {"body": b"123", "content_type": "application/octet-stream"}

    with db_mod.get_db() as conn:
        r2_mod.enqueue_r2_delete(conn, "mods/mod_ok.mcaddon", now=1_700_000_000)

    res = r2_mod.process_r2_delete_queue_batch(now=1_700_000_001)
    assert res == {"claimed": 1, "deleted": 1, "retried": 0}
    assert "mods/mod_ok.mcaddon" not in fake_r2.objects
    with db_mod.get_db() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM r2_delete_queue").fetchone()[0]
    assert cnt == 0


def test_outbox_delete_failure_keeps_task_and_sanitizes_error(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    fake_r2 = r2_test_env["fake_r2"]
    fake_r2.objects["mods/mod_fail.mcaddon"] = {"body": b"123", "content_type": "application/octet-stream"}
    fake_r2.fail_delete_keys.add("mods/mod_fail.mcaddon")

    t0 = 1_700_000_000
    with db_mod.get_db() as conn:
        r2_mod.enqueue_r2_delete(conn, "mods/mod_fail.mcaddon", now=t0)

    res = r2_mod.process_r2_delete_queue_batch(now=t0)
    assert res == {"claimed": 1, "deleted": 0, "retried": 1}
    assert "mods/mod_fail.mcaddon" in fake_r2.objects

    with db_mod.get_db() as conn:
        row = conn.execute("SELECT * FROM r2_delete_queue WHERE object_key = ?", ("mods/mod_fail.mcaddon",)).fetchone()
    assert row is not None
    assert row["attempts"] == 1
    assert row["next_attempt_at"] == t0 + r2_mod.compute_retry_delay(1)
    assert row["lease_until"] == 0
    assert "fake-secret-access-key-never-logged" not in row["last_error"]
    assert "ServiceUnavailable" in row["last_error"]


def test_outbox_retry_succeeds_and_removes_task_with_exponential_backoff(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    fake_r2 = r2_test_env["fake_r2"]
    fake_r2.objects["mods/mod_retry.mcaddon"] = {"body": b"123", "content_type": "application/octet-stream"}
    fake_r2.fail_delete_keys.add("mods/mod_retry.mcaddon")

    t0 = 1_700_000_000
    with db_mod.get_db() as conn:
        r2_mod.enqueue_r2_delete(conn, "mods/mod_retry.mcaddon", now=t0)

    # Attempt 1 fails -> backoff 15s
    assert r2_mod.process_r2_delete_queue_batch(now=t0)["retried"] == 1
    # Too early (t0 + 5) -> nothing claimed
    assert r2_mod.process_r2_delete_queue_batch(now=t0 + 5)["claimed"] == 0
    # Attempt 2 at t0 + 15 fails -> backoff 30s
    assert r2_mod.process_r2_delete_queue_batch(now=t0 + 15)["retried"] == 1
    with db_mod.get_db() as conn:
        row = conn.execute("SELECT attempts, next_attempt_at FROM r2_delete_queue WHERE object_key = ?", ("mods/mod_retry.mcaddon",)).fetchone()
    assert row["attempts"] == 2
    assert row["next_attempt_at"] == (t0 + 15) + 30

    # Clear failure -> Attempt 3 succeeds and removes task
    fake_r2.fail_delete_keys.discard("mods/mod_retry.mcaddon")
    res = r2_mod.process_r2_delete_queue_batch(now=t0 + 45)
    assert res == {"claimed": 1, "deleted": 1, "retried": 0}
    with db_mod.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM r2_delete_queue").fetchone()[0] == 0


def test_outbox_missing_object_completes_successfully(r2_test_env):
    r2_mod.stop_r2_delete_worker()

    # Override delete_object to raise NoSuchKey (404)
    def _raise_not_found(Bucket: str, Key: str):
        raise _FakeS3Error("NoSuchKey", 404, "Not found")

    with patch.object(r2_test_env["fake_r2"], "delete_object", side_effect=_raise_not_found):
        with db_mod.get_db() as conn:
            r2_mod.enqueue_r2_delete(conn, "mods/already_gone.mcaddon", now=1_700_000_000)
        res = r2_mod.process_r2_delete_queue_batch(now=1_700_000_000)

    assert res == {"claimed": 1, "deleted": 1, "retried": 0}
    with db_mod.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM r2_delete_queue").fetchone()[0] == 0


def test_outbox_client_creation_failure_keeps_task_and_returns_false(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    r2_mod.reset_r2_client_cache()

    with patch.object(r2_mod, "_create_s3_client", side_effect=RuntimeError("boto3 init error fake-secret-access-key-never-logged")):
        # delete_stored_object must catch client creation failure and return False cleanly
        assert r2_mod.delete_stored_object(r2_test_env["mods_dir"], cfg.R2_MODS_PREFIX, "mod_x.mcaddon") is False

        with db_mod.get_db() as conn:
            r2_mod.enqueue_r2_delete(conn, "mods/mod_x.mcaddon", now=1_700_000_000)
        res = r2_mod.process_r2_delete_queue_batch(now=1_700_000_000)

    assert res == {"claimed": 1, "deleted": 0, "retried": 1}
    with db_mod.get_db() as conn:
        row = conn.execute("SELECT attempts, last_error FROM r2_delete_queue WHERE object_key = ?", ("mods/mod_x.mcaddon",)).fetchone()
    assert row is not None and row["attempts"] == 1
    assert "RuntimeError" in row["last_error"]
    assert "fake-secret-access-key-never-logged" not in row["last_error"]


def test_mod_delete_enqueues_atomically_and_preserves_objects_on_db_error(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Atomic Delete Mod", "is_published": "true"},
        files=[
            ("cover_image", ("c.png", _make_png(), "image/png")),
            ("mod_file", ("a.mcaddon", _make_mcaddon(), "application/octet-stream")),
        ],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod = r_up.json()["mod"]
    mod_id = mod["id"]
    mod_key = f"mods/{mod['mod_filename']}"
    cover_key = f"images/{mod['cover_image']}"

    # 1) DB failure during DELETE FROM mods -> rollback must NOT enqueue deletes and MUST preserve R2 objects
    orig_get_db = main_mod.get_db
    from contextlib import contextmanager

    class _FailDeleteConn:
        def __init__(self, real):
            self._real = real

        def execute(self, sql, *args, **kwargs):
            if "DELETE FROM mods WHERE id" in sql:
                raise sqlite3.OperationalError("simulated delete failure")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    @contextmanager
    def _failing_del_db():
        with orig_get_db() as real:
            yield _FailDeleteConn(real)

    with patch.object(main_mod, "get_db", side_effect=_failing_del_db):
        try:
            client.delete(f"/api/admin/mods/{mod_id}", headers=r2_test_env["csrf"])
        except sqlite3.OperationalError:
            pass

    assert mod_key in fake_r2.objects
    assert cover_key in fake_r2.objects
    with db_mod.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM r2_delete_queue").fetchone()[0] == 0

    # 2) DB delete succeeds while R2 delete fails -> DB row gone, tasks remain in r2_delete_queue
    fake_r2.fail_delete = _FakeS3Error("InternalError", 500, "R2 down")
    r_del = client.delete(f"/api/admin/mods/{mod_id}", headers=r2_test_env["csrf"])
    assert r_del.status_code == 200
    with db_mod.get_db() as conn:
        q_keys = {r["object_key"] for r in conn.execute("SELECT object_key FROM r2_delete_queue").fetchall()}
    assert mod_key in q_keys and cover_key in q_keys


def test_mod_update_enqueues_old_objects_with_db_commit_and_retries_on_r2_error(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]

    r_up = client.post(
        "/api/admin/mods",
        data={"title": "Update Outbox Mod", "is_published": "true"},
        files=[("mod_file", ("v1.mcaddon", _make_mcaddon(), "application/octet-stream"))],
        headers=r2_test_env["csrf"],
    )
    assert r_up.status_code == 201
    mod = r_up.json()["mod"]
    old_key = f"mods/{mod['mod_filename']}"

    # Simulate R2 delete failure when updating to v2 -> DB commits, old_key stays queued
    fake_r2.fail_delete_keys.add(old_key)
    r_upd = client.put(
        f"/api/admin/mods/{mod['id']}",
        data={"title": "Update Outbox Mod v2"},
        files=[("mod_file", ("v2.mcaddon", _make_mcaddon("manifest.json", b'{"v":2}'), "application/octet-stream"))],
        headers=r2_test_env["csrf"],
    )
    assert r_upd.status_code == 200
    new_key = f"mods/{r_upd.json()['mod']['mod_filename']}"
    assert new_key in fake_r2.objects
    assert old_key in fake_r2.objects
    with db_mod.get_db() as conn:
        row = conn.execute("SELECT attempts FROM r2_delete_queue WHERE object_key = ?", (old_key,)).fetchone()
    assert row is not None and row["attempts"] == 1

    # Recover R2 and process after backoff -> old_key is removed
    fake_r2.fail_delete_keys.discard(old_key)
    with db_mod.get_db() as conn:
        conn.execute("UPDATE r2_delete_queue SET next_attempt_at = 0 WHERE object_key = ?", (old_key,))
    res = r2_mod.process_r2_delete_queue_batch()
    assert res["deleted"] == 1
    assert old_key not in fake_r2.objects


def test_category_and_gallery_delete_use_outbox_queue(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    client = r2_test_env["client"]
    fake_r2 = r2_test_env["fake_r2"]
    png = _make_png()

    r_cat = client.post(
        "/api/admin/categories",
        data={"name": "Outbox Cat", "description": "desc"},
        files={"image": ("cat.png", png, "image/png")},
        headers=r2_test_env["csrf"],
    )
    assert r_cat.status_code == 201
    cat = r_cat.json()["category"]
    cat_key = f"images/{cat['image_filename']}"

    r_mod = client.post(
        "/api/admin/mods",
        data={"title": "Outbox Gallery Mod", "is_published": "true"},
        files=[("gallery_images", ("gal.png", png, "image/png"))],
        headers=r2_test_env["csrf"],
    )
    assert r_mod.status_code == 201
    mod = r_mod.json()["mod"]
    gal = mod["gallery"][0]
    gal_key = f"images/{gal['image_filename']}"

    fake_r2.fail_delete_keys.update({cat_key, gal_key})
    assert client.delete(f"/api/admin/categories/{cat['id']}", headers=r2_test_env["csrf"]).status_code == 200
    assert client.delete(f"/api/admin/mods/{mod['id']}/gallery/{gal['id']}", headers=r2_test_env["csrf"]).status_code == 200

    with db_mod.get_db() as conn:
        q_keys = {r["object_key"] for r in conn.execute("SELECT object_key FROM r2_delete_queue").fetchall()}
    assert {cat_key, gal_key}.issubset(q_keys)

    fake_r2.fail_delete_keys.clear()
    with db_mod.get_db() as conn:
        conn.execute("UPDATE r2_delete_queue SET next_attempt_at = 0")
    res = r2_mod.process_r2_delete_queue_batch()
    assert res["deleted"] == 2
    assert cat_key not in fake_r2.objects and gal_key not in fake_r2.objects


def test_outbox_duplicate_enqueue_and_concurrent_worker_claim_are_safe(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    fake_r2 = r2_test_env["fake_r2"]
    keys = [f"mods/conc_{i}.mcaddon" for i in range(6)]
    for k in keys:
        fake_r2.objects[k] = {"body": b"x", "content_type": "application/octet-stream"}

    # Enqueue each key twice -> UNIQUE + ON CONFLICT DO NOTHING prevents duplicates
    with db_mod.get_db() as conn:
        for k in keys:
            r2_mod.enqueue_r2_delete(conn, k, now=1_700_000_000)
            r2_mod.enqueue_r2_delete(conn, k, now=1_700_000_000)
        total_rows = conn.execute("SELECT COUNT(*) FROM r2_delete_queue").fetchone()[0]
    assert total_rows == len(keys)

    n_workers = 4
    barrier = threading.Barrier(n_workers)
    results = []
    errors = []
    res_lock = threading.Lock()

    def worker():
        try:
            barrier.wait(timeout=10)
            r = r2_mod.process_r2_delete_queue_batch(batch_size=10, now=1_700_000_000)
            with res_lock:
                results.append(r)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    total_claimed = sum(r["claimed"] for r in results)
    total_deleted = sum(r["deleted"] for r in results)
    assert total_claimed == len(keys)
    assert total_deleted == len(keys)
    assert len(fake_r2.delete_calls) == len(keys)
    with db_mod.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM r2_delete_queue").fetchone()[0] == 0


def test_outbox_retry_uses_completion_time_when_r2_delete_exceeds_backoff(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    t0 = 1_700_050_000
    fake_now = [t0]

    with db_mod.get_db() as conn:
        r2_mod.enqueue_r2_delete(conn, "mods/slow_fail.mcaddon", now=t0)

    def _slow_failing_delete(Bucket: str, Key: str):
        fake_now[0] += 40  # R2 request takes 40s (> 15s initial backoff)
        raise _FakeS3Error("RequestTimeout", 504, "R2 timeout")

    with patch.object(r2_mod, "_now_ts", side_effect=lambda: fake_now[0]), \
         patch.object(r2_test_env["fake_r2"], "delete_object", side_effect=_slow_failing_delete):
        res = r2_mod.process_r2_delete_queue_batch()

    assert res == {"claimed": 1, "deleted": 0, "retried": 1}
    with db_mod.get_db() as conn:
        row = conn.execute(
            "SELECT attempts, next_attempt_at, updated_at FROM r2_delete_queue WHERE object_key = ?",
            ("mods/slow_fail.mcaddon",),
        ).fetchone()
    assert row["attempts"] == 1
    assert row["updated_at"] == t0 + 40
    # Must be computed from completion time (t0 + 40) + 15s, not batch start t0 + 15s
    assert row["next_attempt_at"] == (t0 + 40) + 15
    assert row["next_attempt_at"] > fake_now[0]


def test_outbox_stale_worker_success_cannot_delete_new_worker_task(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    t0 = 1_700_060_000
    with db_mod.get_db() as conn:
        r2_mod.enqueue_r2_delete(conn, "mods/race_ok.mcaddon", now=t0)

    # Worker A claims task
    claimed_a = r2_mod._claim_r2_delete_tasks(batch_size=10, lease_seconds=60, now=t0)
    assert len(claimed_a) == 1
    row_id_a, _, _, token_a, _ = claimed_a[0]

    # Lease expires -> Worker B claims the same task with a fresh lease_token
    claimed_b = r2_mod._claim_r2_delete_tasks(batch_size=10, lease_seconds=60, now=t0 + 61)
    assert len(claimed_b) == 1
    row_id_b, _, _, token_b, _ = claimed_b[0]
    assert row_id_a == row_id_b
    assert token_b != token_a

    # Stale Worker A finishes late with success -> must NOT delete Worker B's task
    del_a, ret_a = r2_mod._commit_r2_delete_results([(row_id_a, token_a)], [])
    assert (del_a, ret_a) == (0, 0)

    with db_mod.get_db() as conn:
        row = conn.execute("SELECT lease_token, lease_until FROM r2_delete_queue WHERE id = ?", (row_id_b,)).fetchone()
    assert row is not None
    assert row["lease_token"] == token_b
    assert row["lease_until"] == (t0 + 61) + 60

    # Active Worker B finishes -> deletes task cleanly
    del_b, ret_b = r2_mod._commit_r2_delete_results([(row_id_b, token_b)], [])
    assert (del_b, ret_b) == (1, 0)
    with db_mod.get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM r2_delete_queue").fetchone()[0] == 0


def test_outbox_stale_worker_failure_cannot_overwrite_new_worker_retry_state(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    t0 = 1_700_070_000
    with db_mod.get_db() as conn:
        r2_mod.enqueue_r2_delete(conn, "mods/race_fail.mcaddon", now=t0)

    claimed_a = r2_mod._claim_r2_delete_tasks(batch_size=10, lease_seconds=60, now=t0)
    row_id_a, _, _, token_a, _ = claimed_a[0]

    claimed_b = r2_mod._claim_r2_delete_tasks(batch_size=10, lease_seconds=60, now=t0 + 65)
    row_id_b, _, _, token_b, _ = claimed_b[0]

    # Stale Worker A finishes late with failure -> must NOT mutate attempts, next_attempt_at, or lease_token
    del_a, ret_a = r2_mod._commit_r2_delete_results(
        [],
        [(row_id_a, token_a, 1, t0 + 90, "StaleError", t0 + 75)],
    )
    assert (del_a, ret_a) == (0, 0)

    with db_mod.get_db() as conn:
        row = conn.execute("SELECT * FROM r2_delete_queue WHERE id = ?", (row_id_b,)).fetchone()
    assert row["attempts"] == 0
    assert row["next_attempt_at"] == t0
    assert row["lease_token"] == token_b
    assert row["lease_until"] == (t0 + 65) + 60
    assert row["last_error"] == ""


def test_outbox_non_owner_rejected_and_concurrent_claims_are_exclusive(r2_test_env):
    r2_mod.stop_r2_delete_worker()
    t0 = 1_700_080_000
    with db_mod.get_db() as conn:
        r2_mod.enqueue_r2_delete(conn, "mods/exclusive.mcaddon", now=t0)

    # 4 concurrent workers try to claim the same single task simultaneously
    n_workers = 4
    barrier = threading.Barrier(n_workers)
    claimed_batches = []
    lock = threading.Lock()

    def _claim_worker():
        barrier.wait(timeout=10)
        batch = r2_mod._claim_r2_delete_tasks(batch_size=10, lease_seconds=60, now=t0)
        with lock:
            claimed_batches.append(batch)

    threads = [threading.Thread(target=_claim_worker) for _ in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    all_claims = [item for b in claimed_batches for item in b]
    assert len(all_claims) == 1
    row_id, _, _, valid_token, _ = all_claims[0]

    # Non-owner with wrong token cannot delete or update
    assert r2_mod._commit_r2_delete_results([(row_id, "wrong-lease-token")], []) == (0, 0)
    assert r2_mod._commit_r2_delete_results([], [(row_id, "wrong-lease-token", 99, t0 + 999, "Hack", t0)]) == (0, 0)

    with db_mod.get_db() as conn:
        row = conn.execute("SELECT attempts, lease_token FROM r2_delete_queue WHERE id = ?", (row_id,)).fetchone()
    assert row["attempts"] == 0 and row["lease_token"] == valid_token


def test_r2_delete_queue_legacy_migration_adds_lease_token(r2_test_env):
    legacy_db = r2_test_env["tmp_path"] / "legacy_outbox.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.execute(
        """
        CREATE TABLE r2_delete_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            object_key TEXT NOT NULL UNIQUE,
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at INTEGER NOT NULL DEFAULT 0,
            lease_until INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO r2_delete_queue (object_key, attempts, next_attempt_at, lease_until, last_error, created_at, updated_at) "
        "VALUES ('mods/legacy.mcaddon', 2, 100, 0, 'OldErr', 50, 60)"
    )
    conn.commit()
    conn.close()

    with patch.object(db_mod, "DB_PATH", legacy_db):
        db_mod.init_db()
        with db_mod.get_db() as c2:
            cols = {r[1] for r in c2.execute("PRAGMA table_info(r2_delete_queue)").fetchall()}
            assert "lease_token" in cols
            row = c2.execute("SELECT * FROM r2_delete_queue WHERE object_key = 'mods/legacy.mcaddon'").fetchone()
            assert row is not None and row["attempts"] == 2 and row["lease_token"] == ""

if __name__ == "__main__":
    test_fns = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    random.shuffle(test_fns)
    for fn in test_fns:
        tmp_dir = Path(tempfile.mkdtemp(prefix="mcpe_r2_iso_"))
        gen = r2_test_env(tmp_dir)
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

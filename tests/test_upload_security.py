import concurrent.futures
import io
import os
import random
import shutil
import sqlite3
import stat as py_stat
import struct
import subprocess
import sys
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch

try:
    import pytest
except ImportError:  # pragma: no cover - fallback only when pytest is absent
    class _PytestShim:
        @staticmethod
        def fixture(fn):
            return fn

    pytest = _PytestShim()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import backend.config as cfg
import backend.main as main_mod
from backend.database import init_db
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image


@pytest.fixture
def isolated_env(tmp_path):
    """Function-scoped fixture creating an isolated DB, storage, and TestClient per test."""
    db_path = tmp_path / "test.db"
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
        "cfg_mods": cfg.MODS_STORAGE_DIR,
        "cfg_imgs": cfg.IMAGES_STORAGE_DIR,
        "main_mods": main_mod.MODS_STORAGE_DIR,
        "main_imgs": main_mod.IMAGES_STORAGE_DIR,
        "cfg_user": cfg.ADMIN_USERNAME,
        "cfg_mail": cfg.ADMIN_EMAIL,
        "cfg_pass": cfg.ADMIN_PASSWORD,
    }

    try:
        os.environ["MCPE_DB_PATH"] = str(db_path)
        os.environ["MCPE_ADMIN_USERNAME"] = "secadmin"
        os.environ["MCPE_ADMIN_EMAIL"] = "secadmin@bedrockvault.local"
        os.environ["MCPE_ADMIN_PASSWORD"] = "SecAdminPass!2026"

        cfg.DB_PATH = db_path
        cfg.MODS_STORAGE_DIR = mods_dir
        cfg.IMAGES_STORAGE_DIR = images_dir
        main_mod.MODS_STORAGE_DIR = mods_dir
        main_mod.IMAGES_STORAGE_DIR = images_dir
        cfg.ADMIN_USERNAME = "secadmin"
        cfg.ADMIN_EMAIL = "secadmin@bedrockvault.local"
        cfg.ADMIN_PASSWORD = "SecAdminPass!2026"

        with patch("backend.database.DB_PATH", db_path), \
             patch("backend.database.ADMIN_USERNAME", "secadmin"), \
             patch("backend.database.ADMIN_EMAIL", "secadmin@bedrockvault.local"), \
             patch("backend.database.ADMIN_PASSWORD", "SecAdminPass!2026"):
            init_db()
            with TestClient(main_mod.app) as client:
                r_login = client.post(
                    "/api/auth/admin-login",
                    json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
                )
                assert r_login.status_code == 200, r_login.text
                csrf = {"X-CSRF-Token": client.cookies.get("mcpe_csrf", "")}
                yield {
                    "client": client,
                    "csrf": csrf,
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
        cfg.MODS_STORAGE_DIR = orig["cfg_mods"]
        cfg.IMAGES_STORAGE_DIR = orig["cfg_imgs"]
        main_mod.MODS_STORAGE_DIR = orig["main_mods"]
        main_mod.IMAGES_STORAGE_DIR = orig["main_imgs"]
        cfg.ADMIN_USERNAME = orig["cfg_user"]
        cfg.ADMIN_EMAIL = orig["cfg_mail"]
        cfg.ADMIN_PASSWORD = orig["cfg_pass"]


def _upload(env: dict, title: str, filename: str, content: bytes, field: str = "mod_file", mime: str = "application/octet-stream"):
    return env["client"].post(
        "/api/admin/mods",
        data={"title": title, "is_published": "true"},
        files=[(field, (filename, content, mime))],
        headers=env["csrf"],
    )


def _make_valid_zip(entries: dict[str, bytes] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in (entries or {"manifest.json": b'{"format_version": 2}'}).items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_encrypted_flag_zip() -> bytes:
    raw = bytearray(_make_valid_zip({"manifest.json": b"secret"}))
    raw[6] |= 0x01
    cd_idx = raw.find(b"PK\x01\x02")
    if cd_idx != -1:
        raw[cd_idx + 8] |= 0x01
    return bytes(raw)


def _make_spoofed_size_zip(claimed_size: int = 5, actual_size: int = 200, incompressible: bool = False) -> bytes:
    payload = os.urandom(actual_size) if incompressible else (b"A" * actual_size)
    raw = bytearray(_make_valid_zip({"manifest.json": payload}))
    struct.pack_into("<I", raw, 22, claimed_size)
    cd_idx = raw.find(b"PK\x01\x02")
    assert cd_idx != -1
    struct.pack_into("<I", raw, cd_idx + 24, claimed_size)
    return bytes(raw)


def _make_multi_spoofed_size_zip(entries_actual_sizes: list[int], claimed_each: int = 10) -> bytes:
    entries = {f"part_{i}.bin": os.urandom(sz) for i, sz in enumerate(entries_actual_sizes)}
    raw = bytearray(_make_valid_zip(entries))
    pos = 0
    while True:
        lh = raw.find(b"PK\x03\x04", pos)
        if lh == -1:
            break
        struct.pack_into("<I", raw, lh + 22, claimed_each)
        pos = lh + 4
    pos = 0
    while True:
        cd = raw.find(b"PK\x01\x02", pos)
        if cd == -1:
            break
        struct.pack_into("<I", raw, cd + 24, claimed_each)
        pos = cd + 4
    return bytes(raw)


def _make_png_bytes(width: int = 120, height: int = 80, color=(37, 99, 235)) -> bytes:
    im = Image.new("RGB", (width, height), color=color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_huge_pixel_png_bytes() -> bytes:
    im = Image.new("1", (9000, 9000), 0)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_gif_bytes(width: int = 64, height: int = 64, n_frames: int = 1) -> bytes:
    buf = io.BytesIO()
    if n_frames <= 1:
        im = Image.new("P", (width, height), 1)
        im.save(buf, format="GIF")
    else:
        frames = []
        for i in range(n_frames):
            f = Image.new("P", (width, height), 0)
            f.putpixel((i % width, (i * 3) % height), (i % 200) + 1)
            frames.append(f)
        frames[0].save(
            buf,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=50,
            loop=0,
        )
    return buf.getvalue()


def _assert_no_temp_files(env: dict) -> None:
    leftovers = [
        p.name
        for d in (env["mods_dir"], env["images_dir"])
        for p in d.iterdir()
        if p.name.startswith(".tmp_") or p.name.startswith(".reenc_")
    ]
    assert not leftovers, f"Temporary files leaked: {leftovers}"


# --- Isolated, Order-Independent Pytest Functions ---

def test_valid_mcpack_upload(isolated_env):
    r = _upload(isolated_env, "Valid Mcpack", "pack.mcpack", _make_valid_zip())
    assert r.status_code == 201
    assert r.json()["mod"]["mod_file_ext"] == ".mcpack"


def test_valid_mcaddon_upload_and_download(isolated_env):
    data = _make_valid_zip({"behavior/manifest.json": b"{}", "resource/manifest.json": b"{}"})
    r = _upload(isolated_env, "Valid Mcaddon", "addon.mcaddon", data)
    assert r.status_code == 201
    mod_id = r.json()["mod"]["id"]
    dl = isolated_env["client"].get(f"/api/mods/{mod_id}/download", follow_redirects=False)
    assert dl.status_code == 200
    assert dl.content == data


def test_valid_mcworld_upload(isolated_env):
    r = _upload(isolated_env, "Valid Mcworld", "world.mcworld", _make_valid_zip({"level.dat": b"bedrock"}))
    assert r.status_code == 201
    assert r.json()["mod"]["mod_file_ext"] == ".mcworld"


def test_valid_zip_upload(isolated_env):
    r = _upload(isolated_env, "Valid Zip", "modpack.zip", _make_valid_zip())
    assert r.status_code == 201
    assert r.json()["mod"]["mod_file_ext"] == ".zip"


def test_disallowed_extensions_rejected_with_415(isolated_env):
    r_exe = _upload(isolated_env, "Bad Ext", "evil.exe", b"MZ\x90\x00")
    r_svg = _upload(isolated_env, "Bad Img Ext", "xss.svg", b"<svg onload=alert(1)></svg>", field="cover_image", mime="image/svg+xml")
    assert r_exe.status_code == 415
    assert r_svg.status_code == 415


def test_non_zip_with_mcpack_extension_rejected(isolated_env):
    r = _upload(isolated_env, "Fake Mcpack", "fake.mcpack", b"#!/bin/sh\necho pwned")
    assert r.status_code == 400


def test_corrupt_zip_rejected(isolated_env):
    corrupt = bytearray(_make_valid_zip({"manifest.json": b"hello world"}))
    corrupt[-10] ^= 0xFF
    r = _upload(isolated_env, "Corrupt Zip", "corrupt.zip", bytes(corrupt))
    assert r.status_code == 400


def test_zip_bomb_high_compression_ratio_rejected(isolated_env):
    bomb_data = _make_valid_zip({"zeros.bin": b"\x00" * (4 * 1024 * 1024)})
    r = _upload(isolated_env, "Zip Bomb", "bomb.mcaddon", bomb_data)
    assert r.status_code == 400


def test_zip_path_traversal_rejected(isolated_env):
    r = _upload(isolated_env, "Traversal Zip", "trav.mcpack", _make_valid_zip({"../../evil.txt": b"x"}))
    assert r.status_code == 400


def test_zip_absolute_and_windows_drive_paths_rejected(isolated_env):
    r_abs = _upload(isolated_env, "Abs Path Zip", "abs.mcpack", _make_valid_zip({"/etc/passwd": b"root"}))
    r_win = _upload(isolated_env, "Win Drive Zip", "win.mcpack", _make_valid_zip({"C:\\Windows\\win.ini": b"x"}))
    assert r_abs.status_code == 400
    assert r_win.status_code == 400


def test_encrypted_zip_rejected(isolated_env):
    r = _upload(isolated_env, "Encrypted Zip", "enc.zip", _make_encrypted_flag_zip())
    assert r.status_code == 400


def test_oversize_upload_rejected_with_413(isolated_env):
    r = _upload(isolated_env, "Oversize Img", "big.png", b"A" * (15 * 1024 * 1024 + 1024), field="cover_image", mime="image/png")
    assert r.status_code == 413


def test_empty_file_rejected(isolated_env):
    r = _upload(isolated_env, "Empty Mod", "empty.mcaddon", b"")
    assert r.status_code == 400


def test_corrupt_image_rejected(isolated_env):
    r = _upload(isolated_env, "Corrupt Img", "broken.png", b"\x89PNG\r\n\x1a\nCORRUPT", field="cover_image", mime="image/png")
    assert r.status_code == 400


def test_fake_image_extension_rejected(isolated_env):
    r_html = _upload(isolated_env, "Fake PNG", "xss.png", b"<script>alert(1)</script>", field="cover_image", mime="image/png")
    r_mismatch = _upload(isolated_env, "PNG as JPG", "photo.jpg", _make_png_bytes(), field="cover_image", mime="image/jpeg")
    assert r_html.status_code == 400
    assert r_mismatch.status_code == 400


def test_excessive_pixel_dimensions_image_rejected(isolated_env):
    r = _upload(isolated_env, "Huge Pixel PNG", "huge_dim.png", _make_huge_pixel_png_bytes(), field="cover_image", mime="image/png")
    assert r.status_code == 400


def test_concurrent_mod_uploads(isolated_env):
    barrier = threading.Barrier(5)

    def do_up(idx: int):
        with TestClient(main_mod.app) as t_client:
            r_in = t_client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "SecAdminPass!2026"})
            assert r_in.status_code == 200
            csrf = {"X-CSRF-Token": t_client.cookies.get("mcpe_csrf", "")}
            barrier.wait(timeout=10)
            return t_client.post(
                "/api/admin/mods",
                data={"title": f"Concurrent Mod {idx}", "is_published": "true"},
                files=[("mod_file", (f"mod_{idx}.mcpack", _make_valid_zip({f"file_{idx}.json": b"{}"}), "application/octet-stream"))],
                headers=csrf,
            )

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        resps = list(pool.map(do_up, range(5)))
    assert all(r.status_code == 201 for r in resps)
    assert len({r.json()["mod"]["mod_filename"] for r in resps}) == 5


def test_concurrent_image_uploads_and_pillow_global_invariant(isolated_env):
    observed_values = []
    lock = threading.Lock()
    expected = cfg.MAX_IMAGE_PIXELS
    barrier = threading.Barrier(6)

    def do_img_up(idx: int):
        with TestClient(main_mod.app) as t_client:
            r_in = t_client.post("/api/auth/admin-login", json={"identifier": "secadmin", "password": "SecAdminPass!2026"})
            assert r_in.status_code == 200
            csrf = {"X-CSRF-Token": t_client.cookies.get("mcpe_csrf", "")}
            with lock:
                observed_values.append(Image.MAX_IMAGE_PIXELS)
            barrier.wait(timeout=10)
            if idx % 2 == 0:
                res = t_client.post(
                    "/api/admin/mods",
                    data={"title": f"Concurrent Img {idx}", "is_published": "true"},
                    files=[("cover_image", (f"cov_{idx}.png", _make_png_bytes(100, 100, (idx * 30 % 255, 120, 220)), "image/png"))],
                    headers=csrf,
                )
                kind = "ok"
            else:
                res = t_client.post(
                    "/api/admin/mods",
                    data={"title": f"Concurrent Bomb {idx}", "is_published": "true"},
                    files=[("cover_image", (f"bomb_{idx}.png", _make_huge_pixel_png_bytes(), "image/png"))],
                    headers=csrf,
                )
                kind = "bomb"
            with lock:
                observed_values.append(Image.MAX_IMAGE_PIXELS)
            return (kind, res)

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(do_img_up, i) for i in range(6)]
        while not all(f.done() for f in futs):
            with lock:
                observed_values.append(Image.MAX_IMAGE_PIXELS)
        results = [f.result() for f in futs]

    for kind, res in results:
        assert res.status_code == (201 if kind == "ok" else 400)
    assert all(v == expected for v in observed_values)
    assert Image.MAX_IMAGE_PIXELS == expected
    _assert_no_temp_files(isolated_env)


def test_static_gif_allowed_and_reencoded(isolated_env):
    r = _upload(isolated_env, "Static GIF", "static.gif", _make_gif_bytes(64, 64, n_frames=1), field="cover_image", mime="image/gif")
    assert r.status_code == 201
    assert r.json()["mod"]["cover_image_url"] is not None


def test_animated_gif_rejected(isolated_env):
    r = _upload(isolated_env, "Animated GIF", "anim.gif", _make_gif_bytes(32, 32, n_frames=3), field="cover_image", mime="image/gif")
    assert r.status_code == 400


def test_zip_legitimate_nested_dirs_and_zero_byte_entry_allowed(isolated_env):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pack/", b"")
        zf.writestr("pack/a.txt", b"hello")
        zf.writestr("pack/b.txt", b"world")
        zf.writestr("pack/.gitkeep", b"")
    r = _upload(isolated_env, "Legit Dirs", "legit.mcpack", buf.getvalue())
    assert r.status_code == 201


def test_zip_same_folder_repeated_rejected(isolated_env):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pack/", b"")
        zf.writestr("pack/", b"")
        zf.writestr("pack/a.txt", b"hello")
    r = _upload(isolated_env, "Same Dir Repeated", "samedir.zip", buf.getvalue())
    assert r.status_code == 400


def test_zip_folder_case_collision_rejected(isolated_env):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("pack/", b"")
        zf.writestr("Pack/", b"")
        zf.writestr("pack/a.txt", b"hello")
    r = _upload(isolated_env, "Dir Case Collision", "dupdir.zip", buf.getvalue())
    assert r.status_code == 400


def test_zip_unicode_normalized_folder_collision_rejected(isolated_env):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("caf\u00e9/", b"")
        zf.writestr("cafe\u0301/", b"")
        zf.writestr("caf\u00e9/a.txt", b"hello")
    r = _upload(isolated_env, "Unicode Dir Collision", "unidir.zip", buf.getvalue())
    assert r.status_code == 400


def test_zip_file_collides_with_parent_folder_rejected(isolated_env):
    r_fd = _upload(isolated_env, "File Parent Collision", "fd.zip", _make_valid_zip({"pack": b"1", "pack/a.txt": b"2"}))
    r_df = _upload(isolated_env, "Parent File Collision", "df.zip", _make_valid_zip({"pack/a.txt": b"2", "pack": b"1"}))
    assert r_fd.status_code == 400
    assert r_df.status_code == 400


def test_zip_special_symlink_entry_rejected(isolated_env):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zi = zipfile.ZipInfo("evil_link")
        zi.create_system = 3
        zi.external_attr = (py_stat.S_IFLNK | 0o777) << 16
        zf.writestr(zi, b"/etc/passwd")
    r = _upload(isolated_env, "Symlink Zip", "symlink.mcpack", buf.getvalue())
    assert r.status_code == 400


def test_zip_unsupported_compression_method_rejected_cleanly(isolated_env):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_BZIP2) as zf:
        zf.writestr("manifest.json", b'{"format_version": 2}')
    r = _upload(isolated_env, "Bzip2 Zip", "bzip2.zip", buf.getvalue())
    assert r.status_code == 400


def test_atomic_move_no_overwrite_refuses_existing_target(isolated_env):
    from backend.utils import atomic_move_no_overwrite

    src = isolated_env["tmp_path"] / "atomic_src.txt"
    dst = isolated_env["tmp_path"] / "atomic_dst.txt"
    src.write_bytes(b"new")
    dst.write_bytes(b"existing")
    raised = False
    try:
        atomic_move_no_overwrite(src, dst)
    except HTTPException as exc:
        raised = exc.status_code == 500
    assert raised
    assert dst.read_bytes() == b"existing"


def test_zip_max_entries_limit_rejected(isolated_env):
    entries = {f"f_{i}.txt": b"x" for i in range(6)}
    with patch.object(cfg, "ZIP_MAX_ENTRIES", 5):
        r = _upload(isolated_env, "Too Many Entries", "entries.zip", _make_valid_zip(entries))
    assert r.status_code == 400


def test_zip_total_uncompressed_size_limit_rejected(isolated_env):
    entries = {"a.bin": os.urandom(3000), "b.bin": os.urandom(3000)}
    with patch.object(cfg, "ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE", 5000):
        r = _upload(isolated_env, "Total Size Over", "total.zip", _make_valid_zip(entries))
    assert r.status_code == 400


def test_zip_single_file_size_limit_rejected(isolated_env):
    entries = {"big.bin": os.urandom(4000)}
    with patch.object(cfg, "ZIP_MAX_SINGLE_FILE_SIZE", 2000):
        r = _upload(isolated_env, "Single Size Over", "single.zip", _make_valid_zip(entries))
    assert r.status_code == 400


def test_zip_small_file_compression_ratio_bomb_rejected(isolated_env):
    # < 64 KB entry (20,000 zero bytes) still triggers > 100:1 compression ratio check
    small_bomb = _make_valid_zip({"small_zeros.bin": b"\x00" * 20_000})
    r = _upload(isolated_env, "Small Zip Bomb", "small_bomb.mcpack", small_bomb)
    assert r.status_code == 400
    assert "sıkıştırılmış" in r.json()["detail"].lower()


def test_zip_spoofed_or_inconsistent_metadata_rejected(isolated_env):
    r = _upload(isolated_env, "Spoofed Meta Zip", "spoof.mcpack", _make_spoofed_size_zip(claimed_size=500, actual_size=200, incompressible=True))
    assert r.status_code == 400
    assert "metadata boyutu" in r.json()["detail"].lower()


def test_zip_real_spoofed_small_metadata_rejected_by_crc_and_truncation(isolated_env):
    # Real ZIP with claimed_size=10 and 150,000-byte deflate stream:
    # CPython ZipExtFile caps read at claimed_size=10 and raises BadZipFile (Bad CRC-32).
    spoofed_large = _make_spoofed_size_zip(claimed_size=10, actual_size=150_000, incompressible=True)
    with patch.object(cfg, "ZIP_MAX_SINGLE_FILE_SIZE", 70_000):
        r = _upload(isolated_env, "Spoofed Real Zip", "real_spoof.mcpack", spoofed_large)
    assert r.status_code == 400
    assert "geçersiz veya bozuk mod arşivi" in r.json()["detail"].lower()


def test_zip_actual_uncompressed_data_limit_enforced_despite_small_metadata(isolated_env):
    # Defense-in-depth: even if a stream yields > ZIP_MAX_SINGLE_FILE_SIZE bytes while
    # header metadata claims only 10 bytes, the streaming counter (entry_actual) must reject it
    # before reaching the metadata-mismatch check.
    valid_zip = _make_valid_zip({"manifest.json": b"0123456789"})
    chunks = [b"x" * 40_000, b"y" * 40_000, b""]

    class _FakeStream:
        def __init__(self):
            self._idx = 0
        def __enter__(self):
            return self
        def __exit__(self, exc_type, exc, tb):
            return False
        def read(self, _n=-1):
            val = chunks[self._idx]
            if self._idx < len(chunks) - 1:
                self._idx += 1
            return val

    with patch.object(cfg, "ZIP_MAX_SINGLE_FILE_SIZE", 70_000), \
         patch("zipfile.ZipFile.open", return_value=_FakeStream()):
        r = _upload(isolated_env, "Spoofed Large Stream", "stream_bomb.mcpack", valid_zip)
    assert r.status_code == 400
    assert "gerçek boyutu tekil sınırı aşıyor" in r.json()["detail"].lower()


def test_zip_actual_total_uncompressed_data_limit_enforced_during_streaming(isolated_env):
    # Defense-in-depth: two entries each claiming 10 bytes in metadata, but streaming 50,000 bytes
    # each (total 100,000 > 80,000 limit) must be caught by actual_total_uncompressed.
    valid_zip = _make_valid_zip({"a.bin": os.urandom(50_000), "b.bin": b"0123456789"})

    class _FakeStream:
        def __init__(self, payload: bytes):
            self._buf = io.BytesIO(payload)
        def __enter__(self):
            return self
        def __exit__(self, exc_type, exc, tb):
            return False
        def read(self, n=-1):
            return self._buf.read(n)

    def _fake_open(_self, _info, _mode="r"):
        return _FakeStream(b"z" * 50_000)

    with patch.object(cfg, "ZIP_MAX_SINGLE_FILE_SIZE", 70_000), \
         patch.object(cfg, "ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE", 80_000), \
         patch("zipfile.ZipFile.open", new=_fake_open):
        r = _upload(isolated_env, "Spoofed Total Stream", "total_stream_bomb.mcpack", valid_zip)
    assert r.status_code == 400
    assert "gerçek açılmış toplam boyutu sınırı aşıyor" in r.json()["detail"].lower()


def test_temp_files_cleaned_after_failed_uploads(isolated_env):
    assert _upload(isolated_env, "Fail 1", "bad.mcpack", b"not-a-zip").status_code == 400
    assert _upload(isolated_env, "Fail 2", "bad.png", b"<script>x</script>", field="cover_image", mime="image/png").status_code == 400
    assert _upload(isolated_env, "Fail 3", "huge.png", b"A" * (15 * 1024 * 1024 + 512), field="cover_image", mime="image/png").status_code == 413
    assert _upload(isolated_env, "Fail 4", "trav.zip", _make_valid_zip({"../x": b"1"})).status_code == 400
    _assert_no_temp_files(isolated_env)


def test_production_requires_secret_key(isolated_env):
    prod_tmp = isolated_env["tmp_path"] / "prod_cfg_missing"
    prod_tmp.mkdir()
    with patch.object(cfg, "IS_PRODUCTION", True), patch.dict(os.environ, {"MCPE_SECRET_KEY": ""}, clear=False):
        raised = False
        try:
            cfg.load_secret_key(prod_tmp)
        except RuntimeError:
            raised = True
        assert raised
        assert not (prod_tmp / ".secret_key").exists()


def test_production_accepts_env_secret_key_without_file(isolated_env):
    prod_tmp = isolated_env["tmp_path"] / "prod_cfg_ok"
    prod_tmp.mkdir()
    with patch.object(cfg, "IS_PRODUCTION", True), patch.dict(os.environ, {"MCPE_SECRET_KEY": "K9mP2xQ7vL4nR8wZ1cB5tY0hJ6fD3sA9"}, clear=False):
        assert cfg.load_secret_key(prod_tmp) == "K9mP2xQ7vL4nR8wZ1cB5tY0hJ6fD3sA9"
        assert not (prod_tmp / ".secret_key").exists()


def test_config_rejects_zero_or_negative_limits(isolated_env):
    for field in (
        "UPLOAD_CHUNK_SIZE",
        "MAX_MOD_FILE_SIZE",
        "MAX_IMAGE_FILE_SIZE",
        "MAX_IMAGE_PIXELS",
        "ZIP_MAX_ENTRIES",
        "ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE",
        "ZIP_MAX_SINGLE_FILE_SIZE",
        "ZIP_MAX_COMPRESSION_RATIO",
    ):
        for bad_val in (0, -1):
            with patch.object(cfg, field, bad_val):
                raised = False
                try:
                    cfg.validate_config()
                except ValueError:
                    raised = True
                assert raised, f"{field}={bad_val} should raise ValueError"


def test_zip_max_total_uncompressed_size_default_is_1gb(isolated_env):
    assert cfg.ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE == 1 * 1024 * 1024 * 1024


def _make_exact_size_zip(target_size: int) -> bytes:
    base = _make_valid_zip({"manifest.json": b'{"format_version": 2}'})
    if len(base) > target_size:
        raise ValueError(f"Base zip ({len(base)}) exceeds target_size ({target_size})")
    pad_len = target_size - len(base)
    buf = io.BytesIO(base)
    with zipfile.ZipFile(buf, "a", zipfile.ZIP_DEFLATED) as zf:
        zf.comment = b"P" * pad_len
    result = buf.getvalue()
    assert len(result) == target_size, f"Expected {target_size}, got {len(result)}"
    return result


def test_production_subprocess_fails_without_secret_key(isolated_env):
    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["MCPE_ENV"] = "production"
    env["MCPE_SECRET_KEY"] = ""
    env["MCPE_DB_PATH"] = str(isolated_env["tmp_path"] / "sub_prod_fail.db")
    proc = subprocess.run(
        [sys.executable, "-c", "import backend.main"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "MCPE_SECRET_KEY" in (proc.stderr + proc.stdout)


def test_production_subprocess_succeeds_with_valid_secret_key(isolated_env):
    repo_root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    env["MCPE_ENV"] = "production"
    env["MCPE_SECRET_KEY"] = "K9mP2xQ7vL4nR8wZ1cB5tY0hJ6fD3sA9"
    env["MCPE_DB_PATH"] = str(isolated_env["tmp_path"] / "sub_prod_ok.db")
    proc = subprocess.run(
        [sys.executable, "-c", "import backend.main; print('OK')"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_invalid_config_subprocess_refuses_startup(isolated_env):
    repo_root = Path(__file__).resolve().parent.parent
    for key, val in (
        ("MCPE_MAX_MOD_FILE_SIZE", "0"),
        ("MCPE_ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE", "-1"),
        ("MCPE_UPLOAD_CHUNK_SIZE", "0"),
    ):
        env = os.environ.copy()
        env[key] = val
        proc = subprocess.run(
            [sys.executable, "-c", "import backend.config"],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode != 0, f"{key}={val} should fail startup"
        assert "pozitif olmalıdır" in (proc.stderr + proc.stdout)


def test_mod_file_size_limit_exact_below_and_over_413(isolated_env):
    limit = 8192
    below_zip = _make_exact_size_zip(limit - 1)
    exact_zip = _make_exact_size_zip(limit)
    over_zip = _make_exact_size_zip(limit + 1)

    with patch.object(cfg, "MAX_MOD_FILE_SIZE", limit), patch.object(main_mod, "MAX_MOD_FILE_SIZE", limit):
        r_below = _upload(isolated_env, "Below Limit Mod", "below.mcpack", below_zip)
        assert r_below.status_code == 201, r_below.text

        r_exact = _upload(isolated_env, "Exact Limit Mod", "exact.mcpack", exact_zip)
        assert r_exact.status_code == 201, r_exact.text

        r_over = _upload(isolated_env, "Over Limit Mod", "over.mcpack", over_zip)
        assert r_over.status_code == 413, r_over.text
        assert "çok büyük" in r_over.json()["detail"].lower()

    _assert_no_temp_files(isolated_env)


def test_thumbnail_image_upload_and_invalid_rejected(isolated_env):
    r_ok = _upload(
        isolated_env,
        "Thumb OK",
        "thumb.png",
        _make_png_bytes(64, 64),
        field="thumbnail_image",
        mime="image/png",
    )
    assert r_ok.status_code == 201, r_ok.text
    thumb_url = r_ok.json()["mod"]["thumbnail_image_url"]
    assert thumb_url and "/api/media/images/thumb_" in thumb_url
    assert isolated_env["client"].get(thumb_url).status_code == 200

    r_bad = _upload(
        isolated_env,
        "Thumb Bad",
        "thumb_bad.png",
        b"not-an-image",
        field="thumbnail_image",
        mime="image/png",
    )
    assert r_bad.status_code == 400
    _assert_no_temp_files(isolated_env)


def test_multiple_gallery_images_upload_and_serve(isolated_env):
    files = [
        ("gallery_images", ("g1.png", _make_png_bytes(40, 40, (255, 0, 0)), "image/png")),
        ("gallery_images", ("g2.png", _make_png_bytes(40, 40, (0, 255, 0)), "image/png")),
        ("gallery_images", ("g3.png", _make_png_bytes(40, 40, (0, 0, 255)), "image/png")),
    ]
    r = isolated_env["client"].post(
        "/api/admin/mods",
        data={"title": "Multi Gallery Mod", "is_published": "true"},
        files=files,
        headers=isolated_env["csrf"],
    )
    assert r.status_code == 201, r.text
    gallery = r.json()["mod"]["gallery"]
    assert len(gallery) == 3
    for item in gallery:
        assert isolated_env["client"].get(item["image_url"]).status_code == 200


def test_gallery_mid_upload_failure_cleans_up_saved_files(isolated_env):
    # 1) Create mod with valid cover + valid gallery[0] + invalid gallery[1] -> full rollback
    files_create = [
        ("cover_image", ("c1.png", _make_png_bytes(32, 32), "image/png")),
        ("thumbnail_image", ("t1.png", _make_png_bytes(32, 32), "image/png")),
        ("gallery_images", ("g1.png", _make_png_bytes(32, 32), "image/png")),
        ("gallery_images", ("g2_bad.png", b"corrupt-png", "image/png")),
        ("gallery_images", ("g3.png", _make_png_bytes(32, 32), "image/png")),
    ]
    r_create = isolated_env["client"].post(
        "/api/admin/mods",
        data={"title": "Gallery Rollback Create", "is_published": "true"},
        files=files_create,
        headers=isolated_env["csrf"],
    )
    assert r_create.status_code == 400
    assert list(isolated_env["images_dir"].iterdir()) == []

    # 2) Update existing mod: valid gallery[0] + invalid gallery[1] -> newly saved files rolled back
    r_seed = _upload(isolated_env, "Seed Mod", "seed.png", _make_png_bytes(32, 32), field="cover_image", mime="image/png")
    assert r_seed.status_code == 201
    mod_id = r_seed.json()["mod"]["id"]
    before_files = {p.name for p in isolated_env["images_dir"].iterdir()}
    assert len(before_files) == 1

    r_upd = isolated_env["client"].put(
        f"/api/admin/mods/{mod_id}",
        data={"title": "Seed Mod Updated", "is_published": "true"},
        files=[
            ("gallery_images", ("g1.png", _make_png_bytes(32, 32), "image/png")),
            ("gallery_images", ("g2_bad.png", b"corrupt-png", "image/png")),
        ],
        headers=isolated_env["csrf"],
    )
    assert r_upd.status_code == 400
    after_files = {p.name for p in isolated_env["images_dir"].iterdir()}
    assert after_files == before_files
    _assert_no_temp_files(isolated_env)


def test_category_image_upload_and_invalid_rejected(isolated_env):
    r_ok = isolated_env["client"].post(
        "/api/admin/categories",
        data={"name": "Custom Cat", "description": "Test"},
        files=[("image", ("cat.png", _make_png_bytes(50, 50), "image/png"))],
        headers=isolated_env["csrf"],
    )
    assert r_ok.status_code == 201, r_ok.text
    cat = r_ok.json()["category"]
    assert cat["image_url"] and "/api/media/images/cat_" in cat["image_url"]
    assert isolated_env["client"].get(cat["image_url"]).status_code == 200

    r_bad_img = isolated_env["client"].post(
        "/api/admin/categories",
        data={"name": "Bad Img Cat", "description": "Test"},
        files=[("image", ("cat.png", b"not-a-png", "image/png"))],
        headers=isolated_env["csrf"],
    )
    assert r_bad_img.status_code == 400

    r_bad_ext = isolated_env["client"].post(
        "/api/admin/categories",
        data={"name": "Bad Ext Cat", "description": "Test"},
        files=[("image", ("cat.svg", b"<svg/>", "image/svg+xml"))],
        headers=isolated_env["csrf"],
    )
    assert r_bad_ext.status_code == 415

    r_upd = isolated_env["client"].put(
        f"/api/admin/categories/{cat['id']}",
        data={"name": "Custom Cat Updated", "description": "Test 2"},
        files=[("image", ("cat2.png", _make_png_bytes(60, 60), "image/png"))],
        headers=isolated_env["csrf"],
    )
    assert r_upd.status_code == 200, r_upd.text
    _assert_no_temp_files(isolated_env)


def test_exif_orientation_transposed_and_metadata_stripped(isolated_env):
    im = Image.new("RGB", (80, 40), (255, 0, 0))
    exif = Image.Exif()
    exif[274] = 6  # Orientation: Rotate 90 CW -> transposed size should become (40, 80)
    exif[315] = "SecretAuthor"
    exif[305] = "SecretCameraSoftware"
    exif[270] = "SecretDescription"
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())

    r = _upload(isolated_env, "EXIF Strip Mod", "photo.jpg", buf.getvalue(), field="cover_image", mime="image/jpeg")
    assert r.status_code == 201, r.text
    stored_name = r.json()["mod"]["cover_image"]
    saved_path = isolated_env["images_dir"] / stored_name
    assert saved_path.exists()

    with Image.open(saved_path) as out_im:
        assert out_im.size == (40, 80)
        assert len(out_im.getexif()) == 0
        assert "exif" not in out_im.info


def test_filename_security_traversal_backslash_null_long_and_unicode(isolated_env):
    from backend.utils import safe_filename

    assert safe_filename("../../evil.mcpack") == "evil.mcpack"
    assert safe_filename("mod\\evil.mcpack") == "evil.mcpack"
    assert safe_filename("evil\x00.mcpack") == "evil.mcpack"
    long_norm = safe_filename("a" * 300 + ".mcpack")
    assert len(long_norm) <= 90 and long_norm.endswith(".mcpack")
    uni_norm = safe_filename("ÇğİöŞü Mod @#1! (v2) 🚀.mcpack")
    assert uni_norm.endswith(".mcpack") and "/" not in uni_norm and "\\" not in uni_norm

    valid_zip = _make_valid_zip()
    for idx, fname in enumerate([
        "../../evil.mcpack",
        "mod\\evil.mcpack",
        "evil\x00.mcpack",
        "a" * 300 + ".mcpack",
        "ÇğİöŞü Mod @#1! (v2) 🚀.mcpack",
    ]):
        r = _upload(isolated_env, f"Filename Test {idx}", fname, valid_zip)
        assert r.status_code == 201, f"{fname!r} failed: {r.text}"
        stored = r.json()["mod"]["mod_filename"]
        assert len(stored) <= 255
        assert ".." not in stored and "/" not in stored and "\\" not in stored and "\x00" not in stored
        assert (isolated_env["mods_dir"] / stored).resolve().parent == isolated_env["mods_dir"].resolve()


def _no_raise_admin_client(isolated_env):
    c = TestClient(main_mod.app, raise_server_exceptions=False)
    r = c.post(
        "/api/auth/admin-login",
        json={"identifier": "secadmin", "password": "SecAdminPass!2026"},
    )
    assert r.status_code == 200
    csrf = {"X-CSRF-Token": c.cookies.get("mcpe_csrf", "")}
    return c, csrf


def test_admin_update_mod_db_failure_cleans_new_files_and_preserves_old_files_and_gallery(isolated_env):
    # Seed initial mod with cover, thumbnail, mod_file, and 2 gallery images
    r_seed = isolated_env["client"].post(
        "/api/admin/mods",
        data={"title": "Original Mod", "is_published": "true"},
        files=[
            ("cover_image", ("orig_c.png", _make_png_bytes(32, 32, (10, 20, 30)), "image/png")),
            ("thumbnail_image", ("orig_t.png", _make_png_bytes(32, 32, (20, 30, 40)), "image/png")),
            ("gallery_images", ("orig_g1.png", _make_png_bytes(32, 32, (30, 40, 50)), "image/png")),
            ("gallery_images", ("orig_g2.png", _make_png_bytes(32, 32, (40, 50, 60)), "image/png")),
            ("mod_file", ("orig.mcpack", _make_valid_zip(), "application/octet-stream")),
        ],
        headers=isolated_env["csrf"],
    )
    assert r_seed.status_code == 201, r_seed.text
    mod = r_seed.json()["mod"]
    mod_id = mod["id"]
    before_images = {f.name for f in isolated_env["images_dir"].iterdir()}
    before_mods = {f.name for f in isolated_env["mods_dir"].iterdir()}
    assert len(before_images) == 4
    assert len(before_mods) == 1

    # Inject SQLite OperationalError on UPDATE mods
    from contextlib import contextmanager
    orig_get_db = main_mod.get_db

    class _FailingConn:
        def __init__(self, real_conn):
            self._real = real_conn
        def execute(self, sql, params=()):
            if "UPDATE mods SET" in sql:
                raise sqlite3.OperationalError("injected DB failure on UPDATE mods")
            return self._real.execute(sql, params)
        def __getattr__(self, name):
            return getattr(self._real, name)

    @contextmanager
    def _failing_get_db():
        with orig_get_db() as real_conn:
            yield _FailingConn(real_conn)

    nr_client, nr_csrf = _no_raise_admin_client(isolated_env)
    with nr_client, patch.object(main_mod, "get_db", _failing_get_db):
        r_upd = nr_client.put(
            f"/api/admin/mods/{mod_id}",
            data={"title": "Should Rollback", "is_published": "true"},
            files=[
                ("cover_image", ("new_c.png", _make_png_bytes(40, 40, (1, 2, 3)), "image/png")),
                ("thumbnail_image", ("new_t.png", _make_png_bytes(40, 40, (4, 5, 6)), "image/png")),
                ("gallery_images", ("new_g.png", _make_png_bytes(40, 40, (7, 8, 9)), "image/png")),
                ("mod_file", ("new.mcpack", _make_valid_zip({"b.txt": b"hi"}), "application/octet-stream")),
            ],
            headers=nr_csrf,
        )
    assert r_upd.status_code == 500

    # New files must be cleaned up, old files must remain untouched
    assert {f.name for f in isolated_env["images_dir"].iterdir()} == before_images
    assert {f.name for f in isolated_env["mods_dir"].iterdir()} == before_mods

    # DB state and old gallery records must remain intact
    r_get = isolated_env["client"].get(f"/api/mods/{mod_id}")
    assert r_get.status_code == 200
    fetched = r_get.json()["mod"]
    assert fetched["title"] == "Original Mod"
    assert len(fetched["gallery"]) == 2
    _assert_no_temp_files(isolated_env)


def test_admin_create_mod_db_failure_cleans_saved_files_and_rolls_back_db(isolated_env):
    from contextlib import contextmanager
    orig_get_db = main_mod.get_db

    class _FailingConn:
        def __init__(self, real_conn):
            self._real = real_conn
        def execute(self, sql, params=()):
            if "INSERT INTO mod_images" in sql:
                raise sqlite3.OperationalError("injected DB failure on INSERT INTO mod_images")
            return self._real.execute(sql, params)
        def __getattr__(self, name):
            return getattr(self._real, name)

    @contextmanager
    def _failing_get_db():
        with orig_get_db() as real_conn:
            yield _FailingConn(real_conn)

    nr_client, nr_csrf = _no_raise_admin_client(isolated_env)
    with nr_client, patch.object(main_mod, "get_db", _failing_get_db):
        r = nr_client.post(
            "/api/admin/mods",
            data={"title": "Create DB Fail", "is_published": "true"},
            files=[
                ("cover_image", ("c.png", _make_png_bytes(32, 32), "image/png")),
                ("thumbnail_image", ("t.png", _make_png_bytes(32, 32), "image/png")),
                ("gallery_images", ("g.png", _make_png_bytes(32, 32), "image/png")),
                ("mod_file", ("m.mcpack", _make_valid_zip(), "application/octet-stream")),
            ],
            headers=nr_csrf,
        )
    assert r.status_code == 500
    assert list(isolated_env["images_dir"].iterdir()) == []
    assert list(isolated_env["mods_dir"].iterdir()) == []
    assert isolated_env["client"].get("/api/mods").json()["total"] == 0
    _assert_no_temp_files(isolated_env)


def test_admin_category_db_failure_and_conflict_clean_new_image_and_preserve_old(isolated_env):
    # 1) Create category without image
    r_c1 = isolated_env["client"].post(
        "/api/admin/categories",
        data={"name": "Cat One", "description": "d1"},
        headers=isolated_env["csrf"],
    )
    assert r_c1.status_code == 201
    cat1_id = r_c1.json()["category"]["id"]

    # 2) Duplicate POST with image -> 409 and uploaded image must be cleaned up
    r_dup_post = isolated_env["client"].post(
        "/api/admin/categories",
        data={"name": "Cat One", "description": "dup"},
        files=[("image", ("dup.png", _make_png_bytes(32, 32), "image/png"))],
        headers=isolated_env["csrf"],
    )
    assert r_dup_post.status_code == 409
    assert list(isolated_env["images_dir"].iterdir()) == []

    # 3) Create second category WITH image, then attempt PUT renaming to "Cat One" on cat1 (no old image) -> 409 & cleanup
    r_c2 = isolated_env["client"].post(
        "/api/admin/categories",
        data={"name": "Cat Two", "description": "d2"},
        files=[("image", ("c2.png", _make_png_bytes(32, 32), "image/png"))],
        headers=isolated_env["csrf"],
    )
    assert r_c2.status_code == 201
    cat2_id = r_c2.json()["category"]["id"]
    before_imgs = {f.name for f in isolated_env["images_dir"].iterdir()}
    assert len(before_imgs) == 1

    r_dup_put = isolated_env["client"].put(
        f"/api/admin/categories/{cat1_id}",
        data={"name": "Cat Two", "description": "conflict"},
        files=[("image", ("new_c1.png", _make_png_bytes(32, 32), "image/png"))],
        headers=isolated_env["csrf"],
    )
    assert r_dup_put.status_code == 409
    assert {f.name for f in isolated_env["images_dir"].iterdir()} == before_imgs

    # 4) PUT on cat2 with DB failure on UPDATE categories -> new image deleted, old cat2 image preserved
    from contextlib import contextmanager
    orig_get_db = main_mod.get_db

    class _FailingConn:
        def __init__(self, real_conn):
            self._real = real_conn
        def execute(self, sql, params=()):
            if "UPDATE categories SET" in sql:
                raise sqlite3.OperationalError("injected DB failure on UPDATE categories")
            return self._real.execute(sql, params)
        def __getattr__(self, name):
            return getattr(self._real, name)

    @contextmanager
    def _failing_get_db():
        with orig_get_db() as real_conn:
            yield _FailingConn(real_conn)

    nr_client, nr_csrf = _no_raise_admin_client(isolated_env)
    with nr_client, patch.object(main_mod, "get_db", _failing_get_db):
        r_fail_put = nr_client.put(
            f"/api/admin/categories/{cat2_id}",
            data={"name": "Cat Two Updated", "description": "d2u"},
            files=[("image", ("new_c2.png", _make_png_bytes(40, 40), "image/png"))],
            headers=nr_csrf,
        )
    assert r_fail_put.status_code == 500
    assert {f.name for f in isolated_env["images_dir"].iterdir()} == before_imgs
    _assert_no_temp_files(isolated_env)


if __name__ == "__main__":
    test_fns = [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]
    random.shuffle(test_fns)
    for fn in test_fns:
        tmp_dir = Path(tempfile.mkdtemp(prefix="mcpe_iso_"))
        gen = isolated_env(tmp_dir)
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

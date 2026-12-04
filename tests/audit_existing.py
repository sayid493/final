import hashlib
import io
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

import httpx
from PIL import Image

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEST_TMP = tempfile.mkdtemp(prefix="mcpe_audit2_")
DB_PATH = Path(TEST_TMP) / "audit_verified.db"


def make_png() -> bytes:
    im = Image.new("RGB", (64, 64), (37, 99, 235))
    b = io.BytesIO()
    im.save(b, format="PNG")
    return b.getvalue()


def make_zip_bytes(size_mb: int = 0) -> bytes:
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", '{"format_version": 2}')
        if size_mb > 0:
            zf.writestr("assets/big_data.bin", os.urandom(size_mb * 1024 * 1024))
    return b.getvalue()


def start_server(port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env["MCPE_DB_PATH"] = str(DB_PATH)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    for _ in range(30):
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=1.0)
            if r.status_code == 200:
                return proc
        except Exception:
            time.sleep(0.25)
    proc.kill()
    raise RuntimeError("Server failed to start")


def main():
    port = 18124
    proc = start_server(port)
    base = f"http://127.0.0.1:{port}"
    results = {}

    try:
        with httpx.Client(base_url=base, timeout=30.0) as anon, \
             httpx.Client(base_url=base, timeout=30.0) as user_c, \
             httpx.Client(base_url=base, timeout=30.0) as admin_c:

            # Password min length (<8 rejected)
            r_weak = user_c.post("/api/auth/register", json={
                "username": "weakuser", "email": "weak@example.com", "password": "123"
            })
            results["password_min_length_enforced"] = (r_weak.status_code == 422)

            # 2. Cannot register as admin even if role='admin' sent
            r = user_c.post("/api/auth/register", json={
                "username": "normal_user",
                "email": "normal@example.com",
                "password": "Password123!",
                "role": "admin"
            })
            results["2_cannot_register_admin"] = (r.status_code == 200 and r.json()["user"]["role"] == "user")
            user_csrf = {"X-CSRF-Token": user_c.cookies.get("mcpe_csrf", "")}

            # 1. Normal user blocked from admin panel APIs
            r_stats = user_c.get("/api/admin/stats")
            r_create = user_c.post("/api/admin/categories", data={"name": "HackCat"}, headers=user_csrf)
            results["1_user_blocked_from_admin"] = (r_stats.status_code == 403 and r_create.status_code == 403)

            # Admin login + cookie security check
            r = admin_c.post("/api/auth/admin-login", json={"identifier": "admin", "password": "BedrockAdmin!2026"})
            assert r.status_code == 200
            admin_csrf = {"X-CSRF-Token": admin_c.cookies.get("mcpe_csrf", "")}
            cookie_header = r.headers.get("set-cookie", "")
            results["cookie_httponly_samesite"] = ("httponly" in cookie_header.lower() and "samesite=lax" in cookie_header.lower())

            # CSRF protection: missing token AND cross-origin blocked
            r_no_csrf = admin_c.post("/api/admin/categories", data={"name": "NoCsrfCat"})
            r_cross_origin = httpx.post(
                f"{base}/api/admin/categories",
                data={"name": "EvilOriginCat"},
                headers={"Origin": "https://evil-site.example", **admin_csrf},
                cookies=admin_c.cookies,
            )
            results["csrf_missing_token_blocked"] = (r_no_csrf.status_code == 403)
            results["csrf_cross_origin_blocked"] = (r_cross_origin.status_code == 403)

            # 6. Malicious / disguised file upload & size limit checks
            r_exe = admin_c.post("/api/admin/mods", data={"title": "ExeMod"}, files={
                "mod_file": ("malware.exe", b"MZ\x90\x00evil", "application/octet-stream")
            }, headers=admin_csrf)
            r_fake_png = admin_c.post("/api/admin/mods", data={"title": "FakePngMod"}, files={
                "cover_image": ("xss.png", b"<script>alert(1)</script>", "image/png")
            }, headers=admin_csrf)
            r_fake_mod = admin_c.post("/api/admin/mods", data={"title": "FakeMod"}, files={
                "mod_file": ("fake.mcaddon", b"#!/bin/sh\nrm -rf /", "application/octet-stream")
            }, headers=admin_csrf)
            r_empty = admin_c.post("/api/admin/mods", data={"title": "EmptyMod"}, files={
                "mod_file": ("empty.mcaddon", b"", "application/octet-stream")
            }, headers=admin_csrf)
            r_big_img = admin_c.post("/api/admin/mods", data={"title": "BigImgMod"}, files={
                "cover_image": ("huge.png", b"A" * (16 * 1024 * 1024), "image/png")
            }, headers=admin_csrf)

            results["6_disallowed_ext_blocked"] = (r_exe.status_code == 400)
            results["6_fake_png_magic_blocked"] = (r_fake_png.status_code == 400)
            results["6_fake_mcaddon_zip_blocked"] = (r_fake_mod.status_code == 400)
            results["upload_empty_blocked"] = (r_empty.status_code == 400)
            results["upload_oversize_image_blocked"] = (r_big_img.status_code == 413)

            # Create category + real mods (.mcaddon + large .mcpack)
            cat_r = admin_c.post("/api/admin/categories", data={"name": "AuditCat"}, headers=admin_csrf)
            cat_id = cat_r.json()["category"]["id"]

            mcaddon_bytes = make_zip_bytes(0)
            mcpack_bytes = make_zip_bytes(12)
            mcpack_sha = hashlib.sha256(mcpack_bytes).hexdigest()

            m1 = admin_c.post("/api/admin/mods", data={
                "title": "Addon Test",
                "category_id": str(cat_id),
                "youtube_url": "https://youtu.be/dQw4w9WgXcQ",
                "versions": '["1.21.0", "1.21.30"]',
                "is_published": "true"
            }, files={
                "cover_image": ("cover.png", make_png(), "image/png"),
                "mod_file": ("pack_one.mcaddon", mcaddon_bytes, "application/octet-stream")
            }, headers=admin_csrf).json()["mod"]

            m2 = admin_c.post("/api/admin/mods", data={
                "title": "Large Pack Test",
                "category_id": str(cat_id),
                "versions": '["1.21.20"]',
                "is_published": "true"
            }, files={
                "mod_file": ("big_texture.mcpack", mcpack_bytes, "application/octet-stream")
            }, headers=admin_csrf).json()["mod"]

            # 3 & 4. Anonymous download .mcaddon & .mcpack
            d1 = anon.get(f"/api/mods/{m1['id']}/download", follow_redirects=False)
            results["3_anon_download_ok"] = (d1.status_code == 200)
            results["4_mcaddon_ext_ok"] = ("pack_one.mcaddon" in d1.headers.get("content-disposition", "") and d1.content == mcaddon_bytes)

            # 5. Large file streaming download integrity
            h = hashlib.sha256()
            total_bytes = 0
            with anon.stream("GET", f"/api/mods/{m2['id']}/download") as s:
                assert s.status_code == 200
                cd2 = s.headers.get("content-disposition", "")
                for chunk in s.iter_bytes(chunk_size=65536):
                    h.update(chunk)
                    total_bytes += len(chunk)
            results["4_mcpack_ext_ok"] = ("big_texture.mcpack" in cd2)
            results["5_large_file_stream_ok"] = (h.hexdigest() == mcpack_sha and total_bytes == len(mcpack_bytes))

            # 8. Delete category -> mod remains with category_id=None
            del_cat = admin_c.delete(f"/api/admin/categories/{cat_id}", headers=admin_csrf)
            assert del_cat.status_code == 200
            m1_after = anon.get(f"/api/mods/{m1['slug']}").json()["mod"]
            results["8_category_delete_safe"] = (m1_after["category_id"] is None and m1_after["category"] is None)

            # 9. YouTube embed ID & detail page script rendering check
            detail_html = anon.get(f"/mod/{m1['slug']}").text
            results["9_youtube_id_and_embed_ok"] = (
                m1_after["youtube_id"] == "dQw4w9WgXcQ"
                and "app.js" in detail_html
            )

        # 7. Persistence across server restart
        proc.terminate()
        proc.wait(timeout=5)
        proc = start_server(port)
        r_persist = httpx.get(f"{base}/api/mods/{m1['slug']}", timeout=5.0)
        results["7_db_persistence_ok"] = (r_persist.status_code == 200 and r_persist.json()["mod"]["id"] == m1["id"])

        for k, v in results.items():
            print(f"{k}: {'PASS' if v else 'FAIL'}")
        assert all(results.values()), "Some audit checks failed!"
        print("ALL SECURITY & FUNCTIONALITY AUDIT CHECKS PASSED!")
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


if __name__ == "__main__":
    main()

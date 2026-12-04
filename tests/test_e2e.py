import io
import os
import sys
import tempfile
import zipfile
from pathlib import Path

# Use an isolated temporary database for E2E tests so production DB stays clean
TEST_TMP = tempfile.mkdtemp(prefix="mcpe_e2e_")
os.environ["MCPE_DB_PATH"] = str(Path(TEST_TMP) / "test_mcpe.db")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient
from PIL import Image

from backend.config import ADMIN_PASSWORD, ADMIN_USERNAME
from backend.database import init_db
from backend.main import app


def make_png_bytes(color=(37, 99, 235)) -> bytes:
    img = Image.new("RGB", (120, 80), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_mcaddon_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", '{"format_version": 2, "header": {"name": "Test Addon"}}')
    return buf.getvalue()


def run_tests():
    init_db()
    with TestClient(app) as client:
        def csrf_headers():
            tok = client.cookies.get("mcpe_csrf", "")
            return {"X-CSRF-Token": tok} if tok else {}
        # 1. Health & Public Categories (11 seeded categories)
        r = client.get("/api/health")
        assert r.status_code == 200 and r.json()["status"] == "ok"

        r = client.get("/api/categories")
        assert r.status_code == 200
        cats = r.json()["categories"]
        assert len(cats) == 11, f"Expected 11 seeded categories, got {len(cats)}"
        weapons_cat = next(c for c in cats if c["slug"] == "weapons")

        # 2. Normal User Registration & Login + RBAC Block
        r = client.post(
            "/api/auth/register",
            json={"username": "player1", "email": "player1@example.com", "password": "secret123"},
        )
        assert r.status_code == 200
        assert r.json()["user"]["role"] == "user"

        # Normal user cannot access admin endpoints
        r = client.get("/api/admin/stats")
        assert r.status_code == 403, f"Expected 403 for normal user, got {r.status_code}"

        # Normal user cannot log in via admin-login
        r = client.post(
            "/api/auth/admin-login",
            json={"identifier": "player1", "password": "secret123"},
        )
        assert r.status_code == 401

        # Logout normal user
        client.post("/api/auth/logout", headers=csrf_headers())
        assert client.get("/api/admin/stats").status_code == 401

        # 3. Admin Login
        r = client.post(
            "/api/auth/admin-login",
            json={"identifier": ADMIN_USERNAME, "password": ADMIN_PASSWORD},
        )
        assert r.status_code == 200
        assert r.json()["user"]["role"] == "admin"

        # 4. Admin Category CRUD (Create with image, Update, Delete)
        png_data = make_png_bytes()
        r = client.post(
            "/api/admin/categories",
            data={"name": "Bosses", "description": "Dev boss modları"},
            files={"image": ("boss.png", png_data, "image/png")},
            headers=csrf_headers(),
        )
        assert r.status_code == 201
        boss_cat = r.json()["category"]
        assert boss_cat["image_url"] is not None

        r = client.put(
            f"/api/admin/categories/{boss_cat['id']}",
            data={"name": "Epic Bosses", "description": "Güncellenmiş bosslar"},
            headers=csrf_headers(),
        )
        assert r.status_code == 200 and r.json()["category"]["name"] == "Epic Bosses"

        # 5. Admin Mod Creation with Multi-Version, YouTube, Images & .mcaddon File
        mcaddon_bytes = make_mcaddon_bytes()
        r = client.post(
            "/api/admin/mods",
            data={
                "title": "Cyber Blade Addon",
                "short_description": "Fütüristik kılıçlar ekler.",
                "detailed_description": "MCPE Bedrock için tam animasyonlu kılıçlar.",
                "features": "Özel 3D model\nParlayan efektler",
                "install_instructions": "İndirip Minecraft ile açın.",
                "category_id": str(weapons_cat["id"]),
                "versions": '["1.21.0", "1.21.20", "1.21.30"]',
                "youtube_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                "is_featured": "true",
                "is_popular": "true",
                "is_new": "true",
                "is_published": "true",
            },
            files=[
                ("cover_image", ("cover.png", png_data, "image/png")),
                ("thumbnail_image", ("thumb.png", png_data, "image/png")),
                ("gallery_images", ("gal1.png", png_data, "image/png")),
                ("mod_file", ("cyber-blade.mcaddon", mcaddon_bytes, "application/octet-stream")),
            ],
            headers=csrf_headers(),
        )
        assert r.status_code == 201, r.text
        mod = r.json()["mod"]
        mod_id = mod["id"]
        assert mod["youtube_id"] == "dQw4w9WgXcQ"
        assert set(mod["versions"]) == {"1.21.0", "1.21.20", "1.21.30"}
        assert len(mod["gallery"]) == 1
        assert mod["mod_file_ext"] == ".mcaddon"

        # 6. Instant Search & Multi-Filter Verification (Anonymous user)
        client.post("/api/auth/logout", headers=csrf_headers())
        r = client.get("/api/mods/search", params={"q": "Cyber", "category": "weapons", "version": "1.21.20"})
        assert r.status_code == 200
        assert len(r.json()["mods"]) == 1
        assert r.json()["mods"][0]["slug"] == mod["slug"]

        # 7. Direct Server Download Verification (No redirects, exact bytes, Android headers)
        r = client.get(f"/api/mods/{mod_id}/download", follow_redirects=False)
        assert r.status_code == 200
        assert r.content == mcaddon_bytes
        assert "attachment" in r.headers.get("content-disposition", "")
        assert "cyber-blade.mcaddon" in r.headers.get("content-disposition", "")
        assert r.headers.get("x-content-type-options") == "nosniff"

        # Download counter incremented
        detail = client.get(f"/api/mods/{mod['slug']}").json()["mod"]
        assert detail["download_count"] == 1

        # 8. Unpublish & Delete checks as Admin
        client.post("/api/auth/admin-login", json={"identifier": ADMIN_USERNAME, "password": ADMIN_PASSWORD})
        r = client.patch(f"/api/admin/mods/{mod_id}/flags", json={"is_published": False}, headers=csrf_headers())
        assert r.status_code == 200 and r.json()["mod"]["is_published"] is False

        # Anonymous user should get 404 for unpublished mod
        client.post("/api/auth/logout", headers=csrf_headers())
        assert client.get(f"/api/mods/{mod['slug']}").status_code == 404

        # SEO routes
        assert client.get("/robots.txt").status_code == 200
        assert client.get("/sitemap.xml").status_code == 200

        # Cleanup mod & test category
        client.post("/api/auth/admin-login", json={"identifier": ADMIN_USERNAME, "password": ADMIN_PASSWORD})
        assert client.delete(f"/api/admin/mods/{mod_id}", headers=csrf_headers()).status_code == 200
        assert client.delete(f"/api/admin/categories/{boss_cat['id']}", headers=csrf_headers()).status_code == 200

    print("ALL E2E TESTS PASSED SUCCESSFULLY!")


if __name__ == "__main__":
    run_tests()

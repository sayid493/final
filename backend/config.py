import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STORAGE_DIR = BASE_DIR / "storage"
MODS_STORAGE_DIR = STORAGE_DIR / "mods"
IMAGES_STORAGE_DIR = STORAGE_DIR / "images"
DATA_DIR = BASE_DIR / "data"
DB_PATH = Path(os.environ.get("MCPE_DB_PATH", str(DATA_DIR / "mcpe_platform.db")))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DB_POOL_MIN_SIZE = int(os.environ.get("MCPE_DB_POOL_MIN_SIZE", "1"))
DB_POOL_MAX_SIZE = int(os.environ.get("MCPE_DB_POOL_MAX_SIZE", "4"))
DB_CONNECT_TIMEOUT = int(os.environ.get("MCPE_DB_CONNECT_TIMEOUT", "10"))

FRONTEND_DIR = BASE_DIR / "frontend"
TEMPLATES_DIR = FRONTEND_DIR / "templates"
STATIC_DIR = FRONTEND_DIR / "static"

ENVIRONMENT = os.environ.get("MCPE_ENV", os.environ.get("ENVIRONMENT", "development")).strip().lower()
IS_PRODUCTION = ENVIRONMENT in {"prod", "production"}

# Ensure directories exist
for d in (STORAGE_DIR, MODS_STORAGE_DIR, IMAGES_STORAGE_DIR, DATA_DIR):
    d.mkdir(parents=True, exist_ok=True)


WEAK_SECRET_VALUES = {
    "changeme",
    "secret",
    "default",
    "password",
    "admin",
    "bedrockvault",
    "test",
    "dev",
    "development",
    "production",
    "super-secret",
    "secret-key",
    "your-secret-key",
}


def load_secret_key(data_dir: Path = DATA_DIR) -> str:
    env_secret = os.environ.get("MCPE_SECRET_KEY", "").strip()
    if IS_PRODUCTION:
        if not env_secret:
            raise RuntimeError("Production ortamında MCPE_SECRET_KEY ortam değişkeni zorunludur.")
        if (
            len(env_secret.encode("utf-8")) < 32
            or env_secret.lower() in WEAK_SECRET_VALUES
            or len(set(env_secret)) < 8
        ):
            raise RuntimeError(
                "Production ortamında MCPE_SECRET_KEY en az 32 byte uzunluğunda ve yüksek entropili olmalıdır."
            )
        return env_secret
    if env_secret:
        return env_secret
    secret_file = data_dir / ".secret_key"
    if secret_file.exists():
        return secret_file.read_text(encoding="utf-8").strip()
    generated = secrets.token_hex(32)
    secret_file.write_text(generated, encoding="utf-8")
    return generated


# Security & Auth
SECRET_KEY = load_secret_key()
TOKEN_EXPIRE_SECONDS = int(os.environ.get("MCPE_TOKEN_EXPIRE_SECONDS", str(60 * 60 * 24 * 7)))  # 7 days

# Auth Rate Limiting & Trusted Proxy Configuration
AUTH_RATE_LIMIT_USER_MAX = int(os.environ.get("MCPE_AUTH_RATE_LIMIT_USER_MAX", "10"))
AUTH_RATE_LIMIT_USER_WINDOW = int(os.environ.get("MCPE_AUTH_RATE_LIMIT_USER_WINDOW", "300"))
AUTH_RATE_LIMIT_ADMIN_MAX = int(os.environ.get("MCPE_AUTH_RATE_LIMIT_ADMIN_MAX", "5"))
AUTH_RATE_LIMIT_ADMIN_WINDOW = int(os.environ.get("MCPE_AUTH_RATE_LIMIT_ADMIN_WINDOW", "600"))
AUTH_RATE_LIMIT_REGISTER_MAX = int(os.environ.get("MCPE_AUTH_RATE_LIMIT_REGISTER_MAX", "5"))
AUTH_RATE_LIMIT_REGISTER_WINDOW = int(os.environ.get("MCPE_AUTH_RATE_LIMIT_REGISTER_WINDOW", "900"))
TRUSTED_PROXIES = [p.strip() for p in os.environ.get("MCPE_TRUSTED_PROXIES", "").split(",") if p.strip()]

# Cloudflare R2 Object Storage Configuration (S3-compatible, Private Bucket)
R2_ENDPOINT_URL = os.environ.get("R2_ENDPOINT_URL", "").strip()
R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "").strip()
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
R2_REGION = os.environ.get("R2_REGION", "auto").strip() or "auto"
R2_MODS_PREFIX = "mods/"
R2_IMAGES_PREFIX = "images/"

# Single Admin Account Configuration (override via environment variables)
ADMIN_USERNAME = os.environ.get("MCPE_ADMIN_USERNAME", "").strip()
ADMIN_EMAIL = os.environ.get("MCPE_ADMIN_EMAIL", "").strip()
ADMIN_PASSWORD = os.environ.get("MCPE_ADMIN_PASSWORD", "")

# Upload limits and allowed extensions
ALLOWED_MOD_EXTENSIONS = {".mcaddon", ".mcpack", ".mcworld", ".zip"}
# Note: Only static GIFs (n_frames <= 1) are accepted; animated GIFs are rejected with HTTP 400.
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
MAX_MOD_FILE_SIZE = int(os.environ.get("MCPE_MAX_MOD_FILE_SIZE", str(250 * 1024 * 1024)))  # 250 MB
MAX_IMAGE_FILE_SIZE = int(os.environ.get("MCPE_MAX_IMAGE_FILE_SIZE", str(15 * 1024 * 1024)))  # 15 MB
UPLOAD_CHUNK_SIZE = int(os.environ.get("MCPE_UPLOAD_CHUNK_SIZE", str(1024 * 1024)))  # 1 MB streaming chunks

# Image security limits
IMAGE_FORMAT_EXTENSIONS = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".webp": "WEBP",
    ".gif": "GIF",
}
MAX_IMAGE_PIXELS = int(os.environ.get("MCPE_MAX_IMAGE_PIXELS", "40000000"))  # 40 MP decompression bomb limit
MAX_IMAGE_WIDTH = int(os.environ.get("MCPE_MAX_IMAGE_WIDTH", "8192"))
MAX_IMAGE_HEIGHT = int(os.environ.get("MCPE_MAX_IMAGE_HEIGHT", "8192"))

# ZIP / Minecraft mod archive security limits
ZIP_MAX_ENTRIES = int(os.environ.get("MCPE_ZIP_MAX_ENTRIES", "10000"))
ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE = int(
    os.environ.get("MCPE_ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE", str(1 * 1024 * 1024 * 1024))
)  # 1 GB default, configurable
ZIP_MAX_SINGLE_FILE_SIZE = int(os.environ.get("MCPE_ZIP_MAX_SINGLE_FILE_SIZE", str(250 * 1024 * 1024)))  # 250 MB
ZIP_MAX_COMPRESSION_RATIO = float(os.environ.get("MCPE_ZIP_MAX_COMPRESSION_RATIO", "100.0"))  # 100:1
ZIP_STREAM_CHUNK_SIZE = int(os.environ.get("MCPE_ZIP_STREAM_CHUNK_SIZE", "65536"))  # 64 KB bounded stream inspection


def validate_config() -> None:
    positive_limits = {
        "TOKEN_EXPIRE_SECONDS": TOKEN_EXPIRE_SECONDS,
        "MAX_MOD_FILE_SIZE": MAX_MOD_FILE_SIZE,
        "MAX_IMAGE_FILE_SIZE": MAX_IMAGE_FILE_SIZE,
        "UPLOAD_CHUNK_SIZE": UPLOAD_CHUNK_SIZE,
        "MAX_IMAGE_PIXELS": MAX_IMAGE_PIXELS,
        "MAX_IMAGE_WIDTH": MAX_IMAGE_WIDTH,
        "MAX_IMAGE_HEIGHT": MAX_IMAGE_HEIGHT,
        "ZIP_MAX_ENTRIES": ZIP_MAX_ENTRIES,
        "ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE": ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE,
        "ZIP_MAX_SINGLE_FILE_SIZE": ZIP_MAX_SINGLE_FILE_SIZE,
        "ZIP_MAX_COMPRESSION_RATIO": ZIP_MAX_COMPRESSION_RATIO,
        "ZIP_STREAM_CHUNK_SIZE": ZIP_STREAM_CHUNK_SIZE,
        "AUTH_RATE_LIMIT_USER_MAX": AUTH_RATE_LIMIT_USER_MAX,
        "AUTH_RATE_LIMIT_USER_WINDOW": AUTH_RATE_LIMIT_USER_WINDOW,
        "AUTH_RATE_LIMIT_ADMIN_MAX": AUTH_RATE_LIMIT_ADMIN_MAX,
        "AUTH_RATE_LIMIT_ADMIN_WINDOW": AUTH_RATE_LIMIT_ADMIN_WINDOW,
        "AUTH_RATE_LIMIT_REGISTER_MAX": AUTH_RATE_LIMIT_REGISTER_MAX,
        "AUTH_RATE_LIMIT_REGISTER_WINDOW": AUTH_RATE_LIMIT_REGISTER_WINDOW,
        "DB_POOL_MIN_SIZE": DB_POOL_MIN_SIZE,
        "DB_POOL_MAX_SIZE": DB_POOL_MAX_SIZE,
        "DB_CONNECT_TIMEOUT": DB_CONNECT_TIMEOUT,
    }
    for name, value in positive_limits.items():
        if value <= 0:
            raise ValueError(f"Yapılandırma ayarı '{name}' pozitif olmalıdır (mevcut: {value}).")

    r2_values = {
        "R2_ENDPOINT_URL": R2_ENDPOINT_URL,
        "R2_BUCKET_NAME": R2_BUCKET_NAME,
        "R2_ACCESS_KEY_ID": R2_ACCESS_KEY_ID,
        "R2_SECRET_ACCESS_KEY": R2_SECRET_ACCESS_KEY,
    }
    set_count = sum(1 for v in r2_values.values() if v)
    if 0 < set_count < len(r2_values):
        missing = [k for k, v in r2_values.items() if not v]
        raise ValueError(
            f"Eksik Cloudflare R2 yapılandırması: {', '.join(missing)} ortam değişkenleri ayarlanmalıdır."
        )
    if set_count == len(r2_values) and not R2_ENDPOINT_URL.startswith(("https://", "http://")):
        raise ValueError("R2_ENDPOINT_URL geçerli bir http(s):// adresi olmalıdır.")

    if DB_POOL_MIN_SIZE > DB_POOL_MAX_SIZE:
        raise ValueError("DB_POOL_MIN_SIZE değeri DB_POOL_MAX_SIZE değerinden büyük olamaz.")
    if DATABASE_URL and not DATABASE_URL.startswith(("postgresql://", "postgres://")):
        raise ValueError("DATABASE_URL geçerli bir postgresql:// veya postgres:// adresi olmalıdır.")


validate_config()

# Default Minecraft Bedrock versions available in admin selector
DEFAULT_MC_VERSIONS = [
    "1.21.50",
    "1.21.40",
    "1.21.30",
    "1.21.20",
    "1.21.10",
    "1.21.0",
    "1.20.80",
    "1.20.70",
    "1.20.60",
    "1.20.50",
    "1.20.40",
    "1.20.30",
    "1.20.0",
    "1.19.80",
]

INITIAL_CATEGORIES = [
    {"name": "Weapons", "slug": "weapons", "description": "Özel kılıçlar, yaylar, ateşli silahlar ve savaş ekipmanları."},
    {"name": "Furniture", "slug": "furniture", "description": "Ev ve iç mekan dekorasyonu için modern mobilya paketleri."},
    {"name": "Mobs", "slug": "mobs", "description": "Yeni yaratıklar, boss savaşları ve geliştirilmiş mob davranışları."},
    {"name": "Animals", "slug": "animals", "description": "Vahşi yaşam, evcil hayvanlar ve biyomlara özel canlılar."},
    {"name": "Vehicles", "slug": "vehicles", "description": "Arabalar, uçaklar, tekneler ve sürülebilir ulaşım araçları."},
    {"name": "Survival", "slug": "survival", "description": "Hayatta kalma deneyimini derinleştiren mekanikler ve zorluklar."},
    {"name": "Magic", "slug": "magic", "description": "Büyü sistemleri, asalar, iksirler ve mistik yetenekler."},
    {"name": "Decoration", "slug": "decoration", "description": "Yapılarınızı zenginleştiren bloklar, ışıklar ve süslemeler."},
    {"name": "Shaders", "slug": "shaders", "description": "Gerçekçi ışıklandırma, su yansımaları ve atmosfer paketleri."},
    {"name": "Utility", "slug": "utility", "description": "Oyun içi araçlar, mini haritalar, envanter ve arayüz kolaylıkları."},
    {"name": "Technology", "slug": "technology", "description": "Makineler, enerji sistemleri, otomasyon ve kızıltaş eklentileri."},
]

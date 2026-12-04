import os
import re
import secrets
import stat
import struct
import tempfile
import unicodedata
import zipfile
import zlib
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from fastapi import HTTPException, status
from PIL import Image, ImageOps, UnidentifiedImageError

from . import config as cfg

# Configure Pillow's global decompression bomb cap once at module load (never mutated per-request).
Image.MAX_IMAGE_PIXELS = cfg.MAX_IMAGE_PIXELS


def slugify(text: str) -> str:
    text = text.strip().lower()
    tr_map = str.maketrans("çğıöşü", "cgiosu")
    text = text.translate(tr_map)
    text = re.sub(r"[^a-z0-9\s-]", "", text)
    text = re.sub(r"[\s_-]+", "-", text).strip("-")
    return text or f"item-{secrets.token_hex(4)}"


def extract_youtube_id(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    url = url.strip()
    if not url:
        return None
    try:
        parsed = urlparse(url)
        host = parsed.netloc.lower().replace("www.", "")
        if host in ("youtube.com", "m.youtube.com", "youtube-nocookie.com"):
            if parsed.path == "/watch":
                vid = parse_qs(parsed.query).get("v", [None])[0]
                if vid and re.match(r"^[A-Za-z0-9_-]{6,20}$", vid):
                    return vid
            for prefix in ("/embed/", "/shorts/", "/live/"):
                if parsed.path.startswith(prefix):
                    vid = parsed.path[len(prefix):].split("/")[0]
                    if vid and re.match(r"^[A-Za-z0-9_-]{6,20}$", vid):
                        return vid
        elif host == "youtu.be":
            vid = parsed.path.lstrip("/").split("/")[0]
            if vid and re.match(r"^[A-Za-z0-9_-]{6,20}$", vid):
                return vid
    except Exception:
        return None
    return None


def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.2f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def safe_filename(original_name: str, fallback_stem: str = "file", max_stem_len: int = 80) -> str:
    raw = (original_name or "file").replace("\x00", "").replace("\\", "/")
    p = Path(raw).name
    parsed = Path(p)
    ext = parsed.suffix.lower()
    stem = slugify(parsed.stem) if parsed.stem else fallback_stem
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].strip("-") or fallback_stem
    return f"{stem}{ext}"


def resolve_safe_storage_path(base_dir: Path, stored_filename: str) -> Optional[Path]:
    if not stored_filename or "\x00" in stored_filename:
        return None
    candidate = (base_dir / Path(stored_filename).name).resolve()
    if candidate.parent != base_dir.resolve():
        return None
    return candidate


def atomic_move_no_overwrite(src_path: Path, dest_path: Path) -> None:
    """Atomically place src_path at dest_path without overwriting any existing file."""
    try:
        os.link(src_path, dest_path)
    except FileExistsError:
        raise HTTPException(status_code=500, detail="Hedef dosya çakışması oluştu.")
    except OSError:
        # Fallback when hard links are unsupported on the underlying filesystem
        if dest_path.exists():
            raise HTTPException(status_code=500, detail="Hedef dosya çakışması oluştu.")
        os.replace(src_path, dest_path)
        return
    try:
        src_path.unlink()
    except OSError:
        pass


def validate_and_reencode_image(tmp_path: Path, ext: str, dest_path: Path) -> int:
    """Thread-safe image validation (static GIF only, no global mutation, atomic non-overwriting write)."""
    expected_format = cfg.IMAGE_FORMAT_EXTENSIONS.get(ext)
    if not expected_format:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Desteklenmeyen görsel formatı.",
        )

    fd, reenc_str = tempfile.mkstemp(prefix=".reenc_", suffix=ext, dir=str(dest_path.parent))
    os.close(fd)
    reencoded_tmp = Path(reenc_str)

    try:
        with Image.open(tmp_path) as img:
            actual_format = (img.format or "").upper()
            if actual_format != expected_format:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Görsel dosya içeriği uzantısıyla eşleşmiyor.",
                )
            width, height = img.size
            if (
                width <= 0
                or height <= 0
                or width > cfg.MAX_IMAGE_WIDTH
                or height > cfg.MAX_IMAGE_HEIGHT
                or (width * height) > cfg.MAX_IMAGE_PIXELS
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Görsel çözünürlüğü izin verilen piksel sınırını aşıyor.",
                )

            if expected_format == "GIF" and getattr(img, "n_frames", 1) > 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Animasyonlu GIF dosyaları desteklenmiyor; yalnızca statik GIF yükleyebilirsiniz.",
                )

            img.verify()

        with Image.open(tmp_path) as img_src:
            if expected_format == "GIF":
                img_src.copy().save(reencoded_tmp, format="GIF")
            else:
                transposed = ImageOps.exif_transpose(img_src)
                if expected_format == "JPEG":
                    if transposed.mode in ("RGBA", "LA", "P"):
                        transposed = transposed.convert("RGB")
                    transposed.save(reencoded_tmp, format="JPEG", quality=92, optimize=True)
                elif expected_format == "PNG":
                    transposed.save(reencoded_tmp, format="PNG", optimize=True)
                elif expected_format == "WEBP":
                    transposed.save(reencoded_tmp, format="WEBP", quality=92, method=4)

        atomic_move_no_overwrite(reencoded_tmp, dest_path)
        return dest_path.stat().st_size
    except HTTPException:
        raise
    except Image.DecompressionBombError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Görsel aşırı büyük piksel içeriyor (güvenlik sınırı aşıldı).",
        )
    except (UnidentifiedImageError, OSError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Geçersiz veya bozuk görsel dosyası.",
        )
    finally:
        if reencoded_tmp.exists():
            try:
                reencoded_tmp.unlink()
            except OSError:
                pass


def validate_mod_archive(tmp_path: Path) -> None:
    """Inspect ZIP-based MCPE archive with bounded streaming decompression and strict path/collision checks."""
    try:
        with zipfile.ZipFile(tmp_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > cfg.ZIP_MAX_ENTRIES:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Arşivdeki dosya sayısı izin verilen sınırı aşıyor.",
                )

            header_total_uncompressed = 0
            actual_total_uncompressed = 0
            seen_files: set[str] = set()
            explicit_dirs: set[str] = set()
            parent_dirs: set[str] = set()

            for info in infos:
                if info.flag_bits & 0x1:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Şifreli arşivler güvenlik nedeniyle kabul edilmiyor.",
                    )

                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Desteklenmeyen arşiv sıkıştırma yöntemi.",
                    )

                # Reject special POSIX file types (symlinks, FIFOs, devices, sockets)
                unix_mode = info.external_attr >> 16
                if unix_mode != 0:
                    fmt = stat.S_IFMT(unix_mode)
                    if fmt not in (0, stat.S_IFREG, stat.S_IFDIR):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Arşiv içinde özel dosya türü (sembolik bağ vb.) yasaktır.",
                        )

                raw_name = info.filename
                if "\x00" in raw_name:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Arşiv içinde geçersiz dosya adı tespit edildi.",
                    )

                norm = unicodedata.normalize("NFC", raw_name).replace("\\", "/")
                if norm.startswith("/"):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Arşiv içinde mutlak dosya yolu yasaktır.",
                    )
                if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Arşiv içinde Windows sürücü yolu yasaktır.",
                    )

                parts = [p for p in norm.split("/") if p and p != "."]
                if ".." in parts:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Arşiv içinde yol geçişi (../) tespit edildi.",
                    )

                canon_parts = [p.casefold() for p in parts]
                canon = "/".join(canon_parts)

                if info.is_dir():
                    if canon:
                        if canon in explicit_dirs:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Arşiv içinde yinelenen klasör yolu tespit edildi.",
                            )
                        for i in range(1, len(canon_parts) + 1):
                            dir_prefix = "/".join(canon_parts[:i])
                            if dir_prefix in seen_files:
                                raise HTTPException(
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="Arşiv içinde dosya ve klasör adı çakışması tespit edildi.",
                                )
                            parent_dirs.add(dir_prefix)
                        explicit_dirs.add(canon)
                else:
                    if not canon or canon in seen_files or canon in explicit_dirs or canon in parent_dirs:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Arşiv içinde yinelenen veya çakışan dosya/klasör yolu var.",
                        )
                    for i in range(1, len(canon_parts)):
                        parent_prefix = "/".join(canon_parts[:i])
                        if parent_prefix in seen_files:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Arşiv içinde dosya ve klasör adı çakışması tespit edildi.",
                            )
                        parent_dirs.add(parent_prefix)
                    seen_files.add(canon)

                if info.file_size < 0 or info.compress_size < 0:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Arşiv içinde geçersiz boyut metadata değeri tespit edildi.",
                    )
                if info.file_size > cfg.ZIP_MAX_SINGLE_FILE_SIZE:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Arşiv içindeki bir dosya tekil boyut sınırını aşıyor.",
                    )

                header_total_uncompressed += info.file_size
                if header_total_uncompressed > cfg.ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Arşiv toplam açılmış boyutu güvenlik sınırını aşıyor.",
                    )

                if info.compress_size == 0 and info.file_size > 0:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Şüpheli sıkıştırma oranı tespit edildi.",
                    )
                if info.compress_size > 0 and info.file_size > 0:
                    if (info.file_size / info.compress_size) > cfg.ZIP_MAX_COMPRESSION_RATIO:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Aşırı sıkıştırılmış arşiv tespit edildi (ZIP bomb koruması).",
                        )

                # Bounded streaming decompression + CRC32 + metadata size verification
                if not info.is_dir():
                    entry_actual = 0
                    with zf.open(info, "r") as member:
                        while True:
                            chunk = member.read(cfg.ZIP_STREAM_CHUNK_SIZE)
                            if not chunk:
                                break
                            entry_actual += len(chunk)
                            actual_total_uncompressed += len(chunk)
                            if entry_actual > cfg.ZIP_MAX_SINGLE_FILE_SIZE:
                                raise HTTPException(
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="Arşiv içindeki dosya gerçek boyutu tekil sınırı aşıyor.",
                                )
                            if actual_total_uncompressed > cfg.ZIP_MAX_TOTAL_UNCOMPRESSED_SIZE:
                                raise HTTPException(
                                    status_code=status.HTTP_400_BAD_REQUEST,
                                    detail="Arşiv gerçek açılmış toplam boyutu sınırı aşıyor (ZIP bomb koruması).",
                                )

                    if entry_actual != info.file_size:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Arşiv metadata boyutu gerçek veriyle eşleşmiyor.",
                        )
                    if info.compress_size > 0 and entry_actual > 0:
                        if (entry_actual / info.compress_size) > cfg.ZIP_MAX_COMPRESSION_RATIO:
                            raise HTTPException(
                                status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Aşırı sıkıştırılmış arşiv tespit edildi (ZIP bomb koruması).",
                            )
    except HTTPException:
        raise
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        EOFError,
        OSError,
        RuntimeError,
        NotImplementedError,
        ValueError,
        struct.error,
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Geçersiz veya bozuk mod arşivi (.mcaddon/.mcpack/.mcworld/.zip).",
        )

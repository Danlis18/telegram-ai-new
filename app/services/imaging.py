"""CPU-bound Pillow operations. Every public coroutine runs the work in a worker thread
so image processing never blocks the event loop (bot, reader and API stay responsive)."""

from __future__ import annotations

import asyncio
from io import BytesIO

from PIL import Image, ImageFile, ImageFilter, ImageOps, ImageStat, UnidentifiedImageError

ImageFile.LOAD_TRUNCATED_IMAGES = True
Image.MAX_IMAGE_PIXELS = 60_000_000  # decompression-bomb guard

MAX_SIDE = 2560  # Telegram recompresses larger photos anyway
JPEG_QUALITY = 92


class ImageError(RuntimeError):
    pass


def _open(data: bytes, label: str) -> Image.Image:
    if not data:
        raise ImageError(f"{label}: empty image")
    try:
        image = Image.open(BytesIO(data))
        image.draft("RGB", (MAX_SIDE, MAX_SIDE))  # cheap JPEG downscale while decoding
        image.load()
        return ImageOps.exif_transpose(image)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageError(f"{label}: invalid image ({type(exc).__name__})") from exc


def _jpeg(image: Image.Image, quality: int = JPEG_QUALITY) -> bytes:
    if max(image.size) > MAX_SIDE:
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    out = BytesIO()
    image.convert("RGB").save(out, format="JPEG", quality=quality, optimize=True, progressive=True)
    return out.getvalue()


def _normalize(data: bytes) -> bytes:
    return _jpeg(_open(data, "source"))


def _validate(data: bytes) -> tuple[int, int]:
    return _open(data, "upload").size


def _match_size(edited: bytes, source: bytes) -> bytes:
    src = _open(source, "source")
    out = _open(edited, "edited").convert("RGB")
    if out.size != src.size:
        out = out.resize(src.size, Image.Resampling.LANCZOS)
    return _jpeg(out)


def _crop_4_3(data: bytes) -> bytes:
    image = _open(data, "generated").convert("RGB")
    return _jpeg(ImageOps.fit(image, (1200, 900), Image.Resampling.LANCZOS))


def _corner_activity(image: Image.Image, box: tuple[int, int, int, int]) -> float:
    crop = image.convert("L").crop(box)
    if crop.width < 2 or crop.height < 2:
        return 9999.0
    crop = crop.resize((96, 96), Image.Resampling.BILINEAR)
    edges = crop.filter(ImageFilter.FIND_EDGES)
    return float(ImageStat.Stat(edges).mean[0]) * 1.8 + float(ImageStat.Stat(crop).stddev[0])


def _brand(data: bytes, logo: bytes | None, template: bytes | None) -> bytes:
    """Apply an optional PNG template overlay and a compact logo in the calmest corner."""
    image = _open(data, "working").convert("RGBA")
    if template:
        overlay = _open(template, "template").convert("RGBA")
        image = ImageOps.fit(image, overlay.size, Image.Resampling.LANCZOS)
        image.alpha_composite(overlay)
    if logo:
        mark = _open(logo, "logo").convert("RGBA")
        width, height = image.size
        base = min(width, height)
        target_w = max(72, int(base * 0.105))
        target_h = max(1, int(mark.height * target_w / max(1, mark.width)))
        mark = mark.resize((target_w, target_h), Image.Resampling.LANCZOS)
        margin_x, margin_y = max(18, int(width * 0.025)), max(18, int(height * 0.025))
        candidates = [
            (margin_x, margin_y, 0.0),
            (width - margin_x - target_w, margin_y, 8.0),
            (margin_x, height - margin_y - target_h, 12.0),
            (width - margin_x - target_w, height - margin_y - target_h, 16.0),
        ]
        best: tuple[float, int, int] | None = None
        for x, y, penalty in candidates:
            x, y = max(0, min(width - target_w, x)), max(0, min(height - target_h, y))
            pad_x, pad_y = max(8, int(target_w * 0.18)), max(8, int(target_h * 0.18))
            box = (max(0, x - pad_x), max(0, y - pad_y), min(width, x + target_w + pad_x), min(height, y + target_h + pad_y))
            score = _corner_activity(image, box) + penalty
            if best is None or score < best[0]:
                best = (score, x, y)
        assert best is not None
        _, x, y = best
        shadow = Image.new("RGBA", mark.size, (0, 0, 0, 0))
        shadow.putalpha(mark.getchannel("A").filter(ImageFilter.GaussianBlur(max(1, int(base * 0.004)))))
        image.alpha_composite(shadow, (min(width - target_w, x + 3), min(height - target_h, y + 4)))
        image.alpha_composite(mark, (x, y))
    return _jpeg(image)


def _has_transparency(data: bytes) -> bool:
    return _open(data, "template").convert("RGBA").getchannel("A").getextrema()[0] < 250


async def has_transparency(data: bytes) -> bool:
    return await asyncio.to_thread(_has_transparency, data)


async def normalize(data: bytes) -> bytes:
    return await asyncio.to_thread(_normalize, data)


async def validate(data: bytes) -> tuple[int, int]:
    return await asyncio.to_thread(_validate, data)


async def match_size(edited: bytes, source: bytes) -> bytes:
    return await asyncio.to_thread(_match_size, edited, source)


async def crop_4_3(data: bytes) -> bytes:
    return await asyncio.to_thread(_crop_4_3, data)


async def brand(data: bytes, logo: bytes | None, template: bytes | None) -> bytes:
    if not logo and not template:
        return data
    return await asyncio.to_thread(_brand, data, logo, template)

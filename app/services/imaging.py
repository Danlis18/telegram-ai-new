"""CPU-bound Pillow operations. Every public coroutine runs the work in a worker thread
so image processing never blocks the event loop (bot, reader and API stay responsive)."""

from __future__ import annotations

import asyncio
import functools
import os
from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageFile, ImageFilter, ImageFont, ImageOps, ImageStat, UnidentifiedImageError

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


# ---- a photo inside another channel's branded card ----------------------------------------------------
# Many channels publish a photo framed by their own card: a coloured background with their logo, a
# bookmaker banner, a label. The photo itself is a clean rectangle inside it. Cutting the card off is
# free and removes everything around the photo, which an AI edit (told to keep the crop) never does.

FRAME_PROBE_SIDE = 360
FRAME_EDGE = 28  # brightness step that counts as an edge
FRAME_MIN_RUN = 0.55  # an edge of the inner photo runs along most of the card
FRAME_MIN_MARGIN = 0.025  # the card shows on every side
FRAME_AREA = (0.30, 0.92)  # the inner photo is a real part of the card, not a detail of it
FRAME_PLAIN_SHARE = 0.40  # the card is mostly one colour; a room around a TV screen is not


def _longest_run(line: bytes, max_gap: int) -> tuple[int, int, int]:
    """Longest run of edge pixels (value 255) allowing small gaps: (length, start, end)."""
    best = (0, 0, 0)
    start = last = -1
    for index, value in enumerate(line):
        if value:
            if start < 0 or index - last - 1 > max_gap:
                start = index
            last = index
            if last - start + 1 > best[0]:
                best = (last - start + 1, start, last)
    return best


def _edge_lines(rgb: Image.Image, *, vertical: bool) -> list[tuple[int, tuple[int, int, int]]]:
    """For every row (or column with ``vertical``): its longest straight edge.

    A step in any colour channel counts: a photo as dark as the green card around it still differs in colour.
    """
    image = rgb.transpose(Image.Transpose.TRANSPOSE) if vertical else rgb
    width, height = image.size
    red, green, blue = ImageChops.difference(image.crop((0, 2, width, height)), image.crop((0, 0, width, height - 2))).split()
    diff = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    edges = diff.point(lambda value: 255 if value > FRAME_EDGE else 0).tobytes()
    gap = max(2, int(0.03 * width))
    return [(row + 1, _longest_run(edges[row * width : (row + 1) * width], gap)) for row in range(height - 2)]


def _frame_box(image: Image.Image) -> tuple[int, int, int, int] | None:
    """The inner photo of a branded card, in ``image`` pixels, or ``None`` for an ordinary photo."""
    scale = FRAME_PROBE_SIDE / max(image.size)
    small = image.convert("RGB").resize((max(8, int(image.width * scale)), max(8, int(image.height * scale))), Image.Resampling.BILINEAR)
    width, height = small.size
    rows, cols = _edge_lines(small, vertical=False), _edge_lines(small, vertical=True)

    def strongest(lines, low, high, *, outer_first: bool):
        """The outermost of the longest edges: a busy photo has long edges inside it too."""
        inside = [line for line in lines if low <= line[0] <= high]
        if not inside:
            return None
        longest = max(line[1][0] for line in inside)
        strong = [line for line in inside if line[1][0] >= 0.9 * longest]
        return min(strong) if outer_first else max(strong)

    top, bottom = strongest(rows, 0, height // 2, outer_first=True), strongest(rows, height // 2, height, outer_first=False)
    left, right = strongest(cols, 0, width // 2, outer_first=True), strongest(cols, width // 2, width, outer_first=False)
    if not (top and bottom and left and right):
        return None
    y0, y1, x0, x1 = top[0], bottom[0], left[0], right[0]
    inner_w, inner_h = x1 - x0, y1 - y0
    margins = (y0 / height, 1 - y1 / height, x0 / width, 1 - x1 / width)
    area = inner_w * inner_h / (width * height)
    if min(margins) < FRAME_MIN_MARGIN or not FRAME_AREA[0] <= area <= FRAME_AREA[1]:
        return None
    # Four long edges that close one rectangle: each runs along its own side of it, not elsewhere.
    for (_, (length, start, end)), low, high, side, full in (
        (top, x0, x1, inner_w, width),
        (bottom, x0, x1, inner_w, width),
        (left, y0, y1, inner_h, height),
        (right, y0, y1, inner_h, height),
    ):
        slack = 0.06 * full
        if length < max(FRAME_MIN_RUN * full, 0.75 * side) or start < low - slack or end > high + slack:
            return None
    # The card around the photo is mostly one colour.
    pixels = list(small.getdata())
    counts: dict[tuple[int, int, int], int] = {}
    for index, (red, green, blue) in enumerate(pixels):
        x, y = index % width, index // width
        if not (x0 <= x <= x1 and y0 <= y <= y1):
            key = (red >> 5, green >> 5, blue >> 5)
            counts[key] = counts.get(key, 0) + 1
    framed = sum(counts.values())
    if not framed or max(counts.values()) / framed < FRAME_PLAIN_SHARE:
        return None
    # Step inside the photo past the card's border line and rounded corners.
    inset = int(0.025 * min(inner_w, inner_h) / scale) + int(2 / scale) + 1
    box = (int(x0 / scale) + inset, int(y0 / scale) + inset, int(x1 / scale) - inset, int(y1 / scale) - inset)
    return box if box[2] - box[0] > 64 and box[3] - box[1] > 64 else None


def _unframe(data: bytes) -> bytes | None:
    image = _open(data, "source").convert("RGB")
    box = _frame_box(image)
    return _jpeg(image.crop(box)) if box else None


async def unframe(data: bytes) -> bytes | None:
    """The photo cut out of another channel's branded card, or ``None`` when it is not in one."""
    return await asyncio.to_thread(_unframe, data)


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


# ---- memes ---------------------------------------------------------------------------------------------
# A meme is the template picture with its caption in a white band above it, the way meme channels post
# them: the caption never covers the picture, whatever the template's layout.
MEME_WIDTH = 1080
MEME_MAX_LINES = 4
MEME_INK = (17, 17, 17)
# The Docker image has DejaVu (fonts-dejavu-core); the others are for running the bot on a laptop.
FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
)


@functools.cache
def _font_path() -> str | None:
    return next((path for path in FONT_PATHS if os.path.exists(path)), None)


def _font(size: int) -> ImageFont.FreeTypeFont:
    path = _font_path()
    return ImageFont.truetype(path, size) if path else ImageFont.load_default(size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if current and draw.textlength(trial, font=font) > width:
            lines.append(current)
            current = word
        else:
            current = trial
    return [*lines, current] if current else lines


def _caption_layout(caption: str, width: int) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """The largest font at which the caption fits the band in a few lines."""
    draw = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    size = 66
    while True:
        font = _font(size)
        lines = _wrap(draw, caption, font, width)
        fits = len(lines) <= MEME_MAX_LINES and all(draw.textlength(line, font=font) <= width for line in lines)
        if fits or size <= 30:
            break
        size -= 4
    # Even lines read better than a full line and a lonely last word: narrow the band while the count holds.
    narrow = width
    while narrow > width // 2 and len(_wrap(draw, caption, font, narrow - 20)) == len(lines):
        narrow -= 20
    return font, _wrap(draw, caption, font, narrow)


def _meme(picture: bytes, caption: str, logo: bytes | None) -> bytes:
    image = _open(picture, "meme").convert("RGB")
    height = max(1, round(image.height * MEME_WIDTH / image.width))
    image = image.resize((MEME_WIDTH, height), Image.Resampling.LANCZOS)
    if logo:
        image = _open(_brand(_jpeg(image), logo, None), "meme").convert("RGB")
    margin = int(MEME_WIDTH * 0.05)
    font, lines = _caption_layout(caption, MEME_WIDTH - 2 * margin)
    ascent, descent = font.getmetrics()
    line_height = int((ascent + descent) * 1.12)
    padding = int(ascent * 0.7)
    band = padding * 2 + line_height * len(lines)
    canvas = Image.new("RGB", (MEME_WIDTH, band + image.height), "white")
    draw = ImageDraw.Draw(canvas)
    for index, line in enumerate(lines):
        x = (MEME_WIDTH - draw.textlength(line, font=font)) / 2
        draw.text((x, padding + index * line_height), line, font=font, fill=MEME_INK)
    canvas.paste(image, (0, band))
    return _jpeg(canvas)


async def meme(picture: bytes, caption: str, logo: bytes | None) -> bytes:
    """The meme: ``caption`` in a white band above the template ``picture``, with the channel's logo."""
    return await asyncio.to_thread(_meme, picture, caption, logo)

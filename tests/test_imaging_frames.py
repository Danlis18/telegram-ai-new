"""Cutting a photo out of another channel's branded card, by code, and leaving ordinary photos alone."""

import io
import random

from PIL import Image, ImageDraw, ImageFilter

from app.services import imaging

INNER = (72, 176, 1008, 978)  # where the photo sits in a 1080×1080 card, as in a real source


def photo(size, *, seed=1) -> Image.Image:
    """Something photo-like: soft shapes and texture, not a flat colour."""
    rng = random.Random(seed)
    image = Image.new("RGB", size, (90, 80, 70))
    draw = ImageDraw.Draw(image)
    for _ in range(60):
        x, y = rng.randrange(size[0]), rng.randrange(size[1])
        radius = rng.randrange(20, max(21, size[0] // 4))
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=tuple(rng.randrange(256) for _ in range(3)))
    noise = Image.effect_noise(size, 40).convert("RGB")
    return Image.blend(image.filter(ImageFilter.GaussianBlur(6)), noise, 0.15)


def card(inner=INNER, *, border=True) -> Image.Image:
    """A channel's card: green background, its logo, a bookmaker banner, a label, the photo inside."""
    image = Image.new("RGB", (1080, 1080), (18, 66, 38))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 36, 186, 116), radius=40, fill=(235, 235, 235))  # the channel logo
    draw.rounded_rectangle((778, 36, 1080, 116), radius=30, fill=(20, 20, 24))  # a bookmaker banner
    draw.rectangle((470, 1036, 610, 1052), fill=(200, 200, 200))  # a label under the photo
    draw.rectangle((40, 1010, 300, 1060), fill=(28, 80, 48))  # faint repeated name
    x0, y0, x1, y1 = inner
    mask = Image.new("L", (x1 - x0, y1 - y0), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, x1 - x0 - 1, y1 - y0 - 1), radius=28, fill=255)
    image.paste(photo((x1 - x0, y1 - y0)), (x0, y0), mask)
    if border:
        draw.rounded_rectangle(inner, radius=28, outline=(255, 255, 255), width=3)
    return image


def jpeg(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=90)
    return buffer.getvalue()


def test_the_photo_is_cut_out_of_a_channel_card():
    box = imaging._frame_box(card())
    assert box is not None
    x0, y0, x1, y1 = box
    assert INNER[0] < x0 <= INNER[0] + 40 and INNER[1] < y0 <= INNER[1] + 40, "inside the photo, past the border and corners"
    assert INNER[2] - 40 <= x1 < INNER[2] and INNER[3] - 40 <= y1 < INNER[3]


def test_a_card_without_a_border_line_is_found_too():
    assert imaging._frame_box(card(border=False)) is not None


async def test_unframe_returns_only_the_photo():
    result = Image.open(io.BytesIO(await imaging.unframe(jpeg(card()))))
    assert 850 <= result.width <= 936 and 720 <= result.height <= 802


async def test_an_ordinary_photo_is_left_alone():
    assert await imaging.unframe(jpeg(photo((1280, 853)))) is None


def test_a_screen_in_a_busy_room_is_not_a_card():
    room = photo((1280, 960), seed=7)
    room.paste(photo((640, 400), seed=3), (320, 280))
    ImageDraw.Draw(room).rectangle((320, 280, 960, 680), outline=(10, 10, 10), width=6)
    assert imaging._frame_box(room) is None


def test_a_photo_with_plain_sky_and_ground_is_not_a_card():
    scene = Image.new("RGB", (1200, 800), (120, 170, 230))
    ImageDraw.Draw(scene).rectangle((0, 560, 1200, 800), fill=(40, 120, 50))
    scene.paste(photo((1200, 300), seed=5), (0, 260))
    assert imaging._frame_box(scene) is None

import colorsys
import itertools
import math
from collections.abc import Iterable
from functools import cache

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from posteryard.render import lines
from posteryard.render.layers import (
    APPLE_BOTTOM,
    NEAR_BLACK,
    RGB,
    WHITE,
    cover,
    font,
    font_for,
    luminance,
    mark,
    radial_shade,
    tracked_width,
    trim,
    vertical_gradient,
)

POSTER = (1000, 1500)
DARK_INK = float(luminance(np.array(NEAR_BLACK, dtype=np.float32)))
MARK_AREA = (0.04, 0.025, 0.25, 0.095)
NUMBER_AREA = (0.06, 0.045, 0.24, 0.18)
ONE_COLOUR_SPREAD = 0.08
ONE_COLOUR_CHROMA = 40.0
LOGO_CONTRAST = 4.5
OWN_COLOUR_CONTRAST = 3.0
FADE_STEPS = (0.0, 1.0, 1.2, 1.4, 1.6, 1.8)
FADE_MAX = 0.92
COLOUR_GAIN = 0.05
WIDE = (1920, 1080)

LOGO_BOX = (0.66, 0.151)
NUMBER_AT = (0.07, 0.05)
NUMBER_CAP = 0.12
NUMBER_FADE = ((0.0, 0.90), (0.5, 0.90), (1.0, 0.53))
CHANNEL_SEAM = 0.627
CHANNEL_TOP_SHADE = ((0.0, 0.45), (0.22, 0.0), (1.0, 0.0))
CHANNEL_LOGO_BOX = (0.42, 0.075)
CHANNEL_LOGO_TOP = 0.045
CHANNEL_MARK_AREA = 0.067
CHANNEL_MARK_MAX_HEIGHT = 0.12
CHANNEL_MARK_MAX_WIDTH = 0.77
CHANNEL_DEFAULT_BAND = ((44, 44, 48), (28, 28, 30))
CHANNEL_BANDS: dict[str, tuple[tuple[int, int, int], tuple[int, int, int]]] = {
    "paramountplus": ((47, 86, 186), (54, 94, 196)),
    "disney": ((58, 95, 96), (76, 120, 118)),
    "crave": ((65, 60, 80), (50, 54, 74)),
    "prime": ((35, 88, 200), (34, 84, 183)),
    "netflix": ((150, 12, 20), (128, 8, 16)),
    "appletv": ((44, 44, 48), (28, 28, 30)),
    "hbomax": ((38, 52, 178), (32, 42, 150)),
    "hulu": ((24, 120, 80), (20, 100, 68)),
    "peacock": ((40, 40, 44), (24, 24, 26)),
    "youtube": ((170, 24, 24), (142, 18, 18)),
}
CHANNEL_CONTRAST = 7.0
CHANNEL_BAND_FALL = 0.85
# The accent each service uses on its own site or app. Never a colour sampled from a logo.
BRAND_COLOURS: dict[str, RGB] = {
    "adn": (0, 150, 255),
    "bbciplayer": (255, 76, 152),
    "cbcgem": (230, 5, 5),
    "channel4": (170, 255, 137),
    "crunchyroll": (255, 94, 0),
    "discovery+": (33, 117, 217),
    "hayu": (255, 40, 90),
    "jiohotstar": (20, 146, 255),
    "movistar": (0, 102, 255),
    "mubi": (0, 20, 137),
    "stan": (0, 114, 251),
    "starz": (26, 209, 211),
    "tubi": (69, 0, 157),
    "viaplay": (216, 12, 80),
}
PLAIN_STILL = ((0.0, 0.0), (0.65, 0.0), (1.0, 0.35))
NUMBER_SHADE: tuple[tuple[float, float], ...] = ((0.0, 0.40), (0.5, 0.20), (1.0, 0.0))
SERVICE_HEIGHT = 0.054
SERVICE_MAX_HEIGHT = 0.085
SERVICE_MAX_WIDTH = 0.2
SERVICE_MARGIN = 0.044
SERVICE_AREA = SERVICE_HEIGHT**2 * 3.7


def mark_size(aspect: float, width: int) -> tuple[int, int]:
    height = min(math.sqrt(SERVICE_AREA / aspect), SERVICE_MAX_HEIGHT, SERVICE_MAX_WIDTH / aspect) * width
    return max(1, round(height * aspect)), max(1, round(height))


def _service_size(service: str, width: int) -> tuple[int, int]:
    src = mark(service, 240)
    return mark_size(src.width / src.height, width)


def _region(art: Image.Image, area: tuple[float, float, float, float]) -> np.ndarray:
    lum = luminance(np.asarray(cover(art, 200, 300).convert("RGB"), dtype=np.float32))
    h, w = lum.shape
    x0, y0, x1, y1 = area
    region: np.ndarray = lum[round(y0 * h) : round(y1 * h), round(x0 * w) : round(x1 * w)]
    return region


def _dark_wins(behind: np.ndarray) -> bool:
    """Apple shades nothing behind a mark: it uses black or white ink, whichever reads better."""
    white = 1.05 / (float(np.percentile(behind, 90)) + 0.05)
    dark = (float(np.percentile(behind, 10)) + 0.05) / (DARK_INK + 0.05)
    return dark > white


def corner_dark(art: Image.Image, area: str) -> bool:
    return _dark_wins(_region(art, MARK_AREA if area == "mark" else NUMBER_AREA))


def _ink_alphas(  # noqa: PLR0913
    size: tuple[int, int],
    logo: Image.Image,
    at: tuple[int, int],
    *,
    lines_below: list[lines.Line],
    centres: list[float],
    label: lines.Label | None,
) -> list[np.ndarray]:
    """One alpha channel per drawn part: the logo first, then each line below it, then the label."""
    parts = [Image.new("RGBA", size) for _ in range(len(lines_below) + 2)]
    parts[0].alpha_composite(logo, at)
    for part, line, centre in zip(parts[1:], lines_below, centres, strict=False):
        lines.draw(part, [line], [centre])
    if label is not None:
        lines.draw_label_above(parts[-1], label, at[1])
    return [np.asarray(part.getchannel("A")) for part in parts]


def dark_logo_reads(
    art: Image.Image, logo: Image.Image, lines_below: list[lines.Line], label: lines.Label | None = None
) -> bool:
    """Dark ink is used for the logo, the lines below it and the label, so each one must read where it sits."""
    canvas = cover(art, *POSTER).convert("RGB")
    pixels = luminance(np.asarray(canvas, dtype=np.float32))
    logo, at, centres = _place_logo(canvas.size, logo, lines_below)
    alphas = _ink_alphas(canvas.size, logo, at, lines_below=lines_below, centres=centres, label=label)
    masks = [alpha > 127 for alpha in alphas]
    if not masks[0].any():
        return False
    return all(
        (float(np.percentile(pixels[mask], 10)) + 0.05) / (DARK_INK + 0.05) >= LOGO_CONTRAST
        for mask in masks
        if mask.any()
    )


def one_colour(logo: Image.Image) -> bool:
    """A logo drawn in one colour can be drawn in another without changing its design."""
    rgba = np.asarray(logo.convert("RGBA"), dtype=np.float32)
    ink = rgba[rgba[..., 3] > 200][:, :3]
    if len(ink) < 50:
        return False
    spread = float((ink.max(axis=1) - ink.min(axis=1)).mean())
    return float(luminance(ink).std()) <= ONE_COLOUR_SPREAD and spread <= ONE_COLOUR_CHROMA


def recolour(logo: Image.Image, ink: RGB) -> Image.Image:
    out = Image.new("RGBA", logo.size, (*ink, 255))
    out.putalpha(logo.convert("RGBA").getchannel("A"))
    return out


def _service(canvas: Image.Image, service: str, ink: RGB = WHITE) -> None:
    margin = round(SERVICE_MARGIN * canvas.width)
    size = _service_size(service, canvas.width)
    logo = mark(service, size[1], ink).resize(size, Image.Resampling.LANCZOS)
    canvas.alpha_composite(logo, (margin, margin))


def _season_number(canvas: Image.Image, number: int, ink: RGB = WHITE) -> None:
    w, h = canvas.size
    if ink == WHITE:
        canvas.alpha_composite(radial_shade(canvas.size, (0, 0), (0.58 * w, 0.42 * h), NUMBER_SHADE))
    glyphs = Image.new("L", (w, h), 0)
    ImageDraw.Draw(glyphs).text(
        (w // 4, h // 4), str(number), font=font("Bold", round(NUMBER_CAP * h / 0.727)), fill=255
    )
    box = glyphs.getbbox()
    if box is None:
        return
    glyphs = glyphs.crop(box)
    xs, alphas = zip(*NUMBER_FADE, strict=True)
    fade = np.interp(np.linspace(0, 1, glyphs.height), xs, alphas)[:, None]
    layer = Image.new("RGBA", glyphs.size, (*ink, 0))
    layer.putalpha(Image.fromarray((np.asarray(glyphs, dtype=np.float32) * fade).astype(np.uint8)))
    canvas.alpha_composite(layer, (round(NUMBER_AT[0] * w), round(NUMBER_AT[1] * h)))


def _place_logo(
    size: tuple[int, int], logo: Image.Image, lines_below: list[lines.Line]
) -> tuple[Image.Image, tuple[int, int], list[float]]:
    w, h = size
    logo = logo.convert("RGBA")
    scale = min(LOGO_BOX[0] * w / logo.width, LOGO_BOX[1] * h / logo.height)
    logo = logo.resize(
        (max(1, round(logo.width * scale)), max(1, round(logo.height * scale))), Image.Resampling.LANCZOS
    )
    logo_bottom, centres = lines.stack(lines_below)
    return logo, ((w - logo.width) // 2, round(logo_bottom * h) - logo.height), centres


def own_colour_reads(
    art: Image.Image, logo: Image.Image, lines_below: list[lines.Line], label: lines.Label | None, fade: float
) -> bool:
    """A one-colour logo keeps its own colour only when it reads on the faded art behind it."""
    canvas = cover(art, *POSTER).convert("RGBA")
    placed, at, centres = _place_logo(canvas.size, logo, lines_below)
    mask = _ink_alphas(canvas.size, placed, at, lines_below=lines_below, centres=centres, label=label)[0] > 127
    if not mask.any():
        return True
    canvas.alpha_composite(_fade(canvas.size, fade))
    behind = luminance(np.asarray(canvas.convert("RGB"), dtype=np.float32)[mask])
    rgba = np.asarray(logo.convert("RGBA"), dtype=np.float32)
    ink = float(np.median(luminance(rgba[rgba[..., 3] > 200][:, :3])))
    ratio = (np.maximum(ink, behind) + 0.05) / (np.minimum(ink, behind) + 0.05)
    return float(np.percentile(ratio, 10)) >= OWN_COLOUR_CONTRAST


def _fade(size: tuple[int, int], strength: float) -> Image.Image:
    return vertical_gradient(size, [(x, min(a * strength, FADE_MAX)) for x, a in APPLE_BOTTOM])


def _white_contrast(pixels: np.ndarray, mask: np.ndarray, alpha: float) -> float:
    behind = pixels[mask]
    lum = luminance(behind)
    if alpha >= 1:
        return 1.05 / (float(np.percentile(lum, 90)) + 0.05)
    ink = luminance(alpha * 255 + (1 - alpha) * behind)
    return float(np.percentile((ink + 0.05) / (lum + 0.05), 10))


def _colour_share(pixels: np.ndarray, ink: np.ndarray, mask: np.ndarray) -> float:
    """How much of a logo reads in its own colours."""
    behind = luminance(pixels[mask])
    ratio = (np.maximum(ink, behind) + 0.05) / (np.minimum(ink, behind) + 0.05)
    return float((ratio >= OWN_COLOUR_CONTRAST).mean())


def fade_strength(
    art: Image.Image, logo: Image.Image, lines_below: list[lines.Line], label: lines.Label | None = None
) -> float:
    """No fade only when the logo, every line and the label read in white on the bare art.

    Captions are drawn translucent, so each line is scored at the alpha it is drawn with. Under a logo of several
    colours the fade then deepens until a deeper one makes little more of the logo read.
    """
    canvas = cover(art, *POSTER).convert("RGBA")
    colours = not one_colour(logo)
    logo, at, centres = _place_logo(canvas.size, logo, lines_below)
    alphas = _ink_alphas(canvas.size, logo, at, lines_below=lines_below, centres=centres, label=label)
    masks = [alpha > 127 for alpha in alphas]
    if not masks[0].any():
        return 1.0
    drawn = [1.0] + [
        float(np.median(a[m])) / 255 if m.any() else 1.0 for a, m in zip(alphas[1:], masks[1:], strict=True)
    ]

    @cache
    def faded(strength: float) -> np.ndarray:
        shaded = canvas.copy()
        if strength:
            shaded.alpha_composite(_fade(canvas.size, strength))
        return np.asarray(shaded.convert("RGB"), dtype=np.float32)

    def reads(strength: float) -> bool:
        checked = len(masks) if strength == 0 else 1
        return all(
            _white_contrast(faded(strength), m, a) >= LOGO_CONTRAST
            for m, a in zip(masks[:checked], drawn[:checked], strict=True)
            if m.any()
        )

    white = next((s for s in FADE_STEPS if reads(s)), FADE_STEPS[-1])
    if not colours:
        return white
    layer = Image.new("RGBA", canvas.size)
    layer.alpha_composite(logo, at)
    solid = np.asarray(layer.getchannel("A")) > 200
    if not solid.any():
        return white
    ink = luminance(np.asarray(layer.convert("RGB"), dtype=np.float32)[solid])
    enough = _colour_share(faded(FADE_STEPS[-1]), ink, solid) - COLOUR_GAIN
    return next(s for s in FADE_STEPS if s >= white and _colour_share(faded(s), ink, solid) >= enough)


def tile_poster(  # noqa: PLR0913
    art: Image.Image,
    logo: Image.Image,
    *,
    lines_below: list[lines.Line],
    label: lines.Label | None = None,
    number: int | None = None,
    service: str | None = None,
    ink: RGB = WHITE,
    corner_ink: RGB = WHITE,
    fade: float = 1.0,
) -> Image.Image:
    canvas = cover(art, *POSTER).convert("RGBA")
    if ink == WHITE and fade:
        canvas.alpha_composite(_fade(canvas.size, fade))
    logo, at, centres = _place_logo(canvas.size, logo, lines_below)
    logo_top = at[1]
    canvas.alpha_composite(logo, at)
    lines.draw(canvas, lines_below, centres, ink)
    if label is not None:
        lines.draw_label_above(canvas, label, logo_top, ink)
    if number is not None:
        _season_number(canvas, number, corner_ink)
    if service:
        _service(canvas, service, corner_ink)
    return canvas.convert("RGB")


def episode_still(still: Image.Image, number: int, title: str | None, prefer: str = "") -> Image.Image:
    image = cover(still, *WIDE, (0.5, 0.5))
    if title is None:
        shaded = image.convert("RGBA")
        shaded.alpha_composite(vertical_gradient(shaded.size, PLAIN_STILL))
        return shaded.convert("RGB")
    w, h = image.size
    colour = image.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
    assert isinstance(colour, tuple)
    ramp = Image.linear_gradient("L").resize((w, h))
    mask = ramp.point(lambda v: round(min(max((v / 255 - 0.68) / 0.22, 0.0), 1.0) * 255))
    image = Image.composite(image.filter(ImageFilter.GaussianBlur(w * 0.022)), image, mask)
    image = Image.composite(Image.new("RGB", image.size, colour[:3]), image, mask.point(lambda v: round(v * 0.55)))
    ink = WHITE if sum(colour[:3]) / 3 < 150 else NEAR_BLACK
    pen = ImageDraw.Draw(image)
    x = round(0.031 * w)
    pen.text(
        (x, h - round(0.128 * h)), f"EPISODE {number}", font=font("SemiBold", round(0.0172 * w)), fill=ink, anchor="lm"
    )
    face = font_for(title, "SemiBold", round(0.0297 * w), prefer)
    pen.text((x, h - round(0.072 * h)), _fit(title, face, w - 2 * x), font=face, fill=ink, anchor="lm")
    return image


def _fit(text: str, face: ImageFont.FreeTypeFont, max_width: int) -> str:
    if tracked_width(text, face, 0) <= max_width:
        return text
    while text and tracked_width(text + "…", face, 0) > max_width:
        text = text[:-1].rstrip()
    return text + "…"


def _hls(h: float, lightness: float, s: float) -> RGB:
    r, g, b = colorsys.hls_to_rgb(h, lightness, s)
    return round(r * 255), round(g * 255), round(b * 255)


@cache
def _deepened(colour: RGB) -> tuple[RGB, RGB]:
    h, lightness, s = colorsys.rgb_to_hls(*(v / 255 for v in colour))
    top = colour
    while 1.05 / (float(luminance(np.array(top, float))) + 0.05) < CHANNEL_CONTRAST:
        lightness -= 0.005
        top = _hls(h, lightness, s)
    return top, _hls(h, lightness * CHANNEL_BAND_FALL, s)


def channel_band(keys: Iterable[str]) -> tuple[RGB, RGB]:
    for key in keys:
        if key in CHANNEL_BANDS:
            return CHANNEL_BANDS[key]
        if key in BRAND_COLOURS:
            return _deepened(BRAND_COLOURS[key])
    return CHANNEL_DEFAULT_BAND


def channel_tile(
    art: Image.Image, logo: Image.Image | None, service: str, band: tuple[RGB, RGB] | None = None
) -> Image.Image:
    w, h = POSTER
    split = round(CHANNEL_SEAM * h)
    canvas = Image.new("RGBA", POSTER)
    canvas.paste(cover(art, w, split, (0.5, 0.25)), (0, 0))
    canvas.alpha_composite(vertical_gradient((w, split), CHANNEL_TOP_SHADE), (0, 0))
    if logo is not None:
        logo = logo.convert("RGBA")
        scale = min(CHANNEL_LOGO_BOX[0] * w / logo.width, CHANNEL_LOGO_BOX[1] * h / logo.height)
        logo = logo.resize(
            (max(1, round(logo.width * scale)), max(1, round(logo.height * scale))), Image.Resampling.LANCZOS
        )
        canvas.alpha_composite(logo, ((w - logo.width) // 2, round(CHANNEL_LOGO_TOP * h)))
    top, bottom = band or channel_band([service])
    fill = np.linspace(np.array(top, float), np.array(bottom, float), h - split)[:, None, :].repeat(w, axis=1)
    canvas.paste(Image.fromarray(fill.astype(np.uint8), "RGB"), (0, split))
    src = mark(service, 400)
    aspect = src.width / src.height
    height = min(
        math.sqrt(CHANNEL_MARK_AREA * w / h / aspect), CHANNEL_MARK_MAX_HEIGHT, CHANNEL_MARK_MAX_WIDTH * w / h / aspect
    )
    sign = mark(service, max(1, round(height * h)))
    canvas.alpha_composite(sign, ((w - sign.width) // 2, round((split + h) / 2 - sign.height / 2)))
    return canvas.convert("RGB")


def text_logo(title: str, ink: RGB = WHITE, prefer: str = "", rows: int = 2) -> Image.Image:
    face = font_for(title, "Bold", 200, prefer)
    words = title[:TEXT_LOGO_CHARS].split()[:TEXT_LOGO_WORDS]
    if not face.getlength("".join(words)):
        raise ValueError(f"the title {title!r} has nothing to draw")
    lines = _rows(words, face, rows)
    width = round(max(face.getlength(row) for row in lines)) + 2 * TEXT_LOGO_MARGIN
    height = round(len(lines) * face.size * 1.1) + 2 * TEXT_LOGO_MARGIN
    layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    pen = ImageDraw.Draw(layer)
    for i, row in enumerate(lines):
        middle = TEXT_LOGO_MARGIN + (i + 0.5) * face.size * 1.1
        pen.text((width / 2, middle), row, font=face, fill=(*ink, 255), anchor="mm")
    return trim(layer)


# Part of the fingerprint and the stored measurements of every image with a `text_logo` title. Change it when its output
# changes.
TEXT_RULE = 2
TEXT_LOGO_CANDIDATES = 8
# Letters with stacked marks, such as Thai and Telugu, reach far outside their row. A small margin cuts them.
TEXT_LOGO_MARGIN = 100
# The number of splits grows with the square of the words. A guide title has no length limit.
TEXT_LOGO_WORDS = 40
# The canvas grows with the width of the longest row. It must stay far below the container's memory limit.
TEXT_LOGO_CHARS = 300


def _rows(words: list[str], face: ImageFont.FreeTypeFont, rows: int) -> list[str]:
    """The split of the words into at most `rows` rows that draws largest in the logo box.

    Estimate every split from the word widths, then measure only the best few. Measuring every split of a
    long guide title takes hours.
    """
    box = (LOGO_BOX[0] * POSTER[0], LOGO_BOX[1] * POSTER[1])
    space = face.getlength(" ")
    ends = list(itertools.accumulate((face.getlength(word) for word in words), initial=0.0))

    def estimate(cuts: tuple[int, ...]) -> float:
        bounds = (0, *cuts, len(words))
        width = max(ends[b] - ends[a] + space * (b - a - 1) for a, b in itertools.pairwise(bounds))
        return min(box[0] / width, box[1] / ((len(bounds) - 1) * face.size * 1.1)) if width else 0.0

    def scale(cuts: tuple[int, ...]) -> float:
        bounds = (0, *cuts, len(words))
        width = max(face.getlength(" ".join(words[a:b])) for a, b in itertools.pairwise(bounds))
        return min(box[0] / width, box[1] / ((len(bounds) - 1) * face.size * 1.1))

    splits: list[tuple[int, ...]] = [()]
    for cut in range(1, len(words)):
        splits.append((cut,))
        if rows >= 3:
            splits += [(cut, end) for end in range(cut + 1, len(words))]
    best = sorted(range(len(splits)), key=lambda i: -estimate(splits[i]))[:TEXT_LOGO_CANDIDATES]
    chosen = max((splits[i] for i in sorted(best)), key=scale)
    return [" ".join(words[a:b]) for a, b in itertools.pairwise((0, *chosen, len(words)))]


def background(art: Image.Image) -> Image.Image:
    return cover(art, *WIDE, (0.5, 0.5))

"""Background loader and bottom-anchored random cropping for Zorix tail asset."""

from __future__ import annotations
import math
import random
from pathlib import Path

import cairo
from PIL import Image

from ..consts import TAIL_ASSET_PATH
from .theme import CARD_WIDTH, MIN_CARD_HEIGHT


_cached_tail: tuple[Path, Image.Image, int] | None = None


def clear_tail_cache() -> None:
	"""Reset the cached tail image (intended for tests)."""
	global _cached_tail
	_cached_tail = None


def find_lowest_non_empty_row(image: Image.Image) -> int:
	"""Scan rows from bottom to top and return the lowest row containing any non-transparent pixel."""
	width, height = image.size
	if height <= 0 or width <= 0:
		return 0

	if "A" not in image.getbands():
		return height - 1

	alpha = image.getchannel("A")
	for y in range(height - 1, -1, -1):
		_, max_alpha = alpha.crop((0, y, width, y + 1)).getextrema()
		if max_alpha > 0:
			return y

	return 0


def compute_tail_crop_box(
	orig_w: int,
	orig_h: int,
	lowest_non_empty_y: int,
	target_width: int = CARD_WIDTH,
	max_target_height: int = MIN_CARD_HEIGHT,
	rng: random.Random | None = None,
) -> tuple[int, int, int, int]:
	"""Compute a random crop box ``(x1, y1, x2, y2)`` anchored at the bottom-right fur boundary.

	Constraints:
	- Bottom edge ``y2`` is fixed at ``lowest_non_empty_y + 1`` so the tail bottom is never cut.
	- Right edge ``x2`` is fixed at ``orig_w`` so only the top/left edges are cropped.
	- Both cropped width and height are at least 1:2 of the original dimensions (``ceil(dim / 2)``).
	- Resulting aspect guarantees ``scaled_h <= max_target_height`` when resized to ``target_width``.
	"""
	chooser = rng if rng is not None else random

	y2 = min(orig_h, lowest_non_empty_y + 1)
	min_crop_h = min(y2, math.ceil(orig_h / 2))
	max_crop_h_for_card = math.floor(orig_w * max_target_height / target_width)
	max_crop_h = max(min_crop_h, min(y2, max_crop_h_for_card))

	crop_h = chooser.randint(min_crop_h, max_crop_h)

	min_crop_w = min(
		orig_w,
		max(math.ceil(orig_w / 2), math.ceil(crop_h * target_width / max_target_height)),
	)
	crop_w = chooser.randint(min_crop_w, orig_w)

	x2 = orig_w
	x1 = max(0, x2 - crop_w)
	y1 = max(0, y2 - crop_h)
	return (x1, y1, x2, y2)


def load_tail_asset(asset_path: Path = TAIL_ASSET_PATH) -> tuple[Image.Image, int] | None:
	"""Load and cache the Zorix tail RGBA image along with its lowest non-empty row."""
	global _cached_tail
	resolved = Path(asset_path)
	if _cached_tail is not None and _cached_tail[0] == resolved:
		return _cached_tail[1], _cached_tail[2]

	if not resolved.exists():
		return None

	with Image.open(resolved) as img:
		rgba = img.convert("RGBA")
	lowest_y = find_lowest_non_empty_row(rgba)
	_cached_tail = (resolved, rgba, lowest_y)
	return rgba, lowest_y


def crop_and_scale_tail(
	image: Image.Image,
	target_width: int = CARD_WIDTH,
	max_target_height: int = MIN_CARD_HEIGHT,
	lowest_non_empty_y: int | None = None,
	rng: random.Random | None = None,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
	"""Randomly crop *image* anchored at the lowest non-empty row and scale to *target_width*."""
	orig_w, orig_h = image.size
	if lowest_non_empty_y is None:
		lowest_non_empty_y = find_lowest_non_empty_row(image)

	box = compute_tail_crop_box(
		orig_w,
		orig_h,
		lowest_non_empty_y,
		target_width=target_width,
		max_target_height=max_target_height,
		rng=rng,
	)
	x1, y1, x2, y2 = box
	crop_w = x2 - x1
	crop_h = y2 - y1

	cropped = image.crop(box)
	scaled_h = max(1, min(max_target_height, round(target_width * crop_h / crop_w)))
	resized = cropped.resize((target_width, scaled_h), Image.Resampling.LANCZOS)

	black_bg = Image.new("RGBA", (target_width, scaled_h), (0, 0, 0, 255))
	composited = Image.alpha_composite(black_bg, resized)
	return composited, box


def pil_opaque_to_cairo(image: Image.Image) -> cairo.ImageSurface:
	"""Convert an opaque RGBA PIL image to a Cairo ARGB32 ImageSurface."""
	rgba = image.convert("RGBA")
	r, g, b, a = rgba.split()
	bgra = Image.merge("RGBA", (b, g, r, a))
	width, height = bgra.size
	raw = bytearray(bgra.tobytes("raw", "RGBA"))
	return cairo.ImageSurface.create_for_data(
		raw, cairo.FORMAT_ARGB32, width, height, width * 4,
	)


def min_card_height_for_tail(
	target_width: int = CARD_WIDTH,
	asset_path: Path = TAIL_ASSET_PATH,
) -> int:
	"""Return minimum card height that fits at least a 1:2 proportional crop of the tail without clipping."""
	loaded = load_tail_asset(asset_path)
	if loaded is None:
		return MIN_CARD_HEIGHT
	rgba, _ = loaded
	orig_w, orig_h = rgba.size
	min_crop_h = math.ceil(orig_h / 2)
	min_tail_h = round(target_width * min_crop_h / orig_w) + 20
	return max(MIN_CARD_HEIGHT, min_tail_h)


def render_tail_surface(
	target_width: int = CARD_WIDTH,
	max_target_height: int = MIN_CARD_HEIGHT,
	asset_path: Path = TAIL_ASSET_PATH,
	rng: random.Random | None = None,
) -> cairo.ImageSurface | None:
	"""Return a randomly cropped, scaled, black-composited Cairo surface for the tail asset."""
	loaded = load_tail_asset(asset_path)
	if loaded is None:
		return None
	rgba, lowest_y = loaded
	composited, _ = crop_and_scale_tail(
		rgba,
		target_width=target_width,
		max_target_height=max_target_height,
		lowest_non_empty_y=lowest_y,
		rng=rng,
	)
	return pil_opaque_to_cairo(composited)

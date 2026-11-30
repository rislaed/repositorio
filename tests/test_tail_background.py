"""Tests for Zorix tail background scanning, bottom-anchored cropping, and black compositing."""

from __future__ import annotations
import math
import random

from PIL import Image

from repositorio.consts import TAIL_ASSET_PATH
from repositorio.renderer.background import (
	clear_tail_cache,
	compute_tail_crop_box,
	crop_and_scale_tail,
	find_lowest_non_empty_row,
	load_tail_asset,
	min_card_height_for_tail,
)
from repositorio.renderer.theme import CARD_WIDTH, MIN_CARD_HEIGHT


def _make_synthetic_tail(width: int, height: int, fill_bottom_y: int) -> Image.Image:
	"""Create an RGBA image filled with orange up to *fill_bottom_y* (inclusive), transparent below."""
	img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
	if fill_bottom_y >= 0:
		patch = Image.new("RGBA", (width, fill_bottom_y + 1), (220, 110, 20, 255))
		img.paste(patch, (0, 0))
	return img


def test_find_lowest_non_empty_row_stops_at_first_opaque_pixel():
	img = _make_synthetic_tail(160, 120, fill_bottom_y=83)
	assert find_lowest_non_empty_row(img) == 83


def test_find_lowest_non_empty_row_handles_single_non_empty_pixel():
	img = Image.new("RGBA", (160, 120), (0, 0, 0, 0))
	img.putpixel((42, 95), (255, 128, 0, 1))
	assert find_lowest_non_empty_row(img) == 95


def test_crop_box_always_anchors_at_lowest_non_empty_bottom_and_respects_half_min():
	orig_w, orig_h, lowest_y = 400, 300, 224  # 4:3, lowest_y = 75%
	max_h = max(MIN_CARD_HEIGHT, round(CARD_WIDTH * math.ceil(orig_h / 2) / orig_w) + 20)
	rng = random.Random(42)
	for _ in range(30):
		x1, y1, x2, y2 = compute_tail_crop_box(
			orig_w, orig_h, lowest_y,
			target_width=CARD_WIDTH,
			max_target_height=max_h,
			rng=rng,
		)
		assert y2 == lowest_y + 1  # Bottom curve never cut
		assert x2 == orig_w
		assert y1 >= 0 and x1 >= 0
		assert (x2 - x1) >= math.ceil(orig_w / 2)
		assert (y2 - y1) >= math.ceil(orig_h / 2)
		scaled_h = round(CARD_WIDTH * (y2 - y1) / (x2 - x1))
		assert scaled_h <= max_h


def test_crop_and_scale_produces_visually_distinct_crops():
	img = Image.new("RGBA", (400, 300), (0, 0, 0, 0))
	# Paint non-uniform pattern so different crop boxes produce distinct pixel buffers
	for y in range(225):
		for x in range(400):
			img.putpixel((x, y), ((x * 3) % 256, (y * 5) % 256, 120, 255))

	max_h = max(MIN_CARD_HEIGHT, round(CARD_WIDTH * 150 / 400) + 20)
	signatures = set()
	for seed in range(8):
		composited, box = crop_and_scale_tail(
			img,
			target_width=CARD_WIDTH,
			max_target_height=max_h,
			rng=random.Random(seed),
		)
		assert composited.width == CARD_WIDTH
		assert composited.height <= max_h
		assert box[3] == 225
		signatures.add(box)

	assert len(signatures) > 1


def test_real_zorix_tail_asset_is_4_to_3_and_produces_varied_crops():
	clear_tail_cache()
	loaded = load_tail_asset(TAIL_ASSET_PATH)
	assert loaded is not None, f"Missing asset at {TAIL_ASSET_PATH}"

	rgba, lowest_y = loaded
	w, h = rgba.size
	assert math.isclose(w / h, 4 / 3, rel_tol=0.01)

	floor_h = min_card_height_for_tail(CARD_WIDTH, TAIL_ASSET_PATH)
	assert MIN_CARD_HEIGHT == CARD_WIDTH // 4

	boxes = set()
	for seed in range(10):
		composited, box = crop_and_scale_tail(
			rgba,
			target_width=CARD_WIDTH,
			max_target_height=floor_h,
			lowest_non_empty_y=lowest_y,
			rng=random.Random(seed),
		)
		assert composited.width == CARD_WIDTH
		assert composited.height <= floor_h
		assert box[3] == lowest_y + 1
		assert (box[2] - box[0]) >= math.ceil(w / 2)
		assert (box[3] - box[1]) >= math.ceil(h / 2)
		boxes.add(box)

	assert len(boxes) > 1

"""Reusable drawing primitives for event card rendering."""

from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass
import io
import math
import random

import cairo

from ..consts import MAX_TITLE_LINES
from ..i18n import Translator
from .background import min_card_height_for_tail, render_tail_surface
from .fonts import ensure_bundled_fonts
from .markdown import draw_markdown_block, measure_markdown_block
from .svg_icons import draw_svg_icon
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_PR_CLOSED,
	ACCENT_RELEASE,
	ARROW_THICKNESS,
	AVATAR_RENDER_RADIUS,
	AVATAR_RENDER_SIZE,
	BRANCH_ARROW_COLOR,
	BRANCH_ICON_ARCHIVE,
	BRANCH_ICON_BUG,
	BRANCH_ICON_DEFAULT,
	BRANCH_ICON_FEATURE,
	BRANCH_ICON_WIP,
	BRANCH_PILL_BG,
	BRANCH_PILL_BORDER,
	BRANCH_PILL_TEXT,
	CARD_BG,
	CARD_BORDER,
	CARD_PADDING,
	CARD_WIDTH,
	COLOR_ADDITIONS,
	COLOR_CONFLICT,
	COLOR_DELETIONS,
	COLOR_MERGEABLE,
	COLOR_PENDING,
	ACCENT_CI_CANCELED,
	CROSS_SIZE,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_HEADER,
	FONT_SIZE_SMALL,
	FONT_SIZE_STAT,
	FONT_SIZE_TITLE,
	HEADER_HEIGHT,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	MIN_CARD_HEIGHT,
	PILL_BORDER_RADIUS,
	PILL_FONT_SIZE,
	PILL_PADDING_H,
	PILL_PADDING_V,
	PR_BADGE_BG,
	PR_BADGE_BORDER,
	PR_BADGE_TEXT,
	SECTION_GAP,
	TEXT_MUTED,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
	TEXT_SHADOW,
)

ensure_bundled_fonts()

BRANCH_ICON_SIZE = 13
BRANCH_ICON_GAP = 6


# ---------------------------------------------------------------------------
# Rounded rectangle
# ---------------------------------------------------------------------------

def draw_rounded_rect_path(
	ctx: cairo.Context,
	x: float,
	y: float,
	w: float,
	h: float,
	r: float,
) -> None:
	"""Add a rounded-rectangle sub-path. Does NOT fill or stroke."""
	r = min(r, w / 2, h / 2)
	ctx.new_sub_path()
	ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
	ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
	ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
	ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
	ctx.close_path()


# ---------------------------------------------------------------------------
# Card creation / export
# ---------------------------------------------------------------------------

@dataclass(frozen=True, slots=True)
class CardLayoutMetrics:
	"""Vertical spacing and footer sizing adapted when a fixed card height constrains content."""
	pad_y: float
	header_h: float
	section_gap: float
	element_gap: float
	footer_meta_gap: float
	avatar_size: int
	line_height_body: int


def resolve_card_metrics(height: int, raw_height: float) -> CardLayoutMetrics:
	"""Return compact layout metrics when *height* is tighter than natural *raw_height*."""
	if height >= raw_height and height > 145:
		return CardLayoutMetrics(
			pad_y=float(CARD_PADDING),
			header_h=float(HEADER_HEIGHT),
			section_gap=float(SECTION_GAP),
			element_gap=float(ELEMENT_GAP),
			footer_meta_gap=8.0,
			avatar_size=AVATAR_RENDER_SIZE,
			line_height_body=LINE_HEIGHT_BODY,
		)
	if height <= 145:
		return CardLayoutMetrics(
			pad_y=10.0,
			header_h=28.0,
			section_gap=6.0,
			element_gap=6.0,
			footer_meta_gap=4.0,
			avatar_size=28,
			line_height_body=20,
		)
	if height <= 185:
		return CardLayoutMetrics(
			pad_y=14.0,
			header_h=28.0,
			section_gap=8.0,
			element_gap=6.0,
			footer_meta_gap=4.0,
			avatar_size=34,
			line_height_body=22,
		)
	return CardLayoutMetrics(
		pad_y=float(CARD_PADDING),
		header_h=float(HEADER_HEIGHT),
		section_gap=float(SECTION_GAP),
		element_gap=float(ELEMENT_GAP),
		footer_meta_gap=8.0,
		avatar_size=AVATAR_RENDER_SIZE,
		line_height_body=LINE_HEIGHT_BODY,
	)


def resolve_card_height(
	raw_height: int | float,
	width: int = CARD_WIDTH,
	*,
	draw_tail: bool = True,
	min_size_mode: str = "auto",
) -> int:
	"""Compute card height: dynamic in ``auto`` mode, or exact fixed dimensions otherwise."""
	content_h = max(1, int(math.ceil(raw_height)))
	mode = (min_size_mode or "auto").strip().lower()
	if mode == "4:1":
		return max(1, width // 4)
	if mode == "3:1":
		return max(1, width // 3)
	if mode == "2:1":
		return max(1, width // 2)
	if mode == "16:9":
		return max(1, round(width * 9 / 16))
	if mode == "tail":
		return min_card_height_for_tail(width) if draw_tail else MIN_CARD_HEIGHT
	return content_h


def apply_crisp_font_options(ctx: cairo.Context) -> None:
	"""Disable Windows ClearType RGB subpixel fringing in favour of clean grayscale AA."""
	opts = cairo.FontOptions()
	opts.set_antialias(cairo.ANTIALIAS_GRAY)
	opts.set_hint_style(cairo.HINT_STYLE_SLIGHT)
	opts.set_hint_metrics(cairo.HINT_METRICS_OFF)
	ctx.set_font_options(opts)


def create_card(
	width: int,
	height: int,
	*,
	tail_rng: random.Random | None = None,
	draw_tail: bool = True,
	min_size_mode: str = "auto",
) -> tuple[cairo.ImageSurface, cairo.Context]:
	"""Create an ARGB32 surface on pure black, composite Zorix tail at top, and draw border."""
	final_height = resolve_card_height(height, width, draw_tail=draw_tail, min_size_mode=min_size_mode)
	surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, final_height)
	ctx = cairo.Context(surface)
	apply_crisp_font_options(ctx)

	# Pure black canvas
	ctx.rectangle(0, 0, width, final_height)
	ctx.set_source_rgb(*CARD_BG)
	ctx.fill()

	# Zorix tail layered on top of black background at y=0
	if draw_tail:
		tail_surface = render_tail_surface(
			target_width=width,
			max_target_height=final_height,
			rng=tail_rng,
		)
		if tail_surface is not None:
			ctx.save()
			ctx.rectangle(0, 0, width, final_height)
			ctx.clip()
			ctx.set_source_surface(tail_surface, 0, 0)
			ctx.paint()
			ctx.restore()

	# Subtle 1px edge border
	ctx.rectangle(0.5, 0.5, width - 1, final_height - 1)
	ctx.set_source_rgb(*CARD_BORDER)
	ctx.set_line_width(1)
	ctx.stroke()

	return surface, ctx


def card_to_png(surface: cairo.ImageSurface) -> bytes:
	"""Serialise a surface to PNG bytes."""
	buf = io.BytesIO()
	surface.write_to_png(buf)
	return buf.getvalue()


# ---------------------------------------------------------------------------
# Font helpers
# ---------------------------------------------------------------------------

def set_font(
	ctx: cairo.Context,
	family: str,
	size: float,
	bold: bool = False,
) -> None:
	"""Select a font face and size on *ctx* (always normal slant, no italics)."""
	weight = cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL
	ctx.select_font_face(family, cairo.FONT_SLANT_NORMAL, weight)
	ctx.set_font_size(size)


def centered_baseline(ctx: cairo.Context, center_y: float, sample: str = "A") -> float:
	"""Return text baseline y so the font cap-height (or *sample*) is vertically centered at *center_y*."""
	ext = ctx.text_extents(sample)
	return center_y - ext.y_bearing - ext.height / 2


def draw_text_shadowed(
	ctx: cairo.Context,
	x: float,
	y: float,
	text: str,
	color: tuple[float, float, float],
) -> None:
	"""Draw text with a crisp 1px dark shadow for legibility over fur highlights."""
	sr, sg, sb, sa = TEXT_SHADOW
	ctx.set_source_rgba(sr, sg, sb, sa)
	ctx.move_to(x + 1, y + 1)
	ctx.show_text(text)

	ctx.set_source_rgb(*color)
	ctx.move_to(x, y)
	ctx.show_text(text)


def measure_text(ctx: cairo.Context, text: str) -> tuple[float, float]:
	"""Return (width, height) for *text* under the current font."""
	extents = ctx.text_extents(text)
	return extents.x_advance, extents.height


# ---------------------------------------------------------------------------
# Single-line text with ellipsis
# ---------------------------------------------------------------------------

def truncate_to_width(ctx: cairo.Context, text: str, max_width: float) -> str:
	"""Truncate *text* with '…' so it fits within *max_width* under current font."""
	if max_width <= 0:
		return ""
	tw, _ = measure_text(ctx, text)
	if tw <= max_width:
		return text

	ellipsis = "…"
	ew, _ = measure_text(ctx, ellipsis)
	if ew > max_width:
		return ""

	low, high = 0, len(text)
	best = ""
	while low <= high:
		mid = (low + high) // 2
		candidate = text[:mid].rstrip() + ellipsis
		cw, _ = measure_text(ctx, candidate)
		if cw <= max_width:
			best = candidate
			low = mid + 1
		else:
			high = mid - 1
	return best or ellipsis


def draw_text_ellipsis(
	ctx: cairo.Context,
	x: float,
	y: float,
	text: str,
	max_width: float,
	color: tuple[float, float, float],
) -> float:
	"""Draw a single line of text, truncating with '…' if it overflows.

	*y* is the text baseline. Returns the actual width drawn.
	"""
	fitted = truncate_to_width(ctx, text, max_width)
	if not fitted:
		return 0.0
	draw_text_shadowed(ctx, x, y, fitted, color)
	tw, _ = measure_text(ctx, fitted)
	return tw


# ---------------------------------------------------------------------------
# Multi-line word-wrapped text block
# ---------------------------------------------------------------------------

def _split_long_word(ctx: cairo.Context, word: str, max_width: float) -> list[str]:
	"""Break an overlong unspaced token into chunks fitting *max_width*."""
	chunks: list[str] = []
	remaining = word
	while remaining:
		tw, _ = measure_text(ctx, remaining)
		if tw <= max_width or len(remaining) == 1:
			chunks.append(remaining)
			break
		low, high = 1, len(remaining)
		fit = 1
		while low <= high:
			mid = (low + high) // 2
			cw, _ = measure_text(ctx, remaining[:mid])
			if cw <= max_width:
				fit = mid
				low = mid + 1
			else:
				high = mid - 1
		chunks.append(remaining[:fit])
		remaining = remaining[fit:]
	return chunks


def _wrap_lines(
	ctx: cairo.Context,
	text: str,
	max_width: float,
	max_lines: int,
) -> list[str]:
	"""Word-wrap *text* into at most *max_lines* lines, respecting newlines and overflow."""
	if not text or max_lines <= 0 or max_width <= 0:
		return []

	lines: list[str] = []
	truncated = False

	paragraphs = text.splitlines()
	for p_idx, paragraph in enumerate(paragraphs):
		words = paragraph.split()
		if not words:
			continue

		current = ""
		for w_idx, raw_word in enumerate(words):
			subwords = [raw_word]
			tw_word, _ = measure_text(ctx, raw_word)
			if tw_word > max_width:
				subwords = _split_long_word(ctx, raw_word, max_width)

			for s_idx, word in enumerate(subwords):
				candidate = f"{current} {word}" if current else word
				tw, _ = measure_text(ctx, candidate)
				if tw > max_width and current:
					lines.append(current)
					if len(lines) == max_lines:
						truncated = True
						break
					current = word
				else:
					current = candidate
			if truncated:
				break

		if truncated:
			break

		if current:
			lines.append(current)
			if len(lines) == max_lines:
				# Check if non-empty paragraphs still follow
				if any(p.strip() for p in paragraphs[p_idx + 1:]):
					truncated = True
				break

	if truncated and lines:
		last = lines[-1].rstrip()
		ellipsis = "…"
		while last:
			tw, _ = measure_text(ctx, last + ellipsis)
			if tw <= max_width:
				break
			last = last[:-1].rstrip()
		lines[-1] = last + ellipsis

	return lines


def draw_text_block(
	ctx: cairo.Context,
	x: float,
	y: float,
	text: str,
	max_width: float,
	max_lines: int,
	line_height: float,
	color: tuple[float, float, float],
) -> float:
	"""Word-wrap and draw text, returning the total height consumed.

	*y* is the baseline of the first line.
	"""
	lines = _wrap_lines(ctx, text, max_width, max_lines)
	for i, line in enumerate(lines):
		draw_text_shadowed(ctx, x, y + i * line_height, line, color)
	return len(lines) * line_height


def measure_text_block(
	text: str,
	max_width: float,
	max_lines: int,
	font_family: str,
	font_size: float,
	line_height: float,
	bold: bool = False,
) -> tuple[float, int]:
	"""Measure a text block without drawing.

	Returns ``(total_height, actual_line_count)``.
	"""
	tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
	ctx = cairo.Context(tmp)
	apply_crisp_font_options(ctx)
	set_font(ctx, font_family, font_size, bold=bold)
	lines = _wrap_lines(ctx, text, max_width, max_lines)
	count = len(lines)
	return count * line_height, count


# ---------------------------------------------------------------------------
# Avatar
# ---------------------------------------------------------------------------

def draw_avatar(
	ctx: cairo.Context,
	cx: float,
	cy: float,
	radius: float,
	surface: cairo.ImageSurface | None = None,
	fallback_letter: str = "?",
) -> None:
	"""Draw a circular avatar (image or letter fallback)."""
	if surface is not None:
		ctx.save()
		ctx.new_path()
		ctx.arc(cx, cy, radius, 0, 2 * math.pi)
		ctx.clip()

		img_w = surface.get_width()
		img_h = surface.get_height()
		scale = max(radius * 2 / img_w, radius * 2 / img_h)
		ctx.translate(cx - img_w * scale / 2, cy - img_h * scale / 2)
		ctx.scale(scale, scale)
		ctx.set_source_surface(surface, 0, 0)
		ctx.paint()
		ctx.restore()
	else:
		ctx.new_path()
		ctx.arc(cx, cy, radius, 0, 2 * math.pi)
		ctx.set_source_rgb(*CARD_BORDER)
		ctx.fill()

		set_font(ctx, FONT_FAMILY, radius * 1.1, bold=True)
		ctx.set_source_rgb(*TEXT_PRIMARY)
		ext = ctx.text_extents(fallback_letter)
		ctx.move_to(cx - ext.width / 2 - ext.x_bearing, cy - ext.height / 2 - ext.y_bearing)
		ctx.show_text(fallback_letter)

	# Crisp subtle ring around avatar
	ctx.new_path()
	ctx.arc(cx, cy, radius, 0, 2 * math.pi)
	ctx.set_source_rgba(1, 1, 1, 0.14)
	ctx.set_line_width(1)
	ctx.stroke()


# ---------------------------------------------------------------------------
# Branch pill & PR badge
# ---------------------------------------------------------------------------

_BRANCH_PREFIX_RULES: tuple[tuple[str, str, tuple[float, float, float]], ...] = (
	("archive/", "archive", BRANCH_ICON_ARCHIVE),
	("legacy/", "archive", BRANCH_ICON_ARCHIVE),
	("old/", "archive", BRANCH_ICON_ARCHIVE),
	("wip/", "wip", BRANCH_ICON_WIP),
	("feature/", "feature", BRANCH_ICON_FEATURE),
	("feat/", "feature", BRANCH_ICON_FEATURE),
	("bugfix/", "bug", BRANCH_ICON_BUG),
	("hotfix/", "bug", BRANCH_ICON_BUG),
	("bug/", "bug", BRANCH_ICON_BUG),
	("fix/", "bug", BRANCH_ICON_BUG),
)


def resolve_branch_pill(branch_name: str) -> tuple[str, tuple[float, float, float], str]:
	"""Return ``(svg_icon_name, rgb_color, display_name)`` with matched branch prefixes stripped."""
	icon_name = "branch"
	icon_color = BRANCH_ICON_DEFAULT
	remainder = branch_name
	matched_first = False

	while True:
		lower = remainder.lower()
		matched_prefix: str | None = None
		for prefix, rule_icon, rule_color in _BRANCH_PREFIX_RULES:
			if lower.startswith(prefix) and len(remainder) > len(prefix):
				matched_prefix = prefix
				if not matched_first:
					icon_name = rule_icon
					icon_color = rule_color
					matched_first = True
				break
		if matched_prefix is None:
			break
		remainder = remainder[len(matched_prefix):]

	return icon_name, icon_color, remainder


def measure_icon_pill(
	ctx: cairo.Context,
	text: str,
	*,
	has_icon: bool = True,
	max_width: float | None = None,
) -> tuple[float, float, str]:
	"""Measure dark rounded pill dimensions ``(width, height, fitted_text)`` using font metrics."""
	if not text:
		return 0.0, 0.0, ""
	set_font(ctx, FONT_FAMILY, PILL_FONT_SIZE)
	ascent, descent, _, _, _ = ctx.font_extents()
	ph = ascent + descent + PILL_PADDING_V * 2
	icon_reserve = (BRANCH_ICON_SIZE + BRANCH_ICON_GAP) if has_icon else 0.0
	fitted = text
	if max_width is not None:
		fitted = truncate_to_width(
			ctx, text, max(0.0, max_width - PILL_PADDING_H * 2 - icon_reserve),
		)
	tw, _ = measure_text(ctx, fitted)
	pw = tw + PILL_PADDING_H * 2 + icon_reserve
	return pw, ph, fitted


def draw_icon_pill(
	ctx: cairo.Context,
	x: float,
	y: float,
	text: str,
	icon_drawer: Callable[[float, float], None] | None = None,
	max_width: float | None = None,
) -> float:
	"""Draw a dark rounded pill matching branch/tag pills (regular Inter, constant metric height)."""
	has_icon = icon_drawer is not None
	pw, ph, fitted = measure_icon_pill(ctx, text, has_icon=has_icon, max_width=max_width)
	if not fitted:
		return 0.0

	set_font(ctx, FONT_FAMILY, PILL_FONT_SIZE)
	ascent = ctx.font_extents()[0]

	draw_rounded_rect_path(ctx, x, y, pw, ph, PILL_BORDER_RADIUS)
	r, g, b, a = BRANCH_PILL_BG
	ctx.set_source_rgba(r, g, b, a)
	ctx.fill_preserve()

	br, bg, bb, ba = BRANCH_PILL_BORDER
	ctx.set_source_rgba(br, bg, bb, ba)
	ctx.set_line_width(1)
	ctx.stroke()

	text_x = x + PILL_PADDING_H
	if icon_drawer is not None:
		icon_y = y + (ph - BRANCH_ICON_SIZE) / 2
		icon_drawer(text_x, icon_y)
		text_x += BRANCH_ICON_SIZE + BRANCH_ICON_GAP

	baseline_y = y + PILL_PADDING_V + ascent
	draw_text_shadowed(ctx, text_x, baseline_y, fitted, BRANCH_PILL_TEXT)
	return pw


def _measure_text_pill(ctx: cairo.Context, text: str, max_width: float | None = None) -> tuple[float, float, str]:
	return measure_icon_pill(ctx, text, has_icon=True, max_width=max_width)


def _draw_icon_pill(
	ctx: cairo.Context,
	x: float,
	y: float,
	text: str,
	icon_drawer: Callable[[float, float], None],
	max_width: float | None = None,
) -> float:
	return draw_icon_pill(ctx, x, y, text, icon_drawer=icon_drawer, max_width=max_width)


def measure_branch_pill(ctx: cairo.Context, branch_name: str, max_width: float | None = None) -> tuple[float, float, str]:
	"""Measure branch pill dimensions ``(width, height, fitted_text)`` including SVG prefix icon."""
	if not branch_name:
		return 0.0, 0.0, ""
	_, _, display_name = resolve_branch_pill(branch_name)
	return _measure_text_pill(ctx, display_name, max_width=max_width)


def draw_branch_pill(
	ctx: cairo.Context,
	x: float,
	y: float,
	branch_name: str,
	max_width: float | None = None,
) -> float:
	"""Draw a branch name with its SVG prefix icon inside a dark rounded pill. *y* is the pill top."""
	if not branch_name:
		return 0.0
	icon_name, icon_color, display_name = resolve_branch_pill(branch_name)
	return _draw_icon_pill(
		ctx, x, y, display_name,
		lambda ix, iy: draw_svg_icon(ctx, icon_name, ix, iy, BRANCH_ICON_SIZE, icon_color),
		max_width=max_width,
	)


def measure_tag_pill(ctx: cairo.Context, tag: str, max_width: float | None = None) -> tuple[float, float, str]:
	"""Measure release tag pill dimensions ``(width, height, fitted_text)``."""
	return _measure_text_pill(ctx, tag, max_width=max_width)


def draw_tag_pill(
	ctx: cairo.Context,
	x: float,
	y: float,
	tag: str,
	max_width: float | None = None,
) -> float:
	"""Draw a release tag with vector tag icon inside a dark rounded pill. *y* is the pill top."""
	if not tag:
		return 0.0
	return _draw_icon_pill(
		ctx, x, y, tag,
		lambda ix, iy: draw_tag_icon(
			ctx, ix + BRANCH_ICON_SIZE / 2, iy + BRANCH_ICON_SIZE / 2, BRANCH_ICON_SIZE, ACCENT_RELEASE,
		),
		max_width=max_width,
	)


def draw_pr_badge(ctx: cairo.Context, x: float, y_baseline: float, pr_number: int) -> float:
	"""Draw a compact '#N' pull-request pill badge. Returns width drawn."""
	label = f"#{pr_number}"
	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
	ascent, descent, _, _, _ = ctx.font_extents()
	tw, _ = measure_text(ctx, label)
	pad_h = 5
	pad_v = 2
	pw = tw + pad_h * 2
	ph = ascent + descent + pad_v * 2
	pill_y = y_baseline - ascent - pad_v

	draw_rounded_rect_path(ctx, x, pill_y, pw, ph, 5)
	r, g, b, a = PR_BADGE_BG
	ctx.set_source_rgba(r, g, b, a)
	ctx.fill_preserve()

	br, bg, bb, ba = PR_BADGE_BORDER
	ctx.set_source_rgba(br, bg, bb, ba)
	ctx.set_line_width(1)
	ctx.stroke()

	ctx.set_source_rgb(*PR_BADGE_TEXT)
	ctx.move_to(x + pad_h, y_baseline)
	ctx.show_text(label)
	return pw


# ---------------------------------------------------------------------------
# SHA (leading 8 chars)
# ---------------------------------------------------------------------------

def draw_sha(
	ctx: cairo.Context,
	x: float,
	y: float,
	sha: str,
) -> float:
	"""Draw the leading 8 characters of a SHA hash. Returns width."""
	short = sha[:8] if len(sha) > 8 else sha
	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
	draw_text_shadowed(ctx, x, y, short, TEXT_SECONDARY)
	tw, _ = measure_text(ctx, short)
	return tw


# ---------------------------------------------------------------------------
# Stat badges (additions / deletions / files)
# ---------------------------------------------------------------------------

def _build_stat_parts(
	additions: int = 0,
	deletions: int = 0,
	files: int = 0,
	translator: Translator | None = None,
) -> list[tuple[str, tuple[float, float, float]]]:
	"""Build stat badge parts: file count, two spaces, then additions and deletions."""
	parts: list[tuple[str, tuple[float, float, float]]] = []
	if files > 0:
		if translator is not None:
			files_str = translator.plural("file", files)
		else:
			files_str = f"{files} {'file' if files == 1 else 'files'}"
		parts.append((files_str, TEXT_SECONDARY))
	diff_parts: list[tuple[str, tuple[float, float, float]]] = []
	if additions > 0:
		diff_parts.append((f"+{additions}", COLOR_ADDITIONS))
	if deletions > 0:
		sep = " " if diff_parts else ""
		diff_parts.append((f"{sep}−{deletions}", COLOR_DELETIONS))
	if diff_parts:
		if parts:
			first_text, first_color = diff_parts[0]
			diff_parts[0] = (f"  {first_text}", first_color)
		parts.extend(diff_parts)
	return parts


def measure_stat_badges(
	ctx: cairo.Context,
	additions: int = 0,
	deletions: int = 0,
	files: int = 0,
	translator: Translator | None = None,
) -> float:
	"""Measure the total width of stat badges without drawing."""
	set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
	parts = _build_stat_parts(additions, deletions, files, translator=translator)
	total = 0.0
	for text, _ in parts:
		tw, _ = measure_text(ctx, text)
		total += tw
	return total


def draw_stat_badges(
	ctx: cairo.Context,
	x: float,
	y: float,
	additions: int = 0,
	deletions: int = 0,
	files: int = 0,
	translator: Translator | None = None,
) -> float:
	"""Draw stat badges. *y* is text baseline. Returns total width."""
	set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
	parts = _build_stat_parts(additions, deletions, files, translator=translator)
	cx = x
	for text, color in parts:
		draw_text_shadowed(ctx, cx, y, text, color)
		tw, _ = measure_text(ctx, text)
		cx += tw
	return cx - x


# ---------------------------------------------------------------------------
# Accent bar
# ---------------------------------------------------------------------------

def draw_accent_bar(
	ctx: cairo.Context,
	y_start: float,
	height: float,
	color: tuple[float, float, float],
) -> None:
	"""Draw a vertical accent bar flush along the left edge of the card."""
	ctx.rectangle(0, y_start, ACCENT_BAR_WIDTH, height)
	ctx.set_source_rgb(*color)
	ctx.fill()


# ---------------------------------------------------------------------------
# Repo header
# ---------------------------------------------------------------------------

def draw_repo_header(
	ctx: cairo.Context,
	y: float,
	repo_name: str,
	right_text: str | None = None,
	right_pill: bool = False,
	max_left_width: float | None = None,
) -> float:
	"""Draw the repo name header row aligned to header pill vertical center. Returns HEADER_HEIGHT."""
	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	content_w = CARD_WIDTH - x_start - CARD_PADDING

	_, pill_h, _ = measure_branch_pill(ctx, "main")
	row_mid = y + pill_h / 2

	right_w = 0.0
	if right_text:
		if right_pill:
			pill_w, _, _ = measure_branch_pill(ctx, right_text, max_width=content_w * 0.45)
			right_w = pill_w
			draw_branch_pill(ctx, CARD_WIDTH - CARD_PADDING - pill_w, y, right_text, max_width=content_w * 0.45)
		else:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_HEADER)
			tw, _ = measure_text(ctx, right_text)
			right_w = tw
			baseline = centered_baseline(ctx, row_mid)
			draw_text_shadowed(ctx, CARD_WIDTH - CARD_PADDING - tw, baseline, right_text, TEXT_SECONDARY)

	left_max = max_left_width if max_left_width is not None else (content_w - right_w - 10 if right_w > 0 else content_w)
	set_font(ctx, FONT_FAMILY, FONT_SIZE_HEADER, bold=True)
	left_baseline = centered_baseline(ctx, row_mid)
	draw_text_ellipsis(ctx, x_start, left_baseline, repo_name, left_max, TEXT_SECONDARY)

	return HEADER_HEIGHT


def draw_context_header(
	ctx: cairo.Context,
	y: float,
	repo_name: str,
	context_type: str,
	context_ref: str,
	branch: str,
	pr_accent: tuple[float, float, float],
) -> float:
	"""Draw header row with repo on left and PR#/SHA + branch pill on right.

	For ``pull_request`` context, renders the PR number at the far right in bold PR-card
	style and shifts any branch pill to its left; for commits, anchors the branch pill right
	with the short SHA beside it.
	"""
	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	content_w = CARD_WIDTH - x_start - CARD_PADDING
	_, pill_h_hdr, _ = measure_branch_pill(ctx, "main")
	hdr_mid = y + pill_h_hdr / 2

	right_total = 0.0
	if context_type == "pull_request" and context_ref:
		pr_label = f"#{context_ref}"
		set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE, bold=True)
		tw_pr, _ = measure_text(ctx, pr_label)
		pr_x = CARD_WIDTH - CARD_PADDING - tw_pr
		draw_text_shadowed(ctx, pr_x, centered_baseline(ctx, hdr_mid), pr_label, pr_accent)
		right_total = tw_pr + ELEMENT_GAP

		if branch:
			max_branch_w = max(60.0, content_w * 0.38)
			pill_w, _, _ = measure_branch_pill(ctx, branch, max_width=max_branch_w)
			pill_x = pr_x - ELEMENT_GAP - pill_w
			draw_branch_pill(ctx, pill_x, y, branch, max_width=max_branch_w)
			right_total += pill_w + ELEMENT_GAP
	else:
		if branch:
			max_branch_w = content_w * 0.4
			pill_w, _, _ = measure_branch_pill(ctx, branch, max_width=max_branch_w)
			pill_x = CARD_WIDTH - CARD_PADDING - pill_w
			draw_branch_pill(ctx, pill_x, y, branch, max_width=max_branch_w)
			right_total += pill_w + ELEMENT_GAP
			ref_right_x = pill_x - ELEMENT_GAP
		else:
			ref_right_x = CARD_WIDTH - CARD_PADDING

		if context_ref:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
			short_sha = context_ref[:8] if len(context_ref) > 8 else context_ref
			tw_ref, _ = measure_text(ctx, short_sha)
			draw_sha(ctx, ref_right_x - tw_ref, centered_baseline(ctx, hdr_mid), context_ref)
			right_total += tw_ref + ELEMENT_GAP

	draw_repo_header(ctx, y, repo_name, max_left_width=max(60.0, content_w - right_total))
	return HEADER_HEIGHT


# ---------------------------------------------------------------------------
# Vector icons & arrows
# ---------------------------------------------------------------------------

def draw_arrow_between_pills(
	ctx: cairo.Context,
	x1_end: float,
	y_mid: float,
	x2_start: float,
	color: tuple[float, float, float] = BRANCH_ARROW_COLOR,
	crossed: bool = False,
) -> None:
	"""Draw a muted, symmetrical horizontal arrow matching the dark branch pill palette.

	If *crossed* is True a single diagonal slash line of the same *color* crosses the shaft.
	"""
	x_start = round(x1_end + 5)
	x_tip = round(x2_start - 5)
	ym = round(y_mid)
	ah = 5.0

	ctx.save()
	ctx.set_line_cap(cairo.LINE_CAP_ROUND)
	ctx.set_line_join(cairo.LINE_JOIN_MITER)
	ctx.set_miter_limit(10.0)

	def _trace_shaft() -> None:
		ctx.move_to(x_start, ym)
		ctx.line_to(x_tip - 1.5, ym)

	def _trace_head() -> None:
		ctx.move_to(x_tip - ah, ym - ah)
		ctx.line_to(x_tip, ym)
		ctx.line_to(x_tip - ah, ym + ah)

	ctx.set_source_rgba(0, 0, 0, 0.55)
	ctx.set_line_width(ARROW_THICKNESS + 1.8)
	_trace_shaft()
	ctx.stroke()
	_trace_head()
	ctx.stroke()

	ctx.set_source_rgb(*color)
	ctx.set_line_width(ARROW_THICKNESS)
	_trace_shaft()
	ctx.stroke()
	_trace_head()
	ctx.stroke()

	if crossed:
		mid_x = round((x_start + x_tip - 2) / 2)
		dx_slash = CROSS_SIZE * 0.42
		dy_slash = CROSS_SIZE * 0.62

		def _trace_slash() -> None:
			ctx.move_to(mid_x - dx_slash, ym + dy_slash)
			ctx.line_to(mid_x + dx_slash, ym - dy_slash)

		ctx.set_source_rgba(0, 0, 0, 0.65)
		ctx.set_line_width(ARROW_THICKNESS + 2.0)
		_trace_slash()
		ctx.stroke()

		ctx.set_source_rgb(*color)
		ctx.set_line_width(ARROW_THICKNESS)
		_trace_slash()
		ctx.stroke()

	ctx.restore()


def draw_warning_icon(
	ctx: cairo.Context,
	cx: float,
	cy: float,
	size: float,
	color: tuple[float, float, float],
) -> None:
	"""Draw a crisp vector warning triangle with exclamation mark."""
	h = size * 0.866
	ctx.save()
	ctx.set_source_rgb(*color)
	ctx.set_line_width(1.6)
	ctx.set_line_join(cairo.LINE_JOIN_ROUND)
	ctx.move_to(cx, cy - h / 2)
	ctx.line_to(cx + size / 2, cy + h / 2)
	ctx.line_to(cx - size / 2, cy + h / 2)
	ctx.close_path()
	ctx.stroke()

	# Exclamation vertical stroke + dot
	ctx.set_line_cap(cairo.LINE_CAP_ROUND)
	ctx.move_to(cx, cy - h * 0.18)
	ctx.line_to(cx, cy + h * 0.14)
	ctx.stroke()
	ctx.arc(cx, cy + h * 0.3, 1.0, 0, 2 * math.pi)
	ctx.fill()
	ctx.restore()


def draw_tag_icon(
	ctx: cairo.Context,
	cx: float,
	cy: float,
	size: float,
	color: tuple[float, float, float],
) -> None:
	"""Draw a crisp vector release tag icon."""
	half = size / 2
	ctx.save()
	ctx.set_source_rgb(*color)
	ctx.set_line_width(1.6)
	ctx.set_line_join(cairo.LINE_JOIN_ROUND)
	ctx.move_to(cx - half, cy - half)
	ctx.line_to(cx, cy - half)
	ctx.line_to(cx + half, cy)
	ctx.line_to(cx, cy + half)
	ctx.line_to(cx - half, cy)
	ctx.close_path()
	ctx.stroke()

	ctx.arc(cx - half * 0.4, cy - half * 0.4, 1.4, 0, 2 * math.pi)
	ctx.fill()
	ctx.restore()


def draw_check_circle(
	ctx: cairo.Context,
	cx: float,
	cy: float,
	radius: float,
	state: bool | str | None,
) -> None:
	"""Draw a vector status badge (green check / red cross / gray dash / amber pending dot)."""
	ctx.save()
	if state is True:
		color = COLOR_MERGEABLE
	elif state is False:
		color = COLOR_CONFLICT
	elif state == "canceled":
		color = ACCENT_CI_CANCELED
	else:
		color = COLOR_PENDING

	ctx.arc(cx, cy, radius, 0, 2 * math.pi)
	ctx.set_source_rgb(*color)
	ctx.fill()

	ctx.set_source_rgb(1, 1, 1)
	ctx.set_line_width(max(1.5, radius * 0.24))
	ctx.set_line_cap(cairo.LINE_CAP_ROUND)
	ctx.set_line_join(cairo.LINE_JOIN_ROUND)

	if state is True:
		ctx.move_to(cx - radius * 0.45, cy + radius * 0.05)
		ctx.line_to(cx - radius * 0.12, cy + radius * 0.38)
		ctx.line_to(cx + radius * 0.48, cy - radius * 0.35)
		ctx.stroke()
	elif state is False:
		off = radius * 0.38
		ctx.move_to(cx - off, cy - off)
		ctx.line_to(cx + off, cy + off)
		ctx.move_to(cx + off, cy - off)
		ctx.line_to(cx - off, cy + off)
		ctx.stroke()
	elif state == "canceled":
		off = radius * 0.44
		ctx.move_to(cx - off, cy)
		ctx.line_to(cx + off, cy)
		ctx.stroke()
	else:
		ctx.arc(cx, cy, radius * 0.26, 0, 2 * math.pi)
		ctx.fill()
	ctx.restore()


def draw_reply_arrow(
	ctx: cairo.Context,
	x: float,
	y: float,
	size: float,
	color: tuple[float, float, float],
) -> None:
	"""Draw a vector downward-right arrow (↳) leading from quoted message to reply."""
	ctx.save()
	ctx.set_source_rgb(*color)
	ctx.set_line_width(1.6)
	ctx.set_line_cap(cairo.LINE_CAP_ROUND)
	ctx.set_line_join(cairo.LINE_JOIN_ROUND)

	ctx.move_to(x, y)
	ctx.line_to(x, y + size * 0.65)
	ctx.line_to(x + size, y + size * 0.65)
	ctx.stroke()

	ah = size * 0.3
	ctx.move_to(x + size - ah, y + size * 0.65 - ah)
	ctx.line_to(x + size, y + size * 0.65)
	ctx.line_to(x + size - ah, y + size * 0.65 + ah)
	ctx.stroke()
	ctx.restore()


def measure_card_title(
	title: str,
	max_width: float,
	*,
	max_lines: int = MAX_TITLE_LINES,
) -> float:
	"""Measure unified card subject title height (`FONT_SIZE_TITLE`, regular, Markdown enabled)."""
	title_h, _ = measure_markdown_block(
		title, max_width, max_lines,
		FONT_SIZE_TITLE, LINE_HEIGHT_TITLE,
	)
	return max(float(LINE_HEIGHT_TITLE), title_h)


def draw_card_title(
	ctx: cairo.Context,
	x: float,
	y: float,
	title: str,
	max_width: float,
	*,
	max_lines: int = MAX_TITLE_LINES,
	color: tuple[float, float, float] = TEXT_PRIMARY,
) -> float:
	"""Draw unified card subject title at top-left ``(x, y)`` and return drawn height."""
	set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE)
	ascent = ctx.font_extents()[0]
	drawn_h = draw_markdown_block(
		ctx, x, y + ascent,
		title, max_width, max_lines,
		FONT_SIZE_TITLE, LINE_HEIGHT_TITLE, color,
	)
	return max(float(LINE_HEIGHT_TITLE), drawn_h)

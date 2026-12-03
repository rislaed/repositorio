"""CI / CD status event card renderer."""

from __future__ import annotations
import random

import cairo

from ..events import CIStatusEvent
from ..i18n import get_translator
from .components import (
	card_to_png,
	centered_baseline,
	create_card,
	draw_accent_bar,
	draw_check_circle,
	draw_context_header,
	draw_text_ellipsis,
	draw_text_shadowed,
	resolve_card_height,
	resolve_card_metrics,
	set_font,
)
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_CI_CANCELED,
	ACCENT_CI_FAILURE,
	ACCENT_CI_PENDING,
	ACCENT_CI_SUCCESS,
	CARD_PADDING,
	CARD_WIDTH,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_SMALL,
	FONT_SIZE_TITLE,
	HEADER_HEIGHT,
	LINE_HEIGHT_BODY,
	MIN_CARD_HEIGHT,
	SECTION_GAP,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

STATUS_INDICATOR_RADIUS = 15


def render_ci_status_card(
	event: CIStatusEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a CI status event card and return PNG bytes."""
	tr = get_translator(lang)
	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	content_w = CARD_WIDTH - x_start - CARD_PADDING

	accent_map = {
		"success": ACCENT_CI_SUCCESS,
		"failure": ACCENT_CI_FAILURE,
		"pending": ACCENT_CI_PENDING,
		"canceled": ACCENT_CI_CANCELED,
	}
	accent = accent_map.get(event.status, ACCENT_CI_PENDING)

	row_h = max(STATUS_INDICATOR_RADIUS * 2, LINE_HEIGHT_BODY)
	raw_height = (
		CARD_PADDING
		+ HEADER_HEIGHT
		+ SECTION_GAP + row_h
		+ SECTION_GAP + LINE_HEIGHT_BODY
		+ CARD_PADDING
	)
	height = resolve_card_height(raw_height, CARD_WIDTH, min_size_mode=min_size_mode)
	m = resolve_card_metrics(height, raw_height)

	# ------------------------------------------------------------------
	# Surface
	# ------------------------------------------------------------------
	surface, ctx = create_card(CARD_WIDTH, height, tail_rng=tail_rng, min_size_mode=min_size_mode)
	draw_accent_bar(ctx, 0, height, accent)

	y = m.pad_y

	# --- Header ---
	draw_context_header(
		ctx, y, event.repository,
		event.context_type, event.context_ref, event.branch, accent,
	)
	y += m.header_h

	# --- Status row ---
	y += m.section_gap
	indicator_cy = y + row_h / 2
	indicator_cx = x_start + STATUS_INDICATOR_RADIUS

	state_map = {"success": True, "failure": False, "pending": None, "canceled": "canceled"}
	draw_check_circle(ctx, indicator_cx, indicator_cy, STATUS_INDICATOR_RADIUS, state_map.get(event.status))

	name_x = indicator_cx + STATUS_INDICATOR_RADIUS + m.element_gap + 2
	set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE)
	name_baseline = centered_baseline(ctx, indicator_cy)
	draw_text_ellipsis(
		ctx, name_x, name_baseline,
		event.pipeline_name, CARD_WIDTH - CARD_PADDING - name_x, TEXT_PRIMARY,
	)

	# --- Status / duration footer anchored at bottom ---
	footer_y = height - m.pad_y - m.line_height_body
	footer_cy = footer_y + m.line_height_body / 2
	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)

	status_key_map = {
		"success": "cards.ci.passed",
		"failure": "cards.ci.failed",
		"pending": "cards.ci.running",
		"canceled": "cards.ci.canceled",
	}
	status_text = tr.t(status_key_map.get(event.status, "cards.ci.running"))
	if event.duration_seconds is not None:
		dur_str = tr.format_duration(event.duration_seconds)
		if event.status == "pending":
			label = tr.t("cards.ci.running_for", duration=dur_str)
		else:
			label = tr.t("cards.ci.completed_in", status=status_text, duration=dur_str)
	else:
		label = status_text

	baseline = centered_baseline(ctx, footer_cy)
	draw_text_shadowed(ctx, x_start, baseline, label, TEXT_SECONDARY)

	return card_to_png(surface)

"""CI / CD status event card renderer."""

from __future__ import annotations
import random
from typing import Any

import cairo

from ..events import CIStatusEvent
from ..i18n import Translator
from .base import CardContext, CardRenderer
from .components import (
	centered_baseline,
	draw_check_circle,
	draw_context_header,
	draw_text_ellipsis,
	draw_text_shadowed,
	set_font,
)
from .theme import (
	ACCENT_CI_CANCELED,
	ACCENT_CI_FAILURE,
	ACCENT_CI_PENDING,
	ACCENT_CI_SUCCESS,
	CARD_PADDING,
	FONT_FAMILY,
	FONT_SIZE_SMALL,
	FONT_SIZE_TITLE,
	LINE_HEIGHT_BODY,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

STATUS_INDICATOR_RADIUS = 15


class CIStatusCardRenderer(CardRenderer):
	"""Template-method renderer for CI/CD pipeline status cards."""

	def accent_color(self, event: CIStatusEvent, tr: Translator) -> tuple[float, float, float]:
		accent_map = {
			"success": ACCENT_CI_SUCCESS,
			"failure": ACCENT_CI_FAILURE,
			"pending": ACCENT_CI_PENDING,
			"canceled": ACCENT_CI_CANCELED,
		}
		return accent_map.get(event.status, ACCENT_CI_PENDING)

	def measure_body(
		self,
		event: CIStatusEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		row_h = float(max(STATUS_INDICATOR_RADIUS * 2, LINE_HEIGHT_BODY))
		state["row_h"] = row_h
		return row_h

	def measure_footer(
		self,
		event: CIStatusEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		return float(LINE_HEIGHT_BODY)

	def resolve_footer_height(self, card: CardContext) -> float:
		return float(card.metrics.line_height_body)

	def draw_header(self, card: CardContext) -> float:
		event: CIStatusEvent = card.event
		draw_context_header(
			card.ctx, card.metrics.pad_y, event.repository,
			event.context_type, event.context_ref, event.branch, card.accent,
		)
		return card.metrics.header_h

	def draw_body(self, card: CardContext) -> None:
		event: CIStatusEvent = card.event
		ctx = card.ctx
		m = card.metrics
		row_h = float(card.extra.get("row_h") or max(STATUS_INDICATOR_RADIUS * 2, LINE_HEIGHT_BODY))
		y = card.y_top + m.section_gap
		indicator_cy = y + row_h / 2
		indicator_cx = card.x_start + STATUS_INDICATOR_RADIUS

		state_map = {"success": True, "failure": False, "pending": None, "canceled": "canceled"}
		draw_check_circle(ctx, indicator_cx, indicator_cy, STATUS_INDICATOR_RADIUS, state_map.get(event.status))

		name_x = indicator_cx + STATUS_INDICATOR_RADIUS + m.element_gap + 2
		set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE)
		name_baseline = centered_baseline(ctx, indicator_cy)
		draw_text_ellipsis(
			ctx, name_x, name_baseline,
			event.pipeline_name, card.width - CARD_PADDING - name_x, TEXT_PRIMARY,
		)

	def draw_footer(self, card: CardContext) -> None:
		event: CIStatusEvent = card.event
		ctx = card.ctx
		tr = card.tr
		footer_cy = card.y_footer + card.metrics.line_height_body / 2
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
		draw_text_shadowed(ctx, card.x_start, baseline, label, TEXT_SECONDARY)


def render_ci_status_card(
	event: CIStatusEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a CI status event card and return PNG bytes."""
	return CIStatusCardRenderer().render(
		event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode,
	)

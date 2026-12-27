"""Base template-method card renderer with safe vertical layout budgeting."""

from __future__ import annotations
from dataclasses import dataclass, field
import random
from typing import Any

import cairo

from ..i18n import Translator, get_translator
from .components import (
	CardLayoutMetrics,
	apply_crisp_font_options,
	card_to_png,
	create_card,
	draw_accent_bar,
	draw_repo_header,
	resolve_card_height,
	resolve_card_metrics,
)
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_COMMENT,
	CARD_PADDING,
	CARD_WIDTH,
	HEADER_HEIGHT,
	SECTION_GAP,
)


@dataclass(slots=True)
class CardContext:
	"""Shared layout state passed across `CardRenderer` template hooks."""
	surface: cairo.ImageSurface
	ctx: cairo.Context
	event: Any
	avatars: dict[str, cairo.ImageSurface | None]
	tr: Translator
	metrics: CardLayoutMetrics
	width: int
	height: int
	raw_height: float
	x_start: float
	content_w: float
	accent: tuple[float, float, float]
	y_top: float = 0.0
	y_bottom: float = 0.0
	y_footer: float = 0.0
	show_diff: bool = False
	diff_file_index: int = 0
	min_size_mode: str = "auto"
	extra: dict[str, Any] = field(default_factory=dict)

	@property
	def available_body_height(self) -> float:
		return max(0.0, self.y_bottom - self.y_top)

	@property
	def right_edge(self) -> float:
		return self.width - CARD_PADDING


class CardRenderer:
	"""Reusable template-method base class for all card renderers.

	Subclasses override only the hooks they need (`accent_color`, `measure_body`,
	`measure_footer`, `draw_header`, `draw_body`, `draw_footer`, `draw_overlay`).
	`render()` owns surface creation, fixed/auto height resolution, accent bar,
	safe `[y_top, y_bottom]` spacing between header and footer, and PNG export.
	"""

	width: int = CARD_WIDTH
	clip_body: bool = True
	body_clip_bleed: float = 3.0
	body_starts_with_gap: bool = True
	footer_has_gap: bool = True

	def __init__(self) -> None:
		pass

	def accent_color(self, event: Any, tr: Translator) -> tuple[float, float, float]:
		return ACCENT_COMMENT

	def content_origin(self) -> tuple[float, float]:
		x_start = ACCENT_BAR_WIDTH + CARD_PADDING
		return x_start, self.width - x_start - CARD_PADDING

	def make_measure_context(self) -> cairo.Context:
		tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
		tmp_ctx = cairo.Context(tmp)
		apply_crisp_font_options(tmp_ctx)
		return tmp_ctx

	def measure_body(
		self,
		event: Any,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		return 0.0

	def measure_footer(
		self,
		event: Any,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		return 0.0

	def compute_raw_height(
		self,
		event: Any,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		body_h = self.measure_body(event, tr, tmp_ctx, content_w, state)
		footer_h = self.measure_footer(event, tr, tmp_ctx, content_w, state)
		state["body_h"] = body_h
		state["footer_h"] = footer_h
		raw = CARD_PADDING + HEADER_HEIGHT
		if body_h > 0:
			raw += (SECTION_GAP if self.body_starts_with_gap else 0.0) + body_h
		if footer_h > 0:
			raw += (SECTION_GAP if self.footer_has_gap else 0.0) + footer_h
		return raw + CARD_PADDING

	def resolve_footer_height(self, card: CardContext) -> float:
		return float(card.extra.get("footer_h") or 0.0)

	def draw_accent(self, card: CardContext) -> None:
		draw_accent_bar(card.ctx, 0, card.height, card.accent)

	def draw_header(self, card: CardContext) -> float:
		title = getattr(card.event, "repository", "") or getattr(card.event, "source", "")
		if title:
			draw_repo_header(card.ctx, card.metrics.pad_y, title)
		return card.metrics.header_h

	def draw_body(self, card: CardContext) -> None:
		pass

	def draw_footer(self, card: CardContext) -> None:
		pass

	def draw_overlay(self, card: CardContext) -> None:
		pass

	def render(
		self,
		event: Any,
		avatars: dict[str, cairo.ImageSurface | None],
		*,
		tail_rng: random.Random | None = None,
		lang: str = "en",
		show_diff: bool = False,
		diff_file_index: int = 0,
		min_size_mode: str = "auto",
	) -> bytes:
		tr = get_translator(lang)
		x_start, content_w = self.content_origin()
		accent = self.accent_color(event, tr)
		tmp_ctx = self.make_measure_context()
		state: dict[str, Any] = {
			"show_diff": show_diff,
			"diff_file_index": diff_file_index,
			"min_size_mode": min_size_mode,
		}

		raw_height = self.compute_raw_height(event, tr, tmp_ctx, content_w, state)
		height = resolve_card_height(raw_height, self.width, min_size_mode=min_size_mode)
		metrics = resolve_card_metrics(height, raw_height)
		surface, ctx = create_card(
			self.width, height, tail_rng=tail_rng, min_size_mode=min_size_mode,
		)

		card = CardContext(
			surface=surface,
			ctx=ctx,
			event=event,
			avatars=avatars,
			tr=tr,
			metrics=metrics,
			width=self.width,
			height=height,
			raw_height=raw_height,
			x_start=x_start,
			content_w=content_w,
			accent=accent,
			show_diff=show_diff,
			diff_file_index=diff_file_index,
			min_size_mode=min_size_mode,
			extra=state,
		)

		self.draw_accent(card)

		header_used = self.draw_header(card)
		card.y_top = metrics.pad_y + header_used

		footer_h = max(0.0, self.resolve_footer_height(card))
		footer_gap = metrics.section_gap if (footer_h > 0 and self.footer_has_gap) else 0.0
		card.y_footer = max(card.y_top + footer_gap, height - metrics.pad_y - footer_h)
		card.y_bottom = max(card.y_top, card.y_footer - footer_gap)

		ctx.save()
		if self.clip_body:
			bleed = self.body_clip_bleed
			clip_y = max(0.0, card.y_top - bleed)
			clip_h = max(0.0, card.y_bottom - clip_y + bleed)
			ctx.rectangle(0, clip_y, self.width, clip_h)
			ctx.clip()
		self.draw_body(card)
		ctx.restore()

		if footer_h > 0:
			ctx.save()
			self.draw_footer(card)
			ctx.restore()

		ctx.save()
		self.draw_overlay(card)
		ctx.restore()

		return card_to_png(surface)

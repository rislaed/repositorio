"""Reusable generic card renderer for `NoticeEvent` and custom extensions."""

from __future__ import annotations
import random
from typing import Any

import cairo

from ..consts import MAX_TITLE_LINES
from ..events import NoticeEvent
from ..i18n import Translator
from .base import CardContext, CardRenderer
from .components import (
	centered_baseline,
	draw_avatar,
	draw_card_title,
	draw_repo_header,
	draw_rounded_rect_path,
	draw_text_ellipsis,
	draw_text_shadowed,
	measure_card_title,
	measure_text,
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_overflow
from .theme import (
	ACCENT_COMMENT,
	AVATAR_RENDER_SIZE,
	BRANCH_PILL_BG,
	BRANCH_PILL_BORDER,
	BRANCH_PILL_TEXT,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	PILL_BORDER_RADIUS,
	PILL_FONT_SIZE,
	PILL_PADDING_H,
	PILL_PADDING_V,
	REPLY_BAR_COLOR,
	SECTION_GAP,
	TEXT_MUTED,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

MAX_NOTICE_BODY_LINES = 8
MAX_NOTICE_NOTE_LINES = 3
NOTE_INDENT = 12


def _measure_pill(ctx: cairo.Context, text: str) -> tuple[float, float]:
	set_font(ctx, FONT_FAMILY, PILL_FONT_SIZE, bold=True)
	tw, th = measure_text(ctx, text)
	return tw + PILL_PADDING_H * 2, th + PILL_PADDING_V * 2


def _draw_pill(
	ctx: cairo.Context,
	x: float,
	y: float,
	text: str,
	*,
	bg: tuple[float, float, float] = BRANCH_PILL_BG,
	border: tuple[float, float, float] = BRANCH_PILL_BORDER,
	fg: tuple[float, float, float] = BRANCH_PILL_TEXT,
) -> tuple[float, float]:
	pw, ph = _measure_pill(ctx, text)
	draw_rounded_rect_path(ctx, x, y, pw, ph, PILL_BORDER_RADIUS)
	ctx.set_source_rgba(bg[0], bg[1], bg[2], 0.92)
	ctx.fill_preserve()
	ctx.set_source_rgba(border[0], border[1], border[2], 0.85)
	ctx.set_line_width(1.0)
	ctx.stroke()
	set_font(ctx, FONT_FAMILY, PILL_FONT_SIZE, bold=True)
	draw_text_shadowed(ctx, x + PILL_PADDING_H, centered_baseline(ctx, y + ph / 2), text, fg)
	return pw, ph


class NoticeCardRenderer(CardRenderer):
	"""Clean dark card layout for `NoticeEvent` and extension subclasses."""

	def accent_color(self, event: NoticeEvent, tr: Translator) -> tuple[float, float, float]:
		if event.accent_color is not None:
			return event.accent_color
		return ACCENT_COMMENT

	def measure_body(
		self,
		event: NoticeEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		total = 0.0
		if event.title:
			title_h = measure_card_title(event.title, content_w)
			state["title_h"] = title_h
			total += title_h

		if event.badges:
			_, ph = _measure_pill(tmp_ctx, event.badges[0])
			state["badge_h"] = ph
			total += (ELEMENT_GAP if total > 0 else 0.0) + ph

		if event.body:
			body_h, _, _ = measure_markdown_overflow(
				event.body, content_w, MAX_NOTICE_BODY_LINES,
				FONT_SIZE_BODY, LINE_HEIGHT_BODY,
			)
			state["md_body_h"] = body_h
			total += (SECTION_GAP if total > 0 else 0.0) + body_h

		if event.meta_lines:
			meta_h = len(event.meta_lines) * (LINE_HEIGHT_BODY - 2) + max(0, len(event.meta_lines) - 1) * 2
			state["meta_h"] = meta_h
			total += (ELEMENT_GAP if total > 0 else 0.0) + meta_h

		if event.note:
			note_line_h = LINE_HEIGHT_BODY - 2
			note_h, _, _ = measure_markdown_overflow(
				event.note, content_w - NOTE_INDENT, MAX_NOTICE_NOTE_LINES,
				FONT_SIZE_SMALL, note_line_h,
			)
			state["note_h"] = note_h
			total += (ELEMENT_GAP if total > 0 else 0.0) + note_h

		return total

	def measure_footer(
		self,
		event: NoticeEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		if event.author is None and not event.action_label:
			return 0.0
		return float(AVATAR_RENDER_SIZE if event.author is not None else LINE_HEIGHT_BODY)

	def resolve_footer_height(self, card: CardContext) -> float:
		event: NoticeEvent = card.event
		if event.author is None and not event.action_label:
			return 0.0
		return float(card.metrics.avatar_size if event.author is not None else card.metrics.line_height_body)

	def draw_header(self, card: CardContext) -> float:
		event: NoticeEvent = card.event
		y = card.metrics.pad_y
		if event.header_tag:
			pw, _ = _measure_pill(card.ctx, event.header_tag)
			draw_repo_header(
				card.ctx, y, event.source,
				max_left_width=card.content_w - pw - card.metrics.element_gap,
			)
			_draw_pill(
				card.ctx, card.right_edge - pw, y + 1, event.header_tag,
				bg=(card.accent[0] * 0.25, card.accent[1] * 0.25, card.accent[2] * 0.25),
				border=card.accent,
				fg=card.accent,
			)
		else:
			draw_repo_header(card.ctx, y, event.source)
		return card.metrics.header_h

	def draw_body(self, card: CardContext) -> None:
		event: NoticeEvent = card.event
		ctx = card.ctx
		m = card.metrics
		y = card.y_top + m.section_gap
		limit = card.y_bottom

		if event.title and y + LINE_HEIGHT_TITLE <= limit + 2:
			avail = max(float(LINE_HEIGHT_TITLE), limit - y)
			max_lines = 1 if avail < LINE_HEIGHT_TITLE * 2 else MAX_TITLE_LINES
			y += draw_card_title(ctx, card.x_start, y, event.title, card.content_w, max_lines=max_lines)

		if event.badges:
			badge_h = float(card.extra.get("badge_h") or 22.0)
			if y + m.element_gap + badge_h <= limit:
				y += m.element_gap
				cx = card.x_start
				for badge in event.badges:
					pw, _ = _measure_pill(ctx, badge)
					if cx + pw > card.right_edge and cx > card.x_start:
						break
					_draw_pill(ctx, cx, y, badge)
					cx += pw + 6
				y += badge_h

		if event.body:
			avail = limit - (y + m.section_gap)
			fit_lines = min(MAX_NOTICE_BODY_LINES, max(0, int(avail // m.line_height_body)))
			if fit_lines > 0:
				y += m.section_gap
				set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
				ascent = ctx.font_extents()[0]
				y += draw_markdown_block(
					ctx, card.x_start, y + ascent,
					event.body, card.content_w, fit_lines,
					FONT_SIZE_BODY, m.line_height_body, TEXT_SECONDARY,
					fade_on_overflow=True,
				)

		if event.meta_lines:
			line_h = max(16, m.line_height_body - 2)
			for idx, (label, value) in enumerate(event.meta_lines):
				gap = m.element_gap if idx == 0 else 2
				if y + gap + line_h > limit:
					break
				y += gap
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
				prefix = f"{label}: "
				prefix_w, _ = measure_text(ctx, prefix)
				baseline = centered_baseline(ctx, y + line_h / 2)
				draw_text_shadowed(ctx, card.x_start, baseline, prefix, TEXT_MUTED)
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				draw_text_ellipsis(
					ctx, card.x_start + prefix_w, baseline,
					value, max(20.0, card.content_w - prefix_w), TEXT_PRIMARY,
				)
				y += line_h

		if event.note:
			note_line_h = max(16, m.line_height_body - 2)
			avail = limit - (y + m.element_gap)
			fit_note = min(MAX_NOTICE_NOTE_LINES, max(0, int(avail // note_line_h)))
			if fit_note > 0:
				y += m.element_gap
				note_top = y
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				ascent = ctx.font_extents()[0]
				drawn_h = draw_markdown_block(
					ctx, card.x_start + NOTE_INDENT, y + ascent,
					event.note, card.content_w - NOTE_INDENT, fit_note,
					FONT_SIZE_SMALL, note_line_h, TEXT_MUTED,
					fade_on_overflow=True,
				)
				ctx.rectangle(card.x_start + 2, note_top + 2, 2.5, max(10.0, drawn_h - 4))
				ctx.set_source_rgb(*REPLY_BAR_COLOR)
				ctx.fill()

	def draw_footer(self, card: CardContext) -> None:
		event: NoticeEvent = card.event
		ctx = card.ctx
		m = card.metrics
		author = event.author

		if author is None:
			cy = card.y_footer + m.line_height_body / 2
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
			draw_text_ellipsis(
				ctx, card.x_start, centered_baseline(ctx, cy),
				event.action_label, card.content_w, card.accent,
			)
			return

		avatar_r = m.avatar_size / 2
		cy = card.y_footer + avatar_r
		draw_avatar(
			ctx, card.x_start + avatar_r, cy, avatar_r,
			surface=card.avatars.get(author.username),
			fallback_letter=author.display_name[:1].upper() if author.display_name else "?",
		)

		name_x = card.x_start + m.avatar_size + m.element_gap
		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
		baseline = centered_baseline(ctx, cy)
		action_w = 0.0
		if event.action_label:
			action_w, _ = measure_text(ctx, event.action_label)
		max_name_w = max(60.0, card.content_w - m.avatar_size - m.element_gap - (action_w + 8 if action_w else 0))
		drawn_w = draw_text_ellipsis(ctx, name_x, baseline, author.display_name, max_name_w, TEXT_PRIMARY)
		if event.action_label:
			draw_text_shadowed(ctx, name_x + drawn_w + 8, baseline, event.action_label, card.accent)


def render_notice_card(
	event: NoticeEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a `NoticeEvent` card and return PNG bytes."""
	return NoticeCardRenderer().render(
		event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode,
	)

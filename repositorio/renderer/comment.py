"""Comment event card renderer."""

from __future__ import annotations
import random
from typing import Any

import cairo

from ..consts import MAX_COMMENT_LINES, MAX_REPLY_LINES, MAX_TITLE_LINES
from ..events import CommentEvent
from ..i18n import Translator
from .base import CardContext, CardRenderer
from .components import (
	centered_baseline,
	draw_avatar,
	draw_card_title,
	draw_context_header,
	draw_reply_arrow,
	draw_text_ellipsis,
	draw_text_shadowed,
	measure_card_title,
	measure_text,
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_block, measure_markdown_overflow
from .theme import (
	ACCENT_COMMENT,
	AVATAR_RENDER_SIZE,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	REPLY_BAR_COLOR,
	SECTION_GAP,
	TEXT_MUTED,
	TEXT_PRIMARY,
)

REPLY_INDENT = 14


class CommentCardRenderer(CardRenderer):
	"""Template-method renderer for commit and PR comment cards."""

	def accent_color(self, event: CommentEvent, tr: Translator) -> tuple[float, float, float]:
		return ACCENT_COMMENT

	def measure_body(
		self,
		event: CommentEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		total = 0.0
		has_context_title = bool(event.context_title and event.context_title.strip())
		state["has_context_title"] = has_context_title
		if has_context_title:
			title_h = measure_card_title(event.context_title.splitlines()[0].strip(), content_w)
			total += title_h

		has_reply = bool(event.reply_to_body and event.reply_to_body.strip())
		state["has_reply"] = has_reply
		if has_reply:
			reply_body_h, _ = measure_markdown_block(
				event.reply_to_body or "", content_w - REPLY_INDENT, MAX_REPLY_LINES,
				FONT_SIZE_SMALL, LINE_HEIGHT_BODY,
			)
			state["reply_body_h"] = reply_body_h
			if total > 0:
				total += SECTION_GAP
			if event.reply_to_author:
				total += LINE_HEIGHT_BODY
			total += reply_body_h + ELEMENT_GAP + 14

		body_h, _, _ = measure_markdown_overflow(
			event.body, content_w, MAX_COMMENT_LINES,
			FONT_SIZE_BODY, LINE_HEIGHT_BODY,
		)
		if total > 0:
			total += SECTION_GAP
		total += body_h
		return total

	def measure_footer(
		self,
		event: CommentEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		return float(AVATAR_RENDER_SIZE)

	def resolve_footer_height(self, card: CardContext) -> float:
		return float(card.metrics.avatar_size)

	def draw_header(self, card: CardContext) -> float:
		event: CommentEvent = card.event
		draw_context_header(
			card.ctx, card.metrics.pad_y, event.repository,
			event.context_type, event.context_ref, event.context_branch, card.accent,
		)
		return card.metrics.header_h

	def draw_body(self, card: CardContext) -> None:
		event: CommentEvent = card.event
		ctx = card.ctx
		m = card.metrics
		y = card.y_top
		limit = card.y_bottom

		if card.extra.get("has_context_title"):
			ctx_line = event.context_title.splitlines()[0].strip()
			avail_for_title_and_body = limit - (y + m.section_gap)
			max_t_lines = 1 if avail_for_title_and_body < (LINE_HEIGHT_TITLE * 2 + m.section_gap + m.line_height_body) else MAX_TITLE_LINES
			if avail_for_title_and_body >= LINE_HEIGHT_TITLE + m.line_height_body:
				y += m.section_gap
				y += draw_card_title(ctx, card.x_start, y, ctx_line, card.content_w, max_lines=max_t_lines)

		if card.extra.get("has_reply"):
			reply_body_h = float(card.extra.get("reply_body_h") or 0.0)
			quote_need = (LINE_HEIGHT_BODY if event.reply_to_author else 0) + reply_body_h + m.element_gap + 14 + m.section_gap
			avail_after_quote = limit - (y + m.section_gap + quote_need)
			if avail_after_quote >= m.line_height_body:
				y += m.section_gap
				quote_top = y

				if event.reply_to_author:
					set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
					ascent = ctx.font_extents()[0]
					draw_text_ellipsis(
						ctx, card.x_start + REPLY_INDENT, y + ascent,
						event.reply_to_author.display_name, card.content_w - REPLY_INDENT, TEXT_MUTED,
					)
					y += LINE_HEIGHT_BODY

				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				ascent = ctx.font_extents()[0]
				drawn_reply_h = draw_markdown_block(
					ctx, card.x_start + REPLY_INDENT, y + ascent,
					event.reply_to_body or "", card.content_w - REPLY_INDENT,
					MAX_REPLY_LINES, FONT_SIZE_SMALL, LINE_HEIGHT_BODY, TEXT_MUTED,
				)
				y += drawn_reply_h

				ctx.rectangle(card.x_start + 2, quote_top + 2, 2.5, max(10.0, y - quote_top - 4))
				ctx.set_source_rgb(*REPLY_BAR_COLOR)
				ctx.fill()

				y += 4
				draw_reply_arrow(ctx, card.x_start + 3, y, 13, TEXT_PRIMARY)
				y += 13 + m.element_gap
			else:
				y += m.section_gap
		else:
			y += m.section_gap

		avail_body_h = max(0.0, limit - y)
		fit_comment_lines = min(MAX_COMMENT_LINES, max(1 if avail_body_h >= 16 else 0, int(avail_body_h // m.line_height_body)))
		if fit_comment_lines > 0:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
			ascent = ctx.font_extents()[0]
			draw_markdown_block(
				ctx, card.x_start, y + ascent,
				event.body, card.content_w, fit_comment_lines,
				FONT_SIZE_BODY, m.line_height_body, TEXT_PRIMARY,
				fade_on_overflow=True,
			)

	def draw_footer(self, card: CardContext) -> None:
		event: CommentEvent = card.event
		ctx = card.ctx
		m = card.metrics
		avatar_r = m.avatar_size / 2
		author_cy = card.y_footer + avatar_r
		draw_avatar(
			ctx, card.x_start + avatar_r, author_cy, avatar_r,
			surface=card.avatars.get(event.author.username),
			fallback_letter=event.author.display_name[:1].upper() if event.author.display_name else "?",
		)

		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
		name_baseline = centered_baseline(ctx, author_cy)
		commented_label = card.tr.t("cards.comment.commented")
		commented_w, _ = measure_text(ctx, commented_label)
		name_x = card.x_start + m.avatar_size + m.element_gap
		max_name_w = max(60.0, card.content_w - m.avatar_size - m.element_gap - commented_w - 8)
		drawn_name_w = draw_text_ellipsis(
			ctx, name_x, name_baseline, event.author.display_name, max_name_w, TEXT_PRIMARY,
		)
		draw_text_shadowed(ctx, name_x + drawn_name_w + 8, name_baseline, commented_label, card.accent)


def render_comment_card(
	event: CommentEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a comment-event card and return PNG bytes."""
	return CommentCardRenderer().render(
		event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode,
	)

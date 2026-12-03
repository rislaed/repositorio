"""Comment event card renderer."""

from __future__ import annotations
import random

import cairo

from ..consts import MAX_COMMENT_LINES, MAX_REPLY_LINES, MAX_TITLE_LINES
from ..events import CommentEvent
from ..i18n import get_translator
from .components import (
	card_to_png,
	centered_baseline,
	create_card,
	draw_accent_bar,
	draw_avatar,
	draw_card_title,
	draw_context_header,
	draw_reply_arrow,
	draw_text_ellipsis,
	draw_text_shadowed,
	measure_card_title,
	measure_text,
	resolve_card_height,
	resolve_card_metrics,
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_block, measure_markdown_overflow
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_COMMENT,
	AVATAR_RENDER_RADIUS,
	AVATAR_RENDER_SIZE,
	CARD_PADDING,
	CARD_WIDTH,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	HEADER_HEIGHT,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	MIN_CARD_HEIGHT,
	REPLY_BAR_COLOR,
	SECTION_GAP,
	TEXT_MUTED,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

REPLY_INDENT = 14


def render_comment_card(
	event: CommentEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a comment-event card and return PNG bytes."""
	tr = get_translator(lang)
	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	content_w = CARD_WIDTH - x_start - CARD_PADDING

	# ------------------------------------------------------------------
	# Height pre-calculation
	# ------------------------------------------------------------------
	raw_height = CARD_PADDING + HEADER_HEIGHT

	has_context_title = bool(event.context_title and event.context_title.strip())
	if has_context_title:
		title_h = measure_card_title(event.context_title.splitlines()[0].strip(), content_w)
		raw_height += SECTION_GAP + title_h

	has_reply = bool(event.reply_to_body and event.reply_to_body.strip())
	if has_reply:
		reply_body_h, _ = measure_markdown_block(
			event.reply_to_body or "", content_w - REPLY_INDENT, MAX_REPLY_LINES,
			FONT_SIZE_SMALL, LINE_HEIGHT_BODY,
		)
		raw_height += SECTION_GAP
		if event.reply_to_author:
			raw_height += LINE_HEIGHT_BODY
		raw_height += reply_body_h + ELEMENT_GAP + 14

	body_h, _, _ = measure_markdown_overflow(
		event.body, content_w, MAX_COMMENT_LINES,
		FONT_SIZE_BODY, LINE_HEIGHT_BODY,
	)
	raw_height += SECTION_GAP + body_h
	raw_height += SECTION_GAP + AVATAR_RENDER_SIZE + CARD_PADDING

	height = resolve_card_height(raw_height, CARD_WIDTH, min_size_mode=min_size_mode)
	m = resolve_card_metrics(height, raw_height)

	# ------------------------------------------------------------------
	# Surface
	# ------------------------------------------------------------------
	surface, ctx = create_card(CARD_WIDTH, height, tail_rng=tail_rng, min_size_mode=min_size_mode)
	draw_accent_bar(ctx, 0, height, ACCENT_COMMENT)

	y = m.pad_y
	author_y = height - m.pad_y - m.avatar_size
	avatar_r = m.avatar_size / 2
	author_cy = author_y + avatar_r

	# --- Header (repo on left; branch pill shifted left of bold #PR when PR context) ---
	draw_context_header(
		ctx, y, event.repository,
		event.context_type, event.context_ref, event.context_branch, ACCENT_COMMENT,
	)
	y += m.header_h

	# --- Commit / PR subject title (unified style across all cards) ---
	if has_context_title:
		ctx_line = event.context_title.splitlines()[0].strip()
		avail_for_title_and_body = author_y - m.section_gap - (y + m.section_gap)
		max_t_lines = 1 if avail_for_title_and_body < (LINE_HEIGHT_TITLE * 2 + m.section_gap + m.line_height_body) else MAX_TITLE_LINES
		if avail_for_title_and_body >= LINE_HEIGHT_TITLE + m.line_height_body:
			y += m.section_gap
			y += draw_card_title(ctx, x_start, y, ctx_line, content_w, max_lines=max_t_lines)

	# --- Original message (up to 2 lines, no italics) with arrow after it ---
	if has_reply:
		quote_need = (LINE_HEIGHT_BODY if event.reply_to_author else 0) + reply_body_h + m.element_gap + 14 + m.section_gap
		avail_after_quote = author_y - m.section_gap - (y + m.section_gap + quote_need)
		if avail_after_quote >= m.line_height_body:
			y += m.section_gap
			quote_top = y

			if event.reply_to_author:
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
				ascent = ctx.font_extents()[0]
				draw_text_ellipsis(
					ctx, x_start + REPLY_INDENT, y + ascent,
					event.reply_to_author.display_name, content_w - REPLY_INDENT, TEXT_MUTED,
				)
				y += LINE_HEIGHT_BODY

			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
			ascent = ctx.font_extents()[0]
			drawn_reply_h = draw_markdown_block(
				ctx, x_start + REPLY_INDENT, y + ascent,
				event.reply_to_body or "", content_w - REPLY_INDENT,
				MAX_REPLY_LINES, FONT_SIZE_SMALL, LINE_HEIGHT_BODY, TEXT_MUTED,
			)
			y += drawn_reply_h

			ctx.rectangle(x_start + 2, quote_top + 2, 2.5, max(10.0, y - quote_top - 4))
			ctx.set_source_rgb(*REPLY_BAR_COLOR)
			ctx.fill()

			y += 4
			draw_reply_arrow(ctx, x_start + 3, y, 13, TEXT_PRIMARY)
			y += 13 + m.element_gap
		else:
			y += m.section_gap
	else:
		y += m.section_gap

	# --- Comment body (up to MAX_COMMENT_LINES, clamped cleanly above footer with alpha fade) ---
	avail_body_h = max(0.0, author_y - m.section_gap - y)
	fit_comment_lines = min(MAX_COMMENT_LINES, max(1 if avail_body_h >= 16 else 0, int(avail_body_h // m.line_height_body)))
	if fit_comment_lines > 0:
		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
		ascent = ctx.font_extents()[0]
		draw_markdown_block(
			ctx, x_start, y + ascent,
			event.body, content_w, fit_comment_lines,
			FONT_SIZE_BODY, m.line_height_body, TEXT_PRIMARY,
			fade_on_overflow=True,
		)

	# --- Author row anchored at bottom ---
	avatar_surface = avatars.get(event.author.username)
	draw_avatar(
		ctx, x_start + avatar_r, author_cy,
		avatar_r,
		surface=avatar_surface,
		fallback_letter=event.author.display_name[:1].upper() if event.author.display_name else "?",
	)

	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
	name_baseline = centered_baseline(ctx, author_cy)
	commented_label = tr.t("cards.comment.commented")
	commented_w, _ = measure_text(ctx, commented_label)
	name_x = x_start + m.avatar_size + m.element_gap
	max_name_w = max(60.0, content_w - m.avatar_size - m.element_gap - commented_w - 8)
	drawn_name_w = draw_text_ellipsis(
		ctx, name_x, name_baseline, event.author.display_name, max_name_w, TEXT_PRIMARY,
	)
	draw_text_shadowed(ctx, name_x + drawn_name_w + 8, name_baseline, commented_label, ACCENT_COMMENT)

	return card_to_png(surface)

"""Release event card renderer."""

from __future__ import annotations
import random

import cairo

from ..consts import MAX_TITLE_LINES
from ..events import ReleaseEvent
from ..i18n import get_translator
from .components import (
	apply_crisp_font_options,
	card_to_png,
	centered_baseline,
	create_card,
	draw_accent_bar,
	draw_avatar,
	draw_branch_pill,
	draw_repo_header,
	draw_sha,
	draw_tag_icon,
	draw_tag_pill,
	draw_text_ellipsis,
	draw_text_shadowed,
	measure_branch_pill,
	measure_tag_pill,
	measure_text,
	resolve_card_height,
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_block
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_RELEASE,
	AVATAR_RENDER_RADIUS,
	AVATAR_RENDER_SIZE,
	CARD_PADDING,
	CARD_WIDTH,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_FAMILY_MONO,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	FONT_SIZE_TITLE,
	HEADER_HEIGHT,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	SECTION_GAP,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

MAX_BODY_LINES = 2


def render_release_card(
	event: ReleaseEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
) -> bytes:
	"""Render a release-event card and return PNG bytes."""
	tr = get_translator(lang)
	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	content_w = CARD_WIDTH - x_start - CARD_PADDING

	# ------------------------------------------------------------------
	# Height pre-calculation
	# ------------------------------------------------------------------
	tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
	tmp_ctx = cairo.Context(tmp)
	apply_crisp_font_options(tmp_ctx)
	_, pill_h_hdr, _ = measure_branch_pill(tmp_ctx, "main")

	release_title = event.name or event.tag
	raw_height = CARD_PADDING + HEADER_HEIGHT

	if release_title:
		title_h, _ = measure_markdown_block(
			release_title, content_w, MAX_TITLE_LINES,
			FONT_SIZE_TITLE, LINE_HEIGHT_TITLE, bold=True,
		)
		raw_height += SECTION_GAP + title_h

	if event.body:
		body_h, _ = measure_markdown_block(
			event.body, content_w, MAX_BODY_LINES,
			FONT_SIZE_BODY, LINE_HEIGHT_BODY,
		)
		raw_height += SECTION_GAP + body_h

	has_meta_line = bool(event.commit_sha or event.branch)
	meta_row_h = max(float(LINE_HEIGHT_BODY), pill_h_hdr) if event.branch else float(LINE_HEIGHT_BODY)
	footer_rows_h = AVATAR_RENDER_SIZE + (ELEMENT_GAP + meta_row_h if has_meta_line else 0.0)
	raw_height += SECTION_GAP + footer_rows_h + CARD_PADDING
	height = resolve_card_height(raw_height, CARD_WIDTH)

	# ------------------------------------------------------------------
	# Surface
	# ------------------------------------------------------------------
	surface, ctx = create_card(CARD_WIDTH, height, tail_rng=tail_rng)
	draw_accent_bar(ctx, 0, height, ACCENT_RELEASE)

	y = float(CARD_PADDING)

	# --- Header (repo on left; tag pill [🏷 vX.Y.Z] on right) ---
	if event.tag:
		tag_w, _, _ = measure_tag_pill(ctx, event.tag, max_width=content_w * 0.45)
		draw_repo_header(ctx, y, event.repository, max_left_width=content_w - tag_w - ELEMENT_GAP)
		draw_tag_pill(ctx, CARD_WIDTH - CARD_PADDING - tag_w, y, event.tag, max_width=content_w * 0.45)
	else:
		draw_repo_header(ctx, y, event.repository, max_left_width=content_w - 24)
		draw_tag_icon(ctx, CARD_WIDTH - CARD_PADDING - 8, y + pill_h_hdr / 2, 15, ACCENT_RELEASE)
	y += HEADER_HEIGHT

	# --- Release title ---
	if release_title:
		y += SECTION_GAP
		set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE, bold=True)
		ascent = ctx.font_extents()[0]
		block_h = draw_markdown_block(
			ctx, x_start, y + ascent,
			release_title, content_w, MAX_TITLE_LINES,
			FONT_SIZE_TITLE, LINE_HEIGHT_TITLE, TEXT_PRIMARY, bold=True,
		)
		y += block_h

	# --- Body ---
	if event.body:
		y += SECTION_GAP
		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
		ascent = ctx.font_extents()[0]
		draw_markdown_block(
			ctx, x_start, y + ascent,
			event.body, content_w, MAX_BODY_LINES,
			FONT_SIZE_BODY, LINE_HEIGHT_BODY, TEXT_SECONDARY,
		)

	# --- Footer anchored at bottom (author row + commit SHA / branch underneath) ---
	author_y = max(y + SECTION_GAP, height - CARD_PADDING - footer_rows_h)
	author_cy = author_y + AVATAR_RENDER_SIZE / 2
	avatar_surface = avatars.get(event.author.username)
	draw_avatar(
		ctx, x_start + AVATAR_RENDER_RADIUS, author_cy,
		AVATAR_RENDER_RADIUS,
		surface=avatar_surface,
		fallback_letter=event.author.display_name[:1].upper() if event.author.display_name else "?",
	)

	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
	name_baseline = centered_baseline(ctx, author_cy)
	released_label = tr.t("cards.release.released")
	released_w, _ = measure_text(ctx, released_label)
	name_x = x_start + AVATAR_RENDER_SIZE + ELEMENT_GAP
	max_name_w = max(60.0, content_w - AVATAR_RENDER_SIZE - ELEMENT_GAP - released_w - 8)
	drawn_name_w = draw_text_ellipsis(
		ctx, name_x, name_baseline, event.author.display_name, max_name_w, TEXT_PRIMARY,
	)
	draw_text_shadowed(ctx, name_x + drawn_name_w + 8, name_baseline, released_label, ACCENT_RELEASE)

	if has_meta_line:
		meta_y = author_y + AVATAR_RENDER_SIZE + ELEMENT_GAP
		meta_cy = meta_y + meta_row_h / 2
		cx = x_start
		if event.commit_sha:
			set_font(ctx, FONT_FAMILY_MONO, FONT_SIZE_SMALL)
			sha_baseline = centered_baseline(ctx, meta_cy)
			cx += draw_sha(ctx, cx, sha_baseline, event.commit_sha) + ELEMENT_GAP
		if event.branch:
			_, branch_pill_h, _ = measure_branch_pill(ctx, event.branch)
			draw_branch_pill(
				ctx, cx, meta_cy - branch_pill_h / 2,
				event.branch, max_width=CARD_WIDTH - CARD_PADDING - cx,
			)

	return card_to_png(surface)

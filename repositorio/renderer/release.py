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
	draw_card_title,
	draw_repo_header,
	draw_sha,
	draw_tag_icon,
	draw_tag_pill,
	draw_text_ellipsis,
	draw_text_shadowed,
	measure_branch_pill,
	measure_card_title,
	measure_tag_pill,
	measure_text,
	resolve_card_height,
	resolve_card_metrics,
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_block
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_PRERELEASE,
	ACCENT_RELEASE,
	AVATAR_RENDER_RADIUS,
	AVATAR_RENDER_SIZE,
	CARD_PADDING,
	CARD_WIDTH,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	FONT_SIZE_TITLE,
	FOOTER_META_GAP,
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
	min_size_mode: str = "auto",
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
		title_h = measure_card_title(release_title, content_w)
		raw_height += SECTION_GAP + title_h

	if event.body:
		body_h, _ = measure_markdown_block(
			event.body, content_w, MAX_BODY_LINES,
			FONT_SIZE_BODY, LINE_HEIGHT_BODY,
		)
		raw_height += SECTION_GAP + body_h

	has_meta_line = bool(event.commit_sha or event.branch)
	meta_row_h = max(float(LINE_HEIGHT_BODY), pill_h_hdr) if event.branch else float(LINE_HEIGHT_BODY)
	footer_rows_h = AVATAR_RENDER_SIZE + (FOOTER_META_GAP + meta_row_h if has_meta_line else 0.0)
	raw_height += SECTION_GAP + footer_rows_h + CARD_PADDING
	height = resolve_card_height(raw_height, CARD_WIDTH, min_size_mode=min_size_mode)
	m = resolve_card_metrics(height, raw_height)

	# ------------------------------------------------------------------
	# Surface
	# ------------------------------------------------------------------
	accent = ACCENT_PRERELEASE if event.prerelease else ACCENT_RELEASE
	surface, ctx = create_card(CARD_WIDTH, height, tail_rng=tail_rng, min_size_mode=min_size_mode)
	draw_accent_bar(ctx, 0, height, accent)

	y = m.pad_y

	# --- Header (repo on left; tag pill [🏷 vX.Y.Z] on right) ---
	if event.tag:
		tag_w, _, _ = measure_tag_pill(ctx, event.tag, max_width=content_w * 0.45)
		draw_repo_header(ctx, y, event.repository, max_left_width=content_w - tag_w - m.element_gap)
		draw_tag_pill(ctx, CARD_WIDTH - CARD_PADDING - tag_w, y, event.tag, max_width=content_w * 0.45)
	else:
		draw_repo_header(ctx, y, event.repository, max_left_width=content_w - 24)
		draw_tag_icon(ctx, CARD_WIDTH - CARD_PADDING - 8, y + pill_h_hdr / 2, 15, ACCENT_RELEASE)
	y += m.header_h

	show_meta_line = has_meta_line
	cur_footer_h = m.avatar_size + (m.footer_meta_gap + meta_row_h if show_meta_line else 0.0)
	avail_content_h = height - m.pad_y - cur_footer_h - m.section_gap - y - (m.section_gap if release_title else 0.0)
	if release_title and avail_content_h < LINE_HEIGHT_TITLE and show_meta_line:
		show_meta_line = False
		cur_footer_h = float(m.avatar_size)
		avail_content_h = height - m.pad_y - cur_footer_h - m.section_gap - y - m.section_gap

	author_y = max(y, height - m.pad_y - cur_footer_h)

	# --- Release title ---
	if release_title:
		y += m.section_gap
		title_lines = 1 if (author_y - m.section_gap - y) < LINE_HEIGHT_TITLE * 2 else MAX_TITLE_LINES
		y += draw_card_title(ctx, x_start, y, release_title, content_w, max_lines=title_lines)

	# --- Body ---
	if event.body:
		avail_body_h = author_y - m.section_gap - (y + m.section_gap)
		fit_body_lines = min(MAX_BODY_LINES, max(0, int(avail_body_h // m.line_height_body)))
		if fit_body_lines > 0:
			y += m.section_gap
			set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
			ascent = ctx.font_extents()[0]
			draw_markdown_block(
				ctx, x_start, y + ascent,
				event.body, content_w, fit_body_lines,
				FONT_SIZE_BODY, m.line_height_body, TEXT_SECONDARY,
				fade_on_overflow=(fit_body_lines < MAX_BODY_LINES),
			)

	# --- Footer anchored at bottom (author row + commit SHA / branch underneath) ---
	avatar_r = m.avatar_size / 2
	author_cy = author_y + avatar_r
	avatar_surface = avatars.get(event.author.username)
	draw_avatar(
		ctx, x_start + avatar_r, author_cy,
		avatar_r,
		surface=avatar_surface,
		fallback_letter=event.author.display_name[:1].upper() if event.author.display_name else "?",
	)

	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
	name_baseline = centered_baseline(ctx, author_cy)
	released_label = tr.t("cards.release.prerelease" if event.prerelease else "cards.release.released")
	released_w, _ = measure_text(ctx, released_label)
	name_x = x_start + m.avatar_size + m.element_gap
	max_name_w = max(60.0, content_w - m.avatar_size - m.element_gap - released_w - 8)
	drawn_name_w = draw_text_ellipsis(
		ctx, name_x, name_baseline, event.author.display_name, max_name_w, TEXT_PRIMARY,
	)
	draw_text_shadowed(ctx, name_x + drawn_name_w + 8, name_baseline, released_label, accent)

	if show_meta_line:
		meta_y = author_y + m.avatar_size + m.footer_meta_gap
		meta_cy = meta_y + meta_row_h / 2
		cx = x_start
		if event.commit_sha:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
			sha_baseline = centered_baseline(ctx, meta_cy)
			cx += draw_sha(ctx, cx, sha_baseline, event.commit_sha) + ELEMENT_GAP
		if event.branch:
			_, branch_pill_h, _ = measure_branch_pill(ctx, event.branch)
			draw_branch_pill(
				ctx, cx, meta_cy - branch_pill_h / 2,
				event.branch, max_width=CARD_WIDTH - CARD_PADDING - cx,
			)

	return card_to_png(surface)

"""Pull / merge request event card renderer."""

from __future__ import annotations
import random

import cairo

from ..consts import MAX_COMMIT_DESC_LINES, MAX_TITLE_LINES
from ..events import PullRequestEvent
from ..i18n import get_translator
from .components import (
	card_to_png,
	centered_baseline,
	create_card,
	draw_accent_bar,
	draw_arrow_between_pills,
	draw_avatar,
	draw_branch_pill,
	draw_card_title,
	draw_check_circle,
	draw_repo_header,
	draw_stat_badges,
	draw_text_ellipsis,
	draw_text_shadowed,
	measure_branch_pill,
	measure_card_title,
	measure_stat_badges,
	measure_text,
	resolve_card_height,
	resolve_card_metrics,
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_block, measure_markdown_overflow
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_PR_CLOSED,
	ACCENT_PR_DRAFT,
	ACCENT_PR_MERGED,
	ACCENT_PR_OPEN,
	AVATAR_RENDER_RADIUS,
	AVATAR_RENDER_SIZE,
	CARD_PADDING,
	CARD_WIDTH,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	FONT_SIZE_STAT,
	FONT_SIZE_TITLE,
	FOOTER_META_GAP,
	HEADER_HEIGHT,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	MIN_CARD_HEIGHT,
	SECTION_GAP,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)


def render_pull_request_card(
	event: PullRequestEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a pull-request event card and return PNG bytes."""
	tr = get_translator(lang)
	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	content_w = CARD_WIDTH - x_start - CARD_PADDING

	action = event.action  # "opened" | "merged" | "closed" | "review_requested"
	accent_map = {
		"opened": ACCENT_PR_OPEN,
		"merged": ACCENT_PR_MERGED,
		"closed": ACCENT_PR_CLOSED,
		"review_requested": ACCENT_PR_OPEN,
	}
	accent = ACCENT_PR_DRAFT if (event.draft and action == "opened") else accent_map.get(action, ACCENT_PR_OPEN)

	tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
	tmp_ctx = cairo.Context(tmp)
	from .components import apply_crisp_font_options
	apply_crisp_font_options(tmp_ctx)
	arrow_gap = 28.0
	max_single_pill = (content_w - arrow_gap) / 2
	_, ph, _ = measure_branch_pill(tmp_ctx, event.target_branch or "main", max_width=max_single_pill)
	if ph == 0:
		ph = 26.0

	desc_line_h = LINE_HEIGHT_BODY - 2
	title_h = measure_card_title(event.title, content_w)
	desc_h = 0.0
	if event.description:
		desc_h, _, _ = measure_markdown_overflow(
			event.description, content_w, MAX_COMMIT_DESC_LINES,
			FONT_SIZE_SMALL, desc_line_h,
		)

	raw_height = (
		CARD_PADDING
		+ HEADER_HEIGHT
		+ SECTION_GAP + ph
		+ SECTION_GAP + title_h
		+ (ELEMENT_GAP + desc_h if desc_h > 0 else 0)
		+ SECTION_GAP + AVATAR_RENDER_SIZE
		+ FOOTER_META_GAP + LINE_HEIGHT_BODY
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
	pr_label = f"#{event.number}"
	set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE, bold=True)
	tw_pr, _ = measure_text(ctx, pr_label)
	_, pill_h_hdr, _ = measure_branch_pill(ctx, "main")
	draw_repo_header(ctx, y, event.repository, max_left_width=content_w - tw_pr - m.element_gap)

	set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE, bold=True)
	hdr_baseline = centered_baseline(ctx, y + pill_h_hdr / 2)
	draw_text_shadowed(ctx, CARD_WIDTH - CARD_PADDING - tw_pr, hdr_baseline, pr_label, accent)
	y += m.header_h

	# Determine footer rows & whether branch pill row fits at very short fixed heights (e.g. 4:1)
	show_stats_row = True
	footer_rows_h = float(m.avatar_size) + m.footer_meta_gap + m.line_height_body
	min_need_with_branches = y + m.section_gap + ph + m.section_gap + LINE_HEIGHT_TITLE + m.section_gap + footer_rows_h + m.pad_y
	if min_need_with_branches > height:
		footer_rows_h = float(m.avatar_size)
		show_stats_row = False

	show_branch_row = (y + m.section_gap + ph + m.section_gap + LINE_HEIGHT_TITLE + m.section_gap + footer_rows_h + m.pad_y) <= height

	# --- Branch row (source -> target, always white arrow; diagonal slash when closed) ---
	if show_branch_row:
		y += m.section_gap
		src_est, _, _ = measure_branch_pill(ctx, event.source_branch)
		tgt_est, _, _ = measure_branch_pill(ctx, event.target_branch)
		avail_for_pills = content_w - arrow_gap
		if src_est + tgt_est <= avail_for_pills:
			src_max, tgt_max = src_est, tgt_est
		else:
			src_max = max(avail_for_pills * 0.55, avail_for_pills - min(tgt_est, avail_for_pills * 0.45))
			tgt_max = avail_for_pills - src_max

		src_w = draw_branch_pill(ctx, x_start, y, event.source_branch, max_width=src_max)
		tgt_x_start = x_start + src_w + arrow_gap
		draw_branch_pill(ctx, tgt_x_start, y, event.target_branch, max_width=tgt_max)
		pill_mid = y + ph / 2

		draw_arrow_between_pills(
			ctx, x_start + src_w, pill_mid, tgt_x_start, crossed=(action == "closed"),
		)
		y += ph

	y_footer = max(y + m.section_gap, height - m.pad_y - footer_rows_h)

	# --- Title (up to 2 lines, Markdown supported) + optional description ---
	y += m.section_gap
	avail_title_h = max(float(LINE_HEIGHT_TITLE), y_footer - m.section_gap - y)
	title_lines = 1 if avail_title_h < LINE_HEIGHT_TITLE * 2 else MAX_TITLE_LINES
	y += draw_card_title(ctx, x_start, y, event.title, content_w, max_lines=title_lines)

	if desc_h > 0:
		avail_desc_h = y_footer - m.section_gap - (y + m.element_gap)
		fit_desc_lines = min(MAX_COMMIT_DESC_LINES, max(0, int(avail_desc_h // desc_line_h)))
		if fit_desc_lines > 0:
			y += m.element_gap
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
			desc_ascent = ctx.font_extents()[0]
			y += draw_markdown_block(
				ctx, x_start, y + desc_ascent,
				event.description, content_w, fit_desc_lines,
				FONT_SIZE_SMALL, desc_line_h, TEXT_SECONDARY,
				fade_on_overflow=True,
			)

	# --- Footer anchored at bottom of card ---
	actor = event.merged_by if action == "merged" and event.merged_by else event.author
	avatar_surface = avatars.get(actor.username)
	avatar_r = m.avatar_size / 2
	avatar_cy = y_footer + avatar_r
	draw_avatar(
		ctx, x_start + avatar_r, avatar_cy,
		avatar_r,
		surface=avatar_surface,
		fallback_letter=actor.display_name[:1].upper() if actor.display_name else "?",
	)

	name_x = x_start + m.avatar_size + m.element_gap
	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
	row_baseline = centered_baseline(ctx, avatar_cy)

	action_key = "draft" if (event.draft and action == "opened") else action
	action_label = tr.t(f"cards.pr.{action_key}")
	action_w, _ = measure_text(ctx, action_label)

	indicator_r = 9.0
	merge_label = ""
	merge_block_w = 0.0
	if action == "opened":
		if event.mergeable is True:
			merge_label = tr.t("cards.pr.no_conflicts")
		elif event.mergeable is False:
			merge_label = tr.t("cards.pr.conflicts")
		else:
			merge_label = tr.t("cards.pr.checking")
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
		merge_tw, _ = measure_text(ctx, merge_label)
		merge_block_w = indicator_r * 2 + 8 + merge_tw
		reserved_right = merge_block_w + m.element_gap
	else:
		reserved_right = 0.0

	max_name_w = max(60.0, content_w - m.avatar_size - m.element_gap - action_w - m.element_gap - reserved_right)

	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
	drawn_name_w = draw_text_ellipsis(ctx, name_x, row_baseline, actor.display_name, max_name_w, TEXT_PRIMARY)
	draw_text_shadowed(ctx, name_x + drawn_name_w + 8, row_baseline, action_label, accent)

	if action == "opened":
		merge_x = CARD_WIDTH - CARD_PADDING - merge_block_w
		draw_check_circle(ctx, merge_x + indicator_r, avatar_cy, indicator_r, event.mergeable)
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
		draw_text_shadowed(
			ctx, merge_x + indicator_r * 2 + 8, centered_baseline(ctx, avatar_cy),
			merge_label, TEXT_SECONDARY,
		)

	# --- Bottom stats row: "commits and files" on left + diff stats on right ---
	if show_stats_row:
		stats_y = y_footer + m.avatar_size + m.footer_meta_gap
		stats_cy = stats_y + m.line_height_body / 2
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
		if event.commits_count > 0 and event.files_changed > 0:
			summary_text = tr.t(
				"cards.push.summary",
				commits=tr.plural("commit", event.commits_count),
				files=tr.plural("file", event.files_changed),
			)
		elif event.files_changed > 0:
			summary_text = tr.plural("file", event.files_changed)
		else:
			summary_text = tr.plural("commit", event.commits_count)

		draw_text_shadowed(ctx, x_start, centered_baseline(ctx, stats_cy), summary_text, TEXT_SECONDARY)

		if event.additions > 0 or event.deletions > 0:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
			stat_w = measure_stat_badges(ctx, additions=event.additions, deletions=event.deletions)
			draw_stat_badges(
				ctx, CARD_WIDTH - CARD_PADDING - stat_w, centered_baseline(ctx, stats_cy),
				additions=event.additions, deletions=event.deletions,
			)

	return card_to_png(surface)

"""Push / commit event card renderer."""

from __future__ import annotations
import random

import cairo

from ..consts import (
	MAX_COMMITS_DISPLAYED,
	MAX_COMMITS_HEAD,
	MAX_COMMITS_TAIL,
	MAX_COMMIT_DESC_LINES,
	MAX_TITLE_LINES,
)
from ..events import CommitInfo, PushEvent
from ..i18n import Translator, get_translator
from .components import (
	card_to_png,
	centered_baseline,
	create_card,
	draw_accent_bar,
	draw_avatar,
	draw_card_title,
	draw_pr_badge,
	draw_repo_header,
	draw_sha,
	draw_stat_badges,
	draw_text_ellipsis,
	draw_text_shadowed,
	draw_warning_icon,
	measure_card_title,
	measure_stat_badges,
	measure_text,
	resolve_card_height,
	set_font,
)
from .diff import draw_commit_diff_block, measure_commit_diff_block
from .markdown import draw_markdown_block, measure_markdown_block, measure_markdown_overflow
from .theme import (
	ACCENT_BAR_WIDTH,
	ACCENT_COMMIT,
	ACCENT_FORCE_PUSH,
	AVATAR_RENDER_RADIUS,
	AVATAR_RENDER_SIZE,
	CARD_PADDING,
	CARD_WIDTH,
	COMMIT_ROW_GAP,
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
	SECTION_GAP,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)


def _draw_force_transition(
	ctx: cairo.Context,
	x: float,
	meta_cy: float,
	event: PushEvent,
	label: str | None = None,
) -> float:
	"""Draw a warning triangle, optional force-push label, and ``before -> after`` SHA transition."""
	warn_size = 13.0
	draw_warning_icon(ctx, x + warn_size / 2, meta_cy, warn_size, ACCENT_FORCE_PUSH)
	cx = x + warn_size + 7.0

	if label:
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
		label_baseline = centered_baseline(ctx, meta_cy)
		draw_text_shadowed(ctx, cx, label_baseline, label, ACCENT_FORCE_PUSH)
		lw, _ = measure_text(ctx, label)
		cx += lw + 8.0

	before_short = event.before_sha[:8] if event.before_sha else "00000000"
	after_short = event.after_sha[:8] if event.after_sha else "00000000"
	sha_text = f"{before_short} → {after_short}"
	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
	sha_baseline = centered_baseline(ctx, meta_cy)
	draw_text_shadowed(ctx, cx, sha_baseline, sha_text, TEXT_SECONDARY)
	tw, _ = measure_text(ctx, sha_text)
	return (cx - x) + tw


def _render_single_commit_card(
	event: PushEvent,
	commit: CommitInfo,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None,
	tr: Translator,
	show_diff: bool = False,
	diff_file_index: int = 0,
	min_size_mode: str = "auto",
) -> bytes:
	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	content_w = CARD_WIDTH - x_start - CARD_PADDING
	accent = ACCENT_FORCE_PUSH if event.forced else ACCENT_COMMIT

	desc_line_h = LINE_HEIGHT_BODY - 2  # 22px crisp spacing for commit description
	msg_h = measure_card_title(commit.message, content_w)
	diff_h = measure_commit_diff_block(commit, file_index=diff_file_index) if show_diff else 0.0
	desc_h = 0.0
	if diff_h == 0.0 and commit.description:
		desc_h, _, _ = measure_markdown_overflow(
			commit.description, content_w, MAX_COMMIT_DESC_LINES,
			FONT_SIZE_SMALL, desc_line_h,
		)

	has_meta_line = bool(event.forced or commit.sha or commit.associated_prs)

	raw_height = CARD_PADDING + HEADER_HEIGHT
	raw_height += SECTION_GAP + max(LINE_HEIGHT_TITLE, msg_h)
	if diff_h > 0:
		raw_height += SECTION_GAP + diff_h
	elif desc_h > 0:
		raw_height += ELEMENT_GAP + desc_h
	raw_height += SECTION_GAP + AVATAR_RENDER_SIZE
	if has_meta_line:
		raw_height += FOOTER_META_GAP + LINE_HEIGHT_BODY
	raw_height += CARD_PADDING

	height = resolve_card_height(raw_height, CARD_WIDTH, min_size_mode=min_size_mode)
	surface, ctx = create_card(CARD_WIDTH, height, tail_rng=tail_rng, min_size_mode=min_size_mode)
	draw_accent_bar(ctx, 0, height, accent)

	y = float(CARD_PADDING)
	draw_repo_header(ctx, y, event.repository, right_text=event.branch, right_pill=True)
	y += HEADER_HEIGHT

	# Commit headline + either compact diff preview (when expanded) or commit description (default)
	y += SECTION_GAP
	y += draw_card_title(ctx, x_start, y, commit.message, content_w)

	if diff_h > 0:
		y += SECTION_GAP
		y += draw_commit_diff_block(ctx, x_start, y, content_w, commit, file_index=diff_file_index)
	elif desc_h > 0:
		y += ELEMENT_GAP
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
		desc_ascent = ctx.font_extents()[0]
		y += draw_markdown_block(
			ctx, x_start, y + desc_ascent,
			commit.description, content_w, MAX_COMMIT_DESC_LINES,
			FONT_SIZE_SMALL, desc_line_h, TEXT_SECONDARY,
			fade_on_overflow=True,
		)

	# Bottom author row ("pushed" / "force pushed") + commit stats, plus SHA/force transition & PRs underneath
	footer_rows_h = AVATAR_RENDER_SIZE + (FOOTER_META_GAP + LINE_HEIGHT_BODY if has_meta_line else 0)
	y_footer = max(y + SECTION_GAP, height - CARD_PADDING - footer_rows_h)

	actor = commit.author
	avatar_cy = y_footer + AVATAR_RENDER_SIZE / 2
	draw_avatar(
		ctx, x_start + AVATAR_RENDER_RADIUS, avatar_cy,
		AVATAR_RENDER_RADIUS,
		surface=avatars.get(actor.username),
		fallback_letter=actor.display_name[:1].upper() if actor.display_name else "?",
	)

	name_x = x_start + AVATAR_RENDER_SIZE + ELEMENT_GAP
	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
	row_baseline = centered_baseline(ctx, avatar_cy)

	pushed_label = tr.t("cards.push.force_pushed" if event.forced else "cards.push.pushed")
	pushed_w, _ = measure_text(ctx, pushed_label)

	total_add = commit.additions or event.additions
	total_del = commit.deletions or event.deletions
	set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
	stat_w = measure_stat_badges(ctx, total_add, total_del, commit.files_changed, translator=tr)
	reserved_right = (stat_w + ELEMENT_GAP) if stat_w > 0 else 0
	max_name_w = max(60.0, content_w - AVATAR_RENDER_SIZE - ELEMENT_GAP - pushed_w - ELEMENT_GAP - reserved_right)

	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
	drawn_name_w = draw_text_ellipsis(ctx, name_x, row_baseline, actor.display_name, max_name_w, TEXT_PRIMARY)
	draw_text_shadowed(ctx, name_x + drawn_name_w + 8, row_baseline, pushed_label, accent)

	if stat_w > 0:
		set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
		stat_baseline = centered_baseline(ctx, avatar_cy)
		draw_stat_badges(
			ctx, CARD_WIDTH - CARD_PADDING - stat_w, stat_baseline,
			additions=total_add, deletions=total_del, files=commit.files_changed,
			translator=tr,
		)

	if has_meta_line:
		meta_y = y_footer + AVATAR_RENDER_SIZE + FOOTER_META_GAP
		meta_cy = meta_y + LINE_HEIGHT_BODY / 2
		cx = x_start
		if event.forced:
			cx += _draw_force_transition(ctx, cx, meta_cy, event) + ELEMENT_GAP
		elif commit.sha:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
			sha_baseline = centered_baseline(ctx, meta_cy)
			cx += draw_sha(ctx, cx, sha_baseline, commit.sha) + ELEMENT_GAP
		if commit.associated_prs:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
			badge_baseline = centered_baseline(ctx, meta_cy)
			for pr_num in commit.associated_prs:
				if cx + 40 > CARD_WIDTH - CARD_PADDING:
					break
				cx += draw_pr_badge(ctx, cx, badge_baseline, pr_num) + 6

	return card_to_png(surface)


def _draw_commit_row(
	ctx: cairo.Context,
	x_start: float,
	col_x: float,
	msg_max_w: float,
	y: float,
	commit: CommitInfo,
	msg_h: float,
	avatars: dict[str, cairo.ImageSurface | None],
	tr: Translator,
) -> float:
	row_h = max(AVATAR_RENDER_SIZE, LINE_HEIGHT_BODY + 4 + msg_h)
	avatar_cx = x_start + AVATAR_RENDER_RADIUS
	avatar_cy = y + min(row_h / 2, AVATAR_RENDER_RADIUS + 4)
	draw_avatar(
		ctx, avatar_cx, avatar_cy, AVATAR_RENDER_RADIUS,
		surface=avatars.get(commit.author.username),
		fallback_letter=commit.author.display_name[:1].upper() if commit.author.display_name else "?",
	)

	meta_cy = y + LINE_HEIGHT_BODY / 2
	set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
	stats_w = measure_stat_badges(
		ctx,
		additions=commit.additions,
		deletions=commit.deletions,
		files=commit.files_changed,
		translator=tr,
	)
	right_limit = CARD_WIDTH - CARD_PADDING - stats_w - (ELEMENT_GAP if stats_w > 0 else 0)
	if stats_w > 0:
		stat_baseline = centered_baseline(ctx, meta_cy)
		draw_stat_badges(
			ctx, CARD_WIDTH - CARD_PADDING - stats_w, stat_baseline,
			additions=commit.additions,
			deletions=commit.deletions,
			files=commit.files_changed,
			translator=tr,
		)

	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
	sha_w, _ = measure_text(ctx, commit.sha[:8] if len(commit.sha) > 8 else commit.sha)

	cx = col_x
	max_author_w = max(50.0, right_limit - cx - sha_w - ELEMENT_GAP)
	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
	author_baseline = centered_baseline(ctx, meta_cy)
	author_w = draw_text_ellipsis(
		ctx, cx, author_baseline, commit.author.display_name, max_author_w, TEXT_SECONDARY,
	)
	cx += author_w + ELEMENT_GAP

	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
	sha_baseline = centered_baseline(ctx, meta_cy)
	sha_drawn_w = draw_sha(ctx, cx, sha_baseline, commit.sha)
	cx += sha_drawn_w + 6

	for pr_num in commit.associated_prs:
		if cx + 36.0 > right_limit:
			break
		cx += draw_pr_badge(ctx, cx, sha_baseline, pr_num) + 4

	set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
	ascent = ctx.font_extents()[0]
	msg_y = y + LINE_HEIGHT_BODY + 4 + ascent
	draw_markdown_block(
		ctx, col_x, msg_y,
		commit.message, msg_max_w, MAX_TITLE_LINES,
		FONT_SIZE_BODY, LINE_HEIGHT_BODY, TEXT_PRIMARY,
	)
	return row_h


def render_push_card(
	event: PushEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	show_diff: bool = False,
	diff_file_index: int = 0,
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a push-event card and return PNG bytes."""
	tr = get_translator(lang)
	if len(event.commits) == 1:
		return _render_single_commit_card(
			event, event.commits[0], avatars, tail_rng, tr,
			show_diff=show_diff, diff_file_index=diff_file_index,
			min_size_mode=min_size_mode,
		)

	x_start = ACCENT_BAR_WIDTH + CARD_PADDING
	accent = ACCENT_FORCE_PUSH if event.forced else ACCENT_COMMIT

	col_x = x_start + AVATAR_RENDER_SIZE + ELEMENT_GAP
	msg_max_w = CARD_WIDTH - CARD_PADDING - col_x

	# Split >10 commits into first 3, skipped middle summary, and last 7
	if len(event.commits) > MAX_COMMITS_DISPLAYED:
		head_commits = event.commits[:MAX_COMMITS_HEAD]
		skipped_commits = event.commits[MAX_COMMITS_HEAD:-MAX_COMMITS_TAIL]
		tail_commits = event.commits[-MAX_COMMITS_TAIL:]
	else:
		head_commits = event.commits
		skipped_commits = []
		tail_commits = []

	head_heights = [
		max(LINE_HEIGHT_BODY, measure_markdown_block(
			c.message, msg_max_w, MAX_TITLE_LINES, FONT_SIZE_BODY, LINE_HEIGHT_BODY,
		)[0])
		for c in head_commits
	]
	tail_heights = [
		max(LINE_HEIGHT_BODY, measure_markdown_block(
			c.message, msg_max_w, MAX_TITLE_LINES, FONT_SIZE_BODY, LINE_HEIGHT_BODY,
		)[0])
		for c in tail_commits
	]

	raw_height = CARD_PADDING + HEADER_HEIGHT

	if head_commits:
		raw_height += SECTION_GAP
		for i, mh in enumerate(head_heights):
			raw_height += max(AVATAR_RENDER_SIZE, LINE_HEIGHT_BODY + 4 + mh)
			if i < len(head_commits) - 1:
				raw_height += COMMIT_ROW_GAP

	if skipped_commits:
		raw_height += COMMIT_ROW_GAP + LINE_HEIGHT_BODY + COMMIT_ROW_GAP
		for i, mh in enumerate(tail_heights):
			raw_height += max(AVATAR_RENDER_SIZE, LINE_HEIGHT_BODY + 4 + mh)
			if i < len(tail_commits) - 1:
				raw_height += COMMIT_ROW_GAP

	footer_rows_h = LINE_HEIGHT_BODY + (ELEMENT_GAP + LINE_HEIGHT_BODY if event.forced else 0)
	raw_height += SECTION_GAP + footer_rows_h + CARD_PADDING
	height = resolve_card_height(raw_height, CARD_WIDTH, min_size_mode=min_size_mode)

	surface, ctx = create_card(CARD_WIDTH, height, tail_rng=tail_rng, min_size_mode=min_size_mode)
	draw_accent_bar(ctx, 0, height, accent)

	y = float(CARD_PADDING)
	draw_repo_header(ctx, y, event.repository, right_text=event.branch, right_pill=True)
	y += HEADER_HEIGHT

	if head_commits:
		y += SECTION_GAP
		for i, commit in enumerate(head_commits):
			y += _draw_commit_row(ctx, x_start, col_x, msg_max_w, y, commit, head_heights[i], avatars, tr)
			if i < len(head_commits) - 1:
				y += COMMIT_ROW_GAP

	if skipped_commits:
		y += COMMIT_ROW_GAP
		mid_cy = y + LINE_HEIGHT_BODY / 2
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
		mid_baseline = centered_baseline(ctx, mid_cy)
		draw_text_shadowed(
			ctx, col_x, mid_baseline,
			tr.t("cards.push.more_commits", count=len(skipped_commits)),
			TEXT_SECONDARY,
		)

		skip_add = sum(c.additions for c in skipped_commits)
		skip_del = sum(c.deletions for c in skipped_commits)
		skip_files = sum(c.files_changed for c in skipped_commits)
		if skip_add > 0 or skip_del > 0 or skip_files > 0:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
			sw = measure_stat_badges(
				ctx, additions=skip_add, deletions=skip_del, files=skip_files, translator=tr,
			)
			draw_stat_badges(
				ctx, CARD_WIDTH - CARD_PADDING - sw, centered_baseline(ctx, mid_cy),
				additions=skip_add, deletions=skip_del, files=skip_files, translator=tr,
			)

		y += LINE_HEIGHT_BODY + COMMIT_ROW_GAP
		for i, commit in enumerate(tail_commits):
			y += _draw_commit_row(ctx, x_start, col_x, msg_max_w, y, commit, tail_heights[i], avatars, tr)
			if i < len(tail_commits) - 1:
				y += COMMIT_ROW_GAP

	# Summary footer (plus force-push warning & SHA transition underneath when forced)
	footer_y = height - CARD_PADDING - footer_rows_h
	footer_cy = footer_y + LINE_HEIGHT_BODY / 2
	set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
	footer_baseline = centered_baseline(ctx, footer_cy)

	total_files = sum(c.files_changed for c in event.commits)
	summary = tr.t(
		"cards.push.summary",
		commits=tr.plural("commit", len(event.commits)),
		files=tr.plural("file", total_files),
	)
	draw_text_shadowed(ctx, x_start, footer_baseline, summary, TEXT_SECONDARY)

	total_add = event.additions or sum(c.additions for c in event.commits)
	total_del = event.deletions or sum(c.deletions for c in event.commits)
	if total_add > 0 or total_del > 0:
		set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
		stat_w = measure_stat_badges(ctx, additions=total_add, deletions=total_del)
		draw_stat_badges(
			ctx, CARD_WIDTH - CARD_PADDING - stat_w, centered_baseline(ctx, footer_cy),
			additions=total_add, deletions=total_del,
		)

	if event.forced:
		force_y = footer_y + LINE_HEIGHT_BODY + ELEMENT_GAP
		_draw_force_transition(
			ctx, x_start, force_y + LINE_HEIGHT_BODY / 2, event, label=tr.t("cards.push.force_pushed"),
		)

	return card_to_png(surface)

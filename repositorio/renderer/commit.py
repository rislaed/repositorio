"""Push / commit event card renderers."""

from __future__ import annotations
import random
from typing import Any

import cairo

from ..consts import (
	MAX_COMMITS_DISPLAYED,
	MAX_COMMITS_HEAD,
	MAX_COMMITS_TAIL,
	MAX_COMMIT_DESC_LINES,
	MAX_TITLE_LINES,
)
from ..events import CommitInfo, PushEvent
from ..i18n import Translator
from .base import CardContext, CardRenderer
from .components import (
	centered_baseline,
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
	set_font,
)
from .diff import draw_commit_diff_block, measure_commit_diff_block
from .markdown import draw_markdown_block, measure_markdown_block, measure_markdown_overflow
from .theme import (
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
	FOOTER_META_GAP,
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


class SingleCommitCardRenderer(CardRenderer):
	"""Template-method renderer for single-commit push cards."""

	def accent_color(self, event: PushEvent, tr: Translator) -> tuple[float, float, float]:
		return ACCENT_FORCE_PUSH if event.forced else ACCENT_COMMIT

	def draw_header(self, card: CardContext) -> float:
		draw_repo_header(card.ctx, card.metrics.pad_y, card.event.repository, right_text=card.event.branch, right_pill=True)
		return card.metrics.header_h

	def measure_body(
		self,
		event: PushEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		commit = event.commits[0]
		desc_line_h = LINE_HEIGHT_BODY - 2
		msg_h = measure_card_title(commit.message, content_w)
		show_diff = bool(state.get("show_diff"))
		diff_file_index = int(state.get("diff_file_index") or 0)
		diff_h = measure_commit_diff_block(commit, file_index=diff_file_index) if show_diff else 0.0
		desc_h = 0.0
		if diff_h == 0.0 and commit.description:
			desc_h, _, _ = measure_markdown_overflow(
				commit.description, content_w, MAX_COMMIT_DESC_LINES,
				FONT_SIZE_SMALL, desc_line_h,
			)
		state["desc_line_h"] = desc_line_h
		state["diff_h"] = diff_h
		state["desc_h"] = desc_h

		total = max(float(LINE_HEIGHT_TITLE), msg_h)
		if diff_h > 0:
			total += SECTION_GAP + diff_h
		elif desc_h > 0:
			total += ELEMENT_GAP + desc_h
		return total

	def measure_footer(
		self,
		event: PushEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		commit = event.commits[0]
		has_meta = bool(event.forced or commit.sha or commit.associated_prs)
		state["has_meta_line"] = has_meta
		return AVATAR_RENDER_SIZE + (FOOTER_META_GAP + LINE_HEIGHT_BODY if has_meta else 0.0)

	def resolve_footer_height(self, card: CardContext) -> float:
		m = card.metrics
		show_meta = bool(card.extra.get("has_meta_line"))
		footer_rows_h = float(m.avatar_size) + (m.footer_meta_gap + m.line_height_body if show_meta else 0.0)
		if show_meta and (card.y_top + m.section_gap + LINE_HEIGHT_TITLE + m.section_gap + footer_rows_h + m.pad_y) > card.height:
			show_meta = False
			footer_rows_h = float(m.avatar_size)
		card.extra["show_meta"] = show_meta
		return footer_rows_h

	def draw_body(self, card: CardContext) -> None:
		event: PushEvent = card.event
		commit = event.commits[0]
		ctx = card.ctx
		m = card.metrics
		y = card.y_top + m.section_gap
		limit = card.y_bottom

		avail_title_h = max(float(LINE_HEIGHT_TITLE), limit - y)
		title_lines = 1 if avail_title_h < LINE_HEIGHT_TITLE * 2 else MAX_TITLE_LINES
		y += draw_card_title(ctx, card.x_start, y, commit.message, card.content_w, max_lines=title_lines)

		diff_h = float(card.extra.get("diff_h") or 0.0)
		desc_h = float(card.extra.get("desc_h") or 0.0)
		desc_line_h = float(card.extra.get("desc_line_h") or (LINE_HEIGHT_BODY - 2))
		if diff_h > 0:
			avail_diff_h = limit - (y + m.section_gap)
			if avail_diff_h > 0:
				y += m.section_gap
				draw_commit_diff_block(
					ctx, card.x_start, y, card.content_w, commit,
					file_index=card.diff_file_index,
					max_height=(avail_diff_h if card.height < card.raw_height else None),
				)
		elif desc_h > 0:
			avail_desc_h = limit - (y + m.element_gap)
			fit_desc_lines = min(MAX_COMMIT_DESC_LINES, max(0, int(avail_desc_h // desc_line_h)))
			if fit_desc_lines > 0:
				y += m.element_gap
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				desc_ascent = ctx.font_extents()[0]
				draw_markdown_block(
					ctx, card.x_start, y + desc_ascent,
					commit.description, card.content_w, fit_desc_lines,
					FONT_SIZE_SMALL, desc_line_h, TEXT_SECONDARY,
					fade_on_overflow=True,
				)

	def draw_footer(self, card: CardContext) -> None:
		event: PushEvent = card.event
		commit = event.commits[0]
		ctx = card.ctx
		m = card.metrics
		tr = card.tr
		y_footer = card.y_footer
		actor = commit.author
		avatar_r = m.avatar_size / 2
		avatar_cy = y_footer + avatar_r

		draw_avatar(
			ctx, card.x_start + avatar_r, avatar_cy, avatar_r,
			surface=card.avatars.get(actor.username),
			fallback_letter=actor.display_name[:1].upper() if actor.display_name else "?",
		)

		name_x = card.x_start + m.avatar_size + m.element_gap
		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
		row_baseline = centered_baseline(ctx, avatar_cy)

		pushed_label = tr.t("cards.push.force_pushed" if event.forced else "cards.push.pushed")
		pushed_w, _ = measure_text(ctx, pushed_label)

		total_add = commit.additions or event.additions
		total_del = commit.deletions or event.deletions
		set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
		stat_w = measure_stat_badges(ctx, total_add, total_del, commit.files_changed, translator=tr)
		reserved_right = (stat_w + m.element_gap) if stat_w > 0 else 0
		max_name_w = max(60.0, card.content_w - m.avatar_size - m.element_gap - pushed_w - m.element_gap - reserved_right)

		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
		drawn_name_w = draw_text_ellipsis(ctx, name_x, row_baseline, actor.display_name, max_name_w, TEXT_PRIMARY)
		draw_text_shadowed(ctx, name_x + drawn_name_w + 8, row_baseline, pushed_label, card.accent)

		if stat_w > 0:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
			draw_stat_badges(
				ctx, card.right_edge - stat_w, centered_baseline(ctx, avatar_cy),
				additions=total_add, deletions=total_del, files=commit.files_changed,
				translator=tr,
			)

		if card.extra.get("show_meta"):
			meta_y = y_footer + m.avatar_size + m.footer_meta_gap
			meta_cy = meta_y + m.line_height_body / 2
			cx = card.x_start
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
					if cx + 40 > card.right_edge:
						break
					cx += draw_pr_badge(ctx, cx, badge_baseline, pr_num) + 6


class MultiCommitCardRenderer(CardRenderer):
	"""Template-method renderer for multi-commit (and empty-commit) push cards."""

	def accent_color(self, event: PushEvent, tr: Translator) -> tuple[float, float, float]:
		return ACCENT_FORCE_PUSH if event.forced else ACCENT_COMMIT

	def draw_header(self, card: CardContext) -> float:
		draw_repo_header(card.ctx, card.metrics.pad_y, card.event.repository, right_text=card.event.branch, right_pill=True)
		return card.metrics.header_h

	def measure_body(
		self,
		event: PushEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		x_start, _ = self.content_origin()
		col_x = x_start + AVATAR_RENDER_SIZE + ELEMENT_GAP
		msg_max_w = self.width - CARD_PADDING - col_x
		state["col_x"] = col_x
		state["msg_max_w"] = msg_max_w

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
		state["head_commits"] = head_commits
		state["skipped_commits"] = skipped_commits
		state["tail_commits"] = tail_commits
		state["head_heights"] = head_heights
		state["tail_heights"] = tail_heights

		total = 0.0
		if head_commits:
			for i, mh in enumerate(head_heights):
				total += max(AVATAR_RENDER_SIZE, LINE_HEIGHT_BODY + 4 + mh)
				if i < len(head_commits) - 1:
					total += COMMIT_ROW_GAP
		if skipped_commits:
			total += COMMIT_ROW_GAP + LINE_HEIGHT_BODY + COMMIT_ROW_GAP
			for i, mh in enumerate(tail_heights):
				total += max(AVATAR_RENDER_SIZE, LINE_HEIGHT_BODY + 4 + mh)
				if i < len(tail_commits) - 1:
					total += COMMIT_ROW_GAP
		return total

	def measure_footer(
		self,
		event: PushEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		return float(LINE_HEIGHT_BODY + (ELEMENT_GAP + LINE_HEIGHT_BODY if event.forced else 0))

	def resolve_footer_height(self, card: CardContext) -> float:
		m = card.metrics
		return float(m.line_height_body + (m.element_gap + m.line_height_body if card.event.forced else 0))

	def draw_body(self, card: CardContext) -> None:
		event: PushEvent = card.event
		ctx = card.ctx
		m = card.metrics
		tr = card.tr
		col_x = float(card.extra["col_x"])
		msg_max_w = float(card.extra["msg_max_w"])
		head_commits: list[CommitInfo] = card.extra["head_commits"]
		skipped_commits: list[CommitInfo] = card.extra["skipped_commits"]
		tail_commits: list[CommitInfo] = card.extra["tail_commits"]
		head_heights: list[float] = card.extra["head_heights"]
		tail_heights: list[float] = card.extra["tail_heights"]

		y = card.y_top
		if card.height >= card.raw_height:
			if head_commits:
				y += m.section_gap
				for i, commit in enumerate(head_commits):
					y += _draw_commit_row(ctx, card.x_start, col_x, msg_max_w, y, commit, head_heights[i], card.avatars, tr)
					if i < len(head_commits) - 1:
						y += COMMIT_ROW_GAP

			if skipped_commits:
				y += COMMIT_ROW_GAP
				mid_cy = y + m.line_height_body / 2
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
				draw_text_shadowed(
					ctx, col_x, centered_baseline(ctx, mid_cy),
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
						ctx, card.right_edge - sw, centered_baseline(ctx, mid_cy),
						additions=skip_add, deletions=skip_del, files=skip_files, translator=tr,
					)

				y += m.line_height_body + COMMIT_ROW_GAP
				for i, commit in enumerate(tail_commits):
					y += _draw_commit_row(ctx, card.x_start, col_x, msg_max_w, y, commit, tail_heights[i], card.avatars, tr)
					if i < len(tail_commits) - 1:
						y += COMMIT_ROW_GAP
		else:
			y += m.section_gap
			avail_rows_h = card.available_body_height - m.section_gap
			drawn_count = 0
			for commit in event.commits:
				mh = max(LINE_HEIGHT_BODY, measure_markdown_block(
					commit.message, msg_max_w, 1 if avail_rows_h < 90 else MAX_TITLE_LINES,
					FONT_SIZE_BODY, LINE_HEIGHT_BODY,
				)[0])
				row_need = max(AVATAR_RENDER_SIZE, LINE_HEIGHT_BODY + 4 + mh)
				gap_need = COMMIT_ROW_GAP if drawn_count > 0 else 0.0
				if avail_rows_h < gap_need + row_need:
					break
				y += gap_need
				avail_rows_h -= gap_need
				drawn_h = _draw_commit_row(ctx, card.x_start, col_x, msg_max_w, y, commit, mh, card.avatars, tr)
				y += drawn_h
				avail_rows_h -= drawn_h
				drawn_count += 1
			if drawn_count == 0 and event.commits:
				c0 = event.commits[0]
				set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
				row_cy = y + m.line_height_body / 2
				draw_text_ellipsis(
					ctx, card.x_start, centered_baseline(ctx, row_cy),
					c0.message.splitlines()[0], card.right_edge - card.x_start, TEXT_PRIMARY,
				)

	def draw_footer(self, card: CardContext) -> None:
		event: PushEvent = card.event
		ctx = card.ctx
		m = card.metrics
		tr = card.tr
		footer_y = card.y_footer
		footer_cy = footer_y + m.line_height_body / 2
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
		footer_baseline = centered_baseline(ctx, footer_cy)

		total_files = sum(c.files_changed for c in event.commits)
		summary = tr.t(
			"cards.push.summary",
			commits=tr.plural("commit", len(event.commits)),
			files=tr.plural("file", total_files),
		)
		draw_text_shadowed(ctx, card.x_start, footer_baseline, summary, TEXT_SECONDARY)

		total_add = event.additions or sum(c.additions for c in event.commits)
		total_del = event.deletions or sum(c.deletions for c in event.commits)
		if total_add > 0 or total_del > 0:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
			stat_w = measure_stat_badges(ctx, additions=total_add, deletions=total_del)
			draw_stat_badges(
				ctx, card.right_edge - stat_w, centered_baseline(ctx, footer_cy),
				additions=total_add, deletions=total_del,
			)

		if event.forced:
			force_y = footer_y + m.line_height_body + m.element_gap
			_draw_force_transition(
				ctx, card.x_start, force_y + m.line_height_body / 2, event, label=tr.t("cards.push.force_pushed"),
			)


class CommitCardRenderer(CardRenderer):
	"""Unified dispatcher delegating single-commit and multi-commit pushes."""

	single_renderer_cls: type[CardRenderer] = SingleCommitCardRenderer
	multi_renderer_cls: type[CardRenderer] = MultiCommitCardRenderer

	def render(
		self,
		event: PushEvent,
		avatars: dict[str, cairo.ImageSurface | None],
		*,
		tail_rng: random.Random | None = None,
		lang: str = "en",
		show_diff: bool = False,
		diff_file_index: int = 0,
		min_size_mode: str = "auto",
	) -> bytes:
		cls = self.single_renderer_cls if len(event.commits) == 1 else self.multi_renderer_cls
		return cls().render(
			event,
			avatars,
			tail_rng=tail_rng,
			lang=lang,
			show_diff=show_diff,
			diff_file_index=diff_file_index,
			min_size_mode=min_size_mode,
		)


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
	return CommitCardRenderer().render(
		event,
		avatars,
		tail_rng=tail_rng,
		lang=lang,
		show_diff=show_diff,
		diff_file_index=diff_file_index,
		min_size_mode=min_size_mode,
	)

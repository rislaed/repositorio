"""Pull / merge request event card renderer."""

from __future__ import annotations
import random
from typing import Any

import cairo

from ..consts import MAX_COMMIT_DESC_LINES, MAX_TITLE_LINES
from ..events import PullRequestEvent
from ..i18n import Translator
from .base import CardContext, CardRenderer
from .components import (
	centered_baseline,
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
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_overflow
from .theme import (
	ACCENT_PR_CLOSED,
	ACCENT_PR_DRAFT,
	ACCENT_PR_MERGED,
	ACCENT_PR_OPEN,
	AVATAR_RENDER_SIZE,
	CARD_PADDING,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	FONT_SIZE_STAT,
	FONT_SIZE_TITLE,
	FOOTER_META_GAP,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	SECTION_GAP,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

ARROW_GAP = 28.0


class PullRequestCardRenderer(CardRenderer):
	"""Template-method renderer for pull / merge request cards."""

	def accent_color(self, event: PullRequestEvent, tr: Translator) -> tuple[float, float, float]:
		accent_map = {
			"opened": ACCENT_PR_OPEN,
			"merged": ACCENT_PR_MERGED,
			"closed": ACCENT_PR_CLOSED,
			"review_requested": ACCENT_PR_OPEN,
		}
		if event.draft and event.action == "opened":
			return ACCENT_PR_DRAFT
		return accent_map.get(event.action, ACCENT_PR_OPEN)

	def measure_body(
		self,
		event: PullRequestEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		max_single_pill = (content_w - ARROW_GAP) / 2
		_, ph, _ = measure_branch_pill(tmp_ctx, event.target_branch or "main", max_width=max_single_pill)
		if ph == 0:
			ph = 26.0
		state["pill_h"] = ph

		desc_line_h = LINE_HEIGHT_BODY - 2
		title_h = measure_card_title(event.title, content_w)
		desc_h = 0.0
		if event.description:
			desc_h, _, _ = measure_markdown_overflow(
				event.description, content_w, MAX_COMMIT_DESC_LINES,
				FONT_SIZE_SMALL, desc_line_h,
			)
		state["desc_line_h"] = desc_line_h
		state["desc_h"] = desc_h
		return ph + SECTION_GAP + title_h + (ELEMENT_GAP + desc_h if desc_h > 0 else 0.0)

	def measure_footer(
		self,
		event: PullRequestEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		return float(AVATAR_RENDER_SIZE + FOOTER_META_GAP + LINE_HEIGHT_BODY)

	def resolve_footer_height(self, card: CardContext) -> float:
		m = card.metrics
		ph = float(card.extra.get("pill_h") or 26.0)
		show_stats_row = True
		footer_rows_h = float(m.avatar_size) + m.footer_meta_gap + m.line_height_body
		min_need_with_branches = card.y_top + m.section_gap + ph + m.section_gap + LINE_HEIGHT_TITLE + m.section_gap + footer_rows_h + m.pad_y
		if min_need_with_branches > card.height:
			footer_rows_h = float(m.avatar_size)
			show_stats_row = False
		show_branch_row = (card.y_top + m.section_gap + ph + m.section_gap + LINE_HEIGHT_TITLE + m.section_gap + footer_rows_h + m.pad_y) <= card.height
		card.extra["show_stats_row"] = show_stats_row
		card.extra["show_branch_row"] = show_branch_row
		return footer_rows_h

	def draw_header(self, card: CardContext) -> float:
		event: PullRequestEvent = card.event
		ctx = card.ctx
		m = card.metrics
		y = m.pad_y
		pr_label = f"#{event.number}"
		set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE, bold=True)
		tw_pr, _ = measure_text(ctx, pr_label)
		_, pill_h_hdr, _ = measure_branch_pill(ctx, "main")
		draw_repo_header(ctx, y, event.repository, max_left_width=card.content_w - tw_pr - m.element_gap)

		set_font(ctx, FONT_FAMILY, FONT_SIZE_TITLE, bold=True)
		hdr_baseline = centered_baseline(ctx, y + pill_h_hdr / 2)
		draw_text_shadowed(ctx, card.right_edge - tw_pr, hdr_baseline, pr_label, card.accent)
		return m.header_h

	def draw_body(self, card: CardContext) -> None:
		event: PullRequestEvent = card.event
		ctx = card.ctx
		m = card.metrics
		y = card.y_top
		limit = card.y_bottom
		ph = float(card.extra.get("pill_h") or 26.0)

		if card.extra.get("show_branch_row"):
			y += m.section_gap
			src_est, _, _ = measure_branch_pill(ctx, event.source_branch)
			tgt_est, _, _ = measure_branch_pill(ctx, event.target_branch)
			avail_for_pills = card.content_w - ARROW_GAP
			if src_est + tgt_est <= avail_for_pills:
				src_max, tgt_max = src_est, tgt_est
			else:
				src_max = max(avail_for_pills * 0.55, avail_for_pills - min(tgt_est, avail_for_pills * 0.45))
				tgt_max = avail_for_pills - src_max

			src_w = draw_branch_pill(ctx, card.x_start, y, event.source_branch, max_width=src_max)
			tgt_x_start = card.x_start + src_w + ARROW_GAP
			draw_branch_pill(ctx, tgt_x_start, y, event.target_branch, max_width=tgt_max)
			draw_arrow_between_pills(
				ctx, card.x_start + src_w, y + ph / 2, tgt_x_start, crossed=(event.action == "closed"),
			)
			y += ph

		y += m.section_gap
		avail_title_h = max(float(LINE_HEIGHT_TITLE), limit - y)
		title_lines = 1 if avail_title_h < LINE_HEIGHT_TITLE * 2 else MAX_TITLE_LINES
		y += draw_card_title(ctx, card.x_start, y, event.title, card.content_w, max_lines=title_lines)

		desc_h = float(card.extra.get("desc_h") or 0.0)
		desc_line_h = float(card.extra.get("desc_line_h") or (LINE_HEIGHT_BODY - 2))
		if desc_h > 0:
			avail_desc_h = limit - (y + m.element_gap)
			fit_desc_lines = min(MAX_COMMIT_DESC_LINES, max(0, int(avail_desc_h // desc_line_h)))
			if fit_desc_lines > 0:
				y += m.element_gap
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				desc_ascent = ctx.font_extents()[0]
				draw_markdown_block(
					ctx, card.x_start, y + desc_ascent,
					event.description, card.content_w, fit_desc_lines,
					FONT_SIZE_SMALL, desc_line_h, TEXT_SECONDARY,
					fade_on_overflow=True,
				)

	def draw_footer(self, card: CardContext) -> None:
		event: PullRequestEvent = card.event
		ctx = card.ctx
		m = card.metrics
		tr = card.tr
		action = event.action
		y_footer = card.y_footer

		actor = event.merged_by if action == "merged" and event.merged_by else event.author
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

		max_name_w = max(60.0, card.content_w - m.avatar_size - m.element_gap - action_w - m.element_gap - reserved_right)
		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
		drawn_name_w = draw_text_ellipsis(ctx, name_x, row_baseline, actor.display_name, max_name_w, TEXT_PRIMARY)
		draw_text_shadowed(ctx, name_x + drawn_name_w + 8, row_baseline, action_label, card.accent)

		if action == "opened":
			merge_x = card.right_edge - merge_block_w
			draw_check_circle(ctx, merge_x + indicator_r, avatar_cy, indicator_r, event.mergeable)
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
			draw_text_shadowed(
				ctx, merge_x + indicator_r * 2 + 8, centered_baseline(ctx, avatar_cy),
				merge_label, TEXT_SECONDARY,
			)

		if card.extra.get("show_stats_row"):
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

			draw_text_shadowed(ctx, card.x_start, centered_baseline(ctx, stats_cy), summary_text, TEXT_SECONDARY)

			if event.additions > 0 or event.deletions > 0:
				set_font(ctx, FONT_FAMILY, FONT_SIZE_STAT)
				stat_w = measure_stat_badges(ctx, additions=event.additions, deletions=event.deletions)
				draw_stat_badges(
					ctx, card.right_edge - stat_w, centered_baseline(ctx, stats_cy),
					additions=event.additions, deletions=event.deletions,
				)


def render_pull_request_card(
	event: PullRequestEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a pull-request event card and return PNG bytes."""
	return PullRequestCardRenderer().render(
		event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode,
	)

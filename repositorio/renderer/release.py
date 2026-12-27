"""Release event card renderer."""

from __future__ import annotations
import random
from typing import Any

import cairo

from ..consts import MAX_TITLE_LINES
from ..events import ReleaseEvent
from ..i18n import Translator
from .base import CardContext, CardRenderer
from .components import (
	centered_baseline,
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
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_block
from .theme import (
	ACCENT_PRERELEASE,
	ACCENT_RELEASE,
	AVATAR_RENDER_SIZE,
	CARD_PADDING,
	ELEMENT_GAP,
	FONT_FAMILY,
	FONT_SIZE_BODY,
	FONT_SIZE_SMALL,
	FOOTER_META_GAP,
	LINE_HEIGHT_BODY,
	LINE_HEIGHT_TITLE,
	SECTION_GAP,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

MAX_BODY_LINES = 2


class ReleaseCardRenderer(CardRenderer):
	"""Template-method renderer for release and tag cards."""

	def accent_color(self, event: ReleaseEvent, tr: Translator) -> tuple[float, float, float]:
		return ACCENT_PRERELEASE if event.prerelease else ACCENT_RELEASE

	def measure_body(
		self,
		event: ReleaseEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		_, pill_h_hdr, _ = measure_branch_pill(tmp_ctx, "main")
		state["pill_h_hdr"] = pill_h_hdr

		release_title = event.name or event.tag
		state["release_title"] = release_title
		total = 0.0
		if release_title:
			total += measure_card_title(release_title, content_w)
		if event.body:
			body_h, _ = measure_markdown_block(
				event.body, content_w, MAX_BODY_LINES,
				FONT_SIZE_BODY, LINE_HEIGHT_BODY,
			)
			total += (SECTION_GAP if total > 0 else 0.0) + body_h
		return total

	def measure_footer(
		self,
		event: ReleaseEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		pill_h_hdr = float(state.get("pill_h_hdr") or 26.0)
		has_meta_line = bool(event.commit_sha or event.branch)
		meta_row_h = max(float(LINE_HEIGHT_BODY), pill_h_hdr) if event.branch else float(LINE_HEIGHT_BODY)
		state["has_meta_line"] = has_meta_line
		state["meta_row_h"] = meta_row_h
		return AVATAR_RENDER_SIZE + (FOOTER_META_GAP + meta_row_h if has_meta_line else 0.0)

	def resolve_footer_height(self, card: CardContext) -> float:
		m = card.metrics
		has_meta = bool(card.extra.get("has_meta_line"))
		meta_row_h = float(card.extra.get("meta_row_h") or LINE_HEIGHT_BODY)
		release_title = str(card.extra.get("release_title") or "")
		y = card.y_top
		cur_footer_h = m.avatar_size + (m.footer_meta_gap + meta_row_h if has_meta else 0.0)
		avail_content_h = card.height - m.pad_y - cur_footer_h - m.section_gap - y - (m.section_gap if release_title else 0.0)
		show_meta = has_meta
		if release_title and avail_content_h < LINE_HEIGHT_TITLE and show_meta:
			show_meta = False
			cur_footer_h = float(m.avatar_size)
		card.extra["show_meta_line"] = show_meta
		return cur_footer_h

	def draw_header(self, card: CardContext) -> float:
		event: ReleaseEvent = card.event
		ctx = card.ctx
		y = card.metrics.pad_y
		pill_h_hdr = float(card.extra.get("pill_h_hdr") or 26.0)
		if event.tag:
			tag_w, _, _ = measure_tag_pill(ctx, event.tag, max_width=card.content_w * 0.45)
			draw_repo_header(ctx, y, event.repository, max_left_width=card.content_w - tag_w - card.metrics.element_gap)
			draw_tag_pill(ctx, card.width - CARD_PADDING - tag_w, y, event.tag, max_width=card.content_w * 0.45)
		else:
			draw_repo_header(ctx, y, event.repository, max_left_width=card.content_w - 24)
			draw_tag_icon(ctx, card.width - CARD_PADDING - 8, y + pill_h_hdr / 2, 15, ACCENT_RELEASE)
		return card.metrics.header_h

	def draw_body(self, card: CardContext) -> None:
		event: ReleaseEvent = card.event
		ctx = card.ctx
		m = card.metrics
		y = card.y_top
		limit = card.y_bottom
		release_title = str(card.extra.get("release_title") or "")

		if release_title:
			y += m.section_gap
			title_lines = 1 if (limit - y) < LINE_HEIGHT_TITLE * 2 else MAX_TITLE_LINES
			y += draw_card_title(ctx, card.x_start, y, release_title, card.content_w, max_lines=title_lines)

		if event.body:
			avail_body_h = limit - (y + m.section_gap)
			fit_body_lines = min(MAX_BODY_LINES, max(0, int(avail_body_h // m.line_height_body)))
			if fit_body_lines > 0:
				y += m.section_gap
				set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
				ascent = ctx.font_extents()[0]
				draw_markdown_block(
					ctx, card.x_start, y + ascent,
					event.body, card.content_w, fit_body_lines,
					FONT_SIZE_BODY, m.line_height_body, TEXT_SECONDARY,
					fade_on_overflow=(fit_body_lines < MAX_BODY_LINES),
				)

	def draw_footer(self, card: CardContext) -> None:
		event: ReleaseEvent = card.event
		ctx = card.ctx
		m = card.metrics
		tr = card.tr
		author_y = card.y_footer
		avatar_r = m.avatar_size / 2
		author_cy = author_y + avatar_r
		draw_avatar(
			ctx, card.x_start + avatar_r, author_cy, avatar_r,
			surface=card.avatars.get(event.author.username),
			fallback_letter=event.author.display_name[:1].upper() if event.author.display_name else "?",
		)

		set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY, bold=True)
		name_baseline = centered_baseline(ctx, author_cy)
		released_label = tr.t("cards.release.prerelease" if event.prerelease else "cards.release.released")
		released_w, _ = measure_text(ctx, released_label)
		name_x = card.x_start + m.avatar_size + m.element_gap
		max_name_w = max(60.0, card.content_w - m.avatar_size - m.element_gap - released_w - 8)
		drawn_name_w = draw_text_ellipsis(
			ctx, name_x, name_baseline, event.author.display_name, max_name_w, TEXT_PRIMARY,
		)
		draw_text_shadowed(ctx, name_x + drawn_name_w + 8, name_baseline, released_label, card.accent)

		if card.extra.get("show_meta_line"):
			meta_row_h = float(card.extra.get("meta_row_h") or LINE_HEIGHT_BODY)
			meta_y = author_y + m.avatar_size + m.footer_meta_gap
			meta_cy = meta_y + meta_row_h / 2
			cx = card.x_start
			if event.commit_sha:
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				sha_baseline = centered_baseline(ctx, meta_cy)
				cx += draw_sha(ctx, cx, sha_baseline, event.commit_sha) + ELEMENT_GAP
			if event.branch:
				_, branch_pill_h, _ = measure_branch_pill(ctx, event.branch)
				draw_branch_pill(
					ctx, cx, meta_cy - branch_pill_h / 2,
					event.branch, max_width=card.width - CARD_PADDING - cx,
				)


def render_release_card(
	event: ReleaseEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	min_size_mode: str = "auto",
) -> bytes:
	"""Render a release-event card and return PNG bytes."""
	return ReleaseCardRenderer().render(
		event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode,
	)

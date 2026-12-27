"""Reusable generic card renderer for `NoticeEvent` and custom extensions."""

from __future__ import annotations
import math
import random
from typing import Any

import cairo

from ..consts import MAX_TITLE_LINES
from ..events import NoticeEvent, NoticeTarget
from ..i18n import Translator
from .base import CardContext, CardRenderer
from .components import (
	BRANCH_ICON_SIZE,
	centered_baseline,
	draw_avatar,
	draw_card_title,
	draw_check_circle,
	draw_icon_pill,
	draw_reply_arrow,
	draw_repo_header,
	draw_rounded_rect_path,
	draw_text_ellipsis,
	draw_text_shadowed,
	measure_card_title,
	measure_icon_pill,
	measure_text,
	set_font,
)
from .markdown import draw_markdown_block, measure_markdown_overflow
from .svg_icons import draw_svg_icon, has_svg_icon
from .theme import (
	ACCENT_COMMENT,
	AVATAR_RENDER_SIZE,
	BRANCH_PILL_BG,
	BRANCH_PILL_BORDER,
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
	TEXT_SECONDARY,
)

MAX_NOTICE_BODY_LINES = 8
MAX_NOTICE_NOTE_LINES = 3
NOTE_INDENT = 12
BADGE_GAP = 8.0
BADGE_ROW_GAP = 6.0
TARGET_INDENT = 12.0
TARGET_ICON_SIZE = 34.0
TARGET_ARROW_SIZE = 13.0
TARGET_ARROW_GAP = 4.0
TARGET_BLOCK_H = TARGET_ICON_SIZE + TARGET_ARROW_GAP + TARGET_ARROW_SIZE


def _unpack_badge(badge: str | tuple[str, str, tuple[float, float, float]]) -> tuple[str, str | None, tuple[float, float, float] | None]:
	if isinstance(badge, tuple):
		text, icon_name, icon_color = badge
		return str(text), (str(icon_name) if icon_name else None), icon_color
	return str(badge), None, None


def _layout_badge_rows(
	ctx: cairo.Context,
	badges: list[str | tuple[str, str, tuple[float, float, float]]],
	mono_ref: str,
	max_width: float,
) -> tuple[list[list[tuple[str, str | None, tuple[float, float, float] | None, bool, float]]], tuple[int, float] | None, float]:
	"""Wrap pill badges and optional inline `mono_ref` cleanly across rows."""
	_, badge_h, _ = measure_icon_pill(ctx, "x", has_icon=False)
	rows: list[list[tuple[str, str | None, tuple[float, float, float] | None, bool, float]]] = []
	cur_row: list[tuple[str, str | None, tuple[float, float, float] | None, bool, float]] = []
	cx = 0.0

	for badge in badges:
		b_text, icon_name, icon_color = _unpack_badge(badge)
		if not b_text:
			continue
		has_icon = has_svg_icon(icon_name)
		pw, _, _ = measure_icon_pill(ctx, b_text, has_icon=has_icon, max_width=max_width)
		if cur_row and cx + pw > max_width:
			rows.append(cur_row)
			cur_row = []
			cx = 0.0
		cur_row.append((b_text, icon_name, icon_color, has_icon, pw))
		cx += pw + BADGE_GAP

	if cur_row:
		rows.append(cur_row)

	ref_pos: tuple[int, float] | None = None
	if mono_ref:
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
		mw, _ = measure_text(ctx, mono_ref)
		if rows:
			last_x = sum(item[4] + BADGE_GAP for item in rows[-1])
			if last_x + mw <= max_width:
				ref_pos = (len(rows) - 1, last_x)
			else:
				rows.append([])
				ref_pos = (len(rows) - 1, 0.0)
		else:
			rows.append([])
			ref_pos = (0, 0.0)

	return rows, ref_pos, float(badge_h)


def _draw_target_block(
	card: CardContext,
	target: NoticeTarget,
	y: float,
) -> float:
	ctx = card.ctx
	quote_top = y
	tx = card.x_start + TARGET_INDENT
	icon_size = TARGET_ICON_SIZE
	icon_r = icon_size / 2
	av_key = target.avatar_key or f"target:{target.label.lower()}"
	surface = card.avatars.get(av_key) if target.avatar_url else None

	if surface is not None:
		if target.avatar_circle:
			draw_avatar(ctx, tx + icon_r, y + icon_r, icon_r, surface=surface, fallback_letter="?")
		else:
			ctx.save()
			draw_rounded_rect_path(ctx, tx, y, icon_size, icon_size, 6.0)
			ctx.clip()
			img_w = max(1, surface.get_width())
			img_h = max(1, surface.get_height())
			scale = max(icon_size / img_w, icon_size / img_h)
			ctx.translate(tx + icon_size / 2 - img_w * scale / 2, y + icon_size / 2 - img_h * scale / 2)
			ctx.scale(scale, scale)
			ctx.set_source_surface(surface, 0, 0)
			ctx.paint()
			ctx.restore()
			draw_rounded_rect_path(ctx, tx + 0.5, y + 0.5, icon_size - 1, icon_size - 1, 6.0)
			ctx.set_source_rgba(1, 1, 1, 0.14)
			ctx.set_line_width(1)
			ctx.stroke()
	else:
		ctx.new_path()
		if target.avatar_circle:
			ctx.arc(tx + icon_r, y + icon_r, icon_r, 0, 2 * math.pi)
		else:
			draw_rounded_rect_path(ctx, tx, y, icon_size, icon_size, 6.0)
		ctx.set_source_rgba(*BRANCH_PILL_BG)
		ctx.fill_preserve()
		ctx.set_source_rgba(*BRANCH_PILL_BORDER)
		ctx.set_line_width(1)
		ctx.stroke()

		if target.icon_name and has_svg_icon(target.icon_name):
			svg_size = 18.0
			draw_svg_icon(
				ctx, target.icon_name,
				tx + (icon_size - svg_size) / 2,
				y + (icon_size - svg_size) / 2,
				svg_size,
				target.icon_color or TEXT_PRIMARY,
			)
		elif target.label:
			set_font(ctx, FONT_FAMILY, icon_size * 0.48, bold=True)
			letter = target.label[:1].upper()
			ext = ctx.text_extents(letter)
			ctx.set_source_rgb(*TEXT_PRIMARY)
			ctx.move_to(
				tx + icon_r - ext.width / 2 - ext.x_bearing,
				y + icon_r - ext.height / 2 - ext.y_bearing,
			)
			ctx.show_text(letter)

	text_x = tx + icon_size + ELEMENT_GAP
	max_text_w = max(40.0, card.right_edge - text_x)

	if target.sublabel:
		ref_w = 0.0
		if target.ref:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL - 1)
			ref_w, _ = measure_text(ctx, target.ref)
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
		max_label_w = max(40.0, max_text_w - (ref_w + 8 if ref_w else 0.0))
		top_base = centered_baseline(ctx, y + icon_size * 0.30)
		drawn_lw = draw_text_ellipsis(ctx, text_x, top_base, target.label, max_label_w, TEXT_PRIMARY)
		if target.ref and drawn_lw + 8 + ref_w <= max_text_w:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL - 1)
			draw_text_shadowed(ctx, text_x + drawn_lw + 8, top_base, target.ref, TEXT_SECONDARY)

		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL - 1)
		sub_base = centered_baseline(ctx, y + icon_size * 0.74)
		draw_text_ellipsis(ctx, text_x, sub_base, target.sublabel, max_text_w, TEXT_MUTED)
	else:
		ref_w = 0.0
		if target.ref:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL - 1)
			ref_w, _ = measure_text(ctx, target.ref)
		set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
		max_label_w = max(40.0, max_text_w - (ref_w + 8 if ref_w else 0.0))
		mid_base = centered_baseline(ctx, y + icon_r)
		drawn_lw = draw_text_ellipsis(ctx, text_x, mid_base, target.label, max_label_w, TEXT_PRIMARY)
		if target.ref and drawn_lw + 8 + ref_w <= max_text_w:
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL - 1)
			draw_text_shadowed(ctx, text_x + drawn_lw + 8, mid_base, target.ref, TEXT_SECONDARY)

	ctx.rectangle(card.x_start + 2, quote_top + 2, 2.5, max(10.0, icon_size - 4))
	ctx.set_source_rgb(*REPLY_BAR_COLOR)
	ctx.fill()

	arrow_y = y + icon_size + TARGET_ARROW_GAP
	draw_reply_arrow(ctx, card.x_start + 3, arrow_y, TARGET_ARROW_SIZE, TEXT_PRIMARY)
	return TARGET_BLOCK_H


class NoticeCardRenderer(CardRenderer):
	"""Clean dark card layout matching native branch/tag pill and comment-reply styling."""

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

		if event.badges or event.mono_ref:
			rows, ref_pos, badge_h = _layout_badge_rows(tmp_ctx, event.badges, event.mono_ref, content_w)
			state["badge_rows"] = rows
			state["badge_ref_pos"] = ref_pos
			state["badge_h"] = badge_h
			badges_total_h = len(rows) * badge_h + max(0, len(rows) - 1) * BADGE_ROW_GAP
			total += (ELEMENT_GAP if total > 0 else 0.0) + badges_total_h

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

		if event.target is not None:
			total += (SECTION_GAP if total > 0 else 0.0) + TARGET_BLOCK_H

		return total

	def measure_footer(
		self,
		event: NoticeEvent,
		tr: Translator,
		tmp_ctx: cairo.Context,
		content_w: float,
		state: dict[str, Any],
	) -> float:
		if event.author is None and not event.action_label and event.status is None:
			return 0.0
		return float(AVATAR_RENDER_SIZE if event.author is not None else LINE_HEIGHT_BODY)

	def resolve_footer_height(self, card: CardContext) -> float:
		event: NoticeEvent = card.event
		if event.author is None and not event.action_label and event.status is None:
			return 0.0
		return float(card.metrics.avatar_size if event.author is not None else card.metrics.line_height_body)

	def draw_header(self, card: CardContext) -> float:
		event: NoticeEvent = card.event
		ctx = card.ctx
		y = card.metrics.pad_y
		pills: list[tuple[str, str | None, tuple[float, float, float] | None, bool, float, float]] = []
		header_gap = 6.0
		max_tag_w = card.content_w * 0.58

		if event.header_tag:
			icon_name, icon_color = event.header_icon if event.header_icon else (None, card.accent)
			has_icon = has_svg_icon(icon_name)
			pw, _, _ = measure_icon_pill(ctx, event.header_tag, has_icon=has_icon, max_width=max_tag_w)
			pills.append((event.header_tag, icon_name, icon_color, has_icon, pw, max_tag_w))

		for extra in event.header_extra_tags:
			e_text, e_icon, e_color = _unpack_badge(extra)
			if not e_text:
				continue
			has_icon = has_svg_icon(e_icon)
			cap_w = card.content_w * 0.40
			pw, _, _ = measure_icon_pill(ctx, e_text, has_icon=has_icon, max_width=cap_w)
			pills.append((e_text, e_icon, e_color, has_icon, pw, cap_w))

		if pills:
			total_w = sum(p[4] for p in pills) + header_gap * (len(pills) - 1)
			draw_repo_header(
				ctx, y, event.source,
				max_left_width=max(40.0, card.content_w - total_w - card.metrics.element_gap),
			)
			px = card.right_edge - total_w
			for p_text, p_icon, p_color, has_icon, pw, cap_w in pills:
				icon_drawer = (
					(lambda ix, iy, _n=p_icon, _c=(p_color or card.accent): draw_svg_icon(ctx, _n, ix, iy, BRANCH_ICON_SIZE, _c))
					if has_icon and p_icon
					else None
				)
				draw_icon_pill(ctx, px, y, p_text, icon_drawer=icon_drawer, max_width=cap_w)
				px += pw + header_gap
		else:
			draw_repo_header(ctx, y, event.source)
		return card.metrics.header_h

	def draw_body(self, card: CardContext) -> None:
		event: NoticeEvent = card.event
		ctx = card.ctx
		m = card.metrics
		y = card.y_top + m.section_gap
		limit = card.y_bottom
		reserve_target = (TARGET_BLOCK_H + m.section_gap) if event.target is not None else 0.0
		body_limit = max(y, limit - reserve_target) if event.target is not None else limit

		if event.title and y + LINE_HEIGHT_TITLE <= body_limit + 2:
			avail = max(float(LINE_HEIGHT_TITLE), body_limit - y)
			max_lines = 1 if avail < LINE_HEIGHT_TITLE * 2 else MAX_TITLE_LINES
			y += draw_card_title(ctx, card.x_start, y, event.title, card.content_w, max_lines=max_lines)

		if event.badges or event.mono_ref:
			rows, ref_pos, badge_h = _layout_badge_rows(ctx, event.badges, event.mono_ref, card.content_w)
			first_row = True
			for row_idx, row in enumerate(rows):
				row_gap = (m.element_gap if y > card.y_top + m.section_gap else 0.0) if first_row else BADGE_ROW_GAP
				if y + row_gap + badge_h > body_limit:
					break
				y += row_gap
				first_row = False
				cx = card.x_start
				for b_text, icon_name, icon_color, has_icon, _pw in row:
					icon_drawer = (
						(lambda ix, iy, _n=icon_name, _c=(icon_color or card.accent): draw_svg_icon(ctx, _n, ix, iy, BRANCH_ICON_SIZE, _c))
						if has_icon and icon_name
						else None
					)
					drawn_w = draw_icon_pill(ctx, cx, y, b_text, icon_drawer=icon_drawer, max_width=card.content_w)
					cx += drawn_w + BADGE_GAP
				if ref_pos is not None and ref_pos[0] == row_idx and event.mono_ref:
					set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
					ref_baseline = centered_baseline(ctx, y + badge_h / 2)
					draw_text_shadowed(ctx, card.x_start + ref_pos[1], ref_baseline, event.mono_ref, TEXT_SECONDARY)
				y += badge_h

		if event.body:
			gap = m.section_gap if y > card.y_top + m.section_gap else 0.0
			avail = body_limit - (y + gap)
			fit_lines = min(MAX_NOTICE_BODY_LINES, max(0, int(avail // m.line_height_body)))
			if fit_lines > 0:
				y += gap
				set_font(ctx, FONT_FAMILY, FONT_SIZE_BODY)
				ascent = ctx.font_extents()[0]
				body_color = TEXT_PRIMARY if (event.target is not None and not event.title) else TEXT_SECONDARY
				y += draw_markdown_block(
					ctx, card.x_start, y + ascent,
					event.body, card.content_w, fit_lines,
					FONT_SIZE_BODY, m.line_height_body, body_color,
					fade_on_overflow=True,
				)

		if event.meta_lines:
			line_h = max(16, m.line_height_body - 2)
			for idx, (label, value) in enumerate(event.meta_lines):
				gap = (m.element_gap if y > card.y_top + m.section_gap else 0.0) if idx == 0 else 2
				if y + gap + line_h > body_limit:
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
			gap = m.element_gap if y > card.y_top + m.section_gap else 0.0
			avail = body_limit - (y + gap)
			fit_note = min(MAX_NOTICE_NOTE_LINES, max(0, int(avail // note_line_h)))
			if fit_note > 0:
				y += gap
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
				y += drawn_h

		if event.target is not None:
			gap = m.section_gap if y > card.y_top + m.section_gap else 0.0
			if y + gap + TARGET_BLOCK_H <= limit + 2:
				y += gap
				_draw_target_block(card, event.target, y)

	def draw_footer(self, card: CardContext) -> None:
		event: NoticeEvent = card.event
		ctx = card.ctx
		m = card.metrics
		author = event.author

		indicator_r = 9.0
		status_svg_size = 16.0
		status_mode = ""  # "circle" | "icon"
		status_state: bool | None = None
		status_icon_name = ""
		status_icon_color: tuple[float, float, float] = TEXT_MUTED
		status_label = ""
		status_block_w = 0.0
		if event.status is not None:
			if len(event.status) == 3:
				status_mode = "icon"
				status_icon_name, status_icon_color, status_label = event.status
				icon_w = status_svg_size if has_svg_icon(status_icon_name) else 0.0
			else:
				status_mode = "circle"
				status_state, status_label = event.status
				icon_w = indicator_r * 2
			if status_label:
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				stw, _ = measure_text(ctx, status_label)
				status_block_w = (icon_w + 8 if icon_w > 0 else 0.0) + stw
			else:
				status_block_w = icon_w
		reserved_right = (status_block_w + m.element_gap) if status_block_w > 0 else 0.0

		if author is None:
			cy = card.y_footer + m.line_height_body / 2
			set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL, bold=True)
			draw_text_ellipsis(
				ctx, card.x_start, centered_baseline(ctx, cy),
				event.action_label, max(40.0, card.content_w - reserved_right), card.accent,
			)
		else:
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
			max_name_w = max(
				60.0,
				card.content_w - m.avatar_size - m.element_gap - (action_w + 8 if action_w else 0) - reserved_right,
			)
			drawn_w = draw_text_ellipsis(ctx, name_x, baseline, author.display_name, max_name_w, TEXT_PRIMARY)
			if event.action_label:
				draw_text_shadowed(ctx, name_x + drawn_w + 8, baseline, event.action_label, card.accent)

		if event.status is not None:
			sx = card.right_edge - status_block_w
			if status_mode == "icon":
				if status_icon_name and has_svg_icon(status_icon_name):
					draw_svg_icon(
						ctx, status_icon_name, sx, cy - status_svg_size / 2,
						status_svg_size, status_icon_color,
					)
					sx += status_svg_size + 8
			else:
				draw_check_circle(ctx, sx + indicator_r, cy, indicator_r, status_state)
				sx += indicator_r * 2 + 8
			if status_label:
				set_font(ctx, FONT_FAMILY, FONT_SIZE_SMALL)
				draw_text_shadowed(
					ctx, sx, centered_baseline(ctx, cy),
					status_label, TEXT_SECONDARY,
				)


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

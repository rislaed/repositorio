"""Inline Markdown parser and Cairo renderer (no italics; supports bold, code, links, strike, lists)."""

from __future__ import annotations
import re
from dataclasses import dataclass

import cairo

from .theme import (
	CODE_INLINE_BG,
	CODE_INLINE_BORDER,
	CODE_INLINE_TEXT,
	FONT_FAMILY,
	FONT_FAMILY_MONO,
	TEXT_LINK,
	TEXT_SHADOW,
)

# Inline token regex: inline code | bold (** or __) | strike (~~) | markdown link | non-word-internal *em* / _em_
_INLINE_RE = re.compile(
	r"`([^`\n]+)`"
	r"|\*\*(.+?)\*\*"
	r"|__(.+?)__"
	r"|~~(.+?)~~"
	r"|\[([^\[\]\n]+)\]\((https?://[^\s)]+)\)"
	r"|\*([^*\n]+)\*"
	r"|(?<!\w)_([^_\n]+)_(?!\w)"
)

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.*)$")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+(.*)$")
_QUOTE_RE = re.compile(r"^\s*>\s?(.*)$")


@dataclass(slots=True)
class _Span:
	text: str
	bold: bool = False
	code: bool = False
	strike: bool = False
	link: bool = False


@dataclass(slots=True)
class _WordUnit:
	"""A single wrappable word or inline token run."""
	text: str
	bold: bool
	code: bool
	strike: bool
	link: bool


def _parse_inline(text: str, *, force_bold: bool = False) -> list[_Span]:
	spans: list[_Span] = []
	pos = 0
	for m in _INLINE_RE.finditer(text):
		if m.start() > pos:
			spans.append(_Span(text[pos:m.start()], bold=force_bold))

		if m.group(1) is not None:
			spans.append(_Span(m.group(1), bold=force_bold, code=True))
		elif m.group(2) is not None:
			spans.append(_Span(m.group(2), bold=True))
		elif m.group(3) is not None:
			spans.append(_Span(m.group(3), bold=True))
		elif m.group(4) is not None:
			spans.append(_Span(m.group(4), bold=force_bold, strike=True))
		elif m.group(5) is not None:
			spans.append(_Span(m.group(5), bold=force_bold, link=True))
		elif m.group(6) is not None:
			spans.append(_Span(m.group(6), bold=force_bold))
		elif m.group(7) is not None:
			spans.append(_Span(m.group(7), bold=force_bold))

		pos = m.end()

	if pos < len(text):
		spans.append(_Span(text[pos:], bold=force_bold))
	return spans


def _preprocess_lines(text: str) -> list[list[_Span]]:
	"""Convert raw Markdown text into logical lines of styled spans."""
	result: list[list[_Span]] = []
	in_fence = False

	for raw_line in text.splitlines():
		stripped = raw_line.strip()
		if stripped.startswith("```"):
			in_fence = not in_fence
			continue

		if in_fence:
			if stripped:
				result.append([_Span(raw_line.rstrip(), code=True)])
			continue

		if not stripped:
			continue

		heading_m = _HEADING_RE.match(raw_line)
		if heading_m:
			result.append(_parse_inline(heading_m.group(1).strip(), force_bold=True))
			continue

		bullet_m = _BULLET_RE.match(raw_line)
		if bullet_m:
			result.append(_parse_inline(f"• {bullet_m.group(1).strip()}"))
			continue

		quote_m = _QUOTE_RE.match(raw_line)
		if quote_m:
			result.append(_parse_inline(f"│ {quote_m.group(1).strip()}"))
			continue

		result.append(_parse_inline(stripped))

	return result


def _select_span_font(ctx: cairo.Context, size: float, bold: bool, code: bool) -> None:
	family = FONT_FAMILY_MONO if code else FONT_FAMILY
	font_size = max(10.0, size - 1.0) if code else size
	weight = cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL
	ctx.select_font_face(family, cairo.FONT_SLANT_NORMAL, weight)
	ctx.set_font_size(font_size)


def _measure_unit(ctx: cairo.Context, unit: _WordUnit, font_size: float) -> float:
	_select_span_font(ctx, font_size, unit.bold, unit.code)
	adv = ctx.text_extents(unit.text).x_advance
	if unit.code:
		adv += 8.0  # 4px horizontal padding on each side of inline code pill
	return adv


def _spans_to_units(spans: list[_Span]) -> list[_WordUnit]:
	"""Split spans into space-separated units while preserving inline-code tokens whole."""
	units: list[_WordUnit] = []
	for span in spans:
		if span.code:
			units.append(_WordUnit(span.text, span.bold, True, span.strike, span.link))
			continue
		# Split on spaces, preserving whitespace info as separate space tokens
		parts = re.split(r"(\s+)", span.text)
		for part in parts:
			if not part:
				continue
			if part.isspace():
				if units and units[-1].text != " ":
					units.append(_WordUnit(" ", False, False, False, False))
			else:
				units.append(_WordUnit(part, span.bold, False, span.strike, span.link))
	return units


def _split_oversized_unit(
	ctx: cairo.Context,
	unit: _WordUnit,
	max_width: float,
	font_size: float,
) -> list[_WordUnit]:
	chunks: list[_WordUnit] = []
	rem = unit.text
	while rem:
		probe = _WordUnit(rem, unit.bold, unit.code, unit.strike, unit.link)
		if _measure_unit(ctx, probe, font_size) <= max_width or len(rem) == 1:
			chunks.append(probe)
			break
		low, high, fit = 1, len(rem), 1
		while low <= high:
			mid = (low + high) // 2
			cand = _WordUnit(rem[:mid], unit.bold, unit.code, unit.strike, unit.link)
			if _measure_unit(ctx, cand, font_size) <= max_width:
				fit = mid
				low = mid + 1
			else:
				high = mid - 1
		chunks.append(_WordUnit(rem[:fit], unit.bold, unit.code, unit.strike, unit.link))
		rem = rem[fit:]
	return chunks


def _layout_markdown_lines(
	ctx: cairo.Context,
	text: str,
	max_width: float,
	max_lines: int,
	font_size: float,
	default_bold: bool = False,
	ellipsis_on_truncate: bool = True,
) -> list[list[_WordUnit]]:
	"""Wrap Markdown text into styled lines, truncating cleanly with '…' at *max_lines*."""
	if not text or max_lines <= 0 or max_width <= 0:
		return []

	logical_lines = _preprocess_lines(text)
	if not logical_lines:
		return []

	output_lines: list[list[_WordUnit]] = []
	truncated = False

	for line_idx, spans in enumerate(logical_lines):
		if default_bold:
			spans = [_Span(s.text, bold=True, code=s.code, strike=s.strike, link=s.link) for s in spans]

		units = _spans_to_units(spans)
		if not units:
			continue

		current_line: list[_WordUnit] = []
		current_w = 0.0

		for raw_unit in units:
			if raw_unit.text == " ":
				if not current_line:
					continue
				space_w = _measure_unit(ctx, raw_unit, font_size)
				current_line.append(raw_unit)
				current_w += space_w
				continue

			uw = _measure_unit(ctx, raw_unit, font_size)
			subunits = [raw_unit] if uw <= max_width else _split_oversized_unit(ctx, raw_unit, max_width, font_size)

			for sub in subunits:
				sw = _measure_unit(ctx, sub, font_size)
				# Strip trailing space if wrapping to a new line
				if current_line and current_w + sw > max_width:
					while current_line and current_line[-1].text == " ":
						current_line.pop()
					output_lines.append(current_line)
					if len(output_lines) == max_lines:
						truncated = True
						break
					current_line = [sub]
					current_w = sw
				else:
					current_line.append(sub)
					current_w += sw

			if truncated:
				break

		if truncated:
			break

		while current_line and current_line[-1].text == " ":
			current_line.pop()
		if current_line:
			output_lines.append(current_line)
			if len(output_lines) == max_lines:
				if line_idx < len(logical_lines) - 1:
					truncated = True
				break

	if truncated and output_lines and ellipsis_on_truncate:
		last = output_lines[-1]
		ellipsis_unit = _WordUnit("…", default_bold, False, False, False)
		ew = _measure_unit(ctx, ellipsis_unit, font_size)

		total_w = sum(_measure_unit(ctx, u, font_size) for u in last)
		while last and total_w + ew > max_width:
			popped = last.pop()
			popped_w = _measure_unit(ctx, popped, font_size)
			total_w -= popped_w
			if popped.text != " " and len(popped.text) > 1:
				# Trim characters from the last non-space unit to keep partial word + ellipsis
				trimmed = popped.text[:-1]
				while trimmed:
					cand = _WordUnit(trimmed, popped.bold, popped.code, popped.strike, popped.link)
					cw = _measure_unit(ctx, cand, font_size)
					if total_w + cw + ew <= max_width:
						last.append(cand)
						total_w += cw
						break
					trimmed = trimmed[:-1]
				break
		while last and last[-1].text == " ":
			last.pop()
		last.append(ellipsis_unit)

	return output_lines


def _make_measure_context() -> cairo.Context:
	tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
	ctx = cairo.Context(tmp)
	opts = cairo.FontOptions()
	opts.set_antialias(cairo.ANTIALIAS_GRAY)
	opts.set_hint_style(cairo.HINT_STYLE_SLIGHT)
	opts.set_hint_metrics(cairo.HINT_METRICS_OFF)
	ctx.set_font_options(opts)
	return ctx


def measure_markdown_block(
	text: str,
	max_width: float,
	max_lines: int,
	font_size: float,
	line_height: float,
	bold: bool = False,
) -> tuple[float, int]:
	"""Measure a Markdown text block without drawing. Returns ``(height, line_count)``."""
	ctx = _make_measure_context()
	lines = _layout_markdown_lines(ctx, text, max_width, max_lines, font_size, default_bold=bold)
	count = len(lines)
	return count * line_height, count


def measure_markdown_overflow(
	text: str,
	max_width: float,
	max_lines: int,
	font_size: float,
	line_height: float,
	bold: bool = False,
) -> tuple[float, int, bool]:
	"""Measure Markdown height/count and whether content overflows *max_lines*."""
	ctx = _make_measure_context()
	lines = _layout_markdown_lines(
		ctx, text, max_width, max_lines + 1, font_size,
		default_bold=bold, ellipsis_on_truncate=False,
	)
	overflow = len(lines) > max_lines
	count = min(len(lines), max_lines)
	return count * line_height, count, overflow


def _draw_markdown_line(
	ctx: cairo.Context,
	x: float,
	cy: float,
	line: list[_WordUnit],
	font_size: float,
	color: tuple[float, float, float],
) -> None:
	sr, sg, sb, sa = TEXT_SHADOW
	cx = x
	for unit in line:
		_select_span_font(ctx, font_size, unit.bold, unit.code)
		text_w = ctx.text_extents(unit.text).x_advance
		ascent, descent, _, _, _ = ctx.font_extents()

		if unit.code:
			pill_w = text_w + 8.0
			pill_h = ascent + descent + 2.0
			pill_y = cy - ascent - 1.0
			r = 4.0
			ctx.new_sub_path()
			ctx.arc(cx + pill_w - r, pill_y + r, r, -1.570796, 0)
			ctx.arc(cx + pill_w - r, pill_y + pill_h - r, r, 0, 1.570796)
			ctx.arc(cx + r, pill_y + pill_h - r, r, 1.570796, 3.141593)
			ctx.arc(cx + r, pill_y + r, r, 3.141593, 4.712389)
			ctx.close_path()

			br, bg, bb, ba = CODE_INLINE_BG
			ctx.set_source_rgba(br, bg, bb, ba)
			ctx.fill_preserve()
			cr, cg, cb, ca = CODE_INLINE_BORDER
			ctx.set_source_rgba(cr, cg, cb, ca)
			ctx.set_line_width(1)
			ctx.stroke()

			ctx.set_source_rgb(*CODE_INLINE_TEXT)
			ctx.move_to(cx + 4.0, cy)
			ctx.show_text(unit.text)
			cx += pill_w
		else:
			unit_color = TEXT_LINK if unit.link else color
			if unit.text != " ":
				ctx.set_source_rgba(sr, sg, sb, sa)
				ctx.move_to(cx + 1, cy + 1)
				ctx.show_text(unit.text)

				ctx.set_source_rgb(*unit_color)
				ctx.move_to(cx, cy)
				ctx.show_text(unit.text)

				if unit.strike:
					strike_y = cy - ascent * 0.35
					ctx.set_line_width(1.3)
					ctx.move_to(cx, strike_y)
					ctx.line_to(cx + text_w, strike_y)
					ctx.stroke()
			cx += text_w


def draw_markdown_block(
	ctx: cairo.Context,
	x: float,
	y: float,
	text: str,
	max_width: float,
	max_lines: int,
	font_size: float,
	line_height: float,
	color: tuple[float, float, float],
	bold: bool = False,
	fade_on_overflow: bool = False,
) -> float:
	"""Render a Markdown text block and return total height consumed. *y* is first line baseline."""
	if fade_on_overflow:
		probe = _layout_markdown_lines(
			ctx, text, max_width, max_lines + 1, font_size,
			default_bold=bold, ellipsis_on_truncate=False,
		)
		did_overflow = len(probe) > max_lines
		lines = probe[:max_lines]
	else:
		did_overflow = False
		lines = _layout_markdown_lines(ctx, text, max_width, max_lines, font_size, default_bold=bold)

	if not lines:
		return 0.0

	if not did_overflow:
		for line_idx, line in enumerate(lines):
			_draw_markdown_line(ctx, x, y + line_idx * line_height, line, font_size, color)
		return len(lines) * line_height

	fade_start = max(0, len(lines) - 3)
	for line_idx in range(fade_start):
		_draw_markdown_line(ctx, x, y + line_idx * line_height, lines[line_idx], font_size, color)

	_select_span_font(ctx, font_size, bold, False)
	first_ascent = ctx.font_extents()[0]
	y_top = y - first_ascent
	fade_y0 = y_top + fade_start * line_height
	fade_y1 = y_top + len(lines) * line_height + 2.0

	ctx.push_group()
	for line_idx in range(fade_start, len(lines)):
		_draw_markdown_line(ctx, x, y + line_idx * line_height, lines[line_idx], font_size, color)
	group_pat = ctx.pop_group()

	grad = cairo.LinearGradient(0, fade_y0, 0, fade_y1)
	grad.add_color_stop_rgba(0.0, 0, 0, 0, 1.0)
	grad.add_color_stop_rgba(0.5, 0, 0, 0, 0.48)
	grad.add_color_stop_rgba(1.0, 0, 0, 0, 0.0)

	ctx.save()
	ctx.set_source(group_pat)
	ctx.mask(grad)
	ctx.restore()

	return len(lines) * line_height

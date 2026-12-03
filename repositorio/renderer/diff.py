"""GitHub-style compact unified diff preview & fading file list for single-commit cards."""

from __future__ import annotations
from dataclasses import dataclass
import re

import cairo

from ..events import CommitInfo, FileDiff
from .components import (
	centered_baseline,
	draw_rounded_rect_path,
	measure_text,
	set_font,
	truncate_to_width,
)
from .theme import (
	COLOR_ADDITIONS,
	COLOR_DELETIONS,
	DIFF_ADD_BG,
	DIFF_ADD_GUTTER,
	DIFF_BG,
	DIFF_BORDER,
	DIFF_CODE_COLOR,
	DIFF_CODE_CONTEXT,
	DIFF_DEL_BG,
	DIFF_DEL_GUTTER,
	DIFF_HEADER_BG,
	DIFF_HUNK_BG,
	DIFF_HUNK_GUTTER_BG,
	DIFF_HUNK_TEXT,
	DIFF_LINENO_COLOR,
	DIFF_SQUARE_NEUTRAL,
	FONT_FAMILY,
	FONT_FAMILY_MONO,
	TEXT_LINK,
	TEXT_PRIMARY,
	TEXT_SECONDARY,
)

DIFF_RADIUS = 6.0
DIFF_HEADER_H = 26.0
DIFF_HUNK_H = 20.0
DIFF_LINE_H = 18.0
DIFF_BODY_PAD_V = 4.0
DIFF_FILE_GAP = 6.0

DIFF_FONT_SIZE = 11.5
DIFF_LINENO_FONT_SIZE = 10.5
DIFF_STAT_FONT_SIZE = 11.0

MAX_DIFF_CHANGES = 3
DIFF_CONTEXT_LINES = 1
MAX_REMAINING_FILES = 3

_HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,\d+)?\s+\+(\d+)(?:,\d+)?\s+@@")


@dataclass(slots=True)
class DiffLine:
	"""Single line inside a parsed diff preview snippet."""
	kind: str  # "context" | "add" | "del"
	text: str
	old_line: int | None = None
	new_line: int | None = None


@dataclass(slots=True)
class DiffHunkPreview:
	"""Compact single-hunk diff snippet ready for rendering."""
	header: str
	lines: list[DiffLine]


def parse_hunk_preview(
	patch: str,
	max_changes: int = MAX_DIFF_CHANGES,
	context_lines: int = DIFF_CONTEXT_LINES,
) -> DiffHunkPreview | None:
	"""Extract 1st hunk snippet with up to *max_changes* diffs and *context_lines* context."""
	if not patch or not patch.strip():
		return None

	raw_lines: list[DiffLine] = []
	old_ln = 1
	new_ln = 1
	in_first_hunk = False

	for line in patch.splitlines():
		match = _HUNK_RE.match(line)
		if match:
			if in_first_hunk:
				break
			in_first_hunk = True
			old_ln = int(match.group(1))
			new_ln = int(match.group(2))
			continue

		if not in_first_hunk:
			# Handle patches without leading @@ header if GitLab/synthetic snippet starts directly
			if line.startswith(("+", "-", " ")) and not line.startswith(("+++", "---")):
				in_first_hunk = True
			else:
				continue

		if line.startswith("\\"):
			continue
		if line.startswith("+"):
			raw_lines.append(DiffLine("add", line[1:], None, new_ln))
			new_ln += 1
		elif line.startswith("-"):
			raw_lines.append(DiffLine("del", line[1:], old_ln, None))
			old_ln += 1
		else:
			content = line[1:] if line.startswith(" ") else line
			raw_lines.append(DiffLine("context", content, old_ln, new_ln))
			old_ln += 1
			new_ln += 1

	first_chg = next((i for i, dl in enumerate(raw_lines) if dl.kind != "context"), None)
	if first_chg is None:
		return None

	start_idx = max(0, first_chg - context_lines)
	selected: list[DiffLine] = []
	changes = 0
	trailing_ctx = 0

	for i in range(start_idx, len(raw_lines)):
		dl = raw_lines[i]
		if dl.kind == "context":
			if changes == 0:
				selected.append(dl)
			else:
				if trailing_ctx >= context_lines:
					break
				selected.append(dl)
				trailing_ctx += 1
				has_close_change = (
					changes < max_changes
					and i + 1 < len(raw_lines)
					and raw_lines[i + 1].kind != "context"
				)
				if has_close_change:
					trailing_ctx = 0
				else:
					break
		else:
			if changes >= max_changes:
				break
			selected.append(dl)
			changes += 1
			trailing_ctx = 0

	if not selected:
		return None

	old_start = next((dl.old_line for dl in selected if dl.old_line is not None), 1)
	new_start = next((dl.new_line for dl in selected if dl.new_line is not None), 1)
	old_count = sum(1 for dl in selected if dl.kind != "add")
	new_count = sum(1 for dl in selected if dl.kind != "del")
	header = f"@@ -{old_start},{old_count} +{new_start},{new_count} @@"
	return DiffHunkPreview(header=header, lines=selected)


def select_commit_diff_layout(
	commit: CommitInfo,
	file_index: int = 0,
) -> tuple[FileDiff | None, DiffHunkPreview | None, list[FileDiff]]:
	"""Pick the expanded file + preview hunk (selected by *file_index*) and up to 3 other files."""
	if not commit.files:
		return None, None, []

	patchable: list[tuple[int, FileDiff, DiffHunkPreview]] = []
	for idx, fdiff in enumerate(commit.files):
		preview = parse_hunk_preview(fdiff.patch)
		if preview is not None:
			patchable.append((idx, fdiff, preview))

	if patchable:
		picked_idx, picked_file, picked_preview = patchable[file_index % len(patchable)]
		remaining = [f for j, f in enumerate(commit.files) if j != picked_idx][:MAX_REMAINING_FILES]
		return picked_file, picked_preview, remaining

	return None, None, commit.files[:MAX_REMAINING_FILES]


def count_patchable_files(commit: CommitInfo) -> int:
	"""Return number of files in *commit* that have a parseable code diff preview."""
	return sum(1 for f in commit.files if parse_hunk_preview(f.patch) is not None)


def measure_commit_diff_block(commit: CommitInfo, file_index: int = 0) -> float:
	"""Measure total pixel height of the compact diff preview section (0 if no files)."""
	expanded, preview, remaining = select_commit_diff_layout(commit, file_index=file_index)
	if expanded is None and not remaining:
		return 0.0

	total_h = 0.0
	if expanded is not None and preview is not None:
		total_h += DIFF_HEADER_H + DIFF_HUNK_H + len(preview.lines) * DIFF_LINE_H + DIFF_BODY_PAD_V
	if remaining:
		if total_h > 0:
			total_h += DIFF_FILE_GAP
		total_h += len(remaining) * DIFF_HEADER_H + (len(remaining) - 1) * DIFF_FILE_GAP
	return total_h


def _truncate_path_keep_filename(ctx: cairo.Context, path: str, max_w: float) -> str:
	if max_w <= 0:
		return ""
	tw, _ = measure_text(ctx, path)
	if tw <= max_w:
		return path

	parts = [p for p in path.split("/") if p]
	if len(parts) > 2:
		for tail_count in range(len(parts) - 2, 0, -1):
			candidate = f"{parts[0]}/…/{'/'.join(parts[-tail_count:])}"
			cw, _ = measure_text(ctx, candidate)
			if cw <= max_w:
				return candidate
	if len(parts) > 1:
		for tail_count in range(len(parts) - 1, 0, -1):
			candidate = f"…/{'/'.join(parts[-tail_count:])}"
			cw, _ = measure_text(ctx, candidate)
			if cw <= max_w:
				return candidate
		return truncate_to_width(ctx, parts[-1], max_w)
	return truncate_to_width(ctx, path, max_w)


def _compute_diff_squares(additions: int, deletions: int) -> tuple[int, int, int]:
	"""Return ``(green, red, neutral)`` counts summing to 5, matching GitHub diffstat bars."""
	total = additions + deletions
	if total <= 0:
		return 0, 0, 5
	if total <= 5:
		return additions, deletions, 5 - total

	green = round(5 * additions / total) if additions > 0 else 0
	if additions > 0 and green == 0:
		green = 1
	red = round(5 * deletions / total) if deletions > 0 else 0
	if deletions > 0 and red == 0:
		red = 1
	while green + red > 5:
		if green >= red and green > 1:
			green -= 1
		else:
			red -= 1
	return green, red, 5 - green - red


def _draw_chevron(ctx: cairo.Context, cx: float, cy: float, expanded: bool) -> None:
	ctx.save()
	ctx.set_source_rgb(*DIFF_HUNK_TEXT)
	ctx.set_line_width(1.4)
	ctx.set_line_cap(cairo.LINE_CAP_ROUND)
	ctx.set_line_join(cairo.LINE_JOIN_ROUND)
	if expanded:
		ctx.move_to(cx - 3.5, cy - 1.8)
		ctx.line_to(cx, cy + 1.8)
		ctx.line_to(cx + 3.5, cy - 1.8)
	else:
		ctx.move_to(cx - 1.8, cy - 3.5)
		ctx.line_to(cx + 1.8, cy)
		ctx.line_to(cx - 1.8, cy + 3.5)
	ctx.stroke()
	ctx.restore()


def _draw_file_header_content(
	ctx: cairo.Context,
	x: float,
	y: float,
	w: float,
	fdiff: FileDiff,
	expanded: bool,
) -> None:
	cy = y + DIFF_HEADER_H / 2
	_draw_chevron(ctx, x + 13, cy, expanded)

	# Right side: optional +add -del and 5 diffstat squares
	sq_size = 5.5
	sq_gap = 2.0
	squares_w = 5 * sq_size + 4 * sq_gap
	right_x = x + w - 10
	sq_start_x = right_x - squares_w
	sq_y = cy - sq_size / 2

	has_counts = fdiff.additions > 0 or fdiff.deletions > 0
	status_badges = {
		"added": ("A", COLOR_ADDITIONS),
		"removed": ("D", COLOR_DELETIONS),
		"modified": ("M", TEXT_LINK),
		"renamed": ("R", DIFF_HUNK_TEXT),
	}

	if has_counts:
		green_n, red_n, neutral_n = _compute_diff_squares(fdiff.additions, fdiff.deletions)
		for idx, color in enumerate(
			[COLOR_ADDITIONS] * green_n + [COLOR_DELETIONS] * red_n + [DIFF_SQUARE_NEUTRAL] * neutral_n
		):
			sx = sq_start_x + idx * (sq_size + sq_gap)
			draw_rounded_rect_path(ctx, sx, sq_y, sq_size, sq_size, 1.2)
			ctx.set_source_rgb(*color)
			ctx.fill()

		set_font(ctx, FONT_FAMILY, DIFF_STAT_FONT_SIZE)
		stat_baseline = centered_baseline(ctx, cy)
		cursor = sq_start_x - 8
		if fdiff.deletions > 0:
			del_txt = f"−{fdiff.deletions}"
			dw, _ = measure_text(ctx, del_txt)
			cursor -= dw
			ctx.set_source_rgb(*COLOR_DELETIONS)
			ctx.move_to(cursor, stat_baseline)
			ctx.show_text(del_txt)
			cursor -= 6
		if fdiff.additions > 0:
			add_txt = f"+{fdiff.additions}"
			aw, _ = measure_text(ctx, add_txt)
			cursor -= aw
			ctx.set_source_rgb(*COLOR_ADDITIONS)
			ctx.move_to(cursor, stat_baseline)
			ctx.show_text(add_txt)
			cursor -= 8
		right_limit = cursor
	else:
		badge_char, badge_color = status_badges.get(fdiff.status, ("M", TEXT_LINK))
		set_font(ctx, FONT_FAMILY, DIFF_STAT_FONT_SIZE, bold=True)
		bw, _ = measure_text(ctx, badge_char)
		ctx.set_source_rgb(*badge_color)
		ctx.move_to(right_x - bw, centered_baseline(ctx, cy))
		ctx.show_text(badge_char)
		right_limit = right_x - bw - 10

	path_x = x + 26
	max_path_w = max(40.0, right_limit - path_x - 6)
	set_font(ctx, FONT_FAMILY, DIFF_FONT_SIZE)
	fitted_path = _truncate_path_keep_filename(ctx, fdiff.path, max_path_w)
	ctx.set_source_rgb(*(TEXT_PRIMARY if expanded else TEXT_SECONDARY))
	ctx.move_to(path_x, centered_baseline(ctx, cy))
	ctx.show_text(fitted_path)


def _draw_collapsed_file_card(
	ctx: cairo.Context,
	x: float,
	y: float,
	w: float,
	fdiff: FileDiff,
) -> float:
	draw_rounded_rect_path(ctx, x, y, w, DIFF_HEADER_H, DIFF_RADIUS)
	ctx.set_source_rgb(*DIFF_HEADER_BG)
	ctx.fill_preserve()
	ctx.set_source_rgba(*DIFF_BORDER)
	ctx.set_line_width(1.0)
	ctx.stroke()

	_draw_file_header_content(ctx, x, y, w, fdiff, expanded=False)
	return DIFF_HEADER_H


def _draw_expanded_file_card(
	ctx: cairo.Context,
	x: float,
	y: float,
	w: float,
	fdiff: FileDiff,
	preview: DiffHunkPreview,
) -> float:
	box_h = DIFF_HEADER_H + DIFF_HUNK_H + len(preview.lines) * DIFF_LINE_H + DIFF_BODY_PAD_V
	gutter_w = 54.0

	ctx.save()
	draw_rounded_rect_path(ctx, x, y, w, box_h, DIFF_RADIUS)
	ctx.clip()

	# Base code background
	ctx.rectangle(x, y, w, box_h)
	ctx.set_source_rgb(*DIFF_BG)
	ctx.fill()

	# Header strip
	ctx.rectangle(x, y, w, DIFF_HEADER_H)
	ctx.set_source_rgb(*DIFF_HEADER_BG)
	ctx.fill()
	ctx.rectangle(x, y + DIFF_HEADER_H - 1, w, 1)
	ctx.set_source_rgba(*DIFF_BORDER)
	ctx.fill()
	_draw_file_header_content(ctx, x, y, w, fdiff, expanded=True)

	# Hunk header strip
	hy = y + DIFF_HEADER_H
	ctx.rectangle(x, hy, w, DIFF_HUNK_H)
	ctx.set_source_rgb(*DIFF_HUNK_BG)
	ctx.fill()
	ctx.rectangle(x, hy, gutter_w, DIFF_HUNK_H)
	ctx.set_source_rgb(*DIFF_HUNK_GUTTER_BG)
	ctx.fill()

	set_font(ctx, FONT_FAMILY_MONO, DIFF_LINENO_FONT_SIZE)
	hunk_baseline = centered_baseline(ctx, hy + DIFF_HUNK_H / 2)
	ctx.set_source_rgb(*DIFF_HUNK_TEXT)
	dots_w, _ = measure_text(ctx, "···")
	ctx.move_to(x + (gutter_w - dots_w) / 2, hunk_baseline)
	ctx.show_text("···")
	ctx.move_to(x + gutter_w + 10, hunk_baseline)
	ctx.show_text(truncate_to_width(ctx, preview.header, w - gutter_w - 20))

	# Diff lines
	ly = hy + DIFF_HUNK_H
	code_x = x + gutter_w + 22
	max_code_w = max(40.0, x + w - 10 - code_x)
	old_col_right = x + gutter_w / 2 - 2
	new_col_right = x + gutter_w - 6

	for dl in preview.lines:
		if dl.kind == "add":
			ctx.rectangle(x, ly, w, DIFF_LINE_H)
			ctx.set_source_rgba(*DIFF_ADD_BG)
			ctx.fill()
			ctx.rectangle(x, ly, gutter_w, DIFF_LINE_H)
			ctx.set_source_rgba(*DIFF_ADD_GUTTER)
			ctx.fill()
		elif dl.kind == "del":
			ctx.rectangle(x, ly, w, DIFF_LINE_H)
			ctx.set_source_rgba(*DIFF_DEL_BG)
			ctx.fill()
			ctx.rectangle(x, ly, gutter_w, DIFF_LINE_H)
			ctx.set_source_rgba(*DIFF_DEL_GUTTER)
			ctx.fill()

		line_cy = ly + DIFF_LINE_H / 2
		set_font(ctx, FONT_FAMILY_MONO, DIFF_LINENO_FONT_SIZE)
		ln_baseline = centered_baseline(ctx, line_cy)
		ctx.set_source_rgb(*DIFF_LINENO_COLOR)
		if dl.old_line is not None:
			old_s = str(dl.old_line)
			ow, _ = measure_text(ctx, old_s)
			ctx.move_to(old_col_right - ow, ln_baseline)
			ctx.show_text(old_s)
		if dl.new_line is not None:
			new_s = str(dl.new_line)
			nw, _ = measure_text(ctx, new_s)
			ctx.move_to(new_col_right - nw, ln_baseline)
			ctx.show_text(new_s)

		set_font(ctx, FONT_FAMILY_MONO, DIFF_FONT_SIZE)
		code_baseline = centered_baseline(ctx, line_cy)
		if dl.kind == "add":
			ctx.set_source_rgb(*COLOR_ADDITIONS)
			ctx.move_to(x + gutter_w + 8, code_baseline)
			ctx.show_text("+")
		elif dl.kind == "del":
			ctx.set_source_rgb(*COLOR_DELETIONS)
			ctx.move_to(x + gutter_w + 8, code_baseline)
			ctx.show_text("-")

		expanded_code = dl.text.replace("\t", "  ")
		fitted_code = truncate_to_width(ctx, expanded_code, max_code_w)
		ctx.set_source_rgb(*(DIFF_CODE_CONTEXT if dl.kind == "context" else DIFF_CODE_COLOR))
		ctx.move_to(code_x, code_baseline)
		ctx.show_text(fitted_code)
		ly += DIFF_LINE_H

	ctx.restore()

	draw_rounded_rect_path(ctx, x, y, w, box_h, DIFF_RADIUS)
	ctx.set_source_rgba(*DIFF_BORDER)
	ctx.set_line_width(1.0)
	ctx.stroke()
	return box_h


def draw_commit_diff_block(
	ctx: cairo.Context,
	x: float,
	y: float,
	w: float,
	commit: CommitInfo,
	file_index: int = 0,
	*,
	max_height: float | None = None,
) -> float:
	"""Draw compact diff snippet + remaining file list fading smoothly to alpha 0."""
	expanded, preview, remaining = select_commit_diff_layout(commit, file_index=file_index)
	if expanded is None and not remaining:
		return 0.0

	if max_height is not None:
		if max_height < DIFF_HEADER_H:
			return 0.0
		if expanded is not None and preview is not None:
			fixed_chrome = DIFF_HEADER_H + DIFF_HUNK_H + DIFF_BODY_PAD_V
			if max_height < fixed_chrome + DIFF_LINE_H:
				# Not enough room for hunk lines; show expanded header + collapsed files cleanly
				preview = None
				remaining = ([expanded] + remaining)[:MAX_REMAINING_FILES]
				expanded = None
			else:
				max_dl = max(1, int((max_height - fixed_chrome) // DIFF_LINE_H))
				if len(preview.lines) > max_dl:
					preview = DiffHunkPreview(header=preview.header, lines=preview.lines[:max_dl])
				exp_h = DIFF_HEADER_H + DIFF_HUNK_H + len(preview.lines) * DIFF_LINE_H + DIFF_BODY_PAD_V
				rem_budget = max_height - exp_h
				fit_rem = 0
				used = 0.0
				for _ in remaining:
					step = DIFF_HEADER_H + DIFF_FILE_GAP
					if used + step <= rem_budget:
						fit_rem += 1
						used += step
					else:
						break
				remaining = remaining[:fit_rem]
		else:
			fit_rem = 0
			used = 0.0
			for idx, _ in enumerate(remaining):
				step = DIFF_HEADER_H + (DIFF_FILE_GAP if idx > 0 else 0.0)
				if used + step <= max_height:
					fit_rem += 1
					used += step
				else:
					break
			remaining = remaining[:fit_rem]
			if fit_rem == 0:
				return 0.0

	cur_y = y
	if expanded is not None and preview is not None:
		cur_y += _draw_expanded_file_card(ctx, x, cur_y, w, expanded, preview)
		if remaining:
			cur_y += DIFF_FILE_GAP

	if remaining:
		# First collapsed row stays crisp and opaque; 2nd..3rd rows dissolve into alpha
		_draw_collapsed_file_card(ctx, x, cur_y, w, remaining[0])
		cur_y += DIFF_HEADER_H

		fading_rows = remaining[1:]
		if fading_rows:
			cur_y += DIFF_FILE_GAP
			fade_y0 = cur_y
			fade_y1 = fade_y0 + 2 * DIFF_HEADER_H + DIFF_FILE_GAP

			ctx.push_group()
			draw_y = cur_y
			for idx, fdiff in enumerate(fading_rows):
				_draw_collapsed_file_card(ctx, x, draw_y, w, fdiff)
				draw_y += DIFF_HEADER_H
				if idx < len(fading_rows) - 1:
					draw_y += DIFF_FILE_GAP
			group_pat = ctx.pop_group()

			grad = cairo.LinearGradient(0, fade_y0, 0, fade_y1)
			grad.add_color_stop_rgba(0.0, 0, 0, 0, 1.0)
			grad.add_color_stop_rgba(0.45, 0, 0, 0, 0.52)
			grad.add_color_stop_rgba(1.0, 0, 0, 0, 0.0)

			ctx.save()
			ctx.set_source(group_pat)
			ctx.mask(grad)
			ctx.restore()
			cur_y = draw_y

	return cur_y - y

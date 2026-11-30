"""Minimal SVG vector icon loader and Cairo path renderer for branch badges."""

from __future__ import annotations
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import cairo

from ..consts import ICONS_DIR

_TOKEN_RE = re.compile(r"[MmLlHhVvCcZzAa]|-?\d*\.?\d+(?:[eE][+-]?\d+)?")
_NUM_RE = re.compile(r"-?\d*\.?\d+(?:[eE][+-]?\d+)?")


@dataclass(slots=True)
class _SvgPrimitive:
	kind: str
	attrs: dict[str, str]


@dataclass(slots=True)
class _SvgDoc:
	width: float
	height: float
	stroke_width: float
	elements: list[_SvgPrimitive]


_svg_cache: dict[Path, _SvgDoc] = {}


def clear_svg_cache() -> None:
	_svg_cache.clear()


def _parse_svg(svg_path: Path) -> _SvgDoc | None:
	if svg_path in _svg_cache:
		return _svg_cache[svg_path]
	if not svg_path.exists():
		return None

	root = ET.parse(svg_path).getroot()
	vb = (root.attrib.get("viewBox") or "0 0 16 16").split()
	vw = float(vb[2]) if len(vb) >= 4 else 16.0
	vh = float(vb[3]) if len(vb) >= 4 else 16.0
	sw = float(root.attrib.get("stroke-width", "1.5"))

	elements: list[_SvgPrimitive] = []
	for elem in root:
		tag = elem.tag.split("}")[-1]
		if tag in ("path", "rect", "circle", "line", "polyline", "polygon"):
			elements.append(_SvgPrimitive(kind=tag, attrs=dict(elem.attrib)))

	doc = _SvgDoc(width=vw, height=vh, stroke_width=sw, elements=elements)
	_svg_cache[svg_path] = doc
	return doc


def _arc_to_bezier(
	ctx: cairo.Context,
	x0: float,
	y0: float,
	rx: float,
	ry: float,
	angle_deg: float,
	large_arc: bool,
	sweep: bool,
	x: float,
	y: float,
) -> None:
	"""Approximate an SVG elliptical arc command using Cairo arc/line."""
	if rx == 0 or ry == 0 or (x0 == x and y0 == y):
		ctx.line_to(x, y)
		return

	# Center parameterization per SVG 1.1 spec (sufficient for simple 0-deg circular arcs)
	rx = abs(rx)
	ry = abs(ry)
	dx2 = (x0 - x) / 2.0
	dy2 = (y0 - y) / 2.0
	rad = math.radians(angle_deg)
	cos_a = math.cos(rad)
	sin_a = math.sin(rad)
	x1 = cos_a * dx2 + sin_a * dy2
	y1 = -sin_a * dx2 + cos_a * dy2

	lam = (x1 * x1) / (rx * rx) + (y1 * y1) / (ry * ry)
	if lam > 1.0:
		s = math.sqrt(lam)
		rx *= s
		ry *= s

	num = max(0.0, (rx * rx * ry * ry) - (rx * rx * y1 * y1) - (ry * ry * x1 * x1))
	den = (rx * rx * y1 * y1) + (ry * ry * x1 * x1)
	factor = math.sqrt(num / den) if den > 0 else 0.0
	if large_arc == sweep:
		factor = -factor

	cx1 = factor * (rx * y1 / ry)
	cy1 = factor * (-ry * x1 / rx)
	cx = cos_a * cx1 - sin_a * cy1 + (x0 + x) / 2.0
	cy = sin_a * cx1 + cos_a * cy1 + (y0 + y) / 2.0

	def _vec_angle(ux: float, uy: float, vx: float, vy: float) -> float:
		dot = ux * vx + uy * vy
		mag = math.hypot(ux, uy) * math.hypot(vx, vy)
		if mag == 0:
			return 0.0
		ang = math.acos(max(-1.0, min(1.0, dot / mag)))
		return -ang if (ux * vy - uy * vx) < 0 else ang

	theta1 = _vec_angle(1.0, 0.0, (x1 - cx1) / rx, (y1 - cy1) / ry)
	dtheta = _vec_angle((x1 - cx1) / rx, (y1 - cy1) / ry, (-x1 - cx1) / rx, (-y1 - cy1) / ry)
	if not sweep and dtheta > 0:
		dtheta -= 2 * math.pi
	elif sweep and dtheta < 0:
		dtheta += 2 * math.pi

	ctx.save()
	ctx.translate(cx, cy)
	ctx.rotate(rad)
	ctx.scale(rx, ry)
	if sweep:
		ctx.arc(0, 0, 1.0, theta1, theta1 + dtheta)
	else:
		ctx.arc_negative(0, 0, 1.0, theta1, theta1 + dtheta)
	ctx.restore()


def _trace_svg_path(ctx: cairo.Context, d: str) -> None:
	tokens = _TOKEN_RE.findall(d)
	idx = 0
	cmd = ""
	cx, cy = 0.0, 0.0
	sx, sy = 0.0, 0.0

	def _next_float() -> float:
		nonlocal idx
		val = float(tokens[idx])
		idx += 1
		return val

	while idx < len(tokens):
		tok = tokens[idx]
		if tok.isalpha():
			cmd = tok
			idx += 1
			if cmd in ("Z", "z"):
				ctx.close_path()
				cx, cy = sx, sy
			continue

		if cmd == "M":
			cx, cy = _next_float(), _next_float()
			sx, sy = cx, cy
			ctx.move_to(cx, cy)
			cmd = "L"
		elif cmd == "m":
			cx += _next_float()
			cy += _next_float()
			sx, sy = cx, cy
			ctx.move_to(cx, cy)
			cmd = "l"
		elif cmd == "L":
			cx, cy = _next_float(), _next_float()
			ctx.line_to(cx, cy)
		elif cmd == "l":
			cx += _next_float()
			cy += _next_float()
			ctx.line_to(cx, cy)
		elif cmd == "H":
			cx = _next_float()
			ctx.line_to(cx, cy)
		elif cmd == "h":
			cx += _next_float()
			ctx.line_to(cx, cy)
		elif cmd == "V":
			cy = _next_float()
			ctx.line_to(cx, cy)
		elif cmd == "v":
			cy += _next_float()
			ctx.line_to(cx, cy)
		elif cmd == "C":
			x1, y1 = _next_float(), _next_float()
			x2, y2 = _next_float(), _next_float()
			cx, cy = _next_float(), _next_float()
			ctx.curve_to(x1, y1, x2, y2, cx, cy)
		elif cmd == "c":
			x1, y1 = cx + _next_float(), cy + _next_float()
			x2, y2 = cx + _next_float(), cy + _next_float()
			cx += _next_float()
			cy += _next_float()
			ctx.curve_to(x1, y1, x2, y2, cx, cy)
		elif cmd in ("A", "a"):
			rx, ry = _next_float(), _next_float()
			rot = _next_float()
			large = bool(int(_next_float()))
			sweep = bool(int(_next_float()))
			nx, ny = _next_float(), _next_float()
			if cmd == "a":
				nx += cx
				ny += cy
			_arc_to_bezier(ctx, cx, cy, rx, ry, rot, large, sweep, nx, ny)
			cx, cy = nx, ny
		else:
			idx += 1


def draw_svg_icon(
	ctx: cairo.Context,
	icon_name: str,
	x: float,
	y: float,
	size: float,
	color: tuple[float, float, float],
	icons_dir: Path = ICONS_DIR,
) -> bool:
	"""Render a named SVG icon from *icons_dir* into *(x, y, size, size)* using *color*."""
	doc = _parse_svg(icons_dir / f"{icon_name}.svg")
	if doc is None:
		return False

	ctx.save()
	ctx.translate(x, y)
	ctx.scale(size / doc.width, size / doc.height)
	ctx.set_source_rgb(*color)
	ctx.set_line_width(doc.stroke_width)
	ctx.set_line_cap(cairo.LINE_CAP_ROUND)
	ctx.set_line_join(cairo.LINE_JOIN_ROUND)

	for elem in doc.elements:
		a = elem.attrs
		if elem.kind == "path":
			_trace_svg_path(ctx, a.get("d", ""))
		elif elem.kind == "line":
			ctx.move_to(float(a.get("x1", 0)), float(a.get("y1", 0)))
			ctx.line_to(float(a.get("x2", 0)), float(a.get("y2", 0)))
		elif elem.kind == "circle":
			ctx.new_sub_path()
			ctx.arc(float(a.get("cx", 0)), float(a.get("cy", 0)), float(a.get("r", 0)), 0, 2 * math.pi)
		elif elem.kind == "rect":
			rx = float(a.get("x", 0))
			ry = float(a.get("y", 0))
			rw = float(a.get("width", 0))
			rh = float(a.get("height", 0))
			rad = float(a.get("rx", 0))
			if rad > 0:
				r = min(rad, rw / 2, rh / 2)
				ctx.new_sub_path()
				ctx.arc(rx + rw - r, ry + r, r, -math.pi / 2, 0)
				ctx.arc(rx + rw - r, ry + rh - r, r, 0, math.pi / 2)
				ctx.arc(rx + r, ry + rh - r, r, math.pi / 2, math.pi)
				ctx.arc(rx + r, ry + r, r, math.pi, 3 * math.pi / 2)
				ctx.close_path()
			else:
				ctx.rectangle(rx, ry, rw, rh)
		elif elem.kind in ("polyline", "polygon"):
			nums = [float(v) for v in _NUM_RE.findall(a.get("points", ""))]
			if len(nums) >= 2:
				ctx.move_to(nums[0], nums[1])
				for i in range(2, len(nums) - 1, 2):
					ctx.line_to(nums[i], nums[i + 1])
				if elem.kind == "polygon":
					ctx.close_path()
		ctx.stroke()

	ctx.restore()
	return True

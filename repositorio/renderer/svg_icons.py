"""Minimal SVG vector icon loader and Cairo path renderer for branch badges."""

from __future__ import annotations
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

import cairo

from ..consts import ICONS_DIR

_TOKEN_RE = re.compile(r"[MmLlHhVvCcSsQqAaZz]|-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")
_NUM_RE = re.compile(r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


@dataclass(slots=True)
class _SvgPrimitive:
	kind: str
	attrs: dict[str, str]
	fill: str
	stroke: str
	stroke_width: float
	fill_rule: str


@dataclass(slots=True)
class _SvgDoc:
	width: float
	height: float
	stroke_width: float
	elements: list[_SvgPrimitive]


_svg_cache: dict[Path, _SvgDoc] = {}
_dynamic_svgs: dict[str, _SvgDoc] = {}
_extra_icons_dirs: list[Path] = []
_VIEWBOX_SPLIT_RE = re.compile(r"[\s,]+")


def register_icons_dir(icons_dir: Path) -> None:
	"""Register an additional directory of SVG icons for pill/card rendering (idempotent)."""
	resolved = Path(icons_dir).resolve()
	if resolved not in _extra_icons_dirs:
		_extra_icons_dirs.append(resolved)


def _resolve_icon_path(icon_name: str, icons_dir: Path) -> Path | None:
	primary = icons_dir / f"{icon_name}.svg"
	if primary.exists():
		return primary
	for extra_dir in _extra_icons_dirs:
		candidate = extra_dir / f"{icon_name}.svg"
		if candidate.exists():
			return candidate
	return None


def _parse_svg_root(root: ET.Element) -> _SvgDoc:
	vb_raw = (root.attrib.get("viewBox") or "0 0 16 16").strip()
	vb = [p for p in _VIEWBOX_SPLIT_RE.split(vb_raw) if p]
	vw = float(vb[2]) if len(vb) >= 4 else 16.0
	vh = float(vb[3]) if len(vb) >= 4 else 16.0
	root_sw = float(root.attrib.get("stroke-width", "1.5") or 1.5)
	root_fill = root.attrib.get("fill", "none").strip().lower()
	root_stroke = root.attrib.get("stroke", "currentColor").strip()
	root_fill_rule = root.attrib.get("fill-rule", "nonzero").strip().lower()

	elements: list[_SvgPrimitive] = []

	def _collect(node: ET.Element, cur_fill: str, cur_stroke: str, cur_sw: float, cur_rule: str) -> None:
		for elem in node:
			tag = elem.tag.split("}")[-1]
			fill = elem.attrib.get("fill", cur_fill).strip().lower()
			stroke = elem.attrib.get("stroke", cur_stroke).strip()
			sw_raw = elem.attrib.get("stroke-width")
			sw = float(sw_raw) if sw_raw else cur_sw
			rule = elem.attrib.get("fill-rule", cur_rule).strip().lower()
			if tag == "g":
				_collect(elem, fill, stroke, sw, rule)
			elif tag in ("path", "rect", "circle", "line", "polyline", "polygon"):
				elements.append(_SvgPrimitive(
					kind=tag,
					attrs=dict(elem.attrib),
					fill=fill,
					stroke=stroke,
					stroke_width=sw,
					fill_rule=rule,
				))

	_collect(root, root_fill, root_stroke, root_sw, root_fill_rule)
	return _SvgDoc(width=max(1e-3, vw), height=max(1e-3, vh), stroke_width=root_sw, elements=elements)


def register_svg_icon_xml(icon_name: str, svg_xml: str) -> bool:
	"""Parse and register a raw SVG XML string under *icon_name* (overrides file-based icons)."""
	name = (icon_name or "").strip()
	xml_text = (svg_xml or "").strip()
	if not name or not xml_text:
		return False
	try:
		root = ET.fromstring(xml_text)
	except ET.ParseError:
		return False
	_dynamic_svgs[name] = _parse_svg_root(root)
	return True


def has_svg_icon(icon_name: str | None, icons_dir: Path = ICONS_DIR) -> bool:
	"""Return True if *icon_name* resolves to a registered XML icon or SVG file."""
	if not icon_name:
		return False
	if icon_name in _dynamic_svgs:
		return True
	return _resolve_icon_path(icon_name, icons_dir) is not None


def clear_svg_cache() -> None:
	_svg_cache.clear()


def _parse_svg(svg_path: Path) -> _SvgDoc | None:
	if svg_path in _svg_cache:
		return _svg_cache[svg_path]
	if not svg_path.exists():
		return None

	root = ET.parse(svg_path).getroot()
	doc = _parse_svg_root(root)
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
	prev_ctrl: tuple[float, float] | None = None
	prev_cmd = ""

	def _next_float() -> float:
		nonlocal idx
		val = float(tokens[idx])
		idx += 1
		return val

	def _next_flag() -> bool:
		nonlocal idx
		tok = tokens[idx]
		if len(tok) > 1 and tok[0] in ("0", "1"):
			tokens[idx] = tok[1:]
			return tok[0] == "1"
		idx += 1
		return bool(int(float(tok)))

	while idx < len(tokens):
		tok = tokens[idx]
		if tok.isalpha():
			cmd = tok
			idx += 1
			if cmd in ("Z", "z"):
				ctx.close_path()
				cx, cy = sx, sy
				prev_ctrl = None
				prev_cmd = cmd
			continue

		if cmd == "M":
			cx, cy = _next_float(), _next_float()
			sx, sy = cx, cy
			ctx.move_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
			cmd = "L"
		elif cmd == "m":
			cx += _next_float()
			cy += _next_float()
			sx, sy = cx, cy
			ctx.move_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
			cmd = "l"
		elif cmd == "L":
			cx, cy = _next_float(), _next_float()
			ctx.line_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
		elif cmd == "l":
			cx += _next_float()
			cy += _next_float()
			ctx.line_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
		elif cmd == "H":
			cx = _next_float()
			ctx.line_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
		elif cmd == "h":
			cx += _next_float()
			ctx.line_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
		elif cmd == "V":
			cy = _next_float()
			ctx.line_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
		elif cmd == "v":
			cy += _next_float()
			ctx.line_to(cx, cy)
			prev_ctrl = None
			prev_cmd = cmd
		elif cmd == "C":
			x1, y1 = _next_float(), _next_float()
			x2, y2 = _next_float(), _next_float()
			cx, cy = _next_float(), _next_float()
			ctx.curve_to(x1, y1, x2, y2, cx, cy)
			prev_ctrl = (x2, y2)
			prev_cmd = cmd
		elif cmd == "c":
			x1, y1 = cx + _next_float(), cy + _next_float()
			x2, y2 = cx + _next_float(), cy + _next_float()
			cx += _next_float()
			cy += _next_float()
			ctx.curve_to(x1, y1, x2, y2, cx, cy)
			prev_ctrl = (x2, y2)
			prev_cmd = cmd
		elif cmd in ("S", "s"):
			if prev_cmd in ("C", "c", "S", "s") and prev_ctrl is not None:
				x1, y1 = 2 * cx - prev_ctrl[0], 2 * cy - prev_ctrl[1]
			else:
				x1, y1 = cx, cy
			if cmd == "S":
				x2, y2 = _next_float(), _next_float()
				nx, ny = _next_float(), _next_float()
			else:
				x2, y2 = cx + _next_float(), cy + _next_float()
				nx, ny = cx + _next_float(), cy + _next_float()
			ctx.curve_to(x1, y1, x2, y2, nx, ny)
			prev_ctrl = (x2, y2)
			prev_cmd = cmd
			cx, cy = nx, ny
		elif cmd in ("Q", "q"):
			if cmd == "Q":
				qx, qy = _next_float(), _next_float()
				nx, ny = _next_float(), _next_float()
			else:
				qx, qy = cx + _next_float(), cy + _next_float()
				nx, ny = cx + _next_float(), cy + _next_float()
			c1x = cx + (2.0 / 3.0) * (qx - cx)
			c1y = cy + (2.0 / 3.0) * (qy - cy)
			c2x = nx + (2.0 / 3.0) * (qx - nx)
			c2y = ny + (2.0 / 3.0) * (qy - ny)
			ctx.curve_to(c1x, c1y, c2x, c2y, nx, ny)
			prev_ctrl = (qx, qy)
			prev_cmd = cmd
			cx, cy = nx, ny
		elif cmd in ("A", "a"):
			rx, ry = _next_float(), _next_float()
			rot = _next_float()
			large = _next_flag()
			sweep = _next_flag()
			nx, ny = _next_float(), _next_float()
			if cmd == "a":
				nx += cx
				ny += cy
			_arc_to_bezier(ctx, cx, cy, rx, ry, rot, large, sweep, nx, ny)
			prev_ctrl = None
			prev_cmd = cmd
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
	"""Render a named SVG icon from dynamic XML cache, *icons_dir*, or registered extension icon dirs."""
	doc = _dynamic_svgs.get(icon_name)
	if doc is None:
		svg_path = _resolve_icon_path(icon_name, icons_dir)
		doc = _parse_svg(svg_path) if svg_path is not None else None
	if doc is None:
		return False

	scale = min(size / doc.width, size / doc.height)
	ox = x + (size - doc.width * scale) / 2
	oy = y + (size - doc.height * scale) / 2

	ctx.save()
	ctx.translate(ox, oy)
	ctx.scale(scale, scale)
	ctx.set_source_rgb(*color)
	ctx.set_line_cap(cairo.LINE_CAP_ROUND)
	ctx.set_line_join(cairo.LINE_JOIN_ROUND)

	for elem in doc.elements:
		has_fill = elem.fill not in ("", "none", "transparent")
		has_stroke = elem.stroke.lower() not in ("", "none", "transparent")
		if not has_fill and not has_stroke:
			continue

		a = elem.attrs
		ctx.new_path()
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

		if has_fill:
			ctx.set_fill_rule(cairo.FILL_RULE_EVEN_ODD if elem.fill_rule == "evenodd" else cairo.FILL_RULE_WINDING)
			if has_stroke:
				ctx.fill_preserve()
			else:
				ctx.fill()
		if has_stroke:
			ctx.set_line_width(elem.stroke_width)
			ctx.stroke()

	ctx.restore()
	return True

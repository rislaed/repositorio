"""Unified event specification registry shared by core and extensions."""

from __future__ import annotations
from collections.abc import Callable
from dataclasses import dataclass, replace
import random
from typing import TYPE_CHECKING, Any

import cairo

from .events import BaseEvent

if TYPE_CHECKING:
	from .renderer.base import CardRenderer


@dataclass(frozen=True, slots=True)
class EventSpec:
	"""Cohesive descriptor defining rendering, metadata, and formatting for an event type."""
	event_type: str
	event_class: type[BaseEvent]
	renderer: type[CardRenderer]
	get_url: Callable[[Any], str] | None = None
	get_branch: Callable[[Any], str] | None = None
	get_actor: Callable[[Any], str] | None = None
	get_paths: Callable[[Any], list[str]] | None = None
	get_source: Callable[[Any], str] | None = None
	get_scope: Callable[[Any], str] | None = None
	collect_avatars: Callable[[Any], dict[str, tuple[str, str]]] | None = None
	build_keyboard: Callable[..., Any] | None = None
	build_og_metadata: Callable[[Any, Any], tuple[str, str]] | None = None
	build_link_preview_summary: Callable[[Any, Any], str] | None = None
	build_text_message: Callable[..., str] | None = None
	resolve_mentions: Callable[[Any, dict[str, str]], list[str]] | None = None
	is_silent: Callable[[str, Any, bool], bool] | None = None


class EventRegistry:
	"""MRO-aware registry mapping event classes and type names to `EventSpec` objects."""

	def __init__(self) -> None:
		self._by_type: dict[str, EventSpec] = {}
		self._by_class: dict[type[Any], EventSpec] = {}

	def register(self, spec: EventSpec, *, override: bool = False) -> EventSpec:
		existing = self._by_type.get(spec.event_type)
		if existing is not None and not override:
			if existing.event_class is spec.event_class:
				return existing
			raise ValueError(f"Event type {spec.event_type!r} is already registered")
		self._by_type[spec.event_type] = spec
		self._by_class[spec.event_class] = spec
		return spec

	def update(self, target: str | type[Any], **changes: Any) -> EventSpec:
		spec = self.get(target)
		if spec is None:
			raise KeyError(f"Unknown event spec: {target!r}")
		if isinstance(target, type) and target is not spec.event_class:
			sub_type = getattr(target, "event_type", spec.event_type)
			if sub_type == spec.event_type:
				changes.setdefault("event_class", target)
				updated = replace(spec, **changes)
				self._by_class[target] = updated
				return updated
			changes.setdefault("event_type", sub_type)
			changes.setdefault("event_class", target)
			updated = replace(spec, **changes)
			self._by_type[updated.event_type] = updated
			self._by_class[target] = updated
			return updated
		updated = replace(spec, **changes)
		self._by_type[updated.event_type] = updated
		self._by_class[updated.event_class] = updated
		return updated

	def override_renderer(
		self,
		target: str | type[Any],
		renderer_cls: type[CardRenderer],
	) -> EventSpec:
		return self.update(target, renderer=renderer_cls)

	def get(self, target: Any) -> EventSpec | None:
		if isinstance(target, str):
			return self._by_type.get(target)
		cls = target if isinstance(target, type) else type(target)
		for base in cls.__mro__:
			spec = self._by_class.get(base)
			if spec is not None:
				return spec
		if not isinstance(target, type):
			etype = getattr(target, "event_type", None)
			if isinstance(etype, str):
				return self._by_type.get(etype)
		return None

	def list_specs(self) -> list[EventSpec]:
		return list(self._by_type.values())

	def render(
		self,
		event: BaseEvent,
		avatars: dict[str, cairo.ImageSurface | None],
		*,
		tail_rng: random.Random | None = None,
		lang: str = "en",
		show_diff: bool = False,
		diff_file_index: int = 0,
		min_size_mode: str = "auto",
	) -> bytes:
		spec = self.get(event)
		if spec is None:
			raise ValueError(f"Unknown event type: {type(event)}")
		renderer = spec.renderer()
		return renderer.render(
			event,
			avatars,
			tail_rng=tail_rng,
			lang=lang,
			show_diff=show_diff,
			diff_file_index=diff_file_index,
			min_size_mode=min_size_mode,
		)


EVENTS = EventRegistry()

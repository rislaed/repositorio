"""Event card renderer — unified registry dispatch over `CardRenderer` subclasses."""

from __future__ import annotations
import random

import cairo

from ..events import (
	BaseEvent,
	CIStatusEvent,
	CommentEvent,
	NoticeEvent,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
)
from ..registry import EVENTS, EventSpec
from .base import CardContext, CardRenderer
from .ci_status import CIStatusCardRenderer
from .comment import CommentCardRenderer
from .commit import CommitCardRenderer, MultiCommitCardRenderer, SingleCommitCardRenderer
from .notice import NoticeCardRenderer
from .pull_request import PullRequestCardRenderer
from .release import ReleaseCardRenderer


def register_builtin_renderers() -> None:
	"""Register core card renderers in the shared `EVENTS` registry (idempotent)."""
	defaults = (
		EventSpec(event_type="push", event_class=PushEvent, renderer=CommitCardRenderer),
		EventSpec(event_type="pull_request", event_class=PullRequestEvent, renderer=PullRequestCardRenderer),
		EventSpec(event_type="comment", event_class=CommentEvent, renderer=CommentCardRenderer),
		EventSpec(event_type="release", event_class=ReleaseEvent, renderer=ReleaseCardRenderer),
		EventSpec(event_type="ci_status", event_class=CIStatusEvent, renderer=CIStatusCardRenderer),
		EventSpec(event_type="notice", event_class=NoticeEvent, renderer=NoticeCardRenderer),
	)
	for spec in defaults:
		if EVENTS.get(spec.event_type) is None:
			EVENTS.register(spec)


register_builtin_renderers()


def render_event(
	event: BaseEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	show_diff: bool = False,
	diff_file_index: int = 0,
	min_size_mode: str = "auto",
) -> bytes:
	"""Render any registered event as a PNG image card. Returns PNG bytes."""
	return EVENTS.render(
		event,
		avatars,
		tail_rng=tail_rng,
		lang=lang,
		show_diff=show_diff,
		diff_file_index=diff_file_index,
		min_size_mode=min_size_mode,
	)


__all__ = [
	"CardContext",
	"CardRenderer",
	"CIStatusCardRenderer",
	"CommentCardRenderer",
	"CommitCardRenderer",
	"MultiCommitCardRenderer",
	"NoticeCardRenderer",
	"PullRequestCardRenderer",
	"ReleaseCardRenderer",
	"SingleCommitCardRenderer",
	"register_builtin_renderers",
	"render_event",
]

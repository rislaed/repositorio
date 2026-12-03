"""Event card renderer — dispatches events to specialised card renderers."""

from __future__ import annotations
import random

import cairo

from ..events import (
	CIStatusEvent,
	CommentEvent,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
	RepositoryEvent,
)


def render_event(
	event: RepositoryEvent,
	avatars: dict[str, cairo.ImageSurface | None],
	tail_rng: random.Random | None = None,
	lang: str = "en",
	show_diff: bool = False,
	diff_file_index: int = 0,
	min_size_mode: str = "auto",
) -> bytes:
	"""Render any repository event as a PNG image card. Returns PNG bytes."""
	if isinstance(event, PushEvent):
		from .commit import render_push_card
		return render_push_card(
			event, avatars, tail_rng=tail_rng, lang=lang,
			show_diff=show_diff, diff_file_index=diff_file_index,
			min_size_mode=min_size_mode,
		)
	elif isinstance(event, PullRequestEvent):
		from .pull_request import render_pull_request_card
		return render_pull_request_card(event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode)
	elif isinstance(event, CommentEvent):
		from .comment import render_comment_card
		return render_comment_card(event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode)
	elif isinstance(event, ReleaseEvent):
		from .release import render_release_card
		return render_release_card(event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode)
	elif isinstance(event, CIStatusEvent):
		from .ci_status import render_ci_status_card
		return render_ci_status_card(event, avatars, tail_rng=tail_rng, lang=lang, min_size_mode=min_size_mode)
	raise ValueError(f"Unknown event type: {type(event)}")

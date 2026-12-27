"""Unified notification delivery abstractions for Telegram and Discord."""

from __future__ import annotations
import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from html import escape
import inspect
import io
import json
import logging
import random
import re
import secrets
import time
from typing import Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import aiohttp
from PIL import Image
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
	BufferedInputFile,
	CallbackQuery,
	InlineKeyboardButton,
	InlineKeyboardMarkup,
	InputMediaPhoto,
	LinkPreviewOptions,
)

from .consts import (
	DEFAULT_CARD_SIZE_MODE,
	DEFAULT_LANGUAGE,
	DIFF_STATE_MAX_SIZE,
	DIFF_TOGGLE_DURATION_SECONDS,
	DISCORD_PROXY,
	GITLAB_URL,
	MERGEABILITY_RETRY_DELAYS,
	PREVIEW_CACHE_MAX_SIZE,
	PREVIEW_CACHE_TTL,
	PREVIEW_FORMAT,
	PREVIEW_MAX_KB,
	WEBHOOK_BASE_URL,
)
from .database import Database, Subscription
from .events import (
	BaseEvent,
	CIStatusEvent,
	CommentEvent,
	CommitInfo,
	FileDiff,
	NoticeEvent,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
	RepositoryEvent,
	UserInfo,
	push_event_from_dict,
	push_event_to_dict,
)
from .registry import EVENTS, EventSpec
from .i18n import Translator, get_translator, resolve_telegram_language
from .utils.text import strip_telegram_html
from .filters import evaluate_filter_rules, evaluate_path_filters, parse_filter_rules
from .platforms import get_platform
from .renderer import render_event
from .renderer.diff import count_patchable_files, parse_hunk_preview
from .utils.avatars import AvatarCache

log = logging.getLogger(__name__)

VALID_EVENTS: tuple[str, ...] = ("push", "pull_request", "comment", "release", "ci_status")
DELIVERY_MODES: tuple[str, ...] = ("photo", "link_preview", "sticker", "text")
SILENT_MODES: tuple[str, ...] = ("smart", "always", "never")
DIFF_TOGGLE_CALLBACK_DATA = "diff:toggle"
DIFF_PREV_CALLBACK_DATA = "diff:prev"
DIFF_NEXT_CALLBACK_DATA = "diff:next"
DIFF_PIN_CALLBACK_DATA = "diff:pin"
DIFF_NOOP_CALLBACK_DATA = "diff:noop"
_MENTION_LOGIN_RE = re.compile(r"(?<![A-Za-z0-9_.-])@([A-Za-z0-9_.-]+)")

_DISCORD_HOSTS = frozenset({
	"discord.com",
	"canary.discord.com",
	"ptb.discord.com",
	"discordapp.com",
})
_DISCORD_WEBHOOK_PATH_RE = re.compile(r"^/api/(?:v\d+/)?webhooks/(\d+)/([A-Za-z0-9._-]+)/?$")


def parse_discord_webhook_url(url: str) -> tuple[str, str, str, str] | None:
	"""Validate and decompose a Discord webhook URL.

	Returns ``(base_url_without_query, webhook_id, token, query)`` or ``None`` if invalid.
	"""
	raw = (url or "").strip()
	if not raw:
		return None
	parsed = urlsplit(raw)
	if parsed.scheme.lower() != "https":
		return None
	if (parsed.hostname or "").lower() not in _DISCORD_HOSTS:
		return None
	match = _DISCORD_WEBHOOK_PATH_RE.match(parsed.path)
	if not match:
		return None
	webhook_id, token = match.group(1), match.group(2)
	base_url = urlunsplit(("https", parsed.netloc.lower(), f"/api/webhooks/{webhook_id}/{token}", "", ""))
	return base_url, webhook_id, token, parsed.query


def is_valid_discord_webhook_url(url: str) -> bool:
	"""Return True if *url* is a valid Discord webhook endpoint."""
	return parse_discord_webhook_url(url) is not None


def _build_discord_request_url(base_url: str, query: str, *, suffix: str = "", extra_params: dict[str, str] | None = None) -> str:
	params = dict(parse_qsl(query, keep_blank_values=False))
	if extra_params:
		params.update(extra_params)
	final_query = urlencode(params)
	path_url = f"{base_url}{suffix}"
	if final_query:
		return f"{path_url}?{final_query}"
	return path_url


def mask_subscription_target(
	sub: Subscription,
	chat_titles: dict[int, str] | None = None,
) -> str:
	"""Return a human-readable label for a binding without leaking webhook secrets or raw numeric IDs."""
	if sub.transport == "discord":
		prefix = f"{sub.label}, " if sub.label else ""
		parsed = parse_discord_webhook_url(sub.target)
		if parsed:
			_, webhook_id, _, _ = parsed
			return f"Discord, {prefix}...{webhook_id[-4:]}"
		return f"Discord, {prefix}webhook"

	resolved_name = sub.label
	if not resolved_name and chat_titles and sub.chat_id is not None:
		resolved_name = chat_titles.get(sub.chat_id, "")
	base = resolved_name or sub.target
	topic_suffix = f", #{sub.thread_title or sub.thread_id}" if sub.thread_id > 0 else ""
	return f"Telegram, {base}{topic_suffix}"


def event_source_name(event: BaseEvent) -> str:
	"""Return platform/source key for avatar lookup and logging."""
	spec = EVENTS.get(event)
	if spec is not None and spec.get_source is not None:
		return str(spec.get_source(event) or "")
	return str(getattr(event, "platform", "") or getattr(event, "source", "") or "generic")


def event_scope_label(event: BaseEvent) -> str:
	"""Return human-readable scope identifier (repository, source, or event type)."""
	spec = EVENTS.get(event)
	if spec is not None and spec.get_scope is not None:
		return str(spec.get_scope(event) or "")
	return str(getattr(event, "repository", "") or getattr(event, "source", "") or get_event_type_name(event))


def get_event_paths(event: BaseEvent) -> list[str]:
	"""Collect changed file paths touched by an event (for path filtering)."""
	spec = EVENTS.get(event)
	if spec is not None and spec.get_paths is not None:
		return list(spec.get_paths(event))
	if not isinstance(event, PushEvent):
		return []
	seen: list[str] = []
	seen_set: set[str] = set()
	for commit in event.commits:
		for fdiff in commit.files:
			if fdiff.path and fdiff.path not in seen_set:
				seen_set.add(fdiff.path)
				seen.append(fdiff.path)
	return seen


def get_event_branch(event: BaseEvent) -> str:
	"""Extract branch or tag from an event for subscription filtering."""
	spec = EVENTS.get(event)
	if spec is not None and spec.get_branch is not None:
		return str(spec.get_branch(event) or "")
	if isinstance(event, PushEvent):
		return event.branch
	if isinstance(event, PullRequestEvent):
		return event.target_branch
	if isinstance(event, CommentEvent):
		return event.context_branch
	if isinstance(event, CIStatusEvent):
		return event.branch
	if isinstance(event, ReleaseEvent):
		return event.branch or event.tag
	return ""


def get_event_actor(event: BaseEvent) -> str:
	"""Extract the primary actor username responsible for triggering an event."""
	spec = EVENTS.get(event)
	if spec is not None and spec.get_actor is not None:
		return str(spec.get_actor(event) or "")
	if isinstance(event, PushEvent):
		if event.sender.username:
			return event.sender.username
		return event.commits[0].author.username if event.commits else ""
	if isinstance(event, PullRequestEvent):
		if event.action == "merged" and event.merged_by and event.merged_by.username:
			return event.merged_by.username
		return event.author.username
	if isinstance(event, (CommentEvent, ReleaseEvent)):
		return event.author.username
	if isinstance(event, NoticeEvent) and event.author is not None:
		return event.author.username
	return ""


def get_event_type_name(event: BaseEvent) -> str:
	"""Map an event instance to its subscription filter key."""
	etype = getattr(event, "event_type", None)
	if isinstance(etype, str) and etype and etype != "unknown":
		return etype
	spec = EVENTS.get(event)
	if spec is not None:
		return spec.event_type
	return "unknown"


def subscription_matches(
	sub: Subscription,
	event_type: str,
	branch: str,
	actor: str = "",
	paths: list[str] | tuple[str, ...] = (),
) -> bool:
	"""Return True when a binding's event, branch, user, and path filters allow delivery."""
	if sub.events != "all":
		try:
			allowed = json.loads(sub.events)
			if event_type not in allowed:
				return False
		except (json.JSONDecodeError, TypeError):
			pass

	if not evaluate_filter_rules(sub.branch_filter, branch, case_insensitive=False, strip_at=False):
		return False

	if not evaluate_filter_rules(sub.user_filter, actor, case_insensitive=True, strip_at=True):
		return False

	if not evaluate_path_filters(sub.path_filter, paths):
		return False

	return True


def collect_avatar_info(event: BaseEvent) -> dict[str, tuple[str, str]]:
	"""Collect username -> (avatar_url, fallback_avatar_url) mapping from event users."""
	spec = EVENTS.get(event)
	if spec is not None and spec.collect_avatars is not None:
		return dict(spec.collect_avatars(event))
	users: dict[str, tuple[str, str]] = {}

	def _record(user: UserInfo) -> None:
		prev_url, prev_fb = users.get(user.username, ("", ""))
		users[user.username] = (prev_url or user.avatar_url, prev_fb or user.fallback_avatar_url)

	if isinstance(event, PushEvent):
		_record(event.sender)
		for commit in event.commits:
			_record(commit.author)
	elif isinstance(event, PullRequestEvent):
		_record(event.author)
		if event.merged_by:
			_record(event.merged_by)
	elif isinstance(event, CommentEvent):
		_record(event.author)
		if event.reply_to_author:
			_record(event.reply_to_author)
	elif isinstance(event, ReleaseEvent):
		_record(event.author)
	elif isinstance(event, NoticeEvent):
		if event.author is not None:
			_record(event.author)
		if event.target is not None and event.target.avatar_url:
			tkey = event.target.avatar_key or f"target:{event.target.label.lower()}"
			prev_url, prev_fb = users.get(tkey, ("", ""))
			users[tkey] = (prev_url or event.target.avatar_url, prev_fb)
	return users


def _is_real_sha(sha: str) -> bool:
	return bool(sha) and not set(sha) <= {"0"}


def _repo_base_url(event: RepositoryEvent) -> str:
	if event.url:
		parsed = urlsplit(event.url)
		if parsed.scheme and parsed.netloc and event.repository:
			return f"{parsed.scheme}://{parsed.netloc}/{event.repository}"
	if not event.repository:
		return ""
	if event.platform == "gitlab":
		return f"{GITLAB_URL}/{event.repository}"
	return f"https://github.com/{event.repository}"


def _commit_url(base: str, is_gl: bool, sha: str) -> str:
	return f"{base}/-/commit/{sha}" if is_gl else f"{base}/commit/{sha}"


def _compare_url(base: str, is_gl: bool, before_sha: str, after_sha: str) -> str:
	sep = "/-/compare/" if is_gl else "/compare/"
	return f"{base}{sep}{before_sha}...{after_sha}"


def _branch_url(base: str, is_gl: bool, branch: str) -> str:
	encoded = quote(branch, safe="/")
	return f"{base}/-/tree/{encoded}" if is_gl else f"{base}/tree/{encoded}"


def _pr_url(base: str, is_gl: bool, number: int | str) -> str:
	return f"{base}/-/merge_requests/{number}" if is_gl else f"{base}/pull/{number}"


def _pr_button_label(is_gl: bool, number: int | str, tr: Translator) -> str:
	return tr.t("cards.actions.mr" if is_gl else "cards.actions.pr", number=number)


def build_event_url(event: BaseEvent) -> str:
	"""Return the primary browser URL for an event."""
	spec = EVENTS.get(event)
	if spec is not None and spec.get_url is not None:
		return str(spec.get_url(event) or "")
	url = str(getattr(event, "url", "") or "")
	if url:
		return url
	if not hasattr(event, "repository") or not hasattr(event, "platform"):
		return ""
	base = _repo_base_url(event)
	if not base:
		return ""
	is_gl = event.platform == "gitlab"

	if isinstance(event, PushEvent):
		if len(event.commits) == 1 and _is_real_sha(event.commits[0].sha):
			return _commit_url(base, is_gl, event.commits[0].sha)
		if _is_real_sha(event.before_sha) and _is_real_sha(event.after_sha) and event.before_sha != event.after_sha:
			return _compare_url(base, is_gl, event.before_sha, event.after_sha)
		if _is_real_sha(event.after_sha):
			return _commit_url(base, is_gl, event.after_sha)
		if event.branch:
			return _branch_url(base, is_gl, event.branch)
		return base
	if isinstance(event, PullRequestEvent):
		return _pr_url(base, is_gl, event.number)
	if isinstance(event, CommentEvent):
		if event.context_type == "pull_request" and event.context_ref:
			return _pr_url(base, is_gl, event.context_ref)
		if event.context_ref:
			return _commit_url(base, is_gl, event.context_ref)
		return base
	if isinstance(event, ReleaseEvent):
		encoded_tag = quote(event.tag, safe="") if event.tag else ""
		if encoded_tag:
			return f"{base}/-/releases/{encoded_tag}" if is_gl else f"{base}/releases/tag/{encoded_tag}"
		return f"{base}/-/releases" if is_gl else f"{base}/releases"
	if isinstance(event, CIStatusEvent):
		if event.context_type == "pull_request" and event.context_ref:
			return f"{_pr_url(base, is_gl, event.context_ref)}/{'pipelines' if is_gl else 'checks'}"
		if event.context_ref:
			return f"{base}/-/commit/{event.context_ref}" if is_gl else f"{base}/commit/{event.context_ref}/checks"
		return f"{base}/-/pipelines" if is_gl else f"{base}/actions"
	return base


def build_event_keyboard(
	event: BaseEvent,
	tr: Translator,
	diff_expanded: bool = False,
	*,
	omit_primary_url: bool = False,
	link_preview: bool = False,
	show_diff: bool = True,
	show_buttons: bool = True,
	diff_page: int = 0,
	diff_total: int = 0,
	diff_pinned: bool = False,
) -> InlineKeyboardMarkup | None:
	"""Build compact inline keyboard for Telegram cards (single diff row in link_preview mode)."""
	if not show_buttons:
		return None
	spec = EVENTS.get(event)
	if spec is not None and spec.build_keyboard is not None:
		return spec.build_keyboard(
			event,
			tr,
			diff_expanded=diff_expanded,
			omit_primary_url=omit_primary_url,
			link_preview=link_preview,
			show_diff=show_diff,
			show_buttons=show_buttons,
			diff_page=diff_page,
			diff_total=diff_total,
			diff_pinned=diff_pinned,
		)
	if isinstance(event, NoticeEvent):
		if not event.buttons:
			return None
		row_btns: list[InlineKeyboardButton] = []
		seen_notice_urls: set[str] = set()
		for label, href in event.buttons:
			if not label or not href or href in seen_notice_urls:
				continue
			seen_notice_urls.add(href)
			row_btns.append(InlineKeyboardButton(text=label, url=href))
		return InlineKeyboardMarkup(inline_keyboard=[row_btns]) if row_btns else None
	if link_preview:
		has_diff = (
			isinstance(event, PushEvent)
			and len(event.commits) == 1
			and show_diff
			and bool(event.commits[0].files)
		)
		if not has_diff:
			return None
		if not diff_expanded:
			return InlineKeyboardMarkup(inline_keyboard=[[
				InlineKeyboardButton(text=tr.t("cards.actions.diff_show"), callback_data=DIFF_TOGGLE_CALLBACK_DATA),
			]])
		row: list[InlineKeyboardButton] = [
			InlineKeyboardButton(text=tr.t("cards.actions.diff_hide"), callback_data=DIFF_TOGGLE_CALLBACK_DATA),
		]
		if diff_total > 1:
			row.append(InlineKeyboardButton(text="◀", callback_data=DIFF_PREV_CALLBACK_DATA))
			row.append(InlineKeyboardButton(text=f"{(diff_page % diff_total) + 1}/{diff_total}", callback_data=DIFF_NOOP_CALLBACK_DATA))
			row.append(InlineKeyboardButton(text="▶", callback_data=DIFF_NEXT_CALLBACK_DATA))
		pin_key = "cards.actions.diff_unpin" if diff_pinned else "cards.actions.diff_pin"
		row.append(InlineKeyboardButton(text=tr.t(pin_key), callback_data=DIFF_PIN_CALLBACK_DATA))
		return InlineKeyboardMarkup(inline_keyboard=[row])

	if not hasattr(event, "repository") or not hasattr(event, "platform"):
		return None
	base = _repo_base_url(event)
	primary_url = build_event_url(event)
	if not base and not primary_url:
		return None

	is_gl = event.platform == "gitlab"
	buttons: list[InlineKeyboardButton] = []
	seen_urls: set[str] = set()
	if omit_primary_url and primary_url:
		seen_urls.add(primary_url)

	def _add(text: str, url: str) -> None:
		if url and url not in seen_urls:
			seen_urls.add(url)
			buttons.append(InlineKeyboardButton(text=text, url=url))

	has_diff = False
	if isinstance(event, PushEvent):
		if len(event.commits) == 1:
			commit = event.commits[0]
			sha = commit.sha or event.after_sha
			if _is_real_sha(sha) and base:
				_add(tr.t("cards.actions.commit"), _commit_url(base, is_gl, sha))
			elif primary_url:
				_add(tr.t("cards.actions.commit"), primary_url)
			if base and _is_real_sha(event.before_sha) and _is_real_sha(event.after_sha) and event.before_sha != event.after_sha:
				_add(tr.t("cards.actions.compare"), _compare_url(base, is_gl, event.before_sha, event.after_sha))
			if base and event.branch:
				_add(tr.t("cards.actions.branch"), _branch_url(base, is_gl, event.branch))

			has_diff = show_diff and bool(commit.files)
			max_url_buttons = 4 if has_diff else 5
			if base:
				for pr_num in commit.associated_prs:
					if len(buttons) >= max_url_buttons:
						break
					_add(f"#{pr_num}", _pr_url(base, is_gl, pr_num))
			if has_diff:
				toggle_key = "cards.actions.diff_hide" if diff_expanded else "cards.actions.diff_show"
				buttons.append(InlineKeyboardButton(text=tr.t(toggle_key), callback_data=DIFF_TOGGLE_CALLBACK_DATA))
		else:
			if base and _is_real_sha(event.before_sha) and _is_real_sha(event.after_sha) and event.before_sha != event.after_sha:
				_add(tr.t("cards.actions.compare"), _compare_url(base, is_gl, event.before_sha, event.after_sha))
			elif primary_url:
				_add(tr.t("cards.actions.commit"), primary_url)
			if base and event.branch:
				_add(tr.t("cards.actions.branch"), _branch_url(base, is_gl, event.branch))
			if base:
				for commit in event.commits:
					for pr_num in commit.associated_prs:
						if len(buttons) >= 5:
							break
						_add(f"#{pr_num}", _pr_url(base, is_gl, pr_num))
					if len(buttons) >= 5:
						break
	elif isinstance(event, PullRequestEvent):
		if primary_url:
			_add(_pr_button_label(is_gl, event.number, tr), primary_url)
		if base and event.number:
			diff_url = f"{_pr_url(base, is_gl, event.number)}/{'diffs' if is_gl else 'files'}"
			_add(tr.t("cards.actions.compare"), diff_url)
		branch = event.source_branch if event.action == "opened" and event.source_branch else event.target_branch
		if base and branch:
			_add(tr.t("cards.actions.branch"), _branch_url(base, is_gl, branch))
	elif isinstance(event, CommentEvent):
		if primary_url:
			_add(tr.t("cards.actions.comment"), primary_url)
		if base and event.context_ref:
			if event.context_type == "pull_request":
				_add(f"#{event.context_ref}", _pr_url(base, is_gl, event.context_ref))
			elif _is_real_sha(event.context_ref):
				_add(tr.t("cards.actions.commit"), _commit_url(base, is_gl, event.context_ref))
		if base and event.context_branch:
			_add(tr.t("cards.actions.branch"), _branch_url(base, is_gl, event.context_branch))
	elif isinstance(event, ReleaseEvent):
		if primary_url:
			_add(tr.t("cards.actions.release"), primary_url)
		if base and _is_real_sha(event.commit_sha):
			_add(tr.t("cards.actions.commit"), _commit_url(base, is_gl, event.commit_sha))
		if base and event.branch:
			_add(tr.t("cards.actions.branch"), _branch_url(base, is_gl, event.branch))
	elif isinstance(event, CIStatusEvent):
		if primary_url:
			_add(tr.t("cards.actions.pipeline"), primary_url)
		if base and event.context_ref:
			if event.context_type == "pull_request":
				_add(f"#{event.context_ref}", _pr_url(base, is_gl, event.context_ref))
			elif _is_real_sha(event.context_ref):
				_add(tr.t("cards.actions.commit"), _commit_url(base, is_gl, event.context_ref))
		if base and event.branch:
			_add(tr.t("cards.actions.branch"), _branch_url(base, is_gl, event.branch))

	if not buttons and primary_url and not omit_primary_url:
		_add(tr.t("cards.actions.open_in_browser"), primary_url)

	if not buttons:
		return None

	if diff_expanded and has_diff:
		pin_key = "cards.actions.diff_unpin" if diff_pinned else "cards.actions.diff_pin"
		pin_btn = InlineKeyboardButton(text=tr.t(pin_key), callback_data=DIFF_PIN_CALLBACK_DATA)
		if diff_total > 1:
			row2: list[InlineKeyboardButton] = [
				InlineKeyboardButton(text="◀", callback_data=DIFF_PREV_CALLBACK_DATA),
				InlineKeyboardButton(text=f"{(diff_page % diff_total) + 1}/{diff_total}", callback_data=DIFF_NOOP_CALLBACK_DATA),
				InlineKeyboardButton(text="▶", callback_data=DIFF_NEXT_CALLBACK_DATA),
				pin_btn,
			]
			keyboard_rows: list[list[InlineKeyboardButton]] = [buttons, row2]
		else:
			insert_at = max(0, len(buttons) - 1) if buttons[-1].callback_data == DIFF_TOGGLE_CALLBACK_DATA else len(buttons)
			buttons.insert(insert_at, pin_btn)
			keyboard_rows = [buttons]
	else:
		keyboard_rows = [buttons]

	return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)


@dataclass(slots=True)
class PreviewEntry:
	"""Cached PNG card and OpenGraph metadata served for Telegram link_preview mode."""

	token: str
	image_bytes: bytes
	title: str
	description: str
	target_url: str
	created_at: float
	site_name: str = ""


def detect_preview_image_meta(image_bytes: bytes) -> tuple[str, str, int | None, int | None]:
	"""Return `(mime_type, file_ext, width, height)` for PNG, WebP, or JPEG preview bytes."""
	if len(image_bytes) >= 24 and image_bytes.startswith(b"\x89PNG\r\n\x1a\n") and image_bytes[12:16] == b"IHDR":
		w = int.from_bytes(image_bytes[16:20], "big")
		h = int.from_bytes(image_bytes[20:24], "big")
		return "image/png", "png", (w if w > 0 else None), (h if h > 0 else None)

	if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
		mime, ext = "image/webp", "webp"
	elif len(image_bytes) >= 3 and image_bytes[:3] == b"\xff\xd8\xff":
		mime, ext = "image/jpeg", "jpg"
	else:
		mime, ext = "image/png", "png"

	try:
		with Image.open(io.BytesIO(image_bytes)) as im:
			w, h = im.size
			return mime, ext, (w if w > 0 else None), (h if h > 0 else None)
	except Exception:
		return mime, ext, None, None


def prepare_opengraph_image(
	image_bytes: bytes,
	*,
	max_bytes: int = 0,
	preview_format: str = "auto",
) -> bytes:
	"""Prepare OpenGraph preview image (2x crisp PNG by default, or size-capped WebP/JPEG when configured)."""
	fmt = (preview_format or "auto").strip().lower()
	try:
		with Image.open(io.BytesIO(image_bytes)) as src:
			w, h = src.size
			if w <= 0 or h <= 0:
				return image_bytes
			rgb = src.convert("RGB")

			# Default unconstrained path: crisp 2x PNG
			if max_bytes <= 0 and fmt in ("auto", "png"):
				if w < 1040:
					scale = 2.0 if w * 2 <= 1200 else 1040.0 / w
					rgb = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
				if rgb.size == src.size and src.mode == "RGB":
					return image_bytes
				out = io.BytesIO()
				rgb.save(out, format="PNG", optimize=True)
				return out.getvalue()

			# Fast return if original PNG already satisfies an explicit size limit and format allows PNG
			if max_bytes > 0 and fmt in ("auto", "png") and len(image_bytes) <= max_bytes and src.mode == "RGB" and w >= 600:
				return image_bytes

			target_fmt = "JPEG" if fmt in ("jpeg", "jpg") else ("PNG" if fmt == "png" else "WEBP")

			if max_bytes <= 0:
				if w < 1040:
					scale = 2.0 if w * 2 <= 1200 else 1040.0 / w
					rgb = rgb.resize((max(1, int(round(w * scale))), max(1, int(round(h * scale)))), Image.Resampling.LANCZOS)
				out = io.BytesIO()
				if target_fmt == "WEBP":
					rgb.save(out, format="WEBP", quality=88, method=6)
				elif target_fmt == "JPEG":
					rgb.save(out, format="JPEG", quality=88, optimize=True)
				else:
					rgb.save(out, format="PNG", optimize=True)
				return out.getvalue()

			# Adaptive search under byte cap: preserve widest crisp resolution possible
			max_w = min(1040, max(w * 2, 640)) if max_bytes >= 32768 else min(800, max(w, 640))
			widths = [cw for cw in (1040, 800, 640, 560, 480, 400, 320) if cw <= max_w]
			if not widths:
				widths = [min(w, 320)]

			if target_fmt == "PNG":
				smallest: bytes | None = None
				for cw in widths:
					ch = max(1, int(round(h * (cw / w))))
					resized = rgb if cw == w else rgb.resize((cw, ch), Image.Resampling.LANCZOS)
					for colors in (128, 64, 32, 16):
						q = resized.quantize(colors=colors, method=Image.Quantize.MEDIANCUT)
						buf = io.BytesIO()
						q.save(buf, format="PNG", optimize=True)
						data = buf.getvalue()
						if smallest is None or len(data) < len(smallest):
							smallest = data
						if len(data) <= max_bytes:
							return data
				return smallest or image_bytes

			qualities = (82, 74, 65, 55, 45, 35) if target_fmt == "WEBP" else (82, 72, 60, 50, 40, 30)
			smallest = None
			for cw in widths:
				ch = max(1, int(round(h * (cw / w))))
				resized = rgb if cw == w else rgb.resize((cw, ch), Image.Resampling.LANCZOS)
				for q_val in qualities:
					buf = io.BytesIO()
					if target_fmt == "WEBP":
						resized.save(buf, format="WEBP", quality=q_val, method=6)
					else:
						resized.save(buf, format="JPEG", quality=q_val, optimize=True)
					data = buf.getvalue()
					if smallest is None or len(data) < len(smallest):
						smallest = data
					if len(data) <= max_bytes:
						return data
			return smallest or image_bytes
	except Exception:
		return image_bytes


class PreviewStore:
	"""Bounded TTL cache (+ optional SQLite backing) for Telegram link_preview PNGs."""

	def __init__(
		self,
		ttl: int = PREVIEW_CACHE_TTL,
		max_size: int = PREVIEW_CACHE_MAX_SIZE,
		base_url: str = WEBHOOK_BASE_URL,
		db: Database | None = None,
		max_preview_bytes: int | None = None,
		preview_format: str | None = None,
	):
		self._ttl = ttl
		self._max_size = max_size
		self._base_url = base_url.rstrip("/")
		self._db = db
		self._max_preview_bytes = (PREVIEW_MAX_KB * 1024) if max_preview_bytes is None else max(0, int(max_preview_bytes))
		self._preview_format = (PREVIEW_FORMAT if preview_format is None else preview_format).strip().lower() or "auto"
		self._entries: OrderedDict[str, PreviewEntry] = OrderedDict()

	def put(
		self,
		image_bytes: bytes,
		*,
		title: str = "",
		description: str = "",
		site_name: str = "",
		target_url: str = "",
	) -> str:
		now = time.monotonic()
		self._prune_expired(now)
		while len(self._entries) >= self._max_size:
			self._entries.popitem(last=False)

		prepared = prepare_opengraph_image(
			image_bytes,
			max_bytes=self._max_preview_bytes,
			preview_format=self._preview_format,
		)
		token = secrets.token_urlsafe(9)
		self._entries[token] = PreviewEntry(
			token=token,
			image_bytes=prepared,
			title=title,
			description=description,
			target_url=target_url,
			created_at=now,
			site_name=site_name,
		)
		return token

	async def put_async(
		self,
		image_bytes: bytes,
		*,
		title: str = "",
		description: str = "",
		site_name: str = "",
		target_url: str = "",
	) -> str:
		token = self.put(
			image_bytes,
			title=title,
			description=description,
			site_name=site_name,
			target_url=target_url,
		)
		if self._db is not None:
			entry = self._entries.get(token)
			stored_bytes = entry.image_bytes if entry is not None else image_bytes
			try:
				await self._db.save_preview_entry(
					token, stored_bytes, title, description, target_url, site_name=site_name,
				)
			except Exception:
				log.debug("Failed to persist preview entry %s", token, exc_info=True)
		return token

	async def bind_message(self, token: str, chat_id: int, message_id: int) -> None:
		"""Record Telegram `(chat_id, message_id)` for forward-to-delete lookups."""
		if self._db is None or not token or not message_id:
			return
		try:
			await self._db.update_preview_message_ref(token, chat_id, message_id)
		except Exception:
			log.debug("Failed to bind message ref for preview %s", token, exc_info=True)

	def get(self, token: str) -> PreviewEntry | None:
		entry = self._entries.get(token)
		if entry is None:
			return None
		if time.monotonic() - entry.created_at > self._ttl:
			del self._entries[token]
			return None
		self._entries.move_to_end(token)
		return entry

	async def get_async(self, token: str) -> PreviewEntry | None:
		entry = self.get(token)
		if entry is not None or self._db is None:
			return entry
		row = await self._db.get_preview_entry(token)
		if row is None:
			return None
		image_bytes, title, description, site_name, target_url, _created_wall = row
		entry = PreviewEntry(
			token=token,
			image_bytes=image_bytes,
			title=title,
			description=description,
			target_url=target_url,
			created_at=time.monotonic(),
			site_name=site_name,
		)
		while len(self._entries) >= self._max_size:
			self._entries.popitem(last=False)
		self._entries[token] = entry
		return entry

	def build_preview_url(self, token: str) -> str:
		return f"{self._base_url}/p/{token}"

	def build_image_url(self, token: str, image_bytes: bytes | None = None) -> str:
		raw = image_bytes
		if raw is None:
			entry = self._entries.get(token)
			if entry is not None:
				raw = entry.image_bytes
		ext = detect_preview_image_meta(raw)[1] if raw is not None else "png"
		return f"{self._base_url}/p/{token}.{ext}"

	def _prune_expired(self, now: float) -> None:
		expired = [k for k, v in self._entries.items() if now - v.created_at > self._ttl]
		for k in expired:
			del self._entries[k]


def _truncate_og(text: str, limit: int = 76) -> str:
	lines = (text or "").splitlines()
	first_line = " ".join(lines[0].split()) if lines else ""
	if len(first_line) <= limit:
		return first_line
	cut = first_line[:limit].rstrip()
	if " " in cut and len(cut) > 20:
		cut = cut.rsplit(" ", 1)[0].rstrip()
	return f"{cut}..."


def build_event_og_metadata(event: BaseEvent, tr: Translator) -> tuple[str, str]:
	"""Return concise ``(site_name, title)`` OpenGraph metadata for ``link_preview``."""
	spec = EVENTS.get(event)
	if spec is not None and spec.build_og_metadata is not None:
		return spec.build_og_metadata(event, tr)
	if isinstance(event, NoticeEvent):
		site = event.site_name or event.source
		fallback = event.target.label if event.target is not None else site
		title = _truncate_og(event.og_title or event.title or fallback, 76)
		return site, title
	if not hasattr(event, "repository"):
		site = event_source_name(event)
		return site, _truncate_og(str(getattr(event, "title", "") or site), 76)
	site = event.repository
	if isinstance(event, PushEvent):
		if len(event.commits) == 1:
			commit = event.commits[0]
			sha = (commit.sha or event.after_sha)[:8]
			msg = _truncate_og(commit.message, 76)
			if msg and sha and _is_real_sha(sha):
				return site, f"{msg} ({sha})"
			return site, msg or sha or event.repository
		count_label = tr.plural("commit", len(event.commits))
		sha = event.after_sha[:8] if _is_real_sha(event.after_sha) else ""
		first_msg = _truncate_og(event.commits[0].message, 52) if event.commits else ""
		head = f"{count_label} ({event.branch})" if event.branch else count_label
		if first_msg and sha:
			return site, f"{head}: {first_msg} ({sha})"
		if first_msg:
			return site, f"{head}: {first_msg}"
		return site, f"{head} ({sha})" if sha else head
	if isinstance(event, PullRequestEvent):
		title = _truncate_og(event.title, 76)
		return site, f"{title} (#{event.number})" if title else f"#{event.number}"
	if isinstance(event, CommentEvent):
		body = _truncate_og(event.body, 64)
		ctx = f"#{event.context_ref}" if event.context_type == "pull_request" else event.context_ref[:8]
		author = f"@{event.author.username}" if event.author.username else ""
		prefix = f"{author}: " if author else ""
		suffix = f" ({ctx})" if ctx else ""
		return site, f"{prefix}{body}{suffix}".strip() or event.repository
	if isinstance(event, ReleaseEvent):
		prefix = "[Pre-release] " if event.prerelease else ""
		if event.name and event.name != event.tag:
			return site, f"{prefix}{_truncate_og(event.name, 64)} ({event.tag})"
		return site, f"{prefix}{event.tag or event.repository}"
	if isinstance(event, CIStatusEvent):
		status_map = {"success": "passed", "failure": "failed", "pending": "running", "canceled": "canceled"}
		status_key = status_map.get(event.status, "running")
		status_text = tr.t(f"cards.ci.{status_key}")
		branch = f" ({event.branch})" if event.branch else ""
		return site, f"{status_text}: {event.pipeline_name}{branch}"
	return site, event.repository


def build_event_og_title(event: RepositoryEvent, tr: Translator) -> str:
	"""Build a native GitHub/GitLab-style og:title summarizing the event for link_preview."""
	return build_event_og_metadata(event, tr)[1]


def png_to_webp_sticker(image_bytes: bytes) -> bytes:
	"""Convert a rendered PNG card into a Telegram-compliant static WebP sticker (max 512px)."""
	img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
	max_dim = max(img.width, img.height)
	if max_dim > 512:
		scale = 512.0 / max_dim
		new_w = max(1, round(img.width * scale))
		new_h = max(1, round(img.height * scale))
		img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
	out = io.BytesIO()
	img.save(out, format="WEBP", quality=90, method=4)
	return out.getvalue()


_PING_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{2,32}$")
_PING_SPLIT_RE = re.compile(r"[\s,;]+")


def parse_event_pings(raw: str) -> dict[str, list[str]]:
	"""Parse stored JSON ``{event_key: ['@user', ...]}`` safely."""
	text = (raw or "").strip()
	if not text or text == "{}":
		return {}
	try:
		data = json.loads(text)
	except (json.JSONDecodeError, TypeError):
		return {}
	if not isinstance(data, dict):
		return {}
	out: dict[str, list[str]] = {}
	for k, v in data.items():
		key = str(k).strip().lower()
		if not key or not isinstance(v, list):
			continue
		handles: list[str] = []
		seen: set[str] = set()
		for item in v:
			clean = str(item).strip().lstrip("@")
			if not clean or not _PING_HANDLE_RE.match(clean):
				continue
			low = clean.lower()
			if low in seen:
				continue
			seen.add(low)
			handles.append(f"@{clean}")
		if handles:
			out[key] = handles
	return out


def serialize_event_pings(pings: dict[str, list[str]]) -> str:
	"""Serialize ``{event_key: ['@user', ...]}`` deterministically without empty entries."""
	cleaned: dict[str, list[str]] = {}
	for k, v in sorted(pings.items()):
		key = str(k).strip().lower()
		if not key or not v:
			continue
		seen: set[str] = set()
		handles: list[str] = []
		for item in v:
			clean = str(item).strip().lstrip("@")
			if not clean or not _PING_HANDLE_RE.match(clean):
				continue
			low = clean.lower()
			if low not in seen:
				seen.add(low)
				handles.append(f"@{clean}")
		if handles:
			cleaned[key] = handles
	return json.dumps(cleaned, ensure_ascii=False) if cleaned else "{}"


def normalize_ping_handles(raw_text: str) -> list[str]:
	"""Extract deduplicated ``@username`` handles from free-form user input."""
	handles: list[str] = []
	seen: set[str] = set()
	for tok in _PING_SPLIT_RE.split((raw_text or "").strip()):
		clean = tok.strip().lstrip("@")
		if not clean or not _PING_HANDLE_RE.match(clean):
			continue
		low = clean.lower()
		if low not in seen:
			seen.add(low)
			handles.append(f"@{clean}")
	return handles


def resolve_subscription_event_pings(event_pings_raw: str, event_type: str) -> list[str]:
	"""Return deduplicated handles configured for ``all`` plus *event_type* on a binding."""
	pings = parse_event_pings(event_pings_raw)
	if not pings:
		return []
	ev_key = (event_type or "").strip().lower()
	merged: list[str] = []
	seen: set[str] = set()
	for key in ("all", ev_key):
		for handle in pings.get(key, ()):
			low = handle.lower()
			if low not in seen:
				seen.add(low)
				merged.append(handle)
	return merged


def resolve_event_mentions(event: BaseEvent, user_map: dict[str, str]) -> list[str]:
	"""Map requested reviewers, `@mentions` in comments, and CI breakers via `git_login -> @tg`."""
	if not user_map:
		return []
	spec = EVENTS.get(event)
	if spec is not None and spec.resolve_mentions is not None:
		return list(spec.resolve_mentions(event, user_map))
	candidates: list[str] = []
	self_login = ""
	if isinstance(event, PullRequestEvent):
		self_login = event.author.username.lower()
		candidates.extend(event.requested_reviewers)
	elif isinstance(event, CommentEvent):
		self_login = event.author.username.lower()
		if event.reply_to_author and event.reply_to_author.username:
			candidates.append(event.reply_to_author.username)
		candidates.extend(_MENTION_LOGIN_RE.findall(event.body or ""))
	elif isinstance(event, CIStatusEvent):
		if event.status == "failure" and event.trigger_actor:
			candidates.append(event.trigger_actor)

	pings: list[str] = []
	seen: set[str] = set()
	for login in candidates:
		norm = login.strip().lstrip("@").lower()
		if not norm or norm == self_login:
			continue
		mapped = user_map.get(norm)
		if mapped and mapped.lower() not in seen:
			seen.add(mapped.lower())
			pings.append(mapped)
	return pings


def resolve_disable_notification(silent_mode: str, event: BaseEvent, *, has_mentions: bool = False) -> bool:
	"""Decide whether Telegram `disable_notification` should silence this delivery."""
	if silent_mode == "always":
		return True
	if silent_mode == "never":
		return False
	if has_mentions:
		return False
	spec = EVENTS.get(event)
	if spec is not None and spec.is_silent is not None:
		return bool(spec.is_silent(silent_mode, event, has_mentions))
	if isinstance(event, NoticeEvent):
		return bool(event.silent)
	main_branches = ("main", "master", "prod", "production")
	if isinstance(event, ReleaseEvent):
		return bool(event.prerelease)
	if isinstance(event, PushEvent):
		is_main = event.branch in main_branches or event.branch.startswith("release/")
		return not (event.forced or is_main)
	if isinstance(event, CIStatusEvent):
		is_main = not event.branch or event.branch in main_branches or event.branch.startswith("release/")
		return not (event.status == "failure" and is_main)
	if isinstance(event, PullRequestEvent):
		return bool(event.draft or event.action == "closed")
	return True


def _plain_link(label: str, href: str) -> str:
	esc = escape(label)
	return f'<a href="{escape(href)}">{esc}</a>' if href else esc


def _build_link_preview_summary(event: BaseEvent, tr: Translator | None = None) -> str:
	"""Format repo, branch, and comparison links for the mandatory `link_preview` message text line."""
	spec = EVENTS.get(event)
	if spec is not None and spec.build_link_preview_summary is not None:
		return str(spec.build_link_preview_summary(event, tr) or "")
	if isinstance(event, NoticeEvent):
		label = event.site_name or event.source
		return _plain_link(label, event.url) if event.url else escape(label)
	if not hasattr(event, "repository") or not hasattr(event, "platform"):
		return ""
	base = _repo_base_url(event)
	if not base:
		return ""
	is_gl = event.platform == "gitlab"
	repo_part = _plain_link(event.repository, base) if event.repository else ""

	def _with_repo(tail: str) -> str:
		if repo_part and tail:
			return f"{repo_part}, {tail}"
		return repo_part or tail

	if isinstance(event, PushEvent):
		branch_part = _plain_link(event.branch, _branch_url(base, is_gl, event.branch)) if event.branch else ""
		compare_part = ""
		if _is_real_sha(event.before_sha) and _is_real_sha(event.after_sha) and event.before_sha != event.after_sha:
			label = f"{event.before_sha[:8]}...{event.after_sha[:8]}"
			compare_part = _plain_link(label, _compare_url(base, is_gl, event.before_sha, event.after_sha))
		parts: list[str] = []
		if branch_part and compare_part:
			parts.append(f"{branch_part} ({compare_part})")
		elif branch_part or compare_part:
			parts.append(branch_part or compare_part)
		seen_prs: set[int] = set()
		for c in event.commits:
			for pr_num in c.associated_prs:
				if pr_num not in seen_prs and len(seen_prs) < 3:
					seen_prs.add(pr_num)
					parts.append(_plain_link(f"#{pr_num}", _pr_url(base, is_gl, pr_num)))
		if not parts and compare_part:
			return _with_repo(compare_part)
		return _with_repo(", ".join(parts))

	if isinstance(event, PullRequestEvent):
		src = _plain_link(event.source_branch, _branch_url(base, is_gl, event.source_branch)) if event.source_branch else ""
		dst = _plain_link(event.target_branch, _branch_url(base, is_gl, event.target_branch)) if event.target_branch else ""
		branch_str = f"{src} → {dst}" if (src and dst) else (src or dst)
		diff_part = ""
		if event.number:
			diff_url = f"{_pr_url(base, is_gl, event.number)}/{'diffs' if is_gl else 'files'}"
			diff_lbl = tr.t("cards.actions.compare") if tr is not None else "🔍"
			diff_part = _plain_link(diff_lbl, diff_url)
		if branch_str and diff_part:
			return _with_repo(f"{branch_str} {diff_part}")
		return _with_repo(branch_str or diff_part)

	if isinstance(event, CommentEvent):
		parts = []
		if event.context_branch:
			parts.append(_plain_link(event.context_branch, _branch_url(base, is_gl, event.context_branch)))
		if event.context_ref:
			if event.context_type == "pull_request":
				parts.append(_plain_link(f"#{event.context_ref}", _pr_url(base, is_gl, event.context_ref)))
			elif _is_real_sha(event.context_ref):
				parts.append(_plain_link(event.context_ref[:8], _commit_url(base, is_gl, event.context_ref)))
		return _with_repo(", ".join(parts))

	if isinstance(event, ReleaseEvent):
		branch_part = _plain_link(event.branch, _branch_url(base, is_gl, event.branch)) if event.branch else ""
		commit_part = _plain_link(event.commit_sha[:8], _commit_url(base, is_gl, event.commit_sha)) if _is_real_sha(event.commit_sha) else ""
		if branch_part and commit_part:
			return _with_repo(f"{branch_part} ({commit_part})")
		return _with_repo(branch_part or commit_part)

	if isinstance(event, CIStatusEvent):
		parts = []
		if event.branch:
			parts.append(_plain_link(event.branch, _branch_url(base, is_gl, event.branch)))
		if event.context_ref:
			if event.context_type == "pull_request":
				parts.append(_plain_link(f"#{event.context_ref}", _pr_url(base, is_gl, event.context_ref)))
			elif _is_real_sha(event.context_ref):
				parts.append(_plain_link(event.context_ref[:8], _commit_url(base, is_gl, event.context_ref)))
		return _with_repo(", ".join(parts))

	return repo_part


def build_link_preview_message(
	preview_url: str,
	*,
	event: BaseEvent | None = None,
	tr: Translator | None = None,
	mentions: list[str] | tuple[str, ...] = (),
) -> tuple[str, LinkPreviewOptions]:
	"""Build compact branch/compare link text + large Telegram LinkPreviewOptions."""
	summary = _build_link_preview_summary(event, tr) if event is not None else ""
	body_line = summary or f'<a href="{escape(preview_url)}">&#8288;</a>'
	ping_tail = f"\n🔔 {' '.join(escape(m) for m in mentions)}" if mentions else ""
	text = f"{body_line}{ping_tail}"
	options = LinkPreviewOptions(
		is_disabled=False,
		url=preview_url,
		prefer_large_media=True,
		show_above_text=True,
	)
	return text, options


def _link_or_code(text: str, href: str) -> str:
	"""Format a clickable hyperlink when *href* is set (Telegram drops links nested with `<code>`)."""
	esc = escape(text)
	return f'<a href="{escape(href)}">{esc}</a>' if href else f"<code>{esc}</code>"


def build_event_text_message(
	event: BaseEvent,
	tr: Translator,
	*,
	mentions: list[str] | tuple[str, ...] = (),
) -> str:
	"""Format a clean compact Telegram HTML text notification with clickable code links and no italics."""
	spec = EVENTS.get(event)
	if spec is not None and spec.build_text_message is not None:
		return str(spec.build_text_message(event, tr, mentions=mentions))
	if isinstance(event, NoticeEvent):
		lines: list[str] = []
		head = f"{event.emoji} <b>{escape(event.source)}</b>" if event.emoji else f"<b>{escape(event.source)}</b>"
		if event.header_tag:
			head += f", <code>{escape(event.header_tag)}</code>"
		lines.append(head)
		headline = event.title or (event.target.label if event.target is not None else "")
		if headline:
			title_esc = escape(headline)
			lines.append(f'<a href="{escape(event.url)}">{title_esc}</a>' if event.url else title_esc)
		if event.target is not None and event.target.sublabel and headline == event.target.label:
			lines.append(escape(event.target.sublabel))
		if event.body:
			lines.append(escape(_truncate_og(event.body, 320)))
		for label, value in event.meta_lines:
			lines.append(f"<b>{escape(label)}:</b> {escape(value)}")
		if event.note:
			lines.append(escape(event.note))
		if mentions:
			lines.append(f"🔔 {' '.join(escape(m) for m in mentions)}")
		return "\n".join(lines)
	if not hasattr(event, "repository") or not hasattr(event, "platform"):
		fallback_title = str(getattr(event, "title", "") or event_scope_label(event))
		url = build_event_url(event)
		lines = [f'<a href="{escape(url)}">{escape(fallback_title)}</a>' if url else escape(fallback_title)]
		if mentions:
			lines.append(f"🔔 {' '.join(escape(m) for m in mentions)}")
		return "\n".join(lines)
	url = build_event_url(event)
	base = _repo_base_url(event)
	is_gl = event.platform == "gitlab"
	repo_esc = escape(event.repository)
	lines: list[str] = []

	if isinstance(event, PushEvent):
		branch_url = _branch_url(base, is_gl, event.branch) if base and event.branch else ""
		branch_part = f", {_link_or_code(event.branch, branch_url)}" if event.branch else ""
		lines.append(f"📦 <b>{repo_esc}</b>{branch_part}")
		action = tr.t("cards.push.force_pushed" if event.forced else "cards.push.pushed")
		if len(event.commits) == 1:
			c = event.commits[0]
			raw_sha = c.sha or event.after_sha
			sha8 = raw_sha[:8]
			commit_url = url or (_commit_url(base, is_gl, raw_sha) if base and _is_real_sha(raw_sha) else "")
			sha_badge = _link_or_code(sha8, commit_url if _is_real_sha(raw_sha) else "")
			headline = escape(c.message or sha8)
			if url:
				lines.append(f'<a href="{escape(url)}">{headline}</a> ({sha_badge})')
			else:
				lines.append(f"{headline} ({sha_badge})")
			lines.append(f"{escape(c.author.display_name)} {escape(action)}")
		else:
			lines.append(f"{escape(event.sender.display_name)} {escape(action)}, {tr.plural('commit', len(event.commits))}")
			for c in event.commits[:5]:
				c_url = _commit_url(base, is_gl, c.sha) if base and _is_real_sha(c.sha) else url
				lines.append(f"• {_link_or_code(c.sha[:8], c_url)} {escape(c.message)}")
			if len(event.commits) > 5:
				lines.append(tr.t("cards.push.more_commits", count=len(event.commits) - 5))
	elif isinstance(event, PullRequestEvent):
		act_key = "draft" if (event.draft and event.action == "opened") else event.action
		action_txt = tr.t(f"cards.pr.{act_key}")
		src_url = _branch_url(base, is_gl, event.source_branch) if base and event.source_branch else ""
		dst_url = _branch_url(base, is_gl, event.target_branch) if base and event.target_branch else ""
		lines.append(
			f"🔀 <b>{repo_esc}</b>, {_link_or_code(event.source_branch, src_url)} → {_link_or_code(event.target_branch, dst_url)}"
		)
		title_esc = escape(event.title)
		link_txt = f'<a href="{escape(url)}">#{event.number} {title_esc}</a>' if url else f"#{event.number} {title_esc}"
		lines.append(f"{link_txt} — {escape(event.author.display_name)} {escape(action_txt)}")
	elif isinstance(event, CommentEvent):
		ctx_ref = f"#{event.context_ref}" if event.context_type == "pull_request" else event.context_ref[:8]
		ctx_url = (
			(_pr_url(base, is_gl, event.context_ref) if event.context_type == "pull_request" else _commit_url(base, is_gl, event.context_ref))
			if base and event.context_ref
			else url
		)
		br_url = _branch_url(base, is_gl, event.context_branch) if base and event.context_branch else ""
		br = f", {_link_or_code(event.context_branch, br_url)}" if event.context_branch else ""
		lines.append(f"💬 <b>{repo_esc}</b>, {_link_or_code(ctx_ref, ctx_url)}{br}")
		if event.context_title:
			ctx_title_esc = escape(event.context_title)
			title_href = url or ctx_url
			lines.append(f'<a href="{escape(title_href)}">{ctx_title_esc}</a>' if title_href else ctx_title_esc)
		snippet = escape(_truncate_og(event.body, 220))
		lines.append(f"<b>{escape(event.author.display_name)}:</b> {snippet}")
	elif isinstance(event, ReleaseEvent):
		rel_lbl = tr.t("cards.release.prerelease" if event.prerelease else "cards.release.released")
		lines.append(f"🚀 <b>{repo_esc}</b>, {_link_or_code(event.tag, url)}")
		title_esc = escape(event.name or event.tag)
		title_part = f'<a href="{escape(url)}">{title_esc}</a>' if url else title_esc
		lines.append(f"{title_part} — {escape(event.author.display_name)} {escape(rel_lbl)}")
	elif isinstance(event, CIStatusEvent):
		s_map = {"success": "passed", "failure": "failed", "pending": "running", "canceled": "canceled"}
		status_txt = tr.t(f"cards.ci.{s_map.get(event.status, 'running')}")
		icon = {"success": "✅", "failure": "❌", "canceled": "⏹", "pending": "⏳"}.get(event.status, "⏳")
		br_url = _branch_url(base, is_gl, event.branch) if base and event.branch else ""
		br = f", {_link_or_code(event.branch, br_url)}" if event.branch else ""
		ctx_part = ""
		if event.context_ref:
			ref_lbl = f"#{event.context_ref}" if event.context_type == "pull_request" else event.context_ref[:8]
			ref_url = (
				(_pr_url(base, is_gl, event.context_ref) if event.context_type == "pull_request" else _commit_url(base, is_gl, event.context_ref))
				if base
				else ""
			)
			ctx_part = f", {_link_or_code(ref_lbl, ref_url)}"
		lines.append(f"{icon} <b>{repo_esc}</b>{br}{ctx_part}")
		pipe_part = f'<a href="{escape(url)}">{escape(event.pipeline_name)}</a>' if url else escape(event.pipeline_name)
		lines.append(f"{pipe_part} — {escape(status_txt)}")

	if mentions:
		lines.append(f"🔔 {' '.join(escape(m) for m in mentions)}")
	return "\n".join(lines)


def _call_with_supported_kwargs(method, *args, **kwargs):
	"""Pass optional Bot kwargs (`message_thread_id`, `disable_notification`, `caption`, etc.) if accepted."""
	try:
		sig = inspect.signature(method)
		accepts_var = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
		if accepts_var:
			filtered = {k: v for k, v in kwargs.items() if v is not None}
		else:
			filtered = {k: v for k, v in kwargs.items() if v is not None and k in sig.parameters}
	except (TypeError, ValueError):
		filtered = {k: v for k, v in kwargs.items() if v is not None}
	return method(*args, **filtered)


async def _edit_telegram_card(
	bot: Bot,
	chat_id: int,
	message_id: int,
	image_bytes: bytes,
	event: RepositoryEvent,
	reply_markup: InlineKeyboardMarkup | None,
	tr: Translator,
	*,
	link_preview: bool = False,
	preview_store: PreviewStore | None = None,
	delivery_mode: str | None = None,
	mentions: list[str] | tuple[str, ...] = (),
) -> None:
	mode = delivery_mode or ("link_preview" if link_preview else "photo")
	if mode == "text":
		text = build_event_text_message(event, tr, mentions=mentions)
		await bot.edit_message_text(
			chat_id=chat_id,
			message_id=message_id,
			text=text,
			link_preview_options=LinkPreviewOptions(is_disabled=True),
			reply_markup=reply_markup,
		)
		return
	if mode == "sticker":
		return
	if mode == "link_preview" and preview_store is not None:
		og_site, og_title = build_event_og_metadata(event, tr)
		token = await preview_store.put_async(
			image_bytes,
			title=og_title,
			site_name=og_site,
			target_url=build_event_url(event),
		)
		text, lp_opts = build_link_preview_message(
			preview_store.build_preview_url(token),
			event=event,
			tr=tr,
			mentions=mentions,
		)
		await bot.edit_message_text(
			chat_id=chat_id,
			message_id=message_id,
			text=text,
			link_preview_options=lp_opts,
			reply_markup=reply_markup,
		)
		await preview_store.bind_message(token, chat_id, message_id)
		return

	media = InputMediaPhoto(media=BufferedInputFile(image_bytes, filename="event.png"))
	await bot.edit_message_media(
		chat_id=chat_id,
		message_id=message_id,
		media=media,
		reply_markup=reply_markup,
	)


@dataclass
class _DiffEntry:
	event: PushEvent
	avatars: dict[str, object]
	lang: str
	tail_seed: int
	collapsed_png: bytes
	link_preview: bool = False
	show_buttons: bool = True
	min_size_mode: str = "auto"
	expanded_pages: dict[int, bytes] = field(default_factory=dict)
	file_index: int = 0
	pinned: bool = False
	expanded: bool = False
	timer_task: asyncio.Task | None = None
	lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _parse_commit_url_str(url: str) -> tuple[str, str, str] | None:
	if not url:
		return None
	gitlab_host = (urlsplit(GITLAB_URL).hostname or "gitlab.com").lower()
	parsed = urlsplit(url)
	host = (parsed.hostname or "").lower()
	path = parsed.path.strip("/")
	if host == "github.com":
		if "/commit/" in parsed.path:
			repo_part, sha_part = path.split("/commit/", 1)
			sha = sha_part.split("/", 1)[0]
			if "/" in repo_part and sha:
				return "github", repo_part, sha
		if "/compare/" in parsed.path:
			repo_part, cmp_part = path.split("/compare/", 1)
			if "..." in cmp_part:
				after_sha = cmp_part.split("...", 1)[1].split("/", 1)[0]
				if "/" in repo_part and _is_real_sha(after_sha):
					return "github", repo_part, after_sha
	if host == gitlab_host or host == "gitlab.com" or "/-/commit/" in parsed.path or "/-/compare/" in parsed.path:
		if "/-/commit/" in parsed.path:
			repo_part, sha_part = path.split("/-/commit/", 1)
			sha = sha_part.split("/", 1)[0]
			if "/" in repo_part and sha:
				return "gitlab", repo_part, sha
		if "/-/compare/" in parsed.path:
			repo_part, cmp_part = path.split("/-/compare/", 1)
			if "..." in cmp_part:
				after_sha = cmp_part.split("...", 1)[1].split("/", 1)[0]
				if "/" in repo_part and _is_real_sha(after_sha):
					return "gitlab", repo_part, after_sha
	return None


def _parse_commit_url_for_fallback(
	reply_markup: InlineKeyboardMarkup | None,
	entities: tuple | list = (),
) -> tuple[str, str, str] | None:
	"""Extract ``(platform, repository, commit_sha)`` from inline keyboard or text_link entities."""
	if reply_markup is not None:
		for row in reply_markup.inline_keyboard:
			for btn in row:
				res = _parse_commit_url_str(btn.url or "")
				if res is not None:
					return res
	for ent in (entities or ()):
		res = _parse_commit_url_str(str(getattr(ent, "url", "") or ""))
		if res is not None:
			return res
	return None


class SingleDiffController:
	"""Manage 30-second single-commit diff expansion with SQLite + API persistence."""

	def __init__(
		self,
		max_entries: int = DIFF_STATE_MAX_SIZE,
		auto_collapse_seconds: float = DIFF_TOGGLE_DURATION_SECONDS,
		preview_store: PreviewStore | None = None,
		db: Database | None = None,
		avatar_cache: AvatarCache | None = None,
	):
		self._max_entries = max_entries
		self._auto_collapse_seconds = auto_collapse_seconds
		self._preview_store = preview_store
		self._db = db
		self._avatar_cache = avatar_cache
		self._entries: OrderedDict[tuple[int, int], _DiffEntry] = OrderedDict()

	def register(
		self,
		chat_id: int,
		message_id: int,
		event: PushEvent,
		avatars: dict[str, object],
		lang: str,
		tail_seed: int,
		collapsed_png: bytes,
		*,
		link_preview: bool = False,
		min_size_mode: str = "auto",
	) -> None:
		key = (chat_id, message_id)
		if key in self._entries:
			old = self._entries.pop(key)
			if old.timer_task and not old.timer_task.done():
				old.timer_task.cancel()

		while len(self._entries) >= self._max_entries:
			_, evicted = self._entries.popitem(last=False)
			if evicted.timer_task and not evicted.timer_task.done():
				evicted.timer_task.cancel()

		self._entries[key] = _DiffEntry(
			event=event,
			avatars=avatars,
			lang=lang,
			tail_seed=tail_seed,
			collapsed_png=collapsed_png,
			link_preview=link_preview,
			min_size_mode=min_size_mode,
		)

	async def persist(
		self,
		chat_id: int,
		message_id: int,
		event: PushEvent,
		lang: str,
		tail_seed: int,
		*,
		link_preview: bool = False,
		min_size_mode: str = DEFAULT_CARD_SIZE_MODE,
	) -> None:
		"""Persist diff payload in SQLite so toggling still works after bot restarts."""
		if self._db is None:
			return
		try:
			payload_json = json.dumps(push_event_to_dict(event), ensure_ascii=False)
			await self._db.save_diff_card(
				chat_id, message_id, payload_json, lang, tail_seed,
				link_preview=link_preview, min_size_mode=min_size_mode,
			)
		except Exception:
			log.debug("Failed to persist diff card (%d, %d)", chat_id, message_id, exc_info=True)

	def get(self, chat_id: int, message_id: int) -> _DiffEntry | None:
		entry = self._entries.get((chat_id, message_id))
		if entry is not None:
			self._entries.move_to_end((chat_id, message_id))
		return entry

	async def _resolve_avatars(self, event: PushEvent) -> dict[str, object]:
		if self._avatar_cache is None:
			return {}
		avatar_info = collect_avatar_info(event)
		avatars: dict[str, object] = {}
		for username, (url, fallback_url) in avatar_info.items():
			avatars[username] = await self._avatar_cache.get(
				username, url, platform=event.platform, fallback_url=fallback_url,
			)
		return avatars

	async def _safe_resolve_avatars(self, event: PushEvent) -> dict[str, object]:
		try:
			return await self._resolve_avatars(event)
		except Exception:
			log.debug("Failed to resolve avatars during diff hydration", exc_info=True)
			return {}

	async def _load_or_recover_entry(
		self,
		chat_id: int,
		message_id: int,
		reply_markup: InlineKeyboardMarkup | None,
		*,
		entities: tuple | list = (),
	) -> _DiffEntry | None:
		if self._db is not None:
			row = await self._db.get_diff_card(chat_id, message_id)
			if row is not None:
				event_json, lang, tail_seed, link_preview, min_size_mode = row
				try:
					event = push_event_from_dict(json.loads(event_json))
					avatars = await self._safe_resolve_avatars(event)
					collapsed_png = render_event(
						event, avatars, tail_rng=random.Random(tail_seed), lang=lang, show_diff=False,
						min_size_mode=min_size_mode,
					)
					self.register(
						chat_id, message_id, event, avatars, lang, tail_seed, collapsed_png,
						link_preview=link_preview, min_size_mode=min_size_mode,
					)
					return self.get(chat_id, message_id)
				except Exception:
					log.warning("Failed to hydrate persisted diff card (%d, %d)", chat_id, message_id, exc_info=True)

		parsed_target = _parse_commit_url_for_fallback(reply_markup, entities)
		if parsed_target is None and self._db is not None:
			ctx = await self._db.find_delivered_context_by_message(chat_id, message_id)
			if ctx is not None and ctx[2] == "commit" and _is_real_sha(ctx[3]):
				parsed_target = (ctx[0], ctx[1], ctx[3])

		if parsed_target is not None:
			platform, repo_name, sha = parsed_target
			adapter = get_platform(platform)
			if adapter is not None:
				fetched = await adapter.fetch_commit(repo_name, sha)
				if fetched is not None and fetched.commits:
					avatars = await self._safe_resolve_avatars(fetched)
					lang = DEFAULT_LANGUAGE
					card_size = DEFAULT_CARD_SIZE_MODE
					is_lp = False
					if self._db is not None:
						for r, sub in await self._db.get_subscriptions_for_chat(chat_id):
							if r.platform == platform and (
								r.full_name.lower() == repo_name.lower()
								or (r.full_name.endswith("/*") and repo_name.lower().startswith(r.full_name[:-1].lower()))
							):
								lang = sub.lang or DEFAULT_LANGUAGE
								card_size = sub.card_size or DEFAULT_CARD_SIZE_MODE
								is_lp = (sub.delivery_mode == "link_preview")
								break
					tail_seed = hash((chat_id, message_id)) & 0x7FFFFFFF
					collapsed_png = render_event(
						fetched, avatars, tail_rng=random.Random(tail_seed), lang=lang, show_diff=False,
						min_size_mode=card_size,
					)
					self.register(
						chat_id, message_id, fetched, avatars, lang, tail_seed, collapsed_png,
						link_preview=is_lp, min_size_mode=card_size,
					)
					await self.persist(
						chat_id, message_id, fetched, lang, tail_seed,
						link_preview=is_lp, min_size_mode=card_size,
					)
					return self.get(chat_id, message_id)
		return None

	async def toggle(
		self,
		bot: Bot,
		chat_id: int,
		message_id: int,
		*,
		reply_markup: InlineKeyboardMarkup | None = None,
		entities: tuple | list = (),
	) -> bool | None:
		"""Toggle between commit description and diff snippet; return new expanded state or None."""
		return await self.handle_action(
			bot, chat_id, message_id, "toggle", reply_markup=reply_markup, entities=entities,
		)

	async def _refresh_commit_patches_if_missing(self, chat_id: int, message_id: int, entry: _DiffEntry) -> None:
		if not (entry.event.commits and entry.event.commits[0].files):
			return
		if any(parse_hunk_preview(f.patch) is not None for f in entry.event.commits[0].files):
			return
		adapter = get_platform(entry.event.platform)
		commit_sha = entry.event.commits[0].sha or entry.event.after_sha
		if adapter is None or not commit_sha:
			return
		refreshed = await adapter.fetch_commit(entry.event.repository, commit_sha)
		if refreshed and refreshed.commits and any(parse_hunk_preview(f.patch) is not None for f in refreshed.commits[0].files):
			entry.event.commits[0].files = refreshed.commits[0].files
			entry.event.commits[0].additions = refreshed.commits[0].additions or entry.event.commits[0].additions
			entry.event.commits[0].deletions = refreshed.commits[0].deletions or entry.event.commits[0].deletions
			entry.expanded_pages.clear()
			await self.persist(
				chat_id, message_id, entry.event, entry.lang, entry.tail_seed,
				link_preview=entry.link_preview, min_size_mode=entry.min_size_mode,
			)

	def _render_diff_page(self, entry: _DiffEntry) -> tuple[bytes, int]:
		patchable_total = count_patchable_files(entry.event.commits[0]) if entry.event.commits else 0
		page_idx = (entry.file_index % patchable_total) if patchable_total > 0 else 0
		entry.file_index = page_idx
		cached = entry.expanded_pages.get(page_idx)
		if cached is None:
			cached = render_event(
				entry.event,
				entry.avatars,
				tail_rng=random.Random(entry.tail_seed),
				lang=entry.lang,
				show_diff=True,
				diff_file_index=page_idx,
				min_size_mode=entry.min_size_mode,
			)
			entry.expanded_pages[page_idx] = cached
		return cached, patchable_total

	async def handle_action(
		self,
		bot: Bot,
		chat_id: int,
		message_id: int,
		action: str = "toggle",
		*,
		reply_markup: InlineKeyboardMarkup | None = None,
		entities: tuple | list = (),
	) -> bool | None:
		"""Handle `toggle`, `prev`, `next`, or `pin` diff actions cleanly."""
		entry = self.get(chat_id, message_id)
		if entry is None:
			entry = await self._load_or_recover_entry(chat_id, message_id, reply_markup, entities=entities)
		if entry is None:
			return None

		async with entry.lock:
			if entry.timer_task and not entry.timer_task.done():
				entry.timer_task.cancel()
			entry.timer_task = None

			tr = get_translator(entry.lang)
			if action == "toggle":
				if entry.expanded:
					entry.expanded = False
					entry.pinned = False
				else:
					await self._refresh_commit_patches_if_missing(chat_id, message_id, entry)
					entry.expanded = True
					entry.file_index = 0
			elif action in ("prev", "next"):
				await self._refresh_commit_patches_if_missing(chat_id, message_id, entry)
				total = count_patchable_files(entry.event.commits[0]) if entry.event.commits else 0
				if total > 1:
					delta = -1 if action == "prev" else 1
					entry.file_index = (entry.file_index + delta) % total
				entry.expanded = True
			elif action == "pin":
				if not entry.expanded:
					await self._refresh_commit_patches_if_missing(chat_id, message_id, entry)
					entry.expanded = True
					entry.pinned = True
				else:
					entry.pinned = not entry.pinned

			if entry.expanded:
				media_bytes, diff_total = self._render_diff_page(entry)
				reply_markup_out = build_event_keyboard(
					entry.event,
					tr,
					diff_expanded=True,
					omit_primary_url=entry.link_preview,
					link_preview=entry.link_preview,
					show_buttons=entry.show_buttons,
					diff_page=entry.file_index,
					diff_total=diff_total,
					diff_pinned=entry.pinned,
				)
				if action == "pin":
					try:
						await bot.edit_message_reply_markup(
							chat_id=chat_id, message_id=message_id, reply_markup=reply_markup_out,
						)
					except TelegramBadRequest as exc:
						if "message is not modified" not in str(exc).lower():
							await _edit_telegram_card(
								bot, chat_id, message_id, media_bytes, entry.event,
								reply_markup_out, tr, link_preview=entry.link_preview,
								preview_store=self._preview_store,
							)
				else:
					await _edit_telegram_card(
						bot,
						chat_id,
						message_id,
						media_bytes,
						entry.event,
						reply_markup_out,
						tr,
						link_preview=entry.link_preview,
						preview_store=self._preview_store,
					)
				if not entry.pinned:
					entry.timer_task = asyncio.create_task(
						self._auto_collapse_after(bot, chat_id, message_id, entry)
					)
			else:
				reply_markup_out = build_event_keyboard(
					entry.event,
					tr,
					diff_expanded=False,
					omit_primary_url=entry.link_preview,
					link_preview=entry.link_preview,
					show_buttons=entry.show_buttons,
				)
				await _edit_telegram_card(
					bot,
					chat_id,
					message_id,
					entry.collapsed_png,
					entry.event,
					reply_markup_out,
					tr,
					link_preview=entry.link_preview,
					preview_store=self._preview_store,
				)
			return entry.expanded

	async def _auto_collapse_after(
		self,
		bot: Bot,
		chat_id: int,
		message_id: int,
		entry: _DiffEntry,
	) -> None:
		try:
			await asyncio.sleep(self._auto_collapse_seconds)
			async with entry.lock:
				if not entry.expanded or entry.pinned or entry.timer_task is not asyncio.current_task():
					return
				entry.timer_task = None
				entry.expanded = False
				tr = get_translator(entry.lang)
				reply_markup = build_event_keyboard(
					entry.event, tr, diff_expanded=False, omit_primary_url=entry.link_preview,
					link_preview=entry.link_preview, show_buttons=entry.show_buttons,
				)
				await _edit_telegram_card(
					bot,
					chat_id,
					message_id,
					entry.collapsed_png,
					entry.event,
					reply_markup,
					tr,
					link_preview=entry.link_preview,
					preview_store=self._preview_store,
				)
		except asyncio.CancelledError:
			return
		except Exception:
			log.exception("Failed to auto-collapse diff preview in chat %d (msg %d)", chat_id, message_id)

	async def close(self) -> None:
		tasks = [
			entry.timer_task
			for entry in self._entries.values()
			if entry.timer_task and not entry.timer_task.done()
		]
		for task in tasks:
			task.cancel()
		if tasks:
			await asyncio.gather(*tasks, return_exceptions=True)
		self._entries.clear()


def create_diff_router(
	controller: SingleDiffController,
	bot: Bot,
	db: Database | None = None,
) -> Router:
	"""Create callback router for expanding/collapsing, paging, and pinning single-commit diffs."""
	router = Router()

	@router.callback_query(F.data.in_((
		DIFF_TOGGLE_CALLBACK_DATA,
		DIFF_PREV_CALLBACK_DATA,
		DIFF_NEXT_CALLBACK_DATA,
		DIFF_PIN_CALLBACK_DATA,
		DIFF_NOOP_CALLBACK_DATA,
	)))
	async def on_diff_action(query: CallbackQuery) -> None:
		if query.data == DIFF_NOOP_CALLBACK_DATA:
			await query.answer()
			return
		msg = query.message
		if msg is None:
			await query.answer()
			return
		action_map = {
			DIFF_TOGGLE_CALLBACK_DATA: "toggle",
			DIFF_PREV_CALLBACK_DATA: "prev",
			DIFF_NEXT_CALLBACK_DATA: "next",
			DIFF_PIN_CALLBACK_DATA: "pin",
		}
		action = action_map.get(query.data or "", "toggle")
		new_state = await controller.handle_action(
			bot,
			msg.chat.id,
			msg.message_id,
			action,
			reply_markup=getattr(msg, "reply_markup", None),
			entities=getattr(msg, "entities", None) or (),
		)
		if new_state is None:
			lang = resolve_telegram_language(query)
			await query.answer(strip_telegram_html(get_translator(lang).t("cards.actions.diff_expired")))
			return
		await query.answer()

	return router


@dataclass(slots=True)
class SentNotification:
	"""Receipt identifying a delivered card image for potential post-delivery updates."""

	transport: str
	target: str
	message_id: str | int
	link_preview: bool = False
	delivery_mode: str = "photo"
	show_diff: bool = True
	show_buttons: bool = True
	mentions: tuple[str, ...] = ()
	lang: str = DEFAULT_LANGUAGE
	min_size_mode: str = DEFAULT_CARD_SIZE_MODE


class NotificationTransport(Protocol):
	"""Uniform delivery transport abstraction (Telegram, Discord, etc.)."""

	name: str

	async def send_photo(
		self,
		sub: Subscription,
		image_bytes: bytes,
		event: RepositoryEvent,
		avatars: dict[str, object],
		tr: Translator,
		tail_seed: int,
		*,
		min_size_mode: str = "auto",
	) -> SentNotification | None:
		...

	async def edit_photo(
		self,
		receipt: SentNotification,
		image_bytes: bytes,
		event: RepositoryEvent,
		tr: Translator,
	) -> None:
		...

	async def close(self) -> None:
		...


class TelegramTransport:
	"""Delivers rendered PNG event cards (as photo or large link_preview) to Telegram chats."""

	name = "telegram"

	def __init__(
		self,
		bot: Bot,
		diff_controller: SingleDiffController | None = None,
		preview_store: PreviewStore | None = None,
		db: Database | None = None,
	):
		self._bot = bot
		self._diff_controller = diff_controller
		self._preview_store = preview_store
		self._db = db

	async def _resolve_reply_message_id(self, chat_id: int, event: RepositoryEvent) -> int | None:
		if self._db is None or not isinstance(event, CommentEvent):
			return None
		if event.reply_to_comment_id:
			msg_id = await self._db.find_reply_message_id(
				chat_id, event.platform, event.repository, "comment", event.reply_to_comment_id,
			)
			if msg_id is not None:
				return msg_id
		if event.context_ref:
			return await self._db.find_reply_message_id(
				chat_id, event.platform, event.repository, event.context_type, event.context_ref,
			)
		return None

	async def _record_delivered_context(self, chat_id: int, message_id: int, event: RepositoryEvent) -> None:
		if self._db is None:
			return
		try:
			if isinstance(event, PushEvent):
				for commit in event.commits:
					if commit.sha:
						await self._db.record_sent_message(
							chat_id, event.platform, event.repository, "commit", commit.sha, message_id,
							context_title=commit.message, context_branch=event.branch,
						)
				if not event.commits and event.after_sha:
					await self._db.record_sent_message(
						chat_id, event.platform, event.repository, "commit", event.after_sha, message_id,
						context_branch=event.branch,
					)
			elif isinstance(event, PullRequestEvent) and event.number:
				await self._db.record_sent_message(
					chat_id, event.platform, event.repository, "pull_request", str(event.number), message_id,
					context_title=event.title, context_branch=event.source_branch or event.target_branch,
				)
			elif isinstance(event, CommentEvent) and event.comment_id:
				await self._db.record_sent_message(
					chat_id, event.platform, event.repository, "comment", event.comment_id, message_id,
					context_title=event.context_title, context_branch=event.context_branch,
				)
		except Exception:
			log.debug("Failed to record delivered message context", exc_info=True)

	async def send_photo(
		self,
		sub: Subscription,
		image_bytes: bytes,
		event: RepositoryEvent,
		avatars: dict[str, object],
		tr: Translator,
		tail_seed: int,
		*,
		min_size_mode: str = "auto",
	) -> SentNotification | None:
		chat_id = sub.chat_id
		if chat_id is None:
			log.warning("Invalid Telegram chat target %r on subscription #%d", sub.target, sub.id)
			return None

		mode = sub.delivery_mode or ("link_preview" if sub.link_preview else "photo")
		use_preview = mode == "link_preview"
		can_diff = sub.show_diff and mode in ("photo", "link_preview")
		reply_markup = (
			None
			if mode == "text"
			else build_event_keyboard(
				event,
				tr,
				omit_primary_url=use_preview,
				link_preview=use_preview,
				show_diff=can_diff,
				show_buttons=sub.show_buttons,
			)
		)
		reply_to_id = await self._resolve_reply_message_id(chat_id, event)

		mentions: list[str] = []
		seen_mentions: set[str] = set()
		if self._db is not None:
			try:
				user_map = await self._db.get_user_mapping_map()
				for m in resolve_event_mentions(event, user_map):
					if m.lower() not in seen_mentions:
						seen_mentions.add(m.lower())
						mentions.append(m)
			except Exception:
				log.debug("Failed to resolve user mappings", exc_info=True)
		for m in resolve_subscription_event_pings(sub.event_pings, get_event_type_name(event)):
			if m.lower() not in seen_mentions:
				seen_mentions.add(m.lower())
				mentions.append(m)

		silent = resolve_disable_notification(sub.silent_mode, event, has_mentions=bool(mentions))
		thread_id = sub.thread_id if sub.thread_id > 0 else None
		og_bytes = image_bytes
		last_preview_token = ""

		async def _send_with_reply(use_reply: bool):
			nonlocal last_preview_token
			extra: dict[str, object] = {}
			if use_reply and reply_to_id is not None:
				extra["reply_to_message_id"] = reply_to_id
			if thread_id is not None:
				extra["message_thread_id"] = thread_id
			if silent:
				extra["disable_notification"] = True

			if mode == "text":
				text_body = build_event_text_message(event, tr, mentions=mentions)
				return await _call_with_supported_kwargs(
					self._bot.send_message,
					chat_id=chat_id,
					text=text_body,
					link_preview_options=LinkPreviewOptions(is_disabled=True),
					reply_markup=reply_markup,
					**extra,
				)
			if mode == "sticker":
				webp_bytes = png_to_webp_sticker(image_bytes)
				sticker_file = BufferedInputFile(webp_bytes, filename="event.webp")
				return await _call_with_supported_kwargs(
					self._bot.send_sticker,
					chat_id=chat_id,
					sticker=sticker_file,
					reply_markup=reply_markup,
					**extra,
				)
			if use_preview:
				if self._preview_store is None:
					self._preview_store = PreviewStore(db=self._db)
				og_site, og_title = build_event_og_metadata(event, tr)
				token = await self._preview_store.put_async(
					og_bytes,
					title=og_title,
					site_name=og_site,
					target_url=build_event_url(event),
				)
				last_preview_token = token
				text, lp_opts = build_link_preview_message(
					self._preview_store.build_preview_url(token),
					event=event,
					tr=tr,
					mentions=mentions,
				)
				return await _call_with_supported_kwargs(
					self._bot.send_message,
					chat_id=chat_id,
					text=text,
					link_preview_options=lp_opts,
					reply_markup=reply_markup,
					**extra,
				)

			if mentions:
				extra["caption"] = f"🔔 {' '.join(escape(m) for m in mentions)}"
			photo = BufferedInputFile(image_bytes, filename="event.png")
			return await _call_with_supported_kwargs(
				self._bot.send_photo,
				chat_id=chat_id,
				photo=photo,
				reply_markup=reply_markup,
				**extra,
			)

		try:
			msg = await _send_with_reply(use_reply=True)
		except TelegramBadRequest:
			if reply_to_id is None:
				raise
			msg = await _send_with_reply(use_reply=False)

		if use_preview and last_preview_token and self._preview_store is not None:
			await self._preview_store.bind_message(last_preview_token, chat_id, msg.message_id)
		await self._record_delivered_context(chat_id, msg.message_id, event)

		has_single_diff = (
			can_diff
			and isinstance(event, PushEvent)
			and len(event.commits) == 1
			and bool(event.commits[0].files)
		)
		if has_single_diff and self._diff_controller is not None:
			preview_img = og_bytes if use_preview else image_bytes
			preview_min_mode = min_size_mode
			self._diff_controller.register(
				chat_id,
				msg.message_id,
				event,
				avatars,
				tr.lang,
				tail_seed,
				preview_img,
				link_preview=use_preview,
				min_size_mode=preview_min_mode,
			)
			if chat_id in self._diff_controller._entries or (chat_id, msg.message_id) in self._diff_controller._entries:
				self._diff_controller._entries[(chat_id, msg.message_id)].show_buttons = sub.show_buttons
			await self._diff_controller.persist(
				chat_id,
				msg.message_id,
				event,
				tr.lang,
				tail_seed,
				link_preview=use_preview,
				min_size_mode=preview_min_mode,
			)

		return SentNotification(
			transport=self.name,
			target=sub.target,
			message_id=msg.message_id,
			link_preview=use_preview,
			delivery_mode=mode,
			show_diff=can_diff,
			show_buttons=False if mode == "text" else sub.show_buttons,
			mentions=tuple(mentions),
			lang=tr.lang,
			min_size_mode=min_size_mode,
		)

	async def edit_photo(
		self,
		receipt: SentNotification,
		image_bytes: bytes,
		event: RepositoryEvent,
		tr: Translator,
	) -> None:
		chat_id = int(receipt.target)
		message_id = int(receipt.message_id)
		reply_markup = build_event_keyboard(
			event,
			tr,
			omit_primary_url=receipt.link_preview,
			link_preview=receipt.link_preview,
			show_diff=receipt.show_diff,
			show_buttons=receipt.show_buttons,
		)
		await _edit_telegram_card(
			self._bot,
			chat_id,
			message_id,
			image_bytes,
			event,
			reply_markup,
			tr,
			link_preview=receipt.link_preview,
			preview_store=self._preview_store,
			delivery_mode=receipt.delivery_mode,
			mentions=receipt.mentions,
		)

	async def close(self) -> None:
		if self._diff_controller is not None:
			await self._diff_controller.close()


class DiscordTransport:
	"""Delivers pure PNG event card images (no buttons, text, or embeds) via Discord webhooks."""

	name = "discord"

	def __init__(self, session: aiohttp.ClientSession | None = None, proxy: str | None = None):
		self._external_session = session
		self._owned_session: aiohttp.ClientSession | None = None
		self._last_error: str | None = None
		self._proxy = (DISCORD_PROXY if proxy is None else proxy).strip()
		self._http_proxy: str | None = (
			self._proxy
			if self._proxy and not self._proxy.lower().startswith(("socks4://", "socks5://", "socks5h://"))
			else None
		)

	@property
	def last_error(self) -> str | None:
		return self._last_error

	async def _get_session(self) -> aiohttp.ClientSession:
		if self._external_session is not None:
			return self._external_session
		if self._owned_session is None or self._owned_session.closed:
			timeout = aiohttp.ClientTimeout(total=10, connect=5)
			connector = None
			if self._proxy and self._http_proxy is None:
				from aiohttp_socks import ProxyConnector
				connector = ProxyConnector.from_url(self._proxy)
			self._owned_session = aiohttp.ClientSession(
				timeout=timeout,
				connector=connector,
				headers={"User-Agent": "RepositorioBot (https://repositorio.inner-core.org, 1.0)"},
			)
		return self._owned_session

	async def _execute_multipart(
		self,
		method: str,
		url: str,
		image_bytes: bytes,
		*,
		payload_json: str | None = None,
	) -> tuple[int, dict | None, str]:
		session = await self._get_session()
		for attempt in range(3):
			form = aiohttp.FormData()
			if payload_json is not None:
				form.add_field("payload_json", payload_json, content_type="application/json")
			form.add_field("file", image_bytes, filename="event.png", content_type="image/png")

			req_kwargs: dict[str, object] = {"data": form}
			if self._http_proxy:
				req_kwargs["proxy"] = self._http_proxy

			try:
				async with session.request(method, url, **req_kwargs) as resp:
					if resp.status == 429 and attempt < 2:
						retry_after = 1.0
						try:
							body = await resp.json()
							retry_after = float(body.get("retry_after") or resp.headers.get("Retry-After", "1"))
						except Exception:
							pass
						await asyncio.sleep(max(0.1, min(retry_after, 5.0)))
						continue

					if 200 <= resp.status < 300:
						if resp.status == 204:
							return resp.status, None, ""
						try:
							return resp.status, await resp.json(), ""
						except Exception:
							return resp.status, None, ""

					text = await resp.text()
					return resp.status, None, text[:300]
			except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
				if attempt < 2:
					await asyncio.sleep(0.3)
					continue
				return 0, None, f"{type(exc).__name__}: {exc}"[:300]

		return 429, None, "Rate limited"

	async def send_photo(
		self,
		sub: Subscription,
		image_bytes: bytes,
		event: RepositoryEvent,
		avatars: dict[str, object],
		tr: Translator,
		tail_seed: int,
		*,
		min_size_mode: str = "auto",
	) -> SentNotification | None:
		self._last_error = None
		parsed = parse_discord_webhook_url(sub.target)
		if parsed is None:
			self._last_error = "Invalid Discord webhook URL"
			log.warning("Invalid Discord webhook URL on subscription #%d", sub.id)
			return None

		base_url, webhook_id, _token, query = parsed
		url = _build_discord_request_url(base_url, query, extra_params={"wait": "true"})
		status, data, err = await self._execute_multipart("POST", url, image_bytes)
		if not (200 <= status < 300):
			self._last_error = f"Discord HTTP {status}: {err}".strip(": ") if status else (err or "Discord network error")
			log.error("Discord webhook (...%s) returned HTTP %d: %s", webhook_id[-4:], status, err)
			return None

		msg_id = str((data or {}).get("id") or "")
		return SentNotification(
			transport=self.name,
			target=sub.target,
			message_id=msg_id,
			lang=tr.lang,
			min_size_mode=min_size_mode,
		)

	async def edit_photo(
		self,
		receipt: SentNotification,
		image_bytes: bytes,
		event: RepositoryEvent,
		tr: Translator,
	) -> None:
		if not receipt.message_id:
			return
		parsed = parse_discord_webhook_url(receipt.target)
		if parsed is None:
			return
		base_url, webhook_id, _token, query = parsed
		url = _build_discord_request_url(base_url, query, suffix=f"/messages/{receipt.message_id}")
		status, _, err = await self._execute_multipart(
			"PATCH",
			url,
			image_bytes,
			payload_json='{"attachments":[]}',
		)
		if not (200 <= status < 300):
			log.warning(
				"Failed to edit Discord webhook (...%s) message %s (HTTP %d): %s",
				webhook_id[-4:], receipt.message_id, status, err,
			)

	async def close(self) -> None:
		if self._owned_session is not None and not self._owned_session.closed:
			await self._owned_session.close()
			self._owned_session = None


async def fetch_mergeable_status(platform: str, repository: str, pr_number: int) -> bool | None:
	"""Query source platform API for current mergeability of a pull/merge request."""
	adapter = get_platform(platform)
	if adapter is None:
		return None
	return await adapter.fetch_mergeable(repository, pr_number)


def _pick_dry_run_event_type(sub: Subscription | None) -> str:
	if sub is None or not sub.events or sub.events == "all":
		return "push"
	try:
		items = json.loads(sub.events)
	except (json.JSONDecodeError, TypeError):
		return "push"
	if not isinstance(items, list) or not items:
		return "push"
	allowed = [str(ev) for ev in items if str(ev) in VALID_EVENTS]
	if not allowed or "push" in allowed:
		return "push"
	return allowed[0]


def _pick_dry_run_branch(sub: Subscription | None) -> str:
	if sub is None or not sub.branch_filter:
		return "main"
	rules = parse_filter_rules(sub.branch_filter)
	if not rules:
		return "main"
	for candidate in ("main", "master", "develop", "dev"):
		if evaluate_filter_rules(sub.branch_filter, candidate):
			return candidate
	for rule in rules:
		if rule.startswith("!") or rule.startswith("^") or (len(rule) >= 2 and rule.startswith("/") and rule.endswith("/")):
			continue
		sample = rule.replace("*", "test").replace("?", "1").strip("/") or "main"
		if evaluate_filter_rules(sub.branch_filter, sample):
			return sample
	return "main"


def build_dry_run_event(
	repo_full_name: str,
	platform: str,
	*,
	sub: Subscription | None = None,
) -> BaseEvent:
	"""Construct a synthetic event matching a binding's event/branch type for delivery testing."""
	adapter = get_platform(platform)
	if adapter is not None and adapter.build_dry_run_fn is not None:
		return adapter.build_dry_run_fn(repo_full_name, sub)
	actor = UserInfo(username="dry-run", display_name="Dry-Run Test", avatar_url="")
	ev_type = _pick_dry_run_event_type(sub)
	branch = _pick_dry_run_branch(sub)
	sha = "deadbeef1234567890abcdef1234567890abcdef"

	if ev_type == "pull_request":
		return PullRequestEvent(
			repository=repo_full_name,
			platform=platform,
			action="opened",
			number=1,
			title="test: dry-run webhook delivery check",
			source_branch="test/dry-run",
			target_branch=branch,
			author=actor,
			additions=1,
			deletions=0,
			files_changed=1,
			commits_count=1,
		)
	if ev_type == "comment":
		return CommentEvent(
			repository=repo_full_name,
			platform=platform,
			context_type="commit",
			context_ref=sha[:8],
			context_branch=branch,
			body="Dry-run webhook delivery check",
			author=actor,
			context_title="test: dry-run webhook delivery check",
		)
	if ev_type == "release":
		return ReleaseEvent(
			repository=repo_full_name,
			platform=platform,
			tag="v0.0.0-dry-run",
			name="Dry-Run Release Check",
			body="Dry-run webhook delivery check",
			author=actor,
			commit_sha=sha,
			branch=branch,
		)
	if ev_type == "ci_status":
		return CIStatusEvent(
			repository=repo_full_name,
			platform=platform,
			context_type="commit",
			context_ref=sha,
			branch=branch,
			status="success",
			pipeline_name="CI",
			duration_seconds=12,
			trigger_actor="dry-run",
		)
	return PushEvent(
		repository=repo_full_name,
		platform=platform,
		branch=branch,
		forced=False,
		before_sha="0" * 40,
		after_sha=sha,
		commits=[
			CommitInfo(
				sha=sha,
				message="test: dry-run webhook delivery check",
				author=actor,
				additions=1,
				deletions=0,
				files_modified=1,
				files=[
					FileDiff(
						path="README.md",
						status="modified",
						additions=1,
						deletions=0,
						patch="@@ -1,1 +1,2 @@\n # Repository\n+Dry-run webhook delivery check",
					)
				],
			)
		],
		sender=actor,
		additions=1,
		deletions=0,
	)


@dataclass(slots=True)
class DeliveryTarget:
	"""Transport-agnostic destination descriptor for unified `NotificationDispatcher.send()` calls."""
	target: str | int
	thread_id: int | None = None
	transport: str = "telegram"
	lang: str = DEFAULT_LANGUAGE
	delivery_mode: str = "photo"
	card_size: str = DEFAULT_CARD_SIZE_MODE
	show_buttons: bool = True
	show_diff: bool = False
	silent_mode: str = "smart"
	label: str = ""

	def to_subscription(self, sub_id: int = 0) -> Subscription:
		return Subscription(
			id=sub_id,
			repo_id=0,
			transport=self.transport,
			target=str(self.target),
			label=self.label or str(self.target),
			events="all",
			branch_filter="*",
			user_filter="*",
			delivery_mode=self.delivery_mode,
			thread_id=int(self.thread_id or 0),
			show_diff=self.show_diff,
			show_buttons=self.show_buttons,
			silent_mode=self.silent_mode,
			lang=self.lang,
			card_size=self.card_size,
		)


class NotificationDispatcher:
	"""Render event cards once and dispatch uniformly across registered transports."""

	def __init__(
		self,
		db: Database,
		avatar_cache: AvatarCache,
		transports: dict[str, NotificationTransport],
	):
		self._db = db
		self._avatar_cache = avatar_cache
		self._transports = dict(transports)
		self._bg_tasks: set[asyncio.Task] = set()

	def get_transport(self, name: str) -> NotificationTransport | None:
		return self._transports.get(name)

	async def _fetch_avatars(self, event: BaseEvent) -> dict[str, object]:
		source = event_source_name(event)
		avatar_info = collect_avatar_info(event)
		avatars: dict[str, object] = {}
		for username, (url, fallback_url) in avatar_info.items():
			avatars[username] = await self._avatar_cache.get(
				username, url, platform=source, fallback_url=fallback_url,
			)
		return avatars

	async def render_card(
		self,
		event: BaseEvent,
		*,
		avatars: dict[str, object] | None = None,
		lang: str = DEFAULT_LANGUAGE,
		card_size: str = DEFAULT_CARD_SIZE_MODE,
		show_diff: bool = False,
		diff_file_index: int = 0,
		tail_rng: random.Random | None = None,
	) -> bytes:
		"""Render any registered event (including extension events) to PNG bytes."""
		resolved_avatars = avatars if avatars is not None else await self._fetch_avatars(event)
		return render_event(
			event,
			resolved_avatars,
			tail_rng=tail_rng,
			lang=lang,
			show_diff=show_diff,
			diff_file_index=diff_file_index,
			min_size_mode=card_size,
		)

	async def send_detailed(
		self,
		event: BaseEvent,
		targets: DeliveryTarget | Subscription | Iterable[DeliveryTarget | Subscription],
		*,
		tail_seed: int | None = None,
	) -> tuple[list[SentNotification], list[str]]:
		"""Deliver any registered event directly to one or more `DeliveryTarget`/`Subscription` objects."""
		raw_targets = (targets,) if isinstance(targets, (DeliveryTarget, Subscription)) else tuple(targets)
		subs: list[Subscription] = []
		errors: list[str] = []
		for idx, item in enumerate(raw_targets, start=1):
			sub = item.to_subscription(sub_id=idx) if isinstance(item, DeliveryTarget) else item
			if sub.transport not in self._transports:
				errors.append(f"#{sub.id} ({sub.transport}): transport unavailable")
				continue
			subs.append(sub)
		if not subs:
			return [], errors

		avatars = await self._fetch_avatars(event)
		seed = random.randrange(2**31) if tail_seed is None else tail_seed
		rendered_cache: dict[tuple[str, str], bytes] = {}
		receipts: list[SentNotification] = []
		for sub in subs:
			receipt, err = await self._deliver_one(sub, event, avatars, seed, rendered_cache)
			if receipt is not None:
				receipts.append(receipt)
			elif err:
				errors.append(err)
		return receipts, errors

	async def send(
		self,
		event: BaseEvent,
		targets: DeliveryTarget | Subscription | Iterable[DeliveryTarget | Subscription],
		*,
		tail_seed: int | None = None,
	) -> list[SentNotification]:
		"""Deliver any registered event through the unified renderer & transport pipeline."""
		receipts, errors = await self.send_detailed(event, targets, tail_seed=tail_seed)
		if errors:
			log.warning(
				"Sent %s for %s with errors (delivered=%d): %s",
				get_event_type_name(event), event_scope_label(event), len(receipts), "; ".join(errors),
			)
		return receipts

	async def dispatch_detailed(
		self,
		event: BaseEvent,
		*,
		subs_override: list[Subscription] | None = None,
	) -> tuple[list[SentNotification], int, list[str]]:
		"""Dispatch an event and return `(receipts, filtered_count, delivery_errors)`."""
		scope = event_scope_label(event)
		source = event_source_name(event)
		subscriptions = (
			list(subs_override)
			if subs_override is not None
			else await self._db.get_subscriptions_for_event(source, scope)
		)
		if not subscriptions:
			log.info("No subscriptions for %s %s", source, scope)
			return [], 0, []

		if isinstance(event, CommentEvent) and event.context_ref and (not event.context_title or not event.context_branch):
			try:
				stored = await self._db.find_repo_context_metadata(
					event.platform, event.repository, event.context_type, event.context_ref,
				)
				if stored is not None:
					stored_title, stored_branch = stored
					if not event.context_title and stored_title:
						event.context_title = stored_title
					if not event.context_branch and stored_branch:
						event.context_branch = stored_branch
			except Exception:
				log.debug("Failed to hydrate comment context metadata from DB", exc_info=True)

		event_type = get_event_type_name(event)
		event_branch = get_event_branch(event)
		event_actor = get_event_actor(event)
		event_paths = get_event_paths(event)
		matched: list[Subscription] = []
		filtered_count = 0
		errors: list[str] = []
		for sub in subscriptions:
			if sub.transport not in self._transports:
				errors.append(f"#{sub.id} ({sub.transport}): transport unavailable")
				continue
			if subscription_matches(sub, event_type, event_branch, event_actor, event_paths):
				matched.append(sub)
			else:
				filtered_count += 1
		if not matched:
			log.info(
				"All %d subscription(s) filtered out %s %s (branch=%s, actor=%s)",
				len(subscriptions), event_type, scope, event_branch, event_actor,
			)
			return [], filtered_count, errors

		avatars = await self._fetch_avatars(event)

		tail_seed = random.randrange(2**31)
		rendered_cache: dict[tuple[str, str], bytes] = {}
		receipts: list[SentNotification] = []
		deferred_lp_subs: list[Subscription] = []
		defer_pr_merge = (
			subs_override is None
			and isinstance(event, PullRequestEvent)
			and event.action == "opened"
			and event.mergeable is None
		)
		skip_pending_ci = (
			subs_override is None
			and isinstance(event, CIStatusEvent)
			and event.status == "pending"
		)

		for sub in matched:
			is_lp_sub = sub.transport == "telegram" and (sub.delivery_mode == "link_preview" or sub.link_preview)
			if is_lp_sub and skip_pending_ci:
				log.debug("Skipping pending CI link_preview delivery for subscription #%d until completion", sub.id)
				continue
			if is_lp_sub and defer_pr_merge:
				deferred_lp_subs.append(sub)
				continue

			receipt, err = await self._deliver_one(
				sub, event, avatars, tail_seed, rendered_cache,
			)
			if receipt is not None:
				receipts.append(receipt)
			elif err:
				errors.append(err)

		if isinstance(event, PullRequestEvent) and event.action == "opened" and event.mergeable is None and (receipts or deferred_lp_subs):
			task = asyncio.create_task(
				self.poll_mergeability_and_update(
					event, avatars, DEFAULT_LANGUAGE, receipts,
					deferred_subs=deferred_lp_subs, tail_seed=tail_seed,
				)
			)
			self._bg_tasks.add(task)
			task.add_done_callback(self._bg_tasks.discard)

		return receipts, filtered_count, errors

	async def _deliver_one(
		self,
		sub: Subscription,
		event: BaseEvent,
		avatars: dict[str, object],
		tail_seed: int,
		rendered_cache: dict[tuple[str, str], bytes],
	) -> tuple[SentNotification | None, str | None]:
		sub_lang = (sub.lang or DEFAULT_LANGUAGE).lower()
		sub_size = (sub.card_size or DEFAULT_CARD_SIZE_MODE).lower()
		cache_key = (sub_lang, sub_size)
		if cache_key not in rendered_cache:
			try:
				rendered_cache[cache_key] = render_event(
					event, avatars, tail_rng=random.Random(tail_seed),
					lang=sub_lang, show_diff=False, min_size_mode=sub_size,
				)
			except Exception as exc:
				log.exception("Failed to render event card for %s", event_scope_label(event))
				return None, f"Render error: {exc}"

		image_bytes = rendered_cache[cache_key]
		tr = get_translator(sub_lang)
		transport = self._transports[sub.transport]
		try:
			receipt = await _call_with_supported_kwargs(
				transport.send_photo,
				sub, image_bytes, event, avatars, tr, tail_seed,
				min_size_mode=sub_size,
			)
			if receipt is not None:
				if isinstance(receipt, SentNotification):
					receipt.lang = sub_lang
					receipt.min_size_mode = sub_size
				return receipt, None
			err_msg = getattr(transport, "last_error", None) or "send returned no receipt"
			return None, f"#{sub.id} ({sub.transport}): {err_msg}"
		except Exception as exc:
			log.exception(
				"Failed to deliver event card via %s to subscription #%d",
				sub.transport, sub.id,
			)
			return None, f"#{sub.id} ({sub.transport}): {exc}"

	async def dispatch(self, event: BaseEvent) -> list[SentNotification]:
		"""Filter matching bindings, render card once, send via each binding's transport."""
		receipts, filtered_count, errors = await self.dispatch_detailed(event)
		event_type = get_event_type_name(event)
		scope = event_scope_label(event)
		if errors:
			log.warning(
				"Dispatched %s for %s with errors (delivered=%d, filtered=%d): %s",
				event_type, scope, len(receipts), filtered_count, "; ".join(errors),
			)
		elif receipts or filtered_count:
			log.info(
				"Dispatched %s for %s (delivered=%d, filtered=%d)",
				event_type, scope, len(receipts), filtered_count,
			)
		return receipts

	async def poll_mergeability_and_update(
		self,
		event: PullRequestEvent,
		avatars: dict[str, object],
		lang: str,
		receipts: list[SentNotification],
		*,
		retry_delays: tuple[int | float, ...] = MERGEABILITY_RETRY_DELAYS,
		status_fetcher: Callable[[str, str, int], Awaitable[bool | None]] = fetch_mergeable_status,
		min_size_mode: str = "auto",
		deferred_subs: list[Subscription] | tuple[Subscription, ...] = (),
		tail_seed: int = 0,
	) -> bool:
		"""Poll PR mergeability while None, edit immediate cards, and send deferred link_preview cards."""
		resolved = False
		for delay in retry_delays:
			await asyncio.sleep(delay)
			mergeable = await status_fetcher(event.platform, event.repository, event.number)
			if mergeable is None:
				continue

			event.mergeable = mergeable
			resolved = True
			break

		if resolved and receipts:
			updated_cache: dict[tuple[str, str], bytes] = {}
			for receipt in receipts:
				transport = self._transports.get(receipt.transport)
				if transport is None:
					continue
				r_lang = (getattr(receipt, "lang", None) or lang or DEFAULT_LANGUAGE).lower()
				r_size = (getattr(receipt, "min_size_mode", None) or min_size_mode or DEFAULT_CARD_SIZE_MODE).lower()
				r_key = (r_lang, r_size)
				if r_key not in updated_cache:
					try:
						updated_cache[r_key] = render_event(event, avatars, lang=r_lang, min_size_mode=r_size)
					except Exception:
						log.exception("Failed to re-render PR #%d after mergeability update", event.number)
						return False
				tr = get_translator(r_lang)
				try:
					await transport.edit_photo(receipt, updated_cache[r_key], event, tr)
				except Exception:
					log.exception("Failed to edit %s card (msg %s)", receipt.transport, receipt.message_id)

		if deferred_subs:
			deferred_cache: dict[tuple[str, str], bytes] = {}
			for sub in deferred_subs:
				await self._deliver_one(sub, event, avatars, tail_seed, deferred_cache)

		return resolved

	async def close(self) -> None:
		for task in list(self._bg_tasks):
			task.cancel()
		if self._bg_tasks:
			await asyncio.gather(*self._bg_tasks, return_exceptions=True)
		for transport in self._transports.values():
			await transport.close()

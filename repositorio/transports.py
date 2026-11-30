"""Unified notification delivery abstractions for Telegram and Discord."""

from __future__ import annotations
import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import logging
import random
import re
from typing import Protocol
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import aiohttp
from aiogram import Bot, F, Router
from aiogram.types import (
	BufferedInputFile,
	CallbackQuery,
	InlineKeyboardButton,
	InlineKeyboardMarkup,
	InputMediaPhoto,
)

from .consts import (
	DEFAULT_LANGUAGE,
	DIFF_STATE_MAX_SIZE,
	DIFF_TOGGLE_DURATION_SECONDS,
	MERGEABILITY_RETRY_DELAYS,
)
from .database import Database, Subscription
from .events import (
	CIStatusEvent,
	CommentEvent,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
	RepositoryEvent,
	UserInfo,
)
from .i18n import Translator, get_translator
from .filters import evaluate_filter_rules
from .platforms import get_platform
from .renderer import render_event
from .utils.avatars import AvatarCache

log = logging.getLogger(__name__)

VALID_EVENTS: tuple[str, ...] = ("push", "pull_request", "comment", "release", "ci_status")
DIFF_TOGGLE_CALLBACK_DATA = "diff:toggle"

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


def mask_subscription_target(sub: Subscription) -> str:
	"""Return a safe, human-readable label for a binding without leaking webhook secrets."""
	prefix = f"{sub.label} · " if sub.label else ""
	if sub.transport == "discord":
		parsed = parse_discord_webhook_url(sub.target)
		if parsed:
			_, webhook_id, _, _ = parsed
			return f"Discord · {prefix}...{webhook_id[-4:]}"
		return f"Discord · {prefix}webhook"
	return f"Telegram · {prefix}{sub.target}"


def get_event_branch(event: RepositoryEvent) -> str:
	"""Extract branch or tag from an event for subscription filtering."""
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


def get_event_actor(event: RepositoryEvent) -> str:
	"""Extract the primary actor username responsible for triggering an event."""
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
	return ""


def get_event_type_name(event: RepositoryEvent) -> str:
	"""Map an event instance to its subscription filter key."""
	if isinstance(event, PushEvent):
		return "push"
	if isinstance(event, PullRequestEvent):
		return "pull_request"
	if isinstance(event, CommentEvent):
		return "comment"
	if isinstance(event, ReleaseEvent):
		return "release"
	if isinstance(event, CIStatusEvent):
		return "ci_status"
	return "unknown"


def subscription_matches(
	sub: Subscription,
	event_type: str,
	branch: str,
	actor: str = "",
) -> bool:
	"""Return True when a binding's event, branch, and user filters allow delivery."""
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

	return True


def collect_avatar_info(event: RepositoryEvent) -> dict[str, tuple[str, str]]:
	"""Collect username -> (avatar_url, fallback_avatar_url) mapping from event users."""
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
	host = "gitlab.com" if event.platform == "gitlab" else "github.com"
	return f"https://{host}/{event.repository}"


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


def build_event_url(event: RepositoryEvent) -> str:
	"""Return the primary browser URL for an event."""
	if event.url:
		return event.url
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
	event: RepositoryEvent,
	tr: Translator,
	diff_expanded: bool = False,
) -> InlineKeyboardMarkup | None:
	"""Build a single-row Telegram inline keyboard with contextual buttons."""
	base = _repo_base_url(event)
	primary_url = build_event_url(event)
	if not base and not primary_url:
		return None

	is_gl = event.platform == "gitlab"
	buttons: list[InlineKeyboardButton] = []
	seen_urls: set[str] = set()

	def _add(text: str, url: str) -> None:
		if url and url not in seen_urls:
			seen_urls.add(url)
			buttons.append(InlineKeyboardButton(text=text, url=url))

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

			has_diff = bool(commit.files)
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
			label = (
				tr.t("cards.actions.release", tag=event.tag)
				if event.tag and len(event.tag) <= 12
				else tr.t("cards.actions.release_short")
			)
			_add(label, primary_url)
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

	if not buttons and primary_url:
		_add(tr.t("cards.actions.open_in_browser"), primary_url)

	return InlineKeyboardMarkup(inline_keyboard=[buttons]) if buttons else None


@dataclass
class _DiffEntry:
	event: PushEvent
	avatars: dict[str, object]
	lang: str
	tail_seed: int
	collapsed_png: bytes
	expanded_png: bytes | None = None
	expanded: bool = False
	timer_task: asyncio.Task | None = None
	lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class SingleDiffController:
	"""Manage temporary 30-second single-commit diff expansion for sent Telegram cards."""

	def __init__(
		self,
		max_entries: int = DIFF_STATE_MAX_SIZE,
		auto_collapse_seconds: float = DIFF_TOGGLE_DURATION_SECONDS,
	):
		self._max_entries = max_entries
		self._auto_collapse_seconds = auto_collapse_seconds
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
		)

	def get(self, chat_id: int, message_id: int) -> _DiffEntry | None:
		entry = self._entries.get((chat_id, message_id))
		if entry is not None:
			self._entries.move_to_end((chat_id, message_id))
		return entry

	async def toggle(self, bot: Bot, chat_id: int, message_id: int) -> bool | None:
		"""Toggle between commit description and diff snippet; return new expanded state or None."""
		entry = self.get(chat_id, message_id)
		if entry is None:
			return None

		async with entry.lock:
			if entry.timer_task and not entry.timer_task.done():
				entry.timer_task.cancel()
			entry.timer_task = None

			tr = get_translator(entry.lang)
			if entry.expanded:
				entry.expanded = False
				media_bytes = entry.collapsed_png
				reply_markup = build_event_keyboard(entry.event, tr, diff_expanded=False)
			else:
				if entry.expanded_png is None:
					entry.expanded_png = render_event(
						entry.event,
						entry.avatars,
						tail_rng=random.Random(entry.tail_seed),
						lang=entry.lang,
						show_diff=True,
					)
				entry.expanded = True
				media_bytes = entry.expanded_png
				reply_markup = build_event_keyboard(entry.event, tr, diff_expanded=True)

			media = InputMediaPhoto(media=BufferedInputFile(media_bytes, filename="event.png"))
			await bot.edit_message_media(
				chat_id=chat_id,
				message_id=message_id,
				media=media,
				reply_markup=reply_markup,
			)

			if entry.expanded:
				entry.timer_task = asyncio.create_task(
					self._auto_collapse_after(bot, chat_id, message_id, entry)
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
				if not entry.expanded or entry.timer_task is not asyncio.current_task():
					return
				entry.timer_task = None
				entry.expanded = False
				tr = get_translator(entry.lang)
				reply_markup = build_event_keyboard(entry.event, tr, diff_expanded=False)
				media = InputMediaPhoto(media=BufferedInputFile(entry.collapsed_png, filename="event.png"))
				await bot.edit_message_media(
					chat_id=chat_id,
					message_id=message_id,
					media=media,
					reply_markup=reply_markup,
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
	"""Create callback router for expanding/collapsing single-commit diff previews."""
	router = Router()

	@router.callback_query(F.data == DIFF_TOGGLE_CALLBACK_DATA)
	async def on_diff_toggle(query: CallbackQuery) -> None:
		msg = query.message
		if msg is None:
			await query.answer()
			return
		new_state = await controller.toggle(bot, msg.chat.id, msg.message_id)
		if new_state is None:
			lang = await db.get_language() if db is not None else DEFAULT_LANGUAGE
			await query.answer(get_translator(lang).t("cards.actions.diff_expired"))
			return
		await query.answer()

	return router


@dataclass(slots=True)
class SentNotification:
	"""Receipt identifying a delivered card image for potential post-delivery updates."""

	transport: str
	target: str
	message_id: str | int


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
	"""Delivers rendered PNG event cards and inline keyboards to Telegram chats."""

	name = "telegram"

	def __init__(self, bot: Bot, diff_controller: SingleDiffController | None = None):
		self._bot = bot
		self._diff_controller = diff_controller

	async def send_photo(
		self,
		sub: Subscription,
		image_bytes: bytes,
		event: RepositoryEvent,
		avatars: dict[str, object],
		tr: Translator,
		tail_seed: int,
	) -> SentNotification | None:
		chat_id = sub.chat_id
		if chat_id is None:
			log.warning("Invalid Telegram chat target %r on subscription #%d", sub.target, sub.id)
			return None

		reply_markup = build_event_keyboard(event, tr)
		photo = BufferedInputFile(image_bytes, filename="event.png")
		msg = await self._bot.send_photo(chat_id=chat_id, photo=photo, reply_markup=reply_markup)

		has_single_diff = isinstance(event, PushEvent) and len(event.commits) == 1 and bool(event.commits[0].files)
		if has_single_diff and self._diff_controller is not None:
			self._diff_controller.register(chat_id, msg.message_id, event, avatars, tr.lang, tail_seed, image_bytes)

		return SentNotification(transport=self.name, target=sub.target, message_id=msg.message_id)

	async def edit_photo(
		self,
		receipt: SentNotification,
		image_bytes: bytes,
		event: RepositoryEvent,
		tr: Translator,
	) -> None:
		chat_id = int(receipt.target)
		message_id = int(receipt.message_id)
		reply_markup = build_event_keyboard(event, tr)
		media = InputMediaPhoto(media=BufferedInputFile(image_bytes, filename="event.png"))
		await self._bot.edit_message_media(
			chat_id=chat_id,
			message_id=message_id,
			media=media,
			reply_markup=reply_markup,
		)

	async def close(self) -> None:
		if self._diff_controller is not None:
			await self._diff_controller.close()


class DiscordTransport:
	"""Delivers pure PNG event card images (no buttons, text, or embeds) via Discord webhooks."""

	name = "discord"

	def __init__(self, session: aiohttp.ClientSession | None = None):
		self._external_session = session
		self._owned_session: aiohttp.ClientSession | None = None

	async def _get_session(self) -> aiohttp.ClientSession:
		if self._external_session is not None:
			return self._external_session
		if self._owned_session is None or self._owned_session.closed:
			timeout = aiohttp.ClientTimeout(total=20)
			self._owned_session = aiohttp.ClientSession(timeout=timeout)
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

			async with session.request(method, url, data=form) as resp:
				if resp.status == 429 and attempt < 2:
					retry_after = 1.0
					try:
						body = await resp.json()
						retry_after = float(body.get("retry_after") or resp.headers.get("Retry-After", "1"))
					except Exception:
						pass
					await asyncio.sleep(max(0.1, min(retry_after, 10.0)))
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

		return 429, None, "Rate limited"

	async def send_photo(
		self,
		sub: Subscription,
		image_bytes: bytes,
		event: RepositoryEvent,
		avatars: dict[str, object],
		tr: Translator,
		tail_seed: int,
	) -> SentNotification | None:
		parsed = parse_discord_webhook_url(sub.target)
		if parsed is None:
			log.warning("Invalid Discord webhook URL on subscription #%d", sub.id)
			return None

		base_url, webhook_id, _token, query = parsed
		url = _build_discord_request_url(base_url, query, extra_params={"wait": "true"})
		status, data, err = await self._execute_multipart("POST", url, image_bytes)
		if not (200 <= status < 300):
			log.error("Discord webhook (...%s) returned HTTP %d: %s", webhook_id[-4:], status, err)
			return None

		msg_id = str((data or {}).get("id") or "")
		return SentNotification(transport=self.name, target=sub.target, message_id=msg_id)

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

	async def dispatch(self, event: RepositoryEvent) -> list[SentNotification]:
		"""Filter matching bindings, render card once, send via each binding's transport."""
		subscriptions = await self._db.get_subscriptions_for_repo(event.repository)
		if not subscriptions:
			log.debug("No subscriptions for %s", event.repository)
			return []

		event_type = get_event_type_name(event)
		event_branch = get_event_branch(event)
		event_actor = get_event_actor(event)
		matched = [
			sub for sub in subscriptions
			if sub.transport in self._transports
			and subscription_matches(sub, event_type, event_branch, event_actor)
		]
		if not matched:
			log.debug("No matching subscriptions for %s %s", event_type, event.repository)
			return []

		avatar_info = collect_avatar_info(event)
		avatars: dict[str, object] = {}
		for username, (url, fallback_url) in avatar_info.items():
			avatars[username] = await self._avatar_cache.get(
				username, url, platform=event.platform, fallback_url=fallback_url,
			)

		lang = await self._db.get_language()
		tr = get_translator(lang)
		tail_seed = random.randrange(2**31)
		try:
			image_bytes = render_event(
				event, avatars, tail_rng=random.Random(tail_seed), lang=lang, show_diff=False,
			)
		except Exception:
			log.exception("Failed to render event card for %s", event.repository)
			return []

		receipts: list[SentNotification] = []
		for sub in matched:
			transport = self._transports[sub.transport]
			try:
				receipt = await transport.send_photo(sub, image_bytes, event, avatars, tr, tail_seed)
				if receipt is not None:
					receipts.append(receipt)
			except Exception:
				log.exception(
					"Failed to deliver event card via %s to subscription #%d",
					sub.transport, sub.id,
				)

		if isinstance(event, PullRequestEvent) and event.action == "opened" and event.mergeable is None and receipts:
			task = asyncio.create_task(
				self.poll_mergeability_and_update(event, avatars, lang, receipts)
			)
			self._bg_tasks.add(task)
			task.add_done_callback(self._bg_tasks.discard)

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
	) -> bool:
		"""Poll PR mergeability while None and update delivered cards across all transports."""
		for delay in retry_delays:
			await asyncio.sleep(delay)
			mergeable = await status_fetcher(event.platform, event.repository, event.number)
			if mergeable is None:
				continue

			event.mergeable = mergeable
			try:
				updated_bytes = render_event(event, avatars, lang=lang)
			except Exception:
				log.exception("Failed to re-render PR #%d after mergeability update", event.number)
				return False

			tr = get_translator(lang)
			for receipt in receipts:
				transport = self._transports.get(receipt.transport)
				if transport is None:
					continue
				try:
					await transport.edit_photo(receipt, updated_bytes, event, tr)
				except Exception:
					log.exception("Failed to edit %s card (msg %s)", receipt.transport, receipt.message_id)
			return True

		return False

	async def close(self) -> None:
		for task in list(self._bg_tasks):
			task.cancel()
		if self._bg_tasks:
			await asyncio.gather(*self._bg_tasks, return_exceptions=True)
		for transport in self._transports.values():
			await transport.close()

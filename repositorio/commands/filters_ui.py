"""Shared single & batch binding/filter keyboard UI for DM (`cfg:`) and Group (`grpcfg:`)."""

from __future__ import annotations
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from html import escape
import json
from typing import TYPE_CHECKING

from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter
from aiogram.types import (
	CallbackQuery,
	ForceReply,
	InlineKeyboardButton,
	InlineKeyboardMarkup,
	Message,
)

from ..consts import CARD_SIZE_MODES, DEFAULT_CARD_SIZE_MODE, DEFAULT_LANGUAGE
from ..database import Database, Repository, Subscription
from ..filters import (
	parse_filter_rules,
	serialize_filter_rules,
	split_rule_tokens,
	validate_filter_rule,
)
from ..i18n import Translator, available_locales, get_translator, get_user_translator
from ..platforms import format_repo_link, get_event_label, get_platform, get_platform_events
from ..transports import (
	DELIVERY_MODES,
	SILENT_MODES,
	VALID_EVENTS,
	build_dry_run_event,
	mask_subscription_target,
	normalize_ping_handles,
	parse_event_pings,
	serialize_event_pings,
)
from ..utils.text import strip_telegram_html

if TYPE_CHECKING:
	from ..transports import NotificationDispatcher

_dispatcher: NotificationDispatcher | None = None


def set_dispatcher(dispatcher: NotificationDispatcher) -> None:
	"""Attach NotificationDispatcher for per-binding dry-run test delivery."""
	global _dispatcher
	_dispatcher = dispatcher

_KIND_META: dict[str, tuple[str, str, str, str, str, str, str, str, str, str, str]] = {
	"branch": (
		"branch_filter", "brs", "bstar", "bclr", "bin", "btog", "bdel",
		"bot.filter_branches_title", "bot.filter_branches_tip", "bot.filter_prompt_branch", "bot.batch_branches_header",
	),
	"user": (
		"user_filter", "usrs", "ustar", "uclr", "uin", "utog", "udel",
		"bot.filter_users_title", "bot.filter_users_tip", "bot.filter_prompt_user", "bot.batch_users_header",
	),
	"path": (
		"path_filter", "pts", "pstar", "pclr", "pin", "ptog", "pdel",
		"bot.filter_paths_title", "bot.filter_paths_tip", "bot.filter_prompt_path", "bot.batch_paths_header",
	),
}


def _next_cycle(options: tuple[str, ...], current: str) -> str:
	try:
		idx = options.index(current)
	except ValueError:
		return options[0]
	return options[(idx + 1) % len(options)]


def _parse_topic_input(raw: str) -> int | None:
	cleaned = (raw or "").strip()
	if not cleaned:
		return None
	if cleaned.isdigit():
		return int(cleaned)
	# Match https://t.me/c/123456/789 or https://t.me/c/123456/789/1000
	if "t.me/c/" in cleaned:
		tail = cleaned.split("t.me/c/", 1)[1].strip("/")
		segs = tail.split("/")
		if len(segs) >= 2 and segs[1].isdigit():
			return int(segs[1])
	return None

_CHOICE_CACHE_MAX = 512
_PAGE_SIZE = 8
BATCH_PREVIEW_LIMIT = 3

# Repo-level live API cache: (repo_id, "branch"|"user") -> choices
_repo_choice_cache: OrderedDict[tuple[int, str], list[str]] = OrderedDict()
# Merged batch choices cache: (chat_id, user_id, prefix, kind) -> choices
_batch_choice_cache: dict[tuple[int, int, str, str], list[str]] = {}
# Distinct removable rules snapshot for batch deletion by index
_batch_rule_cache: dict[tuple[int, int, str, str], list[str]] = {}


@dataclass(slots=True)
class BatchSession:
	sub_ids: list[int]
	back_cb: str
	transport_filter: str | None = None  # None | "telegram" | "discord"


@dataclass(slots=True)
class PendingRuleInput:
	sub_id: int  # 0 when editing a batch session
	kind: str  # "branch" | "user"
	prefix: str  # "cfg" | "grpcfg"
	back_cb: str


_batch_sessions: dict[tuple[int, int, str], BatchSession] = {}
_pending_inputs: dict[tuple[int, int], PendingRuleInput] = {}


CARD_SIZE_KEYS: dict[str, str] = {
	"auto": "bot.cfg_card_size_auto",
	"4:1": "bot.cfg_card_size_4_1",
	"3:1": "bot.cfg_card_size_3_1",
	"tail": "bot.cfg_card_size_tail",
	"2:1": "bot.cfg_card_size_2_1",
	"16:9": "bot.cfg_card_size_16_9",
}


async def safe_answer_callback(
	callback: CallbackQuery,
	text: str = "",
	*,
	show_alert: bool = False,
) -> None:
	"""Answer callback with plain text (Telegram toasts/alerts do not parse HTML tags)."""
	plain = strip_telegram_html(text) if text else ""
	short_text = (plain[:192] + "...") if len(plain) > 195 else plain
	try:
		if short_text:
			await callback.answer(short_text, show_alert=show_alert)
		else:
			await callback.answer()
	except TelegramBadRequest:
		if show_alert and plain and callback.message is not None:
			await callback.message.answer(escape(plain))


async def safe_answer_alert(callback: CallbackQuery, text: str) -> None:
	"""Answer callback as an alert, falling back to a message if query expired."""
	await safe_answer_callback(callback, text, show_alert=True)


def format_test_delivery_summary(
	tr: Translator,
	*,
	total: int,
	sent: int,
	filtered: int,
	errors: list[str],
	sub_id: int | None = None,
) -> str:
	"""Format dry-run test delivery outcome for single-binding or repository-wide checks."""
	if sub_id is not None:
		if errors:
			return tr.t("bot.cfg_test_sub_failed", id=sub_id, error="; ".join(errors))
		if sent > 0:
			return tr.t("bot.cfg_test_sub_ok", id=sub_id)
		return tr.t("bot.cfg_test_sub_filtered", id=sub_id)

	if errors:
		head = tr.t("bot.cfg_test_failed", failed=len(errors), error="; ".join(errors))
		if sent > 0 or filtered > 0:
			extra = tr.t("bot.cfg_test_sent_partial", sent=sent, filtered=filtered)
			return f"{head}\n{extra}"
		return head
	if sent > 0:
		if filtered > 0:
			return tr.t("bot.cfg_test_sent_partial", sent=sent, filtered=filtered)
		return tr.t("bot.cfg_test_sent", sent=sent)
	return tr.t("bot.cfg_test_filtered", total=total)


class HasPendingRuleInput(BaseFilter):
	"""Matches text messages replying to an active filter-rule prompt from the same user."""

	def __init__(self, prefix: str | None = None):
		self._prefix = prefix

	async def __call__(self, message: Message) -> bool:
		user = message.from_user
		if user is None or not message.text:
			return False
		pending = _pending_inputs.get((message.chat.id, user.id))
		if pending is None:
			return False
		if self._prefix is not None and pending.prefix != self._prefix:
			return False
		return True


def clear_ui_state() -> None:
	"""Clear in-memory caches, batch sessions, and pending prompts (primarily for tests)."""
	_repo_choice_cache.clear()
	_batch_choice_cache.clear()
	_batch_rule_cache.clear()
	_batch_sessions.clear()
	_pending_inputs.clear()


def set_batch_session(
	chat_id: int,
	user_id: int,
	prefix: str,
	sub_ids: list[int],
	back_cb: str,
	transport_filter: str | None = None,
) -> BatchSession:
	session = BatchSession(
		sub_ids=list(dict.fromkeys(sub_ids)),
		back_cb=back_cb,
		transport_filter=transport_filter,
	)
	_batch_sessions[(chat_id, user_id, prefix)] = session
	return session


def get_batch_session(chat_id: int, user_id: int, prefix: str) -> BatchSession | None:
	return _batch_sessions.get((chat_id, user_id, prefix))


def clear_batch_session(chat_id: int, user_id: int, prefix: str) -> None:
	_batch_sessions.pop((chat_id, user_id, prefix), None)


def _cache_repo_choices(repo_id: int, kind: str, items: list[str]) -> list[str]:
	key = (repo_id, kind)
	if key in _repo_choice_cache:
		_repo_choice_cache.move_to_end(key)
	_repo_choice_cache[key] = items
	while len(_repo_choice_cache) > _CHOICE_CACHE_MAX:
		_repo_choice_cache.popitem(last=False)
	return items


async def _get_choices(repo: Repository, kind: str, *, refresh: bool = False) -> list[str]:
	if kind == "path":
		return []
	key = (repo.id, kind)
	if not refresh and key in _repo_choice_cache:
		_repo_choice_cache.move_to_end(key)
		return _repo_choice_cache[key]
	adapter = get_platform(repo.platform)
	if adapter is None:
		return []
	try:
		items = await (adapter.fetch_branches(repo.full_name) if kind == "branch" else adapter.fetch_users(repo.full_name))
	except Exception:
		items = []
	return _cache_repo_choices(repo.id, kind, items)


async def _get_batch_choices(
	pairs: list[tuple[Repository, Subscription]],
	kind: str,
	cache_key: tuple[int, int, str, str],
	*,
	refresh: bool = False,
) -> list[str]:
	if not refresh and cache_key in _batch_choice_cache:
		return _batch_choice_cache[cache_key]

	unique_repos: list[Repository] = []
	seen_ids: set[int] = set()
	for repo, _ in pairs:
		if repo.id not in seen_ids:
			seen_ids.add(repo.id)
			unique_repos.append(repo)

	sem = asyncio.Semaphore(6)

	async def _fetch_one(r: Repository) -> list[str]:
		async with sem:
			return await _get_choices(r, kind, refresh=refresh)

	# Cap concurrent remote fetches at first 15 unique repos for speed
	results = await asyncio.gather(*(_fetch_one(r) for r in unique_repos[:15]))
	merged: list[str] = []
	seen_items: set[str] = set()
	for items in results:
		for item in items:
			norm = item.lower() if kind == "user" else item
			if norm not in seen_items:
				seen_items.add(norm)
				merged.append(item)

	if kind == "branch":
		priority = {"main": 0, "master": 1, "develop": 2, "dev": 3}
		merged.sort(key=lambda n: (priority.get(n, 10), n.lower()))

	_batch_choice_cache[cache_key] = merged
	return merged


def format_events_summary(events_raw: str) -> str:
	"""Format stored event filter value for compact UI/text display."""
	if events_raw == "all":
		return "all"
	try:
		items = json.loads(events_raw)
		if isinstance(items, list):
			return ", ".join(str(item) for item in items)
	except (json.JSONDecodeError, TypeError):
		pass
	return events_raw


def format_rules_summary(raw_filter: str, default_label: str = "* (all)") -> str:
	rules = parse_filter_rules(raw_filter)
	if not rules:
		return default_label
	return ", ".join(rules)


def _norm_user_rule(rule: str) -> str:
	if rule.startswith("!"):
		return "!" + rule[1:].lstrip("@")
	return rule.lstrip("@")


def _parse_event_set(events_raw: str) -> set[str] | None:
	if events_raw == "all":
		return None
	try:
		items = json.loads(events_raw)
		if isinstance(items, list):
			return {str(x) for x in items}
	except (json.JSONDecodeError, TypeError):
		pass
	return None


def _batch_valid_events(pairs: list[tuple[Repository, Subscription]]) -> tuple[str, ...]:
	seen: list[str] = []
	for repo, _ in pairs:
		for ev in get_platform_events(repo.platform):
			if ev not in seen:
				seen.append(ev)
	return tuple(seen) if seen else VALID_EVENTS


def compute_toggled_events(
	current_events: str,
	toggled: str,
	valid_events: tuple[str, ...] = VALID_EVENTS,
) -> tuple[str | None, str]:
	"""Compute updated event filter string when toggling an event button in single UI."""
	if toggled == "all":
		return "all", ""
	if toggled not in valid_events:
		return None, "invalid"

	active = _parse_event_set(current_events)
	if active is None:
		return json.dumps([toggled]), ""

	if toggled in active:
		remaining = [ev for ev in valid_events if ev in active and ev != toggled]
		if not remaining:
			return None, "empty"
		return json.dumps(remaining), ""

	updated = [ev for ev in valid_events if ev in active or ev == toggled]
	return json.dumps(updated), ""


def compute_batch_event_updates(
	subs: list[Subscription],
	toggled: str,
	valid_events: tuple[str, ...] = VALID_EVENTS,
) -> tuple[list[tuple[int, str]] | None, str]:
	"""Compute `(sub_id, new_events)` pairs for toggling *toggled* across multiple bindings."""
	if toggled == "all":
		updates = [(sub.id, "all") for sub in subs if sub.events != "all"]
		return updates, ""
	if toggled not in valid_events:
		return None, "invalid"

	def _has_event(sub: Subscription) -> bool:
		active = _parse_event_set(sub.events)
		return active is None or toggled in active

	all_have = all(_has_event(sub) for sub in subs)
	updates: list[tuple[int, str]] = []

	if all_have:
		would_empty_all = True
		for sub in subs:
			active = _parse_event_set(sub.events)
			if active is None:
				remaining = [ev for ev in valid_events if ev != toggled]
			else:
				remaining = [ev for ev in valid_events if ev in active and ev != toggled]
			if remaining:
				would_empty_all = False
				new_val = json.dumps(remaining)
				if new_val != sub.events:
					updates.append((sub.id, new_val))
		if would_empty_all:
			return None, "empty"
		return updates, ""

	for sub in subs:
		active = _parse_event_set(sub.events)
		if active is None or toggled in active:
			continue
		updated = [ev for ev in valid_events if ev in active or ev == toggled]
		updates.append((sub.id, json.dumps(updated)))
	return updates, ""


def validate_and_serialize_cli_rules(tokens: list[str]) -> tuple[str | None, str | None]:
	"""Validate rule tokens from CLI commands; returns ``(serialized_or_None, error_msg)``."""
	if not tokens:
		return None, "Empty rules"
	if len(tokens) == 1 and tokens[0].lower() in ("*", "all", "clear", "reset"):
		return "*", None

	cleaned: list[str] = []
	for token in tokens:
		rule = token.strip()
		if not rule:
			continue
		err = validate_filter_rule(rule)
		if err is not None:
			return None, f"{rule}: {err}"
		if rule not in cleaned:
			cleaned.append(rule)

	if not cleaned:
		return "*", None
	return serialize_filter_rules(cleaned), None


async def safe_edit_message(message: Message, text: str, reply_markup: InlineKeyboardMarkup) -> None:
	try:
		await message.edit_text(text, reply_markup=reply_markup)
	except TelegramBadRequest as exc:
		if "message is not modified" not in str(exc).lower():
			raise


def collect_distinct_rules_with_counts(
	subs: list[Subscription],
	kind: str,
) -> list[tuple[str, int]]:
	"""Collect ALL unique existing rules across every selected binding alongside occurrence counts."""
	attr = _KIND_META[kind][0]
	counts: OrderedDict[str, int] = OrderedDict()
	for sub in subs:
		raw = getattr(sub, attr)
		seen_in_sub: set[str] = set()
		for rule in parse_filter_rules(raw):
			if rule in seen_in_sub:
				continue
			seen_in_sub.add(rule)
			counts[rule] = counts.get(rule, 0) + 1
	return list(counts.items())


def build_binding_detail_view(
	repo: Repository,
	sub: Subscription,
	tr: Translator,
	*,
	prefix: str = "cfg",
	back_cb: str | None = None,
	allow_delete: bool = True,
	target_display: str | None = None,
	chat_titles: dict[int, str] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render main binding view: Events + Branches, Users + Paths, Topic + Configure, Unbind + Test + Back."""
	masked = target_display or mask_subscription_target(sub, chat_titles=chat_titles)
	ev_summary = format_events_summary(sub.events)
	branch_rules = parse_filter_rules(sub.branch_filter)
	user_rules = parse_filter_rules(sub.user_filter)
	path_rules = parse_filter_rules(sub.path_filter)
	branch_summary = format_rules_summary(sub.branch_filter, tr.t("bot.filter_all_default"))
	user_summary = format_rules_summary(sub.user_filter, tr.t("bot.filter_all_default"))
	path_summary = format_rules_summary(sub.path_filter, tr.t("bot.filter_all_default"))
	topic_label = (
		f"#{sub.thread_title or sub.thread_id}" if sub.thread_id > 0 else tr.t("bot.cfg_topic_none")
	)

	adapter = get_platform(repo.platform)
	show_br = adapter.supports_branch_filter if adapter else True
	show_us = adapter.supports_user_filter if adapter else True
	show_pt = adapter.supports_path_filter if adapter else True

	if show_br and show_us and show_pt:
		text = tr.t(
			"bot.cfg_sub_detail",
			id=sub.id,
			repo=format_repo_link(repo.platform, repo.full_name),
			target=escape(masked),
			transport=sub.transport,
			topic=escape(topic_label),
			events=escape(ev_summary),
			branch=escape(branch_summary),
			users=escape(user_summary),
			paths=escape(path_summary),
		)
	else:
		base_lines = [
			f"<b>#{sub.id}</b>, {format_repo_link(repo.platform, repo.full_name)}",
			f"Target: {escape(masked)} (<code>{sub.transport}</code>, <code>{escape(topic_label)}</code>)",
			f"Events: <code>{escape(ev_summary)}</code>",
		]
		if show_br:
			base_lines.append(f"Branches: <code>{escape(branch_summary)}</code>")
		if show_us:
			base_lines.append(f"Users: <code>{escape(user_summary)}</code>")
		if show_pt:
			base_lines.append(f"Paths: <code>{escape(path_summary)}</code>")
		text = "\n".join(base_lines)

	br_badge = f" ({len(branch_rules)})" if branch_rules else ""
	ur_badge = f" ({len(user_rules)})" if user_rules else ""
	pt_badge = f" ({len(path_rules)})" if path_rules else ""

	action_btns: list[InlineKeyboardButton] = [
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_events"), callback_data=f"{prefix}:evs:{sub.id}"),
	]
	if show_br:
		action_btns.append(
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_branches", badge=br_badge),
				callback_data=f"{prefix}:brs:{sub.id}:0",
			)
		)
	if show_us:
		action_btns.append(
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_users", badge=ur_badge),
				callback_data=f"{prefix}:usrs:{sub.id}:0",
			)
		)
	if show_pt:
		action_btns.append(
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_paths", badge=pt_badge),
				callback_data=f"{prefix}:pts:{sub.id}:0",
			)
		)
	if sub.transport == "telegram":
		action_btns.append(
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_topic", topic=topic_label),
				callback_data=f"{prefix}:thr:{sub.id}",
			)
		)
	action_btns.append(
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_configure"),
			callback_data=f"{prefix}:opts:{sub.id}",
		)
	)
	rows: list[list[InlineKeyboardButton]] = [action_btns[i : i + 2] for i in range(0, len(action_btns), 2)]

	resolved_back = back_cb or (f"{prefix}:repo:{repo.id}" if prefix == "cfg" else f"{prefix}:home")
	row_footer: list[InlineKeyboardButton] = []
	if allow_delete:
		row_footer.append(
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_unbind"), callback_data=f"{prefix}:delask:{sub.id}")
		)
	row_footer.append(
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_test_delivery"), callback_data=f"{prefix}:subtest:{sub.id}")
	)
	row_footer.append(InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=resolved_back))
	rows.append(row_footer)
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_binding_events_view(
	repo: Repository,
	sub: Subscription,
	tr: Translator,
	*,
	prefix: str = "cfg",
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render the Events toggle submenu for a single binding using platform event specs."""
	valid_events = get_platform_events(repo.platform)
	active = _parse_event_set(sub.events)
	is_all = active is None
	text = tr.t("bot.cfg_events_title", id=sub.id, repo=format_repo_link(repo.platform, repo.full_name))
	ev_buttons = [
		(
			ev,
			get_event_label(repo.platform, ev, tr),
			InlineKeyboardButton(
				text=("✅ " if (active is not None and ev in active) else "") + get_event_label(repo.platform, ev, tr),
				callback_data=f"{prefix}:ev:{sub.id}:{ev}",
			),
		)
		for ev in valid_events
	]
	all_btn = InlineKeyboardButton(text=("✅ " if is_all else "") + "all", callback_data=f"{prefix}:ev:{sub.id}:all")
	rows: list[list[InlineKeyboardButton]]
	if any(len(lbl) > 14 for _, lbl, _ in ev_buttons):
		rows = [[all_btn]] + [[btn] for _, _, btn in ev_buttons]
	elif len(ev_buttons) <= 5:
		rows = [[all_btn] + [btn for _, _, btn in ev_buttons[:2]]]
		if ev_buttons[2:]:
			rows.append([btn for _, _, btn in ev_buttons[2:]])
	else:
		rows = [[all_btn]] + [[btn for _, _, btn in ev_buttons[i : i + 2]] for i in range(0, len(ev_buttons), 2)]
	rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:sub:{sub.id}")])
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_binding_options_view(
	repo: Repository,
	sub: Subscription,
	tr: Translator,
	*,
	prefix: str = "cfg",
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render secondary delivery/card/language settings strictly 2 per row without status spam."""
	text = tr.t("bot.cfg_opts_title", id=sub.id, repo=format_repo_link(repo.platform, repo.full_name))
	adapter = get_platform(repo.platform)
	show_diff = adapter.supports_diff if adapter else True
	mode = sub.delivery_mode or ("link_preview" if sub.link_preview else "photo")
	mode_label = tr.t(f"bot.cfg_mode_{mode}") if sub.transport == "telegram" else tr.t("bot.cfg_mode_photo")
	size_mode = sub.card_size or DEFAULT_CARD_SIZE_MODE
	size_label = tr.t(CARD_SIZE_KEYS.get(size_mode, "bot.cfg_card_size_auto"))
	diff_state = tr.t("bot.cfg_state_on" if sub.show_diff else "bot.cfg_state_off")
	btn_state = tr.t("bot.cfg_state_on" if sub.show_buttons else "bot.cfg_state_off")
	silent_label = tr.t(f"bot.cfg_silent_{sub.silent_mode or 'smart'}")
	lang_label = get_translator(sub.lang or DEFAULT_LANGUAGE).label

	rows: list[list[InlineKeyboardButton]] = []
	if sub.transport == "telegram":
		opt_btns = [
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_format", mode=mode_label), callback_data=f"{prefix}:fmt:{sub.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_card_size", mode=size_label), callback_data=f"{prefix}:csz:{sub.id}"),
		]
		if show_diff:
			opt_btns.append(
				InlineKeyboardButton(text=tr.t("bot.cfg_btn_diff_toggle", state=diff_state), callback_data=f"{prefix}:diff:{sub.id}")
			)
		pings_map = parse_event_pings(sub.event_pings)
		ping_total = len({h.lower() for handles in pings_map.values() for h in handles})
		ping_badge = f" ({ping_total})" if ping_total else ""
		opt_btns.extend([
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_buttons_toggle", state=btn_state), callback_data=f"{prefix}:btns:{sub.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_silent", mode=silent_label), callback_data=f"{prefix}:sil:{sub.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_lang", lang=lang_label), callback_data=f"{prefix}:lng:{sub.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_pings", badge=ping_badge), callback_data=f"{prefix}:pgs:{sub.id}"),
		])
		rows = [opt_btns[i : i + 2] for i in range(0, len(opt_btns), 2)]
	else:
		rows.append([
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_card_size", mode=size_label), callback_data=f"{prefix}:csz:{sub.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_lang", lang=lang_label), callback_data=f"{prefix}:lng:{sub.id}"),
		])
	rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:sub:{sub.id}")])
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _ping_event_label(platform: str, event_key: str, tr: Translator) -> str:
	if event_key == "all":
		return tr.t("bot.cfg_pings_all")
	return get_event_label(platform, event_key, tr)


def build_binding_pings_view(
	repo: Repository,
	sub: Subscription,
	tr: Translator,
	*,
	prefix: str = "cfg",
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render per-event ping configuration submenu (``all`` + each platform event)."""
	pings = parse_event_pings(sub.event_pings)
	valid_events = get_platform_events(repo.platform)
	ordered_keys = ("all",) + valid_events

	lines = [tr.t("bot.cfg_pings_title", id=sub.id, repo=format_repo_link(repo.platform, repo.full_name))]
	if pings:
		for key in ordered_keys:
			handles = pings.get(key)
			if handles:
				lbl = _ping_event_label(repo.platform, key, tr)
				lines.append(f"• {escape(lbl)}: <code>{escape(' '.join(handles))}</code>")
		for key, handles in pings.items():
			if key not in ordered_keys and handles:
				lines.append(f"• {escape(key)}: <code>{escape(' '.join(handles))}</code>")
	else:
		lines.append(tr.t("bot.cfg_pings_empty"))

	ev_buttons: list[InlineKeyboardButton] = []
	for key in valid_events:
		handles = pings.get(key, ())
		lbl = _ping_event_label(repo.platform, key, tr)
		badge = f" ({len(handles)})" if handles else ""
		ev_buttons.append(InlineKeyboardButton(text=f"{lbl}{badge}", callback_data=f"{prefix}:pge:{sub.id}:{key}"))

	all_handles = pings.get("all", ())
	all_badge = f" ({len(all_handles)})" if all_handles else ""
	all_btn = InlineKeyboardButton(
		text=f"{tr.t('bot.cfg_pings_all')}{all_badge}",
		callback_data=f"{prefix}:pge:{sub.id}:all",
	)
	rows: list[list[InlineKeyboardButton]] = [[all_btn]]
	if any(len(b.text) > 16 for b in ev_buttons):
		rows.extend([[btn] for btn in ev_buttons])
	else:
		rows.extend([ev_buttons[i : i + 2] for i in range(0, len(ev_buttons), 2)])

	footer: list[InlineKeyboardButton] = []
	if pings:
		footer.append(InlineKeyboardButton(text=tr.t("bot.cfg_pings_btn_clear_all"), callback_data=f"{prefix}:pgclr:{sub.id}"))
	footer.append(InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:opts:{sub.id}"))
	rows.append(footer)
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def build_binding_ping_event_view(
	repo: Repository,
	sub: Subscription,
	event_key: str,
	tr: Translator,
	*,
	prefix: str = "cfg",
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render handles list and add/remove controls for a single event ping rule."""
	norm_key = (event_key or "all").strip().lower()
	pings = parse_event_pings(sub.event_pings)
	handles = pings.get(norm_key, [])
	ev_label = _ping_event_label(repo.platform, norm_key, tr)
	lines = [tr.t("bot.cfg_pings_event_title", event=escape(ev_label), id=sub.id, repo=format_repo_link(repo.platform, repo.full_name))]
	if handles:
		lines.append(f"<code>{escape(' '.join(handles))}</code>")
	else:
		lines.append(tr.t("bot.cfg_pings_event_empty"))

	rows: list[list[InlineKeyboardButton]] = []
	rem_btns = [
		InlineKeyboardButton(text=f"❌ {h}", callback_data=f"{prefix}:pgd:{sub.id}:{norm_key}:{idx}")
		for idx, h in enumerate(handles)
	]
	rows.extend([rem_btns[i : i + 2] for i in range(0, len(rem_btns), 2)])

	action_row = [InlineKeyboardButton(text=tr.t("bot.cfg_pings_btn_add"), callback_data=f"{prefix}:pga:{sub.id}:{norm_key}")]
	if handles:
		action_row.append(InlineKeyboardButton(text=tr.t("bot.cfg_pings_btn_clear"), callback_data=f"{prefix}:pgc:{sub.id}:{norm_key}"))
	rows.append(action_row)
	rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:pgs:{sub.id}")])
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def build_batch_detail_view(
	pairs: list[tuple[Repository, Subscription]],
	tr: Translator,
	*,
	prefix: str,
	back_cb: str,
	allow_delete: bool = True,
	transport_filter: str | None = None,
	chat_titles: dict[int, str] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render compact multi-binding batch editor delegating Events & Configure to 2-column submenus."""
	subs = [sub for _, sub in pairs]
	items_plural = tr.plural("binding", len(pairs))
	lines = [tr.t("bot.batch_title", items=items_plural), ""]

	preview_pairs = pairs[:BATCH_PREVIEW_LIMIT]
	for repo, sub in preview_pairs:
		masked = mask_subscription_target(sub, chat_titles=chat_titles)
		ev_s = format_events_summary(sub.events)
		br_s = format_rules_summary(sub.branch_filter, tr.t("bot.filter_all_default"))
		ur_s = format_rules_summary(sub.user_filter, tr.t("bot.filter_all_default"))
		pt_s = format_rules_summary(sub.path_filter, tr.t("bot.filter_all_default"))
		lines.append(
			f"• <b>#{sub.id}</b> {format_repo_link(repo.platform, repo.full_name)} ({escape(masked)})\n"
			f"  <code>{escape(ev_s)}</code> | 🌿 <code>{escape(br_s)}</code> | 👤 <code>{escape(ur_s)}</code> | 📁 <code>{escape(pt_s)}</code>"
		)

	remaining = len(pairs) - len(preview_pairs)
	if remaining > 0:
		lines.append(tr.t("bot.batch_more_preview", count=remaining))

	br_distinct = collect_distinct_rules_with_counts(subs, "branch")
	ur_distinct = collect_distinct_rules_with_counts(subs, "user")
	pt_distinct = collect_distinct_rules_with_counts(subs, "path")
	br_badge = f" ({len(br_distinct)})" if br_distinct else ""
	ur_badge = f" ({len(ur_distinct)})" if ur_distinct else ""
	pt_badge = f" ({len(pt_distinct)})" if pt_distinct else ""

	rows: list[list[InlineKeyboardButton]] = [
		[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_events"), callback_data=f"{prefix}:m:evs"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_branches", badge=br_badge), callback_data=f"{prefix}:m:brs:0"),
		],
		[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_users", badge=ur_badge), callback_data=f"{prefix}:m:usrs:0"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_paths", badge=pt_badge), callback_data=f"{prefix}:m:pts:0"),
		],
	]

	row_opts: list[InlineKeyboardButton] = [
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_configure"), callback_data=f"{prefix}:m:opts"),
	]
	if prefix == "cfg":
		flt_label = tr.t(
			"bot.batch_filter_cycle",
			mode=transport_filter or tr.t("bot.batch_filter_all"),
		)
		row_opts.append(InlineKeyboardButton(text=flt_label, callback_data=f"{prefix}:m:flt"))
	rows.append(row_opts)

	row_footer = []
	if allow_delete:
		row_footer.append(
			InlineKeyboardButton(
				text=tr.t("bot.batch_btn_unbind", items=items_plural),
				callback_data=f"{prefix}:m:delask",
			)
		)
	row_footer.append(InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb))
	rows.append(row_footer)
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def build_batch_events_view(
	pairs: list[tuple[Repository, Subscription]],
	tr: Translator,
	*,
	prefix: str,
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render the Events toggle submenu for a multi-binding batch session."""
	subs = [sub for _, sub in pairs]
	valid_events = _batch_valid_events(pairs)
	items_plural = tr.plural("binding", len(pairs))
	text = tr.t("bot.batch_events_title", items=items_plural)

	all_count = sum(1 for sub in subs if sub.events == "all")
	all_badge = "✅ " if all_count == len(subs) else ("◐ " if all_count > 0 else "")
	all_btn = InlineKeyboardButton(text=f"{all_badge}all", callback_data=f"{prefix}:m:ev:all")
	single_plat = pairs[0][0].platform if pairs and len({r.platform for r, _ in pairs}) == 1 else None

	def _ev_btn(ev: str) -> InlineKeyboardButton:
		cnt = sum(1 for sub in subs if (s := _parse_event_set(sub.events)) is None or ev in s)
		badge = "✅ " if cnt == len(subs) else ("◐ " if cnt > 0 else "")
		lbl = get_event_label(single_plat, ev, tr)
		return InlineKeyboardButton(text=f"{badge}{lbl}", callback_data=f"{prefix}:m:ev:{ev}")

	ev_btns = [_ev_btn(ev) for ev in valid_events]
	if len(ev_btns) <= 5 and all(len(b.text) <= 18 for b in ev_btns):
		rows = [[all_btn] + ev_btns[:2]]
		if ev_btns[2:]:
			rows.append(ev_btns[2:])
	else:
		rows = [[all_btn]] + [ev_btns[i : i + 2] for i in range(0, len(ev_btns), 2)]
	rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:m:open")])
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_batch_options_view(
	pairs: list[tuple[Repository, Subscription]],
	tr: Translator,
	*,
	prefix: str,
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render batch secondary settings strictly 2 per row without status spam."""
	subs = [sub for _, sub in pairs]
	items_plural = tr.plural("binding", len(pairs))
	text = tr.t("bot.batch_opts_title", items=items_plural)

	langs = {(s.lang or DEFAULT_LANGUAGE).lower() for s in subs}
	lang_lbl = get_translator(next(iter(langs))).label if len(langs) == 1 else "…"
	sizes = {(s.card_size or DEFAULT_CARD_SIZE_MODE).lower() for s in subs}
	size_lbl = tr.t(CARD_SIZE_KEYS.get(next(iter(sizes)), "bot.cfg_card_size_auto")) if len(sizes) == 1 else "…"

	tg_subs = [sub for sub in subs if sub.transport == "telegram"]
	rows: list[list[InlineKeyboardButton]] = []
	if tg_subs:
		modes = {s.delivery_mode or ("link_preview" if s.link_preview else "photo") for s in tg_subs}
		mode_lbl = tr.t(f"bot.cfg_mode_{next(iter(modes))}") if len(modes) == 1 else "…"
		diff_cnt = sum(1 for s in tg_subs if s.show_diff)
		btn_cnt = sum(1 for s in tg_subs if s.show_buttons)
		diff_state = tr.t("bot.cfg_state_on") if diff_cnt == len(tg_subs) else (tr.t("bot.cfg_state_off") if diff_cnt == 0 else "◐")
		btn_state = tr.t("bot.cfg_state_on") if btn_cnt == len(tg_subs) else (tr.t("bot.cfg_state_off") if btn_cnt == 0 else "◐")
		sil_modes = {s.silent_mode or "smart" for s in tg_subs}
		sil_lbl = tr.t(f"bot.cfg_silent_{next(iter(sil_modes))}") if len(sil_modes) == 1 else "…"
		rows.append([
			InlineKeyboardButton(text=tr.t("bot.batch_btn_format", mode=mode_lbl), callback_data=f"{prefix}:m:fmt"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_card_size", mode=size_lbl), callback_data=f"{prefix}:m:csz"),
		])
		rows.append([
			InlineKeyboardButton(text=tr.t("bot.batch_btn_diff_toggle", state=diff_state), callback_data=f"{prefix}:m:diff"),
			InlineKeyboardButton(text=tr.t("bot.batch_btn_buttons_toggle", state=btn_state), callback_data=f"{prefix}:m:btns"),
		])
		rows.append([
			InlineKeyboardButton(text=tr.t("bot.batch_btn_silent", mode=sil_lbl), callback_data=f"{prefix}:m:sil"),
			InlineKeyboardButton(text=tr.t("bot.batch_btn_lang", lang=lang_lbl), callback_data=f"{prefix}:m:lng"),
		])
	else:
		rows.append([
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_card_size", mode=size_lbl), callback_data=f"{prefix}:m:csz"),
			InlineKeyboardButton(text=tr.t("bot.batch_btn_lang", lang=lang_lbl), callback_data=f"{prefix}:m:lng"),
		])

	rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:m:open")])
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_rule_picker_view(
	repo: Repository,
	sub: Subscription,
	choices: list[str],
	page: int,
	kind: str,
	tr: Translator,
	*,
	prefix: str = "cfg",
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render ordered whitelist/blacklist + live API choice keyboard for a single binding."""
	attr, open_act, star_act, clr_act, in_act, tog_act, del_act, title_key, tip_key, _, _ = _KIND_META[kind]
	raw_value = getattr(sub, attr)
	rules = parse_filter_rules(raw_value)
	total_pages = max(1, (len(choices) + _PAGE_SIZE - 1) // _PAGE_SIZE)
	page = max(0, min(page, total_pages - 1))
	start = page * _PAGE_SIZE
	page_items = choices[start : start + _PAGE_SIZE]

	rules_display = (
		"\n".join(f"  {i + 1}. <code>{escape(rule)}</code>" for i, rule in enumerate(rules))
		if rules
		else tr.t("bot.filter_mode_all")
	)
	mode_label = (
		tr.t("bot.filter_mode_whitelist", rules=tr.plural("rule", len(rules)))
		if rules
		else tr.t("bot.filter_mode_all_badge")
	)
	no_choices_hint = "" if (choices or kind == "path") else f"\n<i>{tr.t('bot.filter_no_api_choices')}</i>"

	text = tr.t(
		title_key,
		id=sub.id,
		repo=format_repo_link(repo.platform, repo.full_name),
		mode=mode_label,
		rules=rules_display,
	) + f"\n\n{tr.t(tip_key)}{no_choices_hint}"

	rows: list[list[InlineKeyboardButton]] = [
		[
			InlineKeyboardButton(text="*", callback_data=f"{prefix}:{star_act}:{sub.id}:{page}"),
			InlineKeyboardButton(
				text=tr.t("bot.filter_btn_add_rule"),
				callback_data=f"{prefix}:{in_act}:{sub.id}",
			),
			InlineKeyboardButton(
				text=tr.t("bot.filter_btn_reset"),
				callback_data=f"{prefix}:{clr_act}:{sub.id}:{page}",
			),
		]
	]

	visible_set = {item.lower() for item in page_items} if kind == "user" else set(page_items)
	rule_pills: list[InlineKeyboardButton] = []
	for idx, rule in enumerate(rules):
		cmp_key = _norm_user_rule(rule).lower() if kind == "user" else rule
		if not rule.startswith("!") and cmp_key in visible_set:
			continue
		label = rule if len(rule) <= 22 else f"{rule[:19]}..."
		rule_pills.append(
			InlineKeyboardButton(
				text=f"✖ {label}",
				callback_data=f"{prefix}:{del_act}:{sub.id}:{idx}:{page}",
			)
		)
	for i in range(0, len(rule_pills), 2):
		rows.append(rule_pills[i : i + 2])

	rule_cmp = [_norm_user_rule(r).lower() for r in rules] if kind == "user" else rules
	choice_buttons: list[InlineKeyboardButton] = []
	for offset, item in enumerate(page_items):
		global_idx = start + offset
		key = item.lower() if kind == "user" else item
		if key in rule_cmp:
			badge = "✅ "
		elif f"!{key}" in rule_cmp:
			badge = "🚫 "
		else:
			badge = ""
		display = item if len(item) <= 24 else f"{item[:21]}..."
		choice_buttons.append(
			InlineKeyboardButton(
				text=f"{badge}{display}",
				callback_data=f"{prefix}:{tog_act}:{sub.id}:{global_idx}:{page}",
			)
		)
	for i in range(0, len(choice_buttons), 2):
		rows.append(choice_buttons[i : i + 2])

	if total_pages > 1:
		nav: list[InlineKeyboardButton] = []
		if page > 0:
			nav.append(InlineKeyboardButton(text="«", callback_data=f"{prefix}:{open_act}:{sub.id}:{page - 1}"))
		nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data=f"{prefix}:{open_act}:{sub.id}:{page}"))
		if page + 1 < total_pages:
			nav.append(InlineKeyboardButton(text="»", callback_data=f"{prefix}:{open_act}:{sub.id}:{page + 1}"))
		rows.append(nav)

	rows.append([
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:sub:{sub.id}")
	])
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


def build_batch_rule_picker_view(
	pairs: list[tuple[Repository, Subscription]],
	choices: list[str],
	page: int,
	kind: str,
	tr: Translator,
	*,
	prefix: str,
	rule_cache_key: tuple[int, int, str, str],
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render multi-binding rule picker: preview first 2-3, ALL removal variants in keyboard."""
	attr, open_act, star_act, clr_act, in_act, tog_act, del_act, _, tip_key, _, header_key = _KIND_META[kind]
	subs = [sub for _, sub in pairs]
	distinct_rules = collect_distinct_rules_with_counts(subs, kind)
	_batch_rule_cache[rule_cache_key] = [rule for rule, _ in distinct_rules]

	# Preview settings ONLY for the first 2-3 items in text
	preview_lines = []
	for repo, sub in pairs[:BATCH_PREVIEW_LIMIT]:
		raw = getattr(sub, attr)
		preview_lines.append(
			f"• <code>{escape(repo.full_name)}</code> (#{sub.id}): "
			f"<code>{escape(format_rules_summary(raw, tr.t('bot.filter_all_default')))}</code>"
		)
	remaining = len(pairs) - len(preview_lines)
	if remaining > 0:
		preview_lines.append(tr.t("bot.batch_more_preview", count=remaining))

	text = (
		tr.t(header_key, items=tr.plural("binding", len(pairs)), preview="\n".join(preview_lines))
		+ f"\n\n{tr.t(tip_key)}"
	)

	rows: list[list[InlineKeyboardButton]] = [
		[
			InlineKeyboardButton(text="*", callback_data=f"{prefix}:m:{star_act}:{page}"),
			InlineKeyboardButton(
				text=tr.t("bot.filter_btn_add_rule"),
				callback_data=f"{prefix}:m:{in_act}",
			),
			InlineKeyboardButton(
				text=tr.t("bot.filter_btn_reset"),
				callback_data=f"{prefix}:m:{clr_act}:{page}",
			),
		]
	]

	# ALL unique rules across ALL selected bindings are shown as removal pills in the keyboard
	total = len(subs)
	rule_pills: list[InlineKeyboardButton] = []
	for r_idx, (rule, count) in enumerate(distinct_rules):
		short = rule if len(rule) <= 18 else f"{rule[:15]}..."
		suffix = f" ({count}/{total})" if count < total else ""
		rule_pills.append(
			InlineKeyboardButton(
				text=f"✖ {short}{suffix}",
				callback_data=f"{prefix}:m:{del_act}:{r_idx}:{page}",
			)
		)
	for i in range(0, len(rule_pills), 2):
		rows.append(rule_pills[i : i + 2])

	total_pages = max(1, (len(choices) + _PAGE_SIZE - 1) // _PAGE_SIZE)
	page = max(0, min(page, total_pages - 1))
	start = page * _PAGE_SIZE
	page_items = choices[start : start + _PAGE_SIZE]

	sub_rule_sets = [
		([_norm_user_rule(r).lower() for r in parse_filter_rules(sub.user_filter)]
		 if kind == "user"
		 else parse_filter_rules(getattr(sub, attr)))
		for sub in subs
	]
	choice_buttons: list[InlineKeyboardButton] = []
	for offset, item in enumerate(page_items):
		global_idx = start + offset
		key = item.lower() if kind == "user" else item
		match_cnt = sum(1 for rs in sub_rule_sets if key in rs)
		if match_cnt == total and total > 0:
			badge = "✅ "
		elif match_cnt > 0:
			badge = "◐ "
		else:
			badge = ""
		display = item if len(item) <= 24 else f"{item[:21]}..."
		choice_buttons.append(
			InlineKeyboardButton(
				text=f"{badge}{display}",
				callback_data=f"{prefix}:m:{tog_act}:{global_idx}:{page}",
			)
		)
	for i in range(0, len(choice_buttons), 2):
		rows.append(choice_buttons[i : i + 2])

	if total_pages > 1:
		nav: list[InlineKeyboardButton] = []
		if page > 0:
			nav.append(InlineKeyboardButton(text="«", callback_data=f"{prefix}:m:{open_act}:{page - 1}"))
		nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data=f"{prefix}:m:{open_act}:{page}"))
		if page + 1 < total_pages:
			nav.append(InlineKeyboardButton(text="»", callback_data=f"{prefix}:m:{open_act}:{page + 1}"))
		rows.append(nav)

	rows.append([
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:m:open")
	])
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _toggle_choice_rule(rules: list[str], choice: str, *, case_insensitive: bool = False) -> list[str]:
	if case_insensitive:
		target_low = choice.lower()
		neg_low = f"!{target_low}"
		new_rules = [r for r in rules if _norm_user_rule(r).lower() not in (target_low, neg_low)]
		if len(new_rules) == len(rules):
			new_rules.append(choice)
		return new_rules

	new_rules = [r for r in rules if r not in (choice, f"!{choice}")]
	if len(new_rules) == len(rules):
		new_rules.append(choice)
	return new_rules


async def _update_rules(db: Database, sub: Subscription, kind: str, rules: list[str]) -> str:
	serialized = serialize_filter_rules(rules)
	if kind == "branch":
		await db.update_subscription_branches_by_id(sub.id, serialized)
		sub.branch_filter = serialized
	elif kind == "user":
		await db.update_subscription_users_by_id(sub.id, serialized)
		sub.user_filter = serialized
	else:
		await db.update_subscription_paths_by_id(sub.id, serialized)
		sub.path_filter = serialized
	return serialized


async def _bulk_update_rules(
	db: Database,
	pairs: list[tuple[Repository, Subscription]],
	kind: str,
	new_lists: list[list[str]],
) -> None:
	attr = _KIND_META[kind][0]
	updates: list[tuple[int, str]] = []
	for (_, sub), rules in zip(pairs, new_lists):
		serialized = serialize_filter_rules(rules)
		if getattr(sub, attr) != serialized:
			updates.append((sub.id, serialized))
			setattr(sub, attr, serialized)

	if not updates:
		return
	if kind == "branch":
		await db.bulk_update_subscription_branches(updates)
	elif kind == "user":
		await db.bulk_update_subscription_users(updates)
	else:
		await db.bulk_update_subscription_paths(updates)


_ACTION_TO_KIND = {
	"brs": "branch", "bstar": "branch", "bclr": "branch", "bin": "branch", "btog": "branch", "bdel": "branch",
	"usrs": "user", "ustar": "user", "uclr": "user", "uin": "user", "utog": "user", "udel": "user",
	"pts": "path", "pstar": "path", "pclr": "path", "pin": "path", "ptog": "path", "pdel": "path",
}


async def handle_filter_callback(
	callback: CallbackQuery,
	db: Database,
	tr: Translator,
	*,
	prefix: str,
	expected_chat_id: int | None = None,
) -> bool:
	"""Handle shared single (`sub/ev/brs/usrs/pts/fmt/diff/btns/sil/thr/...`) and batch (`m:*`) actions."""
	parts = (callback.data or "").split(":")
	if len(parts) < 3 or parts[0] != prefix:
		return False

	msg = callback.message
	if parts[1] == "m":
		return await _handle_batch_callback(
			callback, db, tr, parts=parts, prefix=prefix, expected_chat_id=expected_chat_id,
		)

	action = parts[1]
	sub_id = _safe_int(parts[2])
	chat_titles = await db.get_chat_titles()

	if action == "evs" and sub_id is not None:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		text, markup = build_binding_events_view(repo, sub, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "opts" and sub_id is not None:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		text, markup = build_binding_options_view(repo, sub, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "ev" and sub_id is not None and len(parts) >= 4:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		new_events, err = compute_toggled_events(sub.events, parts[3], valid_events=get_platform_events(repo.platform))
		if err == "empty":
			await safe_answer_callback(callback, tr.t("bot.cfg_ev_empty"), show_alert=True)
			return True
		if new_events is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		await db.update_subscription_events_by_id(sub.id, new_events)
		sub.events = new_events
		text, markup = build_binding_events_view(repo, sub, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("lng", "csz") and sub_id is not None:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		if action == "lng":
			lang_codes = tuple(loc.code for loc in available_locales()) or (DEFAULT_LANGUAGE,)
			new_lang = _next_cycle(lang_codes, (sub.lang or DEFAULT_LANGUAGE).lower())
			await db.update_subscription_lang_by_id(sub.id, new_lang)
			sub.lang = new_lang
		else:
			new_size = _next_cycle(CARD_SIZE_MODES, (sub.card_size or DEFAULT_CARD_SIZE_MODE).lower())
			await db.update_subscription_card_size_by_id(sub.id, new_size)
			sub.card_size = new_size
		text, markup = build_binding_options_view(repo, sub, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("lp", "fmt", "diff", "btns", "sil") and sub_id is not None:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		if sub.transport != "telegram":
			await callback.answer()
			return True
		if action == "lp":
			new_mode = "photo" if sub.link_preview else "link_preview"
			await db.update_subscription_delivery_mode_by_id(sub.id, new_mode)
			sub.delivery_mode = new_mode
			sub.link_preview = (new_mode == "link_preview")
		elif action == "fmt":
			new_mode = _next_cycle(DELIVERY_MODES, sub.delivery_mode or "photo")
			await db.update_subscription_delivery_mode_by_id(sub.id, new_mode)
			sub.delivery_mode = new_mode
			sub.link_preview = (new_mode == "link_preview")
		elif action == "diff":
			sub.show_diff = not sub.show_diff
			await db.update_subscription_show_diff_by_id(sub.id, sub.show_diff)
		elif action == "btns":
			sub.show_buttons = not sub.show_buttons
			await db.update_subscription_show_buttons_by_id(sub.id, sub.show_buttons)
		elif action == "sil":
			new_sil = _next_cycle(SILENT_MODES, sub.silent_mode or "smart")
			await db.update_subscription_silent_mode_by_id(sub.id, new_sil)
			sub.silent_mode = new_sil
		text, markup = build_binding_options_view(repo, sub, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "pgs" and sub_id is not None:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		text, markup = build_binding_pings_view(repo, sub, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "pgclr" and sub_id is not None:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		await db.update_subscription_event_pings_by_id(sub.id, "{}")
		sub.event_pings = "{}"
		text, markup = build_binding_pings_view(repo, sub, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "pge" and sub_id is not None and len(parts) >= 4:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		ev_key = parts[3].strip().lower()
		valid = ("all",) + get_platform_events(repo.platform)
		if ev_key not in valid:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		text, markup = build_binding_ping_event_view(repo, sub, ev_key, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "pga" and sub_id is not None and len(parts) >= 4:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None or msg is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, _sub = pair
		ev_key = parts[3].strip().lower()
		valid = ("all",) + get_platform_events(repo.platform)
		if ev_key not in valid:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		_pending_inputs[(msg.chat.id, callback.from_user.id)] = PendingRuleInput(
			sub_id=sub_id,
			kind=f"ping:{ev_key}",
			prefix=prefix,
			back_cb=f"{prefix}:pge:{sub_id}:{ev_key}",
		)
		ev_label = _ping_event_label(repo.platform, ev_key, tr)
		await msg.answer(tr.t("bot.cfg_pings_prompt", event=escape(ev_label)), reply_markup=ForceReply(selective=True))
		await callback.answer()
		return True

	if action == "pgc" and sub_id is not None and len(parts) >= 4:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		ev_key = parts[3].strip().lower()
		pings = parse_event_pings(sub.event_pings)
		pings.pop(ev_key, None)
		serialized = serialize_event_pings(pings)
		await db.update_subscription_event_pings_by_id(sub.id, serialized)
		sub.event_pings = serialized
		text, markup = build_binding_ping_event_view(repo, sub, ev_key, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "pgd" and sub_id is not None and len(parts) >= 5:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		idx = _safe_int(parts[4])
		if pair is None or idx is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		ev_key = parts[3].strip().lower()
		pings = parse_event_pings(sub.event_pings)
		handles = list(pings.get(ev_key, []))
		if 0 <= idx < len(handles):
			handles.pop(idx)
			if handles:
				pings[ev_key] = handles
			else:
				pings.pop(ev_key, None)
			serialized = serialize_event_pings(pings)
			await db.update_subscription_event_pings_by_id(sub.id, serialized)
			sub.event_pings = serialized
		text, markup = build_binding_ping_event_view(repo, sub, ev_key, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "thr" and sub_id is not None:
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None or msg is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		_pending_inputs[(msg.chat.id, callback.from_user.id)] = PendingRuleInput(
			sub_id=sub_id,
			kind="topic",
			prefix=prefix,
			back_cb=f"{prefix}:sub:{sub_id}",
		)
		await msg.answer(tr.t("bot.filter_prompt_topic"), reply_markup=ForceReply(selective=True))
		await callback.answer()
		return True

	if action == "subtest" and sub_id is not None:
		if _dispatcher is None:
			await safe_answer_alert(callback, tr.t("bot.cfg_test_no_dispatcher"))
			return True
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		target_repo = f"{repo.full_name[:-2]}/dry-run" if repo.full_name.endswith("/*") else repo.full_name
		event = build_dry_run_event(target_repo, repo.platform, sub=sub)
		delivered, filtered, errors = await _dispatcher.dispatch_detailed(event, subs_override=[sub])
		summary = format_test_delivery_summary(
			tr,
			total=1,
			sent=len(delivered),
			filtered=filtered,
			errors=errors,
			sub_id=sub.id,
		)
		await safe_answer_alert(callback, summary)
		return True

	kind = _ACTION_TO_KIND.get(action)
	if kind is None or sub_id is None:
		return False

	attr = _KIND_META[kind][0]
	if action in ("brs", "usrs", "pts"):
		page = _safe_int(parts[3]) if len(parts) >= 4 else 0
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		choices = await _get_choices(repo, kind, refresh=(page == 0))
		text, markup = build_rule_picker_view(repo, sub, choices, page or 0, kind, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("btog", "utog", "ptog") and len(parts) >= 5:
		idx = _safe_int(parts[3])
		page = _safe_int(parts[4]) or 0
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None or idx is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		choices = await _get_choices(repo, kind, refresh=False)
		if idx < 0 or idx >= len(choices):
			choices = await _get_choices(repo, kind, refresh=True)
		if idx < 0 or idx >= len(choices):
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True

		raw = getattr(sub, attr)
		updated = _toggle_choice_rule(parse_filter_rules(raw), choices[idx], case_insensitive=(kind == "user"))
		await _update_rules(db, sub, kind, updated)
		text, markup = build_rule_picker_view(repo, sub, choices, page, kind, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("bdel", "udel", "pdel") and len(parts) >= 5:
		idx = _safe_int(parts[3])
		page = _safe_int(parts[4]) or 0
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None or idx is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		rules = parse_filter_rules(getattr(sub, attr))
		if 0 <= idx < len(rules):
			rules.pop(idx)
			await _update_rules(db, sub, kind, rules)
		choices = await _get_choices(repo, kind, refresh=False)
		text, markup = build_rule_picker_view(repo, sub, choices, page, kind, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("bstar", "ustar", "pstar"):
		page = _safe_int(parts[3]) if len(parts) >= 4 else 0
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		rules = parse_filter_rules(getattr(sub, attr))
		if "*" not in rules:
			rules.insert(0, "*")
			await _update_rules(db, sub, kind, rules)
		choices = await _get_choices(repo, kind, refresh=False)
		text, markup = build_rule_picker_view(repo, sub, choices, page or 0, kind, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("bclr", "uclr", "pclr"):
		page = _safe_int(parts[3]) if len(parts) >= 4 else 0
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		await _update_rules(db, sub, kind, [])
		choices = await _get_choices(repo, kind, refresh=False)
		text, markup = build_rule_picker_view(repo, sub, choices, page or 0, kind, tr, prefix=prefix)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("bin", "uin", "pin"):
		pair = await _load_scoped_sub(db, sub_id, expected_chat_id)
		if pair is None or msg is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		repo, sub = pair
		open_act, prompt_key = _KIND_META[kind][1], _KIND_META[kind][9]
		_pending_inputs[(msg.chat.id, callback.from_user.id)] = PendingRuleInput(
			sub_id=sub.id,
			kind=kind,
			prefix=prefix,
			back_cb=f"{prefix}:{open_act}:{sub.id}:0",
		)
		await msg.answer(
			tr.t(prompt_key, repo=escape(repo.full_name)),
			reply_markup=ForceReply(selective=True),
		)
		await callback.answer()
		return True

	return False


async def _load_batch_pairs(
	db: Database,
	session: BatchSession,
	expected_chat_id: int | None,
) -> list[tuple[Repository, Subscription]]:
	all_pairs = await db.get_subscriptions_by_ids(session.sub_ids)
	pairs: list[tuple[Repository, Subscription]] = []
	for repo, sub in all_pairs:
		if expected_chat_id is not None and (sub.transport != "telegram" or sub.chat_id != expected_chat_id):
			continue
		if session.transport_filter and sub.transport != session.transport_filter:
			continue
		pairs.append((repo, sub))
	return pairs


async def _handle_batch_callback(
	callback: CallbackQuery,
	db: Database,
	tr: Translator,
	*,
	parts: list[str],
	prefix: str,
	expected_chat_id: int | None,
) -> bool:
	msg = callback.message
	if msg is None:
		await callback.answer()
		return True

	user_id = callback.from_user.id
	session = get_batch_session(msg.chat.id, user_id, prefix)
	if session is None:
		await safe_answer_callback(callback, tr.t("bot.batch_expired"), show_alert=True)
		return True

	action = parts[2]
	pairs = await _load_batch_pairs(db, session, expected_chat_id)
	if not pairs and action != "flt":
		await safe_answer_callback(callback, tr.t("bot.batch_empty"), show_alert=True)
		return True
	chat_titles = await db.get_chat_titles()

	if action == "open":
		text, markup = build_batch_detail_view(
			pairs, tr, prefix=prefix, back_cb=session.back_cb, transport_filter=session.transport_filter, chat_titles=chat_titles,
		)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "evs":
		text, markup = build_batch_events_view(pairs, tr, prefix=prefix)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "opts":
		text, markup = build_batch_options_view(pairs, tr, prefix=prefix)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("lng", "csz"):
		subs = [sub for _, sub in pairs]
		if action == "lng":
			lang_codes = tuple(loc.code for loc in available_locales()) or (DEFAULT_LANGUAGE,)
			first_lang = (subs[0].lang or DEFAULT_LANGUAGE).lower()
			new_lang = _next_cycle(lang_codes, first_lang)
			updates = [(sub.id, new_lang) for sub in subs if (sub.lang or DEFAULT_LANGUAGE).lower() != new_lang]
			await db.bulk_update_subscription_lang(updates)
			for sub in subs:
				sub.lang = new_lang
		else:
			first_size = (subs[0].card_size or DEFAULT_CARD_SIZE_MODE).lower()
			new_size = _next_cycle(CARD_SIZE_MODES, first_size)
			updates = [(sub.id, new_size) for sub in subs if (sub.card_size or DEFAULT_CARD_SIZE_MODE).lower() != new_size]
			await db.bulk_update_subscription_card_size(updates)
			for sub in subs:
				sub.card_size = new_size

		text, markup = build_batch_options_view(pairs, tr, prefix=prefix)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action in ("lp", "fmt", "diff", "btns", "sil"):
		tg_subs = [sub for _, sub in pairs if sub.transport == "telegram"]
		if not tg_subs:
			await callback.answer()
			return True
		if action == "lp":
			target_state = not all(sub.link_preview for sub in tg_subs)
			updates = [(sub.id, target_state) for sub in tg_subs if sub.link_preview != target_state]
			await db.bulk_update_subscription_link_preview(updates)
			for sub in tg_subs:
				sub.delivery_mode = "link_preview" if target_state else "photo"
				sub.link_preview = target_state
		elif action == "fmt":
			first_mode = tg_subs[0].delivery_mode or "photo"
			new_mode = _next_cycle(DELIVERY_MODES, first_mode)
			updates = [(sub.id, new_mode) for sub in tg_subs if sub.delivery_mode != new_mode]
			await db.bulk_update_subscription_delivery_mode(updates)
			for sub in tg_subs:
				sub.delivery_mode = new_mode
				sub.link_preview = (new_mode == "link_preview")
		elif action == "diff":
			target_state = not all(sub.show_diff for sub in tg_subs)
			updates = [(sub.id, target_state) for sub in tg_subs if sub.show_diff != target_state]
			await db.bulk_update_subscription_show_diff(updates)
			for sub in tg_subs:
				sub.show_diff = target_state
		elif action == "btns":
			target_state = not all(sub.show_buttons for sub in tg_subs)
			updates = [(sub.id, target_state) for sub in tg_subs if sub.show_buttons != target_state]
			await db.bulk_update_subscription_show_buttons(updates)
			for sub in tg_subs:
				sub.show_buttons = target_state
		elif action == "sil":
			first_sil = tg_subs[0].silent_mode or "smart"
			new_sil = _next_cycle(SILENT_MODES, first_sil)
			updates = [(sub.id, new_sil) for sub in tg_subs if sub.silent_mode != new_sil]
			await db.bulk_update_subscription_silent_mode(updates)
			for sub in tg_subs:
				sub.silent_mode = new_sil

		text, markup = build_batch_options_view(pairs, tr, prefix=prefix)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "flt":
		cycle = (None, "telegram", "discord")
		next_idx = (cycle.index(session.transport_filter) + 1) % len(cycle)
		session.transport_filter = cycle[next_idx]
		filtered_pairs = await _load_batch_pairs(db, session, expected_chat_id)
		if not filtered_pairs:
			session.transport_filter = None
			filtered_pairs = await _load_batch_pairs(db, session, expected_chat_id)
			await safe_answer_callback(callback, tr.t("bot.batch_empty"), show_alert=False)
		text, markup = build_batch_detail_view(
			filtered_pairs, tr, prefix=prefix, back_cb=session.back_cb, transport_filter=session.transport_filter, chat_titles=chat_titles,
		)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "ev" and len(parts) >= 4:
		subs = [sub for _, sub in pairs]
		updates, err = compute_batch_event_updates(subs, parts[3], valid_events=_batch_valid_events(pairs))
		if err == "empty":
			await safe_answer_callback(callback, tr.t("bot.cfg_ev_empty"), show_alert=True)
			return True
		if updates is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return True
		await db.bulk_update_subscription_events(updates)
		by_id = dict(updates)
		for _, sub in pairs:
			if sub.id in by_id:
				sub.events = by_id[sub.id]
		text, markup = build_batch_events_view(pairs, tr, prefix=prefix)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	kind = _ACTION_TO_KIND.get(action)
	if kind is not None:
		attr = _KIND_META[kind][0]
		if action in ("brs", "usrs", "pts"):
			page = _safe_int(parts[3]) if len(parts) >= 4 else 0
			cache_key = (msg.chat.id, user_id, prefix, kind)
			choices = await _get_batch_choices(pairs, kind, cache_key, refresh=(page == 0))
			text, markup = build_batch_rule_picker_view(
				pairs, choices, page or 0, kind, tr, prefix=prefix, rule_cache_key=cache_key,
			)
			await safe_edit_message(msg, text, markup)
			await callback.answer()
			return True

		if action in ("btog", "utog", "ptog") and len(parts) >= 5:
			idx = _safe_int(parts[3])
			page = _safe_int(parts[4]) or 0
			cache_key = (msg.chat.id, user_id, prefix, kind)
			choices = await _get_batch_choices(pairs, kind, cache_key, refresh=False)
			if idx is None or idx < 0 or idx >= len(choices):
				await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
				return True

			target = choices[idx]
			cmp_key = target.lower() if kind == "user" else target
			sub_lists = [parse_filter_rules(getattr(sub, attr)) for _, sub in pairs]

			def _has(rules: list[str]) -> bool:
				if kind == "user":
					return any(_norm_user_rule(r).lower() == cmp_key for r in rules)
				return target in rules

			all_have = all(_has(rs) for rs in sub_lists)
			new_lists: list[list[str]] = []
			if all_have:
				for rs in sub_lists:
					if kind == "user":
						new_lists.append([r for r in rs if _norm_user_rule(r).lower() != cmp_key])
					else:
						new_lists.append([r for r in rs if r != target])
			else:
				for rs in sub_lists:
					if _has(rs):
						new_lists.append(rs)
					else:
						new_lists.append(rs + [target])

			await _bulk_update_rules(db, pairs, kind, new_lists)
			text, markup = build_batch_rule_picker_view(
				pairs, choices, page, kind, tr, prefix=prefix, rule_cache_key=cache_key,
			)
			await safe_edit_message(msg, text, markup)
			await callback.answer()
			return True

		if action in ("bdel", "udel", "pdel") and len(parts) >= 5:
			r_idx = _safe_int(parts[3])
			page = _safe_int(parts[4]) or 0
			cache_key = (msg.chat.id, user_id, prefix, kind)
			cached_rules = _batch_rule_cache.get(cache_key) or []
			if r_idx is None or r_idx < 0 or r_idx >= len(cached_rules):
				await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
				return True

			target_rule = cached_rules[r_idx]
			changed_count = 0
			new_lists = []
			for _, sub in pairs:
				rules = parse_filter_rules(getattr(sub, attr))
				if target_rule in rules:
					changed_count += 1
					new_lists.append([r for r in rules if r != target_rule])
				else:
					new_lists.append(rules)

			await _bulk_update_rules(db, pairs, kind, new_lists)
			choices = await _get_batch_choices(pairs, kind, cache_key, refresh=False)
			text, markup = build_batch_rule_picker_view(
				pairs, choices, page, kind, tr, prefix=prefix, rule_cache_key=cache_key,
			)
			await safe_edit_message(msg, text, markup)
			await safe_answer_callback(callback, tr.t("bot.batch_rule_removed", rule=target_rule, count=changed_count))
			return True

		if action in ("bstar", "ustar", "pstar"):
			page = _safe_int(parts[3]) if len(parts) >= 4 else 0
			new_lists = []
			for _, sub in pairs:
				rules = parse_filter_rules(getattr(sub, attr))
				new_lists.append(rules if "*" in rules else ["*"] + rules)
			await _bulk_update_rules(db, pairs, kind, new_lists)
			cache_key = (msg.chat.id, user_id, prefix, kind)
			choices = await _get_batch_choices(pairs, kind, cache_key, refresh=False)
			text, markup = build_batch_rule_picker_view(
				pairs, choices, page or 0, kind, tr, prefix=prefix, rule_cache_key=cache_key,
			)
			await safe_edit_message(msg, text, markup)
			await callback.answer()
			return True

		if action in ("bclr", "uclr", "pclr"):
			page = _safe_int(parts[3]) if len(parts) >= 4 else 0
			await _bulk_update_rules(db, pairs, kind, [[] for _ in pairs])
			cache_key = (msg.chat.id, user_id, prefix, kind)
			choices = await _get_batch_choices(pairs, kind, cache_key, refresh=False)
			text, markup = build_batch_rule_picker_view(
				pairs, choices, page or 0, kind, tr, prefix=prefix, rule_cache_key=cache_key,
			)
			await safe_edit_message(msg, text, markup)
			await callback.answer()
			return True

		if action in ("bin", "uin", "pin"):
			open_act, prompt_key = _KIND_META[kind][1], _KIND_META[kind][9]
			_pending_inputs[(msg.chat.id, user_id)] = PendingRuleInput(
				sub_id=0,
				kind=kind,
				prefix=prefix,
				back_cb=f"{prefix}:m:{open_act}:0",
			)
			await msg.answer(
				tr.t(prompt_key, repo=tr.plural("binding", len(pairs))),
				reply_markup=ForceReply(selective=True),
			)
			await callback.answer()
			return True

	if action == "delask":
		text = tr.t("bot.batch_del_confirm", count=len(pairs))
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_del_yes"), callback_data=f"{prefix}:m:del"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"{prefix}:m:open"),
		]])
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return True

	if action == "del":
		target_ids = [sub.id for _, sub in pairs]
		removed = await db.bulk_remove_subscriptions(target_ids)
		clear_batch_session(msg.chat.id, user_id, prefix)
		await safe_edit_message(
			msg,
			tr.t("bot.batch_unbound", count=removed),
			InlineKeyboardMarkup(inline_keyboard=[[
				InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=session.back_cb)
			]]),
		)
		await callback.answer()
		return True

	return False


async def handle_pending_rule_input(message: Message, db: Database) -> bool:
	"""Process a text reply adding branch/user regex or blacklist rules for single or batch targets."""
	user = message.from_user
	if user is None or not message.text:
		return False
	key = (message.chat.id, user.id)
	pending = _pending_inputs.get(key)
	if pending is None:
		return False

	raw_text = message.text.strip()
	tr = get_user_translator(message)
	if raw_text.lower() == "/cancel":
		_pending_inputs.pop(key, None)
		await message.answer(tr.t("bot.filter_input_cancelled"))
		return True

	if raw_text.startswith("/"):
		_pending_inputs.pop(key, None)
		return False

	if pending.kind.startswith("ping:"):
		ev_key = pending.kind.split(":", 1)[1].strip().lower()
		pair = await db.get_subscription_by_id(pending.sub_id)
		if pair is None:
			_pending_inputs.pop(key, None)
			await message.answer(tr.t("bot.cfg_missing_item"))
			return True
		repo, sub = pair
		pings = parse_event_pings(sub.event_pings)
		if raw_text.lower() in ("clear", "reset", "none", "-"):
			pings.pop(ev_key, None)
			_pending_inputs.pop(key, None)
		else:
			new_handles = normalize_ping_handles(raw_text)
			if not new_handles:
				await message.answer(tr.t("bot.cfg_pings_invalid"), reply_markup=ForceReply(selective=True))
				return True
			existing = list(pings.get(ev_key, []))
			seen_low = {h.lower() for h in existing}
			for handle in new_handles:
				if handle.lower() not in seen_low:
					seen_low.add(handle.lower())
					existing.append(handle)
			pings[ev_key] = existing
			_pending_inputs.pop(key, None)
		serialized = serialize_event_pings(pings)
		await db.update_subscription_event_pings_by_id(sub.id, serialized)
		sub.event_pings = serialized
		text, markup = build_binding_ping_event_view(repo, sub, ev_key, tr, prefix=pending.prefix)
		await message.answer(text, reply_markup=markup)
		return True

	if pending.kind == "topic":
		tid = _parse_topic_input(raw_text)
		if tid is None:
			await message.answer(tr.t("bot.filter_prompt_topic"), reply_markup=ForceReply(selective=True))
			return True
		pair = await db.get_subscription_by_id(pending.sub_id)
		_pending_inputs.pop(key, None)
		if pair is None:
			await message.answer(tr.t("bot.cfg_missing_item"))
			return True
		repo, sub = pair
		ok = await db.update_subscription_thread_by_id(sub.id, tid)
		if not ok:
			await message.answer(tr.t("bot.topic_conflict"))
			return True
		sub.thread_id = tid
		sub.thread_title = ""
		chat_titles = await db.get_chat_titles()
		text, markup = build_binding_detail_view(repo, sub, tr, prefix=pending.prefix, chat_titles=chat_titles)
		await message.answer(text, reply_markup=markup)
		return True

	tokens = split_rule_tokens(raw_text, split_spaces=True)
	is_reset = raw_text.lower() in ("clear", "reset", "all")
	if not is_reset:
		for tok in tokens:
			err = validate_filter_rule(tok)
			if err is not None:
				await message.answer(
					tr.t("bot.filter_rule_invalid", rule=escape(tok), error=escape(err)),
					reply_markup=ForceReply(selective=True),
				)
				return True

	normalized_tokens = [
		(_norm_user_rule(tok) if pending.kind == "user" else tok)
		for tok in tokens
	]
	attr = _KIND_META[pending.kind][0]

	# Batch target
	if pending.sub_id == 0:
		session = get_batch_session(message.chat.id, user.id, pending.prefix)
		if session is None:
			_pending_inputs.pop(key, None)
			await message.answer(tr.t("bot.batch_expired"))
			return True
		expected_chat = message.chat.id if pending.prefix == "grpcfg" else None
		pairs = await _load_batch_pairs(db, session, expected_chat)
		if not pairs:
			_pending_inputs.pop(key, None)
			await message.answer(tr.t("bot.batch_empty"))
			return True

		if is_reset:
			new_lists = [[] for _ in pairs]
		else:
			new_lists = []
			for _, sub in pairs:
				raw = getattr(sub, attr)
				rules = parse_filter_rules(raw)
				for tok in normalized_tokens:
					if tok not in rules:
						rules.append(tok)
				new_lists.append(rules)

		_pending_inputs.pop(key, None)
		await _bulk_update_rules(db, pairs, pending.kind, new_lists)
		cache_key = (message.chat.id, user.id, pending.prefix, pending.kind)
		choices = await _get_batch_choices(pairs, pending.kind, cache_key, refresh=False)
		text, markup = build_batch_rule_picker_view(
			pairs, choices, 0, pending.kind, tr, prefix=pending.prefix, rule_cache_key=cache_key,
		)
		await message.answer(text, reply_markup=markup)
		return True

	# Single target
	pair = await db.get_subscription_by_id(pending.sub_id)
	if pair is None:
		_pending_inputs.pop(key, None)
		await message.answer(tr.t("bot.cfg_missing_item"))
		return True
	repo, sub = pair

	if is_reset:
		_pending_inputs.pop(key, None)
		await _update_rules(db, sub, pending.kind, [])
	else:
		rules = parse_filter_rules(getattr(sub, attr))
		for tok in normalized_tokens:
			if tok not in rules:
				rules.append(tok)
		_pending_inputs.pop(key, None)
		await _update_rules(db, sub, pending.kind, rules)

	choices = await _get_choices(repo, pending.kind, refresh=False)
	text, markup = build_rule_picker_view(repo, sub, choices, 0, pending.kind, tr, prefix=pending.prefix)
	await message.answer(text, reply_markup=markup)
	return True


async def _load_scoped_sub(
	db: Database,
	sub_id: int,
	expected_chat_id: int | None,
) -> tuple[Repository, Subscription] | None:
	pair = await db.get_subscription_by_id(sub_id)
	if pair is None:
		return None
	repo, sub = pair
	if expected_chat_id is not None and (sub.transport != "telegram" or sub.chat_id != expected_chat_id):
		return None
	return repo, sub


def _safe_int(value: str) -> int | None:
	try:
		return int(value)
	except ValueError:
		return None

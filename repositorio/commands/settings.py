"""Owner-only DM commands and interactive Author->Repo / batch inline configuration menus."""

from __future__ import annotations
from datetime import datetime, timezone
from html import escape
import json
import logging
import re
from typing import TYPE_CHECKING

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Message, MessageOriginChannel

from ..database import Database, Repository, Subscription
from ..i18n import Translator, get_user_translator
from ..platforms import PLATFORMS, format_repo_link, get_platform, get_platform_events
from ..transports import VALID_EVENTS, build_dry_run_event, mask_subscription_target, parse_discord_webhook_url
from ..utils.restrictions import OwnerOnly
from .filters_ui import (
	HasPendingRuleInput,
	build_batch_detail_view,
	build_binding_detail_view,
	format_events_summary,
	format_test_delivery_summary,
	handle_filter_callback,
	handle_pending_rule_input,
	safe_answer_alert,
	safe_answer_callback,
	safe_edit_message,
	set_batch_session,
)
from .group import extract_chat_label, extract_topic_info
from .repo_browser import (
	build_connected_repos_view,
	build_manual_webhook_instructions,
	build_remote_add_view,
	get_browser_state,
	group_items_by_owner,
	handle_connected_browser_action,
	install_repo_manual,
	install_repo_with_webhook,
	is_managed_webhook_id,
	normalize_target_name,
	refresh_remote_repos,
	split_repo_owner,
)

if TYPE_CHECKING:
	from ..transports import NotificationDispatcher

log = logging.getLogger(__name__)

settings_router = Router()
settings_router.message.filter(OwnerOnly())
settings_router.callback_query.filter(OwnerOnly())

_db: Database | None = None
_dispatcher: NotificationDispatcher | None = None
_BINDINGS_PER_PAGE = 10
_pending_manual_targets: dict[tuple[int, int], tuple[str, str]] = {}
_pending_manual_platforms: dict[tuple[int, int], str] = {}
_pending_usermap: set[tuple[int, int]] = set()


def set_pending_manual_target(chat_id: int, user_id: int, platform: str, full_name: str) -> None:
	_pending_manual_targets[(chat_id, user_id)] = (platform, full_name)


class HasPendingManualInput(BaseFilter):
	async def __call__(self, message: Message) -> bool:
		if not message.text or message.from_user is None:
			return False
		return (message.chat.id, message.from_user.id) in _pending_manual_platforms


class HasPendingUserMapInput(BaseFilter):
	async def __call__(self, message: Message) -> bool:
		if not message.text or message.from_user is None:
			return False
		return (message.chat.id, message.from_user.id) in _pending_usermap


def set_database(db: Database):
	global _db
	_db = db


def set_dispatcher(dispatcher: NotificationDispatcher) -> None:
	global _dispatcher
	_dispatcher = dispatcher


async def _resolve_bot_username(message_or_cb: Message | CallbackQuery) -> str:
	bot = getattr(message_or_cb, "bot", None)
	if bot is None:
		return "bot"
	try:
		me = await bot.get_me()
		return me.username or "bot"
	except Exception:
		return "bot"


def build_settings_home_view(
	current_lang: str,
	repo_count: int = 0,
	sub_count: int = 0,
	group_count: int = 0,
) -> tuple[str, InlineKeyboardMarkup]:
	tr = get_user_translator(current_lang)
	text = tr.t("bot.settings_title")
	buttons: list[list[InlineKeyboardButton]] = [
		[
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_repos", count=repo_count, subs=sub_count),
				callback_data="cfg:repos",
			)
		],
		[
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_groups", count=group_count),
				callback_data="cfg:groups",
			),
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_bindings_multi"),
				callback_data="cfg:bm:open",
			),
		],
		[
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_usermap"),
				callback_data="cfg:umap:open",
			),
		],
	]
	return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def build_usermap_view(db: Database, tr: Translator) -> tuple[str, InlineKeyboardMarkup]:
	"""Render the Git login -> @telegram mapping table and action buttons."""
	mappings = await db.list_user_mappings()
	if not mappings:
		list_text = tr.t("bot.usermap_empty")
	else:
		list_text = "\n".join(
			f"• <code>{escape(git)}</code> → {escape(tg)}"
			for git, tg in mappings
		)
	text = tr.t("bot.usermap_title", list=list_text)
	rows: list[list[InlineKeyboardButton]] = []
	for idx, (git, tg) in enumerate(mappings[:20]):
		rows.append([
			InlineKeyboardButton(text=f"🗑 {git} → {tg}", callback_data=f"cfg:umap:del:{idx}")
		])
	rows.append([
		InlineKeyboardButton(text=tr.t("bot.filter_btn_add_rule"), callback_data="cfg:umap:in"),
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data="cfg:home"),
	])
	return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def build_repos_menu_view(
	db: Database,
	tr: Translator,
	*,
	chat_id: int = 0,
	user_id: int = 0,
	reset_browser: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
	repos = await db.list_repositories()
	state = get_browser_state(chat_id, user_id, "cfg_repos")
	if reset_browser:
		state.owner_idx = None
		state.page = 0
		state.multi_mode = False
		state.selected_repo_ids.clear()

	return build_connected_repos_view(
		repos,
		state,
		tr,
		cb_prefix="cfg:rb",
		back_cb="cfg:home",
		single_repo_cb_fn=lambda r: f"cfg:repo:{r.id}",
		header_text=tr.t("bot.cfg_repos_title"),
		extra_mode_btn=(tr.t("bot.cfg_btn_add_manual"), "cfg:manual:open"),
		footer_extra_btn=(tr.t("bot.cfg_btn_add_remote"), "cfg:add:open"),
	)


async def build_repo_detail_view(
	db: Database,
	repo: Repository,
	tr: Translator,
) -> tuple[str, InlineKeyboardMarkup]:
	subs = await db.get_subscriptions_by_repo_id(repo.id)
	chat_titles = await db.get_chat_titles()
	if repo.webhook_id == "manual":
		webhook_label = tr.t("bot.repos_manual_webhook")
	elif repo.webhook_id:
		webhook_label = f"webhook #{repo.webhook_id}"
	else:
		webhook_label = tr.t("bot.repos_no_webhook")
	if repo.last_webhook_at:
		last_hook = datetime.fromtimestamp(repo.last_webhook_at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
	else:
		last_hook = tr.t("bot.cfg_hook_never")
	lines = [
		tr.t(
			"bot.cfg_repo_header",
			repo=format_repo_link(repo.platform, repo.full_name, bold=True),
			platform=repo.platform,
			webhook=escape(webhook_label),
			last_hook=last_hook,
		),
		"",
	]
	buttons: list[list[InlineKeyboardButton]] = []
	if not subs:
		lines.append(tr.t("bot.branches_no_subs"))
	else:
		sub_btns: list[InlineKeyboardButton] = []
		for sub in subs:
			masked = mask_subscription_target(sub, chat_titles)
			ev_summary = format_events_summary(sub.events)
			lines.append(
				f"• <b>#{sub.id}</b> {escape(masked)} — "
				f"<code>{escape(ev_summary)}</code> | <code>{escape(sub.branch_filter)}</code>"
			)
			sub_btns.append(
				InlineKeyboardButton(
					text=f"#{sub.id}, {masked}",
					callback_data=f"cfg:sub:{sub.id}",
				)
			)
		for i in range(0, len(sub_btns), 2):
			buttons.append(sub_btns[i : i + 2])

	lines.append("")
	lines.append(tr.t("bot.cfg_discord_hint", repo=escape(repo.full_name)))
	buttons.append([
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_bind_here"),
			callback_data=f"cfg:bind_here:{repo.id}",
		),
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_bindings_multi"),
			callback_data=f"cfg:bm:repo:{repo.id}",
		),
	])
	buttons.append([
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_link_group_repo"),
			callback_data=f"cfg:grpnew:{repo.id}",
		),
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_hook_info"),
			callback_data=f"cfg:hookinfo:{repo.id}",
		),
	])
	adapter = get_platform(repo.platform)
	footer_row: list[InlineKeyboardButton] = []
	if adapter is None or adapter.supports_delete:
		footer_row.append(
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_delete_repo"),
				callback_data=f"cfg:repodelask:{repo.id}",
			)
		)
	footer_row.extend([
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_test_delivery"),
			callback_data=f"cfg:test:{repo.id}",
		),
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data="cfg:repos"),
	])
	buttons.append(footer_row)
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def build_groups_menu_view(db: Database, tr: Translator) -> tuple[str, InlineKeyboardMarkup]:
	groups = await db.list_linked_groups()
	all_subs = await db.get_all_subscriptions()
	lines = [tr.t("bot.cfg_groups_title"), ""]
	buttons: list[list[InlineKeyboardButton]] = []

	if not groups:
		lines.append(tr.t("bot.cfg_groups_empty"))
	else:
		for grp in groups:
			bound_count = sum(
				1 for _, s in all_subs if s.transport == "telegram" and s.chat_id == grp.chat_id
			)
			title = grp.title or str(grp.chat_id)
			lines.append(f"• <b>{escape(title)}</b> (<code>{grp.chat_id}</code>) — {bound_count}")
			buttons.append([
				InlineKeyboardButton(
					text=f"👥 {title} ({bound_count})",
					callback_data=f"cfg:grp:{grp.chat_id}",
				)
			])

	buttons.append([
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_new_group_code"), callback_data="cfg:grpnew"),
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data="cfg:home"),
	])
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


async def build_group_detail_view(
	db: Database,
	group_chat_id: int,
	tr: Translator,
	*,
	dm_chat_id: int = 0,
	user_id: int = 0,
	reset_browser: bool = False,
) -> tuple[str, InlineKeyboardMarkup] | None:
	group = await db.get_linked_group(group_chat_id)
	if group is None:
		return None

	subs = await db.get_subscriptions_for_chat(group_chat_id)
	all_repos = await db.list_repositories()
	bound_by_repo = {r.id: s for r, s in subs}
	title = group.title or str(group.chat_id)

	state = get_browser_state(dm_chat_id, user_id, "cfg_grp")
	state.target_chat_id = group_chat_id
	if reset_browser:
		state.owner_idx = None
		state.page = 0
		state.multi_mode = False
		state.selected_repo_ids.clear()

	text, markup = build_connected_repos_view(
		all_repos,
		state,
		tr,
		cb_prefix="cfg:grb",
		back_cb="cfg:groups",
		single_repo_cb_fn=lambda r: (
			f"cfg:sub:{bound_by_repo[r.id].id}"
			if r.id in bound_by_repo
			else f"cfg:gbind:{group_chat_id}:{r.id}"
		),
		header_text=tr.t("bot.cfg_group_detail_header", title=escape(title), chat_id=group.chat_id),
		bound_repo_ids=set(bound_by_repo.keys()),
		footer_extra_btn=(tr.t("bot.cfg_btn_unlink_group"), f"cfg:grp_unlink:{group_chat_id}"),
	)
	return text, markup


async def build_bindings_multiselect_view(
	db: Database,
	tr: Translator,
	*,
	chat_id: int,
	user_id: int,
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render checkbox selector over Telegram & Discord bindings (optionally scoped by repo)."""
	state = get_browser_state(chat_id, user_id, "cfg_bms")
	all_pairs = await db.get_all_subscriptions()
	if state.owner_idx is not None:
		pairs = [(r, s) for r, s in all_pairs if r.id == state.owner_idx]
		back_cb = f"cfg:repo:{state.owner_idx}"
	else:
		pairs = all_pairs
		back_cb = "cfg:home"

	valid_ids = {s.id for _, s in pairs}
	state.selected_repo_ids &= valid_ids

	if not pairs:
		return tr.t("bot.bindings_empty"), InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb)
		]])

	total_pages = max(1, (len(pairs) + _BINDINGS_PER_PAGE - 1) // _BINDINGS_PER_PAGE)
	page = max(0, min(state.page, total_pages - 1))
	state.page = page
	start = page * _BINDINGS_PER_PAGE
	page_pairs = pairs[start : start + _BINDINGS_PER_PAGE]

	lines = [
		tr.t("bot.bindings_multi_title", selected=len(state.selected_repo_ids), total=len(pairs)),
		"",
	]
	chat_titles = await db.get_chat_titles()
	rows: list[list[InlineKeyboardButton]] = []
	for repo, sub in page_pairs:
		checked = sub.id in state.selected_repo_ids
		icon = "✅ " if checked else "⬜ "
		masked = mask_subscription_target(sub, chat_titles)
		rows.append([
			InlineKeyboardButton(
				text=f"{icon}#{sub.id}, {repo.full_name} → {masked}",
				callback_data=f"cfg:bm:tog:{sub.id}:{page}",
			)
		])

	if total_pages > 1:
		nav: list[InlineKeyboardButton] = []
		if page > 0:
			nav.append(InlineKeyboardButton(text="«", callback_data=f"cfg:bm:pg:{page - 1}"))
		nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data=f"cfg:bm:pg:{page}"))
		if page + 1 < total_pages:
			nav.append(InlineKeyboardButton(text="»", callback_data=f"cfg:bm:pg:{page + 1}"))
		rows.append(nav)

	page_ids = {sub.id for _, sub in page_pairs}
	all_selected = bool(page_ids) and page_ids <= state.selected_repo_ids
	all_key = "bot.browser_btn_none_here" if all_selected else "bot.browser_btn_all_here"
	footer: list[InlineKeyboardButton] = [
		InlineKeyboardButton(text=tr.t(all_key), callback_data=f"cfg:bm:all:{page}"),
	]
	if state.selected_repo_ids:
		footer.append(
			InlineKeyboardButton(
				text=tr.t("bot.browser_btn_configure", count=len(state.selected_repo_ids)),
				callback_data="cfg:bm:go",
			)
		)
	footer.append(InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb))
	rows.append(footer)
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@settings_router.message(Command("chat"))
async def cmd_chat(message: Message):
	"""Subscribe a Telegram chat (and optional `:thread_id` topic) to a repository."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.chat_usage"))
		return

	thread_id = 0
	thread_title = ""
	chat_label = ""
	if len(parts) >= 3:
		raw_target = parts[1]
		raw_chat, _, raw_tid = raw_target.partition(":")
		try:
			chat_id = int(raw_chat)
			if raw_tid:
				thread_id = max(0, int(raw_tid))
		except ValueError:
			await message.answer(tr.t("bot.chat_bad_id"))
			return
		full_name = parts[2].strip("/")
	else:
		chat_id = message.chat.id
		thread_id, thread_title = extract_topic_info(message)
		chat_label = extract_chat_label(message.chat)
		full_name = parts[1].strip("/")

	repo = await _db.get_repository(full_name)
	if not repo:
		await message.answer(tr.t("bot.chat_repo_missing", repo=escape(full_name)))
		return

	sub_id = await _db.add_subscription(
		repo.id,
		chat_id,
		transport="telegram",
		thread_id=thread_id,
		thread_title=thread_title,
		label=chat_label,
	)
	if chat_label:
		await _db.update_subscription_labels_for_chat(chat_id, chat_label)
	markup = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_open_binding", id=sub_id),
			callback_data=f"cfg:sub:{sub_id}",
		)
	]])
	await message.answer(
		tr.t("bot.chat_success", chat_id=chat_id, repo=escape(repo.full_name), id=sub_id),
		reply_markup=markup,
	)


@settings_router.message(Command("linkgroup"))
async def cmd_linkgroup(message: Message):
	"""Generate a one-time `@bot HASH` token to link a Telegram group cleanly."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	repo_id: int | None = None
	if len(parts) >= 2:
		full_name = parts[1].strip("/")
		repo = await _db.get_repository(full_name)
		if repo is None:
			await message.answer(tr.t("bot.chat_repo_missing", repo=escape(full_name)))
			return
		repo_id = repo.id

	user_id = message.from_user.id if message.from_user else 0
	token = await _db.create_link_token(user_id, repo_id=repo_id)
	bot_username = await _resolve_bot_username(message)
	await message.answer(
		tr.t("bot.link_code_created", bot=escape(bot_username), token=token)
	)


@settings_router.message(Command("discord"))
async def cmd_discord(message: Message):
	"""Bind a Discord webhook URL (image-only push notifications by default) to a repository."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 3:
		await message.answer(tr.t("bot.discord_usage"))
		return

	full_name = parts[1].strip("/")
	raw_url = parts[2].strip()
	repo = await _db.get_repository(full_name)
	if not repo:
		await message.answer(tr.t("bot.chat_repo_missing", repo=escape(full_name)))
		return

	parsed = parse_discord_webhook_url(raw_url)
	if parsed is None:
		await message.answer(tr.t("bot.discord_bad_url"))
		return

	base_url, webhook_id, _token, query = parsed
	canonical_url = f"{base_url}?{query}" if query else base_url

	event_args = parts[3:]
	if not event_args:
		events_str = json.dumps(["push"])
	elif event_args[0].lower() == "all":
		events_str = "all"
	else:
		plat_events = get_platform_events(repo.platform)
		valid_set = set(plat_events)
		selected = []
		for token in event_args:
			ev = token.lower()
			if ev in valid_set and ev not in selected:
				selected.append(ev)
		if not selected:
			await message.answer(tr.t("bot.events_invalid", valid=", ".join(plat_events)))
			return
		events_str = json.dumps(selected)

	sub_id = await _db.add_subscription(
		repo.id,
		canonical_url,
		events=events_str,
		transport="discord",
	)
	markup = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_open_binding", id=sub_id),
			callback_data=f"cfg:sub:{sub_id}",
		)
	]])
	await message.answer(
		tr.t(
			"bot.discord_success",
			id=sub_id,
			masked=f"...{webhook_id[-4:]}",
			repo=escape(repo.full_name),
			events=escape(format_events_summary(events_str)),
		),
		reply_markup=markup,
	)


@settings_router.message(Command("bindings"))
async def cmd_bindings(message: Message):
	"""List Telegram & Discord bindings with batch selection entry point."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) >= 2:
		full_name = parts[1].strip("/")
		repo = await _db.get_repository(full_name)
		if not repo:
			await message.answer(tr.t("bot.remove_not_found", repo=escape(full_name)))
			return
		text, markup = await build_repo_detail_view(_db, repo, tr)
		await message.answer(text, reply_markup=markup)
		return

	all_subs = await _db.get_all_subscriptions()
	if not all_subs:
		await message.answer(tr.t("bot.bindings_empty"))
		return

	lines = [tr.t("bot.bindings_title"), ""]
	chat_titles = await _db.get_chat_titles()
	buttons: list[list[InlineKeyboardButton]] = []
	for repo, sub in all_subs[:15]:
		masked = mask_subscription_target(sub, chat_titles)
		ev_summary = format_events_summary(sub.events)
		lines.append(
			f"• <b>#{sub.id}</b> <code>{escape(repo.full_name)}</code> → {escape(masked)} "
			f"[<code>{escape(ev_summary)}</code> | <code>{escape(sub.branch_filter)}</code>]"
		)
		buttons.append([
			InlineKeyboardButton(
				text=f"⚙️ #{sub.id}, {repo.full_name} → {masked}",
				callback_data=f"cfg:sub:{sub.id}",
			)
		])
	if len(all_subs) > 15:
		lines.append(tr.t("bot.batch_more_preview", count=len(all_subs) - 15))
	if len(all_subs) > 1:
		buttons.append([
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_bindings_multi"),
				callback_data="cfg:bm:open",
			)
		])
	await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@settings_router.message(Command("unbind"))
async def cmd_unbind(message: Message):
	"""Remove a Telegram or Discord binding by its subscription ID."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.unbind_usage"))
		return

	raw_id = parts[1].lstrip("#")
	try:
		sub_id = int(raw_id)
	except ValueError:
		await message.answer(tr.t("bot.binding_not_found", id=escape(parts[1])))
		return

	pair = await _db.get_subscription_by_id(sub_id)
	if pair is None:
		await message.answer(tr.t("bot.binding_not_found", id=sub_id))
		return

	repo, sub = pair
	chat_titles = await _db.get_chat_titles()
	await _db.remove_subscription_by_id(sub_id)
	await message.answer(
		tr.t(
			"bot.unbind_success",
			id=sub_id,
			target=escape(mask_subscription_target(sub, chat_titles)),
			repo=escape(repo.full_name),
		)
	)


async def _apply_usermap_tokens(db: Database, tr: Translator, tokens: list[str]) -> list[str]:
	"""Apply one or more `(git_login, @telegram|del)` pairs and return status messages."""
	if len(tokens) < 2 or len(tokens) % 2 != 0:
		return [tr.t("bot.usermap_prompt")]
	results: list[str] = []
	for idx in range(0, len(tokens), 2):
		git_login = tokens[idx].strip().lstrip("@")
		target_raw = tokens[idx + 1].strip()
		if not git_login:
			continue
		if target_raw.lower() in ("del", "delete", "rm", "remove", "-"):
			removed = await db.remove_user_mapping(git_login)
			key = "bot.usermap_removed" if removed else "bot.usermap_not_found"
			results.append(tr.t(key, git=escape(git_login)))
		else:
			tg_handle = target_raw if target_raw.startswith("@") else f"@{target_raw}"
			await db.set_user_mapping(git_login, tg_handle)
			results.append(tr.t("bot.usermap_saved", git=escape(git_login), tg=escape(tg_handle)))
	return results


@settings_router.message(Command("usermap"))
async def cmd_usermap(message: Message):
	"""View, add, or delete `git_login -> @telegram` mention mappings."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) <= 1:
		text, markup = await build_usermap_view(_db, tr)
		await message.answer(text, reply_markup=markup)
		return

	results = await _apply_usermap_tokens(_db, tr, parts[1:])
	markup = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_usermap"), callback_data="cfg:umap:open")
	]])
	await message.answer("\n".join(results), reply_markup=markup)


@settings_router.message(HasPendingUserMapInput())
async def msg_dm_pending_usermap(message: Message):
	"""Consume ForceReply pairs for `git_login @telegram` (or `del`)."""
	user_id = message.from_user.id if message.from_user else 0
	_pending_usermap.discard((message.chat.id, user_id))
	if _db is None:
		return
	tr = get_user_translator(message)
	raw = (message.text or "").strip()
	if raw.lower() in ("/cancel", "cancel"):
		await message.answer(tr.t("bot.filter_input_cancelled"))
		return
	tokens = raw.replace(",", " ").split()
	results = await _apply_usermap_tokens(_db, tr, tokens)
	markup = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_usermap"), callback_data="cfg:umap:open")
	]])
	await message.answer("\n".join(results), reply_markup=markup)


@settings_router.message(Command("status"))
async def cmd_status(message: Message):
	"""Show bot status: active language, connected repos, active bindings by transport."""
	tr = get_user_translator(message)
	repos = await _db.list_repositories()
	all_subs = await _db.get_all_subscriptions()
	groups = await _db.list_linked_groups()

	lines = [
		tr.t("bot.status_title"),
		tr.t("bot.status_language", label=tr.label, code=tr.lang),
		"",
	]

	if not repos:
		lines.append(tr.t("bot.status_empty"))
	else:
		lines.append(tr.t("bot.status_repos", count=len(repos)))
		for repo in repos[:20]:
			webhook_status = "✅" if repo.webhook_id else "⚠️"
			repo_subs = [s for r, s in all_subs if r.id == repo.id]
			lines.append(
				tr.t(
					"bot.status_repo_line",
					icon=webhook_status,
					repo=escape(repo.full_name),
					platform=repo.platform,
					subs=len(repo_subs),
				)
			)
		if len(repos) > 20:
			lines.append(tr.t("bot.batch_more_preview", count=len(repos) - 20))

	tg_total = sum(1 for _, s in all_subs if s.transport == "telegram")
	dc_total = sum(1 for _, s in all_subs if s.transport == "discord")
	lines.append(
		f"\n{tr.t('bot.status_subs_total', count=len(all_subs), tg=tg_total, dc=dc_total, groups=len(groups))}"
	)
	await message.answer("\n".join(lines))


async def _build_home_view_from_db(db: Database, lang: str) -> tuple[str, InlineKeyboardMarkup]:
	repos = await db.list_repositories()
	all_subs = await db.get_all_subscriptions()
	groups = await db.list_linked_groups()
	return build_settings_home_view(
		lang,
		repo_count=len(repos),
		sub_count=len(all_subs),
		group_count=len(groups),
	)


@settings_router.message(Command("settings"))
async def cmd_settings(message: Message):
	"""Show interactive DM settings menu (repositories, groups, usermap, and bindings)."""
	tr = get_user_translator(message)
	text, markup = await _build_home_view_from_db(_db, tr.lang)
	await message.answer(text, reply_markup=markup)


@settings_router.message(HasPendingRuleInput("cfg"))
async def msg_dm_pending_rule(message: Message):
	"""Consume DM reply adding regex / !blacklist branch or user rules."""
	await handle_pending_rule_input(message, _db)


@settings_router.message(HasPendingManualInput())
async def msg_dm_pending_manual_repo(message: Message):
	"""Consume ForceReply naming an `owner/repo` or `owner/*` for manual webhook setup."""
	user_id = message.from_user.id if message.from_user else 0
	key = (message.chat.id, user_id)
	platform = _pending_manual_platforms.pop(key, None)
	if not platform or _db is None:
		return

	tr = get_user_translator(message)
	raw = (message.text or "").strip()
	if raw.lower() in ("/cancel", "cancel"):
		await message.answer(tr.t("bot.filter_input_cancelled"))
		return

	target = normalize_target_name(raw)
	ok, res = await install_repo_manual(_db, platform, target, message.chat.id)
	if not ok:
		if res == "already_exists":
			await message.answer(tr.t("bot.add_exists", repo=escape(target)))
		else:
			await message.answer(tr.t("bot.add_usage"))
		return

	repo = res
	markup = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_open_repo"), callback_data=f"cfg:repo:{repo.id}")
	]])
	await message.answer(
		f"{tr.t('bot.add_manual_success', repo=escape(repo.full_name), platform=repo.platform)}\n\n"
		f"{build_manual_webhook_instructions(repo, tr)}",
		reply_markup=markup,
	)


@settings_router.callback_query(F.data.startswith("cfg:"))
async def cb_settings_navigation(callback: CallbackQuery):
	"""Handle interactive DM settings navigation, hierarchical repo browser, and batch edits."""
	data = callback.data or ""
	parts = data.split(":")
	action = parts[1] if len(parts) > 1 else "home"

	tr = get_user_translator(callback)
	lang = tr.lang
	msg = callback.message
	chat_id = msg.chat.id if msg else 0
	user_id = callback.from_user.id if callback.from_user else 0

	if await handle_filter_callback(callback, _db, tr, prefix="cfg"):
		return

	if action == "home":
		text, markup = await _build_home_view_from_db(_db, lang)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "repos":
		text, markup = await build_repos_menu_view(_db, tr, chat_id=chat_id, user_id=user_id, reset_browser=True)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "rb":
		repos = await _db.list_repositories()
		state = get_browser_state(chat_id, user_id, "cfg_repos")
		if len(parts) >= 3 and parts[2] == "back":
			text, markup = await build_repos_menu_view(_db, tr, chat_id=chat_id, user_id=user_id, reset_browser=False)
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return
		result = handle_connected_browser_action(state, repos, parts, action_offset=2)
		if result == "render":
			text, markup = await build_repos_menu_view(_db, tr, chat_id=chat_id, user_id=user_id, reset_browser=False)
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return
		if result == "go":
			all_subs = await _db.get_all_subscriptions()
			sub_ids = [s.id for r, s in all_subs if r.id in state.selected_repo_ids]
			if not sub_ids:
				await safe_answer_callback(callback, tr.t("bot.batch_no_bindings_in_repos"), show_alert=True)
				return
			set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb="cfg:rb:back")
			pairs = await _db.get_subscriptions_by_ids(sub_ids)
			chat_titles = await _db.get_chat_titles()
			text, markup = build_batch_detail_view(
				pairs, tr, prefix="cfg", back_cb="cfg:rb:back", chat_titles=chat_titles,
			)
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return

	if action == "umap":
		await _handle_usermap_callback(callback, parts, chat_id, user_id, tr)
		return

	if action == "test" and len(parts) >= 3:
		await _handle_test_delivery_callback(callback, parts, tr)
		return

	if action == "add":
		await _handle_remote_add_callback(callback, parts, chat_id, user_id, tr)
		return

	if action == "manual":
		await _handle_manual_add_callback(callback, parts, chat_id, user_id, tr)
		return

	if action == "hookinfo" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if repo is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"cfg:repo:{repo.id}")
		]])
		if msg:
			await safe_edit_message(msg, build_manual_webhook_instructions(repo, tr), markup)
		await callback.answer()
		return

	if action == "bm":
		await _handle_bindings_multi_callback(callback, parts, chat_id, user_id, tr)
		return

	if action == "repo_batch" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		subs = await _db.get_subscriptions_by_repo_id(repo_id) if repo_id is not None else []
		if not subs:
			await safe_answer_callback(callback, tr.t("bot.batch_empty"), show_alert=True)
			return
		sub_ids = [s.id for s in subs]
		back_cb = f"cfg:repo:{repo_id}"
		set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb=back_cb)
		pairs = await _db.get_subscriptions_by_ids(sub_ids)
		chat_titles = await _db.get_chat_titles()
		text, markup = build_batch_detail_view(
			pairs, tr, prefix="cfg", back_cb=back_cb, chat_titles=chat_titles,
		)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "repodelask" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if repo is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		adapter = get_platform(repo.platform)
		if adapter is not None and not adapter.supports_delete:
			await safe_answer_callback(callback, tr.t("bot.cfg_repo_delete_disabled"), show_alert=True)
			return
		subs = await _db.get_subscriptions_by_repo_id(repo.id)
		text = tr.t(
			"bot.cfg_repo_del_confirm",
			repo=escape(repo.full_name),
			platform=repo.platform,
			subs=len(subs),
		)
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_del_yes"), callback_data=f"cfg:repodel:{repo.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"cfg:repo:{repo.id}"),
		]])
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "repodel" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		existing_repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if existing_repo is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		adapter = get_platform(existing_repo.platform)
		if adapter is not None and not adapter.supports_delete:
			await safe_answer_callback(callback, tr.t("bot.cfg_repo_delete_disabled"), show_alert=True)
			return
		repo = await _db.remove_repository_by_id(repo_id)
		if repo is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		if is_managed_webhook_id(repo.webhook_id) and adapter is not None:
			try:
				await adapter.delete_webhook(repo.full_name, repo.webhook_id)
			except Exception:
				log.warning("Failed to delete remote %s webhook for %s", repo.platform, repo.full_name, exc_info=True)
		text, markup = await build_repos_menu_view(_db, tr, chat_id=chat_id, user_id=user_id, reset_browser=True)
		if msg:
			await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.cfg_repo_deleted", repo=repo.full_name))
		return

	if action == "repo" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if repo is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		text, markup = await build_repo_detail_view(_db, repo, tr)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "groups":
		text, markup = await build_groups_menu_view(_db, tr)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "grpnew":
		repo_id = _safe_int(parts[2]) if len(parts) >= 3 else None
		token = await _db.create_link_token(user_id, repo_id=repo_id)
		bot_username = await _resolve_bot_username(callback)
		back_cb = f"cfg:repo:{repo_id}" if repo_id is not None else "cfg:groups"
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb)
		]])
		if msg:
			await safe_edit_message(
				msg,
				tr.t("bot.link_code_created", bot=escape(bot_username), token=token),
				markup,
			)
		await callback.answer()
		return

	if action == "grp" and len(parts) >= 3:
		grp_chat_id = _safe_int(parts[2])
		view = (
			await build_group_detail_view(
				_db, grp_chat_id, tr, dm_chat_id=chat_id, user_id=user_id, reset_browser=True,
			)
			if grp_chat_id is not None
			else None
		)
		if view is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		if msg:
			await safe_edit_message(msg, view[0], view[1])
		await callback.answer()
		return

	if action == "grb":
		state = get_browser_state(chat_id, user_id, "cfg_grp")
		grp_chat_id = state.target_chat_id
		if grp_chat_id is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		if len(parts) >= 3 and parts[2] == "back":
			view = await build_group_detail_view(
				_db, grp_chat_id, tr, dm_chat_id=chat_id, user_id=user_id, reset_browser=False,
			)
			if view and msg:
				await safe_edit_message(msg, view[0], view[1])
			await callback.answer()
			return
		all_repos = await _db.list_repositories()
		result = handle_connected_browser_action(state, all_repos, parts, action_offset=2)
		if result == "render":
			view = await build_group_detail_view(
				_db, grp_chat_id, tr, dm_chat_id=chat_id, user_id=user_id, reset_browser=False,
			)
			if view and msg:
				await safe_edit_message(msg, view[0], view[1])
			await callback.answer()
			return
		if result == "go":
			if not state.selected_repo_ids:
				await safe_answer_callback(callback, tr.t("bot.batch_empty"), show_alert=True)
				return
			bound_pairs = await _db.get_subscriptions_for_chat(grp_chat_id)
			bound_by_repo = {r.id: s.id for r, s in bound_pairs}
			grp = await _db.get_linked_group(grp_chat_id)
			grp_label = grp.title if grp else ""
			sub_ids: list[int] = []
			for rid in sorted(state.selected_repo_ids):
				if rid in bound_by_repo:
					sub_ids.append(bound_by_repo[rid])
				else:
					sid = await _db.add_subscription(rid, grp_chat_id, transport="telegram", label=grp_label)
					sub_ids.append(sid)
			set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb="cfg:grb:back")
			pairs = await _db.get_subscriptions_by_ids(sub_ids)
			chat_titles = await _db.get_chat_titles()
			text, markup = build_batch_detail_view(
				pairs, tr, prefix="cfg", back_cb="cfg:grb:back", chat_titles=chat_titles,
			)
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return

	if action == "gbind" and len(parts) >= 4:
		grp_chat_id = _safe_int(parts[2])
		repo_id = _safe_int(parts[3])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if grp_chat_id is None or repo is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		grp = await _db.get_linked_group(grp_chat_id)
		grp_label = grp.title if grp else ""
		sub_id = await _db.add_subscription(repo.id, grp_chat_id, transport="telegram", label=grp_label)
		pair = await _db.get_subscription_by_id(sub_id)
		if pair is not None and msg:
			chat_titles = await _db.get_chat_titles()
			text, markup = build_binding_detail_view(
				pair[0], pair[1], tr, prefix="cfg", back_cb=f"cfg:grp:{grp_chat_id}", chat_titles=chat_titles,
			)
			await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.cfg_bound_here", id=sub_id))
		return

	if action == "grp_unlink" and len(parts) >= 3:
		grp_chat_id = _safe_int(parts[2])
		if grp_chat_id is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		await _db.remove_linked_group(grp_chat_id)
		text, markup = await build_groups_menu_view(_db, tr)
		if msg:
			await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.cfg_group_unlinked"))
		return

	if action == "bind_here" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if repo is None or msg is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		thread_id, thread_title = extract_topic_info(msg)
		chat_label = extract_chat_label(msg.chat)
		sub_id = await _db.add_subscription(
			repo.id,
			msg.chat.id,
			transport="telegram",
			thread_id=thread_id,
			thread_title=thread_title,
			label=chat_label,
		)
		if chat_label:
			await _db.update_subscription_labels_for_chat(msg.chat.id, chat_label)
		pair = await _db.get_subscription_by_id(sub_id)
		if pair is not None:
			chat_titles = await _db.get_chat_titles()
			text, markup = build_binding_detail_view(pair[0], pair[1], tr, prefix="cfg", chat_titles=chat_titles)
			await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.cfg_bound_here", id=sub_id))
		return

	if action == "sub" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		chat_titles = await _db.get_chat_titles()
		text, markup = build_binding_detail_view(pair[0], pair[1], tr, prefix="cfg", chat_titles=chat_titles)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "delask" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		repo, sub = pair
		chat_titles = await _db.get_chat_titles()
		text = tr.t(
			"bot.cfg_del_confirm",
			id=sub.id,
			target=escape(mask_subscription_target(sub, chat_titles)),
			repo=escape(repo.full_name),
		)
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_del_yes"), callback_data=f"cfg:del:{sub.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"cfg:sub:{sub.id}"),
		]])
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "del" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		repo, _ = pair
		await _db.remove_subscription_by_id(sub_id)
		fresh_repo = await _db.get_repository_by_id(repo.id)
		if msg:
			if fresh_repo is not None:
				text, markup = await build_repo_detail_view(_db, fresh_repo, tr)
			else:
				text, markup = await build_repos_menu_view(_db, tr, chat_id=chat_id, user_id=user_id, reset_browser=False)
			await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.cfg_unbound", id=sub_id))
		return

	await callback.answer()


async def _handle_usermap_callback(
	callback: CallbackQuery,
	parts: list[str],
	chat_id: int,
	user_id: int,
	tr: Translator,
) -> None:
	msg = callback.message
	sub_act = parts[2] if len(parts) > 2 else "open"

	if sub_act == "in":
		_pending_usermap.add((chat_id, user_id))
		if msg:
			await msg.answer(tr.t("bot.usermap_prompt"), reply_markup=ForceReply(selective=True))
		await callback.answer()
		return

	if sub_act == "del" and len(parts) >= 4:
		idx = _safe_int(parts[3])
		mappings = await _db.list_user_mappings()
		if idx is not None and 0 <= idx < len(mappings):
			git_login, _ = mappings[idx]
			await _db.remove_user_mapping(git_login)
			text, markup = await build_usermap_view(_db, tr)
			if msg:
				await safe_edit_message(msg, text, markup)
			await safe_answer_callback(callback, tr.t("bot.usermap_removed", git=git_login))
			return
		await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
		return

	text, markup = await build_usermap_view(_db, tr)
	if msg:
		await safe_edit_message(msg, text, markup)
	await callback.answer()


async def _handle_test_delivery_callback(
	callback: CallbackQuery,
	parts: list[str],
	tr: Translator,
) -> None:
	if _dispatcher is None:
		await safe_answer_callback(callback, tr.t("bot.cfg_test_no_dispatcher"), show_alert=True)
		return
	repo_id = _safe_int(parts[2])
	repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
	if repo is None:
		await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
		return

	subs = await _db.get_subscriptions_by_repo_id(repo.id)
	target_repo = f"{repo.full_name[:-2]}/dry-run" if repo.full_name.endswith("/*") else repo.full_name
	event = build_dry_run_event(target_repo, repo.platform)
	delivered, filtered, errors = await _dispatcher.dispatch_detailed(event)
	summary = format_test_delivery_summary(
		tr,
		total=len(subs),
		sent=len(delivered),
		filtered=filtered,
		errors=errors,
	)
	await safe_answer_alert(callback, summary)


async def _handle_bindings_multi_callback(
	callback: CallbackQuery,
	parts: list[str],
	chat_id: int,
	user_id: int,
	tr: Translator,
) -> None:
	msg = callback.message
	state = get_browser_state(chat_id, user_id, "cfg_bms")
	sub_act = parts[2] if len(parts) > 2 else "open"

	if sub_act == "open":
		state.owner_idx = None
		state.page = 0
		state.selected_repo_ids.clear()
	elif sub_act == "repo" and len(parts) >= 4:
		state.owner_idx = _safe_int(parts[3])
		state.page = 0
		state.selected_repo_ids.clear()
	elif sub_act == "pg" and len(parts) >= 4:
		state.page = _safe_int(parts[3]) or 0
	elif sub_act == "tog" and len(parts) >= 4:
		sid = _safe_int(parts[3])
		if sid is not None:
			if sid in state.selected_repo_ids:
				state.selected_repo_ids.remove(sid)
			else:
				state.selected_repo_ids.add(sid)
		if len(parts) >= 5:
			state.page = _safe_int(parts[4]) or 0
	elif sub_act == "all":
		page = _safe_int(parts[3]) if len(parts) >= 4 else 0
		all_pairs = await _db.get_all_subscriptions()
		pairs = [(r, s) for r, s in all_pairs if state.owner_idx is None or r.id == state.owner_idx]
		ids_here = {s.id for _, s in pairs}
		if ids_here and ids_here <= state.selected_repo_ids:
			state.selected_repo_ids -= ids_here
		else:
			state.selected_repo_ids |= ids_here
		state.page = page or 0
	elif sub_act == "clr":
		state.selected_repo_ids.clear()
		if len(parts) >= 4:
			state.page = _safe_int(parts[3]) or 0
	elif sub_act == "go":
		sub_ids = sorted(state.selected_repo_ids)
		if not sub_ids:
			await safe_answer_callback(callback, tr.t("bot.batch_empty"), show_alert=True)
			return
		set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb="cfg:bm:back")
		pairs = await _db.get_subscriptions_by_ids(sub_ids)
		chat_titles = await _db.get_chat_titles()
		text, markup = build_batch_detail_view(
			pairs, tr, prefix="cfg", back_cb="cfg:bm:back", chat_titles=chat_titles,
		)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return
	elif sub_act == "back":
		pass

	text, markup = await build_bindings_multiselect_view(_db, tr, chat_id=chat_id, user_id=user_id)
	if msg:
		await safe_edit_message(msg, text, markup)
	await callback.answer()


async def _handle_remote_add_callback(
	callback: CallbackQuery,
	parts: list[str],
	chat_id: int,
	user_id: int,
	tr: Translator,
) -> None:
	msg = callback.message
	state = get_browser_state(chat_id, user_id, "cfg_add")
	sub_act = parts[2] if len(parts) > 2 else "open"

	if sub_act == "open":
		state.owner_idx = None
		state.page = 0
		state.multi_mode = False
		await refresh_remote_repos(state)
	elif sub_act == "root":
		state.owner_idx = None
		state.page = 0
	elif sub_act == "own" and len(parts) >= 4:
		state.owner_idx = _safe_int(parts[3])
		state.page = _safe_int(parts[4]) if len(parts) >= 5 else 0
	elif sub_act == "op" and len(parts) >= 4:
		state.owner_idx = None
		state.page = _safe_int(parts[3]) or 0
	elif sub_act == "pg" and len(parts) >= 5:
		state.owner_idx = _safe_int(parts[3])
		state.page = _safe_int(parts[4]) or 0
	elif sub_act == "ms":
		state.multi_mode = not state.multi_mode
		if len(parts) >= 4:
			o_val = _safe_int(parts[3])
			state.owner_idx = None if (o_val is None or o_val < 0) else o_val
		if len(parts) >= 5:
			state.page = _safe_int(parts[4]) or 0
	elif sub_act == "tog" and len(parts) >= 4:
		item_idx = _safe_int(parts[3])
		if item_idx is not None and 0 <= item_idx < len(state.remote_items):
			plat, fn = state.remote_items[item_idx]
			if await _db.get_repository_by_platform(plat, fn) is None:
				if item_idx in state.selected_remote_indices:
					state.selected_remote_indices.remove(item_idx)
				else:
					state.selected_remote_indices.add(item_idx)
		if len(parts) >= 5:
			o_val = _safe_int(parts[4])
			state.owner_idx = None if (o_val is None or o_val < 0) else o_val
		if len(parts) >= 6:
			state.page = _safe_int(parts[5]) or 0
	elif sub_act == "all" and len(parts) >= 4:
		o_idx = _safe_int(parts[3])
		state.page = _safe_int(parts[4]) if len(parts) >= 5 else 0
		existing = await _db.list_repositories()
		existing_set = {(r.platform.lower(), r.full_name.lower()) for r in existing}
		indexed = [(idx, plat, fn) for idx, (plat, fn) in enumerate(state.remote_items)]
		grouped = group_items_by_owner(indexed, lambda it: it[2])
		if o_idx is not None and 0 <= o_idx < len(grouped):
			unadded = {
				idx for idx, plat, fn in grouped[o_idx][1]
				if (plat.lower(), fn.lower()) not in existing_set
			}
			if unadded and unadded <= state.selected_remote_indices:
				state.selected_remote_indices -= unadded
			else:
				state.selected_remote_indices |= unadded
			state.owner_idx = o_idx
	elif sub_act == "one" and len(parts) >= 4:
		item_idx = _safe_int(parts[3])
		if item_idx is None or not (0 <= item_idx < len(state.remote_items)):
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		plat, fn = state.remote_items[item_idx]
		existing = await _db.get_repository_by_platform(plat, fn)
		if existing is not None:
			text, markup = await build_repo_detail_view(_db, existing, tr)
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return
		try:
			ok, info = await install_repo_with_webhook(_db, plat, fn, chat_id)
		except Exception as exc:
			set_pending_manual_target(chat_id, user_id, plat, fn)
			if msg:
				fallback_markup = InlineKeyboardMarkup(inline_keyboard=[
					[InlineKeyboardButton(text=tr.t("bot.add_btn_fallback_manual"), callback_data="cfg:manual:fallback")],
					[InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"cfg:add:own:{state.owner_idx or 0}:{state.page}")],
				])
				await safe_edit_message(
					msg,
					tr.t("bot.add_webhook_failed", platform=plat, error=escape(str(exc))),
					fallback_markup,
				)
			await safe_answer_callback(callback, f"Webhook error: {exc}", show_alert=True)
			return
		if ok:
			repo = await _db.get_repository_by_platform(plat, fn)
			if repo is not None and msg:
				text, markup = await build_repo_detail_view(_db, repo, tr)
				await safe_edit_message(msg, text, markup)
			await safe_answer_callback(callback, tr.t("bot.add_remote_one_ok", name=split_repo_owner(fn)[1], id=info))
			return
	elif sub_act == "org" and len(parts) >= 5:
		o_idx = _safe_int(parts[3])
		plat = parts[4].lower()
		if o_idx is None or not (0 <= o_idx < len(state.owners)):
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		org_target = f"{state.owners[o_idx]}/*"
		existing = await _db.get_repository_by_platform(plat, org_target)
		if existing is not None:
			text, markup = await build_repo_detail_view(_db, existing, tr)
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return
		try:
			ok, info = await install_repo_with_webhook(_db, plat, org_target, chat_id)
		except Exception as exc:
			set_pending_manual_target(chat_id, user_id, plat, org_target)
			if msg:
				fallback_markup = InlineKeyboardMarkup(inline_keyboard=[
					[InlineKeyboardButton(text=tr.t("bot.add_btn_fallback_manual"), callback_data="cfg:manual:fallback")],
					[InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"cfg:add:own:{o_idx}:{state.page}")],
				])
				await safe_edit_message(
					msg,
					tr.t("bot.add_webhook_failed", platform=plat, error=escape(str(exc))),
					fallback_markup,
				)
			await safe_answer_callback(callback, f"Webhook error: {exc}", show_alert=True)
			return
		if ok:
			repo = await _db.get_repository_by_platform(plat, org_target)
			if repo is not None and msg:
				text, markup = await build_repo_detail_view(_db, repo, tr)
				await safe_edit_message(msg, text, markup)
			await safe_answer_callback(callback, tr.t("bot.add_remote_one_ok", name=org_target, id=info))
			return
	elif sub_act == "go":
		indices = sorted(state.selected_remote_indices)
		if not indices:
			await safe_answer_callback(callback, tr.t("bot.batch_empty"), show_alert=True)
			return
		added = 0
		failed = 0
		for item_idx in indices:
			if not (0 <= item_idx < len(state.remote_items)):
				continue
			plat, fn = state.remote_items[item_idx]
			try:
				ok, _ = await install_repo_with_webhook(_db, plat, fn, chat_id)
				if ok:
					added += 1
			except Exception:
				log.exception("Failed batch webhook install for %s:%s", plat, fn)
				failed += 1
		state.selected_remote_indices.clear()
		state.multi_mode = False
		text, markup = await build_repos_menu_view(_db, tr, chat_id=chat_id, user_id=user_id, reset_browser=True)
		if msg:
			await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.add_remote_batch_done", added=added, failed=failed), show_alert=(failed > 0))
		return

	existing = await _db.list_repositories()
	text, markup = build_remote_add_view(existing, state, tr, back_cb="cfg:repos")
	if msg:
		await safe_edit_message(msg, text, markup)
	await callback.answer()


async def _handle_manual_add_callback(
	callback: CallbackQuery,
	parts: list[str],
	chat_id: int,
	user_id: int,
	tr: Translator,
) -> None:
	msg = callback.message
	sub_act = parts[2] if len(parts) > 2 else "open"

	if sub_act == "open":
		plat_btns = [
			InlineKeyboardButton(
				text=f"{adapter.icon} {adapter.display_name}".strip(),
				callback_data=f"cfg:manual:plat:{adapter.name}",
			)
			for adapter in PLATFORMS.values()
			if adapter.supports_manual_add
		]
		rows = [plat_btns[i : i + 2] for i in range(0, len(plat_btns), 2)]
		rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data="cfg:add:open")])
		markup = InlineKeyboardMarkup(inline_keyboard=rows)
		if msg:
			await safe_edit_message(msg, tr.t("bot.manual_pick_platform"), markup)
		await callback.answer()
		return

	if sub_act == "plat" and len(parts) >= 4:
		plat = parts[3].lower()
		adapter = get_platform(plat)
		if adapter is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		_pending_manual_platforms[(chat_id, user_id)] = adapter.name
		if msg:
			await msg.answer(
				tr.t("bot.manual_prompt_target", platform=adapter.display_name),
				reply_markup=ForceReply(selective=True),
			)
		await callback.answer()
		return

	if sub_act == "fallback":
		pending = _pending_manual_targets.pop((chat_id, user_id), None)
		if pending is None:
			await safe_answer_callback(callback, tr.t("bot.batch_expired"), show_alert=True)
			return
		plat, target = pending
		ok, res = await install_repo_manual(_db, plat, target, chat_id)
		if not ok:
			if res == "already_exists":
				existing = await _db.get_repository_by_platform(plat, target)
				if existing is not None and msg:
					await safe_edit_message(
						msg,
						build_manual_webhook_instructions(existing, tr),
						InlineKeyboardMarkup(inline_keyboard=[[
							InlineKeyboardButton(text=tr.t("bot.cfg_btn_open_repo"), callback_data=f"cfg:repo:{existing.id}")
						]]),
					)
				await callback.answer()
				return
			await safe_answer_callback(callback, str(res), show_alert=True)
			return
		repo = res
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_open_repo"), callback_data=f"cfg:repo:{repo.id}")
		]])
		if msg:
			await safe_edit_message(
				msg,
				f"{tr.t('bot.add_manual_success', repo=escape(repo.full_name), platform=repo.platform)}\n\n"
				f"{build_manual_webhook_instructions(repo, tr)}",
				markup,
			)
		await callback.answer()
		return

	await callback.answer()


_PREVIEW_TOKEN_RE = re.compile(r"/p/([A-Za-z0-9_-]{6,})")
_TG_MSG_LINK_RE = re.compile(r"https?://t\.me/c/(\d+)/(\d+)")


async def _resolve_forwarded_delete_target(message: Message, db: Database | None) -> tuple[int, int] | None:
	origin = getattr(message, "forward_origin", None)
	if origin is not None and (
		isinstance(origin, MessageOriginChannel)
		or (getattr(origin, "type", None) == "channel" and getattr(origin, "chat", None) and getattr(origin, "message_id", None))
	):
		return int(origin.chat.id), int(origin.message_id)

	candidate_urls: list[str] = []
	lp_opts = getattr(message, "link_preview_options", None)
	if lp_opts is not None and getattr(lp_opts, "url", None):
		candidate_urls.append(str(lp_opts.url))
	for ent in (getattr(message, "entities", None) or ()):
		if getattr(ent, "url", None):
			candidate_urls.append(str(ent.url))
	for ent in (getattr(message, "caption_entities", None) or ()):
		if getattr(ent, "url", None):
			candidate_urls.append(str(ent.url))
	raw_text = (message.text or message.caption or "")
	if raw_text:
		candidate_urls.append(raw_text)

	if db is not None:
		for candidate in candidate_urls:
			m = _PREVIEW_TOKEN_RE.search(candidate)
			if m:
				ref = await db.get_preview_message_ref(m.group(1))
				if ref is not None:
					return ref

	for candidate in candidate_urls:
		m_link = _TG_MSG_LINK_RE.search(candidate)
		if m_link:
			return int(f"-100{m_link.group(1)}"), int(m_link.group(2))

	return None


@settings_router.message(F.forward_origin | F.text.regexp(r"https?://t\.me/c/\d+/\d+"))
async def msg_dm_delete_forwarded(message: Message):
	"""Delete original message in source channel/chat when forwarded or linked in DM."""
	tr = get_user_translator(message)
	target = await _resolve_forwarded_delete_target(message, _db)
	if target is None:
		if getattr(message, "forward_origin", None) is not None:
			await message.answer(tr.t("bot.fwd_delete_unavailable"))
		return

	src_chat_id, src_msg_id = target
	try:
		await message.bot.delete_message(chat_id=src_chat_id, message_id=src_msg_id)
	except TelegramBadRequest as exc:
		await message.answer(tr.t("bot.fwd_delete_failed", error=escape(str(exc))))
		return
	await message.answer(tr.t("bot.fwd_deleted"))


def _safe_int(value: str) -> int | None:
	try:
		return int(value)
	except ValueError:
		return None

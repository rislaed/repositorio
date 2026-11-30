"""Owner-only DM commands and interactive Author->Repo / batch inline configuration menus."""

from html import escape
import json
import logging

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..database import Database, Repository, Subscription
from ..i18n import Translator, available_locales, get_translator, is_valid_language
from ..transports import VALID_EVENTS, mask_subscription_target, parse_discord_webhook_url
from ..utils.restrictions import OwnerOnly
from .filters_ui import (
	HasPendingRuleInput,
	build_batch_detail_view,
	build_binding_detail_view,
	format_events_summary,
	handle_filter_callback,
	handle_pending_rule_input,
	safe_edit_message,
	set_batch_session,
)
from .repo_browser import (
	build_connected_repos_view,
	build_remote_add_view,
	get_browser_state,
	group_items_by_owner,
	handle_connected_browser_action,
	install_repo_with_webhook,
	refresh_remote_repos,
	split_repo_owner,
)

log = logging.getLogger(__name__)

settings_router = Router()
settings_router.message.filter(OwnerOnly())
settings_router.callback_query.filter(OwnerOnly())

_db: Database | None = None
_BINDINGS_PER_PAGE = 10


def set_database(db: Database):
	global _db
	_db = db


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
	tr = get_translator(current_lang)
	text = tr.t(
		"bot.settings_title",
		label=tr.label,
		code=tr.lang,
		repos=repo_count,
		subs=sub_count,
	)
	buttons: list[list[InlineKeyboardButton]] = []
	for loc in available_locales():
		prefix = "• " if loc.code == tr.lang else ""
		suffix = " ✓" if loc.code == tr.lang else ""
		buttons.append([
			InlineKeyboardButton(
				text=f"{prefix}{loc.label}{suffix}",
				callback_data=f"set_lang:{loc.code}",
			)
		])
	buttons.append([
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_repos", count=repo_count, subs=sub_count),
			callback_data="cfg:repos",
		)
	])
	buttons.append([
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_groups", count=group_count),
			callback_data="cfg:groups",
		),
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_bindings_multi"),
			callback_data="cfg:bm:open",
		),
	])
	return text, InlineKeyboardMarkup(inline_keyboard=buttons)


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
		add_btn=(tr.t("bot.cfg_btn_add_remote"), "cfg:add:open"),
	)


async def build_repo_detail_view(
	db: Database,
	repo: Repository,
	tr: Translator,
) -> tuple[str, InlineKeyboardMarkup]:
	subs = await db.get_subscriptions_by_repo_id(repo.id)
	webhook_label = f"webhook #{repo.webhook_id}" if repo.webhook_id else tr.t("bot.repos_no_webhook")
	lines = [
		tr.t(
			"bot.cfg_repo_header",
			repo=escape(repo.full_name),
			platform=repo.platform,
			webhook=escape(webhook_label),
		),
		"",
	]
	buttons: list[list[InlineKeyboardButton]] = []
	if not subs:
		lines.append(tr.t("bot.branches_no_subs"))
	else:
		for sub in subs:
			masked = mask_subscription_target(sub)
			ev_summary = format_events_summary(sub.events)
			lines.append(
				f"• <b>#{sub.id}</b> {escape(masked)} — "
				f"<code>{escape(ev_summary)}</code> | <code>{escape(sub.branch_filter)}</code>"
			)
			buttons.append([
				InlineKeyboardButton(
					text=f"⚙️ #{sub.id} · {masked}",
					callback_data=f"cfg:sub:{sub.id}",
				)
			])
		if len(subs) > 1:
			buttons.append([
				InlineKeyboardButton(
					text=tr.t("bot.batch_btn_repo_all", count=len(subs)),
					callback_data=f"cfg:repo_batch:{repo.id}",
				),
				InlineKeyboardButton(
					text=tr.t("bot.cfg_btn_bindings_multi"),
					callback_data=f"cfg:bm:repo:{repo.id}",
				),
			])

	lines.append("")
	lines.append(tr.t("bot.cfg_discord_hint", repo=escape(repo.full_name)))
	buttons.append([
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_link_group_repo"),
			callback_data=f"cfg:grpnew:{repo.id}",
		),
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_bind_here"),
			callback_data=f"cfg:bind_here:{repo.id}",
		),
	])
	buttons.append([
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data="cfg:repos")
	])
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
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_new_group_code"), callback_data="cfg:grpnew")
	])
	buttons.append([
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data="cfg:home")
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
	)
	markup.inline_keyboard.append([
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_unlink_group"), callback_data=f"cfg:grp_unlink:{group_chat_id}")
	])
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
	rows: list[list[InlineKeyboardButton]] = []
	for repo, sub in page_pairs:
		checked = sub.id in state.selected_repo_ids
		icon = "☑️ " if checked else "⬜ "
		masked = mask_subscription_target(sub)
		rows.append([
			InlineKeyboardButton(
				text=f"{icon}#{sub.id} · {repo.full_name} → {masked}",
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

	ctrl = [
		InlineKeyboardButton(text=tr.t("bot.browser_btn_all_here"), callback_data=f"cfg:bm:all:{page}"),
	]
	if state.selected_repo_ids:
		ctrl.append(
			InlineKeyboardButton(
				text=tr.t("bot.browser_btn_configure", count=len(state.selected_repo_ids)),
				callback_data="cfg:bm:go",
			)
		)
	rows.append(ctrl)
	rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb)])
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@settings_router.message(Command("chat"))
async def cmd_chat(message: Message):
	"""Subscribe a Telegram chat to a repository."""
	tr = get_translator(await _db.get_language())
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.chat_usage"))
		return

	if len(parts) >= 3:
		try:
			chat_id = int(parts[1])
		except ValueError:
			await message.answer(tr.t("bot.chat_bad_id"))
			return
		full_name = parts[2].strip("/")
	else:
		chat_id = message.chat.id
		full_name = parts[1].strip("/")

	repo = await _db.get_repository(full_name)
	if not repo:
		await message.answer(tr.t("bot.chat_repo_missing", repo=escape(full_name)))
		return

	sub_id = await _db.add_subscription(repo.id, chat_id, transport="telegram")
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
	tr = get_translator(await _db.get_language())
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
	tr = get_translator(await _db.get_language())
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
		valid_set = set(VALID_EVENTS)
		selected = []
		for token in event_args:
			ev = token.lower()
			if ev in valid_set and ev not in selected:
				selected.append(ev)
		if not selected:
			await message.answer(tr.t("bot.events_invalid", valid=", ".join(VALID_EVENTS)))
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
	tr = get_translator(await _db.get_language())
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
	buttons: list[list[InlineKeyboardButton]] = []
	for repo, sub in all_subs[:15]:
		masked = mask_subscription_target(sub)
		ev_summary = format_events_summary(sub.events)
		lines.append(
			f"• <b>#{sub.id}</b> <code>{escape(repo.full_name)}</code> → {escape(masked)} "
			f"[<code>{escape(ev_summary)}</code> | <code>{escape(sub.branch_filter)}</code>]"
		)
		buttons.append([
			InlineKeyboardButton(
				text=f"⚙️ #{sub.id} · {repo.full_name} → {masked}",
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
	tr = get_translator(await _db.get_language())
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
	await _db.remove_subscription_by_id(sub_id)
	await message.answer(
		tr.t(
			"bot.unbind_success",
			id=sub_id,
			target=escape(mask_subscription_target(sub)),
			repo=escape(repo.full_name),
		)
	)


@settings_router.message(Command("status"))
async def cmd_status(message: Message):
	"""Show bot status: active language, connected repos, active bindings by transport."""
	tr = get_translator(await _db.get_language())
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


@settings_router.message(Command("settings"))
async def cmd_settings(message: Message):
	"""Show interactive DM settings menu (language, repositories, groups, and bindings)."""
	current_lang = await _db.get_language()
	repos = await _db.list_repositories()
	all_subs = await _db.get_all_subscriptions()
	groups = await _db.list_linked_groups()
	text, markup = build_settings_home_view(
		current_lang, repo_count=len(repos), sub_count=len(all_subs), group_count=len(groups),
	)
	await message.answer(text, reply_markup=markup)


@settings_router.message(Command("lang"))
async def cmd_lang(message: Message):
	"""Quick command to view or switch language: `/lang [code]`."""
	parts = (message.text or "").split()
	if len(parts) < 2:
		await cmd_settings(message)
		return

	code = parts[1].lower()
	if not is_valid_language(code):
		tr = get_translator(await _db.get_language())
		avail = ", ".join(loc.code for loc in available_locales())
		await message.answer(tr.t("bot.lang_unknown", code=escape(code), available=avail))
		return

	await _db.set_language(code)
	tr = get_translator(code)
	await message.answer(tr.t("bot.lang_updated", label=tr.label, code=tr.lang))


@settings_router.message(HasPendingRuleInput("cfg"))
async def msg_dm_pending_rule(message: Message):
	"""Consume DM reply adding regex / !blacklist branch or user rules."""
	await handle_pending_rule_input(message, _db)


@settings_router.callback_query(F.data.startswith("set_lang:"))
async def cb_set_language(callback: CallbackQuery):
	"""Handle inline language selection button inside /settings."""
	code = (callback.data or "").split(":", 1)[1].lower()
	if not is_valid_language(code):
		await callback.answer("Unknown language", show_alert=True)
		return

	await _db.set_language(code)
	repos = await _db.list_repositories()
	all_subs = await _db.get_all_subscriptions()
	groups = await _db.list_linked_groups()
	text, markup = build_settings_home_view(
		code, repo_count=len(repos), sub_count=len(all_subs), group_count=len(groups),
	)
	tr = get_translator(code)
	if callback.message:
		await safe_edit_message(callback.message, text, markup)
	await callback.answer(tr.t("bot.lang_updated", label=tr.label, code=tr.lang))


@settings_router.callback_query(F.data.startswith("cfg:"))
async def cb_settings_navigation(callback: CallbackQuery):
	"""Handle interactive DM settings navigation, hierarchical repo browser, and batch edits."""
	data = callback.data or ""
	parts = data.split(":")
	action = parts[1] if len(parts) > 1 else "home"

	lang = await _db.get_language()
	tr = get_translator(lang)
	msg = callback.message
	chat_id = msg.chat.id if msg else 0
	user_id = callback.from_user.id if callback.from_user else 0

	if await handle_filter_callback(callback, _db, tr, prefix="cfg"):
		return

	if action == "home":
		repos = await _db.list_repositories()
		all_subs = await _db.get_all_subscriptions()
		groups = await _db.list_linked_groups()
		text, markup = build_settings_home_view(
			lang, repo_count=len(repos), sub_count=len(all_subs), group_count=len(groups),
		)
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
				await callback.answer(tr.t("bot.batch_no_bindings_in_repos"), show_alert=True)
				return
			set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb="cfg:rb:back")
			pairs = await _db.get_subscriptions_by_ids(sub_ids)
			text, markup = build_batch_detail_view(pairs, tr, prefix="cfg", back_cb="cfg:rb:back")
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return

	if action == "add":
		await _handle_remote_add_callback(callback, parts, chat_id, user_id, tr)
		return

	if action == "bm":
		await _handle_bindings_multi_callback(callback, parts, chat_id, user_id, tr)
		return

	if action == "repo_batch" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		subs = await _db.get_subscriptions_by_repo_id(repo_id) if repo_id is not None else []
		if not subs:
			await callback.answer(tr.t("bot.batch_empty"), show_alert=True)
			return
		sub_ids = [s.id for s in subs]
		back_cb = f"cfg:repo:{repo_id}"
		set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb=back_cb)
		pairs = await _db.get_subscriptions_by_ids(sub_ids)
		text, markup = build_batch_detail_view(pairs, tr, prefix="cfg", back_cb=back_cb)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "repo" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if repo is None:
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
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
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		if msg:
			await safe_edit_message(msg, view[0], view[1])
		await callback.answer()
		return

	if action == "grb":
		state = get_browser_state(chat_id, user_id, "cfg_grp")
		grp_chat_id = state.target_chat_id
		if grp_chat_id is None:
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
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
				await callback.answer(tr.t("bot.batch_empty"), show_alert=True)
				return
			bound_pairs = await _db.get_subscriptions_for_chat(grp_chat_id)
			bound_by_repo = {r.id: s.id for r, s in bound_pairs}
			sub_ids: list[int] = []
			for rid in sorted(state.selected_repo_ids):
				if rid in bound_by_repo:
					sub_ids.append(bound_by_repo[rid])
				else:
					sid = await _db.add_subscription(rid, grp_chat_id, transport="telegram")
					sub_ids.append(sid)
			set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb="cfg:grb:back")
			pairs = await _db.get_subscriptions_by_ids(sub_ids)
			text, markup = build_batch_detail_view(pairs, tr, prefix="cfg", back_cb="cfg:grb:back")
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return

	if action == "gbind" and len(parts) >= 4:
		grp_chat_id = _safe_int(parts[2])
		repo_id = _safe_int(parts[3])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if grp_chat_id is None or repo is None:
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		sub_id = await _db.add_subscription(repo.id, grp_chat_id, transport="telegram")
		pair = await _db.get_subscription_by_id(sub_id)
		if pair is not None and msg:
			text, markup = build_binding_detail_view(
				pair[0], pair[1], tr, prefix="cfg", back_cb=f"cfg:grp:{grp_chat_id}",
			)
			await safe_edit_message(msg, text, markup)
		await callback.answer(tr.t("bot.cfg_bound_here", id=sub_id))
		return

	if action == "grp_unlink" and len(parts) >= 3:
		grp_chat_id = _safe_int(parts[2])
		if grp_chat_id is None:
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		await _db.remove_linked_group(grp_chat_id)
		text, markup = await build_groups_menu_view(_db, tr)
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer(tr.t("bot.cfg_group_unlinked"))
		return

	if action == "bind_here" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if repo is None or msg is None:
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		sub_id = await _db.add_subscription(repo.id, msg.chat.id, transport="telegram")
		pair = await _db.get_subscription_by_id(sub_id)
		if pair is not None:
			text, markup = build_binding_detail_view(pair[0], pair[1], tr, prefix="cfg")
			await safe_edit_message(msg, text, markup)
		await callback.answer(tr.t("bot.cfg_bound_here", id=sub_id))
		return

	if action == "sub" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None:
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		text, markup = build_binding_detail_view(pair[0], pair[1], tr, prefix="cfg")
		if msg:
			await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "delask" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None:
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		repo, sub = pair
		text = tr.t(
			"bot.cfg_del_confirm",
			id=sub.id,
			target=escape(mask_subscription_target(sub)),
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
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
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
		await callback.answer(tr.t("bot.cfg_unbound", id=sub_id))
		return

	await callback.answer()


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
	elif sub_act == "go":
		sub_ids = sorted(state.selected_repo_ids)
		if not sub_ids:
			await callback.answer(tr.t("bot.batch_empty"), show_alert=True)
			return
		set_batch_session(chat_id, user_id, "cfg", sub_ids, back_cb="cfg:bm:back")
		pairs = await _db.get_subscriptions_by_ids(sub_ids)
		text, markup = build_batch_detail_view(pairs, tr, prefix="cfg", back_cb="cfg:bm:back")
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
			_, fn = state.remote_items[item_idx]
			if await _db.get_repository(fn) is None:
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
			await callback.answer(tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		plat, fn = state.remote_items[item_idx]
		existing = await _db.get_repository(fn)
		if existing is not None:
			text, markup = await build_repo_detail_view(_db, existing, tr)
			if msg:
				await safe_edit_message(msg, text, markup)
			await callback.answer()
			return
		try:
			ok, info = await install_repo_with_webhook(_db, plat, fn, chat_id)
		except Exception as exc:
			await callback.answer(f"Webhook error: {exc}"[:180], show_alert=True)
			return
		if ok:
			repo = await _db.get_repository(fn)
			if repo is not None and msg:
				text, markup = await build_repo_detail_view(_db, repo, tr)
				await safe_edit_message(msg, text, markup)
			await callback.answer(tr.t("bot.add_remote_one_ok", name=split_repo_owner(fn)[1], id=info))
			return
	elif sub_act == "go":
		indices = sorted(state.selected_remote_indices)
		if not indices:
			await callback.answer(tr.t("bot.batch_empty"), show_alert=True)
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
		await callback.answer(tr.t("bot.add_remote_batch_done", added=added, failed=failed), show_alert=(failed > 0))
		return

	existing = await _db.list_repositories()
	text, markup = build_remote_add_view(existing, state, tr, back_cb="cfg:repos")
	if msg:
		await safe_edit_message(msg, text, markup)
	await callback.answer()


def _safe_int(value: str) -> int | None:
	try:
		return int(value)
	except ValueError:
		return None

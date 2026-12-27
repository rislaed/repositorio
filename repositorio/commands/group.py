"""Group-scoped commands, `@bot HASH` linking, and Author->Repo / multi-select menus."""

from html import escape
import json
import logging
import re

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..database import Database, Repository, Subscription
from ..filters import split_rule_tokens
from ..i18n import Translator, get_user_translator
from ..platforms import get_platform_events
from ..transports import VALID_EVENTS, mask_subscription_target
from ..utils.restrictions import GroupOwner
from .filters_ui import (
	HasPendingRuleInput,
	build_batch_detail_view,
	build_binding_detail_view,
	format_events_summary,
	format_rules_summary,
	handle_filter_callback,
	handle_pending_rule_input,
	safe_answer_callback,
	safe_edit_message,
	set_batch_session,
	validate_and_serialize_cli_rules,
)
from .repo_browser import (
	build_connected_repos_view,
	get_browser_state,
	handle_connected_browser_action,
)

log = logging.getLogger(__name__)

group_router = Router()
group_router.message.filter(GroupOwner())
group_router.callback_query.filter(GroupOwner())

_db: Database | None = None
_MENTION_HASH_RE = re.compile(r"@([A-Za-z0-9_]{3,})\s+([A-Za-z0-9]{6,16})\b")
_MENTION_DEL_RE = re.compile(r"(?:^|\s)@([A-Za-z0-9_]{3,})\s+/?del(?:\s|$)", re.IGNORECASE)


def set_database(db: Database):
	global _db
	_db = db


async def _get_bot_username(message: Message) -> str:
	bot = getattr(message, "bot", None)
	if bot is None:
		return ""
	try:
		me = await bot.get_me()
		return (me.username or "").lower()
	except Exception:
		return ""


def extract_chat_label(chat) -> str:
	"""Extract human-readable Telegram chat or user title for labels and UI."""
	if chat is None:
		return ""
	title = getattr(chat, "title", None) or getattr(chat, "full_name", None)
	if title:
		return str(title)
	username = getattr(chat, "username", None)
	if username:
		return f"@{username}"
	return ""


def extract_topic_info(message: Message | None) -> tuple[int, str]:
	"""Extract `(message_thread_id, topic_title)` when message is inside a forum topic."""
	if message is None:
		return 0, ""
	raw_tid = getattr(message, "message_thread_id", None)
	is_topic = bool(getattr(message, "is_topic_message", False))
	tid = int(raw_tid) if raw_tid and (is_topic or raw_tid > 0) else 0
	topic_title = ""
	reply_msg = getattr(message, "reply_to_message", None)
	if reply_msg is not None:
		created = getattr(reply_msg, "forum_topic_created", None)
		if created is not None and getattr(created, "name", None):
			topic_title = str(created.name)
	return tid, topic_title


async def _remember_group_title(db: Database | None, msg: Message | None) -> str:
	if msg is None:
		return ""
	label = extract_chat_label(getattr(msg, "chat", None))
	if db is not None and label:
		await db.update_subscription_labels_for_chat(msg.chat.id, label)
	return label


async def build_group_home_view(
	db: Database,
	chat_id: int,
	user_id: int,
	chat_title: str,
	tr: Translator,
	*,
	reset_browser: bool = False,
	thread_id: int | None = None,
	thread_title: str | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render hierarchical Author->Repo & multi-select menu scoped to *chat_id* (and optional forum topic)."""
	bound_pairs = await db.get_subscriptions_for_chat(chat_id)
	all_repos = await db.list_repositories()
	title_display = chat_title or str(chat_id)

	state = get_browser_state(chat_id, user_id, "grpcfg")
	if reset_browser:
		state.owner_idx = None
		state.page = 0
		state.multi_mode = False
		state.selected_repo_ids.clear()
	if thread_id is not None:
		state.target_thread_id = int(thread_id)
	if thread_title is not None:
		state.target_thread_title = thread_title

	active_tid = state.target_thread_id
	bound_by_repo: dict[int, Subscription] = {}
	for r, s in bound_pairs:
		if r.id not in bound_by_repo or s.thread_id == active_tid:
			bound_by_repo[r.id] = s

	return build_connected_repos_view(
		all_repos,
		state,
		tr,
		cb_prefix="grpcfg:rb",
		back_cb=None,
		single_repo_cb_fn=lambda r: (
			f"grpcfg:sub:{bound_by_repo[r.id].id}"
			if (r.id in bound_by_repo and bound_by_repo[r.id].thread_id == active_tid)
			else f"grpcfg:bind:{r.id}"
		),
		header_text=tr.t("bot.grp_settings_title", title=escape(title_display)),
		bound_repo_ids={r_id for r_id, s in bound_by_repo.items() if s.thread_id == active_tid},
	)


async def _resolve_group_sub(
	db: Database,
	chat_id: int,
	parts: list[str],
	tr: Translator,
) -> tuple[Repository | None, Subscription | None, list[str], str | None]:
	"""Resolve optional `[owner/repo]` within THIS group's subscriptions."""
	subs = await db.get_subscriptions_for_chat(chat_id)
	if not subs:
		return None, None, [], tr.t("bot.grp_no_repos")

	args = parts[1:]
	if args:
		first = args[0].strip("/")
		for repo, sub in subs:
			if repo.full_name.lower() == first.lower():
				return repo, sub, args[1:], None

	if len(subs) == 1:
		repo, sub = subs[0]
		return repo, sub, args, None

	repo_list = ", ".join(f"<code>{escape(r.full_name)}</code>" for r, _ in subs)
	return None, None, [], tr.t("bot.grp_choose_repo", repos=repo_list)


@group_router.message(Command("settings", "group"))
async def cmd_group_settings(message: Message):
	"""Open inline configuration panel for the current Telegram group (or forum topic)."""
	tr = get_user_translator(message)
	title = await _remember_group_title(_db, message) or str(message.chat.id)
	tid, ttitle = extract_topic_info(message)
	user_id = message.from_user.id if message.from_user else 0
	text, markup = await build_group_home_view(
		_db, message.chat.id, user_id, title, tr, reset_browser=True, thread_id=tid, thread_title=ttitle,
	)
	await message.answer(text, reply_markup=markup)


@group_router.message(Command("paths"))
async def cmd_group_paths(message: Message):
	"""View or set file path filter rules (`src/**`, `!docs/**`, `!*.lock`) for this group."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	repo, sub, rest, error = await _resolve_group_sub(_db, message.chat.id, parts, tr)
	if error:
		await message.answer(error)
		return

	btn = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_paths", badge=""),
			callback_data=f"grpcfg:pts:{sub.id}:0",
		)
	]])
	if not rest:
		await message.answer(
			f"📁 <code>{escape(repo.full_name)}</code>: <code>{escape(format_rules_summary(sub.path_filter, tr.t('bot.filter_all_default')))}</code>",
			reply_markup=btn,
		)
		return

	tokens = split_rule_tokens(" ".join(rest), split_spaces=True)
	serialized, err = validate_and_serialize_cli_rules(tokens)
	if err is not None:
		await message.answer(tr.t("bot.filter_rule_invalid", rule=escape(" ".join(rest)), error=escape(err)))
		return

	await _db.update_subscription_paths_by_id(sub.id, serialized)
	await message.answer(
		f"✅ <code>{escape(repo.full_name)}</code> 📁: <code>{escape(format_rules_summary(serialized, tr.t('bot.filter_all_default')))}</code>",
		reply_markup=btn,
	)


@group_router.message(Command("branches"))
async def cmd_group_branches(message: Message):
	"""View or set branch filter rules (whitelist, regex, `!` blacklist) for this group."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	repo, sub, rest, error = await _resolve_group_sub(_db, message.chat.id, parts, tr)
	if error:
		await message.answer(error)
		return

	btn = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_branches", badge=""),
			callback_data=f"grpcfg:brs:{sub.id}:0",
		)
	]])
	if not rest:
		await message.answer(
			tr.t(
				"bot.grp_branches_status",
				repo=escape(repo.full_name),
				rules=escape(format_rules_summary(sub.branch_filter, tr.t("bot.filter_all_default"))),
			),
			reply_markup=btn,
		)
		return

	tokens = split_rule_tokens(" ".join(rest), split_spaces=True)
	serialized, err = validate_and_serialize_cli_rules(tokens)
	if err is not None:
		await message.answer(tr.t("bot.filter_rule_invalid", rule=escape(" ".join(rest)), error=escape(err)))
		return

	await _db.update_subscription_branches_by_id(sub.id, serialized)
	await message.answer(
		tr.t(
			"bot.grp_branches_updated",
			repo=escape(repo.full_name),
			rules=escape(format_rules_summary(serialized, tr.t("bot.filter_all_default"))),
		),
		reply_markup=btn,
	)


@group_router.message(Command("users"))
async def cmd_group_users(message: Message):
	"""View or set allowed/blacklisted usernames for notifications in this group."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	repo, sub, rest, error = await _resolve_group_sub(_db, message.chat.id, parts, tr)
	if error:
		await message.answer(error)
		return

	btn = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(
			text=tr.t("bot.cfg_btn_users", badge=""),
			callback_data=f"grpcfg:usrs:{sub.id}:0",
		)
	]])
	if not rest:
		await message.answer(
			tr.t(
				"bot.grp_users_status",
				repo=escape(repo.full_name),
				rules=escape(format_rules_summary(sub.user_filter, tr.t("bot.filter_all_default"))),
			),
			reply_markup=btn,
		)
		return

	tokens = split_rule_tokens(" ".join(rest), split_spaces=True)
	normalized = [
		("!" + tok[1:].lstrip("@")) if tok.startswith("!") else tok.lstrip("@")
		for tok in tokens
	]
	serialized, err = validate_and_serialize_cli_rules(normalized)
	if err is not None:
		await message.answer(tr.t("bot.filter_rule_invalid", rule=escape(" ".join(rest)), error=escape(err)))
		return

	await _db.update_subscription_users_by_id(sub.id, serialized)
	await message.answer(
		tr.t(
			"bot.grp_users_updated",
			repo=escape(repo.full_name),
			rules=escape(format_rules_summary(serialized, tr.t("bot.filter_all_default"))),
		),
		reply_markup=btn,
	)


@group_router.message(Command("events"))
async def cmd_group_events(message: Message):
	"""View or set enabled event types for this group."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	repo, sub, rest, error = await _resolve_group_sub(_db, message.chat.id, parts, tr)
	if error:
		await message.answer(error)
		return

	if not rest:
		await message.answer(
			tr.t(
				"bot.grp_events_status",
				repo=escape(repo.full_name),
				events=escape(format_events_summary(sub.events)),
			)
		)
		return

	if rest[0].lower() == "all":
		events_str = "all"
	else:
		selected = []
		plat_events = get_platform_events(repo.platform)
		valid_set = set(plat_events)
		for token in rest:
			ev = token.lower()
			if ev in valid_set and ev not in selected:
				selected.append(ev)
		if not selected:
			await message.answer(tr.t("bot.events_invalid", valid=", ".join(plat_events)))
			return
		events_str = json.dumps(selected)

	await _db.update_subscription_events_by_id(sub.id, events_str)
	await message.answer(
		tr.t(
			"bot.grp_events_updated",
			repo=escape(repo.full_name),
			events=escape(format_events_summary(events_str)),
		)
	)


@group_router.message(Command("del"))
@group_router.message(F.text.regexp(r"(?i)(?:^|\s)@[A-Za-z0-9_]{3,}\s+/?del(?:\s|$)"))
async def cmd_group_delete_reply(message: Message):
	"""Delete the replied-to message inside this group/topic (supports `/del`, `/del@bot`, `@bot /del`)."""
	text = message.text or ""
	if not text.lstrip().startswith("/"):
		m = _MENTION_DEL_RE.search(text)
		if m is None:
			return
		mention_user = m.group(1).lower()
		bot_username = await _get_bot_username(message)
		if bot_username and mention_user != bot_username:
			return

	target = getattr(message, "reply_to_message", None)
	if target is None or getattr(target, "forum_topic_created", None) is not None or message.bot is None:
		return
	try:
		await message.bot.delete_message(chat_id=message.chat.id, message_id=target.message_id)
	except TelegramBadRequest as exc:
		log.warning("Failed to delete replied message %d in chat %d: %s", target.message_id, message.chat.id, exc)
		tr = get_user_translator(message)
		try:
			await message.answer(tr.t("bot.fwd_delete_failed", error=escape(str(exc))))
		except Exception:
			pass
		return
	except Exception:
		log.warning("Failed to delete replied message %d in chat %d", target.message_id, message.chat.id, exc_info=True)
		return
	try:
		await message.bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)
	except Exception:
		pass


@group_router.message(HasPendingRuleInput("grpcfg"))
async def msg_group_pending_rule(message: Message):
	"""Consume group ForceReply adding branch/user regex or blacklist rules."""
	await handle_pending_rule_input(message, _db)


@group_router.message(Command("link"))
async def cmd_group_link(message: Message):
	"""Support `/link HASH` inside a group alongside `@bot HASH`."""
	parts = (message.text or "").split()
	if len(parts) < 2:
		return
	await _complete_group_link(message, parts[1])


@group_router.message(F.text)
async def msg_group_link_mention(message: Message):
	"""Handle `@bot HASH` in a target group to verify ownership and link the group."""
	text = message.text or ""
	match = _MENTION_HASH_RE.search(text)
	if not match:
		return

	mention_user, token = match.group(1).lower(), match.group(2)
	bot_username = await _get_bot_username(message)
	if bot_username and mention_user != bot_username:
		return

	await _complete_group_link(message, token)


async def _complete_group_link(message: Message, token: str) -> None:
	user_id = message.from_user.id if message.from_user else 0
	tr = get_user_translator(message)
	ok, repo_id = await _db.consume_link_token(token, user_id)
	if not ok:
		await message.answer(tr.t("bot.link_code_invalid"))
		return

	chat_title = extract_chat_label(message.chat) or str(message.chat.id)
	chat_type = str(getattr(message.chat.type, "value", message.chat.type))
	tid, ttitle = extract_topic_info(message)
	await _db.upsert_linked_group(message.chat.id, chat_title, chat_type)
	await _db.update_subscription_labels_for_chat(message.chat.id, chat_title)

	bound_repo_name = ""
	markup = InlineKeyboardMarkup(inline_keyboard=[[
		InlineKeyboardButton(text=tr.t("bot.grp_btn_open_settings"), callback_data="grpcfg:home")
	]])
	if repo_id is not None:
		repo = await _db.get_repository_by_id(repo_id)
		if repo is not None:
			sub_id = await _db.add_subscription(
				repo.id, message.chat.id, transport="telegram", label=chat_title, thread_id=tid, thread_title=ttitle,
			)
			bound_repo_name = repo.full_name
			markup = InlineKeyboardMarkup(inline_keyboard=[[
				InlineKeyboardButton(
					text=f"⚙️ {repo.full_name}",
					callback_data=f"grpcfg:sub:{sub_id}",
				)
			]])

	if bound_repo_name:
		await message.answer(
			tr.t("bot.link_group_success_repo", title=escape(chat_title), repo=escape(bound_repo_name)),
			reply_markup=markup,
		)
	else:
		await message.answer(
			tr.t("bot.link_group_success", title=escape(chat_title)),
			reply_markup=markup,
		)


@group_router.callback_query(F.data.startswith("grpcfg:"))
async def cb_group_navigation(callback: CallbackQuery):
	"""Handle inline configuration callbacks inside a linked/owner Telegram group."""
	msg = callback.message
	if msg is None:
		await callback.answer()
		return

	tr = get_user_translator(callback)
	chat_id = msg.chat.id
	user_id = callback.from_user.id
	title = await _remember_group_title(_db, msg) or str(chat_id)
	chat_titles = await _db.get_chat_titles()

	if await handle_filter_callback(callback, _db, tr, prefix="grpcfg", expected_chat_id=chat_id):
		return

	parts = (callback.data or "").split(":")
	action = parts[1] if len(parts) > 1 else "home"

	if action == "home":
		text, markup = await build_group_home_view(_db, chat_id, user_id, title, tr, reset_browser=False)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "rb":
		all_repos = await _db.list_repositories()
		state = get_browser_state(chat_id, user_id, "grpcfg")
		result = handle_connected_browser_action(state, all_repos, parts, action_offset=2)
		if result == "render":
			text, markup = await build_group_home_view(_db, chat_id, user_id, title, tr, reset_browser=False)
			await safe_edit_message(msg, text, markup)
			await callback.answer()
			return
		if result == "go":
			if not state.selected_repo_ids:
				await safe_answer_callback(callback, tr.t("bot.batch_empty"), show_alert=True)
				return
			bound_pairs = await _db.get_subscriptions_for_chat(chat_id)
			active_tid = state.target_thread_id
			bound_by_repo = {
				r.id: s.id for r, s in bound_pairs if s.thread_id == active_tid
			}
			sub_ids: list[int] = []
			for rid in sorted(state.selected_repo_ids):
				if rid in bound_by_repo:
					sub_ids.append(bound_by_repo[rid])
				else:
					sid = await _db.add_subscription(
						rid, chat_id, transport="telegram", label=title,
						thread_id=active_tid, thread_title=state.target_thread_title,
					)
					sub_ids.append(sid)
			set_batch_session(chat_id, user_id, "grpcfg", sub_ids, back_cb="grpcfg:rb:back")
			pairs = await _db.get_subscriptions_by_ids(sub_ids)
			text, markup = build_batch_detail_view(
				pairs, tr, prefix="grpcfg", back_cb="grpcfg:rb:back", chat_titles=chat_titles,
			)
			await safe_edit_message(msg, text, markup)
			await callback.answer()
			return
		if len(parts) >= 3 and parts[2] == "back":
			text, markup = await build_group_home_view(_db, chat_id, user_id, title, tr, reset_browser=False)
			await safe_edit_message(msg, text, markup)
			await callback.answer()
			return

	if action == "bind" and len(parts) >= 3:
		repo_id = _safe_int(parts[2])
		repo = await _db.get_repository_by_id(repo_id) if repo_id is not None else None
		if repo is None:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		state = get_browser_state(chat_id, user_id, "grpcfg")
		sub_id = await _db.add_subscription(
			repo.id, chat_id, transport="telegram", label=title,
			thread_id=state.target_thread_id, thread_title=state.target_thread_title,
		)
		pair = await _db.get_subscription_by_id(sub_id)
		if pair is not None:
			text, markup = build_binding_detail_view(
				pair[0], pair[1], tr, prefix="grpcfg", chat_titles=chat_titles,
			)
			await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.cfg_bound_here", id=sub_id))
		return

	if action == "sub" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None or pair[1].transport != "telegram" or pair[1].chat_id != chat_id:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		text, markup = build_binding_detail_view(
			pair[0], pair[1], tr, prefix="grpcfg", chat_titles=chat_titles,
		)
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "delask" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None or pair[1].transport != "telegram" or pair[1].chat_id != chat_id:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		repo, sub = pair
		chat_titles = await _db.get_chat_titles()
		target_name = mask_subscription_target(sub, chat_titles=chat_titles)
		text = tr.t(
			"bot.cfg_del_confirm",
			id=sub.id,
			target=escape(target_name),
			repo=escape(repo.full_name),
		)
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_del_yes"), callback_data=f"grpcfg:del:{sub.id}"),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=f"grpcfg:sub:{sub.id}"),
		]])
		await safe_edit_message(msg, text, markup)
		await callback.answer()
		return

	if action == "del" and len(parts) >= 3:
		sub_id = _safe_int(parts[2])
		pair = await _db.get_subscription_by_id(sub_id) if sub_id is not None else None
		if pair is None or pair[1].transport != "telegram" or pair[1].chat_id != chat_id:
			await safe_answer_callback(callback, tr.t("bot.cfg_missing_item"), show_alert=True)
			return
		await _db.remove_subscription_by_id(sub_id)
		text, markup = await build_group_home_view(_db, chat_id, user_id, title, tr, reset_browser=False)
		await safe_edit_message(msg, text, markup)
		await safe_answer_callback(callback, tr.t("bot.cfg_unbound", id=sub_id))
		return

	await callback.answer()


def _safe_int(value: str) -> int | None:
	try:
		return int(value)
	except ValueError:
		return None

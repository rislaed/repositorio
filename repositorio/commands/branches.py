"""DM commands for managing branch, path, event, and user filters across bindings."""

from html import escape
import json
import logging

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..database import Database, Repository, Subscription
from ..filters import split_rule_tokens
from ..i18n import Translator, available_locales, get_translator, get_user_translator, is_valid_language
from ..platforms import get_platform_events
from ..transports import mask_subscription_target
from ..utils.restrictions import OwnerOnly
from .filters_ui import format_events_summary, format_rules_summary, validate_and_serialize_cli_rules

log = logging.getLogger(__name__)

branches_router = Router()
branches_router.message.filter(OwnerOnly())

_db: Database | None = None

_RULE_CLI_SPEC: dict[str, dict[str, str]] = {
	"branch": {
		"attr": "branch_filter",
		"cb_tag": "brs",
		"usage_key": "bot.branches_usage",
		"header_key": "bot.branches_header",
		"updated_key": "bot.branches_updated",
		"btn_key": "bot.cfg_btn_branches",
	},
	"user": {
		"attr": "user_filter",
		"cb_tag": "usrs",
		"usage_key": "bot.users_usage",
		"header_key": "bot.users_header",
		"updated_key": "bot.users_updated",
		"btn_key": "bot.cfg_btn_users",
	},
	"path": {
		"attr": "path_filter",
		"cb_tag": "pts",
		"usage_key": "bot.paths_usage",
		"header_key": "bot.paths_header",
		"updated_key": "bot.paths_updated",
		"btn_key": "bot.cfg_btn_paths",
	},
}


def set_database(db: Database):
	global _db
	_db = db


async def resolve_binding_args(
	db: Database,
	parts: list[str],
	default_chat_id: int,
	tr: Translator,
) -> tuple[Repository | None, Subscription | None, list[str], str | None]:
	"""Resolve either `#<sub_id>` or `[chat_id] <owner/repo>` into target binding state."""
	arg1 = parts[1]
	if arg1.startswith("#"):
		try:
			sub_id = int(arg1[1:])
		except ValueError:
			return None, None, [], tr.t("bot.binding_not_found", id=escape(arg1))
		pair = await db.get_subscription_by_id(sub_id)
		if pair is None:
			return None, None, [], tr.t("bot.binding_not_found", id=sub_id)
		repo, sub = pair
		return repo, sub, parts[2:], None

	chat_id = default_chat_id
	full_name = arg1
	rest = parts[2:]
	if len(parts) >= 3:
		try:
			chat_id = int(arg1)
			full_name = parts[2]
			rest = parts[3:]
		except ValueError:
			pass

	full_name = full_name.strip("/")
	repo = await db.get_repository(full_name)
	if repo is None:
		return None, None, [], tr.t("bot.remove_not_found", repo=escape(full_name))

	if not rest:
		return repo, None, [], None

	subs = await db.get_subscriptions_by_repo_id(repo.id)
	target_sub = next(
		(s for s in subs if s.transport == "telegram" and s.chat_id == chat_id),
		None,
	)
	if target_sub is None:
		return repo, None, [], tr.t("bot.sub_missing")
	return repo, target_sub, rest, None


async def _handle_rule_filter_command(message: Message, kind: str) -> None:
	spec = _RULE_CLI_SPEC[kind]
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t(spec["usage_key"]))
		return

	repo, target_sub, rest, error = await resolve_binding_args(_db, parts, message.chat.id, tr)
	if error:
		await message.answer(error)
		return

	chat_titles = await _db.get_chat_titles()

	if not rest:
		subs = [target_sub] if target_sub is not None else await _db.get_subscriptions_by_repo_id(repo.id)
		if not subs:
			await message.answer(tr.t("bot.branches_no_subs"))
			return
		lines = [tr.t(spec["header_key"], repo=escape(repo.full_name))]
		for sub in subs:
			lines.append(
				tr.t(
					"bot.binding_filter_line",
					id=sub.id,
					target=escape(mask_subscription_target(sub, chat_titles)),
					value=escape(format_rules_summary(getattr(sub, spec["attr"]))),
				)
			)
		markup = (
			InlineKeyboardMarkup(inline_keyboard=[[
				InlineKeyboardButton(
					text=tr.t(spec["btn_key"], badge=""),
					callback_data=f"cfg:{spec['cb_tag']}:{target_sub.id}:0",
				)
			]])
			if target_sub is not None
			else None
		)
		await message.answer("\n".join(lines), reply_markup=markup)
		return

	tokens = split_rule_tokens(" ".join(rest), split_spaces=True)
	if kind == "user":
		tokens = [
			("!" + tok[1:].lstrip("@")) if tok.startswith("!") else tok.lstrip("@")
			for tok in tokens
		]
	serialized, err = validate_and_serialize_cli_rules(tokens)
	if err is not None:
		await message.answer(tr.t("bot.filter_rule_invalid", rule=escape(" ".join(rest)), error=escape(err)))
		return

	if kind == "branch":
		updated = await _db.update_subscription_branches_by_id(target_sub.id, serialized)
	elif kind == "user":
		updated = await _db.update_subscription_users_by_id(target_sub.id, serialized)
	else:
		updated = await _db.update_subscription_paths_by_id(target_sub.id, serialized)

	if updated:
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(
				text=tr.t(spec["btn_key"], badge=""),
				callback_data=f"cfg:{spec['cb_tag']}:{target_sub.id}:0",
			)
		]])
		await message.answer(
			tr.t(
				spec["updated_key"],
				repo=escape(repo.full_name),
				target=escape(mask_subscription_target(target_sub, chat_titles)),
				id=target_sub.id,
				pattern=escape(format_rules_summary(serialized)),
			),
			reply_markup=markup,
		)
	else:
		await message.answer(tr.t("bot.sub_missing"))


@branches_router.message(Command("branches"))
async def cmd_branches(message: Message):
	"""Set or view branch filter rules for a repository or `#sub_id` binding."""
	await _handle_rule_filter_command(message, "branch")


@branches_router.message(Command("users"))
async def cmd_users(message: Message):
	"""Set or view user/author filter rules for a repository or `#sub_id` binding."""
	await _handle_rule_filter_command(message, "user")


@branches_router.message(Command("paths"))
async def cmd_paths(message: Message):
	"""Set or view file path filter rules for a repository or `#sub_id` binding."""
	await _handle_rule_filter_command(message, "path")


@branches_router.message(Command("events"))
async def cmd_events(message: Message):
	"""Set or view event filter for a repository or `#sub_id` binding."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.events_usage"))
		return

	repo, target_sub, rest, error = await resolve_binding_args(_db, parts, message.chat.id, tr)
	if error:
		await message.answer(error)
		return

	if not rest:
		subs = [target_sub] if target_sub is not None else await _db.get_subscriptions_by_repo_id(repo.id)
		if not subs:
			await message.answer(tr.t("bot.branches_no_subs"))
			return
		chat_titles = await _db.get_chat_titles()
		lines = [tr.t("bot.events_header", repo=escape(repo.full_name))]
		for sub in subs:
			lines.append(
				tr.t(
					"bot.binding_filter_line",
					id=sub.id,
					target=escape(mask_subscription_target(sub, chat_titles)),
					value=escape(format_events_summary(sub.events)),
				)
			)
		await message.answer("\n".join(lines))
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

	updated = await _db.update_subscription_events_by_id(target_sub.id, events_str)
	if updated:
		chat_titles = await _db.get_chat_titles()
		await message.answer(
			tr.t(
				"bot.events_updated",
				repo=escape(repo.full_name),
				target=escape(mask_subscription_target(target_sub, chat_titles)),
				id=target_sub.id,
				events=escape(format_events_summary(events_str)),
			)
		)
	else:
		await message.answer(tr.t("bot.sub_missing"))


@branches_router.message(Command("lang"))
async def cmd_lang(message: Message):
	"""View or set notification language for a repository or `#sub_id` binding."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 2:
		avail = ", ".join(loc.code for loc in available_locales())
		await message.answer(tr.t("bot.lang_usage", available=avail))
		return

	repo, target_sub, rest, error = await resolve_binding_args(_db, parts, message.chat.id, tr)
	if error:
		await message.answer(error)
		return

	chat_titles = await _db.get_chat_titles()
	if not rest:
		subs = [target_sub] if target_sub is not None else await _db.get_subscriptions_by_repo_id(repo.id)
		if not subs:
			await message.answer(tr.t("bot.branches_no_subs"))
			return
		lines = [tr.t("bot.lang_header", repo=escape(repo.full_name))]
		for sub in subs:
			sub_tr = get_translator(sub.lang)
			lines.append(
				tr.t(
					"bot.binding_filter_line",
					id=sub.id,
					target=escape(mask_subscription_target(sub, chat_titles)),
					value=escape(f"{sub_tr.label} ({sub_tr.lang})"),
				)
			)
		await message.answer("\n".join(lines))
		return

	code = rest[0].lower()
	if not is_valid_language(code):
		avail = ", ".join(loc.code for loc in available_locales())
		await message.answer(tr.t("bot.lang_unknown", code=escape(code), available=avail))
		return

	updated = await _db.update_subscription_lang_by_id(target_sub.id, code)
	if updated:
		sub_tr = get_translator(code)
		await message.answer(
			tr.t(
				"bot.lang_binding_updated",
				repo=escape(repo.full_name),
				target=escape(mask_subscription_target(target_sub, chat_titles)),
				id=target_sub.id,
				label=escape(sub_tr.label),
				code=escape(sub_tr.lang),
			)
		)
	else:
		await message.answer(tr.t("bot.sub_missing"))

"""DM commands for managing branch, event, and user filters across bindings."""

from html import escape
import json
import logging

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..database import Database, Repository, Subscription
from ..filters import split_rule_tokens
from ..i18n import Translator, get_translator
from ..transports import VALID_EVENTS, mask_subscription_target
from ..utils.restrictions import OwnerOnly
from .filters_ui import format_events_summary, format_rules_summary, validate_and_serialize_cli_rules

log = logging.getLogger(__name__)

branches_router = Router()
branches_router.message.filter(OwnerOnly())

_db: Database | None = None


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


@branches_router.message(Command("branches"))
async def cmd_branches(message: Message):
	"""Set or view branch filter rules for a repository or `#sub_id` binding."""
	tr = get_translator(await _db.get_language())
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.branches_usage"))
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
		lines = [tr.t("bot.branches_header", repo=escape(repo.full_name))]
		for sub in subs:
			lines.append(
				tr.t(
					"bot.binding_filter_line",
					id=sub.id,
					target=escape(mask_subscription_target(sub)),
					value=escape(format_rules_summary(sub.branch_filter)),
				)
			)
		markup = (
			InlineKeyboardMarkup(inline_keyboard=[[
				InlineKeyboardButton(
					text=tr.t("bot.cfg_btn_branches", badge=""),
					callback_data=f"cfg:brs:{target_sub.id}:0",
				)
			]])
			if target_sub is not None
			else None
		)
		await message.answer("\n".join(lines), reply_markup=markup)
		return

	tokens = split_rule_tokens(" ".join(rest), split_spaces=True)
	serialized, err = validate_and_serialize_cli_rules(tokens)
	if err is not None:
		await message.answer(tr.t("bot.filter_rule_invalid", rule=escape(" ".join(rest)), error=escape(err)))
		return

	updated = await _db.update_subscription_branches_by_id(target_sub.id, serialized)
	if updated:
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_branches", badge=""),
				callback_data=f"cfg:brs:{target_sub.id}:0",
			)
		]])
		await message.answer(
			tr.t(
				"bot.branches_updated",
				repo=escape(repo.full_name),
				target=escape(mask_subscription_target(target_sub)),
				id=target_sub.id,
				pattern=escape(format_rules_summary(serialized)),
			),
			reply_markup=markup,
		)
	else:
		await message.answer(tr.t("bot.sub_missing"))


@branches_router.message(Command("users"))
async def cmd_users(message: Message):
	"""Set or view user/author filter rules for a repository or `#sub_id` binding."""
	tr = get_translator(await _db.get_language())
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.users_usage"))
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
		lines = [tr.t("bot.users_header", repo=escape(repo.full_name))]
		for sub in subs:
			lines.append(
				tr.t(
					"bot.binding_filter_line",
					id=sub.id,
					target=escape(mask_subscription_target(sub)),
					value=escape(format_rules_summary(sub.user_filter)),
				)
			)
		markup = (
			InlineKeyboardMarkup(inline_keyboard=[[
				InlineKeyboardButton(
					text=tr.t("bot.cfg_btn_users", badge=""),
					callback_data=f"cfg:usrs:{target_sub.id}:0",
				)
			]])
			if target_sub is not None
			else None
		)
		await message.answer("\n".join(lines), reply_markup=markup)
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

	updated = await _db.update_subscription_users_by_id(target_sub.id, serialized)
	if updated:
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(
				text=tr.t("bot.cfg_btn_users", badge=""),
				callback_data=f"cfg:usrs:{target_sub.id}:0",
			)
		]])
		await message.answer(
			tr.t(
				"bot.users_updated",
				repo=escape(repo.full_name),
				target=escape(mask_subscription_target(target_sub)),
				id=target_sub.id,
				pattern=escape(format_rules_summary(serialized)),
			),
			reply_markup=markup,
		)
	else:
		await message.answer(tr.t("bot.sub_missing"))


@branches_router.message(Command("events"))
async def cmd_events(message: Message):
	"""Set or view event filter for a repository or `#sub_id` binding."""
	tr = get_translator(await _db.get_language())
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
		lines = [tr.t("bot.events_header", repo=escape(repo.full_name))]
		for sub in subs:
			lines.append(
				tr.t(
					"bot.binding_filter_line",
					id=sub.id,
					target=escape(mask_subscription_target(sub)),
					value=escape(format_events_summary(sub.events)),
				)
			)
		await message.answer("\n".join(lines))
		return

	if rest[0].lower() == "all":
		events_str = "all"
	else:
		selected = []
		valid_set = set(VALID_EVENTS)
		for token in rest:
			ev = token.lower()
			if ev in valid_set and ev not in selected:
				selected.append(ev)
		if not selected:
			await message.answer(tr.t("bot.events_invalid", valid=", ".join(VALID_EVENTS)))
			return
		events_str = json.dumps(selected)

	updated = await _db.update_subscription_events_by_id(target_sub.id, events_str)
	if updated:
		await message.answer(
			tr.t(
				"bot.events_updated",
				repo=escape(repo.full_name),
				target=escape(mask_subscription_target(target_sub)),
				id=target_sub.id,
				events=escape(format_events_summary(events_str)),
			)
		)
	else:
		await message.answer(tr.t("bot.sub_missing"))

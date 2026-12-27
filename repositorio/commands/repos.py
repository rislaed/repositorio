"""Bot commands for listing, adding, and removing tracked repositories."""

from html import escape
import logging
import secrets

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

from ..consts import WEBHOOK_BASE_URL
from ..database import Database
from ..i18n import get_user_translator
from ..platforms import PLATFORMS, get_platform
from ..utils.restrictions import OwnerOnly
from .repo_browser import (
	build_manual_webhook_instructions,
	build_remote_add_view,
	format_repo_status_icon,
	get_browser_state,
	install_repo_manual,
	is_managed_webhook_id,
	normalize_target_name,
	refresh_remote_repos,
)

log = logging.getLogger(__name__)

repos_router = Router()
repos_router.message.filter(OwnerOnly())

_db: Database | None = None


def set_database(db: Database):
	global _db
	_db = db


@repos_router.message(Command("start"))
async def cmd_start(message: Message):
	tr = get_user_translator(message)
	await message.answer(tr.t("bot.start"))


@repos_router.message(Command("repos"))
async def cmd_repos(message: Message):
	tr = get_user_translator(message)
	repos = await _db.list_repositories()
	if not repos:
		await message.answer(tr.t("bot.repos_empty"))
		return
	lines = []
	for repo in repos:
		if repo.webhook_id == "manual":
			status = f"🔧 {tr.t('bot.repos_manual_webhook')}"
		elif repo.webhook_id:
			status = "✅"
		else:
			status = f"⚠️ {tr.t('bot.repos_no_webhook')}"
		lines.append(f"• <code>{escape(repo.full_name)}</code> ({repo.platform}) {status}")
	await message.answer("\n".join(lines))


async def _add_manual_and_reply(message: Message, platform: str, raw_target: str, tr) -> None:
	ok, res = await install_repo_manual(_db, platform, raw_target, message.chat.id)
	if not ok:
		if res == "already_exists":
			await message.answer(tr.t("bot.add_exists", repo=escape(normalize_target_name(raw_target))))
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


@repos_router.message(Command("manualhook"))
async def cmd_manualhook(message: Message):
	"""Add a repository or org/* with manual webhook instructions & generated secret."""
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 3:
		await message.answer(tr.t("bot.manualhook_usage"))
		return
	platform = parts[1].lower()
	adapter = get_platform(platform)
	if adapter is None:
		await message.answer(tr.t("bot.add_bad_platform", platforms=", ".join(PLATFORMS)))
		return
	await _add_manual_and_reply(message, adapter.name, parts[2], tr)


@repos_router.message(Command("add"))
async def cmd_add(message: Message):
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) == 1 and message.from_user is not None:
		state = get_browser_state(message.chat.id, message.from_user.id, "cfg_add")
		state.owner_idx = None
		state.page = 0
		state.multi_mode = False
		await refresh_remote_repos(state)
		existing = await _db.list_repositories()
		text, markup = build_remote_add_view(existing, state, tr, back_cb="cfg:repos")
		await message.answer(text, reply_markup=markup)
		return

	if len(parts) < 3:
		await message.answer(tr.t("bot.add_usage"))
		return

	platform = parts[1].lower()
	full_name = normalize_target_name(parts[2])
	is_manual = len(parts) >= 4 and parts[3].lower() in ("manual", "hook")

	adapter = get_platform(platform)
	if adapter is None:
		await message.answer(tr.t("bot.add_bad_platform", platforms=", ".join(PLATFORMS)))
		return

	if is_manual:
		await _add_manual_and_reply(message, adapter.name, full_name, tr)
		return

	existing = await _db.get_repository_by_platform(adapter.name, full_name)
	if existing:
		await message.answer(tr.t("bot.add_exists", repo=escape(full_name)))
		return

	webhook_secret = secrets.token_hex(16)
	webhook_url = f"{WEBHOOK_BASE_URL}{adapter.hook_path}"
	try:
		webhook_id = await adapter.create_webhook(full_name, webhook_url, webhook_secret)
	except Exception as e:
		log.exception("Failed to create %s webhook", adapter.display_name)
		from .settings import set_pending_manual_target
		user_id = message.from_user.id if message.from_user else 0
		set_pending_manual_target(message.chat.id, user_id, adapter.name, full_name)
		fallback_markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(
				text=tr.t("bot.add_btn_fallback_manual"),
				callback_data="cfg:manual:fallback",
			)
		]])
		await message.answer(
			tr.t("bot.add_webhook_failed", platform=adapter.display_name, error=escape(str(e))),
			reply_markup=fallback_markup,
		)
		return

	repo_id = await _db.add_repository(adapter.name, full_name, webhook_id, webhook_secret)
	await _db.add_subscription(repo_id, message.chat.id)

	await message.answer(
		tr.t("bot.add_success", repo=escape(full_name), platform=adapter.name, webhook_id=webhook_id or "pending")
	)


@repos_router.message(Command("remove"))
async def cmd_remove(message: Message):
	tr = get_user_translator(message)
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.remove_usage"))
		return

	if len(parts) >= 3 and get_platform(parts[1].lower()) is not None:
		platform = parts[1].lower()
		full_name = normalize_target_name(parts[2])
	else:
		platform = None
		raw = parts[1].strip("/")
		full_name = raw if "/" in raw else normalize_target_name(raw)

	existing = await _db.get_repository(full_name, platform=platform)
	if not existing:
		await message.answer(tr.t("bot.remove_not_found", repo=escape(full_name)))
		return
	adapter = get_platform(existing.platform)
	if adapter is not None and not adapter.supports_delete:
		await message.answer(tr.t("bot.cfg_repo_delete_disabled"))
		return
	repo = await _db.remove_repository(full_name, platform=platform)
	if not repo:
		await message.answer(tr.t("bot.remove_not_found", repo=escape(full_name)))
		return

	if is_managed_webhook_id(repo.webhook_id) and adapter is not None:
		try:
			await adapter.delete_webhook(repo.full_name, repo.webhook_id)
		except Exception:
			log.exception("Failed to delete %s webhook (repo already removed from DB)", adapter.display_name)

	await message.answer(tr.t("bot.remove_success", repo=escape(repo.full_name)))

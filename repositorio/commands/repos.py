"""Bot commands for listing, adding, and removing tracked repositories."""

import logging
import secrets

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from ..consts import WEBHOOK_BASE_URL
from ..database import Database
from ..i18n import get_translator
from ..platforms import PLATFORMS, get_platform
from ..utils.restrictions import OwnerOnly
from .repo_browser import build_remote_add_view, get_browser_state, refresh_remote_repos

log = logging.getLogger(__name__)

repos_router = Router()
repos_router.message.filter(OwnerOnly())

_db: Database | None = None


def set_database(db: Database):
	global _db
	_db = db


@repos_router.message(Command("start"))
async def cmd_start(message: Message):
	tr = get_translator(await _db.get_language())
	await message.answer(tr.t("bot.start"))


@repos_router.message(Command("repos"))
async def cmd_repos(message: Message):
	tr = get_translator(await _db.get_language())
	repos = await _db.list_repositories()
	if not repos:
		await message.answer(tr.t("bot.repos_empty"))
		return
	lines = []
	for repo in repos:
		status = "✅" if repo.webhook_id else f"⚠️ {tr.t('bot.repos_no_webhook')}"
		lines.append(f"• <code>{repo.full_name}</code> ({repo.platform}) {status}")
	await message.answer("\n".join(lines))


@repos_router.message(Command("add"))
async def cmd_add(message: Message):
	tr = get_translator(await _db.get_language())
	parts = (message.text or "").split()
	if len(parts) == 1 and message.from_user is not None:
		state = get_browser_state(message.chat.id, message.from_user.id, "cfg_add")
		state.owner_idx = None
		state.page = 0
		state.multi_mode = False
		await refresh_remote_repos(state)
		if state.remote_items:
			existing = await _db.list_repositories()
			text, markup = build_remote_add_view(existing, state, tr, back_cb="cfg:repos")
			await message.answer(text, reply_markup=markup)
			return

	if len(parts) < 3:
		await message.answer(tr.t("bot.add_usage"))
		return

	platform = parts[1].lower()
	full_name = parts[2].strip("/")

	adapter = get_platform(platform)
	if adapter is None:
		await message.answer(tr.t("bot.add_bad_platform", platforms=", ".join(PLATFORMS)))
		return

	existing = await _db.get_repository(full_name)
	if existing:
		await message.answer(tr.t("bot.add_exists", repo=full_name))
		return

	webhook_secret = secrets.token_hex(16)
	webhook_url = f"{WEBHOOK_BASE_URL}{adapter.hook_path}"
	try:
		webhook_id = await adapter.create_webhook(full_name, webhook_url, webhook_secret)
	except Exception as e:
		log.exception("Failed to create %s webhook", adapter.display_name)
		await message.answer(tr.t("bot.add_webhook_failed", platform=adapter.display_name, error=e))
		return

	repo_id = await _db.add_repository(adapter.name, full_name, webhook_id, webhook_secret)
	await _db.add_subscription(repo_id, message.chat.id)

	await message.answer(
		tr.t("bot.add_success", repo=full_name, platform=adapter.name, webhook_id=webhook_id or "pending")
	)


@repos_router.message(Command("remove"))
async def cmd_remove(message: Message):
	tr = get_translator(await _db.get_language())
	parts = (message.text or "").split()
	if len(parts) < 2:
		await message.answer(tr.t("bot.remove_usage"))
		return

	full_name = parts[1].strip("/")
	repo = await _db.remove_repository(full_name)
	if not repo:
		await message.answer(tr.t("bot.remove_not_found", repo=full_name))
		return

	adapter = get_platform(repo.platform)
	if repo.webhook_id and adapter is not None:
		try:
			await adapter.delete_webhook(repo.full_name, repo.webhook_id)
		except Exception:
			log.exception("Failed to delete %s webhook (repo already removed from DB)", adapter.display_name)

	await message.answer(tr.t("bot.remove_success", repo=repo.full_name))

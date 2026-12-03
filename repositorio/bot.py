import logging
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

from .consts import TELEGRAM_BOT_TOKEN, TELEGRAM_PROXY

log = logging.getLogger(__name__)


def create_bot() -> Bot:
	if not TELEGRAM_BOT_TOKEN:
		raise ValueError("Telegram bot token not found. Set REPOSITORIO_TELEGRAM_TOKEN env var.")
	session = None
	if TELEGRAM_PROXY:
		from aiogram.client.session.aiohttp import AiohttpSession
		session = AiohttpSession(proxy=TELEGRAM_PROXY)
	return Bot(
		token=TELEGRAM_BOT_TOKEN,
		session=session,
		default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True),
	)


def create_dispatcher() -> Dispatcher:
	dp = Dispatcher()
	return dp

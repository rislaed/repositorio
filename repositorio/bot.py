import logging
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties

from .consts import TELEGRAM_BOT_TOKEN

log = logging.getLogger(__name__)


def create_bot() -> Bot:
	if not TELEGRAM_BOT_TOKEN:
		raise ValueError("Telegram bot token not found. Set REPOSITORIO_TELEGRAM_TOKEN env var.")
	return Bot(
		token=TELEGRAM_BOT_TOKEN,
		default=DefaultBotProperties(parse_mode="HTML"),
	)


def create_dispatcher() -> Dispatcher:
	dp = Dispatcher()
	return dp

"""Repositorio — multi-transport bot for repository event notifications."""

import asyncio
import logging
from aiogram.exceptions import TelegramNetworkError
from aiohttp import web

from .consts import WEBHOOK_SERVER_HOST, WEBHOOK_SERVER_PORT, DEBUGGING_ENABLED
from .database import Database
from .bot import create_bot, create_dispatcher
from .extensions import AppContext, load_extensions
from .server import DeliveryDeduplicator, create_webhook_app
from .transports import (
	DiscordTransport,
	NotificationDispatcher,
	PreviewStore,
	SingleDiffController,
	TelegramTransport,
	create_diff_router,
)
from .commands import create_commands_router
from .commands.repos import set_database as set_repos_db
from .commands.branches import set_database as set_branches_db
from .commands.filters_ui import set_dispatcher as set_filters_ui_dispatcher
from .commands.settings import set_database as set_settings_db, set_dispatcher as set_settings_dispatcher
from .commands.group import set_database as set_group_db
from .utils.avatars import AvatarCache

log = logging.getLogger(__name__)


async def start():
	"""Initialize and start all services."""
	# Logging
	logging.basicConfig(
		level=logging.DEBUG if DEBUGGING_ENABLED else logging.INFO,
		format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
	)
	logging.getLogger("aiosqlite").setLevel(logging.INFO)
	logging.getLogger("PIL").setLevel(logging.INFO)

	# Database
	db = Database()
	await db.initialize()
	log.info("Database initialized")

	# Set database references for command handlers
	set_repos_db(db)
	set_branches_db(db)
	set_settings_db(db)
	set_group_db(db)

	# Avatar cache
	avatar_cache = AvatarCache()

	# Telegram bot, transports & unified dispatcher
	bot = create_bot()
	dp = create_dispatcher()
	preview_store = PreviewStore(db=db)
	diff_controller = SingleDiffController(preview_store=preview_store, db=db, avatar_cache=avatar_cache)
	dp.include_router(create_diff_router(diff_controller, bot, db))
	dp.include_router(create_commands_router())

	dispatcher = NotificationDispatcher(
		db=db,
		avatar_cache=avatar_cache,
		transports={
			"telegram": TelegramTransport(bot, diff_controller=diff_controller, preview_store=preview_store, db=db),
			"discord": DiscordTransport(),
		},
	)
	set_settings_dispatcher(dispatcher)
	set_filters_ui_dispatcher(dispatcher)

	# Webhook server & unified extension context
	dedup = DeliveryDeduplicator()
	app = create_webhook_app(db, dispatcher, preview_store=preview_store, dedup=dedup)
	app_ctx = AppContext(
		bot=bot,
		dispatcher=dispatcher,
		db=db,
		avatar_cache=avatar_cache,
		preview_store=preview_store,
		app=app,
		dedup=dedup,
	)
	loaded_exts = await load_extensions(app_ctx)
	if loaded_exts:
		log.info("Loaded %d extension(s): %s", len(loaded_exts), ", ".join(ext.manifest.name for ext in loaded_exts))
	app_ctx.mount_routers(dp)
	await app_ctx.run_startup_hooks()

	runner = web.AppRunner(app)
	await runner.setup()
	site = web.TCPSite(runner, WEBHOOK_SERVER_HOST, WEBHOOK_SERVER_PORT)
	await site.start()
	log.info("Webhook server started on %s:%d", WEBHOOK_SERVER_HOST, WEBHOOK_SERVER_PORT)

	try:
		# Run bot polling (blocks until stopped)
		log.info("Starting Telegram bot polling...")
		await dp.start_polling(bot)
	except TelegramNetworkError:
		log.critical("Telegram connection cannot be established, check REPOSITORIO_TELEGRAM_PROXY settings.")
		raise
	finally:
		log.info("Shutting down...")
		await app_ctx.run_shutdown_hooks()
		await runner.cleanup()
		await avatar_cache.close()
		await db.close()
		await bot.session.close()

"""aiohttp webhook receiver delegating platform ingestion and unified dispatch."""

from __future__ import annotations
import json
import logging
import time

from aiohttp import web

from .consts import DELIVERY_DEDUP_MAX_SIZE, DELIVERY_DEDUP_TTL
from .database import Database
from .platforms import PLATFORMS, PlatformAdapter
from .transports import NotificationDispatcher

log = logging.getLogger(__name__)

_DB_KEY = web.AppKey("db", Database)
_DISPATCHER_KEY = web.AppKey("dispatcher", NotificationDispatcher)
_DEDUP_KEY = web.AppKey("dedup", "DeliveryDeduplicator")


class DeliveryDeduplicator:
	"""Bounded TTL cache for webhook delivery IDs to suppress duplicate retries."""

	def __init__(self, ttl: int = DELIVERY_DEDUP_TTL, max_size: int = DELIVERY_DEDUP_MAX_SIZE):
		self._ttl = ttl
		self._max_size = max_size
		self._seen: dict[str, float] = {}

	def seen_or_add(self, delivery_id: str) -> bool:
		"""Return True if *delivery_id* was already processed within TTL, else record it."""
		if not delivery_id:
			return False
		now = time.monotonic()
		if len(self._seen) >= self._max_size:
			cutoff = now - self._ttl
			self._seen = {k: ts for k, ts in self._seen.items() if ts >= cutoff}
			if len(self._seen) >= self._max_size:
				oldest = min(self._seen, key=self._seen.get)
				del self._seen[oldest]

		ts = self._seen.get(delivery_id)
		if ts is not None and now - ts < self._ttl:
			return True
		self._seen[delivery_id] = now
		return False


async def _cleanup_dispatcher(app: web.Application) -> None:
	dispatcher = app.get(_DISPATCHER_KEY)
	if dispatcher is not None:
		await dispatcher.close()


def create_webhook_app(
	db: Database,
	dispatcher: NotificationDispatcher,
) -> web.Application:
	"""Create the aiohttp webhook server routing every registered PlatformAdapter."""
	app = web.Application()
	app[_DB_KEY] = db
	app[_DISPATCHER_KEY] = dispatcher
	app[_DEDUP_KEY] = DeliveryDeduplicator()
	app.on_cleanup.append(_cleanup_dispatcher)

	for adapter in PLATFORMS.values():
		app.router.add_post(adapter.hook_path, _make_webhook_handler(adapter))
	app.router.add_get("/health", handle_health)
	return app


def _make_webhook_handler(adapter: PlatformAdapter):
	async def _handler(request: web.Request) -> web.Response:
		return await handle_webhook(request, adapter)

	return _handler


async def handle_health(request: web.Request) -> web.Response:
	return web.json_response({"status": "ok"})


async def handle_webhook(request: web.Request, adapter: PlatformAdapter) -> web.Response:
	"""Verify, deduplicate, parse, enrich, and dispatch an incoming platform webhook."""
	event_type = request.headers.get(adapter.event_header, "")
	delivery_id = request.headers.get(adapter.delivery_header, "")

	body = await request.read()
	try:
		payload = json.loads(body)
	except json.JSONDecodeError:
		return web.Response(status=400, text="Invalid JSON")

	db = request.app[_DB_KEY]
	repo_name = adapter.extract_repo_name(payload)
	repo = await db.get_repository_by_platform(adapter.name, repo_name) if repo_name else None
	secret = repo.webhook_secret if repo else adapter.default_secret

	if not adapter.verify_request(request.headers, body, secret):
		log.warning("Invalid %s webhook signature for %s", adapter.display_name, repo_name or "<unknown>")
		return web.Response(status=403, text="Invalid signature")

	dedup = request.app[_DEDUP_KEY]
	if delivery_id and dedup.seen_or_add(f"{adapter.name}:{delivery_id}"):
		return web.Response(status=200, text="Duplicate delivery ignored")

	event = adapter.parse_event(event_type, payload)
	if event is None:
		return web.Response(status=200, text="Event ignored")

	await adapter.enrich_event(event, payload)
	log.info("%s %s event for %s", adapter.display_name, event_type, event.repository)

	dispatcher = request.app[_DISPATCHER_KEY]
	await dispatcher.dispatch(event)
	return web.Response(status=200, text="OK")

"""aiohttp webhook receiver delegating platform ingestion and unified dispatch."""

from __future__ import annotations
from html import escape
import json
import logging
import time

from aiohttp import web

from .consts import DELIVERY_DEDUP_MAX_SIZE, DELIVERY_DEDUP_TTL
from .database import Database
from .events import PullRequestEvent, PushEvent
from .platforms import PLATFORMS, PlatformAdapter
from .transports import NotificationDispatcher, PreviewStore, detect_preview_image_meta

log = logging.getLogger(__name__)

_DB_KEY = web.AppKey("db", Database)
_DISPATCHER_KEY = web.AppKey("dispatcher", NotificationDispatcher)
_DEDUP_KEY = web.AppKey("dedup", "DeliveryDeduplicator")
_PREVIEW_KEY = web.AppKey("preview_store", PreviewStore)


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
	preview_store: PreviewStore | None = None,
	dedup: DeliveryDeduplicator | None = None,
) -> web.Application:
	"""Create the aiohttp webhook server routing every registered PlatformAdapter."""
	app = web.Application()
	app[_DB_KEY] = db
	app[_DISPATCHER_KEY] = dispatcher
	app[_DEDUP_KEY] = dedup or DeliveryDeduplicator()
	app[_PREVIEW_KEY] = preview_store or PreviewStore()
	app.on_cleanup.append(_cleanup_dispatcher)

	for adapter in PLATFORMS.values():
		app.router.add_post(adapter.hook_path, _make_webhook_handler(adapter))
	app.router.add_get(r"/p/{token}.{ext:(?:png|webp|jpg|jpeg)}", handle_preview_image)
	app.router.add_get("/p/{token}", handle_preview_page)
	app.router.add_get("/robots.txt", handle_robots)
	app.router.add_get("/health", handle_health)
	return app


def _make_webhook_handler(adapter: PlatformAdapter):
	async def _handler(request: web.Request) -> web.Response:
		return await handle_webhook(request, adapter)

	return _handler


async def handle_robots(request: web.Request) -> web.Response:
	return web.Response(text="User-agent: *\nAllow: /\n", content_type="text/plain")


async def handle_health(request: web.Request) -> web.Response:
	return web.json_response({"status": "ok"})


async def handle_preview_image(request: web.Request) -> web.Response:
	store = request.app[_PREVIEW_KEY]
	token = request.match_info.get("token", "")
	entry = await store.get_async(token)
	ua = request.headers.get("User-Agent", "")
	if entry is None:
		log.info("OpenGraph image %s -> 404 (ua=%s)", token, ua[:80])
		return web.Response(status=404, text="Not found")
	mime, _, _, _ = detect_preview_image_meta(entry.image_bytes)
	log.info("OpenGraph image %s -> 200 (%d bytes, %s, ua=%s)", token, len(entry.image_bytes), mime, ua[:80])
	return web.Response(
		body=entry.image_bytes,
		content_type=mime,
		headers={
			"Cache-Control": "public, max-age=86400",
			"ETag": f'"{token}"',
		},
	)


async def handle_preview_page(request: web.Request) -> web.Response:
	store = request.app[_PREVIEW_KEY]
	token = request.match_info.get("token", "").strip()
	raw_ua = request.headers.get("User-Agent", "")
	entry = await store.get_async(token)
	if entry is None:
		log.info("OpenGraph page %s -> 404 (ua=%s)", token, raw_ua[:80])
		return web.Response(status=404, text="Not found")

	ua = raw_ua.lower()
	is_crawler = any(
		k in ua
		for k in (
			"bot", "telegram", "twitter", "facebook", "discord", "slack",
			"whatsapp", "preview", "curl", "python", "httpx", "aiohttp",
		)
	)
	is_browser = any(k in ua for k in ("mozilla", "chrome", "safari", "firefox", "edg", "opr", "webkit"))
	if entry.target_url and is_browser and not is_crawler:
		log.info("OpenGraph page %s -> 302 (ua=%s)", token, raw_ua[:80])
		raise web.HTTPFound(entry.target_url)

	log.info("OpenGraph page %s -> 200 (ua=%s)", token, raw_ua[:80])
	preview_url = store.build_preview_url(token)
	image_url = store.build_image_url(token, entry.image_bytes)
	raw_title = entry.title or "Repositorio"
	title = escape(raw_title)
	raw_desc = (entry.description or "").strip()
	desc_meta = (
		f'<meta property="og:description" content="{escape(raw_desc)}">'
		f'<meta name="twitter:description" content="{escape(raw_desc)}">'
		if raw_desc and raw_desc != raw_title
		else ""
	)
	raw_site = (getattr(entry, "site_name", "") or "").strip()
	site_meta = f'<meta property="og:site_name" content="{escape(raw_site)}">' if raw_site else ""
	mime, _, w, h = detect_preview_image_meta(entry.image_bytes)
	dims_meta = (
		f'<meta property="og:image:width" content="{w}">'
		f'<meta property="og:image:height" content="{h}">'
		if w is not None and h is not None
		else ""
	)
	target_link = (
		f'<p><a href="{escape(entry.target_url)}">{escape(entry.target_url)}</a></p>'
		if entry.target_url
		else ""
	)
	html_doc = (
		'<!doctype html><html lang="en" prefix="og: https://ogp.me/ns#"><head>'
		'<meta charset="utf-8">'
		f"<title>{title}</title>"
		'<meta property="og:type" content="website">'
		f"{site_meta}"
		f'<meta property="og:url" content="{escape(preview_url)}">'
		f'<meta property="og:title" content="{title}">'
		f"{desc_meta}"
		f'<meta property="og:image" content="{escape(image_url)}">'
		f'<meta property="og:image:secure_url" content="{escape(image_url)}">'
		f'<meta property="og:image:type" content="{escape(mime)}">'
		f"{dims_meta}"
		'<meta name="twitter:card" content="summary_large_image">'
		f'<meta name="twitter:title" content="{title}">'
		f'<meta name="twitter:image" content="{escape(image_url)}">'
		f"</head><body>{target_link}</body></html>"
	)
	return web.Response(
		text=html_doc,
		content_type="text/html",
		headers={"Cache-Control": "public, max-age=300"},
	)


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
	repo = await db.find_repository_for_webhook(adapter.name, repo_name) if repo_name else None
	secret = repo.webhook_secret if repo else adapter.default_secret

	if not adapter.verify_request(request.headers, body, secret):
		log.warning("Invalid %s webhook signature for %s", adapter.display_name, repo_name or "<unknown>")
		return web.Response(status=403, text="Invalid signature")

	if repo is not None:
		await db.touch_repository_webhook(repo.id)

	dedup = request.app[_DEDUP_KEY]
	if delivery_id and dedup.seen_or_add(f"{adapter.name}:{delivery_id}"):
		log.info("Ignored duplicate %s %s delivery %s for %s", adapter.display_name, event_type, delivery_id, repo_name or "<unknown>")
		return web.Response(status=200, text="Duplicate delivery ignored")

	event = adapter.parse_event(event_type, payload)
	if event is None:
		log.info("Ignored %s %s event for %s (ref=%s)", adapter.display_name, event_type, repo_name or "<unknown>", payload.get("ref", ""))
		return web.Response(status=200, text="Event ignored")

	await adapter.enrich_event(event, payload)
	if isinstance(event, PushEvent):
		log.info(
			"%s %s event for %s (branch=%s, forced=%s, commits=%d, +%d/-%d)",
			adapter.display_name, event_type, event.repository,
			event.branch, event.forced, len(event.commits), event.additions, event.deletions,
		)
	elif isinstance(event, PullRequestEvent):
		log.info(
			"%s %s event for %s (#%d, action=%s, draft=%s, mergeable=%s)",
			adapter.display_name, event_type, event.repository,
			event.number, event.action, event.draft, event.mergeable,
		)
	else:
		log.info("%s %s event for %s", adapter.display_name, event_type, event.repository)

	dispatcher = request.app[_DISPATCHER_KEY]
	await dispatcher.dispatch(event)
	return web.Response(status=200, text="OK")

"""Unified application context and root-based extension manifest loader."""

from __future__ import annotations
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
import importlib
import inspect
import logging
from os import getenv
from pathlib import Path
import sys
import tomllib
from typing import Any

from aiogram import Bot, Dispatcher, Router
from aiohttp import web

from .consts import (
	DEFAULT_LANGUAGE,
	EXTENSION_DATA_DIR,
	EXTENSION_MANIFEST_NAME,
	EXTENSION_ROOTS,
	EXTENSIONS_DISABLED,
	OWNER_IDS,
	REPO_ROOT,
)
from .database import Database, Repository, Subscription
from .events import BaseEvent
from .i18n import is_valid_language, register_locale_dir
from .platforms import PlatformAdapter, register_platform
from .renderer.svg_icons import register_icons_dir, register_svg_icon_xml
from .registry import EVENTS, EventRegistry, EventSpec
from .renderer.base import CardRenderer
from .server import DeliveryDeduplicator
from .transports import DeliveryTarget, NotificationDispatcher, PreviewStore, SentNotification
from .utils.avatars import AvatarCache

log = logging.getLogger(__name__)

LifecycleHook = Callable[[], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ExtensionManifest:
	"""Parsed metadata from `<extension_root>/repositorio_extension.toml`."""
	name: str
	entry: str
	root_dir: Path
	manifest_path: Path
	enabled: bool = True
	description: str = ""


@dataclass(slots=True)
class LoadedExtension:
	manifest: ExtensionManifest
	setup_fn: Callable[[AppContext], Any]


@dataclass(slots=True)
class _SharedRuntime:
	routers: list[Router] = field(default_factory=list)
	routes: set[tuple[str, str]] = field(default_factory=set)
	startup_hooks: list[tuple[str, LifecycleHook]] = field(default_factory=list)
	shutdown_hooks: list[tuple[str, LifecycleHook]] = field(default_factory=list)


class AppContext:
	"""Cohesive runtime API exposed identically to core and extensions."""

	def __init__(
		self,
		*,
		bot: Bot,
		dispatcher: NotificationDispatcher,
		db: Database,
		avatar_cache: AvatarCache,
		preview_store: PreviewStore,
		app: web.Application,
		dedup: DeliveryDeduplicator,
		events: EventRegistry = EVENTS,
		owner_ids: Sequence[int] = OWNER_IDS,
		data_dir: Path = EXTENSION_DATA_DIR,
		scope: str = "core",
		runtime: _SharedRuntime | None = None,
	) -> None:
		self.bot = bot
		self.dispatcher = dispatcher
		self.db = db
		self.avatar_cache = avatar_cache
		self.preview_store = preview_store
		self.app = app
		self.dedup = dedup
		self.events = events
		self.owner_ids: tuple[int, ...] = tuple(owner_ids)
		self.data_dir = data_dir
		self.scope = scope
		self.logger = logging.getLogger(f"repositorio.{scope}" if scope != "core" else "repositorio")
		self._runtime = runtime or _SharedRuntime()

	def for_extension(self, name: str) -> AppContext:
		"""Return a scoped view sharing core services with isolated data dir and route prefix."""
		safe_name = name.strip().lower().replace(" ", "_")
		return AppContext(
			bot=self.bot,
			dispatcher=self.dispatcher,
			db=self.db,
			avatar_cache=self.avatar_cache,
			preview_store=self.preview_store,
			app=self.app,
			dedup=self.dedup,
			events=self.events,
			owner_ids=self.owner_ids,
			data_dir=self.data_dir / safe_name,
			scope=safe_name,
			runtime=self._runtime,
		)

	def register_event(self, spec: EventSpec, *, override: bool = False) -> EventSpec:
		return self.events.register(spec, override=override)

	def register_platform(self, adapter: PlatformAdapter, *, override: bool = False) -> PlatformAdapter:
		"""Register a source platform so it integrates natively into `/settings`, bindings, and dry-run tests."""
		return register_platform(adapter, override=override)

	async def ensure_source(
		self,
		platform: str,
		full_name: str,
		*,
		webhook_id: str = "extension",
		default_secret: str = "",
	) -> Repository:
		"""Idempotently register a source entry in Repositorio's shared repositories/bindings table."""
		plat = platform.strip().lower()
		existing = await self.db.get_repository(full_name, platform=plat)
		if existing is not None:
			return existing
		secret = default_secret or ""
		repo_id = await self.db.add_repository(plat, full_name, webhook_id=webhook_id, webhook_secret=secret)
		repo = await self.db.get_repository_by_id(repo_id)
		if repo is None:
			raise RuntimeError(f"Failed to load source {plat}:{full_name}")
		return repo

	async def touch_source_webhook(self, repo_id: int) -> None:
		await self.db.touch_repository_webhook(repo_id)

	async def dispatch(self, event: BaseEvent) -> list[SentNotification]:
		"""Dispatch an event to all matching bindings configured in Repositorio."""
		return await self.dispatcher.dispatch(event)

	def register_locales(self, locales_dir: Path | str) -> None:
		"""Register a directory containing `*.toml` locale files merged into `repositorio.i18n`."""
		register_locale_dir(Path(locales_dir))

	def register_icons(self, icons_dir: Path | str) -> None:
		"""Register a directory containing `*.svg` icons usable inside card pills."""
		register_icons_dir(Path(icons_dir))

	def register_icon_xml(self, icon_name: str, svg_xml: str) -> bool:
		"""Register an SVG icon straight from raw XML (e.g. fetched from a platform API)."""
		return register_svg_icon_xml(icon_name, svg_xml)

	async def resolve_language(
		self,
		chat_id: int | None = None,
		*,
		thread_id: int | None = None,
		fallback: str | None = None,
	) -> str:
		"""Resolve notification language from Repositorio chat bindings, global setting, or default."""
		if chat_id is not None and hasattr(self.db, "get_subscriptions_for_chat"):
			try:
				pairs = await self.db.get_subscriptions_for_chat(int(chat_id))
				norm_thread = int(thread_id or 0)
				chosen = None
				if norm_thread:
					chosen = next((sub for _repo, sub in pairs if sub.thread_id == norm_thread and sub.lang), None)
				if chosen is None:
					chosen = next((sub for _repo, sub in pairs if sub.lang), None)
				if chosen is not None and is_valid_language(chosen.lang):
					return chosen.lang.lower()
			except Exception:
				log.debug("Failed to resolve chat language for %s", chat_id, exc_info=True)

		if hasattr(self.db, "get_setting"):
			try:
				global_lang = await self.db.get_setting("language")
				if global_lang and is_valid_language(global_lang):
					return global_lang.lower()
			except Exception:
				log.debug("Failed to read global language setting", exc_info=True)

		fb = (fallback or DEFAULT_LANGUAGE).strip().lower()
		return fb if is_valid_language(fb) else DEFAULT_LANGUAGE

	def override_renderer(
		self,
		target: str | type[Any],
		renderer_cls: type[CardRenderer],
	) -> EventSpec:
		return self.events.override_renderer(target, renderer_cls)

	def register_router(self, router: Router) -> None:
		self._runtime.routers.append(router)

	def mount_routers(self, dp: Dispatcher) -> None:
		for router in self._runtime.routers:
			dp.include_router(router)
		self._runtime.routers.clear()

	def register_route(
		self,
		method: str,
		path: str,
		handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
		*,
		raw_path: bool = False,
	) -> str:
		norm_method = method.strip().upper()
		norm_path = path if path.startswith("/") else f"/{path}"
		if not raw_path and self.scope != "core":
			prefix = f"/ext/{self.scope}"
			norm_path = f"{prefix}{'' if norm_path == '/' else norm_path}"
		key = (norm_method, norm_path)
		if key in self._runtime.routes:
			raise ValueError(f"Route {norm_method} {norm_path} is already registered")
		self.app.router.add_route(norm_method, norm_path, handler)
		self._runtime.routes.add(key)
		return norm_path

	def seen_delivery(self, delivery_id: str) -> bool:
		if not delivery_id:
			return False
		return self.dedup.seen_or_add(f"{self.scope}:{delivery_id}")

	def db_path(self, filename: str | None = None) -> Path:
		self.data_dir.mkdir(parents=True, exist_ok=True)
		return self.data_dir / (filename or f"{self.scope}.db")

	async def send(
		self,
		event: BaseEvent,
		targets: DeliveryTarget | Subscription | Iterable[DeliveryTarget | Subscription],
		*,
		tail_seed: int | None = None,
	) -> list[SentNotification]:
		return await self.dispatcher.send(event, targets, tail_seed=tail_seed)

	async def send_detailed(
		self,
		event: BaseEvent,
		targets: DeliveryTarget | Subscription | Iterable[DeliveryTarget | Subscription],
		*,
		tail_seed: int | None = None,
	) -> tuple[list[SentNotification], list[str]]:
		return await self.dispatcher.send_detailed(event, targets, tail_seed=tail_seed)

	async def render_card(self, event: BaseEvent, **kwargs: Any) -> bytes:
		return await self.dispatcher.render_card(event, **kwargs)

	def on_startup(self, hook: LifecycleHook) -> None:
		self._runtime.startup_hooks.append((self.scope, hook))

	def on_shutdown(self, hook: LifecycleHook) -> None:
		self._runtime.shutdown_hooks.append((self.scope, hook))

	async def run_startup_hooks(self) -> None:
		for scope, hook in list(self._runtime.startup_hooks):
			try:
				await hook()
			except Exception:
				log.exception("Startup hook failed for %s", scope)

	async def run_shutdown_hooks(self) -> None:
		for scope, hook in reversed(self._runtime.shutdown_hooks):
			try:
				await hook()
			except Exception:
				log.exception("Shutdown hook failed for %s", scope)

	def is_owner(self, user_id: int | None) -> bool:
		return user_id is not None and user_id in self.owner_ids

	def env(self, key: str, default: str = "") -> str:
		val = getenv(key)
		return default if val is None else val.strip()


def _parse_manifest(manifest_path: Path) -> ExtensionManifest:
	with manifest_path.open("rb") as fh:
		data = tomllib.load(fh)
	name = str(data.get("name") or manifest_path.parent.name).strip()
	entry = str(data.get("entry") or "").strip()
	if not name:
		raise ValueError(f"Missing 'name' in {manifest_path}")
	if not entry or ":" not in entry:
		raise ValueError(f"Invalid 'entry' ({entry!r}) in {manifest_path}; expected 'module:callable'")
	return ExtensionManifest(
		name=name,
		entry=entry,
		root_dir=manifest_path.parent.resolve(),
		manifest_path=manifest_path.resolve(),
		enabled=bool(data.get("enabled", True)),
		description=str(data.get("description") or "").strip(),
	)


def discover_extensions(
	roots: Sequence[Path] = EXTENSION_ROOTS,
	*,
	manifest_name: str = EXTENSION_MANIFEST_NAME,
	disabled: frozenset[str] = EXTENSIONS_DISABLED,
	skip_dir: Path = REPO_ROOT,
) -> list[ExtensionManifest]:
	"""Scan configured roots for immediate child folders containing `manifest_name`."""
	skip_resolved = skip_dir.resolve()
	manifests: list[ExtensionManifest] = []
	seen_names: set[str] = set()
	disabled_norm = {d.lower() for d in disabled}

	for root in roots:
		resolved_root = Path(root).resolve()
		if not resolved_root.is_dir():
			log.debug("Extension root does not exist: %s", resolved_root)
			continue
		for child in sorted(resolved_root.iterdir(), key=lambda p: p.name.lower()):
			if not child.is_dir():
				continue
			if child.resolve() == skip_resolved:
				continue
			manifest_path = child / manifest_name
			if not manifest_path.is_file():
				continue
			try:
				manifest = _parse_manifest(manifest_path)
			except Exception:
				log.exception("Failed to parse extension manifest %s", manifest_path)
				continue
			key = manifest.name.lower()
			if not manifest.enabled or key in disabled_norm:
				log.info("Skipping disabled extension %s (%s)", manifest.name, manifest.root_dir)
				continue
			if key in seen_names:
				log.warning("Skipping duplicate extension name %s at %s", manifest.name, manifest.root_dir)
				continue
			seen_names.add(key)
			manifests.append(manifest)

	manifests.sort(key=lambda m: m.name.lower())
	return manifests


def _import_entry(manifest: ExtensionManifest) -> Callable[[AppContext], Any]:
	root_str = str(manifest.root_dir)
	if root_str not in sys.path:
		sys.path.insert(0, root_str)
	module_name, attr_name = manifest.entry.split(":", 1)
	module = importlib.import_module(module_name.strip())
	target = getattr(module, attr_name.strip())
	if not callable(target):
		raise TypeError(f"Extension entry {manifest.entry!r} is not callable")
	return target


async def load_extensions(
	ctx: AppContext,
	manifests: Sequence[ExtensionManifest] | None = None,
) -> list[LoadedExtension]:
	"""Load and initialize discovered extensions with per-extension fault isolation."""
	discovered = list(manifests) if manifests is not None else discover_extensions()
	loaded: list[LoadedExtension] = []
	for manifest in discovered:
		try:
			setup_fn = _import_entry(manifest)
			ext_ctx = ctx.for_extension(manifest.name)
			result = setup_fn(ext_ctx)
			if inspect.isawaitable(result):
				await result
			loaded.append(LoadedExtension(manifest=manifest, setup_fn=setup_fn))
			log.info("Loaded extension %s from %s", manifest.name, manifest.root_dir)
		except Exception:
			log.exception("Failed to load extension %s from %s", manifest.name, manifest.root_dir)
	return loaded

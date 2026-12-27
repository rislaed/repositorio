"""Tests for unified EventRegistry, CardRenderer subclasses, DeliveryTarget, and extension loader."""

from __future__ import annotations
from dataclasses import dataclass
import io
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

from aiohttp import web
from PIL import Image
import pytest

from repositorio.events import (
	BaseEvent,
	CommitInfo,
	NoticeEvent,
	PushEvent,
	RepoEvent,
	UserInfo,
	push_event_from_dict,
	push_event_to_dict,
)
from repositorio.extensions import AppContext, discover_extensions, load_extensions
from repositorio.registry import EventRegistry, EventSpec
from repositorio.renderer import (
	CardContext,
	CardRenderer,
	NoticeCardRenderer,
	render_event,
)
from repositorio.renderer.theme import CARD_WIDTH
from repositorio.server import DeliveryDeduplicator
from repositorio.transports import (
	DeliveryTarget,
	NotificationDispatcher,
	SentNotification,
	build_event_keyboard,
	build_event_og_metadata,
	build_event_text_message,
	get_event_type_name,
)
from repositorio.i18n import get_translator

OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def _assert_png(data: bytes, filename: str | None = None) -> Image.Image:
	assert data.startswith(b"\x89PNG\r\n\x1a\n")
	img = Image.open(io.BytesIO(data))
	assert img.width == CARD_WIDTH
	if filename:
		OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
		(OUTPUT_DIR / filename).write_bytes(data)
	return img


def test_event_inheritance_and_extra_round_trip():
	event = PushEvent(
		"rislaed/repositorio",
		"github",
		"main",
		False,
		"11111111",
		"22222222",
		[CommitInfo("22222222", "feat: base", UserInfo("u", "U", ""))],
		UserInfo("u", "U", ""),
		extra={"badge": "verified", "score": 7},
	)
	assert isinstance(event, RepoEvent)
	assert isinstance(event, BaseEvent)
	assert event.event_type == "push"

	restored = push_event_from_dict(push_event_to_dict(event))
	assert restored.extra == {"badge": "verified", "score": 7}


def test_registry_mro_inheritance_and_non_mutating_subclass_override():
	@dataclass(slots=True)
	class CustomNotice(NoticeEvent):
		event_type: ClassVar[str] = "custom_notice"

	class CustomRenderer(NoticeCardRenderer):
		def accent_color(self, event, tr):
			return (0.1, 0.9, 0.4)

	reg = EventRegistry()
	reg.register(EventSpec(event_type="notice", event_class=NoticeEvent, renderer=NoticeCardRenderer))

	assert reg.get(CustomNotice).renderer is NoticeCardRenderer
	reg.override_renderer(CustomNotice, CustomRenderer)
	assert reg.get(CustomNotice).renderer is CustomRenderer
	assert reg.get(NoticeEvent).renderer is NoticeCardRenderer
	assert reg.get("notice").renderer is NoticeCardRenderer
	assert reg.get("custom_notice").renderer is CustomRenderer


def test_card_renderer_safe_bounds_and_notice_card_modes():
	observed: list[tuple[float, float, float]] = []

	class BoundedRenderer(NoticeCardRenderer):
		def draw_body(self, card: CardContext) -> None:
			observed.append((card.y_top, card.y_bottom, card.y_footer))
			# Deliberately try to draw outside bounds; clipping must keep render valid.
			card.ctx.set_source_rgb(1.0, 0.0, 0.0)
			card.ctx.rectangle(0, card.y_top - 40, card.width, 600)
			card.ctx.fill()
			super().draw_body(card)

	event = NoticeEvent(
		source="example/app",
		header_tag="review",
		header_icon=("feature", (0.95, 0.72, 0.18)),
		title="Generic Notice Card",
		body="Adds **modular hooks**, safer bounds, and `energy_net` optimizations.",
		status=(True, "Checks passed"),
		author=UserInfo("rislaed", "RislaeD", ""),
		action_label="submitted",
		accent_color=(0.95, 0.72, 0.18),
		badges=[("feature", "feature", (0.34, 0.83, 0.39)), "v2.0", "staging"],
		url="https://example.org/notice/1",
		buttons=[("Open", "https://example.org/notice/1")],
	)
	png_auto = render_event(event, {}, lang="ru", min_size_mode="auto")
	_assert_png(png_auto, "notice_auto.png")

	for mode in ("4:1", "3:1", "tail", "2:1", "16:9"):
		png = BoundedRenderer().render(event, {}, lang="ru", min_size_mode=mode)
		_assert_png(png)

	assert observed
	for y_top, y_bottom, y_footer in observed:
		assert y_top <= y_bottom <= y_footer

	tr = get_translator("ru")
	assert get_event_type_name(event) == "notice"
	kb = build_event_keyboard(event, tr)
	assert kb is not None and kb.inline_keyboard[0][0].text == "Open"
	og_site, og_title = build_event_og_metadata(event, tr)
	assert og_site == "example/app"
	assert "Generic Notice" in og_title
	text = build_event_text_message(event, tr)
	assert "Generic Notice Card" in text


@pytest.mark.asyncio
async def test_dispatcher_unified_send_with_delivery_target():
	sent_calls: list[tuple[str, str, int, int]] = []

	class FakeTransport:
		name = "telegram"
		last_error = None

		async def send_photo(self, sub, image_bytes, event, avatars, tr, tail_seed, *, min_size_mode="auto"):
			sent_calls.append((sub.target, sub.delivery_mode, sub.thread_id, len(image_bytes)))
			return SentNotification(
				transport="telegram",
				target=sub.target,
				message_id=42,
				delivery_mode=sub.delivery_mode,
			)

		async def edit_photo(self, receipt, image_bytes, event, tr):
			pass

		async def close(self):
			pass

	class FakeAvatarCache:
		async def get(self, username, url, *, platform="", fallback_url=""):
			return None

	dispatcher = NotificationDispatcher(
		db=SimpleNamespace(),
		avatar_cache=FakeAvatarCache(),
		transports={"telegram": FakeTransport()},
	)
	event = NoticeEvent(
		source="icmods",
		title="Hello unified send",
		body="Works across transports.",
		author=UserInfo("alice", "Alice", ""),
		action_label="created",
	)
	receipts, errors = await dispatcher.send_detailed(
		event,
		[
			DeliveryTarget(target=123, thread_id=5, delivery_mode="photo", lang="ru"),
			DeliveryTarget(target=456, delivery_mode="link_preview", lang="en"),
			DeliveryTarget(target="https://discord.example/hook", transport="discord"),
		],
	)
	assert len(receipts) == 2
	assert len(errors) == 1
	assert "transport unavailable" in errors[0]
	assert sent_calls[0][0] == "123" and sent_calls[0][1] == "photo" and sent_calls[0][2] == 5 and sent_calls[0][3] > 0
	assert sent_calls[1][0] == "456" and sent_calls[1][1] == "link_preview"


@pytest.mark.asyncio
async def test_extension_discovery_isolation_and_context(tmp_path: Path):
	roots_dir = tmp_path / "projects"
	roots_dir.mkdir()

	# Valid extension
	ok_dir = roots_dir / "ext_ok"
	ok_dir.mkdir()
	(ok_dir / "repositorio_extension.toml").write_text(
		'name = "alpha"\nentry = "alpha_ext:setup"\nenabled = true\n',
		encoding="utf-8",
	)
	(ok_dir / "alpha_ext.py").write_text(
		"from aiohttp import web\n"
		"events = []\n"
		"async def setup(ctx):\n"
		"    events.append(('setup', ctx.scope, ctx.seen_delivery('d1'), ctx.seen_delivery('d1')))\n"
		"    async def _hook(req):\n"
		"        return web.json_response({'ok': True})\n"
		"    path = ctx.register_route('POST', '/webhook', _hook)\n"
		"    events.append(('route', path, str(ctx.db_path().name)))\n"
		"    ctx.on_startup(lambda: _mark('start'))\n"
		"    ctx.on_shutdown(lambda: _mark('stop'))\n"
		"async def _mark(label):\n"
		"    events.append((label,))\n",
		encoding="utf-8",
	)

	# Broken extension (must be isolated)
	bad_dir = roots_dir / "ext_bad"
	bad_dir.mkdir()
	(bad_dir / "repositorio_extension.toml").write_text(
		'name = "broken"\nentry = "broken_ext:setup"\nenabled = true\n',
		encoding="utf-8",
	)
	(bad_dir / "broken_ext.py").write_text("def setup(ctx):\n    raise RuntimeError('boom')\n", encoding="utf-8")

	# Disabled extension
	off_dir = roots_dir / "ext_off"
	off_dir.mkdir()
	(off_dir / "repositorio_extension.toml").write_text(
		'name = "disabled_ext"\nentry = "disabled_ext:setup"\nenabled = false\n',
		encoding="utf-8",
	)

	manifests = discover_extensions([roots_dir], skip_dir=tmp_path / "repo")
	assert [m.name for m in manifests] == ["alpha", "broken"]

	app = web.Application()
	ctx = AppContext(
		bot=SimpleNamespace(),
		dispatcher=SimpleNamespace(),
		db=SimpleNamespace(),
		avatar_cache=SimpleNamespace(),
		preview_store=SimpleNamespace(),
		app=app,
		dedup=DeliveryDeduplicator(),
		owner_ids=(999,),
		data_dir=tmp_path / "data",
	)
	loaded = await load_extensions(ctx, manifests)
	assert [item.manifest.name for item in loaded] == ["alpha"]

	import alpha_ext
	assert ("setup", "alpha", False, True) in alpha_ext.events
	assert ("route", "/webhook", "alpha.db") in alpha_ext.events
	assert ctx.is_owner(999) is True
	assert ctx.is_owner(1) is False

	await ctx.run_startup_hooks()
	await ctx.run_shutdown_hooks()
	assert ("start",) in alpha_ext.events
	assert ("stop",) in alpha_ext.events


@pytest.mark.asyncio
async def test_icmods_moderation_sibling_extension_smoke(tmp_path: Path):
	sibling_root = Path(__file__).resolve().parents[2]
	if not (sibling_root / "icmods-moderation-bot" / "repositorio_extension.toml").is_file():
		pytest.skip("icmods-moderation-bot sibling directory not present")

	manifests = discover_extensions([sibling_root])
	icmods = [m for m in manifests if m.name == "icmods_moderation"]
	assert len(icmods) == 1

	class FakeDB:
		async def get_subscriptions_for_chat(self, chat_id: int):
			if chat_id == 777:
				return [(None, SimpleNamespace(thread_id=0, lang="ru"))]
			return []

		async def get_setting(self, key: str, default=None):
			return "en" if key == "language" else default

	app = web.Application()
	ctx = AppContext(
		bot=SimpleNamespace(),
		dispatcher=SimpleNamespace(),
		db=FakeDB(),
		avatar_cache=SimpleNamespace(),
		preview_store=SimpleNamespace(),
		app=app,
		dedup=DeliveryDeduplicator(),
		owner_ids=(42,),
		data_dir=tmp_path / "ext_data",
	)
	loaded = await load_extensions(ctx, icmods)
	assert len(loaded) == 1

	assert await ctx.resolve_language(777) == "ru"
	assert await ctx.resolve_language(888) == "en"

	from moderation_bot.extension import build_moderation_event
	from moderation_bot.resolver import ICModsApiResolver
	from repositorio.commands.filters_ui import (
		build_binding_detail_view,
		build_binding_events_view,
		build_binding_options_view,
		compute_toggled_events,
	)
	from repositorio.commands.repo_browser import build_manual_webhook_instructions
	from repositorio.database import Database
	from repositorio.platforms import get_platform_events, repo_web_url
	from repositorio.transports import build_dry_run_event

	# Verify startup registers icmods/moderation as a real Repositorio source in SQLite
	real_db = Database(str(tmp_path / "repositorio.db"))
	await real_db.initialize()
	try:
		ctx_real = AppContext(
			bot=SimpleNamespace(),
			dispatcher=SimpleNamespace(),
			db=real_db,
			avatar_cache=SimpleNamespace(),
			preview_store=SimpleNamespace(),
			app=web.Application(),
			dedup=DeliveryDeduplicator(),
			owner_ids=(42,),
			data_dir=tmp_path / "ext_data_real",
		)
		loaded_real = await load_extensions(ctx_real, icmods)
		assert len(loaded_real) == 1
		await ctx_real.run_startup_hooks()

		repo = await real_db.get_repository("inner-core.org/moderation", platform="icmods")
		assert repo is not None and repo.webhook_id == "extension"
		assert repo_web_url("icmods", repo.full_name) == "https://inner-core.org/moderation"
		assert get_platform_events("icmods") == ("project_review", "report_created", "automod_rejected")

		from repositorio.commands import settings as settings_cmd, repos as repos_cmd
		from repositorio.platforms import get_platform
		assert get_platform("icmods").supports_delete is False
		old_sdb, old_rdb = settings_cmd._db, repos_cmd._db
		settings_cmd.set_database(real_db)
		repos_cmd.set_database(real_db)
		try:
			_, repo_kb = await settings_cmd.build_repo_detail_view(real_db, repo, get_translator("ru"))
			repo_cbs = [b.callback_data for row in repo_kb.inline_keyboard for b in row]
			assert not any((cb or "").startswith("cfg:repodelask:") for cb in repo_cbs)

			alerts: list[str] = []
			class _FakeCb:
				data = f"cfg:repodel:{repo.id}"
				from_user = SimpleNamespace(id=42, language_code="ru")
				message = SimpleNamespace(chat=SimpleNamespace(id=10))
				async def answer(self, text="", show_alert=False):
					alerts.append(text)
			await settings_cmd.cb_settings_navigation(_FakeCb())
			assert alerts and await real_db.get_repository_by_id(repo.id) is not None

			replies: list[str] = []
			class _FakeMsg:
				text = "/remove icmods inner-core.org/moderation"
				from_user = SimpleNamespace(id=42, language_code="ru")
				async def answer(self, text, **_kwargs):
					replies.append(text)
			await repos_cmd.cmd_remove(_FakeMsg())
			assert replies and await real_db.get_repository_by_id(repo.id) is not None
		finally:
			settings_cmd.set_database(old_sdb)
			repos_cmd.set_database(old_rdb)

		sub_id = await real_db.add_subscription(
			repo.id, "777001", events='["report_created","automod_rejected"]', transport="telegram", lang="ru",
		)
		loaded_pair = await real_db.get_subscription_by_id(sub_id)
		assert loaded_pair is not None
		repo, sub = loaded_pair

		tr_ru = get_translator("ru")
		tr_en = get_translator("en")

		detail_txt, detail_kb = build_binding_detail_view(repo, sub, tr_ru)
		detail_labels = [b.text for row in detail_kb.inline_keyboard for b in row]
		assert "Branches" not in detail_txt and "Users" not in detail_txt and "Paths" not in detail_txt
		assert not any("Ветки" in lbl or "Пользователи" in lbl or "Пути" in lbl for lbl in detail_labels)
		assert any("События" in lbl for lbl in detail_labels)
		assert any("Настройки" in lbl for lbl in detail_labels)

		_, ev_kb = build_binding_events_view(repo, sub, tr_ru)
		ev_labels = [b.text for row in ev_kb.inline_keyboard for b in row]
		assert any("На проверку" in lbl for lbl in ev_labels)
		assert any("Жалобы" in lbl for lbl in ev_labels)
		assert any("Зорикс отклонил" in lbl for lbl in ev_labels)
		toggled_ev, toggled_err = compute_toggled_events(
			sub.events, "project_review", valid_events=get_platform_events("icmods"),
		)
		assert toggled_err == "" and toggled_ev is not None and "project_review" in toggled_ev

		_, opt_kb = build_binding_options_view(repo, sub, tr_ru)
		opt_labels = [b.text for row in opt_kb.inline_keyboard for b in row]
		assert not any("Дифф" in lbl for lbl in opt_labels)
		assert any("Язык" in lbl for lbl in opt_labels)

		hook_text = build_manual_webhook_instructions(repo, tr_ru)
		assert "/icmods/hook" in hook_text

		dry_event = build_dry_run_event(repo.full_name, repo.platform, sub=sub)
		assert get_event_type_name(dry_event) == "report_created"

		# Dispatch filtering works natively through Repositorio NotificationDispatcher
		delivered_events: list[str] = []

		class FakeTg:
			name = "telegram"
			last_error = None

			async def send_photo(self, s, img_bytes, ev, avs, tr, seed, *, min_size_mode="auto"):
				delivered_events.append(get_event_type_name(ev))
				return SentNotification(transport="telegram", target=s.target, message_id=1)

			async def edit_photo(self, *_args):
				pass

			async def close(self):
				pass

		class FakeAvatars:
			async def get(self, *_args, **_kwargs):
				return None

		# Verify ICModsApiResolver resolves project/version/user, avatars, and real site category SVGs
		from moderation_bot.extension import sync_category_icons
		from repositorio.transports import collect_avatar_info

		_TECH_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="22" y1="12" x2="2" y2="12"/><path d="M5.45 5.11L2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/><line x1="6" y1="16" x2="6.01" y2="16"/><line x1="10" y1="16" x2="10.01" y2="16"/></svg>'
		_MOBS_SVG = '<svg xml:space="preserve" fill-rule="evenodd" stroke-linejoin="round" stroke-miterlimit="1.5" clip-rule="evenodd" viewBox="0 0 24 24"><path fill="none" d="M0 0h24v24H0z"/><path fill="none" stroke="currentColor" stroke-width="2" d="M3 3h18v18H3z"/><path fill="currentColor" d="M6 6h4v4H6zm8 0h4v4h-4zm-4 4h4v2h2v6h-2v-2h-4v2H8v-6h2v-2Z"/></svg>'
		_KITCHEN_SVG = '<svg viewBox="0 0 24 24" xml:space="preserve"><g fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m19.9 14-1.4 4.9c-.3 1-1.1 1.7-2.1 1.7H7.6c-.9 0-1.8-.7-2.1-1.7L4.1 14h15.8zM12 10V4.5M12 4.5c0-1.2.9-2.1 2.1-2.1M14.1 2.4c1.2 0 2.1.9 2.1 2.1M22.2 12c0 .6-.2 1.1-.6 1.4-.4.4-.9.6-1.4.6H3.8c-1.1 0-2-.9-2-2 0-.6.2-1.1.6-1.4.4-.4.9-.6 1.4-.6h16.4c1.1 0 2 .9 2 2z"/></g><path fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" d="M16.2 7.2h0"/></svg>'

		class FakeResp:
			def __init__(self, status: int, data):
				self.status = status
				self._data = data

			async def json(self):
				return self._data

			async def __aenter__(self):
				return self

			async def __aexit__(self, *_args):
				return False

		class FakeSession:
			closed = False

			def get(self, url: str):
				if url.endswith("/tag/category"):
					return FakeResp(200, [
						{"name": "technology", "icon": _TECH_SVG},
						{"name": "mobs", "icon": _MOBS_SVG},
						{"name": "kitchen-sink", "icon": _KITCHEN_SVG},
					])
				if url.endswith("/user/RislaeD"):
					return FakeResp(200, {"username": "RislaeD", "avatar_url": "https://cdn.inner-core.org/u/ris.png"})
				if url.endswith("/user/bad_u42"):
					return FakeResp(200, {"username": "BadUser", "avatar_url": "https://cdn.inner-core.org/u/bad.png"})
				if url.endswith("/project/LlRot0sm"):
					return FakeResp(200, {
						"title": "Industrial Core",
						"slug": "industrial-core",
						"project_type": "mod",
						"icon_url": "https://cdn.inner-core.org/p/ic.png",
					})
				if url.endswith("/project/LlRot0sm/members"):
					return FakeResp(200, [{"role": "Owner", "user": {"username": "Zheka"}}])
				if url.endswith("/version/ver99"):
					return FakeResp(200, {"name": "1.2.3", "project_id": "LlRot0sm"})
				return FakeResp(404, {})

		resolver = ICModsApiResolver(session=FakeSession())
		assert await sync_category_icons(ctx_real, resolver) == 3

		disp = NotificationDispatcher(real_db, FakeAvatars(), {"telegram": FakeTg()})
		review = build_moderation_event(
			"project_review",
			{
				"project": {
					"id": "LlRot0sm",
					"title": "Energy Core",
					"summary": "High-voltage power storage and cables.",
					"type": "Mod",
					"author": {"name": "RislaeD", "icon_url": "https://cdn.inner-core.org/avatars/rislaed.png"},
					"categories": ["Technology", "Mobs", "Kitchen sink"],
					"versions": ["1.16.201"],
					"url": "https://inner-core.org/mod/energy-core",
					"moderation_url": "https://inner-core.org/mod/energy-core/moderation",
				},
				"note": "Submitted for review by RislaeD",
			},
		)
		assert get_event_type_name(review) == "project_review"
		assert review.author is not None and review.author.avatar_url.endswith("rislaed.png")
		review_ru = review.to_notice(tr_ru)
		review_en = review.to_notice(tr_en)
		assert review_ru.header_extra_tags == [("мод", "mod", (1.0, 1.0, 1.0))]
		assert ("технологии", "icmods_cat_technology", (1.0, 1.0, 1.0)) in review_ru.badges
		assert ("мобы", "icmods_cat_mobs", (1.0, 1.0, 1.0)) in review_ru.badges
		assert ("technology", "icmods_cat_technology", (1.0, 1.0, 1.0)) in review_en.badges
		assert not any("core engine" in str(b).lower() for b in review_ru.badges)
		assert ("1.16.201", "version", (1.0, 1.0, 1.0)) in review_ru.badges
		assert not review_ru.meta_lines
		assert review_ru.note == ""
		teammate_review = build_moderation_event(
			"project_review",
			{
				"project": {"id": "LlRot0sm", "title": "Energy Core", "type": "Mod", "author": {"name": "RislaeD"}},
				"note": "Submitted for review by Zheka",
			},
		)
		assert "Zheka" in teammate_review.to_notice(tr_ru).note
		_assert_png(render_event(review, {}, lang="ru"), "icmods_review.png")

		# Filtered out because binding only listens to report_created & automod_rejected
		rec_review, filt_review, errs_review = await disp.dispatch_detailed(review)
		assert len(rec_review) == 0 and filt_review == 1 and not errs_review

		report_payload = {
			"report": {
				"id": "rep1",
				"report_type": "inappropriate",
				"item_type": "project",
				"item_id": "LlRot0sm",
				"body": "не выпускает _апдейты_ падла :<",
				"reporter": "RislaeD",
				"reporter_url": "https://inner-core.org/user/RislaeD",
				"url": "https://inner-core.org/moderation/report/rep1",
			}
		}
		resolved = await resolver.resolve_report_details(report_payload["report"], "https://inner-core.org")
		report = build_moderation_event("report_created", report_payload, resolved_report=resolved)
		avatars_map = collect_avatar_info(report)
		assert avatars_map["rislaed"][0].endswith("ris.png")
		assert avatars_map["icmods:project:LlRot0sm"][0].endswith("ic.png")
		report_ru = report.to_notice(tr_ru)
		report_en = report.to_notice(tr_en)
		assert report_ru.header_tag == "неприемлемый контент"
		assert report_en.header_tag == "inappropriate content"
		assert report_ru.title == "" and not report_ru.badges and not report_ru.meta_lines
		assert report_ru.target is not None
		assert report_ru.target.label == "Industrial Core"
		assert report_ru.target.ref == "LlRot0sm"
		assert report_ru.target.sublabel == "мод, Zheka"
		assert report_en.target is not None and report_en.target.sublabel == "mod, Zheka"
		assert report_ru.target.icon_color == (1.0, 1.0, 1.0)
		assert "Industrial Core" in build_event_text_message(report, tr_ru)
		assert "Industrial Core" in build_event_og_metadata(report, tr_ru)[1]

		# Pill heights must be strictly identical across Latin/Cyrillic/digits (font-metric height)
		import cairo
		from repositorio.renderer.components import measure_branch_pill, measure_icon_pill
		tmp_ctx = cairo.Context(cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1))
		_, h_branch, _ = measure_branch_pill(tmp_ctx, "main")
		_, h_en, _ = measure_icon_pill(tmp_ctx, "mod")
		_, h_ru, _ = measure_icon_pill(tmp_ctx, "мод")
		_, h_ver, _ = measure_icon_pill(tmp_ctx, "1.16.201", has_icon=False)
		assert h_en == h_ru == h_ver == h_branch
		report_kb_ru = build_event_keyboard(report, tr_ru)
		assert report_kb_ru is not None and len(report_kb_ru.inline_keyboard[0]) == 2
		_assert_png(render_event(report, {}, lang="ru"), "icmods_report.png")
		_assert_png(render_event(report, {}, lang="en"), "icmods_report_en.png")

		# Version report target card
		ver_payload = {
			"report": {
				"id": "rep2",
				"report_type": "malicious",
				"item_type": "version",
				"item_id": "ver99",
				"body": "подозрительный код в `init.js`",
				"reporter": "RislaeD",
				"url": "https://inner-core.org/moderation/report/rep2",
			}
		}
		ver_resolved = await resolver.resolve_report_details(ver_payload["report"], "https://inner-core.org")
		ver_report = build_moderation_event("report_created", ver_payload, resolved_report=ver_resolved)
		ver_ru = ver_report.to_notice(tr_ru)
		assert ver_ru.target is not None and ver_ru.target.label == "1.2.3"
		assert ver_ru.target.sublabel == "версия, Industrial Core, Zheka"
		_assert_png(render_event(ver_report, {}, lang="ru"), "icmods_report_version.png")

		# User report target card
		usr_payload = {
			"report": {
				"id": "rep3",
				"report_type": "spam",
				"item_type": "user",
				"item_id": "bad_u42",
				"body": "рекламирует читы в описании",
				"reporter": "RislaeD",
				"url": "https://inner-core.org/moderation/report/rep3",
			}
		}
		usr_resolved = await resolver.resolve_report_details(usr_payload["report"], "https://inner-core.org")
		usr_report = build_moderation_event("report_created", usr_payload, resolved_report=usr_resolved)
		usr_ru = usr_report.to_notice(tr_ru)
		assert usr_ru.target is not None and usr_ru.target.label == "BadUser" and usr_ru.target.avatar_circle is True
		assert collect_avatar_info(usr_report)["icmods:user:bad_u42"][0].endswith("bad.png")
		_assert_png(render_event(usr_report, {}, lang="ru"), "icmods_report_user.png")

		# Delivered because binding matches report_created
		rec_report, filt_report, errs_report = await disp.dispatch_detailed(report)
		assert len(rec_report) == 1 and filt_report == 0 and not errs_report
		assert delivered_events == ["report_created"]

		# All 5 icrinth report_types must resolve cleanly in both EN and RU (lowercase)
		for rtype in ("spam", "copyright", "inappropriate", "malicious", "name-squatting"):
			sample = build_moderation_event("report_created", {"report": {"report_type": rtype, "item_type": "project", "item_id": "X"}})
			ru_tag = sample.to_notice(tr_ru).header_tag
			en_tag = sample.to_notice(tr_en).header_tag
			assert ru_tag != rtype and ru_tag == ru_tag.lower()
			assert not en_tag.startswith("icmods.") and en_tag == en_tag.lower()

		reject = build_moderation_event(
			"automod_rejected",
			{
				"project": {
					"id": "mod99",
					"title": "Broken Mod",
					"type": "Mod",
					"url": "https://inner-core.org/mod/broken-mod",
					"moderation_url": "https://inner-core.org/mod/broken-mod/moderation",
				},
				"note": "AutoMod changed project status from Under review to Rejected",
			},
		)
		reject_ru = reject.to_notice(tr_ru)
		reject_en = reject.to_notice(tr_en)
		assert reject_ru.author is not None and reject_ru.author.display_name == "Зорикс"
		assert reject_en.author is not None and reject_en.author.display_name == "Zorix"
		assert reject_ru.header_extra_tags == [("мод", "mod", (1.0, 1.0, 1.0))]
		assert not reject_ru.badges and reject_ru.note == ""
		assert reject_ru.status is not None and reject_ru.status[0] == "history" and reject_ru.status[2] == "На проверке"
		assert reject_en.status is not None and reject_en.status[0] == "history" and reject_en.status[2] == "Under review"
		_assert_png(render_event(reject, {}, lang="ru"), "icmods_automod.png")

		await ctx_real.run_shutdown_hooks()
	finally:
		await real_db.close()


@pytest.mark.asyncio
async def test_binding_event_pings_ui_persistence_and_delivery(tmp_path: Path):
	from repositorio.commands.filters_ui import (
		build_binding_options_view,
		build_binding_ping_event_view,
		build_binding_pings_view,
	)
	from repositorio.database import Database
	from repositorio.transports import (
		TelegramTransport,
		normalize_ping_handles,
		resolve_subscription_event_pings,
		serialize_event_pings,
	)

	assert normalize_ping_handles("alice, @Bob;  @alice bad! @charlie_1") == ["@alice", "@Bob", "@charlie_1"]
	serialized = serialize_event_pings({"all": ["@Owner"], "report_created": ["@Mod1", "@owner", "@Mod2"], "empty": []})
	assert resolve_subscription_event_pings(serialized, "report_created") == ["@Owner", "@Mod1", "@Mod2"]
	assert resolve_subscription_event_pings(serialized, "project_review") == ["@Owner"]

	db = Database(str(tmp_path / "pings.db"))
	await db.initialize()
	try:
		repo_id = await db.add_repository("github", "acme/demo", webhook_id="1", webhook_secret="sec")
		sub_id = await db.add_subscription(repo_id, "-100123", events="all", transport="telegram", silent_mode="smart", lang="ru")
		assert await db.update_subscription_event_pings_by_id(sub_id, serialized) is True
		pair = await db.get_subscription_by_id(sub_id)
		assert pair is not None
		repo, sub = pair
		assert sub.event_pings == serialized

		tr_ru = get_translator("ru")
		_, opts_kb = build_binding_options_view(repo, sub, tr_ru, prefix="grpcfg")
		opt_labels = [b.text for row in opts_kb.inline_keyboard for b in row]
		assert any("Пинги (3)" in lbl for lbl in opt_labels)

		pings_txt, pings_kb = build_binding_pings_view(repo, sub, tr_ru, prefix="grpcfg")
		assert "@Owner" in pings_txt and "@Mod1" in pings_txt
		for row in pings_kb.inline_keyboard:
			for btn in row:
				assert btn.callback_data is not None and len(btn.callback_data.encode("utf-8")) <= 64

		ev_txt, ev_kb = build_binding_ping_event_view(repo, sub, "report_created", tr_ru, prefix="grpcfg")
		assert "@Mod1" in ev_txt and "@owner" in ev_txt
		assert any("❌ @Mod1" == b.text for row in ev_kb.inline_keyboard for b in row)

		captured: list[dict] = []

		class FakeBot:
			async def send_photo(self, **kwargs):
				captured.append(kwargs)
				return SimpleNamespace(message_id=99)

		tg = TelegramTransport(bot=FakeBot(), db=db)
		ev = NoticeEvent(
			source="github",
			title="Alert",
			body="Something happened",
			author=UserInfo("alice", "Alice", ""),
			action_label="opened",
		)
		sub_notice = await db.get_subscription_by_id(sub_id)
		assert sub_notice is not None
		_, s_obj = sub_notice
		await db.update_subscription_event_pings_by_id(
			sub_id,
			serialize_event_pings({"all": ["@Owner"], "notice": ["@OnCall"]}),
		)
		_, s_obj = await db.get_subscription_by_id(sub_id)
		png = render_event(ev, {}, lang="ru")
		receipt = await tg.send_photo(s_obj, png, ev, {}, tr_ru, tail_seed=1)
		assert receipt is not None
		assert captured
		assert captured[0].get("caption") == "🔔 @Owner @OnCall"
		assert not captured[0].get("disable_notification")

		# Regression: group unbind confirmation must import mask_subscription_target
		from repositorio.commands import group as group_cmd
		old_gdb = group_cmd._db
		group_cmd.set_database(db)
		edited: list[tuple[str, object]] = []

		class FakeMsg:
			chat = SimpleNamespace(id=-100123, title="Test Group")
			async def edit_text(self, txt, reply_markup=None):
				edited.append((txt, reply_markup))

		class FakeCallback:
			data = f"grpcfg:delask:{sub_id}"
			from_user = SimpleNamespace(id=42, language_code="ru")
			message = FakeMsg()
			async def answer(self, *_args, **_kwargs):
				pass

		try:
			await group_cmd.cb_group_navigation(FakeCallback())
			assert edited and "acme/demo" in edited[0][0]
		finally:
			group_cmd.set_database(old_gdb)
	finally:
		await db.close()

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
		source="icmods",
		header_tag="review",
		title="Industrial Expansion 2.0",
		body="Adds **modular reactors**, new ores, and `energy_net` optimizations.",
		note="Submitted after automated checks passed.",
		author=UserInfo("rislaed", "RislaeD", ""),
		action_label="на проверку",
		accent_color=(0.95, 0.72, 0.18),
		badges=["Mod", "1.16.201"],
		meta_lines=[("Категории", "Tech, Automation"), ("Версии", "1.16.201")],
		url="https://icmods.mineprogramming.org/mod/1",
		buttons=[("Модерация", "https://icmods.mineprogramming.org/mod/1/review")],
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
	assert kb is not None and kb.inline_keyboard[0][0].text == "Модерация"
	og_site, og_title = build_event_og_metadata(event, tr)
	assert og_site == "icmods"
	assert "Industrial Expansion" in og_title
	text = build_event_text_message(event, tr)
	assert "Industrial Expansion 2.0" in text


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
	assert ("route", "/ext/alpha/webhook", "alpha.db") in alpha_ext.events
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

		repo = await real_db.get_repository("icmods/moderation", platform="icmods")
		assert repo is not None and repo.webhook_id == "extension"
		assert repo_web_url("icmods", repo.full_name) == "https://inner-core.org/moderation"
		assert get_platform_events("icmods") == ("project_review", "report_created", "automod_rejected")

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
		assert "/ext/icmods_moderation/webhook" in hook_text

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
					"categories": ["Technology", "CoreEngine"],
					"versions": ["1.16.201"],
					"url": "https://inner-core.org/mod/energy-core",
					"moderation_url": "https://inner-core.org/mod/energy-core/moderation",
				},
				"note": "Submitted for review by RislaeD",
			},
		)
		assert get_event_type_name(review) == "project_review"
		assert review.author is not None and review.author.avatar_url.endswith("rislaed.png")
		assert "Технологии" in review.to_notice(tr_ru).meta_lines[0][1]
		assert "Technology" in review.to_notice(tr_en).meta_lines[0][1]
		assert "RislaeD" in review.to_notice(tr_ru).note
		_assert_png(render_event(review, {}, lang="ru"), "icmods_review.png")

		# Filtered out because binding only listens to report_created & automod_rejected
		rec_review, filt_review, errs_review = await disp.dispatch_detailed(review)
		assert len(rec_review) == 0 and filt_review == 1 and not errs_review

		# Verify ICModsApiResolver resolves project title, owner, URL, and reporter avatar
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
				if url.endswith("/user/RislaeD"):
					return FakeResp(200, {"username": "RislaeD", "avatar_url": "https://cdn.inner-core.org/u/ris.png"})
				if url.endswith("/project/LlRot0sm"):
					return FakeResp(200, {"title": "Industrial Core", "slug": "industrial-core", "project_type": "mod"})
				if url.endswith("/project/LlRot0sm/members"):
					return FakeResp(200, [{"role": "Owner", "user": {"username": "Zheka"}}])
				return FakeResp(404, {})

		resolver = ICModsApiResolver(session=FakeSession())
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
		assert report.author is not None and report.author.avatar_url.endswith("ris.png")
		assert report.to_notice(tr_ru).header_tag == "Неприемлемый контент"
		assert report.to_notice(tr_en).header_tag == "Inappropriate content"
		assert report.to_notice(tr_ru).title == "Industrial Core"
		assert ("Автор", "Zheka") in report.to_notice(tr_ru).meta_lines
		assert ("Author", "Zheka") in report.to_notice(tr_en).meta_lines
		report_kb_ru = build_event_keyboard(report, tr_ru)
		assert report_kb_ru is not None and len(report_kb_ru.inline_keyboard[0]) == 2
		_assert_png(render_event(report, {}, lang="ru"), "icmods_report.png")
		_assert_png(render_event(report, {}, lang="en"), "icmods_report_en.png")

		# Delivered because binding matches report_created
		rec_report, filt_report, errs_report = await disp.dispatch_detailed(report)
		assert len(rec_report) == 1 and filt_report == 0 and not errs_report
		assert delivered_events == ["report_created"]

		# All 5 icrinth report_types must translate cleanly in both EN and RU
		for rtype in ("spam", "copyright", "inappropriate", "malicious", "name-squatting"):
			sample = build_moderation_event("report_created", {"report": {"report_type": rtype, "item_type": "project", "item_id": "X"}})
			assert sample.to_notice(tr_ru).header_tag != rtype
			assert sample.to_notice(tr_en).header_tag != rtype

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
		assert "На проверке" in reject_ru.note and "AutoMod" not in reject_ru.note
		assert "Zorix" in reject_en.note and "Under review" in reject_en.note
		_assert_png(render_event(reject, {}, lang="ru"), "icmods_automod.png")

		await ctx_real.run_shutdown_hooks()
	finally:
		await real_db.close()

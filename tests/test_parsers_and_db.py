"""Unit tests for GitHub/GitLab webhook parsing, verification, deduplication, DB, and restrictions."""

from __future__ import annotations
import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from aiogram.enums import ChatType

from repositorio.consts import FONTS_DIR, ICONS_DIR
from repositorio.database import Database
from repositorio.events import (
	CIStatusEvent,
	CommentEvent,
	FileDiff,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
)
from repositorio.github.events import parse_github_event
from repositorio.github.hooks import verify_github_signature
from repositorio.gitlab.events import parse_gitlab_event
from repositorio.gitlab.hooks import verify_gitlab_token
from repositorio.i18n import available_locales, get_translator, is_valid_language
from repositorio.platforms import PLATFORMS, get_platform
from repositorio.renderer.components import _build_stat_parts, resolve_branch_pill
from repositorio.renderer.diff import parse_hunk_preview, select_commit_diff_layout
from repositorio.server import DeliveryDeduplicator, create_webhook_app
from repositorio.transports import (
	DIFF_TOGGLE_CALLBACK_DATA,
	DiscordTransport,
	NotificationDispatcher,
	SentNotification,
	SingleDiffController,
	TelegramTransport,
	build_event_keyboard,
	build_event_url,
	is_valid_discord_webhook_url,
	mask_subscription_target,
	parse_discord_webhook_url,
)
from repositorio.utils.avatars import AvatarCache
from repositorio.utils.restrictions import OwnerOnly


# ---------------------------------------------------------------------------
# GitHub parsing & signature
# ---------------------------------------------------------------------------

def test_github_signature_verification():
	body = b'{"hello":"world"}'
	secret = "super-secret"
	sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

	assert verify_github_signature(body, sig, secret) is True
	assert verify_github_signature(body, "sha256=wrong", secret) is False
	assert verify_github_signature(body, "", secret) is False
	assert verify_github_signature(body, "", "") is True


def test_parse_github_push_and_force_push():
	payload = {
		"ref": "refs/heads/feature/test",
		"forced": True,
		"before": "0000111122223333",
		"after": "4444555566667777",
		"repository": {"full_name": "rislaed/repositorio"},
		"sender": {"login": "rislaed", "avatar_url": "https://example.com/a.png"},
		"commits": [
			{
				"id": "4444555566667777",
				"message": "Fix renderer\n\nLong body ignored",
				"author": {"name": "RislaeD", "username": "rislaed"},
				"added": ["a.py"],
				"modified": ["b.py", "c.py"],
				"removed": [],
			}
		],
	}
	event = parse_github_event("push", payload)
	assert isinstance(event, PushEvent)
	assert event.branch == "feature/test"
	assert event.forced is True
	assert len(event.commits) == 1
	assert event.commits[0].message == "Fix renderer"
	assert event.commits[0].description == "Long body ignored"
	assert event.commits[0].files_changed == 3


def test_parse_github_pr_opened_merged_closed():
	base = {
		"repository": {"full_name": "rislaed/repositorio"},
		"pull_request": {
			"number": 7,
			"title": "PR title",
			"head": {"ref": "feat"},
			"base": {"ref": "main"},
			"user": {"login": "alice", "avatar_url": ""},
			"additions": 10,
			"deletions": 2,
			"changed_files": 3,
			"commits": 1,
			"mergeable": True,
			"merged": False,
		},
	}

	opened = parse_github_event("pull_request", {**base, "action": "opened"})
	assert isinstance(opened, PullRequestEvent)
	assert opened.action == "opened"
	assert opened.mergeable is True

	closed = parse_github_event("pull_request", {**base, "action": "closed"})
	assert isinstance(closed, PullRequestEvent)
	assert closed.action == "closed"

	merged_payload = {
		**base,
		"action": "closed",
		"pull_request": {
			**base["pull_request"],
			"merged": True,
			"merged_by": {"login": "rislaed", "avatar_url": ""},
		},
	}
	merged = parse_github_event("pull_request", merged_payload)
	assert isinstance(merged, PullRequestEvent)
	assert merged.action == "merged"
	assert merged.merged_by is not None
	assert merged.merged_by.username == "rislaed"


def test_parse_github_comments_release_ci():
	pr_comment = parse_github_event("pull_request_review_comment", {
		"action": "created",
		"repository": {"full_name": "rislaed/repositorio"},
		"pull_request": {"number": 15, "head": {"ref": "fix/bug"}},
		"comment": {"body": "Looks good", "user": {"login": "bob", "avatar_url": ""}},
	})
	assert isinstance(pr_comment, CommentEvent)
	assert pr_comment.context_type == "pull_request"
	assert pr_comment.context_branch == "fix/bug"

	release = parse_github_event("release", {
		"action": "published",
		"repository": {"full_name": "rislaed/repositorio"},
		"release": {
			"tag_name": "v2.0",
			"name": "V2",
			"body": "Notes",
			"target_commitish": "main",
			"author": {"login": "rislaed"},
		},
	})
	assert isinstance(release, ReleaseEvent)
	assert release.tag == "v2.0"
	assert release.branch == "main"
	assert release.commit_sha == ""

	release_sha = parse_github_event("release", {
		"action": "published",
		"repository": {"full_name": "rislaed/repositorio"},
		"release": {
			"tag_name": "v2.0.1",
			"target_commitish": "deadbeef" * 5,
			"author": {"login": "rislaed"},
		},
	})
	assert isinstance(release_sha, ReleaseEvent)
	assert release_sha.commit_sha == "deadbeef" * 5
	assert release_sha.branch == ""

	ci = parse_github_event("workflow_run", {
		"action": "completed",
		"repository": {"full_name": "rislaed/repositorio"},
		"workflow_run": {
			"name": "CI",
			"conclusion": "success",
			"head_sha": "deadbeef1234",
			"head_branch": "main",
			"pull_requests": [],
			"run_duration_seconds": 45,
		},
	})
	assert isinstance(ci, CIStatusEvent)
	assert ci.status == "success"
	assert ci.duration_seconds == 45


# ---------------------------------------------------------------------------
# GitLab parsing & token
# ---------------------------------------------------------------------------

def test_gitlab_token_and_events():
	assert verify_gitlab_token("abc", "abc") is True
	assert verify_gitlab_token("wrong", "abc") is False
	assert verify_gitlab_token("", "") is True

	push = parse_gitlab_event("Push Hook", {
		"ref": "refs/heads/main",
		"before": "0" * 40,
		"after": "abc12345",
		"project": {"path_with_namespace": "group/proj"},
		"user_username": "rislaed",
		"user_name": "RislaeD",
		"user_avatar": "",
		"commits": [
			{"id": "abc12345", "title": "Init", "author": {"name": "RislaeD"}, "added": ["README.md"]},
		],
	})
	assert isinstance(push, PushEvent)
	assert push.platform == "gitlab"
	assert push.repository == "group/proj"

	mr = parse_gitlab_event("Merge Request Hook", {
		"project": {"path_with_namespace": "group/proj"},
		"user": {"username": "alice", "name": "Alice", "avatar_url": ""},
		"object_attributes": {
			"action": "open",
			"iid": 12,
			"title": "Add GitLab",
			"source_branch": "feat/gl",
			"target_branch": "main",
			"merge_status": "can_be_merged",
		},
	})
	assert isinstance(mr, PullRequestEvent)
	assert mr.action == "opened"
	assert mr.mergeable is True

	note = parse_gitlab_event("Note Hook", {
		"project": {"path_with_namespace": "group/proj"},
		"user": {"username": "bob", "name": "Bob", "avatar_url": ""},
		"object_attributes": {"noteable_type": "MergeRequest", "note": "Nice MR!"},
		"merge_request": {"iid": 12, "source_branch": "feat/gl"},
	})
	assert isinstance(note, CommentEvent)
	assert note.context_ref == "12"

	pipeline = parse_gitlab_event("Pipeline Hook", {
		"project": {"path_with_namespace": "group/proj"},
		"object_attributes": {"id": 99, "status": "failed", "ref": "main", "sha": "abc12345", "duration": 80},
	})
	assert isinstance(pipeline, CIStatusEvent)
	assert pipeline.status == "failure"
	assert pipeline.duration_seconds == 80

	gl_release = parse_gitlab_event("Release Hook", {
		"action": "create",
		"tag": "v3.0.0",
		"name": "Third Major",
		"description": "Notes",
		"ref": "refs/heads/main",
		"commit": {"id": "abcdef1234567"},
		"project": {"path_with_namespace": "group/proj", "namespace": "group"},
	})
	assert isinstance(gl_release, ReleaseEvent)
	assert gl_release.commit_sha == "abcdef1234567"
	assert gl_release.branch == "main"


# ---------------------------------------------------------------------------
# Deduplicator, Database & OwnerOnly filter
# ---------------------------------------------------------------------------

def test_delivery_deduplicator():
	dedup = DeliveryDeduplicator(ttl=60, max_size=2)
	assert dedup.seen_or_add("d1") is False
	assert dedup.seen_or_add("d1") is True
	assert dedup.seen_or_add("d2") is False
	assert dedup.seen_or_add("d3") is False


async def test_database_crud_and_case_insensitive_lookup(tmp_path):
	db = Database(str(tmp_path / "test.db"))
	await db.initialize()
	try:
		repo_id = await db.add_repository("github", "RislaeD/Repositorio", "101", "secret123")
		found = await db.get_repository_by_platform("github", "rislaed/repositorio")
		assert found is not None
		assert found.id == repo_id
		assert found.webhook_secret == "secret123"

		await db.add_subscription(repo_id, -10012345)
		await db.update_subscription_branches(repo_id, -10012345, "feature-*")
		await db.update_subscription_events(repo_id, -10012345, json.dumps(["push", "release"]))

		subs = await db.get_subscriptions_for_repo("rislaed/repositorio")
		assert len(subs) == 1
		assert subs[0].branch_filter == "feature-*"
		assert json.loads(subs[0].events) == ["push", "release"]

		removed = await db.remove_repository("rislaed/repositorio")
		assert removed is not None
		assert await db.get_subscriptions_for_repo("rislaed/repositorio") == []

		assert await db.get_language() == "en"
		await db.set_language("ru")
		assert await db.get_language() == "ru"
	finally:
		await db.close()


def test_toml_localization_and_plurals():
	codes = {loc.code for loc in available_locales()}
	assert {"en", "ru"} <= codes
	assert is_valid_language("ru") is True
	assert is_valid_language("unknown") is False

	en = get_translator("en")
	assert en.plural("commit", 1) == "1 commit"
	assert en.plural("commit", 5) == "5 commits"
	assert en.format_duration(154) == "2m 34s"

	ru = get_translator("ru")
	assert ru.plural("commit", 1) == "1 коммит"
	assert ru.plural("commit", 2) == "2 коммита"
	assert ru.plural("commit", 5) == "5 коммитов"
	assert ru.plural("commit", 11) == "11 коммитов"
	assert ru.plural("file", 24) == "24 файла"
	assert ru.format_duration(154) == "2м 34с"
	assert ru.t("cards.pr.no_conflicts") == "Без конфликтов"
	assert en.t("cards.push.force_pushed") == "force pushed"
	assert ru.t("cards.push.pushed") == "запушил"
	assert ru.t("cards.push.force_pushed") == "зафорспушил"
	assert en.t("cards.actions.open_in_browser") == "🌐 Open"
	assert ru.t("cards.actions.open_in_browser") == "🌐 Открыть"
	assert ru.t("cards.comment.commented") == "прокомментировал"
	assert ru.t("cards.release.released") == "выпустил"
	assert en.t("cards.push.summary", commits="12 commits", files="36 files") == "12 commits and 36 files changed"
	assert ru.t("cards.push.summary", commits="12 коммитов", files="36 файлов") == "12 коммитов и 36 файлов"


def test_branch_svg_icons_stat_order_and_bundled_assets():
	assert resolve_branch_pill("archive/old-v7")[::2] == ("archive", "old-v7")
	assert resolve_branch_pill("archive/feature/legacy-ui")[::2] == ("archive", "legacy-ui")
	assert resolve_branch_pill("wip/v8-engine")[::2] == ("wip", "v8-engine")
	assert resolve_branch_pill("feature/124-new-render")[::2] == ("feature", "124-new-render")
	assert resolve_branch_pill("feat/i18n")[::2] == ("feature", "i18n")
	assert resolve_branch_pill("bug/fix-crash")[::2] == ("bug", "fix-crash")
	assert resolve_branch_pill("hotfix/Memory-Leak")[::2] == ("bug", "Memory-Leak")
	assert resolve_branch_pill("old/custom")[::2] == ("branch", "old/custom")
	assert resolve_branch_pill("main")[::2] == ("branch", "main")

	for icon in ("archive", "wip", "feature", "bug", "branch"):
		assert (ICONS_DIR / f"{icon}.svg").is_file()

	font_files = [p.name for p in FONTS_DIR.iterdir() if p.is_file()]
	assert any("Inter" in n for n in font_files)
	assert any("JetBrainsMono" in n for n in font_files)

	parts = _build_stat_parts(additions=142, deletions=38, files=8)
	assert [text for text, _ in parts] == ["8 files", "  +142", " −38"]
	assert [text for text, _ in _build_stat_parts(deletions=12, files=3)] == ["3 files", "  −12"]


async def test_poll_mergeability_and_update_edits_telegram_and_discord(tmp_path):
	from repositorio.events import UserInfo

	event = PullRequestEvent(
		repository="rislaed/repositorio",
		platform="github",
		action="opened",
		number=140,
		title="Auto-update mergeability",
		source_branch="feat/poll",
		target_branch="main",
		author=UserInfo("rislaed", "RislaeD", ""),
		mergeable=None,
	)

	calls = {"fetch": 0, "tg_edited": [], "dc_patched": []}

	async def fake_fetch(platform: str, repo: str, number: int):
		calls["fetch"] += 1
		return None if calls["fetch"] == 1 else True

	class FakeBot:
		async def edit_message_media(self, chat_id: int, message_id: int, media, reply_markup=None):
			calls["tg_edited"].append((chat_id, message_id, media.media.data, reply_markup))

	class FakeDiscordSession:
		def request(self, method: str, url: str, data=None):
			class _Resp:
				status = 200
				headers = {}

				async def json(self):
					return {"id": "999"}

				async def text(self):
					return ""

				async def __aenter__(self):
					return self

				async def __aexit__(self, *args):
					return False

			calls["dc_patched"].append((method, url, list(data._fields)))
			return _Resp()

	db = Database(str(tmp_path / "poll.db"))
	await db.initialize()
	try:
		dispatcher = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={
				"telegram": TelegramTransport(FakeBot()),
				"discord": DiscordTransport(session=FakeDiscordSession()),
			},
		)
		ok = await dispatcher.poll_mergeability_and_update(
			event,
			{},
			"en",
			[
				SentNotification("telegram", "2085149796", 777),
				SentNotification("discord", "https://discord.com/api/webhooks/112233/secretTok?thread_id=55", "888"),
			],
			retry_delays=(0.0, 0.0, 0.0),
			status_fetcher=fake_fetch,
		)
		assert ok is True
		assert event.mergeable is True
		assert calls["fetch"] == 2
		assert len(calls["tg_edited"]) == 1
		assert calls["tg_edited"][0][0] == 2085149796
		assert calls["tg_edited"][0][1] == 777
		assert calls["tg_edited"][0][2].startswith(b"\x89PNG\r\n\x1a\n")
		assert calls["tg_edited"][0][3].inline_keyboard[0][0].url == "https://github.com/rislaed/repositorio/pull/140"

		assert len(calls["dc_patched"]) == 1
		dc_method, dc_url, dc_fields = calls["dc_patched"][0]
		assert dc_method == "PATCH"
		assert dc_url == "https://discord.com/api/webhooks/112233/secretTok/messages/888?thread_id=55"
		assert len(dc_fields) == 2
		assert dc_fields[0][0]["name"] == "payload_json"
		assert dc_fields[0][2] == '{"attachments":[]}'
		assert dc_fields[1][0]["name"] == "file"
		assert dc_fields[1][2].startswith(b"\x89PNG\r\n\x1a\n")
		await dispatcher.close()
	finally:
		await db.close()


def test_event_browser_urls_inline_keyboard_and_diff_slicer():
	from repositorio.events import CommitInfo, UserInfo

	pr = PullRequestEvent(
		repository="rislaed/repositorio",
		platform="github",
		action="opened",
		number=128,
		title="Test",
		source_branch="feat/a",
		target_branch="main",
		author=UserInfo("rislaed", "RislaeD", ""),
	)
	assert build_event_url(pr) == "https://github.com/rislaed/repositorio/pull/128"
	kb_ru = build_event_keyboard(pr, get_translator("ru"))
	assert kb_ru is not None
	assert len(kb_ru.inline_keyboard) == 1
	assert [(b.text, b.url) for b in kb_ru.inline_keyboard[0]] == [
		("PR #128", "https://github.com/rislaed/repositorio/pull/128"),
		("🔀", "https://github.com/rislaed/repositorio/pull/128/files"),
		("🌿", "https://github.com/rislaed/repositorio/tree/feat/a"),
	]

	gl_push = PushEvent(
		repository="zheka2304/innercore-1.16",
		platform="gitlab",
		branch="feature/124-build",
		forced=False,
		before_sha="1202654f4187df5c2b0506c37177522ad7fc93b5",
		after_sha="ac3cc55a94c89b2f92de24f2a4dece770b9edcab",
		sender=UserInfo("zheka2304", "Zheka", ""),
		commits=[
			CommitInfo(
				sha="ac3cc55a94c89b2f92de24f2a4dece770b9edcab",
				message="test",
				author=UserInfo("zheka2304", "Zheka", ""),
				associated_prs=[42],
				files=[FileDiff(path="src/main.py", additions=1, deletions=0)],
			),
		],
	)
	kb_push = build_event_keyboard(gl_push, get_translator("ru"))
	assert kb_push is not None
	assert len(kb_push.inline_keyboard) == 1
	assert [(b.text, b.url, b.callback_data) for b in kb_push.inline_keyboard[0]] == [
		("🔗", "https://gitlab.com/zheka2304/innercore-1.16/-/commit/ac3cc55a94c89b2f92de24f2a4dece770b9edcab", None),
		("🔀", "https://gitlab.com/zheka2304/innercore-1.16/-/compare/1202654f4187df5c2b0506c37177522ad7fc93b5...ac3cc55a94c89b2f92de24f2a4dece770b9edcab", None),
		("🌿", "https://gitlab.com/zheka2304/innercore-1.16/-/tree/feature/124-build", None),
		("#42", "https://gitlab.com/zheka2304/innercore-1.16/-/merge_requests/42", None),
		("💻", None, DIFF_TOGGLE_CALLBACK_DATA),
	]
	kb_push_exp = build_event_keyboard(gl_push, get_translator("ru"), diff_expanded=True)
	assert kb_push_exp is not None
	assert kb_push_exp.inline_keyboard[0][-1].text == "✖️"

	gl_rel = ReleaseEvent(
		repository="group/proj",
		platform="gitlab",
		tag="v1.0.0",
		name="v1.0.0",
		body="",
		author=UserInfo("rislaed", "RislaeD", ""),
		commit_sha="deadbeef",
		branch="main",
	)
	assert build_event_url(gl_rel) == "https://gitlab.com/group/proj/-/releases/v1.0.0"
	kb_rel = build_event_keyboard(gl_rel, get_translator("en"))
	assert kb_rel is not None
	assert len(kb_rel.inline_keyboard) == 1
	assert [b.text for b in kb_rel.inline_keyboard[0]] == ["🚀 v1.0.0", "🔗", "🌿"]

	patch = "\n".join([
		"@@ -1,9 +1,11 @@",
		" line1",
		" line2",
		"-old3",
		"+new3",
		"+new4",
		"+new5",
		"+new6_should_cap",
		" line7",
		"\\ No newline at end of file",
		"@@ -20,2 +22,2 @@",
		"-ignored_second_hunk",
	])
	preview = parse_hunk_preview(patch, max_changes=3, context_lines=1)
	assert preview is not None
	assert [(dl.kind, dl.text) for dl in preview.lines] == [
		("context", "line2"),
		("del", "old3"),
		("add", "new3"),
		("add", "new4"),
	]

	commit = CommitInfo(
		sha="abc1234",
		message="test",
		author=UserInfo("rislaed", "RislaeD", ""),
		files=[
			FileDiff(path="assets/logo.png", status="added", additions=0, deletions=0, patch=""),
			FileDiff(path="src/main.py", status="modified", additions=2, deletions=1, patch=patch),
			FileDiff(path="src/a.py", status="modified", additions=1, deletions=0, patch=""),
			FileDiff(path="src/b.py", status="modified", additions=3, deletions=2, patch=""),
			FileDiff(path="src/c.py", status="modified", additions=1, deletions=1, patch=""),
			FileDiff(path="src/d.py", status="modified", additions=4, deletions=0, patch=""),
		],
	)
	exp, prev, rem = select_commit_diff_layout(commit)
	assert exp is not None and exp.path == "src/main.py"
	assert prev is not None
	assert [f.path for f in rem] == ["assets/logo.png", "src/a.py", "src/b.py"]


async def test_single_diff_controller_toggle_timer_and_premature_collapse():
	import asyncio
	from repositorio.events import CommitInfo, UserInfo
	from repositorio.renderer import render_event

	event = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="feature/136-diff-toggle",
		forced=False,
		before_sha="11111112222222",
		after_sha="abcdef12345678",
		sender=UserInfo("rislaed", "RislaeD", ""),
		commits=[
			CommitInfo(
				sha="abcdef12345678",
				message="feat: toggle diff preview",
				description="- Feature A\n- Feature B",
				author=UserInfo("rislaed", "RislaeD", ""),
				files=[FileDiff(path="app.py", additions=1, deletions=1, patch="@@ -1,2 +1,2 @@\n x = 1\n-y = 2\n+y = 3")],
			),
		],
	)
	collapsed_png = render_event(event, {}, lang="en", show_diff=False)

	edits = []

	class FakeBot:
		async def edit_message_media(self, chat_id: int, message_id: int, media, reply_markup=None):
			edits.append((chat_id, message_id, media.media.data, reply_markup))

	bot = FakeBot()
	ctrl = SingleDiffController(auto_collapse_seconds=0.08)
	ctrl.register(100, 200, event, {}, "en", 42, collapsed_png)

	# 1. Expand then wait for auto-collapse
	assert await ctrl.toggle(bot, 100, 200) is True
	assert len(edits) == 1
	assert edits[0][2] != collapsed_png
	assert edits[0][3].inline_keyboard[0][-1].text == "✖️"

	await asyncio.sleep(0.16)
	assert len(edits) == 2
	assert edits[1][2] == collapsed_png
	assert edits[1][3].inline_keyboard[0][-1].text == "💻"

	# 2. Expand then collapse prematurely -> timer resets, no extra edit after delay
	assert await ctrl.toggle(bot, 100, 200) is True
	assert len(edits) == 3
	assert await ctrl.toggle(bot, 100, 200) is False
	assert len(edits) == 4
	assert edits[3][2] == collapsed_png
	assert edits[3][3].inline_keyboard[0][-1].text == "💻"

	await asyncio.sleep(0.14)
	assert len(edits) == 4
	await ctrl.close()


async def test_owner_only_requires_private_dm_and_owner_id():
	flt = OwnerOnly()

	dm_owner = SimpleNamespace(
		chat=SimpleNamespace(type=ChatType.PRIVATE),
		from_user=SimpleNamespace(id=2085149796),
	)
	group_owner = SimpleNamespace(
		chat=SimpleNamespace(type=ChatType.SUPERGROUP),
		from_user=SimpleNamespace(id=2085149796),
	)
	dm_stranger = SimpleNamespace(
		chat=SimpleNamespace(type=ChatType.PRIVATE),
		from_user=SimpleNamespace(id=999999999),
	)

	cb_dm_owner = SimpleNamespace(
		from_user=SimpleNamespace(id=2085149796),
		message=SimpleNamespace(chat=SimpleNamespace(type=ChatType.PRIVATE)),
	)
	cb_group_owner = SimpleNamespace(
		from_user=SimpleNamespace(id=2085149796),
		message=SimpleNamespace(chat=SimpleNamespace(type=ChatType.GROUP)),
	)

	assert await flt(dm_owner) is True
	assert await flt(group_owner) is False
	assert await flt(dm_stranger) is False
	assert await flt(cb_dm_owner) is True
	assert await flt(cb_group_owner) is False


async def test_avatar_cache_platform_isolation_and_lru():
	import cairo
	from PIL import Image
	import io
	from repositorio.utils.avatars import AvatarCache, _apply_size_param, gravatar_avatar_url

	assert _apply_size_param("https://avatars.githubusercontent.com/u/1") == "https://avatars.githubusercontent.com/u/1?s=64"
	assert _apply_size_param("https://gitlab.com/uploads/-/system/user/avatar/5/a.png") == "https://gitlab.com/uploads/-/system/user/avatar/5/a.png?width=64"
	assert gravatar_avatar_url("  User@Example.COM ") == "https://www.gravatar.com/avatar/b58996c504c5638798eb6b511e6f49af?s=64&d=404"
	assert gravatar_avatar_url("invalid") == ""

	def _png_bytes(color):
		buf = io.BytesIO()
		Image.new("RGBA", (8, 8), color).save(buf, format="PNG")
		return buf.getvalue()

	downloads = []

	async def fake_download(url: str):
		if not url:
			return None
		downloads.append(url)
		if "404" in url:
			return None
		return AvatarCache._pil_to_cairo(_png_bytes((255, 0, 0, 255) if "gh" in url else (0, 255, 0, 255)))

	cache = AvatarCache(max_size=2)
	cache._download = fake_download

	gh_s = await cache.get("alice", "https://example.com/gh-1.png", platform="github")
	gl_s = await cache.get("alice", "https://example.com/gl-1.png", platform="gitlab")
	assert isinstance(gh_s, cairo.ImageSurface)
	assert isinstance(gl_s, cairo.ImageSurface)
	assert gh_s is not gl_s
	assert downloads == ["https://example.com/gh-1.png", "https://example.com/gl-1.png"]

	# Empty fallback URL hits cached entry for same platform+user
	cached_gh = await cache.get("alice", "", platform="github")
	assert cached_gh is gh_s
	assert len(downloads) == 2

	# Changed URL refreshes entry
	gh_new = await cache.get("alice", "https://example.com/gh-2.png", platform="github")
	assert gh_new is not gh_s
	assert len(downloads) == 3

	# Primary failure falls back to Gravatar URL cleanly
	grav_s = await cache.get(
		"carol",
		"https://example.com/missing-404.png",
		platform="gitlab",
		fallback_url="https://www.gravatar.com/avatar/b58996c504c5638798eb6b511e6f49af?s=64",
	)
	assert isinstance(grav_s, cairo.ImageSurface)

	# LRU eviction keeps max_size=2 (evicts least-recently-used github:alice after adding bob -> stays carol+bob)
	await cache.get("bob", "https://example.com/gh-bob.png", platform="github")
	assert len(cache._cache) == 2
	await cache.close()

	gl_push = parse_gitlab_event("Push Hook", {
		"ref": "refs/heads/main",
		"before": "0" * 40,
		"after": "abc12345",
		"project": {"path_with_namespace": "group/proj"},
		"user_username": "rislaed",
		"user_name": "RislaeD",
		"user_avatar": "",
		"commits": [
			{"id": "abc12345", "title": "Init", "author": {"name": "Other Dev", "email": "User@Example.COM"}},
		],
	})
	assert isinstance(gl_push, PushEvent)
	assert gl_push.commits[0].author.fallback_avatar_url == gravatar_avatar_url("user@example.com")



# ---------------------------------------------------------------------------
# Unified platforms, transports, Discord photo-only delivery & DM settings
# ---------------------------------------------------------------------------

async def test_database_legacy_migration_and_unified_bindings(tmp_path):
	import aiosqlite

	db_path = str(tmp_path / "legacy.db")
	async with aiosqlite.connect(db_path) as raw:
		await raw.executescript("""
			CREATE TABLE repositories (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				platform TEXT NOT NULL,
				full_name TEXT NOT NULL UNIQUE COLLATE NOCASE,
				webhook_id TEXT,
				webhook_secret TEXT NOT NULL,
				created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
			);
			CREATE TABLE subscriptions (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				repo_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
				chat_id INTEGER NOT NULL,
				events TEXT NOT NULL DEFAULT 'all',
				branch_filter TEXT NOT NULL DEFAULT '*',
				created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
				UNIQUE(repo_id, chat_id)
			);
			INSERT INTO repositories (id, platform, full_name, webhook_id, webhook_secret)
			VALUES (1, 'github', 'rislaed/repositorio', '42', 'sec');
			INSERT INTO subscriptions (id, repo_id, chat_id, events, branch_filter)
			VALUES (7, 1, -100555666, '["push"]', 'main');
		""")
		await raw.commit()

	db = Database(db_path)
	await db.initialize()
	try:
		subs = await db.get_subscriptions_for_repo("rislaed/repositorio")
		assert len(subs) == 1
		assert subs[0].id == 7
		assert subs[0].transport == "telegram"
		assert subs[0].target == "-100555666"
		assert subs[0].chat_id == -100555666
		assert subs[0].branch_filter == "main"

		dc_id = await db.add_subscription(
			1,
			"https://discord.com/api/webhooks/123456789/secretXYZ",
			events=json.dumps(["push"]),
			transport="discord",
		)
		pair = await db.get_subscription_by_id(dc_id)
		assert pair is not None
		assert pair[1].transport == "discord"
		assert pair[1].chat_id is None

		assert await db.update_subscription_branches_by_id(dc_id, "release/*") is True
		assert await db.update_subscription_events_by_id(dc_id, json.dumps(["push", "release"])) is True
		updated = await db.get_subscription_by_id(dc_id)
		assert updated[1].branch_filter == "release/*"
		assert json.loads(updated[1].events) == ["push", "release"]

		tg_chats = await db.get_subscriptions_for_chat(-100555666)
		assert len(tg_chats) == 1
		assert tg_chats[0][1].id == 7

		assert await db.remove_subscription_by_id(dc_id) is True
		assert await db.get_subscription_by_id(dc_id) is None
	finally:
		await db.close()

	# Also verify intermediate schema (has transport, missing user_filter) auto-migrates
	mid_db_path = str(tmp_path / "mid.db")
	async with aiosqlite.connect(mid_db_path) as raw:
		await raw.executescript("""
			CREATE TABLE repositories (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				platform TEXT NOT NULL,
				full_name TEXT NOT NULL UNIQUE COLLATE NOCASE,
				webhook_id TEXT,
				webhook_secret TEXT NOT NULL
			);
			CREATE TABLE subscriptions (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				repo_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
				transport TEXT NOT NULL DEFAULT 'telegram',
				target TEXT NOT NULL,
				label TEXT NOT NULL DEFAULT '',
				events TEXT NOT NULL DEFAULT 'all',
				branch_filter TEXT NOT NULL DEFAULT '*',
				UNIQUE(repo_id, transport, target)
			);
			INSERT INTO repositories (id, platform, full_name, webhook_id, webhook_secret)
			VALUES (1, 'github', 'rislaed/repositorio', '42', 'sec');
			INSERT INTO subscriptions (id, repo_id, transport, target) VALUES (3, 1, 'telegram', '-1001');
		""")
		await raw.commit()

	mid_db = Database(mid_db_path)
	await mid_db.initialize()
	try:
		subs = await mid_db.get_subscriptions_for_repo("rislaed/repositorio")
		assert len(subs) == 1
		assert subs[0].user_filter == "*"
	finally:
		await mid_db.close()


def test_discord_webhook_validation_and_masking():
	from repositorio.database import Subscription

	assert is_valid_discord_webhook_url("https://discord.com/api/webhooks/123456789/AbCd_12-3") is True
	assert is_valid_discord_webhook_url("https://discordapp.com/api/webhooks/99887766/tok?thread_id=42") is True
	assert is_valid_discord_webhook_url("http://discord.com/api/webhooks/123/tok") is False
	assert is_valid_discord_webhook_url("https://evil.com/api/webhooks/123/tok") is False
	assert is_valid_discord_webhook_url("https://discord.com/api/webhooks/notanumber/tok") is False

	dc_sub = Subscription(
		id=12, repo_id=1, transport="discord",
		target="https://discord.com/api/webhooks/1234569876/SuperSecretTokenValue",
		label="", events='["push"]', branch_filter="*",
	)
	masked = mask_subscription_target(dc_sub)
	assert "SuperSecretTokenValue" not in masked
	assert "...9876" in masked

	tg_sub = Subscription(
		id=13, repo_id=1, transport="telegram",
		target="-100123456", label="", events="all", branch_filter="*",
	)
	assert mask_subscription_target(tg_sub) == "Telegram · -100123456"


async def test_discord_transport_sends_pure_png_no_buttons_no_text():
	from repositorio.database import Subscription
	from repositorio.events import CommitInfo, UserInfo

	requests_seen = []
	attempts = {"n": 0}

	class FakeSession:
		def request(self, method: str, url: str, data=None):
			attempts["n"] += 1
			attempt = attempts["n"]

			class _Resp:
				headers = {}

				@property
				def status(self):
					return 429 if attempt == 1 else 200

				async def json(self):
					return {"retry_after": 0.01} if attempt == 1 else {"id": "777888999"}

				async def text(self):
					return ""

				async def __aenter__(self):
					return self

				async def __aexit__(self, *args):
					return False

			requests_seen.append((method, url, list(data._fields)))
			return _Resp()

	transport = DiscordTransport(session=FakeSession())
	sub = Subscription(
		id=5, repo_id=1, transport="discord",
		target="https://discord.com/api/webhooks/555444333/secretTok?thread_id=99",
		label="", events='["push"]', branch_filter="*",
	)
	ev = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="main",
		forced=False,
		before_sha="1111111",
		after_sha="2222222",
		sender=UserInfo("rislaed", "RislaeD", ""),
		commits=[CommitInfo(sha="2222222", message="feat: image", author=UserInfo("rislaed", "RislaeD", ""))],
	)
	png = b"\x89PNG\r\n\x1a\nfake"
	receipt = await transport.send_photo(sub, png, ev, {}, get_translator("en"), 1)

	assert receipt is not None
	assert receipt.transport == "discord"
	assert receipt.message_id == "777888999"
	assert len(requests_seen) == 2

	method, url, fields = requests_seen[-1]
	assert method == "POST"
	assert url == "https://discord.com/api/webhooks/555444333/secretTok?thread_id=99&wait=true"
	# Pure PNG attachment only: zero text content, embeds, or buttons
	assert len(fields) == 1
	opts, headers, value = fields[0]
	assert opts["name"] == "file"
	assert opts["filename"] == "event.png"
	assert headers["Content-Type"] == "image/png"
	assert value == png


async def test_unified_dispatcher_telegram_and_discord_with_filters(tmp_path, monkeypatch):
	from repositorio.events import CommitInfo, UserInfo
	from repositorio import transports as transports_mod

	db = Database(str(tmp_path / "dispatch.db"))
	await db.initialize()
	try:
		repo_id = await db.add_repository("github", "rislaed/repositorio", "1", "sec")
		await db.add_subscription(repo_id, -100111, events="all", branch_filter="*", transport="telegram")
		await db.add_subscription(
			repo_id,
			"https://discord.com/api/webhooks/111222333/secretTok",
			events=json.dumps(["push"]),
			branch_filter="main",
			transport="discord",
		)

		render_calls = []
		real_render = transports_mod.render_event

		def counting_render(*args, **kwargs):
			render_calls.append(kwargs.get("show_diff", False))
			return real_render(*args, **kwargs)

		monkeypatch.setattr(transports_mod, "render_event", counting_render)

		tg_sent = []
		dc_sent = []

		class FakeBot:
			async def send_photo(self, chat_id: int, photo, reply_markup=None):
				tg_sent.append((chat_id, photo.data, reply_markup))
				return SimpleNamespace(message_id=500 + len(tg_sent))

		class FakeSession:
			def request(self, method: str, url: str, data=None):
				class _Resp:
					status = 200
					headers = {}

					async def json(self):
						return {"id": f"dc-{len(dc_sent)}"}

					async def text(self):
						return ""

					async def __aenter__(self):
						return self

					async def __aexit__(self, *args):
						return False

				dc_sent.append((method, url, list(data._fields)))
				return _Resp()

		diff_ctrl = SingleDiffController()
		dispatcher = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={
				"telegram": TelegramTransport(FakeBot(), diff_controller=diff_ctrl),
				"discord": DiscordTransport(session=FakeSession()),
			},
		)

		# 1. Push to main with single-commit diff -> rendered once, goes to BOTH TG (with keyboard) & DC (photo only)
		push_main = PushEvent(
			repository="rislaed/repositorio",
			platform="github",
			branch="main",
			forced=False,
			before_sha="aaaaaaa",
			after_sha="bbbbbbb",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[
				CommitInfo(
					sha="bbbbbbb",
					message="feat: single",
					author=UserInfo("rislaed", "RislaeD", ""),
					files=[FileDiff(path="a.py", additions=1, deletions=0, patch="@@ -1 +1 @@\n+x")],
				)
			],
		)
		receipts = await dispatcher.dispatch(push_main)
		assert len(receipts) == 2
		assert len(render_calls) == 1
		assert len(tg_sent) == 1 and tg_sent[0][2] is not None
		assert len(dc_sent) == 1 and tg_sent[0][1] == dc_sent[0][2][0][2]
		assert diff_ctrl.get(-100111, 501) is not None

		# 2. Push to feature/x -> Telegram matches '*', Discord blocked by 'main'
		push_feat = PushEvent(
			repository="rislaed/repositorio",
			platform="github",
			branch="feature/x",
			forced=False,
			before_sha="aaaaaaa",
			after_sha="ccccccc",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[CommitInfo(sha="ccccccc", message="feat: branch", author=UserInfo("rislaed", "RislaeD", ""))],
		)
		receipts_feat = await dispatcher.dispatch(push_feat)
		assert [r.transport for r in receipts_feat] == ["telegram"]
		assert len(dc_sent) == 1

		# 3. PR on main -> Telegram matches 'all', Discord blocked by '["push"]'
		pr_main = PullRequestEvent(
			repository="rislaed/repositorio",
			platform="github",
			action="merged",
			number=55,
			title="Merged PR",
			source_branch="feature/x",
			target_branch="main",
			author=UserInfo("rislaed", "RislaeD", ""),
		)
		receipts_pr = await dispatcher.dispatch(pr_main)
		assert [r.transport for r in receipts_pr] == ["telegram"]
		assert len(dc_sent) == 1

		await dispatcher.close()
	finally:
		await db.close()


async def test_webhook_app_and_platform_adapters(tmp_path):
	from aiohttp.test_utils import TestClient, TestServer

	db = Database(str(tmp_path / "hook.db"))
	await db.initialize()
	try:
		secret = "hook-secret-123"
		repo_id = await db.add_repository("github", "rislaed/repositorio", "10", secret)
		await db.add_subscription(repo_id, -100777, transport="telegram")

		sent_events = []

		class FakeBot:
			async def send_photo(self, chat_id: int, photo, reply_markup=None):
				sent_events.append((chat_id, photo.data))
				return SimpleNamespace(message_id=99)

		dispatcher = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={"telegram": TelegramTransport(FakeBot())},
		)
		assert get_platform("GitHub") is PLATFORMS["github"]
		assert get_platform("GitLab") is PLATFORMS["gitlab"]

		app = create_webhook_app(db, dispatcher)
		payload = {
			"ref": "refs/heads/main",
			"forced": False,
			"before": "0000000",
			"after": "abc1234",
			"repository": {"full_name": "rislaed/repositorio"},
			"sender": {"login": "rislaed", "avatar_url": ""},
			"commits": [
				{
					"id": "abc1234",
					"message": "feat: webhook unified",
					"author": {"username": "rislaed", "name": "RislaeD"},
				}
			],
		}
		raw_body = json.dumps(payload).encode("utf-8")
		sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

		async with TestClient(TestServer(app)) as client:
			health = await client.get("/health")
			assert health.status == 200

			bad = await client.post("/github/hook", data=raw_body, headers={
				"X-GitHub-Event": "push",
				"X-Hub-Signature-256": "sha256=deadbeef",
				"X-GitHub-Delivery": "del-1",
			})
			assert bad.status == 403

			ok1 = await client.post("/github/hook", data=raw_body, headers={
				"X-GitHub-Event": "push",
				"X-Hub-Signature-256": sig,
				"X-GitHub-Delivery": "del-1",
			})
			assert ok1.status == 200
			assert len(sent_events) == 1

			# Same delivery ID ignored as duplicate
			ok2 = await client.post("/github/hook", data=raw_body, headers={
				"X-GitHub-Event": "push",
				"X-Hub-Signature-256": sig,
				"X-GitHub-Delivery": "del-1",
			})
			assert ok2.status == 200
			assert len(sent_events) == 1
	finally:
		await db.close()


async def test_dm_commands_discord_bindings_and_interactive_settings(tmp_path):
	from repositorio.commands import branches as branches_cmd
	from repositorio.commands import filters_ui
	from repositorio.commands import settings as settings_cmd
	from repositorio.filters import parse_filter_rules

	filters_ui.clear_ui_state()
	db = Database(str(tmp_path / "dm.db"))
	await db.initialize()
	branches_cmd.set_database(db)
	settings_cmd.set_database(db)

	try:
		repo_id = await db.add_repository("github", "rislaed/repositorio", "10", "sec")
		replies = []
		edits = []
		toasts = []

		class FakeMessage:
			def __init__(self, text: str, chat_id: int = 2085149796, user_id: int = 2085149796):
				self.text = text
				self.chat = SimpleNamespace(id=chat_id, type=ChatType.PRIVATE)
				self.from_user = SimpleNamespace(id=user_id)
				self.bot = None

			async def answer(self, text: str, reply_markup=None):
				replies.append((text, reply_markup))

			async def edit_text(self, text: str, reply_markup=None):
				edits.append((text, reply_markup))

		class FakeCallback:
			def __init__(self, data: str, message: FakeMessage, user_id: int = 2085149796):
				self.data = data
				self.message = message
				self.from_user = SimpleNamespace(id=user_id)
				self.bot = None

			async def answer(self, text: str = "", show_alert: bool = False):
				toasts.append((text, show_alert))

		# 1. /discord adds Discord binding defaulting to ["push"] without echoing secret token
		await settings_cmd.cmd_discord(
			FakeMessage("/discord rislaed/repositorio https://discord.com/api/webhooks/111222333444/topSecretToken")
		)
		assert len(replies) == 1
		assert "...3444" in replies[0][0]
		assert "topSecretToken" not in replies[0][0]
		assert replies[0][1].inline_keyboard[0][0].callback_data.startswith("cfg:sub:")

		subs = await db.get_subscriptions_by_repo_id(repo_id)
		assert len(subs) == 1
		dc_sub_id = subs[0].id
		assert subs[0].transport == "discord"
		assert json.loads(subs[0].events) == ["push"]

		# 2. Unified #id commands manage Discord bindings directly from Telegram DM
		await branches_cmd.cmd_branches(FakeMessage(f"/branches #{dc_sub_id} release/*"))
		await branches_cmd.cmd_events(FakeMessage(f"/events #{dc_sub_id} push release"))
		await branches_cmd.cmd_users(FakeMessage(f"/users #{dc_sub_id} * !dependabot[bot]"))
		pair = await db.get_subscription_by_id(dc_sub_id)
		assert parse_filter_rules(pair[1].branch_filter) == ["release/*"]
		assert parse_filter_rules(pair[1].user_filter) == ["*", "!dependabot[bot]"]
		assert json.loads(pair[1].events) == ["push", "release"]

		# 3. /bindings & /status show masked entries and per-transport counts
		await settings_cmd.cmd_bindings(FakeMessage("/bindings"))
		assert "...3444" in replies[-1][0]
		await settings_cmd.cmd_status(FakeMessage("/status"))
		assert "Telegram: 0, Discord: 1" in replies[-1][0]

		# 4. Interactive DM /settings -> cfg:repos -> cfg:sub -> events & branch controls -> unbind
		host_msg = FakeMessage("/settings")
		await settings_cmd.cmd_settings(host_msg)
		home_cbs = [b.callback_data for row in replies[-1][1].inline_keyboard for b in row]
		assert "cfg:repos" in home_cbs
		assert "cfg:groups" in home_cbs

		await settings_cmd.cb_settings_navigation(FakeCallback(f"cfg:sub:{dc_sub_id}", host_msg))
		await settings_cmd.cb_settings_navigation(FakeCallback(f"cfg:ev:{dc_sub_id}:release", host_msg))
		assert json.loads((await db.get_subscription_by_id(dc_sub_id))[1].events) == ["push"]

		# Removing last remaining event prompts user cleanly without clearing list
		await settings_cmd.cb_settings_navigation(FakeCallback(f"cfg:ev:{dc_sub_id}:push", host_msg))
		assert toasts[-1][1] is True
		assert json.loads((await db.get_subscription_by_id(dc_sub_id))[1].events) == ["push"]

		await settings_cmd.cb_settings_navigation(FakeCallback(f"cfg:bstar:{dc_sub_id}:0", host_msg))
		assert parse_filter_rules((await db.get_subscription_by_id(dc_sub_id))[1].branch_filter) == ["*", "release/*"]
		await settings_cmd.cb_settings_navigation(FakeCallback(f"cfg:bclr:{dc_sub_id}:0", host_msg))
		assert parse_filter_rules((await db.get_subscription_by_id(dc_sub_id))[1].branch_filter) == []

		await settings_cmd.cb_settings_navigation(FakeCallback(f"cfg:delask:{dc_sub_id}", host_msg))
		await settings_cmd.cb_settings_navigation(FakeCallback(f"cfg:del:{dc_sub_id}", host_msg))
		assert await db.get_subscription_by_id(dc_sub_id) is None
	finally:
		filters_ui.clear_ui_state()
		branches_cmd.set_database(None)
		settings_cmd.set_database(None)
		await db.close()


def test_filter_rules_whitelist_regex_and_blacklist():
	from repositorio.filters import (
		evaluate_filter_rules,
		parse_filter_rules,
		serialize_filter_rules,
		split_rule_tokens,
		validate_filter_rule,
	)

	# Default allow-all when empty / '*'
	assert parse_filter_rules("*") == []
	assert evaluate_filter_rules("*", "main") is True
	assert evaluate_filter_rules("*", "anything/at/all") is True

	# Adding any positive rule switches into whitelist mode
	rules = serialize_filter_rules(["main", r"/^release\/v\d+\.\d+$/"])
	assert evaluate_filter_rules(rules, "main") is True
	assert evaluate_filter_rules(rules, "release/v1.2") is True
	assert evaluate_filter_rules(rules, "release/alpha") is False
	assert evaluate_filter_rules(rules, "feature/x") is False

	# '*' followed by '!' regex/glob blacklists excluded targets
	bl = serialize_filter_rules(["*", "!wip/*", r"!/^tmp-\d+$/"])
	assert evaluate_filter_rules(bl, "main") is True
	assert evaluate_filter_rules(bl, "feature/135") is True
	assert evaluate_filter_rules(bl, "wip/experimental") is False
	assert evaluate_filter_rules(bl, "tmp-42") is False

	# Whitelist narrowing with explicit exclusion
	scoped = serialize_filter_rules(["release/*", "!release/beta*"])
	assert evaluate_filter_rules(scoped, "release/1.0") is True
	assert evaluate_filter_rules(scoped, "release/beta-1") is False

	# User rules strip '@' and match case-insensitively
	user_bl = serialize_filter_rules(["*", "!@dependabot[bot]", "!renovate*"])
	assert evaluate_filter_rules(user_bl, "RislaeD", case_insensitive=True, strip_at=True) is True
	assert evaluate_filter_rules(user_bl, "dependabot[bot]", case_insensitive=True, strip_at=True) is False
	assert evaluate_filter_rules(user_bl, "renovate-bot", case_insensitive=True, strip_at=True) is False

	# Splitting preserves {m,n} quantifiers & slash regexes
	assert split_rule_tokens(r"/^v\d{1,2}$/, !wip/*, main") == [r"/^v\d{1,2}$/", "!wip/*", "main"]
	assert validate_filter_rule(r"/^feat-\d+$/") is None
	assert validate_filter_rule("/[unclosed/") is not None
	assert validate_filter_rule("(unclosed") is not None
	assert validate_filter_rule("!") is not None


async def test_dispatcher_filters_branches_regex_and_users(tmp_path):
	from repositorio.events import CommitInfo, UserInfo

	db = Database(str(tmp_path / "filters_dispatch.db"))
	await db.initialize()
	try:
		repo_id = await db.add_repository("github", "rislaed/repositorio", "1", "sec")
		# Sub A: wildcard + exclude wip/* + allow only rislaed
		await db.add_subscription(
			repo_id,
			-100201,
			events="all",
			branch_filter=json.dumps(["*", "!wip/*"]),
			user_filter=json.dumps(["@RislaeD"]),
			transport="telegram",
		)
		# Sub B: allow all branches + exclude dependabot[bot]
		await db.add_subscription(
			repo_id,
			-100202,
			events="all",
			branch_filter="*",
			user_filter=json.dumps(["*", "!dependabot[bot]"]),
			transport="telegram",
		)

		sent = []

		class FakeBot:
			async def send_photo(self, chat_id: int, photo, reply_markup=None):
				sent.append(chat_id)
				return SimpleNamespace(message_id=len(sent))

		dispatcher = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={"telegram": TelegramTransport(FakeBot())},
		)

		def _push(branch: str, username: str):
			return PushEvent(
				repository="rislaed/repositorio",
				platform="github",
				branch=branch,
				forced=False,
				before_sha="1111111",
				after_sha="2222222",
				sender=UserInfo(username, username, ""),
				commits=[CommitInfo(sha="2222222", message="msg", author=UserInfo(username, username, ""))],
			)

		# 1. rislaed on main -> hits BOTH
		await dispatcher.dispatch(_push("main", "rislaed"))
		assert sent == [-100201, -100202]

		# 2. rislaed on wip/test -> Sub A blocked by !wip/*, Sub B hits
		sent.clear()
		await dispatcher.dispatch(_push("wip/test", "rislaed"))
		assert sent == [-100202]

		# 3. other_dev on main -> Sub A blocked by user whitelist, Sub B hits
		sent.clear()
		await dispatcher.dispatch(_push("main", "alice"))
		assert sent == [-100202]

		# 4. dependabot[bot] PR -> Sub A blocked by user whitelist, Sub B blocked by !dependabot[bot]
		sent.clear()
		pr_bot = PullRequestEvent(
			repository="rislaed/repositorio",
			platform="github",
			action="opened",
			number=99,
			title="Bump deps",
			source_branch="deps",
			target_branch="main",
			author=UserInfo("dependabot[bot]", "dependabot[bot]", ""),
			mergeable=True,
		)
		await dispatcher.dispatch(pr_bot)
		assert sent == []
		await dispatcher.close()
	finally:
		await db.close()


async def test_dm_and_group_branch_user_keyboard_and_hash_linking(tmp_path, monkeypatch):
	from repositorio.commands import filters_ui, group as group_cmd, settings as settings_cmd
	from repositorio.filters import parse_filter_rules
	from repositorio.platforms import PLATFORMS
	from repositorio.utils.restrictions import GroupOwner

	filters_ui.clear_ui_state()
	db = Database(str(tmp_path / "group_link.db"))
	await db.initialize()
	settings_cmd.set_database(db)
	group_cmd.set_database(db)

	async def fake_branches(_repo: str):
		return ["main", "dev", "feature/ui", "wip/temp"]

	async def fake_users(_repo: str):
		return ["RislaeD", "alice", "dependabot[bot]"]

	from dataclasses import replace as dc_replace
	monkeypatch.setitem(
		PLATFORMS,
		"github",
		dc_replace(PLATFORMS["github"], fetch_branches=fake_branches, fetch_users=fake_users),
	)

	try:
		repo_id = await db.add_repository("github", "rislaed/repositorio", "10", "sec")
		fake_bot = SimpleNamespace(get_me=lambda: asyncio.sleep(0, result=SimpleNamespace(username="repobot")))
		# GroupOwner vs OwnerOnly boundary
		grp_flt = GroupOwner()
		own_flt = OwnerOnly()
		grp_msg_owner = SimpleNamespace(
			chat=SimpleNamespace(id=-100999888, type=ChatType.SUPERGROUP, title="Dev Group"),
			from_user=SimpleNamespace(id=2085149796),
		)
		grp_msg_stranger = SimpleNamespace(
			chat=SimpleNamespace(id=-100999888, type=ChatType.SUPERGROUP, title="Dev Group"),
			from_user=SimpleNamespace(id=123456),
		)
		assert await grp_flt(grp_msg_owner) is True
		assert await grp_flt(grp_msg_stranger) is False
		assert await own_flt(grp_msg_owner) is False

		dm_replies = []
		grp_replies = []
		grp_edits = []

		class FakeDMMessage:
			def __init__(self, text: str):
				self.text = text
				self.chat = SimpleNamespace(id=2085149796, type=ChatType.PRIVATE)
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = fake_bot

			async def answer(self, text: str, reply_markup=None):
				dm_replies.append((text, reply_markup))

			async def edit_text(self, text: str, reply_markup=None):
				dm_replies.append((text, reply_markup))

		class FakeGroupMessage:
			def __init__(self, text: str, chat_id: int = -100999888):
				self.text = text
				self.chat = SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP, title="Dev Group")
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = fake_bot

			async def answer(self, text: str, reply_markup=None):
				grp_replies.append((text, reply_markup))

			async def edit_text(self, text: str, reply_markup=None):
				grp_edits.append((text, reply_markup))

		class FakeGroupCallback:
			def __init__(self, data: str, message: FakeGroupMessage):
				self.data = data
				self.message = message
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = fake_bot

			async def answer(self, text: str = "", show_alert: bool = False):
				pass

		# 1. Generate @bot HASH code in DM, then send `@repobot <HASH>` inside group
		await settings_cmd.cmd_linkgroup(FakeDMMessage("/linkgroup rislaed/repositorio"))
		code_text = dm_replies[-1][0]
		assert "@repobot " in code_text
		hash_token = code_text.split("@repobot ", 1)[1].split("</code>", 1)[0].strip()

		await group_cmd.msg_group_link_mention(FakeGroupMessage(f"@repobot {hash_token}"))
		groups = await db.list_linked_groups()
		assert len(groups) == 1
		assert groups[0].chat_id == -100999888
		assert groups[0].title == "Dev Group"

		# Reusing the same one-time token fails cleanly
		await group_cmd.msg_group_link_mention(FakeGroupMessage(f"@repobot {hash_token}"))
		assert "❌" in grp_replies[-1][0]

		# Bound automatically to the group
		group_subs = await db.get_subscriptions_for_chat(-100999888)
		assert len(group_subs) == 1
		sub_id = group_subs[0][1].id

		# 2. Group /settings opens inline menu + fetches logged-in user's branches into keyboard
		grp_host = FakeGroupMessage("/settings")
		await group_cmd.cmd_group_settings(grp_host)
		assert f"grpcfg:sub:{sub_id}" in [b.callback_data for r in grp_replies[-1][1].inline_keyboard for b in r]

		await group_cmd.cb_group_navigation(FakeGroupCallback(f"grpcfg:brs:{sub_id}:0", grp_host))
		branch_btns = [b.text for r in grp_edits[-1][1].inline_keyboard for b in r]
		assert "main" in branch_btns and "feature/ui" in branch_btns

		# Tapping 'main' switches from allow-all to whitelist ['main']
		await group_cmd.cb_group_navigation(FakeGroupCallback(f"grpcfg:btog:{sub_id}:0:0", grp_host))
		assert parse_filter_rules((await db.get_subscription_by_id(sub_id))[1].branch_filter) == ["main"]

		# Adding '*' prepends '*' and prompts ForceReply regex/blacklist entry (`!wip/* /^feature\//`)
		await group_cmd.cb_group_navigation(FakeGroupCallback(f"grpcfg:bstar:{sub_id}:0", grp_host))
		await group_cmd.cb_group_navigation(FakeGroupCallback(f"grpcfg:bin:{sub_id}", grp_host))
		await group_cmd.msg_group_pending_rule(FakeGroupMessage("!wip/* /^feature\\//"))
		assert parse_filter_rules((await db.get_subscription_by_id(sub_id))[1].branch_filter) == [
			"*", "main", "!wip/*", "/^feature\\//",
		]

		# Cross-group callback isolation: group -100111222 cannot touch -100999888 binding
		other_grp = FakeGroupMessage("/settings", chat_id=-100111222)
		await group_cmd.cb_group_navigation(FakeGroupCallback(f"grpcfg:bclr:{sub_id}:0", other_grp))
		assert len(parse_filter_rules((await db.get_subscription_by_id(sub_id))[1].branch_filter)) == 4

		# 3. User picker & group CLI commands (/users, /events) work cleanly
		await group_cmd.cb_group_navigation(FakeGroupCallback(f"grpcfg:usrs:{sub_id}:0", grp_host))
		user_btns = [b.text for r in grp_edits[-1][1].inline_keyboard for b in r]
		assert "RislaeD" in user_btns and "dependabot[bot]" in user_btns
		await group_cmd.cmd_group_users(FakeGroupMessage("/users * !@dependabot[bot]"))
		assert parse_filter_rules((await db.get_subscription_by_id(sub_id))[1].user_filter) == ["*", "!dependabot[bot]"]

		# 4. DM linked-group panel lets owner inspect and unlink group cleanly
		await settings_cmd.cb_settings_navigation(FakeGroupCallback("cfg:grp:-100999888", FakeDMMessage("/settings")))
		assert "Dev Group" in dm_replies[-1][0]
	finally:
		filters_ui.clear_ui_state()
		settings_cmd.set_database(None)
		group_cmd.set_database(None)
		await db.close()



async def test_author_hierarchy_short_names_and_remote_add(tmp_path, monkeypatch):
	from dataclasses import replace as dc_replace
	from repositorio.commands import filters_ui, repo_browser, repos as repos_cmd, settings as settings_cmd

	filters_ui.clear_ui_state()
	repo_browser.clear_browser_state()
	db = Database(str(tmp_path / "hierarchy.db"))
	await db.initialize()
	repos_cmd.set_database(db)
	settings_cmd.set_database(db)

	async def fake_gh_repos():
		return ["rislaed/repositorio", "rislaed/bot", "innercore/api", "innercore/core"]

	async def fake_gl_repos():
		return ["group/proj"]

	hooks_created = []

	def fake_gh_hook(full_name: str, webhook_url: str, secret: str) -> str:
		hooks_created.append(("github", full_name))
		return f"gh-{len(hooks_created)}"

	monkeypatch.setitem(
		PLATFORMS, "github",
		dc_replace(PLATFORMS["github"], fetch_accessible_repos=fake_gh_repos, create_webhook_sync=fake_gh_hook),
	)
	monkeypatch.setitem(
		PLATFORMS, "gitlab",
		dc_replace(PLATFORMS["gitlab"], fetch_accessible_repos=fake_gl_repos),
	)

	try:
		dm_replies = []
		dm_edits = []

		class FakeDMMessage:
			def __init__(self, text: str):
				self.text = text
				self.chat = SimpleNamespace(id=2085149796, type=ChatType.PRIVATE)
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = None

			async def answer(self, text: str, reply_markup=None):
				dm_replies.append((text, reply_markup))

			async def edit_text(self, text: str, reply_markup=None):
				dm_edits.append((text, reply_markup))

		class FakeDMCallback:
			def __init__(self, data: str, message: FakeDMMessage):
				self.data = data
				self.message = message
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = None

			async def answer(self, text: str = "", show_alert: bool = False):
				pass

		# 1. Bare `/add` opens interactive Author/Org picker without typing `owner/repo`
		host = FakeDMMessage("/add")
		await repos_cmd.cmd_add(host)
		owner_buttons = [b.text for row in dm_replies[-1][1].inline_keyboard for b in row]
		assert any("innercore (2)" in t for t in owner_buttons)
		assert any("rislaed (2)" in t for t in owner_buttons)
		assert not any("api" in t for t in owner_buttons)

		# Drill into `innercore` -> displays clean short repo names (`api`, `core`)
		await settings_cmd.cb_settings_navigation(FakeDMCallback("cfg:add:own:1:0", host))
		repo_buttons = [b for row in dm_edits[-1][1].inline_keyboard for b in row]
		repo_labels = [b.text for b in repo_buttons]
		assert any(t.endswith("api") and "innercore/" not in t for t in repo_labels)
		assert any(t.endswith("core") and "innercore/" not in t for t in repo_labels)

		# Multi-select batch install of innercore/api and innercore/core in one go
		await settings_cmd.cb_settings_navigation(FakeDMCallback("cfg:add:ms:1:0", host))
		await settings_cmd.cb_settings_navigation(FakeDMCallback("cfg:add:all:1:0", host))
		await settings_cmd.cb_settings_navigation(FakeDMCallback("cfg:add:go", host))
		assert ("github", "innercore/api") in hooks_created
		assert ("github", "innercore/core") in hooks_created

		# Now DB has 1 author ('innercore') -> `cfg:repos` skips author folder straight to short repo names
		repos_now = await db.list_repositories()
		assert len(repos_now) == 2
		await settings_cmd.cb_settings_navigation(FakeDMCallback("cfg:repos", host))
		flat_btns = [b.text for row in dm_edits[-1][1].inline_keyboard for b in row]
		assert any(t.endswith("api") and "innercore/" not in t for t in flat_btns)

		# Adding a 2nd author ('rislaed') turns `cfg:repos` into Author->Repo hierarchy
		await db.add_repository("github", "rislaed/repositorio", "99", "sec")
		await settings_cmd.cb_settings_navigation(FakeDMCallback("cfg:repos", host))
		multi_author_btns = [b.text for row in dm_edits[-1][1].inline_keyboard for b in row]
		assert any("innercore (2)" in t for t in multi_author_btns)
		assert any("rislaed (1)" in t for t in multi_author_btns)
	finally:
		filters_ui.clear_ui_state()
		repo_browser.clear_browser_state()
		repos_cmd.set_database(None)
		settings_cmd.set_database(None)
		await db.close()


async def test_multi_select_batch_edit_preview_cap_and_selective_rule_deletion(tmp_path, monkeypatch):
	from dataclasses import replace as dc_replace
	from repositorio.commands import filters_ui, group as group_cmd, repo_browser, settings as settings_cmd
	from repositorio.filters import parse_filter_rules

	filters_ui.clear_ui_state()
	repo_browser.clear_browser_state()
	db = Database(str(tmp_path / "batch.db"))
	await db.initialize()
	settings_cmd.set_database(db)
	group_cmd.set_database(db)

	async def fake_branches(repo_name: str):
		return ["main", "develop"]

	monkeypatch.setitem(
		PLATFORMS, "github",
		dc_replace(PLATFORMS["github"], fetch_branches=fake_branches),
	)

	try:
		group_chat_id = -100777888
		repo_specs = [
			("org1/r1", json.dumps(["*", "!wip/*"])),
			("org1/r2", json.dumps(["*", r"/^release-\d+$/", "!wip/*"])),
			("org2/r3", json.dumps(["main"])),
			("org2/r4", json.dumps(["*"])),
			("org2/r5", json.dumps(["/^hotfix/", "!temp-only"])),
		]
		sub_ids: list[int] = []
		repo_ids: list[int] = []
		for full_name, b_filter in repo_specs:
			rid = await db.add_repository("github", full_name, "1", "sec")
			repo_ids.append(rid)
			sid = await db.add_subscription(rid, group_chat_id, events="all", branch_filter=b_filter, transport="telegram")
			sub_ids.append(sid)

		# Also add a Discord binding on r1 to verify DM multi-select + transport scope cycling
		dc_sid = await db.add_subscription(
			repo_ids[0],
			"https://discord.com/api/webhooks/999888777/secretTok",
			events=json.dumps(["push"]),
			transport="discord",
		)

		grp_replies = []
		grp_edits = []

		class FakeGroupMessage:
			def __init__(self, text: str):
				self.text = text
				self.chat = SimpleNamespace(id=group_chat_id, type=ChatType.SUPERGROUP, title="MultiGroup")
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = None

			async def answer(self, text: str, reply_markup=None):
				grp_replies.append((text, reply_markup))

			async def edit_text(self, text: str, reply_markup=None):
				grp_edits.append((text, reply_markup))

		class FakeGroupCallback:
			def __init__(self, data: str, message: FakeGroupMessage):
				self.data = data
				self.message = message
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = None

			async def answer(self, text: str = "", show_alert: bool = False):
				pass

		host = FakeGroupMessage("/settings")
		await group_cmd.cmd_group_settings(host)

		# Enter multi-select, select all org1 repos (`own:0`) + all org2 repos (`own:1`), then open batch settings
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:rb:ms:-1:0", host))
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:rb:own:0:0", host))
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:rb:all:0:0", host))
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:rb:root", host))
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:rb:own:1:0", host))
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:rb:all:1:0", host))
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:rb:go", host))

		batch_text = grp_edits[-1][0]
		# Preview displays only the first 3 repositories (`r1`, `r2`, `r3`) and folds `r4`/`r5`
		assert "org1/r1" in batch_text
		assert "org1/r2" in batch_text
		assert "org2/r3" in batch_text
		assert "org2/r4" not in batch_text
		assert "org2/r5" not in batch_text
		assert "2 more" in batch_text

		# Open Batch Branch Picker
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:m:brs:0", host))
		picker_text, picker_markup = grp_edits[-1]
		assert "org2/r4" not in picker_text and "org2/r5" not in picker_text
		assert "2 more" in picker_text

		# Keyboard exposes ALL unique rules across all 5 repos (including r5's rules `!temp-only` and `/^hotfix/`)
		all_buttons = [b for row in picker_markup.inline_keyboard for b in row]
		pill_texts = [b.text for b in all_buttons if b.callback_data and b.callback_data.startswith("grpcfg:m:bdel:")]
		assert any("!wip/*" in t for t in pill_texts)
		assert any("temp-only" in t for t in pill_texts)
		assert any("/^hotfix/" in t for t in pill_texts)
		assert any("/^release-" in t for t in pill_texts)

		# Remove `!wip/*` -> deletes it ONLY from r1 and r2; r3/r4/r5 keep their own rules untouched!
		wip_btn = next(b for b in all_buttons if b.callback_data and b.callback_data.startswith("grpcfg:m:bdel:") and "!wip/*" in b.text)
		await group_cmd.cb_group_navigation(FakeGroupCallback(wip_btn.callback_data, host))

		assert parse_filter_rules((await db.get_subscription_by_id(sub_ids[0]))[1].branch_filter) == ["*"]
		assert parse_filter_rules((await db.get_subscription_by_id(sub_ids[1]))[1].branch_filter) == ["*", r"/^release-\d+$/"]
		assert parse_filter_rules((await db.get_subscription_by_id(sub_ids[2]))[1].branch_filter) == ["main"]
		assert parse_filter_rules((await db.get_subscription_by_id(sub_ids[3]))[1].branch_filter) == ["*"]
		assert parse_filter_rules((await db.get_subscription_by_id(sub_ids[4]))[1].branch_filter) == ["/^hotfix/", "!temp-only"]

		# Batch ForceReply input adds `feature/*` across all 5 selected bindings cleanly
		await group_cmd.cb_group_navigation(FakeGroupCallback("grpcfg:m:bin", host))
		await group_cmd.msg_group_pending_rule(FakeGroupMessage("feature/*"))
		for sid in sub_ids:
			assert "feature/*" in parse_filter_rules((await db.get_subscription_by_id(sid))[1].branch_filter)

		# DM multi-select bindings (`cfg:bm`) supports cycling transport scope (`discord` / `telegram` / all)
		dm_edits = []

		class FakeDMMessage:
			def __init__(self, text: str):
				self.text = text
				self.chat = SimpleNamespace(id=2085149796, type=ChatType.PRIVATE)
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = None

			async def answer(self, text: str, reply_markup=None):
				dm_edits.append((text, reply_markup))

			async def edit_text(self, text: str, reply_markup=None):
				dm_edits.append((text, reply_markup))

		dm_host = FakeDMMessage("/settings")
		await settings_cmd.cb_settings_navigation(FakeGroupCallback("cfg:bm:open", dm_host))
		await settings_cmd.cb_settings_navigation(FakeGroupCallback(f"cfg:bm:tog:{sub_ids[0]}:0", dm_host))
		await settings_cmd.cb_settings_navigation(FakeGroupCallback(f"cfg:bm:tog:{dc_sid}:0", dm_host))
		await settings_cmd.cb_settings_navigation(FakeGroupCallback("cfg:bm:go", dm_host))
		assert "2" in dm_edits[-1][0]

		# Cycle transport filter: all -> telegram (1 binding) -> discord (1 binding)
		await settings_cmd.cb_settings_navigation(FakeGroupCallback("cfg:m:flt", dm_host))
		assert "Telegram" in dm_edits[-1][0] and "Discord" not in dm_edits[-1][0]
		await settings_cmd.cb_settings_navigation(FakeGroupCallback("cfg:m:flt", dm_host))
		assert "Discord" in dm_edits[-1][0]
	finally:
		filters_ui.clear_ui_state()
		repo_browser.clear_browser_state()
		settings_cmd.set_database(None)
		group_cmd.set_database(None)
		await db.close()

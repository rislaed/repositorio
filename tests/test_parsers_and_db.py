"""Unit tests for GitHub/GitLab webhook parsing, verification, deduplication, DB, and restrictions."""

from __future__ import annotations
import asyncio
from dataclasses import replace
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
	CommitInfo,
	FileDiff,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
	UserInfo,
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

		sub_id = await db.add_subscription(repo_id, -10012345)
		await db.update_subscription_branches(repo_id, -10012345, "feature-*")
		await db.update_subscription_events(repo_id, -10012345, json.dumps(["push", "release"]))
		await db.update_subscription_lang_by_id(sub_id, "ru")
		await db.update_subscription_card_size_by_id(sub_id, "3:1")

		subs = await db.get_subscriptions_for_repo("rislaed/repositorio")
		assert len(subs) == 1
		assert subs[0].branch_filter == "feature-*"
		assert json.loads(subs[0].events) == ["push", "release"]
		assert subs[0].lang == "ru"
		assert subs[0].card_size == "3:1"

		removed = await db.remove_repository("rislaed/repositorio")
		assert removed is not None
		assert await db.get_subscriptions_for_repo("rislaed/repositorio") == []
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
	assert ru.t("cards.push.pushed") == "пушнул"
	assert ru.t("cards.push.force_pushed") == "форс-пушнул"
	assert en.t("cards.actions.open_in_browser") == "🌐 Open"
	assert ru.t("cards.actions.open_in_browser") == "🌐 Открыть"
	assert ru.t("cards.comment.commented") == "прокомментировал"
	assert ru.t("cards.release.released") == "релизнул"
	assert ru.t("cards.release.prerelease") == "пре-релизнул"
	assert ru.t("cards.pr.opened") == "открыл"
	assert ru.t("cards.pr.merged") == "смержил"
	assert ru.t("cards.pr.closed") == "закрыл"
	assert ru.t("cards.pr.draft") == "драфтнул"
	assert en.t("cards.release.prerelease") == "pre-released"
	assert en.t("cards.pr.draft") == "drafted"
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
	assert resolve_branch_pill("old/custom")[::2] == ("archive", "custom")
	assert resolve_branch_pill("legacy/v1")[::2] == ("archive", "v1")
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
		("🔍", "https://github.com/rislaed/repositorio/pull/128/files"),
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
		("🔍", "https://gitlab.com/zheka2304/innercore-1.16/-/compare/1202654f4187df5c2b0506c37177522ad7fc93b5...ac3cc55a94c89b2f92de24f2a4dece770b9edcab", None),
		("🌿", "https://gitlab.com/zheka2304/innercore-1.16/-/tree/feature/124-build", None),
		("#42", "https://gitlab.com/zheka2304/innercore-1.16/-/merge_requests/42", None),
		("📃", None, DIFF_TOGGLE_CALLBACK_DATA),
	]
	kb_push_exp = build_event_keyboard(gl_push, get_translator("ru"), diff_expanded=True)
	assert kb_push_exp is not None
	assert len(kb_push_exp.inline_keyboard) == 1
	assert kb_push_exp.inline_keyboard[0][-2].text == "📌"
	assert kb_push_exp.inline_keyboard[0][-1].text == "❌"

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
	assert [b.text for b in kb_rel.inline_keyboard[0]] == ["🏷", "🔗", "🌿"]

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
	assert edits[0][3].inline_keyboard[0][-1].text == "❌"

	await asyncio.sleep(0.16)
	assert len(edits) == 2
	assert edits[1][2] == collapsed_png
	assert edits[1][3].inline_keyboard[0][-1].text == "📃"

	# 2. Expand then collapse prematurely -> timer resets, no extra edit after delay
	assert await ctrl.toggle(bot, 100, 200) is True
	assert len(edits) == 3
	assert await ctrl.toggle(bot, 100, 200) is False
	assert len(edits) == 4
	assert edits[3][2] == collapsed_png
	assert edits[3][3].inline_keyboard[0][-1].text == "📃"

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
	assert mask_subscription_target(tg_sub) == "Telegram, -100123456"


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


async def test_telegram_link_preview_mode_and_opengraph_routes(tmp_path):
	import aiosqlite
	from aiohttp.test_utils import TestClient, TestServer
	from repositorio.commands import filters_ui, group as group_cmd
	from repositorio.events import CIStatusEvent, CommentEvent, CommitInfo, PullRequestEvent, ReleaseEvent, UserInfo
	from repositorio.i18n import Translator
	from repositorio.transports import PreviewStore, build_event_keyboard, build_event_og_title, build_event_url

	# 1. Verify ALTER TABLE migration adds link_preview=False to existing DBs
	legacy_path = str(tmp_path / "no_lp.db")
	async with aiosqlite.connect(legacy_path) as raw:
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
				user_filter TEXT NOT NULL DEFAULT '*',
				UNIQUE(repo_id, transport, target)
			);
			INSERT INTO repositories (id, platform, full_name, webhook_id, webhook_secret)
			VALUES (1, 'github', 'rislaed/repositorio', '1', 'sec');
			INSERT INTO subscriptions (id, repo_id, transport, target) VALUES (1, 1, 'telegram', '-100555');
		""")
		await raw.commit()

	db = Database(legacy_path)
	await db.initialize()
	filters_ui.clear_ui_state()
	group_cmd.set_database(db)

	try:
		subs = await db.get_subscriptions_for_repo("rislaed/repositorio")
		assert subs[0].link_preview is False

		# Toggle link_preview ON via group UI callback (`grpcfg:lp:1`)
		grp_edits = []

		class FakeGrpMsg:
			chat = SimpleNamespace(id=-100555, type=ChatType.SUPERGROUP, title="G")
			from_user = SimpleNamespace(id=2085149796)
			bot = None

			async def edit_text(self, text: str, reply_markup=None):
				grp_edits.append((text, reply_markup))

		class FakeGrpCb:
			def __init__(self, data: str):
				self.data = data
				self.message = FakeGrpMsg()
				self.from_user = SimpleNamespace(id=2085149796)
				self.bot = None

			async def answer(self, text: str = "", show_alert: bool = False):
				pass

		await group_cmd.cb_group_navigation(FakeGrpCb("grpcfg:lp:1"))
		assert (await db.get_subscription_by_id(1))[1].link_preview is True
		assert any("grpcfg:fmt:1" in (b.callback_data or "") for r in grp_edits[-1][1].inline_keyboard for b in r)

		# 2. Dispatch PushEvent with single diff -> uses send_message + LinkPreviewOptions, NOT send_photo
		sent_msgs = []
		edited_msgs = []

		class FakeBot:
			async def send_message(self, chat_id: int, text: str, link_preview_options=None, reply_markup=None):
				sent_msgs.append((chat_id, text, link_preview_options, reply_markup))
				return SimpleNamespace(message_id=321)

			async def edit_message_text(self, chat_id: int, message_id: int, text: str, link_preview_options=None, reply_markup=None):
				edited_msgs.append((chat_id, message_id, text, link_preview_options, reply_markup))

		store = PreviewStore(base_url="https://repositorio.inner-core.org")
		diff_ctrl = SingleDiffController(auto_collapse_seconds=0.08, preview_store=store)
		dispatcher = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={"telegram": TelegramTransport(FakeBot(), diff_controller=diff_ctrl, preview_store=store)},
		)

		ev = PushEvent(
			repository="rislaed/repositorio",
			platform="github",
			branch="main",
			forced=False,
			before_sha="1111111",
			after_sha="2222222",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[
				CommitInfo(
					sha="2222222",
					message="feat: link preview",
					author=UserInfo("rislaed", "RislaeD", ""),
					files=[FileDiff(path="app.py", additions=1, deletions=0, patch="@@ -1 +1 @@\n+x")],
				)
			],
		)
		receipts = await dispatcher.dispatch(ev)
		assert len(receipts) == 1
		assert receipts[0].link_preview is True
		assert len(sent_msgs) == 1

		chat_id, text, lp_opts, markup = sent_msgs[0]
		assert chat_id == -100555
		assert text == (
			'<a href="https://github.com/rislaed/repositorio">rislaed/repositorio</a>, '
			'<a href="https://github.com/rislaed/repositorio/tree/main">main</a> '
			'(<a href="https://github.com/rislaed/repositorio/compare/1111111...2222222">1111111...2222222</a>)'
		)
		assert lp_opts.prefer_large_media is True
		assert lp_opts.show_above_text is True
		assert lp_opts.url.startswith("https://repositorio.inner-core.org/p/")
		assert len(markup.inline_keyboard) == 1
		assert len(markup.inline_keyboard[0]) == 1
		assert markup.inline_keyboard[0][0].callback_data == DIFF_TOGGLE_CALLBACK_DATA
		primary_url = build_event_url(ev)
		assert primary_url == "https://github.com/rislaed/repositorio/commit/2222222"
		normal_markup = build_event_keyboard(ev, Translator("en"))
		assert any(b.url == primary_url for r in normal_markup.inline_keyboard for b in r)
		# Non-diff events have no inline keyboard in link_preview mode while retaining normal buttons otherwise
		multi_push = PushEvent(
			repository="rislaed/repositorio", platform="github", branch="main", forced=False,
			before_sha="1111111", after_sha="2222222",
			commits=[
				CommitInfo(sha="2222222", message="a", author=UserInfo("rislaed", "RislaeD", "")),
				CommitInfo(sha="3333333", message="b", author=UserInfo("rislaed", "RislaeD", "")),
			],
			sender=UserInfo("rislaed", "RislaeD", ""),
		)
		assert build_event_keyboard(multi_push, Translator("en"), link_preview=True) is None
		assert build_event_keyboard(multi_push, Translator("en"), link_preview=False) is not None

		token = lp_opts.url.rsplit("/p/", 1)[1]

		# 3. Single-diff toggle in link_preview mode edits message text with fresh preview URL and 1-row controls
		fake_bot = FakeBot()
		assert await diff_ctrl.toggle(fake_bot, -100555, 321) is True
		assert len(edited_msgs) == 1
		assert edited_msgs[0][3].url != lp_opts.url
		assert len(edited_msgs[0][4].inline_keyboard) == 1
		await asyncio.sleep(0.14)
		assert len(edited_msgs) == 2

		# 4. Verify OpenGraph HTML (event og:site_name, no og:description, 302 redirect, PNG HTTP endpoints)
		app = create_webhook_app(db, dispatcher, preview_store=store)
		async with TestClient(TestServer(app)) as client:
			og_resp = await client.get(f"/p/{token}", headers={"User-Agent": "TelegramBot (like TwitterBot)"})
			assert og_resp.status == 200
			og_html = await og_resp.text()
			assert f"https://repositorio.inner-core.org/p/{token}.png" in og_html
			assert 'property="og:image"' in og_html
			assert 'property="og:image:width"' in og_html
			assert 'property="og:image:height"' in og_html
			assert f'<meta property="og:url" content="https://repositorio.inner-core.org/p/{token}"' in og_html
			assert '<meta property="og:site_name" content="rislaed/repositorio"' in og_html
			assert 'property="og:description"' not in og_html
			assert 'name="twitter:description"' not in og_html
			assert '<meta property="og:title" content="feat: link preview (2222222)"' in og_html
			assert f'<meta property="og:image:secure_url" content="https://repositorio.inner-core.org/p/{token}.png"' in og_html
			assert '<meta name="twitter:title" content="feat: link preview (2222222)"' in og_html
			assert "<title>feat: link preview (2222222)</title>" in og_html
			assert 'name="twitter:card" content="summary_large_image"' in og_html
			assert "<script" not in og_html

			browser_resp = await client.get(
				f"/p/{token}",
				headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
				allow_redirects=False,
			)
			assert browser_resp.status == 302
			assert browser_resp.headers["Location"] == primary_url

			png_resp = await client.get(f"/p/{token}.png")
			assert png_resp.status == 200
			assert png_resp.content_type == "image/png"
			png_raw = await png_resp.read()
			assert png_raw.startswith(b"\x89PNG\r\n\x1a\n")
			from PIL import Image
			import io
			with Image.open(io.BytesIO(png_raw)) as og_img:
				assert og_img.size[0] >= 1040
				assert og_img.size[1] > 0
				# Auto min_size_mode preserves compact height without forced 2:1 black padding
				assert og_img.size[1] < 520
				assert f'property="og:image:width" content="{og_img.size[0]}"' in og_html
				assert f'property="og:image:height" content="{og_img.size[1]}"' in og_html

			robots_resp = await client.get("/robots.txt")
			assert robots_resp.status == 200
			assert "Allow: /" in await robots_resp.text()

			missing_resp = await client.get("/p/does-not-exist")
			assert missing_resp.status == 404

		# 5. Verify native GitHub/GitLab-style og:title formatting across event types
		tr_ru = Translator("ru")
		tr_en = Translator("en")
		long_commit = PushEvent(
			repository="rislaed/repositorio",
			platform="github",
			branch="main",
			forced=False,
			before_sha="11111111",
			after_sha="bec851171234",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[
				CommitInfo(
					sha="bec851171234",
					message="Default block sources are no longer rebuilt from the old level when leaving a world cleanly",
					author=UserInfo("rislaed", "RislaeD", ""),
				)
			],
		)
		assert build_event_og_title(long_commit, tr_ru).endswith("... (bec85117)")

		multi_push = PushEvent(
			repository="rislaed/repositorio",
			platform="github",
			branch="main",
			forced=False,
			before_sha="11111111",
			after_sha="22222222",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[
				CommitInfo(sha="aaaa1111", message="first fix", author=UserInfo("rislaed", "RislaeD", "")),
				CommitInfo(sha="bbbb2222", message="second fix", author=UserInfo("rislaed", "RislaeD", "")),
			],
		)
		assert build_event_og_title(multi_push, tr_ru) == f"{tr_ru.plural('commit', 2)} (main): first fix (22222222)"

		pr_ev = PullRequestEvent(
			repository="rislaed/repositorio",
			platform="github",
			action="opened",
			number=140,
			title="Fix link preview header",
			author=UserInfo("rislaed", "RislaeD", ""),
			source_branch="feat",
			target_branch="main",
			url="https://github.com/rislaed/repositorio/pull/140",
		)
		assert build_event_og_title(pr_ev, tr_en) == "Fix link preview header (#140)"

		comment_ev = CommentEvent(
			repository="rislaed/repositorio",
			platform="github",
			context_type="pull_request",
			context_ref="140",
			context_branch="main",
			author=UserInfo("rislaed", "RislaeD", ""),
			body="looks clean",
			url="https://github.com/rislaed/repositorio/pull/140#issuecomment-1",
		)
		assert build_event_og_title(comment_ev, tr_en) == "@rislaed: looks clean (#140)"

		rel_ev = ReleaseEvent(
			repository="rislaed/repositorio",
			platform="github",
			tag="v1.2.0",
			name="Spring Release",
			author=UserInfo("rislaed", "RislaeD", ""),
			body="",
			url="https://github.com/rislaed/repositorio/releases/tag/v1.2.0",
		)
		assert build_event_og_title(rel_ev, tr_en) == "Spring Release (v1.2.0)"

		ci_ev = CIStatusEvent(
			repository="rislaed/repositorio",
			platform="github",
			context_type="commit",
			context_ref="22222222",
			branch="main",
			status="success",
			pipeline_name="CI",
			url="https://github.com/rislaed/repositorio/actions/runs/1",
		)
		assert build_event_og_title(ci_ev, tr_ru) == f"{tr_ru.t('cards.ci.passed')}: CI (main)"

		await dispatcher.close()
	finally:
		filters_ui.clear_ui_state()
		group_cmd.set_database(None)
		await db.close()


async def test_scoped_proxy_configuration(monkeypatch):
	import aiogram.client.session.aiohttp as aiohttp_session_mod
	from repositorio import bot as bot_mod
	from repositorio.database import Subscription
	from repositorio.events import CommitInfo, UserInfo

	class FakeProxySession:
		def __init__(self, proxy=None):
			self.proxy = proxy

		async def close(self):
			pass

	monkeypatch.setattr(aiohttp_session_mod, "AiohttpSession", FakeProxySession)
	monkeypatch.setattr(bot_mod, "TELEGRAM_BOT_TOKEN", "123456:TESTTOKEN")
	monkeypatch.setattr(bot_mod, "TELEGRAM_PROXY", "http://127.0.0.1:10809")

	proxied_bot = bot_mod.create_bot()
	try:
		assert isinstance(proxied_bot.session, FakeProxySession)
		assert proxied_bot.session.proxy == "http://127.0.0.1:10809"
	finally:
		await proxied_bot.session.close()

	monkeypatch.setattr(bot_mod, "TELEGRAM_PROXY", "")
	direct_bot = bot_mod.create_bot()
	try:
		assert direct_bot.session.proxy is None
	finally:
		await direct_bot.session.close()

	# DiscordTransport forwards scoped HTTP proxy to aiohttp session.request
	seen_kwargs = []

	class FakeSession:
		def request(self, method: str, url: str, **kwargs):
			seen_kwargs.append((method, url, kwargs))

			class _Resp:
				status = 200
				headers = {}

				async def json(self):
					return {"id": "123"}

				async def text(self):
					return ""

				async def __aenter__(self):
					return self

				async def __aexit__(self, *args):
					return False

			return _Resp()

	dc = DiscordTransport(session=FakeSession(), proxy="http://127.0.0.1:10809")
	sub = Subscription(
		id=1, repo_id=1, transport="discord",
		target="https://discord.com/api/webhooks/111222/secret",
		label="", events='["push"]', branch_filter="*",
	)
	ev = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="main",
		forced=False,
		before_sha="111",
		after_sha="222",
		sender=UserInfo("rislaed", "RislaeD", ""),
		commits=[CommitInfo(sha="222", message="t", author=UserInfo("rislaed", "RislaeD", ""))],
	)
	receipt = await dc.send_photo(sub, b"\x89PNG\r\n\x1a\np", ev, {}, get_translator("en"), 1)
	assert receipt is not None
	assert seen_kwargs[0][2]["proxy"] == "http://127.0.0.1:10809"


async def test_manual_webhook_setup_and_api_fallback(monkeypatch, tmp_path):
	from repositorio.commands import repos as repos_cmd, settings as settings_cmd

	db = Database(str(tmp_path / "manual.db"))
	await db.initialize()
	repos_cmd.set_database(db)
	settings_cmd.set_database(db)

	sent_msgs = []
	edited_msgs = []

	class FakeMsg:
		def __init__(self, text: str, chat_id: int = 2085149796):
			self.text = text
			self.chat = SimpleNamespace(id=chat_id, type="private")
			self.from_user = SimpleNamespace(id=2085149796)
			self.bot = None

		async def answer(self, text: str, reply_markup=None):
			sent_msgs.append((text, reply_markup))

		async def edit_text(self, text: str, reply_markup=None):
			edited_msgs.append((text, reply_markup))

	class FakeCb:
		def __init__(self, data: str):
			self.data = data
			self.message = FakeMsg("")
			self.from_user = SimpleNamespace(id=2085149796)
			self.bot = None
			self.answers = []

		async def answer(self, text: str = "", show_alert: bool = False):
			self.answers.append((text, show_alert))

	try:
		# 1. Explicit manual mode via /add
		await repos_cmd.cmd_add(FakeMsg("/add github rislaed/private-repo manual"))
		repo = await db.get_repository_by_platform("github", "rislaed/private-repo")
		assert repo is not None
		assert repo.webhook_id == "manual"
		assert len(sent_msgs) == 1
		assert repo.webhook_secret in sent_msgs[0][0]
		assert "https://repositorio.inner-core.org/github/hook" in sent_msgs[0][0]
		assert "application/json" in sent_msgs[0][0]

		# 2. Failed auto webhook offers manual fallback button -> works end to end
		from dataclasses import replace
		from repositorio import platforms as platforms_mod
		gl_adapter = platforms_mod.PLATFORMS["gitlab"]

		def _boom(*_args):
			raise RuntimeError("403 Forbidden")

		monkeypatch.setitem(platforms_mod.PLATFORMS, "gitlab", replace(gl_adapter, create_webhook_sync=_boom))
		await repos_cmd.cmd_add(FakeMsg("/add gitlab my-group"))
		assert len(sent_msgs) == 2
		assert sent_msgs[1][1].inline_keyboard[0][0].callback_data == "cfg:manual:fallback"

		cb = FakeCb("cfg:manual:fallback")
		await settings_cmd.cb_settings_navigation(cb)
		gl_org = await db.get_repository_by_platform("gitlab", "my-group/*")
		assert gl_org is not None
		assert gl_org.webhook_id == "manual"
		assert gl_org.webhook_secret in edited_msgs[-1][0]
		assert "https://repositorio.inner-core.org/gitlab/hook" in edited_msgs[-1][0]

		# 3. hookinfo button on repo details renders instructions without error
		await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:hookinfo:{repo.id}"))
		assert repo.webhook_secret in edited_msgs[-1][0]

		# 4. /remove on manual repo succeeds without touching API delete_webhook
		await repos_cmd.cmd_remove(FakeMsg("/remove github rislaed/private-repo"))
		assert await db.get_repository_by_platform("github", "rislaed/private-repo") is None
	finally:
		repos_cmd.set_database(None)
		settings_cmd.set_database(None)
		await db.close()


async def test_org_wildcard_and_multiplatform_schema_migration(tmp_path):
	import aiosqlite
	from aiohttp.test_utils import TestClient, TestServer
	import hashlib, hmac, json

	legacy_path = str(tmp_path / "legacy_unique.db")
	async with aiosqlite.connect(legacy_path) as raw:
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
				transport TEXT NOT NULL DEFAULT 'telegram',
				target TEXT NOT NULL,
				label TEXT NOT NULL DEFAULT '',
				events TEXT NOT NULL DEFAULT 'all',
				branch_filter TEXT NOT NULL DEFAULT '*',
				user_filter TEXT NOT NULL DEFAULT '*',
				link_preview INTEGER NOT NULL DEFAULT 0
			);
			INSERT INTO repositories (id, platform, full_name, webhook_id, webhook_secret)
			VALUES (1, 'github', 'rislaed/mirror', '11', 'gh-sec');
		""")
		await raw.commit()

	db = Database(legacy_path)
	await db.initialize()
	try:
		# Same full_name on gitlab must now succeed after schema migration!
		gl_id = await db.add_repository("gitlab", "rislaed/mirror", "manual", "gl-sec")
		assert gl_id > 1
		assert (await db.get_repository_by_platform("github", "rislaed/mirror")).webhook_secret == "gh-sec"
		assert (await db.get_repository_by_platform("gitlab", "rislaed/mirror")).webhook_secret == "gl-sec"

		# Organization wildcard (`inner-core/*`) verifies webhook & dispatches for any child repo
		org_id = await db.add_repository("github", "inner-core/*", "manual", "org-secret")
		await db.add_subscription(org_id, -100777, events="all")

		sent = []

		class FakeBot:
			async def send_photo(self, chat_id: int, photo, reply_markup=None):
				sent.append(chat_id)
				return SimpleNamespace(message_id=900)

		dispatcher = NotificationDispatcher(db=db, avatar_cache=AvatarCache(), transports={"telegram": TelegramTransport(FakeBot(), db=db)})
		app = create_webhook_app(db, dispatcher)

		payload = {
			"ref": "refs/heads/main",
			"before": "111111111111",
			"after": "222222222222",
			"repository": {"full_name": "inner-core/new-child-repo"},
			"sender": {"login": "rislaed", "avatar_url": ""},
			"commits": [
				{
					"id": "222222222222",
					"message": "feat: org webhook routing",
					"author": {"name": "RislaeD", "username": "rislaed"},
					"added": ["README.md"],
					"modified": [],
					"removed": [],
				}
			],
		}
		body = json.dumps(payload).encode("utf-8")
		sig = "sha256=" + hmac.new(b"org-secret", body, hashlib.sha256).hexdigest()

		async with TestClient(TestServer(app)) as client:
			resp = await client.post(
				"/github/hook",
				data=body,
				headers={
					"X-GitHub-Event": "push",
					"X-GitHub-Delivery": "deliv-org-1",
					"X-Hub-Signature-256": sig,
				},
			)
			assert resp.status == 200
		assert sent == [-100777]
		await dispatcher.close()
	finally:
		await db.close()


async def test_persistent_diff_toggle_across_restarts_and_reply_threading(tmp_path):
	from aiogram.exceptions import TelegramBadRequest
	from repositorio.events import CommitInfo, FileDiff, UserInfo
	from repositorio.transports import PreviewStore, SingleDiffController

	db = Database(str(tmp_path / "persist.db"))
	await db.initialize()
	try:
		repo_id = await db.add_repository("gitlab", "zheka2304/innercore-1.16", "manual", "sec")
		await db.add_subscription(repo_id, -100888, events="all")

		sent_photos = []
		edited_media = []

		class FakeBot:
			async def send_photo(self, chat_id: int, photo, reply_markup=None, **kwargs):
				msg_id = 500 + len(sent_photos)
				sent_photos.append((chat_id, msg_id, kwargs.get("reply_to_message_id")))
				return SimpleNamespace(message_id=msg_id)

			async def edit_message_media(self, chat_id: int, message_id: int, media, reply_markup=None):
				edited_media.append((chat_id, message_id, media))

		store = PreviewStore(db=db)
		ctrl1 = SingleDiffController(auto_collapse_seconds=0.05, preview_store=store, db=db)
		tg = TelegramTransport(FakeBot(), diff_controller=ctrl1, preview_store=store, db=db)
		dispatcher = NotificationDispatcher(db=db, avatar_cache=AvatarCache(), transports={"telegram": tg})

		# 1. Push single commit -> saved in diff_cards + sent_messages
		push_ev = PushEvent(
			repository="zheka2304/innercore-1.16",
			platform="gitlab",
			branch="master",
			forced=False,
			before_sha="aaaa111122223333",
			after_sha="1202654f99998888",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[
				CommitInfo(
					sha="1202654f99998888",
					message="InnerCorePacket destructors fix",
					author=UserInfo("rislaed", "RislaeD", ""),
					files=[FileDiff(path="src/Packet.cpp", additions=1, deletions=1, patch="@@ -1 +1 @@\n-bad\n+good")],
				)
			],
		)
		receipts = await dispatcher.dispatch(push_ev)
		assert len(receipts) == 1
		commit_msg_id = receipts[0].message_id

		# 2. Simulate full bot restart with brand-new SingleDiffController -> diff STILL toggles!
		ctrl2 = SingleDiffController(auto_collapse_seconds=0.05, preview_store=PreviewStore(db=db), db=db)
		assert await ctrl2.toggle(FakeBot(), -100888, commit_msg_id) is True
		assert len(edited_media) == 1
		await asyncio.sleep(0.08)
		assert len(edited_media) == 2
		await ctrl2.close()

		# 3. GitLab Note Hook on same commit replies directly to the commit message in Telegram!
		comment_ev = parse_gitlab_event("Note Hook", {
			"project": {"path_with_namespace": "zheka2304/innercore-1.16"},
			"user": {"username": "rislaed", "name": "RislaeD", "avatar_url": ""},
			"object_attributes": {
				"id": 7788,
				"noteable_type": "Commit",
				"commit_id": "1202654f99998888",
				"note": "вы расстроили деда :<",
				"url": "https://gitlab.com/zheka2304/innercore-1.16/-/commit/1202654f99998888#note_7788",
			},
			"commit": {
				"id": "1202654f99998888",
				"title": "InnerCorePacket destructors fix",
				"message": "InnerCorePacket destructors fix",
			},
		})
		assert comment_ev.context_title == "InnerCorePacket destructors fix"
		assert comment_ev.comment_id == "7788"

		await dispatcher.dispatch(comment_ev)
		assert sent_photos[-1][2] == commit_msg_id

		# 3b. CommentEvent without context_title/branch hydrates both from sent_messages recorded by PushEvent!
		bare_comment = CommentEvent(
			repository="zheka2304/innercore-1.16",
			platform="gitlab",
			context_type="commit",
			context_ref="1202654f99998888",
			context_branch="",
			body="offline test",
			author=UserInfo("rislaed", "RislaeD", ""),
		)
		await dispatcher.dispatch(bare_comment)
		assert bare_comment.context_title == "InnerCorePacket destructors fix"
		assert bare_comment.context_branch == "master"

		# 4. Deleted target fallback: if TelegramBadRequest happens with reply_to_message_id, retries cleanly!
		class DeletedReplyBot(FakeBot):
			async def send_photo(self, chat_id: int, photo, reply_markup=None, **kwargs):
				if kwargs.get("reply_to_message_id") is not None:
					raise TelegramBadRequest(method="sendPhoto", message="Bad Request: message to be replied not found")
				return await super().send_photo(chat_id, photo, reply_markup=reply_markup, **kwargs)

		tg2 = TelegramTransport(DeletedReplyBot(), db=db)
		dispatcher2 = NotificationDispatcher(db=db, avatar_cache=AvatarCache(), transports={"telegram": tg2})
		r_fallback = await dispatcher2.dispatch(comment_ev)
		assert len(r_fallback) == 1
		await dispatcher2.close()
		await dispatcher.close()
	finally:
		await db.close()



@pytest.mark.asyncio
async def test_forum_topics_delivery_modes_and_chat_titles(tmp_path):
	"""Multiple forum topics per chat/repo, chat_titles naming, and 4 delivery formats."""
	import io
	from PIL import Image
	from repositorio.transports import png_to_webp_sticker

	db = Database(tmp_path / "topics_and_formats.db")
	await db.initialize()
	try:
		repo_id = await db.add_repository("github", "rislaed/app", "hook_t1", "sec_t1")
		sub_photo = await db.add_subscription(
			repo_id, -100555, events="all", transport="telegram",
			thread_id=101, thread_title="Releases", label="Dev Supergroup",
			delivery_mode="photo", show_diff=False, show_buttons=False,
		)
		sub_sticker = await db.add_subscription(
			repo_id, -100555, events="all", transport="telegram",
			thread_id=202, thread_title="Commits", label="Dev Supergroup",
			delivery_mode="sticker",
		)
		sub_text = await db.add_subscription(
			repo_id, -100556, events="all", transport="telegram",
			label="Text Logs", delivery_mode="text",
		)
		sub_preview = await db.add_subscription(
			repo_id, -100557, events="all", transport="telegram",
			label="Link Chat", delivery_mode="link_preview",
		)
		assert len({sub_photo, sub_sticker, sub_text, sub_preview}) == 4

		titles = await db.get_chat_titles()
		assert titles[-100555] == "Dev Supergroup"
		_, s_photo = await db.get_subscription_by_id(sub_photo)
		masked = mask_subscription_target(s_photo, titles)
		assert "Dev Supergroup" in masked
		assert "#Releases" in masked

		sent_calls: list[tuple[str, dict]] = []

		class MultiFormatBot:
			def __init__(self):
				self._seq = 500

			async def send_photo(self, chat_id: int, photo, **kwargs):
				self._seq += 1
				sent_calls.append(("photo", {"chat_id": chat_id, **kwargs}))
				return SimpleNamespace(message_id=self._seq)

			async def send_sticker(self, chat_id: int, sticker, **kwargs):
				self._seq += 1
				raw = sticker.data if hasattr(sticker, "data") else b""
				sent_calls.append(("sticker", {"chat_id": chat_id, "bytes": raw, **kwargs}))
				return SimpleNamespace(message_id=self._seq)

			async def send_message(self, chat_id: int, text: str, **kwargs):
				self._seq += 1
				sent_calls.append(("text", {"chat_id": chat_id, "text": text, **kwargs}))
				return SimpleNamespace(message_id=self._seq)

		push_ev = PushEvent(
			repository="rislaed/app",
			platform="github",
			branch="main",
			forced=False,
			before_sha="11112222",
			after_sha="33334444",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[
				CommitInfo(
					sha="3333444455556666",
					message="feat: topic routing",
					author=UserInfo("rislaed", "RislaeD", ""),
					files=[FileDiff(path="src/main.py", additions=2, deletions=0, patch="@@ -1 +1 @@\n-a\n+b")],
				)
			],
		)
		tg = TelegramTransport(MultiFormatBot(), db=db)
		dispatcher = NotificationDispatcher(db=db, avatar_cache=AvatarCache(), transports={"telegram": tg})
		receipts = await dispatcher.dispatch(push_ev)
		await dispatcher.close()
		assert len(receipts) == 4

		by_kind = {kind: payload for kind, payload in sent_calls}
		assert by_kind["photo"]["message_thread_id"] == 101
		assert by_kind["photo"].get("reply_markup") is None  # show_buttons=False

		assert by_kind["sticker"]["message_thread_id"] == 202
		webp_raw = by_kind["sticker"]["bytes"]
		assert webp_raw[:4] == b"RIFF" and b"WEBP" in webp_raw[:16]
		img = Image.open(io.BytesIO(webp_raw))
		assert max(img.size) <= 512

		text_call = next(p for k, p in sent_calls if k == "text" and p["chat_id"] == -100556)
		assert "<b>rislaed/app</b>" in text_call["text"]
		assert text_call.get("reply_markup") is None
		assert "<i>" not in text_call["text"]
		assert '<a href="https://github.com/rislaed/app/tree/main">main</a>' in text_call["text"]
		assert '<a href="https://github.com/rislaed/app/commit/3333444455556666">33334444</a>' in text_call["text"]
		assert "<code>" not in text_call["text"]  # No nested <code> inside <a>

		from repositorio.transports import build_event_text_message
		from repositorio.i18n import get_translator

		tr_ru = get_translator("ru")
		for sample_ev in (
			PullRequestEvent(
				repository="rislaed/app", platform="github", action="opened", number=12,
				title="Add clickable tags", source_branch="feat/ui", target_branch="main",
				author=UserInfo("rislaed", "RislaeD", ""),
			),
			CommentEvent(
				repository="rislaed/app", platform="github", context_type="pull_request",
				context_ref="12", context_branch="main", body="Looks clean",
				author=UserInfo("rislaed", "RislaeD", ""), context_title="Add clickable tags",
			),
			ReleaseEvent(
				repository="rislaed/app", platform="github", tag="v1.0.0", name="v1.0.0",
				body="", author=UserInfo("rislaed", "RislaeD", ""),
			),
			CIStatusEvent(
				repository="rislaed/app", platform="github", context_type="commit",
				context_ref="33334444", branch="main", status="success", pipeline_name="CI",
			),
		):
			rendered_txt = build_event_text_message(sample_ev, tr_ru)
			assert "<i>" not in rendered_txt
			assert "<code>" not in rendered_txt
			assert "<a href=" in rendered_txt

		preview_call = next(p for k, p in sent_calls if k == "text" and p["chat_id"] == -100557)
		assert preview_call.get("link_preview_options") is not None

		# Verify png_to_webp_sticker helper scales larger PNG cleanly
		big = Image.new("RGBA", (1200, 400), (10, 20, 30, 255))
		buf = io.BytesIO()
		big.save(buf, format="PNG")
		scaled_webp = png_to_webp_sticker(buf.getvalue())
		scaled_img = Image.open(io.BytesIO(scaled_webp))
		assert max(scaled_img.size) == 512
	finally:
		await db.close()


@pytest.mark.asyncio
async def test_path_filter_layer_and_cli_paths(tmp_path):
	"""Path globs (** / !docs/** / !*.lock) filter push events and update via /paths."""
	from repositorio.commands import branches as branches_cmd
	from repositorio.filters import evaluate_path_filters

	assert evaluate_path_filters("src/core/**", ["src/core/engine/tick.py"]) is True
	assert evaluate_path_filters("src/core/**", ["README.md", "docs/intro.md"]) is False
	assert evaluate_path_filters(
		json.dumps(["*", "!docs/**", "!*.lock", "!locales/**"]),
		["docs/guide.md", "uv.lock", "locales/ru.toml"],
	) is False
	assert evaluate_path_filters(
		json.dumps(["*", "!docs/**", "!*.lock", "!locales/**"]),
		["docs/guide.md", "src/bot.py"],
	) is True

	db = Database(tmp_path / "path_filters.db")
	await db.initialize()
	old_db = branches_cmd._db
	branches_cmd.set_database(db)
	try:
		repo_id = await db.add_repository("github", "org/mono", "h_p", "s_p")
		sub_id = await db.add_subscription(repo_id, -100999, events="all", transport="telegram")

		replies: list[str] = []

		class FakeMsg:
			def __init__(self, text: str):
				self.text = text
				self.chat = SimpleNamespace(id=-100999)

			async def answer(self, text: str, reply_markup=None):
				replies.append(text)

		await branches_cmd.cmd_paths(FakeMsg(f"/paths #{sub_id} src/core/** !docs/**"))
		_, updated_sub = await db.get_subscription_by_id(sub_id)
		assert json.loads(updated_sub.path_filter) == ["src/core/**", "!docs/**"]
		assert replies and "src/core/**" in replies[-1]

		sent: list[int] = []

		class DummyBot:
			async def send_photo(self, chat_id: int, photo, **kwargs):
				sent.append(chat_id)
				return SimpleNamespace(message_id=1)

		dispatcher = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={"telegram": TelegramTransport(DummyBot(), db=db)},
		)
		docs_push = PushEvent(
			repository="org/mono",
			platform="github",
			branch="main",
			forced=False,
			before_sha="1111",
			after_sha="2222",
			sender=UserInfo("alice", "Alice", ""),
			commits=[CommitInfo(sha="2222", message="docs", author=UserInfo("alice", "Alice", ""), files=[FileDiff(path="docs/a.md")])],
		)
		core_push = PushEvent(
			repository="org/mono",
			platform="github",
			branch="main",
			forced=False,
			before_sha="2222",
			after_sha="3333",
			sender=UserInfo("alice", "Alice", ""),
			commits=[CommitInfo(sha="3333", message="core", author=UserInfo("alice", "Alice", ""), files=[FileDiff(path="src/core/x.py")])],
		)
		await dispatcher.dispatch(docs_push)
		assert sent == []
		await dispatcher.dispatch(core_push)
		assert sent == [-100999]
		await dispatcher.close()
	finally:
		branches_cmd.set_database(old_db)
		await db.close()


@pytest.mark.asyncio
async def test_smart_silent_mode_and_user_mappings(tmp_path):
	"""Smart disable_notification + git_login -> @telegram pings on reviewers/@mentions/CI fail."""
	from repositorio.commands import settings as settings_cmd

	db = Database(tmp_path / "smart_pings.db")
	await db.initialize()
	old_db = settings_cmd._db
	settings_cmd.set_database(db)
	try:
		repo_id = await db.add_repository("github", "team/core", "h_s", "s_s")
		await db.add_subscription(
			repo_id, -100777, events="all", transport="telegram", silent_mode="smart",
		)

		tr = get_translator("ru")
		out = await settings_cmd._apply_usermap_tokens(db, tr, ["alice", "alice_tg", "bob", "@bob_tg"])
		assert len(out) == 2
		assert len(await db.list_user_mappings()) == 2

		sent: list[dict] = []

		class PingBot:
			def __init__(self):
				self._seq = 10

			async def send_photo(self, chat_id: int, photo, **kwargs):
				self._seq += 1
				sent.append({"chat_id": chat_id, **kwargs})
				return SimpleNamespace(message_id=self._seq)

		dispatcher = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={"telegram": TelegramTransport(PingBot(), db=db)},
		)

		# 1. Normal feature push -> silent (True), no caption ping
		await dispatcher.dispatch(PushEvent(
			repository="team/core",
			platform="github",
			branch="feat/ui",
			forced=False,
			before_sha="111",
			after_sha="222",
			sender=UserInfo("dev", "Dev", ""),
			commits=[CommitInfo(sha="222", message="wip", author=UserInfo("dev", "Dev", ""))],
		))
		assert sent[-1]["disable_notification"] is True
		assert sent[-1].get("caption") is None

		# 2. PR review requested for mapped login `alice` -> @alice_tg ping & loud (False)
		await dispatcher.dispatch(PullRequestEvent(
			repository="team/core",
			platform="github",
			action="review_requested",
			number=42,
			title="Review me",
			source_branch="feat/ui",
			target_branch="main",
			author=UserInfo("dev", "Dev", ""),
			draft=True,
			requested_reviewers=["alice"],
		))
		assert not sent[-1].get("disable_notification")
		assert "@alice_tg" in sent[-1]["caption"]

		# 3. CI failure in main triggered by `bob` -> @bob_tg ping & loud (False)
		await dispatcher.dispatch(CIStatusEvent(
			repository="team/core",
			platform="github",
			context_type="commit",
			context_ref="deadbeef1111",
			branch="main",
			status="failure",
			pipeline_name="Tests",
			trigger_actor="bob",
		))
		assert not sent[-1].get("disable_notification")
		assert "@bob_tg" in sent[-1]["caption"]

		# 4. Comment mentioning @alice -> @alice_tg ping & loud
		await dispatcher.dispatch(CommentEvent(
			repository="team/core",
			platform="github",
			context_type="commit",
			context_ref="deadbeef1111",
			context_branch="main",
			body="cc @alice check this",
			author=UserInfo("dev", "Dev", ""),
		))
		assert not sent[-1].get("disable_notification")
		assert "@alice_tg" in sent[-1]["caption"]

		await dispatcher.close()
	finally:
		settings_cmd.set_database(old_db)
		await db.close()


@pytest.mark.asyncio
async def test_diff_pager_pin_dry_run_and_last_webhook(tmp_path):
	"""Multi-file diff pager (prev/next), pin cancel auto-collapse, last_webhook_at & cfg:test."""
	from repositorio.commands import settings as settings_cmd
	from repositorio.transports import (
		DIFF_NEXT_CALLBACK_DATA,
		DIFF_PIN_CALLBACK_DATA,
		DIFF_PREV_CALLBACK_DATA,
		PreviewStore,
	)

	db = Database(tmp_path / "pager_and_dryrun.db")
	await db.initialize()
	old_db, old_disp = settings_cmd._db, settings_cmd._dispatcher
	try:
		repo_id = await db.add_repository("github", "rislaed/pager", "h_pg", "s_pg")
		await db.add_subscription(repo_id, -100333, events="all", transport="telegram")
		await db.touch_repository_webhook(repo_id)
		repo = await db.get_repository_by_id(repo_id)
		assert repo.last_webhook_at is not None

		edits: list[dict] = []
		sent_photos: list[int] = []

		class PagerBot:
			def __init__(self):
				self._seq = 800

			async def send_photo(self, chat_id: int, photo, reply_markup=None, **kwargs):
				self._seq += 1
				sent_photos.append(self._seq)
				return SimpleNamespace(message_id=self._seq)

			async def edit_message_media(self, chat_id: int, message_id: int, media, reply_markup=None):
				edits.append({"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup})

			async def edit_message_reply_markup(self, chat_id: int, message_id: int, reply_markup=None):
				edits.append({"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup})

		store = PreviewStore(db=db)
		ctrl = SingleDiffController(auto_collapse_seconds=0.05, preview_store=store, db=db)
		bot = PagerBot()
		tg = TelegramTransport(bot, diff_controller=ctrl, preview_store=store, db=db)
		dispatcher = NotificationDispatcher(db=db, avatar_cache=AvatarCache(), transports={"telegram": tg})

		# View detail includes timestamp and test delivery button
		text, markup = await settings_cmd.build_repo_detail_view(db, repo, get_translator("ru"))
		assert "Последний вебхук" in text
		cb_datas = [b.callback_data for row in markup.inline_keyboard for b in row]
		assert f"cfg:test:{repo_id}" in cb_datas

		# Dry-run test delivery callback
		settings_cmd.set_database(db)
		settings_cmd.set_dispatcher(dispatcher)
		answers: list[str] = []

		class FakeCb:
			data = f"cfg:test:{repo_id}"
			message = None
			from_user = SimpleNamespace(id=1)

			async def answer(self, text: str = "", show_alert: bool = False):
				answers.append(text)

		await settings_cmd._handle_test_delivery_callback(FakeCb(), ["cfg", "test", str(repo_id)], get_translator("ru"))
		assert len(sent_photos) == 1
		assert "1" in answers[-1]

		# Multi-file push for pager + pin test
		multi_push = PushEvent(
			repository="rislaed/pager",
			platform="github",
			branch="main",
			forced=False,
			before_sha="111",
			after_sha="999",
			sender=UserInfo("rislaed", "RislaeD", ""),
			commits=[
				CommitInfo(
					sha="999988887777",
					message="two files changed",
					author=UserInfo("rislaed", "RislaeD", ""),
					files=[
						FileDiff(path="a.py", additions=1, deletions=0, patch="@@ -1 +1 @@\n-x\n+y"),
						FileDiff(path="b.py", additions=1, deletions=0, patch="@@ -1 +1 @@\n-m\n+n"),
					],
				)
			],
		)
		receipts = await dispatcher.dispatch(multi_push)
		msg_id = receipts[0].message_id

		await ctrl.toggle(bot, -100333, msg_id)
		row2 = edits[-1]["reply_markup"].inline_keyboard[1]
		row2_cbs = [b.callback_data for b in row2]
		assert DIFF_PREV_CALLBACK_DATA in row2_cbs
		assert DIFF_NEXT_CALLBACK_DATA in row2_cbs
		assert DIFF_PIN_CALLBACK_DATA in row2_cbs
		assert row2[1].text == "1/2"

		await ctrl.handle_action(bot, -100333, msg_id, "next")
		assert edits[-1]["reply_markup"].inline_keyboard[1][1].text == "2/2"

		# Pin cancels auto-collapse timer!
		edits_before_sleep = len(edits)
		await ctrl.handle_action(bot, -100333, msg_id, "pin")
		await asyncio.sleep(0.08)
		assert len(edits) == edits_before_sleep + 1  # only the pin redraw, NO auto-collapse!

		await ctrl.close()
		await dispatcher.close()
	finally:
		settings_cmd.set_database(old_db)
		settings_cmd.set_dispatcher(old_disp)
		await db.close()


def test_ci_canceled_draft_pr_prerelease_and_ru_plurals():
	"""Canceled CI, Draft PR, Pre-release detection, and fixed Russian pluralization."""
	gl_ci = parse_gitlab_event("Pipeline Hook", {
		"project": {"path_with_namespace": "team/core"},
		"user": {"username": "alice", "name": "Alice", "avatar_url": ""},
		"object_attributes": {
			"id": 99,
			"ref": "main",
			"sha": "abcd1234",
			"status": "canceled",
		},
	})
	assert gl_ci.status == "canceled"
	assert gl_ci.trigger_actor == "alice"

	gh_ci = parse_github_event("workflow_run", {
		"action": "completed",
		"repository": {"full_name": "team/core"},
		"sender": {"login": "bob", "avatar_url": ""},
		"workflow_run": {
			"name": "Lint",
			"conclusion": "cancelled",
			"head_sha": "abcd1234",
			"head_branch": "main",
			"triggering_actor": {"login": "bob"},
		},
	})
	assert gh_ci.status == "canceled"
	assert gh_ci.trigger_actor == "bob"

	gh_pr = parse_github_event("pull_request", {
		"action": "review_requested",
		"repository": {"full_name": "team/core"},
		"requested_reviewer": {"login": "alice"},
		"pull_request": {
			"number": 7,
			"title": "WIP stuff",
			"draft": True,
			"user": {"login": "bob", "avatar_url": ""},
			"head": {"ref": "feat/x"},
			"base": {"ref": "main"},
			"requested_reviewers": [{"login": "alice"}],
		},
	})
	assert gh_pr.draft is True
	assert gh_pr.action == "review_requested"
	assert "alice" in gh_pr.requested_reviewers

	gl_rel = parse_gitlab_event("Release Hook", {
		"action": "create",
		"project": {"path_with_namespace": "team/core"},
		"tag": "v2.0.0-rc.1",
		"name": "v2.0.0-rc.1",
		"description": "Release candidate",
		"upcoming_release": True,
		"commit": {"id": "1234abcd", "author": {"name": "Alice", "email": ""}},
	})
	assert isinstance(gl_rel, ReleaseEvent)
	assert gl_rel.prerelease is True

	tr_ru = get_translator("ru")
	assert tr_ru.plural("binding", 4) == "4 привязки"
	assert tr_ru.plural("rule", 1) == "1 правило"
	assert tr_ru.t("bot.filter_btn_add_rule") == "✏️ Правило / !"



@pytest.mark.asyncio
async def test_per_binding_lang_card_size_telegram_ui_and_plain_toasts(tmp_path):
	"""Language & card_size live per binding (not globally), UI follows Telegram user language, and toasts strip HTML."""
	import aiosqlite
	import io
	from PIL import Image
	from repositorio.commands import branches as branches_cmd, filters_ui, settings as settings_cmd
	from repositorio.events import CommitInfo, PushEvent, UserInfo
	from repositorio.i18n import get_translator, resolve_telegram_language
	from repositorio.transports import NotificationDispatcher, SentNotification
	from repositorio.utils.avatars import AvatarCache
	from repositorio.utils.text import strip_telegram_html

	assert strip_telegram_html("✅ Язык переключён на 🇷🇺 Русский (<code>ru</code>)") == "✅ Язык переключён на 🇷🇺 Русский (ru)"
	assert resolve_telegram_language(SimpleNamespace(from_user=SimpleNamespace(language_code="ru-RU"))) == "ru"
	assert resolve_telegram_language(SimpleNamespace(from_user=SimpleNamespace(language_code="fr-FR"))) == "en"

	# Verify legacy settings backfill when migrating an older subscriptions table
	legacy_path = tmp_path / "legacy.db"
	async with aiosqlite.connect(legacy_path) as raw_conn:
		await raw_conn.executescript("""
			CREATE TABLE repositories (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				platform TEXT NOT NULL,
				full_name TEXT NOT NULL,
				webhook_id TEXT,
				webhook_secret TEXT NOT NULL
			);
			CREATE TABLE subscriptions (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				repo_id INTEGER NOT NULL,
				transport TEXT NOT NULL DEFAULT 'telegram',
				target TEXT NOT NULL,
				label TEXT NOT NULL DEFAULT '',
				events TEXT NOT NULL DEFAULT 'all',
				branch_filter TEXT NOT NULL DEFAULT '*'
			);
			CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
			INSERT INTO settings (key, value) VALUES ('language', 'ru'), ('card_size', '3:1');
			INSERT INTO repositories (platform, full_name, webhook_id, webhook_secret) VALUES ('github', 'org/legacy', '1', 'sec');
			INSERT INTO subscriptions (repo_id, transport, target) VALUES (1, 'telegram', '-100555');
		""")
		await raw_conn.commit()
	legacy_db = Database(legacy_path)
	await legacy_db.initialize()
	try:
		migrated_subs = await legacy_db.get_subscriptions_for_repo("org/legacy")
		assert len(migrated_subs) == 1
		assert migrated_subs[0].lang == "ru"
		assert migrated_subs[0].card_size == "3:1"
	finally:
		await legacy_db.close()

	db = Database(tmp_path / "per_binding.db")
	await db.initialize()
	old_settings_db = settings_cmd._db
	old_branches_db = branches_cmd._db
	settings_cmd.set_database(db)
	branches_cmd.set_database(db)
	try:
		repo_id = await db.add_repository("github", "org/multi", "w1", "sec")
		tg_id = await db.add_subscription(repo_id, -100111, transport="telegram")
		dc_id = await db.add_subscription(
			repo_id, "https://discord.com/api/webhooks/111/tok", transport="discord",
		)

		tg_pair = await db.get_subscription_by_id(tg_id)
		dc_pair = await db.get_subscription_by_id(dc_id)
		assert tg_pair is not None and dc_pair is not None
		assert tg_pair[1].lang == "en" and tg_pair[1].card_size == "auto"
		assert dc_pair[1].lang == "en" and dc_pair[1].card_size == "auto"

		edits = []
		answers = []
		msg_replies = []

		class FakeMsg:
			chat = SimpleNamespace(id=2085149796)
			from_user = SimpleNamespace(id=2085149796, language_code="ru")

			async def edit_text(self, text: str, reply_markup=None):
				edits.append((text, reply_markup))

			async def answer(self, text: str, **kwargs):
				msg_replies.append(text)

		class FakeCb:
			def __init__(self, data: str, lang_code: str = "ru"):
				self.data = data
				self.message = FakeMsg()
				self.from_user = SimpleNamespace(id=2085149796, language_code=lang_code)

			async def answer(self, text: str = "", show_alert: bool = False):
				answers.append((text, show_alert))

		# Home /settings menu no longer exposes global set_lang or cfg:cardsize
		await settings_cmd.cb_settings_navigation(FakeCb("cfg:home", "ru"))
		home_text, home_markup = edits[-1]
		home_cbs = [b.callback_data for r in home_markup.inline_keyboard for b in r]
		assert "Настройки Repositorio" in home_text
		assert "cfg:cardsize" not in home_cbs
		assert not any((cb or "").startswith("set_lang:") for cb in home_cbs)

		# English user opens same home menu and gets English UI via Telegram language_code (and plain-text buttons)
		await settings_cmd.cb_settings_navigation(FakeCb("cfg:home", "en"))
		en_home_text, en_home_markup = edits[-1]
		assert "Repositorio Settings" in en_home_text
		for row in en_home_markup.inline_keyboard:
			for btn in row:
				assert "&amp;" not in btn.text
				assert "&lt;" not in btn.text
				assert "&gt;" not in btn.text

		# Per-binding card_size & language cycling works on both Telegram and Discord bindings
		for expected in ("4:1", "3:1", "tail", "2:1", "16:9", "auto"):
			await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:csz:{dc_id}", "ru"))
			pair_now = await db.get_subscription_by_id(dc_id)
			assert pair_now is not None and pair_now[1].card_size == expected
		await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:csz:{dc_id}", "ru"))  # -> 4:1
		await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:lng:{tg_id}", "ru"))  # en -> ru
		tg_after = (await db.get_subscription_by_id(tg_id))[1]
		dc_after = (await db.get_subscription_by_id(dc_id))[1]
		assert tg_after.lang == "ru" and tg_after.card_size == "auto"
		assert dc_after.lang == "en" and dc_after.card_size == "4:1"

		# Usermap deletion toast strips <code> HTML tags
		await db.set_user_mapping("alice", "@alice_tg")
		await settings_cmd.cb_settings_navigation(FakeCb("cfg:umap:del:0", "ru"))
		assert "<code>" not in answers[-1][0]
		assert "alice" in answers[-1][0]

		# CLI /lang updates a specific binding
		class FakeCmdMsg(FakeMsg):
			text = f"/lang #{dc_id} ru"
		await branches_cmd.cmd_lang(FakeCmdMsg())
		assert (await db.get_subscription_by_id(dc_id))[1].lang == "ru"
		await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:lng:{dc_id}", "ru"))  # back to en

		# Multi-binding dispatch renders each binding with its own lang & card_size
		await db.update_subscription_card_size_by_id(tg_id, "tail")  # tg: ru + tail
		await db.update_subscription_card_size_by_id(dc_id, "auto")  # dc: en + auto
		delivered_specs: list[tuple[str, str, str, int, int]] = []

		class DummyTransport:
			def __init__(self, name: str):
				self.name = name
				self.last_error = None

			async def send_photo(self, sub, image_bytes, event, avatars, tr_arg, tail_seed, **kwargs):
				with Image.open(io.BytesIO(image_bytes)) as im:
					delivered_specs.append((self.name, tr_arg.lang, kwargs.get("min_size_mode", ""), im.width, im.height))
				return SentNotification(transport=self.name, target=sub.target, message_id="1")

			async def edit_photo(self, receipt, image_bytes, event, tr_arg):
				pass

		disp = NotificationDispatcher(
			db=db,
			avatar_cache=AvatarCache(),
			transports={"telegram": DummyTransport("telegram"), "discord": DummyTransport("discord")},
		)
		event = PushEvent(
			repository="org/multi", platform="github", branch="main", forced=False,
			before_sha="0" * 40, after_sha="1" * 40,
			commits=[CommitInfo(sha="1" * 40, message="short commit", author=UserInfo("alice", "Alice", ""))],
			sender=UserInfo("alice", "Alice", ""),
		)
		receipts = await disp.dispatch(event)
		assert len(receipts) == 2
		by_name = {name: (lang_v, sz_v, w, h) for name, lang_v, sz_v, w, h in delivered_specs}
		assert by_name["telegram"][0] == "ru" and by_name["telegram"][1] == "tail"
		assert by_name["discord"][0] == "en" and by_name["discord"][1] == "auto"
		assert by_name["discord"][3] < by_name["telegram"][3]

		# Batch edit updates language and card_size uniformly across all selected bindings
		filters_ui.set_batch_session(2085149796, 2085149796, "cfg", [tg_id, dc_id], back_cb="cfg:repos")
		await settings_cmd.cb_settings_navigation(FakeCb("cfg:m:lng", "ru"))  # first is tg (ru) -> cycles to en
		await settings_cmd.cb_settings_navigation(FakeCb("cfg:m:csz", "ru"))  # first is tg (tail) -> cycles to 2:1
		assert (await db.get_subscription_by_id(tg_id))[1].lang == "en"
		assert (await db.get_subscription_by_id(dc_id))[1].lang == "en"
		assert (await db.get_subscription_by_id(tg_id))[1].card_size == "2:1"
		assert (await db.get_subscription_by_id(dc_id))[1].card_size == "2:1"
	finally:
		filters_ui.clear_ui_state()
		settings_cmd.set_database(old_settings_db)
		branches_cmd.set_database(old_branches_db)
		await db.close()


@pytest.mark.asyncio
async def test_per_binding_test_delivery_and_discord_error_reporting(tmp_path):
	"""Single-binding Test Delivery works for Telegram/Discord and surfaces Discord HTTP errors."""
	from types import SimpleNamespace
	import aiohttp

	from repositorio.commands import filters_ui
	from repositorio.commands import settings as settings_cmd
	from repositorio.i18n import get_translator
	from repositorio.transports import DiscordTransport, NotificationDispatcher
	from repositorio.utils.avatars import AvatarCache

	db = Database(tmp_path / "subtest.db")
	await db.initialize()
	tr = get_translator("ru")

	repo_id = await db.add_repository("github", "org/demo", "h_demo", "sec")
	repo = await db.get_repository_by_id(repo_id)
	assert repo is not None
	tg_sub_id = await db.add_subscription(repo.id, -100111, events="all", transport="telegram")
	dc_sub_id = await db.add_subscription(
		repo.id,
		"https://discord.com/api/webhooks/111222333/secret-token",
		events='["release"]',
		branch_filter='["master"]',
		transport="discord",
	)
	tg_pair = await db.get_subscription_by_id(tg_sub_id)
	dc_pair = await db.get_subscription_by_id(dc_sub_id)
	assert tg_pair is not None and dc_pair is not None
	_, tg_sub = tg_pair
	_, dc_sub = dc_pair

	# Both Telegram and Discord detail views expose per-binding subtest button
	_, tg_markup = filters_ui.build_binding_detail_view(repo, tg_sub, tr, prefix="cfg")
	_, dc_markup = filters_ui.build_binding_detail_view(repo, dc_sub, tr, prefix="grpcfg")
	tg_cbs = [b.callback_data for r in tg_markup.inline_keyboard for b in r]
	dc_cbs = [b.callback_data for r in dc_markup.inline_keyboard for b in r]
	assert f"cfg:subtest:{tg_sub.id}" in tg_cbs
	assert f"grpcfg:subtest:{dc_sub.id}" in dc_cbs

	discord_calls: list[tuple[str, str]] = []
	discord_mode = {"status": 200, "body": '{"id":"999"}', "raise_network": False}

	class FakeDiscordSession:
		def request(self, method: str, url: str, **kwargs):
			discord_calls.append((method, url))
			if discord_mode["raise_network"]:
				raise aiohttp.ClientConnectionError("proxy tunnel refused")

			class _Resp:
				status = discord_mode["status"]
				headers = {}

				async def json(self):
					return {"id": "999"}

				async def text(self):
					return "Forbidden by Cloudflare 1010" if self.status == 403 else ""

				async def __aenter__(self):
					return self

				async def __aexit__(self, *args):
					return False

			return _Resp()

	class DummyTgTransport:
		name = "telegram"
		last_error = None

		async def send_photo(self, sub, image_bytes, event, avatars, tr_arg, tail_seed, **kwargs):
			return SimpleNamespace(transport="telegram", target=sub.target, message_id="10")

		async def edit_photo(self, receipt, image_bytes, event, tr_arg):
			pass

	avatar_cache = AvatarCache()
	discord_transport = DiscordTransport(session=FakeDiscordSession(), proxy="")
	dispatcher = NotificationDispatcher(
		db=db,
		avatar_cache=avatar_cache,
		transports={"telegram": DummyTgTransport(), "discord": discord_transport},
	)

	old_settings_db = settings_cmd._db
	old_settings_disp = settings_cmd._dispatcher
	old_filters_disp = filters_ui._dispatcher
	settings_cmd.set_database(db)
	settings_cmd.set_dispatcher(dispatcher)
	filters_ui.set_dispatcher(dispatcher)

	try:
		answers: list[tuple[str, bool]] = []

		class FakeMsg:
			chat = SimpleNamespace(id=2085149796)
			from_user = SimpleNamespace(id=2085149796, language_code="ru")

			async def answer(self, text: str, **kwargs):
				answers.append((text, False))

		class FakeCb:
			def __init__(self, data: str):
				self.data = data
				self.message = FakeMsg()
				self.from_user = SimpleNamespace(id=2085149796, language_code="ru")

			async def answer(self, text: str = "", show_alert: bool = False):
				answers.append((text, show_alert))

		# 1. Single-binding Discord subtest succeeds even with release-only + master filter
		handled = await filters_ui.handle_filter_callback(FakeCb(f"cfg:subtest:{dc_sub.id}"), db, tr, prefix="cfg")
		assert handled is True
		assert len(discord_calls) == 1
		assert f"#{dc_sub.id}" in answers[-1][0]
		assert "выполнен" in answers[-1][0]

		# 2. Discord HTTP 403 reports explicit error on single-binding subtest instead of 'filtered'
		discord_mode["status"] = 403
		await filters_ui.handle_filter_callback(FakeCb(f"cfg:subtest:{dc_sub.id}"), db, tr, prefix="cfg")
		assert "403" in answers[-1][0]
		assert "отфильтровала" not in answers[-1][0]

		# 3. Repo-wide cfg:test surfaces network error when a matched Discord subscription fails
		await db.update_subscription_events_by_id(dc_sub.id, "all")
		await db.update_subscription_branches_by_id(dc_sub.id, "*")
		discord_mode["raise_network"] = True
		await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:test:{repo.id}"))
		assert "ClientConnectionError" in answers[-1][0]
		assert "отфильтровали" not in answers[-1][0]
	finally:
		settings_cmd.set_database(old_settings_db)
		settings_cmd.set_dispatcher(old_settings_disp)
		filters_ui.set_dispatcher(old_filters_disp)
		filters_ui.clear_ui_state()
		await db.close()


@pytest.mark.asyncio
async def test_preview_store_size_limit_compression_and_routes(tmp_path):
	"""PREVIEW_MAX_KB compresses OpenGraph previews under byte limit (WebP/JPEG) and updates routes."""
	from aiohttp.test_utils import TestClient, TestServer
	from repositorio.renderer import render_event
	from repositorio.server import create_webhook_app
	from repositorio.transports import NotificationDispatcher, PreviewStore, detect_preview_image_meta
	from repositorio.utils.avatars import AvatarCache

	ev = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="main",
		forced=False,
		before_sha="0" * 40,
		after_sha="deadbeef12345678",
		sender=UserInfo("dry-run", "Dry-Run Test", ""),
		commits=[
			CommitInfo(
				sha="deadbeef12345678",
				message="test: size-capped preview",
				author=UserInfo("dry-run", "Dry-Run Test", ""),
				files=[FileDiff(path="README.md", additions=1, deletions=0, patch="@@ -1 +1 @@\n+x")],
			)
		],
	)
	raw_png = render_event(ev, {}, lang="ru", min_size_mode="2:1")
	assert len(raw_png) > 16 * 1024

	db = Database(tmp_path / "preview_cap.db")
	await db.initialize()
	try:
		# 1. Auto mode with 16 KB cap selects WebP <= 16384 bytes
		store_webp = PreviewStore(
			db=db,
			base_url="https://repositorio.inner-core.org",
			max_preview_bytes=16 * 1024,
			preview_format="auto",
		)
		tok_webp = await store_webp.put_async(raw_png, title="WebP Cap")
		entry_webp = await store_webp.get_async(tok_webp)
		assert entry_webp is not None
		assert len(entry_webp.image_bytes) <= 16 * 1024
		mime_w, ext_w, w_w, h_w = detect_preview_image_meta(entry_webp.image_bytes)
		assert (mime_w, ext_w) == ("image/webp", "webp")
		assert w_w is not None and h_w is not None
		assert store_webp.build_image_url(tok_webp).endswith(f"/p/{tok_webp}.webp")

		disp = NotificationDispatcher(db=db, avatar_cache=AvatarCache(), transports={})
		app_webp = create_webhook_app(db, disp, preview_store=store_webp)
		async with TestClient(TestServer(app_webp)) as client:
			page = await client.get(f"/p/{tok_webp}", headers={"User-Agent": "TelegramBot (like TwitterBot)"})
			assert page.status == 200
			html_w = await page.text()
			assert f"/p/{tok_webp}.webp" in html_w
			assert '<meta property="og:image:type" content="image/webp">' in html_w
			img_r = await client.get(f"/p/{tok_webp}.webp")
			assert img_r.status == 200
			assert img_r.content_type == "image/webp"
			assert len(await img_r.read()) <= 16 * 1024

		# 2. Explicit JPEG mode with 16 KB cap selects JPEG <= 16384 bytes
		store_jpg = PreviewStore(
			db=db,
			base_url="https://repositorio.inner-core.org",
			max_preview_bytes=16 * 1024,
			preview_format="jpeg",
		)
		tok_jpg = await store_jpg.put_async(raw_png, title="JPEG Cap")
		entry_jpg = await store_jpg.get_async(tok_jpg)
		assert entry_jpg is not None
		assert len(entry_jpg.image_bytes) <= 16 * 1024
		mime_j, ext_j, _, _ = detect_preview_image_meta(entry_jpg.image_bytes)
		assert (mime_j, ext_j) == ("image/jpeg", "jpg")

		app_jpg = create_webhook_app(db, disp, preview_store=store_jpg)
		async with TestClient(TestServer(app_jpg)) as client:
			page = await client.get(f"/p/{tok_jpg}", headers={"User-Agent": "TelegramBot (like TwitterBot)"})
			html_j = await page.text()
			assert f"/p/{tok_jpg}.jpg" in html_j
			assert '<meta property="og:image:type" content="image/jpeg">' in html_j
			img_r = await client.get(f"/p/{tok_jpg}.jpg")
			assert img_r.status == 200
			assert img_r.content_type == "image/jpeg"
		await disp.close()
	finally:
		await db.close()


@pytest.mark.asyncio
async def test_compact_ui_layouts_and_repo_delete_flow(tmp_path):
	"""Compact row layouts, brighter symbols, no gear/check clutter, and repo delete with confirmation."""
	from aiogram.enums import ChatType
	from repositorio.commands import filters_ui, settings as settings_cmd
	from repositorio.i18n import Translator

	db = Database(tmp_path / "ui_compact.db")
	await db.initialize()
	old_db = settings_cmd._db
	settings_cmd.set_database(db)
	filters_ui.clear_ui_state()
	try:
		repo_id = await db.add_repository("github", "rislaed/repositorio", "42", "sec")
		sub_id = await db.add_subscription(repo_id, -100123456, events="all", label="Main Chat")
		tr_ru = Translator("ru")
		tr_en = Translator("en")

		# 0. Home view omits redundant Repositories/Bindings counts already shown on the button
		home_text, _ = settings_cmd.build_settings_home_view("en", repo_count=1, sub_count=4, group_count=1)
		assert "Repositories:" not in home_text and "Bindings:" not in home_text

		# 1. Repos menu: no "✅ " prefix on repo, 2-col [Multi | Manual], footer [From account | Back]
		_, repos_markup = await settings_cmd.build_repos_menu_view(db, tr_ru, chat_id=10, user_id=2085149796)
		repos_rows = repos_markup.inline_keyboard
		assert any(b.text == "repositorio" for r in repos_rows for b in r)
		assert not any(b.text.startswith("✅ ") for r in repos_rows for b in r)
		assert [b.callback_data for b in repos_rows[-2]] == ["cfg:rb:ms:0:0", "cfg:manual:open"]
		assert [b.callback_data for b in repos_rows[-1]] == ["cfg:add:open", "cfg:home"]
		assert repos_rows[-1][0].text.startswith("📥 ")

		# 2. Repo detail: no "⚙️ ", no Edit all, compact 3-row footer including Delete
		repo = await db.get_repository_by_id(repo_id)
		assert repo is not None
		_, repo_markup = await settings_cmd.build_repo_detail_view(db, repo, tr_ru)
		repo_rows = repo_markup.inline_keyboard
		assert not any(b.text.startswith("⚙️ ") for r in repo_rows for b in r)
		assert not any("repo_batch" in (b.callback_data or "") for r in repo_rows for b in r)
		assert [b.callback_data for b in repo_rows[-3]] == [f"cfg:bind_here:{repo_id}", f"cfg:bm:repo:{repo_id}"]
		assert [b.callback_data for b in repo_rows[-2]] == [f"cfg:grpnew:{repo_id}", f"cfg:hookinfo:{repo_id}"]
		assert [b.callback_data for b in repo_rows[-1]] == [f"cfg:repodelask:{repo_id}", f"cfg:test:{repo_id}", "cfg:repos"]

		# 3. Single binding: [Events|Branches], [Users|Paths], [Topic|Configure], [Unbind|Test|Back] + 2-col options submenu
		_, sub = await db.get_subscription_by_id(sub_id)
		for tr in (tr_ru, tr_en):
			sub_text, sub_markup = filters_ui.build_binding_detail_view(repo, sub, tr, prefix="cfg")
			sub_rows = sub_markup.inline_keyboard
			assert "Min size:" not in sub_text and "Мин. размер:" not in sub_text
			assert '<a href="https://github.com/rislaed/repositorio">rislaed/repositorio</a>' in sub_text
			assert [b.callback_data for b in sub_rows[0]] == [f"cfg:evs:{sub_id}", f"cfg:brs:{sub_id}:0"]
			assert [b.callback_data for b in sub_rows[1]] == [f"cfg:usrs:{sub_id}:0", f"cfg:pts:{sub_id}:0"]
			assert [b.callback_data for b in sub_rows[2]] == [f"cfg:thr:{sub_id}", f"cfg:opts:{sub_id}"]
			assert [b.callback_data for b in sub_rows[3]] == [f"cfg:delask:{sub_id}", f"cfg:subtest:{sub_id}", f"cfg:repo:{repo_id}"]

			_, ev_markup = filters_ui.build_binding_events_view(repo, sub, tr, prefix="cfg")
			assert [b.callback_data for b in ev_markup.inline_keyboard[-1]] == [f"cfg:sub:{sub_id}"]

			opts_text, opts_markup = filters_ui.build_binding_options_view(repo, sub, tr, prefix="cfg")
			assert "\n" not in opts_text
			opt_rows = opts_markup.inline_keyboard
			assert [b.callback_data for b in opt_rows[0]] == [f"cfg:fmt:{sub_id}", f"cfg:csz:{sub_id}"]
			assert [b.callback_data for b in opt_rows[1]] == [f"cfg:diff:{sub_id}", f"cfg:btns:{sub_id}"]
			assert [b.callback_data for b in opt_rows[2]] == [f"cfg:sil:{sub_id}", f"cfg:lng:{sub_id}"]
			assert [b.callback_data for b in opt_rows[3]] == [f"cfg:pgs:{sub_id}"]
			assert [b.callback_data for b in opt_rows[4]] == [f"cfg:sub:{sub_id}"]
			assert all(len(r) == 2 for r in opt_rows[:3])
			assert ":" in opt_rows[0][0].text and ":" in opt_rows[0][1].text
			assert ":" in opt_rows[1][0].text and ":" in opt_rows[1][1].text
			assert ":" in opt_rows[2][0].text and ":" in opt_rows[2][1].text

		# 4. Groups, Group Detail (1-row [Multi | Unlink | Back] and clean repo buttons without ✅/🔗) & Usermap
		await db.upsert_linked_group(-100123456, "Main Chat", "supergroup")
		_, grp_markup = await settings_cmd.build_groups_menu_view(db, tr_ru)
		assert [b.callback_data for b in grp_markup.inline_keyboard[-1]] == ["cfg:grpnew", "cfg:home"]
		gd_text, grp_detail_markup = await settings_cmd.build_group_detail_view(db, -100123456, tr_en, dm_chat_id=10, user_id=2085149796)
		assert grp_detail_markup is not None
		gd_rows = grp_detail_markup.inline_keyboard
		assert '<a href="https://github.com/rislaed"><b>rislaed</b></a>' in gd_text
		assert '<a href="https://github.com/rislaed/repositorio">repositorio</a>' in gd_text
		assert any(b.text == "repositorio" for r in gd_rows for b in r)
		assert not any(b.text.startswith(("✅ ", "🔗 ")) for r in gd_rows for b in r)
		assert [b.callback_data for b in gd_rows[-1]] == ["cfg:grb:ms:0:0", "cfg:grp_unlink:-100123456", "cfg:groups"]
		_, map_markup = await settings_cmd.build_usermap_view(db, tr_ru)
		assert [b.callback_data for b in map_markup.inline_keyboard[-1]] == ["cfg:umap:in", "cfg:home"]

		# 5. Multi-binding selection switches All -> None without spawning an extra Clear button
		_, bm_markup = await settings_cmd.build_bindings_multiselect_view(db, tr_ru, chat_id=10, user_id=2085149796)
		bm_rows = bm_markup.inline_keyboard
		assert any(b.text.startswith("⬜ ") for r in bm_rows for b in r)
		assert [b.callback_data for b in bm_rows[-1]] == ["cfg:bm:all:0", "cfg:home"]
		assert bm_rows[-1][0].text == tr_ru.t("bot.browser_btn_all_here")

		bm_state = settings_cmd.get_browser_state(10, 2085149796, "cfg_bms")
		bm_state.selected_repo_ids.add(sub_id)
		_, bm_sel_markup = await settings_cmd.build_bindings_multiselect_view(db, tr_ru, chat_id=10, user_id=2085149796)
		assert [b.callback_data for b in bm_sel_markup.inline_keyboard[-1]] == ["cfg:bm:all:0", "cfg:bm:go", "cfg:home"]
		assert bm_sel_markup.inline_keyboard[-1][0].text == tr_ru.t("bot.browser_btn_none_here")
		assert bm_sel_markup.inline_keyboard[-1][0].text.startswith("❌ ")

		# 6. Delete repo confirmation & confirm callback removes repo from DB
		edits = []
		answers = []

		class FakeMsg:
			chat = SimpleNamespace(id=10, type=ChatType.PRIVATE)
			from_user = SimpleNamespace(id=2085149796, language_code="ru")
			bot = None

			async def edit_text(self, text: str, reply_markup=None):
				edits.append((text, reply_markup))

		class FakeCb:
			def __init__(self, data: str):
				self.data = data
				self.message = FakeMsg()
				self.from_user = SimpleNamespace(id=2085149796, language_code="ru")
				self.bot = None

			async def answer(self, text: str = "", show_alert: bool = False):
				answers.append((text, show_alert))

		await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:repodelask:{repo_id}"))
		assert [b.callback_data for b in edits[-1][1].inline_keyboard[0]] == [f"cfg:repodel:{repo_id}", f"cfg:repo:{repo_id}"]

		await settings_cmd.cb_settings_navigation(FakeCb(f"cfg:repodel:{repo_id}"))
		assert await db.get_repository_by_id(repo_id) is None
	finally:
		settings_cmd.set_database(old_db)
		filters_ui.clear_ui_state()
		await db.close()


@pytest.mark.asyncio
async def test_dm_forward_and_group_del_message_removal(tmp_path):
	"""Forwarding channel posts, /p/{token} links, t.me/c links in DM or /del reply in group deletes the source message."""
	from aiogram.enums import ChatType
	from repositorio.commands import group as group_cmd, settings as settings_cmd

	db = Database(tmp_path / "fwd_del.db")
	await db.initialize()
	old_db = settings_cmd._db
	settings_cmd.set_database(db)
	deleted_calls: list[tuple[int, int]] = []
	dm_replies: list[str] = []
	grp_replies: list[str] = []

	class FakeBot:
		async def get_me(self):
			return SimpleNamespace(username="repositorio_bot")

		async def delete_message(self, chat_id: int, message_id: int):
			deleted_calls.append((chat_id, message_id))

	try:
		await db.save_preview_entry("abc123tok", b"png", "Test", "", "https://github.com/a/b/commit/1")
		await db.update_preview_message_ref("abc123tok", -100555, 777)

		# 1. Forwarded channel post
		class FakeChanMsg:
			chat = SimpleNamespace(id=10, type=ChatType.PRIVATE)
			from_user = SimpleNamespace(id=2085149796, language_code="en")
			forward_origin = SimpleNamespace(type="channel", chat=SimpleNamespace(id=-100999), message_id=42)
			link_preview_options = None
			entities = ()
			caption_entities = ()
			text = ""
			caption = ""
			bot = FakeBot()

			async def answer(self, text: str, **kwargs):
				dm_replies.append(text)

		await settings_cmd.msg_dm_delete_forwarded(FakeChanMsg())
		assert (-100999, 42) in deleted_calls

		# 2. Forwarded group link_preview message carrying /p/{token} URL (origin omits message_id)
		class FakeGroupFwdMsg:
			chat = SimpleNamespace(id=10, type=ChatType.PRIVATE)
			from_user = SimpleNamespace(id=2085149796, language_code="en")
			forward_origin = SimpleNamespace(type="chat", sender_chat=SimpleNamespace(id=-100555))
			link_preview_options = SimpleNamespace(url="https://repositorio.inner-core.org/p/abc123tok")
			entities = ()
			caption_entities = ()
			text = "a/b, main (111...222)"
			caption = ""
			bot = FakeBot()

			async def answer(self, text: str, **kwargs):
				dm_replies.append(text)

		await settings_cmd.msg_dm_delete_forwarded(FakeGroupFwdMsg())
		assert (-100555, 777) in deleted_calls

		# 3. Direct t.me/c/<chat>/<msg> link in DM
		class FakeLinkMsg:
			chat = SimpleNamespace(id=10, type=ChatType.PRIVATE)
			from_user = SimpleNamespace(id=2085149796, language_code="en")
			forward_origin = None
			link_preview_options = None
			entities = ()
			caption_entities = ()
			text = "https://t.me/c/888999/321"
			caption = ""
			bot = FakeBot()

			async def answer(self, text: str, **kwargs):
				dm_replies.append(text)

		await settings_cmd.msg_dm_delete_forwarded(FakeLinkMsg())
		assert (-100888999, 321) in deleted_calls

		# 4. /del and @bot /del replies in group remove target message
		class FakeGroupDelMsg:
			chat = SimpleNamespace(id=-100555, type=ChatType.SUPERGROUP)
			from_user = SimpleNamespace(id=2085149796, language_code="en")
			reply_to_message = SimpleNamespace(message_id=654)
			message_id = 655
			text = "/del"
			bot = FakeBot()

			async def answer(self, text: str, **kwargs):
				grp_replies.append(text)

		await group_cmd.cmd_group_delete_reply(FakeGroupDelMsg())
		assert (-100555, 654) in deleted_calls
		assert (-100555, 655) in deleted_calls

		class FakeGroupPingDelMsg:
			chat = SimpleNamespace(id=-100555, type=ChatType.SUPERGROUP)
			from_user = SimpleNamespace(id=2085149796, language_code="en")
			reply_to_message = SimpleNamespace(message_id=656)
			message_id = 657
			text = "@repositorio_bot /del"
			bot = FakeBot()

			async def answer(self, text: str, **kwargs):
				grp_replies.append(text)

		assert group_cmd._MENTION_DEL_RE.search(FakeGroupPingDelMsg.text) is not None
		await group_cmd.cmd_group_delete_reply(FakeGroupPingDelMsg())
		assert (-100555, 656) in deleted_calls
		assert (-100555, 657) in deleted_calls
	finally:
		settings_cmd.set_database(old_db)
		await db.close()


@pytest.mark.asyncio
async def test_single_diff_recovery_via_sent_messages_and_entities(tmp_path):
	"""Missing diff_cards entry in link_preview mode recovers cleanly from sent_messages and entities."""
	from repositorio.events import CommitInfo, FileDiff, PushEvent, UserInfo
	from repositorio.transports import PreviewStore, SingleDiffController
	import repositorio.transports as transports_mod

	db = Database(tmp_path / "recover_diff.db")
	await db.initialize()
	repo_id = await db.add_repository("gitlab", "zheka2304/innercore-1.16", "manual", "sec")
	await db.add_subscription(repo_id, -100777, events="all", link_preview=True)
	await db.record_sent_message(
		-100777, "gitlab", "zheka2304/innercore-1.16", "commit", "deadbeef12345678", 901,
		context_branch="main",
	)

	recovered_event = PushEvent(
		repository="zheka2304/innercore-1.16",
		platform="gitlab",
		branch="main",
		forced=False,
		before_sha="1111111122222222",
		after_sha="deadbeef12345678",
		sender=UserInfo("zheka", "Zheka", ""),
		commits=[
			CommitInfo(
				sha="deadbeef12345678",
				message="fix: recovery test",
				author=UserInfo("zheka", "Zheka", ""),
				files=[FileDiff(path="a.cpp", additions=1, deletions=0, patch="@@ -1 +1 @@\n+int x = 1;")],
			)
		],
	)

	class FakeAdapter:
		async def fetch_commit(self, repo_name: str, commit_sha: str):
			if repo_name == "zheka2304/innercore-1.16" and commit_sha == "deadbeef12345678":
				return recovered_event
			return None

	old_get_platform = transports_mod.get_platform
	transports_mod.get_platform = lambda _plat: FakeAdapter()
	try:
		store = PreviewStore(db=db, base_url="https://repositorio.inner-core.org")
		ctrl = SingleDiffController(auto_collapse_seconds=1.0, preview_store=store, db=db)

		# 1. Recovery via sent_messages when reply_markup has no URL (link_preview mode)
		entry = await ctrl._load_or_recover_entry(-100777, 901, reply_markup=None)
		assert entry is not None
		assert entry.event.commits[0].sha == "deadbeef12345678"
		assert entry.link_preview is True

		# 2. Recovery via text_link entity (compare URL) when sent_messages is missing too
		entity = SimpleNamespace(url="https://gitlab.com/zheka2304/innercore-1.16/-/compare/1111111122222222...deadbeef12345678")
		entry2 = await ctrl._load_or_recover_entry(-100777, 902, reply_markup=None, entities=[entity])
		assert entry2 is not None
		assert entry2.event.commits[0].sha == "deadbeef12345678"
		await ctrl.close()
	finally:
		transports_mod.get_platform = old_get_platform
		await db.close()


def test_github_org_webhook_404_and_personal_user_filtering():
	"""Personal GitHub users do not expose Whole organization button, and org 404 yields clear actionable errors."""
	from github import GithubException
	from repositorio.commands import repo_browser
	from repositorio.github import enrich as gh_enrich, hooks as gh_hooks
	from repositorio.i18n import Translator

	old_types = dict(gh_enrich._owner_types)
	try:
		gh_enrich._owner_types.clear()
		gh_enrich._owner_types["alice"] = "user"
		gh_enrich._owner_types["acme-org"] = "organization"

		# 1. Remote browser hides "Whole organization" for personal User accounts, keeps it for Organizations
		st_user = repo_browser.BrowserState(remote_items=[("github", "alice/demo")], owner_idx=0)
		_, user_markup = repo_browser.build_remote_add_view([], st_user, Translator("en"))
		assert not any("cfg:add:org:" in (b.callback_data or "") for r in user_markup.inline_keyboard for b in r)

		st_org = repo_browser.BrowserState(remote_items=[("github", "acme-org/core")], owner_idx=0)
		_, org_markup = repo_browser.build_remote_add_view([], st_org, Translator("en"))
		assert any("cfg:add:org:" in (b.callback_data or "") for r in org_markup.inline_keyboard for b in r)

		# 2. GitHub 404 on get_organization / create_hook translates into clear message for User vs Org permissions
		class FakeClient:
			def __init__(self, user_type: str):
				self._user_type = user_type

			def get_organization(self, _name: str):
				raise GithubException(404, {"message": "Not Found"}, {})

			def get_user(self, _name: str):
				return SimpleNamespace(type=self._user_type)

		with pytest.raises(RuntimeError, match="personal account"):
			gh_hooks.create_webhook(FakeClient("User"), "alice/*", "https://example.com/hook", "sec")

		with pytest.raises(RuntimeError, match="admin:org_hook"):
			gh_hooks.create_webhook(FakeClient("Organization"), "acme-org/*", "https://example.com/hook", "sec")
	finally:
		gh_enrich._owner_types.clear()
		gh_enrich._owner_types.update(old_types)


@pytest.mark.asyncio
async def test_draft_dedup_pr_description_og_desc_and_link_preview_deferral(tmp_path):
	"""GitLab Draft dedup, MR body/commits enrichment & rendering, OG description overflow, no parens on 🔍, and deferred link_preview PR/CI."""
	import asyncio
	from repositorio.events import CIStatusEvent, CommitInfo, PullRequestEvent, UserInfo
	from repositorio.gitlab import enrich as gl_enrich
	from repositorio.i18n import Translator
	from repositorio.renderer import render_event
	from repositorio.transports import (
		NotificationDispatcher,
		PreviewStore,
		TelegramTransport,
		_build_link_preview_summary,
		build_event_og_metadata,
	)

	# 1. GitLab Draft MR deduplicates "Draft:" prefix, preserves description, enriches commits_count & diffs, and renders taller card with description
	mr = parse_gitlab_event("Merge Request Hook", {
		"project": {"path_with_namespace": "zheka2304/innercore-1.16"},
		"user": {"username": "rislaed", "name": "RislaeD", "avatar_url": ""},
		"object_attributes": {
			"action": "open",
			"iid": 105,
			"title": "Draft: Implemented mouse support for full-keyboard gameplay",
			"description": "Adds pointer capture and virtual cursor.",
			"source_branch": "feature/mouse-support",
			"target_branch": "master",
			"merge_status": "checking",
			"draft": True,
			"url": "https://gitlab.com/zheka2304/innercore-1.16/-/merge_requests/105",
		},
	})
	assert isinstance(mr, PullRequestEvent)
	assert mr.draft is True
	assert mr.title == "Draft: Implemented mouse support for full-keyboard gameplay"
	assert mr.description == "Adds pointer capture and virtual cursor."

	tr_en = Translator("en")
	site, og_title = build_event_og_metadata(mr, tr_en)
	assert site == "zheka2304/innercore-1.16"
	assert og_title == "Draft: Implemented mouse support for full-keyboard gameplay (#105)"
	assert "[Draft]" not in og_title

	# Verify PR link_preview summary places 🔍 cleanly without parentheses
	summary_html = _build_link_preview_summary(mr, tr_en)
	assert "diffs\">🔍</a>)" not in summary_html and " <a href=" in summary_html and ">🔍</a>" in summary_html

	# og:site_name uses repository only and og:title stays compact single-line without description bloat
	long_push = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="main",
		forced=False,
		before_sha="11111111",
		after_sha="bec851171234",
		sender=UserInfo("rislaed", "RislaeD", ""),
		commits=[
			CommitInfo(
				sha="bec851171234",
				message="Default block sources are no longer rebuilt from the old level when leaving a world cleanly",
				description="Detailed explanation paragraph.",
				author=UserInfo("rislaed", "RislaeD", ""),
			)
		],
	)
	p_site, p_title = build_event_og_metadata(long_push, tr_en)
	assert p_site == "rislaed/repositorio"
	assert p_title.endswith("... (bec85117)")
	assert "Detailed explanation paragraph." not in p_title

	# Rendering PR with description produces a taller PNG than without description
	png_with_desc = render_event(mr, {}, lang="en")
	mr_no_desc = replace(mr, description="")
	png_no_desc = render_event(mr_no_desc, {}, lang="en")
	from PIL import Image
	import io
	assert Image.open(io.BytesIO(png_with_desc)).size[1] > Image.open(io.BytesIO(png_no_desc)).size[1]

	# GitLab MR enricher fills commits_count and diff counts via API
	class _FakeResp:
		def __init__(self, status: int, body, headers=None):
			self.status = status
			self._body = body
			self.headers = headers or {}

		async def json(self):
			return self._body

		async def __aenter__(self):
			return self

		async def __aexit__(self, *args):
			return False

	class _FakeSession:
		def get(self, url: str, **kwargs):
			if url.endswith("/commits?per_page=100"):
				return _FakeResp(200, [{"id": "a1"}, {"id": "b2"}], {"X-Total": "2"})
			if url.endswith("/diffs?per_page=100"):
				return _FakeResp(200, [{"diff": "@@ -1 +1 @@\n-a\n+b\n+c"}])
			return _FakeResp(200, {"description": mr.description, "detailed_merge_status": "mergeable"})

	await gl_enrich._enrich_pull_request(_FakeSession(), mr)
	assert mr.commits_count == 2
	assert mr.files_changed == 1
	assert mr.additions == 2 and mr.deletions == 1
	assert mr.mergeable is True

	# 2. Link-preview mode skips pending CI and defers PR with mergeable=None until poll resolves
	db = Database(tmp_path / "defer_lp.db")
	await db.initialize()
	try:
		repo_id = await db.add_repository("gitlab", "zheka2304/innercore-1.16", "manual", "sec")
		await db.add_subscription(repo_id, -100111, events="all", delivery_mode="link_preview")
		await db.add_subscription(repo_id, -100222, events="all", delivery_mode="photo")

		sent_photos = []
		sent_msgs = []
		edited_media = []

		class FakeBot:
			async def send_photo(self, chat_id: int, photo, reply_markup=None, **kwargs):
				sent_photos.append(chat_id)
				return SimpleNamespace(message_id=11)

			async def send_message(self, chat_id: int, text: str, link_preview_options=None, reply_markup=None, **kwargs):
				sent_msgs.append((chat_id, text, link_preview_options))
				return SimpleNamespace(message_id=22)

			async def edit_message_media(self, chat_id: int, message_id: int, media, reply_markup=None):
				edited_media.append((chat_id, message_id))

		store = PreviewStore(db=db, base_url="https://repositorio.inner-core.org")
		tg = TelegramTransport(FakeBot(), preview_store=store, db=db)
		disp = NotificationDispatcher(db=db, avatar_cache=AvatarCache(), transports={"telegram": tg})

		# Pending CI -> sent ONLY to photo chat (-100222), skipped for link_preview (-100111)
		ci_pending = CIStatusEvent(
			repository="zheka2304/innercore-1.16", platform="gitlab",
			context_type="commit", context_ref="1234abcd", branch="master",
			status="pending", pipeline_name="CI",
		)
		await disp.dispatch_detailed(ci_pending)
		assert sent_photos == [-100222]
		assert sent_msgs == []

		# Terminal CI -> sent to both!
		ci_ok = CIStatusEvent(
			repository="zheka2304/innercore-1.16", platform="gitlab",
			context_type="commit", context_ref="1234abcd", branch="master",
			status="success", pipeline_name="CI",
		)
		await disp.dispatch_detailed(ci_ok)
		assert [m[0] for m in sent_msgs] == [-100111]

		# PR opened with mergeable=None -> link_preview deferred in poll_mergeability_and_update, sent once resolved!
		sent_msgs.clear()
		sent_photos.clear()
		pr_pending = PullRequestEvent(
			repository="zheka2304/innercore-1.16", platform="gitlab", action="opened", number=106,
			title="Defer link preview PR", source_branch="feat", target_branch="master",
			author=UserInfo("rislaed", "RislaeD", ""), mergeable=None,
		)
		sub_lp = (await db.get_subscriptions_for_repo("zheka2304/innercore-1.16"))[0]
		async def _fast_fetch(_plat, _repo, _num):
			return True

		res = await disp.poll_mergeability_and_update(
			pr_pending, {}, "en", [SentNotification("telegram", "-100222", 11)],
			retry_delays=(0.0,), status_fetcher=_fast_fetch, deferred_subs=[sub_lp],
		)
		assert res is True
		assert pr_pending.mergeable is True
		assert len(edited_media) == 1
		assert [m[0] for m in sent_msgs] == [-100111]
		await disp.close()
	finally:
		await db.close()


@pytest.mark.asyncio
async def test_gitlab_force_push_webhook_and_commit_diff_fallback(tmp_path):
	"""GitLab force-push delivers through webhook->dispatcher and commit diff enrichment falls back to patch counts."""
	from aiohttp.test_utils import TestClient, TestServer
	from repositorio.gitlab import enrich as gl_enrich
	from repositorio.server import create_webhook_app
	from repositorio.transports import AvatarCache, NotificationDispatcher, TelegramTransport

	db = Database(str(tmp_path / "gl_force.db"))
	await db.initialize()
	sent_photos = []

	class _FakeBot:
		async def send_photo(self, chat_id: int, photo=None, reply_markup=None, **kwargs):
			sent_photos.append((chat_id, reply_markup))
			return SimpleNamespace(message_id=77)

	try:
		repo_id = await db.add_repository("gitlab", "zheka2304/innercore-1.16", "1", "sec123")
		await db.add_subscription(repo_id, -100999, events="all", delivery_mode="photo")
		disp = NotificationDispatcher(db, AvatarCache(), {"telegram": TelegramTransport(_FakeBot(), db=db)})
		app = create_webhook_app(db, disp)

		force_payload = {
			"object_kind": "push",
			"ref": "refs/heads/master",
			"before": "1111111111111111111111111111111111111111",
			"after": "2222222222222222222222222222222222222222",
			"total_commits_count": 0,
			"commits": [],
			"user_username": "rislaed",
			"user_name": "RislaeD",
			"project": {
				"path_with_namespace": "zheka2304/innercore-1.16",
				"web_url": "https://gitlab.com/zheka2304/innercore-1.16",
			},
		}
		async with TestClient(TestServer(app)) as client:
			resp = await client.post(
				"/gitlab/hook",
				json=force_payload,
				headers={
					"X-Gitlab-Event": "Push Hook",
					"X-Gitlab-Token": "sec123",
					"X-Gitlab-Event-UUID": "uuid-force-1",
				},
			)
			assert resp.status == 200
		assert len(sent_photos) == 1
		assert sent_photos[0][0] == -100999

		# Enricher derives custom GitLab API origin and computes additions/deletions from /diff when stats omitted
		seen_urls = []

		class _FakeResp:
			def __init__(self, status: int, body):
				self.status = status
				self._body = body

			async def json(self):
				return self._body

			async def __aenter__(self):
				return self

			async def __aexit__(self, *args):
				return False

		class _FakeSession:
			def get(self, url, **kwargs):
				seen_urls.append(url)
				if "/diff" in url:
					return _FakeResp(200, [
						{"new_path": "src/main.cpp", "modified": True, "diff": "@@ -1,2 +1,3 @@\n int a = 1;\n-int b = 2;\n+int b = 3;\n+int c = 4;\n"},
					])
				if "/repository/commits/" in url:
					return _FakeResp(200, {"id": "abcdef12", "message": "fix: patch stats", "author_email": ""})
				return _FakeResp(404, {})

			async def __aenter__(self):
				return self

			async def __aexit__(self, *args):
				return False

		push_ev = parse_gitlab_event("Push Hook", {
			"ref": "refs/heads/master",
			"before": "1111111111111111111111111111111111111111",
			"after": "abcdef12abcdef12abcdef12abcdef12abcdef12",
			"total_commits_count": 1,
			"commits": [{"id": "abcdef12", "message": "fix: patch stats", "modified": ["src/main.cpp"]}],
			"user_username": "rislaed",
			"project": {
				"path_with_namespace": "zheka2304/innercore-1.16",
				"web_url": "https://git.example.org/zheka2304/innercore-1.16",
			},
		})
		orig_cs = gl_enrich.aiohttp.ClientSession
		gl_enrich.aiohttp.ClientSession = lambda *a, **kw: _FakeSession()
		try:
			await gl_enrich.enrich_gitlab_event(
				push_ev,
				{"project": {"web_url": "https://git.example.org/zheka2304/innercore-1.16"}},
			)
		finally:
			gl_enrich.aiohttp.ClientSession = orig_cs

		assert any(u.startswith("https://git.example.org/api/v4/") for u in seen_urls)
		assert push_ev.commits[0].additions == 2
		assert push_ev.commits[0].deletions == 1
		assert push_ev.additions == 2 and push_ev.deletions == 1
		assert "int c = 4;" in push_ev.commits[0].files[0].patch
		await disp.close()
	finally:
		await db.close()

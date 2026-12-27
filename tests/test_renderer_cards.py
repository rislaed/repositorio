"""Visual & structural tests for all rendered event cards with rich test data and Markdown."""

from __future__ import annotations
import io
import random
from pathlib import Path

import cairo
import pytest
from PIL import Image

from repositorio.events import (
	CIStatusEvent,
	CommitInfo,
	CommentEvent,
	FileDiff,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
	UserInfo,
)
from repositorio.renderer import render_event
from repositorio.renderer.markdown import _layout_markdown_lines, measure_markdown_block
from repositorio.renderer.theme import CARD_WIDTH, MIN_CARD_HEIGHT

OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def _make_avatar_surface(r: int, g: int, b: int, size: int = 64) -> cairo.ImageSurface:
	"""Generate a synthetic gradient avatar Cairo ImageSurface."""
	img = Image.new("RGBA", (size, size), (r, g, b, 255))
	for y in range(size):
		for x in range(size):
			if (x - size // 3) ** 2 + (y - size // 3) ** 2 < (size // 4) ** 2:
				img.putpixel((x, y), (min(255, r + 60), min(255, g + 60), min(255, b + 60), 255))
	premul = img.convert("RGBa")
	pr, pg, pb, pa = premul.split()
	bgra = Image.merge("RGBA", (pb, pg, pr, pa))
	raw = bytearray(bgra.tobytes("raw", "RGBA"))
	return cairo.ImageSurface.create_for_data(raw, cairo.FORMAT_ARGB32, size, size, size * 4)


@pytest.fixture(scope="module")
def sample_avatars() -> dict[str, cairo.ImageSurface | None]:
	return {
		"rislaed": _make_avatar_surface(56, 139, 253),
		"alice": _make_avatar_surface(163, 113, 247),
		"bob": _make_avatar_surface(63, 185, 80),
		"ci_bot": None,
	}


def _assert_valid_card(png_bytes: bytes, filename: str, *, min_height: int = 80) -> Image.Image:
	assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n"), f"{filename} is not a valid PNG"
	img = Image.open(io.BytesIO(png_bytes))
	assert img.width == CARD_WIDTH
	assert img.height >= min_height, f"{filename} shorter than minimum ({img.height} < {min_height})"

	extrema = img.convert("RGB").getextrema()
	assert any(lo < hi for lo, hi in extrema)

	OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
	(OUTPUT_DIR / filename).write_bytes(png_bytes)
	return img


# ---------------------------------------------------------------------------
# Markdown layout tests (no italics, snake_case safe, ellipsis truncation)
# ---------------------------------------------------------------------------

def test_markdown_layout_preserves_snake_case_and_strips_emphasis_without_italics():
	tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
	ctx = cairo.Context(tmp)
	lines = _layout_markdown_lines(
		ctx,
		"**Bold** `snake_case_fn()` *not_italic* _апдейты_ ~~old~~ [docs](https://example.com) and my_var_name",
		max_width=450,
		max_lines=4,
		font_size=15,
	)
	flat = "".join(u.text for line in lines for u in line)
	assert "my_var_name" in flat
	assert "snake_case_fn()" in flat
	assert "not_italic" in flat
	assert "апдейты" in flat
	assert "_апдейты_" not in flat
	assert "*" not in flat
	assert "~~" not in flat

	bold_units = [u for line in lines for u in line if u.bold]
	assert any(u.text == "Bold" for u in bold_units)
	code_units = [u for line in lines for u in line if u.code]
	assert any(u.text == "snake_case_fn()" for u in code_units)
	strike_units = [u for line in lines for u in line if u.strike]
	assert any(u.text == "old" for u in strike_units)
	link_units = [u for line in lines for u in line if u.link]
	assert any(u.text == "docs" for u in link_units)

	h, count = measure_markdown_block("Line 1\nLine 2\nLine 3", 450, 2, 15, 22)
	assert count == 2
	assert h == 44


# ---------------------------------------------------------------------------
# 1. Push / Commit cards
# ---------------------------------------------------------------------------

def test_render_push_single_commit_with_pr_and_markdown(sample_avatars):
	event = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="main",
		forced=False,
		before_sha="1111111222222233333334444444555555566666",
		after_sha="abcdef1234567890abcdef1234567890deadbeef",
		sender=UserInfo("rislaed", "RislaeD", ""),
		additions=142,
		deletions=38,
		commits=[
			CommitInfo(
				sha="abcdef1234567890abcdef1234567890deadbeef",
				message="**feat**: рендер на чёрном фоне с `zorix_tail.png` и поддержкой двухстрочных заголовков коммитов",
				author=UserInfo("rislaed", "RislaeD", ""),
				additions=142,
				deletions=38,
				files_modified=6,
				files_added=2,
				associated_prs=[42, 47],
			),
		],
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(101))
	_assert_valid_card(png, "push_single_commit.png")


def test_render_push_single_commit_with_diff_and_fade(sample_avatars):
	patch = "\n".join([
		"@@ -1,7 +1,7 @@",
		" {",
		'   "compileOnSave": false,',
		'   "compilerOptions": {',
		'-    "target": "ES5",',
		'+    "target": "ES2022",',
		'     "lib": ["ES2015"],',
		'     "composite": true',
		"   },",
	])
	event = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="feature/135-diff-cards",
		forced=False,
		before_sha="1111111222222233333334444444555555566666",
		after_sha="abcdef1234567890abcdef1234567890cafediff",
		sender=UserInfo("rislaed", "RislaeD", ""),
		additions=19,
		deletions=11,
		commits=[
			CommitInfo(
				sha="abcdef1234567890abcdef1234567890cafediff",
				message="**feat**: add compact GitHub diff preview for single commits",
				author=UserInfo("rislaed", "RislaeD", ""),
				additions=19,
				deletions=11,
				associated_prs=[135],
				files=[
					FileDiff(
						path="api/core-engine/tsconfig.json",
						status="modified",
						additions=1,
						deletions=1,
						patch=patch,
					),
					FileDiff(path="api/core-engine/rhino.d.ts", status="modified", additions=7, deletions=7),
					FileDiff(path="api/declarations/android.d.ts", status="modified", additions=9, deletions=1),
					FileDiff(path="api/docusaurus-plugin/src/components/ApiItem.tsx", status="modified", additions=2, deletions=2),
					FileDiff(path="api/extra/ignored-fourth.ts", status="modified", additions=3, deletions=0),
				],
				description="- Switch TypeScript target from `ES5` to `ES2022`\n- Preserve strict `lib` definitions",
			),
		],
	)
	collapsed_png = render_event(event, sample_avatars, tail_rng=random.Random(102), show_diff=False)
	expanded_png = render_event(event, sample_avatars, tail_rng=random.Random(102), show_diff=True)
	assert collapsed_png != expanded_png
	_assert_valid_card(collapsed_png, "push_single_description.png")
	_assert_valid_card(expanded_png, "push_single_diff.png")


def test_render_push_single_commit_long_description_alpha_fade(sample_avatars):
	long_desc = "\n".join([
		"- Added `SingleDiffController` with **30s** auto-collapse timer",
		"- Premature click collapses immediately and cancels pending sleep",
		"- Keeps identical `zorix_tail.png` seed between expanded and collapsed states",
		"- Enforces single-row inline keyboard with compact emoji buttons (`commit`, `compare`, `branch`, `diff`)",
		"- Splits multi-line GitHub & GitLab commit messages into title + body",
		"- Supports **Markdown** bullets, `inline_code`, and ~~strikethrough~~ here",
		"- Limits default commit descriptions safely up to **10 lines**",
		"- Renders short descriptions opaque without losing legibility",
		"- Dissolves overflowing lines smoothly to alpha `0.0` at the bottom",
		"- Replaces description with GitHub-styled diff card when toggled on",
		"- Overflow line #11 triggers bottom fade cleanly",
		"- Overflow line #12 stays hidden past cap",
	])
	event = PushEvent(
		repository="rislaed/repositorio",
		platform="gitlab",
		branch="feature/136-commit-body",
		forced=False,
		before_sha="11111112222222",
		after_sha="9999999abcdef0",
		sender=UserInfo("rislaed", "RislaeD", ""),
		additions=64,
		deletions=12,
		commits=[
			CommitInfo(
				sha="9999999abcdef0",
				message="**feat**: render commit description bullets by default with alpha fade",
				description=long_desc,
				author=UserInfo("rislaed", "RislaeD", ""),
				additions=64,
				deletions=12,
				files=[FileDiff(path="repositorio/server.py", additions=64, deletions=12)],
			),
		],
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(103), show_diff=False)
	_assert_valid_card(png, "push_single_description_fade.png")


def test_render_push_multiple_commits_and_truncation(sample_avatars):
	commits = [
		CommitInfo(
			sha=f"000000000000000000000000000000000000a1b{i}",
			message=f"**feat(ui)**: step `#{i + 1}` with **Markdown** and Cyrillic — проверка кириллицы",
			author=UserInfo(
				username="alice" if i % 2 == 0 else "ci_bot",
				display_name="Alice Dev" if i % 2 == 0 else "Build Bot",
				avatar_url="",
			),
			additions=20 + i * 5,
			deletions=4 + i,
			files_modified=3,
			associated_prs=[101] if i in (0, 11) else [],
		)
		for i in range(12)
	]
	event = PushEvent(
		repository="inner-core/horizon-modding-engine",
		platform="github",
		branch="feature/render-cards-v2",
		forced=False,
		before_sha="aaaaaaa",
		after_sha="000000000000000000000000000000000000a1b9",
		sender=UserInfo("alice", "Alice Dev", ""),
		additions=sum(c.additions for c in commits),
		deletions=sum(c.deletions for c in commits),
		commits=commits,
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(202))
	img = _assert_valid_card(png, "push_multi_commits.png")
	assert img.height > MIN_CARD_HEIGHT


def test_render_force_push_card(sample_avatars):
	event = PushEvent(
		repository="rislaed/repositorio",
		platform="gitlab",
		branch="release/1.0",
		forced=True,
		before_sha="1234567890abcdef1234567890abcdef98765432",
		after_sha="fedcba0987654321fedcba098765432100cafe99",
		sender=UserInfo("bob", "Bob Builder", ""),
		additions=12,
		deletions=89,
		commits=[
			CommitInfo(
				sha="fedcba0987654321fedcba098765432100cafe99",
				message="squash! rebase `feature` branch onto `main` after review fixes",
				author=UserInfo("bob", "Bob Builder", ""),
				additions=12,
				deletions=89,
				files_modified=4,
			),
		],
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(303))
	_assert_valid_card(png, "push_force.png")


def test_render_multi_force_push_card(sample_avatars):
	event = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="feature/rebase-cleanup",
		forced=True,
		before_sha="1111111222222333333444444555555666666777",
		after_sha="aaaaaaabbbbbbbcccccccdddddddeeeeeeefffff",
		sender=UserInfo("rislaed", "RislaeD", ""),
		additions=42,
		deletions=18,
		commits=[
			CommitInfo(
				sha="aaaaaaa111111122222233333344444455555511",
				message="refactor: extract footer helper",
				author=UserInfo("rislaed", "RislaeD", ""),
				additions=20,
				deletions=10,
				files_modified=2,
			),
			CommitInfo(
				sha="bbbbbbb111111122222233333344444455555522",
				message="style: align force transition row",
				author=UserInfo("alice", "Alice Dev", ""),
				additions=22,
				deletions=8,
				files_modified=1,
			),
		],
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(304))
	_assert_valid_card(png, "push_multi_force.png")


# ---------------------------------------------------------------------------
# 2. Pull / Merge Request cards
# ---------------------------------------------------------------------------

def test_render_pr_opened_mergeable(sample_avatars):
	event = PullRequestEvent(
		repository="rislaed/repositorio",
		platform="github",
		action="opened",
		number=128,
		title="Add `zorix_tail.png` renderer with **2:1** min aspect and **Markdown** support",
		source_branch="feature/124-zorix-tail",
		target_branch="main",
		author=UserInfo("rislaed", "RislaeD", ""),
		additions=384,
		deletions=49,
		files_changed=11,
		commits_count=5,
		mergeable=True,
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(404))
	_assert_valid_card(png, "pr_opened_mergeable.png")


def test_render_pr_opened_conflict_long_branches(sample_avatars):
	event = PullRequestEvent(
		repository="organization-with-long-name/backend-notifications-service",
		platform="gitlab",
		action="opened",
		number=904,
		title="Исправление конфликтов слияния в модуле обработки вебхуков `GitLab`",
		source_branch="bug/very-long-source-branch-name-that-needs-truncation",
		target_branch="archive/feature/production-lts",
		author=UserInfo("alice", "Alice Developer With Long Display Name", ""),
		additions=95,
		deletions=144,
		files_changed=7,
		commits_count=1,
		mergeable=False,
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(505))
	_assert_valid_card(png, "pr_opened_conflict.png")


def test_render_pr_opened_pending_mergeability(sample_avatars):
	event = PullRequestEvent(
		repository="rislaed/repositorio",
		platform="github",
		action="opened",
		number=129,
		title="Configure CI status webhook checks",
		source_branch="wip/v8-runtime",
		target_branch="develop",
		author=UserInfo("bob", "Bob Builder", ""),
		additions=42,
		deletions=3,
		files_changed=2,
		commits_count=2,
		mergeable=None,
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(606))
	_assert_valid_card(png, "pr_opened_pending.png")


def test_render_pr_merged(sample_avatars):
	event = PullRequestEvent(
		repository="rislaed/repositorio",
		platform="github",
		action="merged",
		number=125,
		title="Implement GitLab webhook parser and project hook management",
		source_branch="feature/gitlab-support",
		target_branch="main",
		author=UserInfo("alice", "Alice Dev", ""),
		merged_by=UserInfo("rislaed", "RislaeD", ""),
		additions=210,
		deletions=14,
		files_changed=4,
		commits_count=3,
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(707))
	_assert_valid_card(png, "pr_merged.png")


def test_render_pr_closed_without_merge(sample_avatars):
	event = PullRequestEvent(
		repository="rislaed/repositorio",
		platform="github",
		action="closed",
		number=119,
		title="Experiment: ~~SVG prototype~~ superseded by native Cairo pipeline",
		source_branch="archive/svg-render",
		target_branch="main",
		author=UserInfo("bob", "Bob Builder", ""),
		additions=88,
		deletions=102,
		files_changed=5,
		commits_count=4,
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(808))
	_assert_valid_card(png, "pr_closed.png")


# ---------------------------------------------------------------------------
# 3. Comment cards
# ---------------------------------------------------------------------------

def test_render_comment_on_commit(sample_avatars):
	event = CommentEvent(
		repository="rislaed/repositorio",
		platform="github",
		context_type="commit",
		context_ref="abcdef1234567890abcdef1234567890deadbeef",
		context_branch="main",
		context_title="perf(tail): speed up alpha bottom-row scan with getextrema()",
		body="**Отличная оптимизация** — `getextrema()` работает за пару мс на 4K текстуре.\n- Кэширует `lowest_y`\n- См. [доки Pillow](https://pillow.readthedocs.io)",
		author=UserInfo("alice", "Alice Dev", ""),
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(909))
	_assert_valid_card(png, "comment_commit.png")


def test_render_comment_on_pr_with_reply_quote(sample_avatars):
	event = CommentEvent(
		repository="rislaed/repositorio",
		platform="github",
		context_type="pull_request",
		context_ref="128",
		context_branch="feat/zorix-tail-bg",
		context_title="Add Zorix tail artwork background & contrast shadows",
		reply_to_author=UserInfo("bob", "Bob Builder", ""),
		reply_to_body="А что если в `zorix_tail.png` снизу встретится **полупрозрачный** пиксель — мы не обрежем кончик меха?",
		body="**Нет**, обрезка идёт строго от `lowest_y + 1` вверх с ограничением **не меньше 1:2** от исходника, поэтому ~~срез хвоста~~ исключён при любом рандоме.",
		author=UserInfo("rislaed", "RislaeD", ""),
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(1010))
	_assert_valid_card(png, "comment_pr_reply.png")


def test_render_comment_without_branch(sample_avatars):
	event = CommentEvent(
		repository="rislaed/repositorio",
		platform="gitlab",
		context_type="commit",
		context_ref="99887766554433221100",
		context_branch="",
		context_title="build(staging): verify local webhook delivery container",
		body="Verified locally on `staging`.",
		author=UserInfo("bob", "Bob Builder", ""),
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(1111))
	_assert_valid_card(png, "comment_no_branch.png")


def test_render_comment_long_body_alpha_fade(sample_avatars):
	long_body = "\n".join([
		"Проверил полный пайплайн рендеринга и кеширования:",
		"- **Аватары**: единый `AvatarCache` изолирован по платформе `github`/`gitlab`",
		"- Размеры загружаются компактно (`?s=64` и `?width=64`) с LRU-ограничением",
		"- GitLab-пуши и релизы резолвят недостающие аватары через `/api/v4/avatar`",
		"- **Одиночные коммиты**: по умолчанию тело до 10 строк вместо кода",
		"- Нажатие кнопки диффа подменяет карточку на 30 секунд и сбрасывает таймер",
		"- **Комментарии**: поддерживают длинные ревью до 10 строк текста",
		"- Разметка **bold**, `code` и ~~strike~~ работает без курсива",
		"- Короткие ответы остаются полностью чёткими без затухания",
		"- При выходе за лимит нижние строки плавно уходят в альфу `0.0`",
		"- Одинадцатая строка и далее не растягивают сообщение на пол-экрана",
	])
	event = CommentEvent(
		repository="rislaed/repositorio",
		platform="github",
		context_type="pull_request",
		context_ref="137",
		context_branch="feature/137-comment-fade",
		context_title="feat(comments): 10-line alpha fade and inline Markdown",
		body=long_body,
		author=UserInfo("rislaed", "RislaeD", ""),
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(1112))
	_assert_valid_card(png, "comment_long_fade.png")


# ---------------------------------------------------------------------------
# 4. Release cards
# ---------------------------------------------------------------------------

def test_render_release_full(sample_avatars):
	event = ReleaseEvent(
		repository="rislaed/repositorio",
		platform="github",
		tag="v1.2.0",
		name="**Visual Cards** & Zorix Tail Theme",
		body="- Минимальный размер карточек **4:1**\n- Поддержка `Markdown` и вебхуков **GitLab**",
		author=UserInfo("rislaed", "RislaeD", ""),
		commit_sha="deadbeef1234567",
		branch="main",
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(1212))
	_assert_valid_card(png, "release_full.png")


def test_render_release_minimal(sample_avatars):
	event = ReleaseEvent(
		repository="rislaed/repositorio",
		platform="gitlab",
		tag="v1.2.1-hotfix",
		name="v1.2.1-hotfix",
		body="",
		author=UserInfo("ci_bot", "Release Bot", ""),
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(1313))
	_assert_valid_card(png, "release_minimal.png")


# ---------------------------------------------------------------------------
# 5. CI/CD Status cards
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
	("status", "context_type", "context_ref", "duration", "seed", "filename"),
	[
		("success", "commit", "1234567890abcdef", 154, 1414, "ci_success.png"),
		("failure", "pull_request", "128", 72, 1515, "ci_failure.png"),
		("pending", "pull_request", "129", 35, 1616, "ci_pending.png"),
	],
)
def test_render_ci_status_variants(
	sample_avatars,
	status: str,
	context_type: str,
	context_ref: str,
	duration: int,
	seed: int,
	filename: str,
):
	event = CIStatusEvent(
		repository="rislaed/repositorio",
		platform="github",
		context_type=context_type,
		context_ref=context_ref,
		branch="feat/zorix-tail-bg",
		status=status,
		pipeline_name="Tests & Cairo Render Check",
		duration_seconds=duration,
	)
	png = render_event(event, sample_avatars, tail_rng=random.Random(seed))
	_assert_valid_card(png, filename)


# ---------------------------------------------------------------------------
# 6. Localized (Russian) cards verification
# ---------------------------------------------------------------------------

def test_render_localized_russian_cards(sample_avatars):
	push = PushEvent(
		repository="rislaed/repositorio",
		platform="github",
		branch="main",
		forced=True,
		before_sha="111111100000001",
		after_sha="abcdef123456789",
		sender=UserInfo("rislaed", "RislaeD", ""),
		additions=84,
		deletions=19,
		commits=[
			CommitInfo(
				sha="abcdef123456789",
				message="**feat**: добавлена локализация через `.toml` и переключение языка в `/settings`",
				author=UserInfo("rislaed", "RislaeD", ""),
				additions=84,
				deletions=19,
				files_modified=5,
				associated_prs=[131],
			),
		],
	)
	_assert_valid_card(
		render_event(push, sample_avatars, tail_rng=random.Random(1717), lang="ru"),
		"push_force_ru.png",
	)

	pr_closed = PullRequestEvent(
		repository="rislaed/repositorio",
		platform="github",
		action="closed",
		number=132,
		title="Устаревший вариант без `tomllib`",
		source_branch="old/i18n",
		target_branch="main",
		author=UserInfo("bob", "Bob Builder", ""),
		additions=12,
		deletions=40,
		files_changed=2,
		commits_count=2,
	)
	_assert_valid_card(
		render_event(pr_closed, sample_avatars, tail_rng=random.Random(1818), lang="ru"),
		"pr_closed_ru.png",
	)

	ci_ok = CIStatusEvent(
		repository="rislaed/repositorio",
		platform="github",
		context_type="pull_request",
		context_ref="133",
		branch="feat/i18n",
		status="success",
		pipeline_name="Локализация и рендер карточек",
		duration_seconds=154,
	)
	_assert_valid_card(
		render_event(ci_ok, sample_avatars, tail_rng=random.Random(1919), lang="ru"),
		"ci_success_ru.png",
	)

	comment_ru = CommentEvent(
		repository="rislaed/repositorio",
		platform="github",
		context_type="pull_request",
		context_ref="133",
		context_branch="feat/i18n",
		context_title="Add Russian TOML localization and unified card headers",
		body="Проверены отступы, единая базовая линия и подпись рядом с автором.",
		author=UserInfo("alice", "Alice Dev", ""),
	)
	_assert_valid_card(
		render_event(comment_ru, sample_avatars, tail_rng=random.Random(2020), lang="ru"),
		"comment_ru.png",
	)

	release_ru = ReleaseEvent(
		repository="rislaed/repositorio",
		platform="github",
		tag="v1.3.0",
		name="Новый компактный вид",
		body="- До 4:1 по высоте\n- Единый стиль `pushed` / `released` / `commented`",
		author=UserInfo("rislaed", "RislaeD", ""),
		commit_sha="a1b2c3d4e5f6070",
		branch="feature/130-release-meta",
	)
	_assert_valid_card(
		render_event(release_ru, sample_avatars, tail_rng=random.Random(2121), lang="ru"),
		"release_ru.png",
	)


def test_path_truncation_keeps_rightmost_directories_and_prefix_sha(sample_avatars):
	from repositorio.renderer.components import apply_crisp_font_options, measure_text, set_font
	from repositorio.renderer.diff import _truncate_path_keep_filename
	from repositorio.renderer.theme import FONT_FAMILY

	tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
	ctx = cairo.Context(tmp)
	apply_crisp_font_options(ctx)
	set_font(ctx, FONT_FAMILY, 11.5)

	long_path = "src/java/zhekasmirnov/launcher/innercore/api/NativeCallback.java"
	target_w = measure_text(ctx, "src/…/innercore/api/NativeCallback.java")[0] + 4.0
	fitted = _truncate_path_keep_filename(ctx, long_path, target_w)
	assert fitted == "src/…/innercore/api/NativeCallback.java"

	comment_with_title = CommentEvent(
		repository="zheka2304/innercore-1.16",
		platform="gitlab",
		context_type="commit",
		context_ref="1202654f00000000000000000000000007fc93b5",
		context_branch="master",
		context_title="InnerCorePacket destructors no longer call themselves through the vtable",
		body="вы расстроили деда :<",
		author=UserInfo("rislaed", "RislaeD", ""),
	)
	_assert_valid_card(
		render_event(comment_with_title, sample_avatars, tail_rng=random.Random(2222), lang="ru"),
		"comment_commit_title.png",
	)



def test_batch_b_visual_cards_and_gitflow_icons(sample_avatars):
	"""Render canceled CI, Draft PR, Pre-release, and legacy/hotfix branch icons."""
	from repositorio.renderer.components import resolve_branch_pill

	assert resolve_branch_pill("legacy/engine-v1")[0] == "archive"
	assert resolve_branch_pill("old/unused")[0] == "archive"
	assert resolve_branch_pill("hotfix/crash-on-join")[0] == "bug"
	assert resolve_branch_pill("fix/typo")[0] == "bug"

	ci_canceled = CIStatusEvent(
		repository="team/core",
		platform="gitlab",
		context_type="commit",
		context_ref="1a2b3c4d5e6f",
		branch="feat/cleanup",
		status="canceled",
		pipeline_name="build-and-test",
		duration_seconds=42,
	)
	_assert_valid_card(
		render_event(ci_canceled, sample_avatars, tail_rng=random.Random(3001), lang="ru"),
		"ci_canceled.png",
	)

	pr_draft = PullRequestEvent(
		repository="team/core",
		platform="github",
		action="opened",
		number=128,
		title="Refactor world chunk generator pipeline",
		source_branch="feat/chunk-pipeline",
		target_branch="main",
		author=UserInfo("rislaed", "RislaeD", ""),
		draft=True,
		additions=140,
		deletions=62,
		files_changed=7,
		commits_count=3,
	)
	_assert_valid_card(
		render_event(pr_draft, sample_avatars, tail_rng=random.Random(3002), lang="ru"),
		"pr_draft.png",
	)

	rel_pre = ReleaseEvent(
		repository="team/core",
		platform="github",
		tag="v2.1.0-beta.2",
		name="Preview build beta 2",
		body="- Experimental topic routing\n- Path glob filters",
		author=UserInfo("rislaed", "RislaeD", ""),
		prerelease=True,
		commit_sha="998877665544",
		branch="release/2.1",
	)
	_assert_valid_card(
		render_event(rel_pre, sample_avatars, tail_rng=random.Random(3003), lang="ru"),
		"release_prerelease.png",
	)

	push_gitflow = PushEvent(
		repository="team/core",
		platform="github",
		branch="legacy/v1-api",
		forced=False,
		before_sha="111122223333",
		after_sha="444455556666",
		sender=UserInfo("rislaed", "RislaeD", ""),
		commits=[
			CommitInfo(
				sha="444455556666",
				message="cherry-pick hotfix into legacy/v1-api",
				author=UserInfo("rislaed", "RislaeD", ""),
				additions=3,
				deletions=1,
				files_modified=1,
			)
		],
		additions=3,
		deletions=1,
	)
	_assert_valid_card(
		render_event(push_gitflow, sample_avatars, tail_rng=random.Random(3004), lang="ru"),
		"push_legacy_branch.png",
	)



def test_card_size_modes_auto_and_constrained(sample_avatars):
	"""Default 'auto' mode uses tight natural content height; explicit modes enforce exact constant sizes."""
	from repositorio.renderer.background import min_card_height_for_tail

	compact_ci = CIStatusEvent(
		repository="team/core",
		platform="github",
		context_type="commit",
		context_ref="1a2b3c4d",
		branch="main",
		status="success",
		pipeline_name="CI",
	)
	img_auto = _assert_valid_card(
		render_event(compact_ci, sample_avatars, tail_rng=random.Random(3101), min_size_mode="auto"),
		"ci_size_auto.png",
	)
	img_4_1 = _assert_valid_card(
		render_event(compact_ci, sample_avatars, tail_rng=random.Random(3101), min_size_mode="4:1"),
		"ci_size_4_1.png",
		min_height=CARD_WIDTH // 4,
	)
	img_3_1 = _assert_valid_card(
		render_event(compact_ci, sample_avatars, tail_rng=random.Random(3101), min_size_mode="3:1"),
		"ci_size_3_1.png",
		min_height=CARD_WIDTH // 3,
	)
	img_tail = _assert_valid_card(
		render_event(compact_ci, sample_avatars, tail_rng=random.Random(3101), min_size_mode="tail"),
		"ci_size_tail.png",
		min_height=min_card_height_for_tail(CARD_WIDTH),
	)
	img_2_1 = _assert_valid_card(
		render_event(compact_ci, sample_avatars, tail_rng=random.Random(3101), min_size_mode="2:1"),
		"ci_size_2_1.png",
		min_height=CARD_WIDTH // 2,
	)
	img_16_9 = _assert_valid_card(
		render_event(compact_ci, sample_avatars, tail_rng=random.Random(3101), min_size_mode="16:9"),
		"ci_size_16_9.png",
		min_height=round(CARD_WIDTH * 9 / 16),
	)
	assert img_auto.height < img_3_1.height
	assert img_4_1.height == CARD_WIDTH // 4
	assert img_3_1.height == CARD_WIDTH // 3
	assert img_tail.height == min_card_height_for_tail(CARD_WIDTH)
	assert img_2_1.height == CARD_WIDTH // 2
	assert img_16_9.height == round(CARD_WIDTH * 9 / 16)

	# Tall multi-line Comment card shrinks cleanly to exact constant heights without overflowing
	tall_comment = CommentEvent(
		repository="zheka2304/innercore-1.16",
		platform="gitlab",
		context_type="pull_request",
		context_ref="105",
		context_branch="feature/mouse-support",
		context_title="Draft: Implemented mouse support for full-keyboard gameplay",
		author=UserInfo("rislaed", "RislaeD", ""),
		body="\n".join(f"* Bullet item line number {i} with details" for i in range(1, 10)),
	)
	comment_auto = _assert_valid_card(
		render_event(tall_comment, sample_avatars, tail_rng=random.Random(3102), min_size_mode="auto"),
		"comment_size_auto.png",
	)
	assert comment_auto.height > round(CARD_WIDTH * 9 / 16)
	for mode, expected_h in (
		("4:1", CARD_WIDTH // 4),
		("3:1", CARD_WIDTH // 3),
		("tail", min_card_height_for_tail(CARD_WIDTH)),
		("2:1", CARD_WIDTH // 2),
		("16:9", round(CARD_WIDTH * 9 / 16)),
	):
		im = _assert_valid_card(
			render_event(tall_comment, sample_avatars, tail_rng=random.Random(3102), min_size_mode=mode),
			f"comment_size_{mode.replace(':', '_')}.png",
		)
		assert im.height == expected_h

	# Tall PR with description and multi-commit Push also obey constant height cleanly
	tall_pr = PullRequestEvent(
		repository="zheka2304/innercore-1.16",
		platform="gitlab",
		action="opened",
		number=105,
		title="Draft: Implemented mouse support for full-keyboard gameplay",
		description="\n".join(f"Paragraph line {i} explaining details." for i in range(1, 9)),
		author=UserInfo("rislaed", "RislaeD", ""),
		source_branch="feature/mouse-support",
		target_branch="master",
		commits_count=5,
		files_changed=7,
		additions=120,
		deletions=18,
	)
	pr_16_9 = _assert_valid_card(
		render_event(tall_pr, sample_avatars, tail_rng=random.Random(3103), min_size_mode="16:9"),
		"pr_size_16_9.png",
	)
	assert pr_16_9.height == round(CARD_WIDTH * 9 / 16)
	pr_4_1 = _assert_valid_card(
		render_event(tall_pr, sample_avatars, tail_rng=random.Random(3103), min_size_mode="4:1"),
		"pr_size_4_1.png",
	)
	assert pr_4_1.height == CARD_WIDTH // 4

"""Unified platform source adapters for incoming webhooks and API operations."""

from __future__ import annotations
import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from html import escape

from .consts import GITHUB_WEBHOOK_SECRET, GITLAB_URL, GITLAB_WEBHOOK_SECRET
from .events import PushEvent, RepositoryEvent
from .github import create_github_client
from .github.enrich import (
	enrich_github_event,
	fetch_github_accessible_repos,
	fetch_github_branches,
	fetch_github_commit_push,
	fetch_github_pr_mergeable,
	fetch_github_users,
	get_last_github_error,
)
from .github.events import parse_github_event
from .github.hooks import (
	create_webhook as create_github_webhook,
	delete_webhook as delete_github_webhook,
	verify_github_signature,
)
from .gitlab import create_gitlab_client
from .gitlab.enrich import (
	enrich_gitlab_event,
	fetch_gitlab_accessible_repos,
	fetch_gitlab_branches,
	fetch_gitlab_commit_push,
	fetch_gitlab_users,
	get_last_gitlab_error,
)
from .gitlab.events import parse_gitlab_event
from .gitlab.hooks import (
	create_webhook as create_gitlab_webhook,
	delete_webhook as delete_gitlab_webhook,
	fetch_gitlab_mr_mergeable,
	verify_gitlab_token,
)


@dataclass(frozen=True, slots=True)
class PlatformAdapter:
	"""Encapsulates webhook ingestion, parsing, enrichment, branch/user lookup, and hook lifecycle."""

	name: str
	display_name: str
	hook_path: str
	event_header: str
	delivery_header: str
	default_secret: str
	extract_repo_name: Callable[[dict], str]
	verify_request: Callable[[Mapping[str, str], bytes, str], bool]
	parse_event: Callable[[str, dict], RepositoryEvent | None]
	enrich_event: Callable[[RepositoryEvent, dict], Awaitable[None]]
	fetch_mergeable: Callable[[str, int], Awaitable[bool | None]]
	fetch_branches: Callable[[str], Awaitable[list[str]]]
	fetch_users: Callable[[str], Awaitable[list[str]]]
	fetch_accessible_repos: Callable[[], Awaitable[list[str]]]
	fetch_commit: Callable[[str, str], Awaitable[PushEvent | None]]
	get_last_error: Callable[[], str]
	create_webhook_sync: Callable[[str, str, str], str]
	delete_webhook_sync: Callable[[str, str], None]

	async def create_webhook(self, full_name: str, webhook_url: str, secret: str) -> str:
		return await asyncio.to_thread(self.create_webhook_sync, full_name, webhook_url, secret)

	async def delete_webhook(self, full_name: str, webhook_id: str) -> None:
		await asyncio.to_thread(self.delete_webhook_sync, full_name, webhook_id)


async def _enrich_gitlab(event: RepositoryEvent, payload: dict) -> None:
	await enrich_gitlab_event(event, payload)


def _create_gh_hook(full_name: str, webhook_url: str, secret: str) -> str:
	client = create_github_client()
	return str(create_github_webhook(client, full_name, webhook_url, secret))


def _delete_gh_hook(full_name: str, webhook_id: str) -> None:
	client = create_github_client()
	delete_github_webhook(client, full_name, int(webhook_id))


def _create_gl_hook(full_name: str, webhook_url: str, secret: str) -> str:
	client = create_gitlab_client()
	return str(create_gitlab_webhook(client, full_name, webhook_url, secret))


def _delete_gl_hook(full_name: str, webhook_id: str) -> None:
	client = create_gitlab_client()
	delete_gitlab_webhook(client, full_name, int(webhook_id))


PLATFORMS: dict[str, PlatformAdapter] = {
	"github": PlatformAdapter(
		name="github",
		display_name="GitHub",
		hook_path="/github/hook",
		event_header="X-GitHub-Event",
		delivery_header="X-GitHub-Delivery",
		default_secret=GITHUB_WEBHOOK_SECRET,
		extract_repo_name=lambda payload: str((payload.get("repository") or {}).get("full_name") or ""),
		verify_request=lambda headers, body, secret: verify_github_signature(
			body, headers.get("X-Hub-Signature-256", ""), secret,
		),
		parse_event=parse_github_event,
		enrich_event=enrich_github_event,
		fetch_mergeable=fetch_github_pr_mergeable,
		fetch_branches=fetch_github_branches,
		fetch_users=fetch_github_users,
		fetch_accessible_repos=fetch_github_accessible_repos,
		fetch_commit=fetch_github_commit_push,
		get_last_error=get_last_github_error,
		create_webhook_sync=_create_gh_hook,
		delete_webhook_sync=_delete_gh_hook,
	),
	"gitlab": PlatformAdapter(
		name="gitlab",
		display_name="GitLab",
		hook_path="/gitlab/hook",
		event_header="X-Gitlab-Event",
		delivery_header="X-Gitlab-Event-UUID",
		default_secret=GITLAB_WEBHOOK_SECRET,
		extract_repo_name=lambda payload: str((payload.get("project") or {}).get("path_with_namespace") or ""),
		verify_request=lambda headers, _body, secret: verify_gitlab_token(
			headers.get("X-Gitlab-Token", ""), secret,
		),
		parse_event=parse_gitlab_event,
		enrich_event=_enrich_gitlab,
		fetch_mergeable=fetch_gitlab_mr_mergeable,
		fetch_branches=fetch_gitlab_branches,
		fetch_users=fetch_gitlab_users,
		fetch_accessible_repos=fetch_gitlab_accessible_repos,
		fetch_commit=fetch_gitlab_commit_push,
		get_last_error=get_last_gitlab_error,
		create_webhook_sync=_create_gl_hook,
		delete_webhook_sync=_delete_gl_hook,
	),
}


def get_platform(name: str) -> PlatformAdapter | None:
	"""Return the adapter for a source platform name (case-insensitive)."""
	return PLATFORMS.get(name.lower())


def repo_web_url(platform: str, full_name: str) -> str:
	"""Return clickable web URL for a repository, wildcard (`owner/*`), or author/org."""
	cleaned = (full_name or "").strip("/")
	if not cleaned:
		return ""
	if cleaned.endswith("/*"):
		cleaned = cleaned[:-2].strip("/")
	base = GITLAB_URL.rstrip("/") if (platform or "").lower() == "gitlab" else "https://github.com"
	return f"{base}/{cleaned}"


def format_repo_link(platform: str, full_name: str, label: str | None = None, *, bold: bool = False) -> str:
	"""Format an HTML hyperlink for a repository or owner namespace."""
	display = escape(label or full_name)
	inner = f"<b>{display}</b>" if bold else display
	href = repo_web_url(platform, full_name)
	return f'<a href="{escape(href)}">{inner}</a>' if href else (inner if bold else f"<code>{display}</code>")

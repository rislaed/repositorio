"""Unified platform source adapters for incoming webhooks and API operations."""

from __future__ import annotations
import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from html import escape
from typing import Any

from .consts import GITHUB_WEBHOOK_SECRET, GITLAB_URL, GITLAB_WEBHOOK_SECRET
from .events import BaseEvent, PushEvent, RepositoryEvent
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


DEFAULT_GIT_EVENTS: tuple[str, ...] = ("push", "pull_request", "comment", "release", "ci_status")


@dataclass(frozen=True, slots=True)
class PlatformAdapter:
	"""Encapsulates webhook ingestion, parsing, enrichment, API lookup, and UI capabilities."""

	name: str
	display_name: str
	hook_path: str
	event_header: str
	delivery_header: str
	default_secret: str
	extract_repo_name: Callable[[dict], str]
	verify_request: Callable[[Mapping[str, str], bytes, str], bool]
	parse_event: Callable[[str, dict], BaseEvent | None]
	enrich_event: Callable[[BaseEvent, dict], Awaitable[None]]
	fetch_mergeable: Callable[[str, int], Awaitable[bool | None]]
	fetch_branches: Callable[[str], Awaitable[list[str]]]
	fetch_users: Callable[[str], Awaitable[list[str]]]
	fetch_accessible_repos: Callable[[], Awaitable[list[str]]]
	fetch_commit: Callable[[str, str], Awaitable[PushEvent | None]]
	get_last_error: Callable[[], str]
	create_webhook_sync: Callable[[str, str, str], str]
	delete_webhook_sync: Callable[[str, str], None]
	icon: str = "🔌"
	supported_events: tuple[str, ...] = DEFAULT_GIT_EVENTS
	event_label_fn: Callable[[str, Any], str] | None = None
	web_url_fn: Callable[[str], str] | None = None
	manual_hook_fn: Callable[[str, str, str, Any], str] | None = None
	build_dry_run_fn: Callable[[str, Any], BaseEvent] | None = None
	supports_branch_filter: bool = True
	supports_user_filter: bool = True
	supports_path_filter: bool = True
	supports_diff: bool = True
	supports_remote_repos: bool = True
	supports_manual_add: bool = True
	supports_delete: bool = True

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
		icon="🐙",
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
		icon="🦊",
	),
}


def register_platform(adapter: PlatformAdapter, *, override: bool = False) -> PlatformAdapter:
	"""Register a source platform adapter in the global `PLATFORMS` registry."""
	key = adapter.name.strip().lower()
	if key in PLATFORMS and not override:
		if PLATFORMS[key] is adapter:
			return adapter
		raise ValueError(f"Platform {key!r} is already registered")
	PLATFORMS[key] = adapter
	return adapter


def get_platform(name: str) -> PlatformAdapter | None:
	"""Return the adapter for a source platform name (case-insensitive)."""
	return PLATFORMS.get(name.lower())


def get_platform_events(platform: str | None) -> tuple[str, ...]:
	"""Return supported subscription event keys for *platform* (defaults to Git events)."""
	if platform:
		adapter = get_platform(platform)
		if adapter is not None and adapter.supported_events:
			return adapter.supported_events
	return DEFAULT_GIT_EVENTS


def get_event_label(platform: str | None, event_name: str, tr: Any) -> str:
	"""Return UI button label for *event_name* under *platform*."""
	if platform:
		adapter = get_platform(platform)
		if adapter is not None and adapter.event_label_fn is not None:
			return str(adapter.event_label_fn(event_name, tr))
	return event_name


def repo_web_url(platform: str, full_name: str) -> str:
	"""Return clickable web URL for a repository, wildcard (`owner/*`), or source."""
	cleaned = (full_name or "").strip("/")
	if not cleaned:
		return ""
	plat = (platform or "").lower()
	adapter = get_platform(plat)
	if adapter is not None and adapter.web_url_fn is not None:
		return str(adapter.web_url_fn(cleaned) or "")
	if plat not in ("github", "gitlab"):
		return ""
	if cleaned.endswith("/*"):
		cleaned = cleaned[:-2].strip("/")
	base = GITLAB_URL.rstrip("/") if plat == "gitlab" else "https://github.com"
	return f"{base}/{cleaned}"


def format_repo_link(platform: str, full_name: str, label: str | None = None, *, bold: bool = False) -> str:
	"""Format an HTML hyperlink for a repository or owner namespace."""
	display = escape(label or full_name)
	inner = f"<b>{display}</b>" if bold else display
	href = repo_web_url(platform, full_name)
	return f'<a href="{escape(href)}">{inner}</a>' if href else (inner if bold else f"<code>{display}</code>")

"""Async enrichment for GitLab webhook events using REST API v4."""

from __future__ import annotations
import asyncio
import logging
from urllib.parse import quote

import aiohttp

from ..consts import AVATAR_DOWNLOAD_SIZE, GITLAB_BOT_TOKEN, MAX_COMMITS_HEAD, MAX_COMMITS_TAIL
from ..events import CommitInfo, FileDiff, PushEvent, ReleaseEvent, RepositoryEvent
from ..utils.avatars import gravatar_avatar_url
from ..utils.text import split_commit_message

log = logging.getLogger(__name__)

_API_BASE = "https://gitlab.com/api/v4"


def _gitlab_headers() -> dict[str, str]:
	return {"PRIVATE-TOKEN": GITLAB_BOT_TOKEN} if GITLAB_BOT_TOKEN else {}


async def _fetch_json(session: aiohttp.ClientSession, url: str) -> dict | list | None:
	try:
		async with session.get(url, headers=_gitlab_headers(), timeout=aiohttp.ClientTimeout(total=6)) as resp:
			if resp.status != 200:
				return None
			return await resp.json()
	except Exception:
		log.debug("GitLab enrichment request failed for %s", url, exc_info=True)
		return None


def _count_patch_changes(patch: str) -> tuple[int, int]:
	additions = 0
	deletions = 0
	for line in patch.splitlines():
		if line.startswith("+") and not line.startswith("+++"):
			additions += 1
		elif line.startswith("-") and not line.startswith("---"):
			deletions += 1
	return additions, deletions


async def _resolve_avatar_by_email(session: aiohttp.ClientSession, email: str) -> str:
	if not email:
		return ""
	data = await _fetch_json(
		session, f"{_API_BASE}/avatar?email={quote(email, safe='')}&size={AVATAR_DOWNLOAD_SIZE}",
	)
	if isinstance(data, dict) and data.get("avatar_url"):
		return str(data["avatar_url"])
	return ""


async def _enrich_push(session: aiohttp.ClientSession, event: PushEvent) -> None:
	if not event.commits:
		return

	encoded_proj = quote(event.repository, safe="")
	if len(event.commits) <= 20:
		targets = event.commits
	else:
		targets = event.commits[:MAX_COMMITS_HEAD] + event.commits[-MAX_COMMITS_TAIL:]

	include_patches = len(event.commits) == 1

	async def _fetch_commit(commit: CommitInfo) -> None:
		if not commit.sha:
			return
		base = f"{_API_BASE}/projects/{encoded_proj}/repository/commits/{quote(commit.sha, safe='')}"
		if include_patches:
			commit_data, diff_data = await asyncio.gather(
				_fetch_json(session, base),
				_fetch_json(session, f"{base}/diff"),
			)
		else:
			commit_data = await _fetch_json(session, base)
			diff_data = None

		if isinstance(commit_data, dict):
			stats = commit_data.get("stats") or {}
			commit.additions = int(stats.get("additions", 0))
			commit.deletions = int(stats.get("deletions", 0))
			raw_msg = str(commit_data.get("message") or "")
			if raw_msg and not commit.description:
				title, desc = split_commit_message(raw_msg, str(commit_data.get("title") or ""))
				if not commit.message:
					commit.message = title
				commit.description = desc
			if not commit.author.avatar_url or "gravatar.com" in commit.author.avatar_url:
				email = str(commit_data.get("author_email") or "")
				if email and not commit.author.fallback_avatar_url:
					commit.author.fallback_avatar_url = gravatar_avatar_url(email)
				resolved = await _resolve_avatar_by_email(session, email)
				if resolved:
					commit.author.avatar_url = resolved
				elif not commit.author.avatar_url and commit.author.fallback_avatar_url:
					commit.author.avatar_url = commit.author.fallback_avatar_url

		if isinstance(diff_data, list):
			parsed_files: list[FileDiff] = []
			for item in diff_data:
				if not isinstance(item, dict):
					continue
				path = str(item.get("new_path") or item.get("old_path") or "")
				if not path:
					continue
				if item.get("new_file"):
					status = "added"
				elif item.get("deleted_file"):
					status = "removed"
				elif item.get("renamed_file"):
					status = "renamed"
				else:
					status = "modified"
				patch = str(item.get("diff") or "")
				f_add, f_del = _count_patch_changes(patch)
				parsed_files.append(FileDiff(
					path=path,
					status=status,
					additions=f_add,
					deletions=f_del,
					patch=patch,
				))
			commit.files_changed_override = len(parsed_files)
			commit.files = parsed_files

	await asyncio.gather(*(_fetch_commit(c) for c in targets))
	event.additions = sum(c.additions for c in targets)
	event.deletions = sum(c.deletions for c in targets)


async def _enrich_release(session: aiohttp.ClientSession, event: ReleaseEvent) -> None:
	if (event.author.avatar_url and "gravatar.com" not in event.author.avatar_url) or not event.commit_sha:
		return
	encoded_proj = quote(event.repository, safe="")
	commit_data = await _fetch_json(
		session, f"{_API_BASE}/projects/{encoded_proj}/repository/commits/{quote(event.commit_sha, safe='')}",
	)
	if isinstance(commit_data, dict):
		email = str(commit_data.get("author_email") or "")
		if email and not event.author.fallback_avatar_url:
			event.author.fallback_avatar_url = gravatar_avatar_url(email)
		avatar = await _resolve_avatar_by_email(session, email)
		if avatar:
			event.author.avatar_url = avatar
		elif not event.author.avatar_url and event.author.fallback_avatar_url:
			event.author.avatar_url = event.author.fallback_avatar_url


async def enrich_gitlab_event(event: RepositoryEvent) -> None:
	"""Fill commit diff stats, patches, and avatars omitted from GitLab payloads."""
	if not GITLAB_BOT_TOKEN:
		return
	if isinstance(event, PushEvent):
		async with aiohttp.ClientSession() as session:
			await _enrich_push(session, event)
	elif isinstance(event, ReleaseEvent):
		async with aiohttp.ClientSession() as session:
			await _enrich_release(session, event)


async def fetch_gitlab_branches(project_full_name: str, per_page: int = 100) -> list[str]:
	"""Fetch existing branch names for a GitLab project using the logged-in token."""
	if not GITLAB_BOT_TOKEN:
		return []
	encoded_proj = quote(project_full_name, safe="")
	async with aiohttp.ClientSession() as session:
		data = await _fetch_json(
			session, f"{_API_BASE}/projects/{encoded_proj}/repository/branches?per_page={per_page}",
		)
	if not isinstance(data, list):
		return []
	names = [str(item["name"]) for item in data if isinstance(item, dict) and item.get("name")]
	priority = {"main": 0, "master": 1, "develop": 2, "dev": 3}
	return sorted(names, key=lambda n: (priority.get(n, 10), n.lower()))


async def fetch_gitlab_users(project_full_name: str, per_page: int = 40) -> list[str]:
	"""Fetch project members / contributors for a GitLab project."""
	if not GITLAB_BOT_TOKEN:
		return []
	encoded_proj = quote(project_full_name, safe="")
	async with aiohttp.ClientSession() as session:
		data = await _fetch_json(
			session, f"{_API_BASE}/projects/{encoded_proj}/members/all?per_page={per_page}",
		)
	if not isinstance(data, list):
		return []
	seen: dict[str, str] = {}
	for item in data:
		if isinstance(item, dict) and item.get("username"):
			username = str(item["username"])
			seen.setdefault(username.lower(), username)
	return list(seen.values())


async def fetch_gitlab_accessible_repos(max_pages: int = 3) -> list[str]:
	"""List projects accessible by the logged-in GitLab token (personal & groups)."""
	if not GITLAB_BOT_TOKEN:
		return []
	repos: list[str] = []
	seen: set[str] = set()
	async with aiohttp.ClientSession() as session:
		for page in range(1, max_pages + 1):
			data = await _fetch_json(
				session,
				f"{_API_BASE}/projects?membership=true&simple=true&per_page=100&page={page}"
				"&order_by=last_activity_at",
			)
			if not isinstance(data, list) or not data:
				break
			for item in data:
				if isinstance(item, dict) and item.get("path_with_namespace"):
					fn = str(item["path_with_namespace"])
					if fn.lower() not in seen:
						seen.add(fn.lower())
						repos.append(fn)
			if len(data) < 100:
				break
	return repos

"""Async enrichment for GitHub webhook events using REST API v3."""

from __future__ import annotations
import asyncio
import logging
from urllib.parse import quote

import aiohttp

from ..consts import GITHUB_BOT_TOKEN, MAX_COMMITS_DISPLAYED, MAX_COMMITS_HEAD, MAX_COMMITS_TAIL
from ..events import CommentEvent, FileDiff, PullRequestEvent, PushEvent, ReleaseEvent, RepositoryEvent, UserInfo
from ..utils.avatars import gravatar_avatar_url
from ..utils.text import split_commit_message

log = logging.getLogger(__name__)

_API_BASE = "https://api.github.com"


def _github_headers() -> dict[str, str]:
	headers = {
		"Accept": "application/vnd.github+json",
		"X-GitHub-Api-Version": "2022-11-28",
	}
	if GITHUB_BOT_TOKEN:
		headers["Authorization"] = f"Bearer {GITHUB_BOT_TOKEN}"
	return headers


async def _fetch_json(session: aiohttp.ClientSession, url: str) -> dict | list | None:
	try:
		async with session.get(url, headers=_github_headers(), timeout=aiohttp.ClientTimeout(total=6)) as resp:
			if resp.status != 200:
				return None
			return await resp.json()
	except Exception:
		log.debug("GitHub enrichment request failed for %s", url, exc_info=True)
		return None


async def enrich_github_event(event: RepositoryEvent, payload: dict) -> None:
	"""Fill in fields omitted from GitHub webhook payloads (stats, PR links, branch, reply parent)."""
	if not GITHUB_BOT_TOKEN:
		return

	async with aiohttp.ClientSession() as session:
		if isinstance(event, PushEvent):
			await _enrich_push(session, event)
		elif isinstance(event, PullRequestEvent):
			await _enrich_pull_request(session, event)
		elif isinstance(event, CommentEvent):
			await _enrich_comment(session, event, payload)
		elif isinstance(event, ReleaseEvent):
			await _enrich_release(session, event)


async def _enrich_push(session: aiohttp.ClientSession, event: PushEvent) -> None:
	if len(event.commits) <= 20:
		targets = event.commits
	else:
		targets = event.commits[:MAX_COMMITS_HEAD] + event.commits[-MAX_COMMITS_TAIL:]

	async def _fetch_commit(commit):
		if not commit.sha:
			return
		commit_data, pulls_data = await asyncio.gather(
			_fetch_json(session, f"{_API_BASE}/repos/{event.repository}/commits/{commit.sha}"),
			_fetch_json(session, f"{_API_BASE}/repos/{event.repository}/commits/{commit.sha}/pulls"),
		)
		if isinstance(commit_data, dict):
			stats = commit_data.get("stats", {})
			commit.additions = int(stats.get("additions", 0))
			commit.deletions = int(stats.get("deletions", 0))
			raw_msg = (commit_data.get("commit") or {}).get("message", "")
			if raw_msg and not commit.description:
				title, desc = split_commit_message(raw_msg)
				if not commit.message:
					commit.message = title
				commit.description = desc
			files = commit_data.get("files")
			if isinstance(files, list):
				commit.files_changed_override = len(files)
				commit.files = [
					FileDiff(
						path=str(f.get("filename") or ""),
						status=str(f.get("status") or "modified"),
						additions=int(f.get("additions", 0)),
						deletions=int(f.get("deletions", 0)),
						patch=str(f.get("patch") or ""),
					)
					for f in files
					if isinstance(f, dict) and f.get("filename")
				]
			author_obj = commit_data.get("author") or {}
			if isinstance(author_obj, dict) and author_obj.get("avatar_url"):
				commit.author.avatar_url = author_obj["avatar_url"]
			git_email = str(((commit_data.get("commit") or {}).get("author") or {}).get("email") or "")
			if git_email and not commit.author.fallback_avatar_url:
				commit.author.fallback_avatar_url = gravatar_avatar_url(git_email)

		if isinstance(pulls_data, list):
			commit.associated_prs = [
				int(pr["number"]) for pr in pulls_data if isinstance(pr, dict) and "number" in pr
			]

	await asyncio.gather(*(_fetch_commit(c) for c in targets))
	event.additions = sum(c.additions for c in targets)
	event.deletions = sum(c.deletions for c in targets)


async def fetch_github_pr_mergeable(repo_full_name: str, pr_number: int) -> bool | None:
	"""Query GitHub REST API once for PR mergeable flag."""
	if not GITHUB_BOT_TOKEN:
		return None
	async with aiohttp.ClientSession() as session:
		data = await _fetch_json(session, f"{_API_BASE}/repos/{repo_full_name}/pulls/{pr_number}")
		if isinstance(data, dict) and data.get("mergeable") is not None:
			return bool(data["mergeable"])
	return None


async def _enrich_pull_request(session: aiohttp.ClientSession, event: PullRequestEvent) -> None:
	if event.action != "opened" or event.mergeable is not None:
		return

	url = f"{_API_BASE}/repos/{event.repository}/pulls/{event.number}"
	data = await _fetch_json(session, url)
	if isinstance(data, dict) and data.get("mergeable") is not None:
		event.mergeable = bool(data["mergeable"])


async def _enrich_comment(session: aiohttp.ClientSession, event: CommentEvent, payload: dict) -> None:
	# 1. Resolve PR head branch for issue_comment on PRs
	if event.context_type == "pull_request" and not event.context_branch and event.context_ref:
		pr_data = await _fetch_json(
			session, f"{_API_BASE}/repos/{event.repository}/pulls/{event.context_ref}",
		)
		if isinstance(pr_data, dict):
			event.context_branch = pr_data.get("head", {}).get("ref", "")

	# 2. Resolve branch for commit_comment
	if event.context_type == "commit" and not event.context_branch and event.context_ref:
		branches = await _fetch_json(
			session, f"{_API_BASE}/repos/{event.repository}/commits/{event.context_ref}/branches-where-head",
		)
		if isinstance(branches, list) and branches:
			event.context_branch = branches[0].get("name", "")
		if not event.context_branch:
			default_branch = payload.get("repository", {}).get("default_branch", "")
			if default_branch:
				event.context_branch = default_branch

	# 3. Resolve parent comment for pull_request_review_comment replies
	comment = payload.get("comment", {})
	parent_id = comment.get("in_reply_to_id")
	if parent_id and not event.reply_to_body:
		parent = await _fetch_json(
			session, f"{_API_BASE}/repos/{event.repository}/pulls/comments/{parent_id}",
		)
		if isinstance(parent, dict):
			event.reply_to_body = parent.get("body", "")
			user = parent.get("user") or {}
			event.reply_to_author = UserInfo(
				username=user.get("login", "unknown"),
				display_name=user.get("login", "unknown"),
				avatar_url=user.get("avatar_url", ""),
			)


async def _enrich_release(session: aiohttp.ClientSession, event: ReleaseEvent) -> None:
	if event.tag and not event.commit_sha:
		data = await _fetch_json(
			session, f"{_API_BASE}/repos/{event.repository}/commits/{quote(event.tag, safe='')}",
		)
		if isinstance(data, dict) and data.get("sha"):
			event.commit_sha = str(data["sha"])

	if not event.branch and event.commit_sha:
		branches = await _fetch_json(
			session, f"{_API_BASE}/repos/{event.repository}/commits/{event.commit_sha}/branches-where-head",
		)
		if isinstance(branches, list) and branches:
			event.branch = branches[0].get("name", "")


async def fetch_github_branches(repo_full_name: str, per_page: int = 100) -> list[str]:
	"""Fetch existing branch names for a GitHub repository using the logged-in token."""
	if not GITHUB_BOT_TOKEN:
		return []
	async with aiohttp.ClientSession() as session:
		data = await _fetch_json(session, f"{_API_BASE}/repos/{repo_full_name}/branches?per_page={per_page}")
	if not isinstance(data, list):
		return []
	names = [str(item["name"]) for item in data if isinstance(item, dict) and item.get("name")]
	priority = {"main": 0, "master": 1, "develop": 2, "dev": 3}
	return sorted(names, key=lambda n: (priority.get(n, 10), n.lower()))


async def fetch_github_users(repo_full_name: str, per_page: int = 40) -> list[str]:
	"""Fetch known contributors / collaborators for a GitHub repository."""
	if not GITHUB_BOT_TOKEN:
		return []
	async with aiohttp.ClientSession() as session:
		collab_data, contrib_data = await asyncio.gather(
			_fetch_json(session, f"{_API_BASE}/repos/{repo_full_name}/collaborators?per_page={per_page}"),
			_fetch_json(session, f"{_API_BASE}/repos/{repo_full_name}/contributors?per_page={per_page}&anon=false"),
		)
	seen: dict[str, str] = {}
	for dataset in (collab_data, contrib_data):
		if isinstance(dataset, list):
			for item in dataset:
				if isinstance(item, dict) and item.get("login"):
					login = str(item["login"])
					seen.setdefault(login.lower(), login)
	return list(seen.values())


async def fetch_github_accessible_repos(max_pages: int = 3) -> list[str]:
	"""List repositories accessible by the logged-in GitHub token (personal & orgs)."""
	if not GITHUB_BOT_TOKEN:
		return []
	repos: list[str] = []
	seen: set[str] = set()
	async with aiohttp.ClientSession() as session:
		for page in range(1, max_pages + 1):
			data = await _fetch_json(
				session,
				f"{_API_BASE}/user/repos?per_page=100&page={page}"
				"&affiliation=owner,collaborator,organization_member&sort=updated",
			)
			if not isinstance(data, list) or not data:
				break
			for item in data:
				if isinstance(item, dict) and item.get("full_name"):
					fn = str(item["full_name"])
					if fn.lower() not in seen:
						seen.add(fn.lower())
						repos.append(fn)
			if len(data) < 100:
				break
	return repos

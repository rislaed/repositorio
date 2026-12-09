"""Async enrichment for GitLab webhook events using REST API v4."""

from __future__ import annotations
import asyncio
import logging
from urllib.parse import quote, urlparse

import aiohttp

from ..consts import AVATAR_DOWNLOAD_SIZE, GITLAB_BOT_TOKEN, GITLAB_URL, MAX_COMMITS_HEAD, MAX_COMMITS_TAIL
from ..events import CommentEvent, CommitInfo, FileDiff, PullRequestEvent, PushEvent, ReleaseEvent, RepositoryEvent, UserInfo
from ..utils.avatars import gravatar_avatar_url
from ..utils.text import split_commit_message

log = logging.getLogger(__name__)

_API_BASE = f"{GITLAB_URL}/api/v4"
_last_fetch_error: str = ""


def get_last_gitlab_error() -> str:
	return _last_fetch_error


def _gitlab_headers(*, authenticated: bool = True) -> dict[str, str]:
	return {"PRIVATE-TOKEN": GITLAB_BOT_TOKEN} if (authenticated and GITLAB_BOT_TOKEN) else {}


def _api_base_for_payload(payload: dict | None) -> str:
	if isinstance(payload, dict):
		web_url = str((payload.get("project") or {}).get("web_url") or "").strip()
		if web_url:
			parsed = urlparse(web_url)
			if parsed.scheme and parsed.netloc:
				return f"{parsed.scheme}://{parsed.netloc}/api/v4"
	return _API_BASE


async def _fetch_json(session: aiohttp.ClientSession, url: str, *, allow_anon_fallback: bool = True) -> dict | list | None:
	try:
		async with session.get(url, headers=_gitlab_headers(authenticated=True), timeout=aiohttp.ClientTimeout(total=10)) as resp:
			if resp.status in (401, 403) and allow_anon_fallback and GITLAB_BOT_TOKEN:
				async with session.get(url, headers=_gitlab_headers(authenticated=False), timeout=aiohttp.ClientTimeout(total=10)) as anon_resp:
					if anon_resp.status == 200:
						return await anon_resp.json()
					log.warning("GitLab API GET %s -> HTTP %d (anon fallback HTTP %d)", url, resp.status, anon_resp.status)
					return None
			if resp.status != 200:
				log.warning("GitLab API GET %s -> HTTP %d", url, resp.status)
				return None
			return await resp.json()
	except Exception as exc:
		log.warning("GitLab API GET %s failed: %s", url, exc)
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


async def _enrich_push(session: aiohttp.ClientSession, event: PushEvent, api_base: str = _API_BASE) -> None:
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
		base = f"{api_base}/projects/{encoded_proj}/repository/commits/{quote(commit.sha, safe='')}"
		if include_patches:
			commit_data, diff_data = await asyncio.gather(
				_fetch_json(session, f"{base}?stats=true"),
				_fetch_json(session, f"{base}/diff?per_page=100"),
			)
		else:
			commit_data = await _fetch_json(session, f"{base}?stats=true")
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
			if commit.additions == 0 and commit.deletions == 0 and parsed_files:
				commit.additions = sum(f.additions for f in parsed_files)
				commit.deletions = sum(f.deletions for f in parsed_files)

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


def _find_parent_note_in_discussions(discussions: list | dict | None, discussion_id: str, note_id: str) -> dict | None:
	if isinstance(discussions, dict):
		notes = discussions.get("notes") or []
	elif isinstance(discussions, list):
		notes = None
		for disc in discussions:
			if isinstance(disc, dict) and str(disc.get("id") or "") == discussion_id:
				notes = disc.get("notes") or []
				break
		if notes is None:
			return None
	else:
		return None

	prev_note: dict | None = None
	for note in notes:
		if not isinstance(note, dict):
			continue
		if note_id and str(note.get("id") or "") == note_id:
			return prev_note
		prev_note = note
	return notes[0] if len(notes) > 1 else None


async def _enrich_comment(session: aiohttp.ClientSession, event: CommentEvent, payload: dict) -> None:
	encoded_proj = quote(event.repository, safe="")
	attrs = payload.get("object_attributes") or {}
	discussion_id = str(attrs.get("discussion_id") or "")

	if event.context_type == "pull_request" and event.context_ref:
		if not event.context_branch or not event.context_title:
			mr_data = await _fetch_json(
				session, f"{_API_BASE}/projects/{encoded_proj}/merge_requests/{quote(event.context_ref, safe='')}",
			)
			if isinstance(mr_data, dict):
				if not event.context_branch:
					event.context_branch = str(mr_data.get("source_branch") or mr_data.get("target_branch") or "")
				if not event.context_title:
					event.context_title = str(mr_data.get("title") or "")

		if discussion_id and not event.reply_to_body:
			disc_data = await _fetch_json(
				session,
				f"{_API_BASE}/projects/{encoded_proj}/merge_requests/{quote(event.context_ref, safe='')}/discussions/{quote(discussion_id, safe='')}",
			)
			parent = _find_parent_note_in_discussions(disc_data, discussion_id, event.comment_id)
			if parent is not None:
				event.reply_to_body = str(parent.get("body") or "")
				event.reply_to_comment_id = str(parent.get("id") or "")
				u = parent.get("author") or {}
				if isinstance(u, dict):
					uname = str(u.get("username") or "unknown")
					event.reply_to_author = UserInfo(
						username=uname,
						display_name=str(u.get("name") or uname),
						avatar_url=str(u.get("avatar_url") or ""),
					)

	elif event.context_type == "commit" and event.context_ref:
		base_commit = f"{_API_BASE}/projects/{encoded_proj}/repository/commits/{quote(event.context_ref, safe='')}"
		commit_data = None
		if not event.context_title:
			commit_data = await _fetch_json(session, base_commit)
			if isinstance(commit_data, dict):
				title, _ = split_commit_message(str(commit_data.get("message") or ""), str(commit_data.get("title") or ""))
				event.context_title = title

		if not event.context_branch:
			refs_data = await _fetch_json(session, f"{base_commit}/refs?type=branch")
			if isinstance(refs_data, list) and refs_data:
				branch_names = [str(r.get("name") or "") for r in refs_data if isinstance(r, dict) and r.get("name")]
				default_branch = str((payload.get("project") or {}).get("default_branch") or "")
				if default_branch and default_branch in branch_names:
					event.context_branch = default_branch
				elif branch_names:
					event.context_branch = branch_names[0]
			if not event.context_branch:
				default_branch = str((payload.get("project") or {}).get("default_branch") or "")
				if default_branch:
					event.context_branch = default_branch

		if discussion_id and not event.reply_to_body:
			disc_list = await _fetch_json(session, f"{base_commit}/discussions")
			parent = _find_parent_note_in_discussions(disc_list, discussion_id, event.comment_id)
			if parent is not None:
				event.reply_to_body = str(parent.get("body") or "")
				event.reply_to_comment_id = str(parent.get("id") or "")
				u = parent.get("author") or {}
				if isinstance(u, dict):
					uname = str(u.get("username") or "unknown")
					event.reply_to_author = UserInfo(
						username=uname,
						display_name=str(u.get("name") or uname),
						avatar_url=str(u.get("avatar_url") or ""),
					)


async def fetch_gitlab_commit_push(project_full_name: str, commit_sha: str) -> PushEvent | None:
	"""Fetch a single commit via GitLab REST API v4 and build a PushEvent with file patches."""
	encoded_proj = quote(project_full_name, safe="")
	base = f"{_API_BASE}/projects/{encoded_proj}/repository/commits/{quote(commit_sha, safe='')}"
	async with aiohttp.ClientSession() as session:
		commit_data, diff_data, refs_data = await asyncio.gather(
			_fetch_json(session, f"{base}?stats=true"),
			_fetch_json(session, f"{base}/diff?per_page=100"),
			_fetch_json(session, f"{base}/refs?type=branch"),
		)
	if not isinstance(commit_data, dict):
		return None
	title, desc = split_commit_message(str(commit_data.get("message") or ""), str(commit_data.get("title") or ""))
	email = str(commit_data.get("author_email") or "")
	author_name = str(commit_data.get("author_name") or "unknown")
	fallback_url = gravatar_avatar_url(email)
	async with aiohttp.ClientSession() as session:
		avatar_url = await _resolve_avatar_by_email(session, email)
	author = UserInfo(
		username=email or author_name,
		display_name=author_name,
		avatar_url=avatar_url or fallback_url,
		fallback_avatar_url=fallback_url,
	)
	parsed_files: list[FileDiff] = []
	if isinstance(diff_data, list):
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
			parsed_files.append(FileDiff(path=path, status=status, additions=f_add, deletions=f_del, patch=patch))
	stats = commit_data.get("stats") or {}
	c_add = int(stats.get("additions", 0))
	c_del = int(stats.get("deletions", 0))
	if c_add == 0 and c_del == 0 and parsed_files:
		c_add = sum(f.additions for f in parsed_files)
		c_del = sum(f.deletions for f in parsed_files)
	branch = ""
	if isinstance(refs_data, list) and refs_data:
		branch = str(refs_data[0].get("name") or "")
	sha = str(commit_data.get("id") or commit_sha)
	parent_ids = commit_data.get("parent_ids") or []
	before_sha = str(parent_ids[0]) if parent_ids else ""
	return PushEvent(
		repository=project_full_name,
		platform="gitlab",
		branch=branch,
		forced=False,
		before_sha=before_sha,
		after_sha=sha,
		sender=author,
		additions=c_add,
		deletions=c_del,
		url=str(commit_data.get("web_url") or f"{GITLAB_URL}/{project_full_name}/-/commit/{sha}"),
		commits=[
			CommitInfo(
				sha=sha,
				message=title or sha[:8],
				description=desc,
				author=author,
				additions=c_add,
				deletions=c_del,
				files_changed_override=len(parsed_files),
				files=parsed_files,
			)
		],
	)


async def _enrich_pull_request(session: aiohttp.ClientSession, event: PullRequestEvent) -> None:
	if not event.number or not event.repository:
		return
	encoded_proj = quote(event.repository, safe="")
	base = f"{_API_BASE}/projects/{encoded_proj}/merge_requests/{event.number}"

	async def _fetch_mr_commits_count() -> None:
		if event.commits_count > 0:
			return
		url = f"{base}/commits?per_page=100"
		try:
			async with session.get(url, headers=_gitlab_headers(authenticated=True), timeout=aiohttp.ClientTimeout(total=8)) as resp:
				if resp.status in (401, 403) and GITLAB_BOT_TOKEN:
					async with session.get(url, headers=_gitlab_headers(authenticated=False), timeout=aiohttp.ClientTimeout(total=8)) as anon_resp:
						if anon_resp.status == 200:
							total_hdr = anon_resp.headers.get("X-Total", "")
							data = await anon_resp.json()
							event.commits_count = int(total_hdr) if total_hdr.isdigit() else (len(data) if isinstance(data, list) else 0)
							return
				if resp.status == 200:
					total_hdr = resp.headers.get("X-Total", "")
					data = await resp.json()
					event.commits_count = int(total_hdr) if total_hdr.isdigit() else (len(data) if isinstance(data, list) else 0)
		except Exception:
			log.debug("GitLab MR commits fetch failed for %s!%d", event.repository, event.number, exc_info=True)

	async def _fetch_mr_diffs() -> None:
		if event.files_changed > 0 or event.additions > 0 or event.deletions > 0:
			return
		diffs = await _fetch_json(session, f"{base}/diffs?per_page=100")
		if isinstance(diffs, list) and diffs:
			event.files_changed = len(diffs)
			total_add = 0
			total_del = 0
			for item in diffs:
				if isinstance(item, dict):
					f_add, f_del = _count_patch_changes(str(item.get("diff") or ""))
					total_add += f_add
					total_del += f_del
			event.additions = total_add
			event.deletions = total_del

	async def _fetch_mr_details() -> None:
		if event.description and (event.action != "opened" or event.mergeable is not None):
			return
		mr_data = await _fetch_json(session, base)
		if isinstance(mr_data, dict):
			if not event.description and mr_data.get("description"):
				event.description = str(mr_data["description"])
			if event.action == "opened" and event.mergeable is None:
				status = mr_data.get("detailed_merge_status") or mr_data.get("merge_status")
				if status in ("can_be_merged", "mergeable"):
					event.mergeable = True
				elif status in ("cannot_be_merged", "conflict", "cannot_be_merged_recheck"):
					event.mergeable = False

	await asyncio.gather(_fetch_mr_commits_count(), _fetch_mr_diffs(), _fetch_mr_details())


async def enrich_gitlab_event(event: RepositoryEvent, payload: dict | None = None) -> None:
	"""Fill commit diff stats, patches, MR counts/diffs/body, comment context/replies, and avatars omitted from GitLab payloads."""
	api_base = _api_base_for_payload(payload)
	if isinstance(event, PushEvent):
		async with aiohttp.ClientSession() as session:
			await _enrich_push(session, event, api_base=api_base)
	elif isinstance(event, PullRequestEvent):
		async with aiohttp.ClientSession() as session:
			await _enrich_pull_request(session, event)
	elif isinstance(event, CommentEvent):
		async with aiohttp.ClientSession() as session:
			await _enrich_comment(session, event, payload or {})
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
	global _last_fetch_error
	_last_fetch_error = ""
	if not GITLAB_BOT_TOKEN:
		_last_fetch_error = "REPOSITORIO_GITLAB_TOKEN is empty"
		return []
	repos: list[str] = []
	seen: set[str] = set()
	async with aiohttp.ClientSession() as session:
		for page in range(1, max_pages + 1):
			url = (
				f"{_API_BASE}/projects?membership=true&simple=true&per_page=100&page={page}"
				"&order_by=last_activity_at"
			)
			try:
				async with session.get(url, headers=_gitlab_headers(authenticated=True), timeout=aiohttp.ClientTimeout(total=8)) as resp:
					if resp.status != 200:
						_last_fetch_error = f"HTTP {resp.status}"
						log.warning("GitLab /projects returned HTTP %d", resp.status)
						break
					data = await resp.json()
			except Exception as exc:
				_last_fetch_error = str(exc)
				log.warning("GitLab /projects failed: %s", exc)
				break
			if not isinstance(data, list) or not data:
				break
			for item in data:
				if isinstance(item, dict) and item.get("path_with_namespace"):
					fn = str(item["path_with_namespace"])
					ns_obj = item.get("namespace")
					if isinstance(ns_obj, dict) and ns_obj.get("full_path") and ns_obj.get("kind"):
						_namespace_kinds[str(ns_obj["full_path"]).lower()] = str(ns_obj["kind"]).lower()
					if fn.lower() not in seen:
						seen.add(fn.lower())
						repos.append(fn)
			if len(data) < 100:
				break

		# Also include projects belonging to accessible groups (e.g. shared groups)
		if not _last_fetch_error:
			groups_data = await _fetch_json(
				session, f"{_API_BASE}/groups?min_access_level=10&per_page=100", allow_anon_fallback=False,
			)
			if isinstance(groups_data, list):
				for grp in groups_data[:20]:
					gid = grp.get("id") if isinstance(grp, dict) else None
					if isinstance(grp, dict) and grp.get("full_path"):
						_namespace_kinds[str(grp["full_path"]).lower()] = "group"
					if not gid:
						continue
					gprojs = await _fetch_json(
						session,
						f"{_API_BASE}/groups/{gid}/projects?include_subgroups=true&simple=true&per_page=100",
						allow_anon_fallback=False,
					)
					if isinstance(gprojs, list):
						for item in gprojs:
							if isinstance(item, dict) and item.get("path_with_namespace"):
								fn = str(item["path_with_namespace"])
								if fn.lower() not in seen:
									seen.add(fn.lower())
									repos.append(fn)
	return repos


_namespace_kinds: dict[str, str] = {}


def is_gitlab_group(namespace: str) -> bool | None:
	"""Return cached namespace kind (`True` for group, `False` for user, `None` if unknown)."""
	kind = _namespace_kinds.get(namespace.strip("/").lower())
	if kind is None:
		return None
	return kind == "group"

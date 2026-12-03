"""GitLab webhook event parser — converts raw payloads into unified event models."""

from __future__ import annotations
import re
from urllib.parse import quote

from ..events import (
	CIStatusEvent,
	CommitInfo,
	CommentEvent,
	FileDiff,
	PullRequestEvent,
	PushEvent,
	ReleaseEvent,
	RepositoryEvent,
	UserInfo,
)
from ..utils.avatars import gravatar_avatar_url
from ..utils.text import split_commit_message

_ZERO_SHA = "0" * 40
_PRERELEASE_RE = re.compile(r"(?:^|[-._])(alpha|beta|rc|pre|dev|nightly|snapshot)[0-9.]*(?:$|[-._])", re.IGNORECASE)


def parse_gitlab_event(event_type: str, payload: dict) -> RepositoryEvent | None:
	"""Parse a GitLab webhook payload into a unified RepositoryEvent."""
	match event_type:
		case "Push Hook":
			return _parse_push(payload)
		case "Merge Request Hook":
			return _parse_merge_request(payload)
		case "Note Hook":
			return _parse_note(payload)
		case "Release Hook":
			return _parse_release(payload)
		case "Pipeline Hook":
			return _parse_pipeline(payload)
		case _:
			return None


def _repo_name(payload: dict) -> str:
	project = payload.get("project") or {}
	return project.get("path_with_namespace", "")


def _parse_push(payload: dict) -> PushEvent | None:
	ref = payload.get("ref", "")
	if not ref.startswith("refs/heads/"):
		return None

	after = payload.get("after", "")
	if after == _ZERO_SHA and not payload.get("commits"):
		return None

	branch = ref.removeprefix("refs/heads/")
	sender = UserInfo(
		username=payload.get("user_username") or payload.get("user_name") or "unknown",
		display_name=payload.get("user_name") or payload.get("user_username") or "unknown",
		avatar_url=payload.get("user_avatar") or "",
	)

	commits: list[CommitInfo] = []
	raw_commits = payload.get("commits", [])
	for commit in raw_commits:
		author_data = commit.get("author") or {}
		author_name = author_data.get("name") or sender.display_name
		author_email = str(author_data.get("email") or "")
		fallback_url = gravatar_avatar_url(author_email)
		author_username = author_data.get("username") or (
			sender.username if author_name == sender.display_name else author_name
		)
		added_paths = commit.get("added", [])
		modified_paths = commit.get("modified", [])
		removed_paths = commit.get("removed", [])
		commit_files = [
			*(FileDiff(path=p, status="modified") for p in modified_paths),
			*(FileDiff(path=p, status="added") for p in added_paths),
			*(FileDiff(path=p, status="removed") for p in removed_paths),
		]
		title, desc = split_commit_message(commit.get("message", ""), commit.get("title", ""))
		commits.append(CommitInfo(
			sha=commit.get("id", ""),
			message=title,
			description=desc,
			author=UserInfo(
				username=author_username,
				display_name=author_name,
				avatar_url=(sender.avatar_url if author_username == sender.username else "") or fallback_url,
				fallback_avatar_url=fallback_url,
			),
			files_added=len(added_paths),
			files_modified=len(modified_paths),
			files_removed=len(removed_paths),
			files=commit_files,
		))

	before = payload.get("before", "")
	total_commits = payload.get("total_commits_count", len(commits))
	forced = bool(before and before != _ZERO_SHA and after != _ZERO_SHA and total_commits == 0)
	repo_name = _repo_name(payload)
	web_url = (payload.get("project") or {}).get("web_url") or (f"https://gitlab.com/{repo_name}" if repo_name else "")
	if len(raw_commits) == 1 and raw_commits[0].get("url"):
		event_url = raw_commits[0]["url"]
	elif web_url and before and before != _ZERO_SHA and after and after != _ZERO_SHA:
		event_url = f"{web_url}/-/compare/{before}...{after}"
	elif web_url and after and after != _ZERO_SHA:
		event_url = f"{web_url}/-/commit/{after}"
	elif web_url and branch:
		event_url = f"{web_url}/-/tree/{quote(branch, safe='/')}"
	else:
		event_url = web_url

	return PushEvent(
		repository=repo_name,
		platform="gitlab",
		branch=branch,
		forced=forced,
		before_sha=before,
		after_sha=after,
		commits=commits,
		sender=sender,
		url=event_url,
	)


def _parse_merge_request(payload: dict) -> PullRequestEvent | None:
	attrs = payload.get("object_attributes") or {}
	action = attrs.get("action", "")
	action_map = {
		"open": "opened",
		"reopen": "opened",
		"merge": "merged",
		"close": "closed",
	}
	mapped_action = action_map.get(action)
	if mapped_action is None:
		return None

	user_data = payload.get("user") or {}
	actor = UserInfo(
		username=user_data.get("username") or "unknown",
		display_name=user_data.get("name") or user_data.get("username") or "unknown",
		avatar_url=user_data.get("avatar_url") or "",
	)

	merge_status = attrs.get("detailed_merge_status") or attrs.get("merge_status")
	mergeable: bool | None = None
	if merge_status in ("can_be_merged", "mergeable"):
		mergeable = True
	elif merge_status in ("cannot_be_merged", "conflict", "cannot_be_merged_recheck"):
		mergeable = False

	raw_title = str(attrs.get("title", ""))
	is_draft = bool(
		attrs.get("draft")
		or attrs.get("work_in_progress")
		or raw_title.startswith(("Draft:", "WIP:", "[Draft]", "[WIP]"))
	)
	reviewers = [
		str(r.get("username"))
		for r in (payload.get("reviewers") or attrs.get("reviewers") or [])
		if isinstance(r, dict) and r.get("username")
	]

	return PullRequestEvent(
		repository=_repo_name(payload),
		platform="gitlab",
		action=mapped_action,
		number=int(attrs.get("iid", 0)),
		title=raw_title,
		source_branch=attrs.get("source_branch", ""),
		target_branch=attrs.get("target_branch", ""),
		author=actor,
		mergeable=mergeable,
		merged_by=actor if mapped_action == "merged" else None,
		url=attrs.get("url", ""),
		draft=is_draft,
		description=str(attrs.get("description") or ""),
		requested_reviewers=reviewers,
	)


def _parse_note(payload: dict) -> CommentEvent | None:
	attrs = payload.get("object_attributes") or {}
	noteable_type = attrs.get("noteable_type", "")
	context_title = ""
	if noteable_type == "MergeRequest":
		mr = payload.get("merge_request") or {}
		context_type = "pull_request"
		context_ref = str(mr.get("iid", ""))
		context_branch = mr.get("source_branch") or mr.get("target_branch") or ""
		context_title = str(mr.get("title") or "")
	elif noteable_type == "Commit":
		commit = payload.get("commit") or {}
		context_type = "commit"
		context_ref = commit.get("id") or attrs.get("commit_id", "")
		context_branch = ""
		context_title, _ = split_commit_message(commit.get("message", ""), commit.get("title", ""))
	else:
		return None

	user_data = payload.get("user") or {}
	author = UserInfo(
		username=user_data.get("username") or "unknown",
		display_name=user_data.get("name") or user_data.get("username") or "unknown",
		avatar_url=user_data.get("avatar_url") or "",
	)

	return CommentEvent(
		repository=_repo_name(payload),
		platform="gitlab",
		context_type=context_type,
		context_ref=context_ref,
		context_branch=context_branch,
		body=attrs.get("note", ""),
		author=author,
		url=attrs.get("url", ""),
		context_title=context_title,
		comment_id=str(attrs.get("id") or ""),
	)


def _parse_release(payload: dict) -> ReleaseEvent | None:
	if payload.get("action") != "create":
		return None

	tag = payload.get("tag", "")
	commit_obj = payload.get("commit") or {}
	commit_sha = str(commit_obj.get("id") or payload.get("commit_id") or "")
	branch = str(payload.get("target_commitish") or payload.get("ref") or "")
	if branch.startswith("refs/heads/"):
		branch = branch[len("refs/heads/"):]
	elif branch.startswith("refs/tags/") or branch == tag:
		branch = ""
	project = payload.get("project") or {}
	repo_name = project.get("path_with_namespace", "")
	web_url = project.get("web_url") or (f"https://gitlab.com/{repo_name}" if repo_name else "")
	release_url = payload.get("url") or (f"{web_url}/-/releases/{quote(tag, safe='')}" if web_url and tag else web_url)
	commit_author = commit_obj.get("author") or {}
	user_data = payload.get("user") or {}
	author_email = str(commit_author.get("email") or "")
	fallback_url = gravatar_avatar_url(author_email)
	author_username = str(
		user_data.get("username")
		or commit_author.get("name")
		or project.get("namespace")
		or "gitlab"
	)
	author_display = str(
		user_data.get("name")
		or commit_author.get("name")
		or project.get("namespace")
		or "GitLab"
	)
	rel_name = str(payload.get("name") or tag)
	is_prerelease = bool(
		payload.get("upcoming_release")
		or _PRERELEASE_RE.search(tag)
		or _PRERELEASE_RE.search(rel_name)
	)
	return ReleaseEvent(
		repository=repo_name,
		platform="gitlab",
		tag=tag,
		name=rel_name,
		body=payload.get("description") or "",
		author=UserInfo(
			username=author_username,
			display_name=author_display,
			avatar_url=str(user_data.get("avatar_url") or project.get("avatar_url") or fallback_url),
			fallback_avatar_url=fallback_url,
		),
		commit_sha=commit_sha,
		branch=branch,
		url=release_url,
		prerelease=is_prerelease,
	)


def _parse_pipeline(payload: dict) -> CIStatusEvent | None:
	attrs = payload.get("object_attributes") or {}
	raw_status = attrs.get("status", "")
	status_map = {
		"success": "success",
		"failed": "failure",
		"canceled": "canceled",
		"running": "pending",
		"pending": "pending",
	}
	mapped_status = status_map.get(raw_status)
	if mapped_status is None:
		return None

	mr = payload.get("merge_request") or {}
	if mr:
		context_type = "pull_request"
		context_ref = str(mr.get("iid", ""))
	else:
		context_type = "commit"
		context_ref = attrs.get("sha", "")

	duration = attrs.get("duration")
	repo_name = _repo_name(payload)
	project = payload.get("project") or {}
	web_url = project.get("web_url") or (f"https://gitlab.com/{repo_name}" if repo_name else "")
	pipeline_id = attrs.get("id")
	pipeline_url = attrs.get("url") or (f"{web_url}/-/pipelines/{pipeline_id}" if web_url and pipeline_id else web_url)
	trigger_actor = str(
		(payload.get("user") or {}).get("username")
		or ((payload.get("commit") or {}).get("author") or {}).get("name")
		or ""
	)
	return CIStatusEvent(
		repository=repo_name,
		platform="gitlab",
		context_type=context_type,
		context_ref=context_ref,
		branch=attrs.get("ref", "") or "",
		status=mapped_status,
		pipeline_name=attrs.get("name") or f"Pipeline #{attrs.get('id', '')}".strip(),
		duration_seconds=int(duration) if duration is not None else None,
		url=pipeline_url,
		trigger_actor=trigger_actor,
	)

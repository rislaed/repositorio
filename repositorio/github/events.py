"""GitHub webhook event parser — converts raw payloads into unified event models."""

from __future__ import annotations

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


def parse_github_event(event_type: str, payload: dict) -> RepositoryEvent | None:
	"""Parse a GitHub webhook payload into a unified RepositoryEvent."""
	match event_type:
		case "push":
			return _parse_push(payload)
		case "pull_request":
			return _parse_pull_request(payload)
		case "issue_comment":
			return _parse_issue_comment(payload)
		case "commit_comment":
			return _parse_commit_comment(payload)
		case "pull_request_review_comment":
			return _parse_pr_review_comment(payload)
		case "release":
			return _parse_release(payload)
		case "check_suite":
			return _parse_check_suite(payload)
		case "workflow_run":
			return _parse_workflow_run(payload)
		case _:
			return None


def _parse_user(user: dict) -> UserInfo:
	username = user.get("login", "unknown")
	return UserInfo(
		username=username,
		display_name=user.get("name") or username,
		avatar_url=user.get("avatar_url") or _github_avatar_fallback(username),
	)


def _github_avatar_fallback(username: str) -> str:
	if not username or username == "unknown" or "[bot]" in username:
		return ""
	return f"https://avatars.githubusercontent.com/{username}?s=64"


def _parse_push(payload: dict) -> PushEvent | None:
	if payload.get("deleted") and not payload.get("commits"):
		return None

	ref = payload.get("ref", "")
	if not ref.startswith("refs/heads/"):
		# Ignore tag pushes here — releases are handled separately
		return None

	branch = ref.removeprefix("refs/heads/")
	sender = _parse_user(payload.get("sender", {}))

	raw_commits = payload.get("commits", [])
	if not raw_commits and payload.get("head_commit"):
		raw_commits = [payload["head_commit"]]

	commits: list[CommitInfo] = []
	for commit in raw_commits:
		author_data = commit.get("author", {})
		author_email = str(author_data.get("email") or "")
		fallback_url = gravatar_avatar_url(author_email)
		explicit_username = author_data.get("username")
		author_display = author_data.get("name") or explicit_username or sender.username
		if explicit_username:
			author_username = explicit_username
			avatar_url = (
				sender.avatar_url
				if author_username == sender.username and sender.avatar_url
				else (_github_avatar_fallback(author_username) or fallback_url)
			)
		elif author_display == sender.display_name:
			author_username = sender.username
			avatar_url = sender.avatar_url or fallback_url
		else:
			author_username = author_email or author_display
			avatar_url = fallback_url

		added_paths = commit.get("added", [])
		modified_paths = commit.get("modified", [])
		removed_paths = commit.get("removed", [])
		commit_files = [
			*(FileDiff(path=p, status="modified") for p in modified_paths),
			*(FileDiff(path=p, status="added") for p in added_paths),
			*(FileDiff(path=p, status="removed") for p in removed_paths),
		]
		title, desc = split_commit_message(commit.get("message", ""))
		commits.append(CommitInfo(
			sha=commit.get("id", ""),
			message=title,
			description=desc,
			author=UserInfo(
				username=author_username,
				display_name=author_display,
				avatar_url=avatar_url,
				fallback_avatar_url=fallback_url,
			),
			files_added=len(added_paths),
			files_modified=len(modified_paths),
			files_removed=len(removed_paths),
			files=commit_files,
		))

	repo_data = payload.get("repository", {})
	repo_name = repo_data.get("full_name", "")
	compare_url = payload.get("compare", "")
	if len(raw_commits) == 1 and raw_commits[0].get("url"):
		event_url = raw_commits[0]["url"]
	else:
		event_url = compare_url
	return PushEvent(
		repository=repo_name,
		platform="github",
		branch=branch,
		forced=bool(payload.get("forced", False)),
		before_sha=payload.get("before", ""),
		after_sha=payload.get("after", ""),
		commits=commits,
		sender=sender,
		url=event_url,
	)


def _parse_pull_request(payload: dict) -> PullRequestEvent | None:
	action = payload.get("action", "")
	pr = payload.get("pull_request", {})

	if action == "closed":
		action = "merged" if pr.get("merged", False) else "closed"
	elif action == "reopened":
		action = "opened"
	elif action not in ("opened", "review_requested"):
		return None

	merged_by = None
	if action == "merged" and pr.get("merged_by"):
		merged_by = _parse_user(pr["merged_by"])

	requested_reviewers: list[str] = []
	if action == "review_requested":
		rev = payload.get("requested_reviewer")
		if isinstance(rev, dict) and rev.get("login"):
			requested_reviewers.append(str(rev["login"]))
		actor = _parse_user(payload.get("sender") or pr.get("user") or {})
	else:
		actor = _parse_user(pr.get("user", {}))

	for u in pr.get("requested_reviewers") or []:
		if isinstance(u, dict) and u.get("login"):
			login = str(u["login"])
			if login not in requested_reviewers:
				requested_reviewers.append(login)

	repo_data = payload.get("repository", {})
	return PullRequestEvent(
		repository=repo_data.get("full_name", ""),
		platform="github",
		action=action,
		number=pr.get("number", 0),
		title=pr.get("title", ""),
		source_branch=pr.get("head", {}).get("ref", ""),
		target_branch=pr.get("base", {}).get("ref", ""),
		author=actor,
		additions=pr.get("additions", 0),
		deletions=pr.get("deletions", 0),
		files_changed=pr.get("changed_files", 0),
		commits_count=pr.get("commits", 0),
		mergeable=pr.get("mergeable"),
		merged_by=merged_by,
		url=pr.get("html_url", ""),
		draft=bool(pr.get("draft", False)),
		description=str(pr.get("body") or ""),
		requested_reviewers=requested_reviewers,
	)


def _parse_issue_comment(payload: dict) -> CommentEvent | None:
	if payload.get("action") != "created":
		return None

	issue = payload.get("issue", {})
	if not issue.get("pull_request"):
		return None

	comment = payload.get("comment", {})
	repo_data = payload.get("repository", {})
	return CommentEvent(
		repository=repo_data.get("full_name", ""),
		platform="github",
		context_type="pull_request",
		context_ref=str(issue.get("number", "")),
		context_branch="",
		body=comment.get("body", ""),
		author=_parse_user(comment.get("user", {})),
		url=comment.get("html_url") or issue.get("html_url", ""),
		context_title=str(issue.get("title") or ""),
		comment_id=str(comment.get("id") or ""),
	)


def _parse_commit_comment(payload: dict) -> CommentEvent | None:
	if payload.get("action") != "created":
		return None

	comment = payload.get("comment", {})
	repo_data = payload.get("repository", {})
	return CommentEvent(
		repository=repo_data.get("full_name", ""),
		platform="github",
		context_type="commit",
		context_ref=comment.get("commit_id", ""),
		context_branch="",
		body=comment.get("body", ""),
		author=_parse_user(comment.get("user", {})),
		url=comment.get("html_url", ""),
		comment_id=str(comment.get("id") or ""),
	)


def _parse_pr_review_comment(payload: dict) -> CommentEvent | None:
	if payload.get("action") != "created":
		return None

	comment = payload.get("comment", {})
	pr = payload.get("pull_request", {})
	repo_data = payload.get("repository", {})

	return CommentEvent(
		repository=repo_data.get("full_name", ""),
		platform="github",
		context_type="pull_request",
		context_ref=str(pr.get("number", "")),
		context_branch=pr.get("head", {}).get("ref", ""),
		body=comment.get("body", ""),
		author=_parse_user(comment.get("user", {})),
		url=comment.get("html_url") or pr.get("html_url", ""),
		context_title=str(pr.get("title") or ""),
		comment_id=str(comment.get("id") or ""),
		reply_to_comment_id=str(comment.get("in_reply_to_id") or ""),
	)


_HEX_CHARS = frozenset("0123456789abcdefABCDEF")


def _parse_release(payload: dict) -> ReleaseEvent | None:
	if payload.get("action") != "published":
		return None

	release = payload.get("release", {})
	tag = release.get("tag_name", "")
	target = str(release.get("target_commitish") or "")
	is_sha = len(target) == 40 and all(ch in _HEX_CHARS for ch in target)
	repo_data = payload.get("repository", {})
	return ReleaseEvent(
		repository=repo_data.get("full_name", ""),
		platform="github",
		tag=tag,
		name=release.get("name") or tag,
		body=release.get("body") or "",
		author=_parse_user(release.get("author", {})),
		commit_sha=target if is_sha else "",
		branch="" if is_sha else target,
		url=release.get("html_url", ""),
		prerelease=bool(release.get("prerelease", False)),
	)


def _map_ci_status(conclusion: str | None) -> str:
	if conclusion == "success":
		return "success"
	if conclusion == "cancelled":
		return "canceled"
	if conclusion in ("failure", "timed_out", "action_required"):
		return "failure"
	return "pending"


def _parse_check_suite(payload: dict) -> CIStatusEvent | None:
	if payload.get("action") != "completed":
		return None

	suite = payload.get("check_suite", {})
	pull_requests = suite.get("pull_requests", [])
	context_type = "pull_request" if pull_requests else "commit"
	context_ref = suite.get("head_sha", "")
	if context_type == "pull_request" and pull_requests:
		context_ref = str(pull_requests[0].get("number", context_ref))

	repo_data = payload.get("repository", {})
	repo_name = repo_data.get("full_name", "")
	checks_url = (
		f"https://github.com/{repo_name}/pull/{context_ref}/checks"
		if context_type == "pull_request" and context_ref
		else (f"https://github.com/{repo_name}/commit/{suite.get('head_sha', '')}/checks" if repo_name else "")
	)
	sender_login = str((payload.get("sender") or {}).get("login") or "")
	return CIStatusEvent(
		repository=repo_name,
		platform="github",
		context_type=context_type,
		context_ref=context_ref,
		branch=suite.get("head_branch", "") or "",
		status=_map_ci_status(suite.get("conclusion")),
		pipeline_name=suite.get("app", {}).get("name") or "CI",
		url=checks_url,
		trigger_actor=sender_login,
	)


def _parse_workflow_run(payload: dict) -> CIStatusEvent | None:
	if payload.get("action") != "completed":
		return None

	run = payload.get("workflow_run", {})
	conclusion = run.get("conclusion")
	if conclusion not in ("success", "failure", "cancelled", "timed_out", "action_required"):
		return None

	status = _map_ci_status(conclusion)
	pull_requests = run.get("pull_requests", [])
	context_type = "pull_request" if pull_requests else "commit"
	context_ref = run.get("head_sha", "")
	if context_type == "pull_request" and pull_requests:
		context_ref = str(pull_requests[0].get("number", context_ref))

	repo_data = payload.get("repository", {})
	actor_login = str(
		(run.get("triggering_actor") or {}).get("login")
		or (run.get("actor") or {}).get("login")
		or (payload.get("sender") or {}).get("login")
		or ""
	)
	return CIStatusEvent(
		repository=repo_data.get("full_name", ""),
		platform="github",
		context_type=context_type,
		context_ref=context_ref,
		branch=run.get("head_branch", "") or "",
		status=status,
		pipeline_name=run.get("name", "CI"),
		duration_seconds=run.get("run_duration_seconds"),
		url=run.get("html_url", ""),
		trigger_actor=actor_login,
	)

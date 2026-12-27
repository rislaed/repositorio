"""Unified event models for GitHub and GitLab webhook events."""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, ClassVar, Union


@dataclass(slots=True)
class BaseEvent:
	"""Common base for all core and extension events."""
	event_type: ClassVar[str] = "unknown"
	extra: dict[str, Any] = field(default_factory=dict, kw_only=True)


@dataclass(slots=True)
class RepoEvent(BaseEvent):
	"""Base class for repository-scoped Git events."""
	repository: str
	platform: str


@dataclass(slots=True)
class UserInfo:
	"""Information about a user (commit author, PR creator, commenter, etc.)."""
	username: str
	display_name: str
	avatar_url: str
	fallback_avatar_url: str = ""


@dataclass(slots=True)
class FileDiff:
	"""Changed file metadata and optional compact patch for single-commit preview."""
	path: str
	status: str = "modified"  # "added" | "modified" | "removed" | "renamed"
	additions: int = 0
	deletions: int = 0
	patch: str = ""


@dataclass(slots=True)
class CommitInfo:
	"""A single commit within a push event."""
	sha: str
	message: str
	author: UserInfo
	description: str = ""
	additions: int = 0
	deletions: int = 0
	files_added: int = 0
	files_modified: int = 0
	files_removed: int = 0
	files_changed_override: int | None = None
	associated_prs: list[int] = field(default_factory=list)
	files: list[FileDiff] = field(default_factory=list)

	@property
	def files_changed(self) -> int:
		if self.files_changed_override is not None:
			return self.files_changed_override
		if self.files:
			return len(self.files)
		return self.files_added + self.files_modified + self.files_removed


@dataclass(slots=True)
class PushEvent(RepoEvent):
	"""One or more commits pushed to a branch."""
	event_type: ClassVar[str] = "push"
	branch: str
	forced: bool
	before_sha: str
	after_sha: str
	commits: list[CommitInfo]
	sender: UserInfo
	additions: int = 0
	deletions: int = 0
	url: str = ""


@dataclass(slots=True)
class PullRequestEvent(RepoEvent):
	"""A pull/merge request opened, merged, or closed."""
	event_type: ClassVar[str] = "pull_request"
	action: str  # "opened" | "merged" | "closed"
	number: int
	title: str
	source_branch: str
	target_branch: str
	author: UserInfo
	additions: int = 0
	deletions: int = 0
	files_changed: int = 0
	commits_count: int = 0
	mergeable: bool | None = None
	merged_by: UserInfo | None = None
	url: str = ""
	draft: bool = False
	description: str = ""
	requested_reviewers: list[str] = field(default_factory=list)


@dataclass(slots=True)
class CommentEvent(RepoEvent):
	"""A comment on a commit or pull request."""
	event_type: ClassVar[str] = "comment"
	context_type: str  # "commit" | "pull_request"
	context_ref: str  # SHA (7+ chars) or PR number as string
	context_branch: str
	body: str
	author: UserInfo
	reply_to_body: str | None = None
	reply_to_author: UserInfo | None = None
	url: str = ""
	context_title: str = ""
	comment_id: str = ""
	reply_to_comment_id: str = ""


@dataclass(slots=True)
class ReleaseEvent(RepoEvent):
	"""A new release or tag published."""
	event_type: ClassVar[str] = "release"
	tag: str
	name: str
	body: str
	author: UserInfo
	commit_sha: str = ""
	branch: str = ""
	url: str = ""
	prerelease: bool = False


@dataclass(slots=True)
class CIStatusEvent(RepoEvent):
	"""CI/CD pipeline status change."""
	event_type: ClassVar[str] = "ci_status"
	context_type: str  # "commit" | "pull_request"
	context_ref: str
	branch: str
	status: str  # "success" | "failure" | "pending" | "canceled"
	pipeline_name: str
	duration_seconds: int | None = None
	url: str = ""
	trigger_actor: str = ""


@dataclass(slots=True)
class NoticeTarget:
	"""Visual subject/target block rendered above the footer (comment-reply style)."""
	label: str
	sublabel: str = ""
	ref: str = ""
	avatar_key: str = ""
	avatar_url: str = ""
	avatar_circle: bool = False
	icon_name: str = ""
	icon_color: tuple[float, float, float] | None = None


@dataclass(slots=True)
class NoticeEvent(BaseEvent):
	"""Generic rich card event reusable by core and extensions."""
	event_type: ClassVar[str] = "notice"
	source: str
	title: str
	body: str = ""
	note: str = ""
	author: UserInfo | None = None
	action_label: str = ""
	status: tuple[bool | None, str] | tuple[str, tuple[float, float, float], str] | None = None
	accent_color: tuple[float, float, float] | None = None
	header_tag: str = ""
	header_icon: tuple[str, tuple[float, float, float]] | None = None
	header_extra_tags: list[str | tuple[str, str, tuple[float, float, float]]] = field(default_factory=list)
	badges: list[str | tuple[str, str, tuple[float, float, float]]] = field(default_factory=list)
	mono_ref: str = ""
	meta_lines: list[tuple[str, str]] = field(default_factory=list)
	target: NoticeTarget | None = None
	url: str = ""
	buttons: list[tuple[str, str]] = field(default_factory=list)
	site_name: str = ""
	og_title: str = ""
	silent: bool = False
	emoji: str = "ℹ️"


RepositoryEvent = Union[
	PushEvent,
	PullRequestEvent,
	CommentEvent,
	ReleaseEvent,
	CIStatusEvent,
]
AnyEvent = BaseEvent


def _user_to_dict(user: UserInfo) -> dict:
	return {
		"username": user.username,
		"display_name": user.display_name,
		"avatar_url": user.avatar_url,
		"fallback_avatar_url": user.fallback_avatar_url,
	}


def _user_from_dict(data: dict) -> UserInfo:
	return UserInfo(
		username=str(data.get("username") or "unknown"),
		display_name=str(data.get("display_name") or "unknown"),
		avatar_url=str(data.get("avatar_url") or ""),
		fallback_avatar_url=str(data.get("fallback_avatar_url") or ""),
	)


def push_event_to_dict(event: PushEvent) -> dict:
	"""Serialize a PushEvent into a JSON-compatible dictionary for persistent diff storage."""
	payload = {
		"repository": event.repository,
		"platform": event.platform,
		"branch": event.branch,
		"forced": event.forced,
		"before_sha": event.before_sha,
		"after_sha": event.after_sha,
		"sender": _user_to_dict(event.sender),
		"additions": event.additions,
		"deletions": event.deletions,
		"url": event.url,
		"commits": [
			{
				"sha": c.sha,
				"message": c.message,
				"description": c.description,
				"author": _user_to_dict(c.author),
				"additions": c.additions,
				"deletions": c.deletions,
				"files_added": c.files_added,
				"files_modified": c.files_modified,
				"files_removed": c.files_removed,
				"files_changed_override": c.files_changed_override,
				"associated_prs": list(c.associated_prs),
				"files": [
					{
						"path": f.path,
						"status": f.status,
						"additions": f.additions,
						"deletions": f.deletions,
						"patch": f.patch,
					}
					for f in c.files
				],
			}
			for c in event.commits
		],
	}
	if event.extra:
		payload["extra"] = dict(event.extra)
	return payload


def push_event_from_dict(data: dict) -> PushEvent:
	"""Deserialize a PushEvent previously produced by ``push_event_to_dict``."""
	commits = [
		CommitInfo(
			sha=str(c.get("sha") or ""),
			message=str(c.get("message") or ""),
			description=str(c.get("description") or ""),
			author=_user_from_dict(c.get("author") or {}),
			additions=int(c.get("additions") or 0),
			deletions=int(c.get("deletions") or 0),
			files_added=int(c.get("files_added") or 0),
			files_modified=int(c.get("files_modified") or 0),
			files_removed=int(c.get("files_removed") or 0),
			files_changed_override=c.get("files_changed_override"),
			associated_prs=[int(x) for x in (c.get("associated_prs") or [])],
			files=[
				FileDiff(
					path=str(f.get("path") or ""),
					status=str(f.get("status") or "modified"),
					additions=int(f.get("additions") or 0),
					deletions=int(f.get("deletions") or 0),
					patch=str(f.get("patch") or ""),
				)
				for f in (c.get("files") or [])
			],
		)
		for c in (data.get("commits") or [])
	]
	raw_extra = data.get("extra")
	return PushEvent(
		repository=str(data.get("repository") or ""),
		platform=str(data.get("platform") or "github"),
		branch=str(data.get("branch") or ""),
		forced=bool(data.get("forced")),
		before_sha=str(data.get("before_sha") or ""),
		after_sha=str(data.get("after_sha") or ""),
		commits=commits,
		sender=_user_from_dict(data.get("sender") or {}),
		additions=int(data.get("additions") or 0),
		deletions=int(data.get("deletions") or 0),
		url=str(data.get("url") or ""),
		extra=dict(raw_extra) if isinstance(raw_extra, dict) else {},
	)

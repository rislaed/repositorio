"""Unified event models for GitHub and GitLab webhook events."""

from __future__ import annotations
from dataclasses import dataclass, field
from typing import Union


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
class PushEvent:
	"""One or more commits pushed to a branch."""
	repository: str
	platform: str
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
class PullRequestEvent:
	"""A pull/merge request opened, merged, or closed."""
	repository: str
	platform: str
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


@dataclass(slots=True)
class CommentEvent:
	"""A comment on a commit or pull request."""
	repository: str
	platform: str
	context_type: str  # "commit" | "pull_request"
	context_ref: str  # SHA (7+ chars) or PR number as string
	context_branch: str
	body: str
	author: UserInfo
	reply_to_body: str | None = None
	reply_to_author: UserInfo | None = None
	url: str = ""


@dataclass(slots=True)
class ReleaseEvent:
	"""A new release or tag published."""
	repository: str
	platform: str
	tag: str
	name: str
	body: str
	author: UserInfo
	commit_sha: str = ""
	branch: str = ""
	url: str = ""


@dataclass(slots=True)
class CIStatusEvent:
	"""CI/CD pipeline status change."""
	repository: str
	platform: str
	context_type: str  # "commit" | "pull_request"
	context_ref: str
	branch: str
	status: str  # "success" | "failure" | "pending"
	pipeline_name: str
	duration_seconds: int | None = None
	url: str = ""


RepositoryEvent = Union[
	PushEvent,
	PullRequestEvent,
	CommentEvent,
	ReleaseEvent,
	CIStatusEvent,
]

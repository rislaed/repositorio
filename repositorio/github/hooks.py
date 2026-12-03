"""GitHub webhook management and signature verification."""

import hmac
import hashlib
from github import Github


def verify_github_signature(payload_body: bytes, signature_header: str, secret: str) -> bool:
	"""Verify X-Hub-Signature-256 header against the webhook secret."""
	if not signature_header or not secret:
		return not secret  # If no secret configured, accept all
	expected = "sha256=" + hmac.new(
		secret.encode("utf-8"), payload_body, hashlib.sha256
	).hexdigest()
	return hmac.compare_digest(expected, signature_header)


def create_webhook(client: Github, repo_full_name: str, webhook_url: str, secret: str, events: list[str] | None = None) -> int:
	"""Create a webhook on a GitHub repository or organization (`org/*`). Returns the webhook ID."""
	if events is None:
		events = ["push", "pull_request", "issue_comment", "commit_comment",
		          "pull_request_review_comment", "release", "check_suite", "workflow_run"]
	target = repo_full_name[:-2].strip("/") if repo_full_name.endswith("/*") else repo_full_name.strip("/")
	container = client.get_repo(target) if "/" in target else client.get_organization(target)
	hook = container.create_hook("web", {
		"url": webhook_url,
		"content_type": "json",
		"secret": secret,
	}, events, active=True)
	return hook.id


def delete_webhook(client: Github, repo_full_name: str, webhook_id: int) -> None:
	"""Delete a webhook from a GitHub repository or organization (`org/*`)."""
	target = repo_full_name[:-2].strip("/") if repo_full_name.endswith("/*") else repo_full_name.strip("/")
	container = client.get_repo(target) if "/" in target else client.get_organization(target)
	hook = container.get_hook(webhook_id)
	hook.delete()

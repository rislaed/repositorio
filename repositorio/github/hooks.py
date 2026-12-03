"""GitHub webhook management and signature verification."""

import hmac
import hashlib
from github import Github, GithubException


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
	is_wildcard = repo_full_name.endswith("/*")
	target = repo_full_name[:-2].strip("/") if is_wildcard else repo_full_name.strip("/")
	try:
		container = client.get_repo(target) if "/" in target else client.get_organization(target)
		hook = container.create_hook("web", {
			"url": webhook_url,
			"content_type": "json",
			"secret": secret,
		}, events, active=True)
		return hook.id
	except GithubException as exc:
		if is_wildcard and "/" not in target and getattr(exc, "status", None) == 404:
			owner_type = ""
			try:
				owner_type = str(getattr(client.get_user(target), "type", "") or "").lower()
			except Exception:
				pass
			if owner_type == "user":
				raise RuntimeError(
					f"GitHub personal account '{target}' does not support organization webhooks; add individual repositories instead."
				) from exc
			raise RuntimeError(
				f"GitHub returned 404 for '{target}/*': token needs 'admin:org_hook' scope and Organization Owner permissions (or use Manual setup)."
			) from exc
		raise


def delete_webhook(client: Github, repo_full_name: str, webhook_id: int) -> None:
	"""Delete a webhook from a GitHub repository or organization (`org/*`)."""
	target = repo_full_name[:-2].strip("/") if repo_full_name.endswith("/*") else repo_full_name.strip("/")
	container = client.get_repo(target) if "/" in target else client.get_organization(target)
	hook = container.get_hook(webhook_id)
	hook.delete()

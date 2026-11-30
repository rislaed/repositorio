"""GitLab webhook management, token verification, and MR mergeability lookup."""

from __future__ import annotations
import hmac
from urllib.parse import quote

import aiohttp
from gitlab import Gitlab

from ..consts import GITLAB_BOT_TOKEN


def verify_gitlab_token(token_header: str, secret: str) -> bool:
	"""Verify X-Gitlab-Token header matches the configured secret."""
	if not secret:
		return True
	if not token_header:
		return False
	return hmac.compare_digest(token_header, secret)


def create_webhook(client: Gitlab, project_full_name: str, webhook_url: str, secret: str) -> int:
	"""Create a webhook on a GitLab project. Returns the webhook ID."""
	project = client.projects.get(project_full_name)
	hook = project.hooks.create({
		"url": webhook_url,
		"token": secret,
		"push_events": True,
		"merge_requests_events": True,
		"note_events": True,
		"releases_events": True,
		"pipeline_events": True,
		"enable_ssl_verification": True,
	})
	return int(hook.id)


def delete_webhook(client: Gitlab, project_full_name: str, webhook_id: int) -> None:
	"""Delete a webhook from a GitLab project."""
	project = client.projects.get(project_full_name)
	project.hooks.delete(webhook_id)


async def fetch_gitlab_mr_mergeable(project_full_name: str, mr_iid: int) -> bool | None:
	"""Query GitLab REST API v4 once for MR mergeability status."""
	if not GITLAB_BOT_TOKEN:
		return None
	encoded_proj = quote(project_full_name, safe="")
	url = f"https://gitlab.com/api/v4/projects/{encoded_proj}/merge_requests/{mr_iid}"
	headers = {"PRIVATE-TOKEN": GITLAB_BOT_TOKEN}
	try:
		async with aiohttp.ClientSession() as session:
			async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
				if resp.status != 200:
					return None
				data = await resp.json()
	except Exception:
		return None

	status = data.get("detailed_merge_status") or data.get("merge_status")
	if status in ("can_be_merged", "mergeable"):
		return True
	if status in ("cannot_be_merged", "conflict", "cannot_be_merged_recheck"):
		return False
	return None

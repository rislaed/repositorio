"""GitLab webhook management, token verification, and MR mergeability lookup."""

from __future__ import annotations
import hmac
from urllib.parse import quote

import aiohttp
from gitlab import Gitlab

from ..consts import GITLAB_BOT_TOKEN, GITLAB_URL


def verify_gitlab_token(token_header: str, secret: str) -> bool:
	"""Verify X-Gitlab-Token header matches the configured secret."""
	if not secret:
		return True
	if not token_header:
		return False
	return hmac.compare_digest(token_header, secret)


def create_webhook(client: Gitlab, project_full_name: str, webhook_url: str, secret: str) -> int:
	"""Create a webhook on a GitLab project or group (`group/*`). Returns the webhook ID."""
	is_group = project_full_name.endswith("/*")
	target = project_full_name[:-2].strip("/") if is_group else project_full_name.strip("/")
	payload = {
		"url": webhook_url,
		"token": secret,
		"push_events": True,
		"merge_requests_events": True,
		"note_events": True,
		"releases_events": True,
		"pipeline_events": True,
		"enable_ssl_verification": True,
	}
	if is_group:
		payload["subgroup_events"] = True
		container = client.groups.get(target)
	else:
		container = client.projects.get(target)
	hook = container.hooks.create(payload)
	return int(hook.id)


def delete_webhook(client: Gitlab, project_full_name: str, webhook_id: int) -> None:
	"""Delete a webhook from a GitLab project or group (`group/*`)."""
	is_group = project_full_name.endswith("/*")
	target = project_full_name[:-2].strip("/") if is_group else project_full_name.strip("/")
	container = client.groups.get(target) if is_group else client.projects.get(target)
	container.hooks.delete(webhook_id)


async def fetch_gitlab_mr_mergeable(project_full_name: str, mr_iid: int) -> bool | None:
	"""Query GitLab REST API v4 once for MR mergeability status."""
	encoded_proj = quote(project_full_name, safe="")
	url = f"{GITLAB_URL}/api/v4/projects/{encoded_proj}/merge_requests/{mr_iid}"
	headers = {"PRIVATE-TOKEN": GITLAB_BOT_TOKEN} if GITLAB_BOT_TOKEN else {}
	data = None
	try:
		async with aiohttp.ClientSession() as session:
			async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=6)) as resp:
				if resp.status in (401, 403) and headers:
					async with session.get(url, timeout=aiohttp.ClientTimeout(total=6)) as anon_resp:
						if anon_resp.status == 200:
							data = await anon_resp.json()
				elif resp.status == 200:
					data = await resp.json()
	except Exception:
		return None
	if not isinstance(data, dict):
		return None

	status = data.get("detailed_merge_status") or data.get("merge_status")
	if status in ("can_be_merged", "mergeable"):
		return True
	if status in ("cannot_be_merged", "conflict", "cannot_be_merged_recheck"):
		return False
	return None

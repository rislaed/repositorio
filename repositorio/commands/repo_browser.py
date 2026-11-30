"""Hierarchical Owner/Org -> Short Repo browser with persistent cross-page multi-select."""

from __future__ import annotations
import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from html import escape
import secrets

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..consts import WEBHOOK_BASE_URL
from ..database import Database, Repository
from ..i18n import Translator
from ..platforms import PLATFORMS, get_platform

_OWNERS_PER_PAGE = 10
_REPOS_PER_PAGE = 10


def split_repo_owner(full_name: str) -> tuple[str, str]:
	"""Split `owner/repo` (or GitLab `group/sub/proj`) into `(owner, short_name)`."""
	cleaned = (full_name or "").strip("/")
	if "/" in cleaned:
		owner, name = cleaned.rsplit("/", 1)
		return owner, name
	return "", cleaned


def group_items_by_owner(items: list, name_fn) -> list[tuple[str, list]]:
	"""Group items deterministically by author/organization namespace."""
	groups: OrderedDict[str, tuple[str, list]] = OrderedDict()
	for item in items:
		owner, _ = split_repo_owner(name_fn(item))
		key = owner.lower()
		if key not in groups:
			groups[key] = (owner or "other", [])
		groups[key][1].append(item)
	ordered = sorted(groups.values(), key=lambda pair: pair[0].lower())
	for _, subitems in ordered:
		subitems.sort(key=lambda it: split_repo_owner(name_fn(it))[1].lower())
	return ordered


@dataclass(slots=True)
class BrowserState:
	owners: list[str] = field(default_factory=list)
	multi_mode: bool = False
	selected_repo_ids: set[int] = field(default_factory=set)
	selected_remote_indices: set[int] = field(default_factory=set)
	remote_items: list[tuple[str, str]] = field(default_factory=list)  # (platform, full_name)
	target_chat_id: int | None = None
	owner_idx: int | None = None
	page: int = 0


_browser_states: dict[tuple[int, int, str], BrowserState] = {}


def clear_browser_state() -> None:
	_browser_states.clear()


def get_browser_state(chat_id: int, user_id: int, key_tag: str) -> BrowserState:
	key = (chat_id, user_id, key_tag)
	state = _browser_states.get(key)
	if state is None:
		state = BrowserState()
		_browser_states[key] = state
	return state


def build_connected_repos_view(
	repos: list[Repository],
	state: BrowserState,
	tr: Translator,
	*,
	cb_prefix: str,  # e.g. "cfg:rb" | "cfg:grb" | "grpcfg:rb"
	back_cb: str | None,
	single_repo_cb_fn,  # (Repository) -> str
	header_text: str,
	bound_repo_ids: set[int] | None = None,
	add_btn: tuple[str, str] | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
	"""Build paginated Author->Repo browser (skipping author level if <=1 author)."""
	if not repos:
		rows: list[list[InlineKeyboardButton]] = []
		if add_btn:
			rows.append([InlineKeyboardButton(text=add_btn[0], callback_data=add_btn[1])])
		if back_cb:
			rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb)])
		return f"{header_text}\n\n{tr.t('bot.repos_empty')}", InlineKeyboardMarkup(inline_keyboard=rows)

	valid_ids = {r.id for r in repos}
	state.selected_repo_ids &= valid_ids
	grouped = group_items_by_owner(repos, lambda r: r.full_name)
	state.owners = [owner for owner, _ in grouped]

	# Skip Author/Org level when all repos share a single owner
	single_owner_only = len(grouped) <= 1
	if single_owner_only:
		state.owner_idx = 0
	elif state.owner_idx is not None and not (0 <= state.owner_idx < len(grouped)):
		state.owner_idx = None

	if state.owner_idx is None:
		return _render_owners_page(
			grouped=grouped,
			state=state,
			tr=tr,
			cb_prefix=cb_prefix,
			back_cb=back_cb,
			header_text=header_text,
			bound_repo_ids=bound_repo_ids,
			add_btn=add_btn,
		)

	owner_name, owner_repos = grouped[state.owner_idx]
	return _render_owner_repos_page(
		owner_name=owner_name,
		owner_repos=owner_repos,
		owner_idx=state.owner_idx,
		multi_owner=not single_owner_only,
		state=state,
		tr=tr,
		cb_prefix=cb_prefix,
		back_cb=back_cb,
		single_repo_cb_fn=single_repo_cb_fn,
		header_text=header_text,
		bound_repo_ids=bound_repo_ids,
		add_btn=add_btn,
	)


def _render_owners_page(
	*,
	grouped: list[tuple[str, list[Repository]]],
	state: BrowserState,
	tr: Translator,
	cb_prefix: str,
	back_cb: str | None,
	header_text: str,
	bound_repo_ids: set[int] | None,
	add_btn: tuple[str, str] | None,
) -> tuple[str, InlineKeyboardMarkup]:
	total_pages = max(1, (len(grouped) + _OWNERS_PER_PAGE - 1) // _OWNERS_PER_PAGE)
	page = max(0, min(state.page, total_pages - 1))
	state.page = page
	start = page * _OWNERS_PER_PAGE
	slice_items = grouped[start : start + _OWNERS_PER_PAGE]

	lines = [header_text, tr.t("bot.browser_pick_owner", owners=len(grouped), repos=sum(len(rs) for _, rs in grouped))]
	if state.multi_mode:
		lines.append(tr.t("bot.browser_multi_hint", count=len(state.selected_repo_ids)))

	rows: list[list[InlineKeyboardButton]] = []
	btns: list[InlineKeyboardButton] = []
	for offset, (owner, owner_repos) in enumerate(slice_items):
		idx = start + offset
		if state.multi_mode:
			sel_in = sum(1 for r in owner_repos if r.id in state.selected_repo_ids)
			badge = f"{sel_in}/{len(owner_repos)}" if sel_in else f"{len(owner_repos)}"
			icon = "☑️ " if sel_in == len(owner_repos) else ("◐ " if sel_in > 0 else "📁 ")
		else:
			if bound_repo_ids is not None:
				b_in = sum(1 for r in owner_repos if r.id in bound_repo_ids)
				badge = f"{b_in}/{len(owner_repos)}" if b_in else f"{len(owner_repos)}"
			else:
				badge = f"{len(owner_repos)}"
			icon = "👤 "
		btns.append(
			InlineKeyboardButton(
				text=f"{icon}{owner} ({badge})",
				callback_data=f"{cb_prefix}:own:{idx}:0",
			)
		)
	for i in range(0, len(btns), 2):
		rows.append(btns[i : i + 2])

	if total_pages > 1:
		rows.append(_nav_row(f"{cb_prefix}:op", page, total_pages))

	rows.extend(_action_rows(state=state, owner_idx=-1, tr=tr, cb_prefix=cb_prefix, back_cb=back_cb, add_btn=add_btn))
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _render_owner_repos_page(
	*,
	owner_name: str,
	owner_repos: list[Repository],
	owner_idx: int,
	multi_owner: bool,
	state: BrowserState,
	tr: Translator,
	cb_prefix: str,
	back_cb: str | None,
	single_repo_cb_fn,
	header_text: str,
	bound_repo_ids: set[int] | None,
	add_btn: tuple[str, str] | None,
) -> tuple[str, InlineKeyboardMarkup]:
	total_pages = max(1, (len(owner_repos) + _REPOS_PER_PAGE - 1) // _REPOS_PER_PAGE)
	page = max(0, min(state.page, total_pages - 1))
	state.page = page
	start = page * _REPOS_PER_PAGE
	slice_repos = owner_repos[start : start + _REPOS_PER_PAGE]

	lines = [
		header_text,
		tr.t("bot.browser_owner_repos", owner=escape(owner_name), count=len(owner_repos)),
	]
	if state.multi_mode:
		lines.append(tr.t("bot.browser_multi_hint", count=len(state.selected_repo_ids)))

	rows: list[list[InlineKeyboardButton]] = []
	btns: list[InlineKeyboardButton] = []
	for repo in slice_repos:
		_, short_name = split_repo_owner(repo.full_name)
		if state.multi_mode:
			icon = "☑️ " if repo.id in state.selected_repo_ids else "⬜ "
			cb = f"{cb_prefix}:tog:{repo.id}:{owner_idx}:{page}"
		else:
			if bound_repo_ids is not None:
				icon = "⚙️ " if repo.id in bound_repo_ids else "➕ "
			else:
				icon = "✅ " if repo.webhook_id else "⚠️ "
			cb = single_repo_cb_fn(repo)
		btns.append(InlineKeyboardButton(text=f"{icon}{short_name}", callback_data=cb))
	for i in range(0, len(btns), 2):
		rows.append(btns[i : i + 2])

	if total_pages > 1:
		rows.append(_nav_row(f"{cb_prefix}:pg:{owner_idx}", page, total_pages))

	rows.extend(
		_action_rows(
			state=state,
			owner_idx=owner_idx,
			tr=tr,
			cb_prefix=cb_prefix,
			back_cb=f"{cb_prefix}:root" if multi_owner else back_cb,
			add_btn=add_btn if not multi_owner else None,
			show_all_toggle=True,
		)
	)
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


def _nav_row(prefix_with_args: str, page: int, total_pages: int) -> list[InlineKeyboardButton]:
	nav: list[InlineKeyboardButton] = []
	if page > 0:
		nav.append(InlineKeyboardButton(text="«", callback_data=f"{prefix_with_args}:{page - 1}"))
	nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data=f"{prefix_with_args}:{page}"))
	if page + 1 < total_pages:
		nav.append(InlineKeyboardButton(text="»", callback_data=f"{prefix_with_args}:{page + 1}"))
	return nav


def _action_rows(
	*,
	state: BrowserState,
	owner_idx: int,
	tr: Translator,
	cb_prefix: str,
	back_cb: str | None,
	add_btn: tuple[str, str] | None = None,
	show_all_toggle: bool = False,
) -> list[list[InlineKeyboardButton]]:
	rows: list[list[InlineKeyboardButton]] = []
	if state.multi_mode:
		multi_controls: list[InlineKeyboardButton] = []
		if show_all_toggle:
			multi_controls.append(
				InlineKeyboardButton(
					text=tr.t("bot.browser_btn_all_here"),
					callback_data=f"{cb_prefix}:all:{owner_idx}:{state.page}",
				)
			)
		if state.selected_repo_ids:
			multi_controls.append(
				InlineKeyboardButton(
					text=tr.t("bot.browser_btn_configure", count=len(state.selected_repo_ids)),
					callback_data=f"{cb_prefix}:go",
				)
			)
			multi_controls.append(
				InlineKeyboardButton(
					text=tr.t("bot.browser_btn_clear_sel"),
					callback_data=f"{cb_prefix}:clr:{owner_idx}:{state.page}",
				)
			)
		if multi_controls:
			rows.append(multi_controls)

		nav_row = [
			InlineKeyboardButton(
				text=tr.t("bot.browser_btn_multi_off"),
				callback_data=f"{cb_prefix}:ms:{owner_idx}:{state.page}",
			)
		]
		if back_cb:
			nav_row.append(InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb))
		rows.append(nav_row)
		return rows

	mode_row = [
		InlineKeyboardButton(
			text=tr.t("bot.browser_btn_multi_on"),
			callback_data=f"{cb_prefix}:ms:{owner_idx}:{state.page}",
		)
	]
	if add_btn:
		mode_row.append(InlineKeyboardButton(text=add_btn[0], callback_data=add_btn[1]))
	rows.append(mode_row)
	if back_cb:
		rows.append([InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb)])
	return rows


# --- Remote GitHub/GitLab Accessible Repositories Browser ---


async def refresh_remote_repos(state: BrowserState) -> list[tuple[str, str]]:
	"""Fetch accessible `(platform, full_name)` pairs across all configured source adapters."""
	adapters = list(PLATFORMS.values())
	results = await asyncio.gather(*(a.fetch_accessible_repos() for a in adapters), return_exceptions=True)
	items: list[tuple[str, str]] = []
	for adapter, res in zip(adapters, results):
		if isinstance(res, list):
			for fn in res:
				items.append((adapter.name, fn))
	state.remote_items = items
	state.selected_remote_indices.clear()
	return items


def build_remote_add_view(
	existing_repos: list[Repository],
	state: BrowserState,
	tr: Translator,
	*,
	back_cb: str = "cfg:repos",
) -> tuple[str, InlineKeyboardMarkup]:
	"""Render hierarchical Author->Short Repo picker for adding repos directly from GitHub/GitLab."""
	if not state.remote_items:
		text = f"{tr.t('bot.add_remote_title')}\n\n{tr.t('bot.add_remote_empty')}"
		markup = InlineKeyboardMarkup(inline_keyboard=[[
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb)
		]])
		return text, markup

	existing_set = {(r.platform.lower(), r.full_name.lower()) for r in existing_repos}
	indexed_items = [(idx, plat, fn) for idx, (plat, fn) in enumerate(state.remote_items)]
	grouped = group_items_by_owner(indexed_items, lambda it: it[2])
	state.owners = [owner for owner, _ in grouped]

	single_owner_only = len(grouped) <= 1
	if single_owner_only:
		state.owner_idx = 0
	elif state.owner_idx is not None and not (0 <= state.owner_idx < len(grouped)):
		state.owner_idx = None

	if state.owner_idx is None:
		total_pages = max(1, (len(grouped) + _OWNERS_PER_PAGE - 1) // _OWNERS_PER_PAGE)
		page = max(0, min(state.page, total_pages - 1))
		state.page = page
		start = page * _OWNERS_PER_PAGE
		slice_owners = grouped[start : start + _OWNERS_PER_PAGE]

		lines = [
			tr.t("bot.add_remote_title"),
			tr.t("bot.browser_pick_owner", owners=len(grouped), repos=len(state.remote_items)),
		]
		rows: list[list[InlineKeyboardButton]] = []
		btns: list[InlineKeyboardButton] = []
		for offset, (owner, items) in enumerate(slice_owners):
			o_idx = start + offset
			btns.append(
				InlineKeyboardButton(
					text=f"👤 {owner} ({len(items)})",
					callback_data=f"cfg:add:own:{o_idx}:0",
				)
			)
		for i in range(0, len(btns), 2):
			rows.append(btns[i : i + 2])
		if total_pages > 1:
			rows.append(_nav_row("cfg:add:op", page, total_pages))

		ctrl = [
			InlineKeyboardButton(
				text=tr.t("bot.browser_btn_multi_off" if state.multi_mode else "bot.browser_btn_multi_on"),
				callback_data=f"cfg:add:ms:-1:{page}",
			),
			InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=back_cb),
		]
		if state.multi_mode and state.selected_remote_indices:
			rows.append([
				InlineKeyboardButton(
					text=tr.t("bot.add_remote_btn_batch", count=len(state.selected_remote_indices)),
					callback_data="cfg:add:go",
				)
			])
		rows.append(ctrl)
		return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)

	owner_name, owner_items = grouped[state.owner_idx]
	total_pages = max(1, (len(owner_items) + _REPOS_PER_PAGE - 1) // _REPOS_PER_PAGE)
	page = max(0, min(state.page, total_pages - 1))
	state.page = page
	start = page * _REPOS_PER_PAGE
	slice_items = owner_items[start : start + _REPOS_PER_PAGE]

	lines = [
		tr.t("bot.add_remote_title"),
		tr.t("bot.browser_owner_repos", owner=escape(owner_name), count=len(owner_items)),
	]
	rows = []
	btns = []
	for item_idx, plat, fn in slice_items:
		_, short_name = split_repo_owner(fn)
		is_added = (plat.lower(), fn.lower()) in existing_set
		if state.multi_mode:
			icon = "✅ " if is_added else ("☑️ " if item_idx in state.selected_remote_indices else "⬜ ")
			cb = f"cfg:add:tog:{item_idx}:{state.owner_idx}:{page}"
		else:
			icon = "✅ " if is_added else ("🦊 " if plat == "gitlab" else "🐙 ")
			cb = f"cfg:add:one:{item_idx}:{state.owner_idx}:{page}"
		btns.append(InlineKeyboardButton(text=f"{icon}{short_name}", callback_data=cb))
	for i in range(0, len(btns), 2):
		rows.append(btns[i : i + 2])

	if total_pages > 1:
		rows.append(_nav_row(f"cfg:add:pg:{state.owner_idx}", page, total_pages))

	if state.multi_mode:
		batch_row = [
			InlineKeyboardButton(
				text=tr.t("bot.browser_btn_all_here"),
				callback_data=f"cfg:add:all:{state.owner_idx}:{page}",
			)
		]
		if state.selected_remote_indices:
			batch_row.append(
				InlineKeyboardButton(
					text=tr.t("bot.add_remote_btn_batch", count=len(state.selected_remote_indices)),
					callback_data="cfg:add:go",
				)
			)
		rows.append(batch_row)

	parent_cb = "cfg:add:root" if not single_owner_only else back_cb
	rows.append([
		InlineKeyboardButton(
			text=tr.t("bot.browser_btn_multi_off" if state.multi_mode else "bot.browser_btn_multi_on"),
			callback_data=f"cfg:add:ms:{state.owner_idx}:{page}",
		),
		InlineKeyboardButton(text=tr.t("bot.cfg_btn_back"), callback_data=parent_cb),
	])
	return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def install_repo_with_webhook(db: Database, platform: str, full_name: str, chat_id: int) -> tuple[bool, str]:
	"""Register webhook on platform, save repository to DB, and subscribe *chat_id*."""
	adapter = get_platform(platform)
	if adapter is None:
		return False, f"Unknown platform: {platform}"
	existing = await db.get_repository(full_name)
	if existing is not None:
		return False, "already_exists"

	webhook_secret = secrets.token_hex(16)
	webhook_url = f"{WEBHOOK_BASE_URL}{adapter.hook_path}"
	webhook_id = await adapter.create_webhook(full_name, webhook_url, webhook_secret)
	repo_id = await db.add_repository(adapter.name, full_name, webhook_id, webhook_secret)
	await db.add_subscription(repo_id, chat_id, transport="telegram")
	return True, str(webhook_id or "pending")


def handle_connected_browser_action(
	state: BrowserState,
	repos: list[Repository],
	parts: list[str],  # [..., action, arg1, arg2, arg3]
	action_offset: int = 2,
) -> str:
	"""Apply generic Author->Repo browser state transition.

	Returns ``"go"`` when the user clicks Configure Selected, ``"render"`` when UI
	needs redrawing, or ``"noop"`` if unrecognized.
	"""
	if len(parts) <= action_offset:
		return "noop"
	action = parts[action_offset]
	a1 = _safe_int(parts[action_offset + 1]) if len(parts) > action_offset + 1 else None
	a2 = _safe_int(parts[action_offset + 2]) if len(parts) > action_offset + 2 else None
	a3 = _safe_int(parts[action_offset + 3]) if len(parts) > action_offset + 3 else None

	if action == "root":
		state.owner_idx = None
		state.page = 0
		return "render"
	if action == "own" and a1 is not None:
		state.owner_idx = a1
		state.page = a2 or 0
		return "render"
	if action == "op" and a1 is not None:
		state.owner_idx = None
		state.page = a1
		return "render"
	if action == "pg" and a1 is not None:
		state.owner_idx = a1
		state.page = a2 or 0
		return "render"
	if action == "ms":
		state.multi_mode = not state.multi_mode
		if a1 is not None:
			state.owner_idx = None if a1 < 0 else a1
		if a2 is not None:
			state.page = a2
		return "render"
	if action == "tog" and a1 is not None:
		if a1 in state.selected_repo_ids:
			state.selected_repo_ids.remove(a1)
		else:
			state.selected_repo_ids.add(a1)
		if a2 is not None:
			state.owner_idx = None if a2 < 0 else a2
		if a3 is not None:
			state.page = a3
		return "render"
	if action == "all" and a1 is not None:
		grouped = group_items_by_owner(repos, lambda r: r.full_name)
		target_repos = grouped[a1][1] if 0 <= a1 < len(grouped) else repos
		target_ids = {r.id for r in target_repos}
		if target_ids and target_ids <= state.selected_repo_ids:
			state.selected_repo_ids -= target_ids
		else:
			state.selected_repo_ids |= target_ids
		state.owner_idx = a1
		state.page = a2 or 0
		return "render"
	if action == "clr":
		state.selected_repo_ids.clear()
		if a1 is not None:
			state.owner_idx = None if a1 < 0 else a1
		if a2 is not None:
			state.page = a2
		return "render"
	if action == "go":
		return "go"
	return "noop"


def _safe_int(value: str) -> int | None:
	try:
		return int(value)
	except ValueError:
		return None

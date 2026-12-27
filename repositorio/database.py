"""SQLite database layer for repositories, unified delivery bindings, and bot settings."""

from __future__ import annotations
from collections.abc import Sequence
from dataclasses import dataclass
import secrets
import time

import aiosqlite

from .consts import CARD_SIZE_MODES, DATABASE_PATH, DEFAULT_CARD_SIZE_MODE, DEFAULT_LANGUAGE


@dataclass(slots=True)
class Repository:
	id: int
	platform: str  # "github" | "gitlab"
	full_name: str  # "owner/repo"
	webhook_id: str | None
	webhook_secret: str
	last_webhook_at: float | None = None


@dataclass(slots=True)
class Subscription:
	id: int
	repo_id: int
	transport: str  # "telegram" | "discord"
	target: str  # Telegram chat_id string or Discord webhook URL
	label: str  # Human-readable target label (chat title, etc.)
	events: str  # "all" or JSON array like '["push","pull_request"]'
	branch_filter: str  # "*" or ordered rule list (JSON/comma)
	user_filter: str = "*"  # "*" or ordered user rule list (JSON/comma)
	link_preview: bool = False  # Legacy alias synced with delivery_mode == "link_preview"
	path_filter: str = "*"  # "*" or ordered file path rule list
	delivery_mode: str = "photo"  # "photo" | "link_preview" | "sticker" | "text"
	thread_id: int = 0  # Forum topic message_thread_id (0 = chat root / General)
	thread_title: str = ""  # Optional forum topic name
	show_diff: bool = True
	show_buttons: bool = True
	silent_mode: str = "smart"  # "smart" | "always" | "never"
	lang: str = DEFAULT_LANGUAGE  # Card & text notification language ("en" | "ru" | ...)
	card_size: str = DEFAULT_CARD_SIZE_MODE  # "auto" | "4:1" | "3:1" | "tail"
	event_pings: str = "{}"  # JSON dict mapping "all" or event type -> ["@user1", ...]

	def __post_init__(self) -> None:
		if self.link_preview and self.delivery_mode == "photo":
			self.delivery_mode = "link_preview"
		else:
			self.link_preview = self.delivery_mode == "link_preview"
		self.lang = (self.lang or DEFAULT_LANGUAGE).strip().lower() or DEFAULT_LANGUAGE
		cs = (self.card_size or DEFAULT_CARD_SIZE_MODE).strip().lower()
		self.card_size = cs if cs in CARD_SIZE_MODES else DEFAULT_CARD_SIZE_MODE

	@property
	def chat_id(self) -> int | None:
		"""Return integer chat ID when this binding targets Telegram."""
		if self.transport != "telegram":
			return None
		try:
			return int(self.target)
		except ValueError:
			return None


@dataclass(slots=True)
class LinkedGroup:
	chat_id: int
	title: str
	chat_type: str = "group"


class Database:
	def __init__(self, path: str = DATABASE_PATH):
		self._path = path
		self._db: aiosqlite.Connection | None = None

	async def initialize(self):
		"""Open the database connection, create tables, and migrate legacy chat_id schema if present."""
		self._db = await aiosqlite.connect(self._path)
		self._db.row_factory = aiosqlite.Row
		await self._db.executescript("""
			CREATE TABLE IF NOT EXISTS repositories (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				platform TEXT NOT NULL,
				full_name TEXT NOT NULL COLLATE NOCASE,
				webhook_id TEXT,
				webhook_secret TEXT NOT NULL,
				last_webhook_at REAL,
				created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
				UNIQUE(platform, full_name COLLATE NOCASE)
			);
			CREATE TABLE IF NOT EXISTS subscriptions (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				repo_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
				transport TEXT NOT NULL DEFAULT 'telegram',
				target TEXT NOT NULL,
				label TEXT NOT NULL DEFAULT '',
				events TEXT NOT NULL DEFAULT 'all',
				branch_filter TEXT NOT NULL DEFAULT '*',
				user_filter TEXT NOT NULL DEFAULT '*',
				path_filter TEXT NOT NULL DEFAULT '*',
				link_preview INTEGER NOT NULL DEFAULT 0,
				delivery_mode TEXT NOT NULL DEFAULT 'photo',
				thread_id INTEGER NOT NULL DEFAULT 0,
				thread_title TEXT NOT NULL DEFAULT '',
				show_diff INTEGER NOT NULL DEFAULT 1,
				show_buttons INTEGER NOT NULL DEFAULT 1,
				silent_mode TEXT NOT NULL DEFAULT 'smart',
				lang TEXT NOT NULL DEFAULT 'en',
				card_size TEXT NOT NULL DEFAULT 'auto',
				event_pings TEXT NOT NULL DEFAULT '{}',
				created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
				UNIQUE(repo_id, transport, target, thread_id)
			);
			CREATE TABLE IF NOT EXISTS user_mappings (
				git_login TEXT PRIMARY KEY COLLATE NOCASE,
				tg_username TEXT NOT NULL
			);
			CREATE TABLE IF NOT EXISTS chat_titles (
				chat_id INTEGER PRIMARY KEY,
				title TEXT NOT NULL DEFAULT ''
			);
			CREATE TABLE IF NOT EXISTS linked_groups (
				chat_id INTEGER PRIMARY KEY,
				title TEXT NOT NULL DEFAULT '',
				chat_type TEXT NOT NULL DEFAULT 'group',
				linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
			);
			CREATE TABLE IF NOT EXISTS link_tokens (
				token TEXT PRIMARY KEY,
				owner_id INTEGER NOT NULL,
				repo_id INTEGER REFERENCES repositories(id) ON DELETE CASCADE,
				expires_at REAL NOT NULL
			);
			CREATE TABLE IF NOT EXISTS diff_cards (
				chat_id INTEGER NOT NULL,
				message_id INTEGER NOT NULL,
				event_json TEXT NOT NULL,
				lang TEXT NOT NULL DEFAULT 'en',
				tail_seed INTEGER NOT NULL DEFAULT 0,
				link_preview INTEGER NOT NULL DEFAULT 0,
				min_size_mode TEXT NOT NULL DEFAULT 'auto',
				created_at REAL NOT NULL,
				PRIMARY KEY(chat_id, message_id)
			);
			CREATE TABLE IF NOT EXISTS sent_messages (
				chat_id INTEGER NOT NULL,
				platform TEXT NOT NULL,
				repository TEXT NOT NULL COLLATE NOCASE,
				context_type TEXT NOT NULL,
				context_ref TEXT NOT NULL,
				message_id INTEGER NOT NULL,
				context_title TEXT NOT NULL DEFAULT '',
				context_branch TEXT NOT NULL DEFAULT '',
				created_at REAL NOT NULL,
				PRIMARY KEY(chat_id, platform, repository, context_type, context_ref)
			);
			CREATE TABLE IF NOT EXISTS preview_cache (
				token TEXT PRIMARY KEY,
				image_png BLOB NOT NULL,
				title TEXT NOT NULL DEFAULT '',
				description TEXT NOT NULL DEFAULT '',
				site_name TEXT NOT NULL DEFAULT '',
				target_url TEXT NOT NULL DEFAULT '',
				chat_id INTEGER,
				message_id INTEGER,
				created_at REAL NOT NULL
			);
			CREATE TABLE IF NOT EXISTS settings (
				key TEXT PRIMARY KEY,
				value TEXT NOT NULL
			);
		""")

		repo_cols_cur = await self._db.execute("PRAGMA table_info(repositories)")
		repo_cols = {row["name"] for row in await repo_cols_cur.fetchall()}
		repo_ddl_cur = await self._db.execute(
			"SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'repositories'"
		)
		repo_ddl_row = await repo_ddl_cur.fetchone()
		repo_ddl = (repo_ddl_row["sql"] or "").lower() if repo_ddl_row else ""
		if repo_ddl and "unique(platform," not in repo_ddl.replace(" ", ""):
			repo_created_expr = "created_at" if "created_at" in repo_cols else "CURRENT_TIMESTAMP"
			repo_last_hook_expr = "last_webhook_at" if "last_webhook_at" in repo_cols else "NULL"
			await self._db.execute("PRAGMA foreign_keys = OFF")
			await self._db.executescript(f"""
				ALTER TABLE repositories RENAME TO _repositories_old;
				CREATE TABLE repositories (
					id INTEGER PRIMARY KEY AUTOINCREMENT,
					platform TEXT NOT NULL,
					full_name TEXT NOT NULL COLLATE NOCASE,
					webhook_id TEXT,
					webhook_secret TEXT NOT NULL,
					last_webhook_at REAL,
					created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
					UNIQUE(platform, full_name COLLATE NOCASE)
				);
				INSERT INTO repositories (id, platform, full_name, webhook_id, webhook_secret, last_webhook_at, created_at)
				SELECT id, platform, full_name, webhook_id, webhook_secret, {repo_last_hook_expr}, {repo_created_expr}
				FROM _repositories_old;
				DROP TABLE _repositories_old;
			""")

		repo_cols_cur = await self._db.execute("PRAGMA table_info(repositories)")
		repo_cols = {row["name"] for row in await repo_cols_cur.fetchall()}
		if repo_cols and "last_webhook_at" not in repo_cols:
			await self._db.execute("ALTER TABLE repositories ADD COLUMN last_webhook_at REAL")

		cursor = await self._db.execute("PRAGMA table_info(subscriptions)")
		cols = {row["name"] for row in await cursor.fetchall()}
		sub_ddl_cur = await self._db.execute(
			"SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'subscriptions'"
		)
		sub_ddl_row = await sub_ddl_cur.fetchone()
		sub_ddl = (sub_ddl_row["sql"] or "").lower() if sub_ddl_row else ""
		sub_created_expr = "created_at" if "created_at" in cols else "CURRENT_TIMESTAMP"

		if cols and "transport" not in cols:
			await self._db.execute("PRAGMA foreign_keys = OFF")
			await self._db.executescript(f"""
				ALTER TABLE subscriptions RENAME TO _subscriptions_old;
				CREATE TABLE subscriptions (
					id INTEGER PRIMARY KEY AUTOINCREMENT,
					repo_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
					transport TEXT NOT NULL DEFAULT 'telegram',
					target TEXT NOT NULL,
					label TEXT NOT NULL DEFAULT '',
					events TEXT NOT NULL DEFAULT 'all',
					branch_filter TEXT NOT NULL DEFAULT '*',
					user_filter TEXT NOT NULL DEFAULT '*',
					path_filter TEXT NOT NULL DEFAULT '*',
					link_preview INTEGER NOT NULL DEFAULT 0,
					delivery_mode TEXT NOT NULL DEFAULT 'photo',
					thread_id INTEGER NOT NULL DEFAULT 0,
					thread_title TEXT NOT NULL DEFAULT '',
					show_diff INTEGER NOT NULL DEFAULT 1,
					show_buttons INTEGER NOT NULL DEFAULT 1,
					silent_mode TEXT NOT NULL DEFAULT 'smart',
					lang TEXT NOT NULL DEFAULT 'en',
					card_size TEXT NOT NULL DEFAULT 'auto',
					event_pings TEXT NOT NULL DEFAULT '{{}}',
					created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
					UNIQUE(repo_id, transport, target, thread_id)
				);
				INSERT INTO subscriptions (id, repo_id, transport, target, label, events, branch_filter, user_filter, link_preview, created_at)
				SELECT id, repo_id, 'telegram', CAST(chat_id AS TEXT), '', events, branch_filter, '*', 0, {sub_created_expr}
				FROM _subscriptions_old;
				DROP TABLE _subscriptions_old;
			""")
		else:
			migrations = (
				("user_filter", "TEXT NOT NULL DEFAULT '*'"),
				("link_preview", "INTEGER NOT NULL DEFAULT 0"),
				("path_filter", "TEXT NOT NULL DEFAULT '*'"),
				("delivery_mode", "TEXT NOT NULL DEFAULT 'photo'"),
				("thread_id", "INTEGER NOT NULL DEFAULT 0"),
				("thread_title", "TEXT NOT NULL DEFAULT ''"),
				("show_diff", "INTEGER NOT NULL DEFAULT 1"),
				("show_buttons", "INTEGER NOT NULL DEFAULT 1"),
				("silent_mode", "TEXT NOT NULL DEFAULT 'smart'"),
				("lang", "TEXT NOT NULL DEFAULT 'en'"),
				("card_size", "TEXT NOT NULL DEFAULT 'auto'"),
				("event_pings", "TEXT NOT NULL DEFAULT '{}'"),
			)
			added_cols: set[str] = set()
			for col_name, col_def in migrations:
				if cols and col_name not in cols:
					await self._db.execute(f"ALTER TABLE subscriptions ADD COLUMN {col_name} {col_def}")
					added_cols.add(col_name)
			if "lang" in added_cols:
				lang_cur = await self._db.execute("SELECT value FROM settings WHERE key = 'language'")
				lang_row = await lang_cur.fetchone()
				backfill_lang = (str(lang_row["value"]).strip().lower() if lang_row and lang_row["value"] else DEFAULT_LANGUAGE)
				if backfill_lang:
					await self._db.execute("UPDATE subscriptions SET lang = ?", (backfill_lang,))
			if "card_size" in added_cols:
				size_cur = await self._db.execute("SELECT value FROM settings WHERE key = 'card_size'")
				size_row = await size_cur.fetchone()
				backfill_size = (str(size_row["value"]).strip().lower() if size_row and size_row["value"] else DEFAULT_CARD_SIZE_MODE)
				if backfill_size in CARD_SIZE_MODES:
					await self._db.execute("UPDATE subscriptions SET card_size = ?", (backfill_size,))
			await self._db.execute(
				"UPDATE subscriptions SET delivery_mode = 'link_preview' WHERE link_preview = 1 AND delivery_mode = 'photo'"
			)
			if sub_ddl and "target,thread_id)" not in sub_ddl.replace(" ", ""):
				await self._db.execute("PRAGMA foreign_keys = OFF")
				await self._db.executescript(f"""
					ALTER TABLE subscriptions RENAME TO _subscriptions_old;
					CREATE TABLE subscriptions (
						id INTEGER PRIMARY KEY AUTOINCREMENT,
						repo_id INTEGER NOT NULL REFERENCES repositories(id) ON DELETE CASCADE,
						transport TEXT NOT NULL DEFAULT 'telegram',
						target TEXT NOT NULL,
						label TEXT NOT NULL DEFAULT '',
						events TEXT NOT NULL DEFAULT 'all',
						branch_filter TEXT NOT NULL DEFAULT '*',
						user_filter TEXT NOT NULL DEFAULT '*',
						path_filter TEXT NOT NULL DEFAULT '*',
						link_preview INTEGER NOT NULL DEFAULT 0,
						delivery_mode TEXT NOT NULL DEFAULT 'photo',
						thread_id INTEGER NOT NULL DEFAULT 0,
						thread_title TEXT NOT NULL DEFAULT '',
						show_diff INTEGER NOT NULL DEFAULT 1,
						show_buttons INTEGER NOT NULL DEFAULT 1,
						silent_mode TEXT NOT NULL DEFAULT 'smart',
						lang TEXT NOT NULL DEFAULT 'en',
						card_size TEXT NOT NULL DEFAULT 'auto',
						event_pings TEXT NOT NULL DEFAULT '{{}}',
						created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
						UNIQUE(repo_id, transport, target, thread_id)
					);
					INSERT INTO subscriptions (id, repo_id, transport, target, label, events, branch_filter, user_filter, path_filter, link_preview, delivery_mode, thread_id, thread_title, show_diff, show_buttons, silent_mode, lang, card_size, event_pings, created_at)
					SELECT id, repo_id, transport, target, label, events, branch_filter, user_filter, path_filter, link_preview, delivery_mode, thread_id, thread_title, show_diff, show_buttons, silent_mode, COALESCE(NULLIF(lang, ''), 'en'), COALESCE(NULLIF(card_size, ''), 'auto'), {("COALESCE(NULLIF(event_pings, ''), '{}')" if "event_pings" in cols else "'{}'")}, {sub_created_expr}
					FROM _subscriptions_old;
					DROP TABLE _subscriptions_old;
				""")

		dc_cols_cur = await self._db.execute("PRAGMA table_info(diff_cards)")
		dc_cols = {row["name"] for row in await dc_cols_cur.fetchall()}
		if dc_cols and "min_size_mode" not in dc_cols:
			await self._db.execute("ALTER TABLE diff_cards ADD COLUMN min_size_mode TEXT NOT NULL DEFAULT 'auto'")

		pc_cols_cur = await self._db.execute("PRAGMA table_info(preview_cache)")
		pc_cols = {row["name"] for row in await pc_cols_cur.fetchall()}
		if pc_cols:
			for col_name, col_def in (("chat_id", "INTEGER"), ("message_id", "INTEGER"), ("site_name", "TEXT NOT NULL DEFAULT ''")):
				if col_name not in pc_cols:
					await self._db.execute(f"ALTER TABLE preview_cache ADD COLUMN {col_name} {col_def}")

		sm_cols_cur = await self._db.execute("PRAGMA table_info(sent_messages)")
		sm_cols = {row["name"] for row in await sm_cols_cur.fetchall()}
		if sm_cols:
			for col_name, col_def in (
				("context_title", "TEXT NOT NULL DEFAULT ''"),
				("context_branch", "TEXT NOT NULL DEFAULT ''"),
			):
				if col_name not in sm_cols:
					await self._db.execute(f"ALTER TABLE sent_messages ADD COLUMN {col_name} {col_def}")

		await self._db.execute("PRAGMA foreign_keys = ON")
		await self._db.commit()

	async def close(self):
		"""Close the database connection."""
		if self._db:
			await self._db.close()
			self._db = None

	def _ensure_connected(self) -> aiosqlite.Connection:
		if self._db is None:
			raise RuntimeError("Database not initialized. Call initialize() first.")
		return self._db

	# --- Repositories ---

	@staticmethod
	def wildcard_candidates(full_name: str) -> list[str]:
		"""Return parent namespace wildcard patterns (`a/b/c` -> `['a/b/*', 'a/*']`)."""
		parts = [p for p in (full_name or "").strip("/").split("/") if p]
		out: list[str] = []
		for i in range(len(parts) - 1, 0, -1):
			out.append(f"{'/'.join(parts[:i])}/*")
		return out

	async def add_repository(self, platform: str, full_name: str, webhook_id: str | None, webhook_secret: str) -> int:
		"""Insert a new repository. Returns its row ID."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"INSERT INTO repositories (platform, full_name, webhook_id, webhook_secret) VALUES (?, ?, ?, ?)",
			(platform.lower(), full_name, webhook_id, webhook_secret),
		)
		await db.commit()
		return cursor.lastrowid

	async def update_repository_webhook(self, repo_id: int, webhook_id: str | None, webhook_secret: str) -> bool:
		"""Update webhook_id and webhook_secret for an existing repository row."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"UPDATE repositories SET webhook_id = ?, webhook_secret = ? WHERE id = ?",
			(webhook_id, webhook_secret, repo_id),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def remove_repository(self, full_name: str, platform: str | None = None) -> Repository | None:
		"""Delete a repository by full_name (and optional platform). Returns the deleted record or None."""
		db = self._ensure_connected()
		row = await self._get_repo_row(full_name, platform=platform)
		if row is None:
			return None
		repo = self._row_to_repo(row)
		await db.execute("DELETE FROM repositories WHERE id = ?", (repo.id,))
		await db.commit()
		return repo

	async def remove_repository_by_id(self, repo_id: int) -> Repository | None:
		"""Delete a repository by primary key ID. Returns the deleted record or None."""
		db = self._ensure_connected()
		repo = await self.get_repository_by_id(repo_id)
		if repo is None:
			return None
		await db.execute("DELETE FROM repositories WHERE id = ?", (repo.id,))
		await db.commit()
		return repo

	async def get_repository(self, full_name: str, platform: str | None = None) -> Repository | None:
		"""Look up a repository by full_name (and optional platform), case-insensitive."""
		row = await self._get_repo_row(full_name, platform=platform)
		return self._row_to_repo(row) if row else None

	async def get_repository_by_id(self, repo_id: int) -> Repository | None:
		"""Look up a repository by primary key ID."""
		db = self._ensure_connected()
		cursor = await db.execute("SELECT * FROM repositories WHERE id = ?", (repo_id,))
		row = await cursor.fetchone()
		return self._row_to_repo(row) if row else None

	async def get_repository_by_platform(self, platform: str, full_name: str) -> Repository | None:
		"""Look up a repository by platform and full_name (case-insensitive)."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"SELECT * FROM repositories WHERE platform = ? AND full_name = ? COLLATE NOCASE",
			(platform.lower(), full_name),
		)
		row = await cursor.fetchone()
		return self._row_to_repo(row) if row else None

	async def find_repository_for_webhook(self, platform: str, full_name: str) -> Repository | None:
		"""Resolve exact repository first, falling back to parent `owner/*` organization entries."""
		if not full_name:
			return None
		exact = await self.get_repository_by_platform(platform, full_name)
		if exact is not None:
			return exact
		for pattern in self.wildcard_candidates(full_name):
			matched = await self.get_repository_by_platform(platform, pattern)
			if matched is not None:
				return matched
		return None

	async def list_repositories(self) -> list[Repository]:
		"""Return all tracked repositories, ordered by creation time."""
		db = self._ensure_connected()
		cursor = await db.execute("SELECT * FROM repositories ORDER BY created_at")
		rows = await cursor.fetchall()
		return [self._row_to_repo(r) for r in rows]

	async def _get_repo_row(self, full_name: str, platform: str | None = None):
		db = self._ensure_connected()
		if platform is not None:
			cursor = await db.execute(
				"SELECT * FROM repositories WHERE platform = ? AND full_name = ? COLLATE NOCASE",
				(platform.lower(), full_name),
			)
		else:
			cursor = await db.execute(
				"SELECT * FROM repositories WHERE full_name = ? COLLATE NOCASE",
				(full_name,),
			)
		return await cursor.fetchone()

	async def touch_repository_webhook(self, repo_id: int) -> None:
		"""Record current timestamp as the latest received webhook time for *repo_id*."""
		db = self._ensure_connected()
		await db.execute(
			"UPDATE repositories SET last_webhook_at = ? WHERE id = ?",
			(time.time(), repo_id),
		)
		await db.commit()

	@staticmethod
	def _row_to_repo(row) -> Repository:
		keys = row.keys()
		return Repository(
			id=row["id"], platform=row["platform"], full_name=row["full_name"],
			webhook_id=row["webhook_id"], webhook_secret=row["webhook_secret"],
			last_webhook_at=row["last_webhook_at"] if "last_webhook_at" in keys else None,
		)

	# --- Unified Delivery Subscriptions (Telegram / Discord / ...) ---

	_SUB_JOIN_SELECT = (
		"r.*, s.id as sub_id, s.repo_id, s.transport, s.target, s.label, s.events, "
		"s.branch_filter, s.user_filter, s.path_filter, s.link_preview, s.delivery_mode, "
		"s.thread_id, s.thread_title, s.show_diff, s.show_buttons, s.silent_mode, s.lang, s.card_size, s.event_pings"
	)

	async def add_subscription(
		self,
		repo_id: int,
		target: int | str,
		events: str = "all",
		branch_filter: str = "*",
		user_filter: str = "*",
		*,
		transport: str = "telegram",
		label: str = "",
		link_preview: bool = False,
		path_filter: str = "*",
		delivery_mode: str | None = None,
		thread_id: int = 0,
		thread_title: str = "",
		show_diff: bool = True,
		show_buttons: bool = True,
		silent_mode: str = "smart",
		lang: str | None = None,
		card_size: str | None = None,
	) -> int:
		"""Create or update a delivery binding for (repo, transport, target, thread_id). Returns its row ID."""
		db = self._ensure_connected()
		target_str = str(target)
		resolved_mode = delivery_mode or ("link_preview" if link_preview else "photo")
		resolved_lp = int(resolved_mode == "link_preview")
		tid = int(thread_id or 0)
		explicit_lang = (lang or "").strip().lower()
		resolved_lang = explicit_lang or DEFAULT_LANGUAGE
		explicit_size = (card_size or "").strip().lower()
		if explicit_size and explicit_size not in CARD_SIZE_MODES:
			explicit_size = DEFAULT_CARD_SIZE_MODE
		resolved_size = explicit_size or DEFAULT_CARD_SIZE_MODE
		await db.execute(
			"""
			INSERT INTO subscriptions (
				repo_id, transport, target, label, events, branch_filter, user_filter,
				path_filter, link_preview, delivery_mode, thread_id, thread_title,
				show_diff, show_buttons, silent_mode, lang, card_size
			)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(repo_id, transport, target, thread_id) DO UPDATE SET
				events = excluded.events,
				branch_filter = excluded.branch_filter,
				user_filter = excluded.user_filter,
				path_filter = excluded.path_filter,
				link_preview = excluded.link_preview,
				delivery_mode = excluded.delivery_mode,
				thread_title = CASE WHEN excluded.thread_title != '' THEN excluded.thread_title ELSE subscriptions.thread_title END,
				show_diff = excluded.show_diff,
				show_buttons = excluded.show_buttons,
				silent_mode = excluded.silent_mode,
				lang = CASE WHEN ? != '' THEN ? ELSE subscriptions.lang END,
				card_size = CASE WHEN ? != '' THEN ? ELSE subscriptions.card_size END,
				label = CASE WHEN excluded.label != '' THEN excluded.label ELSE subscriptions.label END
			""",
			(
				repo_id, transport, target_str, label, events, branch_filter, user_filter,
				path_filter, resolved_lp, resolved_mode, tid, thread_title,
				int(show_diff), int(show_buttons), silent_mode, resolved_lang, resolved_size,
				explicit_lang, explicit_lang, explicit_size, explicit_size,
			),
		)
		cleaned_label = (label or "").strip()
		if cleaned_label and transport == "telegram":
			try:
				cid = int(target_str)
			except ValueError:
				cid = None
			if cid is not None:
				await db.execute(
					"INSERT INTO chat_titles (chat_id, title) VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title",
					(cid, cleaned_label),
				)
		await db.commit()
		cursor = await db.execute(
			"SELECT id FROM subscriptions WHERE repo_id = ? AND transport = ? AND target = ? AND thread_id = ?",
			(repo_id, transport, target_str, tid),
		)
		row = await cursor.fetchone()
		return int(row["id"])

	async def remove_subscription(
		self,
		repo_id: int,
		target: int | str,
		*,
		transport: str = "telegram",
		thread_id: int | None = None,
	) -> bool:
		"""Remove binding(s) by (repo_id, transport, target[, thread_id]). Returns True if deleted."""
		db = self._ensure_connected()
		if thread_id is not None:
			cursor = await db.execute(
				"DELETE FROM subscriptions WHERE repo_id = ? AND transport = ? AND target = ? AND thread_id = ?",
				(repo_id, transport, str(target), int(thread_id)),
			)
		else:
			cursor = await db.execute(
				"DELETE FROM subscriptions WHERE repo_id = ? AND transport = ? AND target = ?",
				(repo_id, transport, str(target)),
			)
		await db.commit()
		return cursor.rowcount > 0

	async def remove_subscription_by_id(self, sub_id: int) -> bool:
		"""Remove any binding by its subscription ID."""
		db = self._ensure_connected()
		cursor = await db.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
		await db.commit()
		return cursor.rowcount > 0

	async def get_subscription_by_id(self, sub_id: int) -> tuple[Repository, Subscription] | None:
		"""Fetch a single (Repository, Subscription) pair by subscription ID."""
		db = self._ensure_connected()
		cursor = await db.execute(
			f"""SELECT {self._SUB_JOIN_SELECT}
			   FROM subscriptions s JOIN repositories r ON s.repo_id = r.id
			   WHERE s.id = ?""",
			(sub_id,),
		)
		row = await cursor.fetchone()
		return self._unpack_joined_row(row) if row else None

	async def get_subscriptions_for_repo(self, full_name: str, *, platform: str | None = None) -> list[Subscription]:
		"""Return delivery bindings for an exact repository plus matching `owner/*` wildcards."""
		db = self._ensure_connected()
		patterns = [full_name, *self.wildcard_candidates(full_name)]
		placeholders = ",".join("? COLLATE NOCASE" for _ in patterns)
		params: list[object] = list(patterns)
		platform_sql = ""
		if platform is not None:
			platform_sql = "AND r.platform = ?"
			params.append(platform.lower())

		cursor = await db.execute(
			f"""SELECT s.* FROM subscriptions s
			   JOIN repositories r ON s.repo_id = r.id
			   WHERE r.full_name IN ({placeholders}) {platform_sql}
			   ORDER BY CASE WHEN r.full_name LIKE '%/*' THEN 1 ELSE 0 END, LENGTH(r.full_name) DESC, s.id""",
			params,
		)
		rows = await cursor.fetchall()
		seen_targets: set[tuple[str, str, int]] = set()
		result: list[Subscription] = []
		for r in rows:
			sub = self._row_to_sub(r)
			key = (sub.transport, sub.target, sub.thread_id)
			if key in seen_targets:
				continue
			seen_targets.add(key)
			result.append(sub)
		return result

	async def get_subscriptions_for_event(self, platform: str, full_name: str) -> list[Subscription]:
		"""Return delivery bindings scoped by platform for exact repo or matching `owner/*` orgs."""
		return await self.get_subscriptions_for_repo(full_name, platform=platform)

	async def get_subscriptions_by_repo_id(self, repo_id: int) -> list[Subscription]:
		"""Return all delivery bindings for a repository by repo_id."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"SELECT * FROM subscriptions WHERE repo_id = ? ORDER BY id",
			(repo_id,),
		)
		rows = await cursor.fetchall()
		return [self._row_to_sub(r) for r in rows]

	async def get_subscriptions_for_chat(self, chat_id: int) -> list[tuple[Repository, Subscription]]:
		"""Return all (repo, subscription) Telegram bindings for a specific chat."""
		db = self._ensure_connected()
		cursor = await db.execute(
			f"""SELECT {self._SUB_JOIN_SELECT}
			   FROM subscriptions s JOIN repositories r ON s.repo_id = r.id
			   WHERE s.transport = 'telegram' AND s.target = ?
			   ORDER BY s.id""",
			(str(chat_id),),
		)
		rows = await cursor.fetchall()
		return [self._unpack_joined_row(r) for r in rows]

	async def get_all_subscriptions(self) -> list[tuple[Repository, Subscription]]:
		"""Return every (repo, subscription) binding across all transports."""
		db = self._ensure_connected()
		cursor = await db.execute(
			f"""SELECT {self._SUB_JOIN_SELECT}
			   FROM subscriptions s JOIN repositories r ON s.repo_id = r.id
			   ORDER BY r.id, s.id"""
		)
		rows = await cursor.fetchall()
		return [self._unpack_joined_row(r) for r in rows]

	@classmethod
	def _unpack_joined_row(cls, r) -> tuple[Repository, Subscription]:
		keys = r.keys()
		mode = str(r["delivery_mode"]) if "delivery_mode" in keys else ("link_preview" if r["link_preview"] else "photo")
		return (
			cls._row_to_repo(r),
			Subscription(
				id=r["sub_id"], repo_id=r["repo_id"], transport=r["transport"],
				target=r["target"], label=r["label"], events=r["events"],
				branch_filter=r["branch_filter"], user_filter=r["user_filter"],
				link_preview=(mode == "link_preview"),
				path_filter=str(r["path_filter"]) if "path_filter" in keys else "*",
				delivery_mode=mode,
				thread_id=int(r["thread_id"]) if "thread_id" in keys else 0,
				thread_title=str(r["thread_title"]) if "thread_title" in keys else "",
				show_diff=bool(r["show_diff"]) if "show_diff" in keys else True,
				show_buttons=bool(r["show_buttons"]) if "show_buttons" in keys else True,
				silent_mode=str(r["silent_mode"]) if "silent_mode" in keys else "smart",
				lang=str(r["lang"]) if ("lang" in keys and r["lang"]) else DEFAULT_LANGUAGE,
				card_size=str(r["card_size"]) if ("card_size" in keys and r["card_size"]) else DEFAULT_CARD_SIZE_MODE,
				event_pings=str(r["event_pings"]) if ("event_pings" in keys and r["event_pings"]) else "{}",
			),
		)

	@staticmethod
	def _row_to_sub(row) -> Subscription:
		keys = row.keys()
		mode = str(row["delivery_mode"]) if "delivery_mode" in keys else ("link_preview" if row["link_preview"] else "photo")
		return Subscription(
			id=row["id"], repo_id=row["repo_id"], transport=row["transport"],
			target=row["target"], label=row["label"], events=row["events"],
			branch_filter=row["branch_filter"], user_filter=row["user_filter"],
			link_preview=(mode == "link_preview"),
			path_filter=str(row["path_filter"]) if "path_filter" in keys else "*",
			delivery_mode=mode,
			thread_id=int(row["thread_id"]) if "thread_id" in keys else 0,
			thread_title=str(row["thread_title"]) if "thread_title" in keys else "",
			show_diff=bool(row["show_diff"]) if "show_diff" in keys else True,
			show_buttons=bool(row["show_buttons"]) if "show_buttons" in keys else True,
			silent_mode=str(row["silent_mode"]) if "silent_mode" in keys else "smart",
			lang=str(row["lang"]) if ("lang" in keys and row["lang"]) else DEFAULT_LANGUAGE,
			card_size=str(row["card_size"]) if ("card_size" in keys and row["card_size"]) else DEFAULT_CARD_SIZE_MODE,
			event_pings=str(row["event_pings"]) if ("event_pings" in keys and row["event_pings"]) else "{}",
		)

	async def update_subscription_events_by_id(self, sub_id: int, events: str) -> bool:
		"""Update event filter by subscription ID."""
		db = self._ensure_connected()
		cursor = await db.execute("UPDATE subscriptions SET events = ? WHERE id = ?", (events, sub_id))
		await db.commit()
		return cursor.rowcount > 0

	async def update_subscription_branches_by_id(self, sub_id: int, branch_filter: str) -> bool:
		"""Update branch filter by subscription ID."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"UPDATE subscriptions SET branch_filter = ? WHERE id = ?", (branch_filter, sub_id),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def update_subscription_events(self, repo_id: int, chat_id: int, events: str) -> bool:
		"""Update events filter for a Telegram (repo_id, chat_id) binding."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"UPDATE subscriptions SET events = ? WHERE repo_id = ? AND transport = 'telegram' AND target = ?",
			(events, repo_id, str(chat_id)),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def update_subscription_branches(self, repo_id: int, chat_id: int, branch_filter: str) -> bool:
		"""Update branch filter for a Telegram (repo_id, chat_id) binding."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"UPDATE subscriptions SET branch_filter = ? WHERE repo_id = ? AND transport = 'telegram' AND target = ?",
			(branch_filter, repo_id, str(chat_id)),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def update_subscription_users_by_id(self, sub_id: int, user_filter: str) -> bool:
		"""Update user filter by subscription ID."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"UPDATE subscriptions SET user_filter = ? WHERE id = ?", (user_filter, sub_id),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def update_subscription_users(self, repo_id: int, chat_id: int, user_filter: str) -> bool:
		"""Update user filter for a Telegram (repo_id, chat_id) binding."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"UPDATE subscriptions SET user_filter = ? WHERE repo_id = ? AND transport = 'telegram' AND target = ?",
			(user_filter, repo_id, str(chat_id)),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def get_subscriptions_by_ids(
		self,
		sub_ids: Sequence[int],
	) -> list[tuple[Repository, Subscription]]:
		"""Fetch multiple (Repository, Subscription) pairs preserving requested ID order."""
		ids = [int(x) for x in sub_ids]
		if not ids:
			return []
		db = self._ensure_connected()
		placeholders = ",".join("?" for _ in ids)
		cursor = await db.execute(
			f"""SELECT {self._SUB_JOIN_SELECT}
			   FROM subscriptions s JOIN repositories r ON s.repo_id = r.id
			   WHERE s.id IN ({placeholders})""",
			ids,
		)
		rows = await cursor.fetchall()
		by_id = {int(r["sub_id"]): self._unpack_joined_row(r) for r in rows}
		return [by_id[sid] for sid in ids if sid in by_id]

	async def bulk_update_subscription_events(self, updates: Sequence[tuple[int, str]]) -> None:
		"""Batch-update event filters as ``(sub_id, events)`` pairs in one transaction."""
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET events = ? WHERE id = ?",
			[(events, sub_id) for sub_id, events in updates],
		)
		await db.commit()

	async def bulk_update_subscription_branches(self, updates: Sequence[tuple[int, str]]) -> None:
		"""Batch-update branch filters as ``(sub_id, branch_filter)`` pairs in one transaction."""
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET branch_filter = ? WHERE id = ?",
			[(bf, sub_id) for sub_id, bf in updates],
		)
		await db.commit()

	async def bulk_update_subscription_users(self, updates: Sequence[tuple[int, str]]) -> None:
		"""Batch-update user filters as ``(sub_id, user_filter)`` pairs in one transaction."""
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET user_filter = ? WHERE id = ?",
			[(uf, sub_id) for sub_id, uf in updates],
		)
		await db.commit()

	async def update_subscription_link_preview_by_id(self, sub_id: int, enabled: bool) -> bool:
		"""Enable or disable large link_preview delivery mode for a binding."""
		return await self.update_subscription_delivery_mode_by_id(
			sub_id, "link_preview" if enabled else "photo",
		)

	async def bulk_update_subscription_link_preview(self, updates: Sequence[tuple[int, bool]]) -> None:
		"""Batch-update link_preview mode as ``(sub_id, enabled)`` pairs in one transaction."""
		await self.bulk_update_subscription_delivery_mode(
			[(sub_id, "link_preview" if enabled else "photo") for sub_id, enabled in updates],
		)

	async def update_subscription_paths_by_id(self, sub_id: int, path_filter: str) -> bool:
		"""Update file path filter by subscription ID."""
		db = self._ensure_connected()
		cursor = await db.execute("UPDATE subscriptions SET path_filter = ? WHERE id = ?", (path_filter, sub_id))
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_paths(self, updates: Sequence[tuple[int, str]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET path_filter = ? WHERE id = ?",
			[(pf, sub_id) for sub_id, pf in updates],
		)
		await db.commit()

	async def update_subscription_delivery_mode_by_id(self, sub_id: int, mode: str) -> bool:
		db = self._ensure_connected()
		lp = int(mode == "link_preview")
		cursor = await db.execute(
			"UPDATE subscriptions SET delivery_mode = ?, link_preview = ? WHERE id = ?",
			(mode, lp, sub_id),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_delivery_mode(self, updates: Sequence[tuple[int, str]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET delivery_mode = ?, link_preview = ? WHERE id = ?",
			[(m, int(m == "link_preview"), sub_id) for sub_id, m in updates],
		)
		await db.commit()

	async def update_subscription_show_diff_by_id(self, sub_id: int, enabled: bool) -> bool:
		db = self._ensure_connected()
		cursor = await db.execute("UPDATE subscriptions SET show_diff = ? WHERE id = ?", (int(enabled), sub_id))
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_show_diff(self, updates: Sequence[tuple[int, bool]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET show_diff = ? WHERE id = ?",
			[(int(en), sub_id) for sub_id, en in updates],
		)
		await db.commit()

	async def update_subscription_show_buttons_by_id(self, sub_id: int, enabled: bool) -> bool:
		db = self._ensure_connected()
		cursor = await db.execute("UPDATE subscriptions SET show_buttons = ? WHERE id = ?", (int(enabled), sub_id))
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_show_buttons(self, updates: Sequence[tuple[int, bool]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET show_buttons = ? WHERE id = ?",
			[(int(en), sub_id) for sub_id, en in updates],
		)
		await db.commit()

	async def update_subscription_silent_mode_by_id(self, sub_id: int, mode: str) -> bool:
		db = self._ensure_connected()
		cursor = await db.execute("UPDATE subscriptions SET silent_mode = ? WHERE id = ?", (mode, sub_id))
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_silent_mode(self, updates: Sequence[tuple[int, str]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET silent_mode = ? WHERE id = ?",
			[(m, sub_id) for sub_id, m in updates],
		)
		await db.commit()

	async def update_subscription_lang_by_id(self, sub_id: int, lang: str) -> bool:
		db = self._ensure_connected()
		norm = (lang or DEFAULT_LANGUAGE).strip().lower() or DEFAULT_LANGUAGE
		cursor = await db.execute("UPDATE subscriptions SET lang = ? WHERE id = ?", (norm, sub_id))
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_lang(self, updates: Sequence[tuple[int, str]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET lang = ? WHERE id = ?",
			[((lang or DEFAULT_LANGUAGE).strip().lower() or DEFAULT_LANGUAGE, sub_id) for sub_id, lang in updates],
		)
		await db.commit()

	async def update_subscription_card_size_by_id(self, sub_id: int, card_size: str) -> bool:
		db = self._ensure_connected()
		norm = (card_size or DEFAULT_CARD_SIZE_MODE).strip().lower()
		if norm not in CARD_SIZE_MODES:
			norm = DEFAULT_CARD_SIZE_MODE
		cursor = await db.execute("UPDATE subscriptions SET card_size = ? WHERE id = ?", (norm, sub_id))
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_card_size(self, updates: Sequence[tuple[int, str]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		rows = []
		for sub_id, cs in updates:
			norm = (cs or DEFAULT_CARD_SIZE_MODE).strip().lower()
			rows.append((norm if norm in CARD_SIZE_MODES else DEFAULT_CARD_SIZE_MODE, sub_id))
		await db.executemany("UPDATE subscriptions SET card_size = ? WHERE id = ?", rows)
		await db.commit()

	async def update_subscription_event_pings_by_id(self, sub_id: int, event_pings: str) -> bool:
		db = self._ensure_connected()
		cursor = await db.execute(
			"UPDATE subscriptions SET event_pings = ? WHERE id = ?",
			(event_pings or "{}", sub_id),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def bulk_update_subscription_event_pings(self, updates: Sequence[tuple[int, str]]) -> None:
		if not updates:
			return
		db = self._ensure_connected()
		await db.executemany(
			"UPDATE subscriptions SET event_pings = ? WHERE id = ?",
			[(raw or "{}", sub_id) for sub_id, raw in updates],
		)
		await db.commit()

	async def update_subscription_thread_by_id(self, sub_id: int, thread_id: int, thread_title: str = "") -> bool:
		"""Assign or clear forum topic `thread_id` on an existing subscription."""
		db = self._ensure_connected()
		try:
			cursor = await db.execute(
				"UPDATE subscriptions SET thread_id = ?, thread_title = ? WHERE id = ?",
				(int(thread_id or 0), thread_title, sub_id),
			)
			await db.commit()
			return cursor.rowcount > 0
		except aiosqlite.IntegrityError:
			return False

	async def update_subscription_labels_for_chat(self, chat_id: int, title: str) -> None:
		"""Remember human-readable chat name for *chat_id* in `chat_titles`, `linked_groups`, and bindings."""
		cleaned = (title or "").strip()
		if not cleaned:
			return
		db = self._ensure_connected()
		await db.execute(
			"INSERT INTO chat_titles (chat_id, title) VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET title = excluded.title",
			(int(chat_id), cleaned),
		)
		await db.execute(
			"UPDATE linked_groups SET title = ? WHERE chat_id = ? AND (title = '' OR title != ?)",
			(cleaned, int(chat_id), cleaned),
		)
		await db.execute(
			"UPDATE subscriptions SET label = ? WHERE transport = 'telegram' AND target = ?",
			(cleaned, str(chat_id)),
		)
		await db.commit()

	async def get_chat_titles(self) -> dict[int, str]:
		"""Return known Telegram chat_id -> human-readable title mapping."""
		db = self._ensure_connected()
		titles: dict[int, str] = {}
		cur = await db.execute("SELECT chat_id, title FROM linked_groups WHERE title != ''")
		for row in await cur.fetchall():
			titles[int(row["chat_id"])] = str(row["title"])
		cur2 = await db.execute("SELECT chat_id, title FROM chat_titles WHERE title != ''")
		for row in await cur2.fetchall():
			titles[int(row["chat_id"])] = str(row["title"])
		return titles

	# --- Git Login -> @Telegram User Mappings ---

	async def set_user_mapping(self, git_login: str, tg_username: str) -> None:
		db = self._ensure_connected()
		norm_git = git_login.strip().lstrip("@")
		norm_tg = "@" + tg_username.strip().lstrip("@")
		await db.execute(
			"""
			INSERT INTO user_mappings (git_login, tg_username) VALUES (?, ?)
			ON CONFLICT(git_login) DO UPDATE SET tg_username = excluded.tg_username
			""",
			(norm_git, norm_tg),
		)
		await db.commit()

	async def remove_user_mapping(self, git_login: str) -> bool:
		db = self._ensure_connected()
		cursor = await db.execute(
			"DELETE FROM user_mappings WHERE git_login = ? COLLATE NOCASE",
			(git_login.strip().lstrip("@"),),
		)
		await db.commit()
		return cursor.rowcount > 0

	async def list_user_mappings(self) -> list[tuple[str, str]]:
		db = self._ensure_connected()
		cursor = await db.execute("SELECT git_login, tg_username FROM user_mappings ORDER BY git_login COLLATE NOCASE")
		return [(str(r["git_login"]), str(r["tg_username"])) for r in await cursor.fetchall()]

	async def get_user_mapping_map(self) -> dict[str, str]:
		"""Return lowercase ``git_login -> '@tg_username'`` dictionary."""
		pairs = await self.list_user_mappings()
		return {git.lower(): tg for git, tg in pairs}

	async def bulk_remove_subscriptions(self, sub_ids: Sequence[int]) -> int:
		"""Remove multiple subscriptions by ID in one transaction."""
		ids = [int(x) for x in sub_ids]
		if not ids:
			return 0
		db = self._ensure_connected()
		placeholders = ",".join("?" for _ in ids)
		cursor = await db.execute(f"DELETE FROM subscriptions WHERE id IN ({placeholders})", ids)
		await db.commit()
		return cursor.rowcount

	# --- Linked Groups & One-Time Link Tokens ---

	async def upsert_linked_group(self, chat_id: int, title: str, chat_type: str = "group") -> None:
		"""Register or update metadata for a Telegram group linked via `@bot HASH`."""
		db = self._ensure_connected()
		await db.execute(
			"""
			INSERT INTO linked_groups (chat_id, title, chat_type)
			VALUES (?, ?, ?)
			ON CONFLICT(chat_id) DO UPDATE SET
				title = excluded.title,
				chat_type = excluded.chat_type
			""",
			(chat_id, title, chat_type),
		)
		await db.commit()

	async def get_linked_group(self, chat_id: int) -> LinkedGroup | None:
		db = self._ensure_connected()
		cursor = await db.execute("SELECT * FROM linked_groups WHERE chat_id = ?", (chat_id,))
		row = await cursor.fetchone()
		if row is None:
			return None
		return LinkedGroup(chat_id=row["chat_id"], title=row["title"], chat_type=row["chat_type"])

	async def list_linked_groups(self) -> list[LinkedGroup]:
		db = self._ensure_connected()
		cursor = await db.execute("SELECT * FROM linked_groups ORDER BY linked_at")
		rows = await cursor.fetchall()
		return [LinkedGroup(chat_id=r["chat_id"], title=r["title"], chat_type=r["chat_type"]) for r in rows]

	async def remove_linked_group(self, chat_id: int) -> bool:
		db = self._ensure_connected()
		cursor = await db.execute("DELETE FROM linked_groups WHERE chat_id = ?", (chat_id,))
		await db.commit()
		return cursor.rowcount > 0

	async def create_link_token(
		self,
		owner_id: int,
		repo_id: int | None = None,
		ttl_seconds: int = 900,
	) -> str:
		"""Create a single-use verification hash for linking a target group via `@bot HASH`."""
		db = self._ensure_connected()
		now = time.time()
		await db.execute("DELETE FROM link_tokens WHERE expires_at < ?", (now,))
		token = secrets.token_hex(4).upper()
		await db.execute(
			"INSERT INTO link_tokens (token, owner_id, repo_id, expires_at) VALUES (?, ?, ?, ?)",
			(token, owner_id, repo_id, now + ttl_seconds),
		)
		await db.commit()
		return token

	async def consume_link_token(self, token: str, owner_id: int) -> tuple[bool, int | None]:
		"""Validate and consume a group-linking hash sent by *owner_id*. Returns ``(ok, repo_id)``."""
		db = self._ensure_connected()
		norm = token.strip().upper()
		now = time.time()
		cursor = await db.execute(
			"SELECT token, owner_id, repo_id, expires_at FROM link_tokens WHERE token = ?",
			(norm,),
		)
		row = await cursor.fetchone()
		if row is None or int(row["owner_id"]) != owner_id or float(row["expires_at"]) < now:
			if row is not None and float(row["expires_at"]) < now:
				await db.execute("DELETE FROM link_tokens WHERE token = ?", (norm,))
				await db.commit()
			return False, None
		repo_id = row["repo_id"]
		await db.execute("DELETE FROM link_tokens WHERE token = ?", (norm,))
		await db.commit()
		return True, int(repo_id) if repo_id is not None else None

	# --- Settings ---

	async def get_setting(self, key: str, default: str | None = None) -> str | None:
		"""Fetch a bot setting value by key."""
		db = self._ensure_connected()
		cursor = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
		row = await cursor.fetchone()
		return str(row["value"]) if row else default

	async def set_setting(self, key: str, value: str) -> None:
		"""Persist a bot setting value."""
		db = self._ensure_connected()
		await db.execute(
			"INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
			(key, value),
		)
		await db.commit()

	# --- Persistent Single-Commit Diffs ---

	async def save_diff_card(
		self,
		chat_id: int,
		message_id: int,
		event_json: str,
		lang: str,
		tail_seed: int,
		*,
		link_preview: bool = False,
		min_size_mode: str = DEFAULT_CARD_SIZE_MODE,
		max_rows: int = 5000,
	) -> None:
		"""Persist single-commit diff metadata in SQLite so diff toggle never expires across restarts."""
		db = self._ensure_connected()
		now = time.time()
		norm_size = (min_size_mode or DEFAULT_CARD_SIZE_MODE).strip().lower()
		await db.execute(
			"""
			INSERT OR REPLACE INTO diff_cards (chat_id, message_id, event_json, lang, tail_seed, link_preview, min_size_mode, created_at)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?)
			""",
			(chat_id, message_id, event_json, lang, tail_seed, int(link_preview), norm_size, now),
		)
		await db.execute(
			"""
			DELETE FROM diff_cards WHERE rowid IN (
				SELECT rowid FROM diff_cards ORDER BY created_at DESC LIMIT -1 OFFSET ?
			)
			""",
			(max_rows,),
		)
		await db.commit()

	async def get_diff_card(self, chat_id: int, message_id: int) -> tuple[str, str, int, bool, str] | None:
		"""Load ``(event_json, lang, tail_seed, link_preview, min_size_mode)`` for a sent message."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"SELECT event_json, lang, tail_seed, link_preview, min_size_mode FROM diff_cards WHERE chat_id = ? AND message_id = ?",
			(chat_id, message_id),
		)
		row = await cursor.fetchone()
		if row is None:
			return None
		keys = row.keys()
		size_val = str(row["min_size_mode"]) if ("min_size_mode" in keys and row["min_size_mode"]) else DEFAULT_CARD_SIZE_MODE
		return str(row["event_json"]), str(row["lang"]), int(row["tail_seed"]), bool(row["link_preview"]), size_val

	# --- Telegram Reply Threading ---

	async def record_sent_message(
		self,
		chat_id: int,
		platform: str,
		repository: str,
		context_type: str,
		context_ref: str,
		message_id: int,
		*,
		context_title: str = "",
		context_branch: str = "",
		max_rows: int = 10000,
	) -> None:
		"""Remember Telegram message_id plus context title/branch so comments can reply and render headers."""
		if not context_ref:
			return
		db = self._ensure_connected()
		now = time.time()
		await db.execute(
			"""
			INSERT INTO sent_messages (
				chat_id, platform, repository, context_type, context_ref, message_id,
				context_title, context_branch, created_at
			)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(chat_id, platform, repository, context_type, context_ref) DO UPDATE SET
				message_id = excluded.message_id,
				context_title = CASE WHEN excluded.context_title != '' THEN excluded.context_title ELSE sent_messages.context_title END,
				context_branch = CASE WHEN excluded.context_branch != '' THEN excluded.context_branch ELSE sent_messages.context_branch END,
				created_at = excluded.created_at
			""",
			(
				chat_id, platform.lower(), repository, context_type, str(context_ref), int(message_id),
				(context_title or "").strip(), (context_branch or "").strip(), now,
			),
		)
		await db.execute(
			"""
			DELETE FROM sent_messages WHERE rowid IN (
				SELECT rowid FROM sent_messages ORDER BY created_at DESC LIMIT -1 OFFSET ?
			)
			""",
			(max_rows,),
		)
		await db.commit()

	async def find_repo_context_metadata(
		self,
		platform: str,
		repository: str,
		context_type: str,
		context_ref: str,
	) -> tuple[str, str] | None:
		"""Look up stored `(context_title, context_branch)` from previously delivered commits/PRs."""
		if not context_ref:
			return None
		db = self._ensure_connected()
		cursor = await db.execute(
			"""
			SELECT context_title, context_branch FROM sent_messages
			WHERE platform = ? AND repository = ? COLLATE NOCASE
			  AND context_type = ? AND context_ref = ?
			  AND (context_title != '' OR context_branch != '')
			ORDER BY created_at DESC LIMIT 1
			""",
			(platform.lower(), repository, context_type, str(context_ref)),
		)
		row = await cursor.fetchone()
		if row is not None:
			return str(row["context_title"]), str(row["context_branch"])
		if context_type == "commit" and len(context_ref) >= 7:
			prefix = str(context_ref)[:7]
			cursor = await db.execute(
				"""
				SELECT context_title, context_branch FROM sent_messages
				WHERE platform = ? AND repository = ? COLLATE NOCASE
				  AND context_type = 'commit' AND substr(context_ref, 1, 7) = ?
				  AND (context_title != '' OR context_branch != '')
				ORDER BY created_at DESC LIMIT 1
				""",
				(platform.lower(), repository, prefix),
			)
			row = await cursor.fetchone()
			if row is not None:
				return str(row["context_title"]), str(row["context_branch"])
		return None

	async def find_reply_message_id(
		self,
		chat_id: int,
		platform: str,
		repository: str,
		context_type: str,
		context_ref: str,
	) -> int | None:
		"""Find a previously sent Telegram message_id matching (chat, repo, context) or commit SHA prefix."""
		if not context_ref:
			return None
		db = self._ensure_connected()
		cursor = await db.execute(
			"""
			SELECT message_id FROM sent_messages
			WHERE chat_id = ? AND platform = ? AND repository = ? COLLATE NOCASE
			  AND context_type = ? AND context_ref = ?
			""",
			(chat_id, platform.lower(), repository, context_type, str(context_ref)),
		)
		row = await cursor.fetchone()
		if row is not None:
			return int(row["message_id"])

		if context_type == "commit" and len(context_ref) >= 7:
			prefix = str(context_ref)[:7]
			cursor = await db.execute(
				"""
				SELECT message_id FROM sent_messages
				WHERE chat_id = ? AND platform = ? AND repository = ? COLLATE NOCASE
				  AND context_type = 'commit' AND substr(context_ref, 1, 7) = ?
				ORDER BY created_at DESC LIMIT 1
				""",
				(chat_id, platform.lower(), repository, prefix),
			)
			row = await cursor.fetchone()
			if row is not None:
				return int(row["message_id"])
		return None

	async def find_delivered_context_by_message(
		self,
		chat_id: int,
		message_id: int,
	) -> tuple[str, str, str, str] | None:
		"""Return ``(platform, repository, context_type, context_ref)`` for a sent bot message."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"""
			SELECT platform, repository, context_type, context_ref FROM sent_messages
			WHERE chat_id = ? AND message_id = ?
			ORDER BY created_at DESC LIMIT 1
			""",
			(int(chat_id), int(message_id)),
		)
		row = await cursor.fetchone()
		if row is None:
			return None
		return (
			str(row["platform"]),
			str(row["repository"]),
			str(row["context_type"]),
			str(row["context_ref"]),
		)

	# --- Persistent OpenGraph Preview Cache ---

	async def save_preview_entry(
		self,
		token: str,
		image_bytes: bytes,
		title: str,
		description: str,
		target_url: str,
		*,
		site_name: str = "",
		max_rows: int = 1024,
	) -> None:
		"""Persist link_preview PNG & OpenGraph metadata across server restarts."""
		db = self._ensure_connected()
		await db.execute(
			"""
			INSERT INTO preview_cache (token, image_png, title, description, site_name, target_url, created_at)
			VALUES (?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(token) DO UPDATE SET
				image_png = excluded.image_png,
				title = excluded.title,
				description = excluded.description,
				site_name = excluded.site_name,
				target_url = excluded.target_url,
				created_at = excluded.created_at
			""",
			(token, image_bytes, title, description, site_name, target_url, time.time()),
		)
		await db.execute(
			"""
			DELETE FROM preview_cache WHERE rowid IN (
				SELECT rowid FROM preview_cache ORDER BY created_at DESC LIMIT -1 OFFSET ?
			)
			""",
			(max_rows,),
		)
		await db.commit()

	async def update_preview_message_ref(self, token: str, chat_id: int, message_id: int) -> None:
		"""Bind delivered Telegram `(chat_id, message_id)` to a preview token for forward deletion."""
		db = self._ensure_connected()
		await db.execute(
			"UPDATE preview_cache SET chat_id = ?, message_id = ? WHERE token = ?",
			(int(chat_id), int(message_id), token),
		)
		await db.commit()

	async def get_preview_message_ref(self, token: str) -> tuple[int, int] | None:
		"""Resolve `(chat_id, message_id)` associated with a preview token if recorded."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"SELECT chat_id, message_id FROM preview_cache WHERE token = ?",
			(token,),
		)
		row = await cursor.fetchone()
		if row is None or row["chat_id"] is None or row["message_id"] is None:
			return None
		return int(row["chat_id"]), int(row["message_id"])

	async def get_preview_entry(self, token: str) -> tuple[bytes, str, str, str, str, float] | None:
		"""Load a persisted preview entry by token."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"SELECT image_png, title, description, site_name, target_url, created_at FROM preview_cache WHERE token = ?",
			(token,),
		)
		row = await cursor.fetchone()
		if row is None:
			return None
		return (
			bytes(row["image_png"]),
			str(row["title"]),
			str(row["description"]),
			str(row["site_name"]),
			str(row["target_url"]),
			float(row["created_at"]),
		)

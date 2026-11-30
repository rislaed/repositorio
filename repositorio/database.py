"""SQLite database layer for repositories, unified delivery bindings, and bot settings."""

from __future__ import annotations
from collections.abc import Sequence
from dataclasses import dataclass
import secrets
import time

import aiosqlite

from .consts import DATABASE_PATH, DEFAULT_LANGUAGE


@dataclass(slots=True)
class Repository:
	id: int
	platform: str  # "github" | "gitlab"
	full_name: str  # "owner/repo"
	webhook_id: str | None
	webhook_secret: str


@dataclass(slots=True)
class Subscription:
	id: int
	repo_id: int
	transport: str  # "telegram" | "discord"
	target: str  # Telegram chat_id string or Discord webhook URL
	label: str  # Optional human-readable label
	events: str  # "all" or JSON array like '["push","pull_request"]'
	branch_filter: str  # "*" or ordered rule list (JSON/comma)
	user_filter: str = "*"  # "*" or ordered user rule list (JSON/comma)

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
				full_name TEXT NOT NULL UNIQUE COLLATE NOCASE,
				webhook_id TEXT,
				webhook_secret TEXT NOT NULL,
				created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
				created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
				UNIQUE(repo_id, transport, target)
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
			CREATE TABLE IF NOT EXISTS settings (
				key TEXT PRIMARY KEY,
				value TEXT NOT NULL
			);
		""")

		cursor = await self._db.execute("PRAGMA table_info(subscriptions)")
		cols = {row["name"] for row in await cursor.fetchall()}
		if cols and "transport" not in cols:
			await self._db.execute("PRAGMA foreign_keys = OFF")
			await self._db.executescript("""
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
					created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
					UNIQUE(repo_id, transport, target)
				);
				INSERT INTO subscriptions (id, repo_id, transport, target, label, events, branch_filter, user_filter, created_at)
				SELECT id, repo_id, 'telegram', CAST(chat_id AS TEXT), '', events, branch_filter, '*', created_at
				FROM _subscriptions_old;
				DROP TABLE _subscriptions_old;
			""")
		elif cols and "user_filter" not in cols:
			await self._db.execute(
				"ALTER TABLE subscriptions ADD COLUMN user_filter TEXT NOT NULL DEFAULT '*'"
			)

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

	async def add_repository(self, platform: str, full_name: str, webhook_id: str | None, webhook_secret: str) -> int:
		"""Insert a new repository. Returns its row ID."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"INSERT INTO repositories (platform, full_name, webhook_id, webhook_secret) VALUES (?, ?, ?, ?)",
			(platform, full_name, webhook_id, webhook_secret),
		)
		await db.commit()
		return cursor.lastrowid

	async def remove_repository(self, full_name: str) -> Repository | None:
		"""Delete a repository by full_name. Returns the deleted record or None."""
		db = self._ensure_connected()
		row = await self._get_repo_row(full_name)
		if row is None:
			return None
		repo = self._row_to_repo(row)
		await db.execute("DELETE FROM repositories WHERE id = ?", (repo.id,))
		await db.commit()
		return repo

	async def get_repository(self, full_name: str) -> Repository | None:
		"""Look up a repository by its full_name (case-insensitive)."""
		row = await self._get_repo_row(full_name)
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
			(platform, full_name),
		)
		row = await cursor.fetchone()
		return self._row_to_repo(row) if row else None

	async def list_repositories(self) -> list[Repository]:
		"""Return all tracked repositories, ordered by creation time."""
		db = self._ensure_connected()
		cursor = await db.execute("SELECT * FROM repositories ORDER BY created_at")
		rows = await cursor.fetchall()
		return [self._row_to_repo(r) for r in rows]

	async def _get_repo_row(self, full_name: str):
		db = self._ensure_connected()
		cursor = await db.execute(
			"SELECT * FROM repositories WHERE full_name = ? COLLATE NOCASE",
			(full_name,),
		)
		return await cursor.fetchone()

	@staticmethod
	def _row_to_repo(row) -> Repository:
		return Repository(
			id=row["id"], platform=row["platform"], full_name=row["full_name"],
			webhook_id=row["webhook_id"], webhook_secret=row["webhook_secret"],
		)

	# --- Unified Delivery Subscriptions (Telegram / Discord / ...) ---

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
	) -> int:
		"""Create or update a delivery binding for (repo, transport, target). Returns its row ID."""
		db = self._ensure_connected()
		target_str = str(target)
		await db.execute(
			"""
			INSERT INTO subscriptions (repo_id, transport, target, label, events, branch_filter, user_filter)
			VALUES (?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(repo_id, transport, target) DO UPDATE SET
				events = excluded.events,
				branch_filter = excluded.branch_filter,
				user_filter = excluded.user_filter,
				label = CASE WHEN excluded.label != '' THEN excluded.label ELSE subscriptions.label END
			""",
			(repo_id, transport, target_str, label, events, branch_filter, user_filter),
		)
		await db.commit()
		cursor = await db.execute(
			"SELECT id FROM subscriptions WHERE repo_id = ? AND transport = ? AND target = ?",
			(repo_id, transport, target_str),
		)
		row = await cursor.fetchone()
		return int(row["id"])

	async def remove_subscription(
		self,
		repo_id: int,
		target: int | str,
		*,
		transport: str = "telegram",
	) -> bool:
		"""Remove a binding by (repo_id, transport, target). Returns True if deleted."""
		db = self._ensure_connected()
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
			"""SELECT r.*, s.id as sub_id, s.repo_id, s.transport, s.target, s.label, s.events, s.branch_filter, s.user_filter
			   FROM subscriptions s JOIN repositories r ON s.repo_id = r.id
			   WHERE s.id = ?""",
			(sub_id,),
		)
		row = await cursor.fetchone()
		return self._unpack_joined_row(row) if row else None

	async def get_subscriptions_for_repo(self, full_name: str) -> list[Subscription]:
		"""Return all delivery bindings across all transports for a repository."""
		db = self._ensure_connected()
		cursor = await db.execute(
			"""SELECT s.* FROM subscriptions s
			   JOIN repositories r ON s.repo_id = r.id
			   WHERE r.full_name = ? COLLATE NOCASE
			   ORDER BY s.id""",
			(full_name,),
		)
		rows = await cursor.fetchall()
		return [self._row_to_sub(r) for r in rows]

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
			"""SELECT r.*, s.id as sub_id, s.repo_id, s.transport, s.target, s.label, s.events, s.branch_filter, s.user_filter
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
			"""SELECT r.*, s.id as sub_id, s.repo_id, s.transport, s.target, s.label, s.events, s.branch_filter, s.user_filter
			   FROM subscriptions s JOIN repositories r ON s.repo_id = r.id
			   ORDER BY r.id, s.id"""
		)
		rows = await cursor.fetchall()
		return [self._unpack_joined_row(r) for r in rows]

	@staticmethod
	def _unpack_joined_row(r) -> tuple[Repository, Subscription]:
		return (
			Repository(
				id=r["id"], platform=r["platform"], full_name=r["full_name"],
				webhook_id=r["webhook_id"], webhook_secret=r["webhook_secret"],
			),
			Subscription(
				id=r["sub_id"], repo_id=r["repo_id"], transport=r["transport"],
				target=r["target"], label=r["label"], events=r["events"],
				branch_filter=r["branch_filter"], user_filter=r["user_filter"],
			),
		)

	@staticmethod
	def _row_to_sub(row) -> Subscription:
		return Subscription(
			id=row["id"], repo_id=row["repo_id"], transport=row["transport"],
			target=row["target"], label=row["label"], events=row["events"],
			branch_filter=row["branch_filter"], user_filter=row["user_filter"],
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
			f"""SELECT r.*, s.id as sub_id, s.repo_id, s.transport, s.target, s.label, s.events, s.branch_filter, s.user_filter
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

	async def get_language(self) -> str:
		"""Return the active bot & card language code."""
		return await self.get_setting("language", DEFAULT_LANGUAGE) or DEFAULT_LANGUAGE

	async def set_language(self, lang: str) -> None:
		"""Set the active bot & card language code."""
		await self.set_setting("language", lang.lower())

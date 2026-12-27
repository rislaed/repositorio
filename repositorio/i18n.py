"""TOML-based localization loader and pluralization helpers."""

from __future__ import annotations
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .consts import DEFAULT_LANGUAGE, LOCALES_DIR


@dataclass(frozen=True, slots=True)
class LocaleInfo:
	code: str
	label: str


_cache: dict[str, dict] | None = None
_extra_locale_dirs: list[Path] = []


def _deep_merge(base: dict, overlay: dict) -> dict:
	merged = dict(base)
	for key, val in overlay.items():
		if isinstance(val, dict) and isinstance(merged.get(key), dict):
			merged[key] = _deep_merge(merged[key], val)
		else:
			merged[key] = val
	return merged


def _load_dir_into(target: dict[str, dict], directory: Path) -> None:
	if not directory.exists():
		return
	for path in sorted(directory.glob("*.toml")):
		with path.open("rb") as f:
			data = tomllib.load(f)
		code = str((data.get("meta") or {}).get("code") or path.stem).lower()
		target[code] = _deep_merge(target[code], data) if code in target else data


def register_locale_dir(locales_dir: Path) -> None:
	"""Register an additional directory of `*.toml` locale overlays (idempotent)."""
	resolved = Path(locales_dir).resolve()
	if resolved not in _extra_locale_dirs:
		_extra_locale_dirs.append(resolved)
		global _cache
		_cache = None


def reload_locales(locales_dir: Path = LOCALES_DIR) -> dict[str, dict]:
	"""Load all *.toml locale files from *locales_dir* plus registered extension overlays."""
	global _cache
	loaded: dict[str, dict] = {}
	_load_dir_into(loaded, locales_dir)
	for extra_dir in _extra_locale_dirs:
		_load_dir_into(loaded, extra_dir)
	_cache = loaded
	return loaded


def _get_locales() -> dict[str, dict]:
	if _cache is None:
		return reload_locales()
	return _cache


def available_locales() -> list[LocaleInfo]:
	"""Return metadata for all available languages, ordered with default first."""
	locales = _get_locales()
	items: list[LocaleInfo] = []
	for code, data in locales.items():
		label = (data.get("meta") or {}).get("label") or code
		items.append(LocaleInfo(code=code, label=str(label)))
	items.sort(key=lambda item: (0 if item.code == DEFAULT_LANGUAGE else 1, item.code))
	return items


def is_valid_language(lang: str) -> bool:
	return lang.lower() in _get_locales()


def resolve_telegram_language(
	source: object | None = None,
	*,
	fallback: str = DEFAULT_LANGUAGE,
) -> str:
	"""Resolve UI language from Telegram `from_user.language_code` with safe locale fallback."""
	locales = _get_locales()
	fb = (fallback or DEFAULT_LANGUAGE).strip().lower()
	resolved_fallback = fb if fb in locales else DEFAULT_LANGUAGE

	if isinstance(source, str):
		raw = source
	else:
		user = getattr(source, "from_user", None)
		if user is None:
			user = source
		raw = getattr(user, "language_code", None) if user is not None else None

	if not isinstance(raw, str) or not raw.strip():
		return resolved_fallback

	norm = raw.strip().lower().replace("_", "-")
	if norm in locales:
		return norm
	base = norm.split("-", 1)[0]
	if base in locales:
		return base
	return resolved_fallback


def _lookup(table: dict, dotted_key: str) -> str | None:
	cur: object = table
	for part in dotted_key.split("."):
		if not isinstance(cur, dict) or part not in cur:
			return None
		cur = cur[part]
	return str(cur) if isinstance(cur, (str, int, float)) else None


def _slavic_plural_form(count: int) -> str:
	n = abs(count)
	if n % 10 == 1 and n % 100 != 11:
		return "one"
	if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
		return "few"
	return "many"


class Translator:
	"""Translator bound to a specific locale with fallback to DEFAULT_LANGUAGE."""

	def __init__(self, lang: str = DEFAULT_LANGUAGE):
		locales = _get_locales()
		normalized = lang.lower()
		self.lang = normalized if normalized in locales else DEFAULT_LANGUAGE
		self._primary = locales.get(self.lang, {})
		self._fallback = locales.get(DEFAULT_LANGUAGE, {})

	@property
	def label(self) -> str:
		meta = self._primary.get("meta") or {}
		return str(meta.get("label") or self.lang)

	def t(self, key: str, **kwargs) -> str:
		"""Resolve a dotted key and format placeholders."""
		raw = _lookup(self._primary, key)
		if raw is None:
			raw = _lookup(self._fallback, key)
		if raw is None:
			return key
		return raw.format(**kwargs) if kwargs else raw

	def plural(self, noun_key: str, count: int) -> str:
		"""Return localized ``'{count} {form}'`` using Slavic or English plural rules."""
		if self.lang in ("ru", "uk", "be"):
			form = _slavic_plural_form(count)
		else:
			form = "one" if abs(count) == 1 else "many"

		word = _lookup(self._primary, f"cards.plurals.{noun_key}.{form}")
		if word is None:
			word = _lookup(self._primary, f"cards.plurals.{noun_key}.many")
		if word is None:
			word = _lookup(self._fallback, f"cards.plurals.{noun_key}.{form}")
		if word is None:
			word = _lookup(self._fallback, f"cards.plurals.{noun_key}.many") or noun_key
		return f"{count} {word}"

	def format_duration(self, seconds: int) -> str:
		"""Format duration in seconds using localized unit suffixes."""
		if seconds < 60:
			return self.t("cards.duration.s", n=seconds)
		minutes, secs = divmod(seconds, 60)
		if minutes < 60:
			m_part = self.t("cards.duration.m", n=minutes)
			return f"{m_part} {self.t('cards.duration.s', n=secs)}" if secs else m_part
		hours, mins = divmod(minutes, 60)
		h_part = self.t("cards.duration.h", n=hours)
		return f"{h_part} {self.t('cards.duration.m', n=mins)}" if mins else h_part


def get_translator(lang: str | None = None) -> Translator:
	return Translator(lang or DEFAULT_LANGUAGE)


def get_user_translator(
	source: object | None = None,
	*,
	fallback: str = DEFAULT_LANGUAGE,
) -> Translator:
	"""Return a `Translator` matching a Telegram user's client `language_code`."""
	return Translator(resolve_telegram_language(source, fallback=fallback))

"""Text manipulation helpers."""

import html
import re

_TG_HTML_TAG_RE = re.compile(
	r"</?(?:b|strong|i|em|u|ins|s|strike|del|span|tg-spoiler|a|code|pre|blockquote|tg-emoji)\b[^>]*>",
	re.IGNORECASE,
)


def strip_telegram_html(text: str) -> str:
	"""Strip Telegram HTML formatting tags and unescape entities for plain-text alerts/toasts."""
	return html.unescape(_TG_HTML_TAG_RE.sub("", text or ""))


def first_line(text: str) -> str:
	"""Return the first line of text, stripped."""
	return text.split("\n", 1)[0].strip()


def split_commit_message(raw_message: str, explicit_title: str = "") -> tuple[str, str]:
	"""Split a Git commit message into ``(title_line, description_body)``."""
	normalized = (raw_message or "").replace("\r\n", "\n").strip()
	if not normalized:
		return explicit_title.strip(), ""
	lines = normalized.split("\n", 1)
	first = lines[0].strip()
	rest = lines[1].strip() if len(lines) > 1 else ""
	title = explicit_title.strip() or first
	return title, rest


def truncate(text: str, max_length: int, suffix: str = "…") -> str:
	"""Truncate text to max_length, appending suffix if truncated."""
	if len(text) <= max_length:
		return text
	return text[:max_length - len(suffix)].rstrip() + suffix


def format_duration(seconds: int) -> str:
	"""Format seconds into human-readable duration (e.g. '2m 34s')."""
	if seconds < 60:
		return f"{seconds}s"
	minutes, secs = divmod(seconds, 60)
	if minutes < 60:
		return f"{minutes}m {secs}s" if secs else f"{minutes}m"
	hours, mins = divmod(minutes, 60)
	return f"{hours}h {mins}m" if mins else f"{hours}h"


def pluralize(count: int, singular: str, plural: str | None = None) -> str:
	"""Simple English pluralization."""
	if plural is None:
		plural = singular + "s"
	return f"{count} {singular}" if count == 1 else f"{count} {plural}"

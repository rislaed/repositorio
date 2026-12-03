"""Ordered rule evaluation for branch and user filters (whitelist, regex, and `!` blacklist)."""

from __future__ import annotations
import json
import re

_SLASH_REGEX_RE = re.compile(r"^/(.*)/([imsx]*)$", re.DOTALL)
_REGEX_HINT_RE = re.compile(r"(?:\.\*|\.\+|[\^$\\+\(\)\{\}\|])")


def split_rule_tokens(text: str, *, split_spaces: bool = False) -> list[str]:
	"""Split comma-, newline-, (and optionally whitespace-)separated rules cleanly."""
	normalized = re.sub(r"!\s+", "!", text) if split_spaces else text
	tokens: list[str] = []
	buf: list[str] = []
	in_slash = False
	brace_depth = 0
	bracket_depth = 0
	escaped = False

	for ch in normalized:
		if escaped:
			buf.append(ch)
			escaped = False
			continue
		if ch == "\\":
			buf.append(ch)
			escaped = True
			continue
		if ch == "/" and brace_depth == 0 and bracket_depth == 0:
			curr = "".join(buf).lstrip("!")
			if not curr or in_slash:
				in_slash = not in_slash
			buf.append(ch)
			continue
		if not in_slash:
			if ch == "{":
				brace_depth += 1
			elif ch == "}" and brace_depth > 0:
				brace_depth -= 1
			elif ch == "[":
				bracket_depth += 1
			elif ch == "]" and bracket_depth > 0:
				bracket_depth -= 1

		is_sep = ch == "\n" or (
			(ch == "," or (split_spaces and ch in (" ", "\t")))
			and not in_slash
			and brace_depth == 0
			and bracket_depth == 0
		)
		if is_sep:
			item = "".join(buf).strip()
			if item:
				tokens.append(item)
			buf.clear()
		else:
			buf.append(ch)

	tail = "".join(buf).strip()
	if tail:
		tokens.append(tail)
	return tokens


def parse_filter_rules(raw: str) -> list[str]:
	"""Parse stored filter text (`*`, JSON array, or rule string) into ordered rules.

	An empty list represents default allow-all (`"*"` default or `"[]"`).
	"""
	cleaned = (raw or "").strip()
	if not cleaned or cleaned == "*" or cleaned == "[]":
		return []
	if cleaned.startswith("["):
		try:
			data = json.loads(cleaned)
			if isinstance(data, list):
				return [str(item).strip() for item in data if str(item).strip()]
		except (json.JSONDecodeError, TypeError):
			pass
	return split_rule_tokens(cleaned)


def serialize_filter_rules(rules: list[str]) -> str:
	"""Serialize ordered filter rules for SQLite storage (`*` when empty)."""
	cleaned = [r.strip() for r in rules if r and r.strip()]
	if not cleaned:
		return "*"
	return json.dumps(cleaned)


def _compile_regex(expr: str, *, case_insensitive: bool = False) -> re.Pattern[str] | None:
	if expr.startswith("re:"):
		flags = re.IGNORECASE if case_insensitive else 0
		return re.compile(expr[3:], flags)

	slash_match = _SLASH_REGEX_RE.match(expr)
	if slash_match:
		pattern, flags_str = slash_match.group(1), slash_match.group(2)
		flags = re.IGNORECASE if case_insensitive else 0
		if "i" in flags_str:
			flags |= re.IGNORECASE
		if "m" in flags_str:
			flags |= re.MULTILINE
		if "s" in flags_str:
			flags |= re.DOTALL
		return re.compile(pattern, flags)

	if _REGEX_HINT_RE.search(expr):
		flags = re.IGNORECASE if case_insensitive else 0
		return re.compile(expr, flags)

	return None


def _glob_to_regex(pattern: str, *, case_insensitive: bool = False) -> re.Pattern[str]:
	parts: list[str] = ["^"]
	i = 0
	n = len(pattern)
	while i < n:
		if pattern[i : i + 3] == "**/":
			parts.append("(?:.*/)?")
			i += 3
		elif pattern[i : i + 2] == "**":
			parts.append(".*")
			i += 2
		elif pattern[i] == "*":
			parts.append(".*")
			i += 1
		elif pattern[i] == "?":
			parts.append(".")
			i += 1
		else:
			parts.append(re.escape(pattern[i]))
			i += 1
	parts.append("$")
	flags = re.IGNORECASE if case_insensitive else 0
	return re.compile("".join(parts), flags)


def validate_filter_rule(rule: str) -> str | None:
	"""Validate a single rule; returns an error message or None if valid."""
	stripped = (rule or "").strip()
	if not stripped:
		return "Empty rule"
	body = stripped[1:].strip() if stripped.startswith("!") else stripped
	if not body:
		return "Rule after '!' cannot be empty"
	try:
		_compile_regex(body)
	except re.error as exc:
		return str(exc)
	return None


def match_rule(pattern: str, value: str, *, case_insensitive: bool = False) -> bool:
	"""Match a single positive rule expression (wildcard, exact, or regex) against *value*."""
	expr = pattern.strip()
	if not expr:
		return False
	if expr == "*":
		return True

	try:
		compiled = _compile_regex(expr, case_insensitive=case_insensitive)
	except re.error:
		return False

	if compiled is not None:
		return compiled.search(value) is not None

	return _glob_to_regex(expr, case_insensitive=case_insensitive).match(value) is not None


def evaluate_filter_rules(
	raw_filter: str,
	value: str,
	*,
	case_insensitive: bool = False,
	strip_at: bool = False,
) -> bool:
	"""Evaluate ordered rules against *value*.

	- Empty rules (default `*`): returns True (all allowed).
	- Non-empty rules: starts in whitelist mode (`allowed = False`); positive rules allow,
	  and `!` prefixed rules blacklist matching targets sequentially.
	"""
	rules = parse_filter_rules(raw_filter)
	if not rules:
		return True
	if not value:
		return True

	candidate = value.lstrip("@") if strip_at else value
	allowed = False
	for rule in rules:
		negated = rule.startswith("!")
		expr = rule[1:].strip() if negated else rule.strip()
		if strip_at:
			expr = expr.lstrip("@")
		if not expr:
			continue
		if match_rule(expr, candidate, case_insensitive=case_insensitive):
			allowed = not negated
	return allowed


def evaluate_path_filters(raw_filter: str, paths: list[str] | tuple[str, ...]) -> bool:
	"""Evaluate file path rules (`src/**`, `!docs/**`, `!*.lock`) across changed files.

	- Empty rule set (`*`): returns True.
	- Event with no file paths (e.g. releases, comments, CI): returns True.
	- Push/file events: returns True if AT LEAST ONE changed path passes the ordered rules.
	"""
	rules = parse_filter_rules(raw_filter)
	if not rules or not paths:
		return True
	return any(evaluate_filter_rules(raw_filter, p, case_insensitive=False) for p in paths)

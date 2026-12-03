"""Visual theme constants for card rendering (pure black background + Zorix tail)."""


# ---------------------------------------------------------------------------
# Card layout (4:1 minimum aspect ratio, enlarged scale for instant readability)
# ---------------------------------------------------------------------------
CARD_WIDTH = 520
MIN_CARD_HEIGHT = CARD_WIDTH // 4  # 130px -> 4:1 minimum
CARD_PADDING = 22
CARD_BORDER_RADIUS = 0
ACCENT_BAR_WIDTH = 6

# ---------------------------------------------------------------------------
# Avatar
# ---------------------------------------------------------------------------
AVATAR_RENDER_SIZE = 44
AVATAR_RENDER_RADIUS = AVATAR_RENDER_SIZE // 2

# ---------------------------------------------------------------------------
# Branch pill
# ---------------------------------------------------------------------------
PILL_PADDING_H = 10
PILL_PADDING_V = 5
PILL_BORDER_RADIUS = 6
PILL_FONT_SIZE = 14

# ---------------------------------------------------------------------------
# Fonts (no italics)
# ---------------------------------------------------------------------------
FONT_FAMILY = "Inter"
FONT_FAMILY_MONO = "JetBrains Mono"

FONT_SIZE_HEADER = 16
FONT_SIZE_TITLE = 20
FONT_SIZE_BODY = 17
FONT_SIZE_SMALL = 15
FONT_SIZE_STAT = 14

# ---------------------------------------------------------------------------
# Spacing
# ---------------------------------------------------------------------------
LINE_HEIGHT_BODY = 24
LINE_HEIGHT_TITLE = 27
SECTION_GAP = 14
ELEMENT_GAP = 10
FOOTER_META_GAP = 8
COMMIT_ROW_GAP = 12
HEADER_HEIGHT = 32

# ---------------------------------------------------------------------------
# Color helpers
# ---------------------------------------------------------------------------

def hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
	"""Convert #RRGGBB to (r, g, b) floats in 0.0–1.0 range."""
	h = hex_color.lstrip("#")
	return (
		int(h[0:2], 16) / 255.0,
		int(h[2:4], 16) / 255.0,
		int(h[4:6], 16) / 255.0,
	)


def hex_to_rgba(hex_color: str) -> tuple[float, float, float, float]:
	"""Convert #RRGGBB or #RRGGBBAA to (r, g, b, a) floats."""
	h = hex_color.lstrip("#")
	r = int(h[0:2], 16) / 255.0
	g = int(h[2:4], 16) / 255.0
	b = int(h[4:6], 16) / 255.0
	a = int(h[6:8], 16) / 255.0 if len(h) == 8 else 1.0
	return (r, g, b, a)


# ---------------------------------------------------------------------------
# Background & card
# ---------------------------------------------------------------------------
BACKGROUND = hex_to_rgb("#000000")
CARD_BG = hex_to_rgb("#000000")
CARD_BORDER = hex_to_rgb("#262b33")

# ---------------------------------------------------------------------------
# Text & Markdown
# ---------------------------------------------------------------------------
TEXT_PRIMARY = hex_to_rgb("#ffffff")
TEXT_SECONDARY = hex_to_rgb("#c6ced8")
TEXT_MUTED = hex_to_rgb("#b0b8c4")
TEXT_SHADOW = hex_to_rgba("#000000d9")
TEXT_LINK = hex_to_rgb("#79c0ff")
CODE_INLINE_BG = hex_to_rgba("#21262de0")
CODE_INLINE_BORDER = hex_to_rgba("#484f5899")
CODE_INLINE_TEXT = hex_to_rgb("#f0f6fc")

# ---------------------------------------------------------------------------
# Accent colors by event type
# ---------------------------------------------------------------------------
ACCENT_COMMIT = hex_to_rgb("#3fb950")
ACCENT_PR_OPEN = hex_to_rgb("#58a6ff")
ACCENT_PR_MERGED = hex_to_rgb("#a371f7")
ACCENT_PR_CLOSED = hex_to_rgb("#f85149")
ACCENT_PR_DRAFT = hex_to_rgb("#8b949e")
ACCENT_COMMENT = hex_to_rgb("#8b949e")
ACCENT_RELEASE = hex_to_rgb("#d29922")
ACCENT_PRERELEASE = hex_to_rgb("#b08800")
ACCENT_FORCE_PUSH = hex_to_rgb("#f0883e")

# ---------------------------------------------------------------------------
# CI status
# ---------------------------------------------------------------------------
ACCENT_CI_SUCCESS = hex_to_rgb("#3fb950")
ACCENT_CI_FAILURE = hex_to_rgb("#f85149")
ACCENT_CI_PENDING = hex_to_rgb("#d29922")
ACCENT_CI_CANCELED = hex_to_rgb("#8b949e")

# ---------------------------------------------------------------------------
# Code stats
# ---------------------------------------------------------------------------
COLOR_ADDITIONS = hex_to_rgb("#56d364")
COLOR_DELETIONS = hex_to_rgb("#ff7b72")

# ---------------------------------------------------------------------------
# Branch pill & badge colors (matching dark card palette)
# ---------------------------------------------------------------------------
BRANCH_PILL_BG = hex_to_rgba("#0d0f12e0")
BRANCH_PILL_BORDER = hex_to_rgba("#ffffff38")
BRANCH_PILL_TEXT = hex_to_rgb("#e6edf3")
BRANCH_ARROW_COLOR = hex_to_rgb("#9aa4b2")

BRANCH_ICON_ARCHIVE = hex_to_rgb("#9ea7b3")
BRANCH_ICON_WIP = hex_to_rgb("#d29922")
BRANCH_ICON_FEATURE = hex_to_rgb("#56d364")
BRANCH_ICON_BUG = hex_to_rgb("#ff7b72")
BRANCH_ICON_DEFAULT = hex_to_rgb("#9aa4b2")

PR_BADGE_BG = hex_to_rgba("#16191fe0")
PR_BADGE_BORDER = hex_to_rgba("#ffffff2e")
PR_BADGE_TEXT = hex_to_rgb("#d0d7de")

REPLY_BAR_COLOR = hex_to_rgb("#6e7681")

# ---------------------------------------------------------------------------
# Mergeable indicator colors
# ---------------------------------------------------------------------------
COLOR_MERGEABLE = hex_to_rgb("#3fb950")
COLOR_CONFLICT = hex_to_rgb("#f85149")
COLOR_PENDING = hex_to_rgb("#d29922")

# ---------------------------------------------------------------------------
# GitHub-style compact diff preview colors
# ---------------------------------------------------------------------------
DIFF_BG = hex_to_rgb("#0d1117")
DIFF_HEADER_BG = hex_to_rgb("#161b22")
DIFF_HUNK_BG = hex_to_rgb("#121d2f")
DIFF_HUNK_GUTTER_BG = hex_to_rgb("#1b2b44")
DIFF_BORDER = hex_to_rgba("#30363de6")
DIFF_ADD_BG = hex_to_rgba("#2ea0432b")
DIFF_ADD_GUTTER = hex_to_rgba("#2ea0434a")
DIFF_DEL_BG = hex_to_rgba("#f851492b")
DIFF_DEL_GUTTER = hex_to_rgba("#f851494a")
DIFF_LINENO_COLOR = hex_to_rgb("#6e7681")
DIFF_HUNK_TEXT = hex_to_rgb("#8b949e")
DIFF_CODE_COLOR = hex_to_rgb("#e6edf3")
DIFF_CODE_CONTEXT = hex_to_rgb("#b0b8c4")
DIFF_SQUARE_NEUTRAL = hex_to_rgb("#30363d")

# ---------------------------------------------------------------------------
# Arrow / merge / close visuals
# ---------------------------------------------------------------------------
ARROW_THICKNESS = 2.0
CROSS_SIZE = 10

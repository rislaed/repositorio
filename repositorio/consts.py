from os import getenv, pathsep
from pathlib import Path

DEBUGGING_ENABLED = True

GITHUB_BOT_TOKEN = getenv("REPOSITORIO_GITHUB_TOKEN")
GITLAB_BOT_TOKEN = getenv("REPOSITORIO_GITLAB_TOKEN")
GITLAB_URL = getenv("REPOSITORIO_GITLAB_URL", "https://gitlab.com").strip().rstrip("/") or "https://gitlab.com"
TELEGRAM_BOT_TOKEN = getenv("REPOSITORIO_TELEGRAM_TOKEN")
TELEGRAM_PROXY = getenv("REPOSITORIO_TELEGRAM_PROXY", "").strip()
DISCORD_PROXY = getenv("REPOSITORIO_DISCORD_PROXY", "").strip()

GITHUB_WEBHOOK_SECRET = getenv("REPOSITORIO_GITHUB_WEBHOOK_SECRET", "")
GITLAB_WEBHOOK_SECRET = getenv("REPOSITORIO_GITLAB_WEBHOOK_SECRET", "")

WEBHOOK_BASE_URL = getenv("REPOSITORIO_WEBHOOK_URL", "https://repositorio.inner-core.org").strip().rstrip("/") or "https://repositorio.inner-core.org"
WEBHOOK_SERVER_HOST = "0.0.0.0"
WEBHOOK_SERVER_PORT = 8420

OWNER_IDS: list[int] = [
	2085149796,  # @rislaed
]

DATABASE_PATH = getenv("REPOSITORIO_DB_PATH", "repositorio.db")

PACKAGE_DIR = Path(__file__).resolve().parent
ASSETS_DIR = PACKAGE_DIR / "assets"
FONTS_DIR = ASSETS_DIR / "fonts"
ICONS_DIR = ASSETS_DIR / "icons"
LOCALES_DIR = PACKAGE_DIR / "locales"
TAIL_ASSET_PATH = ASSETS_DIR / "zorix_tail.png"

DEFAULT_LANGUAGE = getenv("REPOSITORIO_LANGUAGE", "en")

CARD_SIZE_MODES: tuple[str, ...] = ("auto", "4:1", "3:1", "tail", "2:1", "16:9")
DEFAULT_CARD_SIZE_MODE = "auto"

AVATAR_CACHE_TTL = 86400  # 24 hours
AVATAR_CACHE_MAX_SIZE = 512
AVATAR_DOWNLOAD_SIZE = 64  # px

DELIVERY_DEDUP_TTL = 600  # 10 minutes
DELIVERY_DEDUP_MAX_SIZE = 2048

def _int_env(name: str, default: int = 0) -> int:
	try:
		return max(0, int(getenv(name, str(default)).strip() or str(default)))
	except ValueError:
		return default


PREVIEW_CACHE_TTL = 86400  # 24 hours
PREVIEW_CACHE_MAX_SIZE = 512
PREVIEW_MAX_KB = _int_env("REPOSITORIO_PREVIEW_MAX_KB", 0)
PREVIEW_FORMAT = getenv("REPOSITORIO_PREVIEW_FORMAT", "auto").strip().lower() or "auto"

MAX_COMMITS_DISPLAYED = 10
MAX_COMMITS_HEAD = 3
MAX_COMMITS_TAIL = 7
MAX_TITLE_LINES = 2
MAX_COMMIT_DESC_LINES = 10
MAX_COMMENT_LINES = 10
MAX_REPLY_LINES = 2

DIFF_TOGGLE_DURATION_SECONDS = 30.0
DIFF_STATE_MAX_SIZE = 512

MERGEABILITY_RETRY_DELAYS: tuple[int, ...] = (3, 5, 10, 15, 30)

EXTENSION_MANIFEST_NAME = "repositorio_extension.toml"
REPO_ROOT = PACKAGE_DIR.parent


def _parse_extension_roots(raw: str | None) -> tuple[Path, ...]:
	if raw is None:
		return (REPO_ROOT.parent,)
	stripped = raw.strip()
	if not stripped:
		return ()
	roots: list[Path] = []
	for item in stripped.split(pathsep):
		entry = item.strip()
		if not entry:
			continue
		path = Path(entry)
		if not path.is_absolute():
			path = (REPO_ROOT / path).resolve()
		else:
			path = path.resolve()
		if path not in roots:
			roots.append(path)
	return tuple(roots)


EXTENSION_ROOTS: tuple[Path, ...] = _parse_extension_roots(getenv("REPOSITORIO_EXTENSION_ROOTS"))
EXTENSIONS_DISABLED: frozenset[str] = frozenset(
	item.strip().lower()
	for item in getenv("REPOSITORIO_EXTENSIONS_DISABLED", "").split(",")
	if item.strip()
)
EXTENSION_DATA_DIR = Path(
	getenv("REPOSITORIO_EXTENSIONS_DATA_DIR", "").strip()
	or str(Path(DATABASE_PATH).resolve().parent / "extensions_data")
)

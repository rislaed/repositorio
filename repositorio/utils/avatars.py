"""Async avatar downloading and caching with PIL→Cairo conversion."""

from __future__ import annotations
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import io
import time
from urllib.parse import urlsplit

import aiohttp
import cairo
from PIL import Image

from ..consts import AVATAR_CACHE_MAX_SIZE, AVATAR_CACHE_TTL, AVATAR_DOWNLOAD_SIZE, GITLAB_BOT_TOKEN


@dataclass(slots=True)
class _AvatarEntry:
	surface: cairo.ImageSurface
	url: str
	cached_at: float


def gravatar_avatar_url(email: str) -> str:
	"""Build a Gravatar URL that returns HTTP 404 when no custom Gravatar exists."""
	normalized = (email or "").strip().lower()
	if not normalized or "@" not in normalized:
		return ""
	digest = hashlib.md5(normalized.encode("utf-8")).hexdigest()
	return f"https://www.gravatar.com/avatar/{digest}?s={AVATAR_DOWNLOAD_SIZE}&d=404"


def _apply_size_param(url: str) -> str:
	if "avatars.githubusercontent.com" in url and "s=" not in url and "size=" not in url:
		sep = "&" if "?" in url else "?"
		return f"{url}{sep}s={AVATAR_DOWNLOAD_SIZE}"
	if "gravatar.com/avatar" in url and "s=" not in url and "size=" not in url:
		sep = "&" if "?" in url else "?"
		return f"{url}{sep}s={AVATAR_DOWNLOAD_SIZE}"
	if "/uploads/-/system/" in url and "width=" not in url:
		sep = "&" if "?" in url else "?"
		return f"{url}{sep}width={AVATAR_DOWNLOAD_SIZE}"
	return url


class AvatarCache:
	"""Downloads, converts, and caches user avatars as Cairo surfaces."""

	def __init__(self, max_size: int = AVATAR_CACHE_MAX_SIZE):
		self._max_size = max_size
		self._cache: OrderedDict[str, _AvatarEntry] = OrderedDict()
		self._session: aiohttp.ClientSession | None = None

	async def _get_session(self) -> aiohttp.ClientSession:
		if self._session is None or self._session.closed:
			self._session = aiohttp.ClientSession()
		return self._session

	async def get(
		self,
		username: str,
		avatar_url: str,
		*,
		platform: str = "",
		fallback_url: str = "",
	) -> cairo.ImageSurface | None:
		"""Get a Cairo surface for the user's avatar, falling back to Gravatar if provided."""
		now = time.monotonic()
		cache_key = f"{platform}:{username}" if platform else username
		requested_url = avatar_url or fallback_url

		entry = self._cache.get(cache_key)
		if entry is not None:
			same_or_fallback_url = not requested_url or entry.url in (avatar_url, fallback_url)
			if same_or_fallback_url and now - entry.cached_at < AVATAR_CACHE_TTL:
				self._cache.move_to_end(cache_key)
				return entry.surface

		resolved_url = ""
		surface = None
		for candidate in (avatar_url, fallback_url):
			if candidate and candidate != resolved_url:
				surface = await self._download(candidate)
				if surface is not None:
					resolved_url = candidate
					break

		if surface is not None:
			while len(self._cache) >= self._max_size:
				self._cache.popitem(last=False)
			self._cache[cache_key] = _AvatarEntry(surface=surface, url=resolved_url, cached_at=now)
			return surface

		if entry is not None and now - entry.cached_at < AVATAR_CACHE_TTL:
			return entry.surface
		return None

	async def _download(self, url: str) -> cairo.ImageSurface | None:
		"""Download avatar and convert to Cairo surface."""
		if not url:
			return None
		try:
			sized_url = _apply_size_param(url)
			session = await self._get_session()
			headers = {"User-Agent": "Repositorio-Bot/1.0"}
			async with session.get(sized_url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as resp:
				if resp.status in (401, 403) and GITLAB_BOT_TOKEN and "gitlab" in urlsplit(sized_url).netloc:
					auth_headers = {**headers, "PRIVATE-TOKEN": GITLAB_BOT_TOKEN}
					async with session.get(
						sized_url, headers=auth_headers, timeout=aiohttp.ClientTimeout(total=10),
					) as auth_resp:
						if auth_resp.status != 200:
							return None
						data = await auth_resp.read()
				elif resp.status != 200:
					return None
				else:
					data = await resp.read()

			return self._pil_to_cairo(data)
		except Exception:
			return None

	@staticmethod
	def _pil_to_cairo(image_data: bytes) -> cairo.ImageSurface:
		"""Convert image bytes (JPEG/PNG/etc.) to a premultiplied Cairo ARGB32 ImageSurface."""
		with Image.open(io.BytesIO(image_data)) as img:
			# Convert to RGBa (premultiplied alpha) so transparent edges blend cleanly in Cairo ARGB32
			premul = img.convert("RGBA").convert("RGBa")
			r, g, b, a = premul.split()
			bgra = Image.merge("RGBA", (b, g, r, a))
			width, height = bgra.size
			raw = bytearray(bgra.tobytes("raw", "RGBA"))

		surface = cairo.ImageSurface.create_for_data(
			raw, cairo.FORMAT_ARGB32, width, height, width * 4,
		)
		return surface

	async def close(self):
		"""Close the HTTP session."""
		if self._session and not self._session.closed:
			await self._session.close()

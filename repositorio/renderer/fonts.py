"""Cross-platform loader for project-bundled TTF/OTF fonts (no system font install needed)."""

from __future__ import annotations
import ctypes
import logging
import os
import sys
from pathlib import Path

from ..consts import FONTS_DIR

log = logging.getLogger(__name__)

_loaded_fonts: bool = False
_FR_PRIVATE = 0x10


def ensure_bundled_fonts(fonts_dir: Path = FONTS_DIR) -> int:
	"""Register bundled project fonts into the process font table once. Returns files registered."""
	global _loaded_fonts
	if _loaded_fonts:
		return 0
	_loaded_fonts = True

	if not fonts_dir.exists():
		return 0

	font_files = sorted(
		p for p in fonts_dir.iterdir()
		if p.is_file() and p.suffix.lower() in (".ttf", ".otf", ".ttc")
	)
	if not font_files:
		return 0

	registered = 0
	if sys.platform == "win32":
		try:
			gdi32 = ctypes.windll.gdi32
			for path in font_files:
				if gdi32.AddFontResourceExW(str(path), _FR_PRIVATE, 0) > 0:
					registered += 1
		except Exception:
			log.warning("Failed to register bundled Windows fonts", exc_info=True)
	else:
		for lib_name in ("libfontconfig.so.1", "libfontconfig.so", "libfontconfig.dylib"):
			try:
				fc = ctypes.CDLL(lib_name)
				fc.FcConfigAppFontAddFile.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
				fc.FcConfigAppFontAddFile.restype = ctypes.c_int
				for path in font_files:
					if fc.FcConfigAppFontAddFile(None, os.fsencode(path)):
						registered += 1
				break
			except OSError:
				continue
			except Exception:
				log.warning("Failed to register bundled fonts via %s", lib_name, exc_info=True)
				break

	return registered

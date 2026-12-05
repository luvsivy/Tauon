# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Upload local album art to Litterbox or qu.ax for Discord Rich Presence."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import re
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import requests

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon, TrackClass

HOST_LITTERBOX = "litterbox"
HOST_QUAX = "quax"
HOST_LABELS = {
	HOST_LITTERBOX: "Litterbox",
	HOST_QUAX: "qu.ax",
}

ART_URL_PREFIXES = {HOST_LITTERBOX: "https://litter.catbox.moe/", HOST_QUAX: "https://qu.ax/"}

API_URL = "https://litterbox.catbox.moe/resources/internals/api.php"
QUAX_API_URL = "https://qu.ax/upload"

# Litterbox accepts 1h, 12h, 24h and 72h
RETENTION = "72h"
RETENTION_SECONDS = {HOST_LITTERBOX: 72 * 60 * 60, HOST_QUAX: 24 * 60 * 60}
# Expire links early so we never hand Discord one that dies mid-display
EXPIRY_MARGIN_S = 30 * 60

# Self-imposed limit, only checked when we actually need to upload
RATE_LIMIT_COUNT = 20
RATE_LIMIT_WINDOW_S = 10 * 60
UPLOAD_RETRY_DELAY_S = 5 * 60

# Discord renders the large image at a few hundred pixels
MAX_UPLOAD_DIM = 400
JPEG_QUALITY = 88
MAX_SOURCE_BYTES = 40 * 1024 * 1024

CACHE_FILENAME = "litterbox_cache.json"
CACHE_VERSION = 1
CACHE_MAX_ENTRIES = 2000

# Without this, a rejected track is re-read and re-hashed every 25s refresh
NEGATIVE_MEMO_S = 15 * 60

# Matched against the filename after _normalise()
COVER_NAME_HINTS = (
	"cover", "front", "folder", "albumart", "artwork", "jacket", "sleeve",
)


def _normalise(text: str | None) -> str:
	"""Lowercase and strip anything that is not alphanumeric."""
	if not text:
		return ""
	return "".join(c for c in text.lower() if c.isalnum())


def blocked_upload_dirs() -> set[Path]:
	"""Directories whose loose files must never be uploaded."""
	dirs: set[Path] = set()
	try:
		home = Path.home().resolve()
	except Exception:
		return dirs

	dirs.add(home)
	for env_key, default_name in (
		("XDG_DOCUMENTS_DIR", "Documents"),
		("XDG_DOWNLOAD_DIR", "Downloads"),
		("XDG_PICTURES_DIR", "Pictures"),
	):
		value = os.environ.get(env_key)
		if value:
			try:
				dirs.add(Path(os.path.expandvars(value)).expanduser().resolve())
			except Exception:
				logging.debug(f"Could not resolve {env_key} for upload safety check")
		try:
			dirs.add((home / default_name).resolve())
		except Exception:
			logging.debug(f"Could not resolve ~/{default_name} for upload safety check")

	return dirs


def file_is_safe_to_upload(path: str, tr: TrackClass) -> tuple[bool, str]:
	"""Check that an on-disk image is plausibly cover art and not a private file.

	Returns (allowed, reason). The reason is for logging only.
	"""
	try:
		resolved = Path(path).resolve()
	except Exception:
		return False, "path could not be resolved"

	parent = resolved.parent
	if parent in blocked_upload_dirs():
		return False, f"loose file in a protected folder ({parent})"

	name = _normalise(resolved.stem)
	if not name:
		return False, "filename has no usable characters"

	for hint in COVER_NAME_HINTS:
		if hint in name:
			return True, f"filename matches '{hint}'"

	for field in (tr.album, tr.album_artist, tr.artist):
		normalised = _normalise(field)
		# Very short names would match almost anything
		if len(normalised) >= 3 and normalised in name:
			return True, "filename contains the album or artist name"

	return False, "filename does not identify it as cover art"


class LitterboxCache:
	"""Record of uploaded art, persisted across restarts.

	Keyed by a hash of the original image bytes, so the same artwork uploads
	only once whether it was found embedded in a tag or as a file.
	"""

	def __init__(self, user_directory: Path) -> None:
		self.path: Path = Path(user_directory) / CACHE_FILENAME
		self.lock = threading.Lock()
		# "<host>:<image hash>" -> (url, upload time as epoch seconds)
		self.entries: dict[str, tuple[str, float]] = {}
		# Upload timestamps inside the rate limit window
		self.uploads: deque[float] = deque()
		# (host, track index, art cycle position) -> time we last refused to
		# upload for it. Keyed on the host and position too, so switching hosts
		# or cycling the art re-evaluates instead of inheriting a prior refusal
		self.negative: dict[tuple[str, int, int], float] = {}
		self.loaded: bool = False
		self.retry_after: dict[str, float] = {}

	# --- persistence ---

	def load(self) -> None:
		with self.lock:
			self.loaded = True
			if not self.path.is_file():
				return
			try:
				with self.path.open() as file:
					data = json.load(file)
			except Exception:
				logging.exception("Unknown error loading litterbox_cache.json")
				return

			if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
				logging.warning("Ignoring litterbox cache with unexpected format")
				return

			entries = data.get("entries")
			if not isinstance(entries, dict):
				return

			for raw_key, record in entries.items():
				try:
					url = record["url"]
					uploaded_at = float(record["time"])
				except (KeyError, TypeError, ValueError, OverflowError):
					continue
				host, separator, digest = raw_key.partition(":")
				if not separator:
					host, digest = HOST_LITTERBOX, raw_key
				if host not in HOST_LABELS or not _valid_art_url(url, host) or not math.isfinite(uploaded_at):
					continue
				self.entries[f"{host}:{digest}"] = (url, uploaded_at)

			removed = self._prune_locked()
			logging.info(
				f"Loaded {len(self.entries)} litterbox art links ({removed} expired)")

	def save(self) -> None:
		with self.lock:
			if not self.loaded and not self.entries:
				# Don't truncate an existing file we never read
				return
			self._prune_locked()
			payload = {
				"version": CACHE_VERSION,
				"entries": {
					digest: {"url": url, "time": uploaded_at}
					for digest, (url, uploaded_at) in self.entries.items()
				},
			}
			try:
				tmp = self.path.with_suffix(".json.tmp")
				with tmp.open("w") as file:
					json.dump(payload, file)
				tmp.replace(self.path)
			except Exception:
				logging.exception("Failed to save litterbox_cache.json")

	# --- expiry ---

	def _prune_locked(self) -> int:
		"""Drop links that have expired. Caller holds the lock."""
		now = time.time()
		expired = [
			key for key, (_, uploaded_at) in self.entries.items()
			if now - uploaded_at >= RETENTION_SECONDS[key.partition(":")[0]] - EXPIRY_MARGIN_S
		]
		for digest in expired:
			del self.entries[digest]

		# Guard against unbounded growth if retention is ever lengthened
		if len(self.entries) > CACHE_MAX_ENTRIES:
			by_age = sorted(self.entries.items(), key=lambda kv: kv[1][1])
			for digest, _ in by_age[: len(self.entries) - CACHE_MAX_ENTRIES]:
				del self.entries[digest]

		return len(expired)

	def get(self, digest: str, host: str = HOST_LITTERBOX) -> str | None:
		key = f"{host}:{digest}"
		with self.lock:
			record = self.entries.get(key)
			if record is None:
				return None
			url, uploaded_at = record
			if uploaded_at <= time.time() - (RETENTION_SECONDS[host] - EXPIRY_MARGIN_S):
				# Gone at host's end, so let the caller upload again
				del self.entries[key]
				return None
			return url

	def put(self, digest: str, url: str, host: str = HOST_LITTERBOX) -> None:
		with self.lock:
			self.entries[f"{host}:{digest}"] = (url, time.time())

	def reserve_upload(self, host: str) -> bool:
		now = time.monotonic()
		with self.lock:
			if now < self.retry_after.get(host, 0):
				return False
			while self.uploads and now - self.uploads[0] >= RATE_LIMIT_WINDOW_S:
				self.uploads.popleft()
			if len(self.uploads) >= RATE_LIMIT_COUNT:
				return False
			self.uploads.append(now)
			return True

	def defer_uploads(self, host: str) -> None:
		with self.lock:
			self.retry_after[host] = time.monotonic() + UPLOAD_RETRY_DELAY_S
		logging.warning("%s: retrying uploads in %d minutes", HOST_LABELS[host], UPLOAD_RETRY_DELAY_S // 60)

	# --- per-track refusal memo ---

	def recently_refused(self, index: int, offset: int, host: str = HOST_LITTERBOX) -> bool:
		at = self.negative.get((host, index, offset))
		return at is not None and time.time() - at < NEGATIVE_MEMO_S

	def refuse(self, index: int, offset: int, host: str = HOST_LITTERBOX) -> None:
		self.negative[(host, index, offset)] = time.time()
		if len(self.negative) > 512:
			self.negative.clear()


def current_art_offset(tauon: Tauon, tr: TrackClass) -> int:
	"""The art cycle position the user has selected for this track's folder.

	Read straight out of the shared offsets rather than through
	AlbumArt.get_offset, which writes a clamped value back: a background upload
	has no business moving the position the UI is showing. The value is only
	clamped against the real source list once we have it, in _read_art_bytes.
	"""
	try:
		return int(tauon.folder_image_offsets.get(os.path.dirname(tr.fullpath), 0))
	except Exception:
		return 0


def _read_art_bytes(tauon: Tauon, tr: TrackClass, offset: int) -> tuple[bytes, int, str] | None:
	"""Return (raw image bytes, source type, source path) for a track's art.

	``offset`` is the cycle position to publish, so what Discord shows is the
	image the user cycled to rather than always the first one found. Source type
	is 0 for a file on disk, 1 for art embedded in the tag. Network art (2) is
	skipped, being remote already and usually only LAN reachable.
	"""
	art = tauon.album_art_gen
	try:
		sources = art.get_sources(tr)
	except Exception:
		logging.exception("Litterbox: failed to list art sources")
		return None
	if not sources:
		return None

	if offset < 0 or offset >= len(sources):
		offset = 0

	source_type, source_path = sources[offset][0], sources[offset][1]
	if source_type not in (0, 1):
		return None

	source_image = None
	try:
		source_image = art.get_source_raw(offset, sources, tr)
		if source_image is None:
			return None
		raw = source_image.read(MAX_SOURCE_BYTES + 1)
	except Exception:
		logging.exception("Litterbox: failed to read art source")
		return None
	finally:
		if source_image is not None:
			try:
				source_image.close()
			except Exception:
				pass

	if not raw or len(raw) > MAX_SOURCE_BYTES:
		return None

	return raw, source_type, source_path


def _prepare_upload(raw: bytes) -> bytes | None:
	"""Centre-crop art to a square and re-encode it at a size worth publishing."""
	try:
		from PIL import Image, ImageOps
	except Exception:
		logging.exception("Litterbox: Pillow unavailable")
		return None

	try:
		with Image.open(io.BytesIO(raw)) as im:
			im = im.convert("RGB")
			# ImageOps.fit would happily upscale, so cap the side at the
			# source's shortest edge
			side = min(MAX_UPLOAD_DIM, im.width, im.height)
			im = ImageOps.fit(im, (side, side), Image.Resampling.LANCZOS)
			out = io.BytesIO()
			im.save(out, format="JPEG", quality=JPEG_QUALITY)
	except Exception:
		logging.exception("Litterbox: could not decode art for upload")
		return None

	return out.getvalue()


def _valid_art_url(url: object, host: str) -> bool:
	prefix = ART_URL_PREFIXES[host]
	return (
		isinstance(url, str)
		and url.startswith(prefix)
		and len(url) > len(prefix)
		and not any(char.isspace() for char in url)
	)


def _upload_litterbox(data: bytes, agent: str, filename: str) -> str | None:
	"POST the art to litterbox, returning the public URL or None."
	try:
		response = requests.post(
			API_URL,
			data={"reqtype": "fileupload", "time": RETENTION},
			# Litterbox rejects uploads named cover.jpg with 412 "No file!"
			files={"fileToUpload": (filename, data, "image/jpeg")},
			headers={"User-Agent": agent},
			timeout=30,
		)
	except Exception:
		logging.exception("Litterbox: upload request failed")
		return None

	body = (response.text or "").strip()
	if response.status_code != 200 or not _valid_art_url(body, HOST_LITTERBOX):
		# Litterbox answers every rejection with 412 and puts the reason in the
		# body, e.g. "No files given." or "Bad file type!", so the status alone
		# says nothing about what went wrong
		logging.warning(
			f"Litterbox: upload rejected (HTTP {response.status_code}): {body[:200]!r}")
		return None
	return body


def _upload_quax(data: bytes, agent: str, filename: str) -> str | None:
	"""Upload art and check that the URL serves an image without a referrer."""
	headers = {"User-Agent": agent}
	try:
		response = requests.post(
			QUAX_API_URL,
			files={"files[]": (filename, data, "image/jpeg")},
			headers=headers,
			timeout=30,
		)
		response.raise_for_status()
		payload = response.json()
	except (requests.RequestException, ValueError):
		logging.exception("qu.ax: upload request failed")
		return None

	files = payload.get("files") if isinstance(payload, dict) and payload.get("success") else None
	entry = files[0] if isinstance(files, list) and len(files) == 1 else None
	link = entry.get("url") if isinstance(entry, dict) else None
	if not isinstance(link, str) or not _valid_art_url(link, HOST_QUAX):
		logging.warning("qu.ax: response did not include a valid file URL")
		return None

	match = re.fullmatch(r"https://qu\.ax/([A-Za-z0-9]+)", link)
	if match:
		link = f"https://qu.ax/x/{match[1]}.jpg"

	try:
		with requests.get(link, headers=headers, stream=True, allow_redirects=False, timeout=10) as image:
			if image.status_code == 200 and image.headers.get("Content-Type", "").split(";")[0] == "image/jpeg":
				return link
	except requests.RequestException:
		logging.exception("qu.ax: image URL check failed")
		return None

	logging.warning("qu.ax: image URL is unavailable without a referrer")
	return None


def _upload(data: bytes, agent: str, host: str = HOST_LITTERBOX) -> str | None:
	"POST the art to the selected host, returning the public URL or None."
	filename = hashlib.sha256(data).hexdigest()[:16] + ".jpg"
	if host == HOST_QUAX:
		return _upload_quax(data, agent, filename)
	return _upload_litterbox(data, agent, filename)


def get_uploaded_art_url(tauon: Tauon, tr: TrackClass, host: str | None = None) -> str | None:
	"""Return a cached or newly uploaded art URL, or None for fallback art."""
	if host is None:
		host = getattr(tauon.prefs, "discord_art_upload_host", HOST_LITTERBOX)
	if host not in HOST_LABELS:
		host = HOST_LITTERBOX
	label = HOST_LABELS[host]

	cache: LitterboxCache = tauon.litterbox
	if not cache.loaded:
		cache.load()

	if getattr(tr, "is_network", False) or tr.file_ext == "RADIO":
		return None

	offset = current_art_offset(tauon, tr)
	if cache.recently_refused(tr.index, offset, host):
		return None

	found = _read_art_bytes(tauon, tr, offset)
	if found is None:
		cache.refuse(tr.index, offset, host)
		return None
	raw, source_type, source_path = found

	digest = hashlib.sha256(raw).hexdigest()
	cached_url = cache.get(digest, host)
	if cached_url:
		return cached_url

	if source_type == 0:
		allowed, reason = file_is_safe_to_upload(source_path, tr)
		if not allowed:
			logging.info(f"{label}: not uploading {source_path!r} - {reason}")
			cache.refuse(tr.index, offset, host)
			return None

	data = _prepare_upload(raw)
	if data is None:
		cache.refuse(tr.index, offset, host)
		return None

	if not cache.reserve_upload(host):
		return None

	url = _upload(data, tauon.t_agent, host=host)
	if url is None:
		cache.defer_uploads(host)
		return None

	cache.put(digest, url, host)
	logging.info(f"{label}: uploaded art for {tr.album or tr.title!r}")
	return url

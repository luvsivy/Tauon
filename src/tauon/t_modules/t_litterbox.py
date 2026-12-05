# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Upload local album art to Litterbox, atm.rip or kappa.gay for Discord Rich Presence."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import os
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import requests

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon, TrackClass

HOST_LITTERBOX = "litterbox"
HOST_ATM = "atm"
HOST_KAPPA = "kappa"
HOST_LABELS = {
	HOST_LITTERBOX: "Litterbox",
	HOST_ATM: "atm.rip",
	HOST_KAPPA: "kappa.gay",
}

ART_URL_PREFIXES = {
	HOST_LITTERBOX: "https://litter.catbox.moe/",
	HOST_ATM: "https://atm.rip/",
	HOST_KAPPA: "https://kappa.gay/",
}

API_URL = "https://litterbox.catbox.moe/resources/internals/api.php"
ATM_API_URL = "https://atm.rip/up"
KAPPA_API_URL = "https://kappa.gay/api/upload"
KAPPA_DELETE_URL = "https://kappa.gay/api/delete"

# Litterbox accepts 1h, 12h, 24h and 72h
RETENTION = "72h"
ATM_RETENTION = "1d"
RETENTION_SECONDS = {HOST_LITTERBOX: 72 * 3600, HOST_ATM: 24 * 3600, HOST_KAPPA: 24 * 3600}
KAPPA_CLEANUP_INTERVAL_S = 5 * 60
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
		self.kappa_deletions: dict[str, float] = {}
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

			deletions = data.get("kappa_deletions")
			if isinstance(deletions, dict):
				self.kappa_deletions.update(
					(key, deadline) for key, deadline in deletions.items()
					if key and type(deadline) in (int, float) and math.isfinite(deadline)
				)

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
				if host == HOST_KAPPA and not any(
					deadline == uploaded_at + RETENTION_SECONDS[HOST_KAPPA]
					for deadline in self.kappa_deletions.values()
				):
					continue
				self.entries[f"{host}:{digest}"] = (url, uploaded_at)

			removed = self._prune_locked()
			logging.info(
				f"Loaded {len(self.entries)} litterbox art links ({removed} expired)")

	def save(self) -> None:
		with self.lock:
			if not self.loaded and not self.entries and not self.kappa_deletions:
				# Don't truncate an existing file we never read
				return
			self._prune_locked()
			payload = {
				"version": CACHE_VERSION,
				"kappa_deletions": self.kappa_deletions,
				"entries": {
					digest: {"url": url, "time": uploaded_at}
					for digest, (url, uploaded_at) in self.entries.items()
				},
			}
			try:
				with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as file:
					tmp = Path(file.name)
					try:
						json.dump(payload, file)
						file.close()
						tmp.replace(self.path)
					finally:
						tmp.unlink(missing_ok=True)
			except Exception:
				logging.exception("Failed to save litterbox_cache.json")

	def record_kappa_upload(self, digest: str, url: str, key: str) -> None:
		with self.lock:
			now = time.time()
			self.kappa_deletions[key] = now + RETENTION_SECONDS[HOST_KAPPA]
			if _valid_art_url(url, HOST_KAPPA):
				self.entries[f"{HOST_KAPPA}:{digest}"] = (url, now)
		self.save()

	def delete_expired_kappa_uploads(self) -> None:
		with self.lock:
			now = time.time()
			expired = [key for key, deadline in self.kappa_deletions.items() if deadline <= now]

		for key in expired:
			if _delete_kappa(key):
				with self.lock:
					self.kappa_deletions.pop(key, None)
				self.save()

	def start_kappa_cleanup(self) -> None:
		def worker() -> None:
			while True:
				self.delete_expired_kappa_uploads()
				time.sleep(KAPPA_CLEANUP_INTERVAL_S)

		threading.Thread(target=worker, name="Kappa upload cleanup", daemon=True).start()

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


def _upload_atm(data: bytes, agent: str, filename: str) -> str | None:
	"POST the art to atm.rip, returning the public URL or None."
	headers = {"User-Agent": agent}
	token = os.environ.get("ATM_RIP_TOKEN", "").strip()
	if token:
		headers["Authorization"] = f"Bearer {token}"

	try:
		response = requests.post(
			ATM_API_URL,
			data={"expires": ATM_RETENTION},
			files={"file": (filename, data, "image/jpeg")},
			headers=headers,
			timeout=30,
		)
	except Exception:
		logging.exception("atm.rip: upload request failed")
		return None

	if response.status_code != 200:
		logging.warning("atm.rip: upload rejected (HTTP %d)", response.status_code)
		return None

	try:
		payload = response.json()
	except ValueError:
		logging.warning("atm.rip: invalid JSON response")
		return None

	link = payload.get("url") if isinstance(payload, dict) else None
	if not isinstance(link, str) or not _valid_art_url(link, HOST_ATM):
		logging.warning("atm.rip: response did not include a valid image URL")
		return None
	return link


def _upload_kappa(data: bytes, agent: str) -> tuple[str, str] | None:
	filename = hashlib.sha256(data).hexdigest()[:16] + ".jpg"
	try:
		response = requests.post(
			KAPPA_API_URL,
			files={"file": (filename, data, "image/jpeg")},
			headers={"User-Agent": agent},
			timeout=30,
		)
		response.raise_for_status()
		payload = response.json()
	except (requests.RequestException, ValueError):
		logging.warning("kappa.gay: upload request failed")
		return None

	key = payload.get("key") if isinstance(payload, dict) else None
	if not isinstance(key, str) or not key:
		logging.warning("kappa.gay: upload did not return a deletion key")
		return None
	url = payload.get("link")
	return (url if isinstance(url, str) else "", key)


def _delete_kappa(key: str) -> bool:
	try:
		response = requests.get(KAPPA_DELETE_URL, params={"key": key}, timeout=10, allow_redirects=False)
		response.raise_for_status()
		payload = response.json()
	except (requests.RequestException, ValueError):
		logging.warning("kappa.gay: deletion request failed, will retry")
		return False

	if response.status_code == 200 and isinstance(payload, dict) and payload.get("success") is True:
		return True

	logging.warning("kappa.gay: deletion was not confirmed, will retry")
	return False


def _upload(data: bytes, agent: str, host: str = HOST_LITTERBOX) -> str | None:
	"POST the art to the selected host, returning the public URL or None."
	filename = hashlib.sha256(data).hexdigest()[:16] + ".jpg"
	if host == HOST_ATM:
		return _upload_atm(data, agent, filename)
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

	if host == HOST_KAPPA:
		uploaded = _upload_kappa(data, tauon.t_agent)
		url = None
		if uploaded is not None:
			link, key = uploaded
			cache.record_kappa_upload(digest, link, key)
			if _valid_art_url(link, HOST_KAPPA):
				url = link
	else:
		url = _upload(data, tauon.t_agent, host=host)
		if url is not None:
			cache.put(digest, url, host)

	if url is None:
		cache.defer_uploads(host)
		return None

	logging.info(f"{label}: uploaded art for {tr.album or tr.title!r}")
	return url

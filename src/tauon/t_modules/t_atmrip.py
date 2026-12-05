# Copyright © 2015-2026, Taiko2k captain(dot)gxj(at)gmail.com

"""Upload album art to atm.rip for use as Discord rich presence art.

Discord has no client-side upload API, so local art has to live on a public URL
its media proxy can fetch. atm.rip is used over litterbox because it serves
uploads back over GET with their real content type, and uploads can be given a
1 day expiry so nothing we publish outlives its use.

Embedded art is always allowed. A file on disk is only published if its name
looks like cover art and it isn't loose in the user's home, Documents,
Downloads or Pictures folder. Anything rejected falls back to the MusicBrainz
lookup, which publishes nothing.

Set ATM_RIP_TOKEN to an atm.rip API token to upload into an account; anonymous
uploads are capped at 5 GB a day, which cover art will not reach.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

import requests

from tauon.t_modules.t_litterbox import (
	current_art_offset,
	_prepare_upload,
	_read_art_bytes,
	file_is_safe_to_upload,
)

if TYPE_CHECKING:
	from tauon.t_modules.t_main import Tauon, TrackClass

API_URL = "https://atm.rip/up"

# Uploads are created with a 1 day expiry; refresh an hour before that so
# Discord never holds a URL that has already been swept
UPLOAD_EXPIRY = "1d"
RETENTION_S = 24 * 60 * 60
EXPIRY_MARGIN_S = 60 * 60

# Self-imposed limit, only checked when we actually need to upload
RATE_LIMIT_COUNT = 20
RATE_LIMIT_WINDOW_S = 10 * 60

CACHE_FILENAME = "atmrip_cache.json"
CACHE_VERSION = 1
CACHE_MAX_ENTRIES = 2000

# Without this, a rejected track is re-read and re-hashed every 25s refresh
NEGATIVE_MEMO_S = 15 * 60

# atm.rip names the URL after the uploaded file's bytes, so a short hash keeps
# the public path stable without leaking the source path
def _token() -> str:
	return os.environ.get("ATM_RIP_TOKEN", "").strip()


class AtmRipCache:
	"""Record of uploaded art, persisted across restarts.

	Keyed by a hash of the original image bytes, so the same artwork uploads
	only once whether it was found embedded in a tag or as a file.
	"""

	def __init__(self, user_directory: Path) -> None:
		self.path: Path = Path(user_directory) / CACHE_FILENAME
		self.lock = threading.Lock()
		# image hash -> (url, upload time as epoch seconds)
		self.entries: dict[str, tuple[str, float]] = {}
		# Upload timestamps inside the rate limit window
		self.uploads: deque[float] = deque()
		# (track index, art cycle position) -> time we last refused to upload
		self.negative: dict[tuple[int, int], float] = {}
		self.loaded: bool = False
		# Set by a failed upload; cached art still works, nothing new is sent
		self.upload_disabled: bool = False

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
				logging.exception("Unknown error loading atmrip_cache.json")
				return

			if not isinstance(data, dict) or data.get("version") != CACHE_VERSION:
				logging.warning("Ignoring atm.rip cache with unexpected format")
				return

			entries = data.get("entries")
			if not isinstance(entries, dict):
				return

			for digest, record in entries.items():
				try:
					url = record["url"]
					uploaded_at = float(record["time"])
				except Exception:
					continue
				if isinstance(url, str) and url.startswith("https://atm.rip/"):
					self.entries[digest] = (url, uploaded_at)

			removed = self._prune_locked()
			logging.info(
				f"Loaded {len(self.entries)} atm.rip art links ({removed} expired)")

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
				logging.exception("Failed to save atmrip_cache.json")

	# --- expiry ---

	def _prune_locked(self) -> int:
		"""Drop links old enough to be near expiry. Caller holds the lock."""
		cutoff = time.time() - (RETENTION_S - EXPIRY_MARGIN_S)
		expired = [d for d, (_, at) in self.entries.items() if at <= cutoff]
		for digest in expired:
			del self.entries[digest]

		# Guard against unbounded growth if retention is ever lengthened
		if len(self.entries) > CACHE_MAX_ENTRIES:
			by_age = sorted(self.entries.items(), key=lambda kv: kv[1][1])
			for digest, _ in by_age[: len(self.entries) - CACHE_MAX_ENTRIES]:
				del self.entries[digest]

		return len(expired)

	def get(self, digest: str) -> str | None:
		with self.lock:
			record = self.entries.get(digest)
			if record is None:
				return None
			url, uploaded_at = record
			if uploaded_at <= time.time() - (RETENTION_S - EXPIRY_MARGIN_S):
				del self.entries[digest]
				return None
			return url

	def put(self, digest: str, url: str) -> None:
		with self.lock:
			self.entries[digest] = (url, time.time())

	# --- rate limiting ---

	def rate_limit_ok(self) -> bool:
		"""True if an upload is allowed right now. Does not consume budget."""
		now = time.time()
		with self.lock:
			while self.uploads and now - self.uploads[0] > RATE_LIMIT_WINDOW_S:
				self.uploads.popleft()
			return len(self.uploads) < RATE_LIMIT_COUNT

	def record_upload(self) -> None:
		with self.lock:
			self.uploads.append(time.time())

	# --- session kill switch ---

	def disable_uploads(self) -> None:
		"""Stop uploading for the rest of the session after a failure."""
		if not self.upload_disabled:
			self.upload_disabled = True
			logging.warning(
				"atm.rip: upload failed, no further art will be uploaded this "
				"session. Already uploaded art still works, and new art falls "
				"back to Cover Art Archive.")

	# --- per-track refusal memo ---

	def recently_refused(self, index: int, offset: int) -> bool:
		at = self.negative.get((index, offset))
		return at is not None and time.time() - at < NEGATIVE_MEMO_S

	def refuse(self, index: int, offset: int) -> None:
		self.negative[(index, offset)] = time.time()
		if len(self.negative) > 512:
			self.negative.clear()


def _upload(data: bytes, agent: str) -> str | None:
	"""POST the art to atm.rip, returning the public URL or None."""
	headers = {"User-Agent": agent}
	token = _token()
	if token:
		headers["Authorization"] = f"Bearer {token}"

	try:
		response = requests.post(
			API_URL,
			data={"expires": UPLOAD_EXPIRY},
			files={"file": (hashlib.sha256(data).hexdigest()[:16] + ".jpg", data, "image/jpeg")},
			headers=headers,
			timeout=30,
		)
	except Exception:
		logging.exception("atm.rip: upload request failed")
		return None

	try:
		payload = response.json()
	except ValueError:
		payload = None

	url = payload.get("url") if isinstance(payload, dict) else None
	if response.status_code != 200 or not isinstance(url, str) or not url.startswith("https://atm.rip/"):
		detail = ""
		if isinstance(payload, dict) and isinstance(payload.get("error"), str):
			detail = payload["error"]
		else:
			detail = (response.text or "").strip()
		logging.warning(
			f"atm.rip: upload rejected (HTTP {response.status_code}): {detail[:200]!r}")
		return None
	return url


def get_uploaded_art_url(tauon: Tauon, tr: TrackClass) -> str | None:
	"""Return a public URL for this track's art, uploading it if needed.

	The art published is whichever image the folder's cycle position currently
	selects, so the front/back/inlay the user picked is what Discord shows.

	None means the caller should fall back: no local art, art we won't publish,
	the rate limit hit, or an upload having failed earlier this session.
	"""
	cache: AtmRipCache = tauon.atmrip
	if not cache.loaded:
		cache.load()

	if getattr(tr, "is_network", False) or tr.file_ext == "RADIO":
		return None

	offset = current_art_offset(tauon, tr)
	if cache.recently_refused(tr.index, offset):
		return None

	found = _read_art_bytes(tauon, tr, offset)
	if found is None:
		cache.refuse(tr.index, offset)
		return None
	raw, source_type, source_path = found

	# Hash first, so identical art already up is reused whichever source it came
	# from, without touching the network or the safety checks
	digest = hashlib.sha256(raw).hexdigest()
	cached_url = cache.get(digest)
	if cached_url:
		return cached_url

	# Checked after the cache lookup, so already published art keeps showing
	if cache.upload_disabled:
		cache.refuse(tr.index, offset)
		return None

	if source_type == 0:
		allowed, reason = file_is_safe_to_upload(source_path, tr)
		if not allowed:
			logging.info(f"atm.rip: not uploading {source_path!r} - {reason}")
			cache.refuse(tr.index, offset)
			return None

	if not cache.rate_limit_ok():
		logging.info(
			f"atm.rip: self rate limit reached "
			f"({RATE_LIMIT_COUNT} per {RATE_LIMIT_WINDOW_S // 60} minutes), "
			f"using MusicBrainz art for this track")
		return None

	data = _prepare_upload(raw)
	if data is None:
		cache.refuse(tr.index, offset)
		return None

	cache.record_upload()
	url = _upload(data, tauon.t_agent)
	if url is None:
		cache.disable_uploads()
		cache.refuse(tr.index, offset)
		return None

	cache.put(digest, url)
	logging.info(f"atm.rip: uploaded art for {tr.album or tr.title!r}")
	return url

from __future__ import annotations

import ast
import dataclasses
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from PIL import Image

from tauon.t_modules import t_config, t_discord, t_litterbox, t_prefs


def _make_png_bytes() -> bytes:
	im = Image.new("RGB", (64, 64), color=(12, 34, 56))
	buf = io.BytesIO()
	im.save(buf, format="PNG")
	return buf.getvalue()


def test_upload_litterbox_and_quax_payloads() -> None:
	data = b"fake-jpeg-bytes"
	mock_resp = MagicMock(status_code=200, text="https://litter.catbox.moe/abc123.jpg\n")
	with patch.object(t_litterbox.requests, "post", return_value=mock_resp) as post:
		url = t_litterbox._upload(data, "TauonTest/1.0", host=t_litterbox.HOST_LITTERBOX)
		assert url == "https://litter.catbox.moe/abc123.jpg"
		args, kwargs = post.call_args
		assert args[0] == t_litterbox.API_URL
		assert kwargs["data"] == {"reqtype": "fileupload", "time": t_litterbox.RETENTION}
		assert "fileToUpload" in kwargs["files"]
		assert kwargs["headers"] == {"User-Agent": "TauonTest/1.0"}

	mock_resp = MagicMock(status_code=200)
	mock_resp.json.return_value = {"success": True, "files": [{"url": "https://qu.ax/7U4Oo8"}]}
	with (
		patch.object(t_litterbox.requests, "post", return_value=mock_resp) as post,
		patch.object(t_litterbox.requests, "get") as get,
	):
		get.return_value.__enter__.return_value = SimpleNamespace(
			status_code=200, headers={"Content-Type": "image/jpeg"},
		)
		url = t_litterbox._upload(data, "TauonTest/1.0", host=t_litterbox.HOST_QUAX)
		assert url == "https://qu.ax/x/7U4Oo8.jpg"
		args, kwargs = post.call_args
		assert args[0] == t_litterbox.QUAX_API_URL
		assert kwargs["files"]["files[]"][1:] == (data, "image/jpeg")
		assert get.call_args.args == (url,)
		assert get.call_args.kwargs["headers"] == {"User-Agent": "TauonTest/1.0"}
		assert get.call_args.kwargs["allow_redirects"] is False
		assert kwargs["headers"] == {"User-Agent": "TauonTest/1.0"}


def test_upload_quax_rejects_bad_responses() -> None:
	with patch.object(t_litterbox.requests, "post", return_value=MagicMock(raise_for_status=MagicMock(side_effect=requests.HTTPError("error")))):
		assert t_litterbox._upload(b"x", "agent", host=t_litterbox.HOST_QUAX) is None

	bad_json = MagicMock(status_code=200, text="not-json")
	bad_json.json.side_effect = ValueError("bad json")
	with patch.object(t_litterbox.requests, "post", return_value=bad_json):
		assert t_litterbox._upload(b"x", "agent", host=t_litterbox.HOST_QUAX) is None

	missing_link = MagicMock(status_code=200)
	missing_link.json.return_value = {"id": "abc"}
	with patch.object(t_litterbox.requests, "post", return_value=missing_link):
		assert t_litterbox._upload(b"x", "agent", host=t_litterbox.HOST_QUAX) is None

	with patch.object(t_litterbox.requests, "post", side_effect=requests.ConnectionError("boom")):
		assert t_litterbox._upload(b"x", "agent", host=t_litterbox.HOST_QUAX) is None


def test_upload_quax_rejects_html_image_response() -> None:
	response = MagicMock()
	response.json.return_value = {"success": True, "files": [{"url": "https://qu.ax/abc"}]}
	with (
		patch.object(t_litterbox.requests, "post", return_value=response),
		patch.object(t_litterbox.requests, "get") as get,
	):
		get.return_value.__enter__.return_value = SimpleNamespace(
			status_code=200, headers={"Content-Type": "text/html"},
		)
		assert t_litterbox._upload(b"x", "agent", host=t_litterbox.HOST_QUAX) is None


def test_cache_separates_hosts_and_migrates_legacy(tmp_path: Path) -> None:
	now = time.time()
	legacy = {
		"version": t_litterbox.CACHE_VERSION,
		"entries": {
			"deadbeef": {"url": "https://litter.catbox.moe/old.jpg", "time": now},
			"kappa:deadbeef": {"url": "https://kappa.gay/old.jpg", "time": now},
			"litterbox:wrong-host": {"url": "https://example.com/cover.jpg", "time": now},
			"atm:invalid-time": {"url": "https://atm.rip/cover.jpg", "time": "nan"},
			"atm:retired": {"url": "https://atm.rip/old.jpg", "time": now},
			"quax:expired": {"url": "https://qu.ax/x/old.jpg", "time": now - 25 * 3600},
		},
	}
	(tmp_path / t_litterbox.CACHE_FILENAME).write_text(json.dumps(legacy))

	cache = t_litterbox.LitterboxCache(tmp_path)
	cache.load()
	assert set(cache.entries) == {"litterbox:deadbeef"}
	assert cache.get("deadbeef", t_litterbox.HOST_LITTERBOX) == "https://litter.catbox.moe/old.jpg"
	assert cache.get("deadbeef", t_litterbox.HOST_QUAX) is None

	cache.put("deadbeef", "https://qu.ax/x/7U4Oo8.jpg", t_litterbox.HOST_QUAX)
	cache.save()

	reloaded = t_litterbox.LitterboxCache(tmp_path)
	reloaded.load()
	assert reloaded.get("deadbeef", t_litterbox.HOST_LITTERBOX) == "https://litter.catbox.moe/old.jpg"
	assert reloaded.get("deadbeef", t_litterbox.HOST_QUAX) == "https://qu.ax/x/7U4Oo8.jpg"


def test_cooldown_and_refusal_are_per_host(tmp_path: Path, monkeypatch) -> None:
	now = 1000.0
	monkeypatch.setattr(t_litterbox.time, "monotonic", lambda: now)
	cache = t_litterbox.LitterboxCache(tmp_path)
	cache.defer_uploads(t_litterbox.HOST_LITTERBOX)
	assert not cache.reserve_upload(t_litterbox.HOST_LITTERBOX)
	assert cache.reserve_upload(t_litterbox.HOST_QUAX)
	now += t_litterbox.UPLOAD_RETRY_DELAY_S
	assert cache.reserve_upload(t_litterbox.HOST_LITTERBOX)

	cache.refuse(1, 0, t_litterbox.HOST_LITTERBOX)
	assert cache.recently_refused(1, 0, t_litterbox.HOST_LITTERBOX)
	assert not cache.recently_refused(1, 0, t_litterbox.HOST_QUAX)


def test_get_uploaded_art_url_uses_selected_host(tmp_path: Path) -> None:
	png = _make_png_bytes()
	cache = t_litterbox.LitterboxCache(tmp_path)
	art_gen = MagicMock()
	art_gen.get_sources.return_value = [(1, "")]
	art_gen.get_source_raw.side_effect = lambda *_a, **_k: io.BytesIO(png)

	prefs = SimpleNamespace(discord_art_upload_host=t_litterbox.HOST_QUAX)
	tauon = SimpleNamespace(
		prefs=prefs,
		litterbox=cache,
		album_art_gen=art_gen,
		folder_image_offsets={},
		t_agent="TauonTest/1.0",
	)
	tr = SimpleNamespace(
		index=7,
		fullpath="/music/album/01.flac",
		is_network=False,
		file_ext="FLAC",
		album="Test Album",
		title="Test Track",
		artist="Test Artist",
		album_artist="Test Artist",
	)

	mock_resp = MagicMock(status_code=200)
	mock_resp.json.return_value = {"success": True, "files": [{"url": "https://qu.ax/7U4Oo8"}]}
	with (
		patch.object(t_litterbox.requests, "post", return_value=mock_resp) as post,
		patch.object(t_litterbox.requests, "get") as get,
	):
		get.return_value.__enter__.return_value = SimpleNamespace(
			status_code=200, headers={"Content-Type": "image/jpeg"},
		)
		url = t_litterbox.get_uploaded_art_url(tauon, tr)
		assert url == "https://qu.ax/x/7U4Oo8.jpg"
		assert post.call_count == 1
		assert post.call_args[0][0] == t_litterbox.QUAX_API_URL

		# Second call hits cache without another POST
		url2 = t_litterbox.get_uploaded_art_url(tauon, tr)
		assert url2 == "https://qu.ax/x/7U4Oo8.jpg"
		assert post.call_count == 1


def test_config_roundtrip_and_prefs_sync(tmp_path: Path) -> None:
	# Verify Prefs defaults and Config persistence for discord-art-upload-host
	fields = {f.name: f.default for f in dataclasses.fields(t_prefs.Prefs)}
	assert fields["discord_litterbox_upload"] is False
	assert fields["discord_art_upload_host"] == t_litterbox.HOST_LITTERBOX

	conf_path = tmp_path / "tauon.conf"
	cf = t_config.Config()
	cf.sync_add("bool", "discord-litterbox-upload", fields["discord_litterbox_upload"])
	cf.sync_add("string", "discord-art-upload-host", fields["discord_art_upload_host"])
	cf.update_value("discord-litterbox-upload", True)
	cf.update_value("discord-art-upload-host", t_litterbox.HOST_QUAX)
	cf.dump(str(conf_path))

	cf2 = t_config.Config()
	cf2.load(str(conf_path))
	assert cf2.sync_add("bool", "discord-litterbox-upload", False) is True
	assert cf2.sync_add("string", "discord-art-upload-host", "litterbox") == t_litterbox.HOST_QUAX

	# Verify every cf.sync_add call in t_main.py uses a valid Config var_type
	t_main_path = Path(t_litterbox.__file__).with_name("t_main.py")
	tree = ast.parse(t_main_path.read_text(encoding="utf-8"))
	found_host_sync = False
	for node in ast.walk(tree):
		if (
			isinstance(node, ast.Call)
			and isinstance(node.func, ast.Attribute)
			and node.func.attr == "sync_add"
			and len(node.args) >= 2
			and isinstance(node.args[0], ast.Constant)
			and isinstance(node.args[1], ast.Constant)
		):
			assert node.args[0].value in ("bool", "string", "int", "float"), node.args[1].value
			if node.args[1].value == "discord-art-upload-host":
				assert node.args[0].value == "string"
				found_host_sync = True
	assert found_host_sync
	assert callable(t_discord.discord_loop_entrypoint)

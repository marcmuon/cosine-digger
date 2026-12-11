"""Run the CLI with real Discogs and cosine.club response parsing, offline."""

import json
from pathlib import Path

import httpx
import pytest
from click import unstyle
from typer.testing import CliRunner

from cosine_digger.cli import app


@pytest.mark.parametrize("status", [200, 401, 500])
def test_probe_release_and_look_up_a_track(monkeypatch, tmp_path, status):
    monkeypatch.setenv("COSINE_DIGGER_HOME", str(tmp_path))
    monkeypatch.setenv("COSINE_API_TOKEN", "fixture-key")
    monkeypatch.setattr("cosine_digger.discogs.pace", lambda: None)
    payload = json.loads((Path(__file__).parent / "fixtures/discogs_release_payload.json").read_text())
    queries = []

    def respond(self, request):
        if request.url.host == "api.discogs.com":
            assert request.url.path == "/releases/12345"
            return httpx.Response(200, json=payload)
        assert request.url.path.endswith("/search")
        queries.append(request.url.params["q"])
        if status != 200:
            return httpx.Response(status, json={"message": "private provider detail"})
        track = {"artist": "Theo Parrish", "name": "Falling", "track": "Falling", "id": "song-1"}
        return httpx.Response(200, json={"data": [track]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    result = CliRunner().invoke(
        app, ["probe", "https://www.discogs.com/release/12345", "--limit", "1", "--with-cosine"]
    )
    if status != 200:
        assert result.exit_code == 1
        assert ("Unauthorized" if status == 401 else "500") in result.stderr
        assert not result.stdout
        assert "private provider detail" not in result.output
        return
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["kind"] == "release"
    assert [track["title"] for track in report["tracks"]] == ["Falling"]
    assert queries == ["Theo Parrish Falling"]
    assert report["cosine_probe"]["diagnosis"] == "healthy"
    assert report["cosine_probe"]["items"][0]["match"]["id"] == "song-1"


@pytest.mark.parametrize(
    ("args", "code", "message"),
    [
        (["unknown"], 1, "Unsupported Discogs URL"),
        (["https://www.discogs.com/label/1", "--limit", "0"], 2, "Invalid value for '--limit'"),
    ],
)
def test_probe_rejects_invalid_input(tmp_path, monkeypatch, args, code, message):
    monkeypatch.setenv("COSINE_DIGGER_HOME", str(tmp_path))
    result = CliRunner().invoke(app, ["probe", *args])
    assert result.exit_code == code
    assert message in unstyle(result.stderr)
    assert not result.stdout

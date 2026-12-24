"""Jobs must never be queued with a URL curl can't parse.

An empty URL (which series packs carry by design) otherwise surfaces as
"Failed to getinfo 1048577, curl: (27) URL rejected: Malformed input".
"""

import dataclasses

import downloader
import pytest
from fastapi.testclient import TestClient
from job_queue import JobQueue
from main import app

BAD_URLS = ["", "  ", "/files/Show.S01E01.mkv", "//cdn/Show.S01E01.mkv", "https://", "http://[bad/x.mkv"]
GOOD = "https://cdn/Show.S01E01.mkv"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(
        downloader,
        "settings",
        dataclasses.replace(downloader.settings, tv_dir=tmp_path, movies_dir=tmp_path, download_dir=tmp_path),
    )
    monkeypatch.setattr(downloader, "queue", JobQueue())

    async def _noop_download(job_id: str) -> None:
        return None

    monkeypatch.setattr(downloader, "_run_download", _noop_download)
    return TestClient(app)


@pytest.mark.parametrize("url", BAD_URLS)
def test_download_rejects_bad_url(client, url):
    resp = client.post("/api/download", json={"title": "Show", "url": url, "kind": "series"})
    assert resp.status_code == 400
    assert "series-pack" in resp.json()["detail"]
    assert downloader.queue.list() == []


@pytest.mark.parametrize("url", BAD_URLS)
def test_series_pack_rejects_when_no_episode_is_usable(client, url):
    resp = client.post("/api/download/series-pack", json={"title": "Show", "season": "1", "episodes": [{"url": url}]})
    assert resp.status_code == 400
    assert downloader.queue.list() == []


def test_series_pack_drops_bad_episode_and_trims_good_one(client):
    episodes = [{"episode": "1", "url": f" {GOOD}\n"}, {"episode": "2", "url": ""}]
    resp = client.post("/api/download/series-pack", json={"title": "Show", "season": "1", "episodes": episodes})
    assert resp.status_code == 200
    assert [j.url for j in downloader.queue.list()] == [GOOD]


def test_download_trims_url(client):
    resp = client.post("/api/download", json={"title": "Show", "url": f" {GOOD} "})
    assert resp.status_code == 200
    assert [j.url for j in downloader.queue.list()] == [GOOD]

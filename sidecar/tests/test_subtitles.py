"""Subtitles from SubSource, saved beside finished downloads."""

import dataclasses
import io
import zipfile
from pathlib import Path

import downloader
import httpx
import pytest
import subtitles
from config import load_settings
from job_queue import JobQueue
from subtitles import MediaInfo

MOVIE = MediaInfo("Film", "2020", "movie")
EPISODE = MediaInfo("MobLand", "2025", "series", 1, 2)


def srt(line: str) -> str:
    return f"1\r\n00:00:01,000 --> 00:00:02,000\r\n{line}\r\n"


def zipped(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(name, content)
    return buf.getvalue()


class FakeSubSource:
    def __init__(self):
        self.titles: list[dict] = []
        self.uploads: list[dict] = []
        self.archives: dict[int, bytes] = {}
        self.requests: list[httpx.Request] = []
        self.override = None

    def add(self, sub_id: int, release: str, archive: bytes, **extra) -> None:
        self.uploads.append({"subtitleId": sub_id, "releaseInfo": [release], **extra})
        self.archives[sub_id] = archive

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.override and (resp := self.override(request)):
            return resp
        path = request.url.path.removeprefix("/api/v1")
        if path == "/movies/search":
            return httpx.Response(200, json={"success": True, "data": self.titles})
        if path == "/subtitles":
            language = request.url.params["language"]
            data = [u for u in self.uploads if u.get("language", "farsi_persian") == language]
            return httpx.Response(200, json={"success": True, "data": data})
        return httpx.Response(200, content=self.archives[int(path.split("/")[2])])


@pytest.fixture
def api(monkeypatch):
    fake = FakeSubSource()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        subtitles.httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(fake), **kw)
    )
    monkeypatch.setattr(subtitles, "settings", dataclasses.replace(subtitles.settings, subsource_api_key="k", subtitle_languages=("fa",)))
    return fake


def movie(api):
    api.titles = [{"title": "Film", "releaseYear": 2020, "movieId": 7}]


def show(api):
    api.titles = [{"title": "MobLand", "releaseYear": 2025, "movieId": 9}]


async def test_movie_subtitle_is_named_after_the_video(api, tmp_path):
    movie(api)
    api.add(1, "Film.2020.1080p.WEB-DL", zipped({"x.srt": srt("سلام")}))

    assert await subtitles.fetch(tmp_path / "Film.2020.1080p.mkv", MOVIE) == {"fa": "downloaded"}

    assert [p.name for p in tmp_path.iterdir()] == ["Film.2020.1080p.fa.srt"]
    assert (tmp_path / "Film.2020.1080p.fa.srt").read_bytes().decode("utf-8") == srt("سلام")
    assert all(r.headers["X-API-Key"] == "k" for r in api.requests)
    params = api.requests[1].url.params
    assert (params["movieId"], params["language"]) == ("7", "farsi_persian")


@pytest.mark.parametrize("encoding", ["cp1256", "utf-16", "utf-8-sig"])
async def test_other_encodings_become_utf8(api, tmp_path, encoding):
    movie(api)
    api.add(1, "Film", zipped({"x.srt": srt("سلام دنيا").encode(encoding)}))

    assert await subtitles.fetch(tmp_path / "Film.mkv", MOVIE) == {"fa": "downloaded"}
    assert (tmp_path / "Film.fa.srt").read_bytes().decode("utf-8") == srt("سلام دنيا")


async def test_prefers_upload_from_the_same_source(api, tmp_path):
    movie(api)
    api.add(1, "Film.2020.1080p.WEB-DL.x264", zipped({"x.srt": srt("وب")}))
    api.add(2, "Film.2020.BluRay", zipped({"x.srt": srt("بلوری")}))

    await subtitles.fetch(tmp_path / "Film.2020.1080p.BluRay.x264.mkv", MOVIE)
    assert "بلوری" in (tmp_path / "Film.2020.1080p.BluRay.x264.fa.srt").read_text("utf-8")


async def test_falls_through_unusable_uploads(api, tmp_path):
    movie(api)
    api.add(1, "Film", b"Rar!\x1a\x07\x01\x00")
    api.add(2, "Film", zipped({"x.srt": srt("English only")}))
    api.add(3, "Film", zipped({"x.ass": "[Script Info]"}))
    api.add(4, "Film", zipped({"en.srt": srt("Hello"), "fa.srt": srt("سلام")}))

    assert await subtitles.fetch(tmp_path / "Film.mkv", MOVIE) == {"fa": "downloaded"}
    assert "سلام" in (tmp_path / "Film.fa.srt").read_text("utf-8")


@pytest.mark.parametrize(
    "names",
    [("MobLand.S01E01.srt", "MobLand.S01E02.srt"), ("01.srt", "02.srt"), ("Episode 1.srt", "Episode 2.srt")],
)
async def test_season_pack_yields_the_right_episode(api, tmp_path, names):
    show(api)
    api.add(1, "MobLand.S01.1080p.WEB-DL", zipped({names[0]: srt("یک"), names[1]: srt("دو")}))

    assert await subtitles.fetch(tmp_path / "MobLand.S01E02.mkv", EPISODE) == {"fa": "downloaded"}
    assert "دو" in (tmp_path / "MobLand.S01E02.fa.srt").read_text("utf-8")
    params = api.requests[1].url.params
    assert (params["seasonNumber"], params["episodeNumber"]) == ("1", "2")


@pytest.mark.parametrize(
    ("release", "name"),
    [
        ("MobLand.S01E03.WEB-DL", "x.srt"),  # upload for another episode
        ("MobLand.S02.WEB-DL", "MobLand.E02.srt"),  # another season
        ("MobLand.S01.WEB-DL", "MobLand.S01E03.srt"),  # pack lacks this episode
        ("MobLand.S01.WEB-DL", "x.srt"),  # can't tell which episode
        ("MobLand", "x.srt"),
    ],
)
async def test_never_uses_another_episodes_subtitle(api, tmp_path, release, name):
    show(api)
    api.add(1, release, zipped({name: srt("سلام")}))

    assert await subtitles.fetch(tmp_path / "MobLand.S01E02.mkv", EPISODE) == {"fa": "not_found"}
    assert list(tmp_path.iterdir()) == []


async def test_single_episode_upload_with_unnumbered_file(api, tmp_path):
    show(api)
    api.add(1, "MobLand.S01E02.WEB-DL", zipped({"persian.srt": srt("سلام")}))
    assert await subtitles.fetch(tmp_path / "MobLand.S01E02.mkv", EPISODE) == {"fa": "downloaded"}


@pytest.mark.parametrize(
    ("media", "season", "result", "matches"),
    [
        (MOVIE, None, {"title": "Film", "releaseYear": 2021}, True),
        (MOVIE, None, {"title": "Film", "releaseYear": 1999}, False),
        (MOVIE, None, {"title": "Film Two", "releaseYear": 2020}, False),
        (MOVIE, None, {"title": "Film", "releaseYear": 2020, "type": "series"}, False),
        (EPISODE, 3, {"title": "MobLand - Third Season", "releaseYear": 2028}, True),
        (EPISODE, 3, {"title": "MobLand", "releaseYear": 2025, "season": 1}, False),
        (EPISODE, 1, {"title": "MobLand", "releaseYear": 2001}, False),
        (MediaInfo("Tom & Jerry's: Film", None, "movie"), None, {"title": "Tom and Jerrys Film"}, True),
    ],
)
def test_title_matching(media, season, result, matches):
    assert (subtitles._pick_title([{"movieId": 5, **result}], media, season) == 5) is matches


async def test_same_title_prefers_the_right_year(api, tmp_path):
    results = [{"title": "Film", "releaseYear": y, "movieId": y} for y in (2021, 2020)]
    assert subtitles._pick_title(results, MOVIE, None) == 2020


async def test_off_without_api_key(api, tmp_path, monkeypatch):
    monkeypatch.setattr(subtitles, "settings", dataclasses.replace(subtitles.settings, subsource_api_key=""))
    assert await subtitles.fetch(tmp_path / "Film.mkv", MOVIE) is None
    assert api.requests == []


async def test_keeps_existing_subtitle(api, tmp_path):
    (tmp_path / "Film.fa.srt").write_text("mine")
    assert await subtitles.fetch(tmp_path / "Film.mkv", MOVIE) == {"fa": "exists"}
    assert (tmp_path / "Film.fa.srt").read_text() == "mine"
    assert api.requests == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": "bad key"}),
        httpx.Response(500),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json={"success": False}),
        httpx.Response(429, json={"retryAfter": 3600}),
    ],
)
async def test_api_errors_are_reported_not_raised(api, tmp_path, response):
    api.override = lambda _: response
    assert await subtitles.fetch(tmp_path / "Film.mkv", MOVIE) == {"fa": "failed"}


async def test_waits_out_a_short_rate_limit(api, tmp_path, monkeypatch):
    movie(api)
    api.add(1, "Film", zipped({"x.srt": srt("سلام")}))
    api.override = lambda _: httpx.Response(429, json={"retryAfter": 7}) if len(api.requests) == 1 else None
    waits = []

    async def _sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(subtitles.asyncio, "sleep", _sleep)
    assert await subtitles.fetch(tmp_path / "Film.mkv", MOVIE) == {"fa": "downloaded"}
    assert waits == [7]


@pytest.mark.parametrize("completed", [True, False])
async def test_download_fetches_subtitle_before_library_refresh(tmp_path, monkeypatch, completed):
    calls = []

    async def _download(_):
        return completed

    async def _fetch(video: Path, media: MediaInfo):
        calls.append((video.name, media))
        return {"fa": "downloaded"}

    async def _refresh():
        calls.append("refresh")

    monkeypatch.setattr(downloader, "queue", JobQueue())
    monkeypatch.setattr(downloader, "settings", dataclasses.replace(downloader.settings, tv_dir=tmp_path))
    monkeypatch.setattr(downloader, "_download", _download)
    monkeypatch.setattr(downloader.subtitles, "fetch", _fetch)
    monkeypatch.setattr(downloader.jellyfin, "refresh_library", _refresh)

    (job_id,), _ = await downloader.enqueue_series_pack(
        "MobLand", "2025", "1", [{"url": "https://cdn/MobLand.S01E02.mkv", "episode": "2"}]
    )
    await downloader._tasks[job_id]

    assert calls == ([("MobLand.S01E02.mkv", EPISODE), "refresh"] if completed else [])
    assert downloader.queue.get(job_id).to_dict()["subtitles"] == ({"fa": "downloaded"} if completed else None)


def languages(monkeypatch, *codes):
    monkeypatch.setattr(subtitles, "settings", dataclasses.replace(subtitles.settings, subtitle_languages=codes))


async def test_saves_one_file_per_language(api, tmp_path, monkeypatch):
    languages(monkeypatch, "fa", "en", "nl")
    movie(api)
    api.add(1, "Film", zipped({"x.srt": srt("سلام")}))
    api.add(2, "Film", zipped({"x.srt": srt("Hello")}), language="english")
    api.add(3, "Film", zipped({"x.srt": srt("Één café").encode("cp1252")}), language="dutch")

    result = await subtitles.fetch(tmp_path / "Film.mkv", MOVIE)

    assert result == {"fa": "downloaded", "en": "downloaded", "nl": "downloaded"}
    saved = {p.name: p.read_bytes().decode("utf-8") for p in tmp_path.iterdir()}
    assert saved == {"Film.fa.srt": srt("سلام"), "Film.en.srt": srt("Hello"), "Film.nl.srt": srt("Één café")}
    assert [r.url.path for r in api.requests].count("/api/v1/movies/search") == 1


async def test_one_language_failing_keeps_the_others(api, tmp_path, monkeypatch):
    languages(monkeypatch, "fa", "en", "nl")
    movie(api)
    api.add(2, "Film", zipped({"x.srt": srt("Hello")}), language="english")
    api.override = lambda r: httpx.Response(500) if r.url.params.get("language") == "farsi_persian" else None

    result = await subtitles.fetch(tmp_path / "Film.mkv", MOVIE)

    assert result == {"fa": "failed", "en": "downloaded", "nl": "not_found"}
    assert [p.name for p in tmp_path.iterdir()] == ["Film.en.srt"]


async def test_picks_the_language_from_a_mixed_archive(api, tmp_path, monkeypatch):
    languages(monkeypatch, "nl")
    movie(api)
    api.add(1, "Film", zipped({"Film.en.srt": srt("Hello"), "Film.nl.srt": srt("Hallo")}), language="dutch")

    await subtitles.fetch(tmp_path / "Film.mkv", MOVIE)
    assert (tmp_path / "Film.nl.srt").read_bytes().decode("utf-8") == srt("Hallo")


def test_language_codes_are_cleaned_up():
    assert subtitles._wanted_languages(["FA", "en", "en", "pt_br", "xx"]) == ["fa", "en", "pt-BR"]


@pytest.mark.parametrize(
    ("value", "expected"), [(None, ("fa",)), ("fa, en,nl", ("fa", "en", "nl")), (" , ", ())]
)
def test_subtitle_languages_setting(monkeypatch, value, expected):
    monkeypatch.delenv("SUBTITLE_LANGUAGES", raising=False)
    if value is not None:
        monkeypatch.setenv("SUBTITLE_LANGUAGES", value)
    assert load_settings().subtitle_languages == expected


@pytest.mark.parametrize("code", subtitles.LANGUAGES)
def test_language_encodings_exist(code):
    assert b"".decode(subtitles.LANGUAGES[code].encoding) == ""


async def test_malformed_api_key_does_not_raise(api, tmp_path, monkeypatch):
    monkeypatch.setattr(subtitles, "settings", dataclasses.replace(subtitles.settings, subsource_api_key="کلید"))
    assert await subtitles.fetch(tmp_path / "Film.mkv", MOVIE) == {"fa": "failed"}

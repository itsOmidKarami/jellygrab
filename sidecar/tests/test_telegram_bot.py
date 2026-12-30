"""The Telegram bot, driven through a fake Telegram and the real API functions."""

import asyncio
import dataclasses
import json
import logging

import downloader
import httpx
import main
import pytest
import telegram_bot
from config import load_settings
from job_queue import JobQueue, JobStatus
from scrapers.nama.scraper import DownloadOption, SearchResult
from subtitles import MediaInfo

ME = 42
TOKEN = "123:secret"


class FakeTelegram:
    """Records calls and keeps the bot's messages as the user would see them."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.messages: dict[int, dict] = {}
        self.override = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # like a real request, lets other tasks run
        return await self.respond(request)

    async def respond(self, request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        params = json.loads(request.content)
        self.calls.append((method, params))
        if self.override and (resp := self.override(method, params)):
            return resp
        result: object = True
        if method in ("sendMessage", "editMessageText"):
            message_id = params.get("message_id") or len(self.messages) + 1
            self.messages[message_id] = params
            result = {"message_id": message_id}
            assert 0 < len(params["text"]) <= 4096
            for row in params["reply_markup"]["inline_keyboard"]:
                for button in row:
                    assert 0 < len(button["callback_data"].encode()) <= 64
        return httpx.Response(200, json={"ok": True, "result": result})

    @property
    def last(self) -> dict:
        return self.messages[max(self.messages)]

    @property
    def text(self) -> str:
        return self.last["text"]

    @property
    def buttons(self) -> dict[str, str]:
        return {b["text"]: b["callback_data"] for row in self.last["reply_markup"]["inline_keyboard"] for b in row}


class Chat:
    def __init__(self, telegram, bot):
        self.telegram, self.bot = telegram, bot

    async def say(self, text, user=ME, chat_type="private"):
        message = {"from": {"id": user}, "chat": {"id": user, "type": chat_type}, "text": text}
        await self.bot.handle({"update_id": 1, "message": message})

    async def press(self, data, user=ME):
        message = {"message_id": max(self.telegram.messages), "chat": {"id": user}}
        query = {"id": "cb", "from": {"id": user}, "message": message, "data": data}
        await self.bot.handle({"update_id": 1, "callback_query": query})

    async def tap(self, label):
        (data,) = [d for text, d in self.telegram.buttons.items() if label in text]
        await self.press(data)


def pack(season, quality, episodes=2):
    links = [{"episode": str(n), "url": f"https://cdn/Show.S0{season}E0{n}.mkv"} for n in range(1, episodes + 1)]
    return DownloadOption(quality=quality, url="", size="1 GB", season=season, episodes=links)


@pytest.fixture
async def chat(tmp_path, monkeypatch):
    queue = JobQueue()
    monkeypatch.setattr(
        downloader, "settings", dataclasses.replace(downloader.settings, movies_dir=tmp_path, tv_dir=tmp_path)
    )
    monkeypatch.setattr(downloader, "queue", queue)
    monkeypatch.setattr(main, "queue", queue)

    async def _blocked_download(job_id):
        await asyncio.Event().wait()

    async def _search(query):
        return [
            SearchResult("Film", "2020", None, "https://site/movie/1", "movie"),
            SearchResult("Show", "2024", None, "https://site/series/2", "series"),
        ]

    async def _options(url):
        if "/movie/" in url:
            return [
                DownloadOption("1080p", "https://cdn/Film.1080p.mkv", size="2 GB", encoder="PSA", tags=["HDR"]),
                DownloadOption("720p", "https://cdn/Film.720p.mkv"),
            ]
        return [pack("2", "1080p"), pack("1", "1080p"), pack("1", "720p")]

    async def _library(title):
        return [{"Name": "Film", "ProductionYear": 2020}] if title == "Film" else []

    monkeypatch.setattr(downloader, "_download", _blocked_download)
    monkeypatch.setattr(main.scraper, "search", _search)
    monkeypatch.setattr(main.scraper, "get_download_options", _options)
    monkeypatch.setattr(main.jellyfin, "search_library", _library)

    telegram = FakeTelegram()
    async with httpx.AsyncClient(transport=httpx.MockTransport(telegram)) as client:
        yield Chat(telegram, telegram_bot.Bot(client, TOKEN, frozenset({ME}), main._bot_backend()))
    for task in list(downloader._tasks.values()):
        task.cancel()
    await asyncio.gather(*downloader._tasks.values(), return_exceptions=True)


def jobs():
    return sorted(downloader.queue.list(), key=lambda j: j.target_path)


async def test_movie_from_search_to_queue(chat, tmp_path):
    await chat.say("film")
    assert list(chat.telegram.buttons) == ["🎬 Film (2020) ✅", "📺 Show (2024)"]

    await chat.tap("Film")
    assert "1. 1080p · 2 GB | PSA | HDR" in chat.telegram.text
    await chat.tap("1080p")

    assert "Queued" in chat.telegram.text
    (job,) = jobs()
    assert job.target_path == str(tmp_path / "Film (2020)" / "Film.1080p.mkv")
    assert (job.media.kind, job.media.year) == ("movie", "2020")

    await chat.tap("Show queue")
    assert "Film" in chat.telegram.text and "queued" in chat.telegram.text


async def test_series_is_picked_by_season(chat, tmp_path):
    await chat.say("show")
    await chat.tap("Show")
    assert list(chat.telegram.buttons) == ["Season 01", "Season 02", "« Results"]

    await chat.tap("Season 01")
    assert "Season 01 · 2 episodes" in chat.telegram.text
    await chat.tap("Seasons")
    await chat.tap("Season 01")
    await chat.tap("720p")

    assert "Queued 2 of 2 episodes" in chat.telegram.text
    folder = tmp_path / "Show (2024)" / "Season 01"
    assert [j.target_path for j in jobs()] == [str(folder / f"Show.S01E0{n}.mkv") for n in (1, 2)]


async def test_double_tap_queues_once(chat):
    await chat.say("film")
    await chat.tap("Film")
    data = next(d for t, d in chat.telegram.buttons.items() if "1080p" in t)
    await asyncio.gather(chat.press(data), chat.press(data))
    assert len(jobs()) == 1


async def test_cancel_and_clear_from_queue(chat):
    await chat.say("film")
    await chat.tap("Film")
    await chat.tap("1080p")
    await chat.say("/queue")
    await chat.tap("Cancel Film")
    assert "cancelled" in chat.telegram.text
    assert jobs()[0].state == "cancelled"

    await chat.tap("Clear finished")
    assert chat.telegram.text == "No downloads yet."
    assert jobs() == []


@pytest.mark.parametrize("data", ["c:{job}:0", "x", "q:0"])
async def test_strangers_cannot_press_buttons(chat, data):
    await chat.say("film")
    await chat.tap("Film")
    await chat.tap("1080p")
    shown = dict(chat.telegram.messages)

    await chat.press(data.format(job=jobs()[0].id), user=666)

    assert chat.telegram.messages == shown
    assert jobs()[0].state in ("queued", "downloading")


async def test_strangers_only_learn_their_id(chat, monkeypatch):
    async def _fail(_):
        raise AssertionError("searched for a stranger")

    monkeypatch.setattr(main.scraper, "search", _fail)
    await chat.say("film", user=666)
    assert "666" in chat.telegram.text
    assert "private" in chat.telegram.text


async def test_ignores_groups(chat):
    await chat.say("film", chat_type="group")
    assert chat.telegram.calls == []


async def test_expired_search(chat, monkeypatch):
    await chat.say("film")
    monkeypatch.setattr(telegram_bot, "SEARCH_TTL_SEC", -1)
    await chat.tap("Film")
    assert "expired" in chat.telegram.text


async def test_errors_are_shown_with_retry(chat, monkeypatch):
    async def _fail(_):
        raise RuntimeError("site is down")

    works = main.scraper.get_download_options
    await chat.say("film")
    monkeypatch.setattr(main.scraper, "get_download_options", _fail)
    await chat.tap("Film")
    assert "site is down" in chat.telegram.text
    monkeypatch.setattr(main.scraper, "get_download_options", works)
    await chat.tap("Retry")
    assert "1080p" in chat.telegram.text

    monkeypatch.setattr(main.scraper, "search", _fail)
    await chat.say("other")
    assert "Search failed: site is down" in chat.telegram.text


async def test_long_lists_are_paged(chat, monkeypatch):
    async def _search(_):
        return [SearchResult(f"Film {n}", None, None, "https://site/movie/1", "movie") for n in range(20)]

    monkeypatch.setattr(main.scraper, "search", _search)
    await chat.say("film")
    assert "page 1 of 3" in chat.telegram.text
    await chat.tap("Next")
    await chat.tap("Next")
    assert [t for t in chat.telegram.buttons if "Film" in t] == [f"🎬 Film {n}" for n in range(16, 20)]
    await chat.tap("Film 19")
    await chat.tap("Results")
    assert "page 3 of 3" in chat.telegram.text


def job(**fields):
    base = {"id": "a", "title": "T", "state": "queued", "bytes_downloaded": 0, "bytes_total": None}
    now = telegram_bot.time.time()
    return base | {"progress": 0.0, "error": None, "created_at": now, "updated_at": now} | fields


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"state": "downloading", "bytes_downloaded": 512, "bytes_total": 1024, "progress": 0.5}, "50% · 512.0 B / 1.0 KB"),
        ({"state": "downloading", "updated_at": 0}, "stalled"),
        ({"state": "failed", "error": "HTTP 403"}, "HTTP 403"),
        ({"state": "completed", "bytes_downloaded": 3 * 1024**3}, "3.0 GB"),
    ],
)
def test_job_details(fields, expected):
    assert expected in telegram_bot._job_text(job(**fields))


def test_queue_order():
    states = [("done", "completed", 1), ("wait2", "queued", 3), ("wait1", "queued", 2), ("run", "downloading", 4)]
    text, _ = telegram_bot._queue_view([job(title=t, state=s, created_at=c) for t, s, c in states], 0)
    assert text.index("run") < text.index("wait1") < text.index("wait2") < text.index("done")


async def test_refresh_without_changes_is_harmless(chat, caplog):
    await chat.say("/queue")
    error = {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"}
    chat.telegram.override = lambda m, _: httpx.Response(400, json=error) if m == "editMessageText" else None
    telegram_bot.log.addHandler(caplog.handler)
    try:
        await chat.tap("Refresh")
    finally:
        telegram_bot.log.removeHandler(caplog.handler)
    assert caplog.records == []


async def _poll(chat, monkeypatch, caplog, override):
    waits = []
    real_sleep = asyncio.sleep

    async def _sleep(seconds):
        waits.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(telegram_bot.asyncio, "sleep", _sleep)
    chat.telegram.override = override
    telegram_bot.log.addHandler(caplog.handler)
    try:
        with caplog.at_level(logging.INFO, logger="jellygrab.telegram"):
            await asyncio.wait_for(chat.bot.poll(), 5)
    finally:
        telegram_bot.log.removeHandler(caplog.handler)
    return waits


async def test_polling_survives_outages_and_confirms_updates(chat, monkeypatch, caplog):
    offsets = []

    def _telegram(method, params):
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"username": "bot"}})
        if method != "getUpdates":
            return None
        offsets.append(params["offset"])
        if len(offsets) == 1:
            raise httpx.ConnectError(f"no route to /bot{TOKEN}/getUpdates")
        if len(offsets) == 2:
            message = {"from": {"id": ME}, "chat": {"id": ME, "type": "private"}, "text": "/help"}
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 7, "message": message}]})
        if len(offsets) == 3:
            return httpx.Response(429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 9}})
        return httpx.Response(401, json={"ok": False, "error_code": 401, "description": "Unauthorized"})

    waits = await _poll(chat, monkeypatch, caplog, _telegram)

    assert offsets == [0, 0, 8, 8]
    assert [w for w in waits if w] == [1, 9]
    assert "Send me the name" in chat.telegram.text
    assert TOKEN not in caplog.text
    assert "rejected TELEGRAM_BOT_TOKEN" in caplog.text


async def test_off_without_token(monkeypatch):
    monkeypatch.setattr(telegram_bot, "settings", dataclasses.replace(telegram_bot.settings, telegram_bot_token=""))
    await asyncio.wait_for(telegram_bot.run(main._bot_backend()), 1)


def test_allowed_users_setting(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", " 42, @me,7 ,")
    assert telegram_bot._allowed_ids(load_settings().telegram_allowed_users) == {42, 7}


async def test_sidecar_starts_and_stops_with_the_bot(monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def _run(_):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def _noop():
        return None

    monkeypatch.setattr(main.telegram_bot, "run", _run)
    monkeypatch.setattr(main, "_ensure_cookies_file", lambda: None)
    monkeypatch.setattr(main.scraper, "startup", _noop)
    monkeypatch.setattr(main.scraper, "shutdown", _noop)
    async with main.lifespan(main.app):
        await asyncio.wait_for(started.wait(), 1)
    assert stopped.is_set()


# ---- finished downloads ----


@pytest.fixture
async def finishing(chat, monkeypatch):
    """Downloads end at once: `outcome[file name]` is an error, or the subtitle results."""
    outcome = {}

    async def _download(job_id):
        job = downloader.queue.get(job_id)
        result = outcome.get(job.target_path.replace("\\", "/").rsplit("/", 1)[-1])
        if isinstance(result, str):
            await downloader.queue.update(job_id, state="failed", error=result)
            return False
        await downloader.queue.update(job_id, state="completed", bytes_downloaded=1024**3)
        await downloader.queue.clear_finished()  # clearing the list must not lose the results
        return True

    async def _fetch(video, media):
        return outcome.get(video.name)

    async def _refresh():
        return None

    monkeypatch.setattr(downloader, "_download", _download)
    monkeypatch.setattr(downloader.subtitles, "fetch", _fetch)
    monkeypatch.setattr(downloader.jellyfin, "refresh_library", _refresh)
    monkeypatch.setattr(downloader, "batch_listeners", [chat.bot.on_finished])
    notifier = asyncio.create_task(chat.bot.notify())
    yield outcome
    notifier.cancel()


async def announcements(chat, count=1):
    def found():
        return [
            (p["chat_id"], p["text"])
            for m, p in chat.telegram.calls
            if m == "sendMessage" and ("download" in p["text"]) and "Send me" not in p["text"]
        ]

    async with asyncio.timeout(3):
        while len(found()) < count:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)  # would any more arrive?
    assert len(found()) == count
    return found()


async def test_announces_movie_with_each_language(chat, finishing):
    finishing["Film.1080p.mkv"] = {"fa": "downloaded", "en": "not_found", "nl": "failed"}
    await chat.say("film")
    await chat.tap("Film")
    await chat.tap("1080p")

    ((chat_id, text),) = await announcements(chat)
    assert chat_id == ME
    assert text == (
        "✅ Film (2020) has finished downloading\n1.0 GB\n\n"
        "Subtitles:\n✅ Persian\n❌ English: not found\n⚠️ Dutch: lookup failed"
    )


async def test_announces_season_once(chat, finishing):
    finishing["Show.S01E01.mkv"] = {"fa": "downloaded", "en": "exists", "nl": "not_found"}
    finishing["Show.S01E02.mkv"] = {"fa": "downloaded", "en": "not_found", "nl": "failed"}
    await chat.say("show")
    await chat.tap("Show")
    await chat.tap("Season 01")
    await chat.tap("1080p")

    ((_, text),) = await announcements(chat)
    assert text == (
        "✅ Show (2024) · Season 01\n2 of 2 episodes downloaded · 2.0 GB\n\n"
        "Subtitles:\n✅ Persian: all 2\n⚠️ English: 1 of 2, not found: E02\n"
        "❌ Dutch: 0 of 2, not found: E01, lookup failed: E02"
    )


async def test_announces_failures(chat, finishing):
    finishing["Show.S01E02.mkv"] = "HTTP 403"
    finishing["Film.720p.mkv"] = "HTTP 500"
    await chat.say("show")
    await chat.tap("Show")
    await chat.tap("Season 01")
    await chat.tap("1080p")
    ((_, season),) = await announcements(chat)
    assert season == "⚠️ Show (2024) · Season 01\n1 of 2 episodes downloaded · 1.0 GB\nFailed: E02\nHTTP 403"

    await chat.say("film")
    await chat.tap("Film")
    await chat.tap("720p")
    _, (_, movie) = await announcements(chat, 2)
    assert movie == "❌ Film (2020) failed to download\nHTTP 500"


async def test_website_downloads_go_to_every_allowed_user(chat, finishing):
    chat.bot._allowed = frozenset({ME, 43})
    await main.api_download(main.DownloadRequest(title="Film", url="https://cdn/F.mkv", kind="movie"))
    assert {chat_id for chat_id, _ in await announcements(chat, 2)} == {ME, 43}


async def test_bot_downloads_go_only_to_who_asked(chat, finishing):
    chat.bot._allowed = frozenset({ME, 43})
    await chat.say("film", user=43)
    data = next(iter(chat.telegram.buttons.values()))
    await chat.press(data, user=43)
    await chat.press(next(iter(chat.telegram.buttons.values())), user=43)
    assert [chat_id for chat_id, _ in await announcements(chat)] == [43]


def test_cancelled_downloads_are_not_announced():
    jobs = [
        JobStatus(str(n), f"Show S01E0{n}", "u", "t", state, media=MediaInfo("Show", None, "series", 1, n))
        for n, state in ((1, "cancelled"), (2, "cancelled"))
    ]
    assert telegram_bot._finished_text(downloader.Batch(jobs)) is None
    jobs[0].state = "completed"
    assert "Cancelled: E02" in telegram_bot._finished_text(downloader.Batch(jobs))


async def test_announcement_survives_an_outage(chat, monkeypatch):
    attempts = []

    async def _sleep(seconds):
        attempts.append(seconds)

    def _down(method, params):
        if len(attempts) < 2:
            raise httpx.ConnectError("down")

    monkeypatch.setattr(telegram_bot.asyncio, "sleep", _sleep)
    chat.telegram.override = _down
    # The fake Telegram sleeps too (0s); only count real waits.
    monkeypatch.setattr(FakeTelegram, "__call__", FakeTelegram.respond)
    await chat.bot._deliver(ME, "done")
    assert attempts == [5, 10]
    assert chat.telegram.text == "done"


async def test_notifies_only_while_the_bot_runs(monkeypatch):
    async def _poll(self):
        assert telegram_bot.batch_listeners == [self.on_finished]

    settings = dataclasses.replace(telegram_bot.settings, telegram_bot_token="t", telegram_allowed_users=("42",))
    monkeypatch.setattr(telegram_bot, "settings", settings)
    monkeypatch.setattr(telegram_bot.Bot, "poll", _poll)
    await telegram_bot.run(main._bot_backend())
    assert telegram_bot.batch_listeners == []

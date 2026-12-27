import asyncio
import array
import io
import json
import logging
import os
import platform
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot as bot_module  # noqa: E402

# autouse fixture 가 fake 로 바꾸기 전의 진짜 프로세스 생성 함수 (spawn 단위 테스트용)
_ORIGINAL_SPAWN_YTDLP_PIPE_PROCESS = bot_module.spawn_ytdlp_pipe_process


# ---------------------------------------------------------------------------
# 테스트용 가짜 객체
# ---------------------------------------------------------------------------
# 48kHz × 2ch × 2bytes × 20ms = 3840바이트 (discord.py Opus 프레임 한 개)
FAKE_PCM_FRAME = b"\x10" * 3840


class FakeUser:
    def __init__(self, name: str = "tester") -> None:
        self.id = 1
        self.display_name = name
        self.dm_sent = []
        self.dm_error = None

    async def send(self, content=None, **kwargs):
        if self.dm_error is not None:
            raise self.dm_error
        self.dm_sent.append({"content": content, **kwargs})
        return None


class FakeVoiceClient:
    def __init__(self) -> None:
        self.connected = True
        self.playing = False
        self.paused = False
        self.channel = None
        self.source = None
        self.played = []
        self.stop_calls = 0
        self.disconnect_calls = 0

    def is_connected(self) -> bool:
        return self.connected

    def is_playing(self) -> bool:
        return self.playing

    def is_paused(self) -> bool:
        return self.paused

    def play(self, source, after=None) -> None:
        self.source = source
        self.played.append({"source": source, "after": after})
        self.playing = True
        self.paused = False

    def stop(self) -> None:
        self.stop_calls += 1
        self.source = None
        self.playing = False
        self.paused = False

    def pause(self) -> None:
        self.playing = False
        self.paused = True

    def resume(self) -> None:
        self.paused = False
        self.playing = True

    async def disconnect(self, force: bool = False) -> None:
        self.disconnect_calls += 1
        self.connected = False


class FakeGuild:
    def __init__(self, guild_id: int, vc: FakeVoiceClient) -> None:
        self.id = guild_id
        self.voice_client = vc


class FakeChannel:
    def __init__(self, channel_id: int = 777) -> None:
        self.id = channel_id
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append({"content": content, **kwargs})
        return FakeMessage(message_id=5000 + len(self.sent))


class FakeContext:
    def __init__(self, guild: FakeGuild, channel=None, interaction=None) -> None:
        self.guild = guild
        self.author = FakeUser()
        self.channel = channel
        self.interaction = interaction
        self.sent = []
        self.defer_calls = 0
        self.defer_error = None
        self.send_error = None

    async def defer(self, *, ephemeral: bool = False) -> None:
        self.defer_calls += 1
        if self.defer_error is not None:
            raise self.defer_error

    async def send(self, *args, **kwargs) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((args, kwargs))


class FakeReactableMessage:
    """?재생 이모지 반응이 달리지 않는지 확인하는 테스트용 메시지."""

    def __init__(self, error=None) -> None:
        self.reactions = []
        self.reaction_calls = 0
        self.error = error

    async def add_reaction(self, emoji) -> None:
        self.reaction_calls += 1
        if self.error is not None:
            raise self.error
        self.reactions.append(str(emoji))


class FakeFFmpegPCMAudio(discord.AudioSource):
    """FFmpegPCMAudio 대신 쓰는 가짜 소스.

    기본으로 20ms PCM 프레임 64개(1.28초)를 바로 내놓아 파이프 선버퍼(60프레임)가
    정상적으로 채워지게 한다. `frames=[]` 로 만들면 즉시 EOF(파이프 시작 실패)다.
    """

    def __init__(
        self,
        source,
        *,
        executable: str = "ffmpeg",
        pipe: bool = False,
        stderr=None,
        before_options=None,
        options=None,
        frames=None,
    ) -> None:
        self.source = source
        self.executable = executable
        self.pipe = pipe
        self.stderr = stderr
        self.before_options = before_options
        self.options = options
        self.cleanup_calls = 0
        if frames is None:
            frames = [FAKE_PCM_FRAME] * 64
        self.frames = deque(frames)
        self.read_calls = 0

    def read(self) -> bytes:
        self.read_calls += 1
        if self.frames:
            return self.frames.popleft()
        return b""

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self.cleanup_calls += 1


class FakePipeProcess:
    """yt-dlp 파이프 서브프로세스를 대신하는 가짜 프로세스."""

    def __init__(self, command) -> None:
        self.command = list(command)
        self.pid = 424242
        self.stdout = io.BytesIO(b"fake-audio-stream")
        self.stdin = None
        self.stderr = None
        self.returncode = None
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_calls = []

    def poll(self):
        return self.returncode

    def terminate(self) -> None:
        self.terminate_calls += 1
        self.returncode = -15

    def kill(self) -> None:
        self.kill_calls += 1
        self.returncode = -9

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


@pytest.fixture(autouse=True)
def fake_ytdlp_pipe_process(monkeypatch):
    """테스트 중 실제 yt-dlp 서브프로세스를 띄우지 않도록 가짜 프로세스로 바꾼다."""
    processes = []

    def fake_spawn(command):
        process = FakePipeProcess(command)
        processes.append(process)
        return process

    monkeypatch.setattr(bot_module, "spawn_ytdlp_pipe_process", fake_spawn)
    return processes


@pytest.fixture(autouse=True)
def reset_player_client_memory():
    """기억해 둔 player_client·직통 스트림·검색 캐시 모듈 상태가 테스트 사이에 새지 않도록 초기화한다."""
    bot_module.reset_player_client_memory()
    bot_module.clear_direct_stream_cache()
    bot_module.clear_search_cache()
    yield
    bot_module.reset_player_client_memory()
    bot_module.clear_direct_stream_cache()
    bot_module.clear_search_cache()


class FakeInteractionResponse:
    def __init__(self) -> None:
        self.edited = []
        self.messages = []
        self.deferred = []
        self._done = False
        self.defer_error = None

    def is_done(self) -> bool:
        return self._done

    async def defer(self, **kwargs) -> None:
        if self.defer_error is not None:
            raise self.defer_error
        if self._done:
            raise discord.InteractionResponded(None)
        self._done = True
        self.deferred.append(kwargs)

    async def edit_message(self, **kwargs) -> None:
        self.edited.append(kwargs)
        self._done = True

    async def send_message(self, *args, **kwargs) -> None:
        self.messages.append((args, kwargs))
        self._done = True


class FakeInteraction:
    def __init__(self, guild: FakeGuild, message=None) -> None:
        self.guild = guild
        self.user = FakeUser()
        self.message = message
        self.response = FakeInteractionResponse()
        self.channel = None
        self.edited_original = []

    async def edit_original_response(self, **kwargs) -> None:
        self.edited_original.append(kwargs)

    @property
    def followup(self):
        return self

    async def send(self, *args, **kwargs) -> None:
        self.response.messages.append((args, kwargs))


class FakeHTTPResponse:
    def __init__(self, status: int = 404, reason: str = "Not Found") -> None:
        self.status = status
        self.reason = reason


def make_expired_interaction_error() -> discord.NotFound:
    return discord.NotFound(
        FakeHTTPResponse(404, "Not Found"),
        {"code": 10062, "message": "Unknown interaction"},
    )


def make_track(**overrides) -> bot_module.Track:
    data = dict(
        title="테스트 곡",
        stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251",
        webpage_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        duration=213.0,
        requester=FakeUser(),
        uploader="테스트 채널",
        thumbnail="https://i.ytimg.com/vi/dQw4w9WgXcQ/hq.jpg",
        is_live=False,
        http_headers={
            "User-Agent": "Mozilla/5.0 test agent",
            "Accept": "*/*",
            "Accept-Language": "ko-KR,ko;q=0.9",
        },
    )
    data.update(overrides)
    return bot_module.Track(**data)


def make_pipe_track(**overrides) -> bot_module.Track:
    """직통 스트림 빠른 경로를 건너뛰고 기존 yt-dlp 파이프 경로를 타게 만드는 트랙."""
    data = dict(
        stream_url="",
        http_headers={},
        direct_attempted=True,
        deferred_to_pipe=True,
    )
    data.update(overrides)
    return make_track(**data)


def make_temp_audio(prefix_dir: Path | None = None, name: str = "audio.webm") -> Path:
    base = prefix_dir or Path(tempfile.mkdtemp(prefix=bot_module.TEMP_AUDIO_PREFIX))
    base.mkdir(parents=True, exist_ok=True)
    path = base / name
    path.write_bytes(b"fake-audio-bytes")
    return path


# ---------------------------------------------------------------------------
# YTDL_OPTIONS / DRM 폴백
# ---------------------------------------------------------------------------
def test_ytdl_options_delegate_player_client_to_ytdlp_and_keep_ipv4():
    assert bot_module.YTDL_OPTIONS["source_address"] == "0.0.0.0"
    assert bot_module.YTDL_OPTIONS["skip_download"] is True
    # tv/tv_simply 강제 지정이 DRM 오류를 유발했으므로 extractor_args를 두지 않는다
    assert "extractor_args" not in bot_module.YTDL_OPTIONS

    assert bot_module.YTDL_DRM_FALLBACK_EXTRACTOR_ARGS == {
        "youtube": {"player_client": ["android"]}
    }


def test_is_drm_download_error_matches_case_insensitively():
    assert bot_module.is_drm_download_error(
        bot_module.yt_dlp.utils.DownloadError(
            "ERROR: [youtube] dQw4w9WgXcQ: This video is DRM protected"
        )
    )
    assert bot_module.is_drm_download_error(Exception("drm"))
    assert not bot_module.is_drm_download_error(Exception("Video unavailable"))


def test_build_drm_fallback_ytdl_options_returns_independent_copy():
    original = {"source_address": "0.0.0.0", "nested": {"a": 1}}
    options = bot_module.build_drm_fallback_ytdl_options(original)

    assert options["source_address"] == "0.0.0.0"
    assert options["extractor_args"] == {"youtube": {"player_client": ["android"]}}
    assert "extractor_args" not in original

    options["extractor_args"]["youtube"]["player_client"].append("web")
    options["nested"]["a"] = 2
    assert original["nested"]["a"] == 1
    assert bot_module.YTDL_DRM_FALLBACK_EXTRACTOR_ARGS == {
        "youtube": {"player_client": ["android"]}
    }


def _make_fake_youtube_dl(calls, behavior):
    class FakeYoutubeDL:
        def __init__(self, params):
            self.params = params
            calls.append(params)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, target, download=False):
            return behavior(self.params, len(calls), target, download)

        def prepare_filename(self, info):
            downloads = info.get("requested_downloads") or []
            if downloads and isinstance(downloads[0], dict):
                return downloads[0].get("filepath")
            return None

    return FakeYoutubeDL


def test_extract_info_sync_uses_ytdlp_default_clients(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        assert target == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        assert download is False
        return {"title": "ok"}

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    info = bot._extract_info_sync("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    assert info == {"title": "ok"}
    assert len(calls) == 1
    assert "extractor_args" not in calls[0]
    assert calls[0]["source_address"] == "0.0.0.0"
    assert "extractor_args" not in bot_module.YTDL_OPTIONS


def test_extract_info_sync_retries_once_with_android_on_drm_error(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        if call_no == 1:
            raise bot_module.yt_dlp.utils.DownloadError(
                "ERROR: [youtube] dQw4w9WgXcQ: This video is DRM protected"
            )
        return {"title": "폴백 성공"}

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    info = bot._extract_info_sync("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    assert info == {"title": "폴백 성공"}
    assert len(calls) == 2
    assert "extractor_args" not in calls[0]
    assert calls[1]["extractor_args"] == {
        "youtube": {"player_client": ["android"]}
    }
    assert calls[1]["source_address"] == "0.0.0.0"
    assert "extractor_args" not in bot_module.YTDL_OPTIONS


def test_extract_info_sync_does_not_retry_non_drm_error(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        raise bot_module.yt_dlp.utils.DownloadError(
            "ERROR: [youtube] abc: Video unavailable"
        )

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    with pytest.raises(bot_module.yt_dlp.utils.DownloadError):
        bot._extract_info_sync("https://www.youtube.com/watch?v=abc")

    assert len(calls) == 1


def test_extract_info_sync_gives_up_after_one_drm_retry(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        raise bot_module.yt_dlp.utils.DownloadError(
            "ERROR: [youtube] abc: This video is DRM protected"
        )

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    with pytest.raises(bot_module.yt_dlp.utils.DownloadError):
        bot._extract_info_sync("https://www.youtube.com/watch?v=abc")

    assert len(calls) == 2
    assert calls[1]["extractor_args"] == {
        "youtube": {"player_client": ["android"]}
    }


def test_extract_tracks_search_query_uses_flat_extraction_and_full_watch_url(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        assert target == "ytsearch1:아이유 좋은날"
        assert params["noplaylist"] is True
        # 검색어는 포맷을 미리 풀지 않고 extract_flat으로 가볍게만 가져온다
        assert params["extract_flat"] == "in_playlist"
        return {
            "_type": "playlist",
            "entries": [
                {
                    "_type": "url",
                    "id": "goodday",
                    "url": "goodday",  # 영상 ID만 와도 전체 watch 주소로 바꾼다
                    "title": "좋은 날",
                    "duration": 225,
                    "uploader": "아이유",
                    "thumbnails": [{"url": "https://i.ytimg.com/vi/goodday/hq.jpg"}],
                }
            ],
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    tracks = asyncio.run(bot.extract_tracks("아이유 좋은날", FakeUser("F2X")))

    assert len(tracks) == 1
    track = tracks[0]
    assert track.title == "좋은 날"
    assert track.webpage_url == "https://www.youtube.com/watch?v=goodday"
    assert track.duration == 225
    assert track.uploader == "아이유"
    assert track.thumbnail == "https://i.ytimg.com/vi/goodday/hq.jpg"
    # 스트림 URL 없이 파이프가 재생하면서 포맷을 한 번만 푼다
    assert track.stream_url == ""
    assert track.deferred_to_pipe is True
    assert track.needs_stream_resolution is False
    assert len(calls) == 1


def test_extract_tracks_ytsearch5_uses_flat_extraction_and_keeps_full_urls(monkeypatch):
    calls = []
    entries = [
        {
            "_type": "url",
            "id": f"song{i}",
            "url": f"https://www.youtube.com/watch?v=song{i}",
            "title": f"검색 결과 {i}",
            "duration": 100 + i,
        }
        for i in range(1, 6)
    ]

    def behavior(params, call_no, target, download):
        assert target == "ytsearch5:아이유"
        assert params["extract_flat"] == "in_playlist"
        return {"_type": "playlist", "entries": entries}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    tracks = asyncio.run(bot.extract_tracks("ytsearch5:아이유", FakeUser("F2X")))

    assert len(tracks) == 5
    assert len(calls) == 1
    assert all(t.deferred_to_pipe for t in tracks)
    assert all(t.needs_stream_resolution is False for t in tracks)
    assert tracks[0].webpage_url == "https://www.youtube.com/watch?v=song1"
    assert tracks[-1].webpage_url == "https://www.youtube.com/watch?v=song5"


def test_extract_search_results_sync_and_search_tracks_flat(monkeypatch):
    calls = []
    entries = [
        {
            "id": "song1",
            "url": "song1",  # ID 만 와도 전체 watch 주소로 바꾼다
            "title": "검색 결과 1",
            "duration": 213,
            "uploader": "웅키",
            "thumbnails": [{"url": "https://i.ytimg.com/vi/song1/hq.jpg"}],
        },
        {
            "id": "song2",
            "url": "https://www.youtube.com/watch?v=song2",
            "title": "검색 결과 2",
            "duration": 60,
            "channel": "채널 2",
            "thumbnail": "https://i.ytimg.com/vi/song2/hq.jpg",
            "is_live": True,
        },
        {"id": "upcoming", "title": "예정 라이브", "live_status": "is_upcoming"},
    ]

    def behavior(params, call_no, target, download):
        assert target == "ytsearch5:아이유"
        assert download is False
        assert params["extract_flat"] == "in_playlist"
        return {"_type": "playlist", "entries": entries}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    # Bot UI 13.2: 직통 youtubei 검색이 실패(예외)하면 yt-dlp flat 검색으로 폴백한다
    def fail_direct(*args, **kwargs):
        raise RuntimeError("direct search unavailable")

    monkeypatch.setattr(bot_module, "search_youtube_direct", fail_direct)
    bot_module.clear_search_cache()

    results = bot_module.extract_search_results_sync("아이유", 5)
    assert len(calls) == 1
    assert len(results) == 2
    assert results[0] == {
        "id": "song1",
        "title": "검색 결과 1",
        "uploader": "웅키",
        "duration": 213,
        "thumbnail": "https://i.ytimg.com/vi/song1/hq.jpg",
        "webpage_url": "https://www.youtube.com/watch?v=song1",
        "is_live": False,
    }
    assert results[1]["uploader"] == "채널 2"
    assert results[1]["webpage_url"] == "https://www.youtube.com/watch?v=song2"
    assert results[1]["is_live"] is True

    # limit 을 100 으로 불러도 MAX_SEARCH_RESULTS(5) 로 제한하고, 빈 검색어는 yt-dlp 를 부르지 않는다
    calls.clear()
    bot_module.clear_search_cache()
    bot = bot_module.MusicBot()
    limited = asyncio.run(bot.search_tracks("아이유", 100))
    assert len(limited) == 2
    assert calls and calls[0]["extract_flat"] == "in_playlist"
    calls.clear()
    assert bot_module.extract_search_results_sync("   ") == []
    assert calls == []
    bot_module.clear_search_cache()


def test_extract_tracks_direct_url_keeps_full_format_extraction(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        assert target == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        assert "extract_flat" not in params
        return {
            "title": "직접 주소 곡",
            "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "duration": 213,
            "url": "https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251",
            "acodec": "opus",
            "vcodec": "none",
            "uploader": "테스트 채널",
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    tracks = asyncio.run(
        bot.extract_tracks("https://www.youtube.com/watch?v=dQw4w9WgXcQ", FakeUser("F2X"))
    )

    assert len(tracks) == 1
    track = tracks[0]
    assert track.stream_url.startswith("https://rr1.googlevideo.com/")
    assert track.deferred_to_pipe is False
    assert track.needs_stream_resolution is False
    assert track.webpage_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    assert len(calls) == 1


def test_advance_search_track_resolves_direct_stream_in_process_and_skips_pipe_subprocess(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    calls = []

    def behavior(params, call_no, target, download):
        if call_no == 1:
            # ?재생 검색: extract_flat 으로 제목·주소만 가볍게 가져온다
            assert target == "ytsearch1:아이유 좋은날"
            assert params["extract_flat"] == "in_playlist"
            return {
                "_type": "playlist",
                "entries": [
                    {
                        "_type": "url",
                        "id": "V6WWJNpIJN4",
                        "url": "https://www.youtube.com/watch?v=V6WWJNpIJN4",
                        "title": "좋은 날",
                        "duration": 236,
                        "uploader": "웅키",
                    }
                ],
            }
        # 재생 직전: in-process yt-dlp 로 직통 HTTPS 스트림 URL 만 뽑는다
        assert target == "https://www.youtube.com/watch?v=V6WWJNpIJN4"
        assert download is False
        assert params["extract_flat"] is False
        assert params["noplaylist"] is True
        assert params["format"] == bot_module.PIPE_YTDLP_FORMAT
        # 직통 추출은 JS 챌린지 없는 visionos 클라이언트를 먼저 시도한다
        assert params["extractor_args"] == {
            "youtube": {"player_client": ["visionos"]}
        }
        return {
            "title": "좋은 날",
            "webpage_url": "https://www.youtube.com/watch?v=V6WWJNpIJN4",
            "duration": 236,
            "url": "https://rr1.googlevideo.com/videoplayback?itag=251",
            "http_headers": {"User-Agent": "DIRECT-UA", "Cookie": "COOKIE=1"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(65, vc)
    state = bot.get_state(65)
    state.text_channel = FakeChannel()
    tracks = asyncio.run(bot.extract_tracks("아이유 좋은날", FakeUser("F2X")))
    state.queue.extend(tracks)

    async def scenario():
        await bot.advance(guild, state)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    # extract_flat 검색 1번 + 재생 직전 in-process 직통 URL 추출 1번, yt-dlp 서브프로세스는 0번
    assert len(calls) == 2
    assert fake_ytdlp_pipe_process == []
    assert len(vc.played) == 1
    played = vc.played[0]["source"]
    original = played.original
    assert isinstance(original, bot_module.DirectStreamAudioSource)
    assert original.stream_url == "https://rr1.googlevideo.com/videoplayback?itag=251"
    assert original.player_client == "visionos"
    assert isinstance(original.audio, FakeFFmpegPCMAudio)
    assert original.audio.pipe is False
    assert original.audio.source == original.stream_url
    assert original.audio.before_options == bot_module.build_direct_ffmpeg_before_options(
        {"User-Agent": "DIRECT-UA", "Cookie": "COOKIE=1"}
    )
    assert original.audio.options == bot_module.FFMPEG_OPTIONS


def test_looks_like_playlist_url_detects_list_and_playlist_paths():
    assert bot_module.looks_like_playlist_url(
        "https://www.youtube.com/playlist?list=PL123abc"
    )
    assert bot_module.looks_like_playlist_url(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ"
    )
    assert bot_module.looks_like_playlist_url(
        "https://music.youtube.com/playlist?list=OLAK5uy_abc"
    )
    assert not bot_module.looks_like_playlist_url(
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    )
    assert not bot_module.looks_like_playlist_url("아이유 좋은날")


def test_extract_tracks_playlist_url_uses_flat_extraction_for_all_entries(monkeypatch):
    calls = []
    entries = [
        {
            "_type": "url",
            "id": f"vid{i:03d}",
            "title": f"플레이리스트 곡 {i}",
            "duration": 180 + i,
            "uploader": f"채널 {i}",
            "url": f"vid{i:03d}",
            "thumbnails": [{"url": f"https://i.ytimg.com/vi/vid{i:03d}/hq.jpg"}],
        }
        for i in range(1, 51)
    ]

    def behavior(params, call_no, target, download):
        assert target == "https://www.youtube.com/playlist?list=PL12345"
        assert download is False
        assert params["noplaylist"] is False
        assert params["extract_flat"] == "in_playlist"
        assert params["playlistend"] == bot_module.MAX_PLAYLIST_TRACKS == 100
        assert params["source_address"] == "0.0.0.0"
        assert "extractor_args" not in params
        return {"_type": "playlist", "id": "PL12345", "title": "테스트 재생목록", "entries": entries}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    requester = FakeUser("F2X")
    tracks = asyncio.run(
        bot.extract_tracks("https://www.youtube.com/playlist?list=PL12345", requester)
    )

    assert len(tracks) == 50
    assert len(calls) == 1
    first = tracks[0]
    assert first.title == "플레이리스트 곡 1"
    assert first.stream_url == ""
    assert first.needs_stream_resolution is True
    assert first.webpage_url == "https://www.youtube.com/watch?v=vid001"
    assert first.duration == 181
    assert first.uploader == "채널 1"
    assert first.thumbnail == "https://i.ytimg.com/vi/vid001/hq.jpg"
    assert first.requester is requester
    assert tracks[-1].webpage_url == "https://www.youtube.com/watch?v=vid050"
    # 기본 YTDL_OPTIONS(단일 영상용)는 그대로 유지된다
    assert bot_module.YTDL_OPTIONS["noplaylist"] is True
    assert "extract_flat" not in bot_module.YTDL_OPTIONS


def test_extract_tracks_playlist_caps_entries_at_max_playlist_tracks(monkeypatch):
    calls = []
    entries = [
        {
            "_type": "url",
            "id": f"mix{i:03d}",
            "title": f"믹스 곡 {i}",
            "url": f"https://www.youtube.com/watch?v=mix{i:03d}",
        }
        for i in range(1, 121)
    ]

    def behavior(params, call_no, target, download):
        assert params["playlistend"] == 100
        return {"_type": "playlist", "entries": entries}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    tracks = asyncio.run(
        bot.extract_tracks("https://www.youtube.com/watch?v=abc&list=RDabc", FakeUser())
    )

    assert len(tracks) == bot_module.MAX_PLAYLIST_TRACKS == 100
    assert tracks[0].webpage_url == "https://www.youtube.com/watch?v=mix001"
    assert tracks[0].uploader is None


def test_extract_tracks_reports_friendly_message_when_drm_persists(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        raise bot_module.yt_dlp.utils.DownloadError(
            "ERROR: [youtube] abc: This video is DRM protected"
        )

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    with pytest.raises(bot_module.MusicError) as excinfo:
        asyncio.run(
            bot.extract_tracks("https://www.youtube.com/watch?v=abc", FakeUser())
        )

    assert len(calls) == 2
    assert "DRM" in str(excinfo.value)


# ---------------------------------------------------------------------------
# http_headers 포맷팅
# ---------------------------------------------------------------------------
def test_format_ffmpeg_headers_builds_user_agent_and_headers_options():
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15",
        "Accept": "*/*",
        "Accept-Language": "ko-KR,ko;q=0.9",
        "X-Test": "it's a 'quoted' value; $HOME; rm -rf /",
    }

    option = bot_module.build_ffmpeg_before_options(headers)
    argv = shlex.split(option)
    base = shlex.split(bot_module.FFMPEG_BEFORE_OPTIONS)

    assert argv[: len(base)] == base
    assert argv.count("-user_agent") == 1
    assert argv[argv.index("-user_agent") + 1] == headers["User-Agent"]
    assert argv.count("-headers") == 1

    header_blob = argv[argv.index("-headers") + 1]
    assert header_blob == (
        "Accept: */*\r\n"
        "Accept-Language: ko-KR,ko;q=0.9\r\n"
        "X-Test: it's a 'quoted' value; $HOME; rm -rf /\r\n"
    )
    assert "User-Agent" not in header_blob
    assert len(argv) == len(base) + 4


def test_format_ffmpeg_headers_sanitizes_newlines_and_skips_invalid_values():
    headers = {
        "User-Agent": "UA\r\nInjected: bad",
        "Accept": "text/html\nX-Evil: yes",
        "Bad\r\nName": "value",
        "Empty": "",
        "X-Ok": "fine",
    }

    blob = shlex.split(bot_module.format_ffmpeg_headers(headers))
    ua = blob[blob.index("-user_agent") + 1]
    raw_headers = blob[blob.index("-headers") + 1]

    assert "\r" not in ua and "\n" not in ua
    assert ua == "UA Injected: bad"
    assert raw_headers == (
        "Accept: text/html X-Evil: yes\r\n"
        "X-Ok: fine\r\n"
    )
    assert "Bad" not in raw_headers


def test_build_ffmpeg_before_options_without_headers():
    assert bot_module.build_ffmpeg_before_options(None) == bot_module.FFMPEG_BEFORE_OPTIONS
    assert bot_module.build_ffmpeg_before_options({}) == bot_module.FFMPEG_BEFORE_OPTIONS


def test_build_ffmpeg_before_options_local_omits_network_options(tmp_path):
    local_file = str(tmp_path / "audio.webm")
    option = bot_module.build_ffmpeg_before_options(
        {"User-Agent": "should-not-be-used", "Accept": "*/*"}, local_path=local_file
    )

    assert option == bot_module.FFMPEG_LOCAL_BEFORE_OPTIONS
    assert "-reconnect" not in option
    assert "-user_agent" not in option
    assert "-headers" not in option
    assert shlex.split(option) == ["-nostdin"]


# ---------------------------------------------------------------------------
# 포맷 선택 / Track 생성
# ---------------------------------------------------------------------------
def test_track_from_info_prefers_non_visionos_audio_and_keeps_headers():
    info = {
        "title": "Rick Astley - Never Gonna Give You Up",
        "webpage_url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "duration": 213,
        "http_headers": {"User-Agent": "TOP-LEVEL-UA"},
        "url": "https://rr1.googlevideo.com/videoplayback?c=VISIONOS&itag=251",
        "formats": [
            {
                "format_id": "sb0",
                "url": "https://i.ytimg.com/sb/storyboard.jpg",
                "acodec": "none",
                "vcodec": "none",
            },
            {
                "format_id": "251-visionos",
                "url": "https://rr1.googlevideo.com/videoplayback?c=VISIONOS&itag=251",
                "acodec": "opus",
                "vcodec": "none",
                "http_headers": {"User-Agent": "VISIONOS-UA"},
            },
            {
                "format_id": "251-web",
                "url": "https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251",
                "acodec": "opus",
                "vcodec": "none",
                "http_headers": {
                    "User-Agent": "WEB-SAFARI-UA",
                    "Accept-Language": "ko-KR,ko;q=0.9",
                },
            },
            {
                "format_id": "18",
                "url": "https://rr1.googlevideo.com/videoplayback?c=ANDROID&itag=18",
                "acodec": "mp4a.40.2",
                "vcodec": "avc1.42001E",
                "http_headers": {"User-Agent": "ANDROID-UA"},
            },
        ],
    }

    track = bot_module.MusicBot._track_from_info(info, FakeUser())

    assert track is not None
    assert "c=WEB_SAFARI" in track.stream_url
    assert track.http_headers == {
        "User-Agent": "WEB-SAFARI-UA",
        "Accept-Language": "ko-KR,ko;q=0.9",
    }
    assert track.local_path is None
    assert track.retried_download is False
    assert track.webpage_url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def test_track_from_info_uses_muxed_android_format_when_audio_only_is_visionos_only():
    info = {
        "title": "muxed only",
        "webpage_url": "https://www.youtube.com/watch?v=abc",
        "url": "https://rr1.googlevideo.com/videoplayback?c=VISIONOS&itag=251",
        "formats": [
            {
                "format_id": "251-visionos",
                "url": "https://rr1.googlevideo.com/videoplayback?c=VISIONOS&itag=251",
                "acodec": "opus",
                "vcodec": "none",
                "http_headers": {"User-Agent": "VISIONOS-UA"},
            },
            {
                "format_id": "18",
                "url": "https://rr1.googlevideo.com/videoplayback?c=ANDROID&itag=18",
                "acodec": "mp4a.40.2",
                "vcodec": "avc1.42001E",
                "http_headers": {"User-Agent": "ANDROID-UA"},
            },
        ],
    }

    track = bot_module.MusicBot._track_from_info(info, FakeUser())

    assert track is not None
    assert "c=ANDROID" in track.stream_url
    assert track.http_headers == {"User-Agent": "ANDROID-UA"}


def test_track_from_info_uses_info_url_and_headers_without_formats():
    info = {
        "title": "direct",
        "webpage_url": "https://www.youtube.com/watch?v=abc",
        "url": "https://rr1.googlevideo.com/videoplayback?c=TVHTML5&itag=251",
        "http_headers": {"User-Agent": "TV-UA", "Accept": "*/*"},
    }

    track = bot_module.MusicBot._track_from_info(info, FakeUser())

    assert track is not None
    assert "c=TVHTML5" in track.stream_url
    assert track.http_headers == {"User-Agent": "TV-UA", "Accept": "*/*"}


def test_track_from_info_rejects_upcoming_live():
    info = {"live_status": "is_upcoming", "url": "https://example/stream"}
    assert bot_module.MusicBot._track_from_info(info, FakeUser()) is None


# ---------------------------------------------------------------------------
# advance(): 플레이리스트 지연 스트림 추출 / 로컬 폴백 / 정리
# ---------------------------------------------------------------------------
def test_advance_resolves_flat_track_stream_right_before_playback(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    calls = []

    def behavior(params, call_no, target, download):
        assert target == "https://www.youtube.com/watch?v=vid001"
        assert download is False
        # 재생 직전 해석은 단일 영상(noplaylist=True)으로 추출한다
        assert params["noplaylist"] is True
        assert "extract_flat" not in params
        assert "playlistend" not in params
        return {
            "title": "플레이리스트 곡 1",
            "webpage_url": "https://www.youtube.com/watch?v=vid001",
            "duration": 181,
            "uploader": "채널 1",
            "formats": [
                {
                    "format_id": "251",
                    "url": "https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251",
                    "acodec": "opus",
                    "vcodec": "none",
                    "http_headers": {"User-Agent": "RESOLVED-UA", "Accept": "*/*"},
                }
            ],
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(15, vc)
    state = bot.get_state(15)
    flat_track = bot_module.Track(
        title="플레이리스트 곡 1",
        stream_url="",
        webpage_url="https://www.youtube.com/watch?v=vid001",
        duration=181,
        requester=FakeUser("F2X"),
        uploader="채널 1",
    )
    next_flat = bot_module.Track(
        title="플레이리스트 곡 2",
        stream_url="",
        webpage_url="https://www.youtube.com/watch?v=vid002",
        duration=182,
        requester=FakeUser("F2X"),
    )
    state.queue.extend([flat_track, next_flat])

    async def scenario():
        await bot.advance(guild, state)

    asyncio.run(scenario())

    assert state.current is flat_track
    assert len(calls) == 1  # 첫 곡만 해석하고 나머지는 대기열에 그대로 둔다
    assert flat_track.stream_url.startswith("https://rr1.googlevideo.com/")
    assert flat_track.http_headers == {"User-Agent": "RESOLVED-UA", "Accept": "*/*"}
    assert flat_track.needs_stream_resolution is False
    assert list(state.queue) == [next_flat]
    assert len(vc.played) == 1
    played = vc.played[0]["source"]
    assert isinstance(played, discord.PCMVolumeTransformer)
    # 해석한 직통 URL 을 yt-dlp 서브프로세스 없이 ffmpeg 로 바로 재생한다
    assert fake_ytdlp_pipe_process == []
    assert isinstance(played.original, bot_module.DirectStreamAudioSource)
    assert played.original.stream_url == flat_track.stream_url
    assert isinstance(played.original.audio, FakeFFmpegPCMAudio)
    assert played.original.audio.pipe is False
    assert played.original.audio.source == flat_track.stream_url
    assert played.original.audio.before_options == bot_module.build_direct_ffmpeg_before_options(
        flat_track.http_headers
    )
    assert played.original.audio.options == bot_module.FFMPEG_OPTIONS


def test_advance_skips_unavailable_flat_track_and_plays_next(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    calls = []

    def behavior(params, call_no, target, download):
        if target.endswith("bad001"):
            raise bot_module.yt_dlp.utils.DownloadError(
                "ERROR: [youtube] bad001: Private video. Sign in if you've been granted access"
            )
        assert target.endswith("good002")
        return {
            "title": "재생 가능한 곡",
            "webpage_url": "https://www.youtube.com/watch?v=good002",
            "duration": 200,
            "url": "https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251",
            "http_headers": {"User-Agent": "GOOD-UA"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(16, vc)
    state = bot.get_state(16)
    bad = bot_module.Track(
        title="비공개 곡",
        stream_url="",
        webpage_url="https://www.youtube.com/watch?v=bad001",
        duration=100,
        requester=FakeUser("F2X"),
    )
    good = bot_module.Track(
        title="재생 가능한 곡",
        stream_url="",
        webpage_url="https://www.youtube.com/watch?v=good002",
        duration=200,
        requester=FakeUser("F2X"),
    )
    state.queue.extend([bad, good])
    channel = FakeChannel()
    state.text_channel = channel

    async def scenario():
        await bot.advance(guild, state)
        await asyncio.sleep(0.05)
        assert state.current is good
        assert len(vc.played) == 1
        played_source = vc.played[0]["source"]
        assert isinstance(played_source.original, bot_module.DirectStreamAudioSource)
        assert played_source.original.stream_url == good.stream_url
        assert played_source.original.audio.pipe is False
        assert any("건너뛰었어요" in str(m.get("content")) for m in channel.sent)
        assert any("비공개 곡" in str(m.get("content")) for m in channel.sent)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    assert len(calls) == 2


def test_advance_retries_with_local_fallback_on_stream_failure(
    tmp_path, monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}test"
    local_file = make_temp_audio(temp_dir, "audio.webm")
    next_track = make_track(
        title="다음 곡",
        stream_url="https://rr1.googlevideo.com/videoplayback?c=ANDROID&itag=18",
        webpage_url="https://www.youtube.com/watch?v=next",
    )
    streaming_track = make_track(title="실패한 곡")

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(10, vc)
    state = bot.get_state(10)
    state.current = streaming_track
    state.token = 7
    state.queue.append(next_track)

    download_calls = []

    def fake_download(track):
        download_calls.append(track)
        return str(local_file)

    monkeypatch.setattr(bot, "_download_track_sync", fake_download)

    async def scenario():
        await bot.advance(
            guild,
            state,
            finished_token=7,
            error=discord.FFmpegProcessError("FFmpeg exited with code 8"),
        )

        assert download_calls == [streaming_track]
        assert len(vc.played) == 1

        played = vc.played[0]["source"]
        current = state.current
        assert current is not None
        assert current.local_path == str(local_file)
        assert current.retried_download is True
        assert current.title == streaming_track.title
        assert current.http_headers == streaming_track.http_headers
        assert isinstance(played, discord.PCMVolumeTransformer)
        assert played.volume == pytest.approx(1.0)
        assert isinstance(played.original, FakeFFmpegPCMAudio)
        assert played.original.source == str(local_file)
        assert played.original.before_options == bot_module.FFMPEG_LOCAL_BEFORE_OPTIONS
        assert "-reconnect" not in played.original.before_options
        assert "-headers" not in played.original.before_options
        assert played.original.options == bot_module.FFMPEG_OPTIONS
        assert local_file.exists()
        assert str(local_file) in bot._temp_files
        # 폴백 트랙이 먼저 소비되고 다음 곡은 대기열에 남아 있다
        assert list(state.queue) == [next_track]

        # 로컬 재생이 정상 종료되면 임시 파일이 삭제되고 다음 곡이 스트리밍된다
        vc.playing = False
        await bot.advance(guild, state, finished_token=state.token, error=None)

        assert not local_file.exists()
        assert str(local_file) not in bot._temp_files
        assert state.current is next_track
        assert len(vc.played) == 2
        next_source = vc.played[1]["source"]
        assert isinstance(next_source, discord.PCMVolumeTransformer)
        assert isinstance(next_source.original, bot_module.DirectStreamAudioSource)
        assert next_source.original.stream_url == next_track.stream_url
        assert isinstance(next_source.original.audio, FakeFFmpegPCMAudio)
        assert next_source.original.audio.pipe is False
        assert next_source.original.audio.before_options == bot_module.build_direct_ffmpeg_before_options(
            next_track.http_headers
        )
        assert next_source.original.audio.options == bot_module.FFMPEG_OPTIONS

    asyncio.run(scenario())


def test_advance_does_not_download_twice_for_retried_track(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}test"
    local_file = make_temp_audio(temp_dir, "audio.webm")
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(11, vc)
    state = bot.get_state(11)
    state.current = make_track(
        title="이미 한 번 내려받은 곡",
        local_path=str(local_file),
        retried_download=True,
    )
    state.token = 3
    bot._register_temp_file(str(local_file))

    called = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda track: called.append(track) or str(local_file))

    async def scenario():
        vc.playing = False
        await bot.advance(
            guild,
            state,
            finished_token=3,
            error=discord.FFmpegProcessError("FFmpeg exited with code 8"),
        )

    asyncio.run(scenario())

    assert called == []
    assert not local_file.exists()
    assert state.current is None
    assert vc.played == []
    assert str(local_file) not in bot._temp_files


def test_advance_moves_on_when_fallback_download_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    next_track = make_track(
        title="다음 곡",
        webpage_url="https://www.youtube.com/watch?v=next",
    )
    streaming_track = make_track(title="실패한 곡")

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(12, vc)
    state = bot.get_state(12)
    state.current = streaming_track
    state.token = 5
    state.queue.append(next_track)

    called = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda track: called.append(track) or None)

    async def scenario():
        await bot.advance(
            guild,
            state,
            finished_token=5,
            error=discord.FFmpegProcessError("FFmpeg exited with code 8"),
        )

    asyncio.run(scenario())

    assert called == [streaming_track]
    assert state.current is next_track
    assert len(vc.played) == 1
    played_original = vc.played[0]["source"].original
    assert isinstance(played_original, bot_module.DirectStreamAudioSource)
    assert played_original.stream_url == next_track.stream_url
    assert state.queue == bot_module.deque()
    assert bot._temp_files == set()


def test_advance_cleans_local_file_on_skip(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}test"
    local_file = make_temp_audio(temp_dir, "audio.webm")
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(13, vc)
    state = bot.get_state(13)
    state.current = make_track(
        title="건너뛸 곡",
        local_path=str(local_file),
        retried_download=True,
    )
    state.token = 9
    state.skip_requested = True
    bot._register_temp_file(str(local_file))

    async def scenario():
        await bot.advance(guild, state, finished_token=9, error=None)

    asyncio.run(scenario())

    assert not local_file.exists()
    assert state.current is None
    assert str(local_file) not in bot._temp_files


def test_advance_keeps_local_file_when_repeat_one(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}test"
    local_file = make_temp_audio(temp_dir, "audio.webm")
    next_file = make_temp_audio(temp_dir, "audio2.webm")
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(14, vc)
    state = bot.get_state(14)
    current = make_track(
        title="반복할 곡",
        local_path=str(local_file),
        retried_download=True,
    )
    next_track = make_track(
        title="다음 곡",
        local_path=str(next_file),
        retried_download=True,
    )
    state.current = current
    state.token = 4
    state.repeat = bot_module.RepeatMode.ONE
    state.queue.append(next_track)
    bot._register_temp_file(str(local_file))
    bot._register_temp_file(str(next_file))

    async def scenario():
        vc.playing = False
        await bot.advance(guild, state, finished_token=4, error=None)

    asyncio.run(scenario())

    # 한 곡 반복 중에는 파일을 지우지 않고 다시 재생 대기열 맨 앞에 넣는다
    assert local_file.exists()
    assert next_file.exists()
    assert state.current is current
    assert list(state.queue) == [next_track]
    assert len(vc.played) == 1
    assert vc.played[0]["source"].original.source == str(local_file)


# ---------------------------------------------------------------------------
# 정지 / 나가기 / 종료 시 정리
# ---------------------------------------------------------------------------
def test_handle_stop_cleans_local_files(tmp_path):
    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}test"
    current_file = make_temp_audio(temp_dir, "current.webm")
    queued_file = make_temp_audio(temp_dir, "queued.webm")

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    vc.playing = True
    guild = FakeGuild(20, vc)
    ctx = FakeContext(guild)
    state = bot.get_state(20)
    state.current = make_track(local_path=str(current_file), retried_download=True)
    state.queue.append(make_track(local_path=str(queued_file), retried_download=True))
    state.token = 2
    bot._register_temp_file(str(current_file))
    bot._register_temp_file(str(queued_file))

    asyncio.run(bot.handle_stop(ctx))

    assert not current_file.exists()
    assert not queued_file.exists()
    assert state.current is None
    assert list(state.queue) == []
    assert bot._temp_files == set()
    assert vc.stop_calls == 1
    assert ctx.sent


def test_handle_leave_cleans_local_files(tmp_path):
    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}test"
    current_file = make_temp_audio(temp_dir, "current.webm")
    queued_file = make_temp_audio(temp_dir, "queued.webm")

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    vc.playing = True
    guild = FakeGuild(21, vc)
    ctx = FakeContext(guild)
    state = bot.get_state(21)
    state.current = make_track(local_path=str(current_file), retried_download=True)
    state.queue.append(make_track(local_path=str(queued_file), retried_download=True))
    state.token = 6
    bot._register_temp_file(str(current_file))
    bot._register_temp_file(str(queued_file))

    asyncio.run(bot.handle_leave(ctx))

    assert not current_file.exists()
    assert not queued_file.exists()
    assert state.current is None
    assert list(state.queue) == []
    assert bot._temp_files == set()
    assert vc.disconnect_calls == 1
    assert ctx.sent


def test_close_cleans_registered_temp_files(tmp_path):
    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}test"
    file_a = make_temp_audio(temp_dir, "a.webm")
    file_b = make_temp_audio(temp_dir, "b.webm")

    bot = bot_module.MusicBot()
    bot._register_temp_file(str(file_a))
    bot._register_temp_file(str(file_b))

    asyncio.run(bot.close())

    assert not file_a.exists()
    assert not file_b.exists()
    assert not temp_dir.exists()
    assert bot._temp_files == set()


# ---------------------------------------------------------------------------
# _download_track_sync
# ---------------------------------------------------------------------------
def test_download_track_sync_uses_ytdlp_in_tempdir(tmp_path, monkeypatch):
    created_params = {}

    class FakeYoutubeDL:
        def __init__(self, params):
            self.params = params
            created_params.update(params)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def extract_info(self, url, download=False):
            assert url == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
            assert download is True
            path = self.params["outtmpl"].replace("%(ext)s", "webm")
            Path(path).write_bytes(b"audio")
            return {"requested_downloads": [{"filepath": path}]}

        def prepare_filename(self, info):
            raise AssertionError("filepath가 있으면 prepare_filename을 부를 필요가 없다")

    monkeypatch.setattr(bot_module.yt_dlp, "YoutubeDL", FakeYoutubeDL)

    bot = bot_module.MusicBot()
    track = make_track()
    path = bot._download_track_sync(track)

    assert path is not None
    assert Path(path).is_file()
    assert os.path.dirname(path).startswith(tempfile.gettempdir())
    assert os.path.basename(os.path.dirname(path)).startswith(bot_module.TEMP_AUDIO_PREFIX)
    assert created_params["format"] == bot_module.YTDL_DOWNLOAD_FORMAT
    assert created_params["format"] == "bestaudio/best/worstaudio/worst"
    assert "skip_download" not in created_params
    assert created_params["outtmpl"].startswith(tempfile.gettempdir())
    assert created_params["source_address"] == "0.0.0.0"
    assert "extractor_args" not in created_params
    assert created_params is not bot_module.YTDL_OPTIONS
    assert "extractor_args" not in bot_module.YTDL_OPTIONS

    bot_module.remove_local_file(path)
    assert not Path(path).exists()
    assert not os.path.exists(os.path.dirname(path))


def test_download_track_sync_retries_once_with_android_on_drm_error(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        assert download is True
        if call_no == 1:
            # 첫 시도에 부분 파일이 남은 상황을 가정해 재시도 전 정리를 검증한다
            partial = params["outtmpl"].replace("%(ext)s", "part")
            Path(partial).write_bytes(b"partial")
            raise bot_module.yt_dlp.utils.DownloadError(
                "ERROR: [youtube] dQw4w9WgXcQ: This video is DRM protected"
            )
        path = params["outtmpl"].replace("%(ext)s", "webm")
        Path(path).write_bytes(b"audio")
        return {"requested_downloads": [{"filepath": path}]}

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    path = bot._download_track_sync(make_track())

    assert path is not None
    assert Path(path).is_file()
    assert len(calls) == 2
    assert "extractor_args" not in calls[0]
    assert calls[1]["extractor_args"] == {
        "youtube": {"player_client": ["android"]}
    }
    assert calls[1]["source_address"] == "0.0.0.0"
    assert calls[1]["outtmpl"].startswith(tempfile.gettempdir())
    assert not Path(calls[0]["outtmpl"].replace("%(ext)s", "part")).exists()
    assert "extractor_args" not in bot_module.YTDL_OPTIONS

    bot_module.remove_local_file(path)
    assert not Path(path).exists()
    assert not Path(os.path.dirname(path)).exists()


def test_download_track_sync_gives_up_after_all_fallback_clients(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        raise bot_module.yt_dlp.utils.DownloadError(
            "ERROR: [youtube] dQw4w9WgXcQ: This video is DRM protected"
        )

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    assert bot._download_track_sync(make_track()) is None

    assert len(calls) == 4
    assert "extractor_args" not in calls[0]
    assert [call["extractor_args"]["youtube"]["player_client"] for call in calls[1:]] == [
        ["android"],
        ["web_embedded"],
        ["web_safari"],
    ]
    assert not os.path.exists(os.path.dirname(calls[0]["outtmpl"]))


def test_download_track_sync_returns_none_on_error(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        raise bot_module.yt_dlp.utils.DownloadError("boom")

    monkeypatch.setattr(
        bot_module.yt_dlp,
        "YoutubeDL",
        _make_fake_youtube_dl(calls, behavior),
    )

    bot = bot_module.MusicBot()
    assert bot._download_track_sync(make_track()) is None
    # DRM이 아닌 오류는 재시도하지 않는다
    assert len(calls) == 1


def test_is_youtube_client_fallback_error_matches_client_failures():
    dl_error = bot_module.yt_dlp.utils.DownloadError
    assert bot_module.is_youtube_client_fallback_error(
        dl_error("ERROR: [youtube] abc: Sign in to confirm you’re not a bot.")
    )
    assert bot_module.is_youtube_client_fallback_error(
        dl_error("WARNING: Unable to download API page: HTTP Error 403: Forbidden")
    )
    assert bot_module.is_youtube_client_fallback_error(
        dl_error("ERROR: [youtube] abc: This video is DRM protected")
    )
    assert bot_module.is_youtube_client_fallback_error(
        dl_error(
            "ERROR: [youtube] rRMDL8lcSOY: Requested format is not available. "
            "Use --list-formats for a list of available formats"
        )
    )
    assert bot_module.is_youtube_client_fallback_error(
        dl_error("ERROR: [youtube] abc: Only images are available for download")
    )
    assert not bot_module.is_youtube_client_fallback_error(dl_error("boom"))
    assert not bot_module.is_youtube_client_fallback_error(
        dl_error("ERROR: [youtube] abc: Video unavailable")
    )


def test_youtube_client_fallback_markers_include_format_and_images_errors():
    assert "requested format is not available" in bot_module.YOUTUBE_CLIENT_FALLBACK_ERROR_MARKERS
    assert "only images are available" in bot_module.YOUTUBE_CLIENT_FALLBACK_ERROR_MARKERS


def test_download_track_sync_falls_back_past_android_to_web_embedded_and_web_safari_on_format_errors(
    monkeypatch,
):
    calls = []
    format_error = (
        "ERROR: [youtube] rRMDL8lcSOY: Requested format is not available. "
        "Use --list-formats for a list of available formats"
    )

    def behavior(params, call_no, target, download):
        assert download is True
        if call_no <= 3:
            raise bot_module.yt_dlp.utils.DownloadError(format_error)
        path = params["outtmpl"].replace("%(ext)s", "webm")
        Path(path).write_bytes(b"audio")
        return {"requested_downloads": [{"filepath": path}]}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    path = bot._download_track_sync(make_track())
    try:
        assert path is not None
        assert len(calls) == 4
        assert "extractor_args" not in calls[0]
        assert [call["extractor_args"]["youtube"]["player_client"] for call in calls[1:]] == [
            ["android"],
            ["web_embedded"],
            ["web_safari"],
        ]
        # 포맷 문자열도 worstaudio/worst 까지 넓혀 둔다
        assert calls[0]["format"] == "bestaudio/best/worstaudio/worst"
    finally:
        bot_module.remove_local_file(path)


def test_download_track_sync_retries_once_with_android_on_bot_check_error(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        assert download is True
        if call_no == 1:
            raise bot_module.yt_dlp.utils.DownloadError(
                "ERROR: [youtube] Y9CbnkkKIs0: Sign in to confirm you’re not a bot. "
                "HTTP Error 403: Forbidden"
            )
        path = params["outtmpl"].replace("%(ext)s", "webm")
        Path(path).write_bytes(b"audio")
        return {"requested_downloads": [{"filepath": path}]}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )

    bot = bot_module.MusicBot()
    path = bot._download_track_sync(make_track())
    try:
        assert path is not None
        assert Path(path).is_file()
        assert len(calls) == 2
        assert "extractor_args" not in calls[0]
        assert calls[1]["extractor_args"] == {
            "youtube": {"player_client": ["android"]}
        }
    finally:
        bot_module.remove_local_file(path)


# ---------------------------------------------------------------------------
# 볼륨 (0~100%)
# ---------------------------------------------------------------------------
class FakeMessage:
    def __init__(self, message_id: int = 999) -> None:
        self.id = message_id
        self.edits = []

    async def edit(self, **kwargs) -> None:
        self.edits.append(kwargs)


def _embed_fields(embed: discord.Embed) -> dict:
    return {field.name: field.value for field in embed.fields}


def _find_button(view: discord.ui.View, label: str) -> discord.ui.Button:
    for child in view.children:
        if getattr(child, "label", None) == label:
            return child
    raise AssertionError(f"버튼을 찾지 못했어요: {label}")


async def _flush_player_update(state, timeout: float = 1.0) -> None:
    """디바운스 태스크가 끝날 때까지 기다린다."""
    task = state.player_edit_task
    if task is not None:
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)


def test_guild_state_volume_defaults_to_one():
    state = bot_module.GuildState(1)
    assert state.volume == 1.0
    assert bot_module.volume_percent(state.volume) == 100


def test_handle_volume_shows_current_and_sets_level():
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(30, vc)
    ctx = FakeContext(guild)
    state = bot.get_state(30)

    asyncio.run(bot.handle_volume(ctx, None))
    assert "100%" in ctx.sent[-1][0][0]

    asyncio.run(bot.handle_volume(ctx, 35))
    assert state.volume == pytest.approx(0.35)
    assert "35%" in ctx.sent[-1][0][0]

    asyncio.run(bot.handle_volume(ctx, None))
    assert "35%" in ctx.sent[-1][0][0]


@pytest.mark.parametrize("level", [-1, 101, 1000])
def test_handle_volume_rejects_out_of_range_level(level):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(31, vc)
    ctx = FakeContext(guild)
    state = bot.get_state(31)

    asyncio.run(bot.handle_volume(ctx, 40))
    assert state.volume == pytest.approx(0.4)

    asyncio.run(bot.handle_volume(ctx, level))
    assert state.volume == pytest.approx(0.4)
    assert "0~100 사이의 숫자를 입력해 주세요." in ctx.sent[-1][0][0]


def test_handle_volume_updates_active_pcm_transformer_and_embed(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(32, vc)
    ctx = FakeContext(guild)
    state = bot.get_state(32)
    state.player_message = FakeMessage()
    state.queue.append(make_track(title="볼륨 곡"))

    async def scenario():
        await bot.advance(guild, state)
        assert isinstance(vc.source, discord.PCMVolumeTransformer)
        assert vc.source.volume == pytest.approx(1.0)

        state.player_message.edits.clear()
        await bot.handle_volume(ctx, 25)

        assert state.volume == pytest.approx(0.25)
        assert vc.source.volume == pytest.approx(0.25)
        assert state.player_message.edits, "플레이어 임베드가 갱신되어야 한다"
        embed = state.player_message.edits[-1]["embed"]
        assert _embed_fields(embed)["🔊 볼륨"] == "25%"
        assert "25%" in ctx.sent[-1][0][0]

    asyncio.run(scenario())


def test_advance_wraps_source_in_volume_transformer_and_keeps_volume_for_next_track(
    monkeypatch,
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(33, vc)
    state = bot.get_state(33)
    state.volume = 0.4
    first = make_track(title="첫 곡")
    second = make_track(
        title="다음 곡",
        stream_url="https://rr1.googlevideo.com/videoplayback?c=ANDROID&itag=18",
        webpage_url="https://www.youtube.com/watch?v=next",
    )
    state.queue.extend([first, second])

    async def scenario():
        await bot.advance(guild, state)
        assert state.current is first
        assert isinstance(vc.source, discord.PCMVolumeTransformer)
        assert isinstance(vc.source.original, bot_module.DirectStreamAudioSource)
        assert vc.source.original.stream_url == first.stream_url
        assert isinstance(vc.source.original.audio, FakeFFmpegPCMAudio)
        assert vc.source.original.audio.pipe is False
        assert vc.source.original.audio.options == bot_module.FFMPEG_OPTIONS
        assert vc.source.volume == pytest.approx(0.4)

        # 다음 곡으로 넘어가도 저장된 볼륨이 그대로 유지된다
        # (첫 곡이 정상적으로 끝까지 재생된 상황: 재생 시작 시각을 곡 길이만큼 과거로 둔다)
        vc.playing = False
        state.current_started_at = time.monotonic() - (first.duration + 1)
        await bot.advance(guild, state, finished_token=state.token)

        assert state.current is second
        assert len(vc.played) == 2
        next_source = vc.played[1]["source"]
        assert isinstance(next_source, discord.PCMVolumeTransformer)
        assert isinstance(next_source.original, bot_module.DirectStreamAudioSource)
        assert next_source.original.stream_url == second.stream_url
        assert next_source.volume == pytest.approx(0.4)
        assert vc.source.volume == pytest.approx(0.4)

    asyncio.run(scenario())


def test_player_view_volume_buttons_are_in_row_one():
    view = bot_module.PlayerView(bot_module.bot, 1)
    labels = [child.label for child in view.children]
    assert "-10%" in labels and "+10%" in labels
    for child in view.children:
        if child.label in ("-10%", "+10%"):
            assert child.row == 1
        else:
            assert child.row == 0


def test_player_view_volume_buttons_change_by_10_percent(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.05)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(34, vc)
    state = bot.get_state(34)
    state.volume = 0.5
    state.text_channel = FakeChannel()
    state.player_message = FakeMessage()
    state.queue.append(make_track(title="버튼 곡"))

    view = bot_module.PlayerView(bot, 34)
    interaction1 = FakeInteraction(guild)
    interaction2 = FakeInteraction(guild)
    up = _find_button(view, "+10%")
    down = _find_button(view, "-10%")

    async def scenario():
        await bot.advance(guild, state)
        await _flush_player_update(state)
        # 첫 안내 메시지 갱신이 끝난 뒤 쿨다운이 지난 상황으로 맞춘다
        state.last_player_edit_at = 0.0
        state.player_message.edits.clear()
        assert vc.source.volume == pytest.approx(0.5)

        # 첫 클릭: 바로 메시지를 수정해서 응답한다
        await up.callback(interaction1)
        assert state.volume == pytest.approx(0.6)
        assert vc.source.volume == pytest.approx(0.6)
        assert _embed_fields(interaction1.response.edited[-1]["embed"])["🔊 볼륨"] == "60%"

        # 1초 안의 연타: 인터랙션은 defer로 먼저 ACK하고, 메시지 수정은 디바운스된다
        await down.callback(interaction2)
        assert state.volume == pytest.approx(0.5)
        assert vc.source.volume == pytest.approx(0.5)
        assert len(interaction2.response.deferred) == 1
        assert interaction2.response.edited == []

        await _flush_player_update(state)
        assert _embed_fields(state.player_message.edits[-1]["embed"])["🔊 볼륨"] == "50%"

    asyncio.run(scenario())


def test_player_view_volume_buttons_clamp_at_bounds(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.05)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(35, vc)
    state = bot.get_state(35)
    state.text_channel = FakeChannel()
    state.player_message = FakeMessage()
    state.queue.append(make_track(title="경계 곡"))

    view = bot_module.PlayerView(bot, 35)
    up = _find_button(view, "+10%")
    down = _find_button(view, "-10%")

    async def scenario():
        await bot.advance(guild, state)
        await _flush_player_update(state)
        state.last_player_edit_at = 0.0
        state.player_message.edits.clear()

        # 100%에서 +10%를 눌러도 100%를 넘지 않는다
        state.volume = 1.0
        vc.source.volume = 1.0
        interaction1 = FakeInteraction(guild)
        await up.callback(interaction1)
        assert state.volume == pytest.approx(1.0)
        assert vc.source.volume == pytest.approx(1.0)
        assert _embed_fields(interaction1.response.edited[-1]["embed"])["🔊 볼륨"] == "100%"

        # 0%에서 -10%를 눌러도 0% 밑으로 내려가지 않는다
        state.volume = 0.0
        vc.source.volume = 1.0  # 즉시 반영되는지 함께 확인
        interaction2 = FakeInteraction(guild)
        await down.callback(interaction2)
        assert state.volume == pytest.approx(0.0)
        assert vc.source.volume == pytest.approx(0.0)
        await _flush_player_update(state)
        assert _embed_fields(state.player_message.edits[-1]["embed"])["🔊 볼륨"] == "0%"

        # 경계에서 한 번 안쪽으로 누르면 10%씩 움직인다
        interaction3 = FakeInteraction(guild)
        await up.callback(interaction3)
        assert state.volume == pytest.approx(0.1)
        assert vc.source.volume == pytest.approx(0.1)
        await _flush_player_update(state)
        assert _embed_fields(state.player_message.edits[-1]["embed"])["🔊 볼륨"] == "10%"

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 1) 만료된 인터랙션(10062) / defer / 응답 폴백
# ---------------------------------------------------------------------------
class WrappedCommandError(Exception):
    def __init__(self, original: Exception) -> None:
        super().__init__("wrapped error")
        self.original = original


def test_is_expired_interaction_error_detects_10062_and_wrapped_errors():
    expired = make_expired_interaction_error()
    assert bot_module.is_expired_interaction_error(expired) is True
    assert bot_module.is_expired_interaction_error(WrappedCommandError(expired)) is True

    other = discord.NotFound(
        FakeHTTPResponse(404, "Not Found"),
        {"code": 10008, "message": "Unknown Message"},
    )
    assert bot_module.is_expired_interaction_error(other) is False
    assert bot_module.is_expired_interaction_error(Exception("boom")) is False
    assert bot_module.is_expired_interaction_error(None) is False


def test_handle_play_survives_expired_defer_and_falls_back_to_channel():
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(40, vc)
    channel = FakeChannel()
    ctx = FakeContext(guild, channel=channel)
    ctx.defer_error = make_expired_interaction_error()
    ctx.send_error = make_expired_interaction_error()

    asyncio.run(bot.handle_play(ctx, "테스트 검색"))

    assert ctx.defer_calls == 1
    # ctx.send(인터랙션 응답)가 10062로 실패해도 ctx.channel.send로 사용자에게 응답이 간다
    assert channel.sent, "채널로 폴백 메시지가 전송되어야 한다"
    assert "음성 채널" in str(channel.sent[-1]["content"])
    assert "ephemeral" not in channel.sent[-1]


def test_safe_send_falls_back_to_channel_and_strips_ephemeral():
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(41, vc)
    channel = FakeChannel()
    ctx = FakeContext(guild, channel=channel)
    ctx.send_error = make_expired_interaction_error()

    embed = discord.Embed(title="테스트")
    result = asyncio.run(bot_module.safe_send(ctx, embed=embed, ephemeral=True))

    assert isinstance(result, FakeMessage)
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"] is embed
    assert "ephemeral" not in channel.sent[0]


def test_safe_defer_handles_generic_http_exception_without_raising():
    vc = FakeVoiceClient()
    guild = FakeGuild(42, vc)
    ctx = FakeContext(guild)
    ctx.defer_error = discord.HTTPException(FakeHTTPResponse(500, "Server Error"), "boom")

    result = asyncio.run(bot_module.safe_defer(ctx))

    assert result is False
    assert ctx.defer_calls == 1


def test_on_command_error_ignores_expired_interaction_without_error_stack(caplog):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(43, vc)
    channel = FakeChannel()
    ctx = FakeContext(guild, channel=channel)
    ctx.send_error = make_expired_interaction_error()

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.on_command_error(ctx, make_expired_interaction_error()))

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert ctx.sent == []
    assert channel.sent == []


def test_on_command_error_ignores_wrapped_expired_interaction(caplog):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(44, FakeVoiceClient()))
    wrapped = WrappedCommandError(
        bot_module.commands.CommandInvokeError.__new__(bot_module.commands.CommandInvokeError)
    )
    # original 체인에 10062가 있으면 무시한다
    wrapped.original = make_expired_interaction_error()

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.on_command_error(ctx, wrapped))

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert ctx.sent == []


def test_on_app_command_error_ignores_expired_interaction(caplog):
    vc = FakeVoiceClient()
    guild = FakeGuild(45, vc)
    interaction = FakeInteraction(guild)

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(
            bot_module.on_app_command_error(interaction, make_expired_interaction_error())
        )

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert interaction.response.messages == []
    assert interaction.edited_original == []


# ---------------------------------------------------------------------------
# 2) 플레이어 메시지 수정 쓰로틀링 / 디바운스
# ---------------------------------------------------------------------------
def test_player_view_rapid_volume_clicks_defer_and_coalesce_to_one_edit(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.05)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(50, vc)
    channel = FakeChannel()
    state = bot.get_state(50)
    state.text_channel = channel
    state.volume = 0.3
    state.queue.append(make_track(title="연타 곡"))

    view = bot_module.PlayerView(bot, 50)

    async def scenario():
        await bot.advance(guild, state)
        await _flush_player_update(state)
        assert state.player_message is not None
        assert len(channel.sent) == 1
        edits_before = len(state.player_message.edits)

        up = _find_button(view, "+10%")
        interactions = [FakeInteraction(guild) for _ in range(6)]
        for interaction in interactions:
            await up.callback(interaction)

        # 연타 동안에는 즉시 PATCH하지 않고 인터랙션만 defer로 ACK한다
        assert state.volume == pytest.approx(0.9)
        assert all(len(i.response.deferred) == 1 for i in interactions)
        assert all(i.response.edited == [] for i in interactions)
        assert len(state.player_message.edits) == edits_before

        await _flush_player_update(state)
        # 6번 눌러도 마지막 상태 1번만 반영된다
        assert len(state.player_message.edits) == edits_before + 1
        embed = state.player_message.edits[-1]["embed"]
        assert _embed_fields(embed)["🔊 볼륨"] == "90%"
        assert len(channel.sent) == 1

    asyncio.run(scenario())


def test_player_view_rapid_repeat_presses_defer_and_debounce(monkeypatch):
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.05)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(51, vc)
    state = bot.get_state(51)
    state.current = make_track(title="반복 곡")
    state.player_message = FakeMessage()
    state.last_player_edit_at = time.monotonic()
    view = bot_module.PlayerView(bot, 51)
    repeat = _find_button(view, "반복")

    async def scenario():
        i1 = FakeInteraction(guild)
        i2 = FakeInteraction(guild)
        await repeat.callback(i1)
        await repeat.callback(i2)
        assert state.repeat == bot_module.RepeatMode.ALL
        assert len(i1.response.deferred) == 1
        assert len(i2.response.deferred) == 1
        assert i1.response.edited == []
        assert state.player_message.edits == []

        await _flush_player_update(state)
        assert len(state.player_message.edits) == 1
        embed = state.player_message.edits[-1]["embed"]
        assert _embed_fields(embed)["🔁 반복"] == state.repeat.label

    asyncio.run(scenario())


def test_player_view_defer_failure_on_expired_interaction_still_schedules_edit(monkeypatch):
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.05)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(52, vc)
    state = bot.get_state(52)
    state.current = make_track(title="볼륨 곡")
    state.player_message = FakeMessage()
    state.volume = 0.5
    state.last_player_edit_at = time.monotonic()
    view = bot_module.PlayerView(bot, 52)
    up = _find_button(view, "+10%")

    async def scenario():
        interaction = FakeInteraction(guild)
        interaction.response.defer_error = make_expired_interaction_error()
        await up.callback(interaction)  # 예외 없이 지나가야 한다
        assert state.volume == pytest.approx(0.6)
        await _flush_player_update(state)
        embed = state.player_message.edits[-1]["embed"]
        assert _embed_fields(embed)["🔊 볼륨"] == "60%"

    asyncio.run(scenario())


def test_update_and_refresh_player_message_are_throttled_and_coalesced(monkeypatch):
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.05)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(53, vc)
    channel = FakeChannel()
    state = bot.get_state(53)
    state.current = make_track(title="갱신 곡")
    state.text_channel = channel
    state.player_message = FakeMessage()
    state.last_player_edit_at = time.monotonic()
    state.volume = 0.2

    async def scenario():
        await bot.update_player_message(state)
        await bot.update_player_message(state)
        state.volume = 0.7
        await bot.refresh_player_message(state)
        await bot.refresh_player_message(state)

        # 디바운스 간격 안에는 곧바로 PATCH하지 않는다 (새 메시지도 보내지 않는다)
        assert state.player_message.edits == []
        assert channel.sent == []

        await _flush_player_update(state)
        assert len(state.player_message.edits) == 1
        assert _embed_fields(state.player_message.edits[-1]["embed"])["🔊 볼륨"] == "70%"
        assert channel.sent == []

    asyncio.run(scenario())


def test_update_player_message_sends_new_message_when_cooldown_elapsed():
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(54, vc)
    channel = FakeChannel()
    state = bot.get_state(54)
    state.text_channel = channel
    state.queue.append(make_track(title="새 메시지"))

    async def scenario():
        await bot.update_player_message(state)
        assert state.player_message is not None
        assert len(channel.sent) == 1
        assert channel.sent[0]["embed"] is not None
        assert channel.sent[0]["view"] is not None

    asyncio.run(scenario())


def test_player_edit_timeout_does_not_raise_or_block(monkeypatch):
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.01)
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_TIMEOUT_SECONDS", 0.05)
    bot = bot_module.MusicBot()
    state = bot.get_state(55)
    state.player_message = SlowFakeMessage(delay=5.0)
    state.last_player_edit_at = time.monotonic()
    state.volume = 0.4

    async def scenario():
        await bot.refresh_player_message(state)
        await _flush_player_update(state, timeout=1.0)
        assert state.player_message is not None

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3) 조기 종료 시 로컬 폴백 발동 (error=None)
# ---------------------------------------------------------------------------
def test_advance_records_current_started_at_and_normal_long_end_does_not_fallback(
    monkeypatch,
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(60, vc)
    state = bot.get_state(60)
    track = make_track(title="긴 곡", duration=213.0)
    state.queue.append(track)
    called = []
    monkeypatch.setattr(
        bot, "_download_track_sync", lambda t: called.append(t) or "/tmp/should-not-use.webm"
    )

    async def scenario():
        await bot.advance(guild, state)
        assert state.current is track
        assert state.current_started_at is not None
        assert time.monotonic() - state.current_started_at < 1.0

        # 곡 길이만큼 재생된 뒤 정상 종료(error=None)
        state.current_started_at = time.monotonic() - (track.duration + 1)
        vc.playing = False
        await bot.advance(guild, state, finished_token=state.token)
        assert state.current is None
        assert state.current_started_at is None

    asyncio.run(scenario())
    assert called == []


def test_advance_triggers_fallback_when_stream_ends_early_without_error(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}early"
    local_file = make_temp_audio(temp_dir, "audio.webm")
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(61, vc)
    state = bot.get_state(61)
    streaming_track = make_track(title="403 난 곡", duration=213.0)
    state.current = streaming_track
    state.token = 11
    state.current_started_at = time.monotonic()  # 방금 시작

    calls = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: calls.append(t) or str(local_file))

    async def scenario():
        await bot.advance(guild, state, finished_token=11, error=None)
        assert calls == [streaming_track]
        assert state.current is not None
        assert state.current.local_path == str(local_file)
        assert state.current.retried_download is True
        assert len(vc.played) == 1
        assert vc.played[0]["source"].original.source == str(local_file)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "duration,elapsed,expect_fallback",
    [
        (60.0, 10.0, True),    # 30초 이상 곡이 min(30, 20)=20초 미만에서 끊김
        (600.0, 15.0, True),   # 아주 긴 곡도 20초 미만이면 실패
        (60.0, 25.0, False),   # 20초 이상 재생됐으면 정상 종료로 본다
        (213.0, 5.0, True),    # 재생 시작 후 8초 이내 종료
    ],
)
def test_advance_early_end_classification_without_error(
    duration, elapsed, expect_fallback, tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}cls"
    local_file = make_temp_audio(temp_dir, "audio.webm")
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(62, vc)
    state = bot.get_state(62)
    track = make_track(title="판정 곡", duration=duration)
    state.current = track
    state.token = 12
    state.current_started_at = time.monotonic() - elapsed
    calls = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: calls.append(t) or str(local_file))

    asyncio.run(bot.advance(guild, state, finished_token=12, error=None))

    assert (len(calls) == 1) is expect_fallback
    if expect_fallback:
        assert state.current is not None and state.current.local_path == str(local_file)
    else:
        assert state.current is None


def test_advance_does_not_fallback_for_short_video_normal_end(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(63, vc)
    state = bot.get_state(63)
    short_track = make_track(title="5초 영상", duration=5.0)
    next_track = make_track(title="다음 곡", duration=120.0)
    state.current = short_track
    state.token = 13
    state.queue.append(next_track)
    # 5초짜리 영상이 실제로 5초 재생되고 정상 종료됨 (8초 미만이지만 오탐하면 안 된다)
    state.current_started_at = time.monotonic() - 5.05
    calls = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: calls.append(t) or None)

    asyncio.run(bot.advance(guild, state, finished_token=13, error=None))

    assert calls == []
    assert state.current is next_track
    assert len(vc.played) == 1
    assert vc.played[0]["source"].original.stream_url == next_track.stream_url


def test_advance_does_not_fallback_when_skip_requested_early(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(64, vc)
    state = bot.get_state(64)
    track = make_track(title="스킵한 곡", duration=213.0)
    state.current = track
    state.token = 14
    state.current_started_at = time.monotonic() - 1.0
    state.skip_requested = True
    calls = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: calls.append(t) or None)

    asyncio.run(bot.advance(guild, state, finished_token=14, error=None))

    assert calls == []
    assert state.current is None


def test_advance_does_not_fallback_for_live_stream_end(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(65, vc)
    state = bot.get_state(65)
    live_track = make_track(title="라이브", duration=None, is_live=True)
    state.current = live_track
    state.token = 15
    state.current_started_at = time.monotonic() - 1.0
    calls = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: calls.append(t) or None)

    asyncio.run(bot.advance(guild, state, finished_token=15, error=None))

    assert calls == []
    assert state.current is None


# ---------------------------------------------------------------------------
# 3-2) yt-dlp → ffmpeg 파이프 실시간 스트리밍 (Bot UI 9.0)
# ---------------------------------------------------------------------------
def test_build_ytdlp_pipe_command_uses_module_ytdlp_stdout_and_ipv4(monkeypatch):
    monkeypatch.setattr(bot_module, "detect_ytdlp_js_runtime", lambda: None)
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    cmd = bot_module.build_ytdlp_pipe_command(url)

    assert cmd[:3] == [sys.executable, "-m", "yt_dlp"]
    assert "--no-playlist" in cmd
    assert "--quiet" in cmd
    assert "--no-warnings" in cmd
    assert "--force-ipv4" in cmd
    assert cmd[cmd.index("-f") + 1] == (
        "bestaudio[ext=webm]/bestaudio/best/worstaudio/worst"
    )
    assert cmd[cmd.index("-o") + 1] == "-"
    assert cmd[cmd.index("--buffer-size") + 1] == "64K"
    assert "--js-runtimes" not in cmd
    assert "--extractor-args" not in cmd
    assert cmd[-1] == url


def test_build_ytdlp_pipe_command_with_player_client_adds_extractor_args(monkeypatch):
    monkeypatch.setattr(bot_module, "detect_ytdlp_js_runtime", lambda: None)
    url = "https://www.youtube.com/watch?v=Y9CbnkkKIs0"
    cmd = bot_module.build_ytdlp_pipe_command(url, player_client="android")

    assert cmd[cmd.index("--extractor-args") + 1] == "youtube:player_client=android"
    assert cmd[cmd.index("--buffer-size") + 1] == "64K"
    assert cmd[cmd.index("-f") + 1] == (
        "bestaudio[ext=webm]/bestaudio/best/worstaudio/worst"
    )
    assert cmd[cmd.index("-o") + 1] == "-"
    assert cmd[-1] == url


def test_detect_ytdlp_js_runtime_prefers_deno_then_node(monkeypatch):
    monkeypatch.setattr(
        bot_module.shutil,
        "which",
        lambda name: {"deno": "/usr/bin/deno", "node": "/usr/bin/node"}.get(name),
    )
    assert bot_module.detect_ytdlp_js_runtime() == "deno"

    monkeypatch.setattr(
        bot_module.shutil,
        "which",
        lambda name: "/usr/bin/node" if name == "node" else None,
    )
    assert bot_module.detect_ytdlp_js_runtime() == "node"

    monkeypatch.setattr(bot_module.shutil, "which", lambda name: None)
    assert bot_module.detect_ytdlp_js_runtime() is None


def test_build_ytdlp_pipe_command_includes_js_runtimes_when_detected_and_omits_when_absent(
    monkeypatch,
):
    url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    for runtime in ("deno", "node"):
        monkeypatch.setattr(
            bot_module, "detect_ytdlp_js_runtime", lambda runtime=runtime: runtime
        )
        cmd = bot_module.build_ytdlp_pipe_command(url)
        assert cmd[cmd.index("--js-runtimes") + 1] == runtime

    monkeypatch.setattr(bot_module, "detect_ytdlp_js_runtime", lambda: None)
    cmd = bot_module.build_ytdlp_pipe_command(url)
    assert "--js-runtimes" not in cmd


def test_next_pipe_player_client_sequence_tries_android_web_embedded_web_safari():
    assert bot_module.PIPE_PLAYER_CLIENT_SEQUENCE == (
        None,
        "android",
        "web_embedded",
        "web_safari",
    )
    assert bot_module.PIPE_FALLBACK_PLAYER_CLIENTS == (
        "android",
        "web_embedded",
        "web_safari",
    )
    assert bot_module.next_pipe_player_client(None) == "android"
    assert bot_module.next_pipe_player_client("android") == "web_embedded"
    assert bot_module.next_pipe_player_client("web_embedded") == "web_safari"
    assert bot_module.next_pipe_player_client("web_safari") is None
    assert bot_module.next_pipe_player_client("tv") is None
    assert bot_module.next_pipe_player_client("web") is None

    # 설치된 yt-dlp 가 web_embedded 클라이언트를 실제로 알고 있어야 한다
    from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS

    for client in bot_module.PIPE_FALLBACK_PLAYER_CLIENTS:
        assert client in INNERTUBE_CLIENTS

    url = "https://www.youtube.com/watch?v=Y9CbnkkKIs0"
    for client in bot_module.PIPE_FALLBACK_PLAYER_CLIENTS:
        cmd = bot_module.build_ytdlp_pipe_command(url, player_client=client)
        assert cmd[cmd.index("--extractor-args") + 1] == f"youtube:player_client={client}"


def test_download_format_and_options_are_broadened_with_worst_fallback():
    assert bot_module.YTDL_DOWNLOAD_FORMAT == "bestaudio/best/worstaudio/worst"
    assert bot_module.YTDL_OPTIONS["format"] == "bestaudio/best/worstaudio/worst"
    assert bot_module.PIPE_YTDLP_FORMAT == (
        "bestaudio[ext=webm]/bestaudio/best/worstaudio/worst"
    )


def test_pipe_jitter_smoothing_constants():
    assert bot_module.PIPE_YTDLP_BUFFER_SIZE == "64K"
    assert bot_module.PIPE_PROCESS_BUFSIZE == 65536
    # 최신 Termux ffmpeg는 stdin 파이프(`-`)에 -thread_queue_size를 거부하므로 쓰지 않는다
    assert bot_module.PIPE_FFMPEG_BEFORE_OPTIONS is None
    # aresample=async=1:first_pts=0 는 곡 초반 배속 현상을 일으키므로 쓰지 않는다 (Bot UI 9.0)
    assert bot_module.PIPE_FFMPEG_OPTIONS == "-vn"
    assert bot_module.PIPE_FFMPEG_OPTIONS == bot_module.FFMPEG_OPTIONS
    assert "aresample" not in bot_module.PIPE_FFMPEG_OPTIONS
    assert "-af" not in bot_module.PIPE_FFMPEG_OPTIONS


def test_pipe_prebuffer_constant_is_0_6_seconds_of_pcm_frames():
    # 30프레임 × 20ms = 0.6초, 1프레임 = 48kHz × 2ch × 2bytes × 20ms = 3840바이트
    assert bot_module.PIPE_PREBUFFER_FRAMES == 15
    assert bot_module.PIPE_PREBUFFER_FRAME_MS == 20
    assert bot_module.PIPE_PREBUFFER_FRAME_BYTES == 3840
    assert bot_module.PIPE_PREBUFFER_FRAMES * bot_module.PIPE_PREBUFFER_FRAME_MS == 300
    assert len(FAKE_PCM_FRAME) == bot_module.PIPE_PREBUFFER_FRAME_BYTES


def test_piped_ytdl_source_prebuffer_collects_frames_in_order_and_read_drains_them_first(
    monkeypatch, fake_ytdlp_pipe_process
):
    frames = [b"frame-1", b"frame-2", b"frame-3", b"frame-4"]
    monkeypatch.setattr(
        bot_module.discord,
        "FFmpegPCMAudio",
        lambda source, **kwargs: FakeFFmpegPCMAudio(
            source, frames=list(frames), **kwargs
        ),
    )
    source = bot_module.PipedYTDLSource("https://www.youtube.com/watch?v=prebuf1")
    try:
        assert list(source._buffer) == []
        assert source.prebuffer(frames=3) == 3
        assert list(source._buffer) == frames[:3]
        assert source.audio.read_calls == 3

        # read() 는 audio.read() 를 다시 부르지 않고 선버퍼에서 순서대로 꺼낸다
        assert source.read() == b"frame-1"
        assert source.read() == b"frame-2"
        assert source.read() == b"frame-3"
        assert source.audio.read_calls == 3
        # 버퍼가 빈 뒤에야 audio.read() 에서 꺼낸다
        assert source.read() == b"frame-4"
        assert source.audio.read_calls == 4
        assert source.read() == b""
        assert source.audio.read_calls == 5
    finally:
        source.cleanup()


def test_piped_ytdl_source_prebuffer_stops_at_eof_and_is_cleared_by_cleanup(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(
        bot_module.discord,
        "FFmpegPCMAudio",
        lambda source, **kwargs: FakeFFmpegPCMAudio(
            source, frames=[b"a", b"b"], **kwargs
        ),
    )
    source = bot_module.PipedYTDLSource("https://www.youtube.com/watch?v=prebuf2")
    # 요청한 60프레임보다 먼저 EOF(b"")를 만나면 거기서 멈추고 모은 수만 돌려준다
    assert source.prebuffer() == 2
    assert list(source._buffer) == [b"a", b"b"]
    assert source.audio.read_calls == 3  # a, b, EOF
    source.cleanup()
    assert list(source._buffer) == []
    assert source.read() == b""
    assert source.prebuffer() == 0


def test_piped_ytdl_source_prebuffer_stops_when_cleanup_runs_midway(
    monkeypatch, fake_ytdlp_pipe_process
):
    holder = {}

    class CleanupDuringRead(FakeFFmpegPCMAudio):
        def read(self):
            self.read_calls += 1
            frame = self.frames.popleft() if self.frames else b""
            if self.read_calls == 2:
                holder["source"].cleanup()
            return frame

    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", CleanupDuringRead)
    source = bot_module.PipedYTDLSource("https://www.youtube.com/watch?v=prebuf3")
    holder["source"] = source
    assert source.prebuffer(frames=5) == 1
    assert source._closed is True
    assert list(source._buffer) == []
    assert source.read() == b""
    assert fake_ytdlp_pipe_process[0].terminate_calls == 1
    assert source.audio.cleanup_calls == 1


class GatedAudioSource(discord.AudioSource):
    """백그라운드 리더 테스트용 가짜 오디오 소스.

    `stall_at` 번째 read() 에서 이벤트가 풀릴 때까지 멈춰 스트림 지연을 흉내 낸다.
    """

    def __init__(self, frames, *, stall_at=None) -> None:
        self.frames = deque(frames)
        self.read_calls = 0
        self.stall_at = stall_at
        self.stall_entered = threading.Event()
        self.stall_release = threading.Event()
        self.cleanup_calls = 0
        self._stalled = False

    def read(self) -> bytes:
        self.read_calls += 1
        if self.stall_at is not None and not self._stalled and self.read_calls == self.stall_at:
            self._stalled = True
            self.stall_entered.set()
            self.stall_release.wait(timeout=5)
        if self.frames:
            return self.frames.popleft()
        return b""

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self.cleanup_calls += 1
        self.stall_release.set()


def test_background_buffer_constants_are_1_5_seconds_of_pcm_frames():
    # 75프레임 × 20ms = 1.5초, 무음 프레임 = 3840바이트
    assert bot_module.BACKGROUND_BUFFER_TARGET_FRAMES == 75
    assert bot_module.BACKGROUND_BUFFER_TARGET_FRAMES * bot_module.PIPE_PREBUFFER_FRAME_MS == 1500
    assert len(bot_module.BACKGROUND_BUFFER_SILENCE_FRAME) == bot_module.PIPE_PREBUFFER_FRAME_BYTES == 3840
    assert bot_module.BACKGROUND_BUFFER_READ_TIMEOUT_SECONDS <= 0.05


def test_background_reader_continuously_fills_ring_buffer_without_losing_frames():
    frames = [("frame-%03d" % index).encode() for index in range(120)]
    audio = GatedAudioSource(frames)
    source = bot_module.PrebufferedAudioSource(audio)

    # prebuffer() 는 예전처럼 동기적으로 정확히 요청한 프레임만 채운다
    assert source.prebuffer(frames=5) == 5
    assert audio.read_calls == 5
    assert source._reader_thread is None  # start_background_reader 전에는 스레드가 없다

    assert source.start_background_reader(max_frames=10) is True
    assert source.start_background_reader(max_frames=10) is False  # 멱등

    # 리더가 상한(10프레임)까지 미리 채워 둔다
    deadline = time.monotonic() + 2.0
    while len(source._buffer) < 10 and time.monotonic() < deadline:
        time.sleep(0.002)
    assert len(source._buffer) == 10
    assert source._buffer.maxlen == 10
    assert audio.read_calls == 5 + 5  # 선버퍼 5프레임 + 리더가 채운 5프레임
    # 잠시 더 기다려도 상한을 넘지 않고 오래된 프레임을 버리지도 않는다
    time.sleep(0.03)
    assert len(source._buffer) == 10
    assert audio.read_calls == 10

    # 꺼내는 대로 이어서 채워 120프레임 전부를 순서대로, 빠짐없이 받는다
    drained = []
    while True:
        chunk = source.read()
        if not chunk:
            break
        drained.append(chunk)
        time.sleep(0.001)  # 리더 스레드가 채울 틈을 살짝 준다
    assert drained == frames
    # EOF 뒤에는 리더 스레드가 스스로 끝난다
    thread = source._reader_thread
    assert thread is not None
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert source.read() == b""
    source.cleanup()


def test_background_reader_blocks_in_audio_read_without_holding_lock_and_stops_on_cleanup():
    frames = [b"f1", b"f2", b"f3", b"f4", b"f5", b"f6"]
    audio = GatedAudioSource(frames, stall_at=5)
    source = bot_module.PrebufferedAudioSource(audio)

    assert source.prebuffer(frames=2) == 2  # f1, f2
    assert source.start_background_reader(max_frames=4) is True
    deadline = time.monotonic() + 2.0
    while len(source._buffer) < 4 and time.monotonic() < deadline:
        time.sleep(0.002)
    assert list(source._buffer) == [b"f1", b"f2", b"f3", b"f4"]

    # 소비자가 한 프레임을 꺼내면 리더가 다시 읽다가 5번째 read() 에서 멈춰 선다
    assert source.read() == b"f1"
    assert audio.stall_entered.wait(timeout=2.0)
    assert source._reader_busy is True
    thread = source._reader_thread
    assert thread is not None and thread.is_alive()

    # 리더가 audio.read() 안에서 멈춰 있어도 락을 잡고 있지 않아 cleanup() 이 곧바로 돌아온다
    started = time.monotonic()
    source.cleanup()
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
    assert source._closed is True
    assert list(source._buffer) == []
    assert source.read() == b""
    assert audio.cleanup_calls == 1
    # audio.cleanup() 이 멈춰 있던 read() 를 깨우면 리더 스레드가 끝난다 (스레드 누수 없음)
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    # cleanup() 을 여러 번 불러도 안전하다
    source.cleanup()
    assert audio.cleanup_calls == 1


def test_background_reader_read_returns_quickly_with_silence_when_stream_stalls_then_resumes():
    frames = [b"a1", b"a2", b"a3", b"a4", b"a5"]
    audio = GatedAudioSource(frames, stall_at=3)
    source = bot_module.PrebufferedAudioSource(audio)

    assert source.prebuffer(frames=2) == 2  # a1, a2
    assert source.start_background_reader(max_frames=2) is True
    assert source.read() == b"a1"  # 공간이 나 리더가 3번째 read() 에서 멈춘다
    assert audio.stall_entered.wait(timeout=2.0)
    assert source.read() == b"a2"  # 버퍼에 남은 마지막 프레임

    # 버퍼가 비었고 리더가 멈춰 있어도 read() 는 길게 막히지 않고 무음 프레임으로 박자를 지킨다
    started = time.monotonic()
    chunk = source.read()
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert chunk == bot_module.BACKGROUND_BUFFER_SILENCE_FRAME
    assert len(chunk) == bot_module.PIPE_PREBUFFER_FRAME_BYTES == 3840

    # 스트림이 다시 살아나면 실제 프레임으로 이어서 재생한다
    audio.stall_release.set()
    got = []
    deadline = time.monotonic() + 2.0
    while len(got) < 3 and time.monotonic() < deadline:
        piece = source.read()
        if piece == b"":
            break
        if piece != bot_module.BACKGROUND_BUFFER_SILENCE_FRAME:
            got.append(piece)
        else:
            time.sleep(0.002)
    assert got == [b"a3", b"a4", b"a5"]

    # EOF 뒤에는 b"" 를 돌려주고 리더 스레드는 끝난다
    deadline = time.monotonic() + 2.0
    while not source._eof and time.monotonic() < deadline:
        time.sleep(0.002)
    assert source.read() == b""
    thread = source._reader_thread
    assert thread is not None
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    source.cleanup()


def test_background_reader_flag_starts_lazily_on_first_read_after_prebuffer():
    frames = [("x%03d" % index).encode() for index in range(100)]
    audio = GatedAudioSource(frames)
    source = bot_module.PrebufferedAudioSource(audio, background_reader=True)

    assert source.prebuffer(frames=3) == 3
    assert source._reader_thread is None  # prebuffer 는 동기만 하고 스레드를 켜지 않는다
    assert source.read() == b"x000"     # 첫 read() 에서 백그라운드 리더가 시작된다
    assert source._reader_thread is not None
    deadline = time.monotonic() + 2.0
    while len(source._buffer) < source._background_target and time.monotonic() < deadline:
        time.sleep(0.002)
    assert len(source._buffer) == source._background_target == bot_module.BACKGROUND_BUFFER_TARGET_FRAMES == 75
    source.cleanup()
    assert source._reader_thread is not None
    source._reader_thread.join(timeout=2.0)
    assert not source._reader_thread.is_alive()


def test_piped_ytdl_source_does_not_pass_aresample_or_thread_queue_size_to_ffmpeg(
    monkeypatch, fake_ytdlp_pipe_process
):
    calls = []

    class RecordingFFmpegPCMAudio(FakeFFmpegPCMAudio):
        def __init__(self, source, **kwargs):
            calls.append(kwargs)
            super().__init__(source, **kwargs)

    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", RecordingFFmpegPCMAudio)
    url = "https://www.youtube.com/watch?v=pipe820"
    source = bot_module.PipedYTDLSource(url)
    try:
        assert len(calls) == 1
        kwargs = calls[0]
        # -thread_queue_size 는 before_options·options 어디에도 넘기지 않는다
        assert not kwargs.get("before_options")
        assert "-thread_queue_size" not in str(kwargs.get("before_options") or "")
        assert "-thread_queue_size" not in str(kwargs.get("options") or "")
        assert kwargs["pipe"] is True
        assert kwargs["options"] == "-vn"
        # 초반 배속 현상을 일으키던 aresample 필터도 넘기지 않는다
        assert "aresample" not in kwargs["options"]
        assert "-af" not in kwargs["options"]
        assert "aresample" not in str(kwargs.get("before_options") or "")
        assert source.audio.before_options is None
        assert source.audio.options == "-vn"
        # 버퍼 크기 보정은 그대로 유지한다
        assert source.command[source.command.index("--buffer-size") + 1] == "64K"
        assert source.command[source.command.index("-o") + 1] == "-"
        assert kwargs["executable"] == "ffmpeg"
        assert bot_module.PIPE_PROCESS_BUFSIZE == 65536
    finally:
        source.cleanup()


def test_spawn_ytdlp_pipe_process_uses_64k_buffer_and_stderr_pipe(monkeypatch):
    captured = {}

    class FakePopen:
        def __init__(self, command, **kwargs):
            captured["command"] = command
            captured["kwargs"] = kwargs

    monkeypatch.setattr(bot_module.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(
        bot_module, "spawn_ytdlp_pipe_process", _ORIGINAL_SPAWN_YTDLP_PIPE_PROCESS
    )

    bot_module.spawn_ytdlp_pipe_process(["python3", "-m", "yt_dlp"])

    assert captured["command"] == ["python3", "-m", "yt_dlp"]
    kwargs = captured["kwargs"]
    assert kwargs["bufsize"] == 65536
    assert kwargs["stderr"] == subprocess.PIPE
    assert kwargs["stdout"] == subprocess.PIPE
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_pipe_stderr_drain_reads_large_stderr_without_blocking():
    script = (
        "import sys\n"
        "sys.stderr.write('START-OF-STDERR\\n')\n"
        "sys.stderr.write('noise-' * 40000)\n"
        "sys.stderr.write('\\nERROR: [youtube] Y9CbnkkKIs0: Sign in to confirm "
        "you’re not a bot. HTTP Error 403: Forbidden\\n')\n"
        "sys.exit(1)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        bufsize=bot_module.PIPE_PROCESS_BUFSIZE,
    )
    drain = bot_module.PipeStderrDrain(proc.stderr)
    try:
        # stderr 를 계속 비우지 않으면 큰 출력에서 파이프가 막혀 끝나지 않는다
        assert proc.wait(timeout=5) == 1
        tail = drain.tail(bot_module.PIPE_STDERR_LOG_LIMIT, wait_timeout=2.0)
    finally:
        try:
            proc.stderr.close()
        except Exception:
            pass

    assert "403: Forbidden" in tail
    assert "not a bot" in tail
    assert len(tail) <= bot_module.PIPE_STDERR_LOG_LIMIT
    assert "START-OF-STDERR" not in tail


def test_piped_ytdl_source_failure_snapshot_logs_stderr_tail(monkeypatch, caplog):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    stderr_bytes = (
        "WARNING: noise " * 1000
        + "\nERROR: [youtube] Y9CbnkkKIs0: Sign in to confirm you’re not a bot. "
        "HTTP Error 403: Forbidden\n"
    ).encode("utf-8")

    def spawn(command):
        proc = FakePipeProcess(command)
        proc.returncode = 1
        proc.stderr = io.BytesIO(stderr_bytes)
        return proc

    monkeypatch.setattr(bot_module, "spawn_ytdlp_pipe_process", spawn)
    url = "https://www.youtube.com/watch?v=Y9CbnkkKIs0"
    source = bot_module.PipedYTDLSource(url)

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        snapshot = source.failure_snapshot()

    assert snapshot is not None
    assert snapshot["returncode"] == 1
    assert snapshot["player_client"] is None
    assert "403: Forbidden" in snapshot["stderr"]
    assert len(snapshot["stderr"]) <= bot_module.PIPE_STDERR_LOG_LIMIT
    logged = [
        record.getMessage()
        for record in caplog.records
        if "yt-dlp 파이프 비정상 종료" in record.getMessage()
    ]
    assert len(logged) == 1
    assert "403: Forbidden" in logged[0]

    source.cleanup()
    # 같은 실패를 정리 단계에서 또 로그로 남기지 않는다
    assert sum(
        1
        for record in caplog.records
        if "yt-dlp 파이프 비정상 종료" in record.getMessage()
    ) == 1


def test_piped_ytdl_source_normal_exit_does_not_log_failure(monkeypatch, caplog):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    def spawn(command):
        proc = FakePipeProcess(command)
        proc.returncode = 0
        proc.stderr = io.BytesIO(b"INFO: download complete\n")
        return proc

    monkeypatch.setattr(bot_module, "spawn_ytdlp_pipe_process", spawn)
    source = bot_module.PipedYTDLSource("https://www.youtube.com/watch?v=ok123")

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        assert source.failure_snapshot() is None
        source.cleanup()

    assert not any(
        "yt-dlp 파이프 비정상 종료" in record.getMessage()
        for record in caplog.records
    )


def test_advance_retries_pipe_through_android_web_embedded_web_safari_silently_then_local_fallback(
    monkeypatch, caplog
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    spawned = []
    stderr_bytes = (
        b"ERROR: [youtube] Y9CbnkkKIs0: Sign in to confirm you're not a bot. "
        b"HTTP Error 403: Forbidden\n"
    )

    def spawn(command):
        proc = FakePipeProcess(command)
        proc.stderr = io.BytesIO(stderr_bytes)
        proc.returncode = 1 if len(spawned) == 0 else None
        spawned.append(proc)
        return proc

    monkeypatch.setattr(bot_module, "spawn_ytdlp_pipe_process", spawn)

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(70, vc)
    state = bot.get_state(70)
    channel = FakeChannel()
    state.text_channel = channel
    track = make_pipe_track(title="403 곡", duration=213.0)
    state.queue.append(track)
    download_calls = []
    monkeypatch.setattr(
        bot, "_download_track_sync", lambda t: download_calls.append(t) or None
    )

    async def fail_current_and_advance():
        spawned[-1].returncode = 1
        state.current_started_at = time.monotonic()
        vc.playing = False
        await bot.advance(guild, state, finished_token=state.token, error=None)
        await asyncio.sleep(0.01)

    async def scenario():
        await bot.advance(guild, state)
        assert state.current is track
        assert len(vc.played) == 1
        first_source = vc.played[0]["source"].original
        assert first_source.player_client is None
        assert "--extractor-args" not in spawned[0].command

        # 첫 파이프의 yt-dlp 가 403·봇 확인으로 스스로 비정상 종료한 상황
        with caplog.at_level(logging.WARNING, logger="music-bot"):
            await fail_current_and_advance()

        # 임시 파일 없이 같은 곡을 android → web_embedded → web_safari 파이프로 차례로 재시도한다
        assert download_calls == []
        assert len(spawned) == 2
        retry_cmd = spawned[1].command
        assert retry_cmd[retry_cmd.index("--extractor-args") + 1] == (
            "youtube:player_client=android"
        )
        assert len(vc.played) == 2
        second_source = vc.played[1]["source"].original
        assert isinstance(second_source, bot_module.PipedYTDLSource)
        assert second_source.player_client == "android"
        retry_track = state.current
        assert retry_track is not track
        assert retry_track.title == track.title
        assert retry_track.pipe_player_client == "android"
        assert first_source._closed is True
        # 중간 클라이언트 재시도는 디스코드에 보내지 않고 Termux 로그에만 남긴다
        assert channel.sent == []
        assert any(
            "android 클라이언트로 1회 재시도" in record.getMessage()
            for record in caplog.records
        )
        assert any(
            "403: Forbidden" in record.getMessage() for record in caplog.records
        )

        previous_source = second_source
        previous_track = retry_track
        for index, client in enumerate(("web_embedded", "web_safari"), start=2):
            await fail_current_and_advance()
            assert len(spawned) == index + 1
            retry_cmd = spawned[-1].command
            assert retry_cmd[retry_cmd.index("--extractor-args") + 1] == (
                f"youtube:player_client={client}"
            )
            assert len(vc.played) == index + 1
            current_source = vc.played[-1]["source"].original
            assert isinstance(current_source, bot_module.PipedYTDLSource)
            assert current_source.player_client == client
            assert previous_source._closed is True
            retry_track = state.current
            assert retry_track is not previous_track
            assert retry_track.title == track.title
            assert retry_track.pipe_player_client == client
            assert channel.sent == []
            assert any(
                f"{client} 클라이언트로 1회 재시도" in record.getMessage()
                for record in caplog.records
            )
            assert download_calls == []
            previous_source = current_source
            previous_track = retry_track

        # web_safari 파이프도 실패하면 더 시도하지 않고 로컬 다운로드 폴백을 시도한다
        await fail_current_and_advance()

        assert len(spawned) == 4
        assert download_calls == [previous_track]
        assert state.current is None
        # 로컬 폴백 시도도 조용히 넘기고, 모두 실패해 건너뛸 때만 디스코드에 한 줄 보낸다
        assert len(channel.sent) == 1
        assert (
            "재생 중 문제가 생겨 다음 곡으로 넘어갔어요"
            in str(channel.sent[0].get("content"))
        )
        assert any(
            "임시 파일 다운로드 폴백 시도" in record.getMessage()
            for record in caplog.records
        )
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())


def test_piped_ytdl_source_cleanup_terminates_process_and_closes_stdout(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    url = "https://www.youtube.com/watch?v=pipe123"

    source = bot_module.PipedYTDLSource(url)

    assert len(fake_ytdlp_pipe_process) == 1
    proc = fake_ytdlp_pipe_process[0]
    assert proc.command == bot_module.build_ytdlp_pipe_command(url)
    assert isinstance(source.audio, FakeFFmpegPCMAudio)
    assert source.audio.source is proc.stdout
    assert source.audio.pipe is True
    assert source.audio.before_options == bot_module.PIPE_FFMPEG_BEFORE_OPTIONS
    assert source.audio.options == bot_module.PIPE_FFMPEG_OPTIONS
    # 선버퍼링 전에는 버퍼가 비어 있고, read() 는 audio.read() 에서 프레임을 꺼낸다
    assert list(source._buffer) == []
    assert source.read() == FAKE_PCM_FRAME
    assert source.audio.read_calls == 1
    assert source.is_opus() is False

    # 선버퍼링으로 채운 프레임은 cleanup() 이 지우고, 그 뒤 read() 는 b"" 다
    assert source.prebuffer(frames=2) == 2
    assert len(source._buffer) == 2

    source.cleanup()
    source.cleanup()  # 여러 번 불러도 안전하다

    assert source._closed is True
    assert list(source._buffer) == []
    assert source.read() == b""
    assert proc.terminate_calls == 1
    assert proc.kill_calls == 0
    assert proc.wait_calls
    assert source.audio.cleanup_calls == 1
    assert proc.stdout.closed


def test_advance_plays_stream_track_through_ytdlp_pipe_without_temp_file(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(66, vc)
    state = bot.get_state(66)
    channel = FakeChannel()
    state.text_channel = channel
    track = make_pipe_track(title="파이프 곡")
    state.queue.append(track)
    download_calls = []
    monkeypatch.setattr(
        bot, "_download_track_sync", lambda t: download_calls.append(t) or None
    )

    async def scenario():
        await bot.advance(guild, state)
        await asyncio.sleep(0.05)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    assert download_calls == []
    assert bot._temp_files == set()
    assert len(fake_ytdlp_pipe_process) == 1
    proc = fake_ytdlp_pipe_process[0]
    assert proc.command[:3] == [sys.executable, "-m", "yt_dlp"]
    assert proc.command[proc.command.index("-o") + 1] == "-"
    assert proc.command[-1] == track.webpage_url
    assert track.stream_url not in proc.command

    assert len(vc.played) == 1
    played = vc.played[0]["source"]
    assert isinstance(played, discord.PCMVolumeTransformer)
    assert played.volume == pytest.approx(1.0)
    assert isinstance(played.original, bot_module.PipedYTDLSource)
    assert played.original.webpage_url == track.webpage_url
    assert isinstance(played.original.audio, FakeFFmpegPCMAudio)
    assert played.original.audio.pipe is True
    assert played.original.audio.source is proc.stdout
    assert played.original.audio.before_options == bot_module.PIPE_FFMPEG_BEFORE_OPTIONS
    assert played.original.audio.options == bot_module.PIPE_FFMPEG_OPTIONS
    assert not any("임시로 내려받아" in str(m.get("content")) for m in channel.sent)
    assert not any("스트리밍 재생에 실패" in str(m.get("content")) for m in channel.sent)
    # 재생을 시작하기 전에 0.6초(30프레임)를 미리 채워 두었고, Bot UI 12.0 부터는
    # 재생 중 백그라운드 리더가 링 버퍼(최대 75프레임 = 1.5초)로 남은 프레임을 계속 채운다
    original = played.original
    assert original._background_enabled is True
    assert original.audio.read_calls >= bot_module.PIPE_PREBUFFER_FRAMES == 15
    deadline = time.monotonic() + 2.0
    while not original._eof and time.monotonic() < deadline:
        time.sleep(0.005)
    assert original._eof is True
    drained = []
    while True:
        chunk = original.read()
        if not chunk:
            break
        drained.append(chunk)
    # 선버퍼 30프레임 + 백그라운드 리더가 채운 34프레임 = 64프레임이 빠짐없이 나온다
    assert len(drained) == 64
    assert drained[0] == FAKE_PCM_FRAME
    original.cleanup()


def test_advance_finishes_prebuffer_before_calling_voice_client_play(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    order = []
    original_prebuffer = bot_module.PipedYTDLSource.prebuffer

    def spy_prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES):
        result = original_prebuffer(self, frames)
        order.append(("prebuffer", result))
        return result

    monkeypatch.setattr(bot_module.PipedYTDLSource, "prebuffer", spy_prebuffer)

    class RecordingVoiceClient(FakeVoiceClient):
        def play(self, source, after=None):
            order.append(("play", len(getattr(source.original, "_buffer", []))))
            super().play(source, after)

    bot = bot_module.MusicBot()
    vc = RecordingVoiceClient()
    guild = FakeGuild(71, vc)
    state = bot.get_state(71)
    state.queue.append(make_pipe_track(title="선버퍼 곡"))
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: None)

    async def scenario():
        await bot.advance(guild, state)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    # prebuffer 가 30프레임을 다 채운 뒤에야 voice_client.play() 가 불린다
    assert order == [("prebuffer", 15), ("play", 15)]
    assert len(vc.played) == 1
    source = vc.played[0]["source"].original
    assert isinstance(source, bot_module.PipedYTDLSource)
    # 선버퍼링 30프레임이 끝난 상태이고, play() 뒤 백그라운드 리더가 이어서 채운다
    assert source.audio.read_calls >= bot_module.PIPE_PREBUFFER_FRAMES == 15
    # play() 직후 첫 read() 는 버퍼에서 바로 나와 멈추지 않는다
    assert source.read() == FAKE_PCM_FRAME
    source.cleanup()


def test_advance_prebuffer_zero_frame_eof_logs_failure_and_retries_next_client_without_playing(
    monkeypatch, caplog
):
    spawned = []
    stderr_bytes = (
        b"ERROR: [youtube] Y9CbnkkKIs0: Sign in to confirm you're not a bot. "
        b"HTTP Error 403: Forbidden\n"
    )

    def spawn(command):
        proc = FakePipeProcess(command)
        proc.stderr = io.BytesIO(stderr_bytes)
        proc.returncode = 1 if len(spawned) == 0 else None
        spawned.append(proc)
        return proc

    monkeypatch.setattr(bot_module, "spawn_ytdlp_pipe_process", spawn)

    audio_sources = []

    class StartupFailingThenOkFFmpeg(FakeFFmpegPCMAudio):
        def __init__(self, source, **kwargs):
            # 첫 시도(yt-dlp 403)는 ffmpeg 가 즉시 EOF 를 내 0프레임이다
            frames = [] if len(audio_sources) == 0 else None
            super().__init__(source, frames=frames, **kwargs)
            audio_sources.append(self)

    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", StartupFailingThenOkFFmpeg)

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(72, vc)
    state = bot.get_state(72)
    channel = FakeChannel()
    state.text_channel = channel
    track = make_pipe_track(title="선버퍼 실패 곡", duration=213.0)
    state.queue.append(track)
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: None)

    async def scenario():
        with caplog.at_level(logging.WARNING, logger="music-bot"):
            await bot.advance(guild, state)
            await asyncio.sleep(0.01)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    # 첫 파이프는 play() 를 부르지 않고 바로 정리됐다 (가짜 재생 없음)
    assert len(spawned) == 2
    assert audio_sources[0].read_calls == 1  # 즉시 EOF 한 번으로 0프레임 판정
    assert audio_sources[0].cleanup_calls == 1
    assert spawned[0].stdout.closed
    assert len(vc.played) == 1
    played = vc.played[0]["source"].original
    assert isinstance(played, bot_module.PipedYTDLSource)
    assert played.player_client == "android"
    assert state.current is not track
    assert state.current.pipe_player_client == "android"
    assert state.current.title == track.title
    # 0프레임 시작 실패도 yt-dlp 실패 스냅샷과 선버퍼 실패가 로그에 남는다
    assert any(
        "yt-dlp 파이프 비정상 종료(code=1" in record.getMessage()
        for record in caplog.records
    )
    assert any("403: Forbidden" in record.getMessage() for record in caplog.records)
    assert any("선버퍼 0프레임" in record.getMessage() for record in caplog.records)
    # 중간 재시도는 Termux 로그에만 남기고 디스코드에는 보내지 않는다
    assert channel.sent == []
    assert any(
        "android 클라이언트로 1회 재시도" in record.getMessage()
        for record in caplog.records
    )


def test_advance_prebuffer_zero_frame_eof_falls_back_to_local_download_when_no_next_client(
    tmp_path, monkeypatch, caplog
):
    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}prebuffail"
    local_file = make_temp_audio(temp_dir, "audio.webm")

    spawned = []

    def spawn(command):
        proc = FakePipeProcess(command)
        proc.stderr = io.BytesIO(b"ERROR: Sign in to confirm you're not a bot.\n")
        proc.returncode = 1
        spawned.append(proc)
        return proc

    monkeypatch.setattr(bot_module, "spawn_ytdlp_pipe_process", spawn)

    class EmptyFFmpegPCMAudio(FakeFFmpegPCMAudio):
        def __init__(self, source, **kwargs):
            super().__init__(source, frames=[], **kwargs)

    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", EmptyFFmpegPCMAudio)

    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(75, vc)
    state = bot.get_state(75)
    channel = FakeChannel()
    state.text_channel = channel
    # 마지막 클라이언트(web_safari)라서 다음 클라이언트가 없어 바로 로컬 폴백으로 간다
    track = make_pipe_track(
        title="마지막 클라이언트 실패 곡", duration=213.0, pipe_player_client="web_safari"
    )
    state.queue.append(track)
    download_calls = []
    monkeypatch.setattr(
        bot, "_download_track_sync", lambda t: download_calls.append(t) or str(local_file)
    )

    async def scenario():
        with caplog.at_level(logging.WARNING, logger="music-bot"):
            await bot.advance(guild, state)
            await asyncio.sleep(0.01)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    assert len(spawned) == 1
    assert spawned[0].stdout.closed
    assert any("선버퍼 0프레임" in record.getMessage() for record in caplog.records)
    assert download_calls == [track]
    assert len(vc.played) == 1
    fallback_source = vc.played[0]["source"]
    assert isinstance(fallback_source.original, EmptyFFmpegPCMAudio)
    assert fallback_source.original.source == str(local_file)
    assert state.current is not None
    assert state.current.local_path == str(local_file)
    assert state.current.retried_download is True
    # 숨은 로컬 폴백도 디스코드 알림 없이 조용히 재시도한다
    assert channel.sent == []
    assert any(
        "임시 파일 다운로드 폴백 시도" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize("cancel_kind", ["skip", "stop_or_leave", "disconnect", "cleanup"])
def test_advance_does_not_call_play_when_playback_cancelled_during_prebuffer(
    monkeypatch, fake_ytdlp_pipe_process, cancel_kind
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(73, vc)
    state = bot.get_state(73)
    state.queue.append(make_pipe_track(title="선버퍼 중 취소될 곡"))
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: None)

    def fake_prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES):
        if cancel_kind == "skip":
            state.skip_requested = True
        elif cancel_kind == "stop_or_leave":
            # ?정지·?나가기는 state.token 을 올려 진행 중인 재생을 무효로 만든다
            state.token += 1
        elif cancel_kind == "disconnect":
            vc.connected = False
        elif cancel_kind == "cleanup":
            self.cleanup()
        return 3

    monkeypatch.setattr(bot_module.PipedYTDLSource, "prebuffer", fake_prebuffer)

    async def scenario():
        await bot.advance(guild, state)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    assert vc.played == []
    assert state.current is None
    assert state.current_source is None
    assert fake_ytdlp_pipe_process[0].terminate_calls == 1


def test_advance_falls_back_to_temp_download_once_when_pipe_stream_ends_early(
    tmp_path, monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    temp_dir = tmp_path / f"{bot_module.TEMP_AUDIO_PREFIX}pipefail"
    local_file = make_temp_audio(temp_dir, "audio.webm")
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(67, vc)
    state = bot.get_state(67)
    channel = FakeChannel()
    state.text_channel = channel
    track = make_pipe_track(title="파이프 실패 곡", duration=213.0)
    state.queue.append(track)
    download_calls = []
    monkeypatch.setattr(
        bot, "_download_track_sync", lambda t: download_calls.append(t) or str(local_file)
    )

    async def scenario():
        await bot.advance(guild, state)
        await asyncio.sleep(0.05)
        assert state.current is track
        pipe_source = vc.played[0]["source"].original
        proc = fake_ytdlp_pipe_process[0]

        # 곡 시작 직후 파이프 스트림이 비정상 종료(error=None)된 상황
        state.current_started_at = time.monotonic()
        vc.playing = False
        await bot.advance(guild, state, finished_token=state.token, error=None)
        await asyncio.sleep(0.02)

        assert download_calls == [track]
        assert state.current is not None
        assert state.current.local_path == str(local_file)
        assert state.current.retried_download is True
        assert len(vc.played) == 2
        fallback_source = vc.played[1]["source"]
        assert isinstance(fallback_source.original, FakeFFmpegPCMAudio)
        assert fallback_source.original.source == str(local_file)
        assert fallback_source.original.before_options == bot_module.FFMPEG_LOCAL_BEFORE_OPTIONS
        # 파이프 소스와 yt-dlp 프로세스는 정리된다
        assert pipe_source._closed is True
        assert proc.terminate_calls == 1
        assert proc.stdout.closed
        # 로컬 폴백 재시도도 조용히 진행되어 디스코드 메시지가 없다
        assert channel.sent == []

        # 폴백으로 내려받은 곡도 비정상 종료되면 두 번 다시 내려받지 않고 한 줄 알린다
        vc.playing = False
        state.current_started_at = time.monotonic()
        await bot.advance(
            guild,
            state,
            finished_token=state.token,
            error=discord.FFmpegProcessError("FFmpeg exited with code 8"),
        )
        await asyncio.sleep(0.01)
        assert len(download_calls) == 1
        assert state.current is None
        assert not local_file.exists()
        assert len(channel.sent) == 1
        assert (
            "재생 중 문제가 생겨 다음 곡으로 넘어갔어요"
            in str(channel.sent[0].get("content"))
        )
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())


def test_skip_kills_pipe_process_without_fallback(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(68, vc)
    ctx = FakeContext(guild)
    state = bot.get_state(68)
    state.queue.append(make_pipe_track(title="건너뛸 파이프 곡", duration=213.0))
    calls = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: calls.append(t) or None)

    async def scenario():
        await bot.advance(guild, state)
        proc = fake_ytdlp_pipe_process[0]
        await bot.handle_skip(ctx)
        # discord.py 에서는 vc.stop() 뒤 after 콜백이 advance 를 부른다
        await bot.advance(guild, state, finished_token=state.token, error=None)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    assert calls == []
    assert fake_ytdlp_pipe_process[0].terminate_calls == 1
    assert fake_ytdlp_pipe_process[0].stdout.closed
    assert state.current is None


def test_stop_kills_pipe_process_without_fallback(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(69, vc)
    ctx = FakeContext(guild)
    state = bot.get_state(69)
    state.queue.append(make_pipe_track(title="멈출 파이프 곡", duration=213.0))
    calls = []
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: calls.append(t) or None)

    async def scenario():
        await bot.advance(guild, state)
        token = state.token
        proc = fake_ytdlp_pipe_process[0]
        await bot.handle_stop(ctx)
        # discord.py 에서는 vc.stop() 뒤 after 콜백이 advance 를 부른다
        await bot.advance(guild, state, finished_token=token, error=None)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    assert calls == []
    assert fake_ytdlp_pipe_process[0].terminate_calls == 1
    assert fake_ytdlp_pipe_process[0].stdout.closed
    assert state.current is None


# ---------------------------------------------------------------------------
# 4) 429 대기 중에도 재생 흐름(advance)이 밀리지 않는다
# ---------------------------------------------------------------------------
class SlowFakeMessage(FakeMessage):
    def __init__(self, delay: float = 5.0) -> None:
        super().__init__()
        self.delay = delay
        self.edit_started = 0

    async def edit(self, **kwargs) -> None:
        self.edit_started += 1
        await asyncio.sleep(self.delay)
        self.edits.append(kwargs)


class SlowChannel(FakeChannel):
    def __init__(self) -> None:
        super().__init__()
        self.send_started = 0

    async def send(self, content=None, **kwargs):
        self.send_started += 1
        await asyncio.sleep(5.0)
        return await super().send(content, **kwargs)


def test_advance_does_not_wait_for_slow_player_edit_or_notify(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    monkeypatch.setattr(bot_module, "PLAYER_EDIT_DEBOUNCE_SECONDS", 0.01)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(70, vc)
    channel = SlowChannel()
    state = bot.get_state(70)
    state.text_channel = channel
    state.player_message = SlowFakeMessage(delay=5.0)
    first = make_pipe_track(title="첫 곡", duration=60.0)
    second = make_pipe_track(title="두 번째 곡", duration=120.0)
    state.queue.extend([first, second])
    monkeypatch.setattr(bot, "_download_track_sync", lambda t: None)

    async def scenario():
        # 플레이어 메시지 PATCH가 5초 걸려도 advance는 바로 반환한다
        await asyncio.wait_for(bot.advance(guild, state), timeout=0.5)
        assert state.current is first
        await asyncio.sleep(0.05)
        assert state.player_message.edit_started >= 1

        # 첫 곡이 조기 종료(403)돼 알림(channel.send 5초 지연)과 폴백을 거쳐도
        # 다음 곡 전환은 느린 HTTP 응답을 기다리지 않는다
        state.current_started_at = time.monotonic()
        state.skip_requested = False
        vc.playing = False
        await asyncio.wait_for(
            bot.advance(guild, state, finished_token=state.token, error=None),
            timeout=0.5,
        )
        assert state.current is second
        await asyncio.sleep(0.05)
        assert channel.send_started >= 1

        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5) 명령어 접두사 (?)
# ---------------------------------------------------------------------------
def _make_bot_with_fake_user(name: str = "testbot", user_id: int = 999):
    bot = bot_module.MusicBot()
    bot._connection.user = types.SimpleNamespace(id=user_id, name=name)
    return bot


def _make_prefix_message(content: str):
    return types.SimpleNamespace(
        content=content,
        author=types.SimpleNamespace(id=1),
        guild=None,
        channel=None,
        attachments=[],
        _state=None,
    )


@pytest.fixture
def registered_bot(monkeypatch):
    """명령어가 등록된 모듈 전역 봇에 가짜 사용자 정보를 붙여 반환한다."""
    monkeypatch.setattr(
        bot_module.bot._connection,
        "user",
        types.SimpleNamespace(id=999, name="testbot"),
    )
    return bot_module.bot


def test_default_command_prefix_is_question_mark():
    assert bot_module.BOT_PREFIX == "?"
    assert not hasattr(bot_module, "PREFIX")


def test_termux_prefix_env_var_is_not_used_for_bot_prefix():
    termux_prefix = "/data/data/com.termux/files/usr"
    assert bot_module.resolve_bot_prefix({"PREFIX": termux_prefix}) == "?"
    assert bot_module.resolve_bot_prefix({"PREFIX": termux_prefix, "BOT_PREFIX": "!"}) == "!"
    assert bot_module.resolve_bot_prefix({"BOT_PREFIX": "  "}) == "?"
    assert bot_module.resolve_bot_prefix({}) == "?"


def test_import_with_termux_prefix_env_keeps_question_mark_prefix_and_help(monkeypatch):
    monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
    monkeypatch.delenv("BOT_PREFIX", raising=False)

    script = (
        "import asyncio, bot\n"
        "class C:\n"
        "    def __init__(self): self.sent = []\n"
        "    async def send(self, *a, **k): self.sent.append((a, k))\n"
        "    async def defer(self, **k): pass\n"
        "ctx = C()\n"
        "asyncio.run(bot.help_command.callback(ctx))\n"
        "embed = ctx.sent[-1][1]['embed']\n"
        "print(bot.BOT_PREFIX)\n"
        "print(embed.title)\n"
        "print(embed.fields[0].name)\n"
        "ok = (embed.description is None\n"
        "      and all(f.name.startswith('?') for f in embed.fields)\n"
        "      and '/data/data' not in str(embed.to_dict()))\n"
        "print('OK' if ok else 'BAD')\n"
    )
    env = os.environ.copy()
    env["PREFIX"] = "/data/data/com.termux/files/usr"
    env.pop("BOT_PREFIX", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "?"
    assert lines[1] == "음악 명령어 · Bot UI 17.4"
    assert lines[2].startswith("?재생")
    assert lines[-1] == "OK"

    # BOT_PREFIX 를 명시하면 Termux PREFIX 가 있어도 그 값이 쓰인다
    env["BOT_PREFIX"] = "!"
    result_explicit = subprocess.run(
        [sys.executable, "-c", "import bot; print(bot.BOT_PREFIX)"],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result_explicit.stdout.strip() == "!"


def test_music_bot_instance_ignores_termux_prefix_env(monkeypatch):
    monkeypatch.setenv("PREFIX", "/data/data/com.termux/files/usr")
    monkeypatch.delenv("BOT_PREFIX", raising=False)
    monkeypatch.setattr(bot_module, "BOT_PREFIX", bot_module.resolve_bot_prefix())
    bot = _make_bot_with_fake_user()

    prefixes = asyncio.run(bot.get_prefix(_make_prefix_message("?재생")))
    assert "?" in prefixes
    assert all("/data/data" not in prefix for prefix in prefixes)


@pytest.mark.parametrize(
    "content,expected_command,expected_with",
    [
        ("?재생 아이유 좋은날", "재생", "재생"),
        ("?p 아이유 좋은날", "재생", "p"),
        ("?play 아이유 좋은날", "재생", "play"),
        ("?볼륨 50", "볼륨", "볼륨"),
        ("?v 30", "볼륨", "v"),
        ("?도움말", "도움말", "도움말"),
    ],
)
def test_question_mark_prefix_parses_commands_and_aliases(
    registered_bot, content, expected_command, expected_with
):
    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))

    assert ctx.valid
    assert ctx.prefix == "?"
    assert ctx.invoked_with == expected_with
    assert ctx.command is not None
    assert ctx.command.name == expected_command


def test_exclamation_prefix_is_not_recognized_by_default(registered_bot):
    bot = registered_bot

    prefixes = asyncio.run(bot.get_prefix(_make_prefix_message("!재생 아이유")))
    assert "?" in prefixes
    assert "!" not in prefixes

    ctx = asyncio.run(bot.get_context(_make_prefix_message("!재생 아이유")))
    assert not ctx.valid
    assert ctx.command is None


def test_mention_prefix_still_works_alongside_question_mark(registered_bot):
    prefixes = asyncio.run(registered_bot.get_prefix(_make_prefix_message("?재생")))
    assert "<@999> " in prefixes
    assert "<@!999> " in prefixes
    assert "?" in prefixes


def test_prefix_override_is_respected(monkeypatch):
    monkeypatch.setattr(bot_module, "BOT_PREFIX", "!")
    bot = _make_bot_with_fake_user()

    @bot.command(name="재생")
    async def _dummy_play(ctx):
        pass

    prefixes = asyncio.run(bot.get_prefix(_make_prefix_message("!재생")))
    assert "!" in prefixes
    ctx = asyncio.run(bot.get_context(_make_prefix_message("!재생 아이유")))
    assert ctx.valid
    assert ctx.prefix == "!"
    assert ctx.command is not None and ctx.command.name == "재생"


def test_help_embed_uses_question_mark_prefix():
    ctx = FakeContext(FakeGuild(80, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx))

    args, kwargs = ctx.sent[-1]
    embed = kwargs["embed"]
    # 도움말은 제목과 명령어 목록만 담는다 (설명 문단·푸터 없음)
    assert embed.title == "음악 명령어 · Bot UI 17.4"
    assert isinstance(kwargs["view"], bot_module.HelpView)
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    field_names = [field.name for field in embed.fields]
    assert field_names
    assert all(name.startswith("?") for name in field_names)
    assert not any("!" in name for name in field_names)
    assert not any("/data/data" in name for name in field_names)
    assert [field.value for field in embed.fields]


# ---------------------------------------------------------------------------
# 5-2) 도움말 음악·기능 탭 분리 (Bot UI 9.0)
# ---------------------------------------------------------------------------
HELP_MUSIC_FIELDS = {
    "?재생 <검색어 또는 URL>",
    "?스킵",
    "?일시정지 / ?재개",
    "?정지",
    "?대기열",
    "?현재곡",
    "?반복 [꺼짐|한곡|전체]",
    "?볼륨 [0~100]",
    "?크로스페이드 [0~10초]",
    "?셔플",
    "?단축어 설정 <이름> <검색어|URL>",
    "?입장",
    "?나가기",
}
HELP_FEATURE_FIELDS = {
    "?전적 <닉네임#태그>",
    "?끝말잇기 [봇|상태|종료]",
    "?검색 <검색어>",
    "?상태",
    "?배터리",
    "?버전",
    "?최근업데이트",
    "?브리핑",
    "?브리핑설정 [시간|해제]",
    "?급식",
    "?시간표",
    "?업데이트",
    "?업데이트허용 [@멘션|ID]",
    "?업데이트해제 <@멘션|ID>",
    "?재시작",
}


def test_bot_ui_10_0_version_file_default_greeting_and_version_command():
    assert (PROJECT_ROOT / "VERSION").read_text(encoding="utf-8").strip() == "17.4"
    assert bot_module.DEFAULT_BOT_UI_VERSION == "17.4"
    assert bot_module.load_bot_ui_version() == "17.4"
    assert bot_module.format_bot_ui_version() == "Bot UI 17.4"
    assert bot_module.format_startup_greeting() == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*"

    ctx = FakeContext(FakeGuild(125, FakeVoiceClient()), channel=FakeChannel())
    asyncio.run(bot_module.version_command.callback(ctx))
    assert ctx.sent[-1] == (("𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*",), {})


def test_build_help_embed_music_lists_only_music_commands():
    embed = bot_module.build_help_embed("music")

    assert embed.title == "음악 명령어 · Bot UI 17.4"
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    fields = _embed_fields(embed)
    assert set(fields) == HELP_MUSIC_FIELDS
    assert len(fields) == 13
    # 기본값(인자 없음)도 음악 탭이다
    assert set(_embed_fields(bot_module.build_help_embed())) == HELP_MUSIC_FIELDS
    # 기능 명령어는 음악 탭에 없다
    assert not (set(fields) & HELP_FEATURE_FIELDS)
    for utility_name in ("?전적", "?검색", "?상태", "?배터리", "?버전", "?최근업데이트", "?브리핑", "?업데이트"):
        assert not any(name.startswith(utility_name) for name in fields)
    assert fields["?나가기"] == "음성 채널에서 나가기"
    assert "?단축어" in fields["?단축어 설정 <이름> <검색어|URL>"]
    assert all(name.startswith("?") for name in fields)
    assert not any(
        _contains_emoji(name) or _contains_emoji(value)
        for name, value in fields.items()
    )


def test_build_help_embed_features_lists_only_feature_commands():
    embed = bot_module.build_help_embed("features")

    assert embed.title == "기능 명령어 · Bot UI 17.4"
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    fields = _embed_fields(embed)
    assert set(fields) == HELP_FEATURE_FIELDS
    assert len(fields) == 15
    # 음악 명령어는 기능 탭에 없다
    assert not (set(fields) & HELP_MUSIC_FIELDS)
    for music_name in ("?재생", "?스킵", "?나가기", "?대기열", "?볼륨", "?단축어"):
        assert not any(name.startswith(music_name) for name in fields)
    assert all(name.startswith("?") for name in fields)
    assert not any(
        _contains_emoji(name) or _contains_emoji(value)
        for name, value in fields.items()
    )


def test_help_view_buttons_switch_tabs_and_active_style():
    view = bot_module.HelpView("music")
    assert view.timeout == 180
    assert view.category == "music"
    music_button = _find_button(view, "음악")
    features_button = _find_button(view, "기능")
    assert music_button.style == discord.ButtonStyle.primary
    assert features_button.style == discord.ButtonStyle.secondary

    interaction = FakeInteraction(FakeGuild(126, FakeVoiceClient()))
    asyncio.run(features_button.callback(interaction))

    assert view.category == "features"
    assert music_button.style == discord.ButtonStyle.secondary
    assert features_button.style == discord.ButtonStyle.primary
    edited = interaction.response.edited[-1]
    assert edited["view"] is view
    assert edited["embed"].title == "기능 명령어 · Bot UI 17.4"
    assert set(_embed_fields(edited["embed"])) == HELP_FEATURE_FIELDS

    interaction2 = FakeInteraction(FakeGuild(126, FakeVoiceClient()))
    asyncio.run(music_button.callback(interaction2))

    assert view.category == "music"
    assert music_button.style == discord.ButtonStyle.primary
    assert features_button.style == discord.ButtonStyle.secondary
    edited2 = interaction2.response.edited[-1]
    assert edited2["view"] is view
    assert edited2["embed"].title == "음악 명령어 · Bot UI 17.4"
    assert set(_embed_fields(edited2["embed"])) == HELP_MUSIC_FIELDS


@pytest.mark.parametrize(
    "category,expected_category,expected_title,expected_fields",
    [
        ("", "music", "음악 명령어 · Bot UI 17.4", HELP_MUSIC_FIELDS),
        ("음악", "music", "음악 명령어 · Bot UI 17.4", HELP_MUSIC_FIELDS),
        ("노래", "music", "음악 명령어 · Bot UI 17.4", HELP_MUSIC_FIELDS),
        ("music", "music", "음악 명령어 · Bot UI 17.4", HELP_MUSIC_FIELDS),
        ("기능", "features", "기능 명령어 · Bot UI 17.4", HELP_FEATURE_FIELDS),
        ("기타", "features", "기능 명령어 · Bot UI 17.4", HELP_FEATURE_FIELDS),
        ("유틸", "features", "기능 명령어 · Bot UI 17.4", HELP_FEATURE_FIELDS),
        ("info", "features", "기능 명령어 · Bot UI 17.4", HELP_FEATURE_FIELDS),
        ("tools", "features", "기능 명령어 · Bot UI 17.4", HELP_FEATURE_FIELDS),
        ("util", "features", "기능 명령어 · Bot UI 17.4", HELP_FEATURE_FIELDS),
        ("알수없는값", "music", "음악 명령어 · Bot UI 17.4", HELP_MUSIC_FIELDS),
    ],
)
def test_help_command_opens_category_with_toggle_view(
    category, expected_category, expected_title, expected_fields
):
    ctx = FakeContext(FakeGuild(127, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category=category))

    args, kwargs = ctx.sent[-1]
    embed = kwargs["embed"]
    view = kwargs["view"]
    assert embed.title == expected_title
    assert set(_embed_fields(embed)) == expected_fields
    assert isinstance(view, bot_module.HelpView)
    assert view.category == expected_category
    active_label = "음악" if expected_category == "music" else "기능"
    inactive_label = "기능" if expected_category == "music" else "음악"
    assert _find_button(view, active_label).style == discord.ButtonStyle.primary
    assert _find_button(view, inactive_label).style == discord.ButtonStyle.secondary


@pytest.mark.parametrize(
    "content,expected_category",
    [
        ("?도움말", ""),
        ("?도움말 음악", "음악"),
        ("?도움말 기능", "기능"),
        ("?help 기능", "기능"),
        ("?명령어 기타", "기타"),
    ],
)
def test_help_command_prefix_parses_optional_category(
    registered_bot, content, expected_category
):
    command = registered_bot.get_command("도움말")
    assert command is not None
    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
    assert ctx.valid
    assert ctx.command is command
    asyncio.run(command.prepare(ctx))
    assert ctx.kwargs == {"category": expected_category}


def test_help_command_registered_as_hybrid_with_optional_category(registered_bot):
    command = registered_bot.get_command("도움말")
    assert command is not None
    assert command.name == "도움말"
    assert set(command.aliases) == {"help", "h", "명령어"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "도움말"
    params = list(command.app_command.parameters)
    assert [param.name for param in params] == ["category"]
    assert params[0].required is False
    assert registered_bot.tree.get_command("도움말") is not None


def test_build_queue_embed_matches_clean_reference_layout_with_49_tracks():
    bot = bot_module.MusicBot()
    state = bot.get_state(90)
    state.current = make_track(
        title="STELLIVE - FANFARE! [Official MV]",
        requester=FakeUser("F2X"),
        uploader="스텔라이브 STELLIVE",
    )
    for i in range(1, 50):
        state.queue.append(
            make_track(
                title=f"Christmas just makes me happy {i}",
                requester=FakeUser("F2X"),
                uploader=f"스텔라이브 STELLIVE OFFICIAL {i}",
            )
        )

    embed = bot.build_queue_embed(state)

    assert embed.title == "재생 대기열 (49곡)"
    assert embed.fields == []
    description = embed.description
    assert description.startswith(
        "현재 재생: STELLIVE - FANFARE! [Official MV] (신청: F2X)\n\n1. "
    )
    assert "1. Christmas just makes me happy 1 - 스텔라이브 STELLIVE OFFICIAL 1 (신청: F2X)" in description
    assert "10. Christmas just makes me happy 10 - 스텔라이브 STELLIVE OFFICIAL 10 (신청: F2X)" in description
    assert "11. " not in description
    assert description.endswith("\n\n...외 39곡")
    assert len(description) <= 4096


def test_build_queue_embed_empty_queue_and_no_current():
    bot = bot_module.MusicBot()
    state = bot.get_state(91)

    embed = bot.build_queue_embed(state)

    assert embed.title == "재생 대기열 (0곡)"
    assert "대기열이 비어 있어요" in embed.description
    assert embed.fields == []


def test_handle_play_playlist_sends_single_confirmation(monkeypatch):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(92, vc)
    ctx = FakeContext(guild)

    async def fake_ensure_voice(context):
        return vc

    async def fake_extract_tracks(query, requester):
        return [
            bot_module.Track(
                title=f"플레이리스트 곡 {i}",
                stream_url="",
                webpage_url=f"https://www.youtube.com/watch?v=vid{i:03d}",
                duration=180,
                requester=requester,
                uploader="채널",
            )
            for i in range(1, 51)
        ]

    advance_calls = []

    async def fake_advance(g, s, **kwargs):
        advance_calls.append((g, s))

    monkeypatch.setattr(bot, "ensure_voice", fake_ensure_voice)
    monkeypatch.setattr(bot, "extract_tracks", fake_extract_tracks)
    monkeypatch.setattr(bot, "advance", fake_advance)

    asyncio.run(
        bot.handle_play(ctx, "https://www.youtube.com/playlist?list=PL12345")
    )

    state = bot.get_state(92)
    assert len(state.queue) == 50
    assert advance_calls
    # 곡마다 메시지를 뿌리지 않고 확인 메시지 1개만 보낸다
    assert len(ctx.sent) == 1
    assert ctx.sent[0][0][0] == "🎶 플레이리스트에서 **50곡**을 대기열에 추가했어요!"


def test_handle_play_prefix_does_not_add_search_reaction(monkeypatch):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(202, vc)
    channel = FakeChannel()
    ctx = FakeContext(guild, channel=channel)
    ctx.message = FakeReactableMessage()
    order = []

    async def fake_ensure_voice(context):
        return vc

    async def fake_extract_tracks(query, requester):
        order.append("extract")
        return [
            make_track(
                title="반응 곡",
                stream_url="",
                webpage_url="https://www.youtube.com/watch?v=react1",
                deferred_to_pipe=True,
            )
        ]

    async def fake_advance(g, s, **kwargs):
        order.append("advance")

    monkeypatch.setattr(bot, "ensure_voice", fake_ensure_voice)
    monkeypatch.setattr(bot, "extract_tracks", fake_extract_tracks)
    monkeypatch.setattr(bot, "advance", fake_advance)

    asyncio.run(bot.handle_play(ctx, "아이유 좋은날"))

    # 접두사 ?재생에도 🔎 반응을 달지 않고, 곧바로 검색·재생으로 넘어간다
    assert ctx.message.reaction_calls == 0
    assert ctx.message.reactions == []
    assert order == ["extract", "advance"]
    assert len(ctx.sent) == 1
    assert "재생을 시작할게요!" in ctx.sent[0][0][0]


def test_handle_play_slash_command_skips_search_reaction(monkeypatch):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(203, vc)
    ctx = FakeContext(guild, channel=FakeChannel(), interaction=object())
    ctx.message = FakeReactableMessage()
    advance_calls = []

    async def fake_ensure_voice(context):
        return vc

    async def fake_extract_tracks(query, requester):
        return [
            make_track(
                title="슬래시 곡",
                stream_url="",
                webpage_url="https://www.youtube.com/watch?v=slash1",
                deferred_to_pipe=True,
            )
        ]

    async def fake_advance(g, s, **kwargs):
        advance_calls.append((g, s))

    monkeypatch.setattr(bot, "ensure_voice", fake_ensure_voice)
    monkeypatch.setattr(bot, "extract_tracks", fake_extract_tracks)
    monkeypatch.setattr(bot, "advance", fake_advance)

    asyncio.run(bot.handle_play(ctx, "아이유 좋은날"))

    # 슬래시 명령은 defer로 표시되므로 메시지 반응을 달지 않는다
    assert ctx.message.reaction_calls == 0
    assert ctx.message.reactions == []
    assert advance_calls


def test_handle_play_ignores_search_reaction_http_error(monkeypatch):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(204, vc)
    ctx = FakeContext(guild, channel=FakeChannel())
    ctx.message = FakeReactableMessage(
        error=discord.HTTPException(FakeHTTPResponse(403, "Forbidden"), "missing permissions")
    )
    advance_calls = []

    async def fake_ensure_voice(context):
        return vc

    async def fake_extract_tracks(query, requester):
        return [
            make_track(
                title="반응 실패 곡",
                stream_url="",
                webpage_url="https://www.youtube.com/watch?v=reactfail1",
                deferred_to_pipe=True,
            )
        ]

    async def fake_advance(g, s, **kwargs):
        advance_calls.append((g, s))

    monkeypatch.setattr(bot, "ensure_voice", fake_ensure_voice)
    monkeypatch.setattr(bot, "extract_tracks", fake_extract_tracks)
    monkeypatch.setattr(bot, "advance", fake_advance)

    asyncio.run(bot.handle_play(ctx, "아이유 좋은날"))

    # 메시지 반응을 아예 시도하지 않으므로 권한 오류와 무관하게 재생이 진행된다
    assert ctx.message.reaction_calls == 0
    assert ctx.message.reactions == []
    assert advance_calls
    assert "재생을 시작할게요!" in ctx.sent[-1][0][0]


def test_handle_play_sends_confirmation_before_advance_finishes_prebuffer(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(205, vc)
    channel = FakeChannel()
    ctx = FakeContext(guild, channel=channel)
    order = []

    async def fake_ensure_voice(context):
        return vc

    async def fake_extract_tracks(query, requester):
        return [
            make_track(
                title="빠른 곡",
                stream_url="",
                webpage_url="https://www.youtube.com/watch?v=fast1",
                deferred_to_pipe=True,
            )
        ]

    original_send = ctx.send

    async def recording_send(*args, **kwargs):
        order.append(("send", args[0] if args else kwargs.get("content")))
        return await original_send(*args, **kwargs)

    ctx.send = recording_send

    prebuffer_started = threading.Event()
    release_prebuffer = threading.Event()
    original_prebuffer = bot_module.PipedYTDLSource.prebuffer

    def blocking_prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES):
        order.append(("prebuffer", None))
        prebuffer_started.set()
        release_prebuffer.wait(timeout=5)
        return original_prebuffer(self, frames)

    monkeypatch.setattr(bot_module.PipedYTDLSource, "prebuffer", blocking_prebuffer)
    monkeypatch.setattr(bot, "ensure_voice", fake_ensure_voice)
    monkeypatch.setattr(bot, "extract_tracks", fake_extract_tracks)

    state = bot.get_state(205)

    async def scenario():
        task = asyncio.create_task(bot.handle_play(ctx, "빠른 곡"))
        try:
            for _ in range(500):
                if prebuffer_started.is_set():
                    break
                await asyncio.sleep(0.01)
            assert prebuffer_started.is_set(), "advance 의 선버퍼링까지 진행되지 않았어요"
            # 선버퍼링이 막혀 있는 동안에도 확인 메시지는 이미 전송돼 있다
            assert ctx.sent, "선버퍼링이 끝나기 전에 확인 메시지가 먼저 가야 해요"
            assert "재생을 시작할게요!" in ctx.sent[0][0][0]
            assert vc.played == []
            kinds = [kind for kind, _ in order]
            assert kinds.index("send") < kinds.index("prebuffer")
            release_prebuffer.set()
            await asyncio.wait_for(task, timeout=5)
        finally:
            release_prebuffer.set()
            bot.cancel_pending_player_update(state)
            for bg_task in list(bot._background_tasks):
                bg_task.cancel()

    asyncio.run(scenario())

    assert len(vc.played) == 1
    assert len(fake_ytdlp_pipe_process) == 1


def test_now_playing_embed_footer_uses_question_mark_prefix():
    bot = _make_bot_with_fake_user()
    state = bot.get_state(81)
    state.current = make_track()

    embed = bot.build_now_playing_embed(state)

    assert embed.footer.text.startswith("?도움말")


def test_readme_and_env_example_document_question_mark_prefix():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "접두사(`?`)" in readme
    assert "`?재생" in readme
    assert "`!재생" not in readme

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "(기본: ?)" in env_example
    assert "# BOT_PREFIX=?" in env_example
    assert "# PREFIX=?" not in env_example
    assert "# PREFIX=!" not in env_example


# ---------------------------------------------------------------------------
# 6) OP.GG 롤 전적 조회 (?전적)
# ---------------------------------------------------------------------------
def _contains_emoji(text: str) -> bool:
    """임베드에 이모지가 들어갔는지 검사한다 (OP.GG·급식 임베드는 이모지 없는 텍스트만 쓴다).

    급식 좋아하는 메뉴에 붙이는 별표 `★`(U+2605)는 이모지가 아닌 텍스트 기호라 허용한다.
    """
    return any(
        ch != "★"
        and (
            ord(ch) >= 0x1F000
            or 0x2600 <= ord(ch) <= 0x27BF
            or ord(ch) == 0xFE0F
        )
        for ch in (text or "")
    )


def _opgg_push_html(*segments: str) -> str:
    """OP.GG(Next.js)처럼 self.__next_f.push([1, "..."]) 스크립트를 가진 HTML을 만든다."""
    pushes = []
    for segment in segments:
        encoded = json.dumps(segment, ensure_ascii=False)
        pushes.append(f"<script>self.__next_f.push([1,{encoded}])</script>")
    return (
        "<!DOCTYPE html><html><head><title>Hide on bush#KR1</title></head>"
        "<body>" + "".join(pushes) + "</body></html>"
    )


def _opgg_header_flight(
    name: str = "Hide on bush",
    tag: str = "KR1",
    level: int = 946,
    icon: str = (
        "https://opgg-static.akamaized.net/meta/images/profile_icons/profileIcon6.jpg"
    ),
) -> str:
    return (
        '6a:["$","div",null,{"id":"content-header","children":[['
        '["$","$L76",null,{"src":"' + icon + '","width":100,"height":100,"alt":"'
        + name + "#" + tag + '"}],'
        '["$","div",null,{"className":"mt-[-11px] text-center","children":["$","span",null,'
        '{"className":"inline-flex h-5 rounded-[10px] bg-[var(--color-gray-900)] px-2 '
        'text-[12px] leading-5 text-white","children":'
        + str(level) + "}]}],false,false]}],"
        '"summoner":{"region":"kr","summonerName":"' + name + '","gameName":"' + name
        + '","tagline":"' + tag + '"}]]}\n'
    )


def _opgg_rank_section_flight(
    label: str,
    tier: str = "",
    lp: int = 0,
    wins: int = 0,
    losses: int = 0,
    win_rate: float = 0,
) -> str:
    if not tier:
        return (
            '7b:["$","section",null,{"children":['
            '["$","span",null,{"children":"' + label + '"}],'
            '["$","strong",null,{"className":"text-sm text-gray-300","children":"Unranked"}'
            ']]}\n'
        )
    return (
        '82:["$","section",null,{"children":['
        '["$","span",null,{"children":"' + label + '"}],'
        '["$","strong",null,{"className":"text-xl","children":"' + tier + '"}],'
        '["$","span",null,{"children":["' + str(lp) + '"," LP"]}],'
        '["$","span",null,{"children":[' + str(wins) + ',"W"," ",' + str(losses) + ',"L"]}],'
        '["$","span",null,{"children":["Win rate"," ",' + str(win_rate) + ',"%"]}'
        ']]}\n'
    )


def _opgg_champions_flight() -> str:
    data = [
        {
            "is_all_champions": True,
            "name": "1",
            "play": 819,
            "win": 449,
            "lose": 370,
            "win_rate": 55,
            "kda": {"kda": 2.8},
        },
        {
            "is_all_champions": False,
            "name": "Yone",
            "key": "yone",
            "play": 63,
            "win": 31,
            "lose": 32,
            "win_rate": 49,
            "kda": {"kda": 2.43},
        },
        {
            "is_all_champions": False,
            "name": "Aurora",
            "key": "aurora",
            "play": 56,
            "win": 33,
            "lose": 23,
            "win_rate": 59,
            "kda": {"kda": 3.16},
        },
        {
            "is_all_champions": False,
            "name": "Ryze",
            "key": "ryze",
            "play": 52,
            "win": 31,
            "lose": 21,
            "win_rate": 60,
            "kda": {"kda": 2.99},
        },
        {
            "is_all_champions": False,
            "name": "Anivia",
            "key": "anivia",
            "play": 45,
            "win": 30,
            "lose": 15,
            "win_rate": 67,
            "kda": {"kda": 4.09},
        },
    ]
    return '87:[["$","$Lc9","key",{"initialChampionStats":' + json.dumps(data) + "}]]\n"


def _mock_opgg_profile_html() -> str:
    flight = (
        _opgg_header_flight()
        + _opgg_rank_section_flight(
            "Ranked Solo/Duo", tier="Diamond 1", lp=75, wins=448, losses=371, win_rate=55
        )
        + _opgg_rank_section_flight("Ranked Flex")
        + _opgg_rank_section_flight("Ranked 5s")
        + _opgg_champions_flight()
    )
    # 실제 OP.GG처럼 여러 script 조각으로 나뉘어 전달되는 경우도 확인한다.
    return _opgg_push_html(flight[:180], flight[180:420], flight[420:])


def _mock_ai_data() -> dict:
    return {
        "identity": {
            "gameName": "Chovy",
            "tagline": "KR1",
            "level": 195,
            "profileImageUrl": (
                "https://opgg-static.akamaized.net/meta/images/profile_icons/profileIcon4022.jpg"
            ),
        },
        "rank": {
            "entries": [
                {
                    "queueType": "SOLORANKED",
                    "tier": "platinum 1",
                    "lp": 65,
                    "wins": 4,
                    "losses": 4,
                    "winRate": 50,
                },
                {
                    "queueType": "FLEXRANKED",
                    "tier": "gold 3",
                    "lp": 52,
                    "wins": 4,
                    "losses": 3,
                    "winRate": 57,
                },
            ]
        },
        "recentChampions": [
            {"name": "Akali", "wins": 1, "losses": 0, "winRate": 100},
            {"name": "Ryze", "wins": 0, "losses": 1, "winRate": 0},
        ],
        "recentGames": [
            {
                "result": "LOSE",
                "champion": "Ryze",
                "position": "MID",
                "kills": 13,
                "deaths": 12,
                "assists": 11,
                "kda": "2.00:1",
                "queueName": "Ranked Solo/Duo",
            },
            {
                "result": "WIN",
                "champion": "Akali",
                "position": "MID",
                "kills": 8,
                "deaths": 4,
                "assists": 11,
                "kda": "4.75:1",
                "queueName": "Ranked Solo/Duo",
            },
            {
                "result": "WIN",
                "champion": "Yone",
                "position": "TOP",
                "kills": 3,
                "deaths": 2,
                "assists": 2,
                "queueName": "Ranked Flex",
            },
            {
                "result": "LOSE",
                "champion": "Syndra",
                "position": "MID",
                "kills": 0,
                "deaths": 0,
                "assists": 0,
                "kda": "0.00:1",
                "queueName": "Ranked Solo/Duo",
            },
            {
                "result": "REMAKE",
                "champion": "Renekton",
                "position": "TOP",
                "kills": 1,
                "deaths": 2,
                "assists": 3,
                "kda": "2.00:1",
                "queueName": "Ranked Solo/Duo",
            },
            {
                "result": "WIN",
                "champion": "Orianna",
                "position": "MID",
                "kills": 5,
                "deaths": 2,
                "assists": 7,
                "kda": "6.00:1",
                "queueName": "Ranked Solo/Duo",
            },
        ],
    }


@pytest.mark.parametrize(
    "raw,expected_name,expected_tag",
    [
        ("Hide on bush#KR1", "Hide on bush", "KR1"),
        ("Hide on bush", "Hide on bush", "KR1"),
        ("  Hide on bush #KR2  ", "Hide on bush", "KR2"),
        ("Hide on bush＃KR1", "Hide on bush", "KR1"),
        ("Faker#KR 1", "Faker", "KR 1"),
        ("페이커", "페이커", "KR1"),
    ],
)
def test_parse_summoner_query_with_and_without_tag(raw, expected_name, expected_tag):
    query = bot_module.parse_summoner_query(raw)

    assert query.name == expected_name
    assert query.tag == expected_tag
    assert query.display == f"{expected_name}#{expected_tag}"


@pytest.mark.parametrize("raw", ["", "   ", "#KR1", "   #KR1"])
def test_parse_summoner_query_rejects_empty_name(raw):
    with pytest.raises(ValueError):
        bot_module.parse_summoner_query(raw)


def test_build_opgg_url_encodes_name_and_tag():
    assert (
        bot_module.build_opgg_url("Hide on bush", "KR1")
        == "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    )
    assert (
        bot_module.build_opgg_url("Faker", "KR 1")
        == "https://op.gg/lol/summoners/kr/Faker-KR%201"
    )
    assert (
        bot_module.build_opgg_url("페이커", "KR1")
        == "https://op.gg/lol/summoners/kr/%ED%8E%98%EC%9D%B4%EC%BB%A4-KR1"
    )
    assert (
        bot_module.build_opgg_ai_url("Hide on bush", "KR1")
        == "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1/ai.json"
    )


def test_build_opgg_url_uses_lol_path_directly_without_redirect():
    # 예전 https://op.gg/summoners/... 경로는 308 리다이렉트를 한 번 더 거쳤다.
    url = bot_module.build_opgg_url("Hide on bush", "KR1")
    parsed = urllib.parse.urlparse(url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "op.gg"
    assert parsed.path == "/lol/summoners/kr/Hide%20on%20bush-KR1"
    assert parsed.path.startswith("/lol/summoners/")


def test_opgg_timeout_seconds_is_20():
    assert bot_module.OPGG_TIMEOUT_SECONDS == 20.0


def test_extract_opgg_flight_joins_scripts_and_skips_invalid_chunks():
    html = (
        "<html><script>self.__next_f.push([1,\"\\\"hello \\\"\"])</script>"
        "<script>self.__next_f.push([1,\"not-valid-json])</script>"
        + _opgg_push_html("6a:{\"summoner\":{\"gameName\":\"Hide on bush\",\"tagline\":\"KR1\"}}\n")
    )

    flight = bot_module.extract_opgg_flight(html)

    assert '"summoner":' in flight
    assert "Hide on bush" in flight


def test_parse_opgg_page_extracts_identity_level_rank_and_champions():
    query = bot_module.parse_summoner_query("Hide on bush")

    profile = bot_module.parse_opgg_page(_mock_opgg_profile_html(), query=query)

    assert profile.name == "Hide on bush"
    assert profile.tag == "KR1"
    assert profile.level == 946
    assert profile.profile_icon_url == (
        "https://opgg-static.akamaized.net/meta/images/profile_icons/profileIcon6.jpg"
    )
    assert profile.solo_rank is not None and not profile.solo_rank.is_unranked
    assert profile.solo_rank.tier == "Diamond 1"
    assert profile.solo_rank.lp == 75
    assert profile.solo_rank.wins == 448
    assert profile.solo_rank.losses == 371
    assert profile.solo_rank.win_rate == 55.0
    assert profile.flex_rank is not None and profile.flex_rank.is_unranked
    # 판수 상위 3명만, 전체 챔피언 합계(is_all_champions)는 제외
    assert [champ.name for champ in profile.champions] == ["Yone", "Aurora", "Ryze"]
    assert profile.champions[0].games == 63
    assert profile.champions[0].wins == 31
    assert profile.champions[0].losses == 32
    assert profile.champions[0].win_rate == 49.0
    assert profile.champions[0].kda == 2.43
    assert profile.recent_games == []
    assert profile.url == "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"


def test_parse_opgg_page_parses_ranked_flex_section():
    flight = (
        _opgg_header_flight("Zeus", "KR1", 250)
        + _opgg_rank_section_flight(
            "Ranked Solo/Duo", tier="Silver 4", lp=18, wins=260, losses=272, win_rate=49
        )
        + _opgg_rank_section_flight(
            "Ranked Flex", tier="Gold 3", lp=52, wins=4, losses=3, win_rate=57
        )
        + _opgg_rank_section_flight("Ranked 5s")
    )

    profile = bot_module.parse_opgg_page(
        _opgg_push_html(flight), query=bot_module.parse_summoner_query("Zeus#KR1")
    )

    assert profile.solo_rank.tier == "Silver 4" and profile.solo_rank.lp == 18
    assert profile.flex_rank is not None and not profile.flex_rank.is_unranked
    assert profile.flex_rank.tier == "Gold 3"
    assert profile.flex_rank.lp == 52
    assert profile.flex_rank.wins == 4
    assert profile.flex_rank.losses == 3
    assert profile.flex_rank.win_rate == 57.0


def test_parse_opgg_page_unranked_player_uses_unranked_rank_info():
    flight = (
        _opgg_header_flight("FAKER", "KR 1", 3, "https://opgg-static.akamaized.net/meta/images/profile_icons/profileIcon29.jpg")
        + _opgg_rank_section_flight("Ranked Solo/Duo")
        + _opgg_rank_section_flight("Ranked Flex")
        + _opgg_rank_section_flight("Ranked 5s")
    )

    profile = bot_module.parse_opgg_page(
        _opgg_push_html(flight), query=bot_module.parse_summoner_query("FAKER#KR 1")
    )

    assert profile.name == "FAKER"
    assert profile.tag == "KR 1"
    assert profile.level == 3
    assert profile.solo_rank is not None and profile.solo_rank.is_unranked
    assert profile.flex_rank is not None and profile.flex_rank.is_unranked
    assert profile.champions == []

    bot = bot_module.MusicBot()
    embed = bot.build_record_embed(profile)
    fields = {field.name: field.value for field in embed.fields}
    assert fields["솔로/듀오"] == "언랭크"
    assert fields["자유랭크"] == "언랭크"
    assert fields["모스트 챔피언"] == "챔피언 기록이 없어요."
    assert fields["최근 게임"] == "최근 게임 기록이 없어요."
    assert profile.url == "https://op.gg/lol/summoners/kr/FAKER-KR%201"
    # 모스트 챔피언·최근 게임 위 스페이서 필드 없이 랭크 → 모스트 → 최근 게임 순서
    assert [field.name for field in embed.fields] == [
        "솔로/듀오",
        "자유랭크",
        "모스트 챔피언",
        "최근 게임",
    ]
    assert not any(field.name == bot_module.OPGG_EMBED_SPACER for field in embed.fields)


def test_parse_opgg_page_merges_ai_json_recent_games_and_fallbacks():
    html = _opgg_push_html(_opgg_header_flight("Chovy", "KR1", 195))

    profile = bot_module.parse_opgg_page(html, ai_data=_mock_ai_data())

    # HTML에 랭크/챔피언 섹션이 없으면 ai.json 값으로 채운다
    assert profile.solo_rank is not None and profile.solo_rank.tier == "Platinum 1"
    assert profile.solo_rank.lp == 65 and profile.solo_rank.wins == 4
    assert profile.solo_rank.win_rate == 50.0
    assert profile.flex_rank is not None and profile.flex_rank.tier == "Gold 3"
    assert profile.flex_rank.lp == 52 and profile.flex_rank.losses == 3
    assert [champ.name for champ in profile.champions] == ["Akali", "Ryze"]
    assert profile.champions[0].games == 1 and profile.champions[0].win_rate == 100.0
    # 최근 게임은 최대 5개까지만
    assert len(profile.recent_games) == 5
    assert [game.champion for game in profile.recent_games] == [
        "Ryze",
        "Akali",
        "Yone",
        "Syndra",
        "Renekton",
    ]
    assert profile.recent_games[0].result == "LOSE"
    assert profile.recent_games[0].kda_text == "2.00:1"
    assert profile.recent_games[1].result == "WIN"
    # kda 문자열이 없으면 K/D/A로 계산한다: (3+2)/2 = 2.50
    assert profile.recent_games[2].kda_text == "2.50:1"
    assert profile.recent_games[2].kills == 3
    assert profile.recent_games[2].deaths == 2
    assert profile.recent_games[2].assists == 2


def test_parse_opgg_page_ai_fallback_fills_missing_identity():
    html = _opgg_push_html("0:{\"noop\":true}\n")

    profile = bot_module.parse_opgg_page(
        html, query=bot_module.parse_summoner_query("Chovy"), ai_data=_mock_ai_data()
    )

    assert profile.name == "Chovy"
    assert profile.tag == "KR1"
    assert profile.level == 195
    assert profile.profile_icon_url.endswith("profileIcon4022.jpg")


def test_parse_opgg_page_html_data_takes_priority_over_ai_json():
    html = _mock_opgg_profile_html()

    profile = bot_module.parse_opgg_page(
        html,
        query=bot_module.parse_summoner_query("Hide on bush"),
        ai_data=_mock_ai_data(),
    )

    assert profile.name == "Hide on bush"
    assert profile.tag == "KR1"
    assert profile.level == 946
    assert profile.solo_rank.tier == "Diamond 1"
    assert profile.flex_rank.tier == ""  # HTML의 Unranked 유지
    assert [champ.name for champ in profile.champions] == ["Yone", "Aurora", "Ryze"]
    # 최근 게임은 ai.json에서 가져온다
    assert len(profile.recent_games) == 5


@pytest.mark.parametrize(
    "tier,expected",
    [
        ("Diamond 1", "다이아몬드 1"),
        ("Platinum 4", "플래티넘 4"),
        ("Gold 3", "골드 3"),
        ("Emerald 2", "에메랄드 2"),
        ("Master 1", "마스터"),
        ("Grandmaster 1", "그랜드마스터"),
        ("Challenger 1", "챌린저"),
        ("Unranked", "언랭크"),
        ("", "언랭크"),
    ],
)
def test_format_tier_name_korean(tier, expected):
    assert bot_module.format_tier_name(tier) == expected


def test_format_win_rate_trims_whole_numbers():
    assert bot_module.format_win_rate(55.0) == "55"
    assert bot_module.format_win_rate(54.53) == "54.5"
    assert bot_module.format_win_rate(0) == "0"


def test_build_record_embed_formats_all_required_sections():
    bot = bot_module.MusicBot()
    profile = bot_module.SummonerProfile(
        name="Hide on bush",
        tag="KR1",
        level=946,
        profile_icon_url="https://opgg-static.akamaized.net/meta/images/profile_icons/profileIcon6.jpg",
        solo_rank=bot_module.RankInfo(
            tier="Diamond 1", lp=75, wins=448, losses=371, win_rate=55.0
        ),
        flex_rank=bot_module.RankInfo(),
        champions=[
            bot_module.ChampionStat(
                name="Yone", games=63, wins=31, losses=32, win_rate=49.0, kda=2.43
            ),
            bot_module.ChampionStat(
                name="Aurora", games=56, wins=33, losses=23, win_rate=59.0, kda=3.16
            ),
            bot_module.ChampionStat(
                name="Ryze", games=52, wins=31, losses=21, win_rate=60.0, kda=2.99
            ),
        ],
        recent_games=[
            bot_module.RecentGame(
                result="LOSE",
                champion="Ryze",
                position="MID",
                kills=13,
                deaths=12,
                assists=11,
                kda_text="2.00:1",
                queue_name="Ranked Solo/Duo",
            ),
            bot_module.RecentGame(
                result="WIN",
                champion="Akali",
                position="MID",
                kills=8,
                deaths=4,
                assists=11,
                kda_text="4.75:1",
                queue_name="Ranked Solo/Duo",
            ),
        ],
        url="https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1",
    )

    embed = bot.build_record_embed(profile)
    fields = {field.name: field for field in embed.fields}

    assert embed.title == "Hide on bush#KR1 전적"
    assert embed.url == "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    assert embed.description == f"**Lv. 946**\n{bot_module.OPGG_EMBED_SPACER}"
    assert embed.thumbnail.url == (
        "https://opgg-static.akamaized.net/meta/images/profile_icons/profileIcon6.jpg"
    )
    assert embed.footer.text in (None, "")
    assert "**다이아몬드 1** · 75 LP" in fields["솔로/듀오"].value
    assert "448승 371패 · 승률 55%" in fields["솔로/듀오"].value
    assert fields["자유랭크"].value == "언랭크"
    champ_value = fields["모스트 챔피언"].value
    assert "1. **요네** · 63판 · 승률 49% · KDA 2.43" in champ_value
    assert "2. **오로라** · 56판 · 승률 59% · KDA 3.16" in champ_value
    assert "3. **라이즈** · 52판 · 승률 60% · KDA 2.99" in champ_value
    assert "\n\n" in champ_value  # 항목 사이 빈 줄 간격
    recent_value = fields["최근 게임"].value
    assert "**패배** · **라이즈** (미드) · 13/12/11 · KDA 2.00:1 · 솔로랭크" in recent_value
    assert "**승리** · **아칼리** (미드) · 8/4/11 · KDA 4.75:1 · 솔로랭크" in recent_value
    assert "\n\n" in recent_value  # 게임 사이 빈 줄 간격
    # 필드 순서: 랭크 2개(한 줄) → 모스트 챔피언 → 최근 게임 (위쪽 스페이서 필드 없음)
    assert [field.name for field in embed.fields] == [
        "솔로/듀오",
        "자유랭크",
        "모스트 챔피언",
        "최근 게임",
    ]
    assert embed.fields[0].inline is True and embed.fields[1].inline is True
    assert embed.fields[2].inline is False and embed.fields[3].inline is False
    # 임베드 어디에도 이모지가 없어야 한다
    all_text = "\n".join(
        [embed.title, embed.description, embed.footer.text or ""]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert not _contains_emoji(all_text)


def test_build_record_embed_handles_missing_level_icon_and_caps_long_values():
    bot = bot_module.MusicBot()
    profile = bot_module.SummonerProfile(
        name="Hide on bush",
        tag="KR1",
        level=None,
        profile_icon_url=None,
        champions=[
            bot_module.ChampionStat(name=f"Champion{i}", games=10, win_rate=50.0)
            for i in range(2)
        ],
        recent_games=[
            bot_module.RecentGame(result="WIN", champion="Akali", kills=1, deaths=2, assists=3),
            bot_module.RecentGame(result="WIN", champion="Yone", kills=3, deaths=2, assists=2),
        ],
        url="https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1",
    )

    embed = bot.build_record_embed(profile)
    fields = {field.name: field.value for field in embed.fields}

    assert embed.description == f"**Lv. 정보 없음**\n{bot_module.OPGG_EMBED_SPACER}"
    assert embed.thumbnail.url in (None, "")
    assert fields["솔로/듀오"] == "언랭크"
    assert fields["자유랭크"] == "언랭크"
    # KDA 문자열이 비어 있으면 K/D/A로 계산한다 (챔피언 이름도 한국어)
    assert "**아칼리**" in fields["최근 게임"]
    assert "**요네**" in fields["최근 게임"]
    assert "KDA 2.00:1" in fields["최근 게임"]  # (1+3)/2
    assert "KDA 2.50:1" in fields["최근 게임"]  # (3+2)/2
    assert all(len(value) <= 1024 for value in fields.values())


def test_handle_record_fetches_and_sends_embed(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(93, FakeVoiceClient()))
    calls = []
    profile = bot_module.SummonerProfile(
        name="Hide on bush",
        tag="KR1",
        level=946,
        solo_rank=bot_module.RankInfo(tier="Diamond 1", lp=75, wins=448, losses=371, win_rate=55.0),
        url="https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1",
    )

    async def fake_fetch(query, **kwargs):
        calls.append(query)
        return profile

    monkeypatch.setattr(bot_module, "fetch_opgg_summoner", fake_fetch)

    asyncio.run(bot.handle_record(ctx, "Hide on bush"))

    assert ctx.defer_calls == 1
    assert len(calls) == 1
    assert calls[0].name == "Hide on bush" and calls[0].tag == "KR1"
    args, kwargs = ctx.sent[-1]
    assert kwargs["embed"].title == "Hide on bush#KR1 전적"


def test_handle_record_rejects_empty_query_without_fetching(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(94, FakeVoiceClient()))
    fetch_called = []

    async def fake_fetch(query, **kwargs):
        fetch_called.append(query)
        return None

    monkeypatch.setattr(bot_module, "fetch_opgg_summoner", fake_fetch)

    asyncio.run(bot.handle_record(ctx, "   "))

    assert ctx.defer_calls == 0
    assert fetch_called == []
    content, kwargs = ctx.sent[-1]
    assert "소환사 닉네임을 입력해 주세요" in content[0]


def test_handle_record_sends_not_found_message(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(95, FakeVoiceClient()))

    async def fake_fetch(query, **kwargs):
        raise bot_module.OpggError(bot_module.OPGG_NOT_FOUND_MESSAGE, not_found=True)

    monkeypatch.setattr(bot_module, "fetch_opgg_summoner", fake_fetch)

    asyncio.run(bot.handle_record(ctx, "없는소환사#KR1"))

    content, kwargs = ctx.sent[-1]
    assert "존재하지 않는 소환사예요. 닉네임#태그를 확인해 주세요." in content[0]


def test_handle_record_sends_parse_error_and_generic_error(monkeypatch):
    bot = bot_module.MusicBot()

    for exc, expected in [
        (bot_module.OpggError(bot_module.OPGG_PARSE_ERROR_MESSAGE), "전적 정보를 찾지 못했어요"),
        (RuntimeError("boom"), "문제가 생겼어요"),
    ]:
        ctx = FakeContext(FakeGuild(96, FakeVoiceClient()))

        async def fake_fetch(query, _exc=exc, **kwargs):
            raise _exc

        monkeypatch.setattr(bot_module, "fetch_opgg_summoner", fake_fetch)
        asyncio.run(bot.handle_record(ctx, "Hide on bush#KR1"))

        content, kwargs = ctx.sent[-1]
        assert "❌" in content[0]
        assert expected in content[0]


class _FakeHttpResponse:
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self._text = text

    async def text(self, errors: str = "strict") -> str:
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeHttpSession:
    def __init__(self, responses, **kwargs) -> None:
        self.responses = responses
        self.headers = kwargs.get("headers")
        self.timeout = kwargs.get("timeout")
        self.requested_urls = []
        self.request_kwargs = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        self.closed = True
        return False

    def get(self, url: str, **kwargs):
        self.requested_urls.append(url)
        self.request_kwargs.append(kwargs)
        result = self.responses.get(url, (404, "not found"))
        if isinstance(result, Exception):
            raise result
        status, text = result
        return _FakeHttpResponse(status, text)


def _patch_fake_session(monkeypatch, responses):
    sessions = []

    def factory(**kwargs):
        session = _FakeHttpSession(responses, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(
        bot_module,
        "aiohttp",
        types.SimpleNamespace(
            ClientSession=factory,
            ClientTimeout=aiohttp.ClientTimeout,
            ClientError=aiohttp.ClientError,
        ),
    )
    return sessions


def _patch_scripted_fake_sessions(monkeypatch, responses_per_session):
    """호출 순서대로 응답 묶음을 바꿔 주는 가짜 세션 팩토리(재시도 테스트용)."""
    sessions = []

    def factory(**kwargs):
        index = min(len(sessions), len(responses_per_session) - 1)
        session = _FakeHttpSession(responses_per_session[index], **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(
        bot_module,
        "aiohttp",
        types.SimpleNamespace(
            ClientSession=factory,
            ClientTimeout=aiohttp.ClientTimeout,
            ClientError=aiohttp.ClientError,
        ),
    )
    return sessions


def test_fetch_opgg_summoner_returns_profile_and_sends_browser_headers(monkeypatch):
    monkeypatch.setattr(bot_module, "_DDRAGON_CHAMPION_LOAD_ATTEMPTED", True)
    html = _mock_opgg_profile_html()
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    ai_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1/ai.json"
    sessions = _patch_fake_session(
        monkeypatch, {page_url: (200, html), ai_url: (200, json.dumps(_mock_ai_data()))}
    )

    profile = asyncio.run(
        bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
    )

    assert profile.name == "Hide on bush"
    assert profile.level == 946
    assert profile.solo_rank.tier == "Diamond 1"
    assert len(profile.recent_games) == 5
    assert len(sessions) == 1
    session = sessions[0]
    assert session.requested_urls == [page_url, ai_url]
    assert session.headers == bot_module.OPGG_HEADERS
    assert "Mozilla/5.0" in session.headers["User-Agent"]
    assert "ko-KR" in session.headers["Accept-Language"]
    assert session.timeout.total == bot_module.OPGG_TIMEOUT_SECONDS
    assert session.closed is True


def test_fetch_opgg_summoner_works_when_ai_json_fails(monkeypatch):
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    ai_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1/ai.json"
    _patch_fake_session(
        monkeypatch,
        {page_url: (200, _mock_opgg_profile_html()), ai_url: RuntimeError("ai down")},
    )

    profile = asyncio.run(
        bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
    )

    assert profile.name == "Hide on bush"
    assert profile.solo_rank.tier == "Diamond 1"
    assert profile.recent_games == []


def test_fetch_opgg_summoner_raises_not_found_on_404(monkeypatch):
    _patch_fake_session(monkeypatch, {})

    with pytest.raises(bot_module.OpggError) as excinfo:
        asyncio.run(
            bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("없는소환사#KR1"))
        )

    assert excinfo.value.not_found is True
    assert str(excinfo.value) == bot_module.OPGG_NOT_FOUND_MESSAGE


def test_fetch_opgg_summoner_reports_http_error_status(monkeypatch):
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    _patch_fake_session(monkeypatch, {page_url: (429, "Too Many Requests")})

    with pytest.raises(bot_module.OpggError) as excinfo:
        asyncio.run(
            bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
        )

    assert "HTTP 429" in str(excinfo.value)
    assert excinfo.value.not_found is False


def test_fetch_opgg_summoner_reports_timeout_and_connection_error(monkeypatch):
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"

    _patch_fake_session(monkeypatch, {page_url: asyncio.TimeoutError()})
    with pytest.raises(bot_module.OpggError) as excinfo:
        asyncio.run(
            bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
        )
    assert "응답이 너무 늦어요" in str(excinfo.value)

    _patch_fake_session(monkeypatch, {page_url: aiohttp.ClientConnectionError("refused")})
    with pytest.raises(bot_module.OpggError) as excinfo:
        asyncio.run(
            bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
        )
    assert "연결하지 못했어요" in str(excinfo.value)


def test_fetch_opgg_summoner_retries_once_after_timeout_and_succeeds(monkeypatch):
    monkeypatch.setattr(bot_module, "_DDRAGON_CHAMPION_LOAD_ATTEMPTED", True)
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    ai_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1/ai.json"
    sessions = _patch_scripted_fake_sessions(
        monkeypatch,
        [
            {page_url: asyncio.TimeoutError(), ai_url: asyncio.TimeoutError()},
            {
                page_url: (200, _mock_opgg_profile_html()),
                ai_url: (200, json.dumps(_mock_ai_data())),
            },
        ],
    )

    profile = asyncio.run(
        bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
    )

    assert profile.name == "Hide on bush"
    assert profile.solo_rank.tier == "Diamond 1"
    assert len(sessions) == 2
    assert sessions[0].requested_urls == [page_url, ai_url]
    assert sessions[1].requested_urls == [page_url, ai_url]
    assert all(session.closed for session in sessions)


def test_fetch_opgg_summoner_raises_timeout_error_after_retry_also_times_out(monkeypatch):
    monkeypatch.setattr(bot_module, "_DDRAGON_CHAMPION_LOAD_ATTEMPTED", True)
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    sessions = _patch_scripted_fake_sessions(
        monkeypatch, [{page_url: asyncio.TimeoutError()}]
    )

    with pytest.raises(bot_module.OpggError) as excinfo:
        asyncio.run(
            bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
        )

    assert len(sessions) == 2  # 첫 시도 + 자동 재시도 1회
    assert "응답이 너무 늦어요" in str(excinfo.value)


def test_fetch_opgg_summoner_retries_once_after_connection_error(monkeypatch):
    monkeypatch.setattr(bot_module, "_DDRAGON_CHAMPION_LOAD_ATTEMPTED", True)
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    ai_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1/ai.json"
    sessions = _patch_scripted_fake_sessions(
        monkeypatch,
        [
            {page_url: aiohttp.ClientConnectionError("refused")},
            {
                page_url: (200, _mock_opgg_profile_html()),
                ai_url: (200, json.dumps(_mock_ai_data())),
            },
        ],
    )

    profile = asyncio.run(
        bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
    )

    assert profile.name == "Hide on bush"
    assert len(sessions) == 2


def test_fetch_opgg_summoner_handles_unparseable_page(monkeypatch):
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    _patch_fake_session(monkeypatch, {page_url: (200, "<html><body>oops</body></html>")})

    with pytest.raises(bot_module.OpggError) as excinfo:
        asyncio.run(
            bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
        )

    assert str(excinfo.value) == bot_module.OPGG_PARSE_ERROR_MESSAGE


def test_fetch_opgg_summoner_detects_not_found_marker_in_200_page(monkeypatch):
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    _patch_fake_session(
        monkeypatch, {page_url: (200, "<html><body>Couldn't find summoner</body></html>")}
    )

    with pytest.raises(bot_module.OpggError) as excinfo:
        asyncio.run(
            bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
        )

    assert excinfo.value.not_found is True
    assert str(excinfo.value) == bot_module.OPGG_NOT_FOUND_MESSAGE


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Kai'Sa", "카이사"),
        ("Kaisa", "카이사"),
        ("Yone", "요네"),
        ("Ezreal", "이즈리얼"),
        ("MonkeyKing", "오공"),
        ("Wukong", "오공"),
        ("Jarvan IV", "자르반 4세"),
        ("JarvanIV", "자르반 4세"),
        ("Nunu & Willump", "누누와 윌럼프"),
        ("Nunu", "누누와 윌럼프"),
        ("Renata Glasc", "레나타 글라스크"),
        ("Renata", "레나타 글라스크"),
        ("Dr. Mundo", "문도 박사"),
        ("K'Sante", "크산테"),
        ("Aurora", "오로라"),
        ("Ryze", "라이즈"),
        ("Akali", "아칼리"),
        ("Syndra", "신드라"),
        ("Renekton", "레넥톤"),
        ("Orianna", "오리아나"),
        ("Vel'Koz", "벨코즈"),
        ("Cho'Gath", "초가스"),
    ],
)
def test_translate_champion_name_uses_builtin_korean_mapping(raw, expected):
    assert bot_module.translate_champion_name(raw) == expected


def test_builtin_champion_mapping_covers_all_champions_and_unknown_stays_as_is():
    # Data Dragon 내장 매핑(~170명)이 온전히 들어 있는지 확인
    assert len(bot_module.OPGG_CHAMPION_KO) >= 173
    korean_values = set(bot_module.OPGG_CHAMPION_KO.values())
    assert len(korean_values) >= 170
    assert all(not any("a" <= ch.lower() <= "z" for ch in name) for name in korean_values)
    assert bot_module.translate_champion_name("BrandNewChampion") == "BrandNewChampion"
    assert bot_module.translate_champion_name("") == ""
    assert bot_module.translate_champion_name("  Yone  ") == "요네"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("TOP", "탑"),
        ("top", "탑"),
        ("JUNGLE", "정글"),
        ("JNG", "정글"),
        ("MID", "미드"),
        ("MIDDLE", "미드"),
        ("ADC", "원딜"),
        ("BOT", "원딜"),
        ("BOTTOM", "원딜"),
        ("SUPPORT", "서폿"),
        ("SUP", "서폿"),
        ("UTILITY", "서폿"),
        ("NONE", ""),
        ("", ""),
        ("UNKNOWN_POS", "UNKNOWN_POS"),
    ],
)
def test_translate_position_korean(raw, expected):
    assert bot_module.translate_position(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Ranked Solo/Duo", "솔로랭크"),
        ("Ranked Solo", "솔로랭크"),
        ("Ranked Flex", "자유랭크"),
        ("Swiftplay", "신속 대전"),
        ("Normal", "일반"),
        ("Quickplay", "일반"),
        ("ARAM", "무작위 총력전"),
        ("ARAM Mayhem", "무작위 총력전"),
        ("Arena", "아레나"),
        ("Intermediate", "AI 상대 대전"),
        ("Intro", "AI 상대 대전"),
        ("Beginner", "AI 상대 대전"),
        ("Co-op vs AI", "AI 상대 대전"),
        ("URF", "우르프"),
        ("ARURF", "우르프"),
        ("Custom", "사용자 설정"),
        ("Custom Game", "사용자 설정"),
        ("", ""),
    ],
)
def test_translate_queue_name_korean(raw, expected):
    assert bot_module.translate_queue_name(raw) == expected


def test_build_record_embed_shows_korean_queue_for_every_recent_game_and_bolds_perfect_kda():
    bot = bot_module.MusicBot()
    profile = bot_module.SummonerProfile(
        name="유성매직",
        tag="21331",
        level=46,
        solo_rank=bot_module.RankInfo(
            tier="Bronze 3", lp=60, wins=12, losses=12, win_rate=50.0
        ),
        flex_rank=bot_module.RankInfo(),
        champions=[
            bot_module.ChampionStat(
                name="Kai'Sa", games=8, wins=4, losses=4, win_rate=50.0, kda=2.15
            ),
            bot_module.ChampionStat(
                name="Yone", games=5, wins=2, losses=3, win_rate=40.0, kda=0.57
            ),
            bot_module.ChampionStat(
                name="Ezreal", games=3, wins=2, losses=1, win_rate=67.0, kda=4.0
            ),
        ],
        recent_games=[
            bot_module.RecentGame(
                result="LOSE",
                champion="Ryze",
                position="MID",
                kills=13,
                deaths=12,
                assists=11,
                kda_text="2.00:1",
                queue_name="Ranked Solo/Duo",
            ),
            bot_module.RecentGame(
                result="WIN",
                champion="Akali",
                position="MID",
                kills=8,
                deaths=4,
                assists=11,
                kda_text="4.75:1",
                queue_name="Ranked Solo/Duo",
            ),
            bot_module.RecentGame(
                result="WIN",
                champion="Kai'Sa",
                position="ADC",
                kills=9,
                deaths=7,
                assists=9,
                kda_text="2.57:1",
                queue_name="Swiftplay",
            ),
            bot_module.RecentGame(
                result="WIN",
                champion="Yone",
                position="",
                kills=9,
                deaths=0,
                assists=7,
                kda_text="Perfect",
                queue_name="Intermediate",
            ),
            bot_module.RecentGame(
                result="LOSE",
                champion="Ezreal",
                position="BOT",
                kills=2,
                deaths=8,
                assists=0,
                kda_text="",
                queue_name="ARAM",
            ),
        ],
        url="https://op.gg/lol/summoners/kr/%EC%9C%A0%EC%84%B1%EB%A7%A4%EC%A7%81-21331",
    )

    embed = bot.build_record_embed(profile)
    fields = {field.name: field for field in embed.fields}

    assert embed.title == "유성매직#21331 전적"
    champ_value = fields["모스트 챔피언"].value
    assert "1. **카이사** · 8판 · 승률 50% · KDA 2.15" in champ_value
    assert "2. **요네** · 5판 · 승률 40% · KDA 0.57" in champ_value
    assert "3. **이즈리얼** · 3판 · 승률 67% · KDA 4.00" in champ_value

    expected_games = [
        "**패배** · **라이즈** (미드) · 13/12/11 · KDA 2.00:1 · 솔로랭크",
        "**승리** · **아칼리** (미드) · 8/4/11 · KDA 4.75:1 · 솔로랭크",
        "**승리** · **카이사** (원딜) · 9/7/9 · KDA 2.57:1 · 신속 대전",
        "**승리** · **요네** · 9/0/7 · **KDA Perfect** · AI 상대 대전",
        "**패배** · **이즈리얼** (원딜) · 2/8/0 · KDA 0.25:1 · 무작위 총력전",
    ]
    recent_value = fields["최근 게임"].value
    assert recent_value == "\n\n".join(expected_games)
    # 솔로랭크도 생략하지 않고 5판 모두 큐 이름이 붙는다
    assert recent_value.count("솔로랭크") == 2
    assert len(recent_value) <= 1024
    all_text = "\n".join(
        [embed.title, embed.description]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert not _contains_emoji(all_text)


@pytest.mark.parametrize(
    "game,expected",
    [
        (bot_module.RecentGame(kda_text="Perfect"), "**KDA Perfect**"),
        (bot_module.RecentGame(kda_text="kda perfect"), "**KDA Perfect**"),
        (bot_module.RecentGame(kills=9, deaths=0, assists=7), "**KDA Perfect**"),
        (bot_module.RecentGame(kills=0, deaths=0, assists=0), "KDA 0.00:1"),
        (
            bot_module.RecentGame(kills=13, deaths=12, assists=11, kda_text="2.00:1"),
            "KDA 2.00:1",
        ),
    ],
)
def test_format_recent_game_kda_bolds_perfect(game, expected):
    assert bot_module.format_recent_game_kda(game) == expected


def test_fetch_opgg_summoner_loads_ddragon_champion_ko_once(monkeypatch):
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    ai_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1/ai.json"
    versions_url = bot_module.DDRAGON_VERSIONS_URL
    champion_url = bot_module.DDRAGON_CHAMPION_URL_TEMPLATE.format(version="99.1.1")
    ddragon_payload = {
        "data": {
            "Newchamp": {"id": "Newchamp", "name": "새챔피언"},
            "Kaisa": {"id": "Kaisa", "name": "카이사"},
        }
    }
    monkeypatch.setattr(bot_module, "_DDRAGON_CHAMPION_LOAD_ATTEMPTED", False)
    monkeypatch.setattr(bot_module, "_OPGG_CHAMPION_KO_REMOTE", {})
    sessions = _patch_fake_session(
        monkeypatch,
        {
            page_url: (200, _mock_opgg_profile_html()),
            ai_url: (200, json.dumps(_mock_ai_data())),
            versions_url: (200, json.dumps(["99.1.1", "99.1.0"])),
            champion_url: (200, json.dumps(ddragon_payload)),
        },
    )

    asyncio.run(
        bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
    )
    assert sessions[0].requested_urls == [page_url, ai_url, versions_url, champion_url]
    key = bot_module._normalize_opgg_key("Newchamp")
    assert bot_module._OPGG_CHAMPION_KO_REMOTE[key] == "새챔피언"
    assert bot_module.translate_champion_name("Newchamp") == "새챔피언"
    assert bot_module.translate_champion_name("Kai'Sa") == "카이사"

    # 두 번째 조회부터는 Data Dragon을 다시 요청하지 않는다 (once)
    asyncio.run(
        bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
    )
    assert len(sessions) == 2
    assert sessions[1].requested_urls == [page_url, ai_url]


def test_fetch_opgg_summoner_keeps_builtin_korean_names_when_ddragon_fails(monkeypatch):
    page_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1"
    ai_url = "https://op.gg/lol/summoners/kr/Hide%20on%20bush-KR1/ai.json"
    versions_url = bot_module.DDRAGON_VERSIONS_URL
    monkeypatch.setattr(bot_module, "_DDRAGON_CHAMPION_LOAD_ATTEMPTED", False)
    monkeypatch.setattr(bot_module, "_OPGG_CHAMPION_KO_REMOTE", {})
    sessions = _patch_fake_session(
        monkeypatch,
        {
            page_url: (200, _mock_opgg_profile_html()),
            ai_url: (200, json.dumps(_mock_ai_data())),
            versions_url: asyncio.TimeoutError(),
        },
    )

    profile = asyncio.run(
        bot_module.fetch_opgg_summoner(bot_module.parse_summoner_query("Hide on bush"))
    )
    assert versions_url in sessions[0].requested_urls
    # Data Dragon이 실패해도 내장 매핑으로 한국어 이름이 그대로 나온다
    assert bot_module._OPGG_CHAMPION_KO_REMOTE == {}
    assert bot_module.translate_champion_name("Kai'Sa") == "카이사"
    bot = bot_module.MusicBot()
    embed = bot.build_record_embed(profile)
    fields = {field.name: field.value for field in embed.fields}
    assert "**요네**" in fields["모스트 챔피언"]
    assert "**아칼리**" in fields["최근 게임"]


def test_record_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("전적")

    assert command is not None
    assert command.name == "전적"
    assert set(command.aliases) == {"lol", "롤", "opgg"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert "query" in {param.name for param in command.app_command.parameters}

    recorded = []

    async def fake_handle_record(context, raw_query):
        recorded.append(raw_query)

    monkeypatch.setattr(registered_bot, "handle_record", fake_handle_record)

    for content, expected_query in [
        ("?전적 Hide on bush#KR1", "Hide on bush#KR1"),
        ("?전적 Hide on bush", "Hide on bush"),
        ("?lol Hide on bush#KR1", "Hide on bush#KR1"),
        ("?롤 Hide on bush#KR1", "Hide on bush#KR1"),
        ("?opgg Hide on bush#KR1", "Hide on bush#KR1"),
    ]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "전적"
        asyncio.run(registered_bot.invoke(ctx))
        assert recorded[-1] == expected_query


def test_help_embed_lists_record_command_without_description_or_footer():
    ctx = FakeContext(FakeGuild(82, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    field_names = [field.name for field in embed.fields]
    assert any(name.startswith("?전적") for name in field_names)
    assert "<닉네임#태그>" in next(name for name in field_names if name.startswith("?전적"))
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert all(name.startswith("?") for name in field_names)


def test_readme_documents_record_command():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "?전적" in readme
    assert "/전적" in readme
    assert "KR1" in readme


# ---------------------------------------------------------------------------
# 7) 위키백과·나무위키 검색 (?검색 / ?검색어 단축)
# ---------------------------------------------------------------------------
def _wiki_summary_payload(
    title: str = "리센느",
    extract: str = "리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
    thumbnail: str | None = "https://upload.wikimedia.org/thumb.jpg",
    page_url: str = "https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
    type_: str = "standard",
) -> dict:
    payload = {
        "type": type_,
        "title": title,
        "extract": extract,
        "content_urls": {"desktop": {"page": page_url}},
    }
    if thumbnail:
        payload["thumbnail"] = {"source": thumbnail}
    return payload


def _wiki_message_context(content: str, guild_id: int = 95) -> FakeContext:
    channel = FakeChannel()
    ctx = FakeContext(FakeGuild(guild_id, FakeVoiceClient()), channel=channel)
    ctx.message = types.SimpleNamespace(content=content)
    return ctx


def test_parse_wiki_summary_extracts_fields_and_handles_disambiguation():
    payload = _wiki_summary_payload()
    summary = bot_module.parse_wiki_summary(payload)

    assert summary is not None
    assert summary.title == "리센느"
    assert summary.extract == payload["extract"]
    assert summary.thumbnail_url == "https://upload.wikimedia.org/thumb.jpg"
    assert summary.wikipedia_url == payload["content_urls"]["desktop"]["page"]

    # disambiguation / 요약 누락은 결과 없음으로 본다
    assert bot_module.parse_wiki_summary(_wiki_summary_payload(type_="disambiguation")) is None
    assert bot_module.parse_wiki_summary({"type": "standard", "title": "리센느", "extract": ""}) is None

    summary_without_thumbnail = bot_module.parse_wiki_summary(
        _wiki_summary_payload(thumbnail=None)
    )
    assert summary_without_thumbnail is not None
    assert summary_without_thumbnail.thumbnail_url is None


def test_parse_wiki_summary_truncates_long_extract_neatly_to_500_chars():
    long_extract = " ".join(
        f"리센느는 대한민국의 걸그룹이다. {i}번째 문장이 이어진다." for i in range(80)
    )
    summary = bot_module.parse_wiki_summary(
        _wiki_summary_payload(extract=long_extract)
    )

    assert summary is not None
    assert len(summary.extract) <= bot_module.WIKI_MAX_EXTRACT_CHARS
    assert summary.extract.endswith("…")
    assert "  " not in summary.extract


def test_fetch_wikipedia_summary_uses_rest_summary_and_user_agent(monkeypatch):
    query = "리센느"
    summary_url = bot_module.build_wikipedia_summary_url(query)
    assert summary_url == (
        "https://ko.wikipedia.org/api/rest_v1/page/summary/"
        "%EB%A6%AC%EC%84%BC%EB%8A%90"
    )
    sessions = _patch_fake_session(
        monkeypatch,
        {summary_url: (200, json.dumps(_wiki_summary_payload(), ensure_ascii=False))},
    )

    summary = asyncio.run(bot_module.fetch_wikipedia_summary(query))

    assert summary.title == "리센느"
    assert summary.extract.startswith("리센느(RESCENE)")
    session = sessions[0]
    assert session.requested_urls == [summary_url]
    assert session.headers == {"User-Agent": "DiscordMusicBot/1.0"}
    assert session.timeout.total == 8.0
    assert session.closed is True


def test_fetch_wikipedia_summary_falls_back_to_opensearch_on_404(monkeypatch):
    query = "아이유 가수"
    summary_url = bot_module.build_wikipedia_summary_url(query)
    opensearch_url = bot_module.build_wikipedia_opensearch_url(query)
    resolved_url = bot_module.build_wikipedia_summary_url("아이유")
    sessions = _patch_fake_session(
        monkeypatch,
        {
            summary_url: (404, "{}"),
            opensearch_url: (
                200,
                json.dumps(
                    ["아이유 가수", ["아이유"], [""], ["https://ko.wikipedia.org/wiki/아이유"]],
                    ensure_ascii=False,
                ),
            ),
            resolved_url: (
                200,
                json.dumps(
                    _wiki_summary_payload(
                        title="아이유",
                        extract="아이유는 대한민국의 가수다.",
                        page_url="https://ko.wikipedia.org/wiki/%EC%95%84%EC%9D%B4%EC%9C%A0",
                    ),
                    ensure_ascii=False,
                ),
            ),
        },
    )

    summary = asyncio.run(bot_module.fetch_wikipedia_summary(query))

    assert summary.title == "아이유"
    assert summary.extract == "아이유는 대한민국의 가수다."
    assert sessions[0].requested_urls == [summary_url, opensearch_url, resolved_url]


def test_fetch_wikipedia_summary_resolves_disambiguation_via_opensearch(monkeypatch):
    query = "사과"
    summary_url = bot_module.build_wikipedia_summary_url(query)
    opensearch_url = bot_module.build_wikipedia_opensearch_url(query)
    resolved_url = bot_module.build_wikipedia_summary_url("사과 (과일)")
    _patch_fake_session(
        monkeypatch,
        {
            summary_url: (
                200,
                json.dumps(_wiki_summary_payload(type_="disambiguation"), ensure_ascii=False),
            ),
            opensearch_url: (
                200,
                json.dumps(["사과", ["사과 (과일)"], [""], [""]], ensure_ascii=False),
            ),
            resolved_url: (
                200,
                json.dumps(
                    _wiki_summary_payload(
                        title="사과 (과일)",
                        extract="사과는 장미과 사과나무의 열매이다.",
                    ),
                    ensure_ascii=False,
                ),
            ),
        },
    )

    summary = asyncio.run(bot_module.fetch_wikipedia_summary(query))

    assert summary.title == "사과 (과일)"
    assert summary.extract == "사과는 장미과 사과나무의 열매이다."


def test_fetch_wikipedia_summary_raises_not_found_when_opensearch_empty(monkeypatch):
    _patch_fake_session(monkeypatch, {})

    with pytest.raises(bot_module.WikiError) as excinfo:
        asyncio.run(bot_module.fetch_wikipedia_summary("없는문서"))

    assert excinfo.value.not_found is True


def test_fetch_wikipedia_summary_reports_timeout(monkeypatch):
    summary_url = bot_module.build_wikipedia_summary_url("리센느")
    _patch_fake_session(monkeypatch, {summary_url: asyncio.TimeoutError()})

    with pytest.raises(bot_module.WikiError) as excinfo:
        asyncio.run(bot_module.fetch_wikipedia_summary("리센느"))

    assert excinfo.value.not_found is False
    assert "너무 늦어요" in str(excinfo.value)


def test_build_wiki_embed_is_clean_with_thumbnail_and_links():
    bot = bot_module.MusicBot()
    summary = bot_module.WikiSummary(
        title="리센느",
        extract="리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url="https://upload.wikimedia.org/thumb.jpg",
    )

    embed = bot.build_wiki_embed(summary)

    assert embed.title == "리센느"
    assert embed.url == summary.wikipedia_url
    assert embed.description == summary.extract
    assert embed.thumbnail.url == summary.thumbnail_url
    fields = _embed_fields(embed)
    links = fields["더 보기"]
    assert (
        "[나무위키에서 보기](https://namu.wiki/w/%EB%A6%AC%EC%84%BC%EB%8A%90)"
        in links
    )
    assert f"[위키백과에서 보기]({summary.wikipedia_url})" in links
    assert "  ·  " in links
    all_text = "\n".join(
        [embed.title, embed.description, embed.footer.text or ""]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert not _contains_emoji(all_text)


def test_build_wiki_embed_without_thumbnail():
    bot = bot_module.MusicBot()
    summary = bot_module.WikiSummary(
        title="강원중학교",
        extract="강원중학교는 강원특별자치도 춘천시에 위치한 중학교이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EA%B0%95%EC%9B%90%EC%A4%91%ED%95%99%EA%B5%90",
        thumbnail_url=None,
    )

    embed = bot.build_wiki_embed(summary)

    assert embed.title == "강원중학교"
    assert embed.thumbnail.url in (None, "")
    assert "https://namu.wiki/w/%EA%B0%95%EC%9B%90%EC%A4%91%ED%95%99%EA%B5%90" in embed.fields[0].value


def test_search_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    import inspect

    command = registered_bot.get_command("검색")

    assert command is not None
    assert command.name == "검색"
    assert set(command.aliases) == {"위키", "사전", "wiki"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert "query" in {param.name for param in command.app_command.parameters}
    assert command.clean_params["query"].kind is inspect.Parameter.KEYWORD_ONLY

    recorded = []

    async def fake_handle_search(context, raw_query):
        recorded.append(raw_query)

    monkeypatch.setattr(registered_bot, "handle_search", fake_handle_search)

    for content, expected_query in [
        ("?검색 리센느", "리센느"),
        ("?위키 아이유", "아이유"),
        ("?사전 강원중학교", "강원중학교"),
        ("?wiki NewJeans", "NewJeans"),
    ]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "검색"
        asyncio.run(registered_bot.invoke(ctx))
        assert recorded[-1] == expected_query


def test_handle_search_sends_wiki_embed_when_found(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(91, FakeVoiceClient()))
    calls = []
    web_calls = []
    summary = bot_module.WikiSummary(
        title="리센느",
        extract="리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url="https://upload.wikimedia.org/thumb.jpg",
    )

    async def fake_fetch(query, **kwargs):
        calls.append(query)
        return summary

    async def fake_web_fetch(query, **kwargs):
        web_calls.append((query, kwargs))
        return []

    async def forbidden_image_fetch(*args, **kwargs):
        raise AssertionError("위키백과 문서가 있으면 대표 사진을 찾지 않는다")

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", forbidden_image_fetch)

    asyncio.run(bot.handle_search(ctx, "리센느"))

    assert ctx.defer_calls == 1
    assert calls == ["리센느"]
    assert web_calls == [("리센느", {"limit": 3})]
    assert len(ctx.sent) == 1
    _, kwargs = ctx.sent[-1]
    embed = kwargs["embed"]
    assert embed.title == "리센느"
    assert embed.description == summary.extract
    assert embed.url == summary.wikipedia_url
    assert "https://namu.wiki/w/%EB%A6%AC%EC%84%BC%EB%8A%90" in embed.fields[0].value
    # 웹 결과가 없으면 웹 검색 결과 필드를 넣지 않는다
    assert "웹 검색 결과" not in {field.name for field in embed.fields}


def test_handle_search_not_found_replies_with_namuwiki_and_google_search_links(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(92, FakeVoiceClient()))

    async def fake_fetch(query, **kwargs):
        raise bot_module.WikiError(bot_module.WIKI_NOT_FOUND_MESSAGE, not_found=True)

    async def fake_web_fetch(query, **kwargs):
        return []

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)

    asyncio.run(bot.handle_search(ctx, "리센느"))

    assert ctx.defer_calls == 1
    assert len(ctx.sent) == 1
    args, kwargs = ctx.sent[-1]
    assert "embed" not in kwargs
    text = args[0]
    assert "찾지 못했어요" in text
    assert "https://namu.wiki/Search?q=%EB%A6%AC%EC%84%BC%EB%8A%90" in text
    assert (
        "https://www.google.com/search?q=%EB%A6%AC%EC%84%BC%EB%8A%90&hl=ko" in text
    )


def test_command_not_found_shorthand_triggers_lookup_and_sends_embed(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = _wiki_message_context("?리센느")
    calls = []
    summary = bot_module.WikiSummary(
        title="리센느",
        extract="리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url=None,
    )

    async def fake_fetch(query, **kwargs):
        calls.append(query)
        return summary

    async def forbidden_web_fetch(*args, **kwargs):
        raise AssertionError("단축 입력에서는 DuckDuckGo 웹 검색을 호출하지 않는다")

    async def forbidden_image_fetch(*args, **kwargs):
        raise AssertionError("위키백과 문서가 있으면 대표 사진을 찾지 않는다")

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", forbidden_web_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", forbidden_image_fetch)

    asyncio.run(
        bot.on_command_error(ctx, bot_module.commands.CommandNotFound("?리센느"))
    )

    assert calls == ["리센느"]
    assert ctx.defer_calls == 0
    assert len(ctx.sent) == 1
    _, kwargs = ctx.sent[-1]
    embed = kwargs["embed"]
    assert embed.title == "리센느"
    assert embed.description == summary.extract
    links = _embed_fields(embed)["더 보기"]
    assert "[구글에서 보기](" + bot_module.build_google_search_url("리센느") + ")" in links
    assert "웹 검색 결과" not in _embed_fields(embed)


def test_command_not_found_shorthand_falls_back_to_web_search_when_wiki_misses(
    monkeypatch,
):
    bot = bot_module.MusicBot()
    ctx = _wiki_message_context("?텐코시부키")
    wiki_calls = []
    web_calls = []
    image_calls = []
    image_url = "https://tse1.mm.bing.net/th?id=tenkoshibuki"

    async def fake_fetch(query, **kwargs):
        wiki_calls.append(query)
        raise bot_module.WikiError(bot_module.WIKI_NOT_FOUND_MESSAGE, not_found=True)

    async def fake_web_fetch(query, **kwargs):
        web_calls.append((query, kwargs))
        return _web_results_sample()[:3]

    async def fake_image_fetch(query, **kwargs):
        image_calls.append(query)
        return image_url

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", fake_image_fetch)

    asyncio.run(
        bot.on_command_error(ctx, bot_module.commands.CommandNotFound("?텐코시부키"))
    )

    assert wiki_calls == ["텐코시부키"]
    assert web_calls == [("텐코시부키", {"limit": 3})]
    assert image_calls == ["텐코시부키"]
    assert ctx.defer_calls == 0
    assert len(ctx.sent) == 1
    _, kwargs = ctx.sent[-1]
    embed = kwargs["embed"]
    assert embed.title == "검색 결과: 텐코시부키"
    assert embed.thumbnail.url == image_url
    assert embed.description == "리센느는 대한민국의 걸그룹이다."
    assert "[리센느 - 위키백과]" not in embed.description
    assert "example.com" not in embed.description
    fields = _embed_fields(embed)
    assert list(fields) == ["더 보기"]
    links = fields["더 보기"]
    assert (
        "[나무위키에서 검색](https://namu.wiki/Search?q=%ED%85%90%EC%BD%94%EC%8B%9C%EB%B6%80%ED%82%A4)"
        in links
    )
    assert (
        f"[구글에서 검색]({bot_module.build_google_search_url('텐코시부키')})"
        in links
    )
    assert "찾지 못했어요" not in embed.description


def test_command_not_found_shorthand_stays_silent_when_wiki_and_web_both_miss(
    monkeypatch,
):
    bot = bot_module.MusicBot()
    ctx = _wiki_message_context("?뭐야")
    calls = []
    web_calls = []

    async def fake_fetch(query, **kwargs):
        calls.append(query)
        raise bot_module.WikiError(bot_module.WIKI_NOT_FOUND_MESSAGE, not_found=True)

    async def fake_web_fetch(query, **kwargs):
        web_calls.append((query, kwargs))
        return []

    async def fake_image_fetch(query, **kwargs):
        return None

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", fake_image_fetch)

    asyncio.run(
        bot.on_command_error(ctx, bot_module.commands.CommandNotFound("?뭐야"))
    )

    assert calls == ["뭐야"]
    assert web_calls == [("뭐야", {"limit": 3})]
    assert ctx.sent == []
    assert ctx.channel.sent == []
    assert ctx.defer_calls == 0


def test_command_not_found_shorthand_stays_silent_when_web_search_raises(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = _wiki_message_context("?텐코시부키")

    async def fake_fetch(query, **kwargs):
        raise bot_module.WikiError(bot_module.WIKI_NOT_FOUND_MESSAGE, not_found=True)

    async def broken_web_fetch(query, **kwargs):
        raise RuntimeError("web exploded")

    async def fake_image_fetch(query, **kwargs):
        return None

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", broken_web_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", fake_image_fetch)

    asyncio.run(
        bot.on_command_error(ctx, bot_module.commands.CommandNotFound("?텐코시부키"))
    )

    assert ctx.sent == []
    assert ctx.channel.sent == []


@pytest.mark.parametrize(
    "term,expected",
    [
        ("리센느", True),
        ("NewJeans", True),
        ("강원중학교", True),
        ("ㅋㅋ", False),
        ("ㅎㅎ", False),
        ("ㅇㅇ", False),
        ("ㄴㄴ", False),
        ("ㄷㄷ", False),
        ("ㄱㄱ", False),
        ("ㅠㅠ", False),
        ("ㅜㅜ", False),
        ("ㅇㅋ", False),
        ("ㅋ", False),
        ("a", False),
        ("123", False),
        ("123abc", False),
        ("!리센느", False),
        ("example.com", False),
        ("", False),
    ],
)
def test_is_valid_wiki_shorthand_filters_noise_and_jamo_filler(term, expected):
    assert bot_module.is_valid_wiki_shorthand(term) is expected


@pytest.mark.parametrize(
    "content",
    [
        "??",
        "?!",
        "?!!",
        "?..",
        "?123",
        "?123abc",
        "?a",
        "?",
        "?   ",
        "?https://example.com",
        "?www.example.com",
        "?example.com",
        "?!리센느",
        "?ㅋㅋ",
        "?ㅇㅇ",
        "?ㅎㅎ",
        "?ㄴㄴ",
        "?ㄷㄷ",
        "?ㄱㄱ",
        "?ㅠㅠ",
        "?ㅜㅜ",
        "?ㅇㅋ",
        "!리센느",
        "리센느",
    ],
)
def test_command_not_found_shorthand_ignores_noise_without_network_calls(
    monkeypatch, content
):
    bot = bot_module.MusicBot()
    ctx = _wiki_message_context(content)
    wiki_calls = []
    web_calls = []

    async def fake_fetch(query, **kwargs):
        wiki_calls.append(query)
        raise AssertionError("noise 입력에서는 위키백과 호출이 없어야 한다")

    async def fake_web_fetch(query, **kwargs):
        web_calls.append(query)
        raise AssertionError("noise 입력에서는 웹 검색 호출이 없어야 한다")

    async def forbidden_image_fetch(query, **kwargs):
        raise AssertionError("noise 입력에서는 대표 사진 호출이 없어야 한다")

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", forbidden_image_fetch)

    asyncio.run(
        bot.on_command_error(
            ctx, bot_module.commands.CommandNotFound(content)
        )
    )

    assert wiki_calls == []
    assert web_calls == []
    assert ctx.sent == []
    assert ctx.channel.sent == []
    assert ctx.defer_calls == 0


def test_help_embed_lists_search_command_without_description_or_footer():
    ctx = FakeContext(FakeGuild(96, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert "?검색 <검색어>" in fields
    assert (
        fields["?검색 <검색어>"]
        == "위키백과·웹 요약 및 나무위키·구글 링크 (?검색어 도 가능 · 위키, 사전, wiki)"
    )
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert all(name.startswith("?") for name in fields)


def test_readme_documents_wiki_search_command_and_shorthand():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "?검색" in readme
    assert "/검색" in readme
    assert "?단어" in readme
    assert "위키백과" in readme
    assert "나무위키" in readme
    assert "구글" in readme
    assert "DuckDuckGo" in readme


# ---------------------------------------------------------------------------
# 7-2) 구글 링크·웹 검색 결과 (?검색 보강)
# ---------------------------------------------------------------------------
def _ddg_result_html(
    title: str,
    href: str,
    snippet: str = "",
    *,
    ad: bool = False,
) -> str:
    """DuckDuckGo HTML 검색 결과 페이지와 같은 구조의 결과 블록을 만든다."""
    ad_class = " result--ad" if ad else ""
    return (
        f'<div class="result results_links{ad_class}">'
        '<div class="links_main result__body">'
        '<h2 class="result__title">'
        f'<a rel="nofollow" class="result__a" href="{href}">{title}</a>'
        "</h2>"
        f'<a class="result__snippet" href="{href}">{snippet}</a>'
        "</div></div>"
    )


def _ddg_html_page(count: int = 3) -> str:
    blocks = [
        _ddg_result_html(
            f"결과 {i + 1}",
            f"//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2F{i + 1}&amp;rut=r{i}",
            f"요약 {i + 1}",
        )
        for i in range(count)
    ]
    return "<html><body>" + "".join(blocks) + "</body></html>"


def _web_results_sample() -> list:
    return [
        bot_module.WebSearchResult(
            title="리센느 - 위키백과",
            url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
            snippet="리센느는 대한민국의 걸그룹이다.",
        ),
        bot_module.WebSearchResult(
            title="리센느 공식 [채널]",
            url="https://www.youtube.com/@RESCENE",
            snippet="@everyone 멘션과 [대괄호] 테스트 " + "가" * 200,
        ),
        bot_module.WebSearchResult(
            title="세 번째 결과",
            url="https://example.com/3",
            snippet="세 번째 요약",
        ),
        bot_module.WebSearchResult(
            title="네 번째 결과",
            url="https://example.com/4",
            snippet="네 번째 요약",
        ),
    ]


def test_build_google_search_url_encodes_query_with_plus_and_hl_ko():
    assert bot_module.build_google_search_url("아이유 좋은날") == (
        "https://www.google.com/search?q="
        "%EC%95%84%EC%9D%B4%EC%9C%A0+%EC%A2%8B%EC%9D%80%EB%82%A0&hl=ko"
    )
    assert bot_module.build_google_search_url("  NewJeans  ") == (
        "https://www.google.com/search?q=NewJeans&hl=ko"
    )
    assert bot_module.build_google_search_url("") == (
        "https://www.google.com/search?q=&hl=ko"
    )


def test_parse_duckduckgo_html_extracts_unwraps_unescapes_and_skips_ads():
    html_text = (
        _ddg_result_html(
            "광고 결과",
            "https://duckduckgo.com/y.js?ad_domain=shop.example&amp;u3=https%3A%2F%2Fshop.example",
            "사야 해요",
            ad=True,
        )
        + _ddg_result_html(
            "<b>리센느</b> - 위키백과, 우리 모두의 백과사전",
            "//duckduckgo.com/l/?uddg=https%3A%2F%2Fko.wikipedia.org%2Fwiki%2F%EB%A6%AC%EC%84%BC%EB%8A%90&amp;rut=abc123",
            "리센느(RESCENE)는 대한민국의 &quot;5인조&quot; 걸그룹이다 &amp; 더 &lt;알려져&gt; 있다.",
        )
        + _ddg_result_html(
            "리센느 공식 채널",
            "https://www.youtube.com/@RESCENE",
            "공식 유튜브 채널입니다.",
        )
    )

    results = bot_module.parse_duckduckgo_html(html_text)

    assert len(results) == 2
    first, second = results
    assert first.title == "리센느 - 위키백과, 우리 모두의 백과사전"
    # uddg 파라미터의 퍼센트 인코딩이 풀려 실제 주소가 된다
    assert first.url == "https://ko.wikipedia.org/wiki/리센느"
    assert first.snippet == (
        '리센느(RESCENE)는 대한민국의 "5인조" 걸그룹이다 & 더 <알려져> 있다.'
    )
    assert second.title == "리센느 공식 채널"
    assert second.url == "https://www.youtube.com/@RESCENE"
    assert second.snippet == "공식 유튜브 채널입니다."

    limited = bot_module.parse_duckduckgo_html(html_text, limit=1)
    assert [result.title for result in limited] == ["리센느 - 위키백과, 우리 모두의 백과사전"]
    assert bot_module.parse_duckduckgo_html(html_text, limit=0) == []


def test_parse_duckduckgo_html_handles_empty_and_broken_html():
    assert bot_module.parse_duckduckgo_html("") == []
    assert bot_module.parse_duckduckgo_html("   ") == []
    assert (
        bot_module.parse_duckduckgo_html(
            "<html><body><div class='no-results'>검색 결과가 없습니다</div></body></html>"
        )
        == []
    )
    # 봇 차단(anomaly) 페이지 — 결과 요소가 없으니 빈 목록
    assert (
        bot_module.parse_duckduckgo_html(
            '<html><body><div class="anomaly-modal__modal">'
            "Please complete the following challenge</div></body></html>"
        )
        == []
    )
    # 닫히지 않은 태그/안전하지 않은 URL
    assert (
        bot_module.parse_duckduckgo_html(
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com">'
        )
        == []
    )
    assert (
        bot_module.parse_duckduckgo_html(
            '<a class="result__a" href="javascript:alert(1)">나쁜 링크</a>'
        )
        == []
    )


def test_unwrap_duckduckgo_url_and_ad_detection():
    assert (
        bot_module.unwrap_duckduckgo_url(
            "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa%3Fb%3D1%26c%3D2&amp;rut=x"
        )
        == "https://example.com/a?b=1&c=2"
    )
    assert (
        bot_module.unwrap_duckduckgo_url(
            "https://duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.org%2F"
        )
        == "https://example.org/"
    )
    assert (
        bot_module.unwrap_duckduckgo_url("https://direct.example/path")
        == "https://direct.example/path"
    )
    assert bot_module.unwrap_duckduckgo_url("//duckduckgo.com/l/?rut=no-uddg") == ""
    assert bot_module.unwrap_duckduckgo_url("javascript:alert(1)") == ""
    assert bot_module.unwrap_duckduckgo_url("") == ""
    assert bot_module.is_duckduckgo_ad_href("https://duckduckgo.com/y.js?ad_domain=x") is True
    assert (
        bot_module.is_duckduckgo_ad_href(
            "//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com"
        )
        is False
    )


def test_fetch_web_search_results_uses_duckduckgo_html(monkeypatch):
    query = "리센느 활동"
    url = bot_module.build_duckduckgo_search_url(query)
    assert url.startswith("https://html.duckduckgo.com/html/?q=")
    sessions = _patch_fake_session(monkeypatch, {url: (200, _ddg_html_page(4))})

    results = asyncio.run(bot_module.fetch_web_search_results(query, limit=3))

    assert [result.title for result in results] == ["결과 1", "결과 2", "결과 3"]
    assert results[0].url == "https://example.com/1"
    assert results[0].snippet == "요약 1"
    session = sessions[0]
    assert session.requested_urls == [url]
    assert session.headers == bot_module.DDG_HEADERS
    assert session.timeout.total == 8.0
    assert session.closed is True

    # 빈 검색어·빈 페이지·차단 페이지는 조용히 빈 목록
    assert asyncio.run(bot_module.fetch_web_search_results("  ")) == []
    _patch_fake_session(
        monkeypatch,
        {
            bot_module.build_duckduckgo_search_url("막힘"): (
                200,
                '<div class="anomaly-modal__modal">challenge</div>',
            )
        },
    )
    assert asyncio.run(bot_module.fetch_web_search_results("막힘")) == []


@pytest.mark.parametrize(
    "failure",
    [
        (503, "unavailable"),
        asyncio.TimeoutError(),
        aiohttp.ClientError("boom"),
    ],
)
def test_fetch_web_search_results_returns_empty_on_failure(monkeypatch, failure):
    url = bot_module.build_duckduckgo_search_url("리센느")
    _patch_fake_session(monkeypatch, {url: failure})

    assert asyncio.run(bot_module.fetch_web_search_results("리센느")) == []


def test_extract_ddg_vqd_handles_quotes_and_missing_token():
    assert (
        bot_module.extract_ddg_vqd('... vqd="4-127275687262662988" ...')
        == "4-127275687262662988"
    )
    assert bot_module.extract_ddg_vqd("vqd='4-123-456'") == "4-123-456"
    assert bot_module.extract_ddg_vqd("var x = vqd=4-12345&y=1") == "4-12345"
    assert bot_module.extract_ddg_vqd("<html>no token</html>") is None
    assert bot_module.extract_ddg_vqd("") is None
    assert bot_module.extract_ddg_vqd(None) is None


def test_build_duckduckgo_image_api_url_enables_safe_search_and_korean_region():
    url = bot_module.build_duckduckgo_image_api_url("이나리", "4-12345")
    assert url.startswith("https://duckduckgo.com/i.js?")
    assert "l=kr-kr" in url
    assert "o=json" in url
    assert "q=%EC%9D%B4%EB%82%98%EB%A6%AC" in url
    assert "vqd=4-12345" in url
    assert "p=1" in url
    assert bot_module.build_duckduckgo_vqd_url("이나리") == (
        "https://duckduckgo.com/?q=%EC%9D%B4%EB%82%98%EB%A6%AC"
    )


def test_pick_ddg_image_url_prefers_thumbnail_and_skips_bad_or_ad_urls():
    payload = {
        "results": [
            {
                "thumbnail": "https://tse1.mm.bing.net/th?id=1",
                "image": "https://example.com/1.jpg",
            },
            {
                "thumbnail": "https://tse1.mm.bing.net/th?id=2",
                "image": "https://example.com/2.jpg",
            },
        ]
    }
    assert bot_module.pick_ddg_image_url(payload) == (
        "https://tse1.mm.bing.net/th?id=1"
    )

    # data URI·.svg·http 썸네일은 건너뛰고 https image 로 폴백
    payload = {
        "results": [
            {
                "thumbnail": "data:image/png;base64,AAAA",
                "image": "https://example.com/a.jpg",
            },
            {
                "thumbnail": "https://example.com/icon.svg",
                "image": "https://example.com/b.jpg",
            },
            {
                "thumbnail": "http://example.com/insecure.jpg",
                "image": "https://example.com/c.jpg",
            },
        ]
    }
    assert bot_module.pick_ddg_image_url(payload) == "https://example.com/a.jpg"

    # bannerpop 광고 URL 은 앞 5개 안에 더 나은 결과가 있으면 건너뛴다
    payload = {
        "results": [
            {
                "thumbnail": "https://bannerpop.example/ad.jpg",
                "image": "https://bannerpop.example/ad2.jpg",
            },
            {
                "thumbnail": "https://tse1.mm.bing.net/th?id=good",
                "image": "https://example.com/good.jpg",
            },
        ]
    }
    assert bot_module.pick_ddg_image_url(payload) == (
        "https://tse1.mm.bing.net/th?id=good"
    )

    # 앞 5개에 유효한 결과가 없으면 6번째는 보지 않는다
    payload = {
        "results": [{"thumbnail": "data:image/png;base64,AAAA"}] * 5
        + [{"thumbnail": "https://tse1.mm.bing.net/th?id=late"}]
    }
    assert bot_module.pick_ddg_image_url(payload) is None

    # bannerpop 뿐이면 어쩔 수 없이 그 값을 쓴다
    only_ads = {"results": [{"thumbnail": "https://bannerpop.example/ad.jpg"}]}
    assert bot_module.pick_ddg_image_url(only_ads) == (
        "https://bannerpop.example/ad.jpg"
    )

    assert bot_module.pick_ddg_image_url({}) is None
    assert bot_module.pick_ddg_image_url({"results": "not a list"}) is None
    assert bot_module.pick_ddg_image_url(None) is None
    assert bot_module.pick_ddg_image_url(
        {"results": [{"thumbnail": "", "image": "not-a-url"}]}
    ) is None


def test_fetch_web_image_url_uses_vqd_and_returns_https_thumbnail(monkeypatch):
    query = "이나리"
    vqd_url = bot_module.build_duckduckgo_vqd_url(query)
    api_url = bot_module.build_duckduckgo_image_api_url(query, "4-12345-678")
    page = '<html><script>vqd="4-12345-678";</script></html>'
    payload = {
        "results": [
            {
                "thumbnail": "https://tse1.mm.bing.net/th?id=inari",
                "image": "https://example.com/inari.jpg",
            }
        ]
    }
    sessions = _patch_fake_session(
        monkeypatch,
        {vqd_url: (200, page), api_url: (200, json.dumps(payload))},
    )

    url = asyncio.run(bot_module.fetch_web_image_url(query))

    assert url == "https://tse1.mm.bing.net/th?id=inari"
    session = sessions[0]
    assert session.requested_urls == [vqd_url, api_url]
    assert session.headers["Referer"] == "https://duckduckgo.com/"
    assert session.headers["User-Agent"] == bot_module.DDG_USER_AGENT
    assert session.timeout.total == 6.0
    assert session.closed is True
    # 이미지 API 요청은 브라우저 fetch 헤더를 함께 보낸다(DDG 202 challenge 회피)
    api_headers = session.request_kwargs[1]["headers"]
    assert api_headers["Referer"] == "https://duckduckgo.com/"
    assert api_headers["Sec-Fetch-Mode"] == "cors"
    assert api_headers["Sec-Fetch-Site"] == "same-origin"
    assert api_headers["Accept"] == "*/*"
    # 이미지 API 요청에 SafeSearch(p=1)와 kr-kr 지역이 들어간다
    assert "p=1" in session.requested_urls[1]
    assert "l=kr-kr" in session.requested_urls[1]
    # 빈 검색어는 요청 없이 None
    assert asyncio.run(bot_module.fetch_web_image_url("  ")) is None


def test_fetch_web_image_url_returns_none_without_vqd_token(monkeypatch):
    query = "이나리"
    vqd_url = bot_module.build_duckduckgo_vqd_url(query)
    sessions = _patch_fake_session(
        monkeypatch, {vqd_url: (200, "<html>no token</html>")}
    )

    assert asyncio.run(bot_module.fetch_web_image_url(query)) is None
    assert sessions[0].requested_urls == [vqd_url]


@pytest.mark.parametrize(
    "failure",
    [
        (500, "server error"),
        (503, "unavailable"),
        asyncio.TimeoutError(),
        aiohttp.ClientError("boom"),
    ],
)
def test_fetch_web_image_url_returns_none_on_vqd_failure(monkeypatch, failure):
    query = "이나리"
    vqd_url = bot_module.build_duckduckgo_vqd_url(query)
    _patch_fake_session(monkeypatch, {vqd_url: failure})

    assert asyncio.run(bot_module.fetch_web_image_url(query)) is None


def test_fetch_web_image_url_handles_api_failures_and_bad_json(monkeypatch):
    query = "이나리"
    vqd_url = bot_module.build_duckduckgo_vqd_url(query)
    api_url = bot_module.build_duckduckgo_image_api_url(query, "4-1")
    page = '<html>vqd="4-1"</html>'

    for api_response in [
        (500, "err"),
        (503, "unavailable"),
        asyncio.TimeoutError(),
        aiohttp.ClientError("boom"),
        (200, "{not json"),
        (200, "[]"),
    ]:
        _patch_fake_session(
            monkeypatch, {vqd_url: (200, page), api_url: api_response}
        )
        assert asyncio.run(bot_module.fetch_web_image_url(query)) is None


def test_build_web_search_embed_sets_thumbnail_only_for_valid_url():
    results = _web_results_sample()[:1]
    thumb = "https://tse1.mm.bing.net/th?id=inari"

    with_image = bot_module.build_web_search_embed(
        "이나리", results, thumbnail_url=thumb
    )
    assert with_image.thumbnail.url == thumb

    without_image = bot_module.build_web_search_embed("이나리", results)
    assert without_image.thumbnail.url is None

    none_image = bot_module.build_web_search_embed(
        "이나리", results, thumbnail_url=None
    )
    assert none_image.thumbnail.url is None

    http_image = bot_module.build_web_search_embed(
        "이나리", results, thumbnail_url="http://example.com/a.jpg"
    )
    assert http_image.thumbnail.url == "http://example.com/a.jpg"

    for bad in [
        "",
        "   ",
        "data:image/png;base64,AAAA",
        "javascript:alert(1)",
        "https://",
        "not-a-url",
    ]:
        embed = bot_module.build_web_search_embed(
            "이나리", results, thumbnail_url=bad
        )
        assert embed.thumbnail.url is None


def test_summarize_web_results_cleans_noise_and_caps_at_four_sentences():
    results = [
        bot_module.WebSearchResult(
            title="이나리 - 나무위키",
            url="https://namu.wiki/w/이나리",
            snippet=(
                "3.3. 일본 의 지명 (편집) ... "
                "이나리 신사(稲荷神社)에서 유래한 지명이다. 자세... ku... "
                "이나리 신사(稲荷神社)에서 유래한 지명이다."
            ),
        ),
        bot_module.WebSearchResult(
            title="이나리 신사 - 위키백과",
            url="https://ko.wikipedia.org/wiki/이나리_신사",
            snippet=(
                "[편집] 이나리 신사는 일본 교토에 있는 신사이다. "
                "이나리 신사는 711년에 세워졌다."
            ),
        ),
        bot_module.WebSearchResult(
            title="이나리 - 한국민족문화대백과",
            url="https://encykorea.aks.ac.kr/",
            snippet=(
                "이나리는 일본 신화에 등장하는 곡물의 신이다. "
                "이나리 신앙은 농경과 깊은 관련이 있다. "
                "이나리 신사는 전국에 퍼져 있다."
            ),
        ),
    ]

    summary = bot_module.summarize_web_results(results, query="이나리", max_sentences=4)

    sentences = [part.strip() for part in summary.split(". ") if part.strip()]
    assert len(sentences) == 4
    assert "3.3." not in summary
    assert "(편집)" not in summary
    assert "[편집]" not in summary
    assert "자세..." not in summary
    assert "ku..." not in summary
    assert "..." not in summary
    assert "일본 의 지명" not in summary
    assert summary.count("이나리 신사(稲荷神社)에서 유래한 지명이다.") == 1
    assert "이나리 신사는 일본 교토에 있는 신사이다." in summary
    assert summary.startswith("이나리 신사(稲荷神社)에서 유래한 지명이다.")
    assert not _contains_emoji(summary)


def test_summarize_web_results_prefers_korean_and_dedupes_near_duplicates():
    results = [
        bot_module.WebSearchResult(
            title="Inari - Steam",
            url="https://store.steampowered.com/app/1",
            snippet=(
                "Inari is a relaxing farming game about a fox spirit. "
                "Wishlist it now on Steam."
            ),
        ),
        bot_module.WebSearchResult(
            title="이나리 - 나무위키",
            url="https://namu.wiki/w/이나리",
            snippet=(
                "이나리는 일본 신화에 등장하는 곡물의 신이다. "
                "이나리 신앙은 농경과 깊은 관련이 있다. "
                "이나리 신사는 일본 전국에 퍼져 있다. "
                "교토의 후시미이나리타이샤가 대표적이다. "
                "이나리는 일본 신화에 등장하는 곡물의 신이다!"
            ),
        ),
    ]

    summary = bot_module.summarize_web_results(results, query="이나리", max_sentences=4)

    assert "Inari" not in summary
    assert "곡물의 신" in summary
    assert summary.count("곡물의 신") == 1
    assert summary.startswith("이나리는 일본 신화에 등장하는 곡물의 신이다.")
    assert len([part for part in summary.split(". ") if part.strip()]) == 4


def test_summarize_web_results_fills_with_english_only_when_needed():
    results = [
        bot_module.WebSearchResult(
            title="Inari - Steam",
            url="https://store.steampowered.com/app/1",
            snippet="Inari is a relaxing farming game about a fox spirit.",
        ),
        bot_module.WebSearchResult(
            title="이나리 - 나무위키",
            url="https://namu.wiki/w/이나리",
            snippet="이나리는 일본 신화에 등장하는 곡물의 신이다.",
        ),
    ]

    summary = bot_module.summarize_web_results(results, query="이나리", max_sentences=4)

    assert summary.startswith("이나리는 일본 신화에 등장하는 곡물의 신이다.")
    assert "Inari is a relaxing farming game about a fox spirit." in summary


def test_summarize_web_results_falls_back_to_cleaned_snippet_when_no_sentences():
    results = [
        bot_module.WebSearchResult(
            title="이나리 - 나무위키",
            url="https://namu.wiki/w/이나리",
            snippet="3.3. 일본 의 지명 (편집) ... 자세... ku...",
        )
    ]

    summary = bot_module.summarize_web_results(results, max_sentences=4)

    assert summary
    assert "3.3." not in summary
    assert "(편집)" not in summary
    assert "..." not in summary
    assert bot_module.summarize_web_results([]) == ""
    assert bot_module.summarize_web_results(results, max_sentences=0) == ""


def test_build_web_search_embed_renders_clean_summary_and_links_only():
    results = [
        bot_module.WebSearchResult(
            title="이나리 - 나무위키",
            url="https://namu.wiki/w/이나리",
            snippet=(
                "3.3. 일본 의 지명 (편집) ... "
                "이나리 신사(稲荷神社)에서 유래한 지명이다. 자세... ku..."
            ),
        ),
        bot_module.WebSearchResult(
            title="이나리 - 게임",
            url="https://example.com/game",
            snippet=(
                "이나리는 일본 신화에 등장하는 곡물의 신이다. "
                "이나리 신앙은 농경과 깊은 관련이 있다. "
                "이나리 신사는 일본 전국에 퍼져 있다. "
                "교토의 후시미이나리타이샤가 대표적이다."
            ),
        ),
    ]

    embed = bot_module.build_web_search_embed("이나리", results)

    assert embed.title == "검색 결과: 이나리"
    assert "이나리 신사(稲荷神社)에서 유래한 지명이다." in embed.description
    assert "3.3." not in embed.description
    assert "(편집)" not in embed.description
    assert "자세..." not in embed.description
    assert "ku..." not in embed.description
    assert "http" not in embed.description
    assert "namu.wiki" not in embed.description
    assert embed.description.count(". ") <= 3
    fields = _embed_fields(embed)
    assert list(fields) == ["더 보기"]
    links = fields["더 보기"]
    assert (
        f"[나무위키에서 검색]({bot_module.build_namuwiki_search_url('이나리')})"
        in links
    )
    assert (
        f"[구글에서 검색]({bot_module.build_google_search_url('이나리')})" in links
    )
    assert "example.com" not in links
    assert not _contains_emoji(embed.description)
    # 결과가 없으면 빈 문구 대신 안내 문구
    empty = bot_module.build_web_search_embed("이나리", [])
    assert empty.description == "웹 검색 결과가 없어요."


def test_build_web_search_embed_sanitizes_mentions_and_brackets():
    results = [
        bot_module.WebSearchResult(
            title="이나리",
            url="https://example.com/1",
            snippet="@everyone [공지] 이나리 신사는 일본 전국에 퍼져 있다.",
        )
    ]

    embed = bot_module.build_web_search_embed("이나리", results)

    assert "@everyone" not in embed.description
    assert "@\u200b" in embed.description
    assert "[공지]" not in embed.description
    assert "(공지)" in embed.description


def test_build_wiki_embed_limits_summary_to_four_sentences():
    bot = bot_module.MusicBot()
    summary = bot_module.WikiSummary(
        title="리센느",
        extract=(
            "리센느는 대한민국의 5인조 걸그룹이다. "
            "2024년에 데뷔했다. "
            "멤버는 다섯 명이다. "
            "대표곡이 여러 곡 있다. "
            "다섯 번째 문장은 잘려야 한다."
        ),
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url=None,
    )

    embed = bot.build_wiki_embed(summary)

    assert embed.description.endswith("대표곡이 여러 곡 있다.")
    assert "다섯 번째 문장" not in embed.description
    short = bot_module.WikiSummary(
        title="리센느",
        extract="리센느는 대한민국의 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
    )
    assert bot.build_wiki_embed(short).description == "리센느는 대한민국의 걸그룹이다."


def test_build_wiki_embed_includes_google_search_link():
    bot = bot_module.MusicBot()
    summary = bot_module.WikiSummary(
        title="리센느",
        extract="리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url=None,
    )

    embed = bot.build_wiki_embed(summary)

    fields = _embed_fields(embed)
    assert list(fields) == ["더 보기"]
    links = fields["더 보기"]
    assert f"[위키백과에서 보기]({summary.wikipedia_url})" in links
    assert (
        "[나무위키에서 보기](https://namu.wiki/w/%EB%A6%AC%EC%84%BC%EB%8A%90)" in links
    )
    assert (
        f"[구글에서 보기]({bot_module.build_google_search_url('리센느')})" in links
    )
    assert "  ·  " in links
    all_text = "\n".join(
        [embed.title, embed.description, embed.footer.text or ""]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert not _contains_emoji(all_text)


def test_build_wiki_embed_with_web_results_field():
    bot = bot_module.MusicBot()
    summary = bot_module.WikiSummary(
        title="리센느",
        extract="리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url=None,
    )

    embed = bot.build_wiki_embed(summary, _web_results_sample())

    fields = _embed_fields(embed)
    assert list(fields) == ["웹 검색 결과", "더 보기"]
    web_value = fields["웹 검색 결과"]
    assert (
        "[리센느 - 위키백과](https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90)"
        in web_value
    )
    # 최대 3개만 보여 준다
    assert "[세 번째 결과](https://example.com/3)" in web_value
    assert "example.com/4" not in web_value
    # 대괄호는 링크 라벨을 깨뜨리지 않게 안전하게 바뀐다
    assert "[리센느 공식 (채널)](https://www.youtube.com/@RESCENE)" in web_value
    assert "(대괄호)" in web_value
    # @ 멘션은 제로폭 공백으로 끊는다
    assert "@everyone" not in web_value
    assert "@\u200b" in web_value
    # 긴 스니펫은 잘린다
    assert "…" in web_value
    assert len(web_value) <= 1024
    all_text = "\n".join(
        [embed.title, embed.description, embed.footer.text or ""]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert not _contains_emoji(all_text)


def test_handle_search_combines_wiki_and_web_results(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(93, FakeVoiceClient()))
    summary = bot_module.WikiSummary(
        title="리센느",
        extract="리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url=None,
    )
    calls = []

    async def fake_wiki_fetch(query, **kwargs):
        calls.append(("wiki", query))
        return summary

    async def fake_web_fetch(query, **kwargs):
        calls.append(("web", query, kwargs.get("limit")))
        return _web_results_sample()[:3]

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_wiki_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)

    asyncio.run(bot.handle_search(ctx, "리센느"))

    assert ("wiki", "리센느") in calls
    assert ("web", "리센느", 3) in calls
    assert ctx.defer_calls == 1
    assert len(ctx.sent) == 1
    embed = ctx.sent[-1][1]["embed"]
    fields = _embed_fields(embed)
    assert embed.title == "리센느"
    assert "웹 검색 결과" in fields
    assert "더 보기" in fields
    assert (
        f"[구글에서 보기]({bot_module.build_google_search_url('리센느')})"
        in fields["더 보기"]
    )
    assert "[세 번째 결과](https://example.com/3)" in fields["웹 검색 결과"]


def test_handle_search_shows_web_results_when_wiki_not_found(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(94, FakeVoiceClient()))
    image_calls = []
    image_url = "https://tse2.mm.bing.net/th?id=rescence"

    async def fake_wiki_fetch(query, **kwargs):
        raise bot_module.WikiError(bot_module.WIKI_NOT_FOUND_MESSAGE, not_found=True)

    async def fake_web_fetch(query, **kwargs):
        return _web_results_sample()[:3]

    async def fake_image_fetch(query, **kwargs):
        image_calls.append(query)
        return image_url

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_wiki_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", fake_image_fetch)

    asyncio.run(bot.handle_search(ctx, "리센느"))

    assert ctx.defer_calls == 1
    assert image_calls == ["리센느"]
    assert len(ctx.sent) == 1
    args, kwargs = ctx.sent[-1]
    assert args == (None,)
    embed = kwargs["embed"]
    assert embed.title == "검색 결과: 리센느"
    assert embed.thumbnail.url == image_url
    # 원시 링크 목록 대신 깔끔한 요약 문단만 보여 준다
    assert embed.description == "리센느는 대한민국의 걸그룹이다."
    assert "example.com" not in embed.description
    assert "위키백과](" not in embed.description
    assert "@everyone" not in embed.description
    fields = _embed_fields(embed)
    assert list(fields) == ["더 보기"]
    links = fields["더 보기"]
    assert (
        "[나무위키에서 검색](https://namu.wiki/Search?q=%EB%A6%AC%EC%84%BC%EB%8A%90)"
        in links
    )
    assert (
        "[구글에서 검색](https://www.google.com/search?q=%EB%A6%AC%EC%84%BC%EB%8A%90&hl=ko)"
        in links
    )
    all_text = "\n".join(
        [embed.title, embed.description, embed.footer.text or ""]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert "찾지 못했어요" not in all_text
    assert not _contains_emoji(all_text)


def test_handle_search_wiki_timeout_reports_error_even_with_web_results(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(95, FakeVoiceClient()))

    async def fake_wiki_fetch(query, **kwargs):
        raise bot_module.WikiError(
            "위키백과 응답이 너무 늦어요. 잠시 후 다시 시도해 주세요."
        )

    async def fake_web_fetch(query, **kwargs):
        return _web_results_sample()[:3]

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_wiki_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web_fetch)

    asyncio.run(bot.handle_search(ctx, "리센느"))

    assert len(ctx.sent) == 1
    args, kwargs = ctx.sent[-1]
    assert "embed" not in kwargs
    assert args[0].startswith("❌")
    assert "너무 늦어요" in args[0]


def test_handle_search_survives_web_search_exception(monkeypatch):
    bot = bot_module.MusicBot()
    ctx = FakeContext(FakeGuild(96, FakeVoiceClient()))
    summary = bot_module.WikiSummary(
        title="리센느",
        extract="리센느(RESCENE)는 대한민국의 5인조 걸그룹이다.",
        wikipedia_url="https://ko.wikipedia.org/wiki/%EB%A6%AC%EC%84%BC%EB%8A%90",
        thumbnail_url=None,
    )

    async def fake_wiki_fetch(query, **kwargs):
        return summary

    async def broken_web_fetch(query, **kwargs):
        raise RuntimeError("web exploded")

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_wiki_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", broken_web_fetch)

    asyncio.run(bot.handle_search(ctx, "리센느"))

    assert len(ctx.sent) == 1
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "리센느"
    fields = _embed_fields(embed)
    assert "웹 검색 결과" not in fields
    assert "더 보기" in fields



# ---------------------------------------------------------------------------
# 8) 봇·폰 상태 (?상태 / ?핑 / ?ping / ?status)
# ---------------------------------------------------------------------------
def _status_bot_with_tmp_file(tmp_path, name: str = "리마인"):
    bot = _make_bot_with_fake_user(name)
    bot.status_file_path = str(tmp_path / ".bot_status.json")
    bot.uptime_history_path = str(tmp_path / ".uptime_history.json")
    return bot


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0, "0초"),
        (45, "45초"),
        (125, "2분 5초"),
        (120, "2분"),
        (83 * 60, "1시간 23분"),
        (3600, "1시간"),
        (2 * 86400 + 3 * 3600 + 15 * 60, "2일 3시간"),
        (2 * 86400, "2일"),
        (-5, "0초"),
        (None, "0초"),
    ],
)
def test_format_uptime_korean(seconds, expected):
    assert bot_module.format_uptime(seconds) == expected


@pytest.mark.parametrize(
    "seconds,expected",
    [
        (0, "1분 미만"),
        (45, "1분 미만"),
        (59, "1분 미만"),
        (60, "1분"),
        (300, "5분"),
        (192, "3분 12초"),
        (4800, "1시간 20분"),
        (3600, "1시간"),
        (86400 + 7200, "1일 2시간"),
        (86400, "1일"),
        (None, "1분 미만"),
    ],
)
def test_format_downtime_korean(seconds, expected):
    assert bot_module.format_downtime(seconds) == expected


def test_format_kst_timestamp_converts_utc_epoch_to_seoul_time():
    # 2026-12-21 15:45:10 UTC == 2026-12-22 00:45:10 KST
    epoch = datetime(2026, 12, 21, 15, 45, 10, tzinfo=timezone.utc).timestamp()
    assert bot_module.format_kst_timestamp(epoch) == "12/22 00:45:10"
    assert bot_module.format_kst_timestamp(None) == ""


@pytest.mark.parametrize(
    "latency,expected",
    [
        (0.1234, "123 ms"),
        (0.1236, "124 ms"),
        (float("nan"), "측정 중"),
        (float("inf"), "측정 중"),
        (-0.1, "측정 중"),
        (None, "측정 중"),
    ],
)
def test_format_ping_handles_nan_and_rounds_milliseconds(latency, expected):
    assert bot_module.format_ping(latency) == expected


def test_parse_meminfo_prefers_memavailable_and_falls_back_to_memfree():
    text = (
        "MemTotal:        6094848 kB\n"
        "MemFree:          512000 kB\n"
        "MemAvailable:    4194304 kB\n"
        "Buffers:          100000 kB\n"
    )
    total_bytes, available_bytes = bot_module.parse_meminfo(text)
    assert total_bytes == 6094848 * 1024
    assert available_bytes == 4194304 * 1024

    free_only = "MemTotal: 6094848 kB\nMemFree: 512000 kB\n"
    total_bytes, available_bytes = bot_module.parse_meminfo(free_only)
    assert total_bytes == 6094848 * 1024
    assert available_bytes == 512000 * 1024

    assert bot_module.parse_meminfo("MemAvailable: 100 kB\n") is None
    assert bot_module.parse_meminfo("") is None
    assert bot_module.parse_meminfo("garbage") is None


def test_read_meminfo_reads_file_and_handles_missing(tmp_path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal: 6291456 kB\nMemAvailable: 4194304 kB\n", encoding="utf-8"
    )
    assert bot_module.read_meminfo(str(meminfo)) == (
        6291456 * 1024,
        4194304 * 1024,
    )
    assert bot_module.read_meminfo(str(tmp_path / "missing")) is None


def test_format_memory_text_and_omission():
    assert bot_module.format_memory_text((6 * bot_module.GIB, 4 * bot_module.GIB)) == (
        "사용 2.0 GB / 전체 6.0 GB (33%)"
    )
    assert bot_module.format_memory_text(None) is None
    assert bot_module.format_memory_text((0, 0)) is None


def test_read_battery_status_parses_capacity_status_and_temp(tmp_path):
    battery_dir = tmp_path / "battery"
    battery_dir.mkdir()
    (battery_dir / "capacity").write_text("78\n", encoding="utf-8")
    (battery_dir / "status").write_text("Charging\n", encoding="utf-8")
    (battery_dir / "temp").write_text("345\n", encoding="utf-8")

    battery = bot_module.read_battery_status(str(battery_dir))
    assert battery == {"capacity": 78, "status": "Charging", "temp_c": 34.5}
    assert bot_module.format_battery_text(battery) == "78% (충전 중) · 34.5°C"


def test_read_battery_status_handles_missing_and_partial_files(tmp_path):
    assert bot_module.read_battery_status(str(tmp_path / "none")) == {}
    assert bot_module.format_battery_text({}) is None
    assert bot_module.format_battery_text(None) is None

    # capacity 파일만 있는 경우 — 온도 없이 표시
    only_capacity = tmp_path / "only_capacity"
    only_capacity.mkdir()
    (only_capacity / "capacity").write_text("55", encoding="utf-8")
    battery = bot_module.read_battery_status(str(only_capacity))
    assert battery == {"capacity": 55}
    assert bot_module.format_battery_text(battery) == "55%"

    # temp 파일만 있고 값이 이상하면 무시
    bad_temp = tmp_path / "bad_temp"
    bad_temp.mkdir()
    (bad_temp / "temp").write_text("N/A", encoding="utf-8")
    (bad_temp / "status").write_text("Discharging", encoding="utf-8")
    battery = bot_module.read_battery_status(str(bad_temp))
    assert battery == {"status": "Discharging"}
    assert bot_module.format_battery_text(battery) is None


def test_parse_termux_battery_json_maps_fields_and_validates():
    raw = json.dumps(
        {
            "percentage": 12,
            "status": "DISCHARGING",
            "temperature": 34.5,
            "plugged": "UNPLUGGED",
        }
    )
    assert bot_module.parse_termux_battery_json(raw) == {
        "capacity": 12,
        "status": "DISCHARGING",
        "temp_c": 34.5,
    }
    # bytes 입력도 받는다
    assert bot_module.parse_termux_battery_json(raw.encode("utf-8"))["capacity"] == 12
    # 온도·잔량 범위 밖, 빈 상태, bool 등은 버린다
    assert bot_module.parse_termux_battery_json(
        json.dumps({"percentage": 101, "temperature": 999, "status": "  "})
    ) == {}
    assert bot_module.parse_termux_battery_json(
        json.dumps({"percentage": -1, "temperature": -51})
    ) == {}
    assert bot_module.parse_termux_battery_json(
        json.dumps({"percentage": True, "temperature": False})
    ) == {}
    assert bot_module.parse_termux_battery_json(
        json.dumps({"percentage": 10.5})
    ) == {}
    # 0·100 경계와 온도 경계는 받는다
    assert bot_module.parse_termux_battery_json(
        json.dumps({"percentage": 100, "temperature": 150})
    ) == {"capacity": 100, "temp_c": 150.0}
    assert bot_module.parse_termux_battery_json(
        json.dumps({"percentage": 0, "temperature": -50})
    ) == {"capacity": 0, "temp_c": -50.0}
    # 깨진 JSON·빈 문자열·JSON 배열은 빈 dict
    assert bot_module.parse_termux_battery_json("{broken") == {}
    assert bot_module.parse_termux_battery_json("[1, 2]") == {}
    assert bot_module.parse_termux_battery_json("") == {}
    assert bot_module.parse_termux_battery_json(None) == {}


def test_read_battery_status_falls_back_to_termux_cli(tmp_path, monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return types.SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "percentage": 14,
                    "status": "DISCHARGING",
                    "temperature": 31.2,
                    "plugged": "UNPLUGGED",
                }
            ),
        )

    monkeypatch.setattr(
        bot_module.shutil, "which", lambda name: "/bin/termux-battery-status" if name == "termux-battery-status" else None
    )
    monkeypatch.setattr(bot_module.subprocess, "run", fake_run)

    battery = bot_module.read_battery_status(str(tmp_path / "missing"))

    assert battery == {"capacity": 14, "status": "DISCHARGING", "temp_c": 31.2}
    assert bot_module.format_battery_text(battery) == "14% (사용 중) · 31.2°C"
    assert len(calls) == 1
    command, kwargs = calls[0]
    assert command == ["/bin/termux-battery-status"]
    assert 0 < kwargs["timeout"] <= 5
    assert kwargs["capture_output"] is True


def test_read_battery_status_skips_termux_cli_when_sysfs_capacity_present(tmp_path, monkeypatch):
    battery_dir = tmp_path / "battery"
    battery_dir.mkdir()
    (battery_dir / "capacity").write_text("78\n", encoding="utf-8")

    called = []
    monkeypatch.setattr(
        bot_module,
        "read_termux_battery_status",
        lambda *a, **k: called.append(1) or {"capacity": 1},
    )

    assert bot_module.read_battery_status(str(battery_dir)) == {"capacity": 78}
    assert called == []


def test_read_battery_status_merges_fallback_only_for_missing_fields(tmp_path, monkeypatch):
    battery_dir = tmp_path / "battery"
    battery_dir.mkdir()
    (battery_dir / "status").write_text("Discharging", encoding="utf-8")
    (battery_dir / "temp").write_text("300\n", encoding="utf-8")

    monkeypatch.setattr(
        bot_module,
        "read_termux_battery_status",
        lambda *a, **k: {"capacity": 11, "status": "CHARGING", "temp_c": 99.0},
    )

    battery = bot_module.read_battery_status(str(battery_dir))

    # capacity 가 없어서 폴백을 불렀지만, sysfs 에서 읽은 status·temp_c 는 그대로 둔다
    assert battery == {"capacity": 11, "status": "Discharging", "temp_c": 30.0}


def test_read_termux_battery_status_handles_missing_binary_timeout_and_failure(monkeypatch):
    monkeypatch.setattr(bot_module.shutil, "which", lambda name: None)
    assert bot_module.read_termux_battery_status() == {}

    monkeypatch.setattr(bot_module.shutil, "which", lambda name: "/bin/termux-battery-status")

    def raise_timeout(command, **kwargs):
        raise bot_module.subprocess.TimeoutExpired(command, kwargs.get("timeout"))

    monkeypatch.setattr(bot_module.subprocess, "run", raise_timeout)
    assert bot_module.read_termux_battery_status(timeout=0.1) == {}

    monkeypatch.setattr(
        bot_module.subprocess,
        "run",
        lambda command, **kwargs: types.SimpleNamespace(returncode=1, stdout=""),
    )
    assert bot_module.read_termux_battery_status() == {}

    def raise_oserror(command, **kwargs):
        raise OSError("no exec")

    monkeypatch.setattr(bot_module.subprocess, "run", raise_oserror)
    assert bot_module.read_termux_battery_status() == {}


def test_is_battery_charging_variants():
    assert bot_module.is_battery_charging({"status": "Charging"}) is True
    assert bot_module.is_battery_charging({"status": "CHARGING"}) is True
    assert bot_module.is_battery_charging({"status": "FULL"}) is True
    assert bot_module.is_battery_charging({"status": "DISCHARGING"}) is False
    assert bot_module.is_battery_charging({"status": "NOT_CHARGING"}) is False
    assert bot_module.is_battery_charging({"status": "UNKNOWN"}) is False
    assert bot_module.is_battery_charging({"plugged": "PLUGGED_AC"}) is True
    assert bot_module.is_battery_charging({"plugged": "PLUGGED_USB"}) is True
    assert bot_module.is_battery_charging({"plugged": "PLUGGED_WIRELESS"}) is True
    assert bot_module.is_battery_charging({"plugged": "UNPLUGGED"}) is False
    assert bot_module.is_battery_charging({}) is False
    assert bot_module.is_battery_charging(None) is False


def test_should_send_low_battery_alert_threshold_and_hysteresis():
    assert bot_module.LOW_BATTERY_THRESHOLD_PERCENT == 15
    assert bot_module.LOW_BATTERY_RESET_PERCENT == 20
    low = {"capacity": 14, "status": "DISCHARGING"}
    assert bot_module.should_send_low_battery_alert(low) is True
    assert bot_module.should_send_low_battery_alert(low, already_alerted=True) is False
    assert bot_module.should_send_low_battery_alert({"capacity": 0, "status": "DISCHARGING"}) is True
    # 15% 는 '15% 아래'가 아니라서 보내지 않는다
    assert bot_module.should_send_low_battery_alert({"capacity": 15, "status": "DISCHARGING"}) is False
    # 충전 중이거나 완충이면 보내지 않는다
    assert bot_module.should_send_low_battery_alert({"capacity": 10, "status": "CHARGING"}) is False
    assert bot_module.should_send_low_battery_alert({"capacity": 10, "status": "FULL"}) is False
    assert bot_module.should_send_low_battery_alert({"capacity": 10, "plugged": "PLUGGED_AC"}) is False
    # 잔량을 못 읽으면 보내지 않는다
    assert bot_module.should_send_low_battery_alert({}) is False
    assert bot_module.should_send_low_battery_alert(None) is False


def test_should_reset_low_battery_alert():
    assert bot_module.should_reset_low_battery_alert({"capacity": 20, "status": "DISCHARGING"}) is True
    assert bot_module.should_reset_low_battery_alert({"capacity": 19, "status": "DISCHARGING"}) is False
    assert bot_module.should_reset_low_battery_alert({"capacity": 30, "status": "CHARGING"}) is True
    assert bot_module.should_reset_low_battery_alert({"capacity": 10, "status": "CHARGING"}) is True
    assert bot_module.should_reset_low_battery_alert({"capacity": 10, "plugged": "PLUGGED_USB"}) is True
    assert bot_module.should_reset_low_battery_alert({}) is False
    assert bot_module.should_reset_low_battery_alert(None) is False


def test_build_low_battery_embed_contains_capacity_temp_and_guide():
    embed = bot_module.build_low_battery_embed(
        {"capacity": 12, "status": "DISCHARGING", "temp_c": 34.5}
    )
    assert "배터리가 부족해요" in embed.title
    assert "12%" in embed.description
    assert embed.color.value == bot_module.LOW_BATTERY_ALERT_COLOR
    fields = _embed_fields(embed)
    assert fields["현재 잔량"] == "12%"
    assert fields["온도"] == "34.5°C"
    assert fields["상태"] == "사용 중"
    assert "15%" in fields["안내"] and "20%" in fields["안내"]

    # 온도·상태가 없어도 동작한다
    minimal = bot_module.build_low_battery_embed({"capacity": 9})
    minimal_fields = _embed_fields(minimal)
    assert minimal_fields["현재 잔량"] == "9%"
    assert "온도" not in minimal_fields
    assert "상태" not in minimal_fields


def test_status_record_preserves_low_battery_alerted_across_writes(tmp_path):
    status_path = str(tmp_path / ".bot_status.json")
    assert bot_module.save_low_battery_alerted(True, status_path)
    record = bot_module.read_status_record(status_path)
    assert record == {"low_battery_alerted": True}
    assert bot_module.extract_low_battery_alerted(record) is True

    # 생존 하트비트가 덮어써도 알림 상태는 유지된다
    assert bot_module.write_status_record(
        status_path, last_alive_at=1500.0, startup_channel_id=4242
    )
    record = bot_module.read_status_record(status_path)
    assert record["low_battery_alerted"] is True
    assert record["last_alive_at"] == 1500.0
    assert record["startup_channel_id"] == 4242

    assert bot_module.save_low_battery_alerted(False, status_path)
    assert "low_battery_alerted" not in bot_module.read_status_record(status_path)
    assert bot_module.extract_low_battery_alerted({"low_battery_alerted": "true"}) is False
    assert bot_module.extract_low_battery_alerted({}) is False
    assert bot_module.extract_low_battery_alerted(None) is False


def test_format_disk_text_and_missing_usage():
    usage = types.SimpleNamespace(
        total=110 * bot_module.GIB, free=int(42.3 * bot_module.GIB)
    )
    assert bot_module.format_disk_text(usage) == "여유 42.3 GB / 전체 110.0 GB"
    assert bot_module.format_disk_text(None) is None
    assert bot_module.read_disk_usage("/path/that/does/not/exist/for/status") is None


def test_format_voice_text_counts_connected_and_playing():
    playing = FakeVoiceClient()
    playing.playing = True
    paused = FakeVoiceClient()
    paused.paused = True
    disconnected = FakeVoiceClient()
    disconnected.connected = False
    disconnected.playing = True

    text = bot_module.format_voice_text([playing, paused, disconnected], 3)
    assert text == "2개 채널 연결 중 (2개 재생 중) · 3개 서버"
    assert bot_module.format_voice_text([], 0) == "0개 채널 연결 중 (0개 재생 중) · 0개 서버"


def test_status_record_read_write_roundtrip_and_corruption(tmp_path):
    status_path = tmp_path / ".bot_status.json"
    assert bot_module.read_status_record(str(status_path)) == {}

    assert bot_module.write_status_record(str(status_path), last_alive_at=1000.5)
    assert bot_module.read_status_record(str(status_path)) == {"last_alive_at": 1000.5}
    assert not (tmp_path / ".bot_status.json.tmp").exists()

    assert bot_module.write_status_record(
        str(status_path), last_alive_at=1200.0, stopped_at=1200.0
    )
    assert bot_module.read_status_record(str(status_path)) == {
        "last_alive_at": 1200.0,
        "stopped_at": 1200.0,
    }

    status_path.write_text("{broken json", encoding="utf-8")
    assert bot_module.read_status_record(str(status_path)) == {}
    status_path.write_text("[1, 2, 3]", encoding="utf-8")
    assert bot_module.read_status_record(str(status_path)) == {}


def test_extract_last_offline_at_prefers_newer_stopped_at():
    assert bot_module.extract_last_offline_at({}) is None
    assert bot_module.extract_last_offline_at({"last_alive_at": 1000}) == 1000.0
    assert (
        bot_module.extract_last_offline_at(
            {"last_alive_at": 1000, "stopped_at": 1000}
        )
        == 1000.0
    )
    assert (
        bot_module.extract_last_offline_at(
            {"last_alive_at": 900, "stopped_at": 1000}
        )
        == 1000.0
    )
    # stopped_at 이 오래된 값이면 마지막 생존 시각 사용
    assert (
        bot_module.extract_last_offline_at(
            {"last_alive_at": 1000, "stopped_at": 900}
        )
        == 1000.0
    )
    assert (
        bot_module.extract_last_offline_at(
            {"last_alive_at": "bad", "stopped_at": float("nan")}
        )
        is None
    )


def test_record_startup_status_first_run_records_without_previous(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)
    bot.record_startup_status(now=1000.0)

    assert bot.last_offline_at is None
    assert bot.last_downtime_seconds is None
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["last_alive_at"] == 1000.0
    assert record["first_started_at"] == bot_module.DEFAULT_BOT_FIRST_STARTED_AT
    assert bot.first_started_at == bot_module.DEFAULT_BOT_FIRST_STARTED_AT
    assert record["accumulated_uptime_seconds"] >= 0.0
    assert "stopped_at" not in record


def test_record_startup_status_uses_last_alive_at_after_crash(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)
    Path(bot.status_file_path).write_text(
        json.dumps({"last_alive_at": 1000.0}), encoding="utf-8"
    )

    bot.record_startup_status(now=1600.0)

    assert bot.last_offline_at == 1000.0
    assert bot.last_downtime_seconds == 600.0
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["last_alive_at"] == 1600.0
    assert record["first_started_at"] == bot_module.DEFAULT_BOT_FIRST_STARTED_AT
    assert "stopped_at" not in record


def test_record_startup_status_uses_clean_stopped_at(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)
    Path(bot.status_file_path).write_text(
        json.dumps({"last_alive_at": 1195.0, "stopped_at": 1200.0}),
        encoding="utf-8",
    )

    bot.record_startup_status(now=1392.0)  # 3분 12초 뒤 재시작

    assert bot.last_offline_at == 1200.0
    assert bot.last_downtime_seconds == 192.0
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["last_alive_at"] == 1392.0
    assert record["first_started_at"] == bot_module.DEFAULT_BOT_FIRST_STARTED_AT


def test_record_startup_status_ignores_future_or_corrupt_record(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)
    Path(bot.status_file_path).write_text(
        json.dumps({"last_alive_at": 5000.0}), encoding="utf-8"
    )
    bot.record_startup_status(now=1000.0)
    assert bot.last_offline_at is None
    assert bot.last_downtime_seconds is None
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["last_alive_at"] == 1000.0
    assert record["first_started_at"] == bot_module.DEFAULT_BOT_FIRST_STARTED_AT

    Path(bot.status_file_path).write_text("not json", encoding="utf-8")
    bot.record_startup_status(now=2000.0)
    assert bot.last_offline_at is None
    assert bot.last_downtime_seconds is None


def test_close_writes_clean_shutdown_timestamp(tmp_path, monkeypatch):
    bot = _status_bot_with_tmp_file(tmp_path)
    bot.record_startup_status(now=1000.0)
    monkeypatch.setattr(bot_module.time, "time", lambda: 2000.0)

    asyncio.run(bot.close())

    record = bot_module.read_status_record(bot.status_file_path)
    assert record["last_alive_at"] == 2000.0
    assert record["stopped_at"] == 2000.0
    assert record["first_started_at"] == bot_module.DEFAULT_BOT_FIRST_STARTED_AT
    assert record["accumulated_uptime_seconds"] >= 0.0


def test_close_without_startup_does_not_create_status_file(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)

    asyncio.run(bot.close())

    assert not Path(bot.status_file_path).exists()


def test_status_heartbeat_loop_updates_last_alive_at(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "STATUS_HEARTBEAT_SECONDS", 0.01)
    bot = _status_bot_with_tmp_file(tmp_path)
    bot.record_startup_status(now=1000.0)

    async def run_briefly():
        task = asyncio.create_task(bot._status_heartbeat_loop())
        await asyncio.sleep(0.06)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_briefly())

    record = bot_module.read_status_record(bot.status_file_path)
    assert record["last_alive_at"] > 1000.0
    assert "stopped_at" not in record


def test_start_status_heartbeat_tracks_task_and_close_cancels_it(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "STATUS_HEARTBEAT_SECONDS", 60.0)
    bot = _status_bot_with_tmp_file(tmp_path)
    bot.record_startup_status(now=1000.0)

    async def scenario():
        bot.start_status_heartbeat()
        task = bot._status_heartbeat_task
        assert task is not None
        assert task in bot._background_tasks
        bot.start_status_heartbeat()
        assert bot._status_heartbeat_task is task
        await bot.close()
        await asyncio.sleep(0)
        return task

    task = asyncio.run(scenario())
    assert task.cancelled()
    record = bot_module.read_status_record(bot.status_file_path)
    assert "stopped_at" in record


def test_default_first_started_at_is_2026_12_21_kst_midnight(tmp_path):
    expected = datetime(
        2026, 12, 21, 0, 0, 0, tzinfo=timezone(timedelta(hours=9))
    ).timestamp()
    assert bot_module.DEFAULT_BOT_FIRST_STARTED_AT == expected
    bot = _status_bot_with_tmp_file(tmp_path)
    bot.record_startup_status(now=expected + 5 * 86400 + 3600)
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["first_started_at"] == expected
    assert bot.first_started_at == expected


def test_accumulated_uptime_persists_across_restarts_without_double_counting(
    tmp_path, monkeypatch
):
    first_started = datetime(
        2026, 12, 21, 0, 0, 0, tzinfo=timezone(timedelta(hours=9))
    ).timestamp()
    status_path = tmp_path / ".bot_status.json"
    status_path.write_text(
        json.dumps(
            {
                "last_alive_at": 1000.0,
                "stopped_at": 1000.0,
                "first_started_at": first_started,
                "accumulated_uptime_seconds": 5000.0,
                "low_battery_alerted": True,
                "startup_channel_id": 4242,
            }
        ),
        encoding="utf-8",
    )
    bot = _make_bot_with_fake_user("리마인")
    bot.status_file_path = str(status_path)
    bot.uptime_history_path = str(tmp_path / ".uptime_history.json")
    bot.record_startup_status(now=1100.0)
    assert bot.first_started_at == first_started
    assert bot.prior_uptime_seconds == 5000.0

    # 이번 세션 1시간 경과 시점의 하트비트: 이전 누적 + 이번 세션 (한 번만 더해진다)
    monkeypatch.setattr(bot_module.time, "monotonic", lambda: bot.started_at + 3600.0)
    assert bot.write_alive_heartbeat(now=1200.0) is True
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["accumulated_uptime_seconds"] == pytest.approx(5000.0 + 3600.0)
    assert record["first_started_at"] == first_started
    assert record["low_battery_alerted"] is True
    assert record["startup_channel_id"] == 4242
    assert record["last_alive_at"] == 1200.0

    # 하트비트를 또 찍어도 세션 시간이 두 번 더해지지 않는다
    monkeypatch.setattr(bot_module.time, "monotonic", lambda: bot.started_at + 3660.0)
    assert bot.write_alive_heartbeat(now=1260.0) is True
    assert bot_module.read_status_record(bot.status_file_path)[
        "accumulated_uptime_seconds"
    ] == pytest.approx(5000.0 + 3660.0)

    # 정상 종료도 이전 누적 + 이번 세션으로 기록한다
    monkeypatch.setattr(bot_module.time, "monotonic", lambda: bot.started_at + 3720.0)
    assert bot.mark_clean_shutdown(now=1300.0) is True
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["accumulated_uptime_seconds"] == pytest.approx(5000.0 + 3720.0)
    assert record["stopped_at"] == 1300.0
    assert record["first_started_at"] == first_started

    # 재시작한 새 봇은 저장된 기준일·누적 가동시간을 이어받아 세션 시간을 더한다
    restarted = _make_bot_with_fake_user("리마인")
    restarted.status_file_path = str(status_path)
    restarted.uptime_history_path = str(tmp_path / ".uptime_history.json")
    restarted.record_startup_status(now=1600.0)
    assert restarted.first_started_at == first_started
    assert restarted.prior_uptime_seconds == pytest.approx(5000.0 + 3720.0)
    monkeypatch.setattr(
        bot_module.time, "monotonic", lambda: restarted.started_at + 60.0
    )
    assert restarted.current_session_uptime_seconds() == pytest.approx(60.0)
    assert restarted.current_cumulative_uptime_seconds() == pytest.approx(
        5000.0 + 3720.0 + 60.0
    )


def test_close_also_checkpoints_accumulated_uptime(tmp_path, monkeypatch):
    first_started = datetime(
        2026, 12, 21, 0, 0, 0, tzinfo=timezone(timedelta(hours=9))
    ).timestamp()
    status_path = tmp_path / ".bot_status.json"
    status_path.write_text(
        json.dumps(
            {
                "last_alive_at": 1000.0,
                "first_started_at": first_started,
                "accumulated_uptime_seconds": 700.0,
            }
        ),
        encoding="utf-8",
    )
    bot = _make_bot_with_fake_user("리마인")
    bot.status_file_path = str(status_path)
    bot.uptime_history_path = str(tmp_path / ".uptime_history.json")
    bot.record_startup_status(now=1100.0)
    monkeypatch.setattr(bot_module.time, "monotonic", lambda: bot.started_at + 600.0)
    monkeypatch.setattr(bot_module.time, "time", lambda: 1700.0)

    asyncio.run(bot.close())

    record = bot_module.read_status_record(bot.status_file_path)
    # 큰 monotonic 값의 뺄셈은 부동소수점 오차가 날 수 있어 approx 로 비교한다
    assert record["accumulated_uptime_seconds"] == pytest.approx(700.0 + 600.0)
    assert record["first_started_at"] == first_started
    assert record["stopped_at"] == 1700.0


def test_record_startup_status_ignores_invalid_first_started_and_accumulated(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)
    Path(bot.status_file_path).write_text(
        json.dumps(
            {
                "last_alive_at": 1000.0,
                "first_started_at": -5,
                "accumulated_uptime_seconds": "oops",
            }
        ),
        encoding="utf-8",
    )
    bot.record_startup_status(now=1600.0)
    assert bot.first_started_at == bot_module.DEFAULT_BOT_FIRST_STARTED_AT
    assert bot.prior_uptime_seconds == 0.0
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["first_started_at"] == bot_module.DEFAULT_BOT_FIRST_STARTED_AT
    assert record["accumulated_uptime_seconds"] == pytest.approx(0.0, abs=1e-3)


def test_status_helpers_preserve_first_started_at_and_accumulated_uptime(tmp_path):
    status_path = str(tmp_path / ".bot_status.json")
    first_started = datetime(
        2026, 12, 21, 0, 0, 0, tzinfo=timezone(timedelta(hours=9))
    ).timestamp()
    assert bot_module.write_status_record(
        status_path,
        last_alive_at=1500.0,
        first_started_at=first_started,
        accumulated_uptime_seconds=123.5,
    )
    assert bot_module.save_low_battery_alerted(True, status_path)
    assert bot_module.save_startup_channel_id(4242, status_path)
    # 하트비트가 인자를 안 넘겨도 기존 누적값을 보존한다
    assert bot_module.write_status_record(status_path, last_alive_at=1560.0)
    record = bot_module.read_status_record(status_path)
    assert record["first_started_at"] == first_started
    assert record["accumulated_uptime_seconds"] == 123.5
    assert record["startup_channel_id"] == 4242
    assert record["low_battery_alerted"] is True
    assert record["last_alive_at"] == 1560.0
    assert bot_module.extract_first_started_at(record) == first_started
    assert bot_module.extract_accumulated_uptime_seconds(record) == 123.5
    assert bot_module.extract_first_started_at({}) is None
    assert bot_module.extract_accumulated_uptime_seconds({}) == 0.0
    assert bot_module.extract_accumulated_uptime_seconds({"accumulated_uptime_seconds": -1}) == 0.0
    assert bot_module.extract_accumulated_uptime_seconds({"accumulated_uptime_seconds": True}) == 0.0


class _AlertChannel:
    def __init__(self, channel_id, *, allowed=True, error=None):
        self.id = channel_id
        self.allowed = allowed
        self.error = error
        self.sent = []

    def permissions_for(self, member):
        return types.SimpleNamespace(send_messages=self.allowed)

    async def send(self, content=None, **kwargs):
        if self.error is not None:
            raise self.error
        self.sent.append({"content": content, **kwargs})
        return FakeMessage(message_id=7000 + len(self.sent))


class _AlertGuild:
    def __init__(self, guild_id, *, system_channel=None, text_channels=(), me=object()):
        self.id = guild_id
        self.me = me
        self.system_channel = system_channel
        self.text_channels = list(text_channels)


def _alert_bot_with_guilds(tmp_path, *guilds):
    bot = _status_bot_with_tmp_file(tmp_path)
    bot._connection._guilds = {guild.id: guild for guild in guilds}
    return bot


def test_choose_guild_alert_channel_prefers_sendable_system_channel():
    sys_ok = _AlertChannel(1)
    fallback = _AlertChannel(2)
    guild = _AlertGuild(10, system_channel=sys_ok, text_channels=[fallback])
    assert bot_module.choose_guild_alert_channel(guild) is sys_ok

    sys_denied = _AlertChannel(1, allowed=False)
    denied = _AlertChannel(3, allowed=False)
    guild2 = _AlertGuild(11, system_channel=sys_denied, text_channels=[denied, fallback])
    assert bot_module.choose_guild_alert_channel(guild2) is fallback

    guild3 = _AlertGuild(12, system_channel=sys_denied, text_channels=[denied])
    assert bot_module.choose_guild_alert_channel(guild3) is None

    guild4 = _AlertGuild(13, system_channel=None, text_channels=[], me=None)
    assert bot_module.choose_guild_alert_channel(guild4) is None
    assert bot_module.choose_guild_alert_channel(None) is None

    class BrokenChannel:
        id = 4

        def permissions_for(self, member):
            raise RuntimeError("boom")

    guild5 = _AlertGuild(14, system_channel=None, text_channels=[BrokenChannel(), fallback])
    assert bot_module.choose_guild_alert_channel(guild5) is fallback


def test_check_low_battery_alert_sends_once_per_guild_and_uses_hysteresis(
    tmp_path, monkeypatch
):
    sys_ch = _AlertChannel(101)
    other_fallback = _AlertChannel(201)
    other_denied = _AlertChannel(200, allowed=False)
    guild_a = _AlertGuild(1, system_channel=sys_ch, text_channels=[])
    guild_b = _AlertGuild(
        2,
        system_channel=_AlertChannel(199, allowed=False),
        text_channels=[other_denied, other_fallback],
    )
    bot = _alert_bot_with_guilds(tmp_path, guild_a, guild_b)
    bot.record_startup_status(now=1000.0)

    state = {"battery": {"capacity": 12, "status": "DISCHARGING", "temp_c": 33.0}}
    monkeypatch.setattr(
        bot_module, "read_battery_status", lambda *a, **k: dict(state["battery"])
    )

    assert asyncio.run(bot.check_low_battery_alert()) is True
    assert len(sys_ch.sent) == 1 and len(other_fallback.sent) == 1
    assert other_denied.sent == []
    assert len(bot.collect_low_battery_alert_channels()) == 2
    sent_embed = sys_ch.sent[0]["embed"]
    assert _embed_fields(sent_embed)["현재 잔량"] == "12%"
    assert "배터리가 부족해요" in sent_embed.title
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(bot.status_file_path)
        )
        is True
    )

    # 같은 방전 구간에서는 다시 안 보낸다
    assert asyncio.run(bot.check_low_battery_alert()) is False
    assert len(sys_ch.sent) == 1 and len(other_fallback.sent) == 1

    # 19% 로 조금 올라도 아직 상태 유지(20% 미만)
    state["battery"] = {"capacity": 19, "status": "DISCHARGING"}
    assert asyncio.run(bot.check_low_battery_alert()) is False
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(bot.status_file_path)
        )
        is True
    )

    # 20% 로 회복하면 알림 상태를 풀어 둔다
    state["battery"] = {"capacity": 20, "status": "DISCHARGING"}
    assert asyncio.run(bot.check_low_battery_alert()) is False
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(bot.status_file_path)
        )
        is False
    )

    # 다시 14% 로 떨어지면 다시 한 번 보낸다
    state["battery"] = {"capacity": 14, "status": "DISCHARGING"}
    assert asyncio.run(bot.check_low_battery_alert()) is True
    assert len(sys_ch.sent) == 2 and len(other_fallback.sent) == 2


def test_check_low_battery_alert_ignores_charging_unknown_and_no_guilds(
    tmp_path, monkeypatch
):
    channel = _AlertChannel(301)
    bot = _alert_bot_with_guilds(tmp_path, _AlertGuild(3, system_channel=channel))
    bot.record_startup_status(now=1000.0)
    state = {"battery": {"capacity": 10, "status": "CHARGING"}}
    monkeypatch.setattr(
        bot_module, "read_battery_status", lambda *a, **k: dict(state["battery"])
    )

    assert asyncio.run(bot.check_low_battery_alert()) is False
    assert channel.sent == []
    state["battery"] = {}
    assert asyncio.run(bot.check_low_battery_alert()) is False
    assert channel.sent == []

    # 충전 중이었으면 알림 상태가 초기화되어 있어야 한다
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(bot.status_file_path)
        )
        is False
    )

    # 길드가 없으면 보내지 않고, 알림 상태도 세우지 않는다
    empty_dir = tmp_path / "lonely"
    empty_dir.mkdir()
    lonely = _alert_bot_with_guilds(empty_dir)
    lonely.record_startup_status(now=1000.0)
    state["battery"] = {"capacity": 10, "status": "DISCHARGING"}
    assert asyncio.run(lonely.check_low_battery_alert()) is False
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(lonely.status_file_path)
        )
        is False
    )
    # 서버에 다시 들어가면 그때 한 번 보낸다
    late_channel = _AlertChannel(302)
    lonely._connection._guilds = {4: _AlertGuild(4, system_channel=late_channel)}
    assert asyncio.run(lonely.check_low_battery_alert()) is True
    assert len(late_channel.sent) == 1


def test_check_low_battery_alert_continues_when_one_guild_is_forbidden(
    tmp_path, monkeypatch
):
    forbidden = discord.Forbidden(
        types.SimpleNamespace(status=403, reason="Forbidden"), "missing perms"
    )
    bad = _AlertChannel(401, error=forbidden)
    good = _AlertChannel(402)
    bot = _alert_bot_with_guilds(
        tmp_path,
        _AlertGuild(4, system_channel=bad),
        _AlertGuild(5, system_channel=good),
    )
    bot.record_startup_status(now=1000.0)
    monkeypatch.setattr(
        bot_module,
        "read_battery_status",
        lambda *a, **k: {"capacity": 8, "status": "DISCHARGING"},
    )

    assert asyncio.run(bot.check_low_battery_alert()) is True
    assert len(good.sent) == 1
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(bot.status_file_path)
        )
        is True
    )
    # 모두 실패하면 알림 상태를 세우지 않아 다음 주기에 다시 시도한다
    only_bad = _alert_bot_with_guilds(tmp_path / "bad", _AlertGuild(6, system_channel=_AlertChannel(403, error=forbidden)))
    (tmp_path / "bad").mkdir()
    only_bad.record_startup_status(now=1000.0)
    assert asyncio.run(only_bad.check_low_battery_alert()) is False
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(only_bad.status_file_path)
        )
        is False
    )


def test_check_low_battery_alert_survives_restart_in_same_discharge(tmp_path, monkeypatch):
    channel = _AlertChannel(501)
    bot = _alert_bot_with_guilds(tmp_path, _AlertGuild(7, system_channel=channel))
    Path(bot.status_file_path).write_text(
        json.dumps({"last_alive_at": 1000.0, "low_battery_alerted": True}),
        encoding="utf-8",
    )
    bot.record_startup_status(now=1060.0)  # 봇 재시작
    monkeypatch.setattr(
        bot_module,
        "read_battery_status",
        lambda *a, **k: {"capacity": 9, "status": "DISCHARGING"},
    )

    assert asyncio.run(bot.check_low_battery_alert()) is False
    assert channel.sent == []
    assert (
        bot_module.extract_low_battery_alerted(
            bot_module.read_status_record(bot.status_file_path)
        )
        is True
    )
    assert bot_module.read_status_record(bot.status_file_path)["last_alive_at"] == 1060.0


def test_status_heartbeat_loop_checks_low_battery_periodically_and_survives_errors(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "STATUS_HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(bot_module, "LOW_BATTERY_CHECK_INTERVAL_SECONDS", 0.02)
    bot = _status_bot_with_tmp_file(tmp_path)
    bot.record_startup_status(now=1000.0)
    calls = []

    async def fake_check():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return False

    bot.check_low_battery_alert = fake_check

    async def run_briefly():
        task = asyncio.create_task(bot._status_heartbeat_loop())
        await asyncio.sleep(0.09)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_briefly())

    # 한 번 예외가 나도 루프가 죽지 않고 다음 주기에도 확인한다
    assert len(calls) >= 2
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["last_alive_at"] > 1000.0


def _set_status_fake_metrics(monkeypatch, *, battery=None, memory=None, disk=None):
    monkeypatch.setattr(bot_module, "read_meminfo", lambda *a, **k: memory)
    monkeypatch.setattr(bot_module, "read_disk_usage", lambda *a, **k: disk)
    monkeypatch.setattr(
        bot_module, "read_battery_status", lambda *a, **k: battery if battery is not None else {}
    )


def test_build_status_embed_includes_all_metrics_without_emoji(tmp_path, monkeypatch):
    bot = _status_bot_with_tmp_file(tmp_path, name="리마인")
    bot.record_startup_status(now=1000.0)
    bot.ws = types.SimpleNamespace(latency=0.1234)
    bot._connection._guilds = {1: object(), 2: object(), 3: object()}
    playing_vc = FakeVoiceClient()
    playing_vc.playing = True
    idle_vc = FakeVoiceClient()
    bot._connection._voice_clients = {10: playing_vc, 20: idle_vc}
    monkeypatch.setattr(
        bot_module.time, "monotonic", lambda: bot.started_at + 83 * 60 + 5
    )
    _set_status_fake_metrics(
        monkeypatch,
        memory=(6 * bot_module.GIB, 4 * bot_module.GIB),
        disk=types.SimpleNamespace(
            total=110 * bot_module.GIB, free=int(42.3 * bot_module.GIB)
        ),
        battery={"capacity": 78, "status": "Charging", "temp_c": 34.5},
    )

    embed = bot.build_status_embed()

    assert embed.title == "리마인 상태"
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    fields = _embed_fields(embed)
    assert fields["디스코드 핑"] == "123 ms"
    assert fields["켜진 시간"] == "1시간 23분"
    assert fields["이전 꺼짐"] == "기록 없음 (첫 실행)"
    assert fields["음성 연결"] == "2개 채널 연결 중 (1개 재생 중) · 3개 서버"
    assert fields["메모리 (RAM)"] == "사용 2.0 GB / 전체 6.0 GB (33%)"
    assert fields["저장공간"] == "여유 42.3 GB / 전체 110.0 GB"
    assert fields["배터리"] == "78% (충전 중) · 34.5°C"
    assert fields["환경"] == (
        f"Python {platform.python_version()} · discord.py {discord.__version__}"
    )
    all_text = "\n".join(
        [embed.title or ""]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert not _contains_emoji(all_text)


def test_build_status_embed_shows_last_offline_time_and_downtime(tmp_path, monkeypatch):
    bot = _status_bot_with_tmp_file(tmp_path)
    stopped_epoch = datetime(2026, 12, 21, 15, 45, 10, tzinfo=timezone.utc).timestamp()
    Path(bot.status_file_path).write_text(
        json.dumps({"last_alive_at": stopped_epoch, "stopped_at": stopped_epoch}),
        encoding="utf-8",
    )
    bot.record_startup_status(now=stopped_epoch + 192.0)
    assert bot.last_offline_at == stopped_epoch
    assert bot.last_downtime_seconds == 192.0
    _set_status_fake_metrics(monkeypatch)

    embed = bot.build_status_embed()

    fields = _embed_fields(embed)
    assert fields["이전 꺼짐"] == "12/22 00:45:10 (3분 12초 동안 꺼짐)"


def test_build_status_embed_omits_unavailable_metrics_and_handles_unready_state(
    tmp_path, monkeypatch
):
    bot = bot_module.MusicBot()
    bot.status_file_path = str(tmp_path / ".bot_status.json")
    _set_status_fake_metrics(monkeypatch)
    # 로그인 전: ws 없음(핑 NaN), 서버·음성 없음
    assert bot.ws is None

    embed = bot.build_status_embed()

    assert embed.title == "리마인 봇 상태"
    fields = _embed_fields(embed)
    assert fields["디스코드 핑"] == "측정 중"
    assert fields["음성 연결"] == "0개 채널 연결 중 (0개 재생 중) · 0개 서버"
    assert fields["이전 꺼짐"] == "기록 없음 (첫 실행)"
    assert "메모리 (RAM)" not in fields
    assert "저장공간" not in fields
    assert "배터리" not in fields
    assert "환경" in fields


def test_status_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("상태")

    assert command is not None
    assert command.name == "상태"
    assert set(command.aliases) == {"핑", "ping", "status"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    params = list(command.app_command.parameters)
    assert [param.name for param in params] == ["option"]
    assert params[0].required is False

    called = []

    async def fake_handle_status(context, option=""):
        called.append((context, option))

    monkeypatch.setattr(registered_bot, "handle_status", fake_handle_status)

    for content in ["?상태", "?핑", "?ping", "?status"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "상태"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1][0] is ctx
        assert called[-1][1] == ""
    assert len(called) == 4

    # `?상태 허용 ...` · `?상태 해제 ...` · `?상태 금지 ...` 는 option 으로 전달된다
    for content, expected_option in [
        ("?상태 허용 <@123456789012345678>", "허용 <@123456789012345678>"),
        ("?상태 허용 보기", "허용 보기"),
        ("?상태 해제 <@123>", "해제 <@123>"),
        ("?상태 금지 <@123>", "금지 <@123>"),
    ]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "상태"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1][1] == expected_option


def test_handle_status_sends_embed(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=1)
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())
    _set_status_fake_metrics(monkeypatch)
    sent_embeds = []
    original_build = bot.build_status_embed

    def spy_build():
        embed = original_build()
        sent_embeds.append(embed)
        return embed

    monkeypatch.setattr(bot, "build_status_embed", spy_build)

    asyncio.run(bot.handle_status(ctx))

    assert len(sent_embeds) == 1
    assert ctx.sent[-1][1]["embed"] is sent_embeds[0]


def test_battery_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("배터리")

    assert command is not None
    assert command.name == "배터리"
    assert set(command.aliases) == {"battery", "잔량"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "배터리"
    assert list(command.app_command.parameters) == []
    assert registered_bot.tree.get_command("배터리") is not None

    called = []

    async def fake_handle_battery(context):
        called.append(context)

    monkeypatch.setattr(registered_bot, "handle_battery", fake_handle_battery)

    for content in ["?배터리", "?battery", "?잔량"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "배터리"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] is not None
    assert len(called) == 3


def test_build_battery_embed_shows_capacity_status_and_temp():
    embed = bot_module.build_battery_embed(
        {"capacity": 96, "status": "Discharging", "temp_c": 31.2}
    )

    assert embed is not None
    assert embed.title == "🔋 배터리 상태"
    assert embed.description == "96% (사용 중) · 31.2°C"
    assert embed.color.value == bot_module.COLOR_PLAYING


def test_build_battery_embed_omits_missing_status_and_temp():
    capacity_only = bot_module.build_battery_embed({"capacity": 55})
    assert capacity_only.description == "55%"
    assert capacity_only.color.value == bot_module.COLOR_PLAYING

    temp_only = bot_module.build_battery_embed({"capacity": 80, "temp_c": 30.0})
    assert temp_only.description == "80% · 30.0°C"

    status_only = bot_module.build_battery_embed({"capacity": 80, "status": "Charging"})
    assert status_only.description == "80% (충전 중)"

    # 잔량이 없고 온도만 있어도 보여 주고, 아무 값도 없으면 None
    temp_without_capacity = bot_module.build_battery_embed({"temp_c": 28.5})
    assert temp_without_capacity.description == "28.5°C"
    assert bot_module.build_battery_embed({}) is None
    assert bot_module.build_battery_embed(None) is None
    assert bot_module.build_battery_embed({"status": "Discharging"}) is None


def test_build_battery_embed_highlights_low_and_not_charging():
    low = bot_module.build_battery_embed(
        {"capacity": 14, "status": "Discharging", "temp_c": 31.2}
    )
    assert low.color.value == bot_module.LOW_BATTERY_CMD_COLOR
    assert low.description.startswith("14% (사용 중) · 31.2°C")
    assert "배터리가 부족해요" in low.description

    # 충전 중이면 15% 미만이어도 강조하지 않는다
    charging = bot_module.build_battery_embed({"capacity": 14, "status": "Charging"})
    assert charging.color.value == bot_module.COLOR_PLAYING
    assert "배터리가 부족해요" not in charging.description

    # 경계값 15% 는 강조하지 않는다
    boundary = bot_module.build_battery_embed({"capacity": 15, "status": "Discharging"})
    assert boundary.color.value == bot_module.COLOR_PLAYING
    assert "배터리가 부족해요" not in boundary.description

    # 상태를 모르면 충전 아님으로 보고 강조한다
    unknown = bot_module.build_battery_embed({"capacity": 9})
    assert unknown.color.value == bot_module.LOW_BATTERY_CMD_COLOR
    assert "배터리가 부족해요" in unknown.description


def test_handle_battery_reads_in_thread_and_sends_embed(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=1)
    ctx = FakeContext(FakeGuild(96, FakeVoiceClient()), channel=FakeChannel())
    main_thread = threading.get_ident()
    read_threads = []

    def fake_read_battery_status(*args, **kwargs):
        read_threads.append(threading.get_ident())
        return {"capacity": 96, "status": "Discharging", "temp_c": 31.2}

    monkeypatch.setattr(bot_module, "read_battery_status", fake_read_battery_status)

    asyncio.run(bot.handle_battery(ctx))

    # 이벤트 루프를 막지 않도록 다른 스레드(asyncio.to_thread)에서 읽는다
    assert len(read_threads) == 1
    assert read_threads[0] != main_thread
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "🔋 배터리 상태"
    assert embed.description == "96% (사용 중) · 31.2°C"
    assert embed.color.value == bot_module.COLOR_PLAYING


def test_handle_battery_sends_guide_when_read_fails(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=1)

    monkeypatch.setattr(bot_module, "read_battery_status", lambda *a, **k: {})
    ctx = FakeContext(FakeGuild(95, FakeVoiceClient()), channel=FakeChannel())
    asyncio.run(bot.handle_battery(ctx))
    assert ctx.sent[-1] == (
        (bot_module.BATTERY_READ_FAILED_MESSAGE,),
        {},
    )
    message = ctx.sent[-1][0][0]
    assert "배터리 정보를 읽지 못했어요" in message
    assert "Termux:API" in message
    assert "termux-api" in message
    assert "embed" not in ctx.sent[-1][1]

    # 읽기 자체가 예외를 내도 같은 안내를 보낸다
    def raise_error(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(bot_module, "read_battery_status", raise_error)
    ctx2 = FakeContext(FakeGuild(94, FakeVoiceClient()), channel=FakeChannel())
    asyncio.run(bot.handle_battery(ctx2))
    assert ctx2.sent[-1][0][0] == bot_module.BATTERY_READ_FAILED_MESSAGE


def test_help_embed_lists_battery_command():
    ctx = FakeContext(FakeGuild(93, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert fields["?배터리"] == (
        "봇 주인·허용된 사용자 전용: 폰 배터리 잔량·충전 상태·온도 확인 (battery, 잔량)"
    )
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")


def test_readme_documents_battery_command():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "/배터리" in readme
    assert "?배터리" in readme
    assert "?battery" in readme
    assert "?잔량" in readme
    assert "15% 미만" in readme
    assert "Termux:API" in readme


def test_help_embed_lists_status_command_without_description_or_footer():
    ctx = FakeContext(FakeGuild(98, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert fields["?상태"] == (
        "봇 주인·허용된 사용자 전용: 봇 핑·업타임·폰 상태 확인 "
        "(핑, status · ?상태 허용/해제/금지 로 공통 허용 관리)"
    )
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert all(name.startswith("?") for name in fields)


def test_readme_and_gitignore_document_status_command_and_status_file():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "/상태" in readme
    assert "?상태" in readme
    assert "?핑" in readme
    assert "?ping" in readme
    assert "?status" in readme
    assert ".bot_status.json" in readme

    gitignore_lines = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".bot_status.json" in gitignore_lines


# ---------------------------------------------------------------------------
# 9) 아침 브리핑 (?브리핑 / ?브리핑설정) — 춘천 날씨·미세먼지·강원중 급식
# ---------------------------------------------------------------------------
def _briefing_weather_payload():
    return {
        "current": {
            "time": "2026-12-22T07:00",
            "temperature_2m": -2.1,
            "apparent_temperature": -5.3,
            "weather_code": 1,
        },
        "daily": {
            "time": ["2026-12-22"],
            "temperature_2m_max": [6.2],
            "temperature_2m_min": [-3.5],
            "precipitation_probability_max": [10],
        },
    }


def _briefing_air_payload():
    return {"current": {"pm10": 40.5, "pm2_5": 34.1}}


def _briefing_meal_payload():
    return {
        "mealServiceDietInfo": [
            {
                "head": [
                    {"list_total_count": 1},
                    {"RESULT": {"CODE": "INFO-000", "MESSAGE": "정상 처리되었습니다."}},
                ]
            },
            {
                "row": [
                    {
                        "MMEAL_SC_CODE": "2",
                        "MMEAL_SC_NM": "중식",
                        "DDISH_NM": (
                            "찰보리밥 <br/>한우샤브샤브 (16)<br/>"
                            "물미역오이초무침 (5.6.13)<br/>"
                            "해물볶음우동 (5.6.7.9.13.17.28)<br/>"
                            "감귤(생과) "
                        ),
                    }
                ]
            },
        ]
    }


def _briefing_news_rss(items=None):
    entries = items if items is not None else [
        ("[속보] 춘천 아침 한파", "https://news.google.com/rss/articles/news-1?oc=5"),
        ("오늘의 주요 뉴스 2", "https://news.google.com/rss/articles/news-2?oc=5"),
        ("오늘의 주요 뉴스 3", "https://news.google.com/rss/articles/news-3?oc=5"),
        ("오늘의 주요 뉴스 4", "https://news.google.com/rss/articles/news-4?oc=5"),
        ("상위 4개에서 잘릴 기사 5", "https://news.google.com/rss/articles/news-5?oc=5"),
    ]
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link></item>"
        for title, link in entries
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>주요 뉴스 - Google 뉴스</title>'
        f"{body}</channel></rss>"
    )


def _briefing_timetable_payload():
    return {
        "ok": True,
        "data": [
            {"date": "20261222", "grade": "1", "class": "2", "period": 1, "subject": "(자)주제선택활동", "classroom": None},
            {"date": "20261222", "grade": "1", "class": "2", "period": 2, "subject": "수학", "classroom": None},
            {"date": "20261222", "grade": "1", "class": "2", "period": 3, "subject": "국어", "classroom": None},
            {"date": "20261222", "grade": "1", "class": "2", "period": 4, "subject": "과학", "classroom": None},
            {"date": "20261222", "grade": "1", "class": "2", "period": 5, "subject": "(창)동아리활동", "classroom": None},
            {"date": "20261222", "grade": "1", "class": "2", "period": 6, "subject": "체육", "classroom": None},
            {"date": "20261222", "grade": "1", "class": "2", "period": 7, "subject": "체육", "classroom": None},
        ],
        "meta": {"count": 7, "eduCode": "K10", "schoolCode": "7812108", "kind": "mis", "source": "NEIS"},
    }


def _briefing_neis_timetable_payload():
    rows = [
        {
            "AY": "2026",
            "ALL_TI_YMD": "20261222",
            "GRADE": "1",
            "CLASS_NM": "2",
            "PERIO": str(row["period"]),
            "ITRT_CNTNT": row["subject"],
        }
        for row in _briefing_timetable_payload()["data"]
    ]
    return {
        "misTimetable": [
            {
                "head": [
                    {"list_total_count": len(rows)},
                    {"RESULT": {"CODE": "INFO-000", "MESSAGE": "정상 처리되었습니다."}},
                ]
            },
            {"row": rows},
        ]
    }


def _briefing_data_full():
    return bot_module.BriefingData(
        weather=bot_module.parse_weather_payload(_briefing_weather_payload()),
        air_quality=bot_module.parse_air_quality_payload(_briefing_air_payload()),
        meal_menu=bot_module.parse_meal_payload(_briefing_meal_payload()),
        timetable=bot_module.parse_kschoolinfo_timetable(_briefing_timetable_payload()),
        news=bot_module.parse_news_rss(_briefing_news_rss()),
    )


def _briefing_bot_with_tmp_config(tmp_path, name: str = "리마인"):
    bot = _make_bot_with_fake_user(name)
    bot.briefing_config_path = str(tmp_path / ".briefing_config.json")
    bot.fetch_channel = None  # 테스트에서는 캐시(get_channel)만 사용
    return bot


@pytest.mark.parametrize(
    "code,expected",
    [
        (0, "맑음"),
        (1, "대체로 맑음"),
        (2, "구름 많음"),
        (3, "흐림"),
        (45, "안개"),
        (48, "안개"),
        (51, "이슬비"),
        (61, "비"),
        (71, "눈"),
        (80, "소나기"),
        (85, "눈 소나기"),
        (95, "천둥번개"),
        (99, "천둥번개"),
    ],
)
def test_weather_code_to_korean_maps_wmo_codes(code, expected):
    assert bot_module.weather_code_to_korean(code) == expected


def test_weather_code_to_korean_handles_unknown_and_missing():
    assert bot_module.weather_code_to_korean(123) == "알 수 없음"
    assert bot_module.weather_code_to_korean(None) == "알 수 없음"
    assert bot_module.weather_code_to_korean("abc") == "알 수 없음"


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, "좋음"),
        (30, "좋음"),
        (30.1, "보통"),
        (80, "보통"),
        (80.1, "나쁨"),
        (150, "나쁨"),
        (150.1, "매우 나쁨"),
        (None, "정보 없음"),
    ],
)
def test_pm10_grade_uses_korean_standards(value, expected):
    assert bot_module.pm10_grade(value) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (0, "좋음"),
        (15, "좋음"),
        (15.1, "보통"),
        (35, "보통"),
        (35.1, "나쁨"),
        (75, "나쁨"),
        (75.1, "매우 나쁨"),
        (None, "정보 없음"),
    ],
)
def test_pm2_5_grade_uses_korean_standards(value, expected):
    assert bot_module.pm2_5_grade(value) == expected


def test_parse_weather_payload_extracts_current_and_daily_values():
    weather = bot_module.parse_weather_payload(_briefing_weather_payload())

    assert weather is not None
    assert weather.temperature == -2.1
    assert weather.apparent_temperature == -5.3
    assert weather.weather_code == 1
    assert weather.temp_max == 6.2
    assert weather.temp_min == -3.5
    assert weather.precipitation_probability == 10


@pytest.mark.parametrize(
    "payload",
    [None, {}, {"current": {}}, {"current": {"temperature_2m": "bad"}, "daily": {}}],
)
def test_parse_weather_payload_returns_none_for_bad_payload(payload):
    assert bot_module.parse_weather_payload(payload) is None


def test_parse_air_quality_payload_extracts_pm10_and_pm2_5():
    air = bot_module.parse_air_quality_payload(_briefing_air_payload())

    assert air is not None
    assert air.pm10 == 40.5
    assert air.pm2_5 == 34.1


@pytest.mark.parametrize(
    "payload",
    [None, {}, {"current": {}}, {"current": {"pm10": "x", "pm2_5": None}}],
)
def test_parse_air_quality_payload_returns_none_for_bad_payload(payload):
    assert bot_module.parse_air_quality_payload(payload) is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("한우샤브샤브 (16)", "한우샤브샤브"),
        ("물미역오이초무침 (5.6.13)", "물미역오이초무침"),
        ("해물볶음우동 (5.6.7.9.13.17.28)", "해물볶음우동"),
        ("현미밥 (1.2.5.6.)", "현미밥"),
        ("미역국 (1.2.5)", "미역국"),
        ("감귤(생과) ", "감귤(생과)"),
        ("  찰보리밥  ", "찰보리밥"),
    ],
)
def test_strip_allergy_numbers_removes_codes_and_keeps_food_names(raw, expected):
    assert bot_module.strip_allergy_numbers(raw) == expected


def test_parse_meal_payload_extracts_clean_lunch_menu():
    menu = bot_module.parse_meal_payload(_briefing_meal_payload())

    assert menu == ["찰보리밥", "한우샤브샤브", "물미역오이초무침", "해물볶음우동", "감귤(생과)"]


def test_parse_meal_payload_prefers_lunch_row_over_breakfast():
    payload = {
        "mealServiceDietInfo": [
            {"head": [{"list_total_count": 2}, {"RESULT": {"CODE": "INFO-000"}}]},
            {
                "row": [
                    {"MMEAL_SC_CODE": "1", "DDISH_NM": "조식빵 (1)"},
                    {"MMEAL_SC_CODE": "2", "DDISH_NM": "중식밥 (2)<br/>중식국 (3)"},
                ]
            },
        ]
    }

    assert bot_module.parse_meal_payload(payload) == ["중식밥", "중식국"]


def test_parse_meal_payload_handles_info_200_and_empty_rows_as_none():
    top_level = {"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}
    assert bot_module.parse_meal_payload(top_level) is None

    in_head = {
        "mealServiceDietInfo": [
            {"head": [{"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}]}
        ]
    }
    assert bot_module.parse_meal_payload(in_head) is None

    empty_rows = {"mealServiceDietInfo": [{"head": [{"list_total_count": 0}]}, {"row": []}]}
    assert bot_module.parse_meal_payload(empty_rows) is None
    assert bot_module.parse_meal_payload(None) is None
    assert bot_module.parse_meal_payload({}) is None


@pytest.mark.parametrize(
    "content,expected_command,expected_with",
    [
        ("?브리핑", "브리핑", "브리핑"),
        ("?아침브리핑", "브리핑", "아침브리핑"),
        ("?날씨", "브리핑", "날씨"),
        ("?브리핑 설정", "브리핑", "브리핑"),
        ("?브리핑 설정 6시", "브리핑", "브리핑"),
        ("?브리핑 설정 6시 30분", "브리핑", "브리핑"),
        ("?브리핑 설정 해제", "브리핑", "브리핑"),
        ("?브리핑설정", "브리핑설정", "브리핑설정"),
        ("?브리핑설정 6시", "브리핑설정", "브리핑설정"),
        ("?브리핑설정 6시 30분", "브리핑설정", "브리핑설정"),
        ("?브리핑설정 07:20", "브리핑설정", "브리핑설정"),
        ("?브리핑설정 해제", "브리핑설정", "브리핑설정"),
        ("?브리핑채널 해제", "브리핑설정", "브리핑채널"),
        ("?브리핑채널 6시", "브리핑설정", "브리핑채널"),
    ],
)
def test_briefing_prefix_commands_are_recognized(registered_bot, content, expected_command, expected_with):
    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))

    assert ctx.valid
    assert ctx.command.name == expected_command
    assert ctx.invoked_with == expected_with


def test_briefing_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("브리핑")

    assert command is not None
    assert command.name == "브리핑"
    assert set(command.aliases) == {"아침브리핑", "날씨"}
    assert "급식" not in command.aliases
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    params = list(command.app_command.parameters)
    assert [param.name for param in params] == ["option"]
    assert params[0].required is False

    briefed = []
    configured = []

    async def fake_handle_briefing(context, *args, **kwargs):
        briefed.append(context)

    async def fake_handle_briefing_config(context, option="", **kwargs):
        configured.append(option)

    monkeypatch.setattr(registered_bot, "handle_briefing", fake_handle_briefing)
    monkeypatch.setattr(registered_bot, "handle_briefing_config", fake_handle_briefing_config)

    for content in ["?브리핑", "?아침브리핑", "?날씨"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "브리핑"
        asyncio.run(registered_bot.invoke(ctx))
        assert briefed[-1] is ctx
    assert len(briefed) == 3
    assert configured == []

    # `?브리핑 설정 ...` 은 `설정`을 떼고 브리핑설정 처리로 넘긴다
    for content, expected_option in [
        ("?브리핑 설정 6시", "6시"),
        ("?브리핑 설정 6시 30분", "6시 30분"),
        ("?브리핑 설정", ""),
        ("?브리핑 설정 해제", "해제"),
    ]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "브리핑"
        asyncio.run(registered_bot.invoke(ctx))
        assert configured[-1] == expected_option
    assert len(configured) == 4
    assert len(briefed) == 3


def test_briefing_set_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("브리핑설정")

    assert command is not None
    assert command.name == "브리핑설정"
    assert set(command.aliases) == {"브리핑채널"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    params = list(command.app_command.parameters)
    assert [param.name for param in params] == ["option"]
    assert params[0].required is False

    called = []

    async def fake_handle_briefing_config(context, option="", **kwargs):
        called.append(option)

    monkeypatch.setattr(registered_bot, "handle_briefing_config", fake_handle_briefing_config)

    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message("?브리핑설정")))
    assert ctx.valid
    asyncio.run(registered_bot.invoke(ctx))
    assert called[-1] == ""

    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message("?브리핑설정 6시 30분")))
    assert ctx.valid
    assert ctx.command.name == "브리핑설정"
    asyncio.run(registered_bot.invoke(ctx))
    assert called[-1] == "6시 30분"

    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message("?브리핑채널 해제")))
    assert ctx.valid
    assert ctx.command.name == "브리핑설정"
    asyncio.run(registered_bot.invoke(ctx))
    assert called[-1] == "해제"

    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message("?브리핑채널 07:20")))
    assert ctx.valid
    asyncio.run(registered_bot.invoke(ctx))
    assert called[-1] == "07:20"


def test_briefing_url_builders_include_required_params(monkeypatch):
    weather_url = bot_module.build_weather_url()
    assert weather_url.startswith("https://api.open-meteo.com/v1/forecast?")
    assert "latitude=37.8813" in weather_url
    assert "longitude=127.7298" in weather_url
    assert "timezone=Asia/Seoul" in weather_url
    assert "forecast_days=1" in weather_url
    assert "apparent_temperature" in weather_url
    assert "precipitation_probability_max" in weather_url

    air_url = bot_module.build_air_quality_url()
    assert air_url.startswith("https://air-quality-api.open-meteo.com/v1/air-quality?")
    assert "pm10,pm2_5" in air_url
    assert "timezone=Asia/Seoul" in air_url

    meal_url = bot_module.build_meal_url("20261222")
    assert meal_url.startswith("https://open.neis.go.kr/hub/mealServiceDietInfo?")
    assert "Type=json" in meal_url
    assert "ATPT_OFCDC_SC_CODE=K10" in meal_url
    assert "SD_SCHUL_CODE=7812108" in meal_url
    assert "MLSV_YMD=20261222" in meal_url

    monkeypatch.setattr(bot_module, "NEIS_OFFICE_CODE", "B10")
    monkeypatch.setattr(bot_module, "NEIS_SCHOOL_CODE", "1234567")
    overridden = bot_module.build_meal_url("20261222")
    assert "ATPT_OFCDC_SC_CODE=B10" in overridden
    assert "SD_SCHUL_CODE=1234567" in overridden


def test_env_int_helper_parses_and_ignores_invalid(monkeypatch):
    monkeypatch.setenv("TEST_BRIEFING_INT", "9")
    assert bot_module._env_int("TEST_BRIEFING_INT", 7, 0, 23) == 9
    monkeypatch.setenv("TEST_BRIEFING_INT", "99")
    assert bot_module._env_int("TEST_BRIEFING_INT", 7, 0, 23) == 7
    monkeypatch.setenv("TEST_BRIEFING_INT", "abc")
    assert bot_module._env_int("TEST_BRIEFING_INT", 7, 0, 23) == 7
    monkeypatch.delenv("TEST_BRIEFING_INT", raising=False)
    assert bot_module._env_int("TEST_BRIEFING_INT", 7, 0, 23) == 7


def test_briefing_config_defaults_match_plan():
    assert bot_module.BRIEFING_HOUR == 7
    assert bot_module.BRIEFING_MINUTE == 0
    assert bot_module.NEIS_OFFICE_CODE == "K10"
    assert bot_module.NEIS_SCHOOL_CODE == "7812108"
    assert bot_module.WEATHER_CITY_NAME == "춘천"


def test_fetch_briefing_data_parses_all_three_sources(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    weather_url = bot_module.build_weather_url()
    air_url = bot_module.build_air_quality_url()
    meal_url = bot_module.build_meal_url("20261222")
    timetable_url = bot_module.build_timetable_url("20261222")
    sessions = _patch_fake_session(
        monkeypatch,
        {
            weather_url: (200, json.dumps(_briefing_weather_payload())),
            air_url: (200, json.dumps(_briefing_air_payload())),
            meal_url: (200, json.dumps(_briefing_meal_payload(), ensure_ascii=False)),
            timetable_url: (200, json.dumps(_briefing_timetable_payload(), ensure_ascii=False)),
            bot_module.NEWS_RSS_URL: (200, _briefing_news_rss()),
        },
    )

    data = asyncio.run(bot_module.fetch_briefing_data(moment))

    assert data.weather_failed is False
    assert data.air_failed is False
    assert data.meal_failed is False
    assert data.timetable_failed is False
    assert data.news_failed is False
    assert data.weather is not None and data.weather.temperature == -2.1
    assert data.weather.weather_code == 1
    assert data.weather.temp_max == 6.2
    assert data.air_quality is not None and data.air_quality.pm10 == 40.5
    assert data.meal_menu == [
        "찰보리밥",
        "한우샤브샤브",
        "물미역오이초무침",
        "해물볶음우동",
        "감귤(생과)",
    ]
    assert data.timetable == [
        (1, "(자)주제선택활동"),
        (2, "수학"),
        (3, "국어"),
        (4, "과학"),
        (5, "(창)동아리활동"),
        (6, "체육"),
        (7, "체육"),
    ]
    assert [item.title for item in data.news] == [
        "[속보] 춘천 아침 한파",
        "오늘의 주요 뉴스 2",
        "오늘의 주요 뉴스 3",
        "오늘의 주요 뉴스 4",
    ]
    assert set(sessions[0].requested_urls) == {
        weather_url,
        air_url,
        meal_url,
        bot_module.NEWS_RSS_URL,
    }
    assert sessions[1].requested_urls == [timetable_url]
    news_index = sessions[0].requested_urls.index(bot_module.NEWS_RSS_URL)
    news_kwargs = sessions[0].request_kwargs[news_index]
    assert news_kwargs["headers"] == {"User-Agent": "Mozilla/5.0"}
    assert news_kwargs["timeout"].total == 8.0
    assert bot_module.NEWS_TIMEOUT_SECONDS == 8.0
    assert bot_module.NEWS_RSS_URL == "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko"
    assert sessions[0].closed is True
    assert sessions[0].timeout.total == bot_module.BRIEFING_TIMEOUT_SECONDS


def test_fetch_briefing_data_marks_partial_failures_and_no_meal_independently(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    weather_url = bot_module.build_weather_url()
    air_url = bot_module.build_air_quality_url()
    meal_url = bot_module.build_meal_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            weather_url: (500, "server error"),
            air_url: aiohttp.ClientError("boom"),
            meal_url: (
                200,
                json.dumps(
                    {"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}},
                    ensure_ascii=False,
                ),
            ),
            bot_module.NEWS_RSS_URL: (503, "unavailable"),
        },
    )

    data = asyncio.run(bot_module.fetch_briefing_data(moment))

    assert data.weather_failed is True
    assert data.air_failed is True
    assert data.meal_failed is False
    assert data.meal_menu is None
    assert data.news_failed is True
    assert data.news == []


def test_fetch_briefing_data_handles_non_json_meal_response_as_failure(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    weather_url = bot_module.build_weather_url()
    air_url = bot_module.build_air_quality_url()
    meal_url = bot_module.build_meal_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            weather_url: (200, "<html>oops</html>"),
            air_url: (200, json.dumps(_briefing_air_payload())),
            meal_url: (200, "not json"),
            bot_module.NEWS_RSS_URL: (200, _briefing_news_rss()),
        },
    )

    data = asyncio.run(bot_module.fetch_briefing_data(moment))

    assert data.weather_failed is True
    assert data.air_failed is False
    assert data.meal_failed is True
    assert data.news_failed is False
    assert len(data.news) == 4


@pytest.mark.parametrize(
    "news_response",
    [
        (200, "<rss><channel><item><title>깨진 XML"),
        (200, "<html>oops</html>"),
        (200, ""),
        (500, "internal error"),
        aiohttp.ClientError("news down"),
    ],
)
def test_fetch_briefing_data_news_failure_does_not_break_other_sections(
    monkeypatch, news_response
):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    weather_url = bot_module.build_weather_url()
    air_url = bot_module.build_air_quality_url()
    meal_url = bot_module.build_meal_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            weather_url: (200, json.dumps(_briefing_weather_payload())),
            air_url: (200, json.dumps(_briefing_air_payload())),
            meal_url: (200, json.dumps(_briefing_meal_payload(), ensure_ascii=False)),
            bot_module.NEWS_RSS_URL: news_response,
        },
    )

    data = asyncio.run(bot_module.fetch_briefing_data(moment))

    assert data.weather_failed is False
    assert data.air_failed is False
    assert data.meal_failed is False
    assert data.weather is not None
    assert data.air_quality is not None
    assert data.meal_menu is not None
    assert data.news_failed is True
    assert data.news == []


def test_fetch_briefing_data_news_empty_feed_is_not_a_failure(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    weather_url = bot_module.build_weather_url()
    air_url = bot_module.build_air_quality_url()
    meal_url = bot_module.build_meal_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            weather_url: (200, json.dumps(_briefing_weather_payload())),
            air_url: (200, json.dumps(_briefing_air_payload())),
            meal_url: (200, json.dumps(_briefing_meal_payload(), ensure_ascii=False)),
            bot_module.NEWS_RSS_URL: (
                200,
                '<rss version="2.0"><channel><title>주요 뉴스</title></channel></rss>',
            ),
        },
    )

    data = asyncio.run(bot_module.fetch_briefing_data(moment))

    assert data.news_failed is False
    assert data.news == []


def test_build_briefing_embed_is_clean_without_emoji_and_has_all_fields(monkeypatch):
    monkeypatch.setattr(bot_module, "WEATHER_CITY_NAME", "춘천")
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)

    embed = bot_module.build_briefing_embed(_briefing_data_full(), moment)

    assert embed.title == "2026년 12월 22일 (화요일) 아침 브리핑"
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert [field.name for field in embed.fields] == [
        "춘천 날씨",
        "미세먼지",
        "강원중학교 급식",
        "오늘 시간표 (1학년 2반)",
        "주요 뉴스",
    ]
    assert all(field.inline is False for field in embed.fields)
    fields = _embed_fields(embed)
    assert fields["춘천 날씨"] == (
        "현재 -2.1°C · 체감 -5.3°C · 대체로 맑음\n"
        "최저 -3.5°C / 최고 6.2°C · 강수확률 10%"
    )
    assert fields["미세먼지"] == "미세먼지(PM10) 40 (보통) · 초미세먼지(PM2.5) 34 (보통)"
    assert fields["강원중학교 급식"] == (
        "찰보리밥\n★ **한우샤브샤브**\n물미역오이초무침\n★ **해물볶음우동**\n감귤(생과)"
    )
    assert fields["오늘 시간표 (1학년 2반)"] == (
        "1교시 (자)주제선택활동\n"
        "2교시 수학\n"
        "3교시 국어\n"
        "4교시 과학\n"
        "5교시 (창)동아리활동\n"
        "6교시 체육\n"
        "7교시 체육"
    )
    assert fields["주요 뉴스"] == (
        "1. [(속보) 춘천 아침 한파](https://news.google.com/rss/articles/news-1?oc=5)\n"
        "2. [오늘의 주요 뉴스 2](https://news.google.com/rss/articles/news-2?oc=5)\n"
        "3. [오늘의 주요 뉴스 3](https://news.google.com/rss/articles/news-3?oc=5)\n"
        "4. [오늘의 주요 뉴스 4](https://news.google.com/rss/articles/news-4?oc=5)"
    )
    all_text = "\n".join(
        [embed.title or ""]
        + [field.name for field in embed.fields]
        + [field.value for field in embed.fields]
    )
    assert not _contains_emoji(all_text)


def test_build_briefing_embed_uses_kst_date_for_utc_and_naive_times():
    data = _briefing_data_full()
    from_utc = bot_module.build_briefing_embed(
        data, datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc)
    )
    assert from_utc.title == "2026년 12월 22일 (화요일) 아침 브리핑"

    naive = bot_module.build_briefing_embed(data, datetime(2026, 12, 22, 7, 0))
    assert naive.title == "2026년 12월 22일 (화요일) 아침 브리핑"


def test_build_briefing_embed_shows_no_meal_message_for_info_200():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    data = _briefing_data_full()
    data.meal_menu = bot_module.parse_meal_payload(
        {"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}
    )

    embed = bot_module.build_briefing_embed(data, moment)

    assert _embed_fields(embed)["강원중학교 급식"] == (
        "오늘은 등록된 급식이 없어요. (주말·방학·휴교일)"
    )


def test_build_briefing_embed_shows_error_messages_for_failed_parts():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    embed = bot_module.build_briefing_embed(
        bot_module.BriefingData(
            weather_failed=True,
            air_failed=True,
            meal_failed=True,
            timetable_failed=True,
            news_failed=True,
        ),
        moment,
    )

    fields = _embed_fields(embed)
    assert fields["춘천 날씨"] == bot_module.BRIEFING_WEATHER_ERROR_MESSAGE
    assert fields["미세먼지"] == bot_module.BRIEFING_AIR_ERROR_MESSAGE
    assert fields["강원중학교 급식"] == bot_module.BRIEFING_MEAL_ERROR_MESSAGE
    assert fields["오늘 시간표 (1학년 2반)"] == "시간표를 불러오지 못했어요."
    assert fields["주요 뉴스"] == "뉴스를 불러오지 못했어요."
    assert [field.name for field in embed.fields][-1] == "주요 뉴스"
    assert not _contains_emoji(fields["주요 뉴스"])
    assert not _contains_emoji(fields["오늘 시간표 (1학년 2반)"])


def test_build_briefing_embed_shows_empty_news_message_and_places_field_after_meal():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    data = _briefing_data_full()
    data.news = []

    embed = bot_module.build_briefing_embed(data, moment)

    assert [field.name for field in embed.fields] == [
        "춘천 날씨",
        "미세먼지",
        "강원중학교 급식",
        "오늘 시간표 (1학년 2반)",
        "주요 뉴스",
    ]
    news_field = _embed_fields(embed)["주요 뉴스"]
    assert news_field == "표시할 주요 뉴스가 없어요."
    assert not _contains_emoji(news_field)
    assert not _contains_emoji("주요 뉴스")


def test_build_briefing_embed_news_field_never_exceeds_discord_1024_limit():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    data = _briefing_data_full()
    data.news = [
        bot_module.NewsItem(
            f"[{i}번] " + "긴제목" * 30,
            "https://news.google.com/rss/articles/" + "x" * 500,
        )
        for i in range(1, 5)
    ]

    embed = bot_module.build_briefing_embed(data, moment)

    news_field = _embed_fields(embed)["주요 뉴스"]
    assert len(news_field) <= 1024
    assert len(news_field) <= bot_module.NEWS_FIELD_CHAR_BUDGET
    assert news_field.startswith("1. [")
    # 링크가 너무 길어 일부 기사는 링크 없이 제목만 남는다.
    assert news_field.count("](") < 4
    lines = news_field.splitlines()
    assert 1 <= len(lines) <= 4
    assert all(line.startswith(f"{idx}. ") for idx, line in enumerate(lines, start=1))
    assert not _contains_emoji(news_field)


def test_parse_news_rss_takes_top_four_items_in_order():
    items = bot_module.parse_news_rss(_briefing_news_rss())

    assert items is not None
    assert bot_module.MAX_BRIEFING_NEWS == 4
    assert len(items) == 4
    assert [item.title for item in items] == [
        "[속보] 춘천 아침 한파",
        "오늘의 주요 뉴스 2",
        "오늘의 주요 뉴스 3",
        "오늘의 주요 뉴스 4",
    ]
    assert items[0].link == "https://news.google.com/rss/articles/news-1?oc=5"
    assert all("잘릴 기사 5" not in item.title for item in items)


def test_parse_news_rss_accepts_bytes_and_skips_blank_titles():
    xml = _briefing_news_rss(
        [
            ("   ", "https://example.com/blank"),
            ("앞뒤   공백   정리", "https://example.com/a"),
        ]
    ).encode("utf-8")

    items = bot_module.parse_news_rss(xml)

    assert items == [bot_module.NewsItem("앞뒤 공백 정리", "https://example.com/a")]


def test_parse_news_rss_returns_empty_list_for_valid_xml_without_items():
    xml = '<rss version="2.0"><channel><title>주요 뉴스</title></channel></rss>'
    assert bot_module.parse_news_rss(xml) == []


@pytest.mark.parametrize(
    "xml_text",
    [
        "",
        "   ",
        "<rss><channel><item><title>깨진 XML",
        "<html>oops</html>",
        None,
        123,
    ],
)
def test_parse_news_rss_returns_none_for_malformed_or_bad_input(xml_text):
    assert bot_module.parse_news_rss(xml_text) is None


def test_format_news_text_escapes_brackets_and_builds_markdown_links():
    items = [
        bot_module.NewsItem(
            "[속보] [단독] 제목_테스트",
            "https://news.google.com/rss/articles/abc(1)?oc=5",
        )
    ]

    text = bot_module.format_news_text(items)

    assert text.startswith("1. [")
    assert "[속보]" not in text
    assert "(속보) (단독)" in text
    assert "제목\\_테스트" in text
    assert "](https://news.google.com/rss/articles/abc%281%29?oc=5)" in text
    # 제목 안에 대괄호가 없어 `[제목](링크)` 링크가 깨지지 않는다.
    assert text.count("](") == 1
    assert not _contains_emoji(text)


def test_format_news_text_uses_plain_line_when_link_missing_or_invalid():
    items = [
        bot_module.NewsItem("링크 없는 기사", ""),
        bot_module.NewsItem("javascript 링크 기사", "javascript:alert(1)"),
    ]

    assert bot_module.format_news_text(items) == (
        "1. 링크 없는 기사\n2. javascript 링크 기사"
    )


def test_format_news_text_returns_empty_string_for_no_items():
    assert bot_module.format_news_text([]) == ""
    assert bot_module.format_news_text([bot_module.NewsItem("   ", "https://example.com")]) == ""


def test_format_news_text_falls_back_to_plain_lines_when_links_exceed_1000_chars():
    items = [
        bot_module.NewsItem(
            f"뉴스 제목 {i}",
            f"https://news.google.com/rss/articles/{'a' * 300}-{i}?oc=5",
        )
        for i in range(1, 5)
    ]

    text = bot_module.format_news_text(items)

    assert len(text) <= 1000
    lines = text.splitlines()
    assert len(lines) == 4
    assert lines[0].startswith("1. [뉴스 제목 1](")
    # 링크까지 넣으면 예산을 넘는 기사는 링크 없이 번호와 제목만 남는다.
    plain_lines = [line for line in lines if "](" not in line]
    assert plain_lines
    assert all(line == f"{idx}. 뉴스 제목 {idx}" for idx, line in enumerate(lines, start=1) if "](" not in line)


def test_format_news_text_trims_items_when_even_plain_titles_exceed_budget():
    items = [
        bot_module.NewsItem(f"아주 긴 제목 {i} " + "가" * 60, f"https://example.com/{i}")
        for i in range(1, 5)
    ]

    text = bot_module.format_news_text(items, budget=120)

    assert len(text) <= 120
    lines = text.splitlines()
    assert 1 <= len(lines) < 4
    assert lines[0].startswith("1. ")
    assert "아주 긴 제목 1" in lines[0]
    assert "아주 긴 제목 4" not in text


def test_format_weather_and_air_text_handles_missing_values():
    weather_text = bot_module.format_weather_text(
        bot_module.WeatherInfo(None, None, None, None, None, None)
    )
    assert weather_text == "현재 - · 체감 - · 알 수 없음\n최저 - / 최고 - · 강수확률 -"
    assert bot_module.format_air_quality_text(bot_module.AirQualityInfo(None, None)) == (
        "미세먼지(PM10) 정보 없음 · 초미세먼지(PM2.5) 정보 없음"
    )


def test_briefing_config_read_write_roundtrip_and_corruption(tmp_path):
    path = str(tmp_path / ".briefing_config.json")

    assert bot_module.read_briefing_config(path) == {"guilds": {}, "last_sent": {}}

    config = {
        "guilds": {"111": {"channel_id": 222}},
        "last_sent": {"222": "20261222"},
    }
    assert bot_module.write_briefing_config(config, path) is True
    assert bot_module.read_briefing_config(path) == config

    Path(path).write_text("not json", encoding="utf-8")
    assert bot_module.read_briefing_config(path) == {"guilds": {}, "last_sent": {}}

    Path(path).write_text(json.dumps({"guilds": [], "last_sent": "bad"}), encoding="utf-8")
    assert bot_module.read_briefing_config(path) == {"guilds": {}, "last_sent": {}}


def test_configured_briefing_channel_ids_merges_env_and_guilds_without_duplicates():
    config = {
        "guilds": {
            "1": {"channel_id": 100},
            "2": {"channel_id": "200"},
            "3": {"channel_id": 100},
            "bad": {"channel_id": "abc"},
        },
        "last_sent": {},
    }

    assert bot_module.configured_briefing_channel_ids(config, env_channel_id="300") == [
        300,
        100,
        200,
    ]
    assert bot_module.configured_briefing_channel_ids(config, env_channel_id="") == [100, 200]


def test_is_briefing_window_checks_0700_to_0705_kst(monkeypatch):
    assert bot_module.is_briefing_window(datetime(2026, 12, 22, 7, 0, 0, tzinfo=bot_module.KST))
    assert bot_module.is_briefing_window(datetime(2026, 12, 22, 7, 4, 59, tzinfo=bot_module.KST))
    assert not bot_module.is_briefing_window(
        datetime(2026, 12, 22, 7, 5, 0, tzinfo=bot_module.KST)
    )
    assert not bot_module.is_briefing_window(
        datetime(2026, 12, 22, 6, 59, 59, tzinfo=bot_module.KST)
    )
    # 22:00 UTC 전날 == 07:00 KST 다음 날
    assert bot_module.is_briefing_window(datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc))

    monkeypatch.setattr(bot_module, "BRIEFING_HOUR", 6)
    monkeypatch.setattr(bot_module, "BRIEFING_MINUTE", 30)
    assert bot_module.is_briefing_window(datetime(2026, 12, 22, 6, 31, tzinfo=bot_module.KST))
    assert not bot_module.is_briefing_window(datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST))


@pytest.mark.parametrize(
    "text,expected_hour,expected_minute",
    [
        ("", 7, 0),
        ("   ", 7, 0),
        ("켜기", 7, 0),
        ("설정", 7, 0),
        ("on", 7, 0),
        ("6시", 6, 0),
        ("6시 30분", 6, 30),
        ("6시30분", 6, 30),
        ("6 시 30 분", 6, 30),
        ("6시 30", 6, 30),
        ("6시 반", 6, 30),
        ("07:20", 7, 20),
        ("7:20", 7, 20),
        ("06:00", 6, 0),
        ("23:59", 23, 59),
        ("0:00", 0, 0),
        ("오전 6시", 6, 0),
        ("오전 6시 30분", 6, 30),
        ("오후 1시", 13, 0),
        ("오후 1시 30분", 13, 30),
        ("오전 12시", 0, 0),
        ("오후 12시", 12, 0),
        ("오전 07:20", 7, 20),
        ("오후 7:20", 19, 20),
        ("13시", 13, 0),
        ("13", 13, 0),
        ("6", 6, 0),
        ("7", 7, 0),
        ("0", 0, 0),
        ("23", 23, 0),
        (" 6시 30분 ", 6, 30),
    ],
)
def test_parse_briefing_time_and_mode_returns_hour_and_minute(
    text, expected_hour, expected_minute
):
    parsed = bot_module.parse_briefing_time_and_mode(text)

    assert parsed.is_set is True
    assert parsed.action == "set"
    assert (parsed.hour, parsed.minute) == (expected_hour, expected_minute)
    assert parsed.error is None


@pytest.mark.parametrize(
    "text", ["해제", "off", "끄기", "삭제", "OFF", "해제 ", "비활성화", "없음"]
)
def test_parse_briefing_time_and_mode_recognizes_disable_words(text):
    parsed = bot_module.parse_briefing_time_and_mode(text)

    assert parsed.is_off is True
    assert parsed.action == "off"


@pytest.mark.parametrize(
    "text",
    ["이상한값", "25시", "24시", "6시 60분", "6:60", "-1시", "오후 13시", "오전 13시", "6.5", "6시 30분 15", "시간", "오전"],
)
def test_parse_briefing_time_and_mode_rejects_invalid_input_with_examples(text):
    parsed = bot_module.parse_briefing_time_and_mode(text)

    assert parsed.is_error is True
    assert parsed.action == "error"
    assert parsed.hour is None and parsed.minute is None
    assert "시간을 이해하지 못했어요" in parsed.error
    assert "?브리핑설정 6시" in parsed.error
    assert "?브리핑설정 6시 30분" in parsed.error
    assert "?브리핑설정 07:20" in parsed.error
    assert "?브리핑설정 해제" in parsed.error


@pytest.mark.parametrize(
    "hour,minute,expected",
    [
        (6, 0, "오전 6시 00분"),
        (6, 30, "오전 6시 30분"),
        (0, 0, "오전 12시 00분"),
        (12, 0, "오후 12시 00분"),
        (13, 0, "오후 1시 00분"),
        (23, 5, "오후 11시 05분"),
    ],
)
def test_format_briefing_time_korean(hour, minute, expected):
    assert bot_module.format_briefing_time_korean(hour, minute) == expected


def test_is_briefing_window_accepts_custom_hour_minute_and_hour_wrap(monkeypatch):
    assert bot_module.is_briefing_window(
        datetime(2026, 12, 22, 6, 0, tzinfo=bot_module.KST), 6, 0
    )
    assert bot_module.is_briefing_window(
        datetime(2026, 12, 22, 6, 4, 59, tzinfo=bot_module.KST), 6, 0
    )
    assert not bot_module.is_briefing_window(
        datetime(2026, 12, 22, 6, 5, tzinfo=bot_module.KST), 6, 0
    )
    assert bot_module.is_briefing_window(
        datetime(2026, 12, 22, 7, 30, tzinfo=bot_module.KST), 7, 30
    )
    assert not bot_module.is_briefing_window(
        datetime(2026, 12, 22, 7, 29, tzinfo=bot_module.KST), 7, 30
    )
    # 6시 58분 + 5분 창은 7시 02분까지 이어진다
    assert bot_module.is_briefing_window(
        datetime(2026, 12, 22, 7, 2, tzinfo=bot_module.KST), 6, 58
    )
    assert not bot_module.is_briefing_window(
        datetime(2026, 12, 22, 7, 3, tzinfo=bot_module.KST), 6, 58
    )
    # 자정을 넘기는 창
    assert bot_module.is_briefing_window(
        datetime(2026, 12, 23, 0, 1, tzinfo=bot_module.KST), 23, 58
    )
    assert not bot_module.is_briefing_window(
        datetime(2026, 12, 22, 23, 57, tzinfo=bot_module.KST), 23, 58
    )


def test_configured_briefing_targets_reads_per_guild_times_and_defaults(monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_HOUR", 7)
    monkeypatch.setattr(bot_module, "BRIEFING_MINUTE", 0)
    config = {
        "guilds": {
            "1": {"channel_id": 100, "hour": 6, "minute": 0},
            "2": {"channel_id": 200, "hour": "7", "minute": "30"},
            "3": {"channel_id": 300},
            "4": {"channel_id": 100, "hour": 9, "minute": 0},
            "5": {"channel_id": 400, "hour": 99, "minute": -5},
            "bad": {"channel_id": "abc"},
            "legacy": 500,
        },
        "last_sent": {},
    }

    assert bot_module.configured_briefing_targets(config, env_channel_id="900") == [
        (900, 7, 0),
        (100, 6, 0),
        (200, 7, 30),
        (300, 7, 0),
        (400, 7, 0),
        (500, 7, 0),
    ]
    assert bot_module.configured_briefing_channel_ids(config, env_channel_id="") == [
        100,
        200,
        300,
        400,
        500,
    ]


def test_run_briefing_tick_per_guild_custom_times_send_at_each_time(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    channel_a = FakeChannel(channel_id=111)
    channel_b = FakeChannel(channel_id=222)
    channels = {111: channel_a, 222: channel_b}
    bot.get_channel = lambda cid: channels.get(cid)
    bot_module.write_briefing_config(
        {
            "guilds": {
                "1": {"channel_id": 111, "hour": 6, "minute": 0},
                "2": {"channel_id": 222, "hour": 7, "minute": 30},
            },
            "last_sent": {},
        },
        bot.briefing_config_path,
    )
    fetch_calls = []

    async def fake_fetch(moment=None, **kwargs):
        fetch_calls.append(moment)
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    def at(hour, minute, day=22):
        return datetime(2026, 12, day, hour, minute, tzinfo=bot_module.KST)

    # 6시 정각: 6시 서버(111)만 받는다
    assert asyncio.run(bot.run_briefing_tick(at(5, 59))) == []
    assert asyncio.run(bot.run_briefing_tick(at(6, 0))) == [111]
    assert len(channel_a.sent) == 1
    assert len(channel_b.sent) == 0
    assert len(fetch_calls) == 1

    # 같은 날 중복 발송 금지
    assert asyncio.run(bot.run_briefing_tick(at(6, 1))) == []
    assert len(channel_a.sent) == 1

    # 7시 정각에는 7시 30분 서버(222)가 아직 시간 전이다
    assert asyncio.run(bot.run_briefing_tick(at(7, 0))) == []
    assert asyncio.run(bot.run_briefing_tick(at(7, 29))) == []
    assert len(channel_b.sent) == 0

    # 7시 30분: 222만 받는다 (111은 이미 보냈고 창도 지났다)
    assert asyncio.run(bot.run_briefing_tick(at(7, 30))) == [222]
    assert len(channel_b.sent) == 1
    assert len(fetch_calls) == 2
    assert asyncio.run(bot.run_briefing_tick(at(7, 31))) == []
    assert len(channel_b.sent) == 1

    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["last_sent"] == {"111": "20261222", "222": "20261222"}
    assert saved["guilds"]["1"] == {"channel_id": 111, "hour": 6, "minute": 0}
    assert saved["guilds"]["2"] == {"channel_id": 222, "hour": 7, "minute": 30}

    # 다음 날에는 각자의 시각에 다시 받는다
    assert asyncio.run(bot.run_briefing_tick(at(6, 0, day=23))) == [111]
    assert asyncio.run(bot.run_briefing_tick(at(7, 30, day=23))) == [222]
    assert len(channel_a.sent) == 2
    assert len(channel_b.sent) == 2


def test_run_briefing_tick_mixes_custom_time_with_legacy_default_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    channel_legacy = FakeChannel(channel_id=333)
    channel_custom = FakeChannel(channel_id=444)
    channels = {333: channel_legacy, 444: channel_custom}
    bot.get_channel = lambda cid: channels.get(cid)
    bot_module.write_briefing_config(
        {
            "guilds": {
                "1": {"channel_id": 333},  # hour/minute 없음 -> 기본 07:00
                "2": {"channel_id": 444, "hour": 6, "minute": 15},
            },
            "last_sent": {},
        },
        bot.briefing_config_path,
    )

    async def fake_fetch(moment=None, **kwargs):
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    assert asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 6, 15, tzinfo=bot_module.KST))
    ) == [444]
    assert asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST))
    ) == [333]
    assert len(channel_custom.sent) == 1
    assert len(channel_legacy.sent) == 1


def test_run_briefing_tick_sends_at_0700_kst_and_never_twice_same_day(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    channel = FakeChannel(channel_id=555)
    bot.get_channel = lambda cid: channel if cid == 555 else None
    bot_module.write_briefing_config(
        {"guilds": {"10": {"channel_id": 555}}, "last_sent": {}},
        bot.briefing_config_path,
    )
    data = _briefing_data_full()
    calls = []

    async def fake_fetch(moment=None, **kwargs):
        calls.append(moment)
        return data

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    before = datetime(2026, 12, 22, 6, 59, tzinfo=bot_module.KST)
    on_time = datetime(2026, 12, 22, 7, 0, 10, tzinfo=bot_module.KST)
    again = datetime(2026, 12, 22, 7, 2, 0, tzinfo=bot_module.KST)
    after_window = datetime(2026, 12, 22, 7, 6, 0, tzinfo=bot_module.KST)
    next_day = datetime(2026, 12, 23, 7, 0, 5, tzinfo=bot_module.KST)

    assert asyncio.run(bot.run_briefing_tick(before)) == []
    assert len(channel.sent) == 0
    assert calls == []

    assert asyncio.run(bot.run_briefing_tick(on_time)) == [555]
    assert len(channel.sent) == 1
    embed = channel.sent[0]["embed"]
    assert embed.title == "2026년 12월 22일 (화요일) 아침 브리핑"
    assert [field.name for field in embed.fields] == [
        "춘천 날씨",
        "미세먼지",
        "강원중학교 급식",
        "오늘 시간표 (1학년 2반)",
        "주요 뉴스",
    ]
    assert len(calls) == 1

    # 같은 날 다시 확인해도 중복 발송하지 않는다
    assert asyncio.run(bot.run_briefing_tick(again)) == []
    assert len(channel.sent) == 1
    assert len(calls) == 1
    # 시간 창이 지난 뒤에도 보내지 않는다
    assert asyncio.run(bot.run_briefing_tick(after_window)) == []
    assert len(channel.sent) == 1

    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["last_sent"] == {"555": "20261222"}

    # 다음 날에는 다시 보낸다
    assert asyncio.run(bot.run_briefing_tick(next_day)) == [555]
    assert len(channel.sent) == 2
    assert len(calls) == 2
    assert channel.sent[1]["embed"].title == "2026년 12월 23일 (수요일) 아침 브리핑"


def test_run_briefing_tick_converts_utc_0700_to_kst_and_uses_env_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "321")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    channel = FakeChannel(channel_id=321)
    bot.get_channel = lambda cid: channel if cid == 321 else None

    async def fake_fetch(moment=None, **kwargs):
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    # 2026-12-21 22:00 UTC == 2026-12-22 07:00 KST
    sent = asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc))
    )

    assert sent == [321]
    assert len(channel.sent) == 1
    assert channel.sent[0]["embed"].title == "2026년 12월 22일 (화요일) 아침 브리핑"
    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["last_sent"] == {"321": "20261222"}


def test_run_briefing_tick_sends_to_env_and_guild_channels_without_duplicates(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "777")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    env_channel = FakeChannel(channel_id=777)
    guild_channel = FakeChannel(channel_id=888)
    channels = {777: env_channel, 888: guild_channel}
    bot.get_channel = lambda cid: channels.get(cid)
    bot_module.write_briefing_config(
        {
            "guilds": {"1": {"channel_id": 888}, "2": {"channel_id": 777}},
            "last_sent": {},
        },
        bot.briefing_config_path,
    )

    async def fake_fetch(moment=None, **kwargs):
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    sent = asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST))
    )

    assert sent == [777, 888]
    assert len(env_channel.sent) == 1
    assert len(guild_channel.sent) == 1
    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["last_sent"] == {"777": "20261222", "888": "20261222"}


def test_run_briefing_tick_does_nothing_when_no_channels_configured(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    calls = []

    async def fake_fetch(moment=None, **kwargs):
        calls.append(moment)
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    assert asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST))
    ) == []
    assert calls == []


def test_run_briefing_tick_skips_missing_channel_without_fetching(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "900")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    bot.get_channel = lambda cid: None
    calls = []

    async def fake_fetch(moment=None, **kwargs):
        calls.append(moment)
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    assert asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST))
    ) == []
    assert calls == []
    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["last_sent"] == {}


def test_run_briefing_tick_falls_back_to_fetch_channel_when_cache_misses(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "900")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    fetched = FakeChannel(channel_id=900)
    resolved = []

    async def fake_fetch_channel(cid):
        resolved.append(cid)
        return fetched

    bot.get_channel = lambda cid: None
    bot.fetch_channel = fake_fetch_channel

    async def fake_fetch(moment=None, **kwargs):
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    sent = asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST))
    )

    assert sent == [900]
    assert resolved == [900]
    assert len(fetched.sent) == 1


def test_run_briefing_tick_retries_after_send_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _briefing_bot_with_tmp_config(tmp_path)
    failing = FakeChannel(channel_id=555)

    async def broken_send(*args, **kwargs):
        raise RuntimeError("send boom")

    failing.send = broken_send
    bot.get_channel = lambda cid: failing if cid == 555 else None
    bot_module.write_briefing_config(
        {"guilds": {"1": {"channel_id": 555}}, "last_sent": {}},
        bot.briefing_config_path,
    )

    async def fake_fetch(moment=None, **kwargs):
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    assert asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST))
    ) == []
    assert bot_module.read_briefing_config(bot.briefing_config_path)["last_sent"] == {}

    fixed = FakeChannel(channel_id=555)
    bot.get_channel = lambda cid: fixed if cid == 555 else None

    assert asyncio.run(
        bot.run_briefing_tick(datetime(2026, 12, 22, 7, 1, tzinfo=bot_module.KST))
    ) == [555]
    assert len(fixed.sent) == 1


def test_briefing_loop_repeats_ticks_at_interval(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHECK_INTERVAL_SECONDS", 0.01)
    bot = _briefing_bot_with_tmp_config(tmp_path)
    ticks = []

    async def fake_tick(now=None):
        ticks.append(now)
        return []

    monkeypatch.setattr(bot, "run_briefing_tick", fake_tick)

    async def run_briefly():
        task = asyncio.create_task(bot._briefing_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_briefly())

    assert len(ticks) >= 2


def test_start_briefing_scheduler_tracks_task_and_close_cancels_it(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BRIEFING_CHECK_INTERVAL_SECONDS", 60.0)
    bot = _briefing_bot_with_tmp_config(tmp_path)
    ticks = []

    async def fake_tick(now=None):
        ticks.append(now)
        return []

    monkeypatch.setattr(bot, "run_briefing_tick", fake_tick)

    async def scenario():
        bot.start_briefing_scheduler()
        task = bot._briefing_task
        assert task is not None
        assert task in bot._background_tasks
        bot.start_briefing_scheduler()
        assert bot._briefing_task is task
        await asyncio.sleep(0.02)
        await bot.close()
        await asyncio.sleep(0)
        return task

    task = asyncio.run(scenario())

    assert task.cancelled()
    assert len(ticks) >= 1


def test_setup_hook_starts_briefing_scheduler(tmp_path, monkeypatch):
    bot = _briefing_bot_with_tmp_config(tmp_path)
    called = []
    monkeypatch.setattr(bot, "record_startup_status", lambda *a, **k: None)
    monkeypatch.setattr(bot, "start_status_heartbeat", lambda: called.append("status"))
    monkeypatch.setattr(bot, "start_briefing_scheduler", lambda: called.append("briefing"))

    async def fake_start_dashboard():
        called.append("dashboard")
        return True

    monkeypatch.setattr(bot, "start_web_dashboard", fake_start_dashboard)
    monkeypatch.setattr(bot_module, "ensure_opus_loaded", lambda: True)
    monkeypatch.setattr(bot_module, "GUILD_ID_RAW", "")

    async def fake_sync(*args, **kwargs):
        return []

    monkeypatch.setattr(bot.tree, "sync", fake_sync)

    asyncio.run(bot.setup_hook())

    assert called == ["status", "briefing", "dashboard"]


def test_handle_briefing_sends_embed(monkeypatch):
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def fake_fetch():
        return _briefing_data_full()

    monkeypatch.setattr(bot_module, "fetch_briefing_data", fake_fetch)

    asyncio.run(bot.handle_briefing(ctx))

    assert ctx.defer_calls == 1
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title.endswith("아침 브리핑")
    assert [field.name for field in embed.fields] == [
        "춘천 날씨",
        "미세먼지",
        "강원중학교 급식",
        "오늘 시간표 (1학년 2반)",
        "주요 뉴스",
    ]


def test_handle_briefing_sends_error_message_when_fetch_raises(monkeypatch):
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def broken_fetch():
        raise RuntimeError("network down")

    monkeypatch.setattr(bot_module, "fetch_briefing_data", broken_fetch)

    asyncio.run(bot.handle_briefing(ctx))

    assert ctx.sent[-1][0][0] == bot_module.BRIEFING_GENERIC_ERROR_MESSAGE


def test_handle_briefing_set_sets_current_channel_and_persists(tmp_path):
    bot = _briefing_bot_with_tmp_config(tmp_path)
    guild = FakeGuild(4242, FakeVoiceClient())
    channel = FakeChannel(channel_id=777)
    ctx = FakeContext(guild, channel=channel)

    asyncio.run(bot.handle_briefing_config(ctx, None))

    message = ctx.sent[-1][0][0]
    assert "오전 7시 00분" in message
    assert "설정됐어요" in message
    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["guilds"] == {
        "4242": {"channel_id": 777, "hour": 7, "minute": 0}
    }

    # 채널을 바꿔 다시 설정하면 새 채널로 덮어쓴다
    other_channel = FakeChannel(channel_id=888)
    other_ctx = FakeContext(guild, channel=other_channel)
    asyncio.run(bot.handle_briefing_config(other_ctx, "on"))
    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["guilds"] == {
        "4242": {"channel_id": 888, "hour": 7, "minute": 0}
    }


def test_handle_briefing_config_parses_and_persists_custom_times(tmp_path):
    bot = _briefing_bot_with_tmp_config(tmp_path)
    guild = FakeGuild(4242, FakeVoiceClient())
    channel = FakeChannel(channel_id=777)

    cases = [
        ("6시", 6, 0, "오전 6시 00분"),
        ("6시 30분", 6, 30, "오전 6시 30분"),
        ("6시30분", 6, 30, "오전 6시 30분"),
        ("07:20", 7, 20, "오전 7시 20분"),
        ("오후 1시", 13, 0, "오후 1시 00분"),
        ("13시", 13, 0, "오후 1시 00분"),
        ("오후 12시 30분", 12, 30, "오후 12시 30분"),
    ]
    for option, hour, minute, label in cases:
        ctx = FakeContext(guild, channel=channel)
        asyncio.run(bot.handle_briefing_config(ctx, option, now=datetime(2026, 12, 22, 1, 0, tzinfo=bot_module.KST)))
        message = ctx.sent[-1][0][0]
        assert f"매일 **{label}** 아침 브리핑이 설정됐어요" in message
        saved = bot_module.read_briefing_config(bot.briefing_config_path)
        assert saved["guilds"]["4242"] == {
            "channel_id": 777,
            "hour": hour,
            "minute": minute,
        }


def test_handle_briefing_config_explains_today_status_for_new_time(tmp_path):
    bot = _briefing_bot_with_tmp_config(tmp_path)
    guild = FakeGuild(4242, FakeVoiceClient())
    channel = FakeChannel(channel_id=777)
    before_six = datetime(2026, 12, 22, 5, 0, tzinfo=bot_module.KST)
    after_six = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)

    # 아직 새 시각 전이면 오늘부터 적용된다고 안내
    ctx = FakeContext(guild, channel=channel)
    asyncio.run(bot.handle_briefing_config(ctx, "6시", now=before_six))
    assert "오늘 오전 6시 00분부터 적용돼요" in ctx.sent[-1][0][0]

    # 이미 지난 시각이면 내일부터라고 안내
    ctx = FakeContext(guild, channel=channel)
    asyncio.run(bot.handle_briefing_config(ctx, "6시", now=after_six))
    assert "이미 지나서 내일부터" in ctx.sent[-1][0][0]

    # 오늘 이미 보낸 채널이면 중복 발송하지 않고 내일부터라고 안내
    bot_module.write_briefing_config(
        {
            "guilds": {"4242": {"channel_id": 777, "hour": 7, "minute": 0}},
            "last_sent": {"777": "20261222"},
        },
        bot.briefing_config_path,
    )
    ctx = FakeContext(guild, channel=channel)
    asyncio.run(bot.handle_briefing_config(ctx, "9시", now=after_six))
    message = ctx.sent[-1][0][0]
    assert "매일 **오전 9시 00분**" in message
    assert "오늘 브리핑은 이미 보냈어요" in message
    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["last_sent"] == {"777": "20261222"}


@pytest.mark.parametrize(
    "content,expected",
    [
        ("?브리핑 설정 6시", (6, 0)),
        ("?브리핑 설정 6시 30분", (6, 30)),
        ("?브리핑설정 6시", (6, 0)),
        ("?브리핑설정 6시 30분", (6, 30)),
        ("?브리핑설정 6시30분", (6, 30)),
        ("?브리핑설정 07:20", (7, 20)),
        ("?브리핑설정 오후 2시", (14, 0)),
        ("?브리핑설정 13시", (13, 0)),
        ("?브리핑설정", (7, 0)),
        ("?브리핑 설정", (7, 0)),
    ],
)
def test_briefing_config_prefix_commands_persist_custom_time(
    tmp_path, registered_bot, monkeypatch, content, expected
):
    config_path = str(tmp_path / ".briefing_config.json")
    monkeypatch.setattr(registered_bot, "briefing_config_path", config_path)

    async def fake_safe_send(ctx, content=None, **kwargs):
        ctx.channel.sent.append({"content": content, **kwargs})

    monkeypatch.setattr(bot_module, "safe_send", fake_safe_send)
    message = _make_prefix_message(content)
    message.guild = FakeGuild(4242, FakeVoiceClient())
    message.channel = FakeChannel(channel_id=777)

    ctx = asyncio.run(registered_bot.get_context(message))
    assert ctx.valid
    asyncio.run(registered_bot.invoke(ctx))

    saved = bot_module.read_briefing_config(config_path)
    assert saved["guilds"] == {
        "4242": {
            "channel_id": 777,
            "hour": expected[0],
            "minute": expected[1],
        }
    }
    assert "아침 브리핑이 설정됐어요" in message.channel.sent[-1]["content"]


def test_briefing_set_with_space_syntax_off_and_invalid(
    tmp_path, registered_bot, monkeypatch
):
    config_path = str(tmp_path / ".briefing_config.json")
    monkeypatch.setattr(registered_bot, "briefing_config_path", config_path)

    async def fake_safe_send(ctx, content=None, **kwargs):
        ctx.channel.sent.append({"content": content, **kwargs})

    monkeypatch.setattr(bot_module, "safe_send", fake_safe_send)
    bot_module.write_briefing_config(
        {"guilds": {"4242": {"channel_id": 777, "hour": 6, "minute": 30}}, "last_sent": {}},
        config_path,
    )

    message = _make_prefix_message("?브리핑 설정 해제")
    message.guild = FakeGuild(4242, FakeVoiceClient())
    message.channel = FakeChannel(channel_id=777)
    ctx = asyncio.run(registered_bot.get_context(message))
    assert ctx.valid
    asyncio.run(registered_bot.invoke(ctx))
    assert bot_module.read_briefing_config(config_path)["guilds"] == {}
    assert "해제" in message.channel.sent[-1]["content"]

    message = _make_prefix_message("?브리핑 설정 99시")
    message.guild = FakeGuild(4242, FakeVoiceClient())
    message.channel = FakeChannel(channel_id=777)
    ctx = asyncio.run(registered_bot.get_context(message))
    assert ctx.valid
    asyncio.run(registered_bot.invoke(ctx))
    text = message.channel.sent[-1]["content"]
    assert "시간을 이해하지 못했어요" in text
    assert "?브리핑설정 6시" in text
    assert "?브리핑설정 해제" in text


def test_handle_briefing_set_off_removes_guild_setting(tmp_path):
    bot = _briefing_bot_with_tmp_config(tmp_path)
    bot_module.write_briefing_config(
        {
            "guilds": {"4242": {"channel_id": 777}},
            "last_sent": {"777": "20261222"},
        },
        bot.briefing_config_path,
    )
    guild = FakeGuild(4242, FakeVoiceClient())
    channel = FakeChannel(channel_id=777)

    ctx = FakeContext(guild, channel=channel)
    asyncio.run(bot.handle_briefing_config(ctx, "해제"))

    assert "해제" in ctx.sent[-1][0][0]
    saved = bot_module.read_briefing_config(bot.briefing_config_path)
    assert saved["guilds"] == {}
    assert saved["last_sent"] == {"777": "20261222"}

    # 이미 설정이 없을 때 다시 해제하면 안내만 하고 끝난다
    again_ctx = FakeContext(guild, channel=channel)
    asyncio.run(bot.handle_briefing_config(again_ctx, "off"))
    assert "설정되어 있지 않아요" in again_ctx.sent[-1][0][0]


def test_handle_briefing_set_requires_guild_and_validates_argument(tmp_path):
    bot = _briefing_bot_with_tmp_config(tmp_path)

    dm_ctx = FakeContext(None, channel=FakeChannel())
    asyncio.run(bot.handle_briefing_config(dm_ctx, None))
    assert "서버" in dm_ctx.sent[-1][0][0]

    guild = FakeGuild(4242, FakeVoiceClient())
    for bad in ["이상한값", "25시", "6시 60분", "6:60", "오후 25시", "-1시"]:
        ctx = FakeContext(guild, channel=FakeChannel())
        asyncio.run(bot.handle_briefing_config(ctx, bad))
        message = ctx.sent[-1][0][0]
        assert "시간을 이해하지 못했어요" in message
        assert "?브리핑설정 6시" in message
        assert "?브리핑설정 6시 30분" in message
        assert "?브리핑설정 07:20" in message
        assert "?브리핑설정 해제" in message
    assert not Path(bot.briefing_config_path).exists()


def test_help_embed_lists_briefing_commands_without_description_or_footer():
    ctx = FakeContext(FakeGuild(98, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert fields["?브리핑"] == "오늘의 춘천 날씨·미세먼지·강원중 급식 보기 (아침브리핑, 날씨)"
    assert fields["?브리핑설정 [시간|해제]"] == (
        "매일 지정한 시각 자동 브리핑 (예: 6시, 7시 30분 · 브리핑채널)"
    )
    assert fields["?급식"] == "강원중학교 오늘 급식만 확인 (점심, 메뉴)"
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert all(name.startswith("?") for name in fields)
    assert not _contains_emoji(fields["?급식"])
    assert not _contains_emoji(fields["?브리핑"])


def test_readme_env_and_gitignore_document_briefing_feature():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "/브리핑" in readme
    assert "?브리핑" in readme
    assert "?아침브리핑" in readme
    assert "?급식" in readme
    assert "?날씨" in readme
    assert "?브리핑설정" in readme
    assert "?브리핑채널" in readme
    assert "?브리핑설정 6시" in readme
    assert "?브리핑 설정 6시 30분" in readme
    assert "?브리핑설정 07:20" in readme
    assert "?브리핑설정 해제" in readme
    assert "07:00" in readme
    assert ".briefing_config.json" in readme
    assert "BRIEFING_CHANNEL_ID" in readme

    gitignore_lines = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".briefing_config.json" in gitignore_lines

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in (
        "BRIEFING_CHANNEL_ID",
        "BRIEFING_HOUR",
        "BRIEFING_MINUTE",
        "WEATHER_CITY_NAME",
        "NEIS_OFFICE_CODE",
        "NEIS_SCHOOL_CODE",
    ):
        assert key in env_example


# ---------------------------------------------------------------------------
# 10) 급식 전용 명령 (?급식 / /급식) — 강원중학교 오늘 급식만
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "content,expected_with",
    [
        ("?급식", "급식"),
        ("?점심", "점심"),
        ("?메뉴", "메뉴"),
    ],
)
def test_meal_prefix_commands_are_recognized(registered_bot, content, expected_with):
    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))

    assert ctx.valid
    assert ctx.command.name == "급식"
    assert ctx.invoked_with == expected_with


def test_meal_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("급식")

    assert command is not None
    assert command.name == "급식"
    assert set(command.aliases) == {"점심", "메뉴"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "급식"
    assert list(command.app_command.parameters) == []
    # 슬래시 명령 `/급식`으로도 등록된다
    assert registered_bot.tree.get_command("급식") is not None

    # 브리핑 별칭에서는 급식이 빠졌다
    briefing = registered_bot.get_command("브리핑")
    assert briefing is not None
    assert "급식" not in briefing.aliases

    called = []

    async def fake_handle_meal(context):
        called.append(context)

    monkeypatch.setattr(registered_bot, "handle_meal", fake_handle_meal)

    for content in ["?급식", "?점심", "?메뉴"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "급식"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] is ctx
    assert len(called) == 3


def test_fetch_neis_meal_returns_today_lunch_menu_from_neis(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    meal_url = bot_module.build_meal_url("20261222")
    sessions = _patch_fake_session(
        monkeypatch,
        {meal_url: (200, json.dumps(_briefing_meal_payload(), ensure_ascii=False))},
    )

    menu = asyncio.run(bot_module.fetch_neis_meal(moment))

    assert menu == [
        "찰보리밥",
        "한우샤브샤브",
        "물미역오이초무침",
        "해물볶음우동",
        "감귤(생과)",
    ]
    # NEIS 급식 API만 호출한다 (날씨·미세먼지·뉴스 요청 없음)
    assert sessions[0].requested_urls == [meal_url]
    assert sessions[0].closed is True


def test_fetch_neis_meal_uses_kst_date_for_utc_and_naive_times(monkeypatch):
    # 2026-12-21 22:30 UTC == 2026-12-22 07:30 KST
    meal_url = bot_module.build_meal_url("20261222")
    sessions = _patch_fake_session(
        monkeypatch,
        {meal_url: (200, json.dumps(_briefing_meal_payload(), ensure_ascii=False))},
    )

    menu = asyncio.run(
        bot_module.fetch_neis_meal(datetime(2026, 12, 21, 22, 30, tzinfo=timezone.utc))
    )

    assert menu is not None
    assert sessions[0].requested_urls == [meal_url]
    assert "MLSV_YMD=20261222" in sessions[0].requested_urls[0]


def test_fetch_neis_meal_returns_none_when_no_meal_registered(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    meal_url = bot_module.build_meal_url("20261222")
    payload = {"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}
    _patch_fake_session(
        monkeypatch, {meal_url: (200, json.dumps(payload, ensure_ascii=False))}
    )

    assert asyncio.run(bot_module.fetch_neis_meal(moment)) is None


@pytest.mark.parametrize(
    "response",
    [
        (500, "server error"),
        aiohttp.ClientError("down"),
        (200, "not json"),
        (200, json.dumps({"RESULT": {"CODE": "ERROR-600", "MESSAGE": "오류"}})),
    ],
)
def test_fetch_neis_meal_raises_meal_error_on_request_failure(monkeypatch, response):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    meal_url = bot_module.build_meal_url("20261222")
    _patch_fake_session(monkeypatch, {meal_url: response})

    with pytest.raises(bot_module.MealError) as excinfo:
        asyncio.run(bot_module.fetch_neis_meal(moment))

    assert str(excinfo.value) == "급식 정보를 불러오지 못했어요."


@pytest.mark.parametrize(
    "item",
    [
        "돈까스",
        "해물볶음우동",
        "고구마맛탕",
        "한우샤브샤브",
        "치킨",
        "떡볶이",
        "치즈돈까스",
        "닭강정",
        "떡갈비",
        "소시지",
        "스파게티",
        "피자",
        "라면",
        "브라우니",
        "아이스크림",
        "딸기우유",
        "초코우유",
        "볶음밥",
        "카레라이스",
    ],
)
def test_highlight_favorite_meal_item_marks_tasty_items_with_star(item):
    assert bot_module.highlight_favorite_meal_item(item) == f"★ **{item}**"
    assert bot_module.is_favorite_meal_item(item) is True


@pytest.mark.parametrize(
    "item",
    [
        "보쌈김치",
        "배추김치",
        "흰우유",
        "우유",
        "두유",
        "찰보리밥",
        "잡곡밥",
        "물미역오이초무침",
        "시금치나물",
        "미역국",
        "된장국",
        "깍두기",
    ],
)
def test_highlight_favorite_meal_item_leaves_plain_items_unmarked(item):
    assert bot_module.highlight_favorite_meal_item(item) == item
    assert bot_module.is_favorite_meal_item(item) is False


def test_format_meal_lines_joins_and_highlights_favorite_items():
    menu = [
        "찰보리밥",
        "돈까스",
        "해물볶음우동",
        "고구마맛탕",
        "한우샤브샤브",
        "치킨",
        "떡볶이",
    ]

    assert bot_module.format_meal_lines(menu) == (
        "찰보리밥\n"
        "★ **돈까스**\n"
        "★ **해물볶음우동**\n"
        "★ **고구마맛탕**\n"
        "★ **한우샤브샤브**\n"
        "★ **치킨**\n"
        "★ **떡볶이**"
    )
    assert bot_module.format_meal_lines([]) == ""
    assert bot_module.format_meal_lines(None) == ""


def test_build_meal_embed_is_clean_no_emoji_and_only_has_meal(monkeypatch):
    monkeypatch.setattr(bot_module, "SCHOOL_NAME", "강원중학교")
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    menu = bot_module.parse_meal_payload(_briefing_meal_payload())

    embed = bot_module.build_meal_embed(menu, moment)

    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 급식"
    assert embed.description == (
        "찰보리밥\n"
        "★ **한우샤브샤브**\n"
        "물미역오이초무침\n"
        "★ **해물볶음우동**\n"
        "감귤(생과)"
    )
    # 날씨·미세먼지·뉴스 필드 없이 급식 메뉴만 담는다
    assert embed.fields == []
    assert getattr(embed.footer, "text", None) in (None, "")
    assert not _contains_emoji(f"{embed.title}\n{embed.description}")
    assert "★ **" in embed.description


def test_build_meal_embed_shows_no_meal_message_for_info_200():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    menu = bot_module.parse_meal_payload(
        {"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}
    )

    embed = bot_module.build_meal_embed(menu, moment)

    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 급식"
    assert embed.description == "오늘은 등록된 급식이 없어요. (주말·방학·휴교일)"
    assert embed.fields == []


def test_build_meal_embed_shows_error_message_on_failure():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)

    embed = bot_module.build_meal_embed(None, moment, failed=True)

    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 급식"
    assert embed.description == "급식 정보를 불러오지 못했어요."
    assert embed.fields == []


def test_build_meal_embed_uses_school_name_and_kst_date(monkeypatch):
    monkeypatch.setattr(bot_module, "SCHOOL_NAME", "테스트중학교")

    embed = bot_module.build_meal_embed(
        ["찰보리밥", "돈까스"],
        datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc),
    )

    assert embed.title == "2026년 12월 22일 (화요일) 테스트중학교 급식"
    assert embed.description == "찰보리밥\n★ **돈까스**"


def test_handle_meal_sends_only_meal_embed(monkeypatch):
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def fake_fetch(moment=None, **kwargs):
        return ["찰보리밥", "돈까스", "해물볶음우동"]

    monkeypatch.setattr(bot_module, "fetch_neis_meal", fake_fetch)

    asyncio.run(bot.handle_meal(ctx))

    assert ctx.defer_calls == 1
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title.endswith("강원중학교 급식")
    assert embed.description == "찰보리밥\n★ **돈까스**\n★ **해물볶음우동**"
    assert embed.fields == []
    assert embed.color is not None


def test_handle_meal_sends_no_meal_message_for_info_200(monkeypatch):
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def fake_fetch(moment=None, **kwargs):
        return None

    monkeypatch.setattr(bot_module, "fetch_neis_meal", fake_fetch)

    asyncio.run(bot.handle_meal(ctx))

    assert ctx.defer_calls == 1
    embed = ctx.sent[-1][1]["embed"]
    assert embed.description == "오늘은 등록된 급식이 없어요. (주말·방학·휴교일)"
    assert embed.fields == []


@pytest.mark.parametrize(
    "exc",
    [
        bot_module.MealError(bot_module.MEAL_ERROR_MESSAGE),
        RuntimeError("network down"),
    ],
)
def test_handle_meal_sends_error_embed_when_fetch_fails(monkeypatch, exc):
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def broken_fetch(moment=None, **kwargs):
        raise exc

    monkeypatch.setattr(bot_module, "fetch_neis_meal", broken_fetch)

    asyncio.run(bot.handle_meal(ctx))

    assert ctx.defer_calls == 1
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title.endswith("강원중학교 급식")
    assert embed.description == "급식 정보를 불러오지 못했어요."
    assert embed.fields == []


def test_briefing_meal_field_uses_shared_favorite_highlighting():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    data = _briefing_data_full()
    data.meal_menu = ["찰보리밥", "돈까스", "보쌈김치", "고구마맛탕"]

    embed = bot_module.build_briefing_embed(data, moment)

    meal_field = _embed_fields(embed)["강원중학교 급식"]
    assert meal_field == (
        "찰보리밥\n★ **돈까스**\n보쌈김치\n★ **고구마맛탕**"
    )
    assert meal_field == bot_module.format_meal_lines(data.meal_menu)
    assert not _contains_emoji(meal_field)


def test_readme_documents_dedicated_meal_command_separately_from_briefing():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    briefing_row = next(
        line for line in readme.splitlines() if line.startswith("| `/브리핑`")
    )
    meal_row = next(
        line for line in readme.splitlines() if line.startswith("| `/급식`")
    )

    assert "`?급식`" not in briefing_row
    assert "`?아침브리핑`" in briefing_row
    assert "`?날씨`" in briefing_row
    assert "`/급식`" in meal_row
    assert "`?급식`" in meal_row
    assert "`?점심`" in meal_row
    assert "`?메뉴`" in meal_row
    assert "강원중학교 오늘 급식만 확인" in meal_row
    assert "SCHOOL_NAME" in readme

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "SCHOOL_NAME" in env_example


# ---------------------------------------------------------------------------
# 11) 시간표 (?시간표 / /시간표) — 강원중학교 오늘·어제·내일 시간표
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "content,expected_with",
    [
        ("?시간표", "시간표"),
        ("?수업", "수업"),
        ("?시간표 내일", "시간표"),
        ("?시간표 어제", "시간표"),
    ],
)
def test_timetable_prefix_commands_are_recognized(registered_bot, content, expected_with):
    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))

    assert ctx.valid
    assert ctx.command.name == "시간표"
    assert ctx.invoked_with == expected_with


def test_timetable_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("시간표")

    assert command is not None
    assert command.name == "시간표"
    assert set(command.aliases) == {"수업"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "시간표"
    params = list(command.app_command.parameters)
    assert [param.name for param in params] == ["option"]
    assert params[0].required is False
    # 슬래시 명령 `/시간표`으로도 등록된다
    assert registered_bot.tree.get_command("시간표") is not None

    called = []

    async def fake_handle_timetable(context, option="", **kwargs):
        called.append(option)

    monkeypatch.setattr(registered_bot, "handle_timetable", fake_handle_timetable)

    for content, expected_option in [
        ("?시간표", ""),
        ("?수업", ""),
        ("?시간표 내일", "내일"),
        ("?시간표 어제", "어제"),
    ]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "시간표"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] == expected_option
    assert len(called) == 4


@pytest.mark.parametrize(
    "option,expected_offset",
    [
        (None, 0),
        ("", 0),
        ("   ", 0),
        ("오늘", 0),
        ("어제", -1),
        (" 어제 ", -1),
        ("시간표 어제", -1),
        ("내일", 1),
        (" 내일 ", 1),
        ("어제 내일", 1),
    ],
)
def test_parse_timetable_day_offset_handles_today_yesterday_and_tomorrow(
    option, expected_offset
):
    assert bot_module.parse_timetable_day_offset(option) == expected_offset


def test_build_timetable_url_uses_env_defaults_and_overrides(monkeypatch):
    url = bot_module.build_timetable_url("20261222")
    assert url.startswith("https://kschoolinfo.com/api/v1/timetable?")
    assert "eduCode=K10" in url
    assert "schoolCode=7812108" in url
    assert "grade=1" in url
    assert "class=2" in url
    assert "date=20261222" in url

    monkeypatch.setattr(bot_module, "NEIS_OFFICE_CODE", "B10")
    monkeypatch.setattr(bot_module, "NEIS_SCHOOL_CODE", "1234567")
    monkeypatch.setattr(bot_module, "SCHOOL_GRADE", "2")
    monkeypatch.setattr(bot_module, "SCHOOL_CLASS", "3")
    overridden = bot_module.build_timetable_url("20261223")
    assert "eduCode=B10" in overridden
    assert "schoolCode=1234567" in overridden
    assert "grade=2" in overridden
    assert "class=3" in overridden
    assert "date=20261223" in overridden


def test_build_neis_timetable_url_includes_key_only_when_set(monkeypatch):
    monkeypatch.setattr(bot_module, "NEIS_API_KEY", "")
    url = bot_module.build_neis_timetable_url("20261222")
    assert url.startswith("https://open.neis.go.kr/hub/misTimetable?")
    assert "Type=json" in url
    assert "pIndex=1" in url
    assert "pSize=20" in url
    assert "ATPT_OFCDC_SC_CODE=K10" in url
    assert "SD_SCHUL_CODE=7812108" in url
    assert "AY=2026" in url
    assert "ALL_TI_YMD=20261222" in url
    assert "GRADE=1" in url
    assert "CLASS_NM=2" in url
    assert "KEY=" not in url

    monkeypatch.setattr(bot_module, "NEIS_API_KEY", "test-key")
    with_key = bot_module.build_neis_timetable_url("20261222")
    assert "KEY=test-key" in with_key

    direct = bot_module.build_neis_timetable_url(
        "20261223", office_code="C10", school_code="9999999", grade="2", class_nm="4", api_key=""
    )
    assert "ATPT_OFCDC_SC_CODE=C10" in direct
    assert "SD_SCHUL_CODE=9999999" in direct
    assert "GRADE=2" in direct
    assert "CLASS_NM=4" in direct
    assert "KEY=" not in direct


def test_parse_kschoolinfo_timetable_sorts_and_filters_placeholders():
    payload = {
        "ok": True,
        "data": [
            {"period": 3, "subject": "국어", "classroom": None},
            {"period": 1, "subject": "(자)주제선택활동", "classroom": None},
            {"period": 2, "subject": "  수학  ", "classroom": None},
            {"period": 4, "subject": "", "classroom": None},
            {"period": 5, "subject": None, "classroom": None},
            {"period": 6, "subject": "토요휴업일", "classroom": None},
            {"period": 7, "subject": "재량휴업일", "classroom": None},
            {"period": "x", "subject": "체육", "classroom": None},
        ],
    }

    assert bot_module.parse_kschoolinfo_timetable(payload) == [
        (1, "(자)주제선택활동"),
        (2, "수학"),
        (3, "국어"),
    ]


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"ok": False, "error": "not found"},
        {"ok": True, "data": None},
        {"ok": True, "data": "nope"},
    ],
)
def test_parse_kschoolinfo_timetable_returns_empty_for_bad_payload(payload):
    assert bot_module.parse_kschoolinfo_timetable(payload) == []


def test_parse_kschoolinfo_timetable_treats_weekend_placeholder_as_empty():
    payload = {
        "ok": True,
        "data": [
            {"period": 1, "subject": "토요휴업일", "classroom": None},
            {"period": 2, "subject": "토요휴업일", "classroom": None},
        ],
    }
    assert bot_module.parse_kschoolinfo_timetable(payload) == []


def test_parse_neis_timetable_extracts_period_and_subject_sorted():
    payload = {
        "misTimetable": [
            {
                "head": [
                    {"list_total_count": 5},
                    {"RESULT": {"CODE": "INFO-000", "MESSAGE": "정상 처리되었습니다."}},
                ]
            },
            {
                "row": [
                    {"PERIO": "3", "ITRT_CNTNT": "국어"},
                    {"PERIO": "1", "ITRT_CNTNT": "(자)주제선택활동"},
                    {"PERIO": "2", "ITRT_CNTNT": "수학"},
                    {"PERIO": "4", "ITRT_CNTNT": " "},
                    {"PERIO": "5", "ITRT_CNTNT": "토요휴업일"},
                ]
            },
        ]
    }

    assert bot_module.parse_neis_timetable(payload) == [
        (1, "(자)주제선택활동"),
        (2, "수학"),
        (3, "국어"),
    ]


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}},
        {"misTimetable": []},
        {"misTimetable": [{"head": []}, {"row": []}]},
    ],
)
def test_parse_neis_timetable_returns_empty_for_no_schedule_or_bad_payload(payload):
    assert bot_module.parse_neis_timetable(payload) == []


def test_format_timetable_lines_joins_strips_blank_and_includes_classroom():
    entries = [
        (1, "(자)주제선택활동"),
        (2, "  "),
        (3, "수학", "과학실"),
        (4, "체육", None),
        None,
    ]

    assert bot_module.format_timetable_lines(entries) == (
        "1교시 (자)주제선택활동\n"
        "3교시 수학 (과학실)\n"
        "4교시 체육"
    )
    assert bot_module.format_timetable_lines([]) == ""
    assert bot_module.format_timetable_lines(None) == ""


def test_fetch_timetable_uses_kschoolinfo_first_with_kst_date(monkeypatch):
    # 2026-12-21 22:30 UTC == 2026-12-22 07:30 KST
    moment = datetime(2026, 12, 21, 22, 30, tzinfo=timezone.utc)
    timetable_url = bot_module.build_timetable_url("20261222")
    neis_url = bot_module.build_neis_timetable_url("20261222")
    sessions = _patch_fake_session(
        monkeypatch,
        {
            timetable_url: (200, json.dumps(_briefing_timetable_payload(), ensure_ascii=False)),
            neis_url: (200, json.dumps(_briefing_neis_timetable_payload(), ensure_ascii=False)),
        },
    )

    entries = asyncio.run(bot_module.fetch_timetable(moment))

    assert entries == [
        (1, "(자)주제선택활동"),
        (2, "수학"),
        (3, "국어"),
        (4, "과학"),
        (5, "(창)동아리활동"),
        (6, "체육"),
        (7, "체육"),
    ]
    assert sessions[0].requested_urls == [timetable_url]
    assert "date=20261222" in sessions[0].requested_urls[0]
    assert sessions[0].closed is True
    # 1차가 성공하면 NEIS 대체 조회는 하지 않는다
    assert len(sessions) == 1


@pytest.mark.parametrize(
    "primary_response",
    [
        (500, "server error"),
        (200, "not json"),
        (200, json.dumps({"ok": False, "error": "not found"})),
        aiohttp.ClientError("down"),
        asyncio.TimeoutError(),
    ],
)
def test_fetch_timetable_falls_back_to_neis_when_kschoolinfo_fails(monkeypatch, primary_response):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    timetable_url = bot_module.build_timetable_url("20261222")
    neis_url = bot_module.build_neis_timetable_url("20261222")
    sessions = _patch_fake_session(
        monkeypatch,
        {
            timetable_url: primary_response,
            neis_url: (200, json.dumps(_briefing_neis_timetable_payload(), ensure_ascii=False)),
        },
    )

    entries = asyncio.run(bot_module.fetch_timetable(moment))

    assert entries[0] == (1, "(자)주제선택활동")
    assert len(entries) == 7
    assert sessions[0].requested_urls == [timetable_url]
    assert sessions[1].requested_urls == [neis_url]


def test_fetch_timetable_returns_empty_for_holiday_or_empty_schedule(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    timetable_url = bot_module.build_timetable_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            timetable_url: (
                200,
                json.dumps({"ok": True, "data": [], "meta": {"count": 0}}),
            )
        },
    )

    assert asyncio.run(bot_module.fetch_timetable(moment)) == []


def test_fetch_timetable_returns_empty_for_saturday_placeholder(monkeypatch):
    moment = datetime(2026, 12, 19, 9, 0, tzinfo=bot_module.KST)
    timetable_url = bot_module.build_timetable_url("20261219")
    saturday_payload = {
        "ok": True,
        "data": [
            {"period": 1, "subject": "토요휴업일", "classroom": None},
            {"period": 2, "subject": "토요휴업일", "classroom": None},
        ],
    }
    _patch_fake_session(
        monkeypatch,
        {timetable_url: (200, json.dumps(saturday_payload, ensure_ascii=False))},
    )

    assert asyncio.run(bot_module.fetch_timetable(moment)) == []


@pytest.mark.parametrize(
    "neis_response",
    [
        (500, "server error"),
        (200, "not json"),
        (200, json.dumps({"RESULT": {"CODE": "ERROR-600", "MESSAGE": "오류"}})),
        aiohttp.ClientError("down"),
    ],
)
def test_fetch_timetable_raises_timetable_error_when_both_sources_fail(monkeypatch, neis_response):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    timetable_url = bot_module.build_timetable_url("20261222")
    neis_url = bot_module.build_neis_timetable_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            timetable_url: (503, "unavailable"),
            neis_url: neis_response,
        },
    )

    with pytest.raises(bot_module.TimetableError) as excinfo:
        asyncio.run(bot_module.fetch_timetable(moment))

    assert str(excinfo.value) == "시간표를 불러오지 못했어요."


def test_fetch_timetable_neis_info_200_is_empty_not_error(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    timetable_url = bot_module.build_timetable_url("20261222")
    neis_url = bot_module.build_neis_timetable_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            timetable_url: (500, "server error"),
            neis_url: (
                200,
                json.dumps({"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}}),
            ),
        },
    )

    assert asyncio.run(bot_module.fetch_timetable(moment)) == []


def test_build_timetable_embed_is_clean_no_emoji_and_only_has_timetable(monkeypatch):
    monkeypatch.setattr(bot_module, "SCHOOL_NAME", "강원중학교")
    monkeypatch.setattr(bot_module, "SCHOOL_GRADE", "1")
    monkeypatch.setattr(bot_module, "SCHOOL_CLASS", "2")
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    entries = bot_module.parse_kschoolinfo_timetable(_briefing_timetable_payload())

    embed = bot_module.build_timetable_embed(entries, moment)

    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == (
        "1교시 (자)주제선택활동\n"
        "2교시 수학\n"
        "3교시 국어\n"
        "4교시 과학\n"
        "5교시 (창)동아리활동\n"
        "6교시 체육\n"
        "7교시 체육"
    )
    assert embed.fields == []
    assert getattr(embed.footer, "text", None) in (None, "")
    assert not _contains_emoji(f"{embed.title}\n{embed.description}")


def test_build_timetable_embed_shows_empty_message():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)

    embed = bot_module.build_timetable_embed([], moment)

    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "등록된 시간표가 없어요. (주말·방학·휴교일)"
    assert embed.fields == []


def test_build_timetable_embed_shows_error_message_on_failure():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)

    embed = bot_module.build_timetable_embed(None, moment, failed=True)

    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "시간표를 불러오지 못했어요."
    assert embed.fields == []


def test_build_timetable_embed_uses_school_grade_class_env_and_kst_date(monkeypatch):
    monkeypatch.setattr(bot_module, "SCHOOL_NAME", "테스트중학교")
    monkeypatch.setattr(bot_module, "SCHOOL_GRADE", "2")
    monkeypatch.setattr(bot_module, "SCHOOL_CLASS", "3")

    embed = bot_module.build_timetable_embed(
        [(1, "수학")],
        datetime(2026, 12, 21, 22, 0, tzinfo=timezone.utc),
    )

    assert embed.title == "2026년 12월 22일 (화요일) 테스트중학교 2학년 3반 시간표"
    assert embed.description == "1교시 수학"


def _patch_fixed_kst(monkeypatch, fixed):
    real_to_kst = bot_module.to_kst
    monkeypatch.setattr(
        bot_module,
        "to_kst",
        lambda moment=None: fixed if moment is None else real_to_kst(moment),
    )


def test_handle_timetable_sends_today_timetable(monkeypatch):
    fixed = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())
    seen = []

    async def fake_fetch(moment=None, **kwargs):
        seen.append(moment)
        return [(1, "(자)주제선택활동"), (2, "수학")]

    monkeypatch.setattr(bot_module, "fetch_timetable", fake_fetch)

    asyncio.run(bot.handle_timetable(ctx, ""))

    assert ctx.defer_calls == 1
    embed = ctx.sent[-1][1]["embed"]
    assert seen and seen[0].date().isoformat() == "2026-12-22"
    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "1교시 (자)주제선택활동\n2교시 수학"
    assert embed.fields == []
    assert embed.color is not None


def test_handle_timetable_sends_tomorrow_timetable_for_naeil(monkeypatch):
    fixed = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())
    seen = []

    async def fake_fetch(moment=None, **kwargs):
        seen.append(moment)
        return [(1, "보건"), (2, "체육")]

    monkeypatch.setattr(bot_module, "fetch_timetable", fake_fetch)

    asyncio.run(bot.handle_timetable(ctx, "내일"))

    assert ctx.defer_calls == 1
    assert seen and seen[0].date().isoformat() == "2026-12-23"
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "2026년 12월 23일 (수요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "1교시 보건\n2교시 체육"
    assert embed.fields == []


def test_handle_timetable_sends_yesterday_timetable_for_eoje(monkeypatch):
    fixed = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())
    seen = []

    async def fake_fetch(moment=None, **kwargs):
        seen.append(moment)
        return [(1, "수학"), (2, "국어")]

    monkeypatch.setattr(bot_module, "fetch_timetable", fake_fetch)

    asyncio.run(bot.handle_timetable(ctx, "어제"))

    assert ctx.defer_calls == 1
    assert seen and seen[0].date().isoformat() == "2026-12-21"
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "2026년 12월 21일 (월요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "1교시 수학\n2교시 국어"
    assert embed.fields == []


def test_handle_timetable_yesterday_crosses_month_boundary(monkeypatch):
    fixed = datetime(2027, 1, 1, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())
    seen = []

    async def fake_fetch(moment=None, **kwargs):
        seen.append(moment)
        return [(1, "체육")]

    monkeypatch.setattr(bot_module, "fetch_timetable", fake_fetch)

    asyncio.run(bot.handle_timetable(ctx, "어제"))

    assert seen and seen[0].date().isoformat() == "2026-12-31"
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "2026년 12월 31일 (목요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "1교시 체육"


def test_handle_timetable_sends_today_timetable_for_oneul_option(monkeypatch):
    fixed = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())
    seen = []

    async def fake_fetch(moment=None, **kwargs):
        seen.append(moment)
        return [(1, "수학")]

    monkeypatch.setattr(bot_module, "fetch_timetable", fake_fetch)

    asyncio.run(bot.handle_timetable(ctx, "오늘"))

    assert seen and seen[0].date().isoformat() == "2026-12-22"
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 1학년 2반 시간표"


def test_build_timetable_embed_yesterday_shows_previous_date_and_weekday(monkeypatch):
    monkeypatch.setattr(bot_module, "SCHOOL_NAME", "강원중학교")
    monkeypatch.setattr(bot_module, "SCHOOL_GRADE", "1")
    monkeypatch.setattr(bot_module, "SCHOOL_CLASS", "2")
    today = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)
    yesterday = today - timedelta(days=1)

    embed = bot_module.build_timetable_embed([(1, "수학")], yesterday)

    assert embed.title == "2026년 12월 21일 (월요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "1교시 수학"


def test_handle_timetable_error_embed_uses_yesterday_date_for_eoje(monkeypatch):
    fixed = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def broken_fetch(moment=None, **kwargs):
        raise bot_module.TimetableError(bot_module.TIMETABLE_ERROR_MESSAGE)

    monkeypatch.setattr(bot_module, "fetch_timetable", broken_fetch)

    asyncio.run(bot.handle_timetable(ctx, "어제"))

    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "2026년 12월 21일 (월요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "시간표를 불러오지 못했어요."


def test_handle_timetable_sends_empty_message_for_holiday(monkeypatch):
    fixed = datetime(2026, 12, 20, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def fake_fetch(moment=None, **kwargs):
        return []

    monkeypatch.setattr(bot_module, "fetch_timetable", fake_fetch)

    asyncio.run(bot.handle_timetable(ctx))

    assert ctx.defer_calls == 1
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "2026년 12월 20일 (일요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "등록된 시간표가 없어요. (주말·방학·휴교일)"
    assert embed.fields == []


@pytest.mark.parametrize(
    "exc",
    [
        bot_module.TimetableError(bot_module.TIMETABLE_ERROR_MESSAGE),
        RuntimeError("network down"),
    ],
)
def test_handle_timetable_sends_error_embed_when_fetch_fails(monkeypatch, exc):
    fixed = datetime(2026, 12, 22, 8, 0, tzinfo=bot_module.KST)
    _patch_fixed_kst(monkeypatch, fixed)
    bot = _make_bot_with_fake_user("리마인")
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()), channel=FakeChannel())

    async def broken_fetch(moment=None, **kwargs):
        raise exc

    monkeypatch.setattr(bot_module, "fetch_timetable", broken_fetch)

    asyncio.run(bot.handle_timetable(ctx))

    assert ctx.defer_calls == 1
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "2026년 12월 22일 (화요일) 강원중학교 1학년 2반 시간표"
    assert embed.description == "시간표를 불러오지 못했어요."
    assert embed.fields == []


def test_briefing_timetable_field_shows_lines_and_no_emoji():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    data = _briefing_data_full()

    embed = bot_module.build_briefing_embed(data, moment)

    timetable_field = _embed_fields(embed)["오늘 시간표 (1학년 2반)"]
    assert timetable_field == bot_module.format_timetable_lines(data.timetable)
    assert timetable_field.startswith("1교시 (자)주제선택활동\n2교시 수학")
    assert not _contains_emoji(timetable_field)
    assert not _contains_emoji("오늘 시간표 (1학년 2반)")


def test_briefing_timetable_field_shows_empty_message_for_no_schedule():
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    data = _briefing_data_full()
    data.timetable = []

    embed = bot_module.build_briefing_embed(data, moment)

    assert _embed_fields(embed)["오늘 시간표 (1학년 2반)"] == "등록된 시간표가 없어요."

    data.timetable = None
    embed_none = bot_module.build_briefing_embed(data, moment)
    assert _embed_fields(embed_none)["오늘 시간표 (1학년 2반)"] == "등록된 시간표가 없어요."


def test_fetch_briefing_data_timetable_failure_does_not_break_other_sections(monkeypatch):
    moment = datetime(2026, 12, 22, 7, 0, tzinfo=bot_module.KST)
    weather_url = bot_module.build_weather_url()
    air_url = bot_module.build_air_quality_url()
    meal_url = bot_module.build_meal_url("20261222")
    timetable_url = bot_module.build_timetable_url("20261222")
    neis_url = bot_module.build_neis_timetable_url("20261222")
    _patch_fake_session(
        monkeypatch,
        {
            weather_url: (200, json.dumps(_briefing_weather_payload())),
            air_url: (200, json.dumps(_briefing_air_payload())),
            meal_url: (200, json.dumps(_briefing_meal_payload(), ensure_ascii=False)),
            timetable_url: (500, "server error"),
            neis_url: (500, "server error"),
            bot_module.NEWS_RSS_URL: (200, _briefing_news_rss()),
        },
    )

    data = asyncio.run(bot_module.fetch_briefing_data(moment))

    assert data.timetable_failed is True
    assert data.timetable is None
    # 다른 섹션은 그대로 살아 있다
    assert data.weather_failed is False
    assert data.air_failed is False
    assert data.meal_failed is False
    assert data.news_failed is False
    assert len(data.news) == 4

    embed = bot_module.build_briefing_embed(data, moment)
    fields = _embed_fields(embed)
    assert fields["오늘 시간표 (1학년 2반)"] == "시간표를 불러오지 못했어요."
    assert fields["춘천 날씨"].startswith("현재 -2.1°C")
    assert fields["강원중학교 급식"].startswith("찰보리밥")
    assert "1. [" in fields["주요 뉴스"]


def test_fetch_briefing_data_timetable_empty_schedule_is_not_failure(monkeypatch):
    moment = datetime(2026, 12, 20, 7, 0, tzinfo=bot_module.KST)
    weather_url = bot_module.build_weather_url()
    air_url = bot_module.build_air_quality_url()
    meal_url = bot_module.build_meal_url("20261220")
    timetable_url = bot_module.build_timetable_url("20261220")
    _patch_fake_session(
        monkeypatch,
        {
            weather_url: (200, json.dumps(_briefing_weather_payload())),
            air_url: (200, json.dumps(_briefing_air_payload())),
            meal_url: (200, json.dumps({"RESULT": {"CODE": "INFO-200", "MESSAGE": "해당하는 데이터가 없습니다."}})),
            timetable_url: (200, json.dumps({"ok": True, "data": [], "meta": {"count": 0}})),
            bot_module.NEWS_RSS_URL: (200, _briefing_news_rss()),
        },
    )

    data = asyncio.run(bot_module.fetch_briefing_data(moment))

    assert data.timetable_failed is False
    assert data.timetable == []
    embed = bot_module.build_briefing_embed(data, moment)
    assert _embed_fields(embed)["오늘 시간표 (1학년 2반)"] == "등록된 시간표가 없어요."


def test_help_embed_lists_timetable_command_without_description_or_footer():
    ctx = FakeContext(FakeGuild(98, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert fields["?시간표"] == "강원중학교 오늘·어제·내일 시간표 확인 (수업)"
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert all(name.startswith("?") for name in fields)
    assert not _contains_emoji(fields["?시간표"])
    assert not _contains_emoji("?시간표")


def test_readme_and_env_example_document_timetable_command_and_env():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    timetable_row = next(
        line for line in readme.splitlines() if line.startswith("| `/시간표")
    )
    assert "`/시간표" in timetable_row
    assert "`?시간표" in timetable_row
    assert "`?수업`" in timetable_row
    assert "어제" in timetable_row
    assert "내일" in timetable_row
    assert "시간표" in readme
    for key in ("SCHOOL_GRADE", "SCHOOL_CLASS", "NEIS_API_KEY"):
        assert key in readme

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for key in ("SCHOOL_GRADE=1", "SCHOOL_CLASS=2", "NEIS_API_KEY="):
        assert key in env_example


# ---------------------------------------------------------------------------
# 봇 주인 전용 업데이트 (?업데이트 / /업데이트)
# ---------------------------------------------------------------------------
class _FakeGitProcess:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0, delay: float = 0.0) -> None:
        self._stdout = stdout
        self._stderr = stderr
        self.returncode = returncode
        self._delay = delay
        self.killed = False
        self.waited = False

    async def communicate(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.waited = True
        return self.returncode


class _FakeStreamReader:
    """asyncio StreamReader 처럼 read(n) 으로 한 바이트/한 청크씩 돌려주는 가짜 읽기 스트림."""

    def __init__(self, data: bytes = b"", delay: float = 0.0) -> None:
        self._data = data
        self._pos = 0
        self._delay = delay

    async def read(self, n: int = -1) -> bytes:
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._pos >= len(self._data):
            return b""
        if n is None or n < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk


class _FakeStreamingGitProcess:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0, delay: float = 0.0) -> None:
        self.stdout = _FakeStreamReader(stdout)
        self.stderr = _FakeStreamReader(stderr)
        self.returncode = returncode
        self._delay = delay
        self.killed = False
        self.waited = False

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.waited = True
        if not self.killed and self._delay:
            await asyncio.sleep(self._delay)
        return self.returncode


class FakeEditableMessage:
    def __init__(self) -> None:
        self.edits = []

    async def edit(self, content=None, **kwargs):
        self.edits.append(content)
        return self


class FakeEditableContext(FakeContext):
    def __init__(self, guild: FakeGuild, channel=None, interaction=None) -> None:
        super().__init__(guild, channel, interaction)
        self.message = FakeEditableMessage()

    async def send(self, *args, **kwargs) -> FakeEditableMessage:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append((args, kwargs))
        return self.message


def _last_update_text(ctx) -> str:
    message = getattr(ctx, "message", None)
    if message is not None and getattr(message, "edits", None):
        return message.edits[-1]
    return ctx.sent[-1][0][0]


def _make_owner_update_bot(monkeypatch, tmp_path, owner_id: int = 1):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_bot_with_fake_user()
    bot.owner_id = owner_id
    bot.status_file_path = str(tmp_path / ".bot_status.json")
    bot.uptime_history_path = str(tmp_path / ".uptime_history.json")
    return bot


def _patch_update_success(monkeypatch, fetch_result=None, subjects=None, prev_head="1111111111111111111111111111111111111111"):
    """fetch 성공 + fast-forward merge + 새 커밋 제목 조회를 기본 성공으로 바꿔 끼운다."""
    if subjects is None:
        subjects = ["업데이트 명령 추가"]
    seen = {"prev_head": None, "merge_called": False}

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        if on_stderr_line is not None:
            await on_stderr_line("Receiving objects: 100% (20/20)")
        if fetch_result is not None:
            return fetch_result
        return 0, "", "From github.com:seoungbeenyu13/discord-music-bot-termux\n"

    async def fake_head_equal(*args, **kwargs):
        return False

    async def fake_head_sha(*args, **kwargs):
        assert seen["merge_called"] is False, "prev_head 는 merge 전에 읽어야 한다"
        return prev_head

    async def fake_run_git(args, **kwargs):
        assert args == ["merge", "--ff-only", "FETCH_HEAD"]
        seen["merge_called"] = True
        return 0, "Fast-forward\n", ""

    async def fake_subjects(prev, *args, **kwargs):
        seen["prev_head"] = prev
        return list(subjects)

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)
    monkeypatch.setattr(bot_module, "fetch_git_head_sha", fake_head_sha)
    monkeypatch.setattr(bot_module, "fetch_git_update_subjects", fake_subjects)
    return seen


def test_update_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("업데이트")

    assert command is not None
    assert command.name == "업데이트"
    assert set(command.aliases) == {"업뎃", "update"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "업데이트"
    params = list(command.app_command.parameters)
    assert [param.name for param in params] == ["option"]
    assert params[0].required is False
    assert registered_bot.tree.get_command("업데이트") is not None

    called = []

    async def fake_handle_update(context, option=""):
        called.append((context, option))

    monkeypatch.setattr(registered_bot, "handle_update", fake_handle_update)

    for content in ["?업데이트", "?업뎃", "?update"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "업데이트"
        asyncio.run(registered_bot.invoke(ctx))
    assert len(called) == 3
    assert all(option == "" for _, option in called)

    # `?업데이트 금지 @유저` 처럼 띄어 쓴 하위 명령도 `?업데이트` 로 들어와 option 으로 전달된다
    ctx = asyncio.run(
        registered_bot.get_context(_make_prefix_message("?업데이트 금지 <@123456789012345678>"))
    )
    assert ctx.valid
    assert ctx.command.name == "업데이트"
    asyncio.run(registered_bot.invoke(ctx))
    assert called[-1][1] == "금지 <@123456789012345678>"


def test_resolve_bot_owner_id_parses_digits_only():
    assert bot_module.resolve_bot_owner_id({"BOT_OWNER_ID": "123456789"}) == 123456789
    assert bot_module.resolve_bot_owner_id({"BOT_OWNER_ID": " 42 "}) == 42
    assert bot_module.resolve_bot_owner_id({"BOT_OWNER_ID": ""}) == 0
    assert bot_module.resolve_bot_owner_id({"BOT_OWNER_ID": "abc"}) == 0
    assert bot_module.resolve_bot_owner_id({}) == 0


def test_is_bot_owner_uses_env_override_then_bot_owner(monkeypatch):
    bot = _make_bot_with_fake_user()
    bot.owner_id = 777

    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 1)
    assert asyncio.run(bot.is_bot_owner(types.SimpleNamespace(id=1))) is True
    assert asyncio.run(bot.is_bot_owner(types.SimpleNamespace(id=777))) is False

    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    assert asyncio.run(bot.is_bot_owner(types.SimpleNamespace(id=777))) is True
    assert asyncio.run(bot.is_bot_owner(types.SimpleNamespace(id=1))) is False


def test_handle_update_rejects_non_owner_without_git_or_restart(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=777)
    ctx = FakeEditableContext(FakeGuild(301, FakeVoiceClient()))  # author id=1 (주인이 아님)
    # 서버 administrator·manage_guild 권한이 있어도 ?업데이트 는 봇 주인 전용이다
    ctx.author.guild_permissions = types.SimpleNamespace(
        administrator=True, manage_guild=True
    )

    async def fail_git(*args, **kwargs):
        raise AssertionError("비주인에게 git fetch 를 실행하면 안 됨")

    def fail_restart(*args, **kwargs):
        raise AssertionError("비주인에게 재시작을 호출하면 안 됨")

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fail_git)
    monkeypatch.setattr(bot_module, "restart_process", fail_restart)

    asyncio.run(bot.handle_update(ctx))

    assert ctx.sent[-1][0][0] == "봇 주인만 사용할 수 있는 명령어예요."
    assert len(ctx.sent) == 1
    assert ctx.defer_calls == 0
    assert not (tmp_path / ".bot_status.json").exists()


# ---------------------------------------------------------------------------
# 10-2) ?업데이트 허용 사용자 관리 (Bot UI 11.0)
# ---------------------------------------------------------------------------
def _make_update_allow_bot(monkeypatch, tmp_path, owner_id: int = 777):
    monkeypatch.delenv("UPDATE_ALLOWED_IDS", raising=False)
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=owner_id)
    bot.update_allowed_users_path = str(tmp_path / ".update_allowed_users.json")
    return bot


def test_parse_target_user_id_supports_mention_and_numeric_id():
    parse = bot_module.parse_target_user_id

    assert parse("<@123456789012345678>") == 123456789012345678
    assert parse("<@!123456789012345678>") == 123456789012345678
    assert parse("123456789012345678") == 123456789012345678
    assert parse("  <@42>  ") == 42
    assert parse("42") == 42
    assert parse("@everyone") is None
    assert parse("홍길동") is None
    assert parse("") is None
    assert parse(None) is None
    assert parse("<@>") is None
    assert parse("0") is None


def test_save_and_load_update_allowed_ids_roundtrip(tmp_path):
    path = tmp_path / ".update_allowed_users.json"
    assert bot_module.load_update_allowed_ids(str(path)) == set()

    assert bot_module.save_update_allowed_ids({300, 100}, str(path)) is True
    assert bot_module.load_update_allowed_ids(str(path)) == {100, 300}
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "allowed_user_ids": [100, 300]
    }

    # 문자열 ID·목록 형식도 읽어 준다
    path.write_text('[111, "222"]', encoding="utf-8")
    assert bot_module.load_update_allowed_ids(str(path)) == {111, 222}
    path.write_text('{"users": ["333", 444]}', encoding="utf-8")
    assert bot_module.load_update_allowed_ids(str(path)) == {333, 444}
    path.write_text("{broken", encoding="utf-8")
    assert bot_module.load_update_allowed_ids(str(path)) == set()


def test_parse_update_allowed_ids_env_parses_comma_separated():
    parse = bot_module.parse_update_allowed_ids_env

    assert parse({"UPDATE_ALLOWED_IDS": "111, 222,<@333>"}) == {111, 222, 333}
    assert parse({"UPDATE_ALLOWED_IDS": "  "}) == set()
    assert parse({}) == set()
    assert parse({"UPDATE_ALLOWED_IDS": "abc, 0, , 444"}) == {444}


def test_format_update_allowed_list_shows_owner_extra_and_env():
    text = bot_module.format_update_allowed_list(777, {100}, {200})
    assert text.startswith("?업데이트·?상태·?배터리 허용 사용자")
    assert "- 함께 허용되는 명령: ?업데이트 · ?재시작 · ?상태 · ?배터리" in text
    assert "- 봇 주인: <@777>" in text
    assert "- 추가 허용: <@100>" in text
    assert "UPDATE_ALLOWED_IDS: <@200>" in text
    assert "추가 허용: 없음" in bot_module.format_update_allowed_list(777, set())


def test_is_update_allowed_includes_dynamic_file_and_env(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "200")

    assert asyncio.run(bot.is_update_allowed(types.SimpleNamespace(id=777))) is True
    assert asyncio.run(bot.is_update_allowed(types.SimpleNamespace(id=100))) is True
    assert asyncio.run(bot.is_update_allowed(types.SimpleNamespace(id=200))) is True
    assert asyncio.run(bot.is_update_allowed(types.SimpleNamespace(id=300))) is False


def test_handle_update_allows_listed_user_and_rejects_others(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)
    restarts = []
    _patch_update_success(monkeypatch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    allowed_ctx = FakeEditableContext(FakeGuild(320, FakeVoiceClient()))
    allowed_ctx.author.id = 100
    asyncio.run(bot.handle_update(allowed_ctx))
    assert restarts == ["restart"]
    assert allowed_ctx.sent[0][0][0].startswith("업데이트를 진행합니다.")

    denied_ctx = FakeEditableContext(FakeGuild(321, FakeVoiceClient()))
    denied_ctx.author.id = 300
    asyncio.run(bot.handle_update(denied_ctx))
    assert denied_ctx.sent[-1][0][0] == "봇 주인만 사용할 수 있는 명령어예요."
    assert len(denied_ctx.sent) == 1
    assert denied_ctx.defer_calls == 0
    assert restarts == ["restart"]


def test_handle_update_allows_env_listed_user(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path)
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "300")
    restarts = []
    _patch_update_success(monkeypatch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    env_ctx = FakeEditableContext(FakeGuild(322, FakeVoiceClient()))
    env_ctx.author.id = 300
    asyncio.run(bot.handle_update(env_ctx))
    assert restarts == ["restart"]
    assert env_ctx.sent[0][0][0].startswith("업데이트를 진행합니다.")


def test_allowed_user_cannot_allow_or_revoke_others(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)

    ctx = FakeContext(FakeGuild(323, FakeVoiceClient()))
    ctx.author.id = 100
    asyncio.run(bot.handle_update_allow(ctx, "<@200>"))
    assert ctx.sent[-1][0][0] == "봇 주인만 사용할 수 있는 명령어예요."
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {100}

    ctx2 = FakeContext(FakeGuild(324, FakeVoiceClient()))
    ctx2.author.id = 100
    asyncio.run(bot.handle_update_revoke(ctx2, "<@100>"))
    assert ctx2.sent[-1][0][0] == "봇 주인만 사용할 수 있는 명령어예요."
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {100}

    # `?업데이트 금지 @유저` 로 불러도 봇 주인이 아니면 해제되지 않는다
    ctx3 = FakeContext(FakeGuild(325, FakeVoiceClient()))
    ctx3.author.id = 100
    asyncio.run(bot.handle_update(ctx3, "금지 <@100>"))
    assert ctx3.sent[-1][0][0] == "봇 주인만 사용할 수 있는 명령어예요."
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {100}


def test_owner_can_allow_list_and_revoke_update_users(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path, owner_id=777)
    ctx = FakeContext(FakeGuild(326, FakeVoiceClient()))
    ctx.author.id = 777

    # 인자 없으면 현재 허용 목록 (봇 주인 + 추가 허용 없음)
    asyncio.run(bot.handle_update_allow(ctx))
    assert "봇 주인: <@777>" in ctx.sent[-1][0][0]
    assert "추가 허용: 없음" in ctx.sent[-1][0][0]

    # 멘션으로 추가
    asyncio.run(bot.handle_update_allow(ctx, "<@123456789012345678>"))
    assert (
        ctx.sent[-1][0][0]
        == "✅ <@123456789012345678> 님을 ?업데이트 허용 목록에 추가했어요."
    )
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {
        123456789012345678
    }

    # 숫자 ID 로 추가 + 이미 있으면 안내
    asyncio.run(bot.handle_update_allow(ctx, "123456789012345678"))
    assert "이미 허용 목록에 있어요" in ctx.sent[-1][0][0]
    asyncio.run(bot.handle_update_allow(ctx, "222"))
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {
        222,
        123456789012345678,
    }

    # 목록에 둘 다 보인다
    asyncio.run(bot.handle_update_allow(ctx))
    listing = ctx.sent[-1][0][0]
    assert "<@222>" in listing and "<@123456789012345678>" in listing

    # 주인 자신·봇 자신은 추가하지 않는다
    asyncio.run(bot.handle_update_allow(ctx, "<@777>"))
    assert ctx.sent[-1][0][0] == "봇 주인은 이미 ?업데이트 를 쓸 수 있어요."
    asyncio.run(bot.handle_update_allow(ctx, "<@999>"))
    assert ctx.sent[-1][0][0] == "봇 계정은 허용 목록에 넣을 수 없어요."
    assert 999 not in bot_module.load_update_allowed_ids(bot.update_allowed_users_path)

    # 해제
    asyncio.run(bot.handle_update_revoke(ctx, "<@222>"))
    assert ctx.sent[-1][0][0] == "✅ <@222> 님을 ?업데이트 허용 목록에서 뺐어요."
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {
        123456789012345678
    }
    asyncio.run(bot.handle_update_revoke(ctx, "<@222>"))
    assert "허용 목록에 없어요" in ctx.sent[-1][0][0]

    # 주인은 해제할 수 없다
    asyncio.run(bot.handle_update_revoke(ctx, "<@777>"))
    assert ctx.sent[-1][0][0] == "봇 주인은 해제할 수 없어요."

    # `?업데이트 금지 @유저` 도 같은 해제 처리
    asyncio.run(bot.handle_update(ctx, "금지 <@123456789012345678>"))
    assert (
        ctx.sent[-1][0][0]
        == "✅ <@123456789012345678> 님을 ?업데이트 허용 목록에서 뺐어요."
    )
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == set()

    # 잘못된 대상이면 사용법 안내
    asyncio.run(bot.handle_update_allow(ctx, "@everyone"))
    assert "사용자를 찾지 못했어요" in ctx.sent[-1][0][0]
    asyncio.run(bot.handle_update_revoke(ctx, ""))
    assert ctx.sent[-1][0][0] == bot_module.UPDATE_ALLOWED_USAGE_REVOKE_MESSAGE


def test_update_allow_revoke_reports_env_only_ids_cannot_be_revoked(
    monkeypatch, tmp_path
):
    bot = _make_update_allow_bot(monkeypatch, tmp_path, owner_id=777)
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "555")
    ctx = FakeContext(FakeGuild(328, FakeVoiceClient()))
    ctx.author.id = 777

    asyncio.run(bot.handle_update_revoke(ctx, "<@555>"))
    assert "UPDATE_ALLOWED_IDS" in ctx.sent[-1][0][0]
    assert "뺄 수 없어요" in ctx.sent[-1][0][0]

    asyncio.run(bot.handle_update_allow(ctx, "<@555>"))
    assert "이미 허용 목록에 있어요" in ctx.sent[-1][0][0]


def test_update_allow_and_revoke_commands_registered_with_korean_aliases(registered_bot):
    allow = registered_bot.get_command("업데이트허용")
    assert allow is not None
    assert allow.name == "업데이트허용"
    assert set(allow.aliases) == {"업뎃허용", "상태허용", "allowupdate"}
    assert isinstance(allow, discord.ext.commands.HybridCommand)
    assert registered_bot.tree.get_command("업데이트허용") is not None

    revoke = registered_bot.get_command("업데이트해제")
    assert revoke is not None
    assert revoke.name == "업데이트해제"
    assert set(revoke.aliases) == {
        "업데이트금지",
        "업뎃해제",
        "업뎃금지",
        "상태해제",
        "상태금지",
        "revokeupdate",
    }
    assert "업데이트금지" in revoke.aliases
    assert isinstance(revoke, discord.ext.commands.HybridCommand)
    assert registered_bot.tree.get_command("업데이트해제") is not None

    # `?업데이트금지 @유저` 접두사 호출이 해제 명령으로 매칭된다
    ctx = asyncio.run(
        registered_bot.get_context(_make_prefix_message("?업데이트금지 <@123>"))
    )
    assert ctx.valid
    assert ctx.command.name == "업데이트해제"

    ctx2 = asyncio.run(
        registered_bot.get_context(_make_prefix_message("?업뎃금지 <@123>"))
    )
    assert ctx2.valid
    assert ctx2.command.name == "업데이트해제"

    # `?상태허용` · `?상태해제` · `?상태금지` 도 같은 공통 허용 관리 별칭이다
    ctx3 = asyncio.run(
        registered_bot.get_context(_make_prefix_message("?상태허용"))
    )
    assert ctx3.valid
    assert ctx3.command.name == "업데이트허용"

    ctx4 = asyncio.run(
        registered_bot.get_context(_make_prefix_message("?상태허용 <@123>"))
    )
    assert ctx4.valid
    assert ctx4.command.name == "업데이트허용"

    for alias in ("상태해제", "상태금지"):
        ctx_revoke = asyncio.run(
            registered_bot.get_context(_make_prefix_message(f"?{alias} <@123>"))
        )
        assert ctx_revoke.valid
        assert ctx_revoke.command.name == "업데이트해제"


def test_update_allow_does_not_grant_other_owner_only_permissions(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path, owner_id=777)
    bot.shortcuts_path = str(tmp_path / ".shortcuts.json")
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)

    ctx = FakeContext(FakeGuild(327, FakeVoiceClient()))
    ctx.bot = bot
    ctx.author.id = 100
    ctx.author.guild_permissions = types.SimpleNamespace(
        administrator=False, manage_guild=False
    )

    assert asyncio.run(bot.is_update_allowed(ctx.author)) is True
    assert bot_module.can_manage_all_shortcuts(ctx) is False
    assert asyncio.run(bot._caller_can_manage_all_shortcuts(ctx)) is False

    # 허용된 사용자는 여전히 단축어 전체 관리에서 거부된다
    asyncio.run(bot.handle_shortcut(ctx, "전체"))
    assert ctx.sent[-1][0][0] == bot_module.SHORTCUT_ADMIN_ONLY_MESSAGE


def test_readme_env_and_gitignore_document_update_allow_commands():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "?업데이트허용" in readme
    assert "?업데이트해제" in readme
    assert "?업데이트금지" in readme
    assert "?업데이트 허용" in readme
    assert "?업데이트 금지" in readme
    assert ".update_allowed_users.json" in readme
    assert "UPDATE_ALLOWED_IDS" in readme

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "UPDATE_ALLOWED_IDS=" in env_example

    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".update_allowed_users.json" in gitignore


# ---------------------------------------------------------------------------
# 10-4) ?상태·?배터리 공통 허용 제한 · ?상태허용 보기 (Bot UI 11.0)
# ---------------------------------------------------------------------------
def _make_status_gate_bot(monkeypatch, tmp_path, owner_id: int = 777):
    bot = _make_update_allow_bot(monkeypatch, tmp_path, owner_id=owner_id)
    _set_status_fake_metrics(monkeypatch)
    return bot


def test_status_and_battery_deny_non_allowed_user(monkeypatch, tmp_path):
    bot = _make_status_gate_bot(monkeypatch, tmp_path)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)

    def fail_read(*args, **kwargs):
        raise AssertionError(
            "허용되지 않은 사용자의 ?배터리 호출에서는 배터리를 읽으면 안 됨"
        )

    monkeypatch.setattr(bot_module, "read_battery_status", fail_read)

    status_ctx = FakeContext(FakeGuild(400, FakeVoiceClient()), channel=FakeChannel())
    status_ctx.author.id = 300
    asyncio.run(bot.handle_status(status_ctx))
    assert status_ctx.sent == [
        ((bot_module.UPDATE_OWNER_ONLY_MESSAGE,), {})
    ]

    battery_ctx = FakeContext(FakeGuild(401, FakeVoiceClient()), channel=FakeChannel())
    battery_ctx.author.id = 300
    asyncio.run(bot.handle_battery(battery_ctx))
    assert battery_ctx.sent == [
        ((bot_module.UPDATE_OWNER_ONLY_MESSAGE,), {})
    ]

    # 인자가 있어도 허용 관리 하위 명령이 아니면 똑같이 막힌다
    other_ctx = FakeContext(FakeGuild(402, FakeVoiceClient()), channel=FakeChannel())
    other_ctx.author.id = 300
    asyncio.run(bot.handle_status(other_ctx, "오늘"))
    assert other_ctx.sent == [
        ((bot_module.UPDATE_OWNER_ONLY_MESSAGE,), {})
    ]


def test_status_and_battery_allow_owner_listed_and_env_users(monkeypatch, tmp_path):
    bot = _make_status_gate_bot(monkeypatch, tmp_path, owner_id=777)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "200")
    monkeypatch.setattr(
        bot_module,
        "read_battery_status",
        lambda *a, **k: {"capacity": 80, "status": "Discharging", "temp_c": 30.0},
    )

    for uid in (777, 100, 200):
        status_ctx = FakeContext(
            FakeGuild(403, FakeVoiceClient()), channel=FakeChannel()
        )
        status_ctx.author.id = uid
        asyncio.run(bot.handle_status(status_ctx))
        status_embed = status_ctx.sent[-1][1]["embed"]
        assert status_embed.title.endswith("상태")

        battery_ctx = FakeContext(
            FakeGuild(404, FakeVoiceClient()), channel=FakeChannel()
        )
        battery_ctx.author.id = uid
        asyncio.run(bot.handle_battery(battery_ctx))
        battery_embed = battery_ctx.sent[-1][1]["embed"]
        assert battery_embed.title == "🔋 배터리 상태"
        assert battery_embed.description == "80% (사용 중) · 30.0°C"


def test_owner_can_view_common_allow_list_via_status_allow_and_update_view(
    monkeypatch, tmp_path
):
    bot = _make_update_allow_bot(monkeypatch, tmp_path, owner_id=777)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "200")
    ctx = FakeContext(FakeGuild(405, FakeVoiceClient()))
    ctx.author.id = 777

    # `?상태 허용` · `?상태 허용 보기` · `?상태 허용 목록` · `?상태 허용 list`
    for option in ("허용", "허용 보기", "허용 목록", "허용 list"):
        asyncio.run(bot.handle_status(ctx, option))
        listing = ctx.sent[-1][0][0]
        assert listing.startswith("?업데이트·?상태·?배터리 허용 사용자")
        assert "- 함께 허용되는 명령: ?업데이트 · ?재시작 · ?상태 · ?배터리" in listing
        assert "- 봇 주인: <@777>" in listing
        assert "<@100>" in listing
        assert "UPDATE_ALLOWED_IDS: <@200>" in listing
        # 목록 보기일 뿐 상태 임베드는 보내지 않는다
        assert "embed" not in ctx.sent[-1][1]

    # `?상태허용` · `?상태허용 보기` · `?상태허용 목록` · `?상태허용 list`
    for target in ("", "보기", "목록", "list"):
        asyncio.run(bot.handle_update_allow(ctx, target))
        listing = ctx.sent[-1][0][0]
        assert listing.startswith("?업데이트·?상태·?배터리 허용 사용자")
        assert "<@100>" in listing

    # `?업데이트 허용 보기` · `?업데이트 허용 목록` · `?업데이트 허용 list` 도 목록 보기
    for option in ("허용 보기", "허용 목록", "허용 list"):
        asyncio.run(bot.handle_update(ctx, option))
        listing = ctx.sent[-1][0][0]
        assert listing.startswith("?업데이트·?상태·?배터리 허용 사용자")
        assert "<@100>" in listing


def test_non_owner_cannot_manage_status_allow_list(monkeypatch, tmp_path):
    bot = _make_status_gate_bot(monkeypatch, tmp_path, owner_id=777)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)

    allowed_ctx = FakeContext(FakeGuild(406, FakeVoiceClient()), channel=FakeChannel())
    allowed_ctx.author.id = 100
    for option in ("허용", "허용 보기", "허용 <@200>", "해제 <@100>", "금지 <@100>"):
        asyncio.run(bot.handle_status(allowed_ctx, option))
        assert allowed_ctx.sent[-1][0][0] == bot_module.UPDATE_OWNER_ONLY_MESSAGE
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {100}

    # 허용된 사용자의 평범한 `?상태` 는 그대로 보인다
    asyncio.run(bot.handle_status(allowed_ctx))
    assert "embed" in allowed_ctx.sent[-1][1]


def test_owner_can_allow_and_revoke_common_list_via_status_subcommands(
    monkeypatch, tmp_path
):
    bot = _make_status_gate_bot(monkeypatch, tmp_path, owner_id=777)
    monkeypatch.setattr(
        bot_module,
        "read_battery_status",
        lambda *a, **k: {"capacity": 80, "status": "Discharging", "temp_c": 30.0},
    )
    ctx = FakeContext(FakeGuild(407, FakeVoiceClient()))
    ctx.author.id = 777

    asyncio.run(bot.handle_status(ctx, "허용 <@123456789012345678>"))
    assert "추가했어요" in ctx.sent[-1][0][0]
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {
        123456789012345678
    }

    # 추가된 사람은 ?상태 · ?배터리를 쓸 수 있다
    allowed_ctx = FakeContext(
        FakeGuild(408, FakeVoiceClient()), channel=FakeChannel()
    )
    allowed_ctx.author.id = 123456789012345678
    asyncio.run(bot.handle_status(allowed_ctx))
    assert "embed" in allowed_ctx.sent[-1][1]
    asyncio.run(bot.handle_battery(allowed_ctx))
    assert "embed" in allowed_ctx.sent[-1][1]

    # `?상태 금지` · `?상태 해제` 로 해제
    asyncio.run(bot.handle_status(ctx, "금지 <@123456789012345678>"))
    assert "뺐어요" in ctx.sent[-1][0][0]
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == set()

    asyncio.run(bot.handle_status(ctx, "허용 222"))
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == {222}
    asyncio.run(bot.handle_status(ctx, "해제 222"))
    assert bot_module.load_update_allowed_ids(bot.update_allowed_users_path) == set()

    # 해제된 사람은 다시 막힌다
    denied_ctx = FakeContext(
        FakeGuild(409, FakeVoiceClient()), channel=FakeChannel()
    )
    denied_ctx.author.id = 123456789012345678
    asyncio.run(bot.handle_status(denied_ctx))
    assert denied_ctx.sent[-1][0][0] == bot_module.UPDATE_OWNER_ONLY_MESSAGE


def test_readme_documents_status_battery_shared_allow_list():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "?상태허용" in readme
    assert "?상태허용 보기" in readme
    assert "?상태 허용" in readme
    assert "?상태 해제" in readme
    assert "?상태 금지" in readme
    assert "?상태해제" in readme
    assert "?상태금지" in readme
    assert "?업데이트 허용 보기" in readme
    assert "공통 허용 목록" in readme


@pytest.mark.parametrize(
    "percent,expected",
    [
        (0, "[░░░░░░░░] 0%"),
        (45, "[███░░░░░] 45%"),
        (100, "[████████] 100%"),
        (-5, "[░░░░░░░░] 0%"),
        (150, "[████████] 100%"),
    ],
)
def test_format_progress_bar_clamps_and_renders(percent, expected):
    assert bot_module.format_progress_bar(percent) == expected


def test_format_progress_bar_supports_custom_width():
    assert bot_module.format_progress_bar(50, width=4) == "[██░░] 50%"
    assert bot_module.format_progress_bar(10, width=10) == "[█░░░░░░░░░] 10%"


def test_parse_git_progress_line_extracts_phase_and_percent():
    parse = bot_module.parse_git_progress_line

    assert parse("Receiving objects:  50% (5/10)") == ("receiving", 50)
    assert parse("Receiving objects: 100% (20/20), done.") == ("receiving", 100)
    assert parse("Resolving deltas: 100% (2/2), done.") == ("resolving", 100)
    assert parse("Resolving deltas:  40% (4/10)") == ("resolving", 40)
    assert parse("Counting objects: 100% (10/10), done.") == ("counting", 100)
    assert parse("remote: Counting objects:  25% (2/8)") == ("counting", 25)
    assert parse("remote: Compressing objects: 100% (5/5), done.") == ("compressing", 100)
    assert parse("Compressing objects:  60% (3/5)") == ("compressing", 60)
    # Enumerating objects 는 보통 % 없이 개수만 오고, 드물게 %가 붙기도 한다
    assert parse("Enumerating objects: 5, done.") == ("enumerating", 0)
    assert parse("remote: Enumerating objects: 100% (5/5), done.") == ("enumerating", 100)
    assert parse("fatal: unable to access 'https://github.com/': Could not resolve host") is None
    assert parse("From github.com:seoungbeenyu13/discord-music-bot-termux") is None
    assert parse("") is None
    assert parse("   ") is None


def test_map_git_progress_percent_fits_overall_ranges():
    map_percent = bot_module.map_git_progress_percent

    # fetch 의 모든 단계가 0% → 85% 안에서 빈틈없이 이어진다
    assert map_percent("enumerating", 0) == 0
    assert map_percent("enumerating", 100) == 5
    assert map_percent("counting", 0) == 5
    assert map_percent("counting", 100) == 15
    assert map_percent("compressing", 0) == 15
    assert map_percent("compressing", 100) == 30
    assert map_percent("receiving", 0) == 30
    assert map_percent("receiving", 50) == 52
    assert map_percent("receiving", 100) == 75
    assert map_percent("resolving", 0) == 75
    assert map_percent("resolving", 50) == 80
    assert map_percent("resolving", 100) == 85
    # 모르는 단계·범위 밖 값도 0~85 안으로 안전하게 clamp 된다
    assert map_percent("unknown", 50) == 0
    assert map_percent("receiving", -10) == 30
    assert map_percent("receiving", 150) == 75


def test_git_progress_phase_ranges_cover_fetch_up_to_merge_and_restart_stages():
    ordered = ["enumerating", "counting", "compressing", "receiving", "resolving"]
    previous_end = 0
    for phase in ordered:
        start, end = bot_module.GIT_PROGRESS_PHASE_RANGES[phase]
        assert start == previous_end
        assert end > start
        previous_end = end
    assert previous_end == 85
    assert bot_module.UPDATE_PROGRESS_MERGING == 85
    assert bot_module.UPDATE_PROGRESS_RESTARTING == 95
    assert bot_module.UPDATE_PROGRESS_DONE == 100
    assert bot_module.UPDATE_PROGRESS_MIN_INTERVAL_SECONDS == 0.5
    assert bot_module.UPDATE_PROGRESS_MIN_DELTA == 5
    for phase in ordered:
        assert phase in bot_module.GIT_PROGRESS_PHASE_LABELS


@pytest.mark.parametrize("already_latest_via", ["head_equal", "merge_output"])
def test_handle_update_already_up_to_date_edits_message_without_restart(
    monkeypatch, tmp_path, already_latest_via
):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(302, FakeVoiceClient()))
    restarts = []

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        if on_stderr_line is not None:
            await on_stderr_line("Receiving objects: 100% (3/3)")
        return 0, "", "From github.com:seoungbeenyu13/discord-music-bot-termux\n"

    async def fake_head_equal(*args, **kwargs):
        return already_latest_via == "head_equal"

    async def fake_run_git(args, **kwargs):
        if args == ["rev-parse", "HEAD"]:
            return 0, "1111111111111111111111111111111111111111\n", ""
        assert args == ["merge", "--ff-only", "FETCH_HEAD"]
        return 0, "Already up to date.\n", ""

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    assert ctx.sent[0][0][0] == "업데이트를 진행합니다.\n[░░░░░░░░] 0% 확인 중"
    assert _last_update_text(ctx) == "이미 최신 버전이에요."
    assert restarts == []
    assert ctx.defer_calls == 1
    assert not (tmp_path / ".bot_status.json").exists()


@pytest.mark.parametrize(
    "stdout,stderr,expected_fragment",
    [
        (
            "",
            "fatal: unable to access 'https://github.com/seoungbeenyu13/discord-music-bot-termux.git/': Could not resolve host: github.com\n",
            "업데이트에 실패했어요",
        ),
        (
            "",
            "error: Your local changes to the following files would be overwritten by merge:\n\tbot.py\n",
            "error: Your local changes",
        ),
        ("", "", "업데이트에 실패했어요"),
    ],
)
def test_handle_update_fetch_failure_reports_error_without_restart(
    monkeypatch, tmp_path, stdout, stderr, expected_fragment
):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(303, FakeVoiceClient()))
    restarts = []

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        return 1, stdout, stderr

    def fail_merge(*args, **kwargs):
        raise AssertionError("fetch 실패 시 merge 를 실행하면 안 됨")

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "_run_git", fail_merge)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    message = _last_update_text(ctx)
    assert expected_fragment in message
    assert "Traceback" not in message
    assert restarts == []
    assert not (tmp_path / ".bot_status.json").exists()


def test_handle_update_merge_failure_reports_error_without_restart(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(308, FakeVoiceClient()))
    restarts = []

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        if on_stderr_line is not None:
            await on_stderr_line("Receiving objects: 100% (5/5)")
        return 0, "", "From github.com:seoungbeenyu13/discord-music-bot-termux\n"

    async def fake_head_equal(*args, **kwargs):
        return False

    async def fake_run_git(args, **kwargs):
        if args == ["rev-parse", "HEAD"]:
            return 0, "1111111111111111111111111111111111111111\n", ""
        assert args == ["merge", "--ff-only", "FETCH_HEAD"]
        return 1, "", "fatal: Not possible to fast-forward, aborting.\n"

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    message = _last_update_text(ctx)
    assert message == "❌ 업데이트에 실패했어요: fatal: Not possible to fast-forward, aborting."
    assert "Traceback" not in message
    assert restarts == []
    assert not (tmp_path / ".bot_status.json").exists()


def test_handle_update_timeout_reports_clean_error_without_restart(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(304, FakeVoiceClient()))
    restarts = []

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    message = _last_update_text(ctx)
    assert "30초" in message
    assert "업데이트가" in message
    assert restarts == []


def test_handle_update_missing_git_reports_clean_error_without_restart(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(305, FakeVoiceClient()))
    restarts = []

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    assert "git을 찾을 수 없어요" in _last_update_text(ctx)
    assert restarts == []


def test_handle_update_success_shows_100_percent_and_clean_notes_then_restarts(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(306, FakeVoiceClient()))
    restarts = []

    seen = _patch_update_success(monkeypatch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    message = _last_update_text(ctx)
    assert message == (
        "업데이트를 진행합니다.\n"
        "[████████] 100% 완료\n"
        "업데이트 내용\n"
        "- 업데이트 명령 추가\n"
        "봇을 재시작할게요."
    )
    assert seen["merge_called"] is True
    assert seen["prev_head"] == "1" * 40
    assert restarts == ["restart"]
    assert ctx.defer_calls == 1
    # ?상태 가 크래시로 보지 않도록 정상 종료 표시가 남는다
    record = json.loads((tmp_path / ".bot_status.json").read_text(encoding="utf-8"))
    assert "stopped_at" in record
    assert record["stopped_at"] == record["last_alive_at"]


def test_handle_update_success_without_commit_summary_still_restarts(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(307, FakeVoiceClient()))
    restarts = []

    _patch_update_success(monkeypatch, subjects=[])
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    message = _last_update_text(ctx)
    assert message == (
        "업데이트를 진행합니다.\n"
        "[████████] 100% 완료\n"
        "봇을 재시작할게요."
    )
    assert "업데이트 내용" not in message
    assert restarts == ["restart"]


def test_handle_update_notes_show_subjects_without_hash_colon_details_or_mentions(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(313, FakeVoiceClient()))
    restarts = []

    _patch_update_success(
        monkeypatch,
        subjects=[
            "2adb1f6 ?검색에 구글 링크·DuckDuckGo 웹 검색 결과 추가: 위키·웹 병렬 조회, 위키 미스 시 웹 결과 임베드, 단축 입력은 위키만",
            "  @everyone 공지 명령 추가  ",
        ],
    )
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    message = _last_update_text(ctx)
    assert message == (
        "업데이트를 진행합니다.\n"
        "[████████] 100% 완료\n"
        "업데이트 내용\n"
        "- ?검색에 구글 링크·DuckDuckGo 웹 검색 결과 추가\n"
        "- @\u200beveryone 공지 명령 추가\n"
        "봇을 재시작할게요."
    )
    assert "2adb1f6" not in message  # 커밋 해시는 보여 주지 않는다
    assert "위키·웹 병렬 조회" not in message  # `요약: 자세한 설명` 의 뒷부분은 뺀다
    assert "@everyone" not in message  # 멘션 알림이 가지 않게 @를 끊는다
    assert restarts == ["restart"]


def test_handle_update_notes_are_capped_at_five_with_more_count(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(314, FakeVoiceClient()))
    restarts = []

    _patch_update_success(
        monkeypatch,
        subjects=[f"기능 {i} 추가" for i in range(1, 8)],
    )
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    message = _last_update_text(ctx)
    assert message == (
        "업데이트를 진행합니다.\n"
        "[████████] 100% 완료\n"
        "업데이트 내용\n"
        "- 기능 1 추가\n"
        "- 기능 2 추가\n"
        "- 기능 3 추가\n"
        "- 기능 4 추가\n"
        "- 기능 5 추가\n"
        "...외 2건\n"
        "봇을 재시작할게요."
    )
    assert "기능 6 추가" not in message
    assert restarts == ["restart"]


def test_handle_update_progress_edits_are_throttled_and_ordered(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(310, FakeVoiceClient()))
    restarts = []
    now = {"t": 100.0}
    edit_log = []
    fetch_lines = []

    monkeypatch.setattr(bot_module, "_update_progress_clock", lambda: now["t"])

    original_edit = ctx.message.edit

    async def spy_edit(content=None, **kwargs):
        edit_log.append((now["t"], content))
        return await original_edit(content=content, **kwargs)

    ctx.message.edit = spy_edit

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        steps = [
            (0.4, "Enumerating objects: 5, done."),          # 100.4초 · 0% → 0.5초 안 지나 생략
            (0.3, "remote: Counting objects: 100% (10/10), done."),  # 100.7초 · 15% → 수정
            (0.2, "remote: Compressing objects:  50% (5/10)"),        # 100.9초 · 22% → 0.5초 안 지나 생략
            (0.3, "remote: Compressing objects: 100% (10/10), done."),  # 101.2초 · 30% → 수정
            (0.2, "Receiving objects:   1% (1/100)"),        # 101.4초 · 30% → 0.5초 안 지나 생략
            (0.4, "Receiving objects:   5% (5/100)"),        # 101.8초 · 32% → 수정
            (0.2, "Receiving objects:  20% (20/100)"),       # 102.0초 · 39% → 0.5초 안 지나 생략
            (0.3, "Receiving objects:  40% (40/100)"),       # 102.3초 · 48% → 수정
            (0.5, "Receiving objects:  60% (60/100)"),       # 102.8초 · 57% → 수정
            (0.1, "Receiving objects: 100% (100/100)"),      # 102.9초 · 75% → 0.5초 안 지나 생략
            (0.1, "Resolving deltas:  50% (5/10)"),           # 103.0초 · 80% → 0.5초 안 지나 생략
            (0.4, "Resolving deltas: 100% (10/10)"),          # 103.4초 · 85% → 수정
            (0.1, "unrelated stderr line"),
        ]
        for delta, line in steps:
            now["t"] += delta
            fetch_lines.append(line)
            await on_stderr_line(line)
        return 0, "", "From github.com:seoungbeenyu13/discord-music-bot-termux\n"

    async def fake_head_equal(*args, **kwargs):
        return False

    async def fake_run_git(args, **kwargs):
        assert args == ["merge", "--ff-only", "FETCH_HEAD"]
        return 0, "Fast-forward\n", ""

    async def fake_head_sha(*args, **kwargs):
        return "1" * 40

    async def fake_subjects(prev, *args, **kwargs):
        assert prev == "1" * 40
        return ["업데이트 명령 추가"]

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)
    monkeypatch.setattr(bot_module, "fetch_git_head_sha", fake_head_sha)
    monkeypatch.setattr(bot_module, "fetch_git_update_subjects", fake_subjects)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    assert ctx.sent[0][0][0] == "업데이트를 진행합니다.\n[░░░░░░░░] 0% 확인 중"
    assert len(fetch_lines) == 13

    progress_edits = [
        (t, content)
        for t, content in edit_log
        if content and "병합 중" not in content and "재시작 준비 중" not in content and "완료" not in content
    ]
    # 13개의 stderr 줄이 왔지만 스로틀 때문에 6번만 수정된다
    assert len(progress_edits) == 6
    percents = [
        int(content.rsplit("] ", 1)[1].split("%")[0]) for _, content in progress_edits
    ]
    assert percents == [15, 30, 32, 48, 57, 85]
    assert "객체 확인 중" in progress_edits[0][1]
    assert "압축 중" in progress_edits[1][1]
    assert "다운로드 중" in progress_edits[2][1]
    assert "적용 준비 중" in progress_edits[-1][1]
    assert "업데이트를 진행합니다." in progress_edits[0][1]
    # 진행률은 뒤로 가지 않고, 수정 간격은 0.5초 이상 유지된다
    assert percents == sorted(percents)
    previous_t = 100.0  # 최초 상태 메시지를 보낸 시각
    for t, _ in progress_edits:
        assert t - previous_t >= 0.5
        previous_t = t

    # 병합 중(85%) → 재시작 준비 중(95%) → 100% 완료 메시지로 끝나고 재시작한다
    assert any("병합 중" in content and "85%" in content for _, content in edit_log)
    assert any("재시작 준비 중" in content and "95%" in content for _, content in edit_log)
    final = ctx.message.edits[-1]
    assert final == (
        "업데이트를 진행합니다.\n"
        "[████████] 100% 완료\n"
        "업데이트 내용\n"
        "- 업데이트 명령 추가\n"
        "봇을 재시작할게요."
    )
    assert restarts == ["restart"]


def test_handle_update_falls_back_to_safe_send_when_status_message_missing(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeContext(FakeGuild(311, FakeVoiceClient()))  # ctx.send 가 None 을 돌려주는 경우
    restarts = []

    _patch_update_success(monkeypatch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    messages = [entry[0][0] for entry in ctx.sent]
    assert messages[0] == "업데이트를 진행합니다.\n[░░░░░░░░] 0% 확인 중"
    assert messages[-1] == (
        "업데이트를 진행합니다.\n"
        "[████████] 100% 완료\n"
        "업데이트 내용\n"
        "- 업데이트 명령 추가\n"
        "봇을 재시작할게요."
    )
    assert restarts == ["restart"]


def test_handle_update_ignores_status_message_edit_failures(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(FakeGuild(312, FakeVoiceClient()))
    restarts = []
    attempts = []

    class FailingEditMessage:
        async def edit(self, content=None, **kwargs):
            attempts.append(content)
            raise RuntimeError("429 Too Many Requests")

    ctx.message = FailingEditMessage()

    _patch_update_success(monkeypatch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    assert attempts  # 메시지 수정은 시도했고
    assert any("100% 완료" in content for content in attempts)
    assert restarts == ["restart"]  # 수정 실패와 무관하게 업데이트·재시작은 끝난다


def test_is_head_equal_to_fetch_head_compares_rev_parse_outputs(monkeypatch):
    responses = {
        ("rev-parse", "HEAD"): (0, "abc123\n", ""),
        ("rev-parse", "FETCH_HEAD"): (0, "abc123\n", ""),
    }

    async def fake_run_git(args, **kwargs):
        return responses[tuple(args)]

    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)

    assert asyncio.run(bot_module.is_head_equal_to_fetch_head()) is True

    responses[("rev-parse", "FETCH_HEAD")] = (0, "def456\n", "")
    assert asyncio.run(bot_module.is_head_equal_to_fetch_head()) is False

    responses[("rev-parse", "HEAD")] = (128, "", "fatal: bad revision")
    assert asyncio.run(bot_module.is_head_equal_to_fetch_head()) is False


def test_restart_after_update_marks_clean_shutdown_then_execv(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    events = []

    original_mark = bot.mark_clean_shutdown

    def spy_mark(*args, **kwargs):
        events.append("mark_clean_shutdown")
        return original_mark(*args, **kwargs)

    original_close = bot.close

    async def spy_close():
        events.append("close")
        await original_close()

    monkeypatch.setattr(bot, "mark_clean_shutdown", spy_mark)
    monkeypatch.setattr(bot, "close", spy_close)
    monkeypatch.setattr(bot_module, "restart_process", lambda: events.append("execv"))

    asyncio.run(bot.restart_after_update())

    assert events == ["mark_clean_shutdown", "close", "execv"]
    record = json.loads((tmp_path / ".bot_status.json").read_text(encoding="utf-8"))
    assert record["stopped_at"] == record["last_alive_at"]


def test_restart_process_flushes_streams_and_calls_execv_with_same_args(monkeypatch):
    calls = []
    flushed = []
    monkeypatch.setattr(
        bot_module.os,
        "execv",
        lambda exe, argv: calls.append((exe, argv)),
    )
    monkeypatch.setattr(
        bot_module.sys,
        "stdout",
        types.SimpleNamespace(flush=lambda: flushed.append("stdout")),
    )
    monkeypatch.setattr(
        bot_module.sys,
        "stderr",
        types.SimpleNamespace(flush=lambda: flushed.append("stderr")),
    )
    monkeypatch.setattr(bot_module.sys, "argv", ["bot.py", "--시험"])

    bot_module.restart_process()

    expected_argv = [
        bot_module.sys.executable,
        str((PROJECT_ROOT / "bot.py").resolve()),
        "--시험",
    ]
    assert calls == [(bot_module.sys.executable, expected_argv)]
    assert flushed == ["stdout", "stderr"]


def test_run_git_fetch_with_progress_uses_subprocess_exec_without_shell_in_base_dir(monkeypatch):
    recorded = {}
    lines = []

    async def fake_exec(*args, **kwargs):
        recorded["args"] = args
        recorded["kwargs"] = kwargs
        return _FakeStreamingGitProcess(
            stdout=b"",
            stderr=b"Receiving objects:  50% (5/10)\rResolving deltas: 100% (2/2)\n",
        )

    async def collect(line):
        lines.append(line)

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)

    returncode, stdout, stderr = asyncio.run(
        bot_module.run_git_fetch_with_progress(collect)
    )

    assert returncode == 0
    assert stdout == ""
    assert "Receiving objects:  50%" in stderr
    assert lines == ["Receiving objects:  50% (5/10)", "Resolving deltas: 100% (2/2)"]
    assert recorded["args"] == ("git", "fetch", "--progress", "origin")
    assert recorded["kwargs"]["cwd"] == bot_module.BASE_DIR
    assert "shell" not in recorded["kwargs"]
    assert recorded["kwargs"]["stdout"] == bot_module.asyncio.subprocess.PIPE
    assert recorded["kwargs"]["stderr"] == bot_module.asyncio.subprocess.PIPE
    assert recorded["kwargs"]["env"]["GIT_TERMINAL_PROMPT"] == "0"


def test_run_git_fetch_with_progress_kills_process_and_raises_on_timeout(monkeypatch):
    proc = _FakeStreamingGitProcess(stderr=b"", delay=0.5)

    async def fake_exec(*args, **kwargs):
        return proc

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(bot_module.run_git_fetch_with_progress(timeout=0.05))

    assert proc.killed is True
    assert proc.waited is True


def test_fetch_git_head_sha_reads_rev_parse_head(monkeypatch):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeGitProcess(stdout=b"abc1234def5678901234567890abcdef1234567890\n")

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)
    assert (
        asyncio.run(bot_module.fetch_git_head_sha())
        == "abc1234def5678901234567890abcdef1234567890"
    )
    assert calls == [("git", "rev-parse", "HEAD")]

    async def failing_exec(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", failing_exec)
    assert asyncio.run(bot_module.fetch_git_head_sha()) == ""


def test_fetch_git_update_subjects_reads_prev_head_range_without_hashes(monkeypatch):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        assert args == ("git", "log", "--format=%s%x1f%b%x1e", "--no-merges", "aaa1111..HEAD")
        return _FakeGitProcess(
            stdout="새 기능 추가\n업데이트 완료 메시지 개선\n".encode("utf-8")
        )

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)
    subjects = asyncio.run(bot_module.fetch_git_update_subjects("aaa1111"))

    assert subjects == ["새 기능 추가", "업데이트 완료 메시지 개선"]
    assert calls == [("git", "log", "--format=%s%x1f%b%x1e", "--no-merges", "aaa1111..HEAD")]
    assert "--oneline" not in calls[0]


def test_fetch_git_update_subjects_falls_back_to_latest_subject_when_range_empty(monkeypatch):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        if args[-1] == "aaa1111..HEAD":
            return _FakeGitProcess(stdout=b"")
        assert args == ("git", "log", "-1", "--format=%s%x1f%b%x1e")
        return _FakeGitProcess(stdout="업데이트 명령 추가\n".encode("utf-8"))

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)

    assert asyncio.run(bot_module.fetch_git_update_subjects("aaa1111")) == ["업데이트 명령 추가"]
    assert calls == [
        ("git", "log", "--format=%s%x1f%b%x1e", "--no-merges", "aaa1111..HEAD"),
        ("git", "log", "-1", "--format=%s%x1f%b%x1e"),
    ]


def test_fetch_git_update_subjects_falls_back_when_prev_head_missing_or_git_fails(monkeypatch):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return _FakeGitProcess(stdout="최신 커밋 제목\n".encode("utf-8"))

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(bot_module.fetch_git_update_subjects("")) == ["최신 커밋 제목"]
    assert calls == [("git", "log", "-1", "--format=%s%x1f%b%x1e")]

    async def failing_exec(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", failing_exec)
    assert asyncio.run(bot_module.fetch_git_update_subjects("aaa1111")) == []


def test_fetch_git_update_subjects_falls_back_when_range_errors(monkeypatch):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        if args[-1] == "bad..HEAD":
            return _FakeGitProcess(returncode=128, stderr=b"fatal: bad revision\n")
        assert args == ("git", "log", "-1", "--format=%s%x1f%b%x1e")
        return _FakeGitProcess(stdout="제목\n".encode("utf-8"))

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)
    assert asyncio.run(bot_module.fetch_git_update_subjects("bad")) == ["제목"]
    assert calls[-1] == ("git", "log", "-1", "--format=%s%x1f%b%x1e")


def test_clean_update_note_line_strips_hash_colon_detail_and_mentions():
    clean = bot_module.clean_update_note_line

    assert clean(
        "2adb1f6 ?검색에 구글 링크·DuckDuckGo 웹 검색 결과 추가: 위키·웹 병렬 조회, 위키 미스 시 웹 결과 임베드, 단축 입력은 위키만"
    ) == "?검색에 구글 링크·DuckDuckGo 웹 검색 결과 추가"
    # `:` 앞 요약이 너무 짧으면 자르지 않고 그대로 둔다
    assert clean("fix: 검색 오류 수정") == "fix: 검색 오류 수정"
    # 앞뒤 공백 정리 + 멘션 알림 차단
    assert clean("  @everyone 공지 추가  ") == "@\u200beveryone 공지 추가"
    assert clean("   ") == ""
    # 70자를 넘으면 말줄임표로 자른다
    long_line = clean("아주 긴 커밋 제목 " + "가나다라마바사 " * 20)
    assert long_line.endswith("…")
    assert len(long_line) <= 70


def test_format_update_notes_returns_empty_for_no_subjects():
    assert bot_module.format_update_notes([]) == []
    assert bot_module.format_update_notes(["", "   "]) == []
    assert bot_module.format_update_notes(None) == []


def test_format_update_notes_caps_at_five_lines_and_adds_more_count():
    lines = bot_module.format_update_notes([f"기능 {i} 추가" for i in range(1, 8)])
    assert lines == [
        "업데이트 내용",
        "- 기능 1 추가",
        "- 기능 2 추가",
        "- 기능 3 추가",
        "- 기능 4 추가",
        "- 기능 5 추가",
        "...외 2건",
    ]
    assert bot_module.format_update_notes(["하나", "둘"]) == [
        "업데이트 내용",
        "- 하나",
        "- 둘",
    ]


def test_format_update_notes_indents_reason_line_only_when_present():
    assert bot_module.format_update_notes(
        [
            "파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0)"
            "\n사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시",
            "볼륨 버튼 추가",
        ]
    ) == [
        "업데이트 내용",
        "- 파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0)",
        "  사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시",
        "- 볼륨 버튼 추가",
    ]
    # 사유가 비어 있거나 `사유:` 접두사가 아니면 제목만 보여 준다
    assert bot_module.format_update_notes(
        ["제목 하나\n사유:   ", "제목 둘\n이유: 사유 아님", "제목 셋"]
    ) == [
        "업데이트 내용",
        "- 제목 하나",
        "- 제목 둘",
        "- 제목 셋",
    ]
    # 사유 줄은 멘션 알림을 막고 마크다운을 이스케이프한다
    noted = bot_module.format_update_notes(["제목\n사유: @everyone *공지*"])
    assert noted == [
        "업데이트 내용",
        "- 제목",
        "  사유: @\u200beveryone \\*공지\\*",
    ]


def test_is_git_up_to_date_output_detects_english_and_korean():
    assert bot_module.is_git_up_to_date_output("Already up to date.\n") is True
    assert bot_module.is_git_up_to_date_output("Already up-to-date.\n") is True
    assert bot_module.is_git_up_to_date_output("이미 최신 상태입니다.\n") is True
    assert bot_module.is_git_up_to_date_output("Updating 111..222\nFast-forward\n") is False


def test_help_embed_lists_update_command_without_description_or_footer():
    ctx = FakeContext(FakeGuild(98, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert fields["?업데이트"] == (
        "봇 주인 전용(허용 지정 사용자 포함): 깃허브 최신 코드 받아 재시작 (업뎃, update)"
    )
    assert fields["?업데이트허용 [@멘션|ID]"] == (
        "봇 주인 전용: ?업데이트·?상태·?배터리 공통 허용 사용자 추가·목록 보기 "
        "(업뎃허용, 상태허용, allowupdate)"
    )
    assert fields["?업데이트해제 <@멘션|ID>"] == (
        "봇 주인 전용: ?업데이트·?상태·?배터리 공통 허용 해제 "
        "(업데이트금지, 업뎃해제, 업뎃금지, 상태해제, 상태금지, revokeupdate)"
    )
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert all(name.startswith("?") for name in fields)
    assert not _contains_emoji(fields["?업데이트"])
    assert not _contains_emoji("?업데이트")


def test_readme_and_env_example_document_update_command_and_owner_env():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    update_row = next(
        line for line in readme.splitlines() if line.startswith("| `/업데이트")
    )
    assert "`?업데이트`" in update_row
    assert "`?업뎃`" in update_row
    assert "`?update`" in update_row
    assert "봇 주인 전용" in update_row
    assert "`?업데이트`" in readme
    assert "BOT_OWNER_ID" in readme
    assert "git fetch --progress" in readme
    assert "git merge --ff-only" in readme
    assert "진행률" in readme

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "BOT_OWNER_ID=" in env_example


# ---------------------------------------------------------------------------
# 10-3) ?재시작 · ?입장 (Bot UI 11.0)
# ---------------------------------------------------------------------------
class _FakeJoinVoiceChannel:
    """?입장 테스트용 음성 채널. connect 호출과 권한 확인을 기록한다."""

    def __init__(
        self,
        channel_id=555,
        name="일반",
        connect_error=None,
        can_connect=True,
        can_speak=True,
    ):
        self.id = channel_id
        self.name = name
        self.connect_error = connect_error
        self.connect_calls = []
        self.permission_checks = []
        self._perms = types.SimpleNamespace(connect=can_connect, speak=can_speak)

    def permissions_for(self, member):
        self.permission_checks.append(member)
        return self._perms

    async def connect(self, **kwargs):
        self.connect_calls.append(kwargs)
        if self.connect_error is not None:
            raise self.connect_error
        vc = FakeVoiceClient()
        vc.channel = self
        return vc


class _FakeJoinVoiceClient(FakeVoiceClient):
    """?입장 테스트용 음성 클라이언트 — move_to 기록."""

    def __init__(self) -> None:
        super().__init__()
        self.move_calls = []

    async def move_to(self, channel) -> None:
        self.move_calls.append(channel)
        self.channel = channel


class _FakeVoiceMember(discord.Member):
    """isinstance(author, discord.Member) 를 통과하는 가짜 멤버."""

    def __init__(self, channel=None, member_id: int = 1, name: str = "tester") -> None:
        self._fake_voice = types.SimpleNamespace(channel=channel)
        self._fake_id = member_id
        self._fake_name = name

    @property
    def voice(self):
        return self._fake_voice

    @property
    def id(self):
        return self._fake_id

    @property
    def display_name(self):
        return self._fake_name

    @property
    def name(self):
        return self._fake_name


class _FakeJoinGuild:
    def __init__(self, guild_id: int = 350, vc=None, me=None) -> None:
        self.id = guild_id
        self.voice_client = vc
        self.me = me


def test_restart_and_join_commands_registered_as_hybrid_with_aliases(
    registered_bot, monkeypatch
):
    restart = registered_bot.get_command("재시작")
    assert restart is not None and restart.name == "재시작"
    assert set(restart.aliases) == {"restart", "리스타트", "리부트"}
    assert isinstance(restart, discord.ext.commands.HybridCommand)
    assert restart.app_command is not None
    assert restart.app_command.name == "재시작"
    assert registered_bot.tree.get_command("재시작") is not None

    join = registered_bot.get_command("입장")
    assert join is not None and join.name == "입장"
    assert set(join.aliases) == {"들어와", "소환"}
    assert isinstance(join, discord.ext.commands.HybridCommand)
    assert join.app_command is not None
    assert join.app_command.name == "입장"
    assert registered_bot.tree.get_command("입장") is not None

    # 별칭이 다른 명령과 겹치지 않는다 (?join 은 기존 ?참가 별칭으로 남는다)
    owners = {}
    for existing in registered_bot.commands:
        for alias in [existing.name, *existing.aliases]:
            owners.setdefault(alias, set()).add(existing.name)
    assert owners["재시작"] == {"재시작"}
    assert owners["restart"] == {"재시작"}
    assert owners["입장"] == {"입장"}
    assert owners["들어와"] == {"입장"}
    assert owners["소환"] == {"입장"}
    assert owners["join"] == {"참가"}

    called = []

    async def fake_handle_restart(context):
        called.append(("restart", None))

    async def fake_handle_join(context):
        called.append(("join", None))

    monkeypatch.setattr(registered_bot, "handle_restart", fake_handle_restart)
    monkeypatch.setattr(registered_bot, "handle_join", fake_handle_join)

    for content in ["?재시작", "?restart", "?리스타트", "?리부트"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid, content
        assert ctx.command.name == "재시작"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] == ("restart", None)

    for content in ["?입장", "?들어와", "?소환"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid, content
        assert ctx.command.name == "입장"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] == ("join", None)

    for reserved in ["재시작", "restart", "입장", "들어와", "소환"]:
        display, error = bot_module.validate_shortcut_name(reserved)
        assert display is None
        assert "이미 있는 명령어" in error


def test_handle_restart_rejects_non_allowed_user_without_restart(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path, owner_id=777)
    restarts = []
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    async def fail_git(*args, **kwargs):
        raise AssertionError("?재시작 에서 git 을 실행하면 안 됨")

    monkeypatch.setattr(bot_module, "_run_git", fail_git)
    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fail_git)

    ctx = FakeContext(FakeGuild(351, FakeVoiceClient()))
    ctx.author.id = 300
    # 서버 관리자 권한이 있어도 ?재시작 은 ?업데이트 허용 사용자만 쓸 수 있다
    ctx.author.guild_permissions = types.SimpleNamespace(
        administrator=True, manage_guild=True
    )

    asyncio.run(bot.handle_restart(ctx))

    assert ctx.sent[-1][0][0] == "봇 주인만 사용할 수 있는 명령어예요."
    assert len(ctx.sent) == 1
    assert restarts == []


def test_handle_restart_owner_announces_and_restarts_without_git(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=777)
    restarts = []
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    async def fail_git(*args, **kwargs):
        raise AssertionError("git pull/fetch 를 실행하면 안 됨")

    monkeypatch.setattr(bot_module, "_run_git", fail_git)
    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fail_git)

    ctx = FakeContext(
        FakeGuild(352, FakeVoiceClient()), channel=FakeChannel(4242)
    )
    ctx.author.id = 777

    asyncio.run(bot.handle_restart(ctx))

    assert restarts == ["restart"]
    assert ctx.sent[0][0][0] == "🔄 봇을 재시작할게요."
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["startup_channel_id"] == 4242
    assert "stopped_at" in record


def test_handle_restart_allows_listed_and_env_users(monkeypatch, tmp_path):
    bot = _make_update_allow_bot(monkeypatch, tmp_path, owner_id=777)
    bot_module.save_update_allowed_ids({100}, bot.update_allowed_users_path)
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "200")
    restarts = []
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    listed_ctx = FakeContext(FakeGuild(353, FakeVoiceClient()))
    listed_ctx.author.id = 100
    asyncio.run(bot.handle_restart(listed_ctx))
    assert listed_ctx.sent[0][0][0] == "🔄 봇을 재시작할게요."
    assert restarts == ["restart"]

    env_ctx = FakeContext(FakeGuild(354, FakeVoiceClient()))
    env_ctx.author.id = 200
    asyncio.run(bot.handle_restart(env_ctx))
    assert env_ctx.sent[0][0][0] == "🔄 봇을 재시작할게요."
    assert restarts == ["restart", "restart"]


def test_handle_restart_send_failure_does_not_block_restart(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=777)
    restarts = []
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    ctx = FakeContext(FakeGuild(355, FakeVoiceClient()), channel=None)
    ctx.author.id = 777
    ctx.send_error = RuntimeError("send boom")

    asyncio.run(bot.handle_restart(ctx))

    assert restarts == ["restart"]
    assert ctx.sent == []


def test_handle_restart_failure_reports_friendly_message(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path, owner_id=777)

    async def failing_restart():
        raise RuntimeError("restart boom")

    monkeypatch.setattr(bot, "restart_after_update", failing_restart)

    ctx = FakeContext(FakeGuild(356, FakeVoiceClient()))
    ctx.author.id = 777

    asyncio.run(bot.handle_restart(ctx))

    assert ctx.sent[0][0][0] == "🔄 봇을 재시작할게요."
    assert ctx.sent[-1][0][0].startswith("❌ 봇을 재시작하지 못했어요.")
    assert "restart boom" in ctx.sent[-1][0][0]


def test_handle_join_without_voice_channel_asks_to_join_first():
    bot = bot_module.MusicBot()
    ctx = FakeContext(_FakeJoinGuild())

    # 음성 채널 정보가 없는 일반 사용자
    asyncio.run(bot.handle_join(ctx))
    assert ctx.sent[-1][0][0] == "먼저 음성 채널에 들어가 주세요."

    # 음성 채널에 들어가 있지 않은 멤버
    ctx2 = FakeContext(_FakeJoinGuild())
    ctx2.author = _FakeVoiceMember(channel=None)
    asyncio.run(bot.handle_join(ctx2))
    assert ctx2.sent[-1][0][0] == "먼저 음성 채널에 들어가 주세요."


def test_handle_join_connects_when_bot_is_not_in_voice():
    bot = bot_module.MusicBot()
    channel = _FakeJoinVoiceChannel(channel_id=601, name="노래방")
    guild = _FakeJoinGuild(guild_id=357, vc=None, me=None)
    ctx = FakeContext(guild)
    ctx.author = _FakeVoiceMember(channel=channel)

    asyncio.run(bot.handle_join(ctx))

    assert len(channel.connect_calls) == 1
    assert channel.connect_calls[0] == {
        "timeout": 25.0,
        "reconnect": True,
        "self_deaf": True,
    }
    assert ctx.sent[-1][0][0] == "🔊 **노래방** 채널에 입장했어요."
    assert len(ctx.sent) == 1


def test_handle_join_reports_already_in_same_channel_without_reconnecting():
    bot = bot_module.MusicBot()
    channel = _FakeJoinVoiceChannel(channel_id=602, name="노래방")
    vc = _FakeJoinVoiceClient()
    vc.channel = channel
    guild = _FakeJoinGuild(guild_id=358, vc=vc)
    ctx = FakeContext(guild)
    ctx.author = _FakeVoiceMember(channel=channel)

    asyncio.run(bot.handle_join(ctx))

    assert ctx.sent[-1][0][0] == "이미 같은 음성 채널에 있어요."
    assert channel.connect_calls == []
    assert vc.move_calls == []


def test_handle_join_moves_bot_from_other_channel():
    bot = bot_module.MusicBot()
    other = _FakeJoinVoiceChannel(channel_id=603, name="다른방")
    target = _FakeJoinVoiceChannel(channel_id=604, name="노래방")
    vc = _FakeJoinVoiceClient()
    vc.channel = other
    guild = _FakeJoinGuild(guild_id=359, vc=vc)
    ctx = FakeContext(guild)
    ctx.author = _FakeVoiceMember(channel=target)

    asyncio.run(bot.handle_join(ctx))

    assert vc.move_calls == [target]
    assert target.connect_calls == []
    assert ctx.sent[-1][0][0] == "🔊 **노래방** 채널에 입장했어요."


def test_handle_join_permission_denied_uses_ensure_voice_message():
    bot = bot_module.MusicBot()
    channel = _FakeJoinVoiceChannel(channel_id=605, name="노래방", can_connect=False)
    guild = _FakeJoinGuild(guild_id=360, vc=None, me=object())
    ctx = FakeContext(guild)
    ctx.author = _FakeVoiceMember(channel=channel)

    asyncio.run(bot.handle_join(ctx))

    assert channel.connect_calls == []
    assert len(ctx.sent) == 1
    assert ctx.sent[-1][0][0].startswith("🎙️ 봇이 이 음성 채널에")
    assert "권한" in ctx.sent[-1][0][0]


def test_handle_join_connect_error_does_not_send_success():
    bot = bot_module.MusicBot()
    channel = _FakeJoinVoiceChannel(
        channel_id=606,
        name="노래방",
        connect_error=discord.ClientException("connect boom"),
    )
    guild = _FakeJoinGuild(guild_id=361, vc=None, me=None)
    ctx = FakeContext(guild)
    ctx.author = _FakeVoiceMember(channel=channel)

    asyncio.run(bot.handle_join(ctx))

    assert len(ctx.sent) == 1
    assert ctx.sent[-1][0][0] == "❌ 음성 채널에 연결하지 못했어요: connect boom"


def test_handle_join_without_guild_says_server_only():
    bot = bot_module.MusicBot()
    ctx = FakeContext(None)

    asyncio.run(bot.handle_join(ctx))

    assert ctx.sent[-1][0][0] == "서버에서만 사용할 수 있는 명령어예요."


def test_help_and_readme_document_restart_and_join_commands():
    music = _embed_fields(bot_module.build_help_embed("music"))
    assert "?입장" in music
    for token in ("들어와", "소환"):
        assert token in music["?입장"]
    features = _embed_fields(bot_module.build_help_embed("features"))
    assert "?재시작" in features
    for token in ("restart", "리스타트", "리부트", "봇 주인 전용"):
        assert token in features["?재시작"]

    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    join_row = next(
        line for line in readme.splitlines() if line.startswith("| `/입장`")
    )
    for token in ("`?입장`", "`?들어와`", "`?소환`", "음성 채널"):
        assert token in join_row
    restart_row = next(
        line for line in readme.splitlines() if line.startswith("| `/재시작`")
    )
    for token in ("`?재시작`", "`?restart`", "`?리스타트`", "`?리부트`", "봇 주인 전용"):
        assert token in restart_row


# ---------------------------------------------------------------------------
# 11) Bot UI 버전·시작 환영 메시지
# ---------------------------------------------------------------------------
def _make_greeting_bot(tmp_path):
    bot = _make_bot_with_fake_user("리마인")
    bot.status_file_path = str(tmp_path / ".bot_status.json")
    bot.briefing_config_path = str(tmp_path / ".briefing_config.json")
    return bot


def _patch_on_ready_deps(monkeypatch, bot, channels):
    async def fake_change_presence(*args, **kwargs):
        return None

    monkeypatch.setattr(bot, "change_presence", fake_change_presence)

    def fake_get_channel(channel_id):
        return channels.get(channel_id)

    async def fake_fetch_channel(channel_id):
        return channels.get(channel_id)

    monkeypatch.setattr(bot, "get_channel", fake_get_channel)
    monkeypatch.setattr(bot, "fetch_channel", fake_fetch_channel)


def test_on_ready_warns_once_when_js_runtime_missing(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    monkeypatch.setattr(bot_module, "detect_ytdlp_js_runtime", lambda: None)
    bot = _make_greeting_bot(tmp_path)
    _patch_on_ready_deps(monkeypatch, bot, {})

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.on_ready())
        asyncio.run(bot.on_ready())  # 재연결 때는 같은 경고를 또 찍지 않는다

    expected = (
        "JS 런타임(deno/node)이 없어요. 유튜브 403/포맷 오류 방지를 위해 실행 권장: "
        'pip install -U "yt-dlp[default]" && pkg install -y nodejs'
    )
    messages = [record.getMessage() for record in caplog.records]
    assert messages.count(expected) == 1


def test_on_ready_does_not_warn_when_js_runtime_present(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    monkeypatch.setattr(bot_module, "detect_ytdlp_js_runtime", lambda: "node")
    bot = _make_greeting_bot(tmp_path)
    _patch_on_ready_deps(monkeypatch, bot, {})

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.on_ready())

    assert not any("JS 런타임" in record.getMessage() for record in caplog.records)


def test_setup_termux_installs_nodejs_and_ytdlp_default():
    script = (PROJECT_ROOT / "setup_termux.sh").read_text(encoding="utf-8")
    assert "nodejs" in script
    assert 'pkg install -y' in script and "nodejs" in script
    assert 'yt-dlp[default]' in script


def test_version_file_exists_with_10_2():
    version_path = PROJECT_ROOT / "VERSION"
    assert version_path.read_text(encoding="utf-8") == "17.4\n"
    assert bot_module.load_bot_ui_version() == "17.4"
    assert bot_module.format_bot_ui_version() == "Bot UI 17.4"
    assert bot_module.DEFAULT_BOT_UI_VERSION == "17.4"


def test_load_bot_ui_version_reads_strips_and_falls_back(tmp_path, monkeypatch):
    version_file = tmp_path / "VERSION"
    version_file.write_text("6.0\n", encoding="utf-8")
    assert bot_module.load_bot_ui_version(str(version_file)) == "6.0"

    version_file.write_text("  13.4  \n\n", encoding="utf-8")
    assert bot_module.load_bot_ui_version(str(version_file)) == "13.4"

    monkeypatch.setattr(bot_module, "VERSION_FILE", str(version_file))
    assert bot_module.load_bot_ui_version() == "13.4"

    version_file.write_text("   \n", encoding="utf-8")
    assert bot_module.load_bot_ui_version() == bot_module.DEFAULT_BOT_UI_VERSION == "17.4"

    missing = tmp_path / "missing" / "VERSION"
    assert bot_module.load_bot_ui_version(str(missing)) == "17.4"


def test_to_bold_digits_and_format_startup_greeting():
    assert bot_module._to_bold_digits("6.0") == "𝟔.𝟎"
    assert bot_module._to_bold_digits("12.44") == "𝟏𝟐.𝟒𝟒"
    assert bot_module._to_bold_digits("6.0-beta") == "𝟔.𝟎-beta"
    assert bot_module._to_script_text("Bot UI") == "𝓑𝓸𝓽 𝓤𝓘"
    assert bot_module.BOT_UI_DISPLAY_NAME == "𝓑𝓸𝓽 𝓤𝓘"
    assert bot_module.format_startup_greeting("6.0") == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟔.𝟎*"
    assert bot_module.format_startup_greeting("6.1") == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟔.𝟏*"
    assert bot_module.format_startup_greeting("7.0") == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟕.𝟎*"
    # version 생략 시 VERSION 파일(13.1)을 읽는다
    assert bot_module.format_startup_greeting() == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*"
    assert bot_module.format_startup_greeting("9.0") == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟗.𝟎*"


def test_format_bot_ui_brand_matches_welcome_style():
    assert bot_module.format_bot_ui_brand() == "𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*"
    assert bot_module.format_bot_ui_brand("9.0") == "𝓑𝓸𝓽 𝓤𝓘 *𝟗.𝟎*"
    assert bot_module.format_bot_ui_brand("6.0") == "𝓑𝓸𝓽 𝓤𝓘 *𝟔.𝟎*"
    assert bot_module.format_bot_ui_brand("7.0") == "𝓑𝓸𝓽 𝓤𝓘 *𝟕.𝟎*"


def test_version_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("버전")

    assert command is not None
    assert command.name == "버전"
    assert set(command.aliases) == {"version", "ver"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "버전"
    assert list(command.app_command.parameters) == []
    assert registered_bot.tree.get_command("버전") is not None

    # `v` 는 볼륨 별칭 그대로 두고 버전 별칭과 겹치지 않는다
    volume = registered_bot.get_command("볼륨")
    assert volume is not None
    assert "v" in volume.aliases
    assert "v" not in command.aliases
    assert "version" not in volume.aliases
    assert "ver" not in volume.aliases

    called = []

    async def fake_handle_version(context):
        called.append(context)

    monkeypatch.setattr(registered_bot, "handle_version", fake_handle_version)

    for content in ["?버전", "?version", "?ver"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "버전"
        assert ctx.invoked_with == content[1:]
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] is ctx
    assert len(called) == 3

    ctx = asyncio.run(registered_bot.get_context(_make_prefix_message("?v 30")))
    assert ctx.valid
    assert ctx.command.name == "볼륨"


def test_version_command_replies_with_styled_bot_ui_version_only():
    ctx = FakeContext(FakeGuild(95, FakeVoiceClient()), channel=FakeChannel())

    asyncio.run(bot_module.version_command.callback(ctx))

    args, kwargs = ctx.sent[-1]
    assert args == ("𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*",)
    assert kwargs == {}
    assert not _contains_emoji(args[0])


def test_version_command_reflects_changed_version_file(tmp_path, monkeypatch):
    changed = tmp_path / "VERSION"
    changed.write_text("9.6\n", encoding="utf-8")
    monkeypatch.setattr(bot_module, "VERSION_FILE", str(changed))
    ctx = FakeContext(FakeGuild(96, FakeVoiceClient()), channel=FakeChannel())

    asyncio.run(bot_module.version_command.callback(ctx))

    assert ctx.sent[-1] == (("𝓑𝓸𝓽 𝓤𝓘 *𝟗.𝟔*",), {})


def test_help_embed_lists_version_command_without_description_or_footer():
    ctx = FakeContext(FakeGuild(97, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert fields["?버전"] == "현재 Bot UI 버전 확인 (version, ver)"
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert not _contains_emoji("?버전")
    assert not _contains_emoji(fields["?버전"])
    assert all(name.startswith("?") for name in fields)


def test_readme_documents_version_command():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    version_row = next(
        line for line in readme.splitlines() if line.startswith("| `/버전`")
    )
    assert "`?버전`" in version_row
    assert "`?version`" in version_row
    assert "`?ver`" in version_row
    assert "𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*" in version_row


def test_status_record_preserves_startup_channel_id_across_writes(tmp_path):
    status_path = tmp_path / ".bot_status.json"
    assert bot_module.save_startup_channel_id(4242, str(status_path)) is True
    assert bot_module.read_status_record(str(status_path)) == {"startup_channel_id": 4242}

    assert bot_module.write_status_record(str(status_path), last_alive_at=1000.0)
    assert bot_module.read_status_record(str(status_path)) == {
        "last_alive_at": 1000.0,
        "startup_channel_id": 4242,
    }

    assert bot_module.write_status_record(
        str(status_path), last_alive_at=1200.0, stopped_at=1200.0
    )
    assert bot_module.read_status_record(str(status_path)) == {
        "last_alive_at": 1200.0,
        "stopped_at": 1200.0,
        "startup_channel_id": 4242,
    }

    assert bot_module.save_startup_channel_id("5555", str(status_path)) is True
    record = bot_module.read_status_record(str(status_path))
    assert record["startup_channel_id"] == 5555
    assert record["last_alive_at"] == 1200.0

    assert bot_module.save_startup_channel_id(0, str(status_path)) is False
    assert bot_module.save_startup_channel_id("abc", str(status_path)) is False
    assert bot_module.save_startup_channel_id(None, str(status_path)) is False
    assert bot_module.read_status_record(str(status_path))["startup_channel_id"] == 5555


def test_on_ready_sends_startup_greeting_once_and_skips_on_reconnect(tmp_path, monkeypatch):
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _make_greeting_bot(tmp_path)
    # Bot UI 16.6: 이 테스트는 환영 메시지만 본다 — 현재 버전은 이미 업데이트 안내했다고 표시해 둔다
    bot_module.save_announced_version(bot_module.load_bot_ui_version(), bot.status_file_path)
    channel = FakeChannel(1111)
    _patch_on_ready_deps(monkeypatch, bot, {1111: channel})
    monkeypatch.setenv("WELCOME_CHANNEL_ID", "1111")

    asyncio.run(bot.on_ready())
    asyncio.run(bot.on_ready())  # 게이트웨이 재연결 시뮬레이션

    assert len(channel.sent) == 1
    assert channel.sent[0]["content"] == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*"
    assert bot_module.format_startup_greeting() == "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*"
    assert bot._startup_greeting_sent is True


@pytest.mark.parametrize(
    "welcome_env,saved_startup,briefing_channel,expected",
    [
        ("111", 222, 333, 111),  # WELCOME_CHANNEL_ID 최우선
        (None, 222, 333, 222),   # 저장된 ?업데이트 채널
        (None, None, 333, 333),  # 브리핑 채널
        (None, None, None, None),  # 아무 채널도 없으면 조용히 건너뜀
    ],
)
def test_on_ready_startup_greeting_channel_priority(
    tmp_path, monkeypatch, caplog, welcome_env, saved_startup, briefing_channel, expected
):
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    if welcome_env is not None:
        monkeypatch.setenv("WELCOME_CHANNEL_ID", welcome_env)
    bot = _make_greeting_bot(tmp_path)
    # Bot UI 16.6: 이 테스트는 환영 메시지 채널 우선순위만 본다 — 업데이트 안내는 따로 검증한다
    bot_module.save_announced_version(bot_module.load_bot_ui_version(), bot.status_file_path)
    if saved_startup is not None:
        bot_module.save_startup_channel_id(saved_startup, bot.status_file_path)
    if briefing_channel is not None:
        bot_module.write_briefing_config(
            {
                "guilds": {
                    "42": {"channel_id": briefing_channel, "hour": 7, "minute": 0}
                },
                "last_sent": {},
            },
            bot.briefing_config_path,
        )
    channels = {
        111: FakeChannel(111),
        222: FakeChannel(222),
        333: FakeChannel(333),
    }
    _patch_on_ready_deps(monkeypatch, bot, channels)

    with caplog.at_level(logging.DEBUG, logger="music-bot"):
        asyncio.run(bot.on_ready())

    if expected is None:
        assert all(not ch.sent for ch in channels.values())
        assert any(
            "환영 메시지를 보낼 채널이 없어" in record.getMessage()
            for record in caplog.records
        )
    else:
        assert channels[expected].sent == [
            {"content": "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*"}
        ]
        assert all(
            not ch.sent for cid, ch in channels.items() if cid != expected
        )


@pytest.mark.parametrize(
    "error",
    [
        discord.Forbidden(FakeHTTPResponse(403, "Forbidden"), "Missing Permissions"),
        discord.NotFound(
            FakeHTTPResponse(404, "Not Found"),
            {"code": 10003, "message": "Unknown Channel"},
        ),
        discord.HTTPException(FakeHTTPResponse(500, "Server Error"), "boom"),
    ],
)
def test_on_ready_catches_startup_greeting_send_failure(
    tmp_path, monkeypatch, caplog, error
):
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _make_greeting_bot(tmp_path)
    monkeypatch.setenv("WELCOME_CHANNEL_ID", "444")

    class FailingChannel:
        id = 444

        async def send(self, *args, **kwargs):
            raise error

    _patch_on_ready_deps(monkeypatch, bot, {444: FailingChannel()})

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.on_ready())

    assert bot._startup_greeting_sent is True
    assert any(
        "시작 환영 메시지 전송 실패" in record.getMessage()
        for record in caplog.records
    )


def test_handle_update_saves_invoked_channel_as_startup_channel_id(
    monkeypatch, tmp_path
):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    ctx = FakeEditableContext(
        FakeGuild(320, FakeVoiceClient()), channel=FakeChannel(4242)
    )
    restarts = []

    _patch_update_success(monkeypatch)
    monkeypatch.setattr(bot_module, "restart_process", lambda: restarts.append("restart"))

    asyncio.run(bot.handle_update(ctx))

    assert restarts == ["restart"]
    record = bot_module.read_status_record(bot.status_file_path)
    assert record["startup_channel_id"] == 4242
    # 정상 종료 표시를 남겨도 startup_channel_id 는 그대로 남는다
    assert "stopped_at" in record


def test_status_and_help_display_bot_ui_version(tmp_path, monkeypatch):
    bot = _status_bot_with_tmp_file(tmp_path, name="리마인")
    bot.record_startup_status(now=1000.0)
    _set_status_fake_metrics(monkeypatch)

    embed = bot.build_status_embed()
    assert _embed_fields(embed)["버전"] == "Bot UI 17.4"

    # VERSION 파일이 바뀌면 다음 조회부터 새 버전이 표시된다
    changed = tmp_path / "VERSION"
    changed.write_text("9.6\n", encoding="utf-8")
    monkeypatch.setattr(bot_module, "VERSION_FILE", str(changed))
    assert _embed_fields(bot.build_status_embed())["버전"] == "Bot UI 9.6"

    ctx = FakeContext(FakeGuild(99, FakeVoiceClient()))
    asyncio.run(bot_module.help_command.callback(ctx))
    help_embed = ctx.sent[-1][1]["embed"]
    assert help_embed.title == "음악 명령어 · Bot UI 9.6"
    assert getattr(help_embed.footer, "text", None) in (None, "")


def test_readme_and_env_example_document_bot_ui_version_and_welcome_channel():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "VERSION" in readme
    assert "Bot UI" in readme
    assert "17.4" in readme
    assert "7.1" not in readme.replace("17.4", "").replace("17.1", "")
    assert "6.3" not in readme.replace("17.4", "")
    assert "6.2" not in readme.replace("17.4", "")
    assert "5.3" not in readme.replace("17.4", "").replace("15.3", "")
    assert "X.0 → X.1 → X.2 → X.3 → X.4 → X.5 → (X+1).0" in readme
    assert ".5" in readme
    assert "WELCOME_CHANNEL_ID" in readme
    assert "+0.1" in readme
    assert "+1.0" in readme
    assert "환영합니다" in readme

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "WELCOME_CHANNEL_ID=" in env_example
    assert "*𝟏𝟕.𝟒*" in env_example
    assert "*𝟔.𝟑*" not in env_example


# ---------------------------------------------------------------------------
# 12) 사용자별 노래 단축어 (?단축어)
# ---------------------------------------------------------------------------
def _make_shortcut_context(
    user_id: int,
    display_name: str = "tester",
    guild_id: int = 95,
    content: str | None = None,
):
    channel = FakeChannel()
    ctx = FakeContext(FakeGuild(guild_id, FakeVoiceClient()), channel=channel)
    ctx.author = FakeUser(display_name)
    ctx.author.id = user_id
    if content is not None:
        ctx.message = types.SimpleNamespace(content=content)
    return ctx


def _make_shortcut_bot(tmp_path):
    bot = bot_module.MusicBot()
    bot.shortcuts_path = str(tmp_path / ".shortcuts.json")
    return bot


def test_shortcut_storage_read_write_roundtrip_and_corruption(tmp_path):
    path = tmp_path / ".shortcuts.json"
    assert bot_module.read_shortcuts(str(path)) == {"users": {}}

    data = {"users": {"111": {"n": {"name": "N", "query": "엔믹스 노래"}}}}
    assert bot_module.write_shortcuts(data, str(path)) is True
    assert not (tmp_path / ".shortcuts.json.tmp").exists()
    assert bot_module.read_shortcuts(str(path)) == data
    assert json.loads(path.read_text(encoding="utf-8")) == data

    # 깨진 파일·잘못된 구조는 빈 저장소로 시작한다
    path.write_text("{not json", encoding="utf-8")
    assert bot_module.read_shortcuts(str(path)) == {"users": {}}
    path.write_text("[]", encoding="utf-8")
    assert bot_module.read_shortcuts(str(path)) == {"users": {}}
    path.write_text("null", encoding="utf-8")
    assert bot_module.read_shortcuts(str(path)) == {"users": {}}

    # 예전 guilds 구조만 있으면 무시하고 빈 users 로 시작한다
    path.write_text(
        json.dumps(
            {"guilds": {"95": {"n": {"name": "N", "query": "엔믹스 노래"}}}}
        ),
        encoding="utf-8",
    )
    assert bot_module.read_shortcuts(str(path)) == {"users": {}}

    # users 와 guilds 가 함께 있어도 users 만 읽는다
    path.write_text(
        json.dumps(
            {
                "guilds": {"95": {"n": {"name": "N", "query": "옛것"}}},
                "users": {"1": {"n": {"name": "N", "query": "엔믹스 노래"}}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert bot_module.read_shortcuts(str(path)) == {
        "users": {"1": {"n": {"name": "N", "query": "엔믹스 노래"}}}
    }

    # 저장소 폴더가 없으면 저장 실패를 False 로 돌려준다
    missing = tmp_path / "missing" / ".shortcuts.json"
    assert bot_module.write_shortcuts(data, str(missing)) is False


def test_normalize_shortcut_name_strips_prefix_trims_and_lowercases():
    assert bot_module.normalize_shortcut_name("?N") == "n"
    assert bot_module.normalize_shortcut_name("  N  ") == "n"
    assert bot_module.normalize_shortcut_name("?엔믹스") == "엔믹스"
    assert bot_module.normalize_shortcut_name("??N") == "n"
    assert bot_module.normalize_shortcut_name("") == ""
    assert bot_module.normalize_shortcut_name("?") == ""
    assert bot_module.normalize_shortcut_name(None) == ""


def test_lookup_shortcut_is_case_insensitive_per_user():
    data = {
        "users": {
            "1": {"n": {"name": "N", "query": "엔믹스 노래"}},
            "2": {"n": {"name": "n", "query": "아이유 좋은날"}},
        }
    }

    assert bot_module.lookup_shortcut(data, 1, "N") == {
        "name": "N",
        "query": "엔믹스 노래",
    }
    assert bot_module.lookup_shortcut(data, 1, "n") == {
        "name": "N",
        "query": "엔믹스 노래",
    }
    assert bot_module.lookup_shortcut(data, 1, "?N") == {
        "name": "N",
        "query": "엔믹스 노래",
    }
    assert bot_module.lookup_shortcut(data, "2", "N") == {
        "name": "n",
        "query": "아이유 좋은날",
    }
    assert bot_module.lookup_shortcut(data, 3, "N") is None
    assert bot_module.lookup_shortcut(data, 1, "X") is None
    assert bot_module.lookup_shortcut(data, 1, "") is None


def test_validate_shortcut_name_accepts_harmless_and_rejects_reserved_or_bad():
    assert bot_module.validate_shortcut_name("N") == ("N", None)
    assert bot_module.validate_shortcut_name("?N") == ("N", None)
    assert bot_module.validate_shortcut_name("엔믹스") == ("엔믹스", None)
    assert bot_module.validate_shortcut_name("a" * 20) == ("a" * 20, None)

    # 이미 있는 명령어·별칭은 대소문자 구분 없이 막는다
    for reserved in [
        "재생",
        "p",
        "P",
        "play",
        "Play",
        "v",
        "vol",
        "버전",
        "상태",
        "검색",
        "급식",
        "시간표",
        "브리핑",
        "업데이트",
        "도움말",
        "단축어",
        "단축",
        "shortcut",
        "목록",
        "help",
    ]:
        display, error = bot_module.validate_shortcut_name(reserved)
        assert display is None
        assert "이미 있는 명령어" in error

    for bad in ["", "   ", "?", "??", "내 곡", "a" * 21]:
        display, error = bot_module.validate_shortcut_name(bad)
        assert display is None
        assert error


def test_shortcut_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("단축어")
    assert command is not None
    assert command.name == "단축어"
    assert set(command.aliases) == {"shortcut", "단축"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "단축어"
    assert registered_bot.tree.get_command("단축어") is not None

    called = []

    async def fake_handle_shortcut(context, option=""):
        called.append((context, option))

    monkeypatch.setattr(registered_bot, "handle_shortcut", fake_handle_shortcut)

    contents = [
        "?단축어",
        "?단축어 목록",
        "?단축어 설정 N 엔믹스 노래",
        "?단축어 설정",
        "?단축어 설정 삭제 N",
        "?단축어 추가 N 엔믹스 노래",
        "?단축어 삭제 N",
    ]
    for content in contents:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "단축어"
        asyncio.run(registered_bot.invoke(ctx))

    assert [option for _, option in called] == [
        "",
        "목록",
        "설정 N 엔믹스 노래",
        "설정",
        "설정 삭제 N",
        "추가 N 엔믹스 노래",
        "삭제 N",
    ]

    for content in ["?shortcut", "?단축"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "단축어"


def test_handle_shortcut_add_list_delete_flow(tmp_path):
    bot = _make_shortcut_bot(tmp_path)
    ctx = _make_shortcut_context(101, "성빈")

    asyncio.run(bot.handle_shortcut(ctx, ""))
    assert ctx.sent[-1] == (("저장된 단축어가 없어요.",), {})

    asyncio.run(bot.handle_shortcut(ctx, "추가 N 엔믹스 노래"))
    assert ctx.sent[-1] == (("단축어 ?N -> 엔믹스 노래 저장했어요.",), {})
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {
        "users": {"101": {"n": {"name": "N", "query": "엔믹스 노래"}}}
    }

    # 목록 (빼기 ?단축어 와 ?단축어 목록 모두 같은 내용)
    asyncio.run(bot.handle_shortcut(ctx, "목록"))
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "성빈님의 단축어"
    assert "`?N` -> 엔믹스 노래" in embed.description
    assert not _contains_emoji(embed.description)
    assert getattr(embed.footer, "text", None) in (None, "")

    asyncio.run(bot.handle_shortcut(ctx, ""))
    embed_bare = ctx.sent[-1][1]["embed"]
    assert embed_bare.title == "성빈님의 단축어"
    assert embed_bare.description == embed.description

    # 다시 저장하면 덮어쓰고, 대소문자 무시 키(n)에 화면 이름(N)은 대문자 유지
    asyncio.run(bot.handle_shortcut(ctx, "추가 ?N 뉴진스 하입보이"))
    assert ctx.sent[-1] == (("단축어 ?N -> 뉴진스 하입보이 저장했어요.",), {})
    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert list(data["users"]["101"]) == ["n"]
    assert data["users"]["101"]["n"] == {
        "name": "N",
        "query": "뉴진스 하입보이",
    }

    # 삭제: 없는 이름 안내 → 있는 이름(소문자 n 으로 불러도 저장된 표시 이름 N 으로 확인)
    asyncio.run(bot.handle_shortcut(ctx, "추가 K 아이유"))
    asyncio.run(bot.handle_shortcut(ctx, "삭제 X"))
    assert "찾지 못했어요" in ctx.sent[-1][0][0]
    asyncio.run(bot.handle_shortcut(ctx, "삭제 n"))
    assert ctx.sent[-1] == (("단축어 ?N 삭제했어요.",), {})
    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert list(data["users"]["101"]) == ["k"]

    # 삭제 별칭 제거 · del · rm
    for index, action in enumerate(["제거", "del", "rm"]):
        name = f"T{index}"
        asyncio.run(bot.handle_shortcut(ctx, f"추가 {name} 태연"))
        asyncio.run(bot.handle_shortcut(ctx, f"{action} {name}"))
        assert ctx.sent[-1] == ((f"단축어 ?{name} 삭제했어요.",), {})

    asyncio.run(bot.handle_shortcut(ctx, "삭제 K"))
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {"users": {}}
    asyncio.run(bot.handle_shortcut(ctx, "삭제 K"))
    assert ctx.sent[-1] == (("저장된 단축어가 없어요.",), {})

    # 검색어를 빼면 저장하지 않는다
    asyncio.run(bot.handle_shortcut(ctx, "추가 M"))
    assert "검색어나 URL을 함께 입력해 주세요" in ctx.sent[-1][0][0]
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {"users": {}}

    # URL · 플레이리스트는 띄어쓰기 없이 그대로 보존한다
    url = "https://www.youtube.com/playlist?list=PL123"
    asyncio.run(bot.handle_shortcut(ctx, f"추가 리스트 {url}"))
    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert data["users"]["101"]["리스트"]["query"] == url


def test_handle_shortcut_setting_action_lists_usage_and_deletes(tmp_path):
    bot = _make_shortcut_bot(tmp_path)
    ctx = _make_shortcut_context(102, "윤재")

    # ?단축어 설정 (인자 없음) → 빈 목록 + 사용법
    asyncio.run(bot.handle_shortcut(ctx, "설정"))
    text = ctx.sent[-1][0][0]
    assert "저장된 단축어가 없어요." in text
    assert "?단축어 설정 N 엔믹스 노래" in text
    assert "?단축어 삭제 N" in text

    # ?단축어 설정 N 엔믹스 노래 → 추가와 같다
    asyncio.run(bot.handle_shortcut(ctx, "설정 N 엔믹스 노래"))
    assert ctx.sent[-1] == (("단축어 ?N -> 엔믹스 노래 저장했어요.",), {})

    # ?단축어 설정 → 현재 목록 + 사용법
    asyncio.run(bot.handle_shortcut(ctx, "설정"))
    embed = ctx.sent[-1][1]["embed"]
    assert embed.title == "윤재님의 단축어"
    assert "`?N` -> 엔믹스 노래" in embed.description
    usage = _embed_fields(embed)["사용법"]
    assert "?단축어 설정 N 엔믹스 노래" in usage
    assert "?단축어 삭제 N" in usage
    assert not _contains_emoji(usage)

    # 이름만 적고 검색어를 빼면 안내
    asyncio.run(bot.handle_shortcut(ctx, "설정 M"))
    assert "검색어나 URL을 함께 입력해 주세요" in ctx.sent[-1][0][0]

    # ?단축어 설정 삭제 N → 삭제
    asyncio.run(bot.handle_shortcut(ctx, "설정 삭제 N"))
    assert ctx.sent[-1] == (("단축어 ?N 삭제했어요.",), {})
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {"users": {}}

    asyncio.run(bot.handle_shortcut(ctx, "목록"))
    assert ctx.sent[-1] == (("저장된 단축어가 없어요.",), {})


def test_handle_shortcut_rejects_reserved_names_dm_and_save_failure(tmp_path):
    bot = _make_shortcut_bot(tmp_path)
    ctx = _make_shortcut_context(103, "성빈")

    asyncio.run(bot.handle_shortcut(ctx, "설정 재생 아이유"))
    assert "이미 있는 명령어" in ctx.sent[-1][0][0]
    asyncio.run(bot.handle_shortcut(ctx, "설정 p 아이유"))
    assert "이미 있는 명령어" in ctx.sent[-1][0][0]
    assert not (tmp_path / ".shortcuts.json").exists()

    # 길드 없는 DM 은 짧게 안내하고 저장하지 않는다
    dm = FakeContext(None, channel=FakeChannel())
    dm.author = ctx.author
    asyncio.run(bot.handle_shortcut(dm, "설정 N 엔믹스 노래"))
    assert dm.sent[-1] == (
        ("이 명령어는 서버 채널에서만 사용할 수 있어요.",),
        {},
    )
    assert not (tmp_path / ".shortcuts.json").exists()

    # 알 수 없는 동작은 사용법 안내
    asyncio.run(bot.handle_shortcut(ctx, "이상한동작"))
    assert "알 수 없는 단축어 명령" in ctx.sent[-1][0][0]

    # 저장에 실패하면 짧게 안내
    bot.shortcuts_path = str(tmp_path / "missing" / ".shortcuts.json")
    asyncio.run(bot.handle_shortcut(ctx, "설정 N 엔믹스 노래"))
    assert "저장하지 못했어요" in ctx.sent[-1][0][0]


def test_command_not_found_plays_single_letter_shortcut_before_wiki(tmp_path, monkeypatch):
    bot = _make_shortcut_bot(tmp_path)
    owner = _make_shortcut_context(201, "성빈")
    asyncio.run(bot.handle_shortcut(owner, "설정 N 엔믹스 노래"))

    play_calls = []

    async def fake_handle_play(context, query):
        play_calls.append((context, query))

    async def forbidden(*args, **kwargs):
        raise AssertionError("단축어가 매칭되면 위키·웹 검색을 호출하지 않는다")

    monkeypatch.setattr(bot, "handle_play", fake_handle_play)
    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", forbidden)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", forbidden)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", forbidden)

    ctx_upper = _make_shortcut_context(201, "성빈", content="?N")
    ctx_lower = _make_shortcut_context(201, "성빈", content="?n")
    asyncio.run(
        bot.on_command_error(ctx_upper, bot_module.commands.CommandNotFound("?N"))
    )
    asyncio.run(
        bot.on_command_error(ctx_lower, bot_module.commands.CommandNotFound("?n"))
    )

    assert play_calls == [(ctx_upper, "엔믹스 노래"), (ctx_lower, "엔믹스 노래")]
    assert ctx_upper.sent == []
    assert ctx_lower.sent == []


def test_command_not_found_shortcut_takes_priority_over_wiki_for_longer_name(
    tmp_path, monkeypatch
):
    bot = _make_shortcut_bot(tmp_path)
    owner = _make_shortcut_context(202, "성빈")
    asyncio.run(bot.handle_shortcut(owner, "설정 텐코시부키 엔믹스 직캠"))

    play_calls = []

    async def fake_handle_play(context, query):
        play_calls.append((context, query))

    async def forbidden(*args, **kwargs):
        raise AssertionError("단축어가 매칭되면 위키·웹 검색을 호출하지 않는다")

    monkeypatch.setattr(bot, "handle_play", fake_handle_play)
    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", forbidden)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", forbidden)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", forbidden)

    ctx = _make_shortcut_context(202, "성빈", content="?텐코시부키")
    asyncio.run(
        bot.on_command_error(ctx, bot_module.commands.CommandNotFound("?텐코시부키"))
    )

    assert play_calls == [(ctx, "엔믹스 직캠")]
    assert ctx.sent == []


def test_command_not_found_without_shortcut_still_falls_through_to_wiki(
    tmp_path, monkeypatch
):
    bot = _make_shortcut_bot(tmp_path)
    owner = _make_shortcut_context(203, "성빈")
    asyncio.run(bot.handle_shortcut(owner, "설정 N 엔믹스 노래"))

    wiki_calls = []
    web_calls = []

    async def fake_fetch(query, **kwargs):
        wiki_calls.append(query)
        raise bot_module.WikiError(
            bot_module.WIKI_NOT_FOUND_MESSAGE, not_found=True
        )

    async def fake_web(query, **kwargs):
        web_calls.append((query, kwargs))
        return []

    async def fake_image(query, **kwargs):
        return None

    async def fake_handle_play(context, query):
        raise AssertionError("단축어가 없으면 재생을 호출하지 않는다")

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", fake_image)
    monkeypatch.setattr(bot, "handle_play", fake_handle_play)

    ctx = _make_shortcut_context(203, "성빈", content="?텐코시부키")
    asyncio.run(
        bot.on_command_error(ctx, bot_module.commands.CommandNotFound("?텐코시부키"))
    )

    assert wiki_calls == ["텐코시부키"]
    assert web_calls == [("텐코시부키", {"limit": 3})]


def test_two_users_have_separate_shortcuts_for_same_name(tmp_path, monkeypatch):
    bot = _make_shortcut_bot(tmp_path)
    ctx_seongbin = _make_shortcut_context(301, "성빈")
    ctx_yoonjae = _make_shortcut_context(302, "윤재")

    asyncio.run(bot.handle_shortcut(ctx_seongbin, "설정 N 엔믹스 노래"))
    asyncio.run(bot.handle_shortcut(ctx_yoonjae, "설정 N 아이유 좋은날"))

    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert data["users"]["301"]["n"] == {"name": "N", "query": "엔믹스 노래"}
    assert data["users"]["302"]["n"] == {
        "name": "N",
        "query": "아이유 좋은날",
    }

    # 목록도 각자 자기 단축어만 보여 준다
    asyncio.run(bot.handle_shortcut(ctx_seongbin, "목록"))
    embed_seongbin = ctx_seongbin.sent[-1][1]["embed"]
    assert embed_seongbin.title == "성빈님의 단축어"
    assert "엔믹스 노래" in embed_seongbin.description
    assert "아이유 좋은날" not in embed_seongbin.description

    asyncio.run(bot.handle_shortcut(ctx_yoonjae, "목록"))
    embed_yoonjae = ctx_yoonjae.sent[-1][1]["embed"]
    assert embed_yoonjae.title == "윤재님의 단축어"
    assert "아이유 좋은날" in embed_yoonjae.description
    assert "엔믹스 노래" not in embed_yoonjae.description

    # 같은 ?N 을 쳐도 각자 자기 노래가 재생된다
    play_calls = []

    async def fake_handle_play(context, query):
        play_calls.append((context.author.id, query))

    monkeypatch.setattr(bot, "handle_play", fake_handle_play)

    msg_seongbin = _make_shortcut_context(301, "성빈", content="?N")
    msg_yoonjae = _make_shortcut_context(302, "윤재", content="?N")
    asyncio.run(
        bot.on_command_error(
            msg_seongbin, bot_module.commands.CommandNotFound("?N")
        )
    )
    asyncio.run(
        bot.on_command_error(msg_yoonjae, bot_module.commands.CommandNotFound("?N"))
    )

    assert play_calls == [(301, "엔믹스 노래"), (302, "아이유 좋은날")]

    # 다른 사람만 가진 단축어 이름은 내 단축어로 잡히지 않고 위키 단축 검색으로 넘어간다
    asyncio.run(bot.handle_shortcut(ctx_seongbin, "설정 텐코시부키 엔믹스 직캠"))

    wiki_calls = []

    async def fake_fetch(query, **kwargs):
        wiki_calls.append(query)
        raise bot_module.WikiError(
            bot_module.WIKI_NOT_FOUND_MESSAGE, not_found=True
        )

    async def fake_web(query, **kwargs):
        return []

    async def fake_image(query, **kwargs):
        return None

    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", fake_fetch)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", fake_web)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", fake_image)

    other_user_msg = _make_shortcut_context(302, "윤재", content="?텐코시부키")
    asyncio.run(
        bot.on_command_error(
            other_user_msg, bot_module.commands.CommandNotFound("?텐코시부키")
        )
    )
    assert wiki_calls == ["텐코시부키"]
    assert play_calls == [(301, "엔믹스 노래"), (302, "아이유 좋은날")]

    # 소유자(301)가 치면 위키가 아니라 자기 단축어로 재생된다
    owner_msg = _make_shortcut_context(301, "성빈", content="?텐코시부키")
    asyncio.run(
        bot.on_command_error(
            owner_msg, bot_module.commands.CommandNotFound("?텐코시부키")
        )
    )
    assert play_calls[-1] == (301, "엔믹스 직캠")
    assert wiki_calls == ["텐코시부키"]


def test_help_embed_lists_shortcut_command_without_emoji():
    ctx = FakeContext(FakeGuild(98, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx))

    embed = ctx.sent[-1][1]["embed"]
    fields = _embed_fields(embed)
    shortcut_keys = [name for name in fields if name.startswith("?단축어")]
    assert len(shortcut_keys) == 1
    key = shortcut_keys[0]
    assert key == "?단축어 설정 <이름> <검색어|URL>"
    assert "?단축어" in fields[key]
    assert "?단축어 삭제" in fields[key]
    assert "?단축어 전체" in fields[key]
    assert "@유저" in fields[key]
    assert "관리자" in fields[key]
    assert not _contains_emoji(key)
    assert not _contains_emoji(fields[key])
    assert embed.description is None
    assert getattr(embed.footer, "text", None) in (None, "")
    assert all(name.startswith("?") for name in fields)


def test_readme_and_gitignore_document_shortcuts():
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "| `/단축어`" in readme
    assert "`?단축어`" in readme
    assert "`?단축어 설정 N 엔믹스 노래`" in readme
    assert "`?단축어 삭제 N`" in readme
    assert "`?shortcut`" in readme
    assert "`.shortcuts.json`" in readme
    assert "사람마다 개인 전용" in readme
    assert "`?단축어 전체`" in readme
    assert "<@유저|ID>" in readme
    assert "관리자만 사용할 수 있어요." in readme
    assert "관리자만 다른 사람의 단축어를 관리할 수 있어요." in readme
    assert "관리자 본인에게만" in readme
    assert "ephemeral" in readme
    assert "DM" in readme

    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".shortcuts.json" in gitignore


# ---------------------------------------------------------------------------
# 13) 관리자·봇 주인 단축어 제어 (Bot UI 7.0)
# ---------------------------------------------------------------------------
def _is_allowed_mentions_none(allowed_mentions) -> bool:
    """AllowedMentions.none() 과 같은지 확인한다 (인스턴스 동등 비교가 없어 to_dict 로 본다)."""
    return (
        isinstance(allowed_mentions, discord.AllowedMentions)
        and allowed_mentions.to_dict() == {"parse": []}
    )


def _make_admin_shortcut_context(
    user_id: int,
    display_name: str = "관리자",
    *,
    guild_id: int = 95,
    administrator: bool = False,
    manage_guild: bool = False,
    members: dict | None = None,
    interaction=None,
):
    guild = FakeGuild(guild_id, FakeVoiceClient())
    if members is not None:
        guild.get_member = lambda uid: members.get(uid)
    ctx = FakeContext(guild, channel=FakeChannel(), interaction=interaction)
    ctx.author = FakeUser(display_name)
    ctx.author.id = user_id
    ctx.author.guild_permissions = types.SimpleNamespace(
        administrator=administrator, manage_guild=manage_guild
    )
    return ctx


def test_can_manage_all_shortcuts_owner_admin_manage_guild_and_regular(monkeypatch):
    def make_ctx(uid, **perms):
        return types.SimpleNamespace(
            author=types.SimpleNamespace(
                id=uid,
                guild_permissions=types.SimpleNamespace(**perms),
            )
        )

    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 500)
    assert bot_module.can_manage_all_shortcuts(make_ctx(500)) is True
    assert (
        bot_module.can_manage_all_shortcuts(
            make_ctx(500, administrator=False, manage_guild=False)
        )
        is True
    )
    # BOT_OWNER_ID 가 설정돼 있으면 봇 owner_id 보다 우선한다 (기존 is_bot_owner 와 같다)
    ctx_with_bot_owner = types.SimpleNamespace(
        author=types.SimpleNamespace(
            id=600,
            guild_permissions=types.SimpleNamespace(
                administrator=False, manage_guild=False
            ),
        ),
        bot=types.SimpleNamespace(owner_id=600),
    )
    assert bot_module.can_manage_all_shortcuts(ctx_with_bot_owner) is False

    # BOT_OWNER_ID 가 없으면 봇의 owner_id · owner_ids 로 봇 주인을 확인한다
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    assert bot_module.can_manage_all_shortcuts(ctx_with_bot_owner) is True
    ctx_team = types.SimpleNamespace(
        author=types.SimpleNamespace(id=601),
        bot=types.SimpleNamespace(owner_ids={601, 602}),
    )
    assert bot_module.can_manage_all_shortcuts(ctx_team) is True

    # 서버 administrator · manage_guild 권한
    assert (
        bot_module.can_manage_all_shortcuts(
            make_ctx(701, administrator=True, manage_guild=False)
        )
        is True
    )
    assert (
        bot_module.can_manage_all_shortcuts(
            make_ctx(702, administrator=False, manage_guild=True)
        )
        is True
    )
    assert (
        bot_module.can_manage_all_shortcuts(
            make_ctx(703, administrator=False, manage_guild=False)
        )
        is False
    )
    # guild_permissions 가 없는 DM·모 의 객체는 봇 주인이 아니면 False
    assert (
        bot_module.can_manage_all_shortcuts(
            types.SimpleNamespace(author=types.SimpleNamespace(id=704))
        )
        is False
    )
    assert bot_module.can_manage_all_shortcuts(types.SimpleNamespace(author=None)) is False


def test_caller_can_manage_all_shortcuts_falls_back_to_discord_is_owner(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    owner_ctx = _make_shortcut_context(404, "성빈")
    owner_ctx.bot = bot
    other_ctx = _make_shortcut_context(405, "다른사람")
    other_ctx.bot = bot

    async def fake_is_owner(user):
        return getattr(user, "id", None) == 404

    bot.is_owner = fake_is_owner
    assert asyncio.run(bot._caller_can_manage_all_shortcuts(owner_ctx)) is True
    assert asyncio.run(bot._caller_can_manage_all_shortcuts(other_ctx)) is False


@pytest.mark.parametrize(
    "text,expected",
    [
        ("<@123> N 엔믹스", ("123", "N 엔믹스")),
        ("<@!123> N", ("123", "N")),
        ("<@123>N", ("123", "N")),
        ("<@123>", ("123", "")),
        ("123456789012345678 N 엔믹스", ("123456789012345678", "N 엔믹스")),
        ("1234567890123456789012 N", ("1234567890123456789012", "N")),
        ("12345678901234567890123 N", (None, "12345678901234567890123 N")),
        ("1234 N 엔믹스", (None, "1234 N 엔믹스")),
        ("12345678901234 N", (None, "12345678901234 N")),
        ("123456789012345678N", (None, "123456789012345678N")),
        ("N 엔믹스", (None, "N 엔믹스")),
        ("", (None, "")),
    ],
)
def test_extract_shortcut_target_only_treats_mentions_or_long_snowflakes_as_users(
    text, expected
):
    assert bot_module.extract_shortcut_target(text) == expected


def test_handle_shortcut_admin_all_lists_all_users_with_name_or_mention(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    seongbin = _make_shortcut_context(101, "성빈")
    yoonjae = _make_shortcut_context(202, "윤재")
    asyncio.run(bot.handle_shortcut(seongbin, "설정 N 엔믹스 노래"))
    asyncio.run(bot.handle_shortcut(yoonjae, "설정 N 아이유 좋은날"))

    # 101 은 멤버 표시 이름이 있고, 202 는 이름을 찾지 못해 <@202> 로 표시된다
    members = {101: types.SimpleNamespace(display_name="성빈"), 202: None}
    admin = _make_admin_shortcut_context(
        900, "관리자", administrator=True, members=members
    )

    asyncio.run(bot.handle_shortcut(admin, "전체"))
    assert admin.sent == []
    dm = admin.author.dm_sent[-1]
    assert _is_allowed_mentions_none(dm["allowed_mentions"])
    embed = dm["embed"]
    assert embed.title == "전체 단축어"
    description = embed.description
    assert "**성빈**" in description
    assert "**<@202>**" in description
    assert "`?N` -> 엔믹스 노래" in description
    assert "`?N` -> 아이유 좋은날" in description
    assert not _contains_emoji(description)
    assert getattr(embed.footer, "text", None) in (None, "")

    # 별칭 all 도 같다
    asyncio.run(bot.handle_shortcut(admin, "all"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["embed"].title == "전체 단축어"

    # 일반 사용자는 관리자 전용 안내
    asyncio.run(bot.handle_shortcut(seongbin, "전체"))
    assert seongbin.sent[-1] == (("관리자만 사용할 수 있어요.",), {})


def test_handle_shortcut_admin_all_when_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    admin = _make_admin_shortcut_context(900, "관리자", administrator=True)
    asyncio.run(bot.handle_shortcut(admin, "전체"))
    assert admin.sent == []
    dm = admin.author.dm_sent[-1]
    assert dm["content"] == "저장된 단축어가 없어요."
    assert _is_allowed_mentions_none(dm["allowed_mentions"])


def test_handle_shortcut_admin_can_view_set_and_delete_other_user_shortcuts(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    members = {202: types.SimpleNamespace(display_name="윤재")}
    admin = _make_admin_shortcut_context(
        900, "관리자", administrator=True, members=members
    )

    # 멘션으로 다른 사용자 단축어 설정 (설정 · 추가 · <@!ID>) — 결과는 관리자 DM 으로만 간다
    asyncio.run(bot.handle_shortcut(admin, "설정 <@202> N 엔믹스 노래"))
    assert admin.sent == []
    dm = admin.author.dm_sent[-1]
    assert dm["content"] == "윤재님의 단축어 ?N -> 엔믹스 노래 저장했어요."
    assert _is_allowed_mentions_none(dm["allowed_mentions"])
    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert data == {
        "users": {"202": {"n": {"name": "N", "query": "엔믹스 노래"}}}
    }
    assert bot_module.get_user_shortcuts(data, "900") == {}

    asyncio.run(bot.handle_shortcut(admin, "추가 <@!202> K 아이유 좋은날"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["content"] == "윤재님의 단축어 ?K -> 아이유 좋은날 저장했어요."

    # 관리자가 다른 사용자의 목록 보기
    asyncio.run(bot.handle_shortcut(admin, "목록 <@202>"))
    assert admin.sent == []
    embed = admin.author.dm_sent[-1]["embed"]
    assert embed.title == "윤재님의 단축어"
    assert "`?N` -> 엔믹스 노래" in embed.description
    assert "`?K` -> 아이유 좋은날" in embed.description

    # 대상만 지정한 설정 → 그 사용자 목록 + 사용법
    asyncio.run(bot.handle_shortcut(admin, "설정 <@202>"))
    assert admin.sent == []
    embed = admin.author.dm_sent[-1]["embed"]
    assert embed.title == "윤재님의 단축어"
    assert "사용법" in _embed_fields(embed)

    # 관리자가 다른 사용자의 단축어 삭제 (삭제 · 설정 삭제)
    asyncio.run(bot.handle_shortcut(admin, "삭제 <@202> N"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["content"] == "윤재님의 단축어 ?N 삭제했어요."
    asyncio.run(bot.handle_shortcut(admin, "설정 삭제 <@202> K"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["content"] == "윤재님의 단축어 ?K 삭제했어요."
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {"users": {}}


def test_handle_shortcut_numeric_snowflake_target_and_short_numbers_are_names(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    admin = _make_admin_shortcut_context(900, "관리자", manage_guild=True)
    target_id = "123456789012345678"

    asyncio.run(bot.handle_shortcut(admin, f"설정 {target_id} N 엔믹스 노래"))
    assert admin.sent == []
    assert (
        admin.author.dm_sent[-1]["content"]
        == f"<@{target_id}>님의 단축어 ?N -> 엔믹스 노래 저장했어요."
    )
    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert data["users"][target_id]["n"] == {"name": "N", "query": "엔믹스 노래"}

    asyncio.run(bot.handle_shortcut(admin, f"목록 {target_id}"))
    assert admin.sent == []
    embed = admin.author.dm_sent[-1]["embed"]
    assert embed.title == f"<@{target_id}>님의 단축어"
    assert "`?N` -> 엔믹스 노래" in embed.description

    asyncio.run(bot.handle_shortcut(admin, f"삭제 {target_id} N"))
    assert admin.sent == []
    assert (
        admin.author.dm_sent[-1]["content"]
        == f"<@{target_id}>님의 단축어 ?N 삭제했어요."
    )
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {"users": {}}

    # 14자리 이하 숫자는 사용자 ID 가 아니라 단축어 이름으로 저장된다
    personal = _make_shortcut_context(301, "성빈")
    asyncio.run(bot.handle_shortcut(personal, "설정 12345678901234 엔믹스 노래"))
    assert personal.sent[-1] == (
        ("단축어 ?12345678901234 -> 엔믹스 노래 저장했어요.",),
        {},
    )
    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert data["users"]["301"]["12345678901234"] == {
        "name": "12345678901234",
        "query": "엔믹스 노래",
    }


def test_handle_shortcut_regular_user_denied_admin_all_and_targeting_others(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    regular = _make_shortcut_context(301, "성빈")
    other = _make_shortcut_context(202, "윤재")
    asyncio.run(bot.handle_shortcut(other, "설정 N 아이유 좋은날"))

    cases = [
        ("전체", "관리자만 사용할 수 있어요."),
        ("all", "관리자만 사용할 수 있어요."),
        ("목록 <@202>", "관리자만 다른 사람의 단축어를 관리할 수 있어요."),
        ("목록 123456789012345678", "관리자만 다른 사람의 단축어를 관리할 수 있어요."),
        ("설정 <@202> N 엔믹스 노래", "관리자만 다른 사람의 단축어를 관리할 수 있어요."),
        ("추가 <@202> K 아이유", "관리자만 다른 사람의 단축어를 관리할 수 있어요."),
        ("삭제 <@202> N", "관리자만 다른 사람의 단축어를 관리할 수 있어요."),
        ("설정 삭제 <@202> N", "관리자만 다른 사람의 단축어를 관리할 수 있어요."),
    ]
    for option, expected in cases:
        asyncio.run(bot.handle_shortcut(regular, option))
        assert regular.sent[-1] == ((expected,), {}), option

    # 저장소는 그대로
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {
        "users": {"202": {"n": {"name": "N", "query": "아이유 좋은날"}}}
    }

    # 자기 자신을 멘션/ID 로 지정하는 것은 다른 사람이 아니므로 허용된다
    asyncio.run(bot.handle_shortcut(regular, "설정 <@301> M 뉴진스 하입보이"))
    assert regular.sent[-1] == (
        ("단축어 ?M -> 뉴진스 하입보이 저장했어요.",),
        {},
    )
    asyncio.run(bot.handle_shortcut(regular, "목록 <@301>"))
    embed = regular.sent[-1][1]["embed"]
    assert embed.title == "성빈님의 단축어"
    assert "`?M` -> 뉴진스 하입보이" in embed.description


def test_handle_shortcut_admin_slash_interaction_is_ephemeral_and_followup(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    seongbin = _make_shortcut_context(101, "성빈")
    asyncio.run(bot.handle_shortcut(seongbin, "설정 N 엔믹스 노래"))

    guild = FakeGuild(95, FakeVoiceClient())
    members = {101: types.SimpleNamespace(display_name="성빈")}
    guild.get_member = lambda uid: members.get(uid)

    # 슬래시 명령 — 아직 응답 전이면 interaction.response.send_message(ephemeral=True)
    interaction = FakeInteraction(guild)
    admin = _make_admin_shortcut_context(
        900, "관리자", administrator=True, members=members, interaction=interaction
    )
    asyncio.run(bot.handle_shortcut(admin, "전체"))
    assert admin.sent == []
    assert admin.author.dm_sent == []
    assert len(interaction.response.messages) == 1
    args, kwargs = interaction.response.messages[-1]
    assert args == (None,)
    assert kwargs["ephemeral"] is True
    assert _is_allowed_mentions_none(kwargs["allowed_mentions"])
    assert kwargs["embed"].title == "전체 단축어"

    # 이미 응답한 인터랙션이면 followup.send(ephemeral=True)
    interaction_done = FakeInteraction(guild)
    interaction_done.response._done = True
    admin_done = _make_admin_shortcut_context(
        900,
        "관리자",
        administrator=True,
        members=members,
        interaction=interaction_done,
    )
    asyncio.run(bot.handle_shortcut(admin_done, "목록 <@101>"))
    assert admin_done.sent == []
    assert admin_done.author.dm_sent == []
    assert len(interaction_done.response.messages) == 1
    args, kwargs = interaction_done.response.messages[-1]
    assert kwargs["ephemeral"] is True
    assert _is_allowed_mentions_none(kwargs["allowed_mentions"])
    assert kwargs["embed"].title == "성빈님의 단축어"

    # 관리자 대상 오류도 슬래시에서는 ephemeral 로만 닷는다
    interaction_err = FakeInteraction(guild)
    admin_err = _make_admin_shortcut_context(
        900,
        "관리자",
        administrator=True,
        members=members,
        interaction=interaction_err,
    )
    asyncio.run(bot.handle_shortcut(admin_err, "삭제 <@101> 없는이름"))
    assert admin_err.sent == []
    assert admin_err.author.dm_sent == []
    args, kwargs = interaction_err.response.messages[-1]
    assert args == ("`없는이름` 단축어를 찾지 못했어요.",)
    assert kwargs["ephemeral"] is True
    assert _is_allowed_mentions_none(kwargs["allowed_mentions"])


def test_handle_shortcut_admin_prefix_sends_dm_only_including_errors(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    members = {202: types.SimpleNamespace(display_name="윤재")}
    admin = _make_admin_shortcut_context(
        900, "관리자", administrator=True, members=members
    )

    # 이름 검증 오류도 채널이 아니라 DM 으로만
    asyncio.run(bot.handle_shortcut(admin, "설정 <@202> 재생 아이유"))
    assert admin.sent == []
    assert "이미 있는 명령어" in admin.author.dm_sent[-1]["content"]
    assert _is_allowed_mentions_none(admin.author.dm_sent[-1]["allowed_mentions"])

    # 대상에게 저장된 단축어가 없을 때(목록·삭제·설정)도 DM 으로만
    asyncio.run(bot.handle_shortcut(admin, "목록 <@202>"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["content"] == "저장된 단축어가 없어요."
    asyncio.run(bot.handle_shortcut(admin, "삭제 <@202> N"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["content"] == "저장된 단축어가 없어요."
    asyncio.run(bot.handle_shortcut(admin, "삭제 <@202>"))
    assert admin.sent == []
    assert "삭제할 단축어 이름을 입력해 주세요" in admin.author.dm_sent[-1]["content"]

    # 저장·삭제 성공도 DM 으로만
    asyncio.run(bot.handle_shortcut(admin, "설정 <@202> N 엔믹스 노래"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["content"] == "윤재님의 단축어 ?N -> 엔믹스 노래 저장했어요."
    asyncio.run(bot.handle_shortcut(admin, "삭제 <@202> N"))
    assert admin.sent == []
    assert admin.author.dm_sent[-1]["content"] == "윤재님의 단축어 ?N 삭제했어요."
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {"users": {}}


def test_handle_shortcut_admin_prefix_dm_failure_is_silent_and_never_posts(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot = _make_shortcut_bot(tmp_path)
    members = {202: types.SimpleNamespace(display_name="윤재")}
    admin = _make_admin_shortcut_context(
        900, "관리자", administrator=True, members=members
    )
    admin.author.dm_error = discord.Forbidden(
        FakeHTTPResponse(403, "Forbidden"), "Cannot send messages to this user"
    )

    # DM 이 막혀 있어도 저장 자체는 반응 그대로 되고, 채널에는 아무것도 올리지 않는다
    asyncio.run(bot.handle_shortcut(admin, "설정 <@202> N 엔믹스 노래"))
    assert admin.sent == []
    assert admin.author.dm_sent == []
    data = bot_module.read_shortcuts(bot.shortcuts_path)
    assert data["users"]["202"]["n"] == {"name": "N", "query": "엔믹스 노래"}

    asyncio.run(bot.handle_shortcut(admin, "전체"))
    assert admin.sent == []
    assert admin.author.dm_sent == []

    asyncio.run(bot.handle_shortcut(admin, "삭제 <@202> N"))
    assert admin.sent == []
    assert admin.author.dm_sent == []
    assert bot_module.read_shortcuts(bot.shortcuts_path) == {"users": {}}

    # author 에 send 가 없어도 조용히 넘어간다
    admin_no_send = _make_admin_shortcut_context(
        900, "관리자", administrator=True, members=members
    )
    admin_no_send.author = types.SimpleNamespace(
        id=900,
        display_name="관리자",
        guild_permissions=types.SimpleNamespace(
            administrator=True, manage_guild=False
        ),
    )
    asyncio.run(bot.handle_shortcut(admin_no_send, "전체"))
    assert admin_no_send.sent == []


def test_send_admin_private_direct_content_and_embed():
    ctx = types.SimpleNamespace(
        interaction=None,
        author=FakeUser("관리자"),
    )
    ctx.author.dm_sent.clear()

    asyncio.run(bot_module.send_admin_private(ctx, content="비공개 내용"))
    assert ctx.author.dm_sent[-1]["content"] == "비공개 내용"
    assert _is_allowed_mentions_none(ctx.author.dm_sent[-1]["allowed_mentions"])

    embed = discord.Embed(title="전체 단축어")
    asyncio.run(bot_module.send_admin_private(ctx, embed=embed))
    assert ctx.author.dm_sent[-1]["embed"] is embed
    assert _is_allowed_mentions_none(ctx.author.dm_sent[-1]["allowed_mentions"])


# ---------------------------------------------------------------------------
# 14) 최근 업데이트 내용 (?최근 업데이트 내용 · Bot UI 9.0)
# ---------------------------------------------------------------------------
def _async_value(value):
    async def _coro():
        return value

    return _coro()


def test_fetch_recent_update_lines_defaults_to_three_hash_free_cleaned_lines(monkeypatch):
    calls = []

    async def fake_run_git(args, *, directory=None, timeout=None):
        calls.append((list(args), directory, timeout))
        stdout = (
            "\n"
            "  9f1c2ab 최근 패치 내역을 확인하는 ?최근 업데이트 내용 명령어 추가  \n"
            "  관리자 단축어 제어 결과를 본인에게만(DM·ephemeral) 전송하도록 개선\n"
            "\n"
            "관리자가 모든 사용자의 단축어를 조회·설정·삭제할 수 있도록 개선 (Bot UI 7.0)\n"
            "네 번째 줄은 limit 3 이라 잘린다\n"
        )
        return (0, stdout, "")

    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)

    lines = asyncio.run(bot_module.fetch_recent_update_lines())

    assert bot_module.RECENT_UPDATE_DEFAULT_LIMIT == 3
    assert len(calls) == 1
    args, directory, timeout = calls[0]
    assert args == ["log", "-n", "3", "--pretty=format:%s%x1f%b%x1e"]
    assert "%H" not in " ".join(args) and "hash" not in " ".join(args)
    assert directory == bot_module.BASE_DIR
    assert timeout == bot_module.UPDATE_COMMIT_TIMEOUT_SECONDS
    assert lines == [
        "최근 패치 내역을 확인하는 ?최근 업데이트 내용 명령어 추가",
        "관리자 단축어 제어 결과를 본인에게만(DM·ephemeral) 전송하도록 개선",
        "관리자가 모든 사용자의 단축어를 조회·설정·삭제할 수 있도록 개선 (Bot UI 7.0)",
    ]
    # 커밋 해시(7자리 hex)가 붙어 나오지 않는다
    assert all("9f1c2ab" not in line for line in lines)
    assert all(not line.startswith(tuple("0123456789abcdef")) for line in lines)


def test_fetch_recent_update_lines_returns_empty_on_git_error_or_exception(monkeypatch):
    async def failing_code(args, *, directory=None, timeout=None):
        return (128, "", "fatal: not a git repository")

    monkeypatch.setattr(bot_module, "_run_git", failing_code)
    assert asyncio.run(bot_module.fetch_recent_update_lines()) == []

    async def raising(args, *, directory=None, timeout=None):
        raise FileNotFoundError("git")

    monkeypatch.setattr(bot_module, "_run_git", raising)
    assert asyncio.run(bot_module.fetch_recent_update_lines()) == []

    async def timeout(args, *, directory=None, timeout=None):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(bot_module, "_run_git", timeout)
    assert asyncio.run(bot_module.fetch_recent_update_lines()) == []

    called = []

    async def should_not_run(args, *, directory=None, timeout=None):
        called.append(args)
        return (0, "줄", "")

    monkeypatch.setattr(bot_module, "_run_git", should_not_run)
    assert asyncio.run(bot_module.fetch_recent_update_lines(limit=0)) == []
    assert called == []


def test_fetch_recent_update_lines_respects_custom_limit(monkeypatch):
    async def fake_run_git(args, *, directory=None, timeout=None):
        assert args == ["log", "-n", "5", "--pretty=format:%s%x1f%b%x1e"]
        return (0, "\n".join(f"변경 {i}" for i in range(1, 8)), "")

    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)
    assert asyncio.run(bot_module.fetch_recent_update_lines(limit=5)) == [
        "변경 1",
        "변경 2",
        "변경 3",
        "변경 4",
        "변경 5",
    ]


def test_fetch_recent_update_lines_renders_reason_line_only_when_commit_has_it(monkeypatch):
    rs = "\x1e"
    us = "\x1f"

    async def fake_run_git(args, *, directory=None, timeout=None):
        assert args == ["log", "-n", "3", "--pretty=format:%s%x1f%b%x1e"]
        stdout = (
            f"파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0){us}\n"
            "사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시\n"
            f"{rs}\n"
            f"볼륨 버튼 추가{us}\n{rs}\n"
            f"제목만 있는 커밋{us}본문에 이유: 사유가 아닌 줄\n{rs}"
        )
        return (0, stdout, "")

    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)

    lines = asyncio.run(bot_module.fetch_recent_update_lines())

    assert lines == [
        "파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0)"
        "\n사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시",
        "볼륨 버튼 추가",
        "제목만 있는 커밋",
    ]
    # `?최근 업데이트 내용` 임베드에서 사유는 제목 아래 두 칸 들여쓴 줄로 나온다
    bullets = bot_module.format_recent_update_lines(lines)
    assert bullets == [
        "- 파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0)",
        "  사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시",
        "- 볼륨 버튼 추가",
        "- 제목만 있는 커밋",
    ]
    embed = bot_module.build_recent_updates_embed(lines)
    assert embed.description == "\n".join(bullets)
    assert "사유:" not in embed.description.split("- 볼륨 버튼 추가")[1]


def test_fetch_git_update_subjects_and_format_update_notes_show_reason_for_update_command(
    monkeypatch,
):
    rs = "\x1e"
    us = "\x1f"
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        stdout = (
            f"파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0){us}\n"
            "사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시\n"
            f"{rs}\n"
            f"볼륨 버튼 추가{us}\n{rs}"
        )
        return _FakeGitProcess(stdout=stdout.encode("utf-8"))

    monkeypatch.setattr(bot_module.asyncio, "create_subprocess_exec", fake_exec)

    entries = asyncio.run(bot_module.fetch_git_update_subjects("aaa1111"))

    assert calls == [
        ("git", "log", "--format=%s%x1f%b%x1e", "--no-merges", "aaa1111..HEAD")
    ]
    assert entries == [
        "파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0)"
        "\n사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시",
        "볼륨 버튼 추가",
    ]
    assert bot_module.format_update_notes(entries) == [
        "업데이트 내용",
        "- 파이프 재생 1.2초 선버퍼링 추가 및 업데이트 사유 표시 (Bot UI 9.0)",
        "  사유: 노래 시작할 때 배속되고 가끔 끊기는 문제 수정, 패치 사유 함께 표시",
        "- 볼륨 버튼 추가",
    ]


def test_build_recent_updates_embed_is_clean_three_bullets_and_empty_message():
    embed = bot_module.build_recent_updates_embed(["첫째", "둘째", "셋째", "넷째"])
    assert embed.title == "최근 업데이트 내용 (Bot UI 17.4)"
    assert embed.description == "- 첫째\n- 둘째\n- 셋째"
    assert getattr(embed.footer, "text", None) in (None, "")
    assert not _contains_emoji(embed.title)
    assert not _contains_emoji(embed.description)

    empty = bot_module.build_recent_updates_embed([])
    assert empty.title == "최근 업데이트 내용 (Bot UI 17.4)"
    assert empty.description == "최근 업데이트 내역을 불러오지 못했어요."
    assert not _contains_emoji(empty.description)


def test_recent_updates_command_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("최근업데이트")
    assert command is not None
    assert command.name == "최근업데이트"
    assert set(command.aliases) == {"패치노트", "업데이트내용", "changelog"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    assert command.app_command.name == "최근업데이트"
    assert list(command.app_command.parameters) == []
    assert registered_bot.tree.get_command("최근업데이트") is not None

    called = []

    async def fake_handle_recent_updates(context):
        called.append(context)

    monkeypatch.setattr(registered_bot, "handle_recent_updates", fake_handle_recent_updates)

    for content in ["?최근업데이트", "?패치노트", "?업데이트내용", "?changelog", "?최근업데이트 내용"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid
        assert ctx.command.name == "최근업데이트"
        assert ctx.invoked_with == content[1:].split()[0]
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] is ctx
    assert len(called) == 5


def test_recent_updates_command_sends_clean_three_line_embed(monkeypatch):
    monkeypatch.setattr(
        bot_module,
        "fetch_recent_update_lines",
        lambda: _async_value(["첫째 변경", "둘째 변경", "셋째 변경"]),
    )
    ctx = FakeContext(FakeGuild(120, FakeVoiceClient()), channel=FakeChannel())

    asyncio.run(bot_module.recent_updates_command.callback(ctx))

    args, kwargs = ctx.sent[-1]
    assert args in ((), (None,))
    embed = kwargs["embed"]
    assert embed.title == "최근 업데이트 내용 (Bot UI 17.4)"
    assert embed.description == "- 첫째 변경\n- 둘째 변경\n- 셋째 변경"
    assert not _contains_emoji(embed.title)
    assert not _contains_emoji(embed.description)


def test_recent_updates_command_sends_empty_message_when_git_log_empty(monkeypatch):
    monkeypatch.setattr(bot_module, "fetch_recent_update_lines", lambda: _async_value([]))
    ctx = FakeContext(FakeGuild(121, FakeVoiceClient()), channel=FakeChannel())

    asyncio.run(bot_module.recent_updates_command.callback(ctx))

    embed = ctx.sent[-1][1]["embed"]
    assert embed.description == "최근 업데이트 내역을 불러오지 못했어요."


@pytest.mark.parametrize(
    "content",
    ["?최근 업데이트 내용", "?최근 업데이트", "?최근업데이트 내용", "?최근 패치노트"],
)
def test_spaced_recent_update_command_does_not_hit_wiki_or_web_search(monkeypatch, content):
    bot = bot_module.MusicBot()
    ctx = _wiki_message_context(content)
    lines = ["첫째 변경", "둘째 변경", "셋째 변경"]
    fetch_calls = []

    async def fake_recent():
        fetch_calls.append(True)
        return lines

    async def forbidden(*args, **kwargs):
        raise AssertionError("최근 업데이트 요청에서는 위키·웹 검색을 호출하지 않는다")

    monkeypatch.setattr(bot_module, "fetch_recent_update_lines", fake_recent)
    monkeypatch.setattr(bot_module, "fetch_wikipedia_summary", forbidden)
    monkeypatch.setattr(bot_module, "fetch_web_search_results", forbidden)
    monkeypatch.setattr(bot_module, "fetch_web_image_url", forbidden)

    asyncio.run(bot.on_command_error(ctx, bot_module.commands.CommandNotFound(content)))

    assert len(fetch_calls) == 1
    assert ctx.defer_calls == 0
    assert len(ctx.sent) == 1
    args, kwargs = ctx.sent[-1]
    assert args in ((), (None,))
    embed = kwargs["embed"]
    assert embed.title == "최근 업데이트 내용 (Bot UI 17.4)"
    assert embed.description == "- 첫째 변경\n- 둘째 변경\n- 셋째 변경"
    assert not _contains_emoji(embed.description)


def test_help_embed_and_readme_document_recent_updates_command():
    ctx = FakeContext(FakeGuild(122, FakeVoiceClient()))

    asyncio.run(bot_module.help_command.callback(ctx, category="기능"))

    embed = ctx.sent[-1][1]["embed"]
    fields = {field.name: field.value for field in embed.fields}
    assert "?최근업데이트" in fields
    assert "패치노트" in fields["?최근업데이트"]
    assert "업데이트내용" in fields["?최근업데이트"]
    assert "?최근 업데이트 내용" in fields["?최근업데이트"]
    assert not _contains_emoji("?최근업데이트")
    assert not _contains_emoji(fields["?최근업데이트"])

    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    row = next(line for line in readme.splitlines() if line.startswith("| `/최근업데이트`"))
    for token in ["`?최근업데이트`", "`?패치노트`", "`?업데이트내용`", "`?changelog`", "`?최근 업데이트 내용`"]:
        assert token in row
    assert "git log -n 3 --pretty=format:%s" in readme


def test_recent_update_names_are_reserved_for_shortcuts():
    for reserved in ["최근업데이트", "패치노트", "업데이트내용", "changelog"]:
        display, error = bot_module.validate_shortcut_name(reserved)
        assert display is None
        assert "이미 있는 명령어" in error


# ---------------------------------------------------------------------------
# 15) 한글 끝말잇기 (?끝말잇기 · ?참가 · Bot UI 11.0)
# ---------------------------------------------------------------------------
class FakeWordChainUser:
    def __init__(self, user_id: int, display_name: str = "tester", bot: bool = False):
        self.id = user_id
        self.display_name = display_name
        self.name = display_name
        self.bot = bot


class FakeWordChainContext:
    def __init__(self, channel, user, message=None):
        self.guild = FakeGuild(150, FakeVoiceClient())
        self.author = user
        self.channel = channel
        self.message = message
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))
        return None

    async def defer(self, **kwargs):
        return None


class FakeWordChainMessage:
    def __init__(self, content: str, author, channel):
        self.content = content
        self.author = author
        self.channel = channel
        self.guild = None
        self.reactions = []

    async def add_reaction(self, emoji: str):
        self.reactions.append(emoji)


def _patch_wordchain_process_commands(monkeypatch, bot):
    calls = []

    async def fake_process_commands(message):
        calls.append(message)

    monkeypatch.setattr(bot, "process_commands", fake_process_commands)
    return calls


def _make_wordchain_game(**kwargs):
    defaults = dict(
        channel_id=200,
        mode=bot_module.WORDCHAIN_MODE_MULTI,
        phase=bot_module.WORDCHAIN_PHASE_PLAYING,
        starter_id=10,
        starter_name="성빈",
    )
    defaults.update(kwargs)
    return bot_module.WordChainGame(**defaults)


REQUIRED_WORDCHAIN_WORDS = [
    "사과",
    "바나나",
    "학교",
    "친구",
    "컴퓨터",
    "음악",
    "노래",
    "하늘",
    "구름",
    "별빛",
]


def test_wordchain_builtin_dictionary_is_clean_and_complete():
    words = bot_module.WORDCHAIN_WORDS
    assert len(words) >= 250
    assert len(set(words)) == len(words)
    assert all(bot_module.WORDCHAIN_WORD_RE.fullmatch(word) for word in words)
    for required in REQUIRED_WORDCHAIN_WORDS:
        assert required in bot_module.WORDCHAIN_WORD_SET

    pool = bot_module.WORDCHAIN_BOT_POOL
    assert len(pool) >= 200
    assert len(set(pool)) == len(pool)
    assert set(pool) <= set(words)
    for word in pool:
        assert word[-1] not in bot_module.WORDCHAIN_DEAD_END_FINALS
        assert word[-1] not in {"늄", "륨", "듐", "녘"}
        assert bot_module.wordchain_has_followup(word) is True
    # 봇 대답 풀이 넓은 첫 글자를 커버한다
    assert len({word[0] for word in pool}) >= 100


@pytest.mark.parametrize(
    "prev_word,expected",
    [
        ("학교", {"교"}),
        ("우리", {"리", "이"}),
        ("소녀", {"녀", "여"}),
        ("도라지", {"지"}),
        ("인력", {"력", "역"}),
        ("분류", {"류", "유"}),
        ("도로", {"로", "노"}),
        ("사과", {"과"}),
        ("리", {"리", "이"}),
        ("라", {"라", "나"}),
        ("량", {"량", "양"}),
        ("률", {"률", "율"}),
        ("루", {"루", "누"}),
        ("래", {"래", "내"}),
        ("뢰", {"뢰", "뇌"}),
        ("녀", {"녀", "여"}),
        ("니", {"니", "이"}),
        ("뉴", {"뉴", "유"}),
    ],
)
def test_allowed_start_chars_duel_eum_law(prev_word, expected):
    assert bot_module.allowed_start_chars(prev_word) == expected


def test_allowed_start_chars_empty_and_non_hangul():
    assert bot_module.allowed_start_chars("") == set()
    assert bot_module.allowed_start_chars("사과!") == set()
    assert bot_module.allowed_start_chars("abc") == set()
    assert bot_module.allowed_start_chars("친구") == {"구"}


def test_wordchain_format_validation():
    for ok in ["사과", "바나나", "학교"]:
        assert bot_module.is_valid_wordchain_format(ok) is True
    for bad in ["사", "", "사 과", "사과1", "사과!", "ㅅㅏ과", "school", "사과 "]:
        assert bot_module.is_valid_wordchain_format(bad) is False


def test_decompose_recompose_hangul_round_trip():
    for ch in ["가", "학", "교", "력", "역", "뢰", "뇌"]:
        cho, jung, jong = bot_module.decompose_hangul_syllable(ch)
        assert bot_module.recompose_hangul_syllable(cho, jung, jong) == ch
    assert bot_module.decompose_hangul_syllable("a") is None
    assert bot_module.recompose_hangul_syllable("ㄱ", "ㅏ", "") == "가"


def test_multi_mode_turn_rules_block_same_player_duplicate_and_wrong_start():
    game = _make_wordchain_game()
    game.add_participant(10, "성빈")
    game.add_participant(20, "윤재")
    game.used_words.add("학교")
    game.current_word = "학교"
    game.last_player_id = 10
    game.last_player_name = "성빈"
    game.chain_count = 1

    same = bot_module.check_wordchain_turn(game, 10, "교문")
    assert same.ok is False and same.code == "same_player"
    assert "연속" in same.message

    duplicate = bot_module.check_wordchain_turn(game, 20, "학교")
    assert duplicate.ok is False and duplicate.code == "duplicate"
    assert "이미 사용한 단어" in duplicate.message

    wrong = bot_module.check_wordchain_turn(game, 20, "친구")
    assert wrong.ok is False and wrong.code == "wrong_start"
    assert "'교'" in wrong.message
    assert "학교" in wrong.message

    outsider = bot_module.check_wordchain_turn(game, 30, "교문")
    assert outsider.ok is False and outsider.code == "not_participant"

    receiving = _make_wordchain_game(phase=bot_module.WORDCHAIN_PHASE_LOBBY)
    receiving.add_participant(10, "성빈")
    lobby = bot_module.check_wordchain_turn(receiving, 10, "사과")
    assert lobby.ok is False and lobby.code == "lobby"

    ok = bot_module.check_wordchain_turn(game, 20, "교문")
    assert ok.ok is True
    bot_module.apply_wordchain_word(game, 20, "윤재", "교문")
    assert game.current_word == "교문"
    assert game.last_player_id == 20
    assert game.last_player_name == "윤재"
    assert game.chain_count == 2
    assert "교문" in game.used_words
    assert game.required_starts() == {"문"}


def test_multi_mode_turn_accepts_duel_eum_law_start():
    game = _make_wordchain_game()
    game.add_participant(10, "성빈")
    game.add_participant(20, "윤재")
    game.used_words.add("분류")
    game.current_word = "분류"
    game.last_player_id = 10

    assert bot_module.check_wordchain_turn(game, 20, "유성").ok is True
    assert bot_module.check_wordchain_turn(game, 20, "류탄").ok is True
    wrong = bot_module.check_wordchain_turn(game, 20, "친구")
    assert wrong.code == "wrong_start"
    assert "'류' 또는 '유'" in wrong.message


def test_pick_wordchain_bot_word_uses_allowed_start_and_skips_used():
    class FixedRng:
        def __init__(self):
            self.seen = []

        def choice(self, items):
            self.seen.append(list(items))
            return items[0]

    rng = FixedRng()
    reply = bot_module.pick_wordchain_bot_word(
        "학교", {"학교"}, pool=("교실", "교문", "친구"), rng=rng
    )
    assert reply == "교실"
    assert rng.seen[0] == ["교실", "교문"]

    assert bot_module.pick_wordchain_bot_word(
        "학교", {"교실"}, pool=("교실",), rng=rng
    ) is None

    assert (
        bot_module.pick_wordchain_bot_word(
            "분류", set(), pool=("유성", "류탄", "친구"), rng=rng
        )
        == "유성"
    )

    opening = bot_module.pick_wordchain_opening_word(rng=rng)
    assert opening in bot_module.WORDCHAIN_BOT_POOL


def test_wordchain_word_validation_builtin_hit_skips_http(monkeypatch):
    sessions = _patch_fake_session(monkeypatch, {})
    assert asyncio.run(bot_module.is_valid_wordchain_word("사과")) is True
    assert sessions == []


def test_wordchain_word_validation_uses_wikipedia_for_unknown_word(monkeypatch):
    word = "가나다라"
    assert word not in bot_module.WORDCHAIN_WORD_SET
    url = bot_module.build_wordchain_wiki_url(word)
    payload = _wiki_summary_payload(title=word, extract="가나다라는 시험용 낱말이다.")
    sessions = _patch_fake_session(
        monkeypatch, {url: (200, json.dumps(payload, ensure_ascii=False))}
    )

    assert asyncio.run(bot_module.is_valid_wordchain_word(word)) is True
    session = sessions[0]
    assert session.requested_urls == [url]
    assert session.headers == bot_module.WIKI_HEADERS
    assert session.timeout.total == bot_module.WORDCHAIN_WIKI_TIMEOUT_SECONDS == 5.0


def test_wordchain_wiki_disambiguation_is_accepted_and_missing_is_false(monkeypatch):
    assert (
        bot_module.parse_wordchain_wiki_summary(
            200, {"type": "disambiguation", "title": "가나다라", "extract": ""}
        )
        is True
    )
    assert bot_module.parse_wordchain_wiki_summary(404, {}) is False
    assert bot_module.parse_wordchain_wiki_summary(200, {"type": "standard"}) is False

    word = "가나다라"
    url = bot_module.build_wordchain_wiki_url(word)
    search_url = bot_module.build_wordchain_wiki_search_url(word)
    _patch_fake_session(
        monkeypatch,
        {
            url: (404, "{}"),
            search_url: (200, json.dumps({"query": {"search": []}})),
        },
    )
    assert asyncio.run(bot_module.is_valid_wordchain_word(word)) is False


def test_wordchain_wiki_search_url_uses_search_api_with_limit_5():
    word = "사과주스"
    url = bot_module.build_wordchain_wiki_search_url(word)
    assert url.startswith(
        "https://ko.wikipedia.org/w/api.php?action=query&list=search"
    )
    assert f"srsearch={urllib.parse.quote(word)}" in url
    assert url.endswith("&srlimit=5&format=json")
    assert bot_module.WORDCHAIN_WIKI_SEARCH_LIMIT == 5
    assert bot_module.WORDCHAIN_WIKI_SEARCH_TIMEOUT_SECONDS == 4.0


def test_parse_wordchain_wiki_search_accepts_spaced_and_whole_word_matches():
    def payload(*items):
        return {"query": {"search": list(items)}}

    # 사과주스 → 사과 주스 (공백만 다른 제목)
    assert bot_module.parse_wordchain_wiki_search(
        payload({"title": "사과 주스", "snippet": ""}), "사과주스"
    ) is True
    # 불닭볶음면 → 불닭 볶음면
    assert bot_module.parse_wordchain_wiki_search(
        payload({"title": "불닭 볶음면", "snippet": ""}), "불닭볶음면"
    ) is True
    # 텐코시부키 → 텐코 시부키
    assert bot_module.parse_wordchain_wiki_search(
        payload({"title": "텐코 시부키", "snippet": ""}), "텐코시부키"
    ) is True
    # 괄호 설명을 뺀 제목 안에 한 낱말로 들어 있는 경우
    assert bot_module.parse_wordchain_wiki_search(
        payload({"title": "사과 주스 (음료)", "snippet": ""}), "사과"
    ) is True
    # HTML 태그를 지운 요약 안에서 정확히 확인되는 경우
    assert bot_module.parse_wordchain_wiki_search(
        payload(
            {
                "title": "음료 목록",
                "snippet": '<span class="searchmatch">사과 주스</span>는 음료이다.',
            }
        ),
        "사과주스",
    ) is True
    # 상위 5개 밖의 결과는 보지 않는다
    six = [{"title": f"문서{i}", "snippet": ""} for i in range(5)] + [
        {"title": "사과 주스", "snippet": ""}
    ]
    assert bot_module.parse_wordchain_wiki_search(payload(*six), "사과주스") is False
    # 상관없는 결과·빈 결과는 거절한다
    assert bot_module.parse_wordchain_wiki_search(payload(), "사과주스") is False
    assert bot_module.parse_wordchain_wiki_search(
        payload({"title": "바나나", "snippet": "노란 과일이다."}), "사과주스"
    ) is False
    assert bot_module.parse_wordchain_wiki_search(None, "사과주스") is False


def test_wordchain_wiki_search_fallback_accepts_spaced_title(monkeypatch):
    word = "사과주스"
    assert word not in bot_module.WORDCHAIN_WORD_SET
    summary_url = bot_module.build_wordchain_wiki_url(word)
    search_url = bot_module.build_wordchain_wiki_search_url(word)
    search_payload = {
        "query": {
            "search": [
                {"title": "사과 주스", "snippet": "사과를 짜서 만든 음료이다."}
            ]
        }
    }
    sessions = _patch_fake_session(
        monkeypatch,
        {
            summary_url: (404, "{}"),
            search_url: (200, json.dumps(search_payload, ensure_ascii=False)),
        },
    )

    assert asyncio.run(bot_module.is_valid_wordchain_word(word)) is True
    assert len(sessions) == 2
    assert sessions[0].requested_urls == [summary_url]
    assert sessions[1].requested_urls == [search_url]
    assert sessions[1].timeout.total == 4.0
    assert sessions[1].headers == bot_module.WIKI_HEADERS


def test_wordchain_wiki_timeout_raises_lookup_error(monkeypatch):
    word = "가나다라"
    url = bot_module.build_wordchain_wiki_url(word)
    _patch_fake_session(monkeypatch, {url: asyncio.TimeoutError()})
    with pytest.raises(bot_module.WordChainLookupError):
        asyncio.run(bot_module.is_valid_wordchain_word(word))


def test_wordchain_lobby_start_message_and_participant_join(monkeypatch):
    bot = bot_module.MusicBot()
    channel = FakeChannel(2001)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")
    third = FakeWordChainUser(30, "구경꾼")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, None)
        game = bot.wordchain_games[channel.id]
        assert game.mode == bot_module.WORDCHAIN_MODE_MULTI
        assert game.phase == bot_module.WORDCHAIN_PHASE_LOBBY
        assert game.participants == {10}
        start_msg = ctx.sent[-1][0][0]
        assert "끝말잇기 모집 중!" in start_msg
        assert "5초 안에" in start_msg
        assert "?참가" in start_msg
        assert "(현재 1명)" in start_msg
        assert "?끝말잇기 참여" in start_msg
        assert "기회 3번" in start_msg

        # ?참가 (메시지에 ✅ 반응 + 확인)
        join_message = FakeWordChainMessage("?참가", friend, channel)
        join_ctx = FakeWordChainContext(channel, friend, message=join_message)
        await bot.handle_wordchain_join(join_ctx)
        assert join_message.reactions == ["✅"]
        assert game.participants == {10, 20}
        assert "참가 완료" in join_ctx.sent[-1][0][0]
        assert "(현재 2명)" in join_ctx.sent[-1][0][0]

        # 같은 사람이 또 참가하면 중복 안내
        again_ctx = FakeWordChainContext(channel, friend)
        await bot.handle_wordchain_join(again_ctx)
        assert "이미 참가 중이에요" in again_ctx.sent[-1][0][0]
        assert "(현재 2명)" in again_ctx.sent[-1][0][0]

        # ?끝말잇기 참여 도 같은 방식으로 참가
        via_option_ctx = FakeWordChainContext(channel, third)
        await bot.handle_wordchain(via_option_ctx, "참여")
        assert game.participants == {10, 20, 30}
        assert "(현재 3명)" in via_option_ctx.sent[-1][0][0]

        # 로비 중 종료하면 카운트다운을 취소하고 깔끔하게 끝낸다
        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")
        assert channel.id not in bot.wordchain_games
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_wordchain_lobby_countdown_starts_game_and_late_join_rejected(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.02)
    monkeypatch.setattr(bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교")
    channel = FakeChannel(2002)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")
    late = FakeWordChainUser(30, "늦은사람")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "시작")
        game = bot.wordchain_games[channel.id]
        assert game.phase == bot_module.WORDCHAIN_PHASE_LOBBY

        friend_ctx = FakeWordChainContext(channel, friend)
        await bot.handle_wordchain_join(friend_ctx)
        assert game.participants == {10, 20}

        await asyncio.sleep(0.05)

        assert game.phase == bot_module.WORDCHAIN_PHASE_PLAYING
        assert game.current_word == "학교"
        assert "학교" in game.used_words
        assert game.chain_count == 0
        announcement = channel.sent[-1]["content"]
        assert "끝말잇기 시작!" in announcement
        assert "성빈" in announcement and "윤재" in announcement
        assert "학교" in announcement
        assert "교" in announcement

        # 게임이 시작된 뒤의 ?참가 / ?끝말잇기 참여 는 다음 판 안내
        late_message = FakeWordChainMessage("?참가", late, channel)
        late_ctx = FakeWordChainContext(channel, late, message=late_message)
        await bot.handle_wordchain_join(late_ctx)
        assert late_message.reactions == []
        assert late_ctx.sent[-1][0][0] == "이미 진행 중인 게임이에요. 다음 판에 ?참가해 주세요!"
        assert late.id not in game.participants

        late_ctx2 = FakeWordChainContext(channel, late)
        await bot.handle_wordchain(late_ctx2, "참여")
        assert late_ctx2.sent[-1][0][0] == "이미 진행 중인 게임이에요. 다음 판에 ?참가해 주세요!"
        assert late.id not in game.participants

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_lobby_cancel_on_end_stops_cleanly(monkeypatch):
    bot = bot_module.MusicBot()
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.05)
    opening_calls = []

    def fake_opening(*args, **kwargs):
        opening_calls.append(1)
        return "학교"

    monkeypatch.setattr(bot_module, "pick_wordchain_opening_word", fake_opening)
    channel = FakeChannel(2003)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, None)
        task = bot._wordchain_lobby_tasks.get(channel.id)
        assert task is not None

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")
        assert channel.id not in bot.wordchain_games
        assert channel.id not in bot._wordchain_lobby_tasks
        summary = end_ctx.sent[-1][1]["embed"]
        assert summary.title == "끝말잇기 종료"
        assert _embed_fields(summary)["이어간 횟수"] == "0번"
        assert _embed_fields(summary)["마지막 단어"] == "없음"

        await asyncio.sleep(0.08)
        assert opening_calls == []
        assert all("끝말잇기 시작!" not in item["content"] for item in channel.sent if item.get("content"))

    asyncio.run(scenario())


def test_wordchain_bot_mode_skips_lobby_and_plays_one_on_one(monkeypatch):
    bot = bot_module.MusicBot()
    calls = _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2010)
    starter = FakeWordChainUser(10, "성빈")
    other = FakeWordChainUser(20, "윤재")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]
        assert game.mode == bot_module.WORDCHAIN_MODE_BOT
        assert game.phase == bot_module.WORDCHAIN_PHASE_PLAYING
        assert game.participants == {10}
        assert channel.id not in bot._wordchain_lobby_tasks
        start_embed = ctx.sent[-1][1]["embed"]
        assert start_embed.title == "끝말잇기 시작 · 봇 대전 (1:1)"

        # 시작한 사람(참가자)이 아닌 사람의 단어는 조용히 무시
        other_msg = FakeWordChainMessage("친구", other, channel)
        await bot.on_message(other_msg)
        assert other_msg.reactions == []
        assert calls == [other_msg]
        assert game.current_word == ""

        # ?참가 는 봇 대전에서 거절
        join_ctx = FakeWordChainContext(channel, other)
        await bot.handle_wordchain_join(join_ctx)
        assert "봇 대전은 시작한 사람만 참가할 수 있어요." in join_ctx.sent[-1][0][0]

        # 참가자(시작한 사람)의 첫 단어 → 봇이 바로 대답
        first = FakeWordChainMessage("학교", starter, channel)
        await bot.on_message(first)
        assert first.reactions == ["✅"]
        assert calls == [other_msg]
        assert game.current_word in bot_module.WORDCHAIN_BOT_POOL
        assert game.current_word[0] in bot_module.allowed_start_chars("학교")
        assert game.chain_count == 2
        assert game.last_player_name == bot_module.WORDCHAIN_BOT_NAME
        bot_message = channel.sent[-1]["content"]
        assert bot_message.startswith("봇: **")
        assert "다음 시작 글자" in bot_message

        # 봇이 이을 단어가 없으면 시작한 사람 승리 & 게임 종료
        starts = bot_module.allowed_start_chars(game.current_word)
        next_word = next(
            word
            for word in bot_module.WORDCHAIN_WORDS
            if word[0] in starts and word not in game.used_words
        )
        monkeypatch.setattr(bot_module, "pick_wordchain_bot_word", lambda *a, **k: None)
        second = FakeWordChainMessage(next_word, starter, channel)
        await bot.on_message(second)
        assert second.reactions == ["✅"]
        assert channel.id not in bot.wordchain_games
        assert "승리" in channel.sent[-1]["content"]
        assert "성빈" in channel.sent[-1]["content"]

        # 게임이 끝난 뒤 같은 단어는 일반 명령 처리로 넘어간다
        after = FakeWordChainMessage(next_word, starter, channel)
        await bot.on_message(after)
        assert calls == [other_msg, after]

    asyncio.run(scenario())


def test_wordchain_multi_turns_ignore_non_participants_and_validate(monkeypatch):
    bot = bot_module.MusicBot()
    calls = _patch_wordchain_process_commands(monkeypatch, bot)
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.02)
    monkeypatch.setattr(bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교")
    channel = FakeChannel(2020)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")
    bystander = FakeWordChainUser(30, "구경꾼")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "시작")
        game = bot.wordchain_games[channel.id]
        assert game.phase == bot_module.WORDCHAIN_PHASE_LOBBY

        # 로비 중에는 참가자도 단어를 칠 수 없고 일반 메시지로 조용히 넘어간다
        lobby_msg = FakeWordChainMessage("사과", starter, channel)
        await bot.on_message(lobby_msg)
        assert lobby_msg.reactions == []
        assert calls == [lobby_msg]

        join_message = FakeWordChainMessage("?참가", friend, channel)
        join_ctx = FakeWordChainContext(channel, friend, message=join_message)
        await bot.handle_wordchain_join(join_ctx)
        assert join_message.reactions == ["✅"]
        assert game.participants == {10, 20}

        await asyncio.sleep(0.05)
        assert game.phase == bot_module.WORDCHAIN_PHASE_PLAYING
        assert game.current_word == "학교"
        assert len(channel.sent) == 1

        # 참가자가 아닌 사람의 한글 단어는 완전히 무시 (반응·답장·상태변화 없음)
        before = (game.current_word, set(game.used_words), game.chain_count, game.last_player_id)
        outsider_msg = FakeWordChainMessage("교실", bystander, channel)
        await bot.on_message(outsider_msg)
        assert outsider_msg.reactions == []
        assert calls == [lobby_msg, outsider_msg]
        assert (
            game.current_word,
            set(game.used_words),
            game.chain_count,
            game.last_player_id,
        ) == before
        assert len(channel.sent) == 1

        # 유효한 단어 → ✅, 상태 갱신, 다음 글자 안내
        ok_msg = FakeWordChainMessage("교과서", starter, channel)
        await bot.on_message(ok_msg)
        assert ok_msg.reactions == ["✅"]
        assert game.current_word == "교과서"
        assert game.chain_count == 1
        assert game.last_player_id == 10
        assert "다음 시작 글자" in channel.sent[-1]["content"]
        assert "서" in channel.sent[-1]["content"]

        # 같은 사람이 연속으로 두 번 → ❌ 안내만 하고 탈락시키지 않는다
        same_msg = FakeWordChainMessage("서점", starter, channel)
        await bot.on_message(same_msg)
        assert same_msg.reactions == ["❌"]
        assert "연속" in channel.sent[-1]["content"]
        assert bot.wordchain_games.get(channel.id) is game
        assert 10 in game.participants
        assert game.chain_count == 1

        # 다른 참가자가 이어 간다
        friend_msg = FakeWordChainMessage("서점", friend, channel)
        await bot.on_message(friend_msg)
        assert friend_msg.reactions == ["✅"]
        assert game.last_player_id == 20
        assert game.chain_count == 2
        assert game.current_word == "서점"

        # 다시 첫 참가자가 이어 간다
        ok_msg2 = FakeWordChainMessage("점수", starter, channel)
        await bot.on_message(ok_msg2)
        assert ok_msg2.reactions == ["✅"]
        assert game.chain_count == 3
        assert game.current_word == "점수"

        # 종료 요약 임베드
        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")
        assert channel.id not in bot.wordchain_games
        summary = end_ctx.sent[-1][1]["embed"]
        assert summary.title == "끝말잇기 종료"
        fields = _embed_fields(summary)
        assert fields["모드"] == "멀티플레이"
        assert fields["이어간 횟수"] == "3번"
        assert fields["마지막 단어"] == "점수"
        assert fields["사용 단어 수"] == "4개"
        assert not any(
            _contains_emoji(name) or _contains_emoji(value)
            for name, value in fields.items()
        )

    asyncio.run(scenario())


def test_on_message_ignores_command_and_spaced_chat_while_wordchain_active(monkeypatch):
    bot = bot_module.MusicBot()
    calls = _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2030)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]

        messages = [
            FakeWordChainMessage("?재생 아이유 좋은날", starter, channel),
            FakeWordChainMessage("오늘 날씨 어때", starter, channel),
            FakeWordChainMessage("사과!", starter, channel),
            FakeWordChainMessage("학교 ", starter, channel),
            FakeWordChainMessage("<@999> 학교", starter, channel),
        ]
        for msg in messages:
            await bot.on_message(msg)
            assert msg.reactions == []
        assert calls == messages
        assert game.current_word == ""
        assert game.used_words == set()

        # 봇 계정 메시지도 무시
        bot_user = FakeWordChainUser(999, "봇", bot=True)
        bot_msg = FakeWordChainMessage("학교", bot_user, channel)
        await bot.on_message(bot_msg)
        assert bot_msg.reactions == []
        assert calls == messages

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_unknown_word_404_strikes_show_remaining_and_third_eliminates_in_bot_mode(
    monkeypatch,
):
    bot = bot_module.MusicBot()
    calls = _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2040)
    starter = FakeWordChainUser(10, "성빈")
    word = "가나다라"
    assert word not in bot_module.WORDCHAIN_WORD_SET
    url = bot_module.build_wordchain_wiki_url(word)
    search_url = bot_module.build_wordchain_wiki_search_url(word)
    sessions = _patch_fake_session(
        monkeypatch,
        {
            url: (404, "{}"),
            search_url: (
                200,
                json.dumps(
                    {
                        "query": {
                            "search": [
                                {"title": "가나 문화", "snippet": "다른 문서이다."}
                            ]
                        }
                    },
                    ensure_ascii=False,
                ),
            ),
        },
    )

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]
        turn_task = game.turn_task

        # 1·2번째 무효 단어: ❌ 반응 + 남은 기회 안내, 탈락 아님 · 타이머 유지
        for attempt, remaining in ((1, 2), (2, 1)):
            msg = FakeWordChainMessage(word, starter, channel)
            await bot.on_message(msg)
            await asyncio.sleep(0)
            assert msg.reactions == ["❌"]
            assert (
                channel.sent[-1]["content"]
                == f"사전에 없는 단어 같아요: {word} (남은 기회 {remaining}/3)"
            )
            assert game.strikes[10] == attempt
            assert bot.wordchain_games.get(channel.id) is game
            assert 10 in game.participants
            assert game.turn_task is turn_task and not turn_task.done()
            assert game.used_words == set()
            assert game.chain_count == 0

        # 3번째 무효 단어: 기회를 모두 써서 탈락 → 봇 승리로 게임 종료
        third = FakeWordChainMessage(word, starter, channel)
        await bot.on_message(third)
        await asyncio.sleep(0)
        assert third.reactions == ["❌"]
        assert (
            channel.sent[-2]["content"]
            == f"사전에 없는 단어 같아요: {word} (남은 기회 0/3)"
        )
        assert channel.sent[-1]["content"] == "성빈 님 탈락! 봇 승리!"
        summary = channel.sent[-1]["embed"]
        assert summary.title == "끝말잇기 종료"
        assert _embed_fields(summary)["이어간 횟수"] == "0번"
        assert game.strikes[10] == 3
        assert bot.wordchain_games.get(channel.id) is None
        assert turn_task is not None and turn_task.done()
        assert calls == []
        # summary 404 후 검색 API까지 세 번 모두 확인했다
        assert len(sessions) == 6
        for idx in range(3):
            assert sessions[idx * 2].requested_urls == [url]
            assert sessions[idx * 2 + 1].requested_urls == [search_url]

    asyncio.run(scenario())


def test_wordchain_on_message_lookup_timeout_fails_gracefully(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2041)
    starter = FakeWordChainUser(10, "성빈")
    word = "가나다라"
    url = bot_module.build_wordchain_wiki_url(word)
    _patch_fake_session(monkeypatch, {url: asyncio.TimeoutError()})

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]

        # 네트워크·API 타임아웃은 참가자 잘못이 아니므로 기회를 깎지 않는다
        for _ in range(3):
            msg = FakeWordChainMessage(word, starter, channel)
            await bot.on_message(msg)
            assert msg.reactions == []
            assert channel.sent[-1]["content"] == bot_module.WORDCHAIN_LOOKUP_FAILED_MESSAGE
            assert game.strikes == {}
            assert not any("탈락" in str(m.get("content")) for m in channel.sent)
            assert bot.wordchain_games.get(channel.id) is game
            assert 10 in game.participants
            assert game.current_word == ""
            assert game.used_words == set()
            assert game.chain_count == 0

        # 그러자 게임을 계속할 수 있다
        ok = FakeWordChainMessage("사과", starter, channel)
        await bot.on_message(ok)
        assert ok.reactions == ["✅"]
        assert "사과" in game.used_words
        assert bot.wordchain_games.get(channel.id) is game
        assert game.strikes == {}

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_builtin_word_skips_wiki_during_turn(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    sessions = _patch_fake_session(monkeypatch, {})
    channel = FakeChannel(2042)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]

        msg = FakeWordChainMessage("사과", starter, channel)
        await bot.on_message(msg)
        assert msg.reactions == ["✅"]
        assert sessions == []
        assert "사과" in game.used_words

    asyncio.run(scenario())


def test_wordchain_status_embed_shows_starts_count_and_participants(monkeypatch):
    bot = bot_module.MusicBot()
    channel = FakeChannel(2050)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]

        status_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(status_ctx, "상태")
        fields = _embed_fields(status_ctx.sent[-1][1]["embed"])
        assert fields["현재 단어"] == "없음"
        assert fields["다음 시작 글자"] == "자유롭게 첫 단어 입력"
        assert fields["참가자"].startswith("1명")
        assert "?참가" in fields["참가자"]
        assert "?끝말잇기 참여" in fields["참가자"]
        assert fields["이어간 횟수"] == "0번"
        assert fields["마지막 플레이어"] == "없음"
        assert "기회 3번" in fields["남은 기회"]
        assert "성빈 3/3" in fields["남은 기회"]

        # 두음법칙 상태 표시: 분류 → 류 · 유
        game.used_words.add("분류")
        game.current_word = "분류"
        game.last_player_id = 10
        game.last_player_name = "성빈"
        game.chain_count = 1
        game.strikes[10] = 1
        status_ctx2 = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(status_ctx2, "상태")
        embed = status_ctx2.sent[-1][1]["embed"]
        fields2 = _embed_fields(embed)
        assert embed.title == "끝말잇기 상태"
        assert fields2["현재 단어"] == "분류"
        assert fields2["다음 시작 글자"] == "류 · 유"
        assert fields2["이어간 횟수"] == "1번"
        assert fields2["마지막 플레이어"] == "성빈"
        assert "기회 3번" in fields2["남은 기회"]
        assert "성빈 2/3" in fields2["남은 기회"]
        assert not any(_contains_emoji(name) or _contains_emoji(value) for name, value in fields2.items())

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_end_and_status_without_game_are_clean():
    bot = bot_module.MusicBot()
    channel = FakeChannel(2051)
    user = FakeWordChainUser(10, "성빈")

    end_ctx = FakeWordChainContext(channel, user)
    asyncio.run(bot.handle_wordchain(end_ctx, "종료"))
    assert end_ctx.sent[-1] == (("진행 중인 끝말잇기가 없어요.",), {})

    status_ctx = FakeWordChainContext(channel, user)
    asyncio.run(bot.handle_wordchain(status_ctx, "상태"))
    assert status_ctx.sent[-1] == (("진행 중인 끝말잇기가 없어요.",), {})


def test_wordchain_start_while_active_informs_how_to_play_or_end(monkeypatch):
    bot = bot_module.MusicBot()
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.05)
    channel = FakeChannel(2052)
    user = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, user)
        await bot.handle_wordchain(ctx, None)
        again = FakeWordChainContext(channel, user)
        await bot.handle_wordchain(again, "시작")
        msg = again.sent[-1][0][0]
        assert "이미" in msg and "진행 중" in msg
        assert "?끝말잇기 상태" in msg
        assert "?끝말잇기 종료" in msg

        end_ctx = FakeWordChainContext(channel, user)
        await bot.handle_wordchain(end_ctx, "종료")
        await asyncio.sleep(0.01)

    asyncio.run(scenario())


def test_wordchain_leave_removes_participant_and_ends_when_empty(monkeypatch):
    bot = bot_module.MusicBot()
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 10)
    channel = FakeChannel(2060)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, None)
        join_ctx = FakeWordChainContext(channel, friend)
        await bot.handle_wordchain_join(join_ctx)
        assert bot.wordchain_games[channel.id].participants == {10, 20}

        outsider_ctx = FakeWordChainContext(channel, FakeWordChainUser(30, "구경꾼"))
        await bot.handle_wordchain(outsider_ctx, "나가기")
        assert outsider_ctx.sent[-1] == (("참가 중인 끝말잇기가 없어요.",), {})

        leave_ctx = FakeWordChainContext(channel, friend)
        await bot.handle_wordchain(leave_ctx, "나가기")
        assert bot.wordchain_games[channel.id].participants == {10}
        assert "(현재 1명)" in leave_ctx.sent[-1][0][0]

        last_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(last_ctx, "나가기")
        assert channel.id not in bot.wordchain_games
        assert "모두 나가서" in last_ctx.sent[-1][0][0]
        assert last_ctx.sent[-1][1]["embed"].title == "끝말잇기 종료"
        await asyncio.sleep(0.01)

    asyncio.run(scenario())


def test_wordchain_turn_timer_constant_and_started_in_bot_and_multi(monkeypatch):
    assert bot_module.WORDCHAIN_TURN_SECONDS == 8
    assert bot_module.WORDCHAIN_MAX_STRIKES == 3
    bot = bot_module.MusicBot()
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")

    async def scenario():
        # 봇 모드: 시작하자마자 8초 타이머가 돌고 시작 안내에 8초 제한이 있다
        bot_channel = FakeChannel(2101)
        bot_ctx = FakeWordChainContext(bot_channel, starter)
        await bot.handle_wordchain(bot_ctx, "봇")
        bot_game = bot.wordchain_games[bot_channel.id]
        assert bot_game.phase == bot_module.WORDCHAIN_PHASE_PLAYING
        assert bot_game.turn_task is not None
        assert not bot_game.turn_task.done()
        start_embed = bot_ctx.sent[-1][1]["embed"]
        assert "8초 제한" in start_embed.description
        assert "기회 3번" in start_embed.description
        assert "한 번 틀리면" not in start_embed.description
        end_bot_ctx = FakeWordChainContext(bot_channel, starter)
        await bot.handle_wordchain(end_bot_ctx, "종료")

        # 멀티 모드: 5초 모집이 끝나 playing 이 되면 타이머가 돈다
        monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.02)
        monkeypatch.setattr(
            bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교"
        )
        channel = FakeChannel(2102)
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "시작")
        game = bot.wordchain_games[channel.id]
        assert game.phase == bot_module.WORDCHAIN_PHASE_LOBBY
        assert game.turn_task is None
        assert "8초 제한" in ctx.sent[-1][0][0]
        assert "기회 3번" in ctx.sent[-1][0][0]
        join_ctx = FakeWordChainContext(channel, friend)
        await bot.handle_wordchain_join(join_ctx)
        await asyncio.sleep(0.05)
        assert game.phase == bot_module.WORDCHAIN_PHASE_PLAYING
        assert game.turn_task is not None
        assert not game.turn_task.done()
        assert "8초 제한" in channel.sent[-1]["content"]
        assert "기회 3번" in channel.sent[-1]["content"]

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_bot_turn_timer_resets_after_valid_word(monkeypatch):
    monkeypatch.setattr(bot_module, "WORDCHAIN_TURN_SECONDS", 0.2)
    monkeypatch.setattr(bot_module, "pick_wordchain_bot_word", lambda *a, **k: "교실")
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2110)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]
        first_task = game.turn_task
        assert first_task is not None and not first_task.done()

        await asyncio.sleep(0.12)
        assert bot.wordchain_games.get(channel.id) is game

        msg = FakeWordChainMessage("학교", starter, channel)
        await bot.on_message(msg)
        assert msg.reactions == ["✅"]
        assert game.current_word == "교실"
        assert game.chain_count == 2
        second_task = game.turn_task
        assert second_task is not None
        assert second_task is not first_task
        await asyncio.sleep(0)
        assert first_task.done()  # 이전 타이머는 취소됐다

        # 원래 타이머가 터졌을 시각이 지나도 리셋된 타이머 덕에 아직 살아 있다
        await asyncio.sleep(0.12)
        assert bot.wordchain_games.get(channel.id) is game
        assert not second_task.done()

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_multi_turn_timer_resets_after_valid_word(monkeypatch):
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.01)
    monkeypatch.setattr(bot_module, "WORDCHAIN_TURN_SECONDS", 0.2)
    monkeypatch.setattr(
        bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교"
    )
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2111)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        await bot.handle_wordchain(FakeWordChainContext(channel, starter), "시작")
        await asyncio.sleep(0.04)
        game = bot.wordchain_games[channel.id]
        assert game.phase == bot_module.WORDCHAIN_PHASE_PLAYING
        first_task = game.turn_task
        assert first_task is not None and not first_task.done()

        await asyncio.sleep(0.12)
        assert bot.wordchain_games.get(channel.id) is game

        msg = FakeWordChainMessage("교과서", starter, channel)
        await bot.on_message(msg)
        assert msg.reactions == ["✅"]
        assert game.current_word == "교과서"
        second_task = game.turn_task
        assert second_task is not None and second_task is not first_task
        await asyncio.sleep(0)
        assert first_task.done()

        await asyncio.sleep(0.12)
        assert bot.wordchain_games.get(channel.id) is game
        assert not second_task.done()

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_turn_timer_timeout_ends_bot_game(monkeypatch):
    monkeypatch.setattr(bot_module, "WORDCHAIN_TURN_SECONDS", 0.03)
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2120)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]
        assert game.turn_task is not None
        await asyncio.sleep(0.08)
        assert channel.id not in bot.wordchain_games
        assert game.turn_task is None
        assert (
            channel.sent[-1]["content"]
            == "시간 초과! 8초 안에 입력하지 못했어요. 봇 승리!"
        )
        assert channel.sent[-1]["embed"].title == "끝말잇기 종료"

    asyncio.run(scenario())


def test_wordchain_turn_timer_timeout_ends_multi_game(monkeypatch):
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.01)
    monkeypatch.setattr(bot_module, "WORDCHAIN_TURN_SECONDS", 0.1)
    monkeypatch.setattr(
        bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교"
    )
    bot = bot_module.MusicBot()
    channel = FakeChannel(2121)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")

    async def scenario():
        await bot.handle_wordchain(FakeWordChainContext(channel, starter), "시작")
        await bot.handle_wordchain_join(FakeWordChainContext(channel, friend))
        await asyncio.sleep(0.04)
        game = bot.wordchain_games[channel.id]
        assert game.phase == bot_module.WORDCHAIN_PHASE_PLAYING
        assert channel.id in bot.wordchain_games
        await asyncio.sleep(0.1)
        assert channel.id not in bot.wordchain_games
        assert (
            channel.sent[-1]["content"]
            == "시간 초과! 8초 안에 이어가지 못해 게임이 끝났어요."
        )
        embed = channel.sent[-1]["embed"]
        assert embed.title == "끝말잇기 종료"
        fields = _embed_fields(embed)
        assert fields["이어간 횟수"] == "0번"
        assert fields["마지막 단어"] == "학교"
        assert fields["사용 단어 수"] == "1개"

    asyncio.run(scenario())


def test_wordchain_end_command_cancels_turn_timer(monkeypatch):
    bot = bot_module.MusicBot()
    channel = FakeChannel(2130)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]
        task = game.turn_task
        assert task is not None

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")
        await asyncio.sleep(0)
        assert channel.id not in bot.wordchain_games
        assert game.turn_task is None
        assert task.done()
        assert end_ctx.sent[-1][1]["embed"].title == "끝말잇기 종료"

    asyncio.run(scenario())


def test_wordchain_close_cancels_all_turn_timers(monkeypatch):
    bot = bot_module.MusicBot()
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ch1 = FakeChannel(2131)
        ch2 = FakeChannel(2132)
        await bot.handle_wordchain(FakeWordChainContext(ch1, starter), "봇")
        await bot.handle_wordchain(FakeWordChainContext(ch2, starter), "봇")
        tasks = [
            bot.wordchain_games[ch1.id].turn_task,
            bot.wordchain_games[ch2.id].turn_task,
        ]
        assert all(t is not None and not t.done() for t in tasks)
        await bot.close()
        await asyncio.sleep(0)
        assert all(t.done() for t in tasks)
        assert all(g.turn_task is None for g in bot.wordchain_games.values())

    asyncio.run(scenario())


def test_wordchain_bot_mode_three_strikes_wrong_start_shows_remaining_and_eliminates_on_third(
    monkeypatch,
):
    monkeypatch.setattr(bot_module, "pick_wordchain_bot_word", lambda *a, **k: "교실")
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2140)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]

        ok = FakeWordChainMessage("학교", starter, channel)
        await bot.on_message(ok)
        assert ok.reactions == ["✅"]
        assert game.current_word == "교실"
        assert game.chain_count == 2
        task = game.turn_task

        # 1·2번째는 기회만 차감하고 계속 진행 (턴 타이머는 그대로)
        for attempt, remaining in ((1, 2), (2, 1)):
            wrong = FakeWordChainMessage("친구", starter, channel)
            await bot.on_message(wrong)
            await asyncio.sleep(0)
            assert wrong.reactions == ["❌"]
            reason = channel.sent[-1]["content"]
            assert "'실'" in reason and "시작하는 단어" in reason
            assert f"(남은 기회 {remaining}/3)" in reason
            assert game.strikes[10] == attempt
            assert bot.wordchain_games.get(channel.id) is game
            assert 10 in game.participants
            assert game.turn_task is task and not task.done()
            assert game.current_word == "교실"
            assert game.chain_count == 2

        # 3번째에 탈락 → 봇 승리
        third = FakeWordChainMessage("친구", starter, channel)
        await bot.on_message(third)
        await asyncio.sleep(0)
        assert third.reactions == ["❌"]
        reason = channel.sent[-2]["content"]
        assert "'실'" in reason and "시작하는 단어" in reason
        assert "(남은 기회 0/3)" in reason
        assert channel.sent[-1]["content"] == "성빈 님 탈락! 봇 승리!"
        assert channel.sent[-1]["embed"].title == "끝말잇기 종료"
        assert game.strikes[10] == 3
        assert bot.wordchain_games.get(channel.id) is None
        assert task is not None and task.done()

    asyncio.run(scenario())


def test_wordchain_bot_mode_three_duplicates_eliminate_on_third(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    channel = FakeChannel(2141)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]
        game.current_word = "학교"
        game.used_words.add("학교")
        game.chain_count = 1

        for attempt, remaining in ((1, 2), (2, 1)):
            dup = FakeWordChainMessage("학교", starter, channel)
            await bot.on_message(dup)
            await asyncio.sleep(0)
            assert dup.reactions == ["❌"]
            assert (
                channel.sent[-1]["content"]
                == f"이미 사용한 단어예요: 학교 (남은 기회 {remaining}/3)"
            )
            assert game.strikes[10] == attempt
            assert bot.wordchain_games.get(channel.id) is game
            assert 10 in game.participants

        third = FakeWordChainMessage("학교", starter, channel)
        await bot.on_message(third)
        await asyncio.sleep(0)
        assert third.reactions == ["❌"]
        assert (
            channel.sent[-2]["content"]
            == "이미 사용한 단어예요: 학교 (남은 기회 0/3)"
        )
        assert channel.sent[-1]["content"] == "성빈 님 탈락! 봇 승리!"
        assert game.strikes[10] == 3
        assert bot.wordchain_games.get(channel.id) is None

    asyncio.run(scenario())


def test_wordchain_multi_mode_three_strikes_last_player_standing_wins(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.01)
    monkeypatch.setattr(
        bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교"
    )
    channel = FakeChannel(2150)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")

    async def scenario():
        await bot.handle_wordchain(FakeWordChainContext(channel, starter), "시작")
        await bot.handle_wordchain_join(FakeWordChainContext(channel, friend))
        await asyncio.sleep(0.04)
        game = bot.wordchain_games[channel.id]
        assert game.participants == {10, 20}
        task = game.turn_task
        assert task is not None

        # 1·2번째 실수: 기회만 차감, 두 참가자 모두 유지
        for attempt, remaining in ((1, 2), (2, 1)):
            wrong = FakeWordChainMessage("친구", starter, channel)
            await bot.on_message(wrong)
            await asyncio.sleep(0)
            assert wrong.reactions == ["❌"]
            message = channel.sent[-1]["content"]
            assert "'교'" in message and f"(남은 기회 {remaining}/3)" in message
            assert game.strikes[10] == attempt
            assert game.participants == {10, 20}
            assert bot.wordchain_games.get(channel.id) is game
            assert game.turn_task is task and not task.done()

        # 3번째 실수: 탈락 → 마지막 남은 윤재 님 승리
        third = FakeWordChainMessage("친구", starter, channel)
        await bot.on_message(third)
        await asyncio.sleep(0)
        assert third.reactions == ["❌"]
        assert "(남은 기회 0/3)" in channel.sent[-2]["content"]
        assert channel.sent[-1]["content"] == "성빈 님 탈락! 윤재 님 승리!"
        assert channel.sent[-1]["embed"].title == "끝말잇기 종료"
        assert bot.wordchain_games.get(channel.id) is None
        assert game.participants == {20}
        assert game.strikes == {10: 3}
        assert task.done()

    asyncio.run(scenario())


def test_wordchain_multi_mode_three_strikes_continues_with_three_players(
    monkeypatch,
):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.01)
    monkeypatch.setattr(
        bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교"
    )
    channel = FakeChannel(2151)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")
    third = FakeWordChainUser(30, "민수")

    async def scenario():
        await bot.handle_wordchain(FakeWordChainContext(channel, starter), "시작")
        await bot.handle_wordchain_join(FakeWordChainContext(channel, friend))
        await bot.handle_wordchain_join(FakeWordChainContext(channel, third))
        await asyncio.sleep(0.04)
        game = bot.wordchain_games[channel.id]
        assert game.participants == {10, 20, 30}
        old_task = game.turn_task

        # 1·2번째 실수: 기회만 차감, 3명 그대로
        for attempt, remaining in ((1, 2), (2, 1)):
            wrong = FakeWordChainMessage("친구", starter, channel)
            await bot.on_message(wrong)
            await asyncio.sleep(0)
            assert wrong.reactions == ["❌"]
            assert f"(남은 기회 {remaining}/3)" in channel.sent[-1]["content"]
            assert game.strikes[10] == attempt
            assert game.participants == {10, 20, 30}
            assert bot.wordchain_games.get(channel.id) is game
            assert game.turn_task is old_task and not old_task.done()

        # 3번째 실수: 탈락, 남은 참가자 2명 → 게임 계속 · 타이머 재시작
        wrong = FakeWordChainMessage("친구", starter, channel)
        await bot.on_message(wrong)
        await asyncio.sleep(0)
        assert wrong.reactions == ["❌"]
        assert "(남은 기회 0/3)" in channel.sent[-2]["content"]
        assert 10 not in game.participants
        assert game.participants == {20, 30}
        assert bot.wordchain_games.get(channel.id) is game
        assert channel.sent[-1]["content"] == "성빈 님 탈락! (남은 참가자 2명)"
        new_task = game.turn_task
        assert new_task is not None and new_task is not old_task
        assert old_task.done()

        # 탈락한 사람의 단어는 이제 무시된다
        eliminated_msg = FakeWordChainMessage("교실", starter, channel)
        await bot.on_message(eliminated_msg)
        assert eliminated_msg.reactions == []
        assert game.current_word == "학교"

        # 남은 참가자가 이어 가면 ✅
        friend_msg = FakeWordChainMessage("교실", friend, channel)
        await bot.on_message(friend_msg)
        assert friend_msg.reactions == ["✅"]
        assert game.current_word == "교실"

        # 민수 님이 세 번 틀리면 남은 참가자는 윤재 님 1명 → 윤재 님 승리로 종료
        for attempt, remaining in ((1, 2), (2, 1)):
            third_wrong = FakeWordChainMessage("학교", third, channel)
            await bot.on_message(third_wrong)
            await asyncio.sleep(0)
            assert third_wrong.reactions == ["❌"]
            assert (
                channel.sent[-1]["content"]
                == f"이미 사용한 단어예요: 학교 (남은 기회 {remaining}/3)"
            )
            assert game.strikes[30] == attempt
            assert 30 in game.participants
            assert bot.wordchain_games.get(channel.id) is game

        final_wrong = FakeWordChainMessage("학교", third, channel)
        await bot.on_message(final_wrong)
        await asyncio.sleep(0)
        assert final_wrong.reactions == ["❌"]
        assert channel.sent[-2]["content"] == "이미 사용한 단어예요: 학교 (남은 기회 0/3)"
        assert channel.sent[-1]["content"] == "민수 님 탈락! 윤재 님 승리!"
        assert channel.sent[-1]["embed"].title == "끝말잇기 종료"
        assert game.strikes[30] == 3
        assert bot.wordchain_games.get(channel.id) is None

    asyncio.run(scenario())


def test_wordchain_multi_mode_three_strikes_solo_ends_game(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.01)
    monkeypatch.setattr(
        bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교"
    )
    channel = FakeChannel(2152)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        await bot.handle_wordchain(FakeWordChainContext(channel, starter), "시작")
        await asyncio.sleep(0.04)
        game = bot.wordchain_games[channel.id]
        assert game.participants == {10}
        task = game.turn_task

        for attempt, remaining in ((1, 2), (2, 1)):
            wrong = FakeWordChainMessage("친구", starter, channel)
            await bot.on_message(wrong)
            await asyncio.sleep(0)
            assert wrong.reactions == ["❌"]
            assert f"(남은 기회 {remaining}/3)" in channel.sent[-1]["content"]
            assert game.strikes[10] == attempt
            assert game.participants == {10}
            assert bot.wordchain_games.get(channel.id) is game
            assert game.turn_task is task and not task.done()

        third = FakeWordChainMessage("친구", starter, channel)
        await bot.on_message(third)
        await asyncio.sleep(0)
        assert third.reactions == ["❌"]
        assert "(남은 기회 0/3)" in channel.sent[-2]["content"]
        assert channel.sent[-1]["content"] == "성빈 님 탈락! 게임 종료!"
        assert channel.sent[-1]["embed"].title == "끝말잇기 종료"
        assert bot.wordchain_games.get(channel.id) is None
        assert game.participants == set()
        assert game.strikes == {10: 3}
        assert task.done()

    asyncio.run(scenario())


def test_wordchain_multi_same_player_message_does_not_consume_strike(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    monkeypatch.setattr(bot_module, "WORDCHAIN_LOBBY_SECONDS", 0.01)
    monkeypatch.setattr(
        bot_module, "pick_wordchain_opening_word", lambda *a, **k: "학교"
    )
    channel = FakeChannel(2154)
    starter = FakeWordChainUser(10, "성빈")
    friend = FakeWordChainUser(20, "윤재")

    async def scenario():
        await bot.handle_wordchain(FakeWordChainContext(channel, starter), "시작")
        await bot.handle_wordchain_join(FakeWordChainContext(channel, friend))
        await asyncio.sleep(0.04)
        game = bot.wordchain_games[channel.id]

        first = FakeWordChainMessage("교실", starter, channel)
        await bot.on_message(first)
        assert first.reactions == ["✅"]
        assert game.last_player_id == 10

        # 같은 사람이 연달아 두 번 → ❌ 안내만 하고 기회를 깎지 않는다
        twice = FakeWordChainMessage("실패", starter, channel)
        await bot.on_message(twice)
        await asyncio.sleep(0)
        assert twice.reactions == ["❌"]
        assert "연속" in channel.sent[-1]["content"]
        assert "남은 기회" not in channel.sent[-1]["content"]
        assert game.strikes == {}
        assert game.participants == {10, 20}
        assert game.current_word == "교실"

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_on_message_accepts_spaced_wiki_search_title_in_game(monkeypatch):
    bot = bot_module.MusicBot()
    _patch_wordchain_process_commands(monkeypatch, bot)
    word = "사과주스"
    assert word not in bot_module.WORDCHAIN_WORD_SET
    summary_url = bot_module.build_wordchain_wiki_url(word)
    search_url = bot_module.build_wordchain_wiki_search_url(word)
    search_payload = {
        "query": {
            "search": [
                {
                    "title": "사과 주스",
                    "snippet": "<span class=\"searchmatch\">사과 주스</span>는 음료이다.",
                }
            ]
        }
    }
    _patch_fake_session(
        monkeypatch,
        {
            summary_url: (404, "{}"),
            search_url: (200, json.dumps(search_payload, ensure_ascii=False)),
        },
    )
    channel = FakeChannel(2153)
    starter = FakeWordChainUser(10, "성빈")

    async def scenario():
        ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(ctx, "봇")
        game = bot.wordchain_games[channel.id]

        msg = FakeWordChainMessage(word, starter, channel)
        await bot.on_message(msg)
        assert msg.reactions == ["✅"]
        assert word in game.used_words
        assert game.chain_count == 2  # 사용자 단어 + 봇 대답
        assert channel.sent[-1]["content"].startswith("봇: **")

        end_ctx = FakeWordChainContext(channel, starter)
        await bot.handle_wordchain(end_ctx, "종료")

    asyncio.run(scenario())


def test_wordchain_commands_registered_as_hybrid_with_aliases(registered_bot, monkeypatch):
    command = registered_bot.get_command("끝말잇기")
    assert command is not None and command.name == "끝말잇기"
    assert set(command.aliases) == {"끝말", "wordchain"}
    assert isinstance(command, discord.ext.commands.HybridCommand)
    assert command.app_command is not None
    app_params = {param.name: param for param in command.app_command.parameters}
    assert "mode" in app_params
    assert app_params["mode"].required is False

    join = registered_bot.get_command("참가")
    assert join is not None and join.name == "참가"
    assert set(join.aliases) == {"참여", "join"}
    assert isinstance(join, discord.ext.commands.HybridCommand)
    assert join.app_command is not None

    # 기존 명령·별칭과 겹치지 않는다
    owners = {}
    for existing in registered_bot.commands:
        for alias in [existing.name, *existing.aliases]:
            owners.setdefault(alias, set()).add(existing.name)
    assert owners["참가"] == {"참가"}
    assert owners["참여"] == {"참가"}
    assert owners["join"] == {"참가"}
    assert owners["끝말잇기"] == {"끝말잇기"}
    assert owners["끝말"] == {"끝말잇기"}
    assert owners["wordchain"] == {"끝말잇기"}

    called = []

    async def fake_handle_wordchain(context, mode=None):
        called.append(("wordchain", mode))

    async def fake_handle_join(context):
        called.append(("join", None))

    monkeypatch.setattr(registered_bot, "handle_wordchain", fake_handle_wordchain)
    monkeypatch.setattr(registered_bot, "handle_wordchain_join", fake_handle_join)

    cases = [
        ("?끝말잇기", None),
        ("?끝말잇기 시작", "시작"),
        ("?끝말잇기 start", "start"),
        ("?끝말잇기 봇", "봇"),
        ("?끝말잇기 종료", "종료"),
        ("?끝말잇기 상태", "상태"),
        ("?끝말잇기 참여", "참여"),
        ("?끝말잇기 나가기", "나가기"),
        ("?끝말", None),
        ("?wordchain", None),
    ]
    for content, expected_mode in cases:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid, content
        assert ctx.command.name == "끝말잇기"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] == ("wordchain", expected_mode)

    for content in ["?참가", "?참여", "?join"]:
        ctx = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert ctx.valid, content
        assert ctx.command.name == "참가"
        asyncio.run(registered_bot.invoke(ctx))
        assert called[-1] == ("join", None)

    for reserved in ["참가", "참여", "join", "끝말잇기"]:
        display, error = bot_module.validate_shortcut_name(reserved)
        assert display is None
        assert "이미 있는 명령어" in error


def test_help_and_readme_document_wordchain_command():
    embed = bot_module.build_help_embed("features")
    fields = _embed_fields(embed)
    field_name = "?끝말잇기 [봇|상태|종료]"
    assert field_name in fields
    assert "두음법칙" in fields[field_name]
    assert "?참가" in fields[field_name]
    assert not _contains_emoji(field_name)
    assert not _contains_emoji(fields[field_name])

    assert "8초 제한" in fields[field_name]
    assert "기회 3번" in fields[field_name]
    assert "탈락" in fields[field_name]

    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "?끝말잇기" in readme
    assert "/끝말잇기" in readme
    assert "?참가" in readme
    assert "두음법칙" in readme
    assert "8초 제한" in readme
    assert "기회 3번" in readme
    assert "남은 기회" in readme
    assert "한 번 틀리면" not in readme
    assert "사과주스" in readme
    assert "X.0 → X.1 → X.2 → X.3 → X.4 → X.5 → (X+1).0" in readme
    assert ".5" in readme

# ---------------------------------------------------------------------------
# 16) ?재생 시작 지연 단축 — 직통 스트림 빠른 경로·클라이언트 기억·타이밍 로그
# ---------------------------------------------------------------------------
def test_ordered_player_clients_promotes_last_working_client_without_duplicates():
    # 직통 스트림은 JS 챌린지가 없는 visionos·ios_producer 를 먼저, 기존 default 는 맨 뒤에 둔다
    assert bot_module.DIRECT_STREAM_PLAYER_CLIENT_SEQUENCE == (
        "visionos",
        "ios_producer",
        "tv_samsung",
        "android",
        "web_embedded",
        "web_safari",
        None,
    )
    assert (
        bot_module.ordered_player_clients()
        == bot_module.DIRECT_STREAM_PLAYER_CLIENT_SEQUENCE
    )
    assert bot_module.get_last_working_player_client() is None

    bot_module.remember_working_player_client("web_embedded")
    assert bot_module.get_last_working_player_client() == "web_embedded"
    assert bot_module.ordered_player_clients() == (
        "web_embedded",
        "visionos",
        "ios_producer",
        "tv_samsung",
        "android",
        "web_safari",
        None,
    )

    bot_module.remember_working_player_client("visionos")
    assert bot_module.ordered_player_clients() == (
        "visionos",
        "ios_producer",
        "tv_samsung",
        "android",
        "web_embedded",
        "web_safari",
        None,
    )

    # None(기본 자동 선택)이 성공하면 기억을 비우고 기본 순서로 돌아간다
    bot_module.remember_working_player_client(None)
    assert (
        bot_module.ordered_player_clients()
        == bot_module.DIRECT_STREAM_PLAYER_CLIENT_SEQUENCE
    )

    # 기본 순서 밖의 클라이언트도 성공했으면 맨 앞에 둔다
    bot_module.remember_working_player_client("tv")
    assert bot_module.ordered_player_clients() == (
        "tv",
        "visionos",
        "ios_producer",
        "tv_samsung",
        "android",
        "web_embedded",
        "web_safari",
        None,
    )


def test_direct_stream_client_sequence_skips_cookie_unsupported_clients_when_cookies_configured(
    monkeypatch,
):
    monkeypatch.setattr(bot_module, "COOKIES_FILE", "")
    assert bot_module.direct_stream_player_client_sequence() == (
        "visionos",
        "ios_producer",
        "tv_samsung",
        "android",
        "web_embedded",
        "web_safari",
        None,
    )

    # 쿠키 파일을 쓰면 쿠키를 지원하지 않는 visionos·ios_producer 는 yt-dlp 가 건너뛴다
    monkeypatch.setattr(bot_module, "COOKIES_FILE", "/sdcard/Download/cookies.txt")
    assert bot_module.direct_stream_player_client_sequence() == (
        "tv_samsung",
        "android",
        "web_embedded",
        "web_safari",
        None,
    )
    assert bot_module.ordered_player_clients()[0] == "tv_samsung"


def test_direct_stream_client_names_exist_in_installed_ytdlp():
    from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS

    for client in bot_module.DIRECT_STREAM_PLAYER_CLIENT_SEQUENCE:
        if client is None:
            continue
        assert client in INNERTUBE_CLIENTS


def test_build_direct_ffmpeg_before_options_uses_reconnect_and_formats_headers():
    assert bot_module.DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS == (
        "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 2"
    )
    assert (
        bot_module.build_direct_ffmpeg_before_options(None)
        == bot_module.DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS
    )
    assert (
        bot_module.build_direct_ffmpeg_before_options({})
        == bot_module.DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS
    )

    headers = {
        "User-Agent": "Mozilla/5.0 test",
        "Cookie": "a=b",
        "Referer": "https://www.youtube.com/",
    }
    option = bot_module.build_direct_ffmpeg_before_options(headers)
    assert option.startswith(bot_module.DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS + " ")
    assert "-reconnect_delay_max 2" in option
    tokens = shlex.split(
        option[len(bot_module.DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS) + 1 :]
    )
    assert tokens[tokens.index("-user_agent") + 1] == "Mozilla/5.0 test"
    raw_headers = tokens[tokens.index("-headers") + 1]
    assert raw_headers == "Cookie: a=b\r\nReferer: https://www.youtube.com/\r\n"
    # User-Agent 는 -user_agent 로만 나가 -headers 에 중복되지 않는다
    assert "User-Agent" not in raw_headers


def test_build_direct_ffmpeg_before_options_sanitizes_header_newlines():
    option = bot_module.build_direct_ffmpeg_before_options(
        {"Cookie": "a=b\r\nX-Evil: 1", "Bad:Name": "x"}
    )
    tokens = shlex.split(option[len(bot_module.DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS) + 1 :])
    raw_headers = tokens[tokens.index("-headers") + 1]
    assert raw_headers == "Cookie: a=b X-Evil: 1\r\n"


def test_build_direct_url_ytdl_options_matches_pipe_format_js_runtime_and_client(monkeypatch):
    monkeypatch.setattr(bot_module, "detect_ytdlp_js_runtime", lambda: "node")
    options = bot_module.build_direct_url_ytdl_options(player_client="web_embedded")
    assert options["format"] == bot_module.PIPE_YTDLP_FORMAT
    assert options["noplaylist"] is True
    assert options["extract_flat"] is False
    assert options["skip_download"] is True
    assert options["source_address"] == "0.0.0.0"
    assert options["js_runtimes"] == {"node": {}}
    assert options["extractor_args"] == {
        "youtube": {"player_client": ["web_embedded"]}
    }
    assert "extractor_args" not in bot_module.YTDL_OPTIONS

    monkeypatch.setattr(bot_module, "detect_ytdlp_js_runtime", lambda: None)
    default_options = bot_module.build_direct_url_ytdl_options()
    assert "js_runtimes" not in default_options
    assert "extractor_args" not in default_options


def test_extract_direct_stream_sync_promotes_working_client_and_tries_it_first_next_call(
    monkeypatch,
):
    calls = []

    def behavior(params, call_no, target, download):
        assert download is False
        assert params["format"] == bot_module.PIPE_YTDLP_FORMAT
        assert params["extract_flat"] is False
        assert params["noplaylist"] is True
        if call_no <= 2:
            # JS 챌린지 없는 visionos·ios_producer 가 실패 → tv_samsung 으로 폴백
            raise bot_module.yt_dlp.utils.DownloadError(
                "ERROR: [youtube] abc: Requested format is not available. "
                "Use --list-formats for a list of available formats"
            )
        return {
            "title": "직통 곡",
            "webpage_url": target,
            "url": "https://rr1.googlevideo.com/videoplayback?itag=251",
            "http_headers": {"User-Agent": "GOOG-VIDEO-UA", "Cookie": "C=1"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()

    first = bot._extract_direct_stream_sync("https://www.youtube.com/watch?v=abc")
    assert isinstance(first, bot_module.DirectStreamResult)
    assert first.url == "https://rr1.googlevideo.com/videoplayback?itag=251"
    assert first.http_headers == {"User-Agent": "GOOG-VIDEO-UA", "Cookie": "C=1"}
    assert first.player_client == "tv_samsung"
    assert first.attempts == 3
    assert first.from_cache is False
    assert bot_module.get_last_working_player_client() == "tv_samsung"
    assert len(calls) == 3
    assert [
        call["extractor_args"]["youtube"]["player_client"] for call in calls
    ] == [["visionos"], ["ios_producer"], ["tv_samsung"]]

    second = bot._extract_direct_stream_sync("https://www.youtube.com/watch?v=def")
    assert second is not None
    assert second.player_client == "tv_samsung"
    assert second.from_cache is False
    # 두 번째 곡은 기억한 tv_samsung 을 맨 처음 시도한다 (visionos 로 되돌아가지 않음)
    assert len(calls) == 4
    assert calls[3]["extractor_args"] == {
        "youtube": {"player_client": ["tv_samsung"]}
    }
    assert second.attempts == 1


def test_extract_direct_stream_sync_returns_none_for_non_http_url_or_non_client_error(
    monkeypatch,
):
    calls = []

    def behavior(params, call_no, target, download):
        if target.endswith("unavailable"):
            raise bot_module.yt_dlp.utils.DownloadError(
                "ERROR: [youtube] unavailable: Video unavailable"
            )
        # rtmp 같은 비-HTTP URL 은 ffmpeg 직통 경로로 못 쓰므로 None
        return {"url": "rtmp://example.invalid/live", "http_headers": {}}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()

    assert (
        bot._extract_direct_stream_sync(
            "https://www.youtube.com/watch?v=unavailable"
        )
        is None
    )
    assert len(calls) == 1  # 클라이언트 문제가 아니면 다른 클라이언트를 재시도하지 않는다
    assert (
        bot._extract_direct_stream_sync("https://www.youtube.com/watch?v=rtmp") is None
    )
    assert bot_module.get_last_working_player_client() is None


def test_format_play_timing_log_has_fixed_fields_and_escapes_title():
    line = bot_module.format_play_timing_log(
        '제목 "따옴표"\n줄바꿈',
        search=1.234,
        resolve=2.345,
        prebuffer=0.567,
        total=4.321,
        mode="pipe",
        client="android",
    )
    assert line == (
        "[timing] track=\"제목 '따옴표' 줄바꿈\" "
        "search=1.23s resolve=2.35s prebuffer=0.57s total=4.32s "
        "mode=pipe client=android"
    )
    assert bot_module.format_play_timing_log("곡", mode="direct").endswith(
        "mode=direct client=default"
    )
    # 캐시 히트·시도 횟수는 해당될 때만 뒤에 덧붙는다
    assert bot_module.format_play_timing_log(
        "곡",
        resolve=1.5,
        mode="direct",
        client="visionos",
        cache="hit",
        tries=0,
    ).endswith("mode=direct client=visionos cache=hit tries=0")
    assert bot_module.format_play_timing_log(
        "곡",
        resolve=1.5,
        mode="direct",
        client="visionos",
        cache="miss",
        tries=1,
    ).endswith("mode=direct client=visionos cache=miss tries=1")


def test_direct_stream_cache_hits_same_webpage_url_without_reextracting(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        return {
            "title": "캐시 곡",
            "webpage_url": target,
            "url": "https://rr1.googlevideo.com/videoplayback?itag=251",
            "http_headers": {"User-Agent": "UA"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    url = "https://www.youtube.com/watch?v=cache1"

    first = bot._extract_direct_stream_sync(url)
    assert first is not None
    assert first.from_cache is False
    assert first.player_client == "visionos"
    assert first.attempts == 1
    assert len(calls) == 1

    # 같은 영상 주소를 다시 resolve 하면 캐시에서 추출 0회로 즉시 돌려준다
    second = bot._extract_direct_stream_sync(url)
    assert second is not None
    assert second.from_cache is True
    assert second.attempts == 0
    assert second.url == first.url
    assert second.http_headers == first.http_headers
    assert second.player_client == "visionos"
    assert len(calls) == 1

    # 반환한 헤더를 바꿔도 캐시 원본은 그대로고, 폐기한 뒤에야 다시 추출한다
    second.http_headers["User-Agent"] = "changed"
    third = bot._extract_direct_stream_sync(url)
    assert third.http_headers == {"User-Agent": "UA"}
    assert len(calls) == 1
    assert bot_module.invalidate_cached_direct_stream_result(url) is True
    assert bot_module.invalidate_cached_direct_stream_result(url) is False
    fourth = bot._extract_direct_stream_sync(url)
    assert fourth is not None
    assert fourth.from_cache is False
    assert len(calls) == 2


def test_direct_stream_cache_uses_expire_minus_60s_and_default_ttl():
    url_with_expire = "https://www.youtube.com/watch?v=exp1"
    result = bot_module.DirectStreamResult(
        url="https://rr1.googlevideo.com/videoplayback?itag=251&expire=1300",
        http_headers={"User-Agent": "UA"},
        player_client="visionos",
    )
    assert bot_module.cache_direct_stream_result(url_with_expire, result, now=1000) is True
    # expire 1300 - 60초 여유 → 1240 미만까지만 유효
    cached = bot_module.get_cached_direct_stream_result(url_with_expire, now=1239.9)
    assert cached is not None
    assert cached.from_cache is True
    assert (
        bot_module.get_cached_direct_stream_result(url_with_expire, now=1240) is None
    )

    url_no_expire = "https://www.youtube.com/watch?v=noexp"
    result2 = bot_module.DirectStreamResult(
        url="https://rr1.googlevideo.com/videoplayback?itag=251",
        http_headers={},
        player_client="visionos",
    )
    assert bot_module.DIRECT_STREAM_CACHE_DEFAULT_TTL_SECONDS == 15 * 60
    ttl = bot_module.DIRECT_STREAM_CACHE_DEFAULT_TTL_SECONDS
    assert bot_module.cache_direct_stream_result(url_no_expire, result2, now=2000) is True
    assert (
        bot_module.get_cached_direct_stream_result(url_no_expire, now=2000 + ttl - 0.1)
        is not None
    )
    assert (
        bot_module.get_cached_direct_stream_result(url_no_expire, now=2000 + ttl)
        is None
    )

    # 이미 만료(60초 여유 안)인 URL 은 캐시하지 않는다
    expired = bot_module.DirectStreamResult(
        url="https://rr1.googlevideo.com/videoplayback?itag=251&expire=1050",
        http_headers={},
        player_client="visionos",
    )
    assert (
        bot_module.cache_direct_stream_result(
            "https://www.youtube.com/watch?v=old", expired, now=1000
        )
        is False
    )
    assert (
        bot_module.get_cached_direct_stream_result(
            "https://www.youtube.com/watch?v=old", now=1000
        )
        is None
    )


def test_direct_stream_cache_evicts_oldest_entry_over_max_entries():
    max_entries = bot_module.DIRECT_STREAM_CACHE_MAX_ENTRIES
    assert max_entries >= 1
    for index in range(max_entries):
        result = bot_module.DirectStreamResult(
            url=f"https://rr1.googlevideo.com/videoplayback?itag=251&expire=9999999999&n={index}",
            player_client="visionos",
        )
        assert (
            bot_module.cache_direct_stream_result(
                f"https://www.youtube.com/watch?v=k{index}", result, now=1000
            )
            is True
        )
    # 가장 오래된 k0 을 조회하면 최신으로 올라가므로 이번에 밀려나는 건 그다음(k1)이다
    assert (
        bot_module.get_cached_direct_stream_result(
            "https://www.youtube.com/watch?v=k0", now=1001
        )
        is not None
    )
    extra = bot_module.DirectStreamResult(
        url="https://rr1.googlevideo.com/videoplayback?itag=251&expire=9999999999&n=extra",
        player_client="visionos",
    )
    assert (
        bot_module.cache_direct_stream_result(
            "https://www.youtube.com/watch?v=extra", extra, now=1002
        )
        is True
    )
    assert (
        bot_module.get_cached_direct_stream_result(
            "https://www.youtube.com/watch?v=k0", now=1003
        )
        is not None
    )
    assert (
        bot_module.get_cached_direct_stream_result(
            "https://www.youtube.com/watch?v=k1", now=1003
        )
        is None
    )
    assert (
        bot_module.get_cached_direct_stream_result(
            "https://www.youtube.com/watch?v=extra", now=1003
        )
        is not None
    )


def test_advance_logs_direct_cache_miss_then_hit_for_same_track(monkeypatch, caplog):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    calls = []

    def behavior(params, call_no, target, download):
        return {
            "title": "검색 캐시 곡",
            "webpage_url": target,
            "url": "https://rr1.googlevideo.com/videoplayback?itag=251&expire=9999999999",
            "http_headers": {"User-Agent": "UA"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    url = "https://www.youtube.com/watch?v=deferred-cache"

    def play_once(guild_id: int):
        vc = FakeVoiceClient()
        guild = FakeGuild(guild_id, vc)
        state = bot.get_state(guild_id)
        track = make_track(
            title="검색 캐시 곡",
            stream_url="",
            http_headers={},
            webpage_url=url,
            deferred_to_pipe=True,
        )
        state.queue.append(track)
        asyncio.run(bot.advance(guild, state))
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()
        return vc

    with caplog.at_level(logging.INFO, logger="music-bot"):
        first_vc = play_once(130)
        first_timing = [
            r.getMessage() for r in caplog.records if "[timing]" in r.getMessage()
        ]
        assert len(first_timing) == 1
        assert (
            "mode=direct client=visionos cache=miss tries=1" in first_timing[0]
        )
        assert len(calls) == 1
        first_played = first_vc.played[0]["source"].original
        assert isinstance(first_played, bot_module.DirectStreamAudioSource)

        caplog.clear()
        second_vc = play_once(131)
        second_timing = [
            r.getMessage() for r in caplog.records if "[timing]" in r.getMessage()
        ]
        assert len(second_timing) == 1
        # 같은 곡 재재생은 캐시 히트로 resolve 0.00s, yt-dlp 추출 0회
        assert "resolve=0.00s" in second_timing[0]
        assert (
            "mode=direct client=visionos cache=hit tries=0" in second_timing[0]
        )
        assert len(calls) == 1
        second_played = second_vc.played[0]["source"].original
        assert isinstance(second_played, bot_module.DirectStreamAudioSource)
        assert second_played.stream_url == first_played.stream_url


def test_advance_cached_direct_stream_zero_frame_failure_invalidates_and_reextracts_once(
    monkeypatch, fake_ytdlp_pipe_process, caplog
):
    calls = []
    urls = [
        "https://rr1.googlevideo.com/videoplayback?itag=251&expire=9999999999&v=1",
        "https://rr1.googlevideo.com/videoplayback?itag=251&expire=9999999999&v=2",
    ]

    def behavior(params, call_no, target, download):
        return {
            "title": "캐시 무효화 곡",
            "webpage_url": target,
            "url": urls[min(call_no - 1, len(urls) - 1)],
            "http_headers": {"User-Agent": "UA"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    url = "https://www.youtube.com/watch?v=cache-fail"

    # 1차 재생: 캐시에 URL(v=1)을 채운다
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    vc1 = FakeVoiceClient()
    state1 = bot.get_state(140)
    state1.queue.append(
        make_track(
            title="캐시 무효화 곡",
            stream_url="",
            http_headers={},
            webpage_url=url,
            deferred_to_pipe=True,
        )
    )
    asyncio.run(bot.advance(FakeGuild(140, vc1), state1))
    bot.cancel_pending_player_update(state1)
    for task in list(bot._background_tasks):
        task.cancel()
    assert len(calls) == 1
    assert vc1.played[0]["source"].original.stream_url == urls[0]

    # 2차 재생: 캐시된 URL(v=1) 직통 소스만 0프레임 실패 → 캐시 폐기 후 새로 추출(v=2)해 성공
    audio_sources = []

    class FailFirstThenOkFFmpeg(FakeFFmpegPCMAudio):
        def __init__(self, source, **kwargs):
            frames = [] if len(audio_sources) == 0 else None
            super().__init__(source, frames=frames, **kwargs)
            audio_sources.append(self)

    monkeypatch.setattr(
        bot_module.discord, "FFmpegPCMAudio", FailFirstThenOkFFmpeg
    )
    vc2 = FakeVoiceClient()
    state2 = bot.get_state(141)
    track2 = make_track(
        title="캐시 무효화 곡",
        stream_url="",
        http_headers={},
        webpage_url=url,
        deferred_to_pipe=True,
    )
    state2.queue.append(track2)

    with caplog.at_level(logging.INFO, logger="music-bot"):
        asyncio.run(bot.advance(FakeGuild(141, vc2), state2))
    bot.cancel_pending_player_update(state2)
    for task in list(bot._background_tasks):
        task.cancel()

    # 캐시 히트(v=1) 시도 1회 + 새 추출 1회 = yt-dlp 추출은 총 2회
    assert len(calls) == 2
    assert len(audio_sources) == 2
    assert audio_sources[0].source == urls[0]
    assert audio_sources[0].frames == deque()
    assert audio_sources[1].source == urls[1]
    assert fake_ytdlp_pipe_process == []
    assert track2.direct_attempted is False
    assert track2.cache_refresh_attempted is True
    assert track2.stream_from_cache is False
    assert track2.stream_url == urls[1]
    played = vc2.played[0]["source"].original
    assert isinstance(played, bot_module.DirectStreamAudioSource)
    assert played.stream_url == urls[1]
    assert any(
        "캐시된 직통 스트림 URL 시작 실패(선버퍼 0프레임)" in r.getMessage()
        for r in caplog.records
    )
    timing = [r.getMessage() for r in caplog.records if "[timing]" in r.getMessage()]
    assert len(timing) == 1
    assert "mode=direct client=visionos cache=miss tries=1" in timing[0]
    cached = bot_module.get_cached_direct_stream_result(url)
    assert cached is not None and cached.url == urls[1]


def test_advance_direct_stream_plays_without_pipe_subprocess_and_logs_timing(
    monkeypatch, fake_ytdlp_pipe_process, caplog
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(120, vc)
    state = bot.get_state(120)
    track = make_track(
        title="직통 곡",
        http_headers={"User-Agent": "UA", "Referer": "https://www.youtube.com/"},
    )
    state.queue.append(track)

    with caplog.at_level(logging.INFO, logger="music-bot"):
        asyncio.run(
            bot.advance(
                guild,
                state,
                search_seconds=1.25,
                play_started_at=time.monotonic(),
            )
        )
    bot.cancel_pending_player_update(state)
    for task in list(bot._background_tasks):
        task.cancel()

    assert fake_ytdlp_pipe_process == []
    played = vc.played[0]["source"]
    assert isinstance(played, discord.PCMVolumeTransformer)
    original = played.original
    assert isinstance(original, bot_module.DirectStreamAudioSource)
    assert original.stream_url == track.stream_url
    assert original.audio.pipe is False
    assert original.audio.before_options == bot_module.build_direct_ffmpeg_before_options(
        track.http_headers
    )
    assert original.audio.options == bot_module.FFMPEG_OPTIONS
    assert original._background_enabled is True
    assert original.audio.read_calls >= bot_module.PIPE_PREBUFFER_FRAMES == 15
    assert played.volume == pytest.approx(1.0)
    # 기본 클라이언트(None)가 성공했으므로 기억은 비어 있는 기본 상태다
    assert bot_module.get_last_working_player_client() is None

    timing = [r.getMessage() for r in caplog.records if "[timing]" in r.getMessage()]
    assert len(timing) == 1
    assert timing[0].startswith('[timing] track="직통 곡" ')
    assert "search=1.25s" in timing[0]
    assert "resolve=0.00s" in timing[0]
    assert "mode=direct client=default" in timing[0]


def test_advance_falls_back_to_pipe_when_direct_stream_prebuffer_has_zero_frames(
    monkeypatch, fake_ytdlp_pipe_process, caplog
):
    audio_sources = []

    class DirectFailsThenPipeOkFFmpeg(FakeFFmpegPCMAudio):
        def __init__(self, source, **kwargs):
            # 첫 번째(직통 스트림)만 즉시 EOF 0프레임, 파이프 ffmpeg 는 정상
            frames = [] if len(audio_sources) == 0 else None
            super().__init__(source, frames=frames, **kwargs)
            audio_sources.append(self)

    monkeypatch.setattr(
        bot_module.discord, "FFmpegPCMAudio", DirectFailsThenPipeOkFFmpeg
    )
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(121, vc)
    state = bot.get_state(121)
    track = make_track(title="직통 실패 곡", pipe_player_client=None)
    state.queue.append(track)

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.advance(guild, state))
    bot.cancel_pending_player_update(state)
    for task in list(bot._background_tasks):
        task.cancel()

    assert len(audio_sources) == 2
    assert audio_sources[0].source == track.stream_url  # 직통 스트림 시도
    assert audio_sources[0].pipe is False
    assert audio_sources[0].cleanup_calls == 1
    assert len(fake_ytdlp_pipe_process) == 1
    proc = fake_ytdlp_pipe_process[0]
    assert proc.command[-1] == track.webpage_url
    assert track.direct_attempted is True
    played = vc.played[0]["source"]
    assert isinstance(played.original, bot_module.PipedYTDLSource)
    assert played.original.audio is audio_sources[1]
    assert played.original.audio.pipe is True
    assert any(
        "직통 스트림 시작 실패(선버퍼 0프레임)" in r.getMessage() for r in caplog.records
    )


def test_advance_falls_back_to_pipe_when_in_process_direct_extraction_returns_none(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    monkeypatch.setattr(bot, "_extract_direct_stream_sync", lambda url: None)
    vc = FakeVoiceClient()
    guild = FakeGuild(122, vc)
    state = bot.get_state(122)
    track = make_track(
        title="검색 곡", stream_url="", http_headers={}, deferred_to_pipe=True
    )
    state.queue.append(track)

    asyncio.run(bot.advance(guild, state))
    bot.cancel_pending_player_update(state)
    for task in list(bot._background_tasks):
        task.cancel()

    assert len(fake_ytdlp_pipe_process) == 1
    played = vc.played[0]["source"]
    assert isinstance(played.original, bot_module.PipedYTDLSource)
    assert played.original.webpage_url == track.webpage_url


def test_advance_pipe_uses_remembered_player_client_first_and_logs_it(
    monkeypatch, fake_ytdlp_pipe_process, caplog
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot_module.remember_working_player_client("web_embedded")
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(123, vc)
    state = bot.get_state(123)
    track = make_pipe_track(title="기억 클라이언트 곡", pipe_player_client=None)
    state.queue.append(track)

    with caplog.at_level(logging.INFO, logger="music-bot"):
        asyncio.run(bot.advance(guild, state))
    bot.cancel_pending_player_update(state)
    for task in list(bot._background_tasks):
        task.cancel()

    proc = fake_ytdlp_pipe_process[0]
    assert (
        proc.command[proc.command.index("--extractor-args") + 1]
        == "youtube:player_client=web_embedded"
    )
    source = vc.played[0]["source"].original
    assert source.player_client == "web_embedded"
    assert bot_module.get_last_working_player_client() == "web_embedded"
    timing = [r.getMessage() for r in caplog.records if "[timing]" in r.getMessage()]
    assert len(timing) == 1
    assert "mode=pipe client=web_embedded" in timing[0]


def test_advance_retries_direct_stream_failure_through_pipe_before_download(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(124, vc)
    state = bot.get_state(124)
    state.text_channel = FakeChannel()
    track = make_track(title="직통 중단 곡", duration=213.0)
    state.queue.append(track)
    download_calls = []
    monkeypatch.setattr(
        bot, "_download_track_sync", lambda t: download_calls.append(t) or None
    )

    async def scenario():
        await bot.advance(guild, state)
        assert isinstance(
            vc.played[0]["source"].original, bot_module.DirectStreamAudioSource
        )
        # 직통 스트림이 시작 직후 비정상 종료(error=None)된 상황
        state.current_started_at = time.monotonic()
        vc.playing = False
        await bot.advance(guild, state, finished_token=state.token, error=None)
        await asyncio.sleep(0.01)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

    asyncio.run(scenario())

    assert download_calls == []
    assert len(fake_ytdlp_pipe_process) == 1
    assert len(vc.played) == 2
    second = vc.played[1]["source"].original
    assert isinstance(second, bot_module.PipedYTDLSource)
    assert second.webpage_url == track.webpage_url
    assert track.direct_attempted is True
    assert state.current is track


def test_download_fallback_remembers_working_player_client(monkeypatch):
    calls = []

    def behavior(params, call_no, target, download):
        if call_no == 1:
            raise bot_module.yt_dlp.utils.DownloadError(
                "ERROR: [youtube] dQw4w9WgXcQ: This video is DRM protected"
            )
        path = params["outtmpl"].replace("%(ext)s", "webm")
        Path(path).write_bytes(b"audio")
        return {"requested_downloads": [{"filepath": path}]}

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    path = bot._download_track_sync(make_track())

    assert path is not None
    assert len(calls) == 2
    assert bot_module.get_last_working_player_client() == "android"
    bot_module.remove_local_file(path)


# ---------------------------------------------------------------------------
# 17) 직통 스트림 403(선버퍼 0프레임) 시 실패 클라이언트 건너뛰고 재시도
# ---------------------------------------------------------------------------
def test_direct_stream_retry_helpers_skip_failed_and_slow_clients(monkeypatch):
    monkeypatch.setattr(bot_module, "COOKIES_FILE", "")
    # tv_samsung(느린 JS 챌린지)과 None(기본 자동 선택)은 재시도에서 뺀다
    assert bot_module.DIRECT_STREAM_START_FAILURE_MAX_RETRIES == 2
    assert bot_module.direct_stream_retry_skip_clients() == ("tv_samsung", None)
    assert bot_module.direct_stream_retry_clients() == (
        "visionos",
        "ios_producer",
        "android",
        "web_embedded",
        "web_safari",
    )
    # 실패한 클라이언트(예: visionos)는 재시도 순서에서 빠진다
    assert bot_module.direct_stream_retry_clients(["visionos"]) == (
        "ios_producer",
        "android",
        "web_embedded",
        "web_safari",
    )
    assert bot_module.direct_stream_retry_skip_clients(["visionos"]) == (
        "tv_samsung",
        None,
        "visionos",
    )
    assert bot_module.direct_stream_retry_clients(
        ["visionos", "ios_producer"]
    ) == ("android", "web_embedded", "web_safari")

    # 쿠키 모드에서는 쿠키를 지원하지 않는 클라이언트가 순서에 아예 없다
    monkeypatch.setattr(bot_module, "COOKIES_FILE", "/sdcard/Download/cookies.txt")
    assert bot_module.direct_stream_retry_clients() == (
        "android",
        "web_embedded",
        "web_safari",
    )


def test_forget_working_player_client_only_clears_matching_failed_client():
    bot_module.remember_working_player_client("visionos")
    # 다른 클라이언트 실패로는 기억 중인 visionos 를 지우지 않는다
    assert bot_module.forget_working_player_client("android") is False
    assert bot_module.get_last_working_player_client() == "visionos"
    assert bot_module.forget_working_player_client("visionos") is True
    assert bot_module.get_last_working_player_client() is None
    assert bot_module.forget_working_player_client("visionos") is False


def test_extract_direct_stream_sync_exclude_clients_skips_cached_failed_client(
    monkeypatch,
):
    calls = []

    def behavior(params, call_no, target, download):
        client = params["extractor_args"]["youtube"]["player_client"][0]
        return {
            "title": "재추출 곡",
            "webpage_url": target,
            "url": f"https://rr1.googlevideo.com/videoplayback?itag=251&c={client.upper()}&expire=9999999999",
            "http_headers": {"User-Agent": "UA"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    url = "https://www.youtube.com/watch?v=exclude1"

    first = bot._extract_direct_stream_sync(url)
    assert first is not None
    assert first.player_client == "visionos"
    assert len(calls) == 1
    assert bot_module.get_last_working_player_client() == "visionos"

    # visionos 를 제외하고 다시 뽑으면 캐시된 visionos URL 을 버리고 ios_producer 로 뽑는다
    second = bot._extract_direct_stream_sync(
        url, exclude_clients=bot_module.direct_stream_retry_skip_clients(["visionos"])
    )
    assert second is not None
    assert second.from_cache is False
    assert second.player_client == "ios_producer"
    assert second.attempts == 1
    assert "c=IOS_PRODUCER" in second.url
    assert len(calls) == 2
    assert calls[1]["extractor_args"] == {
        "youtube": {"player_client": ["ios_producer"]}
    }
    assert bot_module.get_last_working_player_client() == "ios_producer"
    cached = bot_module.get_cached_direct_stream_result(url)
    assert cached is not None
    assert cached.player_client == "ios_producer"
    assert "c=IOS_PRODUCER" in cached.url


def test_extract_direct_stream_sync_clears_remembered_client_when_every_client_fails(
    monkeypatch,
):
    calls = []

    def behavior(params, call_no, target, download):
        raise bot_module.yt_dlp.utils.DownloadError(
            "ERROR: [youtube] abc: Requested format is not available. "
            "Use --list-formats for a list of available formats"
        )

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot_module.remember_working_player_client("visionos")
    bot = bot_module.MusicBot()

    assert (
        bot._extract_direct_stream_sync("https://www.youtube.com/watch?v=allfail")
        is None
    )
    # 실패한 visionos 가 기억에 남지 않는다
    assert bot_module.get_last_working_player_client() is None
    clients = [
        (call.get("extractor_args") or {})
        .get("youtube", {})
        .get("player_client", [None])[0]
        for call in calls
    ]
    assert clients == [
        "visionos",
        "ios_producer",
        "tv_samsung",
        "android",
        "web_embedded",
        "web_safari",
        None,
    ]


def test_advance_direct_stream_zero_frame_retries_next_client_skipping_failed_visionos(
    monkeypatch, fake_ytdlp_pipe_process, caplog
):
    audio_sources = []

    class Visionos403ThenOkFFmpeg(FakeFFmpegPCMAudio):
        def __init__(self, source, **kwargs):
            # 첫 직통 소스(visionos, 403)만 즉시 EOF 0프레임, 재시도(ios_producer)는 정상
            frames = [] if len(audio_sources) == 0 else None
            super().__init__(source, frames=frames, **kwargs)
            audio_sources.append(self)

    monkeypatch.setattr(
        bot_module.discord, "FFmpegPCMAudio", Visionos403ThenOkFFmpeg
    )
    calls = []

    def behavior(params, call_no, target, download):
        client = params["extractor_args"]["youtube"]["player_client"][0]
        return {
            "title": "403 곡",
            "webpage_url": target,
            "url": f"https://rr4---sn-n3cgv5qc5oq-bh2sr.googlevideo.com/videoplayback?itag=251&c={client.upper()}&expire=9999999999",
            "http_headers": {"User-Agent": f"{client.upper()}-UA"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(150, vc)
    state = bot.get_state(150)
    url = "https://www.youtube.com/watch?v=visionos-403"
    track = make_track(
        title="403 곡",
        stream_url="",
        http_headers={},
        webpage_url=url,
        deferred_to_pipe=True,
    )
    state.queue.append(track)

    with caplog.at_level(logging.INFO, logger="music-bot"):
        asyncio.run(bot.advance(guild, state))
    bot.cancel_pending_player_update(state)
    for task in list(bot._background_tasks):
        task.cancel()

    # visionos 추출 → 직통 시작 실패(0프레임) → 파이프가 아니라 ios_producer 로 바로 재시도
    assert [
        call["extractor_args"]["youtube"]["player_client"] for call in calls
    ] == [["visionos"], ["ios_producer"]]
    assert len(audio_sources) == 2
    assert audio_sources[0].pipe is False
    assert audio_sources[0].frames == deque()
    assert audio_sources[1].pipe is False
    assert "c=IOS_PRODUCER" in audio_sources[1].source
    assert fake_ytdlp_pipe_process == []
    played = vc.played[0]["source"].original
    assert isinstance(played, bot_module.DirectStreamAudioSource)
    assert played.player_client == "ios_producer"
    assert "c=IOS_PRODUCER" in played.stream_url
    assert track.direct_attempted is False
    assert track.direct_retry_count == 1
    # 실패한 visionos 는 기억에서 지워지고 성공한 ios_producer 가 남는다
    assert bot_module.get_last_working_player_client() == "ios_producer"
    # 실패한 visionos URL 은 캐시에 남지 않고 새 URL 이 캐시된다
    cached = bot_module.get_cached_direct_stream_result(url)
    assert cached is not None
    assert cached.player_client == "ios_producer"
    assert "c=IOS_PRODUCER" in cached.url

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "직통 스트림 시작 실패(선버퍼 0프레임, client=visionos)" in m
        and "ios_producer 클라이언트로 재시도(1/2)" in m
        for m in messages
    )
    assert not any("yt-dlp 파이프로 폴백" in m for m in messages)
    timing = [m for m in messages if "[timing]" in m]
    assert len(timing) == 1
    assert "mode=direct client=ios_producer cache=miss tries=1" in timing[0]


def test_advance_direct_stream_retries_at_most_twice_then_falls_back_to_pipe(
    monkeypatch, fake_ytdlp_pipe_process, caplog
):
    audio_sources = []

    class DirectAlways403PipeOkFFmpeg(FakeFFmpegPCMAudio):
        def __init__(self, source, **kwargs):
            # 파이프 소스(pipe=True)만 정상, 직통 소스는 모두 즉시 EOF 0프레임(403)
            pipe = kwargs.get("pipe", False)
            frames = None if pipe else []
            super().__init__(source, frames=frames, **kwargs)
            audio_sources.append(self)

    monkeypatch.setattr(
        bot_module.discord, "FFmpegPCMAudio", DirectAlways403PipeOkFFmpeg
    )
    calls = []

    def behavior(params, call_no, target, download):
        client = params["extractor_args"]["youtube"]["player_client"][0]
        return {
            "title": "403 반복 곡",
            "webpage_url": target,
            "url": f"https://rr4---sn-n3cgv5qc5oq-bh2sr.googlevideo.com/videoplayback?itag=251&c={client.upper()}&expire=9999999999",
            "http_headers": {"User-Agent": "UA"},
        }

    monkeypatch.setattr(
        bot_module.yt_dlp, "YoutubeDL", _make_fake_youtube_dl(calls, behavior)
    )
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(151, vc)
    state = bot.get_state(151)
    url = "https://www.youtube.com/watch?v=visionos-all-403"
    track = make_track(
        title="403 반복 곡",
        stream_url="",
        http_headers={},
        webpage_url=url,
        deferred_to_pipe=True,
    )
    state.queue.append(track)

    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.advance(guild, state))
    bot.cancel_pending_player_update(state)
    for task in list(bot._background_tasks):
        task.cancel()

    # visionos → ios_producer → android 까지만 시도하고(tv_samsung·None 건너뜀)
    # 2회 재시도가 모두 실패하자 파이프로 폴백한다
    assert [
        call["extractor_args"]["youtube"]["player_client"] for call in calls
    ] == [["visionos"], ["ios_producer"], ["android"]]
    assert len(audio_sources) == 4
    assert [src.pipe for src in audio_sources] == [False, False, False, True]
    assert len(fake_ytdlp_pipe_process) == 1
    played = vc.played[0]["source"].original
    assert isinstance(played, bot_module.PipedYTDLSource)
    assert track.direct_attempted is True
    assert track.direct_retry_count == 2
    assert track.direct_failed_clients == ["visionos", "ios_producer", "android"]
    # 마지막 실패 클라이언트 android 도 기억에 남지 않는다
    assert bot_module.get_last_working_player_client() is None
    # 403 난 URL 은 캐시에 남지 않는다
    assert bot_module.get_cached_direct_stream_result(url) is None

    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "client=visionos)" in m and "ios_producer 클라이언트로 재시도(1/2)" in m
        for m in messages
    )
    assert any(
        "client=ios_producer)" in m and "android 클라이언트로 재시도(2/2)" in m
        for m in messages
    )
    assert any("yt-dlp 파이프로 폴백" in m for m in messages)


# ---------------------------------------------------------------------------
# Bot UI 13.2 — 72시간 가동 이력 (.uptime_history.json) · 가동률 계산
# ---------------------------------------------------------------------------
def _kst_epoch(y, m, d, hh=0, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=timezone(timedelta(hours=9))).timestamp()


def test_uptime_history_online_ticks_roundtrip_and_72_bars(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)
    base = _kst_epoch(2026, 12, 26, 20, 10)
    bot.record_startup_status(now=base)
    bot.write_alive_heartbeat(now=base + 30)
    bot.write_alive_heartbeat(now=base + 60)

    history = bot_module.read_uptime_history(bot.uptime_history_path)
    hour = bot_module.uptime_hour_key(base)
    assert history["first_hour"] == hour
    assert history["hours"][hour]["online"] == 3
    assert history["hours"][hour]["restarts"] == 0

    bars = bot_module.build_uptime_history_72h(history, base + 600)
    assert len(bars) == 72
    assert all(set(bar) == {"hour_label", "state", "label"} for bar in bars)
    assert [b["state"] for b in bars] == ["unknown"] * 71 + ["online"]
    assert bars[-1]["hour_label"] == "12/26 20시"
    assert bars[-1]["label"] == "정상 가동"
    assert bars[0]["label"] == "기록 이전"
    # 기록 전(unknown) 시간대는 가동률에서 제외된다
    assert bot_module.compute_uptime_72h_percent(bars) == 100.0
    snapshot = bot.uptime_history_snapshot(base + 600)
    assert len(snapshot["bars"]) == 72
    assert snapshot["percent"] == 100.0


def test_uptime_history_restart_partial_gap_offline_and_percent(tmp_path):
    bot = _status_bot_with_tmp_file(tmp_path)
    start = _kst_epoch(2026, 12, 26, 20, 10)
    bot.record_startup_status(now=start)
    # 정상 재시작 이벤트(?업데이트·?재시작·웹 재시작) → 그 시간대는 partial
    assert bot.mark_uptime_restart_event(now=start + 60) is True
    bot.mark_clean_shutdown(now=start + 65)
    hour0 = bot_module.uptime_hour_key(start)

    # 3시간 꺼져 있다가 다시 부팅: 21시·22시는 offline, 23시는 online
    bot2 = _status_bot_with_tmp_file(tmp_path, name="리마인2")
    boot = _kst_epoch(2026, 12, 26, 23, 5)
    bot2.record_startup_status(now=boot)
    history = bot_module.read_uptime_history(bot2.uptime_history_path)
    states = {
        hour: bot_module.classify_uptime_hour(
            history["hours"].get(hour), hour, history["first_hour"]
        )
        for hour in range(hour0, hour0 + 4)
    }
    assert states[hour0] == "partial"
    assert states[hour0 + 1] == "offline"
    assert states[hour0 + 2] == "offline"
    assert states[hour0 + 3] == "online"

    bars = bot_module.build_uptime_history_72h(history, boot + 30)
    assert bars[-4]["state"] == "partial"
    assert bars[-4]["label"] == "재시작 / 점검 (일부 가동)"
    assert bars[-3]["state"] == "offline"
    assert bars[-3]["label"] == "오프라인 (꺼짐)"
    assert bars[-2]["state"] == "offline"
    assert bars[-1]["state"] == "online"
    assert bars[-5]["state"] == "unknown"
    # online 1.0 · partial 0.5 · offline 0.0, unknown 제외: (0.5 + 0 + 0 + 1) / 4 = 37.5%
    assert bot_module.compute_uptime_72h_percent(bars) == 37.5


def test_restart_after_update_marks_uptime_restart_event(monkeypatch, tmp_path):
    bot = _make_owner_update_bot(monkeypatch, tmp_path)
    calls = []
    monkeypatch.setattr(
        bot, "mark_uptime_restart_event", lambda *a, **k: calls.append("restart_event")
    )

    async def fake_close():
        calls.append("close")

    monkeypatch.setattr(bot, "close", fake_close)
    monkeypatch.setattr(bot_module, "restart_process", lambda: calls.append("execv"))
    asyncio.run(bot.restart_after_update())
    assert calls == ["restart_event", "close", "execv"]


def test_uptime_history_prune_retention_and_atomic_write(tmp_path):
    now = _kst_epoch(2026, 12, 27, 12, 0)
    now_hour = bot_module.uptime_hour_key(now)
    history = {"first_hour": now_hour - 120, "hours": {}}
    for offset in (120, 96, 95, 72, 1, 0):
        hour = now_hour - offset
        if offset % 2 == 0:
            history["hours"][hour] = {
                "online": 1, "restarts": 0, "shutdowns": 0, "offline": 0,
            }
        else:
            history["hours"][hour] = {
                "online": 0, "restarts": 0, "shutdowns": 0, "offline": 1,
            }
    removed = bot_module.prune_uptime_history(history, now)
    assert removed == 2  # 96시간 보존: now_hour-95 부터 남는다
    assert sorted(history["hours"]) == [
        now_hour - 95, now_hour - 72, now_hour - 1, now_hour,
    ]

    path = tmp_path / ".uptime_history.json"
    assert bot_module.write_uptime_history(history, str(path)) is True
    assert not (tmp_path / ".uptime_history.json.tmp").exists()
    loaded = bot_module.read_uptime_history(str(path))
    assert sorted(loaded["hours"]) == sorted(history["hours"])

    # 존재하지 않거나 깨진 파일은 빈 기록으로 안전하게 처리
    assert bot_module.read_uptime_history(str(tmp_path / "missing.json"))["hours"] == {}
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert bot_module.read_uptime_history(str(broken))["hours"] == {}


def test_compute_uptime_72h_percent_weights_and_unknown():
    assert bot_module.compute_uptime_72h_percent([]) is None
    assert bot_module.compute_uptime_72h_percent([{"state": "unknown"}] * 72) is None
    bars = (
        [{"state": "online"}] * 2
        + [{"state": "partial"}]
        + [{"state": "offline"}]
        + [{"state": "unknown"}] * 68
    )
    assert bot_module.compute_uptime_72h_percent(bars) == 62.5
    assert bot_module.compute_uptime_72h_percent([{"state": "online"}] * 3) == 100.0


# ---------------------------------------------------------------------------
# Bot UI 13.2 — 검색 초고속화 (TTL 캐시 · youtubei 직통) · 스트림 미리 풀기 · 선버퍼 0.3초
# ---------------------------------------------------------------------------
def _sample_youtubei_payload():
    def vr(video_id, title, length=None, owner="채널", live=False, upcoming=False, thumb=None):
        item = {
            "videoId": video_id,
            "title": {"runs": [{"text": title}]},
            "ownerText": {"runs": [{"text": owner}]},
            "thumbnail": {
                "thumbnails": [
                    {"url": "https://i.ytimg.com/vi/%s/small.jpg" % video_id},
                    {"url": thumb or ("https://i.ytimg.com/vi/%s/hq.jpg" % video_id)},
                ]
            },
        }
        if length is not None:
            item["lengthText"] = {"simpleText": length}
        if live:
            item["badges"] = [
                {"metadataBadgeRenderer": {"style": "BADGE_STYLE_TYPE_LIVE_NOW", "label": "LIVE"}}
            ]
        if upcoming:
            item["upcomingEventData"] = {"startTime": "1790000000"}
        return item

    return {
        "contents": {
            "twoColumnSearchResultsRenderer": {
                "primaryContents": {
                    "sectionListRenderer": {
                        "contents": [
                            {
                                "itemSectionRenderer": {
                                    "contents": [
                                        {"videoRenderer": vr("vid1", "첫 곡", "4:41", "웅키")},
                                        {"videoRenderer": vr("live1", "라이브 방송", None, "라이브채널", live=True)},
                                        {"videoRenderer": vr("up1", "예정 라이브", None, upcoming=True)},
                                        {"videoRenderer": vr("short1", "쇼츠")},
                                        {"playlistRenderer": {"playlistId": "PL1", "title": {"simpleText": "재생목록"}}},
                                    ]
                                }
                            },
                            {
                                "itemSectionRenderer": {
                                    "contents": [
                                        {"videoRenderer": vr("vid2", "둘째 곡", "1:02:03", "다른 채널")},
                                    ]
                                }
                            },
                        ]
                    }
                }
            }
        }
    }


def test_parse_youtubei_search_response_extracts_video_dicts_and_skips_invalid():
    payload = _sample_youtubei_payload()
    results = bot_module.parse_youtubei_search_response(payload, 5)
    # 예정 라이브(upcoming)·길이 없는 쇼츠·재생목록은 건너뛴다
    assert [r["id"] for r in results] == ["vid1", "live1", "vid2"]
    assert results[0] == {
        "id": "vid1",
        "title": "첫 곡",
        "uploader": "웅키",
        "duration": 281,
        "thumbnail": "https://i.ytimg.com/vi/vid1/hq.jpg",
        "webpage_url": "https://www.youtube.com/watch?v=vid1",
        "is_live": False,
    }
    assert results[1]["is_live"] is True and results[1]["duration"] is None
    assert results[2]["duration"] == 3723
    # limit 만큼만 돌려준다
    assert [r["id"] for r in bot_module.parse_youtubei_search_response(payload, 2)] == ["vid1", "live1"]
    # dict 가 아닌 응답은 빈 목록
    assert bot_module.parse_youtubei_search_response(None, 5) == []


def test_search_youtube_direct_posts_youtubei_request_and_parses(monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(_sample_youtubei_payload()).encode("utf-8")

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["timeout"] = timeout
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["method"] = request.get_method()
        return FakeResponse()

    monkeypatch.setattr(bot_module.urllib.request, "urlopen", fake_urlopen)
    results = bot_module.search_youtube_direct("아이유", 5)
    assert [r["id"] for r in results] == ["vid1", "live1", "vid2"]
    assert "youtubei/v1/search" in captured["url"]
    assert captured["method"] == "POST"
    assert captured["timeout"] == bot_module.SEARCH_DIRECT_TIMEOUT_SECONDS == 2.5
    assert captured["body"]["query"] == "아이유"
    assert captured["body"]["context"]["client"]["clientName"] == "WEB"


def test_search_ttl_cache_hit_normalizes_and_returns_copies(monkeypatch):
    bot_module.clear_search_cache()
    calls = []

    def fake_direct(query, limit=bot_module.MAX_SEARCH_RESULTS, **kwargs):
        calls.append((query, limit))
        return [
            {
                "id": "abc123",
                "title": "캐시 곡",
                "uploader": "채널",
                "duration": 120,
                "thumbnail": None,
                "webpage_url": "https://www.youtube.com/watch?v=abc123",
                "is_live": False,
            }
        ]

    def fail_fallback(*args, **kwargs):
        raise AssertionError("캐시·직통 검색이 성공하면 yt-dlp 폴백을 부르지 않아야 해요")

    monkeypatch.setattr(bot_module, "search_youtube_direct", fake_direct)
    monkeypatch.setattr(bot_module, "_search_results_from_ytdlp_flat", fail_fallback)

    first = bot_module.extract_search_results_sync("  아이유   GOOD DAY ", 5)
    second = bot_module.extract_search_results_sync("아이유 good day", 5)
    # 공백 정리·소문자로 같은 검색어 → 두 번째는 캐시 hit (직통 검색 1번만)
    assert calls == [("아이유   GOOD DAY", 5)]
    assert first == second and first[0]["id"] == "abc123"

    # 돌려준 리스트·dict 를 고쳐도 캐시가 오염되지 않는다
    second[0]["title"] = "오염"
    second.clear()
    third = bot_module.extract_search_results_sync("아이유 good day", 5)
    assert third[0]["title"] == "캐시 곡"

    # limit 이 다르면 다른 키 → 다시 검색
    bot_module.extract_search_results_sync("아이유 good day", 3)
    assert len(calls) == 2

    # TTL(600초) 안에는 hit, 지나면 만료 → None
    bot_module.clear_search_cache()
    assert bot_module.SEARCH_CACHE_TTL_SECONDS == 600
    assert bot_module.SEARCH_CACHE_MAX_ENTRIES == 128
    bot_module.cache_search_results("만료 테스트", 5, third, now=1000.0)
    assert bot_module.get_cached_search_results("만료 테스트", 5, now=1000.0 + 599) is not None
    assert bot_module.get_cached_search_results("만료 테스트", 5, now=1000.0 + 601) is None
    bot_module.clear_search_cache()


def test_search_cache_evicts_oldest_beyond_max_entries(monkeypatch):
    bot_module.clear_search_cache()
    monkeypatch.setattr(bot_module, "SEARCH_CACHE_MAX_ENTRIES", 2)

    def item(index):
        return [
            {
                "id": "v%d" % index,
                "title": "곡 %d" % index,
                "webpage_url": "https://www.youtube.com/watch?v=v%d" % index,
            }
        ]

    assert bot_module.cache_search_results("one", 5, item(1), now=100.0)
    assert bot_module.cache_search_results("two", 5, item(2), now=101.0)
    assert bot_module.cache_search_results("three", 5, item(3), now=102.0)
    # 가장 오래된 항목부터 밀려난다 (LRU 상한 유지)
    assert bot_module.get_cached_search_results("one", 5, now=103.0) is None
    assert bot_module.get_cached_search_results("two", 5, now=103.0)[0]["id"] == "v2"
    assert bot_module.get_cached_search_results("three", 5, now=103.0)[0]["id"] == "v3"
    # 빈 결과는 캐시하지 않는다
    assert bot_module.cache_search_results("empty", 5, [], now=104.0) is False
    bot_module.clear_search_cache()


def test_extract_search_results_falls_back_to_ytdlp_when_direct_errors_or_empty(monkeypatch):
    bot_module.clear_search_cache()
    fallback_calls = []

    def fake_fallback(text, count):
        fallback_calls.append((text, count))
        return [
            {
                "id": "fb1",
                "title": "폴백 곡",
                "uploader": "채널",
                "duration": 10,
                "thumbnail": None,
                "webpage_url": "https://www.youtube.com/watch?v=fb1",
                "is_live": False,
            }
        ]

    monkeypatch.setattr(bot_module, "_search_results_from_ytdlp_flat", fake_fallback)

    # 1) 직통 검색이 예외 → yt-dlp 폴백
    def failing_direct(*args, **kwargs):
        raise OSError("timeout")

    monkeypatch.setattr(bot_module, "search_youtube_direct", failing_direct)
    assert bot_module.extract_search_results_sync("실패 검색", 5)[0]["id"] == "fb1"
    assert fallback_calls == [("실패 검색", 5)]

    # 2) 직통 검색이 0건 → yt-dlp 폴백
    bot_module.clear_search_cache()
    monkeypatch.setattr(bot_module, "search_youtube_direct", lambda *a, **k: [])
    assert bot_module.extract_search_results_sync("빈 검색", 5)[0]["id"] == "fb1"
    assert fallback_calls[-1] == ("빈 검색", 5)

    # 3) 직통 검색이 성공하면 폴백은 부르지 않는다
    bot_module.clear_search_cache()
    direct_calls = []

    def ok_direct(query, limit=bot_module.MAX_SEARCH_RESULTS, **kwargs):
        direct_calls.append(query)
        return [
            {
                "id": "d1",
                "title": "직통 곡",
                "uploader": "",
                "duration": 5,
                "thumbnail": None,
                "webpage_url": "https://www.youtube.com/watch?v=d1",
                "is_live": False,
            }
        ]

    monkeypatch.setattr(bot_module, "search_youtube_direct", ok_direct)
    assert bot_module.extract_search_results_sync("성공 검색", 5)[0]["id"] == "d1"
    assert fallback_calls[-1] == ("빈 검색", 5)  # 늘지 않았다
    assert direct_calls == ["성공 검색"]
    bot_module.clear_search_cache()


def test_build_search_ytdl_options_uses_fast_fallback_settings():
    options = bot_module.build_search_ytdl_options()
    assert options["extract_flat"] == "in_playlist"
    assert options["socket_timeout"] == 5
    assert options["no_warnings"] is True
    assert options["quiet"] is True
    assert options["lazy_playlist"] is True


def _make_direct_result(url="https://rr1.googlevideo.com/videoplayback?expire=9999999999&c=WEB"):
    return bot_module.DirectStreamResult(
        url=url, http_headers={"User-Agent": "UA"}, player_client="web"
    )


def test_stream_cache_normalizes_keys_ttl_and_eviction(monkeypatch):
    bot_module.clear_resolved_stream_cache()
    assert bot_module.STREAM_CACHE_TTL_SECONDS == 180
    assert bot_module.STREAM_CACHE_MAX_ENTRIES == 32
    assert (
        bot_module.normalize_stream_cache_key("https://youtu.be/abc123")
        == "https://www.youtube.com/watch?v=abc123"
    )
    assert (
        bot_module.normalize_stream_cache_key("https://www.youtube.com/watch?v=abc123&t=12")
        == "https://www.youtube.com/watch?v=abc123"
    )
    assert (
        bot_module.normalize_stream_cache_key("https://m.youtube.com/shorts/abc123")
        == "https://www.youtube.com/watch?v=abc123"
    )

    entry = bot_module.ResolvedStreamEntry(
        result=_make_direct_result(),
        title="미리 푼 곡",
        uploader="채널",
        duration=200.0,
        thumbnail="https://i.ytimg.com/vi/abc123/hq.jpg",
        is_live=False,
    )
    assert bot_module.cache_resolved_stream_entry("https://youtu.be/abc123", entry, now=1000.0)
    hit = bot_module.get_cached_resolved_stream_entry(
        "https://www.youtube.com/watch?v=abc123&t=30", now=1000.0 + 179
    )
    assert hit is not None and hit.title == "미리 푼 곡"
    assert hit.result.from_cache is True
    # 직통 스트림 조회도 미리 푼 스트림을 먼저 본다
    direct = bot_module.get_cached_direct_stream_result(
        "https://www.youtube.com/watch?v=abc123", now=1000.0 + 10
    )
    assert direct is not None and direct.url == entry.result.url and direct.from_cache is True
    # 180초가 지나면 만료
    assert bot_module.get_cached_resolved_stream_entry("https://youtu.be/abc123", now=1181.0) is None
    # 실패한 조회(스트림 URL 없음)는 캐시하지 않는다
    bad = bot_module.ResolvedStreamEntry(result=_make_direct_result(url=""))
    assert bot_module.cache_resolved_stream_entry("https://youtu.be/bad", bad, now=1000.0) is False

    # 최대 개수를 넘으면 오래된 항목부터 내보낸다
    monkeypatch.setattr(bot_module, "STREAM_CACHE_MAX_ENTRIES", 2)
    bot_module.clear_resolved_stream_cache()
    bot_module.cache_resolved_stream_entry("https://youtu.be/one", entry, now=10.0)
    bot_module.cache_resolved_stream_entry("https://youtu.be/two", entry, now=11.0)
    bot_module.cache_resolved_stream_entry("https://youtu.be/three", entry, now=12.0)
    assert bot_module.get_cached_resolved_stream_entry("https://youtu.be/one", now=13.0) is None
    assert bot_module.get_cached_resolved_stream_entry("https://youtu.be/three", now=13.0) is not None
    # 시작 실패로 캐시를 버릴 때 미리 푼 스트림도 함께 지운다
    assert bot_module.invalidate_cached_direct_stream_result("https://www.youtube.com/watch?v=three") is True
    assert bot_module.get_cached_resolved_stream_entry("https://youtu.be/three", now=14.0) is None
    bot_module.clear_resolved_stream_cache()


def test_prefetch_track_stream_is_non_blocking_and_extract_tracks_reuses_cache(monkeypatch):
    bot_module.clear_direct_stream_cache()
    bot = bot_module.MusicBot()
    url = "https://www.youtube.com/watch?v=prefetch1"
    release = threading.Event()
    started = threading.Event()
    calls = []
    info = {
        "id": "prefetch1",
        "title": "미리 푼 노래",
        "webpage_url": url,
        "duration": 213,
        "uploader": "미리 채널",
        "thumbnail": "https://i.ytimg.com/vi/prefetch1/hq.jpg",
        "formats": [
            {
                "url": "https://rr1.googlevideo.com/videoplayback?c=WEB&itag=251",
                "acodec": "opus",
                "vcodec": "none",
                "http_headers": {"User-Agent": "UA"},
            }
        ],
    }

    def slow_extract(target, options=None, *, remember_client=False):
        calls.append(target)
        started.set()
        release.wait(timeout=5)
        return dict(info)

    monkeypatch.setattr(bot, "_extract_info_sync", slow_extract)

    async def scenario():
        task = asyncio.create_task(bot.prefetch_track_stream(url))
        await asyncio.sleep(0.05)
        # 미리 풀기가 막혀 있는 동안에도 호출 흐름은 멈추지 않는다
        assert started.is_set()
        assert not task.done()
        assert bot_module.get_cached_resolved_stream_entry(url) is None
        release.set()
        entry = await asyncio.wait_for(task, timeout=2.0)
        assert entry is not None and entry.title == "미리 푼 노래"
        assert bot_module.get_cached_resolved_stream_entry(url) is not None

        # 캐시에 있으면 extract_tracks 는 yt-dlp 를 다시 부르지 않고 바로 Track 을 만든다
        tracks = await bot.extract_tracks(url, types.SimpleNamespace(display_name="성빈"))
        assert len(tracks) == 1
        track = tracks[0]
        assert track.title == "미리 푼 노래"
        assert track.stream_url == info["formats"][0]["url"]
        assert track.duration == 213.0
        assert track.uploader == "미리 채널"
        assert track.stream_from_cache is True
        assert track.http_headers == {"User-Agent": "UA"}
        assert calls == [url]  # yt-dlp 추출은 미리 풀기 1번뿐

        # 이미 캐시에 있으면 prefetch_track_stream 은 즉시 반환하고 다시 부르지 않는다
        again = await bot.prefetch_track_stream(url)
        assert again is not None and calls == [url]
        bot_module.clear_direct_stream_cache()

    asyncio.run(scenario())


def test_search_tracks_returns_before_prefetch_finishes_and_failed_prefetch_not_cached(monkeypatch):
    bot_module.clear_direct_stream_cache()
    bot = bot_module.MusicBot()
    release = threading.Event()
    started = threading.Event()
    results = [
        {
            "id": "p%d" % i,
            "title": "곡 %d" % i,
            "uploader": "",
            "duration": 1,
            "thumbnail": None,
            "webpage_url": "https://www.youtube.com/watch?v=p%d" % i,
            "is_live": False,
        }
        for i in range(1, 4)
    ]
    monkeypatch.setattr(bot_module, "extract_search_results_sync", lambda q, l: results)

    def blocking_extract(target, options=None, *, remember_client=False):
        started.set()
        release.wait(timeout=5)
        raise RuntimeError("stalled")

    monkeypatch.setattr(bot, "_extract_info_sync", blocking_extract)

    async def scenario():
        started_at = time.monotonic()
        got = await asyncio.wait_for(bot.search_tracks("질문", 5), timeout=1.0)
        elapsed = time.monotonic() - started_at
        assert got == results
        assert elapsed < 0.5  # 미리 풀기를 기다리지 않고 검색 결과를 바로 돌려준다
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()  # 백그라운드 미리 풀기는 실제로 시작돼 있다
        assert len(bot._prefetch_tasks) == 1  # Bot UI 13.2: 상위 1곡만 미리 푼다
        release.set()
        for task in list(bot._background_tasks):
            await asyncio.wait_for(task, timeout=2.0)
        # 완료 콜백이 돌 기회를 준 뒤 정리됐는지 확인한다
        await asyncio.sleep(0)
        # 실패한 미리 풀기는 캐시하지 않는다
        assert bot_module.get_cached_resolved_stream_entry("https://www.youtube.com/watch?v=p1") is None
        assert bot._prefetch_tasks == {}
        bot_module.clear_direct_stream_cache()

    asyncio.run(scenario())


def test_prebuffered_audio_source_starts_after_15_frame_cushion_and_fills_to_75():
    assert bot_module.PIPE_PREBUFFER_FRAMES == 15
    assert bot_module.PIPE_STARTUP_CUSHION_FRAMES == 15
    assert bot_module.PIPE_PREBUFFER_FRAMES * bot_module.PIPE_PREBUFFER_FRAME_MS == 300
    assert bot_module.BACKGROUND_BUFFER_TARGET_FRAMES == 75
    frames = [("c%03d" % index).encode() for index in range(120)]
    audio = GatedAudioSource(frames)
    source = bot_module.PrebufferedAudioSource(audio)
    # 0.3초(15프레임)만 채우고 바로 재생을 시작한다 (예전 30프레임 = 0.6초에서 절반)
    assert source.prebuffer() == 15
    assert audio.read_calls == 15
    assert source.start_background_reader() is True
    # 재생 중에는 백그라운드 리더가 1.5초(75프레임) 링 버퍼를 계속 채운다
    deadline = time.monotonic() + 2.0
    while len(source._buffer) < 75 and time.monotonic() < deadline:
        time.sleep(0.002)
    assert len(source._buffer) == 75
    assert source._buffer.maxlen == 75
    drained = [source.read() for _ in range(15)]
    while True:
        chunk = source.read()
        if not chunk:
            break
        drained.append(chunk)
        time.sleep(0.001)
    assert drained == frames
    source.cleanup()


def test_handle_play_runs_ensure_voice_and_extract_tracks_concurrently(monkeypatch):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(221, vc)
    ctx = FakeContext(guild, channel=FakeChannel())
    order = []
    voice_started = asyncio.Event()
    extract_started = asyncio.Event()

    async def fake_ensure_voice(context):
        order.append("voice_start")
        voice_started.set()
        # 예전처럼 ensure_voice 가 끝난 뒤에야 추출을 시작한다면 여기서 시간 초과로 실패한다
        await asyncio.wait_for(extract_started.wait(), timeout=1.0)
        order.append("voice_end")
        return vc

    async def fake_extract_tracks(query, requester):
        order.append("extract_start")
        extract_started.set()
        await asyncio.wait_for(voice_started.wait(), timeout=1.0)
        order.append("extract_end")
        return [
            make_track(
                title="동시 추출 곡",
                stream_url="",
                webpage_url="https://www.youtube.com/watch?v=par1",
                deferred_to_pipe=True,
            )
        ]

    advance_calls = []

    async def fake_advance(g, s, **kwargs):
        advance_calls.append(kwargs)

    monkeypatch.setattr(bot, "ensure_voice", fake_ensure_voice)
    monkeypatch.setattr(bot, "extract_tracks", fake_extract_tracks)
    monkeypatch.setattr(bot, "advance", fake_advance)

    asyncio.run(bot.handle_play(ctx, "동시 곡"))
    assert order[:2] == ["voice_start", "extract_start"]
    assert set(order[2:]) == {"voice_end", "extract_end"}
    assert advance_calls
    assert bot.get_state(221).queue[-1].title == "동시 추출 곡"
    assert "재생을 시작할게요!" in ctx.sent[0][0][0]


def test_handle_play_does_not_queue_or_advance_when_ensure_voice_returns_none(monkeypatch):
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(222, vc)
    ctx = FakeContext(guild, channel=FakeChannel())
    advance_calls = []

    async def fake_ensure_voice(context):
        await asyncio.sleep(0.01)
        return None

    async def fake_extract_tracks(query, requester):
        return [make_track(title="버려질 곡")]

    async def fake_advance(g, s, **kwargs):
        advance_calls.append(kwargs)

    monkeypatch.setattr(bot, "ensure_voice", fake_ensure_voice)
    monkeypatch.setattr(bot, "extract_tracks", fake_extract_tracks)
    monkeypatch.setattr(bot, "advance", fake_advance)

    asyncio.run(bot.handle_play(ctx, "음성 없음"))
    assert advance_calls == []
    assert bot.get_state(222).queue == bot_module.deque()
    assert ctx.sent == []


def test_extract_tracks_waits_for_in_flight_prefetch_instead_of_extracting_twice(monkeypatch):
    bot_module.clear_direct_stream_cache()
    bot = bot_module.MusicBot()
    url = "https://www.youtube.com/watch?v=inflight1"
    release = threading.Event()
    started = threading.Event()
    calls = []
    info = {
        "id": "inflight1",
        "title": "진행 중 미리 풀기 곡",
        "webpage_url": url,
        "duration": 99,
        "uploader": "채널",
        "formats": [
            {
                "url": "https://rr1.googlevideo.com/videoplayback?c=WEB&itag=251",
                "acodec": "opus",
                "vcodec": "none",
            }
        ],
    }

    def slow_extract(target, options=None, *, remember_client=False):
        calls.append(target)
        started.set()
        release.wait(timeout=5)
        return dict(info)

    monkeypatch.setattr(bot, "_extract_info_sync", slow_extract)

    async def scenario():
        prefetch_task = asyncio.create_task(bot.prefetch_track_stream(url))
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.01)
        assert started.is_set()

        async def delayed_release():
            await asyncio.sleep(0.05)
            release.set()

        releaser = asyncio.create_task(delayed_release())
        # `+ 추가`가 미리 풀기가 진행 중일 때 들어와도 같은 작업의 결과를 기다려 재사용한다
        tracks = await asyncio.wait_for(
            bot.extract_tracks(url, types.SimpleNamespace(display_name="성빈")), timeout=2.0
        )
        await releaser
        await prefetch_task
        assert len(tracks) == 1
        assert tracks[0].title == "진행 중 미리 풀기 곡"
        assert tracks[0].stream_from_cache is True
        assert calls == [url]  # 한 번만 추출
        bot_module.clear_direct_stream_cache()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Bot UI 14.3 — 반복 재생(한 곡·전체) 시 직통 스트림 상태 초기화 (0.3초 즉시 반복)
# ---------------------------------------------------------------------------
def test_repeat_one_and_all_reset_direct_stream_state_for_instant_replay(
    monkeypatch, fake_ytdlp_pipe_process
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    for mode in (bot_module.RepeatMode.ONE, bot_module.RepeatMode.ALL):
        bot = bot_module.MusicBot()
        vc = FakeVoiceClient()
        guild = FakeGuild(160, vc)
        state = bot.get_state(160)
        url = "https://rr1.googlevideo.com/videoplayback?c=VISIONOS&itag=251&expire=9999999999"
        finished = make_track(title="반복 곡", stream_url=url, stream_player_client="visionos")
        # 1회차 재생에서 남을 수 있는 직통 스트림 실패 흔적을 그대로 둔 채 반복 종료를 맞는다
        finished.direct_attempted = True
        finished.direct_retry_count = 2
        finished.direct_failed_clients = ["visionos", "ios_producer"]
        finished.seek_seconds = 37.0
        state.current = finished
        state.token = 3
        state.repeat = mode

        asyncio.run(bot.advance(guild, state, finished_token=3, error=None))
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()

        # 다시 대기열에 넣을 때 직통 스트림 재시도 상태가 초기화되고 seek 도 처음부터로 돌아간다
        assert finished.direct_attempted is False
        assert finished.direct_retry_count == 0
        assert finished.direct_failed_clients == []
        assert finished.seek_seconds == 0
        # 신선한 직통 URL 은 그대로 두고(실제 403 이면 기존 재시도 로직이 갱신), 느린 파이프를 타지 않는다
        assert finished.stream_url == url
        assert state.current is finished
        assert fake_ytdlp_pipe_process == []
        played = vc.played[0]["source"]
        assert isinstance(played.original, bot_module.DirectStreamAudioSource)
        assert played.original.stream_url == url


# ---------------------------------------------------------------------------
# Bot UI 15.0 — 삼성 뮤직풍 실시간 PCM 크로스페이드
# ---------------------------------------------------------------------------
def _pcm_frame_of(value: int, samples: int = 1920) -> bytes:
    return array.array("h", [int(value)] * samples).tobytes()


def _decode_pcm_samples(frame: bytes):
    buf = array.array("h")
    buf.frombytes(frame)
    if sys.byteorder != "little":
        buf.byteswap()
    return list(buf)


class _ListAudioSource(discord.AudioSource):
    """정해 둔 PCM 프레임을 차례로 내는 테스트용 소스."""

    def __init__(self, frames) -> None:
        self.frames = deque(frames)
        self.read_calls = 0
        self.cleanup_calls = 0

    def read(self) -> bytes:
        self.read_calls += 1
        if self.frames:
            return self.frames.popleft()
        return b""

    def is_opus(self) -> bool:
        return False

    def cleanup(self) -> None:
        self.cleanup_calls += 1


def test_crossfade_pcm_frame_math_endpoints_mid_and_clamping():
    frame_a = _pcm_frame_of(12000)
    frame_b = _pcm_frame_of(4000)
    assert len(frame_a) == bot_module.PCM_FRAME_BYTES == 3840

    # t = 0.0 → 100% 현재 곡, t = 1.0 → 100% 다음 곡 (원본 바이트 그대로)
    assert bot_module.mix_crossfade_frames(frame_a, frame_b, 0.0) == frame_a
    assert bot_module.mix_crossfade_frames(frame_a, frame_b, 1.0) == frame_b
    # t = 0.5 → 50% A + 50% B  (6000 + 2000 = 8000)
    mid = bot_module.mix_crossfade_frames(frame_a, frame_b, 0.5)
    assert len(mid) == 3840
    mid_samples = _decode_pcm_samples(mid)
    assert set(mid_samples) == {8000}

    # 끝점 근처 (0.001 → ≈A, 0.999 → ≈B)
    near_start = _decode_pcm_samples(bot_module.mix_crossfade_frames(frame_a, frame_b, 0.001))
    near_end = _decode_pcm_samples(bot_module.mix_crossfade_frames(frame_a, frame_b, 0.999))
    assert abs(near_start[0] - 12000) <= 10
    assert abs(near_end[0] - 4000) <= 10

    # int16 클램핑 — 양·음수 최대값이 넘쳐도 오버플로 없이 [-32768, 32767]
    max_frame = _pcm_frame_of(32767)
    min_frame = _pcm_frame_of(-32768)
    clipped_hi = _decode_pcm_samples(bot_module.mix_crossfade_frames(max_frame, max_frame, 0.5))
    clipped_lo = _decode_pcm_samples(bot_module.mix_crossfade_frames(min_frame, min_frame, 0.5))
    assert set(clipped_hi) == {32767}
    assert set(clipped_lo) == {-32768}
    mixed_polarity = _decode_pcm_samples(bot_module.mix_crossfade_frames(max_frame, min_frame, 0.5))
    assert all(-32768 <= value <= 32767 for value in mixed_polarity)
    # 길이가 다른 프레임도 안전하게 섞는다 (빠진 쪽은 무음으로 간주)
    shorter = bot_module.mix_crossfade_frames(frame_a, b"", 0.5)
    assert len(shorter) == len(frame_a)
    assert set(_decode_pcm_samples(shorter[:10])) == {6000}
    # NaN·범위 밖 progress 도 안전하게 0/1 로 고정
    assert bot_module.mix_crossfade_frames(frame_a, frame_b, float("nan")) == frame_a
    assert bot_module.mix_crossfade_frames(frame_a, frame_b, -3.0) == frame_a
    assert bot_module.mix_crossfade_frames(frame_a, frame_b, 9.0) == frame_b


def test_crossfade_setting_clamping_persistence_and_command(tmp_path, registered_bot):
    clamp = bot_module.clamp_crossfade_seconds
    coerce = bot_module.coerce_crossfade_seconds
    assert clamp(None) == 3
    assert clamp(-5) == 0
    assert clamp(99) == 10
    assert clamp("7") == 7
    assert clamp("abc") == 3
    assert clamp(True) == 3
    assert coerce(None) is None
    assert coerce(True) is None
    assert coerce("abc") is None
    assert coerce(99) == 10
    assert coerce(-1) == 0
    assert coerce("4") == 4
    assert bot_module.format_crossfade_label(0) == "끔"
    assert bot_module.format_crossfade_label(3) == "3초"
    assert bot_module.format_crossfade_label(10) == "10초"

    path = tmp_path / ".bot_status.json"
    # 저장된 값도 없고 CROSSFADE_SECONDS 도 없으면 기본 3초
    assert bot_module.load_crossfade_seconds(str(path), environ={}) == 3
    assert bot_module.load_crossfade_seconds(str(path), environ={"CROSSFADE_SECONDS": "6"}) == 6
    assert bot_module.save_crossfade_seconds(7, str(path)) is True
    assert bot_module.load_crossfade_seconds(str(path), environ={}) == 7
    # 30초 생존 하트비트(write_status_record)가 크로스페이드 설정을 지우지 않는다
    assert bot_module.write_status_record(
        str(path), last_alive_at=1234.0, first_started_at=1000.0
    ) is True
    assert json.loads(path.read_text(encoding="utf-8"))["crossfade_seconds"] == 7
    assert bot_module.save_crossfade_seconds(0, str(path)) is True
    assert bot_module.load_crossfade_seconds(str(path), environ={}) == 0
    # 파일 값이 CROSSFADE_SECONDS 환경변수보다 우선한다
    assert bot_module.load_crossfade_seconds(str(path), environ={"CROSSFADE_SECONDS": "6"}) == 0

    bot = bot_module.MusicBot()
    bot.status_file_path = str(path)
    bot.crossfade_seconds = 3
    vc = FakeVoiceClient()
    guild = FakeGuild(140, vc)
    ctx = FakeContext(guild)
    asyncio.run(bot.handle_crossfade(ctx, None))
    assert "3초" in ctx.sent[-1][0][0]
    asyncio.run(bot.handle_crossfade(ctx, 7))
    assert bot.crossfade_seconds == 7
    assert "7초" in ctx.sent[-1][0][0]
    assert json.loads(path.read_text(encoding="utf-8"))["crossfade_seconds"] == 7
    # 0~10 범위로 보정한다 (99 → 10)
    asyncio.run(bot.handle_crossfade(ctx, 99))
    assert bot.crossfade_seconds == 10
    assert "10초" in ctx.sent[-1][0][0]
    asyncio.run(bot.handle_crossfade(ctx, 0))
    assert bot.crossfade_seconds == 0
    assert "끔" in ctx.sent[-1][0][0]
    assert json.loads(path.read_text(encoding="utf-8"))["crossfade_seconds"] == 0

    # 접두사 명령과 별칭 (?크로스페이드 · ?crossfade · ?페이드)
    for content in ("?크로스페이드 5", "?crossfade 5", "?페이드 5"):
        c = asyncio.run(registered_bot.get_context(_make_prefix_message(content)))
        assert c.valid
        assert c.command.name == "크로스페이드"
        assert isinstance(c.command, discord.ext.commands.HybridCommand)
    assert registered_bot.tree.get_command("크로스페이드") is not None


def test_crossfade_audio_source_mixes_hands_off_and_aborts():
    # 1) 페이드 프레임 수만큼 progress 0→1 로 섞고, 끝나면 다음 곡을 pass-through 한다
    out_frames = [_pcm_frame_of(10000) for _ in range(6)]
    in_frames = [_pcm_frame_of(20000 + index) for index in range(10)]
    outgoing = _ListAudioSource(out_frames)
    incoming = _ListAudioSource(in_frames)
    callbacks = []
    source = bot_module.CrossfadeAudioSource(
        outgoing,
        incoming,
        remaining_seconds=0.06,  # 3프레임 남은 시점에 붙었다
        fade_seconds=1,
        on_handoff=lambda src, handed_off, seconds: callbacks.append(
            (src, handed_off, seconds)
        ),
    )
    frame0 = source.read()
    frame1 = source.read()
    frame2 = source.read()
    assert set(_decode_pcm_samples(frame0)) == {10000}  # p=0 → 100% A
    expected1 = int(10000 * (1 - 1 / 3) + 20001 * (1 / 3))
    expected2 = int(10000 * (1 - 2 / 3) + 20002 * (2 / 3))
    assert set(_decode_pcm_samples(frame1)) == {expected1}
    assert set(_decode_pcm_samples(frame2)) == {expected2}
    # 3프레임을 다 섞으면 정확히 한 번 인계 콜백(True)이 불린다
    assert len(callbacks) == 1
    assert callbacks[0][1] is True
    assert callbacks[0][2] == pytest.approx(3 * 3840 / 192000)
    # 인계 뒤에는 다음 곡의 4번째 프레임이 그대로 이어진다 (앞 3프레임이 두 번 재생되지 않는다)
    frame3 = source.read()
    assert set(_decode_pcm_samples(frame3)) == {20003}
    assert incoming.read_calls == 4
    # 인계 뒤에는 이전 곡 소유권을 봇이 따로 정리하므로 fade 소스는 지금 재생 중인 incoming 만 정리한다
    source.cleanup()
    assert incoming.cleanup_calls == 1

    # 2) 다음 곡이 먼저 끊기면 페이드를 접고 현재 곡을 그대로 재생하며(False) 한 번만 알린다
    out2 = _ListAudioSource([_pcm_frame_of(10000) for _ in range(5)])
    in2 = _ListAudioSource([_pcm_frame_of(20000)])  # 1프레임뿐
    callbacks2 = []
    source2 = bot_module.CrossfadeAudioSource(
        out2,
        in2,
        remaining_seconds=0.10,
        fade_seconds=1,
        on_handoff=lambda src, handed_off, seconds: callbacks2.append(handed_off),
    )
    assert set(_decode_pcm_samples(source2.read())) == {10000}  # p=0
    # 두 번째 read 에서 incoming 이 EOF → 페이드 취소, 현재 곡 프레임 그대로
    assert set(_decode_pcm_samples(source2.read())) == {10000}
    assert callbacks2 == [False]
    assert set(_decode_pcm_samples(source2.read())) == {10000}
    assert callbacks2 == [False]
    source2.cleanup()
    # 취소된 다음 곡 소스는 봇이 session.incoming_raw 로 따로 정리한다
    assert out2.cleanup_calls == 1

    # 3) 현재 곡이 예상보다 먼저 끝나면 그 자리에서 다음 곡으로 인계한다
    out3 = _ListAudioSource([_pcm_frame_of(10000)])  # 1프레임만 남음
    in3 = _ListAudioSource([_pcm_frame_of(20000 + i) for i in range(4)])
    callbacks3 = []
    source3 = bot_module.CrossfadeAudioSource(
        out3,
        in3,
        remaining_seconds=0.10,
        fade_seconds=1,
        on_handoff=lambda src, handed_off, seconds: callbacks3.append(handed_off),
    )
    assert set(_decode_pcm_samples(source3.read())) == {10000}
    # 다음 read 에서 outgoing EOF → 다음 곡 프레임을 그대로 반환하고 인계
    handoff_frame = source3.read()
    assert set(_decode_pcm_samples(handoff_frame)) == {20001}
    assert callbacks3 == [True]
    assert set(_decode_pcm_samples(source3.read())) == {20002}
    source3.cleanup()


def test_crossfade_prefetch_fade_handoff_and_skip_restore(monkeypatch, tmp_path):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    async def run_to_fade(bot, state, guild, vc, first, second):
        state.queue.extend([first, second])
        await bot.advance(guild, state)
        session = state.crossfade_session
        assert session is not None
        # Bot UI 17.4: 크로스페이드 감시는 벽시계가 아니라 실제로 내보낸 PCM 프레임 시계로
        # 남은 시간을 잰다 — discord.py AudioPlayer 처럼 20ms 마다 프레임을 꺼내 주며 기다린다.
        # duration 1.2초 · 크로스페이드 1초 → 0.25초 안에 예약이 끝나고 페이드가 시작된다
        for _ in range(120):
            await asyncio.sleep(0.02)
            if vc.source is not None and not vc.source.read():
                break
            if session.fade_started:
                break
        assert session.fade_started is True
        assert isinstance(vc.source.original, bot_module.CrossfadeAudioSource)
        return session

    # ----- 1) 프리페치 → 페이드 → 인계: 다음 곡 첫 구간이 두 번 재생되지 않는다 -----
    bot = bot_module.MusicBot()
    bot.status_file_path = str(tmp_path / "bot1_status.json")
    bot.set_crossfade_seconds(1, persist=False)
    vc = FakeVoiceClient()
    guild = FakeGuild(150, vc)
    state = bot.get_state(150)
    first = make_track(
        title="현재 곡",
        stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251&id=first",
        duration=1.2,
    )
    second = make_track(
        title="다음 곡",
        stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251&id=second",
        webpage_url="https://www.youtube.com/watch?v=second",
        duration=180.0,
    )

    async def scenario_handoff():
        session = await run_to_fade(bot, state, guild, vc, first, second)
        old_token = state.token
        first_raw = session.outgoing_raw
        incoming_raw = session.incoming_raw
        # 페이드 프레임 수 × 20ms = 인계 순간 다음 곡이 이미 나간 구간(incoming_seconds)
        assert session.fade_source is not None
        fade_incoming_seconds = (
            session.fade_source._total_frames * bot_module.PCM_FRAME_SECONDS
        )
        # 페이드 시작 때 다음 곡이 대기열에서 꺼내져 세션에 묶여 있다
        assert session.popped is True
        assert state.queue == deque()
        # AudioPlayer 대신 read() 를 반복 호출해 페이드·인계를 진행한다
        for _ in range(90):
            vc.source.read()
            await asyncio.sleep(0)
            if state.current is second:
                break
        await asyncio.sleep(0.05)
        assert state.current is second
        assert state.token == old_token + 1
        assert state.current_raw_source is incoming_raw
        assert isinstance(vc.source.original, bot_module.DirectStreamAudioSource)
        assert vc.source.original is incoming_raw
        assert vc.source.original.stream_url == second.stream_url
        # NOW PLAYING 진행률이 이미 재생된 다음 곡 구간만큼 보정돼 있다
        assert time.monotonic() - state.current_started_at > 0.2
        # Bot UI 17.4: 재생 시계도 인계 순간 페이드에서 이미 나간 다음 곡 구간으로 다시 잡힌다
        # (다음 곡 위치가 0.00초에서 시작하지 않고, 벽시계와 무관하게 프레임으로만 센다)
        assert isinstance(state.playback_clock, bot_module.PlaybackClock)
        handoff_elapsed = state.playback_clock.elapsed()
        assert fade_incoming_seconds <= handoff_elapsed <= fade_incoming_seconds + 0.1, (
            fade_incoming_seconds,
            handoff_elapsed,
        )
        assert state.crossfade_session is not None  # 다음 곡용 감시가 새로 붙는다
        assert state.crossfade_session.outgoing_token == state.token
        # 이전 곡의 ffmpeg 소스는 백그라운드에서 정리된다
        for _ in range(20):
            await asyncio.sleep(0.05)
            if first_raw.audio.cleanup_calls >= 1:
                break
        assert first_raw.audio.cleanup_calls >= 1
        bot.cancel_crossfade(state, restore=False)
        bot._cleanup_source(state.current_source)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    asyncio.run(scenario_handoff())

    # ----- 2) 페이드 중 스킵: 꺼내 둔 다음 곡을 대기열 맨 앞으로 되돌리고 소스를 깨끗이 정리 -----
    bot2 = bot_module.MusicBot()
    bot2.status_file_path = str(tmp_path / "bot2_status.json")
    bot2.set_crossfade_seconds(1, persist=False)
    vc2 = FakeVoiceClient()
    guild2 = FakeGuild(151, vc2)
    state2 = bot2.get_state(151)
    first2 = make_track(
        title="스킵될 곡",
        stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251&id=skipfirst",
        duration=1.2,
    )
    second2 = make_track(
        title="복원될 다음 곡",
        stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251&id=skipsecond",
        webpage_url="https://www.youtube.com/watch?v=skipsecond",
        duration=180.0,
    )

    async def scenario_skip():
        session = await run_to_fade(bot2, state2, guild2, vc2, first2, second2)
        outgoing_raw = session.outgoing_raw
        incoming_raw = session.incoming_raw
        ctx = FakeContext(guild2, channel=None)
        await bot2.handle_skip(ctx)
        assert session.cancelled is True
        assert state2.crossfade_session is None
        assert state2.queue[0] is second2
        assert state2.skip_requested is True
        # 페이드 소스 정리가 양쪽 ffmpeg 소스를 모두 정리한다
        assert outgoing_raw.audio.cleanup_calls >= 1
        assert incoming_raw.audio.cleanup_calls >= 1
        # 스킵 뒤 advance 가 복원된 다음 곡을 새 소스로 재생한다
        await bot2.advance(guild2, state2, finished_token=state2.token)
        assert state2.current is second2
        assert len(vc2.played) == 2
        assert isinstance(vc2.played[-1]["source"].original, bot_module.DirectStreamAudioSource)
        assert vc2.played[-1]["source"].original.stream_url == second2.stream_url
        bot2.cancel_crossfade(state2, restore=False)
        bot2._cleanup_source(state2.current_source)
        bot2.cancel_pending_player_update(state2)
        for task in list(bot2._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    asyncio.run(scenario_skip())


# ---------------------------------------------------------------------------
# Bot UI 15.3/16.6 — 크로스페이드 프리페치 리드 타임 (max(crossfade + 6, 20)초) · 타이밍 로그 · 탐색 입력 seek
# ---------------------------------------------------------------------------
def test_crossfade_prefetch_lead_seconds_default_3s_is_twenty_seconds_and_scales():
    lead = bot_module.crossfade_prefetch_lead_seconds
    # 기본 3초 크로스페이스는 그대로 유지된다
    assert bot_module.CROSSFADE_DEFAULT_SECONDS == 3
    assert bot_module.clamp_crossfade_seconds(None) == 3
    # Bot UI 16.6: 10초 → 20초 상향 — max(crossfade + 6, 20): 0~10초 모두 20초
    assert bot_module.CROSSFADE_PREFETCH_LEAD_SECONDS == 20.0
    assert lead(bot_module.CROSSFADE_DEFAULT_SECONDS) == 20.0
    assert lead(0) == 20.0
    assert lead(1) == 20.0
    assert lead(3) == 20.0
    assert lead(4) == 20.0
    assert lead(5) == 20.0
    assert lead(10) == 20.0
    assert lead("loud") == 20.0
    assert lead(None) == 20.0
    assert lead(float("nan")) == 20.0
    assert lead(-5) == 20.0


def test_crossfade_prefetch_lead_time_default_3s_starts_at_twenty_seconds_and_logs_timing(
    monkeypatch, tmp_path, caplog
):
    # Bot UI 17.4: 감시는 프레임 시계(바닥 0.02초 × 읽은 프레임)로 남은 시간을 잰다 —
    # 2.5초 경과까지 125프레임이 필요하므로 가둔 소스에 프레임을 넉넉히 넣는다
    monkeypatch.setattr(
        bot_module.discord,
        "FFmpegPCMAudio",
        lambda *a, **k: FakeFFmpegPCMAudio(*a, frames=[FAKE_PCM_FRAME] * 400, **k),
    )
    caplog.set_level(logging.INFO, logger="music-bot")

    async def scenario():
        bot = bot_module.MusicBot()
        bot.status_file_path = str(tmp_path / "bot_lead_status.json")
        bot.set_crossfade_seconds(3, persist=False)  # 사용자가 만족한 기본 3초 유지
        vc = FakeVoiceClient()
        guild = FakeGuild(160, vc)
        state = bot.get_state(160)
        first = make_track(
            title="현재 곡",
            stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251&id=leadfirst",
            duration=22.5,  # 곡이 끝나기 20초 전(경과 2.5초)에 프리페치가 시작된다
        )
        second = make_track(
            title="다음 곡",
            stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251&id=leadsecond",
            webpage_url="https://www.youtube.com/watch?v=leadsecond",
            duration=180.0,
        )
        state.queue.extend([first, second])

        # 이미 있는 직통 stream_url 을 그대로 써야 한다 — 프리페치에서 스트림 재해석 0회
        resolve_calls = []
        original_resolve = bot.resolve_track_stream

        async def counting_resolve(track):
            resolve_calls.append(track.title)
            return await original_resolve(track)

        monkeypatch.setattr(bot, "resolve_track_stream", counting_resolve)
        extract_calls = []
        monkeypatch.setattr(
            bot,
            "_extract_direct_stream_sync",
            lambda *a, **k: extract_calls.append(1) or None,
        )

        await bot.advance(guild, state)
        session = state.crossfade_session
        assert session is not None

        # discord.py AudioPlayer 처럼 20ms 마다 source.read() 를 불러 프레임 시계를 진행시킨다
        async def pump_frames():
            while True:
                await asyncio.sleep(0.02)
                if vc.source is None or not vc.source.read():
                    return

        pump_task = asyncio.create_task(pump_frames())
        try:
            # 첫 폴(0.25초) 뒤 남은 시간 ≈ 22.2초 > 20초 → 아직 프리페치를 시작하지 않는다
            await asyncio.sleep(0.45)
            assert session.prefetch_started is False
            assert session.prepared_ready is False
            assert resolve_calls == [] and extract_calls == []

            # 곡 끝나기 20초 전(경과 2.5초)에 프리페치가 시작된다
            for _ in range(40):
                await asyncio.sleep(0.1)
                if session.prefetch_started:
                    break
            assert session.prefetch_started is True
            assert session.prefetch_remaining_at_start is not None
            assert 19.0 <= session.prefetch_remaining_at_start <= 20.05

            # 프리페치 완료 대기 (페이드 시작 전 — 프리페치만 검증하고 취소)
            for _ in range(40):
                await asyncio.sleep(0.05)
                if session.prepared_ready:
                    break
            assert session.prepared_ready is True
            assert session.prefetch_ready_at is not None
            assert session.prefetch_resolve_ms >= 0
            assert session.prefetch_prebuffer_ms >= 0
            assert session.prefetch_total_ms >= 0
            assert session.prefetch_source_kind == "direct"
            # 스트림 재해석·직통 URL 재추출 0회 (이미 유효한 stream_url 재사용)
            assert resolve_calls == [] and extract_calls == []

            logs = "\n".join(rec.getMessage() for rec in caplog.records)
            assert "크로스페이드 프리페치 시작 [prefetch_start]" in logs
            assert "lead_s=20.0" in logs
            assert "fade_s=3" in logs
            assert "크로스페이드 프리페치 준비 완료 [prefetch_ready]" in logs
            assert "resolve_ms=" in logs
            assert "prebuffer_ms=" in logs
            assert "total_ms=" in logs
            assert "source=direct" in logs
        finally:
            pump_task.cancel()
            try:
                await pump_task
            except (asyncio.CancelledError, Exception):
                pass

        bot.cancel_crossfade(state, restore=True)
        bot._cleanup_source(state.current_source)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    asyncio.run(scenario())


def test_seek_current_uses_input_seek_before_i_reuses_direct_url_and_logs(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    caplog.set_level(logging.INFO, logger="music-bot")
    # FFMPEG_OPTIONS(출력 옵션)에는 -ss 가 없어야 한다 — 항상 before_options(-i 앞)의 입력 탐색
    assert "-ss" not in bot_module.FFMPEG_OPTIONS
    direct = bot_module.build_direct_ffmpeg_before_options(None, start_seconds=92.5)
    assert direct.startswith("-ss 92.500 ")
    assert "-i" not in direct

    async def scenario():
        bot = bot_module.MusicBot()
        bot.status_file_path = str(tmp_path / "bot_seek_status.json")
        vc = FakeVoiceClient()
        guild = FakeGuild(161, vc)
        state = bot.get_state(161)
        track = make_track(
            title="탐색할 곡",
            stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB_SAFARI&itag=251&id=seekcur",
            duration=200.0,
        )
        old_source = bot_module.PrebufferedAudioSource(FakeFFmpegPCMAudio("old"))
        old_source.prebuffer(3)
        state.current = track
        state.current_source = discord.PCMVolumeTransformer(old_source, volume=0.5)
        state.current_raw_source = old_source
        vc.playing = True
        vc.source = state.current_source

        resolve_calls = []

        async def counting_resolve(t):
            resolve_calls.append(t.title)
            return t

        monkeypatch.setattr(bot, "resolve_track_stream", counting_resolve)

        await bot.seek_current(guild, state, 92.5)
        assert vc.played, "seek 후 새 소스가 재생돼야 한다"
        new_source = vc.played[-1]["source"]
        original = new_source.original
        assert isinstance(original, bot_module.DirectStreamAudioSource)
        assert original.stream_url == track.stream_url
        assert original.before_options.startswith("-ss 92.500 ")
        assert "-i" not in original.before_options
        assert resolve_calls == []
        assert state.current is track
        assert state.current_raw_source is original
        logs = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "탐색 완료 [seek]" in logs
        assert "input_seek=on" in logs
        assert "source=direct" in logs
        assert "prebuffer_ms=" in logs and "total_ms=" in logs

        bot.cancel_crossfade(state, restore=False)
        bot._cleanup_source(state.current_source)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.05)

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 업데이트 뒤 디스코드 새 버전 안내 (Bot UI v{VERSION} 업데이트 안내)
# ---------------------------------------------------------------------------
def test_update_announcement_posts_once_to_notice_channel_with_clean_changelog(tmp_path, monkeypatch):
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _make_greeting_bot(tmp_path)
    channel = FakeChannel(2222)
    _patch_on_ready_deps(monkeypatch, bot, {2222: channel})
    monkeypatch.setenv("WELCOME_CHANNEL_ID", "2222")

    version = bot_module.load_bot_ui_version()
    assert version == "17.4"
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == ""

    asyncio.run(bot.on_ready())

    # 환영 메시지 1개 + 업데이트 안내 임베드 1개
    embeds = [m.get("embed") for m in channel.sent if m.get("embed") is not None]
    assert len(embeds) == 1
    embed = embeds[0]
    assert embed.title == "Bot UI v17.4 업데이트 안내"
    assert embed.description and ("자막" in embed.description and "번역" in embed.description)
    assert embed.fields, "바뀐 내용 필드가 있어야 해요"
    field = embed.fields[0]
    assert field.name == "바뀐 내용"
    assert field.value.startswith("• ")
    # CHANGELOG.json 17.4 의 정리된 평문 불릿 — 별표·백틱·CSS·태그 없음
    assert "자막" in field.value and "번역" in field.value
    assert "**" not in field.value and "`" not in field.value
    assert "html[" not in field.value and "{" not in field.value
    assert embed.color is not None
    assert embed.footer.text == bot_module.web_dashboard.NOTICE_DISCORD_FOOTER_URL

    # 같은 버전은 다시 안내하지 않는다 — 프로세스 안에서도, 새 프로세스로 다시 켜도
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == version
    assert bot._update_announcement_sent is True
    asyncio.run(bot.on_ready())
    assert len([m for m in channel.sent if m.get("embed") is not None]) == 1

    bot2 = _make_greeting_bot(tmp_path)
    channel2 = FakeChannel(2222)
    _patch_on_ready_deps(monkeypatch, bot2, {2222: channel2})
    asyncio.run(bot2.on_ready())
    assert [m for m in channel2.sent if m.get("embed") is not None] == []
    assert [m for m in channel2.sent if m.get("content")] == [{"content": "환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*"}]

    # 하트비트로 .bot_status.json 을 다시 써도 announced_version 이 지워지지 않는다
    bot_module.write_status_record(bot.status_file_path, last_alive_at=123.0)
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == version
    assert bot_module.save_announced_version("15.3", bot.status_file_path) is True
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == "15.3"
    assert bot_module.save_announced_version("", bot.status_file_path) is False


def test_update_announcement_fires_again_when_version_changes_and_skips_without_channel(tmp_path, monkeypatch):
    # 1) 알림 채널이 없으면 조용히 건너뛰고 announced_version 을 쓰지 않는다 (오류 없음)
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _make_greeting_bot(tmp_path)
    _patch_on_ready_deps(monkeypatch, bot, {})
    asyncio.run(bot.on_ready())
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == ""
    assert bot._update_announcement_sent is True

    # 2) 이전 버전(15.3)을 안내한 상태에서 VERSION(16.6)이 다르면 다시 안내한다
    bot_module.save_announced_version("15.3", bot.status_file_path)
    bot2 = _make_greeting_bot(tmp_path)
    channel = FakeChannel(3333)
    _patch_on_ready_deps(monkeypatch, bot2, {3333: channel})
    monkeypatch.setenv("WELCOME_CHANNEL_ID", "3333")
    asyncio.run(bot2.on_ready())
    embeds = [m["embed"] for m in channel.sent if m.get("embed") is not None]
    assert len(embeds) == 1
    assert embeds[0].title == "Bot UI v17.4 업데이트 안내"
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == "17.4"


def test_update_announcement_send_failure_is_caught_and_not_marked(tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("WELCOME_CHANNEL_ID", raising=False)
    monkeypatch.setattr(bot_module, "BRIEFING_CHANNEL_ID", "")
    bot = _make_greeting_bot(tmp_path)
    monkeypatch.setenv("WELCOME_CHANNEL_ID", "555")

    class FailingChannel:
        id = 555

        async def send(self, *args, **kwargs):
            if kwargs.get("embed") is not None:
                raise discord.HTTPException(FakeHTTPResponse(500, "Server Error"), "boom")
            return None

    _patch_on_ready_deps(monkeypatch, bot, {555: FailingChannel()})
    with caplog.at_level(logging.WARNING, logger="music-bot"):
        asyncio.run(bot.on_ready())

    assert bot._update_announcement_sent is True
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == ""
    assert any("업데이트 안내 전송 실패" in record.getMessage() for record in caplog.records)

    # 실패한 뒤 다시 켜면 같은 버전을 다시 시도한다 (기록되지 않았으므로)
    bot2 = _make_greeting_bot(tmp_path)
    channel = FakeChannel(555)
    _patch_on_ready_deps(monkeypatch, bot2, {555: channel})
    asyncio.run(bot2.on_ready())
    assert len([m for m in channel.sent if m.get("embed") is not None]) == 1
    assert bot_module.extract_announced_version(bot_module.read_status_record(bot.status_file_path)) == "17.4"


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 대기열 #1 즉시 프리페치 · 20초 프리페치 리드 · 중복/취소 가드
# ---------------------------------------------------------------------------
def test_bot_16_4_queue_head_prefetch_runs_immediately_without_duplicates_and_cancels_on_change(
    monkeypatch, tmp_path
):
    bot_module.clear_direct_stream_cache()
    bot = bot_module.MusicBot()
    bot.status_file_path = str(tmp_path / "bot_head_status.json")
    vc = FakeVoiceClient()
    guild = FakeGuild(170, vc)
    state = bot.get_state(170)

    def info_for(url):
        vid = url.rsplit("=", 1)[-1]
        return {
            "id": vid,
            "title": "미리 푼 " + vid,
            "webpage_url": url,
            "duration": 200,
            "uploader": "채널",
            "thumbnail": "https://i.ytimg.com/vi/%s/hq.jpg" % vid,
            "formats": [{
                "url": "https://rr1.googlevideo.com/videoplayback?c=WEB&itag=251&id=" + vid,
                "acodec": "opus",
                "vcodec": "none",
                "http_headers": {"User-Agent": "UA"},
            }],
        }

    gate = threading.Event()
    started = []

    def fake_extract(target, options=None, *, remember_client=False):
        started.append(target)
        gate.wait(timeout=5)
        return info_for(target)

    monkeypatch.setattr(bot, "_extract_info_sync", fake_extract)

    url1 = "https://www.youtube.com/watch?v=headone"
    url2 = "https://www.youtube.com/watch?v=headtwo"
    playing = make_track(title="지금 재생 중", duration=120.0)
    state.current = playing
    lazy1 = make_track(
        title="방금 추가된 1번 곡", stream_url="", webpage_url=url1, duration=200.0, uploader="가수1"
    )
    state.queue.append(lazy1)

    async def scenario():
        # 1) 대기열 #1 이 지연 Track 이면 20초 리드를 기다리지 않고 바로 미리 푼다
        task = bot._prefetch_queue_head_now(guild.id, state)
        assert task is not None and not task.done()
        await asyncio.sleep(0.05)
        assert started == [url1]
        # 2) 같은 Track 객체에는 중복 태스크를 만들지 않는다
        assert bot._prefetch_queue_head_now(guild.id, state) is task
        # 3) queue #1 이 바뀌면 이전 태스크를 취소하고 새 곡을 미리 푼다
        state.queue.clear()
        lazy2 = make_track(
            title="바뀐 1번 곡", stream_url="", webpage_url=url2, duration=210.0, uploader="가수2"
        )
        state.queue.append(lazy2)
        task2 = bot._prefetch_queue_head_now(guild.id, state)
        assert task2 is not task
        await asyncio.sleep(0.05)
        assert started == [url1, url2]
        assert task.cancelled() or task.done()
        gate.set()
        await asyncio.wait_for(asyncio.shield(task2), timeout=2.0)
        # 4) 미리 푼 스트림이 Track 에 바로 채워져 다시 해석하지 않는다
        assert lazy2.stream_url == "https://rr1.googlevideo.com/videoplayback?c=WEB&itag=251&id=headtwo"
        assert lazy2.needs_stream_resolution is False
        # 5) resolve_track_stream 도 캐시를 먼저 써서 yt-dlp 를 다시 부르지 않는다
        lazy3 = make_track(title="캐시 곡", stream_url="", webpage_url=url2, duration=210.0)
        await bot.resolve_track_stream(lazy3)
        assert lazy3.stream_url == lazy2.stream_url
        assert started.count(url2) == 1
        # 6) 재생 중인 곡이 없으면(대기열 #1 이어도 다음 곡이 아니다) 미리 풀지 않는다
        state.current = None
        state.queue.clear()
        state.queue.append(lazy1)
        assert bot._prefetch_queue_head_now(guild.id, state) is None
        # 7) 원래 재생 중 곡이 있으면 다시 즉시 프리페치 — 이미 스트림을 채운 곡은 건너뛴다
        state.current = playing
        state.queue.clear()
        state.queue.append(lazy2)
        assert bot._prefetch_queue_head_now(guild.id, state) is None  # 이미 직통 URL 보유
        for t in list(bot._background_tasks):
            t.cancel()
        await asyncio.sleep(0.02)
        bot_module.clear_direct_stream_cache()

    asyncio.run(scenario())

    # 8) 호출 지점 — advance(새 곡 시작 뒤) · handle_play(대기열 추가 뒤) · cancel_crossfade(복원)
    src = (PROJECT_ROOT / "bot.py").read_text(encoding="utf-8")
    assert src.count('self._prefetch_queue_head_now(getattr(guild, "id", None), state)') >= 2
    assert 'self._prefetch_queue_head_now(getattr(session, "guild_id", None), state)' in src
    # 9) 20초 리드 + 대기열 #1 즉시 프리페치 스레드 안전 호출(이벤트 루프 밖)은 조용히 None
    bot_module.clear_direct_stream_cache()


# ---------------------------------------------------------------------------
# Bot UI 17.4 — 프레임 기준 재생 시계(PlaybackClock) · 탐색 복구·선버퍼 상한
# ---------------------------------------------------------------------------
def test_playback_clock_counts_emitted_pcm_frames_not_wall_clock():
    clock = bot_module.PlaybackClock(0.0)
    source = bot_module.ClockPCMVolumeTransformer(
        _ListAudioSource([_pcm_frame_of(1000 + i) for i in range(6)]),
        volume=1.0,
        clock=clock,
    )
    # 프레임을 꺼내기 전에는 아무리 시간이 흘러도 0.00초 (벽시계 시작 지연 무시)
    time.sleep(0.05)
    assert clock.elapsed() == pytest.approx(0.0)
    assert source.read()
    assert clock.elapsed() == pytest.approx(0.02)
    # 벽시계가 흘러도(CPU·네트워크가 잠깐 멈춰 프레임이 안 나갈 때) 시계는 그대로다
    time.sleep(0.05)
    assert clock.elapsed() == pytest.approx(0.02)
    for _ in range(3):
        source.read()
    assert clock.elapsed() == pytest.approx(4 * 0.02)
    assert clock.frames_read() == 4
    # seek(예: 92.5초)처럼 시작 오프셋을 옮기면 그 위치에서 새 프레임을 이어 센다
    clock.reset(92.5)
    assert clock.elapsed() == pytest.approx(92.5)
    source.read()
    assert clock.elapsed() == pytest.approx(92.52)
    source.read()
    assert clock.elapsed() == pytest.approx(92.54)
    # EOF(빈 바이트)는 세지 않는다
    assert source.read() == b""
    assert clock.elapsed() == pytest.approx(92.54)


def test_bot_ui_17_4_status_position_uses_frame_clock_not_wall_clock(monkeypatch, tmp_path):
    import web_dashboard as web_dashboard_module

    # 3.0초(150프레임)를 꺼내도 400프레임이 남아 있도록 넉넉한 가짜 ffmpeg 소스를 쓴다
    monkeypatch.setattr(
        bot_module.discord,
        "FFmpegPCMAudio",
        lambda *a, **k: FakeFFmpegPCMAudio(*a, frames=[FAKE_PCM_FRAME] * 400, **k),
    )
    bot = bot_module.MusicBot()
    bot.status_file_path = str(tmp_path / "bot_clock_status.json")
    vc = FakeVoiceClient()
    guild = FakeGuild(180, vc)
    state = bot.get_state(180)
    track = make_track(title="시계 곡", duration=240.0)
    state.queue.append(track)

    async def scenario():
        await bot.advance(guild, state)
        clock = state.playback_clock
        assert isinstance(clock, bot_module.PlaybackClock)
        # 벽시계 시작점이 40초나 앞서 있어도(예전 1~2초 빠름 + 후반 드리프트) 프레임 시계는 0.00초
        state.current_started_at = time.monotonic() - 40.0
        payload = web_dashboard_module.build_player_state(bot, guild.id, guild)
        assert payload["position_seconds"] == pytest.approx(0.0, abs=0.001)
        # 실제로 내보낸 PCM 프레임만큼만 흐른다 (150 × 20ms = 3.00초)
        for _ in range(150):
            vc.source.read()
        payload = web_dashboard_module.build_player_state(bot, guild.id, guild)
        assert payload["position_seconds"] == pytest.approx(3.0, abs=0.01)
        # seek — base 오프셋 42.0초에서 프레임을 0부터 다시 센다
        await bot.seek_current(guild, state, 42.0)
        payload = web_dashboard_module.build_player_state(bot, guild.id, guild)
        assert payload["position_seconds"] == pytest.approx(42.0, abs=0.01)
        for _ in range(10):
            vc.source.read()
        payload = web_dashboard_module.build_player_state(bot, guild.id, guild)
        assert payload["position_seconds"] == pytest.approx(42.2, abs=0.01)

        bot.cancel_crossfade(state, restore=False)
        bot._cleanup_source(state.current_source)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    asyncio.run(scenario())


def test_seek_current_recovers_dead_direct_url_with_fresh_extract_then_pipe(monkeypatch, tmp_path):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)

    class FakeDirectSeekSource(discord.AudioSource):
        """path 가 'expired' 면 선버퍼 0프레임(403·만료 URL), 아니면 3프레임을 돌려준다."""

        def __init__(
            self,
            stream_url,
            *,
            http_headers=None,
            player_client=None,
            executable="ffmpeg",
            start_seconds=0.0,
        ) -> None:
            self.stream_url = stream_url
            self.http_headers = dict(http_headers or {})
            self.player_client = player_client
            self.start_seconds = float(start_seconds or 0.0)
            self.before_options = bot_module.build_direct_ffmpeg_before_options(
                http_headers, start_seconds=self.start_seconds
            )
            self.frames = deque([_pcm_frame_of(1000)] * 3)
            self.cleanup_calls = 0

        def prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES) -> int:
            return 0 if "expired" in self.stream_url else 3

        def read(self) -> bytes:
            return self.frames.popleft() if self.frames else b""

        def is_opus(self) -> bool:
            return False

        def cleanup(self) -> None:
            self.cleanup_calls += 1

    class FakePipeSeekSource(FakeDirectSeekSource):
        def __init__(self, webpage_url, *, executable="ffmpeg", player_client=None, start_seconds=0.0):
            self.webpage_url = webpage_url
            self.player_client = player_client
            self.start_seconds = float(start_seconds or 0.0)
            self.frames = deque([_pcm_frame_of(1000)] * 2)
            self.cleanup_calls = 0

        def prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES) -> int:
            return 2

    def make_seekable_bot(gid):
        bot = bot_module.MusicBot()
        bot.status_file_path = str(tmp_path / f"bot_seek_rec_{gid}.json")
        vc = FakeVoiceClient()
        guild = FakeGuild(gid, vc)
        state = bot.get_state(gid)
        track = make_track(
            title="만료된 직통 곡",
            stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB&id=expired-old",
            webpage_url="https://www.youtube.com/watch?v=seekrecover",
            duration=200.0,
        )
        track.stream_player_client = "visionos"
        track.direct_failed_clients = []
        old_raw = bot_module.PrebufferedAudioSource(FakeFFmpegPCMAudio("old"))
        old_raw.prebuffer(3)
        state.current = track
        state.current_source = discord.PCMVolumeTransformer(old_raw, volume=0.5)
        state.current_raw_source = old_raw
        vc.playing = True
        vc.source = state.current_source
        return bot, guild, vc, state, track

    async def scenario_fresh_direct():
        bot, guild, vc, state, track = make_seekable_bot(181)
        extract_calls = []

        def fake_extract(webpage_url, *, use_cache=True, exclude_clients=()):
            extract_calls.append((webpage_url, tuple(exclude_clients)))
            return bot_module.DirectStreamResult(
                url="https://rr1.googlevideo.com/videoplayback?c=IOS&id=fresh-new",
                http_headers={"User-Agent": "UA-new"},
                player_client="ios_producer",
            )

        monkeypatch.setattr(bot, "_extract_direct_stream_sync", fake_extract)
        monkeypatch.setattr(bot_module, "DirectStreamAudioSource", FakeDirectSeekSource)
        await bot.seek_current(guild, state, 30.0)
        assert extract_calls and extract_calls[0][0] == track.webpage_url
        assert "visionos" in extract_calls[0][1]
        played = vc.played[-1]["source"].original
        assert isinstance(played, FakeDirectSeekSource)
        assert played.stream_url.endswith("fresh-new")
        assert played.start_seconds == pytest.approx(30.0)
        assert played.before_options.startswith("-ss 30.000 ")
        # 새 URL 로 교체돼 다음 탐색·재생도 살아 있는 URL 을 쓴다
        assert track.stream_url.endswith("fresh-new")
        assert track.http_headers.get("User-Agent") == "UA-new"
        assert track.stream_player_client == "ios_producer"
        # 실패한 visionos 는 기억에서 잊고 실패 목록에 남긴다
        assert "visionos" in track.direct_failed_clients
        assert isinstance(state.playback_clock, bot_module.PlaybackClock)
        assert state.playback_clock.elapsed() == pytest.approx(30.0, abs=0.01)
        bot.cancel_crossfade(state, restore=False)
        bot._cleanup_source(state.current_source)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    async def scenario_pipe_fallback():
        bot, guild, vc, state, track = make_seekable_bot(182)
        monkeypatch.setattr(bot, "_extract_direct_stream_sync", lambda *a, **k: None)
        monkeypatch.setattr(bot_module, "DirectStreamAudioSource", FakeDirectSeekSource)
        monkeypatch.setattr(bot_module, "PipedYTDLSource", FakePipeSeekSource)
        await bot.seek_current(guild, state, 55.0)
        played = vc.played[-1]["source"].original
        assert isinstance(played, FakePipeSeekSource)
        assert played.start_seconds == pytest.approx(55.0)
        assert played.webpage_url == track.webpage_url
        # 직통이 탐색에 실패한 곡은 파이프 경로로 기억한다 + 만료 URL 은 비운다
        assert track.direct_attempted is True
        assert track.stream_url == ""
        assert state.playback_clock.elapsed() == pytest.approx(55.0, abs=0.01)
        bot.cancel_crossfade(state, restore=False)
        bot._cleanup_source(state.current_source)
        bot.cancel_pending_player_update(state)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    asyncio.run(scenario_fresh_direct())
    asyncio.run(scenario_pipe_fallback())

    # 모든 경로가 실패하면 명확한 오류로 끝난다
    async def scenario_all_fail():
        bot, guild, vc, state, track = make_seekable_bot(183)
        monkeypatch.setattr(bot, "_extract_direct_stream_sync", lambda *a, **k: None)

        class AlwaysEmptyDirect(FakeDirectSeekSource):
            def prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES) -> int:
                return 0

        class AlwaysEmptyPipe(FakePipeSeekSource):
            def prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES) -> int:
                return 0

        monkeypatch.setattr(bot_module, "DirectStreamAudioSource", AlwaysEmptyDirect)
        monkeypatch.setattr(bot_module, "PipedYTDLSource", AlwaysEmptyPipe)
        played_before = len(vc.played)
        with pytest.raises(bot_module.MusicError) as excinfo:
            await bot.seek_current(guild, state, 12.0)
        assert "선택한 위치" in str(excinfo.value)
        assert len(vc.played) == played_before
        assert state.lock.locked() is False
        bot._cleanup_source(state.current_source)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    asyncio.run(scenario_all_fail())


def test_seek_current_prebuffer_timeout_releases_lock_and_falls_back(monkeypatch, tmp_path):
    monkeypatch.setattr(bot_module, "SEEK_PREBUFFER_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    release = threading.Event()

    class HangingDirect(bot_module.DirectStreamAudioSource):
        def prebuffer(self, frames=bot_module.PIPE_PREBUFFER_FRAMES) -> int:
            release.wait(timeout=5.0)
            return 1

    monkeypatch.setattr(bot_module, "DirectStreamAudioSource", HangingDirect)

    async def scenario():
        bot = bot_module.MusicBot()
        bot.status_file_path = str(tmp_path / "bot_seek_timeout.json")
        vc = FakeVoiceClient()
        guild = FakeGuild(184, vc)
        state = bot.get_state(184)
        track = make_track(
            title="멈춘 직통 곡",
            stream_url="https://rr1.googlevideo.com/videoplayback?c=WEB&id=hang",
            webpage_url="",  # 복구 경로 없음 → 타임아웃 뒤 바로 오류
            duration=200.0,
        )
        old_raw = bot_module.PrebufferedAudioSource(FakeFFmpegPCMAudio("old"))
        old_raw.prebuffer(3)
        state.current = track
        state.current_source = discord.PCMVolumeTransformer(old_raw, volume=0.5)
        state.current_raw_source = old_raw
        vc.playing = True
        vc.source = state.current_source

        started = time.monotonic()
        with pytest.raises(bot_module.MusicError) as excinfo:
            await asyncio.wait_for(bot.seek_current(guild, state, 15.0), timeout=3.0)
        elapsed = time.monotonic() - started
        assert "선택한 위치" in str(excinfo.value)
        # 선버퍼가 멈춰 있어도 상한(0.2초) 안에 끊고 state.lock 을 놓는다
        assert elapsed < 2.0
        assert state.lock.locked() is False
        assert vc.played == []
        release.set()
        bot._cleanup_source(state.current_source)
        for task in list(bot._background_tasks):
            task.cancel()
        await asyncio.sleep(0.02)

    asyncio.run(scenario())
    release.set()

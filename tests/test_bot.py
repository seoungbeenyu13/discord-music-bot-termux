import asyncio
import os
import shlex
import sys
import tempfile
from pathlib import Path

import discord
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot as bot_module  # noqa: E402


# ---------------------------------------------------------------------------
# 테스트용 가짜 객체
# ---------------------------------------------------------------------------
class FakeUser:
    def __init__(self, name: str = "tester") -> None:
        self.id = 1
        self.display_name = name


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


class FakeContext:
    def __init__(self, guild: FakeGuild) -> None:
        self.guild = guild
        self.author = FakeUser()
        self.channel = None
        self.sent = []

    async def send(self, *args, **kwargs) -> None:
        self.sent.append((args, kwargs))


class FakeFFmpegPCMAudio(discord.AudioSource):
    def __init__(
        self,
        source,
        *,
        executable: str = "ffmpeg",
        pipe: bool = False,
        stderr=None,
        before_options=None,
        options=None,
    ) -> None:
        self.source = source
        self.before_options = before_options
        self.options = options

    def read(self) -> bytes:
        return b""

    def is_opus(self) -> bool:
        return False


class FakeInteractionResponse:
    def __init__(self) -> None:
        self.edited = []
        self.messages = []

    async def edit_message(self, **kwargs) -> None:
        self.edited.append(kwargs)

    async def send_message(self, *args, **kwargs) -> None:
        self.messages.append((args, kwargs))


class FakeInteraction:
    def __init__(self, guild: FakeGuild) -> None:
        self.guild = guild
        self.user = FakeUser()
        self.message = None
        self.response = FakeInteractionResponse()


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
# advance(): 로컬 폴백 / 정리
# ---------------------------------------------------------------------------
def test_advance_retries_with_local_fallback_on_stream_failure(tmp_path, monkeypatch):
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
        assert next_source.original.source == next_track.stream_url
        assert "-user_agent" in next_source.original.before_options
        assert "-headers" in next_source.original.before_options
        assert shlex.split(next_source.original.before_options)[0] == "-nostdin"
        assert "c=ANDROID" in next_source.original.source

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
    assert vc.played[0]["source"].original.source == next_track.stream_url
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
    assert created_params["format"] == "bestaudio/best"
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


def test_download_track_sync_gives_up_after_one_drm_retry(monkeypatch):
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

    assert len(calls) == 2
    assert "extractor_args" not in calls[0]
    assert calls[1]["extractor_args"] == {
        "youtube": {"player_client": ["android"]}
    }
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
        assert isinstance(vc.source.original, FakeFFmpegPCMAudio)
        assert vc.source.original.source == first.stream_url
        assert vc.source.volume == pytest.approx(0.4)

        # 다음 곡으로 넘어가도 저장된 볼륨이 그대로 유지된다
        vc.playing = False
        await bot.advance(guild, state, finished_token=state.token)

        assert state.current is second
        assert len(vc.played) == 2
        next_source = vc.played[1]["source"]
        assert isinstance(next_source, discord.PCMVolumeTransformer)
        assert next_source.original.source == second.stream_url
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
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(34, vc)
    state = bot.get_state(34)
    state.volume = 0.5
    state.queue.append(make_track(title="버튼 곡"))

    view = bot_module.PlayerView(bot, 34)
    interaction = FakeInteraction(guild)
    up = _find_button(view, "+10%")
    down = _find_button(view, "-10%")

    async def scenario():
        await bot.advance(guild, state)
        assert vc.source.volume == pytest.approx(0.5)

        await up.callback(interaction)
        assert state.volume == pytest.approx(0.6)
        assert vc.source.volume == pytest.approx(0.6)
        assert _embed_fields(interaction.response.edited[-1]["embed"])["🔊 볼륨"] == "60%"

        await down.callback(interaction)
        assert state.volume == pytest.approx(0.5)
        assert vc.source.volume == pytest.approx(0.5)
        assert _embed_fields(interaction.response.edited[-1]["embed"])["🔊 볼륨"] == "50%"

    asyncio.run(scenario())


def test_player_view_volume_buttons_clamp_at_bounds(monkeypatch):
    monkeypatch.setattr(bot_module.discord, "FFmpegPCMAudio", FakeFFmpegPCMAudio)
    bot = bot_module.MusicBot()
    vc = FakeVoiceClient()
    guild = FakeGuild(35, vc)
    state = bot.get_state(35)
    state.queue.append(make_track(title="경계 곡"))

    view = bot_module.PlayerView(bot, 35)
    interaction = FakeInteraction(guild)
    up = _find_button(view, "+10%")
    down = _find_button(view, "-10%")

    async def scenario():
        await bot.advance(guild, state)

        # 100%에서 +10%를 눌러도 100%를 넘지 않는다
        state.volume = 1.0
        vc.source.volume = 1.0
        await up.callback(interaction)
        assert state.volume == pytest.approx(1.0)
        assert vc.source.volume == pytest.approx(1.0)
        assert _embed_fields(interaction.response.edited[-1]["embed"])["🔊 볼륨"] == "100%"

        # 0%에서 -10%를 눌러도 0% 밑으로 내려가지 않는다
        state.volume = 0.0
        vc.source.volume = 1.0  # 즉시 반영되는지 함께 확인
        await down.callback(interaction)
        assert state.volume == pytest.approx(0.0)
        assert vc.source.volume == pytest.approx(0.0)
        assert _embed_fields(interaction.response.edited[-1]["embed"])["🔊 볼륨"] == "0%"

        # 경계에서 한 번 안쪽으로 누르면 10%씩 움직인다
        await up.callback(interaction)
        assert state.volume == pytest.approx(0.1)
        assert vc.source.volume == pytest.approx(0.1)

    asyncio.run(scenario())

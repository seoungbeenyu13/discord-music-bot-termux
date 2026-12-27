import asyncio
import base64
import datetime
import hmac
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import types
import urllib.parse
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot as bot_module  # noqa: E402
import web_dashboard  # noqa: E402

GIB = 1024 ** 3
SECRET_PASSWORD = "test-dashboard-pw-123"
SECRET_TOKEN_SENTINEL = "SENTINEL-DISCORD-BOT-TOKEN-XYZ-999"
CUSTOM_ENV_PASSWORD = "test-custom-pw"


# ---------------------------------------------------------------------------
# 가짜 봇 · 소켓 · 대시보드 헬퍼
# ---------------------------------------------------------------------------
class FakeVoiceClient:
    def __init__(
        self,
        guild,
        channel_name: str = "음성방",
        channel_id: int = 901,
        connected: bool = True,
        playing: bool = True,
        paused: bool = False,
    ) -> None:
        self.guild = guild
        self.channel = types.SimpleNamespace(name=channel_name, id=channel_id)
        self.connected = connected
        self.playing = playing
        self.paused = paused
        self.source = types.SimpleNamespace(volume=1.0)
        self.calls = []

    def is_connected(self):
        return self.connected

    def is_playing(self):
        return self.playing

    def is_paused(self):
        return self.paused

    def pause(self):
        self.calls.append("pause")
        self.playing = False
        self.paused = True

    def resume(self):
        self.calls.append("resume")
        self.playing = True
        self.paused = False

    def stop(self):
        self.calls.append("stop")
        self.playing = False
        self.paused = False

    async def move_to(self, channel):
        self.calls.append(("move_to", channel.name))
        self.channel = types.SimpleNamespace(name=channel.name, id=channel.id)
        return True

    async def disconnect(self, force: bool = False):
        self.calls.append(("disconnect", force))
        self.connected = False
        self.playing = False
        self.paused = False
        self.guild.voice_client = None


class FakeVoiceChannel:
    def __init__(self, channel_id: int, name: str, guild, position: int = 0, connect_error=None):
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.position = position
        self.connect_error = connect_error
        self.permissions = types.SimpleNamespace(connect=True, speak=True)
        self.connect_calls = []

    def permissions_for(self, member):
        return self.permissions

    async def connect(self, timeout=None, reconnect=None, self_deaf=None):
        self.connect_calls.append(
            {"timeout": timeout, "reconnect": reconnect, "self_deaf": self_deaf}
        )
        if self.connect_error is not None:
            raise self.connect_error
        vc = FakeVoiceClient(
            self.guild,
            channel_name=self.name,
            channel_id=self.id,
            connected=True,
            playing=False,
            paused=False,
        )
        self.guild.voice_client = vc
        return vc


class FakeGuild:
    def __init__(
        self,
        guild_id: int,
        name: str = "춘천 서버",
        voice_client=None,
        voice_channels=None,
        me=True,
    ) -> None:
        self.id = guild_id
        self.name = name
        self.voice_client = voice_client
        self.voice_channels = list(voice_channels or [])
        self.me = types.SimpleNamespace(id=999) if me else None


class DummyBot:
    """디스코드 연결 없이 대시보드 상태·제어만 흉내내는 봇."""

    def __init__(self, tmp_path, guilds=(), latency=0.042) -> None:
        self.guilds = list(guilds)
        self.states = {}
        self.latency = latency
        self.started_at = time.monotonic() - 3725  # 1시간 2분 5초
        self.last_offline_at = None
        self.last_downtime_seconds = None
        self.update_allowed_users_path = str(tmp_path / ".update_allowed_users.json")
        self.restart_calls = 0
        self.cleaned_sources = []
        self.cleaned_tracks = []
        self.cancelled_states = []
        self.search_results = []
        self.search_calls = []
        self.search_error = None
        self.next_tracks = []
        self.extract_calls = []
        self.extract_error = None
        self.advance_calls = 0
        self.seek_calls = []

    @property
    def voice_clients(self):
        return [
            guild.voice_client
            for guild in self.guilds
            if getattr(guild, "voice_client", None) is not None
        ]

    def get_guild(self, guild_id):
        for guild in self.guilds:
            if guild.id == guild_id:
                return guild
        return None

    def resolve_owner_id_for_update_list(self):
        return 111222333444555666

    def update_allowed_path(self):
        return self.update_allowed_users_path

    async def restart_after_update(self):
        self.restart_calls += 1

    def _cleanup_source(self, source):
        self.cleaned_sources.append(source)

    def _cleanup_track(self, track):
        self.cleaned_tracks.append(track)

    def _cleanup_tracks(self, tracks):
        self.cleaned_tracks.extend(tracks)

    async def seek_current(self, guild, state, position_seconds):
        self.seek_calls.append(
            (getattr(guild, "id", None), float(position_seconds))
        )
        state.current_started_at = time.monotonic() - float(position_seconds)

    def cancel_pending_player_update(self, state):
        self.cancelled_states.append(state)

    async def search_tracks(self, query, limit=5):
        self.search_calls.append((query, limit))
        if self.search_error is not None:
            raise self.search_error
        return [dict(item) for item in self.search_results[:limit]]

    async def extract_tracks(self, target, requester):
        self.extract_calls.append((target, getattr(requester, "display_name", None)))
        if self.extract_error is not None:
            raise self.extract_error
        return list(self.next_tracks)

    async def advance(self, guild, state, *, finished_token=None, error=None,
                      search_seconds=None, play_started_at=None):
        self.advance_calls += 1
        vc = getattr(guild, "voice_client", None)
        if vc is None or not vc.is_connected():
            return
        if vc.is_playing() or vc.is_paused():
            return
        if state.queue and state.current is None:
            state.current = state.queue.popleft()
            state.current_started_at = time.monotonic()
            vc.playing = True


def make_track(title: str, *, duration=180.0, uploader="아이유", thumbnail=None, requester="성빈"):
    return bot_module.Track(
        title=title,
        stream_url="",
        webpage_url="https://www.youtube.com/watch?v=demo",
        duration=duration,
        requester=types.SimpleNamespace(display_name=requester, name=requester),
        uploader=uploader,
        thumbnail=thumbnail,
    )


def make_guild_with_channels(
    guild_id: int = 1234567890123456789,
    name: str = "춘천 서버",
    connected: bool = True,
    channel_id: int = 901,
):
    guild = FakeGuild(guild_id, name=name)
    channel_a = FakeVoiceChannel(channel_id, "노래방", guild, position=0)
    channel_b = FakeVoiceChannel(channel_id + 1, "게임방", guild, position=1)
    guild.voice_channels = [channel_b, channel_a]  # 순서 정렬 확인용 (position)
    vc = None
    if connected:
        vc = FakeVoiceClient(
            guild, channel_name=channel_a.name, channel_id=channel_a.id,
            connected=True, playing=True, paused=False,
        )
        guild.voice_client = vc
    return guild, channel_a, channel_b, vc


def make_playing_bot(tmp_path, guild_id: int = 1234567890123456789, queue_size: int = 7):
    guild, _channel_a, _channel_b, vc = make_guild_with_channels(guild_id=guild_id)
    bot = DummyBot(tmp_path, guilds=[guild])
    state = bot_module.GuildState(guild.id)
    state.current = make_track(
        "아이유 - 좋은날",
        duration=182.0,
        uploader="아이유",
        thumbnail="https://i.ytimg.com/vi/goodday/hq.jpg",
        requester="성빈",
    )
    state.current_source = object()
    state.current_started_at = time.monotonic() - 44.0
    state.volume = 0.72
    for index in range(queue_size):
        state.queue.append(make_track(f"대기곡 {index + 1}"))
    bot.states[guild.id] = state
    return bot, guild, vc, state


def make_server(bot, tmp_path, *, password: str = SECRET_PASSWORD, **kwargs):
    return web_dashboard.DashboardServer(
        bot,
        host="127.0.0.1",
        port=0,
        password=password,
        secret_path=str(tmp_path / ".dashboard_secret"),
        **kwargs,
    )


def run_with_client(server, scenario):
    """대시보드 앱을 임시 포트 TestServer 로 띄워 scenario(client) 를 실행한다."""

    async def runner():
        app = server.create_app()
        async with TestClient(TestServer(app)) as client:
            await scenario(client)

    asyncio.run(runner())


async def do_login(client, password: str = SECRET_PASSWORD, headers=None):
    return await client.post(
        "/login",
        data={"password": password},
        headers=headers,
        allow_redirects=False,
    )


def active_players(payload):
    return payload.get("players", [])


# ---------------------------------------------------------------------------
# 환경변수 · 비밀번호 파일
# ---------------------------------------------------------------------------
def test_env_settings_defaults_and_overrides():
    assert web_dashboard.resolve_dashboard_enabled({}) is True
    assert web_dashboard.resolve_dashboard_enabled({"WEB_DASHBOARD_ENABLED": ""}) is True
    assert web_dashboard.resolve_dashboard_enabled({"WEB_DASHBOARD_ENABLED": "1"}) is True
    for value in ("0", "false", "OFF", "no", "꺼짐"):
        assert web_dashboard.resolve_dashboard_enabled({"WEB_DASHBOARD_ENABLED": value}) is False

    assert web_dashboard.resolve_dashboard_host({}) == "127.0.0.1"
    assert web_dashboard.resolve_dashboard_host({"WEB_DASHBOARD_HOST": "  "}) == "127.0.0.1"
    assert web_dashboard.resolve_dashboard_host({"WEB_DASHBOARD_HOST": "0.0.0.0"}) == "0.0.0.0"

    assert web_dashboard.resolve_dashboard_port({}) == 8080
    assert web_dashboard.resolve_dashboard_port({"WEB_DASHBOARD_PORT": "9090"}) == 9090
    assert web_dashboard.resolve_dashboard_port({"WEB_DASHBOARD_PORT": "abc"}) == 8080
    assert web_dashboard.resolve_dashboard_port({"WEB_DASHBOARD_PORT": "70000"}) == 8080
    assert web_dashboard.resolve_dashboard_port({"WEB_DASHBOARD_PORT": "0"}) == 8080


def test_dashboard_secret_file_is_generated_saved_and_reused(tmp_path):
    path = tmp_path / ".dashboard_secret"
    assert web_dashboard.resolve_dashboard_secret_path(str(tmp_path)) == str(path)

    password, created, from_env = web_dashboard.load_or_create_dashboard_secret(
        str(path), environ={}
    )
    assert created is True
    assert from_env is False
    assert len(password) >= 16
    assert path.read_text(encoding="utf-8").strip() == password
    assert (path.stat().st_mode & 0o777) == 0o600

    # 다시 부르면 같은 비밀번호를 재사용하고 새로 만들지 않는다
    again, created_again, from_env_again = web_dashboard.load_or_create_dashboard_secret(
        str(path), environ={}
    )
    assert again == password
    assert created_again is False
    assert from_env_again is False

    # .dashboard_secret 파일 내용을 바꾸면 자동 생성 비밀번호 대신 그 값을 쓴다
    path.write_text("  edited-secret-pw  \n", encoding="utf-8")
    edited, edited_created, edited_from_env = web_dashboard.load_or_create_dashboard_secret(
        str(path), environ={}
    )
    assert edited == "edited-secret-pw"
    assert edited_created is False
    assert edited_from_env is False

    # WEB_DASHBOARD_PASSWORD 가 있으면 파일보다 우선한다
    env_password, env_created, env_used = web_dashboard.load_or_create_dashboard_secret(
        str(path), environ={"WEB_DASHBOARD_PASSWORD": "my-own-password"}
    )
    assert env_password == "my-own-password"
    assert env_created is False
    assert env_used is True
    assert path.read_text(encoding="utf-8").strip() == "edited-secret-pw"

    # DASHBOARD_PASSWORD 가 가장 우선한다
    top_password, top_created, top_from_env = web_dashboard.load_or_create_dashboard_secret(
        str(path),
        environ={
            "DASHBOARD_PASSWORD": CUSTOM_ENV_PASSWORD,
            "WEB_DASHBOARD_PASSWORD": "my-own-password",
        },
    )
    assert top_password == CUSTOM_ENV_PASSWORD
    assert top_created is False
    assert top_from_env is True

    # 새로 만든 랜덤 비밀번호는 매번 달라야 한다
    other_path = tmp_path / "other" / ".dashboard_secret"
    other_path.parent.mkdir()
    other, other_created, _ = web_dashboard.load_or_create_dashboard_secret(
        str(other_path), environ={}
    )
    assert other_created is True
    assert other != password


def test_custom_env_password_and_edited_secret_file_authenticate(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)

    # 1) DASHBOARD_PASSWORD 환경변수가 자동 생성 비밀번호를 대신한다
    server = make_server(bot, tmp_path, password=None, environ={"DASHBOARD_PASSWORD": CUSTOM_ENV_PASSWORD})
    secret_path = tmp_path / ".dashboard_secret"
    if secret_path.exists():
        secret_path.unlink()

    async def env_scenario():
        app = server.create_app()
        async with TestClient(TestServer(app)) as client:
            assert (await do_login(client, "wrong-pw")).status == 401
            assert (await do_login(client, CUSTOM_ENV_PASSWORD)).status == 303
            payload = await (await client.get("/api/status")).json()
            assert payload["authenticated"] is True
        # 환경변수가 있으면 .dashboard_secret 을 새로 만들지 않는다
        assert not secret_path.exists()

    asyncio.run(env_scenario())

    # 2) .dashboard_secret 파일을 고쳐 쓰면 그 값이 비밀번호가 된다
    secret_path.write_text("user-edited-secret\n", encoding="utf-8")
    server2 = make_server(bot, tmp_path, password=None, environ={})

    async def file_scenario():
        app = server2.create_app()
        async with TestClient(TestServer(app)) as client:
            assert (await do_login(client, "user-edited-secret")).status == 303
            assert (await client.get("/api/status")).status == 200
            payload = await (await client.get("/api/status")).json()
            assert payload["authenticated"] is True

    asyncio.run(file_scenario())

    # 3) 파일도 환경변수도 없으면 랜덤 비밀번호를 만들어 저장한다
    auto_path = tmp_path / "auto" / ".dashboard_secret"
    auto_path.parent.mkdir()
    auto_pw, created, from_env = web_dashboard.load_or_create_dashboard_secret(
        str(auto_path), environ={}
    )
    assert created is True and from_env is False and auto_pw
    assert auto_path.read_text(encoding="utf-8").strip() == auto_pw


def test_password_check_uses_constant_time_compare(monkeypatch):
    calls = []
    real_compare = hmac.compare_digest

    def spy(a, b):
        calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(web_dashboard.hmac, "compare_digest", spy)
    assert web_dashboard.verify_password("pw", "pw") is True
    assert web_dashboard.verify_password("wrong", "pw") is False
    assert web_dashboard.verify_password(None, "pw") is False
    assert web_dashboard.verify_password("", "pw") is False
    assert web_dashboard.verify_password("pw", "") is False
    # 빈 문자열도 compare_digest 로 비교한다 (None·빈 기대값만 바로 거절)
    assert len(calls) == 3


def test_session_token_roundtrip_expiry_and_tampering():
    now = 1_800_000_000.0
    token = web_dashboard.create_session_token(SECRET_PASSWORD, now=now)
    assert web_dashboard.verify_session_token(token, SECRET_PASSWORD, now=now) is True
    assert (
        web_dashboard.verify_session_token(token, SECRET_PASSWORD, now=now + 10) is True
    )
    assert (
        web_dashboard.verify_session_token(
            token, SECRET_PASSWORD, now=now + web_dashboard.SESSION_TTL_SECONDS + 1
        )
        is False
    )
    assert web_dashboard.verify_session_token(token, "other-secret", now=now) is False

    expiry, _, signature = token.partition(".")
    assert (
        web_dashboard.verify_session_token(
            f"{int(expiry) + 60}.{signature}", SECRET_PASSWORD, now=now
        )
        is False
    )
    assert (
        web_dashboard.verify_session_token(
            f"{expiry}.{'0' * len(signature)}", SECRET_PASSWORD, now=now
        )
        is False
    )
    assert web_dashboard.verify_session_token("garbage", SECRET_PASSWORD, now=now) is False
    assert web_dashboard.verify_session_token(None, SECRET_PASSWORD, now=now) is False
    assert web_dashboard.verify_session_token(token, "", now=now) is False

    fresh = web_dashboard.create_session_token(SECRET_PASSWORD)
    fresh_expiry = int(fresh.partition(".")[0])
    assert 0 < fresh_expiry - int(time.time()) <= web_dashboard.SESSION_TTL_SECONDS


# ---------------------------------------------------------------------------
# 인증 · 페이지 (3탭 분리: 공개 뮤직 · 공개 상태 · 비밀번호 관리)
# ---------------------------------------------------------------------------
def test_public_dashboard_and_status_work_without_login(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "777,888")
    monkeypatch.setattr(bot_module, "TOKEN", SECRET_TOKEN_SENTINEL)
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    Path(bot.update_allowed_users_path).write_text(
        json.dumps({"allowed_user_ids": [555444333222111000]}), encoding="utf-8"
    )
    bot.last_offline_at = 1_800_000_000.0
    bot.last_downtime_seconds = 192.0
    hardware_reads = []

    def forbidden_reader(name):
        def _reader(*args, **kwargs):
            hardware_reads.append(name)
            raise AssertionError(f"비인증 상태 응답이 {name} 을 읽으면 안 된다")

        return _reader

    monkeypatch.setattr(bot_module, "read_meminfo", forbidden_reader("meminfo"))
    monkeypatch.setattr(bot_module, "read_disk_usage", forbidden_reader("disk"))
    # Bot UI 13.4: 비인증 응답에는 배터리 15% 이하 경고 불리언만 — 용량·온도·충전 상태 같은 세부는 내보내지 않는다
    monkeypatch.setattr(bot_module, "read_battery_status", lambda *a, **k: {"capacity": 12, "status": "discharging"})
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # Bot UI 14.1: HTTP 경로는 캐시된 하드웨어만 읽는다 — 테스트 리더(즉시 응답)로 배터리 캐시만 데운다
        web_dashboard.refresh_hardware_cache_now(bot_module, keys=("battery",))
        # GET / → 로그인으로 튕기지 않고 공개 대시보드를 바로 보여 준다
        resp = await client.get("/", allow_redirects=False)
        assert resp.status == 200
        assert resp.content_type == "text/html"
        assert "no-store" in resp.headers["Cache-Control"]
        page = await resp.text()
        assert "Bot UI" in page
        assert "v17.4" in page
        assert "Web Controller" in page
        assert "접속 서버" in page
        assert "음성 채널 선택" in page
        assert "채널 입장" in page
        assert "노래 제목, 아티스트 또는 YouTube URL 검색..." in page
        assert "NOW PLAYING" in page
        for label in (
            "뮤직 대시보드",
            "상태",
            "관리 페이지",
            "검색",
            "검색 결과",
            "닫기",
            "+ 추가",
            "대기열",
            "나가기",
            "가동일수",
            "가동시간",
            "핑",
            "온라인",
            "1.5초",
            "재생 중",
            "일시정지",
            "스킵",
            "viewport",
            "모바일 탭",
            "mini-player",
            "now-sheet",
            "mobile-tabbar",
            "guild-select-m",
            "safe-area-inset-bottom",
            "@media (max-width: 640px)",
            "@media (max-width: 1024px)",
            "overflow-x: hidden",
        ):
            assert label in page, label
        # 공개 상태 탭은 가동일수·가동시간·핑만 — 관리 페이지 하드웨어/제어는 아직 없다
        assert "가동일수" in page and "가동시간" in page and "핑" in page
        # 비로그인 관리 페이지는 비밀번호 로그인 게이트만 보여 준다
        assert page.count("관리자 비밀번호를 입력하세요") == 1
        assert 'class="gate-form"' in page
        assert 'action="/login"' in page
        assert 'name="password"' in page
        # 공개 화면에는 관리자 전용 카드·제어와 비밀값이 없다
        for hidden in (
            "RAM",
            "저장공간",
            "battery-card",
            "battery-main",
            "ram-main",
            "disk-main",
            "shutdown-text",
            "confirm-box",
            "restart-btn",
            "update-btn",
            "봇 재시작",
            "업데이트 허용 사용자",
            "allowed-users",
            "관리자 로그인",
            SECRET_PASSWORD,
            SECRET_TOKEN_SENTINEL,
        ):
            assert hidden not in page, hidden
        # Bot UI 13.4: 배터리 15% 이하 경고 알약은 공개 화면에도 있지만 기본은 hidden (관리자 배터리 카드와는 별개)
        assert 'id="battery-warning"' in page and 'id="battery-warning" role="status" aria-live="polite" hidden' in page
        assert "🪫 서버 배터리 잔량이 15% 이하입니다" in page
        # Bot UI 12.1: ⚙️ 설정 모달의 로그아웃 버튼은 로그인 전에는 숨겨져 있다
        assert 'id="settings-logout-btn" hidden' in page
        assert "confirm(" not in page
        assert "<script src" not in page
        # Bot UI 13.1: Pretendard 글꼴 CDN(jsdelivr) 링크 하나만 허용하고 다른 외부 URL 은 없다
        assert page.count("https://cdn.jsdelivr.net") == 2
        without_pretendard = page.replace(
            "https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css",
            "",
        ).replace("https://cdn.jsdelivr.net", "")
        assert "http://" not in without_pretendard and "https://" not in without_pretendard

        # GET /api/status → 200, 공개 필드만 내려 준다 (뮤직 + 공개 상태)
        status_resp = await client.get("/api/status")
        assert status_resp.status == 200
        assert status_resp.content_type == "application/json"
        raw_text = await status_resp.text()
        payload = json.loads(raw_text)
        assert payload["ok"] is True
        assert payload["authenticated"] is False
        assert payload["version"] == "Bot UI 17.4"
        assert payload["ping_ms"] == 42
        assert payload["ping_text"] == "42 ms"
        assert payload["uptime_seconds"] >= 3725
        assert 1 <= payload["uptime_days"] <= 2  # 세션 시작일 기준 포괄 일차
        assert payload["cumulative_uptime_seconds"] == payload["uptime_seconds"]
        assert payload["first_started_at"] == payload["started_at"]
        assert payload["first_started_at_text"] == payload["started_at_text"]
        assert payload["uptime_text"].startswith("1시간 2분")
        assert abs(payload["started_at"] - (time.time() - 3725)) < 10
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", payload["started_at_text"])
        assert payload["guild_count"] == 1
        assert payload["connected_voice_count"] == 1
        assert payload["playing_count"] == 1

        # 서버 · 음성 채널 선택 정보
        assert payload["guilds"] == [{"id": str(guild.id), "name": "춘천 서버"}]
        assert payload["selected_guild_id"] == str(guild.id)
        assert payload["voice_channels"] == [
            {"id": "901", "name": "노래방"},
            {"id": "902", "name": "게임방"},
        ]

        # 선택한 서버의 재생 상태(뮤직 대시보드 · 하단 플레이어 바)
        player = payload["player"]
        assert player["guild_id"] == str(guild.id)
        assert player["connected"] is True
        assert player["channel_id"] == "901"
        assert player["channel_name"] == "노래방"
        assert player["is_playing"] is True
        assert player["is_paused"] is False
        assert player["repeat"] == "off"
        assert player["repeat_label"] == "꺼짐"
        assert player["volume"] == 72
        current = player["current"]
        assert current["title"] == "아이유 - 좋은날"
        assert current["uploader"] == "아이유"
        assert current["requester"] == "성빈"
        assert current["duration_seconds"] == 182.0
        assert current["duration_text"] == "3:02"
        assert current["thumbnail"] == "https://i.ytimg.com/vi/goodday/hq.jpg"
        assert 40 <= player["position_seconds"] <= 60
        assert player["queue_count"] == 7
        assert len(player["queue"]) == 7
        assert player["queue"][0]["title"] == "대기곡 1"
        assert player["queue"][0]["requester"] == "성빈"

        assert len(payload["players"]) == 1
        legacy = payload["players"][0]
        assert legacy["guild_id"] == str(guild.id)
        assert legacy["now_playing"] == "아이유 - 좋은날"
        assert legacy["queue_count"] == 7
        assert legacy["queue_preview"] == [f"대기곡 {i}" for i in range(1, 6)]

        # Bot UI 13.4: 배터리 15% 이하 · 충전 아님 → 안전한 불리언만 공개. 잔량 %·하드웨어 세부는 없다
        assert payload["low_battery_warning"] is True
        # 배터리·RAM·저장공간·이전 꺼짐·허용 사용자 등 관리 페이지 필드는 아예 없다
        for key in (
            "battery",
            "ram",
            "disk",
            "last_shutdown_text",
            "allowed_users",
            "low_battery_pct",
        ):
            assert key not in payload, key
        for secret_text in (
            "allowed_users",
            "last_shutdown",
            "DISCORD_TOKEN",
            SECRET_PASSWORD,
            SECRET_TOKEN_SENTINEL,
            "temp_c",
            "capacity",
            "discharging",
        ):
            assert secret_text not in raw_text, secret_text
        # 비인증 응답은 RAM·저장공간을 읽지 않는다 (배터리는 경고 불리언용으로만 읽는다)
        assert hardware_reads == []

        # 로그인 페이지는 남아 있고, 틀린 비밀번호는 401
        login_page = await client.get("/login")
        assert login_page.status == 200
        text = await login_page.text()
        assert "Bot UI 대시보드" in text
        assert 'name="password"' in text
        assert 'action="/login"' in text
        assert 'href="/"' in text  # 공개 대시보드로 돌아가기
        assert "DASHBOARD_PASSWORD" in text
        assert SECRET_PASSWORD not in text

        wrong = await do_login(client, "wrong-password")
        assert wrong.status == 401
        wrong_text = await wrong.text()
        assert "비밀번호가 맞지 않아요" in wrong_text
        assert SECRET_PASSWORD not in wrong_text
        still = await client.get("/api/status")
        assert still.status == 200
        assert (await still.json())["authenticated"] is False

    run_with_client(server, scenario)


def test_login_unlocks_admin_page_and_hides_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("UPDATE_ALLOWED_IDS", "777,888")
    monkeypatch.setattr(bot_module, "TOKEN", SECRET_TOKEN_SENTINEL)
    monkeypatch.setattr(bot_module, "BOT_OWNER_ID", 0)
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    Path(bot.update_allowed_users_path).write_text(
        json.dumps({"allowed_user_ids": [555444333222111000]}), encoding="utf-8"
    )
    monkeypatch.setattr(bot_module, "read_meminfo", lambda *a, **k: (8 * GIB, 3 * GIB))
    monkeypatch.setattr(
        bot_module,
        "read_disk_usage",
        lambda *a, **k: types.SimpleNamespace(
            total=64 * GIB, used=50 * GIB, free=14 * GIB
        ),
    )
    monkeypatch.setattr(
        bot_module,
        "read_battery_status",
        lambda *a, **k: {"capacity": 12, "status": "discharging", "temp_c": 35.5},
    )
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # Bot UI 14.1: HTTP 경로는 캐시된 하드웨어만 읽는다 — 테스트 리더로 캐시를 먼저 채운다
        web_dashboard.refresh_hardware_cache_now(bot_module)
        login = await do_login(client)
        assert login.status == 303
        assert login.headers["Location"] == "/"
        set_cookie = login.headers.get("Set-Cookie", "")
        assert web_dashboard.SESSION_COOKIE_NAME in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Lax" in set_cookie
        assert "Path=/" in set_cookie
        assert f"Max-Age={web_dashboard.SESSION_TTL_SECONDS}" in set_cookie
        assert "Secure" not in set_cookie  # 평문 HTTP 로컬 접속

        # 이미 로그인했으면 /login 은 / 로 보낸다
        login_again = await client.get("/login", allow_redirects=False)
        assert login_again.status == 302
        assert login_again.headers["Location"] == "/"

        status_resp = await client.get("/api/status")
        assert status_resp.status == 200
        assert status_resp.content_type == "application/json"
        raw_text = await status_resp.text()
        payload = json.loads(raw_text)

        assert payload["ok"] is True
        assert payload["authenticated"] is True
        assert payload["version"] == "Bot UI 17.4"
        assert payload["ping_ms"] == 42
        assert payload["ping_text"] == "42 ms"
        assert payload["uptime_seconds"] >= 3725
        assert payload["started_at_text"]
        assert payload["last_shutdown_text"] == "기록 없음 (첫 실행)"
        assert payload["guild_count"] == 1
        assert payload["connected_voice_count"] == 1
        assert payload["playing_count"] == 1

        # RAM · 저장공간 · 배터리(15% 미만·충전 아님 → low)
        ram = payload["ram"]
        assert ram["available"] is True
        assert ram["total_bytes"] == 8 * GIB
        assert ram["used_bytes"] == 5 * GIB
        assert ram["percent"] == round(5 / 8 * 100)
        assert "GB" in ram["text"]
        disk = payload["disk"]
        assert disk["available"] is True
        assert disk["free_gb"] == 14.0
        assert disk["total_gb"] == 64.0
        assert disk["used_percent"] == round(50 / 64 * 100)
        battery = payload["battery"]
        assert battery["available"] is True
        assert battery["capacity"] == 12
        assert battery["status"] == "discharging"
        assert battery["status_label"] == "사용 중"
        assert battery["temp_c"] == 35.5
        assert battery["charging"] is False
        assert battery["low"] is True

        # 재생 중인 서버 (대기열 미리보기는 최대 5곡)
        assert len(payload["players"]) == 1
        player = payload["players"][0]
        assert player["guild_id"] == str(guild.id)
        assert player["guild_name"] == "춘천 서버"
        assert player["channel_name"] == "노래방"
        assert player["now_playing"] == "아이유 - 좋은날"
        assert player["is_paused"] is False
        assert player["is_playing"] is True
        assert player["queue_count"] == 7
        assert player["queue_preview"] == [f"대기곡 {i}" for i in range(1, 6)]

        # 공통 허용 사용자 = 주인 + 파일 + 환경변수 (Bot UI 14.0: {id, name, is_owner} 객체)
        expected_allowed = [
            {
                "id": str(uid),
                "name": str(uid),  # DummyBot 은 Discord 사용자를 찾을 수 없어 ID 폴백
                "is_owner": uid == 111222333444555666,
            }
            for uid in sorted([111222333444555666, 555444333222111000, 777, 888])
        ]
        assert payload["allowed_users"] == expected_allowed

        # 비밀값은 응답 어디에도 없다
        assert SECRET_PASSWORD not in raw_text
        assert SECRET_TOKEN_SENTINEL not in raw_text
        assert "DISCORD_TOKEN" not in raw_text
        assert "cookie" not in payload

        # 대시보드 HTML (관리자 로그인 상태 → 관리 페이지 포함 전체 화면)
        page_resp = await client.get("/")
        assert page_resp.status == 200
        page = await page_resp.text()
        assert "Bot UI" in page and "v17.4" in page
        assert SECRET_PASSWORD not in page
        assert SECRET_TOKEN_SENTINEL not in page
        for label in (
            "배터리",
            "RAM",
            "저장공간",
            "이전 꺼짐",
            "shutdown-text",
            "디스코드 웹소켓 지연",
            "가동일수",
            "가동시간",
            "핑",
            "업데이트 허용 사용자",
            "allowed-users",
            "봇 재시작",
            "업데이트",
            "로그아웃",
            "관리자",
            "admin-badge",
            "1.5초",
            "confirm-box",
            "confirm-yes",
            "confirm-no",
            "viewport",
            "mobile-tabbar",
            "mini-player",
            "now-sheet",
        ):
            assert label in page, label
        # 관리자 화면에는 잠금 안내·비밀번호 게이트가 없다
        assert "관리자 로그인" not in page
        assert "관리자 비밀번호를 입력하세요" not in page
        assert 'class="gate-form"' not in page
        # confirm() 팝업을 쓰지 않고, 외부 스크립트가 없다 (Bot UI 13.1: Pretendard 글꼴 CDN 링크만 허용)
        assert "window.confirm" not in page
        assert "confirm(" not in page
        assert "<script src" not in page
        without_pretendard = page.replace(
            "https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css",
            "",
        ).replace("https://cdn.jsdelivr.net", "")
        assert "cdn." not in without_pretendard.lower()
        assert "http://" not in without_pretendard and "https://" not in without_pretendard

    run_with_client(server, scenario)


def test_secure_cookie_flag_when_forwarded_proto_is_https(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await do_login(client, headers={"X-Forwarded-Proto": "https"})
        assert resp.status == 303
        set_cookie = resp.headers.get("Set-Cookie", "")
        assert "Secure" in set_cookie
        assert "HttpOnly" in set_cookie

    run_with_client(server, scenario)


def test_logout_clears_session_cookie(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        assert (await client.get("/api/status")).status == 200

        logout = await client.post("/logout", allow_redirects=False)
        assert logout.status == 303
        assert logout.headers["Location"] == "/login"
        assert "Max-Age=0" in logout.headers.get("Set-Cookie", "")

        # 로그아웃 뒤에는 공개 응답만 내려오고, 첫 화면도 공개 대시보드로 돌아간다
        status_resp = await client.get("/api/status")
        assert status_resp.status == 200
        payload = await status_resp.json()
        assert payload["authenticated"] is False
        for key in ("battery", "ram", "disk", "last_shutdown_text", "allowed_users"):
            assert key not in payload
        home = await client.get("/", allow_redirects=False)
        assert home.status == 200
        page = await home.text()
        assert "관리자 비밀번호를 입력하세요" in page
        assert 'id="settings-logout-btn" hidden' in page

    run_with_client(server, scenario)


# ---------------------------------------------------------------------------
# 상태 스냅샷 단위 테스트
# ---------------------------------------------------------------------------
def test_battery_payload_low_flag_and_fallback():
    low = web_dashboard.build_battery_payload(
        {"capacity": 12, "status": "discharging", "temp_c": 35.5}
    )
    assert low == {
        "available": True,
        "text": "12% (사용 중) · 35.5°C",
        "capacity": 12,
        "status": "discharging",
        "status_label": "사용 중",
        "temp_c": 35.5,
        "charging": False,
        "low": True,
    }

    charging_low = web_dashboard.build_battery_payload(
        {"capacity": 12, "status": "charging"}
    )
    assert charging_low["charging"] is True
    assert charging_low["low"] is False
    assert charging_low["status_label"] == "충전 중"

    healthy = web_dashboard.build_battery_payload(
        {"capacity": 80, "status": "discharging"}
    )
    assert healthy["low"] is False

    for empty in (None, {}, {"status": "discharging"}):
        fallback = web_dashboard.build_battery_payload(empty)
        assert fallback["available"] is False
        assert fallback["capacity"] is None
        assert fallback["low"] is False


def test_status_payload_fallbacks_when_hardware_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, "read_meminfo", lambda *a, **k: None)
    monkeypatch.setattr(bot_module, "read_disk_usage", lambda *a, **k: None)
    monkeypatch.setattr(bot_module, "read_battery_status", lambda *a, **k: {})
    bot = DummyBot(tmp_path, latency=float("nan"))
    bot.last_offline_at = 1_800_000_000.0
    bot.last_downtime_seconds = 192.0

    payload = web_dashboard.build_status_payload(bot)
    assert payload["authenticated"] is True
    assert payload["ping_ms"] is None
    assert payload["ping_text"] == "측정 중"
    assert payload["ram"]["available"] is False
    assert payload["disk"]["available"] is False
    assert payload["battery"]["available"] is False
    assert payload["players"] == []
    assert payload["connected_voice_count"] == 0
    assert payload["playing_count"] == 0
    assert payload["guild_count"] == 0
    assert payload["player"]["connected"] is False
    assert payload["player"]["current"] is None
    expected_shutdown = (
        f"{bot_module.format_kst_timestamp(1_800_000_000.0)} (3분 12초 동안 꺼짐)"
    )
    assert payload["last_shutdown_text"] == expected_shutdown


def test_status_payload_paused_player_counts_as_playing(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path, queue_size=2)
    vc.paused = True
    vc.playing = False
    payload = web_dashboard.build_status_payload(bot)
    assert payload["playing_count"] == 1
    assert payload["connected_voice_count"] == 1
    player = payload["players"][0]
    assert player["is_paused"] is True
    assert player["is_playing"] is False
    assert player["queue_count"] == 2
    assert player["queue_preview"] == ["대기곡 1", "대기곡 2"]
    assert payload["player"]["is_paused"] is True
    assert payload["player"]["is_playing"] is False


def test_public_status_payload_keeps_status_tab_values_and_omits_admin_fields(
    tmp_path, monkeypatch
):
    reads = []

    def boom(name):
        def _reader(*args, **kwargs):
            reads.append(name)
            raise AssertionError(name)

        return _reader

    monkeypatch.setattr(bot_module, "read_meminfo", boom("meminfo"))
    monkeypatch.setattr(bot_module, "read_disk_usage", boom("disk"))
    # Bot UI 13.4: 공개 상태도 배터리 15% 이하 경고 불리언을 위해 배터리만 읽는다 (정상 잔량 → 경고 없음)
    monkeypatch.setattr(bot_module, "read_battery_status", lambda *a, **k: {"capacity": 80, "status": "discharging"})
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)

    payload = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload["low_battery_warning"] is False
    assert "low_battery_pct" not in payload
    assert payload["authenticated"] is False
    assert payload["version"] == "Bot UI 17.4"
    assert payload["playing_count"] == 1
    # 공개 상태 탭(가동일수·가동시간·핑)에 필요한 값은 내려온다
    assert payload["ping_ms"] == 42
    assert payload["uptime_seconds"] >= 3725
    assert 1 <= payload["uptime_days"] <= 2
    assert payload["cumulative_uptime_seconds"] == payload["uptime_seconds"]
    assert isinstance(payload["started_at"], int)
    assert payload["started_at_text"]
    # 관리 페이지 전용 필드는 없다
    assert web_dashboard.ADMIN_STATUS_FIELDS == (
        "battery",
        "ram",
        "disk",
        "last_shutdown_text",
        "allowed_users",
    )
    for key in web_dashboard.ADMIN_STATUS_FIELDS:
        assert key not in payload
    assert reads == []


def test_guild_switching_returns_selected_guild_channels_and_player(tmp_path):
    guild_a, ch_a1, ch_a2, vc_a = make_guild_with_channels(1001, name="서버 A")
    guild_b, ch_b1, ch_b2, _vc_b = make_guild_with_channels(2002, name="서버 B", connected=False, channel_id=2003)
    bot = DummyBot(tmp_path, guilds=[guild_a, guild_b])
    state_a = bot_module.GuildState(guild_a.id)
    state_a.current = make_track("A 노래")
    bot.states[guild_a.id] = state_a
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 기본(guild_id 없음)은 첫 번째 서버
        data = await (await client.get("/api/status")).json()
        assert data["selected_guild_id"] == "1001"
        assert data["player"]["guild_id"] == "1001"
        assert data["player"]["current"]["title"] == "A 노래"
        assert [c["name"] for c in data["voice_channels"]] == ["노래방", "게임방"]
        assert data["guilds"] == [
            {"id": "1001", "name": "서버 A"},
            {"id": "2002", "name": "서버 B"},
        ]

        # guild_id=2002 로 바꾸면 그 서버의 음성 채널·재생 상태가 내려온다
        data_b = await (await client.get("/api/status?guild_id=2002")).json()
        assert data_b["selected_guild_id"] == "2002"
        assert data_b["player"]["guild_id"] == "2002"
        assert data_b["player"]["connected"] is False
        assert data_b["player"]["current"] is None
        assert [c["id"] for c in data_b["voice_channels"]] == ["2003", "2004"]
        assert data_b["player"]["volume"] == 100

        # 알 수 없는 guild_id 는 첫 번째 서버로 폴백한다
        fallback = await (await client.get("/api/status?guild_id=999999")).json()
        assert fallback["selected_guild_id"] == "1001"

        # 잘못된 guild_id 문자열도 첫 번째 서버로 폴백
        bad = await (await client.get("/api/status?guild_id=abc")).json()
        assert bad["selected_guild_id"] == "1001"

        # 서버를 바꿔 제어하면 그 서버에만 적용된다
        toggle = await client.post(
            "/api/action", json={"action": "toggle_pause", "guild_id": "1001"}
        )
        assert toggle.status == 200
        assert vc_a.paused is True
        # B 서버는 연결돼 있지 않아 409
        not_connected = await client.post(
            "/api/action", json={"action": "toggle_pause", "guild_id": "2002"}
        )
        assert not_connected.status == 409

    run_with_client(server, scenario)


# ---------------------------------------------------------------------------
# 제어 API — 공개 음악 액션
# ---------------------------------------------------------------------------
def test_public_guild_actions_allowed_without_login(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 로그인 없이 일시정지 → 재개 → 스킵 → 나가기
        paused = await client.post(
            "/api/action",
            json={"action": "toggle_pause", "guild_id": str(guild.id)},
        )
        assert paused.status == 200
        assert (await paused.json())["paused"] is True
        assert vc.paused is True

        resumed = await client.post(
            "/api/action",
            json={"action": "toggle_pause", "guild_id": str(guild.id)},
        )
        assert resumed.status == 200
        assert (await resumed.json())["paused"] is False

        skipped = await client.post(
            "/api/action", json={"action": "skip", "guild_id": str(guild.id)}
        )
        assert skipped.status == 200
        assert (await skipped.json())["ok"] is True
        assert state.skip_requested is True

        # 음성 채널에 연결·재생 중이 아니면 공개여도 409
        no_play = await client.post(
            "/api/action", json={"action": "skip", "guild_id": str(guild.id)}
        )
        assert no_play.status == 409

        # 없는 서버는 404
        unknown_guild = await client.post(
            "/api/action", json={"action": "leave", "guild_id": "424242"}
        )
        assert unknown_guild.status == 404

        leave = await client.post(
            "/api/action", json={"action": "leave", "guild_id": str(guild.id)}
        )
        assert leave.status == 200
        assert (await leave.json())["ok"] is True
        assert vc.connected is False
        assert guild.voice_client is None

        # 이미 나간 뒤에는 409
        again = await client.post(
            "/api/action", json={"action": "toggle_pause", "guild_id": str(guild.id)}
        )
        assert again.status == 409

    run_with_client(server, scenario)


def test_public_join_action_connects_and_moves_between_channels(tmp_path):
    guild, ch_a, ch_b, _vc = make_guild_with_channels(7001, connected=False)
    bot = DummyBot(tmp_path, guilds=[guild])
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 채널 ID 누락 → 400
        missing = await client.post(
            "/api/action", json={"action": "join", "guild_id": "7001"}
        )
        assert missing.status == 400
        assert "음성 채널" in (await missing.json())["error"]

        # 없는 채널 → 404
        unknown = await client.post(
            "/api/action",
            json={"action": "join", "guild_id": "7001", "channel_id": "999999"},
        )
        assert unknown.status == 404

        # 연결 안 돼 있으면 선택한 음성 채널로 연결한다
        joined = await client.post(
            "/api/action",
            json={"action": "join", "guild_id": "7001", "channel_id": "901"},
        )
        assert joined.status == 200
        body = await joined.json()
        assert body["ok"] is True
        assert body["channel_id"] == "901"
        assert "노래방" in body["message"]
        assert ch_a.connect_calls == [
            {"timeout": 25.0, "reconnect": True, "self_deaf": True}
        ]
        assert guild.voice_client is not None
        assert guild.voice_client.channel.id == 901

        # 이미 같은 채널이면 연결을 다시 하지 않는다
        again = await client.post(
            "/api/action",
            json={"action": "join", "guild_id": "7001", "channel_id": "901"},
        )
        assert again.status == 200
        assert "이미" in (await again.json())["message"]
        assert len(ch_a.connect_calls) == 1

        # 다른 채널을 고르면 move_to 로 이동한다
        moved = await client.post(
            "/api/action",
            json={"action": "join", "guild_id": "7001", "channel_id": "902"},
        )
        assert moved.status == 200
        assert "게임방" in (await moved.json())["message"]
        assert guild.voice_client.channel.id == 902
        assert ("move_to", "게임방") in guild.voice_client.calls

        # 상태에도 연결된 채널이 반영된다
        data = await (await client.get("/api/status?guild_id=7001")).json()
        assert data["player"]["connected"] is True
        assert data["player"]["channel_id"] == "902"
        assert data["player"]["channel_name"] == "게임방"

    run_with_client(server, scenario)


def test_public_join_reports_permission_and_connect_errors(tmp_path):
    guild, ch_a, _ch_b, _vc = make_guild_with_channels(7101, connected=False)
    ch_a.permissions = types.SimpleNamespace(connect=False, speak=True)
    bot = DummyBot(tmp_path, guilds=[guild])
    server = make_server(bot, tmp_path)

    async def scenario(client):
        denied = await client.post(
            "/api/action",
            json={"action": "join", "guild_id": "7101", "channel_id": "901"},
        )
        assert denied.status == 403
        assert "권한" in (await denied.json())["error"]
        assert ch_a.connect_calls == []

        # 권한이 있으면 연결을 시도하고 실패를 502 로 알려 준다
        ch_a.permissions = types.SimpleNamespace(connect=True, speak=True)
        ch_a.connect_error = RuntimeError("connection failed")
        failed = await client.post(
            "/api/action",
            json={"action": "join", "guild_id": "7101", "channel_id": "901"},
        )
        assert failed.status == 502
        assert "연결하지 못했어요" in (await failed.json())["error"]

    run_with_client(server, scenario)


def test_public_loop_and_repeat_actions(tmp_path):
    bot, guild, _vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 반복 모드 순환: off → one → all → off
        first = await client.post(
            "/api/action", json={"action": "loop", "guild_id": str(guild.id)}
        )
        assert first.status == 200
        body = await first.json()
        assert body["repeat"] == "one"
        assert body["repeat_label"] == "한 곡 🔂"
        assert state.repeat == bot_module.RepeatMode.ONE

        second = await client.post(
            "/api/action", json={"action": "repeat", "guild_id": str(guild.id)}
        )
        assert (await second.json())["repeat"] == "all"
        assert state.repeat == bot_module.RepeatMode.ALL

        third = await client.post(
            "/api/action", json={"action": "loop", "guild_id": str(guild.id)}
        )
        assert (await third.json())["repeat"] == "off"
        assert state.repeat == bot_module.RepeatMode.OFF

        # 모드를 직접 지정할 수도 있다 (별칭 repeat 포함)
        explicit = await client.post(
            "/api/action",
            json={"action": "repeat", "guild_id": str(guild.id), "mode": "한곡"},
        )
        assert explicit.status == 200
        assert state.repeat == bot_module.RepeatMode.ONE

        bad = await client.post(
            "/api/action",
            json={"action": "loop", "guild_id": str(guild.id), "mode": "무한"},
        )
        assert bad.status == 400

        # 상태에도 반영된다
        data = await (await client.get("/api/status")).json()
        assert data["player"]["repeat"] == "one"
        assert data["player"]["repeat_label"] == "한 곡 🔂"

    run_with_client(server, scenario)


def test_public_volume_action(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        set35 = await client.post(
            "/api/action",
            json={"action": "volume", "guild_id": str(guild.id), "level": 35},
        )
        assert set35.status == 200
        body = await set35.json()
        assert body["volume"] == 35
        assert "35%" in body["message"]
        assert state.volume == pytest.approx(0.35)
        assert vc.source.volume == pytest.approx(0.35)

        muted = await client.post(
            "/api/action",
            json={"action": "volume", "guild_id": str(guild.id), "level": "0"},
        )
        assert muted.status == 200
        assert (await muted.json())["volume"] == 0
        assert state.volume == 0.0

        full = await client.post(
            "/api/action",
            json={"action": "volume", "guild_id": str(guild.id), "volume": 100},
        )
        assert (await full.json())["volume"] == 100
        assert state.volume == pytest.approx(1.0)

        for bad_value in (101, -1, "loud", True, None):
            bad = await client.post(
                "/api/action",
                json={"action": "volume", "guild_id": str(guild.id), "level": bad_value},
            )
            assert bad.status == 400, bad_value
            assert "0~100" in (await bad.json())["error"]

        data = await (await client.get("/api/status")).json()
        assert data["player"]["volume"] == 100

    run_with_client(server, scenario)


def test_public_queue_remove_and_clear_actions(tmp_path):
    bot, guild, _vc, state = make_playing_bot(tmp_path, queue_size=4)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 0번째(대기곡 1) 빼기
        removed = await client.post(
            "/api/action",
            json={"action": "queue_remove", "guild_id": str(guild.id), "index": 0},
        )
        assert removed.status == 200
        body = await removed.json()
        assert body["queue_count"] == 3
        assert "대기곡 1" in body["message"]
        assert [t.title for t in state.queue] == ["대기곡 2", "대기곡 3", "대기곡 4"]
        assert len(bot.cleaned_tracks) == 1

        # 범위 밖 인덱스 → 404, 잘못된 인덱스 → 400
        out_of_range = await client.post(
            "/api/action",
            json={"action": "queue_remove", "guild_id": str(guild.id), "index": 99},
        )
        assert out_of_range.status == 404
        bad_index = await client.post(
            "/api/action",
            json={"action": "queue_remove", "guild_id": str(guild.id), "index": "abc"},
        )
        assert bad_index.status == 400

        # 대기열 비우기 (현재 곡은 유지)
        cleared = await client.post(
            "/api/action", json={"action": "queue_clear", "guild_id": str(guild.id)}
        )
        assert cleared.status == 200
        assert (await cleared.json())["queue_count"] == 0
        assert state.queue == bot_module.deque()
        assert state.current is not None
        assert len(bot.cleaned_tracks) == 4  # 아까 1곡 + 남은 3곡

        data = await (await client.get("/api/status")).json()
        assert data["player"]["queue"] == []
        assert data["player"]["queue_count"] == 0

    run_with_client(server, scenario)


# ---------------------------------------------------------------------------
# 검색 API
# ---------------------------------------------------------------------------
def test_search_api_returns_normalized_results(tmp_path):
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)
    bot.search_results = [
        {
            "title": "BIGBANG(빅뱅) - Wonderful [가사/Lyrics]",
            "uploader": "웅키",
            "duration": 213,
            "thumbnail": "https://i.ytimg.com/vi/a/hq.jpg",
            "webpage_url": "https://www.youtube.com/watch?v=a",
            "is_live": False,
        },
        {
            "title": "Wonderful",
            "uploader": "BIGBANG",
            "duration": None,
            "thumbnail": None,
            "webpage_url": "https://www.youtube.com/watch?v=b",
            "is_live": True,
        },
        {"title": "주소 없음"},  # webpage_url 이 없으면 건너뛴다
    ]
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 로그인 없이 GET /api/search
        resp = await client.get("/api/search?q=" + "Wonderful")
        assert resp.status == 200
        payload = await resp.json()
        assert payload["ok"] is True
        assert payload["query"] == "Wonderful"
        assert payload["limit"] == web_dashboard.SEARCH_RESULT_LIMIT == 5
        assert bot.search_calls == [("Wonderful", 5)]
        results = payload["results"]
        assert len(results) == 2
        first = results[0]
        assert first["title"] == "BIGBANG(빅뱅) - Wonderful (가사/Lyrics)"
        assert first["uploader"] == "웅키"
        assert first["duration_seconds"] == 213.0
        assert first["duration_text"] == "3:33"
        assert first["thumbnail"] == "https://i.ytimg.com/vi/a/hq.jpg"
        assert first["webpage_url"] == "https://www.youtube.com/watch?v=a"
        assert first["is_live"] is False
        second = results[1]
        assert second["duration_seconds"] is None
        assert second["duration_text"] == "🔴 LIVE"
        assert second["thumbnail"] is None
        assert second["is_live"] is True

        # POST /api/search (JSON) — query 별칭도 허용
        posted = await client.post("/api/search", json={"query": "아이유"})
        assert posted.status == 200
        assert (await posted.json())["query"] == "아이유"
        assert bot.search_calls[-1] == ("아이유", 5)

        # 공백 검색어 → 400
        blank = await client.get("/api/search?q=%20%20")
        assert blank.status == 400
        assert "검색어" in (await blank.json())["error"]

        # 너무 긴 검색어 → 400
        too_long = await client.get("/api/search?q=" + "a" * 201)
        assert too_long.status == 400

        # Content-Type 이 JSON 이 아니면 415
        wrong_type = await client.post("/api/search", data={"query": "x"})
        assert wrong_type.status == 415

        # 잘못된 JSON → 400
        bad_json = await client.post(
            "/api/search", data="not json", headers={"Content-Type": "application/json"}
        )
        assert bad_json.status == 400

    run_with_client(server, scenario)


def test_search_api_handles_errors(tmp_path, monkeypatch):
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)
    bot.search_error = bot_module.MusicError("검색 실패 예시")
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.get("/api/search?q=test")
        assert resp.status == 502
        body = await resp.json()
        assert body["ok"] is False
        assert "검색하지 못했어요" in body["error"]

    run_with_client(server, scenario)

    # bot.search_tracks 가 없으면 bot 모듈의 flat 검색 동기 함수로 폴백한다
    plain = DummyBot(tmp_path)
    plain.search_tracks = None
    calls = []

    def fake_sync(query, limit=5):
        calls.append((query, limit))
        return [
            {
                "title": "폴백 결과",
                "uploader": "채널",
                "duration": 61,
                "thumbnail": None,
                "webpage_url": "https://www.youtube.com/watch?v=fallback",
            }
        ]

    monkeypatch.setattr(bot_module, "extract_search_results_sync", fake_sync)
    results = asyncio.run(web_dashboard.perform_search(plain, "폴백"))
    assert calls == [("폴백", 5)]
    assert len(results) == 1
    assert results[0]["title"] == "폴백 결과"
    assert results[0]["duration_text"] == "1:01"


# ---------------------------------------------------------------------------
# 곡 담기(추가·재생 시작) API
# ---------------------------------------------------------------------------
def test_add_action_joins_channel_enqueues_and_starts_playback(tmp_path):
    guild, ch_a, _ch_b, _vc = make_guild_with_channels(8001, connected=False)
    bot = DummyBot(tmp_path, guilds=[guild])
    bot.next_tracks = [make_track("새 노래", duration=200.0, uploader="아이유")]
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": "8001",
                "url": "https://www.youtube.com/watch?v=abc123",
                "channel_id": "901",
            },
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["action"] == "add"
        assert body["added"][0]["title"] == "새 노래"
        assert "재생을 시작해요" in body["message"]
        assert "새 노래" in body["message"]
        # 연결 안 돼 있었으니 먼저 선택한 음성 채널로 입장한다
        assert ch_a.connect_calls and guild.voice_client is not None
        assert guild.voice_client.channel.id == 901
        # extract_tracks 를 유튜브 주소와 웹 신청자로 부른다
        assert bot.extract_calls == [
            ("https://www.youtube.com/watch?v=abc123", web_dashboard.WEB_REQUESTER_NAME)
        ]
        assert bot.advance_calls == 1
        state = bot.states[guild.id]
        assert state.current is not None
        assert state.current.title == "새 노래"

        # 이제 플레이 중이라 다음 곡은 재생 시작 문구 대신 대기열 추가 문구
        bot.next_tracks = [make_track("다음 노래")]
        second = await client.post(
            "/api/action",
            json={
                "action": "enqueue",
                "guild_id": "8001",
                "url": "https://youtu.be/xyz",
            },
        )
        assert second.status == 200
        body2 = await second.json()
        assert "대기열에 추가했어요" in body2["message"]
        assert body2["queue_count"] == 1
        assert ch_a.connect_calls and len(ch_a.connect_calls) == 1  # 재연결 안 함

    run_with_client(server, scenario)


def test_add_action_without_voice_channel_returns_friendly_error(tmp_path):
    guild, _ch_a, _ch_b, _vc = make_guild_with_channels(8002, connected=False)
    bot = DummyBot(tmp_path, guilds=[guild])
    bot.next_tracks = [make_track("곡")]
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": "8002",
                "url": "https://www.youtube.com/watch?v=abc",
            },
        )
        assert resp.status == 400
        error = (await resp.json())["error"]
        assert "음성 채널을 먼저 선택" in error
        assert bot.extract_calls == []
        assert bot.states == {}

    run_with_client(server, scenario)


def test_add_action_validates_url_and_query(tmp_path):
    bot, guild, _vc, state = make_playing_bot(tmp_path)
    bot.next_tracks = [make_track("검색 담기 곡")]
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 유튜브가 아닌 주소는 거절
        for bad_url in ("https://evil.example.com/a", "http://127.0.0.1:8080/", "ftp://x"):
            resp = await client.post(
                "/api/action",
                json={"action": "add", "guild_id": str(guild.id), "url": bad_url},
            )
            assert resp.status == 400, bad_url
            assert "유튜브 영상 주소" in (await resp.json())["error"]
        assert bot.extract_calls == []

        # 담을 내용이 없으면 400
        empty = await client.post(
            "/api/action", json={"action": "add", "guild_id": str(guild.id)}
        )
        assert empty.status == 400

        # 검색어(query) 로도 담을 수 있다
        by_query = await client.post(
            "/api/action",
            json={"action": "add", "guild_id": str(guild.id), "query": "아이유 좋은날"},
        )
        assert by_query.status == 200
        assert bot.extract_calls[-1] == ("아이유 좋은날", web_dashboard.WEB_REQUESTER_NAME)
        assert state.queue[-1].title == "검색 담기 곡"

        # 음악 추출 오류는 502 로 친절히 알려 준다
        bot.extract_error = bot_module.MusicError("유튜브 정보를 가져오지 못했어요")
        failed = await client.post(
            "/api/action",
            json={"action": "add", "guild_id": str(guild.id), "query": "무언가"},
        )
        assert failed.status == 502
        assert "곡을 담지 못했어요" in (await failed.json())["error"]

        # 곡이 없으면 404
        bot.extract_error = None
        bot.next_tracks = []
        nothing = await client.post(
            "/api/action",
            json={"action": "add", "guild_id": str(guild.id), "query": "없는 곡"},
        )
        assert nothing.status == 404

    run_with_client(server, scenario)


def test_add_action_joins_given_channel_even_when_connected_elsewhere(tmp_path):
    guild, _ch_a, ch_b, vc = make_guild_with_channels(8003, connected=True)
    bot = DummyBot(tmp_path, guilds=[guild])
    bot.next_tracks = [make_track("새 채널 곡")]
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": "8003",
                "url": "https://www.youtube.com/watch?v=move",
                "channel_id": "902",
            },
        )
        assert resp.status == 200
        assert ("move_to", "게임방") in vc.calls
        assert guild.voice_client.channel.id == 902
        assert ch_b.id == 902
        assert bot.extract_calls[0][0].endswith("v=move")

    run_with_client(server, scenario)


# ---------------------------------------------------------------------------
# 관리자 전용 액션 · 입력 검증
# ---------------------------------------------------------------------------
def test_maintenance_actions_require_admin_login(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "RESTART_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "UPDATE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)
    fetch_calls = []

    async def fake_fetch(*args, **kwargs):
        fetch_calls.append("fetch")
        return 0, "", ""

    async def fake_head_equal(*args, **kwargs):
        return True

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)

    async def scenario(client):
        # 미인증 restart · update → 401 Unauthorized JSON, 아무 일도 일어나지 않는다
        for action in ("restart", "update"):
            resp = await client.post("/api/action", json={"action": action})
            assert resp.status == 401, action
            body = await resp.json()
            assert body["ok"] is False
            assert "관리자" in body["error"]
        assert bot.restart_calls == 0
        assert fetch_calls == []
        assert server._maintenance_busy is False

        # 관리자 로그인 후에는 둘 다 정상 허용(200)
        assert (await do_login(client)).status == 303
        restart = await client.post("/api/action", json={"action": "restart"})
        assert restart.status == 200
        assert (await restart.json())["action"] == "restart"
        await asyncio.sleep(0.05)
        assert bot.restart_calls == 1
        assert server._maintenance_busy is False

        update = await client.post("/api/action", json={"action": "update"})
        assert update.status == 200
        assert (await update.json())["action"] == "update"
        await asyncio.sleep(0.05)
        assert fetch_calls == ["fetch"]
        assert server._maintenance_busy is False

    run_with_client(server, scenario)


def test_action_validates_content_type_json_and_action(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        assert (await do_login(client)).status == 303

        # JSON Content-Type 이 아니면 거부
        form_resp = await client.post("/api/action", data={"action": "restart"})
        assert form_resp.status == 415
        assert (await form_resp.json())["ok"] is False

        bad_json = await client.post(
            "/api/action",
            data="not json at all",
            headers={"Content-Type": "application/json"},
        )
        assert bad_json.status == 400

        not_object = await client.post("/api/action", json=["skip"])
        assert not_object.status == 400

        unknown = await client.post("/api/action", json={"action": "selfdestruct"})
        assert unknown.status == 400
        assert (await unknown.json())["ok"] is False

        missing_action = await client.post("/api/action", json={"guild_id": "1"})
        assert missing_action.status == 400

        # guild_id 누락 · 잘못된 guild_id → 400
        no_guild = await client.post("/api/action", json={"action": "skip"})
        assert no_guild.status == 400
        bad_guild = await client.post(
            "/api/action", json={"action": "skip", "guild_id": "abc"}
        )
        assert bad_guild.status == 400
        bool_guild = await client.post(
            "/api/action", json={"action": "skip", "guild_id": True}
        )
        assert bool_guild.status == 400

        # 없는 서버 → 404
        unknown_guild = await client.post(
            "/api/action", json={"action": "skip", "guild_id": "424242"}
        )
        assert unknown_guild.status == 404

        # 거절된 요청은 아무것도 바꾸지 않는다
        assert bot.restart_calls == 0

    run_with_client(server, scenario)


def test_guild_actions_toggle_pause_skip_and_leave(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot, guild, vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        assert (await do_login(client)).status == 303

        # 일시정지 → 다시 한 번 누르면 재개
        paused = await client.post(
            "/api/action",
            json={"action": "toggle_pause", "guild_id": str(guild.id)},
        )
        assert paused.status == 200
        body = await paused.json()
        assert body["ok"] is True
        assert body["paused"] is True
        assert vc.paused is True and vc.playing is False
        assert "일시정지" in body["message"]

        resumed = await client.post(
            "/api/action", json={"action": "toggle_pause", "guild_id": guild.id}
        )
        assert resumed.status == 200
        assert (await resumed.json())["paused"] is False
        assert vc.calls == ["pause", "resume"]

        # 스킵
        skipped = await client.post(
            "/api/action", json={"action": "skip", "guild_id": str(guild.id)}
        )
        assert skipped.status == 200
        skip_body = await skipped.json()
        assert skip_body["ok"] is True
        assert "아이유 - 좋은날" in skip_body["message"]
        assert "stop" in vc.calls
        assert state.skip_requested is True
        assert state.current_source is None

        # 재생 중이 아니면 스킵 불가
        no_play = await client.post(
            "/api/action", json={"action": "skip", "guild_id": str(guild.id)}
        )
        assert no_play.status == 409

        # 나가기 — 대기열·현재 곡 정리, 연결 해제, 플레이어 메시지 예약 취소
        leave = await client.post(
            "/api/action", json={"action": "leave", "guild_id": str(guild.id)}
        )
        assert leave.status == 200
        assert (await leave.json())["ok"] is True
        assert guild.voice_client is None
        assert vc.connected is False
        assert state.queue == bot_module.deque()
        assert state.current is None
        assert state.current_started_at is None
        assert state.token == 1
        assert state.skip_requested is False
        assert len(bot.cleaned_tracks) == 8  # 대기열 7곡 + 현재 곡
        assert state in bot.cancelled_states

        # 이미 나간 뒤에는 409
        again = await client.post(
            "/api/action", json={"action": "leave", "guild_id": str(guild.id)}
        )
        assert again.status == 409
        pause_again = await client.post(
            "/api/action", json={"action": "toggle_pause", "guild_id": str(guild.id)}
        )
        assert pause_again.status == 409

    run_with_client(server, scenario)


def test_restart_action_responds_first_then_schedules_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "RESTART_DELAY_SECONDS", 0.15)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        started = time.monotonic()
        resp = await client.post("/api/action", json={"action": "restart"})
        elapsed = time.monotonic() - started
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["action"] == "restart"
        assert "재시작" in body["message"]
        # 응답은 지연(0.15초)을 기다리지 않고 바로 돌아온다
        assert elapsed < 0.15
        assert bot.restart_calls == 0

        # 이미 재시작 예약 중이면 두 번째 요청은 409
        busy = await client.post("/api/action", json={"action": "restart"})
        assert busy.status == 409
        busy_update = await client.post("/api/action", json={"action": "update"})
        assert busy_update.status == 409

        await asyncio.sleep(0.3)
        assert bot.restart_calls == 1
        assert server._maintenance_busy is False

        # 끝난 뒤에는 다시 예약할 수 있다
        again = await client.post("/api/action", json={"action": "restart"})
        assert again.status == 200
        await asyncio.sleep(0.3)
        assert bot.restart_calls == 2

    run_with_client(server, scenario)


def test_update_action_when_already_latest_does_not_restart(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "UPDATE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)
    calls = []

    async def fake_fetch(on_stderr_line=None, *args, **kwargs):
        calls.append("fetch")
        return 0, "", ""

    async def fake_head_equal(*args, **kwargs):
        return True

    async def forbidden_git(args, **kwargs):
        raise AssertionError("이미 최신이면 merge 를 부르지 않아야 한다")

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", forbidden_git)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        resp = await client.post("/api/action", json={"action": "update"})
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["action"] == "update"
        assert "업데이트" in body["message"]
        await asyncio.sleep(0.1)
        assert calls == ["fetch"]
        assert bot.restart_calls == 0
        assert server._maintenance_busy is False

    run_with_client(server, scenario)


def test_update_action_merges_and_restarts_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "UPDATE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)
    git_calls = []

    async def fake_fetch(*args, **kwargs):
        return 0, "", ""

    async def fake_head_equal(*args, **kwargs):
        return False

    async def fake_run_git(args, **kwargs):
        git_calls.append(list(args))
        if args[:2] == ["rev-parse", "HEAD"]:
            return 0, "1111111\n", ""
        if args[0] == "log":
            return 0, "새 기능 추가\x1f사유: 테스트\n\x1e버그 수정\x1f\x1e", ""
        return 0, "Updating 111..222\nFast-forward\n", ""

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        resp = await client.post("/api/action", json={"action": "update"})
        assert resp.status == 200
        await asyncio.sleep(0.1)
        assert ["merge", "--ff-only", "FETCH_HEAD"] in git_calls
        assert bot.restart_calls == 1
        assert server._maintenance_busy is False
        # 업데이트 결과(받은 커밋 목록)가 관리자 상태에 남는다
        last = server.get_last_update()
        assert last["status"] == "updated"
        assert last["commits"] == ["새 기능 추가", "버그 수정"]

    run_with_client(server, scenario)


def test_update_action_fetch_failure_logs_and_does_not_restart(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "UPDATE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def failing_fetch(*args, **kwargs):
        return 128, "", "fatal: unable to access 'https://github.com/...': Could not resolve host"

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", failing_fetch)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        resp = await client.post("/api/action", json={"action": "update"})
        assert resp.status == 200
        with caplog.at_level(logging.WARNING, logger="music-bot"):
            await asyncio.sleep(0.1)
        assert bot.restart_calls == 0
        assert server._maintenance_busy is False
        messages = [record.getMessage() for record in caplog.records]
        assert any("업데이트 실패(fetch)" in message for message in messages)

    run_with_client(server, scenario)


def test_run_bot_update_handles_missing_git(tmp_path, monkeypatch):
    bot = DummyBot(tmp_path)

    async def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", no_git)
    result = asyncio.run(web_dashboard.run_bot_update(bot))
    assert result == {
        "ok": False,
        "status": "error",
        "stage": "fetch",
        "detail": "git을 찾을 수 없어요",
        "commits": [],
    }
    assert bot.restart_calls == 0


# ---------------------------------------------------------------------------
# 서버 생명주기 · 봇 연동
# ---------------------------------------------------------------------------
def test_dashboard_server_start_serves_and_stops(tmp_path):
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario():
        assert await server.start() is True
        assert server.is_running is True
        assert server.bound_port and server.bound_port > 0
        # 이미 떠 있으면 중복 실행하지 않는다
        assert await server.start() is False

        base = f"http://127.0.0.1:{server.bound_port}"
        async with aiohttp.ClientSession() as session:
            async with session.get(base + "/login") as resp:
                assert resp.status == 200
                assert "Bot UI" in await resp.text()
            async with session.get(base + "/") as resp:
                assert resp.status == 200
                assert "관리자 비밀번호를 입력하세요" in await resp.text()
            async with session.get(base + "/api/status") as resp:
                assert resp.status == 200
                body = await resp.json()
                assert body["authenticated"] is False

        await server.stop()
        assert server.is_running is False
        await server.stop()  # 두 번 불러도 안전
        assert server.is_running is False

    asyncio.run(scenario())


def test_dashboard_server_bind_failure_raises_and_does_not_leave_runner(tmp_path):
    async def scenario():
        blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = blocker.sockets[0].getsockname()[1]
        try:
            bot = DummyBot(tmp_path)
            server = web_dashboard.DashboardServer(
                bot,
                host="127.0.0.1",
                port=port,
                password=SECRET_PASSWORD,
                secret_path=str(tmp_path / ".dashboard_secret"),
            )
            with pytest.raises(OSError):
                await server.start()
            assert server.is_running is False
        finally:
            blocker.close()
            await blocker.wait_closed()

    asyncio.run(scenario())


def test_bot_start_web_dashboard_disabled_and_failure_safe(tmp_path, monkeypatch):
    bot = bot_module.MusicBot()
    bot.update_allowed_users_path = str(tmp_path / ".update_allowed_users.json")

    # WEB_DASHBOARD_ENABLED=0 이면 시작하지 않는다
    monkeypatch.setenv("WEB_DASHBOARD_ENABLED", "0")
    assert asyncio.run(bot.start_web_dashboard()) is False
    assert bot.web_dashboard is None

    # 포트 바인딩 실패 같은 오류가 나도 예외를 던지지 않고 False 만 돌려준다
    monkeypatch.setenv("WEB_DASHBOARD_ENABLED", "1")
    monkeypatch.setenv("WEB_DASHBOARD_PASSWORD", SECRET_PASSWORD)
    monkeypatch.setattr(web_dashboard, "resolve_dashboard_port", lambda environ=None: 0)

    class FailingServer:
        host = "127.0.0.1"
        port = 8080
        is_running = False

        def __init__(self, bot_arg):
            self.bot = bot_arg

        async def start(self):
            raise OSError("Address already in use")

    monkeypatch.setattr(web_dashboard, "DashboardServer", FailingServer)
    assert asyncio.run(bot.start_web_dashboard()) is False
    assert isinstance(bot.web_dashboard, FailingServer)


def test_bot_start_web_dashboard_is_idempotent_and_close_stops_it(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("WEB_DASHBOARD_ENABLED", "1")
    monkeypatch.setenv("WEB_DASHBOARD_PASSWORD", SECRET_PASSWORD)
    monkeypatch.setattr(web_dashboard, "resolve_dashboard_port", lambda environ=None: 0)
    monkeypatch.setattr(
        web_dashboard,
        "resolve_dashboard_secret_path",
        lambda base_dir=None: str(tmp_path / ".dashboard_secret"),
    )
    bot = bot_module.MusicBot()
    bot.update_allowed_users_path = str(tmp_path / ".update_allowed_users.json")

    async def scenario():
        assert await bot.start_web_dashboard() is True
        assert bot.web_dashboard is not None
        assert bot.web_dashboard.is_running is True
        assert bot.web_dashboard.bound_port > 0
        # 이미 떠 있으면 같은 서버를 다시 켜지 않는다
        assert await bot.start_web_dashboard() is False
        assert bot.web_dashboard.is_running is True
        # close() 가 대시보드를 정리한다
        await bot.stop_web_dashboard()
        assert bot.web_dashboard.is_running is False
        await bot.stop_web_dashboard()  # 서버가 없어도 조용히 넘어간다
        # 대시보드 비밀번호는 환경변수 값을 쓰므로 .dashboard_secret 을 만들지 않는다
        assert not (tmp_path / ".dashboard_secret").exists()

    asyncio.run(scenario())


def test_bot_close_calls_stop_web_dashboard(monkeypatch, tmp_path):
    bot = bot_module.MusicBot()
    bot.status_file_path = str(tmp_path / ".bot_status.json")
    calls = []

    async def fake_stop():
        calls.append("stop")

    monkeypatch.setattr(bot, "stop_web_dashboard", fake_stop)
    asyncio.run(bot.close())
    assert calls == ["stop"]


# ---------------------------------------------------------------------------
# Cloudflare 터널 스크립트 · 문서 · 정적 UI 구조
# ---------------------------------------------------------------------------
def test_tunnel_script_is_executable_and_documents_cloudflared():
    script = PROJECT_ROOT / "start_dashboard_tunnel.sh"
    assert script.exists()
    assert os.access(script, os.X_OK)
    text = script.read_text(encoding="utf-8")
    assert "cloudflared tunnel --url" in text
    assert "pkg install -y cloudflared" in text
    assert "WEB_DASHBOARD_PORT" in text
    assert "trycloudflare.com" in text
    assert "cloudflared tunnel login" in text  # 고정 도메인 안내
    assert "cloudflared-linux-arm64" in text  # 공식 바이너리 대체 안내


def test_tunnel_script_guides_when_cloudflared_missing(tmp_path):
    script = PROJECT_ROOT / "start_dashboard_tunnel.sh"
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": "/usr/bin:/bin"},
    )
    if shutil.which("cloudflared"):
        pytest.skip("cloudflared 가 설치된 환경")
    assert result.returncode == 1
    assert "cloudflared 가 설치되어 있지 않아요" in result.stdout
    assert "pkg install -y cloudflared" in result.stdout


def test_tunnel_script_passes_dashboard_port_from_env_file(tmp_path):
    script = PROJECT_ROOT / "start_dashboard_tunnel.sh"
    project_dir = tmp_path / "proj"
    project_dir.mkdir()
    copied = project_dir / "start_dashboard_tunnel.sh"
    copied.write_text(script.read_text(encoding="utf-8"), encoding="utf-8")
    copied.chmod(0o755)
    (project_dir / ".env").write_text(
        "DISCORD_TOKEN=do-not-print-this-token\nWEB_DASHBOARD_PORT=9091\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "cloudflared"
    fake.write_text('#!/usr/bin/env bash\necho "FAKE-CLOUDFLARED $@"\n', encoding="utf-8")
    fake.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env.pop("WEB_DASHBOARD_PORT", None)
    result = subprocess.run(
        ["bash", str(copied)], capture_output=True, text=True, env=env, check=True
    )
    assert (
        "FAKE-CLOUDFLARED tunnel --url http://127.0.0.1:9091 --no-autoupdate"
        in result.stdout
    )
    assert "do-not-print-this-token" not in result.stdout


def test_dashboard_documents_env_gitignore_and_readme():
    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".dashboard_secret" in gitignore
    assert ".env" in gitignore.splitlines()

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "WEB_DASHBOARD_ENABLED",
        "WEB_DASHBOARD_HOST",
        "WEB_DASHBOARD_PORT",
        "WEB_DASHBOARD_PASSWORD",
        "DASHBOARD_PASSWORD=",
        "Bot UI 17.4",
    ):
        assert name in env_example, name
    # .env.example 에 실제 비밀번호 값이 하드코딩돼 있지 않고 빈 자리표시자만 있다
    dash_line = [line for line in env_example.splitlines() if line.startswith("# DASHBOARD_PASSWORD=")]
    assert dash_line and dash_line[0].startswith("# DASHBOARD_PASSWORD=")
    value_part = dash_line[0].split("# DASHBOARD_PASSWORD=", 1)[1].split("#", 1)[0].strip()
    assert value_part == ""

    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    for phrase in (
        "start_dashboard_tunnel.sh",
        "DASHBOARD_PASSWORD",
        "WEB_DASHBOARD_PASSWORD",
        "WEB_DASHBOARD_ENABLED",
        "WEB_DASHBOARD_HOST",
        "WEB_DASHBOARD_PORT",
        "cloudflared",
        "trycloudflare.com",
        "Bot UI 17.4",
        "web_dashboard.py",
        "공개 / 관리자 권한 분리",
        "관리자 로그인",
        "가동일수",
        "가동시간",
        "authenticated: false",
        "401 Unauthorized",
    ):
        assert phrase in readme, phrase

    zip_path = PROJECT_ROOT.parent / "discord-music-bot-termux.zip"
    if zip_path.exists():
        import zipfile

        names = set(zipfile.ZipFile(zip_path).namelist())
        assert "discord-music-bot-termux/web_dashboard.py" in names
        assert "discord-music-bot-termux/start_dashboard_tunnel.sh" in names


def test_rendered_pages_have_responsive_mobile_ui_and_3tab_structure():
    pub = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=False)
    adm = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=True)

    for page in (pub, adm):
        # 3탭 구조와 반응형 브레이크포인트
        for label in (
            "뮤직 대시보드",
            "상태",
            "관리 페이지",
            "가동일수",
            "가동시간",
            "핑",
            "data-panel=\"music\"",
            "data-panel=\"status\"",
            "data-panel=\"admin\"",
            "@media (max-width: 1024px)",
            "@media (max-width: 640px)",
            "mobile-header",
            "mobile-tabbar",
            "mini-player",
            "now-sheet",
            "sheet-volume-slider",
            "sheet-progress-fill",
            "guild-select-m",
            "env(safe-area-inset-bottom",
            "overflow-x: hidden",
        ):
            assert label in page, label

    # 공개 페이지: 상태 탭은 공개, 관리 탭만 비밀번호 게이트
    assert "관리자 비밀번호를 입력하세요" in pub
    assert 'class="gate-form"' in pub
    assert "가동일수" in pub and "shutdown-text" not in pub
    # 관리자 페이지: 게이트 없이 관리 카드가 열려 있다
    assert "관리자 비밀번호를 입력하세요" not in adm
    assert 'class="gate-form"' not in adm
    assert "battery-card" in adm and "allowed-users" in adm
    assert "restart-btn" in adm and "update-btn" in adm


def test_search_normalize_and_media_url_helpers():
    assert web_dashboard.is_allowed_media_url("https://www.youtube.com/watch?v=1")
    assert web_dashboard.is_allowed_media_url("https://youtu.be/abc")
    assert web_dashboard.is_allowed_media_url("https://music.youtube.com/watch?v=1")
    assert web_dashboard.is_allowed_media_url("www.youtube.com/watch?v=1")
    assert not web_dashboard.is_allowed_media_url("https://youtube.com.evil.example/x")
    assert not web_dashboard.is_allowed_media_url("https://evil.example.com/youtube.com")
    assert not web_dashboard.is_allowed_media_url("javascript:alert(1)")
    assert not web_dashboard.is_allowed_media_url("file:///etc/passwd")
    assert not web_dashboard.is_allowed_media_url("")

    track = make_track("제목", duration=None, uploader="채널", thumbnail="https://i.ytimg.com/x.jpg")
    normalized = web_dashboard.normalize_search_item(track)
    assert normalized["title"] == "제목"
    assert normalized["uploader"] == "채널"
    assert normalized["duration_text"] == "알 수 없음"
    assert normalized["webpage_url"] == "https://www.youtube.com/watch?v=demo"
    assert web_dashboard.normalize_search_item({"title": "url 없음"}) is None
    # http/https 가 아닌 썸네일 주소는 버린다
    normalized_bad_thumb = web_dashboard.normalize_search_item(
        {
            "title": "t",
            "duration": 10,
            "thumbnail": "javascript:alert(1)",
            "webpage_url": "https://youtu.be/x",
        }
    )
    assert normalized_bad_thumb["thumbnail"] is None
    assert normalized_bad_thumb["duration_text"] == "0:10"


# ---------------------------------------------------------------------------
# Bot UI 12.1 — 실제 봇 이름 표시 · 모바일 탭/오버레이 · 앰비언트 배경 · 빠른 갱신
# ---------------------------------------------------------------------------
def test_dashboard_displays_actual_bot_name_and_falls_back(tmp_path):
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    bot.user = types.SimpleNamespace(
        display_name="리마인", name="remain", display_avatar=None, avatar=None
    )
    server = make_server(bot, tmp_path)

    async def scenario(client):
        page = await (await client.get("/")).text()
        assert '<title>리마인 대시보드</title>' in page
        assert 'id="bot-name">리마인</div>' in page
        assert 'id="mh-title">리마인</div>' in page
        assert ">Bot UI</div>" not in page
        payload = await (await client.get("/api/status")).json()
        assert payload["bot_name"] == "리마인"
        assert payload["bot"]["name"] == "리마인"

    run_with_client(server, scenario)

    # bot.user 가 None 이면 Bot UI 로 폴백
    bot.user = None
    server2 = make_server(bot, tmp_path)

    async def scenario2(client):
        page = await (await client.get("/")).text()
        assert "<title>Bot UI 대시보드</title>" in page
        assert 'id="bot-name">Bot UI</div>' in page
        assert 'id="mh-title">Bot UI</div>' in page
        data = await (await client.get("/api/status")).json()
        assert data["bot_name"] == "Bot UI"

    run_with_client(server2, scenario2)

    # 서버 렌더 초기값도 HTML 이스케이프한다
    escaped = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=False, bot_name="<b>x&y</b>"
    )
    assert "&lt;b&gt;x&amp;y&lt;/b&gt;" in escaped
    assert "<b>x&y</b>" not in escaped
    assert web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=False, bot_name="") .count(">Bot UI</div>") == 2


def test_mobile_tabs_are_wired_and_hidden_overlays_do_not_block_taps():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 12.4", authenticated=auth, bot_name="리마인"
        )
        # 모바일 하단 탭 버튼 3개가 모두 유효한 data-tab 을 갖고 JS 가 함께 바인딩한다
        for tab in ("music", "status", "admin"):
            assert re.search(r'class="mtab[^"]*" data-tab="%s"' % tab, page), tab
        assert 'querySelectorAll(".nav-btn[data-tab], .mtab[data-tab]")' in page
        assert '.mtab.active' in page

        # 닫힌 시트·백드롭은 포인터 이벤트를 가로채지 않는다
        sheet_closed = re.search(r"\.now-sheet \{([^}]*)\}", page, re.S).group(1)
        assert "pointer-events: none" in sheet_closed
        assert "visibility: hidden" in sheet_closed
        assert re.search(
            r"\.now-sheet\.open \{[^}]*pointer-events: auto", page, re.S
        )
        backdrop_closed = re.search(
            r"\.sheet-backdrop \{ display: block;[^}]*\}", page, re.S
        ).group(0)
        assert "pointer-events: none" in backdrop_closed
        assert re.search(
            r"\.sheet-backdrop\.open \{[^}]*pointer-events: auto", page, re.S
        )

        # 하단 탭 바가 미니플레이어·콘텐츠보다 위(z-index)에서 항상 눌린다
        tabbar_rule = re.search(r"\.mobile-tabbar \{([^}]*)\}", page, re.S).group(1)
        mini_rule = re.search(r"\.mini-player \{([^}]*)\}", page, re.S).group(1)
        tabbar_z = int(re.search(r"z-index:\s*(\d+)", tabbar_rule).group(1))
        mini_z = int(re.search(r"z-index:\s*(\d+)", mini_rule).group(1))
        assert tabbar_z > mini_z
        assert "pointer-events: auto" in tabbar_rule

        # 스크롤로 숨을 때 미니플레이어는 탭 바 속으로 빨려 들어가듯 사라지고 클릭을 막지 않는다
        mini_hidden = re.search(
            r"\.mini-player\.is-hidden \{([^}]*)\}", page, re.S
        ).group(1)
        assert "translateY(calc(100% + 20px)) scale(0.90)" in mini_hidden
        assert "opacity: 0" in mini_hidden
        assert "pointer-events: none" in mini_hidden
        assert 'window.addEventListener("scroll", handleWindowScroll, { passive: true })' in page
        assert "requestAnimationFrame(applyScrollFrame)" in page
        assert "MINI_HIDE_DELTA = 8" in page and "MINI_TOP_ZONE = 40" in page
        assert 'nowSheet.classList.contains("open")' in page

        # 모바일 NOW PLAYING(아트 84px)과 하단 여백 200px (Bot UI 16.6)
        assert "width: 84px; height: 84px; flex: 0 0 84px;" in page
        assert "padding-bottom: calc(200px + env(safe-area-inset-bottom, 0px))" in page
        assert "height: calc(54px + env(safe-area-inset-bottom, 0px))" in page

        # 앰비언트 블러 배경 레이어와 스크림, 반투명 카드
        assert 'class="ambient-bg" id="ambient-bg"' in page
        assert 'id="ambient-a"' in page and 'id="ambient-b"' in page
        assert "filter: blur(var(--ambient-blur, 42px)) saturate(1.7); opacity: 0;" not in page
        assert ".ambient-layer.is-fading { will-change: opacity; }" in page
        assert ".ambient-layer.active { opacity: var(--ambient-opacity, 0.60); }" in page
        assert '[data-theme="light"] .ambient-layer.active { opacity: var(--ambient-opacity, 0.20); }' in page
        assert "transition: opacity 0.9s ease" in page
        assert "linear-gradient(180deg, rgba(11,11,12,0.36) 0%, rgba(11,11,12,0.66) 55%, rgba(11,11,12,0.88) 100%)" in page
        assert "updateAmbient(cur ? cur.thumbnail : null);" in page

        # JS 문법 검증
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


def test_action_returns_fresh_status_and_polling_is_fast(tmp_path):
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.post(
            "/api/action",
            json={"action": "toggle_pause", "guild_id": str(guild.id)},
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert "status" in body
        assert body["status"]["version"] == "Bot UI 17.4"
        assert body["status"]["player"]["is_paused"] is True
        assert body["status"]["bot_name"] == "Bot UI"

        paused_status = await (await client.get("/api/status")).json()
        assert paused_status["auto_refresh_seconds"] == 1.5
        assert paused_status["player"]["loading"] is False

    run_with_client(server, scenario)

    assert web_dashboard.AUTO_REFRESH_SECONDS == 1.5
    page = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=False)
    for needle in (
        "POLL_INTERVAL_MS = 1500",
        "new AbortController()",
        "document.hidden",
        "body.status",
        "appliedSeq",
        "visibilitychange",
        "startPolling()",
        "stopPolling()",
        'id="sync-status" aria-live="polite">1.5초 자동 갱신',
        'id="now-pill"',
        "불러오는 중...",
    ):
        assert needle in page, needle
    assert 'id="seek-slider"' in page and 'id="sheet-seek-slider"' in page
    assert 'class="progress-range"' in page
    for btn_id in (
        "shuffle-btn", "stop-btn", "replay-btn",
        "sheet-shuffle-btn", "sheet-stop-btn", "sheet-replay-btn",
        "repeat-btn", "play-btn", "skip-btn",
    ):
        assert f'id="{btn_id}"' in page, btn_id
    for action in ('"shuffle"', '"stop"', '"replay"', '"seek"'):
        assert action in page, action
    # 타임스탬프가 잘리지 않게 하단 바 높이·여백 확보
    assert "--player-h: 72px" in page and "min-height: 72px" in page


def test_loading_flag_when_queue_exists_but_not_playing_yet(tmp_path):
    guild, _ch_a, _ch_b, vc = make_guild_with_channels(1234567890123456789)
    vc.playing = False
    vc.paused = False
    bot = DummyBot(tmp_path, guilds=[guild])
    state = bot_module.GuildState(guild.id)
    state.queue.append(make_track("준비 중인 곡"))
    bot.states[guild.id] = state
    payload = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload["player"]["current"] is None
    assert payload["player"]["queue_count"] == 1
    assert payload["player"]["loading"] is True

    # current 가 잡혀 있는데 아직 재생 전이어도 loading
    state.current = state.queue.popleft()
    payload2 = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload2["player"]["current"]["title"] == "준비 중인 곡"
    assert payload2["player"]["loading"] is True

    # 재생 중이면 loading 아님
    vc.playing = True
    payload3 = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload3["player"]["loading"] is False


def test_seek_action_clamps_and_validates(tmp_path):
    bot, guild, _vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 정상 seek → 즉시 최신 status 스냅샷 포함
        resp = await client.post(
            "/api/action",
            json={"action": "seek", "guild_id": str(guild.id), "position_seconds": 92.5},
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True and body["action"] == "seek"
        assert body["position_seconds"] == 92.5
        assert bot.seek_calls[-1] == (guild.id, 92.5)
        assert "status" in body
        assert body["status"]["player"]["current"]["title"] == "아이유 - 좋은날"
        assert body["status"]["player"]["position_seconds"] >= 90

        # 음수는 0으로, 길이(182초)를 넘는 값은 길이로 보정
        neg = await client.post(
            "/api/action",
            json={"action": "seek", "guild_id": str(guild.id), "position_seconds": -15},
        )
        neg_body = await neg.json()
        assert neg.status == 200
        assert neg_body["position_seconds"] == 0.0
        assert bot.seek_calls[-1][1] == 0.0

        past = await client.post(
            "/api/action",
            json={"action": "seek", "guild_id": str(guild.id), "position_seconds": 9999},
        )
        past_body = await past.json()
        assert past.status == 200
        assert past_body["position_seconds"] == 182.0
        assert bot.seek_calls[-1][1] == 182.0

        # 숫자가 아니거나 비어 있으면 400
        bad = await client.post(
            "/api/action",
            json={"action": "seek", "guild_id": str(guild.id), "position_seconds": "abc"},
        )
        assert bad.status == 400
        missing = await client.post(
            "/api/action",
            json={"action": "seek", "guild_id": str(guild.id)},
        )
        assert missing.status == 400

        # 라이브 스트림은 400
        live_track = make_track("라이브 방송")
        live_track.is_live = True
        state.current = live_track
        live = await client.post(
            "/api/action",
            json={"action": "seek", "guild_id": str(guild.id), "position_seconds": 10},
        )
        assert live.status == 400
        assert "라이브" in (await live.json())["error"]

        # 재생 중인 곡이 없으면 409
        state.current = None
        idle = await client.post(
            "/api/action",
            json={"action": "seek", "guild_id": str(guild.id), "position_seconds": 10},
        )
        assert idle.status == 409
        assert "재생 중인 곡이 없어요" in (await idle.json())["error"]

    run_with_client(server, scenario)


def test_shuffle_stop_replay_actions_and_embedded_status(tmp_path, monkeypatch):
    bot, guild, vc, state = make_playing_bot(tmp_path, queue_size=5)
    monkeypatch.setattr(web_dashboard.random, "shuffle", lambda items: items.reverse())
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 셔플 — 대기열 순서를 섞고 즉시 상태 반환
        shuffled = await client.post(
            "/api/action", json={"action": "shuffle", "guild_id": str(guild.id)}
        )
        assert shuffled.status == 200
        body = await shuffled.json()
        assert body["action"] == "shuffle"
        assert body["queue_count"] == 5
        assert [t.title for t in state.queue] == [f"대기곡 {i}" for i in range(5, 0, -1)]
        assert body["status"]["player"]["queue"][0]["title"] == "대기곡 5"

        # 처음부터 — seek 0 호출, 현재 곡은 그대로
        replay = await client.post(
            "/api/action", json={"action": "replay", "guild_id": str(guild.id)}
        )
        assert replay.status == 200
        replay_body = await replay.json()
        assert replay_body["action"] == "replay"
        assert bot.seek_calls[-1][1] == 0.0
        assert state.current.title == "아이유 - 좋은날"
        assert replay_body["status"]["player"]["current"]["title"] == "아이유 - 좋은날"

        # 정지 — 재생 중지 + 대기열 비우기 (봇은 채널에 그대로)
        stopped = await client.post(
            "/api/action", json={"action": "stop", "guild_id": str(guild.id)}
        )
        assert stopped.status == 200
        stop_body = await stopped.json()
        assert stop_body["action"] == "stop"
        assert stop_body["queue_count"] == 0
        assert state.current is None and len(state.queue) == 0
        assert "stop" in vc.calls
        assert stop_body["status"]["player"]["current"] is None
        assert stop_body["status"]["player"]["queue_count"] == 0
        assert stop_body["status"]["player"]["connected"] is True

        # 대기열이 비었으면 셔플은 409
        empty_shuffle = await client.post(
            "/api/action", json={"action": "shuffle", "guild_id": str(guild.id)}
        )
        assert empty_shuffle.status == 409
        assert "2곡 이상" in (await empty_shuffle.json())["error"]

    run_with_client(server, scenario)


def test_seek_offset_ffmpeg_before_options():
    assert bot_module.format_seek_seconds(0) == ""
    assert bot_module.format_seek_seconds(-5) == ""
    assert bot_module.format_seek_seconds(float("nan")) == ""
    assert bot_module.format_seek_seconds(12.4456) == "12.446"
    opts = bot_module.build_direct_ffmpeg_before_options(None, start_seconds=30)
    assert "-ss 30.000" in opts
    assert "-reconnect 1" in opts
    assert hasattr(bot_module.MusicBot, "seek_current")


# ---------------------------------------------------------------------------
# Bot UI 12.1 — 가동일수 누적 저장 (KST 달력 날짜 기준) · 누적 가동시간
# ---------------------------------------------------------------------------
KST_TZ = datetime.timezone(datetime.timedelta(hours=9))


def _kst_ts(year, month, day, hour=0, minute=0, second=0):
    return datetime.datetime(
        year, month, day, hour, minute, second, tzinfo=KST_TZ
    ).timestamp()


class _FrozenClock:
    """web_dashboard.time 대체용 — time.time() 만 지정한 에포크로 고정한다."""

    def __init__(self, epoch):
        self.epoch = float(epoch)

    def time(self):
        return self.epoch

    def monotonic(self):
        return time.monotonic()

    def __getattr__(self, name):
        return getattr(time, name)


def test_compute_uptime_days_counts_kst_calendar_days_inclusive():
    first = _kst_ts(2026, 12, 21)
    assert bot_module.DEFAULT_BOT_FIRST_STARTED_AT == first
    assert web_dashboard.compute_uptime_days(bot_module, first, _kst_ts(2026, 12, 21, 0, 0, 1)) == 1
    assert web_dashboard.compute_uptime_days(bot_module, first, _kst_ts(2026, 12, 25, 23, 59, 59)) == 5
    assert web_dashboard.compute_uptime_days(bot_module, first, _kst_ts(2026, 12, 26, 0, 0, 0)) == 6
    assert web_dashboard.compute_uptime_days(bot_module, first, _kst_ts(2026, 12, 26, 18, 30)) == 6
    assert web_dashboard.compute_uptime_days(bot_module, first, _kst_ts(2026, 12, 26, 23, 59, 59)) == 6
    assert web_dashboard.compute_uptime_days(bot_module, first, _kst_ts(2026, 12, 27, 0, 0, 0)) == 7
    # UTC 로는 아직 12-26 15:00 이지만 KST 로는 이미 12-27 00:00 → 7일차
    utc_boundary = datetime.datetime(
        2026, 12, 26, 15, 0, 0, tzinfo=datetime.timezone.utc
    ).timestamp()
    assert web_dashboard.compute_uptime_days(bot_module, first, utc_boundary) == 7
    # 기준일보다 이전 시각이어도 최소 1일차
    assert web_dashboard.compute_uptime_days(bot_module, first, _kst_ts(2026, 12, 20, 12, 0)) == 1


def test_js_kst_day_index_matches_python_uptime_days():
    import math

    first = _kst_ts(2026, 12, 21)

    def js_days(now_epoch):
        def day_index(epoch_ms):
            return math.floor((epoch_ms + 9 * 3600 * 1000) / 86400000)

        return max(1, day_index(now_epoch * 1000) - day_index(first * 1000) + 1)

    for ts in (
        _kst_ts(2026, 12, 21, 0, 0, 0),
        _kst_ts(2026, 12, 21, 23, 59, 59),
        _kst_ts(2026, 12, 26, 0, 0, 0),
        _kst_ts(2026, 12, 26, 18, 30, 15),
        _kst_ts(2026, 12, 26, 23, 59, 59),
        _kst_ts(2026, 12, 27, 0, 0, 0),
        _kst_ts(2027, 1, 1, 0, 0, 0),
    ):
        assert js_days(ts) == web_dashboard.compute_uptime_days(bot_module, first, ts)


def test_public_status_uses_cumulative_days_and_uptime_from_first_started_at(
    tmp_path, monkeypatch
):
    first_started = _kst_ts(2026, 12, 21)
    clock = _FrozenClock(_kst_ts(2026, 12, 26, 18, 30))
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    bot.first_started_at = first_started
    bot.prior_uptime_seconds = 2.5 * 86400  # 이전 실행들의 누적 2.5일
    monkeypatch.setattr(web_dashboard, "time", clock)

    payload = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload["uptime_days"] == 6  # 2026-12-21 → 2026-12-26 = 6일차
    assert payload["first_started_at"] == int(first_started)
    assert payload["first_started_at_text"] == "2026-12-21 00:00"
    assert payload["cumulative_uptime_seconds"] >= int(2.5 * 86400 + 3725)
    assert payload["cumulative_uptime_text"].startswith("2일")
    # 이번 실행 가동시간(카드 2)은 세션 기준 그대로
    assert payload["uptime_seconds"] >= 3725
    assert payload["uptime_text"].startswith("1시간 2분")
    for key in (
        "cumulative_uptime_seconds",
        "cumulative_uptime_text",
        "first_started_at",
        "first_started_at_text",
        "uptime_days",
    ):
        assert key in payload

    # 자정이 지나 12-27 이 되면 자동으로 7일차 · 기준일은 그대로
    clock.epoch = _kst_ts(2026, 12, 27, 0, 5)
    next_payload = web_dashboard.build_status_payload(bot, authenticated=False)
    assert next_payload["uptime_days"] == 7
    assert next_payload["first_started_at"] == int(first_started)
    assert next_payload["first_started_at_text"] == "2026-12-21 00:00"


def test_public_status_falls_back_when_bot_lacks_cumulative_fields(
    tmp_path, monkeypatch
):
    clock = _FrozenClock(_kst_ts(2026, 12, 26, 18, 30))
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)
    monkeypatch.setattr(web_dashboard, "time", clock)

    payload = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload["cumulative_uptime_seconds"] == payload["uptime_seconds"]
    assert payload["first_started_at_text"] == payload["started_at_text"]
    assert payload["uptime_days"] == 1  # 세션 시작(17:18)도 12-26 이라 1일차

    # compute_cumulative_uptime_seconds 는 봇 메서드를 우선 사용한다
    bot.current_cumulative_uptime_seconds = lambda: 123456.5
    assert web_dashboard.compute_cumulative_uptime_seconds(bot) == 123456.5
    assert web_dashboard.compute_cumulative_uptime_seconds(object()) == 0.0
    # 봇 메서드가 예외를 내도 폴백한다
    def broken():
        raise RuntimeError("boom")

    bot.current_cumulative_uptime_seconds = broken
    assert web_dashboard.compute_cumulative_uptime_seconds(bot) == pytest.approx(
        web_dashboard.compute_uptime_seconds(bot)
    )


def test_api_status_exposes_cumulative_uptime_over_http(tmp_path, monkeypatch):
    first_started = _kst_ts(2026, 12, 21)
    clock = _FrozenClock(_kst_ts(2026, 12, 26, 18, 30))
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    bot.first_started_at = first_started
    bot.prior_uptime_seconds = 2.5 * 86400
    server = make_server(bot, tmp_path)
    monkeypatch.setattr(web_dashboard, "time", clock)

    async def scenario(client):
        payload = await (await client.get("/api/status")).json()
        assert payload["authenticated"] is False
        assert payload["uptime_days"] == 6
        assert payload["first_started_at"] == int(first_started)
        assert payload["first_started_at_text"] == "2026-12-21 00:00"
        assert payload["cumulative_uptime_seconds"] >= int(2.5 * 86400 + 3725)
        assert payload["cumulative_uptime_text"].startswith("2일")
        assert payload["uptime_seconds"] >= 3725

        clock.epoch = _kst_ts(2026, 12, 27, 0, 0, 1)
        next_payload = await (await client.get("/api/status")).json()
        assert next_payload["uptime_days"] == 7
        assert next_payload["first_started_at"] == int(first_started)

    run_with_client(server, scenario)


def test_status_tab_cards_show_cumulative_days_and_session_clock():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 12.4", authenticated=auth, bot_name="리마인"
        )
        assert 'id="uptime-days"' in page
        assert 'id="uptime-clock"' in page
        assert 'id="started-at"' in page
        assert "이번 실행 · 실시간으로 올라가요" in page
        assert 'setText("uptime-days", days + "일차")' in page
        assert "누적 " in page and " 시작" in page
        assert "0일차" not in page and "일째" not in page
        assert "kstDayIndex" in page
        assert "cumulativeBase" in page and "firstStartedAt" in page
        assert "data.first_started_at_text" in page
        assert "data.cumulative_uptime_seconds" in page
        assert "data.first_started_at" in page
        # 카드 2(가동시간)는 이번 실행 세션 업타임만 센다
        assert (
            "var secs = state.uptimeBase + Math.max(0, (perfNow - state.uptimeBaseAt) / 1000);"
            in page
        )
        # JS 문법 검증
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 12.1 — 볼륨 실시간 페이더 · 탐색(seek) 잠금 · 재생 아이콘 · 웹 업데이트 상태
# ---------------------------------------------------------------------------
def test_volume_slider_is_live_throttled_with_stale_poll_protection():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 12.4", authenticated=auth, bot_name="리마인"
        )
        # 드래그(input) 중에도 조용히 ~80ms 마다 서버 볼륨을 바꾼다
        assert "VOLUME_LIVE_THROTTLE_MS = 80" in page
        assert "VOLUME_LOCK_MS = 2500" in page
        assert "VOLUME_CONFIRM_LOCK_MS = 1800" in page
        assert "queueVolumeSend(value, false)" in page
        assert "function flushVolumeSend()" in page
        assert "state.volumeInFlight" in page
        assert "state.volumePending" in page
        assert "payload.quiet = true" in page
        # 늦게 도착한 폴링·옛 응답이 슬라이더를 되돌리지 않는다 (서버가 새 볼륨을 확인할 때까지)
        assert "volumeSeq" in page and "volumeLockUntil" in page
        assert "if (state.volumeDragging) { return; }" in page
        assert "if (Date.now() < state.volumeLockUntil && value !== target) { return; }" in page
        assert "seq === state.volumeSeq" in page
        assert "var isLatest = (seq === state.volumeSeq) && state.volumePending === null;" in page
        # 포인터를 놓으면 스로틀을 취소하고 최종 값을 즉시 보낸다
        assert "function commitVolume(value)" in page
        assert "queueVolumeSend(num, true)" in page
        # 실시간 틱은 토스트를 띄우지 않고, 최종 응답에서만 한 번 띄운다
        assert "if (isFinal) { showToast(body.message" in page
        assert 'showToast("🔊 볼륨을' not in page
        bind_block = page.split("function bindVolumeSlider(slider)", 1)[1].split(
            "function toggleMute(btn)", 1
        )[0]
        input_block = bind_block.split('slider.addEventListener("input"', 1)[1].split(
            'slider.addEventListener("change"', 1
        )[0]
        assert "queueVolumeSend(value, false);" in input_block
        assert "showToast" not in input_block
        assert "sendAction(" not in input_block
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


def test_seek_slider_has_lock_and_sequence_protection():
    import esprima

    page = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=False)
    assert "SEEK_LOCK_MS = 2500" in page
    assert "SEEK_CONFIRM_LOCK_MS = 1800" in page
    assert "seekLockUntil" in page and "seekSeq" in page and "state.seeking" in page
    assert "function seekLocked()" in page
    # Bot UI 17.4: 잠금 중이 아니면 매 상태 스냅샷(프레임 기준 위치)마다 기준점을 다시 잡는다
    assert "if (!seekLocked() && hasPos) {" in page
    assert "function applyPositionTick(msg)" in page
    assert "if (seq !== state.seekSeq) { return; }" in page
    assert "state.seekLockUntil = Date.now() + SEEK_LOCK_MS;" in page
    assert "var seq = ++state.seekSeq;" in page
    # 드래그 중에는 seek POST 를 보내지 않고(ffmpeg 재시작으로 음악이 끊기지 않게)
    # 포인터를 놓을 때 한 번만 보낸다
    assert 'sendAction({ action: "seek"' not in page
    assert "sendSeek(guildId, target, seq);" in page
    preview_block = page.split("function previewSeek(value)", 1)[1].split(
        "function setSeekSliders(value)", 1
    )[0]
    assert "sendSeek(" not in preview_block and "fetch(" not in preview_block
    # 응답이 돌아올 때까지 잠금을 유지하고, 최신 응답일 때만 풀고 새 위치로 맞춘다
    assert "state.seeking = true;" in page
    assert "state.seeking = false;" in page
    assert "progress.base = freshPos;" in page
    assert "var dragging = !!state.seeking || !!state.seekDragging;" in page
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert scripts
    for script in scripts:
        esprima.parseScript(script)


def test_volume_lock_is_not_reset_on_success_and_pointer_touchstart_guard_wired():
    """Bot UI 12.1 — 볼륨 잠금이 성공 응답에서 0 으로 풀리지 않고, 포인터·터치 시작 즉시 잡히는지."""
    import esprima

    page = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=False)

    # 2.5초 잠금 + 서버 확인 뒤 1.8초 유지
    assert "VOLUME_LOCK_MS = 2500" in page
    assert "VOLUME_CONFIRM_LOCK_MS = 1800" in page
    assert "state.volumeTarget" in page

    # flushVolumeSend() 성공 응답 처리부에서 잠금을 0 으로 지우지 않는다
    flush_block = page.split("async function flushVolumeSend()", 1)[1].split(
        "function commitVolume(value)", 1
    )[0]
    assert "state.volumeLockUntil = 0;" not in flush_block
    assert "state.volumeLockUntil = Math.max(state.volumeLockUntil, Date.now() + VOLUME_CONFIRM_LOCK_MS);" in flush_block
    assert "if (body.status && typeof body.status === \"object\") {" in flush_block

    # syncVolumeUi 는 잠금 창 안에서 서버 볼륨이 target 과 다르면 절대 반영하지 않는다
    sync_block = page.split("function syncVolumeUi(volume)", 1)[1].split(
        "function renderPlayer(player)", 1
    )[0]
    assert "state.volumeTarget" in sync_block
    assert "value !== target" in sync_block
    assert "Date.now() < state.volumeLockUntil" in sync_block

    # pointerdown / touchstart 순간 잠금 + target 기록
    bind_block = page.split("function bindVolumeSlider(slider)", 1)[1].split(
        "function toggleMute(btn)", 1
    )[0]
    assert 'slider.addEventListener("pointerdown", beginVolumePointer);' in bind_block
    assert 'slider.addEventListener("touchstart", beginVolumePointer, { passive: true });' in bind_block
    begin_block = bind_block.split("function beginVolumePointer()", 1)[1].split("function endVolumePointer()", 1)[0]
    assert "state.volumeDragging = true;" in begin_block
    assert "state.volumeLockUntil = Date.now() + VOLUME_LOCK_MS;" in begin_block
    assert "state.volumeTarget = value;" in bind_block
    assert "state.volumeTarget = num;" in page  # commitVolume · setVolumeUi

    # seek 도 응답이 곧바로 잠금을 0 으로 지우지 않고 서버 확인 시에만 푼다
    seek_block = page.split("async function sendSeek(guildId, target, seq)", 1)[1].split(
        "function commitSeek(slider)", 1
    )[0]
    assert "state.seekLockUntil = Math.max(state.seekLockUntil, Date.now() + SEEK_CONFIRM_LOCK_MS);" in seek_block
    assert "if (confirmedSeek) {" in seek_block
    assert "state.seekLockUntil = Date.now() + SEEK_LOCK_MS;" not in seek_block

    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert scripts
    for script in scripts:
        esprima.parseScript(script)


def test_rapid_volume_actions_update_state_and_source_in_order(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        levels = [85, 80, 75, 70, 65, 60, 55, 50, 45, 40, 36]
        for level in levels:
            resp = await client.post(
                "/api/action",
                json={
                    "action": "volume",
                    "guild_id": str(guild.id),
                    "level": level,
                    "quiet": True,
                },
            )
            assert resp.status == 200
            body = await resp.json()
            assert body["ok"] is True and body["volume"] == level
            # 드래그 중간 틱(quiet)은 상태 스냅샷 없이 가볍게 답한다
            assert "status" not in body
            assert state.volume == pytest.approx(level / 100.0)
            assert vc.source.volume == pytest.approx(level / 100.0)
        # 포인터를 놓을 때의 최종 요청은 최신 상태 스냅샷까지 함께 돌려준다
        final = await client.post(
            "/api/action",
            json={"action": "volume", "guild_id": str(guild.id), "level": 36},
        )
        assert final.status == 200
        final_body = await final.json()
        assert final_body["volume"] == 36
        assert final_body["status"]["player"]["volume"] == 36
        assert state.volume == pytest.approx(0.36)
        assert vc.source.volume == pytest.approx(0.36)

    run_with_client(server, scenario)


def test_play_pause_svg_icons_toggle_via_attributes_not_hidden_property():
    import esprima

    pub = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=False)
    adm = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=True)
    for page in (pub, adm):
        # SVGElement 는 el.hidden 프로퍼티가 hidden 속성으로 이어지지 않는다 — 쓰지 않는다
        assert "pauseIcon.hidden" not in page
        assert "playIcon.hidden" not in page
        assert re.search(r"(icon|svg)[^\n]*\.hidden\s*=", page) is None
        assert "function setVisible(el, visible)" in page
        assert 'el.removeAttribute("hidden");' in page
        assert 'el.setAttribute("hidden", "");' in page
        assert 'el.style.display = "none";' in page
        assert "setVisible($(pair[0]), showPause);" in page
        assert "setVisible($(pair[1]), !showPause);" in page
        # 처음(재생 중인 곡 없음)은 ▶ 아이콘이 보이고 II 아이콘은 숨겨져 있다
        for prefix in ("", "mini-", "sheet-"):
            pause_tag = re.search(r'<svg id="%sicon-pause"[^>]*>' % prefix, page).group(0)
            play_tag = re.search(r'<svg id="%sicon-play"[^>]*>' % prefix, page).group(0)
            assert " hidden" in pause_tag, prefix
            assert " hidden" not in play_tag, prefix
        # 누르는 즉시 낙관적으로 아이콘을 뒤집는다
        assert "function togglePlayOptimistic(btn)" in page
        assert "setRunIcons(!wasPlaying, false);" in page
        assert 'sendAction({ action: "toggle_pause", guild_id: guildId }, btn);' in page
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)
    # 관리자 페이지에만 업데이트 상태 박스와 렌더러가 있다
    assert 'id="update-status"' in adm and 'id="update-status"' not in pub
    assert "renderLastUpdate" in adm and "renderLastUpdate" not in pub


def test_web_update_status_up_to_date_populated_and_admin_only(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "UPDATE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def fake_fetch(*args, **kwargs):
        return 0, "", ""

    async def fake_head_equal(*args, **kwargs):
        return True

    async def fake_log(args, **kwargs):
        return 0, "최근 커밋 제목\x1f\x1e", ""

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_log)

    async def scenario(client):
        # 공개 상태에는 last_update 가 없다
        public = await (await client.get("/api/status")).json()
        assert "last_update" not in public
        assert (await do_login(client)).status == 303
        resp = await client.post("/api/action", json={"action": "update"})
        assert resp.status == 200
        await asyncio.sleep(0.1)
        assert bot.restart_calls == 0
        assert server._maintenance_busy is False
        admin = await (await client.get("/api/status")).json()
        info = admin["last_update"]
        assert info["status"] == "up-to-date"
        assert "최신" in info["message"]
        assert info["commits"] == ["최근 커밋 제목"]
        assert info["updated_at"] is not None and info["updated_at_text"]
        # 결과는 토스트처럼 사라지지 않고 상태에 남아 있다
        again = await (await client.get("/api/status")).json()
        assert again["last_update"]["status"] == "up-to-date"

    run_with_client(server, scenario)


def test_web_update_status_error_populated_and_hidden_after_logout(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_dashboard, "UPDATE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def failing_fetch(*args, **kwargs):
        return 128, "", "fatal: unable to access 'https://github.com/...': Could not resolve host"

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", failing_fetch)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        resp = await client.post("/api/action", json={"action": "update"})
        assert resp.status == 200
        await asyncio.sleep(0.1)
        assert bot.restart_calls == 0
        assert server._maintenance_busy is False
        admin = await (await client.get("/api/status")).json()
        info = admin["last_update"]
        assert info["status"] == "error"
        assert "Could not resolve host" in info["detail"]
        assert info["message"] == "업데이트 실패"
        # 로그아웃하면 관리자 전용 last_update 가 다시 숨겨진다
        await client.post("/logout")
        public = await (await client.get("/api/status")).json()
        assert "last_update" not in public

    run_with_client(server, scenario)


def test_run_bot_update_reports_stages_and_commits(tmp_path, monkeypatch):
    bot = DummyBot(tmp_path)
    stages = []

    async def fake_fetch(*args, **kwargs):
        return 0, "", ""

    async def fake_head_equal(*args, **kwargs):
        return False

    async def fake_run_git(args, **kwargs):
        if args[:2] == ["rev-parse", "HEAD"]:
            return 0, "abc1234\n", ""
        if args[0] == "log":
            return 0, "새 기능\x1f사유: 테스트\n\x1e버그 수정\x1f\x1e", ""
        return 0, "Fast-forward\n", ""

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)

    result = asyncio.run(web_dashboard.run_bot_update(bot, on_state=stages.append))
    assert [state["stage"] for state in stages] == [
        "fetching",
        "merging",
        "restarting",
        "updated",
    ]
    assert result["ok"] is True and result["status"] == "updated"
    assert result["commits"] == ["새 기능", "버그 수정"]
    assert stages[-1]["commits"] == ["새 기능", "버그 수정"]
    assert stages[-1]["version"] == "17.4"
    assert bot.restart_calls == 1


def test_persist_web_update_note_keeps_startup_channel_and_saves_note(tmp_path):
    status_path = tmp_path / ".bot_status.json"
    status_path.write_text(json.dumps({"last_alive_at": 1.0}), encoding="utf-8")
    bot = DummyBot(tmp_path)
    bot.status_file_path = str(status_path)
    bot.resolve_startup_greeting_channel_id = lambda: 777000111

    saved = web_dashboard.persist_web_update_note(
        bot, commits=["새 기능"], version="12.1"
    )
    assert saved is True
    record = json.loads(status_path.read_text(encoding="utf-8"))
    assert record["startup_channel_id"] == 777000111
    assert record["last_web_update"]["commits"] == ["새 기능"]
    assert record["last_web_update"]["version"] == "12.1"
    assert record["last_web_update"]["status"] == "updated"

    # 저장된 메모는 재시작 뒤 새 대시보드 서버의 last_update 로 이어진다
    server = make_server(bot, tmp_path)
    info = server.get_last_update()
    assert info["status"] == "updated"
    assert info["commits"] == ["새 기능"]
    assert info["version"] == "12.1"
    assert info["updated_at"] is not None and info["updated_at_text"]

    # 채널을 모르면 새 채널을 지어내지 않는다
    status_path2 = tmp_path / ".bot_status2.json"
    bot2 = DummyBot(tmp_path)
    bot2.status_file_path = str(status_path2)
    bot2.resolve_startup_greeting_channel_id = lambda: None
    web_dashboard.persist_web_update_note(bot2, commits=["x"], version="12.1")
    record2 = json.loads(status_path2.read_text(encoding="utf-8"))
    assert "startup_channel_id" not in record2
    # 생존·종료 기록을 다시 써도 시작 채널·업데이트 메모가 유지된다
    bot_module.write_status_record(
        str(status_path2),
        last_alive_at=123.0,
        startup_channel_id=777000111,
    )
    record3 = json.loads(status_path2.read_text(encoding="utf-8"))
    assert record3["startup_channel_id"] == 777000111
    assert record3["last_web_update"]["commits"] == ["x"]


# ---------------------------------------------------------------------------
# Bot UI 12.1 — 소식(CHANGELOG · 관리자 공지) · 테마/설정 · Discord OAuth2
# ---------------------------------------------------------------------------
def test_changelog_api_returns_ordered_entries_starting_with_15_4(tmp_path):
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.get("/api/changelog")
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        entries = body["entries"]
        # Bot UI 17.4: 최신 17.4 항목이 맨 위에 온다 — 가사 싱크 0.00초 고정(프레임 시계) · 쪼개진 한국어 자막 합치기 · 위치 이동 실패 복구
        assert entries[0]["version"] == "17.4"
        assert entries[0]["id"] == "v17.4"
        assert entries[0]["title"].startswith("[Bot UI 17.4]")
        assert "자막" in entries[0]["title"] and "탐색" in entries[0]["title"]
        assert any("프레임" in c and "벽시계" in c for c in entries[0]["changes"])
        assert any("일시정지" in c and "멈춰" in c for c in entries[0]["changes"])
        assert any("0.5초" in c and "실시간" in c for c in entries[0]["changes"])
        assert any("크로스페이드" in c and "구간" in c for c in entries[0]["changes"])
        assert any("쪼개" in c and "번역" in c for c in entries[0]["changes"])
        assert any("만료" in c and "복구" in c for c in entries[0]["changes"])
        assert entries[0]["date"] == "2026-12-27"
        assert entries[0]["tag"] == "업데이트" and entries[0]["custom"] is False
        assert len(entries[0]["changes"]) >= 6
        # Bot UI 17.3: 최신 17.3 항목이 맨 위에 온다 — 가사 번역 엇갈림 차단 · 다른 출처 번역 섞임 픽스 · 가사 조회 캐시 통일
        assert entries[1]["version"] == "17.3"
        assert entries[1]["id"] == "v17.3"
        assert entries[1]["title"].startswith("[Bot UI 17.3]")
        assert "번역" in entries[1]["title"] and "캐시" in entries[1]["title"]
        assert any("다른 출처" in c and "엉뚱" in c for c in entries[1]["changes"])
        assert any("섞지" in c for c in entries[1]["changes"])
        assert any("줄 수" in c and "원문" in c for c in entries[1]["changes"])
        assert any("캐시" in c and "같은" in c for c in entries[1]["changes"])
        assert any("0.00초" in c and "한 번에" in c for c in entries[1]["changes"])
        assert any("실패 이유" in c and "30분" in c for c in entries[1]["changes"])
        assert entries[1]["date"] == "2026-12-27"
        assert entries[1]["tag"] == "업데이트" and entries[1]["custom"] is False
        assert len(entries[1]["changes"]) >= 6
        # Bot UI 17.2: 최신 17.2 항목이 맨 위에 온다 — 일본어 원문 크게 + 유튜브 한국어 수동 자막 아래 사람 번역 · 0.00초 싱크 · yt-dlp 14초
        assert entries[2]["version"] == "17.2"
        assert entries[2]["id"] == "v17.2"
        assert entries[2]["title"].startswith("[Bot UI 17.2]")
        assert "원문" in entries[2]["title"] and "자막" in entries[2]["title"]
        assert any("원문" in c and "큰 글씨" in c for c in entries[2]["changes"])
        assert any("0.00초" in c for c in entries[2]["changes"])
        assert any("한국어 원곡" in c for c in entries[2]["changes"])
        assert any("14초" in c for c in entries[2]["changes"])
        assert any("14.5초" in c for c in entries[2]["changes"])
        assert entries[2]["date"] == "2026-12-27"
        assert entries[2]["tag"] == "업데이트" and entries[2]["custom"] is False
        assert len(entries[2]["changes"]) >= 7
        # Bot UI 17.1: 최신 17.1 항목이 맨 위에 온다 — 유튜브 수동 자막 yt-dlp 직통 복구 · 가사 요청 25초 대기 · Piped 2초
        assert entries[3]["version"] == "17.1"
        assert entries[3]["id"] == "v17.1"
        assert entries[3]["title"].startswith("[Bot UI 17.1]")
        assert "자막" in entries[3]["title"] and "yt-dlp" in entries[3]["title"]
        assert any("yt-dlp" in c and "수동 자막" in c for c in entries[3]["changes"])
        assert any("visionos" in c for c in entries[3]["changes"])
        assert any("8.5초" in c for c in entries[3]["changes"])
        assert any("2초" in c for c in entries[3]["changes"])
        assert any("25초" in c for c in entries[3]["changes"])
        assert any("6시간" in c for c in entries[3]["changes"])
        assert entries[3]["date"] == "2026-12-27"
        assert entries[3]["tag"] == "업데이트" and entries[3]["custom"] is False
        assert len(entries[3]["changes"]) >= 7
        # Bot UI 17.0: 두 번째 항목 — 가사 번역 60초 멈춤 픽스 · 가사 즉시 표시 · 출처 배지 · 리퀴드 글래스 토글
        assert entries[4]["version"] == "17.0"
        assert entries[4]["id"] == "v17.0"
        assert entries[4]["title"].startswith("[Bot UI 17.0]")
        assert "번역" in entries[4]["title"] and "리퀴드 글래스" in entries[4]["title"]
        assert any("10초" in c and "생각 토큰" in c for c in entries[4]["changes"])
        assert any("원문 가사" in c and "먼저" in c for c in entries[4]["changes"])
        assert any("출처" in c and "배지" in c for c in entries[4]["changes"])
        assert any("리퀴드 글래스" in c and "저사양 그래픽 모드" in c for c in entries[4]["changes"])
        assert any("2.5초" in c for c in entries[4]["changes"])
        assert any("시간이 초과" in c and "자동으로 다시 시도" in c for c in entries[4]["changes"])
        assert entries[4]["date"] == "2026-12-27"
        assert entries[4]["tag"] == "업데이트" and entries[4]["custom"] is False
        assert len(entries[4]["changes"]) >= 8
        # Bot UI 16.9: 최신 16.9 항목이 맨 위에 온다 — 모든 유튜브 영상 수동 자막(CC) 무조건 1순위 · 제미나이 가사 번역 안정화
        assert entries[5]["version"] == "16.9"
        assert entries[5]["id"] == "v16.9"
        assert entries[5]["title"].startswith("[Bot UI 16.9]")
        assert "자막" in entries[5]["title"] and "번역" in entries[5]["title"]
        assert any("수동 자막" in c and "먼저" in c for c in entries[5]["changes"])
        assert any("3.5초" in c and "가사 검색" in c for c in entries[5]["changes"])
        assert any("세로줄" in c and "괄호" in c for c in entries[5]["changes"])
        assert any("8192" in c for c in entries[5]["changes"])
        assert any("둘로 나눠" in c and "제미나이" in c for c in entries[5]["changes"])
        assert any("자동 생성 자막" in c for c in entries[5]["changes"])
        assert any("HTTP 429" in c and "경고" in c for c in entries[5]["changes"])
        assert any("Termux" in c and "폴백 경고" in c for c in entries[5]["changes"])
        assert entries[5]["date"] == "2026-12-27"
        assert entries[5]["tag"] == "업데이트" and entries[5]["custom"] is False
        assert len(entries[5]["changes"]) >= 8
        # Bot UI 16.8: 최신 16.8 항목이 맨 위에 온다 — 고해상도 실키 보케 블러 · 2패스 블러 · Piped 자막 조회
        assert entries[6]["version"] == "16.8"
        assert entries[6]["id"] == "v16.8"
        assert entries[6]["title"].startswith("[Bot UI 16.8]")
        assert "블러" in entries[6]["title"] and "자막" in entries[6]["title"]
        assert any("640×360" in c and "고화질" in c for c in entries[6]["changes"])
        assert any("1280×720" in c and "960×540" in c and "0.92" in c for c in entries[6]["changes"])
        assert any("WebP" in c and "JPEG" in c for c in entries[6]["changes"])
        assert any("두 번" in c and "가장자리" in c for c in entries[6]["changes"])
        assert any("36픽셀" in c for c in entries[6]["changes"])
        assert any("뮤직 대시보드" in c and "전체화면" in c for c in entries[6]["changes"])
        assert any("Piped" in c and "3.5초" in c for c in entries[6]["changes"])
        assert any("Piped" in c and "6초" in c and "경고" in c for c in entries[6]["changes"])
        assert entries[6]["date"] == "2026-12-27"
        assert entries[6]["tag"] == "업데이트" and entries[6]["custom"] is False
        assert len(entries[6]["changes"]) >= 8
        # Bot UI 16.7: 두 번째 항목 — 배경 블러 매끄럽게 · 유튜브 자막 보강 · 가사 번역 말투 통일 · 로딩 속도
        assert entries[7]["version"] == "16.7"
        assert entries[7]["id"] == "v16.7"
        assert entries[7]["title"].startswith("[Bot UI 16.7]")
        assert "블러" in entries[7]["title"] and "번역" in entries[7]["title"]
        assert any("브라우저" in c and "검게" in c for c in entries[7]["changes"])
        assert any("30퍼센트" in c and "부드럽" in c for c in entries[7]["changes"])
        assert any("대시보드" in c and "똑같" in c for c in entries[7]["changes"])
        assert any("깜빡이지" in c for c in entries[7]["changes"])
        assert any("모바일" in c and "버튼" in c for c in entries[7]["changes"])
        assert any("지역 표기" in c for c in entries[7]["changes"])
        assert any("크레딧" in c for c in entries[7]["changes"])
        assert any("존댓말" in c and "반말" in c for c in entries[7]["changes"])
        assert any("취소" in c and "가사" in c for c in entries[7]["changes"])
        assert any("영상 번호" in c for c in entries[7]["changes"])
        assert entries[7]["date"] == "2026-12-27"
        assert entries[7]["tag"] == "업데이트" and entries[7]["custom"] is False
        assert len(entries[7]["changes"]) >= 8
        # Bot UI 16.6: 세 번째 항목 — 유튜브 수동 자막 가사 · 썸네일 프록시 · 제미나이 기본 모델
        assert entries[8]["version"] == "16.6"
        assert entries[8]["id"] == "v16.6"
        assert entries[8]["title"].startswith("[Bot UI 16.6]")
        assert "자막" in entries[8]["title"] and "번역" in entries[8]["title"]
        assert any("유튜브" in c and "수동 자막" in c for c in entries[8]["changes"])
        assert any("사람" in c and "한국어 번역" in c for c in entries[8]["changes"])
        assert any("썸네일 프록시" in c and "블러" in c for c in entries[8]["changes"])
        assert any("저사양" in c and "안내" in c for c in entries[8]["changes"])
        assert any("gemini-3.8-flash" in c for c in entries[8]["changes"])
        assert entries[8]["date"] == "2026-12-27"
        assert entries[8]["tag"] == "업데이트" and entries[8]["custom"] is False
        assert len(entries[8]["changes"]) >= 8
        # Bot UI 16.5: 네 번째 항목 — 한국어 곡명 영문 제목 자동 재검색 · 가사 없음 안내 가운데 정렬
        assert entries[9]["version"] == "16.5"
        assert entries[9]["id"] == "v16.5"
        assert entries[9]["title"].startswith("[Bot UI 16.5]")
        assert "가사" in entries[9]["title"] and "검색" in entries[9]["title"]
        assert any("한국어 곡명" in c and "영어" in c and "다시 검색" in c for c in entries[9]["changes"])
        assert any("24시간" in c and "번역" in c for c in entries[9]["changes"])
        assert any("I'll" in c and "arrest you" in c for c in entries[9]["changes"])
        assert any("6초" in c and "다른 곡" in c for c in entries[9]["changes"])
        assert any("괄호" in c and "영문 제목" in c for c in entries[9]["changes"])
        assert any("가운데" in c and "안내 문구" in c for c in entries[9]["changes"])
        assert any("헤더" in c and "한 줄" in c for c in entries[9]["changes"])
        assert entries[9]["date"] == "2026-12-27"
        assert entries[9]["tag"] == "업데이트" and entries[9]["custom"] is False
        assert len(entries[9]["changes"]) >= 7
        # (Bot UI 17.4 추가로 한 칸씩 밀림) 이 아래는 16.3 · 16.2 이전부터 쓰던 순서 그대로 — 17.3 · 17.2 · 17.1 · 17.0 · 16.9 · 16.8 · 16.7 · 16.6 · 16.5 · 16.4 항목 열 개가 맨 위에 더해진 만큼 건너뛴다
        entries = [e for e in entries[10:] if e.get("version") not in ("16.4", "16.3")]
        # Bot UI 16.2: 두 번째 항목 — 시적인 가사 번역 · 다른 가사 후보 · 폴드 검색 겹침 수정
        assert entries[0]["version"] == "16.2"
        assert entries[0]["id"] == "v16.2"
        assert entries[0]["title"].startswith("[Bot UI 16.2]")
        assert "가사" in entries[0]["title"] and "번역" in entries[0]["title"]
        assert any("번역" in c and "제미나이" in c for c in entries[0]["changes"])
        assert any("한국어" in c and "줄마다" in c for c in entries[0]["changes"])
        assert any("다른 가사" in c for c in entries[0]["changes"])
        assert any("검색" in c and "사이드바" in c for c in entries[0]["changes"])
        assert any("배경" in c and "블러" in c for c in entries[0]["changes"])
        assert entries[0]["date"] == "2026-12-27"
        assert entries[0]["tag"] == "업데이트" and entries[0]["custom"] is False
        assert len(entries[0]["changes"]) >= 8
        # Bot UI 16.1: 세 번째 항목 — 폴드 검색 복구 · 가사 싱크 조절 · 전체화면 가사 배경
        assert entries[1]["version"] == "16.1"
        assert entries[1]["id"] == "v16.1"
        assert entries[1]["title"].startswith("[Bot UI 16.1]")
        assert "폴드" in entries[1]["title"] and "검색" in entries[1]["title"]
        assert any("싱크" in c and "조절" in c for c in entries[1]["changes"])
        assert any("배경" in c and "블러" in c for c in entries[1]["changes"])
        assert any("검색 아이콘" in c and "돌아왔" in c for c in entries[1]["changes"])
        assert entries[1]["date"] == "2026-12-27"
        assert entries[1]["tag"] == "업데이트" and entries[1]["custom"] is False
        assert len(entries[1]["changes"]) >= 8
        # Bot UI 16.0: 최신 16.0 항목이 맨 위에 온다 — 읽기 쉬운 평문 한국어 (별표·백틱·코드 조각 없음)
        assert entries[2]["version"] == "16.0"
        assert entries[2]["id"] == "v16.0"
        assert entries[2]["title"].startswith("[Bot UI 16.0]")
        assert "가사" in entries[2]["title"] and "번역" in entries[2]["title"]
        assert any("한국어 뜻" in c and "가사" in c for c in entries[2]["changes"])
        assert any("가사 배경" in c for c in entries[2]["changes"])
        assert any("배경" in c and "고정" in c for c in entries[2]["changes"])
        assert any("절전" in c for c in entries[2]["changes"])
        assert any("72시간 상태 막대" in c for c in entries[2]["changes"])
        assert any("로그아웃" in c and "설정 창" in c for c in entries[2]["changes"])
        assert entries[2]["date"] == "2026-12-27"
        assert entries[2]["tag"] == "업데이트" and entries[2]["custom"] is False
        assert len(entries[2]["changes"]) >= 8
        # Bot UI 15.5: 최신 15.5 항목 — 읽기 쉬운 평문 한국어 (별표·백틱·코드 조각 없음)
        assert entries[3]["version"] == "15.5"
        assert entries[3]["id"] == "v15.5"
        assert entries[3]["title"].startswith("[Bot UI 15.5]")
        assert "플레이어 바" in entries[3]["title"] and "음량" in entries[3]["title"]
        assert any("플레이어 바" in c for c in entries[3]["changes"])
        assert any("100%" in c and "음량" in c for c in entries[3]["changes"])
        assert any("캡슐" in c and "손가락" in c for c in entries[3]["changes"])
        assert any("가사" in c and "원곡" in c for c in entries[3]["changes"])
        assert entries[3]["date"] == "2026-12-27"
        assert entries[3]["tag"] == "업데이트" and entries[3]["custom"] is False
        assert len(entries[3]["changes"]) >= 6
        # Bot UI 15.4: 읽기 쉬운 평문 한국어 (별표·백틱·코드 조각 없음)
        assert entries[4]["version"] == "15.4"
        assert entries[4]["id"] == "v15.4"
        assert entries[4]["title"].startswith("[Bot UI 15.4]")
        assert "폴드" in entries[4]["title"] and "유리 캡슐" in entries[4]["title"]
        assert any("아이콘" in c and "사라지지" in c for c in entries[4]["changes"])
        assert any("유리 캡슐" in c for c in entries[4]["changes"])
        assert any("새 업데이트" in c and "버전" in c for c in entries[4]["changes"])
        assert any("디스코드" in c and "안내" in c for c in entries[4]["changes"])
        assert any("소식" in c for c in entries[4]["changes"])
        assert entries[4]["date"] == "2026-12-27"
        assert entries[4]["tag"] == "업데이트" and entries[4]["custom"] is False
        assert len(entries[4]["changes"]) >= 8
        # 최근 15개 항목(16.1 ~ 13.5)은 평문 한국어만 — ** · ` · html[ · CSS 중괄호 · 함수 호출() 이 한 글자도 없다
        for recent in entries[:16]:
            blob = recent["title"] + "\n" + recent["summary"] + "\n" + "\n".join(recent["changes"])
            for forbidden in ("**", "`", "html[", "data-", "{", "}", "();", "px;", "@media"):
                assert forbidden not in blob, (recent["version"], forbidden)
            assert recent["summary"].strip() and 20 <= len(recent["summary"]) <= 400, recent["version"]
        # Bot UI 15.3: 폴드 사이드바 열고 닫기 · 유리 질감 복원 · 열어 둔 채 스크롤
        assert entries[5]["version"] == "15.3"
        assert entries[5]["id"] == "v15.3"
        assert entries[5]["title"].startswith("[Bot UI 15.3]")
        assert "폴드" in entries[5]["title"] and "유리" in entries[5]["title"]
        assert any("부드럽게" in c for c in entries[5]["changes"])
        assert any("유리" in c for c in entries[5]["changes"])
        assert any("스크롤" in c for c in entries[5]["changes"])
        assert entries[5]["date"] == "2026-12-27"
        assert entries[5]["tag"] == "업데이트" and entries[5]["custom"] is False
        assert len(entries[5]["changes"]) >= 8
        # Bot UI 15.2: 폴드 접이식 사이드바 · 무채색 아이콘 · 유리 블러 · 설정 글씨
        assert entries[6]["version"] == "15.2"
        assert entries[6]["id"] == "v15.2"
        assert entries[6]["title"].startswith("[Bot UI 15.2]")
        assert "폴드" in entries[6]["title"] and "아이콘" in entries[6]["title"]
        assert any("아이콘" in c for c in entries[6]["changes"])
        assert any("펼쳐" in c for c in entries[6]["changes"])
        assert any("무채색" in c for c in entries[6]["changes"])
        assert any("유리" in c for c in entries[6]["changes"])
        assert any("설정" in c for c in entries[6]["changes"])
        assert entries[6]["date"] == "2026-12-27"
        assert entries[6]["tag"] == "업데이트" and entries[6]["custom"] is False
        assert len(entries[6]["changes"]) >= 8
        # Bot UI 15.1: 폴드 전용 화면 배치 · 전체화면 가사 배경 · 가사 누르면 탐색 · 크로스페이드 타이밍
        assert entries[7]["version"] == "15.1"
        assert entries[7]["id"] == "v15.1"
        assert entries[7]["title"].startswith("[Bot UI 15.1]")
        assert "폴드" in entries[7]["title"] and "크로스페이드" in entries[7]["title"]
        assert any("폴드" in c for c in entries[7]["changes"])
        assert any("전체화면 가사" in c for c in entries[7]["changes"])
        assert any("가사 줄을 누르면" in c for c in entries[7]["changes"])
        assert any("크로스페이드" in c for c in entries[7]["changes"])
        assert any("검색 알약" in c for c in entries[7]["changes"])
        assert entries[7]["date"] == "2026-12-27"
        assert entries[7]["tag"] == "업데이트" and entries[7]["custom"] is False
        assert len(entries[7]["changes"]) >= 8
        # Bot UI 15.0: 한국 신곡 가사 · 대기열 아래 가사 카드 · 전체화면 · 가사 스타일
        assert entries[8]["version"] == "15.0"
        assert entries[8]["id"] == "v15.0"
        assert entries[8]["title"].startswith("[Bot UI 15.0]")
        assert "가사" in entries[8]["title"] and "전체화면" in entries[8]["title"]
        assert any("한국 신곡" in c for c in entries[8]["changes"])
        assert any("대기열 바로 아래" in c for c in entries[8]["changes"])
        assert any("전체화면 가사" in c for c in entries[8]["changes"])
        assert any("가사 스타일" in c or "가사 글씨" in c for c in entries[8]["changes"])
        assert any("가사 줄을 누르면" in c for c in entries[8]["changes"])
        assert entries[8]["date"] == "2026-12-27"
        assert entries[8]["tag"] == "업데이트" and entries[8]["custom"] is False
        assert len(entries[8]["changes"]) >= 8
        # 14.5 — 실시간 싱크 가사 · 그래픽 부담 줄이기
        assert entries[9]["version"] == "14.5"
        assert entries[9]["id"] == "v14.5"
        assert entries[9]["title"].startswith("[Bot UI 14.5]")
        assert "가사" in entries[9]["title"] and "그래픽" in entries[9]["title"]
        assert any("싱크 가사" in c or "가사 줄" in c for c in entries[9]["changes"])
        assert any("그래픽" in c for c in entries[9]["changes"])
        assert entries[9]["date"] == "2026-12-27"
        assert entries[9]["tag"] == "업데이트" and entries[9]["custom"] is False
        assert len(entries[9]["changes"]) >= 8
        # 14.4 — 크로스페이드 (기본 3초 · 0~10초 · 대시보드에서 조절)
        assert entries[10]["version"] == "14.4"
        assert entries[10]["id"] == "v14.4"
        assert entries[10]["title"].startswith("[Bot UI 14.4]")
        assert "크로스페이드" in entries[10]["title"]
        assert any("크로스페이드" in c for c in entries[10]["changes"])
        assert any("?크로스페이드" in c for c in entries[10]["changes"])
        assert any("3초" in c for c in entries[10]["changes"])
        assert entries[10]["date"] == "2026-12-27"
        assert entries[10]["tag"] == "업데이트" and entries[10]["custom"] is False
        assert len(entries[10]["changes"]) >= 8
        # 14.3 — 갤럭시 Z 폴드 전용 화면 · 반복 재생 바로 시작
        assert entries[11]["version"] == "14.3"
        assert entries[11]["id"] == "v14.3"
        assert entries[11]["title"].startswith("[Bot UI 14.3]")
        assert "폴드" in entries[11]["title"]
        assert any("폴드" in c for c in entries[11]["changes"])
        assert any("반복 재생" in c for c in entries[11]["changes"])
        assert entries[11]["date"] == "2026-12-27"
        assert entries[11]["tag"] == "업데이트" and entries[11]["custom"] is False
        assert len(entries[11]["changes"]) >= 8
        # 14.2 — 사이드바 메뉴 설명 · 잘 보이는 글씨 · 그래픽 사용량 줄이기
        assert entries[12]["version"] == "14.2"
        assert entries[12]["id"] == "v14.2"
        assert entries[12]["title"].startswith("[Bot UI 14.2]")
        assert "사이드바" in entries[12]["title"] and "그래픽" in entries[12]["title"]
        assert any("한 줄 설명" in c for c in entries[12]["changes"])
        assert any("접이식 안내" in c for c in entries[12]["changes"])
        assert any("그래픽" in c for c in entries[12]["changes"])
        assert entries[12]["date"] == "2026-12-27"
        assert entries[12]["tag"] == "업데이트" and entries[12]["custom"] is False
        assert len(entries[12]["changes"]) >= 8
        # 14.1 — 그래픽 사용량 급증 해결 · 저사양 모드 멈춤 핫픽스
        assert entries[13]["version"] == "14.1"
        assert entries[13]["id"] == "v14.1"
        assert entries[13]["title"].startswith("[Bot UI 14.1]")
        assert "그래픽" in entries[13]["title"] and "핫픽스" in entries[13]["title"]
        assert any("그래픽 사용량" in c for c in entries[13]["changes"])
        assert any("저사양 모드" in c for c in entries[13]["changes"])
        assert any("유리 블러" in c for c in entries[13]["changes"])
        assert entries[13]["date"] == "2026-12-27"
        assert entries[13]["tag"] == "업데이트" and entries[13]["custom"] is False
        assert len(entries[13]["changes"]) >= 8
        # 14.0 — 빠른 로딩 · 30일 로그인 · 유리 투명도 · 허용 사용자 관리
        assert entries[14]["version"] == "14.0"
        assert entries[14]["id"] == "v14.0"
        assert entries[14]["title"].startswith("[Bot UI 14.0]")
        assert "로딩" in entries[14]["title"] and "유리 투명도" in entries[14]["title"]
        assert any("빠르게 열려요" in c for c in entries[14]["changes"])
        assert any("30일" in c for c in entries[14]["changes"])
        assert any("유리 투명도" in c for c in entries[14]["changes"])
        assert any("허용 사용자" in c for c in entries[14]["changes"])
        assert entries[14]["date"] == "2026-12-26"
        assert entries[14]["tag"] == "업데이트" and entries[14]["custom"] is False
        assert len(entries[14]["changes"]) >= 8
        # 13.5 — 휴대폰 검색 버튼 · 전체 화면 검색 · 저사양 모드 개선
        assert entries[15]["version"] == "13.5"
        assert entries[15]["id"] == "v13.5"
        assert entries[15]["title"].startswith("[Bot UI 13.5]")
        assert "검색" in entries[15]["title"] and "저사양" in entries[15]["title"]
        assert any("검색 버튼" in c for c in entries[15]["changes"])
        assert any("최근에 검색한" in c for c in entries[15]["changes"])
        assert any("저사양 모드" in c for c in entries[15]["changes"])
        assert entries[15]["date"] == "2026-12-26"
        assert entries[15]["tag"] == "업데이트" and entries[15]["custom"] is False
        assert len(entries[15]["changes"]) >= 8
        # 13.4 항목은 그대로 남아 있다 — 적응형 앰비언트 캔버스 + Blob object URL RAM 수정
        assert entries[16]["version"] == "13.4"
        assert entries[16]["id"] == "v13.4"
        assert entries[16]["title"].startswith("[Bot UI 13.4]")
        assert "적응형" in entries[16]["title"] and "960×540" in entries[16]["title"]
        assert any("AMBIENT_TIER_CRISP" in change and "960×540" in change for change in entries[16]["changes"])
        assert any("640×360" in change for change in entries[16]["changes"])
        assert any("240×135" in change for change in entries[16]["changes"])
        assert any("0.55" in change for change in entries[16]["changes"])
        assert any("0.88" in change for change in entries[16]["changes"])
        assert any("0.75" in change for change in entries[16]["changes"])
        assert any("maxresdefault" in change for change in entries[16]["changes"])
        assert any("toBlob" in change and "createObjectURL" in change for change in entries[16]["changes"])
        assert any("revokeObjectURL" in change for change in entries[16]["changes"])
        assert any("AMBIENT_CACHE_LIMIT = 3" in change for change in entries[16]["changes"])
        assert any("canvas.width = 0" in change for change in entries[16]["changes"])
        assert entries[16]["date"] == "2026-12-26"
        assert entries[16]["tag"] == "업데이트" and entries[16]["custom"] is False
        assert len(entries[16]["changes"]) >= 8
        # 13.3 항목은 그대로 남아 있다
        assert entries[17]["version"] == "13.3"
        assert entries[17]["id"] == "v13.3"
        assert entries[17]["title"].startswith("[Bot UI 13.3]")
        assert "컴팩트" in entries[17]["title"] and "그리드" in entries[17]["title"]
        assert any("repeat(2, minmax(0, 1fr))" in change for change in entries[17]["changes"])
        assert any("repeat(4, minmax(0, 1fr))" in change for change in entries[17]["changes"])
        assert any("contain: layout paint" in change for change in entries[17]["changes"])
        assert any("window.innerWidth > 640" in change for change in entries[17]["changes"])
        assert any("Malgun Gothic" in change for change in entries[17]["changes"])
        assert entries[17]["date"] == "2026-12-26"
        assert entries[17]["tag"] == "업데이트" and entries[17]["custom"] is False
        assert len(entries[17]["changes"]) >= 8
        # 13.2 · 13.1 · 13.0 · 12.5 · 12.4 · 12.3 · 12.2 · 12.1 · 12.0 항목은 그대로 남아 있다
        assert entries[18]["version"] == "13.2"
        assert entries[18]["id"] == "v13.2"
        assert entries[18]["title"].startswith("[Bot UI 13.2]")
        assert "슬라이딩" in entries[18]["title"] and "세그먼트" in entries[18]["title"]
        assert any("#motion-preview" in change for change in entries[18]["changes"])
        assert any("seg-glass-pill" in change for change in entries[18]["changes"])
        assert any("translate3d" in change for change in entries[18]["changes"])
        assert any("data-src" in change for change in entries[18]["changes"])
        assert any("renderPlayer" in change for change in entries[18]["changes"])
        assert any("syncSearchAddButtons" in change for change in entries[18]["changes"])
        assert entries[18]["date"] == "2026-12-26"
        assert entries[18]["date_text"] == "12. 26."
        assert entries[18]["date_full"] == "2026년 12월 26일"
        assert entries[18]["tag"] == "업데이트" and entries[18]["custom"] is False
        assert len(entries[18]["changes"]) >= 8
        assert entries[19]["version"] == "13.1"
        assert entries[19]["id"] == "v13.1"
        assert entries[19]["title"].startswith("[Bot UI 13.1]")
        assert "초경량" in entries[19]["title"] and "라이트" in entries[19]["title"]
        assert any('createElement("canvas")' in change for change in entries[19]["changes"])
        assert any("192×108" in change for change in entries[19]["changes"])
        assert any("crossOrigin" in change for change in entries[19]["changes"])
        assert any("PROGRESS_TICK_MS" in change for change in entries[19]["changes"])
        assert any("renderUptime" in change for change in entries[19]["changes"])
        assert any("AMBIENT_CACHE_LIMIT" in change for change in entries[19]["changes"])
        assert any("#e7edf6" in change for change in entries[19]["changes"])
        assert any("#27272a" in change for change in entries[19]["changes"])
        assert any("nav-glass-pill" in change for change in entries[19]["changes"])
        assert any("mtab-glass-pill" in change for change in entries[19]["changes"])
        assert entries[19]["date"] == "2026-12-26"
        assert entries[19]["date_text"] == "12. 26."
        assert entries[19]["date_full"] == "2026년 12월 26일"
        assert len(entries[19]["changes"]) >= 8
        assert entries[20]["version"] == "13.0"
        assert entries[20]["id"] == "v13.0"
        assert entries[20]["title"].startswith("[Bot UI 13.0]")
        assert "리퀴드 글래스" in entries[20]["title"]
        assert any("nav-glass-pill" in change for change in entries[20]["changes"])
        assert any("저사양 그래픽 모드" in change for change in entries[20]["changes"])
        assert any("maxresdefault" in change for change in entries[20]["changes"])
        assert any("is-closing" in change for change in entries[20]["changes"])
        assert entries[21]["version"] == "12.5"
        assert entries[21]["id"] == "v12.5"
        assert entries[21]["title"].startswith("[Bot UI 12.5]")
        assert "리퀴드 글래스" in entries[21]["title"] and "검색창" in entries[21]["title"]
        assert any("520px" in change for change in entries[21]["changes"])
        assert any("backdrop-filter" in change for change in entries[21]["changes"])
        assert any(".dashboard_sessions.json" in change for change in entries[21]["changes"])
        assert any("Escape" in change for change in entries[21]["changes"])
        assert entries[22]["version"] == "12.4"
        assert entries[22]["id"] == "v12.4"
        assert entries[22]["title"].startswith("[Bot UI 12.4]")
        assert "WebSocket" in entries[22]["title"] and "검색" in entries[22]["title"]
        assert any("WebSocket" in change and "/ws/control" in change for change in entries[22]["changes"])
        assert any("250ms" in change for change in entries[22]["changes"])
        assert any("지연 Track" in change for change in entries[22]["changes"])
        assert entries[23]["version"] == "12.3"
        assert entries[23]["id"] == "v12.3"
        assert entries[23]["title"].startswith("[Bot UI 12.3]")
        assert "검색" in entries[23]["title"] and "재생" in entries[23]["title"]
        assert any("음성 채널" in change for change in entries[23]["changes"])
        assert entries[24]["version"] == "12.2"
        assert entries[24]["id"] == "v12.2"
        assert "72시간" in entries[24]["title"]
        assert "가동률" in entries[24]["title"]
        assert entries[25]["version"] == "12.1"
        assert entries[25]["id"] == "v12.1"
        assert "설정" in entries[25]["title"]
        assert entries[26]["version"] == "12.0"
        assert entries[26]["id"] == "v12.0"
        assert "배속" in entries[26]["title"]
        versions = [entry["version"] for entry in entries if entry["version"]]
        assert versions[:26] == ["16.2", "16.1", "16.0", "15.5", "15.4", "15.3", "15.2", "15.1", "15.0", "14.5", "14.4", "14.3", "14.2", "14.1", "14.0", "13.5", "13.4", "13.3", "13.2", "13.1", "13.0", "12.5", "12.4", "12.3", "12.2", "12.1"]
        assert "12.0" in versions
        for expected in ("11.0", "10.5", "10.4", "10.3", "10.2", "10.1"):
            assert expected in versions
        for entry in entries:
            assert entry["title"] and entry["date_text"] and entry["date_full"]
            assert isinstance(entry["changes"], list) and entry["changes"]
        assert body["latest_version"] == "17.4"

    run_with_client(server, scenario)


def test_dashboard_12_0_has_news_tab_settings_theme_and_red_dot_ui():
    import esprima

    pub = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=False, bot_name="리마인")
    adm = web_dashboard.render_dashboard_html("Bot UI 12.4", authenticated=True, bot_name="리마인")
    for page in (pub, adm):
        # 4탭(뮤직 · 소식 · 상태 · 관리) — 데스크톱 사이드바와 모바일 하단 탭 바 모두
        for tab in ("music", "news", "status", "admin"):
            assert re.search(r'class="nav-btn[^"]*" data-tab="%s"' % tab, page), tab
            assert re.search(r'class="mtab[^"]*" data-tab="%s"' % tab, page), tab
        assert 'data-panel="news"' in page and 'aria-label="소식"' in page
        # 소식 글자 바로 옆 빨간 점 — 데스크톱(사이드바) + 모바일(하단 탭 바)
        assert re.search(
            r'<span class="nav-label">소식<span class="red-dot nav-dot" id="news-dot"[^>]*hidden',
            page,
        )
        assert re.search(
            r'<span class="mtab-label">소식<span class="red-dot mtab-dot" id="news-dot-m"[^>]*hidden',
            page,
        )
        assert "--notice-red: #ff3b30;" in page
        assert ".red-dot {" in page and "width: 7px; height: 7px;" in page
        # 읽음/안 읽음 localStorage + 상세 보기 + 빨간 점 토글
        for needle in (
            "botui_seen_updates",
            "function markNewsSeen(entry)",
            "function updateNewsDots()",
            "function openNewsDetail(entry)",
            "function closeNewsDetail()",
            "loadChangelog()",
            "/api/changelog",
            'id="news-back"',
            'id="news-detail"',
            "function renderNewsList()",
        ):
            assert needle in page, needle
        # ⚙️ 설정 버튼(사이드바 + 모바일 헤더) → 설정 모달 · 테마 3-way · 로그아웃
        for needle in (
            'id="settings-btn"',
            'class="side-settings-gear"',
            '</svg>설정</button>',
            'id="settings-btn-m"',
            'id="settings-modal"',
            'data-theme-option="dark"',
            'data-theme-option="light"',
            'data-theme-option="system"',
            "다크",
            "라이트",
            "시스템",
            "botui_theme",
            'data-theme="light"',
            'id="settings-logout-btn"',
            "/api/logout",
        ):
            assert needle in page, needle
        # 테마 깜빡임 방지: <head> 안 인라인 스크립트가 <style> 보다 먼저 실행된다
        head = page.split("</head>", 1)[0]
        assert head.index("botui_theme") < head.index("<style>")
        assert 'document.documentElement.setAttribute("data-theme", resolved);' in head
        assert 'setAttribute("data-theme-pref", pref);' in head
        # 라이트 테마 변수 (배경·표면·글자·강조)
        assert '[data-theme="light"] {' in page
        light_block = page.split('[data-theme="light"] {', 1)[1].split("}", 1)[0]
        for var in ("--bg:", "--surface-card:", "--text:", "--card:", "--border:", "--white:", "--ink:"):
            assert var in light_block, var
        # 소식 읽음 처리는 localStorage 의 botui_seen_updates 를 쓰고, 다 읽으면 점을 숨긴다
        assert 'var SEEN_UPDATES_KEY = "botui_seen_updates";' in page
        assert "dot.hidden = !hasUnread;" in page
        assert "window.__botuiApplyNews = function (entries)" in page
        # JS 문법 검증
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)
    # 관리자 페이지에만 소식 작성 카드 + 삭제 버튼 JS
    for needle in (
        'id="notice-form"',
        'id="notice-title"',
        'id="notice-body"',
        'id="notice-tag"',
        'id="notice-submit"',
        "소식 작성",
        'option value="공지"',
        'option value="업데이트"',
        "function renderNoticeManager(entries)",
        "function initNoticeManager()",
        "/api/notices",
    ):
        assert needle in adm, needle
    assert 'id="notice-form"' not in pub
    assert "function renderNoticeManager" not in pub


def test_admin_notices_crud_persist_to_notices_json_and_appear_in_changelog(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)
    notices_path = tmp_path / ".notices.json"

    async def scenario(client):
        # 미인증 요청은 401
        unauth = await client.post("/api/notices", json={"title": "t", "body": "b"})
        assert unauth.status == 401
        unauth_del = await client.delete("/api/notices/notice-abc")
        assert unauth_del.status == 401
        assert not notices_path.exists()

        assert (await do_login(client)).status == 303
        # 빈 제목 · 빈 내용은 400
        assert (await client.post("/api/notices", json={"title": "  ", "body": "내용"})).status == 400
        assert (await client.post("/api/notices", json={"title": "제목", "body": "  "})).status == 400

        created = await client.post(
            "/api/notices",
            json={
                "title": "서버 점검 안내",
                "body": "오늘 밤 11시에 점검해요.\n잠시 끊겨요.",
                "tag": "공지",
            },
        )
        assert created.status == 200
        body = await created.json()
        assert body["ok"] is True
        notice = body["notice"]
        assert notice["id"].startswith("notice-")
        assert notice["title"] == "서버 점검 안내"
        assert notice["tag"] == "공지"
        assert notice["custom"] is True
        assert notice["date"] and notice["date_text"]
        # .notices.json 파일에 원자적으로 저장됐다
        assert notices_path.exists()
        stored = json.loads(notices_path.read_text(encoding="utf-8"))
        assert stored["notices"][0]["id"] == notice["id"]
        for key in ("id", "title", "body", "date", "created_at", "tag"):
            assert key in stored["notices"][0], key
        # entries 맨 위에 사용자 소식이 온다
        assert body["entries"][0]["id"] == notice["id"]
        assert body["entries"][0]["custom"] is True
        assert any(e["version"] == "12.1" for e in body["entries"])

        # 로그아웃해도 공개 /api/changelog 에서 보인다
        await client.post("/api/logout")
        public = await (await client.get("/api/changelog")).json()
        assert public["entries"][0]["id"] == notice["id"]
        assert public["entries"][0]["body"].startswith("오늘 밤 11시")
        assert public["entries"][0]["tag"] == "공지"

        # 삭제는 관리자만 — 다시 로그인해서 삭제
        assert (await client.delete("/api/notices/" + notice["id"])).status == 401
        assert (await do_login(client)).status == 303
        wrong = await client.delete("/api/notices/notice-nope")
        assert wrong.status == 404
        deleted = await client.delete("/api/notices/" + notice["id"])
        assert deleted.status == 200
        del_body = await deleted.json()
        assert del_body["ok"] is True and del_body["deleted"] == notice["id"]
        assert not any(e["id"] == notice["id"] for e in del_body["entries"])
        # CHANGELOG.json 항목은 지워지지 않는다
        assert any(
            e["version"] == "12.1" and e["custom"] is False for e in del_body["entries"]
        )
        stored_after = json.loads(notices_path.read_text(encoding="utf-8"))
        assert stored_after["notices"] == []
        # 공개 목록에서도 사라진다
        public_after = await (await client.get("/api/changelog")).json()
        assert not any(e["id"] == notice["id"] for e in public_after["entries"])

    run_with_client(server, scenario)


def test_discord_oauth_falls_back_gracefully_when_env_missing(tmp_path):
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)  # DISCORD_CLIENT_ID / SECRET 없음

    async def scenario(client):
        login = await client.get("/api/auth/login", allow_redirects=False)
        assert login.status == 503
        body = await login.json()
        assert body["ok"] is False
        assert "DISCORD_CLIENT_ID" in body["error"]
        callback = await client.get(
            "/api/auth/callback?code=x&state=y", allow_redirects=False
        )
        assert callback.status == 503
        status = await (await client.get("/api/status")).json()
        assert status["user"] is None
        assert status["discord_oauth"]["configured"] is False
        # 대시보드 HTML 은 기존처럼 공개 모드로 동작한다 (로그인 버튼은 설정 안내만)
        page = await (await client.get("/")).text()
        assert 'id="login-gate"' not in page
        assert 'class="app"' in page
        assert 'id="discord-login-btn"' in page
        assert 'id="settings-login-note"' in page
        assert "Discord 로그인은 .env 에 DISCORD_CLIENT_ID" in page

    run_with_client(server, scenario)


def test_discord_oauth_login_callback_session_guild_filter_requester_and_logout(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    guild_a, _ca, _cb, _vca = make_guild_with_channels(
        guild_id=1111111111111111111, name="춘천 서버"
    )
    guild_b, _cb2, _cc2, _vcb = make_guild_with_channels(
        guild_id=2222222222222222222, name="서울 서버"
    )
    bot = DummyBot(tmp_path, guilds=[guild_a, guild_b])
    bot.next_tracks = [make_track("사용자가 신청한 곡")]
    # Bot UI 12.4: Discord 로그인 사용자가 음성 채널에 있어야 곡을 담을 수 있다
    oauth_user_id = 555444333222111000
    oauth_member = types.SimpleNamespace(
        id=oauth_user_id, voice=types.SimpleNamespace(channel=_cc2)
    )
    guild_b.get_member = lambda member_id: (
        oauth_member if int(member_id) == oauth_user_id else None
    )
    env = {
        "DISCORD_CLIENT_ID": "1555953956918919199",
        "DISCORD_CLIENT_SECRET": "discord-client-secret-SENTINEL",
        "DISCORD_REDIRECT_URI": "https://ysb131211.dev/api/auth/callback",
    }
    server = make_server(bot, tmp_path, environ=env)
    calls = []
    access_token_sentinel = "discord-access-token-SENTINEL-123"

    async def fake_exchange(config, code):
        calls.append(("exchange", config["client_id"], config["redirect_uri"], code))
        assert config["client_secret"] == "discord-client-secret-SENTINEL"
        return {"access_token": access_token_sentinel, "token_type": "Bearer"}

    async def fake_user(access_token):
        calls.append(("user", access_token))
        return {
            "id": "555444333222111000",
            "username": "seoungbeenyu13",
            "global_name": "성빈",
            "avatar": "abc123",
        }

    async def fake_guilds(access_token):
        calls.append(("guilds", access_token))
        return [
            {"id": str(guild_b.id), "name": "서울 서버"},
            {"id": "999999999999999999", "name": "남의 서버"},
        ]

    monkeypatch.setattr(web_dashboard, "exchange_discord_oauth_code", fake_exchange)
    monkeypatch.setattr(web_dashboard, "fetch_discord_oauth_user", fake_user)
    monkeypatch.setattr(web_dashboard, "fetch_discord_oauth_guilds", fake_guilds)

    async def scenario(client):
        # 1) 로그인 시작: Discord 동의 화면으로 302 + CSRF state HttpOnly 쿠키
        login = await client.get("/api/auth/login", allow_redirects=False)
        assert login.status == 302
        location = login.headers["Location"]
        assert location.startswith("https://discord.com/oauth2/authorize?")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
        assert query["client_id"] == ["1555953956918919199"]
        assert query["redirect_uri"] == ["https://ysb131211.dev/api/auth/callback"]
        assert query["response_type"] == ["code"]
        assert query["scope"] == ["identify guilds"]
        state = query["state"][0]
        assert state
        state_cookie = login.headers.get("Set-Cookie", "")
        assert "botui_discord_state=" in state_cookie
        assert "HttpOnly" in state_cookie and "SameSite=Lax" in state_cookie

        # 2) state 가 틀리면 400
        bad = await client.get(
            "/api/auth/callback?code=abc&state=wrong-state", allow_redirects=False
        )
        assert bad.status == 400

        # 3) 정상 콜백: 토큰 교환 → 프로필·서버 조회 → 세션 쿠키 → / 이동
        callback = await client.get(
            "/api/auth/callback?code=good-code&state=" + urllib.parse.quote(state),
            allow_redirects=False,
        )
        assert callback.status == 302 and callback.headers["Location"] == "/"
        session_cookie = callback.headers.get("Set-Cookie", "")
        assert "botui_discord_session=" in session_cookie
        assert "HttpOnly" in session_cookie and "SameSite=Lax" in session_cookie
        assert access_token_sentinel not in session_cookie
        assert calls[0][0] == "exchange" and calls[0][3] == "good-code"
        # 서버 세션에는 access token 을 저장하지 않는다
        assert server._discord_sessions
        for session in server._discord_sessions.values():
            assert "access_token" not in session
            assert access_token_sentinel not in json.dumps(session, ensure_ascii=False)

        # 4) /api/status: user 최소 정보 + 필터된 길드(내 서버 ∩ 봇 서버) + 토큰 없음
        resp = await client.get("/api/status")
        raw = await resp.text()
        status = json.loads(raw)
        assert status["user"] == {
            "id": "555444333222111000",
            "username": "seoungbeenyu13",
            "display_name": "성빈",
            "avatar_url": "https://cdn.discordapp.com/avatars/555444333222111000/abc123.png?size=128",
        }
        assert status["discord_oauth"]["configured"] is True
        assert status["guilds"] == [{"id": str(guild_b.id), "name": "서울 서버"}]
        assert status["selected_guild_id"] == str(guild_b.id)
        assert status["guild_count"] == 1
        assert access_token_sentinel not in raw
        assert "discord-client-secret-SENTINEL" not in raw
        # Discord 로그인만으로 관리자 권한이 열리지는 않는다
        assert status["authenticated"] is False
        restart = await client.post("/api/action", json={"action": "restart"})
        assert restart.status == 401

        # 5) 곡 담기 신청자 이름 = Discord 표시 이름
        add = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": str(guild_b.id),
                "query": "사용자가 신청한 곡",
            },
        )
        assert add.status == 200
        assert bot.extract_calls[-1] == ("사용자가 신청한 곡", "성빈")

        # 6) 로그아웃: 관리자·Discord 세션 쿠키 모두 삭제
        logout = await client.post("/api/logout")
        assert logout.status == 200
        assert (await logout.json())["ok"] is True
        joined = "\n".join(logout.headers.getall("Set-Cookie", []))
        for cookie_name in (
            "botui_dashboard_session",
            "botui_discord_session",
            "botui_discord_state",
        ):
            assert cookie_name in joined, cookie_name
        assert "Max-Age=0" in joined
        after = await (await client.get("/api/status")).json()
        assert after["user"] is None
        assert [g["id"] for g in after["guilds"]] == [str(guild_a.id), str(guild_b.id)]

    run_with_client(server, scenario)


# ---------------------------------------------------------------------------
# Bot UI 12.1 — 사이드바 설정 버튼 가림 수정 · 로그인 게이트 · 소식 알림 · 음성 채널 자동 선택
# ---------------------------------------------------------------------------
def test_sidebar_clears_fixed_player_bar_and_mobile_settings_is_tappable():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=True, bot_name="리마인"
    )
    sidebar = re.search(r"(?m)^\.sidebar\s*\{([^}]*)\}", page, re.S).group(1)
    # 하단 고정 플레이어 바(72px) 위에서 사이드바가 끝나고, 내부는 flx 로 줄어들며 스크롤된다
    assert "inset: 0 auto var(--player-h, 72px) 0" in sidebar
    assert "max-height: calc(100vh - var(--player-h, 72px))" in sidebar
    assert "overflow: hidden" in sidebar
    nav = re.search(r"(?m)^\.nav\s*\{([^}]*)\}", page, re.S).group(1)
    assert "min-height: 0" in nav and "overflow-y: auto" in nav
    foot = re.search(r"(?m)^\.side-foot\s*\{([^}]*)\}", page, re.S).group(1)
    assert "flex: 0 0 auto" in foot
    # 폴더블(<=1024px) 규칙도 padding 단축 속성으로 바닥 여백을 덮지 않는다
    foldable = page.split("@media (max-width: 1024px)", 1)[1].split(
        "@media (max-width: 640px)", 1
    )[0]
    fold_sidebar = re.search(r"\.sidebar\s*\{([^}]*)\}", foldable, re.S).group(1)
    assert "padding: 12px 10px 14px" in fold_sidebar
    # 설정 버튼과 모바일 헤더 설정 버튼이 존재하고 터치 영역이 충분하다
    assert 'id="settings-btn"' in page and '</svg>설정</button>' in page
    assert 'id="settings-btn-m"' in page
    mh_settings = re.search(r"(?m)^\.mh-settings\s*\{([^}]*)\}", page, re.S).group(1)
    assert "display: inline-flex" in mh_settings
    assert "width: 38px" in mh_settings and "height: 38px" in mh_settings
    # 플레이어 바는 그대로 하단 고정 72px
    player_bar = re.search(r"(?m)^\.player-bar\s*\{([^}]*)\}", page, re.S).group(1)
    assert "position: fixed" in player_bar and "bottom: 0" in player_bar
    assert "height: var(--player-h)" in player_bar


def test_discord_login_gate_shows_full_screen_before_dashboard(tmp_path, monkeypatch):
    import esprima

    bot = DummyBot(tmp_path)
    bot.user = types.SimpleNamespace(
        display_name="리마인",
        display_avatar=types.SimpleNamespace(
            url="https://cdn.discordapp.com/avatars/155/abc.png"
        ),
    )
    env = {
        "DISCORD_CLIENT_ID": "1555953956918919199",
        "DISCORD_CLIENT_SECRET": "discord-client-secret-SENTINEL",
        "DISCORD_REDIRECT_URI": "https://ysb131211.dev/api/auth/callback",
    }
    server = make_server(bot, tmp_path, environ=env)
    sentinel_token = "discord-access-token-GATE-123"

    async def fake_exchange(config, code):
        return {"access_token": sentinel_token, "token_type": "Bearer"}

    async def fake_user(access_token):
        assert access_token == sentinel_token
        return {
            "id": "555444333222111000",
            "username": "seoungbeenyu13",
            "global_name": "성빈",
            "avatar": "abc",
        }

    async def fake_guilds(access_token):
        return []

    monkeypatch.setattr(web_dashboard, "exchange_discord_oauth_code", fake_exchange)
    monkeypatch.setattr(web_dashboard, "fetch_discord_oauth_user", fake_user)
    monkeypatch.setattr(web_dashboard, "fetch_discord_oauth_guilds", fake_guilds)

    async def scenario(client):
        # 로그아웃 상태: 대시보드 대신 전체 화면 로그인 게이트
        gate_resp = await client.get("/", allow_redirects=False)
        assert gate_resp.status == 200
        assert gate_resp.content_type == "text/html"
        assert "no-store" in gate_resp.headers["Cache-Control"]
        gate = await gate_resp.text()
        assert 'id="login-gate"' in gate
        assert 'href="/api/auth/login"' in gate
        assert "Discord로 로그인" in gate
        assert "Discord 계정으로 로그인하면 내 서버와 음악을 바로 제어할 수 있어요." in gate
        assert "리마인" in gate and "v17.4" in gate
        assert "https://cdn.discordapp.com/avatars/155/abc.png" in gate
        assert 'id="login-theme-toggle"' in gate
        assert "다크" in gate and "라이트" in gate
        assert '[data-theme="light"] {' in gate
        assert "botui_theme" in gate
        # 게이트에는 대시보드 DOM 이 아예 없다
        for absent in (
            'class="app"',
            'id="player-bar"',
            'class="mobile-tabbar"',
            'id="mini-player"',
            "id=\"settings-modal\"",
            'id="search-input"',
            'id="voice-select"',
        ):
            assert absent not in gate, absent
        scripts = re.findall(r"<script>(.*?)</script>", gate, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)

        # 관리자 비밀번호 세션만으로는 Discord 로그인 게이트를 건너뛰지 않는다
        assert (await do_login(client)).status == 303
        still_gate = await (await client.get("/")).text()
        assert 'id="login-gate"' in still_gate
        assert 'class="app"' not in still_gate

        # Discord OAuth2 콜백으로 로그인하면 대시보드가 열린다
        login = await client.get("/api/auth/login", allow_redirects=False)
        assert login.status == 302
        state = urllib.parse.parse_qs(
            urllib.parse.urlparse(login.headers["Location"]).query
        )["state"][0]
        callback = await client.get(
            "/api/auth/callback?code=good-code&state=" + urllib.parse.quote(state),
            allow_redirects=False,
        )
        assert callback.status == 302 and callback.headers["Location"] == "/"
        dash = await (await client.get("/")).text()
        assert 'class="app"' in dash
        assert 'id="player-bar"' in dash
        assert 'id="settings-btn"' in dash and '</svg>설정</button>' in dash
        assert 'id="login-gate"' not in dash

        # 로그아웃하면 관리자·Discord 세션이 지워지고 로그인 게이트로 돌아온다
        logout = await client.post("/api/logout")
        assert logout.status == 200
        gate_again = await (await client.get("/")).text()
        assert 'id="login-gate"' in gate_again
        assert 'class="app"' not in gate_again

    run_with_client(server, scenario)

    # 직접 렌더링할 때도 이름은 이스케이프하고 http(s) 가 아닌 아바타 주소는 버린다
    escaped = web_dashboard.render_login_gate_html(
        "Bot UI 12.4", bot_name="<b>x&y</b>", avatar_url="javascript:alert(1)"
    )
    assert "&lt;b&gt;x&amp;y&lt;/b&gt;" in escaped
    assert "<b>x&y</b>" not in escaped
    assert "javascript:" not in escaped


def test_status_includes_user_voice_channel_for_logged_in_discord_member(tmp_path):
    guild, channel_a, channel_b, _vc = make_guild_with_channels(
        guild_id=1111111111111111111, name="춘천 서버"
    )
    user_id = 555444333222111000
    member = types.SimpleNamespace(
        id=user_id, voice=types.SimpleNamespace(channel=channel_b)
    )
    guild.get_member = lambda member_id: member if int(member_id) == user_id else None
    bot = DummyBot(tmp_path, guilds=[guild])
    server = make_server(bot, tmp_path)
    token = server.create_discord_session(
        {
            "id": str(user_id),
            "username": "seoungbeenyu13",
            "display_name": "성빈",
            "avatar_url": "",
        },
        [str(guild.id)],
    )
    cookie = {"Cookie": "botui_discord_session=" + token}

    async def scenario(client):
        # 로그인한 사용자가 음성 채널(게임방)에 있으면 그 채널 id·이름을 내려 준다
        data = await (await client.get("/api/status", headers=cookie)).json()
        assert data["user"]["id"] == str(user_id)
        assert data["user_voice_channel_id"] == str(channel_b.id)
        assert data["user_voice_channel_name"] == "게임방"

        # 음성 채널에 없으면 None
        member.voice = types.SimpleNamespace(channel=None)
        data2 = await (await client.get("/api/status", headers=cookie)).json()
        assert data2["user_voice_channel_id"] is None
        assert data2["user_voice_channel_name"] is None

        # Discord 로그인 상태가 아니면 서버가 get_member 로 찾을 수 있어도 내려 주지 않는다
        member.voice = types.SimpleNamespace(channel=channel_b)
        data3 = await (await client.get("/api/status")).json()
        assert data3["user"] is None
        assert data3["user_voice_channel_id"] is None
        assert data3["user_voice_channel_name"] is None

        # 다른 Discord 사용자(이 서버의 음성방에 없음)도 None
        token_other = server.create_discord_session(
            {"id": "999999999999999999", "username": "other"}, [str(guild.id)]
        )
        data4 = await (
            await client.get(
                "/api/status",
                headers={"Cookie": "botui_discord_session=" + token_other},
            )
        ).json()
        assert data4["user"]["id"] == "999999999999999999"
        assert data4["user_voice_channel_id"] is None

    run_with_client(server, scenario)


def test_voice_select_frontend_auto_priority_and_add_join_defaults():
    import esprima

    page = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=False, bot_name="리마인"
    )
    for needle in (
        "user_voice_channel_id",
        "voiceManualChannelId",
        "function preferredVoiceChannelId(data, channels)",
        "var order = [userVoiceId, botChannelId, manualId, firstId];",
        "function preferredUserVoiceChannelId()",
        "if (!channelId) { channelId = preferredUserVoiceChannelId(); }",
        "(내 음성 채널)",
    ):
        assert needle in page, needle
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert scripts
    for script in scripts:
        esprima.parseScript(script)


def test_admin_notice_form_has_discord_notify_checkbox_checked_by_default():
    pub = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=False, bot_name="리마인"
    )
    adm = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=True, bot_name="리마인"
    )
    assert 'id="notice-notify-discord" checked' in adm
    assert "디스코드에도 알림 보내기" in adm
    assert "notify_discord: notifyDiscord" in adm
    assert 'id="notice-notify-discord"' not in pub


class _RecordingNoticeChannel:
    def __init__(self, channel_id=424242, error=None):
        self.id = channel_id
        self.error = error
        self.sent = []

    async def send(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.sent.append(kwargs)
        return types.SimpleNamespace(id=len(self.sent))


def test_admin_notice_create_sends_discord_notification_when_enabled(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    channel = _RecordingNoticeChannel()
    bot.resolve_startup_greeting_channel_id = lambda: channel.id
    bot.get_channel = lambda cid: channel if str(cid) == str(channel.id) else None
    server = make_server(bot, tmp_path)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        # notify_discord 를 생략하면 기본 true 로 디스코드 알림을 보낸다
        resp = await client.post(
            "/api/notices",
            json={
                "title": "서버 점검",
                "body": "오늘 밤 11시에 점검해요.\n잠시 끊겨요.",
                "tag": "공지",
            },
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["discord_notified"] is True
        assert body["discord_notify_error"] == ""
        assert "디스코드" in body["message"]
        assert len(channel.sent) == 1
        embed = channel.sent[0]["embed"]
        assert embed.title == "📢 [공지] 서버 점검"
        assert embed.description == "오늘 밤 11시에 점검해요.\n잠시 끊겨요."
        assert embed.footer.text == "https://ysb131211.dev"
        assert embed.timestamp is not None

        # 업데이트 태그는 ✨ [업데이트] 제목으로 보낸다
        resp2 = await client.post(
            "/api/notices",
            json={
                "title": "새 기능",
                "body": "새 기능이 추가됐어요.",
                "tag": "업데이트",
                "notify_discord": True,
            },
        )
        assert resp2.status == 200
        body2 = await resp2.json()
        assert body2["ok"] is True and body2["discord_notified"] is True
        assert len(channel.sent) == 2
        embed2 = channel.sent[1]["embed"]
        assert embed2.title == "✨ [업데이트] 새 기능"
        assert embed2.description == "새 기능이 추가됐어요."

        stored = json.loads((tmp_path / ".notices.json").read_text(encoding="utf-8"))
        assert [n["title"] for n in stored["notices"]] == ["새 기능", "서버 점검"]

    run_with_client(server, scenario)


def test_admin_notice_create_skips_discord_notification_when_disabled(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    channel = _RecordingNoticeChannel()
    bot.resolve_startup_greeting_channel_id = lambda: channel.id
    bot.get_channel = lambda cid: channel if str(cid) == str(channel.id) else None
    server = make_server(bot, tmp_path)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        resp = await client.post(
            "/api/notices",
            json={
                "title": "조용한 공지",
                "body": "디스코드 알림 없이 올려요.",
                "tag": "공지",
                "notify_discord": False,
            },
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["discord_notified"] is False
        assert body["discord_notify_error"] == ""
        assert channel.sent == []
        stored = json.loads((tmp_path / ".notices.json").read_text(encoding="utf-8"))
        assert stored["notices"][0]["title"] == "조용한 공지"

    run_with_client(server, scenario)


def test_admin_notice_create_still_succeeds_when_discord_notification_fails(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    bot = DummyBot(tmp_path)
    failing = _RecordingNoticeChannel(error=RuntimeError("Discord 500: 알림 실패"))
    bot.resolve_startup_greeting_channel_id = lambda: failing.id
    bot.get_channel = lambda cid: failing if str(cid) == str(failing.id) else None
    server = make_server(bot, tmp_path)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        resp = await client.post(
            "/api/notices",
            json={
                "title": "실패해도 저장",
                "body": "알림이 실패해도 소식은 남아요.",
                "tag": "공지",
                "notify_discord": True,
            },
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["discord_notified"] is False
        assert "Discord 500" in body["discord_notify_error"]
        assert body["notice"]["title"] == "실패해도 저장"
        assert body["entries"][0]["id"] == body["notice"]["id"]
        stored = json.loads((tmp_path / ".notices.json").read_text(encoding="utf-8"))
        assert stored["notices"][0]["title"] == "실패해도 저장"

    run_with_client(server, scenario)


def test_notice_discord_channel_selection_and_embed_limits(tmp_path):
    startup = _RecordingNoticeChannel(channel_id=777)
    guild_a_channel = _RecordingNoticeChannel(channel_id=801)
    guild_b_channel = _RecordingNoticeChannel(channel_id=802)

    # 저장된 시작 채널이 있으면 그곳 하나에만 보낸다
    bot = DummyBot(tmp_path)
    bot.resolve_startup_greeting_channel_id = lambda: 777
    bot.get_channel = lambda cid: startup if str(cid) == "777" else None
    bot.collect_low_battery_alert_channels = lambda: [guild_a_channel, guild_b_channel]
    channels = asyncio.run(web_dashboard.collect_notice_discord_channels(bot))
    assert channels == [startup]

    # 시작 채널이 없으면 서버마다 1곳씩, 같은 채널은 한 번만
    bot2 = DummyBot(tmp_path)
    bot2.collect_low_battery_alert_channels = (
        lambda: [guild_a_channel, guild_a_channel, guild_b_channel]
    )
    channels2 = asyncio.run(web_dashboard.collect_notice_discord_channels(bot2))
    assert channels2 == [guild_a_channel, guild_b_channel]

    # 본문은 Discord 임베드 한도(4096자)에 맞게 안전하게 잘린다
    embed = web_dashboard.build_notice_discord_embed(
        {"title": "긴 소식", "body": "가" * 5000, "tag": "공지"}
    )
    assert embed.title == "📢 [공지] 긴 소식"
    assert len(embed.description) == 4096
    assert embed.description.endswith("…")
    assert embed.footer.text == "https://ysb131211.dev"


# ---------------------------------------------------------------------------
# Bot UI 12.4 — 72시간 가동률·상태 페이지 (API 72칸 · 막대 타임라인 · 호버 툴팁)
# ---------------------------------------------------------------------------
def test_api_status_returns_72_hour_uptime_history_and_percent(tmp_path):
    bot = DummyBot(tmp_path)
    now_hour = bot_module.uptime_hour_key(time.time())
    path = tmp_path / ".uptime_history.json"
    bot.uptime_history_path = str(path)
    history = {
        "first_hour": now_hour - 3,
        "hours": {
            now_hour - 3: {"online": 1, "restarts": 0, "shutdowns": 0, "offline": 0},
            now_hour - 2: {"online": 1, "restarts": 1, "shutdowns": 0, "offline": 0},
            now_hour - 1: {"online": 0, "restarts": 0, "shutdowns": 0, "offline": 1},
            now_hour: {"online": 5, "restarts": 0, "shutdowns": 0, "offline": 0},
        },
    }
    assert bot_module.write_uptime_history(history, str(path)) is True
    server = make_server(bot, tmp_path)

    async def scenario(client):
        body = await (await client.get("/api/status")).json()
        bars = body["uptime_history_72h"]
        assert len(bars) == 72
        assert all(set(bar) == {"hour_label", "state", "label"} for bar in bars)
        assert [b["state"] for b in bars] == (
            ["unknown"] * 68 + ["online", "partial", "offline", "online"]
        )
        assert bars[-1]["label"] == "정상 가동"
        assert bars[-2]["label"] == "오프라인 (꺼짐)"
        assert bars[-3]["label"] == "재시작 / 점검 (일부 가동)"
        assert bars[-4]["label"] == "정상 가동"
        assert bars[0]["label"] == "기록 이전"
        assert re.match(r"^\d{2}/\d{2} \d{2}시$", bars[-1]["hour_label"])
        # online 2칸(1.0×2) + partial 1칸(0.5) + offline 1칸(0.0) → 2.5/4 = 62.5%
        assert body["uptime_72h_percent"] == pytest.approx(62.5)
        # 기존 공개 상태 필드는 그대로 유지된다
        for key in (
            "uptime_days",
            "cumulative_uptime_seconds",
            "first_started_at_text",
            "uptime_seconds",
            "ping_ms",
        ):
            assert key in body, key
        assert body["ping_ms"] == 42

    run_with_client(server, scenario)


def test_public_status_without_history_returns_unknown_bars_and_null_percent(tmp_path):
    bot = DummyBot(tmp_path)
    payload = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload["uptime_72h_percent"] is None
    bars = payload["uptime_history_72h"]
    assert len(bars) == 72
    assert {bar["state"] for bar in bars} == {"unknown"}
    assert {bar["label"] for bar in bars} == {"기록 이전"}


def test_status_tab_12_3_keeps_72h_timeline_hover_tooltip_and_theme_css():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 12.4", authenticated=auth, bot_name="리마인"
        )
        for needle in (
            # 헤더: 상태 표시등 + 제목 + 안내 + 새로고침
            'id="status-dot"',
            'id="status-title"',
            "정상 가동 중",
            "봇 연결 대기 중",
            "누구나 열람 가능한 최근 3일(72시간) 봇 가동 및 점검 기록입니다.",
            'id="status-refresh-btn"',
            "↻ 새로고침",
            # 3개 지표 카드
            "최근 72시간 가동률",
            'id="uptime-72h-percent"',
            "현재 연속 가동 시간",
            'id="uptime-clock"',
            "누적 ",
            'id="uptime-days"',
            'id="started-at"',
            "Discord 게이트웨이 핑",
            'id="ping-main"',
            # 72시간 막대 타임라인 + 범례 + 캡션
            "72시간 전 (3일 전)",
            ">현재<",
            'id="uptime-bars"',
            'id="uptime-tooltip"',
            'role="tooltip"',
            'id="uptime-caption"',
            "정상 가동",
            "재시작 / 점검 (일부 가동)",
            "오프라인 (꺼짐)",
            "기록 이전",
            # 다크/라이트 테마 CSS — 상태별 색상
            ".st-bar.st-online { background: var(--white); }",
            ".st-bar.st-partial { background: #6b7280; }",
            ".st-bar.st-offline { background: #ef4444; }",
            ".st-bar.st-unknown { background: var(--white); }",
            ".st-swatch.online { background: var(--white); }",
            ".st-swatch.partial { background: #6b7280; }",
            ".st-swatch.offline { background: #ef4444; }",
            '[data-theme="light"] .st-bar.st-online, [data-theme="light"] .st-swatch.online { background: #10b981; }',
            ".st-dot { width: 13px; height: 13px; border-radius: 50%; background: #22c55e;",
            ".st-dot.offline { background: #ef4444;",
            # 반응형: 기본 3열, 모바일 1열 · 막대가 카드 전체 너비를 꽉 채운다
            ".st-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }",
            ".st-metrics { grid-template-columns: 1fr; gap: 8px; }",
            "display: flex; align-items: stretch; gap: 4px; width: 100%;",
            "flex: 1 1 0; min-width: 2px; height: 100%; padding: 0; border: 0;",
            "border-radius: 3px;",
            "height: 52px; padding: 8px 8px; padding-bottom: 4px; gap: 3px; overflow-x: auto; overflow-y: hidden; -webkit-overflow-scrolling: touch; overscroll-behavior-x: contain; scrollbar-width: none; touch-action: pan-x;",
            ".st-bar { min-width: 6px; flex: 0 0 6px; border-radius: 2px; }",
            ".st-bar:hover, .st-bar.is-active { transform: scaleY(1.08); }",
            # Bot UI 12.4: 호버한 흰 막대는 검정 1% 섞인 살짝 탁한 흰색(#fcfcfc) — brightness 로 날리지 않는다
            ".st-bar.st-online:hover, .st-bar.st-online.is-active,",
            ".st-bar.st-unknown:hover, .st-bar.st-unknown.is-active { background: #fcfcfc; }",
            '[data-theme="light"] .st-bar.st-unknown { background: #e2e8f0; }',
            # Bot UI 12.4: 툴팁을 막대 바로 위 전용 여백(래퍼) 안에 두어 라벨을 가리지 않는다
            '<div class="uptime-bars-wrap">',
            ".uptime-bars-wrap { position: relative; width: 100%; min-width: 0; padding-top: 34px; }",
            "position: absolute; z-index: 6; top: 0; left: 0;",
            "background: #18181b; color: #f9fafb; border: 1px solid rgba(255,255,255,0.18);",
            "transition: none;",
            '[data-theme="light"] .st-tooltip { background: #ffffff; color: #141518;',
            # JS: 72칸 렌더 · 호버(클릭 없이) 툴팁 · 캡션 · 포커스/터치
            "data.uptime_history_72h",
            "data.uptime_72h_percent",
            "function renderUptimeHistory(bars)",
            "function showUptimeTip(index)",
            "function hideUptimeTip()",
            "function initUptimeTimeline()",
            'box.addEventListener("mouseover"',
            'box.addEventListener("mouseleave", hideUptimeTip)',
            'box.addEventListener("pointerdown"',
            'box.addEventListener("focusin"',
            'box.addEventListener("focusout", hideUptimeTip)',
            "tip.style.left = Math.round(center) + \"px\";",
            "bar.className = \"st-bar st-\" + item.state;",
            '? "-" : Number(percent).toFixed(1) + "%"',
            'setText("status-title", online ? "정상 가동 중" : "봇 연결 대기 중")',
        ):
            assert needle in page, needle
        # 마우스 포인터만 얹어도(클릭 없음) 툴팁이 뜨는 핸들러 안에서 바로 showUptimeTip 을 부른다
        hover_handler = page.split('box.addEventListener("mouseover"', 1)[1].split("});", 1)[0]
        assert "showUptimeTip(idx)" in hover_handler
        assert "click" not in hover_handler
        # 라이트 테마에서도 --white 가 진한 잉크로 뒤집혀 온라인 막대가 또렷하다
        light_block = page.split('[data-theme="light"] {', 1)[1].split("}", 1)[0]
        assert "--white: #0f172a;" in light_block
        dark_block = page.split(":root {", 1)[1].split("}", 1)[0]
        assert "--white: #ffffff;" in dark_block
        # JS 문법 검증
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 12.4 — 검색·재생 초고속 최적화 · 음성 채널 입장 확인
# ---------------------------------------------------------------------------
def test_add_action_logged_in_user_not_in_voice_channel_is_blocked(tmp_path):
    guild, ch_a, _ch_b, _vc = make_guild_with_channels(8101, connected=False)
    user_id = 555444333222111111
    member = types.SimpleNamespace(id=user_id, voice=types.SimpleNamespace(channel=None))
    guild.get_member = lambda member_id: member if int(member_id) == user_id else None
    bot = DummyBot(tmp_path, guilds=[guild])
    bot.next_tracks = [make_track("막힌 곡")]
    server = make_server(bot, tmp_path)
    token = server.create_discord_session(
        {
            "id": str(user_id),
            "username": "seoungbeenyu13",
            "display_name": "성빈",
            "avatar_url": "",
        },
        [str(guild.id)],
    )
    cookie = {"Cookie": "botui_discord_session=" + token}

    async def scenario(client):
        # 1) Discord 로그인 사용자가 음성 채널에 없으면 add 를 400 으로 거절한다
        resp = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": str(guild.id),
                "url": "https://www.youtube.com/watch?v=blocked",
                "channel_id": str(ch_a.id),
            },
            headers=cookie,
        )
        assert resp.status == 400
        body = await resp.json()
        assert body["ok"] is False
        assert body["error"] == "먼저 음성 채널에 들어가 주세요!"
        # 음성 채널 입장 · 곡 추출 · 대기열 추가가 모두 일어나지 않는다
        assert ch_a.connect_calls == []
        assert guild.voice_client is None
        assert bot.extract_calls == []
        assert bot.advance_calls == 0
        state = bot.states.get(guild.id)
        assert state is None or (len(state.queue) == 0 and state.current is None)

        # 2) 같은 사용자가 음성 채널에 들어가면 정상적으로 담긴다
        member.voice = types.SimpleNamespace(channel=ch_a)
        ok = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": str(guild.id),
                "url": "https://www.youtube.com/watch?v=okay",
                "channel_id": str(ch_a.id),
            },
            headers=cookie,
        )
        assert ok.status == 200
        ok_body = await ok.json()
        assert ok_body["ok"] is True and ok_body["action"] == "add"
        assert ok_body["added"][0]["title"] == "막힌 곡"
        assert bot.extract_calls[-1] == ("https://www.youtube.com/watch?v=okay", "성빈")
        state = bot.states[guild.id]
        assert state.current is not None and state.current.title == "막힌 곡"
        assert ch_a.connect_calls  # 이제는 음성 채널에 입장한다

        # 3) Discord 로그인이 없는 요청(세션 없음)은 기존처럼 동작한다
        member.voice = types.SimpleNamespace(channel=None)
        bot.next_tracks = [make_track("비로그인 곡")]
        anon = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": str(guild.id),
                "url": "https://www.youtube.com/watch?v=anon",
                "channel_id": str(ch_a.id),
            },
        )
        assert anon.status == 200
        assert (await anon.json())["ok"] is True
        assert bot.extract_calls[-1] == (
            "https://www.youtube.com/watch?v=anon",
            web_dashboard.WEB_REQUESTER_NAME,
        )

    run_with_client(server, scenario)


def test_add_action_joins_voice_and_extracts_track_concurrently(tmp_path):
    guild, ch_a, _ch_b, _vc = make_guild_with_channels(8102, connected=False)
    order = []
    extract_started = asyncio.Event()

    class OverlapBot(DummyBot):
        async def extract_tracks(self, target, requester):
            order.append("extract_start")
            extract_started.set()
            await asyncio.sleep(0.02)
            order.append("extract_end")
            return await super().extract_tracks(target, requester)

    async def concurrent_connect(timeout=None, reconnect=None, self_deaf=None):
        order.append("connect_start")
        # 예전처럼 입장이 끝난 뒤에야 추출을 시작한다면 여기서 시간 초과가 난다
        await asyncio.wait_for(extract_started.wait(), timeout=1.0)
        order.append("connect_after_extract_start")
        ch_a.connect_calls.append(
            {"timeout": timeout, "reconnect": reconnect, "self_deaf": self_deaf}
        )
        vc = FakeVoiceClient(
            guild,
            channel_name=ch_a.name,
            channel_id=ch_a.id,
            connected=True,
            playing=False,
            paused=False,
        )
        guild.voice_client = vc
        return vc

    ch_a.connect = concurrent_connect
    bot = OverlapBot(tmp_path, guilds=[guild])
    bot.next_tracks = [make_track("동시 담기 곡")]
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": "8102",
                "url": "https://www.youtube.com/watch?v=par1",
                "channel_id": str(ch_a.id),
            },
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True and body["added"][0]["title"] == "동시 담기 곡"
        assert order[0] == "connect_start" and order[1] == "extract_start"
        assert "connect_after_extract_start" in order
        assert guild.voice_client is not None and guild.voice_client.channel.id == ch_a.id
        assert bot.advance_calls == 1

    run_with_client(server, scenario)


def test_search_schedules_non_blocking_prefetch_for_top_two_results(tmp_path):
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)
    bot.search_results = [
        {
            "title": "곡 %d" % i,
            "uploader": "채널",
            "duration": 60,
            "thumbnail": None,
            "webpage_url": "https://www.youtube.com/watch?v=pf%d" % i,
            "is_live": False,
        }
        for i in range(1, 5)
    ]
    started = []
    release = asyncio.Event()

    async def slow_prefetch(url):
        started.append(url)
        await release.wait()

    bot.prefetch_track_stream = slow_prefetch
    server = make_server(bot, tmp_path)

    async def scenario(client):
        t0 = time.monotonic()
        resp = await client.get("/api/search?q=prefetch")
        elapsed = time.monotonic() - t0
        assert resp.status == 200
        body = await resp.json()
        assert len(body["results"]) == 4
        assert elapsed < 1.0  # 미리 풀기를 기다리지 않고 검색 응답을 바로 돌려준다
        for _ in range(100):
            if len(started) >= 1:
                break
            await asyncio.sleep(0.01)
        # Bot UI 13.1: 수동 검색(Enter·검색)도 상위 1곡만 미리 푼다 (yt-dlp 프로세스 최소화)
        assert started == ["https://www.youtube.com/watch?v=pf1"]
        release.set()
        for _ in range(100):
            if not web_dashboard._SEARCH_PREFETCH_TASKS:
                break
            await asyncio.sleep(0.01)
        assert not web_dashboard._SEARCH_PREFETCH_TASKS

        # Bot UI 13.1: 실시간 타이핑 검색(live=1)은 prefetch_track_stream 을 전혀 띄우지 않는다
        started.clear()
        live_resp = await client.get("/api/search?q=prefetch&live=1")
        assert live_resp.status == 200
        live_body = await live_resp.json()
        assert live_body["ok"] is True and live_body["live"] is True
        assert len(live_body["results"]) == 4
        await asyncio.sleep(0.05)
        assert started == []
        assert not web_dashboard._SEARCH_PREFETCH_TASKS

    run_with_client(server, scenario)


def test_add_button_hints_and_blocks_when_logged_in_without_voice_channel():
    import esprima

    page = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=False, bot_name="리마인"
    )
    for needle in (
        "function isDiscordUserLoggedIn()",
        "function isAddBlockedByVoice()",
        "function syncSearchAddButtons()",
        "if (isAddBlockedByVoice()) {",
        'showToast("먼저 음성 채널에 들어가 주세요!", "error");',
        'btn.classList.add("is-blocked");',
        'btn.setAttribute("aria-disabled", "true");',
        "syncSearchAddButtons();",
        ".btn-add.is-blocked",
    ):
        assert needle in page, needle
    # 하단 토스트를 더 납작하고 차분하게 다듬었다
    toast_css = page.split(".toast {", 1)[1].split("}", 1)[0]
    assert "padding: 8px 14px" in toast_css
    assert "font-size: 0.82rem" in toast_css
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert scripts
    for script in scripts:
        esprima.parseScript(script)


def test_uptime_tooltip_anchored_above_bars_with_high_contrast_styles():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=False, bot_name="리마인"
    )
    # 툴팁과 막대가 같은 래퍼(.uptime-bars-wrap) 안에 있어 툴팁이 막대 바로 위에 붙는다
    wrap_at = page.index('<div class="uptime-bars-wrap">')
    legend_at = page.index('<div class="st-legend"')
    wrap_html = page[wrap_at:legend_at]
    assert 'id="uptime-tooltip"' in wrap_html and 'id="uptime-bars"' in wrap_html
    assert wrap_html.index('id="uptime-tooltip"') < wrap_html.index('id="uptime-bars"')
    # `72시간 전 (3일 전)` · `현재` 라벨 줄은 래퍼 밖(위)에 그대로 있고 툴팁이 덮지 않는다
    before = page[:wrap_at]
    assert "72시간 전 (3일 전)" in before and ">현재<" in before

    wrap_css = page.split(".uptime-bars-wrap {", 1)[1].split("}", 1)[0]
    assert "position: relative" in wrap_css
    assert "padding-top: 34px" in wrap_css  # 막대 바로 위 전용 툴팁 여백
    tooltip_css = page.split(".st-tooltip {", 1)[1].split("}", 1)[0]
    assert "top: 0;" in tooltip_css and "bottom:" not in tooltip_css
    assert "transition: none;" in tooltip_css  # 커서를 즉시 따라오도록
    # 다크 테마: 짙은 표면(#18181b) + 밝은 글씨(#f9fafb) + 밝은 테두리
    assert "background: #18181b; color: #f9fafb; border: 1px solid rgba(255,255,255,0.18);" in tooltip_css
    assert "border-top-color: #18181b;" in page
    # 라이트 테마: 흰 표면 + 진한 글씨
    assert (
        '[data-theme="light"] .st-tooltip { background: #ffffff; color: #141518;'
        in page
    )
    assert '[data-theme="light"] .st-tooltip::after { border-top-color: #ffffff; }' in page


def test_uptime_bar_hover_muted_white_and_unknown_bars_crisp_white():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 12.4", authenticated=False, bot_name="리마인"
    )
    # brightness(1.18) 로 흰 막대를 날리지 않는다
    assert "brightness(1.18)" not in page
    # 기록 이전(unknown) 막대도 기본은 흰색 · 호버 시에만 #fcfcfc 로 살짝 가라앉는다
    assert ".st-bar.st-unknown { background: var(--white); }" in page
    assert (
        ".st-bar.st-unknown:hover, .st-bar.st-unknown.is-active { background: #fcfcfc; }"
        in page
    )
    assert (
        ".st-bar.st-online:hover, .st-bar.st-online.is-active," in page
    )
    # Bot UI 13.4 라이트 테마: 기복 이전은 부드러운 슬레이트, 호버 시 한 단계 진하게
    assert '[data-theme="light"] .st-bar.st-unknown { background: #e2e8f0; }' in page
    assert (
        '[data-theme="light"] .st-bar.st-unknown:hover, [data-theme="light"] .st-bar.st-unknown.is-active { background: #cbd5e1; }'
        in page
    )
    # 범례의 '기록 이전' 스와치는 회색 + 점선으로 정직하게 표시
    assert ".st-swatch.unknown { outline: 1px dashed var(--muted-2); outline-offset: -1px; }" in page
    # unknown 상태는 그대로 유지된다 (라벨 · 가동률 계산 제외)
    assert 'st-unknown' in page
    assert 'if (st === "unknown")' in page or 'unknown' in page


# ---------------------------------------------------------------------------
# Bot UI 12.4 — 실시간 WebSocket(/ws/control) · 통합 검색창 · 실시간 검색 · 즉시 대기열 추가
# ---------------------------------------------------------------------------
def test_ws_control_volume_clamps_updates_memory_and_broadcasts_to_second_client(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        ws1 = await client.ws_connect("/ws/control")
        ws2 = await client.ws_connect("/ws/control")
        # 두 클라이언트 모두 같은 서버를 구독한다
        await ws1.send_json({"type": "subscribe", "guild_id": str(guild.id)})
        await ws2.send_json({"type": "subscribe", "guild_id": str(guild.id)})
        assert (await ws1.receive_json())["type"] == "subscribed"
        assert (await ws2.receive_json())["type"] == "subscribed"

        # 볼륨을 보내면 메모리(state.volume · source.volume)에 즉시 반영되고 ack 가 온다
        await ws1.send_json({"type": "volume", "guild_id": str(guild.id), "volume": 37})
        ack = await ws1.receive_json()
        assert ack["type"] == "volume_ack"
        assert ack["ok"] is True and ack["volume"] == 37
        assert ack["guild_id"] == str(guild.id)
        assert state.volume == pytest.approx(0.37)
        assert vc.source.volume == pytest.approx(0.37)
        # 보고 있는 다른 기기(두 번째 클라이언트)에도 즉시 전파된다
        pushed = await ws2.receive_json()
        assert pushed == {"type": "volume", "guild_id": str(guild.id), "volume": 37}

        # 0~100 범위 밖은 보정(clamp)된다
        await ws1.send_json({"type": "volume", "guild_id": str(guild.id), "volume": 150})
        ack = await ws1.receive_json()
        assert ack["ok"] is True and ack["volume"] == 100
        assert state.volume == pytest.approx(1.0)
        assert vc.source.volume == pytest.approx(1.0)
        assert (await ws2.receive_json())["volume"] == 100

        await ws1.send_json({"type": "volume", "guild_id": str(guild.id), "volume": -20})
        ack = await ws1.receive_json()
        assert ack["ok"] is True and ack["volume"] == 0
        assert state.volume == pytest.approx(0.0)
        assert vc.source.volume == pytest.approx(0.0)
        assert (await ws2.receive_json())["volume"] == 0

        # 숫자가 아니면 거절한다
        await ws1.send_json({"type": "volume", "guild_id": str(guild.id), "volume": "loud"})
        ack = await ws1.receive_json()
        assert ack["type"] == "volume_ack" and ack["ok"] is False

        # 존재하지 않는 서버는 거절한다
        await ws1.send_json({"type": "volume", "guild_id": "999999999", "volume": 50})
        ack = await ws1.receive_json()
        assert ack["type"] == "volume_ack" and ack["ok"] is False

        await ws1.close()
        await ws2.close()

    run_with_client(server, scenario)


def test_ws_control_rejects_unauthenticated_when_discord_oauth_configured(tmp_path):
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    env = {
        "DISCORD_CLIENT_ID": "1555953956918919199",
        "DISCORD_CLIENT_SECRET": "discord-client-secret-SENTINEL",
        "DISCORD_REDIRECT_URI": "https://ysb131211.dev/api/auth/callback",
    }
    server = make_server(bot, tmp_path, environ=env)

    async def scenario(client):
        with pytest.raises(aiohttp.WSServerHandshakeError) as excinfo:
            await client.ws_connect("/ws/control")
        assert excinfo.value.status == 401

    run_with_client(server, scenario)


def test_ws_control_pushes_live_status_after_actions_and_broadcast_status(tmp_path):
    bot, guild, _vc, state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        ws = await client.ws_connect("/ws/control")
        await ws.send_json({"type": "subscribe", "guild_id": str(guild.id)})
        assert (await ws.receive_json())["type"] == "subscribed"

        # HTTP 액션 직후 최신 status 가 WebSocket 으로 즉시 푸시된다
        resp = await client.post(
            "/api/action",
            json={"action": "toggle_pause", "guild_id": str(guild.id)},
        )
        assert resp.status == 200
        pushed = await ws.receive_json()
        assert pushed["type"] == "status"
        assert pushed["guild_id"] == str(guild.id)
        assert pushed["status"]["player"]["is_paused"] is True
        assert pushed["status"]["selected_guild_id"] == str(guild.id)

        # 봇 코드가 부르는 broadcast_status(guild_id) 도 즉시 같은 클라이언트에 푸시한다
        state.repeat = bot_module.RepeatMode.ALL
        sent = await server.broadcast_status(guild.id)
        assert sent == 1
        pushed2 = await ws.receive_json()
        assert pushed2["type"] == "status"
        assert pushed2["status"]["player"]["repeat"] == "all"

        # 다른 서버를 구독한 클라이언트에는 그 서버 변경만 간다
        await ws.close()

    run_with_client(server, scenario)

    # 대시보드가 없는 봇(또는 꺼진 대시보드)이면 조용히 무시한다
    assert web_dashboard.schedule_status_broadcast(types.SimpleNamespace(), 123) is None


def test_unified_attached_search_dropdown_live_search_and_websocket_client_js():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 12.4", authenticated=auth, bot_name="리마인"
        )
        # 검색창과 결과 드롭다운이 .search-shell 하나로 묶여 있다 (NOW PLAYING 패널 밖)
        assert 'class="search-shell" id="search-shell"' in page
        shell = page.split('class="search-shell" id="search-shell"', 1)[1].split(
            'class="voice-controls"', 1
        )[0]
        assert 'class="search-form" id="search-form"' in shell
        assert 'id="search-results-card"' in shell
        assert 'id="search-live-status"' in shell
        assert "검색 중…" in shell
        music_panel = page.split('data-panel="music"', 1)[1].split("</section>", 1)[0]
        assert 'id="search-results-card"' not in music_panel

        # 붙어 있는 드롭다운: 검색창 바로 아래(100%) 같은 너비 · 위쪽 모서리 평평 · 오버레이
        assert ".search-shell { position: relative;" in page
        assert "position: absolute; left: 0; right: 0; top: 100%; z-index: 60;" in page
        assert "border: 1px solid var(--border-strong); border-top: 0;" in page
        assert "border-top-left-radius: 0; border-top-right-radius: 0;" in page
        assert ".search-shell.is-open .search-input" in page
        assert "border-top-right-radius: 0; border-bottom-right-radius: 0; border-bottom-left-radius: 0;" in page
        assert ".search-shell.is-open .search-form .btn-white" in page
        assert "[data-theme=\"light\"]" in page and "--surface-dropdown" in page
        assert ".search-results-panel .track-list.is-loading { opacity: 0.5; pointer-events: none; }" in page
        assert "@keyframes searchPulse" in page

        # 실시간 검색: 250ms 디바운스 · AbortController · searchSeq · URL/빈 입력 제외
        assert "SEARCH_LIVE_DEBOUNCE_MS = 250;" in page
        assert "searchAbortController.abort()" in page
        assert 'typeof AbortController !== "undefined"' in page
        assert "signal: controller ? controller.signal : undefined" in page
        assert "if (seq !== searchSeq) { return; }" in page
        assert "doSearch({ live: true });" in page
        assert "function scheduleLiveSearch()" in page
        assert "looksLikeUrl(q)" in page
        assert "closeSearchDropdown(true);" in page
        assert 'searchInput.addEventListener("compositionend"' in page
        assert 'document.addEventListener("pointerdown"' in page
        assert 'ev.key === "Escape" && isSearchOpen()' in page
        assert "searchLiveStatus.hidden = !searchBusy;" in page

        # WebSocket 클라이언트: wss/ws 분기 · 지수 백오프 · status 즉시 applyStatus · 볼륨 ack
        assert "function controlWsUrl()" in page
        assert '"/ws/control"' in page
        assert 'window.location.protocol === "https:"' in page
        assert "Math.pow(2, Math.min(wsReconnectAttempts, 6))" in page
        assert "scheduleControlWsReconnect()" in page
        assert "controlWs.readyState === 1" in page
        assert 'msg.type === "status"' in page
        assert "applyStatus(msg.status);" in page
        assert "VOLUME_WS_THROTTLE_MS = 28" in page
        assert "sendVolumeOverWs(guildId, level, isFinal)" in page
        assert 'msg.type === "volume_ack"' in page
        assert "POLL_INTERVAL_MS = 1500" in page  # HTTP 폴백 폴링은 그대로
        assert "if (!force && wsIsOpen() && (Date.now() - wsLastStatusAt) < WS_ALIVE_POLL_MS) { return; }" in page

        # + 추가 즉시 피드백과 메타데이터 전송
        assert 'addBtn.textContent = "추가 중...";' in page
        assert 'addBtn.textContent = "✓ 추가됨";' in page
        assert 'title: item.title || "",' in page
        assert 'uploader: item.uploader || "",' in page
        assert "duration: item.duration_seconds," in page
        assert 'thumbnail: item.thumbnail || ""' in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


def test_add_action_already_playing_enqueues_lazy_track_without_extract(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path, queue_size=2)
    bot.extract_error = RuntimeError("이미 재생 중일 때 extract_tracks 를 부르면 안 된다")
    prefetched = []
    bot._ensure_prefetch_task = lambda url: prefetched.append(url)
    server = make_server(bot, tmp_path)
    url = "https://www.youtube.com/watch?v=fanfare123"

    async def scenario(client):
        before_current = state.current
        resp = await client.post(
            "/api/action",
            json={
                "action": "add",
                "guild_id": str(guild.id),
                "url": url,
                "title": "다비치 - 광파레 / Kpop / lyrics / 가사",
                "uploader": "NN Music",
                "duration": 210,
                "thumbnail": "https://i.ytimg.com/vi/fanfare123/hq.jpg",
            },
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True and body.get("fast_path") is True
        # yt-dlp 추출(extract_tracks)을 전혀 기다리지 않는다
        assert bot.extract_calls == []
        assert state.current is before_current  # 재생 중인 곡은 그대로
        assert len(state.queue) == 3
        lazy = state.queue[-1]
        assert lazy.title == "다비치 - 광파레 / Kpop / lyrics / 가사"
        assert lazy.uploader == "NN Music"
        assert lazy.duration == pytest.approx(210.0)
        assert lazy.stream_url == ""
        assert lazy.webpage_url == url
        assert lazy.needs_stream_resolution is True
        # 미리 풀기는 백그라운드로 걸어 둔다
        assert prefetched == [url]
        # 응답의 상태 스냅샷에도 새 대기열이 바로 반영되고, WebSocket 클라이언트에도 푸시된다
        assert body["status"]["player"]["queue_count"] == 3
        assert body["status"]["player"]["current"]["title"] == "아이유 - 좋은날"

    run_with_client(server, scenario)


def test_advance_and_playback_finished_hook_dashboard_status_broadcast():
    src = (PROJECT_ROOT / "bot.py").read_text(encoding="utf-8")
    assert "def _notify_dashboard_status(self, guild_id" in src
    assert "web_dashboard.schedule_status_broadcast(self, guild_id)" in src
    # 곡 시작(advance) · 대기열 소진(정지) · 재생 종료 콜백에서 푸시를 예약한다
    assert src.count("self._notify_dashboard_status(guild.id)") >= 2
    assert src.count("self._notify_dashboard_status(guild_id)") >= 1
    dash_src = (PROJECT_ROOT / "web_dashboard.py").read_text(encoding="utf-8")
    assert "def schedule_status_broadcast(bot: Any, guild_id: Any = None) -> None:" in dash_src
    assert 'app.router.add_get("/ws/control", self.handle_ws_control)' in dash_src
    assert 'await self.broadcast_status(guild_id)' in dash_src


# ---------------------------------------------------------------------------
# Bot UI 13.1 — 중앙 슬림 검색창 · 리퀴드 글래스 · 스프링 애니메이션 · 설정 슬라이더 · ESC · 로그인 유지
# ---------------------------------------------------------------------------
def test_dashboard_12_5_centered_slim_search_liquid_glass_typography_and_ambient_css():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )

        # 1) 데스크톱(>1024px): 검색창·검색 결과 드롭다운이 최대 520px 로 가운데 정렬된다
        assert "@media (min-width: 1025px) {" in page
        assert (
            "grid-template-columns: minmax(0, 1fr) min(520px, calc(100vw - var(--side-w) - 596px)) minmax(0, 1fr);"
            in page
        )
        desktop = page.split("@media (min-width: 1025px) {", 1)[1].split(
            "@media (min-width: 1025px) and (max-width: 1360px)", 1
        )[0]
        assert "grid-column: 2; grid-row: 1; justify-self: center;" in desktop
        assert "width: 100%; max-width: 520px; min-width: 0; flex: none;" in desktop
        assert ".voice-controls { grid-column: 3; grid-row: 1; justify-self: end; min-width: 0; }" in desktop
        assert "@media (min-width: 1025px) and (max-width: 1360px)" in page
        # 상단 바 z-index 가 콘텐츠보다 위, 검색 드롭다운은 그 안에서 가장 위
        topbar_rule = re.search(r"(?m)^\.topbar\s*\{([^}]*)\}", page, re.S).group(1)
        assert "z-index: 25;" in topbar_rule
        assert "position: absolute; left: 0; right: 0; top: 100%; z-index: 60;" in page
        # 검색 결과 카드는 #search-shell 안, #search-shell 은 .topbar 안에 실제로 들어 있다
        topbar_html = page.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]
        shell_html = topbar_html.split('id="search-shell"', 1)[1].split('class="voice-controls"', 1)[0]
        assert 'id="search-results-card"' in shell_html
        assert 'id="search-input"' in shell_html and 'id="search-btn"' in shell_html
        # 태블릿(641~1024) 은 flex 유지, 모바일(<=640) 은 전체 폭 유지
        tablet = page.split("@media (max-width: 1024px) {", 1)[1].split(
            "@media (max-width: 640px)", 1
        )[0]
        assert ".search-shell { flex: 1 1 240px; }" in tablet
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split("/* ── Bot UI 12.0: 소식 탭", 1)[0]
        assert ".search-shell { flex: 0 0 auto; width: 100%; }" in mobile

        # 2) Apple Liquid Glass + 스프링 애니메이션
        assert "--glass-blur: blur(10px) saturate(150%);" in page
        assert (
            "--glass-highlight: inset 0 1px 0 rgba(255,255,255,0.14), inset 0 0 0 1px rgba(255,255,255,0.06), 0 12px 32px rgba(0,0,0,0.28);"
            in page
        )
        assert "backdrop-filter: var(--glass-blur); -webkit-backdrop-filter: var(--glass-blur);" in page
        assert "--ease-spring: cubic-bezier(0.22, 1, 0.36, 1);" in page
        assert ".panel:not([hidden]) { animation: panelIn var(--motion-dur, 300ms) var(--ease-spring) both; }" in page
        assert "@keyframes panelIn" in page
        assert "@keyframes searchDropIn" in page
        assert ".search-results-panel:not([hidden]) { animation: searchDropIn var(--motion-dur, 300ms) var(--ease-spring) both; }" in page
        assert "from { opacity: 0; transform: translateY(calc(var(--motion-dist, 10px) * -0.4)) scaleY(var(--motion-scale-from, 0.98)); }" in page
        assert "@keyframes rowIn" in page
        assert ".track-row { animation: rowIn var(--motion-dur, 300ms) var(--ease-spring) both; }" in page
        assert "@media (hover: hover) {" in page
        assert "transform: translateY(calc(-1px * var(--motion-scale, 1))) scale(var(--motion-hover-scale, 1.015));" in page
        assert "transform: scale(var(--motion-scale-from, 0.98));" in page
        assert "@media (prefers-reduced-motion: reduce) {" in page
        assert (
            ".panel:not([hidden]), .search-results-panel:not([hidden]), .track-row, .toast:not([hidden]) { animation: none !important; }"
            in page
        )
        # 설정 모달 · 모바일 시트 스프링 전환
        assert "transition: opacity 0.22s ease, transform var(--motion-dur, 300ms) var(--ease-spring), visibility 0s linear var(--motion-dur, 300ms);" in page
        assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.22s ease, visibility 0s linear var(--motion-dur, 300ms);" in page

        # 3) 앰비언트 배경: 기본 레이어에는 CSS 블러 없음(13.1 프리블러 캔버스), 배경 진하기는 다크 0.60 · 라이트 0.20 (13.4)
        assert "filter: blur(var(--ambient-blur, 42px)) saturate(1.7);" not in page
        assert ".ambient-layer.is-fallback.active { opacity: calc(var(--ambient-opacity, 0.60) * 0.78); }" in page
        assert not re.search(r"(?<!-webkit-backdrop-)(?<!backdrop-)filter:\s*blur\(", page)
        assert ".ambient-layer.active { opacity: var(--ambient-opacity, 0.60); }" in page
        assert '[data-theme="light"] .ambient-layer.active { opacity: var(--ambient-opacity, 0.20); }' in page
        assert '[data-theme="light"] .ambient-scrim { background: rgba(241,245,249,0.45); }' in page
        assert "blur(68px)" not in page

        # 4) Pretendard · 고대비 · 가독성
        assert (
            "https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css"
            in page
        )
        assert 'font-family: "Pretendard Variable", Pretendard, -apple-system, BlinkMacSystemFont, "Segoe UI"' in page
        assert "-webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;" in page
        root_block = page.split(":root {", 1)[1].split("}", 1)[0]
        assert "--muted: #b8becb;" in root_block
        assert "--surface-card: rgba(18,20,26,0.72);" in root_block
        light_block = page.split('[data-theme="light"] {', 1)[1].split("}", 1)[0]
        assert "--muted: #475569;" in light_block
        assert "--surface-card: rgba(255,255,255,0.82);" in light_block
        assert "text-shadow: 0 1px 3px rgba(0,0,0,0.28);" in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


def test_settings_12_5_ambient_sliders_motion_presets_and_escape_handler_js():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 13.4", authenticated=True, bot_name="리마인"
    )
    # 설정 모달 — 배경 효과/애니메이션 느낌 섹션과 컨트롤
    for needle in (
        "<h3>배경 효과</h3>",
        "<h3>애니메이션 느낌</h3>",
        'id="ambient-blur-slider" min="0" max="100" step="1" value="42"',
        'id="ambient-opacity-slider" min="0" max="100" step="1" value="60"',
        'id="ambient-blur-value">42%<',
        'id="ambient-opacity-value">60%<',
        'id="ambient-reset-btn">기본값<',
        'data-motion-option="calm"',
        'data-motion-option="comfort"',
        'data-motion-option="lively"',
        ">차분한<",
        ">컴포트<",
        ">활발한<",
        "블러 강도",
        "배경 진하기",
    ):
        assert needle in page, needle

    # 애니메이션 느낌 3프리셋 CSS
    assert '[data-motion="calm"] {' in page
    assert "--ease-spring: cubic-bezier(0.25, 0.1, 0.25, 1);" in page
    assert '[data-motion="lively"] {' in page
    assert "--ease-spring: cubic-bezier(0.34, 1.75, 0.5, 1);" in page
    assert "--motion-dur: 160ms;" in page and "--motion-dur: 300ms;" in page and "--motion-dur: 420ms;" in page
    assert "--motion-dist: 2px;" in page and "--motion-dist: 10px;" in page and "--motion-dist: 14px;" in page
    assert "--motion-scale-from: 0.995;" in page and "--motion-scale-from: 0.96;" in page
    assert "--motion-hover-scale: 1.0;" in page and "--motion-hover-scale: 1.02;" in page
    assert "--motion-scale: 1.05;" in page

    # JS — localStorage 키 · 슬라이더 % 표시(42% -> 42px) · 리셋 · 프리셋 · 첫 화면 인라인 적용
    for needle in (
        'var MOTION_KEY = "botui_motion_preset";',
        'var AMBIENT_BLUR_KEY = "botui_ambient_blur";',
        'var AMBIENT_OPACITY_KEY = "botui_ambient_opacity";',
        "var AMBIENT_DEFAULT_BLUR = 42;",
        "var AMBIENT_DEFAULT_OPACITY_DARK = 60;",
        "var AMBIENT_DEFAULT_OPACITY_LIGHT = 20;",
        'document.documentElement.style.setProperty("--ambient-blur", value + "px");',
        'document.documentElement.style.setProperty("--ambient-opacity", String(value / 100));',
        'clampAmbientPercent(ambientBlurSlider.value, AMBIENT_DEFAULT_BLUR) + "%"',
        "removeStored(AMBIENT_BLUR_KEY);",
        "removeStored(AMBIENT_OPACITY_KEY);",
        "function applyMotionPreset(preset, persist)",
        'document.documentElement.setAttribute("data-motion", mode);',
        "function loadAmbientPrefs()",
        "loadAmbientPrefs();",
        'ambientBlurSlider.addEventListener("input"',
        'ambientOpacitySlider.addEventListener("input"',
        'window.localStorage.getItem("botui_motion_preset")',
    ):
        assert needle in page, needle
    # 블러 강도 값 라벨은 % 로 보여 준다 (기본 42%)
    assert 'id="ambient-blur-value">42%<' in page
    assert 'id="ambient-blur-value">42px<' not in page

    # ESC — 설정 → 시트/확인 상자/소식 상세 → 검색 드롭다운 순서로 닫힌다
    esc_start = page.index("// Bot UI 13.0: ESC —")
    esc_block = page[esc_start:esc_start + 1400]
    order = [
        'if (lyrics.bgPopOpen) { setLyricsBgPop(false); return; }',
        'if (settingsModal && settingsModal.classList.contains("open")) { closeSettings(); return; }',
        'if (nowSheet && nowSheet.classList.contains("open")) { closeSheet(); return; }',
        'if (typeof closeConfirm === "function" && typeof pendingConfirm !== "undefined" && pendingConfirm) { closeConfirm(); return; }',
        "if (openNewsDetail && !openNewsDetail.hidden && newsPanel && !newsPanel.hidden) { closeNewsDetail(); return; }",
        'if (ev.key === "Escape" && isSearchOpen()) {',
    ]
    positions = [esc_block.index(line) for line in order]
    assert positions == sorted(positions)
    # 예전의 따로 노는 Escape 핸들러들은 제거됐다 (전역 핸들러 하나만)
    assert page.count('if (ev.key === "Escape") { closeSettings(); }') == 0
    assert page.count('if (ev.key === "Escape") { closeSheet(); }') == 0

    # 실시간 타이핑 검색은 live=1 을 붙여 보낸다 (수동 제출은 live 없음)
    assert 'var searchUrl = "/api/search?q=" + encodeURIComponent(q) + (live ? "&live=1" : "");' in page
    assert 'var res = await fetch(searchUrl, {' in page


def test_search_12_5_live_search_skips_prefetch_and_manual_caps_to_one(tmp_path):
    assert web_dashboard.SEARCH_PREFETCH_COUNT == 1
    assert bot_module.SEARCH_PREFETCH_COUNT == 1

    bot, _guild, _vc, _state = make_playing_bot(tmp_path)
    bot.search_results = [
        {
            "title": "곡 %d" % i,
            "uploader": "채널",
            "duration": 60,
            "thumbnail": None,
            "webpage_url": "https://www.youtube.com/watch?v=lv%d" % i,
            "is_live": False,
        }
        for i in range(1, 5)
    ]
    started = []

    async def fake_prefetch(url):
        started.append(url)

    bot.prefetch_track_stream = fake_prefetch
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 실시간(live=1) 은 prefetch_track_stream 을 전혀 띄우지 않는다 (GET · POST 모두)
        live = await client.get("/api/search?q=live&live=1")
        assert live.status == 200
        live_body = await live.json()
        assert live_body["live"] is True and len(live_body["results"]) == 4
        live_post = await client.post("/api/search", json={"q": "live", "live": True})
        assert live_post.status == 200 and (await live_post.json())["live"] is True
        await asyncio.sleep(0.05)
        assert started == []
        assert not web_dashboard._SEARCH_PREFETCH_TASKS

        # 수동 검색(Enter · 검색 버튼)은 상위 1곡만 미리 푼다
        manual = await client.get("/api/search?q=manual")
        assert manual.status == 200
        assert (await manual.json())["live"] is False
        for _ in range(100):
            if started:
                break
            await asyncio.sleep(0.01)
        assert started == ["https://www.youtube.com/watch?v=lv1"]
        for _ in range(100):
            if not web_dashboard._SEARCH_PREFETCH_TASKS:
                break
            await asyncio.sleep(0.01)
        assert not web_dashboard._SEARCH_PREFETCH_TASKS

    run_with_client(server, scenario)


def test_bot_search_tracks_live_skips_prefetch_and_ytdlp_fallback(monkeypatch):
    bot = bot_module.MusicBot()
    calls = []
    results = [
        {
            "id": "p1",
            "title": "곡 1",
            "uploader": "",
            "duration": 1,
            "thumbnail": None,
            "webpage_url": "https://www.youtube.com/watch?v=livep1",
            "is_live": False,
        }
    ]

    def fake_extract(query, limit, *, allow_ytdlp_fallback=True):
        calls.append((query, limit, allow_ytdlp_fallback))
        return list(results)

    monkeypatch.setattr(bot_module, "extract_search_results_sync", fake_extract)
    prefetched = []
    bot._ensure_prefetch_task = lambda url: prefetched.append(url)

    async def scenario():
        got = await bot.search_tracks("질문", 5, live=True)
        assert got == results
        assert calls == [("질문", 5, False)]  # live=1: yt-dlp 폴백 없음
        assert prefetched == []  # live=1: prefetch 없음
        await bot.search_tracks("질문", 5, prefetch=False)
        assert prefetched == []
        await bot.search_tracks("질문", 5)
        assert prefetched == ["https://www.youtube.com/watch?v=livep1"]  # 수동은 1곡만

    asyncio.run(scenario())


def test_sessions_12_5_persist_across_restart_and_clear_on_logout(tmp_path):
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    sessions_file = tmp_path / ".dashboard_sessions.json"
    server_a = make_server(bot, tmp_path)
    assert server_a.sessions_path == str(sessions_file)

    discord_token = server_a.create_discord_session(
        {
            "id": "555444333222111000",
            "username": "seoungbeenyu13",
            "display_name": "성빈",
            "avatar_url": "",
        },
        [str(guild.id)],
    )
    assert sessions_file.exists()
    assert (os.stat(sessions_file).st_mode & 0o777) == 0o600
    stored = json.loads(sessions_file.read_text(encoding="utf-8"))
    assert discord_token in stored["discord_sessions"]
    assert "access_token" not in json.dumps(stored, ensure_ascii=False)

    # 관리자 로그인도 디스크에 해시로 저장된다 (토큰 원문은 파일에 없다)
    admin_holder = {}

    async def login_scenario(client):
        resp = await do_login(client)
        assert resp.status == 303
        cookie_pair = resp.headers.get("Set-Cookie", "").split(";", 1)[0]
        admin_holder["cookie"] = cookie_pair
        body = await (await client.get("/api/status")).json()
        assert body["authenticated"] is True

    run_with_client(server_a, login_scenario)
    assert admin_holder["cookie"].startswith(web_dashboard.SESSION_COOKIE_NAME + "=")
    admin_token = admin_holder["cookie"].split("=", 1)[1]
    stored_text = sessions_file.read_text(encoding="utf-8")
    stored = json.loads(stored_text)
    assert len(stored["admin_sessions"]) == 1
    assert admin_token not in stored_text  # 해시만 저장

    # ?업데이트·?재시작 시뮬레이션 — 같은 파일을 읽는 새 DashboardServer 인스턴스
    server_b = make_server(bot, tmp_path)
    assert discord_token in server_b._discord_sessions
    assert len(server_b._admin_sessions) == 1

    async def after_restart_scenario(client):
        headers = {
            "Cookie": admin_holder["cookie"]
            + "; botui_discord_session="
            + discord_token
        }
        status = await (await client.get("/api/status", headers=headers)).json()
        assert status["authenticated"] is True  # 관리자 로그인 유지
        assert status["user"] is not None and status["user"]["display_name"] == "성빈"  # Discord 로그인 유지
        assert [g["id"] for g in status["guilds"]] == [str(guild.id)]  # 로그인 사용자 서버 필터도 유지

        # 로그아웃 — 메모리와 디스크(.dashboard_sessions.json)에서 함께 지운다
        logout = await client.post("/api/logout", headers=headers)
        assert logout.status == 200
        saved = json.loads(sessions_file.read_text(encoding="utf-8"))
        assert discord_token not in saved["discord_sessions"]
        assert saved["admin_sessions"] == {}
        assert saved["revoked_admin"]  # 같은 관리자 쿠키 재사용 차단

    run_with_client(server_b, after_restart_scenario)

    # 로그아웃 뒤 새 인스턴스에서도 로그인 풀린 상태 (서명이 맞아도 취소된 관리자 세션은 거절)
    server_c = make_server(bot, tmp_path)
    assert server_c._discord_sessions == {}
    assert server_c._admin_sessions == {}

    async def after_logout_scenario(client):
        headers = {
            "Cookie": admin_holder["cookie"]
            + "; botui_discord_session="
            + discord_token
        }
        status = await (await client.get("/api/status", headers=headers)).json()
        assert status["authenticated"] is False
        assert status["user"] is None

    run_with_client(server_c, after_logout_scenario)

    # /api/auth/logout 별칭도 같은 정리를 한다
    async def alias_logout_scenario(client):
        discord2 = server_c.create_discord_session({"id": "2", "display_name": "둘"}, None)
        headers = {"Cookie": "botui_discord_session=" + discord2}
        resp = await client.post("/api/auth/logout", headers=headers)
        assert resp.status == 200 and (await resp.json())["ok"] is True
        saved = json.loads(sessions_file.read_text(encoding="utf-8"))
        assert discord2 not in saved["discord_sessions"]

    run_with_client(server_c, alias_logout_scenario)


def test_sessions_12_5_expired_entries_are_pruned_and_file_stays_private(tmp_path):
    bot = DummyBot(tmp_path)
    path = tmp_path / ".dashboard_sessions.json"
    now = time.time()
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "discord_sessions": {
                    "alive": {
                        "user": {"id": "1"},
                        "guild_ids": None,
                        "created_at": now,
                        "expires_at": now + 3600,
                    },
                    "dead": {
                        "user": {"id": "2"},
                        "guild_ids": None,
                        "created_at": now - 100,
                        "expires_at": now - 10,
                    },
                },
                "admin_sessions": {
                    "h_alive": {"created_at": now, "expires_at": now + 3600},
                    "h_dead": {"created_at": now - 100, "expires_at": now - 1},
                },
                "revoked_admin": {"h_revoked_old": now - 1, "h_revoked_alive": now + 3600},
            }
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o644)

    server = make_server(bot, tmp_path)
    assert set(server._discord_sessions) == {"alive"}
    assert set(server._admin_sessions) == {"h_alive"}
    assert set(server._revoked_admin_sessions) == {"h_revoked_alive"}
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert set(saved["discord_sessions"]) == {"alive"}
    assert set(saved["admin_sessions"]) == {"h_alive"}
    assert set(saved["revoked_admin"]) == {"h_revoked_alive"}
    assert (os.stat(path).st_mode & 0o777) == 0o600

    gitignore = (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert ".dashboard_sessions.json" in gitignore


# ---------------------------------------------------------------------------
# Bot UI 13.1 — Liquid Glass 사이드바 · 모든 버튼 유리 · GPU 최적화 · 저사양 모드
#               · HD 배경 · 애니메이션 프리셋 · 퇴장 애니메이션 · 모바일 탭 스와이프
# ---------------------------------------------------------------------------
def _css_rule(page, selector):
    m = re.search(r"(?m)^" + re.escape(selector) + r"\s*\{([^}]*)\}", page, re.S)
    assert m, selector
    return m.group(1)


def test_dashboard_13_0_liquid_glass_sidebar_pill_settings_and_buttons():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 사이드바 활성 탭 뒤에서 미끄러지는 Liquid Glass 알약
        assert '<span class="nav-glass-pill" id="nav-glass-pill" aria-hidden="true"></span>' in page
        pill = _css_rule(page, ".nav-glass-pill")
        assert "linear-gradient(135deg, rgba(255,255,255,0.22) 0%, rgba(255,255,255,0.08) 100%);" in pill
        assert (
            "inset 0 1px 0 rgba(255,255,255,0.36), inset 0 -1px 0 rgba(255,255,255,0.08), "
            "inset 0 0 0 1px rgba(255,255,255,0.16), 0 8px 20px rgba(0,0,0,0.28);" in pill
        )
        assert "transform: translate3d(0, 0, 0);" in pill
        assert "will-change" not in pill   # Bot UI 13.1: 상시 will-change 제거 (VRAM 고정 방지)
        assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring)" in pill
        light_pill = _css_rule(page, '[data-theme="light"] .nav-glass-pill')
        assert "linear-gradient(135deg, rgba(15,23,42,0.09) 0%, rgba(15,23,42,0.04) 100%);" in light_pill
        assert "border: 1px solid rgba(15,23,42,0.11);" in light_pill
        # 납작한 흰색 배경은 사라지고 밝은 흰 글자(라이트는 짙은 슬레이트 글자)
        assert ".nav-btn.active { background: transparent; color: #ffffff; text-shadow: 0 1px 2px rgba(0,0,0,0.35); }" in page
        assert '[data-theme="light"] .nav-btn.active { color: #0f172a; text-shadow: none; }' in page
        assert ".nav-btn.active { background: var(--white); color: var(--ink); }" not in page
        assert "function positionNavGlassPill()" in page
        assert 'navGlassPill.style.transform = "translate3d(0, " + pillY + "px, 0)";' in page
        # Bot UI 15.4: 폴드 접힘 레일에서는 활성 아이콘을 감싸는 44×44 원형 캡슐, 펼침·PC 에서는 탭 행 전체 알약
        assert 'var foldCollapsed = !!root && root.getAttribute("data-fold-rail") === "collapsed";' in page
        assert "pillW = 44; pillH = 44; pillY = activeBtn.offsetTop + Math.round((h - 44) / 2);" in page
        assert "function scheduleNavGlassPill()" in page

        # 2) ⚙️ 설정 버튼 유리 질감 + 호버 쉰
        settings_btn = _css_rule(page, ".side-settings-btn")
        assert "border: 1px solid var(--lg-border); background: var(--lg-bg); color: var(--lg-ink);" in settings_btn
        assert "box-shadow: var(--lg-rim);" in settings_btn
        assert "background-size: 180% 180%; background-position: 0% 0%;" in settings_btn
        assert ".side-settings-btn:hover { background-image: var(--lg-bg-hover); background-position: 100% 100%;" in page

        # 3) 모든 버튼·알약 공통 GPU-free Liquid Glass 토큰
        root_block = page.split(":root {", 1)[1].split("}", 1)[0]
        assert "--lg-bg: linear-gradient(135deg, rgba(255,255,255,0.22) 0%, rgba(255,255,255,0.09) 48%, rgba(255,255,255,0.15) 100%);" in root_block
        assert "--lg-rim: inset 0 1px 0 rgba(255,255,255,0.34)," in root_block
        light_block = page.split('[data-theme="light"] {', 1)[1].split("}", 1)[0]
        assert "--lg-ink: #0f172a;" in light_block
        for sel in (".btn-white", ".btn-ghost", ".btn-add", ".btn-text", ".btn-x", ".play-btn", ".pb-icon", ".mini-btn", ".st-refresh", ".news-back", ".mh-settings", ".settings-close", ".search-btn"):
            assert sel in page, sel
        assert (
            "background-color: transparent; background-image: var(--lg-bg); color: var(--lg-ink); "
            "border: 1px solid var(--lg-border);" in page
        )
        # 검색 버튼: 프로스트 유리 알약 (흰색 단색 아님)
        assert 'class="btn-white search-btn" id="search-btn"' in page
        assert "background-image: linear-gradient(135deg, rgba(255,255,255,0.28) 0%, rgba(255,255,255,0.12) 48%, rgba(255,255,255,0.20) 100%);" in page
        # 검색 입력창 · NOW PLAYING 카드 · 대기열 카드 · 스피커(음소거) 배지 유리 질감
        assert "border: 1px solid var(--lg-border); background: var(--lg-bg), var(--card-2); color: var(--lg-ink);" in page
        card = _css_rule(page, ".card")
        assert "background: var(--surface-card);" in card
        assert "box-shadow: var(--glass-rim), 0 12px 32px rgba(0,0,0,0.26);" in card
        now_pill = page.split(".speaker-badge {", 1)[1].split("}", 1)[0]
        assert "background: var(--lg-bg); color: var(--lg-ink); border: 1px solid var(--lg-border);" in now_pill
        assert "inset 0 1px 0 rgba(255,255,255,0.34)" in now_pill
        # 버튼에는 backdrop-filter 를 쓰지 않는다
        for sel in (".btn-white", ".btn-ghost", ".btn-add", ".play-btn", ".pb-icon", ".side-settings-btn"):
            assert "backdrop-filter" not in _css_rule(page, sel), sel

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_13_0_gpu_optimization_and_lite_perf_mode():
    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 경량 블러 토큰 + 진짜 떠 있는 오버레이 2곳에만 backdrop-filter
        assert "--glass-blur: blur(10px) saturate(150%);" in page
        assert len(re.findall(r"(?<!-webkit-)backdrop-filter: var\(--glass-blur\);", page)) == 2
        assert len(re.findall(r"-webkit-backdrop-filter: var\(--glass-blur\);", page)) == 2
        # Bot UI 14.2: 숨김·닫힘 상태에서는 backdrop-filter: none — 보일 때만 var(--glass-blur)
        search_panel = page.split(".search-results-panel {", 1)[1].split("}", 1)[0]
        assert "backdrop-filter: none;" in search_panel
        search_panel_open = page.split(".search-results-panel:not([hidden]):not(.is-closing) {", 1)[1].split("}", 1)[0]
        assert "backdrop-filter: var(--glass-blur);" in search_panel_open
        modal = page.split(".settings-modal {", 1)[1].split("}", 1)[0]
        assert "backdrop-filter: none;" in modal
        modal_open = page.split(".settings-modal.open:not(.is-closing) {", 1)[1].split("}", 1)[0]
        assert "backdrop-filter: var(--glass-blur);" in modal_open
        # 무거운 유리 블러를 걷어낸 표면들
        for sel in (".card", ".stat-card", ".sidebar", ".topbar", ".player-bar", ".news-list", ".news-detail", ".status-page"):
            assert "backdrop-filter" not in _css_rule(page, sel), sel
        assert "blur(22px) saturate(165%)" not in page
        for sel in (".search-input", ".search-results-panel", ".settings-modal"):
            rule = _css_rule(page, sel)
            assert "blur(14px)" not in rule, sel
        # 모바일 표면도 같은 방식 (미디어 쿼리 안)
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split("/* ── Bot UI 12.0: 소식 탭", 1)[0]
        assert "backdrop-filter" not in mobile

        # .ambient-layer 합성 최적화 (Bot UI 13.1/16.0): 상시 CSS 필터·will-change 없이 고정된 정적 비트맵만
        ambient = _css_rule(page, ".ambient-layer")
        assert "contain: strict;" in ambient
        assert "will-change" not in ambient
        assert "filter" not in ambient
        assert "position: fixed; inset: 0;" in ambient
        assert "transform: none; animation: none;" in ambient
        assert "transition: opacity 0.9s ease;" in ambient
        assert ".ambient-layer.is-fading { will-change: opacity; }" in page
        assert "filter: blur(var(--ambient-blur, 42px)) saturate(1.7);" not in page
        assert "filter 0.12s" not in ambient
        assert "transition: opacity 0.9s ease, filter 0.12s linear" not in page

        # Bot UI 17.0: 저사양(lite) 모드 제거 — 설정에는 리퀴드 글래스 on/off 토글 하나만 (기본 켜짐)
        assert '<h3>성능</h3>' not in page
        assert "저사양 그래픽 모드" not in page
        assert "data-perf" not in page
        assert "botui_perf_mode" not in page
        assert "PERF_KEY" not in page
        assert "applyPerfMode" not in page
        assert '<h3>리퀴드 글래스</h3>' in page
        assert 'class="glass-toggle" for="glass-enabled-toggle"' in page
        assert 'id="glass-enabled-toggle" role="switch" aria-label="리퀴드 글래스" checked' in page
        assert 'var GLASS_ENABLED_KEY = "botui_glass_enabled";' in page
        assert 'window.localStorage.getItem("botui_glass_enabled") === "0"' in page
        assert 'html[data-glass="off"] {' in page
        assert 'html[data-glass="off"] .card,' in page
        assert 'html[data-glass="off"] .ambient-bg' not in page   # 끄더라도 앰비언트 배경은 숨기지 않는다





def test_dashboard_13_0_motion_presets_preview_exit_animations_mobile_pill_and_hd_ambient():
    import esprima

    page = web_dashboard.render_dashboard_html(
        "Bot UI 13.4", authenticated=True, bot_name="리마인"
    )
    # 1) 애니메이션 느낌 3단계가 확실히 다른 변수 세트
    calm = page.split('[data-motion="calm"] {', 1)[1].split("}", 1)[0]
    comfort = page.split('[data-motion="comfort"] {', 1)[1].split("}", 1)[0]
    lively = page.split('[data-motion="lively"] {', 1)[1].split("}", 1)[0]
    assert "--ease-spring: cubic-bezier(0.25, 0.1, 0.25, 1);" in calm
    assert "--motion-dur: 160ms;" in calm and "--motion-dist: 2px;" in calm
    assert "--motion-scale-from: 0.995;" in calm and "--motion-hover-scale: 1.0;" in calm
    assert "--ease-spring: cubic-bezier(0.22, 1, 0.36, 1);" in comfort
    assert "--motion-dur: 300ms;" in comfort and "--motion-dist: 10px;" in comfort
    assert "--motion-scale-from: 0.98;" in comfort and "--motion-hover-scale: 1.015;" in comfort
    assert "--ease-spring: cubic-bezier(0.34, 1.75, 0.5, 1);" in lively
    assert "--motion-dur: 420ms;" in lively and "--motion-dist: 14px;" in lively
    assert "--motion-scale-from: 0.96;" in lively and "--motion-hover-scale: 1.02;" in lively
    assert "--motion-scale: 1.05;" in lively
    # 패널·검색 드롭다운·모달·시트·행·호버/누름에 변수 연결
    assert "animation: panelIn var(--motion-dur, 300ms) var(--ease-spring) both;" in page
    assert "animation: searchDropIn var(--motion-dur, 300ms) var(--ease-spring) both;" in page
    assert "animation: rowIn var(--motion-dur, 300ms) var(--ease-spring) both;" in page
    assert "from { opacity: 0; transform: translateY(var(--motion-dist, 10px)) scale(var(--motion-scale-from, 0.98)); }" in page
    assert "scale(var(--motion-hover-scale, 1.015));" in page
    assert "transform: scale(var(--motion-scale-from, 0.98));" in page
    assert "transform: translateY(-54%, -50%)" not in page
    assert "scale(var(--motion-scale-from, 0.98)); width: min(92vw, 460px);" in page
    assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring)" in page

    # 2) Bot UI 13.2: 별도 미리보기 트랙 제거 · iOS식 슬라이딩 Liquid Glass 세그먼트 캡슐
    assert 'id="motion-preview"' not in page
    assert "motion-preview-dot" not in page
    assert "motionPreviewSlide" not in page
    assert "motionOptPop" not in page
    assert "playMotionPreview" not in page
    assert "is-preview" not in page
    assert 'id="theme-glass-pill"' in page and 'id="motion-glass-pill"' in page and 'id="lyric-weight-glass-pill"' in page
    assert page.count('class="seg-glass-pill"') == 3
    assert 'class="motion-hint">차분한(빠르고 담백) · 컴포트(부드러운 글라이드) · 활발한(통통 스프링)</p>' in page
    assert "function positionSegGlassPills()" in page
    assert "function scheduleSegGlassPills()" in page
    assert 'pill.style.transform = "translate3d(" + active.offsetLeft + "px, 0, 0)";' in page
    assert 'pill.style.width = active.offsetWidth + "px";' in page
    assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.18s ease;" in page
    assert "scheduleSegGlassPills();" in page
    active_rule = page.split(".theme-opt.active, .motion-opt.active {", 1)[1].split("}", 1)[0]
    assert "background" not in active_rule and "border" not in active_rule and "box-shadow" not in active_rule
    assert "color: var(--lg-ink); font-weight: 800;" in active_rule

    # 3) 열림 + 닫힘(퇴장) 애니메이션 — transform·opacity 만
    assert ".settings-modal.is-closing { pointer-events: none; }" in page
    assert "visibility: hidden;" in modal_rule(page)
    assert 'settingsModal.classList.add("is-closing");' in page
    assert "settingsCloseTimer" in page
    assert "@keyframes searchDropOut" in page
    assert "to { opacity: 0; transform: translateY(-6px) scale(0.97); }" in page
    assert ".search-results-panel.is-closing { animation: searchDropOut 200ms ease both; pointer-events: none; }" in page
    assert 'searchCard.classList.add("is-closing");' in page
    assert "searchCard.hidden = true;" in page
    assert "@keyframes toastIn" in page and "@keyframes toastOut" in page
    assert "function hideToast()" in page
    assert 'toast.classList.add("is-closing");' in page
    assert "animation: toastIn var(--motion-dur, 300ms) var(--ease-spring) both;" in page
    sheet = page.split("  .now-sheet {", 1)[1].split("}", 1)[0]
    assert "opacity: 0;" in sheet
    assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.22s ease" in sheet
    assert ".now-sheet.open { transform: translateY(0); opacity: 1; pointer-events: auto; visibility: visible;" in page
    # prefers-reduced-motion 에서 퇴장 애니메이션도 해제
    assert ".toast:not([hidden]) { animation: none !important; }" in page

    # 4) 모바일 하단 탭 바 Liquid Glass 슬라이딩 알약 + 좌우 스와이프
    assert '<span class="mtab-glass-pill" id="mtab-glass-pill" aria-hidden="true"></span>' in page
    assert ".mtab-glass-pill {" in page
    assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.2s ease;" in page
    assert ".mtab-glass-pill.is-dragging { transition: none; opacity: 1; }" in page
    assert "function positionMtabGlassPill(centerClientX)" in page
    assert 'mtabGlassPill.style.transform = "translate3d(" + (center - MTAB_PILL_W / 2) + "px, 0, 0)";' in page
    assert 'mobileTabbar.addEventListener("pointerdown"' in page
    assert 'window.addEventListener("pointermove"' in page
    assert 'window.addEventListener("pointerup", endMtabDrag' in page
    assert 'window.addEventListener("pointercancel", endMtabDrag' in page
    assert 'mtabGlassPill.classList.add("is-dragging");' in page
    assert "function suppressNextMtabClick()" in page
    assert "touch-action: pan-y;" in page
    # 하단 탭 바 · 미니플레이어 유리 쉰 + 스페큘러 상단 림
    assert "box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), 0 -8px 24px rgba(0,0,0,0.20);" in page
    assert "box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), inset 0 -1px 0 rgba(255,255,255,0.05), inset 0 0 0 1px rgba(255,255,255,0.05), var(--shadow-mini);" in page

    # 5) 앰비언트 HD 배경: YouTube 썸네일을 maxresdefault → sddefault → 원본 순으로 Image() 확인
    assert "function youtubeVideoIdFromThumb(url)" in page
    assert "function probeAmbientImage(url, onOk, onFail)" in page
    assert "new Image()" in page
    assert "if (img.naturalWidth > 120) { onOk(url); } else { onFail(); }" in page
    assert '"/maxresdefault.jpg"' in page and '"/sddefault.jpg"' in page
    assert "probeAmbientImage(maxUrl" in page
    assert "probeAmbientImage(sdUrl" in page
    assert "function resolveAmbientThumb(url, cb)" in page
    assert "var ytHdCache = {};" in page
    assert "ambientSeq" in page
    # 페이지 어디에도 하드코딩된 외부 https://i.ytimg.com 문자열이 없어 CSP/외부URL 테스트와 충돌하지 않는다
    assert "https://i.ytimg.com" not in page
    assert '"https:" + "//i.ytimg.com/vi/"' in page

    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    for script in scripts:
        esprima.parseScript(script)


def modal_rule(page):
    return page.split(".settings-modal {", 1)[1].split("}", 1)[0]


# ---------------------------------------------------------------------------
# Bot UI 13.1 — GPU·CPU·RAM 초경량 최적화 · 저사양 모드 수정 · Apple Light Liquid Glass
# ---------------------------------------------------------------------------
def test_dashboard_13_1_offscreen_canvas_preblur_ambient_and_no_idle_blur():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 오프스크린 캔버스 프리블러 렌더러 (Bot UI 13.4: 적응형 티어 + Blob object URL)
        assert 'document.createElement("canvas")' in page
        assert "function renderAmbientBitmap(url, tier, blurPx, cb)" in page
        assert 'var AMBIENT_TIER_CRISP = { key: "hd", w: 1280, h: 720, blurScale: 0.55 * (1280 / 960), quality: 0.92 };' in page
        assert 'var AMBIENT_TIER_MID = { key: "md", w: 960, h: 540, blurScale: 0.55, quality: 0.92 };' in page
        assert 'var AMBIENT_TIER_BOKEH = { key: "sm", w: 640, h: 360, blurScale: 0.55 * (640 / 960), quality: 0.92 };' in page
        assert "canvas.width = cw;" in page
        assert "canvas.height = ch;" in page
        assert 'img.crossOrigin = "anonymous";' in page
        assert 'tctx.filter = "blur(" + radius.toFixed(2) + "px)";' in page
        assert 'ctx.filter = "blur(" + radius.toFixed(2) + "px)" + sat;' in page
        assert "var AMBIENT_SATURATE = 1.42;" in page
        assert "var AMBIENT_BLUR_PASSES = 2;" in page
        assert 'var pad = Math.ceil(blurPx * 2) + 2;' in page
        assert 'canvas.toBlob(function (blob) {' in page
        assert '"image/webp"' in page and '"image/jpeg"' in page and "tier.quality" in page
        assert 'var dataUrl = canvas.toDataURL("image/jpeg", tier.quality);' in page
        assert "var AMBIENT_MAX_BLUR_PX = 36;" in page
        assert "function ambientBlurPx(pct, tier)" in page
        assert 'if (!ctx || typeof ctx.filter !== "string") { cb(null); return; }' in page
        assert "var AMBIENT_FADE_MS = 950;" in page
        assert 'prevLayer.style.backgroundImage = "";' in page
        assert "nextLayer.classList.add(\"is-fading\");" in page
        # 슬라이더 · 저사양 모드 전환 시 프리블러를 다시 굽는다 (슬라이더 미리보기는 cacheable=false)
        assert "function scheduleAmbientRepaint(delay, cacheable)" in page
        assert "scheduleAmbientRepaint(120, false);" in page
        assert "scheduleAmbientRepaint(0);" in page

        # 2) 폴백 경로: CORS·캔버스 오염·미지원 → 블러 없는 원본 + 스크림 베일 (Bot UI 14.1: CSS blur 필터 0)
        assert 'cachePut(ambientBlurCache, ambientBlurOrder, key, "css");' in page
        assert "applyAmbientLayer(resolvedUrl, true);   // CSS 폴백 (CSS 블러 없음 — 원본+스크림 베일 · GPU 0%)" in page
        assert 'if (fallback) { nextLayer.classList.add("is-fallback"); } else { nextLayer.classList.remove("is-fallback"); }' in page
        assert ".ambient-layer.is-fallback.active { opacity: calc(var(--ambient-opacity, 0.60) * 0.78); }" in page
        assert ".ambient-layer.is-fallback { filter: blur(" not in page
        assert not re.search(r"(?<!-webkit-backdrop-)(?<!backdrop-)filter:\s*blur", page)

        # 3) 풀스크린 상시 블러 · will-change 없음 — Bot UI 16.0: 고정(fixed) 레이어, 드리프트 transform/애니메이션 없음
        ambient = _css_rule(page, ".ambient-layer")
        assert "filter" not in ambient
        assert "will-change" not in ambient
        assert "position: fixed; inset: 0;" in ambient
        assert "transform: none; animation: none;" in ambient
        assert ".ambient-layer.is-fading { will-change: opacity; }" in page
        assert "filter: blur(var(--ambient-blur, 42px)) saturate(1.7);" not in page
        assert "scale(1.16)" not in page

        # 4) 유휴 요소의 영구 will-change 제거
        assert "will-change" not in _css_rule(page, ".nav-glass-pill")
        mtab = page.split("  .mtab-glass-pill {", 1)[1].split("  }", 1)[0]
        assert "will-change" not in mtab
        mini = page.split("  .mini-player {", 1)[1].split("  }", 1)[0]
        assert "will-change" not in mini

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_17_0_old_lite_mode_removed_and_liquid_glass_toggle_present():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 17.0", authenticated=True, bot_name="리마인"
    )
    # Bot UI 17.0: 저사양(lite) 모드 완전 제거 — data-perf · botui_perf_mode · applyPerfMode · isAmbientLite 흔적 0
    for gone in (
        "data-perf", "botui_perf_mode", "applyPerfMode", "isAmbientLite", "applyAmbientLiteBackdrop",
        "perf-mode-toggle", "perf-toggle", "perf-switch", "저사양 그래픽 모드",
        "lyrics-fs-lite-hint", "저사양 모드에서는 블러가 꺼져 있어요",
    ):
        assert gone not in page, gone
    # 리퀴드 글래스 토글 하나만 — 기본 켜짐(checked) · localStorage botui_glass_enabled
    assert '<h3>리퀴드 글래스</h3>' in page
    assert 'class="glass-toggle" for="glass-enabled-toggle"' in page
    assert 'id="glass-enabled-toggle" role="switch" aria-label="리퀴드 글래스" checked' in page
    assert 'var GLASS_ENABLED_KEY = "botui_glass_enabled";' in page
    assert 'window.localStorage.getItem("botui_glass_enabled") === "0"' in page
    assert "function applyGlassEnabled(enabled, persist)" in page
    assert 'document.documentElement.setAttribute("data-glass", "off");' in page
    # 끄면 유리 블러(backdrop-filter)·광택(그라데이션 · 림 하이라이트 · 유리 알약)만 끈다
    glass_off = page.split('/* ── Bot UI 17.0: 리퀴드 글래스 끄기 (html[data-glass="off"]) ──', 1)[1].split("/* 버튼·카드: 닿으면", 1)[0]
    assert "backdrop-filter: none !important" in glass_off
    assert "--glass-blur: none;" in glass_off
    assert "--lg-bg: none;" in glass_off and "--lg-bg-hover: none;" in glass_off
    assert "--glass-rim: none;" in glass_off and "--lg-rim: none;" in glass_off
    for sel in (".card", ".sidebar", ".player-bar", ".stat-card", ".nav-glass-pill", ".seg-glass-pill", ".mtab-glass-pill"):
        assert sel in glass_off, sel
    # 앰비언트 배경·가사 블러는 그대로 — 배경 레이어를 숨기거나 body 를 단색으로 바꾸지 않는다
    assert ".ambient-bg" not in glass_off and ".ambient-layer" not in glass_off and ".ambient-scrim" not in glass_off
    # 끄면 활발한(lively) → 컴포트(comfort) 로 보이게만 낮춘다 (저장값 lively 유지 → 다시 켜면 복원)
    motion_fn = page.split("function applyMotionPreset(preset, persist) {", 1)[1].split("\n  }", 1)[0]
    assert 'if (persist) { storeValue(MOTION_KEY, mode); }' in motion_fn
    assert 'document.documentElement.getAttribute("data-glass") === "off"' in motion_fn
    assert 'document.documentElement.setAttribute("data-motion", "comfort");' in motion_fn
    assert 'mode = "comfort";' in motion_fn
    apply_glass_fn = page.split("function applyGlassEnabled(enabled, persist) {", 1)[1].split("\n  }", 1)[0]
    assert "applyMotionPreset(savedMotion, false);" in apply_glass_fn
    assert "scheduleAmbientRepaint(0);" in apply_glass_fn


def test_dashboard_13_1_hidden_aware_progress_uptime_polling_and_bounded_cache():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 진행률 틱: 250ms → 1000ms, 숨김·다른 탭·일시정지·탐색 중에는 건너뛴다
        assert "setInterval(renderProgress, 250)" not in page
        assert "var PROGRESS_TICK_MS = 1000;" in page
        assert "progressTimer = setInterval(progressTick, PROGRESS_TICK_MS);" in page
        tick = page.split("function progressTick() {", 1)[1].split("\n  }", 1)[0]
        assert "if (document.hidden) { return; }" in tick
        assert 'if (activeTab !== "music") { return; }' in tick
        assert "if (!progress.playing || !(progress.duration > 0)) { return; }" in tick
        assert "if (state.seeking || state.seekDragging) { return; }" in tick
        assert "renderProgress();" in tick

        # 2) 가동시간 틱: 상태 탭이고 탭이 앞에 있을 때만
        uptime_head = "\n".join(page.split("function renderUptime() {", 1)[1].split("\n", 4)[:4])
        assert 'if (document.hidden || activeTab !== "status") { return; }' in uptime_head
        assert "setInterval(renderUptime, 1000);" in page
        # 탭을 바꾸면 그 탭의 시계를 즉시 한 번 그린다
        assert "var activeTab = \"music\";" in page
        activate = page.split("function activateTab(name) {", 1)[1].split("\n  }", 1)[0]
        assert "activeTab = name;" in activate
        assert 'if (name === "status") { renderUptime(); }' in activate
        assert 'else if (name === "music") { renderProgress(); }' in activate

        # 3) 폴링은 숨김 탭에서 타이머 자체를 멈추고, 돌아오면 다시 시작 + 시계를 즉시 맞춘다
        start = page.split("function startPolling() {", 1)[1].split("function stopPolling()", 1)[0]
        assert "if (document.hidden) { return; }" in start
        assert "if (document.hidden) { stopPolling(); return; }" in start
        assert "pollTimer = setInterval(function () {" in start
        vis = page.split('document.addEventListener("visibilitychange", function () {', 1)[1].split("});", 1)[0]
        assert "refreshStatus(true);" in vis and "startPolling();" in vis
        assert "renderProgress();" in vis and "renderUptime();" in vis
        assert "stopPolling();" in vis

        # 4) 캐시 상한 3개 (Bot UI 13.4: 12 → 3, LRU) — blob: URL·디코드 비트맵 RAM 상한을 작게
        assert "var AMBIENT_CACHE_LIMIT = 3;" in page
        put = page.split("function cachePut(store, order, key, value) {", 1)[1].split("function cacheGet", 1)[0]
        assert "while (order.length > AMBIENT_CACHE_LIMIT) {" in put
        assert "delete store[old];" in put
        assert "tryRevokeAmbientUrl(oldValue);" in put
        assert "var ytHdOrder = [];" in page and "var ambientBlurOrder = [];" in page
        assert "cachePut(ytHdCache, ytHdOrder, videoId, okUrl);" in page
        assert "cachePut(ambientBlurCache, ambientBlurOrder, key, objectUrl);" in page
        assert "cacheGet(ytHdCache, ytHdOrder, videoId)" in page
        assert "cacheGet(ambientBlurCache, ambientBlurOrder, key)" in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_13_1_apple_light_liquid_glass_overhaul():
    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        light_block = page.split('[data-theme="light"] {', 1)[1].split("}", 1)[0]
        # 읽기 쉬운 슬레이트 타이포그래피 + 쿨톤 배경
        assert "--text: #0f172a;" in light_block
        assert "--muted: #475569;" in light_block
        assert "--bg: #eef2f8;" in light_block
        # 프로스트 흰 유리 표면 · 헤어라인 테두리 · 상단 스페큘러 림
        assert "--surface-card: rgba(255,255,255,0.82);" in light_block
        assert "--surface-sidebar: rgba(255,255,255,0.84);" in light_block
        assert "--surface-topbar: rgba(255,255,255,0.82);" in light_block
        assert "--surface-player: rgba(255,255,255,0.84);" in light_block
        assert "--glass-edge: rgba(15,23,42,0.09);" in light_block
        assert "--glass-rim: inset 0 1px 0 rgba(255,255,255,0.95)," in light_block
        # 쿨톤 그라데이션 페이지 바탕
        assert '[data-theme="light"] body { background: linear-gradient(145deg, #e7edf6 0%, #eef2f8 50%, #e4e9f2 100%) fixed; }' in page
        assert '[data-theme="light"] .ambient-bg { background: linear-gradient(145deg, #e7edf6 0%, #eef2f8 50%, #e4e9f2 100%); }' in page
        # 소프트 섀도우
        assert '[data-theme="light"] .card, [data-theme="light"] .stat-card { box-shadow: var(--glass-rim), 0 10px 28px rgba(15,23,42,0.07); }' in page
        assert '[data-theme="light"] .sidebar { box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), inset -1px 0 0 rgba(15,23,42,0.04), 12px 0 30px rgba(15,23,42,0.07); }' in page
        assert '[data-theme="light"] .topbar { box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 8px 22px rgba(15,23,42,0.07); }' in page
        assert '[data-theme="light"] .player-bar { box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 -8px 24px rgba(15,23,42,0.07); }' in page
        # 활성 알약: 흰 위 흰 → 쿨톤 프로스트 캡슐
        light_pill = _css_rule(page, '[data-theme="light"] .nav-glass-pill')
        assert "linear-gradient(135deg, rgba(15,23,42,0.09) 0%, rgba(15,23,42,0.04) 100%);" in light_pill
        assert "inset 0 1px 0 rgba(255,255,255,0.90)" in light_pill
        assert "border: 1px solid rgba(15,23,42,0.11);" in light_pill
        light_mtab = page.split('[data-theme="light"] .mtab-glass-pill {', 1)[1].split("  }", 1)[0]
        assert "linear-gradient(135deg, rgba(15,23,42,0.09) 0%, rgba(15,23,42,0.04) 100%);" in light_mtab
        assert "border: 1px solid rgba(15,23,42,0.11);" in light_mtab
        assert '[data-theme="light"] .nav-btn.active { color: #0f172a; text-shadow: none; }' in page
        # 1차 버튼: 짙은 잉크 유리 알약 + 순백 글씨
        primary = page.split('[data-theme="light"] .btn-white,\n[data-theme="light"] .search-form .btn-white,', 1)[1].split("}", 1)[0]
        for sel in ("[data-theme=\"light\"] .search-btn,", "[data-theme=\"light\"] .btn-add,", "[data-theme=\"light\"] .play-btn {"):
            assert sel in "[data-theme=\"light\"] .search-form .btn-white,\n" + primary, sel
        assert "background-image: var(--lg-primary-bg);" in primary
        assert "color: var(--lg-primary-ink);" in primary
        assert "border: 1px solid var(--lg-primary-border);" in primary
        assert "box-shadow: var(--lg-primary-rim);" in primary
        assert "--lg-primary-bg: linear-gradient(135deg, #27272a 0%, #111827 100%);" in light_block
        assert "--lg-primary-ink: #ffffff;" in light_block
        assert "--lg-primary-rim: inset 0 1px 0 rgba(255,255,255,0.22)," in light_block
        assert '[data-theme="light"] .btn-add.is-added { background-image: none; background-color: var(--ok); color: #ffffff; }' in page
        # 2차 컨트롤: 쿨톤 프로스트 유리 알약
        secondary = page.split('[data-theme="light"] .btn-ghost,\n[data-theme="light"] .btn-text,', 1)[1].split("}", 1)[0]
        for sel in (".side-settings-btn", ".select", ".st-refresh", ".news-back", ".settings-close", ".mh-settings"):
            assert sel in secondary, sel
        # Bot UI 13.2: 세그먼트 옵션 버튼은 라이트 2차 컨트롤 박스를 받지 않고, 슬라이딩 캡슐이 대신한다
        assert ".theme-opt" not in secondary and ".motion-opt" not in secondary
        seg_light = page.split('[data-theme="light"] .seg-glass-pill {', 1)[1].split("}", 1)[0]
        assert "linear-gradient(135deg, #ffffff 0%, rgba(255,255,255,0.86) 48%, #ffffff 100%)" in seg_light
        assert "border-color: rgba(15,23,42,0.12);" in seg_light
        seg_track = page.split('[data-theme="light"] .theme-seg {', 1)[1].split("}", 1)[0]
        assert "background: rgba(15,23,42,0.055);" in seg_track
        assert "background-color: rgba(255,255,255,0.82);" in secondary
        assert "border: 1px solid rgba(15,23,42,0.12);" in secondary
        assert "color: #0f172a;" in secondary
        assert '[data-theme="light"] .btn-ghost:hover:not(:disabled),' in page
        assert 'background-color: #ffffff;' in page
        assert "border-color: rgba(15,23,42,0.20);" in page

        # 라이트 모드에 추가 GPU 블러를 들이지 않는다 (기존 오버레이 2곳뿐)
        assert len(re.findall(r"(?<!-webkit-)backdrop-filter: var\(--glass-blur\);", page)) == 2

    # Discord 로그인 게이트도 같은 Apple Light 그라데이션·프로스트 카드
    gate = web_dashboard.render_login_gate_html("Bot UI 13.4", bot_name="리마인")
    assert "--text: #0f172a;" in gate
    assert "--muted: #475569;" in gate
    assert '[data-theme="light"] body { background: linear-gradient(145deg, #e7edf6 0%, #eef2f8 50%, #e4e9f2 100%) fixed; }' in gate
    assert '[data-theme="light"] .login-card { background: var(--surface-card); border-color: rgba(15,23,42,0.09);' in gate


# ---------------------------------------------------------------------------
# Bot UI 13.2 — iOS 슬라이딩 세그먼트 Liquid Glass 캡슐 · 1.5초 폴링 무DOM 최적화
# ---------------------------------------------------------------------------
def test_dashboard_13_2_sliding_segmented_glass_capsules_without_motion_preview():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 별도 미리보기 트랙·캡션·애니메이션 완전 제거
        for gone in (
            'id="motion-preview"',
            "motion-preview-dot",
            "motion-preview-hint",
            "motionPreviewSlide",
            "motionOptPop",
            "motion-opt.is-preview",
            "playMotionPreview",
            "--preview-travel",
        ):
            assert gone not in page, gone

        # 2) 테마 · 애니메이션 느낌 두 세그먼트 모두 단일 슬라이딩 Liquid Glass 캡슐
        assert page.count('class="seg-glass-pill"') == 3
        assert '<div class="theme-seg" id="theme-seg" role="radiogroup" aria-label="테마">' in page
        assert '<span class="seg-glass-pill" id="theme-glass-pill" aria-hidden="true"></span>' in page
        assert '<div class="theme-seg" id="motion-seg" role="radiogroup" aria-label="애니메이션 느낌">' in page
        assert '<span class="seg-glass-pill" id="motion-glass-pill" aria-hidden="true"></span>' in page
        assert '<p class="motion-hint">차분한(빠르고 담백) · 컴포트(부드러운 글라이드) · 활발한(통통 스프링)</p>' in page
        seg_css = page.split(".seg-glass-pill {", 1)[1].split("}", 1)[0]
        assert "position: absolute; left: 0; top: 4px; bottom: 4px;" in seg_css
        assert "background: var(--lg-bg); border: 1px solid var(--lg-border);" in seg_css
        assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.18s ease;" in seg_css
        assert ".seg-glass-pill.is-ready { opacity: 1; }" in page
        # 옵션 버튼은 경쟁하는 활성/호버 상자 없이 글씨 색·굵기만 바뀐다
        opt_css = page.split(".theme-opt, .motion-opt { position: relative;", 1)[1].split("}", 1)[0]
        assert "background: transparent" in opt_css
        active_css = page.split(".theme-opt.active, .motion-opt.active {", 1)[1].split("}", 1)[0]
        assert "color: var(--lg-ink); font-weight: 800;" in active_css
        assert "background" not in active_css and "box-shadow" not in active_css and "border" not in active_css
        assert ".theme-opt:hover, .motion-opt:hover { color: var(--text); }" in page
        # 호버 Liquid Glass 박스 규칙에서 세그먼트 옵션 제외
        hover_line = [ln for ln in page.splitlines() if ".pb-icon:hover:not(:disabled), .mini-btn:hover:not(:disabled) {" in ln][0]
        assert ".theme-opt" not in hover_line and ".motion-opt" not in hover_line
        # 라이트 · 다크 테마 캡슐 마감
        light_pill = page.split('[data-theme="light"] .seg-glass-pill {', 1)[1].split("}", 1)[0]
        assert "linear-gradient(135deg, #ffffff 0%, rgba(255,255,255,0.86) 48%, #ffffff 100%)" in light_pill
        assert "border-color: rgba(15,23,42,0.12);" in light_pill
        light_track = page.split('[data-theme="light"] .theme-seg {', 1)[1].split("}", 1)[0]
        assert "background: rgba(15,23,42,0.055);" in light_track
        assert ".theme-opt:focus-visible, .motion-opt:focus-visible { outline: 2px solid rgba(255,255,255,0.45);" in page
        # prefers-reduced-motion 에서도 캡슐 전환 해제
        assert ".nav-glass-pill, .seg-glass-pill { transition: none; }" in page

        # 3) JS — 활성 옵션 위치·너비로 translate3d(Xpx, 0, 0) 슬라이드, 프리셋 속도·스프링 사용
        for needle in (
            'var segGroups = Array.prototype.slice.call(document.querySelectorAll(".theme-seg"));',
            "function positionSegGlassPills()",
            "function scheduleSegGlassPills()",
            'pill.style.width = active.offsetWidth + "px";',
            'pill.style.transform = "translate3d(" + active.offsetLeft + "px, 0, 0)";',
            'pill.classList.add("is-ready");',
            'window.addEventListener("resize", scheduleSegGlassPills);',
            "document.fonts.ready.then(scheduleSegGlassPills)",
            "// Bot UI 13.2: 선택한 테마 옵션으로 Liquid Glass 캡슐을 미끄러뜨린다",
            "// Bot UI 13.2: 선택한 프리셋의 속도·스프링(--motion-dur · --ease-spring)으로 세그먼트 캡슐 자체가 미끄러진다",
            "// Bot UI 13.2: 설정을 열 때 세그먼트 캡슐 위치를 한 번 맞춘다",
        ):
            assert needle in page, needle
        # applyTheme · applyMotionPreset · openSettings 모두 캡슐을 다시 배치한다
        theme_fn = page.split("function applyTheme(pref, persist) {", 1)[1].split("\n  }", 1)[0]
        assert "scheduleSegGlassPills();" in theme_fn
        motion_fn = page.split("function applyMotionPreset(preset, persist) {", 1)[1].split("\n  }", 1)[0]
        assert "scheduleSegGlassPills();" in motion_fn
        open_fn = page.split("function openSettings() {", 1)[1].split("\n  }", 1)[0]
        assert "scheduleSegGlassPills();" in open_fn
        # 프리셋 클릭 핸들러가 더 이상 옛 미리보기를 부르지 않는다
        click_block = page.rsplit("motionButtons.forEach(function (btn) {", 1)[1].split("});", 1)[0]
        assert 'applyMotionPreset(btn.getAttribute("data-motion-option"), true);' in click_block
        assert "playMotionPreview" not in click_block

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_13_2_idle_poll_zero_churn_guards():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 아바타는 data-src 가 바뀔 때만 갱신 · onload/onerror 재부착 방지
        assert 'if (avatarImg.getAttribute("data-src") !== data.bot.avatar_url) {' in page
        assert 'avatarImg.setAttribute("data-src", data.bot.avatar_url);' in page
        # 2) 제목·봇 이름·setText 멱등 비교
        assert 'if (nameEl && nameEl.textContent !== botName) { nameEl.textContent = botName; }' in page
        assert 'var nextTitle = botName + " 대시보드";' in page
        assert 'if (document.title !== nextTitle) { document.title = nextTitle; }' in page
        set_text = page.split("function setText(id, value) {", 1)[1].split("\n  }", 1)[0]
        assert "var next = fmtText(value);" in set_text
        assert "if (el.textContent !== next) { el.textContent = next; }" in set_text
        # 3) 렌더 함수별 경량 핑거프린트 가드
        for needle in (
            'var accountRenderKey = "";',
            "if (accountKey === accountRenderKey) { return; }",
            'var publicStatusRenderKey = "";',
            "if (publicKey === publicStatusRenderKey) { return; }",
            "String(Math.floor(uptime / 3600)), historyKey",
            'var guildSelectRenderKey = "";',
            'var renderKey = listKey + "|sel:" + String(want);',
            "if (renderKey === guildSelectRenderKey) { return; }",
            'var voiceSelectRenderKey = "";',
            'var renderKey = listKey + "|w:" + wanted + "|v:" + voiceSelect.value;',
            "if (renderKey === voiceSelectRenderKey) { return; }",
            'var playerRenderKey = "";',
            "if (playerKey === playerRenderKey) {",
            # Bot UI 17.4: 같은 곡이면 DOM 을 다시 그리지 않고 프레임 기준 위치로 진행률만 다시 맞춘다
            "applyProgress(player);",
            "// Bot UI 17.4: 같은 곡이어도 매 상태 스냅샷의 프레임 기준 위치로 항상 다시 기준을 잡는다",
            "return;\n    }\n    playerRenderKey = playerKey;",
        ):
            assert needle in page, needle
        if auth:
            # 관리자 카드 렌더 가드는 관리자 화면 스크립트(인증 시에만 포함)에 들어간다
            assert 'var adminPartsRenderKey = "";' in page
            assert "if (adminPartsKey === adminPartsRenderKey) { return; }" in page
        # 플레이어 키에 트랙·재생 상태·대기열·반복·셔플·볼륨이 모두 들어간다 (position_seconds 제외)
        player_fn = page.split("function renderPlayer(player) {", 1)[1].split("\n  }", 1)[0]
        key_block = player_fn.split("if (playerKey === playerRenderKey) {", 1)[0]
        for field in (
            "player.connected", "player.is_playing", "player.is_paused", "player.loading",
            "player.repeat", "player.repeat_label", "player.shuffle", "player.queue_count",
            "player.volume", "cur.title", "cur.uploader", "cur.thumbnail", "queueKey",
        ):
            assert field in key_block, field
        assert "position_seconds" not in key_block
        # 4) 검색 드롭다운이 닫혀 있으면 + 추가 버튼 동기화를 건너뛴다
        sync_fn = page.split("function syncSearchAddButtons() {", 1)[1].split("\n  }", 1)[0]
        assert "if (searchCard && searchCard.hidden) { return; }" in sync_fn
        assert 'if (!btn.classList.contains("is-blocked")) {' in sync_fn
        assert 'else if (btn.classList.contains("is-blocked")) {' in sync_fn
        open_fn = page.split("function openSearchDropdown() {", 1)[1].split("\n  }", 1)[0]
        assert "syncSearchAddButtons();" in open_fn
        # 5) 소식 상세의 뒤로가기 캡슐은 글자가 곡선에 붙지 않도록 여유 패딩
        news_back = page.split(".news-back {", 1)[1].split("}", 1)[0]
        assert "padding: 8px 18px;" in news_back and "white-space: nowrap;" in news_back

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 13.4 — 관리 통계 4칸 컴팩트 그리드 · 스크롤 CPU·RAM 절감 최적화
# ---------------------------------------------------------------------------
def test_dashboard_13_3_compact_admin_stat_grid_2x2_mobile_and_4col_desktop():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 데스크톱(>1024px): 4열 한 줄 컴팩트 그리드
        grid = _css_rule(page, ".stat-grid")
        assert "display: grid;" in grid
        assert "grid-template-columns: repeat(4, minmax(0, 1fr));" in grid
        assert "gap: 10px;" in grid
        card = _css_rule(page, ".stat-card")
        assert "padding: 10px 12px;" in card
        assert "min-width: 0;" in card
        # Liquid Glass 마감은 다크·라이트 모두 유지
        assert "background: var(--surface-card);" in card
        assert "border: 1px solid var(--glass-edge);" in card
        assert '[data-theme="light"] .stat-card { box-shadow: var(--glass-rim), 0 10px 28px rgba(15,23,42,0.07); }' in page

        h3 = page.split(".stat-card h3 {", 1)[1].split("}", 1)[0]
        assert "font-size: 0.72rem;" in h3
        big = page.split(".stat-card .big {", 1)[1].split("}", 1)[0]
        assert "font-size: clamp(16px, 2.2vw, 22px);" in big
        assert "overflow-wrap: anywhere;" in big
        bar = page.split(".stat-card .bar {", 1)[1].split("}", 1)[0]
        assert "height: 4px;" in bar
        sub = page.split(".stat-card .sub {", 1)[1].split("}", 1)[0]
        assert "font-size: 11px;" in sub and "line-height: 1.3;" in sub

        # 태블릿·폴더블(641~1024px): 4열 한 줄
        tablet = page.split("@media (max-width: 1024px) {", 1)[1].split(
            "@media (max-width: 640px) {", 1
        )[0]
        tablet_grid = tablet.split(".stat-grid {", 1)[1].split("}", 1)[0]
        assert "grid-template-columns: repeat(4, minmax(0, 1fr));" in tablet_grid
        assert "gap: 10px;" in tablet_grid

        # 모바일(≤640px): 2×2 컴팩트 그리드
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split(
            "/* ── Bot UI 12.0: 소식 탭", 1
        )[0]
        mobile_grid = mobile.split(".stat-grid {", 1)[1].split("}", 1)[0]
        assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in mobile_grid
        assert "gap: 9px;" in mobile_grid
        mobile_card = mobile.split(".stat-card {", 1)[1].split("}", 1)[0]
        assert "padding: 12px 13px;" in mobile_card
        mobile_big = mobile.split(".stat-card .big {", 1)[1].split("}", 1)[0]
        assert "font-size: clamp(16px, 2.2vw, 22px);" in mobile_big
        mobile_bar = mobile.split(".stat-card .bar {", 1)[1].split("}", 1)[0]
        assert "height: 4px;" in mobile_bar

        if auth:
            # 이전 꺼짐 문구는 좁은 칸에서도 넘치지 않고 줄바꿈
            shut = page.split("#shutdown-card .big {", 1)[1].split("}", 1)[0]
            assert "clamp(14px, 1.8vw, 18px);" in shut
            assert "line-height: 1.3;" in shut
            assert "overflow-wrap: anywhere;" in shut
            assert "word-break: break-word;" in shut
            # 4칸이 하나의 stat-grid 안에 모두 들어 있다
            stats = page.split('<section class="stat-grid" aria-label="폰 상태">', 1)[1].split(
                "</section>", 1
            )[0]
            assert stats.count('class="stat-card"') == 4
            for card_id in ("battery-card", "ram-card", "disk-card", "shutdown-card"):
                assert f'id="{card_id}"' in stats, card_id

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_13_3_scroll_ram_optimizations_containment_lite_font_and_idle_pulses():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 스크롤 리스너: 모바일(≤640px)에서만 rAF 예약 — 데스크톱·폴더블은 즉시 반환
        handle = page.split("function handleWindowScroll() {", 1)[1].split("\n  }", 1)[0]
        assert "if (window.innerWidth > 640) { return; }" in handle
        assert "window.requestAnimationFrame(applyScrollFrame);" in handle
        frame = page.split("function applyScrollFrame() {", 1)[1].split("\n  }", 1)[0]
        assert "scrollTickPending = false;" in frame
        assert "if (window.innerWidth > 640) { return; }" in frame
        assert frame.index("if (window.innerWidth > 640) { return; }") < frame.index(
            "var y = window.scrollY"
        )
        assert "window.matchMedia" not in handle
        assert 'window.addEventListener("scroll", handleWindowScroll, { passive: true });' in page

        # 2) 리페인트 격리 — 사이드바·플레이어 바·나우 시트 (드롭다운이 있는 .topbar 는 제외)
        for sel in (".sidebar", ".player-bar"):
            rule = _css_rule(page, sel)
            assert "contain: layout paint;" in rule, sel
        sheet = page.split("  .now-sheet {", 1)[1].split("}", 1)[0]
        assert "contain: layout paint;" in sheet
        topbar = page.split(".topbar {", 1)[1].split("}", 1)[0]
        assert "contain:" not in topbar

        # 3) 글꼴은 그대로 — Malgun Gothic 강제 교체(glyph 재래스터 스파이크) 없음 · 저사양 lite CSS 흔적 없음
        assert "Malgun Gothic" not in page
        assert "data-perf" not in page
        assert "border: 1px solid var(--glass-edge);" in _css_rule(page, ".stat-card")

        # 4) 무한 펄스는 검색 중/로딩 중일 때만 — hidden·비로딩 상태에서는 animation: none
        search_before = page.split(".search-live-status::before {", 1)[1].split("}", 1)[0]
        assert "animation: none;" in search_before
        assert ".search-live-status:not([hidden])::before { animation: searchPulse 0.75s ease-in-out infinite alternate; }" in page
        assert ".search-live-status[hidden]::before { animation: none; }" in page
        assert ".now-pill.loading::before { background: #fbbf24; animation: none; }" in page
        assert ".now-pill.loading:not([hidden])::before { animation: pillPulse 1.1s ease-in-out infinite; }" in page
        assert ".now-pill:not(.loading)::before, .now-pill[hidden]::before { animation: none; }" in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 13.4 — 블러 강도 적응형 프리블러 캔버스 (0% HD · 960×540 · 640×360 · 240×135)
#               + Blob object URL RAM 수정 + 모바일 소식 컴팩트 행
# ---------------------------------------------------------------------------
def test_dashboard_13_4_adaptive_ambient_canvas_tiers_and_blob_url_ram_fix():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 적응형 티어 정의 — 1280×720 / 960×540 / 640×360 · quality 0.92 (Bot UI 16.8: 고해상도 실키 보케)
        assert 'var AMBIENT_TIER_CRISP = { key: "hd", w: 1280, h: 720, blurScale: 0.55 * (1280 / 960), quality: 0.92 };' in page
        assert 'var AMBIENT_TIER_MID = { key: "md", w: 960, h: 540, blurScale: 0.55, quality: 0.92 };' in page
        assert 'var AMBIENT_TIER_BOKEH = { key: "sm", w: 640, h: 360, blurScale: 0.55 * (640 / 960), quality: 0.92 };' in page
        assert "var AMBIENT_CANVAS_W" not in page and "var AMBIENT_CANVAS_H" not in page
        assert "var AMBIENT_BLUR_SCALE = 0.14;" not in page

        # 2) 블러 강도 → 티어: 0% null(HD 원본 직행), 1~9% 1280×720, 10~24% 960×540, 25%+ 640×360 (Bot UI 16.8: 고해상도 실키 보케)
        tier_fn = page.split("function ambientTierFor(pct) {", 1)[1].split("\n  }", 1)[0]
        assert "if (pct <= 0) { return null; }" in tier_fn
        assert "if (pct < 10) { return AMBIENT_TIER_CRISP; }" in tier_fn
        assert "if (pct < 25) { return AMBIENT_TIER_MID; }" in tier_fn
        assert "return AMBIENT_TIER_BOKEH;" in tier_fn
        assert "return Math.max(0, Math.min(AMBIENT_MAX_BLUR_PX, pct * tier.blurScale));" in page
        assert 'ctx.filter = "blur(" + radius.toFixed(2) + "px)" + sat;' in page

        # 3) 0%: 캔버스를 건너뛰고 HD 원본(maxresdefault → sddefault → 원본)을 그대로 깐다
        paint = page.split("function paintAmbient(resolvedUrl, cacheable) {", 1)[1].split("function scheduleAmbientRepaint", 1)[0]
        zero_branch = paint.split("if (!tier) {", 1)[1].split("return;", 1)[0]
        assert "dropPendingAmbientPreview();" in zero_branch
        assert "applyAmbientLayer(resolvedUrl, false);" in zero_branch
        assert "renderAmbientBitmap" not in zero_branch

        # 4) RAM: canvas.toDataURL 대신 toBlob + URL.createObjectURL, toBlob 미지원 시에만 toDataURL 폴백
        render_fn = page.split("function renderAmbientBitmap(url, tier, blurPx, cb) {", 1)[1].split("function applyAmbientLayer", 1)[0]
        encode_fn = page.split("function encodeAmbientBitmap(canvas, tier, cb) {", 1)[1].split("function renderAmbientBitmap", 1)[0]
        assert "drawAmbientBlurred(canvas, ctx, img, cw, ch, blurPx);" in render_fn
        assert "encodeAmbientBitmap(canvas, tier, function (result) {" in render_fn
        assert "canvas.toBlob(function (blob) {" in encode_fn
        assert '"image/jpeg"' in encode_fn and '"image/webp"' in encode_fn and "tier.quality" in encode_fn
        assert "URL.createObjectURL(blob)" in encode_fn
        assert 'if (typeof canvas.toBlob !== "function") { dataUrlFallback(); return; }' in encode_fn
        assert 'var dataUrl = canvas.toDataURL("image/jpeg", tier.quality);' in encode_fn
        assert "canvas.width = 0; canvas.height = 0;" in render_fn
        assert "releaseCanvas();" in render_fn

        # 5) revokeObjectURL 회수 — 레이어 페이드아웃 · 캐시 밀려남 · 미리보기 교체 · lite · beforeunload
        assert "function safeRevokeObjectURL(url)" in page
        assert "URL.revokeObjectURL(url)" in page
        release = page.split("ambientReleaseTimer = setTimeout(function () {", 1)[1].split("}, AMBIENT_FADE_MS);", 1)[0]
        assert "tryRevokeAmbientUrl(prevUrl);" in release
        put = page.split("function cachePut(store, order, key, value) {", 1)[1].split("function cacheGet", 1)[0]
        assert "delete store[old];" in put and "tryRevokeAmbientUrl(oldValue);" in put
        assert "function revokeAllAmbientBlobs()" in page
        assert 'window.addEventListener("beforeunload", function () {' in page
        unload = page.split('window.addEventListener("beforeunload", function () {', 1)[1].split("});", 1)[0]
        assert "revokeAllAmbientBlobs();" in unload
        assert "tryRevokeAmbientUrl(ambientPendingPreview.url);" in page
        assert "safeRevokeObjectURL(ambientLayerUrls.a);" in page

        # 6) 캐시 상한 3 · (url, 티어, blurPx) 키 · 드래그 미리보기는 정식 캐시에 남기지 않음
        assert "var AMBIENT_CACHE_LIMIT = 3;" in page
        key_fn = page.split("function ambientCacheKey(url, tier, blurPx) {", 1)[1].split("\n  }", 1)[0]
        assert '(tier ? tier.key : "off")' in key_fn
        assert "var AMBIENT_SETTLE_MS = 420;" in page
        assert "scheduleAmbientRepaint(120, false);" in page
        settle_fn = page.split("function settleAmbientPreview() {", 1)[1].split("\n  }", 1)[0]
        assert "cachePut(ambientBlurCache, ambientBlurOrder, pending.key, pending.url);" in settle_fn
        assert "function setPendingAmbientPreview(key, url)" in page
        paint_cb = paint.split("renderAmbientBitmap(resolvedUrl, tier, blurPx, function (objectUrl) {", 1)[1].split("});\n  }", 1)[0]
        assert "setPendingAmbientPreview(key, objectUrl);" in paint_cb
        assert "if (allowCache) {" in paint_cb

        # 7) CORS 폴백 · Bot UI 17.0: 저사양 lite 경로는 제거됐다
        assert 'cachePut(ambientBlurCache, ambientBlurOrder, key, "css");' in page
        assert "applyAmbientLayer(resolvedUrl, true);   // CSS 폴백 (CSS 블러 없음 — 원본+스크림 베일 · GPU 0%)" in page
        assert "isAmbientLite" not in page and "applyAmbientLiteBackdrop" not in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_13_4_mobile_news_rows_compact_inline_dot():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 모바일(@media max-width: 640px) 소식 행: 컴팩트 패딩·간격 + 날짜 왼쪽 정렬 + 왼쪽 점 거터 제거
        marker = "/* Bot UI 13.4: 모바일 소식 행 — 왼쪽 점 거터 없이 배지 옆 6px 인라인 점 + 컴팩트 여백으로 전체 폭을 쓴다 */"
        assert marker in page
        mobile = page.split(marker, 1)[1].split("\n}", 1)[0]
        assert "@media (max-width: 640px) {" in mobile
        assert ".news-row { padding: 10px 12px; gap: 6px; }" in mobile
        assert ".news-row-top { gap: 6px; }" in mobile
        assert ".news-row-date { padding-left: 0; }" in mobile
        assert ".news-row .row-dot { width: 6px; height: 6px; flex: 0 0 6px; margin-left: 0; }" in mobile
        # 기본 규칙 뒤에 오는 모바일 미디어쿼리라 기본 .news-row 패딩을 정상적으로 덮어쓴다
        assert page.index(marker) > page.index(".news-row { appearance: none;")
        # 기본 규칙: 소식 행의 안 읽은 점은 6px 인라인 점
        assert ".news-row .row-dot { width: 6px; height: 6px; flex: 0 0 6px; margin-left: 0; }" in page
        # 배지를 먼저 넣고 그 바로 옆에 점을 붙인다 (왼쪽 거터 제거 → 모든 행이 왼쪽 기준선에 맞음)
        render_fn = page.split("function renderNewsList() {", 1)[1].split("function openNewsDetail(entry) {", 1)[0]
        tag_pos = render_fn.index("top.appendChild(tag);")
        dot_pos = render_fn.index("top.appendChild(dot);")
        title_pos = render_fn.index("top.appendChild(title);")
        assert tag_pos < dot_pos < title_pos
        assert "// Bot UI 13.4: 안 읽은 점은 왼쪽 거터 대신 배지 바로 옆의 6px 인라인 점으로" in render_fn

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 13.4 — 관리자 전용 새 업데이트 빨간 점 · 5분 캐시 업데이트 확인
#               + 서버 배터리 15% 이하 경고 알약 + 모바일 여백 개선
# ---------------------------------------------------------------------------
def test_dashboard_13_4_admin_update_dot_and_update_hint_frontend():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 관리자 전용 새 업데이트 빨간 점 — 사이드바(관리 페이지)와 모바일 하단 탭(관리), 기본 hidden
        assert re.search(
            r'<span class="nav-label">관리 페이지<span class="red-dot nav-dot" id="admin-update-dot"[^>]*hidden',
            page,
        )
        assert re.search(
            r'<span class="mtab-label">관리<span class="red-dot mtab-dot" id="mtab-admin-update-dot"[^>]*hidden',
            page,
        )
        assert "function applyAdminUpdateDot(data)" in page
        dot_fn = page.split("function applyAdminUpdateDot(data) {", 1)[1].split("\n  }", 1)[0]
        assert "data.authenticated === true && data.update_available === true" in dot_fn
        assert '["admin-update-dot", "mtab-admin-update-dot"]' in dot_fn
        assert "applyAdminUpdateDot(data);" in page.split("function applyStatus(data) {", 1)[1].split("\n  }", 1)[0]

        # 2) 배터리 15% 이하 경고 알약 — 플레이어 바 음량 조절 바로 위 + 모바일 시트, 기본 hidden
        assert 'id="battery-warning" role="status" aria-live="polite" hidden>🪫 서버 배터리 잔량이 15% 이하입니다<' in page
        assert 'id="sheet-battery-warning" role="status" aria-live="polite" hidden>🪫 서버 배터리 잔량이 15% 이하입니다<' in page
        assert ".pb-right { display: flex; flex-direction: column; align-items: flex-end; justify-content: center; gap: 3px; min-width: 0; }" in page
        assert ".pb-right-row { display: flex; align-items: center; justify-content: flex-end; gap: 6px; min-width: 0; }" in page
        assert page.index('id="battery-warning"') < page.index('id="volume-slider"')
        assert page.index('id="sheet-battery-warning"') < page.index('id="sheet-volume-slider"')
        warn_css = page.split(".battery-warning {", 1)[1].split("}", 1)[0]
        assert "border-radius: 999px;" in warn_css
        assert "rgba(255,59,48,0.16)" in warn_css
        assert ".battery-warning[hidden] { display: none; }" in page
        assert ".battery-warning.is-leaving { opacity: 0; transform: translateY(4px); }" in page
        assert "@keyframes batteryWarnIn" in page
        assert 'transition: opacity var(--motion-dur, 300ms) var(--ease-spring), transform var(--motion-dur, 300ms) var(--ease-spring);' in warn_css
        assert '[data-theme="light"] .battery-warning { color: #b42318;' in page
        assert "function applyBatteryWarning(data)" in page
        warn_fn = page.split("function applyBatteryWarning(data) {", 1)[1].split("\n  }\n", 1)[0]
        assert 'data.low_battery_warning === true' in warn_fn
        assert 'data.authenticated === true && data.low_battery_pct' in warn_fn
        assert '🪫 서버 배터리 잔량이 15% 이하입니다' in warn_fn
        assert "applyBatteryWarning(data);" in page.split("function applyStatus(data) {", 1)[1].split("\n  }", 1)[0]

        # 3) 모바일(≤640px) 여백 개선 — 28px 빼기 아이콘 · 84px 아트 · 24px 배지 · 14px 16px 카드 · 200px 하단 여백 (Bot UI 16.6)
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split("/* ── Bot UI 12.0: 소식 탭", 1)[0]
        btn_x = mobile.split(".track-row .btn-x {", 1)[1].split("}", 1)[0]
        assert "width: 28px; height: 28px; flex: 0 0 28px; padding: 0; font-size: 13px;" in btn_x
        assert "background-image: none;" in btn_x and "background-color: var(--surface-tint);" in btn_x
        assert ".btn-x { width: 28px; height: 28px; flex-basis: 28px; }" in mobile
        assert ".now-card { flex-direction: row; align-items: center; gap: 14px; padding: 14px 16px; }" in mobile
        assert "width: 84px; height: 84px; flex: 0 0 84px;" in mobile
        assert "border-radius: 14px; font-size: 26px;" in mobile
        assert ".speaker-badge { right: 3px; bottom: 3px; width: 24px; height: 24px; }" in mobile
        assert ".speaker-badge svg { width: 11px; height: 11px; }" in mobile
        assert ".card-head-right .btn-text { padding: 5px 11px; font-size: 12px; line-height: 1.3; min-height: 0; }" in mobile
        assert ".main-col { margin-left: 0; padding-bottom: calc(200px + env(safe-area-inset-bottom, 0px)); }" in mobile

        if auth:
            # 관리자 화면에만 업데이트 버튼 옆 '새 업데이트 있음' 알약 + 스크립트
            assert 'id="update-hint" hidden>새 업데이트 있음<' in page
            assert ".update-hint {" in page and ".update-hint[hidden] { display: none; }" in page
            assert '.update-hint::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: #ff3b30; flex: 0 0 6px; }' in page
            admin_fn = page.split("function applyAdminParts(data) {", 1)[1].split("\n  }\n", 1)[0]
            assert 'data.update_available ? "1" : "0"' in admin_fn
            assert 'data.latest_commit_short || ""' in admin_fn
            assert 'var hintText = "새 업데이트 있음"' in admin_fn
            assert "updateHint.hidden = !hasUpdate;" in admin_fn
        else:
            assert 'id="update-hint"' not in page
            assert "function applyAdminParts" not in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_13_4_low_battery_warning_payload_public_bool_admin_pct(tmp_path, monkeypatch):
    bot_mod = bot_module

    # 단위: 15% 이하 · 충전 아님일 때만 경고
    low_15 = web_dashboard.evaluate_low_battery_warning(bot_mod, {"capacity": 15, "status": "discharging"})
    assert low_15 == {"low_battery_warning": True, "low_battery_pct": 15}
    assert web_dashboard.evaluate_low_battery_warning(bot_mod, {"capacity": 16, "status": "discharging"})["low_battery_warning"] is False
    assert web_dashboard.evaluate_low_battery_warning(bot_mod, {"capacity": 12, "status": "charging"})["low_battery_warning"] is False
    assert web_dashboard.evaluate_low_battery_warning(bot_mod, {"capacity": 12, "plugged": "PLUGGED_USB"})["low_battery_warning"] is False
    assert web_dashboard.evaluate_low_battery_warning(bot_mod, None)["low_battery_warning"] is False
    assert web_dashboard.evaluate_low_battery_warning(bot_mod, {})["low_battery_warning"] is False

    # 공개 응답에는 불리언만, 관리자 응답에는 low_battery_pct 도 붙는다
    monkeypatch.setattr(bot_mod, "read_meminfo", lambda *a, **k: (8 * bot_mod.GIB, 3 * bot_mod.GIB))
    monkeypatch.setattr(bot_mod, "read_disk_usage", lambda *a, **k: (100, 60, 40))
    monkeypatch.setattr(bot_mod, "read_battery_status", lambda *a, **k: {"capacity": 11, "status": "discharging", "temp_c": 35.0})
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)

    public = web_dashboard.build_status_payload(bot, authenticated=False)
    assert public["low_battery_warning"] is True
    assert "low_battery_pct" not in public
    assert "battery" not in public

    admin = web_dashboard.build_status_payload(bot, authenticated=True)
    assert admin["low_battery_warning"] is True
    assert admin["low_battery_pct"] == 11
    assert admin["battery"]["available"] is True

    # 충전 중이면 공개·관리자 모두 경고 없음
    monkeypatch.setattr(bot_mod, "read_battery_status", lambda *a, **k: {"capacity": 11, "status": "charging"})
    public_charging = web_dashboard.build_status_payload(bot, authenticated=False)
    assert public_charging["low_battery_warning"] is False
    admin_charging = web_dashboard.build_status_payload(bot, authenticated=True)
    assert admin_charging["low_battery_warning"] is False
    assert admin_charging["low_battery_pct"] is None


def test_update_check_available_compares_local_head_with_origin_main(monkeypatch):
    calls = []
    responses = []

    async def fake_git(repo_dir, args, timeout):
        calls.append(tuple(args))
        assert repo_dir == "/repo"
        assert timeout == web_dashboard.UPDATE_CHECK_TIMEOUT_SECONDS
        return responses.pop(0) if responses else ""

    monkeypatch.setattr(web_dashboard, "_run_git_quick", fake_git)
    # 1) origin/main 이 더 새로운 커밋 → update_available True + latest_commit_short(+remote_commit · remote_version)
    #    git show <sha>:VERSION 이 새 커밋의 VERSION(15.4)을 돌려주면 remote_version 도 채운다 (Bot UI 15.4)
    responses[:] = ["a" * 40, "b" * 40 + "\trefs/heads/main", "15.4"]
    first = asyncio.run(web_dashboard.check_update_available("/repo"))
    assert first == {
        "update_available": True,
        "latest_commit_short": "bbbbbbb",
        "local_commit_short": "aaaaaaa",
        "remote_commit": "b" * 40,
        "remote_version": "15.4",
    }
    assert ("show", "b" * 40 + ":VERSION") in calls
    # 1-b) VERSION 을 못 읽으면(빈 문자열 · origin 이 GitHub 가 아님) remote_version 은 빈 문자열 — 배지는 해시로 폴백
    calls.clear()
    responses[:] = ["a" * 40, "b" * 40 + "\trefs/heads/main", "", "https://example.com/owner/repo.git"]
    fallback = asyncio.run(web_dashboard.check_update_available("/repo"))
    assert fallback["update_available"] is True
    assert fallback["remote_version"] == ""
    assert fallback["latest_commit_short"] == "bbbbbbb"
    assert ("remote", "get-url", "origin") in calls
    # 2) ls-remote 실패 → origin/main 로컬 추적 브랜치 폴백 (같은 커밋이면 False)
    calls.clear()
    responses[:] = ["a" * 40, "", "a" * 40]
    second = asyncio.run(web_dashboard.check_update_available("/repo"))
    assert second["update_available"] is False
    assert second["remote_version"] == "" and second["remote_commit"] == ""
    assert ("rev-parse", "origin/main") in calls
    # 3) git 실패 → 조용히 False
    responses[:] = [""]
    third = asyncio.run(web_dashboard.check_update_available("/repo"))
    assert third["update_available"] is False
    assert third["latest_commit_short"] == ""
    assert third["remote_version"] == ""


def test_remote_version_reader_git_show_then_github_raw_fallback(monkeypatch):
    # 1) 버전 문자열 정리 · GitHub 원격 주소 파싱
    assert web_dashboard._normalize_remote_version("15.4\n") == "15.4"
    assert web_dashboard._normalize_remote_version("v15.4") == "15.4"
    assert web_dashboard._normalize_remote_version("not-a-version") == ""
    assert web_dashboard._normalize_remote_version("") == ""
    assert web_dashboard._github_repo_slug("https://github.com/seoungbeenyu13/discord-music-bot-termux.git") == "seoungbeenyu13/discord-music-bot-termux"
    assert web_dashboard._github_repo_slug("git@github.com:owner/repo.git") == "owner/repo"
    assert web_dashboard._github_repo_slug("https://example.com/x/y.git") == ""

    git_calls = []
    git_replies = []

    async def fake_git(repo_dir, args, timeout):
        git_calls.append(tuple(args))
        return git_replies.pop(0) if git_replies else ""

    raw_calls = []

    async def fake_raw(slug, sha, timeout):
        raw_calls.append((slug, sha))
        return "16.0\n"

    monkeypatch.setattr(web_dashboard, "_run_git_quick", fake_git)
    monkeypatch.setattr(web_dashboard, "_fetch_github_raw_version", fake_raw)
    sha = "c" * 40

    # 2) git show <sha>:VERSION 이 읽히면 raw 는 부르지 않는다
    git_replies[:] = ["15.4"]
    assert asyncio.run(web_dashboard._read_remote_version("/repo", sha, 4.0)) == "15.4"
    assert raw_calls == []
    assert git_calls[0] == ("show", sha + ":VERSION")

    # 3) 로컬에 그 커밋 객체가 없으면 GitHub raw URL(정확한 SHA 고정)로 폴백
    git_replies[:] = ["", "https://github.com/seoungbeenyu13/discord-music-bot-termux.git"]
    assert asyncio.run(web_dashboard._read_remote_version("/repo", sha, 4.0)) == "16.0"
    assert raw_calls == [("seoungbeenyu13/discord-music-bot-termux", sha)]

    # 4) raw 도 실패하면 빈 문자열 (화면은 짧은 해시로 폴백)
    async def dead_raw(slug, sha, timeout):
        return ""

    monkeypatch.setattr(web_dashboard, "_fetch_github_raw_version", dead_raw)
    git_replies[:] = ["", "https://github.com/owner/repo.git"]
    assert asyncio.run(web_dashboard._read_remote_version("/repo", sha, 4.0)) == ""
    assert asyncio.run(web_dashboard._read_remote_version("/repo", "", 4.0)) == ""


def test_dashboard_13_4_update_check_is_background_cached_and_admin_only(tmp_path, monkeypatch):
    monkeypatch.setattr(web_dashboard, "LOGIN_FAILURE_DELAY_SECONDS", 0)
    calls = []

    async def fake_check(repo_dir=None, *, timeout=None):
        calls.append(repo_dir)
        return {
            "update_available": True,
            "latest_commit_short": "abc1234",
            "local_commit_short": "def5678",
            "remote_commit": "abc1234" + "0" * 33,
            "remote_version": "15.4",
        }

    monkeypatch.setattr(web_dashboard, "check_update_available", fake_check)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 1) 비인증 상태에는 update_available·latest_commit_short·remote_version 자체가 없다 (절대 노출 안 함)
        pub = await (await client.get("/api/status")).json()
        assert pub["authenticated"] is False
        assert "update_available" not in pub and "latest_commit_short" not in pub
        assert "remote_version" not in pub and "remote_commit" not in pub
        assert calls == []   # 공개 요청은 업데이트 확인을 예약하지 않는다

        # 2) 관리자 로그인 후 첫 상태 응답은 캐시값(False)으로 즉시 — 확인은 백그라운드에서 돌아간다
        assert (await do_login(client)).status == 303
        first = await (await client.get("/api/status")).json()
        assert first["authenticated"] is True
        assert first["update_available"] is False
        assert first["latest_commit_short"] == ""
        assert first["remote_version"] == ""
        await asyncio.sleep(0.05)
        assert len(calls) == 1

        # 3) 백그라운드 확인이 끝나면 다음 상태 응답에 반영된다 (Bot UI 15.4: remote_version · remote_commit 도 함께)
        second = await (await client.get("/api/status")).json()
        assert second["update_available"] is True
        assert second["latest_commit_short"] == "abc1234"
        assert second["remote_version"] == "15.4"
        assert second["remote_commit"] == "abc1234" + "0" * 33

        # 4) 5분(300초) 캐시 — 여러 번 폴링해도 다시 확인하지 않는다
        for _ in range(3):
            await client.get("/api/status")
        await asyncio.sleep(0.02)
        assert len(calls) == 1
        assert server.get_update_info()["update_available"] is True
        assert server.get_update_info()["remote_version"] == "15.4"
        assert web_dashboard.UPDATE_CHECK_INTERVAL_SECONDS == 300
        assert web_dashboard.UPDATE_CHECK_TIMEOUT_SECONDS == 4.0

        # 5) 300초가 지나야 다음 확인을 예약한다
        assert server.schedule_update_check(now=time.time() + 10) is False
        assert server.schedule_update_check(now=time.time() + web_dashboard.UPDATE_CHECK_INTERVAL_SECONDS + 5) is True
        await asyncio.sleep(0.05)
        assert len(calls) == 2

        # 6) 로그아웃 뒤 공개 응답에는 다시 update_available 이 없다
        await client.post("/logout", allow_redirects=False)
        after = await (await client.get("/api/status")).json()
        assert after["authenticated"] is False
        assert "update_available" not in after and "latest_commit_short" not in after
        assert "remote_version" not in after and "remote_commit" not in after

    run_with_client(server, scenario)


def test_dashboard_13_4_light_mode_cohesion_and_idle_power_save():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 1) 라이트 모드 72시간 막대 — 애플 그린 · 부드러운 슬레이트
        assert '[data-theme="light"] .st-bar.st-online, [data-theme="light"] .st-swatch.online { background: #10b981; }' in page
        assert '[data-theme="light"] .st-bar.st-online:hover, [data-theme="light"] .st-bar.st-online.is-active { background: #059669; }' in page
        assert '[data-theme="light"] .st-bar.st-partial, [data-theme="light"] .st-swatch.partial { background: #cbd5e1; }' in page
        assert '[data-theme="light"] .st-bar.st-unknown { background: #e2e8f0; }' in page
        # 2) 라이트 모드 소식·관리 페이지 헤더 프로스트 바 + '모두 읽음' 흰 알약
        assert '[data-theme="light"] .news-head,' in page
        assert '[data-theme="light"] .panel-head[data-admin-authenticated] { background: rgba(255,255,255,0.82);' in page
        assert '[data-theme="light"] .news-head .news-count { padding: 4px 11px; border-radius: 999px; background: rgba(255,255,255,0.90);' in page
        # 3) 라이트 앰비언트 기본 0.20 + 라이트 베일
        assert '[data-theme="light"] .ambient-layer.active { opacity: var(--ambient-opacity, 0.20); }' in page
        assert '[data-theme="light"] .ambient-scrim { background: rgba(241,245,249,0.45); }' in page
        assert "var AMBIENT_DEFAULT_OPACITY_LIGHT = 20;" in page
        # 4) 라이트 통계 진행률 막대 색 + 포커스 링
        assert '[data-theme="light"] #battery-bar { background: #10b981; }' in page
        assert '[data-theme="light"] #ram-bar, [data-theme="light"] #disk-bar { background: #2563eb; }' in page
        assert '[data-theme="light"] .stat-card.low #battery-bar { background: var(--danger); }' in page
        assert '[data-theme="light"] .nav-btn:focus-visible { outline: 2px solid rgba(59,130,246,0.45); outline-offset: 1px; }' in page

        # 5) 유휴 절전 모드 — 60초 무입력 → data-idle="1", 타이머·애니메이션 정지, 알약 표시, 입력 시 즉시 복귀
        assert "var IDLE_SLEEP_MS = 60000;" in page
        assert 'id="idle-pill" aria-live="polite">💤 절전 중 · 움직이면 깨어남<' in page
        assert 'html[data-idle="1"] *, html[data-idle="1"] *::before, html[data-idle="1"] *::after { animation-play-state: paused !important; }' in page
        assert 'html[data-idle="1"] .idle-pill { display: inline-flex; }' in page
        idle_fn = page.split("function enterIdleSleep() {", 1)[1].split("\n  }\n", 1)[0]
        assert 'document.documentElement.setAttribute("data-idle", "1");' in idle_fn
        assert "pauseIdleTimers();" in idle_fn
        assert "function pauseIdleTimers()" in page
        assert "clearInterval(pollTimer)" in page and "clearInterval(progressTimer)" in page and "clearInterval(uptimeTimer)" in page
        wake_fn = page.split("function wakeFromIdleSleep() {", 1)[1].split("\n  }\n", 1)[0]
        assert 'document.documentElement.removeAttribute("data-idle");' in wake_fn
        assert "resumeIdleTimers();" in wake_fn
        assert "refreshStatus(true);" in wake_fn
        assert '["pointermove", "keydown", "touchstart", "wheel", "scroll"].forEach(function (evt) {' in page
        assert 'window.addEventListener(evt, handleIdleActivity, { passive: true });' in page
        assert "idleTimer = setTimeout(enterIdleSleep, IDLE_SLEEP_MS);" in page
        vis = page.split('document.addEventListener("visibilitychange", function () {', 1)[1].split("});", 1)[0]
        assert "wakeFromIdleSleep();" in vis
        assert "var uptimeTimer = setInterval(renderUptime, 1000);" in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_13_4_glass_blur_slider_and_reset():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )
        # 설정 › 배경 효과의 유리 블러 슬라이더 (Bot UI 14.1: 0~16px · 기본 10px)
        assert '<label for="glass-blur-slider">유리 블러</label><span class="ambient-value" id="glass-blur-value">10px</span>' in page
        assert 'id="glass-blur-slider" min="0" max="16" step="1" value="10" aria-label="유리 블러"' in page
        assert page.index('id="glass-blur-slider"') < page.index('id="ambient-reset-btn"')
        assert 'var GLASS_BLUR_KEY = "botui_glass_blur";' in page
        assert "var GLASS_BLUR_DEFAULT = 10;" in page
        assert "var GLASS_BLUR_MAX = 16;" in page
        # 0px → --glass-blur: none (GPU 블러 비용 0), 그 외 → blur(Npx) saturate(150%)
        assert 'document.documentElement.style.setProperty("--glass-blur", "none");' in page
        assert 'document.documentElement.style.setProperty("--glass-blur", "blur(" + value + "px) saturate(150%)");' in page
        assert 'glassBlurSlider.addEventListener("input", function () { applyGlassBlur(glassBlurSlider.value, true, false); });' in page
        # 기본값 버튼도 유리 블러를 되돌린다
        assert "removeStored(GLASS_BLUR_KEY);" in page
        assert "applyGlassBlur(GLASS_BLUR_DEFAULT, false, true);" in page
        assert "readStored(GLASS_BLUR_KEY)" in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 14.0 — 모바일 검색 플로팅 버튼 · 전체 화면 검색 오버레이 · 최근 검색 8개 · 키보드 추적
# ---------------------------------------------------------------------------
def test_dashboard_13_5_mobile_search_fab_and_overlay():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 13.4", authenticated=auth, bot_name="리마인"
        )

        # 1) 모바일 전용 FAB · 전체 화면 오버레이 마크업 (데스크톱에서는 기본 숨김)
        assert 'class="mobile-search-fab" id="mobile-search-fab"' in page
        assert 'aria-controls="mobile-search-overlay"' in page
        assert 'class="mobile-search-overlay" id="mobile-search-overlay"' in page
        assert 'id="mobile-search-back"' in page
        assert 'id="mobile-search-clear"' in page and "hidden>✕</button>" in page
        assert 'id="mobile-search-input"' in page
        assert 'id="mobile-search-form"' in page
        assert 'id="mobile-search-results"' in page
        assert 'id="mobile-search-recent-list"' in page
        assert 'id="mobile-search-empty">최근 검색 내용이 없습니다</p>' in page
        assert ".mobile-search-fab, .mobile-search-overlay { display: none; }" in page

        # 2) 모바일(≤640px): 상단 인라인 검색창은 숨기고 FAB·오버레이만 보인다
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split(
            "/* ── Bot UI 12.0: 소식 탭", 1
        )[0]
        assert ".topbar .search-shell { display: none; }" in mobile
        fab = re.search(r"\.mobile-search-fab \{([^}]*)\}", page, re.S).group(1)
        assert "display: flex;" in fab
        assert "position: fixed; right: 16px;" in fab
        assert "bottom: calc(124px + env(safe-area-inset-bottom, 0px));" in fab
        assert "width: 54px; height: 54px;" in fab and "border-radius: 50%;" in fab
        assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring)" in fab
        assert ".mobile-search-fab:active { transform: scale(var(--motion-scale-from, 0.94)); }" in page
        assert "#mini-player.is-hidden ~ .mobile-search-fab { translate: 0 56px; }" in page
        overlay = page.split("  .mobile-search-overlay {", 1)[1].split("}", 1)[0]
        assert "position: fixed; left: 0; right: 0; top: 0; bottom: 0; z-index: 64;" in overlay
        assert "opacity: 0; visibility: hidden; pointer-events: none;" in overlay
        assert "transform: translate3d(0, 14px, 0);" in overlay
        assert "transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.22s ease, visibility 0s linear var(--motion-dur, 300ms);" in overlay
        assert ".mobile-search-overlay.open {" in page
        assert "transform: translate3d(0, 0, 0);" in page
        # 오버레이·입력 알약에는 backdrop-filter 를 쓰지 않는다 (GPU 경량)
        assert "backdrop-filter" not in mobile
        # 라이트·저사양 모드 대응
        assert '--surface-search-overlay: rgba(11,12,16,0.98);' in page
        assert '--surface-search-pill: rgba(28,30,36,0.96);' in page
        assert "--surface-search-overlay: #f5f6f8;" in page
        assert "--surface-search-pill: #ffffff;" in page
        assert '[data-theme="light"] .msearch-pill {' in page
        assert "data-perf" not in page
        assert 'html[data-glass="off"]' in page

        # 3) 데스크톱·폴더블(>640px)은 기존 가운데 520px 검색창 그대로
        assert "width: 100%; max-width: 520px; min-width: 0; flex: none;" in page
        assert "grid-template-columns: minmax(0, 1fr) min(520px, calc(100vw - var(--side-w) - 596px)) minmax(0, 1fr);" in page
        assert ".search-shell { flex: 1 1 240px; }" in page
        assert ".search-shell { flex: 0 0 auto; width: 100%; }" in mobile

        # 4) 최근 검색: localStorage 키 · 최대 8개 상한 · 빈 상태
        assert 'var MOBILE_SEARCH_RECENT_KEY = "botui_recent_searches";' in page
        assert "var MAX_RECENT_SEARCHES = 8;" in page
        assert "list.slice(0, MAX_RECENT_SEARCHES)" in page
        assert "next = next.slice(0, MAX_RECENT_SEARCHES);" in page
        assert "function loadRecentSearches()" in page
        assert "function rememberRecentSearch(term)" in page
        assert "function removeRecentSearch(term)" in page
        assert "function renderRecentSearches(list)" in page

        # 5) visualViewport 키보드 추적 — 입력 알약이 가상 키보드 위로 뜬다
        assert "window.visualViewport" in page
        assert 'window.visualViewport.addEventListener("resize", scheduleMobileSearchKeyboard);' in page
        assert 'window.visualViewport.addEventListener("scroll", scheduleMobileSearchKeyboard);' in page
        assert 'document.documentElement.style.setProperty("--msearch-kb", kb + "px");' in page
        assert "transform: translate3d(0, calc(-1 * var(--msearch-kb, 0px)), 0);" in page
        assert "padding: 4px 16px calc(28px + var(--msearch-kb, 0px) + env(safe-area-inset-bottom, 0px));" in page

        # 6) 열기·닫기: autofocus · Esc · 브라우저 뒤로가기(history.pushState/popstate) · 640px 초과 시 닫힘
        open_fn = page.split("function openMobileSearch() {", 1)[1].split("\n  }", 1)[0]
        assert "mobileSearchOverlay.classList.add(\"open\");" in open_fn
        assert "window.history.pushState({ botuiMobileSearch: true }, \"\");" in open_fn
        assert "mobileSearchInput.focus({ preventScroll: true });" in open_fn
        close_fn = page.split("function closeMobileSearch(fromPopState) {", 1)[1].split("\n  }", 1)[0]
        assert "mobileSearchOverlay.classList.remove(\"open\");" in close_fn
        assert "window.history.back()" in close_fn
        assert 'window.addEventListener("popstate", function () {' in page
        assert "if (isMobileSearchOpen()) { closeMobileSearch(true); return; }" in page
        assert 'document.documentElement.setAttribute("data-msearch", "1");' in page
        assert "if (isMobileSearchOpen()) { closeMobileSearch(false); return; }" in page
        assert "if (isMobileSearchOpen() && window.innerWidth > 640) { closeMobileSearch(false); }" in page

        # 7) 검색 실행: 같은 /api/search + live=1 디바운스 · + 추가 공유 · 음성 채널 확인
        assert "var MOBILE_SEARCH_DEBOUNCE_MS = 250;" in page
        assert '"/api/search?q=" + encodeURIComponent(q) + (immediate ? "" : "&live=1")' in page
        assert "function buildSearchResultRow(item, idx, rememberTerm)" in page
        assert "mobileSearchResults.appendChild(buildSearchResultRow(item, idx, term));" in page
        assert "function syncMobileSearchAddButtons()" in page
        assert "function syncAllSearchAddButtons()" in page
        assert "if (isAddBlockedByVoice()) {" in page
        assert "function scheduleMobileLiveSearch()" in page
        assert 'mobileSearchInput.addEventListener("compositionend"' in page
        assert 'mobileSearchForm.addEventListener("submit"' in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 14.0 — gzip · 30일 세션 · 유리 투명도 · 허용 사용자 웹 관리 · WS 사용자 유지
# ---------------------------------------------------------------------------
def test_dashboard_14_0_gzip_compression_on_main_pages(tmp_path):
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # GET / — Accept-Encoding: gzip 이면 Content-Encoding: gzip 으로 압축돼 온다
        resp = await client.get("/", headers={"Accept-Encoding": "gzip"})
        assert resp.status == 200
        assert resp.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in resp.headers.get("Vary", "")
        compressed_len = int(resp.headers["Content-Length"])
        html = (await resp.read()).decode("utf-8")
        assert "<!DOCTYPE html>" in html and "Bot UI" in html
        plain_resp = await client.get("/", headers={"Accept-Encoding": "identity"})
        assert plain_resp.headers.get("Content-Encoding") is None
        plain_len = len(await plain_resp.read())
        assert compressed_len * 2 < plain_len  # ~500KB HTML → ~75KB
        assert len(html.encode("utf-8")) == plain_len

        # /admin 별칭도 같은 대시보드를 gzip 으로 보낸다
        admin_resp = await client.get("/admin", headers={"Accept-Encoding": "gzip"})
        assert admin_resp.status == 200
        assert admin_resp.headers.get("Content-Encoding") == "gzip"
        assert len(await admin_resp.read()) == plain_len

        # /login 페이지도 gzip
        login_resp = await client.get("/login", headers={"Accept-Encoding": "gzip"})
        assert login_resp.status == 200
        assert login_resp.headers.get("Content-Encoding") == "gzip"

        # /api/status JSON 도 gzip
        status_resp = await client.get(
            "/api/status?guild_id=" + str(guild.id),
            headers={"Accept-Encoding": "gzip"},
        )
        assert status_resp.status == 200
        assert status_resp.headers.get("Content-Encoding") == "gzip"
        assert "Accept-Encoding" in status_resp.headers.get("Vary", "")
        status = await status_resp.json()
        assert status["ok"] is True and status["player"]["current"]["title"] == "아이유 - 좋은날"

        # gzip 을 받지 않는 요청에는 Content-Encoding 을 붙이지 않는다
        status_plain = await client.get(
            "/api/status?guild_id=" + str(guild.id),
            headers={"Accept-Encoding": "identity"},
        )
        assert status_plain.headers.get("Content-Encoding") is None
        assert (await status_plain.json())["ok"] is True

        # WebSocket("/ws/control") 은 gzip 미들웨어와 무관하게 계속 동작한다
        ws = await client.ws_connect("/ws/control", headers={"Accept-Encoding": "gzip"})
        await ws.send_json({"type": "ping"})
        assert (await ws.receive_json())["type"] == "pong"
        await ws.close()

    run_with_client(server, scenario)


def test_dashboard_14_0_session_path_anchored_and_30_day_ttl(tmp_path, monkeypatch):
    assert web_dashboard.SESSION_TTL_SECONDS == 30 * 24 * 60 * 60
    assert web_dashboard.DISCORD_SESSION_TTL_SECONDS == 30 * 24 * 60 * 60
    expected = os.path.join(
        os.path.dirname(os.path.abspath(web_dashboard.__file__)),
        ".dashboard_sessions.json",
    )
    assert web_dashboard.resolve_sessions_path() == expected
    # 실행 cwd 가 바뀌어도 세션 파일은 언제나 web_dashboard.py 옆 폴더 (cwd 기준 아님)
    monkeypatch.chdir(tmp_path)
    assert web_dashboard.resolve_sessions_path() == expected

    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)
    assert os.path.isabs(server.sessions_path)
    assert server.sessions_path == str(tmp_path / ".dashboard_sessions.json")

    async def scenario(client):
        # 로그인 쿠키: Max-Age=30일 · HTTPS 프록시 헤더면 Secure 포함 · 속성 일관
        resp = await do_login(client, headers={"X-Forwarded-Proto": "https"})
        assert resp.status == 303
        set_cookie = resp.headers.get("Set-Cookie", "")
        assert f"Max-Age={30 * 24 * 60 * 60}" in set_cookie
        assert "Path=/" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Lax" in set_cookie
        assert "Secure" in set_cookie

        # CF-Visitor: https 도 Secure 로 인식한다
        resp_cf = await do_login(client, headers={"CF-Visitor": '{"scheme":"https"}'})
        assert resp_cf.status == 303
        assert "Secure" in resp_cf.headers.get("Set-Cookie", "")

    run_with_client(server, scenario)


def test_dashboard_14_0_glass_opacity_slider_and_perf_copy():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 14.1", authenticated=auth, bot_name="리마인"
        )
        # ⚙️ 설정 › 배경 효과 안에 유리 투명도 (0~100%) 슬라이더
        assert '<label for="glass-opacity-slider">유리 투명도</label><span class="ambient-value" id="glass-opacity-value">72%</span>' in page
        assert 'id="glass-opacity-slider" min="0" max="100" step="1" value="72" aria-label="유리 투명도"' in page
        assert page.index('id="glass-blur-slider"') < page.index('id="glass-opacity-slider"') < page.index('id="ambient-reset-btn"')
        # localStorage 키 · 기본 72% · 표면 변수 전부
        assert 'var GLASS_OPACITY_KEY = "botui_glass_opacity";' in page
        assert "var GLASS_OPACITY_DEFAULT = 72;" in page
        assert "var GLASS_OPACITY_MAX = 100;" in page
        for surface in (
            "--surface-card", "--surface-sidebar", "--surface-topbar", "--surface-player",
            "--surface-header", "--surface-tabbar", "--surface-mini", "--surface-sheet",
            "--surface-modal", "--surface-dropdown",
        ):
            assert f'"{surface}"' in page, surface
        assert "--card-bg: var(--surface-card);" in page
        assert "--sidebar-bg: var(--surface-sidebar);" in page
        assert "--topbar-bg: var(--surface-topbar);" in page
        assert "--player-bar-bg: var(--surface-player);" in page
        # 슬라이더 · 테마 전환 · 기본값 리셋 연결
        assert 'glassOpacitySlider.addEventListener("input", function () { applyGlassOpacity(glassOpacitySlider.value, true, false); });' in page
        assert "applyGlassOpacity(readStored(GLASS_OPACITY_KEY) || GLASS_OPACITY_DEFAULT, false);" in page
        assert "removeStored(GLASS_OPACITY_KEY);" in page
        assert "applyGlassOpacity(GLASS_OPACITY_DEFAULT, false, true);" in page
        assert "readStored(GLASS_OPACITY_KEY)" in page
        # Bot UI 17.0: 설정 설명은 리퀴드 글래스 one toggle — 저사양 그래픽 모드 설명은 사라졌다
        assert "리퀴드 글래스" in page
        assert "카드·사이드바·플레이어 바에 유리 블러와 광택 효과를 켜요." in page
        assert "저사양 그래픽 모드" not in page
        assert "최대 18px로 제한해" not in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        assert scripts
        for script in scripts:
            esprima.parseScript(script)


def test_dashboard_14_0_allowed_users_web_management_api(tmp_path):
    bot, guild, _vc, _state = make_playing_bot(tmp_path)

    class FakeUser:
        def __init__(self, display_name):
            self.display_name = display_name

    bot.get_user = lambda uid: (
        FakeUser("성빈")
        if uid == 967552228317601792
        else (FakeUser("윤재") if uid == 1174661376665456743 else None)
    )
    server = make_server(bot, tmp_path)
    path = tmp_path / ".update_allowed_users.json"

    async def scenario(client):
        # 비관리자 요청은 401 이고 파일을 만들지 않는다
        unauth_add = await client.post(
            "/api/allowed-users", json={"user_id": "967552228317601792"}
        )
        assert unauth_add.status == 401
        assert not path.exists()
        unauth_del = await client.delete("/api/allowed-users/967552228317601792")
        assert unauth_del.status == 401

        assert (await do_login(client)).status == 303

        # 숫자가 아닌 ID 거부
        bad = await client.post("/api/allowed-users", json={"user_id": "abc"})
        assert bad.status == 400
        assert not path.exists()

        # 추가 → 파일에 원자적으로 저장 + {id, name, is_owner} 로 돌려준다
        added = await client.post(
            "/api/allowed-users", json={"user_id": "967552228317601792"}
        )
        assert added.status == 200
        body = await added.json()
        assert body["ok"] is True
        assert body["added"] == "967552228317601792"
        assert json.loads(path.read_text(encoding="utf-8"))["allowed_user_ids"] == [
            967552228317601792
        ]
        entries = {u["id"]: u for u in body["allowed_users"]}
        assert entries["967552228317601792"] == {
            "id": "967552228317601792",
            "name": "성빈",
            "is_owner": False,
        }
        assert entries["111222333444555666"]["is_owner"] is True
        assert body["status"]["allowed_users"] == body["allowed_users"]
        assert body["status"]["authenticated"] is True

        # 두 번째 사용자 추가 · 중복 추가도 멱등
        again = await client.post(
            "/api/allowed-users", json={"user_id": 1174661376665456743}
        )
        assert again.status == 200
        assert set(json.loads(path.read_text(encoding="utf-8"))["allowed_user_ids"]) == {
            967552228317601792,
            1174661376665456743,
        }
        dup = await client.post(
            "/api/allowed-users", json={"user_id": "1174661376665456743"}
        )
        assert dup.status == 200
        assert sorted(json.loads(path.read_text(encoding="utf-8"))["allowed_user_ids"]) == [
            967552228317601792,
            1174661376665456743,
        ]

        # 봇 주인은 해제할 수 없다 (400) · 파일은 그대로
        owner_del = await client.delete("/api/allowed-users/111222333444555666")
        assert owner_del.status == 400
        assert 111222333444555666 not in json.loads(
            path.read_text(encoding="utf-8")
        )["allowed_user_ids"]
        assert 967552228317601792 in json.loads(
            path.read_text(encoding="utf-8")
        )["allowed_user_ids"]

        # 삭제 → 파일과 상태에서 함께 사라진다
        removed = await client.delete("/api/allowed-users/967552228317601792")
        assert removed.status == 200
        removed_body = await removed.json()
        assert removed_body["ok"] is True and removed_body["was_present"] is True
        assert removed_body["removed"] == "967552228317601792"
        assert json.loads(path.read_text(encoding="utf-8"))["allowed_user_ids"] == [
            1174661376665456743
        ]
        entries2 = {u["id"]: u for u in removed_body["status"]["allowed_users"]}
        assert "967552228317601792" not in entries2
        assert entries2["1174661376665456743"]["name"] == "윤재"

        # 관리자 /api/status 도 같은 형식 · 이름이 풀려 있다
        status = await (await client.get("/api/status")).json()
        sample = {u["id"]: u for u in status["allowed_users"]}
        assert sample["111222333444555666"]["is_owner"] is True
        assert sample["1174661376665456743"] == {
            "id": "1174661376665456743",
            "name": "윤재",
            "is_owner": False,
        }

    run_with_client(server, scenario)


def test_dashboard_14_0_ws_status_push_keeps_discord_user(tmp_path):
    import esprima

    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    server = make_server(
        bot,
        tmp_path,
        environ={
            "DISCORD_CLIENT_ID": "cid",
            "DISCORD_CLIENT_SECRET": "csecret",
        },
    )

    async def scenario(client):
        login_resp = await do_login(client)
        assert login_resp.status == 303
        admin_cookie = login_resp.headers.get("Set-Cookie", "").split(";", 1)[0]
        discord_token = server.create_discord_session(
            {
                "id": "555444333222111000",
                "username": "seongbeen13",
                "display_name": "seoungbeen",
                "avatar_url": "",
            },
            [str(guild.id)],
        )
        cookie_header = (
            admin_cookie
            + "; "
            + web_dashboard.DISCORD_SESSION_COOKIE_NAME
            + "="
            + discord_token
        )

        ws = await client.ws_connect("/ws/control", headers={"Cookie": cookie_header})
        await ws.send_json({"type": "subscribe", "guild_id": str(guild.id)})
        assert (await ws.receive_json())["type"] == "subscribed"

        # 봇이 보내는 WebSocket 상태 푸시에도 로그인한 Discord 사용자가 실려 온다
        # (이전에는 user 가 빠져 클라이언트가 "관리자 / 관리자"로 덮어썼다)
        sent = await server.broadcast_status(guild.id)
        assert sent == 1
        pushed = await ws.receive_json()
        assert pushed["type"] == "status"
        assert pushed["status"]["authenticated"] is True
        assert pushed["status"]["user"] == {
            "id": "555444333222111000",
            "username": "seongbeen13",
            "display_name": "seoungbeen",
            "avatar_url": "",
        }
        assert pushed["status"]["discord_oauth"]["configured"] is True

        # HTTP /api/status 도 같은 Discord 사용자
        status = await (
            await client.get("/api/status", headers={"Cookie": cookie_header})
        ).json()
        assert status["authenticated"] is True
        assert status["user"]["display_name"] == "seoungbeen"
        await ws.close()

    run_with_client(server, scenario)

    # 클라이언트 renderAccount: user 키가 빠진 페이로드에서도 마지막 Discord 사용자를 유지
    page = web_dashboard.render_dashboard_html(
        "Bot UI 14.1", authenticated=True, bot_name="리마인"
    )
    assert "var accountUser = null;" in page
    assert 'if (data && Object.prototype.hasOwnProperty.call(data, "user")) {' in page
    assert "accountUser = data.user || null;" in page
    assert "var user = accountUser;" in page
    scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert scripts
    for script in scripts:
        esprima.parseScript(script)


# ---------------------------------------------------------------------------
# Bot UI 14.1 — Intel Arc 99% GPU 스파이크 완전 제거 · 저사양 모드 부팅 멈춤 핫픽스 · 유리 블러 16px 상한
# ---------------------------------------------------------------------------
_JS_DOM_STUB = r"""
(function (root) {
  var listenersAll = [];
  function Style() { this._props = {}; }
  Style.prototype.setProperty = function (k, v) { this._props[k] = String(v); };
  Style.prototype.getPropertyValue = function (k) { return this._props[k] || ""; };
  Style.prototype.removeProperty = function (k) { delete this._props[k]; };
  Style.prototype.cssText = "";

  function ClassList(el) { this.el = el; this._set = {}; }
  ClassList.prototype.add = function () { for (var i = 0; i < arguments.length; i++) this._set[arguments[i]] = 1; this._sync(); };
  ClassList.prototype.remove = function () { for (var i = 0; i < arguments.length; i++) delete this._set[arguments[i]]; this._sync(); };
  ClassList.prototype.toggle = function (name, force) {
    var on = (force === undefined) ? !this._set[name] : !!force;
    if (on) this._set[name] = 1; else delete this._set[name];
    this._sync();
    return on;
  };
  ClassList.prototype.contains = function (name) { return !!this._set[name]; };
  ClassList.prototype._sync = function () { this.el._className = Object.keys(this._set).join(" "); };
  ClassList.prototype._load = function (str) {
    this._set = {};
    String(str || "").split(/\s+/).forEach(function (c) { if (c) this._set[c] = 1; }, this);
  };

  function El(tag, attrs) {
    attrs = attrs || {};
    this.tagName = String(tag || "div").toUpperCase();
    this.nodeName = this.tagName;
    this.nodeType = 1;
    this.attrs = {};
    this.id = attrs.id || "";
    this._className = attrs["class"] || "";
    this.classList = new ClassList(this);
    this.classList._load(this._className);
    this.style = new Style();
    this.dataset = {};
    this.children = [];
    this.childNodes = this.children;
    this.parentNode = null;
    this.textContent = "";
    this._innerHTML = "";
    this.value = attrs.value || "";
    this.checked = !!attrs.checked;
    this.disabled = !!attrs.disabled;
    this.hidden = !!attrs.hidden;
    this.href = attrs.href || "";
    this.src = attrs.src || "";
    this.title = attrs.title || "";
    this.offsetWidth = 120; this.offsetHeight = 36; this.offsetLeft = 0; this.offsetTop = 0;
    this.clientWidth = 2560; this.clientHeight = 1600;
    this.scrollWidth = 2560; this.scrollHeight = 1600;
    this.scrollTop = 0; this.scrollLeft = 0;
    this.naturalWidth = 1280; this.naturalHeight = 720;
    this.width = 1280; this.height = 720;
    this._listeners = {};
    for (var k in attrs) {
      if (Object.prototype.hasOwnProperty.call(attrs, k)) {
        this.attrs[k] = attrs[k];
        if (k.indexOf("data-") === 0) {
          var camel = k.slice(5).replace(/-([a-z])/g, function (_, ch) { return ch.toUpperCase(); });
          this.dataset[camel] = attrs[k];
        }
      }
    }
  }
  El.prototype.getAttribute = function (k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; };
  El.prototype.setAttribute = function (k, v) { this.attrs[k] = String(v); if (k === "class") { this._className = String(v); this.classList._load(v); } };
  El.prototype.removeAttribute = function (k) { delete this.attrs[k]; };
  El.prototype.hasAttribute = function (k) { return Object.prototype.hasOwnProperty.call(this.attrs, k); };
  El.prototype.addEventListener = function (type, fn) { (this._listeners[type] = this._listeners[type] || []).push(fn); };
  El.prototype.removeEventListener = function (type, fn) {
    var arr = this._listeners[type] || [];
    var idx = arr.indexOf(fn);
    if (idx >= 0) arr.splice(idx, 1);
  };
  El.prototype.dispatchEvent = function (ev) {
    var arr = this._listeners[ev.type] || [];
    for (var i = 0; i < arr.length; i++) arr[i].call(this, ev);
    return true;
  };
  El.prototype.appendChild = function (child) { child.parentNode = this; this.children.push(child); return child; };
  El.prototype.removeChild = function (child) {
    var idx = this.children.indexOf(child);
    if (idx >= 0) this.children.splice(idx, 1);
    child.parentNode = null;
    return child;
  };
  El.prototype.insertBefore = function (child, ref) {
    var idx = this.children.indexOf(ref);
    if (idx < 0) { this.children.push(child); } else { this.children.splice(idx, 0, child); }
    child.parentNode = this;
    return child;
  };
  El.prototype.replaceChild = function (nw, old) { var idx = this.children.indexOf(old); if (idx >= 0) this.children[idx] = nw; return old; };
  El.prototype.contains = function (other) {
    var n = other;
    while (n) { if (n === this) return true; n = n.parentNode; }
    return false;
  };
  El.prototype.closest = function (sel) {
    var n = this;
    while (n && n.nodeType === 1) { if (matchesSelector(n, sel)) return n; n = n.parentNode; }
    return null;
  };
  El.prototype.querySelector = function (sel) { return document.querySelector(sel); };
  El.prototype.querySelectorAll = function (sel) { return document.querySelectorAll(sel); };
  El.prototype.matches = function (sel) { return matchesSelector(this, sel); };
  El.prototype.focus = function () {};
  El.prototype.blur = function () {};
  El.prototype.click = function () { this.dispatchEvent({ type: "click", target: this, preventDefault: function () {}, stopPropagation: function () {} }); };
  El.prototype.getBoundingClientRect = function () { return { left: 0, top: 0, right: 120, bottom: 36, width: 120, height: 36, x: 0, y: 0 }; };
  El.prototype.scrollIntoView = function () {};
  El.prototype.getContext = function () {
    return { filter: "none", drawImage: function () {}, fillRect: function () {}, clearRect: function () {},
             save: function () {}, restore: function () {}, setTransform: function () {}, fillText: function () {} };
  };
  El.prototype.toBlob = function (cb) { try { cb({ size: 1024, type: "image/jpeg" }); } catch (e) {} };
  El.prototype.toDataURL = function () { return "data:image/jpeg;base64,AAAA"; };
  El.prototype.animate = function () { return { cancel: function () {}, finished: Promise.resolve() }; };
  El.prototype.setPointerCapture = function () {};
  El.prototype.releasePointerCapture = function () {};
  El.prototype.play = function () { return Promise.resolve(); };
  El.prototype.pause = function () {};
  El.prototype.remove = function () { if (this.parentNode) this.parentNode.removeChild(this); };
  El.prototype.replaceChildren = function () {
    this.children.length = 0;
    for (var i = 0; i < arguments.length; i++) this.appendChild(arguments[i]);
  };
  El.prototype.append = function () { for (var i = 0; i < arguments.length; i++) this.appendChild(arguments[i]); };
  El.prototype.prepend = function () { for (var i = arguments.length - 1; i >= 0; i--) this.insertBefore(arguments[i], this.children[0] || null); };
  El.prototype.cloneNode = function () { return new El(this.tagName.toLowerCase(), this.attrs); };
  El.prototype.insertAdjacentHTML = function (pos, html) { this.innerHTML = html; };
  El.prototype.setSelectionRange = function () {};
  Object.defineProperty(El.prototype, "className", {
    get: function () { return this._className; },
    set: function (v) { this._className = String(v == null ? "" : v); this.classList._load(this._className); }
  });
  Object.defineProperty(El.prototype, "options", {
    get: function () { return this.children.filter(function (c) { return c.tagName === "OPTION"; }); }
  });
  Object.defineProperty(El.prototype, "firstChild", { get: function () { return this.children[0] || null; } });
  Object.defineProperty(El.prototype, "lastChild", { get: function () { return this.children[this.children.length - 1] || null; } });
  Object.defineProperty(El.prototype, "innerHTML", {
    get: function () { return this._innerHTML || ""; },
    set: function (v) { this._innerHTML = String(v == null ? "" : v); if (!this._innerHTML) this.children.length = 0; }
  });

  function parseSimple(part) {
    var out = { tag: null, id: null, classes: [], attrs: [] };
    var m, rest = part;
    var am = rest.match(/^(.*?)\[([^\]=]+)(?:=["']?([^\]"']*)["']?)?\]/);
    // pull out [attr=val] groups
    rest = rest.replace(/\[([^\]=]+)(?:=(?:"([^"]*)"|'([^']*)'|([^\]]*)))?\]/g, function (_, name, v1, v2, v3) {
      out.attrs.push([name, v1 !== undefined ? v1 : (v2 !== undefined ? v2 : (v3 !== undefined ? v3 : null))]);
      return "";
    });
    m = rest.match(/^([a-zA-Z][\w-]*)/);
    if (m) { out.tag = m[1].toLowerCase(); rest = rest.slice(m[0].length); }
    while ((m = rest.match(/^#([\w-]+)/))) { out.id = m[1]; rest = rest.slice(m[0].length); }
    while ((m = rest.match(/^\.([\w-]+)/))) { out.classes.push(m[1]); rest = rest.slice(m[0].length); }
    return out;
  }
  function matchesSimple(el, s) {
    if (el.nodeType !== 1) return false;
    if (s.tag && el.tagName.toLowerCase() !== s.tag) return false;
    if (s.id && el.id !== s.id) return false;
    for (var i = 0; i < s.classes.length; i++) if (!el.classList.contains(s.classes[i])) return false;
    for (var j = 0; j < s.attrs.length; j++) {
      var name = s.attrs[j][0], val = s.attrs[j][1];
      if (!el.hasAttribute(name)) return false;
      if (val !== null && el.getAttribute(name) !== val) return false;
    }
    return true;
  }
  function matchesSelector(el, sel) {
    var parts = String(sel).split(",");
    for (var p = 0; p < parts.length; p++) {
      var chain = parts[p].trim().split(/\s+/).filter(Boolean).map(parseSimple);
      if (!chain.length) continue;
      var ok = matchesSimple(el, chain[chain.length - 1]);
      if (!ok) continue;
      var cur = el.parentNode;
      for (var c = chain.length - 2; c >= 0; c--) {
        while (cur && cur.nodeType === 1 && !matchesSimple(cur, chain[c])) cur = cur.parentNode;
        if (!cur || cur.nodeType !== 1) { ok = false; break; }
        cur = cur.parentNode;
      }
      if (ok) return true;
    }
    return false;
  }

  var idMap = {};
  var allEls = [];
  function hydrate(d, parent) {
    var el = new El(d.tag, d.attrs);
    if (d.text) el.textContent = d.text;
    if (parent) { el.parentNode = parent; parent.children.push(el); }
    allEls.push(el);
    if (el.id) idMap[el.id] = el;
    (d.children || []).forEach(function (c) { hydrate(c, el); });
    return el;
  }

  var rootNode = hydrate(root.__DOM_JSON_PLACEHOLDER__, null);
  var documentEl = null;
  for (var i = 0; i < allEls.length; i++) if (allEls[i].tagName === "HTML") { documentEl = allEls[i]; break; }
  if (!documentEl) { documentEl = new El("html", {}); allEls.push(documentEl); }

  function walk(node, out) {
    (node.children || []).forEach(function (c) { if (c.nodeType === 1) { out.push(c); walk(c, out); } });
  }

  var docListeners = {};
  var document = {
    documentElement: documentEl,
    scrollingElement: documentEl,
    body: allEls.filter(function (e) { return e.tagName === "BODY"; })[0] || new El("body", {}),
    head: allEls.filter(function (e) { return e.tagName === "HEAD"; })[0] || new El("head", {}),
    title: "Bot UI",
    hidden: false,
    visibilityState: "visible",
    activeElement: null,
    cookie: "",
    readyState: "complete",
    fonts: { ready: Promise.resolve(), addEventListener: function () {} },
    getElementById: function (id) { return Object.prototype.hasOwnProperty.call(idMap, id) ? idMap[id] : null; },
    querySelector: function (sel) {
      var live = [];
      walk(documentEl, live);
      for (var i = 0; i < live.length; i++) if (matchesSelector(live[i], sel)) return live[i];
      return null;
    },
    querySelectorAll: function (sel) {
      var res = [];
      var live = [];
      walk(documentEl, live);
      for (var i = 0; i < live.length; i++) if (matchesSelector(live[i], sel)) res.push(live[i]);
      return res;
    },
    createElement: function (tag) { var el = new El(tag, {}); return el; },
    createTextNode: function (t) { return { nodeType: 3, textContent: String(t), parentNode: null }; },
    createDocumentFragment: function () { return new El("#fragment", {}); },
    addEventListener: function (t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
    removeEventListener: function (t, fn) { var a = docListeners[t] || []; var k = a.indexOf(fn); if (k >= 0) a.splice(k, 1); },
    dispatchEvent: function (ev) { (docListeners[ev.type] || []).forEach(function (fn) { fn(ev); }); return true; },
    execCommand: function () { return true; },
    elementFromPoint: function () { return null; }
  };

  var winListeners = {};
  var store = {};
  var ls = {
    getItem: function (k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
    setItem: function (k, v) { store[k] = String(v); },
    removeItem: function (k) { delete store[k]; },
    clear: function () { store = {}; },
    key: function (i) { return Object.keys(store)[i] || null; },
    get length() { return Object.keys(store).length; }
  };

  var timers = { nextId: 1, list: [] };
  function fakeSetTimeout(fn, ms) { var id = timers.nextId++; timers.list.push({ id: id, fn: fn, ms: ms, interval: false }); return id; }
  function fakeSetInterval(fn, ms) { var id = timers.nextId++; timers.list.push({ id: id, fn: fn, ms: ms, interval: true }); return id; }
  function fakeClear(id) { timers.list = timers.list.filter(function (t) { return t.id !== id; }); }

  var fetchLog = [];
  var mockResponses = {};
  function fakeFetch(url, opts) {
    fetchLog.push(String(url));
    var key = String(url).split("?")[0];
    var body = Object.prototype.hasOwnProperty.call(mockResponses, key) ? mockResponses[key] : { ok: true };
    return Promise.resolve({
      ok: true, status: 200, headers: { get: function () { return null; } },
      json: function () { return Promise.resolve(JSON.parse(JSON.stringify(body))); },
      text: function () { return Promise.resolve(JSON.stringify(body)); }
    });
  }
  function FakeWebSocket(url) {
    this.url = url; this.readyState = 1; this.sent = [];
    this.addEventListener = function () {}; this.removeEventListener = function () {};
    this.send = function (m) { this.sent.push(m); };
    this.close = function () { this.readyState = 3; };
    root.__WS_INSTANCES__.push(this);
  }
  FakeWebSocket.CONNECTING = 0; FakeWebSocket.OPEN = 1; FakeWebSocket.CLOSING = 2; FakeWebSocket.CLOSED = 3;
  function FakeAbortController() { this.signal = { aborted: false, addEventListener: function () {} }; }
  FakeAbortController.prototype.abort = function () { this.signal.aborted = true; };
  function FakeImage() { this._src = ""; this.onload = null; this.onerror = null; this.naturalWidth = 1280; this.naturalHeight = 720;
    Object.defineProperty(this, "src", { get: function () { return this._src; }, set: function (v) { this._src = v; } }); }
  function FakeBlob(parts, opts) { this.size = 1024; this.type = (opts && opts.type) || ""; }

  var rafQueue = [];
  var win = {
    document: document,
    localStorage: ls,
    sessionStorage: ls,
    location: { href: "https://ysb131211.dev/", origin: "https://ysb131211.dev", pathname: "/", search: "", hash: "", reload: function () { win.location._reloaded = true; } },
    history: { pushState: function () {}, replaceState: function () {}, back: function () {} },
    navigator: { userAgent: "Mozilla/5.0", platform: "Linux x86_64", maxTouchPoints: 0, language: "ko-KR",
                 clipboard: { writeText: function () { return Promise.resolve(); } } },
    innerWidth: 2560, innerHeight: 1600, devicePixelRatio: 1,
    scrollX: 0, scrollY: 0, pageYOffset: 0, __scrollCalls: [],
    scrollTo: function (x, y) {
      var top = 0;
      if (typeof x === "object" && x) {
        if (typeof x.top === "number") { top = x.top; }
        if (typeof x.left === "number") { win.scrollX = x.left; }
      } else if (typeof y === "number") { top = y; }
      win.scrollY = top; win.pageYOffset = top;
      win.__scrollCalls.push(top);
    },
    matchMedia: function (q) { return { matches: false, media: q, addEventListener: function () {}, removeEventListener: function () {}, addListener: function () {}, removeListener: function () {} }; },
    addEventListener: function (t, fn) { (winListeners[t] = winListeners[t] || []).push(fn); },
    removeEventListener: function (t, fn) { var a = winListeners[t] || []; var k = a.indexOf(fn); if (k >= 0) a.splice(k, 1); },
    dispatchEvent: function (ev) { (winListeners[ev.type] || []).forEach(function (fn) { fn(ev); }); return true; },
    requestAnimationFrame: function (cb) { var id = timers.nextId++; rafQueue.push(cb); return id; },
    cancelAnimationFrame: function () {},
    setTimeout: fakeSetTimeout, clearTimeout: fakeClear, setInterval: fakeSetInterval, clearInterval: fakeClear,
    getComputedStyle: function () { return { getPropertyValue: function () { return ""; }, transitionDuration: "0.3s", animationDuration: "0s", opacity: "1" }; },
    fetch: fakeFetch,
    WebSocket: FakeWebSocket,
    AbortController: FakeAbortController,
    Image: FakeImage,
    Blob: FakeBlob,
    URL: (typeof URL !== "undefined" && URL) ? URL : { createObjectURL: function () { return "blob:stub-" + Math.random(); }, revokeObjectURL: function () {} },
    visualViewport: { height: 1600, width: 2560, offsetTop: 0, addEventListener: function () {} },
    __fetchLog: fetchLog,
    __timers: timers,
    __rafQueue: rafQueue,
    __WS_INSTANCES__: root.__WS_INSTANCES__ || [],
    __storage: store,
    __flushRaf: function () { var q = rafQueue.splice(0); for (var i = 0; i < q.length; i++) q[i](Date.now()); return q.length; },
    console: root.console || { log: function () {}, warn: function () {}, error: function () {} },
    Intl: root.Intl,
    performance: { now: function () { return 0; } },
    ResizeObserver: function () { this.observe = function () {}; this.disconnect = function () {}; this.unobserve = function () {}; },
    Image: FakeImage,
    Event: function (type, opts) { this.type = type; Object.assign(this, opts || {}); },
    CustomEvent: function (type, opts) { this.type = type; this.detail = opts && opts.detail; },
    queueMicrotask: function (fn) { Promise.resolve().then(fn); }
  };
  if (!win.URL.createObjectURL) { win.URL.createObjectURL = function () { return "blob:stub"; }; }

  root.__document = document;
  root.document = document;
  root.window = win;
  root.self = win;
  root.localStorage = ls;
  root.sessionStorage = ls;
  root.location = win.location;
  root.history = win.history;
  root.navigator = win.navigator;
  root.innerWidth = win.innerWidth;
  root.innerHeight = win.innerHeight;
  root.matchMedia = win.matchMedia;
  root.addEventListener = win.addEventListener;
  root.removeEventListener = win.removeEventListener;
  root.requestAnimationFrame = win.requestAnimationFrame;
  root.cancelAnimationFrame = win.cancelAnimationFrame;
  root.setTimeout = fakeSetTimeout;
  root.clearTimeout = fakeClear;
  root.setInterval = fakeSetInterval;
  root.clearInterval = fakeClear;
  root.getComputedStyle = win.getComputedStyle;
  root.fetch = fakeFetch;
  root.WebSocket = FakeWebSocket;
  root.AbortController = FakeAbortController;
  root.Image = FakeImage;
  root.Blob = FakeBlob;
  root.visualViewport = win.visualViewport;
  root.ResizeObserver = win.ResizeObserver;
  root.Event = win.Event;
  root.CustomEvent = win.CustomEvent;
  root.URL = win.URL;
  root.performance = win.performance;
  root.screen = { width: 2560, height: 1600, availWidth: 2560, availHeight: 1560 };
  root.devicePixelRatio = 1;
  root.__mockResponses = mockResponses;
  root.__setMock = function (k, v) { mockResponses[k] = v; };
  root.__el = function (id) { return idMap[id] || null; };
  root.__text = function (id) { var e = idMap[id]; return e ? String(e.textContent || "") : null; };
  root.__docEl = documentEl;
})(globalThis);
"""


def _build_dashboard_dom_json(page_html: str) -> str:
    from html.parser import HTMLParser

    void_tags = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }

    class _Node:
        __slots__ = ("tag", "attrs", "children", "text")

        def __init__(self, tag, attrs=None):
            self.tag = tag
            self.attrs = attrs or {}
            self.children = []
            self.text = ""

        def to_dict(self):
            return {
                "tag": self.tag,
                "attrs": self.attrs,
                "text": self.text,
                "children": [c.to_dict() for c in self.children],
            }

    class _Builder(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.root = _Node("#document")
            self.stack = [self.root]

        def handle_starttag(self, tag, attrs):
            node = _Node(tag, {k: (v if v is not None else "") for k, v in attrs})
            self.stack[-1].children.append(node)
            if tag not in void_tags:
                self.stack.append(node)

        def handle_startendtag(self, tag, attrs):
            self.stack[-1].children.append(
                _Node(tag, {k: (v if v is not None else "") for k, v in attrs})
            )

        def handle_endtag(self, tag):
            for i in range(len(self.stack) - 1, 0, -1):
                if self.stack[i].tag == tag:
                    del self.stack[i:]
                    return

        def handle_data(self, data):
            self.stack[-1].text += data

    b = _Builder()
    b.feed(page_html)
    return json.dumps(b.root.to_dict(), ensure_ascii=False)


def _run_dashboard_boot_in_quickjs(page_html: str, *, local_storage=None, mock_responses=None, inner_width=None):
    """대시보드 <script> 를 QuickJS + 미니 DOM 스텁으로 실제 부팅한다 (pageerror·applyStatus DOM 채움 확인용)."""
    quickjs = pytest.importorskip("quickjs")
    dom_json = _build_dashboard_dom_json(page_html)
    prelude = _JS_DOM_STUB.replace("root.__DOM_JSON_PLACEHOLDER__", dom_json)
    if local_storage:
        prelude += (
            "\n(function(){ var init = " + json.dumps(local_storage, ensure_ascii=False)
            + "; for (var k in init) window.__storage[k] = init[k]; })();\n"
        )
    if mock_responses:
        prelude += (
            "\n(function(){ var m = " + json.dumps(mock_responses, ensure_ascii=False)
            + "; for (var k in m) __setMock(k, m[k]); })();\n"
        )
    scripts = re.findall(r"<script>(.*?)</script>", page_html, re.S)
    assert scripts
    ctx = quickjs.Context()
    ctx.set_time_limit(20)
    ctx.eval(prelude)
    if inner_width is not None:
        ctx.eval("window.innerWidth = " + str(int(inner_width)) + ";")
    errors = []
    for idx, script in enumerate(scripts):
        try:
            ctx.eval(script)
        except quickjs.JSException as exc:  # uncaught boot exception = pageerror
            errors.append(f"script[{idx}]: {exc}")
            break
    for _ in range(300):
        try:
            ran = ctx.execute_pending_job()
        except quickjs.JSException as exc:
            errors.append(f"pending_job: {exc}")
            break
        if not ran:
            break
    return ctx, errors


def _smoke_status_payload(version: str) -> dict:
    return {
        "ok": True,
        "authenticated": True,
        "version": version,
        "bot_name": "리마인",
        "auto_refresh_seconds": 1.5,
        "guilds": [{"id": "1", "name": "춘천 서버"}],
        "voice_channels": [{"id": "10", "name": "노래방"}],
        "selected_guild_id": "1",
        "player": {
            "connected": False, "is_paused": False, "is_playing": False,
            "current": None, "queue": [], "queue_count": 0, "volume": 100, "muted": False,
        },
        "ping_ms": 42, "ping_text": "42 ms", "uptime_seconds": 3725, "uptime_days": 1,
        "uptime_72h_percent": 99.2, "uptime_history_72h": [], "allowed_users": [],
        "user": {
            "id": "1", "display_name": "성빈", "username": "seongbeen13",
            "avatar_url": "", "role": "관리자", "is_admin": True,
        },
        "ram": {"available": True, "percent": 40, "text": "3.2 / 8 GB"},
        "disk": {"available": True, "used_percent": 30, "text": "20 / 64 GB"},
        "battery": {
            "available": True, "capacity": 80, "status": "charging",
            "status_label": "충전 중", "charging": True, "low": False,
        },
    }


def test_dashboard_14_1_no_fullscreen_css_blur_and_lite_boot_smoke():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 14.1", authenticated=auth, bot_name="리마인"
        )
        # 1) 렌더된 HTML 어디에도 풀스크린 CSS filter: blur 가 남아 있지 않다 (주석 포함 grep 감사 — backdrop-filter 는 별개)
        assert not re.search(r"(?<!-webkit-backdrop-)(?<!backdrop-)filter:\s*blur", page)
        assert "-webkit-filter: blur" not in page
        style = page.split("<style>", 1)[1].split("</style>", 1)[0]
        # CSS 에서 backdrop-filter 는 --glass-blur 토큰을 쓰는 떠 있는 오버레이 두 곳뿐
        assert len(re.findall(r"(?<!-webkit-)backdrop-filter: var\(--glass-blur\);", style)) == 2
        assert "--glass-blur: blur(10px) saturate(150%);" in style
        for sel in (".ambient-bg", ".ambient-layer", ".ambient-scrim"):
            rule = _css_rule(page, sel)
            assert "filter" not in rule and "blur(" not in rule, sel
        # 2) .ambient-layer.is-fallback 은 CSS 블러 대신 낮춘 불투명도 + 스크림 베일 (다크·라이트)
        assert ".ambient-layer.is-fallback { filter: blur(min(var(--ambient-blur, 42px), 18px)) saturate(1.65); }" not in page
        assert ".ambient-layer.is-fallback.active { opacity: calc(var(--ambient-opacity, 0.60) * 0.78); }" in page
        assert '[data-theme="light"] .ambient-layer.is-fallback.active { opacity: calc(var(--ambient-opacity, 0.20) * 0.78); }' in page
        assert ".ambient-bg.has-fallback .ambient-scrim {" in page
        assert '[data-theme="light"] .ambient-bg.has-fallback .ambient-scrim { background: rgba(241,245,249,0.66); }' in page
        assert "function syncAmbientFallbackVeil()" in page
        assert 'bg.classList.toggle("has-fallback", fallbackOn);' in page
        # 3) Bot UI 16.8: 1~9% 1280×720 · 10~24% 960×540 · 25%+ 640×360 (고해상도 실키 보케)
        tier_fn = page.split("function ambientTierFor(pct) {", 1)[1].split("\n  }", 1)[0]
        assert "if (pct < 10) { return AMBIENT_TIER_CRISP; }" in tier_fn
        assert "if (pct < 25) { return AMBIENT_TIER_MID; }" in tier_fn
        assert "if (pct < 15)" not in tier_fn
        assert "var AMBIENT_TIER_CRISP = { key: \"hd\", w: 1280, h: 720" in page
        assert "var AMBIENT_TIER_MID = { key: \"md\", w: 960, h: 540" in page
        assert "var AMBIENT_TIER_BOKEH = { key: \"sm\", w: 640, h: 360" in page
        # 4) URL + 블러% 가 그대로면 중복 렌더·재크로스페이드 금지
        assert "var ambientPaintedKey = \"\";" in page
        assert "var ambientRenderKey = \"\";" in page
        paint = page.split("function paintAmbient(resolvedUrl, cacheable) {", 1)[1].split("function scheduleAmbientRepaint", 1)[0]
        assert "if (key === ambientPaintedKey && ambientActive) { ambientRenderKey = \"\"; return; }" in paint
        assert "if (key === ambientRenderKey) { return; }" in paint
        assert "var changed = value !== Math.round(ambientBlurPercent());" in page
        assert "if (changed && typeof scheduleAmbientRepaint === \"function\") { scheduleAmbientRepaint(120, false); }" in page
        # 5) will-change: opacity 는 크로스페이드 중에만 — transitionend 즉시 해제
        assert ".ambient-layer.is-fading { will-change: opacity; }" in page
        assert "will-change" not in _css_rule(page, ".ambient-layer")
        assert "function bindAmbientFadeCleanup()" in page
        assert 'layer.addEventListener("transitionend", function (ev) {' in page
        assert 'layer.classList.remove("is-fading");' in page
        assert "prevLayer.classList.add(\"is-fading\");" in page
        # 6) 유리 블러 상한 16px — 0px 은 none (backdrop-filter 는 떠 있는 오버레이 2곳에만)
        assert 'id="glass-blur-slider" min="0" max="16" step="1" value="10" aria-label="유리 블러"' in page
        assert "var GLASS_BLUR_MAX = 16;" in page
        assert 'document.documentElement.style.setProperty("--glass-blur", "none");' in page
        assert len(re.findall(r"(?<!-webkit-)backdrop-filter: var\(--glass-blur\);", page)) == 2
        # 7) 부트 순서 안전 — 유리 투명도 상수·표가 applyTheme 정의/호출보다 먼저 초기화된다
        assert page.index("var GLASS_SURFACES = {") < page.index("function applyTheme(pref, persist) {")
        assert page.index("var GLASS_SURFACES = {") < page.index("applyTheme(currentThemePref(), false);")
        assert "if (!GLASS_SURFACES || !GLASS_SURFACES.dark) { return; }" in page
        # 8) 부트 순서 안전 — 앰비언트 상태가 리퀴드 글래스 부트 적용보다 먼저 초기화된다
        assert page.index("var ambientBlurOrder = [];") < page.index('applyGlassEnabled(readStored(GLASS_ENABLED_KEY) !== "0", false);')
        revoke = page.split("function revokeAllAmbientBlobs() {", 1)[1].split("\n  }", 1)[0]
        assert "if (!ambientBlurCache || !ambientBlurOrder || !ambientLayerUrls) { return; }" in revoke

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)

    # 9) 실제 런타임 부팅 스모크 — 저사양 모드(lite) 포함 어떤 저장값 조합도 TypeError 0,
    #    /api/status 폴링 후 applyStatus 가 DOM(버전 배지 · 서버 목록 · 계정 · 갱신 시각)을 채운다.
    page = web_dashboard.render_dashboard_html("Bot UI 14.1", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 14.1"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "14.1", "last_seen": None},
    }
    combos = [
        None,
        {"botui_perf_mode": "lite"},
        {"botui_glass_opacity": "50", "botui_glass_blur": "20", "botui_ambient_blur": "10", "botui_ambient_opacity": "40"},
        {"botui_theme": "light", "botui_motion_preset": "lively"},
        {"botui_perf_mode": "lite", "botui_glass_opacity": "50", "botui_theme": "light", "botui_motion_preset": "lively", "botui_ambient_blur": "10"},
    ]
    for storage in combos:
        ctx, errors = _run_dashboard_boot_in_quickjs(page, local_storage=storage, mock_responses=mock)
        assert errors == [], f"dashboard boot threw for storage={storage}: {errors}"
        fetch_log = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
        assert "/api/status" in fetch_log, f"/api/status never fetched for storage={storage}: {fetch_log}"
        sync_text = ctx.eval("__text('sync-status')") or ""
        assert sync_text.startswith("1.5초 자동 갱신 · ") and "불러오는 중" not in sync_text, (storage, sync_text)
        assert ctx.eval("__text('version-badge')") == "v14.1"
        assert ctx.eval("__text('uptime-72h-percent')") == "99.2%"
        assert ctx.eval("(__el('guild-select') && __el('guild-select').children.length) || 0") >= 1
        assert ctx.eval("__text('side-account-name')") == "성빈"

    # 공개(비인증) 화면 + 저사양 모드도 부팅 예외 0
    pub = web_dashboard.render_dashboard_html("Bot UI 14.1", authenticated=False, bot_name="리마인")
    pub_mock = {
        "/api/status": {**_smoke_status_payload("Bot UI 14.1"), "authenticated": False},
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "14.1", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(pub, local_storage={"botui_perf_mode": "lite"}, mock_responses=pub_mock)
    assert errors == []
    assert "/api/status" in json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))


# ---------------------------------------------------------------------------
# Bot UI 14.1 — /api/status 하드웨어 캐시: 요청 경로에서 termux-battery-status 를 절대 기다리지 않는다
# ---------------------------------------------------------------------------
def test_dashboard_14_1_status_api_uses_cached_hardware_never_blocks(tmp_path, monkeypatch):
    import threading

    gate = threading.Event()
    calls = {"battery": 0, "meminfo": 0, "disk": 0}

    def slow_battery(*args, **kwargs):
        # 안드로이드 S22+ Termux 의 termux-battery-status 서브프로세스(~1.5–2초)를 흉내낸다
        calls["battery"] += 1
        gate.wait(3.0)
        return {"capacity": 80, "status": "charging", "temp_c": 33.0}

    def fake_meminfo(*args, **kwargs):
        calls["meminfo"] += 1
        return (8 * GIB, 3 * GIB)

    def fake_disk(*args, **kwargs):
        calls["disk"] += 1
        return types.SimpleNamespace(total=64 * GIB, used=20 * GIB, free=44 * GIB)

    monkeypatch.setattr(bot_module, "read_battery_status", slow_battery)
    monkeypatch.setattr(bot_module, "read_meminfo", fake_meminfo)
    monkeypatch.setattr(bot_module, "read_disk_usage", fake_disk)
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 1) 첫 공개 요청 — 캐시가 비어 있어도 즉시 응답하고, 배터리 판독은 백그라운드 스레드가 맡는다
        t0 = time.perf_counter()
        resp = await client.get("/api/status")
        elapsed_public = time.perf_counter() - t0
        body = await resp.json()
        assert resp.status == 200
        assert elapsed_public < 0.5, elapsed_public
        assert body["low_battery_warning"] is False  # 아직 캐시 전 — 요청은 기다리지 않는다
        assert calls["battery"] == 1  # 백그라운드 스레드 1개만 판독 시작
        assert calls["meminfo"] == 0 and calls["disk"] == 0  # 공개 응답은 RAM·저장공간을 읽지 않는다

        # 2) 백그라운드 판독이 끝나면 다음 요청부터 캐시값이 보인다 (TTL 30초 동안 재판독 없음)
        gate.set()
        for _ in range(200):
            snap = web_dashboard.get_cached_hardware_snapshot(
                bot_module, keys=("battery",), trigger=False
            )
            if snap.get("battery") is not None:
                break
            await asyncio.sleep(0.01)
        assert snap["battery"]["capacity"] == 80
        t1 = time.perf_counter()
        resp2 = await client.get("/api/status")
        elapsed_second = time.perf_counter() - t1
        body2 = await resp2.json()
        assert elapsed_second < 0.5, elapsed_second
        assert body2["low_battery_warning"] is False  # 80% 충전 중
        assert calls["battery"] == 1  # 신선한 캐시라 다시 부르지 않는다

        # 3) 관리자 로그인 후 반복 요청 — 캐시된 배터리·RAM·저장공간으로 즉시 응답
        login = await do_login(client)
        assert login.status == 303
        t2 = time.perf_counter()
        first_admin = await (await client.get("/api/status")).json()
        elapsed_first_admin = time.perf_counter() - t2
        assert elapsed_first_admin < 0.5, elapsed_first_admin
        # RAM·저장공간 캐시는 이 첫 인증 요청에서 백그라운드로 채워진다 (인라인 판독 아님)
        assert calls["battery"] == 1
        assert calls["meminfo"] == 1 and calls["disk"] == 1
        for _ in range(200):
            snap = web_dashboard.get_cached_hardware_snapshot(
                bot_module, keys=("ram", "disk"), trigger=False
            )
            if snap.get("ram") is not None and snap.get("disk") is not None:
                break
            await asyncio.sleep(0.01)
        for _ in range(3):
            t3 = time.perf_counter()
            st_resp = await client.get("/api/status")
            elapsed = time.perf_counter() - t3
            payload = await st_resp.json()
            assert st_resp.status == 200
            assert elapsed < 0.5, elapsed
            assert payload["authenticated"] is True
            assert payload["battery"]["capacity"] == 80
            assert payload["battery"]["status"] == "charging"
            assert payload["battery"]["status_label"] == "충전 중"
            assert payload["ram"]["available"] is True
            assert payload["disk"]["available"] is True
            assert payload["low_battery_warning"] is False
        # 반복 요청에도 판독기는 한 번씩만 (모두 백그라운드 캐시 갱신)
        assert calls["battery"] == 1
        assert calls["meminfo"] == 1 and calls["disk"] == 1
        assert first_admin["ram"]["available"] is False  # 첫 인증 요청은 캐시 채우기 전 — 기다리지 않는다

    run_with_client(server, scenario)

    # 4) TTL 이 지나면 캐시는 백그라운드에서 비동기로 다시 갱신된다 (호출은 즉시 반환)
    web_dashboard.reset_hardware_cache()
    assert web_dashboard.HARDWARE_CACHE_TTL_SECONDS == 30.0
    now = 1000.0
    snap0 = web_dashboard.get_cached_hardware_snapshot(
        bot_module, keys=("battery",), now=now, trigger=False
    )
    assert snap0 == {"battery": None}
    assert web_dashboard.get_cached_hardware_snapshot(
        bot_module, keys=("battery",), now=now, trigger=False
    ) == {"battery": None}


# ---------------------------------------------------------------------------
# Bot UI 15.0 — 사이드바 탭별 한 줄 설명 · 초투명 유리 가독성 · Intel Arc GPU 100% 완전 제거
# ---------------------------------------------------------------------------
def test_dashboard_14_2_sidebar_feature_guide_contrast_and_gpu_traps():
    import esprima

    expected_desc = {
        "music": ("뮤직 대시보드", "검색 · 대기열 · 재생 제어"),
        "news": ("소식", "업데이트 내역 · 공지"),
        "status": ("상태", "72시간 가동률 · 핑"),
        "admin": ("관리 페이지", "배터리 · 재시작 · 권한"),
    }
    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.0", authenticated=auth, bot_name="리마인"
        )

        # 1) 사이드바 탭별 한 줄 설명 — 네 탭 라벨 아래 .nav-desc 문구 · .nav-text 세로 배치
        nav_html = page.split('<nav class="nav" aria-label="대시보드 탭">', 1)[1].split("</nav>", 1)[0]
        for tab, (label, desc) in expected_desc.items():
            btn = nav_html.split('data-tab="%s"' % tab, 1)[1].split("</button>", 1)[0]
            assert '<span class="nav-text">' in btn, tab
            assert label in btn, tab
            assert '<span class="nav-desc">%s</span>' % desc in btn, tab
        # 기존 빨간 점 마크업은 그대로 유지된다
        assert re.search(
            r'<span class="nav-label">소식<span class="red-dot nav-dot" id="news-dot"[^>]*hidden', page
        )
        assert re.search(
            r'<span class="nav-label">관리 페이지<span class="red-dot nav-dot" id="admin-update-dot"[^>]*hidden', page
        )
        # 모바일 하단 탭 바(.mtab)에는 한 줄 설명이 전혀 없다
        mtab_html = page.split('<nav class="mobile-tabbar" aria-label="모바일 탭">', 1)[1].split("</nav>", 1)[0]
        assert "nav-desc" not in mtab_html and "nav-text" not in mtab_html
        assert ".nav-btn .nav-text { display: flex; flex-direction: column;" in page
        nav_desc_rule = _css_rule(page, ".nav-desc")
        assert "font-size: 0.64rem;" in nav_desc_rule
        assert "text-overflow: ellipsis;" in nav_desc_rule
        assert ".nav-btn.active .nav-desc { color: rgba(255, 255, 255, 0.88); }" in page
        # ≤640px 에서는 한 줄 설명과 기능 안내가 명시적으로 숨겨진다
        assert "@media (max-width: 640px) {\n  .nav-desc, .side-guide { display: none; }\n}" in page

        # 2) "이 대시보드에서 할 수 있는 것" 접이식 기능 안내
        assert (
            '<button type="button" class="side-guide-btn" id="side-guide-btn" '
            'aria-expanded="false" aria-controls="side-guide-pop">' in page
        )
        assert "이 대시보드에서 할 수 있는 것" in page
        assert re.search(
            r'<div class="side-guide-pop" id="side-guide-pop" role="region" aria-label="이 대시보드에서 할 수 있는 것" hidden>',
            page,
        )
        guide_pop = page.split('id="side-guide-pop"', 1)[1].split("</div>", 1)[0]
        for word in ("뮤직", "소식", "상태", "관리", "노래 검색", "72시간 가동률"):
            assert word in guide_pop, word
        if auth:
            assert "봇 재시작" in guide_pop and "RAM" in guide_pop
        else:
            # 공개 화면에는 관리자 전용 하드웨어·제어 문구가 들어가지 않는다
            assert "서버 상태와 봇 제어" in guide_pop
            for hidden_word in ("RAM", "저장공간", "봇 재시작", "업데이트 허용 사용자"):
                assert hidden_word not in page, hidden_word
        assert ".side-guide { flex: 0 0 auto; }" in page
        assert "function setSideGuideOpen(open) {" in page
        assert 'var sideGuideBtn = $("side-guide-btn");' in page
        assert 'var sideGuidePop = $("side-guide-pop");' in page
        assert 'sideGuideBtn.setAttribute("aria-expanded", open ? "true" : "false");' in page
        guide_js = page.split("function setSideGuideOpen(open) {", 1)[1].split("\n  }", 1)[0]
        assert "sideGuidePop.hidden = !open;" in guide_js
        assert 'sideGuideBtn.classList.toggle("open", !!open);' in guide_js
        assert 'document.addEventListener("keydown", function (ev) {' in page
        assert 'ev.key === "Escape" && sideGuideBtn.getAttribute("aria-expanded") === "true"' in page

        # 3) 초투명 Liquid Glass 가독성 — 다크 고대비 + 부드러운 그림자 / 라이트는 무거운 그림자 없이
        assert (
            ".side-label, .nav-btn, .nav-item, .nav-desc, .brand-sub, .bot-sub, .side-account-sub, "
            ".sync, .side-foot, .side-guide-btn, .side-guide-pop {\n"
            "  text-shadow: 0 1px 6px rgba(0, 0, 0, 0.55);\n}"
        ) in page
        assert ".side-label { color: rgba(255, 255, 255, 0.94); }" in page
        assert ".nav-btn, .nav-item { color: rgba(255, 255, 255, 0.92); }" in page
        assert ".nav-desc { color: rgba(255, 255, 255, 0.82); }" in page
        assert ".brand-sub, .bot-sub, .side-account-sub { color: rgba(255, 255, 255, 0.86); }" in page
        assert ".side-foot { color: rgba(255, 255, 255, 0.90); }" in page
        # 실제 마크업에도 별칭 클래스가 붙어 규칙이 적용된다
        assert 'class="brand-sub bot-sub"' in page
        assert 'class="nav-btn nav-item active" data-tab="music"' in page
        # 라이트 모드 오버라이드 — text-shadow: none + 짙은 슬레이트
        light_shadow = page.split('[data-theme="light"] .side-label, [data-theme="light"] .nav-btn,', 1)[1].split("}", 1)[0]
        assert "text-shadow: none;" in light_shadow
        assert '[data-theme="light"] .side-label { color: #334155; }' in page
        assert '[data-theme="light"] .nav-desc { color: #475569; }' in page
        assert '[data-theme="light"] .side-foot { color: #1e293b; }' in page

        # 4) GPU 100% 트랩 제거 — 닫힌 backdrop-filter 는 none, 열렸을 때만 var(--glass-blur)
        modal = _css_rule(page, ".settings-modal")
        assert "backdrop-filter: none; -webkit-backdrop-filter: none;" in modal
        assert "visibility: hidden;" in modal
        assert "backdrop-filter: var(--glass-blur);" in _css_rule(page, ".settings-modal.open:not(.is-closing)")
        assert ".settings-modal.is-closing { pointer-events: none; }" in page
        assert ".settings-modal.is-closing { backdrop-filter: none; -webkit-backdrop-filter: none; }" in page
        search_panel = _css_rule(page, ".search-results-panel")
        assert "backdrop-filter: none; -webkit-backdrop-filter: none;" in search_panel
        assert "backdrop-filter: var(--glass-blur);" in _css_rule(
            page, ".search-results-panel:not([hidden]):not(.is-closing)"
        )
        assert len(re.findall(r"(?<!-webkit-)backdrop-filter: var\(--glass-blur\);", page)) == 2
        assert len(re.findall(r"-webkit-backdrop-filter: var\(--glass-blur\);", page)) == 2

        # 5) .ambient-layer — 고정(fixed) 레이어, transform: none · animation: none, filter·mix-blend-mode·will-change 없음
        ambient = _css_rule(page, ".ambient-layer")
        assert "position: fixed; inset: 0;" in ambient
        assert "transform: none; animation: none;" in ambient
        assert "transform: translateZ(0)" not in ambient
        assert "transform: translate3d" not in ambient
        assert "filter" not in ambient and "mix-blend-mode" not in ambient and "will-change" not in ambient
        assert "mix-blend-mode" not in page

        # 6) Bot UI 17.0: 저사양 lite 모드 제거 · 리퀴드 글래스 끄기(html[data-glass="off"])는 배경을 숨기지 않는다
        assert "data-perf" not in page
        assert 'html[data-glass="off"]' in page
        glass_off = page.split('/* ── Bot UI 17.0: 리퀴드 글래스 끄기 (html[data-glass="off"]) ──', 1)[1].split("/* 버튼·카드: 닿으면", 1)[0]
        assert ".ambient-bg" not in glass_off and ".ambient-layer" not in glass_off
        assert "mix-blend-mode" not in page

        # 7) 무한 펄스(searchPulse · pillPulse)는 실제로 보일 때만 — 숨김·닫힌 시트·유휴·저사양에서 정지
        pulse_guard = page.split("/* Bot UI 14.2: 무한 펄스는 실제로 보일 때만", 1)[1].split("}", 1)[0]
        assert ".search-results-panel[hidden] .search-live-status::before," in pulse_guard
        assert ".search-results-panel.is-closing .search-live-status::before," in pulse_guard
        assert ".now-pill[hidden]::before," in pulse_guard
        assert ".now-sheet:not(.open) .now-pill.loading::before," in pulse_guard
        assert 'html[data-idle="1"] .search-live-status::before,' in pulse_guard
        assert 'html[data-idle="1"] .now-pill.loading::before {' in pulse_guard
        assert "animation: none !important;" in pulse_guard
        assert 'html[data-perf="lite"]' not in page

        # 8) 진행률 막대 — transform: scaleX() 합성 전용 + 바뀐 값만 DOM 쓰기 (progressPaint 캐시)
        fill_rule = _css_rule(page, ".progress-fill")
        assert "width: 100%;" in fill_rule and "width: 0%;" not in fill_rule
        assert "transform: scaleX(0); transform-origin: left center;" in fill_rule
        mini_fill = page.split("  .mini-progress-fill {", 1)[1].split("}", 1)[0]
        assert "width: 100%;" in mini_fill and "transform: scaleX(0); transform-origin: left center;" in mini_fill
        assert 'var progressPaint = { pct: "", elapsed: null, total: null };' in page
        render_progress = page.split("function renderProgress() {", 1)[1].split("\n  }", 1)[0]
        assert 'var scale = "scaleX(" + (pct / 100).toFixed(4) + ")";' in render_progress
        assert "fill.style.transform = scale;" in render_progress
        assert "miniFill.style.transform = scale;" in render_progress
        assert "sheetFill.style.transform = scale;" in render_progress
        assert "fill.style.width" not in render_progress and "miniFill.style.width" not in render_progress
        assert "if (pctKey !== progressPaint.pct) {" in render_progress
        assert "if (elapsedText !== progressPaint.elapsed) {" in render_progress
        assert "if (totalText !== progressPaint.total) {" in render_progress
        assert "if (slider.max !== maxStr) { slider.max = maxStr; }" in render_progress
        assert "if (!dragging && slider.value !== valStr) { slider.value = valStr; }" in render_progress
        # progressTick 은 재생 중 · 뮤직 탭 · 표시 중일 때만 돈다
        tick = page.split("function progressTick() {", 1)[1].split("\n  }", 1)[0]
        assert "if (document.hidden) { return; }" in tick
        assert 'if (activeTab !== "music") { return; }' in tick
        assert "if (!progress.playing || !(progress.duration > 0)) { return; }" in tick

        # 9) 풀스크린 그라데이션 제거 — 대시보드·로그인 게이트 모두 radial-gradient 없음 · 라이트 body 단색
        assert "radial-gradient" not in page
        assert '[data-theme="light"] body { background: #eef2f8; }' in page
        assert '[data-theme="light"] .ambient-bg { background: #eef2f8; }' in page

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)

    # 10) 로그인 게이트 — 풀스크린 radial-gradient 제거 + 라이트 단색 배경
    gate = web_dashboard.render_login_gate_html("Bot UI 15.0", bot_name="리마인")
    assert "radial-gradient" not in gate
    gate_before = _css_rule(gate, ".login-gate::before")
    assert "background: var(--bg);" in gate_before
    assert '[data-theme="light"] body { background: #eef2f8; }' in gate
    assert "v15.0" in gate

    # 11) QuickJS 부팅 스모크 — 14.2 대시보드가 예외 0 으로 부팅하고 가이드 토글이 동작한다
    page = web_dashboard.render_dashboard_html("Bot UI 15.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.0"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
    }
    for storage in (None, {"botui_perf_mode": "lite"}, {"botui_theme": "light"}):
        ctx, errors = _run_dashboard_boot_in_quickjs(page, local_storage=storage, mock_responses=mock)
        assert errors == [], f"dashboard boot threw for storage={storage}: {errors}"
        assert ctx.eval("__text('version-badge')") == "v15.0"
        descs = ctx.eval(
            "Array.prototype.map.call(document.querySelectorAll('.nav-desc'), function (e) { return e.textContent; }).join('|')"
        )
        assert descs == "검색 · 대기열 · 재생 제어|싱크 가사 · 전체화면|업데이트 내역 · 공지|72시간 가동률 · 핑|배터리 · 재시작 · 권한"
        # 가이드는 처음엔 닫혀 있다 (hidden=true, aria-expanded=false)
        assert ctx.eval("__el('side-guide-pop').hidden") is True
        assert ctx.eval("__el('side-guide-btn').getAttribute('aria-expanded')") == "false"
        ctx.eval("__el('side-guide-btn').click()")
        assert ctx.eval("__el('side-guide-pop').hidden") is False
        assert ctx.eval("__el('side-guide-btn').getAttribute('aria-expanded')") == "true"
        assert ctx.eval("__el('side-guide-btn').classList.contains('open')") is True
        ctx.eval("__el('side-guide-btn').click()")
        assert ctx.eval("__el('side-guide-pop').hidden") is True
        assert ctx.eval("__el('side-guide-btn').getAttribute('aria-expanded')") == "false"


# ---------------------------------------------------------------------------
# Bot UI 15.0 — 갤럭시 Z 폴드 펼침 전용 UI (641~1024px) · PC/휴대폰 불변 · 탭 스크롤 초기화
# ---------------------------------------------------------------------------
def _indented_css_rule(css, selector):
    """미디어 쿼리 안에 두 칸 들여쓰기로 들어 있는 `  .selector { ... }` 본문을 꺼낸다."""
    m = re.search(r"(?m)^  " + re.escape(selector) + r"\s*\{([^}]*)\}", css, re.S)
    assert m, selector
    return m.group(1)


def test_dashboard_14_3_fold_dedicated_ui_and_tab_scroll_reset():
    import esprima

    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.0", authenticated=auth, bot_name="리마인"
        )

        # 1) 폴드 전용 블록은 딱 하나, 기존 태블릿(≤1024px) 블록 뒤 · 휴대폰(≤640px) 블록 앞에 온다
        assert page.count(fold_head) == 1
        tablet_pos = page.index("@media (max-width: 1024px) {")
        fold_pos = page.index(fold_head)
        phone_pos = page.index("@media (max-width: 640px) {")
        assert tablet_pos < fold_pos < phone_pos
        fold_css = page.split(fold_head, 1)[1].split("/* ── 휴대폰 (≤ 640px)", 1)[0]
        # 폴드에서도 사이드바·플레이어 바는 그대로 보인다 (원본 앰비언트 레이어 숨김은 폴드 블록 밖)
        assert ".sidebar { display: none" not in fold_css
        assert ".player-bar { display: none" not in fold_css
        # Bot UI 15.3: 폴드 기본은 64px 레일(--side-w: 64px) · 오른쪽 판은 항상 margin-left: 64px 고정
        assert "--side-w: 64px;" in fold_css
        assert ".main-col { margin-left: 64px; padding-bottom: 0;" in fold_css
        assert ".sidebar { padding: 10px 10px 72px 9px; gap: 6px; }" in fold_css

        # 2) One UI 내비게이션 알약 행 — 둥근 알약 · 40px 무채색 원형 아이콘 · 활성은 리퀴드 글래스 캡슐(#nav-glass-pill)
        nav_btn = _indented_css_rule(fold_css, ".sidebar .nav-btn")
        assert "padding: 0 0 0 2px;" in nav_btn
        assert "border-radius: 999px;" in nav_btn
        assert "font-size: 13.5px;" in nav_btn
        badge = _indented_css_rule(fold_css, ".sidebar .nav-btn svg")
        assert "width: 40px; height: 40px; flex: 0 0 40px;" in badge
        assert "border-radius: 50%; color: #f2f4f8; background: rgba(255,255,255,0.08);" in badge
        assert "stroke-width: 1.8;" in badge
        assert "#2f7cf6" not in fold_css and "#34c759" not in fold_css and "#0ea5a4" not in fold_css and "#ff9500" not in fold_css
        assert '.sidebar .nav-btn.active svg { color: #ffffff; background: transparent; }' in fold_css
        pill = _indented_css_rule(fold_css, ".sidebar .nav-glass-pill")
        assert "display: block;" in pill and "border-radius: 999px;" in pill
        assert "linear-gradient(135deg, rgba(255,255,255,0.24) 0%" in pill
        assert "inset 0 1px 0 rgba(255,255,255,0.55)" in pill
        assert "border: 1px solid rgba(255,255,255,0.28);" in pill
        active_nav = _indented_css_rule(fold_css, ".sidebar .nav-btn.active")
        assert "background: transparent;" in active_nav
        assert ".sidebar .nav-desc { display: none; }" in fold_css
        # 프로필 카드 + ⚙️ 설정
        side_foot = _indented_css_rule(fold_css, ".sidebar .side-foot")
        assert "order: 2;" in side_foot and "border-radius: 20px;" in side_foot
        settings_btn = _indented_css_rule(fold_css, ".sidebar .side-settings-btn")
        assert "border-radius: 14px;" in settings_btn

        # 3) 왼쪽 판 아래 떠 있는 검색 알약(42px) — 결과는 오른쪽 62% 판 위 둥근 카드(내비게이션을 가리지 않는다)
        search_shell = _indented_css_rule(fold_css, ".topbar .search-shell")
        assert "position: fixed;" in search_shell
        assert "left: 14px;" in search_shell and "bottom: calc(var(--player-h, 72px) + 14px);" in search_shell
        assert "width: calc(var(--side-w) - 28px);" in search_shell
        search_form = _indented_css_rule(fold_css, ".topbar .search-shell .search-form")
        assert "height: 42px;" in search_form and "border-radius: 999px;" in search_form
        results = _indented_css_rule(fold_css, ".topbar .search-shell .search-results-panel")
        assert "position: fixed;" in results
        assert "left: calc(var(--side-w) + 16px); right: 16px;" in results
        assert "border-radius: 20px;" in results
        topbar = _indented_css_rule(fold_css, ".topbar")
        assert "justify-content: flex-end;" in topbar
        assert "background: transparent;" in topbar and "box-shadow: none;" in topbar
        voice_select = _indented_css_rule(fold_css, ".voice-controls .select")
        assert "width: clamp(108px, 17vw, 168px); min-width: 0; max-width: 168px;" in voice_select
        voice_btn = _indented_css_rule(fold_css, ".voice-controls .btn-ghost")
        assert "height: 34px;" in voice_btn

        # 4) 오른쪽 62% 콘텐츠 — 균형 잡힌 둥근 카드 · 하단 스크롤 여백 · 폴드 뮤직 탭 한 화면 맞춤
        content = _indented_css_rule(fold_css, ".content")
        assert "padding: 10px 16px calc(var(--player-h, 72px) + 28px); gap: 14px;" in content
        assert "scroll-padding-bottom: calc(var(--player-h, 72px) + 28px);" in content
        card = _indented_css_rule(fold_css, ".content .card")
        assert "padding: 14px 16px; border-radius: 22px;" in card
        queue = _indented_css_rule(fold_css, 'html[data-lyrics="1"][data-tab="music"] #panel-music #queue-card')
        assert "max-height: 30%;" in queue
        fold_lyrics = _indented_css_rule(fold_css, 'html[data-lyrics="1"][data-tab="music"] #panel-music .lyrics-card')
        assert "flex: 1 1 auto; min-height: 0;" in fold_lyrics
        assert 'html[data-lyrics="1"][data-tab="music"] .content {' in fold_css
        assert "height: calc(100dvh - var(--player-h, 72px) - 58px);" in fold_css

        # 5) 관리 페이지 통계 2×2 그리드 — '여유 169.4 GB' · '12/27 00:22:52' 이 3줄로 찢어지지 않는다
        grid = _indented_css_rule(fold_css, ".content .stat-grid")
        assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in grid
        assert "gap: 10px;" in grid
        stat_card = _indented_css_rule(fold_css, ".content .stat-card")
        assert "padding: 11px 12px; border-radius: 16px;" in stat_card
        big = _indented_css_rule(fold_css, ".content .stat-card .big")
        assert "font-size: clamp(17px, 2.4vw, 21px);" in big
        assert "line-height: 1.25;" in big

        # 6) 컴팩트 폴드 플레이어 바 — Bot UI 16.0: 오른쪽 여백 16px · 음량 슬라이더 56px(늘어나지 않고 줄어들 수 있음)
        player = _indented_css_rule(fold_css, ".player-bar")
        assert "grid-template-columns: minmax(0, 1fr) minmax(250px, 1.45fr) minmax(0, 0.85fr);" in player
        assert "gap: 8px; padding: 5px 16px 7px 10px;" in player
        assert '.pb-right input[type="range"] { width: 56px; min-width: 0; flex: 0 1 56px; }' in fold_css
        assert ".pb-icon { width: 27px; height: 27px; }" in fold_css
        assert ".play-btn { width: 31px; height: 31px; flex-basis: 31px; }" in fold_css

        # 6-b) 라이트 모드 · 저사양 모드 대응 + 그라데이션(--glass-sheen) 없음 (글래스 캡슐의 은은한 쉰 그라데이션만 예외)
        assert '[data-theme="light"] .content .card {' in fold_css
        assert '[data-theme="light"] .sidebar .nav-btn.active { background: transparent; color: #0f172a; }' in fold_css
        assert "glass-sheen" not in fold_css
        light_pill = _indented_css_rule(fold_css, '[data-theme="light"] .sidebar .nav-glass-pill')
        assert "linear-gradient" in light_pill
        assert "linear-gradient" not in fold_css.replace(pill, "").replace(light_pill, "")

        # 7) PC(≥1025px) · 휴대폰(≤640px) 레이아웃은 그대로 — 폴드 규칙이 새어 나가지 않는다
        desktop = page.split("@media (min-width: 1025px) {", 1)[1].split(
            "@media (min-width: 1025px) and (max-width: 1360px)", 1
        )[0]
        assert "grid-template-columns: minmax(0, 1fr) min(520px, calc(100vw - var(--side-w) - 596px)) minmax(0, 1fr);" in desktop
        assert "max(240px, 38%)" not in desktop
        assert "repeat(2, minmax(0, 1fr))" not in desktop
        assert "minmax(250px, 1.45fr)" not in desktop
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split(
            "/* ── Bot UI 12.0: 소식 탭", 1
        )[0]
        assert ".main-col { margin-left: 0; padding-bottom: calc(200px + env(safe-area-inset-bottom, 0px)); }" in mobile
        assert ".player-bar { display: none; }" in mobile
        assert "max(240px, 38%)" not in mobile
        assert "minmax(250px, 1.45fr)" not in mobile
        assert "calc(var(--player-h, 72px) + 48px)" not in page
        # 폴드 전용 값들은 폴드 블록 바깥 페이지 전체에서 딱 한 번씩만 나온다
        assert page.count("padding: 10px 16px calc(var(--player-h, 72px) + 28px);") == 1
        assert "padding: 10px 16px calc(var(--player-h, 72px) + 28px);" not in mobile
        assert page.count("minmax(250px, 1.45fr)") == 1
        # Bot UI 15.1: 바깥 앱 셸 고정은 >640px 미디어 안에만 — 오른쪽 콘텐츠 판만 독립 스크롤
        shell_lock = "@media (min-width: 641px) {\n  html, body { height: 100%; overflow: hidden; }"
        assert shell_lock in page
        assert shell_lock not in mobile
        assert "  .content { flex: 1 1 auto; min-height: 0; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; -webkit-overflow-scrolling: touch; }" in page

        # 8) activateTab() 이 탭을 바꿀 때마다 스크롤을 맨 위로 되돌린다 (모든 화면 폭에서 안전)
        activate = page.split("function activateTab(name) {", 1)[1].split("\n  }", 1)[0]
        assert 'window.scrollTo({ top: 0, left: 0, behavior: "auto" });' in activate
        assert "window.scrollTo(0, 0);" in activate
        assert "document.scrollingElement" in activate
        assert "document.querySelector(\".main-col\")" in activate
        assert "document.querySelector(\".content\")" in activate
        assert "mainScroll.scrollTop = 0;" in activate
        assert "contentScroll.scrollTop = 0;" in activate
        assert "document.scrollingElement.scrollTop = 0;" in activate

        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)

    # 9) QuickJS 부팅 스모크 — 예외 0 으로 부팅하고, 스크롤을 내린 채 탭을 바꾸면 맨 위로 초기화된다
    page = web_dashboard.render_dashboard_html("Bot UI 15.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.0"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock)
    assert errors == [], f"dashboard boot threw: {errors}"
    assert ctx.eval("__text('version-badge')") == "v15.0"
    ctx.eval(
        "window.__scrollCalls.length = 0;"
        "document.scrollingElement.scrollTop = 480;"
        "document.querySelector('.main-col').scrollTop = 480;"
        "document.querySelector('.content').scrollTop = 120;"
    )
    ctx.eval("document.querySelector('.nav-btn[data-tab=\"news\"]').click();")
    assert ctx.eval("document.querySelector('[data-panel=\"news\"]').hidden") is False
    assert ctx.eval("document.querySelector('[data-panel=\"music\"]').hidden") is True
    assert ctx.eval("window.__scrollCalls.length") >= 1
    assert ctx.eval("window.__scrollCalls[window.__scrollCalls.length - 1]") == 0
    assert ctx.eval("document.scrollingElement.scrollTop") == 0
    assert ctx.eval("document.querySelector('.main-col').scrollTop") == 0
    assert ctx.eval("document.querySelector('.content').scrollTop") == 0
    # 모바일 하단 탭 바(.mtab)로 바꿔도 같은 초기화가 돈다
    ctx.eval(
        "window.__scrollCalls.length = 0;"
        "document.scrollingElement.scrollTop = 300;"
    )
    ctx.eval("document.querySelector('.mtab[data-tab=\"status\"]').click();")
    assert ctx.eval("document.querySelector('[data-panel=\"status\"]').hidden") is False
    assert ctx.eval("window.__scrollCalls[window.__scrollCalls.length - 1]") == 0
    assert ctx.eval("document.scrollingElement.scrollTop") == 0


# ---------------------------------------------------------------------------
# Bot UI 15.0 — 삼성 뮤직풍 크로스페이드 슬라이더 · API · QuickJS 부팅 스모크
# ---------------------------------------------------------------------------
def test_dashboard_14_4_crossfade_slider_api_and_boot_smoke(tmp_path):
    import esprima

    # 1) 설정 모달에 크로스페이드 슬라이더(0~10초 · 기본 3초 · 끔/초 라벨)가 있다
    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.0", authenticated=auth, bot_name="리마인"
        )
        assert 'id="crossfade-section"' in page
        assert "🎧 크로스페이드 (곡 간 전환)" in page
        assert (
            'id="crossfade-slider" min="0" max="10" step="1" value="3" aria-label="크로스페이드 (곡 간 전환)"'
            in page
        )
        assert 'id="crossfade-value">3초</span>' in page
        assert 'return value <= 0 ? "끔" : value + "초";' in page
        assert 'function syncCrossfadeFromServer(seconds) {' in page
        assert "syncCrossfadeFromServer(data.crossfade_seconds);" in page
        assert 'action: "crossfade", seconds: value' in page
        assert 'var CROSSFADE_DEFAULT = 3;' in page
        assert 'var CROSSFADE_MAX = 10;' in page
        # Bot UI 17.0: 저사양 lite 규칙은 사라지고 리퀴드 글래스 끄기 규칙이 남아 있다 · 폴드 전용 규칙 그대로
        assert 'html[data-perf="lite"]' not in page
        assert 'html[data-glass="off"]' in page
        assert "@media (min-width: 641px) and (max-width: 1024px) {" in page
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)

    # 2) API — GET /api/status 공개 필드 + POST /api/action crossfade(0~10 보정 · guild_id 없이도 허용)
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        data = await (await client.get("/api/status")).json()
        assert data["crossfade_seconds"] == 3  # 기본값 3초

        resp = await client.post("/api/action", json={"action": "crossfade", "seconds": 7})
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True
        assert body["action"] == "crossfade"
        assert body["crossfade_seconds"] == 7
        assert body["crossfade_label"] == "7초"
        assert "7초" in body["message"]
        assert bot.crossfade_seconds == 7
        assert body["status"]["crossfade_seconds"] == 7

        # 상태에도 반영된다
        data = await (await client.get("/api/status")).json()
        assert data["crossfade_seconds"] == 7

        # 범위 밖은 0~10 으로 보정한다
        clamped_hi = await client.post(
            "/api/action",
            json={"action": "crossfade", "guild_id": str(guild.id), "seconds": 99},
        )
        assert clamped_hi.status == 200
        assert (await clamped_hi.json())["crossfade_seconds"] == 10
        assert bot.crossfade_seconds == 10

        off = await client.post("/api/action", json={"action": "crossfade", "seconds": 0})
        assert off.status == 200
        off_body = await off.json()
        assert off_body["crossfade_seconds"] == 0
        assert off_body["crossfade_label"] == "끔"
        assert "끔" in off_body["message"]
        assert bot.crossfade_seconds == 0

        # 숫자가 아니면 400
        for bad in ("loud", True, None):
            bad_resp = await client.post(
                "/api/action", json={"action": "crossfade", "seconds": bad}
            )
            assert bad_resp.status == 400, bad
            assert "0~10" in (await bad_resp.json())["error"]

    run_with_client(server, scenario)

    # 3) QuickJS 부팅 스모크 — 서버 crossfade_seconds 와 슬라이더·라벨이 동기화되고
    #    드래그를 끝내면 POST /api/action {action:"crossfade", seconds} 를 보낸다
    page = web_dashboard.render_dashboard_html(
        "Bot UI 15.0", authenticated=True, bot_name="리마인"
    )
    payload = {**_smoke_status_payload("Bot UI 15.0"), "crossfade_seconds": 7}
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
        "/api/action": {
            "ok": True,
            "action": "crossfade",
            "crossfade_seconds": 4,
            "message": "🎧 크로스페이드를 4초로 설정했어요.",
        },
    }
    for storage in (None, {"botui_perf_mode": "lite"}):
        ctx, errors = _run_dashboard_boot_in_quickjs(
            page, local_storage=storage, mock_responses=mock
        )
        assert errors == [], f"dashboard boot threw for storage={storage}: {errors}"
        assert ctx.eval("__el('crossfade-slider').value") == "7"
        assert ctx.eval("__text('crossfade-value')") == "7초"

    # 슬라이더를 4초로 끌었다가 놓으면 액션을 보낸다
    ctx.eval(
        "window.__origFetch = fetch; window.__fetchBodies = [];"
        "fetch = function (url, opts) {"
        "  window.__fetchBodies.push({ url: String(url), body: (opts && opts.body) ? String(opts.body) : '' });"
        "  return window.__origFetch(url, opts);"
        "};"
    )
    ctx.eval(
        "__el('crossfade-slider').value = '4';"
        "__el('crossfade-slider').dispatchEvent({ type: 'input', target: __el('crossfade-slider') });"
    )
    assert ctx.eval("__text('crossfade-value')") == "4초"
    ctx.eval(
        "__el('crossfade-slider').dispatchEvent({ type: 'change', target: __el('crossfade-slider') });"
    )
    for _ in range(120):
        try:
            ran = ctx.execute_pending_job()
        except Exception as exc:  # pragma: no cover - 실패 진단용
            raise AssertionError(f"pending job error: {exc}")
        if not ran:
            break
    bodies = json.loads(ctx.eval("JSON.stringify(window.__fetchBodies || [])"))
    crossfade_calls = [
        item
        for item in bodies
        if item["url"].split("?")[0] == "/api/action" and '"action":"crossfade"' in item["body"]
    ]
    assert crossfade_calls, bodies
    sent = json.loads(crossfade_calls[-1]["body"])
    assert sent["action"] == "crossfade"
    assert sent["seconds"] == 4
    assert sent.get("guild_id") == "1"
    assert "🎧 크로스페이드: 4초" in (ctx.eval("__text('toast')") or "")

    # 서버가 0초(끔)를 내려 주면 라벨이 '끔' 로 표시된다
    payload_off = {**payload, "crossfade_seconds": 0}
    ctx_off, errors_off = _run_dashboard_boot_in_quickjs(
        page,
        mock_responses={
            "/api/status": payload_off,
            "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
        },
    )
    assert errors_off == []
    assert ctx_off.eval("__el('crossfade-slider').value") == "0"
    assert ctx_off.eval("__text('crossfade-value')") == "끔"


# ---------------------------------------------------------------------------
# Bot UI 15.0 — 실시간 싱크 가사 (LRCLIB · 무료 · API 키 없음) · GPU 다이어트
# ---------------------------------------------------------------------------
def test_lyrics_lrc_parser_timestamps_metadata_word_tags_and_sorting():
    # 기본: [01:23.45] hello → { time: 83.45, text: "hello" }
    assert web_dashboard.parse_lrc("[01:23.45] hello") == [{"time": 83.45, "text": "hello"}]
    # 잘못된 입력은 조용히 빈 목록
    assert web_dashboard.parse_lrc(None) == []
    assert web_dashboard.parse_lrc("") == []
    assert web_dashboard.parse_lrc(123) == []

    lrc = "\n".join([
        "[ar:IU]",
        "[ti:밤편지]",
        "[offset:250]",
        "[00:06] 소수 없음",
        "[00:03.5] 한 글자 소수",
        "[00:04.45] 두 글자 소수",
        "[00:05.456] 세 글자 소수",
        "[00:20.00][00:10.00]<00:10.50>여러 타임스탬프 <00:11.00>줄",
        "[00:15.00]   ",
        "타임스탬프 없는 줄은 무시",
    ])
    lines = web_dashboard.parse_lrc(lrc)
    assert lines == [
        {"time": 3.75, "text": "한 글자 소수"},
        {"time": 4.7, "text": "두 글자 소수"},
        {"time": 5.706, "text": "세 글자 소수"},
        {"time": 6.25, "text": "소수 없음"},
        {"time": 10.25, "text": "여러 타임스탬프 줄"},
        {"time": 20.25, "text": "여러 타임스탬프 줄"},
    ]
    # 같은 시각이면 원래 순서 유지 · 시간은 오름차순
    times = [line["time"] for line in lines]
    assert times == sorted(times)
    # CRLF · BOM 도 안전
    assert web_dashboard.parse_lrc("\ufeff[00:02.00] 반가워요\r\n") == [
        {"time": 2.0, "text": "반가워요"}
    ]


def test_lyrics_youtube_title_cleaner_and_query_parser():
    # 브리프 예시: [MV] 아티스트 - 곡명 (가사/독음/해석) → 깨끗한 검색어
    assert (
        web_dashboard.clean_youtube_title("[MV] 아티스트 - 곡명 (가사/독음/해석)")
        == "아티스트 - 곡명"
    )
    assert web_dashboard.parse_lyrics_query("[MV] 아티스트 - 곡명 (가사/독음/해석)") == (
        "곡명",
        "아티스트",
    )
    # 자주 붙는 유튜브 잡음 태그들
    assert web_dashboard.clean_youtube_title("IU - Good Day (Official Video) [4K]") == "IU - Good Day"
    assert web_dashboard.clean_youtube_title("아이유 - 밤편지 (Official Audio)") == "아이유 - 밤편지"
    assert web_dashboard.clean_youtube_title("Song Title (feat. Someone) [Lyrics]") == "Song Title"
    assert web_dashboard.clean_youtube_title("Song Title feat. Someone") == "Song Title"
    assert web_dashboard.clean_youtube_title("곡명 (Color Coded Lyrics) [1080p]") == "곡명"
    assert web_dashboard.clean_youtube_title("곡명 (Dance Practice) (Live)") == "곡명"
    # 아티스트가 제목 안에 있으면 그걸 우선, 없으면 업로더에서 채널 접미사만 정리
    assert web_dashboard.parse_lyrics_query("IU - Good Day", "1theK (원더케이)") == ("Good Day", "IU")
    assert web_dashboard.parse_lyrics_query("밤편지", "IU Official") == ("밤편지", "IU")
    assert web_dashboard.parse_lyrics_query("밤편지", "IU - Topic") == ("밤편지", "IU")
    assert web_dashboard.parse_lyrics_query("", "IU") == ("", "")
    assert web_dashboard.parse_lyrics_query("   ", "IU") == ("", "")
    # 아티스트 매칭 (다른 아티스트의 같은 제목은 거른다)
    assert web_dashboard._lyrics_artist_matches("아이유", "IU (아이유)") is True
    assert web_dashboard._lyrics_artist_matches("IU", "IU (아이유)") is True
    assert web_dashboard._lyrics_artist_matches("아이유", "이승환") is False


def test_lyrics_cache_lru_ttl_negative_and_clear(tmp_path):
    cache = web_dashboard.LyricsCache(max_entries=3)
    payload = {
        "ok": True,
        "found": True,
        "synced": True,
        "lines": [{"time": 1.0, "text": "a"}],
        "plain": "a",
        "source": "lrclib",
    }
    cache.put("k1", payload, 100, now=0.0)
    cache.put("k2", payload, 100, now=0.0)
    cache.put("k3", payload, 100, now=0.0)
    # k1 을 읽으면 최근 사용으로 올라가고 k2 가 가장 오래된 항목이 된다
    assert cache.get("k1", now=10.0) is not None
    cache.put("k4", payload, 100, now=10.0)
    assert len(cache) == 3
    assert cache.get("k2", now=11.0) is None
    assert cache.get("k1", now=11.0) is not None
    # 캐시는 복사본을 돌려줘 밖에서 바꿔도 원본이 변하지 않는다
    got = cache.get("k1", now=11.0)
    got["lines"][0]["text"] = "mutated"
    assert cache.get("k1", now=11.0)["lines"][0]["text"] == "a"
    # TTL: 못 찾은 곡(부정 캐시)은 30분, 찾은 가사는 6시간
    assert web_dashboard.LYRICS_NEGATIVE_CACHE_TTL_SECONDS == 30 * 60
    assert web_dashboard.LYRICS_CACHE_TTL_SECONDS == 6 * 60 * 60
    missing = web_dashboard._empty_lyrics_result()
    cache.put("miss", missing, web_dashboard.LYRICS_NEGATIVE_CACHE_TTL_SECONDS, now=0.0)
    assert cache.get("miss", now=1799.0) is not None
    assert cache.get("miss", now=1800.0) is None   # 30분이 지나면 다시 물어본다
    cache.clear()
    assert len(cache) == 0
    # 전역 캐시: 상한 60곡 · clear_lyrics_cache()
    assert web_dashboard.LYRICS_CACHE_MAX_ENTRIES == 60
    web_dashboard.clear_lyrics_cache()
    assert web_dashboard.lyrics_cache_size() == 0
    for i in range(65):
        web_dashboard._LYRICS_CACHE.put(
            f"t{i}|a|0", payload, web_dashboard.LYRICS_CACHE_TTL_SECONDS, now=float(i)
        )
    assert web_dashboard.lyrics_cache_size() == 60
    assert web_dashboard._LYRICS_CACHE.get("t0|a|0", now=1000.0) is None   # 가장 오래된 것 축출
    assert web_dashboard._LYRICS_CACHE.get("t64|a|0", now=1000.0) is not None
    web_dashboard.clear_lyrics_cache()
    assert web_dashboard.lyrics_cache_size() == 0


def test_dashboard_15_0_lyrics_api_mocked_multisource_fallback_and_caching(tmp_path, monkeypatch):
    web_dashboard.clear_lyrics_cache()
    calls = []
    fallback_calls = []

    async def fake_lrclib(url, params):
        calls.append((url, dict(params)))
        track = params.get("track_name") or ""
        if url == web_dashboard.LYRICS_API_GET_URL:
            if track == "밤편지" and params.get("artist_name") == "IU":
                return {
                    "trackName": "밤편지",
                    "artistName": "IU (아이유)",
                    "duration": 283.0,
                    "syncedLyrics": "[00:01.00] 첫 줄\n[00:03.50] 둘째 줄\n[00:10.25] 셋째 줄",
                    "plainLyrics": "첫 줄\n둘째 줄\n셋째 줄",
                }
            return None
        if url == web_dashboard.LYRICS_API_SEARCH_URL:
            if params.get("q") == "폭주 가수":
                raise asyncio.TimeoutError()
            if track == "없는곡":
                return []
            if track == "좋은날":
                # 다른 아티스트(이승환)의 같은 제목 곡만 검색된다 — 아티스트가 다르면 버린다
                return [{
                    "trackName": "좋은날", "artistName": "이승환", "duration": 249.0,
                    "syncedLyrics": "[00:01.00] 다른 곡", "plainLyrics": "다른 곡",
                }]
            if track == "일반가사곡":
                return [{
                    "trackName": "일반가사곡", "artistName": "가수", "duration": 200.0,
                    "syncedLyrics": None, "plainLyrics": "가사 한 줄\n가사 두 줄",
                }]
            return []
        return None

    async def fake_netease(url, params=None):
        fallback_calls.append(("netease", url, dict(params or {})))
        return None

    async def fake_qq(url, params=None):
        fallback_calls.append(("qq", url, dict(params or {})))
        return None

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_netease_get_json", fake_netease)
    monkeypatch.setattr(web_dashboard, "_qq_get_json", fake_qq)

    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 1) 성공(싱크 LRC) — /api/get 정확 매칭 · 줄 타임스탬프 파싱 · 공개(로그인 불필요)
        resp = await client.get(
            "/api/lyrics",
            params={"title": "IU - 밤편지 (Official Video)", "artist": "IU Official", "duration": "283"},
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True and body["found"] is True and body["synced"] is True
        assert body["source"] == "lrclib"
        assert body["lines"] == [
            {"time": 1.0, "text": "첫 줄"},
            {"time": 3.5, "text": "둘째 줄"},
            {"time": 10.25, "text": "셋째 줄"},
        ]
        assert body["plain"] == "첫 줄\n둘째 줄\n셋째 줄"
        assert len(calls) == 1
        assert calls[0][0] == web_dashboard.LYRICS_API_GET_URL
        assert calls[0][1] == {"track_name": "밤편지", "artist_name": "IU", "duration": 283}
        # Bot UI 16.6: LRCLIB · NetEase · QQ 를 병렬로 부르되, LRCLIB 이 먼저/가장 좋은 후보를 주면 source 는 lrclib
        assert body["source"] == "lrclib"
        # LRCLIB 이 ±6초 이내 싱크를 찾았으므로 LRCLIB 검색을 더 부르지는 않는다 (호출 1번 그대로)
        assert len(calls) == 1

        # 2) 같은 곡 두 번째 요청은 메모리 캐시에서 즉시 돌아온다 (lrclib.net 재호출 0)
        resp2 = await client.get(
            "/api/lyrics",
            params={"title": "IU - 밤편지", "artist": "IU", "duration": "283.4"},
        )
        assert resp2.status == 200
        assert await resp2.json() == body
        assert len(calls) == 1

        # 3) 못 찾음 — LRCLIB 빈 결과 → NetEase → QQ 까지 차례로 시도 → { ok: True, found: False }
        before = len(calls)
        resp3 = await client.get(
            "/api/lyrics", params={"title": "없는곡", "artist": "가수", "duration": "100"}
        )
        assert resp3.status == 200
        miss = await resp3.json()
        assert miss == {
            "ok": True, "found": False, "synced": False, "lines": [], "plain": "", "source": "lrclib",
        }
        assert len(calls) > before
        assert any(url == web_dashboard.LYRICS_API_SEARCH_URL for url, _ in calls[before:])
        assert any(src == "netease" for src, _, _ in fallback_calls)
        assert any(src == "qq" for src, _, _ in fallback_calls)
        netease_search = [
            params for src, url, params in fallback_calls
            if src == "netease" and url == web_dashboard.LYRICS_NETEASE_SEARCH_URL
        ]
        qq_search = [
            params for src, url, params in fallback_calls
            if src == "qq" and url == web_dashboard.LYRICS_QQ_SEARCH_URL
        ]
        assert any(p.get("s") == "가수 없는곡" for p in netease_search)
        assert any(p.get("w") == "가수 없는곡" for p in qq_search)
        # 부정 캐시 — 같은 곡을 다시 물어도 어떤 가사 서버도 또 부르지 않는다
        calls_after_miss = len(calls)
        fallback_after_miss = len(fallback_calls)
        resp4 = await client.get(
            "/api/lyrics", params={"title": "없는곡", "artist": "가수", "duration": "100"}
        )
        assert (await resp4.json())["found"] is False
        assert len(calls) == calls_after_miss
        assert len(fallback_calls) == fallback_after_miss

        # 4) 일반 가사만 있는 곡 — synced False · plain 텍스트
        resp5 = await client.get(
            "/api/lyrics", params={"title": "일반가사곡", "artist": "가수", "duration": "200"}
        )
        plain_body = await resp5.json()
        assert plain_body["ok"] is True and plain_body["found"] is True
        assert plain_body["synced"] is False and plain_body["lines"] == []
        assert plain_body["plain"] == "가사 한 줄\n가사 두 줄"

        # 5) 아티스트가 다른 검색 결과는 버린다 (아이유의 '좋은날' 자리에 이승환 가사를 주지 않음)
        resp6 = await client.get(
            "/api/lyrics", params={"title": "아이유 - 좋은날", "artist": "아이유", "duration": "230"}
        )
        mismatch = await resp6.json()
        assert mismatch["ok"] is True and mismatch["found"] is False

        # 6) 타임아웃·네트워크 오류에도 500 없이 { ok: True, found: False } 로 끝난다
        resp7 = await client.get(
            "/api/lyrics", params={"title": "폭주곡", "artist": "폭주 가수", "duration": "120"}
        )
        assert resp7.status == 200
        timeout_body = await resp7.json()
        assert timeout_body["ok"] is True and timeout_body["found"] is False
        assert timeout_body["lines"] == []

        # 7) 제목이 없으면 400
        resp8 = await client.get("/api/lyrics")
        assert resp8.status == 400
        err = await resp8.json()
        assert err["ok"] is False and "제목" in err["error"]

    run_with_client(server, scenario)

    # 캐시에 쌓였고 clear_lyrics_cache() 로 비워진다
    assert web_dashboard.lyrics_cache_size() >= 1
    web_dashboard.clear_lyrics_cache()
    assert web_dashboard.lyrics_cache_size() == 0


def test_dashboard_14_5_gpu_diet_glass_sheen_removed_and_lite_background_image_none():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.0", authenticated=auth, bot_name="리마인"
        )
        style = page.split("<style>", 1)[1].split("</style>", 1)[0]
        # 1) --glass-sheen 토큰은 다크·라이트 모두 none, CSS 어디에도 그라데이션 레이어로 쓰지 않는다
        root_block = style.split(":root {", 1)[1].split("}", 1)[0]
        assert "--glass-sheen: none;" in root_block
        light_block = style.split('[data-theme="light"] {', 1)[1].split("}", 1)[0]
        assert "--glass-sheen: none;" in light_block
        assert "var(--glass-sheen)" not in page
        assert "linear-gradient(135deg, rgba(255,255,255,0.12) 0%, rgba(255,255,255,0.035) 44%" not in page
        # 2) 표면은 반투명 단색(rgba) + 테두리·림 하이라이트만 — 카드/사이드바/상단바/플레이어 바에 그라데이션 없음
        card = _css_rule(page, ".card")
        assert "background: var(--surface-card);" in card
        assert "linear-gradient" not in card
        assert "border: 1px solid var(--glass-edge);" in card
        for sel in (".sidebar", ".topbar", ".player-bar", ".stat-card", ".status-page", ".news-list", ".news-detail", ".settings-modal"):
            rule = _css_rule(page, sel)
            assert "linear-gradient" not in rule, sel
            assert "var(--glass-sheen)" not in rule, sel
            assert "border" in rule, sel
        # 3) Bot UI 17.0: 저사양 lite 모드 제거 — 리퀴드 글래스 끄기(html[data-glass="off"])는 유리 블러·광택만 끄고
        #    앰비언트 배경은 그대로 둔다 (표면을 불투명 단색으로 덮거나 배경 레이어를 숨기지 않는다)
        assert "data-perf" not in page
        glass_off = page.split('/* ── Bot UI 17.0: 리퀴드 글래스 끄기 (html[data-glass="off"]) ──', 1)[1].split("/* 버튼·카드: 닿으면", 1)[0]
        assert "background-image: none !important;" in glass_off
        assert "backdrop-filter: none !important" in glass_off
        for sel in (".card", ".stat-card", ".sidebar", ".topbar", ".player-bar", ".settings-modal", ".search-results-panel"):
            assert f'html[data-glass="off"] {sel}' in glass_off or f'html[data-glass="off"] {sel},' in glass_off, sel
        assert ".ambient-bg" not in glass_off and ".ambient-layer" not in glass_off and ".ambient-scrim" not in glass_off
        # 일반 모드의 contain: layout paint 격리는 그대로 유지
        for sel in (".sidebar", ".player-bar"):
            assert "contain: layout paint;" in _css_rule(page, sel), sel
        # 6) 가사 패널 마크업 · PC/폴드 카드 · 휴대폰 바텀 시트 규칙
        assert 'id="lyrics-toggle-btn"' in page
        assert 'id="lyrics-panel"' in page
        assert 'id="lyrics-backdrop"' in page
        assert "이 곡의 가사를 찾지 못했어요." in page
        assert 'html[data-lyrics="1"] #panel-music { animation: none !important; transform: none !important; }' in page
        assert ".lyrics-card {\n    position: fixed; left: 0; right: 0; bottom: 0; z-index: 61;" in page
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)


def test_lyrics_youtube_title_cleaner_korean_new_release_tags_emojis_and_colon_prefix():
    # 브리프·실기기 스크린샷: `이찬혁 - 멸종위기사랑 (가사 \I Lyrics)` → 깨끗한 아티스트-곡명
    assert (
        web_dashboard.clean_youtube_title(r"이찬혁 - 멸종위기사랑 (가사 \I Lyrics)")
        == "이찬혁 - 멸종위기사랑"
    )
    assert web_dashboard.clean_youtube_title("이찬혁 - 멸종위기사랑 (가사 | Lyrics)") == "이찬혁 - 멸종위기사랑"
    assert web_dashboard.clean_youtube_title("이찬혁 - 멸종위기사랑 (가사/Lyrics)") == "이찬혁 - 멸종위기사랑"
    assert web_dashboard.clean_youtube_title("이찬혁 - 멸종위기사랑 [가사/번역]") == "이찬혁 - 멸종위기사랑"
    # 앞뒤 장식 이모지 · `:` 앞 홍보 문구 · M/V 표기도 걷어낸다
    assert web_dashboard.clean_youtube_title("🎵 이찬혁 - 멸종위기사랑 (가사 | Lyrics) 🔥") == "이찬혁 - 멸종위기사랑"
    assert web_dashboard.clean_youtube_title("Official MV : 이찬혁 - 멸종위기사랑") == "이찬혁 - 멸종위기사랑"
    assert web_dashboard.clean_youtube_title("[M/V] 이찬혁 - 멸종위기사랑") == "이찬혁 - 멸종위기사랑"
    # 아티스트 이름에 붙은 콜론은 홍보 문구가 아니면 그대로 둔다
    assert web_dashboard.clean_youtube_title("BTS : Dynamite") == "BTS : Dynamite"
    # 검색 질의: 업로더가 `슬라+` 여도 제목 안 아티스트 `이찬혁` 을 우선한다
    assert web_dashboard.parse_lyrics_query(r"이찬혁 - 멸종위기사랑 (가사 \I Lyrics)", "슬라+") == (
        "멸종위기사랑",
        "이찬혁",
    )


def test_lyrics_multisource_fallback_netease_qq_strict_matching_and_timeouts(monkeypatch):
    web_dashboard.clear_lyrics_cache()
    netease_calls = []
    qq_calls = []

    async def no_lrclib(url, params):
        return [] if url == web_dashboard.LYRICS_API_SEARCH_URL else None

    async def fake_netease(url, params=None):
        params = dict(params or {})
        netease_calls.append((url, params))
        if url == web_dashboard.LYRICS_NETEASE_SEARCH_URL:
            return {
                "result": {
                    "songs": [
                        # 한국어 곡명 대신 영문 곡명 + 중국어 아티스트명 · alias 에 한국어 표기 (실제 NetEase 응답 모양)
                        # Bot UI 16.6: 제목 겹침을 엄격히 보므로 한국어 별칭이 있어야 매칭된다
                        {
                            "id": 2735465685,
                            "name": "Endangered Love",
                            "alias": ["멸종위기사랑"],
                            "dt": 220202,
                            "ar": [{"name": "李灿赫", "tns": ["이찬혁 of AKMU"]}],
                            "album": {"name": "EROS"},
                        },
                        {
                            "id": 2740895956,
                            "name": "Endangered Love (멸종위기사랑) (Instrumental Karaoke Version)",
                            "dt": 221570,
                            "ar": [{"name": "ZZang KARAOKE", "tns": []}],
                            "album": {"name": "ZZang KARAOKE 2025 K-POP"},
                        },
                        # 같은 아티스트지만 길이가 다른 다른 곡 — 길이 대조로 거절
                        {
                            "id": 2735466581,
                            "name": "Endangered Love",
                            "dt": 195955,
                            "ar": [{"name": "李灿赫", "tns": ["이찬혁 of AKMU"]}],
                            "album": {"name": "EROS"},
                        },
                    ]
                }
            }
        if url == web_dashboard.LYRICS_NETEASE_LYRIC_URL and params.get("id") == 2735465685:
            return {
                "lrc": {
                    "lyric": "[00:00.00] 作词 : 李灿赫\n[00:01.00] 作曲 : 李灿赫/Millennium\n"
                    "[00:19.27]왔다네 정말로\n[00:22.19]아무도 안 믿었던\n[00:27.02]사랑의 종말론"
                }
            }
        return None

    async def fake_qq(url, params=None):
        params = dict(params or {})
        qq_calls.append((url, params))
        if url == web_dashboard.LYRICS_QQ_SEARCH_URL:
            return {
                "data": {
                    "song": {
                        "list": [
                            {"mid": "0028wNlt24p8Rr", "name": "멸종위기사랑", "singer": [{"name": "이찬혁"}], "interval": 220},
                            {"mid": "badinst", "name": "멸종위기사랑 (Inst.)", "singer": [{"name": "뮤직마루"}], "interval": 220},
                        ]
                    }
                }
            }
        if url == web_dashboard.LYRICS_QQ_LYRIC_URL and params.get("songmid") == "0028wNlt24p8Rr":
            lrc = "[ti:멸종위기사랑]\n[00:00.47]멸종위기사랑 - 이찬혁\n[00:19.27]왔다네 정말로\n[00:22.19]아무도 안 믿었던"
            return {"retcode": 0, "code": 0, "lyric": base64.b64encode(lrc.encode("utf-8")).decode("ascii")}
        return None

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", no_lrclib)
    monkeypatch.setattr(web_dashboard, "_netease_get_json", fake_netease)
    monkeypatch.setattr(web_dashboard, "_qq_get_json", fake_qq)

    async def run():
        # 1) LRCLIB 빈 결과 → NetEase 히트 (synced True · source "netease" · 한국어 곡명과 길이로 매칭)
        result = await web_dashboard.fetch_lyrics(r"이찬혁 - 멸종위기사랑 (가사 \I Lyrics)", "슬라+", 220)
        assert result["ok"] is True and result["found"] is True and result["synced"] is True
        assert result["source"] == "netease"
        assert result["lines"] == [
            {"time": 19.27, "text": "왔다네 정말로"},
            {"time": 22.19, "text": "아무도 안 믿었던"},
            {"time": 27.02, "text": "사랑의 종말론"},
        ]
        assert all("作词" not in line["text"] and "作曲" not in line["text"] for line in result["lines"])
        # Bot UI 16.6: 세 소스를 병렬로 부른다 — QQ 도 동시에 조회되지만, 같은 순위(±2.5초 싱크)면
        # 소스 순서(LRCLIB → NetEase → QQ)가 이겨서 NetEase 가 공식 우선이다
        assert qq_calls, "QQ 도 병렬로 조회된다"
        assert result["source"] == "netease"
        assert any(
            url == web_dashboard.LYRICS_NETEASE_SEARCH_URL and params.get("s") == "이찬혁 멸종위기사랑"
            for url, params in netease_calls
        )
        # 반주·길이다른 후보가 아니라 id 2735465685 의 가사를 요청했다
        assert any(
            url == web_dashboard.LYRICS_NETEASE_LYRIC_URL and params.get("id") == 2735465685
            for url, params in netease_calls
        )

        # 2) NetEase 에 아티스트가 다른 곡만 있으면 거절 → QQ 폴백 (source "qq" · base64 LRC 디코드)
        web_dashboard.clear_lyrics_cache()

        async def wrong_artist_netease(url, params=None):
            if url == web_dashboard.LYRICS_NETEASE_SEARCH_URL:
                return {
                    "result": {
                        "songs": [
                            {"id": 9, "name": "멸종위기사랑", "dt": 220000, "ar": [{"name": "다른가수", "tns": ["다른가수"]}]}
                        ]
                    }
                }
            return None

        monkeypatch.setattr(web_dashboard, "_netease_get_json", wrong_artist_netease)
        qq_result = await web_dashboard.fetch_lyrics("이찬혁 - 멸종위기사랑 [가사/번역]", "슬라+", 220)
        assert qq_result["ok"] is True and qq_result["found"] is True and qq_result["synced"] is True
        assert qq_result["source"] == "qq"
        assert qq_result["lines"] == [
            {"time": 0.47, "text": "멸종위기사랑 - 이찬혁"},
            {"time": 19.27, "text": "왔다네 정말로"},
            {"time": 22.19, "text": "아무도 안 믿었던"},
        ]
        assert any(
            url == web_dashboard.LYRICS_QQ_LYRIC_URL and params.get("songmid") == "0028wNlt24p8Rr"
            for url, params in qq_calls
        )

        # 3) 모든 소스가 타임아웃·예외여도 500 없이 { ok: True, found: False } 로 조용히 끝난다
        web_dashboard.clear_lyrics_cache()

        async def boom(url, params=None):
            raise asyncio.TimeoutError()

        monkeypatch.setattr(web_dashboard, "_netease_get_json", boom)
        monkeypatch.setattr(web_dashboard, "_qq_get_json", boom)
        miss = await web_dashboard.fetch_lyrics("이찬혁 - 없는노래", "슬라+", 200)
        assert miss["ok"] is True and miss["found"] is False and miss["lines"] == []
        assert miss["source"] == "lrclib" and miss["plain"] == ""

        # 4) 아티스트도 길이도 다른 후보는 거절한다 → found False
        web_dashboard.clear_lyrics_cache()

        async def wrong_netease(url, params=None):
            if url == web_dashboard.LYRICS_NETEASE_SEARCH_URL:
                return {
                    "result": {
                        "songs": [
                            {"id": 77, "name": "멸종위기사랑", "dt": 220000, "ar": [{"name": "다른가수", "tns": ["다른가수"]}]}
                        ]
                    }
                }
            return None

        async def wrong_qq(url, params=None):
            if url == web_dashboard.LYRICS_QQ_SEARCH_URL:
                return {
                    "data": {
                        "song": {
                            "list": [
                                {"mid": "m", "name": "멸종위기사랑", "singer": [{"name": "다른가수"}], "interval": 220},
                                {"mid": "m2", "name": "멸종위기사랑", "singer": [{"name": "이찬혁"}], "interval": 260},
                            ]
                        }
                    }
                }
            return None

        monkeypatch.setattr(web_dashboard, "_netease_get_json", wrong_netease)
        monkeypatch.setattr(web_dashboard, "_qq_get_json", wrong_qq)
        reject = await web_dashboard.fetch_lyrics("이찬혁 - 멸종위기사랑", "슬라+", 220)
        assert reject["ok"] is True and reject["found"] is False

    asyncio.run(run())
    web_dashboard.clear_lyrics_cache()


def test_dashboard_15_0_lyrics_below_queue_fullscreen_sidebar_and_settings_markup():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.0", authenticated=auth, bot_name="리마인"
        )
        # 1) 가사 패널은 대기열(#queue-card) 바로 아래: NOW PLAYING → 대기열 → 가사
        assert 'id="queue-card"' in page
        music_panel = page.split('id="panel-music"', 1)[1].split("</section>", 1)[0]
        assert music_panel.index('class="card now-card"') < music_panel.index('id="queue-card"')
        assert re.search(
            r'id="queue-card".*?</article>\s*<article class="card lyrics-card" id="lyrics-panel"',
            music_panel,
            re.S,
        )
        assert music_panel.index('id="queue-card"') < music_panel.index('id="lyrics-panel"')
        # 헤더 전체화면 버튼 · 전체화면 머리글
        assert 'id="lyrics-fullscreen-btn"' in music_panel and "⛶ 전체화면" in music_panel
        assert 'id="lyrics-fs-head"' in music_panel and 'id="lyrics-fs-title"' in music_panel
        assert 'id="lyrics-fs-exit-btn"' in music_panel and ">축소<" in music_panel

        # 2) 사이드바 🎤 가사 버튼 — 뮤직 대시보드 바로 아래(두 번째), side-guide 위, data-tab 없음 (Bot UI 15.1)
        nav_html = page.split('<nav class="nav"', 1)[1].split('</nav>', 1)[0]
        assert nav_html.index('data-tab="music"') < nav_html.index('id="nav-lyrics-btn"') < nav_html.index('data-tab="news"')
        assert nav_html.index('data-tab="news"') < nav_html.index('data-tab="status"') < nav_html.index('data-tab="admin"')
        assert page.index('data-tab="admin"') < page.index('id="side-guide-btn"')
        nav_btn_tag = page.split('id="nav-lyrics-btn"', 1)[0].rsplit("<button", 1)[1]
        assert "data-tab" not in nav_btn_tag
        # Bot UI 15.2: 가사 탭도 이모지 대신 무채색 라인 마이크 SVG
        assert 'class="nav-lyrics-emoji"' not in page
        lyrics_btn_html = page.split('id="nav-lyrics-btn"', 1)[1].split("</button>", 1)[0]
        assert '<svg viewBox="0 0 24 24"' in lyrics_btn_html and '<rect x="9" y="2.5" width="6" height="11" rx="3"/>' in lyrics_btn_html
        assert '<span class="nav-label">가사</span>' in page
        assert '<span class="nav-desc">싱크 가사 · 전체화면</span>' in page

        # 3) CSS — 대기열 아래 여유 있는 카드 · 진한 활성/흐린 비활성 · 인라인 여백 18px 40px
        assert ".lyrics-card { display: flex; flex-direction: column; gap: 4px; min-height: 260px; }" in page
        lyrics_list_rule = page.split("\n.lyrics-list {", 1)[1].split("}", 1)[0]
        assert "position: relative;" in lyrics_list_rule
        assert "max-height: clamp(300px, 48vh, 560px);" in lyrics_list_rule
        assert "padding: 6px 8px; padding-block: 18px 40px;" in lyrics_list_rule
        assert "overflow-x: hidden;" in lyrics_list_rule
        lyrics_line_rule = page.split("\n.lyrics-line {", 1)[1].split("}", 1)[0]
        assert "opacity: 0.36;" in lyrics_line_rule and "font-weight: 500;" in lyrics_line_rule
        assert "var(--lyric-size-scale, 1)" in lyrics_line_rule
        assert "padding: 8px 16px; border-radius: 10px;" in lyrics_line_rule
        assert "transform-origin: left center;" in lyrics_line_rule
        active_rule = page.split("\n.lyrics-line.is-active {", 1)[1].split("}", 1)[0]
        assert "opacity: 1;" in active_rule
        assert "color: var(--lyric-active-color, #ffffff);" in active_rule
        assert "font-weight: var(--lyric-active-weight, 800);" in active_rule
        assert "scale(1.03)" in active_rule
        # Bot UI 15.1: 왼쪽 흰 세로 막대(box-shadow: inset) 제거 · 은은한 둥근 배경 알약 유지 · 왼쪽 기준 확대
        assert "box-shadow: none;" in active_rule
        assert "inset 3px 0 0" not in active_rule
        assert "background: var(--surface-hover-2);" in active_rule
        assert "transform-origin: left center;" in active_rule
        assert '[data-theme="light"] .lyrics-line.is-active { color: var(--lyric-active-color, #0f172a); background: rgba(15,23,42,0.07); box-shadow: none; text-shadow: none; }' in page

        # 4) 전체화면 — 화면 꽉 채우는 edge-to-edge · 투명 패널 + 전용 초강력 프리블러 배경 + 깊은 스크림 (Bot UI 15.1)
        fs_rule = page.split("#lyrics-panel.lyrics-card.is-fullscreen {", 1)[1].split("}", 1)[0]
        assert "position: fixed; inset: 0; z-index: 80;" in fs_rule
        assert "width: 100vw; height: 100vh; height: 100dvh;" in fs_rule
        assert "max-height: none;" in fs_rule
        assert "margin: 0; padding: 0; border: 0; border-radius: 0;" in fs_rule
        assert "background: transparent; background-color: transparent;" in fs_rule
        assert 'html[data-lyrics-fs="1"] .app { z-index: auto; }' in page
        assert 'html[data-lyrics-fs="1"] .ambient-bg { z-index: 70; }' in page
        assert 'html[data-lyrics-fs="1"] .ambient-layer { display: none; }' in page
        assert 'class="ambient-lyrics-layer" id="ambient-lyrics"' in page
        assert 'html[data-lyrics-fs="1"] .ambient-lyrics-layer.is-ready { opacity: 1; visibility: visible; }' in page
        assert 'html[data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(6, 8, 14, var(--lyrics-bg-dim, 0.55)); }' in page
        assert 'html[data-theme="light"][data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(242, 246, 252, var(--lyrics-bg-dim, 0.55)); }' in page
        # Bot UI 17.0: 저사양 lite 모드 제거 — 전체화면 가사는 리퀴드 글래스 끄기와 무관하게 배경이 그대로 보인다
        assert 'html[data-perf="lite"]' not in page
        assert 'html[data-glass="off"] #lyrics-panel.lyrics-card.is-fullscreen' not in page
        fs_list_rule = page.split("#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list,", 1)[1].split("}", 1)[0]
        # Bot UI 16.6: 퍼센트 padding-block(가로 기준 → PC 에서 456px 빈칸) 대신 뷰포트 높이 기준 · 화면 오른쪽 끝까지 폭 100%
        assert "width: 100%; max-width: none; margin: 0;" in fs_list_rule
        assert "padding-block: clamp(64px, 28vh, 220px);" in fs_list_rule
        assert "padding-block: clamp(64px, 28dvh, 220px);" in fs_list_rule
        assert "scrollbar-width: thin; scrollbar-color: rgba(255,255,255,0.18) transparent;" in fs_list_rule
        assert "#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list::-webkit-scrollbar," in page
        assert "{ width: 5px; height: 5px; }" in page
        fs_line_rule = page.split("#lyrics-panel.lyrics-card.is-fullscreen .lyrics-line {", 1)[1].split("}", 1)[0]
        assert "width: 100%; max-width: 1080px; margin-inline: auto;" in fs_line_rule
        assert "text-align: center;" in fs_line_rule
        assert "calc(clamp(20px, 3vw, 34px) * var(--lyric-size-scale, 1))" in fs_line_rule
        assert "transform-origin: center center;" in fs_line_rule
        fs_title_rule = page.split("\n.lyrics-fs-title {", 1)[1].split("}", 1)[0]
        assert "font-size: clamp(18px, 2.2vw, 24px);" in fs_title_rule
        assert "font-weight: 700;" in fs_title_rule
        assert "line-height: 1.3;" in fs_title_rule
        assert "text-overflow: ellipsis;" in fs_title_rule
        # 전체화면 가사 배경 JS — Bot UI 16.8: 대시보드와 같은 티어·블러 파이프라인(ambientTierFor + ambientBlurPx)을 쓰고 objectURL 회수
        assert "var LYRICS_FS_BG_TIERS" not in page
        assert "function lyricsFsBgTierFor(pct) {" in page
        assert "function lyricsFsBgBlurRadius(pct, tier) {" in page
        assert "return ambientTierFor(Math.max(0, Math.min(100, Number(pct) || 0)));" in page
        assert "return ambientBlurPx(v, tier);" in page
        assert "function renderLyricsFsBitmap(url, cb) {" in page
        assert "function syncLyricsFsBackdrop(resolvedUrl) {" in page
        assert "function dropLyricsFsBackdrop() {" in page
        assert 'ctx.filter = "blur(" + radius.toFixed(2) + "px)" + sat;' in page
        assert "function isLyricsFsActive() {" in page
        assert 'return document.documentElement.getAttribute("data-lyrics-fs") === "1";' in page


        # 5) 가사 스타일 설정 · 넓은 2열 설정 창 · 불투명 읽기 표면
        assert 'id="lyric-style-section"' in page and "<h3>가사 스타일</h3>" in page
        for attr in ('data-lyric-color="auto"', 'data-lyric-color="#ffffff"', 'data-lyric-color="#38bdf8"',
                     'data-lyric-color="#5eead4"', 'data-lyric-color="#fb7185"', 'data-lyric-color="#fbbf24"'):
            assert attr in page, attr
        assert 'id="lyric-color-picker"' in page and 'type="color"' in page
        assert 'id="lyric-weight-seg"' in page
        for weight in ("600", "700", "800", "900"):
            assert f'data-lyric-weight="{weight}"' in page
        assert "600 보통" in page and "700 굵게" in page and "800 진하게" in page and "900 아주 굵게" in page
        assert 'id="lyric-size-slider"' in page and 'min="80" max="140" step="5" value="100"' in page
        assert 'id="lyric-style-reset-btn"' in page
        settings_grid = page.split("@media (min-width: 900px) {", 1)[1].split("/* Bot UI 15.0: 가사 스타일", 1)[0]
        assert ".settings-modal { width: min(820px, 92vw); max-width: min(820px, 92vw); }" in settings_grid
        assert ".settings-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);" in settings_grid
        modal_rule = _css_rule(page, ".settings-modal")
        assert "background: var(--settings-modal-bg, rgba(14, 17, 24, 0.81));" in modal_rule
        assert '[data-theme="light"] .settings-modal { background: var(--settings-modal-bg, rgba(255, 255, 255, 0.91)); }' in page
        # 설정 모달 2열: 왼쪽 테마·배경 효과 / 오른쪽 가사 스타일·재생 전환·애니메이션·리퀴드 글래스
        left_col = page.split('<div class="settings-col">', 1)[1].split('<div class="settings-col">', 1)[0]
        right_col = page.split('<div class="settings-col">', 2)[2].split("<div class=\"settings-section\">\n    <h3>계정</h3>", 1)[0]
        assert "<h3>테마</h3>" in left_col and "<h3>배경 효과</h3>" in left_col
        assert "<h3>가사 스타일</h3>" in right_col and "<h3>재생 전환</h3>" in right_col
        assert "<h3>애니메이션 느낌</h3>" in right_col and "<h3>리퀴드 글래스</h3>" in right_col
        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)


def _lyrics_playing_status_payload(*, title="아이유 - 밤편지", uploader="아이유", duration=283.0, position=1.2):
    payload = _smoke_status_payload("Bot UI 15.0")
    payload["player"] = {
        "connected": True,
        "channel_id": "10",
        "channel_name": "노래방",
        "is_playing": True,
        "is_paused": False,
        "loading": False,
        "repeat": "off",
        "repeat_label": "꺼짐",
        "shuffle": False,
        "queue": [],
        "queue_count": 0,
        "volume": 72,
        "muted": False,
        "position_seconds": position,
        "current": {
            "title": title,
            "uploader": uploader,
            "duration_seconds": duration,
            "duration_text": "4:43",
            "thumbnail": "https://i.ytimg.com/vi/abc/hq.jpg",
            "requester": "성빈",
            "is_live": False,
        },
    }
    return payload


def _lyrics_synced_mock(source="netease"):
    return {
        "ok": True,
        "found": True,
        "synced": True,
        "lines": [
            {"time": 1.0, "text": "첫 번째 줄"},
            {"time": 5.5, "text": "두 번째 줄"},
            {"time": 12.0, "text": "세 번째 줄"},
        ],
        "plain": "첫 번째 줄\n두 번째 줄\n세 번째 줄",
        "source": source,
    }


def _lyrics_run_pending(ctx, limit=300):
    for _ in range(limit):
        try:
            ran = ctx.execute_pending_job()
        except Exception as exc:  # pragma: no cover - 실패 진단용
            raise AssertionError(f"pending job error: {exc}")
        if not ran:
            break


def _run_short_timers(ctx, max_ms=100):
    """QuickJS 스텁 타이머 중 max_ms 이하 짜리를 한 번 실행한다 (Bot UI 16.6 60ms 렌더 디바운스용)."""
    ctx.eval(
        "(function () {"
        "  var list = window.__timers.list.slice();"
        "  for (var i = 0; i < list.length; i++) {"
        "    var t = list[i];"
        "    if (!t.interval && t.ms <= " + str(int(max_ms)) + " && t.fn) {"
        "      window.clearTimeout(t.id);"
        "      t.fn();"
        "    }"
        "  }"
        "})();"
    )
    _lyrics_run_pending(ctx)


def test_dashboard_15_0_lyrics_default_open_fullscreen_sidebar_live_tick_and_seek_smoke():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 15.0", authenticated=True, bot_name="리마인"
    )
    base_mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
        "/api/action": {"ok": True, "action": "seek", "message": "위치를 옮겼어요."},
    }

    for storage in (None, {"botui_perf_mode": "lite"}):
        ctx, errors = _run_dashboard_boot_in_quickjs(
            page, local_storage=storage, mock_responses=base_mock
        )
        assert errors == [], f"dashboard boot threw for storage={storage}: {errors}"
        # 1) PC(≥641px)에서는 곡이 재생 중이면 가사 카드가 대기열 아래에 기본으로 펼쳐진다
        assert ctx.eval("__el('lyrics-panel').hidden") is False
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics')") == "1"
        assert ctx.eval("__el('lyrics-toggle-btn').disabled") is False
        assert ctx.eval("__el('lyrics-toggle-btn').getAttribute('aria-expanded')") == "true"
        assert ctx.eval("__el('lyrics-list').hidden") is False
        assert ctx.eval("__el('lyrics-list').children.length") == 3
        assert ctx.eval("__text('lyrics-badge')") == "싱크 가사"
        fetch_log = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
        lyrics_urls = [u for u in fetch_log if u.startswith("/api/lyrics?")]
        assert lyrics_urls, fetch_log
        assert "title=" in lyrics_urls[0] and "artist=" in lyrics_urls[0]
        assert "duration=283" in lyrics_urls[0]

        # 2) 진행 위치 1.2초 → 첫 줄(1.0초) 활성 / 4600ms 경과 보간(1.2+4.6=5.8초) → 둘째 줄(5.5초) 활성
        assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is True
        assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is False
        ctx.eval(
            "globalThis.__lyricsTickTimer = null;"
            "for (var __ti = 0; __ti < window.__timers.list.length; __ti++) {"
            "  var __t = window.__timers.list[__ti];"
            "  if (__t.interval && __t.ms === 250) { globalThis.__lyricsTickTimer = __t; break; }"
            "}"
            "window.__origPerfNow = performance.now;"
            "performance.now = function () { return 4600; };"
            "globalThis.__lyricsTickTimer.fn();"
        )
        assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is False
        assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is True
        assert ctx.eval("__el('lyrics-list').children[2].classList.contains('is-active')") is False

        # 활성 줄이 그대로면 250ms 가사 틱이 돌아도 DOM 쓰기 0
        ctx.eval(
            "window.__addCalls = 0;"
            "var __lineClass = __el('lyrics-list').children[1].classList;"
            "var __origAdd = __lineClass.add;"
            "__lineClass.add = function () { window.__addCalls += 1; return __origAdd.apply(this, arguments); };"
            "globalThis.__lyricsTickTimer.fn(); globalThis.__lyricsTickTimer.fn(); globalThis.__lyricsTickTimer.fn();"
        )
        assert ctx.eval("window.__addCalls") == 0

        # 3) ⛶ 전체화면 → 같은 가사 DOM 을 재사용 · data-lyrics-fs="1" · 제목·아티스트 헤더
        ctx.eval("window.__lineRef = __el('lyrics-list').children[0];")
        ctx.eval("__el('lyrics-fullscreen-btn').click()")
        assert ctx.eval("__el('lyrics-panel').classList.contains('is-fullscreen')") is True
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
        assert ctx.eval("__el('lyrics-list').children[0] === window.__lineRef") is True
        assert ctx.eval("__text('lyrics-fs-title')") == "아이유 - 밤편지 · 아이유"
        assert ctx.eval("__el('lyrics-fullscreen-btn').textContent") == "⛶ 축소"
        assert ctx.eval("__el('nav-lyrics-btn').classList.contains('active')") is True
        assert ctx.eval("__el('nav-lyrics-btn').getAttribute('aria-pressed')") == "true"
        # 활성 줄은 전체화면에서도 그대로 (둘째 줄)
        assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is True

        # 축소 버튼 → 인라인 카드로 복귀 · 슬라이딩 알약은 원래 뮤직 탭으로
        ctx.eval("__el('lyrics-fs-exit-btn').click()")
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") is None
        assert ctx.eval("__el('lyrics-panel').classList.contains('is-fullscreen')") is False
        assert ctx.eval("__el('nav-lyrics-btn').classList.contains('active')") is False
        assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"music\"]').classList.contains('active')") is True
        assert ctx.eval("__el('lyrics-panel').hidden") is False

        # Esc 로도 전체화면만 닫히고 가사 카드는 남는다
        ctx.eval("__el('lyrics-fullscreen-btn').click()")
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
        ctx.eval("document.dispatchEvent({ type: 'keydown', key: 'Escape' })")
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") is None
        assert ctx.eval("__el('lyrics-panel').hidden") is False

        # 4) 다른 탭(소식)에서 사이드바 🎤 가사 → 전체화면 열림 · 활성 탭은 소식 그대로 · 전체화면에서도 틱 진행
        ctx.eval("document.querySelector('.nav-btn[data-tab=\"news\"]').click()")
        assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "news"
        ctx.eval("__el('nav-lyrics-btn').click()")
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
        assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "news"
        assert ctx.eval("__el('nav-lyrics-btn').classList.contains('active')") is True
        assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"news\"]').classList.contains('active')") is False
        ctx.eval("performance.now = function () { return 12000; }; globalThis.__lyricsTickTimer.fn();")
        assert ctx.eval("__el('lyrics-list').children[2].classList.contains('is-active')") is True
        ctx.eval("__el('lyrics-fs-exit-btn').click()")
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") is None
        assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "news"
        assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"news\"]').classList.contains('active')") is True
        assert ctx.eval("__el('nav-lyrics-btn').classList.contains('active')") is False
        assert ctx.eval("document.querySelector('.nav-btn.active').getAttribute('data-tab')") == "news"

        # 5) 뮤직 탭으로 돌아와 닫기(접기) → 다시 🎤 가사 토글로 펼치기
        ctx.eval("document.querySelector('.nav-btn[data-tab=\"music\"]').click()")
        ctx.eval("__el('lyrics-close-btn').click()")
        assert ctx.eval("__el('lyrics-panel').hidden") is True
        assert ctx.eval("document.documentElement.getAttribute('data-lyrics')") is None
        ctx.eval("__el('lyrics-toggle-btn').click()")
        _lyrics_run_pending(ctx)
        assert ctx.eval("__el('lyrics-panel').hidden") is False
        assert ctx.eval("__el('lyrics-list').children.length") == 3

        # 6) 가사 줄 클릭 → 그 시각(1.0초)으로 POST /api/action seek + 그 줄이 바로 활성
        ctx.eval(
            "window.__origFetch = fetch; window.__fetchBodies = [];"
            "fetch = function (url, opts) {"
            "  window.__fetchBodies.push({ url: String(url), body: (opts && opts.body) ? String(opts.body) : '' });"
            "  return window.__origFetch(url, opts);"
            "};"
        )
        ctx.eval("__el('lyrics-list').children[0].click()")
        _lyrics_run_pending(ctx)
        bodies = json.loads(ctx.eval("JSON.stringify(window.__fetchBodies || [])"))
        seek_calls = [
            item for item in bodies
            if item["url"].split("?")[0] == "/api/action" and '"action":"seek"' in item["body"]
        ]
        assert seek_calls, bodies
        sent = json.loads(seek_calls[-1]["body"])
        assert sent["action"] == "seek"
        assert sent["position_seconds"] == 1.0
        assert sent.get("guild_id") == "1"
        assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is True
        assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is False
        break

    # 7) 일반 가사만 있는 곡 — 기본 펼침 상태에서 plain 표시 (목록 숨김 · 배지 '일반 가사')
    plain_mock = {
        **base_mock,
        "/api/lyrics": {
            "ok": True, "found": True, "synced": False, "lines": [],
            "plain": "가사 줄 하나\n가사 줄 둘", "source": "lrclib",
        },
    }
    ctx_plain, errors_plain = _run_dashboard_boot_in_quickjs(page, mock_responses=plain_mock)
    assert errors_plain == []
    assert ctx_plain.eval("__el('lyrics-panel').hidden") is False
    assert ctx_plain.eval("__el('lyrics-plain').hidden") is False
    assert ctx_plain.eval("__text('lyrics-plain')") == "가사 줄 하나\n가사 줄 둘"
    assert ctx_plain.eval("__el('lyrics-list').hidden") is True
    assert ctx_plain.eval("__text('lyrics-badge')") == "일반 가사"

    # 8) 가사를 찾지 못한 곡 → '이 곡의 가사를 찾지 못했어요.'
    empty_mock = {
        **base_mock,
        "/api/lyrics": {
            "ok": True, "found": False, "synced": False, "lines": [], "plain": "", "source": "lrclib",
        },
    }
    ctx_empty, errors_empty = _run_dashboard_boot_in_quickjs(page, mock_responses=empty_mock)
    assert errors_empty == []
    assert ctx_empty.eval("__el('lyrics-panel').hidden") is False
    assert ctx_empty.eval("__el('lyrics-empty').hidden") is False
    assert ctx_empty.eval("__text('lyrics-empty')") == "이 곡의 가사를 찾지 못했어요."
    assert ctx_empty.eval("__el('lyrics-list').hidden") is True
    assert ctx_empty.eval("__el('lyrics-plain').hidden") is True


def test_dashboard_15_0_lyrics_phone_bottom_sheet_and_fullscreen_smoke():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 15.0", authenticated=True, bot_name="리마인"
    )
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
        "/api/action": {"ok": True, "action": "seek", "message": "위치를 옮겼어요."},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=390)
    assert errors == []
    # 휴대폰(≤640px): 곡이 있어도 가사는 바텀 시트로 숨겨 두고 [🎤 가사] 로만 연다 (먼저 가사 요청도 안 함)
    assert ctx.eval("__el('lyrics-panel').hidden") is True
    assert ctx.eval("__el('lyrics-toggle-btn').disabled") is False
    assert ctx.eval("__el('lyrics-toggle-btn').getAttribute('aria-expanded')") == "false"
    assert ctx.eval("__el('lyrics-list').children.length") == 0
    fetch_log = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
    assert not [u for u in fetch_log if u.startswith("/api/lyrics?")], fetch_log

    ctx.eval("__el('lyrics-toggle-btn').click()")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-panel').hidden") is False
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics')") == "1"
    assert ctx.eval("__el('lyrics-toggle-btn').getAttribute('aria-expanded')") == "true"
    assert ctx.eval("__el('lyrics-list').children.length") == 3
    assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is True

    # 휴대폰에서도 ⛶ 전체화면 가능 · Esc 는 전체화면만 닫고 바텀 시트로 복귀
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    assert ctx.eval("__el('lyrics-panel').classList.contains('is-fullscreen')") is True
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    ctx.eval("document.dispatchEvent({ type: 'keydown', key: 'Escape' })")
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") is None
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics')") == "1"
    assert ctx.eval("__el('lyrics-panel').hidden") is False

    # 배경 탭 → 시트 닫기
    ctx.eval("__el('lyrics-backdrop').click()")
    assert ctx.eval("__el('lyrics-panel').hidden") is True
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics')") is None


def test_dashboard_15_0_lyrics_style_settings_persist_and_reset_smoke():
    page = web_dashboard.render_dashboard_html(
        "Bot UI 15.0", authenticated=True, bot_name="리마인"
    )
    idle_mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.0"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=idle_mock)
    assert errors == []
    assert ctx.eval("__el('lyric-size-value').textContent") == "100%"
    assert ctx.eval("document.querySelector('.lyric-swatch.active').getAttribute('data-lyric-color')") == "auto"
    assert ctx.eval("document.querySelector('.lyric-weight-opt.active').getAttribute('data-lyric-weight')") == "800"

    # 색 프리셋 → CSS 변수 + localStorage
    ctx.eval("document.querySelector('.lyric-swatch[data-lyric-color=\"#38bdf8\"]').click()")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyric-active-color')") == "#38bdf8"
    assert ctx.eval("localStorage.getItem('botui_lyric_color')") == "#38bdf8"
    assert ctx.eval("__text('lyric-color-value')") == "스카이"
    assert ctx.eval("document.querySelector('.lyric-swatch[data-lyric-color=\"#38bdf8\"]').classList.contains('active')") is True

    # 직접 색 고르기 (native color input)
    ctx.eval(
        "var __cp = __el('lyric-color-picker'); __cp.value = '#ff5500';"
        "__cp.dispatchEvent({ type: 'input', target: __cp });"
    )
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyric-active-color')") == "#ff5500"
    assert ctx.eval("localStorage.getItem('botui_lyric_color')") == "#ff5500"
    assert ctx.eval("__text('lyric-color-value')") == "#FF5500"

    # 글씨 두께 세그먼트
    ctx.eval("document.querySelector('.lyric-weight-opt[data-lyric-weight=\"900\"]').click()")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyric-active-weight')") == "900"
    assert ctx.eval("localStorage.getItem('botui_lyric_weight')") == "900"
    assert ctx.eval("document.querySelector('.lyric-weight-opt[data-lyric-weight=\"900\"]').classList.contains('active')") is True
    assert ctx.eval("document.querySelector('.lyric-weight-opt[data-lyric-weight=\"800\"]').classList.contains('active')") is False

    # 글씨 크기 슬라이더 120% → --lyric-size-scale: 1.2
    ctx.eval(
        "var __sz = __el('lyric-size-slider'); __sz.value = '120';"
        "__sz.dispatchEvent({ type: 'input', target: __sz });"
    )
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyric-size-scale')") == "1.2"
    assert ctx.eval("__text('lyric-size-value')") == "120%"
    assert ctx.eval("localStorage.getItem('botui_lyric_size')") == "120"

    # 기본값 리셋 → 저장 삭제 · 자동 색 · 800 · 100%
    ctx.eval("__el('lyric-style-reset-btn').click()")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyric-active-color')") == ""
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyric-active-weight')") == "800"
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyric-size-scale')") == "1"
    assert ctx.eval("localStorage.getItem('botui_lyric_color')") is None
    assert ctx.eval("localStorage.getItem('botui_lyric_weight')") is None
    assert ctx.eval("localStorage.getItem('botui_lyric_size')") is None
    assert ctx.eval("__text('lyric-size-value')") == "100%"
    assert ctx.eval("__text('lyric-color-value')") == "기본"

    # 저장된 설정으로 부팅하면 CSS 변수와 UI 가 바로 적용된다
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(
        page,
        local_storage={
            "botui_lyric_color": "#5eead4",
            "botui_lyric_weight": "700",
            "botui_lyric_size": "140",
        },
        mock_responses=idle_mock,
    )
    assert errors2 == []
    assert ctx2.eval("document.documentElement.style.getPropertyValue('--lyric-active-color')") == "#5eead4"
    assert ctx2.eval("document.documentElement.style.getPropertyValue('--lyric-active-weight')") == "700"
    assert ctx2.eval("document.documentElement.style.getPropertyValue('--lyric-size-scale')") == "1.4"
    assert ctx2.eval("__text('lyric-size-value')") == "140%"
    assert ctx2.eval("__text('lyric-color-value')") == "민트"
    assert ctx2.eval("document.querySelector('.lyric-weight-opt.active').getAttribute('data-lyric-weight')") == "700"


# ---------------------------------------------------------------------------
# Bot UI 15.0 후속 수정 — 허용 사용자 이름 캐시·백그라운드 조회 · 모바일 🔍 FAB 탭 제한
# ---------------------------------------------------------------------------
def test_dashboard_14_5_allowed_user_name_cache_and_background_fetch_after_restart(tmp_path):
    # 1) 재시작 직후처럼 Discord 인메모리 캐시(get_user/get_member)가 비어 있어도
    #    /api/status 는 막지 않고(ID 폴백), 백그라운드 fetch_user 가 이름을 채워 캐시한다
    bot, guild, _vc, _state = make_playing_bot(tmp_path)
    path = tmp_path / ".update_allowed_users.json"
    path.write_text(
        json.dumps({"allowed_user_ids": [967552228317601792]}), encoding="utf-8"
    )
    bot.get_user = lambda uid: None          # 재시작 직후 — 봇 인메모리 캐시가 비어 있음
    guild.get_member = lambda uid: None
    fetch_calls = []
    gate = None

    class FakeUser:
        def __init__(self, display_name):
            self.display_name = display_name

    async def fake_fetch_user(uid):
        fetch_calls.append(uid)
        if uid == 967552228317601792:
            # 테스트가 열어 줄 때까지 기다린다 — /api/status 가 이걸 기다리면 안 된다
            await gate.wait()
            return FakeUser("F2X")
        return FakeUser("성빈")

    bot.fetch_user = fake_fetch_user
    server = make_server(bot, tmp_path)      # __init__ 에서 이름 캐시 초기화

    async def scenario(client):
        nonlocal gate
        gate = asyncio.Event()
        assert (await do_login(client)).status == 303

        # 첫 요청: fetch_user 가 아직 안 끝났는데도 즉시 응답 (ID 폴백)
        first = await client.get("/api/status")
        assert first.status == 200
        first_body = await first.json()
        entries = {u["id"]: u for u in first_body["allowed_users"]}
        assert entries["967552228317601792"]["name"] == "967552228317601792"
        # 백그라운드 조회가 시작됐는지 확인 — 게이트가 닫혀 있어도 응답은 이미 돌아왔다
        for _ in range(20):
            if 967552228317601792 in fetch_calls:
                break
            await asyncio.sleep(0)
        assert fetch_calls.count(967552228317601792) == 1
        assert "967552228317601792" in web_dashboard._allowed_user_name_inflight

        gate.set()
        for _ in range(20):
            if web_dashboard.cached_allowed_user_name("967552228317601792") == "F2X":
                break
            await asyncio.sleep(0)
        assert web_dashboard.cached_allowed_user_name("967552228317601792") == "F2X"

        # 다음 폴링부터는 F2X 로 풀려 내려온다 (캐시) · fetch_user 를 다시 부르지 않는다
        second = await (await client.get("/api/status")).json()
        entries2 = {u["id"]: u for u in second["allowed_users"]}
        assert entries2["967552228317601792"]["name"] == "F2X"
        await asyncio.sleep(0)
        assert fetch_calls.count(967552228317601792) == 1

    run_with_client(server, scenario)
    # 봇 인메모리 캐시(get_user)가 비어 있어도 캐시된 이름으로 해석된다
    assert web_dashboard.resolve_allowed_user_name(bot, "967552228317601792") == "F2X"


def test_dashboard_14_5_allowed_user_name_cache_ttl_failure_and_retry_throttle(tmp_path):
    web_dashboard.reset_allowed_user_name_cache()

    # 이름 캐시 TTL 6시간 — 지나면 지워지고 다시 조회 대상이 된다
    assert web_dashboard.ALLOWED_USER_NAME_CACHE_TTL_SECONDS == 6 * 60 * 60
    web_dashboard.remember_allowed_user_name("42", "테스터")
    assert web_dashboard.cached_allowed_user_name("42") == "테스터"
    expired = time.time() + web_dashboard.ALLOWED_USER_NAME_CACHE_TTL_SECONDS + 1
    assert web_dashboard.cached_allowed_user_name("42", now=expired) == ""
    assert web_dashboard.cached_allowed_user_name("42") == ""   # 만료돼 지워졌다

    class FailingBot:
        def __init__(self):
            self.guilds = []
            self.calls = 0

        async def fetch_user(self, uid):
            self.calls += 1
            raise RuntimeError("Discord 장애")

    failing = FailingBot()

    async def run_failure():
        scheduled = web_dashboard.schedule_allowed_user_name_refresh(
            failing, [{"id": "99", "name": "99", "is_owner": False}]
        )
        assert scheduled == ["99"]
        for _ in range(20):
            await asyncio.sleep(0)
            if "99" not in web_dashboard._allowed_user_name_inflight:
                break
        # 실패해도 예외 없이 조용히 끝나고, 60초 재시도 제한으로 연달아 다시 부르지 않는다
        assert failing.calls == 1
        again = web_dashboard.schedule_allowed_user_name_refresh(
            failing, [{"id": "99", "name": "99", "is_owner": False}]
        )
        assert again == []
        assert failing.calls == 1
        assert web_dashboard.resolve_allowed_user_name(failing, "99") == "99"

    asyncio.run(run_failure())

    class GoodBot:
        def __init__(self):
            self.guilds = []
            self.calls = 0

        async def fetch_user(self, uid):
            self.calls += 1
            return types.SimpleNamespace(display_name="F2X")

    with web_dashboard._allowed_user_name_cache_lock:
        web_dashboard._allowed_user_name_last_attempt["99"] = 0.0
    good = GoodBot()

    async def run_success():
        scheduled = web_dashboard.schedule_allowed_user_name_refresh(
            good, [{"id": "99", "name": "99", "is_owner": False}]
        )
        assert scheduled == ["99"]
        for _ in range(20):
            await asyncio.sleep(0)
            if "99" not in web_dashboard._allowed_user_name_inflight:
                break
        assert good.calls == 1
        assert web_dashboard.resolve_allowed_user_name(good, "99") == "F2X"
        # 이미 풀린 이름은 캐시에 기억돼 다시 조회하지 않는다
        assert web_dashboard.schedule_allowed_user_name_refresh(
            good, [{"id": "99", "name": "99", "is_owner": False}]
        ) == []
        assert good.calls == 1

    asyncio.run(run_success())
    web_dashboard.reset_allowed_user_name_cache()


def test_dashboard_14_5_mobile_search_fab_only_on_music_tab():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.0", authenticated=auth, bot_name="리마인"
        )
        # 기본 html data-tab="music" · 모바일에서 뮤직 탭이 아니면 FAB 를 숨기는 CSS 규칙
        assert '<html lang="ko" data-tab="music">' in page
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split(
            "/* ── Bot UI 12.0: 소식 탭", 1
        )[0]
        assert (
            'html:not([data-tab="music"]) .mobile-search-fab { display: none !important; }'
            in mobile
        )
        # activateTab 이 탭마다 html[data-tab] 을 갱신한다
        activate = page.split("function activateTab(name) {", 1)[1].split("\n  }", 1)[0]
        assert 'document.documentElement.setAttribute("data-tab", name);' in activate
        scripts = re.findall(r"<script>(.*?)</script>", page, re.S)
        for script in scripts:
            esprima.parseScript(script)

    # QuickJS: 탭을 바꾸면 html[data-tab] 이 따라 바뀐다 (admin → news → status → music)
    page = web_dashboard.render_dashboard_html(
        "Bot UI 15.0", authenticated=True, bot_name="리마인"
    )
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.0"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.0", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock)
    assert errors == [], f"dashboard boot threw: {errors}"
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "music"
    for tab in ("admin", "news", "status", "music"):
        ctx.eval(
            "Array.prototype.slice.call(document.querySelectorAll('.mtab[data-tab]'))"
            ".filter(function (b) { return b.getAttribute('data-tab') === '" + tab + "'; })[0].click()"
        )
        assert ctx.eval("document.documentElement.getAttribute('data-tab')") == tab
        assert ctx.eval(
            "!document.querySelector('[data-panel=\"" + tab + "\"]').hidden"
        ) is True
        assert ctx.eval(
            "document.querySelector('[data-panel=\"" + tab + "\"]').hidden"
        ) is False


# ---------------------------------------------------------------------------
# Bot UI 15.1 — One UI 폴드 38:62 · 앱 셸 고정 · 인라인 가사 여백 · 가사 단일 활성 · 전체화면 전용 프리블러
# ---------------------------------------------------------------------------
def test_dashboard_15_1_fold_one_ui_38_62_split_bottom_search_pill_and_shell_lock():
    import esprima

    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    shell_head = "@media (min-width: 641px) {"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.1", authenticated=auth, bot_name="리마인"
        )
        fold_css = page.split(fold_head, 1)[1].split("/* ── 휴대폰 (≤ 640px)", 1)[0]

        # 1) Bot UI 15.3: 폴드 기본은 64px 레일(--side-w: 64px) · 오른쪽 판은 항상 margin-left: 64px 고정
        assert "--side-w: 64px;" in fold_css
        assert 'html[data-fold-rail="open"] { --side-w: min(300px, 38vw); }' in fold_css
        assert ".main-col { margin-left: 64px;" in fold_css
        # PC(≥1025px) · 휴대폰(≤640px) 블록에는 새 폴드 규칙이 전혀 없다
        desktop = page.split("@media (min-width: 1025px) {", 1)[1].split(
            "@media (min-width: 1025px) and (max-width: 1360px)", 1
        )[0]
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split(
            "/* ── Bot UI 12.0: 소식 탭", 1
        )[0]
        for other in (desktop, mobile):
            assert "max(240px, 38%)" not in other
            assert "min(300px, 38vw)" not in other
            assert "calc(var(--side-w) - 28px)" not in other
            assert ".sidebar .nav-btn" not in other
            assert "--glass-alpha" not in other

        # 2) 둥근 알약 내비게이션 행 + Bot UI 15.4 무채색 미니멀 아이콘(40px) + 활성은 글래스 캡슐 (탭 순서: 뮤직 · 가사 · 소식 · 상태 · 관리)
        nav_btn = _indented_css_rule(fold_css, ".sidebar .nav-btn")
        assert "padding: 0 0 0 2px;" in nav_btn
        assert "border-radius: 999px;" in nav_btn
        assert "font-size: 13.5px;" in nav_btn
        assert "min-height: 48px;" in nav_btn
        badge = _indented_css_rule(fold_css, ".sidebar .nav-btn svg")
        assert "width: 40px; height: 40px; flex: 0 0 40px;" in badge
        assert "border-radius: 50%; color: #f2f4f8; background: rgba(255,255,255,0.08);" in badge
        assert "stroke-width: 1.8;" in badge
        assert '[data-theme="light"] .sidebar .nav-btn svg { color: #1c1e24; background: rgba(0,0,0,0.06); }' in fold_css
        assert '.sidebar .nav-btn.active svg { color: #ffffff; background: transparent; }' in fold_css
        # 예전 무지개 원형 배지 색(#2f7cf6 · #7c5cff · #34c759 · #0ea5a4 · #ff9500)은 폴드에서 완전히 빠졌다
        for rainbow in ("#2f7cf6", "#7c5cff", "#34c759", "#0ea5a4", "#ff9500"):
            assert rainbow not in fold_css, rainbow
        active = _indented_css_rule(fold_css, ".sidebar .nav-btn.active")
        assert "background: transparent;" in active
        assert '[data-theme="light"] .sidebar .nav-btn.active { background: transparent; color: #0f172a; }' in fold_css
        pill_151 = _indented_css_rule(fold_css, ".sidebar .nav-glass-pill")
        assert "display: block;" in pill_151 and "border-radius: 999px;" in pill_151

        # 3) 왼쪽 판 아래 떠 있는 검색 알약(42px) · 결과는 오른쪽 판 위 둥근 카드
        search_shell = _indented_css_rule(fold_css, ".topbar .search-shell")
        assert "position: fixed;" in search_shell
        assert "left: 14px;" in search_shell
        assert "bottom: calc(var(--player-h, 72px) + 14px);" in search_shell
        assert "width: calc(var(--side-w) - 28px);" in search_shell
        search_form = _indented_css_rule(fold_css, ".topbar .search-shell .search-form")
        assert "height: 42px;" in search_form and "border-radius: 999px;" in search_form
        assert '.topbar .search-shell .search-form::before { content: "🔍";' in fold_css
        results = _indented_css_rule(fold_css, ".topbar .search-shell .search-results-panel")
        assert "position: fixed;" in results
        assert "left: calc(var(--side-w) + 16px); right: 16px;" in results
        assert "border-radius: 20px;" in results

        # 4) 오른쪽 62% 둥근 카드 + 폴드 뮤직 탭 한 화면 맞춤(가사가 남은 높이를 채운다)
        card = _indented_css_rule(fold_css, ".content .card")
        assert "padding: 14px 16px; border-radius: 22px;" in card
        assert 'html[data-lyrics="1"][data-tab="music"] .content {' in fold_css
        assert "height: calc(100dvh - var(--player-h, 72px) - 58px);" in fold_css
        assert "html[data-lyrics=\"1\"][data-tab=\"music\"] #panel-music .lyrics-list," in fold_css
        # 인라인 가사는 빈 검정 없이 18px 40px 여백 · 전체화면은 뷰포트 높이 기준 clamp(64px, 28vh, 220px)
        base_list = page.split("\n.lyrics-list {", 1)[1].split("}", 1)[0]
        assert "padding: 6px 8px; padding-block: 18px 40px;" in base_list
        fs_list = page.split("#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list,", 1)[1].split("}", 1)[0]
        assert "padding-block: clamp(64px, 28vh, 220px);" in fs_list
        fold_list = _indented_css_rule(fold_css, ".content .lyrics-list")
        assert "padding-block: 14px 34px;" in fold_list

        # 5) 바깥 앱 셸 고정(>640px 미디어) — 왼쪽 사이드바는 스크롤되지 않고 오른쪽 .content 만 스크롤
        assert shell_head in page
        assert page.index(fold_head) < page.index(shell_head) < page.index("/* ── 휴대폰 (≤ 640px)")
        shell_css = page.split(shell_head, 1)[1].split("/* ── 휴대폰 (≤ 640px)", 1)[0]
        assert "html, body { height: 100%; overflow: hidden; }" in shell_css
        assert ".app { height: 100vh; height: 100dvh; min-height: 0; overflow: hidden; }" in shell_css
        assert ".main-col { height: 100vh; height: 100dvh; min-height: 0; overflow: hidden; }" in shell_css
        assert ".content { flex: 1 1 auto; min-height: 0; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; -webkit-overflow-scrolling: touch; }" in shell_css
        assert "overflow-y: auto" not in mobile.split(shell_head, 1)[0][-200:]

        # 6) JS — 폴드 검색 알약 안내문 교체
        assert "var SEARCH_PLACEHOLDER_WIDE = \"노래 제목, 아티스트 또는 YouTube URL 검색...\";" in page
        assert "var SEARCH_PLACEHOLDER_FOLD = \"노래 · 아티스트 검색\";" in page
        assert "function syncFoldSearchPlaceholder() {" in page
        assert "syncFoldSearchPlaceholder();" in page
        assert 'window.addEventListener("resize", syncFoldSearchPlaceholder);' in page

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)

    # QuickJS 부팅 스모크 — 폴드(900px)에서는 짧은 안내문, 데스크톱(1400px)에서는 원래 안내문
    page = web_dashboard.render_dashboard_html("Bot UI 15.1", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.1"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.1", "last_seen": None},
    }
    ctx_fold, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], f"fold boot threw: {errors}"
    assert ctx_fold.eval("__el('search-input').getAttribute('placeholder')") == "노래 · 아티스트 검색"
    ctx_wide, errors2 = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors2 == [], f"desktop boot threw: {errors2}"
    assert ctx_wide.eval("__el('search-input').getAttribute('placeholder')") == "노래 제목, 아티스트 또는 YouTube URL 검색..."


def test_dashboard_15_1_lyric_click_keeps_only_one_active_line_and_updates_optimistically():
    page = web_dashboard.render_dashboard_html("Bot UI 15.1", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.1", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
        "/api/action": {"ok": True, "action": "seek", "message": "위치를 옮겼어요."},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock)
    assert errors == [], f"dashboard boot threw: {errors}"
    assert ctx.eval("__el('lyrics-list').children.length") == 3
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1

    ctx.eval(
        "window.__origFetch = fetch; window.__fetchBodies = [];"
        "fetch = function (url, opts) {"
        "  window.__fetchBodies.push({ url: String(url), body: (opts && opts.body) ? String(opts.body) : '' });"
        "  return window.__origFetch(url, opts);"
        "};"
    )
    # 1) 줄 0 클릭 → 즉시 그 줄만 활성
    ctx.eval("__el('lyrics-list').children[0].click()")
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1
    assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is True
    _lyrics_run_pending(ctx)

    # 2) 줄 2 클릭 → 기다리지 않고(optimistic) 즉시 줄 2만 활성 + 경과 시간도 0:12 로 표시
    ctx.eval("__el('lyrics-list').children[2].click()")
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1
    assert ctx.eval("__el('lyrics-list').children[2].classList.contains('is-active')") is True
    assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is False
    assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is False
    assert ctx.eval("__text('elapsed')") == "0:12"
    _lyrics_run_pending(ctx)
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1
    assert ctx.eval("__el('lyrics-list').children[2].classList.contains('is-active')") is True
    bodies = json.loads(ctx.eval("JSON.stringify(window.__fetchBodies || [])"))
    seek_calls = [
        item for item in bodies
        if item["url"].split("?")[0] == "/api/action" and '"action":"seek"' in item["body"]
    ]
    assert seek_calls and json.loads(seek_calls[-1]["body"])["position_seconds"] == 12.0

    # 3) 활성 인덱스가 어긋난 상태(리사이즈·전체화면 전환)를 흉내 내도 두 줄이 동시에 켜지지 않는다
    ctx.eval("__el('lyrics-list').children[0].classList.add('is-active')")
    ctx.eval("window.dispatchEvent({ type: 'resize' })")
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1
    assert ctx.eval("__el('lyrics-list').children[2].classList.contains('is-active')") is True
    assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is False


def test_dashboard_15_1_fullscreen_lyrics_dedicated_preblur_bg_and_objecturl_revoke():
    page = web_dashboard.render_dashboard_html("Bot UI 15.1", authenticated=True, bot_name="리마인")
    payload = _lyrics_playing_status_payload(position=1.2)
    payload["player"]["current"]["thumbnail"] = "https://example.com/art1.jpg"
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.1", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
        "/api/action": {"ok": True, "action": "seek", "message": "위치를 옮겼어요."},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_ambient_blur": "0"}, mock_responses=mock
    )
    assert errors == [], f"dashboard boot threw: {errors}"

    # 오프스크린 캔버스 프리블러를 동기로 굽도록 Image·URL 스텁을 테스트용으로 바꾼다
    ctx.eval(
        "(function () {"
        "  window.__objURLs = { created: [], revoked: [] };"
        "  URL.createObjectURL = function (blob) {"
        "    var u = 'blob:lyrics-test-' + (window.__objURLs.created.length + 1);"
        "    window.__objURLs.created.push(u); return u;"
        "  };"
        "  URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };"
        "  var SyncImage = function () {"
        "    var self = this; self.onload = null; self.onerror = null;"
        "    self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';"
        "    Object.defineProperty(self, 'src', {"
        "      get: function () { return self._src; },"
        "      set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } }"
        "    });"
        "  };"
        "  globalThis.Image = SyncImage; window.Image = SyncImage;"
        "})();"
    )

    # 1) 전체화면 열기 → 전용 프리블러 블롭이 한 번 구워져 #ambient-lyrics 에 깔린다 (대시보드 블러 강도와 무관)
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("blob:lyrics-test-1") >= 0
    created = json.loads(ctx.eval("JSON.stringify(window.__objURLs.created)"))
    assert created == ["blob:lyrics-test-1"]

    # 2) 전체화면 닫기 → 레이어만 숨기고 현재 곡 블롭은 캐시 유지 (아직 revoke 안 함)
    ctx.eval("__el('lyrics-fs-exit-btn').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") is None
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is False
    assert json.loads(ctx.eval("JSON.stringify(window.__objURLs.revoked)")) == []

    # 3) 다시 열기 → 다시 굽지 않고 같은 블롭을 그대로 보여 준다
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    assert json.loads(ctx.eval("JSON.stringify(window.__objURLs.created)")) == ["blob:lyrics-test-1"]

    # 4) 곡이 바뀌면(다음 상태 폴링) 이전 블롭을 revoke 하고 새 곡 블롭을 굽는다
    payload2 = _lyrics_playing_status_payload(title="다른 곡", position=0.5)
    payload2["player"]["current"]["thumbnail"] = "https://example.com/art2.jpg"
    ctx.eval("__setMock('/api/status', " + json.dumps(payload2, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {"
        "  var __t = window.__timers.list[__i];"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }"
        "}"
    )
    _lyrics_run_pending(ctx)
    assert json.loads(ctx.eval("JSON.stringify(window.__objURLs.created)")) == ["blob:lyrics-test-1", "blob:lyrics-test-2"]
    revoked = json.loads(ctx.eval("JSON.stringify(window.__objURLs.revoked)"))
    assert "blob:lyrics-test-1" in revoked
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("blob:lyrics-test-2") >= 0
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True

    # 5) 페이지를 떠날 때(beforeunload) 남은 블롭까지 회수한다
    ctx.eval("window.dispatchEvent({ type: 'beforeunload' })")
    revoked = json.loads(ctx.eval("JSON.stringify(window.__objURLs.revoked)"))
    assert "blob:lyrics-test-2" in revoked
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is False

    # 6) Bot UI 17.0: 저사양 lite 모드 제거 — botui_perf_mode=lite 저장값은 무시되고,
    #    리퀴드 글래스를 꺼도(html[data-glass="off"]) 앰비언트 배경·가사 배경 블러는 그대로 동작한다
    ctx_lite, errors_lite = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_perf_mode": "lite", "botui_glass_enabled": "0", "botui_ambient_blur": "0"}, mock_responses=mock
    )
    assert errors_lite == [], f"glass-off boot threw: {errors_lite}"
    assert ctx_lite.eval("document.documentElement.getAttribute('data-perf')") is None
    assert ctx_lite.eval("document.documentElement.getAttribute('data-glass')") == "off"
    ctx_lite.eval(
        "window.__objURLs = { created: [], revoked: [] };"
        "URL.createObjectURL = function () { var u = 'blob:glassoff-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };"
        "URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };"
        "var SyncImage = function () { var self = this; self.onload = null; self.onerror = null;"
        "  self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';"
        "  Object.defineProperty(self, 'src', { get: function () { return self._src; },"
        "    set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } } }); };"
        "globalThis.Image = SyncImage; window.Image = SyncImage;"
    )
    ctx_lite.eval("__el('lyrics-fullscreen-btn').click()")
    _lyrics_run_pending(ctx_lite)
    assert ctx_lite.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    assert ctx_lite.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    bg6 = str(ctx_lite.eval("String(__el('ambient-lyrics').style.backgroundImage)"))
    assert bg6 and (bg6.find("https://example.com/art1.jpg") >= 0 or bg6.find("blob:glassoff-") >= 0)
    # 리퀴드 글래스가 꺼져 있어도 가사 배경 블러(캔버스)는 그대로 굽는다
    assert len(json.loads(ctx_lite.eval("JSON.stringify(window.__objURLs.created)"))) >= 1


# ---------------------------------------------------------------------------
# Bot UI 15.2 — 폴드(641~1024px) 접이식 64px 레일 · 떠 있는 둥근 드로어 · 스와이프 · 무채색 아이콘 · 블러 픽스 · 설정 글씨 확대
# ---------------------------------------------------------------------------
def test_dashboard_15_2_fold_collapsible_rail_drawer_blur_monochrome_and_settings_type():
    import esprima

    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    fold_end = "/* ── Bot UI 15.1: 데스크톱·폴드(>640px)"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html(
            "Bot UI 15.4", authenticated=auth, bot_name="리마인"
        )
        fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]

        # 1) 폴드 전용 상태 변수 — PC(≥1025px) · 휴대폰(≤640px) 규칙은 그대로
        assert page.count(fold_head) == 1
        assert page.index(fold_head) < page.index(fold_end) < page.index("/* ── 휴대폰 (≤ 640px)")
        desktop = page.split("@media (min-width: 1025px) {", 1)[1].split(
            "@media (min-width: 1025px) and (max-width: 1360px)", 1
        )[0]
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split(
            "/* ── Bot UI 12.0: 소식 탭", 1
        )[0]
        for other in (desktop, mobile):
            assert "data-fold-rail" not in other
            assert "fold-rail-toggle" not in other
            assert "fold-rail-search" not in other
            assert "fold-rail-backdrop" not in other
        # 폴드 전용 컨트롤은 기본적으로 모든 화면에서 숨김 (폴드 미디어 안에서만 켜진다)
        assert ".fold-rail-toggle, .fold-rail-search, .fold-rail-backdrop { display: none; }" in page

        # 2) 접힘 = 64px 세로 아이콘 레일 (--side-w: 64px) · 펼침 = min(300px, 38vw) 플로팅 드로어
        assert 'html[data-fold-rail="collapsed"] { --side-w: 64px; }' in fold_css
        assert 'html[data-fold-rail="open"] { --side-w: min(300px, 38vw); }' in fold_css
        rail_main = _indented_css_rule(fold_css, "html[data-fold-rail] .main-col")
        # Bot UI 15.3: 오른쪽 판은 항상 64px 고정 · margin-left/width/padding 전환 없음
        assert "margin-left: 64px;" in rail_main
        assert "transition: none;" in rail_main
        assert "margin-left 0.28s" not in fold_css
        # Bot UI 15.4: 접힘 = 같은 레이아웃에서 오른쪽 끝만 clip-path 로 64px 까지 잘라 낸 레일
        # (통째로 밀어내던 translate3d(-108%) · .fold-rail-closing · foldDrawerIn 삭제)
        collapsed_sidebar = _indented_css_rule(fold_css, 'html[data-fold-rail="collapsed"] .sidebar')
        assert "clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);" in collapsed_sidebar
        assert "-webkit-clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);" in collapsed_sidebar
        assert "transform: translate3d(0, 0, 0);" in collapsed_sidebar
        assert "overflow-y: hidden;" in collapsed_sidebar
        assert "translate3d(-108%" not in fold_css
        assert "fold-rail-closing" not in fold_css
        assert "@keyframes foldDrawerIn" not in fold_css
        # 접힘에서 펼침 전용 라벨 층(브랜드·메뉴 글씨·프로필·서버·안내)은 opacity 0 으로 함께 사라진다
        assert 'html[data-fold-rail="collapsed"] .sidebar .brand,' in fold_css
        assert 'html[data-fold-rail="collapsed"] .sidebar .nav-text,' not in fold_css
        # 빨간 알림 점(.nav-dot)은 .nav-text 안에 있어서 .nav-text 를 opacity 0 으로 죽이면 같이 사라진다 —
        # 메뉴 글씨는 clip-path 가장자리에 쏠리고, 점은 아이콘 모서리에 남는다
        nav_dot_154 = _indented_css_rule(fold_css, ".sidebar .nav-btn .nav-dot")
        assert "position: absolute; left: 33px; top: 4px;" in nav_dot_154
        assert 'html[data-fold-rail="collapsed"] .sidebar .side-foot,' in fold_css
        assert 'html[data-fold-rail="collapsed"] .sidebar .side-label,' in fold_css
        assert 'html[data-fold-rail="collapsed"] .sidebar .guild-wrap,' in fold_css
        collapsed_labels = _indented_css_rule(
            fold_css,
            'html[data-fold-rail="collapsed"] .sidebar .brand,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .side-foot,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .side-label,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .guild-wrap,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .side-guide',
        )
        assert "opacity: 0; pointer-events: none;" in collapsed_labels
        # 레일 아이콘은 열림·접힘이 같은 40px 원형 그대로 (레이아웃 재배치 0 — 레일이 화면 밖으로 사라지지 않는다)
        rail_icon = _indented_css_rule(fold_css, ".sidebar .nav-btn svg")
        assert "width: 40px; height: 40px; flex: 0 0 40px; padding: 10px;" in rail_icon
        # 폴드 레일·드로어는 같은 상자 하나 — 열림/접힘 모두 같은 top·left·width 를 쓴다
        rail_shell = _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")
        assert "top: 10px; left: 0; bottom: calc(var(--player-h, 72px) + 10px);" in rail_shell
        assert "width: min(300px, 38vw);" in rail_shell
        assert "z-index: 40;" in rail_shell
        assert "clip-path: inset(0 0 0 0 round 22px);" in rail_shell
        assert "transform: translate3d(10px, 0, 0);" in rail_shell
        assert "transition: clip-path 260ms cubic-bezier(0.22, 1, 0.36, 1)," in rail_shell

        # 3) 펼침 = 화면 왼쪽에서 10px 띄운 둥근 One UI 드로어(Liquid Glass) + 딤 배경 (바깥 탭으로 닫기)
        open_sidebar = _indented_css_rule(fold_css, 'html[data-fold-rail="open"] .sidebar')
        assert "clip-path: inset(0 0 0 0 round 22px);" in open_sidebar
        assert "transform: translate3d(10px, 0, 0);" in open_sidebar
        assert "border-radius: 22px;" in open_sidebar
        backdrop = _indented_css_rule(fold_css, ".fold-rail-backdrop")
        assert "display: block; position: fixed;" in backdrop
        assert "opacity: 0; pointer-events: none;" in backdrop
        assert 'html[data-fold-rail="open"] .fold-rail-backdrop { opacity: 1; pointer-events: auto; }' in fold_css
        # 검색 결과 패널은 접힘·펼침 어느 쪽에서도 오른쪽 판 안에 들어온다
        results = _indented_css_rule(fold_css, ".topbar .search-shell .search-results-panel")
        assert "left: calc(var(--side-w) + 16px); right: 16px;" in results
        assert 'html[data-fold-rail="open"] .topbar .search-shell .search-results-panel { left: calc(var(--side-w) + 26px); }' in fold_css

        # 4) 블러 픽스 — 불투명 단색 덮어쓰기 제거 + -webkit-/표준 backdrop-filter 둘 다 적용
        assert "background: #ffffff" not in fold_css
        assert "var(--surface-topbar-solid)" not in fold_css
        blur_decl = "backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);"
        webkit_blur_decl = "-webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);"
        card_rule = _indented_css_rule(fold_css, ".content .card")
        assert blur_decl in card_rule and webkit_blur_decl in card_rule
        assert '[data-theme="light"] .content .card {\n    background: rgba(255, 255, 255, var(--glass-alpha, 0.62));' in fold_css
        search_form_rule = _indented_css_rule(fold_css, ".topbar .search-shell .search-form")
        assert "background: rgba(24, 26, 32, var(--glass-alpha, 0.58));" in search_form_rule
        assert blur_decl in search_form_rule and webkit_blur_decl in search_form_rule
        assert "background: var(--surface-dropdown);" in results
        assert blur_decl in results and webkit_blur_decl in results
        rail_shell_rule = _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")
        assert "background: rgba(24, 26, 32, var(--glass-alpha, 0.58));" in rail_shell_rule
        assert "border: 1px solid rgba(255,255,255,0.14);" in rail_shell_rule
        assert "inset 0 1px 0 rgba(255,255,255,0.22)" in rail_shell_rule
        assert blur_decl in rail_shell_rule and webkit_blur_decl in rail_shell_rule
        # 유리 블러 슬라이더 값이 폴드 표면에도 반영된다 (--glass-blur-px)
        assert 'document.documentElement.style.setProperty("--glass-blur-px", value + "px");' in page
        assert 'document.documentElement.style.setProperty("--glass-blur-px", "0px");' in page
        # Bot UI 17.0: 저사양 lite 폴드 규칙 제거 — 리퀴드 글래스 끄기(html[data-glass="off"])가 폴드 표면 블러·광택도 끈다
        assert "data-perf" not in fold_css
        assert 'html[data-glass="off"][data-fold-rail] .sidebar,' in page
        assert 'html[data-glass="off"][data-fold-rail] .content .card,' in page
        assert 'html[data-glass="off"][data-fold-rail] .fold-rail-search' in page

        # 5) 무채색 미니멀 아이콘 (레인보우 배지 제거 · stroke-width 1.8 · 뉴트럴 원형 컨테이너)
        assert "rgba(255,255,255,0.08)" in fold_css and "rgba(0,0,0,0.06)" in fold_css
        assert "#f2f4f8" in fold_css and "#1c1e24" in fold_css
        assert "stroke-width: 1.8;" in fold_css
        for rainbow in ("#2f7cf6", "#7c5cff", "#34c759", "#0ea5a4", "#ff9500"):
            assert rainbow not in fold_css, rainbow
        assert 'class="nav-lyrics-emoji"' not in page
        settings_btn_html = page.split('id="settings-btn"', 1)[1].split("</button>", 1)[0]
        assert 'class="side-settings-gear"' in settings_btn_html
        assert "⚙️" not in settings_btn_html
        assert settings_btn_html.rstrip().endswith("설정")
        gear_rule = _indented_css_rule(fold_css, ".sidebar .side-settings-btn svg")
        assert "border-radius: 50%; color: #f2f4f8; background: rgba(255,255,255,0.08); stroke-width: 1.8;" in gear_rule
        # 빨간 알림 점(소식 · 관리 페이지 업데이트)은 접힌 레일에서도 아이콘 모서리에 남는다
        assert 'id="news-dot"' in page and 'id="admin-update-dot"' in page
        nav_dot = _indented_css_rule(fold_css, ".sidebar .nav-btn .nav-dot")
        assert "position: absolute; left: 33px; top: 4px;" in nav_dot
        # Bot UI 15.4: 접힘은 라벨을 재배치(font-size: 0 · display: none)하지 않고 clip-path 로 잘라 낸다
        assert "font-size: 0;" not in fold_css

        # 6) ☰ 토글 · 🔍 검색 아이콘 · 딤 배경 마크업 + 탭 파란 사각 플래시 제거
        assert 'class="fold-rail-toggle" id="fold-rail-toggle" aria-label="내비게이션 펼치기" aria-expanded="false" aria-controls="dashboard-sidebar"' in page
        assert '<span aria-hidden="true">☰</span>' in page
        assert 'id="dashboard-sidebar"' in page
        assert 'class="fold-rail-backdrop" id="fold-rail-backdrop" aria-hidden="true"' in page
        assert 'class="fold-rail-search" id="fold-rail-search"' in page
        assert 'html[data-fold-rail="collapsed"] .topbar .search-shell .search-form { display: none; }' in fold_css
        assert 'html[data-fold-rail="collapsed"] .fold-rail-search { display: inline-flex; }' in fold_css
        rail_search = _indented_css_rule(fold_css, ".fold-rail-search")
        assert "width: 44px; height: 44px; flex: 0 0 44px;" in rail_search
        assert blur_decl in rail_search and webkit_blur_decl in rail_search
        # 닫히는 동안 검색 알약이 레일 폭까지 함께 줄어든다 (data-fold-rail-transition="closing")
        assert 'html[data-fold-rail="collapsed"][data-fold-rail-transition="closing"] .topbar .search-shell .search-form { display: flex; }' in fold_css
        assert 'html[data-fold-rail="collapsed"][data-fold-rail-transition="closing"] .fold-rail-search { display: none; }' in fold_css
        # 탭 파란 사각 플래시 제거 — .nav button · ☰ · 🔍 · 딤 배경
        assert ".nav button, .nav-btn, #fold-rail-toggle, #fold-rail-search, .fold-rail-backdrop { -webkit-tap-highlight-color: transparent; }" in page
        for sel in (".sidebar .nav-btn", ".fold-rail-toggle", ".fold-rail-search", ".fold-rail-backdrop"):
            assert "-webkit-tap-highlight-color: transparent;" in _indented_css_rule(fold_css, sel), sel

        # 7) JS — localStorage 키 · 기본값 collapsed · 스와이프 임계값/기울기 · Esc · 바깥 탭
        assert 'var FOLD_RAIL_KEY = "botui_fold_rail";' in page
        assert "var FOLD_RAIL_MIN = 641;" in page and "var FOLD_RAIL_MAX = 1024;" in page
        assert "var FOLD_RAIL_SWIPE_MIN_DX = 52;" in page
        assert "var FOLD_RAIL_SWIPE_SLOPE = 1.4;" in page
        assert 'return saved === "open" ? "open" : "collapsed";' in page
        assert 'applyFoldRail(readFoldRailPref(), false);' in page
        assert 'foldRailToggle.addEventListener("click", function () { toggleFoldRail(); });' in page
        assert 'foldRailBackdrop.addEventListener("click", function () { applyFoldRail("collapsed", true); });' in page
        assert 'document.addEventListener("touchstart", function (ev) {' in page
        assert 'document.addEventListener("touchend", function (ev) {' in page
        assert 'if (Math.abs(dx) <= FOLD_RAIL_SWIPE_MIN_DX) { return; }' in page
        assert 'if (Math.abs(dx) <= Math.abs(dy) * FOLD_RAIL_SWIPE_SLOPE) { return; }' in page
        assert 'if (ev.key !== "Escape") { return; }' in page

        # 8) 설정 창 글씨 확대 (제목 19px · 섹션 14px · 조작부 13~14px · 설명 12.5px / 1.45)
        assert "#settings-modal .settings-head h2 { font-size: 19px; font-weight: 800; line-height: 1.25; }" in page
        assert "#settings-modal .settings-section h3 { font-size: 14px; font-weight: 800; color: var(--text);" in page
        assert "#settings-modal .ambient-control-head { font-size: 14px; font-weight: 700; line-height: 1.35; }" in page
        assert "#settings-modal .ambient-value { font-size: 13px; }" in page
        assert "#settings-modal .theme-opt, #settings-modal .motion-opt { font-size: 14px; padding: 10px 6px; }" in page
        assert "#settings-modal #lyric-weight-seg .lyric-weight-opt { font-size: 13px; padding: 10px 2px; }" in page
        assert "#settings-modal .glass-toggle-title { font-size: 14px; }" in page
        assert "#settings-modal .glass-toggle-desc { font-size: 12.5px; line-height: 1.45; }" in page
        assert "#settings-modal .settings-note, #settings-modal .motion-hint, #settings-modal .lyric-style-hint { font-size: 12.5px; line-height: 1.45; }" in page
        assert "#settings-modal .settings-login, #settings-modal .settings-logout { height: 44px; font-size: 14px; font-weight: 800; }" in page

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)


def test_dashboard_15_2_fold_rail_quickjs_toggle_persist_esc_swipe_and_slider_ignore():
    page = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.4"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.4", "last_seen": None},
    }
    helper = (
        "(function () {"
        "  window.__swipe = function (target, x0, y0, x1, y1) {"
        "    document.dispatchEvent({ type: 'touchstart', touches: [{ clientX: x0, clientY: y0 }], target: target, preventDefault: function () {} });"
        "    document.dispatchEvent({ type: 'touchend', changedTouches: [{ clientX: x1, clientY: y1 }], target: target, preventDefault: function () {} });"
        "  };"
        "  window.__rail = function () { return document.documentElement.getAttribute('data-fold-rail'); };"
        "  window.__stored = function () { return localStorage.getItem('botui_fold_rail'); };"
        "})();"
    )

    # 1) 폴드(900px) 첫 부팅 → 기본값 collapsed (localStorage 비어 있음, 아직 저장하지 않는다)
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], f"fold 900 boot threw: {errors}"
    ctx.eval(helper)
    assert ctx.eval("window.__rail()") == "collapsed"
    assert ctx.eval("window.__stored()") is None
    assert ctx.eval("__el('fold-rail-toggle').getAttribute('aria-expanded')") == "false"
    assert ctx.eval("__el('fold-rail-toggle').getAttribute('aria-label')") == "내비게이션 펼치기"

    # 2) ☰ 토글 → open + localStorage 저장, 다시 누르면 collapsed + 저장
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("window.__rail()") == "open"
    assert ctx.eval("window.__stored()") == "open"
    assert ctx.eval("__el('fold-rail-toggle').getAttribute('aria-expanded')") == "true"
    assert ctx.eval("__el('fold-rail-toggle').getAttribute('aria-label')") == "내비게이션 접기"
    assert ctx.eval("__el('fold-rail-backdrop').getAttribute('aria-hidden')") == "false"
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("window.__rail()") == "collapsed"
    assert ctx.eval("window.__stored()") == "collapsed"

    # 3) Esc → 열린 드로어 닫힘 (이미 접혀 있으면 그대로)
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("window.__rail()") == "open"
    ctx.eval("document.dispatchEvent({ type: 'keydown', key: 'Escape' });")
    assert ctx.eval("window.__rail()") == "collapsed"
    assert ctx.eval("window.__stored()") == "collapsed"

    # 4) 오른쪽 스와이프 (빈 오른쪽 판) → 열림 · 왼쪽 스와이프 → 접힘
    ctx.eval("window.__swipe(document.querySelector('.content'), 120, 400, 240, 408);")
    assert ctx.eval("window.__rail()") == "open"
    assert ctx.eval("window.__stored()") == "open"
    ctx.eval("window.__swipe(document.querySelector('.sidebar'), 260, 400, 140, 396);")
    assert ctx.eval("window.__rail()") == "collapsed"

    # 5) 세로로 더 많이 움직였거나 이동이 52px 이하이면 무시
    ctx.eval("window.__swipe(document.querySelector('.content'), 120, 400, 200, 480);")
    assert ctx.eval("window.__rail()") == "collapsed"
    ctx.eval("window.__swipe(document.querySelector('.content'), 120, 400, 160, 400);")
    assert ctx.eval("window.__rail()") == "collapsed"

    # 6) 슬라이더(input[type=range])·입력 위에서 시작한 스와이프는 양방향 모두 무시
    ctx.eval("window.__swipe(__el('crossfade-slider'), 120, 400, 260, 402);")
    assert ctx.eval("window.__rail()") == "collapsed"
    ctx.eval("window.__swipe(__el('search-input'), 120, 400, 260, 402);")
    assert ctx.eval("window.__rail()") == "collapsed"
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("window.__rail()") == "open"
    ctx.eval("window.__swipe(__el('ambient-blur-slider'), 320, 400, 160, 402);")
    assert ctx.eval("window.__rail()") == "open"
    # 버튼 위 오른쪽 스와이프는 '빈 공간'이 아니라서 열지 않는다
    ctx.eval("document.dispatchEvent({ type: 'keydown', key: 'Escape' });")
    assert ctx.eval("window.__rail()") == "collapsed"
    ctx.eval("window.__swipe(__el('search-btn'), 120, 400, 260, 402);")
    assert ctx.eval("window.__rail()") == "collapsed"

    # 7) 바깥 딤 배경 탭 → 닫힘 · 접힌 레일의 🔍 아이콘 → 열림
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("window.__rail()") == "open"
    ctx.eval("__el('fold-rail-backdrop').click()")
    assert ctx.eval("window.__rail()") == "collapsed"
    ctx.eval("__el('fold-rail-search').click()")
    assert ctx.eval("window.__rail()") == "open"
    assert ctx.eval("window.__stored()") == "open"

    # 8) 데스크톱(1400px)으로 넓히면 폴드 속성 제거 · 다시 폴드로 돌아오면 열림 상태 복원
    ctx.eval("window.innerWidth = 1400; window.dispatchEvent({ type: 'resize' });")
    assert ctx.eval("window.__rail()") is None
    ctx.eval("window.innerWidth = 900; window.dispatchEvent({ type: 'resize' });")
    assert ctx.eval("window.__rail()") == "open"

    # 9) 저장된 open 이 있으면 폴드 재부팅 때 바로 열림 · 데스크톱 부팅에는 폴드 속성이 없다
    ctx_open, errors_open = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_fold_rail": "open"}, mock_responses=mock, inner_width=900
    )
    assert errors_open == []
    assert ctx_open.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    ctx_wide, errors_wide = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_fold_rail": "open"}, mock_responses=mock, inner_width=1400
    )
    assert errors_wide == []
    assert ctx_wide.eval("document.documentElement.getAttribute('data-fold-rail')") is None
    ctx_phone, errors_phone = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=390)
    assert errors_phone == []
    assert ctx_phone.eval("document.documentElement.getAttribute('data-fold-rail')") is None
    # 데스크톱(1400px)에서 ☰ 를 눌러도 폴드 속성이 생기지 않는다
    ctx_wide.eval("__el('fold-rail-toggle').click()")
    assert ctx_wide.eval("document.documentElement.getAttribute('data-fold-rail')") is None


# ---------------------------------------------------------------------------
# Bot UI 15.3 — 폴드 120fps GPU 드로어(transform·opacity) · 리퀴드 글래스 복원 · 드로어 열린 채 스크롤 픽스
# ---------------------------------------------------------------------------
def test_dashboard_15_3_fold_gpu_drawer_liquid_glass_and_scrollable_pane():
    import esprima

    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    fold_end = "/* ── Bot UI 15.1: 데스크톱·폴드(>640px)"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=auth, bot_name="리마인")
        fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]

        # 1) Bot UI 15.4: 여닫기는 clip-path(오른쪽 끝) + transform(10px) + 라벨 opacity 만 260ms — 통째로 밀어내지 않는다
        rail_main = _indented_css_rule(fold_css, "html[data-fold-rail] .main-col")
        assert "margin-left: 64px;" in rail_main
        assert "transition: none;" in rail_main
        assert ".main-col { margin-left: 64px;" in fold_css
        # 15.2 가 transition 하던 geometry 속성이 폴드 드로어·레일·메인 판에서 사라졌다
        assert "transition: width 0.28s" not in fold_css
        assert "margin-left 0.28s" not in fold_css
        assert "padding 0.28s" not in fold_css
        rail_shell_rule = _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")
        assert "transition: clip-path 260ms cubic-bezier(0.22, 1, 0.36, 1)," in rail_shell_rule
        assert "transform 260ms cubic-bezier(0.22, 1, 0.36, 1)" in rail_shell_rule
        assert "border-radius 260ms cubic-bezier(0.22, 1, 0.36, 1)" in rail_shell_rule
        assert "transition: width" not in rail_shell_rule
        assert "transition: padding" not in rail_shell_rule
        assert "will-change: clip-path, transform;" in rail_shell_rule
        assert "will-change" not in rail_main
        open_rule = _indented_css_rule(fold_css, 'html[data-fold-rail="open"] .sidebar')
        assert "clip-path: inset(0 0 0 0 round 22px);" in open_rule
        assert "-webkit-clip-path: inset(0 0 0 0 round 22px);" in open_rule
        assert "transform: translate3d(10px, 0, 0);" in open_rule
        assert "border-radius: 22px;" in open_rule
        collapsed_rule = _indented_css_rule(fold_css, 'html[data-fold-rail="collapsed"] .sidebar')
        assert "clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);" in collapsed_rule
        assert "-webkit-clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);" in collapsed_rule
        assert "transform: translate3d(0, 0, 0);" in collapsed_rule
        # 레일 아이콘을 화면 밖으로 밀어내던 15.3 슬라이드·키프레임·closing 클래스는 완전히 사라졌다
        assert "translate3d(-108%" not in fold_css
        assert "foldDrawerIn" not in fold_css
        assert ".fold-rail-closing" not in fold_css
        assert "animation:" not in rail_shell_rule
        # 라벨 층은 opacity 260ms 로 함께 페이드 (재배치 없음)
        labels_rule = _indented_css_rule(
            fold_css,
            'html[data-fold-rail] .sidebar .brand,\n'
            '  html[data-fold-rail] .sidebar .side-foot,\n'
            '  html[data-fold-rail] .sidebar .side-label,\n'
            '  html[data-fold-rail] .sidebar .guild-wrap,\n'
            '  html[data-fold-rail] .sidebar .side-guide',
        )
        assert "opacity: 1;" in labels_rule
        assert "transition: opacity 260ms cubic-bezier(0.22, 1, 0.36, 1);" in labels_rule
        # 딤 배경은 opacity 만 240ms
        backdrop = _indented_css_rule(fold_css, ".fold-rail-backdrop")
        assert "transition: opacity 240ms ease;" in backdrop
        assert "touch-action: none;" in backdrop
        assert "overscroll-behavior: contain;" in backdrop
        # Bot UI 17.0: 저사양 lite 즉시 스냅 규칙은 사라졌다 — 닫힘 전환은 항상 260ms
        assert "data-perf" not in fold_css

        # 2) 폴드 Liquid Glass — 반투명 프로스트 + webkit/표준 saturate(1.45) 블러 + 스펙큘러 림
        assert "--glass-alpha-base: 0.58;" in fold_css
        assert '[data-theme="light"] { --glass-alpha-base: 0.62; }' in fold_css
        assert "--glass-alpha: calc(var(--glass-alpha-base) * var(--glass-alpha-scale));" in fold_css
        assert "--glass-alpha-scale: 1;" in fold_css
        assert "--glass-blur-px: 14px;" in fold_css
        wb_blur = "-webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);"
        std_blur = "backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);"
        card = _indented_css_rule(fold_css, ".content .card")
        assert "background: rgba(24, 26, 32, var(--glass-alpha, 0.58));" in card
        assert "border: 1px solid rgba(255,255,255,0.14);" in card
        assert "inset 0 1px 0 rgba(255,255,255,0.22)" in card
        assert wb_blur in card and std_blur in card
        light_card = _indented_css_rule(fold_css, '[data-theme="light"] .content .card')
        assert "background: rgba(255, 255, 255, var(--glass-alpha, 0.62));" in light_card
        assert "border-color: rgba(255,255,255,0.72);" in light_card
        assert "inset 0 1px 0 rgba(255,255,255,0.9)" in light_card
        news_rule = _indented_css_rule(
            fold_css,
            "html[data-fold-rail] .content .news-list,\n"
            "  html[data-fold-rail] .content .news-detail,\n"
            "  html[data-fold-rail] .content .status-page,\n"
            "  html[data-fold-rail] .content .stat-card",
        )
        assert "background: rgba(24, 26, 32, var(--glass-alpha, 0.58));" in news_rule
        assert "inset 0 1px 0 rgba(255,255,255,0.22)" in news_rule
        assert wb_blur in news_rule and std_blur in news_rule
        light_news = _indented_css_rule(
            fold_css,
            '[data-theme="light"][data-fold-rail] .content .news-list,\n'
            '  [data-theme="light"][data-fold-rail] .content .news-detail,\n'
            '  [data-theme="light"][data-fold-rail] .content .status-page,\n'
            '  [data-theme="light"][data-fold-rail] .content .stat-card',
        )
        assert "background: rgba(255, 255, 255, var(--glass-alpha, 0.62));" in light_news
        assert "inset 0 1px 0 rgba(255,255,255,0.9)" in light_news
        rail_shell = _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")
        assert "background: rgba(24, 26, 32, var(--glass-alpha, 0.58));" in rail_shell
        assert "border: 1px solid rgba(255,255,255,0.14);" in rail_shell
        assert "inset 0 1px 0 rgba(255,255,255,0.22)" in rail_shell
        assert wb_blur in rail_shell and std_blur in rail_shell
        # 열림·접힘이 같은 상자 하나라 Liquid Glass 표면도 하나 (접힘은 같은 표면을 clip-path 로 잘라 보여 준다)
        light_rail = _indented_css_rule(fold_css, '[data-theme="light"][data-fold-rail] .sidebar')
        assert "background: rgba(255, 255, 255, var(--glass-alpha, 0.62));" in light_rail
        assert "border-color: rgba(255,255,255,0.72);" in light_rail
        # 폴드 활성 글래스 캡슐(#nav-glass-pill) — 스펙큘러 테두리 + 위쪽 안쪽 하이라이트 + 은은한 글래스 그라데이션
        # (Bot UI 16.0: 바깥 .sidebar 블러 안의 중첩 backdrop-filter 를 뺐다 — 블러 없이 반짝임만 유지)
        pill = _indented_css_rule(fold_css, ".sidebar .nav-glass-pill")
        assert "display: block;" in pill and "border-radius: 999px;" in pill
        assert "border: 1px solid rgba(255,255,255,0.28);" in pill
        assert "inset 0 1px 0 rgba(255,255,255,0.55)" in pill
        assert "linear-gradient(135deg, rgba(255,255,255,0.24) 0%" in pill
        assert "backdrop-filter:" not in pill
        assert "will-change: transform;" in pill
        assert "width 260ms cubic-bezier(0.22, 1, 0.36, 1)" in pill
        light_pill = _indented_css_rule(fold_css, '[data-theme="light"] .sidebar .nav-glass-pill')
        assert "linear-gradient(135deg, rgba(255,255,255,0.85) 0%" in light_pill
        search_form = _indented_css_rule(fold_css, ".topbar .search-shell .search-form")
        assert "background: rgba(24, 26, 32, var(--glass-alpha, 0.58));" in search_form
        assert "border: 1px solid rgba(255,255,255,0.14);" in search_form
        assert "inset 0 1px 0 rgba(255,255,255,0.22)" in search_form
        assert wb_blur in search_form and std_blur in search_form
        rail_search = _indented_css_rule(fold_css, ".fold-rail-search")
        assert "background: rgba(24, 26, 32, var(--glass-alpha, 0.58));" in rail_search
        assert "inset 0 1px 0 rgba(255,255,255,0.22)" in rail_search
        assert wb_blur in rail_search and std_blur in rail_search
        # 유리 투명도 슬라이더가 --glass-alpha-scale 을 조절
        assert 'rootStyle.setProperty("--glass-alpha-scale", scale.toFixed(3));' in page
        assert 'rootStyle.removeProperty("--glass-alpha-scale");' in page
        # Bot UI 17.0: 리퀴드 글래스 끄기 — 폴드 표면 블러·광택 끄기 (lite 모드 대체)
        glass_off = page.split('/* ── Bot UI 17.0: 리퀴드 글래스 끄기 (html[data-glass="off"]) ──', 1)[1].split("/* 버튼·카드: 닿으면", 1)[0]
        assert "backdrop-filter: none !important" in glass_off
        assert 'html[data-glass="off"][data-fold-rail] .content .stat-card,' in glass_off
        assert 'html[data-glass="off"][data-fold-rail] .content .news-list,' in glass_off
        # 무채색 원형 라인 SVG 아이콘 유지
        assert "stroke-width: 1.8;" in fold_css and "#f2f4f8" in fold_css and "#1c1e24" in fold_css

        # 3) 스크롤 — 드로어 안·오른쪽 판 모두 세로 스크롤 가능, 열림 상태에서 잠그는 규칙 없음
        assert "overflow-y: auto; overflow-x: hidden;" in rail_shell
        assert "-webkit-overflow-scrolling: touch; overscroll-behavior: contain; touch-action: pan-y;" in rail_shell
        # 접힌 레일에서는 스크롤을 잠가 아이콘이 밀리지 않는다
        assert "overflow-y: hidden;" in collapsed_rule
        assert "overflow-y: hidden;" not in open_rule
        content_rule = _indented_css_rule(fold_css, ".content")
        assert "touch-action: pan-y;" in content_rule
        assert "touch-action: pan-y;" in _indented_css_rule(fold_css, ".main-col")
        # 열림(open)일 때 .content / .main-col 의 overflow 를 hidden 으로 잠그는 규칙이 없다
        assert 'html[data-fold-rail="open"] .content' not in fold_css
        assert 'html[data-fold-rail="open"] .main-col' not in fold_css
        # 드로어 안쪽 .nav 이중 스크롤 없음 (aside.sidebar 하나가 통째로 스크롤)
        fold_nav = _indented_css_rule(fold_css, ".sidebar .nav")
        assert "flex: 0 0 auto; overflow: visible;" in fold_nav

        # 4) JS — 닫힘 260ms 전환 표시 (Bot UI 17.0: lite 즉시 스냅 제거) · 딤 배경 터치 스크롤 포워딩 · 글래스 캡슐 44×44
        assert 'var foldRailSidebar = document.querySelector(".sidebar");' in page
        assert 'root.setAttribute("data-fold-rail-transition", "closing");' in page
        assert 'root.removeAttribute("data-fold-rail-transition");' in page
        assert 'if (foldViewport && prev !== next && next === "collapsed") {' in page
        assert "data-perf" not in page
        assert 'foldRailSidebar.classList' not in page
        assert "function clearFoldRailAnim() {" in page
        assert "function foldPaneScrollerAt(x, y) {" in page
        assert 'if (typeof document.elementsFromPoint === "function") {' in page
        assert "st.scroller.scrollTop += dy;" in page
        assert 'foldRailBackdrop.addEventListener("touchmove", function (ev) {' in page
        assert "}, { passive: false });" in page
        # 레일 ↔ 드로어를 오갈 때 글래스 캡슐 크기를 다시 잡는다 (44×44 원형 ↔ 999px 알약)
        assert "pillW = 44; pillH = 44; pillY = activeBtn.offsetTop + Math.round((h - 44) / 2);" in page
        assert 'if (typeof scheduleNavGlassPill === "function") { scheduleNavGlassPill(); }' in page or "scheduleNavGlassPill();\n  }\n  function toggleFoldRail()" in page

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)


def test_dashboard_15_3_fold_drawer_closing_class_lite_snap_and_backdrop_scroll_forward():
    page = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.4"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.4", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], errors
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"

    # 1) 열기 → 닫기: data-fold-rail 은 즉시 collapsed, 닫히는 260ms 동안만 data-fold-rail-transition="closing"
    #    (검색 알약이 레일 폭까지 함께 줄어드는 표시 · 사이드바 클래스 toggle 없음 — 레일을 밀어내지 않는다)
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail-transition')") is None
    assert ctx.eval("document.querySelector('.sidebar').classList.contains('fold-rail-closing')") is False
    ctx.eval("__el('fold-rail-backdrop').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail-transition')") == "closing"
    assert ctx.eval("document.querySelector('.sidebar').classList.contains('fold-rail-closing')") is False
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {"
        "  var __t = window.__timers.list[__i];"
        "  if (__t.ms === 280 && !__t.done) { __t.done = true; __t.fn(); break; }"
        "}"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail-transition')") is None

    # 2) 닫힘 전환 중 다시 열면 타이머·transition 표시가 즉시 정리된다
    ctx.eval("__el('fold-rail-toggle').click()")
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail-transition')") == "closing"
    ctx.eval("__el('fold-rail-toggle').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail-transition')") is None

    # 3) 딤 배경 위 세로 터치 스와이프 → 오른쪽 판(.content)이 그대로 스크롤된다
    ctx.eval(
        "globalThis.__pd = 0;"
        "var __bd = __el('fold-rail-backdrop');"
        "var __content = document.querySelector('.content');"
        "__content.scrollTop = 100;"
        "__bd.dispatchEvent({ type: 'touchstart', touches: [{ clientX: 420, clientY: 420 }], target: __bd });"
        "__bd.dispatchEvent({ type: 'touchmove', touches: [{ clientX: 420, clientY: 380 }], target: __bd, preventDefault: function () { globalThis.__pd += 1; } });"
        "__bd.dispatchEvent({ type: 'touchmove', touches: [{ clientX: 422, clientY: 320 }], target: __bd, preventDefault: function () { globalThis.__pd += 1; } });"
        "__bd.dispatchEvent({ type: 'touchend', changedTouches: [{ clientX: 422, clientY: 320 }], target: __bd });"
    )
    assert ctx.eval("document.querySelector('.content').scrollTop") == 100 + 40 + 60
    assert ctx.eval("globalThis.__pd") == 2
    # 세로 스크롤은 닫기 스와이프로 오인하지 않는다 — 드로어는 그대로 열려 있다
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"

    # 4) 가사·대기열처럼 안쪽에서 스크롤되는 목록은 elementsFromPoint 로 찾아 그 목록을 스크롤한다
    ctx.eval(
        "var __lyr = __el('lyrics-list');"
        "__lyr.clientHeight = 300; __lyr.scrollHeight = 3000; __lyr.scrollTop = 10;"
        "document.elementsFromPoint = function () { return [__el('fold-rail-backdrop'), __lyr]; };"
        "__bd.dispatchEvent({ type: 'touchstart', touches: [{ clientX: 500, clientY: 500 }], target: __bd });"
        "__bd.dispatchEvent({ type: 'touchmove', touches: [{ clientX: 500, clientY: 450 }], target: __bd, preventDefault: function () {} });"
        "__bd.dispatchEvent({ type: 'touchend', changedTouches: [{ clientX: 500, clientY: 450 }], target: __bd });"
    )
    assert ctx.eval("__el('lyrics-list').scrollTop") == 10 + 50
    assert ctx.eval("document.querySelector('.content').scrollTop") == 200

    # 5) 가로 스와이프는 세로 스크롤 포워딩을 타지 않고 기존 왼쪽 스와이프 닫기로 넘어간다
    ctx.eval(
        "__bd.dispatchEvent({ type: 'touchstart', touches: [{ clientX: 420, clientY: 400 }], target: __bd });"
        "document.dispatchEvent({ type: 'touchstart', touches: [{ clientX: 420, clientY: 400 }], target: __bd });"
        "__bd.dispatchEvent({ type: 'touchmove', touches: [{ clientX: 350, clientY: 402 }], target: __bd, preventDefault: function () { globalThis.__pd += 1; } });"
        "document.dispatchEvent({ type: 'touchend', changedTouches: [{ clientX: 350, clientY: 402 }], target: __bd });"
    )
    assert ctx.eval("globalThis.__pd") == 2
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"

    # 6) Bot UI 17.0: 저사양 lite 모드 제거 — botui_perf_mode=lite 저장값은 무시되고 닫힘 전환 표시가 정상 동작한다
    ctx_lite, errors_lite = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_perf_mode": "lite", "botui_glass_enabled": "0"}, mock_responses=mock, inner_width=900
    )
    assert errors_lite == []
    assert ctx_lite.eval("document.documentElement.getAttribute('data-perf')") is None
    assert ctx_lite.eval("document.documentElement.getAttribute('data-glass')") == "off"
    ctx_lite.eval("__el('fold-rail-toggle').click()")
    assert ctx_lite.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    ctx_lite.eval("__el('fold-rail-toggle').click()")
    assert ctx_lite.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    assert ctx_lite.eval("document.documentElement.getAttribute('data-fold-rail-transition')") == "closing"
    assert ctx_lite.eval("document.querySelector('.sidebar').classList.contains('fold-rail-closing')") is False

    # 7) 유리 투명도 슬라이더 → --glass-alpha-scale (72% 기본 = 제거, 36% = 0.500)
    assert ctx_lite.eval("document.documentElement.style.getPropertyValue('--glass-alpha-scale')") == ""
    ctx_lite.eval("__el('glass-opacity-slider').value = '36'; __el('glass-opacity-slider').dispatchEvent({ type: 'input' });")
    assert ctx_lite.eval("document.documentElement.style.getPropertyValue('--glass-alpha-scale')") == "0.500"
    ctx_lite.eval("__el('glass-opacity-slider').value = '72'; __el('glass-opacity-slider').dispatchEvent({ type: 'input' });")
    assert ctx_lite.eval("document.documentElement.style.getPropertyValue('--glass-alpha-scale')") == ""


# ---------------------------------------------------------------------------
# Bot UI 15.4 — 폴드 레일 상시 유지 clip-path 드로어 · 활성 글래스 캡슐 복원 · 탭 플래시 제거 · 새 업데이트 v버전
# ---------------------------------------------------------------------------
def test_dashboard_15_4_fold_clip_rail_glass_pill_tap_and_update_version_badge():
    import esprima

    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    fold_end = "/* ── Bot UI 15.1: 데스크톱·폴드(>640px)"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=auth, bot_name="리마인")
        fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]

        # 1) 폴드 닫힘은 드로어 오른쪽 끝만 clip-path 로 64px 레일 폭까지 잘라 낸다 —
        #    aside.sidebar 를 통째로 translate3d(-108%) 로 밀어내던 15.3 슬라이드가 없다
        collapsed = _indented_css_rule(fold_css, 'html[data-fold-rail="collapsed"] .sidebar')
        assert "clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);" in collapsed
        assert "-webkit-clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);" in collapsed
        assert "translate3d(0, 0, 0);" in collapsed
        opened = _indented_css_rule(fold_css, 'html[data-fold-rail="open"] .sidebar')
        assert "clip-path: inset(0 0 0 0 round 22px);" in opened
        assert "translate3d(10px, 0, 0);" in opened
        assert "translate3d(-108%" not in fold_css
        assert "foldDrawerIn" not in fold_css
        assert "fold-rail-closing" not in fold_css
        # 레일과 드로어는 같은 상자 하나 — 왼쪽 64px 기둥의 아이콘이 어느 상태에서도 같은 자리(같은 레이아웃)
        shell = _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")
        assert "top: 10px; left: 0; bottom: calc(var(--player-h, 72px) + 10px);" in shell
        assert "width: min(300px, 38vw);" in shell
        assert "transition: clip-path 260ms cubic-bezier(0.22, 1, 0.36, 1)," in shell
        # 펼침 전용 라벨 층은 opacity 로만 함께 페이드 (260ms · 재배치 없음)
        labels = _indented_css_rule(
            fold_css,
            'html[data-fold-rail] .sidebar .brand,\n'
            '  html[data-fold-rail] .sidebar .side-foot,\n'
            '  html[data-fold-rail] .sidebar .side-label,\n'
            '  html[data-fold-rail] .sidebar .guild-wrap,\n'
            '  html[data-fold-rail] .sidebar .side-guide',
        )
        assert "opacity: 1;" in labels
        assert "transition: opacity 260ms cubic-bezier(0.22, 1, 0.36, 1);" in labels
        collapsed_labels = _indented_css_rule(
            fold_css,
            'html[data-fold-rail="collapsed"] .sidebar .brand,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .side-foot,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .side-label,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .guild-wrap,\n'
            '  html[data-fold-rail="collapsed"] .sidebar .side-guide',
        )
        assert "opacity: 0; pointer-events: none;" in collapsed_labels
        # 접힘에서도 ☰ · 5개 아이콘은 레이아웃 그대로 (width: 64px · display: none · 48px 원형으로 재배치하지 않는다)
        assert 'html[data-fold-rail="collapsed"] .sidebar .nav-btn {' not in fold_css
        assert 'html[data-fold-rail="collapsed"] .sidebar .nav-btn svg' not in fold_css
        assert 'html[data-fold-rail="collapsed"] .sidebar {' in fold_css
        assert 'width: 64px; padding' not in fold_css
        # ☰ · 🔍 는 두 상태에서 같은 자리
        toggle = _indented_css_rule(fold_css, ".fold-rail-toggle")
        assert "width: 44px; height: 44px; flex: 0 0 44px;" in toggle
        assert "margin: 0; align-self: flex-start;" in toggle
        rail_search = _indented_css_rule(fold_css, ".fold-rail-search")
        assert "width: 44px; height: 44px; flex: 0 0 44px;" in rail_search
        # 닫히는 260ms 동안 검색 알약도 레일 폭까지 함께 줄고, 그 뒤 🔍 원형 버튼으로 바뀐다
        search_shell = _indented_css_rule(fold_css, ".topbar .search-shell")
        assert "width: calc(var(--side-w) - 28px);" in search_shell
        assert "transition: width 260ms cubic-bezier(0.22, 1, 0.36, 1);" in search_shell
        assert 'html[data-fold-rail="collapsed"][data-fold-rail-transition="closing"] .topbar .search-shell .search-form { display: flex; }' in fold_css
        assert 'html[data-fold-rail="collapsed"][data-fold-rail-transition="closing"] .fold-rail-search { display: none; }' in fold_css

        # 2) 폴드 활성 리퀴드 글래스 캡슐(#nav-glass-pill) 복원 — 평평한 회색 활성 배경 금지
        # (Bot UI 16.0: 중첩 backdrop-filter 제거 — 바깥 .sidebar 블러 안에서 프레임마다 두 번 읽던 GPU 부담을 없앴다)
        pill = _indented_css_rule(fold_css, ".sidebar .nav-glass-pill")
        assert "display: block;" in pill and "border-radius: 999px;" in pill
        assert "border: 1px solid rgba(255,255,255,0.28);" in pill
        assert "inset 0 1px 0 rgba(255,255,255,0.55)" in pill
        assert "linear-gradient(135deg, rgba(255,255,255,0.24) 0%" in pill
        assert "backdrop-filter:" not in pill
        assert "-webkit-backdrop-filter:" not in pill
        assert "will-change: transform;" in pill
        assert "width 260ms cubic-bezier(0.22, 1, 0.36, 1)" in pill
        assert 'display: none; }' not in pill
        light_pill = _indented_css_rule(fold_css, '[data-theme="light"] .sidebar .nav-glass-pill')
        assert "linear-gradient(135deg, rgba(255,255,255,0.85) 0%" in light_pill
        active_btn = _indented_css_rule(fold_css, ".sidebar .nav-btn.active")
        assert "background: transparent;" in active_btn
        assert "rgba(255,255,255,0.12)" not in active_btn
        active_svg = fold_css.split(".sidebar .nav-btn.active svg {", 1)[1].split("}", 1)[0]
        assert "background: transparent;" in active_svg
        assert "rgba(255,255,255,0.18)" not in active_svg
        # JS: 접힘 레일 = 44×44 원형 캡슐, 펼침 = 탭 행 전체 알약
        assert 'var foldCollapsed = !!root && root.getAttribute("data-fold-rail") === "collapsed";' in page
        assert "pillW = 44; pillH = 44; pillY = activeBtn.offsetTop + Math.round((h - 44) / 2);" in page
        assert 'navGlassPill.style.width = pillW + "px";' in page
        assert 'navGlassPill.style.height = pillH + "px";' in page
        # Bot UI 17.0: 저사양 lite 규칙 제거 — 리퀴드 글래스 끄기는 접힘 레일 유리 알약의 광택을 끈다
        assert "data-perf" not in fold_css
        assert 'html[data-glass="off"] .nav-glass-pill,' in page

        # 3) 폴드 파란 사각 터치 플래시 제거
        assert ".nav button, .nav-btn, #fold-rail-toggle, #fold-rail-search, .fold-rail-backdrop { -webkit-tap-highlight-color: transparent; }" in page
        for sel in (".sidebar .nav-btn", ".fold-rail-toggle", ".fold-rail-search", ".fold-rail-backdrop"):
            assert "-webkit-tap-highlight-color: transparent;" in _indented_css_rule(fold_css, sel), sel

        # 4) '● 새 업데이트 있음' 배지 — remote_version 이 있으면 v15.4, 없으면 짧은 커밋 해시로 폴백
        if auth:
            admin_fn = page.split("function applyAdminParts(data) {", 1)[1].split("\n  }\n", 1)[0]
            assert "data.remote_version" in admin_fn
            assert 'updateTag = "v" + data.remote_version;' in admin_fn
            assert 'else if (data.latest_commit_short) { updateTag = data.latest_commit_short; }' in admin_fn
            assert 'var hintText = "새 업데이트 있음" + (updateTag ? (" · " + updateTag) : "");' in admin_fn
            assert 'data.update_available ? "1" : "0", data.latest_commit_short || "", data.remote_version || ""' in admin_fn
        else:
            assert "function applyAdminParts" not in page

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)

    # 5) QuickJS — 관리자 응답의 remote_version 이 배지에 '새 업데이트 있음 · v15.4' 로 뜨고, 없으면 해시 폴백
    page_admin = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=True, bot_name="리마인")
    with_version = _smoke_status_payload("Bot UI 15.4")
    with_version.update({"update_available": True, "remote_version": "15.4", "remote_commit": "b" * 40, "latest_commit_short": "bbbbbbb"})
    mock = {"/api/status": with_version, "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.4", "last_seen": None}}
    ctx, errors = _run_dashboard_boot_in_quickjs(page_admin, mock_responses=mock, inner_width=900)
    assert errors == [], errors
    assert ctx.eval("__el('update-hint').hidden") is False
    assert ctx.eval("__el('update-hint').textContent") == "새 업데이트 있음 · v15.4"

    page_admin2 = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=True, bot_name="리마인")
    without_version = _smoke_status_payload("Bot UI 15.4")
    without_version.update({"update_available": True, "remote_version": "", "remote_commit": "b" * 40, "latest_commit_short": "bbbbbbb"})
    mock2 = {"/api/status": without_version, "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.4", "last_seen": None}}
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(page_admin2, mock_responses=mock2, inner_width=900)
    assert errors2 == [], errors2
    assert ctx2.eval("__el('update-hint').hidden") is False
    assert ctx2.eval("__el('update-hint').textContent") == "새 업데이트 있음 · bbbbbbb"

    # 6) QuickJS — 폴드에서 ☰ 로 열고 닫을 때 글래스 캡슐이 44×44 원형 ↔ 탭 알약으로 바뀐다
    page_fold = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=True, bot_name="리마인")
    mock3 = {"/api/status": _smoke_status_payload("Bot UI 15.4"), "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.4", "last_seen": None}}
    ctx3, errors3 = _run_dashboard_boot_in_quickjs(page_fold, mock_responses=mock3, inner_width=900)
    assert errors3 == [], errors3
    assert ctx3.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    ctx3.eval("while (window.__rafQueue.length) { var __cb = window.__rafQueue.shift(); __cb(); }")
    assert ctx3.eval("__el('nav-glass-pill').style.width") == "44px"
    assert ctx3.eval("__el('nav-glass-pill').style.height") == "44px"
    assert ctx3.eval("__el('nav-glass-pill').classList.contains('is-ready')") is True
    ctx3.eval("__el('fold-rail-toggle').click()")
    assert ctx3.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    ctx3.eval("while (window.__rafQueue.length) { var __cb2 = window.__rafQueue.shift(); __cb2(); }")
    assert ctx3.eval("__el('nav-glass-pill').style.width") == "2560px"
    assert ctx3.eval("__el('nav-glass-pill').style.height") == "36px"
    ctx3.eval("__el('fold-rail-toggle').click()")
    assert ctx3.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    assert ctx3.eval("document.documentElement.getAttribute('data-fold-rail-transition')") == "closing"
    ctx3.eval("while (window.__rafQueue.length) { var __cb3 = window.__rafQueue.shift(); __cb3(); }")
    assert ctx3.eval("__el('nav-glass-pill').style.width") == "44px"


# ---------------------------------------------------------------------------
# Bot UI 15.4 — 소식 탭 마크다운 정리 · 안전한 인라인 렌더 · 업데이트 안내 임베드
# ---------------------------------------------------------------------------
def test_sanitize_changelog_text_strips_markdown_and_changelog_recent_entries_are_clean():
    import json as _json
    from pathlib import Path

    # 1) 마크다운 장식은 걷어 내고 글자만 남긴다 — 별표·백틱이 '알 수 없는 글자'로 남지 않는다
    assert web_dashboard.sanitize_changelog_text("**굵게** 와 `코드` 조각") == "굵게 와 코드 조각"
    assert web_dashboard.sanitize_changelog_text("### 제목\n- 항목 하나\n- 항목 둘") == "제목\n항목 하나\n항목 둘"
    assert web_dashboard.sanitize_changelog_text("[설명](https://example.com/a) 링크") == "설명 링크"
    assert web_dashboard.sanitize_changelog_text("~~취소선~~ 글자") == "취소선 글자"
    assert web_dashboard.sanitize_changelog_text("짝 안 맞은 ** 별표 와 ` 백틱") == "짝 안 맞은 별표 와 백틱"
    assert web_dashboard.sanitize_changelog_text("<script>alert(1)</script>") == "<script>alert(1)</script>"
    assert web_dashboard.sanitize_changelog_text(None) == ""
    assert web_dashboard.sanitize_changelog_text("여러    칸   공백") == "여러 칸 공백"

    # 2) CHANGELOG.json 최근 항목(17.4 ~ 13.5)은 평문 한국어만 — ** · ` · CSS 조각 · 함수 이름 없음
    root = Path(web_dashboard.__file__).resolve().parent
    data = _json.loads((root / "CHANGELOG.json").read_text(encoding="utf-8"))
    recent = [e for e in data["entries"] if e.get("version") in {
        "17.4", "17.3", "17.2", "17.1", "17.0", "16.9", "16.8", "16.7", "16.6", "16.5", "16.4", "16.3", "16.2", "16.1", "16.0", "15.5", "15.4", "15.3", "15.2", "15.1", "15.0", "14.5", "14.4", "14.3", "14.2", "14.1", "14.0", "13.5"
    }]
    assert len(recent) == 28
    for entry in recent:
        blob = entry["title"] + "\n" + entry.get("summary", "") + "\n" + "\n".join(entry.get("changes") or [])
        for forbidden in ("**", "`", "html[", "data-fold-rail", "fetch_lyrics", "@media", "px;", "{", "}", "();"):
            assert forbidden not in blob, (entry["version"], forbidden)
        assert entry.get("summary") and entry.get("changes")
        assert len(entry["changes"]) >= 6

    # 3) /api/changelog 응답에도 장식 기호가 한 글자도 없다
    for item in web_dashboard.load_changelog_entries():
        blob = item["title"] + item["summary"] + "".join(item["changes"]) + item["body"]
        assert "**" not in blob and "`" not in blob, item["version"]

    # 4) 서버 정리기는 마크다운이 섞인 CHANGELOG.json 도 평문으로 내려준다
    import tempfile, os
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "CHANGELOG.json")
        with open(path, "w", encoding="utf-8") as fh:
            _json.dump({"entries": [{
                "id": "v9.9", "version": "9.9", "tag": "업데이트", "title": "[Bot UI 9.9] **굵은** 제목",
                "date": "2026-12-27", "summary": "`코드` 가 섞인 요약",
                "changes": ["**굵게** 바뀐 점", "`fetch_lyrics()` 호출"],
            }]}, fh, ensure_ascii=False)
        entries = web_dashboard.load_changelog_entries(path)
    assert entries[0]["title"] == "[Bot UI 9.9] 굵은 제목"
    assert entries[0]["summary"] == "코드 가 섞인 요약"
    assert entries[0]["changes"] == ["굵게 바뀐 점", "fetch_lyrics() 호출"]


def test_dashboard_15_4_news_detail_renders_inline_markdown_safely_without_innerhtml():
    page = web_dashboard.render_dashboard_html("Bot UI 15.4", authenticated=True, bot_name="리마인")

    # 1) 정적 검사 — innerHTML 을 쓰지 않고 DOM 노드로만 만든다
    helper = page.split("function appendInlineNewsText(parent, text) {", 1)[1].split("\n  }\n", 1)[0]
    assert "createTextNode" in helper and "createElement" in helper
    assert "innerHTML" not in helper
    assert 'node = document.createElement("code");' in helper and 'node.className = "news-code";' in helper
    assert 'node = document.createElement("strong");' in helper and 'node.className = "news-strong";' in helper
    assert "appendInlineNewsText(title, entry.title);" in page
    assert "appendInlineNewsText(li, line);" in page
    assert "appendInlineNewsText(bodyEl, entry.body);" in page
    assert "appendInlineNewsText(detailTitle, entry.title);" in page
    assert ".news-code {" in page and ".news-strong {" in page
    assert "innerHTML = entry.body" not in page and "innerHTML = String(line)" not in page

    # 2) QuickJS — **굵게** → <strong>, `코드` → <code class="news-code">, 스크립트는 글자로만 보인다
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 15.4"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "15.4", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], errors
    # DOM 스텁은 hidden="" 속성을 false 로 읽으므로 실제 브라우저처럼 상세 화면을 먼저 닫아 둔다
    ctx.eval("__el('news-detail').hidden = true;")
    ctx.eval(
        "window.__botuiApplyNews([{"
        "id:'notice-1', version:'', tag:'공지', title:'**중요** 공지', date:'2026-12-27',"
        "date_text:'12. 27.', date_full:'2026년 12월 27일', summary:'', custom:true, created_at:1,"
        "body:'`aiohttp` <img src=x onerror=alert(1)> 안내',"
        "changes:['**굵게** 바뀐 점', '코드 `fetch_lyrics` 사용', '짝 안 맞은 ** 별표']"
        "}]);"
    )
    # 목록 제목도 안전하게 렌더된다 (textContent 에 별표가 없다)
    row_title = ctx.eval("document.querySelector('.news-row-title').children.map(function (c) { return c.tagName === 'STRONG' ? 'STRONG:' + c.textContent : c.textContent; }).join('|')")
    assert row_title == "STRONG:중요| 공지"
    ctx.eval("document.querySelector('.news-row').click();")
    assert ctx.eval("__el('news-detail').hidden") is False
    items = ctx.eval(
        "Array.prototype.map.call(__el('news-detail-list').children, function (li) {"
        "  return Array.prototype.map.call(li.children, function (c) {"
        "    return c.nodeType === 3 ? c.textContent : (c.tagName + ':' + c.textContent);"
        "  }).join('|');"
        "}).join(' ;; ')"
    )
    assert items == "STRONG:굵게| 바뀐 점 ;; 코드 |CODE:fetch_lyrics| 사용 ;; 짝 안 맞은 별표"
    body = ctx.eval(
        "Array.prototype.map.call(__el('news-detail-body').children, function (c) {"
        "  return c.nodeType === 3 ? c.textContent : (c.tagName + ':' + c.textContent);"
        "}).join('|')"
    )
    assert "CODE:aiohttp" in body
    assert "<img" in body  # 스크립트는 태그가 아니라 글자로만 들어간다
    title = ctx.eval(
        "Array.prototype.map.call(__el('news-detail-title').children, function (c) {"
        "  return c.nodeType === 3 ? c.textContent : (c.tagName + ':' + c.textContent);"
        "}).join('|')"
    )
    assert title == "STRONG:중요| 공지"


def test_build_update_announcement_embed_version_title_summary_and_clean_bullets():
    bot_mod = web_dashboard._bot_module()

    # 1) CHANGELOG 15.4 항목 → 제목 · 요약 · 정리된 불릿
    entries = web_dashboard.load_changelog_entries()
    entry = next(e for e in entries if e["version"] == "15.4")
    embed = web_dashboard.build_update_announcement_embed("15.4", entry)
    assert embed.title == "Bot UI v15.4 업데이트 안내"
    assert embed.description == entry["summary"]
    assert embed.fields and embed.fields[0].name == "바뀐 내용"
    lines = embed.fields[0].value.split("\n")
    assert len(lines) == min(web_dashboard.UPDATE_ANNOUNCE_MAX_BULLETS, len(entry["changes"]))
    assert all(line.startswith("• ") for line in lines)
    assert "**" not in embed.fields[0].value and "`" not in embed.fields[0].value
    assert embed.footer.text == web_dashboard.NOTICE_DISCORD_FOOTER_URL
    assert embed.color is not None

    # 2) 항목이 없어도 제목과 기본 설명으로 안전하게 만든다
    fallback = web_dashboard.build_update_announcement_embed("16.0", None)
    assert fallback.title == "Bot UI v16.0 업데이트 안내"
    assert "업데이트" in fallback.description
    assert not fallback.fields

    # 3) 불릿이 너무 많으면 상한까지만, 값은 1024자 안에 들어간다
    big = {"summary": "요약", "changes": [f"{i}번째 바뀐 점" for i in range(40)]}
    embed_big = web_dashboard.build_update_announcement_embed("16.0", big)
    assert len(embed_big.fields[0].value.split("\n")) <= web_dashboard.UPDATE_ANNOUNCE_MAX_BULLETS
    assert len(embed_big.fields[0].value) <= web_dashboard.UPDATE_ANNOUNCE_FIELD_VALUE_LIMIT
    long_bullets = {"summary": "요약", "changes": ["가" * 300 for _ in range(10)]}
    embed_long = web_dashboard.build_update_announcement_embed("16.5", long_bullets)
    assert len(embed_long.fields[0].value) <= web_dashboard.UPDATE_ANNOUNCE_FIELD_VALUE_LIMIT


# ---------------------------------------------------------------------------
# Bot UI 16.0 — 폴드 플레이어 바 스크롤 숨김 · 100% 음량 표시 · 레일 세로 드래그 스크럽
#                 · 중첩 유리 블러 제거 · 커버 곡 괄호 원곡/작곡가 가사 후보
# ---------------------------------------------------------------------------
def test_dashboard_15_5_fold_player_bar_scroll_hide_readout_rail_scrub_and_pill_css():
    import esprima

    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    fold_end = "/* ── 휴대폰 (≤ 640px)"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")
        fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]
        before_fold = page.split(fold_head, 1)[0]
        mobile_css = page.split(fold_end, 1)[1]

        # 1) 폴드 하단 플레이어 바 — GPU transform/opacity 스크롤 숨김 (레이아웃 재배치 0)
        player = _indented_css_rule(fold_css, ".player-bar")
        assert "gap: 8px; padding: 5px 16px 7px 10px;" in player   # Bot UI 16.0: 오른쪽 여백 16px
        assert "transform: translate3d(0, 0, 0);" in player
        assert "transition: transform 260ms cubic-bezier(0.22, 1, 0.36, 1), opacity 220ms ease;" in player
        assert "will-change: transform;" in player
        hidden = _indented_css_rule(fold_css, "html.fold-player-hidden .player-bar")
        assert "transform: translate3d(0, 115%, 0);" in hidden
        assert "opacity: 0;" in hidden
        assert "pointer-events: none;" in hidden
        # 이 숨김 규칙은 폴드 블록 안에만 있다 — PC·휴대폰 레이아웃 불변
        assert "html.fold-player-hidden .player-bar {" not in before_fold
        assert "html.fold-player-hidden .player-bar {" not in mobile_css
        assert page.count("html.fold-player-hidden .player-bar {") == 1

        # 2) Bot UI 17.0: 저사양 lite 즉시 스냅 규칙은 사라졌다 — 플레이어 바 숨김 전환은 항상 동일
        assert "data-perf" not in fold_css
        assert "data-perf" not in page

        # 3) '100%' 음량 표시가 오른쪽 끝에서 잘리지 않는다 — 넉넉한 여백 · 슬라이더 축소 허용 · 줄바꿈/축소 금지
        row = _indented_css_rule(fold_css, ".pb-right-row")
        assert "gap: 5px; min-width: 0; flex-wrap: nowrap;" in row
        assert '.pb-right input[type="range"] { width: 56px; min-width: 0; flex: 0 1 56px; }' in fold_css
        vol = _indented_css_rule(fold_css, ".pb-vol")
        assert "min-width: 34px;" in vol and "white-space: nowrap;" in vol and "flex: 0 0 auto;" in vol
        assert "#volume-readout { white-space: nowrap; flex-shrink: 0; }" in fold_css
        assert '<span class="pb-vol" id="volume-readout">100%</span>' in page

        # 4) 플레이어 바가 내려가면 바닥 🔍 아이콘도 같은 속도로 아래 끝까지 따라 내려온다
        rail_search = _indented_css_rule(fold_css, ".fold-rail-search")
        assert "transition: transform 260ms cubic-bezier(0.22, 1, 0.36, 1);" in rail_search
        assert "html.fold-player-hidden .fold-rail-search { transform: translate3d(0, var(--player-h, 72px), 0); }" in fold_css

        # 5) 중첩 유리 블러 제거 — .sidebar 블러 안의 캡슐은 backdrop-filter 없이 transform 만으로 움직인다
        pill = _indented_css_rule(fold_css, ".sidebar .nav-glass-pill")
        assert "backdrop-filter:" not in pill
        assert "border: 1px solid rgba(255,255,255,0.28);" in pill
        assert "inset 0 1px 0 rgba(255,255,255,0.55)" in pill
        assert "linear-gradient(135deg, rgba(255,255,255,0.24) 0%" in pill
        assert "will-change: transform;" in pill
        assert "backface-visibility: hidden;" in pill
        assert ".sidebar .nav-glass-pill.is-dragging { transition: none; }" in fold_css

        # 6) 접힌 64px 레일 세로 드래그 스크럽 — collapsed 만 touch-action: none, open 은 pan-y 유지
        assert 'html[data-fold-rail="collapsed"] .sidebar .nav { touch-action: none; user-select: none; -webkit-user-select: none; }' in fold_css
        assert 'html[data-fold-rail="open"] .sidebar .nav { touch-action: pan-y; }' in fold_css
        hover = _indented_css_rule(fold_css, 'html[data-fold-rail="collapsed"] .sidebar .nav-btn.is-scrub-hover svg')
        assert "rgba(255,255,255,0.14)" in hover

        # 7) JS 조각 확인 — 스크롤 숨김 임계값 · 복귀 조건 · 스크럽 축 잠금(가로 1.4배 양보)
        assert "var FOLD_PLAYER_HIDE_DELTA = 10;" in page
        assert "var FOLD_PLAYER_SHOW_DELTA = 6;" in page
        assert "var FOLD_PLAYER_TOP_ZONE = 40;" in page
        assert "var FOLD_PLAYER_SHOW_TOP = 24;" in page
        assert "var FOLD_RAIL_SCRUB_MIN_DY = 8;" in page
        assert "var FOLD_RAIL_SCRUB_HORIZONTAL = 1.4;" in page
        assert 'root.classList.toggle("fold-player-hidden", hidden);' in page
        assert "resetFoldPlayerBar();" in page
        assert 'if (Math.abs(dx) > Math.abs(dy) * FOLD_RAIL_SCRUB_HORIZONTAL) { railScrub = null; return; }' in page
        assert 'navGlassPill.classList.add("is-dragging");' in page
        assert 'best.classList.add("is-scrub-hover");' in page

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)


def test_dashboard_15_5_fold_player_bar_scroll_hide_and_rail_scrub_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "16.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], f"fold 900 boot threw: {errors}"

    # 레일 5개 아이콘의 실제 위치를 흉내 낸다 (music · lyrics · news · status · admin)
    ctx.eval(
        "(function () {"
        "  var btns = document.querySelectorAll('.nav-btn');"
        "  for (var i = 0; i < btns.length; i++) {"
        "    (function (idx) {"
        "      var b = btns[idx];"
        "      b.offsetTop = 20 + idx * 56; b.offsetHeight = 48;"
        "      b.getBoundingClientRect = function () {"
        "        return { left: 0, top: 20 + idx * 56, right: 64, bottom: 20 + idx * 56 + 48, width: 64, height: 48 };"
        "      };"
        "    })(i);"
        "  }"
        "  var nav = document.querySelector('.nav');"
        "  nav.clientWidth = 64;"
        "  nav.getBoundingClientRect = function () {"
        "    return { left: 0, top: 100, right: 64, bottom: 500, width: 64, height: 400 };"
        "  };"
        "})();"
        "while (window.__rafQueue.length) { window.__rafQueue.shift()(); }"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    # collapsed 44×44 캡슐: 첫 아이콘(music offsetTop 20) → 20 + (48-44)/2 = 22
    assert ctx.eval("__el('nav-glass-pill').style.width") == "44px"
    assert ctx.eval("__el('nav-glass-pill').style.transform") == "translate3d(0, 22px, 0)"

    def flush_timers(ms):
        ctx.eval(
            "(function () { var keep = [];"
            "  for (var i = 0; i < window.__timers.list.length; i++) {"
            "    var t = window.__timers.list[i];"
            "    if (t.ms === " + str(ms) + ") { t.fn(); } else { keep.push(t); }"
            "  }"
            "  window.__timers.list = keep;"
            "})();"
        )

    # 1) 세로 드래그: music(130) → news(160) → admin(262)
    ctx.eval(
        "document.querySelector('.nav').dispatchEvent({ type: 'pointerdown', pointerId: 7, button: 0, clientX: 50, clientY: 130 });"
        "window.dispatchEvent({ type: 'pointermove', pointerId: 7, clientX: 50, clientY: 160 });"
    )
    assert ctx.eval("__el('nav-glass-pill').classList.contains('is-dragging')") is True
    # 손가락 Y 160 → 160 - navRect.top(100) - 22 = 38 (범위 22~246)
    assert ctx.eval("__el('nav-glass-pill').style.transform") == "translate3d(0, 38px, 0)"
    assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"news\"]').classList.contains('is-scrub-hover')") is True
    assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"admin\"]').classList.contains('is-scrub-hover')") is False
    # 아직 탭은 바뀌지 않는다 (손을 떼기 전까지 뮤직 유지)
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "music"

    ctx.eval(
        "window.dispatchEvent({ type: 'pointermove', pointerId: 7, clientX: 50, clientY: 262 });"
    )
    # 262 - 100 - 22 = 140
    assert ctx.eval("__el('nav-glass-pill').style.transform") == "translate3d(0, 140px, 0)"
    assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"status\"]').classList.contains('is-scrub-hover')") is False
    assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"admin\"]').classList.contains('is-scrub-hover')") is True

    # 2) pointerup → admin 탭으로 스냅 · 뒤따르는 click 은 억제 · 캡슐이 admin 위치(244+2=246)로 이동
    ctx.eval(
        "window.dispatchEvent({ type: 'pointerup', pointerId: 7, clientX: 50, clientY: 262 });"
        "while (window.__rafQueue.length) { window.__rafQueue.shift()(); }"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "admin"
    assert ctx.eval("document.querySelector('[data-panel=\"admin\"]').hidden") is False
    assert ctx.eval("document.querySelector('[data-panel=\"music\"]').hidden") is True
    assert ctx.eval("__el('nav-glass-pill').classList.contains('is-dragging')") is False
    assert ctx.eval("document.querySelector('.nav-btn[data-tab=\"admin\"]').classList.contains('is-scrub-hover')") is False
    assert ctx.eval("__el('nav-glass-pill').style.transform") == "translate3d(0, 246px, 0)"
    # 드래그 직후 들어오는 click 은 무시된다
    ctx.eval("document.querySelector('.nav-btn[data-tab=\"music\"]').click();")
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "admin"
    flush_timers(80)
    ctx.eval(
        "document.querySelector('.nav-btn[data-tab=\"music\"]').click();"
        "while (window.__rafQueue.length) { window.__rafQueue.shift()(); }"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "music"
    assert ctx.eval("__el('nav-glass-pill').style.transform") == "translate3d(0, 22px, 0)"

    # 3) 가로 손짓(|dx| > |dy| * 1.4)은 스크럽을 포기 → 탭 그대로 · 드래그 표시 없음
    ctx.eval(
        "document.querySelector('.nav').dispatchEvent({ type: 'pointerdown', pointerId: 8, button: 0, clientX: 50, clientY: 130 });"
        "window.dispatchEvent({ type: 'pointermove', pointerId: 8, clientX: 150, clientY: 132 });"
        "window.dispatchEvent({ type: 'pointerup', pointerId: 8, clientX: 150, clientY: 132 });"
        "while (window.__rafQueue.length) { window.__rafQueue.shift()(); }"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "music"
    assert ctx.eval("__el('nav-glass-pill').classList.contains('is-dragging')") is False
    assert ctx.eval("__el('nav-glass-pill').style.transform") == "translate3d(0, 22px, 0)"

    # 4) 세로 이동이 8px 미만이면 드래그가 아니다
    ctx.eval(
        "document.querySelector('.nav').dispatchEvent({ type: 'pointerdown', pointerId: 9, button: 0, clientX: 50, clientY: 130 });"
        "window.dispatchEvent({ type: 'pointermove', pointerId: 9, clientX: 50, clientY: 136 });"
    )
    assert ctx.eval("__el('nav-glass-pill').classList.contains('is-dragging')") is False
    ctx.eval("window.dispatchEvent({ type: 'pointerup', pointerId: 9, clientX: 50, clientY: 136 });")
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "music"

    # 5) 가사 아이콘(두 번째, 중심 100)에서 손을 떼면 가사 전체화면이 켜지고 캡슐이 78px 자리로 스냅
    ctx.eval(
        "document.querySelector('.nav').dispatchEvent({ type: 'pointerdown', pointerId: 10, button: 0, clientX: 50, clientY: 140 });"
        "window.dispatchEvent({ type: 'pointermove', pointerId: 10, clientX: 50, clientY: 100 });"
    )
    assert ctx.eval("__el('nav-lyrics-btn').classList.contains('is-scrub-hover')") is True
    ctx.eval(
        "window.dispatchEvent({ type: 'pointerup', pointerId: 10, clientX: 50, clientY: 100 });"
        "while (window.__rafQueue.length) { window.__rafQueue.shift()(); }"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    assert ctx.eval("__el('nav-lyrics-btn').classList.contains('active')") is True
    assert ctx.eval("__el('nav-glass-pill').style.transform") == "translate3d(0, 78px, 0)"
    flush_timers(80)
    ctx.eval(
        "__el('nav-lyrics-btn').click();"
        "while (window.__rafQueue.length) { window.__rafQueue.shift()(); }"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") is None

    # 6) 펼친 드로어(open)에서는 스크럽을 시작하지 않는다
    ctx.eval("__el('fold-rail-toggle').click();")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    ctx.eval(
        "document.querySelector('.nav').dispatchEvent({ type: 'pointerdown', pointerId: 11, button: 0, clientX: 50, clientY: 140 });"
        "window.dispatchEvent({ type: 'pointermove', pointerId: 11, clientX: 50, clientY: 260 });"
        "window.dispatchEvent({ type: 'pointerup', pointerId: 11, clientX: 50, clientY: 260 });"
        "while (window.__rafQueue.length) { window.__rafQueue.shift()(); }"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "music"
    ctx.eval("__el('fold-rail-toggle').click();")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    ctx.eval("while (window.__rafQueue.length) { window.__rafQueue.shift()(); }")

    # 7) 폴드 스크롤 숨김 — .content 를 아래로(delta > 10 · scrollTop > 40) 내리면 숨고
    #    위로(delta < -6) · 맨 위(scrollTop < 24) · 탭 전환 · 드로어 열림이면 즉시 다시 올라온다
    def scroll_to(y):
        ctx.eval(
            "(function () { var c = document.querySelector('.content'); c.scrollTop = " + str(y)
            + "; c.dispatchEvent({ type: 'scroll' }); })();"
        )

    def hidden():
        return ctx.eval("document.documentElement.classList.contains('fold-player-hidden')")

    scroll_to(50)          # 첫 이벤트: 기준점만 잡는다
    assert hidden() is False
    scroll_to(90)          # delta 40 > 10 · 90 > 40 → 숨김
    assert hidden() is True
    scroll_to(89)          # delta -1 → 그대로 숨김 유지
    assert hidden() is True
    scroll_to(75)          # delta -14 < -6 → 즉시 복귀
    assert hidden() is False
    scroll_to(81)          # delta +6 (작은 아래 스크롤) → 숨기지 않음
    assert hidden() is False
    scroll_to(121)         # delta +40 → 숨김
    assert hidden() is True
    scroll_to(20)          # scrollTop < 24 → 복귀
    assert hidden() is False
    scroll_to(70)          # 20 → 70 (delta 50) → 숨김
    assert hidden() is True
    # 탭 전환 → 바로 복귀
    flush_timers(80)
    ctx.eval("document.querySelector('.nav-btn[data-tab=\"news\"]').click();")
    assert ctx.eval("document.documentElement.getAttribute('data-tab')") == "news"
    assert hidden() is False
    # 다시 숨긴 뒤 드로어 열림 → 바로 복귀 · 드로어가 열린 동안에는 스크롤해도 숨지 않는다
    scroll_to(50)
    scroll_to(90)
    assert hidden() is True
    ctx.eval("__el('fold-rail-toggle').click();")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    assert hidden() is False
    scroll_to(130)
    assert hidden() is False
    ctx.eval("document.dispatchEvent({ type: 'keydown', key: 'Escape' });")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"

    # 8) 저사양(lite) 모드에서도 스크롤 숨김 클래스는 동일하게 동작한다 (CSS 쪽에서 즉시 스냅)
    ctx_lite, errors_lite = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_perf_mode": "lite"}, mock_responses=mock, inner_width=900
    )
    assert errors_lite == [], errors_lite
    ctx_lite.eval(
        "(function () { var c = document.querySelector('.content');"
        "  c.scrollTop = 50; c.dispatchEvent({ type: 'scroll' });"
        "  c.scrollTop = 90; c.dispatchEvent({ type: 'scroll' }); })();"
    )
    assert ctx_lite.eval("document.documentElement.classList.contains('fold-player-hidden')") is True

    # 9) PC(1400px) · 휴대폰(390px)에서는 스크롤해도 플레이어 바가 숨지 않는다
    for width in (1400, 390):
        ctx_other, errors_other = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=width)
        assert errors_other == [], errors_other
        ctx_other.eval(
            "(function () { var c = document.querySelector('.content');"
            "  c.scrollTop = 50; c.dispatchEvent({ type: 'scroll' });"
            "  c.scrollTop = 120; c.dispatchEvent({ type: 'scroll' }); })();"
        )
        assert ctx_other.eval("document.documentElement.classList.contains('fold-player-hidden')") is False


def test_lyrics_15_5_parenthetical_original_title_candidates_and_fetch_fallback(monkeypatch):
    # 1) 스크린샷 실기기 제목: `(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린`
    title = "(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린"
    candidates = web_dashboard.build_lyrics_query_candidates(title, "슬라+")
    # Bot UI 16.6: 괄호 속 일본어 원곡(神のまにまに | れるりり)이 최우선 후보
    assert candidates[0] == ("神のまにまに", "れるりり")
    assert ("신의 뜻대로", "") in candidates
    assert len(candidates) == len(set(candidates))
    # (4K) · MV 같은 태그는 후보 어디에도 남지 않는다
    assert all("4K" not in t for t, _ in candidates)
    # 기존 정리본 후보도 목록에 남아 있다
    assert web_dashboard.parse_lyrics_query(title, "슬라+") in candidates

    # 괄호 쌍 표기 변형: | · - · /
    assert web_dashboard.build_lyrics_query_candidates("Cover (Song - Composer) / Singer")[1] == ("Song", "Composer")
    assert web_dashboard.build_lyrics_query_candidates("Cover [Song / Composer] [MV]")[1] == ("Song", "Composer")
    # 작곡가 없는 괄호 속 원곡명 + '(' 앞 메인 제목
    bare = web_dashboard.build_lyrics_query_candidates("커버 (원곡제목) / 가수")
    assert ("원곡제목", "") in bare
    assert ("커버", "") in bare

    # 2) fetch_lyrics — 1순위 커버 제목은 빗나가도 2순위 (原曲名, 作曲者) 후보가 LRCLIB 에서 싱크 가사를 찾는다
    web_dashboard.clear_lyrics_cache()
    calls = []

    async def fake_lrclib(url, params):
        calls.append((url, dict(params)))
        if url == web_dashboard.LYRICS_API_GET_URL and params.get("track_name") == "神のまにまに":
            if params.get("artist_name") == "れるりり":
                return {
                    "trackName": "神のまにまに",
                    "artistName": "れるりり",
                    "duration": 200.0,
                    "syncedLyrics": "[00:01.00] 神のまにまに\n[00:02.50] 歌おう",
                    "plainLyrics": "神のまにまに\n歌おう",
                }
            return None
        if url == web_dashboard.LYRICS_API_GET_URL:
            return None
        if url == web_dashboard.LYRICS_API_SEARCH_URL:
            return []
        return None

    async def no_external(url, params=None):
        return None

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_netease_get_json", no_external)
    monkeypatch.setattr(web_dashboard, "_qq_get_json", no_external)

    async def run():
        result = await web_dashboard.fetch_lyrics(title, "텐코 시부키", 200)
        assert result["ok"] is True and result["found"] is True and result["synced"] is True
        assert result["source"] == "lrclib"
        assert result["lines"] == [
            {"time": 1.0, "text": "神のまにまに"},
            {"time": 2.5, "text": "歌おう"},
        ]
        assert any(
            url == web_dashboard.LYRICS_API_GET_URL
            and params.get("track_name") == "神のまにまに"
            and params.get("artist_name") == "れるりり"
            for url, params in calls
        )

        # 3) 1순위 후보가 일반 가사만 있으면 보관해 두고 2순위 후보의 싱크 LRC 를 먼저 찾는다
        web_dashboard.clear_lyrics_cache()
        plain_title = "(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 커버 가수"

        async def fake_lrclib_plain_first(url, params):
            if url == web_dashboard.LYRICS_API_GET_URL and params.get("track_name") == "神のまにまに":
                return {
                    "trackName": "神のまにまに", "artistName": "れるりり", "duration": 200.0,
                    "syncedLyrics": "[00:01.00] 싱크 한 줄",
                    "plainLyrics": "싱크 한 줄",
                }
            if url == web_dashboard.LYRICS_API_SEARCH_URL and params.get("track_name", "").startswith("신의 뜻대로"):
                return [{
                    "trackName": "신의 뜻대로 ( 神のまにまに | れるりり) / 커버 가수",
                    "artistName": "텐코 시부키", "duration": 200.0,
                    "syncedLyrics": None, "plainLyrics": "일반 가사만",
                }]
            if url == web_dashboard.LYRICS_API_GET_URL:
                return None
            return []

        monkeypatch.setattr(web_dashboard, "_lrclib_get_json", fake_lrclib_plain_first)
        result2 = await web_dashboard.fetch_lyrics(plain_title, "텐코 시부키", 200)
        assert result2["found"] is True and result2["synced"] is True
        assert result2["lines"] == [{"time": 1.0, "text": "싱크 한 줄"}]

        # 4) 아무 후보도 없으면 빈 결과 (기존 동작 유지)
        web_dashboard.clear_lyrics_cache()
        miss = await web_dashboard.fetch_lyrics("없는곡", "가수", 100)
        assert miss["found"] is False and miss["lines"] == []

        # 5) 후보 상한 · 예산 상수
        assert web_dashboard.LYRICS_CANDIDATES_MAX == 4
        assert web_dashboard.LYRICS_CANDIDATES_BUDGET_SECONDS > 0

    asyncio.run(run())
    web_dashboard.clear_lyrics_cache()


# ---------------------------------------------------------------------------
# Bot UI 16.0 — 가사 한국어 번역 · 가사 전용 배경 블러/진하기 · 고정 앰비언트(드리프트·GPU 99% 제거)
#               · 탭 숨김 0ms 깊은 절전 · 72시간 상태 막대 3종 픽스 · 설정 모달 스크롤 · 폴드 하단 빈 띠 픽스
# ---------------------------------------------------------------------------
def test_lyrics_16_0_korean_translation_detect_batch_cache_and_korean_skip(monkeypatch):
    # 1) 언어 감지 — 일본어(가나) · 한자 · 영어는 번역, 한국어는 건너뜀
    assert web_dashboard.lyrics_needs_korean_translation("君のことが好きだよ\nずっとそばにいて") is True
    assert web_dashboard.lyrics_needs_korean_translation("I love you forever\nAnd I will always be here") is True
    assert web_dashboard.lyrics_needs_korean_translation("사랑해 그대여\n내 마음속에 영원히") is False
    assert web_dashboard.lyrics_needs_korean_translation("짧음") is False
    assert web_dashboard.lyrics_needs_korean_translation("") is False
    assert web_dashboard.detect_lyrics_language("君のことが好きだよ") == "ja"
    assert web_dashboard.detect_lyrics_language("사랑해 그대여 오늘도") == "ko"
    assert web_dashboard.detect_lyrics_language("I love you forever and ever") == "en"

    # 2) 묶음 번역 — 3줄을 요청 1번으로 번역 · 같은 원문은 캐시로 요청 0번
    web_dashboard.clear_lyrics_translation_cache()
    assert web_dashboard.lyrics_translation_cache_size() == 0
    calls = []

    async def fake_translate_get(url, params=None, timeout_seconds=5.0):
        calls.append((url, dict(params or {})))
        assert url == web_dashboard.LYRICS_TRANSLATE_API_URL
        assert params.get("client") == "gtx" and params.get("tl") == "ko" and params.get("dt") == "t"
        lines = str(params.get("q") or "").split("\n")
        translated = "\n".join("뜻: " + line for line in lines)
        return [[[translated, params.get("q"), None, None, 10]], None, "ja"]

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_translate_get)
    texts = ["君のことが好きだよ", "ずっとそばにいて", "사랑해"]
    first = asyncio.run(web_dashboard.translate_lyrics_lines(texts))
    assert first["ok"] is True and first["translated"] is True and first["failed"] == 0
    # Bot UI 16.6: 줄별 언어 감지 — 한국어 줄("사랑해")은 번역하지 않고 빈 tr 로 둔다 (에코 금지)
    assert first["lines"] == ["뜻: 君のことが好きだよ", "뜻: ずっとそばにいて", ""]
    assert first["source_lang"] == "ja"
    assert calls[0][1].get("sl") == "ja"   # 명시적 원문 언어 (sl=auto 금지)
    assert "사랑해" not in calls[0][1].get("q", "")
    assert len(calls) == 1   # 한 곡 = 묶음 요청 1번

    async def fake_lookup(candidates, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib",
            "lines": [
                {"time": 1.0, "text": "君のことが好きだよ"},
                {"time": 2.0, "text": "ずっとそばにいて"},
                {"time": 3.0, "text": "사랑해"},
            ],
            "plain": "君のことが好きだよ\nずっとそばにいて\n사랑해",
        }

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_candidates", fake_lookup)
    web_dashboard.clear_lyrics_cache()
    payload = asyncio.run(web_dashboard.fetch_lyrics("曲", "가수", 100))
    assert "translated" not in payload and "tr" not in payload["lines"][0]
    attached = asyncio.run(web_dashboard.attach_lyrics_translation(payload))
    assert attached["translated"] is True and attached["target_lang"] == "ko" and attached["detected_lang"] == "ja"
    assert attached["lines"][0]["tr"] == "뜻: 君のことが好きだよ"
    calls_after_first = len(calls)
    assert calls_after_first == 2   # 한 번 더 (캐시가 아직 비어 있었으므로)
    # 두 번째 곡 플레이 — 번역 캐시에서 0ms 로 붙는다 (외부 요청 0)
    payload2 = asyncio.run(web_dashboard.fetch_lyrics("曲", "가수", 100))
    again = asyncio.run(web_dashboard.attach_lyrics_translation(payload2))
    assert again["translated"] is True and again["lines"][1]["tr"] == "뜻: ずっとそばにいて"
    assert len(calls) == calls_after_first
    assert web_dashboard.lyrics_translation_cache_size() >= 1
    web_dashboard.clear_lyrics_translation_cache()
    assert web_dashboard.lyrics_translation_cache_size() == 0

    # 3) 한국어 가사 — 감지 단계에서 건너뜀 · 외부 요청 0회
    korean = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [
            {"time": 1.0, "text": "사랑해 그대여 오늘도"},
            {"time": 2.0, "text": "내 마음속에 영원히"},
        ],
        "plain": "사랑해 그대여 오늘도\n내 마음속에 영원히",
    }
    before = len(calls)
    skipped = asyncio.run(web_dashboard.attach_lyrics_translation(korean))
    assert skipped["translated"] is False and skipped["translation_skipped"] == "korean"
    assert all("tr" not in line for line in skipped["lines"])
    assert len(calls) == before

    # 4) 영어 가사 — 일반 가사(plain)도 plain_tr 번역본을 붙인다
    english_plain = {
        "ok": True, "found": True, "synced": False, "source": "lrclib", "lines": [],
        "plain": "I love you forever\nAnd I will always be here with you",
    }
    plain_tr = asyncio.run(web_dashboard.attach_lyrics_translation(english_plain))
    assert plain_tr["translated"] is True
    assert plain_tr["plain_tr"].split("\n")[0] == "뜻: I love you forever"
    assert plain_tr["detected_lang"] == "en"

    # 5) Google 줄 수가 안 맞으면 MyMemory 폴백 — 실패해도 예외 없이 번역을 붙인다
    web_dashboard.clear_lyrics_translation_cache()
    fallback_calls = []

    async def broken_google(url, params=None, timeout_seconds=5.0):
        fallback_calls.append(("google", url))
        return [[["한 덩어리로만 돌아온 번역", params.get("q"), None, None, 10]], None, "en"]

    async def ok_mymemory(url, params=None, timeout_seconds=5.0):
        fallback_calls.append(("mymemory", url))
        lines = str(params.get("q") or "").split("\n")
        return {"responseData": {"translatedText": "\n".join("[M] " + line for line in lines)}}

    async def fake_dispatch(url, params=None, timeout_seconds=5.0):
        if url == web_dashboard.LYRICS_TRANSLATE_MYMEMORY_URL:
            assert params.get("langpair") == "en|ko"
            return await ok_mymemory(url, params, timeout_seconds)
        return await broken_google(url, params, timeout_seconds)

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_dispatch)
    outcome = asyncio.run(web_dashboard.translate_lyrics_lines(["Hello my friend", "This is a song", "Sing with me"]))
    assert outcome["translated"] is True and outcome["failed"] == 0
    assert outcome["lines"] == ["[M] Hello my friend", "[M] This is a song", "[M] Sing with me"]
    assert any(src == "mymemory" for src, _ in fallback_calls)

    # 6) 번역 엔드포인트도 죽지 않는다 — 전부 실패해도 translated: False 로 정상 응답
    async def dead_http(url, params=None, timeout_seconds=5.0):
        return None

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", dead_http)
    web_dashboard.clear_lyrics_translation_cache()
    failed = asyncio.run(web_dashboard.attach_lyrics_translation({
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [{"time": 1.0, "text": "君のことが好きだよ"}, {"time": 2.0, "text": "ずっとそばにいて"}],
        "plain": "",
    }))
    assert failed["translated"] is False
    web_dashboard.clear_lyrics_translation_cache()
    web_dashboard.clear_lyrics_cache()


def test_dashboard_16_0_lyrics_translate_api_and_endpoint(tmp_path, monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_lyrics_translation_cache()
    translate_calls = []

    async def fake_lrclib(url, params):
        track = params.get("track_name") or ""
        if url == web_dashboard.LYRICS_API_GET_URL and track == "夜に駆ける":
            return {
                "trackName": "夜に駆ける", "artistName": "YOASOBI", "duration": 261.0,
                "syncedLyrics": "[00:01.00] 沈むように溶けてゆくように\n[00:05.00] 二人だけの空が広がる夜に",
                "plainLyrics": "沈むように溶けてゆくように\n二人だけの空が広がる夜に",
            }
        if url == web_dashboard.LYRICS_API_GET_URL and track == "밤편지":
            return {
                "trackName": "밤편지", "artistName": "IU", "duration": 283.0,
                "syncedLyrics": "[00:01.00] 첫 줄 사랑해\n[00:03.50] 둘째 줄 그대여",
                "plainLyrics": "첫 줄 사랑해\n둘째 줄 그대여",
            }
        if url == web_dashboard.LYRICS_API_SEARCH_URL:
            return []
        return None

    async def fake_translate_get(url, params=None, timeout_seconds=5.0):
        translate_calls.append(dict(params or {}))
        lines = str((params or {}).get("q") or "").split("\n")
        return [[["\n".join("한국어 뜻 " + line for line in lines), params.get("q"), None, None, 10]], None, "ja"]

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_translate_get)

    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 1) translate=1 — 일본어 가사에 한국어 뜻이 붙는다 (외부 번역 요청 1번)
        resp = await client.get("/api/lyrics", params={"title": "夜に駆ける", "artist": "YOASOBI", "duration": "261", "translate": "1"})
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] is True and body["found"] is True and body["translated"] is True
        assert body["target_lang"] == "ko" and body["detected_lang"] == "ja"
        assert body["lines"][0]["text"] == "沈むように溶けてゆくように"
        assert body["lines"][0]["tr"] == "한국어 뜻 沈むように溶けてゆくように"
        assert body["lines"][1]["tr"] == "한국어 뜻 二人だけの空が広がる夜に"
        assert len(translate_calls) == 1

        # 2) 같은 곡 다시 → 번역 캐시로 외부 요청 0
        resp2 = await client.get("/api/lyrics/translate", params={"title": "夜に駆ける", "artist": "YOASOBI", "duration": "261"})
        assert resp2.status == 200
        body2 = await resp2.json()
        assert body2["translated"] is True and body2["lines"][0]["tr"] == body["lines"][0]["tr"]
        assert len(translate_calls) == 1

        # 3) 번역 파라미터 없는 요청은 예전 모양 그대로 (tr·translated 키 없음)
        resp3 = await client.get("/api/lyrics", params={"title": "夜に駆ける", "artist": "YOASOBI", "duration": "261"})
        body3 = await resp3.json()
        assert "translated" not in body3 and "tr" not in body3["lines"][0]

        # 4) 한국어 가사는 번역 요청 없이 translated: False
        before = len(translate_calls)
        resp4 = await client.get("/api/lyrics/translate", params={"title": "IU - 밤편지", "artist": "IU", "duration": "283"})
        body4 = await resp4.json()
        assert body4["translated"] is False and body4["translation_skipped"] == "korean"
        assert all("tr" not in line for line in body4["lines"])
        assert len(translate_calls) == before

        # 5) 제목이 없으면 400 (두 엔드포인트 모두)
        assert (await client.get("/api/lyrics/translate")).status == 400

    run_with_client(server, scenario)
    web_dashboard.clear_lyrics_translation_cache()
    web_dashboard.clear_lyrics_cache()


def test_dashboard_16_0_lyrics_translation_frontend_toggle_and_tr_lines_smoke():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    translated_mock = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "translated": True, "target_lang": "ko", "detected_lang": "ja",
        "lines": [
            {"time": 1.0, "text": "君のことが好きだよ", "tr": "너를 좋아해"},
            {"time": 5.5, "text": "ずっとそばにいて", "tr": "계속 곁에 있어 줘"},
            {"time": 12.0, "text": "사랑해", "tr": ""},
        ],
        "plain": "君のことが好きだよ\nずっとそばにいて\n사랑해",
    }
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "16.0", "last_seen": None},
        "/api/lyrics": translated_mock,
    }

    # 1) 마크업 — 인라인·전체화면 가사 헤더 양쪽에 [번역] 토글 버튼
    music_panel = page.split('id="panel-music"', 1)[1].split("</section>", 1)[0]
    inline_head = music_panel.split('class="card-head lyrics-head"', 1)[1].split("</div>\n          </div>", 1)[0]
    assert 'id="lyrics-tr-toggle-btn"' in inline_head and "번역" in inline_head
    fs_head = music_panel.split('id="lyrics-fs-head"', 1)[1].split("</div>\n          <p", 1)[0]
    assert 'id="lyrics-tr-toggle-fs-btn"' in fs_head and "번역" in fs_head
    assert 'var LYRICS_TRANSLATE_KEY = "botui_lyrics_translate";' in page
    assert 'html[data-lyrics-tr="0"] .lyric-tr { display: none !important; }' in page
    assert ".lyric-tr {" in page
    assert "font-size: 0.84em;" in _css_rule(page, ".lyric-tr")

    # 2) 기본 켜짐 — Bot UI 17.0 두 단계 로딩: 첫 요청은 번역 없는 원문(translate 없음).
    #    모의 응답이 tr 을 이미 담고 있으면 그걸로 끝나고 .lyric-tr 번역 줄이 원문 아래에 붙는다
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock)
    assert errors == [], f"boot threw: {errors}"
    fetch_log = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
    lyrics_urls = [u for u in fetch_log if u.startswith("/api/lyrics?")]
    assert lyrics_urls and "translate=1" not in lyrics_urls[0], lyrics_urls
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-tr')") == "1"
    assert ctx.eval("__el('lyrics-tr-toggle-btn').getAttribute('aria-pressed')") == "true"
    assert ctx.eval("__el('lyrics-tr-toggle-fs-btn').getAttribute('aria-pressed')") == "true"
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 2
    assert ctx.eval("__el('lyrics-list').children[0].children[0].className") == "lyric-text"
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "君のことが好きだよ"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].className") == "lyric-tr"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].textContent") == "너를 좋아해"
    assert ctx.eval("__el('lyrics-list').children[1].children[1].textContent") == "계속 곁에 있어 줘"
    # 번역이 빈 줄은 원문만 (자식 1개)
    assert ctx.eval("__el('lyrics-list').children[2].children.length") == 1
    # 활성 줄(1.2초 → 첫 줄)과 클릭 탐색은 그대로 — 활성 줄에 번역 줄이 함께 강조된다
    assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is True
    ctx.eval("window.__origPerfNow = performance.now; performance.now = function () { return 5200; };")
    ctx.eval(
        "for (var __ti = 0; __ti < window.__timers.list.length; __ti++) {"
        "  var __t = window.__timers.list[__ti];"
        "  if (__t.interval && __t.ms === 250) { __t.fn(); break; }"
        "}"
    )
    assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is True
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1

    # 3) [번역] 끄기 → localStorage 0 · html[data-lyrics-tr="0"] · aria-pressed false
    ctx.eval("__el('lyrics-tr-toggle-btn').click()")
    assert ctx.eval("localStorage.getItem('botui_lyrics_translate')") == "0"
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-tr')") == "0"
    assert ctx.eval("__el('lyrics-tr-toggle-btn').getAttribute('aria-pressed')") == "false"
    assert ctx.eval("__el('lyrics-tr-toggle-fs-btn').getAttribute('aria-pressed')") == "false"
    # 전체화면 토글도 같은 상태를 공유한다
    ctx.eval("__el('lyrics-tr-toggle-fs-btn').click()")
    assert ctx.eval("localStorage.getItem('botui_lyrics_translate')") == "1"
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-tr')") == "1"

    # 4) 꺼진 상태로 부팅 → translate 파라미터 없이 요청하고 data-lyrics-tr="0"
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_lyrics_translate": "0"}, mock_responses=mock
    )
    assert errors2 == [], f"boot threw: {errors2}"
    assert ctx2.eval("document.documentElement.getAttribute('data-lyrics-tr')") == "0"
    urls2 = [u for u in json.loads(ctx2.eval("JSON.stringify(window.__fetchLog || [])")) if u.startswith("/api/lyrics?")]
    assert urls2 and "translate=1" not in urls2[0], urls2


def test_dashboard_16_0_lyrics_bg_blur_and_dim_sliders_independent_smoke():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")

    # 1) 마크업 — ⚙️ 설정 › 가사 스타일 안에 가사 배경 블러(52%) · 가사 배경 진하기(45%)
    right_col = page.split('<div class="settings-col">', 2)[2].split('<div class="settings-section">\n    <h3>계정</h3>', 1)[0]
    assert 'id="lyrics-blur-slider" min="0" max="100" step="1" value="52" aria-label="가사 배경 블러"' in right_col
    assert 'id="lyrics-blur-value">52%<' in right_col
    assert 'id="lyrics-dim-slider" min="0" max="100" step="1" value="45" aria-label="가사 배경 진하기"' in right_col
    assert 'id="lyrics-dim-value">45%<' in right_col
    assert right_col.index('id="lyric-size-slider"') < right_col.index('id="lyrics-blur-slider"') < right_col.index('id="lyric-style-reset-btn"')
    assert 'var LYRICS_BLUR_KEY = "botui_lyrics_blur";' in page
    assert 'var LYRICS_DIM_KEY = "botui_lyrics_dim";' in page
    assert "var LYRICS_BLUR_DEFAULT = 52;" in page and "var LYRICS_DIM_DEFAULT = 45;" in page
    # 전체화면 가사 스크림은 전용 변수(--lyrics-bg-dim)만 따라간다 — 대시보드 --ambient-opacity 와 무관
    assert 'html[data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(6, 8, 14, var(--lyrics-bg-dim, 0.55)); }' in page
    assert 'html[data-theme="light"][data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(242, 246, 252, var(--lyrics-bg-dim, 0.55)); }' in page
    assert "function refreshLyricsFsBackdrop()" in page
    assert "var blurPct = lyricsBgBlurPx();" in page
    assert "function lyricsBgBlurPx()" in page

    idle_mock = {
        "/api/status": _smoke_status_payload("Bot UI 17.0"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "16.0", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=idle_mock)
    assert errors == [], f"boot threw: {errors}"
    # 기본값 — 진하기 45% → 스크림 알파 0.55 (Bot UI 16.6: 진하기 반전 — 값이 클수록 배경이 선명하다)
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "52px"
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.55"
    assert ctx.eval("__text('lyrics-blur-value')") == "52%"
    assert ctx.eval("__text('lyrics-dim-value')") == "45%"

    # 2) 대시보드 블러를 0% 로 내려도 가사 블러는 자기 값 그대로 (완전 별개)
    ctx.eval(
        "var __ab = __el('ambient-blur-slider'); __ab.value = '0';"
        "__ab.dispatchEvent({ type: 'input', target: __ab });"
    )
    assert ctx.eval("document.documentElement.style.getPropertyValue('--ambient-blur')") == "0px"
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "52px"

    # 3) 가사 배경 블러 80% → --lyrics-bg-blur 80px · 저장 · 라벨
    ctx.eval(
        "var __lb = __el('lyrics-blur-slider'); __lb.value = '80';"
        "__lb.dispatchEvent({ type: 'input', target: __lb });"
    )
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "80px"
    assert ctx.eval("localStorage.getItem('botui_lyrics_blur')") == "80"
    assert ctx.eval("__text('lyrics-blur-value')") == "80%"
    assert ctx.eval("document.documentElement.style.getPropertyValue('--ambient-blur')") == "0px"

    # 4) 가사 배경 진하기 30% → 스크림 알파 (100 - 30) / 100 = 0.70 (--ambient-opacity 는 그대로)
    ctx.eval(
        "var __od = __el('lyrics-dim-slider'); __od.value = '30';"
        "__od.dispatchEvent({ type: 'input', target: __od });"
    )
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.70"
    assert ctx.eval("localStorage.getItem('botui_lyrics_dim')") == "30"
    assert ctx.eval("__text('lyrics-dim-value')") == "30%"
    assert ctx.eval("document.documentElement.style.getPropertyValue('--ambient-opacity')") == ""

    # 5) 가사 스타일 기본값 버튼 → 블러 52% · 진하기 45% 복귀, 저장 삭제
    ctx.eval("__el('lyric-style-reset-btn').click()")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "52px"
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.55"
    assert ctx.eval("localStorage.getItem('botui_lyrics_blur')") is None
    assert ctx.eval("localStorage.getItem('botui_lyrics_dim')") is None
    assert ctx.eval("__text('lyrics-blur-value')") == "52%"
    assert ctx.eval("__text('lyrics-dim-value')") == "45%"

    # 6) 저장된 값으로 부팅하면 바로 적용 — 진하기 40% → 스크림 알파 0.60
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_lyrics_blur": "20", "botui_lyrics_dim": "40"}, mock_responses=idle_mock
    )
    assert errors2 == [], errors2
    assert ctx2.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "20px"
    assert ctx2.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.60"
    assert ctx2.eval("__el('lyrics-blur-slider').value") == "20"
    assert ctx2.eval("__el('lyrics-dim-slider').value") == "40"

    # 7) 전체화면 가사가 열린 상태에서 가사 배경 블러를 바꾸면 전용 프리블러를 새 반지름으로 다시 굽는다
    payload = _lyrics_playing_status_payload(position=1.2)
    payload["player"]["current"]["thumbnail"] = "https://example.com/art1.jpg"
    play_mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "16.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx3, errors3 = _run_dashboard_boot_in_quickjs(page, local_storage={"botui_ambient_blur": "0"}, mock_responses=play_mock)
    assert errors3 == [], errors3
    ctx3.eval(
        "(function () {"
        "  window.__objURLs = { created: [], revoked: [] };"
        "  URL.createObjectURL = function () { var u = 'blob:lfs-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };"
        "  URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };"
        "  var SyncImage = function () {"
        "    var self = this; self.onload = null; self.onerror = null; self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';"
        "    Object.defineProperty(self, 'src', { get: function () { return self._src; }, set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } } });"
        "  };"
        "  globalThis.Image = SyncImage; window.Image = SyncImage;"
        "})();"
    )
    _lyrics_run_pending(ctx3)
    ctx3.eval("__el('lyrics-fullscreen-btn').click()")
    assert ctx3.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    assert json.loads(ctx3.eval("JSON.stringify(window.__objURLs.created)")) == ["blob:lfs-1"]
    ctx3.eval(
        "var __lb3 = __el('lyrics-blur-slider'); __lb3.value = '80';"
        "__lb3.dispatchEvent({ type: 'input', target: __lb3 });"
    )
    # Bot UI 16.6: 블러 슬라이더 input 은 60ms 디바운스 뒤 새 설정으로 다시 굽는다
    _run_short_timers(ctx3, 100)
    created = json.loads(ctx3.eval("JSON.stringify(window.__objURLs.created)"))
    assert created == ["blob:lfs-1", "blob:lfs-2"], created
    assert "blob:lfs-1" in json.loads(ctx3.eval("JSON.stringify(window.__objURLs.revoked)"))
    assert ctx3.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("blob:lfs-2") >= 0
    # 가사 배경 진하기는 CSS 변수만 바꿔 즉시 스크림 알파에 반영된다 (재렌더·요청 없음)
    ctx3.eval(
        "var __od3 = __el('lyrics-dim-slider'); __od3.value = '30';"
        "__od3.dispatchEvent({ type: 'input', target: __od3 });"
    )
    assert ctx3.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.70"
    assert json.loads(ctx3.eval("JSON.stringify(window.__objURLs.created)")) == ["blob:lfs-1", "blob:lfs-2"]


def test_dashboard_16_0_ambient_static_no_drift_and_idle_hides_ambient():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")
        style = page.split("<style>", 1)[1].split("</style>", 1)[0]

        # 1) 앰비언트 배경은 고정(fixed) 레이어 — transform: none · animation: none (드리프트 0)
        ambient_bg = _css_rule(page, ".ambient-bg")
        assert "position: fixed; inset: 0;" in ambient_bg
        assert "transform: none; animation: none;" in ambient_bg
        ambient = _css_rule(page, ".ambient-layer")
        assert "position: fixed; inset: 0;" in ambient
        assert "transform: none; animation: none;" in ambient
        assert "translateZ" not in ambient and "translate3d" not in ambient
        assert "transition: opacity 0.9s ease;" in ambient   # 곡이 바뀔 때만 opacity 크로스페이드
        lyrics_layer = _css_rule(page, ".ambient-lyrics-layer")
        assert "position: fixed; inset: 0;" in lyrics_layer
        assert "transform: none; animation: none;" in lyrics_layer

        # 2) 어떤 @keyframes 도 .ambient-layer 를 움직이지 않는다
        for block in re.findall(r"@keyframes\s+([\w-]+)\s*\{", style):
            assert "ambient" not in block.lower(), block
        for m in re.finditer(r"@keyframes\s+[\w-]+\s*\{((?:[^{}]|\{[^{}]*\})*)\}", style):
            body = m.group(1)
            assert "translate" not in body or "ambient" not in body
        assert not re.search(r"animation:[^;}]*\b(ambient|drift|zoom|kenburns)\b", style, re.I)
        assert not re.search(r"animation-name:[^;}]*\b(ambient|drift|pan|zoom|kenburns)\b", style, re.I)
        assert "ambient-drift" not in page and "ambientDrift" not in page and "kenburns" not in page.lower()

        # 3) 보이지 않을 때의 GPU 비용 0 — 숨김 패널·닫힌 모달·저사양은 backdrop-filter: none / display: none
        assert "backdrop-filter: none; -webkit-backdrop-filter: none;" in _css_rule(page, ".settings-modal")
        assert "backdrop-filter: none; -webkit-backdrop-filter: none;" in _css_rule(page, ".search-results-panel")
        assert "data-perf" not in page
        assert 'html[data-glass="off"] .ambient-bg' not in page and 'html[data-glass="off"] .ambient-layer' not in page
        # 정적 카드·레이어에 상시 will-change 없음 (움직이는 드로어·드래그 알약·플레이어 바에만)
        for sel in (".card", ".stat-card", ".ambient-bg", ".ambient-layer", ".lyrics-card", ".news-list"):
            rule = _css_rule(page, sel) if re.search(r"(?m)^" + re.escape(sel) + r"\s*\{", page) else ""
            assert "will-change" not in rule, sel
        assert ".ambient-layer.is-fading { will-change: opacity; }" in page

        # 4) 절전(data-idle="1")이면 앰비언트 배경·레이어·스크림을 통째로 숨긴다
        assert 'html[data-idle="1"] .ambient-bg { display: none !important; }' in page
        idle_hide = page.split('html[data-idle="1"] .ambient-bg .ambient-layer,', 1)[1].split("}", 1)[0]
        assert "visibility: hidden !important;" in idle_hide
        assert "opacity: 0 !important;" in idle_hide
        assert "animation: none !important;" in idle_hide
        assert 'html[data-idle="1"] .ambient-bg .ambient-scrim {' in page

        # 5) visibilitychange — document.hidden 이면 0ms 지연 없이 즉시 sleepHiddenTab() (data-idle="1" + 타이머 정지)
        assert "function sleepHiddenTab()" in page
        sleep_fn = page.split("function sleepHiddenTab() {", 1)[1].split("\n  }", 1)[0]
        assert 'document.documentElement.setAttribute("data-idle", "1");' in sleep_fn
        assert "pauseIdleTimers();" in sleep_fn
        vis = page.split('document.addEventListener("visibilitychange", function () {', 1)[1].split("});", 1)[0]
        assert "sleepHiddenTab();" in vis and "stopPolling();" in vis
        assert "wakeFromIdleSleep();" in vis
        assert 'window.addEventListener("pagehide", function () { sleepHiddenTab(); });' in page

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)

    # 6) QuickJS — 탭 숨김 → 즉시 data-idle · 타이머 정지 / 복귀 → 해제 · 폴링·가사 틱 재개 · 상태 동기화
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "16.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock)
    assert errors == [], f"boot threw: {errors}"
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") is None

    def interval_ms():
        return json.loads(ctx.eval(
            "JSON.stringify(window.__timers.list.filter(function (t) { return t.interval; }).map(function (t) { return t.ms; }))"
        ))

    assert 1500 in interval_ms() and 250 in interval_ms() and 1000 in interval_ms()
    fetches_before = len(json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])")))

    # document.hidden = true + visibilitychange → 0ms 만에 data-idle="1" (60초 대기 없음)
    ctx.eval("document.hidden = true; document.visibilityState = 'hidden'; document.dispatchEvent({ type: 'visibilitychange' });")
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") == "1"
    assert interval_ms() == []   # 폴링(1500)·진행률/가동시간(1000)·가사(250) 전부 정지
    # 숨김 중 60초 타이머도 해제되어 있어야 한다 (idleTimer 없음)
    assert 60000 not in json.loads(ctx.eval(
        "JSON.stringify(window.__timers.list.filter(function (t) { return !t.interval; }).map(function (t) { return t.ms; }))"
    ))

    # 다시 보임 → 즉시 해제 · 배경 복구 · 폴링/가사 틱 재개 · 새 상태 동기화 1회
    ctx.eval("document.hidden = false; document.visibilityState = 'visible'; document.dispatchEvent({ type: 'visibilitychange' });")
    _lyrics_run_pending(ctx)
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") is None
    ms = interval_ms()
    assert 1500 in ms and 250 in ms and 1000 in ms
    fetches_after = len(json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])")))
    assert fetches_after > fetches_before

    # 가사 틱은 data-idle="1" 이면 전체화면이어도 멈춘다
    tick = page.split("function lyricsTick() {", 1)[1].split("\n  }", 1)[0]
    assert 'if (document.documentElement.getAttribute("data-idle") === "1") { return; }' in tick


def test_dashboard_16_0_uptime_bars_fold_swipe_zindex_mobile_scroll_and_autoscroll_smoke():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    fold_end = "/* ── 휴대폰 (≤ 640px)"
    fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]

    # 1) 폴드 가로 스와이프 제외 목록에 72시간 막대 4종(+실제 클래스) 포함
    ignore_line = [ln for ln in page.splitlines() if "var FOLD_RAIL_SWIPE_IGNORE =" in ln][0]
    for sel in (".uptime-bars", ".uptime-bar", ".uptime-chart", ".status-bars", ".st-bars", ".st-bar", "#uptime-bars"):
        assert sel in ignore_line, sel
    assert "var FOLD_RAIL_SWIPE_IGNORE_OPEN = FOLD_RAIL_SWIPE_IGNORE +" in page

    # 2) z-index — 펼친 드로어(40) > 딤 배경(30) > 상태 막대·카드(일반 흐름) · 열린 드로어 표면 알파 보강
    rail_shell = _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")
    assert "z-index: 40;" in rail_shell
    backdrop = _indented_css_rule(fold_css, ".fold-rail-backdrop")
    assert "z-index: 30;" in backdrop
    assert "z-index: 40;" in _indented_css_rule(fold_css, 'html[data-fold-rail="open"] .sidebar')
    assert "calc(var(--glass-alpha, 0.58) + 0.18)" in _indented_css_rule(fold_css, 'html[data-fold-rail="open"] .sidebar')
    assert "calc(var(--glass-alpha, 0.62) + 0.18)" in fold_css
    # 막대·툴팁은 드로어(z 40)보다 낮은 z-index
    assert "position: absolute; z-index: 6; top: 0; left: 0;" in page
    assert "z-index: 6;" in page and int(re.search(r"z-index:\s*(\d+)", rail_shell).group(1)) > 30

    # 3) 모바일(≤640px) — 6px 최소 폭 + 좌우 스크롤 (막대가 이쑤시개처럼 얇아지지 않는다)
    mobile_css = page.split(fold_end, 1)[1].split("/* ── Bot UI 12.0: 소식 탭", 1)[0]
    assert ".st-bars { height: 52px; padding: 8px 8px; padding-bottom: 4px; gap: 3px; overflow-x: auto; overflow-y: hidden; -webkit-overflow-scrolling: touch; overscroll-behavior-x: contain; scrollbar-width: none; touch-action: pan-x; }" in mobile_css
    assert ".st-bars::-webkit-scrollbar { display: none; }" in mobile_css
    assert ".st-bar { min-width: 6px; flex: 0 0 6px; border-radius: 2px; }" in mobile_css
    assert "box.scrollLeft = box.scrollWidth;" in page

    # 4) QuickJS — 막대 위 오른쪽 스와이프는 드로어를 열지 않고, 빈 콘텐츠 위 스와이프는 연다
    history = [
        {"hour_label": str(h) + "시", "state": "online" if h < 70 else "unknown", "label": "정상 가동"}
        for h in range(72)
    ]
    payload = _lyrics_playing_status_payload(position=1.2)
    payload["uptime_history_72h"] = history
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "16.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], f"fold boot threw: {errors}"
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    assert ctx.eval("__el('uptime-bars').children.length") == 72

    # 모바일에서 스크롤 가능한 막대 → 가장 최근(오른쪽 끝)이 보이게 scrollLeft 를 오른쪽 끝으로
    payload2 = _lyrics_playing_status_payload(position=1.2)
    payload2["uptime_history_72h"] = history[:-1] + [{"hour_label": "71시", "state": "partial", "label": "재시작"}]
    ctx.eval("__el('uptime-bars').scrollWidth = 2000; __el('uptime-bars').clientWidth = 300;")
    ctx.eval("__setMock('/api/status', " + json.dumps(payload2, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {"
        "  var __t = window.__timers.list[__i];"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }"
        "}"
    )
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('uptime-bars').scrollLeft") == 2000

    # 막대 위 오른쪽 스와이프 → 드로어 열림 차단
    ctx.eval(
        "(function () {"
        "  var bar = __el('uptime-bars').children[10];"
        "  document.dispatchEvent({ type: 'touchstart', target: bar, touches: [{ clientX: 100, clientY: 300 }] });"
        "  document.dispatchEvent({ type: 'touchend', target: bar, changedTouches: [{ clientX: 260, clientY: 302 }] });"
        "})();"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    # 왼쪽으로 쓸어 막대를 훑어도(드로어 닫힘 포함) 드로어 상태를 건드리지 않는다
    ctx.eval("__el('fold-rail-toggle').click();")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    ctx.eval(
        "(function () {"
        "  var bar = __el('uptime-bars').children[10];"
        "  document.dispatchEvent({ type: 'touchstart', target: bar, touches: [{ clientX: 260, clientY: 300 }] });"
        "  document.dispatchEvent({ type: 'touchend', target: bar, changedTouches: [{ clientX: 100, clientY: 301 }] });"
        "})();"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    # 빈 콘텐츠 위 오른쪽 스와이프는 여전히 드로어를 연다 (닫은 뒤)
    ctx.eval("__el('fold-rail-toggle').click();")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    ctx.eval(
        "(function () {"
        "  var content = document.querySelector('.content');"
        "  document.dispatchEvent({ type: 'touchstart', target: content, touches: [{ clientX: 100, clientY: 300 }] });"
        "  document.dispatchEvent({ type: 'touchend', target: content, changedTouches: [{ clientX: 260, clientY: 302 }] });"
        "})();"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"


def test_dashboard_16_0_settings_modal_scroll_logout_and_fold_bottom_no_dead_strip():
    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")
        fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
        fold_end = "/* ── 휴대폰 (≤ 640px)"
        fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]

        # 1) #settings-modal — 스크롤 가능한 높이 상한 + 아래 여백으로 로그아웃 버튼이 절대 잘리지 않는다
        assert 'class="settings-modal settings-card" id="settings-modal"' in page
        modal = _css_rule(page, ".settings-modal")
        assert "max-height: min(88dvh, 760px);" in modal
        assert "overflow-y: auto;" in modal
        assert "-webkit-overflow-scrolling: touch;" in modal
        assert "overscroll-behavior: contain;" in modal
        assert "padding: 18px 18px 26px;" in modal
        card_rule = _css_rule(page, ".settings-card")
        assert "max-height: min(88dvh, 760px);" in card_rule
        assert "overflow-y: auto;" in card_rule
        assert "-webkit-overflow-scrolling: touch;" in card_rule
        # 로그아웃 버튼은 계정 섹션 마지막에 있고 설정 카드 스크롤 안에 들어간다
        assert modal.count("visibility: hidden") == 1
        account = page.split("<h3>계정</h3>", 1)[1].split("</section>", 1)[0]
        assert 'id="settings-logout-btn"' in account
        assert account.index("settings-logout") > account.index('id="settings-account-sub"')

        # 2) 설정 모달 표면은 유리 투명도(--settings-modal-bg) · 유리 블러(var(--glass-blur))를 따라간다
        assert "background: var(--settings-modal-bg, rgba(14, 17, 24, 0.81));" in modal
        assert '[data-theme="light"] .settings-modal { background: var(--settings-modal-bg, rgba(255, 255, 255, 0.91)); }' in page
        assert "backdrop-filter: var(--glass-blur); -webkit-backdrop-filter: var(--glass-blur);" in _css_rule(
            page, ".settings-modal.open:not(.is-closing)"
        )
        assert 'rootStyle.setProperty("--settings-modal-bg", "rgba(" + modalRgb + "," + combined.toFixed(3) + ")");' in page
        assert 'rootStyle.removeProperty("--settings-modal-bg");' in page

        # 3) 폴드 하단 빈 띠 픽스 — .main-col 에 player-h 만큼의 잘라내기 padding-bottom 이 없다
        assert ".main-col { margin-left: 64px; padding-bottom: 0; touch-action: pan-y; }" in fold_css
        assert "padding-bottom: calc(var(--player-h, 72px) + 48px)" not in fold_css
        content = _indented_css_rule(fold_css, ".content")
        assert "padding: 10px 16px calc(var(--player-h, 72px) + 28px);" in content
        assert 'html[data-lyrics="1"][data-tab="music"] .main-col { padding-bottom: 0; }' in fold_css
        # 플레이어 바가 내려가 숨으면 64px 레일·딤 배경도 화면 아래 끝까지 이어진다
        assert "html.fold-player-hidden .sidebar { bottom: 0; max-height: calc(100vh - 10px); max-height: calc(100dvh - 10px); }" in fold_css
        assert "html.fold-player-hidden .fold-rail-backdrop { bottom: 0; }" in fold_css
        # 기본(플레이어 바 보임)일 때 레일은 여전히 플레이어 바 위에서 끝난다
        rail_shell = _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")
        assert "bottom: calc(var(--player-h, 72px) + 10px);" in rail_shell

    # 4) QuickJS — 가라데이션 값 실시간 반영 · 기본값 리셋 · 퍼스널 스토리지 복원
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    idle_mock = {
        "/api/status": _smoke_status_payload("Bot UI 17.0"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "16.0", "last_seen": None},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=idle_mock)
    assert errors == [], f"boot threw: {errors}"
    # 기본(72%)은 속성을 지워 CSS 기본값
    assert ctx.eval("document.documentElement.style.getPropertyValue('--settings-modal-bg')") == ""
    ctx.eval(
        "var __go = __el('glass-opacity-slider'); __go.value = '40';"
        "__go.dispatchEvent({ type: 'input', target: __go });"
    )
    modal_bg = ctx.eval("document.documentElement.style.getPropertyValue('--settings-modal-bg')")
    assert modal_bg.startswith("rgba(14,17,24,"), modal_bg
    # 40% → scale 0.5556 → surface-modal alpha 0.411 → 베일 0.28 합성 = 0.576
    assert modal_bg == "rgba(14,17,24,0.576)", modal_bg
    ctx.eval("__el('ambient-reset-btn').click()")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--settings-modal-bg')") == ""


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 폴드 검색 버튼·검색창 복구 · 가사 싱크 조절 · 전체화면 가사 배경 팝오버 · 가사 후보 길이 근접 순위
# ---------------------------------------------------------------------------
def test_dashboard_16_1_fold_search_button_and_pill_visible_above_drawer():
    import esprima

    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    fold_end = "/* ── Bot UI 15.1: 데스크톱·폴드(>640px)"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")
        fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]

        # 1) 16.0 회귀 픽스 — 검색 위젯(z 45)이 드로어(z 40) · 딤 배경(z 30)보다 항상 위에 있다
        shell = _indented_css_rule(fold_css, ".topbar .search-shell")
        assert "position: fixed;" in shell
        assert "z-index: 45;" in shell
        shell_z = int(re.search(r"z-index:\s*(\d+)", shell).group(1))
        sidebar_z = int(re.search(r"z-index:\s*(\d+)", _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")).group(1))
        open_sidebar_z = int(re.search(r"z-index:\s*(\d+)", _indented_css_rule(fold_css, 'html[data-fold-rail="open"] .sidebar')).group(1))
        backdrop_z = int(re.search(r"z-index:\s*(\d+)", _indented_css_rule(fold_css, ".fold-rail-backdrop")).group(1))
        assert sidebar_z == open_sidebar_z == 40
        assert backdrop_z == 30
        assert shell_z == 45 and shell_z > sidebar_z > backdrop_z
        # 검색 위젯은 화면 밖/안쪽으로 잘리지 않는다 — fixed 위치 · overflow hidden/clip-path/display none 없음
        assert "left: 14px;" in shell
        assert "bottom: calc(var(--player-h, 72px) + 14px);" in shell
        assert "width: calc(var(--side-w) - 28px);" in shell
        assert "display: none" not in shell
        assert "clip-path" not in shell
        assert "overflow: hidden" not in shell
        assert "opacity: 0" not in shell
        assert "pointer-events: none" not in shell

        # 2) 접힘 — 44×44 원형 🔍 버튼이 64px 레일 한가운데(justify-content: center)에 보이고,
        #    플레이어 바가 숨으면 같은 속도로 아래로 내려온다
        assert 'html[data-fold-rail="collapsed"] .topbar .search-shell { justify-content: center; }' in fold_css
        assert 'html[data-fold-rail="collapsed"] .fold-rail-search { display: inline-flex; }' in fold_css
        assert 'html[data-fold-rail="collapsed"] .topbar .search-shell .search-form { display: none; }' in fold_css
        rail_search = _indented_css_rule(fold_css, ".fold-rail-search")
        assert "width: 44px; height: 44px; flex: 0 0 44px;" in rail_search
        assert "display: none; align-items: center; justify-content: center;" in rail_search
        assert "html.fold-player-hidden .fold-rail-search { transform: translate3d(0, var(--player-h, 72px), 0); }" in fold_css
        assert "transition: transform 260ms cubic-bezier(0.22, 1, 0.36, 1);" in rail_search

        # 3) 펼침 — 드로어 안의 42px 둥근 🔍 노래 · 아티스트 검색 알약은 display: flex (기본값)이고
        #    접힘에서만 display: none 으로 숨는다
        search_form = _indented_css_rule(fold_css, ".topbar .search-shell .search-form")
        assert "display: flex;" in search_form
        assert "height: 42px;" in search_form
        assert "border-radius: 999px;" in search_form
        assert 'html[data-fold-rail="collapsed"] .topbar .search-shell .search-form { display: none; }' in fold_css
        # 검색 결과 패널도 같은 스택 컨텍스트(45) 안에서 드로어 위에 뜬다
        results = _indented_css_rule(fold_css, ".topbar .search-shell .search-results-panel")
        assert "position: fixed;" in results
        # 폴드 전용 규칙은 폴드 블록 안에만 있다 — PC·휴대폰 불변
        before_fold = page.split(fold_head, 1)[0]
        mobile_css = page.split(fold_end, 1)[1]
        assert "z-index: 45;" not in before_fold
        assert "z-index: 45;" not in mobile_css

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)

    # 4) QuickJS — 접힌 레일에서 🔍 클릭 → 드로어 열림 · 검색 제출 → 결과 표시
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
        "/api/search": {
            "ok": True,
            "results": [
                {
                    "title": "노래 하나", "uploader": "가수", "duration_seconds": 210,
                    "duration_text": "3:30", "thumbnail": "",
                    "webpage_url": "https://www.youtube.com/watch?v=abc",
                }
            ],
        },
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], f"fold boot threw: {errors}"
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"
    assert ctx.eval("__el('fold-rail-search').getAttribute('aria-label')") == "노래 검색"
    ctx.eval("__el('fold-rail-search').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "open"
    assert ctx.eval("__el('search-input').getAttribute('placeholder')") == "노래 · 아티스트 검색"
    ctx.eval("__el('search-input').value = '테스트 노래';")
    ctx.eval("__el('search-form').dispatchEvent({ type: 'submit', preventDefault: function () {} });")
    _lyrics_run_pending(ctx)
    fetches = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
    assert any(u.startswith("/api/search?q=") for u in fetches), fetches
    assert ctx.eval("__el('search-results-card').hidden") is False
    assert ctx.eval("__el('search-results').children.length") == 1


def test_dashboard_16_3_lyrics_offset_controls_removed_and_legacy_storage_ignored_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    music_panel = page.split('id="panel-music"', 1)[1].split("</section>", 1)[0]

    # 1) Bot UI 16.6: 수동 가사 싱크 조절(− · 0.0s · +)은 인라인 헤더 · 전체화면 헤더 · 배경 팝오버 어디에도 없다
    assert "lyrics-offset-ctl" not in page
    assert "data-lyrics-offset" not in page
    assert "lyrics-offset-readout" not in page
    assert "0.0s" not in music_panel
    assert "싱크 조절" not in page
    fs_head = music_panel.split('id="lyrics-fs-head"', 1)[1].split("</div>\n          <p", 1)[0]
    assert "lyrics-tr-toggle-fs-btn" in fs_head and "lyrics-fs-bg-btn" in fs_head and "lyrics-fs-exit-btn" in fs_head
    pop = music_panel.split('id="lyrics-bg-pop"', 1)[1]
    assert "lyrics-alt-next-btn" in pop and "🔄 다음" in pop

    # 2) JS — 옛 localStorage botui_lyrics_offset 은 읽지도 쓰지도 않고 항상 0 (곡이 -10.5s 에 묶이지 않는다)
    assert 'var LYRICS_OFFSET_KEY = "botui_lyrics_offset";' not in page
    assert "var LYRICS_OFFSET_STEP = 0.5;" not in page
    assert "function currentLyricsOffset() { return 0; }" in page
    assert "var shifted = Number(elapsed) + currentLyricsOffset();" in page
    assert "commitSeekTime(Math.max(0, time - currentLyricsOffset()));" in page
    assert 'if (Number(lines[mid].time) <= shifted + 0.05)' in page

    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
        "/api/action": {"ok": True, "action": "seek", "message": "위치를 옮겼어요."},
    }
    # 3) 예전에 -10.5 초로 저장해 둔 값이 남아 있어도 무시 — 오프셋 0 으로 동작한다
    seeded = json.dumps({"t:아이유 밤편지|아이유": -10.5}, ensure_ascii=False)
    ctx, errors = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_lyrics_offset": seeded}, mock_responses=mock
    )
    assert errors == [], f"boot threw: {errors}"
    assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is True

    # 4) 경과 5.0초(줄2 5.5초 직전) — 옛 -10.5초 값이 적용됐다면 3번째 줄까지 넘어갔겠지만 지금은 첫 줄 그대로
    ctx.eval("window.__origPerfNow = performance.now; performance.now = function () { return 3800; };")
    ctx.eval(
        "for (var __ti = 0; __ti < window.__timers.list.length; __ti++) {"
        "  var __t = window.__timers.list[__ti];"
        "  if (__t.interval && __t.ms === 250) { __t.fn(); break; }"
        "}"
    )
    assert ctx.eval("__el('lyrics-list').children[0].classList.contains('is-active')") is True
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1

    # 5.8초를 넘기면 두 번째 줄이 활성 (보정 0)
    ctx.eval("performance.now = function () { return 4600; };")
    ctx.eval(
        "for (var __ti2 = 0; __ti2 < window.__timers.list.length; __ti2++) {"
        "  var __t2 = window.__timers.list[__ti2];"
        "  if (__t2.interval && __t2.ms === 250) { __t2.fn(); break; }"
        "}"
    )
    assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is True
    assert ctx.eval("document.querySelectorAll('.lyrics-line.is-active').length") == 1

    # 5) 줄 클릭 탐색도 보정 없이 그 줄의 시각 그대로 (12.0초 줄 → 12.0초로 탐색)
    ctx.eval(
        "window.__origFetch = fetch; window.__fetchBodies = [];"
        "fetch = function (url, opts) {"
        "  window.__fetchBodies.push({ url: String(url), body: (opts && opts.body) ? String(opts.body) : '' });"
        "  return window.__origFetch(url, opts);"
        "};"
    )
    ctx.eval("__el('lyrics-list').children[2].click()")
    _lyrics_run_pending(ctx)
    bodies = json.loads(ctx.eval("JSON.stringify(window.__fetchBodies || [])"))
    seek_calls = [
        item for item in bodies
        if item["url"].split("?")[0] == "/api/action" and '"action":"seek"' in item["body"]
    ]
    assert seek_calls, bodies
    assert json.loads(seek_calls[-1]["body"])["position_seconds"] == 12.0


def test_dashboard_16_1_fullscreen_lyrics_bg_popover_sliders_sync_and_close_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    music_panel = page.split('id="panel-music"', 1)[1].split("</section>", 1)[0]
    fs_head = music_panel.split('id="lyrics-fs-head"', 1)[1].split("</div>\n          <p", 1)[0]

    # 1) 마크업 — 전체화면 헤더 [배경] 버튼 + 플로팅 팝오버(블러 · 진하기 · 싱크 조절)
    assert 'id="lyrics-fs-bg-btn"' in fs_head and ">배경<" in fs_head
    assert 'aria-expanded="false" aria-controls="lyrics-bg-pop"' in fs_head
    assert fs_head.index('id="lyrics-tr-toggle-fs-btn"') < fs_head.index('id="lyrics-fs-bg-btn"') < fs_head.index('id="lyrics-fs-exit-btn"')
    assert 'class="lyrics-bg-pop" id="lyrics-bg-pop" role="dialog" aria-label="가사 배경 설정" hidden' in music_panel
    assert 'id="lyrics-fs-blur-slider" min="0" max="100" step="1" value="52" aria-label="가사 배경 블러"' in music_panel
    assert 'id="lyrics-fs-blur-value">52%<' in music_panel
    assert 'id="lyrics-fs-dim-slider" min="0" max="100" step="1" value="45" aria-label="가사 배경 진하기"' in music_panel
    assert 'id="lyrics-fs-dim-value">45%<' in music_panel
    pop_html = music_panel.split('id="lyrics-bg-pop"', 1)[1]
    # Bot UI 16.6: 팝오버에서 수동 싱크 조절 제거 — 블러 · 진하기 · 다른 가사만 남는다
    assert "싱크 조절" not in pop_html and 'data-lyrics-offset' not in pop_html
    assert 'id="lyrics-alt-next-btn"' in pop_html
    # CSS — 플로팅 유리 팝오버 · hidden 일 때 display:none · 저사양은 블러/그림자 없음
    pop_css = _css_rule(page, ".lyrics-bg-pop")
    assert "position: absolute;" in pop_css and "z-index: 82;" in pop_css and "border-radius: 18px;" in pop_css
    assert "backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.3);" in pop_css
    assert ".lyrics-bg-pop[hidden] { display: none !important; }" in page
    # Bot UI 17.0: 저사양 lite 규칙 제거 — 리퀴드 글래스 끄기는 팝오버의 유리 블러도 끈다
    assert 'html[data-perf="lite"]' not in page
    assert 'html[data-glass="off"] .lyrics-bg-pop { -webkit-backdrop-filter: none !important; backdrop-filter: none !important; }' in page
    assert "var lyricsPopBlurSlider = $(\"lyrics-fs-blur-slider\");" in page
    assert "var lyricsPopDimSlider = $(\"lyrics-fs-dim-slider\");" in page

    payload = _lyrics_playing_status_payload(position=1.2)
    payload["player"]["current"]["thumbnail"] = "https://example.com/art1.jpg"
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock)
    assert errors == [], f"boot threw: {errors}"
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is True

    # 2) 전체화면 → [배경] 탭 → 팝오버 열림
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    assert ctx.eval("__el('lyrics-fs-bg-btn').getAttribute('aria-expanded')") == "false"
    ctx.eval("__el('lyrics-fs-bg-btn').click()")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is False
    assert ctx.eval("__el('lyrics-bg-pop').classList.contains('open')") is True
    assert ctx.eval("__el('lyrics-fs-bg-btn').getAttribute('aria-expanded')") == "true"

    # 3) 팝오버 블러 슬라이더 → 설정 모달 슬라이더 · 저장 · CSS 변수 · 라벨 실시간 동기화
    ctx.eval(
        "var __pb = __el('lyrics-fs-blur-slider'); __pb.value = '80';"
        "__pb.dispatchEvent({ type: 'input', target: __pb });"
    )
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "80px"
    assert ctx.eval("localStorage.getItem('botui_lyrics_blur')") == "80"
    assert ctx.eval("__el('lyrics-blur-slider').value") == "80"
    assert ctx.eval("__text('lyrics-blur-value')") == "80%"
    assert ctx.eval("__text('lyrics-fs-blur-value')") == "80%"
    # 반대 방향 — 설정 모달 진하기 슬라이더 → 팝오버 진하기 슬라이더·라벨도 따라온다
    ctx.eval(
        "var __sd = __el('lyrics-dim-slider'); __sd.value = '30';"
        "__sd.dispatchEvent({ type: 'input', target: __sd });"
    )
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.70"
    assert ctx.eval("localStorage.getItem('botui_lyrics_dim')") == "30"
    assert ctx.eval("__el('lyrics-fs-dim-slider').value") == "30"
    assert ctx.eval("__text('lyrics-fs-dim-value')") == "30%"
    assert ctx.eval("__text('lyrics-dim-value')") == "30%"
    # 기본값 리셋 → 두 화면 슬라이더 모두 52% · 45% 복귀
    ctx.eval("__el('lyric-style-reset-btn').click()")
    assert ctx.eval("__el('lyrics-fs-blur-slider').value") == "52"
    assert ctx.eval("__el('lyrics-fs-dim-slider').value") == "45"
    assert ctx.eval("__text('lyrics-fs-blur-value')") == "52%"
    assert ctx.eval("__text('lyrics-fs-dim-value')") == "45%"

    # 4) 팝오버 안쪽 탭은 열린 채 유지 · 바깥 탭 → 닫힘
    ctx.eval("document.dispatchEvent({ type: 'click', target: __el('lyrics-bg-pop') });")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is False
    ctx.eval("document.dispatchEvent({ type: 'click', target: document.body });")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is True
    assert ctx.eval("__el('lyrics-fs-bg-btn').getAttribute('aria-expanded')") == "false"
    # 5) Esc → 팝오버만 닫히고 전체화면 가사는 유지
    ctx.eval("__el('lyrics-fs-bg-btn').click()")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is False
    ctx.eval("document.dispatchEvent({ type: 'keydown', key: 'Escape' });")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is True
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    # 6) 전체화면 축소 → 팝오버도 함께 닫힌다
    ctx.eval("__el('lyrics-fs-bg-btn').click()")
    ctx.eval("__el('lyrics-fs-exit-btn').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") is None
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is True
    assert ctx.eval("__el('lyrics-fs-bg-btn').getAttribute('aria-expanded')") == "false"


def test_lyrics_16_1_duration_similarity_ranking_prefers_close_sync_candidate(monkeypatch):
    # 1) 길이 차이 단계 — ±2.5초 0 · ±6초 1 · ±15초 2 · ±25초 3 · 25초 초과 4(마지막 수단)
    assert web_dashboard.lyrics_duration_diff_tier(257, 259) == 0
    assert web_dashboard.lyrics_duration_diff_tier(253, 259) == 1
    assert web_dashboard.lyrics_duration_diff_tier(246, 259) == 2
    assert web_dashboard.lyrics_duration_diff_tier(240, 259) == 3
    assert web_dashboard.lyrics_duration_diff_tier(210, 259) == 4
    assert web_dashboard.lyrics_duration_diff_tier(None, 259) is None
    assert web_dashboard.lyrics_duration_diff_tier(257, None) is None

    # 2) LRCLIB — 먼저 나온 210초 다른 버전보다 뒤의 257초 싱크 후보가 이긴다
    records = [
        {
            "trackName": "神のまにまに", "artistName": "れるりり", "duration": 210.0,
            "syncedLyrics": "[00:01.00] 잘못된 버전", "plainLyrics": "잘못된 버전",
        },
        {
            "trackName": "神のまにまに", "artistName": "텐코 시부키", "duration": 257.0,
            "syncedLyrics": "[00:01.00] 맞는 버전", "plainLyrics": "맞는 버전",
        },
    ]
    assert web_dashboard.pick_best_lyrics_record(records, 259, "텐코 시부키")["duration"] == 257.0
    # 210초 다른 버전만 있으면 버리지 않고 마지막 수단으로 고른다 (25초 초과는 크게 감점)
    assert web_dashboard.pick_best_lyrics_record(records[:1], 259, "れるりり")["duration"] == 210.0
    far_record = dict(records[0], syncedLyrics="[00:01.00] 먼 후보", artistName="텐코 시부키")
    close_record = dict(records[1], artistName="텐코 시부키")
    assert web_dashboard._score_lyrics_record(close_record, 259) > web_dashboard._score_lyrics_record(far_record, 259) + 100

    # 3) NetEase · QQ — 앞 순번이어도 257초(±6초 이내) 싱크가 210초 다른 버전을 이긴다
    netease_songs = [
        {"id": 11, "name": "神のまにまに", "dt": 210000, "ar": [{"name": "텐코 시부키"}], "album": {"name": "a"}},
        {"id": 22, "name": "神のまにまに", "dt": 257000, "ar": [{"name": "텐코 시부키"}], "album": {"name": "b"}},
    ]
    assert web_dashboard.pick_best_netease_song(netease_songs, "神のまにまに", "텐코 시부키", 259)["id"] == 22
    qq_songs = [
        {"mid": "wrong", "name": "神のまにまに", "singer": [{"name": "텐코 시부키"}], "interval": 210},
        {"mid": "right", "name": "神のまにまに", "singer": [{"name": "텐코 시부키"}], "interval": 257},
    ]
    assert web_dashboard.pick_best_qq_song(qq_songs, "神のまにまに", "텐코 시부키", 259)["mid"] == "right"

    # 4) _lookup_lyrics_candidates — 먼저 나온 210초 결과를 바로 쓰지 않고 뒤 후보의 257초를 고른다
    async def fake_lrclib_lookup(title, artist, duration):
        if title == "A":
            return {
                "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 210.0,
                "lines": [{"time": 1.0, "text": "WRONG"}], "plain": "WRONG",
            }
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 257.0,
            "lines": [{"time": 1.0, "text": "RIGHT"}], "plain": "RIGHT",
        }

    async def empty_lookup(title, artist, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", empty_lookup)
    picked = asyncio.run(web_dashboard._lookup_lyrics_candidates([("A", ""), ("B", "")], 259))
    assert picked["lines"] == [{"time": 1.0, "text": "RIGHT"}]
    assert picked["duration"] == 257.0

    # 5) ±6초 이내 싱크를 찾으면 뒤 후보·다른 소스를 더 부르지 않고 바로 멈춘다
    calls = []

    async def fake_close_lookup(title, artist, duration):
        calls.append(title)
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 257.0,
            "lines": [{"time": 1.0, "text": "CLOSE"}], "plain": "CLOSE",
        }

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_close_lookup)
    picked2 = asyncio.run(web_dashboard._lookup_lyrics_candidates([("A", ""), ("B", "")], 259))
    assert calls == ["A"]
    assert picked2["lines"][0]["text"] == "CLOSE"

    # 6) 25초 넘게 다른 후보만 있어도 빈 결과 대신 마지막 수단으로 고른다 (다른 근접 후보가 없을 때)
    async def fake_far_only(title, artist, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 210.0,
            "lines": [{"time": 1.0, "text": "FAR"}], "plain": "FAR",
        }

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_far_only)
    picked3 = asyncio.run(web_dashboard._lookup_lyrics_candidates([("A", "")], 259))
    assert picked3["found"] is True and picked3["duration"] == 210.0

    # 7) fetch_lyrics 전체 흐름 — duration=259 로 257초 싱크 후보가 210초 다른 버전을 이긴다
    web_dashboard.clear_lyrics_cache()

    async def fake_fetch_sequence(candidates, duration):
        assert duration == 259
        return {
            "ok": True, "found": True, "synced": True, "source": "netease", "duration": 257.0,
            "lines": [{"time": 1.0, "text": "神のまにまに"}], "plain": "神のまにまに",
        }

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_candidates", fake_fetch_sequence)
    result = asyncio.run(web_dashboard.fetch_lyrics("(4K) 신의 뜻대로 ( 神のまにまに | れるりり)", "텐코 시부키", 259))
    assert result["found"] is True and result["duration"] == 257.0
    web_dashboard.clear_lyrics_cache()


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 시적인 다중 제공자 가사 번역 · 줄별 언어 감지 · 다른 가사 후보(alt)
#               · 폴드 검색 겹침 문맥 픽스 · 전체화면 가사 배경 · 가사 스크롤 유예 · 리소스 다이어트
# ---------------------------------------------------------------------------
def _clear_lyrics_translate_env(monkeypatch):
    for key in ("GEMINI_API_KEY", "GEMINI_MODEL", "OPENAI_API_KEY", "OPENAI_MODEL", "DEEPL_API_KEY"):
        monkeypatch.delenv(key, raising=False)


def test_lyrics_16_2_mixed_korean_english_per_line_language_and_no_echo(monkeypatch):
    import asyncio as _asyncio

    _clear_lyrics_translate_env(monkeypatch)
    web_dashboard.clear_lyrics_translation_cache()
    web_dashboard.clear_lyrics_cache()
    assert web_dashboard.lyrics_translate_provider_tag() == "free"

    # 1) 줄별 언어 분류 — 한국어 줄은 'ko', 외국어 줄만 ja / en / zh-CN
    assert web_dashboard.classify_lyrics_line("사랑의 종말론") == "ko"
    assert web_dashboard.classify_lyrics_line("It's over tonight") == "en"
    assert web_dashboard.classify_lyrics_line("君のことが好きだよ") == "ja"
    assert web_dashboard.classify_lyrics_line("東京") == "zh-CN"
    assert web_dashboard.classify_lyrics_line("사랑해 my love") == "en"   # 주로 외국어인 줄은 번역
    assert web_dashboard.classify_lyrics_line("") == ""
    assert web_dashboard.classify_lyrics_line("사랑해 baby") == "en"

    calls = []

    async def fake_translate_get(url, params=None, timeout_seconds=5.0):
        calls.append((url, dict(params or {})))
        assert url == web_dashboard.LYRICS_TRANSLATE_API_URL
        assert params.get("client") == "gtx" and params.get("tl") == "ko" and params.get("dt") == "t"
        sl = params.get("sl")
        # Bot UI 16.6: sl=auto 금지 — 줄별로 감지한 명시적 원문 언어만 보낸다
        assert sl in ("ja", "en", "zh-CN"), sl
        lines = str(params.get("q") or "").split("\n")
        translated = "\n".join("[" + sl + "] " + line for line in lines)
        return [[[translated, params.get("q"), None, None, 10]], None, sl]

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_translate_get)

    # 2) 혼합 곡 (한국어 + 영어) — 한국어 줄 "사랑의 종말론" 은 빈 tr · 에코 없음, 영어 줄만 sl=en 으로 번역
    mixed = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [
            {"time": 1.0, "text": "사랑의 종말론"},
            {"time": 2.0, "text": "It's over tonight"},
            {"time": 3.0, "text": "우리는 끝을 알면서도"},
            {"time": 4.0, "text": "We're still dancing in the dark"},
        ],
        "plain": "사랑의 종말론\nIt's over tonight\n우리는 끝을 알면서도\nWe're still dancing in the dark",
    }
    attached = _asyncio.run(web_dashboard.attach_lyrics_translation(mixed))
    assert attached["translated"] is True
    assert attached["detected_lang"] == "en"
    assert "tr" not in attached["lines"][0] and "tr" not in attached["lines"][2]
    assert attached["lines"][1]["tr"] == "[en] It's over tonight"
    assert attached["lines"][3]["tr"] == "[en] We're still dancing in the dark"
    assert len(calls) == 1
    sent = calls[0][1]
    assert sent["sl"] == "en"                       # 명시적 원문 언어 (sl=auto 아님)
    assert "사랑의 종말론" not in sent["q"]          # 한국어 줄은 번역 요청에 아예 안 보낸다 (에코 0)
    assert sent["q"] == "It's over tonight\nWe're still dancing in the dark"

    # 3) 세 언어 혼합 — ja · en · zh-CN 세 묶음으로 각각 명시적 sl 로 요청
    web_dashboard.clear_lyrics_translation_cache()
    calls.clear()
    outcome = _asyncio.run(web_dashboard.translate_lyrics_lines(
        ["君のことが好きだよ", "사랑해", "東京", "I love you tonight"]
    ))
    assert outcome["translated"] is True
    assert outcome["lines"] == ["[ja] 君のことが好きだよ", "", "[zh-CN] 東京", "[en] I love you tonight"]
    sls = [c[1]["sl"] for c in calls]
    assert set(sls) == {"ja", "en", "zh-CN"} and "auto" not in sls
    assert all(c[1]["client"] == "gtx" for c in calls)

    # 4) 에코 금지 — 제공자가 원문을 그대로 돌려주면 tr 을 비운다 (백엔드)
    web_dashboard.clear_lyrics_translation_cache()

    async def echo_translate_get(url, params=None, timeout_seconds=5.0):
        lines = str(params.get("q") or "").split("\n")
        return [[["\n".join(lines), params.get("q"), None, None, 10]], None, params.get("sl")]

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", echo_translate_get)
    echo_payload = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [{"time": 1.0, "text": "It's over tonight"}, {"time": 2.0, "text": "사랑의 종말론"}],
        "plain": "It's over tonight\n사랑의 종말론",
    }
    echo_result = _asyncio.run(web_dashboard.attach_lyrics_translation(echo_payload))
    assert "tr" not in echo_result["lines"][0]     # 원문과 똑같은 번역문은 버린다
    assert echo_result["translated"] is False

    # 5) 한국어 가사만 있으면 여전히 외부 요청 0
    web_dashboard.clear_lyrics_translation_cache()
    korean = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [{"time": 1.0, "text": "사랑의 종말론"}, {"time": 2.0, "text": "우리는 끝을 알면서도"}],
        "plain": "사랑의 종말론\n우리는 끝을 알면서도",
    }
    calls.clear()
    skipped = _asyncio.run(web_dashboard.attach_lyrics_translation(korean))
    assert skipped["translated"] is False and skipped["translation_skipped"] == "korean"
    assert calls == []
    web_dashboard.clear_lyrics_translation_cache()
    web_dashboard.clear_lyrics_cache()


def test_lyrics_16_2_multi_provider_priority_deepl_endpoints_and_cache_separation(monkeypatch):
    import asyncio as _asyncio

    _clear_lyrics_translate_env(monkeypatch)
    web_dashboard.clear_lyrics_translation_cache()
    web_dashboard.clear_lyrics_cache()

    state = {"gemini": "ok", "openai": "ok", "deepl": "ok"}
    post_calls = []
    get_calls = []

    async def fake_get(url, params=None, timeout_seconds=5.0):
        get_calls.append((url, dict(params or {})))
        lines = str(params.get("q") or "").split("\n")
        translated = "\n".join("무료번역: " + l for l in lines)
        return [[[translated, params.get("q"), None, None, 10]], None, params.get("sl")]

    async def fake_post(url, payload, headers=None, timeout_seconds=5.0):
        post_calls.append((url, payload, dict(headers or {})))
        if "generativelanguage.googleapis.com" in url:
            if state["gemini"] == "ok":
                text = json.dumps(["제미나이 시적 1", "제미나이 시적 2"], ensure_ascii=False)
                return {"candidates": [{"content": {"parts": [{"text": text}]}}]}
            if state["gemini"] == "numbered":
                return {"candidates": [{"content": {"parts": [{"text": "1. 제미나이 번호 1\n2. 제미나이 번호 2"}]}}]}
            if state["gemini"] == "mismatch":
                return {"candidates": [{"content": {"parts": [{"text": '["줄 하나뿐"]'}]}}]}
            return None
        if "api.openai.com" in url:
            if state["openai"] == "ok":
                return {"choices": [{"message": {"content": "1. 오픈 시적 1\n2. 오픈 시적 2"}}]}
            if state["openai"] == "mismatch":
                return {"choices": [{"message": {"content": '["짧은 배열"]'}}]}
            return None
        if "deepl.com" in url:
            if state["deepl"] == "ok":
                return {"translations": [{"text": "딥엘 시적 1"}, {"text": "딥엘 시적 2"}]}
            return None
        return None

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_get)
    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_post_json", fake_post)

    def make_payload(tag="It's over tonight"):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib",
            "lines": [{"time": 1.0, "text": tag}, {"time": 2.0, "text": "We're still dancing in the dark"}],
            "plain": "",
        }

    texts_a = ["It's over tonight", "We're still dancing in the dark"]

    # 1) 키 없음 → 무료 Google Translate (sl=en 명시) → 제공자 태그 free · 캐시 키에 free 포함
    assert web_dashboard.lyrics_translate_provider_tag() == "free"
    key_free = web_dashboard.lyrics_translation_cache_key(texts_a, "ko")
    assert key_free.endswith("|free|ko")
    free_out = _asyncio.run(web_dashboard.attach_lyrics_translation(make_payload()))
    assert free_out["translated"] is True and free_out["translation_provider"] == "google"
    assert free_out["lines"][0]["tr"] == "무료번역: It's over tonight"
    assert get_calls and get_calls[-1][1].get("sl") == "en"
    assert post_calls == []

    # 2) GEMINI_API_KEY 추가 → 캐시 키가 달라져 옛 무료 캐시를 쓰지 않고 바로 제미나이로 업그레이드
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")
    assert web_dashboard.lyrics_translate_provider_tag() == "gemini:gemini-3.8-flash"
    key_gem = web_dashboard.lyrics_translation_cache_key(texts_a, "ko")
    assert key_gem != key_free and "|gemini:gemini-3.8-flash|ko" in key_gem
    get_before = len(get_calls)
    gem_out = _asyncio.run(web_dashboard.attach_lyrics_translation(make_payload()))
    assert gem_out["translated"] is True and gem_out["translation_provider"] == "gemini"
    assert gem_out["lines"][0]["tr"] == "제미나이 시적 1"
    assert gem_out["lines"][1]["tr"] == "제미나이 시적 2"
    assert len(get_calls) == get_before            # 무료 폴백은 부르지 않는다
    assert len(post_calls) == 1
    g_url, g_payload, g_headers = post_calls[0]
    assert g_url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"
    assert g_headers.get("x-goog-api-key") == "gem-test-key"
    prompt = g_payload["contents"][0]["parts"][0]["text"]
    assert "1. It's over tonight" in prompt and "2. We're still dancing in the dark" in prompt
    system_text = g_payload["systemInstruction"]["parts"][0]["text"]
    assert "Korean" in system_text and "JSON array" in system_text
    assert "banmal" in system_text and "jondaetmal" in system_text   # 말투 통일 지시
    # 같은 곡 두 번째 → 제공자별 캐시에서 0ms 로 붙는다 (POST 0)
    again = _asyncio.run(web_dashboard.attach_lyrics_translation(make_payload()))
    assert again["lines"][0]["tr"] == "제미나이 시적 1" and len(post_calls) == 1

    # 3) 제미나이 응답 줄 수 불일치 → OpenAI 로 깔끔하게 폴백 (우선순위 GEMINI → OPENAI)
    web_dashboard.clear_lyrics_translation_cache()
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-key")
    state["gemini"] = "mismatch"
    post_calls.clear()
    openai_out = _asyncio.run(web_dashboard.attach_lyrics_translation(make_payload("Fix the light")))
    assert openai_out["translated"] is True and openai_out["translation_provider"] == "openai"
    assert openai_out["lines"][0]["tr"] == "오픈 시적 1"     # 번호 매긴 줄 파싱
    assert openai_out["lines"][1]["tr"] == "오픈 시적 2"
    urls = [c[0] for c in post_calls]
    assert urls[0].startswith("https://generativelanguage.googleapis.com") and urls[1] == "https://api.openai.com/v1/chat/completions"
    assert post_calls[1][2].get("Authorization") == "Bearer sk-test-key"
    assert post_calls[1][1].get("model") == "gpt-4o-mini"

    # 4) Gemini·OpenAI 모두 실패 → DeepL 무료 키(:fx)는 api-free.deepl.com
    web_dashboard.clear_lyrics_translation_cache()
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-test:fx")
    state["gemini"] = "fail"
    state["openai"] = "fail"
    post_calls.clear()
    deepl_free_out = _asyncio.run(web_dashboard.attach_lyrics_translation(make_payload("Midnight rain")))
    assert deepl_free_out["translated"] is True and deepl_free_out["translation_provider"] == "deepl"
    assert deepl_free_out["lines"][0]["tr"] == "딥엘 시적 1"
    deepl_calls = [c for c in post_calls if "deepl.com" in c[0]]
    assert len(deepl_calls) == 1
    d_url, d_payload, d_headers = deepl_calls[0]
    assert d_url == "https://api-free.deepl.com/v2/translate"
    assert d_headers.get("Authorization") == "DeepL-Auth-Key deepl-test:fx"
    assert d_payload["text"] == ["Midnight rain", "We're still dancing in the dark"]
    assert d_payload["source_lang"] == "EN" and d_payload["target_lang"] == "KO"
    # (키를 모두 넣은 상태의 우선순위 태그는 gemini) — 딥엘만 남기면 deepl-free 태그
    assert web_dashboard.lyrics_translate_provider_tag() == "gemini:gemini-3.8-flash"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert web_dashboard.lyrics_translate_provider_tag() == "deepl-free"
    assert web_dashboard.lyrics_translate_deepl_endpoint("abc:fx") == web_dashboard.LYRICS_TRANSLATE_DEEPL_FREE_URL
    assert web_dashboard.lyrics_translate_deepl_endpoint("abc") == web_dashboard.LYRICS_TRANSLATE_DEEPL_PRO_URL

    # 5) ':fx' 가 아닌 키는 프로 끝점 · 캐시 태그도 deepl-pro 로 분리
    web_dashboard.clear_lyrics_translation_cache()
    monkeypatch.setenv("DEEPL_API_KEY", "deepl-pro-key")
    assert web_dashboard.lyrics_translate_provider_tag() == "deepl-pro"
    post_calls.clear()
    deepl_pro_out = _asyncio.run(web_dashboard.attach_lyrics_translation(make_payload("Silver lining")))
    assert deepl_pro_out["translation_provider"] == "deepl"
    pro_calls = [c for c in post_calls if "deepl.com" in c[0]]
    assert pro_calls and pro_calls[0][0] == "https://api.deepl.com/v2/translate"

    # 6) LLM 응답 파서 — JSON 배열 · 코드 펜스 · 객체 · 번호 목록 · 줄 목록 (불일치는 None)
    parse = web_dashboard._parse_llm_translation_text
    assert parse('["가", "나"]', 2) == ["가", "나"]
    assert parse('```json\n["가", "나"]\n```', 2) == ["가", "나"]
    assert parse('{"translations": ["가", "나"]}', 2) == ["가", "나"]
    assert parse("1. 가\n2) 나", 2) == ["가", "나"]
    assert parse("가\n나", 2) == ["가", "나"]
    assert parse('["가"]', 2) is None
    assert parse("1. 가\n2. 나\n3. 다", 2) is None
    assert parse("", 2) is None
    assert web_dashboard._parse_llm_translation_text("1. 가\n2. 나", 2) == ["가", "나"]

    # 7) Gemini 번호 목록 응답도 파싱한다
    web_dashboard.clear_lyrics_translation_cache()
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("DEEPL_API_KEY", raising=False)
    state["gemini"] = "numbered"
    numbered_out = _asyncio.run(web_dashboard.attach_lyrics_translation(make_payload("Golden hour")))
    assert numbered_out["translation_provider"] == "gemini"
    assert numbered_out["lines"][0]["tr"] == "제미나이 번호 1"

    web_dashboard.clear_lyrics_translation_cache()
    web_dashboard.clear_lyrics_cache()


def test_lyrics_16_2_alternate_candidates_alt_cycling_and_api(tmp_path, monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()

    async def fake_lrclib(title, artist, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 257.0,
            "lines": [{"time": 1.0, "text": "LRCLIB 가사"}], "plain": "LRCLIB 가사",
        }

    async def fake_netease(title, artist, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "netease", "duration": 258.5,
            "lines": [{"time": 1.0, "text": "NETEASE 가사"}], "plain": "NETEASE 가사",
        }

    async def fake_qq(title, artist, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "qq", "duration": 300.0,
            "lines": [{"time": 1.0, "text": "QQ 가사"}], "plain": "QQ 가사",
        }

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_qq)

    # 1) 모든 소스의 후보를 길이 근접 순위로 정렬 — 259초 기준 LRCLIB(257) · NetEase(258.5) 둘 다 ±2.5초 최우선, QQ(300)는 마지막
    all_ranked = _asyncio.run(web_dashboard._lookup_all_lyrics_candidates([("神のまにまに", "텐코 시부키")], 259))
    assert [c["source"] for c in all_ranked] == ["lrclib", "netease", "qq"]

    # 2) alt=0, 1, 2 … 순환 + candidate_index · candidate_count · candidate_next_index
    first = _asyncio.run(web_dashboard.fetch_lyrics("神のまにまに", "텐코 시부키", 259, alt=0))
    assert first["source"] == "lrclib" and first["candidate_index"] == 0
    assert first["candidate_count"] == 3 and first["candidate_next_index"] == 1
    second = _asyncio.run(web_dashboard.fetch_lyrics("神のまにまに", "텐코 시부키", 259, alt=1))
    assert second["source"] == "netease" and second["candidate_index"] == 1
    assert second["candidate_next_index"] == 2
    third = _asyncio.run(web_dashboard.fetch_lyrics("神のまにまに", "텐코 시부키", 259, alt=2))
    assert third["source"] == "qq" and third["candidate_index"] == 2 and third["candidate_next_index"] == 0
    wrapped = _asyncio.run(web_dashboard.fetch_lyrics("神のまにまに", "텐코 시부키", 259, alt=5))
    assert wrapped["source"] == "qq" and wrapped["candidate_index"] == 2   # 5 % 3 = 2

    # 3) alt 없는 기본 요청은 예전 그대로 — 최적 후보 하나 (candidate_* 키 없음)
    default = _asyncio.run(web_dashboard.fetch_lyrics("神のまにまに", "텐코 시부키", 259))
    assert default["source"] == "lrclib" and "candidate_count" not in default

    # 4) HTTP API — GET /api/lyrics?alt=1 이 두 번째 후보를 돌려준다
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.get("/api/lyrics", params={
            "title": "神のまにまに", "artist": "텐코 시부키", "duration": "259", "alt": "1",
        })
        assert resp.status == 200
        body = await resp.json()
        assert body["found"] is True and body["source"] == "netease"
        assert body["candidate_index"] == 1 and body["candidate_count"] == 3
        assert body["lines"][0]["text"] == "NETEASE 가사"
        resp0 = await client.get("/api/lyrics", params={"title": "神のまにまに", "artist": "텐코 시부키", "duration": "259"})
        body0 = await resp0.json()
        assert body0["source"] == "lrclib" and "candidate_count" not in body0

    run_with_client(server, scenario)
    web_dashboard.clear_lyrics_cache()
    assert web_dashboard._parse_lyrics_alt(None) is None
    assert web_dashboard._parse_lyrics_alt("") is None
    assert web_dashboard._parse_lyrics_alt("2") == 2
    assert web_dashboard._parse_lyrics_alt("-3") == 0
    assert web_dashboard._parse_lyrics_alt("abc") == 0


def test_dashboard_16_2_lyrics_echo_scroll_grace_tick_and_alt_popover_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    mixed = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "translated": True, "target_lang": "ko", "detected_lang": "en",
        "lines": [
            {"time": 1.0, "text": "사랑의 종말론", "tr": ""},
            {"time": 5.5, "text": "It's over tonight", "tr": "오늘 밤 끝이야"},
            {"time": 12.0, "text": "We are the end", "tr": "We are the end"},
        ],
        "plain": "사랑의 종말론\nIt's over tonight\nWe are the end",
    }
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": mixed,
    }

    # 1) 정적 검사 — 스크롤 유예 · 틱 스킵 · 후보 버튼 마크업
    assert "var LYRICS_USER_SCROLL_GRACE_MS = 2600;" in page
    assert "userScrollUntil: 0," in page and "lastLyricIdx: -1," in page
    assert "if (nextIdx === lyrics.lastLyricIdx) {" in page
    assert '["touchstart", "touchmove", "wheel", "pointerdown"].forEach' in page
    assert 'id="lyrics-alt-status"' in page and 'id="lyrics-alt-next-btn"' in page
    assert "async function switchLyricsCandidate() {" in page
    assert "function lyricsTranslationDiffers(original, translated) {" in page
    assert "function sanitizePlainTranslation(plain, plainTr) {" in page
    music_panel = page.split('id="panel-music"', 1)[1].split("</section>", 1)[0]
    pop = music_panel.split('id="lyrics-bg-pop"', 1)[1]
    assert "다른 가사" in pop and "lyrics-alt-next-btn" in pop and "🔄 다음" in pop

    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock)
    assert errors == [], f"boot threw: {errors}"

    # 2) 에코 · 빈 번역 줄은 .lyric-tr 을 아예 만들지 않는다 (한국어 줄 · 원문 그대로인 줄)
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 1
    assert ctx.eval("__el('lyrics-list').children[1].children.length") == 2
    assert ctx.eval("__el('lyrics-list').children[1].children[1].className") == "lyric-tr"
    assert ctx.eval("__el('lyrics-list').children[1].children[1].textContent") == "오늘 밤 끝이야"
    assert ctx.eval("__el('lyrics-list').children[2].children.length") == 1

    # 3) 손가락 스크롤 유예 — 만진 직후 2.6초(그리고 마지막 스크롤 4초) 안에는 자동 가운데 스크롤(smooth)을 걸지 않는다
    ctx.eval(
        "window.__lsScrolls = [];"
        "__el('lyrics-list').clientHeight = 400; __el('lyrics-list').scrollHeight = 3000;"
        "__el('lyrics-list').scrollTo = function (opts) { window.__lsScrolls.push(opts); };"
        "globalThis.__realDateNow = Date.now; Date.now = function () { return 1000000; };"
        "globalThis.__lyricsTickTimer = null;"
        "for (var __ti = 0; __ti < window.__timers.list.length; __ti++) {"
        "  var __t = window.__timers.list[__ti];"
        "  if (__t.interval && __t.ms === 250) { globalThis.__lyricsTickTimer = __t; break; }"
        "}"
        "window.__origPerfNow = performance.now; performance.now = function () { return 4600; };"
        "__el('lyrics-list').dispatchEvent({ type: 'touchstart' });"
        "globalThis.__lyricsTickTimer.fn();"
    )
    # 활성 줄 강조는 즉시 바뀌지만 자동 스크롤은 유예 기간이라 0번
    assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is True
    assert ctx.eval("(window.__lsScrolls || []).length") == 0
    ctx.eval("Date.now = function () { return 1004500; }; performance.now = function () { return 12000; }; globalThis.__lyricsTickTimer.fn();")
    assert ctx.eval("__el('lyrics-list').children[2].classList.contains('is-active')") is True
    assert ctx.eval("(window.__lsScrolls || []).length") == 1
    assert ctx.eval("window.__lsScrolls[0].behavior") == "smooth"

    # 4) 활성 줄이 그대로면 틱이 돌아도 DOM 쓰기 0
    ctx.eval(
        "window.__addCalls = 0; var __lc = __el('lyrics-list').children[2].classList;"
        "var __origAdd2 = __lc.add; __lc.add = function () { window.__addCalls += 1; return __origAdd2.apply(this, arguments); };"
        "globalThis.__lyricsTickTimer.fn(); globalThis.__lyricsTickTimer.fn(); globalThis.__lyricsTickTimer.fn();"
    )
    assert ctx.eval("window.__addCalls") == 0

    # 5) 전체화면 [배경] 팝오버의 다른 가사 후보 — 후보 표시 · 다음 버튼 · alt=N 순환
    ctx.eval("__el('lyrics-fullscreen-btn').click(); __el('lyrics-fs-bg-btn').click();")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is False
    assert ctx.eval("__text('lyrics-alt-status')") == "후보 · NetEase"

    alt1 = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "candidate_index": 1, "candidate_count": 3, "candidate_next_index": 2,
        "translated": True, "target_lang": "ko", "detected_lang": "en",
        "lines": [
            {"time": 1.0, "text": "LRCLIB 첫 줄", "tr": ""},
            {"time": 5.0, "text": "It's over tonight", "tr": "오늘 밤 끝이야"},
        ],
        "plain": "LRCLIB 첫 줄\nIt's over tonight",
    }
    ctx.eval("__setMock('/api/lyrics', " + json.dumps(alt1, ensure_ascii=False) + ");")
    ctx.eval("__el('lyrics-alt-next-btn').click()")
    _lyrics_run_pending(ctx)
    fetches = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
    lyrics_urls = [u for u in fetches if u.startswith("/api/lyrics?")]
    assert any("alt=1" in u for u in lyrics_urls), lyrics_urls
    assert ctx.eval("__text('lyrics-alt-status')") == "후보 2/3 · LRCLIB"
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "LRCLIB 첫 줄"
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is False   # 팝오버 안쪽 클릭은 닫히지 않는다

    alt2 = dict(alt1, source="qq", candidate_index=2, candidate_next_index=0,
                lines=[{"time": 1.0, "text": "QQ 후보 줄", "tr": ""}], plain="QQ 후보 줄")
    ctx.eval("__setMock('/api/lyrics', " + json.dumps(alt2, ensure_ascii=False) + ");")
    ctx.eval("__el('lyrics-alt-next-btn').click()")
    _lyrics_run_pending(ctx)
    fetches = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
    lyrics_urls = [u for u in fetches if u.startswith("/api/lyrics?")]
    assert any("alt=2" in u for u in lyrics_urls), lyrics_urls
    assert ctx.eval("__text('lyrics-alt-status')") == "후보 3/3 · QQ Music"
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "QQ 후보 줄"

    # 3/3 에서 다음 → (2+1)%3 = 0 → alt 파라미터 없이 기본(1번) 후보로 되돌아온다
    alt0 = dict(alt1, source="netease", candidate_index=0, candidate_next_index=1,
                lines=[{"time": 1.0, "text": "사랑의 종말론", "tr": ""}], plain="사랑의 종말론")
    ctx.eval("__setMock('/api/lyrics', " + json.dumps(alt0, ensure_ascii=False) + ");")
    ctx.eval("__el('lyrics-alt-next-btn').click()")
    _lyrics_run_pending(ctx)
    fetches = json.loads(ctx.eval("JSON.stringify(window.__fetchLog || [])"))
    last_lyrics_url = [u for u in fetches if u.startswith("/api/lyrics?")][-1]
    assert "alt=" not in last_lyrics_url, last_lyrics_url
    assert ctx.eval("__text('lyrics-alt-status')") == "후보 1/3 · NetEase"

    # 6) 일반 가사(plain) 번역도 에코 줄을 지운다 — 두 번째 부팅으로 확인
    plain_mock = {
        "ok": True, "found": True, "synced": False, "source": "lrclib",
        "translated": True, "target_lang": "ko", "detected_lang": "en",
        "lines": [],
        "plain": "It's over tonight\n사랑의 종말론",
        "plain_tr": "오늘 밤 끝이야\n사랑의 종말론",
    }
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(page, mock_responses={
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": plain_mock,
    })
    assert errors2 == [], f"boot threw: {errors2}"
    assert ctx2.eval("__el('lyrics-plain').children.length") == 1
    assert ctx2.eval("__el('lyrics-plain').children[0].className") == "lyric-tr lyric-plain-tr"
    tr_text = ctx2.eval("__el('lyrics-plain').children[0].textContent")
    assert "오늘 밤 끝이야" in tr_text and "사랑의 종말론" not in tr_text


def test_dashboard_16_2_fold_topbar_stacking_and_performance_diet_css():
    fold_head = "@media (min-width: 641px) and (max-width: 1024px) {"
    fold_end = "/* ── Bot UI 15.1: 데스크톱·폴드(>640px)"

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")
        fold_css = page.split(fold_head, 1)[1].split(fold_end, 1)[0]

        # 1) 폴드 .topbar — flex 자식의 z-index: 25 겹침 문맥을 z-index: auto 로 없앤다 (21862.jpg 픽스)
        base_topbar = _css_rule(page, ".topbar")
        assert "z-index: 25;" in base_topbar          # 기본 규칙에는 z-index 가 있다
        assert "position: sticky;" in base_topbar
        fold_topbar = _indented_css_rule(fold_css, ".topbar")
        assert "position: static;" in fold_topbar
        assert "z-index: auto;" in fold_topbar         # 겹침 문맥 제거 — search-shell 이 .app 문맥에서 45 로 산다
        for trap in ("transform", "filter:", "backdrop-filter", "contain:", "isolation", "perspective", "will-change", "opacity"):
            assert trap not in fold_topbar, trap
        main_col = _indented_css_rule(fold_css, "html[data-fold-rail] .main-col")
        for trap in ("z-index", "transform", "filter:", "backdrop-filter", "contain:", "isolation", "perspective", "will-change", "opacity"):
            assert trap not in main_col, trap

        # 2) 검색 위젯은 드로어(40) · 딤(30)보다 위 45 · 항상 보이고 탭 가능
        shell = _indented_css_rule(fold_css, ".topbar .search-shell")
        shell_z = int(re.search(r"z-index:\s*(\d+)", shell).group(1))
        sidebar_z = int(re.search(r"z-index:\s*(\d+)", _indented_css_rule(fold_css, "html[data-fold-rail] .sidebar")).group(1))
        open_sidebar_z = int(re.search(r"z-index:\s*(\d+)", _indented_css_rule(fold_css, 'html[data-fold-rail="open"] .sidebar')).group(1))
        backdrop_z = int(re.search(r"z-index:\s*(\d+)", _indented_css_rule(fold_css, ".fold-rail-backdrop")).group(1))
        assert shell_z == 45 and sidebar_z == open_sidebar_z == 40 and backdrop_z == 30
        assert shell_z > sidebar_z > backdrop_z
        assert "opacity: 1;" in shell and "pointer-events: auto;" in shell
        assert "opacity: 0" not in shell and "pointer-events: none" not in shell
        # 펼친 드로어의 검색 알약도 같은 search-shell (display: flex · 드로어보다 위 45) 이다
        search_form = _indented_css_rule(fold_css, ".topbar .search-shell .search-form")
        assert "display: flex;" in search_form
        assert 'html[data-fold-rail="collapsed"] .topbar .search-shell .search-form { display: none; }' in fold_css
        # .search-shell 은 header.topbar 안, .main-col 은 .sidebar 와 형제(.app) — 겹침 문맥을 공유한다
        assert page.index('class="sidebar"') < page.index('class="main-col"') < page.index('<header class="topbar">')
        topbar_html = page.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]
        assert 'id="search-shell"' in topbar_html and 'id="fold-rail-search"' in topbar_html

        # 3) 리소스 다이어트 — transition: all 0건 · 가사 줄 전환 축소 · 스크롤 목록 contain 격리
        assert "transition: all" not in page
        lyrics_line = page.split("\n.lyrics-line {", 1)[1].split("}", 1)[0]
        assert "contain: layout style;" in lyrics_line
        assert "background-color 0.18s" not in lyrics_line and "font-size 0.18s" not in lyrics_line
        assert "transition: color 0.18s ease, opacity 0.18s ease, transform 0.18s ease;" in lyrics_line
        lyrics_list = page.split("\n.lyrics-list {", 1)[1].split("}", 1)[0]
        assert "contain: layout paint;" in lyrics_list
        assert "touch-action: pan-y;" in lyrics_list
        assert "-webkit-overflow-scrolling: touch;" in lyrics_list
        lyrics_plain = page.split("\n.lyrics-plain {", 1)[1].split("}", 1)[0]
        assert "contain: layout paint;" in lyrics_plain and "touch-action: pan-y;" in lyrics_plain
        track_list = _css_rule(page, ".track-list")
        assert "contain: layout paint;" in track_list and "touch-action: pan-y;" in track_list
        assert "contain: layout style;" in _css_rule(page, ".track-row")
        assert "contain: layout style;" in _css_rule(page, ".news-row")
        # 반복 행(.news-row · .track-row · .lyrics-line)에는 무거운 box-shadow / backdrop-filter 없음
        for sel in (".news-row", ".track-row", ".lyrics-line"):
            rule = _css_rule(page, sel)
            assert "box-shadow" not in rule and "backdrop-filter" not in rule, sel
        # Fold 유리 카드 블러는 유지하되 전체화면 가사 패널에서만 none (중첩 블러 · 전체화면 블러 제거)
        fold_card = _indented_css_rule(fold_css, ".content .card")
        assert "backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);" in fold_card
        fs_rule = page.split("#lyrics-panel.lyrics-card.is-fullscreen {", 1)[1].split("}", 1)[0]
        assert "background: transparent; background-color: transparent; background-image: none;" in fs_rule
        assert "-webkit-backdrop-filter: none; backdrop-filter: none;" in fs_rule

        # 4) 전체화면 가사 앰비언트 레이어 — 패널이 가리지 않고 앰비언트 배경(z 70) 위에 뜬다
        ambient_lyrics = page.split("\n.ambient-lyrics-layer {", 1)[1].split("}", 1)[0]
        assert "position: fixed; inset: 0; z-index: 1;" in ambient_lyrics
        assert "opacity: 0; visibility: hidden;" in ambient_lyrics
        assert 'html[data-lyrics-fs="1"] .ambient-lyrics-layer.is-ready { opacity: 1; visibility: visible; }' in page
        assert 'html[data-lyrics-fs="1"] .ambient-bg { z-index: 70; }' in page
        assert 'html[data-lyrics-fs="1"] .app { z-index: auto; }' in page
        scrim = _css_rule(page, ".ambient-scrim")
        assert "z-index: 2;" in scrim
        assert 'html[data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(6, 8, 14, var(--lyrics-bg-dim, 0.55)); }' in page
        assert 'html[data-theme="light"][data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(242, 246, 252, var(--lyrics-bg-dim, 0.55)); }' in page
        # Bot UI 16.8: 0% 는 캔버스를 건너뛰고 HD 원본 직행, blur>0 은 대시보드와 같은 2패스 블러·saturate(1.42) · 비트맵 실패 시 원본 썸네일 폴백(raw=true)
        assert 'if (blurPx > 0) { ctx.filter = "blur(" + blurPx.toFixed(2) + "px)" + sat; }' in page
        assert 'else { ctx.filter = "saturate(" + AMBIENT_SATURATE + ")"; }' in page
        assert "function drawAmbientBlurred(canvas, ctx, img, cw, ch, blurPx) {" in page
        assert page.count("if (!objectUrl) {\n        lyricsFsBg.raw = true;") == 2
        # 팝오버에 다른 가사 후보 줄 CSS
        assert ".lyrics-alt-next {" in page and ".lyrics-alt-status {" in page


def test_dashboard_16_2_fullscreen_lyrics_bg_layer_dim_blur_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    payload = _lyrics_playing_status_payload(position=1.2)
    payload["player"]["current"]["thumbnail"] = "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    # 폴드 펼침 화면(900px) — .content .card 의 backdrop-filter 가 전체화면 패널에 남던 상황
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], f"fold boot threw: {errors}"
    assert ctx.eval("document.documentElement.getAttribute('data-fold-rail')") == "collapsed"

    ctx.eval(
        "window.__objURLs = { created: [], revoked: [] };"
        "URL.createObjectURL = function (blob) { var u = 'blob:fs-bg-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };"
        "URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };"
        "var SyncImage = function () { var self = this; self.onload = null; self.onerror = null;"
        "  self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';"
        "  Object.defineProperty(self, 'src', { get: function () { return self._src; },"
        "    set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } } }); };"
        "globalThis.Image = SyncImage; window.Image = SyncImage;"
    )

    # 1) 전체화면 열기 → 전용 프리블러 레이어에 현재 곡 블롭이 실제로 깔리고 is-ready
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") is None
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("blob:fs-bg-1") >= 0

    # 2) 팝오버 · 진하기 슬라이더 0 → 100% — Bot UI 16.6 반전 매핑: 0% = 깊은 베일(1.00) · 100% = 원본 그대로(0.00)
    ctx.eval("__el('lyrics-fs-bg-btn').click()")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is False
    ctx.eval("var __dim = __el('lyrics-fs-dim-slider'); __dim.value = '0'; __dim.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "1.00"
    assert ctx.eval("__text('lyrics-fs-dim-value')") == "0%"
    ctx.eval("var __dim = __el('lyrics-fs-dim-slider'); __dim.value = '100'; __dim.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.00"
    assert ctx.eval("__text('lyrics-fs-dim-value')") == "100%"
    # 진하기를 움직여도 배경 이미지 레이어는 그대로 살아 있다
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True

    # 3) 블러 슬라이더 0% → 대시보드처럼 HD 원본을 그대로 깐다 (캔버스 생략 · 이전 블롭 회수) · 100% → 새 프리블러 비트맵으로 다시 굽는다 (input 즉시 60ms 디바운스)
    ctx.eval("var __blur = __el('lyrics-fs-blur-slider'); __blur.value = '0'; __blur.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "0px"
    assert ctx.eval("__text('lyrics-fs-blur-value')") == "0%"
    _run_short_timers(ctx, 100)
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("https://i.ytimg.com/vi/abc/maxresdefault.jpg") >= 0
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    ctx.eval("var __blur = __el('lyrics-fs-blur-slider'); __blur.value = '100'; __blur.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-blur')") == "100px"
    _run_short_timers(ctx, 100)
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("blob:fs-bg-2") >= 0
    revoked = json.loads(ctx.eval("JSON.stringify(window.__objURLs.revoked)"))
    assert "blob:fs-bg-1" in revoked

    # 4) 설정 모달의 같은 슬라이더와 실시간 양방향 동기화 유지
    assert ctx.eval("__el('lyrics-fs-blur-slider').value") == "100"
    assert ctx.eval("__el('lyrics-fs-dim-slider').value") == "100"
    assert "refreshLyricsFsBackdrop" in page

    # 5) 유휴 절전에서 깨어나면 다시 확인해 배경 레이어를 복구한다 (data-idle 제거 + sync 호출)
    ctx.eval("document.documentElement.setAttribute('data-idle', '1');")
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") == "1"
    ctx.eval("window.dispatchEvent({ type: 'touchstart' });")
    _lyrics_run_pending(ctx)
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") is None
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 원곡 일본어 가사 우선 · 팬커버 크레딧 제거 · 제목 겹침 강제 · 전체화면 가사 배경/헤더/스크롤바/정렬 · 모바일 여백 · 절전 무그리기
# ---------------------------------------------------------------------------
def test_lyrics_16_3_japanese_original_title_priority_credit_filter_and_cover_downrank(monkeypatch):
    import asyncio

    # 1) 중첩 괄호 커버 제목 — 괄호 속 원곡 일본어 제목·아티스트를 현지화 제목(출항)·커버 가수(아카네 리제)보다 먼저 검색
    title = "출항 (抜錨(발묘) / 나나호시 관현악단 ナナホシ管弦楽団) | 아카네 리제(Akane Lize) 【COVER】"
    artist = "아카네 리제 AKANE LIZE"
    cleaned = web_dashboard.clean_youtube_title(title)
    assert "抜錨(발묘) / 나나호시 관현악단 ナナホシ管弦楽団" in cleaned
    assert "COVER" not in cleaned
    assert web_dashboard._lyrics_original_title_form("抜錨(발묘)") == "抜錨"
    assert web_dashboard._lyrics_original_artist_form("나나호시 관현악단 ナナホシ管弦楽団") == "ナナホシ管弦楽団"
    candidates = web_dashboard.build_lyrics_query_candidates(title, artist)
    assert candidates[0] == ("抜錨", "ナナホシ管弦楽団")
    assert ("출항", "") in candidates
    idx_orig = candidates.index(("抜錨", "ナナホシ管弦楽団"))
    idx_kr = candidates.index(("출항", ""))
    assert idx_orig < idx_kr
    # 커버 가수(아카네 리제 · Akane Lize) 후보보다도 앞선다
    singer_indexes = [
        i for i, (t, a) in enumerate(candidates)
        if "아카네" in t or "아카네" in a or "akane" in (t + " " + a).lower()
    ]
    assert singer_indexes and all(idx_orig < i for i in singer_indexes)

    # 2) 팬 업로드 LRC 메타 크레딧(翻唱 · 图源 · 作词 · 作曲 · 编曲 · 混音 · 母带 · 制作 · 词曲 · 原唱 · LRC · 字幕 · 翻译) 제거
    lrc = (
        "[00:00.00] 翻唱：阿七\n"
        "[00:00.10] 图源：LIN QINYI\n"
        "[00:00.20] 作词 : ナナホシ管弦楽団\n"
        "[00:00.30] 作曲 : ナナホシ管弦楽団\n"
        "[00:00.40] 编曲：someone\n"
        "[00:00.50] 混音：someone\n"
        "[00:00.60] 母带：someone\n"
        "[00:00.70] 制作：someone\n"
        "[00:00.80] 词曲：someone\n"
        "[00:00.90] 原唱：ナナホシ管弦楽団\n"
        "[00:01.00] LRC：someone\n"
        "[00:01.10] 字幕：someone\n"
        "[00:01.20] 翻译：someone\n"
        "[00:15.03] 忘れられぬものだけが　美しくはないのでしょう\n"
        "[00:18.37] 船よ　船よ　荒波の中で\n"
    )
    payload = web_dashboard._build_external_lyrics_payload(lrc, "netease", 208.0)
    assert [line["text"] for line in payload["lines"]] == [
        "忘れられぬものだけが　美しくはないのでしょう",
        "船よ　船よ　荒波の中で",
    ]
    assert "翻唱" not in payload["plain"] and "图源" not in payload["plain"]
    assert payload["fan_cover"] is True   # 翻唱 크레딧이 있던 업로드 — 순위에서 뒤로 밀린다

    # LRCLIB 레코드도 같은 크레딧을 걷어내고 翻唱 표시를 남긴다
    lrclib_payload = web_dashboard._build_lyrics_payload({
        "trackName": "출항", "artistName": "아카네 리제", "duration": 207.0,
        "syncedLyrics": "[00:00.50] 翻唱：阿七\n[00:00.60] 图源：LIN QINYI\n[00:15.03] 여기부터 진짜 가사",
        "plainLyrics": "翻唱：阿七\n图源：LIN QINYI\n여기부터 진짜 가사",
    })
    assert [line["text"] for line in lrclib_payload["lines"]] == ["여기부터 진짜 가사"]
    assert "翻唱" not in lrclib_payload["plain"] and "图源" not in lrclib_payload["plain"]
    assert lrclib_payload["fan_cover"] is True

    # 3) 翻唱 팬 커버보다 원곡·공식 가사를 우선 — 같은 길이(±2.5초)여도 커버는 바로 반환하지 않는다
    async def fake_lrclib_cover(t, a, d):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 207.0, "fan_cover": True,
            "lines": [{"time": 1.0, "text": "커버 가사"}], "plain": "커버 가사",
        }

    async def fake_netease_original(t, a, d):
        return {
            "ok": True, "found": True, "synced": True, "source": "netease", "duration": 208.0,
            "lines": [{"time": 1.0, "text": "원곡 가사"}], "plain": "원곡 가사",
        }

    async def fake_qq_none(t, a, d):
        return {"ok": True, "found": False, "synced": False, "source": "qq", "lines": [], "plain": ""}

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib_cover)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease_original)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_qq_none)

    picked = asyncio.run(web_dashboard._lookup_lyrics_candidates([("抜錨", "ナナホシ管弦楽団")], 208.0))
    assert picked["source"] == "netease" and picked["lines"][0]["text"] == "원곡 가사"
    ranked = asyncio.run(web_dashboard._lookup_all_lyrics_candidates([("抜錨", "ナナホシ管弦楽団")], 208.0))
    assert [c["source"] for c in ranked] == ["netease", "lrclib"]

    # 4) 검색 순서 — 抜錨 / ナナホシ管弦楽団 후보가 먼저 호출되고, 그 후보에서 찾으면 출항 은 부르지 않는다
    calls = []

    async def fake_lrclib_success(t, a, d):
        calls.append((t, a))
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 208.0,
            "lines": [{"time": 15.03, "text": "忘れられぬものだけが"}], "plain": "忘れられぬものだけが",
        }

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib_success)
    web_dashboard.clear_lyrics_cache()
    result = asyncio.run(web_dashboard.fetch_lyrics(title, artist, 208.0))
    assert result["found"] is True and result["source"] == "lrclib"
    assert calls[0] == ("抜錨", "ナナホシ管弦楽団")
    assert ("출항", "") not in calls
    web_dashboard.clear_lyrics_cache()


def test_lyrics_16_3_title_overlap_rejects_other_song_illit_cherish(monkeypatch):
    import asyncio

    # 곡명 겹침 점수 — 전혀 다른 곡은 0 · 같은 곡은 0.5 이상
    assert web_dashboard._lyrics_title_overlap_score("체포하겠어", "Cherish (My Love)") == 0.0
    assert web_dashboard._lyrics_title_overlap_score("체포하겠어", "체포하겠어") >= 0.5
    assert web_dashboard._lyrics_title_overlap_score("체포하겠어", "ILLIT - 체포하겠어 (가사)") >= 0.5
    assert web_dashboard._lyrics_title_overlap_score("抜錨", "抜錨 (발묘)") >= 0.5
    assert web_dashboard._lyrics_title_overlap_score("멸종위기사랑", "Endangered Love") == 0.0

    # 1) NetEase — 아티스트(ILLIT)·길이(182초)가 정확히 맞아도 제목이 겹치지 않으면 다른 곡으로 거절
    wrong_song = {
        "id": 1, "name": "Cherish (My Love)", "dt": 182000,
        "ar": [{"name": "ILLIT"}], "album": {"name": "I'LL LIKE YOU"},
    }
    assert web_dashboard._score_netease_song(wrong_song, "체포하겠어", "아일릿 ILLIT", 182.0) is None
    assert web_dashboard.pick_best_netease_song([wrong_song], "체포하겠어", "아일릿 ILLIT", 182.0) is None
    right_song = {
        "id": 2, "name": "체포하겠어", "dt": 182000,
        "ar": [{"name": "ILLIT"}], "album": {"name": "bomb"},
    }
    assert web_dashboard.pick_best_netease_song([wrong_song, right_song], "체포하겠어", "아일릿 ILLIT", 182.0)["id"] == 2

    # 2) QQ — 같은 규칙
    qq_wrong = {"mid": "m1", "name": "Cherish (My Love)", "singer": [{"name": "ILLIT"}], "interval": 182}
    assert web_dashboard._score_qq_song(qq_wrong, "체포하겠어", "아일릿 ILLIT", 182.0) is None
    assert web_dashboard.pick_best_qq_song([qq_wrong], "체포하겠어", "아일릿 ILLIT", 182.0) is None
    qq_right = {"mid": "m2", "name": "체포하겠어", "singer": [{"name": "ILLIT"}], "interval": 182}
    assert web_dashboard.pick_best_qq_song([qq_wrong, qq_right], "체포하겠어", "아일릿 ILLIT", 182.0)["mid"] == "m2"

    # 3) LRCLIB — 검색 결과에 다른 곡(Cherish (My Love), 182초)만 있으면 None
    lr_wrong = {
        "trackName": "Cherish (My Love)", "artistName": "ILLIT", "duration": 182.0,
        "syncedLyrics": "[00:01.00] 다른 곡 가사", "plainLyrics": "다른 곡 가사",
    }
    assert web_dashboard.pick_best_lyrics_record([lr_wrong], 182.0, "아일릿 ILLIT", "체포하겠어") is None
    lr_right = {
        "trackName": "체포하겠어", "artistName": "ILLIT", "duration": 182.0,
        "syncedLyrics": "[00:01.00] 맞는 곡 가사", "plainLyrics": "맞는 곡 가사",
    }
    best = web_dashboard.pick_best_lyrics_record([lr_wrong, lr_right], 182.0, "아일릿 ILLIT", "체포하겠어")
    assert best is not None and best["trackName"] == "체포하겠어"

    # 4) 전체 흐름 — `아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)` 에 다른 곡(Cherish)만 있는 소스들이면 found False
    async def lrclib_only_cherish(url, params):
        if url == web_dashboard.LYRICS_API_GET_URL:
            return None
        if url == web_dashboard.LYRICS_API_SEARCH_URL:
            return [lr_wrong]
        return None

    async def netease_only_cherish(url, params=None):
        if url == web_dashboard.LYRICS_NETEASE_SEARCH_URL:
            return {"result": {"songs": [wrong_song]}}
        if url == web_dashboard.LYRICS_NETEASE_LYRIC_URL:
            return {"lrc": {"lyric": "[00:01.00] 다른 곡 가사"}}
        return None

    async def qq_only_cherish(url, params=None):
        if url == web_dashboard.LYRICS_QQ_SEARCH_URL:
            return {"data": {"song": {"list": [qq_wrong]}}}
        if url == web_dashboard.LYRICS_QQ_LYRIC_URL:
            return {"lyric": base64.b64encode("[00:01.00] 다른 곡 가사".encode("utf-8")).decode("ascii")}
        return None

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", lrclib_only_cherish)
    monkeypatch.setattr(web_dashboard, "_netease_get_json", netease_only_cherish)
    monkeypatch.setattr(web_dashboard, "_qq_get_json", qq_only_cherish)
    web_dashboard.clear_lyrics_cache()
    result = asyncio.run(web_dashboard.fetch_lyrics("아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "아일릿 ILLIT", 182))
    assert result["ok"] is True and result["found"] is False and result["lines"] == []
    web_dashboard.clear_lyrics_cache()


def test_dashboard_16_3_fullscreen_centering_scrollbar_header_mobile_spacing_and_lite_bg_css():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")

        # 1) 전체화면 패널 — .card:hover 의 scale/translateY 가 화면 밖으로 밀어 상단 헤더가 반쯤 잘리던 버그
        fs_rule = page.split("#lyrics-panel.lyrics-card.is-fullscreen {", 1)[1].split("}", 1)[0]
        assert "transform: none !important;" in fs_rule
        assert "#lyrics-panel.lyrics-card.is-fullscreen:hover { transform: none !important; }" in page
        head_rule = page.split("\n#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-head {\n", 1)[1].split("}", 1)[0]
        assert "position: relative;" in head_rule
        assert "padding: max(14px, env(safe-area-inset-top, 0px)) clamp(16px, 4vw, 40px) 10px;" in head_rule
        # 모든 화면 크기에서 제목이 화면 정가운데 (PC 는 절대 가운데, 폴드·폰은 제목 한 줄 + 버튼 한 줄)
        meta_rule = page.split("\n#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-meta {\n", 1)[1].split("}", 1)[0]
        assert "position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);" in meta_rule
        assert "pointer-events: none;" in meta_rule
        assert "#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-title { text-align: center; }" in page
        assert "#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-head { flex-wrap: wrap; justify-content: flex-end; row-gap: 6px; }" in page
        assert "position: static; transform: none; order: -1; flex: 1 1 100%; width: 100%; max-width: 100%;" in page

        # 2) 목록은 화면 오른쪽 끝까지(width 100%) · 스크롤바는 가늘고 반투명 5px · 줄은 1080px 가운데 정렬
        fs_list = page.split("#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list,", 1)[1].split("}", 1)[0]
        assert "width: 100%; max-width: none; margin: 0;" in fs_list
        assert "padding-block: clamp(64px, 28vh, 220px);" in fs_list
        assert "padding-block: clamp(64px, 28dvh, 220px);" in fs_list
        assert "max(120px, 38%)" not in page
        assert "scrollbar-width: thin; scrollbar-color: rgba(255,255,255,0.18) transparent;" in fs_list
        assert "{ width: 5px; height: 5px; }" in page
        assert "background: rgba(255,255,255,0.18); border-radius: 999px;" in page
        fs_line = page.split("#lyrics-panel.lyrics-card.is-fullscreen .lyrics-line {", 1)[1].split("}", 1)[0]
        assert "width: 100%; max-width: 1080px; margin-inline: auto;" in fs_line

        # 3) Bot UI 17.0: 저사양 lite 모드 제거 — 리퀴드 글래스 끄기(html[data-glass="off"])는 전체화면 가사 배경을 건드리지 않는다
        assert 'html[data-perf="lite"]' not in page
        assert 'data-perf' not in page
        assert 'html[data-glass="off"] #lyrics-panel.lyrics-card.is-fullscreen' not in page
        assert 'html[data-glass="off"] .ambient-lyrics-layer' not in page
        assert "Malgun Gothic" not in page

        # 4) 절전(data-idle="1") — 전체화면 가사라도 배경 통째로 숨김 + 유리 표면 blur/filter/애니메이션/전환 제거
        assert 'html[data-idle="1"] .ambient-bg { display: none !important; }' in page
        assert 'html[data-idle="1"][data-lyrics-fs="1"] .ambient-bg' not in page
        assert "html[data-idle=\"1\"] .card, html[data-idle=\"1\"] .stat-card, html[data-idle=\"1\"] .sidebar, html[data-idle=\"1\"] .topbar," in page
        idle_glass = page.split('html[data-idle="1"] .lyrics-bg-pop {', 1)[1].split("}", 1)[0]
        assert "backdrop-filter: none !important; -webkit-backdrop-filter: none !important;" in idle_glass
        assert "filter: none !important; animation: none !important; transition: none !important;" in idle_glass

        # 5) 유리 블러 0px — data-glass-blur="0" 으로 backdrop-filter 완전 제거 (blur(0px) saturate 도 GPU 를 쓴다)
        assert "html[data-glass-blur=\"0\"] .card, html[data-glass-blur=\"0\"] .stat-card, html[data-glass-blur=\"0\"] .sidebar, html[data-glass-blur=\"0\"] .topbar," in page
        glass_zero = page.split('html[data-glass-blur="0"] .lyrics-bg-pop {', 1)[1].split("}", 1)[0]
        assert "-webkit-backdrop-filter: none !important; backdrop-filter: none !important;" in glass_zero
        assert 'document.documentElement.setAttribute("data-glass-blur", "0");' in page
        assert 'document.documentElement.removeAttribute("data-glass-blur");' in page

        # 6) 모바일(≤640px) 여백 — NOW PLAYING · 관리 통계 2×2 · 하단 업데이트 카드가 미니플레이어에 안 걸린다
        mobile = page.split("@media (max-width: 640px) {", 1)[1].split("/* ── Bot UI 12.0: 소식 탭", 1)[0]
        assert ".now-card { flex-direction: row; align-items: center; gap: 14px; padding: 14px 16px; }" in mobile
        assert ".now-title { font-size: 15px; margin: 6px 0 2px; line-height: 1.3; }" in mobile
        assert ".stat-card { padding: 12px 13px; border-radius: 12px; border-color: transparent; }" in mobile
        assert ".stat-card .sub { font-size: 11.5px; line-height: 1.35; }" in mobile
        assert ".content { padding: 8px 10px 22px; gap: 10px; }" in mobile
        assert ".main-col { margin-left: 0; padding-bottom: calc(200px + env(safe-area-inset-bottom, 0px)); }" in mobile

        # 7) 수동 가사 싱크 조절 캡슐은 완전히 사라졌다
        assert "data-lyrics-offset" not in page and "lyrics-offset-ctl" not in page

        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)


def test_dashboard_17_0_fullscreen_lyrics_liquid_glass_toggle_and_bg_kept_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    payload = _lyrics_playing_status_payload(position=1.2)
    payload["player"]["current"]["thumbnail"] = "https://i.ytimg.com/vi/abc/hq.jpg"
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    thumb = "https://i.ytimg.com/vi/abc/hq.jpg"

    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=900)
    assert errors == [], f"boot threw: {errors}"
    ctx.eval(
        "window.__objURLs = { created: [], revoked: [] };"
        "URL.createObjectURL = function () { var u = 'blob:fs-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };"
        "URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };"
        "var SyncImage = function () { var self = this; self.onload = null; self.onerror = null;"
        "  self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';"
        "  Object.defineProperty(self, 'src', { get: function () { return self._src; },"
        "    set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } } }); };"
        "globalThis.Image = SyncImage; window.Image = SyncImage;"
    )

    # 1) 기본(리퀴드 글래스 켜짐) — 전체화면 가사를 열면 배경 레이어가 준비된다
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    _lyrics_run_pending(ctx)
    assert ctx.eval("document.documentElement.getAttribute('data-lyrics-fs')") == "1"
    assert ctx.eval("document.documentElement.getAttribute('data-glass')") is None
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    bg_default = ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)")
    assert bg_default.find("blob:fs-") >= 0 or bg_default.find(thumb) >= 0

    # 2) 리퀴드 글래스 끄기 → data-glass="off" · 앰비언트 배경·가사 블러는 그대로 동작한다
    ctx.eval("__el('glass-enabled-toggle').checked = false; __el('glass-enabled-toggle').dispatchEvent({ type: 'change' });")
    _lyrics_run_pending(ctx)
    assert ctx.eval("document.documentElement.getAttribute('data-glass')") == "off"
    assert ctx.eval("localStorage.getItem('botui_glass_enabled')") == "0"
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)") == bg_default
    assert len(json.loads(ctx.eval("JSON.stringify(window.__objURLs.revoked)"))) == 0
    # 가사 배경 진하기 스크림 알파도 글래스가 꺼진 상태에서 그대로 즉시 반영된다 (Bot UI 16.6 반전: 0%=1.00 · 100%=0.00)
    ctx.eval("var __d = __el('lyrics-fs-dim-slider'); __d.value = '0'; __d.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "1.00"
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    ctx.eval("var __d2 = __el('lyrics-fs-dim-slider'); __d2.value = '100'; __d2.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.00"

    # 3) 리퀴드 글래스 끔 + 활발한(lively) → 컴포트(comfort) 로 보이게만 낮추고 저장값은 lively 유지 → 다시 켜면 lively 복원
    ctx.eval("document.querySelector('.motion-opt[data-motion-option=\"lively\"]').click()")
    assert ctx.eval("localStorage.getItem('botui_motion_preset')") == "lively"
    assert ctx.eval("document.documentElement.getAttribute('data-motion')") == "comfort"   # 글래스 꺼짐 → 컴포트로 낮춤
    ctx.eval("__el('glass-enabled-toggle').checked = true; __el('glass-enabled-toggle').dispatchEvent({ type: 'change' });")
    assert ctx.eval("document.documentElement.getAttribute('data-glass')") is None
    assert ctx.eval("localStorage.getItem('botui_glass_enabled')") == "1"
    assert ctx.eval("document.documentElement.getAttribute('data-motion')") == "lively"      # 저장해 둔 활발한 복원
    # 차분한(calm) 은 글래스가 꺼져도 그대로 차분한
    ctx.eval("document.querySelector('.motion-opt[data-motion-option=\"calm\"]').click()")
    ctx.eval("__el('glass-enabled-toggle').checked = false; __el('glass-enabled-toggle').dispatchEvent({ type: 'change' });")
    assert ctx.eval("document.documentElement.getAttribute('data-motion')") == "calm"

    # 3b) 유리 블러 0px → html[data-glass-blur="0"] · 10px 로 돌리면 속성 제거
    ctx.eval("var __g = __el('glass-blur-slider'); __g.value = '0'; __g.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.getAttribute('data-glass-blur')") == "0"
    assert ctx.eval("document.documentElement.style.getPropertyValue('--glass-blur')") == "none"
    ctx.eval("var __g2 = __el('glass-blur-slider'); __g2.value = '10'; __g2.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.getAttribute('data-glass-blur')") is None

    # 4) 60초 무입력 절전은 전체화면 가사가 열려 있으면 들어가지 않는다 (가사가 계속 넘어가야 한다)
    idle_timers = json.loads(ctx.eval(
        "JSON.stringify(window.__timers.list.filter(function (t) { return !t.interval && t.ms === 60000; }).length)"
    ))
    assert idle_timers >= 1
    ctx.eval(
        "(function () { var list = window.__timers.list.slice();"
        "  for (var i = 0; i < list.length; i++) {"
        "    var t = list[i];"
        "    if (!t.interval && t.ms === 60000 && t.fn) { t.fn(); }"
        "  } })()"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") is None
    # 전체화면을 닫고 나면 같은 타이머가 절전에 들어간다
    ctx.eval("__el('lyrics-fs-exit-btn').click()")
    ctx.eval(
        "(function () { var list = window.__timers.list.slice();"
        "  for (var j = 0; j < list.length; j++) {"
        "    var t2 = list[j];"
        "    if (!t2.interval && t2.ms === 60000 && t2.fn) { t2.fn(); }"
        "  } })()"
    )
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") == "1"

    # 5) 절전 중에는 웹소켓 푸시·폴링으로도 화면을 다시 그리지 않는다 (applyStatus 가 idle 이면 그대로 반환)
    apply_status_head = page.split("function applyStatus(data) {", 1)[1].split("\n", 3)[1:3]
    assert any("isIdleSleeping()" in line for line in apply_status_head)
    ws_head = page.split("function handleControlWsMessage(msg) {", 1)[1].split("\n", 4)[1:4]
    assert any("isIdleSleeping()" in line for line in ws_head)
    refresh_head = page.split("async function refreshStatus(force) {", 1)[1].split("\n", 4)[1:4]
    assert any("isIdleSleeping()" in line for line in refresh_head)
    # 깨어나면(data-idle 해제) 폴링·가사 틱 재개 + 전체화면 가사 배경 재적용
    ctx.eval("document.documentElement.setAttribute('data-lyrics-fs', '1');")
    ctx.eval("window.dispatchEvent({ type: 'touchstart' });")
    _lyrics_run_pending(ctx)
    assert ctx.eval("document.documentElement.getAttribute('data-idle')") is None
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    intervals = json.loads(ctx.eval(
        "JSON.stringify(window.__timers.list.filter(function (t) { return t.interval; }).map(function (t) { return t.ms; }))"
    ))
    assert 1500 in intervals and 250 in intervals and 1000 in intervals


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 가사 3소스 병렬 검색 · 아티스트 이름 곡명 오용 금지 · `+ 추가` 클릭 레이스 픽스
#               · 진하기 반전 · 블러 티어/반지름 · 밝은 아트 적응형 잉크 · 가사 가독성
# ---------------------------------------------------------------------------
def test_lyrics_16_4_three_source_parallel_lookup_is_concurrent_and_keeps_ranking(monkeypatch):
    import time as _time

    web_dashboard.clear_lyrics_cache()

    async def scenario():
        # 1) 세 소스를 병렬로 부른다 — 각 소스가 0.25초 걸려도 합계 < 0.45초 (순차였다면 0.75초+)
        started = []

        async def slow_lrclib(title, artist, duration):
            started.append("lrclib")
            await asyncio.sleep(0.25)
            return web_dashboard._empty_lyrics_result("lrclib")

        async def slow_netease(title, artist, duration):
            started.append("netease")
            await asyncio.sleep(0.25)
            return {
                "ok": True, "found": True, "synced": True, "source": "netease", "duration": 257.0,
                "lines": [{"time": 1.0, "text": "NETEASE"}], "plain": "NETEASE",
            }

        async def slow_qq(title, artist, duration):
            started.append("qq")
            await asyncio.sleep(0.25)
            return {
                "ok": True, "found": True, "synced": True, "source": "qq", "duration": 258.0,
                "lines": [{"time": 1.0, "text": "QQ"}], "plain": "QQ",
            }

        monkeypatch.setattr(web_dashboard, "_lookup_lyrics", slow_lrclib)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", slow_netease)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", slow_qq)
        t0 = _time.perf_counter()
        picked = await web_dashboard._lookup_lyrics_candidates([("신의 뜻대로", "텐코 시부키")], 259)
        elapsed = _time.perf_counter() - t0
        assert elapsed < 0.45, elapsed
        assert set(started) == {"lrclib", "netease", "qq"}
        assert picked["source"] == "netease" and picked["duration"] == 257.0

        async def tiny_empty(title, artist, duration):
            return web_dashboard._empty_lyrics_result()

        # 2) 같은 순위(±2.5초 싱크)면 소스 순서 — 공식 LRCLIB 가 NetEase · QQ 를 이긴다
        async def lrclib_tie(title, artist, duration):
            return {
                "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 258.0,
                "lines": [{"time": 1.0, "text": "LRCLIB"}], "plain": "LRCLIB",
            }

        async def netease_far(title, artist, duration):
            return {
                "ok": True, "found": True, "synced": True, "source": "netease", "duration": 245.0,
                "lines": [{"time": 1.0, "text": "FAR"}], "plain": "FAR",
            }

        async def qq_plain_only(title, artist, duration):
            return {
                "ok": True, "found": True, "synced": False, "source": "qq", "duration": 259.0,
                "lines": [], "plain": "PLAIN",
            }

        monkeypatch.setattr(web_dashboard, "_lookup_lyrics", lrclib_tie)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", netease_far)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", qq_plain_only)
        picked_tie = await web_dashboard._lookup_lyrics_candidates([("A", "가수")], 259)
        assert picked_tie["source"] == "lrclib" and picked_tie["lines"][0]["text"] == "LRCLIB"

        # 3) `翻唱` 팬 커버(rank 1)는 같은 ±6초여도 공식 후보(rank 0)한테 밀린다
        async def lrclib_cover(title, artist, duration):
            return {
                "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 258.0,
                "lines": [{"time": 1.0, "text": "翻唱 커버"}], "plain": "翻唱 커버", "fan_cover": True,
            }

        async def qq_official(title, artist, duration):
            return {
                "ok": True, "found": True, "synced": True, "source": "qq", "duration": 262.0,
                "lines": [{"time": 1.0, "text": "OFFICIAL"}], "plain": "OFFICIAL",
            }

        monkeypatch.setattr(web_dashboard, "_lookup_lyrics", lrclib_cover)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", tiny_empty)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", qq_official)
        picked_cover = await web_dashboard._lookup_lyrics_candidates([("A", "가수")], 259)
        assert picked_cover["source"] == "qq" and picked_cover["lines"][0]["text"] == "OFFICIAL"

        # 4) 캐시 — 같은 곡을 두 번 물으면 세 소스를 다시 부르지 않는다
        calls = {"n": 0}

        async def counting(title, artist, duration):
            calls["n"] += 1
            return {
                "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 259.0,
                "lines": [{"time": 1.0, "text": "CACHE"}], "plain": "CACHE",
            }

        monkeypatch.setattr(web_dashboard, "_lookup_lyrics", counting)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", tiny_empty)
        monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", tiny_empty)
        web_dashboard.clear_lyrics_cache()
        first = await web_dashboard.fetch_lyrics("캐시 곡", "가수", 259)
        again = await web_dashboard.fetch_lyrics("캐시 곡", "가수", 259)
        assert first["found"] and again["found"]
        assert calls["n"] == 1
        web_dashboard.clear_lyrics_cache()

    asyncio.run(scenario())


def test_lyrics_16_4_artist_name_is_never_a_standalone_title_candidate():
    # 라이브 루트 코즈: `아일릿(ILLIT) - 체포하겠어` → ('ILLIT','') · ('아일릿','') 후보가 ILLIT 의 다른 곡 Cherish 를 불러 왔다
    title = "아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)"
    cands = web_dashboard.build_lyrics_query_candidates(title, "웅키")
    assert ("ILLIT", "") not in cands and ("아일릿", "") not in cands
    assert all(t == "체포하겠어" for t, _ in cands), cands
    assert ("체포하겠어", "아일릿(ILLIT)") in cands
    assert ("체포하겠어", "아일릿") in cands
    assert ("체포하겠어", "ILLIT") in cands
    assert ("체포하겠어", "") in cands

    # 일반형 `아티스트 - 곡명` — 아티스트 쪽 이름은 어떤 후보 제목에도 나오지 않는다
    cands2 = web_dashboard.build_lyrics_query_candidates("ILLIT - Cherish (My Love) (Official Music Video)", "ILLIT")
    assert all(t != "ILLIT" for t, _ in cands2)
    assert ("Cherish (My Love)", "ILLIT") in cands2

    # 괄호 안의 `Song - Composer` 는 아티스트-곡명 구분자로 보지 않는다 (15.5 회귀 방지)
    assert web_dashboard.build_lyrics_query_candidates("Cover (Song - Composer) / Singer")[1] == ("Song", "Composer")

    # 아티스트 없는 마지막 후보는 ±6초 이내 싱크만 믿는다 — 다른 가수 같은 제목 곡(이승환 '좋은날')을 거절
    async def fake_lrclib(url, params):
        if url == web_dashboard.LYRICS_API_SEARCH_URL and (params.get("track_name") == "좋은날" or params.get("q") == "아이유 좋은날"):
            return [{
                "trackName": "좋은날", "artistName": "이승환", "duration": 249.0,
                "syncedLyrics": "[00:01.00] 다른 곡", "plainLyrics": "다른 곡",
            }]
        return [] if url == web_dashboard.LYRICS_API_SEARCH_URL else None

    async def no_external(url, params=None):
        return None

    import pytest as _pytest

    mp = _pytest.MonkeyPatch()
    try:
        mp.setattr(web_dashboard, "_lrclib_get_json", fake_lrclib)
        mp.setattr(web_dashboard, "_netease_get_json", no_external)
        mp.setattr(web_dashboard, "_qq_get_json", no_external)
        web_dashboard.clear_lyrics_cache()
        rejected = asyncio.run(web_dashboard.fetch_lyrics("아이유 - 좋은날", "아이유", 230))
        assert rejected["found"] is False
        web_dashboard.clear_lyrics_cache()
    finally:
        mp.undo()


def test_dashboard_16_4_search_add_pointerdown_race_guard_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    # 1) 정적 보호 코드 — 패널 · 버튼 pointerdown/mousedown 에서 preventDefault + stopPropagation · 미룬 닫기(150ms)
    assert "function markInsideSearchPointer()" in page
    assert "function finishInsideSearchPointer()" in page
    assert "function scheduleDeferredSearchClose()" in page
    assert "searchCard.addEventListener(evName, function (ev) {" in page
    assert "if (ev && ev.preventDefault) { ev.preventDefault(); }" in page
    assert "if (ev && ev.stopPropagation) { ev.stopPropagation(); }" in page
    assert "if (insideSearch && searchInsideClickPending) {" in page
    assert "scheduleDeferredSearchClose();" in page
    assert "}, 150);" in page

    payload = _lyrics_playing_status_payload(position=1.2)
    payload["user_voice_channel_id"] = "10"
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
        "/api/search": {
            "ok": True,
            "results": [{
                "title": "체포하겠어", "uploader": "ILLIT", "duration_seconds": 190,
                "duration_text": "3:10", "thumbnail": "",
                "webpage_url": "https://www.youtube.com/watch?v=chepo123",
            }],
        },
        "/api/action": {"ok": True, "action": "add", "message": "➕ 대기열에 추가했어요"},
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    ctx.eval(
        "window.__origFetch = fetch; window.__fetchBodies = [];"
        "fetch = function (url, opts) {"
        "  window.__fetchBodies.push({ url: String(url), body: (opts && opts.body) ? String(opts.body) : '' });"
        "  return window.__origFetch(url, opts);"
        "};"
    )
    # 검색 → 결과 패널 열림 + `+ 추가` 버튼
    ctx.eval("__el('search-input').value = '체포하겠어';")
    ctx.eval("__el('search-form').dispatchEvent({ type: 'submit', preventDefault: function () {} });")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('search-results-card').hidden") is False
    assert ctx.eval("document.querySelectorAll('.btn-add').length") == 1

    # 2) `+ 추가` 안쪽 pointerdown 뒤 바깥 pointerdown 이 click 보다 먼저 와도 목록을 지우지 않는다
    ctx.eval(
        "var __addBtn = document.querySelectorAll('.btn-add')[0];"
        "document.dispatchEvent({ type: 'pointerdown', target: __addBtn, preventDefault: function () {}, stopPropagation: function () {} });"
        "document.dispatchEvent({ type: 'pointerdown', target: document.body, preventDefault: function () {}, stopPropagation: function () {} });"
    )
    assert ctx.eval("__el('search-results-card').hidden") is False
    assert ctx.eval("__el('search-results-card').classList.contains('is-closing')") is False
    assert ctx.eval("document.querySelectorAll('.btn-add').length") == 1

    # 3) 그 뒤 click 이 오면 `/api/action` add 가 반드시 나간다 (추가가 빠지지 않는다)
    ctx.eval("__addBtn.click();")
    _lyrics_run_pending(ctx)
    bodies = json.loads(ctx.eval("JSON.stringify(window.__fetchBodies || [])"))
    add_calls = [
        b for b in bodies
        if b["url"].split("?")[0] == "/api/action" and '"action":"add"' in b["body"]
    ]
    assert add_calls, bodies
    assert json.loads(add_calls[-1]["body"])["url"] == "https://www.youtube.com/watch?v=chepo123"
    # 미뤄 둔 바깥 닫기는 click 처리 직후 바로 실행된다
    assert ctx.eval("__el('search-results-card').classList.contains('is-closing')") is True

    # 4) 안쪽 pointerdown 만 있고 click 이 없으면 150ms 뒤 미뤄 둔 닫기가 실행된다
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors2 == [], errors2
    ctx2.eval("__el('search-input').value = '체포하겠어';")
    ctx2.eval("__el('search-form').dispatchEvent({ type: 'submit', preventDefault: function () {} });")
    _lyrics_run_pending(ctx2)
    ctx2.eval(
        "var __addBtn2 = document.querySelectorAll('.btn-add')[0];"
        "document.dispatchEvent({ type: 'pointerdown', target: __addBtn2, preventDefault: function () {}, stopPropagation: function () {} });"
        "document.dispatchEvent({ type: 'pointerdown', target: document.body, preventDefault: function () {}, stopPropagation: function () {} });"
    )
    assert ctx2.eval("__el('search-results-card').hidden") is False
    _run_short_timers(ctx2, 200)
    assert ctx2.eval("__el('search-results-card').classList.contains('is-closing')") is True
    _run_short_timers(ctx2, 300)
    assert ctx2.eval("__el('search-results-card').hidden") is True


def test_dashboard_16_4_lyrics_bg_dim_inverted_blur_tiers_and_adaptive_ink_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")

    # 1) 마크업 · 상수 — 진하기 기본 45%(스크림 0.55) · Bot UI 16.8: 전체화면 가사 배경도 대시보드와 같은 티어·블러 공식
    assert 'id="lyrics-fs-dim-slider" min="0" max="100" step="1" value="45" aria-label="가사 배경 진하기"' in page
    assert 'id="lyrics-dim-slider" min="0" max="100" step="1" value="45" aria-label="가사 배경 진하기"' in page
    assert "var LYRICS_DIM_DEFAULT = 45;" in page
    assert "var LYRICS_FS_BG_TIERS" not in page
    assert "function lyricsFsBgTierFor(pct) {" in page
    assert "function lyricsFsBgBlurRadius(pct, tier) {" in page
    assert "return ambientTierFor(Math.max(0, Math.min(100, Number(pct) || 0)));" in page
    assert "return ambientBlurPx(v, tier);" in page
    assert "function lyricsFsBitmapKey(source) {" in page
    assert "function confirmAmbientImageDecoded(url, cb) {" in page
    assert "function measureLyricsFsLuminance(canvas) {" in page
    assert "function applyLyricsFsInk() {" in page
    assert 'if (dark) { panel.setAttribute("data-lyrics-ink", "dark"); }' in page
    assert 'else { panel.removeAttribute("data-lyrics-ink"); }' in page
    # 2) 가독성 CSS — 다층 그림자 · 헤더 버튼 진한 알약 · 밝은 배경용 짙은 잉크 · 라이트 테마 보정
    assert "text-shadow: 0 2px 16px rgba(0,0,0,0.72), 0 0 28px rgba(0,0,0,0.45);" in page
    assert "background-color: rgba(12, 16, 24, 0.58);" in page
    assert "border: 1px solid rgba(255,255,255,0.24);" in page
    assert '#lyrics-panel.lyrics-card.is-fullscreen[data-lyrics-ink="dark"] .lyrics-line {' in page
    assert '#lyrics-panel.lyrics-card.is-fullscreen[data-lyrics-ink="dark"] .lyrics-fs-title {' in page
    assert "color: #0f172a;" in page
    assert '[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-tr-toggle,' in page

    # 3) QuickJS — 진하기 반전 매핑 · 블러 티어/반지름 · 밝은 아트 적응형 잉크
    payload = _lyrics_playing_status_payload(position=1.2)
    payload["player"]["current"]["thumbnail"] = "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    # 기본 진하기 45% → 스크림 알파 0.55
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.55"

    # 캔버스 계측 — 밝은 그림(흰색 255)을 그리도록 getImageData 를 흉내낸다
    ctx.eval(
        "(function () {\n"
        "  var origCreate = document.createElement;\n"
        "  window.__canvasSizes = [];\n"
        "  window.__canvasFilters = [];\n"
        "  document.createElement = function (tag) {\n"
        "    var el = origCreate(tag);\n"
        "    if (String(tag).toLowerCase() === 'canvas') {\n"
        "      var fake = {\n"
        "        tagName: 'CANVAS', width: 0, height: 0,\n"
        "        getContext: function () {\n"
        "          var size = fake.width + 'x' + fake.height;\n"
        "          return {\n"
        "            filter: 'none',\n"
        "            drawImage: function () { if (size !== '16x9') { window.__canvasFilters.push(this.filter); } },\n"
        "            getImageData: function (x, y, w, h) {\n"
        "              var data = new Uint8ClampedArray(w * h * 4);\n"
        "              for (var i = 0; i < data.length; i += 4) { data[i] = 250; data[i+1] = 250; data[i+2] = 250; data[i+3] = 255; }\n"
        "              return { data: data };\n"
        "            }\n"
        "          };\n"
        "        },\n"
        "        toBlob: function (cb) { window.__canvasSizes.push(fake.width + 'x' + fake.height); cb({ size: 1000, type: 'image/jpeg' }); },\n"
        "        toDataURL: function () { return 'data:image/jpeg;base64,AAAA'; }\n"
        "      };\n"
        "      return fake;\n"
        "    }\n"
        "    return el;\n"
        "  };\n"        "  window.__objURLs = { created: [], revoked: [] };\n"
        "  URL.createObjectURL = function (blob) { var u = 'blob:ink-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };\n"
        "  URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };\n"
        "  var SyncImage = function () { var self = this; self.onload = null; self.onerror = null;\n"
        "    self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';\n"
        "    Object.defineProperty(self, 'src', { get: function () { return self._src; },\n"
        "      set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } } }); };\n"
        "  globalThis.Image = SyncImage; window.Image = SyncImage;\n"
        "})();\n"
    )
    # 블러 52% 기본 → 대시보드 25%+ 와 같은 640×360 캔버스 · 2패스 블러(각 13.48px) · saturate(1.42)
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    _run_short_timers(ctx, 100)
    assert json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))[-1] == "640x360"
    assert json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))[-1] == "blur(13.48px) saturate(1.42)"
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("blob:ink-") >= 0
    # 기본 진하기 45% (스크림 0.55 > 0.35) → 잉크는 밝은 아트라도 아직 흰색 유지
    assert ctx.eval("__el('lyrics-panel').getAttribute('data-lyrics-ink')") is None
    # 진하기 100% (스크림 0.00) + 밝은 아트 → 짙은 잉크로 뒤집힘
    ctx.eval("var __d1 = __el('lyrics-fs-dim-slider'); __d1.value = '100'; __d1.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.00"
    assert ctx.eval("__el('lyrics-panel').getAttribute('data-lyrics-ink')") == "dark"
    # 진하기 64% (스크림 0.36 > 0.35) → 다시 흰색 · 65% (0.35) → 짙은 잉크
    ctx.eval("var __d2 = __el('lyrics-fs-dim-slider'); __d2.value = '64'; __d2.dispatchEvent({ type: 'input' });")
    assert ctx.eval("__el('lyrics-panel').getAttribute('data-lyrics-ink')") is None
    ctx.eval("var __d3 = __el('lyrics-fs-dim-slider'); __d3.value = '65'; __d3.dispatchEvent({ type: 'input' });")
    assert ctx.eval("__el('lyrics-panel').getAttribute('data-lyrics-ink')") == "dark"
    # 진하기 0% → 스크림 1.00 (깊은 어둠) → 흰색
    ctx.eval("var __d4 = __el('lyrics-fs-dim-slider'); __d4.value = '0'; __d4.dispatchEvent({ type: 'input' });")
    assert ctx.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "1.00"
    assert ctx.eval("__el('lyrics-panel').getAttribute('data-lyrics-ink')") is None

    # 0→100% 곡선 — 티어(1% 1280 · 10% 960 · 28~100% 640)가 바뀌어도 화면 폭 기준 블러 기울기는 1%당 0.55px 로 같고 단조 증가한다
    curve = []
    for pct in (1, 10, 28, 50, 100):
        ctx.eval("var __bc = __el('lyrics-fs-blur-slider'); __bc.value = '" + str(pct) + "'; __bc.dispatchEvent({ type: 'input' });")
        _run_short_timers(ctx, 100)
        size = json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))[-1]
        filt = json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))[-1]
        w = int(size.split("x")[0])
        match = re.match(r"blur\(([0-9.]+)px\) saturate\(1\.42\)$", filt)
        assert match, (pct, filt)
        radius = float(match.group(1))
        # 2패스(각 blurPx/√2)라 합친 반지름은 √2 를 곱한다 — 960 캔버스 기준 기울기로 환산
        curve.append((pct, w, radius, radius * (2 ** 0.5) * 960.0 / w))
    assert [row[1] for row in curve] == [1280, 960, 640, 640, 640]
    for pct, w, radius, eff in curve:
        tol = 1.05 if pct == 100 else 0.05   # 100% 는 AMBIENT_MAX_BLUR_PX = 36 상한 (36 * 1.5 = 54)
        assert abs(eff - pct * 0.55) < tol, (pct, radius, eff)
    assert all(curve[i][3] < curve[i + 1][3] for i in range(len(curve) - 1))

    # 블러 80% → 640×360 캔버스 · blur(20.74px) · 100% → blur(25.46px) · input 즉시(60ms 디바운스) 다시 굽는다
    ctx.eval("var __b1 = __el('lyrics-fs-blur-slider'); __b1.value = '80'; __b1.dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 100)
    assert json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))[-1] == "640x360"
    assert json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))[-1] == "blur(20.74px) saturate(1.42)"
    ctx.eval("var __b2 = __el('lyrics-fs-blur-slider'); __b2.value = '100'; __b2.dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 100)
    assert json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))[-1] == "blur(25.46px) saturate(1.42)"
    # 30% → 640×360 캔버스 · 화면 폭 기준 기울기 30 * 0.55px
    ctx.eval("var __b3 = __el('lyrics-fs-blur-slider'); __b3.value = '30'; __b3.dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 100)
    assert json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))[-1] == "640x360"
    filt_30 = json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))[-1]
    match_30 = re.match(r"blur\(([0-9.]+)px\) saturate\(1\.42\)$", filt_30)
    assert match_30, filt_30
    assert abs(float(match_30.group(1)) * (2 ** 0.5) * 960.0 / 640.0 - 30 * 0.55) < 0.05
    # 0% → 대시보드처럼 캔버스 없이 HD 원본을 그대로 깐다 (새 비트맵을 굽지 않는다)
    canvas_count_before = len(json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)")))
    ctx.eval("var __b4 = __el('lyrics-fs-blur-slider'); __b4.value = '0'; __b4.dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 100)
    assert len(json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))) == canvas_count_before
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("https://i.ytimg.com/vi/abc/maxresdefault.jpg") >= 0
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 한국어 곡명 영문 제목 자동 폴백 · 가사 없음/불러오는 중 문구 가운데 정렬
# ---------------------------------------------------------------------------
def test_lyrics_16_5_english_title_auto_fallback_matches_youre_under_arrest(monkeypatch):
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_lyrics_translation_cache()

    # 1) 헬퍼 — I'll · I · will · going to 를 걷어낸 영문 키워드 제목과 엄격한 제목 겹침
    assert web_dashboard._lyrics_english_title_keywords("I'll arrest you") == "arrest you"
    assert web_dashboard._lyrics_english_title_keywords("I will arrest you") == "arrest you"
    assert web_dashboard._lyrics_english_title_keywords("I'm going to arrest you") == "arrest you"
    assert web_dashboard._lyrics_english_title_keywords("Under Arrest") == "Under Arrest"
    assert web_dashboard._lyrics_english_title_verb_stem("arresting you") == "arrest you"
    assert web_dashboard._lyrics_english_title_verb_stem("arrest you") == ""
    assert web_dashboard.build_english_lyrics_query_candidates("I'll arrest you", "아일릿(ILLIT)") == [
        ("I'll arrest you", "아일릿(ILLIT)"),
        ("I'll arrest you", "ILLIT"),
        ("arrest you", "아일릿(ILLIT)"),
        ("arrest you", "ILLIT"),
    ]
    assert ("arrest you", "ILLIT") in web_dashboard.build_english_lyrics_query_candidates(
        "I'm arresting you", "아일릿(ILLIT)"
    )
    assert web_dashboard._lyrics_title_overlap_score("I'll arrest you", "You’re Under Arrest") >= 0.5
    assert web_dashboard._lyrics_title_overlap_score("arrest you", "You’re Under Arrest") >= 0.5
    assert web_dashboard._lyrics_title_overlap_score("Under Arrest", "You’re Under Arrest") >= 0.5
    assert web_dashboard._lyrics_title_overlap_score("I'll arrest you", "Cherish (My Love)") == 0.0
    assert web_dashboard._lyrics_song_title_needs_english_fallback(
        "아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "웅키"
    ) is True
    assert web_dashboard._lyrics_song_title_needs_english_fallback(
        "아일릿(ILLIT) - 체포하겠어 (You're Under Arrest)", "웅키"
    ) is False
    assert web_dashboard._lyrics_song_title_needs_english_fallback(
        "ILLIT - Cherish (My Love)", "ILLIT"
    ) is False

    record = {
        "trackName": "You’re Under Arrest",
        "artistName": "ILLIT",
        "duration": 182.0,
        "syncedLyrics": "[00:01.00] test",
        "plainLyrics": "test",
    }
    lookup_calls = []
    translate_calls = []

    async def fake_translate_get(url, params=None, timeout_seconds=5.0):
        translate_calls.append(dict(params or {}))
        assert url == web_dashboard.LYRICS_TRANSLATE_API_URL
        assert params.get("client") == "gtx" and params.get("sl") == "ko" and params.get("tl") == "en"
        if params.get("q") == "체포하겠어":
            return [[["I'll arrest you", "체포하겠어", None, None, 10]], None, "ko"]
        return None

    async def fake_lrclib(url, params):
        params = dict(params or {})
        track = str(params.get("track_name") or "")
        q = str(params.get("q") or "")
        lookup_calls.append((url, track, q))
        if url == web_dashboard.LYRICS_API_GET_URL:
            return None
        query = (track + " " + q).lower()
        if "체포하겠어" in query:
            return []
        # 번역 그대로("I'll arrest you")로는 0건, 키워드("arrest you")로만 You're Under Arrest 가 걸린다
        if track.lower() == "arrest you":
            return [record]
        return []

    async def no_external(url, params=None):
        return None

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_translate_get)
    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_netease_get_json", no_external)
    monkeypatch.setattr(web_dashboard, "_qq_get_json", no_external)

    result = asyncio.run(
        web_dashboard.fetch_lyrics("아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "웅키", 182)
    )
    assert result["found"] is True
    assert result["source"] == "lrclib" and result["synced"] is True
    assert result["lines"] == [{"time": 1.0, "text": "test"}]
    assert result["duration"] == 182.0
    assert len(translate_calls) == 1
    assert translate_calls[0].get("q") == "체포하겠어"
    # 1차 한국어 검색이 0건 → 영문 제목 → 키워드 제목 순으로 다시 찾았다
    assert any("체포하겠어" in (t + " " + q) for _, t, q in lookup_calls)
    assert any(t == "arrest you" for _, t, _ in lookup_calls)

    # 번역 캐시 24시간 — 가사 캐시만 비우고 다시 찾아도 번역 요청은 다시 하지 않는다
    web_dashboard.clear_lyrics_cache()
    again = asyncio.run(
        web_dashboard.fetch_lyrics("아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "웅키", 182)
    )
    assert again["found"] is True and again["lines"] == [{"time": 1.0, "text": "test"}]
    assert len(translate_calls) == 1
    assert web_dashboard.lyrics_title_translation_cache_size() >= 1

    # 2) 다른 곡(Cherish)만 나오면 영문 폴백에서도 100% 거절 — 제목 겹침 0
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_lyrics_translation_cache()

    async def cherish_only(url, params):
        params = dict(params or {})
        if url == web_dashboard.LYRICS_API_GET_URL:
            return None
        track = str(params.get("track_name") or "")
        q = str(params.get("q") or "")
        if track.lower() == "arrest you":
            return [{
                "trackName": "Cherish (My Love)", "artistName": "ILLIT", "duration": 182.0,
                "syncedLyrics": "[00:01.00] wrong", "plainLyrics": "wrong",
            }]
        if "체포하겠어" in (track + " " + q):
            return []
        return []

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", cherish_only)
    rejected = asyncio.run(
        web_dashboard.fetch_lyrics("아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "웅키", 182)
    )
    assert rejected["found"] is False

    # 3) 길이가 ±6초를 벗어난 영문 후보도 거절 (182초 ↔ 190초)
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_lyrics_translation_cache()

    async def far_duration(url, params):
        params = dict(params or {})
        if url == web_dashboard.LYRICS_API_GET_URL:
            return None
        track = str(params.get("track_name") or "")
        q = str(params.get("q") or "")
        if track.lower() == "arrest you":
            return [{
                "trackName": "You’re Under Arrest", "artistName": "ILLIT", "duration": 190.0,
                "syncedLyrics": "[00:01.00] far", "plainLyrics": "far",
            }]
        if "체포하겠어" in (track + " " + q):
            return []
        return []

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", far_duration)
    far_rejected = asyncio.run(
        web_dashboard.fetch_lyrics("아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "웅키", 182)
    )
    assert far_rejected["found"] is False

    # 4) 곡명 괄호에 영문 별칭이 이미 있으면 번역하지 않는다
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_lyrics_translation_cache()
    translate_calls.clear()

    async def empty_lrclib(url, params):
        return [] if url == web_dashboard.LYRICS_API_SEARCH_URL else None

    monkeypatch.setattr(web_dashboard, "_lrclib_get_json", empty_lrclib)
    no_alias = asyncio.run(
        web_dashboard.fetch_lyrics("아일릿(ILLIT) - 체포하겠어 (You're Under Arrest)", "웅키", 182)
    )
    assert no_alias["found"] is False
    assert translate_calls == []

    # 5) 곡명 번역 실패(네트워크 오류)에도 예외 없이 못 찾음으로 끝난다
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_lyrics_translation_cache()

    async def dead_translate(url, params=None, timeout_seconds=5.0):
        translate_calls.append(dict(params or {}))
        return None

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", dead_translate)
    dead = asyncio.run(
        web_dashboard.fetch_lyrics("아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "웅키", 182)
    )
    assert dead["ok"] is True and dead["found"] is False
    assert len(translate_calls) == 1
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_lyrics_translation_cache()


def test_dashboard_16_5_lyrics_empty_and_status_center_below_header_css():
    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")

        # 1) 헤더는 카드 맨 위 한 줄 고정 (flex: 0 0 auto; width: 100%;)
        head_rule = _css_rule(page, ".lyrics-head")
        assert "flex: 0 0 auto;" in head_rule
        assert "width: 100%;" in head_rule
        assert "margin-bottom: 2px;" in head_rule

        # 2) 빈 가사 · 불러오는 중 문구는 헤더 아래 남은 영역을 채워 가운데 정렬
        empty_rule = page.split("\n.lyrics-status, .lyrics-empty {\n", 1)[1].split("}", 1)[0]
        assert "flex: 1 1 auto;" in empty_rule
        assert "display: flex;" in empty_rule
        assert "align-items: center;" in empty_rule
        assert "justify-content: center;" in empty_rule
        assert "width: 100%;" in empty_rule
        assert "margin: 0;" in empty_rule
        assert "text-align: center;" in empty_rule
        # 숨김 규칙이 display:flex 보다 우선하도록 !important 유지
        assert ".lyrics-status[hidden], .lyrics-empty[hidden], .lyrics-list[hidden], .lyrics-plain[hidden] { display: none !important; }" in page

        # 3) HTML 구조 — lyrics-status / lyrics-empty 는 lyrics-head 밖의 별도 형제 요소
        head_start = page.index('<div class="card-head lyrics-head">')
        status_start = page.index('<p class="lyrics-status" id="lyrics-status"', head_start)
        head_html = page[head_start:status_start]
        assert head_html.count("<div") == head_html.count("</div>")
        assert page.index('<p class="lyrics-empty" id="lyrics-empty"', status_start) > page.index(
            '<div class="lyrics-plain" id="lyrics-plain"', status_start
        )

        # 4) 가사 카드 자체는 세로 flex 배치 그대로
        card_rule = _css_rule(page, ".lyrics-card")
        assert "display: flex;" in card_rule and "flex-direction: column;" in card_rule


# ---------------------------------------------------------------------------
# Bot UI 16.6 — 썸네일 same-origin 프록시(/api/thumb) · 전체화면 가사 블러 복구 · 저사양 안내
#               · YouTube 수동 자막(CC) 가사 소스 · 사람 한국어 번역 · 뒤집힌 곡명-아티스트 제목
#               · 제미나이 기본 모델 gemini-3.8-flash
# ---------------------------------------------------------------------------
def test_thumb_proxy_16_6_ssrf_guard_cache_and_content_type(tmp_path, monkeypatch):
    web_dashboard.clear_thumb_proxy_cache()

    # 1) 허용 목록 검증 — https + 허용된 썸네일 호스트만
    allowed_url = "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    assert web_dashboard.validate_thumb_proxy_url(allowed_url) == allowed_url
    assert web_dashboard.validate_thumb_proxy_url("https://img.youtube.com/vi/abc/hq.jpg")
    assert web_dashboard.validate_thumb_proxy_url("https://i9.ytimg.com/vi/abc/hq.jpg")
    assert web_dashboard.validate_thumb_proxy_url("https://lh3.googleusercontent.com/abc")
    assert web_dashboard.validate_thumb_proxy_url("https://yt3.ggpht.com/abc")
    for bad in (
        "http://i.ytimg.com/vi/abc/hq.jpg",            # https 아님
        "https://evil.example.com/x.jpg",              # 다른 호스트
        "https://i.ytimg.com.evil.example/x.jpg",      # 접미사 호스트
        "https://evil.com/i.ytimg.com/x.jpg",
        "https://i.ytimg.com:8443/x.jpg",              # 443 외 포트
        "https://user:pass@i.ytimg.com/x.jpg",         # 사용자 정보
        "https://127.0.0.1/x.jpg",
        "https://[::1]/x.jpg",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://i.ytimg.com/" + "a" * 3000,           # 길이 상한
        "",
        None,
    ):
        assert web_dashboard.validate_thumb_proxy_url(bad) is None, bad

    # Content-Type 검증 — image/… 만 허용
    assert web_dashboard.is_allowed_thumb_content_type("image/jpeg") is True
    assert web_dashboard.is_allowed_thumb_content_type("image/png; charset=binary") is True
    assert web_dashboard.is_allowed_thumb_content_type("image/webp") is True
    assert web_dashboard.is_allowed_thumb_content_type("text/html") is False
    assert web_dashboard.is_allowed_thumb_content_type("application/json") is False
    assert web_dashboard.is_allowed_thumb_content_type("") is False

    # 2) 업스트림 모의 — 허용 URL 만 이미지, html URL 은 비이미지
    calls = []

    async def fake_fetch(url):
        calls.append(url)
        if url == allowed_url:
            return "image/jpeg", b"\xff\xd8\xff\xe0FAKEJPEG"
        if url == "https://img.youtube.com/vi/html/hq.jpg":
            return "text/html", b"<html>not an image</html>"
        return None

    monkeypatch.setattr(web_dashboard, "_thumb_proxy_fetch_bytes", fake_fetch)
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # 허용된 i.ytimg.com — 200 · 이미지 바이트 · 6시간 Cache-Control · same-origin 헤더
        r1 = await client.get("/api/thumb", params={"url": allowed_url})
        assert r1.status == 200
        assert (await r1.read()) == b"\xff\xd8\xff\xe0FAKEJPEG"
        assert r1.headers["Content-Type"].startswith("image/jpeg")
        assert r1.headers["Cache-Control"] == "public, max-age=21600"
        assert r1.headers["Cross-Origin-Resource-Policy"] == "same-origin"
        # 두 번째 요청은 업스트림을 다시 부르지 않고 메모리 캐시에서 바로 준다
        r2 = await client.get("/api/thumb", params={"url": allowed_url})
        assert r2.status == 200 and (await r2.read()) == b"\xff\xd8\xff\xe0FAKEJPEG"
        assert calls == [allowed_url]
        assert web_dashboard.thumb_proxy_cache_size() == 1
        # SSRF — 허용되지 않은 호스트 · http · 내부 주소는 400
        for bad in (
            "https://evil.example.com/x.jpg",
            "http://i.ytimg.com/vi/abc/hq.jpg",
            "https://127.0.0.1/secret",
            "https://i.ytimg.com.evil.example/x.jpg",
        ):
            rb = await client.get("/api/thumb", params={"url": bad})
            assert rb.status == 400, bad
            body = await rb.json()
            assert body["ok"] is False
        rb_missing = await client.get("/api/thumb")
        assert rb_missing.status == 400
        # 비이미지 Content-Type 은 거부(502) — 캐시에 남지 않는다
        rn = await client.get("/api/thumb", params={"url": "https://img.youtube.com/vi/html/hq.jpg"})
        assert rn.status == 502
        assert web_dashboard.thumb_proxy_cache_size() == 1
        # 업스트림 실패(네트워크 · 404)도 502
        rf = await client.get("/api/thumb", params={"url": "https://i9.ytimg.com/vi/missing/hq.jpg"})
        assert rf.status == 502

    run_with_client(server, scenario)
    web_dashboard.clear_thumb_proxy_cache()
    assert web_dashboard.thumb_proxy_cache_size() == 0


def test_thumb_proxy_cache_lru_and_ttl_bounds():
    cache = web_dashboard.ThumbProxyCache(max_entries=3)
    cache.put("a", "image/jpeg", b"a", now=100.0)
    cache.put("b", "image/jpeg", b"b", now=100.0)
    cache.put("c", "image/jpeg", b"c", now=100.0)
    assert cache.get("a", now=101.0)["body"] == b"a"   # a 를 꺼내 최근 사용으로
    cache.put("d", "image/jpeg", b"d", now=102.0)      # 가장 오래 안 쓴 b 가 밀려난다
    assert cache.get("b", now=103.0) is None
    assert cache.get("a", now=103.0)["body"] == b"a"
    assert cache.get("d", now=103.0)["body"] == b"d"
    # 6시간 TTL 이 지나면 만료
    assert cache.get("a", now=100.0 + web_dashboard.THUMB_PROXY_CACHE_TTL_SECONDS + 1) is None
    assert web_dashboard.THUMB_PROXY_CACHE_CONTROL == "public, max-age=21600"
    assert web_dashboard.THUMB_PROXY_CACHE_MAX_ENTRIES == 32


def test_dashboard_16_6_thumb_proxy_routing_fallback_and_lite_hint_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")

    # 1) 정적 검사 — same-origin 프록시 라우팅 · 저사양 안내 요소/CSS
    assert 'var THUMB_PROXY_HOSTS = {' in page
    assert '"i.ytimg.com": 1, "img.youtube.com": 1, "i9.ytimg.com": 1,' in page
    assert '"lh3.googleusercontent.com": 1, "yt3.ggpht.com": 1' in page
    assert 'function isThumbProxyAllowedUrl(url) {' in page
    assert 'return "/api/thumb?url=" + encodeURIComponent(String(url || ""));' in page
    assert 'if (isThumbProxyAllowedUrl(raw)) { list.push(thumbProxyUrl(raw)); }' in page
    assert page.count("var sources = thumbProxySources(url);") == 2   # renderAmbientBitmap · renderLyricsFsBitmap
    assert page.count("if (sourceIndex < sources.length) { trySource(); return; }") == 2   # 프록시 실패 → 원본 직접 주소 폴백
    # Bot UI 17.0: 저사양 lite 안내 문구·함수는 통째로 제거됐다
    assert 'id="lyrics-fs-lite-hint"' not in page
    assert ".lyrics-bg-pop-hint" not in page
    assert "function updateLyricsFsLiteHint() {" not in page

    thumb = "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    payload = _lyrics_playing_status_payload(position=1.2)
    payload["player"]["current"]["thumbnail"] = thumb
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    assert ctx.eval("!document.getElementById('lyrics-fs-lite-hint')") is True   # Bot UI 17.0: lite 안내 요소 자체가 없다

    ctx.eval(
        "(function () {"
        "  window.__imgSrcs = [];"
        "  window.__failProxy = false;"
        "  window.__objURLs = { created: [], revoked: [] };"
        "  URL.createObjectURL = function (blob) { var u = 'blob:thumb-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };"
        "  URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };"
        "  var RecImage = function () { var self = this; self.onload = null; self.onerror = null;"
        "    self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';"
        "    Object.defineProperty(self, 'src', { get: function () { return self._src; },"
        "      set: function (v) { self._src = v; window.__imgSrcs.push(String(v));"
        "        if (window.__failProxy && String(v).indexOf('/api/thumb') === 0) { if (typeof self.onerror === 'function') { self.onerror(); } }"
        "        else if (typeof self.onload === 'function') { self.onload(); } } }); };"
        "  globalThis.Image = RecImage; window.Image = RecImage;"
        "})();"
    )

    def _poll_new_track(title, thumbnail):
        new_payload = _lyrics_playing_status_payload(title=title, position=0.5)
        new_payload["player"]["current"]["thumbnail"] = thumbnail
        ctx.eval("__setMock('/api/status', " + json.dumps(new_payload, ensure_ascii=False) + ");")
        ctx.eval(
            "for (var __i = 0; __i < window.__timers.list.length; __i++) {"
            "  var __t = window.__timers.list[__i];"
            "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }"
            "}"
        )
        _lyrics_run_pending(ctx)

    # 2) YouTube 썸네일 — renderAmbientBitmap 이 /api/thumb?url=... 를 먼저 요청해 블러 비트맵을 굽는다
    new_thumb = "https://i.ytimg.com/vi/NEWVID12345/hq.jpg"
    resolved = "https://i.ytimg.com/vi/NEWVID12345/maxresdefault.jpg"
    proxy_src = "/api/thumb?url=" + urllib.parse.quote(resolved, safe="")
    _poll_new_track("새 곡", new_thumb)
    srcs = json.loads(ctx.eval("JSON.stringify(window.__imgSrcs)"))
    assert resolved in srcs                      # resolveAmbientThumb 프로브(HD 확인)
    assert proxy_src in srcs                     # renderAmbientBitmap 이 프록시로 먼저 요청
    assert ctx.eval("String(__el('ambient-a').style.backgroundImage)").find("blob:thumb-") >= 0
    assert ctx.eval("String(__el('ambient-b').style.backgroundImage)").find("blob:thumb-") < 0

    # 3) 전체화면 가사 — renderLyricsFsBitmap 도 /api/thumb 로 먼저 굽고 전용 레이어에 깐다
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True
    assert ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)").find("blob:thumb-") >= 0
    srcs = json.loads(ctx.eval("JSON.stringify(window.__imgSrcs)"))
    assert srcs.count(proxy_src) >= 2            # ambient + 전체화면 가사 둘 다 프록시 사용

    # 4) 프록시 실패 → 원래 외부 주소(i.ytimg.com)로 폴백해도 블러·가사 배경이 정상으로 굽힌다
    ctx.eval("window.__failProxy = true;")
    fallback_thumb = "https://i.ytimg.com/vi/FALLBACK1234/hq.jpg"
    fallback_resolved = "https://i.ytimg.com/vi/FALLBACK1234/maxresdefault.jpg"
    fallback_proxy = "/api/thumb?url=" + urllib.parse.quote(fallback_resolved, safe="")
    _poll_new_track("폴백곡", fallback_thumb)
    srcs = json.loads(ctx.eval("JSON.stringify(window.__imgSrcs)"))
    idx_proxy = srcs.index(fallback_proxy)
    assert srcs[idx_proxy + 1] == fallback_resolved   # 프록시 onerror → 원본 직접 주소로 이어서 시도
    assert ctx.eval("String(__el('ambient-a').style.backgroundImage)").find("blob:thumb-") >= 0 or ctx.eval("String(__el('ambient-b').style.backgroundImage)").find("blob:thumb-") >= 0

    # 5) 허용되지 않은 호스트(example.com)는 프록시를 거치지 않고 원본 주소를 바로 쓴다
    ctx.eval("window.__failProxy = false;")
    ctx.eval("window.__imgSrcs = [];")
    _poll_new_track("외부 아트", "https://example.com/art9.jpg")
    srcs = [s for s in json.loads(ctx.eval("JSON.stringify(window.__imgSrcs)")) if not s.startswith("blob:")]
    assert srcs == ["https://example.com/art9.jpg"] * len(srcs) and srcs
    assert all("/api/thumb" not in s for s in srcs)

    # 6) Bot UI 17.0: 저사양 lite 모드·안내 문구 제거 — botui_perf_mode=lite 저장값은 무시되고
    #    리퀴드 글래스 끄기(html[data-glass="off"])에서도 가사 배경 진하기 스크림 알파가 그대로 즉시 반영된다
    assert 'id="lyrics-fs-lite-hint"' not in page
    assert "저사양 모드에서는 블러가 꺼져 있어요" not in page
    ctx_lite, errors_lite = _run_dashboard_boot_in_quickjs(
        page, local_storage={"botui_perf_mode": "lite", "botui_glass_enabled": "0"}, mock_responses=mock, inner_width=1400
    )
    assert errors_lite == [], f"glass-off boot threw: {errors_lite}"
    assert ctx_lite.eval("document.documentElement.getAttribute('data-perf')") is None
    assert ctx_lite.eval("document.documentElement.getAttribute('data-glass')") == "off"
    ctx_lite.eval("__el('lyrics-fullscreen-btn').click()")
    ctx_lite.eval("__el('lyrics-fs-bg-btn').click()")
    assert ctx_lite.eval("__el('lyrics-bg-pop').hidden") is False
    ctx_lite.eval("var __d = __el('lyrics-fs-dim-slider'); __d.value = '100'; __d.dispatchEvent({ type: 'input' });")
    assert ctx_lite.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "0.00"
    assert ctx_lite.eval("__text('lyrics-fs-dim-value')") == "100%"
    ctx_lite.eval("var __d = __el('lyrics-fs-dim-slider'); __d.value = '0'; __d.dispatchEvent({ type: 'input' });")
    assert ctx_lite.eval("document.documentElement.style.getPropertyValue('--lyrics-bg-dim')") == "1.00"
    assert ctx_lite.eval("__text('lyrics-fs-dim-value')") == "0%"


def test_youtube_cc_16_6_priority_title_detection():
    for title in (
        "아일릿 - 체포하겠어 (커버)",
        "YOASOBI - アイドル (Cover)",
        "【歌ってみた】残酷な天使のテーゼ",
        "신곡 라이브",
        "NewJeans Ditto MV",
        "IU - 밤편지 (가사)",
        "Someone - Song (Lyrics)",
        "Acoustic ver. of Song",
        "Remix version",
        "불러보았다",
        "3D audio test",
        "신의 뜻대로 (神のまにまに) - 레루리리 한국어 (가사/발음/해석) 블러 MV",
    ):
        assert web_dashboard.is_youtube_cc_priority_title(title) is True, title
    for title in (
        "ILLIT - Cherish (Official Audio)",
        "IU - Love wins all",
        "Taylor Swift - Delicate",
        "aespa - Whiplash",
        "discover the light",
        "deliver me",
        "",
        None,
    ):
        assert web_dashboard.is_youtube_cc_priority_title(title) is False, title


def test_youtube_cc_16_6_caption_parsing_vtt_json3_srt_and_pairing():
    # 1) WebVTT — <c> · <00:00:01.000> 태그 제거 · HTML 엔티티 · 자막 제작 크레딧 제거 · 겹치는 중복 큐 합치기
    vtt_ja = """WEBVTT
Kind: captions
Language: ja

00:00:01.000 --> 00:00:03.500 align:start position:0%
<00:00:01.000><c>君のことが</c><00:00:01.500><c>好きだよ</c>

00:00:03.500 --> 00:00:06.000
<c>今日も</c> &amp; <c>明日も</c>

00:00:03.800 --> 00:00:05.500
今日も &amp; 明日も

00:00:07.000 --> 00:00:08.000
자막 제작: 테스트

00:00:09.000 --> 00:00:10.000
♪♪
"""
    original = web_dashboard.parse_youtube_captions(vtt_ja, "vtt")
    assert original == [
        {"start": 1.0, "end": 3.5, "text": "君のことが好きだよ"},
        {"start": 3.5, "end": 6.0, "text": "今日も & 明日も"},
    ]

    # 2) JSON3 — segs 합치기 · 크레딧 줄 무시 · segs 없는 이벤트 무시
    json3 = {
        "events": [
            {"tStartMs": 0, "dDurationMs": 1500, "segs": [{"utf8": "자막 제작: 홍길동"}, {"utf8": "\n"}]},
            {"tStartMs": 1000, "dDurationMs": 2000, "segs": [{"utf8": "君のことが"}, {"utf8": "好きだよ\n"}]},
            {"tStartMs": 3000, "dDurationMs": 2500, "segs": [{"utf8": "今日も明日も"}]},
            {"tStartMs": 5500, "dDurationMs": 1000},
        ]
    }
    parsed_json3 = web_dashboard.parse_youtube_captions(json.dumps(json3, ensure_ascii=False), "json3")
    assert parsed_json3 == [
        {"start": 1.0, "end": 3.0, "text": "君のことが好きだよ"},
        {"start": 3.0, "end": 5.5, "text": "今日も明日も"},
    ]

    # 3) SRT — 쉼표 소수점 타임스탬프 · <b> 태그 제거 · 연속 중복 큐 합치기
    srt = """1
00:00:01,000 --> 00:00:04,000
<b>첫 줄</b>

2
00:00:05,500 --> 00:00:08,000
둘째 줄

3
00:00:05,600 --> 00:00:08,500
둘째 줄
"""
    parsed_srt = web_dashboard.parse_youtube_captions(srt, "srt")
    assert parsed_srt == [
        {"start": 1.0, "end": 4.0, "text": "첫 줄"},
        {"start": 5.5, "end": 8.5, "text": "둘째 줄"},
    ]

    # 4) ja 원문 + ko 사람 번역 짝짓기 — 시간 겹침으로 1:1 매칭, 원문 줄 아래 tr
    vtt_ko = """WEBVTT

00:00:01.100 --> 00:00:03.400
너를 좋아해

00:00:03.600 --> 00:00:05.900
오늘도 그리고 내일도
"""
    korean = web_dashboard.parse_youtube_captions(vtt_ko, "vtt")
    lines = web_dashboard.pair_youtube_captions(original, korean)
    assert lines == [
        {"time": 1.0, "text": "君のことが好きだよ", "tr": "너를 좋아해"},
        {"time": 3.5, "text": "今日も & 明日も", "tr": "오늘도 그리고 내일도"},
    ]

    # 5) build_youtube_cc_payload — 원문+ko / ko 만 / 원문만
    paired = web_dashboard.build_youtube_cc_payload(original, korean, original_lang="ja", ko_lang="ko", duration=200)
    assert paired["found"] is True and paired["synced"] is True and paired["source"] == "youtube-cc"
    assert paired["translation_provider"] == "youtube-cc" and paired["translated"] is True
    assert paired["target_lang"] == "ko" and paired["detected_lang"] == "ja"
    assert paired["lines"][0]["tr"] == "너를 좋아해"
    assert paired["plain"] == "君のことが好きだよ\n今日も & 明日も"

    ko_only = web_dashboard.build_youtube_cc_payload([], korean, ko_lang="ko")
    assert ko_only["found"] is True and ko_only["source"] == "youtube-cc"
    assert ko_only["detected_lang"] == "ko" and "translation_provider" not in ko_only
    assert ko_only["lines"][0] == {"time": 1.1, "text": "너를 좋아해"}

    ja_only = web_dashboard.build_youtube_cc_payload(original, [], original_lang="ja")
    assert ja_only["found"] is True and ja_only["source"] == "youtube-cc"
    assert "translation_provider" not in ja_only and "tr" not in ja_only["lines"][0]
    assert ja_only["detected_lang"] == "ja"

    # 6) 언어 선택 — ko + ja 동시 선택 · ko 만 · ja 만 · live_chat 제외
    subs = {
        "ko": [{"url": "https://example.test/ko", "ext": "vtt"}],
        "ja": [{"url": "https://example.test/ja", "ext": "json3"}],
        "en": [{"url": "https://example.test/en", "ext": "vtt"}],
    }
    assert web_dashboard._yt_cc_select_languages(subs) == {"ko": "ko", "original": "ja"}
    assert web_dashboard._yt_cc_select_languages({"ko": subs["ko"]}) == {"ko": "ko", "original": ""}
    assert web_dashboard._yt_cc_select_languages({"en": subs["en"]}) == {"ko": "", "original": "en"}
    # 원문은 ja 우선, 없으면 en
    assert web_dashboard._yt_cc_select_languages({"en": subs["en"], "ko": subs["ko"]}) == {"ko": "ko", "original": "en"}


def test_youtube_cc_16_6_priority_selection_fallback_alt_and_api(tmp_path, monkeypatch):
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    title = "아일릿(ILLIT) - 체포하겠어 (커버)"
    vid = "dQw4w9WgXcQ"
    vtt_ja = """WEBVTT

00:00:01.000 --> 00:00:03.500
君のことが好きだよ

00:00:03.500 --> 00:00:06.000
今日も明日も
"""
    vtt_ko = """WEBVTT

00:00:01.100 --> 00:00:03.400
너를 좋아해

00:00:03.600 --> 00:00:05.900
오늘도 그리고 내일도
"""
    ja_url = "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=ja"
    ko_url = "https://www.youtube.com/api/timedtext?v=dQw4w9WgXcQ&lang=ko"
    probes = []
    piped_calls = []

    def fake_probe(video_id):
        probes.append(video_id)
        return {"ja": {"url": ja_url, "ext": "vtt"}, "ko": {"url": ko_url, "ext": "vtt"}}

    # Bot UI 16.9: fetch_lyrics 는 모든 유튜브 영상에서 Piped 수동 자막을 LRCLIB · NetEase · QQ 와 병렬로 먼저 확인한다
    async def fake_piped_probe(video_id):
        piped_calls.append(video_id)
        return {"ja": {"url": ja_url, "ext": "vtt"}, "ko": {"url": ko_url, "ext": "vtt"}}

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", fake_piped_probe)

    async def fake_get_text(url):
        return vtt_ja if url == ja_url else vtt_ko

    lookup_calls = []

    async def fake_lrclib(track, artist, duration):
        lookup_calls.append((track, artist))
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 200.0,
            "lines": [{"time": 1.0, "text": "LRCLIB 가사"}], "plain": "LRCLIB 가사",
        }

    async def fake_netease(track, artist, duration):
        return web_dashboard._empty_lyrics_result("netease")

    async def fake_qq(track, artist, duration):
        return web_dashboard._empty_lyrics_result("qq")

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", fake_probe)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_qq)

    # 1) 커버 영상 + 수동 자막(ja+ko) → LRCLIB 보다 먼저 youtube-cc 선택, 원문 아래 사람 한국어 번역
    result = asyncio.run(web_dashboard.fetch_lyrics(title, "웅키", 200, video_id=vid))
    assert result["found"] is True and result["source"] == "youtube-cc"
    assert result["lines"][0] == {"time": 1.0, "text": "君のことが好きだよ", "tr": "너를 좋아해"}
    assert result["lines"][1]["tr"] == "오늘도 그리고 내일도"
    assert result["translation_provider"] == "youtube-cc" and result["translated"] is True
    assert piped_calls == [vid]
    assert probes == []   # Piped 가 찾았으니 yt-dlp 는 부르지 않는다

    # 2) translate=1 로 번역을 붙여도 사람 번역을 기계 번역으로 덮어쓰지 않는다
    translate_calls = []

    async def fake_translate_get(*args, **kwargs):
        translate_calls.append(1)
        return [[["기계 번역", "", None, None, 10]], None, "ja"]

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_translate_get)
    attached = asyncio.run(web_dashboard.attach_lyrics_translation(web_dashboard._copy_lyrics_payload(result)))
    assert attached["translation_provider"] == "youtube-cc"
    assert attached["lines"][0]["tr"] == "너를 좋아해"
    assert translate_calls == []

    # 3) 영상 ID별 LRU 캐시 — 같은 영상은 다시 자막 프로브를 부르지 않는다 (Piped 가 비면 yt-dlp 폴백 경로)
    web_dashboard.clear_youtube_cc_cache()
    probes.clear()
    piped_calls.clear()

    async def empty_piped_probe(video_id):
        piped_calls.append(video_id)
        return {}

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", empty_piped_probe)
    first = asyncio.run(web_dashboard.fetch_youtube_cc_lyrics(vid, duration=200))
    second = asyncio.run(web_dashboard.fetch_youtube_cc_lyrics(vid, duration=200))
    assert first["found"] and second["found"]
    assert first["lines"][0]["tr"] == "너를 좋아해"
    assert probes == [vid]
    assert piped_calls == [vid]
    assert web_dashboard.youtube_cc_cache_size() == 1

    # 4) 자막이 없으면(수동 자막 0) 조용히 LRCLIB · NetEase · QQ 로 폴백한다 — Bot UI 17.1: Piped 가 비면 즉시 yt-dlp 폴백을 시도하고(여기서는 바로 빈 결과) 일반 가사를 돌려준다
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    probes.clear()
    piped_calls.clear()
    lookup_calls.clear()
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", lambda video_id: (probes.append(video_id) or {}))
    fallback = asyncio.run(web_dashboard.fetch_lyrics(title, "웅키", 200, video_id=vid))
    assert fallback["found"] is True and fallback["source"] == "lrclib"
    assert piped_calls == [vid]
    assert probes == [vid]   # Bot UI 17.1: Piped 가 비면 fetch_lyrics 가 즉시 yt-dlp 수동 자막 폴백을 시도한다
    assert lookup_calls, "자막이 없으면 기존 LRCLIB 검색을 시도해야 해요"

    # 5) 커버 제목이 아니어도 '다른 가사'(alt=N) 후보에는 YouTube 자막이 포함된다 — 모든 유튜브 영상
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    probes.clear()
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", fake_piped_probe)
    ranked = asyncio.run(web_dashboard._lookup_all_lyrics_candidates([("Cherish", "ILLIT")], 200, video_id=vid))
    assert [c["source"] for c in ranked][0] == "youtube-cc"
    assert "lrclib" in [c["source"] for c in ranked]
    first_alt = asyncio.run(
        web_dashboard.fetch_lyrics("ILLIT - Cherish (Official Audio)", "ILLIT", 200, alt=0, video_id=vid)
    )
    assert first_alt["source"] == "youtube-cc" and first_alt["candidate_count"] >= 2
    assert first_alt["candidate_index"] == 0

    # 6) HTTP API — GET /api/lyrics?video_id=...&translate=1 이 YouTube 자막 + 사람 번역을 돌려준다
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    probes.clear()
    translate_calls.clear()
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.get("/api/lyrics", params={
            "title": title, "artist": "웅키", "duration": "200", "video_id": vid, "translate": "1",
        })
        assert resp.status == 200
        body = await resp.json()
        assert body["found"] is True and body["source"] == "youtube-cc"
        assert body["lines"][0]["tr"] == "너를 좋아해"
        assert body["translation_provider"] == "youtube-cc"
        assert translate_calls == []

    run_with_client(server, scenario)
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_16_6_swapped_artist_song_title_prioritizes_japanese_original():
    # 라이브 스크린샷 제목: `신의 뜻대로 (神のまにまに) - 레루리리 한국어 (가사/발음/해석) 블러 MV` (업로더 우타이노)
    title = "신의 뜻대로 (神のまにまに) - 레루리리 한국어 (가사/발음/해석) 블러 MV"
    assert web_dashboard._lyrics_strip_trailing_noise_tokens("레루리리 한국어 블러 MV") == "레루리리"
    assert web_dashboard._lyrics_strip_trailing_noise_tokens("Song Full HD 4K") == "Song"
    assert web_dashboard._lyrics_artist_song_is_swapped("신의 뜻대로 (神のまにまに)", "레루리리 한국어 블러 MV") is True
    assert web_dashboard._lyrics_artist_song_is_swapped("아일릿(ILLIT)", "체포하겠어") is False
    assert web_dashboard._lyrics_artist_song_is_swapped("ILLIT", "Cherish (My Love)") is False

    cands = web_dashboard.build_lyrics_query_candidates(title, "우타이노")
    assert cands[0] == ("神のまにまに", "레루리리")
    assert cands[1] == ("神のまにまに", "")
    assert ("신의 뜻대로", "레루리리") in cands
    # 뒤집힌 읽기(레루리리 한국어 블러 MV 가 곡명)가 아니라 神のまにまに 가 먼저다
    assert cands.index(("神のまにまに", "레루리리")) < cands.index(("레루리리", "신의 뜻대로 (神のまにまに)"))
    assert all("블러" not in t for t, _ in cands[:3])

    # 일반 `아티스트 - 곡명` 제목은 그대로 — 곡명이 먼저 오고 아티스트 이름은 제목 후보가 되지 않는다
    normal = web_dashboard.build_lyrics_query_candidates("아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)", "웅키")
    assert normal[0] == ("체포하겠어", "아일릿(ILLIT)")
    assert all(t == "체포하겠어" for t, _ in normal)


def test_gemini_default_model_16_6_is_gemini_3_8_flash():
    # Google 이 gemini-2.0-flash 에 HTTP 404 (no longer available) 를 돌려줘 기본 모델을 교체
    assert web_dashboard.LYRICS_TRANSLATE_GEMINI_DEFAULT_MODEL == "gemini-3.8-flash"
    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    assert "GEMINI_MODEL=gemini-3.8-flash" in env_example
    assert "gemini-2.0-flash" not in env_example
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "gemini-3.8-flash" in readme
    cfg = web_dashboard.resolve_lyrics_translate_config({"GEMINI_API_KEY": "k"})
    assert cfg["gemini_model"] == "gemini-3.8-flash"
    assert "gemini:gemini-3.8-flash" in web_dashboard.lyrics_translate_provider_tag({"GEMINI_API_KEY": "k"})


# ---------------------------------------------------------------------------
# Bot UI 16.8 — CSP blob: · 블러 0~100% 매끄러운 곡선 · 드래그 중 깜빡임 제거
#               · 전체화면 가사 배경 = 대시보드 파이프라인 · 모바일 팝오버 위치
#               · YouTube 자막 BCP-47 · XML · 중복 큐 · video_id 주소 모양
#               · Gemini 번역 파서 · 말투 통일 · 로딩 중 이전 요청 취소
# ---------------------------------------------------------------------------
def test_bot_ui_16_7_csp_allows_blob_images_on_page_and_api(tmp_path):
    csp = web_dashboard.SECURITY_HEADERS["Content-Security-Policy"]
    assert "img-src 'self' data: blob: https:;" in csp
    img_directive = csp.split("img-src", 1)[1].split(";", 1)[0]
    assert "blob:" in img_directive
    assert "data:" in img_directive and "https:" in img_directive

    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        for path in ("/", "/api/status", "/api/lyrics?title=%EA%B3%A1"):
            resp = await client.get(path)
            assert resp.status == 200, path
            assert "img-src 'self' data: blob: https:;" in resp.headers["Content-Security-Policy"], path

    run_with_client(server, scenario)


def test_bot_ui_16_7_dashboard_slider_drag_keeps_active_layer_until_bitmap_decodes_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    idle = _smoke_status_payload("Bot UI 17.0")
    mock = {
        "/api/status": idle,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"

    # 디코드 시점을 테스트가 직접 정하는 Image 스텁 — 실제 브라우저의 비동기 디코드를 흉내 낸다
    ctx.eval(
        "(function () {\n"
        "  window.__objURLs = { created: [], revoked: [] };\n"
        "  URL.createObjectURL = function (blob) { var u = 'blob:t-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };\n"
        "  URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };\n"
        "  window.__imgs = [];\n"
        "  var CtrlImage = function () {\n"
        "    var self = this; self.onload = null; self.onerror = null; self.naturalWidth = 1280; self.naturalHeight = 720;\n"
        "    self._src = ''; self.loaded = false; window.__imgs.push(self);\n"
        "    Object.defineProperty(self, 'src', { get: function () { return self._src; },\n"
        "      set: function (v) { self._src = String(v); self.loaded = false; } });\n"
        "  };\n"
        "  CtrlImage.prototype.resolve = function () { if (this.loaded) { return; } this.loaded = true; if (typeof this.onload === 'function') { this.onload(); } };\n"
        "  CtrlImage.prototype.fail = function () { if (this.loaded) { return; } this.loaded = true; if (typeof this.onerror === 'function') { this.onerror(); } };\n"
        "  window.__resolveImages = function (skipBlob) {\n"
        "    var n = 0, imgs = window.__imgs.slice();\n"
        "    for (var i = 0; i < imgs.length; i++) {\n"
        "      var img = imgs[i];\n"
        "      if (img.loaded || typeof img.onload !== 'function') { continue; }\n"
        "      if (skipBlob && img._src.indexOf('blob:') === 0) { continue; }\n"
        "      img.resolve(); n++;\n"
        "    }\n"
        "    return n;\n"
        "  };\n"
        "  window.__pendingBlobImage = function () {\n"
        "    for (var i = 0; i < window.__imgs.length; i++) {\n"
        "      var img = window.__imgs[i];\n"
        "      if (!img.loaded && img._src.indexOf('blob:') === 0 && typeof img.onload === 'function') { return img; }\n"
        "    }\n"
        "    return null;\n"
        "  };\n"
        "  globalThis.Image = CtrlImage; window.Image = CtrlImage;\n"
        "})();\n"
    )

    payload = _lyrics_playing_status_payload(title="곡 1", position=0.5)
    payload["player"]["current"]["thumbnail"] = "https://example.com/a1.jpg"
    ctx.eval("__setMock('/api/status', " + json.dumps(payload, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)

    # 1) 첫 비트맵(blob:t-1)이 디코드까지 끝나야 활성 레이어에 자리 잡는다
    for _ in range(10):
        ctx.eval("window.__resolveImages(false);")
        _lyrics_run_pending(ctx)
        a_bg = ctx.eval("String(__el('ambient-a').style.backgroundImage)")
        b_bg = ctx.eval("String(__el('ambient-b').style.backgroundImage)")
        if "blob:t-" in a_bg or "blob:t-" in b_bg:
            break
    active_a = ctx.eval("__el('ambient-a').classList.contains('active')")
    old_layer = "ambient-a" if active_a else "ambient-b"
    other_layer = "ambient-b" if active_a else "ambient-a"
    assert ctx.eval("String(__el('" + old_layer + "').style.backgroundImage)").find("blob:t-1") >= 0
    assert ctx.eval("String(__el('" + other_layer + "').style.backgroundImage)").find("blob:") < 0

    # 2) 슬라이더를 80%로 끌어 새 비트맵을 굽기 시작해도 디코드 전까지 활성 레이어는 그대로
    ctx.eval("var __s = __el('ambient-blur-slider'); __s.value = '80'; __s.dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 150)
    assert ctx.eval("String(__el('" + old_layer + "').style.backgroundImage)").find("blob:t-1") >= 0
    assert ctx.eval("__el('" + old_layer + "').classList.contains('active')") is True
    assert len(json.loads(ctx.eval("JSON.stringify(window.__objURLs.created)"))) == 1   # 소스 이미지 대기 중

    # 3) 소스 이미지만 통과시키면 blob:t-2 가 만들어지지만 아직 디코드 전 — 여전히 이전 배경
    ctx.eval("window.__resolveImages(true);")
    _lyrics_run_pending(ctx)
    assert len(json.loads(ctx.eval("JSON.stringify(window.__objURLs.created)"))) == 2
    assert ctx.eval("String(__el('" + old_layer + "').style.backgroundImage)").find("blob:t-1") >= 0
    assert ctx.eval("__el('" + old_layer + "').classList.contains('active')") is True

    # 4) 새 blob:t-2 디코드가 끝난 뒤에야 크로스페이드 — 이전 레이어 배경은 비우지 않고 남겨 둔다
    ctx.eval("var __pb = window.__pendingBlobImage(); if (__pb) { __pb.resolve(); }")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('" + other_layer + "').classList.contains('active')") is True
    assert ctx.eval("String(__el('" + other_layer + "').style.backgroundImage)").find("blob:t-2") >= 0
    assert ctx.eval("String(__el('" + old_layer + "').style.backgroundImage)").find("blob:t-1") >= 0

    # 5) 새 비트맵 디코드가 실패하면 깨진 이미지를 적용하지 않고 원본 폴백으로 넘어간다 (활성 레이어가 빈 검정이 아님)
    ctx.eval("var __s2 = __el('ambient-blur-slider'); __s2.value = '30'; __s2.dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 150)
    ctx.eval("window.__resolveImages(true);")
    _lyrics_run_pending(ctx)
    assert ctx.eval("String(__el('" + other_layer + "').style.backgroundImage)").find("blob:t-2") >= 0   # 아직 이전 배경
    ctx.eval("var __pb2 = window.__pendingBlobImage(); if (__pb2) { __pb2.fail(); }")
    _lyrics_run_pending(ctx)
    active_now = "ambient-a" if ctx.eval("__el('ambient-a').classList.contains('active')") else "ambient-b"
    fallback_bg = ctx.eval("String(__el('" + active_now + "').style.backgroundImage)")
    assert fallback_bg != ""
    assert "https://example.com/a1.jpg" in fallback_bg or "blob:t-2" in fallback_bg
    assert "blob:t-3" not in ctx.eval("String(__el('ambient-a').style.backgroundImage)") + ctx.eval("String(__el('ambient-b').style.backgroundImage)")


def test_bot_ui_16_7_dashboard_and_lyrics_fs_share_same_smooth_blur_pipeline_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    idle = _smoke_status_payload("Bot UI 17.0")
    mock = {
        "/api/status": idle,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"

    ctx.eval(
        "(function () {\n"
        "  var origCreate = document.createElement;\n"
        "  window.__canvasSizes = []; window.__canvasFilters = [];\n"
        "  document.createElement = function (tag) {\n"
        "    var el = origCreate(tag);\n"
        "    if (String(tag).toLowerCase() === 'canvas') {\n"
        "      var fake = { tagName: 'CANVAS', width: 0, height: 0,\n"
        "        getContext: function () {\n"
        "          var size = fake.width + 'x' + fake.height;\n"
        "          return { filter: 'none', drawImage: function () { if (size !== '16x9') { window.__canvasFilters.push(this.filter); } } };\n"
        "        },\n"
        "        toBlob: function (cb) { window.__canvasSizes.push(fake.width + 'x' + fake.height); cb({ size: 1000, type: 'image/jpeg' }); },\n"
        "        toDataURL: function () { return 'data:image/jpeg;base64,AAAA'; } };\n"
        "      return fake;\n"
        "    }\n"
        "    return el;\n"
        "  };\n"
        "  window.__objURLs = { created: [], revoked: [] };\n"
        "  URL.createObjectURL = function (blob) { var u = 'blob:pipe-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push(u); return u; };\n"
        "  URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };\n"
        "  var SyncImage = function () { var self = this; self.onload = null; self.onerror = null;\n"
        "    self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';\n"
        "    Object.defineProperty(self, 'src', { get: function () { return self._src; },\n"
        "      set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } } }); };\n"
        "  globalThis.Image = SyncImage; window.Image = SyncImage;\n"
        "})();\n"
    )

    payload = _lyrics_playing_status_payload(title="파이프라인 곡", position=0.5)
    payload["player"]["current"]["thumbnail"] = "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    ctx.eval("__setMock('/api/status', " + json.dumps(payload, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)

    expected_sizes = {1: "1280x720", 10: "960x540", 28: "640x360", 50: "640x360", 100: "640x360"}
    dashboard = {}
    for pct in (1, 10, 28, 50, 100):
        ctx.eval("var __d = __el('ambient-blur-slider'); __d.value = '" + str(pct) + "'; __d.dispatchEvent({ type: 'input' });")
        _run_short_timers(ctx, 150)
        size = json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))[-1]
        filt = json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))[-1]
        assert size == expected_sizes[pct], (pct, size)
        assert filt.startswith("blur(") and filt.endswith("px) saturate(1.42)"), (pct, filt)
        dashboard[pct] = (size, filt)
        active = "ambient-a" if ctx.eval("__el('ambient-a').classList.contains('active')") else "ambient-b"
        assert "blob:pipe-" in ctx.eval("String(__el('" + active + "').style.backgroundImage)")
        assert ctx.eval("__el('" + active + "').classList.contains('is-fallback')") is False

    # 전체화면 가사 배경 — 같은 1/10/28/50/100% 에서 대시보드와 똑같은 캔버스 크기 · 필터 문자열
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    _lyrics_run_pending(ctx)
    for pct in (1, 10, 28, 50, 100):
        ctx.eval("var __lb = __el('lyrics-fs-blur-slider'); __lb.value = '" + str(pct) + "'; __lb.dispatchEvent({ type: 'input' });")
        _run_short_timers(ctx, 100)
        size = json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))[-1]
        filt = json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))[-1]
        assert (size, filt) == dashboard[pct], (pct, size, filt, dashboard[pct])
        bg = ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)")
        assert "blob:pipe-" in bg
        assert ctx.eval("__el('ambient-lyrics').classList.contains('is-ready')") is True

    # 0% — 양쪽 모두 캔버스를 건너뛰고 HD 원본을 그대로 깐다 (raw 화질 · fallback 아님)
    canvas_count = len(json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)")))
    ctx.eval("__el('lyrics-fs-blur-slider').value = '0'; __el('lyrics-fs-blur-slider').dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 100)
    assert len(json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))) == canvas_count
    assert "https://i.ytimg.com/vi/abc/maxresdefault.jpg" in ctx.eval("String(__el('ambient-lyrics').style.backgroundImage)")
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    ctx.eval("var __dz = __el('ambient-blur-slider'); __dz.value = '0'; __dz.dispatchEvent({ type: 'input' });")
    _run_short_timers(ctx, 150)
    assert len(json.loads(ctx.eval("JSON.stringify(window.__canvasSizes)"))) == canvas_count
    active = "ambient-a" if ctx.eval("__el('ambient-a').classList.contains('active')") else "ambient-b"
    assert "https://i.ytimg.com/vi/abc/maxresdefault.jpg" in ctx.eval("String(__el('" + active + "').style.backgroundImage)")
    assert ctx.eval("__el('" + active + "').classList.contains('is-fallback')") is False


def test_bot_ui_16_7_mobile_bg_popover_sits_below_header_and_stays_on_screen_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")

    # 1) CSS — 모바일·폴드에서는 헤더 두 줄(제목 + 버튼) 아래로 내리고 오른쪽 여백 · 화면 폭 제한
    assert "@media (max-width: 1024px) {" in page
    assert "top: calc(max(14px, env(safe-area-inset-top, 0px)) + 88px);" in page
    assert "right: max(12px, env(safe-area-inset-right, 0px));" in page
    assert "width: min(320px, calc(100vw - 24px));" in page
    assert "max-height: calc(100dvh - 120px); overflow-y: auto;" in page
    # 2) JS — 열 때 헤더의 실제 아래 위치(+8px)로 팝오버를 맞춘다
    assert "var rect = head.getBoundingClientRect();" in page
    assert "if (rect && rect.bottom > 0) { lyricsBgPop.style.top = Math.round(rect.bottom + 8) + \"px\"; }" in page

    payload = _lyrics_playing_status_payload(position=1.2)
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=390)
    assert errors == [], f"phone boot threw: {errors}"
    ctx.eval("__el('lyrics-fullscreen-btn').click()")
    ctx.eval("__el('lyrics-fs-head').getBoundingClientRect = function () { return { left: 12, top: 44, right: 360, bottom: 126, width: 348, height: 82, x: 12, y: 44 }; };")
    ctx.eval("__el('lyrics-fs-bg-btn').click()")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is False
    assert ctx.eval("__el('lyrics-bg-pop').style.top") == "134px"
    # 접었다 다시 열어도 다시 헤더 아래로 맞춘다
    ctx.eval("__el('lyrics-fs-bg-btn').click()")
    assert ctx.eval("__el('lyrics-bg-pop').hidden") is True
    ctx.eval("__el('lyrics-fs-head').getBoundingClientRect = function () { return { left: 12, top: 44, right: 360, bottom: 150, width: 348, height: 106, x: 12, y: 44 }; };")
    ctx.eval("__el('lyrics-fs-bg-btn').click()")
    assert ctx.eval("__el('lyrics-bg-pop').style.top") == "158px"


def test_bot_ui_16_7_youtube_cc_bcp47_xml_dedupe_pair_and_video_id_shapes(monkeypatch):
    # 1) BCP-47 지역 변형 — 대표 코드 우선 · dict 순서와 무관하게 en-US 를 en-GB 보다 먼저
    assert web_dashboard._yt_cc_find_lang({"ko-KR": [], "ja-JP": [], "en-US": []}, "ko") == "ko-KR"
    assert web_dashboard._yt_cc_find_lang({"ko-KR": [], "ja-JP": []}, "ja") == "ja-JP"
    assert web_dashboard._yt_cc_find_lang({"en-GB": [], "en-US": []}, "en") == "en-US"
    assert web_dashboard._yt_cc_find_lang({"zh-Hans": []}, "zh") == "zh-Hans"
    assert web_dashboard._yt_cc_find_lang({"ko_KR": []}, "ko") == "ko_KR"
    assert web_dashboard._yt_cc_find_lang({"fr": []}, "ja") == ""
    subs = {
        "ko-KR": [{"url": "https://example.test/ko", "ext": "vtt"}],
        "ja-JP": [{"url": "https://example.test/ja", "ext": "json3"}],
        "en-US": [{"url": "https://example.test/en", "ext": "vtt"}],
    }
    assert web_dashboard._yt_cc_select_languages(subs) == {"ko": "ko-KR", "original": "ja-JP"}
    assert web_dashboard._yt_cc_select_languages({"ko_KR": subs["ko-KR"], "en_GB": subs["en-US"]}) == {
        "ko": "ko_KR", "original": "en_GB"
    }
    assert web_dashboard._yt_cc_select_languages({"ko-KR": subs["ko-KR"], "zh-Hans": [{"url": "u", "ext": "vtt"}]}) == {
        "ko": "ko-KR", "original": "zh-Hans"
    }
    assert web_dashboard._yt_cc_select_languages({}) == {"ko": "", "original": ""}

    # 2) yt-dlp subtitles[lang] 형식 목록 — json3 > vtt > srv3 > srt > ttml
    fmts = [
        {"ext": "vtt", "url": "https://example.test/vtt"},
        {"ext": "json3", "url": "https://example.test/json3"},
        {"ext": "srv3", "url": "https://example.test/srv3"},
    ]
    assert web_dashboard._yt_cc_pick_subtitle_format({"ja": fmts}, "ja") == {
        "url": "https://example.test/json3", "ext": "json3"
    }
    assert web_dashboard._yt_cc_pick_subtitle_format({"ja": fmts[:1] + fmts[2:]}, "ja")["ext"] == "vtt"
    assert web_dashboard._yt_cc_pick_subtitle_format({"ja": [fmts[2]]}, "ja")["ext"] == "srv3"

    # 3) srv3 / TTML XML 자막 — <br/> · 엔티티 · inner span 정리, 크레딧 줄 제거
    srv3 = (
        "<transcript>"
        "<text start=\"1.5\" dur=\"2.0\">君のことが<br/>好きだよ</text>"
        "<text start=\"4.0\" dur=\"1.0\">字幕制作: 홍길동</text>"
        "<text start=\"5.0\" dur=\"2.5\">今日も &amp; 明日も</text>"
        "</transcript>"
    )
    assert web_dashboard.parse_youtube_captions(srv3, "srv3") == [
        {"start": 1.5, "end": 3.5, "text": "君のことが 好きだよ"},
        {"start": 5.0, "end": 7.5, "text": "今日も & 明日も"},
    ]
    ttml = (
        "<tt><body><div>"
        "<p t=\"1000\" d=\"2000\">안녕 <span>친구</span></p>"
        "<p begin=\"00:00:04.000\" end=\"00:00:06.000\">잘 가</p>"
        "</div></body></tt>"
    )
    assert web_dashboard.parse_youtube_captions(ttml, "ttml") == [
        {"start": 1.0, "end": 3.0, "text": "안녕 친구"},
        {"start": 4.0, "end": 6.0, "text": "잘 가"},
    ]

    # 4) JSON3 XSSI 접두사 · dDurationMs 없는 롤링 큐는 다음 큐 시작까지
    json3 = ")]}'\n" + json.dumps({
        "events": [
            {"tStartMs": 1000, "segs": [{"utf8": "첫 줄"}]},
            {"tStartMs": 3000, "dDurationMs": 1500, "segs": [{"utf8": "둘째 줄"}]},
        ]
    }, ensure_ascii=False)
    assert web_dashboard.parse_youtube_captions(json3, "json3") == [
        {"start": 1.0, "end": 3.0, "text": "첫 줄"},
        {"start": 3.0, "end": 4.5, "text": "둘째 줄"},
    ]

    # 5) 크레딧 거르기 확장 · 겹치는 같은 문장만 합치고 사이 간격이 있는 같은 후렴은 따로 둔다
    vtt = """WEBVTT

00:00:01.000 --> 00:00:03.000
Korean subtitles by: someone

00:00:03.000 --> 00:00:05.000
同じ歌詞

00:00:03.500 --> 00:00:05.500
同じ歌詞

00:00:11.000 --> 00:00:13.000
同じ歌詞

00:00:14.000 --> 00:00:15.000
♪
"""
    assert web_dashboard.parse_youtube_captions(vtt, "vtt") == [
        {"start": 3.0, "end": 5.5, "text": "同じ歌詞"},
        {"start": 11.0, "end": 13.0, "text": "同じ歌詞"},
    ]

    # 6) 원문 한 줄에 한국어 번역이 여러 큐로 나뉜 경우 공백으로 이어 붙인다
    original = [{"start": 1.0, "end": 5.0, "text": "君のことが好きだよ"}]
    korean = [
        {"start": 1.0, "end": 2.8, "text": "너를"},
        {"start": 2.9, "end": 4.9, "text": "좋아해"},
    ]
    assert web_dashboard.pair_youtube_captions(original, korean) == [
        {"time": 1.0, "text": "君のことが好きだよ", "tr": "너를 좋아해"}
    ]

    # 7) 영상 ID 추출 — 모든 유튜브 주소 모양 + serialize_track
    vid = "dQw4w9WgXcQ"
    for raw in (
        f"https://www.youtube.com/watch?v={vid}",
        f"https://www.youtube.com/watch?v={vid}&t=42s",
        f"https://youtu.be/{vid}?si=abc",
        f"https://music.youtube.com/watch?v={vid}&list=RDAMVM{vid}",
        f"https://www.youtube.com/shorts/{vid}?feature=share",
        f"https://www.youtube.com/live/{vid}?si=xyz",
        f"https://www.youtube.com/embed/{vid}",
        vid,
    ):
        assert web_dashboard.extract_youtube_video_id(raw) == vid, raw
    for bad in ("https://example.com/watch?v=" + vid, "https://www.youtube.com/watch?v=short", "", None):
        assert web_dashboard.extract_youtube_video_id(bad) == "", bad

    class FakeTrack:
        def __init__(self, **kw):
            self.title = "테스트 곡"
            self.uploader = "가수"
            self.duration = 200.0
            self.thumbnail = "https://i.ytimg.com/vi/" + vid + "/hq.jpg"
            self.is_live = False
            self.requester = "성빈"
            for k, v in kw.items():
                setattr(self, k, v)

    for url in (
        f"https://www.youtube.com/watch?v={vid}",
        f"https://youtu.be/{vid}",
        f"https://music.youtube.com/watch?v={vid}",
        f"https://www.youtube.com/shorts/{vid}",
        f"https://www.youtube.com/live/{vid}",
    ):
        assert web_dashboard.serialize_track(FakeTrack(webpage_url=url))["video_id"] == vid, url
    assert web_dashboard.serialize_track(FakeTrack(webpage_url="", original_url=f"https://youtu.be/{vid}"))["video_id"] == vid
    assert web_dashboard.serialize_track(FakeTrack(webpage_url=None, id=vid))["video_id"] == vid
    assert web_dashboard.serialize_track(FakeTrack(webpage_url="https://example.com/x", id="short"))["video_id"] is None


def test_bot_ui_16_7_youtube_cc_cache_ttl_found_6h_missing_30m(monkeypatch):
    web_dashboard.clear_youtube_cc_cache()
    web_dashboard.clear_lyrics_cache()
    vid = "dQw4w9WgXcQ"

    async def fake_piped_probe(video_id):
        return {}

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", fake_piped_probe)

    # 없음 → 30분 캐시
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", lambda video_id: {})
    missing = asyncio.run(web_dashboard.fetch_youtube_cc_lyrics(vid, duration=200))
    assert missing["found"] is False and missing["source"] == "youtube-cc"
    assert web_dashboard._YT_CC_CACHE._entries[vid][1] == web_dashboard.YT_CC_NEGATIVE_CACHE_TTL_SECONDS
    assert web_dashboard.YT_CC_NEGATIVE_CACHE_TTL_SECONDS == 30 * 60

    # 찾음 → 6시간 캐시 · 4초 타임아웃 상수
    web_dashboard.clear_youtube_cc_cache()
    vtt = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n君のことが好きだよ\n"
    monkeypatch.setattr(
        web_dashboard, "_youtube_cc_probe_subtitles",
        lambda video_id: {"ja": {"url": "https://example.test/ja.vtt", "ext": "vtt"}},
    )
    async def fake_get_text(url):
        return vtt
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    found = asyncio.run(web_dashboard.fetch_youtube_cc_lyrics(vid, duration=200))
    assert found["found"] is True and found["source"] == "youtube-cc"
    assert web_dashboard._YT_CC_CACHE._entries[vid][1] == web_dashboard.YT_CC_CACHE_TTL_SECONDS
    assert web_dashboard.YT_CC_CACHE_TTL_SECONDS == 6 * 60 * 60
    # Bot UI 17.2: Piped 2.0초 1차 · yt-dlp 14.0초 2차 폴백(커버·라이브 대기 14.5초) · 전체 18초 상한
    assert web_dashboard.YT_CC_PIPED_TIMEOUT_SECONDS == 2.0
    assert web_dashboard.YT_CC_YTDLP_TIMEOUT_SECONDS == 14.0
    assert web_dashboard.YT_CC_YTDLP_WAIT_SECONDS == 14.5
    assert web_dashboard.YT_CC_TIMEOUT_SECONDS == 18.0
    web_dashboard.clear_youtube_cc_cache()


def test_bot_ui_16_7_gemini_parser_speech_register_korean_skip_and_youtube_cc_preserved(monkeypatch):
    import asyncio as _asyncio

    _clear_lyrics_translate_env(monkeypatch)
    web_dashboard.clear_lyrics_translation_cache()

    # 1) _parse_llm_translation_text — 닫는 펜스 누락 · 앞뒤 설명 · 번호 건너뛰기 · 불릿 · 1:1 줄 수
    parse = web_dashboard._parse_llm_translation_text
    assert parse('```json\n["가", "나"]', 2) == ["가", "나"]
    assert parse('Here are the translations:\n```\n["가", "나"]\n```', 2) == ["가", "나"]
    assert parse('{"translations": ["가", "나"]}', 2) == ["가", "나"]
    assert parse("1. 가\n3. 나", 2) == ["가", "나"]
    assert parse("1、가\n2．나", 2) == ["가", "나"]
    assert parse("Sure, here you go:\n- 가\n- 나", 2) == ["가", "나"]
    assert parse("1. 가\n2. 나\n3. 다", 2) is None
    assert parse('["가"]', 2) is None
    assert parse("", 2) is None

    # 2) 말투 감지 · 통일 — 존댓말(~입니다/~해요)과 반말(~해/~한다)이 섞이면 다수 말투로 어미만 바꾼다
    assert web_dashboard.lyrics_speech_register_profile(["사랑해요", "꿈입니다", "좋아"]) == {"polite": 2, "casual": 1}
    assert web_dashboard._lyrics_line_speech_register("꿈입니다") == "polite"
    assert web_dashboard._lyrics_line_speech_register("사랑해") == "casual"
    assert web_dashboard._lyrics_line_speech_register("바다") == ""
    assert web_dashboard.harmonize_lyrics_speech_register(["사랑해요", "영원히 함께해", "꿈을 꾸지"]) == [
        "사랑해", "영원히 함께해", "꿈을 꾸지"
    ]
    assert web_dashboard.harmonize_lyrics_speech_register(["꿈입니다", "사랑해"]) == ["꿈입니다", "사랑해요"]
    assert web_dashboard.harmonize_lyrics_speech_register(["좋아요", "꿈이에요", "그대입니다"]) == [
        "좋아요", "꿈이에요", "그대입니다"
    ]
    assert web_dashboard.harmonize_lyrics_speech_register(["사랑해", "꿈이야", "마음입니다"]) == [
        "사랑해", "꿈이야", "마음이야"
    ]
    assert web_dashboard.harmonize_lyrics_speech_register(["사랑해요", "좋아요"]) == ["사랑해요", "좋아요"]   # 이미 통일

    # 3) 실제 번역 흐름 — 한국어 줄은 외부 요청에서 빼고, Gemini mixed 출력은 말투가 통일된다
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")
    web_dashboard.clear_lyrics_translation_cache()
    posts = []

    async def fake_post(url, payload, headers=None, timeout_seconds=5.0):
        posts.append((url, payload, dict(headers or {})))
        text = json.dumps(["너를 좋아합니다", "오늘도 곁에 함께해"], ensure_ascii=False)
        return {"candidates": [{"content": {"parts": [{"text": "```json\n" + text + "\n```"}]}}]}

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_post_json", fake_post)
    outcome = _asyncio.run(web_dashboard.translate_lyrics_lines(
        ["君のことが好きだよ", "사랑해", "今日もそばにいて"]
    ))
    assert outcome["ok"] is True and outcome["translated"] is True and outcome["provider"] == "gemini"
    assert len(outcome["lines"]) == 3
    assert outcome["lines"][0] == "너를 좋아합니다"
    assert outcome["lines"][1] == ""                       # 이미 한국어인 줄은 번역하지 않는다
    assert outcome["lines"][2] == "오늘도 곁에 함께해요"     # 반말 → 다수 말투(존댓말)로 어미 통일
    assert web_dashboard.lyrics_speech_register_profile([outcome["lines"][0], outcome["lines"][2]]) == {"polite": 2, "casual": 0}
    assert len(posts) == 1
    p_url, p_payload, p_headers = posts[0]
    assert p_url == "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent"
    assert p_headers.get("x-goog-api-key") == "gem-test-key"
    assert "key=" not in p_url
    prompt = p_payload["contents"][0]["parts"][0]["text"]
    assert "사랑해" not in prompt and "1. 君のことが好きだよ" in prompt and "2. 今日もそばにいて" in prompt
    system_text = p_payload["systemInstruction"]["parts"][0]["text"]
    assert "banmal" in system_text and "jondaetmal" in system_text and "Never mix" in system_text

    # 4) 사람이 만든 youtube-cc 번역은 기계 번역으로 덮어쓰지 않는다 (일부 줄에만 tr 이 있어도 그대로 보존)
    web_dashboard.clear_lyrics_translation_cache()
    posts.clear()
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    human = {
        "ok": True, "found": True, "synced": True, "source": "youtube-cc",
        "translation_provider": "youtube-cc", "translated": True, "target_lang": "ko",
        "lines": [
            {"time": 1.0, "text": "君のことが好きだよ", "tr": "너를 좋아해"},
            {"time": 3.5, "text": "今日もそばにいて"},
        ],
        "plain": "君のことが好きだよ\n今日もそばにいて",
    }
    preserved = _asyncio.run(web_dashboard.attach_lyrics_translation(web_dashboard._copy_lyrics_payload(human)))
    assert preserved["translation_provider"] == "youtube-cc"
    assert preserved["lines"][0]["tr"] == "너를 좋아해"
    assert "tr" not in preserved["lines"][1]
    assert posts == []

    # 5) source 가 달라도 이미 붙어 있는 tr 줄은 기계 번역으로 덮어쓰지 않는다
    async def fake_get(url, params=None, timeout_seconds=5.0):
        lines = str(params.get("q") or "").split("\n")
        return [[["\n".join("기계: " + line for line in lines), params.get("q"), None, None, 10]], None, params.get("sl")]
    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_get)
    web_dashboard.clear_lyrics_translation_cache()
    mixed = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [
            {"time": 1.0, "text": "It's over tonight", "tr": "오늘 밤 끝났어"},
            {"time": 2.0, "text": "We're still dancing"},
        ],
        "plain": "",
    }
    attached = _asyncio.run(web_dashboard.attach_lyrics_translation(mixed))
    assert attached["lines"][0]["tr"] == "오늘 밤 끝났어"
    assert attached["lines"][1]["tr"] == "기계: We're still dancing"
    web_dashboard.clear_lyrics_translation_cache()


def test_bot_ui_16_7_lyrics_loading_switch_aborts_old_request_and_clears_stale_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    idle = _smoke_status_payload("Bot UI 17.0")
    mock = {
        "/api/status": idle,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"

    # 가사 요청을 테스트가 직접 이어서 응답하는 fetch 스텁
    ctx.eval(
        "(function () {\n"
        "  window.__origFetch2 = fetch;\n"
        "  window.__lyricsPending = [];\n"
        "  fetch = function (url, opts) {\n"
        "    if (String(url).indexOf('/api/lyrics?') === 0) {\n"
        "      var rec = { url: String(url), signal: (opts && opts.signal) || null, resolve: null };\n"
        "      window.__lyricsPending.push(rec);\n"
        "      return new Promise(function (resolve) { rec.resolve = resolve; });\n"
        "    }\n"
        "    return window.__origFetch2(url, opts);\n"
        "  };\n"
        "  window.__resolveLyricsFetch = function (idx, body) {\n"
        "    window.__lyricsPending[idx].resolve({ ok: true, status: 200, json: function () { return Promise.resolve(body); } });\n"
        "  };\n"
        "})();\n"
    )

    def poll_track(title, video_id):
        payload = _lyrics_playing_status_payload(title=title, uploader="가수", duration=200.0, position=0.5)
        payload["player"]["current"]["thumbnail"] = "https://example.com/cover.jpg"
        payload["player"]["current"]["video_id"] = video_id
        ctx.eval("__setMock('/api/status', " + json.dumps(payload, ensure_ascii=False) + ");")
        ctx.eval(
            "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
            "  var __t = window.__timers.list[__i];\n"
            "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
            "}\n"
        )
        _lyrics_run_pending(ctx)

    # 1) 첫 곡 — video_id=AAAAAAAAAAA 가 가사 요청에 실린다
    poll_track("같은 제목", "AAAAAAAAAAA")
    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending.map(function (r) { return r.url; }))"))
    assert pending, "가사 요청이 떠야 해요"
    assert "video_id=AAAAAAAAAAA" in pending[0] and "title=" in pending[0] and "duration=200" in pending[0]
    body_a = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [{"time": 1.0, "text": "A곡 첫 줄"}], "plain": "A곡 첫 줄",
    }
    ctx.eval("window.__resolveLyricsFetch(0, " + json.dumps(body_a, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-list').children.length") == 1
    assert "A곡 첫 줄" in ctx.eval("__el('lyrics-list').children[0].children[0].textContent")

    # Bot UI 17.0: A 원문 가사가 화면에 뜬 직후 번역(translate=1) 요청이 비동기로 하나 더 나간다 (두 단계 로딩)
    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending.map(function (r) { return r.url; }))"))
    assert len(pending) == 2 and "translate=1" in pending[1] and "video_id=AAAAAAAAAAA" in pending[1]
    assert "translate=1" not in pending[0]

    # 2) 같은 제목·가수·길이지만 영상이 다른 곡으로 전환 — 예전 요청을 즉시 취소하고 예전 가사를 바로 지운다
    poll_track("같은 제목", "BBBBBBBBBBB")
    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending.map(function (r) { return r.url; }))"))
    assert len(pending) == 3
    assert "video_id=BBBBBBBBBBB" in pending[2] and "translate=1" not in pending[2]
    assert ctx.eval("__el('lyrics-list').children.length") == 0          # 예전 가사 즉시 제거
    assert ctx.eval("__text('lyrics-status')") == "가사를 불러오는 중…"
    assert ctx.eval("window.__lyricsPending[1].signal && window.__lyricsPending[1].signal.aborted") is True

    # 3) B 요청이 아직 진행 중일 때 C 로 또 전환 — B 요청을 AbortController 로 즉시 취소한다
    poll_track("같은 제목", "CCCCCCCCCCC")
    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending.map(function (r) { return r.url; }))"))
    assert len(pending) == 4 and "video_id=CCCCCCCCCCC" in pending[3]
    assert ctx.eval("window.__lyricsPending[2].signal && window.__lyricsPending[2].signal.aborted") is True
    assert ctx.eval("window.__lyricsPending[3].signal && window.__lyricsPending[3].signal.aborted") is False
    body_c = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [{"time": 1.0, "text": "C곡 첫 줄"}], "plain": "C곡 첫 줄",
    }
    ctx.eval("window.__resolveLyricsFetch(3, " + json.dumps(body_c, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-list').children.length") == 1
    assert "C곡 첫 줄" in ctx.eval("__el('lyrics-list').children[0].children[0].textContent")
    # 늦게 도착한 B 응답은 버려져 C 가사를 덮어쓰지 않는다
    body_b = {
        "ok": True, "found": True, "synced": True, "source": "lrclib",
        "lines": [{"time": 1.0, "text": "B곡 첫 줄"}], "plain": "B곡 첫 줄",
    }
    ctx.eval("window.__resolveLyricsFetch(2, " + json.dumps(body_b, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert "C곡 첫 줄" in ctx.eval("__el('lyrics-list').children[0].children[0].textContent")


# ---------------------------------------------------------------------------
# Bot UI 16.8 — 고해상도 실키 보케 블러 (1280×720 · 960×540 · 640×360 · quality 0.92)
#               · WebP 우선 + JPEG 0.92 폴백 · 2패스 블러 · AMBIENT_MAX_BLUR_PX = 36
#               · YouTube 자막 Piped 경량 조회(3.5초) → yt-dlp 6초 폴백 · 실패 경고 로그
# ---------------------------------------------------------------------------
def test_bot_ui_16_8_high_res_ambient_tiers_quality_two_pass_blur_and_webp_static():
    import esprima

    for auth in (False, True):
        page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=auth, bot_name="리마인")
        # 1) 티어 해상도·품질 — 240×135 업스케일 제거 · 모두 quality 0.92
        assert 'var AMBIENT_TIER_CRISP = { key: "hd", w: 1280, h: 720, blurScale: 0.55 * (1280 / 960), quality: 0.92 };' in page
        assert 'var AMBIENT_TIER_MID = { key: "md", w: 960, h: 540, blurScale: 0.55, quality: 0.92 };' in page
        assert 'var AMBIENT_TIER_BOKEH = { key: "sm", w: 640, h: 360, blurScale: 0.55 * (640 / 960), quality: 0.92 };' in page
        assert "w: 240, h: 135" not in page
        assert "quality: 0.75" not in page and "quality: 0.88" not in page
        assert "var AMBIENT_MAX_BLUR_PX = 36;" in page
        assert "var AMBIENT_BLUR_PASSES = 2;" in page
        assert "var AMBIENT_SATURATE = 1.42;" in page
        assert 'var AMBIENT_WEBP_SUPPORTED = null;' in page
        # 2) WebP 우선 + JPEG 0.92 폴백
        assert "function ambientImageMime() {" in page
        assert 'probe.toDataURL("image/webp", 0.9)' in page
        assert 'test.indexOf("data:image/webp") === 0' in page
        assert 'return AMBIENT_WEBP_SUPPORTED ? "image/webp" : "image/jpeg";' in page
        encode_fn = page.split("function encodeAmbientBitmap(canvas, tier, cb) {", 1)[1].split("function renderAmbientBitmap", 1)[0]
        assert 'tryBlob("image/webp", function () {' in encode_fn
        assert 'tryBlob("image/jpeg", function () { dataUrlFallback(); });' in encode_fn
        assert 'type === "image/webp" && blob.type && blob.type !== "image/webp" && blob.type !== "image/jpeg"' in encode_fn
        assert 'canvas.toDataURL("image/jpeg", tier.quality)' in encode_fn
        # 3) 2패스 실키 블러 · 가장자리 클램핑 pad = ceil(blurPx * 2) + 2 · saturate(1.42) 1회
        assert "function ambientPassRadius(blurPx) {" in page
        assert "return blurPx / Math.sqrt(AMBIENT_BLUR_PASSES);" in page
        draw_fn = page.split("function drawAmbientBlurred(canvas, ctx, img, cw, ch, blurPx) {", 1)[1].split("function encodeAmbientBitmap", 1)[0]
        assert "var pad = Math.ceil(blurPx * 2) + 2;" in draw_fn
        assert "tmp.width = cw + pad * 2;" in draw_fn and "tmp.height = ch + pad * 2;" in draw_fn
        assert 'tctx.filter = "blur(" + radius.toFixed(2) + "px)";' in draw_fn
        assert 'ctx.filter = "blur(" + radius.toFixed(2) + "px)" + sat;' in draw_fn
        assert 'var sat = " saturate(" + AMBIENT_SATURATE + ")";' in draw_fn
        assert "ctx.drawImage(tmp, -pad, -pad, tmp.width, tmp.height);" in draw_fn
        assert "saturate(1.65)" not in draw_fn
        # 4) 대시보드 · 전체화면 가사 배경이 같은 2패스 파이프라인을 함께 쓴다
        assert page.count("drawAmbientBlurred(canvas, ctx, img, cw, ch, blurPx);") == 2
        assert page.count("encodeAmbientBitmap(canvas, tier, function (result) {") == 2
        for script in re.findall(r"<script>(.*?)</script>", page, re.S):
            esprima.parseScript(script)


def _16_8_playing_status():
    payload = _lyrics_playing_status_payload(title="BIGBANG - 하루하루", position=0.5)
    payload["player"]["current"]["thumbnail"] = "https://i.ytimg.com/vi/abc/maxresdefault.jpg"
    return payload


def _16_8_install_canvas_stub(ctx, *, webp_supported=True, webp_blob_type=None):
    ctx.eval(
        "(function () {\n"
        "  var origCreate = document.createElement;\n"
        "  window.__blobCalls = []; window.__canvasFilters = []; window.__ctxSizes = [];\n"
        "  document.createElement = function (tag) {\n"
        "    var el = origCreate(tag);\n"
        "    if (String(tag).toLowerCase() !== 'canvas') { return el; }\n"
        "    var fake = { tagName: 'CANVAS', width: 0, height: 0,\n"
        "      getContext: function () {\n"
        "        var size = fake.width + 'x' + fake.height;\n"
        "        window.__ctxSizes.push(size);\n"
        "        return { filter: 'none', drawImage: function () { if (size !== '16x9') { window.__canvasFilters.push(this.filter); } } };\n"
        "      },\n"
        "      toBlob: function (cb, type, q) {\n"
        "        window.__blobCalls.push({ type: type, q: q, size: fake.width + 'x' + fake.height });\n"
        "        var outType = type;\n"
        "        if (type === 'image/webp' && window.__WEBP_BLOB_TYPE) { outType = window.__WEBP_BLOB_TYPE; }\n"
        "        cb({ size: 1000, type: outType });\n"
        "      },\n"
        "      toDataURL: function (mime) {\n"
        "        if (mime === 'image/webp' && window.__WEBP_SUPPORTED) { return 'data:image/webp;base64,AAAA'; }\n"
        "        return 'data:image/jpeg;base64,AAAA';\n"
        "      }\n"
        "    };\n"
        "    return fake;\n"
        "  };\n"
        "  window.__WEBP_SUPPORTED = " + ("true" if webp_supported else "false") + ";\n"
        "  window.__WEBP_BLOB_TYPE = " + (json.dumps(webp_blob_type) if webp_blob_type else "''") + ";\n"
        "  window.__objURLs = { created: [], revoked: [] };\n"
        "  URL.createObjectURL = function (blob) { var u = 'blob:16-8-' + (window.__objURLs.created.length + 1); window.__objURLs.created.push({ url: u, type: blob.type }); return u; };\n"
        "  URL.revokeObjectURL = function (u) { window.__objURLs.revoked.push(String(u)); };\n"
        "  var SyncImage = function () { var self = this; self.onload = null; self.onerror = null;\n"
        "    self.naturalWidth = 1280; self.naturalHeight = 720; self._src = '';\n"
        "    Object.defineProperty(self, 'src', { get: function () { return self._src; },\n"
        "      set: function (v) { self._src = v; if (typeof self.onload === 'function') { self.onload(); } } }); };\n"
        "  globalThis.Image = SyncImage; window.Image = SyncImage;\n"
        "})();\n"
    )


def _16_8_poll_playing_track(ctx):
    payload = _16_8_playing_status()
    ctx.eval("__setMock('/api/status', " + json.dumps(payload, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)
    _run_short_timers(ctx, 150)


def test_bot_ui_16_8_high_res_blur_tiers_webp_two_pass_and_pad_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _smoke_status_payload("Bot UI 17.0"),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }

    # 1) WebP 지원 브라우저 — image/webp 우선 · quality 0.92 · 고해상도 티어 · 2패스 필터 · pad 클램핑 캔버스
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    _16_8_install_canvas_stub(ctx, webp_supported=True)
    _16_8_poll_playing_track(ctx)

    c0 = json.loads(ctx.eval("JSON.stringify(window.__blobCalls)"))[-1]
    assert c0["type"] == "image/webp" and c0["q"] == 0.92 and c0["size"] == "640x360", c0   # 기본 52% → 640×360
    created = json.loads(ctx.eval("JSON.stringify(window.__objURLs.created)"))
    assert created[-1]["type"] == "image/webp"
    active = "ambient-a" if ctx.eval("__el('ambient-a').classList.contains('active')") else "ambient-b"
    assert "blob:16-8-" in ctx.eval("String(__el('" + active + "').style.backgroundImage)")

    expected_sizes = {1: "1280x720", 10: "960x540", 28: "640x360", 50: "640x360", 100: "640x360"}
    expected_r = {1: "0.52", 10: "3.89", 28: "7.26", 50: "12.96", 100: "25.46"}
    for pct in (1, 10, 28, 50, 100):
        ctx.eval("var __d = __el('ambient-blur-slider'); __d.value = '" + str(pct) + "'; __d.dispatchEvent({ type: 'input' });")
        _run_short_timers(ctx, 150)
        call = json.loads(ctx.eval("JSON.stringify(window.__blobCalls)"))[-1]
        assert call["size"] == expected_sizes[pct], (pct, call)
        assert call["type"] == "image/webp" and call["q"] == 0.92, (pct, call)
        filters = json.loads(ctx.eval("JSON.stringify(window.__canvasFilters)"))
        r = expected_r[pct]
        assert filters[-2] == "blur(" + r + "px)", (pct, filters[-2:])
        assert filters[-1] == "blur(" + r + "px) saturate(1.42)", (pct, filters[-1:])
        sizes = json.loads(ctx.eval("JSON.stringify(window.__ctxSizes)"))
        if pct == 50:
            # pad = ceil(18.333 * 2) + 2 = 39 → 임시 캔버스 718×438 (가장자리 클램핑)
            assert "718x438" in sizes, sizes[-6:]
            assert "640x360" in sizes

    # 2) WebP 미지원 브라우저 — image/jpeg 0.92 로 깔끔한 폴백
    ctx_j, errors_j = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors_j == [], f"boot threw: {errors_j}"
    _16_8_install_canvas_stub(ctx_j, webp_supported=False)
    _16_8_poll_playing_track(ctx_j)
    cj = json.loads(ctx_j.eval("JSON.stringify(window.__blobCalls)"))[-1]
    assert cj["type"] == "image/jpeg" and cj["q"] == 0.92 and cj["size"] == "640x360", cj
    created_j = json.loads(ctx_j.eval("JSON.stringify(window.__objURLs.created)"))
    assert created_j[-1]["type"] == "image/jpeg"

    # 3) WebP 를 요청했는데 브라우저가 PNG 로 떨어지면 JPEG 0.92 로 다시 굽는다
    ctx_p, errors_p = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors_p == [], f"boot threw: {errors_p}"
    _16_8_install_canvas_stub(ctx_p, webp_supported=True, webp_blob_type="image/png")
    _16_8_poll_playing_track(ctx_p)
    calls = json.loads(ctx_p.eval("JSON.stringify(window.__blobCalls)"))
    assert [c["type"] for c in calls] == ["image/webp", "image/jpeg"], calls
    assert calls[-1]["q"] == 0.92 and calls[-1]["size"] == "640x360"
    created_p = json.loads(ctx_p.eval("JSON.stringify(window.__objURLs.created)"))
    assert created_p[-1]["type"] == "image/jpeg"


def test_bot_ui_16_8_youtube_cc_piped_manual_subtitles_before_ytdlp_and_warning_logs(monkeypatch, caplog):
    import asyncio as _asyncio

    real_piped_probe = web_dashboard._youtube_cc_probe_subtitles_piped

    # 1) Piped 응답 파서 — autoGenerated is False(수동 자막)만 고르고 언어 코드·확장자·URL 을 매핑
    piped_payload = {"subtitles": [
        {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=ja", "mimeType": "application/ttml+xml", "name": "日本語", "code": "ja", "autoGenerated": False},
        {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=ko", "mimeType": "text/vtt", "name": "한국어", "code": "ko", "autoGenerated": False},
        {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=en", "mimeType": "application/ttml+xml", "name": "English", "code": "en", "autoGenerated": True},
        {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=de", "mimeType": "application/ttml+xml", "name": "Deutsch (Deutschland)", "code": "de-DE", "autoGenerated": False},
        {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=es", "mimeType": "text/vtt", "name": "español (Latinoamérica)", "code": "es-419", "autoGenerated": False},
        {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=pt", "mimeType": "text/vtt", "name": "português (Brasil)", "code": "pt-BR", "autoGenerated": False},
    ]}
    subs = web_dashboard._yt_cc_piped_subtitles_from_payload(piped_payload)
    assert set(subs) == {"ja", "ko", "de-DE", "es-419", "pt-BR"}
    assert "en" not in subs                       # 자동 생성 자막(autoGenerated True)만 있는 언어는 제외
    assert subs["ja"]["ext"] == "ttml" and subs["ja"]["url"].endswith("lang=ja")
    assert subs["ko"]["ext"] == "vtt"
    assert web_dashboard._yt_cc_ext_from_mime("application/ttml+xml") == "ttml"
    assert web_dashboard._yt_cc_ext_from_mime("text/vtt") == "vtt"
    assert web_dashboard._yt_cc_ext_from_mime("application/json") == "json3"
    assert web_dashboard._yt_cc_piped_subtitles_from_payload({"subtitles": [
        {"url": "https://x.test/a", "mimeType": "text/vtt", "code": "ja", "autoGenerated": True}
    ]}) == {}
    assert web_dashboard._yt_cc_piped_subtitles_from_payload({"subtitles": [
        {"url": "https://x.test/a", "mimeType": "text/vtt", "code": "ja"}   # autoGenerated 필드 없음 → 수동으로 치지 않는다
    ]}) == {}

    # 2) HTTP 경로 — Piped API(/streams/<video_id>)를 Bot UI 17.1 의 2.0초 타임아웃으로 호출 · 상수 확인
    calls = []

    class FakeResp:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False
        async def json(self, content_type=None):
            return piped_payload

    class FakeSession:
        def __init__(self, *args, **kwargs):
            calls.append(("session", kwargs.get("timeout")))
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return False
        def get(self, url, headers=None):
            calls.append((url, headers))
            return FakeResp()

    monkeypatch.setattr(web_dashboard.aiohttp, "ClientSession", FakeSession)
    got = _asyncio.run(web_dashboard._youtube_cc_probe_subtitles_piped("dQw4w9WgXcQ"))
    assert set(got) == {"ja", "ko", "de-DE", "es-419", "pt-BR"}
    assert calls[0][0] == "session" and calls[0][1].total == 2.0
    assert calls[1][0] == "https://api.piped.private.coffee/streams/dQw4w9WgXcQ"
    assert calls[1][1]["Accept"] == "application/json"
    assert web_dashboard.YT_CC_PIPED_TIMEOUT_SECONDS == 2.0
    assert web_dashboard.YT_CC_YTDLP_TIMEOUT_SECONDS == 14.0
    assert web_dashboard.YT_CC_TIMEOUT_SECONDS == 18.0

    # 3) Piped 가 찾으면 yt-dlp 는 아예 호출하지 않는다 — 원문 + 한국어 사람 번역 · source/translation_provider 모두 youtube-cc
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    vid = "dQw4w9WgXcQ"
    ttml_ja = (
        "<?xml version=\"1.0\" encoding=\"utf-8\" ?><tt><body><div>"
        "<p begin=\"00:00:01.000\" end=\"00:00:03.000\">僕らは恋愛初心者じゃない</p>"
        "<p begin=\"00:00:03.200\" end=\"00:00:05.000\">ルールは互いに分かってる</p>"
        "</div></body></tt>"
    )
    vtt_ko = (
        "WEBVTT\n\n00:00:01.100 --> 00:00:02.900\n우리는 연애 초보가 아니야\n\n"
        "00:00:03.300 --> 00:00:04.900\n규칙은 서로 알고 있어\n"
    )

    async def piped_ok(video_id):
        assert video_id == vid
        return web_dashboard._yt_cc_piped_subtitles_from_payload({"subtitles": [
            {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=ja", "mimeType": "application/ttml+xml", "code": "ja", "autoGenerated": False},
            {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=ko", "mimeType": "text/vtt", "code": "ko", "autoGenerated": False},
            {"url": "https://proxy.piped.private.coffee/api/timedtext?v=dQw4w9WgXcQ&lang=en", "mimeType": "application/ttml+xml", "code": "en", "autoGenerated": True},
        ]})

    ytdlp_calls = []

    def ytdlp_must_not_run(video_id):
        ytdlp_calls.append(video_id)
        raise AssertionError("Piped 가 자막을 찾았으면 yt-dlp 를 호출하면 안 돼요")

    async def fake_get_text(url):
        return vtt_ko if "lang=ko" in url else ttml_ja

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_ok)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", ytdlp_must_not_run)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)

    res = _asyncio.run(web_dashboard.fetch_youtube_cc_lyrics(vid, duration=200))
    assert res["found"] is True and res["source"] == "youtube-cc"
    assert res["translation_provider"] == "youtube-cc" and res["translated"] is True
    assert res["lines"][0]["text"] == "僕らは恋愛初心者じゃない"
    assert res["lines"][0]["tr"] == "우리는 연애 초보가 아니야"
    assert res["lines"][1]["tr"] == "규칙은 서로 알고 있어"
    assert ytdlp_calls == []

    # 4) Piped 실패 → yt-dlp 폴백이 시간 초과하면 한 줄 경고 로그 · source 는 youtube-cc 유지
    web_dashboard.clear_youtube_cc_cache()

    async def piped_empty(video_id):
        return {}

    def ytdlp_hangs(video_id):
        import time as _time
        _time.sleep(0.4)
        return {}

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_empty)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", ytdlp_hangs)
    monkeypatch.setattr(web_dashboard, "YT_CC_YTDLP_TIMEOUT_SECONDS", 0.05)
    caplog.clear()
    with caplog.at_level("WARNING"):
        timed_out = _asyncio.run(web_dashboard.fetch_youtube_cc_lyrics(vid, duration=200))
    assert timed_out["found"] is False and timed_out["source"] == "youtube-cc"
    assert any("yt-dlp 폴백 시간 초과" in r.getMessage() for r in caplog.records)

    # 5) Piped HTTP 실패 → 한 줄 경고 로그 후 빈 dict (호출부가 yt-dlp 로 폴백)
    class FailingSession:
        def __init__(self, *a, **k):
            pass
        async def __aenter__(self):
            raise RuntimeError("boom")
        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(web_dashboard.aiohttp, "ClientSession", FailingSession)
    caplog.clear()
    with caplog.at_level("WARNING"):
        failed = _asyncio.run(real_piped_probe(vid))
    assert failed == {}
    assert any("YouTube 자막 Piped 조회 실패" in r.getMessage() and "RuntimeError" in r.getMessage() for r in caplog.records)
    web_dashboard.clear_youtube_cc_cache()


# ---------------------------------------------------------------------------
# Bot UI 16.9 — 모든 유튜브 영상 수동 자막(CC) 무조건 1순위 · 제미나이 번역 경화
# ---------------------------------------------------------------------------
def test_bot_ui_16_9_youtube_cc_unconditional_priority_for_all_titles(monkeypatch):
    import asyncio as _asyncio

    _clear_lyrics_translate_env(monkeypatch)
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    bug_title = "(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린"
    vid = "jNQXAC9IVRw"
    assert "cover" not in bug_title.lower() and "커버" not in bug_title

    # 1) is_youtube_cc_priority_title — `(원곡 | 작곡가)` · ` / ` · ` x ` 표기도 True
    for title in (
        bug_title,
        "신의 뜻대로 (원곡 | れるりり)",
        "텐코 시부키 x 아오쿠모 린",
    ):
        assert web_dashboard.is_youtube_cc_priority_title(title) is True, title
    for title in (
        "ILLIT - Cherish (Official Audio)",
        "IU - Love wins all",
        "Taylor Swift - Delicate",
        "aespa - Whiplash",
        "discover the light",
        "deliver me",
        "",
        None,
    ):
        assert web_dashboard.is_youtube_cc_priority_title(title) is False, title

    # Piped 수동 자막 (autoGenerated == False) — 일본어 원문 + 사람이 만든 한국어 번역
    ja_url = "https://api.piped.private.coffee/api/timedtext?v=" + vid + "&lang=ja"
    ko_url = "https://api.piped.private.coffee/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ja = (
        "WEBVTT\n\n00:00:01.000 --> 00:00:03.500\n神のまにまに\n\n"
        "00:00:03.500 --> 00:00:06.000\n八百万の痛みや悲しみから\n"
    )
    vtt_ko = (
        "WEBVTT\n\n00:00:01.100 --> 00:00:03.400\n신의 뜻대로\n\n"
        "00:00:03.600 --> 00:00:05.900\n팔백만의 아픔과 슬픔에서\n"
    )
    state = {"subs": True, "lrclib": True}
    piped_calls = []
    ytdlp_calls = []
    lrclib_calls = []

    async def fake_piped(video_id):
        piped_calls.append(video_id)
        if not state["subs"]:
            return {}
        return web_dashboard._yt_cc_piped_subtitles_from_payload({"subtitles": [
            {"url": ja_url, "mimeType": "text/vtt", "code": "ja", "autoGenerated": False},
            {"url": ko_url, "mimeType": "text/vtt", "code": "ko", "autoGenerated": False},
            {"url": "https://api.piped.private.coffee/api/timedtext?v=" + vid + "&lang=en",
             "mimeType": "text/vtt", "code": "en", "autoGenerated": True},
        ]})

    def fake_ytdlp(video_id):
        ytdlp_calls.append(video_id)
        return {}

    async def fake_get_text(url):
        return vtt_ja if url == ja_url else vtt_ko

    async def fake_lrclib(track, artist, duration):
        lrclib_calls.append((track, artist))
        if not state["lrclib"]:
            return web_dashboard._empty_lyrics_result("lrclib")
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 200.0,
            "lines": [{"time": 1.0, "text": "LRCLIB 가사"}], "plain": "LRCLIB 가사",
        }

    async def fake_netease(track, artist, duration):
        return web_dashboard._empty_lyrics_result("netease")

    async def fake_qq(track, artist, duration):
        return web_dashboard._empty_lyrics_result("qq")

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", fake_piped)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", fake_ytdlp)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_qq)

    # 2) 커버·MV 키워드가 없는 제목 + video_id + Piped 수동 자막 → youtube-cc 가 1순위 (사람 한국어 번역 포함)
    result = _asyncio.run(web_dashboard.fetch_lyrics(bug_title, "텐코 시부키", 200, video_id=vid))
    assert result["found"] is True and result["source"] == "youtube-cc"
    assert result["lines"][0] == {"time": 1.0, "text": "神のまにまに", "tr": "신의 뜻대로"}
    assert result["lines"][1]["tr"] == "팔백만의 아픔과 슬픔에서"
    assert result["translation_provider"] == "youtube-cc" and result["translated"] is True
    assert piped_calls == [vid]
    assert ytdlp_calls == []      # Piped 가 찾았으니 yt-dlp 는 부르지 않는다

    # 3) 같은 제목 + video_id 라도 수동 자막이 없으면 LRCLIB · NetEase · QQ 결과로 조용히 폴백 (Bot UI 17.1: yt-dlp 폴백도 바로 빈 결과)
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    state["subs"] = False
    piped_calls.clear()
    ytdlp_calls.clear()
    lrclib_calls.clear()
    fallback = _asyncio.run(web_dashboard.fetch_lyrics(bug_title, "텐코 시부키", 200, video_id=vid))
    assert fallback["found"] is True and fallback["source"] == "lrclib"
    assert fallback["lines"][0]["text"] == "LRCLIB 가사"
    assert piped_calls == [vid]
    assert ytdlp_calls == [vid]   # Bot UI 17.1: Piped 가 비면 즉시 yt-dlp 폴백을 시도한다 (fake 는 바로 빈 결과 → 추가 지연 0)
    assert lrclib_calls

    # 4) LRCLIB 이 비어도 NetEase 결과로 그대로 폴백
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    state["lrclib"] = False

    async def fake_netease_found(track, artist, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "netease", "duration": 200.0,
            "lines": [{"time": 1.0, "text": "NETEASE 가사"}], "plain": "NETEASE 가사",
        }

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease_found)
    netease_out = _asyncio.run(web_dashboard.fetch_lyrics(bug_title, "텐코 시부키", 200, video_id=vid))
    assert netease_out["found"] is True and netease_out["source"] == "netease"

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_bot_ui_16_9_gemini_70_line_song_stays_on_gemini_without_truncation(monkeypatch):
    import asyncio as _asyncio

    _clear_lyrics_translate_env(monkeypatch)
    web_dashboard.clear_lyrics_translation_cache()
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")

    # 70줄 일본어 가사 — 80줄/3600자 한도 안이라 한 묶음으로 끝나야 한다
    lines = [f"君のことが好きだよ その{i + 1}番目の約束" for i in range(70)]
    assert len("\n".join(lines)) < web_dashboard.LYRICS_TRANSLATE_LLM_BATCH_CHARS

    posts = []
    google_calls = []

    timeouts = []

    async def fake_post(url, payload, headers=None, timeout_seconds=5.0):
        posts.append((url, payload, dict(headers or {})))
        timeouts.append(timeout_seconds)
        prompt = payload["contents"][0]["parts"][0]["text"]
        count = int(re.search(r"Translate these (\d+) numbered", prompt).group(1))
        out = [f"제미나이 시적 {i + 1}" for i in range(count)]
        return {
            "candidates": [{
                "finishReason": "STOP",
                "content": {"parts": [{"text": json.dumps(out, ensure_ascii=False)}]},
            }]
        }

    async def fake_get(url, params=None, timeout_seconds=5.0):
        google_calls.append(url)
        text_lines = str(params.get("q") or "").split("\n")
        return [[["\n".join("구글 기계 " + x for x in text_lines), params.get("q"), None, None, 10]], None, "ja"]

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_post_json", fake_post)
    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_get)

    outcome = _asyncio.run(web_dashboard.translate_lyrics_lines(lines))
    assert outcome["ok"] is True and outcome["translated"] is True
    assert outcome["provider"] == "gemini"          # google 이 한 줄도 섞이지 않는다
    assert google_calls == []
    assert outcome["failed"] == 0
    assert len(outcome["lines"]) == 70
    assert all(line.startswith("제미나이 시적 ") for line in outcome["lines"])
    assert len(posts) == 1                           # 70줄 = 한 묶음 (1~2 묶음 안)
    assert posts[0][1]["generationConfig"]["maxOutputTokens"] >= 8192
    # Bot UI 17.0: 사고 토큰 끄기(thinkingBudget 0) · 요청 하나 timeout ≤ 10초
    assert posts[0][1]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert all(float(t) <= 10.0 for t in timeouts)

    # 긴 줄이 섞여 3600자를 넘으면 2묶음으로 나뉘어도 두 묶음 모두 gemini 로 끝난다
    web_dashboard.clear_lyrics_translation_cache()
    long_lines = [
        f"君のことが好きだよ その{i + 1}番目の約束をずっと忘れないでいてほしい いつまでもそばにいてほしい ずっと一緒にいてね 離れないでいてね"
        for i in range(70)
    ]
    assert len("\n".join(long_lines)) > web_dashboard.LYRICS_TRANSLATE_LLM_BATCH_CHARS
    posts.clear()
    google_calls.clear()
    outcome2 = _asyncio.run(web_dashboard.translate_lyrics_lines(long_lines))
    assert outcome2["provider"] == "gemini"
    assert google_calls == []
    assert 1 <= len(posts) <= 2
    assert all(p["generationConfig"]["maxOutputTokens"] >= 8192 for _, p, _ in posts)
    assert outcome2["failed"] == 0
    assert len(outcome2["lines"]) == 70
    assert all(line.startswith("제미나이 시적 ") for line in outcome2["lines"])
    web_dashboard.clear_lyrics_translation_cache()


def test_bot_ui_17_0_gemini_thinking_budget_timeout_cap_no_split_cascade_and_400_compat(monkeypatch, caplog):
    import asyncio as _asyncio

    real_post_json = web_dashboard._lyrics_translate_http_post_json
    _clear_lyrics_translate_env(monkeypatch)
    web_dashboard.clear_lyrics_translation_cache()
    monkeypatch.setenv("GEMINI_API_KEY", "gem-test-key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
    monkeypatch.setattr(web_dashboard, "LYRICS_TRANSLATE_GEMINI_RETRY_DELAY_SECONDS", 0.0)

    # 1) 상수 — LLM 요청 상한·제미나이 전체 예산 모두 10초 이하 (20초 → 10초)
    assert web_dashboard.LYRICS_TRANSLATE_LLM_TIMEOUT_SECONDS <= 10.0
    assert web_dashboard.LYRICS_TRANSLATE_GEMINI_TIMEOUT_SECONDS <= 10.0
    assert web_dashboard.LYRICS_TRANSLATE_GEMINI_TOTAL_TIMEOUT_SECONDS <= 10.0
    assert web_dashboard._gemini_model_supports_thinking_budget("gemini-3.8-flash") is True
    assert web_dashboard._gemini_model_supports_thinking_budget("gemini-2.5-flash") is True
    assert web_dashboard._gemini_model_supports_thinking_budget("gemini-2.5-pro") is False
    assert web_dashboard._gemini_model_supports_thinking_budget("gemini-1.5-flash") is False
    # 재귀 분할 함수가 사라졌다 — 60초 넘게 늘어나던 원인 제거
    assert not hasattr(web_dashboard, "_gemini_translate_lines_batch_impl")

    # 2) MAX_TOKENS 로 잘려도 재귀 분할·재시도 없이 바로 무료 폴백 (호출 1번만 · 60초 멈춤 방지)
    posts = []
    timeouts = []

    async def fake_post_too_long(url, payload, headers=None, timeout_seconds=5.0):
        posts.append(payload)
        timeouts.append(timeout_seconds)
        return {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": '["일부"]'}]}}]}

    google_calls = []

    async def fake_get_ok(url, params=None, timeout_seconds=5.0):
        google_calls.append(url)
        text_lines = str(params.get("q") or "").split("\n")
        return [[["\n".join("구글 " + x for x in text_lines), params.get("q"), None, None, 10]], None, params.get("sl")]

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_post_json", fake_post_too_long)
    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_get_json", fake_get_ok)
    lines8 = [f"君のことが好きだよ {i}" for i in range(8)]
    caplog.clear()
    with caplog.at_level("WARNING"):
        outcome_split = _asyncio.run(web_dashboard.translate_lyrics_lines(lines8))
    assert len(posts) == 1                       # 분할 재귀 없음 · 한 번 부르고 끝
    assert timeouts[0] <= 10.0                   # 요청 timeout ≤ 10초
    assert posts[0]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert outcome_split["provider"] == "google"  # 긴 시간 기다리지 않고 바로 폴백
    assert any("가사 번역 Gemini 실패" in r.getMessage() and "MAX_TOKENS" in r.getMessage() for r in caplog.records)

    # 3) HTTP 400 이 thinkingConfig 를 언급하면 — 그 필드만 빼고 한 번 더 시도해 gemini 로 성공
    web_dashboard.clear_lyrics_translation_cache()
    posts.clear()
    google_calls.clear()

    async def fake_post_400_thinking(url, payload, headers=None, timeout_seconds=5.0):
        posts.append(payload)
        if "thinkingConfig" in payload["generationConfig"]:
            web_dashboard._LYRICS_TRANSLATE_HTTP_LAST_ERROR.set(
                "HTTP 400 (INVALID_ARGUMENT · Unknown name thinkingConfig)"
            )
            return None
        prompt = payload["contents"][0]["parts"][0]["text"]
        count = int(re.search(r"Translate these (\d+) numbered", prompt).group(1))
        out = [f"컴팻 번역 {i + 1}" for i in range(count)]
        return {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(out, ensure_ascii=False)}]}}]}

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_post_json", fake_post_400_thinking)
    lines10 = [f"君のことが好きだよ {i}" for i in range(10)]
    caplog.clear()
    with caplog.at_level("WARNING"):
        outcome_compat = _asyncio.run(web_dashboard.translate_lyrics_lines(lines10))
    assert outcome_compat["provider"] == "gemini"
    assert outcome_compat["lines"][0] == "컴팻 번역 1"
    assert len(posts) == 2
    assert posts[0]["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert "thinkingConfig" not in posts[1]["generationConfig"]
    assert any("thinkingConfig" in r.getMessage() for r in caplog.records)
    assert google_calls == []

    # 4) HTTP 429 같은 일시 오류는 예산 안에서 1회만 짧게 재시도하고 실패하면 무료 폴백
    web_dashboard.clear_lyrics_translation_cache()
    posts.clear()
    google_calls.clear()

    async def fake_post_429(url, payload, headers=None, timeout_seconds=5.0):
        posts.append(payload)
        web_dashboard._LYRICS_TRANSLATE_HTTP_LAST_ERROR.set("HTTP 429 (RESOURCE_EXHAUSTED · quota exceeded)")
        return None

    monkeypatch.setattr(web_dashboard, "_lyrics_translate_http_post_json", fake_post_429)
    caplog.clear()
    with caplog.at_level("WARNING"):
        outcome_429 = _asyncio.run(web_dashboard.translate_lyrics_lines(lines10))
    assert outcome_429["translated"] is True
    assert outcome_429["provider"] == "google"
    assert len(posts) == 2      # 일시 오류 1회 재시도 뒤에도 실패하면 폴백
    assert google_calls
    messages = [r.getMessage() for r in caplog.records]
    assert any("HTTP 429" in m and "재시도" in m for m in messages)
    assert any("가사 번역 Gemini 실패" in m and "HTTP 429" in m for m in messages)
    assert any("무료 google 폴백" in m for m in messages)

    # 4) HTTP 헬퍼 — HTTP 429 응답 본문에서 상태·메시지를 뽑아 ContextVar 와 한 줄 경고로 남긴다
    class FakeResp429:
        status = 429

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def text(self):
            return json.dumps({"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "quota exceeded"}})

        async def json(self, content_type=None):
            return {}

    class FakeSession429:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, url, json=None, headers=None):
            return FakeResp429()

    monkeypatch.setattr(web_dashboard.aiohttp, "ClientSession", FakeSession429)
    caplog.clear()
    with caplog.at_level("WARNING"):
        async def call_post():
            data = await real_post_json(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
                {}, {"x-goog-api-key": "k"}, 1.0,
            )
            return data, web_dashboard._LYRICS_TRANSLATE_HTTP_LAST_ERROR.get()

        data429, diag429 = _asyncio.run(call_post())
    assert data429 is None
    assert "HTTP 429" in diag429 and "RESOURCE_EXHAUSTED" in diag429 and "quota exceeded" in diag429
    assert any("가사 번역 POST 실패" in r.getMessage() and "HTTP 429" in r.getMessage() for r in caplog.records)

    # 타임아웃은 timeout(…s) 으로 구분한다
    class TimeoutSession:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, *a, **k):
            raise _asyncio.TimeoutError()

    monkeypatch.setattr(web_dashboard.aiohttp, "ClientSession", TimeoutSession)
    caplog.clear()
    with caplog.at_level("WARNING"):
        async def call_timeout():
            data = await real_post_json(
                "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash:generateContent",
                {}, {"x-goog-api-key": "k"}, 12.0,
            )
            return data, web_dashboard._LYRICS_TRANSLATE_HTTP_LAST_ERROR.get()

        data_to, diag_to = _asyncio.run(call_timeout())
    assert data_to is None and "timeout(12s)" in diag_to
    web_dashboard.clear_lyrics_translation_cache()


# ---------------------------------------------------------------------------
# Bot UI 17.0 — 가사 번역 60초 멈춤 픽스 · 두 단계 가사 로딩 · 출처 배지 · Piped 실패 격리 · 리퀴드 글래스
# ---------------------------------------------------------------------------
def test_lyrics_17_0_cover_and_utaite_title_detection_all_patterns():
    for title in (
        "Song cover",
        "[Cover] Song",
        "(cover) Song",
        "【cover】 Song",
        "COVER Song",
        "노래 커버",
        "[커버] 노래",
        "(커버) 노래",
        "【커버】 노래",
        "歌ってみた",
        "신곡 불러보았다",
        "신의 뜻대로 (원곡 | れるりり)",
        "신의 뜻대로 (원곡｜れるりり)",
        "텐코 시부키 / 아오쿠모 린",
        "텐코 시부키 x 아오쿠모 린",
        "텐코 시부키 × 아오쿠모 린",
    ):
        assert web_dashboard.is_youtube_cc_priority_title(title) is True, title
    for title in (
        "discover the light",
        "deliver me",
        "coverage report",
        "recover all files",
        "ILLIT - Cherish (Official Audio)",
        "IU - Love wins all",
        "",
        None,
    ):
        assert web_dashboard.is_youtube_cc_priority_title(title) is False, title


def test_lyrics_17_0_piped_cc_failure_or_timeout_never_drops_lrclib_result(monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    title = "STELLIVE - FANFARE! (Official MV)"
    artist = "스텔라이브 STELLIVE OFFICIAL"
    vid = "dQw4w9WgXcQ"
    monkeypatch.setattr(web_dashboard, "YT_CC_PIPED_TIMEOUT_SECONDS", 0.2)
    # Bot UI 17.1: 커버·MV 영상은 Piped 뒤 yt-dlp 폴백을 YT_CC_YTDLP_WAIT_SECONDS(기본 8.5초)까지 기다린다
    monkeypatch.setattr(web_dashboard, "YT_CC_YTDLP_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", lambda video_id: {})

    async def fake_lrclib(track, artist_name, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 200.0,
            "lines": [{"time": 1.0, "text": "빛나는 겨울밤을 기다려왔어"}], "plain": "빛나는 겨울밤을 기다려왔어",
        }

    async def fake_empty(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_empty)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_empty)

    # 1) Piped(수동 자막 조회)가 예외를 던져도 병렬로 받아 둔 LRCLIB 결과를 그대로 돌려준다
    async def piped_raises(video_id):
        raise RuntimeError("piped exploded")

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_raises)
    out = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 200, video_id=vid))
    assert out["found"] is True and out["source"] == "lrclib"
    assert out["lines"][0]["text"] == "빛나는 겨울밤을 기다려왔어"

    # 2) Piped 가 끝내 답하지 않아도(타임아웃) Bot UI 17.1 의 Piped 대기 상한(+0.5초 여유)과 yt-dlp 대기 상한 안에 끊고 LRCLIB 결과를 돌려준다
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    async def piped_hangs(video_id):
        await _asyncio.sleep(5.0)
        return {}

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_hangs)
    started = time.monotonic()
    out2 = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 200, video_id=vid))
    elapsed = time.monotonic() - started
    assert out2["found"] is True and out2["source"] == "lrclib"
    assert elapsed < 1.5, elapsed   # Piped 상한 0.2 + 0.5초 여유 + yt-dlp 대기 상한 0.2 안에 끝나야 한다

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_0_transient_lookup_failure_is_not_negative_cached(monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    monkeypatch.setattr(web_dashboard, "YT_CC_PIPED_TIMEOUT_SECONDS", 0.2)
    state = {"ok": False}

    async def piped_empty(video_id):
        return {}

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", lambda video_id: {})

    async def fake_lrclib(track, artist_name, duration):
        if not state["ok"]:
            # 가사 서버 타임아웃·5xx 를 흉내 낸다
            web_dashboard._note_lyrics_http_failure()
            return web_dashboard._empty_lyrics_result()
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 200.0,
            "lines": [{"time": 1.0, "text": "빛나는 겨울밤을 기다려왔어"}], "plain": "빛나는 겨울밤을 기다려왔어",
        }

    async def fake_empty(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_empty)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_empty)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_empty)

    title = "STELLIVE - FANFARE! (Official MV)"
    artist = "스텔라이브 STELLIVE OFFICIAL"
    first = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 200, video_id="dQw4w9WgXcQ"))
    assert first["found"] is False
    # 일시 오류로 못 찾은 결과는 30분 음성 캐시에 남지 않는다 — 바로 다시 부르면 찾는다
    state["ok"] = True
    second = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 200, video_id="dQw4w9WgXcQ"))
    assert second["found"] is True and second["source"] == "lrclib"

    # 진짜로 가사가 없는 곡(일시 오류 없음)은 음성 캐시에 남는다
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    state["ok"] = False

    async def fake_lrclib_plain_empty(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib_plain_empty)
    missing = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 200, video_id="dQw4w9WgXcQ"))
    assert missing["found"] is False
    assert len(web_dashboard._LYRICS_CACHE) >= 1
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_dashboard_17_0_two_phase_lyrics_raw_first_then_translation_overlay_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"

    # 가사 요청을 테스트가 직접 이어서 응답하는 fetch 스텁
    ctx.eval(
        "(function () {\n"
        "  window.__origFetch3 = fetch;\n"
        "  window.__lyricsPending = [];\n"
        "  fetch = function (url, opts) {\n"
        "    if (String(url).indexOf('/api/lyrics?') === 0) {\n"
        "      var rec = { url: String(url), signal: (opts && opts.signal) || null, resolve: null };\n"
        "      window.__lyricsPending.push(rec);\n"
        "      return new Promise(function (resolve) { rec.resolve = resolve; });\n"
        "    }\n"
        "    return window.__origFetch3(url, opts);\n"
        "  };\n"
        "  window.__resolveLyricsFetch3 = function (idx, body) {\n"
        "    window.__lyricsPending[idx].resolve({ ok: true, status: 200, json: function () { return Promise.resolve(body); } });\n"
        "  };\n"
        "})();\n"
    )
    payload2 = _lyrics_playing_status_payload(title="두 번째 곡", position=0.5)
    ctx.eval("__setMock('/api/status', " + json.dumps(payload2, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)

    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending.map(function (r) { return r.url; }))"))
    assert len(pending) == 1
    # ① 첫 요청은 번역 없는 원문 — [번역] 이 켜져 있어도 먼저 원문을 받는다
    assert "translate=1" not in pending[0]
    assert ctx.eval("__text('lyrics-status')") == "가사를 불러오는 중…"

    raw_body = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "lines": [
            {"time": 1.0, "text": "君のことが好きだよ"},
            {"time": 5.0, "text": "ずっとそばにいて"},
        ],
        "plain": "君のことが好きだよ\nずっとそばにいて",
    }
    ctx.eval("window.__resolveLyricsFetch3(0, " + json.dumps(raw_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)

    # 원문 가사가 바로 화면에 뜬다 (번역 줄 없음 — 다시 빈 화면으로 돌아가지 않는다)
    assert ctx.eval("__el('lyrics-list').children.length") == 2
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 1
    assert ctx.eval("__el('lyrics-list').children[0].children[0].className") == "lyric-text"
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "君のことが好きだよ"
    assert ctx.eval("__el('lyrics-list').children[1].children[0].textContent") == "ずっとそばにいて"
    ctx.eval("window.__firstLyricNode = __el('lyrics-list').children[0];")

    # ② 원문이 뜬 뒤 번역(translate=1) 요청이 비동기로 뒤이어 나간다 — 기다리는 동안에도 원문은 그대로 보인다
    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending.map(function (r) { return r.url; }))"))
    assert len(pending) == 2 and "translate=1" in pending[1]
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 1

    tr_body = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "translated": True, "translation_provider": "gemini",
        "lines": [
            {"time": 1.0, "text": "君のことが好きだよ", "tr": "너를 좋아해"},
            {"time": 5.0, "text": "ずっとそばにいて", "tr": "계속 곁에 있어 줘"},
        ],
        "plain": "君のことが好きだよ\nずっとそばにいて",
        "plain_tr": "너를 좋아해\n계속 곁에 있어 줘",
    }
    ctx.eval("window.__resolveLyricsFetch3(1, " + json.dumps(tr_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)

    # 기존 줄 노드를 다시 그리지 않고 .lyric-tr 만 덧붙인다 (스크롤·활성 줄 유지)
    assert ctx.eval("window.__firstLyricNode === __el('lyrics-list').children[0]") is True
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 2
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "君のことが好きだよ"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].className") == "lyric-tr"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].textContent") == "너를 좋아해"
    assert ctx.eval("__el('lyrics-list').children[1].children[1].textContent") == "계속 곁에 있어 줘"
    # 번역 요청은 한 번만 — 이미 붙은 뒤에는 추가 요청이 없다
    assert len(json.loads(ctx.eval("JSON.stringify(window.__lyricsPending.map(function (r) { return r.url; }))"))) == 2


def test_dashboard_17_0_fullscreen_lyrics_source_badge_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    # 1) 마크업 — 전체화면 가사 헤더(lyrics-fs-meta) 안 제목 아래에 출처 배지 · 은은한 반투명 알약 CSS
    fs_head = page.split('id="lyrics-fs-head"', 1)[1].split("</div>\n          <p", 1)[0]
    assert 'id="lyrics-fs-source"' in fs_head
    assert fs_head.index('id="lyrics-fs-title"') < fs_head.index('id="lyrics-fs-source"')
    assert ".lyrics-fs-source {" in page and ".lyrics-fs-source[hidden] { display: none !important; }" in page
    assert 'var lyricsFsSourceEl = $("lyrics-fs-source");' in page
    assert 'function updateLyricsSourceBadge()' in page

    # 2) NetEase 출처 → "NetEase" · YouTube 수동 자막 출처 → "YouTube 자막"
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(source="netease"),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], errors
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-fs-source').hidden") is False
    assert ctx.eval("__text('lyrics-fs-source')") == "NetEase"
    assert ctx.eval("__el('lyrics-fs-source').getAttribute('data-source')") == "netease"
    assert ctx.eval("__el('lyrics-fs-source').getAttribute('aria-label')") == "가사 출처: NetEase"

    mock_cc = dict(mock)
    mock_cc["/api/lyrics"] = _lyrics_synced_mock(source="youtube-cc")
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(page, mock_responses=mock_cc, inner_width=1400)
    assert errors2 == [], errors2
    _lyrics_run_pending(ctx2)
    assert ctx2.eval("__text('lyrics-fs-source')") == "YouTube 자막"
    assert ctx2.eval("__el('lyrics-fs-source').getAttribute('data-source')") == "youtube-cc"

    mock_lrclib = dict(mock)
    mock_lrclib["/api/lyrics"] = _lyrics_synced_mock(source="lrclib")
    ctx3, errors3 = _run_dashboard_boot_in_quickjs(page, mock_responses=mock_lrclib, inner_width=1400)
    assert errors3 == [], errors3
    _lyrics_run_pending(ctx3)
    assert ctx3.eval("__text('lyrics-fs-source')") == "LRCLIB"

    # 3) 가사가 없으면 배지는 숨기고 "찾지 못했어요" 안내
    mock_empty = dict(mock)
    mock_empty["/api/lyrics"] = {"ok": True, "found": False, "synced": False, "lines": [], "plain": "", "source": "netease"}
    ctx4, errors4 = _run_dashboard_boot_in_quickjs(page, mock_responses=mock_empty, inner_width=1400)
    assert errors4 == [], errors4
    _lyrics_run_pending(ctx4)
    assert ctx4.eval("__el('lyrics-fs-source').hidden") is True
    assert ctx4.eval("__text('lyrics-empty')") == "이 곡의 가사를 찾지 못했어요."


def test_dashboard_17_0_lyrics_timeout_error_distinguished_and_auto_retried_once_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.0", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.0", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    ctx.eval(
        "(function () {\n"
        "  window.__origFetch4 = fetch;\n"
        "  window.__lyricsCalls4 = [];\n"
        "  window.__lyricsMode4 = 'reject';\n"
        "  fetch = function (url, opts) {\n"
        "    if (String(url).indexOf('/api/lyrics?') === 0) {\n"
        "      window.__lyricsCalls4.push(String(url));\n"
        "      if (window.__lyricsMode4 === 'reject') { return Promise.reject(new Error('network down')); }\n"
        "      return Promise.resolve({ ok: true, status: 200, json: function () { return Promise.resolve("
        + json.dumps(_lyrics_synced_mock(source="lrclib"), ensure_ascii=False) + "); } });\n"
        "    }\n"
        "    return window.__origFetch4(url, opts);\n"
        "  };\n"
        "})();\n"
    )
    payload2 = _lyrics_playing_status_payload(title="다시 시도 곡", position=0.5)
    ctx.eval("__setMock('/api/status', " + json.dumps(payload2, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)

    # 1) 네트워크 오류는 "가사를 찾지 못했어요" 가 아니라 오류 안내로 구분한다
    assert ctx.eval("__el('lyrics-empty').hidden") is False
    assert ctx.eval("__text('lyrics-empty')") == "가사를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요."
    assert "찾지 못했어요" not in ctx.eval("__text('lyrics-empty')")
    assert len(json.loads(ctx.eval("JSON.stringify(window.__lyricsCalls4)"))) == 1

    # 2) 1.2초 뒤 자동 재시도 타이머가 예약돼 있다 — 그 타이머로 한 번만 부드럽게 다시 불러온다
    retry_count = int(ctx.eval(
        "window.__timers.list.filter(function (t) { return !t.interval && t.ms === 1200; }).length"
    ))
    assert retry_count == 1
    ctx.eval("window.__lyricsMode4 = 'ok';")
    ctx.eval(
        "(function () {\n"
        "  var list = window.__timers.list.slice();\n"
        "  for (var i = 0; i < list.length; i++) {\n"
        "    var t = list[i];\n"
        "    if (!t.interval && t.ms === 1200 && t.fn) { t.fn(); }\n"
        "  }\n"
        "})();\n"
    )
    _lyrics_run_pending(ctx)
    calls_after_retry_ok = json.loads(ctx.eval("JSON.stringify(window.__lyricsCalls4)"))
    # 재시도 원문 요청 + [번역] 이 켜져 있으니 번역 요청이 뒤이어 하나 더 나간다
    assert len(calls_after_retry_ok) == 3
    assert "translate=1" not in calls_after_retry_ok[1] and "translate=1" in calls_after_retry_ok[2]
    assert ctx.eval("__el('lyrics-list').children.length") == 3
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "첫 번째 줄"

    # 3) 계속 실패해도 자동 재시도는 한 번만 — 무한 재시도로 요청을 쏟아내지 않는다
    payload3 = _lyrics_playing_status_payload(title="계속 실패 곡", position=0.5)
    ctx.eval("window.__lyricsMode4 = 'reject';")
    ctx.eval("__setMock('/api/status', " + json.dumps(payload3, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)
    calls_after_first = len(json.loads(ctx.eval("JSON.stringify(window.__lyricsCalls4)")))
    assert calls_after_first == 4
    retry_timers_before = int(ctx.eval(
        "window.__timers.list.filter(function (t) { return !t.interval && t.ms === 1200 && t.fn; }).length"
    ))
    assert retry_timers_before == 2
    ctx.eval(
        "(function () {\n"
        "  var list = window.__timers.list.slice();\n"
        "  for (var i = list.length - 1; i >= 0; i--) {\n"
        "    var t = list[i];\n"
        "    if (!t.interval && t.ms === 1200 && t.fn) { window.clearTimeout(t.id); t.fn(); }\n"
        "  }\n"
        "})();\n"
    )
    _lyrics_run_pending(ctx)
    calls_after_retry = len(json.loads(ctx.eval("JSON.stringify(window.__lyricsCalls4)")))
    assert calls_after_retry == 5
    # 재시도 타이머는 다시 예약되지 않는다 (목록에 남은 새 1200 타이머 0)
    assert int(ctx.eval(
        "window.__timers.list.filter(function (t) { return !t.interval && t.ms === 1200 && t.fn; }).length"
    )) == 0
    assert ctx.eval("__text('lyrics-empty')") == "가사를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요."


# ---------------------------------------------------------------------------
# Bot UI 17.1 — 폰 Termux yt-dlp 수동 자막(ko) 직통 복구 · 가사 요청 25초 대기 · Piped 2초
# ---------------------------------------------------------------------------
def test_lyrics_17_1_piped_stream_extract_exception_falls_back_to_ytdlp_manual_ko_subtitles(monkeypatch, caplog):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    title = "텐코 시부키 - 신의 뜻대로 3D Live Cover"
    artist = "TENKO SHIBUKI"
    vid = "So0ba8NuUq0"
    ko_url = "https://www.youtube.com/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ko = (
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:03.500\n신의 뜻대로\n\n"
        "00:00:03.500 --> 00:00:06.000\n팔백만의 아픔과 슬픔에서\n"
    )
    piped_calls = []
    ytdlp_calls = []

    async def piped_stream_extract_exception(video_id):
        piped_calls.append(video_id)
        raise RuntimeError("StreamExtractException: Failed to extract stream from Piped")

    def fake_ytdlp_probe(video_id):
        ytdlp_calls.append(video_id)
        return {"ko": {"url": ko_url, "ext": "vtt"}}

    async def fake_get_text(url):
        assert url == ko_url
        return vtt_ko

    lrclib_calls = []

    async def fake_lrclib(track, artist_name, duration):
        lrclib_calls.append((track, artist_name))
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 260.0,
            "lines": [{"time": 1.0, "text": "그저 좋은 노래 가사"}], "plain": "그저 좋은 노래 가사",
        }

    async def fake_empty(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_stream_extract_exception)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", fake_ytdlp_probe)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_empty)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_empty)

    # Bot UI 17.2 상수 — Piped 2.0초 · yt-dlp 14.0초 · 커버·라이브 대기 14.5초 · 전체 18초 상한
    assert web_dashboard.YT_CC_PIPED_TIMEOUT_SECONDS == 2.0
    assert web_dashboard.YT_CC_YTDLP_TIMEOUT_SECONDS == 14.0
    assert web_dashboard.YT_CC_YTDLP_WAIT_SECONDS == 14.5
    assert web_dashboard.YT_CC_TIMEOUT_SECONDS == 18.0
    assert web_dashboard.is_youtube_cc_priority_title(title) is True

    caplog.clear()
    with caplog.at_level(logging.INFO):
        result = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 260, video_id=vid))

    # Piped 가 StreamExtractException 으로 실패해도 폰 Termux 의 yt-dlp 수동 ko 자막이 있으면 youtube-cc 가 1순위
    assert result["found"] is True and result["source"] == "youtube-cc"
    assert result["lines"][0] == {"time": 1.0, "text": "신의 뜻대로"}
    assert result["lines"][1] == {"time": 3.5, "text": "팔백만의 아픔과 슬픔에서"}
    assert result["cc_lang"] == "ko" and result["detected_lang"] == "ko"
    assert piped_calls == [vid]
    assert ytdlp_calls == [vid]
    # yt-dlp 로 찾았을 때와 Piped 로 찾았을 때를 Termux 로그 한 줄로 구분한다
    messages = [r.getMessage() for r in caplog.records]
    assert any("YouTube 자막 추출 성공 (yt-dlp): So0ba8NuUq0 ko 2줄" in m for m in messages), messages
    # 수동 자막을 찾은 영상은 6시간 캐시
    assert web_dashboard.YT_CC_CACHE_TTL_SECONDS == 6 * 60 * 60
    assert web_dashboard._YT_CC_CACHE._entries[vid][1] == web_dashboard.YT_CC_CACHE_TTL_SECONDS

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_1_piped_success_logs_piped_source(monkeypatch, caplog):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    vid = "So0ba8NuUq0"
    ko_url = "https://www.youtube.com/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ko = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n신의 뜻대로\n"

    async def piped_ok(video_id):
        return {"ko": {"url": ko_url, "ext": "vtt"}}

    def ytdlp_must_not_run(video_id):
        raise AssertionError("Piped 가 자막을 찾으면 yt-dlp 를 호출하면 안 돼요")

    async def fake_get_text(url):
        return vtt_ko

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_ok)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", ytdlp_must_not_run)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)

    async def empty_lookup(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", empty_lookup)

    caplog.clear()
    with caplog.at_level(logging.INFO):
        res = _asyncio.run(web_dashboard.fetch_lyrics("텐코 시부키 - 신의 뜻대로 3D Live Cover", "TENKO SHIBUKI", 260, video_id=vid))
    assert res["found"] is True and res["source"] == "youtube-cc"
    messages = [r.getMessage() for r in caplog.records]
    assert any("YouTube 자막 추출 성공 (piped): So0ba8NuUq0 ko 1줄" in m for m in messages), messages

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_1_both_piped_and_ytdlp_fail_preserves_parallel_lrclib_and_netease(monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    title = "텐코 시부키 - 신의 뜻대로 3D Live Cover"
    artist = "TENKO SHIBUKI"
    vid = "So0ba8NuUq0"

    async def piped_fail(video_id):
        raise RuntimeError("StreamExtractException")

    def ytdlp_fail(video_id):
        raise RuntimeError("yt-dlp blocked")

    lrclib_state = {"found": True}

    async def fake_lrclib(track, artist_name, duration):
        if not lrclib_state["found"]:
            return web_dashboard._empty_lyrics_result("lrclib")
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 260.0,
            "lines": [{"time": 1.0, "text": "LRCLIB 병렬 가사"}], "plain": "LRCLIB 병렬 가사",
        }

    async def fake_netease(track, artist_name, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "netease", "duration": 260.0,
            "lines": [{"time": 1.0, "text": "NetEase 병렬 가사"}], "plain": "NetEase 병렬 가사",
        }

    async def fake_qq(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result("qq")

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_fail)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", ytdlp_fail)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_qq)

    # 1) Piped 예외 + yt-dlp 예외 → 병렬 LRCLIB 결과를 그대로 돌려준다 (예외 없음)
    out = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 260, video_id=vid))
    assert out["found"] is True and out["source"] == "lrclib"
    assert out["lines"][0]["text"] == "LRCLIB 병렬 가사"

    # 2) LRCLIB 이 비어도 NetEase 결과를 그대로 보존한다
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    lrclib_state["found"] = False
    out2 = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 260, video_id=vid))
    assert out2["found"] is True and out2["source"] == "netease"
    assert out2["lines"][0]["text"] == "NetEase 병렬 가사"
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_1_non_cover_returns_lrclib_fast_and_upgrades_cache_when_ytdlp_lands_late(monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    monkeypatch.setattr(web_dashboard, "YT_CC_PIPED_TIMEOUT_SECONDS", 0.05)

    title = "IU - Love wins all"
    artist = "아이유"
    vid = "dQw4w9WgXcQ"
    ko_url = "https://www.youtube.com/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ko = "WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n너의 승리\n"

    async def piped_empty(video_id):
        return {}

    def slow_ytdlp_probe(video_id):
        time.sleep(0.8)
        return {"ko": {"url": ko_url, "ext": "vtt"}}

    async def fake_get_text(url):
        return vtt_ko

    async def fake_lrclib(track, artist_name, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 200.0,
            "lines": [{"time": 1.0, "text": "그저 한국어 가사 먼저"}], "plain": "그저 한국어 가사 먼저",
        }

    async def fake_empty(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_empty)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", slow_ytdlp_probe)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_empty)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_empty)

    assert web_dashboard.is_youtube_cc_priority_title(title) is False

    async def scenario():
        started = time.monotonic()
        out = await web_dashboard.fetch_lyrics(title, artist, 200, video_id=vid)
        elapsed = time.monotonic() - started
        # 커버·라이브 표기가 없는 곡은 yt-dlp 폴백(8.5초)을 기다리지 않고 일반 가사를 먼저 돌려준다
        assert out["found"] is True and out["source"] == "lrclib"
        assert out["lines"][0]["text"] == "그저 한국어 가사 먼저"
        assert elapsed < 1.0, elapsed
        # yt-dlp 가 뒤늦게 수동 자막을 찾으면 가사 캐시만 youtube-cc 로 조용히 올려 둔다
        await _asyncio.sleep(0.6)
        upgraded = await web_dashboard.fetch_lyrics(title, artist, 200, video_id=vid)
        assert upgraded["found"] is True and upgraded["source"] == "youtube-cc"
        assert upgraded["lines"][0]["text"] == "너의 승리"

    _asyncio.run(scenario())
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_youtube_cc_17_1_probe_retries_with_visionos_player_client_when_default_blocked(monkeypatch, caplog):
    # 1) 기본 클라이언트가 예외로 막히면 --extractor-args youtube:player_client=visionos 로 한 번 더 시도한다
    calls = []

    class FakeYDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            calls.append((url, dict(self.options)))
            if len(calls) == 1:
                raise RuntimeError("Sign in to confirm you're not a bot")
            return {
                "subtitles": {
                    "ko": [{"url": "https://www.youtube.com/api/timedtext?v=So0ba8NuUq0&lang=ko", "ext": "vtt"}],
                    "live_chat": [{"url": "https://example.test/live", "ext": "json3"}],
                },
                "automatic_captions": {
                    "ko": [{"url": "https://example.test/auto-ko", "ext": "vtt"}],
                },
            }

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL))

    caplog.clear()
    with caplog.at_level(logging.INFO):
        got = web_dashboard._youtube_cc_probe_subtitles("So0ba8NuUq0")

    assert set(got) == {"ko"}   # 수동 자막 ko 만 · live_chat · 자동 생성 자막 제외
    assert got["ko"]["url"].endswith("lang=ko") and got["ko"]["ext"] == "vtt"
    assert len(calls) == 2
    assert "extractor_args" not in calls[0][1]
    assert calls[0][1]["skip_download"] is True and calls[0][1]["quiet"] is True
    assert calls[1][1]["extractor_args"] == {"youtube": {"player_client": ["visionos"]}}
    messages = [r.getMessage() for r in caplog.records]
    assert any("visionos 로 재시도" in m for m in messages), messages
    assert any("YouTube 자막 yt-dlp visionos 클라이언트 조회 성공: So0ba8NuUq0 (ko)" in m for m in messages), messages

    # 2) 기본 조회가 빈 자막을 돌려줘도 visionos 로 다시 시도한다
    calls.clear()

    class FakeYDL2:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            calls.append(dict(self.options))
            if "extractor_args" not in self.options:
                return {"subtitles": {}}
            return {"subtitles": {"ko": [{"url": "https://example.test/ko.vtt", "ext": "vtt"}]}}

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=FakeYDL2))
    got2 = web_dashboard._youtube_cc_probe_subtitles("So0ba8NuUq0")
    assert set(got2) == {"ko"} and len(calls) == 2
    assert calls[1]["extractor_args"] == {"youtube": {"player_client": ["visionos"]}}


def test_dashboard_17_1_lyrics_fetch_timeout_raised_to_25s_covers_ytdlp_extraction_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.2", authenticated=True, bot_name="리마인")
    # 1) 정적 확인 — /api/lyrics AbortController 상한이 12초 → 25초
    assert "var LYRICS_FETCH_TIMEOUT_MS = 25000;" in page
    assert "var LYRICS_FETCH_TIMEOUT_MS = 12000;" not in page
    assert "실기기 18.51초" in page

    # 2) 서버 쪽 최악 대기 — 커버·라이브 대기는 Piped 2.0 + 0.5초 여유 + yt-dlp 14.5초(17.0초),
    #    일반 가사 후보 조회는 같은 시각에 병렬로 시작하므로 max(17.0, 9.0) 이 25초 안에 들어온다
    cc_wait_worst = (
        web_dashboard.YT_CC_PIPED_TIMEOUT_SECONDS
        + 0.5
        + web_dashboard.YT_CC_YTDLP_WAIT_SECONDS
    )
    parallel_worst = max(cc_wait_worst, web_dashboard.LYRICS_CANDIDATES_BUDGET_SECONDS)
    assert parallel_worst < 25.0, parallel_worst
    assert web_dashboard.YT_CC_TIMEOUT_SECONDS <= 25.0

    # 3) QuickJS — 가사 요청이 진행 중일 때 걸린 타임아웃 타이머는 12000ms 가 아니라 25000ms 다
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.2", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    ctx.eval(
        "(function () {\n"
        "  window.__origFetch25 = fetch;\n"
        "  window.__lyricsPending25 = [];\n"
        "  fetch = function (url, opts) {\n"
        "    if (String(url).indexOf('/api/lyrics?') === 0) {\n"
        "      var rec = { url: String(url), signal: (opts && opts.signal) || null, resolve: null };\n"
        "      window.__lyricsPending25.push(rec);\n"
        "      return new Promise(function (resolve) { rec.resolve = resolve; });\n"
        "    }\n"
        "    return window.__origFetch25(url, opts);\n"
        "  };\n"
        "})();\n"
    )
    payload2 = _lyrics_playing_status_payload(title="25초 대기 곡", position=0.5)
    ctx.eval("__setMock('/api/status', " + json.dumps(payload2, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)
    assert int(ctx.eval("window.__lyricsPending25.length")) == 1
    assert ctx.eval("window.__lyricsPending25[0].signal && window.__lyricsPending25[0].signal.aborted") is False
    timer_ms = json.loads(ctx.eval(
        "JSON.stringify(window.__timers.list.filter(function (t) { return !t.interval && t.fn; })"
        ".map(function (t) { return t.ms; }))"
    ))
    assert 25000 in timer_ms, timer_ms
    assert 12000 not in timer_ms, timer_ms


# ---------------------------------------------------------------------------
# Bot UI 17.2 — 일본어·외국어 원문(큰 글씨) + 유튜브 ko 수동 자막(아래 사람 번역 · 0.00초 싱크)
#               · yt-dlp 수동 자막 추출 상한 14초 (커버·라이브 대기 14.5초 · 전체 18초)
# ---------------------------------------------------------------------------
def test_lyrics_17_2_so0ba8_ko_manual_cc_plus_japanese_original_hybrid_exact_sync(monkeypatch):
    import asyncio as _asyncio

    # Bot UI 17.2 상한 — S22+ Termux yt-dlp 수동 자막 추출 실측 9~12초(R_B4tmy2DVA)를 14초 안에 받는다
    assert web_dashboard.YT_CC_YTDLP_TIMEOUT_SECONDS == 14.0
    assert web_dashboard.YT_CC_YTDLP_WAIT_SECONDS == 14.5
    assert web_dashboard.YT_CC_TIMEOUT_SECONDS == 18.0
    assert web_dashboard.YT_CC_PIPED_TIMEOUT_SECONDS == 2.0
    assert web_dashboard.YT_CC_PIPED_TIMEOUT_SECONDS + 0.5 + web_dashboard.YT_CC_YTDLP_WAIT_SECONDS < 25.0

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    title = (
        "(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / "
        "텐코 시부키 x 아오쿠모 린 x 하나코 나나 x 유즈하 리코 3D Live Cover"
    )
    artist = "텐코 시부키"
    vid = "So0ba8NuUq0"
    ko_url = "https://www.youtube.com/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ko = (
        "WEBVTT\n\n"
        "00:00:27.078 --> 00:00:30.500\n내 생각대로 되지 않는 것들 투성이\n\n"
        "00:00:31.100 --> 00:00:33.900\n어쩔 수 없이 자책하고 말아\n\n"
        "00:00:34.500 --> 00:00:37.300\n팔백만의 아픔과 슬픔 속에서\n\n"
        "00:00:37.900 --> 00:00:40.800\n도망칠 수 있는 곳을 찾고 있어\n\n"
        "00:01:13.800 --> 00:01:16.000\n신의 뜻대로\n"
    )
    # NetEase 일본어 원문 — 앞머리 제목·가수·작곡 크레딧 줄 + 곡 중간 후렴 神のまにまに
    japanese_original = [
        {"time": 0.0, "text": "神のまにまに"},
        {"time": 0.0, "text": "Dancing Dolls"},
        {"time": 0.0, "text": "작곡: れるりり"},
        {"time": 22.82, "text": "思い通りにいかないことだらけ"},
        {"time": 26.88, "text": "どうしようもなく自己嫌悪"},
        {"time": 30.27, "text": "八百万の痛みや悲しみから"},
        {"time": 33.44, "text": "逃げ込める場所を探してる"},
        {"time": 69.54, "text": "神のまにまに"},
    ]
    piped_calls = []
    ytdlp_calls = []
    netease_calls = []

    async def piped_ko_only(video_id):
        piped_calls.append(video_id)
        return {"ko": {"url": ko_url, "ext": "vtt"}}

    def ytdlp_must_not_run(video_id):
        ytdlp_calls.append(video_id)
        raise AssertionError("Piped 가 ko 수동 자막을 찾으면 yt-dlp 를 호출하면 안 돼요")

    async def fake_get_text(url):
        assert url == ko_url
        return vtt_ko

    async def empty_lookup(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    async def fake_netease(track, artist_name, duration):
        netease_calls.append((track, artist_name))
        return {
            "ok": True, "found": True, "synced": True, "source": "netease", "duration": 259.0,
            "lines": [dict(line) for line in japanese_original],
            "plain": "\n".join(line["text"] for line in japanese_original),
        }

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_ko_only)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", ytdlp_must_not_run)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", empty_lookup)

    result = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 259, video_id=vid))

    # 큰 글씨 = 일본어 원문 · 아래 사람 번역 tr = 유튜브 ko 수동 자막 · 시각 = ko CC 0.00초 싱크
    assert result["found"] is True and result["synced"] is True
    assert result["source"] == "youtube-cc"
    assert result["translation_provider"] == "youtube-cc" and result["translated"] is True
    assert result["detected_lang"] == "ja"
    assert result["lines"][0] == {
        "time": 27.078,
        "text": "思い通りにいかないことだらけ",
        "tr": "내 생각대로 되지 않는 것들 투성이",
    }
    assert [line["time"] for line in result["lines"]] == [27.078, 31.1, 34.5, 37.9, 73.8]
    assert [line["text"] for line in result["lines"]] == [
        "思い通りにいかないことだらけ",
        "どうしようもなく自己嫌悪",
        "八百万の痛みや悲しみから",
        "逃げ込める場所を探してる",
        "神のまにまに",
    ]
    assert [line["tr"] for line in result["lines"]] == [
        "내 생각대로 되지 않는 것들 투성이",
        "어쩔 수 없이 자책하고 말아",
        "팔백만의 아픔과 슬픔 속에서",
        "도망칠 수 있는 곳을 찾고 있어",
        "신의 뜻대로",
    ]
    # 앞머리 제목·가수·크레딧 줄은 걷어 냈지만 곡 중간 후렴 神のまにまに 는 그대로 남는다
    assert "Dancing Dolls" not in result["plain"] and "작곡" not in result["plain"]
    assert result["lines"][4]["text"] == "神のまにまに"
    assert result["hybrid_original_source"] == "netease"
    assert piped_calls == [vid] and ytdlp_calls == []
    assert netease_calls, "병렬 NetEase 원문 조회 결과를 결합해야 해요"

    # '다른 가사'(alt=0) 목록의 첫 후보도 같은 원문+번역 결합 결과여야 한다
    alt0 = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 259, alt=0, video_id=vid))
    assert alt0["found"] is True and alt0["source"] == "youtube-cc"
    assert alt0["lines"][0] == {
        "time": 27.078,
        "text": "思い通りにいかないことだらけ",
        "tr": "내 생각대로 되지 않는 것들 투성이",
    }

    # [번역] 토글을 끄면 .lyric-tr(사람 한국어 번역)만 숨고 큰 일본어 원문이 0.00초 싱크로 남는다
    page = web_dashboard.render_dashboard_html("Bot UI 17.2", authenticated=True, bot_name="리마인")
    assert 'html[data-lyrics-tr="0"] .lyric-tr { display: none !important; }' in page
    assert 'document.documentElement.setAttribute("data-lyrics-tr", lyricsTranslateOn ? "1" : "0");' in page

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_2_korean_original_with_ko_cc_stays_clean_korean(monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    title = "STELLIVE - FANFARE! (Official MV)"
    artist = "스텔라이브"
    vid = "dQw4w9WgXcQ"
    ko_url = "https://www.youtube.com/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ko = (
        "WEBVTT\n\n"
        "00:00:01.000 --> 00:00:03.000\n빛나는 무대 위로\n\n"
        "00:00:04.000 --> 00:00:06.000\n다 같이 소리쳐\n"
    )

    async def piped_ko_only(video_id):
        return {"ko": {"url": ko_url, "ext": "vtt"}}

    async def fake_get_text(url):
        assert url == ko_url
        return vtt_ko

    async def fake_lrclib(track, artist_name, duration):
        return {
            "ok": True, "found": True, "synced": True, "source": "lrclib", "duration": 200.0,
            "lines": [
                {"time": 0.8, "text": "빛나는 무대 위로"},
                {"time": 3.9, "text": "다 같이 소리쳐"},
            ],
            "plain": "빛나는 무대 위로\n다 같이 소리쳐",
        }

    async def empty_lookup(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_ko_only)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", lambda video_id: {})
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", empty_lookup)

    result = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 200, video_id=vid))

    # 한국어 원곡은 결합하지 않는다 — ko 수동 자막 그대로, tr · translation_provider 없음
    assert result["found"] is True and result["source"] == "youtube-cc"
    assert result["lines"] == [
        {"time": 1.0, "text": "빛나는 무대 위로"},
        {"time": 4.0, "text": "다 같이 소리쳐"},
    ]
    assert all("tr" not in line for line in result["lines"])
    assert "translation_provider" not in result
    assert result.get("translated") is not True
    assert result["detected_lang"] == "ko"

    # 제목에 일본어 원제(神のまにまに)가 있어도 외부 가사의 주 언어가 한국어면 결합하지 않는다
    ko_cc_payload = web_dashboard.build_youtube_cc_payload(
        [], [{"start": 1.0, "end": 3.0, "text": "한국어 자막"}], ko_lang="ko"
    )
    korean_original = {
        "ok": True, "found": True, "synced": True, "source": "netease", "duration": 200.0,
        "lines": [{"time": 1.0, "text": "한국어 원곡 가사"}], "plain": "한국어 원곡 가사",
    }
    assert web_dashboard.merge_youtube_cc_ko_with_original(
        ko_cc_payload, korean_original, title="신의 뜻대로 (神のまにまに) 커버"
    ) is None

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_2_fallback_without_foreign_original_keeps_ko_cc_clean(monkeypatch):
    import asyncio as _asyncio

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    title = "출항 (抜錨) COVER"
    artist = "아카네 리제"
    vid = "R_B4tmy2DVA"
    ko_url = "https://www.youtube.com/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ko = "WEBVTT\n\n00:00:05.000 --> 00:00:08.000\n새벽 바다로 나가자\n"

    async def piped_ko_only(video_id):
        return {"ko": {"url": ko_url, "ext": "vtt"}}

    async def fake_get_text(url):
        assert url == ko_url
        return vtt_ko

    async def empty_lookup(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_ko_only)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", lambda video_id: {})
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", empty_lookup)

    result = _asyncio.run(web_dashboard.fetch_lyrics(title, artist, 208, video_id=vid))

    # 원문 가사가 어느 DB 에도 없으면 예전처럼 ko 수동 자막만 깨끗하게 보여 준다
    assert result["found"] is True and result["source"] == "youtube-cc"
    assert result["lines"] == [{"time": 5.0, "text": "새벽 바다로 나가자"}]
    assert "translation_provider" not in result and "tr" not in result["lines"][0]
    assert result["detected_lang"] == "ko" and result.get("cc_ko_only") is True

    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_2_attach_translation_never_overwrites_youtube_cc_tr(monkeypatch):
    import asyncio as _asyncio

    _clear_lyrics_translate_env(monkeypatch)
    web_dashboard.clear_lyrics_translation_cache()

    ko_only = web_dashboard.build_youtube_cc_payload(
        [],
        [
            {"start": 27.078, "end": 30.5, "text": "내 생각대로 되지 않는 것들 투성이"},
            {"start": 31.1, "end": 33.9, "text": "어쩔 수 없이 자책하고 말아"},
        ],
        ko_lang="ko",
    )
    japanese = {
        "ok": True, "found": True, "synced": True, "source": "netease", "duration": 259.0,
        "lines": [
            {"time": 22.82, "text": "思い通りにいかないことだらけ"},
            {"time": 26.88, "text": "どうしようもなく自己嫌悪"},
        ],
        "plain": "思い通りにいかないことだらけ\nどうしようもなく自己嫌悪",
    }
    hybrid = web_dashboard.merge_youtube_cc_ko_with_original(
        ko_only, japanese, title="(4K) 신의 뜻대로 ( 神のまにまに | れるりり) 3D Live Cover"
    )
    assert hybrid is not None and hybrid["translation_provider"] == "youtube-cc"

    async def boom(*args, **kwargs):
        raise AssertionError("사람 번역(tr)이 이미 있으면 기계 번역을 부르면 안 돼요")

    monkeypatch.setattr(web_dashboard, "translate_lyrics_lines", boom)

    attached = _asyncio.run(web_dashboard.attach_lyrics_translation(web_dashboard._copy_lyrics_payload(hybrid)))
    assert attached["translation_provider"] == "youtube-cc"
    assert attached["translated"] is True
    assert attached["lines"] == [
        {"time": 27.078, "text": "思い通りにいかないことだらけ", "tr": "내 생각대로 되지 않는 것들 투성이"},
        {"time": 31.1, "text": "どうしようもなく自己嫌悪", "tr": "어쩔 수 없이 자책하고 말아"},
    ]


def test_pair_original_with_ko_cc_17_2_offset_shift_header_strip_and_dp():
    # 1) 4.26초 느린 커버 시작 · 앞머리 제목/가수/크레딧 줄 제거 · 곡 중간 후렴 神のまにまに 유지
    orig = [
        {"time": 0.0, "text": "神のまにまに"},
        {"time": 0.0, "text": "Dancing Dolls"},
        {"time": 0.0, "text": "작곡: れるりり"},
        {"time": 22.82, "text": "思い通りにいかないことだらけ"},
        {"time": 26.88, "text": "どうしようもなく自己嫌悪"},
        {"time": 69.54, "text": "神のまにまに"},
    ]
    ko = [
        {"time": 27.078, "text": "내 생각대로 되지 않는 것들 투성이"},
        {"time": 31.1, "text": "어쩔 수 없이 자책하고 말아"},
        {"time": 73.8, "text": "신의 뜻대로"},
    ]
    paired = web_dashboard.pair_original_with_ko_cc(
        orig,
        ko,
        title="(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 커버",
        header_names=["神のまにまに", "れるりり"],
    )
    assert paired == [
        {"time": 27.078, "text": "思い通りにいかないことだらけ", "tr": "내 생각대로 되지 않는 것들 투성이"},
        {"time": 31.1, "text": "どうしようもなく自己嫌悪", "tr": "어쩔 수 없이 자책하고 말아"},
        {"time": 73.8, "text": "神のまにまに", "tr": "신의 뜻대로"},
    ]

    # 2) 원문 줄 수가 달라도(원문 한 줄 생략) 순서 지키기 DP 로 맞춘다
    orig2 = [
        {"time": 10.0, "text": "作詞：れるりり"},
        {"time": 20.0, "text": "思い通りにいかないことだらけ"},
        {"time": 24.0, "text": "どうしようもなく自己嫌悪"},
        {"time": 28.0, "text": "八百万の痛みや悲しみから"},
        {"time": 32.0, "text": "逃げ込める場所を探してる"},
    ]
    ko2 = [
        {"time": 24.0, "text": "내 생각대로 되지 않는 것들 투성이"},
        {"time": 28.0, "text": "어쩔 수 없이 자책하고 말아"},
        {"time": 36.0, "text": "도망칠 수 있는 곳을 찾고 있어"},
    ]
    paired2 = web_dashboard.pair_original_with_ko_cc(orig2, ko2, title="神のまにまに", header_names=["神のまにまに"])
    assert [line["time"] for line in paired2] == [24.0, 28.0, 36.0]
    assert [line["text"] for line in paired2] == [
        "思い通りにいかないことだらけ",
        "どうしようもなく自己嫌悪",
        "逃げ込める場所を探してる",
    ]
    assert [line["tr"] for line in paired2] == [
        "내 생각대로 되지 않는 것들 투성이",
        "어쩔 수 없이 자책하고 말아",
        "도망칠 수 있는 곳을 찾고 있어",
    ]

    # 3) 시각이 전혀 맞지 않으면 빈 목록 — 호출부가 ko 자막 단독으로 폴백한다
    assert web_dashboard.pair_original_with_ko_cc(
        [{"time": 100.0, "text": "全然違う歌詞"}, {"time": 110.0, "text": "別の歌詞"}],
        [{"time": 1.0, "text": "전혀 다른 자막"}, {"time": 2.0, "text": "또 다른 자막"}],
    ) == []


# ---------------------------------------------------------------------------
# Bot UI 17.3 — 2단계 번역 엇갈림(춤추는 인형들) 차단 · 1·2단계 캐시 키 통일 · yt-dlp 실패 진단
# ---------------------------------------------------------------------------
def _lyrics_17_3_ko_54_lines():
    first = [
        "내 생각대로 되지 않는 것들 투성이",
        "어쩔 방법도 없이 자기 혐오",
        "수많은 아픔이나 슬픔에서",
        "도망칠 곳을 찾고 있어",
        "차라리 바위 틈에 틀어박혀",
        "달도 태양도 무시하고 자자",
    ]
    lines = []
    for i in range(54):
        text = first[i] if i < len(first) else ("한국어 수동 자막 %d번째 줄" % (i + 1))
        lines.append({"time": round(27.078 + i * 3.2, 3), "text": text})
    return lines


def _lyrics_17_3_netease_79_lines(*, with_tr=True):
    lines = [
        {"time": 0.22, "text": "神のまにまに"},
        {"time": 23.26, "text": "Dancing Dolls"},
        {"time": 23.26, "text": "思い通りに いかないことだらけ"},
    ]
    for i in range(3, 79):
        lines.append({"time": round(24.0 + i * 2.1, 2), "text": "原文の歌詞 %d번째 줄" % (i + 1)})
    if with_tr:
        trs = ["하나님의 뜻대로", "춤추는 인형들", "마음대로 되지 않는 일 투성이"]
        for i, line in enumerate(lines):
            line["tr"] = trs[i] if i < len(trs) else ("일본어 번역 %d번째 줄" % (i + 1))
    return lines


def _dashboard_17_3_capture_lyrics_fetch(ctx):
    """QuickJS 대시보드의 /api/lyrics 요청을 테스트가 직접 이어서 응답하도록 fetch 스텁을 건다."""
    ctx.eval(
        "(function () {\n"
        "  window.__origFetch17_3 = fetch;\n"
        "  window.__lyricsPending17_3 = [];\n"
        "  fetch = function (url, opts) {\n"
        "    if (String(url).indexOf('/api/lyrics?') === 0) {\n"
        "      var rec = { url: String(url), signal: (opts && opts.signal) || null, resolve: null };\n"
        "      window.__lyricsPending17_3.push(rec);\n"
        "      return new Promise(function (resolve) { rec.resolve = resolve; });\n"
        "    }\n"
        "    return window.__origFetch17_3(url, opts);\n"
        "  };\n"
        "  window.__resolveLyricsFetch17_3 = function (idx, body) {\n"
        "    window.__lyricsPending17_3[idx].resolve({ ok: true, status: 200, json: function () { return Promise.resolve(body); } });\n"
        "  };\n"
        "})();\n"
    )


def _dashboard_17_3_trigger_new_track(ctx, title):
    """상태 폴링(1500ms 간격)으로 새 곡을 재생 상태로 만들고, 1단계(/api/lyrics) 요청이 나가게 한다."""
    payload = _lyrics_playing_status_payload(title=title, position=0.8)
    ctx.eval("__setMock('/api/status', " + json.dumps(payload, ensure_ascii=False) + ");")
    ctx.eval(
        "for (var __i = 0; __i < window.__timers.list.length; __i++) {\n"
        "  var __t = window.__timers.list[__i];\n"
        "  if (__t.interval && __t.ms === 1500) { __t.fn(); break; }\n"
        "}\n"
    )
    _lyrics_run_pending(ctx)


def test_dashboard_17_3_mismatched_phase2_translation_never_overlays_wrong_lines_quickjs():
    # 라이브 스크린샷(photo-57a82342) 버그: 1단계 youtube-cc 한국어 54줄 위에 2단계 NetEase 79줄 DeepL 번역이
    #   인덱스로 복사돼 '어쩔 방법도 없이 자기 혐오' 아래 '춤추는 인형들'이 붙던 것을 막는다.
    page = web_dashboard.render_dashboard_html("Bot UI 17.4", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.4", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    _dashboard_17_3_capture_lyrics_fetch(ctx)
    _dashboard_17_3_trigger_new_track(ctx, "(4K) 신의 뜻대로 ( 神のまにまに | れるりり) 3D Live Cover")

    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending17_3.map(function (r) { return r.url; }))"))
    assert len(pending) == 1 and "translate=1" not in pending[0]

    ko_lines = _lyrics_17_3_ko_54_lines()
    phase1 = {
        "ok": True, "found": True, "synced": True, "source": "youtube-cc",
        "cc_ko_only": True, "cc_lang": "ko", "detected_lang": "ko",
        "lines": ko_lines, "plain": "\n".join(line["text"] for line in ko_lines),
    }
    ctx.eval("window.__resolveLyricsFetch17_3(0, " + json.dumps(phase1, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-list').children.length") == 54
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "내 생각대로 되지 않는 것들 투성이"
    assert ctx.eval("__el('lyrics-list').children[1].children[0].textContent") == "어쩔 방법도 없이 자기 혐오"
    assert ctx.eval("__text('lyrics-fs-source')") == "YouTube 자막"

    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending17_3.map(function (r) { return r.url; }))"))
    assert len(pending) == 2 and "translate=1" in pending[1]

    ja_lines = _lyrics_17_3_netease_79_lines(with_tr=True)
    phase2 = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "translated": True, "translation_provider": "deepl", "target_lang": "ko",
        "lines": ja_lines, "plain": "\n".join(line["text"] for line in ja_lines),
    }
    ctx.eval("window.__resolveLyricsFetch17_3(1, " + json.dumps(phase2, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)

    # 1) 1단계 YouTube 자막 54줄이 그대로 남는다 — 다른 출처(NetEase 79줄) 번역을 인덱스로 섞지 않는다
    assert ctx.eval("__el('lyrics-list').children.length") == 54
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 1
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "내 생각대로 되지 않는 것들 투성이"
    assert ctx.eval("__el('lyrics-list').children[1].children.length") == 1
    assert ctx.eval("__el('lyrics-list').children[1].children[0].textContent") == "어쩔 방법도 없이 자기 혐오"
    # 2) '춤추는 인형들' · '하나님의 뜻대로' 같은 DeepL 번역이 어느 줄에도 .lyric-tr 로 붙지 않았다
    bad = ctx.eval(
        "(function () {\n"
        "  var nodes = __el('lyrics-list').children;\n"
        "  for (var i = 0; i < nodes.length; i++) {\n"
        "    var kids = nodes[i].children || [];\n"
        "    for (var j = 1; j < kids.length; j++) {\n"
        "      var t = String(kids[j].textContent || '');\n"
        "      if (t.indexOf('춤추는 인형들') >= 0 || t.indexOf('하나님의 뜻대로') >= 0) { return true; }\n"
        "    }\n"
        "  }\n"
        "  return false;\n"
        "})()"
    )
    assert bad is False
    assert ctx.eval("__el('lyrics-list').children.filter(function (n) { return (n.children || []).length > 1; }).length") == 0
    assert ctx.eval("__el('lyrics-fs-source').getAttribute('data-source')") == "youtube-cc"
    assert ctx.eval("__text('lyrics-fs-source')") == "YouTube 자막"
    # 3) 엇갈린 2단계 응답은 번역 캐시에도 남기지 않는다 — [번역]을 껐다 켜면 다시 요청이 나간다
    ctx.eval("__el('lyrics-tr-toggle-btn').click(); __el('lyrics-tr-toggle-btn').click();")
    _lyrics_run_pending(ctx)
    pending_after = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending17_3.map(function (r) { return r.url; }))"))
    assert len(pending_after) == 3 and "translate=1" in pending_after[2]
    # 1단계와 같은 가사(YouTube 자막 54줄)에 번역이 없는 응답으로 마무리 → 그대로 54줄 유지
    ctx.eval("window.__resolveLyricsFetch17_3(2, " + json.dumps(phase1, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-list').children.length") == 54
    assert ctx.eval("__el('lyrics-list').children.filter(function (n) { return (n.children || []).length > 1; }).length") == 0


def test_dashboard_17_3_matching_phase2_overlays_lyric_tr_reusing_dom_quickjs():
    # 1단계와 2단계가 같은 출처 · 같은 줄 수 · 줄마다 같은 원문이면 예전처럼 기존 줄 노드를 재사용해 .lyric-tr 만 덧붙인다.
    page = web_dashboard.render_dashboard_html("Bot UI 17.4", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.4", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    _dashboard_17_3_capture_lyrics_fetch(ctx)
    _dashboard_17_3_trigger_new_track(ctx, "二曲目 - 君のことが好きだよ")

    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending17_3.map(function (r) { return r.url; }))"))
    assert len(pending) == 1 and "translate=1" not in pending[0]

    raw_body = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "lines": [
            {"time": 1.0, "text": "君のことが好きだよ"},
            {"time": 5.0, "text": "ずっとそばにいて"},
        ],
        "plain": "君のことが好きだよ\nずっとそばにいて",
    }
    ctx.eval("window.__resolveLyricsFetch17_3(0, " + json.dumps(raw_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-list').children.length") == 2
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 1
    ctx.eval("window.__firstLyricNode17_3 = __el('lyrics-list').children[0];")

    pending = json.loads(ctx.eval("JSON.stringify(window.__lyricsPending17_3.map(function (r) { return r.url; }))"))
    assert len(pending) == 2 and "translate=1" in pending[1]

    tr_body = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "translated": True, "translation_provider": "deepl",
        "lines": [
            {"time": 1.0, "text": "君のことが好きだよ", "tr": "너를 좋아해"},
            {"time": 5.0, "text": "ずっとそばにいて", "tr": "계속 곁에 있어 줘"},
        ],
        "plain": "君のことが好きだよ\nずっとそばにいて",
    }
    ctx.eval("window.__resolveLyricsFetch17_3(1, " + json.dumps(tr_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)

    # 다시 그리지 않고 기존 줄 노드에 .lyric-tr 만 덧붙인다
    assert ctx.eval("window.__firstLyricNode17_3 === __el('lyrics-list').children[0]") is True
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 2
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "君のことが好きだよ"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].className") == "lyric-tr"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].textContent") == "너를 좋아해"
    assert ctx.eval("__el('lyrics-list').children[1].children[1].textContent") == "계속 곁에 있어 줘"
    assert ctx.eval("__el('lyrics-fs-source').getAttribute('data-source')") == "netease"
    assert ctx.eval("__text('lyrics-fs-source')") == "NetEase"
    # 같은 가사에 붙인 번역은 다시 [번역]을 켜도 새 요청 없이 그대로 확인된다
    assert len(json.loads(ctx.eval("JSON.stringify(window.__lyricsPending17_3.map(function (r) { return r.url; }))"))) == 2


def test_dashboard_17_3_better_youtube_cc_hybrid_replaces_netease_cleanly_quickjs():
    # 1단계 NetEase(일본어 79줄) → 2단계 YouTube 자막 하이브리드(일본어 원문 + 사람 한국어 번역 54줄)면
    #   인덱스로 섞지 않고 가사 전체를 더 좋은 출처(youtube-cc)로 깨끗하게 다시 그린다.
    page = web_dashboard.render_dashboard_html("Bot UI 17.4", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.4", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    _dashboard_17_3_capture_lyrics_fetch(ctx)
    _dashboard_17_3_trigger_new_track(ctx, "(4K) 신의 뜻대로 3D Live Cover")

    raw_body = {
        "ok": True, "found": True, "synced": True, "source": "netease",
        "lines": [{"time": round(23.26 + i * 2.0, 2), "text": "原文の歌詞 %d" % i} for i in range(79)],
        "plain": "\n".join("原文の歌詞 %d" % i for i in range(79)),
    }
    ctx.eval("window.__resolveLyricsFetch17_3(0, " + json.dumps(raw_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-list').children.length") == 79
    assert ctx.eval("__text('lyrics-fs-source')") == "NetEase"

    hybrid_lines = []
    for i in range(54):
        hybrid_lines.append({
            "time": round(27.078 + i * 3.2, 3),
            "text": "思い通りにいかないことだらけ %d" % i if i else "思い通りにいかないことだらけ",
            "tr": "내 생각대로 되지 않는 것들 투성이 %d" % i if i else "내 생각대로 되지 않는 것들 투성이",
        })
    hybrid_body = {
        "ok": True, "found": True, "synced": True, "source": "youtube-cc",
        "translated": True, "translation_provider": "youtube-cc", "target_lang": "ko",
        "detected_lang": "ja", "hybrid_original_source": "netease",
        "lines": hybrid_lines, "plain": "\n".join(line["text"] for line in hybrid_lines),
    }
    ctx.eval("window.__resolveLyricsFetch17_3(1, " + json.dumps(hybrid_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)

    assert ctx.eval("__el('lyrics-list').children.length") == 54
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 2
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "思い通りにいかないことだらけ"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].className") == "lyric-tr"
    assert ctx.eval("__el('lyrics-list').children[0].children[1].textContent") == "내 생각대로 되지 않는 것들 투성이"
    assert ctx.eval("__el('lyrics-fs-source').getAttribute('data-source')") == "youtube-cc"
    assert ctx.eval("__text('lyrics-fs-source')") == "YouTube 자막"
    assert ctx.eval("__el('lyrics-list').children.filter(function (n) { return (n.children || []).length === 2; }).length") == 54


def test_dashboard_17_3_same_source_different_text_is_not_overlaid_quickjs():
    # 출처와 줄 수가 같아도 줄마다 원문이 다르면(다른 가사 내용) 인덱스로 덮어쓰지 않는다.
    page = web_dashboard.render_dashboard_html("Bot UI 17.4", authenticated=True, bot_name="리마인")
    mock = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.4", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], f"boot threw: {errors}"
    _dashboard_17_3_capture_lyrics_fetch(ctx)
    _dashboard_17_3_trigger_new_track(ctx, "(4K) 신의 뜻대로 3D Live Cover")

    raw_body = {
        "ok": True, "found": True, "synced": True, "source": "youtube-cc",
        "cc_ko_only": True, "cc_lang": "ko", "detected_lang": "ko",
        "lines": [
            {"time": 1.0, "text": "첫째 줄"},
            {"time": 5.0, "text": "둘째 줄"},
            {"time": 9.0, "text": "셋째 줄"},
        ],
        "plain": "첫째 줄\n둘째 줄\n셋째 줄",
    }
    ctx.eval("window.__resolveLyricsFetch17_3(0, " + json.dumps(raw_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-list').children.length") == 3

    text_changed_body = {
        "ok": True, "found": True, "synced": True, "source": "youtube-cc",
        "translated": True, "translation_provider": "deepl",
        "lines": [
            {"time": 1.0, "text": "全然違う歌詞 1", "tr": "전혀 다른 번역 1"},
            {"time": 5.0, "text": "全然違う歌詞 2", "tr": "전혀 다른 번역 2"},
            {"time": 9.0, "text": "全然違う歌詞 3", "tr": "전혀 다른 번역 3"},
        ],
        "plain": "全然違う歌詞 1\n全然違う歌詞 2\n全然違う歌詞 3",
    }
    ctx.eval("window.__resolveLyricsFetch17_3(1, " + json.dumps(text_changed_body, ensure_ascii=False) + ");")
    _lyrics_run_pending(ctx)

    assert ctx.eval("__el('lyrics-list').children.length") == 3
    assert ctx.eval("__el('lyrics-list').children[0].children.length") == 1
    assert ctx.eval("__el('lyrics-list').children[0].children[0].textContent") == "첫째 줄"
    assert ctx.eval("__el('lyrics-list').children[1].children[0].textContent") == "둘째 줄"
    assert ctx.eval("__el('lyrics-list').children.filter(function (n) { return (n.children || []).length > 1; }).length") == 0
    assert ctx.eval("__el('lyrics-fs-source').getAttribute('data-source')") == "youtube-cc"


def test_lyrics_17_3_phase2_translate_uses_cached_phase1_same_source_never_races_api(tmp_path, monkeypatch):
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    web_dashboard.clear_lyrics_translation_cache()

    title = "(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린 3D Live Cover"
    artist = "텐코 시부키 TENKO SHIBUKI"
    vid = "So0ba8NuUq0"
    ko_url = "https://www.youtube.com/api/timedtext?v=" + vid + "&lang=ko"
    vtt_ko = (
        "WEBVTT\n\n"
        "00:00:27.078 --> 00:00:30.500\n내 생각대로 되지 않는 것들 투성이\n\n"
        "00:00:31.169 --> 00:00:33.900\n어쩔 방법도 없이 자기 혐오\n\n"
        "00:00:34.272 --> 00:00:37.000\n수많은 아픔이나 슬픔에서\n"
    )
    ne_state = {
        "lines": [
            {"time": 0.22, "text": "神のまにまに - 初音未来"},
            {"time": 23.26, "text": "思い通りに いかないことだらけ"},
            {"time": 27.09, "text": "どうしようもなく 自己嫌悪"},
            {"time": 30.28, "text": "八百万の 痛みや悲しみから"},
        ]
    }
    counters = {"piped": 0, "ytdlp": 0, "netease": 0, "lrclib": 0, "qq": 0}

    async def piped_probe(video_id):
        counters["piped"] += 1
        if video_id == vid:
            return {"ko": {"url": ko_url, "ext": "vtt"}}
        return {}

    def ytdlp_probe(video_id):
        counters["ytdlp"] += 1
        if video_id == vid:
            raise AssertionError("Piped 가 ko 수동 자막을 찾으면 yt-dlp 를 호출하면 안 돼요")
        return {}

    async def fake_get_text(url):
        assert url == ko_url
        return vtt_ko

    async def fake_lrclib(track, artist_name, duration):
        counters["lrclib"] += 1
        return web_dashboard._empty_lyrics_result("lrclib")

    async def fake_netease(track, artist_name, duration):
        counters["netease"] += 1
        lines = [dict(line) for line in ne_state["lines"]]
        return {
            "ok": True, "found": True, "synced": True, "source": "netease", "duration": 259.0,
            "lines": lines, "plain": "\n".join(line["text"] for line in lines),
        }

    async def fake_qq(track, artist_name, duration):
        counters["qq"] += 1
        return web_dashboard._empty_lyrics_result("qq")

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", piped_probe)
    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles", ytdlp_probe)
    monkeypatch.setattr(web_dashboard, "_yt_cc_http_get_text", fake_get_text)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", fake_lrclib)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", fake_netease)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", fake_qq)

    translate_calls = []

    async def fake_translate_lines(texts, target=web_dashboard.LYRICS_TRANSLATE_TARGET):
        translate_calls.append(list(texts))
        return {
            "ok": True, "translated": True,
            "lines": ["기계 번역 " + str(t) for t in texts],
            "source_lang": "ja", "provider": "deepl", "failed": 0,
        }

    monkeypatch.setattr(web_dashboard, "translate_lyrics_lines", fake_translate_lines)

    # 1·2단계가 같은 조회 캐시 키를 쓴다
    assert web_dashboard.lyrics_lookup_cache_key(title, artist, 259.0, vid) == web_dashboard.lyrics_lookup_cache_key(
        title, artist, 259, vid
    )

    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        q = {"title": title, "artist": artist, "duration": "259", "video_id": vid}
        # Phase 1 — YouTube ko 수동 자막 + 병렬 NetEase 일본어 원문 하이브리드가 첫 응답부터 나온다
        resp1 = await client.get("/api/lyrics", params=q)
        assert resp1.status == 200
        body1 = await resp1.json()
        assert body1["found"] is True and body1["source"] == "youtube-cc"
        assert body1["translation_provider"] == "youtube-cc"
        assert len(body1["lines"]) == 3
        assert body1["lines"][0] == {
            "time": 27.078,
            "text": "思い通りに いかないことだらけ",
            "tr": "내 생각대로 되지 않는 것들 투성이",
        }
        assert counters["piped"] == 1 and counters["ytdlp"] == 0 and counters["netease"] >= 1
        phase1_counters = dict(counters)

        # Phase 2 — translate=1 은 Phase 1 캐시를 그대로 쓴다 (새 Piped/yt-dlp/NetEase 경쟁 0 · 사람 번역 유지)
        q2 = dict(q)
        q2["translate"] = "1"
        resp2 = await client.get("/api/lyrics", params=q2)
        assert resp2.status == 200
        body2 = await resp2.json()
        assert body2["source"] == "youtube-cc" and body2["lines"] == body1["lines"]
        assert body2["translation_provider"] == "youtube-cc"
        assert counters == phase1_counters
        assert translate_calls == []

        # 2) YouTube 자막이 없는 곡 — Phase 1 캐시(NetEase 일본어)만 translate=1 이 그대로 번역한다 (다른 출처 재조회 0)
        web_dashboard.clear_lyrics_cache()
        web_dashboard.clear_youtube_cc_cache()
        web_dashboard.clear_lyrics_translation_cache()
        for key in counters:
            counters[key] = 0
        ne_state["lines"] = [
            {"time": 1.0, "text": "君のことが好きだよ"},
            {"time": 5.0, "text": "ずっとそばにいて"},
        ]
        q3 = {"title": "二曲目 テスト曲", "artist": "테스트", "duration": "200", "video_id": "bbbbbbbbbbb"}
        resp3 = await client.get("/api/lyrics", params=q3)
        body3 = await resp3.json()
        assert body3["source"] == "netease" and len(body3["lines"]) == 2
        assert "tr" not in body3["lines"][0]
        before = dict(counters)
        q4 = dict(q3)
        q4["translate"] = "1"
        resp4 = await client.get("/api/lyrics", params=q4)
        body4 = await resp4.json()
        assert counters == before, (counters, before)
        assert body4["source"] == "netease"
        assert [line["text"] for line in body4["lines"]] == ["君のことが好きだよ", "ずっとそばにいて"]
        assert body4["lines"][0]["tr"] == "기계 번역 君のことが好きだよ"
        assert len(translate_calls) == 1
        assert translate_calls[0] == ["君のことが好きだよ", "ずっとそばにいて"]

    run_with_client(server, scenario)
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()
    web_dashboard.clear_lyrics_translation_cache()


def test_youtube_cc_17_3_probe_failure_reason_logged_and_not_negative_cached(monkeypatch, caplog):
    web_dashboard.clear_youtube_cc_cache()
    web_dashboard.clear_lyrics_cache()

    async def empty_piped(video_id):
        return {}

    monkeypatch.setattr(web_dashboard, "_youtube_cc_probe_subtitles_piped", empty_piped)

    # 1) 두 클라이언트 모두 예외 — 이유를 한 줄로 남기고, 30분 "수동 자막 없음" 캐시로 굳히지 않는다
    class RaisingYDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            raise RuntimeError("Sign in to confirm you're not a bot")

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=RaisingYDL))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        got = web_dashboard._youtube_cc_probe_subtitles("R_B4tmy2DVA")
    assert got == {}
    messages = [r.getMessage() for r in caplog.records]
    assert any(
        "YouTube 자막 yt-dlp 수동 자막 없음(R_B4tmy2DVA)" in m and "RuntimeError: Sign in to confirm" in m
        for m in messages
    ), messages

    out = asyncio.run(web_dashboard.fetch_youtube_cc_lyrics("R_B4tmy2DVA", duration=208))
    assert out["found"] is False and out["source"] == "youtube-cc"
    assert "R_B4tmy2DVA" not in web_dashboard._YT_CC_CACHE._entries

    # 2) 예외 없이 "수동 자막이 진짜 없음"(자동 자막만 있음)이면 예전처럼 30분 부정 캐시
    web_dashboard.clear_youtube_cc_cache()

    class EmptyManualYDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=False):
            return {
                "subtitles": {},
                "automatic_captions": {"en": [{"url": "https://example.test/auto-en", "ext": "vtt"}]},
            }

    monkeypatch.setitem(sys.modules, "yt_dlp", types.SimpleNamespace(YoutubeDL=EmptyManualYDL))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        got2 = web_dashboard._youtube_cc_probe_subtitles("dQw4w9WgXcQ")
    assert got2 == {}
    messages2 = [r.getMessage() for r in caplog.records]
    assert any("자동 생성 자막 1개만 있음" in m for m in messages2), messages2

    out2 = asyncio.run(web_dashboard.fetch_youtube_cc_lyrics("dQw4w9WgXcQ", duration=200))
    assert out2["found"] is False
    assert web_dashboard._YT_CC_CACHE._entries["dQw4w9WgXcQ"][1] == web_dashboard.YT_CC_NEGATIVE_CACHE_TTL_SECONDS
    web_dashboard.clear_youtube_cc_cache()


def test_lyrics_17_3_instrumental_placeholder_treated_as_no_lyrics(monkeypatch, tmp_path):
    # NetEase·QQ 가 연주곡에 넣는 한 줄짜리 안내 문구는 가사가 아니다 — found False + instrumental
    for raw in (
        "[00:00.00]纯音乐，请欣赏\n",
        "[00:00.00]纯音乐\n",
        "[00:00.00]没有填词\n",
        "[00:00.00]instrumental\n",
        "[00:00.00]Instrumental Music\n",
        "[00:00.00]此歌曲为没有填词的纯音乐，请您欣赏\n",
    ):
        payload = web_dashboard._build_external_lyrics_payload(raw, "netease", 180.0)
        assert payload["found"] is False, raw
        assert payload.get("instrumental") is True, raw
        assert payload["lines"] == [] and payload["plain"] == "", raw
        assert payload["source"] == "netease"

    # 진짜 가사는 그대로 가사로 남는다
    real = web_dashboard._build_external_lyrics_payload(
        "[00:01.00]君のことが好きだよ\n[00:05.00]ずっとそばにいて\n", "qq", 200.0
    )
    assert real["found"] is True and not real.get("instrumental")
    assert len(real["lines"]) == 2
    # 두 줄 이상이면 안내 문구가 섞여 있어도 가사로 본다 (한 줄짜리 연주곡 안내만 거절)
    mixed = web_dashboard._build_external_lyrics_payload(
        "[00:01.00]纯音乐，请欣赏\n[00:05.00]君のことが好きだよ\n", "netease", 200.0
    )
    assert mixed["found"] is True and len(mixed["lines"]) == 2

    # fetch_lyrics — NetEase 가 연주곡 안내만 돌려주고 다른 소스가 비면 found False + instrumental
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()

    async def empty_lookup(track, artist_name, duration):
        return web_dashboard._empty_lyrics_result()

    async def netease_instrumental(track, artist_name, duration):
        return web_dashboard._build_external_lyrics_payload("[00:00.00]纯音乐，请欣赏\n", "netease", 200.0)

    monkeypatch.setattr(web_dashboard, "_lookup_lyrics", empty_lookup)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_netease", netease_instrumental)
    monkeypatch.setattr(web_dashboard, "_lookup_lyrics_qq", empty_lookup)

    out = asyncio.run(web_dashboard.fetch_lyrics("연주곡 테스트", "테스트", 200))
    assert out["found"] is False
    assert out.get("instrumental") is True
    assert out["lines"] == [] and out["plain"] == ""
    # 두 번째 요청은 캐시에서도 같은 instrumental 결과
    again = asyncio.run(web_dashboard.fetch_lyrics("연주곡 테스트", "테스트", 200))
    assert again["found"] is False and again.get("instrumental") is True

    # HTTP API 로도 instrumental 이 그대로 내려간다
    bot = DummyBot(tmp_path)
    server = make_server(bot, tmp_path)

    async def scenario(client):
        resp = await client.get("/api/lyrics", params={"title": "연주곡 테스트 2", "artist": "테스트", "duration": "180"})
        assert resp.status == 200
        body = await resp.json()
        assert body["found"] is False and body.get("instrumental") is True

    run_with_client(server, scenario)
    web_dashboard.clear_lyrics_cache()
    web_dashboard.clear_youtube_cc_cache()


def test_dashboard_17_3_instrumental_placeholder_shows_no_lyrics_message_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.4", authenticated=True, bot_name="리마인")
    mock_inst = {
        "/api/status": _lyrics_playing_status_payload(position=1.2),
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.4", "last_seen": None},
        "/api/lyrics": {
            "ok": True, "found": False, "synced": False, "lines": [], "plain": "",
            "source": "netease", "instrumental": True,
        },
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock_inst, inner_width=1400)
    assert errors == [], errors
    _lyrics_run_pending(ctx)
    assert ctx.eval("__el('lyrics-empty').hidden") is False
    assert ctx.eval("__text('lyrics-empty')") == "가사가 없는 연주곡이에요."
    assert ctx.eval("__el('lyrics-list').hidden") is True

    # 연주곡 안내가 아닌 그냥 못 찾음은 예전 안내 그대로
    mock_missing = dict(mock_inst)
    mock_missing["/api/lyrics"] = {
        "ok": True, "found": False, "synced": False, "lines": [], "plain": "", "source": "lrclib",
    }
    ctx2, errors2 = _run_dashboard_boot_in_quickjs(page, mock_responses=mock_missing, inner_width=1400)
    assert errors2 == [], errors2
    _lyrics_run_pending(ctx2)
    assert ctx2.eval("__text('lyrics-empty')") == "이 곡의 가사를 찾지 못했어요."


# ---------------------------------------------------------------------------
# Bot UI 17.4 — 프레임 기준 재생 위치(PlaybackClock) · WS 위치 틱 · 쪼개진 ko 자막 병합
# ---------------------------------------------------------------------------
def test_bot_ui_17_4_build_player_state_uses_frame_clock_over_wall_clock(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path)
    # 벽시계 기준점은 120초 전이지만 실제로 내보낸 프레임은 3개(0.06초)뿐이다
    state.current_started_at = time.monotonic() - 120.0
    clock = bot_module.PlaybackClock(0.0)
    clock.add_bytes(3 * 3840)
    state.playback_clock = clock
    player = web_dashboard.build_player_state(bot, guild.id, guild)
    assert player["position_seconds"] == pytest.approx(0.06, abs=0.001)
    assert player["progress_percent"] == 0

    # 일시정지 중에는 AudioPlayer 가 read() 를 부르지 않으므로 위치가 멈춘다
    vc.playing = False
    vc.paused = True
    frozen = web_dashboard.build_player_state(bot, guild.id, guild)
    assert frozen["is_paused"] is True
    assert frozen["position_seconds"] == pytest.approx(0.06, abs=0.001)
    vc.playing = True
    vc.paused = False

    # seek 직후처럼 시작 오프셋을 옮긴 시계(reset) — 그 위치부터 프레임을 센다
    clock.reset(95.5)
    player = web_dashboard.build_player_state(bot, guild.id, guild)
    assert player["position_seconds"] == pytest.approx(95.5, abs=0.001)
    clock.add_bytes(10 * 3840)
    player = web_dashboard.build_player_state(bot, guild.id, guild)
    assert player["position_seconds"] == pytest.approx(95.7, abs=0.001)


def test_bot_ui_17_4_ws_control_pushes_frame_position_ticks(tmp_path):
    bot, guild, vc, state = make_playing_bot(tmp_path)
    clock = bot_module.PlaybackClock(12.34)
    state.playback_clock = clock
    server = make_server(bot, tmp_path)
    server.WS_POSITION_TICK_SECONDS = 0.05

    async def scenario(client):
        ws = await client.ws_connect("/ws/control")
        await ws.send_json({"type": "subscribe", "guild_id": str(guild.id)})
        assert (await ws.receive_json())["type"] == "subscribed"
        tick = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
        assert tick["type"] == "position"
        assert tick["guild_id"] == str(guild.id)
        assert tick["position_seconds"] == pytest.approx(12.34, abs=0.01)
        assert tick["is_playing"] is True and tick["is_paused"] is False

        # 실제로 내보낸 프레임이 늘면 다음 틱 위치도 따라 늘어난다
        clock.add_bytes(25 * 3840)  # +0.50초
        seen = None
        for _ in range(5):
            seen = await asyncio.wait_for(ws.receive_json(), timeout=2.0)
            if seen.get("type") == "position" and seen["position_seconds"] >= 12.84 - 0.001:
                break
        assert seen["type"] == "position"
        assert seen["position_seconds"] == pytest.approx(12.84, abs=0.01)

        # 일시정지되면 더 이상 위치 틱을 보내지 않는다
        vc.playing = False
        vc.paused = True
        drained = 0
        while drained < 20:
            try:
                await asyncio.wait_for(ws.receive_json(), timeout=0.2)
                drained += 1
            except asyncio.TimeoutError:
                break
        assert drained <= 5
        await ws.close()

    run_with_client(server, scenario)

    # 프레임 시계가 없는 상태(예전 가짜 봇)에서는 위치 틱을 보내지 않는다 — 기존 WS 동작 유지
    bot2, guild2, _vc2, _state2 = make_playing_bot(tmp_path, guild_id=222)
    server2 = make_server(bot2, tmp_path)
    server2.WS_POSITION_TICK_SECONDS = 0.05

    async def scenario_no_clock(client):
        ws = await client.ws_connect("/ws/control")
        await ws.send_json({"type": "subscribe", "guild_id": str(guild2.id)})
        assert (await ws.receive_json())["type"] == "subscribed"
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.receive_json(), timeout=0.3)
        await ws.close()

    run_with_client(server2, scenario_no_clock)


def test_pair_original_with_ko_cc_17_4_merges_orphan_split_ko_cue_into_previous_tr():
    orig = [
        {"time": 10.0, "text": "鏡をみてごらんよ　もうわかるでしょ？"},
        {"time": 14.0, "text": "みんなを照らす光さ"},
        {"time": 18.0, "text": "そうさ　神のまにまに　みんなありがと"},
        {"time": 24.5, "text": "やっぱり地球を愛してる"},
        {"time": 29.0, "text": "花を咲かそう　大きな花を"},
    ]
    ko = [
        {"time": 10.1, "text": "거울을 보렴, 이미 알고 있잖아?"},
        {"time": 14.1, "text": "모두를 비추는 빛이야"},
        {"time": 18.0, "text": "그래"},
        {"time": 19.4, "text": "신의 뜻대로 모두 고마워"},
        {"time": 24.6, "text": "역시 지구를 사랑하고 있어"},
        {"time": 29.1, "text": "꽃을 피우자 커다란 꽃을"},
    ]
    paired = web_dashboard.pair_original_with_ko_cc(
        orig, ko, title="신의 뜻대로", header_names=["神のまにまに"]
    )
    # 쪼개진 '신의 뜻대로 모두 고마워' 는 한국어 전용 큰 줄로 튀어나오지 않고
    # 직전 일본어 원문 줄의 tr 에 합쳐진다 ('그래 신의 뜻대로 모두 고마워')
    assert [line["text"] for line in paired] == [line["text"] for line in orig]
    assert [line["time"] for line in paired] == [10.1, 14.1, 18.0, 24.6, 29.1]
    target = [line for line in paired if "神のまにまに" in line["text"]][0]
    assert target["tr"] == "그래 신의 뜻대로 모두 고마워"
    assert paired[3]["tr"] == "역시 지구를 사랑하고 있어"
    assert paired[4]["tr"] == "꽃을 피우자 커다란 꽃을"

    # 간격이 3.0초를 넘으면(직전 매칭 cue 와 3.6초) 예전처럼 한국어 줄로 남는다
    ko_far = [dict(cue) for cue in ko]
    ko_far[3]["time"] = 21.6
    paired_far = web_dashboard.pair_original_with_ko_cc(
        orig, ko_far, title="신의 뜻대로", header_names=["神のまにまに"]
    )
    assert len(paired_far) == 6
    assert paired_far[3] == {"time": 21.6, "text": "신의 뜻대로 모두 고마워"}
    assert paired_far[2]["tr"] == "그래"

    # 쪼개진 조각이 여러 개면 직전 일본어 줄 tr 에 차례로 이어 붙는다
    ko_multi = [
        {"time": 10.1, "text": "거울을 보렴, 이미 알고 있잖아?"},
        {"time": 14.1, "text": "모두를 비추는 빛이야"},
        {"time": 18.0, "text": "그래"},
        {"time": 19.4, "text": "신의 뜻대로"},
        {"time": 20.7, "text": "모두 고마워"},
        {"time": 24.6, "text": "역시 지구를 사랑하고 있어"},
        {"time": 29.1, "text": "꽃을 피우자 커다란 꽃을"},
    ]
    paired_multi = web_dashboard.pair_original_with_ko_cc(
        orig, ko_multi, title="신의 뜻대로", header_names=["神のまにまに"]
    )
    assert [line["text"] for line in paired_multi] == [line["text"] for line in orig]
    target_multi = [line for line in paired_multi if "神のまにまに" in line["text"]][0]
    assert target_multi["tr"] == "그래 신의 뜻대로 모두 고마워"


def test_dashboard_17_4_position_tick_and_snapshot_reanchor_quickjs():
    page = web_dashboard.render_dashboard_html("Bot UI 17.4", authenticated=True, bot_name="리마인")
    assert "function applyPositionTick(msg)" in page
    assert 'msg.type === "position"' in page
    assert "applyPositionTick(msg);" in page

    payload = _lyrics_playing_status_payload(position=10.0)
    mock = {
        "/api/status": payload,
        "/api/changelog": {"ok": True, "entries": [], "latest_version": "17.4", "last_seen": None},
        "/api/lyrics": _lyrics_synced_mock(),
    }
    ctx, errors = _run_dashboard_boot_in_quickjs(page, mock_responses=mock, inner_width=1400)
    assert errors == [], errors
    _lyrics_run_pending(ctx)

    # 1) 첫 상태 스냅샷(10.0초) — 가사 줄 시각 1.0 · 5.5 · 12.0 중 두 번째 줄이 활성
    assert ctx.eval("__text('elapsed')") == "0:10"
    assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is True

    # 가짜 WebSocket 인스턴스 목록을 만들고, 부트 직후 예약된 재연결 타이머(500ms)를 실행해
    # connectControlWs() 가 새 FakeWebSocket 을 만들게 한다 (wsIsOpen() 도 true 가 된다)
    ctx.eval(
        "(function () {"
        "  globalThis.__WS_INSTANCES__ = [];"
        "  window.__WS_INSTANCES__ = globalThis.__WS_INSTANCES__;"
        "  var list = window.__timers.list.slice();"
        "  for (var i = 0; i < list.length; i++) {"
        "    if (!list[i].interval && list[i].ms === 500) { list[i].fn(); break; }"
        "  }"
        "})();"
    )
    assert ctx.eval("window.__WS_INSTANCES__.length") == 1
    assert ctx.eval("typeof window.__WS_INSTANCES__[0].onmessage") == "function"

    # 2) 0.5초 WS 위치 틱(13.5초) → 표시 시간·슬라이더·가사 활성 줄이 그 위치로 간다
    ctx.eval(
        "window.__WS_INSTANCES__[0].onmessage({ data: JSON.stringify({"
        "type: 'position', guild_id: '1', position_seconds: 13.5,"
        " is_playing: true, is_paused: false}) });"
    )
    assert ctx.eval("__text('elapsed')") == "0:13"
    assert ctx.eval("__el('seek-slider').value") == "13.5"
    ctx.eval(
        "globalThis.__lyricsTickTimer = null;"
        "for (var __ti = 0; __ti < window.__timers.list.length; __ti++) {"
        "  var __t = window.__timers.list[__ti];"
        "  if (__t.interval && __t.ms === 250) { globalThis.__lyricsTickTimer = __t; break; }"
        "}"
        "globalThis.__lyricsTickTimer.fn();"
    )
    assert ctx.eval("__el('lyrics-list').children[2].classList.contains('is-active')") is True
    assert ctx.eval("__el('lyrics-list').children[1].classList.contains('is-active')") is False

    # 3) 같은 곡의 상태 스냅샷이 0.4초만 다른 위치(13.9초)로 와도 항상 다시 기준을 잡는다
    #    (예전엔 2.5초 넘게 어긋났을 때만 맞춰, 폴링 사이 벽시계 보간이 곡 후반으로 갈수록 앞서갔다)
    payload2 = _lyrics_playing_status_payload(position=13.9)
    ctx.eval(
        "window.__WS_INSTANCES__[0].onmessage({ data: JSON.stringify({"
        "type: 'status', guild_id: '1', status: " + json.dumps(payload2, ensure_ascii=False) + "}) });"
    )
    assert ctx.eval("__el('seek-slider').value") == "13.9"
    assert ctx.eval("__text('elapsed')") == "0:13"

    # 4) 탐색(드래그·요청 대기) 중에는 위치 틱이 표시 위치를 되돌리지 않는다
    ctx.eval("__el('seek-slider').dispatchEvent({ type: 'input', target: __el('seek-slider') })")
    ctx.eval(
        "window.__WS_INSTANCES__[0].onmessage({ data: JSON.stringify({"
        "type: 'position', guild_id: '1', position_seconds: 5.0,"
        " is_playing: true, is_paused: false}) });"
    )
    assert ctx.eval("__el('seek-slider').value") == "13.9"

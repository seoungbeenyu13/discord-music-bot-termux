import asyncio
import hmac
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import bot as bot_module  # noqa: E402
import web_dashboard  # noqa: E402

GIB = 1024 ** 3
SECRET_PASSWORD = "test-dashboard-pw-123"
SECRET_TOKEN_SENTINEL = "SENTINEL-DISCORD-BOT-TOKEN-XYZ-999"


# ---------------------------------------------------------------------------
# 가짜 봇 · 소켓 · 대시보드 헬퍼
# ---------------------------------------------------------------------------
class FakeVoiceClient:
    def __init__(
        self,
        guild,
        channel_name: str = "음성방",
        connected: bool = True,
        playing: bool = True,
        paused: bool = False,
    ) -> None:
        self.guild = guild
        self.channel = types.SimpleNamespace(name=channel_name)
        self.connected = connected
        self.playing = playing
        self.paused = paused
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

    async def disconnect(self, force: bool = False):
        self.calls.append(("disconnect", force))
        self.connected = False
        self.playing = False
        self.paused = False
        self.guild.voice_client = None


class FakeGuild:
    def __init__(self, guild_id: int, name: str = "춘천 서버", voice_client=None) -> None:
        self.id = guild_id
        self.name = name
        self.voice_client = voice_client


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

    def _cleanup_tracks(self, tracks):
        self.cleaned_tracks.extend(tracks)

    def cancel_pending_player_update(self, state):
        self.cancelled_states.append(state)


def make_track(title: str):
    return bot_module.Track(
        title=title,
        stream_url="",
        webpage_url="",
        duration=180.0,
        requester=None,
    )


def make_playing_bot(tmp_path, guild_id: int = 1234567890123456789, queue_size: int = 7):
    guild = FakeGuild(guild_id, name="춘천 서버")
    vc = FakeVoiceClient(guild, channel_name="노래방", playing=True, paused=False)
    guild.voice_client = vc
    bot = DummyBot(tmp_path, guilds=[guild])
    state = bot_module.GuildState(guild.id)
    state.current = make_track("아이유 - 좋은날")
    state.current_source = object()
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

    # WEB_DASHBOARD_PASSWORD 가 있으면 파일보다 우선한다
    env_password, env_created, env_used = web_dashboard.load_or_create_dashboard_secret(
        str(path), environ={"WEB_DASHBOARD_PASSWORD": "my-own-password"}
    )
    assert env_password == "my-own-password"
    assert env_created is False
    assert env_used is True
    assert path.read_text(encoding="utf-8").strip() == password

    # 새로 만든 랜덤 비밀번호는 매번 달라야 한다
    other_path = tmp_path / "other" / ".dashboard_secret"
    other_path.parent.mkdir()
    other, other_created, _ = web_dashboard.load_or_create_dashboard_secret(
        str(other_path), environ={}
    )
    assert other_created is True
    assert other != password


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
    assert 0 < fresh_expiry - int(time.time()) <= 7 * 24 * 3600


# ---------------------------------------------------------------------------
# 인증 · 페이지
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
    monkeypatch.setattr(bot_module, "read_battery_status", forbidden_reader("battery"))
    server = make_server(bot, tmp_path)

    async def scenario(client):
        # GET / → 로그인으로 튕기지 않고 공개 대시보드를 바로 보여 준다
        resp = await client.get("/", allow_redirects=False)
        assert resp.status == 200
        assert resp.content_type == "text/html"
        assert "no-store" in resp.headers["Cache-Control"]
        page = await resp.text()
        assert "Bot UI 11.1" in page
        assert "관리자 로그인" in page
        assert 'href="/login"' in page
        assert "🔒 관리자 로그인 후 볼 수 있어요" in page
        for label in (
            "5초",
            "재생 중",
            "일시정지",
            "스킵",
            "나가기",
            "viewport",
            "prefers-color-scheme",
        ):
            assert label in page, label
        # 공개 화면에는 관리자 전용 카드·제어와 비밀값이 없다
        for hidden in (
            "배터리",
            "RAM",
            "저장공간",
            "battery",
            "ram-main",
            "disk-main",
            "shutdown-text",
            "로그아웃",
            "confirm-box",
            "restart-btn",
            "update-btn",
            "봇 재시작",
            "업데이트",
            SECRET_PASSWORD,
            SECRET_TOKEN_SENTINEL,
        ):
            assert hidden not in page, hidden
        assert "window.confirm" not in page
        assert "<script src" not in page
        assert "http://" not in page and "https://" not in page

        # GET /api/status → 200, 공개 필드만 내려 준다
        status_resp = await client.get("/api/status")
        assert status_resp.status == 200
        assert status_resp.content_type == "application/json"
        raw_text = await status_resp.text()
        payload = json.loads(raw_text)
        assert payload["ok"] is True
        assert payload["authenticated"] is False
        assert payload["version"] == "Bot UI 11.1"
        assert payload["ping_ms"] == 42
        assert payload["ping_text"] == "42 ms"
        assert payload["uptime_text"] == "1시간 2분"
        assert payload["guild_count"] == 1
        assert payload["connected_voice_count"] == 1
        assert payload["playing_count"] == 1
        assert len(payload["players"]) == 1
        player = payload["players"][0]
        assert player["guild_id"] == str(guild.id)
        assert player["now_playing"] == "아이유 - 좋은날"
        assert player["queue_count"] == 7
        assert player["queue_preview"] == [f"대기곡 {i}" for i in range(1, 6)]

        # 민감·관리자 필드는 아예 없다
        for key in (
            "battery",
            "ram",
            "disk",
            "last_shutdown_text",
            "allowed_users",
        ):
            assert key not in payload, key
        for secret_text in (
            "battery",
            "allowed_users",
            "last_shutdown",
            "DISCORD_TOKEN",
            SECRET_PASSWORD,
            SECRET_TOKEN_SENTINEL,
        ):
            assert secret_text not in raw_text, secret_text
        # 비인증 응답은 하드웨어(배터리·RAM·저장공간)를 읽지도 않는다
        assert hardware_reads == []

        # 로그인 페이지는 남아 있고, 틀린 비밀번호는 401
        login_page = await client.get("/login")
        assert login_page.status == 200
        text = await login_page.text()
        assert "Bot UI 대시보드" in text
        assert 'name="password"' in text
        assert 'action="/login"' in text
        assert 'href="/"' in text  # 공개 대시보드로 돌아가기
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


def test_login_success_issues_cookie_and_status_hides_secrets(tmp_path, monkeypatch):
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
        assert payload["version"] == "Bot UI 11.1"
        assert payload["ping_ms"] == 42
        assert payload["ping_text"] == "42 ms"
        assert payload["uptime_text"] == "1시간 2분"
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

        # 공통 허용 사용자 = 주인 + 파일 + 환경변수
        expected_allowed = [
            str(uid)
            for uid in sorted([111222333444555666, 555444333222111000, 777, 888])
        ]
        assert payload["allowed_users"] == expected_allowed

        # 비밀값은 응답 어디에도 없다
        assert SECRET_PASSWORD not in raw_text
        assert SECRET_TOKEN_SENTINEL not in raw_text
        assert "DISCORD_TOKEN" not in raw_text
        assert "cookie" not in payload

        # 대시보드 HTML (관리자 로그인 상태 → 전체 화면)
        page_resp = await client.get("/")
        assert page_resp.status == 200
        page = await page_resp.text()
        assert "Bot UI 11.1" in page
        assert SECRET_PASSWORD not in page
        assert SECRET_TOKEN_SENTINEL not in page
        for label in (
            "배터리",
            "RAM",
            "저장공간",
            "디스코드 핑",
            "업타임",
            "음성 / 서버",
            "재생 중",
            "일시정지",
            "스킵",
            "나가기",
            "봇 재시작",
            "업데이트",
            "로그아웃",
            "관리자",
            "admin-badge",
            "5초",
            "confirm-box",
            "confirm-yes",
            "confirm-no",
            "prefers-color-scheme",
            "viewport",
        ):
            assert label in page, label
        # 관리자 화면에는 잠금 안내·관리자 로그인 버튼이 없다
        assert "관리자 로그인" not in page
        assert "🔒 관리자 로그인 후 볼 수 있어요" not in page
        # confirm() 팝업을 쓰지 않고, 외부 CDN·외부 스크립트가 없다
        assert "window.confirm" not in page
        assert "confirm(" not in page
        assert "<script src" not in page
        assert "cdn." not in page.lower()
        assert "http://" not in page and "https://" not in page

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
        assert "관리자 로그인" in page
        assert "로그아웃" not in page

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


def test_public_status_payload_omits_admin_fields_and_skips_hardware(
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
    monkeypatch.setattr(bot_module, "read_battery_status", boom("battery"))
    bot, _guild, _vc, _state = make_playing_bot(tmp_path)

    payload = web_dashboard.build_status_payload(bot, authenticated=False)
    assert payload["authenticated"] is False
    assert payload["version"] == "Bot UI 11.1"
    assert payload["playing_count"] == 1
    for key in web_dashboard.ADMIN_STATUS_FIELDS:
        assert key not in payload
    for key in ("battery", "ram", "disk", "last_shutdown_text", "allowed_users"):
        assert key not in payload
    assert reads == []


# ---------------------------------------------------------------------------
# 제어 API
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
        return 0, "Updating 111..222\nFast-forward\n", ""

    monkeypatch.setattr(bot_module, "run_git_fetch_with_progress", fake_fetch)
    monkeypatch.setattr(bot_module, "is_head_equal_to_fetch_head", fake_head_equal)
    monkeypatch.setattr(bot_module, "_run_git", fake_run_git)

    async def scenario(client):
        assert (await do_login(client)).status == 303
        resp = await client.post("/api/action", json={"action": "update"})
        assert resp.status == 200
        await asyncio.sleep(0.1)
        assert git_calls == [["merge", "--ff-only", "FETCH_HEAD"]]
        assert bot.restart_calls == 1
        assert server._maintenance_busy is False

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
    assert result == {"ok": False, "stage": "fetch", "detail": "git을 찾을 수 없어요"}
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
                assert "관리자 로그인" in await resp.text()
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
# Cloudflare 터널 스크립트 · 문서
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

    env_example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    for name in (
        "WEB_DASHBOARD_ENABLED",
        "WEB_DASHBOARD_HOST",
        "WEB_DASHBOARD_PORT",
        "WEB_DASHBOARD_PASSWORD",
        "Bot UI 11.1",
    ):
        assert name in env_example

    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    for phrase in (
        "start_dashboard_tunnel.sh",
        "WEB_DASHBOARD_PASSWORD",
        "WEB_DASHBOARD_ENABLED",
        "WEB_DASHBOARD_HOST",
        "WEB_DASHBOARD_PORT",
        "cloudflared",
        "trycloudflare.com",
        "Bot UI 11.1",
        "web_dashboard.py",
        "공개 / 관리자 권한 분리",
        "관리자 로그인",
        "authenticated: false",
        "401 Unauthorized",
    ):
        assert phrase in readme

    zip_path = PROJECT_ROOT.parent / "discord-music-bot-termux.zip"
    if zip_path.exists():
        import zipfile

        names = set(zipfile.ZipFile(zip_path).namelist())
        assert "discord-music-bot-termux/web_dashboard.py" in names
        assert "discord-music-bot-termux/start_dashboard_tunnel.sh" in names
"""🌐 Bot UI 실시간 웹 대시보드 (aiohttp.web 내장 · 추가 pip 패키지 없음).

`discord.py` 가 이미 의존하는 `aiohttp` 만으로 동작하는 작은 웹 서버예요.
- 공개 대시보드 (`GET /`) — 로그인 없이 핑·업타임·재생곡·대기열과 스킵·일시정지/재개·나가기
- 관리자 로그인 (`GET /login`, `POST /login`, `POST /logout`) + HMAC 서명 세션 쿠키(7일)
- 실시간 상태 API (`GET /api/status`) — 공개 필드는 누구나, 배터리·RAM·저장공간·이전 꺼짐·허용 사용자는 관리자만
- 제어 API (`POST /api/action`) — 스킵 · 일시정지/재개 · 나가기(공개) · 재시작 · 업데이트(관리자 전용, 미인증 시 401)
- 모바일·PC 반응형 단일 HTML 페이지 (`GET /`) — 외부 CDN 없음

봇 본체(`bot.py`)는 `setup_hook()` 에서 `DashboardServer.start()` 를 부르고
`close()` 에서 `stop()` 으로 깔끔하게 정리해요. 포트 바인딩에 실패해도 봇은 계속 실행됩니다.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import math
import os
import secrets as secrets_module
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from aiohttp import web

logger = logging.getLogger("music-bot")

# ---------------------------------------------------------------------------
# 설정 값 (환경변수는 .env / Termux 셸에서 바꿀 수 있어요)
# ---------------------------------------------------------------------------
DEFAULT_DASHBOARD_HOST = "127.0.0.1"   # cloudflared 뒤에서 안전하게 (집 와이파이 직접 접속은 0.0.0.0)
DEFAULT_DASHBOARD_PORT = 8080
DEFAULT_SECRET_FILENAME = ".dashboard_secret"
DISABLED_ENV_VALUES = {"0", "false", "off", "no", "n", "꺼짐", "아니오", "아니"}

DASHBOARD_LOGIN_PATH = "/login"
DASHBOARD_LOGOUT_PATH = "/logout"
SESSION_COOKIE_NAME = "botui_dashboard_session"
SESSION_TTL_SECONDS = 7 * 24 * 60 * 60          # 7일
SESSION_MESSAGE_PREFIX = "botui-dashboard-session"
RANDOM_PASSWORD_BYTES = 12                      # token_urlsafe(12) → 16글자 랜덤 비밀번호

AUTO_REFRESH_SECONDS = 5
QUEUE_PREVIEW_LIMIT = 5

# 로그인 실패 시 무차별 대입을 늦추는 짧은 지연(초). 테스트에서는 0으로 바꿔요.
LOGIN_FAILURE_DELAY_SECONDS = 0.25
# 제어 응답을 먼저 돌려준 뒤 재시작·업데이트를 시작하기까지의 여유(초)
RESTART_DELAY_SECONDS = 0.3
UPDATE_DELAY_SECONDS = 0.2

MAX_REQUEST_BODY_BYTES = 64 * 1024
MAX_TEXT_LENGTH = 120

ALLOWED_ACTIONS = ("skip", "toggle_pause", "leave", "restart", "update")
GUILD_ACTIONS = ("skip", "toggle_pause", "leave")
EVENT_LOOP_ACTIONS = ("restart", "update")

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; img-src 'self' data:; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
}

# aiohttp 앱 상태 키 (문자열 키 대신 AppKey 사용)
DASHBOARD_SECRET_KEY = web.AppKey("dashboard_secret", str)
DASHBOARD_SERVER_KEY = web.AppKey("dashboard_server", object)


def _bot_module():
    """`bot` 모듈을 늦게 가져온다 (순환 import 방지)."""
    import bot as bot_module
    return bot_module


def resolve_dashboard_secret_path(base_dir: Optional[str] = None) -> str:
    """`.dashboard_secret` 파일 경로. 기본은 `web_dashboard.py` 옆 폴더예요."""
    root = base_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(root, DEFAULT_SECRET_FILENAME)


# ---------------------------------------------------------------------------
# 환경변수 해석
# ---------------------------------------------------------------------------
def resolve_dashboard_enabled(environ=None) -> bool:
    """`WEB_DASHBOARD_ENABLED` (기본 1). 0·false·off 등이면 비활성."""
    env = os.environ if environ is None else environ
    raw = (env.get("WEB_DASHBOARD_ENABLED") or "").strip().lower()
    if not raw:
        return True
    return raw not in DISABLED_ENV_VALUES


def resolve_dashboard_host(environ=None) -> str:
    """`WEB_DASHBOARD_HOST` (기본 127.0.0.1 — cloudflared 터널 뒤에서 안전)."""
    env = os.environ if environ is None else environ
    host = (env.get("WEB_DASHBOARD_HOST") or "").strip()
    return host or DEFAULT_DASHBOARD_HOST


def resolve_dashboard_port(environ=None) -> int:
    """`WEB_DASHBOARD_PORT` (기본 8080). 1~65535 밖이거나 숫자가 아니면 기본값."""
    env = os.environ if environ is None else environ
    raw = (env.get("WEB_DASHBOARD_PORT") or "").strip()
    try:
        port = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_DASHBOARD_PORT
    if port < 1 or port > 65535:
        return DEFAULT_DASHBOARD_PORT
    return port


def generate_dashboard_password() -> str:
    """안전한 랜덤 비밀번호 만들기 (URL-safe 16글자)."""
    return secrets_module.token_urlsafe(RANDOM_PASSWORD_BYTES)


def load_or_create_dashboard_secret(
    path: Optional[str] = None, environ=None
) -> Tuple[str, bool, bool]:
    """대시보드 비밀번호를 정한다 — (비밀번호, 새로 만듦, 환경변수 값 사용) 반환.

    우선순위: `WEB_DASHBOARD_PASSWORD` 환경변수 → `.dashboard_secret` 파일 →
    새 랜덤 비밀번호를 만들어 `.dashboard_secret` 에 저장(권한 600).
    """
    env = os.environ if environ is None else environ
    env_password = (env.get("WEB_DASHBOARD_PASSWORD") or "").strip()
    if env_password:
        return env_password, False, True

    target = path or resolve_dashboard_secret_path()
    saved = ""
    try:
        with open(target, "r", encoding="utf-8") as fh:
            saved = fh.read().strip()
    except (OSError, UnicodeDecodeError):
        saved = ""
    if saved:
        return saved, False, False

    password = generate_dashboard_password()
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            fh.write(password + "\n")
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass
        os.replace(temp_path, target)
    except OSError:
        logger.warning("웹 대시보드 비밀번호를 %s 에 저장하지 못했어요.", target)
        try:
            os.remove(temp_path)
        except OSError:
            pass
    return password, True, False


# ---------------------------------------------------------------------------
# 인증 (상수 시간 비밀번호 비교 · HMAC 서명 세션 쿠키)
# ---------------------------------------------------------------------------
def verify_password(candidate: Optional[str], expected: str) -> bool:
    """비밀번호를 `hmac.compare_digest`(상수 시간)로 비교한다."""
    if not isinstance(candidate, str) or not isinstance(expected, str) or not expected:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _session_signature(secret: str, expiry: int) -> str:
    message = f"{SESSION_MESSAGE_PREFIX}:{expiry}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def create_session_token(
    secret: str, now: Optional[float] = None, ttl: int = SESSION_TTL_SECONDS
) -> str:
    """`만료시각.서명` 형태의 세션 토큰(쿠키 값)을 만든다."""
    current = time.time() if now is None else float(now)
    expiry = int(current) + int(ttl)
    return f"{expiry}.{_session_signature(secret, expiry)}"


def verify_session_token(
    token: Optional[str], secret: str, now: Optional[float] = None
) -> bool:
    """세션 토큰의 서명·만료를 확인한다 (서명 비교는 상수 시간)."""
    if not token or not isinstance(token, str) or not secret:
        return False
    expiry_text, dot, signature = token.partition(".")
    if not dot or not expiry_text.isdigit() or not signature:
        return False
    expiry = int(expiry_text)
    current = time.time() if now is None else float(now)
    if expiry < int(current):
        return False
    expected = _session_signature(secret, expiry)
    return hmac.compare_digest(signature, expected)


def is_secure_request(request: web.Request) -> bool:
    """HTTPS(또는 cloudflared 가 붙이는 `X-Forwarded-Proto: https`)인지."""
    try:
        if request.secure:
            return True
        forwarded = request.headers.get("X-Forwarded-Proto", "")
        return forwarded.split(",")[0].strip().lower() == "https"
    except Exception:
        return False


def is_authenticated(request: web.Request) -> bool:
    secret = request.app.get(DASHBOARD_SECRET_KEY) or ""
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    return verify_session_token(cookie, secret)


# ---------------------------------------------------------------------------
# 상태 스냅샷 (GET /api/status 응답)
# ---------------------------------------------------------------------------
def _short_text(value: Any, limit: int = MAX_TEXT_LENGTH) -> str:
    text = str(value if value is not None else "").strip()
    return text[:limit] if len(text) > limit else text


def _safe_title(text: Any, limit: int = MAX_TEXT_LENGTH) -> str:
    bot_mod = _bot_module()
    safe = getattr(bot_mod, "safe_title", None)
    raw = str(text if text is not None else "")
    try:
        if callable(safe):
            return _short_text(safe(raw, limit), limit)
    except Exception:
        pass
    return _short_text(raw, limit)


def _call_bool(obj: Any, name: str) -> bool:
    fn = getattr(obj, name, None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _coerce_latency_ms(latency: Any) -> Optional[int]:
    if latency is None:
        return None
    try:
        millis = float(latency) * 1000.0
    except (TypeError, ValueError):
        return None
    if not math.isfinite(millis) or millis < 0:
        return None
    return int(round(millis))


def build_ram_payload(memory: Optional[Tuple[int, int]]) -> Dict[str, Any]:
    """`read_meminfo()` 결과를 상태 카드용 dict 로 바꾼다."""
    unavailable: Dict[str, Any] = {
        "available": False,
        "text": None,
        "used_bytes": None,
        "total_bytes": None,
        "percent": None,
    }
    if not memory:
        return unavailable
    try:
        total_bytes = int(memory[0])
        available_bytes = max(0, int(memory[1]))
    except (TypeError, ValueError, IndexError):
        return unavailable
    if total_bytes <= 0:
        return unavailable
    used_bytes = max(0, total_bytes - available_bytes)
    percent = int(round(used_bytes / total_bytes * 100))
    gib = float(getattr(_bot_module(), "GIB", 1024 ** 3))
    return {
        "available": True,
        "text": (
            f"사용 {used_bytes / gib:.1f} GB / 전체 {total_bytes / gib:.1f} GB "
            f"({percent}%)"
        ),
        "used_bytes": used_bytes,
        "total_bytes": total_bytes,
        "percent": percent,
    }


def build_disk_payload(usage: Any) -> Dict[str, Any]:
    """`read_disk_usage()` 결과를 상태 카드용 dict 로 바꾼다."""
    unavailable: Dict[str, Any] = {
        "available": False,
        "text": None,
        "free_bytes": None,
        "total_bytes": None,
        "free_gb": None,
        "total_gb": None,
        "used_percent": None,
    }
    if usage is None:
        return unavailable
    try:
        total_bytes = int(usage.total)
        free_bytes = max(0, int(usage.free))
    except (AttributeError, TypeError, ValueError):
        return unavailable
    if total_bytes <= 0:
        return unavailable
    used_bytes = max(0, total_bytes - free_bytes)
    gib = float(getattr(_bot_module(), "GIB", 1024 ** 3))
    return {
        "available": True,
        "text": (
            f"여유 {free_bytes / gib:.1f} GB / 전체 {total_bytes / gib:.1f} GB"
        ),
        "free_bytes": free_bytes,
        "total_bytes": total_bytes,
        "free_gb": round(free_bytes / gib, 1),
        "total_gb": round(total_bytes / gib, 1),
        "used_percent": int(round(used_bytes / total_bytes * 100)),
    }


def build_battery_payload(battery: Optional[Dict[str, object]]) -> Dict[str, Any]:
    """`read_battery_status()` 결과를 상태 카드용 dict 로 바꾼다.

    `format_battery_text()` · `should_send_low_battery_alert()` 로 15% 미만·충전 아님 강조를 정한다.
    """
    unavailable: Dict[str, Any] = {
        "available": False,
        "text": None,
        "capacity": None,
        "status": None,
        "status_label": None,
        "temp_c": None,
        "charging": False,
        "low": False,
    }
    if not isinstance(battery, dict) or not battery:
        return unavailable
    bot_mod = _bot_module()
    text = bot_mod.format_battery_text(battery)
    if not text:
        return unavailable
    capacity = bot_mod.battery_capacity_percent(battery)
    raw_status = battery.get("status")
    status = str(raw_status).strip() if raw_status else None
    label = None
    if status:
        label = bot_mod.BATTERY_STATUS_LABELS.get(status.lower()) or status
    temp_c: Optional[float] = None
    raw_temp = battery.get("temp_c")
    if raw_temp is not None:
        try:
            candidate = float(raw_temp)
            if math.isfinite(candidate):
                temp_c = candidate
        except (TypeError, ValueError):
            temp_c = None
    return {
        "available": True,
        "text": text,
        "capacity": capacity,
        "status": status,
        "status_label": label,
        "temp_c": temp_c,
        "charging": bool(bot_mod.is_battery_charging(battery)),
        "low": bool(bot_mod.should_send_low_battery_alert(battery)),
    }


def collect_players(bot: Any) -> List[Dict[str, Any]]:
    """음성 채널에 연결된 서버별 재생 상태 목록 (최대 5곡 제목 미리보기)."""
    players: List[Dict[str, Any]] = []
    states = getattr(bot, "states", None) or {}
    for vc in list(getattr(bot, "voice_clients", None) or []):
        if not _call_bool(vc, "is_connected"):
            continue
        guild = getattr(vc, "guild", None)
        channel = getattr(vc, "channel", None)
        guild_id = getattr(guild, "id", None)
        if guild_id is None:
            guild_id = getattr(vc, "guild_id", None)
        state = states.get(guild_id) if guild_id is not None else None
        current = getattr(state, "current", None) if state is not None else None
        try:
            queue = list(getattr(state, "queue", None) or []) if state is not None else []
        except TypeError:
            queue = []
        now_playing: Optional[str] = None
        if current is not None:
            title = getattr(current, "title", None)
            now_playing = _safe_title(title) if title else "이름 없는 곡"
        preview = [
            _safe_title(getattr(track, "title", None) or "이름 없는 곡")
            for track in queue[:QUEUE_PREVIEW_LIMIT]
        ]
        players.append(
            {
                # 디스코드 눈송이 ID 는 JS 숫자 정확도(2^53)를 넘으므로 문자열로 보낸다
                "guild_id": str(guild_id) if guild_id is not None else None,
                "guild_name": _short_text(
                    getattr(guild, "name", None) or "알 수 없는 서버"
                ),
                "channel_name": _short_text(
                    getattr(channel, "name", None) or "음성 채널"
                ),
                "now_playing": now_playing,
                "is_playing": _call_bool(vc, "is_playing"),
                "is_paused": _call_bool(vc, "is_paused"),
                "queue_count": len(queue),
                "queue_preview": preview,
            }
        )
    return players


def collect_allowed_users(bot: Any) -> List[str]:
    """공통 허용 사용자 ID 목록 (봇 주인 + `.update_allowed_users.json` + UPDATE_ALLOWED_IDS)."""
    bot_mod = _bot_module()
    ids: Set[int] = set()
    resolver = getattr(bot, "resolve_owner_id_for_update_list", None)
    if callable(resolver):
        try:
            owner_id = resolver()
        except Exception:
            owner_id = None
        if isinstance(owner_id, int) and owner_id > 0:
            ids.add(owner_id)
    env_owner = getattr(bot_mod, "BOT_OWNER_ID", 0)
    if isinstance(env_owner, int) and env_owner > 0:
        ids.add(env_owner)
    path_getter = getattr(bot, "update_allowed_path", None)
    if callable(path_getter):
        try:
            path = path_getter()
        except Exception:
            path = bot_mod.UPDATE_ALLOWED_USERS_FILE_PATH
    else:
        path = bot_mod.UPDATE_ALLOWED_USERS_FILE_PATH
    try:
        ids |= set(bot_mod.load_update_allowed_ids(path))
    except Exception:
        pass
    try:
        ids |= set(bot_mod.parse_update_allowed_ids_env())
    except Exception:
        pass
    return [str(uid) for uid in sorted(ids)]


def build_last_shutdown_text(bot: Any) -> str:
    """`?상태` 의 '이전 꺼짐' 문구와 같은 형식으로 마지막 꺼짐을 설명한다."""
    bot_mod = _bot_module()
    offline_at = getattr(bot, "last_offline_at", None)
    downtime = getattr(bot, "last_downtime_seconds", None)
    if offline_at is not None and downtime is not None:
        try:
            return (
                f"{bot_mod.format_kst_timestamp(offline_at)} "
                f"({bot_mod.format_downtime(downtime)} 동안 꺼짐)"
            )
        except Exception:
            pass
    return "기록 없음 (첫 실행)"


# 로그인한 관리자에게만 내려 주는 필드 (비인증 공개 응답에는 절대 넣지 않는다)
ADMIN_STATUS_FIELDS = ("battery", "ram", "disk", "last_shutdown_text", "allowed_users")


def build_public_status_payload(bot: Any) -> Dict[str, Any]:
    """대시보드 `GET /api/status` 의 공개 부분 — 로그인 없이 누구나 보는 값."""
    bot_mod = _bot_module()
    started_at = getattr(bot, "started_at", None)
    try:
        uptime_seconds = max(0.0, time.monotonic() - float(started_at))
    except (TypeError, ValueError):
        uptime_seconds = 0.0

    latency = getattr(bot, "latency", None)
    ping_ms = _coerce_latency_ms(latency)

    players = collect_players(bot)
    connected_voice_count = len(players)
    playing_count = sum(
        1 for p in players if p.get("is_playing") or p.get("is_paused")
    )
    try:
        guild_count = len(list(getattr(bot, "guilds", None) or []))
    except TypeError:
        guild_count = 0

    now = time.time()
    return {
        "version": bot_mod.format_bot_ui_version(),
        "ping_ms": ping_ms,
        "ping_text": bot_mod.format_ping(latency),
        "uptime_text": bot_mod.format_uptime(uptime_seconds),
        "uptime_seconds": int(uptime_seconds),
        "guild_count": guild_count,
        "connected_voice_count": connected_voice_count,
        "playing_count": playing_count,
        "players": players,
        "server_time": int(now),
        "server_time_text": bot_mod.format_kst_timestamp(now),
        "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
    }


def build_status_payload(bot: Any, *, authenticated: bool = True) -> Dict[str, Any]:
    """대시보드 `GET /api/status` 응답 (비밀값은 절대 넣지 않는다).

    `authenticated=False` 면 공개 필드만 담고, 배터리·RAM·저장공간·이전 꺼짐·
    허용 사용자 같은 관리자 필드는 넣지 않으며 하드웨어 판독도 하지 않는다.
    """
    bot_mod = _bot_module()
    payload = build_public_status_payload(bot)
    payload["authenticated"] = bool(authenticated)
    if not authenticated:
        return payload

    meminfo_reader = getattr(bot_mod, "read_meminfo", None)
    disk_reader = getattr(bot_mod, "read_disk_usage", None)
    battery_reader = getattr(bot_mod, "read_battery_status", None)
    memory = meminfo_reader() if callable(meminfo_reader) else None
    disk = disk_reader() if callable(disk_reader) else None
    battery = battery_reader() if callable(battery_reader) else None

    payload["last_shutdown_text"] = build_last_shutdown_text(bot)
    payload["ram"] = build_ram_payload(memory)
    payload["disk"] = build_disk_payload(disk)
    payload["battery"] = build_battery_payload(battery)
    payload["allowed_users"] = collect_allowed_users(bot)
    return payload


# ---------------------------------------------------------------------------
# 제어 액션 (POST /api/action)
# ---------------------------------------------------------------------------
class ActionError(Exception):
    """액션 처리 중 사용자에게 그대로 보여 줄 수 있는 오류."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def coerce_guild_id(value: Any) -> Optional[int]:
    """guild_id 를 양의 정수로 바꾼다 (숫자 또는 숫자 문자열, bool 거부)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            guild_id = int(text)
            return guild_id if guild_id > 0 else None
    return None


def _find_player(bot: Any, guild_id: int):
    guild = None
    get_guild = getattr(bot, "get_guild", None)
    if callable(get_guild):
        try:
            guild = get_guild(guild_id)
        except Exception:
            guild = None
    if guild is None:
        for candidate in list(getattr(bot, "guilds", None) or []):
            if getattr(candidate, "id", None) == guild_id:
                guild = candidate
                break
    if guild is None:
        raise ActionError("그 서버를 찾지 못했어요.", 404)
    vc = getattr(guild, "voice_client", None)
    states = getattr(bot, "states", None) or {}
    try:
        state = states.get(guild_id)
    except Exception:
        state = None
    return guild, vc, state


def _cleanup_current_source(bot: Any, state: Any) -> None:
    cleanup = getattr(bot, "_cleanup_source", None)
    source = getattr(state, "current_source", None)
    if callable(cleanup):
        try:
            cleanup(source)
        except Exception:
            logger.debug("오디오 소스 정리 중 오류(무시)", exc_info=True)
    try:
        state.current_source = None
    except Exception:
        pass


async def perform_skip(bot: Any, guild_id: int) -> Dict[str, Any]:
    """`?스킵` 과 같은 동작: 현재 곡을 멈추고 다음 곡으로 넘긴다."""
    _guild, vc, state = _find_player(bot, guild_id)
    if state is None or vc is None or not (
        _call_bool(vc, "is_playing") or _call_bool(vc, "is_paused")
    ):
        raise ActionError("지금 재생 중인 곡이 없어요.", 409)
    lock = getattr(state, "lock", None)
    if lock is None:
        raise ActionError("지금 재생 중인 곡이 없어요.", 409)
    async with lock:
        current = getattr(state, "current", None)
        if current is None:
            raise ActionError("지금 재생 중인 곡이 없어요.", 409)
        title = getattr(current, "title", None) or "이름 없는 곡"
        state.skip_requested = True
        vc.stop()
        _cleanup_current_source(bot, state)
    return {
        "ok": True,
        "action": "skip",
        "message": f"⏭️ 건너뛰었어요: {_safe_title(title, 60)}",
    }


async def perform_toggle_pause(bot: Any, guild_id: int) -> Dict[str, Any]:
    """재생 중이면 일시정지, 멈춰 있으면 다시 재생한다."""
    _guild, vc, _state = _find_player(bot, guild_id)
    if vc is None or not _call_bool(vc, "is_connected"):
        raise ActionError("봇이 음성 채널에 없어요.", 409)
    if _call_bool(vc, "is_paused"):
        vc.resume()
        return {
            "ok": True,
            "action": "toggle_pause",
            "paused": False,
            "message": "▶️ 다시 재생할게요.",
        }
    if _call_bool(vc, "is_playing"):
        vc.pause()
        return {
            "ok": True,
            "action": "toggle_pause",
            "paused": True,
            "message": "⏸️ 일시정지했어요.",
        }
    raise ActionError("지금 재생 중인 곡이 없어요.", 409)


async def perform_leave(bot: Any, guild_id: int) -> Dict[str, Any]:
    """`?나가기` 와 같은 동작: 대기열을 비우고 음성 채널에서 나간다."""
    _guild, vc, state = _find_player(bot, guild_id)
    if vc is None or not _call_bool(vc, "is_connected"):
        raise ActionError("봇이 이미 음성 채널에 없어요.", 409)
    bot_mod = _bot_module()
    if state is None:
        await vc.disconnect(force=False)
        return {"ok": True, "action": "leave", "message": "👋 음성 채널에서 나왔어요."}

    async def _leave_locked() -> None:
        queue = getattr(state, "queue", None)
        try:
            removed = list(queue) if queue is not None else []
        except TypeError:
            removed = []
        current = getattr(state, "current", None)
        if current is not None:
            removed.append(current)
        if queue is not None and hasattr(queue, "clear"):
            queue.clear()
        try:
            state.repeat = bot_mod.RepeatMode.OFF
        except Exception:
            pass
        state.skip_requested = False
        state.current = None
        state.current_started_at = None
        try:
            state.token = int(getattr(state, "token", 0) or 0) + 1
        except (TypeError, ValueError):
            state.token = 1
        await vc.disconnect(force=False)
        _cleanup_current_source(bot, state)
        cleanup_tracks = getattr(bot, "_cleanup_tracks", None)
        if callable(cleanup_tracks):
            try:
                cleanup_tracks(removed)
            except Exception:
                logger.debug("임시 파일 정리 중 오류(무시)", exc_info=True)

    lock = getattr(state, "lock", None)
    if lock is not None:
        async with lock:
            await _leave_locked()
    else:
        await _leave_locked()
    cancel = getattr(bot, "cancel_pending_player_update", None)
    if callable(cancel):
        try:
            cancel(state)
        except Exception:
            logger.debug("플레이어 메시지 예약 취소 중 오류(무시)", exc_info=True)
    return {"ok": True, "action": "leave", "message": "👋 음성 채널에서 나왔어요."}


async def run_bot_restart(bot: Any) -> None:
    """봇 재시작 (`restart_after_update` — 정상 종료 표시 후 os.execv)."""
    restart = getattr(bot, "restart_after_update", None)
    if not callable(restart):
        raise RuntimeError("restart_after_update 를 찾을 수 없어요.")
    await restart()


async def run_bot_update(bot: Any) -> Dict[str, Any]:
    """`?업데이트` 와 같은 순서: git fetch → HEAD 비교 → merge --ff-only → 재시작.

    응답을 보낸 뒤 백그라운드 태스크에서 실행되며, 결과 dict 를 로그로만 남긴다.
    """
    bot_mod = _bot_module()
    try:
        fetch_code, fetch_out, fetch_err = await bot_mod.run_git_fetch_with_progress(None)
    except asyncio.TimeoutError:
        logger.warning("웹 대시보드 업데이트: git fetch 시간 초과")
        return {"ok": False, "stage": "fetch", "detail": "git fetch 시간 초과"}
    except FileNotFoundError:
        logger.warning("웹 대시보드 업데이트: git을 찾을 수 없어요")
        return {"ok": False, "stage": "fetch", "detail": "git을 찾을 수 없어요"}
    except OSError as exc:
        logger.warning("웹 대시보드 업데이트: git fetch 실행 오류: %s", exc)
        return {"ok": False, "stage": "fetch", "detail": str(exc)}
    if fetch_code != 0:
        detail = bot_mod.summarize_git_error(fetch_out, fetch_err)
        logger.warning("웹 대시보드 업데이트: fetch 실패: %s", detail)
        return {"ok": False, "stage": "fetch", "detail": detail}

    try:
        already_latest = await bot_mod.is_head_equal_to_fetch_head()
    except Exception:
        already_latest = False
    if already_latest:
        logger.info("웹 대시보드 업데이트: 이미 최신 버전이에요.")
        return {"ok": True, "stage": "up-to-date"}

    try:
        merge_code, merge_out, merge_err = await bot_mod._run_git(
            ["merge", "--ff-only", "FETCH_HEAD"]
        )
    except asyncio.TimeoutError:
        logger.warning("웹 대시보드 업데이트: git merge 시간 초과")
        return {"ok": False, "stage": "merge", "detail": "git merge 시간 초과"}
    except FileNotFoundError:
        logger.warning("웹 대시보드 업데이트: git을 찾을 수 없어요")
        return {"ok": False, "stage": "merge", "detail": "git을 찾을 수 없어요"}
    except OSError as exc:
        logger.warning("웹 대시보드 업데이트: git merge 실행 오류: %s", exc)
        return {"ok": False, "stage": "merge", "detail": str(exc)}
    combined = f"{merge_out}\n{merge_err}"
    if merge_code != 0:
        detail = bot_mod.summarize_git_error(merge_out, merge_err)
        logger.warning("웹 대시보드 업데이트: merge 실패: %s", detail)
        return {"ok": False, "stage": "merge", "detail": detail}
    if bot_mod.is_git_up_to_date_output(combined):
        logger.info("웹 대시보드 업데이트: 이미 최신 버전이에요.")
        return {"ok": True, "stage": "up-to-date"}

    logger.info("웹 대시보드 업데이트 적용 완료 — 봇을 재시작합니다.")
    try:
        await bot.restart_after_update()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("웹 대시보드 업데이트 후 재시작 실패")
        return {"ok": False, "stage": "restart", "detail": str(exc)}
    return {"ok": True, "stage": "restarted"}


# ---------------------------------------------------------------------------
# aiohttp 앱
# ---------------------------------------------------------------------------
@web.middleware
async def security_headers_middleware(request: web.Request, handler):
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        for key, value in SECURITY_HEADERS.items():
            exc.headers.setdefault(key, value)
        raise
    for key, value in SECURITY_HEADERS.items():
        response.headers.setdefault(key, value)
    return response


def json_response(payload: Dict[str, Any], *, status: int = 200) -> web.Response:
    return web.json_response(
        payload,
        status=status,
        dumps=lambda obj: json.dumps(obj, ensure_ascii=False),
    )


def _error_response(message: str, status: int) -> web.Response:
    return json_response({"ok": False, "error": message}, status=status)


class DashboardServer:
    """봇 인스턴스에 붙는 웹 대시보드 서버 (한 번에 하나만 실행)."""

    def __init__(
        self,
        bot: Any,
        *,
        host: Optional[str] = None,
        port: Optional[int] = None,
        password: Optional[str] = None,
        secret_path: Optional[str] = None,
        environ=None,
    ) -> None:
        self.bot = bot
        self.host = host if host is not None else resolve_dashboard_host(environ)
        self.port = port if port is not None else resolve_dashboard_port(environ)
        self.secret_path = secret_path or resolve_dashboard_secret_path()
        self._environ = environ
        self._password: Optional[str] = password
        self._password_created = False
        self._password_from_env = False
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self.app: Optional[web.Application] = None
        self.bound_port: Optional[int] = None
        self._tasks: Set[asyncio.Task] = set()
        self._maintenance_busy = False

    # ----- 생명주기 -----
    @property
    def is_running(self) -> bool:
        return self._runner is not None

    def resolve_password(self) -> str:
        if self._password is None:
            password, created, from_env = load_or_create_dashboard_secret(
                self.secret_path, self._environ
            )
            self._password = password
            self._password_created = created
            self._password_from_env = from_env
        return self._password

    def create_app(self) -> web.Application:
        password = self.resolve_password()
        app = web.Application(
            middlewares=[security_headers_middleware],
            client_max_size=MAX_REQUEST_BODY_BYTES,
        )
        app[DASHBOARD_SECRET_KEY] = password
        app[DASHBOARD_SERVER_KEY] = self
        app.router.add_get(DASHBOARD_LOGIN_PATH, self.handle_login_page)
        app.router.add_post(DASHBOARD_LOGIN_PATH, self.handle_login_submit)
        app.router.add_post(DASHBOARD_LOGOUT_PATH, self.handle_logout)
        app.router.add_get("/", self.handle_dashboard_page)
        app.router.add_get("/api/status", self.handle_status)
        app.router.add_post("/api/action", self.handle_action)
        return app

    async def start(self) -> bool:
        """대시보드 서버를 시작한다. 이미 떠 있으면 False."""
        if self._runner is not None:
            return False
        self.resolve_password()
        app = self.create_app()
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        try:
            await site.start()
        except Exception:
            try:
                await runner.cleanup()
            except Exception:
                pass
            raise
        self._runner = runner
        self._site = site
        self.app = app
        self.bound_port = site.port
        if self._password_from_env:
            logger.info(
                "웹 대시보드 시작: http://%s:%s (비밀번호: WEB_DASHBOARD_PASSWORD 환경변수)",
                self.host,
                self.bound_port,
            )
        else:
            # Termux 시작 로그에 로그인 비밀번호를 한 줄만 보여 준다 (같은 값은 .dashboard_secret 에도 저장)
            logger.info(
                "웹 대시보드 시작: http://%s:%s · 로그인 비밀번호: %s (파일: %s)",
                self.host,
                self.bound_port,
                self._password,
                self.secret_path,
            )
        return True

    async def stop(self) -> None:
        """대시보드 서버를 정리한다 (close()·restart_after_update() 에서 호출)."""
        runner = self._runner
        self._runner = None
        self._site = None
        self.bound_port = None
        # 지금 실행 중인 유지보수 태스크(재시작/업데이트)는 스스로 close() 를 부를 수 있으므로 건드리지 않는다
        current = asyncio.current_task()
        for task in list(self._tasks):
            if task is current or task.done():
                continue
            task.cancel()
        self._tasks.clear()
        if runner is not None:
            try:
                await runner.cleanup()
            except Exception:
                logger.debug("웹 대시보드 정리 중 오류(무시)", exc_info=True)

    # ----- 로그인 / 로그아웃 -----
    def _login_response(self, *, error: str = "", status: int = 200) -> web.Response:
        error_block = ""
        if error:
            error_block = (
                f'<p class="login-error" role="alert">{html.escape(error)}</p>'
            )
        page = LOGIN_PAGE_HTML.replace("__ERROR_BLOCK__", error_block)
        return web.Response(
            text=page, status=status, content_type="text/html", charset="utf-8"
        )

    async def handle_login_page(self, request: web.Request) -> web.StreamResponse:
        if is_authenticated(request):
            raise web.HTTPFound("/")
        return self._login_response()

    async def handle_login_submit(self, request: web.Request) -> web.StreamResponse:
        try:
            form = await request.post()
        except Exception:
            form = {}
        candidate = form.get("password") if hasattr(form, "get") else None
        if not isinstance(candidate, str):
            candidate = ""
        secret = request.app[DASHBOARD_SECRET_KEY]
        if not verify_password(candidate, secret):
            if LOGIN_FAILURE_DELAY_SECONDS > 0:
                await asyncio.sleep(LOGIN_FAILURE_DELAY_SECONDS)
            return self._login_response(
                error="비밀번호가 맞지 않아요. 다시 입력해 주세요.", status=401
            )
        token = create_session_token(secret)
        # 쿠키를 실을 수 있게 HTTPSeeOther 대신 303 Response 를 돌려준다
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            max_age=SESSION_TTL_SECONDS,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=is_secure_request(request),
        )
        return response

    async def handle_logout(self, request: web.Request) -> web.StreamResponse:
        response = web.Response(
            status=303, headers={"Location": DASHBOARD_LOGIN_PATH}
        )
        response.del_cookie(SESSION_COOKIE_NAME, path="/")
        return response

    # ----- 대시보드 페이지 -----
    async def handle_dashboard_page(self, request: web.Request) -> web.StreamResponse:
        # 공개 대시보드는 로그인 없이 바로 보여 주고, 로그인했으면 관리자 화면을 보여 준다
        bot_mod = _bot_module()
        version_text = html.escape(bot_mod.format_bot_ui_version())
        page = render_dashboard_html(
            version_text, authenticated=is_authenticated(request)
        )
        return web.Response(text=page, content_type="text/html", charset="utf-8")

    # ----- API -----
    async def handle_status(self, request: web.Request) -> web.Response:
        authenticated = is_authenticated(request)
        try:
            payload = await asyncio.to_thread(
                build_status_payload, self.bot, authenticated=authenticated
            )
        except Exception:
            logger.exception("웹 대시보드 상태를 만들지 못했어요")
            return _error_response("상태를 읽지 못했어요.", 500)
        payload["ok"] = True
        return json_response(payload)

    async def handle_action(self, request: web.Request) -> web.Response:
        if (request.content_type or "").lower() != "application/json":
            return _error_response("Content-Type 은 application/json 이어야 해요.", 415)
        try:
            body_text = await request.text()
            data = json.loads(body_text)
        except (ValueError, UnicodeDecodeError):
            return _error_response("JSON 본문을 읽지 못했어요.", 400)
        except Exception:
            return _error_response("요청을 읽지 못했어요.", 400)
        if not isinstance(data, dict):
            return _error_response("JSON 객체가 필요해요.", 400)

        action = data.get("action")
        if not isinstance(action, str) or action not in ALLOWED_ACTIONS:
            return _error_response("알 수 없는 액션이에요.", 400)

        # 스킵·일시정지/재개·나가기는 공개, 재시작·업데이트는 관리자 로그인 전용
        if action in EVENT_LOOP_ACTIONS and not is_authenticated(request):
            return _error_response("관리자 로그인이 필요해요.", 401)

        try:
            if action in GUILD_ACTIONS:
                guild_id = coerce_guild_id(data.get("guild_id"))
                if guild_id is None:
                    return _error_response("guild_id 가 필요해요.", 400)
                if action == "skip":
                    result = await perform_skip(self.bot, guild_id)
                elif action == "toggle_pause":
                    result = await perform_toggle_pause(self.bot, guild_id)
                else:
                    result = await perform_leave(self.bot, guild_id)
                return json_response(result)

            # 봇 전체 제어 (재시작·업데이트) — 응답을 먼저 돌려주고 조금 뒤에 실행한다
            if self._maintenance_busy:
                return _error_response("이미 재시작·업데이트가 진행 중이에요.", 409)
            self._maintenance_busy = True
            if action == "restart":
                self._schedule_maintenance(
                    self._run_restart_guarded, RESTART_DELAY_SECONDS
                )
                return json_response(
                    {
                        "ok": True,
                        "action": "restart",
                        "message": "🔄 잠시 후 봇을 재시작할게요.",
                    }
                )
            self._schedule_maintenance(self._run_update_guarded, UPDATE_DELAY_SECONDS)
            return json_response(
                {
                    "ok": True,
                    "action": "update",
                    "message": "⬇️ 업데이트를 시작했어요. 잠시 후 봇이 재시작돼요.",
                }
            )
        except ActionError as exc:
            return _error_response(exc.message, exc.status)
        except Exception:
            logger.exception("웹 대시보드 액션 처리 중 오류: %s", action)
            return _error_response("명령을 처리하지 못했어요.", 500)

    # ----- 유지보수 태스크 (재시작·업데이트) -----
    def _schedule_maintenance(self, runner_factory, delay: float) -> None:
        async def _runner() -> None:
            try:
                await asyncio.sleep(max(0.0, float(delay)))
                await runner_factory()
            except asyncio.CancelledError:
                self._maintenance_busy = False
                raise
            except Exception:
                self._maintenance_busy = False
                logger.exception("웹 대시보드 유지보수 작업 실패")

        task = asyncio.create_task(_runner())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_restart_guarded(self) -> None:
        try:
            await run_bot_restart(self.bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("웹 대시보드 재시작 실패 — 터미널에서 봇을 다시 켜 주세요")
        finally:
            self._maintenance_busy = False

    async def _run_update_guarded(self) -> None:
        try:
            result = await run_bot_update(self.bot)
            if not result.get("ok"):
                logger.warning(
                    "웹 대시보드 업데이트 실패(%s): %s",
                    result.get("stage"),
                    result.get("detail", ""),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("웹 대시보드 업데이트 처리 중 오류")
        finally:
            self._maintenance_busy = False


# ---------------------------------------------------------------------------
# HTML (로그인 · 대시보드) — 외부 CDN 없이 한 파일에 스타일·스크립트 포함
# ---------------------------------------------------------------------------
LOGIN_PAGE_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<meta name="robots" content="noindex, nofollow">
<title>Bot UI 대시보드 · 관리자 로그인</title>
<style>
:root {
  color-scheme: light dark;
  --bg: #eef1f8; --card: #ffffff; --text: #172033; --muted: #5d6b82;
  --border: #d8deea; --accent: #5865f2; --accent-ink: #ffffff; --danger: #d63939;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #0e1320; --card: #171e2e; --text: #e8edf7; --muted: #9aa8bf; --border: #2b364b; --accent: #7289ff; --accent-ink: #0e1320; }
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; display: flex; align-items: center; justify-content: center;
  padding: 20px; font-family: system-ui, -apple-system, "Noto Sans KR", "Apple SD Gothic Neo", sans-serif;
  background: var(--bg); color: var(--text); line-height: 1.5;
}
.login-card {
  width: 100%; max-width: 380px; background: var(--card); border: 1px solid var(--border);
  border-radius: 16px; padding: 24px 22px; box-shadow: 0 10px 30px rgba(15, 23, 42, 0.12);
}
.login-card h1 { margin: 0 0 6px; font-size: 1.35rem; }
.login-desc { margin: 0 0 16px; color: var(--muted); font-size: 0.95rem; }
.login-error {
  margin: 0 0 14px; padding: 10px 12px; border-radius: 10px; font-size: 0.92rem;
  background: rgba(214, 57, 57, 0.12); border: 1px solid var(--danger); color: var(--danger);
}
.login-form { display: flex; flex-direction: column; gap: 8px; }
.login-form label { font-size: 0.9rem; font-weight: 600; }
.login-form input {
  width: 100%; padding: 12px 14px; font-size: 1rem; border-radius: 10px;
  border: 1px solid var(--border); background: var(--bg); color: var(--text);
}
.login-form input:focus { outline: 2px solid var(--accent); outline-offset: 1px; }
.login-form button {
  margin-top: 6px; padding: 12px 14px; font-size: 1rem; font-weight: 700; cursor: pointer;
  border: 0; border-radius: 10px; background: var(--accent); color: var(--accent-ink);
}
.login-hint { margin: 16px 0 0; font-size: 0.82rem; color: var(--muted); }
.login-hint code { font-size: 0.82rem; }
.login-hint a { color: var(--accent); font-weight: 700; }
</style>
</head>
<body>
<main class="login-card">
  <h1>🎵 Bot UI 대시보드</h1>
  <p class="login-desc">관리자 비밀번호를 입력하면 폰 상태와 봇 제어를 볼 수 있어요.</p>
  __ERROR_BLOCK__
  <form method="post" action="/login" class="login-form">
    <label for="password">비밀번호</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
    <button type="submit">로그인</button>
  </form>
  <p class="login-hint">비밀번호는 Termux 시작 로그에 한 줄로 표시되고, 봇 폴더의 <code>.dashboard_secret</code> 파일에도 저장돼요. 직접 정하려면 <code>.env</code> 의 <code>WEB_DASHBOARD_PASSWORD</code> 를 설정하세요.</p>
  <p class="login-hint"><a href="/">← 공개 대시보드로 돌아가기</a></p>
</main>
</body>
</html>
"""

DASHBOARD_PAGE_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<meta name="robots" content="noindex, nofollow">
<title>Bot UI 대시보드</title>
<style>
:root {
  color-scheme: light dark;
  --bg: #eef1f8; --card: #ffffff; --text: #172033; --muted: #5d6b82;
  --border: #d8deea; --accent: #5865f2; --accent-ink: #ffffff;
  --ok: #1f8f4e; --danger: #d63939; --danger-bg: rgba(214, 57, 57, 0.12);
  --warn: #b45309; --bar-bg: #e3e8f2; --bar: #5865f2;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0e1320; --card: #171e2e; --text: #e8edf7; --muted: #9aa8bf;
    --border: #2b364b; --accent: #7289ff; --accent-ink: #0e1320;
    --ok: #4ade80; --danger: #ff6b6b; --danger-bg: rgba(255, 107, 107, 0.14);
    --warn: #fbbf24; --bar-bg: #263149; --bar: #7289ff;
  }
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
body {
  margin: 0; background: var(--bg); color: var(--text); line-height: 1.45;
  font-family: system-ui, -apple-system, "Noto Sans KR", "Apple SD Gothic Neo", sans-serif;
  -webkit-text-size-adjust: 100%;
}
.topbar {
  position: sticky; top: 0; z-index: 10; display: flex; flex-wrap: wrap; gap: 8px 12px;
  align-items: center; justify-content: space-between; padding: 10px 14px;
  background: var(--card); border-bottom: 1px solid var(--border);
}
.brand { display: flex; align-items: center; gap: 8px; font-size: 1.05rem; }
.brand-name { font-weight: 800; letter-spacing: 0.01em; }
.brand-ver {
  font-size: 0.78rem; font-weight: 700; padding: 3px 8px; border-radius: 999px;
  background: var(--bar-bg); color: var(--text); white-space: nowrap;
}
.top-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.sync { font-size: 0.78rem; color: var(--muted); }
.sync.error { color: var(--warn); font-weight: 700; }
.logout-form { display: inline; margin: 0; }
.admin-badge {
  display: inline-flex; align-items: center; padding: 5px 10px; border-radius: 999px;
  font-size: 0.78rem; font-weight: 800; color: var(--ok);
  border: 1px solid var(--ok); background: rgba(31, 143, 78, 0.12);
}
main { max-width: 1020px; margin: 0 auto; padding: 14px 14px 40px; }
h2 { font-size: 1rem; margin: 0 0 8px; }
.btn {
  appearance: none; display: inline-flex; align-items: center; justify-content: center;
  border: 1px solid var(--border); border-radius: 10px; cursor: pointer; text-decoration: none;
  background: var(--card); color: var(--text); font-size: 0.9rem; font-weight: 700;
  padding: 9px 12px; min-height: 40px; font-family: inherit;
}
.btn:active { transform: translateY(1px); }
.btn:disabled { opacity: 0.5; cursor: default; }
.btn.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); }
.btn.danger { background: var(--danger); border-color: var(--danger); color: #ffffff; }
.btn.ghost { background: transparent; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; margin-bottom: 18px; }
.card {
  background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 12px 14px;
  min-width: 0;
}
.card h2 { font-size: 0.85rem; color: var(--muted); font-weight: 700; margin: 0 0 6px; }
.big { margin: 0; font-size: 1.45rem; font-weight: 800; font-variant-numeric: tabular-nums; word-break: break-word; }
.sub { margin: 4px 0 0; font-size: 0.78rem; color: var(--muted); word-break: break-word; }
.section-head { display: flex; align-items: baseline; justify-content: space-between; gap: 10px; }
.players { display: grid; gap: 10px; margin-bottom: 18px; }
.empty { color: var(--muted); font-size: 0.9rem; margin: 4px 0; }
.player { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 12px 14px; }
.player h3 { margin: 0 0 4px; font-size: 0.95rem; }
.player .now { margin: 0; font-weight: 700; font-size: 0.98rem; word-break: break-word; }
.player .queue { margin: 4px 0 0; font-size: 0.8rem; color: var(--muted); }
.player ol { margin: 6px 0 0; padding-left: 20px; font-size: 0.82rem; color: var(--muted); }
.player ol li { word-break: break-word; }
.row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.control-section { background: var(--card); border: 1px solid var(--border); border-radius: 14px; padding: 12px 14px; }
.locked-card { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; }
.locked-card h2 { margin: 0; color: var(--text); font-size: 0.95rem; }
.locked-card .locked-text { margin: 0; font-weight: 700; font-size: 0.95rem; }
.locked-card .sub { margin: 0; }
.locked-card .row { margin-top: 2px; }
.grid > .locked-card { grid-column: 1 / -1; }
.toast {
  position: fixed; left: 50%; bottom: 18px; transform: translateX(-50%); z-index: 20;
  max-width: min(92vw, 480px); padding: 10px 14px; border-radius: 12px; font-size: 0.88rem; font-weight: 700;
  background: var(--text); color: var(--bg); box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
}
.toast.error { background: var(--danger); color: #ffffff; }
.toast.ok { background: var(--ok); color: #ffffff; }
__ADMIN_STYLE__
@media (max-width: 480px) {
  .big { font-size: 1.25rem; }
  .topbar { padding: 8px 10px; }
  main { padding: 10px 10px 36px; }
  .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .btn { flex: 1 1 auto; }
}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <span aria-hidden="true">🎵</span>
    <span class="brand-name">Bot UI 대시보드</span>
    <span class="brand-ver" id="version-badge">__VERSION_TEXT__</span>
  </div>
  <div class="top-actions">
    <span class="sync" id="sync-status" aria-live="polite">5초 자동 갱신 · 불러오는 중…</span>
    <button type="button" class="btn ghost" id="refresh-btn">🔄 새로고침</button>
    __TOPBAR_AUTH__
  </div>
</header>
<main>
  <section class="grid" aria-label="봇 상태">
    __ADMIN_STATUS_CARDS__
    <article class="card">
      <h2>📡 디스코드 핑</h2>
      <p class="big" id="ping-main">—</p>
      <p class="sub" id="ping-sub">웹소켓 지연</p>
    </article>
    <article class="card">
      <h2>⏱️ 업타임</h2>
      <p class="big" id="uptime-main">—</p>
      __UPTIME_SUB__
    </article>
    <article class="card">
      <h2>🔊 음성 / 서버</h2>
      <p class="big" id="voice-main">—</p>
      <p class="sub" id="voice-sub">—</p>
    </article>
    __LOCKED_STATUS_CARD__
  </section>

  <section aria-labelledby="players-title">
    <div class="section-head">
      <h2 id="players-title">🎵 재생 중</h2>
      <span class="sub" id="players-count"></span>
    </div>
    <div id="players" class="players"></div>
  </section>

  __CONTROL_SECTION__
</main>
<div id="toast" class="toast" role="status" aria-live="polite" hidden></div>
<script>
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var toastTimer = null;

  function fmtText(value) {
    if (value === null || value === undefined || value === "") { return "—"; }
    return String(value);
  }
  function setText(id, value) {
    var el = $(id);
    if (el) { el.textContent = fmtText(value); }
  }
  function setBar(id, percent) {
    var el = $(id);
    if (!el) { return; }
    var num = Number(percent);
    if (percent === null || percent === undefined || !isFinite(num)) {
      el.style.width = "0%";
      return;
    }
    el.style.width = Math.max(0, Math.min(100, num)) + "%";
  }
  function timeText() {
    var d = new Date();
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }
  function setSync(text, isError) {
    var el = $("sync-status");
    if (!el) { return; }
    el.textContent = text;
    el.className = "sync" + (isError ? " error" : "");
  }
  function showToast(message, kind) {
    var toast = $("toast");
    if (!toast) { return; }
    toast.textContent = message;
    toast.className = "toast" + (kind ? " " + kind : "");
    toast.hidden = false;
    if (toastTimer) { clearTimeout(toastTimer); }
    toastTimer = setTimeout(function () { toast.hidden = true; }, 3500);
  }

  function applyStatus(data) {
    if (data.version) {
      setText("version-badge", data.version);
      document.title = data.version + " 대시보드";
    }
    if (data.authenticated === false && typeof applyAdminParts === "function") {
      // 관리자 화면을 열어 둔 사이 세션이 끝났으면 공개 화면으로 다시 그린다
      window.location.reload();
      return;
    }
    setText("ping-main", (data.ping_ms === null || data.ping_ms === undefined) ? "측정 중" : data.ping_ms + " ms");
    setText("ping-sub", data.ping_text && data.ping_ms === null ? data.ping_text : "웹소켓 지연");
    setText("uptime-main", data.uptime_text);
    if (typeof applyAdminParts === "function") { applyAdminParts(data); }

    var playing = Number(data.playing_count || 0);
    setText("voice-main", playing > 0 ? playing + "개 재생 중" : "재생 없음");
    setText("voice-sub", "음성 채널 " + fmtText(data.connected_voice_count) + "개 연결 · 서버 " + fmtText(data.guild_count) + "개");

    renderPlayers(data.players || []);
  }

  function makeButton(label, className, onClick) {
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = className;
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function renderPlayers(players) {
    var box = $("players");
    if (!box) { return; }
    setText("players-count", players.length ? players.length + "개 서버" : "");
    box.replaceChildren();
    if (!players.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "지금 음성 채널에 연결된 서버가 없어요.";
      box.appendChild(empty);
      return;
    }
    players.forEach(function (pl) {
      var card = document.createElement("article");
      card.className = "player";

      var h3 = document.createElement("h3");
      h3.textContent = fmtText(pl.guild_name) + " · " + fmtText(pl.channel_name);
      card.appendChild(h3);

      var now = document.createElement("p");
      now.className = "now";
      if (pl.now_playing) {
        now.textContent = (pl.is_paused ? "⏸️ " : "▶️ ") + pl.now_playing;
      } else {
        now.textContent = "재생 중인 곡이 없어요";
      }
      card.appendChild(now);

      var queue = document.createElement("p");
      queue.className = "queue";
      queue.textContent = pl.queue_count > 0 ? "대기열 " + pl.queue_count + "곡" : "대기열 비어 있음";
      card.appendChild(queue);

      if (pl.queue_preview && pl.queue_preview.length) {
        var list = document.createElement("ol");
        pl.queue_preview.forEach(function (title) {
          var li = document.createElement("li");
          li.textContent = title;
          list.appendChild(li);
        });
        card.appendChild(list);
      }

      var row = document.createElement("div");
      row.className = "row";
      var guildId = pl.guild_id;
      var skipBtn = makeButton("⏭️ 스킵", "btn", function () {
        sendAction({ action: "skip", guild_id: guildId }, skipBtn);
      });
      skipBtn.disabled = !pl.now_playing;
      var pauseLabel = pl.is_paused ? "▶️ 재개" : "⏸️ 일시정지";
      var pauseBtn = makeButton(pauseLabel, "btn", function () {
        sendAction({ action: "toggle_pause", guild_id: guildId }, pauseBtn);
      });
      pauseBtn.disabled = !(pl.is_playing || pl.is_paused);
      var leaveBtn = makeButton("🚪 나가기", "btn ghost", function () {
        sendAction({ action: "leave", guild_id: guildId }, leaveBtn);
      });
      row.appendChild(skipBtn);
      row.appendChild(pauseBtn);
      row.appendChild(leaveBtn);
      card.appendChild(row);
      box.appendChild(card);
    });
  }

  async function sendAction(payload, button) {
    if (button) { button.disabled = true; }
    try {
      var res = await fetch("/api/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      });
      if (res.status === 401) { window.location.href = "/login"; return; }
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (!res.ok || body.ok === false) {
        showToast(body.error || "명령을 처리하지 못했어요.", "error");
      } else {
        showToast(body.message || "완료했어요.", "ok");
      }
      if (typeof onActionDone === "function" && onActionDone(payload)) {
        return;
      }
      refreshStatus();
    } catch (err) {
      showToast("서버에 연결하지 못했어요.", "error");
    } finally {
      if (button && document.body.contains(button)) { button.disabled = false; }
    }
  }

  var refreshing = false;
  async function refreshStatus() {
    if (refreshing) { return; }
    refreshing = true;
    try {
      var res = await fetch("/api/status", {
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      });
      if (!res.ok) { throw new Error("HTTP " + res.status); }
      var data = await res.json();
      applyStatus(data);
      var every = Number(data.auto_refresh_seconds || 5);
      setSync(every + "초 자동 갱신 · " + timeText() + " 갱신", false);
    } catch (err) {
      setSync("연결을 다시 시도하는 중… (" + timeText() + ")", true);
    } finally {
      refreshing = false;
    }
  }

  $("refresh-btn").addEventListener("click", function () { refreshStatus(); });
  if (typeof initAdminParts === "function") { initAdminParts(); }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) { refreshStatus(); }
  });

  refreshStatus();
  setInterval(refreshStatus, 5000);
__ADMIN_SCRIPT__
})();
</script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# 공개 / 관리자 화면 조각 (render_dashboard_html 이 토큰 자리에 끼워 넣는다)
# ---------------------------------------------------------------------------
PUBLIC_TOPBAR_HTML = """<a class="btn primary" id="login-link" href="/login">관리자 로그인</a>"""
ADMIN_TOPBAR_HTML = """<span class="admin-badge" id="admin-badge">관리자</span>
    <form method="post" action="/logout" class="logout-form">
      <button type="submit" class="btn ghost">로그아웃</button>
    </form>"""

ADMIN_STATUS_CARDS_HTML = """<article class="card" id="battery-card">
      <h2>🔋 배터리</h2>
      <p class="big" id="battery-main">—</p>
      <div class="bar" aria-hidden="true"><span id="battery-bar"></span></div>
      <p class="sub" id="battery-sub">—</p>
      <p class="warn" id="battery-warn" hidden>⚠️ 배터리가 부족해요! 충전기를 꽂아 주세요.</p>
    </article>
    <article class="card">
      <h2>🧠 RAM</h2>
      <p class="big" id="ram-main">—</p>
      <div class="bar" aria-hidden="true"><span id="ram-bar"></span></div>
      <p class="sub" id="ram-sub">—</p>
    </article>
    <article class="card">
      <h2>💾 저장공간</h2>
      <p class="big" id="disk-main">—</p>
      <div class="bar" aria-hidden="true"><span id="disk-bar"></span></div>
      <p class="sub" id="disk-sub">—</p>
    </article>"""

ADMIN_UPTIME_SUB_HTML = """<p class="sub">이전 꺼짐: <span id="shutdown-text">—</span></p>"""

PUBLIC_UPTIME_SUB_HTML = """<p class="sub">봇이 켜져 있는 시간</p>"""

PUBLIC_LOCKED_STATUS_CARD_HTML = """<article class="card locked-card">
      <h2>🔒 관리자 전용</h2>
      <p class="locked-text">🔒 관리자 로그인 후 볼 수 있어요</p>
      <p class="sub">폰 상태 정보는 관리자만 볼 수 있어요.</p>
      <a class="btn primary" href="/login">관리자 로그인</a>
    </article>"""

PUBLIC_LOCKED_CONTROL_SECTION_HTML = """<section class="control-section locked-card" aria-labelledby="locked-control-title">
    <h2 id="locked-control-title">🔒 관리자 전용</h2>
    <p class="locked-text">🔒 관리자 로그인 후 볼 수 있어요</p>
    <p class="sub">봇 제어 기능은 관리자만 사용할 수 있어요.</p>
    <div class="row">
      <a class="btn primary" href="/login">관리자 로그인</a>
    </div>
  </section>"""

ADMIN_CONTROL_SECTION_HTML = """<section class="control-section" aria-labelledby="control-title">
    <h2 id="control-title">⚙️ 봇 제어</h2>
    <div class="row" id="main-controls">
      <button type="button" class="btn" id="restart-btn">🔄 봇 재시작</button>
      <button type="button" class="btn" id="update-btn">⬇️ 업데이트</button>
    </div>
    <div class="confirm-box" id="confirm-box" hidden>
      <p id="confirm-text"></p>
      <div class="row">
        <button type="button" class="btn danger" id="confirm-yes">확인</button>
        <button type="button" class="btn ghost" id="confirm-no">취소</button>
      </div>
    </div>
    <p class="hint">업데이트는 깃허브에서 새 코드를 받아 적용한 뒤 봇을 재시작해요. 재시작·업데이트는 확인을 한 번 더 눌러야 실행돼요.</p>
  </section>"""

ADMIN_STYLE_CSS = """.bar { height: 6px; border-radius: 999px; background: var(--bar-bg); overflow: hidden; margin: 8px 0 2px; }
.bar > span { display: block; height: 100%; width: 0%; border-radius: 999px; background: var(--bar); transition: width 0.4s ease; }
.card.low { border-color: var(--danger); background: var(--danger-bg); }
.card.low .big { color: var(--danger); }
.card.low .bar > span { background: var(--danger); }
.warn { margin: 8px 0 0; font-size: 0.8rem; font-weight: 700; color: var(--danger); }
.confirm-box { margin-top: 10px; padding: 10px 12px; border: 1px solid var(--danger); border-radius: 12px; background: var(--danger-bg); }
.confirm-box p { margin: 0; font-weight: 700; font-size: 0.92rem; }
.hint { margin: 10px 0 0; font-size: 0.78rem; color: var(--muted); }"""

ADMIN_SCRIPT_JS = """
  var pendingConfirm = null;

  function applyAdminParts(data) {
    var bat = data.battery || {};
    var batteryCard = $("battery-card");
    if (batteryCard) {
      if (bat.available) {
        batteryCard.classList.toggle("low", !!bat.low);
        setText("battery-main", (bat.capacity === null || bat.capacity === undefined) ? "—" : bat.capacity + "%");
        setBar("battery-bar", bat.capacity);
        var parts = [];
        if (bat.status_label) { parts.push(bat.status_label); }
        if (bat.temp_c !== null && bat.temp_c !== undefined && isFinite(Number(bat.temp_c))) {
          parts.push(Number(bat.temp_c).toFixed(1) + "°C");
        }
        setText("battery-sub", parts.length ? parts.join(" · ") : (bat.text || "—"));
        $("battery-warn").hidden = !bat.low;
      } else {
        batteryCard.classList.remove("low");
        setText("battery-main", "—");
        setBar("battery-bar", null);
        setText("battery-sub", "배터리 정보를 읽지 못했어요");
        $("battery-warn").hidden = true;
      }
    }

    var ram = data.ram || {};
    if (ram.available) {
      setText("ram-main", (ram.percent === null || ram.percent === undefined) ? "—" : ram.percent + "%");
      setBar("ram-bar", ram.percent);
      setText("ram-sub", ram.text || "—");
    } else {
      setText("ram-main", "—");
      setBar("ram-bar", null);
      setText("ram-sub", "메모리 정보를 읽지 못했어요");
    }

    var disk = data.disk || {};
    if (disk.available) {
      setText("disk-main", (disk.free_gb === null || disk.free_gb === undefined) ? "—" : "여유 " + disk.free_gb + " GB");
      setBar("disk-bar", disk.used_percent);
      setText("disk-sub", "전체 " + fmtText(disk.total_gb) + " GB · " + fmtText(disk.used_percent) + "% 사용");
    } else {
      setText("disk-main", "—");
      setBar("disk-bar", null);
      setText("disk-sub", "저장공간 정보를 읽지 못했어요");
    }

    setText("shutdown-text", data.last_shutdown_text);
  }

  var CONFIRM_TEXT = {
    restart: "정말로 봇을 재시작할까요? 잠깐 연결이 끊겼다가 몇 초 뒤에 다시 돌아와요.",
    update: "깃허브에서 새 코드를 받아 적용하고 봇을 재시작할까요?"
  };
  function openConfirm(action) {
    pendingConfirm = action;
    setText("confirm-text", CONFIRM_TEXT[action] || "");
    $("main-controls").hidden = true;
    $("confirm-box").hidden = false;
    $("confirm-no").focus();
  }
  function closeConfirm() {
    pendingConfirm = null;
    $("confirm-box").hidden = true;
    $("main-controls").hidden = false;
  }
  function onActionDone(payload) {
    if (payload.action === "restart") {
      setSync("봇을 재시작하고 있어요. 잠시만 기다려 주세요…", false);
      return true;
    }
    if (payload.action === "update") {
      setSync("업데이트를 진행하고 있어요. 잠시만 기다려 주세요…", false);
      return true;
    }
    return false;
  }
  function initAdminParts() {
    $("restart-btn").addEventListener("click", function () { openConfirm("restart"); });
    $("update-btn").addEventListener("click", function () { openConfirm("update"); });
    $("confirm-no").addEventListener("click", closeConfirm);
    $("confirm-yes").addEventListener("click", function () {
      var action = pendingConfirm;
      closeConfirm();
      if (action) { sendAction({ action: action }); }
    });
  }
"""


def render_dashboard_html(version_text: str, *, authenticated: bool) -> str:
    """대시보드 HTML 을 만든다 (`version_text` 는 이미 html.escape 된 값).

    관리자로 로그인했으면 폰 상태 카드(배터리·RAM·저장공간)와 봇 제어 카드
    (재시작·업데이트)가 들어간 전체 화면을, 아니면 공개 화면(핑·업타임·음성/서버·
    재생곡·대기열 + 스킵/일시정지/나가기)과 잠금 안내만 넣는다. 공개 화면 HTML
    에는 관리자 전용 카드·스크립트 조각이 아예 들어가지 않는다.
    """
    if authenticated:
        replacements = {
            "__TOPBAR_AUTH__": ADMIN_TOPBAR_HTML,
            "__ADMIN_STYLE__": ADMIN_STYLE_CSS,
            "__ADMIN_STATUS_CARDS__": ADMIN_STATUS_CARDS_HTML,
            "__UPTIME_SUB__": ADMIN_UPTIME_SUB_HTML,
            "__LOCKED_STATUS_CARD__": "",
            "__CONTROL_SECTION__": ADMIN_CONTROL_SECTION_HTML,
            "__ADMIN_SCRIPT__": ADMIN_SCRIPT_JS,
        }
    else:
        replacements = {
            "__TOPBAR_AUTH__": PUBLIC_TOPBAR_HTML,
            "__ADMIN_STYLE__": "",
            "__ADMIN_STATUS_CARDS__": "",
            "__UPTIME_SUB__": PUBLIC_UPTIME_SUB_HTML,
            "__LOCKED_STATUS_CARD__": PUBLIC_LOCKED_STATUS_CARD_HTML,
            "__CONTROL_SECTION__": PUBLIC_LOCKED_CONTROL_SECTION_HTML,
            "__ADMIN_SCRIPT__": "",
        }
    page = DASHBOARD_PAGE_HTML.replace("__VERSION_TEXT__", version_text)
    for token, value in replacements.items():
        page = page.replace(token, value)
    return page

"""🌐 Bot UI 실시간 웹 대시보드 (aiohttp.web 내장 · 추가 pip 패키지 없음).

`discord.py` 가 이미 의존하는 `aiohttp` 만으로 동작하는 작은 웹 서버예요.
- 공개 뮤직 대시보드 (`GET /`) — 로그인 없이 검색·추가·재생 제어·탐색(seek)·대기열·볼륨·서버/음성 채널 선택
- 관리자 로그인 (`GET /login`, `POST /login`, `POST /logout`) + HMAC 서명 세션 쿠키(30일)
- 실시간 상태 API (`GET /api/status?guild_id=...`) — 공개 필드(서버·음성 채널·재생 상태)는 누구나,
  핑·업타임·배터리·RAM·저장공간·이전 꺼짐·허용 사용자는 관리자만
- 검색 API (`GET /api/search`, `POST /api/search`) — YouTube youtubei 직통 검색 + 10분 TTL 캐시 (최대 5곡, 실패 시 yt-dlp flat 폴백 · Bot UI 12.3)
- 제어 API (`POST /api/action`) — 스킵 · 일시정지/재개 · 나가기 · 채널 입장 · 곡 추가 · 반복 · 셔플 · 정지 ·
  처음부터 · 탐색(seek) · 볼륨 · 대기열 빼기/비우기(공개) · 재시작 · 업데이트(관리자 전용, 미인증 시 401).
  음악 액션 응답에는 최신 `status` 스냅샷이 함께 돌아가고, 화면은 1.5초 적응형 폴링을 쓴다.
- 상태·관리 페이지 탭은 관리자 비밀번호 로그인 전용 (미인증이면 로그인 게이트 표시)
- 모바일·PC 반응형 단일 HTML 페이지 (`GET /`) — 외부 CDN 없음

봇 본체(`bot.py`)는 `setup_hook()` 에서 `DashboardServer.start()` 를 부르고
`close()` 에서 `stop()` 으로 깔끔하게 정리해요. 포트 바인딩에 실패해도 봇은 계속 실행됩니다.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import datetime
import gzip
import hashlib
import hmac
import html
import inspect
import json
import logging
import math
import os
import random
import re
import secrets as secrets_module
import subprocess
import threading
import time
import urllib.parse
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import aiohttp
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
# Bot UI 14.0: "로그인 자꾸 풀림" 수정 — 관리자·Discord 세션을 30일로 유지한다
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60         # 30일
SESSION_MESSAGE_PREFIX = "botui-dashboard-session"
# Bot UI 12.5: 봇 재시작(?업데이트 · ?재시작) 뒤에도 로그인이 풀리지 않도록
# Discord OAuth2 세션·관리자 세션을 .dashboard_sessions.json 에 영속 저장한다 (0600 · gitignore)
SESSIONS_FILENAME = ".dashboard_sessions.json"
SESSIONS_STORE_VERSION = 1
MAX_PERSISTED_DISCORD_SESSIONS = 500
RANDOM_PASSWORD_BYTES = 12                      # token_urlsafe(12) → 16글자 랜덤 비밀번호
# Bot UI 14.0: gzip 압축 — 큰 HTML/JSON 응답을 6~7배 작게 보낸다
GZIP_MIN_BYTES = 512
GZIP_RESPONSE_PATHS = {"/", "/admin", "/login", "/api/status", "/api/lyrics", "/api/lyrics/translate"}

AUTO_REFRESH_SECONDS = 1.5
QUEUE_PREVIEW_LIMIT = 5
QUEUE_JSON_LIMIT = 100
SEARCH_RESULT_LIMIT = 5
SEARCH_TIMEOUT_SECONDS = 20.0
ADD_TIMEOUT_SECONDS = 45.0
MAX_SEARCH_QUERY_LENGTH = 200
WEB_REQUESTER_NAME = "웹 대시보드"
# Bot UI 12.3: Discord 로그인 사용자가 음성 채널에 없을 때 `+ 추가`를 막는 안내 문구
VOICE_CHANNEL_REQUIRED_FOR_ADD_MESSAGE = "먼저 음성 채널에 들어가 주세요!"
# Bot UI 12.3: 검색 응답 직후 앞의 몇 곡을 미리 풀지 (응답은 기다리지 않음)
SEARCH_PREFETCH_COUNT = 1
ALLOWED_MEDIA_HOSTS = ("youtube.com", "youtu.be")

# 로그인 실패 시 무차별 대입을 늦추는 짧은 지연(초). 테스트에서는 0으로 바꿔요.
LOGIN_FAILURE_DELAY_SECONDS = 0.25
# 제어 응답을 먼저 돌려준 뒤 재시작·업데이트를 시작하기까지의 여유(초)
RESTART_DELAY_SECONDS = 0.3
UPDATE_DELAY_SECONDS = 0.2
# Bot UI 13.4: 관리자 전용 새 업데이트 확인 — 5분(300초)에 한 번, 백그라운드 비동기로 origin/main 과
# 로컬 HEAD 를 비교한다. /api/status 는 캐시된 값만 읽어 절대 기다리지 않는다.
UPDATE_CHECK_INTERVAL_SECONDS = 300
UPDATE_CHECK_TIMEOUT_SECONDS = 4.0
UPDATE_CHECK_REMOTE_REF = "refs/heads/main"
REMOTE_VERSION_RE = re.compile(r"^\d+(?:\.\d+){1,3}$")
DASHBOARD_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Bot UI 13.4: 서버 배터리 잔량 경고 기준 — 이 값 이하(≤ 15%)이고 충전 중이 아닐 때만 경고한다
BATTERY_WARNING_THRESHOLD_PERCENT = 15

# Bot UI 15.0: 실시간 싱크 가사 (LRCLIB → NetEase → QQ · 무료 · API 키 없음 · 각 단계 4초 타임아웃)
LYRICS_API_GET_URL = "https://lrclib.net/api/get"
LYRICS_API_SEARCH_URL = "https://lrclib.net/api/search"
LYRICS_NETEASE_SEARCH_URL = "https://music.163.com/api/cloudsearch/pc"
LYRICS_NETEASE_LYRIC_URL = "https://music.163.com/api/song/lyric"
LYRICS_QQ_SEARCH_URL = "https://c.y.qq.com/soso/fcgi-bin/client_search_cp"
LYRICS_QQ_LYRIC_URL = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
LYRICS_SOURCE_ORDER = ("lrclib", "netease", "qq")
LYRICS_TIMEOUT_SECONDS = 4.0
LYRICS_CACHE_MAX_ENTRIES = 60
LYRICS_CACHE_TTL_SECONDS = 6 * 60 * 60           # 찾은 가사는 6시간 캐시
LYRICS_NEGATIVE_CACHE_TTL_SECONDS = 30 * 60      # 못 찾은 곡도 30분 캐시 (가사 서버 도배 방지)
# Bot UI 16.5: 한국어 곡명 영문 제목 자동 폴백 — 제목 번역은 24시간 메모리 캐시 · 영문 후보는 길이 ±6초 이내만 인정
LYRICS_TITLE_TRANSLATE_TTL_SECONDS = 24 * 60 * 60
LYRICS_TITLE_TRANSLATE_MAX_ENTRIES = 120
LYRICS_ENGLISH_FALLBACK_MAX_DURATION_TIER = 1
LYRICS_USER_AGENT = "Bot UI 15.0 (Discord music bot dashboard)"
LYRICS_MAX_QUERY_LENGTH = 120
LYRICS_DURATION_TOLERANCE_SECONDS = 2.5
LYRICS_DURATION_MAX_DIFF_SECONDS = 15.0
# Bot UI 16.1: 길이 근접 순위 — ±6초 이내를 최우선, ±15초 그다음, 25초 초과는 마지막 수단
LYRICS_DURATION_STRONG_DIFF_SECONDS = 6.0
LYRICS_DURATION_FAR_DIFF_SECONDS = 25.0
LYRICS_NETEASE_HEADERS = {"Referer": "https://music.163.com/"}
LYRICS_QQ_HEADERS = {"Referer": "https://y.qq.com/"}

# Bot UI 16.0/16.2: 가사 한국어 번역 — 유료/무료 LLM 우선순위 체인 + 무료 폴백
#   GEMINI_API_KEY → OPENAI_API_KEY → DEEPL_API_KEY → Google Translate(gtx) → MyMemory
#   일본어(가나)·한자·영어 가사처럼 한국어가 아닌 줄에만 한국어 뜻을 붙인다 (줄별 감지 · sl=auto 금지).
#   한국어 줄은 감지 단계에서 바로 건너뛰어 외부 요청 0회 · 에코 0, 번역 결과는 (원문, 제공자 태그, 목표 언어) 해시 키로 캐시.
LYRICS_TRANSLATE_API_URL = "https://translate.googleapis.com/translate_a/single"
LYRICS_TRANSLATE_MYMEMORY_URL = "https://api.mymemory.translated.net/get"
LYRICS_TRANSLATE_GEMINI_URL_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
LYRICS_TRANSLATE_GEMINI_DEFAULT_MODEL = "gemini-3.8-flash"
LYRICS_TRANSLATE_OPENAI_URL = "https://api.openai.com/v1/chat/completions"
LYRICS_TRANSLATE_OPENAI_DEFAULT_MODEL = "gpt-4o-mini"
LYRICS_TRANSLATE_DEEPL_FREE_URL = "https://api-free.deepl.com/v2/translate"
LYRICS_TRANSLATE_DEEPL_PRO_URL = "https://api.deepl.com/v2/translate"
LYRICS_TRANSLATE_TARGET = "ko"
LYRICS_TRANSLATE_TIMEOUT_SECONDS = 5.0
# Bot UI 17.0: LLM 번역 요청 하나의 상한을 20초 → 10초로 조인다 (라이브 60초 멈춤 픽스)
LYRICS_TRANSLATE_LLM_TIMEOUT_SECONDS = 10.0
LYRICS_TRANSLATE_DEEPL_TIMEOUT_SECONDS = 10.0
# 무료 번역 폴백(Google gtx → MyMemory) 전체에 주는 시간 예산 — 여러 묶음을 순서대로 부르다
# 합계가 수십 초로 늘어나지 않게 한다
LYRICS_TRANSLATE_FREE_TOTAL_TIMEOUT_SECONDS = 6.0
LYRICS_TRANSLATE_CACHE_MAX_ENTRIES = 80
LYRICS_TRANSLATE_CACHE_TTL_SECONDS = 24 * 60 * 60
LYRICS_TRANSLATE_MAX_LINES = 240
LYRICS_TRANSLATE_BATCH_LINES = 40
LYRICS_TRANSLATE_BATCH_CHARS = 1200
LYRICS_TRANSLATE_LLM_BATCH_LINES = 80
LYRICS_TRANSLATE_LLM_BATCH_CHARS = 3600
LYRICS_TRANSLATE_MYMEMORY_MAX_CHARS = 450
LYRICS_TRANSLATE_USER_AGENT = "Mozilla/5.0 (Bot UI 16.3 lyrics translation)"
# Bot UI 16.9/17.0: 제미나이 번역 — 긴 곡(60~70줄)에서도 빠르게 끝나도록 경화
#   · 줄 수·글자 수에 맞춰 maxOutputTokens 를 넉넉히(최소 8192 · 최대 32768)
#   · Bot UI 17.0: Gemini 2.5+ Flash 는 thinkingConfig(thinkingBudget=0) 으로 숨은 사고 토큰을 끈다 —
#     이게 없으면 gemini-3.8-flash 가 번역 전에 20~60초를 사고 토큰에 쓰며 화면이 멈췄다
#   · 전체 제미나이 시간 상한 10초 (요청 하나 timeout ≤ 10초 · 일시 오류 429/5xx 만 1회 짧게 재시도)
#   · 묶음을 반으로 쪼개 재귀 재시도하지 않는다 (호출이 불어나 60초 넘게 걸리던 원인 제거)
LYRICS_TRANSLATE_GEMINI_TIMEOUT_SECONDS = 10.0
LYRICS_TRANSLATE_GEMINI_TOTAL_TIMEOUT_SECONDS = 10.0
LYRICS_TRANSLATE_GEMINI_MAX_ATTEMPTS = 2
LYRICS_TRANSLATE_GEMINI_RETRY_DELAY_SECONDS = 0.5
LYRICS_TRANSLATE_GEMINI_OUTPUT_TOKENS_MIN = 8192
LYRICS_TRANSLATE_GEMINI_OUTPUT_TOKENS_MAX = 32768

# Bot UI 16.6/16.8/17.1: YouTube 수동 자막(CC) 가사 소스 — 커버·라이브·가사 영상은 0.00초 싱크 원문 + 사람이 만든 한국어 번역
#   · Bot UI 17.1: Piped API(/streams/<id>)로 수동 자막 목록을 먼저 빠르게 읽는다 (yt-dlp 프로세스 없음 · 2.0초)
#   · Piped 가 실패·예외·빈 응답이면 즉시 yt-dlp 로 수동 자막(subtitles)을 확인한다
#     (자동 생성 자막 automatic_captions 는 쓰지 않는다 · Bot UI 17.2: 14초 · 기본 클라이언트 실패 시 youtube:player_client=visionos 재시도)
#   · ko + 원문(ja → en → 기타)을 시간 겹침으로 짝지어 원문 줄 아래에 사람 번역(tr)을 단다 (translation_provider: "youtube-cc")
#   · 실패하면 한 줄 경고 로그 · 영상 ID별 6시간 LRU 캐시 · 없으면 LRCLIB · NetEase · QQ 로 조용히 폴백
YT_CC_TIMEOUT_SECONDS = 18.0            # Bot UI 17.2: Piped 2초 + yt-dlp 14초 + 자막 다운로드 3초 여유 (25초 요청 상한 안)
YT_CC_PIPED_TIMEOUT_SECONDS = 2.0   # Bot UI 17.1: 2.5 → 2.0초 (Piped 가 안 되면 곧바로 yt-dlp 로 넘어가도록)
YT_CC_YTDLP_TIMEOUT_SECONDS = 14.0   # Bot UI 17.2: 8.0 → 14.0초 (S22+ Termux yt-dlp 수동 자막 추출 9~12초 실측)
YT_CC_YTDLP_WAIT_SECONDS = 14.5     # Bot UI 17.2: 8.5 → 14.5초 (fetch_lyrics 가 커버·라이브 영상에서 yt-dlp 수동 자막을 기다리는 상한)
YT_CC_YTDLP_PLAYER_CLIENT_FALLBACK = "visionos"   # Bot UI 17.1: 기본 추출 실패 시 youtube:player_client=visionos 재시도
YT_CC_SUBTITLE_FETCH_TIMEOUT_SECONDS = 3.0
YT_CC_PIPED_INSTANCES = ("https://api.piped.private.coffee",)
YT_CC_CACHE_TTL_SECONDS = 6 * 60 * 60
YT_CC_NEGATIVE_CACHE_TTL_SECONDS = 30 * 60
YT_CC_CACHE_MAX_ENTRIES = 40
YT_CC_MAX_CAPTION_BYTES = 2 * 1024 * 1024
YT_CC_USER_AGENT = "Mozilla/5.0 (Bot UI 16.9 youtube cc lyrics)"
YT_CC_FORMAT_PREFERENCE = ("json3", "vtt", "srv3", "srt", "ttml")
# Bot UI 17.2: YouTube 수동 자막이 ko 하나뿐인 일본어·외국어 곡 —
#   사람 한국어 번역(ko CC)의 0.00초 타임스탬프는 그대로 두고, 병렬 LRCLIB · NetEase · QQ 가 돌려준
#   깨끗한 원문 싱크 가사를 offset 정렬로 짝지어 큰 글씨 원문 + 아래 사람 번역(tr) 으로 보여 준다.
YT_CC_PAIR_TIME_TOLERANCE_SECONDS = 2.0
YT_CC_PAIR_MIN_MATCH_RATIO = 0.45
# Bot UI 17.4: 유튜브 ko 수동 자막 제작자가 한 줄을 두 큐로 쪼개 놓은 경우(예: "그래" + "신의 뜻대로 모두 고마워"),
#   짝 없는 두 번째 cue 가 원문 없는 한국어 전용 큰 줄로 튀어나오지 않도록 직전 일본어 원문 줄의 tr 에 합친다.
#   합치는 조건: 직전 매칭 cue 와의 간격 ≤ 3.0초 · 다음 매칭 일본어 줄보다 앞 · 자기 원문 줄이 없음.
YT_CC_ORPHAN_KO_MERGE_GAP_SECONDS = 3.0
_YT_CC_JAPANESE_TITLE_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\u4e00-\u9fff]")
_YT_CC_ORIGINAL_HEADER_CREDIT_RE = re.compile(
    r"^\s*(?:作詞|作曲|編曲|訳詞|翻訳|歌唱|歌|Vo\.?|Vocal|Vocals|Lyric[s]?|Music|Arrangement|Arranger|Composer|"
    r"Produced|Producer|Mix(?:ed)?|Master(?:ed|ing)?|Illustration|Movie|動画|絵|イラスト|Recording|Words|Melody)"
    r"\s*[:：]",
    re.IGNORECASE,
)
_YT_CC_LATIN_NAME_HEADER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .,&'’\-]{0,40}$")

# Bot UI 16.6: 썸네일 same-origin 프록시 (GET /api/thumb?url=...)
#   YouTube 썸네일 CDN 이 CORS 를 막거나 캔버스가 오염(tainted)돼 전체화면 가사 블러·밝기 감지가 조용히
#   실패하던 문제를 고친다. 엄격한 SSRF 허용 목록 · 5초 타임아웃 · 3MB 상한 · 6시간 LRU 캐시(32개).
THUMB_PROXY_ALLOWED_HOSTS = frozenset({
    "i.ytimg.com",
    "img.youtube.com",
    "i9.ytimg.com",
    "lh3.googleusercontent.com",
    "yt3.ggpht.com",
})
THUMB_PROXY_TIMEOUT_SECONDS = 5.0
THUMB_PROXY_MAX_BYTES = 3 * 1024 * 1024
THUMB_PROXY_CACHE_MAX_ENTRIES = 32
THUMB_PROXY_CACHE_TTL_SECONDS = 6 * 60 * 60
THUMB_PROXY_CACHE_CONTROL = "public, max-age=21600"
THUMB_PROXY_MAX_URL_LENGTH = 2048
THUMB_PROXY_MAX_REDIRECTS = 2
THUMB_PROXY_USER_AGENT = "Mozilla/5.0 (Bot UI 16.6 thumbnail proxy)"

# Bot UI 14.5: 허용 사용자 이름 캐시 — 봇 재시작 직후 Discord 캐시가 비어 있어도
# 백그라운드 `fetch_user` 조회로 이름(F2X 등)을 되찾아 캐시에 기억한다 (/api/status 는 기다리지 않음)
ALLOWED_USER_NAME_CACHE_TTL_SECONDS = 6 * 60 * 60
ALLOWED_USER_NAME_RETRY_SECONDS = 60.0
ALLOWED_USER_NAME_FETCH_TIMEOUT_SECONDS = 6.0

MAX_REQUEST_BODY_BYTES = 64 * 1024
MAX_TEXT_LENGTH = 120

ALLOWED_ACTIONS = (
    "skip",
    "toggle_pause",
    "leave",
    "restart",
    "update",
    "join",
    "add",
    "enqueue",
    "loop",
    "repeat",
    "volume",
    "crossfade",
    "queue_remove",
    "queue_clear",
    "shuffle",
    "stop",
    "replay",
    "seek",
)
GUILD_ACTIONS = (
    "skip",
    "toggle_pause",
    "leave",
    "join",
    "add",
    "enqueue",
    "loop",
    "repeat",
    "volume",
    "queue_remove",
    "queue_clear",
    "shuffle",
    "stop",
    "replay",
    "seek",
)
EVENT_LOOP_ACTIONS = ("restart", "update")

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline' https://cdn.jsdelivr.net; script-src 'unsafe-inline'; "
        "connect-src 'self' https://cdn.jsdelivr.net; img-src 'self' data: blob: https:; font-src https://cdn.jsdelivr.net data:; form-action 'self'; "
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

    우선순위: `DASHBOARD_PASSWORD` → `WEB_DASHBOARD_PASSWORD` 환경변수 →
    `.dashboard_secret` 파일(앞뒤 공백 제거) → 새 랜덤 비밀번호를 만들어
    `.dashboard_secret` 에 저장(권한 600).
    """
    env = os.environ if environ is None else environ
    for key in ("DASHBOARD_PASSWORD", "WEB_DASHBOARD_PASSWORD"):
        env_password = (env.get(key) or "").strip()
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
        if forwarded.split(",")[0].strip().lower() == "https":
            return True
        # Cloudflare Tunnel 은 CF-Visitor: {"scheme":"https"} 도 함께 보낸다
        visitor = request.headers.get("CF-Visitor", "")
        if visitor:
            try:
                if str(json.loads(visitor).get("scheme") or "").strip().lower() == "https":
                    return True
            except (ValueError, TypeError, AttributeError):
                pass
        return False
    except Exception:
        return False


def session_cookie_kwargs(request: web.Request, max_age: int) -> Dict[str, Any]:
    """Bot UI 14.0: 로그인·OAuth 쿠키에 항상 같은 속성을 싣는다 (Path=/ · HttpOnly · SameSite=Lax · Secure)."""
    return {
        "max_age": int(max_age),
        "path": "/",
        "httponly": True,
        "samesite": "Lax",
        "secure": is_secure_request(request),
    }


def is_authenticated(request: web.Request) -> bool:
    secret = request.app.get(DASHBOARD_SECRET_KEY) or ""
    cookie = request.cookies.get(SESSION_COOKIE_NAME)
    return verify_session_token(cookie, secret)


# ---------------------------------------------------------------------------
# Bot UI 12.0 — 소식 (CHANGELOG.json + 관리자 공지 .notices.json)
# ---------------------------------------------------------------------------
CHANGELOG_FILENAME = "CHANGELOG.json"
NOTICES_FILENAME = ".notices.json"
MAX_NOTICE_TITLE_LENGTH = 80
MAX_NOTICE_BODY_LENGTH = 2000
MAX_NOTICES = 100
NOTICE_TAGS = ("공지", "업데이트")
# Bot UI 12.1 — 소식 등록 시 디스코드 알림 (임베드 한도·짧은 전송 타임아웃)
NOTICE_DISCORD_TITLE_LIMIT = 256
NOTICE_DISCORD_BODY_LIMIT = 4096
NOTICE_DISCORD_FOOTER_URL = "https://ysb131211.dev"
NOTICE_DISCORD_TIMEOUT_SECONDS = 5.0
NOTICE_DISCORD_COLORS = {"공지": 0xF59E0B, "업데이트": 0x5865F2}
KST = datetime.timezone(datetime.timedelta(hours=9))


def resolve_changelog_path(base_dir: Optional[str] = None) -> str:
    """`CHANGELOG.json` 경로. 기본은 `web_dashboard.py` 옆 폴더예요."""
    root = base_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(root, CHANGELOG_FILENAME)


def resolve_notices_path(base_dir: Optional[str] = None) -> str:
    """관리자가 작성한 소식 `.notices.json` 경로. 기본은 `web_dashboard.py` 옆 폴더예요."""
    root = base_dir or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(root, NOTICES_FILENAME)


def resolve_sessions_path(base_dir: Optional[str] = None) -> str:
    """Bot UI 12.5: 로그인 세션 영속 파일 `.dashboard_sessions.json` 경로.

    Bot UI 14.0: 기본은 언제나 이 파일(`web_dashboard.py`) 옆 폴더로 고정한다 —
    봇을 다른 작업 디렉터리에서 실행해도 세션 파일을 cwd 기준으로 찾지 않는다.
    `.dashboard_secret` 과 같은 폴더이고 `.gitignore` 에 들어 있어 깃허브에 올라가지 않는다.
    """
    root = os.path.abspath(base_dir) if base_dir else DASHBOARD_BASE_DIR
    return os.path.join(root, SESSIONS_FILENAME)


def hash_session_token(token: Optional[str]) -> str:
    """세션 토큰 원문 대신 저장·비교할 SHA-256 해시 (파일에 토큰 원문을 쓰지 않는다)."""
    if not token or not isinstance(token, str):
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def session_token_expiry(token: Optional[str]) -> int:
    """`만료시각.서명` 토큰에서 만료시각(epoch 초)을 꺼낸다. 형식이 아니면 0."""
    if not token or not isinstance(token, str):
        return 0
    expiry_text, dot, _signature = token.partition(".")
    if not dot or not expiry_text.isdigit():
        return 0
    return int(expiry_text)


def format_kst_date(epoch: Optional[float] = None) -> str:
    """KST 기준 `YYYY-MM-DD` 날짜 문자열."""
    moment = (
        datetime.datetime.now(KST)
        if epoch is None
        else datetime.datetime.fromtimestamp(float(epoch), tz=KST)
    )
    return moment.strftime("%Y-%m-%d")


def format_short_date(date_text: Any) -> str:
    """`2026-12-26` → `12. 26.` (삼성 멤버스 소식 목록의 작은 날짜 스타일)."""
    try:
        parsed = datetime.datetime.strptime(str(date_text)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return str(date_text or "")
    return f"{parsed.month}. {parsed.day:02d}."


def format_full_date(date_text: Any) -> str:
    """`2026-12-26` → `2026년 12월 26일` (소식 상세 보기용 전체 날짜)."""
    try:
        parsed = datetime.datetime.strptime(str(date_text)[:10], "%Y-%m-%d")
    except (TypeError, ValueError):
        return str(date_text or "")
    return f"{parsed.year}년 {parsed.month}월 {parsed.day}일"


def _date_sort_timestamp(date_text: Any) -> float:
    try:
        parsed = datetime.datetime.strptime(str(date_text)[:10], "%Y-%m-%d").replace(
            tzinfo=KST
        )
        return parsed.timestamp()
    except (TypeError, ValueError):
        return 0.0


# Bot UI 15.4: 소식 글 정리 — `**굵게**` · `` `코드` `` · ### 제목 · - 목록 · [링크](url) 같은
# 마크다운 장식을 걷어 내고 평문으로 만든다. 소식 화면에 별표·백틱이 '알 수 없는 글자'로 보이지 않게 한다.
_MD_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((?:https?://[^)\s]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_MD_CODE_SPAN_RE = re.compile(r"`([^`\n]+)`")
_MD_HEADING_RE = re.compile(r"(?m)^\s{0,3}#{1,6}\s+")
_MD_BULLET_RE = re.compile(r"(?m)^\s*[-*]\s+")
_MD_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")


def sanitize_changelog_text(text: Any) -> str:
    """마크다운 장식을 걷어 낸 평문 소식 글을 돌려준다 (Bot UI 15.4 · HTML 을 쓰지 않는다).

    `**굵게**` · `` `코드` `` 는 글자만 남기고, 짝이 안 맞아 남은 `**` · 백틱도 지운다.
    줄바꿈은 살리고 가로 공백만 정리한다.
    """
    if not isinstance(text, str):
        return ""
    out = text.replace("\r\n", "\n").replace("\r", "\n")
    out = _MD_LINK_RE.sub(lambda m: m.group(1), out)
    out = _MD_BOLD_RE.sub(lambda m: m.group(1), out)
    out = _MD_STRIKE_RE.sub(lambda m: m.group(1), out)
    out = _MD_CODE_SPAN_RE.sub(lambda m: m.group(1), out)
    out = _MD_HEADING_RE.sub("", out)
    out = _MD_BULLET_RE.sub("", out)
    out = out.replace("**", "").replace("`", "")
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def load_changelog_entries(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """`CHANGELOG.json` 을 읽어 소식 항목(최신 버전 순)으로 정리한다."""
    target = path or resolve_changelog_path()
    raw_entries: List[Any] = []
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            raw_entries = data.get("entries") or []
        elif isinstance(data, list):
            raw_entries = data
    except (OSError, ValueError, TypeError):
        raw_entries = []
    if not isinstance(raw_entries, list):
        raw_entries = []
    entries: List[Dict[str, Any]] = []
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        version = _short_text(item.get("version") or "", 20)
        title = _short_text(sanitize_changelog_text(item.get("title") or ""), 140)
        if not title and not version:
            continue
        date_text = _short_text(item.get("date") or "", 10)
        raw_changes = item.get("changes") or []
        changes: List[str] = []
        if isinstance(raw_changes, list):
            for change in raw_changes:
                cleaned = sanitize_changelog_text(str(change))
                if cleaned:
                    changes.append(cleaned)
        entries.append(
            {
                "id": _short_text(item.get("id") or ("v" + version), 60),
                "version": version,
                "tag": _short_text(item.get("tag") or "업데이트", 12),
                "title": title,
                "date": date_text,
                "date_text": format_short_date(date_text),
                "date_full": format_full_date(date_text),
                "summary": _short_text(sanitize_changelog_text(item.get("summary") or ""), 240),
                "changes": changes,
                "body": sanitize_changelog_text(item.get("body") or ""),
                "custom": False,
                "created_at": _date_sort_timestamp(date_text),
            }
        )
    # 같은 날짜면 원본(CHANGELOG.json) 순서를 그대로 유지한다 (안정 정렬)
    entries.sort(key=lambda entry: entry["created_at"], reverse=True)
    return entries


def load_notices(path: Optional[str] = None) -> List[Dict[str, Any]]:
    """`.notices.json` 에 저장된 관리자 소식 목록을 읽는다 (없거나 깨졌으면 빈 목록)."""
    target = path or resolve_notices_path()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return []
    if isinstance(data, dict):
        data = data.get("notices") or []
    if not isinstance(data, list):
        return []
    notices: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        notice_id = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        if not notice_id or not title:
            continue
        try:
            created_at = float(item.get("created_at") or 0.0)
        except (TypeError, ValueError):
            created_at = 0.0
        notices.append(
            {
                "id": _short_text(notice_id, 60),
                "title": _short_text(title, MAX_NOTICE_TITLE_LENGTH),
                "body": str(item.get("body") or ""),
                "date": _short_text(item.get("date") or "", 10),
                "created_at": created_at,
                "tag": item.get("tag") if item.get("tag") in NOTICE_TAGS else "공지",
            }
        )
    return notices


def save_notices(path: str, notices: List[Dict[str, Any]]) -> None:
    """`.notices.json` 을 원자적으로 저장한다 (임시 파일에 쓴 뒤 os.replace)."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        pass
    temp_path = f"{path}.{secrets_module.token_hex(4)}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump({"notices": list(notices)}, fh, ensure_ascii=False, indent=2)
        try:
            os.chmod(temp_path, 0o600)
        except OSError:
            pass
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def build_notice_record(
    title: str, body: str, tag: Any = "공지", *, now: Optional[float] = None
) -> Dict[str, Any]:
    """새 관리자 소식 레코드 (id · title · body · date · created_at · tag)."""
    created = time.time() if now is None else float(now)
    return {
        "id": "notice-" + secrets_module.token_hex(6),
        "title": _short_text(title, MAX_NOTICE_TITLE_LENGTH),
        "body": str(body)[:MAX_NOTICE_BODY_LENGTH],
        "date": format_kst_date(created),
        "created_at": created,
        "tag": tag if tag in NOTICE_TAGS else "공지",
    }


def notice_to_entry(notice: Dict[str, Any]) -> Dict[str, Any]:
    """관리자 소식을 소식 목록·상세 화면용 항목으로 바꾼다."""
    created = float(notice.get("created_at") or 0.0)
    date_text = str(notice.get("date") or (format_kst_date(created) if created else ""))
    return {
        "id": str(notice.get("id") or ""),
        "version": "",
        "tag": notice.get("tag") if notice.get("tag") in NOTICE_TAGS else "공지",
        "title": _short_text(notice.get("title") or "", MAX_NOTICE_TITLE_LENGTH),
        "date": date_text,
        "date_text": format_short_date(date_text),
        "date_full": format_full_date(date_text),
        "summary": "",
        "changes": [],
        "body": str(notice.get("body") or ""),
        "custom": True,
        "created_at": created,
    }


def merge_changelog_and_notices(
    changelog_entries: List[Dict[str, Any]], notices: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """관리자 소식 + CHANGELOG.json 항목을 날짜 내림차순으로 합친다."""
    merged = list(changelog_entries) + [notice_to_entry(notice) for notice in notices]
    merged.sort(key=lambda entry: float(entry.get("created_at") or 0.0), reverse=True)
    return merged


# ---------------------------------------------------------------------------
# Bot UI 12.1 — 소식 디스코드 알림 (Discord 임베드 + 기존 알림 채널 재사용)
# ---------------------------------------------------------------------------
def truncate_discord_text(text: Any, limit: int) -> str:
    """Discord 임베드 글자 수 한도에 맞게 안전하게 자른다 (초과 시 말줄임표)."""
    raw = str(text if text is not None else "")
    if limit <= 0:
        return ""
    if len(raw) <= limit:
        return raw
    if limit == 1:
        return "…"
    return raw[: limit - 1].rstrip() + "…"


def coerce_notice_notify_flag(data: Dict[str, Any]) -> bool:
    """`notify_discord` 는 기본 true — false/0/off 같은 값만 끔으로 본다."""
    if not isinstance(data, dict) or "notify_discord" not in data:
        return True
    raw = data.get("notify_discord")
    if raw is None:
        return True
    if isinstance(raw, str):
        return raw.strip().lower() not in DISABLED_ENV_VALUES
    return bool(raw)


def build_notice_discord_embed(notice: Dict[str, Any]) -> Any:
    """관리자 소식용 Discord 임베드 (📢 공지 · ✨ 업데이트, 본문 4096자 제한, 푸터 링크)."""
    bot_mod = _bot_module()
    discord_mod = getattr(bot_mod, "discord", None)
    embed_cls = getattr(discord_mod, "Embed", None)
    if embed_cls is None:
        raise RuntimeError("Discord 임베드를 만들 수 없어요.")
    tag = notice.get("tag") if notice.get("tag") in NOTICE_TAGS else "공지"
    prefix = "✨ [업데이트]" if tag == "업데이트" else "📢 [공지]"
    title = f"{prefix} {_short_text(notice.get('title') or '', MAX_NOTICE_TITLE_LENGTH)}"
    embed = embed_cls(
        title=truncate_discord_text(title, NOTICE_DISCORD_TITLE_LIMIT),
        description=truncate_discord_text(
            notice.get("body") or "", NOTICE_DISCORD_BODY_LIMIT
        ),
        color=NOTICE_DISCORD_COLORS.get(tag, NOTICE_DISCORD_COLORS["공지"]),
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    embed.set_footer(text=NOTICE_DISCORD_FOOTER_URL)
    return embed


# Bot UI 15.4: 새 버전으로 업데이트된 뒤 디스코드에 올리는 안내 임베드 (제목 · 요약 · 정리된 불릿)
UPDATE_ANNOUNCE_DESC_LIMIT = 2000
UPDATE_ANNOUNCE_FIELD_VALUE_LIMIT = 1024
UPDATE_ANNOUNCE_MAX_BULLETS = 10


def build_update_announcement_embed(version: str, entry: Optional[Dict[str, Any]] = None) -> Any:
    """`Bot UI v15.4 업데이트 안내` Discord 임베드 (Bot UI 15.4).

    `entry` 는 CHANGELOG.json 의 해당 버전 항목(정리된 평문 불릿) — 없으면 제목과 기본 문구만 쓰는 임베드를 만든다.
    """
    bot_mod = _bot_module()
    discord_mod = getattr(bot_mod, "discord", None)
    embed_cls = getattr(discord_mod, "Embed", None)
    if embed_cls is None:
        raise RuntimeError("Discord 임베드를 만들 수 없어요.")
    ver = str(version or "").strip()
    title = truncate_discord_text(f"Bot UI v{ver} 업데이트 안내".strip(), NOTICE_DISCORD_TITLE_LIMIT)
    summary = ""
    bullets: List[str] = []
    if isinstance(entry, dict):
        summary = str(entry.get("summary") or "").strip()
        for change in entry.get("changes") or []:
            text = str(change).strip()
            if text:
                bullets.append(text)
    description = summary or f"Bot UI v{ver} 로 업데이트됐어요. 바뀐 내용을 정리했어요."
    embed = embed_cls(
        title=title,
        description=truncate_discord_text(description, UPDATE_ANNOUNCE_DESC_LIMIT),
        color=NOTICE_DISCORD_COLORS["업데이트"],
        timestamp=datetime.datetime.now(datetime.timezone.utc),
    )
    if bullets:
        lines: List[str] = []
        used = 0
        for text in bullets[:UPDATE_ANNOUNCE_MAX_BULLETS]:
            line = f"• {_short_text(text, 160)}"
            if used + len(line) + 1 > UPDATE_ANNOUNCE_FIELD_VALUE_LIMIT:
                break
            lines.append(line)
            used += len(line) + 1
        if lines:
            embed.add_field(name="바뀐 내용", value="\n".join(lines), inline=False)
    embed.set_footer(text=NOTICE_DISCORD_FOOTER_URL)
    return embed


def _iter_bot_guilds(bot: Any) -> List[Any]:
    guilds = getattr(bot, "guilds", None)
    if guilds is None:
        return []
    try:
        return list(guilds)
    except Exception:
        return []


async def _resolve_bot_channel(bot: Any, channel_id: Any) -> Any:
    """채널 ID 를 봇의 캐시(get_channel) → fetch_channel 순으로 찾는다."""
    if channel_id is None:
        return None
    resolver = getattr(bot, "_resolve_channel_by_id", None)
    if callable(resolver):
        try:
            result = resolver(channel_id)
            if inspect.isawaitable(result):
                result = await result
            if result is not None:
                return result
        except Exception:
            logger.debug("알림 채널(%s) 해석 실패", channel_id, exc_info=True)
    getter = getattr(bot, "get_channel", None)
    if callable(getter):
        try:
            result = getter(channel_id)
            if inspect.isawaitable(result):
                result = await result
            if result is not None:
                return result
        except Exception:
            logger.debug("알림 채널(%s) 캐시 조회 실패", channel_id, exc_info=True)
    fetcher = getattr(bot, "fetch_channel", None)
    if callable(fetcher):
        try:
            result = fetcher(channel_id)
            if inspect.isawaitable(result):
                result = await result
            return result
        except Exception:
            logger.debug("알림 채널(%s) 가져오기 실패", channel_id, exc_info=True)
    return None


async def collect_notice_discord_channels(bot: Any) -> List[Any]:
    """소식 알림을 보낼 디스코드 채널을 고른다 (스팸 없이 1곳씩).

    1. 봇이 기억하는 시작/알림 채널(`resolve_startup_greeting_channel_id`)이 있으면 그곳만.
    2. 없으면 배터리 부족 알림과 같은 방식(`collect_low_battery_alert_channels` /
       `choose_guild_alert_channel`)으로 서버마다 전송 가능한 채널 1곳씩.
    같은 채널이 여러 번 잡히지 않도록 id 로 중복을 제거한다.
    """
    channels: List[Any] = []
    seen_ids: Set[str] = set()

    def add(channel: Any) -> None:
        if channel is None:
            return
        raw_id = getattr(channel, "id", None)
        if raw_id is not None:
            key = str(raw_id)
            if key in seen_ids:
                return
            seen_ids.add(key)
        elif any(channel is existing for existing in channels):
            return
        channels.append(channel)

    bot_mod = _bot_module()
    coerce = getattr(bot_mod, "coerce_channel_id", None)

    startup_channel = None
    startup_resolver = getattr(bot, "resolve_startup_greeting_channel_id", None)
    if callable(startup_resolver):
        try:
            startup_id = startup_resolver()
            if inspect.isawaitable(startup_id):
                startup_id = await startup_id
            if callable(coerce):
                startup_id = coerce(startup_id)
            startup_channel = await _resolve_bot_channel(bot, startup_id)
        except Exception:
            logger.debug("시작 알림 채널을 확인하지 못했어요", exc_info=True)
    if startup_channel is None:
        picker = getattr(bot, "pick_startup_channel", None)
        if callable(picker):
            try:
                picked = picker()
                if inspect.isawaitable(picked):
                    picked = await picked
                if picked is not None and not isinstance(picked, (int, str)):
                    startup_channel = picked
                elif picked is not None:
                    picked_id = coerce(picked) if callable(coerce) else picked
                    startup_channel = await _resolve_bot_channel(bot, picked_id)
            except Exception:
                logger.debug("pick_startup_channel 호출 실패", exc_info=True)
    if startup_channel is not None:
        add(startup_channel)
        return channels

    collector = getattr(bot, "collect_low_battery_alert_channels", None)
    if callable(collector):
        try:
            collected = collector()
            if inspect.isawaitable(collected):
                collected = await collected
            for channel in list(collected or []):
                add(channel)
        except Exception:
            logger.debug("서버별 알림 채널을 모으지 못했어요", exc_info=True)
    if not channels:
        chooser = getattr(bot_mod, "choose_guild_alert_channel", None)
        if callable(chooser):
            for guild in _iter_bot_guilds(bot):
                try:
                    add(chooser(guild))
                except Exception:
                    logger.debug("서버 알림 채널 선택 실패", exc_info=True)
    return channels


# ---------------------------------------------------------------------------
# Bot UI 12.0 — Discord OAuth2 로그인 (선택 · .env 에 키가 없으면 꺼짐)
# ---------------------------------------------------------------------------
DISCORD_OAUTH_DEFAULT_REDIRECT_URI = "https://ysb131211.dev/api/auth/callback"
DISCORD_OAUTH_AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
DISCORD_OAUTH_TOKEN_URL = "https://discord.com/api/oauth2/token"
DISCORD_OAUTH_ME_URL = "https://discord.com/api/users/@me"
DISCORD_OAUTH_GUILDS_URL = "https://discord.com/api/users/@me/guilds"
DISCORD_OAUTH_SCOPES = "identify guilds"
DISCORD_STATE_COOKIE_NAME = "botui_discord_state"
DISCORD_SESSION_COOKIE_NAME = "botui_discord_session"
DISCORD_STATE_TTL_SECONDS = 600
# Bot UI 14.0: Discord 로그인이 일주일마다 풀리지 않도록 30일 유지
DISCORD_SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
DISCORD_OAUTH_TIMEOUT_SECONDS = 10.0
DISCORD_AVATAR_URL_TEMPLATE = (
    "https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=128"
)


class DiscordOAuthError(Exception):
    """Discord OAuth2 토큰 교환·프로필 조회 실패."""

    def __init__(self, message: str, status: int = 502) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def resolve_discord_oauth_config(environ=None) -> Dict[str, str]:
    """`.env` 의 DISCORD_CLIENT_ID · DISCORD_CLIENT_SECRET · DISCORD_REDIRECT_URI."""
    env = os.environ if environ is None else environ
    client_id = str(env.get("DISCORD_CLIENT_ID") or "").strip()
    client_secret = str(env.get("DISCORD_CLIENT_SECRET") or "").strip()
    redirect_uri = (
        str(env.get("DISCORD_REDIRECT_URI") or "").strip()
        or DISCORD_OAUTH_DEFAULT_REDIRECT_URI
    )
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }


def discord_oauth_configured(environ=None) -> bool:
    """DISCORD_CLIENT_ID 와 DISCORD_CLIENT_SECRET 이 둘 다 있을 때만 True."""
    config = resolve_discord_oauth_config(environ)
    return bool(config["client_id"] and config["client_secret"])


def build_discord_authorize_url(config: Dict[str, str], state: str) -> str:
    """Discord OAuth2 동의 화면 주소 (response_type=code · scope=identify guilds)."""
    query = urllib.parse.urlencode(
        {
            "client_id": config["client_id"],
            "redirect_uri": config["redirect_uri"],
            "response_type": "code",
            "scope": DISCORD_OAUTH_SCOPES,
            "state": state,
        }
    )
    return f"{DISCORD_OAUTH_AUTHORIZE_URL}?{query}"


def build_discord_avatar_url(user_id: Any, avatar_hash: Any) -> str:
    """Discord 사용자 ID·아바타 해시 → CDN 프로필 사진 주소 (없으면 빈 문자열)."""
    if not user_id or not avatar_hash:
        return ""
    hash_text = str(avatar_hash)
    ext = "gif" if hash_text.startswith("a_") else "png"
    return DISCORD_AVATAR_URL_TEMPLATE.format(
        user_id=str(user_id), avatar_hash=hash_text, ext=ext
    )


def normalize_discord_user(payload: Any) -> Dict[str, str]:
    """`/users/@me` 응답에서 화면에 보여 줄 최소 정보만 추린다 (토큰 없음)."""
    raw = payload if isinstance(payload, dict) else {}
    user_id = str(raw.get("id") or "")
    username = _short_text(raw.get("username") or "", 64)
    display_name = (
        _short_text(raw.get("global_name") or "", 64) or username or "디스코드 사용자"
    )
    return {
        "id": user_id,
        "username": username,
        "display_name": display_name,
        "avatar_url": build_discord_avatar_url(user_id, raw.get("avatar")),
    }


async def _discord_oauth_request_json(
    method: str, url: str, *, data=None, headers=None
) -> Tuple[int, Any]:
    """Discord API 에 요청하고 (상태코드, JSON 본문)을 돌려준다."""
    timeout = aiohttp.ClientTimeout(total=DISCORD_OAUTH_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(method, url, data=data, headers=headers) as response:
            status = response.status
            try:
                body = await response.json(content_type=None)
            except Exception:
                body = {}
            return status, body


async def exchange_discord_oauth_code(
    config: Dict[str, str], code: str
) -> Dict[str, Any]:
    """인증 코드 → access token (서버에서만 쓰고 클라이언트에 내보내지 않는다)."""
    data = {
        "client_id": config["client_id"],
        "client_secret": config["client_secret"],
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": config["redirect_uri"],
    }
    status, body = await _discord_oauth_request_json(
        "POST",
        DISCORD_OAUTH_TOKEN_URL,
        data=data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
    )
    if status != 200 or not isinstance(body, dict) or not body.get("access_token"):
        raise DiscordOAuthError("Discord 인증 코드를 확인하지 못했어요. 다시 로그인해 주세요.")
    return body


async def fetch_discord_oauth_user(access_token: str) -> Dict[str, Any]:
    """`GET /users/@me` — 로그인한 디스코드 사용자."""
    status, body = await _discord_oauth_request_json(
        "GET",
        DISCORD_OAUTH_ME_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        },
    )
    if status != 200 or not isinstance(body, dict) or not body.get("id"):
        raise DiscordOAuthError("Discord 프로필을 가져오지 못했어요.")
    return body


async def fetch_discord_oauth_guilds(access_token: str) -> List[Dict[str, Any]]:
    """`GET /users/@me/guilds` — 로그인한 사용자가 속한 서버 목록."""
    status, body = await _discord_oauth_request_json(
        "GET",
        DISCORD_OAUTH_GUILDS_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        },
    )
    if status != 200 or not isinstance(body, list):
        raise DiscordOAuthError("Discord 서버 목록을 가져오지 못했어요.")
    return [guild for guild in body if isinstance(guild, dict)]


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


def _safe_http_url(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if url.startswith("https://") or url.startswith("http://"):
        return url
    return None


def _requester_name(track: Any) -> str:
    requester = getattr(track, "requester", None)
    if requester is None:
        return ""
    for attr in ("display_name", "name"):
        value = getattr(requester, attr, None)
        if value:
            return _short_text(value, 40)
    return ""


_YT_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_youtube_video_id(value: Any) -> str:
    """Bot UI 16.6: 유튜브 영상 ID(11자) 또는 watch·youtu.be·shorts·embed·live 주소에서 영상 ID만 뽑는다."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    if _YT_VIDEO_ID_RE.match(raw):
        return raw
    try:
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").strip().lower()
    if host == "youtu.be" or host.endswith(".youtu.be"):
        candidate = parsed.path.strip("/").split("/")[0]
        return candidate if _YT_VIDEO_ID_RE.match(candidate) else ""
    if host == "youtube.com" or host.endswith(".youtube.com") or host.endswith("youtube-nocookie.com"):
        query_v = (urllib.parse.parse_qs(parsed.query).get("v") or [""])[0].strip()
        if _YT_VIDEO_ID_RE.match(query_v):
            return query_v
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
            candidate = parts[1]
            return candidate if _YT_VIDEO_ID_RE.match(candidate) else ""
    return ""


def serialize_track(track: Any) -> Dict[str, Any]:
    """대시보드에 내려 줄 곡 정보 (제목·채널·길이·썸네일·신청자·유튜브 영상 ID)."""
    bot_mod = _bot_module()
    title = _safe_title(getattr(track, "title", None) or "이름 없는 곡")
    uploader = _short_text(getattr(track, "uploader", None) or "", 80) or None
    duration_raw = getattr(track, "duration", None)
    duration_seconds: Optional[float] = None
    if duration_raw is not None and not isinstance(duration_raw, bool):
        try:
            candidate = float(duration_raw)
            if math.isfinite(candidate) and candidate >= 0:
                duration_seconds = candidate
        except (TypeError, ValueError):
            duration_seconds = None
    is_live = bool(getattr(track, "is_live", False))
    if is_live:
        duration_text = "🔴 LIVE"
    elif duration_seconds is not None:
        try:
            duration_text = bot_mod.format_duration(duration_seconds)
        except Exception:
            duration_text = "알 수 없음"
    else:
        duration_text = "알 수 없음"
    # Bot UI 16.6/16.7: YouTube 수동 자막(CC) 가사 소스가 영상을 바로 찾도록 영상 ID를 함께 내려 준다
    #   watch?v= · youtu.be/ · music.youtube.com/watch?v= · /shorts/ · /live/ 주소 모두 영상 ID로 뽑는다.
    video_id = (
        extract_youtube_video_id(getattr(track, "webpage_url", None))
        or extract_youtube_video_id(getattr(track, "original_url", None))
    )
    if not video_id:
        raw_track_id = getattr(track, "id", None)
        if isinstance(raw_track_id, str) and _YT_VIDEO_ID_RE.match(raw_track_id.strip()):
            video_id = raw_track_id.strip()
    return {
        "title": title,
        "uploader": uploader,
        "duration_seconds": duration_seconds,
        "duration_text": duration_text,
        "thumbnail": _safe_http_url(getattr(track, "thumbnail", None)),
        "requester": _requester_name(track) or None,
        "is_live": is_live,
        "video_id": video_id or None,
    }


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
        channel_id = getattr(channel, "id", None)
        players.append(
            {
                # 디스코드 눈송이 ID 는 JS 숫자 정확도(2^53)를 넘으므로 문자열로 보낸다
                "guild_id": str(guild_id) if guild_id is not None else None,
                "guild_name": _short_text(
                    getattr(guild, "name", None) or "알 수 없는 서버"
                ),
                "channel_id": str(channel_id) if channel_id is not None else None,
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


def collect_guilds(bot: Any) -> List[Dict[str, Any]]:
    """봇이 들어가 있는 서버 목록 (id·이름만 — 공개해도 안전한 정보)."""
    guilds: List[Dict[str, Any]] = []
    for guild in list(getattr(bot, "guilds", None) or []):
        guild_id = getattr(guild, "id", None)
        if guild_id is None:
            continue
        guilds.append(
            {
                "id": str(guild_id),
                "name": _short_text(getattr(guild, "name", None) or "알 수 없는 서버"),
            }
        )
    return guilds


def collect_voice_channels(guild: Any) -> List[Dict[str, Any]]:
    """선택한 서버의 음성 채널 목록 (id·이름, 순서대로)."""
    if guild is None:
        return []
    channels = list(getattr(guild, "voice_channels", None) or [])

    def _sort_key(channel: Any):
        position = getattr(channel, "position", 0)
        try:
            position = int(position)
        except (TypeError, ValueError):
            position = 0
        return (position, _short_text(getattr(channel, "name", None) or ""))

    result: List[Dict[str, Any]] = []
    for channel in sorted(channels, key=_sort_key):
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            continue
        result.append(
            {
                "id": str(channel_id),
                "name": _short_text(getattr(channel, "name", None) or "음성 채널"),
            }
        )
    return result


def resolve_user_voice_channel(
    guild: Any, discord_user_id: Optional[str]
) -> Tuple[Optional[str], Optional[str]]:
    """Discord 로그인 사용자가 선택한 서버에서 지금 들어가 있는 음성 채널 (id, 이름).

    `guild.get_member(int(user_id))` → `member.voice.channel` 순으로 찾고, 음성방에
    없거나 로그아웃 상태면 `(None, None)` 을 돌려준다.
    """
    if guild is None or discord_user_id is None:
        return None, None
    raw_id = str(discord_user_id).strip()
    if not raw_id:
        return None, None
    try:
        member_id = int(raw_id)
    except (TypeError, ValueError):
        return None, None
    get_member = getattr(guild, "get_member", None)
    if not callable(get_member):
        return None, None
    try:
        member = get_member(member_id)
    except Exception:
        return None, None
    if member is None:
        return None, None
    voice = getattr(member, "voice", None)
    channel = getattr(voice, "channel", None) if voice is not None else None
    if channel is None:
        return None, None
    channel_id = getattr(channel, "id", None)
    if channel_id is None:
        return None, None
    return str(channel_id), _short_text(
        getattr(channel, "name", None) or "음성 채널"
    )


def collect_bot_profile(bot: Any) -> Dict[str, Any]:
    """사이드바 아바타용 봇 프로필 (이름·아바타 URL)."""
    name = "Bot UI"
    avatar_url: Optional[str] = None
    user = getattr(bot, "user", None)
    if user is not None:
        for attr in ("display_name", "name"):
            value = getattr(user, attr, None)
            if value:
                name = _short_text(value, 40)
                break
        for attr in ("display_avatar", "avatar"):
            obj = getattr(user, attr, None)
            url = getattr(obj, "url", None)
            if url:
                avatar_url = _safe_http_url(str(url))
                if avatar_url:
                    break
    return {"name": name, "avatar_url": avatar_url}


def _find_guild_object(bot: Any, guild_id: Optional[int]):
    if guild_id is None:
        return None
    get_guild = getattr(bot, "get_guild", None)
    if callable(get_guild):
        try:
            guild = get_guild(guild_id)
        except Exception:
            guild = None
        if guild is not None:
            return guild
    for candidate in list(getattr(bot, "guilds", None) or []):
        if getattr(candidate, "id", None) == guild_id:
            return candidate
    return None


def resolve_selected_guild(bot: Any, guild_id: Optional[int]) -> Tuple[Optional[int], Any]:
    """`guild_id` 가 봇 서버 중 하나면 그대로, 아니면 첫 번째 서버를 고른다."""
    guilds = list(getattr(bot, "guilds", None) or [])
    if guild_id is not None:
        guild = _find_guild_object(bot, guild_id)
        if guild is not None:
            return guild_id, guild
    if guilds:
        first = guilds[0]
        first_id = getattr(first, "id", None)
        return first_id, first
    return None, None


def build_player_state(bot: Any, guild_id: Optional[int], guild: Any) -> Dict[str, Any]:
    """선택한 서버의 재생 상태 (공개해도 안전한 음악 정보만)."""
    bot_mod = _bot_module()
    payload: Dict[str, Any] = {
        "guild_id": str(guild_id) if guild_id is not None else None,
        "guild_name": _short_text(getattr(guild, "name", None) or "") if guild is not None else None,
        "connected": False,
        "channel_id": None,
        "channel_name": None,
        "is_playing": False,
        "is_paused": False,
        "loading": False,
        "current": None,
        "queue": [],
        "queue_count": 0,
        "repeat": "off",
        "repeat_label": "꺼짐",
        "volume": 100,
        "position_seconds": None,
        "duration_seconds": None,
        "progress_percent": 0,
    }
    if guild is None or guild_id is None:
        return payload

    vc = getattr(guild, "voice_client", None)
    states = getattr(bot, "states", None) or {}
    try:
        state = states.get(guild_id)
    except Exception:
        state = None

    connected = vc is not None and _call_bool(vc, "is_connected")
    channel = getattr(vc, "channel", None) if vc is not None else None
    channel_id = getattr(channel, "id", None)
    payload["connected"] = connected
    payload["channel_id"] = str(channel_id) if channel_id is not None else None
    payload["channel_name"] = (
        _short_text(getattr(channel, "name", None) or "음성 채널") if channel is not None else None
    )
    payload["is_playing"] = connected and _call_bool(vc, "is_playing")
    payload["is_paused"] = connected and _call_bool(vc, "is_paused")

    if state is not None:
        repeat = getattr(state, "repeat", None)
        if repeat is not None:
            payload["repeat"] = str(getattr(repeat, "value", repeat) or "off")
            label = getattr(repeat, "label", None)
            payload["repeat_label"] = _short_text(label) if label else payload["repeat"]
        try:
            payload["volume"] = int(
                bot_mod.volume_percent(float(getattr(state, "volume", 1.0)))
            )
        except Exception:
            payload["volume"] = 100

        current = getattr(state, "current", None)
        if current is not None:
            track = serialize_track(current)
            payload["current"] = track
            duration = track.get("duration_seconds")
            payload["duration_seconds"] = duration
            started_at = getattr(state, "current_started_at", None)
            position: Optional[float] = None
            # Bot UI 17.4: 재생 위치는 실제로 내보낸 PCM 프레임으로 센다 (PlaybackClock).
            # 벽시계(time.monotonic - started_at)는 Termux 에서 프레임이 미세하게 밀릴 때마다
            # 앞서가 곡 후반으로 갈수록 가사 하이라이트가 빨라졌다. 시계가 없을 때만 벽시계로 폴백한다.
            clock = getattr(state, "playback_clock", None)
            clock_elapsed_fn = getattr(clock, "elapsed", None)
            if callable(clock_elapsed_fn):
                try:
                    position = max(0.0, float(clock_elapsed_fn()))
                except (TypeError, ValueError):
                    position = None
            if position is None and started_at is not None:
                try:
                    position = max(0.0, time.monotonic() - float(started_at))
                except (TypeError, ValueError):
                    position = None
            if position is not None and duration is not None and duration > 0:
                position = min(position, duration)
            payload["position_seconds"] = round(position, 2) if position is not None else None
            if position is not None and duration and duration > 0:
                payload["progress_percent"] = int(
                    max(0, min(100, round(position / duration * 100)))
                )

        try:
            queue = list(getattr(state, "queue", None) or [])
        except TypeError:
            queue = []
        payload["queue_count"] = len(queue)
        payload["queue"] = [serialize_track(track) for track in queue[:QUEUE_JSON_LIMIT]]

    # 곡은 잡혀 있는데 아직 재생이 시작되지 않았(불러오는 중/버퍼링) 상태
    payload["loading"] = bool(
        (payload["current"] is not None or payload["queue_count"] > 0)
        and connected
        and not payload["is_playing"]
        and not payload["is_paused"]
    )

    return payload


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


def _discord_user_display_name(user: Any) -> str:
    """Discord User/Member 에서 화면에 보여 줄 닉네임을 꺼낸다 (없으면 빈 문자열)."""
    if user is None:
        return ""
    for attr in ("display_name", "global_name", "name"):
        try:
            value = getattr(user, attr, None)
            if attr == "name" and value is None and isinstance(user, dict):
                value = user.get("name")
        except Exception:
            value = None
        if isinstance(value, str):
            text = value.strip()
            if text:
                return text
    for key in ("display_name", "global_name", "name"):
        if isinstance(user, dict):
            value = str(user.get(key) or "").strip()
            if value:
                return value
    return ""


def resolve_allowed_user_name(bot: Any, user_id: str) -> str:
    """Bot UI 14.0 · 14.5: 허용 사용자 ID → 표시 이름.

    이름 캐시 → `bot.get_user` → 서버 `guild.get_member` → ID 순서로 찾는다.
    Discord 인메모리 캐시가 비어 있는 재시작 직후엔 ID 를 돌려주고,
    대신 `schedule_allowed_user_name_refresh()` 가 백그라운드로 이름을 채워 캐시한다.
    """
    try:
        uid = int(str(user_id).strip())
    except (TypeError, ValueError):
        return str(user_id)
    cached = cached_allowed_user_name(uid)
    if cached:
        return cached
    getter = getattr(bot, "get_user", None)
    if callable(getter):
        try:
            name = _discord_user_display_name(getter(uid))
        except Exception:
            name = ""
        if name:
            remember_allowed_user_name(uid, name)
            return name
    try:
        guilds = list(getattr(bot, "guilds", []) or [])
    except Exception:
        guilds = []
    for guild in guilds:
        member_getter = getattr(guild, "get_member", None)
        if not callable(member_getter):
            continue
        try:
            name = _discord_user_display_name(member_getter(uid))
        except Exception:
            name = ""
        if name:
            remember_allowed_user_name(uid, name)
            return name
    return str(uid)


_allowed_user_name_cache_lock = threading.Lock()
_allowed_user_name_cache: Dict[str, Tuple[str, float]] = {}
_allowed_user_name_last_attempt: Dict[str, float] = {}
_allowed_user_name_inflight: Set[str] = set()
_allowed_user_name_tasks: Set["asyncio.Task[Any]"] = set()


def reset_allowed_user_name_cache() -> None:
    """Bot UI 14.5: 허용 사용자 이름 캐시를 비운다 (서버 생성·테스트용)."""
    with _allowed_user_name_cache_lock:
        _allowed_user_name_cache.clear()
        _allowed_user_name_last_attempt.clear()
        _allowed_user_name_inflight.clear()


def remember_allowed_user_name(user_id: Any, name: Any) -> str:
    """이름을 메모리 캐시에 저장한다 (빈 값은 무시)."""
    uid_text = str(user_id if user_id is not None else "").strip()
    text = str(name if name is not None else "").strip()
    if not uid_text or not text:
        return ""
    with _allowed_user_name_cache_lock:
        _allowed_user_name_cache[uid_text] = (text, time.time())
    return text


def cached_allowed_user_name(user_id: Any, now: Optional[float] = None) -> str:
    """이름 캐시 조회 (6시간 TTL · 만료되면 지우고 빈 문자열)."""
    uid_text = str(user_id if user_id is not None else "").strip()
    if not uid_text:
        return ""
    current = time.time() if now is None else float(now)
    with _allowed_user_name_cache_lock:
        item = _allowed_user_name_cache.get(uid_text)
        if not item:
            return ""
        name, stamp = item
        if current - stamp >= ALLOWED_USER_NAME_CACHE_TTL_SECONDS:
            _allowed_user_name_cache.pop(uid_text, None)
            return ""
        return name


async def _fetch_allowed_user_name(bot: Any, uid_text: str) -> None:
    """백그라운드에서 `await bot.fetch_user(uid)` 로 이름을 찾아 캐시한다 (/api/status 는 기다리지 않는다)."""
    try:
        try:
            uid = int(uid_text)
        except (TypeError, ValueError):
            return
        fetched = ""
        fetcher = getattr(bot, "fetch_user", None)
        if callable(fetcher):
            try:
                result = fetcher(uid)
                if inspect.isawaitable(result):
                    result = await asyncio.wait_for(
                        result, timeout=ALLOWED_USER_NAME_FETCH_TIMEOUT_SECONDS
                    )
                fetched = _discord_user_display_name(result)
            except asyncio.CancelledError:
                raise
            except Exception:
                fetched = ""
        if not fetched:
            guilds = list(getattr(bot, "guilds", []) or [])
            for guild in guilds:
                member_fetcher = getattr(guild, "fetch_member", None)
                if not callable(member_fetcher):
                    continue
                try:
                    result = member_fetcher(uid)
                    if inspect.isawaitable(result):
                        result = await asyncio.wait_for(
                            result, timeout=ALLOWED_USER_NAME_FETCH_TIMEOUT_SECONDS
                        )
                    fetched = _discord_user_display_name(result)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    fetched = ""
                if fetched:
                    break
        if fetched:
            remember_allowed_user_name(uid_text, fetched)
            logger.debug("허용 사용자 이름 백그라운드 조회 완료: %s → %s", uid_text, fetched)
    finally:
        with _allowed_user_name_cache_lock:
            _allowed_user_name_inflight.discard(uid_text)
            _allowed_user_name_last_attempt[uid_text] = time.time()


def schedule_allowed_user_name_refresh(bot: Any, allowed_users: Any) -> List[str]:
    """Bot UI 14.5: 이름이 ID 로만 내려온 허용 사용자를 백그라운드로 조회한다.

    `/api/status` 요청 경로는 절대 기다리지 않는다 — `fetch_user` 코루틴을 백그라운드 태스크로
    띄우기만 하고, 결과는 이름 캐시에 담겨 다음 폴링부터 `F2X (967552228317601792)` 처럼 보인다.
    이미 풀린 이름도 캐시에 기억해 재시작 전까지는 다시 조회하지 않는다.
    """
    if not isinstance(allowed_users, list):
        return []
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return []
    guilds = list(getattr(bot, "guilds", []) or [])
    has_member_fetcher = any(
        callable(getattr(guild, "fetch_member", None)) for guild in guilds
    )
    has_user_fetcher = callable(getattr(bot, "fetch_user", None))
    scheduled: List[str] = []
    now = time.time()
    for entry in allowed_users:
        if not isinstance(entry, dict):
            continue
        uid_text = str(entry.get("id") or "").strip()
        if not uid_text:
            continue
        name = str(entry.get("name") or "").strip()
        if name and name != uid_text:
            remember_allowed_user_name(uid_text, name)
            continue
        if not has_user_fetcher and not has_member_fetcher:
            continue
        with _allowed_user_name_cache_lock:
            if uid_text in _allowed_user_name_inflight:
                continue
            last_attempt = float(_allowed_user_name_last_attempt.get(uid_text) or 0.0)
            if last_attempt and (now - last_attempt) < ALLOWED_USER_NAME_RETRY_SECONDS:
                continue
            _allowed_user_name_inflight.add(uid_text)
        try:
            task = loop.create_task(_fetch_allowed_user_name(bot, uid_text))
        except Exception:
            with _allowed_user_name_cache_lock:
                _allowed_user_name_inflight.discard(uid_text)
            continue
        _allowed_user_name_tasks.add(task)
        task.add_done_callback(_allowed_user_name_tasks.discard)
        scheduled.append(uid_text)
    return scheduled


def normalize_allowed_user_id(raw: Any) -> Optional[str]:
    """Bot UI 14.0: 업데이트 허용 사용자 ID 입력을 검증한다 (숫자 1~25자리)."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return str(raw) if raw > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    if not (text.isascii() and text.isdigit()):
        return None
    if len(text) > 25 or int(text) <= 0:
        return None
    return str(int(text))


def collect_allowed_user_entries(bot: Any) -> List[Dict[str, Any]]:
    """Bot UI 14.0: 허용 사용자 목록을 `{id, name, is_owner}` 로 풀어 내려 준다.

    이름을 찾을 수 없으면 예전처럼 ID 문자열을 name 폴백으로 넣는다.
    """
    bot_mod = _bot_module()
    owner_ids: Set[int] = set()
    resolver = getattr(bot, "resolve_owner_id_for_update_list", None)
    if callable(resolver):
        try:
            owner_id = resolver()
            if isinstance(owner_id, int) and owner_id > 0:
                owner_ids.add(owner_id)
        except Exception:
            pass
    env_owner = getattr(bot_mod, "BOT_OWNER_ID", 0)
    if isinstance(env_owner, int) and env_owner > 0:
        owner_ids.add(env_owner)
    entries: List[Dict[str, Any]] = []
    for uid_text in collect_allowed_users(bot):
        try:
            uid = int(uid_text)
        except (TypeError, ValueError):
            continue
        entries.append(
            {
                "id": uid_text,
                "name": resolve_allowed_user_name(bot, uid_text),
                "is_owner": uid in owner_ids,
            }
        )
    return entries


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
ADMIN_STATUS_FIELDS = (
    "battery",
    "ram",
    "disk",
    "last_shutdown_text",
    "allowed_users",
)


def compute_uptime_seconds(bot: Any) -> float:
    """`started_at`(time.monotonic) 에서 지금까지 지난 초."""
    started_at = getattr(bot, "started_at", None)
    try:
        return max(0.0, time.monotonic() - float(started_at))
    except (TypeError, ValueError):
        return 0.0


def compute_cumulative_uptime_seconds(bot: Any) -> float:
    """누적 가동시간(초) = 이전 실행들의 누적 + 이번 실행 시간.

    봇이 `current_cumulative_uptime_seconds()` 를 제공하면 그 값을 쓰고,
    없으면 `prior_uptime_seconds` + 이번 세션 업타임으로 계산한다.
    """
    getter = getattr(bot, "current_cumulative_uptime_seconds", None)
    if callable(getter):
        try:
            value = float(getter())
            if math.isfinite(value) and value >= 0:
                return value
        except Exception:
            pass
    prior = getattr(bot, "prior_uptime_seconds", None)
    try:
        prior_seconds = max(0.0, float(prior)) if prior is not None else 0.0
    except (TypeError, ValueError):
        prior_seconds = 0.0
    if not math.isfinite(prior_seconds):
        prior_seconds = 0.0
    return prior_seconds + compute_uptime_seconds(bot)


def compute_first_started_at_epoch(bot: Any, fallback_start_epoch: float) -> float:
    """누적 가동일수 기준 시각(에포크 초). 없으면 이번 세션 시작 시각으로 폴백."""
    candidate = getattr(bot, "first_started_at", None)
    try:
        epoch = float(candidate)
    except (TypeError, ValueError):
        return float(fallback_start_epoch)
    if not math.isfinite(epoch) or epoch <= 0:
        return float(fallback_start_epoch)
    return epoch


def compute_uptime_days(
    bot_mod: Any, first_started_at: float, now_epoch: Optional[float] = None
) -> int:
    """KST(Asia/Seoul) 기준 `first_started_at` 날부터 오늘까지 며칠째인지 (1일차부터).

    예: 2026-12-21 에 처음 켰다면 2026-12-26 은 6일차, 2026-12-27 은 7일차.
    """
    tz = getattr(bot_mod, "KST", None) or datetime.timezone(
        datetime.timedelta(hours=9)
    )
    now = time.time() if now_epoch is None else float(now_epoch)
    try:
        first_date = datetime.datetime.fromtimestamp(
            float(first_started_at), tz=tz
        ).date()
        now_date = datetime.datetime.fromtimestamp(now, tz=tz).date()
    except (OverflowError, OSError, TypeError, ValueError):
        return 1
    return max(1, (now_date - first_date).days + 1)


def format_started_at_text(bot_mod: Any, start_epoch: float) -> str:
    """봇 시작 시각을 KST `YYYY-MM-DD HH:MM` 로 표시한다."""
    tz = getattr(bot_mod, "KST", None)
    try:
        if tz is not None:
            moment = datetime.datetime.fromtimestamp(float(start_epoch), tz=tz)
        else:
            moment = datetime.datetime.fromtimestamp(float(start_epoch))
    except (OverflowError, OSError, TypeError, ValueError):
        return ""
    return moment.strftime("%Y-%m-%d %H:%M")


def filter_guilds_for_user(
    guilds: List[Dict[str, Any]], visible_guild_ids: Optional[Set[str]]
) -> List[Dict[str, Any]]:
    """Discord 로그인 사용자의 서버 ∩ 봇 서버 (필터가 없으면 그대로)."""
    if visible_guild_ids is None:
        return list(guilds)
    allowed = {str(item) for item in visible_guild_ids}
    return [guild for guild in guilds if str(guild.get("id")) in allowed]


def compute_uptime_72h_fields(bot: Any, now: float) -> tuple:
    """상태 탭의 72시간 막대·가동률을 만든다 (Bot UI 12.2).

    봇이 `uptime_history_snapshot(now)` 를 제공하면 그 값을 쓰고,
    없으면 `bot.uptime_history_path` 파일을 직접 읽는다. 둘 다 없으면
    기록 이전(unknown) 72칸과 가동률 None 을 돌려준다.
    """
    bot_mod = _bot_module()
    bars: Optional[List[Dict[str, str]]] = None
    percent: Optional[float] = None
    snapshot_getter = getattr(bot, "uptime_history_snapshot", None)
    if callable(snapshot_getter):
        try:
            snapshot = snapshot_getter(now)
            if isinstance(snapshot, dict) and isinstance(snapshot.get("bars"), list):
                bars = snapshot.get("bars")
                percent = snapshot.get("percent")
        except Exception:
            bars = None
    if bars is None:
        path = getattr(bot, "uptime_history_path", None)
        history: Dict[str, object] = {}
        if isinstance(path, str) and path.strip():
            try:
                history = bot_mod.read_uptime_history(path)
            except Exception:
                history = {}
        bars = bot_mod.build_uptime_history_72h(history, now)
        percent = bot_mod.compute_uptime_72h_percent(bars)
    if not isinstance(percent, (int, float)) or isinstance(percent, bool):
        percent = bot_mod.compute_uptime_72h_percent(bars)
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        percent = None
    elif not math.isfinite(float(percent)):
        percent = None
    else:
        percent = round(float(percent), 1)
    return percent, bars


def resolve_crossfade_seconds(bot: Any, bot_mod: Any = None) -> int:
    """봇의 크로스페이드 설정을 0~10 정수로 돌려준다 (필드가 없으면 기본 3초)."""
    if bot_mod is None:
        bot_mod = _bot_module()
    default = int(getattr(bot_mod, "CROSSFADE_DEFAULT_SECONDS", 3) or 3)
    clamp = getattr(bot_mod, "clamp_crossfade_seconds", None)
    raw = getattr(bot, "crossfade_seconds", default)
    if callable(clamp):
        try:
            return int(clamp(raw, default))
        except Exception:
            pass
    try:
        return max(0, min(10, int(raw)))
    except Exception:
        return default


def build_public_status_payload(
    bot: Any,
    guild_id: Optional[int] = None,
    *,
    visible_guild_ids: Optional[Set[str]] = None,
    discord_user_id: Optional[str] = None,
    hardware: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """대시보드 `GET /api/status` 의 공개 부분 — 로그인 없이 누구나 보는 값.

    뮤직 대시보드(서버·음성 채널 선택, 재생곡·대기열, 반복·볼륨)와 공개 `상태` 탭
    (가동일수·가동시간·핑·음성 연결 요약)에 필요한 것만 담는다.
    배터리·RAM·저장공간·이전 꺼짐·허용 사용자는 넣지 않는다.
    """
    bot_mod = _bot_module()
    bot_profile = collect_bot_profile(bot)
    guilds = collect_guilds(bot)
    selected_guild_id, selected_guild = resolve_selected_guild(bot, guild_id)
    if visible_guild_ids is not None:
        # Discord 로그인 사용자에게는 그 사람이 속한 서버 ∩ 봇이 들어간 서버만 보여 준다
        allowed_ids = {str(item) for item in visible_guild_ids}
        guilds = filter_guilds_for_user(guilds, allowed_ids)
        if (
            selected_guild is not None
            and str(getattr(selected_guild, "id", "")) not in allowed_ids
        ):
            selected_guild = None
            selected_guild_id = None
            if guilds:
                selected_guild_id = coerce_guild_id(guilds[0].get("id"))
                selected_guild = _find_guild_object(bot, selected_guild_id)
    if selected_guild is not None:
        selected_guild_id = getattr(selected_guild, "id", selected_guild_id)
    player = build_player_state(bot, selected_guild_id, selected_guild)
    players = collect_players(bot)
    if visible_guild_ids is not None:
        allowed_player_ids = {str(gid) for gid in visible_guild_ids}
        players = [
            item
            for item in players
            if str(item.get("guild_id")) in allowed_player_ids
        ]

    uptime_seconds = compute_uptime_seconds(bot)
    cumulative_uptime_seconds = compute_cumulative_uptime_seconds(bot)
    now = time.time()
    start_epoch = now - uptime_seconds
    first_started_epoch = compute_first_started_at_epoch(bot, start_epoch)
    latency = getattr(bot, "latency", None)
    ping_ms = _coerce_latency_ms(latency)
    uptime_72h_percent, uptime_history_72h = compute_uptime_72h_fields(bot, now)

    user_voice_channel_id, user_voice_channel_name = resolve_user_voice_channel(
        selected_guild, discord_user_id
    )
    # Bot UI 13.4: 서버 배터리 15% 이하 · 충전 아님 경고 — 공개 응답에는 안전한 불리언만 넣는다
    # Bot UI 14.1: 요청 핸들러는 캐시된 hardware 스냅샷을 넘긴다 — 요청 경로에서 배터리 서브프로세스를 절대 기다리지 않는다
    if hardware is not None:
        low_battery = evaluate_low_battery_warning(bot_mod, hardware.get("battery"))
    else:
        low_battery = detect_low_battery_warning(bot, bot_mod)

    return {
        "version": bot_mod.format_bot_ui_version(),
        "bot_name": bot_profile["name"],
        "bot": bot_profile,
        "guilds": guilds,
        "selected_guild_id": (
            str(selected_guild_id) if selected_guild_id is not None else None
        ),
        "voice_channels": collect_voice_channels(selected_guild),
        "user_voice_channel_id": user_voice_channel_id,
        "user_voice_channel_name": user_voice_channel_name,
        "player": player,
        "players": players,
        "ping_ms": ping_ms,
        "ping_text": bot_mod.format_ping(latency),
        "started_at": int(start_epoch),
        "started_at_text": format_started_at_text(bot_mod, start_epoch),
        "first_started_at": int(first_started_epoch),
        "first_started_at_text": format_started_at_text(bot_mod, first_started_epoch),
        "uptime_seconds": int(uptime_seconds),
        "uptime_days": compute_uptime_days(bot_mod, first_started_epoch, now),
        "uptime_text": bot_mod.format_uptime(uptime_seconds),
        "cumulative_uptime_seconds": int(cumulative_uptime_seconds),
        "cumulative_uptime_text": bot_mod.format_uptime(cumulative_uptime_seconds),
        "uptime_72h_percent": uptime_72h_percent,
        "uptime_history_72h": uptime_history_72h,
        "guild_count": len(guilds),
        "connected_voice_count": len(players),
        "playing_count": sum(
            1 for p in players if p.get("is_playing") or p.get("is_paused")
        ),
        "server_time": int(now),
        "server_time_text": bot_mod.format_kst_timestamp(now),
        "auto_refresh_seconds": AUTO_REFRESH_SECONDS,
        "low_battery_warning": bool(low_battery.get("low_battery_warning")),
        # Bot UI 14.4: 삼성 뮤직풍 크로스페이드 초 (0 = 끔 · 1~10 · 공개 설정)
        "crossfade_seconds": resolve_crossfade_seconds(bot, bot_mod),
    }


def evaluate_low_battery_warning(bot_mod: Any, battery: Any) -> Dict[str, Any]:
    """배터리 정보에서 `<= 15%` · 충전 아님 경고 여부를 계산한다.

    공개 응답에는 불리언(`low_battery_warning`)만 내보내고, 잔량 %(`low_battery_pct`)는
    관리자 인증 응답에만 붙인다. 판독 실패·값 없음은 조용히 경고 없음.
    """
    out: Dict[str, Any] = {"low_battery_warning": False, "low_battery_pct": None}
    if not isinstance(battery, dict) or not battery:
        return out
    try:
        capacity = bot_mod.battery_capacity_percent(battery)
        charging = bool(bot_mod.is_battery_charging(battery))
    except Exception:
        return out
    if capacity is None:
        return out
    try:
        pct = int(round(float(capacity)))
    except (TypeError, ValueError):
        return out
    if pct <= BATTERY_WARNING_THRESHOLD_PERCENT and not charging:
        out["low_battery_warning"] = True
        out["low_battery_pct"] = pct
    return out


def detect_low_battery_warning(bot: Any, bot_mod: Any = None) -> Dict[str, Any]:
    """공개 상태용 — 배터리를 읽어 `<= 15%` · 충전 아님 경고 불리언을 만든다 (실패는 경고 없음).

    Bot UI 14.1: 이 함수는 요청 핸들러에서 직접 부르지 않는다 — `read_battery_status()` 가
    안드로이드 S22+ Termux 에서 `termux-battery-status` 서브프로세스로 1.5~2초씩 걸린다.
    핸들러는 `get_cached_hardware_snapshot()` 의 캐시 스냅샷을 쓴다.
    """
    if bot_mod is None:
        bot_mod = _bot_module()
    reader = getattr(bot_mod, "read_battery_status", None)
    if not callable(reader):
        return {"low_battery_warning": False, "low_battery_pct": None}
    try:
        battery = reader()
    except Exception:
        battery = None
    return evaluate_low_battery_warning(bot_mod, battery)


# ---------------------------------------------------------------------------
# Bot UI 14.1: 하드웨어 판독 캐시 — /api/status 요청 경로에서 절대 기다리지 않는다
# ---------------------------------------------------------------------------
# 안드로이드 Termux 에서 read_battery_status() 는 termux-battery-status 서브프로세스를 띄우는데
# S22+ 에서 한 번에 1.5~2초씩 걸린다. 1.5초마다 폴링하는 /api/status 가 이걸 매번 인라인으로
# 부르면 요청이 쌓여 대시보드가 멈춘다(라이브 TTFB 2.03s). 그래서 배터리·RAM·저장공간 판독은
# 30초 TTL 로 메모리에 캐시하고, 오래됐으면 백그라운드 스레드가 비동기로 갱신한다
# (stale-while-revalidate). 요청 핸들러는 마지막 캐시 값을 즉시 돌려주므로 TTFB 는 수 ms 다.
HARDWARE_CACHE_TTL_SECONDS = 30.0
HARDWARE_REFRESH_INTERVAL_SECONDS = 15.0
_HARDWARE_READER_NAMES = {
    "battery": "read_battery_status",
    "ram": "read_meminfo",
    "disk": "read_disk_usage",
}
_HARDWARE_KEYS = ("battery", "ram", "disk")
# Bot UI 14.1: 공개(비인증) 응답은 배터리 경고 불리언용으로 배터리만 — RAM·저장공간은 읽지 않는다
_HARDWARE_PUBLIC_KEYS = ("battery",)
_hardware_cache_lock = threading.Lock()
_hardware_cache: Dict[str, Dict[str, Any]] = {
    key: {"value": None, "at": 0.0, "ok": False} for key in _HARDWARE_KEYS
}
_hardware_refreshing: Set[str] = set()


def reset_hardware_cache() -> None:
    """하드웨어 캐시를 비운다 (서버 생성·테스트용)."""
    with _hardware_cache_lock:
        for key in _HARDWARE_KEYS:
            _hardware_cache[key] = {"value": None, "at": 0.0, "ok": False}
        _hardware_refreshing.clear()


def _hardware_reader(bot_mod: Any, key: str):
    name = _HARDWARE_READER_NAMES.get(key)
    reader = getattr(bot_mod, name, None) if name else None
    return reader if callable(reader) else None


def _spawn_hardware_refresh(key: str, bot_mod: Any) -> None:
    """백그라운드 데몬 스레드로 판독기 하나를 비동기 갱신한다 (요청 스레드는 기다리지 않는다)."""
    reader = _hardware_reader(bot_mod, key)
    if reader is None:
        with _hardware_cache_lock:
            _hardware_refreshing.discard(key)
        return

    def _run() -> None:
        value = None
        try:
            value = reader()
        except Exception:
            logger.debug("하드웨어 캐시 갱신 실패(%s) — 무시", key, exc_info=True)
            value = None
        with _hardware_cache_lock:
            _hardware_cache[key] = {"value": value, "at": time.time(), "ok": True}
            _hardware_refreshing.discard(key)

    try:
        threading.Thread(target=_run, name=f"hardware-cache-{key}", daemon=True).start()
    except Exception:
        with _hardware_cache_lock:
            _hardware_refreshing.discard(key)


def get_cached_hardware_snapshot(
    bot_mod: Any = None,
    *,
    keys: Sequence[str] = _HARDWARE_KEYS,
    now: Optional[float] = None,
    trigger: bool = True,
) -> Dict[str, Any]:
    """캐시된 하드웨어 판독값을 즉시 돌려주고, 오래된 항목은 백그라운드에서 비동기로 갱신한다.

    이 함수는 절대 `termux-battery-status` 같은 서브프로세스나 파일 판독을 기다리지 않는다.
    캐시가 비어 있으면 해당 값은 None 이고, 백그라운드 스레드가 채우면 다음 호출부터 보인다.
    """
    if bot_mod is None:
        bot_mod = _bot_module()
    stamp = time.time() if now is None else float(now)
    snapshot: Dict[str, Any] = {}
    to_refresh: List[str] = []
    with _hardware_cache_lock:
        for key in keys:
            entry = _hardware_cache.get(key) or {"value": None, "at": 0.0, "ok": False}
            snapshot[key] = entry.get("value")
            fresh = bool(entry.get("ok")) and (stamp - float(entry.get("at") or 0.0)) < HARDWARE_CACHE_TTL_SECONDS
            if not fresh and key not in _hardware_refreshing:
                to_refresh.append(key)
                if trigger:
                    _hardware_refreshing.add(key)
    if trigger:
        for key in to_refresh:
            _spawn_hardware_refresh(key, bot_mod)
    return snapshot


def refresh_hardware_cache_now(
    bot_mod: Any = None, *, keys: Sequence[str] = _HARDWARE_KEYS
) -> Dict[str, Any]:
    """동기로 하드웨어 판독을 한 번 채운다 (서버 시작·테스트용 — 요청 핸들러에서는 부르지 않는다)."""
    if bot_mod is None:
        bot_mod = _bot_module()
    for key in keys:
        reader = _hardware_reader(bot_mod, key)
        value = None
        if reader is not None:
            try:
                value = reader()
            except Exception:
                value = None
        with _hardware_cache_lock:
            _hardware_cache[key] = {"value": value, "at": time.time(), "ok": True}
            _hardware_refreshing.discard(key)
    with _hardware_cache_lock:
        return {key: _hardware_cache[key]["value"] for key in keys}


def build_status_payload(
    bot: Any,
    *,
    authenticated: bool = True,
    guild_id: Optional[int] = None,
    visible_guild_ids: Optional[Set[str]] = None,
    discord_user_id: Optional[str] = None,
    hardware: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """대시보드 `GET /api/status` 응답 (비밀값은 절대 넣지 않는다).

    `authenticated=False` 면 공개 필드(뮤직 대시보드 + 가동일수·가동시간·핑)만 담고,
    배터리·RAM·저장공간·이전 꺼짐·허용 사용자 같은 관리 페이지 전용 필드는 넣지 않는다.

    Bot UI 14.1: `hardware` 스냅샷(배터리·RAM·저장공간)이 주어지면 판독기를 전혀 부르지 않고
    그 값으로 응답을 만든다. HTTP 핸들러는 항상 `get_cached_hardware_snapshot()` 값을 넘기므로
    요청 경로에서 `termux-battery-status` 같은 서브프로세스를 절대 기다리지 않는다.
    (hardware=None 인 직접 호출은 예전처럼 즉시 판독한다 — 단위 테스트·내부 도구용.)
    """
    bot_mod = _bot_module()
    payload = build_public_status_payload(
        bot,
        guild_id=guild_id,
        visible_guild_ids=visible_guild_ids,
        discord_user_id=discord_user_id,
        hardware=hardware,
    )
    payload["authenticated"] = bool(authenticated)
    if not authenticated:
        return payload

    if hardware is not None:
        memory = hardware.get("ram")
        disk = hardware.get("disk")
        battery = hardware.get("battery")
    else:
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
    payload["allowed_users"] = collect_allowed_user_entries(bot)
    # Bot UI 13.4: 잔량 % 는 관리자 인증 응답에만 (같은 판독값으로 공개 불리언도 맞춘다)
    low_battery = evaluate_low_battery_warning(bot_mod, battery)
    payload["low_battery_warning"] = bool(low_battery.get("low_battery_warning"))
    payload["low_battery_pct"] = (
        low_battery.get("low_battery_pct")
        if low_battery.get("low_battery_warning")
        else None
    )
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


class WebRequester:
    """웹 대시보드에서 담은 곡의 신청자 표시용 객체.

    Discord 로그인한 사용자가 담으면 그 사람의 표시 이름(display_name)을 신청자로 남기고,
    로그인하지 않았으면 기존처럼 `웹 대시보드` 로 표시한다.
    """

    id = 0
    name = WEB_REQUESTER_NAME
    display_name = WEB_REQUESTER_NAME
    bot = False

    def __init__(self, display_name: Optional[str] = None) -> None:
        name = _short_text(display_name or "", 40).strip() or WEB_REQUESTER_NAME
        self.name = name
        self.display_name = name

    def __str__(self) -> str:
        return self.display_name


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


def coerce_channel_id(value: Any) -> Optional[int]:
    """음성 채널 ID 를 양의 정수로 바꾼다."""
    return coerce_guild_id(value)


def coerce_index(value: Any) -> Optional[int]:
    """0 이상의 정수 인덱스로 바꾼다 (bool 거부)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


def coerce_volume(value: Any) -> Optional[int]:
    """볼륨(%)을 0~100 정수로 바꾼다. 범위 밖·숫자가 아니면 None."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    rounded = int(round(number))
    if rounded < 0 or rounded > 100:
        return None
    return rounded


def clamp_volume(value: Any) -> Optional[int]:
    """Bot UI 12.4: WebSocket 볼륨 값을 0~100 정수로 보정한다 (숫자가 아니면 None)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(max(0, min(100, round(number))))


def is_playlist_media_url(url: str) -> bool:
    """Bot UI 12.4: 재생목록 URL 인지 (빠른 대기열 추가에서 제외하기 위한 검사)."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.path.rstrip("/").lower().endswith("/playlist"):
        return True
    if "list=" in (parsed.query or "") and (
        host.endswith("youtube.com") or host == "youtu.be"
    ):
        return True
    return False


def quick_add_metadata(
    url: Any,
    *,
    title: Any = None,
    uploader: Any = None,
    duration: Any = None,
    thumbnail: Any = None,
) -> Optional[Dict[str, Any]]:
    """Bot UI 12.4: 검색 결과에서 이미 아는 메타데이터로 지연 대기열 추가용 정보를 만든다.

    제목과 허용된 단일 영상 URL 이 없으면 None (기존 추출 경로로 폴백).
    """
    if not isinstance(title, str) or not title.strip():
        return None
    url_text = str(url or "").strip()
    if not is_allowed_media_url(url_text) or is_playlist_media_url(url_text):
        return None
    duration_seconds: Optional[float] = None
    if duration is not None and not isinstance(duration, bool):
        try:
            candidate = float(duration)
            if math.isfinite(candidate) and candidate >= 0:
                duration_seconds = candidate
        except (TypeError, ValueError):
            duration_seconds = None
    uploader_text = None
    if isinstance(uploader, str) and uploader.strip():
        uploader_text = _short_text(uploader.strip(), 80)
    thumb = _safe_http_url(thumbnail) if isinstance(thumbnail, str) else None
    return {
        "url": url_text,
        "title": _short_text(title.strip(), 200),
        "uploader": uploader_text,
        "duration": duration_seconds,
        "thumbnail": thumb,
    }


def schedule_status_broadcast(bot: Any, guild_id: Any = None) -> None:
    """봇 코드(재생 시작·종료 등)에서 대시보드 WebSocket 상태 푸시를 안전하게 예약한다.

    대시보드가 없거나 꺼져 있거나 연결된 WebSocket 클라이언트가 없으면 아무 일도 하지 않는다.
    """
    try:
        dashboard = getattr(bot, "web_dashboard", None)
        if dashboard is None or not getattr(dashboard, "is_running", False):
            return
        if not getattr(dashboard, "_ws_clients", None):
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            # 강한 참조를 유지해 태스크가 중간에 GC 되지 않게 한다
            scheduler = getattr(dashboard, "schedule_status_broadcast", None)
            if callable(scheduler):
                scheduler(guild_id)
            else:
                running.create_task(dashboard.broadcast_status(guild_id))
            return
        loop = getattr(bot, "loop", None)
        if loop is not None and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(dashboard.broadcast_status(guild_id), loop)
    except Exception:
        logger.debug("WebSocket 상태 푸시 예약 실패(무시)", exc_info=True)


def is_allowed_media_url(url: str) -> bool:
    """담기를 허용할 유튜브 영상 주소인지 확인한다."""
    if not isinstance(url, str):
        return False
    text = url.strip()
    if text.startswith("www."):
        text = "https://" + text
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_MEDIA_HOSTS)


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


def _ensure_state(bot: Any, guild_id: int, state: Any):
    """GuildState 가 없으면 만들거나 봇의 get_state 로 가져온다."""
    if state is not None:
        return state
    getter = getattr(bot, "get_state", None)
    if callable(getter):
        try:
            state = getter(guild_id)
            if state is not None:
                return state
        except Exception:
            pass
    states = getattr(bot, "states", None)
    if states is not None:
        try:
            state = _bot_module().GuildState(guild_id)
            states[guild_id] = state
            return state
        except Exception:
            pass
    raise ActionError("재생 상태를 찾지 못했어요.", 500)


def _cleanup_track(bot: Any, track: Any) -> None:
    cleanup_many = getattr(bot, "_cleanup_tracks", None)
    if callable(cleanup_many):
        try:
            cleanup_many([track])
            return
        except Exception:
            logger.debug("트랙 정리 중 오류(무시)", exc_info=True)
    cleanup_one = getattr(bot, "_cleanup_track", None)
    if callable(cleanup_one):
        try:
            cleanup_one(track)
        except Exception:
            logger.debug("트랙 정리 중 오류(무시)", exc_info=True)


async def _refresh_player_message(bot: Any, state: Any) -> None:
    refresh = getattr(bot, "refresh_player_message", None)
    if callable(refresh):
        try:
            await refresh(state)
        except Exception:
            logger.debug("플레이어 메시지 갱신 중 오류(무시)", exc_info=True)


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
        cancel = getattr(bot, "cancel_crossfade", None)
        if callable(cancel):
            try:
                cancel(state, restore=True)
            except Exception:
                logger.debug("스킵 전 크로스페이드 정리 중 오류(무시)", exc_info=True)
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
        cancel = getattr(bot, "cancel_crossfade", None)
        if callable(cancel):
            try:
                cancel(state, restore=False)
            except Exception:
                logger.debug("나가기 전 크로스페이드 정리 중 오류(무시)", exc_info=True)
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
            state.playback_clock = None
        except Exception:
            pass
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


async def perform_join(bot: Any, guild_id: int, channel_id: Optional[int]) -> Dict[str, Any]:
    """봇을 지정한 음성 채널로 입장·이동시킨다 (웹 대시보드 `채널 입장`)."""
    guild, vc, _state = _find_player(bot, guild_id)
    if channel_id is None:
        raise ActionError("음성 채널을 먼저 선택해 주세요.", 400)
    channel = None
    for candidate in list(getattr(guild, "voice_channels", None) or []):
        if getattr(candidate, "id", None) == channel_id:
            channel = candidate
            break
    if channel is None:
        raise ActionError("그 음성 채널을 찾지 못했어요.", 404)
    channel_name = _short_text(getattr(channel, "name", None) or "음성 채널", 50)

    if vc is not None and _call_bool(vc, "is_connected"):
        current_channel = getattr(vc, "channel", None)
        if current_channel is not None and getattr(current_channel, "id", None) == channel_id:
            return {
                "ok": True,
                "action": "join",
                "channel_id": str(channel_id),
                "channel_name": channel_name,
                "message": f"🔊 이미 {channel_name} 채널에 있어요.",
            }
        move_to = getattr(vc, "move_to", None)
        if callable(move_to):
            try:
                await move_to(channel)
            except asyncio.TimeoutError:
                raise ActionError("음성 채널 이동 시간이 초과됐어요. 다시 시도해 주세요.", 504)
            except Exception as exc:
                raise ActionError(f"음성 채널로 이동하지 못했어요: {_short_text(exc, 120)}", 502)
            return {
                "ok": True,
                "action": "join",
                "channel_id": str(channel_id),
                "channel_name": channel_name,
                "message": f"🔊 {channel_name} 채널로 이동했어요.",
            }
        raise ActionError("음성 채널로 이동하지 못했어요.", 500)

    me = getattr(guild, "me", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if me is not None and callable(permissions_for):
        try:
            perms = permissions_for(me)
            if not (getattr(perms, "connect", False) and getattr(perms, "speak", False)):
                raise ActionError(
                    "봇이 이 음성 채널에 연결하고 말하기 할 권한이 없어요. 채널 권한을 확인해 주세요.",
                    403,
                )
        except ActionError:
            raise
        except Exception:
            pass

    connect = getattr(channel, "connect", None)
    if not callable(connect):
        raise ActionError("이 음성 채널에 연결할 수 없어요.", 500)
    try:
        await connect(timeout=25.0, reconnect=True, self_deaf=True)
    except asyncio.TimeoutError:
        raise ActionError("음성 채널 연결 시간이 초과됐어요. 다시 시도해 주세요.", 504)
    except Exception as exc:
        if "OpusNotLoaded" in type(exc).__name__:
            raise ActionError(
                "libopus를 불러오지 못했어요. Termux에서 `pkg install ffmpeg` 후 다시 시도해 주세요.",
                500,
            )
        raise ActionError(f"음성 채널에 연결하지 못했어요: {_short_text(exc, 120)}", 502)
    return {
        "ok": True,
        "action": "join",
        "channel_id": str(channel_id),
        "channel_name": channel_name,
        "message": f"🔊 {channel_name} 채널에 입장했어요.",
    }


async def perform_add(
    bot: Any,
    guild_id: int,
    *,
    url: Optional[str] = None,
    query: Optional[str] = None,
    channel_id: Optional[int] = None,
    requester_name: Optional[str] = None,
    discord_user_id: Optional[str] = None,
    title: Optional[str] = None,
    uploader: Optional[str] = None,
    duration: Optional[Any] = None,
    thumbnail: Optional[str] = None,
) -> Dict[str, Any]:
    """검색 결과·URL·검색어를 대기열에 담고, 유휴 상태면 재생을 시작한다.

    Bot UI 12.3:
    - Discord OAuth2 로 로그인한 사용자(discord_user_id)가 그 서버 음성 채널에
      들어가 있지 않으면 대기열에 담지 않고 400 을 돌려준다.
    - 음성 채널 입장과 곡 추출을 동시에(asyncio.gather) 진행해 시작 지연을 줄인다.
    """
    guild, vc, state = _find_player(bot, guild_id)

    target: Optional[str] = None
    if isinstance(url, str) and url.strip():
        url_text = url.strip()
        if not is_allowed_media_url(url_text):
            raise ActionError("유튜브 영상 주소만 담을 수 있어요.", 400)
        target = url_text
    elif isinstance(query, str) and query.strip():
        query_text = query.strip()[:MAX_SEARCH_QUERY_LENGTH]
        looks_like_url = query_text.startswith(("http://", "https://", "www."))
        if looks_like_url and not is_allowed_media_url(query_text):
            raise ActionError("유튜브 영상 주소만 담을 수 있어요.", 400)
        target = query_text
    else:
        raise ActionError("담을 곡을 골라 주세요.", 400)

    # Bot UI 12.3 — 음성 채널에 없으면 재생·대기열 추가 불가 (Discord 로그인 사용자에만 적용)
    if discord_user_id:
        member_guild = _find_guild_object(bot, guild_id)
        user_channel_id, _user_channel_name = resolve_user_voice_channel(
            member_guild, discord_user_id
        )
        if not user_channel_id:
            raise ActionError(VOICE_CHANNEL_REQUIRED_FOR_ADD_MESSAGE, 400)

    connected = vc is not None and _call_bool(vc, "is_connected")
    need_join = False
    if not connected:
        if channel_id is None:
            raise ActionError(
                "음성 채널을 먼저 선택하고 채널 입장을 눌러 주세요.", 400
            )
        need_join = True
    elif channel_id is not None:
        current_channel = getattr(vc, "channel", None)
        if current_channel is None or getattr(current_channel, "id", None) != channel_id:
            need_join = True
    state = _ensure_state(bot, guild_id, state)

    extract = getattr(bot, "extract_tracks", None)
    if not callable(extract):
        raise ActionError("곡 검색 기능을 사용할 수 없어요.", 500)

    was_idle = (
        not getattr(state, "queue", None)
        and getattr(state, "current", None) is None
        and not _call_bool(vc, "is_playing")
        and not _call_bool(vc, "is_paused")
    )

    # Bot UI 12.4 — 이미 재생 중일 때 검색 결과의 메타데이터가 함께 오면 yt-dlp 추출을
    # 기다리지 않고 지연 Track 을 곧바로 대기열에 넣는다 (~0.1초). 스트림은 재생 직전에
    # resolve_track_stream 이 채우고, 미리 풀기(prefetch)는 백그라운드로 걸어 둔다.
    quick_meta = quick_add_metadata(
        target,
        title=title,
        uploader=uploader,
        duration=duration,
        thumbnail=thumbnail,
    )
    active_playback = (
        state.current is not None
        or _call_bool(vc, "is_playing")
        or _call_bool(vc, "is_paused")
    )
    if quick_meta is not None and not need_join and not was_idle and active_playback:
        queue = getattr(state, "queue", None)
        if queue is not None and hasattr(queue, "append"):
            bot_mod = _bot_module()
            lazy_track = bot_mod.Track(
                title=quick_meta["title"],
                stream_url="",
                webpage_url=quick_meta["url"],
                duration=quick_meta["duration"],
                requester=WebRequester(requester_name),
                uploader=quick_meta["uploader"],
                thumbnail=quick_meta["thumbnail"],
            )
            queue.append(lazy_track)
            # Bot UI 16.4: 새 곡이 대기열 #1(index 0)이 되면 20초 리드 타임을 기다리지 않고 바로 스트림을 미리 푼다
            prefetch_head = getattr(bot, "_prefetch_queue_head_now", None)
            if callable(prefetch_head):
                try:
                    prefetch_head(guild_id, state)
                except Exception:
                    logger.debug("대기열 #1 즉시 프리페치 예약 실패(무시)", exc_info=True)
            # 공백 재생 전에 스트림이 준비되도록 미리 풀기를 백그라운드로 시작한다
            ensure_prefetch = getattr(bot, "_ensure_prefetch_task", None)
            if callable(ensure_prefetch):
                try:
                    ensure_prefetch(quick_meta["url"])
                except Exception:
                    logger.debug("빠른 추가 미리 풀기 예약 실패(무시)", exc_info=True)
            elif callable(getattr(bot, "prefetch_track_stream", None)):
                try:
                    asyncio.create_task(bot.prefetch_track_stream(quick_meta["url"]))
                except Exception:
                    logger.debug("빠른 추가 미리 풀기 예약 실패(무시)", exc_info=True)
            # 디스코드 플레이어 메시지의 대기열 표시도 백그라운드로 가볍게 갱신한다
            schedule_update = getattr(bot, "request_player_update", None)
            if callable(schedule_update):
                try:
                    schedule_update(state, create_if_missing=False)
                except Exception:
                    logger.debug("빠른 추가 플레이어 메시지 갱신 예약 실패(무시)", exc_info=True)
            return {
                "ok": True,
                "action": "add",
                "added": [serialize_track(lazy_track)],
                "queue_count": len(queue),
                "message": f"➕ 대기열에 추가했어요: {_safe_title(lazy_track.title, 60)}",
                "fast_path": True,
            }
    started = time.monotonic()

    async def _extract_target():
        try:
            return await asyncio.wait_for(
                extract(target, WebRequester(requester_name)),
                timeout=ADD_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            return ActionError(
                "곡 정보를 가져오는 시간이 너무 오래 걸려요. 잠시 후 다시 시도해 주세요.",
                504,
            )
        except ActionError as exc:
            return exc
        except Exception as exc:
            message = getattr(exc, "message", None) or str(exc) or "알 수 없는 오류"
            return ActionError(f"곡을 담지 못했어요: {_short_text(message, 120)}", 502)

    if need_join:
        # Bot UI 12.3: 음성 채널 입장과 곡 추출을 동시에 시작해 대기 시간을 겹친다
        join_result, extract_result = await asyncio.gather(
            perform_join(bot, guild_id, channel_id),
            _extract_target(),
            return_exceptions=True,
        )
        if isinstance(join_result, BaseException):
            if isinstance(join_result, (ActionError, asyncio.CancelledError)):
                raise join_result
            raise ActionError(
                f"음성 채널에 연결하지 못했어요: {_short_text(join_result, 120)}", 502
            )
        guild, vc, state = _find_player(bot, guild_id)
        state = _ensure_state(bot, guild_id, state)
    else:
        extract_result = await _extract_target()

    if isinstance(extract_result, BaseException):
        if isinstance(extract_result, ActionError):
            raise extract_result
        raise ActionError(
            f"곡을 담지 못했어요: {_short_text(extract_result, 120)}", 502
        )
    tracks = extract_result

    tracks = [track for track in (tracks or []) if track is not None]
    if not tracks:
        raise ActionError("재생할 수 있는 곡을 찾지 못했어요.", 404)

    queue = getattr(state, "queue", None)
    if queue is None or not hasattr(queue, "extend"):
        raise ActionError("대기열에 담을 수 없어요.", 500)
    queue.extend(tracks)
    # Bot UI 16.4: 이미 재생 중이고 새 곡이 대기열 #1 이 되었으면 즉시 스트림을 미리 푼다
    prefetch_head = getattr(bot, "_prefetch_queue_head_now", None)
    if callable(prefetch_head):
        try:
            prefetch_head(guild_id, state)
        except Exception:
            logger.debug("대기열 #1 즉시 프리페치 예약 실패(무시)", exc_info=True)

    advance = getattr(bot, "advance", None)
    if callable(advance):
        try:
            await advance(
                guild, state, search_seconds=time.monotonic() - started
            )
        except Exception:
            logger.exception("웹 대시보드 곡 추가 후 재생 시작 중 오류")

    first_title = _safe_title(getattr(tracks[0], "title", None) or "이름 없는 곡", 60)
    if was_idle:
        message = f"▶️ 재생을 시작해요: {first_title}"
    elif len(tracks) == 1:
        message = f"➕ 대기열에 추가했어요: {first_title}"
    else:
        message = f"➕ 대기열에 {len(tracks)}곡을 추가했어요."
    return {
        "ok": True,
        "action": "add",
        "added": [serialize_track(track) for track in tracks],
        "queue_count": len(queue),
        "message": message,
    }


async def perform_loop(bot: Any, guild_id: int, mode: Any = None) -> Dict[str, Any]:
    """반복 모드를 다음 단계로(또는 지정한 모드로) 바꾼다."""
    _guild, _vc, state = _find_player(bot, guild_id)
    state = _ensure_state(bot, guild_id, state)
    bot_mod = _bot_module()
    if mode is None or (isinstance(mode, str) and mode.strip().lower() in ("", "toggle", "next")):
        state.repeat = state.repeat.next_mode()
    else:
        parsed = bot_mod.RepeatMode.parse(str(mode))
        if parsed is None:
            raise ActionError("반복 모드는 꺼짐·한 곡·전체 중에서 골라 주세요.", 400)
        state.repeat = parsed
    await _refresh_player_message(bot, state)
    return {
        "ok": True,
        "action": "loop",
        "repeat": state.repeat.value,
        "repeat_label": state.repeat.label,
        "message": f"🔁 반복 모드: {state.repeat.label}",
    }


async def perform_volume(
    bot: Any, guild_id: int, level: Any, *, quiet: bool = False
) -> Dict[str, Any]:
    """서버별 볼륨(%)을 0~100 으로 설정한다.

    `quiet=True` 는 대시보드 볼륨 슬라이더를 드래그하는 동안의 중간 틱용이다.
    state.volume·source.volume 은 즉시 메모리에서 바꾸고, 느릴 수 있는 디스코드
    플레이어 메시지 수정은 기다리지 않고 디바운스 예약만 해 둔다.
    """
    bot_mod = _bot_module()
    clamped = coerce_volume(level)
    if clamped is None:
        raise ActionError(bot_mod.VOLUME_RANGE_ERROR, 400)
    _guild, vc, state = _find_player(bot, guild_id)
    state = _ensure_state(bot, guild_id, state)
    apply = getattr(bot, "apply_volume", None)
    applied = clamped
    if callable(apply):
        try:
            applied = int(apply(state, vc, clamped))
        except Exception:
            applied = clamped
            state.volume = applied / 100.0
            source = getattr(vc, "source", None)
            if source is not None and hasattr(source, "volume"):
                try:
                    source.volume = state.volume
                except Exception:
                    pass
    else:
        applied = clamped
        state.volume = applied / 100.0
        source = getattr(vc, "source", None)
        if source is not None and hasattr(source, "volume"):
            try:
                source.volume = state.volume
            except Exception:
                pass
    if quiet:
        # 드래그 중간 틱: Discord 메시지 수정(HTTP)을 기다리지 않고 디바운스만 예약한다
        schedule = getattr(bot, "request_player_update", None)
        if callable(schedule) and getattr(state, "player_message", None) is not None:
            try:
                schedule(state, create_if_missing=False)
            except Exception:
                logger.debug("플레이어 메시지 갱신 예약 중 오류(무시)", exc_info=True)
    else:
        await _refresh_player_message(bot, state)
    return {
        "ok": True,
        "action": "volume",
        "volume": applied,
        "message": f"🔊 볼륨을 {applied}%로 설정했어요.",
    }


async def perform_crossfade(bot: Any, seconds: Any) -> Dict[str, Any]:
    """Bot UI 14.4: 곡 간 크로스페이드 초(0~10, 0 = 끔)를 전역 설정으로 바꾼다."""
    bot_mod = _bot_module()
    coerce = getattr(bot_mod, "coerce_crossfade_seconds", None)
    if callable(coerce):
        value = coerce(seconds)
    elif isinstance(seconds, bool) or seconds is None:
        value = None
    else:
        try:
            number = float(seconds)
        except (TypeError, ValueError):
            number = None
        if number is None or not math.isfinite(number):
            value = None
        else:
            value = max(0, min(10, int(round(number))))
    if value is None:
        raise ActionError("크로스페이드 시간은 0~10초 사이 숫자로 보내 주세요.", 400)
    setter = getattr(bot, "set_crossfade_seconds", None)
    if callable(setter):
        applied = int(setter(value))
    else:
        clamp = getattr(bot_mod, "clamp_crossfade_seconds", None)
        applied = int(clamp(value)) if callable(clamp) else int(value)
        try:
            bot.crossfade_seconds = applied
        except Exception:
            pass
    label_fn = getattr(bot_mod, "format_crossfade_label", None)
    label = (
        label_fn(applied)
        if callable(label_fn)
        else ("끔" if applied <= 0 else f"{applied}초")
    )
    message = (
        "🎧 크로스페이드를 끔으로 설정했어요."
        if applied <= 0
        else f"🎧 크로스페이드를 {applied}초로 설정했어요."
    )
    return {
        "ok": True,
        "action": "crossfade",
        "crossfade_seconds": applied,
        "crossfade_label": label,
        "message": message,
    }


async def perform_queue_remove(bot: Any, guild_id: int, index: Optional[int]) -> Dict[str, Any]:
    """대기열에서 index(0부터) 번째 곡을 뺀다."""
    _guild, _vc, state = _find_player(bot, guild_id)
    if index is None:
        raise ActionError("뺄 곡 번호가 필요해요.", 400)
    if state is None:
        raise ActionError("대기열이 비어 있어요.", 404)
    queue = getattr(state, "queue", None)
    try:
        count = len(queue)
    except TypeError:
        count = 0
    if index < 0 or index >= count:
        raise ActionError("그 번호의 곡이 대기열에 없어요.", 404)
    if index == 0:
        cancel = getattr(bot, "cancel_crossfade", None)
        if callable(cancel):
            try:
                cancel(state, restore=False, only_before_fade=True)
            except Exception:
                logger.debug("대기열 제거 전 크로스페이드 정리 오류(무시)", exc_info=True)
    try:
        track = queue[index]
        del queue[index]
    except Exception:
        raise ActionError("대기열에서 빼지 못했어요.", 500)
    _cleanup_track(bot, track)
    title = _safe_title(getattr(track, "title", None) or "이름 없는 곡", 60)
    await _refresh_player_message(bot, state)
    return {
        "ok": True,
        "action": "queue_remove",
        "queue_count": len(queue),
        "message": f"➖ 대기열에서 뺐어요: {title}",
    }


async def perform_queue_clear(bot: Any, guild_id: int) -> Dict[str, Any]:
    """재생 중인 곡은 두고 대기열만 비운다."""
    _guild, _vc, state = _find_player(bot, guild_id)
    if state is None:
        return {"ok": True, "action": "queue_clear", "queue_count": 0, "message": "대기열이 이미 비어 있어요."}
    queue = getattr(state, "queue", None)
    removed: List[Any] = []
    try:
        removed = list(queue or [])
    except TypeError:
        removed = []
    cancel = getattr(bot, "cancel_crossfade", None)
    if callable(cancel):
        try:
            cancel(state, restore=False, only_before_fade=True)
        except Exception:
            logger.debug("대기열 비우기 전 크로스페이드 정리 오류(무시)", exc_info=True)
    if queue is not None and hasattr(queue, "clear"):
        queue.clear()
    cleanup_tracks = getattr(bot, "_cleanup_tracks", None)
    if callable(cleanup_tracks):
        try:
            cleanup_tracks(removed)
        except Exception:
            logger.debug("임시 파일 정리 중 오류(무시)", exc_info=True)
    await _refresh_player_message(bot, state)
    return {
        "ok": True,
        "action": "queue_clear",
        "queue_count": 0,
        "message": f"🧹 대기열에서 {len(removed)}곡을 비웠어요.",
    }


async def perform_shuffle(bot: Any, guild_id: int) -> Dict[str, Any]:
    """`?셔플` 과 같은 동작: 대기열 순서를 무작위로 섞는다."""
    _guild, _vc, state = _find_player(bot, guild_id)
    if state is None:
        raise ActionError("대기열이 비어 있어요.", 409)
    queue = getattr(state, "queue", None)
    try:
        items = list(queue or [])
    except TypeError:
        items = []
    if len(items) < 2:
        raise ActionError("대기열에 2곡 이상 있어야 순서를 섞을 수 있어요.", 409)
    random.shuffle(items)
    queue.clear()
    queue.extend(items)
    await _refresh_player_message(bot, state)
    return {
        "ok": True,
        "action": "shuffle",
        "queue_count": len(items),
        "message": f"🔀 대기열 {len(items)}곡의 순서를 섞었어요!",
    }


async def perform_stop(bot: Any, guild_id: int) -> Dict[str, Any]:
    """`?정지` 와 같은 동작: 재생을 멈추고 대기열을 비운다 (음성 채널에는 그대로)."""
    _guild, vc, state = _find_player(bot, guild_id)
    if vc is None or not _call_bool(vc, "is_connected"):
        raise ActionError("봇이 음성 채널에 없어요.", 409)
    if state is None:
        raise ActionError("지금 재생 중인 곡이 없어요.", 409)
    bot_mod = _bot_module()
    lock = getattr(state, "lock", None)

    async def _do_stop() -> int:
        cancel = getattr(bot, "cancel_crossfade", None)
        if callable(cancel):
            try:
                cancel(state, restore=False)
            except Exception:
                logger.debug("정지 전 크로스페이드 정리 중 오류(무시)", exc_info=True)
        queue = getattr(state, "queue", None)
        try:
            removed: List[Any] = list(queue or [])
        except TypeError:
            removed = []
        if queue is not None and hasattr(queue, "clear"):
            queue.clear()
        current = getattr(state, "current", None)
        if current is not None:
            removed.append(current)
        repeat_off = getattr(getattr(bot_mod, "RepeatMode", None), "OFF", None)
        if repeat_off is not None:
            state.repeat = repeat_off
        state.skip_requested = False
        state.current = None
        state.current_started_at = None
        try:
            state.playback_clock = None
        except Exception:
            pass
        if _call_bool(vc, "is_playing") or _call_bool(vc, "is_paused"):
            vc.stop()
        else:
            state.token = int(getattr(state, "token", 0)) + 1
        _cleanup_current_source(bot, state)
        cleanup_tracks = getattr(bot, "_cleanup_tracks", None)
        if callable(cleanup_tracks):
            try:
                cleanup_tracks(removed)
            except Exception:
                logger.debug("정지 후 트랙 정리 중 오류(무시)", exc_info=True)
        return len(removed)

    if lock is not None:
        async with lock:
            removed_count = await _do_stop()
    else:
        removed_count = await _do_stop()
    await _refresh_player_message(bot, state)
    return {
        "ok": True,
        "action": "stop",
        "queue_count": 0,
        "cleared": removed_count,
        "message": "⏹️ 재생을 멈추고 대기열을 비웠어요. (봇은 채널에 그대로 있어요)",
    }


async def perform_seek(bot: Any, guild_id: int, position_seconds: Any) -> Dict[str, Any]:
    """현재 곡의 재생 위치를 `position_seconds` 로 옮긴다 (0 <= 위치 <= 길이 로 보정)."""
    guild, vc, state = _find_player(bot, guild_id)
    bot_mod = _bot_module()
    if vc is None or not _call_bool(vc, "is_connected"):
        raise ActionError("봇이 음성 채널에 없어요.", 409)
    if state is None:
        raise ActionError("지금 재생 중인 곡이 없어요.", 409)
    current = getattr(state, "current", None)
    if current is None:
        raise ActionError("지금 재생 중인 곡이 없어요.", 409)
    if getattr(current, "is_live", False):
        raise ActionError("라이브 스트림은 위치를 옮길 수 없어요.", 400)
    if position_seconds is None or isinstance(position_seconds, bool):
        raise ActionError("이동할 위치(초)가 필요해요.", 400)
    try:
        raw = float(position_seconds)
    except (TypeError, ValueError):
        raise ActionError("이동할 위치(초)는 숫자여야 해요.", 400)
    if not math.isfinite(raw):
        raise ActionError("이동할 위치(초)는 숫자여야 해요.", 400)
    target = max(0.0, raw)
    duration = getattr(current, "duration", None)
    if duration is not None and not isinstance(duration, bool):
        try:
            duration_value = float(duration)
        except (TypeError, ValueError):
            duration_value = None
        if (
            duration_value is not None
            and math.isfinite(duration_value)
            and duration_value > 0
        ):
            target = min(target, duration_value)
    seek_fn = getattr(bot, "seek_current", None)
    if not callable(seek_fn):
        raise ActionError("지금은 재생 위치를 옮길 수 없어요.", 501)
    try:
        await seek_fn(guild, state, target)
    except ActionError:
        raise
    except Exception as exc:
        message = getattr(exc, "message", None) or str(exc) or "위치를 옮기지 못했어요."
        raise ActionError(f"위치를 옮기지 못했어요: {_short_text(message, 100)}", 502)
    formatter = getattr(bot_mod, "format_duration", None)
    try:
        target_text = formatter(target) if callable(formatter) else f"{int(target)}초"
    except Exception:
        target_text = f"{int(target)}초"
    return {
        "ok": True,
        "action": "seek",
        "position_seconds": round(target, 2),
        "message": f"⏩ {target_text} 위치로 이동했어요.",
    }


async def perform_replay(bot: Any, guild_id: int) -> Dict[str, Any]:
    """`처음부터` — 현재 곡을 0초부터 다시 재생한다 (seek 0)."""
    result = await perform_seek(bot, guild_id, 0)
    result["action"] = "replay"
    result["message"] = "⏮️ 처음부터 다시 재생할게요."
    return result


def normalize_search_item(item: Any) -> Optional[Dict[str, Any]]:
    """검색 결과(dict 또는 Track)를 대시보드 응답 형식으로 다듬는다."""
    bot_mod = _bot_module()
    if isinstance(item, dict):
        title = item.get("title")
        uploader = item.get("uploader") or item.get("channel")
        duration = item.get("duration_seconds", item.get("duration"))
        thumbnail = item.get("thumbnail")
        webpage_url = item.get("webpage_url") or item.get("url")
        is_live = item.get("is_live")
    else:
        title = getattr(item, "title", None)
        uploader = getattr(item, "uploader", None)
        duration = getattr(item, "duration", None)
        thumbnail = getattr(item, "thumbnail", None)
        webpage_url = getattr(item, "webpage_url", None)
        is_live = getattr(item, "is_live", False)
    url = _safe_http_url(webpage_url)
    if not url:
        return None
    duration_seconds: Optional[float] = None
    if duration is not None and not isinstance(duration, bool):
        try:
            candidate = float(duration)
            if math.isfinite(candidate) and candidate >= 0:
                duration_seconds = candidate
        except (TypeError, ValueError):
            duration_seconds = None
    live = bool(is_live)
    if live:
        duration_text = "🔴 LIVE"
    elif duration_seconds is not None:
        try:
            duration_text = bot_mod.format_duration(duration_seconds)
        except Exception:
            duration_text = "알 수 없음"
    else:
        duration_text = "알 수 없음"
    return {
        "title": _safe_title(title or "제목 없음"),
        "uploader": _short_text(uploader or "", 80) or None,
        "duration_seconds": duration_seconds,
        "duration_text": duration_text,
        "thumbnail": _safe_http_url(thumbnail),
        "webpage_url": url,
        "is_live": live,
    }


def _search_supports_live_options(searcher: Any) -> bool:
    """`search_tracks(query, limit, prefetch=..., live=...)` 키워드를 받는지 확인한다."""
    try:
        sig = inspect.signature(searcher)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return True
    return "prefetch" in params and "live" in params


async def perform_search(
    bot: Any,
    query: Any,
    limit: int = SEARCH_RESULT_LIMIT,
    *,
    live: bool = False,
) -> List[Dict[str, Any]]:
    """유튜브 flat 검색 — 최대 `limit`곡을 돌려준다 (타임아웃 포함).

    Bot UI 12.5: `live=True` (타이핑 중 디바운스 검색, `/api/search?live=1`) 면
    prefetch_track_stream 을 전혀 띄우지 않는다 (yt-dlp 프로세스 0개).
    수동 검색(Enter·검색 버튼)도 상위 1곡만 미리 풀어 Termux 부담을 줄인다.
    """
    text = query.strip() if isinstance(query, str) else ""
    if not text:
        raise ActionError("검색어를 입력해 주세요.", 400)
    if len(text) > MAX_SEARCH_QUERY_LENGTH:
        raise ActionError("검색어가 너무 길어요. 200자 이내로 입력해 주세요.", 400)
    bot_mod = _bot_module()
    searcher = getattr(bot, "search_tracks", None)
    try:
        if callable(searcher):
            if live and _search_supports_live_options(searcher):
                raw = await asyncio.wait_for(
                    searcher(text, limit, prefetch=False, live=True),
                    timeout=SEARCH_TIMEOUT_SECONDS,
                )
            else:
                raw = await asyncio.wait_for(
                    searcher(text, limit), timeout=SEARCH_TIMEOUT_SECONDS
                )
        else:
            sync_search = getattr(bot_mod, "extract_search_results_sync", None)
            if not callable(sync_search):
                raise ActionError("검색 기능을 사용할 수 없어요.", 500)
            if live:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(
                        sync_search, text, limit, allow_ytdlp_fallback=False
                    ),
                    timeout=SEARCH_TIMEOUT_SECONDS,
                )
            else:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(sync_search, text, limit),
                    timeout=SEARCH_TIMEOUT_SECONDS,
                )
    except asyncio.TimeoutError:
        raise ActionError("검색 시간이 초과됐어요. 잠시 후 다시 시도해 주세요.", 504)
    except ActionError:
        raise
    except Exception as exc:
        logger.warning("웹 대시보드 검색 실패: %s", exc)
        message = getattr(exc, "message", None) or str(exc) or "알 수 없는 오류"
        raise ActionError(f"검색하지 못했어요: {_short_text(message, 120)}", 502)

    results: List[Dict[str, Any]] = []
    for item in raw or []:
        normalized = normalize_search_item(item)
        if normalized is not None:
            results.append(normalized)
        if len(results) >= limit:
            break
    # Bot UI 12.5: 실시간 타이핑 검색(live=1)은 prefetch_track_stream 을 절대 띄우지 않는다.
    # (매 키 입력마다 yt-dlp 프로세스가 뜨면 유튜브 봇 감지·안드로이드 signal 9 종료를 부른다)
    # 수동 제출 검색도 상위 1곡(SEARCH_PREFETCH_COUNT = 1)만 미리 풀고 응답은 기다리지 않는다.
    if not live:
        _schedule_search_prefetch(bot, results)
    return results


# Bot UI 12.3 — 검색 직후 스트림 미리 풀기 fire-and-forget 태스크 (GC 방지용 강참조)
_SEARCH_PREFETCH_TASKS: Set[asyncio.Task] = set()


def _discard_search_prefetch_task(task: asyncio.Task) -> None:
    _SEARCH_PREFETCH_TASKS.discard(task)
    if not task.cancelled():
        try:
            task.exception()
        except Exception:
            pass


def _schedule_search_prefetch(
    bot: Any, results: Sequence[Dict[str, Any]]
) -> None:
    """검색 결과 상위 1곡(SEARCH_PREFETCH_COUNT)의 오디오 스트림을 미리 푸는 코루틴을 백그라운드로 띄운다.

    봇이 prefetch_track_stream 을 제공하지 않으면 아무 일도 하지 않는다.
    검색 응답을 막지 않도록 기다리지 않고, 실패·취소는 조용히 무시한다.
    """
    prefetch = getattr(bot, "prefetch_track_stream", None)
    if not callable(prefetch):
        return
    for item in list(results or [])[:SEARCH_PREFETCH_COUNT]:
        if not isinstance(item, dict):
            continue
        url = item.get("webpage_url") or item.get("url")
        if not url:
            continue
        try:
            coro = prefetch(str(url))
        except Exception:
            continue
        if not asyncio.iscoroutine(coro):
            continue
        try:
            task = asyncio.create_task(coro)
        except RuntimeError:
            # 실행 중인 이벤트 루프가 없으면 미리 풀기를 포기한다 (검색 결과는 그대로)
            try:
                coro.close()
            except Exception:
                pass
            continue
        _SEARCH_PREFETCH_TASKS.add(task)
        task.add_done_callback(_discard_search_prefetch_task)


async def run_bot_restart(bot: Any) -> None:
    """봇 재시작 (`restart_after_update` — 정상 종료 표시 후 os.execv)."""
    restart = getattr(bot, "restart_after_update", None)
    if not callable(restart):
        raise RuntimeError("restart_after_update 를 찾을 수 없어요.")
    await restart()


UPDATE_COMMIT_PREVIEW_LIMIT = 5
UPDATE_RECENT_COMMIT_LIMIT = 3
UPDATE_STATUS_MESSAGES = {
    "fetching": "업데이트 확인 중...",
    "merging": "새 버전 적용 중...",
    "restarting": "업데이트 완료 · 재시작 중...",
    "up-to-date": "이미 최신 버전이에요",
    "updated": "업데이트 완료",
    "error": "업데이트 실패",
}


def _short_commit_subjects(
    entries: Any, limit: int = UPDATE_COMMIT_PREVIEW_LIMIT
) -> List[str]:
    """`fetch_git_update_subjects` 결과(제목+사유 항목)에서 한 줄 제목만 골라 짧게 줄인다."""
    lines: List[str] = []
    for entry in entries or []:
        if not isinstance(entry, str):
            continue
        parts = entry.splitlines()
        first = parts[0].strip() if parts else ""
        if not first:
            continue
        text = " ".join(first.split())
        if len(text) > 80:
            text = text[:79].rstrip() + "…"
        lines.append(text)
        if len(lines) >= limit:
            break
    return lines


def persist_web_update_note(
    bot: Any, *, commits: Optional[List[str]] = None, version: str = ""
) -> bool:
    """웹 대시보드 업데이트 직전에 `.bot_status.json` 에 짧은 메모를 남긴다.

    - 이미 알고 있는 시작 환영 채널(`startup_channel_id`)이 있으면 그대로 저장해
      재시작 뒤 시작 환영 메시지가 이어지게 한다. 모르면 새 채널을 지어내지 않는다.
    - 받은 커밋·버전·시각을 `last_web_update` 로 남겨 재시작 뒤에도 결과를 볼 수 있게 한다.
    """
    status_path = getattr(bot, "status_file_path", None)
    if not isinstance(status_path, str) or not status_path.strip():
        return False
    bot_mod = _bot_module()
    saved_any = False
    channel_id = None
    resolver = getattr(bot, "resolve_startup_greeting_channel_id", None)
    if callable(resolver):
        try:
            channel_id = resolver()
        except Exception:
            channel_id = None
    if channel_id is not None:
        save_channel = getattr(bot_mod, "save_startup_channel_id", None)
        if callable(save_channel):
            try:
                saved_any = bool(save_channel(channel_id, status_path)) or saved_any
            except Exception:
                logger.debug("시작 채널 저장 중 오류(무시)", exc_info=True)
    save_note = getattr(bot_mod, "save_last_web_update", None)
    if callable(save_note):
        note = {
            "status": "updated",
            "commits": list(commits or []),
            "version": version or "",
            "updated_at": time.time(),
        }
        try:
            saved_any = bool(save_note(note, status_path)) or saved_any
        except Exception:
            logger.debug("웹 업데이트 메모 저장 중 오류(무시)", exc_info=True)
    return saved_any


# ---------------------------------------------------------------------------
# Bot UI 13.4 — 관리자 전용 새 업데이트 확인 (5분 캐시 · 비동기 짧은 타임아웃)
# ---------------------------------------------------------------------------
def resolve_update_repo_dir(bot: Any = None) -> str:
    """업데이트를 확인할 git 저장소 폴더 (봇 모듈의 BASE_DIR → 대시보드 폴더 순)."""
    bot_mod = _bot_module()
    base = getattr(bot_mod, "BASE_DIR", None)
    if isinstance(base, str) and base.strip():
        return base
    return DASHBOARD_BASE_DIR


def _run_git_quick_sync(repo_dir: str, args: Sequence[str], timeout: float) -> str:
    """짧은 git 명령의 첫 줄을 동기로 읽는다 (실패·시간 초과는 빈 문자열)."""
    try:
        completed = subprocess.run(
            ["git", "-C", repo_dir, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except Exception:
        return ""
    if completed.returncode != 0:
        return ""
    text = (completed.stdout or b"").decode("utf-8", "replace").strip()
    return text.splitlines()[0].strip() if text else ""


async def _run_git_quick(repo_dir: str, args: Sequence[str], timeout: float) -> str:
    """짧은 git 명령의 첫 줄을 비동기로 읽는다 (timeout=4초 · 실패·시간 초과는 빈 문자열).

    Bot UI 13.5: asyncio 서브프로세스 파이프(`create_subprocess_exec` / `proc.communicate()`)는
    백그라운드 확인 태스크가 취소될 때 정리(`_connect_pipes`)가 끝나지 않아 `asyncio.run()` 종료를
    멈추게 할 수 있었다. 블로킹 `subprocess.run(timeout=...)` 을 워커 스레드에서 돌려
    취소돼도 이벤트 루프가 멈추지 않게 한다.
    """
    try:
        return await asyncio.to_thread(_run_git_quick_sync, repo_dir, list(args), timeout)
    except asyncio.CancelledError:
        raise
    except Exception:
        return ""


def _normalize_remote_version(raw: Any) -> str:
    """`git show ...:VERSION` / GitHub raw 응답에서 `15.4` 같은 버전 문자열만 꺼낸다 (아니면 빈 문자열)."""
    text = str(raw or "").strip()
    if not text:
        return ""
    first = text.splitlines()[0].strip()
    if first[:1] in ("v", "V"):
        first = first[1:].strip()
    return first if REMOTE_VERSION_RE.match(first) else ""


def _github_repo_slug(remote_url: Any) -> str:
    """`https://github.com/owner/repo.git` · `git@github.com:owner/repo.git` 에서 `owner/repo` 만 꺼낸다."""
    url = str(remote_url or "").strip()
    if not url:
        return ""
    match = re.match(r"^(?:https?://|ssh://git@|git@)github\.com[/:]([^/]+)/([^/]+?)(?:\.git)?/?$", url)
    if not match:
        return ""
    return f"{match.group(1)}/{match.group(2)}"


async def _read_remote_version(cwd: str, remote_sha: str, timeout: float) -> str:
    """새 `origin/main` 커밋이 가진 `VERSION` 값을 읽는다 (Bot UI 15.4 — 배지에 해시 대신 `v15.4` 표시).

    ① 이미 받아 둔 커밋 객체에서 `git show <sha>:VERSION` 으로 읽고, ② 그 객체가 로컬에 없으면
    GitHub raw URL(정확한 커밋 SHA 로 고정)에서 VERSION 을 받아 온다. 둘 다 실패하면 빈 문자열 —
    화면은 짧은 커밋 해시로 폴백한다. 예외를 밖으로 던지지 않는다.
    """
    if not remote_sha:
        return ""
    try:
        shown = await _run_git_quick(cwd, ["show", f"{remote_sha}:VERSION"], timeout)
    except asyncio.CancelledError:
        raise
    except Exception:
        shown = ""
    version = _normalize_remote_version(shown)
    if version:
        return version
    try:
        remote_url = await _run_git_quick(cwd, ["remote", "get-url", "origin"], timeout)
    except asyncio.CancelledError:
        raise
    except Exception:
        remote_url = ""
    slug = _github_repo_slug(remote_url)
    if not slug:
        return ""
    text = await _fetch_github_raw_version(slug, remote_sha, timeout)
    return _normalize_remote_version(text)


async def _fetch_github_raw_version(slug: str, sha: str, timeout: float) -> str:
    """GitHub raw URL 에서 정확한 커밋 SHA 의 `VERSION` 파일을 읽는다 (실패·오프라인은 빈 문자열)."""
    url = f"https://raw.githubusercontent.com/{slug}/{sha}/VERSION"
    try:
        client_timeout = aiohttp.ClientTimeout(total=timeout)
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    return ""
                return await resp.text()
    except asyncio.CancelledError:
        raise
    except Exception:
        return ""


async def check_update_available(
    repo_dir: Optional[str] = None, *, timeout: float = UPDATE_CHECK_TIMEOUT_SECONDS
) -> Dict[str, Any]:
    """`origin/main` 이 로컬 HEAD 와 다른지(새 커밋이 있는지) 확인한다.

    `git rev-parse HEAD` 와 `git ls-remote origin refs/heads/main` 을 각각 짧은 타임아웃으로
    비교하고, ls-remote 가 실패하면(오프라인 등) 로컬 원격 추적 브랜치(`origin/main`)로 대체한다.
    Bot UI 15.4: 새 커밋이 있으면 그 커밋의 `VERSION`(remote_version)과 전체 해시(remote_commit)도
    함께 돌려줘 관리자 배지가 `새 업데이트 있음 · v15.4` 처럼 보이게 한다.
    git·네트워크가 없으면 조용히 `update_available: False`. 예외를 밖으로 던지지 않는다.
    """
    cwd = repo_dir or DASHBOARD_BASE_DIR
    result: Dict[str, Any] = {
        "update_available": False,
        "latest_commit_short": "",
        "local_commit_short": "",
        "remote_commit": "",
        "remote_version": "",
    }
    try:
        local_sha = await _run_git_quick(cwd, ["rev-parse", "HEAD"], timeout)
        if not local_sha:
            return result
        result["local_commit_short"] = local_sha[:7]
        remote_sha = ""
        remote_line = await _run_git_quick(
            cwd, ["ls-remote", "origin", UPDATE_CHECK_REMOTE_REF], timeout
        )
        if remote_line:
            remote_sha = remote_line.split()[0].strip()
        if not remote_sha:
            remote_sha = await _run_git_quick(cwd, ["rev-parse", "origin/main"], timeout)
        if remote_sha and remote_sha != local_sha:
            result["update_available"] = True
            result["latest_commit_short"] = remote_sha[:7]
            result["remote_commit"] = remote_sha
            result["remote_version"] = await _read_remote_version(cwd, remote_sha, timeout)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("웹 대시보드 업데이트 확인 실패(무시)", exc_info=True)
    return result


async def run_bot_update(bot: Any, on_state: Optional[Callable[[Dict[str, Any]], None]] = None) -> Dict[str, Any]:
    """`?업데이트` 와 같은 순서: git fetch → HEAD 비교 → merge --ff-only → 재시작.

    응답을 보낸 뒤 백그라운드 태스크에서 실행된다. 진행 단계는 `on_state(dict)` 로
    알리고, 결과 dict 는 대시보드가 `last_update` 로 남겨 화면에 계속 보여 준다.
    """
    bot_mod = _bot_module()

    def emit(stage: str, **extra: Any) -> None:
        if not callable(on_state):
            return
        state: Dict[str, Any] = {"stage": stage}
        state.update(extra)
        try:
            on_state(state)
        except Exception:
            logger.debug("업데이트 상태 콜백 처리 중 오류(무시)", exc_info=True)

    def fail(stage: str, detail: str) -> Dict[str, Any]:
        emit("error", detail=detail)
        return {
            "ok": False,
            "status": "error",
            "stage": stage,
            "detail": detail,
            "commits": [],
        }

    emit("fetching")
    try:
        fetch_code, fetch_out, fetch_err = await bot_mod.run_git_fetch_with_progress(None)
    except asyncio.TimeoutError:
        logger.warning("웹 대시보드 업데이트: git fetch 시간 초과")
        return fail("fetch", "git fetch 시간 초과")
    except FileNotFoundError:
        logger.warning("웹 대시보드 업데이트: git을 찾을 수 없어요")
        return fail("fetch", "git을 찾을 수 없어요")
    except OSError as exc:
        logger.warning("웹 대시보드 업데이트: git fetch 실행 오류: %s", exc)
        return fail("fetch", str(exc))
    if fetch_code != 0:
        detail = bot_mod.summarize_git_error(fetch_out, fetch_err)
        logger.warning("웹 대시보드 업데이트: fetch 실패: %s", detail)
        return fail("fetch", detail)

    try:
        already_latest = await bot_mod.is_head_equal_to_fetch_head()
    except Exception:
        already_latest = False
    if already_latest:
        logger.info("웹 대시보드 업데이트: 이미 최신 버전이에요.")
        recent: List[str] = []
        try:
            recent = _short_commit_subjects(
                await bot_mod.fetch_git_update_subjects(""),
                limit=UPDATE_RECENT_COMMIT_LIMIT,
            )
        except Exception:
            recent = []
        emit("up-to-date", commits=recent)
        return {
            "ok": True,
            "status": "up-to-date",
            "stage": "up-to-date",
            "commits": recent,
        }

    # merge 전의 HEAD 를 기억해 두었다가 새로 받은 커밋 제목만 골라낸다.
    before_head = ""
    get_head = getattr(bot_mod, "fetch_git_head_sha", None)
    if callable(get_head):
        try:
            before_head = await get_head()
        except Exception:
            before_head = ""
    emit("merging")

    try:
        merge_code, merge_out, merge_err = await bot_mod._run_git(
            ["merge", "--ff-only", "FETCH_HEAD"]
        )
    except asyncio.TimeoutError:
        logger.warning("웹 대시보드 업데이트: git merge 시간 초과")
        return fail("merge", "git merge 시간 초과")
    except FileNotFoundError:
        logger.warning("웹 대시보드 업데이트: git을 찾을 수 없어요")
        return fail("merge", "git을 찾을 수 없어요")
    except OSError as exc:
        logger.warning("웹 대시보드 업데이트: git merge 실행 오류: %s", exc)
        return fail("merge", str(exc))
    combined = f"{merge_out}\n{merge_err}"
    if merge_code != 0:
        detail = bot_mod.summarize_git_error(merge_out, merge_err)
        logger.warning("웹 대시보드 업데이트: merge 실패: %s", detail)
        return fail("merge", detail)
    if bot_mod.is_git_up_to_date_output(combined):
        logger.info("웹 대시보드 업데이트: 이미 최신 버전이에요.")
        recent = []
        try:
            recent = _short_commit_subjects(
                await bot_mod.fetch_git_update_subjects(""),
                limit=UPDATE_RECENT_COMMIT_LIMIT,
            )
        except Exception:
            recent = []
        emit("up-to-date", commits=recent)
        return {
            "ok": True,
            "status": "up-to-date",
            "stage": "up-to-date",
            "commits": recent,
        }

    commits: List[str] = []
    try:
        commits = _short_commit_subjects(
            await bot_mod.fetch_git_update_subjects(before_head),
            limit=UPDATE_COMMIT_PREVIEW_LIMIT,
        )
    except Exception:
        commits = []
    try:
        new_version = str(bot_mod.load_bot_ui_version() or "")
    except Exception:
        new_version = ""

    emit("restarting", commits=commits, version=new_version)
    # 웹에서 업데이트해도 재시작 뒤 시작 환영 메시지가 이어지게, 이미 아는 시작 채널을 보존하고
    # 받은 커밋·버전을 `.bot_status.json` 에 메모로 남긴다(새 채널은 지어내지 않는다).
    try:
        persist_web_update_note(bot, commits=commits, version=new_version)
    except Exception:
        logger.debug("웹 업데이트 메모 저장 중 오류(무시)", exc_info=True)

    logger.info("웹 대시보드 업데이트 적용 완료 — 봇을 재시작합니다.")
    try:
        await bot.restart_after_update()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.exception("웹 대시보드 업데이트 후 재시작 실패")
        return fail("restart", str(exc))
    emit("updated", commits=commits, version=new_version)
    return {
        "ok": True,
        "status": "updated",
        "stage": "restarted",
        "commits": commits,
        "version": new_version,
    }


# ---------------------------------------------------------------------------
# Bot UI 14.5: 실시간 싱크 가사 (LRCLIB — 무료 · API 키 없음)
# ---------------------------------------------------------------------------
_LRC_TIME_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_LRC_META_TAG_RE = re.compile(r"^\[([A-Za-z]+):(.*)\]$")
_LRC_WORD_TAG_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")
_LYRICS_BRACKET_RE = re.compile(r"[\[\(\{【]([^\[\]\(\)\{\}【】]*)[\]\)\}】]")
_LYRICS_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?)\s+.*$", re.IGNORECASE)
_LYRICS_SPACE_RE = re.compile(r"\s+")
_LYRICS_EDGE_JUNK_RE = re.compile(r"^[\s\-–—:|·/]+|[\s\-–—:|·/]+$")
# Bot UI 15.0: 앞뒤 장식 이모지·기호(🎵 🔥 ★ ♪ 등)와 `:` 앞 홍보 문구(Official MV : …)까지 걷어낸다
_LYRICS_EDGE_DECOR_RE = re.compile(
    r"^[\s\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u2190-\u21FF\u25A0-\u25FF\u266A-\u266C\-–—:|·/★☆♥♡]+|"
    r"[\s\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D\u2190-\u21FF\u25A0-\u25FF\u266A-\u266C\-–—:|·/★☆♥♡]+$"
)
_LYRICS_HYPE_PREFIX_RE = re.compile(r"^([^:：]{1,40}?)\s*[:：]\s*(.+)$")
_LYRICS_TITLE_SPLIT_RE = re.compile(r"\s+[-–—]\s+")
_LYRICS_TOPIC_SUFFIX_RE = re.compile(r"\s*-\s*topic\s*$", re.IGNORECASE)
_LYRICS_OFFICIAL_SUFFIX_RE = re.compile(
    r"\s*(?:official|공식)(?:\s*(?:channel|채널))?\s*$", re.IGNORECASE
)
_LYRICS_TOKEN_SPLIT_RE = re.compile(r"[^0-9a-z가-힣]+")
# Bot UI 16.3: 원곡 일본어 표기(가나·한자) 판별 — 커버·번역 제목의 괄호 속 원곡을 우선 검색한다
_LYRICS_JP_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff\uff66-\uff9f]")
_LYRICS_JP_HAN_RE = re.compile(r"[\u4e00-\u9fff]")

# 유튜브 제목 괄호 안에서 "잡음 태그"로 볼 낱말들 (예: (Official Video) · [MV] · (가사/독음/해석) · [4K])
_LYRICS_NOISE_SPACE_KEYWORDS = (
    "music video",
    "color coded",
    "short ver",
    "full ver",
    "가사",
    "독음",
    "해석",
    "번역",
    "자막",
    "뮤직비디오",
    "뮤비",
    "직캠",
    "반주",
)
_LYRICS_NOISE_TOKENS = frozenset({
    "official", "video", "mv", "hd", "fhd", "uhd", "4k", "8k", "1080p", "720p",
    "lyric", "lyrics", "audio", "performance", "dance", "choreography", "fancam",
    "sub", "teaser", "remaster", "remastered", "visualizer", "instrumental", "inst",
    "cover", "live", "topic", "feat", "ft", "prod", "ver", "auto", "generated",
})


def _lyrics_bracket_is_noise(inner: str) -> bool:
    """괄호 안 문자열이 지워도 되는 유튜브 잡음 태그인지 판단한다."""
    text = str(inner or "").lower().strip()
    if not text:
        return True
    for keyword in _LYRICS_NOISE_SPACE_KEYWORDS:
        if keyword in text:
            return True
    tokens = [token for token in _LYRICS_TOKEN_SPLIT_RE.split(text) if token]
    for token in tokens:
        if token in _LYRICS_NOISE_TOKENS:
            return True
    # Bot UI 15.0: `M/V` · `MV` 처럼 `/` 로 갈라진 뮤직비디오 표기도 잡음으로 본다
    if "".join(tokens) in ("mv", "mvs", "officialmv", "officialmvs"):
        return True
    return False


def _strip_lyrics_edge_decor(text: str) -> str:
    """앞뒤의 장식 이모지·기호를 걷어내고 공백을 정리한다."""
    cleaned = _LYRICS_EDGE_DECOR_RE.sub("", str(text or ""))
    return _LYRICS_SPACE_RE.sub(" ", cleaned).strip()


def _lyrics_top_level_brackets(text: Any) -> List[Tuple[int, int, str]]:
    """Bot UI 16.3: 중첩 괄호까지 짝을 맞춰 '최상위' 괄호 묶음 `(start, end, inner)` 을 돌려준다.

    예: `출항 (抜錨(발묘) / 나나호시 관현악단 ナナホシ管弦楽団) | 아카네 리제`
        → 바깥 `(抜錨(발묘) / 나나호시 관현악단 ナナホシ管弦楽団)` 한 묶음 (안쪽 `(발묘)` 는 바깥에 포함).
    비정규식 `[...]` 이 중첩 괄호에서 안쪽만 먼저 먹던 문제를 고친다.
    """
    src = str(text or "")
    out: List[Tuple[int, int, str]] = []
    stack: List[int] = []
    for idx, ch in enumerate(src):
        if ch in "([{【":
            stack.append(idx)
        elif ch in ")]}】":
            if not stack:
                continue
            start = stack.pop()
            if stack:
                continue   # 안쪽 괄호 — 바깥 묶음이 통째로 처리한다
            out.append((start, idx + 1, src[start + 1:idx]))
    return out


def _lyrics_strip_noise_brackets(text: str) -> str:
    """최상위 괄호부터 중첩 괄호까지 훑어 잡음 태그 괄호만 공백으로 바꾼다."""
    groups = _lyrics_top_level_brackets(text)
    if not groups:
        return text
    pieces: List[str] = []
    last = 0
    for start, end, inner in groups:
        pieces.append(text[last:start])
        if _lyrics_bracket_is_noise(inner):
            pieces.append(" ")
        else:
            pieces.append(text[start] + _lyrics_strip_noise_brackets(inner) + text[end - 1])
        last = end
    pieces.append(text[last:])
    return "".join(pieces)


def _lyrics_has_japanese(text: Any) -> bool:
    """원곡 일본어 표기(히라가나·가타카나·한자)가 들어 있는지."""
    value = str(text or "")
    return bool(_LYRICS_JP_KANA_RE.search(value) or _LYRICS_JP_HAN_RE.search(value))


def _lyrics_original_title_form(text: Any) -> str:
    """`抜錨(발묘)` 처럼 원곡명 뒤에 붙은 한국어 독음 괄호를 떼고 원곡명만 남긴다."""
    raw = str(text or "")
    stripped = _LYRICS_BRACKET_RE.sub(" ", raw)
    cleaned = _strip_lyrics_edge_decor(stripped) or _strip_lyrics_edge_decor(raw)
    return _LYRICS_SPACE_RE.sub(" ", cleaned).strip()


def _lyrics_original_artist_form(text: Any) -> str:
    """`나나호시 관현악단 ナナホシ管弦楽団` 처럼 한글·일본어 표기가 함께 있으면 일본어 표기만 남긴다."""
    raw = _strip_lyrics_edge_decor(_LYRICS_BRACKET_RE.sub(" ", str(text or "")))
    if not raw:
        return ""
    if not _lyrics_has_japanese(raw):
        return raw
    tokens = [tok for tok in raw.split() if tok]
    jp_tokens = [tok for tok in tokens if _lyrics_has_japanese(tok)]
    return " ".join(jp_tokens) if jp_tokens else raw


def _lyrics_is_instrumental_text(*texts: Any) -> bool:
    """제목·앨범명이 반주·MR·가라오케 판인지 판단한다 (원곡 가사와 섞이지 않게 거른다)."""
    for raw in texts:
        low = str(raw or "").lower().strip()
        if not low:
            continue
        for keyword in ("instrumental", "karaoke", "inst.", "(inst", "[inst", "반주", "伴奏", "mr version", "mr ver"):
            if keyword in low:
                return True
        tokens = {token for token in _LYRICS_TOKEN_SPLIT_RE.split(low) if token}
        if tokens & {"inst", "instrumental", "karaoke"}:
            return True
    return False


def clean_youtube_title(raw: Any) -> str:
    """유튜브 제목에서 (Official Video) · [MV] · (가사 \\I Lyrics) · [4K] · ft. · 앞뒤 장식 이모지와 `:` 앞 홍보 문구를 걷어낸다."""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _strip_lyrics_edge_decor(text)
    # Bot UI 15.0: `Official MV : 아티스트 - 곡명` 처럼 `:` 앞이 홍보 문구면 떼어 낸다
    for _ in range(2):
        match = _LYRICS_HYPE_PREFIX_RE.match(text)
        if not match:
            break
        prefix = match.group(1).strip()
        rest = match.group(2).strip()
        if not prefix or not rest or not _lyrics_bracket_is_noise(prefix):
            break
        text = _strip_lyrics_edge_decor(rest)
    for _ in range(4):
        cleaned = _lyrics_strip_noise_brackets(text)
        if cleaned == text:
            break
        text = cleaned
    text = _LYRICS_FEAT_RE.sub("", text)
    text = _LYRICS_SPACE_RE.sub(" ", text).strip()
    text = _LYRICS_EDGE_JUNK_RE.sub("", text)
    text = _strip_lyrics_edge_decor(text)
    return _LYRICS_SPACE_RE.sub(" ", text).strip()


def clean_lyrics_artist(raw: Any) -> str:
    """업로더(채널) 이름에서 가사 검색용 아티스트 이름만 남긴다."""
    text = clean_youtube_title(raw)
    text = _LYRICS_TOPIC_SUFFIX_RE.sub("", text).strip()
    text = _LYRICS_OFFICIAL_SUFFIX_RE.sub("", text).strip()
    return _LYRICS_SPACE_RE.sub(" ", text).strip()


def parse_lyrics_query(title: Any, artist: Any = "") -> Tuple[str, str]:
    """유튜브 제목·업로더에서 LRCLIB 에 보낼 `(곡명, 아티스트)` 를 만든다.

    `아티스트 - 곡명` 형태면 제목 안의 아티스트를 우선 쓰고, 아니면 업로더를 아티스트로 쓴다.
    """
    cleaned = clean_youtube_title(title)
    if not cleaned:
        return "", ""
    parts = _LYRICS_TITLE_SPLIT_RE.split(cleaned, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        track_name, embedded_artist = parts[1].strip(), parts[0].strip()
    else:
        track_name, embedded_artist = cleaned, ""
    artist_name = embedded_artist or clean_lyrics_artist(artist)
    track_name = _LYRICS_FEAT_RE.sub("", track_name).strip()
    # Bot UI 16.6: 곡명·아티스트 끝에 붙은 유튜브 잡음 낱말(한국어 · 블러 · MV · HD · 4K …)을 걷어 낸다
    track_name = _lyrics_strip_trailing_noise_tokens(track_name) or track_name
    artist_name = _lyrics_strip_trailing_noise_tokens(artist_name) or artist_name
    return track_name[:LYRICS_MAX_QUERY_LENGTH], artist_name[:LYRICS_MAX_QUERY_LENGTH]


# Bot UI 15.5: 커버·번역 제목의 괄호 속 원곡 쌍`(원곡명 | 작곡가)` · `(원곡명 - 작곡가)` · `(원곡명 / 작곡가)` 분리
_LYRICS_PAREN_PAIR_SPLIT_RE = re.compile(r"\s*(?:\||｜|/|／)\s*|\s+[-–—]\s+")
_LYRICS_MAIN_SPLIT_RE = re.compile(r"[/｜|]|[({\[【]")
LYRICS_CANDIDATES_MAX = 4
LYRICS_CANDIDATES_BUDGET_SECONDS = 9.0
# Bot UI 16.2: 다른 가사 후보(alt=N) — 모든 소스·제목 후보를 모아 순위를 매기고 한 번에 기억한다
LYRICS_ALT_CACHE_MAX_ENTRIES = 24
LYRICS_ALT_CACHE_TTL_SECONDS = 6 * 60 * 60
LYRICS_ALT_ENUM_BUDGET_SECONDS = 12.0


def _lyrics_parenthetical_texts(cleaned_title: str) -> List[str]:
    """정리된 제목의 괄호 안에서 잡음 태그를 뺀 알짜 텍스트만 꺼낸다 (중첩 괄호 인식)."""
    out: List[str] = []
    for _start, _end, raw_inner in _lyrics_top_level_brackets(str(cleaned_title or "")):
        inner = _strip_lyrics_edge_decor(raw_inner)
        if not inner or len(inner) < 2:
            continue
        if _lyrics_bracket_is_noise(inner):
            continue
        out.append(inner)
    return out


def _lyrics_split_artist_song(cleaned: str) -> Optional[Tuple[str, str]]:
    """Bot UI 16.4: 정리된 제목이 `아티스트 - 곡명` 형태면 `(아티스트, 곡명)` 을 돌려준다.

    괄호 **안**의 `Song - Composer` 같은 구분자는 무시한다 — 괄호 밖 최상위 ` - ` 구분자만 본다.
    """
    text = str(cleaned or "")
    if not text:
        return None
    depth = 0
    openers = "([{【"
    closers = ")]}】"
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if ch in openers:
            depth += 1
        elif ch in closers:
            depth = max(0, depth - 1)
        elif depth == 0:
            match = _LYRICS_TITLE_SPLIT_RE.match(text, i)
            if match:
                left = text[:match.start()].strip()
                right = text[match.end():].strip()
                if left and right:
                    return left, right
        i += 1
    return None


# Bot UI 16.6: `아티스트 - 곡명` 처럼 보이지만 실제로는 `곡명(원제) - 업로더·번역 태그` 로 뒤집힌 유튜브 제목
#   예: `신의 뜻대로 (神のまにまに) - 레루리리 한국어 (가사/발음/해석) 블러 MV` (업로더 우타이노)
#   → 왼쪽의 일본어 원제 神のまにまに 를 곡명으로, 오른쪽의 잡음 태그를 걷어 낸 레루리리를 아티스트로 우선 검색
_LYRICS_TRAILING_NOISE_TOKEN_RE = re.compile(
    r"(?:^|\s+)(?:한국어|블러|mv|m/v|pv|full|hd|fhd|uhd|4k|8k|official|audio|가사|번역|발음|해석|자막|커버|cover|live|라이브|lyrics?)\s*$",
    re.IGNORECASE,
)
_LYRICS_BARE_NOISE_KEYWORDS = ("한국어", "블러", "가사", "발음", "해석", "번역", "자막")
_LYRICS_BARE_NOISE_TOKENS = frozenset({
    "mv", "pv", "official", "audio", "4k", "hd", "fhd", "uhd", "8k", "full",
    "lyrics", "lyric", "cover", "live",
})


def _lyrics_strip_trailing_noise_tokens(text: Any) -> str:
    """`레루리리 한국어 블러 MV` → `레루리리` — 끝에 붙은 유튜브 잡음 낱말을 반복해서 걷어 낸다."""
    value = _LYRICS_SPACE_RE.sub(" ", str(text or "")).strip()
    while value:
        updated = _LYRICS_TRAILING_NOISE_TOKEN_RE.sub("", value).strip()
        if updated == value:
            break
        value = updated
    return value


def _lyrics_strip_all_brackets(text: str) -> str:
    pieces: List[str] = []
    last = 0
    for start, end, _inner in _lyrics_top_level_brackets(text):
        pieces.append(text[last:start])
        pieces.append(" ")
        last = end
    pieces.append(text[last:])
    return "".join(pieces)


def _lyrics_side_has_bare_youtube_noise(text: Any) -> bool:
    """괄호 밖에 붙은 유튜브 잡음 태그(한국어 · 블러 · MV …)가 있는지 — 괄호 속 (가사/Lyrics) 는 제외한다."""
    lowered = _LYRICS_SPACE_RE.sub(" ", _lyrics_strip_all_brackets(str(text or ""))).strip().lower()
    if not lowered:
        return False
    if any(keyword in lowered for keyword in _LYRICS_BARE_NOISE_KEYWORDS):
        return True
    tokens = [token for token in _LYRICS_TOKEN_SPLIT_RE.split(lowered) if token]
    return any(token in _LYRICS_BARE_NOISE_TOKENS for token in tokens)


def _lyrics_artist_song_is_swapped(left: Any, right: Any) -> bool:
    """`아티스트 - 곡명` 처럼 보이지만 실제로는 `곡명(원제) - 업로더·번역 태그` 로 뒤집힌 제목인지 판별한다.

    - 왼쪽에 일본어 원제(가나·한자)가 들어 있으면 (예: `신의 뜻대로 (神のまにまに) - 레루리리 …`) 왼쪽이 곡명이다
    - 오른쪽 괄호 밖에 유튜브 잡음 태그(한국어 · 블러 · 가사 · MV …)가 붙어 있으면 오른쪽은 아티스트가 아니다
    """
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text or not right_text:
        return False
    if _lyrics_has_japanese(left_text):
        return True
    return _lyrics_side_has_bare_youtube_noise(right_text)


def build_lyrics_query_candidates(title: Any, artist: Any = "") -> List[Tuple[str, str]]:
    """Bot UI 15.5/16.3/16.4: 제목에서 원곡 제목·작곡가를 꺼내 가사 검색 후보를 우선순위대로 만든다.

    예: `출항 (抜錨(발묘) / 나나호시 관현악단 ナナホシ管弦楽団) | 아카네 리제(Akane Lize) 【COVER】`
        → [("抜錨", "ナナホシ管弦楽団"), (정리본), ("Akane Lize", ""), ("출항", "")]
    예: `(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린`
        → [("神のまにまに", "れるりり"), (정리본), ("신의 뜻대로", "")]
    1) Bot UI 16.3: 괄호 속에 일본어 원곡(가나·한자)이 있는 (원곡명, 원곡가수) 쌍 — 커버·번역 제목보다 최우선
    2) 기존 정리된 (곡명, 아티스트) 후보
    3) 그 밖의 괄호 속 (원곡명 | 작곡가) · (원곡명 - 작곡가) · (원곡명 / 작곡가) 쌍 · 원곡명
    4) `/` 와 `(` 앞의 메인 제목 (한국어 번역 제목: 출항)
    Bot UI 16.4: `아티스트 - 곡명` 형태면 아티스트 이름(ILLIT · 아일릿)을 곡명 후보로 절대 내보내지 않고
    `(곡명, 아티스트)` · `(곡명, 아티스트 별칭)` · `(곡명, 업로더)` · `(곡명, '')` 만 낸다.
    """
    candidates: List[Tuple[str, str]] = []
    seen: Set[Tuple[str, str]] = set()

    def _add(raw_title: Any, raw_artist: Any) -> None:
        track = _LYRICS_SPACE_RE.sub(" ", str(raw_title or "")).strip().strip(" -–—:|·/")
        name = _LYRICS_SPACE_RE.sub(" ", str(raw_artist or "")).strip().strip(" -–—:|·/")
        if not track:
            return
        track = track[:LYRICS_MAX_QUERY_LENGTH]
        name = name[:LYRICS_MAX_QUERY_LENGTH]
        key = (track.lower(), name.lower())
        if key in seen:
            return
        seen.add(key)
        candidates.append((track, name))

    jp_originals: List[Tuple[str, str]] = []
    paren_entries: List[Tuple[str, str]] = []
    cleaned = clean_youtube_title(title)
    # Bot UI 16.4: 최상위 `아티스트 - 곡명` 구분 — 괄호 안 `Song - Composer` 는 여기 해당하지 않는다
    artist_song_split = _lyrics_split_artist_song(cleaned) if cleaned else None
    artist_song_form = artist_song_split is not None
    artist_part_text, song_part_text = artist_song_split if artist_song_split else ("", "")
    artist_part_norm = _lyrics_title_norm(artist_part_text) if artist_song_form else ""
    # Bot UI 16.6: 왼쪽에 일본어 원제가 있거나 오른쪽에 잡음 태그가 붙은 뒤집힌 `곡명 - 업로더` 제목
    swapped_form = bool(
        artist_song_form and _lyrics_artist_song_is_swapped(artist_part_text, song_part_text)
    )

    if swapped_form:
        swapped_song_text = artist_part_text
        swapped_artist_text = _lyrics_strip_trailing_noise_tokens(
            _strip_lyrics_edge_decor(song_part_text)
        )
        swapped_jp: List[Tuple[str, str]] = []
        swapped_paren: List[Tuple[str, str]] = []
        for inner in _lyrics_parenthetical_texts(swapped_song_text):
            pair_parts = _LYRICS_PAREN_PAIR_SPLIT_RE.split(inner, maxsplit=1)
            if len(pair_parts) == 2:
                pair_title, pair_artist = pair_parts[0].strip(), pair_parts[1].strip()
                if pair_title and pair_artist and (_lyrics_has_japanese(pair_title) or _lyrics_has_japanese(pair_artist)):
                    swapped_jp.append((
                        _lyrics_original_title_form(pair_title) or pair_title,
                        _lyrics_original_artist_form(pair_artist) or pair_artist,
                    ))
                elif pair_title:
                    swapped_paren.append((pair_title, pair_artist))
            else:
                orig_title = _lyrics_original_title_form(inner)
                if orig_title and _lyrics_has_japanese(orig_title):
                    swapped_jp.append((orig_title, ""))
                elif orig_title:
                    swapped_paren.append((orig_title, ""))
        swapped_main_title = _lyrics_original_title_form(swapped_song_text) or swapped_song_text
        # Bot UI 16.6: 神のまにまに 같은 일본어 원제를 Candidate #0 으로 올린다
        for jp_title, jp_artist in swapped_jp:
            if swapped_artist_text:
                _add(jp_title, swapped_artist_text)
            if jp_artist:
                _add(jp_title, jp_artist)
            _add(jp_title, "")
        if swapped_main_title:
            if swapped_artist_text:
                _add(swapped_main_title, swapped_artist_text)
            _add(swapped_main_title, "")
        for paren_title, paren_artist in swapped_paren:
            if swapped_artist_text:
                _add(paren_title, swapped_artist_text)
            _add(paren_title, paren_artist)

    def _is_artist_name_only(text: Any) -> bool:
        """이 텍스트가 `아티스트 - 곡명` 의 아티스트 부분(그 괄호 속 별칭 포함)뿐인지."""
        if not artist_song_form or not artist_part_norm:
            return False
        norm = _lyrics_title_norm(text)
        if not norm:
            return False
        return norm in artist_part_norm or artist_part_norm in norm

    if cleaned:
        # `아티스트 - 곡명` 이면 곡명 쪽 괄호만 본다 — 아티스트 이름 괄호(예: `아일릿(ILLIT)`)는 후보로 쓰지 않는다
        paren_source = song_part_text if artist_song_form else cleaned
        for inner in _lyrics_parenthetical_texts(paren_source):
            parts = _LYRICS_PAREN_PAIR_SPLIT_RE.split(inner, maxsplit=1)
            if len(parts) == 2:
                pair_title, pair_artist = parts[0].strip(), parts[1].strip()
                if pair_title and pair_artist and len(pair_title) + len(pair_artist) >= 2:
                    orig_title = _lyrics_original_title_form(pair_title)
                    orig_artist = _lyrics_original_artist_form(pair_artist)
                    if orig_title and orig_artist and (_lyrics_has_japanese(orig_title) or _lyrics_has_japanese(orig_artist)):
                        jp_originals.append((orig_title, orig_artist))
                    else:
                        paren_entries.append((pair_title, pair_artist))
                    continue
            orig_title = _lyrics_original_title_form(inner)
            if orig_title and _lyrics_has_japanese(orig_title):
                jp_originals.append((orig_title, ""))
            else:
                paren_entries.append((inner, ""))

    # Bot UI 16.3: 괄호 속 일본어 원곡(抜錨 · ナナホシ管弦楽団)을 현지화된 커버 제목(출항 · 아카네 리제)보다 먼저 검색한다
    for pair_title, pair_artist in jp_originals:
        _add(pair_title, pair_artist)

    primary_title, primary_artist = parse_lyrics_query(title, artist)
    _add(primary_title, primary_artist)

    if artist_song_form:
        # Bot UI 16.4: `아티스트 - 곡명` 이면 곡명(song)만 곡명 자리에 둔 후보만 낸다 —
        # `(곡명, 아티스트)` · `(곡명, 아티스트 별칭)` · `(곡명, 업로더)` · `(곡명, '')` 순서
        song_title = _strip_lyrics_edge_decor(_LYRICS_FEAT_RE.sub("", song_part_text).strip())
        song_title = _lyrics_strip_trailing_noise_tokens(song_title) or song_title
        raw_artist_part = artist_part_text.strip()
        artist_aliases: List[str] = []
        outer_artist = _LYRICS_SPACE_RE.sub(" ", _LYRICS_BRACKET_RE.sub(" ", raw_artist_part)).strip()
        outer_artist = _lyrics_strip_trailing_noise_tokens(outer_artist) or outer_artist
        if outer_artist:
            artist_aliases.append(outer_artist)
        for inner in re.findall(r"[\[\(\{【]([^\[\]\(\)\{\}【】]*)[\]\)\}】]", raw_artist_part):
            alias = _LYRICS_SPACE_RE.sub(" ", inner).strip()
            if alias and alias not in artist_aliases:
                artist_aliases.append(alias)
        for alias in artist_aliases:
            _add(song_title, alias)
        uploader_artist = clean_lyrics_artist(artist)
        if uploader_artist:
            _add(song_title, uploader_artist)
        # 아티스트 없는 제목-only 후보는 마지막 수단 — 다른 가수의 같은 제목 곡을 막기 위해
        # 호출부가 ±6초 이내로 길이가 맞는 싱크만 받아들인다
        _add(song_title, "")
        # 곡명 괄호 안 다른 원곡명 후보(예: 커버 제목 괄호)는 그대로 남긴다
        for pair_title, pair_artist in paren_entries:
            _add(pair_title, pair_artist)
        return candidates

    for pair_title, pair_artist in paren_entries:
        _add(pair_title, pair_artist)

    if cleaned:
        # `아티스트 - 곡명` 형태는 이미 정리본 후보가 처리하므로 메인 제목 후보를 따로 만들지 않는다
        main = _LYRICS_MAIN_SPLIT_RE.split(cleaned, maxsplit=1)[0]
        main = _strip_lyrics_edge_decor(_LYRICS_EDGE_JUNK_RE.sub("", main.strip()))
        if len(main) >= 2 and not _LYRICS_TITLE_SPLIT_RE.search(main):
            _add(main, "")
    return candidates


def parse_lrc(lrc_text: Any) -> List[Dict[str, Any]]:
    """LRC 가사 문자열을 `[{ "time": 83.45, "text": "hello" }]` 목록으로 바꾼다.

    `[01:23.45] hello` · `[01:23.456]` · `[01:23]` · 한 줄에 여러 타임스탬프가 붙은 줄을 모두 읽고,
    `[ar:...]` 같은 메타 태그와 `<01:23.45>` 단어 타임 태그, 빈 줄은 건너뛴다.
    """
    if not isinstance(lrc_text, str) or not lrc_text:
        return []
    offset_seconds = 0.0
    entries: List[Tuple[float, int, str]] = []
    order = 0
    for raw_line in lrc_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.replace("\ufeff", "").strip()
        if not line:
            continue
        stamps = list(_LRC_TIME_TAG_RE.finditer(line))
        if not stamps:
            meta = _LRC_META_TAG_RE.match(line)
            if meta and meta.group(1).lower() == "offset":
                try:
                    offset_seconds = float(meta.group(2).strip()) / 1000.0
                except (TypeError, ValueError):
                    pass
            continue
        text = line[stamps[-1].end():]
        text = _LRC_WORD_TAG_RE.sub("", text).strip()
        if not text:
            continue
        for match in stamps:
            minutes = int(match.group(1))
            seconds = int(match.group(2))
            frac_raw = match.group(3) or ""
            if len(frac_raw) == 1:
                fraction = int(frac_raw) / 10.0
            elif len(frac_raw) == 2:
                fraction = int(frac_raw) / 100.0
            elif len(frac_raw) == 3:
                fraction = int(frac_raw) / 1000.0
            else:
                fraction = 0.0
            stamp = minutes * 60 + seconds + fraction + offset_seconds
            if stamp < 0:
                stamp = 0.0
            entries.append((round(stamp, 3), order, text))
            order += 1
    entries.sort(key=lambda item: (item[0], item[1]))
    return [{"time": item[0], "text": item[2]} for item in entries]


def _copy_lyrics_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    copied = dict(payload)
    copied["lines"] = [dict(line) for line in payload.get("lines", [])]
    return copied


class LyricsCache:
    """Bot UI 14.5: 싱크 가사 메모리 캐시 — 최대 60개 LRU · 긍정/부정 TTL."""

    def __init__(self, max_entries: int = LYRICS_CACHE_MAX_ENTRIES):
        self.max_entries = max(1, int(max_entries))
        self._entries: "OrderedDict[str, Tuple[float, float, Dict[str, Any]]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            stored_at, ttl, payload = item
            current = time.time() if now is None else now
            if current - stored_at >= ttl:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return _copy_lyrics_payload(payload)

    def put(
        self, key: str, payload: Dict[str, Any], ttl: float, now: Optional[float] = None
    ) -> None:
        with self._lock:
            current = time.time() if now is None else now
            self._entries[key] = (current, float(ttl), _copy_lyrics_payload(payload))
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_LYRICS_CACHE = LyricsCache()

# Bot UI 16.6: YouTube 수동 자막(CC) 가사 캐시 — 영상 ID별 최대 40개 LRU · 찾음 6시간 · 없음 30분
_YT_CC_CACHE = LyricsCache(max_entries=YT_CC_CACHE_MAX_ENTRIES)


def clear_lyrics_cache() -> None:
    """테스트·재시작용 — 메모리 가사 캐시를 비운다."""
    _LYRICS_CACHE.clear()
    _LYRICS_ALT_CACHE.clear()
    _YT_CC_CACHE.clear()


def clear_youtube_cc_cache() -> None:
    """테스트·재시작용 — YouTube 수동 자막 가사 캐시를 비운다."""
    _YT_CC_CACHE.clear()


def youtube_cc_cache_size() -> int:
    return len(_YT_CC_CACHE)


def lyrics_cache_size() -> int:
    return len(_LYRICS_CACHE)


def _empty_lyrics_result(source: str = "lrclib") -> Dict[str, Any]:
    return {
        "ok": True,
        "found": False,
        "synced": False,
        "lines": [],
        "plain": "",
        "source": source,
    }


def coerce_lyrics_duration(value: Any) -> Optional[float]:
    """가사 길이(초)를 0보다 큰 유한한 숫자로 보정한다. 잘못된 값은 None."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def lyrics_cache_key(track_name: str, artist_name: str, duration: Optional[float]) -> str:
    duration_key = str(int(round(duration))) if duration and duration > 0 else "0"
    return "|".join((track_name.strip().lower(), artist_name.strip().lower(), duration_key))


def lyrics_lookup_cache_key(
    track_name: str, artist_name: str, duration: Optional[float], video_id: Any = None
) -> str:
    """Bot UI 17.3: 가사 조회 캐시 키 — 1단계(원문)와 2단계(translate=1 번역)가 **똑같은 키**를 쓰도록 한 곳에서 만든다.

    두 요청이 같은 키를 공유해야 translate=1 이 Phase 1 이 돌려준 바로 그 줄들만 번역한다
    (다시 Piped·yt-dlp·NetEase 를 경쟁시켜 다른 출처로 엇갈리는 일이 없다).
    """
    vid = extract_youtube_video_id(video_id)
    return lyrics_cache_key(track_name, artist_name, duration) + (("|yt:" + vid) if vid else "")


def _lyrics_artist_matches(expected: str, actual: str) -> bool:
    if not expected or not actual:
        return True
    left = clean_lyrics_artist(expected).lower()
    right = clean_lyrics_artist(actual).lower()
    if not left or not right:
        return True
    if left in right or right in left:
        return True
    left_tokens = {token for token in _LYRICS_TOKEN_SPLIT_RE.split(left) if token}
    right_tokens = {token for token in _LYRICS_TOKEN_SPLIT_RE.split(right) if token}
    return bool(left_tokens & right_tokens)


def lyrics_duration_diff_tier(recorded_duration: Any, target_duration: Any) -> Optional[int]:
    """Bot UI 16.1: 가사 후보 길이와 재생 곡 길이의 차이를 0~4 단계로 돌려준다 (작을수록 좋다).

    0 = ±2.5초 이내 · 1 = ±6초 이내(최우선) · 2 = ±15초 이내 · 3 = ±25초 이내 ·
    4 = 25초 초과(다른 근접 후보가 없을 때만 쓰는 마지막 수단). 길이를 모르는 후보는 None.
    """
    candidate = coerce_lyrics_duration(recorded_duration)
    target = coerce_lyrics_duration(target_duration)
    if not candidate or not target:
        return None
    diff = abs(candidate - target)
    if diff <= LYRICS_DURATION_TOLERANCE_SECONDS:
        return 0
    if diff <= LYRICS_DURATION_STRONG_DIFF_SECONDS:
        return 1
    if diff <= LYRICS_DURATION_MAX_DIFF_SECONDS:
        return 2
    if diff <= LYRICS_DURATION_FAR_DIFF_SECONDS:
        return 3
    return 4


def lyrics_duration_rank_key(result: Dict[str, Any], target_duration: Optional[float]) -> int:
    """가사 결과의 길이 근접 순위 (작을수록 좋다) — 길이를 모르면 중간(2)으로 본다."""
    tier = lyrics_duration_diff_tier(result.get("duration"), target_duration)
    return 2 if tier is None else tier


def _score_lyrics_record(
    record: Dict[str, Any], duration: Optional[float], artist_name: str = "", title_name: str = ""
) -> Optional[float]:
    synced_raw = record.get("syncedLyrics")
    plain_raw = record.get("plainLyrics")
    has_synced = isinstance(synced_raw, str) and bool(synced_raw.strip())
    has_plain = isinstance(plain_raw, str) and bool(plain_raw.strip())
    if not has_synced and not has_plain:
        return None
    if title_name:
        # Bot UI 16.3: LRCLIB 결과도 제목이 겹치지 않으면 다른 곡으로 보고 거절한다
        record_title = record.get("trackName") or record.get("track_name") or record.get("name") or ""
        if not isinstance(record_title, str) or not _lyrics_title_similarity_ok(title_name, [record_title]):
            return None
    if artist_name:
        record_artist = record.get("artistName") or record.get("artist_name") or ""
        if isinstance(record_artist, str) and record_artist.strip():
            if not _lyrics_artist_matches(artist_name, record_artist):
                return None
    score = 100.0 if has_synced else 0.0
    tier = lyrics_duration_diff_tier(record.get("duration"), duration)
    if tier == 0:
        score += 60.0
    elif tier == 1:
        score += 45.0
    elif tier == 2:
        score += 12.0
    elif tier == 3:
        score -= 12.0
    elif tier == 4:
        score -= 150.0
    if record.get("instrumental"):
        score -= 80.0
    # Bot UI 16.3: `翻唱`(팬 커버 업로드) 크레딧이 있는 가사는 원곡·공식 가사가 있으면 뒤로 밀린다
    cover_text = " ".join(str(record.get(key) or "") for key in ("syncedLyrics", "plainLyrics"))
    if _lyrics_text_has_fan_cover_credit(cover_text):
        score -= 200.0
    return score


def pick_best_lyrics_record(
    records: Any, duration: Optional[float] = None, artist_name: str = "", title_name: str = ""
) -> Optional[Dict[str, Any]]:
    """LRCLIB 검색 결과 목록에서 가장 잘 맞는 레코드 하나를 고른다 (제목 겹침 · 싱크 > 일반 · 길이 근접)."""
    if not isinstance(records, list):
        return None
    best: Optional[Dict[str, Any]] = None
    best_score: Optional[float] = None
    for record in records:
        if not isinstance(record, dict):
            continue
        score = _score_lyrics_record(record, duration, artist_name, title_name)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best = record
            best_score = score
    return best


def _build_lyrics_payload(record: Any) -> Dict[str, Any]:
    if not isinstance(record, dict):
        return _empty_lyrics_result()
    synced_raw = record.get("syncedLyrics")
    raw_lines = parse_lrc(synced_raw) if isinstance(synced_raw, str) else []
    has_cover_credit = _lyrics_text_has_fan_cover_credit(synced_raw) or any(
        _lyrics_text_has_fan_cover_credit(line.get("text")) for line in raw_lines
    )
    lines = _filter_external_credit_lines(raw_lines)
    plain_raw = record.get("plainLyrics")
    plain = _filter_plain_credit_lines(plain_raw) if isinstance(plain_raw, str) else ""
    if not plain and lines:
        plain = "\n".join(line["text"] for line in lines)
    if not lines and not plain:
        return _empty_lyrics_result()
    payload = {
        "ok": True,
        "found": True,
        "synced": bool(lines),
        "lines": lines,
        "plain": plain,
        "source": "lrclib",
        "duration": coerce_lyrics_duration(record.get("duration")),
    }
    if has_cover_credit:
        payload["fan_cover"] = True
    return payload


async def _lyrics_http_get_json(
    url: str, params: Optional[Dict[str, Any]], headers: Dict[str, str]
) -> Any:
    """가사 소스 공통 GET JSON — 4초 타임아웃 · 404·네트워크 오류는 None (예외 안 던짐)."""
    timeout = aiohttp.ClientTimeout(total=LYRICS_TIMEOUT_SECONDS)
    merged_headers = {"Accept": "application/json", "User-Agent": LYRICS_USER_AGENT}
    if headers:
        merged_headers.update(headers)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params=params, headers=merged_headers) as response:
                if response.status != 200:
                    # 404 는 "그 곡이 없음" — 그 밖의 5xx·429·403 등은 일시 장애로 센다
                    if response.status != 404:
                        _note_lyrics_http_failure()
                    return None
                try:
                    return await response.json(content_type=None)
                except Exception:
                    _note_lyrics_http_failure()
                    return None
    except asyncio.CancelledError:
        raise
    except Exception:
        _note_lyrics_http_failure()
        logger.debug("가사 요청 실패(무시): %s", url, exc_info=True)
        return None


# Bot UI 17.0: 가사 서버의 일시적 실패(타임아웃·5xx·429) 횟수 — "찾지 못함" 결과를 음성 캐시하지 않을 판단에 쓴다.
_LYRICS_HTTP_FAILURES = 0


def _note_lyrics_http_failure() -> None:
    global _LYRICS_HTTP_FAILURES
    _LYRICS_HTTP_FAILURES += 1


async def _lrclib_get_json(url: str, params: Dict[str, Any]) -> Any:
    """LRCLIB 에 GET 요청을 보내고 JSON 을 돌려준다. 404·타임아웃·네트워크 오류는 None."""
    return await _lyrics_http_get_json(url, params, {})


async def _netease_get_json(url: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """NetEase Cloud Music (music.163.com) 공개 JSON — User-Agent·Referer 헤더 포함."""
    return await _lyrics_http_get_json(url, params, LYRICS_NETEASE_HEADERS)


async def _qq_get_json(url: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """QQ Music (y.qq.com) 공개 JSON — User-Agent·Referer 헤더 포함."""
    return await _lyrics_http_get_json(url, params, LYRICS_QQ_HEADERS)


async def _lookup_lyrics(
    track_name: str, artist_name: str, duration: Optional[float]
) -> Dict[str, Any]:
    """`/api/get` 정확 매칭 → `/api/search` 폴백 순서로 LRCLIB 에서 가사를 찾는다.

    Bot UI 16.1: 길이(duration)가 ±6초 이내로 맞는 싱크 후보가 나오면 바로 돌려주고,
    그보다 먼 후보는 보관해 두었다가 아래 검색 목록에서 더 가까운 후보를 찾는다(25초 초과는 마지막 수단).
    """
    best_payload: Optional[Dict[str, Any]] = None
    best_rank: Optional[Tuple[int, int]] = None

    def _consider(payload: Dict[str, Any]) -> bool:
        nonlocal best_payload, best_rank
        if not payload.get("found"):
            return False
        rank = _lyrics_result_priority(payload, duration)
        if best_payload is None or best_rank is None or rank < best_rank:
            best_payload = payload
            best_rank = rank
        # Bot UI 16.3: ±6초 이내(순위 0~1)로 확실히 맞고 `翻唱` 팬 커버가 아니면 바로 사용한다
        return best_rank is not None and best_rank[0] == 0 and best_rank[1] <= 1

    if artist_name:
        params: Dict[str, Any] = {"track_name": track_name, "artist_name": artist_name}
        if duration:
            params["duration"] = int(round(duration))
        record = await _lrclib_get_json(LYRICS_API_GET_URL, params)
        if isinstance(record, dict):
            if _consider(_build_lyrics_payload(record)):
                return best_payload
        records = await _lrclib_get_json(
            LYRICS_API_SEARCH_URL, {"track_name": track_name, "artist_name": artist_name}
        )
        if isinstance(records, list):
            best = pick_best_lyrics_record(records, duration, artist_name, track_name)
            if best is not None and _consider(_build_lyrics_payload(best)):
                return best_payload
    records = await _lrclib_get_json(LYRICS_API_SEARCH_URL, {"track_name": track_name})
    if isinstance(records, list):
        best = pick_best_lyrics_record(records, duration, artist_name, track_name)
        if best is not None and _consider(_build_lyrics_payload(best)):
            return best_payload
    query = (artist_name + " " + track_name).strip()
    if artist_name and query and query != track_name:
        records = await _lrclib_get_json(LYRICS_API_SEARCH_URL, {"q": query})
        if isinstance(records, list):
            best = pick_best_lyrics_record(records, duration, artist_name, track_name)
            if best is not None and _consider(_build_lyrics_payload(best)):
                return best_payload
    return best_payload if best_payload is not None else _empty_lyrics_result()


# ---------------------------------------------------------------------------
# Bot UI 15.0: 한국 신곡 가사 멀티소스 폴백 — NetEase Cloud Music · QQ Music (무료 · API 키 없음)
# ---------------------------------------------------------------------------
# Bot UI 16.3: 팬 업로드 커버 LRC 머리의 메타 크레딧 (예: `翻唱：阿七` · `图源：LIN QINYI` · `作词 : …` · `LRC : …`)
_LYRICS_CREDIT_LINE_RE = re.compile(
    r"^(?:翻唱|原唱|图源|詞曲|词曲|字幕|翻译|翻譯|LRC|制作|制作人|作词|作曲|编曲|词|曲|混音|录音|母带|吉他|贝斯|鼓|键盘|钢琴|和声|伴唱|人声|"
    r"background vocals|bass|drum|drums|percussion|guitar|piano|keyboard|synthesizer|"
    r"producer|composed by|arranged by|written by|lyrics by|mixed by|mastered by|recorded by|"
    r"vocals|chorus|strings|brass|composer|arranger|mixing|mastering|recorded|engineer|"
    r"작사|작곡|편곡|믹싱|마스터링)\s*[:：]",
    re.IGNORECASE,
)
# Bot UI 16.3: `翻唱`(커버 업로드) 표시 — 원곡·공식 가사가 있으면 이 후보를 뒤로 민다
_LYRICS_FAN_COVER_RE = re.compile(r"翻唱")


def _lyrics_text_has_fan_cover_credit(text: Any) -> bool:
    """가사 텍스트(또는 LRC 원문)에 `翻唱` 커버 크레딧이 있는지."""
    return bool(_LYRICS_FAN_COVER_RE.search(str(text or "")))


def _lyrics_payload_has_cover_credit(payload: Any) -> bool:
    """Bot UI 16.3: 팬 커버 업로드 가사인지 — `fan_cover` 플래그 또는 남은 `翻唱` 글자로 판단."""
    if not isinstance(payload, dict):
        return False
    if payload.get("fan_cover"):
        return True
    if _lyrics_text_has_fan_cover_credit(payload.get("plain")):
        return True
    for line in payload.get("lines") or []:
        if isinstance(line, dict) and _lyrics_text_has_fan_cover_credit(line.get("text")):
            return True
    return False


def _lyrics_result_priority(payload: Dict[str, Any], duration: Optional[float]) -> Tuple[int, int]:
    """Bot UI 16.3: 가사 후보 우선순위 (작을수록 좋다) — 팬 커버(翻唱) 여부 → 재생 길이 근접 순위."""
    return (1 if _lyrics_payload_has_cover_credit(payload) else 0, lyrics_duration_rank_key(payload, duration))



def _lyrics_text_tokens(text: str) -> Set[str]:
    cleaned = clean_youtube_title(text).lower()
    return {token for token in _LYRICS_TOKEN_SPLIT_RE.split(cleaned) if token}


# Bot UI 16.3: 제목 유사도 — 일문·중국어·한글까지 포함하는 토큰/2-그램으로 다른 곡(“Cherish (My Love)” 등)을 거절한다
_LYRICS_TITLE_TOKEN_RE = re.compile(r"[0-9a-z가-힣\u3040-\u30ff\u4e00-\u9fff]+")
_LYRICS_TITLE_STRIP_RE = re.compile(r"[^0-9a-z가-힣\u3040-\u30ff\u4e00-\u9fff]+")
_LYRICS_TITLE_MIN_OVERLAP = 0.5


def _lyrics_title_norm(text: Any) -> str:
    """제목 정규화 — 괄호 잡음 태그 제거 · 소문자 · 영숫자·한글·가나·한자만 남긴다."""
    cleaned = clean_youtube_title(text).lower()
    return _LYRICS_TITLE_STRIP_RE.sub("", cleaned)


def _lyrics_title_bigrams(text: str) -> Set[str]:
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _lyrics_title_overlap_score(expected: Any, candidate: Any) -> float:
    """정규화된 두 곡명의 겹침 점수(0~1) — 부분 문자열 · 공유 토큰 · 글자 2-그램 비율."""
    exp = _lyrics_title_norm(expected)
    cand = _lyrics_title_norm(candidate)
    if not exp or not cand:
        return 0.0
    if exp in cand or cand in exp:
        return 1.0
    exp_tokens = {t for t in _LYRICS_TITLE_TOKEN_RE.findall(clean_youtube_title(expected).lower()) if len(t) >= 2}
    cand_tokens = {t for t in _LYRICS_TITLE_TOKEN_RE.findall(clean_youtube_title(candidate).lower()) if len(t) >= 2}
    if exp_tokens & cand_tokens:
        return 1.0
    exp_bg = _lyrics_title_bigrams(exp)
    cand_bg = _lyrics_title_bigrams(cand)
    if not exp_bg or not cand_bg:
        return 1.0 if exp == cand else 0.0
    inter = len(exp_bg & cand_bg)
    if inter <= 0:
        return 0.0
    return inter / min(len(exp_bg), len(cand_bg))


def _lyrics_title_similarity_ok(expected: Any, candidates: Sequence[Any]) -> bool:
    """검색어 곡명과 후보 곡명 중 하나라도 충분히 겹치면 True — 겹침 0이면 다른 곡으로 보고 거절한다."""
    expected_norm = _lyrics_title_norm(expected)
    if not expected_norm:
        return True
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        if _lyrics_title_overlap_score(expected, candidate) >= _LYRICS_TITLE_MIN_OVERLAP:
            return True
    return False


def _lyrics_title_matches(expected: str, candidates: Sequence[Any]) -> bool:
    """검색어 곡명과 후보 곡명(이름·별칭)을 토큰 포함 관계로 꼼꼼히 비교한다."""
    expected_clean = clean_youtube_title(expected).lower()
    if not expected_clean:
        return True
    expected_tokens = _lyrics_text_tokens(expected_clean)
    if not expected_tokens:
        return True
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        candidate_clean = clean_youtube_title(candidate).lower()
        if not candidate_clean:
            continue
        if expected_clean in candidate_clean or candidate_clean in expected_clean:
            return True
        candidate_tokens = _lyrics_text_tokens(candidate_clean)
        if not candidate_tokens:
            continue
        if candidate_tokens <= expected_tokens or expected_tokens <= candidate_tokens:
            return True
        if expected_tokens & candidate_tokens:
            return True
    return False


def _filter_external_credit_lines(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """LRC 앞부분의 작사·작곡·편곡·세션·팬커버(`翻唱`·`图源`) 크레딧 줄을 걷어낸다."""
    filtered: List[Dict[str, Any]] = []
    for line in lines:
        text = str(line.get("text") or "").strip()
        if text and _LYRICS_CREDIT_LINE_RE.match(text):
            continue
        filtered.append(line)
    return filtered


def _filter_plain_credit_lines(plain: str) -> str:
    """일반 가사(plain)에서도 크레딧 줄을 걷어낸다."""
    if not plain:
        return ""
    kept = [ln for ln in str(plain).split("\n") if not _LYRICS_CREDIT_LINE_RE.match(ln.strip())]
    return "\n".join(kept).strip()



# Bot UI 17.3: NetEase · QQ 가 연주곡(가사 없음)에 넣는 한 줄짜리 안내 문구 — 가사로 쓰지 않는다
_LYRICS_INSTRUMENTAL_PLACEHOLDER_RE = re.compile(
    r"^\s*(?:纯音乐(?:\s*[，,。.、\s]\s*请?欣赏?)?|純音樂(?:\s*[，,。.、\s]\s*請?欣賞?)?|"
    r"此歌曲为?没有填词的?纯音乐.*|没有填词|沒有填詞|暂无歌词|instrumental(?:\s*music)?|"
    r"this\s+(?:song|track)\s+is\s+(?:an?\s+)?instrumental|♪+|\.\.\.)\s*$",
    re.IGNORECASE,
)


def _is_instrumental_placeholder_lyrics(lines: Any = None, plain: Any = "") -> bool:
    """Bot UI 17.3: 한 줄짜리 '纯音乐，请欣赏' · '没有填词' · 'instrumental' 같은 연주곡 안내 문구뿐인지."""
    texts: List[str] = []
    if isinstance(lines, (list, tuple)):
        for line in lines:
            if isinstance(line, dict):
                text = str(line.get("text") or "").strip()
            elif isinstance(line, str):
                text = line.strip()
            else:
                text = ""
            if text:
                texts.append(text)
    if not texts and plain:
        texts = [ln.strip() for ln in str(plain).split("\n") if ln.strip()]
    if len(texts) != 1:
        return False
    return bool(_LYRICS_INSTRUMENTAL_PLACEHOLDER_RE.match(texts[0]))


def _build_external_lyrics_payload(lyric_raw: Any, source: str, matched_duration: Any = None) -> Dict[str, Any]:
    """LRC 문자열(또는 dict.lrc.lyric)을 공통 `{ok, found, synced, lines, plain, source}` 로 바꾼다.

    Bot UI 17.3: NetEase · QQ 가 연주곡에 넣는 한 줄짜리 안내 문구(`纯音乐，请欣赏` · `没有填词` · `instrumental`)뿐이면
    가사가 없는 곡(`found: False`, `instrumental: True`)으로 돌려준다 — 중국어 안내 문구를 번역해 보여 주지 않는다.
    """
    lrc_text = ""
    if isinstance(lyric_raw, str):
        lrc_text = lyric_raw
    elif isinstance(lyric_raw, dict):
        lrc = lyric_raw.get("lrc")
        if isinstance(lrc, dict) and isinstance(lrc.get("lyric"), str):
            lrc_text = lrc.get("lyric") or ""
        elif isinstance(lrc, str):
            lrc_text = lrc
        elif isinstance(lyric_raw.get("lyric"), str):
            lrc_text = lyric_raw.get("lyric") or ""
    if not lrc_text or not lrc_text.strip():
        return _empty_lyrics_result(source)
    raw_lines = parse_lrc(lrc_text)
    has_cover_credit = any(_lyrics_text_has_fan_cover_credit(line.get("text")) for line in raw_lines)
    lines = _filter_external_credit_lines(raw_lines)
    plain = _filter_plain_credit_lines("\n".join(line["text"] for line in lines).strip()) if lines else ""
    if not lines and not plain:
        return _empty_lyrics_result(source)
    if _is_instrumental_placeholder_lyrics(lines, plain):
        payload = _empty_lyrics_result(source)
        payload["instrumental"] = True
        return payload
    payload = {
        "ok": True,
        "found": True,
        "synced": bool(lines),
        "lines": lines,
        "plain": plain,
        "source": source,
        "duration": coerce_lyrics_duration(matched_duration),
    }
    if has_cover_credit:
        payload["fan_cover"] = True
    return payload


def _netease_song_title_names(song: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for key in ("name", "alias", "transNames", "trans"):
        val = song.get(key)
        if isinstance(val, str) and val.strip():
            names.append(val.strip())
        elif isinstance(val, (list, tuple)):
            names.extend(str(item).strip() for item in val if isinstance(item, str) and item.strip())
    return names


def _netease_song_artist_names(song: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for key in ("ar", "artists"):
        for artist in song.get(key) or []:
            if not isinstance(artist, dict):
                continue
            for field in ("name", "alias"):
                val = artist.get(field)
                if isinstance(val, str) and val.strip():
                    names.append(val.strip())
                elif isinstance(val, (list, tuple)):
                    names.extend(str(item).strip() for item in val if isinstance(item, str) and item.strip())
            tns = artist.get("tns")
            if isinstance(tns, str) and tns.strip():
                names.append(tns.strip())
            elif isinstance(tns, (list, tuple)):
                names.extend(str(item).strip() for item in tns if isinstance(item, str) and item.strip())
    return names


def _netease_song_duration(song: Dict[str, Any]) -> Optional[float]:
    for key in ("dt", "duration", "interval"):
        raw = song.get(key)
        if raw is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0:
            continue
        return value / 1000.0 if value > 1000.0 else value
    return None


def _score_netease_song(
    song: Dict[str, Any], title: str, artist: str, duration: Optional[float], rank: int = 0
) -> Optional[float]:
    if not isinstance(song, dict) or not song.get("id"):
        return None
    title_names = _netease_song_title_names(song)
    if not title_names:
        return None
    album = song.get("album") if isinstance(song.get("album"), dict) else {}
    if _lyrics_is_instrumental_text(*title_names, album.get("name") if album else ""):
        return None
    song_dur = _netease_song_duration(song)
    dur_diff = abs(song_dur - duration) if (duration and song_dur) else None
    title_ok = _lyrics_title_matches(title, title_names) and _lyrics_title_similarity_ok(title, title_names)
    artist_names = _netease_song_artist_names(song)
    artist_ok = True
    if artist and artist_names:
        artist_ok = any(_lyrics_artist_matches(artist, name) for name in artist_names)
    if not title_ok:
        # Bot UI 16.3: 제목이 겹치지 않으면 아티스트·길이가 비슷해도 다른 곡이다 — 잘못된 가사보다 못 찾기를 택한다
        #   (예: `체포하겠어` 검색에 아티스트 ILLIT 의 다른 곡 `Cherish (My Love)` 182초가 걸리던 버그)
        return None
    elif artist and artist_names and not artist_ok:
        return None
    score = 100.0 if title_ok else 0.0
    if artist_ok and artist and artist_names:
        score += 60.0
    # Bot UI 16.1: 길이 근접 순위 — ±6초 이내를 최우선, ±15초 그다음, 25초 초과는 크게 감점해 마지막 수단으로만
    tier = lyrics_duration_diff_tier(song_dur, duration)
    if tier == 0:
        score += 80.0
    elif tier == 1:
        score += 55.0
    elif tier == 2:
        score += 15.0
    elif tier == 3:
        score -= 15.0
    elif tier == 4:
        score -= 160.0
    score -= rank * 2.0
    return score


def pick_best_netease_song(
    songs: Any,
    title: str = "",
    artist: str = "",
    duration: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(songs, list):
        return None
    best: Optional[Dict[str, Any]] = None
    best_score: Optional[float] = None
    for rank, song in enumerate(songs):
        if not isinstance(song, dict):
            continue
        score = _score_netease_song(song, title, artist, duration, rank)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best = song
            best_score = score
    return best


async def _lookup_lyrics_netease(
    track_name: str, artist_name: str, duration: Optional[float]
) -> Dict[str, Any]:
    """NetEase Cloud Music 검색 → song/lyric (한국어 곡명·영문 곡명 모두 커버)."""
    queries: List[str] = []
    if artist_name:
        queries.append((artist_name + " " + track_name).strip())
    queries.append(track_name)
    seen: Set[str] = set()
    best_payload: Optional[Dict[str, Any]] = None
    for query in queries:
        q = query.strip()
        if not q or q.lower() in seen:
            continue
        seen.add(q.lower())
        data = await _netease_get_json(
            LYRICS_NETEASE_SEARCH_URL, {"s": q, "type": 1, "limit": 10, "offset": 0}
        )
        raw_songs = None
        if isinstance(data, dict):
            result = data.get("result")
            if isinstance(result, dict):
                raw_songs = result.get("songs")
        best = pick_best_netease_song(raw_songs, track_name, artist_name, duration)
        if best is None:
            continue
        lyric = await _netease_get_json(
            LYRICS_NETEASE_LYRIC_URL, {"id": best.get("id"), "lv": -1, "tv": -1}
        )
        payload = _build_external_lyrics_payload(lyric, "netease", _netease_song_duration(best))
        if payload.get("found"):
            payload["duration"] = _netease_song_duration(best)
            priority = _lyrics_result_priority(payload, duration)
            if priority[0] == 0 and priority[1] <= 1:
                return payload
            if best_payload is None or priority < _lyrics_result_priority(best_payload, duration):
                best_payload = payload
    return best_payload if best_payload is not None else _empty_lyrics_result("netease")


def _qq_song_title_names(song: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for key in ("name", "title", "subtitle"):
        val = song.get(key)
        if isinstance(val, str) and val.strip():
            names.append(val.strip())
    return names


def _qq_song_artist_names(song: Dict[str, Any]) -> List[str]:
    names: List[str] = []
    for key in ("singer", "singers"):
        for artist in song.get(key) or []:
            if isinstance(artist, dict) and isinstance(artist.get("name"), str) and artist["name"].strip():
                names.append(artist["name"].strip())
    return names


def _qq_song_duration(song: Dict[str, Any]) -> Optional[float]:
    raw = song.get("interval")
    if raw is None:
        raw = song.get("duration")
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value / 1000.0 if value > 1000.0 else value


def _score_qq_song(
    song: Dict[str, Any], title: str, artist: str, duration: Optional[float], rank: int = 0
) -> Optional[float]:
    if not isinstance(song, dict):
        return None
    if not (song.get("mid") or song.get("songmid")):
        return None
    title_names = _qq_song_title_names(song)
    if not title_names:
        return None
    if _lyrics_is_instrumental_text(*title_names):
        return None
    song_dur = _qq_song_duration(song)
    dur_diff = abs(song_dur - duration) if (duration and song_dur) else None
    title_ok = _lyrics_title_matches(title, title_names) and _lyrics_title_similarity_ok(title, title_names)
    artist_names = _qq_song_artist_names(song)
    artist_ok = True
    if artist and artist_names:
        artist_ok = any(_lyrics_artist_matches(artist, name) for name in artist_names)
    if not title_ok:
        # Bot UI 16.3: 제목이 겹치지 않으면 다른 곡이다 — 잘못된 가사보다 못 찾기를 택한다
        return None
    elif artist and artist_names and not artist_ok:
        # 아이유 ↔ IU 처럼 한글·영문 표기가 다르면 길이가 정확히 맞을 때만 허용한다
        if not (dur_diff is not None and dur_diff <= LYRICS_DURATION_TOLERANCE_SECONDS):
            return None
    score = 100.0 if title_ok else 0.0
    if artist_ok and artist and artist_names:
        score += 60.0
    # Bot UI 16.1: 길이 근접 순위 — ±6초 이내를 최우선, ±15초 그다음, 25초 초과는 크게 감점해 마지막 수단으로만
    tier = lyrics_duration_diff_tier(song_dur, duration)
    if tier == 0:
        score += 80.0
    elif tier == 1:
        score += 55.0
    elif tier == 2:
        score += 15.0
    elif tier == 3:
        score -= 15.0
    elif tier == 4:
        score -= 160.0
    score -= rank * 2.0
    return score


def pick_best_qq_song(
    songs: Any,
    title: str = "",
    artist: str = "",
    duration: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    if not isinstance(songs, list):
        return None
    best: Optional[Dict[str, Any]] = None
    best_score: Optional[float] = None
    for rank, song in enumerate(songs):
        if not isinstance(song, dict):
            continue
        score = _score_qq_song(song, title, artist, duration, rank)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best = song
            best_score = score
    return best


def _decode_qq_lyric_text(payload: Any) -> str:
    """QQ Music 가사 응답(base64 lyric)을 UTF-8 LRC 문자열로 푼다."""
    if not isinstance(payload, dict):
        return ""
    raw = payload.get("lyric")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    text = raw
    try:
        decoded = base64.b64decode(raw, validate=False).decode("utf-8", "replace")
        if "[" in decoded and "]" in decoded:
            text = decoded
    except Exception:
        text = raw
    return html.unescape(text).replace("&#58;", ":").replace("&#10;", "\n")


async def _lookup_lyrics_qq(
    track_name: str, artist_name: str, duration: Optional[float]
) -> Dict[str, Any]:
    """QQ Music 검색 → 가사(base64 LRC) — 한국 곡명·아티스트 표기가 그대로 들어온다."""
    queries: List[str] = []
    if artist_name:
        queries.append((artist_name + " " + track_name).strip())
    queries.append(track_name)
    seen: Set[str] = set()
    best_payload: Optional[Dict[str, Any]] = None
    for query in queries:
        q = query.strip()
        if not q or q.lower() in seen:
            continue
        seen.add(q.lower())
        data = await _qq_get_json(
            LYRICS_QQ_SEARCH_URL,
            {"w": q, "format": "json", "n": 10, "cr": 1, "p": 1, "new_json": 1},
        )
        raw_songs = None
        if isinstance(data, dict):
            data_block = data.get("data")
            if isinstance(data_block, dict):
                song_block = data_block.get("song")
                if isinstance(song_block, dict):
                    raw_songs = song_block.get("list")
        best = pick_best_qq_song(raw_songs, track_name, artist_name, duration)
        if best is None:
            continue
        mid = best.get("mid") or best.get("songmid")
        lyric = await _qq_get_json(
            LYRICS_QQ_LYRIC_URL,
            {
                "songmid": mid,
                "format": "json",
                "nobase64": 0,
                "g_tk": 5381,
                "loginUin": 0,
                "hostUin": 0,
                "inCharset": "utf8",
                "outCharset": "utf-8",
            },
        )
        payload = _build_external_lyrics_payload(_decode_qq_lyric_text(lyric), "qq", _qq_song_duration(best))
        if payload.get("found"):
            payload["duration"] = _qq_song_duration(best)
            priority = _lyrics_result_priority(payload, duration)
            if priority[0] == 0 and priority[1] <= 1:
                return payload
            if best_payload is None or priority < _lyrics_result_priority(best_payload, duration):
                best_payload = payload
    return best_payload if best_payload is not None else _empty_lyrics_result("qq")


async def _lookup_lyrics_sources(
    track_name: str, artist_name: str, duration: Optional[float]
) -> Dict[str, Any]:
    """LRCLIB → NetEase → QQ 순서로 시도한다. 각 단계 실패·타임아웃은 조용히 다음 소스로."""
    return await _lookup_lyrics_candidates([(track_name, artist_name)], duration)


async def _lookup_lyrics_source_candidates(
    lookup: Any,
    usable: Sequence[Tuple[str, str]],
    duration: Optional[float],
    deadline: float,
    guard_artistless: bool = False,
    max_duration_tier: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Bot UI 16.4: 한 가사 소스(LRCLIB · NetEase · QQ) 안에서 제목 후보를 순서대로 훑는다.

    세 소스가 asyncio.gather 로 동시에 이 함수를 돌린다 — 순차 호출(최대 4~6초 합산) 대신
    가장 느린 소스 하나의 시간 안에 끝난다. ±6초 이내 싱크·비팬커버 후보를 찾으면 그 소스 안에서는
    더 훑지 않고 멈추지만, 다른 소스가 더 나은 후보(팬 커버 아님 · 더 가까운 길이)를 들고 오면
    호출부가 소스 순서(LRCLIB → NetEase → QQ)까지 따져서 고른다.
    """
    found: List[Dict[str, Any]] = []
    instrumental_source = ""
    for cand_title, cand_artist in usable:
        if time.monotonic() >= deadline:
            break
        try:
            result = await lookup(cand_title, cand_artist, duration)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug(
                "가사 소스 조회 실패(무시): %s", getattr(lookup, "__name__", lookup), exc_info=True
            )
            continue
        if not (isinstance(result, dict) and result.get("found")):
            # Bot UI 17.3: 연주곡 안내 문구(纯音乐，请欣赏 등)뿐이면 가사 없음으로 기록해 둔다
            if isinstance(result, dict) and result.get("instrumental"):
                instrumental_source = str(result.get("source") or "")
            continue
        if max_duration_tier is not None:
            # Bot UI 16.5: 영문 제목 자동 폴백은 재생 길이 ±6초 이내(순위 0~1)만 인정한다 — 길이를 확인할 수 없으면 거절
            result_tier = lyrics_duration_diff_tier(result.get("duration"), duration)
            if result_tier is None or result_tier > max_duration_tier:
                continue
        if guard_artistless and not cand_artist:
            # Bot UI 16.4: 아티스트 없는 마지막 수단 후보는 길이가 ±6초 이내로 맞는 싱크만 믿는다 —
            # 다른 가수의 같은 제목 곡(예: 아이유 '좋은날' 자리에 이승환 '좋은날')을 주지 않는 가드
            tier = lyrics_duration_diff_tier(result.get("duration"), duration)
            if not result.get("synced") or tier is None or tier > 1:
                continue
        found.append(result)
        # ±6초 이내(순위 0~1)로 확실히 맞고 팬 커버가 아니면 이 소스의 다음 후보는 건너뛴다
        rank = _lyrics_result_priority(result, duration)
        if result.get("synced") and rank[0] == 0 and rank[1] <= 1:
            break
    if not found and instrumental_source:
        # Bot UI 17.3: 실제 가사는 없고 연주곡 안내 문구만 있는 곡 — found False + instrumental 을 그대로 전달
        empty = _empty_lyrics_result(instrumental_source or "netease")
        empty["instrumental"] = True
        return [empty]
    return found


async def _lookup_lyrics_candidates(
    candidates: Sequence[Tuple[str, str]],
    duration: Optional[float],
    *,
    max_duration_tier: Optional[int] = None,
) -> Dict[str, Any]:
    """Bot UI 15.5/16.4: 후보 (곡명, 아티스트) 목록을 LRCLIB · NetEase · QQ 세 소스에서 **동시에** 찾는다.

    소스별로 제목 후보를 순서대로 훑되 세 소스는 asyncio.gather 로 병렬 실행한다(3배 빠름).
    Bot UI 16.1/16.3 규칙 그대로: 제목이 겹치지 않는 후보는 거절, `翻唱` 팬 커버는 뒤로 밀고,
    길이 ±6초 이내 싱크가 최우선 · 25초 초과는 마지막 수단, 같은 순위면 소스 순서(LRCLIB 우선)가 이긴다.
    전체 후보 시도는 LYRICS_CANDIDATES_BUDGET_SECONDS 안으로 제한한다.
    """
    usable = [(t, a) for (t, a) in candidates if t][:LYRICS_CANDIDATES_MAX]
    if not usable:
        return _empty_lyrics_result()
    deadline = time.monotonic() + LYRICS_CANDIDATES_BUDGET_SECONDS
    lookups = (_lookup_lyrics, _lookup_lyrics_netease, _lookup_lyrics_qq)
    guard_artistless = any(bool(a) for _, a in usable)

    async def _run_source(lookup: Any) -> List[Dict[str, Any]]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return []
        try:
            return await asyncio.wait_for(
                _lookup_lyrics_source_candidates(
                    lookup,
                    usable,
                    duration,
                    deadline,
                    guard_artistless=guard_artistless,
                    max_duration_tier=max_duration_tier,
                ),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            return []

    groups = await asyncio.gather(
        *(_run_source(lookup) for lookup in lookups), return_exceptions=True
    )
    plain_fallback: Optional[Dict[str, Any]] = None
    plain_fallback_rank: Optional[Tuple[int, int]] = None
    best_synced: Optional[Dict[str, Any]] = None
    best_synced_rank: Optional[Tuple[int, int]] = None
    # 그룹 순서 = 소스 순서(LRCLIB → NetEase → QQ). 같은 순위는 앞 소스가 이겨 공식 LRCLIB 가 우선한다
    for group in groups:
        if isinstance(group, BaseException):
            if isinstance(group, asyncio.CancelledError):
                raise group
            logger.debug("가사 소스 병렬 조회 실패(무시): %r", group)
            continue
        for result in group or ():
            # Bot UI 16.3: `翻唱` 팬 커버 후보는 뒤로 민다 — 원곡·공식 가사가 있으면 그쪽을 고른다
            rank = _lyrics_result_priority(result, duration)
            if result.get("synced"):
                if best_synced is None or best_synced_rank is None or rank < best_synced_rank:
                    best_synced = result
                    best_synced_rank = rank
            elif plain_fallback is None or plain_fallback_rank is None or rank < plain_fallback_rank:
                plain_fallback = result
                plain_fallback_rank = rank
    if best_synced is not None:
        return best_synced
    if plain_fallback is not None:
        return plain_fallback
    return _empty_lyrics_result()


def _lyrics_candidate_fingerprint(payload: Dict[str, Any]) -> str:
    """같은 소스에서 중복 후보를 거르기 위한 지문 — 앞 12줄 원문 + 싱크 여부."""
    lines = payload.get("lines") if isinstance(payload.get("lines"), list) else []
    if lines:
        joined = "\n".join(str(line.get("text") or "") for line in lines[:12] if isinstance(line, dict))
    else:
        joined = "\n".join(str(payload.get("plain") or "").split("\n")[:12])
    body = str(payload.get("source") or "") + "|" + ("s" if payload.get("synced") else "p") + "|" + joined
    return hashlib.sha1(body.encode("utf-8")).hexdigest()[:16]


async def _lookup_all_lyrics_candidates(
    candidates: Sequence[Tuple[str, str]], duration: Optional[float], video_id: Any = None
) -> List[Dict[str, Any]]:
    """Bot UI 16.2/16.6: LRCLIB → NetEase → QQ × 제목 후보 + YouTube 수동 자막(CC)에서 가사 후보를 전부 모아 순위를 매긴다.

    정렬: 싱크 가사 우선 → 재생 길이 근접 순위(±2.5 · ±6 · ±15 · ±25초 · 그 밖) → 소스 순서(YouTube 자막 → LRCLIB → NetEase → QQ)
    → 제목 후보 순서. 같은 소스에서 같은 가사가 여러 번 나오면 앞 12줄 지문으로 한 번만 남긴다.
    YouTube 수동 자막은 ANY 유튜브 영상의 '다른 가사' 후보로 포함된다 (영상 ID가 있을 때만).
    """
    usable = [(t, a) for (t, a) in candidates if t][:LYRICS_CANDIDATES_MAX]
    if not usable:
        return []
    source_order = {"youtube-cc": 0, "lrclib": 1, "netease": 2, "qq": 3}
    found: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    deadline = time.monotonic() + LYRICS_ALT_ENUM_BUDGET_SECONDS
    vid = extract_youtube_video_id(video_id)
    cc_task: Optional[asyncio.Task] = (
        asyncio.ensure_future(fetch_youtube_cc_lyrics(vid, duration=duration)) if vid else None
    )
    for lookup in (_lookup_lyrics, _lookup_lyrics_netease, _lookup_lyrics_qq):
        for cand_title, cand_artist in usable:
            if time.monotonic() >= deadline:
                break
            try:
                result = await lookup(cand_title, cand_artist, duration)
            except asyncio.CancelledError:
                if cc_task is not None and not cc_task.done():
                    cc_task.cancel()
                raise
            except Exception:
                logger.debug(
                    "가사 후보 조회 실패(무시): %s", getattr(lookup, "__name__", lookup), exc_info=True
                )
                continue
            if not (isinstance(result, dict) and result.get("found")):
                continue
            fingerprint = _lyrics_candidate_fingerprint(result)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            found.append(result)
    if cc_task is not None:
        try:
            cc_result = await cc_task
        except asyncio.CancelledError:
            raise
        except Exception:
            cc_result = None
        if isinstance(cc_result, dict) and cc_result.get("found"):
            fingerprint = _lyrics_candidate_fingerprint(cc_result)
            if fingerprint not in seen:
                seen.add(fingerprint)
                found.append(cc_result)
    found.sort(
        key=lambda item: (
            0 if item.get("synced") else 1,
            1 if _lyrics_payload_has_cover_credit(item) else 0,
            lyrics_duration_rank_key(item, duration),
            source_order.get(str(item.get("source") or ""), 9),
        )
    )
    # Bot UI 17.2: '다른 가사'(alt=N) 목록의 youtube-cc 후보가 ko 하나뿐이면 외국어 원문 싱크 후보와 결합한다
    cc_index = next((idx for idx, item in enumerate(found) if _is_youtube_cc_ko_only_payload(item)), None)
    if cc_index is not None:
        cc_entry = found[cc_index]
        foreign_entry = next(
            (
                item
                for item in found
                if item is not cc_entry
                and str(item.get("source") or "") != "youtube-cc"
                and item.get("synced")
                and _lyrics_lines_primary_language(item.get("lines")) in ("ja", "en", "zh-CN")
            ),
            None,
        )
        if foreign_entry is not None:
            merged_candidate = merge_youtube_cc_ko_with_original(
                cc_entry, foreign_entry, header_names=_lyrics_header_names(usable)
            )
            if merged_candidate is not None:
                found[cc_index] = merged_candidate
    return found


class _LyricsAltCache:
    """Bot UI 16.2: 곡별 전체 가사 후보 목록 LRU 캐시 — (키) → 후보 목록 · 6시간 TTL."""

    def __init__(self, max_entries: int = LYRICS_ALT_CACHE_MAX_ENTRIES):
        self.max_entries = max(1, int(max_entries))
        self._entries: "OrderedDict[str, Tuple[float, List[Dict[str, Any]]]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str, now: Optional[float] = None) -> Optional[List[Dict[str, Any]]]:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            stored_at, payloads = item
            current = time.time() if now is None else now
            if current - stored_at >= LYRICS_ALT_CACHE_TTL_SECONDS:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return [_copy_lyrics_payload(p) for p in payloads]

    def put(self, key: str, payloads: List[Dict[str, Any]], now: Optional[float] = None) -> None:
        with self._lock:
            current = time.time() if now is None else now
            self._entries[key] = (current, [_copy_lyrics_payload(p) for p in payloads])
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_LYRICS_ALT_CACHE = _LyricsAltCache()


def _parse_lyrics_alt(value: Any) -> Optional[int]:
    """`alt` 쿼리 값을 0 이상 정수로 — 없거나 빈 값이면 None (기본 최적 후보)."""
    if value is None:
        return None
    raw = str(value).strip()
    if raw == "":
        return None
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


async def _fetch_lyrics_alternate(
    title: Any, artist: Any, duration: Any, alt: int, video_id: Any = None
) -> Dict[str, Any]:
    """Bot UI 16.2/16.6: `alt=N` — 모든 소스(+YouTube 수동 자막)의 후보를 순위대로 늘어놓고 N번째(순환)를 돌려준다."""
    track_name, artist_name = parse_lyrics_query(title, artist)
    if not track_name:
        return _empty_lyrics_result()
    dur = coerce_lyrics_duration(duration)
    vid = extract_youtube_video_id(video_id)
    key = lyrics_lookup_cache_key(track_name, artist_name, dur, vid or None)
    ranked = _LYRICS_ALT_CACHE.get(key)
    if ranked is None:
        candidates = build_lyrics_query_candidates(title, artist)
        try:
            ranked = await _lookup_all_lyrics_candidates(candidates, dur, video_id=vid or None)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("가사 후보 목록 조회 중 오류(무시)", exc_info=True)
            ranked = []
        if ranked:
            _LYRICS_ALT_CACHE.put(key, ranked)
    if not ranked:
        return _empty_lyrics_result()
    total = len(ranked)
    index = alt % total
    payload = _copy_lyrics_payload(ranked[index])
    payload["candidate_index"] = index
    payload["candidate_count"] = total
    payload["candidate_next_index"] = (index + 1) % total
    return payload


async def fetch_lyrics(
    title: Any, artist: Any = "", duration: Any = None, alt: Any = None, video_id: Any = None
) -> Dict[str, Any]:
    """Bot UI 15.0/16.2/16.6/17.1: 곡 제목·아티스트·길이(+유튜브 영상 ID)로 싱크 가사(LRC) 또는 일반 가사를 찾는다.

    LRCLIB → NetEase Cloud Music → QQ Music 순서의 무료·API 키 없는 멀티소스 폴백이며
    반환 모양은 항상 `{ ok, found, synced, lines: [{time, text}], plain, source }`
    (`source` 는 실제로 찾은 소스: "youtube-cc" · "lrclib" · "netease" · "qq"").
    Bot UI 16.9/17.1: 유튜브 영상 ID가 있으면 제목에 cover·mv 같은 키워드가 없어도 항상 YouTube 수동 자막(CC)을
    Piped API(2.0초)로 LRCLIB · NetEase · QQ 와 동시에 확인하고, Piped 가 실패·예외·빈 응답이면 **즉시** yt-dlp(14초 ·
    Bot UI 17.2 — S22+ Termux 실측 9~12초 추출도 놓치지 않는다 · 실패 시 visionos 클라이언트 재시도)로
    폰 Termux 에서 직접 수동 자막을 추출한다. 사람이 올린 수동 자막이 있으면
    youtube-cc 가 언제나 1순위(0.00초 싱크 + 사람 한국어 번역)다. 커버·라이브 영상은 yt-dlp 결과를 최대 14.5초까지
    기다리고, 그 밖의 곡은 Piped 가 늦으면 병렬로 받아 둔 LRCLIB · NetEase · QQ 결과를 바로 돌려준 뒤 yt-dlp 가
    뒤늦게 수동 자막을 찾으면 가사 캐시를 youtube-cc 로 조용히 올려 둔다. yt-dlp 실패·타임아웃은 병렬 일반 가사
    결과를 절대 버리지 않는다(shield).
    Bot UI 17.2: 유튜브 수동 자막이 ko 하나뿐인 일본어·외국어 곡은 사람 한국어 자막(ko CC)의 0.00초
    타임스탬프를 그대로 두고, 병렬로 받아 둔 LRCLIB · NetEase · QQ 깨끗한 원문 싱크 가사를
    offset 정렬로 짝지어 큰 글씨 원문 + 아래 사람 번역(tr · translation_provider: "youtube-cc")으로 돌려준다.
    원문 가사가 없거나 한국어 원곡이면 전과 같이 ko 수동 자막만 돌려준다.
    각 요청 4초 타임아웃 · 타임아웃·네트워크 오류에서도 예외를 던지지 않고
    `{ ok: True, found: False }` 를 돌려준다. 결과는 메모리 LRU 캐시(최대 60개 · 찾음 6시간 · 못 찾음 30분)에
    저장해 가사 서버를 반복 호출하지 않는다.
    `alt`(0, 1, 2 …)를 주면 모든 소스의 순위 후보를 늘어놓고 그 번호를 순환하며 돌려준다
    (응답에 candidate_index · candidate_count · candidate_next_index 포함).
    """
    alt_index = _parse_lyrics_alt(alt)
    vid = extract_youtube_video_id(video_id)
    if alt_index is not None:
        return await _fetch_lyrics_alternate(title, artist, duration, alt_index, video_id=vid or None)
    track_name, artist_name = parse_lyrics_query(title, artist)
    if not track_name:
        return _empty_lyrics_result()
    dur = coerce_lyrics_duration(duration)
    key = lyrics_lookup_cache_key(track_name, artist_name, dur, vid or None)
    cached = _LYRICS_CACHE.get(key)
    if cached is not None:
        return cached
    candidates = build_lyrics_query_candidates(title, artist)
    lookup_task: Optional[asyncio.Task] = None
    cc_task: Optional[asyncio.Task] = None
    cc_late_upgrade_key: Optional[str] = None
    failures_before = _LYRICS_HTTP_FAILURES
    cc_degraded = False
    try:
        if vid:
            # Bot UI 16.9/17.0/17.1: 모든 유튜브 영상에서 수동 자막(CC)을 LRCLIB · NetEase · QQ 와 동시에 확인한다.
            #   제목 키워드(cover·mv…)와 무관하게 사람이 올린 수동 자막이 있으면 youtube-cc 가 항상 1순위.
            #   Bot UI 17.1/17.2: ytdlp_fallback=True — Piped 가 실패·예외·빈 응답이면 즉시 폰 Termux 의 yt-dlp 가
            #   수동 자막을 추출한다(14초 · visionos 재시도). Piped 응답은 YT_CC_PIPED_TIMEOUT_SECONDS(2.0초)+0.5초
            #   여유까지만 기다리고, 커버·라이브 영상은 yt-dlp 결과를 최대 YT_CC_YTDLP_WAIT_SECONDS(14.5초)까지
            #   기다린다. 그 밖의 곡은 일반 가사를 바로 돌려주고 yt-dlp 가 뒤늦게 찾으면 캐시만 올려 둔다.
            cc_task = asyncio.ensure_future(
                fetch_youtube_cc_lyrics(vid, duration=dur, ytdlp_fallback=True)
            )
            lookup_task = asyncio.ensure_future(_lookup_lyrics_candidates(candidates, dur))
            cc_payload: Any = None
            try:
                cc_payload = await asyncio.wait_for(
                    asyncio.shield(cc_task), timeout=float(YT_CC_PIPED_TIMEOUT_SECONDS) + 0.5
                )
            except asyncio.TimeoutError:
                cc_degraded = True
                logger.warning("YouTube 자막 Piped 대기 시간 초과 → yt-dlp 폴백 결과를 기다림 (%s)", vid)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                cc_degraded = True
                logger.warning(
                    "YouTube 자막 Piped 조회 예외 → 일반 가사 결과 사용 (%s): %s", vid, type(exc).__name__
                )
            if not (isinstance(cc_payload, dict) and cc_payload.get("found")):
                if cc_task.done():
                    # 첫 대기 시간 안에 cc_task 가 끝났으면 결과를 회수한다 (타임아웃 직후 레이스 대비)
                    if not cc_task.cancelled():
                        try:
                            done_payload = cc_task.result()
                        except Exception:
                            done_payload = None
                        if isinstance(done_payload, dict):
                            cc_payload = done_payload
                elif is_youtube_cc_priority_title(title):
                    # Bot UI 17.1/17.2: 커버·라이브 영상은 yt-dlp 수동 자막 추출을 최대 14.5초까지 기다린다
                    try:
                        cc_payload = await asyncio.wait_for(
                            asyncio.shield(cc_task), timeout=float(YT_CC_YTDLP_WAIT_SECONDS)
                        )
                    except asyncio.TimeoutError:
                        cc_degraded = True
                        logger.warning(
                            "YouTube 자막 yt-dlp 대기 시간 초과 → 병렬 일반 가사 결과 사용 (%s)", vid
                        )
                        if not cc_task.done():
                            cc_task.cancel()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        cc_degraded = True
                        logger.warning(
                            "YouTube 자막 yt-dlp 조회 예외 → 병렬 일반 가사 결과 사용 (%s): %s",
                            vid,
                            type(exc).__name__,
                        )
                else:
                    # Bot UI 17.1: 커버·라이브 표기가 없는 곡은 기다리지 않고 병렬 일반 가사를 바로 돌려준다.
                    # yt-dlp 가 뒤늦게 수동 자막을 찾으면 아래에서 가사 캐시를 youtube-cc 로 조용히 올려 둔다.
                    cc_late_upgrade_key = key
            if isinstance(cc_payload, dict) and cc_payload.get("found"):
                # Bot UI 17.2: 유튜브 수동 자막이 ko 하나뿐이면 병렬 LRCLIB · NetEase · QQ 원문 싱크 가사를 기다려
                #   일본어·외국어 원문(큰 글씨) + 사람 한국어 자막(tr · 0.00초 타임스탬프)으로 결합한다.
                #   원문 자막이 함께 있거나 이미 사람 번역 짝이 있으면 일반 가사 조회는 바로 취소한다.
                if _is_youtube_cc_ko_only_payload(cc_payload) and lookup_task is not None:
                    try:
                        # Bot UI 17.3: 병렬 원문 조회(lookup_task)를 asyncio.shield 로 끝까지 기다린다
                        #   — 첫 응답부터 일본어·외국어 원문(큰 글씨) + ko 수동 자막(아래 사람 번역 · 0.00초 싱크)
                        #   하이브리드를 돌려줘 1단계·2단계 가사가 처음부터 같도록 한다.
                        lookup_result = await asyncio.wait_for(
                            asyncio.shield(lookup_task),
                            timeout=max(0.5, float(LYRICS_CANDIDATES_BUDGET_SECONDS) + 1.0),
                        )
                    except asyncio.TimeoutError:
                        cc_degraded = True
                        logger.warning(
                            "YouTube 자막 ko 단독 — 병렬 원문 가사 대기 시간 초과(무시) (%s)", vid
                        )
                        lookup_result = None
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        cc_degraded = True
                        logger.debug("원문 가사 병렬 조회 실패(무시)", exc_info=True)
                        lookup_result = None
                    merged = (
                        merge_youtube_cc_ko_with_original(
                            cc_payload,
                            lookup_result,
                            title=title,
                            artist=artist,
                            header_names=_lyrics_header_names(candidates, title, artist),
                        )
                        if isinstance(lookup_result, dict)
                        else None
                    )
                    result = merged if merged is not None else cc_payload
                else:
                    if lookup_task is not None and not lookup_task.done():
                        lookup_task.cancel()
                    if lookup_task is not None:
                        try:
                            await asyncio.gather(lookup_task, return_exceptions=True)
                        except Exception:
                            pass
                    result = cc_payload
            else:
                # Piped · yt-dlp 가 수동 자막을 못 줬다 — 처음부터 병렬로 받아 둔 LRCLIB · NetEase · QQ 결과를 그대로 쓴다
                try:
                    result = await lookup_task if lookup_task is not None else _empty_lyrics_result()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    cc_degraded = True
                    logger.debug("병렬 일반 가사 조회 실패(무시)", exc_info=True)
                    result = _empty_lyrics_result()
        else:
            result = await _lookup_lyrics_candidates(candidates, dur)
    except asyncio.CancelledError:
        if lookup_task is not None and not lookup_task.done():
            lookup_task.cancel()
        if cc_task is not None and not cc_task.done():
            cc_task.cancel()
        raise
    except Exception:
        logger.debug("가사 조회 중 오류(무시)", exc_info=True)
        if lookup_task is not None and not lookup_task.done():
            lookup_task.cancel()
        if cc_task is not None and not cc_task.done():
            cc_task.cancel()
        result = _empty_lyrics_result()
    if not isinstance(result, dict):
        result = _empty_lyrics_result()
    # Bot UI 16.5: 한국어 곡명으로 세 소스 모두 0건이면 곡명을 영어로 번역해 영문 제목으로 한 번 더 찾는다.
    #   · 곡명에 한글이 있고 괄호에 영문 별칭이 이미 없는 경우만
    #   · 번역 제목과의 엄격한 제목 겹침 + 재생 길이 ±6초 이내(순위 0~1)만 인정 — 다른 곡(Cherish 등)은 그대로 거절
    if not result.get("found") and _lyrics_song_title_needs_english_fallback(title, artist):
        try:
            english_title = await translate_lyrics_title_to_english(track_name)
            if english_title:
                english_candidates = build_english_lyrics_query_candidates(english_title, artist_name)
                english_result = await _lookup_lyrics_candidates(
                    english_candidates,
                    dur,
                    max_duration_tier=LYRICS_ENGLISH_FALLBACK_MAX_DURATION_TIER,
                )
                if english_result.get("found"):
                    result = english_result
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("영문 제목 가사 폴백 중 오류(무시)", exc_info=True)
    # Bot UI 17.0: Piped 실패·가사 서버 타임아웃·5xx 가 섞여 "못 찾음" 이 나온 경우는 음성 캐시(30분)에 남기지 않는다 —
    #   잠깐 뒤 다시 부르면 LRCLIB 가 정상적으로 찾을 수 있는데 30분 동안 "가사 없음" 으로 보이던 라이브 버그 픽스
    degraded = cc_degraded or (_LYRICS_HTTP_FAILURES != failures_before)
    if result.get("found"):
        _LYRICS_CACHE.put(key, result, LYRICS_CACHE_TTL_SECONDS)
    elif not degraded:
        _LYRICS_CACHE.put(key, result, LYRICS_NEGATIVE_CACHE_TTL_SECONDS)
    else:
        logger.warning(
            "가사 조회 중 일시 오류(자막/가사 서버 타임아웃·5xx) — 못 찾음 결과를 캐시하지 않음 (%s)",
            track_name,
        )
    # Bot UI 17.1: 커버·라이브가 아닌 곡이 일반 가사를 먼저 돌려준 뒤 yt-dlp 가 수동 자막을 뒤늦게 찾으면
    #   가사 캐시를 youtube-cc 결과로 조용히 올려 둔다 (같은 곡을 다시 열거나 번역 요청이 오면 youtube-cc 를 받는다).
    if cc_late_upgrade_key is not None and cc_task is not None:
        upgrade_key = cc_late_upgrade_key

        def _upgrade_lyrics_cache_with_late_cc(done_task: asyncio.Task) -> None:
            if done_task.cancelled():
                return
            try:
                if done_task.exception() is not None:
                    return
                late_payload = done_task.result()
            except Exception:
                return
            if isinstance(late_payload, dict) and late_payload.get("found"):
                try:
                    cache_payload: Dict[str, Any] = late_payload
                    # Bot UI 17.2: 뒤늦게 도착한 YouTube 자막이 ko 하나뿐이면, 먼저 돌려준 외부 원문 싱크 가사와 결합해 캐시한다.
                    if (
                        _is_youtube_cc_ko_only_payload(late_payload)
                        and isinstance(result, dict)
                        and result.get("found")
                        and result.get("source") != "youtube-cc"
                    ):
                        merged_late = merge_youtube_cc_ko_with_original(
                            late_payload,
                            result,
                            title=title,
                            artist=artist,
                            header_names=_lyrics_header_names(candidates, title, artist),
                        )
                        if merged_late is not None:
                            cache_payload = merged_late
                    _LYRICS_CACHE.put(upgrade_key, cache_payload, LYRICS_CACHE_TTL_SECONDS)
                    logger.info(
                        "YouTube 자막 yt-dlp 늦게 도착 → 가사 캐시를 youtube-cc 로 갱신 (%s)", upgrade_key
                    )
                except Exception:
                    logger.debug("늦게 도착한 YouTube 자막 캐시 갱신 실패(무시)", exc_info=True)

        if cc_task.done():
            _upgrade_lyrics_cache_with_late_cc(cc_task)
        else:
            cc_task.add_done_callback(_upgrade_lyrics_cache_with_late_cc)
    return _copy_lyrics_payload(result)


# ---------------------------------------------------------------------------
# Bot UI 16.6: YouTube 수동 자막(CC) 가사 소스 — 0.00초 싱크 + 사람이 만든 한국어 번역
#   · 커버·라이브·MV·가사 영상 제목이면 LRCLIB · NetEase · QQ 보다 먼저 YouTube 수동 자막을 확인
#   · 자동 생성 자막(automatic_captions)은 가사로 쓰지 않는다 — 사람이 올린 subtitles 만
#   · 원문(ja → en → 기타) + ko 사람 번역이 같이 있으면 시간 겹침으로 짝지어 원문 줄 아래 tr 로 단다
#     (translation_provider: "youtube-cc" — 기계 번역을 전혀 거치지 않는 사람 번역)
#   · 모든 유튜브 영상의 '다른 가사'(?alt=N) 후보에도 포함된다
# ---------------------------------------------------------------------------
_YT_CC_PRIORITY_LATIN_RE = re.compile(
    r"(?<![a-z0-9])(?:cover|live|mv|3d|lyrics?|ver\.?|acoustic|remix)(?![a-z0-9])", re.IGNORECASE
)
_YT_CC_PRIORITY_SUBSTRINGS = ("커버", "라이브", "가사", "불러보았다", "歌ってみた")
# Bot UI 16.9: 키워드가 없어도 커버·우타이테 제목으로 알아보는 표기 — `(원곡 | 작곡가)` · ` / ` · ` x `
_YT_CC_ORIGINAL_PIPE_RE = re.compile(r"[\(（\[【][^\)）\]】]*[|｜][^\)）\]】]*[\)）\]】]")
_YT_CC_SLASH_PAIR_RE = re.compile(r"\s+[/／]\s+")
_YT_CC_X_COLLAB_RE = re.compile(r"\s+[xX×]\s+")
_YT_CC_TAG_RE = re.compile(r"<[^>]*>")
_YT_CC_ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")
_YT_CC_TIMESTAMP_RE = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")
_YT_CC_CREDIT_RE = re.compile(
    r"^\s*(?:자막\s*제작|자막\s*번역|자막\s*편집|자막\s*제공|자막\s*[:：\-–]|번역\s*[:：\-–]|제작\s*[:：\-–]|제공\s*[:：\-–]|"
    r"한국어\s*자막|日本語\s*字幕|字幕\s*制作|字幕\s*作成|字幕\s*翻訳|翻訳\s*[:：\-–]|"
    r"subtitle[s]?\s+(?:by|provided)|translated\s+by|caption[s]?\s+by|translation\s+by|credit[s]?\b|"
    r"korean\s+(?:subtitles?|subs?|captions?)\s+by|lyrics?\s+by\b)",
    re.IGNORECASE,
)
_YT_CC_NOISE_TEXT_RE = re.compile(
    r"^[\[\(（【]\s*(?:music|음악|박수|applause|laughter|웃음|silence|박수 소리|환호|cheering)\s*[\]\)）】]$",
    re.IGNORECASE,
)
_YT_CC_WORD_CHAR_RE = re.compile(r"[0-9A-Za-z\uac00-\ud7a3\u3040-\u30ff\u4e00-\u9fff]")


def is_youtube_cc_priority_title(title: Any) -> bool:
    """Bot UI 16.6/16.9: 커버·라이브·MV·가사 영상처럼 YouTube 수동 자막(CC)을 먼저 볼 제목인지 판별한다.

    키워드: cover · 커버 · live · 라이브 · 3d · mv · 가사 · lyrics · ver. · acoustic · remix ·
    불러보았다 · 歌ってみた · 【…】 괄호. 영문 키워드는 단어 경계로만 매칭한다 (discover · deliver 오탐 방지).
    Bot UI 16.9: 키워드가 없어도 `(원곡 | 작곡가)` 처럼 세로줄이 든 괄호 · ` / ` 빗금 · ` x ` 콜라보 표기도
    커버·우타이테 영상으로 본다 (예: `(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린`).
    Bot UI 16.9 부터 fetch_lyrics 는 유튜브 영상 ID만 있으면 제목과 무관하게 수동 자막을 항상 먼저 보므로,
    이 판별은 표시·테스트용으로 남긴다.
    """
    text = str(title or "").strip()
    if not text:
        return False
    lowered = text.lower()
    if "【" in text or "】" in text:
        return True
    if any(token in lowered for token in _YT_CC_PRIORITY_SUBSTRINGS):
        return True
    if _YT_CC_ORIGINAL_PIPE_RE.search(text):
        return True
    if _YT_CC_SLASH_PAIR_RE.search(text):
        return True
    if _YT_CC_X_COLLAB_RE.search(text):
        return True
    return bool(_YT_CC_PRIORITY_LATIN_RE.search(lowered))


def _yt_cc_clean_text(raw: Any) -> str:
    """자막 큐 글자에서 HTML 엔티티 · <c>/<00:00:01.000> 태그 · ASS 태그를 걷어 낸다."""
    text = html.unescape(str(raw or ""))
    text = text.replace("\u200b", "").replace("\ufeff", "").replace("\u00a0", " ")
    text = _YT_CC_TAG_RE.sub("", text)
    text = _YT_CC_ASS_TAG_RE.sub("", text)
    return _LYRICS_SPACE_RE.sub(" ", text).strip()


def _yt_cc_is_noise_text(text: str) -> bool:
    """자막 제작·번역 크레딧 줄, 기호만 있는 줄, [Music] 같은 효과음 표시는 가사가 아니므로 버린다."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return True
    if _YT_CC_CREDIT_RE.match(cleaned) or _LYRICS_CREDIT_LINE_RE.match(cleaned):
        return True
    if not _YT_CC_WORD_CHAR_RE.search(cleaned):
        return True
    if _YT_CC_NOISE_TEXT_RE.match(cleaned):
        return True
    return False


def _yt_cc_parse_timestamp(text: str) -> Optional[float]:
    match = _YT_CC_TIMESTAMP_RE.search(str(text or ""))
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2))
    seconds = int(match.group(3))
    frac_raw = (match.group(4) or "").ljust(3, "0")[:3]
    return hours * 3600 + minutes * 60 + seconds + int(frac_raw) / 1000.0


def _yt_cc_parse_vtt_or_srt(raw_text: Any) -> List[Dict[str, Any]]:
    """WebVTT 또는 SRT 자막 원문을 `[{start, end, text}]` 큐 목록으로 바꾼다."""
    text = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return []
    cues: List[Dict[str, Any]] = []
    for block in re.split(r"\n\s*\n", text):
        lines = [ln.strip().lstrip("\ufeff") for ln in block.split("\n") if ln.strip() != ""]
        if not lines:
            continue
        timing_idx = -1
        for i, ln in enumerate(lines):
            if "-->" in ln:
                timing_idx = i
                break
        if timing_idx < 0:
            continue
        left, _, right = lines[timing_idx].partition("-->")
        start = _yt_cc_parse_timestamp(left)
        end = _yt_cc_parse_timestamp(right)
        if start is None:
            continue
        if end is None or end < start:
            end = start
        body_lines: List[str] = []
        for ln in lines[timing_idx + 1:]:
            if "-->" in ln:
                break
            cleaned = _yt_cc_clean_text(ln)
            if cleaned:
                body_lines.append(cleaned)
        cue_text = " ".join(body_lines).strip()
        if _yt_cc_is_noise_text(cue_text):
            continue
        cues.append({"start": round(start, 3), "end": round(end, 3), "text": cue_text})
    return cues


def _yt_cc_parse_json3(data: Any) -> List[Dict[str, Any]]:
    """YouTube timedtext JSON3(`{"events":[{"tStartMs","dDurationMs","segs":[{"utf8"}]}]}`) 파서."""
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return []
    cues: List[Dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        segs = event.get("segs")
        if not isinstance(segs, list):
            continue
        start_ms = event.get("tStartMs")
        if not isinstance(start_ms, (int, float)) or isinstance(start_ms, bool):
            continue
        dur_ms = event.get("dDurationMs")
        if not isinstance(dur_ms, (int, float)) or isinstance(dur_ms, bool) or dur_ms < 0:
            dur_ms = 0
        parts: List[str] = []
        for seg in segs:
            if isinstance(seg, dict) and isinstance(seg.get("utf8"), str):
                parts.append(seg["utf8"])
        cleaned = _yt_cc_clean_text("".join(parts).replace("\n", " "))
        if _yt_cc_is_noise_text(cleaned):
            continue
        start = max(0.0, float(start_ms) / 1000.0)
        end = max(start, float(start_ms + dur_ms) / 1000.0)
        cues.append({"start": round(start, 3), "end": round(end, 3), "text": cleaned})
    # dDurationMs 가 없는 이벤트(롤링 큐)는 다음 큐 시작 시각까지로 끝 시각을 보정한다
    for i, cue in enumerate(cues):
        if cue["end"] <= cue["start"]:
            next_start = cues[i + 1]["start"] if i + 1 < len(cues) else cue["start"] + 2.0
            cue["end"] = round(max(cue["start"], min(next_start, cue["start"] + 5.0)), 3)
    return cues


def _yt_cc_parse_xml(raw_text: Any, fmt_hint: str = "") -> List[Dict[str, Any]]:
    """YouTube srv3(`<text start=".." dur="..">`) · TTML(`<p t=".." d="..">`) 자막 파서."""
    text = str(raw_text or "").strip()
    if not text or "<" not in text:
        return []
    fmt = str(fmt_hint or "").strip().lower()
    cues: List[Dict[str, Any]] = []
    for match in re.finditer(r"<(?:text|p)\b([^>]*)>(.*?)</(?:text|p)>", text, re.S | re.I):
        attrs, body = match.group(1), match.group(2)
        body = re.sub(r"<br\s*/?>", " ", body, flags=re.I)
        cleaned = _yt_cc_clean_text(body)
        if _yt_cc_is_noise_text(cleaned):
            continue
        start: Optional[float] = None
        end: Optional[float] = None
        if fmt == "ttml":
            m_t = re.search(r"\bt\s*=\s*[\"'](\d+(?:\.\d+)?)[\"']", attrs)
            m_d = re.search(r"\bd\s*=\s*[\"'](\d+(?:\.\d+)?)[\"']", attrs)
            if m_t:
                start = float(m_t.group(1)) / 1000.0
                end = start + (float(m_d.group(1)) / 1000.0 if m_d else 0.0)
            else:
                m_b = re.search(r"\bbegin\s*=\s*[\"']([^\"']+)[\"']", attrs)
                m_e = re.search(r"\bend\s*=\s*[\"']([^\"']+)[\"']", attrs)
                if m_b:
                    start = _yt_cc_parse_timestamp(m_b.group(1))
                    end = _yt_cc_parse_timestamp(m_e.group(1)) if m_e else None
        else:
            m_s = re.search(r"\bstart\s*=\s*[\"'](\d+(?:\.\d+)?)[\"']", attrs)
            m_d = re.search(r"\bdur\s*=\s*[\"'](\d+(?:\.\d+)?)[\"']", attrs)
            if m_s:
                start = float(m_s.group(1))
                end = start + (float(m_d.group(1)) if m_d else 0.0)
        if start is None or not math.isfinite(start):
            continue
        if end is None or not math.isfinite(end) or end < start:
            end = start
        cues.append({"start": round(max(0.0, start), 3), "end": round(max(0.0, end), 3), "text": cleaned})
    return cues


def _yt_cc_dedupe_cues(cues: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """같은 문장이 겹쳐 반복되는 자막 큐(롤링 캡션·중복 큐)를 하나로 합치고 시작 시각 순으로 정렬한다."""
    cleaned: List[Dict[str, Any]] = []
    for cue in cues or []:
        if not isinstance(cue, dict):
            continue
        text = str(cue.get("text") or "").strip()
        if not text:
            continue
        try:
            start = max(0.0, float(cue.get("start") or 0.0))
            end = float(cue.get("end"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(start):
            continue
        if not math.isfinite(end) or end < start:
            end = start
        cleaned.append({"start": round(start, 3), "end": round(end, 3), "text": text})
    cleaned.sort(key=lambda item: (item["start"], item["end"]))
    result: List[Dict[str, Any]] = []
    for cue in cleaned:
        if (
            result
            and _normalize_lyrics_echo(result[-1]["text"]) == _normalize_lyrics_echo(cue["text"])
            and cue["start"] <= result[-1]["end"] + 0.25
        ):
            # 시간이 겹치거나 바로 이어지는 같은 문장(롤링 캡션·중복 큐)만 하나로 합친다 —
            # 사이에 간격이 있는 같은 후렴 줄은 따로 남긴다.
            result[-1]["end"] = round(max(result[-1]["end"], cue["end"]), 3)
            continue
        result.append(cue)
    return result


def parse_youtube_captions(raw: Any, fmt: str = "") -> List[Dict[str, Any]]:
    """Bot UI 16.6: YouTube 수동 자막 원문(JSON3 · WebVTT · SRT)을 `[{start, end, text}]` 큐 목록으로 파싱한다.

    - HTML/포맷 태그(`<c>`, `<00:00:01.000>`, `{\\an8}`)를 걷어 내고 HTML 엔티티를 풀어 준다
    - `자막 제작:` 같은 크레딧 줄 · 기호만 있는 줄 · [Music] 표시는 버린다
    - 시간 순 정렬 후 연속으로 같은 문장이 반복되는 겹침 큐는 하나로 합친다
    """
    cues: List[Dict[str, Any]] = []
    fmt_hint = str(fmt or "").strip().lower()
    if isinstance(raw, (dict, list)):
        cues = _yt_cc_parse_json3(raw)
    else:
        text = str(raw or "").strip()
        if not text:
            return []
        if text.startswith(")]}'"):
            # YouTube JSON3 응답이 `)]}'` XSSI 접두사를 붙여 오는 경우가 있다
            text = text.split("\n", 1)[1].strip() if "\n" in text else ""
        if fmt_hint == "json3" or text.startswith("{") or text.startswith("["):
            try:
                data = json.loads(text)
            except (ValueError, TypeError):
                data = None
            if data is not None:
                cues = _yt_cc_parse_json3(data)
        if not cues and (fmt_hint in ("srv3", "ttml") or text.startswith("<")):
            cues = _yt_cc_parse_xml(text, fmt_hint)
        if not cues:
            cues = _yt_cc_parse_vtt_or_srt(text)
    return _yt_cc_dedupe_cues(cues)


def pair_youtube_captions(
    original_cues: Sequence[Dict[str, Any]], korean_cues: Sequence[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Bot UI 16.6: 원문(ja/en) 자막 큐와 한국어 사람 번역(ko) 큐를 시간 겹침으로 1:1 짝지어 `tr` 을 단다.

    먼저 시간 겹침이 가장 큰 쌍부터 선택하고, 겹침이 없어도 시작 시각 차이가 1.5초 이내면 짝으로 본다.
    번역문이 원문과 똑같은 에코면 tr 을 달지 않는다.
    """
    orig = _yt_cc_dedupe_cues(original_cues)
    ko = _yt_cc_dedupe_cues(korean_cues)
    lines: List[Dict[str, Any]] = [{"time": cue["start"], "text": cue["text"]} for cue in orig]
    if not lines or not ko:
        return lines
    used_ko: Set[int] = set()
    used_orig: Set[int] = set()
    # 1) 시간 구간이 겹치거나 한국어 큐의 한가운데 시각이 원문 구간 안에 있으면 그 원문 줄의 번역으로 묶는다.
    #   한국어 번역이 한 원문을 여러 큐로 나눠 놓았으면 시작 순서대로 공백으로 이어 붙인다.
    for i, oc in enumerate(orig):
        matched: List[int] = []
        for j, kc in enumerate(ko):
            if j in used_ko:
                continue
            overlap = min(oc["end"], kc["end"]) - max(oc["start"], kc["start"])
            center = (float(kc["start"]) + float(kc["end"])) / 2.0
            if overlap > 0.05 or (oc["start"] <= center <= oc["end"]):
                matched.append(j)
        if not matched:
            continue
        matched.sort(key=lambda idx: (ko[idx]["start"], ko[idx]["end"]))
        tr_text = " ".join(str(ko[j]["text"]).strip() for j in matched if str(ko[j]["text"]).strip()).strip()
        for j in matched:
            used_ko.add(j)
        used_orig.add(i)
        if tr_text and _normalize_lyrics_echo(tr_text) != _normalize_lyrics_echo(lines[i]["text"]):
            lines[i]["tr"] = tr_text
    # 2) 겹침이 없어도 시작 시각 차이가 1.5초 이내인 남은 짝을 마저 잇는다
    for i, oc in enumerate(orig):
        if i in used_orig:
            continue
        best_j = -1
        best_diff = 1.5
        for j, kc in enumerate(ko):
            if j in used_ko:
                continue
            diff = abs(float(kc["start"]) - float(oc["start"]))
            if diff <= best_diff:
                best_diff = diff
                best_j = j
        if best_j >= 0:
            used_orig.add(i)
            used_ko.add(best_j)
            tr_text = str(ko[best_j]["text"]).strip()
            if tr_text and _normalize_lyrics_echo(tr_text) != _normalize_lyrics_echo(lines[i]["text"]):
                lines[i]["tr"] = tr_text
    return lines


def _yt_cc_base_lang(lang: Any) -> str:
    code = str(lang or "").strip().lower().replace("_", "-")
    if not code:
        return ""
    if code.startswith("ja"):
        return "ja"
    if code.startswith("en"):
        return "en"
    if code.startswith("zh"):
        return "zh-CN"
    if code.startswith("ko"):
        return "ko"
    return ""


def build_youtube_cc_payload(
    original_cues: Sequence[Dict[str, Any]],
    korean_cues: Sequence[Dict[str, Any]],
    *,
    original_lang: str = "",
    ko_lang: str = "",
    duration: Any = None,
) -> Dict[str, Any]:
    """Bot UI 16.6: 원문·한국어 사람 자막 큐를 가사 응답 `{ok, found, synced, lines, plain, source: "youtube-cc"}` 로 만든다.

    - 원문 + ko 둘 다 → 원문 줄 아래 사람 번역 tr · translation_provider: "youtube-cc"
    - ko 만 → 한국어 싱크 가사만 (이미 한국어라 번역 불필요)
    - 원문만 → 원문 싱크 가사만 (기계 번역은 사용자가 [번역] 을 켤 때만 attach_lyrics_translation 이 단다)
    """
    orig = _yt_cc_dedupe_cues(original_cues)
    ko = _yt_cc_dedupe_cues(korean_cues)
    dur = coerce_lyrics_duration(duration)
    if orig and ko:
        lines = pair_youtube_captions(orig, ko)
        plain = "\n".join(line["text"] for line in lines)
        payload: Dict[str, Any] = {
            "ok": True,
            "found": True,
            "synced": bool(lines),
            "lines": lines,
            "plain": plain,
            "source": "youtube-cc",
            "duration": dur,
            "cc_lang": original_lang or "original",
            "detected_lang": _yt_cc_base_lang(original_lang) or detect_lyrics_language(plain),
        }
        has_tr = any(str(line.get("tr") or "").strip() for line in lines)
        if has_tr:
            payload["translated"] = True
            payload["target_lang"] = LYRICS_TRANSLATE_TARGET
            payload["translation_provider"] = "youtube-cc"
        return payload
    if ko:
        lines = [{"time": cue["start"], "text": cue["text"]} for cue in ko]
        return {
            "ok": True,
            "found": True,
            "synced": bool(lines),
            "lines": lines,
            "plain": "\n".join(line["text"] for line in lines),
            "source": "youtube-cc",
            "duration": dur,
            "cc_lang": ko_lang or "ko",
            "detected_lang": "ko",
            "cc_ko_only": True,
        }
    if orig:
        lines = [{"time": cue["start"], "text": cue["text"]} for cue in orig]
        plain = "\n".join(line["text"] for line in lines)
        return {
            "ok": True,
            "found": True,
            "synced": bool(lines),
            "lines": lines,
            "plain": plain,
            "source": "youtube-cc",
            "duration": dur,
            "cc_lang": original_lang or "",
            "detected_lang": _yt_cc_base_lang(original_lang) or detect_lyrics_language(plain),
        }
    return _empty_lyrics_result("youtube-cc")


# ---------------------------------------------------------------------------
# Bot UI 17.2: ko 수동 자막(사람 한국어 번역 · 0.00초 싱크) + 외부 원문 싱크 가사(큰 글씨 원문)
# ---------------------------------------------------------------------------
def _is_youtube_cc_ko_only_payload(payload: Any) -> bool:
    """YouTube 수동 자막이 **한국어(ko) 하나뿐**인 결과인지 — 원문 자막 트랙도 없고 사람 번역 짝(tr)도 없다."""
    if not isinstance(payload, dict) or not payload.get("found"):
        return False
    if str(payload.get("source") or "") != "youtube-cc":
        return False
    if payload.get("translation_provider") == "youtube-cc":
        return False
    lines = payload.get("lines") if isinstance(payload.get("lines"), list) else []
    if any(isinstance(line, dict) and str(line.get("tr") or "").strip() for line in lines):
        return False
    if payload.get("cc_ko_only"):
        return True
    return _yt_cc_base_lang(payload.get("cc_lang")) == "ko" or payload.get("detected_lang") == "ko"


def lyrics_title_looks_japanese_or_foreign(title: Any) -> bool:
    """제목에 일본어 가나·한자(`神のまにまに` · `抜錨` …)가 있으면 일본어·외국어 원곡으로 본다."""
    return bool(_YT_CC_JAPANESE_TITLE_RE.search(str(title or "")))


def _lyrics_lines_primary_language(lines: Any) -> str:
    """싱크 가사 줄들의 주 언어 — 'ko' · 'ja' · 'en' · 'zh-CN' · 'unknown'."""
    counts: Dict[str, int] = {}
    if isinstance(lines, (list, tuple)):
        for line in lines:
            if not isinstance(line, dict):
                continue
            lang = classify_lyrics_line(line.get("text"))
            if lang:
                counts[lang] = counts.get(lang, 0) + 1
    if not counts:
        return "unknown"
    priority = {"ja": 0, "en": 1, "zh-CN": 2, "ko": 3}
    return max(counts, key=lambda key: (counts[key], -priority.get(key, 9)))


def _lyrics_header_names(candidates: Any = None, title: Any = "", artist: Any = "") -> List[str]:
    """원문 가사 머리줄(제목·가수)을 걷어 낼 때 쓸 이름 목록 — 유튜브 제목·아티스트 + 검색 후보."""
    names: List[str] = []
    for value in (title, artist):
        text = str(value or "").strip()
        if text:
            names.append(text)
    if isinstance(candidates, (list, tuple)):
        for pair in candidates:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                for value in pair[:2]:
                    text = str(value or "").strip()
                    if text:
                        names.append(text)
    return list(dict.fromkeys(names))


def _yt_cc_norm_header(text: Any) -> str:
    return re.sub(r"[\s\[\]\(\)（）【】「」『』·・\-_/|:：]+", "", str(text or "")).casefold()


def _strip_youtube_cc_original_headers(
    lines: Sequence[Dict[str, Any]],
    *,
    title: Any = "",
    artist: Any = "",
    header_names: Optional[Sequence[Any]] = None,
) -> List[Dict[str, Any]]:
    """LRCLIB · NetEase · QQ 원문 싱크 가사의 **앞부분** 크레딧·제목·가수 머리줄을 걷어 낸다.

    예: `神のまにまに` · `Dancing Dolls` · `작곡: …` / `作詞：…` — 앞에서부터만 걷어 내고
    곡 중간의 같은 가사(예: 후렴 `神のまにまに`)는 건드리지 않는다.
    """
    cleaned: List[Dict[str, Any]] = []
    for item in lines or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        raw_time = item.get("time", item.get("start"))
        if not text or raw_time is None or isinstance(raw_time, bool):
            continue
        try:
            stamp = float(raw_time)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(stamp):
            continue
        if (
            _LYRICS_CREDIT_LINE_RE.match(text)
            or _YT_CC_CREDIT_RE.match(text)
            or _YT_CC_ORIGINAL_HEADER_CREDIT_RE.match(text)
            or _lyrics_text_has_fan_cover_credit(text)
            or _yt_cc_is_noise_text(text)
        ):
            continue
        cleaned.append({"time": round(max(0.0, stamp), 3), "text": text})
    cleaned.sort(key=lambda line: line["time"])
    if not cleaned:
        return []
    name_keys: List[str] = []
    for raw_name in list(header_names or []) + [title, artist]:
        key = _yt_cc_norm_header(raw_name)
        if len(key) >= 2 and key not in name_keys:
            name_keys.append(key)
    limit = min(len(cleaned), 8)
    start = 0
    while start < limit:
        item = cleaned[start]
        text = item["text"]
        norm = _yt_cc_norm_header(text)
        is_header = False
        if norm:
            for key in name_keys:
                if norm == key or (len(norm) >= 2 and (norm in key or key in norm) and len(norm) <= len(key) + 12):
                    is_header = True
                    break
        if not is_header and _YT_CC_ORIGINAL_HEADER_CREDIT_RE.match(text):
            is_header = True
        if not is_header and _YT_CC_LATIN_NAME_HEADER_RE.match(text) and len(text.split()) <= 4:
            # 0.00초 근처에 같은 시각으로 여러 줄이 붙은 LRC 머리 블록(제목 · 가수 이름 등)
            same_time_others = sum(
                1
                for other_idx, other in enumerate(cleaned[:limit])
                if other_idx != start and abs(other["time"] - item["time"]) <= 0.05
            )
            if same_time_others >= 1 and item["time"] <= 0.5:
                is_header = True
        if not is_header:
            break
        start += 1
    return cleaned[start:]


def _yt_cc_min_matched_lines(total: int) -> int:
    """Bot UI 17.2: 원문 결합을 받아들이는 최소 매칭 줄 수 — 비율 45% 이상, 2~3줄짜리는 사실상 전부."""
    if total <= 0:
        return 1
    return max(int(math.ceil(total * YT_CC_PAIR_MIN_MATCH_RATIO)), min(3, total))


def _yt_cc_median(values: Sequence[float]) -> float:
    ordered = sorted(float(value) for value in values)
    count = len(ordered)
    if count == 0:
        return 0.0
    mid = count // 2
    if count % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _yt_cc_offset_support(
    orig: Sequence[Dict[str, Any]], ko: Sequence[Dict[str, Any]], dt: float, tolerance: float
) -> Tuple[int, float]:
    """후보 이동량 dt 에서 ko 큐가 원문 줄과 순서대로 맞는 개수와 오차 합 (빠른 후보 점수)."""
    j = 0
    count = 0
    error_sum = 0.0
    total = len(orig)
    for cue in ko:
        target = cue["time"] - dt
        while j < total and orig[j]["time"] < target - tolerance:
            j += 1
        best_err: Optional[float] = None
        best_j = j
        k = j
        while k < total and orig[k]["time"] <= target + tolerance:
            err = abs(orig[k]["time"] - target)
            if best_err is None or err < best_err:
                best_err = err
                best_j = k
            k += 1
        if best_err is not None:
            count += 1
            error_sum += best_err
            j = best_j + 1
    return count, -error_sum


def _yt_cc_align_monotonic(
    orig: Sequence[Dict[str, Any]], ko: Sequence[Dict[str, Any]], dt: float, tolerance: float
) -> List[Tuple[int, int]]:
    """고정 이동량 dt 에서 순서를 지키는 최대 매칭 (ko 인덱스 → orig 인덱스) DP."""
    m = len(ko)
    n = len(orig)
    if m == 0 or n == 0:
        return []
    dp = [[0.0] * (n + 1) for _ in range(m + 1)]
    choice = [[0] * (n + 1) for _ in range(m + 1)]
    for i in range(1, m + 1):
        ko_time = ko[i - 1]["time"]
        row = dp[i]
        prev_row = dp[i - 1]
        choice_row = choice[i]
        for j in range(1, n + 1):
            best = prev_row[j]
            picked = 2  # ko 큐 건너뜀
            if row[j - 1] > best:
                best = row[j - 1]
                picked = 3  # 원문 줄 건너뜀
            err = abs(ko_time - (orig[j - 1]["time"] + dt))
            if err <= tolerance:
                reward = 1.0 + (1.0 - err / tolerance) * 0.5
                cand = prev_row[j - 1] + reward
                if cand > best + 1e-9:
                    best = cand
                    picked = 1
            row[j] = best
            choice_row[j] = picked
    pairs: List[Tuple[int, int]] = []
    i, j = m, n
    while i > 0 and j > 0:
        picked = choice[i][j]
        if picked == 1:
            pairs.append((i - 1, j - 1))
            i -= 1
            j -= 1
        elif picked == 2:
            i -= 1
        elif picked == 3:
            j -= 1
        else:
            break
    pairs.reverse()
    return pairs


def pair_original_with_ko_cc(
    original_lines: Sequence[Dict[str, Any]],
    ko_lines: Sequence[Dict[str, Any]],
    *,
    title: Any = "",
    artist: Any = "",
    header_names: Optional[Sequence[Any]] = None,
    tolerance: float = YT_CC_PAIR_TIME_TOLERANCE_SECONDS,
) -> List[Dict[str, Any]]:
    """Bot UI 17.2: ko 수동 자막(0.00초 타임스탬프)에 외부 원문 싱크 가사를 offset 정렬로 짝지어
    `[{time: ko_time, text: orig_text, tr: ko_text}]` 를 만든다.

    - ko 큐 시각은 그대로 유지한다 (유튜브 수동 자막 0.00초 싱크).
    - 원문 머리줄(제목 · 가수 · 크레딧)은 먼저 걷어 낸다.
    - 곡 시작이 2~5초 달라도 median 이동량(dt) 과 순서 지키기 DP 로 맞춘다.
    - 매칭이 부족하면(비율 < YT_CC_PAIR_MIN_MATCH_RATIO) 빈 목록 → 호출부가 ko 자막 단독으로 폴백.
    """
    ko: List[Dict[str, Any]] = []
    for item in ko_lines or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        raw_time = item.get("time", item.get("start"))
        if not text or raw_time is None or isinstance(raw_time, bool):
            continue
        try:
            stamp = float(raw_time)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(stamp):
            continue
        ko.append({"time": round(max(0.0, stamp), 3), "text": text})
    ko.sort(key=lambda line: line["time"])
    if not ko:
        return []
    orig = _strip_youtube_cc_original_headers(
        original_lines, title=title, artist=artist, header_names=header_names
    )
    if not orig:
        return []
    tol = max(0.25, float(tolerance or YT_CC_PAIR_TIME_TOLERANCE_SECONDS))
    candidates: Set[float] = set()
    for i in range(min(len(ko), 5)):
        for j in range(min(len(orig), 10)):
            candidates.add(round(ko[i]["time"] - orig[j]["time"], 3))
    for i in range(max(0, len(ko) - 5), len(ko)):
        for j in range(max(0, len(orig) - 10), len(orig)):
            candidates.add(round(ko[i]["time"] - orig[j]["time"], 3))
    if len(ko) == len(orig):
        candidates.add(
            round(_yt_cc_median([ko[i]["time"] - orig[i]["time"] for i in range(len(ko))]), 3)
        )
    ranked = sorted(
        candidates,
        key=lambda dt: _yt_cc_offset_support(orig, ko, dt, tol),
        reverse=True,
    )[:6]
    best_pairs: List[Tuple[int, int]] = []
    best_key: Tuple[int, float] = (-1, float("-inf"))
    best_dt: float = 0.0
    for dt in ranked:
        pairs = _yt_cc_align_monotonic(orig, ko, dt, tol)
        used_dt = dt
        if pairs:
            used_dt = round(_yt_cc_median([ko[i]["time"] - orig[j]["time"] for i, j in pairs]), 3)
            pairs = _yt_cc_align_monotonic(orig, ko, used_dt, tol)
        if not pairs:
            continue
        error_sum = sum(abs(ko[i]["time"] - (orig[j]["time"] + used_dt)) for i, j in pairs)
        score_key = (len(pairs), -error_sum)
        if score_key > best_key:
            best_key = score_key
            best_pairs = pairs
            best_dt = used_dt
    required = _yt_cc_min_matched_lines(len(ko))
    if len(best_pairs) < required:
        return []
    matched = {i: j for i, j in best_pairs}
    matched_indices = sorted(matched)
    result: List[Dict[str, Any]] = []
    # Bot UI 17.4: 쪼개진 짝 없는 ko cue 를 직전 매칭 일본어 줄의 tr 에 합치기 위한 상태
    last_matched_cue_time: Optional[float] = None
    last_matched_orig_index: int = -1
    for i, cue in enumerate(ko):
        j = matched.get(i)
        if j is None:
            merged = False
            if result and last_matched_cue_time is not None:
                gap = cue["time"] - last_matched_cue_time
                next_matched = next(
                    (idx for idx in matched_indices if idx > i), None
                )
                next_matched_time = (
                    ko[next_matched]["time"] if next_matched is not None else None
                )
                before_next = next_matched_time is None or cue["time"] < next_matched_time
                # "자기 원문 줄이 없음" — 직전~다음 매칭 원문 사이에 있는 짝 없는 원문 줄 중
                # 이 cue 의 정렬 시각 근처(±tol)에 걸리는 줄이 없어야 한다
                has_own_orig = False
                next_orig_index = (
                    matched[next_matched] if next_matched is not None else len(orig)
                )
                aligned_time = cue["time"] - best_dt
                for orig_index in range(last_matched_orig_index + 1, next_orig_index):
                    try:
                        orig_time = float(orig[orig_index]["time"])
                    except (TypeError, ValueError, IndexError):
                        continue
                    if abs(orig_time - aligned_time) <= tol:
                        has_own_orig = True
                        break
                if (
                    gap <= YT_CC_ORPHAN_KO_MERGE_GAP_SECONDS
                    and before_next
                    and not has_own_orig
                    and result
                ):
                    prev_line = result[-1]
                    prev_text = str(prev_line.get("text") or "").strip()
                    orphan_text = str(cue["text"]).strip()
                    orphan_norm = _normalize_lyrics_echo(orphan_text)
                    prev_tr = str(prev_line.get("tr") or "").strip()
                    # 직전 줄에 이미 같은 한국어가 붙어 있으면 중복으로 붙이지 않는다
                    if (
                        prev_text
                        and orphan_norm
                        and orphan_norm not in _normalize_lyrics_echo(prev_tr)
                        and orphan_norm != _normalize_lyrics_echo(prev_text)
                    ):
                        prev_line["tr"] = (
                            f"{prev_tr} {orphan_text}".strip() if prev_tr else orphan_text
                        )
                        merged = True
            if not merged:
                result.append({"time": cue["time"], "text": cue["text"]})
            continue
        last_matched_cue_time = cue["time"]
        last_matched_orig_index = j
        orig_text = str(orig[j]["text"]).strip()
        line: Dict[str, Any] = {"time": cue["time"], "text": orig_text}
        if _normalize_lyrics_echo(orig_text) != _normalize_lyrics_echo(cue["text"]):
            line["tr"] = cue["text"]
        result.append(line)
    return result


def merge_youtube_cc_ko_with_original(
    cc_payload: Dict[str, Any],
    original_payload: Dict[str, Any],
    *,
    title: Any = "",
    artist: Any = "",
    header_names: Optional[Sequence[Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Bot UI 17.2: ko 수동 자막 단독 결과 + 외부 원문 싱크 가사 → 원문(큰 글씨) + 사람 한국어 번역(tr) 결합.

    - 한국어 원곡(LRCLIB · NetEase · QQ 주 언어가 ko)은 절대 건드리지 않는다 (None).
    - 원문이 외국어(ja · en · zh-CN) 이거나 제목이 일본어·외국어 표기일 때만 결합한다.
    - 결합 결과는 `source: "youtube-cc"` · `translation_provider: "youtube-cc"` · `translated: True`.
    """
    if not _is_youtube_cc_ko_only_payload(cc_payload):
        return None
    if not isinstance(original_payload, dict) or not original_payload.get("found"):
        return None
    if not original_payload.get("synced"):
        return None
    orig_lines = original_payload.get("lines")
    if not isinstance(orig_lines, list) or not orig_lines:
        return None
    orig_lang = _lyrics_lines_primary_language(orig_lines)
    if orig_lang == "ko":
        return None
    title_foreign = lyrics_title_looks_japanese_or_foreign(title)
    if orig_lang not in ("ja", "en", "zh-CN") and not title_foreign:
        return None
    ko_lines = cc_payload.get("lines")
    if not isinstance(ko_lines, list) or not ko_lines:
        return None
    paired = pair_original_with_ko_cc(
        orig_lines, ko_lines, title=title, artist=artist, header_names=header_names
    )
    if not paired:
        return None
    matched = sum(1 for line in paired if str(line.get("tr") or "").strip())
    if matched < _yt_cc_min_matched_lines(len(ko_lines)):
        return None
    plain = "\n".join(str(line.get("text") or "") for line in paired)
    detected = orig_lang if orig_lang in ("ja", "en", "zh-CN") else detect_lyrics_language(plain)
    return {
        "ok": True,
        "found": True,
        "synced": True,
        "lines": paired,
        "plain": plain,
        "source": "youtube-cc",
        "duration": cc_payload.get("duration") or original_payload.get("duration"),
        "cc_lang": cc_payload.get("cc_lang") or "ko",
        "detected_lang": detected,
        "translated": True,
        "target_lang": LYRICS_TRANSLATE_TARGET,
        "translation_provider": "youtube-cc",
        "hybrid_original_source": str(original_payload.get("source") or ""),
    }


def _yt_cc_pick_subtitle_format(subtitles: Any, lang: str) -> Dict[str, str]:
    """yt-dlp `subtitles[lang]` 형식 목록에서 가장 읽기 좋은 형식(json3 > vtt > srv3 > srt > ttml) 하나를 고른다."""
    formats = subtitles.get(lang) if isinstance(subtitles, dict) else None
    if not isinstance(formats, list):
        return {}
    by_ext: Dict[str, Dict[str, str]] = {}
    for item in formats:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        ext = str(item.get("ext") or "").strip().lower()
        if url and ext not in by_ext:
            by_ext[ext] = {"url": url, "ext": ext}
    for ext in YT_CC_FORMAT_PREFERENCE:
        if ext in by_ext:
            return by_ext[ext]
    if by_ext:
        return by_ext[next(iter(by_ext))]
    return {}


def _yt_cc_pick_subtitles_from_info(info: Any) -> Dict[str, Dict[str, str]]:
    """yt-dlp `info["subtitles"]`(수동 자막만)에서 `{언어코드: {url, ext}}` 를 고른다."""
    if not isinstance(info, dict):
        return {}
    subtitles = info.get("subtitles")
    if not isinstance(subtitles, dict):
        return {}
    picked: Dict[str, Dict[str, str]] = {}
    for lang in subtitles.keys():
        lang_text = str(lang or "").strip()
        if not lang_text or lang_text.lower() in ("live_chat", "live_chat_replay"):
            continue
        chosen = _yt_cc_pick_subtitle_format(subtitles, lang_text)
        if chosen:
            picked[lang_text] = chosen
    return picked


# Bot UI 17.3: yt-dlp 수동 자막 프로브가 왜 비었는지 호출부가 읽을 수 있게 영상별로 잠깐 기록한다
#   (예외·타임아웃으로 실패한 경우는 degraded=True → 30분 "수동 자막 없음" 캐시로 굳히지 않는다)
_YT_CC_PROBE_DIAG_MAX = 32
_YT_CC_PROBE_DIAG: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_YT_CC_PROBE_DIAG_LOCK = threading.Lock()


def _yt_cc_record_probe_diag(video_id: str, *, degraded: bool, reason: str = "") -> None:
    vid = str(video_id or "").strip()
    if not vid:
        return
    with _YT_CC_PROBE_DIAG_LOCK:
        if not degraded and not str(reason or "").strip():
            # 성공은 따로 남기지 않는다 — 이전에 남은 실패 기록만 지운다
            _YT_CC_PROBE_DIAG.pop(vid, None)
            return
        _YT_CC_PROBE_DIAG[vid] = {
            "degraded": bool(degraded),
            "reason": str(reason or "").strip()[:240],
        }
        _YT_CC_PROBE_DIAG.move_to_end(vid)
        while len(_YT_CC_PROBE_DIAG) > _YT_CC_PROBE_DIAG_MAX:
            _YT_CC_PROBE_DIAG.popitem(last=False)


def _yt_cc_take_probe_diag(video_id: str) -> Optional[Dict[str, Any]]:
    vid = str(video_id or "").strip()
    if not vid:
        return None
    with _YT_CC_PROBE_DIAG_LOCK:
        return _YT_CC_PROBE_DIAG.pop(vid, None)


def _youtube_cc_probe_subtitles(video_id: str) -> Dict[str, Dict[str, str]]:
    """Bot UI 16.6/16.8/17.1/17.3: yt-dlp 로 영상의 **수동 자막(subtitles)** URL 목록만 읽는다 (블로킹 · asyncio.to_thread 에서 호출).

    Bot UI 16.8: Piped API 가 실패했을 때 쓰는 2차 폴백이다. 자동 생성 자막(automatic_captions)은
    음성 인식이라 가사로 쓰지 않는다.
    Bot UI 17.1/17.2: yt-dlp 를 가벼운 옵션(--dump-single-json --skip-download --no-warnings 와 같은 경량 경로)으로 부르고,
    기본 클라이언트가 실패하거나 막히면(예외 · 빈 자막) `--extractor-args youtube:player_client=visionos` 로
    한 번 더 시도한다 (성빈 님 S22+ Termux 에서 visionos player API JSON 이 정상 추출되는 것을 확인).
    Bot UI 17.2: 호출부 상한을 14.0초로 늘려 S22+ Termux 실측 9~12초 추출도 놓치지 않는다.
    Bot UI 17.3: 실패하면 예외 메시지·수동/자동 자막 개수를 한 줄로 남기고, 실패 이유를 `_yt_cc_take_probe_diag()` 로 넘긴다.
    """
    try:
        import yt_dlp
    except Exception as exc:
        logger.warning("YouTube 자막 yt-dlp 조회 실패(%s): yt_dlp 모듈 없음 (%s)", video_id, type(exc).__name__)
        _yt_cc_record_probe_diag(video_id, degraded=True, reason="yt_dlp 모듈 없음 (" + type(exc).__name__ + ")")
        return {}
    base_options = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "ignoreconfig": True,
        "nocheckcertificate": True,
        "socket_timeout": 3,
    }
    last_error = ""
    last_info: Any = None
    for player_client in (None, YT_CC_YTDLP_PLAYER_CLIENT_FALLBACK):
        options = dict(base_options)
        if player_client:
            options["extractor_args"] = {"youtube": {"player_client": [player_client]}}
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info("https://www.youtube.com/watch?v=" + video_id, download=False)
        except Exception as exc:
            last_error = type(exc).__name__ + ": " + str(exc).replace("\n", " ")[:140]
            logger.warning(
                "YouTube 자막 yt-dlp 조회 실패(%s): %s%s — %s",
                video_id,
                type(exc).__name__,
                "" if player_client else " → visionos 로 재시도",
                str(exc).replace("\n", " ")[:140],
            )
            logger.debug("YouTube 자막 목록 조회 실패 상세", exc_info=True)
            continue
        last_info = info
        picked = _yt_cc_pick_subtitles_from_info(info)
        if picked:
            if player_client:
                logger.info(
                    "YouTube 자막 yt-dlp visionos 클라이언트 조회 성공: %s (%s)",
                    video_id,
                    ", ".join(sorted(picked)),
                )
            _yt_cc_record_probe_diag(video_id, degraded=False)
            return picked
        if not player_client:
            logger.warning("YouTube 자막 yt-dlp 기본 조회에 수동 자막 없음(%s) → visionos 로 재시도", video_id)
    # Bot UI 17.3: 두 클라이언트 모두 실패·빈 자막 — 이유를 한 줄로 남긴다 (전부 예외면 degraded=True → 부정 캐시 금지)
    auto_count = 0
    manual_keys: List[str] = []
    if isinstance(last_info, dict):
        auto = last_info.get("automatic_captions")
        if isinstance(auto, dict):
            auto_count = len(auto)
        manual = last_info.get("subtitles")
        if isinstance(manual, dict):
            manual_keys = sorted(str(k) for k in manual.keys())
    if last_error and not isinstance(last_info, dict):
        reason = last_error
        degraded = True
    elif manual_keys:
        reason = "수동 자막 키 [" + ",".join(manual_keys[:4]) + "] 에 URL·형식 없음"
        degraded = True
    else:
        reason = "수동 자막 없음 (자동 생성 자막 %d개만 있음)" % auto_count
        if last_error:
            reason += " · 다른 클라이언트 오류: " + last_error
        degraded = False
    logger.warning("YouTube 자막 yt-dlp 수동 자막 없음(%s): %s", video_id, reason)
    _yt_cc_record_probe_diag(video_id, degraded=degraded, reason=reason)
    return {}


def _yt_cc_ext_from_mime(mime_type: Any) -> str:
    """Piped 자막 `mimeType`(application/ttml+xml · text/vtt · application/json …)을 확장자 힌트로 바꾼다."""
    mime = str(mime_type or "").strip().lower()
    if "json" in mime:
        return "json3"
    if "srt" in mime:
        return "srt"
    if "vtt" in mime:
        return "vtt"
    if "ttml" in mime or "xml" in mime:
        return "ttml"
    return "vtt"


def _yt_cc_piped_subtitles_from_payload(data: Any) -> Dict[str, Dict[str, str]]:
    """Bot UI 16.8: Piped `/streams/<video_id>` JSON 의 subtitles 배열에서 **수동 자막(autoGenerated is False)** 만

    골라 yt-dlp `subtitles` 와 같은 `{언어코드: {url, ext}}` 모양으로 돌려준다. 자동 생성 자막(ASR)은 제외.
    """
    if not isinstance(data, dict):
        return {}
    items = data.get("subtitles")
    if not isinstance(items, list):
        return {}
    grouped: Dict[str, List[Dict[str, str]]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("autoGenerated") is not False:   # 명시적 False(사람이 올린 수동 자막)만 사용
            continue
        url = str(item.get("url") or "").strip()
        code = str(item.get("code") or item.get("lang") or "").strip()
        if not url or not code or not url.startswith(("http://", "https://")):
            continue
        if code.lower() in ("live_chat", "live_chat_replay", "comments"):
            continue
        grouped.setdefault(code, []).append({
            "url": url,
            "ext": _yt_cc_ext_from_mime(item.get("mimeType") or item.get("mime_type")),
        })
    picked: Dict[str, Dict[str, str]] = {}
    for code, formats in grouped.items():
        chosen = _yt_cc_pick_subtitle_format({code: formats}, code)
        if chosen:
            picked[code] = chosen
    return picked


async def _youtube_cc_probe_subtitles_piped(video_id: str) -> Dict[str, Dict[str, str]]:
    """Bot UI 16.8: Piped API 로 수동 자막 목록만 빠르게 읽는다 (yt-dlp 파이썬 프로세스 없음 · 3.5초 타임아웃).

    실패하면 한 줄 경고를 남기고 빈 dict — 호출부가 yt-dlp 폴백으로 넘어간다.
    """
    timeout = aiohttp.ClientTimeout(total=YT_CC_PIPED_TIMEOUT_SECONDS)
    headers = {"Accept": "application/json", "User-Agent": YT_CC_USER_AGENT}
    vid = urllib.parse.quote(str(video_id or ""), safe="")
    for base in YT_CC_PIPED_INSTANCES:
        url = base.rstrip("/") + "/streams/" + vid
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers=headers) as response:
                    if response.status != 200:
                        logger.warning("YouTube 자막 Piped 조회 실패(%s): HTTP %s (%s)", video_id, response.status, base)
                        continue
                    data = await response.json(content_type=None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("YouTube 자막 Piped 조회 실패(%s): %s (%s)", video_id, type(exc).__name__, base)
            continue
        subtitles = _yt_cc_piped_subtitles_from_payload(data)
        if subtitles:
            return subtitles
        logger.warning("YouTube 자막 Piped 응답에 수동 자막 없음: %s (%s)", video_id, base)
    return {}


def _yt_cc_find_lang(subtitles: Dict[str, Any], base: str) -> str:
    """`ko` · `ko-KR` · `ja-JP` · `en-US` · `en-GB` · `zh-Hans` 처럼 BCP-47 변형이 있는 키를

    기본 언어 코드로 찾는다 — 대표 지역 코드를 먼저 보고, 나머지는 짧은 코드 → 사전순으로 고른다.
    """
    if not isinstance(subtitles, dict) or not subtitles:
        return ""
    low: Dict[str, str] = {}
    for key in subtitles:
        norm = str(key or "").strip().lower().replace("_", "-")
        if norm and norm not in low:
            low[norm] = str(key)
    base_low = str(base or "").strip().lower().replace("_", "-")
    if not base_low:
        return ""
    if base_low == "ko":
        preferred = ["ko", "ko-kr"]
    elif base_low == "ja":
        preferred = ["ja", "ja-jp"]
    elif base_low == "en":
        preferred = ["en", "en-us", "en-gb", "en-au", "en-ca"]
    elif base_low in ("zh", "zh-cn", "zh-hans"):
        preferred = ["zh-hans", "zh-cn", "zh", "zh-sg", "zh-hant", "zh-tw"]
    else:
        preferred = [base_low]
    for code in preferred:
        if code in low:
            return low[code]
    base_head = base_low.split("-")[0]
    variants = sorted(
        (code for code in low if code.startswith(base_head + "-") or code == base_head),
        key=lambda item: (len(item), item),
    )
    if variants:
        return low[variants[0]]
    return ""


def _yt_cc_select_languages(subtitles: Dict[str, Any]) -> Dict[str, str]:
    """수동 자막 중 한국어(ko, ko-KR …) + 원문(ja → en → zh → 기타 비한국어) 언어 코드를 고른다."""
    if not isinstance(subtitles, dict) or not subtitles:
        return {"ko": "", "original": ""}
    ko_lang = _yt_cc_find_lang(subtitles, "ko")
    original_lang = ""
    for base in ("ja", "en", "zh"):
        cand = _yt_cc_find_lang(subtitles, base)
        if cand and cand != ko_lang:
            original_lang = cand
            break
    if not original_lang:
        for code in sorted((str(key) for key in subtitles.keys()), key=lambda s: s.lower()):
            low = code.lower().replace("_", "-")
            if code == ko_lang or low == "ko" or low.startswith("ko-"):
                continue
            if low in ("live_chat", "live_chat_replay", "comments"):
                continue
            original_lang = code
            break
    return {"ko": ko_lang, "original": original_lang}


async def _yt_cc_http_get_text(url: str) -> str:
    timeout = aiohttp.ClientTimeout(total=YT_CC_SUBTITLE_FETCH_TIMEOUT_SECONDS)
    headers = {"Accept": "*/*", "User-Agent": YT_CC_USER_AGENT}
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, headers=headers, allow_redirects=True) as response:
                if response.status != 200:
                    return ""
                raw = await response.content.read(YT_CC_MAX_CAPTION_BYTES + 1)
                if len(raw) > YT_CC_MAX_CAPTION_BYTES:
                    return ""
                return raw.decode("utf-8", errors="replace")
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("YouTube 자막 다운로드 실패(무시)", exc_info=True)
        return ""


async def fetch_youtube_cc_lyrics(
    video_id: Any, *, duration: Any = None, ytdlp_fallback: bool = True
) -> Dict[str, Any]:
    """Bot UI 16.6/16.9/17.1: YouTube 수동 자막(CC)으로 싱크 가사를 찾는다 — 사람이 올린 원문 + 한국어 번역.

    1) Bot UI 16.8/17.1/17.2: Piped API(/streams/<id>, 2.0초)로 수동 자막 목록을 먼저 읽고, 실패·예외·수동 자막 없음이면
       **즉시** yt-dlp(14초 · 기본 클라이언트 실패 시 youtube:player_client=visionos 재시도)로 폴백한다
       (자동 생성 자막 automatic_captions / autoGenerated: True 는 쓰지 않는다).
       Bot UI 17.1: fetch_lyrics 는 ytdlp_fallback=True 로 불러 폰 Termux 에서 직접 수동 자막을 추출한다
       (성빈 님 S22+ Termux 의 yt-dlp 가 실제로 ko 수동 자막을 추출하는 것을 확인).
    2) ko 와 원문(ja 우선 → en → 기타)을 함께 받아 시간 겹침으로 짝지으면 원문 줄 아래에 사람 번역(tr)을 단다
       (`translation_provider: "youtube-cc"` — 기계 번역을 거치지 않는다).
    3) ko 만 있으면 ko 자막만, 원문만 있으면 원문 자막만 싱크 가사로 돌려준다 (번역은 [번역] 토글 때만).
    성공하면 어느 쪽(Piped / yt-dlp)에서 자막을 얻었는지 한 줄 정보 로그로 남긴다.
    실패·자막 없음·타임아웃(전체 ≤18초)은 예외 없이 `{ok: True, found: False, source: "youtube-cc"}` 로 끝난다.
    결과는 영상 ID별 LRU 캐시(최대 40개 · 찾음 6시간 · 없음 30분 — 타임아웃·예외로 실패한 경우는 기억하지 않는다)에 기억한다.
    """
    vid = extract_youtube_video_id(video_id)
    if not vid:
        return _empty_lyrics_result("youtube-cc")
    cached = _YT_CC_CACHE.get(vid)
    if cached is not None:
        return cached
    dur = coerce_lyrics_duration(duration)
    payload: Dict[str, Any] = _empty_lyrics_result("youtube-cc")
    cc_degraded = False

    async def _work() -> Dict[str, Any]:
        nonlocal cc_degraded
        # Bot UI 16.8/17.1/17.2: Piped 경량 조회(2.0초) 먼저 → 실패·예외·수동 자막 없음이면 즉시 yt-dlp 폴백(14초)
        via = "piped"
        try:
            subtitles = await _youtube_cc_probe_subtitles_piped(vid)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            cc_degraded = True
            logger.warning(
                "YouTube 자막 Piped 조회 예외(%s): %s → yt-dlp 폴백", vid, type(exc).__name__
            )
            subtitles = {}
        if not subtitles and ytdlp_fallback:
            via = "yt-dlp"
            _yt_cc_take_probe_diag(vid)   # Bot UI 17.3: 이전 호출이 남긴 진단 기록 정리
            timed_out = False
            try:
                subtitles = await asyncio.wait_for(
                    asyncio.to_thread(_youtube_cc_probe_subtitles, vid),
                    timeout=YT_CC_YTDLP_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                timed_out = True
                cc_degraded = True
                logger.warning("YouTube 자막 yt-dlp 폴백 시간 초과(%s): %.1f초", vid, YT_CC_YTDLP_TIMEOUT_SECONDS)
                subtitles = {}
            except Exception as exc:
                cc_degraded = True
                logger.warning(
                    "YouTube 자막 yt-dlp 폴백 실패(%s): %s — %s",
                    vid,
                    type(exc).__name__,
                    str(exc).replace("\n", " ")[:140],
                )
                subtitles = {}
            if not timed_out and not subtitles:
                # Bot UI 17.3: 예외·오류로 비었으면 degraded=True — 30분 "수동 자막 없음" 캐시로 굳히지 않고
                #   다음 요청에서 yt-dlp 를 다시 시도한다 (실패 이유는 프로브가 한 줄 경고로 이미 남김).
                diag = _yt_cc_take_probe_diag(vid)
                if diag and diag.get("degraded"):
                    cc_degraded = True
        if not subtitles:
            return _empty_lyrics_result("youtube-cc")
        langs = _yt_cc_select_languages(subtitles)
        tasks: "OrderedDict[str, Any]" = OrderedDict()
        if langs["original"] and subtitles.get(langs["original"], {}).get("url"):
            tasks["original"] = _yt_cc_http_get_text(subtitles[langs["original"]]["url"])
        if langs["ko"] and subtitles.get(langs["ko"], {}).get("url"):
            tasks["ko"] = _yt_cc_http_get_text(subtitles[langs["ko"]]["url"])
        if not tasks:
            return _empty_lyrics_result("youtube-cc")
        texts = await asyncio.gather(*tasks.values(), return_exceptions=True)
        files: Dict[str, str] = {}
        for key, value in zip(tasks.keys(), texts):
            files[key] = value if isinstance(value, str) else ""
        original_fmt = subtitles.get(langs["original"], {}).get("ext", "") if langs["original"] else ""
        ko_fmt = subtitles.get(langs["ko"], {}).get("ext", "") if langs["ko"] else ""
        original_cues = parse_youtube_captions(files.get("original", ""), original_fmt) if files.get("original") else []
        ko_cues = parse_youtube_captions(files.get("ko", ""), ko_fmt) if files.get("ko") else []
        built = build_youtube_cc_payload(
            original_cues,
            ko_cues,
            original_lang=langs["original"],
            ko_lang=langs["ko"],
            duration=dur,
        )
        if built.get("found"):
            # Bot UI 17.1: Termux 로그에서 Piped 성공인지 yt-dlp 직통 성공인지 한눈에 보이도록 한 줄 정보 로그
            lang_label = langs["ko"] or langs["original"] or "cc"
            logger.info(
                "YouTube 자막 추출 성공 (%s): %s %s %d줄",
                via,
                vid,
                lang_label,
                len(built.get("lines") or []),
            )
        return built

    try:
        payload = await asyncio.wait_for(_work(), timeout=YT_CC_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        raise
    except asyncio.TimeoutError:
        cc_degraded = True
        logger.debug("YouTube 자막 가사 시간 초과(무시): %s", vid)
        payload = _empty_lyrics_result("youtube-cc")
    except Exception:
        cc_degraded = True
        logger.debug("YouTube 자막 가사 조회 실패(무시): %s", vid, exc_info=True)
        payload = _empty_lyrics_result("youtube-cc")
    if payload.get("found"):
        _YT_CC_CACHE.put(vid, payload, YT_CC_CACHE_TTL_SECONDS)
    elif not cc_degraded:
        _YT_CC_CACHE.put(vid, payload, YT_CC_NEGATIVE_CACHE_TTL_SECONDS)
    return _copy_lyrics_payload(payload)


# ---------------------------------------------------------------------------
# Bot UI 16.0/16.2: 가사 한국어 번역 — 줄별 언어 감지 · 다중 제공자 우선순위 체인 · 캐시
#   우선순위: GEMINI_API_KEY → OPENAI_API_KEY → DEEPL_API_KEY → Google Translate(gtx) → MyMemory
#   · API 키는 환경변수(.env)에서만 읽는다 — 코드에 하드코딩하지 않는다.
#   · 줄마다 언어를 따로 감지한다: 한글 줄은 번역하지 않고 빈 tr 로 두며(외부 요청 0 · 에코 금지),
#     외국어 줄만 ja / en / zh-CN 으로 묶어 각각 명시적 원문 언어(sl=ja · sl=en · sl=zh-CN)로 번역한다.
#     (혼합 곡에서 sl=auto 가 곡 전체를 한국어로 오인하던 21853.jpg 버그 픽스 — sl=auto 를 쓰지 않는다)
#   · 번역 캐시 키는 (원문 sha1, 제공자 태그, 목표 언어) — 키를 나중에 넣어도 옛 무료 번역 캐시를 쓰지 않고
#     바로 새 제공자의 시적인 번역으로 바뀐다.
# ---------------------------------------------------------------------------
_LYRICS_HANGUL_RE = re.compile(r"[\uac00-\ud7a3\u1100-\u11ff\u3130-\u318f]")
_LYRICS_KANA_RE = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u31f0-\u31ff\uff66-\uff9f]")
_LYRICS_HAN_RE = re.compile(r"[\u4e00-\u9fff]")
_LYRICS_LATIN_RE = re.compile(r"[A-Za-z]")
_LYRICS_ENGLISH_WORD_RE = re.compile(r"[A-Za-z]{2,}")
_LYRICS_FOREIGN_LANGS = ("ja", "en", "zh-CN")
_LYRICS_DEEPL_SOURCE_CODES = {"ja": "JA", "en": "EN", "zh-CN": "ZH"}
_LYRICS_TRANSLATE_LLM_SYSTEM_PROMPT = (
    "You are a professional Korean lyric translator. "
    "Translate each numbered lyric line into natural, poetic Korean that keeps the song's emotion, imagery and tone.\n"
    "Rules:\n"
    "- Pick ONE speech register for the entire song and keep it in EVERY line: either casual Korean (banmal, ~해/~한다) "
    "or polite Korean (jondaetmal, ~해요/~합니다). Never mix the two in the same song — for example never use ~입니다 in one line and ~해 in another.\n"
    "- Also keep the same sentence endings and voice (first person narration, address) consistent from line to line.\n"
    "- Translate the meaning poetically. Do not romanize, do not explain, and do not add notes or extra punctuation.\n"
    "- Return EXACTLY the same number of lines as the input, in the same order — one Korean translation per input line.\n"
    "- If an input line is already Korean, return it unchanged.\n"
    "- Answer with ONLY a JSON array of strings, for example [\"첫째 줄\", \"둘째 줄\"], or a numbered list with the same line count."
)


def lyrics_text_for_translation(lines: Any = None, plain: Any = "") -> str:
    """싱크 가사 줄(또는 일반 가사)에서 번역할 원문 텍스트만 뽑아 낸다."""
    parts: List[str] = []
    if isinstance(lines, (list, tuple)):
        for line in lines:
            if isinstance(line, dict):
                text = str(line.get("text") or "").strip()
                if text:
                    parts.append(text)
            elif isinstance(line, str) and line.strip():
                parts.append(line.strip())
    if not parts and plain:
        parts = [str(plain).strip()]
    return "\n".join(parts)


def detect_lyrics_language(text: Any) -> str:
    """가사 원문의 주 언어를 추정한다 (ja · ko · zh-CN · en · unknown)."""
    value = str(text or "")
    if not value.strip():
        return "unknown"
    hangul = len(_LYRICS_HANGUL_RE.findall(value))
    kana = len(_LYRICS_KANA_RE.findall(value))
    han = len(_LYRICS_HAN_RE.findall(value))
    latin = len(_LYRICS_LATIN_RE.findall(value))
    if kana >= 2:
        return "ja"
    if hangul >= 2 and hangul >= max(kana, han, latin):
        return "ko"
    if han >= 4 and hangul == 0:
        return "zh-CN"
    if latin >= 10:
        return "en"
    if hangul > 0:
        return "ko"
    return "unknown"


def classify_lyrics_line(text: Any) -> str:
    """가사 한 줄의 번역 언어를 판별한다 — 'ko'(번역 안 함) · 'ja' · 'en' · 'zh-CN' · ''(번역할 글자 없음).

    - 한국어와 외국어가 섞인 곡(예: 한국어 본문 + 영어 후렴)을 줄 단위로 나눠 처리한다.
    - 한글이 있는 줄은 '주로 외국어'(한글이 전체 글자의 절반 미만)일 때만 번역하고,
      한국어 줄은 'ko' 로 두어 빈 tr · 외부 요청 0 · 에코 0 으로 만든다.
    - 가나가 있으면 일본어, 가나 없이 한자만 있으면 중국어 간체, 라틴 글자가 있으면 영어.
    """
    value = str(text or "").strip()
    if not value:
        return ""
    hangul = len(_LYRICS_HANGUL_RE.findall(value))
    kana = len(_LYRICS_KANA_RE.findall(value))
    han = len(_LYRICS_HAN_RE.findall(value))
    latin = len(_LYRICS_LATIN_RE.findall(value))
    total = hangul + kana + han + latin
    if total == 0:
        return ""
    if hangul > 0 and hangul >= total * 0.5:
        return "ko"
    if kana >= 1:
        return "ja"
    if han > 0 and han >= latin:
        return "zh-CN"
    if latin >= 2:
        return "en"
    if hangul > 0:
        return "ko"
    return ""


def lyrics_needs_korean_translation(text: Any) -> bool:
    """한국어로 뜻을 달아야 할 가사인지 판별한다.

    - 가나(히라가나·가타카나)가 2자 이상이면 일본어 → 번역.
    - 한글이 전체 글자의 절반 이상이면 이미 한국어 → 번역 안 함(외부 요청 0회).
    - 한자가 실질적으로 많고 한글이 없으면(중국어·한자 가사) → 번역.
    - 영문 단어가 3개 이상이고 라틴 글자가 충분하면 영어 → 번역.
    """
    value = str(text or "")
    if not value.strip():
        return False
    hangul = len(_LYRICS_HANGUL_RE.findall(value))
    kana = len(_LYRICS_KANA_RE.findall(value))
    han = len(_LYRICS_HAN_RE.findall(value))
    latin = len(_LYRICS_LATIN_RE.findall(value))
    english_words = len(_LYRICS_ENGLISH_WORD_RE.findall(value))
    total = hangul + kana + han + latin
    if total < 6:
        return False
    if kana >= 2:
        return True
    if hangul >= 2 and hangul >= total * 0.5:
        return False
    if han >= 4 and hangul == 0:
        return True
    if latin >= 10 and english_words >= 3:
        return True
    if hangul == 0 and (han + kana + latin) >= 6:
        return True
    return False


def _normalize_lyrics_echo(text: Any) -> str:
    """번역문이 원문을 그대로 되풀이한 '에코'인지 비교하기 위한 정규화 (대소문자 · 공백 무시)."""
    return re.sub(r"\s+", " ", str(text or "").strip()).casefold()


# Bot UI 16.7: 가사 말투(존댓말 · 반말) 감지와 말투 통일 보정
#   같은 곡 안에서 ~입니다 와 ~해 가 섞이면 시적인 흐름이 깨진다 — 다수 말투를 기준으로
#   안전하게 바꿀 수 있는 어미만 보정한다 (뜻·단어는 그대로, 어미만).
_LYRICS_POLITE_END_RE = re.compile(r"(?:요|니다|니까|세요|십시오|소서)$")
_LYRICS_CASUAL_END_RE = re.compile(
    r"(?:한다|된다|이다|아니다|있다|없다|좋다|싶다|같다|하다|겠다|[았었했]다|는다|운다|웃다|간다|온다|본다|준다|난다|산다|든다|"
    r"이야|거야|잖아|구나|는구나)$"
)
_LYRICS_SHORT_CASUAL_END_RE = re.compile(r"[가-힣]+(?:해|야|어|아|네|지|군)$")
_LYRICS_ENDING_TRAIL_RE = re.compile(r"^(.*?)([\s\.\,\!\?…~〜\"'“”‘’\)\]]*)$", re.S)
_LYRICS_CASUAL_TO_POLITE_PAIRS = (
    ("아닙니다", "아니에요"), ("있습니다", "있어요"), ("없습니다", "없어요"),
    ("좋습니다", "좋아요"), ("싶습니다", "싶어요"), ("같습니다", "같아요"),
    ("겠습니다", "겠어요"), ("합니다", "해요"), ("입니다", "이에요"),
    ("아니다", "아니에요"), ("습니다", "어요"),
    ("했습니다", "했어요"), ("았다", "았어요"), ("었다", "었어요"), ("했다", "했어요"),
    ("있다", "있어요"), ("없다", "없어요"), ("좋다", "좋아요"), ("싶다", "싶어요"),
    ("같다", "같아요"), ("겠다", "겠어요"), ("한다", "해요"), ("된다", "돼요"),
    ("이다", "이에요"), ("하다", "해요"), ("는다", "어요"),
    ("이야", "이에요"), ("거야", "거예요"), ("잖아", "잖아요"), ("구나", "군요"),
    ("해", "해요"), ("아", "아요"), ("어", "어요"), ("네", "네요"), ("지", "지요"), ("래", "래요"),
)
_LYRICS_POLITE_TO_CASUAL_PAIRS = (
    ("아닙니다", "아니야"), ("있습니다", "있어"), ("없습니다", "없어"),
    ("좋습니다", "좋아"), ("싶습니다", "싶어"), ("같습니다", "같아"),
    ("겠습니다", "겠어"), ("합니다", "해"), ("입니다", "이야"), ("습니다", "는다"),
    ("이에요", "이야"), ("거에요", "거야"), ("거예요", "거야"), ("잖아요", "잖아"),
    ("네요", "네"), ("지요", "지"), ("군요", "군"), ("게요", "게"), ("래요", "래"),
    ("데요", "데"), ("봐요", "봐"), ("줘요", "줘"), ("와요", "와"), ("가요", "가"),
    ("나요", "나"), ("까요", "까"), ("해요", "해"), ("아요", "아"), ("어요", "어"),
    ("여요", "여"), ("예요", "야"),
)


def _lyrics_line_speech_register(text: Any) -> str:
    """가사 한 줄의 끝맺음 말투 — 'polite'(존댓말) · 'casual'(반말) · ''(판단 불가)."""
    value = str(text or "").strip().strip("\"'“”‘’()[]{}")
    if not value:
        return ""
    if _LYRICS_POLITE_END_RE.search(value):
        return "polite"
    if _LYRICS_CASUAL_END_RE.search(value) or _LYRICS_SHORT_CASUAL_END_RE.search(value):
        return "casual"
    return ""


def lyrics_speech_register_profile(lines: Sequence[Any]) -> Dict[str, int]:
    """번역 가사 전체의 말투 개수 — `{polite: n, casual: n}`."""
    profile = {"polite": 0, "casual": 0}
    for line in lines or []:
        reg = _lyrics_line_speech_register(line)
        if reg:
            profile[reg] += 1
    return profile


def _lyrics_convert_line_register(text: Any, target: str) -> str:
    """가사 한 줄의 끝맺음 어미만 target 말투('polite' · 'casual')로 바꾼다 (뜻·단어 보존)."""
    original = str(text or "")
    if not original.strip():
        return original
    match = _LYRICS_ENDING_TRAIL_RE.match(original)
    if not match:
        return original
    core, tail = match.group(1), match.group(2) or ""
    stripped = core.rstrip()
    spaces = core[len(stripped):]
    if not stripped:
        return original
    pairs = _LYRICS_CASUAL_TO_POLITE_PAIRS if target == "polite" else _LYRICS_POLITE_TO_CASUAL_PAIRS
    converted = stripped
    for src, dst in pairs:
        if stripped.endswith(src):
            # 한 글자 어미가 단어 전체를 삼키는 경우(예: '해' 한 글자)는 건드리지 않는다
            if len(stripped) <= len(src) and len(src) < 2:
                break
            converted = stripped[: -len(src)] + dst
            break
    return converted + spaces + tail


def harmonize_lyrics_speech_register(lines: Sequence[Any]) -> List[str]:
    """한 곡의 번역 가사 말투를 하나로 맞춘다 — 다수 말투를 기준으로 소수 말투 줄만 어미를 바꾼다."""
    values = [str(line or "") for line in lines or []]
    profile = lyrics_speech_register_profile(values)
    if profile["polite"] <= 0 or profile["casual"] <= 0:
        return values
    target = "polite" if profile["polite"] >= profile["casual"] else "casual"
    out: List[str] = []
    for value in values:
        reg = _lyrics_line_speech_register(value)
        if reg and reg != target:
            out.append(_lyrics_convert_line_register(value, target))
        else:
            out.append(value)
    return out


def _copy_translation_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    copied = dict(payload)
    copied["lines"] = [str(text) for text in payload.get("lines", [])]
    return copied


class LyricsTranslationCache:
    """Bot UI 16.0: 번역 결과 메모리 캐시 — (원문 해시, 제공자 태그, 목표 언어) LRU · 24시간 TTL."""

    def __init__(self, max_entries: int = LYRICS_TRANSLATE_CACHE_MAX_ENTRIES):
        self.max_entries = max(1, int(max_entries))
        self._entries: "OrderedDict[str, Tuple[float, float, Dict[str, Any]]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            stored_at, ttl, payload = item
            current = time.time() if now is None else now
            if current - stored_at >= ttl:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return _copy_translation_payload(payload)

    def put(
        self, key: str, payload: Dict[str, Any], ttl: float, now: Optional[float] = None
    ) -> None:
        with self._lock:
            current = time.time() if now is None else now
            self._entries[key] = (current, float(ttl), _copy_translation_payload(payload))
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_LYRICS_TRANSLATE_CACHE = LyricsTranslationCache()

# Bot UI 16.5: 한국어 곡명 → 영문 제목 번역 캐시 (24시간 TTL · 곡명별 최대 120개)
_LYRICS_TITLE_TRANSLATION_CACHE = LyricsTranslationCache(
    max_entries=LYRICS_TITLE_TRANSLATE_MAX_ENTRIES
)


def clear_lyrics_title_translation_cache() -> None:
    """테스트·재시작용 — 곡명 영문 번역 메모리 캐시를 비운다."""
    _LYRICS_TITLE_TRANSLATION_CACHE.clear()


def lyrics_title_translation_cache_size() -> int:
    return len(_LYRICS_TITLE_TRANSLATION_CACHE)


def clear_lyrics_translation_cache() -> None:
    """테스트·재시작용 — 번역 메모리 캐시를 비운다."""
    _LYRICS_TRANSLATE_CACHE.clear()
    _LYRICS_TITLE_TRANSLATION_CACHE.clear()


def lyrics_translation_cache_size() -> int:
    return len(_LYRICS_TRANSLATE_CACHE)


# ---------------------------------------------------------------------------
# Bot UI 16.5: 한국어 곡명 영문 제목 자동 폴백
#   한국어 제목으로 LRCLIB · NetEase · QQ 세 소스가 모두 0건일 때만 곡명을 영어로 번역해 다시 찾는다.
#   예: 아일릿(ILLIT) - 체포하겠어 → "I'll arrest you" → 키워드 "arrest you" → LRCLIB "You’re Under Arrest" (182.0s)
#   · 곡명에 한글이 있고 괄호에 영문 별칭이 이미 있으면 번역하지 않는다
#   · 영문 후보는 번역 제목과의 엄격한 제목 겹침 + 재생 길이 ±6초 이내만 인정 (다른 곡 거절)
#   · 번역은 무료 Google Translate gtx (sl=ko · tl=en) · 24시간 메모리 캐시
# ---------------------------------------------------------------------------
_LYRICS_EN_TITLE_FILLER_RE = re.compile(
    r"^(?:i['’]?ll|i\s+will|i['’]?m\s+going\s+to|i\s+am\s+going\s+to|i['’]?m\s+gonna|"
    r"i['’]?m|i\s+am|i['’]?ve|i\s+have|i['’]?d|i\s+would|"
    r"going\s+to|gonna|will|i)\b[\s,:;.!?\-]*",
    re.IGNORECASE,
)
_LYRICS_EN_TITLE_EDGE_PUNCT_RE = re.compile(r"^[\s\"'“”‘’.,!?~\-]+|[\s\"'“”‘’.,!?~\-]+$")


def _lyrics_english_title_keywords(text: Any) -> str:
    """`I'll arrest you` → `arrest you` — 영문 폴백 검색용 키워드 제목 (I'll · I · will · going to 제거)."""
    value = _LYRICS_SPACE_RE.sub(" ", str(text or "").replace("’", "'")).strip()
    value = _LYRICS_EN_TITLE_EDGE_PUNCT_RE.sub("", value).strip()
    while value:
        stripped = _LYRICS_EN_TITLE_FILLER_RE.sub("", value, count=1).strip()
        stripped = _LYRICS_EN_TITLE_EDGE_PUNCT_RE.sub("", stripped).strip()
        if stripped == value:
            break
        value = stripped
    if not value or not re.search(r"[A-Za-z]{2,}", value):
        return ""
    return value


def _lyrics_title_has_english_parenthetical_alias(title: Any) -> bool:
    """곡명 괄호 안에 이미 영문 별칭(예: `체포하겠어 (You're Under Arrest)`)이 있는지."""
    cleaned = clean_youtube_title(title)
    if not cleaned:
        return False
    split = _lyrics_split_artist_song(cleaned)
    song_part = split[1] if split else cleaned
    for inner in _lyrics_parenthetical_texts(song_part):
        if re.search(r"[A-Za-z]{2,}", inner):
            return True
    return False


def _lyrics_song_title_needs_english_fallback(title: Any, artist: Any = "") -> bool:
    """Bot UI 16.5: 1차 검색이 0건일 때 영문 제목 자동 폴백을 할지 — 곡명에 한글이 있고 괄호 영문 별칭이 없어야 한다."""
    track_name, _ = parse_lyrics_query(title, artist)
    if not track_name or not _LYRICS_HANGUL_RE.search(track_name):
        return False
    if _lyrics_title_has_english_parenthetical_alias(title):
        return False
    return True


_LYRICS_EN_VERB_ING_RE = re.compile(r"^([A-Za-z]{4,})ing\b", re.IGNORECASE)


def _lyrics_english_title_verb_stem(text: Any) -> str:
    """`arresting you` → `arrest you` — 첫 단어가 -ing 진행형이면 기본형으로 바꾼 영문 키워드 변형."""
    value = _LYRICS_SPACE_RE.sub(" ", str(text or "")).strip()
    if not value:
        return ""
    match = _LYRICS_EN_VERB_ING_RE.match(value)
    if not match:
        return ""
    stemmed = _LYRICS_SPACE_RE.sub(" ", match.group(1) + value[match.end():]).strip()
    if not stemmed or stemmed.lower() == value.lower() or not re.search(r"[A-Za-z]{2,}", stemmed):
        return ""
    return stemmed


def _lyrics_english_artist_variants(artist_name: Any) -> List[str]:
    """영문 폴백용 아티스트 표기 후보 — 원문 표기 → 괄호 속 영문 별칭 (`아일릿(ILLIT)` → `아일릿(ILLIT)`, `ILLIT`)."""
    raw = _LYRICS_SPACE_RE.sub(" ", str(artist_name or "")).strip()
    variants: List[str] = []

    def _add(value: str) -> None:
        value = _LYRICS_SPACE_RE.sub(" ", value).strip()
        if value and value.lower() not in {item.lower() for item in variants}:
            variants.append(value)

    if raw:
        _add(raw)
        for inner in re.findall(r"[\[\(\{【]([^\[\]\(\)\{\}【】]*)[\]\)\}】]", raw):
            alias = _LYRICS_SPACE_RE.sub(" ", inner).strip()
            if alias and re.search(r"[A-Za-z]", alias) and not _LYRICS_HANGUL_RE.search(alias):
                _add(alias)
    return variants


def build_english_lyrics_query_candidates(
    en_title: Any, artist_name: Any = ""
) -> List[Tuple[str, str]]:
    """Bot UI 16.5: 번역된 영문 곡명으로 다시 찾을 `(곡명, 아티스트)` 후보 — 번역 제목 → 핵심 키워드 순.

    `아일릿(ILLIT)` 처럼 괄호 속 영문 아티스트 별칭도 함께 시도한다 (예: LRCLIB `ILLIT arrest you` →
    `you re under arrest` · ILLit · 181.0s · 싱크). 최대 LYRICS_CANDIDATES_MAX(4)개.
    """
    candidates: List[Tuple[str, str]] = []
    seen: Set[Tuple[str, str]] = set()

    def _add(raw_title: Any, raw_artist: Any) -> None:
        track = _LYRICS_SPACE_RE.sub(" ", str(raw_title or "")).strip().strip(" -–—:|·/")
        name = _LYRICS_SPACE_RE.sub(" ", str(raw_artist or "")).strip().strip(" -–—:|·/")
        if not track:
            return
        track = track[:LYRICS_MAX_QUERY_LENGTH]
        name = name[:LYRICS_MAX_QUERY_LENGTH]
        key = (track.lower(), name.lower())
        if key in seen:
            return
        seen.add(key)
        candidates.append((track, name))

    english_title = _LYRICS_SPACE_RE.sub(" ", str(en_title or "")).strip()
    if not english_title:
        return []
    title_variants: List[str] = [english_title]
    keywords = _lyrics_english_title_keywords(english_title)
    if keywords and keywords.lower() != english_title.lower():
        # Bot UI 16.5: `I'm arresting you` → 키워드 `arresting you` → 기본형 `arrest you` (LRCLIB `ILLIT arrest you` 매칭)
        stemmed = _lyrics_english_title_verb_stem(keywords)
        if stemmed and stemmed.lower() != keywords.lower():
            title_variants.append(stemmed)
        title_variants.append(keywords)
    artist_variants = _lyrics_english_artist_variants(artist_name) or [""]
    for title_value in title_variants:
        for artist_value in artist_variants:
            _add(title_value, artist_value)
    return candidates[:LYRICS_CANDIDATES_MAX]


async def translate_lyrics_title_to_english(title: Any) -> str:
    """Bot UI 16.5: 한국어 곡명을 Google Translate gtx(sl=ko · tl=en)로 영문 제목으로 번역한다.

    결과는 24시간 메모리 캐시(_LYRICS_TITLE_TRANSLATION_CACHE)에 담아 같은 곡을 반복 조회하지 않는다.
    실패 · 빈 결과 · 원문 에코는 빈 문자열을 돌려준다 (예외를 던지지 않는다).
    """
    source = _LYRICS_SPACE_RE.sub(" ", str(title or "").replace("’", "'")).strip()
    if not source or not _LYRICS_HANGUL_RE.search(source):
        return ""
    cache_key = "title:ko->en|" + source.lower()
    cached = _LYRICS_TITLE_TRANSLATION_CACHE.get(cache_key)
    if cached is not None:
        lines = cached.get("lines") or []
        return str(lines[0] if lines else "").strip()
    try:
        data = await _lyrics_translate_http_get_json(
            LYRICS_TRANSLATE_API_URL,
            {"client": "gtx", "sl": "ko", "tl": "en", "dt": "t", "q": source},
        )
        parts = _parse_google_translate_response(data)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("곡명 영문 번역 실패(무시)", exc_info=True)
        return ""
    translated = _LYRICS_SPACE_RE.sub(
        " ", " ".join(part.strip() for part in parts if part and part.strip())
    ).strip()[:LYRICS_MAX_QUERY_LENGTH].strip()
    if not translated or not re.search(r"[A-Za-z]{2,}", translated):
        return ""
    # 번역 결과가 원문을 그대로 되풀이한 에코면 버린다
    if _lyrics_title_norm(translated) == _lyrics_title_norm(source):
        return ""
    _LYRICS_TITLE_TRANSLATION_CACHE.put(
        cache_key, {"lines": [translated]}, LYRICS_TITLE_TRANSLATE_TTL_SECONDS
    )
    return translated



def resolve_lyrics_translate_config(environ=None) -> Dict[str, str]:
    """`.env` 의 번역 API 키 — GEMINI_API_KEY · OPENAI_API_KEY · DEEPL_API_KEY (선택 · 없으면 무료 폴백)."""
    env = os.environ if environ is None else environ
    return {
        "gemini_key": str(env.get("GEMINI_API_KEY") or "").strip(),
        "gemini_model": str(env.get("GEMINI_MODEL") or "").strip() or LYRICS_TRANSLATE_GEMINI_DEFAULT_MODEL,
        "openai_key": str(env.get("OPENAI_API_KEY") or "").strip(),
        "openai_model": str(env.get("OPENAI_MODEL") or "").strip() or LYRICS_TRANSLATE_OPENAI_DEFAULT_MODEL,
        "deepl_key": str(env.get("DEEPL_API_KEY") or "").strip(),
    }


def lyrics_translate_deepl_endpoint(api_key: str) -> str:
    """DeepL 우선순위 체인 끝점 — `:fx` 로 끝나는 무료 키는 api-free, 그 밖은 api(프로)."""
    key = str(api_key or "").strip()
    return LYRICS_TRANSLATE_DEEPL_FREE_URL if key.endswith(":fx") else LYRICS_TRANSLATE_DEEPL_PRO_URL


def lyrics_translate_provider_tag(environ=None) -> str:
    """번역 캐시를 제공자별로 분리하는 태그 — 우선순위 체인에서 먼저 쓰는 제공자."""
    cfg = resolve_lyrics_translate_config(environ)
    if cfg["gemini_key"]:
        return "gemini:" + cfg["gemini_model"]
    if cfg["openai_key"]:
        return "openai:" + cfg["openai_model"]
    if cfg["deepl_key"]:
        return "deepl-free" if cfg["deepl_key"].endswith(":fx") else "deepl-pro"
    return "free"


def lyrics_translation_cache_key(
    lines: Sequence[str],
    target: str = LYRICS_TRANSLATE_TARGET,
    provider_tag: Optional[str] = None,
) -> str:
    joined = "\n".join(str(line) for line in lines)
    digest = hashlib.sha1(joined.encode("utf-8")).hexdigest()
    tag = str(provider_tag or "").strip() or lyrics_translate_provider_tag()
    return digest + "|" + tag + "|" + target


# Bot UI 16.9: 번역 POST 실패의 정확한 이유(HTTP 429 · timeout · JSON 파싱 실패 등)를 같은 비동기 문맥의
#   호출부(_gemini_translate_lines_batch)가 읽어 한 줄 경고로 남길 수 있게 한다.
_LYRICS_TRANSLATE_HTTP_LAST_ERROR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "lyrics_translate_http_last_error", default=""
)


def _lyrics_translate_http_error_detail(body_text: Any) -> str:
    """번역 서버 오류 응답(예: Gemini `{"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": …}}`)에서
    사람이 읽을 수 있는 짧은 이유를 뽑는다."""
    raw = str(body_text or "").strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                status = str(err.get("status") or "").strip()
                message = str(err.get("message") or "").strip()
                merged = " · ".join(part for part in (status, message) if part)
                if merged:
                    return merged.replace("\n", " ")[:160]
            elif isinstance(err, str) and err.strip():
                return err.strip().replace("\n", " ")[:160]
    except Exception:
        pass
    return raw.replace("\n", " ")[:160]


async def _lyrics_translate_http_get_json(
    url: str, params: Optional[Dict[str, Any]], timeout_seconds: float = LYRICS_TRANSLATE_TIMEOUT_SECONDS
) -> Any:
    """번역 엔드포인트 공통 GET JSON — 짧은 타임아웃 · 실패해도 예외를 던지지 않는다."""
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    headers = {"Accept": "application/json", "User-Agent": LYRICS_TRANSLATE_USER_AGENT}
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url, params=params, headers=headers) as response:
                if response.status != 200:
                    return None
                try:
                    return await response.json(content_type=None)
                except Exception:
                    return None
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("가사 번역 요청 실패(무시): %s", url, exc_info=True)
        return None


async def _lyrics_translate_http_post_json(
    url: str,
    payload: Any,
    headers: Optional[Dict[str, str]] = None,
    timeout_seconds: float = LYRICS_TRANSLATE_TIMEOUT_SECONDS,
) -> Any:
    """번역 엔드포인트 공통 POST JSON (Gemini · OpenAI · DeepL) — 실패해도 예외를 던지지 않는다.

    Bot UI 16.9: 실패 원인을 `_LYRICS_TRANSLATE_HTTP_LAST_ERROR` 에 남기고 한 줄 경고를 기록한다
    (HTTP 429 · timeout · JSON 파싱 실패 등 — Termux 로그에서 바로 보이게).
    """
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    merged = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": LYRICS_TRANSLATE_USER_AGENT,
    }
    if headers:
        merged.update(headers)
    _LYRICS_TRANSLATE_HTTP_LAST_ERROR.set("")
    host = urllib.parse.urlparse(url).netloc or url
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json=payload, headers=merged) as response:
                if response.status != 200:
                    detail = ""
                    try:
                        detail = _lyrics_translate_http_error_detail(await response.text())
                    except Exception:
                        detail = ""
                    reason = f"HTTP {response.status}" + (f" ({detail})" if detail else "")
                    _LYRICS_TRANSLATE_HTTP_LAST_ERROR.set(reason)
                    logger.warning("가사 번역 POST 실패: %s — %s", reason, host)
                    return None
                try:
                    return await response.json(content_type=None)
                except Exception as exc:
                    _LYRICS_TRANSLATE_HTTP_LAST_ERROR.set("JSON 파싱 실패")
                    logger.warning("가사 번역 POST 응답 JSON 파싱 실패: %s — %s", type(exc).__name__, host)
                    return None
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        timed_out = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in type(exc).__name__.lower()
        reason = f"timeout({timeout_seconds:g}s)" if timed_out else type(exc).__name__
        _LYRICS_TRANSLATE_HTTP_LAST_ERROR.set(reason)
        logger.warning("가사 번역 POST 요청 실패: %s — %s", reason, host)
        return None


def _parse_google_translate_response(data: Any) -> List[str]:
    """Google translate_a/single 응답 `[[[번역, 원문, ...], ...], ...]` 에서 번역문을 합쳐 돌려준다."""
    if not isinstance(data, list) or not data:
        return []
    segments = data[0]
    if not isinstance(segments, list):
        return []
    parts: List[str] = []
    for seg in segments:
        if isinstance(seg, list) and seg and isinstance(seg[0], str):
            parts.append(seg[0])
    text = "".join(parts)
    if not text.strip():
        return []
    return [line.strip() for line in text.split("\n")]


async def _google_translate_lines_batch(
    lines: Sequence[str], target: str, source_lang: str = "en", timeout_seconds: Optional[float] = None
) -> Optional[List[str]]:
    """여러 줄을 줄바꿈으로 이어 한 번에 번역한다 — sl 은 반드시 명시적 언어 코드(ja · en · zh-CN).

    Bot UI 17.0: `timeout_seconds` 로 남은 시간 예산 안에서만 부를 수 있다 (무료 폴백 전체 상한).
    """
    joined = "\n".join(lines)
    sl = source_lang if source_lang in _LYRICS_FOREIGN_LANGS else "en"
    if timeout_seconds is None:
        timeout_seconds = LYRICS_TRANSLATE_TIMEOUT_SECONDS
    data = await _lyrics_translate_http_get_json(
        LYRICS_TRANSLATE_API_URL,
        {"client": "gtx", "sl": sl, "tl": target, "dt": "t", "q": joined},
        timeout_seconds,
    )
    out = _parse_google_translate_response(data)
    if len(out) != len(lines):
        return None
    return out


async def _mymemory_translate_lines_batch(
    lines: Sequence[str], source_lang: str, target: str, timeout_seconds: Optional[float] = None
) -> Optional[List[str]]:
    """MyMemory 폴백 — 450자 이하 청크만 번역한다 (sl 이 auto 가 아니라 언어 코드여야 한다).

    Bot UI 17.0: `timeout_seconds` 로 남은 시간 예산 안에서만 부른다.
    """
    joined = "\n".join(lines)
    if len(joined) > LYRICS_TRANSLATE_MYMEMORY_MAX_CHARS:
        return None
    lang = source_lang if source_lang in _LYRICS_FOREIGN_LANGS else "en"
    if timeout_seconds is None:
        timeout_seconds = LYRICS_TRANSLATE_TIMEOUT_SECONDS
    data = await _lyrics_translate_http_get_json(
        LYRICS_TRANSLATE_MYMEMORY_URL,
        {"q": joined, "langpair": lang + "|" + target},
        timeout_seconds,
    )
    if not isinstance(data, dict):
        return None
    response_data = data.get("responseData")
    if not isinstance(response_data, dict):
        return None
    text = response_data.get("translatedText")
    if not isinstance(text, str) or not text.strip() or "MYMEMORY WARNING" in text.upper():
        return None
    out = [line.strip() for line in text.split("\n")]
    if len(out) != len(lines):
        return None
    return out


def _build_lyrics_llm_user_prompt(lines: Sequence[str], source_lang: str) -> str:
    numbered = "\n".join(f"{i + 1}. {str(line).strip()}" for i, line in enumerate(lines))
    return (
        f"Source language: {source_lang}. Target language: Korean.\n"
        f"Translate these {len(lines)} numbered lyric lines into natural, poetic Korean:\n{numbered}"
    )


def _parse_llm_translation_text(raw: Any, expected_count: int) -> Optional[List[str]]:
    """LLM 응답에서 번역문 목록을 꺼낸다 — JSON 배열 · 번호 매긴 줄 · 줄 목록 순.

    Bot UI 16.7: 마크다운 코드 펜스(닫는 펜스가 빠진 경우 포함)와 앞뒤 설명을 걷어 내고,
    번호 매긴 줄은 번호가 건너뛰거나 순서만 맞으면 등장 순서대로 받아 준다.
    줄 수가 정확히 expected_count 와 같을 때만 돌려주고, 다르면 None (상위에서 다음 제공자로 폴백).
    """
    if expected_count <= 0:
        return []
    text = str(raw or "").strip()
    if not text:
        return None
    # 0) 마크다운 코드 펜스 제거 — 닫는 펜스가 빠졌거나 언어 표기가 붙어도 벗겨 낸다
    fenced = re.search(r"```(?:json|JSON|text|txt)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    else:
        opener = re.match(r"^```[A-Za-z0-9_+\-]*\s*\n?", text)
        if opener:
            text = text[opener.end():].strip()
            if text.endswith("```"):
                text = text[:-3].strip()
    if not text:
        return None

    def _clean(values: Sequence[Any]) -> Optional[List[str]]:
        if len(values) != expected_count:
            return None
        cleaned = [str(v).strip() for v in values]
        if not any(cleaned):
            return None
        return cleaned

    # 1) JSON 배열 — 또는 translations · lines 같은 배열 필드를 가진 객체 (앞뒤 설명이 섞여도 괄호 구간만 뽑는다)
    json_candidates: List[str] = [text]
    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        start = text.find(open_ch)
        end = text.rfind(close_ch)
        if 0 <= start < end:
            candidate = text[start:end + 1]
            if candidate not in json_candidates:
                json_candidates.append(candidate)
    for candidate in json_candidates:
        try:
            data = json.loads(candidate)
        except Exception:
            continue
        if isinstance(data, list):
            if all(isinstance(v, str) for v in data):
                cleaned = _clean(data)
                if cleaned is not None:
                    return cleaned
        elif isinstance(data, dict):
            for key in ("translations", "lines", "result", "results", "lyrics"):
                value = data.get(key)
                if isinstance(value, list) and all(isinstance(v, str) for v in value):
                    cleaned = _clean(value)
                    if cleaned is not None:
                        return cleaned

    # 2) 번호 매긴 줄 ("1. …" · "1) …" · "[1] …" · "1: …" · "1、…") — 번호가 정확히 1..expected_count 로 다 있으면 그 순서대로
    numbered: Dict[int, str] = {}
    order: List[int] = []
    numbered_invalid = False
    saw_numbered = False
    last_idx: Optional[int] = None
    for raw_line in text.splitlines():
        if not raw_line.strip():
            continue
        match = re.match(r"^\s*(?:\[(\d+)\]|(\d+)\s*[.)\]:、．\-]\s*)(.*?)\s*$", raw_line)
        if not match:
            if saw_numbered and last_idx is not None and not numbered_invalid:
                cont = raw_line.strip().strip('"').strip("'").strip()
                if cont and not re.match(r"^(?:note|참고|메모|설명|이상|끝)\b", cont, re.I):
                    prev_val = numbered.get(last_idx, "")
                    numbered[last_idx] = (prev_val + " " + cont).strip() if prev_val else cont
            continue
        saw_numbered = True
        idx = int(match.group(1) or match.group(2))
        value = (match.group(3) or "").strip().strip('"').strip("'").strip()
        if idx < 1:
            continue
        if idx in numbered:
            if value and not numbered[idx]:
                numbered[idx] = value
            elif value and numbered[idx] != value and idx <= expected_count:
                numbered_invalid = True
            last_idx = idx if numbered.get(idx) else None
            continue
        numbered[idx] = value
        order.append(idx)
        last_idx = idx if value else None
    if not numbered_invalid and len(numbered) == expected_count and all(numbered.get(i) for i in range(1, expected_count + 1)):
        return [numbered[i] for i in range(1, expected_count + 1)]
    if (
        not numbered_invalid
        and len(order) == expected_count
        and order == sorted(order)
        and all(numbered.get(i) for i in order)
    ):
        # 번호가 건너뛰거나 범위를 벗어나도 개수와 순서가 맞으면 (예: 1. 가 / 3. 나) 등장 순서대로 받는다
        return [numbered[i] for i in order]

    # 3) 줄바꿈만으로 나눈 번역 목록 — 줄 수가 정확히 같을 때만 (불릿 · 따옴표 · 첫 줄 설명 문구 제거)
    plain_lines: List[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        line = re.sub(r"^[-*•·]\s+", "", line).strip().strip('"').strip("'").strip()
        if not line:
            continue
        if (
            not plain_lines
            and re.match(r"^(?:here|sure|certainly|of course|translation|번역|다음은|아래는|결과|물론)", line, re.I)
            and line.endswith((":", "："))
        ):
            continue
        plain_lines.append(line)
    return _clean(plain_lines)


def _extract_gemini_text(data: Any) -> str:
    """Gemini generateContent 응답 `candidates[0].content.parts[*].text` 합치기."""
    if not isinstance(data, dict):
        return ""
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    parts_out: List[str] = []
    first = candidates[0]
    if isinstance(first, dict):
        content = first.get("content")
        if isinstance(content, dict):
            parts = content.get("parts")
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        parts_out.append(part["text"])
    return "".join(parts_out)


def _extract_openai_text(data: Any) -> str:
    """OpenAI chat/completions 응답 `choices[0].message.content`."""
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if isinstance(first, dict):
        message = first.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"]
    return ""


def _gemini_finish_reason(data: Any) -> str:
    """Gemini generateContent 응답의 종료 이유 — MAX_TOKENS · SAFETY · RECITATION · BLOCKED 등."""
    if not isinstance(data, dict):
        return ""
    candidates = data.get("candidates")
    if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
        reason = str(candidates[0].get("finishReason") or "").strip().upper()
        if reason:
            return reason
    feedback = data.get("promptFeedback")
    if isinstance(feedback, dict):
        blocked = str(feedback.get("blockReason") or "").strip().upper()
        if blocked:
            return "BLOCKED:" + blocked
    return ""


def _gemini_output_token_budget(lines: Sequence[str]) -> int:
    """Bot UI 16.9: 줄 수·글자 수에 맞춘 maxOutputTokens — 최소 8192 · 최대 32768.

    긴 가사 묶음에서 4096 토큰이 먼저 차 출력이 중간에 잘리는(MAX_TOKENS) 라이브 실패를 막는다.
    """
    total_chars = sum(len(str(line)) for line in lines)
    wanted = total_chars * 3 + 2048
    return int(max(
        LYRICS_TRANSLATE_GEMINI_OUTPUT_TOKENS_MIN,
        min(LYRICS_TRANSLATE_GEMINI_OUTPUT_TOKENS_MAX, wanted),
    ))


def _gemini_describe_line_mismatch(text: Any, expected: int) -> str:
    """줄 수 불일치의 진단 문구 — 응답에서 몇 줄을 읽었는지 간단히 센다."""
    raw = str(text or "").strip()
    if not raw:
        return f"빈 응답(줄 수 불일치: 기대 {expected}, 응답 0)"
    count = 0
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            count = len(data)
        elif isinstance(data, dict):
            for key in ("translations", "lines", "result", "results", "lyrics"):
                value = data.get(key)
                if isinstance(value, list):
                    count = len(value)
                    break
    except Exception:
        numbered = [
            ln for ln in raw.splitlines()
            if re.match(r"^\s*(?:\[\d+\]|\d+\s*[.)\]:、．\-])", ln)
        ]
        count = len(numbered) if numbered else len([ln for ln in raw.splitlines() if ln.strip()])
    return f"줄 수 불일치(기대 {expected}, 응답 {count})"


def _gemini_failure_retryable(reason: str, expected: int) -> bool:
    """재시도할 가치가 있는 일시 오류인지 — 400/401/403/404 같은 설정 오류는 재시도하지 않는다."""
    text = str(reason or "")
    match = re.match(r"^HTTP (\d{3})", text)
    if match:
        code = int(match.group(1))
        return code in (408, 429) or 500 <= code <= 599
    if "finishReason=MAX_TOKENS" in text or "빈 응답" in text:
        return True
    if "줄 수 불일치" in text:
        # 줄 수가 어긋난 짧은 묶음은 재시도 대신 바로 다음 제공자로 (긴 묶음만 한 번 더 시도)
        return expected >= 4
    if "timeout" in text.lower():
        return True
    if "응답 없음" in text or "JSON 파싱" in text:
        return True
    return False


def _gemini_model_supports_thinking_budget(model: Any) -> bool:
    """Bot UI 17.0: Gemini 2.5+ Flash 계열만 `thinkingConfig.thinkingBudget=0` 을 받는다.

    Gemini 2.5 Flash · 3.x Flash(gemini-3.8-flash 포함)는 thinkingBudget 0 으로 사고 토큰을 끌 수 있다.
    Pro 계열은 0 을 거부하므로 붙이지 않는다 (붙였다가 400 이 나면 그 필드만 빼고 다시 시도한다).
    """
    name = str(model or "").strip().lower()
    if not name or "flash" not in name or "pro" in name:
        return False
    match = re.search(r"gemini-(\d+)(?:\.(\d+))?", name)
    if not match:
        return False
    major = int(match.group(1))
    minor = int(match.group(2) or 0)
    return (major, minor) >= (2, 5)


def _gemini_transient_retryable(reason: Any) -> bool:
    """Bot UI 17.0: 짧게 한 번만 다시 시도할 일시 오류 — HTTP 408/429/5xx · timeout 만."""
    text = str(reason or "")
    match = re.match(r"^HTTP (\d{3})", text)
    if match:
        code = int(match.group(1))
        return code in (408, 429) or 500 <= code <= 599
    return "timeout" in text.lower()


async def _gemini_translate_lines_batch(
    lines: Sequence[str], source_lang: str, target: str, config: Dict[str, str]
) -> Optional[List[str]]:
    """Google Gemini (Google AI Studio 무료 등급) — REST generateContent · 빠르고 시적인 한국어 번역.

    Bot UI 17.0: 라이브에서 70줄 곡 번역(GET /api/lyrics?translate=1)이 60초 넘게 멈추던 문제를 고쳤다.
    - generationConfig 에 `thinkingConfig: {thinkingBudget: 0}` — Gemini 2.5+ Flash 가 숨은 사고 토큰을
      20~60초 쓰지 않고 바로 번역을 내놓는다. 모델이 이 필드를 거부(HTTP 400 + thinkingConfig)하면
      그 필드만 빼고 한 번 더 부른다 (빠른 400 응답이라 시간 부담 없음).
    - 전체 제미나이 시간을 10초로 단단히 제한한다: 요청 하나 timeout ≤ 10초, 남은 예산 안에서만 호출.
    - 묶음을 반으로 쪼개 재귀 재시도하던 경로를 없앴다 (호출이 불어나 60초+ 로 늘어나던 원인).
    - 일시 오류(HTTP 408/429/5xx · timeout)만 예산 안에서 한 번 짧게 재시도한다.
    - 실패하면 정확한 이유를 한 줄 경고로 남기고 바로 None (상위에서 다음 제공자/무료 폴백).
    """
    key = str(config.get("gemini_key") or "").strip()
    if not key:
        return None
    model = str(config.get("gemini_model") or LYRICS_TRANSLATE_GEMINI_DEFAULT_MODEL).strip()
    url = LYRICS_TRANSLATE_GEMINI_URL_TEMPLATE.format(model=model)
    expected = len(lines)
    if expected <= 0:
        return []
    max_output_tokens = _gemini_output_token_budget(lines)
    use_thinking_budget = _gemini_model_supports_thinking_budget(model)
    loop = asyncio.get_running_loop()
    total_budget = float(LYRICS_TRANSLATE_GEMINI_TOTAL_TIMEOUT_SECONDS)
    per_call_cap = min(float(LYRICS_TRANSLATE_GEMINI_TIMEOUT_SECONDS), float(LYRICS_TRANSLATE_LLM_TIMEOUT_SECONDS))
    deadline = loop.time() + total_budget
    max_attempts = max(1, int(LYRICS_TRANSLATE_GEMINI_MAX_ATTEMPTS))
    attempt = 0
    compat_retried = False
    transient_retry_used = False
    last_reason = ""
    while attempt < max_attempts:
        remaining = deadline - loop.time()
        if remaining <= 0.25:
            if not last_reason:
                last_reason = f"timeout({total_budget:g}s)"
            break
        attempt += 1
        generation_config: Dict[str, Any] = {
            "temperature": 0.35,
            "maxOutputTokens": max_output_tokens,
        }
        if use_thinking_budget:
            generation_config["thinkingConfig"] = {"thinkingBudget": 0}
        payload = {
            "systemInstruction": {"parts": [{"text": _LYRICS_TRANSLATE_LLM_SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": _build_lyrics_llm_user_prompt(lines, source_lang)}]}],
            "generationConfig": generation_config,
        }
        call_timeout = max(0.5, min(per_call_cap, remaining))
        _LYRICS_TRANSLATE_HTTP_LAST_ERROR.set("")
        data = await _lyrics_translate_http_post_json(
            url, payload, {"x-goog-api-key": key}, call_timeout
        )
        if data is None:
            reason = _LYRICS_TRANSLATE_HTTP_LAST_ERROR.get() or "응답 없음(HTTP 오류)"
            # thinkingConfig 를 모르는 모델/API 이면 그 필드만 빼고 한 번 더 (호환 재시도 — 횟수에 넣지 않는다)
            if (
                use_thinking_budget
                and not compat_retried
                and re.match(r"^HTTP 400", reason)
                and "thinkingConfig" in reason
            ):
                compat_retried = True
                use_thinking_budget = False
                attempt -= 1
                last_reason = reason
                logger.warning(
                    "가사 번역 Gemini thinkingConfig 거부(HTTP 400) → 빼고 다시 시도: %s", reason
                )
                continue
        else:
            finish_reason = _gemini_finish_reason(data)
            text = _extract_gemini_text(data)
            out = _parse_llm_translation_text(text, expected)
            if out is not None and len(out) == expected:
                if attempt > 1 or compat_retried:
                    logger.warning(
                        "가사 번역 Gemini 재시도 성공: %d줄 (%d차 시도)", expected, attempt
                    )
                return out
            if finish_reason == "MAX_TOKENS":
                reason = f"finishReason=MAX_TOKENS(maxOutputTokens={max_output_tokens})"
            elif finish_reason and finish_reason != "STOP":
                reason = f"finishReason={finish_reason}"
            else:
                reason = _gemini_describe_line_mismatch(text, expected)
        last_reason = reason
        # 일시 오류만 10초 예산 안에서 한 번 짧게 재시도한다 — MAX_TOKENS·줄 수 불일치는 바로 폴백
        if (
            not transient_retry_used
            and attempt < max_attempts
            and _gemini_transient_retryable(reason)
            and (deadline - loop.time()) > 1.5
        ):
            transient_retry_used = True
            logger.warning(
                "가사 번역 Gemini 일시 오류 재시도(%d/%d): %s (%d줄)",
                attempt + 1, max_attempts, reason, expected,
            )
            if re.match(r"^HTTP (?:429|5\d\d)", reason):
                delay = min(
                    float(LYRICS_TRANSLATE_GEMINI_RETRY_DELAY_SECONDS),
                    max(0.0, deadline - loop.time() - 1.0),
                )
                if delay > 0:
                    await asyncio.sleep(delay)
            continue
        break
    logger.warning(
        "가사 번역 Gemini 실패 → 다음 제공자/무료 폴백: %s (%s %d줄)", last_reason, source_lang, expected
    )
    return None


async def _openai_translate_lines_batch(
    lines: Sequence[str], source_lang: str, target: str, config: Dict[str, str]
) -> Optional[List[str]]:
    """OpenAI 챗 완성 (기본 gpt-4o-mini) — REST /v1/chat/completions · 시적인 한국어 번역."""
    key = str(config.get("openai_key") or "").strip()
    if not key:
        return None
    model = str(config.get("openai_model") or LYRICS_TRANSLATE_OPENAI_DEFAULT_MODEL).strip()
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": _LYRICS_TRANSLATE_LLM_SYSTEM_PROMPT},
            {"role": "user", "content": _build_lyrics_llm_user_prompt(lines, source_lang)},
        ],
        "temperature": 0.35,
    }
    data = await _lyrics_translate_http_post_json(
        LYRICS_TRANSLATE_OPENAI_URL, payload, {"Authorization": "Bearer " + key},
        LYRICS_TRANSLATE_LLM_TIMEOUT_SECONDS,
    )
    out = _parse_llm_translation_text(_extract_openai_text(data), len(lines))
    if out is None or len(out) != len(lines):
        return None
    return out


async def _deepl_translate_lines_batch(
    lines: Sequence[str], source_lang: str, target: str, config: Dict[str, str]
) -> Optional[List[str]]:
    """DeepL 번역 — 무료 키(:fx)는 api-free.deepl.com, 프로 키는 api.deepl.com · 줄 배열을 그대로 보낸다."""
    key = str(config.get("deepl_key") or "").strip()
    if not key:
        return None
    url = lyrics_translate_deepl_endpoint(key)
    source_code = _LYRICS_DEEPL_SOURCE_CODES.get(source_lang, "EN")
    target_code = "KO" if str(target).lower().startswith("ko") else str(target).upper()
    payload = {
        "text": [str(line) for line in lines],
        "source_lang": source_code,
        "target_lang": target_code,
        "preserve_formatting": True,
    }
    data = await _lyrics_translate_http_post_json(
        url, payload, {"Authorization": "DeepL-Auth-Key " + key}, LYRICS_TRANSLATE_DEEPL_TIMEOUT_SECONDS
    )
    if not isinstance(data, dict):
        return None
    translations = data.get("translations")
    if not isinstance(translations, list) or len(translations) != len(lines):
        return None
    out: List[str] = []
    for item in translations:
        if not isinstance(item, dict):
            return None
        text = item.get("text")
        if not isinstance(text, str):
            return None
        out.append(text.strip())
    if not any(out):
        return None
    return out


async def _premium_translate_lines_batch(
    lines: Sequence[str], source_lang: str, target: str, config: Dict[str, str]
) -> Tuple[Optional[List[str]], str]:
    """우선순위 체인 — Gemini → OpenAI → DeepL. 줄 수가 안 맞거나 실패하면 다음 제공자로 넘어간다."""
    expected = len(lines)
    chain = (
        ("gemini", _gemini_translate_lines_batch),
        ("openai", _openai_translate_lines_batch),
        ("deepl", _deepl_translate_lines_batch),
    )
    for name, func in chain:
        if name == "gemini" and not config.get("gemini_key"):
            continue
        if name == "openai" and not config.get("openai_key"):
            continue
        if name == "deepl" and not config.get("deepl_key"):
            continue
        try:
            translated = await func(lines, source_lang, target, config)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "가사 번역 %s 예외 → 다음 제공자/무료 폴백: %s: %s (%d줄)",
                name, type(exc).__name__, exc, expected,
            )
            logger.debug("가사 번역 제공자 실패 상세", exc_info=True)
            translated = None
        if isinstance(translated, list) and len(translated) == expected and any(str(t).strip() for t in translated):
            return [str(t).strip() for t in translated], name
        if name != "gemini":
            # gemini 는 실패 시 정확한 이유를 이미 한 줄 경고로 남긴다
            logger.warning("가사 번역 %s 실패 → 다음 제공자/무료 폴백 (%d줄)", name, expected)
    return None, ""


async def _free_translate_lines_batch(
    lines: Sequence[str], source_lang: str, target: str
) -> Tuple[Optional[List[str]], str]:
    """무료 폴백 — Google Translate gtx(명시적 sl) → MyMemory. 실패해도 예외 없음.

    Bot UI 17.0: 무료 폴백 전체 시간을 LYRICS_TRANSLATE_FREE_TOTAL_TIMEOUT_SECONDS(기본 6초) 로 제한한다 —
    여러 묶음을 순서대로 부르다 합계가 수십 초로 늘어나 사용자를 기다리게 하지 않는다.
    예산이 떨어지면 그 자리에서 포기하고 `(None, "")` 를 돌려준다.
    """
    batch_texts = [str(line) for line in lines]
    loop = asyncio.get_running_loop()
    deadline = loop.time() + float(LYRICS_TRANSLATE_FREE_TOTAL_TIMEOUT_SECONDS)

    def _remaining() -> float:
        return deadline - loop.time()

    def _call_timeout() -> float:
        return max(0.3, min(float(LYRICS_TRANSLATE_TIMEOUT_SECONDS), _remaining()))

    translated = await _google_translate_lines_batch(batch_texts, target, source_lang, _call_timeout())
    if translated is None and len(batch_texts) > 1 and _remaining() > 0.5:
        # 줄 정렬이 어긋났으면 10줄씩 잘라 재시도 (줄바꿈 보존 확률을 높인다)
        translated = []
        ok_all = True
        for start in range(0, len(batch_texts), 10):
            if _remaining() <= 0.3:
                ok_all = False
                break
            chunk = batch_texts[start:start + 10]
            piece = await _google_translate_lines_batch(chunk, target, source_lang, _call_timeout())
            if piece is None or len(piece) != len(chunk):
                ok_all = False
                break
            translated.extend(piece)
        if not ok_all or len(translated) != len(batch_texts):
            translated = None
    if translated is not None and len(translated) == len(batch_texts):
        return translated, "google"
    # MyMemory 폴백 — 450자 이하 소묶음으로 (남은 예산 안에서만)
    translated = []
    ok_all = True
    for start in range(0, len(batch_texts), 10):
        if _remaining() <= 0.3:
            ok_all = False
            break
        chunk = batch_texts[start:start + 10]
        if len("\n".join(chunk)) > LYRICS_TRANSLATE_MYMEMORY_MAX_CHARS:
            chunk = chunk[:1]
        piece = await _mymemory_translate_lines_batch(chunk, source_lang, target, _call_timeout())
        if piece is None or len(piece) != len(chunk):
            ok_all = False
            break
        translated.extend(piece)
    if not ok_all or len(translated) != len(batch_texts):
        return None, ""
    return translated, "mymemory"


def _lyrics_translate_batches(
    indices: Sequence[int], original: Sequence[str], max_lines: int, max_chars: int
) -> List[List[int]]:
    """줄 인덱스를 (줄 수 · 글자 수) 한도 안에서 묶음으로 나눈다."""
    batches: List[List[int]] = []
    current: List[int] = []
    current_chars = 0
    for i in indices:
        text = original[i]
        if current and (len(current) >= max_lines or current_chars + len(text) + 1 > max_chars):
            batches.append(current)
            current = []
            current_chars = 0
        current.append(i)
        current_chars += len(text) + 1
    if current:
        batches.append(current)
    return batches


async def translate_lyrics_lines(texts: Sequence[str], target: str = LYRICS_TRANSLATE_TARGET) -> Dict[str, Any]:
    """가사 줄 목록을 한국어로 번역한다 — 줄별 언어 감지 → 언어별 묶음 → 제공자 우선순위 체인.

    반환: `{ ok, translated, lines: [번역문 ...] (원문과 같은 길이), source_lang, provider, failed }`.
    - 한국어 줄 · 빈 줄은 번역하지 않고 빈 문자열로 둔다 (외부 요청 0 · 에코 금지).
    - 외국어 줄은 ja / en / zh-CN 으로 묶어 각각 명시적 원문 언어로 번역한다 (sl=auto 금지).
    - 제공자가 원문을 그대로 돌려준 에코 줄도 빈 문자열로 지운다.
    """
    original = [str(text) for text in texts]
    count = len(original)
    if count == 0:
        return {"ok": True, "translated": False, "lines": [], "source_lang": "unknown", "provider": "", "failed": 0}
    result_lines = [""] * count
    line_langs = [classify_lyrics_line(text) for text in original]
    groups: Dict[str, List[int]] = {}
    for idx, lang in enumerate(line_langs):
        if lang in _LYRICS_FOREIGN_LANGS:
            groups.setdefault(lang, []).append(idx)
    if not groups:
        source_lang = "ko" if any(lang == "ko" for lang in line_langs) else "unknown"
        return {"ok": True, "translated": False, "lines": result_lines, "source_lang": source_lang, "provider": "", "failed": 0}

    config = resolve_lyrics_translate_config()
    has_premium = bool(config.get("gemini_key") or config.get("openai_key") or config.get("deepl_key"))
    providers_used: List[str] = []
    failed = 0
    for source_lang in _LYRICS_FOREIGN_LANGS:
        indices = groups.get(source_lang)
        if not indices:
            continue
        chunks = _lyrics_translate_batches(
            indices, original, LYRICS_TRANSLATE_LLM_BATCH_LINES, LYRICS_TRANSLATE_LLM_BATCH_CHARS
        )
        for chunk in chunks:
            chunk_texts = [original[i] for i in chunk]
            translated: Optional[List[str]] = None
            provider = ""
            if has_premium:
                translated, provider = await _premium_translate_lines_batch(chunk_texts, source_lang, target, config)
            if translated is None:
                # 무료 폴백은 더 작은 묶음(40줄 · 1200자)으로 나눠 요청한다
                free_chunks = _lyrics_translate_batches(
                    chunk, original, LYRICS_TRANSLATE_BATCH_LINES, LYRICS_TRANSLATE_BATCH_CHARS
                )
                collected: List[str] = []
                ok_all = True
                for free_chunk in free_chunks:
                    piece, used = await _free_translate_lines_batch(
                        [original[i] for i in free_chunk], source_lang, target
                    )
                    if piece is None or len(piece) != len(free_chunk):
                        ok_all = False
                        break
                    collected.extend(piece)
                    if used and not provider:
                        provider = used
                if ok_all and len(collected) == len(chunk):
                    translated = collected
                    if has_premium:
                        # Bot UI 16.9: 한 곡 안에서 제미나이·무료 번역이 조용히 섞이지 않게 폴백 사실을 한 줄 경고로 남긴다
                        logger.warning(
                            "가사 번역 유료 제공자 실패로 무료 %s 폴백 — %s %d줄 (곡 안에서 번역기가 섞일 수 있음)",
                            provider or "free", source_lang, len(chunk),
                        )
            if translated is None or len(translated) != len(chunk):
                failed += len(chunk)
                continue
            if provider:
                providers_used.append(provider)
            for pos, i in enumerate(chunk):
                value = str(translated[pos] or "").strip()
                # 에코 금지 — 번역문이 원문과 같으면(대소문자 · 공백 무시) tr 을 비운다
                if value and _normalize_lyrics_echo(value) != _normalize_lyrics_echo(original[i]):
                    result_lines[i] = value
    # Bot UI 16.7: 한 곡 안에서 존댓말(~입니다)과 반말(~해)이 섞이지 않도록 다수 말투로 어미를 통일한다
    result_lines = harmonize_lyrics_speech_register(result_lines)
    translated_count = sum(1 for line in result_lines if line)
    source_lang = max(
        groups.keys(), key=lambda lang: (len(groups[lang]), -_LYRICS_FOREIGN_LANGS.index(lang))
    )
    return {
        "ok": True,
        "translated": translated_count > 0,
        "lines": result_lines,
        "source_lang": source_lang,
        "provider": ",".join(dict.fromkeys(providers_used)),
        "failed": failed,
    }


async def attach_lyrics_translation(payload: Dict[str, Any], target: str = LYRICS_TRANSLATE_TARGET) -> Dict[str, Any]:
    """가사 응답에 한국어 번역을 붙인다 — 한국어 줄은 건너뛰고(에코 0 · 외부 요청 0), 제공자별 캐시."""
    if not isinstance(payload, dict):
        return payload
    if not payload.get("found"):
        payload["translated"] = False
        return payload
    # Bot UI 16.6: YouTube 수동 자막의 사람 한국어 번역(원문 + ko 짝)이 이미 줄마다 붙어 있으면
    #   기계 번역(Google·Gemini 등)으로 덮어쓰지 않고 그대로 돌려준다.
    if payload.get("translation_provider") == "youtube-cc" and any(
        isinstance(line, dict) and str(line.get("tr") or "").strip()
        for line in (payload.get("lines") or [])
    ):
        payload.setdefault("translated", True)
        payload.setdefault("target_lang", target)
        return payload
    lines = payload.get("lines") if isinstance(payload.get("lines"), list) else []
    plain = payload.get("plain") if isinstance(payload.get("plain"), str) else ""
    synced_texts = [str(line.get("text") or "").strip() for line in lines if isinstance(line, dict)]
    if synced_texts:
        texts = synced_texts
    else:
        texts = [line.strip() for line in plain.split("\n")]
    texts = texts[:LYRICS_TRANSLATE_MAX_LINES]
    combined = "\n".join(text for text in texts if text)
    if not combined.strip():
        payload["translated"] = False
        payload["translation_skipped"] = "empty"
        return payload
    line_langs = [classify_lyrics_line(text) for text in texts]
    foreign_langs = [lang for lang in line_langs if lang in _LYRICS_FOREIGN_LANGS]
    if not foreign_langs:
        payload["translated"] = False
        payload["translation_skipped"] = "korean"
        return payload
    source_lang = max(
        _LYRICS_FOREIGN_LANGS,
        key=lambda lang: (foreign_langs.count(lang), -_LYRICS_FOREIGN_LANGS.index(lang)),
    )
    provider_tag = lyrics_translate_provider_tag()
    cache_key = lyrics_translation_cache_key(texts, target, provider_tag=provider_tag)
    cached = _LYRICS_TRANSLATE_CACHE.get(cache_key)
    if cached is None:
        try:
            outcome = await translate_lyrics_lines(texts, target)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("가사 번역 중 오류(무시)", exc_info=True)
            outcome = {"ok": False, "translated": False, "lines": [""] * len(texts), "failed": len(texts)}
        cached = {
            "ok": bool(outcome.get("ok", True)),
            "translated": bool(outcome.get("translated")),
            "lines": list(outcome.get("lines") or [""] * len(texts)),
            "source_lang": outcome.get("source_lang") or source_lang,
            "provider": outcome.get("provider") or provider_tag,
            "failed": int(outcome.get("failed") or 0),
        }
        if cached["translated"]:
            _LYRICS_TRANSLATE_CACHE.put(cache_key, cached, LYRICS_TRANSLATE_CACHE_TTL_SECONDS)
    payload["translated"] = bool(cached.get("translated"))
    payload["target_lang"] = target
    payload["detected_lang"] = cached.get("source_lang") or source_lang
    payload["translation_provider"] = cached.get("provider") or provider_tag
    translated_lines = cached.get("lines") or []
    if synced_texts:
        for idx, line in enumerate(lines):
            if not isinstance(line, dict):
                continue
            # Bot UI 16.7: 사람 번역(tr)이 이미 붙어 있는 줄은 기계 번역으로 덮어쓰지 않는다
            if str(line.get("tr") or "").strip():
                continue
            original_text = str(line.get("text") or "").strip()
            text = str(translated_lines[idx]).strip() if idx < len(translated_lines) else ""
            if text and _normalize_lyrics_echo(text) != _normalize_lyrics_echo(original_text):
                line["tr"] = text
    elif payload.get("translated"):
        plain_pairs: List[str] = []
        for idx, line in enumerate(texts):
            text = str(translated_lines[idx]).strip() if idx < len(translated_lines) else ""
            if text and _normalize_lyrics_echo(text) != _normalize_lyrics_echo(line):
                plain_pairs.append(text)
            else:
                plain_pairs.append("")
        joined = "\n".join(plain_pairs).strip("\n")
        if joined.strip():
            payload["plain_tr"] = joined
        else:
            payload["translated"] = False
    return payload


# ---------------------------------------------------------------------------
# aiohttp 앱
# ---------------------------------------------------------------------------
def _maybe_gzip_response(request: web.Request, response: web.StreamResponse) -> bool:
    """Bot UI 14.0: 큰 HTML/JSON 응답을 gzip 으로 압축한다 (~500KB → ~75KB).

    `GET /` 의 인라인 HTML/CSS/JS 덩어리를 Cloudflare 터널에서도 6~7배 빠르게 받는다.
    WebSocket·작은 응답·이미 압축된 응답은 건드리지 않는다.
    """
    if request.method not in ("GET", "HEAD"):
        return False
    path = request.path.rstrip("/") or "/"
    if path not in GZIP_RESPONSE_PATHS:
        return False
    if not isinstance(response, web.Response):
        return False
    if response.body is None or response.headers.get("Content-Encoding"):
        return False
    if response.status < 200 or response.status in (204, 304):
        return False
    accept = (request.headers.get("Accept-Encoding") or "").lower()
    if "gzip" not in accept:
        return False
    raw = response.body
    if len(raw) < GZIP_MIN_BYTES:
        return False
    compressed = gzip.compress(raw, compresslevel=6)
    response.body = compressed
    response.headers["Content-Encoding"] = "gzip"
    response.headers["Content-Length"] = str(len(compressed))
    existing_vary = response.headers.get("Vary", "")
    if "accept-encoding" not in existing_vary.lower():
        response.headers["Vary"] = (
            f"{existing_vary}, Accept-Encoding" if existing_vary else "Accept-Encoding"
        )
    return True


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
    # Bot UI 14.0: gzip 압축은 보안 헤더를 붙인 뒤에 (WebSocket 응답은 해당 없음)
    try:
        _maybe_gzip_response(request, response)
    except Exception:
        logger.debug("응답 gzip 압축을 건너썼어요", exc_info=True)
    return response


def json_response(payload: Dict[str, Any], *, status: int = 200) -> web.Response:
    return web.json_response(
        payload,
        status=status,
        dumps=lambda obj: json.dumps(obj, ensure_ascii=False),
    )


def _error_response(message: str, status: int) -> web.Response:
    return json_response({"ok": False, "error": message}, status=status)


# ---------------------------------------------------------------------------
# Bot UI 16.6: 썸네일 same-origin 프록시 — SSRF 허용 목록 · 6시간 LRU 캐시
# ---------------------------------------------------------------------------
def validate_thumb_proxy_url(raw_url: Any) -> Optional[str]:
    """`GET /api/thumb?url=` 로 받을 수 있는 주소인지 검증한다 — https + 허용된 썸네일 호스트만.

    `http://` · 다른 호스트 · 포트(443 외) · 사용자 정보(`user@host`) · 2048자를 넘는 주소는 모두 거부한다.
    """
    if not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if not candidate or len(candidate) > THUMB_PROXY_MAX_URL_LENGTH:
        return None
    try:
        parsed = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host not in THUMB_PROXY_ALLOWED_HOSTS:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port not in (None, 443):
        return None
    return candidate


def is_allowed_thumb_content_type(content_type: Any) -> bool:
    """업스트림 응답 Content-Type 이 이미지(`image/…`)인지 확인한다."""
    ctype = str(content_type or "").split(";", 1)[0].strip().lower()
    return ctype.startswith("image/")


class ThumbProxyCache:
    """Bot UI 16.6: 썸네일 프록시 메모리 LRU 캐시 — 최대 32개 · 6시간 TTL."""

    def __init__(self, max_entries: int = THUMB_PROXY_CACHE_MAX_ENTRIES):
        self.max_entries = max(1, int(max_entries))
        self._entries: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            stored_at, entry = item
            current = time.time() if now is None else now
            if current - stored_at >= THUMB_PROXY_CACHE_TTL_SECONDS:
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return dict(entry)

    def put(
        self, key: str, content_type: str, body: bytes, now: Optional[float] = None
    ) -> None:
        with self._lock:
            current = time.time() if now is None else now
            self._entries[key] = (
                current,
                {"content_type": str(content_type), "body": bytes(body)},
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_THUMB_PROXY_CACHE = ThumbProxyCache()


def clear_thumb_proxy_cache() -> None:
    """테스트·재시작용 — 썸네일 프록시 메모리 캐시를 비운다."""
    _THUMB_PROXY_CACHE.clear()


def thumb_proxy_cache_size() -> int:
    return len(_THUMB_PROXY_CACHE)


async def _thumb_proxy_fetch_bytes(url: str) -> Optional[Tuple[str, bytes]]:
    """허용된 썸네일 URL 에서 이미지를 받아 `(Content-Type, 바이트)` 로 돌려준다. 실패하면 None.

    5초 타임아웃 · 3MB 상한 · `image/…` Content-Type 검사 · 리다이렉트는 최대 2번까지
    매번 같은 SSRF 허용 목록으로 다시 검증한다.
    """
    timeout = aiohttp.ClientTimeout(total=THUMB_PROXY_TIMEOUT_SECONDS)
    headers = {"Accept": "image/*,*/*;q=0.8", "User-Agent": THUMB_PROXY_USER_AGENT}
    current = url
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for _ in range(THUMB_PROXY_MAX_REDIRECTS + 1):
                async with session.get(current, headers=headers, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308):
                        location = response.headers.get("Location") or ""
                        next_url = validate_thumb_proxy_url(urllib.parse.urljoin(current, location))
                        if not next_url:
                            return None
                        current = next_url
                        continue
                    if response.status != 200:
                        return None
                    content_type = (response.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
                    if not is_allowed_thumb_content_type(content_type):
                        return None
                    declared = (response.headers.get("Content-Length") or "").strip()
                    if declared.isdigit() and int(declared) > THUMB_PROXY_MAX_BYTES:
                        return None
                    chunks: List[bytes] = []
                    total = 0
                    async for chunk in response.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > THUMB_PROXY_MAX_BYTES:
                            return None
                        chunks.append(chunk)
                    body = b"".join(chunks)
                    if not body:
                        return None
                    return content_type, body
            return None
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.debug("썸네일 프록시 가져오기 실패(무시): %s", current, exc_info=True)
        return None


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
        notices_path: Optional[str] = None,
        changelog_path: Optional[str] = None,
        sessions_path: Optional[str] = None,
    ) -> None:
        self.bot = bot
        self.host = host if host is not None else resolve_dashboard_host(environ)
        self.port = port if port is not None else resolve_dashboard_port(environ)
        self.secret_path = secret_path or resolve_dashboard_secret_path()
        if not os.path.isabs(self.secret_path):
            # Bot UI 14.0: 상대 경로가 들어와도 실행 cwd 가 아니라 web_dashboard.py 옆 기준
            self.secret_path = os.path.join(DASHBOARD_BASE_DIR, self.secret_path)
        self._environ = environ
        # 관리자 소식(.notices.json)은 .dashboard_secret 과 같은 폴더에 저장한다
        self.notices_path = notices_path or resolve_notices_path(
            os.path.dirname(os.path.abspath(self.secret_path))
        )
        self.changelog_path = changelog_path or resolve_changelog_path()
        # Bot UI 12.5: 로그인 세션 영속 저장 파일 (같은 폴더 · .gitignore · 0600)
        # Bot UI 14.0: 절대경로로 고정 — 실행 cwd 가 달라도 항상 같은 파일을 읽고 쓴다.
        # 기본값은 언제나 web_dashboard.py 옆(DASHBOARD_BASE_DIR)이고, 테스트·호출자가
        # 비밀 파일 경로를 넘기면 그 옆 폴더에 둔다.
        if sessions_path:
            resolved_sessions = sessions_path
            if not os.path.isabs(resolved_sessions):
                resolved_sessions = os.path.join(DASHBOARD_BASE_DIR, resolved_sessions)
        else:
            resolved_sessions = resolve_sessions_path(
                os.path.dirname(os.path.abspath(self.secret_path))
            )
        self.sessions_path = os.path.abspath(resolved_sessions)
        # Discord OAuth2 서버 세션 저장소 (쿠키에는 임의 토큰만, access token 은 저장·노출하지 않는다)
        self._discord_sessions: Dict[str, Dict[str, Any]] = {}
        # Bot UI 12.5: 관리자 세션(토큰 해시 → 만료) · 로그아웃으로 취소된 해시
        self._admin_sessions: Dict[str, Dict[str, Any]] = {}
        self._revoked_admin_sessions: Dict[str, int] = {}
        # 봇이 재시작돼도 로그인이 유지되도록 디스크에서 유효한 세션을 불러온다
        self._load_persisted_sessions()
        self._password: Optional[str] = password
        self._password_created = False
        self._password_from_env = False
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None
        self.app: Optional[web.Application] = None
        self.bound_port: Optional[int] = None
        self._tasks: Set[asyncio.Task] = set()
        # Bot UI 17.0: 가사 백그라운드 프리페치 — 이미 데운 곡 키 집합 (곡 변경·대기열 #1 때만 태운다)
        self._lyrics_prefetch_keys: Set[str] = set()
        self._maintenance_busy = False
        self._last_update: Dict[str, Any] = self._load_persisted_last_update()
        # Bot UI 13.4: 관리자 전용 새 업데이트 확인 — 5분 캐시(checked_at) · 백그라운드 비동기 태스크
        self._update_check: Dict[str, Any] = {
            "checked_at": 0.0,
            "update_available": False,
            "latest_commit_short": "",
            "local_commit_short": "",
            "remote_commit": "",
            "remote_version": "",
        }
        self._update_check_task: Optional[asyncio.Task] = None
        # Bot UI 14.1: 하드웨어 캐시 — 서버마다 깨끗하게 시작하고, 배경 갱신 루프를 돌린다
        reset_hardware_cache()
        # Bot UI 14.5: 허용 사용자 이름 캐시도 서버마다 깨끗하게 시작한다
        reset_allowed_user_name_cache()
        self._hardware_task: Optional[asyncio.Task] = None
        self._hardware_admin_seen = False
        # Bot UI 12.4: 실시간 WebSocket(/ws/control) 클라이언트 → 구독·권한 정보
        self._ws_clients: Dict[Any, Dict[str, Any]] = {}

    # ----- 웹 업데이트 진행·결과 상태 (관리자 전용 /api/status.last_update) -----
    def _load_persisted_last_update(self) -> Dict[str, Any]:
        base: Dict[str, Any] = {
            "status": "idle",
            "message": "",
            "detail": "",
            "commits": [],
            "version": "",
            "updated_at": None,
            "updated_at_text": "",
        }
        status_path = getattr(self.bot, "status_file_path", None)
        bot_mod = _bot_module()
        reader = getattr(bot_mod, "read_status_record", None)
        if (
            not isinstance(status_path, str)
            or not status_path.strip()
            or not callable(reader)
        ):
            return base
        try:
            record = reader(status_path) or {}
        except Exception:
            return base
        note = record.get("last_web_update") if isinstance(record, dict) else None
        if not isinstance(note, dict) or not note:
            return base
        try:
            version = str(note.get("version") or bot_mod.format_bot_ui_version())
        except Exception:
            version = str(note.get("version") or "")
        stamp = ""
        updated_at = note.get("updated_at")
        if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool):
            try:
                stamp = bot_mod.format_kst_timestamp(float(updated_at))
            except Exception:
                stamp = ""
        else:
            updated_at = None
        commits = note.get("commits")
        base.update(
            status="updated",
            message=UPDATE_STATUS_MESSAGES["updated"],
            commits=[str(item) for item in commits] if isinstance(commits, list) else [],
            version=version,
            updated_at=updated_at,
            updated_at_text=stamp,
        )
        return base

    def get_last_update(self) -> Dict[str, Any]:
        """마지막 웹 업데이트 단계·결과 사본 (관리자만 볼 수 있게 호출부에서 제한)."""
        snapshot = dict(self._last_update)
        snapshot["commits"] = list(self._last_update.get("commits") or [])
        return snapshot

    # ----- Bot UI 13.4: 관리자 전용 새 업데이트 확인 (5분 캐시 · 백그라운드) -----
    def get_update_info(self) -> Dict[str, Any]:
        """마지막으로 확인한 새 업데이트 정보 (관리자 인증된 응답에만 붙인다)."""
        info = self._update_check
        return {
            "update_available": bool(info.get("update_available")),
            "latest_commit_short": str(info.get("latest_commit_short") or ""),
            "local_commit_short": str(info.get("local_commit_short") or ""),
            "remote_commit": str(info.get("remote_commit") or ""),
            "remote_version": str(info.get("remote_version") or ""),
        }

    def schedule_update_check(self, *, now: Optional[float] = None, force: bool = False) -> bool:
        """5분(300초)마다 한 번, 백그라운드 태스크로 origin/main 새 커밋을 확인한다.

        /api/status 는 여기서 캐시된 값만 읽으므로 절대 기다리지 않는다. 확인 중이거나
        마지막 확인이 5분 안이면 아무것도 하지 않는다. 새 태스크를 띄웠으면 True.
        """
        running = self._update_check_task
        if running is not None and not running.done():
            return False
        stamp = time.time() if now is None else float(now)
        last = float(self._update_check.get("checked_at") or 0.0)
        if not force and stamp - last < UPDATE_CHECK_INTERVAL_SECONDS:
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        # 확인을 시작할 때 시각을 미리 기록해 반복 요청이 같은 git 명령을 겹쳐 실행하지 않게 한다
        self._update_check["checked_at"] = stamp
        task = loop.create_task(self._run_update_check())
        self._update_check_task = task
        self._tasks.add(task)
        task.add_done_callback(self._on_update_check_done)
        return True

    def _on_update_check_done(self, task: asyncio.Task) -> None:
        if self._update_check_task is task:
            self._update_check_task = None
        self._tasks.discard(task)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("웹 대시보드 업데이트 확인 태스크 오류(무시)", exc_info=True)

    async def _run_update_check(self) -> None:
        repo_dir = resolve_update_repo_dir(self.bot)
        result = await check_update_available(repo_dir)
        self._update_check.update(
            update_available=bool(result.get("update_available")),
            latest_commit_short=str(result.get("latest_commit_short") or ""),
            local_commit_short=str(result.get("local_commit_short") or ""),
            remote_commit=str(result.get("remote_commit") or ""),
            remote_version=str(result.get("remote_version") or ""),
        )

    def _attach_admin_update_info(self, payload: Dict[str, Any]) -> None:
        """관리자 인증된 스냅샷에만 새 업데이트 정보를 붙인다 (공개 응답에는 절대 넣지 않는다)."""
        try:
            self.schedule_update_check()
        except Exception:
            logger.debug("업데이트 확인 예약 실패(무시)", exc_info=True)
        info = self.get_update_info()
        payload["update_available"] = info["update_available"]
        payload["latest_commit_short"] = info["latest_commit_short"]
        payload["remote_commit"] = info["remote_commit"]
        payload["remote_version"] = info["remote_version"]


    def _set_last_update(
        self,
        status: str,
        message: str = "",
        *,
        detail: str = "",
        commits: Optional[List[Any]] = None,
        version: str = "",
    ) -> Dict[str, Any]:
        bot_mod = _bot_module()
        if not version:
            try:
                version = bot_mod.format_bot_ui_version()
            except Exception:
                version = ""
        now = time.time()
        try:
            stamp = bot_mod.format_kst_timestamp(now)
        except Exception:
            stamp = ""
        self._last_update = {
            "status": status,
            "message": message or UPDATE_STATUS_MESSAGES.get(status, ""),
            "detail": detail,
            "commits": [str(item) for item in (commits or []) if str(item).strip()],
            "version": version,
            "updated_at": now,
            "updated_at_text": stamp,
        }
        return self.get_last_update()

    def _on_update_state(self, state: Dict[str, Any]) -> None:
        stage = str((state or {}).get("stage") or "")
        commits = list((state or {}).get("commits") or [])
        version = str((state or {}).get("version") or "")
        detail = str((state or {}).get("detail") or "")
        if stage in ("fetching", "merging", "up-to-date", "restarting", "updated"):
            self._set_last_update(stage, commits=commits, version=version)
        elif stage == "error":
            self._set_last_update("error", detail=detail, commits=commits, version=version)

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
        # Bot UI 14.0: /admin 별칭도 같은 대시보드(관리 페이지 탭 포함)를 연다
        app.router.add_get("/admin", self.handle_dashboard_page)
        app.router.add_get("/api/status", self.handle_status)
        # Bot UI 14.5: 실시간 싱크 가사 (LRCLIB · 공개 · 메모리 캐시)
        app.router.add_get("/api/lyrics", self.handle_lyrics)
        # Bot UI 16.0: 가사 한국어 번역 (일본어·영어 가사 뜻) — 같은 핸들러의 translate=1 강제 버전
        app.router.add_get("/api/lyrics/translate", self.handle_lyrics_translate)
        # Bot UI 16.6: 썸네일 same-origin 프록시 (SSRF 허용 목록 · 6시간 캐시 · CORS 오염으로 가사 블러가 사라지던 문제 픽스)
        app.router.add_get("/api/thumb", self.handle_thumb)
        app.router.add_get("/api/search", self.handle_search_get)
        app.router.add_post("/api/search", self.handle_search_post)
        app.router.add_post("/api/action", self.handle_action)
        # Bot UI 12.4: 실시간 볼륨·상태 WebSocket
        app.router.add_get("/ws/control", self.handle_ws_control)
        # Bot UI 12.0: 소식(공개) · 관리자 소식 작성(관리자) · Discord OAuth2 · 로그아웃
        app.router.add_get("/api/changelog", self.handle_changelog)
        app.router.add_post("/api/notices", self.handle_notice_create)
        app.router.add_delete("/api/notices/{notice_id}", self.handle_notice_delete)
        # Bot UI 14.0: 관리자 전용 업데이트 허용 사용자 추가·삭제
        app.router.add_post("/api/allowed-users", self.handle_allowed_user_add)
        app.router.add_delete("/api/allowed-users/{user_id}", self.handle_allowed_user_delete)
        app.router.add_get("/api/auth/login", self.handle_discord_login)
        app.router.add_get("/api/auth/callback", self.handle_discord_callback)
        app.router.add_post("/api/logout", self.handle_api_logout)
        # Bot UI 12.5: /api/auth/logout 별칭도 같은 로그아웃 처리를 한다
        app.router.add_post("/api/auth/logout", self.handle_api_logout)
        # Bot UI 14.1: 하드웨어 캐시를 백그라운드로 미리 채우고 주기적으로 갱신 (요청 경로는 절대 기다리지 않는다)
        app.on_startup.append(self._on_app_startup)
        app.on_cleanup.append(self._on_app_cleanup)
        return app

    async def _on_app_startup(self, app: web.Application) -> None:
        # 배터리 캐시만 미리 데운다 (RAM·저장공간은 인증된 요청이 올 때만 — 공개 응답은 읽지 않는다)
        get_cached_hardware_snapshot(_bot_module(), keys=_HARDWARE_PUBLIC_KEYS)
        if self._hardware_task is None or self._hardware_task.done():
            self._hardware_task = asyncio.get_running_loop().create_task(self._hardware_refresh_loop())

    async def _hardware_refresh_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(HARDWARE_REFRESH_INTERVAL_SECONDS)
                get_cached_hardware_snapshot(_bot_module(), keys=_HARDWARE_PUBLIC_KEYS)
                if self._hardware_admin_seen:
                    get_cached_hardware_snapshot(_bot_module(), keys=("ram", "disk"))
        except asyncio.CancelledError:
            pass

    async def _on_app_cleanup(self, app: web.Application) -> None:
        task = self._hardware_task
        self._hardware_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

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
                "웹 대시보드 시작: http://%s:%s (비밀번호: 환경변수 DASHBOARD_PASSWORD)",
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
        for socket in list(self._ws_clients.keys()):
            try:
                if not socket.closed:
                    await socket.close(code=1001, message=b"dashboard stopping")
            except Exception:
                pass
        self._ws_clients.clear()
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
        if self.is_admin_authenticated(request):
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
        # Bot UI 12.5: 봇이 재시작돼도 관리자 로그인이 풀리지 않도록 세션을 디스크에 저장한다
        self.register_admin_session(token)
        # 쿠키를 실을 수 있게 HTTPSeeOther 대신 303 Response 를 돌려준다
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(
            SESSION_COOKIE_NAME,
            token,
            **session_cookie_kwargs(request, SESSION_TTL_SECONDS),
        )
        return response

    async def handle_logout(self, request: web.Request) -> web.StreamResponse:
        self._discard_discord_session(request)
        self.discard_admin_session(request)
        response = web.Response(
            status=303, headers={"Location": DASHBOARD_LOGIN_PATH}
        )
        response.del_cookie(SESSION_COOKIE_NAME, path="/")
        response.del_cookie(DISCORD_SESSION_COOKIE_NAME, path="/")
        response.del_cookie(DISCORD_STATE_COOKIE_NAME, path="/")
        return response

    # ----- Bot UI 12.0: 소식 · 관리자 공지 · Discord OAuth2 -----
    def _collect_news_entries(self) -> List[Dict[str, Any]]:
        """CHANGELOG.json 항목 + 관리자 소식(.notices.json)을 최신순으로 합친다."""
        return merge_changelog_and_notices(
            load_changelog_entries(self.changelog_path),
            load_notices(self.notices_path),
        )

    async def handle_thumb(self, request: web.Request) -> web.Response:
        """Bot UI 16.6: `GET /api/thumb?url=<encoded>` — 허용된 YouTube/Google 썸네일만 같은 출처로 대신 받아 온다."""
        raw_url = request.query.get("url") or ""
        url = validate_thumb_proxy_url(raw_url)
        if url is None:
            return _error_response("허용되지 않은 이미지 주소예요.", 400)
        cached = _THUMB_PROXY_CACHE.get(url)
        if cached is None:
            try:
                fetched = await _thumb_proxy_fetch_bytes(url)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("썸네일 프록시 처리 실패(무시)", exc_info=True)
                fetched = None
            if not fetched:
                return _error_response("이미지를 불러오지 못했어요.", 502)
            content_type, body = fetched
            if not is_allowed_thumb_content_type(content_type) or not body or len(body) > THUMB_PROXY_MAX_BYTES:
                return _error_response("이미지가 아니에요.", 502)
            _THUMB_PROXY_CACHE.put(url, content_type, body)
            cached = _THUMB_PROXY_CACHE.get(url)
        if cached is None:
            return _error_response("이미지를 불러오지 못했어요.", 502)
        response = web.Response(body=cached["body"], content_type=cached["content_type"])
        # Bot UI 16.6: 같은 출처에서 한 번 받은 썸네일은 브라우저도 6시간 캐시한다 (Cache-Control: public, max-age=21600)
        response.headers["Cache-Control"] = THUMB_PROXY_CACHE_CONTROL
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        return response

    async def handle_changelog(self, request: web.Request) -> web.Response:
        """공개 소식 목록 (누구나 · 로그인 불필요)."""
        entries = self._collect_news_entries()
        return json_response(
            {
                "ok": True,
                "entries": entries,
                "latest_version": entries[0].get("version", "") if entries else "",
            }
        )

    async def _read_json_object(self, request: web.Request):
        """JSON 본문을 dict 로 읽는다. 실패하면 (None, 오류 응답)을 돌려준다."""
        if (request.content_type or "").lower() != "application/json":
            return None, _error_response("Content-Type 은 application/json 이어야 해요.", 415)
        try:
            data = json.loads(await request.text())
        except (ValueError, UnicodeDecodeError):
            return None, _error_response("JSON 본문을 읽지 못했어요.", 400)
        except Exception:
            return None, _error_response("요청을 읽지 못했어요.", 400)
        if not isinstance(data, dict):
            return None, _error_response("JSON 객체가 필요해요.", 400)
        return data, None

    async def send_notice_discord_notification(
        self, notice: Dict[str, Any]
    ) -> Dict[str, Any]:
        """소식 임베드를 디스코드로 비동기 전송한다 — 실패해도 예외를 밖으로 던지지 않는다."""
        try:
            channels = await collect_notice_discord_channels(self.bot)
            if not channels:
                return {
                    "notified": False,
                    "error": "알림을 보낼 디스코드 채널을 찾지 못했어요.",
                }
            embed = build_notice_discord_embed(notice)
        except Exception as exc:
            logger.warning("소식 디스코드 알림 준비 실패: %s", exc)
            return {
                "notified": False,
                "error": _short_text(str(exc) or "알림 준비 실패", 120),
            }

        async def _send(channel: Any) -> None:
            send = getattr(channel, "send", None)
            if not callable(send):
                raise RuntimeError("채널에 메시지를 보낼 수 없어요.")
            result = send(embed=embed)
            if inspect.isawaitable(result):
                await asyncio.wait_for(
                    result, timeout=NOTICE_DISCORD_TIMEOUT_SECONDS
                )

        results = await asyncio.gather(
            *(_send(channel) for channel in channels), return_exceptions=True
        )
        sent_count = 0
        first_error = ""
        for channel, result in zip(channels, results):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.TimeoutError):
                    detail = "Discord 응답 시간이 초과됐어요."
                else:
                    detail = _short_text(
                        str(result) or result.__class__.__name__, 120
                    )
                logger.warning(
                    "소식 디스코드 알림 전송 실패 (channel=%s): %s",
                    getattr(channel, "id", "?"),
                    detail,
                )
                if not first_error:
                    first_error = detail
            else:
                sent_count += 1
        if sent_count > 0:
            return {"notified": True, "error": ""}
        return {
            "notified": False,
            "error": first_error or "디스코드 알림을 보내지 못했어요.",
        }

    async def handle_notice_create(self, request: web.Request) -> web.Response:
        """관리자 전용 — 소식(공지/업데이트)을 `.notices.json` 에 추가한다."""
        if not self.is_admin_authenticated(request):
            return _error_response("관리자 로그인이 필요해요.", 401)
        data, error = await self._read_json_object(request)
        if error is not None:
            return error
        notify_discord = coerce_notice_notify_flag(data)
        title = str(data.get("title") or "").strip()
        body = str(data.get("body") or "").strip()
        tag = str(data.get("tag") or "공지").strip()
        if tag not in NOTICE_TAGS:
            tag = "공지"
        if not title:
            return _error_response("소식 제목을 입력해 주세요.", 400)
        if len(title) > MAX_NOTICE_TITLE_LENGTH:
            return _error_response(
                f"제목은 {MAX_NOTICE_TITLE_LENGTH}자 이내로 적어 주세요.", 400
            )
        if not body:
            return _error_response("소식 내용을 입력해 주세요.", 400)
        if len(body) > MAX_NOTICE_BODY_LENGTH:
            return _error_response(
                f"내용은 {MAX_NOTICE_BODY_LENGTH}자 이내로 적어 주세요.", 400
            )
        try:
            notices = load_notices(self.notices_path)
            notice = build_notice_record(title, body, tag)
            notices.insert(0, notice)
            notices = notices[:MAX_NOTICES]
            save_notices(self.notices_path, notices)
        except OSError:
            logger.exception("관리자 소식을 저장하지 못했어요")
            return _error_response("소식을 저장하지 못했어요.", 500)
        discord_notified = False
        discord_notify_error = ""
        if notify_discord:
            result = await self.send_notice_discord_notification(notice)
            discord_notified = bool(result.get("notified"))
            discord_notify_error = str(result.get("error") or "")
        entries = self._collect_news_entries()
        message = "📢 소식을 등록했어요."
        if discord_notified:
            message = "📢 소식을 등록하고 디스코드에도 알렸어요."
        return json_response(
            {
                "ok": True,
                "notice": notice_to_entry(notice),
                "entries": entries,
                "message": message,
                "discord_notified": discord_notified,
                "discord_notify_error": discord_notify_error,
            }
        )

    async def handle_notice_delete(self, request: web.Request) -> web.Response:
        """관리자 전용 — 관리자가 쓴 소식(.notices.json)만 삭제한다."""
        if not self.is_admin_authenticated(request):
            return _error_response("관리자 로그인이 필요해요.", 401)
        notice_id = str(request.match_info.get("notice_id") or "").strip()
        if not notice_id:
            return _error_response("삭제할 소식을 찾지 못했어요.", 400)
        try:
            notices = load_notices(self.notices_path)
            remaining = [item for item in notices if str(item.get("id")) != notice_id]
            if len(remaining) == len(notices):
                return _error_response("그런 소식이 없어요.", 404)
            save_notices(self.notices_path, remaining)
        except OSError:
            logger.exception("관리자 소식을 삭제하지 못했어요")
            return _error_response("소식을 삭제하지 못했어요.", 500)
        entries = self._collect_news_entries()
        return json_response(
            {
                "ok": True,
                "deleted": notice_id,
                "entries": entries,
                "message": "🗑️ 소식을 삭제했어요.",
            }
        )

    # ----- Bot UI 12.5: 세션 영속 저장 (.dashboard_sessions.json · 0600 · 원자적 쓰기) -----
    def _load_persisted_sessions(self) -> None:
        """봇 재시작 뒤에도 로그인이 유지되도록 저장된 세션을 불러온다.

        만료된 항목은 불러오면서 정리한다. 토큰 원문은 로그에 남기지 않는다.
        """
        path = self.sessions_path
        now = time.time()
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError):
            logger.warning("대시보드 세션 파일을 읽지 못했어요 — 빈 세션으로 시작합니다")
            return
        if not isinstance(data, dict):
            return
        pruned = False
        discord_raw = data.get("discord_sessions")
        if isinstance(discord_raw, dict):
            for token, session in discord_raw.items():
                if (
                    not isinstance(token, str)
                    or not token
                    or not isinstance(session, dict)
                ):
                    continue
                try:
                    expires = float(session.get("expires_at") or 0)
                except (TypeError, ValueError):
                    continue
                if expires <= now:
                    pruned = True
                    continue
                user = session.get("user")
                guild_ids = session.get("guild_ids")
                try:
                    created = float(session.get("created_at") or now)
                except (TypeError, ValueError):
                    created = now
                self._discord_sessions[token] = {
                    "user": dict(user) if isinstance(user, dict) else {},
                    "guild_ids": None
                    if guild_ids is None
                    else [str(gid) for gid in guild_ids],
                    "created_at": created,
                    "expires_at": expires,
                }
        admin_raw = data.get("admin_sessions")
        if isinstance(admin_raw, dict):
            for token_hash, session in admin_raw.items():
                if not isinstance(token_hash, str) or not isinstance(session, dict):
                    continue
                try:
                    expires = float(session.get("expires_at") or 0)
                except (TypeError, ValueError):
                    continue
                if expires <= now:
                    pruned = True
                    continue
                try:
                    created = float(session.get("created_at") or now)
                except (TypeError, ValueError):
                    created = now
                self._admin_sessions[token_hash] = {
                    "created_at": created,
                    "expires_at": expires,
                }
        revoked_raw = data.get("revoked_admin")
        if isinstance(revoked_raw, dict):
            for token_hash, expires in revoked_raw.items():
                if not isinstance(token_hash, str):
                    continue
                try:
                    expiry = float(expires or 0)
                except (TypeError, ValueError):
                    continue
                if expiry <= now:
                    pruned = True
                    continue
                self._revoked_admin_sessions[token_hash] = int(expiry)
        if pruned:
            self._save_persisted_sessions()
        # Bot UI 14.0: 어떤 세션 파일을 불러왔는지 짧게 남긴다 (토큰 원문·해시는 절대 남기지 않는다)
        logger.info(
            "대시보드 세션 파일 불러움: %s (Discord %d · 관리자 %d)",
            path,
            len(self._discord_sessions),
            len(self._admin_sessions),
        )

    def _save_persisted_sessions(self) -> bool:
        """세션을 `.dashboard_sessions.json` 에 원자적으로 저장한다 (0600 권한).

        임시 파일에 쓴 뒤 `os.replace` 로 바꿔 끼운다. 실패해도 예외를 밖으로 내지 않고,
        로그에는 토큰 값을 절대 남기지 않는다.
        """
        payload = {
            "version": SESSIONS_STORE_VERSION,
            "discord_sessions": dict(self._discord_sessions),
            "admin_sessions": dict(self._admin_sessions),
            "revoked_admin": dict(self._revoked_admin_sessions),
        }
        path = self.sessions_path
        tmp_path = f"{path}.{os.getpid()}.tmp"
        try:
            directory = os.path.dirname(os.path.abspath(path)) or "."
            os.makedirs(directory, exist_ok=True)
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return True
        except OSError:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            logger.warning("대시보드 세션 파일을 저장하지 못했어요")
            return False

    def _prune_persisted_sessions(self) -> bool:
        """만료된 Discord · 관리자 세션과 취소 기록을 정리한다 (바뀐 게 있으면 저장)."""
        now = time.time()
        changed = False
        expired = [
            token
            for token, session in self._discord_sessions.items()
            if float(session.get("expires_at") or 0) <= now
        ]
        for token in expired:
            self._discord_sessions.pop(token, None)
            changed = True
        expired_admin = [
            token_hash
            for token_hash, session in self._admin_sessions.items()
            if float(session.get("expires_at") or 0) <= now
        ]
        for token_hash in expired_admin:
            self._admin_sessions.pop(token_hash, None)
            changed = True
        expired_revoked = [
            token_hash
            for token_hash, expiry in self._revoked_admin_sessions.items()
            if float(expiry or 0) <= now
        ]
        for token_hash in expired_revoked:
            self._revoked_admin_sessions.pop(token_hash, None)
            changed = True
        if changed:
            self._save_persisted_sessions()
        return changed

    # ----- Discord OAuth2 세션 -----
    def _prune_discord_sessions(self) -> None:
        self._prune_persisted_sessions()

    def create_discord_session(
        self, user: Dict[str, Any], guild_ids: Optional[List[str]] = None
    ) -> str:
        """서버 세션을 만들고 쿠키에 넣을 임의 토큰을 돌려준다 (access token 은 버린다)."""
        self._prune_persisted_sessions()
        token = secrets_module.token_urlsafe(32)
        now = time.time()
        self._discord_sessions[token] = {
            "user": dict(user),
            "guild_ids": None if guild_ids is None else [str(gid) for gid in guild_ids],
            "created_at": now,
            "expires_at": now + DISCORD_SESSION_TTL_SECONDS,
        }
        if len(self._discord_sessions) > MAX_PERSISTED_DISCORD_SESSIONS:
            oldest = sorted(
                self._discord_sessions.items(),
                key=lambda item: float(item[1].get("created_at") or 0),
            )
            for old_token, _session in oldest[
                : len(self._discord_sessions) - MAX_PERSISTED_DISCORD_SESSIONS
            ]:
                self._discord_sessions.pop(old_token, None)
        # Bot UI 12.5: 봇이 재시작돼도 로그인이 유지되도록 즉시 디스크에 남긴다
        self._save_persisted_sessions()
        return token

    def get_discord_session(self, request: web.Request) -> Optional[Dict[str, Any]]:
        token = request.cookies.get(DISCORD_SESSION_COOKIE_NAME)
        if not token:
            # Bot UI 14.0: 쿠키가 없는 조회는 디버그로만 남긴다 (토큰 값은 로그에 쓰지 않는다)
            logger.debug("Discord 세션 쿠키 없음 — 로그인 전 요청으로 처리")
            return None
        self._prune_persisted_sessions()
        session = self._discord_sessions.get(token)
        if session is None:
            logger.debug("Discord 세션 쿠키 조회 실패 — 만료되었거나 저장소에 없는 세션")
        return session

    def _discard_discord_session(self, request: web.Request) -> None:
        token = request.cookies.get(DISCORD_SESSION_COOKIE_NAME)
        if token and self._discord_sessions.pop(token, None) is not None:
            self._save_persisted_sessions()

    # ----- Bot UI 12.5: 관리자 세션 영속 저장 -----
    def register_admin_session(
        self, token: str, *, now: Optional[float] = None
    ) -> None:
        """로그인 때 발급한 관리자 세션 토큰을 해시로 저장소에 등록한다."""
        token_hash = hash_session_token(token)
        if not token_hash:
            return
        current = time.time() if now is None else float(now)
        expiry = session_token_expiry(token) or int(current + SESSION_TTL_SECONDS)
        self._revoked_admin_sessions.pop(token_hash, None)
        self._admin_sessions[token_hash] = {
            "created_at": int(current),
            "expires_at": int(expiry),
        }
        self._save_persisted_sessions()

    def is_admin_authenticated(self, request: web.Request) -> bool:
        """서명이 맞는 관리자 쿠키인지 확인하고 영속 저장소와 대조한다."""
        if not is_authenticated(request):
            return False
        token = request.cookies.get(SESSION_COOKIE_NAME) or ""
        token_hash = hash_session_token(token)
        if not token_hash:
            return False
        if token_hash in self._revoked_admin_sessions:
            return False
        if token_hash not in self._admin_sessions:
            # Bot UI 12.5 이전에 발급돼 아직 쿠키가 남아 있는 세션은 첫 사용 때 편입한다
            expiry = session_token_expiry(token)
            if expiry > time.time():
                self._admin_sessions[token_hash] = {
                    "created_at": int(time.time()),
                    "expires_at": expiry,
                }
                self._save_persisted_sessions()
        return True

    def discard_admin_session(self, request: web.Request) -> None:
        """로그아웃 — 관리자 세션을 저장소에서 지우고 재사용을 막는다."""
        token = request.cookies.get(SESSION_COOKIE_NAME) or ""
        token_hash = hash_session_token(token)
        if not token_hash:
            return
        removed = self._admin_sessions.pop(token_hash, None) is not None
        expiry = session_token_expiry(token)
        if expiry > time.time():
            self._revoked_admin_sessions[token_hash] = expiry
        if removed or token_hash in self._revoked_admin_sessions:
            self._save_persisted_sessions()

    def discord_user_payload(self, request: web.Request) -> Optional[Dict[str, str]]:
        """`GET /api/status.user` — 로그인한 Discord 사용자 최소 정보 (토큰 없음)."""
        session = self.get_discord_session(request)
        if not session:
            return None
        user = session.get("user") or {}
        return {
            "id": str(user.get("id") or ""),
            "username": str(user.get("username") or ""),
            "display_name": str(user.get("display_name") or ""),
            "avatar_url": _safe_http_url(user.get("avatar_url")) or "",
        }

    def visible_guild_ids_for(self, request: web.Request) -> Optional[Set[str]]:
        """Discord 로그인 사용자의 서버 ID 집합 (로그인 안 했으면 None = 필터 없음)."""
        session = self.get_discord_session(request)
        if not session:
            return None
        guild_ids = session.get("guild_ids")
        if guild_ids is None:
            return None
        return {str(gid) for gid in guild_ids}

    def _discord_oauth_info(self) -> Dict[str, Any]:
        return {
            "configured": discord_oauth_configured(self._environ),
            "login_url": "/api/auth/login",
        }

    async def handle_discord_login(self, request: web.Request) -> web.StreamResponse:
        """Discord OAuth2 동의 화면으로 보낸다 (CSRF state 는 HttpOnly 쿠키)."""
        if not discord_oauth_configured(self._environ):
            return json_response(
                {
                    "ok": False,
                    "error": "Discord 로그인이 아직 설정되지 않았어요. .env 에 DISCORD_CLIENT_ID 와 DISCORD_CLIENT_SECRET 을 넣어 주세요.",
                },
                status=503,
            )
        config = resolve_discord_oauth_config(self._environ)
        state = secrets_module.token_urlsafe(24)
        response = web.Response(
            status=302,
            headers={"Location": build_discord_authorize_url(config, state)},
        )
        response.set_cookie(
            DISCORD_STATE_COOKIE_NAME,
            state,
            **session_cookie_kwargs(request, DISCORD_STATE_TTL_SECONDS),
        )
        return response

    async def handle_discord_callback(self, request: web.Request) -> web.StreamResponse:
        """인증 코드 → 토큰 교환 → 프로필·서버 조회 → 서버 세션 쿠키 발급 → `/` 로 이동."""
        if not discord_oauth_configured(self._environ):
            return json_response(
                {
                    "ok": False,
                    "error": "Discord 로그인이 아직 설정되지 않았어요. .env 에 DISCORD_CLIENT_ID 와 DISCORD_CLIENT_SECRET 을 넣어 주세요.",
                },
                status=503,
            )
        if request.query.get("error"):
            return json_response(
                {"ok": False, "error": "Discord 로그인이 취소됐어요."}, status=400
            )
        code = (request.query.get("code") or "").strip()
        state = (request.query.get("state") or "").strip()
        cookie_state = request.cookies.get(DISCORD_STATE_COOKIE_NAME) or ""
        if (
            not code
            or not state
            or not cookie_state
            or not hmac.compare_digest(state, cookie_state)
        ):
            return json_response(
                {
                    "ok": False,
                    "error": "로그인 요청이 만료됐거나 올바르지 않아요. 다시 시도해 주세요.",
                },
                status=400,
            )
        config = resolve_discord_oauth_config(self._environ)
        try:
            token_body = await exchange_discord_oauth_code(config, code)
            access_token = str(token_body.get("access_token") or "")
            if not access_token:
                raise DiscordOAuthError(
                    "Discord 인증 코드를 확인하지 못했어요. 다시 로그인해 주세요."
                )
            raw_user = await fetch_discord_oauth_user(access_token)
            user = normalize_discord_user(raw_user)
            guild_ids: Optional[List[str]] = None
            try:
                guilds = await fetch_discord_oauth_guilds(access_token)
                guild_ids = [
                    str(guild.get("id"))
                    for guild in guilds
                    if guild.get("id") is not None
                ]
            except Exception:
                # 서버 목록 조회가 실패해도 로그인 자체는 유지한다 (이때는 서버 필터 없음)
                logger.debug(
                    "Discord 서버 목록 조회 실패 — 서버 필터 없이 로그인 유지",
                    exc_info=True,
                )
                guild_ids = None
        except DiscordOAuthError as exc:
            logger.warning("Discord OAuth2 로그인 실패: %s", exc)
            return json_response({"ok": False, "error": exc.message}, status=exc.status)
        except Exception:
            logger.exception("Discord OAuth2 콜백 처리 중 오류")
            return json_response(
                {"ok": False, "error": "Discord 로그인을 마무리하지 못했어요."},
                status=502,
            )
        session_token = self.create_discord_session(user, guild_ids)
        response = web.Response(status=302, headers={"Location": "/"})
        response.set_cookie(
            DISCORD_SESSION_COOKIE_NAME,
            session_token,
            **session_cookie_kwargs(request, DISCORD_SESSION_TTL_SECONDS),
        )
        response.del_cookie(DISCORD_STATE_COOKIE_NAME, path="/")
        return response

    async def handle_api_logout(self, request: web.Request) -> web.Response:
        """관리자 세션 + Discord 세션을 모두 지운다 (설정 모달의 로그아웃 버튼)."""
        self._discard_discord_session(request)
        self.discard_admin_session(request)
        response = json_response({"ok": True, "message": "로그아웃했어요."})
        response.del_cookie(SESSION_COOKIE_NAME, path="/")
        response.del_cookie(DISCORD_SESSION_COOKIE_NAME, path="/")
        response.del_cookie(DISCORD_STATE_COOKIE_NAME, path="/")
        return response

    # ----- 대시보드 페이지 -----
    async def handle_dashboard_page(self, request: web.Request) -> web.StreamResponse:
        # Bot UI 12.1: Discord OAuth2 가 켜져 있으면 Discord 로그인 전에는 전체 화면
        # 로그인 게이트(#login-gate)를 먼저 보여 주고, 로그인 후에만 대시보드를 연다.
        # OAuth2 키가 없으면 예전처럼 공개 + 관리자 비밀번호 대시보드를 바로 연다.
        bot_mod = _bot_module()
        version_text = html.escape(bot_mod.format_bot_ui_version())
        profile = collect_bot_profile(self.bot)
        bot_name = profile["name"]
        if (
            discord_oauth_configured(self._environ)
            and self.get_discord_session(request) is None
        ):
            page = render_login_gate_html(
                version_text,
                bot_name=bot_name,
                avatar_url=profile.get("avatar_url"),
            )
            return web.Response(text=page, content_type="text/html", charset="utf-8")
        page = render_dashboard_html(
            version_text, authenticated=self.is_admin_authenticated(request), bot_name=bot_name
        )
        return web.Response(text=page, content_type="text/html", charset="utf-8")

    # ----- API -----
    def _schedule_lyrics_prefetch(self, status_payload: Any) -> None:
        """Bot UI 17.0: 지금 재생 중인 곡과 대기열 #1 의 가사를 미리 받아 캐시를 데워 둔다.

        가사 패널을 열 때 서버 `_LYRICS_CACHE` 에 바로 맞아 즉시 뜨게 하는 작은 비차단 태스크다.
        상태·액션 응답을 절대 막지 않으며 예외는 조용히 삼킨다.
        """
        if not isinstance(status_payload, dict):
            return
        player = status_payload.get("player")
        if not isinstance(player, dict):
            return
        tracks: List[Any] = []
        if isinstance(player.get("current"), dict):
            tracks.append(player["current"])
        queue = player.get("queue")
        if isinstance(queue, list) and queue and isinstance(queue[0], dict):
            tracks.append(queue[0])
        for track in tracks:
            title = str(track.get("title") or "").strip()
            if not title:
                continue
            artist = str(track.get("uploader") or "").strip()
            dur = track.get("duration_seconds")
            vid = str(track.get("video_id") or "").strip()
            key = "|".join((title, artist, str(dur or ""), vid))
            if key in self._lyrics_prefetch_keys:
                continue
            self._lyrics_prefetch_keys.add(key)
            if len(self._lyrics_prefetch_keys) > 32:
                self._lyrics_prefetch_keys = {key}
            try:
                coro = fetch_lyrics(
                    title[:LYRICS_MAX_QUERY_LENGTH],
                    artist[:LYRICS_MAX_QUERY_LENGTH],
                    dur,
                    video_id=vid or None,
                )
                task = asyncio.get_running_loop().create_task(coro)
            except RuntimeError:
                return
            except Exception:
                logger.debug("가사 프리페치 예약 실패(무시)", exc_info=True)
                continue

            def _consume_prefetch(done_task: asyncio.Task) -> None:
                self._tasks.discard(done_task)
                if not done_task.cancelled():
                    try:
                        done_task.exception()
                    except Exception:
                        pass

            self._tasks.add(task)
            task.add_done_callback(_consume_prefetch)

    async def handle_status(self, request: web.Request) -> web.Response:
        authenticated = self.is_admin_authenticated(request)
        guild_id = coerce_guild_id(request.query.get("guild_id"))
        visible_guild_ids = self.visible_guild_ids_for(request)
        # Bot UI 12.1: Discord 로그인 사용자의 현재 음성 채널을 그 사람에게만 내려 준다
        user_payload = self.discord_user_payload(request)
        discord_user_id = (user_payload or {}).get("id") or None
        # Bot UI 14.1: 하드웨어는 캐시 스냅샷만 읽는다 — termux-battery-status 서브프로세스를 요청 경로에서 기다리지 않는다
        if authenticated:
            self._hardware_admin_seen = True
        hardware = get_cached_hardware_snapshot(
            _bot_module(),
            keys=_HARDWARE_KEYS if authenticated else _HARDWARE_PUBLIC_KEYS,
        )
        try:
            payload = await asyncio.to_thread(
                build_status_payload,
                self.bot,
                authenticated=authenticated,
                guild_id=guild_id,
                visible_guild_ids=visible_guild_ids,
                discord_user_id=discord_user_id,
                hardware=hardware,
            )
        except Exception:
            logger.exception("웹 대시보드 상태를 만들지 못했어요")
            return _error_response("상태를 읽지 못했어요.", 500)
        payload["ok"] = True
        # Bot UI 12.0: 로그인한 Discord 사용자 최소 정보(토큰 없음)와 로그인 설정 여부
        payload["user"] = user_payload
        payload["discord_oauth"] = self._discord_oauth_info()
        # 마지막 웹 업데이트 상태·결과는 관리자(/api/status 인증됨)에게만 내려준다
        if authenticated:
            payload["last_update"] = self.get_last_update()
            # Bot UI 13.4: 새 업데이트 여부는 관리자 인증 응답에만 (5분 캐시 · 백그라운드 확인 — 응답을 막지 않는다)
            self._attach_admin_update_info(payload)
            # Bot UI 14.5: 이름이 ID 로만 내려온 허용 사용자는 백그라운드로 fetch_user 조회 (응답은 기다리지 않는다)
            schedule_allowed_user_name_refresh(self.bot, payload.get("allowed_users"))
        # Bot UI 17.0: 재생 중인 곡·대기열 #1 가사를 백그라운드로 미리 받아 둔다 (응답은 기다리지 않는다)
        self._schedule_lyrics_prefetch(payload)
        return json_response(payload)

    # ----- Bot UI 14.0: 관리자 전용 업데이트 허용 사용자 추가·해제 -----
    def _allowed_users_path(self) -> str:
        """`.update_allowed_users.json` 경로 — 봇 인스턴스가 가진 경로를 우선한다."""
        bot_mod = _bot_module()
        getter = getattr(self.bot, "update_allowed_path", None)
        if callable(getter):
            try:
                path = getter()
                if isinstance(path, str) and path.strip():
                    return path
            except Exception:
                pass
        instance_path = getattr(self.bot, "update_allowed_users_path", None)
        if isinstance(instance_path, str) and instance_path.strip():
            return instance_path
        return bot_mod.UPDATE_ALLOWED_USERS_FILE_PATH

    def _allowed_owner_ids(self) -> Set[int]:
        """허용 목록에서 해제할 수 없는 봇 주인 ID 집합."""
        bot_mod = _bot_module()
        owners: Set[int] = set()
        resolver = getattr(self.bot, "resolve_owner_id_for_update_list", None)
        if callable(resolver):
            try:
                owner_id = resolver()
                if isinstance(owner_id, int) and owner_id > 0:
                    owners.add(owner_id)
            except Exception:
                pass
        env_owner = getattr(bot_mod, "BOT_OWNER_ID", 0)
        if isinstance(env_owner, int) and env_owner > 0:
            owners.add(env_owner)
        return owners

    async def _build_admin_status_payload(
        self, request: web.Request, *, guild_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """허용 사용자 변경 뒤 화면에 돌려 줄 관리자 인증 상태 스냅샷."""
        authenticated = self.is_admin_authenticated(request)
        visible_guild_ids = self.visible_guild_ids_for(request)
        user_payload = self.discord_user_payload(request)
        # Bot UI 14.1: 하드웨어는 캐시 스냅샷만 (요청 경로에서 서브프로세스 금지)
        hardware = get_cached_hardware_snapshot(
            _bot_module(),
            keys=_HARDWARE_KEYS if authenticated else _HARDWARE_PUBLIC_KEYS,
        )
        payload = await asyncio.to_thread(
            build_status_payload,
            self.bot,
            authenticated=authenticated,
            guild_id=guild_id,
            visible_guild_ids=visible_guild_ids,
            discord_user_id=(user_payload or {}).get("id") or None,
            hardware=hardware,
        )
        payload["ok"] = True
        payload["user"] = user_payload
        payload["discord_oauth"] = self._discord_oauth_info()
        if authenticated:
            payload["last_update"] = self.get_last_update()
            self._attach_admin_update_info(payload)
            schedule_allowed_user_name_refresh(self.bot, payload.get("allowed_users"))
        self._schedule_lyrics_prefetch(payload)
        return payload

    async def handle_allowed_user_add(self, request: web.Request) -> web.Response:
        """관리자 전용 — `POST /api/allowed-users` `{user_id}` → `.update_allowed_users.json` 에 추가."""
        if not self.is_admin_authenticated(request):
            return _error_response("관리자 로그인이 필요해요.", 401)
        data, error = await self._read_json_object(request)
        if error is not None:
            return error
        user_id = normalize_allowed_user_id(data.get("user_id", data.get("id")))
        if not user_id:
            return _error_response("숫자로 된 Discord 사용자 ID를 입력해 주세요.", 400)
        bot_mod = _bot_module()
        path = self._allowed_users_path()
        try:
            ids = set(bot_mod.load_update_allowed_ids(path))
            ids.add(int(user_id))
            if not bot_mod.save_update_allowed_ids(ids, path):
                return _error_response("허용 목록을 저장하지 못했어요.", 500)
        except OSError:
            logger.exception("업데이트 허용 사용자를 저장하지 못했어요")
            return _error_response("허용 목록을 저장하지 못했어요.", 500)
        guild_id = coerce_guild_id(data.get("guild_id"))
        status_payload = await self._build_admin_status_payload(
            request, guild_id=guild_id
        )
        name = resolve_allowed_user_name(self.bot, user_id)
        label = name if name != user_id else user_id
        return json_response(
            {
                "ok": True,
                "added": user_id,
                "message": f"✅ {label} 님을 업데이트 허용 사용자에 추가했어요.",
                "allowed_users": status_payload.get("allowed_users") or [],
                "status": status_payload,
            }
        )

    async def handle_allowed_user_delete(self, request: web.Request) -> web.Response:
        """관리자 전용 — `DELETE /api/allowed-users/{user_id}`. 봇 주인은 해제할 수 없다(400)."""
        if not self.is_admin_authenticated(request):
            return _error_response("관리자 로그인이 필요해요.", 401)
        user_id = normalize_allowed_user_id(request.match_info.get("user_id"))
        if not user_id:
            return _error_response("숫자로 된 Discord 사용자 ID가 필요해요.", 400)
        if int(user_id) in self._allowed_owner_ids():
            return _error_response("봇 주인은 허용 목록에서 해제할 수 없어요.", 400)
        bot_mod = _bot_module()
        path = self._allowed_users_path()
        try:
            ids = set(bot_mod.load_update_allowed_ids(path))
            was_present = int(user_id) in ids
            ids.discard(int(user_id))
            if not bot_mod.save_update_allowed_ids(ids, path):
                return _error_response("허용 목록을 저장하지 못했어요.", 500)
        except OSError:
            logger.exception("업데이트 허용 사용자를 해제하지 못했어요")
            return _error_response("허용 목록을 저장하지 못했어요.", 500)
        guild_id = coerce_guild_id(request.query.get("guild_id"))
        status_payload = await self._build_admin_status_payload(
            request, guild_id=guild_id
        )
        name = resolve_allowed_user_name(self.bot, user_id)
        label = name if name != user_id else user_id
        if was_present:
            message = f"✅ {label} 님을 업데이트 허용 사용자에서 해제했어요."
        else:
            try:
                env_locked = int(user_id) in bot_mod.parse_update_allowed_ids_env()
            except Exception:
                env_locked = False
            message = (
                f"ℹ️ {label} 님은 .env 의 UPDATE_ALLOWED_IDS 에 있어 계속 허용돼요."
                if env_locked
                else f"ℹ️ {label} 님은 허용 목록에 없어요."
            )
        return json_response(
            {
                "ok": True,
                "removed": user_id,
                "was_present": was_present,
                "message": message,
                "allowed_users": status_payload.get("allowed_users") or [],
                "status": status_payload,
            }
        )

    async def _serve_search(self, query: Any, *, live: bool = False) -> web.Response:
        try:
            results = await perform_search(self.bot, query, live=live)
        except ActionError as exc:
            return _error_response(exc.message, exc.status)
        text = query.strip() if isinstance(query, str) else ""
        return json_response(
            {
                "ok": True,
                "query": text,
                "results": results,
                "limit": SEARCH_RESULT_LIMIT,
                "live": bool(live),
            }
        )

    async def _lyrics_response(self, request: web.Request, *, force_translate: bool = False) -> web.Response:
        """Bot UI 14.5/16.0/16.2: `GET /api/lyrics?title=...&artist=...&duration=...(&translate=1)(&alt=N)` — 가사 + 선택 번역 + 다른 후보."""
        title = (
            request.query.get("title")
            or request.query.get("track_name")
            or request.query.get("q")
            or ""
        ).strip()
        artist = (
            request.query.get("artist")
            or request.query.get("artist_name")
            or request.query.get("uploader")
            or ""
        ).strip()
        duration = (
            request.query.get("duration")
            or request.query.get("duration_seconds")
            or ""
        )
        if not title:
            return _error_response("곡 제목(title)이 필요해요.", 400)
        # Bot UI 16.6: YouTube 수동 자막(CC) 가사 소스 — 영상 ID(또는 유튜브 주소)를 넘기면 먼저 확인한다
        video_id = (
            request.query.get("video_id")
            or request.query.get("videoId")
            or request.query.get("url")
            or request.query.get("webpage_url")
            or ""
        ).strip()
        alt = _parse_lyrics_alt(request.query.get("alt"))
        payload = await fetch_lyrics(
            title[:LYRICS_MAX_QUERY_LENGTH],
            artist[:LYRICS_MAX_QUERY_LENGTH],
            duration,
            alt=alt,
            video_id=video_id or None,
        )
        wants_translate = force_translate or str(
            request.query.get("translate") or ""
        ).strip().lower() in ("1", "true", "yes", "on")
        if wants_translate:
            try:
                payload = await attach_lyrics_translation(payload)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("가사 번역을 붙이지 못했어요(무시)", exc_info=True)
                payload["translated"] = False
        return json_response(payload)

    async def handle_lyrics(self, request: web.Request) -> web.Response:
        """Bot UI 14.5: `GET /api/lyrics?title=...&artist=...&duration=...` — 싱크 가사 (공개 · 캐시 · `translate=1` 이면 한국어 뜻)."""
        return await self._lyrics_response(request)

    async def handle_lyrics_translate(self, request: web.Request) -> web.Response:
        """Bot UI 16.0: `GET /api/lyrics/translate?title=...` — 가사를 찾고 항상 한국어 번역을 붙인다."""
        return await self._lyrics_response(request, force_translate=True)

    async def handle_search_get(self, request: web.Request) -> web.Response:
        query = request.query.get("q") or request.query.get("query") or ""
        # Bot UI 12.5: 타이핑 중 디바운스 실시간 검색은 live=1 — prefetch_track_stream 을 띄우지 않는다
        live = str(request.query.get("live") or "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        return await self._serve_search(query, live=live)

    async def handle_search_post(self, request: web.Request) -> web.Response:
        if (request.content_type or "").lower() != "application/json":
            return _error_response("Content-Type 은 application/json 이어야 해요.", 415)
        try:
            data = json.loads(await request.text())
        except (ValueError, UnicodeDecodeError):
            return _error_response("JSON 본문을 읽지 못했어요.", 400)
        except Exception:
            return _error_response("요청을 읽지 못했어요.", 400)
        if not isinstance(data, dict):
            return _error_response("JSON 객체가 필요해요.", 400)
        live = bool(data.get("live"))
        return await self._serve_search(
            data.get("query") or data.get("q") or "", live=live
        )

    async def _attach_action_status(
        self,
        request: web.Request,
        result: Dict[str, Any],
        guild_id: Optional[int],
        *,
        skip_snapshot: bool = False,
    ) -> web.Response:
        """액션 응답에 최신 상태 스냅샷을 붙이고 WebSocket 클라이언트에 즉시 푸시한다."""
        if not skip_snapshot:
            try:
                status_authenticated = self.is_admin_authenticated(request)
                status_user = self.discord_user_payload(request)
                # Bot UI 14.1: 하드웨어는 캐시 스냅샷만 (요청 경로에서 서브프로세스 금지)
                action_hardware = get_cached_hardware_snapshot(
                    _bot_module(),
                    keys=_HARDWARE_KEYS if status_authenticated else _HARDWARE_PUBLIC_KEYS,
                )
                status_payload = await asyncio.to_thread(
                    build_status_payload,
                    self.bot,
                    authenticated=status_authenticated,
                    guild_id=guild_id,
                    visible_guild_ids=self.visible_guild_ids_for(request),
                    discord_user_id=(status_user or {}).get("id") or None,
                    hardware=action_hardware,
                )
                status_payload["ok"] = True
                status_payload["user"] = status_user
                status_payload["discord_oauth"] = self._discord_oauth_info()
                if status_authenticated:
                    status_payload["last_update"] = self.get_last_update()
                    self._attach_admin_update_info(status_payload)
                    schedule_allowed_user_name_refresh(self.bot, status_payload.get("allowed_users"))
                result["status"] = status_payload
                # Bot UI 17.0: 곡이 바뀐 직후(스킵·재생 등) 새 곡 가사를 백그라운드로 미리 받아 둔다
                self._schedule_lyrics_prefetch(status_payload)
            except Exception:
                logger.exception("웹 대시보드 액션 후 상태를 만들지 못했어요")
        # Bot UI 12.4: 연결된 WebSocket 클라이언트(폰·폴더블·PC)에 새 상태를 즉시 푸시한다
        if self._ws_clients:
            try:
                await self.broadcast_status(guild_id)
            except Exception:
                logger.debug("WebSocket 상태 푸시 실패(무시)", exc_info=True)
        return json_response(result)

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

        # 스킵·일시정지/재개·나가기·입장·담기·반복·볼륨·대기열은 공개, 재시작·업데이트는 관리자 로그인 전용
        if action in EVENT_LOOP_ACTIONS and not self.is_admin_authenticated(request):
            return _error_response("관리자 로그인이 필요해요.", 401)

        try:
            # Bot UI 14.4: 크로스페이드 설정은 서버(길드)와 무관한 전역 설정 — guild_id 없이도 허용
            if action == "crossfade":
                guild_id = coerce_guild_id(data.get("guild_id"))
                result = await perform_crossfade(
                    self.bot,
                    data.get("seconds", data.get("crossfade_seconds", data.get("value"))),
                )
                return await self._attach_action_status(request, result, guild_id)
            if action in GUILD_ACTIONS:
                guild_id = coerce_guild_id(data.get("guild_id"))
                if guild_id is None:
                    return _error_response("guild_id 가 필요해요.", 400)
                if action == "skip":
                    result = await perform_skip(self.bot, guild_id)
                elif action == "toggle_pause":
                    result = await perform_toggle_pause(self.bot, guild_id)
                elif action == "leave":
                    result = await perform_leave(self.bot, guild_id)
                elif action == "join":
                    channel_id = coerce_channel_id(
                        data.get("channel_id", data.get("voice_channel_id"))
                    )
                    result = await perform_join(self.bot, guild_id, channel_id)
                elif action in ("add", "enqueue"):
                    channel_id = coerce_channel_id(
                        data.get("channel_id", data.get("voice_channel_id"))
                    )
                    discord_user = self.discord_user_payload(request) or {}
                    result = await perform_add(
                        self.bot,
                        guild_id,
                        url=data.get("url"),
                        query=data.get("query"),
                        channel_id=channel_id,
                        requester_name=discord_user.get("display_name"),
                        # Bot UI 12.3: Discord 로그인 사용자는 음성 채널에 있을 때만 담을 수 있다
                        discord_user_id=discord_user.get("id") or None,
                        # Bot UI 12.4: 검색 결과 메타데이터 — 이미 재생 중이면 지연 대기열 추가
                        title=data.get("title"),
                        uploader=data.get("uploader"),
                        duration=data.get("duration", data.get("duration_seconds")),
                        thumbnail=data.get("thumbnail"),
                    )
                elif action in ("loop", "repeat"):
                    result = await perform_loop(self.bot, guild_id, data.get("mode"))
                elif action == "volume":
                    level = data.get("level", data.get("volume"))
                    result = await perform_volume(
                        self.bot, guild_id, level, quiet=bool(data.get("quiet"))
                    )
                elif action == "queue_remove":
                    index = coerce_index(data.get("index"))
                    result = await perform_queue_remove(self.bot, guild_id, index)
                elif action == "shuffle":
                    result = await perform_shuffle(self.bot, guild_id)
                elif action == "stop":
                    result = await perform_stop(self.bot, guild_id)
                elif action == "replay":
                    result = await perform_replay(self.bot, guild_id)
                elif action == "seek":
                    result = await perform_seek(
                        self.bot,
                        guild_id,
                        data.get("position_seconds", data.get("position")),
                    )
                else:
                    result = await perform_queue_clear(self.bot, guild_id)
                # 응답에 최신 상태 스냅샷을 같이 돌려줘 화면이 폴링을 기다리지 않고 즉시 갱신된다
                # (볼륨 드래그 중간 틱 quiet 는 가벼운 응답만 돌려준다)
                skip_snapshot = action == "volume" and bool(data.get("quiet"))
                return await self._attach_action_status(
                    request, result, guild_id, skip_snapshot=skip_snapshot
                )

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
            self._set_last_update("fetching")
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

    # ----- Bot UI 12.4: 실시간 WebSocket (/ws/control) -----
    WS_MAX_MESSAGE_BYTES = 16 * 1024
    # Bot UI 17.4: 재생 중 프레임 기준 위치 푸시 주기 (초) — 가사·진행률이 벽시계로 앞서가지 않게 자주 다시 맞춘다
    WS_POSITION_TICK_SECONDS = 0.5

    def _ws_require_auth(self, request: web.Request) -> bool:
        """Discord OAuth2 가 켜져 있으면 로그인 세션 쿠키가 있어야 한다."""
        if not discord_oauth_configured(self._environ):
            return True
        return self.get_discord_session(request) is not None

    def _ws_client_context(self, request: web.Request) -> Dict[str, Any]:
        discord_user = self.discord_user_payload(request)
        user = discord_user or {}
        return {
            "authenticated": self.is_admin_authenticated(request),
            "visible_guild_ids": self.visible_guild_ids_for(request),
            "discord_user_id": user.get("id") or None,
            # Bot UI 14.0: WS 상태 푸시마다 실어 보낼 로그인한 Discord 사용자 정보 (토큰 없음)
            "discord_user": dict(discord_user) if discord_user else None,
            # 이 클라이언트가 실시간으로 보고 있는 서버 (None = 아직 구독 전)
            "guild_id": None,
        }

    def _ws_guild_allowed(self, meta: Dict[str, Any], guild_id: int) -> bool:
        visible = meta.get("visible_guild_ids")
        if visible is None:
            return True
        return str(guild_id) in visible

    async def _ws_send(self, ws: Any, payload: Dict[str, Any]) -> bool:
        try:
            if ws.closed:
                return False
            await ws.send_json(payload)
            return True
        except Exception:
            return False

    async def handle_ws_control(self, request: web.Request) -> web.StreamResponse:
        """`GET /ws/control` — 볼륨 실시간 제어·상태 즉시 푸시용 WebSocket."""
        if not self._ws_require_auth(request):
            return _error_response("Discord 로그인이 필요해요.", 401)
        ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=self.WS_MAX_MESSAGE_BYTES)
        await ws.prepare(request)
        meta = self._ws_client_context(request)
        self._ws_clients[ws] = meta
        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.TEXT:
                    await self._handle_ws_text(ws, meta, msg.data)
                elif msg.type == web.WSMsgType.ERROR:
                    break
                elif msg.type in (
                    web.WSMsgType.CLOSE,
                    web.WSMsgType.CLOSING,
                    web.WSMsgType.CLOSED,
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("WebSocket 처리 중 오류(무시)", exc_info=True)
        finally:
            position_task = meta.get("position_task")
            if position_task is not None and not position_task.done():
                position_task.cancel()
            self._ws_clients.pop(ws, None)
            if not ws.closed:
                try:
                    await ws.close()
                except Exception:
                    pass
        return ws

    async def _handle_ws_text(self, ws: Any, meta: Dict[str, Any], raw: str) -> None:
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            await self._ws_send(
                ws, {"type": "error", "ok": False, "error": "JSON 메시지를 읽지 못했어요."}
            )
            return
        if not isinstance(data, dict):
            await self._ws_send(
                ws, {"type": "error", "ok": False, "error": "JSON 객체가 필요해요."}
            )
            return
        msg_type = data.get("type")
        if msg_type == "subscribe":
            raw_gid = data.get("guild_id")
            if raw_gid in (None, "", 0):
                meta["guild_id"] = None
                await self._ws_send(ws, {"type": "subscribed", "guild_id": None, "ok": True})
                return
            guild_id = coerce_guild_id(raw_gid)
            if guild_id is None:
                await self._ws_send(
                    ws, {"type": "error", "ok": False, "error": "guild_id 가 필요해요."}
                )
                return
            if not self._ws_guild_allowed(meta, guild_id):
                await self._ws_send(
                    ws,
                    {
                        "type": "error",
                        "ok": False,
                        "guild_id": str(guild_id),
                        "error": "이 서버를 볼 권한이 없어요.",
                    },
                )
                return
            meta["guild_id"] = str(guild_id)
            await self._ws_send(
                ws, {"type": "subscribed", "guild_id": str(guild_id), "ok": True}
            )
            # Bot UI 17.4: 구독한 서버가 재생 중이면 0.5초마다 프레임 기준 위치를 밀어 준다
            self._ensure_ws_position_loop(ws, meta)
            return
        if msg_type == "volume":
            await self._handle_ws_volume(ws, meta, data)
            return
        if msg_type == "ping":
            await self._ws_send(ws, {"type": "pong"})
            return
        await self._ws_send(
            ws, {"type": "error", "ok": False, "error": "알 수 없는 메시지 종류예요."}
        )

    # ----- Bot UI 17.4: 실시간 프레임 기준 재생 위치 푸시 (가사·진행률 드리프트 0) -----
    def _ensure_ws_position_loop(
        self, ws: Any, meta: Dict[str, Any]
    ) -> Optional[asyncio.Task]:
        """WS 연결당 하나의 위치 틱 루프를 띄운다 (이미 있으면 그대로 돌려준다)."""
        existing = meta.get("position_task")
        if existing is not None and not existing.done():
            return existing
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(self._ws_position_loop(ws, meta))
        meta["position_task"] = task
        return task

    def _build_ws_position_payload(self, raw_gid: Any) -> Optional[Dict[str, Any]]:
        """지금 재생 중인 곡의 프레임 기준 위치(초) — 메모리만 읽고 절대 기다리지 않는다."""
        guild_id = coerce_guild_id(raw_gid)
        if guild_id is None:
            return None
        guild = _find_guild_object(self.bot, guild_id)
        if guild is None:
            return None
        vc = getattr(guild, "voice_client", None)
        if vc is None or not _call_bool(vc, "is_connected"):
            return None
        if not (_call_bool(vc, "is_playing") and not _call_bool(vc, "is_paused")):
            return None
        states = getattr(self.bot, "states", None) or {}
        try:
            state = states.get(guild_id)
        except Exception:
            state = None
        if state is None:
            return None
        current = getattr(state, "current", None)
        clock = getattr(state, "playback_clock", None)
        elapsed_fn = getattr(clock, "elapsed", None)
        if current is None or not callable(elapsed_fn):
            return None
        try:
            elapsed = max(0.0, float(elapsed_fn()))
        except (TypeError, ValueError):
            return None
        duration = getattr(current, "duration", None)
        if duration is not None and not isinstance(duration, bool):
            try:
                duration_value = float(duration)
            except (TypeError, ValueError):
                duration_value = None
            if duration_value is not None and duration_value > 0:
                elapsed = min(elapsed, duration_value)
        return {
            "type": "position",
            "guild_id": str(guild_id),
            "position_seconds": round(elapsed, 2),
            "is_playing": True,
            "is_paused": False,
        }

    async def _ws_position_loop(self, ws: Any, meta: Dict[str, Any]) -> None:
        """구독한 서버가 재생 중일 때만 0.5초마다 `type: "position"` 을 보낸다."""
        try:
            while not getattr(ws, "closed", False):
                await asyncio.sleep(self.WS_POSITION_TICK_SECONDS)
                raw_gid = meta.get("guild_id")
                if not raw_gid:
                    continue
                payload = self._build_ws_position_payload(raw_gid)
                if payload is None:
                    continue
                if not await self._ws_send(ws, payload):
                    return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("WebSocket 위치 틱 루프 종료", exc_info=True)

    async def _handle_ws_volume(
        self, ws: Any, meta: Dict[str, Any], data: Dict[str, Any]
    ) -> None:
        guild_id = coerce_guild_id(data.get("guild_id"))
        gid_text = str(guild_id) if guild_id is not None else None
        if guild_id is None:
            await self._ws_send(
                ws,
                {
                    "type": "volume_ack",
                    "ok": False,
                    "guild_id": None,
                    "error": "guild_id 가 필요해요.",
                },
            )
            return
        if not self._ws_guild_allowed(meta, guild_id):
            await self._ws_send(
                ws,
                {
                    "type": "volume_ack",
                    "ok": False,
                    "guild_id": gid_text,
                    "error": "이 서버를 볼 권한이 없어요.",
                },
            )
            return
        clamped = clamp_volume(data.get("volume", data.get("level")))
        if clamped is None:
            await self._ws_send(
                ws,
                {
                    "type": "volume_ack",
                    "ok": False,
                    "guild_id": gid_text,
                    "error": "볼륨은 0~100 숫자로 보내 주세요.",
                },
            )
            return
        try:
            # quiet=True: 무거운 상태 스냅샷·디스코드 메시지 수정을 기다리지 않고
            # state.volume·source.volume 만 즉시 메모리에서 바꾼다 (디스크 쓰기 없음)
            result = await perform_volume(self.bot, guild_id, clamped, quiet=True)
        except ActionError as exc:
            await self._ws_send(
                ws,
                {
                    "type": "volume_ack",
                    "ok": False,
                    "guild_id": gid_text,
                    "error": exc.message,
                },
            )
            return
        except Exception:
            logger.exception("WebSocket 볼륨 처리 중 오류")
            await self._ws_send(
                ws,
                {
                    "type": "volume_ack",
                    "ok": False,
                    "guild_id": gid_text,
                    "error": "볼륨을 바꾸지 못했어요.",
                },
            )
            return
        applied = int(result.get("volume", clamped))
        # 볼륨을 보낸 클라이언트는 이 서버의 실시간 상태 푸시를 자동으로 받는다
        if meta.get("guild_id") is None:
            meta["guild_id"] = gid_text
        is_final = bool(data.get("final"))
        await self._ws_send(
            ws,
            {
                "type": "volume_ack",
                "guild_id": gid_text,
                "volume": applied,
                "ok": True,
                "final": is_final,
                "message": f"🔊 볼륨을 {applied}%로 설정했어요." if is_final else "",
            },
        )
        # 같은 서버를 보고 있는 다른 기기(PC·폰)에도 새 볼륨을 즉시 전파한다
        await self.broadcast_volume(guild_id, applied, exclude=ws)
        if is_final:
            await self.broadcast_status(guild_id)

    def schedule_status_broadcast(
        self, guild_id: Any = None
    ) -> Optional[asyncio.Task]:
        """현재 이벤트 루프에 상태 푸시 태스크를 예약한다 (강한 참조 유지)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(self.broadcast_status(guild_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def broadcast_volume(self, guild_id: Any, volume: int, *, exclude: Any = None) -> int:
        """같은 길드를 보는 다른 WebSocket 클라이언트에게 볼륨 변경을 전파한다."""
        gid = coerce_guild_id(guild_id)
        gid_text = str(gid) if gid is not None else None
        payload = {"type": "volume", "guild_id": gid_text, "volume": int(volume)}
        sent = 0
        for client_ws, meta in list(self._ws_clients.items()):
            if client_ws is exclude:
                continue
            watched = meta.get("guild_id")
            if gid_text is not None and watched not in (None, gid_text):
                continue
            if await self._ws_send(client_ws, payload):
                sent += 1
        return sent

    async def broadcast_status(
        self,
        guild_id: Any = None,
        *,
        status_payload: Optional[Dict[str, Any]] = None,
    ) -> int:
        """연결된 WebSocket 클라이언트에게 최신 상태 스냅샷을 즉시 푸시한다.

        클라이언트마다 로그인·Discord 세션·볼 수 있는 서버가 다르므로 각자 권한에 맞는
        스냅샷을 만들어 보낸다. `guild_id` 가 없으면 각 클라이언트가 구독한 서버 기준.
        """
        clients = [
            (ws, meta) for ws, meta in list(self._ws_clients.items()) if not ws.closed
        ]
        if not clients:
            return 0
        target_gid = coerce_guild_id(guild_id) if guild_id is not None else None
        cache: Dict[Any, Dict[str, Any]] = {}
        sent = 0
        for ws, meta in clients:
            watched = meta.get("guild_id")
            if target_gid is not None:
                if watched is not None and watched != str(target_gid):
                    continue
                gid = target_gid
            else:
                gid = coerce_guild_id(watched) if watched else None
            visible = meta.get("visible_guild_ids")
            if gid is not None and not self._ws_guild_allowed(meta, gid):
                continue
            authenticated = bool(meta.get("authenticated"))
            key = (
                authenticated,
                meta.get("discord_user_id"),
                tuple(sorted(visible)) if visible is not None else None,
                str(gid) if gid is not None else None,
            )
            payload = cache.get(key)
            if payload is None:
                if status_payload is not None and len(clients) == 1:
                    # 다른 클라이언트와 공유하지 않도록 얕은 사본을 만들어 사용자 정보를 맞춘다
                    payload = dict(status_payload)
                else:
                    try:
                        # Bot UI 14.1: WS 푸시 스냅샷도 캐시된 하드웨어만 쓴다
                        ws_hardware = get_cached_hardware_snapshot(
                            _bot_module(),
                            keys=_HARDWARE_KEYS if authenticated else _HARDWARE_PUBLIC_KEYS,
                        )
                        payload = await asyncio.to_thread(
                            build_status_payload,
                            self.bot,
                            authenticated=authenticated,
                            guild_id=gid,
                            visible_guild_ids=visible,
                            discord_user_id=meta.get("discord_user_id"),
                            hardware=ws_hardware,
                        )
                    except Exception:
                        logger.exception("WebSocket 상태 스냅샷을 만들지 못했어요")
                        continue
                    payload["ok"] = True
                    payload["discord_oauth"] = self._discord_oauth_info()
                    if authenticated:
                        payload["last_update"] = self.get_last_update()
                        self._attach_admin_update_info(payload)
                        schedule_allowed_user_name_refresh(self.bot, payload.get("allowed_users"))
                # Bot UI 14.0: WS 상태 푸시에도 로그인한 Discord 사용자 정보를 항상 싣는다
                # (이전에는 빠져 있어서 applyStatus → renderAccount 가 계정 카드를 "관리자 / 관리자"로 덮어썼다)
                client_user = meta.get("discord_user")
                payload["user"] = dict(client_user) if isinstance(client_user, dict) else None
                if "discord_oauth" not in payload:
                    payload["discord_oauth"] = self._discord_oauth_info()
                cache[key] = payload
            gid_text = str(gid) if gid is not None else None
            if await self._ws_send(
                ws, {"type": "status", "guild_id": gid_text, "status": payload}
            ):
                sent += 1
        return sent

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
            result = await run_bot_update(self.bot, on_state=self._on_update_state)
            if not result.get("ok"):
                logger.warning(
                    "웹 대시보드 업데이트 실패(%s): %s",
                    result.get("stage"),
                    result.get("detail", ""),
                )
                if self._last_update.get("status") != "error":
                    self._set_last_update(
                        "error",
                        detail=str(result.get("detail") or ""),
                        commits=list(result.get("commits") or []),
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("웹 대시보드 업데이트 처리 중 오류")
            self._set_last_update("error", detail=str(exc))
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
<meta name="color-scheme" content="dark">
<meta name="robots" content="noindex, nofollow">
<title>Bot UI 대시보드 · 관리자 로그인</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css">
<style>
:root {
  color-scheme: dark;
  --bg: #0b0b0c; --card: #141416; --card-2: #1a1a1e; --text: #f5f5f7; --muted: #9b9ba3;
  --border: rgba(255,255,255,0.09); --accent: #ffffff; --accent-ink: #09090b; --danger: #f87171;
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; display: flex; align-items: center; justify-content: center;
  padding: 20px; font-family: "Pretendard Variable", Pretendard, -apple-system, BlinkMacSystemFont, "Segoe UI", "Apple SD Gothic Neo", "Noto Sans KR", sans-serif;
  -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
  background: var(--bg); color: var(--text); line-height: 1.5;
}
.login-card {
  width: 100%; max-width: 400px; background: var(--card); border: 1px solid var(--border);
  border-radius: 18px; padding: 26px 24px; box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
}
.login-card h1 { margin: 0 0 6px; font-size: 1.35rem; font-weight: 800; }
.login-desc { margin: 0 0 16px; color: var(--muted); font-size: 0.95rem; }
.login-error {
  margin: 0 0 14px; padding: 10px 12px; border-radius: 10px; font-size: 0.92rem; font-weight: 700;
  background: rgba(248, 113, 113, 0.12); border: 1px solid var(--danger); color: var(--danger);
}
.login-form { display: flex; flex-direction: column; gap: 8px; }
.login-form label { font-size: 0.9rem; font-weight: 600; }
.login-form input {
  width: 100%; height: 46px; padding: 0 14px; font-size: 1rem; border-radius: 12px;
  border: 1px solid var(--border); background: var(--card-2); color: var(--text);
}
.login-form input:focus { outline: none; border-color: rgba(255,255,255,0.3); }
.login-form button {
  margin-top: 6px; height: 46px; padding: 0 14px; font-size: 1rem; font-weight: 800; cursor: pointer;
  border: 1px solid rgba(255,255,255,0.24); border-radius: 12px;
  background: linear-gradient(135deg, rgba(255,255,255,0.28) 0%, rgba(255,255,255,0.12) 48%, rgba(255,255,255,0.20) 100%), var(--accent); color: var(--accent-ink);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.4), inset 0 -1px 0 rgba(255,255,255,0.08), 0 6px 16px rgba(0,0,0,0.24);
}
.login-hint { margin: 16px 0 0; font-size: 0.82rem; color: var(--muted); }
.login-hint code { font-size: 0.82rem; color: #d4d4d8; }
.login-hint a { color: #ffffff; font-weight: 700; }
</style>
</head>
<body>
<main class="login-card">
  <h1>🎵 Bot UI 대시보드</h1>
  <p class="login-desc">관리자 비밀번호를 입력하면 상태와 봇 제어를 볼 수 있어요.</p>
  __ERROR_BLOCK__
  <form method="post" action="/login" class="login-form">
    <label for="password">비밀번호</label>
    <input id="password" name="password" type="password" autocomplete="current-password" required autofocus>
    <button type="submit">로그인</button>
  </form>
  <p class="login-hint">비밀번호는 <code>.env</code> 의 <code>DASHBOARD_PASSWORD</code>(또는 <code>WEB_DASHBOARD_PASSWORD</code>)로 정하거나, 비워 두면 봇 폴더의 <code>.dashboard_secret</code> 파일에 자동 생성·저장돼요. 봇을 켤 때 Termux 시작 로그에도 한 줄로 보여 줍니다.</p>
  <p class="login-hint"><a href="/">← 공개 대시보드로 돌아가기</a></p>
</main>
</body>
</html>
"""

DASHBOARD_PAGE_HTML = """<!DOCTYPE html>
<html lang="ko" data-tab="music">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<meta name="theme-color" content="#0b0b0c">
<meta name="robots" content="noindex, nofollow">
<title>__BOT_NAME__ 대시보드</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css">
<script>
(function () {
  "use strict";
  try {
    var saved = window.localStorage.getItem("botui_theme") || "dark";
    var pref = (saved === "light" || saved === "system") ? saved : "dark";
    var resolved = pref;
    if (pref === "system") {
      resolved = (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) ? "light" : "dark";
    }
    document.documentElement.setAttribute("data-theme", resolved);
    document.documentElement.setAttribute("data-theme-pref", pref);
    // Bot UI 12.5: 애니메이션 느낌(차분한 · 컴포트 · 활발한)을 첫 화면 전에 적용한다
    var motion = window.localStorage.getItem("botui_motion_preset") || "comfort";
    if (motion !== "calm" && motion !== "lively") { motion = "comfort"; }
    document.documentElement.setAttribute("data-motion", motion);
    // Bot UI 17.0: 리퀴드 글래스 켜기/끄기 (기본 켜짐 · localStorage botui_glass_enabled="0" 이면 끔) — 첫 화면 전에 적용
    var glassOff = window.localStorage.getItem("botui_glass_enabled") === "0";
    if (glassOff) { document.documentElement.setAttribute("data-glass", "off"); }
    else { document.documentElement.removeAttribute("data-glass"); }
    // Bot UI 17.0: 리퀴드 글래스가 꺼져 있으면 활발한(lively) → 컴포트(comfort) 로 보이는 속도만 낮춘다 (저장값은 그대로)
    if (glassOff && document.documentElement.getAttribute("data-motion") === "lively") {
      document.documentElement.setAttribute("data-motion", "comfort");
    }
  } catch (err) {
    document.documentElement.setAttribute("data-theme", "dark");
    document.documentElement.setAttribute("data-theme-pref", "dark");
    document.documentElement.setAttribute("data-motion", "comfort");
    document.documentElement.removeAttribute("data-glass");
  }
})();
</script>
<style>
:root {
  color-scheme: dark;
  --bg: #0b0b0c; --side: #0f0f10; --card: #141416; --card-2: #1a1a1e; --card-3: #202025;
  --text: #f5f5f7; --muted: #b8becb; --muted-2: #8a919f;
  --border: rgba(255,255,255,0.08); --border-strong: rgba(255,255,255,0.16);
  --white: #ffffff; --ink: #09090b;
  --ok: #34d399; --warn: #fbbf24; --danger: #f87171; --danger-bg: rgba(248,113,113,0.12);
  --radius: 14px; --side-w: 220px; --player-h: 72px;
  /* Bot UI 13.0: GPU 없는 Apple Liquid Glass 표면 · 스프링 곡선 · 애니메이션 느낌(기본 컴포트) */
  --ease-spring: cubic-bezier(0.22, 1, 0.36, 1);
  --motion-dur: 300ms;
  --motion-dist: 10px;
  --motion-scale-from: 0.98;
  --motion-hover-scale: 1.015;
  --motion-scale: 1;
  /* 유리 블러는 진짜 떠 있는 오버레이 2개(검색 결과 드롭다운 · 설정 모달)에만 쓴다 */
  --glass-blur: blur(10px) saturate(150%);
  --glass-highlight: inset 0 1px 0 rgba(255,255,255,0.14), inset 0 0 0 1px rgba(255,255,255,0.06), 0 12px 32px rgba(0,0,0,0.28);
  --glass-border: rgba(255,255,255,0.10);
  /* Bot UI 14.5: 유리 표면 그라데이션(--glass-sheen) 제거 — 반투명 단색(rgba) + 테두리·림 하이라이트만 남긴다 (매 프레임 그라데이션 재래스터 ↓) */
  --glass-sheen: none;
  --glass-rim: inset 0 1px 0 rgba(255,255,255,0.28), inset 0 -1px 0 rgba(255,255,255,0.05), inset 0 0 0 1px rgba(255,255,255,0.05);
  --glass-edge: rgba(255,255,255,0.14);
  /* Bot UI 13.0: 모든 버튼·알약 공통 Liquid Glass 토큰 */
  --lg-bg: linear-gradient(135deg, rgba(255,255,255,0.22) 0%, rgba(255,255,255,0.09) 48%, rgba(255,255,255,0.15) 100%);
  --lg-bg-hover: linear-gradient(135deg, rgba(255,255,255,0.32) 0%, rgba(255,255,255,0.13) 48%, rgba(255,255,255,0.22) 100%);
  --lg-border: rgba(255,255,255,0.20);
  --lg-rim: inset 0 1px 0 rgba(255,255,255,0.34), inset 0 -1px 0 rgba(255,255,255,0.07), inset 0 0 0 1px rgba(255,255,255,0.09), 0 6px 16px rgba(0,0,0,0.22);
  --lg-ink: #ffffff;
  /* 표면·배경 (Bot UI 12.0 테마 변수 — 라이트 모드에서 아래 [data-theme="light"] 가 덮어쓴다) */
  --notice-red: #ff3b30;
  --surface-card: rgba(18,20,26,0.72);
  --surface-sidebar: rgba(14,15,20,0.78);
  --surface-topbar: rgba(11,12,16,0.78);
  --surface-topbar-solid: rgba(11,12,16,0.96);
  --surface-player: rgba(14,15,20,0.74);
  --surface-header: rgba(11,12,16,0.78);
  --surface-tabbar: rgba(11,12,16,0.9);
  --surface-mini: rgba(18,20,26,0.78);
  --surface-sheet: rgba(20,22,28,0.86);
  --surface-modal: rgba(22,24,30,0.74);
  --surface-hover: rgba(255,255,255,0.05);
  --surface-hover-2: rgba(255,255,255,0.07);
  --surface-tint: rgba(255,255,255,0.09);
  --track-bg: rgba(255,255,255,0.1);
  --track-bg-strong: rgba(255,255,255,0.18);
  --avatar-bg: linear-gradient(135deg, #2b2b31, #18181b);
  --thumb-bg: linear-gradient(135deg, #232328, #161618);
  --art-bg: linear-gradient(135deg, #26262b, #141416);
  --scrim: linear-gradient(180deg, rgba(11,11,12,0.36) 0%, rgba(11,11,12,0.66) 55%, rgba(11,11,12,0.88) 100%);
  --sheet-handle: rgba(255,255,255,0.3);
  --backdrop: rgba(0,0,0,0.6);
  --shadow: 0 10px 28px rgba(0,0,0,0.45);
  --shadow-sm: 0 4px 12px rgba(0,0,0,0.45);
  --shadow-mini: 0 8px 22px rgba(0,0,0,0.42);
  --shadow-sheet: 0 -18px 50px rgba(0,0,0,0.55);
  /* Bot UI 12.4: 검색창에 이어 붙는 결과 드롭다운 표면 */
  --surface-dropdown: rgba(18,20,26,0.86);
  --shadow-dropdown: 0 18px 42px rgba(0,0,0,0.55);
  /* Bot UI 13.5: 모바일 전체 화면 검색 오버레이·하단 입력 알약 표면 (유리 블러 없이 반투명 단색) */
  --surface-search-overlay: rgba(11,12,16,0.98);
  --surface-search-pill: rgba(28,30,36,0.96);
  /* Bot UI 14.0: 유리 투명도 슬라이더가 조절하는 주요 표면 별칭 (실제 값은 --surface-* 가 덮어쓴다) */
  --card-bg: var(--surface-card); --sidebar-bg: var(--surface-sidebar);
  --topbar-bg: var(--surface-topbar); --player-bar-bg: var(--surface-player);
}
/* Bot UI 12.5: 애니메이션 느낌 3단계 — 차분한 / 컴포트(기본) / 활발한 */
[data-motion="calm"] {
  --ease-spring: cubic-bezier(0.25, 0.1, 0.25, 1);
  --motion-dur: 160ms;
  --motion-dist: 2px;
  --motion-scale-from: 0.995;
  --motion-hover-scale: 1.0;
  --motion-scale: 1;
}
[data-motion="comfort"] {
  --ease-spring: cubic-bezier(0.22, 1, 0.36, 1);
  --motion-dur: 300ms;
  --motion-dist: 10px;
  --motion-scale-from: 0.98;
  --motion-hover-scale: 1.015;
  --motion-scale: 1;
}
[data-motion="lively"] {
  /* Bot UI 13.5: 통통 스프링 성격은 유지하면서 Chrome 합성 레이어 텍스처를 절반으로 (메모리 600MB 스파이크 완화) */
  --ease-spring: cubic-bezier(0.34, 1.75, 0.5, 1);
  --motion-dur: 420ms;
  --motion-dist: 14px;
  --motion-scale-from: 0.96;
  --motion-hover-scale: 1.02;
  --motion-scale: 1.05;
}
[data-theme="light"] {
  color-scheme: light;
  /* Bot UI 13.1: Apple Light Liquid Glass — 쿨톤 그라데이션 바탕 위에 프로스트 흰 유리 표면·짙은 슬레이트 글씨 */
  --bg: #eef2f8; --side: #ffffff; --card: #ffffff; --card-2: #f6f8fb; --card-3: #eef2f7;
  --text: #0f172a; --muted: #475569; --muted-2: #64748b;
  --border: rgba(15,23,42,0.09); --border-strong: rgba(15,23,42,0.18);
  --white: #0f172a; --ink: #ffffff;
  --ok: #15803d; --warn: #b45309; --danger: #dc2626; --danger-bg: rgba(220,38,38,0.08);
  --notice-red: #ef4444;
  --surface-card: rgba(255,255,255,0.82);
  --surface-sidebar: rgba(255,255,255,0.84);
  --surface-topbar: rgba(255,255,255,0.82);
  --surface-topbar-solid: rgba(248,250,252,0.98);
  --surface-player: rgba(255,255,255,0.84);
  --surface-header: rgba(255,255,255,0.84);
  --surface-tabbar: rgba(255,255,255,0.90);
  --surface-mini: rgba(255,255,255,0.84);
  --surface-sheet: rgba(255,255,255,0.92);
  --surface-modal: rgba(255,255,255,0.86);
  --surface-hover: rgba(15,23,42,0.05);
  --surface-hover-2: rgba(15,23,42,0.08);
  --surface-tint: rgba(15,23,42,0.06);
  --track-bg: rgba(15,23,42,0.10);
  --track-bg-strong: rgba(15,23,42,0.16);
  --avatar-bg: linear-gradient(135deg, #e2e8f0, #f8fafc);
  --thumb-bg: linear-gradient(135deg, #e2e8f0, #f8fafc);
  --art-bg: linear-gradient(135deg, #e2e8f0, #f8fafc);
  --scrim: linear-gradient(180deg, rgba(231,237,246,0.52) 0%, rgba(238,242,248,0.78) 55%, rgba(228,233,242,0.94) 100%);
  --sheet-handle: rgba(15,23,42,0.25);
  --backdrop: rgba(15,23,42,0.32);
  --shadow: 0 10px 28px rgba(15,23,42,0.07);
  --shadow-sm: 0 4px 12px rgba(15,23,42,0.08);
  --surface-dropdown: rgba(255,255,255,0.90);
  --shadow-dropdown: 0 16px 36px rgba(15,23,42,0.12);
  --surface-search-overlay: #f5f6f8;
  --surface-search-pill: #ffffff;
  --shadow-mini: 0 8px 22px rgba(15,23,42,0.08);
  --shadow-sheet: 0 -18px 50px rgba(15,23,42,0.14);
  --glass-highlight: inset 0 1px 0 rgba(255,255,255,0.95), inset 0 0 0 1px rgba(15,23,42,0.04), 0 12px 32px rgba(15,23,42,0.10);
  --glass-border: rgba(15,23,42,0.09);
  --glass-sheen: none;
  --glass-rim: inset 0 1px 0 rgba(255,255,255,0.95), inset 0 -1px 0 rgba(15,23,42,0.04), inset 0 0 0 1px rgba(15,23,42,0.04);
  --glass-edge: rgba(15,23,42,0.09);
  --lg-bg: linear-gradient(135deg, rgba(255,255,255,0.86) 0%, rgba(255,255,255,0.62) 48%, rgba(255,255,255,0.78) 100%);
  --lg-bg-hover: linear-gradient(135deg, rgba(255,255,255,0.98) 0%, rgba(255,255,255,0.80) 48%, rgba(255,255,255,0.92) 100%);
  --lg-border: rgba(15,23,42,0.12);
  --lg-rim: inset 0 1px 0 rgba(255,255,255,0.95), inset 0 -1px 0 rgba(15,23,42,0.05), inset 0 0 0 1px rgba(15,23,42,0.05), 0 4px 12px rgba(15,23,42,0.08);
  --lg-ink: #0f172a;
  /* Bot UI 13.1: 라이트 1차 버튼 — 짙은 잉크 유리 알약 (검색 · + 추가 · 재생) */
  --lg-primary-bg: linear-gradient(135deg, #27272a 0%, #111827 100%);
  --lg-primary-bg-hover: linear-gradient(135deg, #3f3f46 0%, #1f2937 100%);
  --lg-primary-ink: #ffffff;
  --lg-primary-border: rgba(15,23,42,0.30);
  --lg-primary-rim: inset 0 1px 0 rgba(255,255,255,0.22), inset 0 -1px 0 rgba(0,0,0,0.24), 0 6px 16px rgba(15,23,42,0.18);
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
html { height: 100%; }
body {
  margin: 0; min-height: 100%; background: var(--bg); color: var(--text); line-height: 1.45;
  font-family: "Pretendard Variable", Pretendard, -apple-system, BlinkMacSystemFont, "Segoe UI", "Apple SD Gothic Neo", "Noto Sans KR", sans-serif;
  -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
  -webkit-text-size-adjust: 100%; overflow-x: hidden;
}
button, input, select { font-family: inherit; }
img { display: block; }
h2, h3, p { margin: 0; }

/* 재생 곡 앨범 아트 앰비언트 블러 배경 (UI 뒤 z 0) */
/* Bot UI 16.0: 앰비언트 배경은 어떤 조건에서도 움직이지 않는 고정 레이어 — transform·animation 없음 */
.ambient-bg { position: fixed; inset: 0; z-index: 0; pointer-events: none; overflow: hidden; background: var(--bg); transform: none; animation: none; }
/* Bot UI 13.1: 풀스크린 CSS blur() 필터를 쓰지 않는다 — 오프스크린 캔버스에서 한 번만 구운
   프리블러 비트맵(data: URL)을 늘려 그리는 정적 레이어. will-change: opacity 는 크로스페이드 중에만 붙는다.
   Bot UI 14.1: Intel Arc iGPU 99% 스파이크의 원인이던 .is-fallback 풀스크린 CSS blur() 필터를 완전히 제거 —
   폴백 레이어도 블러 없는 원본 비트맵 + 낮춘 불투명도 + 스크림 베일만 쓴다 (GPU 0%). */
/* Bot UI 13.4/14.1: 캔버스 해상도는 블러 강도에 맞춰 적응형 — 0% HD 원본 직행 · 1~9% 960×540 · 10%+ 최대 640×360 · 25%+ 240×135 */
/* Bot UI 16.0: 배경 드리프트 제거 — 시간·스크롤에 따라 움직이는 transform/애니메이션을 두지 않는 고정 레이어.
   곡이 바뀔 때만 opacity 크로스페이드(0.9s)를 쓴다. */
.ambient-layer {
  position: fixed; inset: 0; background-size: cover; background-position: center; background-repeat: no-repeat;
  contain: strict; transform: none; animation: none;
  opacity: 0; transition: opacity 0.9s ease; pointer-events: none;
}
.ambient-layer.is-fading { will-change: opacity; }
/* Bot UI 12.5: 블러는 연하게(기본 42px) · 배경은 진하게(다크 0.60 · 라이트 0.32) — 설정 슬라이더로 실시간 조절 */
.ambient-layer.active { opacity: var(--ambient-opacity, 0.60); }
/* Bot UI 14.1: 캔버스 프리블러를 못 쓸 때(구형 브라우저·CORS 차단)의 폴백 — 풀스크린 CSS blur() 금지.
   블러 없는 원본 이미지를 살짝 낮춘 불투명도로 깔고, .ambient-bg.has-fallback 의 .ambient-scrim 베일을 한 겹 더한다. */
.ambient-layer.is-fallback.active { opacity: calc(var(--ambient-opacity, 0.60) * 0.78); }
.ambient-bg.has-fallback .ambient-scrim {
  background: linear-gradient(180deg, rgba(11,11,12,0.58) 0%, rgba(11,11,12,0.80) 55%, rgba(11,11,12,0.94) 100%);
}
.ambient-scrim {
  position: absolute; inset: 0; z-index: 2; pointer-events: none;
  background: var(--scrim);
}
.app { position: relative; z-index: 1; min-height: 100vh; display: flex; }
/* 사이드바는 하단 고정 플레이어 바(.player-bar, 72px) 위에서 끝나 설정 버튼·계정 배지가 가리지 않는다 */
.sidebar {
  position: fixed; inset: 0 auto var(--player-h, 72px) 0; z-index: 20; width: var(--side-w); flex: 0 0 var(--side-w);
  display: flex; flex-direction: column; gap: 10px; padding: 14px 12px 16px;
  max-height: calc(100vh - var(--player-h, 72px)); overflow: hidden; contain: layout paint;
  background: var(--surface-sidebar);
  border-right: 1px solid var(--glass-edge);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), inset -1px 0 0 rgba(255,255,255,0.06), 12px 0 34px rgba(0,0,0,0.18);
}
.brand { display: flex; align-items: center; gap: 9px; padding: 2px 2px 4px; min-width: 0; flex: 0 0 auto; }
.avatar {
  width: 34px; height: 34px; flex: 0 0 34px; border-radius: 50%; overflow: hidden;
  background: var(--avatar-bg); border: 1px solid var(--border-strong);
  display: flex; align-items: center; justify-content: center; font-size: 16px;
}
.avatar img { width: 100%; height: 100%; object-fit: cover; }
.brand-text { min-width: 0; flex: 1 1 auto; display: flex; flex-direction: column; gap: 2px; }
.brand-head { display: flex; align-items: center; gap: 6px; min-width: 0; }
.brand-title { font-size: 0.98rem; font-weight: 800; letter-spacing: -0.01em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; flex: 0 1 auto; }
.brand-sub { font-size: 0.7rem; color: var(--muted); display: flex; align-items: center; gap: 6px; margin-top: 1px; white-space: nowrap; min-width: 0; }
.brand-role { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ver-badge {
  flex: 0 0 auto; flex-shrink: 0; font-size: 0.68rem; font-weight: 800; padding: 2px 7px; border-radius: 999px;
  background: var(--surface-tint); border: 1px solid var(--border); color: var(--text); white-space: nowrap;
  line-height: 1.25;
}
.side-label { font-size: 0.66rem; font-weight: 700; color: var(--muted-2); padding: 0 6px; letter-spacing: 0.04em; flex: 0 0 auto; }
.guild-wrap { padding: 0 2px; flex: 0 0 auto; }
.select {
  width: 100%; background: var(--card-2); color: var(--text); border: 1px solid var(--border);
  border-radius: 9px; padding: 8px 10px; font-size: 0.84rem; font-weight: 600; cursor: pointer;
  min-width: 0;
}
.select:focus { outline: none; border-color: var(--border-strong); }
.nav { position: relative; display: flex; flex-direction: column; gap: 4px; margin-top: 2px; flex: 0 1 auto; min-height: 0; overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin; }
/* Bot UI 13.0: 사이드바 활성 탭 뒤를 부드럽게 미끄러지는 Liquid Glass 알약 (GPU 합성 transform 만 사용) */
.nav-glass-pill {
  position: absolute; left: 0; right: 0; top: 0; height: 36px; z-index: 0; pointer-events: none;
  border-radius: 10px;
  background: linear-gradient(135deg, rgba(255,255,255,0.22) 0%, rgba(255,255,255,0.08) 100%);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.36), inset 0 -1px 0 rgba(255,255,255,0.08), inset 0 0 0 1px rgba(255,255,255,0.16), 0 8px 20px rgba(0,0,0,0.28);
  opacity: 0; transform: translate3d(0, 0, 0);
  transition: transform var(--motion-dur, 300ms) var(--ease-spring), height var(--motion-dur, 300ms) var(--ease-spring), opacity 0.22s ease;
}
.nav-glass-pill.is-ready { opacity: 1; }
[data-theme="light"] .nav-glass-pill {
  background: linear-gradient(135deg, rgba(15,23,42,0.09) 0%, rgba(15,23,42,0.04) 100%);
  border: 1px solid rgba(15,23,42,0.11);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.90), inset 0 0 0 1px rgba(15,23,42,0.03), 0 4px 12px rgba(15,23,42,0.08);
}
.nav-btn {
  position: relative; z-index: 1;
  appearance: none; display: flex; align-items: center; gap: 8px; width: 100%; padding: 8px 10px;
  border-radius: 10px; border: 1px solid transparent; background: transparent; color: var(--muted);
  font-size: 0.86rem; font-weight: 700; cursor: pointer; text-align: left; white-space: nowrap;
}
.nav-btn svg { width: 16px; height: 16px; flex: 0 0 16px; }
/* (Bot UI 15.2: 사이드바 가사 탭도 이모지 대신 무채색 라인 마이크 SVG 를 쓴다) */
.nav-btn:hover { background: linear-gradient(135deg, rgba(255,255,255,0.12) 0%, rgba(255,255,255,0.04) 100%); color: var(--text); }
[data-theme="light"] .nav-btn:hover { background: linear-gradient(135deg, rgba(15,23,42,0.07) 0%, rgba(15,23,42,0.03) 100%); color: #0f172a; }
.nav-btn.active { background: transparent; color: #ffffff; text-shadow: 0 1px 2px rgba(0,0,0,0.35); }
[data-theme="light"] .nav-btn.active { color: #0f172a; text-shadow: none; }
.side-foot { margin-top: auto; padding: 6px 4px 0; border-top: 1px solid var(--border); flex: 0 0 auto; }
.sync { font-size: 0.68rem; color: var(--muted-2); word-break: break-word; }
.sync.error { color: var(--warn); font-weight: 700; }

.main-col { flex: 1 1 auto; min-width: 0; margin-left: var(--side-w); padding-bottom: calc(var(--player-h) + 14px); display: flex; flex-direction: column; }
.topbar {
  position: sticky; top: 0; z-index: 25; display: flex; align-items: center; gap: 10px;
  padding: 10px 18px; background: var(--surface-topbar);
  border-bottom: 1px solid var(--glass-edge);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), 0 8px 24px rgba(0,0,0,0.18);
}
.search-form { display: flex; align-items: center; gap: 8px; flex: 1 1 auto; min-width: 0; }
/* Bot UI 12.4: 검색창 + 결과 드롭다운을 하나로 이어 붙인 통합 검색 위젯 */
.search-shell { position: relative; flex: 1 1 auto; min-width: 0; display: flex; align-items: center; }
.search-shell .search-form { flex: 1 1 auto; width: 100%; }
.search-input {
  flex: 1 1 auto; min-width: 0; height: 38px; padding: 0 13px; border-radius: 10px;
  border: 1px solid var(--lg-border); background: var(--lg-bg), var(--card-2); color: var(--lg-ink); font-size: 0.88rem;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), inset 0 -1px 0 rgba(255,255,255,0.05), inset 0 0 0 1px rgba(255,255,255,0.05), 0 6px 16px rgba(0,0,0,0.18);
  transition: border-color 0.2s ease, background-color 0.2s ease, box-shadow 0.2s var(--ease-spring);
}
.search-input::placeholder { color: var(--muted-2); }
.search-input:focus { outline: none; border-color: var(--border-strong); background: var(--lg-bg-hover), var(--card-3); box-shadow: inset 0 1px 0 rgba(255,255,255,0.38), 0 0 0 3px rgba(255,255,255,0.10); }
[data-theme="light"] .search-input { box-shadow: inset 0 1px 0 rgba(255,255,255,0.96), inset 0 -1px 0 rgba(17,18,20,0.05), inset 0 0 0 1px rgba(17,18,20,0.04), 0 6px 16px rgba(17,18,20,0.08); }
[data-theme="light"] .search-input:focus { box-shadow: inset 0 1px 0 rgba(255,255,255,0.98), 0 0 0 3px rgba(17,18,20,0.08); }
/* 열린 상태: 검색창 하단 모서리를 평평하게 펴고 결과 패널을 바로 아래에 맞춰 붙인다 */
.search-shell.is-open .search-form { gap: 0; }
.search-shell.is-open .search-input {
  border-top-right-radius: 0; border-bottom-right-radius: 0; border-bottom-left-radius: 0;
  border-right: 0; border-color: var(--border-strong); background: var(--card-3);
}
.search-shell.is-open .search-form .btn-white {
  border-top-left-radius: 0; border-bottom-left-radius: 0; border-bottom-right-radius: 0;
}
.search-results-panel {
  position: absolute; left: 0; right: 0; top: 100%; z-index: 60;
  display: flex; flex-direction: column; gap: 4px;
  margin: 0; padding: 10px 14px 12px;
  background: var(--surface-dropdown);
  backdrop-filter: none; -webkit-backdrop-filter: none;
  border: 1px solid var(--border-strong); border-top: 0;
  border-top-left-radius: 0; border-top-right-radius: 0; border-radius: 0 0 14px 14px;
  box-shadow: var(--glass-highlight), var(--shadow-dropdown);
  min-width: 0; transform-origin: top center;
}
/* Bot UI 14.2: 숨김·닫힘 상태에서는 backdrop-filter 를 아예 만들지 않는다 — 보일 때만 유리 블러 (GPU 100% 방지) */
.search-results-panel:not([hidden]):not(.is-closing) {
  backdrop-filter: var(--glass-blur); -webkit-backdrop-filter: var(--glass-blur);
}
/* Bot UI 13.0: 검색 결과 드롭다운이 열릴 때는 스프링으로 내려오고, 닫힐 때는 살짝 떠오르며 사라진다 */
.search-results-panel:not([hidden]) { animation: searchDropIn var(--motion-dur, 300ms) var(--ease-spring) both; }
.search-results-panel.is-closing { animation: searchDropOut 200ms ease both; pointer-events: none; }
@keyframes searchDropIn {
  from { opacity: 0; transform: translateY(calc(var(--motion-dist, 10px) * -0.4)) scaleY(var(--motion-scale-from, 0.98)); }
  to { opacity: 1; transform: translateY(0) scaleY(1); }
}
@keyframes searchDropOut {
  from { opacity: 1; transform: translateY(0) scale(1); }
  to { opacity: 0; transform: translateY(-6px) scale(0.97); }
}
.search-results-panel .card-head { margin-bottom: 2px; }
.search-results-panel .track-list { max-height: min(48vh, 360px); overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin; transition: opacity 0.15s ease; }
.search-results-panel .track-list.is-loading { opacity: 0.5; pointer-events: none; }
.search-live-status {
  display: inline-flex; align-items: center; gap: 5px; padding: 1px 8px; border-radius: 999px;
  background: var(--surface-tint); border: 1px solid var(--border); color: var(--muted);
  font-size: 0.66rem; font-weight: 700; letter-spacing: 0;
}
.search-live-status::before {
  content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--white);
  animation: none;
}
/* Bot UI 13.3: 검색 중일 때만 펄스를 돌린다 (hidden 일 때는 애니메이션 없음) */
.search-live-status:not([hidden])::before { animation: searchPulse 0.75s ease-in-out infinite alternate; }
.search-live-status[hidden]::before { animation: none; }
@keyframes searchPulse { from { opacity: 0.25; } to { opacity: 1; } }
/* Bot UI 14.2: 무한 펄스는 실제로 보일 때만 — 숨김 패널·닫힌 시트·유휴(idle) 상태에서는 완전히 정지 */
.search-results-panel[hidden] .search-live-status::before,
.search-results-panel.is-closing .search-live-status::before,
.now-pill[hidden]::before,
.now-pill.loading[hidden]::before,
.now-sheet:not(.open) .now-pill.loading::before,
html[data-idle="1"] .search-live-status::before,
html[data-idle="1"] .now-pill.loading::before {
  animation: none !important;
}
@media (prefers-reduced-motion: reduce) {
  .search-live-status::before { animation: none; }
  .search-results-panel .track-list { transition: none; }
  .search-results-panel:not([hidden]) { animation: none; }
}
.btn-white {
  appearance: none; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  height: 38px; padding: 0 14px; border-radius: 10px; border: 0; background: var(--white);
  color: var(--ink); font-weight: 800; font-size: 0.84rem; cursor: pointer; white-space: nowrap;
}
.btn-white:disabled { opacity: 0.45; cursor: default; }
.btn-ghost {
  appearance: none; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
  height: 36px; padding: 0 12px; border-radius: 9px; border: 1px solid var(--border);
  background: transparent; color: var(--text); font-weight: 700; font-size: 0.8rem; cursor: pointer; white-space: nowrap;
}
.btn-ghost:hover { background: var(--surface-hover); }
.btn-ghost:disabled { opacity: 0.4; cursor: default; }
.voice-controls { display: flex; align-items: center; gap: 8px; flex: 0 1 auto; }
.voice-controls .select { width: auto; min-width: 150px; max-width: 210px; height: 36px; padding: 6px 10px; font-size: 0.8rem; }

.content { width: 100%; max-width: 1180px; margin: 0 auto; padding: 14px 18px; display: flex; flex-direction: column; gap: 12px; }
.panel { display: flex; flex-direction: column; gap: 12px; }
/* Bot UI 12.5: 부드러운 스프링 패널 전환 (GPU 합성 transform · opacity) */
.panel:not([hidden]) { animation: panelIn var(--motion-dur, 300ms) var(--ease-spring) both; }
@keyframes panelIn {
  from { opacity: 0; transform: translateY(var(--motion-dist, 10px)) scale(var(--motion-scale-from, 0.98)); }
  to { opacity: 1; transform: translateY(0) scale(1); }
}
.card {
  background: var(--surface-card);
  border: 1px solid var(--glass-edge); border-radius: var(--radius); padding: 12px 14px; min-width: 0;
  box-shadow: var(--glass-rim), 0 12px 32px rgba(0,0,0,0.26);
  transition: transform var(--motion-dur, 300ms) var(--ease-spring), box-shadow 0.24s ease, border-color 0.24s ease;
}
[data-theme="light"] .card { box-shadow: var(--glass-rim), 0 10px 28px rgba(15,23,42,0.07); }
.card-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 6px; }
.card-head h2 { font-size: 0.9rem; font-weight: 800; display: flex; align-items: center; gap: 8px; }
.card-head-right { display: flex; align-items: center; gap: 6px; }
.card-head .count { font-size: 0.72rem; color: var(--muted); font-weight: 600; }
.btn-text { appearance: none; border: 0; background: transparent; color: var(--muted); font-weight: 700; font-size: 0.78rem; cursor: pointer; padding: 5px 8px; border-radius: 8px; }
.btn-text:hover { color: var(--text); background: var(--surface-hover); }
.btn-text:disabled { opacity: 0.35; cursor: default; }
.empty { color: var(--muted); font-size: 0.82rem; padding: 4px 2px; }

.track-list { display: flex; flex-direction: column; gap: 2px; max-height: 360px; overflow-y: auto; contain: layout paint; touch-action: pan-y; -webkit-overflow-scrolling: touch; }
.track-row { display: flex; align-items: center; gap: 10px; padding: 6px 4px; border-radius: 9px; contain: layout style; }
/* Bot UI 12.5: 대기열·검색 결과 행이 부드럽게 페이드·슬라이드로 들어온다 */
.track-row { animation: rowIn var(--motion-dur, 300ms) var(--ease-spring) both; }
@keyframes rowIn {
  from { opacity: 0; transform: translateY(calc(var(--motion-dist, 10px) * 0.6)); }
  to { opacity: 1; transform: translateY(0); }
}
.track-row:hover { background: var(--surface-hover); }
.thumb {
  width: 40px; height: 40px; flex: 0 0 40px; border-radius: 7px; overflow: hidden;
  background: var(--thumb-bg); border: 1px solid var(--border);
  display: flex; align-items: center; justify-content: center; color: var(--muted-2); font-size: 14px;
}
.thumb img { width: 100%; height: 100%; object-fit: cover; }
.thumb.sm { width: 34px; height: 34px; flex-basis: 34px; border-radius: 6px; }
.row-meta { flex: 1 1 auto; min-width: 0; }
.row-title { font-size: 0.84rem; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.row-sub { font-size: 0.72rem; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 2px; }
.btn-add {
  appearance: none; border: 0; background: var(--white); color: var(--ink); font-weight: 800;
  font-size: 0.78rem; padding: 6px 11px; border-radius: 8px; cursor: pointer; white-space: nowrap;
}
.btn-add:disabled { opacity: 0.45; cursor: default; }
/* Bot UI 12.4: + 추가 즉시 반응하는 대기·완료 상태 */
.btn-add.is-pending { opacity: 0.72; cursor: progress; }
.btn-add.is-added { background: var(--ok); color: var(--ink); opacity: 1; }
/* Bot UI 12.3: Discord 로그인 사용자가 음성 채널에 없을 때 + 추가를 흐리게 — 누르면 안내 토스트 */
.btn-add.is-blocked, .btn-add[aria-disabled="true"] { opacity: 0.4; filter: grayscale(1); cursor: not-allowed; }
.btn-x { appearance: none; border: 0; background: transparent; color: var(--muted-2); width: 30px; height: 30px; border-radius: 8px; cursor: pointer; font-size: 0.8rem; flex: 0 0 30px; }
.btn-x:hover { color: var(--danger); background: var(--danger-bg); }
.btn-x:disabled { opacity: 0.3; cursor: default; }

.now-card { display: flex; align-items: center; gap: 16px; }
.now-art {
  position: relative; width: 120px; height: 120px; flex: 0 0 120px; border-radius: 12px; overflow: hidden;
  background: var(--art-bg); border: 1px solid var(--border);
  display: flex; align-items: center; justify-content: center; color: var(--muted-2); font-size: 32px;
}
.now-art img { width: 100%; height: 100%; object-fit: cover; }
.speaker-badge {
  position: absolute; right: 7px; bottom: 7px; width: 28px; height: 28px; border-radius: 50%;
  background: var(--lg-bg); color: var(--lg-ink); border: 1px solid var(--lg-border);
  display: flex; align-items: center; justify-content: center;
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.34), 0 4px 12px rgba(0,0,0,0.28);
}
.speaker-badge svg { width: 13px; height: 13px; }
.now-info { min-width: 0; flex: 1 1 auto; }
.now-pill {
  display: inline-flex; align-items: center; gap: 6px; padding: 4px 9px; border-radius: 999px;
  background: var(--surface-tint); border: 1px solid var(--border);
  font-size: 0.62rem; font-weight: 800; letter-spacing: 0.13em; color: var(--muted);
}
.now-pill::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--white); }
.now-title {
  margin: 8px 0 2px; font-size: clamp(1rem, 1.8vw, 1.3rem); font-weight: 800; letter-spacing: -0.01em;
  line-height: 1.28; word-break: break-word; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.now-uploader { color: var(--muted); font-size: 0.82rem; }
.now-requester { color: var(--muted-2); font-size: 0.76rem; margin-top: 4px; }

/* Bot UI 13.3: 관리 통계 4칸 컴팩트 그리드 — 데스크톱·태블릿은 4열 한 줄, 모바일은 2×2 */
.stat-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
.stat-card {
  background: var(--surface-card);
  border: 1px solid var(--glass-edge); border-radius: var(--radius); padding: 10px 12px; min-width: 0;
  box-shadow: var(--glass-rim), 0 12px 32px rgba(0,0,0,0.24);
  transition: transform var(--motion-dur, 300ms) var(--ease-spring), box-shadow 0.24s ease, border-color 0.24s ease;
}
[data-theme="light"] .stat-card { box-shadow: var(--glass-rim), 0 10px 28px rgba(15,23,42,0.07); }
.stat-card h3 { font-size: 0.72rem; line-height: 1.25; color: var(--muted); font-weight: 700; margin-bottom: 3px; }
.big { font-size: 1.3rem; font-weight: 800; font-variant-numeric: tabular-nums; word-break: break-word; }
.stat-card .big { font-size: clamp(16px, 2.2vw, 22px); line-height: 1.2; overflow-wrap: anywhere; }
.sub { margin-top: 2px; font-size: 0.74rem; color: var(--muted); word-break: break-word; }
.stat-card .sub { margin-top: 2px; font-size: 11px; line-height: 1.3; overflow-wrap: anywhere; }
.bar { height: 6px; border-radius: 999px; background: var(--track-bg); overflow: hidden; margin: 8px 0 2px; }
.stat-card .bar { height: 4px; margin: 6px 0 2px; }
.bar > span { display: block; height: 100%; width: 0%; border-radius: 999px; background: var(--white); transition: width 0.4s ease; }
.stat-card.low { border-color: var(--danger); background: var(--danger-bg); }
.stat-card.low .big { color: var(--danger); }
.stat-card.low .bar > span { background: var(--danger); }
.warn { margin-top: 8px; font-size: 0.8rem; font-weight: 700; color: var(--danger); }
.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 2px 2px 0; }
.panel-head h2 { font-size: 0.98rem; font-weight: 800; }
.panel-head-right { display: flex; align-items: center; gap: 8px; }
.admin-badge { display: inline-flex; align-items: center; padding: 5px 12px; border-radius: 999px; font-size: 0.76rem; font-weight: 800; color: var(--ok); border: 1px solid rgba(52,211,153,0.4); background: rgba(52,211,153,0.1); }
.logout-form { display: inline; margin: 0; }
.chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.chip { padding: 6px 10px; border-radius: 8px; background: var(--card-2); border: 1px solid var(--border); font-size: 0.82rem; font-variant-numeric: tabular-nums; color: var(--muted); }
.row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.hint { margin-top: 10px; font-size: 0.78rem; color: var(--muted); }
.status-players { display: flex; flex-direction: column; gap: 8px; margin-top: 4px; }
.status-player { display: flex; justify-content: space-between; gap: 12px; padding: 10px 12px; border-radius: 10px; background: var(--card-2); border: 1px solid var(--border); font-size: 0.86rem; }
.status-player .sp-name { font-weight: 700; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.status-player .sp-now { color: var(--muted); min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

.gate-card { max-width: 430px; margin: 28px auto; text-align: center; padding: 30px 24px; }
.gate-icon { width: 54px; height: 54px; margin: 0 auto 12px; border-radius: 50%; background: var(--surface-hover-2); border: 1px solid var(--border); display: flex; align-items: center; justify-content: center; font-size: 24px; }
.gate-title { font-size: 1.08rem; font-weight: 800; margin-bottom: 4px; }
.gate-lead { color: var(--muted); font-size: 0.95rem; font-weight: 600; margin-bottom: 16px; }
.gate-form { display: flex; gap: 8px; }
.gate-form input {
  flex: 1 1 auto; min-width: 0; height: 44px; padding: 0 14px; border-radius: 12px;
  border: 1px solid var(--border); background: var(--card-2); color: var(--text); font-size: 0.95rem;
}
.gate-form input:focus { outline: none; border-color: var(--border-strong); }
.gate-error { margin-top: 10px; font-size: 0.85rem; font-weight: 700; color: var(--danger); }
.gate-hint { margin-top: 14px; font-size: 0.8rem; color: var(--muted-2); }
.sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0,0,0,0); white-space: nowrap; border: 0; }

.player-bar {
  position: fixed; left: 0; right: 0; bottom: 0; z-index: 30; height: var(--player-h); min-height: 72px;
  display: grid; grid-template-columns: minmax(0, 1fr) minmax(320px, 1.5fr) minmax(0, 1fr);
  align-items: center; gap: 14px; padding: 6px 16px 8px;
  contain: layout paint;
  background: var(--surface-player);
  border-top: 1px solid var(--glass-edge);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), 0 -8px 28px rgba(0,0,0,0.22);
}
.pb-left { display: flex; align-items: center; gap: 10px; min-width: 0; }
.pb-thumb { width: 40px; height: 40px; flex: 0 0 40px; border-radius: 7px; overflow: hidden; }
.pb-meta { min-width: 0; }
.pb-title { font-size: 0.84rem; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.pb-uploader { font-size: 0.72rem; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 1px; }
.pb-center { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px; min-width: 0; }
.pb-controls { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; justify-items: center; gap: 4px; width: 100%; }
.pb-side { display: flex; align-items: center; gap: 1px; }
.pb-side.left { justify-content: flex-end; justify-self: end; }
.pb-side.right { justify-content: flex-start; justify-self: start; }
.pb-icon {
  appearance: none; border: 0; background: transparent; color: var(--muted); width: 30px; height: 30px;
  border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; cursor: pointer; position: relative;
}
.pb-icon:hover { color: var(--text); background: var(--surface-hover-2); }
.pb-icon:disabled { opacity: 0.35; cursor: default; }
.pb-icon.active { color: var(--text); }
.pb-icon svg { width: 17px; height: 17px; }
.repeat-tag { position: absolute; right: -3px; bottom: -2px; font-size: 0.48rem; font-weight: 800; background: var(--white); color: var(--ink); border-radius: 999px; padding: 1px 3px; line-height: 1.25; }
.play-btn { appearance: none; border: 0; width: 34px; height: 34px; border-radius: 50%; background: var(--white); color: var(--ink); display: inline-flex; align-items: center; justify-content: center; cursor: pointer; flex: 0 0 34px; }
.play-btn:disabled { opacity: 0.38; cursor: default; }
.play-btn svg { width: 17px; height: 17px; }
.pb-progress { display: flex; align-items: center; gap: 8px; width: 100%; }
.pb-time { font-size: 0.66rem; line-height: 1; color: var(--muted); font-variant-numeric: tabular-nums; min-width: 28px; }
.pb-time.total { text-align: right; }
.progress { position: relative; flex: 1 1 auto; height: 14px; display: flex; align-items: center; }
.progress-track { position: relative; width: 100%; height: 3px; border-radius: 999px; background: var(--track-bg-strong); pointer-events: none; }
.progress-fill { position: absolute; left: 0; top: 0; bottom: 0; width: 100%; border-radius: 999px; background: var(--white); transform: scaleX(0); transform-origin: left center; }
.progress-knob { position: absolute; top: 50%; left: 0%; width: 9px; height: 9px; border-radius: 50%; background: var(--white); transform: translate(-50%, -50%); box-shadow: 0 0 0 2px rgba(0,0,0,0.35); pointer-events: none; z-index: 1; transition: transform 0.12s ease; }
.progress-range { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; opacity: 0; cursor: pointer; z-index: 2; -webkit-appearance: none; appearance: none; background: transparent; }
.progress-range:disabled { cursor: default; }
.progress-range:not(:disabled):hover ~ .progress-knob,
.progress-range:not(:disabled):active ~ .progress-knob { transform: translate(-50%, -50%) scale(1.35); }
.progress-range:focus-visible ~ .progress-knob { box-shadow: 0 0 0 4px rgba(255,255,255,0.28), 0 0 0 2px rgba(0,0,0,0.45); }
.now-pill.loading { color: #fde68a; border-color: rgba(251,191,36,0.4); }
.now-pill.loading::before { background: #fbbf24; animation: none; }
/* Bot UI 13.3: 로딩 중이고 숨김 상태가 아닐 때만 펄스를 돌린다 */
.now-pill.loading:not([hidden])::before { animation: pillPulse 1.1s ease-in-out infinite; }
.now-pill:not(.loading)::before, .now-pill[hidden]::before { animation: none; }
@keyframes pillPulse { 0%, 100% { opacity: 0.35; } 50% { opacity: 1; } }
.pb-right { display: flex; flex-direction: column; align-items: flex-end; justify-content: center; gap: 3px; min-width: 0; }
.pb-right-row { display: flex; align-items: center; justify-content: flex-end; gap: 6px; min-width: 0; }
.pb-right input[type="range"] { width: 88px; accent-color: var(--white); cursor: pointer; }
.pb-vol { font-size: 0.72rem; color: var(--muted); font-variant-numeric: tabular-nums; min-width: 32px; text-align: right; }
/* Bot UI 13.4: 서버 배터리 15% 이하 · 충전 아님 경고 — Liquid Glass 알림 알약 (음량 조절 바로 위) */
.battery-warning {
  display: inline-flex; align-items: center; justify-content: center; max-width: 100%; padding: 2px 9px; border-radius: 999px;
  font-size: 0.64rem; font-weight: 800; line-height: 1.5; letter-spacing: -0.01em; white-space: nowrap;
  color: #ffd8d2; background: rgba(255,59,48,0.16); border: 1px solid rgba(255,59,48,0.42);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.18), 0 4px 12px rgba(255,59,48,0.14);
  overflow: hidden; text-overflow: ellipsis; pointer-events: none; user-select: none;
  opacity: 0; transform: translateY(4px);
  transition: opacity var(--motion-dur, 300ms) var(--ease-spring), transform var(--motion-dur, 300ms) var(--ease-spring);
}
.battery-warning:not([hidden]):not(.is-leaving) { opacity: 1; transform: translateY(0); animation: batteryWarnIn var(--motion-dur, 300ms) var(--ease-spring); }
.battery-warning.is-leaving { opacity: 0; transform: translateY(4px); }
.battery-warning[hidden] { display: none; }
@keyframes batteryWarnIn { from { opacity: 0; transform: translateY(5px); } to { opacity: 1; transform: translateY(0); } }
[data-theme="light"] .battery-warning { color: #b42318; background: rgba(255,59,48,0.09); border-color: rgba(255,59,48,0.32); box-shadow: inset 0 1px 0 rgba(255,255,255,0.7); }
.sheet-battery-warning { align-self: center; margin: 2px 0 -2px; }

/* Bot UI 12.3: 토스트를 더 납작하고 차분하게 — 하단 카드를 덜 가리도록 패딩·글자·그림자 축소 */
.toast {
  position: fixed; left: 50%; bottom: calc(var(--player-h) + 10px); transform: translate(-50%, 0); z-index: 40;
  max-width: min(88vw, 420px); padding: 8px 14px; border-radius: 11px; font-size: 0.82rem; font-weight: 600; line-height: 1.35;
  background: var(--lg-bg), var(--surface-topbar-solid); color: var(--lg-ink); box-shadow: inset 0 1px 0 rgba(255,255,255,0.34), 0 6px 18px rgba(0,0,0,0.26); border: 1px solid var(--lg-border);
  text-align: center; word-break: keep-all;
}
.toast:not([hidden]) { animation: toastIn var(--motion-dur, 300ms) var(--ease-spring) both; }
.toast.is-closing { animation: toastOut 220ms ease both; pointer-events: none; }
@keyframes toastIn {
  from { opacity: 0; transform: translate(-50%, 10px) scale(var(--motion-scale-from, 0.98)); }
  to { opacity: 1; transform: translate(-50%, 0) scale(1); }
}
@keyframes toastOut {
  from { opacity: 1; transform: translate(-50%, 0) scale(1); }
  to { opacity: 0; transform: translate(-50%, -6px) scale(0.97); }
}
.toast.error { background: var(--danger); color: #240606; border-color: transparent; }
.toast.ok { background: var(--lg-bg), var(--surface-topbar-solid); color: var(--lg-ink); }
.toast[hidden] { display: none; }
__ADMIN_STYLE__

/* 공개 상태 탭 (Bot UI 12.2 — 72시간 가동률·상태 페이지) */
.status-page {
  width: 100%; max-width: 960px; margin: 0 auto; padding: 20px 22px 22px;
  background: var(--surface-card);
  border: 1px solid var(--glass-edge); border-radius: 20px;
  box-shadow: var(--glass-rim), 0 12px 32px rgba(0,0,0,0.24);
  display: flex; flex-direction: column; gap: 16px; min-width: 0;
}
.st-head { display: flex; flex-direction: column; align-items: flex-start; gap: 8px; min-width: 0; }
.st-title-row { display: flex; align-items: center; gap: 10px; min-width: 0; }
.st-dot { width: 13px; height: 13px; border-radius: 50%; background: #22c55e; flex: 0 0 13px; box-shadow: 0 0 0 4px rgba(34,197,94,0.16); }
.st-dot.offline { background: #ef4444; box-shadow: 0 0 0 4px rgba(239,68,68,0.16); }
.st-title { font-size: 1.45rem; font-weight: 800; letter-spacing: -0.02em; line-height: 1.25; }
.st-desc { color: var(--muted); font-size: 0.88rem; line-height: 1.5; word-break: keep-all; }
.st-refresh {
  appearance: none; display: inline-flex; align-items: center; gap: 6px;
  height: 36px; padding: 0 14px; border-radius: 10px;
  border: 1px solid var(--border-strong); background: transparent; color: var(--text);
  font-size: 0.82rem; font-weight: 700; cursor: pointer; white-space: nowrap;
}
.st-refresh:hover { background: var(--surface-hover); }
.st-refresh:active { transform: scale(0.97); }
.st-divider { width: 100%; height: 1px; border: 0; background: var(--border); margin: 0; }
.st-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
.st-metric {
  min-width: 0; padding: 14px 16px; border-radius: 14px;
  background: var(--card-2); border: 1px solid var(--border);
  display: flex; flex-direction: column; gap: 6px;
  transition: transform 0.24s var(--ease-spring), box-shadow 0.24s ease, border-color 0.24s ease;
}
.st-metric h3 { font-size: 0.8rem; font-weight: 700; color: var(--muted); margin: 0; }
.st-value { font-size: 1.45rem; font-weight: 800; letter-spacing: -0.02em; line-height: 1.2; font-variant-numeric: tabular-nums; word-break: break-word; }
.st-metric .st-sub { margin: 0; font-size: 0.74rem; color: var(--muted); word-break: break-word; }
.st-timeline-section { display: flex; flex-direction: column; gap: 10px; min-width: 0; }
.st-timeline-labels { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-size: 0.78rem; color: var(--muted); font-weight: 600; }
.st-timeline { position: relative; width: 100%; min-width: 0; }
/* Bot UI 12.3: 호버 툴팁이 `72시간 전` · `현재` 라벨을 가리지 않도록
   막대 바로 위에 전용 여백(padding-top)을 둔 래퍼 안에 툴팁과 막대를 함께 둔다 */
.uptime-bars-wrap { position: relative; width: 100%; min-width: 0; padding-top: 34px; }
.st-bars {
  display: flex; align-items: stretch; gap: 4px; width: 100%; height: 58px; padding: 8px 10px;
  background: var(--card-2); border: 1px solid var(--border); border-radius: 12px;
  overflow: visible;
}
.st-bar {
  appearance: none; flex: 1 1 0; min-width: 2px; height: 100%; padding: 0; border: 0;
  border-radius: 3px; background: var(--track-bg); cursor: pointer;
  transform: scaleY(1); transform-origin: center; transition: transform 0.12s ease, filter 0.12s ease, background 0.2s ease;
  -webkit-tap-highlight-color: transparent;
}
.st-bar.st-online { background: var(--white); }
.st-bar.st-partial { background: #6b7280; }
.st-bar.st-offline { background: #ef4444; }
/* Bot UI 12.3: 기록 이전(unknown) 막대도 흰색으로 — 72칸 막대 줄 전체가 또렷한 흰색으로 보인다.
   (상태 값·호버 툴팁의 '기록 이전' 문구·uptime_72h_percent 계산에서 unknown 제외는 그대로) */
.st-bar.st-unknown { background: var(--white); }
.st-bar:hover, .st-bar.is-active { transform: scaleY(1.08); }
/* Bot UI 12.3: 흰 막대(정상 가동 · 기록 이전) 위에 포인터를 얹으면 순백 대신
   검정을 1% 섞은 살짝 탁한 흰색(#fcfcfc)으로 표시한다 (brightness 로 날려 버리지 않음) */
.st-bar.st-online:hover, .st-bar.st-online.is-active,
.st-bar.st-unknown:hover, .st-bar.st-unknown.is-active { background: #fcfcfc; }
.st-bar.st-partial:hover, .st-bar.st-partial.is-active { background: #757d89; }
.st-bar.st-offline:hover, .st-bar.st-offline.is-active { background: #f05252; }
.st-bar:focus-visible { outline: 2px solid var(--text); outline-offset: 1px; }
/* Bot UI 12.3: 막대 바로 위에 붙는 고대비 툴팁 — 다크는 짙은 표면+밝은 글씨, 라이트는 흰 표면+진한 글씨 */
.st-tooltip {
  position: absolute; z-index: 6; top: 0; left: 0;
  transform: translateX(-50%); padding: 4px 10px; border-radius: 9px;
  background: #18181b; color: #f9fafb; border: 1px solid rgba(255,255,255,0.18);
  font-size: 0.74rem; font-weight: 700; line-height: 1.3;
  white-space: nowrap; pointer-events: none; box-shadow: 0 6px 18px rgba(0,0,0,0.45);
  transition: none;
}
.st-tooltip::after {
  content: ""; position: absolute; top: 100%; left: 50%; transform: translateX(-50%);
  border: 5px solid transparent; border-top-color: #18181b; margin-top: -1px;
}
.st-tooltip[hidden] { display: none; }
.st-legend { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 16px; font-size: 0.78rem; color: var(--muted); }
.st-leg { display: inline-flex; align-items: center; gap: 6px; white-space: nowrap; }
.st-swatch { width: 11px; height: 11px; border-radius: 3px; flex: 0 0 11px; background: var(--track-bg); }
.st-swatch.online { background: var(--white); }
.st-swatch.partial { background: #6b7280; }
.st-swatch.offline { background: #ef4444; }
.st-swatch.unknown { background: var(--track-bg); }
/* 범례의 '기록 이전' 스와치는 막대(흰색)와 달리 회색 + 점선 테두리로 기록 전 구간임을 정직하게 표시한다 */
.st-swatch.unknown { outline: 1px dashed var(--muted-2); outline-offset: -1px; }
.st-caption { font-size: 0.8rem; color: var(--muted); min-height: 1.2em; font-variant-numeric: tabular-nums; }

/* 모바일 전용 요소 — 기본(데스크톱)에서는 숨김 */
.mobile-header, .mobile-tabbar, .mini-player, .now-sheet, .sheet-backdrop { display: none; }
/* Bot UI 13.5: 모바일 검색 플로팅 버튼 · 전체 화면 검색 오버레이 — 데스크톱·폴더블(>640px)에서는 숨김 */
.mobile-search-fab, .mobile-search-overlay { display: none; }

/* ── 데스크톱 (> 1024px): 검색창을 가운데로 · 최대 520px 슬림하게 ──
   좌우 1fr 트랙으로 정확히 가운데 정렬하고, 가운데 트랙은 520px 을 넘지 않는다.
   창이 좁은 노트북(1025~1300px)에서는 오른쪽 음성 채널 컨트롤과 겹치지 않도록
   가운데 폭을 min(520px, 100vw - 사이드바 - 패딩/간격 - 음성 컨트롤 자리 540px) 로 줄인다. */
@media (min-width: 1025px) {
  .topbar {
    display: grid;
    grid-template-columns: minmax(0, 1fr) min(520px, calc(100vw - var(--side-w) - 596px)) minmax(0, 1fr);
    align-items: center; gap: 10px;
  }
  .search-shell {
    grid-column: 2; grid-row: 1; justify-self: center;
    width: 100%; max-width: 520px; min-width: 0; flex: none;
  }
  .voice-controls { grid-column: 3; grid-row: 1; justify-self: end; min-width: 0; }
}
@media (min-width: 1025px) and (max-width: 1360px) {
  .voice-controls .select { min-width: 0; max-width: 150px; }
  .voice-controls .btn-ghost { padding: 0 10px; }
}

/* ── 폴더블·태블릿 (641px ~ 1024px) ── */
@media (max-width: 1024px) {
  :root { --side-w: 184px; }
  .sidebar { padding: 12px 10px 14px; gap: 8px; }
  .brand { gap: 7px; }
  .brand .avatar { width: 30px; height: 30px; flex-basis: 30px; font-size: 14px; }
  .brand-title { font-size: 0.9rem; }
  .brand-sub { font-size: 0.68rem; }
  .ver-badge { font-size: 0.58rem; padding: 1px 5px; }
  .nav-btn { padding: 7px 9px; font-size: 0.82rem; }
  .topbar { padding: 8px 14px; gap: 8px; flex-wrap: wrap; }
  .search-form { flex: 1 1 240px; }
  .search-shell { flex: 1 1 240px; }
  .voice-controls { flex: 0 1 auto; }
  .voice-controls .select { min-width: 126px; max-width: 170px; }
  .content { padding: 12px 14px; }
  .now-card { gap: 12px; }
  .now-art { width: 108px; height: 108px; flex-basis: 108px; }
  .player-bar { grid-template-columns: minmax(0, 1fr) minmax(280px, 1.45fr) minmax(0, 0.9fr); gap: 10px; padding: 6px 12px 8px; }
  .pb-right input[type="range"] { width: 72px; }
  .stat-grid { grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
  .status-page { padding: 16px 16px 18px; }
  .st-value { font-size: 1.18rem; }
  .st-metric { padding: 12px 13px; }
  .st-bars { gap: 2px; }
  .st-bar { min-width: 1px; }
}

/* Bot UI 15.2: 폴드 접이식 레일 전용 컨트롤(☰ 토글 · 🔍 검색 아이콘 · 딤 배경) — PC(≥1025px) · 휴대폰(≤640px)에서는 숨긴다 */
.fold-rail-toggle, .fold-rail-search, .fold-rail-backdrop { display: none; }
/* Bot UI 15.4: 폴드 레일·드로어 안의 버튼(특히 .nav button)에서 안드로이드 기본 파란 사각 터치 플래시를 안 그린다 */
.nav button, .nav-btn, #fold-rail-toggle, #fold-rail-search, .fold-rail-backdrop { -webkit-tap-highlight-color: transparent; }

/* ── Bot UI 15.1: 갤럭시 Z 폴드 펼침 · 삼성 One UI 설정풍 38:62 레이아웃 (641px ~ 1024px) ──
   PC(≥1025px) 와 휴대폰(≤640px) 레이아웃은 그대로 두고, 정사각형에 가까운 폴드 펼침 화면
   (약 884~960px)에서만 적용된다. 왼쪽 38% = One UI 내비게이션 판 + 아래 떠 있는 검색 알약,
   오른쪽 62% = 여유 있고 균형 잡힌 둥근 콘텐츠 카드. 그라데이션(--glass-sheen) 없이
   단색·반투명 표면만 써서 GPU 부담이 적다. */
@media (min-width: 641px) and (max-width: 1024px) {
  /* Bot UI 15.3: 폴드 전용 Liquid Glass 토큰 — 기본 알파는 다크 0.58 · 라이트 0.62,
     유리 투명도 슬라이더가 --glass-alpha-scale (72% = 1) 을 조절해 --glass-alpha 가 따라간다.
     블러 반지름은 --glass-blur-px (유리 블러 슬라이더와 동기화 · 기본 14px). PC·휴대폰에는 적용되지 않는다. */
  :root {
    --side-w: 64px;
    --glass-alpha-base: 0.58;
    --glass-alpha-scale: 1;
    --glass-alpha: calc(var(--glass-alpha-base) * var(--glass-alpha-scale));
    --glass-blur-px: 14px;
  }
  [data-theme="light"] { --glass-alpha-base: 0.62; }

  /* 1) 왼쪽 판 — Bot UI 15.4: 레일(64px)과 펼침 드로어(min(300px, 38vw))는 '하나의 같은 레이아웃'이다.
     왼쪽 64px 기둥에 ☰ · 5개 원형 아이콘 · 🔍 가 항상 제자리에 있고, 펼침 라벨(브랜드 · 프로필 · 서버 · 안내)은
     그 오른쪽에 놓인다. 접힘은 clip-path 로 오른쪽을 잘라 낼 뿐이라 레이아웃 재배치(reflow) 0,
     아이콘은 여닫는 모든 프레임에서 화면에 그대로 남는다. */
  .sidebar { padding: 10px 10px 72px 9px; gap: 6px; }
  .sidebar .brand {
    position: absolute; top: 11px; left: 64px; right: 10px; height: 44px; padding: 0; gap: 7px;
    order: 99; align-items: center;
  }
  .sidebar .brand .avatar { width: 30px; height: 30px; flex-basis: 30px; font-size: 14px; }
  .sidebar .brand-title { font-size: 0.9rem; }
  .sidebar .brand-sub { font-size: 0.66rem; }
  .sidebar .ver-badge { font-size: 0.58rem; padding: 1px 6px; }
  .sidebar .side-foot {
    order: 2; margin-top: 8px; padding: 10px; border: 0; border-radius: 20px;
    background: var(--surface-tint); display: flex; flex-direction: column; gap: 8px; text-shadow: none;
  }
  .sidebar .side-account { padding: 2px 4px 8px; gap: 10px; border-bottom: 1px solid var(--border); }
  .sidebar .side-account .avatar { width: 34px; height: 34px; flex-basis: 34px; font-size: 15px; }
  .sidebar .side-account-name { font-size: 0.86rem; }
  .sidebar .side-account-sub { font-size: 0.68rem; }
  .sidebar .side-settings-btn {
    gap: 10px; padding: 9px 12px; margin-bottom: 0; border-radius: 14px; border: 0;
    background-image: none; background-color: var(--surface-hover); box-shadow: none;
    font-size: 13px; text-shadow: none;
  }
  [data-theme="light"] .sidebar .side-settings-btn { color: #0f172a; background-color: rgba(15,23,42,0.05); }
  .sidebar .side-settings-btn:hover { background-image: none; box-shadow: none; }
  /* Bot UI 15.2: ⚙️ 이모티콘 대신 무채색 라인 기어 SVG — 뉴트럴 원형 배경에 둔다 */
  .sidebar .side-settings-btn svg {
    box-sizing: border-box; width: 28px; height: 28px; flex: 0 0 28px; padding: 6px;
    border-radius: 50%; color: #f2f4f8; background: rgba(255,255,255,0.08); stroke-width: 1.8;
  }
  [data-theme="light"] .sidebar .side-settings-btn svg { color: #1c1e24; background: rgba(0,0,0,0.06); }
  .sidebar .sync { font-size: 0.62rem; padding: 0 4px; }
  .sidebar .side-label { order: 3; font-size: 0.64rem; padding: 2px 6px 0; text-shadow: none; }
  .sidebar .guild-wrap { order: 4; padding: 0; }
  .sidebar .guild-wrap .select {
    padding: 9px 13px; border-radius: 14px; font-size: 0.82rem;
    background: var(--surface-tint); border-color: transparent;
  }
  .sidebar .side-guide { order: 5; }
  .sidebar .side-guide-btn {
    padding: 8px 10px; border: 0; border-radius: 14px; background: transparent;
    font-size: 0.72rem; text-shadow: none;
  }
  [data-theme="light"] .sidebar .side-guide-btn { border-color: transparent; }
  .sidebar .side-guide-pop { margin-top: 4px; padding: 8px 10px; max-height: 120px; font-size: 0.68rem; border-radius: 14px; }

  /* 2) One UI 알약 내비게이션 — 64px 기둥 안의 무채색 원형 아이콘(40px · 라인 1.8px) + 펼침 라벨.
     활성 하이라이트는 평평한 회색 배경이 아니라 #nav-glass-pill 리퀴드 글래스 캡슐이 맡는다
     (Bot UI 15.4 · 펼침 = border-radius 999px 알약 · 접힘 = 활성 아이콘을 감싸는 44×44 원형 캡슐). */
  .sidebar .nav { order: 1; gap: 8px; margin-top: 6px; flex: 0 0 auto; overflow: visible; }
  /* Bot UI 15.5: 접힌 64px 레일에서는 .nav 위 세로 드래그가 스크롤·취소 대신 아이콘을 쓸어 고르도록 잠근다.
     펼침 드로어(open)에서는 기존처럼 pan-y 로 세로 스크롤한다. */
  html[data-fold-rail="collapsed"] .sidebar .nav { touch-action: none; user-select: none; -webkit-user-select: none; }
  html[data-fold-rail="open"] .sidebar .nav { touch-action: pan-y; }
  /* 드래그 중 손가락이 지나가는 아이콘에 살짝 밝은 미리보기 강조 */
  html[data-fold-rail="collapsed"] .sidebar .nav-btn.is-scrub-hover svg {
    color: #ffffff; background: rgba(255,255,255,0.14);
  }
  html[data-theme="light"][data-fold-rail="collapsed"] .sidebar .nav-btn.is-scrub-hover svg {
    color: #0f1115; background: rgba(0,0,0,0.09);
  }
  .sidebar .nav-glass-pill {
    display: block; left: 0; top: 0; right: auto; border-radius: 999px;
    background: linear-gradient(135deg, rgba(255,255,255,0.24) 0%, rgba(255,255,255,0.10) 46%, rgba(255,255,255,0.05) 100%);
    border: 1px solid rgba(255,255,255,0.28);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.55), inset 0 -1px 0 rgba(255,255,255,0.10), inset 0 0 0 1px rgba(255,255,255,0.10), 0 8px 22px rgba(0,0,0,0.30);
    /* Bot UI 15.5: 바깥 .sidebar 의 blur(14px) 안에 중첩 유리 블러를 또 두면 프레임마다 GPU 읽기가 두 번 일어나 끊긴다 —
       블러 없이 스펙큘러 테두리 · 위쪽 안쪽 하이라이트 · 글래스 그라데이션만으로 반짝임을 유지하고 transform 만으로 움직인다 */
    transition: transform 260ms cubic-bezier(0.22, 1, 0.36, 1), width 260ms cubic-bezier(0.22, 1, 0.36, 1), height 260ms cubic-bezier(0.22, 1, 0.36, 1), opacity 0.22s ease;
    will-change: transform;
    backface-visibility: hidden;
    -webkit-backface-visibility: hidden;
  }
  .sidebar .nav-glass-pill.is-dragging { transition: none; }
  [data-theme="light"] .sidebar .nav-glass-pill {
    background: linear-gradient(135deg, rgba(255,255,255,0.85) 0%, rgba(255,255,255,0.55) 46%, rgba(255,255,255,0.40) 100%);
    border-color: rgba(15,23,42,0.14);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), inset 0 -1px 0 rgba(15,23,42,0.06), inset 0 0 0 1px rgba(15,23,42,0.04), 0 6px 18px rgba(15,23,42,0.14);
  }
  .sidebar .nav-btn {
    height: 48px; min-height: 48px; gap: 16px; padding: 0 0 0 2px; border: 0; border-radius: 999px;
    font-size: 13.5px; font-weight: 700; color: var(--text);
    text-shadow: none; box-shadow: none; background: transparent;
    -webkit-tap-highlight-color: transparent;
    transition: background-color 0.18s ease;
  }
  [data-theme="light"] .sidebar .nav-btn { color: #0f172a; }
  .sidebar .nav-btn svg {
    box-sizing: border-box; width: 40px; height: 40px; flex: 0 0 40px; padding: 10px;
    border-radius: 50%; color: #f2f4f8; background: rgba(255,255,255,0.08); stroke-width: 1.8;
  }
  [data-theme="light"] .sidebar .nav-btn svg { color: #1c1e24; background: rgba(0,0,0,0.06); }
  .sidebar .nav-btn.active svg { color: #ffffff; background: transparent; }
  [data-theme="light"] .sidebar .nav-btn.active svg { color: #0f1115; background: transparent; }
  .sidebar .nav-btn .nav-text { gap: 0; }
  .sidebar .nav-btn .nav-label { font-size: 13.5px; }
  .sidebar .nav-desc { display: none; }
  .sidebar .nav-btn .nav-dot {
    position: absolute; left: 33px; top: 4px; right: auto; width: 9px; height: 9px; flex: 0 0 9px; margin: 0;
    box-shadow: 0 0 0 2px var(--surface-sidebar);
  }
  .sidebar .nav-btn:hover { background: rgba(255,255,255,0.05); }
  [data-theme="light"] .sidebar .nav-btn:hover { background: rgba(15,23,42,0.04); }
  .sidebar .nav-btn.active { background: transparent; color: var(--text); text-shadow: none; box-shadow: none; }
  [data-theme="light"] .sidebar .nav-btn.active { background: transparent; color: #0f172a; }

  /* 3) 오른쪽 판 상단 — 한 줄 음성 컨트롤만 남기고 검색은 왼쪽 판 아래 알약으로 이동 */
  /* Bot UI 15.3: 드로어가 열리고 닫혀도 .main-col 은 항상 64px 고정 — 오른쪽 판 재배치(reflow) 0 */
  /* Bot UI 15.3/16.0: 주의 — .main-col 에 padding-bottom 을 두지 않는다. 그랬더니 플레이어 바가 내려가 숨은 뒤
     그 자리에 빈 검은 띠가 남았다. 아래 여백은 내용을 스크롤하는 .content 의 padding-bottom 이 맡는다. */
  .main-col { margin-left: 64px; padding-bottom: 0; touch-action: pan-y; }
  .topbar {
    position: static; display: flex; align-items: center; justify-content: flex-end; flex-wrap: nowrap;
    gap: 8px; padding: 12px 16px 2px; background: transparent; border-bottom: 0; box-shadow: none;
    /* Bot UI 16.2: .topbar 는 .main-col(flex)의 자식이라 기본 규칙의 z-index: 25 가 겹침 문맥을 만든다 —
       그러면 안의 .search-shell(z 45)이 .topbar(z 25) 안에 갇혀 드로어(z 40) · 딤 배경(z 30) 뒤에
       깔려 흐릿하고 누를 수 없다 (21862.jpg). z-index: auto 로 문맥을 없애 검색 위젯이 .app 의
       같은 문맥에서 드로어 위(45 > 40)에 제대로 그려지고 탭도 닿는다. */
    z-index: auto;
  }
  .voice-controls { flex: 0 0 auto; gap: 6px; margin-left: auto; min-width: 0; }
  .voice-controls .select {
    width: clamp(108px, 17vw, 168px); min-width: 0; max-width: 168px; height: 34px; padding: 5px 12px;
    border-radius: 999px; border-color: transparent; background: var(--surface-tint);
    font-size: clamp(0.72rem, 1.5vw, 0.8rem); text-overflow: ellipsis;
  }
  .voice-controls .btn-ghost { height: 34px; padding: 0 13px; border-radius: 999px; font-size: clamp(0.72rem, 1.5vw, 0.8rem); }

  /* 4) 왼쪽 판 아래에 떠 있는 검색 알약(42px) — 왼손 엄지가 닿는 자리 (One UI 설정 검색창) */
  /* Bot UI 16.1: 16.0 에서 펼친 드로어(.sidebar z 40)와 딤 배경(.fold-rail-backdrop z 30)이
     검색 위젯(z 28)보다 위로 올라가 폴드에서 🔍 검색 버튼과 검색 알약이 완전히 가려져 사라져 보이던 회귀 픽스 —
     검색 위젯을 드로어 · 딤 배경 · 플레이어 바 · 토스트(40)보다 위(z 45)에 둔다. */
  .topbar .search-shell {
    position: fixed; left: 14px; bottom: calc(var(--player-h, 72px) + 14px);
    width: calc(var(--side-w) - 28px); z-index: 45;
    opacity: 1; pointer-events: auto;
    transition: width 260ms cubic-bezier(0.22, 1, 0.36, 1);
  }
  /* Bot UI 16.1: 접힌 64px 레일에서는 44px 원형 🔍 버튼을 64px 기둥 한가운데(좌우 10px)에 고정한다 */
  html[data-fold-rail="collapsed"] .topbar .search-shell { justify-content: center; }
  /* Bot UI 15.3: 폴드 Liquid Glass 검색 알약 — 반투명 프로스트 표면 + saturate(1.45) 블러 + 스펙큘러 림 */
  .topbar .search-shell .search-form {
    display: flex; align-items: center; gap: 4px; height: 42px; padding: 3px 3px 3px 12px;
    border: 1px solid rgba(255,255,255,0.14); border-radius: 999px;
    background: rgba(24, 26, 32, var(--glass-alpha, 0.58));
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.22), 0 8px 22px rgba(0,0,0,0.26);
    -webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    overflow: hidden; white-space: nowrap; min-width: 0;
  }
  [data-theme="light"] .topbar .search-shell .search-form {
    background: rgba(255, 255, 255, var(--glass-alpha, 0.62));
    border-color: rgba(255,255,255,0.72);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.9), 0 6px 18px rgba(15,23,42,0.12);
  }
  .topbar .search-shell .search-form::before { content: "🔍"; flex: 0 0 auto; font-size: 0.82rem; line-height: 1; opacity: 0.72; }
  .topbar .search-shell .search-input {
    flex: 1 1 auto; min-width: 0; height: 36px; padding: 0 4px; border: 0; border-radius: 999px;
    background: transparent; box-shadow: none; font-size: 0.84rem;
  }
  .topbar .search-shell .search-input:focus { border: 0; background: transparent; box-shadow: none; }
  .topbar .search-shell .search-form .btn-white {
    flex: 0 0 auto; height: 36px; padding: 0 13px; border-radius: 999px; border: 0;
    background-color: var(--surface-hover-2); background-image: none; color: var(--text);
    font-size: 0.78rem; font-weight: 800; box-shadow: none; text-shadow: none;
  }
  [data-theme="light"] .topbar .search-shell .search-form .btn-white { color: #0f172a; background-color: rgba(15,23,42,0.06); }
  .topbar .search-shell.is-open .search-input { border-radius: 999px; }
  /* 검색 결과는 왼쪽 내비게이션을 가리지 않고 오른쪽 62% 판 위에 둥근 카드로 뜬다 */
  .topbar .search-shell .search-results-panel {
    position: fixed; left: calc(var(--side-w) + 16px); right: 16px; top: auto;
    bottom: calc(var(--player-h, 72px) + 14px); width: auto; max-height: min(66vh, 520px);
    padding: 12px 14px; border: 1px solid var(--border-strong); border-radius: 20px;
    background: var(--surface-dropdown); box-shadow: var(--shadow-dropdown);
    -webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
  }
  .topbar .search-shell .search-results-panel .track-list { max-height: min(46vh, 360px); }

  /* 5) 오른쪽 62% — 균형 잡힌 둥근 콘텐츠 그룹 (과한 크기·중첩 박스 없이 여유 있게) */
  .content {
    padding: 10px 16px calc(var(--player-h, 72px) + 28px); gap: 14px; max-width: none;
    scroll-padding-bottom: calc(var(--player-h, 72px) + 28px);
    touch-action: pan-y;
  }
  .content .panel { gap: 14px; }
  /* Bot UI 15.3: 폴드 Liquid Glass 카드 — rgba(24,26,32,0.58) / 라이트 rgba(255,255,255,0.62) 프로스트 + saturate(1.45) 블러 + 스펙큘러 림 */
  .content .card {
    padding: 14px 16px; border-radius: 22px; border: 1px solid rgba(255,255,255,0.14);
    background: rgba(24, 26, 32, var(--glass-alpha, 0.58));
    box-shadow: 0 8px 24px rgba(0,0,0,0.20), inset 0 1px 0 rgba(255,255,255,0.22);
    -webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
  }
  [data-theme="light"] .content .card {
    background: rgba(255, 255, 255, var(--glass-alpha, 0.62));
    border-color: rgba(255,255,255,0.72);
    box-shadow: 0 6px 20px rgba(15,23,42,0.06), inset 0 1px 0 rgba(255,255,255,0.9);
  }
  .content .card-head { margin-bottom: 6px; }
  .content .card-head h2 { font-size: 0.92rem; }
  .content .now-card { gap: 14px; }
  .content .now-art { width: 96px; height: 96px; flex-basis: 96px; border-radius: 18px; }
  .content .now-title { margin: 6px 0 2px; font-size: clamp(0.98rem, 1.9vw, 1.18rem); }
  .content .now-pill { font-size: 0.58rem; padding: 3px 8px; }
  .content .lyrics-card { min-height: 220px; }
  .content .lyrics-list { padding: 4px 6px; padding-block: 14px 34px; }
  .content .lyrics-line { padding: 8px 14px; }
  .content .news-list, .content .news-detail { border-radius: 22px; }
  .content .news-head h2 { font-size: 1.3rem; }
  .content .status-page { padding: 16px 16px 18px; border-radius: 22px; gap: 14px; }
  .content .st-title { font-size: 1.28rem; }
  .content .st-value { font-size: 1.24rem; }
  .content .st-metric { padding: 11px 12px; border-radius: 14px; }
  .content .stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .content .stat-card { padding: 11px 12px; border-radius: 16px; }
  .content .stat-card h3 { font-size: 0.73rem; margin-bottom: 4px; }
  .content .stat-card .big { font-size: clamp(17px, 2.4vw, 21px); line-height: 1.25; }
  .content .stat-card .sub { font-size: 0.72rem; line-height: 1.35; }

  /* 5-b) Bot UI 15.1: 폴드에서는 NOW PLAYING + 대기열 + 가사를 한 화면에 '딱' 맞춘다 —
     페이지를 내리지 않아도 활성 가사 줄과 앞뒤 문맥이 항상 제자리에 보인다 */
  html[data-lyrics="1"][data-tab="music"] .main-col { padding-bottom: 0; }
  html[data-lyrics="1"][data-tab="music"] .content {
    height: calc(100vh - var(--player-h, 72px) - 58px);
    height: calc(100dvh - var(--player-h, 72px) - 58px);
    padding: 6px 16px 10px; overflow: hidden;
  }
  html[data-lyrics="1"][data-tab="music"] .content #panel-music { height: 100%; min-height: 0; gap: 12px; }
  html[data-lyrics="1"][data-tab="music"] #panel-music .now-card { flex: 0 0 auto; }
  html[data-lyrics="1"][data-tab="music"] #panel-music #queue-card {
    flex: 0 1 auto; min-height: 0; max-height: 30%; display: flex; flex-direction: column; overflow: hidden;
  }
  html[data-lyrics="1"][data-tab="music"] #panel-music #queue-card .track-list { flex: 1 1 auto; min-height: 0; max-height: none; }
  html[data-lyrics="1"][data-tab="music"] #panel-music .lyrics-card { flex: 1 1 auto; min-height: 0; height: auto; }
  html[data-lyrics="1"][data-tab="music"] #panel-music .lyrics-list,
  html[data-lyrics="1"][data-tab="music"] #panel-music .lyrics-plain { flex: 1 1 auto; min-height: 0; max-height: none; }

  /* 6) 폴드 전용 컴팩트 하단 플레이어 바 — 정사각형 화면에서도 콘텐츠를 가리지 않는다 */
  .player-bar {
    grid-template-columns: minmax(0, 1fr) minmax(250px, 1.45fr) minmax(0, 0.85fr);
    gap: 8px; padding: 5px 16px 7px 10px;
    opacity: 1;
    transform: translate3d(0, 0, 0);
    transition: transform 260ms cubic-bezier(0.22, 1, 0.36, 1), opacity 220ms ease;
    will-change: transform;
  }
  /* Bot UI 15.5: 아래로 스크롤하면 폴드 하단 플레이어 바가 GPU transform 으로 화면 아래로 미끄러져 숨는다 (레이아웃 재배치 0) */
  html.fold-player-hidden .player-bar {
    transform: translate3d(0, 115%, 0);
    opacity: 0;
    pointer-events: none;
  }
  .pb-left { gap: 8px; }
  .pb-thumb { width: 36px; height: 36px; flex-basis: 36px; }
  .pb-title { font-size: 0.78rem; }
  .pb-uploader { font-size: 0.66rem; }
  .pb-center { gap: 2px; }
  .pb-controls { gap: 2px; }
  .pb-icon { width: 27px; height: 27px; }
  .pb-icon svg { width: 15px; height: 15px; }
  .play-btn { width: 31px; height: 31px; flex-basis: 31px; }
  .play-btn svg { width: 15px; height: 15px; }
  .pb-progress { gap: 6px; }
  .pb-time { font-size: 0.62rem; min-width: 24px; }
  .pb-right { gap: 2px; }
  .pb-right-row { gap: 5px; min-width: 0; flex-wrap: nowrap; }
  .pb-right input[type="range"] { width: 56px; min-width: 0; flex: 0 1 56px; }
  /* Bot UI 15.5: '100%' 음량 글씨가 오른쪽 끝에서 잘리지 않게 넉넉한 최소 폭 + 줄바꿈 금지 + 축소 금지 */
  .pb-vol { font-size: 0.66rem; min-width: 34px; white-space: nowrap; flex: 0 0 auto; }
  #volume-readout { white-space: nowrap; flex-shrink: 0; }
  .battery-warning { font-size: 0.6rem; padding: 1px 7px; }

  /* ── Bot UI 15.4: 폴드 접이식 내비게이션 레일 ↔ 리퀴드 글래스 드로어 (641~1024px 전용) ──
     html[data-fold-rail="collapsed"] = 왼쪽 64px 기둥만 보이는 세로 아이콘 레일 (기본값)
     html[data-fold-rail="open"]      = 같은 레이아웃이 min(300px, 38vw) 둥근 플로팅 드로어로 펼쳐진다.
     여닫기는 clip-path(오른쪽 끝) + 라벨 opacity 만 260ms 로 바뀐다 — translate3d 로 통째로 밀어내지 않아
     레일 아이콘(☰ · 뮤직 · 가사 · 소식 · 상태 · 관리 · 🔍)이 어느 프레임에도 사라지지 않고,
     같은 레이아웃 위에서 잘라 내기만 하므로 레이아웃 재배치(reflow)도 0.
     PC(≥1025px) · 휴대폰(≤640px)에는 이 규칙이 전혀 적용되지 않는다. */
  html[data-fold-rail="collapsed"] { --side-w: 64px; }
  html[data-fold-rail="open"] { --side-w: min(300px, 38vw); }

  /* 오른쪽 판은 항상 margin-left: 64px 고정 — 드로어를 여닫아도 재배치(reflow) 0 */
  html[data-fold-rail] .main-col {
    margin-left: 64px;
    transition: none;
  }
  /* 폴드 레일·드로어 공통 Liquid Glass 표면 — 열림과 접힘이 '같은 상자' 하나를 공유한다 */
  html[data-fold-rail] .sidebar {
    top: 10px; left: 0; bottom: calc(var(--player-h, 72px) + 10px);
    width: min(300px, 38vw); max-height: calc(100vh - var(--player-h, 72px) - 20px);
    padding: 10px 10px 72px 9px; gap: 6px; z-index: 40; align-items: stretch;
    border: 1px solid rgba(255,255,255,0.14); border-radius: 22px;
    background: rgba(24, 26, 32, var(--glass-alpha, 0.58));
    box-shadow: 0 20px 48px rgba(0,0,0,0.46), inset 0 1px 0 rgba(255,255,255,0.22);
    -webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    overflow-y: auto; overflow-x: hidden;
    -webkit-overflow-scrolling: touch; overscroll-behavior: contain; touch-action: pan-y;
    scrollbar-width: none;
    clip-path: inset(0 0 0 0 round 22px);
    -webkit-clip-path: inset(0 0 0 0 round 22px);
    transform: translate3d(10px, 0, 0);
    will-change: clip-path, transform;
    transition: clip-path 260ms cubic-bezier(0.22, 1, 0.36, 1), -webkit-clip-path 260ms cubic-bezier(0.22, 1, 0.36, 1), transform 260ms cubic-bezier(0.22, 1, 0.36, 1), border-radius 260ms cubic-bezier(0.22, 1, 0.36, 1);
  }
  [data-theme="light"][data-fold-rail] .sidebar {
    background: rgba(255, 255, 255, var(--glass-alpha, 0.62));
    border-color: rgba(255,255,255,0.72);
    box-shadow: 0 18px 44px rgba(15,23,42,0.18), inset 0 1px 0 rgba(255,255,255,0.9);
  }
  /* 열림 = 화면 왼쪽에서 10px 띄운 둥근 드로어 · 접힘 = 왼쪽 끝에 붙은 64px 레일 (오른쪽 끝만 잘라 낸다) */
  /* Bot UI 16.0: 펼친 드로어는 상태 막대·툴팁·카드·딤 배경(z 30)보다 항상 위(z 40) —
     유리는 유지하되 바탕 알파를 조금 올려(기본 +0.18) 밝은 흰 막대가 비쳐 보이지 않게 한다 */
  html[data-fold-rail="open"] .sidebar {
    clip-path: inset(0 0 0 0 round 22px);
    -webkit-clip-path: inset(0 0 0 0 round 22px);
    transform: translate3d(10px, 0, 0);
    border-radius: 22px;
    z-index: 40;
    background: rgba(24, 26, 32, calc(var(--glass-alpha, 0.58) + 0.18));
  }
  [data-theme="light"][data-fold-rail="open"] .sidebar {
    background: rgba(255, 255, 255, calc(var(--glass-alpha, 0.62) + 0.18));
  }
  html[data-fold-rail="collapsed"] .sidebar {
    clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);
    -webkit-clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0);
    transform: translate3d(0, 0, 0);
    border-radius: 0;
    overflow-y: hidden;
  }
  /* 펼침 전용 라벨 층(브랜드 · 프로필 · 설정 · 서버 · 안내) — 접히면 opacity 0 으로 함께 사라진다.
     메뉴 글씨(.nav-text)는 64px 기둥 바깥(x≈68px~)에 있어 clip-path 가장자리가 쓸고 지나가며 사라지고,
     그 안의 빨간 알림 점(.nav-dot)은 아이콘 모서리(x 33~42px)에 남아 접힌 레일에서도 계속 보인다. */
  html[data-fold-rail] .sidebar .brand,
  html[data-fold-rail] .sidebar .side-foot,
  html[data-fold-rail] .sidebar .side-label,
  html[data-fold-rail] .sidebar .guild-wrap,
  html[data-fold-rail] .sidebar .side-guide {
    opacity: 1;
    transition: opacity 260ms cubic-bezier(0.22, 1, 0.36, 1);
  }
  html[data-fold-rail="collapsed"] .sidebar .brand,
  html[data-fold-rail="collapsed"] .sidebar .side-foot,
  html[data-fold-rail="collapsed"] .sidebar .side-label,
  html[data-fold-rail="collapsed"] .sidebar .guild-wrap,
  html[data-fold-rail="collapsed"] .sidebar .side-guide {
    opacity: 0; pointer-events: none;
  }
  /* 접힌 레일에서는 아이콘 위 호버·탭 배경을 칠하지 않는다 — 하이라이트는 #nav-glass-pill 캡슐이 맡는다 */
  html[data-fold-rail="collapsed"] .sidebar .nav-btn:hover,
  html[data-fold-rail="collapsed"] .sidebar .nav-btn.active { background: transparent; }

  /* 폴드 뉴스·상태·관리 통계 카드도 같은 Liquid Glass 표면으로 맞춘다 */
  html[data-fold-rail] .content .news-list,
  html[data-fold-rail] .content .news-detail,
  html[data-fold-rail] .content .status-page,
  html[data-fold-rail] .content .stat-card {
    background: rgba(24, 26, 32, var(--glass-alpha, 0.58));
    border: 1px solid rgba(255,255,255,0.14);
    box-shadow: 0 8px 24px rgba(0,0,0,0.20), inset 0 1px 0 rgba(255,255,255,0.22);
    -webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
  }
  [data-theme="light"][data-fold-rail] .content .news-list,
  [data-theme="light"][data-fold-rail] .content .news-detail,
  [data-theme="light"][data-fold-rail] .content .status-page,
  [data-theme="light"][data-fold-rail] .content .stat-card {
    background: rgba(255, 255, 255, var(--glass-alpha, 0.62));
    border-color: rgba(255,255,255,0.72);
    box-shadow: 0 6px 20px rgba(15,23,42,0.06), inset 0 1px 0 rgba(255,255,255,0.9);
  }

  /* Bot UI 16.0: 플레이어 바가 내려가 숨은 뒤에도 레일·딤 배경이 화면 아래 끝까지 이어져 빈 띠가 남지 않는다 */
  html.fold-player-hidden .sidebar { bottom: 0; max-height: calc(100vh - 10px); max-height: calc(100dvh - 10px); }
  html.fold-player-hidden .fold-rail-backdrop { bottom: 0; }
  /* ☰ 토글 버튼 — 레일 왼쪽 64px 기둥 맨 위, 열림·접힘 모두 같은 자리 (탭 파란 사각 플래시 제거) */
  .fold-rail-toggle {
    display: inline-flex; align-items: center; justify-content: center;
    width: 44px; height: 44px; flex: 0 0 44px; padding: 0; margin: 0; align-self: flex-start;
    appearance: none; border: 0; border-radius: 50%; background: transparent; color: var(--text);
    font-size: 19px; line-height: 1; cursor: pointer; text-shadow: none;
    order: -1; transition: background-color 0.18s ease, transform 0.18s ease;
    -webkit-tap-highlight-color: transparent;
  }
  .fold-rail-toggle:hover { background: var(--surface-hover); }
  .fold-rail-toggle:active { transform: scale(0.94); }
  html[data-theme="light"] .fold-rail-toggle { color: #0f172a; }
  html[data-fold-rail="collapsed"] .fold-rail-toggle:hover { background: transparent; }

  /* Bot UI 15.3: 펼침 드로어 뒤 딤 배경 — opacity 로만 페이드(240ms). 탭하면 닫히고,
     세로 스크롤은 JS 터치 포워딩으로 오른쪽 판에 그대로 전달된다 (touch-action: none 은 브라우저 팬과의 경쟁을 막는다) */
  .fold-rail-backdrop {
    display: block; position: fixed; inset: 0 0 var(--player-h, 72px) 0; z-index: 30;
    background: rgba(0, 0, 0, 0.34); opacity: 0; pointer-events: none;
    transition: opacity 240ms ease;
    touch-action: none; overscroll-behavior: contain;
    -webkit-tap-highlight-color: transparent;
  }
  html[data-theme="light"] .fold-rail-backdrop { background: rgba(15, 23, 42, 0.26); }
  html[data-fold-rail="open"] .fold-rail-backdrop { opacity: 1; pointer-events: auto; }

  /* 레일 맨 아래 🔍 — 접힘에서는 검색 알약 자리에 44px 원형 아이콘 하나, 누르면 드로어가 열리며 검색창 포커스.
     (열림 ↔ 접힘의 폭 변화는 .topbar .search-shell 의 width 를 따라 260ms 동안 함께 줄어든다) */
  html[data-fold-rail="collapsed"] .topbar .search-shell .search-form { display: none; }
  .fold-rail-search {
    display: none; align-items: center; justify-content: center;
    width: 44px; height: 44px; flex: 0 0 44px; padding: 0; margin: 0;
    appearance: none; border: 1px solid rgba(255,255,255,0.14); border-radius: 50%; cursor: pointer;
    background: rgba(24, 26, 32, var(--glass-alpha, 0.58)); color: #f2f4f8; line-height: 1;
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.22), 0 6px 16px rgba(0,0,0,0.28);
    -webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45);
    transform: translate3d(0, 0, 0);
    transition: transform 260ms cubic-bezier(0.22, 1, 0.36, 1);
    -webkit-tap-highlight-color: transparent;
  }
  .fold-rail-search svg { width: 20px; height: 20px; stroke-width: 1.8; }
  html[data-theme="light"] .fold-rail-search { color: #1c1e24; }
  html[data-fold-rail="collapsed"] .fold-rail-search { display: inline-flex; }
  /* Bot UI 16.0: 플레이어 바가 아래로 숨는 만큼 바닥의 🔍 아이콘도 같은 속도로 아래 끝(14px)까지 내려와 빈 자리가 어색하지 않다 */
  html.fold-player-hidden .fold-rail-search { transform: translate3d(0, var(--player-h, 72px), 0); }
  html[data-theme="light"] .fold-rail-search {
    background: rgba(255, 255, 255, var(--glass-alpha, 0.62));
    border-color: rgba(255,255,255,0.72);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.9), 0 4px 12px rgba(15,23,42,0.12);
  }
  /* 닫히는 260ms 동안에는 검색 알약이 레일 폭까지 함께 줄어든 뒤 🔍 원형 버튼으로 바뀐다 (아이콘이 튀지 않게) */
  html[data-fold-rail="collapsed"][data-fold-rail-transition="closing"] .topbar .search-shell .search-form { display: flex; }
  html[data-fold-rail="collapsed"][data-fold-rail-transition="closing"] .fold-rail-search { display: none; }

  html[data-fold-rail="open"] .topbar .search-shell .search-results-panel { left: calc(var(--side-w) + 26px); }

}

/* ── Bot UI 15.1: 데스크톱·폴드(>640px) — 바깥 앱 셸을 화면에 고정하고 오른쪽 콘텐츠 판만 스크롤한다.
   왼쪽 사이드바(계정 · ⚙️ 설정)가 페이지와 함께 흔들리거나 튕기지 않는다. */
@media (min-width: 641px) {
  html, body { height: 100%; overflow: hidden; }
  .app { height: 100vh; height: 100dvh; min-height: 0; overflow: hidden; }
  .main-col { height: 100vh; height: 100dvh; min-height: 0; overflow: hidden; }
  .content { flex: 1 1 auto; min-height: 0; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; -webkit-overflow-scrolling: touch; }
}

/* ── 휴대폰 (≤ 640px): 전용 모바일 UI ── */
@media (max-width: 640px) {
  :root { --player-h: 0px; }
  .sidebar { display: none; }
  /* Bot UI 16.3: 맨 아래 카드가 멈춤 미니플레이어·하단 탭 바 밑으로 걸치지 않게 하단 여백을 200px 로 늘린다 */
  .main-col { margin-left: 0; padding-bottom: calc(200px + env(safe-area-inset-bottom, 0px)); }

  /* 헤더: 콤팩트 */
  .mobile-header {
    display: flex; align-items: center; gap: 8px; padding: 8px 12px 6px;
    background: var(--surface-header); position: sticky; top: 0; z-index: 22; box-shadow: inset 0 1px 0 rgba(255,255,255,0.28);
  }
  .mobile-header .avatar { width: 32px; height: 32px; flex-basis: 32px; font-size: 15px; }
  .mh-title { font-size: 0.95rem; font-weight: 800; letter-spacing: -0.01em; white-space: nowrap; min-width: 0; overflow: hidden; text-overflow: ellipsis; flex: 0 1 auto; }
  .mh-guild { margin-left: auto; width: auto; max-width: 46vw; height: 32px; padding: 4px 10px; border-radius: 999px; font-size: 0.76rem; background: var(--card); border-color: transparent; }

  /* 검색·음성 바: 얇게 */
  .topbar {
    position: sticky; top: 46px; z-index: 21; flex-direction: column; align-items: stretch; gap: 6px;
    padding: 6px 12px 8px; background: var(--surface-topbar-solid); border-bottom: 0;
  }
  .search-form { flex: 0 0 auto; width: 100%; gap: 6px; }
  .search-shell { flex: 0 0 auto; width: 100%; }
  .search-input { height: 38px; border-radius: 999px; padding: 0 14px; font-size: 0.84rem; background: var(--card); border-color: transparent; }
  .search-form .btn-white { height: 38px; border-radius: 999px; padding: 0 14px; font-size: 0.82rem; }
  .search-shell.is-open .search-input {
    border-top-left-radius: 999px; border-top-right-radius: 0; border-bottom-left-radius: 0; border-bottom-right-radius: 0;
    background: var(--card-3); border-color: var(--border-strong);
  }
  .search-shell.is-open .search-form .btn-white {
    border-top-right-radius: 999px; border-top-left-radius: 0; border-bottom-left-radius: 0; border-bottom-right-radius: 0;
  }
  .search-results-panel { padding: 8px 10px 10px; max-width: 100%; }
  .search-results-panel .track-list { max-height: min(46vh, 320px); }
  .voice-controls { flex: 0 0 auto; width: 100%; gap: 6px; }
  .voice-controls .select { flex: 1 1 auto; max-width: none; min-width: 0; width: auto; height: 36px; border-radius: 10px; font-size: 0.8rem; background: var(--card); border-color: transparent; }
  .voice-controls .btn-ghost { height: 36px; border-radius: 10px; padding: 0 12px; font-size: 0.8rem; border-color: transparent; background: var(--card); }

  /* 콘텐츠: 중첩 박스 없이 플랫한 섹션 (미묘한 배경 차 + 여백) */
  .content { padding: 8px 10px 22px; gap: 10px; }
  .panel { gap: 10px; }
  .card { padding: 10px; border-radius: 12px; border-color: var(--glass-edge); background: var(--surface-card); }
  .card-head { margin-bottom: 6px; gap: 8px; }
  .card-head h2 { font-size: 0.82rem; }
  .card-head .count { font-size: 0.72rem; }
  .empty { font-size: 0.8rem; padding: 4px 2px; }
  .btn-text { min-height: 36px; padding: 6px 8px; font-size: 0.78rem; }

  /* Bot UI 13.4/16.3: NOW PLAYING 모바일 — 아트 84px · 스피커 배지 24px · 여유 있는 14px 16px 카드 · 15px 제목 */
  .now-card { flex-direction: row; align-items: center; gap: 14px; padding: 14px 16px; }
  .now-art {
    width: 84px; height: 84px; flex: 0 0 84px; aspect-ratio: 1 / 1; max-height: none;
    border-radius: 14px; font-size: 26px; align-self: auto;
  }
  .speaker-badge { right: 3px; bottom: 3px; width: 24px; height: 24px; }
  .speaker-badge svg { width: 11px; height: 11px; }
  /* Bot UI 16.3: 앨범아트가 없을 때 보라색 음표가 스피커 배지와 겹치지 않게 살짝 왼쪽 위로 */
  .now-art #now-art-fallback { transform: translate(-4px, -5px); }
  .now-info { min-width: 0; flex: 1 1 auto; }
  .now-pill { font-size: 0.62rem; padding: 4px 9px; gap: 5px; }
  .now-pill::before { width: 5px; height: 5px; }
  .now-title { font-size: 15px; margin: 6px 0 2px; line-height: 1.3; }
  .now-uploader { font-size: 12px; }
  .now-requester { font-size: 11.5px; margin-top: 4px; }

  /* 검색 결과·대기열 */
  .btn-add { min-height: 36px; padding: 7px 12px; font-size: 0.78rem; border-radius: 9px; }
  .track-list { gap: 2px; }
  .track-row { padding: 6px 2px; gap: 9px; }
  .thumb { width: 36px; height: 36px; flex-basis: 36px; border-radius: 6px; }
  .thumb.sm { width: 36px; height: 36px; flex-basis: 36px; }
  .row-title { font-size: 0.78rem; }
  .row-sub { font-size: 0.66rem; margin-top: 1px; }
  /* Bot UI 13.4: 대기열 빼기 버튼을 28×28 보더리스 톤 아이콘으로 — 곡 제목이 훨씬 넓게 보인다 */
  .btn-x { width: 28px; height: 28px; flex-basis: 28px; }
  .track-row .btn-x {
    width: 28px; height: 28px; flex: 0 0 28px; padding: 0; font-size: 13px; line-height: 1; border-radius: 999px;
    background-image: none; background-color: var(--surface-tint); border-color: transparent; box-shadow: none; color: var(--muted);
  }
  /* Bot UI 13.4: 대기열 헤더의 나가기·비우기 알약을 더 납작하고 작게 */
  .card-head-right { gap: 5px; }
  .card-head-right .btn-text { padding: 5px 11px; font-size: 12px; line-height: 1.3; min-height: 0; }

  /* 상태·관리 — Bot UI 16.3: 통계 4칸 2×2 그리드에 여유 패딩 12px 13px · 읽기 좋은 보조 글씨 11.5px */
  .stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 9px; }
  .stat-card { padding: 12px 13px; border-radius: 12px; border-color: transparent; }
  .stat-card h3 { font-size: 0.74rem; margin-bottom: 4px; }
  .stat-card .big { font-size: clamp(16px, 2.2vw, 22px); line-height: 1.2; }
  .stat-card .sub { font-size: 11.5px; line-height: 1.35; }
  .stat-card .bar { height: 4px; margin: 6px 0 2px; }
  .sub { font-size: 0.74rem; }
  .panel-head { padding: 2px 2px 0; }
  .panel-head h2 { font-size: 0.95rem; }
  .gate-card { max-width: none; margin: 4px 0 0; text-align: left; padding: 16px 14px; border-color: transparent; }
  .gate-icon { width: 44px; height: 44px; margin: 0 0 10px; font-size: 20px; }
  .gate-lead { font-size: 0.86rem; margin-bottom: 12px; }
  .gate-form { flex-direction: column; gap: 6px; }
  .gate-form input { height: 42px; border-radius: 10px; font-size: 0.9rem; }
  .gate-form .btn-white { width: 100%; height: 42px; border-radius: 10px; font-size: 0.86rem; }
  .row .btn-white, .row .btn-ghost { flex: 1 1 auto; min-height: 42px; font-size: 0.86rem; border-radius: 10px; }
  .chip { padding: 6px 10px; font-size: 0.76rem; }
  .status-player { flex-direction: column; gap: 2px; font-size: 0.8rem; padding: 8px 10px; }
  .status-page { padding: 14px 14px 16px; border-radius: 16px; gap: 14px; }
  .st-title { font-size: 1.3rem; }
  .st-metrics { grid-template-columns: 1fr; gap: 8px; }
  .st-metric { padding: 12px 14px; border-radius: 12px; }
  .st-value { font-size: 1.3rem; }
  .st-bars { height: 52px; padding: 8px 8px; padding-bottom: 4px; gap: 3px; overflow-x: auto; overflow-y: hidden; -webkit-overflow-scrolling: touch; overscroll-behavior-x: contain; scrollbar-width: none; touch-action: pan-x; }
  .st-bars::-webkit-scrollbar { display: none; }
  .st-bar { min-width: 6px; flex: 0 0 6px; border-radius: 2px; }
  .st-legend { gap: 8px 12px; font-size: 0.74rem; }
  .hint { font-size: 0.72rem; }

  /* 데스크톱 하단 플레이어 바 대신 모바일 미니플레이어 + 시트 */
  .player-bar { display: none; }
  .toast { bottom: calc(118px + env(safe-area-inset-bottom, 0px)); font-size: 0.78rem; padding: 7px 12px; border-radius: 10px; max-width: min(90vw, 380px); }

  /* 하단 탭 바: 항상 최상단(z 50) — 미니플레이어(49)는 아래로 빨려 들어간다 */
  .mobile-tabbar {
    display: flex; position: fixed; left: 0; right: 0; bottom: 0; z-index: 50;
    height: calc(54px + env(safe-area-inset-bottom, 0px)); padding-bottom: env(safe-area-inset-bottom, 0px);
    background: var(--surface-tabbar); border-top: 1px solid var(--glass-edge);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), 0 -8px 24px rgba(0,0,0,0.20);
    pointer-events: auto; touch-action: pan-y;
  }
  /* Bot UI 13.0: 모바일 하단 탭 바에서 손가락을 따라 미끄러지는 Liquid Glass 알약 */
  .mtab-glass-pill {
    position: absolute; top: 5px; left: 0; width: 48px; height: 42px; border-radius: 14px; z-index: 0; pointer-events: none;
    background: linear-gradient(135deg, rgba(255,255,255,0.22) 0%, rgba(255,255,255,0.08) 100%);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.36), inset 0 -1px 0 rgba(255,255,255,0.08), inset 0 0 0 1px rgba(255,255,255,0.16), 0 6px 16px rgba(0,0,0,0.30);
    opacity: 0; transform: translate3d(0, 0, 0);
    transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.2s ease;
  }
  .mtab-glass-pill.is-ready { opacity: 1; }
  .mtab-glass-pill.is-dragging { transition: none; opacity: 1; }
  [data-theme="light"] .mtab-glass-pill {
    background: linear-gradient(135deg, rgba(15,23,42,0.09) 0%, rgba(15,23,42,0.04) 100%);
    border: 1px solid rgba(15,23,42,0.11);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.90), 0 6px 16px rgba(15,23,42,0.10);
  }
  .mtab {
    appearance: none; border: 0; background: transparent; flex: 1 1 0; display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 2px; color: var(--muted-2); font-size: 0.64rem;
    font-weight: 700; cursor: pointer; position: relative; z-index: 1; min-height: 44px; white-space: nowrap;
    -webkit-tap-highlight-color: transparent; touch-action: pan-y;
  }
  .mtab svg { width: 20px; height: 20px; }
  .mtab.active { color: var(--lg-ink); }
  .mtab svg, .mtab span { position: relative; z-index: 1; }
  .mtab.active svg { color: var(--lg-ink); }

  /* 플로팅 미니플레이어: 얇게(≈52px) + 스크롤 시 탭 바 속으로 빨려 들어가는 애니메이션 */
  .mini-player {
    display: block; position: fixed; left: 8px; right: 8px; z-index: 49;
    bottom: calc(60px + env(safe-area-inset-bottom, 0px));
    background: var(--surface-mini); border: 1px solid var(--glass-edge); border-radius: 12px;
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), inset 0 -1px 0 rgba(255,255,255,0.05), inset 0 0 0 1px rgba(255,255,255,0.05), var(--shadow-mini); overflow: hidden; cursor: pointer;
    -webkit-tap-highlight-color: transparent;
    transform-origin: center bottom;
    transform: translateY(0) scale(1); opacity: 1; pointer-events: auto;
    transition: transform 0.38s cubic-bezier(0.32, 0.72, 0, 1), opacity 0.26s ease;
  }
  .mini-player.is-hidden {
    transform: translateY(calc(100% + 20px)) scale(0.90);
    opacity: 0; pointer-events: none;
  }
  .mini-progress { position: absolute; left: 0; top: 0; right: 0; height: 2px; background: var(--track-bg); }
  .mini-progress-fill { height: 100%; width: 100%; background: var(--white); transform: scaleX(0); transform-origin: left center; }
  .mini-inner { display: flex; align-items: center; gap: 8px; padding: 7px 8px 6px; min-width: 0; }
  .mini-player .pb-thumb { width: 36px; height: 36px; flex: 0 0 36px; border-radius: 7px; font-size: 14px; }
  .mini-player .pb-title { font-size: 0.8rem; }
  .mini-player .pb-uploader { font-size: 0.68rem; margin-top: 1px; }
  .mini-btn {
    appearance: none; border: 0; background: transparent; color: var(--text); width: 38px; height: 38px;
    border-radius: 50%; display: inline-flex; align-items: center; justify-content: center; cursor: pointer; flex: 0 0 38px;
  }
  .mini-btn svg { width: 19px; height: 19px; }
  .mini-btn:disabled { opacity: 0.35; cursor: default; }
  .mini-play { background: var(--white); color: var(--ink); width: 34px; height: 34px; flex-basis: 34px; }
  .mini-play svg { width: 16px; height: 16px; }

  /* Bot UI 13.5: 모바일 상단 크롬 — 인라인 검색창을 숨겨 봇 헤더 + 음성 채널 행만 깔끔하게 남긴다 */
  .topbar .search-shell { display: none; }
  .topbar { padding: 4px 12px 8px; }

  /* Bot UI 13.5: 오른쪽 아래 떠 있는 원형 Liquid Glass 검색 버튼 (미니플레이어·탭 바 위) */
  .mobile-search-fab {
    display: flex; align-items: center; justify-content: center;
    position: fixed; right: 16px; bottom: calc(124px + env(safe-area-inset-bottom, 0px)); z-index: 52;
    width: 54px; height: 54px; padding: 0; border-radius: 50%;
    appearance: none; cursor: pointer; color: var(--lg-ink);
    background-color: transparent; background-image: var(--lg-bg);
    border: 1px solid var(--lg-border);
    box-shadow: var(--lg-rim), 0 10px 26px rgba(0,0,0,0.28);
    -webkit-tap-highlight-color: transparent; touch-action: manipulation;
    transition: transform var(--motion-dur, 300ms) var(--ease-spring), translate var(--motion-dur, 300ms) var(--ease-spring), opacity 0.2s ease;
  }
  .mobile-search-fab svg { width: 23px; height: 23px; }
  .mobile-search-fab:active { transform: scale(var(--motion-scale-from, 0.94)); }
  #mini-player.is-hidden ~ .mobile-search-fab { translate: 0 56px; }
  html[data-msearch="1"] .mobile-search-fab { opacity: 0; pointer-events: none; }
  /* Bot UI 14.5: 🔍 검색 플로팅 버튼은 뮤직 탭에서만 — 소식·상태·관리 탭의 버튼(+ 추가 등)을 가리지 않는다 */
  html:not([data-tab="music"]) .mobile-search-fab { display: none !important; }

  /* Bot UI 13.5: 전체 화면 모바일 검색 오버레이 — 상단 뒤로가기 · 가운데 결과/최근 검색 · 하단 입력 알약 */
  html[data-msearch="1"], html[data-msearch="1"] body { overflow: hidden; }
  html[data-msearch="1"] .toast { z-index: 70; bottom: calc(118px + var(--msearch-kb, 0px) + env(safe-area-inset-bottom, 0px)); }
  .mobile-search-overlay {
    display: flex; flex-direction: column;
    position: fixed; left: 0; right: 0; top: 0; bottom: 0; z-index: 64;
    background: var(--surface-search-overlay);
    padding-top: env(safe-area-inset-top, 0px);
    opacity: 0; visibility: hidden; pointer-events: none;
    transform: translate3d(0, 14px, 0);
    transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.22s ease, visibility 0s linear var(--motion-dur, 300ms);
    contain: layout paint;
  }
  .mobile-search-overlay.open {
    opacity: 1; visibility: visible; pointer-events: auto; transform: translate3d(0, 0, 0);
    transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.2s ease, visibility 0s;
  }
  .msearch-top { flex: 0 0 auto; display: flex; align-items: center; gap: 6px; padding: 10px 12px 8px; }
  .msearch-back, .msearch-clear {
    appearance: none; border: 0; background: transparent; color: var(--text);
    width: 44px; height: 44px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center;
    font-size: 15px; cursor: pointer; -webkit-tap-highlight-color: transparent; touch-action: manipulation;
    transition: transform var(--motion-dur, 300ms) var(--ease-spring), background-color 0.2s ease;
  }
  .msearch-back svg { width: 24px; height: 24px; }
  .msearch-back:active, .msearch-clear:active { transform: scale(var(--motion-scale-from, 0.94)); background: var(--surface-tint); }
  .msearch-clear { margin-left: auto; color: var(--muted); }
  .msearch-title { font-size: 1.02rem; font-weight: 700; letter-spacing: -0.01em; color: var(--text); margin: 0; }
  .msearch-body {
    flex: 1 1 auto; min-height: 0; overflow-y: auto; overscroll-behavior: contain;
    -webkit-overflow-scrolling: touch;
    padding: 4px 16px calc(28px + var(--msearch-kb, 0px) + env(safe-area-inset-bottom, 0px));
  }
  .msearch-recent { display: flex; flex-direction: column; gap: 8px; }
  .msearch-recent.is-empty { min-height: 52vh; justify-content: center; }
  .msearch-recent-title { font-size: 0.78rem; font-weight: 800; color: var(--muted-2); letter-spacing: 0.01em; padding: 4px 2px; }
  .msearch-recent-list { display: flex; flex-direction: column; gap: 2px; }
  .msearch-recent-row { display: flex; align-items: center; gap: 6px; min-width: 0; }
  .msearch-recent-hit {
    flex: 1 1 auto; min-width: 0; appearance: none; border: 0; background: transparent; color: var(--text);
    display: flex; align-items: center; gap: 10px; padding: 11px 4px; text-align: left; font-size: 0.9rem;
    cursor: pointer; border-radius: 10px; -webkit-tap-highlight-color: transparent;
  }
  .msearch-recent-hit:active { background: var(--surface-tint); }
  .msearch-recent-hit svg { width: 16px; height: 16px; flex: 0 0 16px; color: var(--muted-2); }
  .msearch-recent-term { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .msearch-recent-del {
    appearance: none; border: 0; background: transparent; color: var(--muted-2);
    width: 36px; height: 36px; flex: 0 0 36px; border-radius: 50%; font-size: 13px; cursor: pointer;
    -webkit-tap-highlight-color: transparent;
  }
  .msearch-recent-del:active { background: var(--surface-tint); }
  .msearch-empty { text-align: center; color: var(--muted-2); font-size: 0.92rem; font-weight: 500; margin: 0; padding: 8px 12px; }
  .msearch-results-wrap { display: flex; flex-direction: column; gap: 6px; }
  .msearch-results-head { margin: 2px 2px 0; }
  .msearch-results-head h3 { font-size: 0.82rem; margin: 0; }
  .msearch-results { min-height: 120px; }
  .msearch-results.is-loading { opacity: 0.5; pointer-events: none; transition: opacity 0.15s ease; }
  .msearch-dock {
    flex: 0 0 auto; position: relative; z-index: 2;
    padding: 8px 14px calc(12px + env(safe-area-inset-bottom, 0px));
    transform: translate3d(0, calc(-1 * var(--msearch-kb, 0px)), 0);
    transition: transform 0.18s ease;
  }
  .msearch-pill {
    display: flex; align-items: center; gap: 4px;
    height: 52px; padding: 0 6px 0 18px; border-radius: 999px;
    background: var(--surface-search-pill);
    border: 1px solid var(--glass-edge);
    box-shadow: inset 0 1px 0 rgba(255,255,255,0.34), 0 10px 26px rgba(0,0,0,0.26);
  }
  .msearch-input {
    flex: 1 1 auto; min-width: 0; height: 44px; border: 0; background: transparent; color: var(--text);
    font-size: 1rem; font-weight: 500; padding: 0; outline: none;
  }
  .msearch-input::placeholder { color: var(--muted-2); }
  .msearch-input::-webkit-search-cancel-button, .msearch-input::-webkit-search-decoration { -webkit-appearance: none; appearance: none; }
  .msearch-submit {
    appearance: none; flex: 0 0 42px; width: 42px; height: 42px; border-radius: 50%;
    display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
    background-color: transparent; background-image: var(--lg-bg); color: var(--lg-ink); border: 1px solid var(--lg-border);
    box-shadow: var(--lg-rim);
    transition: transform var(--motion-dur, 300ms) var(--ease-spring);
    -webkit-tap-highlight-color: transparent; touch-action: manipulation;
  }
  .msearch-submit svg { width: 19px; height: 19px; }
  .msearch-submit:active { transform: scale(var(--motion-scale-from, 0.94)); }

  /* 시트/백드롭: 닫혀 있을 때는 어떤 클릭도 가로채지 않는다 */
  .sheet-backdrop { display: block; position: fixed; inset: 0; z-index: 60; background: var(--backdrop); opacity: 0; pointer-events: none; transition: opacity 0.25s ease; }
  .sheet-backdrop.open { opacity: 1; pointer-events: auto; }
  .now-sheet {
    display: flex; flex-direction: column; gap: 8px; position: fixed; left: 0; right: 0; bottom: 0; z-index: 61;
    max-height: 88vh; overflow-y: auto; padding: 8px 16px calc(16px + env(safe-area-inset-bottom, 0px));
    contain: layout paint;
    background: var(--surface-sheet); border-top: 1px solid var(--glass-edge); border-radius: 20px 20px 0 0;
    transform: translateY(105%); opacity: 0; transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.22s ease, visibility 0s linear var(--motion-dur, 300ms);
    box-shadow: var(--glass-highlight), var(--shadow-sheet);
    pointer-events: none; visibility: hidden;
  }
  .now-sheet.open { transform: translateY(0); opacity: 1; pointer-events: auto; visibility: visible; transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.2s ease, visibility 0s; }
  .sheet-handle { appearance: none; border: 0; background: transparent; padding: 4px 0 2px; cursor: pointer; display: flex; justify-content: center; }
  .sheet-handle span { display: block; width: 42px; height: 4px; border-radius: 999px; background: var(--sheet-handle); }
  .sheet-art {
    position: relative; width: min(100%, 240px); aspect-ratio: 1 / 1; max-height: 240px; align-self: center;
    border-radius: 16px; overflow: hidden;
    background: var(--art-bg); border: 1px solid var(--border);
    display: flex; align-items: center; justify-content: center; color: var(--muted-2); font-size: 40px;
  }
  .sheet-art img { width: 100%; height: 100%; object-fit: cover; }
  .sheet-title { font-size: 1.05rem; font-weight: 800; line-height: 1.3; word-break: break-word; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
  .sheet-progress { width: 100%; }
  .sheet-controls { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; justify-items: center; gap: 4px; padding: 2px 0; width: 100%; }
  .sheet-controls .pb-side { display: flex; align-items: center; gap: 2px; }
  .sheet-controls .pb-side.left { justify-self: end; }
  .sheet-controls .pb-side.right { justify-self: start; }
  .sheet-controls .pb-icon { width: 42px; height: 42px; }
  .sheet-controls .pb-icon svg { width: 20px; height: 20px; }
  .sheet-controls .play-btn { width: 50px; height: 50px; flex-basis: 50px; }
  .sheet-controls .play-btn svg { width: 22px; height: 22px; }
  .sheet-volume { display: flex; align-items: center; gap: 10px; width: 100%; }
  .sheet-volume input[type="range"] { flex: 1 1 auto; accent-color: var(--white); height: 32px; }
  .sheet-leave { width: 100%; height: 42px; border-radius: 10px; margin-top: 0; }
}

/* ── Bot UI 12.0: 소식 탭 (삼성 멤버스 공지사항 스타일) ── */
.news-wrap { width: 100%; max-width: 760px; margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
.news-head { padding: 6px 4px 0; display: flex; align-items: baseline; justify-content: space-between; gap: 10px; }
.news-head h2 { font-size: 1.5rem; font-weight: 800; letter-spacing: -0.02em; }
.news-head .news-count { font-size: 0.78rem; color: var(--muted); font-weight: 600; }
.news-list { display: flex; flex-direction: column; background: var(--surface-card); border: 1px solid var(--glass-edge); border-radius: 18px; overflow: hidden; box-shadow: var(--glass-rim), 0 12px 32px rgba(0,0,0,0.24); }
.news-row { appearance: none; border: 0; background: transparent; color: var(--text); text-align: left; width: 100%; padding: 17px 20px 15px; cursor: pointer; display: flex; flex-direction: column; gap: 5px; border-bottom: 1px solid var(--border); transition: background 0.15s ease; contain: layout style; }
.news-row:last-child { border-bottom: 0; }
.news-row:hover { background: var(--surface-hover); }
.news-row-top { display: flex; align-items: center; gap: 8px; min-width: 0; }
.news-row-title { font-size: 0.95rem; font-weight: 500; line-height: 1.4; word-break: break-word; color: var(--muted); transition: color 0.25s ease; }
.news-row.unread .news-row-title { color: var(--text); font-weight: 800; }
.news-row-date { font-size: 0.76rem; color: var(--muted-2); font-variant-numeric: tabular-nums; padding-left: 15px; }
.news-row.unread .news-row-date { color: var(--muted); }
.news-tag { font-size: 0.64rem; font-weight: 800; padding: 2px 7px; border-radius: 999px; background: var(--surface-tint); color: var(--muted); white-space: nowrap; flex: 0 0 auto; }
.news-row.unread .news-tag { color: var(--text); }
.red-dot { display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--notice-red); flex: 0 0 7px; margin-left: 5px; vertical-align: middle; }
/* Bot UI 13.4: 소식 행의 안 읽은 점은 배지 바로 옆에 붙는 6px 인라인 점 (왼쪽 거터 없음) */
.news-row .row-dot { width: 6px; height: 6px; flex: 0 0 6px; margin-left: 0; }
.news-empty { padding: 28px 20px; text-align: center; color: var(--muted); font-size: 0.86rem; }
.news-detail { display: flex; flex-direction: column; gap: 12px; background: var(--surface-card); border: 1px solid var(--glass-edge); border-radius: 18px; padding: 18px 20px 22px; box-shadow: var(--glass-rim), 0 12px 32px rgba(0,0,0,0.24); }
.news-back { appearance: none; border: 0; background: transparent; color: var(--muted); font-weight: 700; font-size: 0.82rem; cursor: pointer; padding: 8px 18px; white-space: nowrap; align-self: flex-start; }
.news-back:hover { color: var(--text); }
.news-detail-badges { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.news-detail-badge { display: inline-flex; align-items: center; padding: 4px 10px; border-radius: 999px; background: var(--surface-tint); border: 1px solid var(--border); font-size: 0.72rem; font-weight: 800; color: var(--text); }
.news-detail-title { font-size: 1.12rem; font-weight: 800; line-height: 1.38; letter-spacing: -0.01em; word-break: break-word; }
.news-detail-date { font-size: 0.8rem; color: var(--muted); }
.news-detail-body { font-size: 0.9rem; line-height: 1.65; color: var(--text); white-space: pre-wrap; word-break: break-word; }
.news-detail-list { margin: 2px 0 0; padding-left: 18px; display: flex; flex-direction: column; gap: 8px; font-size: 0.9rem; line-height: 1.55; }
.news-detail-list li { word-break: break-word; }
/* Bot UI 15.4: 소식 글 안의 `코드` 조각은 작은 배지로, **굵게**는 굵은 글씨로 — innerHTML 없이 만든 안전한 노드에만 입힌다 */
.news-code {
  display: inline-block; padding: 1px 6px; margin: 0 1px; border-radius: 7px;
  background: var(--surface-tint); border: 1px solid var(--border); color: var(--text);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.86em; line-height: 1.45;
  word-break: break-word;
}
.news-strong { font-weight: 800; color: var(--text); }
[data-theme="light"] .news-strong { color: #0f172a; }
[data-theme="light"] .news-code { background: rgba(15,23,42,0.05); border-color: rgba(15,23,42,0.10); color: #0f172a; }
/* Bot UI 13.4: 모바일 소식 행 — 왼쪽 점 거터 없이 배지 옆 6px 인라인 점 + 컴팩트 여백으로 전체 폭을 쓴다 */
@media (max-width: 640px) {
  .news-row { padding: 10px 12px; gap: 6px; }
  .news-row-top { gap: 6px; }
  .news-row-date { padding-left: 0; }
  .news-row .row-dot { width: 6px; height: 6px; flex: 0 0 6px; margin-left: 0; }
}

/* ── Bot UI 12.0: 사이드바 계정 · ⚙️ 설정 버튼 ── */
.side-account { display: flex; align-items: center; gap: 8px; padding: 4px 2px 8px; min-width: 0; }
.side-account .avatar { width: 28px; height: 28px; flex-basis: 28px; font-size: 13px; }
.side-account-meta { min-width: 0; flex: 1 1 auto; }
.side-account-name { font-size: 0.8rem; font-weight: 800; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.side-account-sub { font-size: 0.66rem; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 1px; }
.side-settings-btn { appearance: none; display: flex; align-items: center; gap: 8px; width: 100%; padding: 8px 10px; margin-bottom: 6px; border-radius: 10px; border: 1px solid var(--lg-border); background: var(--lg-bg); color: var(--lg-ink); font-size: 0.84rem; font-weight: 700; cursor: pointer; text-align: left; white-space: nowrap; box-shadow: var(--lg-rim); background-size: 180% 180%; background-position: 0% 0%; transition: background-position 0.5s var(--ease-spring), box-shadow 0.24s ease, transform var(--motion-dur, 300ms) var(--ease-spring); }
.side-settings-btn:hover { background-image: var(--lg-bg-hover); background-position: 100% 100%; box-shadow: inset 0 1px 0 rgba(255,255,255,0.42), inset 0 -1px 0 rgba(255,255,255,0.08), inset 0 0 0 1px rgba(255,255,255,0.12), 0 8px 20px rgba(0,0,0,0.28); }
.mh-settings { appearance: none; display: inline-flex; border: 0; background: var(--card); color: var(--text); width: 38px; height: 38px; border-radius: 50%; font-size: 17px; cursor: pointer; flex: 0 0 38px; align-items: center; justify-content: center; padding: 0; touch-action: manipulation; -webkit-tap-highlight-color: transparent; }
/* Bot UI 15.2: 사이드바 ⚙️ 설정 버튼은 무채색 라인 기어 SVG — PC·휴대폰에서는 16px 인라인 아이콘 */
.side-settings-btn svg { width: 16px; height: 16px; flex: 0 0 16px; }

/* ── Bot UI 12.0: ⚙️ 설정 모달 (테마 · 배경 효과 · 애니메이션 느낌 · 계정 · 로그아웃) ── */
.settings-backdrop { position: fixed; inset: 0; z-index: 70; background: var(--backdrop); opacity: 0; pointer-events: none; transition: opacity 0.22s ease; }
.settings-backdrop.open { opacity: 1; pointer-events: auto; }
.settings-modal { position: fixed; z-index: 71; left: 50%; top: 50%; transform: translate(-50%, -46%) scale(var(--motion-scale-from, 0.98)); width: min(92vw, 460px); max-height: min(88dvh, 760px); overflow-y: auto; -webkit-overflow-scrolling: touch; overscroll-behavior: contain; background: var(--settings-modal-bg, rgba(14, 17, 24, 0.81)); color: var(--text); border: 1px solid var(--glass-edge); border-radius: 20px; padding: 18px 18px 26px; box-shadow: var(--glass-rim), var(--shadow-sheet); backdrop-filter: none; -webkit-backdrop-filter: none; opacity: 0; pointer-events: none; visibility: hidden; transition: opacity 0.22s ease, transform var(--motion-dur, 300ms) var(--ease-spring), visibility 0s linear var(--motion-dur, 300ms); }
/* Bot UI 16.0: 설정 카드 스크롤 영역 — 로그아웃 버튼까지 항상 스크롤로 닿는다 */
.settings-card { max-height: min(88dvh, 760px); overflow-y: auto; -webkit-overflow-scrolling: touch; overscroll-behavior: contain; }
/* Bot UI 15.0/16.0: 설정 모달은 유리 투명도(--settings-modal-bg · --surface-modal)와 유리 블러를 따라가되 바탕 베일을 합쳐 글자 대비를 지킨다 */
[data-theme="light"] .settings-modal { background: var(--settings-modal-bg, rgba(255, 255, 255, 0.91)); }
/* Bot UI 15.0: PC(≥900px)는 넓은 2열 그리드 — 왼쪽 테마·배경 효과 / 오른쪽 가사 스타일·재생 전환·애니메이션·성능 */
.settings-grid { display: flex; flex-direction: column; }
.settings-col { display: flex; flex-direction: column; min-width: 0; }
.settings-col > .settings-section:first-child { border-top: 1px solid var(--border); }
@media (min-width: 900px) {
  .settings-modal { width: min(820px, 92vw); max-width: min(820px, 92vw); }
  .settings-grid { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 0 20px; align-items: start; }
}
/* Bot UI 15.0: 가사 스타일 — 색상 스와치 · 글씨 두께 세그먼트 · 크기 슬라이더 */
.lyric-swatches { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.lyric-swatch { appearance: none; width: 30px; height: 30px; border-radius: 50%; border: 2px solid var(--border-strong); padding: 0; cursor: pointer; background-color: #94a3b8; background-image: none; }
.lyric-swatch[data-lyric-color="auto"] { background-color: #64748b; background-image: linear-gradient(135deg, #ffffff 50%, #0f172a 50%); }
.lyric-swatch.active { outline: 2px solid var(--text); outline-offset: 2px; }
.lyric-color-picker { width: 32px; height: 32px; border-radius: 50%; border: 2px solid var(--border-strong); padding: 0; background: transparent; cursor: pointer; }
#lyric-weight-seg { grid-template-columns: repeat(4, 1fr); }
#lyric-weight-seg .lyric-weight-opt { font-size: clamp(0.64rem, 0.9vw, 0.74rem); padding: 8px 2px; overflow: hidden; text-overflow: ellipsis; }
.lyric-style-hint { font-size: 0.7rem; color: var(--muted-2); line-height: 1.45; }
.settings-modal.open { opacity: 1; pointer-events: auto; visibility: visible; transform: translate(-50%, -50%) scale(1); transition: opacity 0.22s ease, transform var(--motion-dur, 300ms) var(--ease-spring), visibility 0s; }
/* Bot UI 14.2: 설정 모달이 실제로 열려 있을 때만 backdrop-filter — 닫힌(visibility: hidden) 상태엔 블러 레이어 0 */
.settings-modal.open:not(.is-closing) { backdrop-filter: var(--glass-blur); -webkit-backdrop-filter: var(--glass-blur); }
.settings-modal.is-closing { pointer-events: none; }
.settings-modal.is-closing { backdrop-filter: none; -webkit-backdrop-filter: none; }
.settings-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
.settings-head h2 { font-size: 1.05rem; font-weight: 800; }
.settings-close { appearance: none; border: 0; background: var(--surface-hover); color: var(--muted); width: 32px; height: 32px; border-radius: 50%; cursor: pointer; font-size: 0.9rem; }
.settings-close:hover { color: var(--text); background: var(--surface-hover-2); }
.settings-section { padding: 12px 0 14px; border-top: 1px solid var(--border); display: flex; flex-direction: column; gap: 10px; }
.settings-section h3 { font-size: 0.76rem; font-weight: 800; color: var(--muted); letter-spacing: 0.02em; }
/* Bot UI 13.2: iOS식 슬라이딩 세그먼트 — 트랙 위를 미끄러지는 Liquid Glass 캡슐 하나 (테마 · 애니메이션 느낌) */
.theme-seg {
  position: relative; display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px;
  background: var(--card-2); border: 1px solid var(--border); border-radius: 12px; padding: 4px;
  box-shadow: inset 0 1px 2px rgba(0,0,0,0.28), inset 0 1px 0 rgba(255,255,255,0.04);
}
.seg-glass-pill {
  position: absolute; left: 0; top: 4px; bottom: 4px; z-index: 0; width: 0; pointer-events: none;
  border-radius: 9px; background: var(--lg-bg); border: 1px solid var(--lg-border);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.34), inset 0 -1px 0 rgba(255,255,255,0.07), 0 4px 12px rgba(0,0,0,0.18);
  opacity: 0; transform: translate3d(0, 0, 0);
  transition: transform var(--motion-dur, 300ms) var(--ease-spring), opacity 0.18s ease;
}
.seg-glass-pill.is-ready { opacity: 1; }
.theme-opt, .motion-opt { position: relative; z-index: 1; appearance: none; border: 0; background: transparent; color: var(--muted); font-weight: 700; font-size: 0.82rem; padding: 9px 6px; border-radius: 9px; cursor: pointer; white-space: nowrap; transition: color 0.2s ease; }
.theme-opt:hover, .motion-opt:hover { color: var(--text); }
.theme-opt.active, .motion-opt.active { color: var(--lg-ink); font-weight: 800; }
.theme-opt:focus-visible, .motion-opt:focus-visible { outline: 2px solid rgba(255,255,255,0.45); outline-offset: 2px; }
/* Bot UI 12.5: 설정 모달의 배경 효과(블러 강도 · 배경 진하기) 슬라이더 */
.ambient-control { display: flex; flex-direction: column; gap: 6px; }
.ambient-control-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 0.8rem; font-weight: 700; color: var(--text); }
.ambient-value { font-size: 0.76rem; color: var(--muted); font-variant-numeric: tabular-nums; font-weight: 700; }
.ambient-range { width: 100%; accent-color: var(--white); cursor: pointer; }
.ambient-reset { align-self: flex-start; height: 32px; padding: 0 12px; font-size: 0.76rem; border-radius: 9px; }
.settings-account { display: flex; align-items: center; gap: 10px; min-width: 0; }
.settings-account-avatar { width: 40px; height: 40px; flex: 0 0 40px; border-radius: 50%; overflow: hidden; background: var(--avatar-bg); border: 1px solid var(--border-strong); display: flex; align-items: center; justify-content: center; font-size: 16px; }
.settings-account-avatar img { width: 100%; height: 100%; object-fit: cover; }
.settings-account-meta { min-width: 0; flex: 1 1 auto; }
.settings-account-name { font-size: 0.9rem; font-weight: 800; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.settings-account-sub { font-size: 0.74rem; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; margin-top: 2px; }
.settings-login { text-decoration: none; width: 100%; height: 40px; border-radius: 10px; }
.settings-logout { width: 100%; height: 40px; border-radius: 10px; }
.settings-note { font-size: 0.74rem; color: var(--muted-2); line-height: 1.5; }
.settings-foot { margin-top: 4px; padding-top: 10px; border-top: 1px solid var(--border); font-size: 0.72rem; color: var(--muted-2); text-align: center; }
/* ── Bot UI 15.2: 설정 창(#settings-modal) 글씨 키우기 — 접힌 폴드·PC에서도 누구나 쉽게 읽도록 (제목 19px · 섹션 14px · 조작부 13~14px · 설명 12.5px) ── */
#settings-modal .settings-head h2 { font-size: 19px; font-weight: 800; line-height: 1.25; }
#settings-modal .settings-section { gap: 11px; padding: 13px 0 15px; }
#settings-modal .settings-section h3 { font-size: 14px; font-weight: 800; color: var(--text); letter-spacing: 0.01em; line-height: 1.3; }
#settings-modal .ambient-control { gap: 7px; }
#settings-modal .ambient-control-head { font-size: 14px; font-weight: 700; line-height: 1.35; }
#settings-modal .ambient-value { font-size: 13px; }
#settings-modal .ambient-reset { height: 34px; padding: 0 14px; font-size: 13px; }
#settings-modal .theme-opt, #settings-modal .motion-opt { font-size: 14px; padding: 10px 6px; }
#settings-modal #lyric-weight-seg .lyric-weight-opt { font-size: 13px; padding: 10px 2px; }
#settings-modal .glass-toggle { padding: 12px 13px; }
#settings-modal .glass-toggle-title { font-size: 14px; }
#settings-modal .glass-toggle-desc { font-size: 12.5px; line-height: 1.45; }
#settings-modal .settings-account-name { font-size: 14.5px; }
#settings-modal .settings-account-sub { font-size: 12.5px; }
#settings-modal .settings-note, #settings-modal .motion-hint, #settings-modal .lyric-style-hint { font-size: 12.5px; line-height: 1.45; }
#settings-modal .settings-foot { font-size: 12.5px; }
#settings-modal .settings-login, #settings-modal .settings-logout { height: 44px; font-size: 14px; font-weight: 800; }
#settings-modal .settings-close { width: 36px; height: 36px; font-size: 15px; }

/* 라이트 테마 세부 보정 (모바일 규칙 뒤에 둬서 기존 선택자가 먼저 잡히게 한다) */
/* Bot UI 13.4: 라이트 모드 기본 앰비언트 진하기 0.32 → 0.20 + 부드러운 라이트 베일 */
[data-theme="light"] .ambient-layer.active { opacity: var(--ambient-opacity, 0.20); }
/* Bot UI 14.1: 라이트 모드 폴백 레이어 — CSS 블러 없는 원본 + 낮춘 불투명도 + 라이트 베일 */
[data-theme="light"] .ambient-layer.is-fallback.active { opacity: calc(var(--ambient-opacity, 0.20) * 0.78); }
[data-theme="light"] .ambient-scrim { background: rgba(241,245,249,0.45); }
[data-theme="light"] .ambient-bg.has-fallback .ambient-scrim { background: rgba(241,245,249,0.66); }
[data-theme="light"] .toast.error { color: #ffffff; }
/* Bot UI 13.4: 라이트 모드 72시간 막대 — 정상 가동은 애플 그린(#10b981), 재시작은 #cbd5e1, 기록 이전은 #e2e8f0 */
[data-theme="light"] .st-bar.st-online, [data-theme="light"] .st-swatch.online { background: #10b981; }
[data-theme="light"] .st-bar.st-unknown { background: #e2e8f0; }
[data-theme="light"] .st-bar.st-partial, [data-theme="light"] .st-swatch.partial { background: #cbd5e1; }
[data-theme="light"] .st-swatch.unknown { background: #e2e8f0; }
[data-theme="light"] .st-bar.st-online:hover, [data-theme="light"] .st-bar.st-online.is-active { background: #059669; }
[data-theme="light"] .st-bar.st-partial:hover, [data-theme="light"] .st-bar.st-partial.is-active { background: #94a3b8; }
[data-theme="light"] .st-bar.st-unknown:hover, [data-theme="light"] .st-bar.st-unknown.is-active { background: #cbd5e1; }
[data-theme="light"] .st-tooltip { background: #ffffff; color: #141518; border-color: rgba(17,18,20,0.16); box-shadow: 0 6px 18px rgba(17,18,20,0.22); }
[data-theme="light"] .st-tooltip::after { border-top-color: #ffffff; }
[data-theme="light"] .st-dot { box-shadow: 0 0 0 4px rgba(34,197,94,0.18); }
[data-theme="light"] .st-dot.offline { box-shadow: 0 0 0 4px rgba(239,68,68,0.18); }
[data-theme="light"] .admin-badge { border-color: rgba(21,128,61,0.35); background: rgba(21,128,61,0.08); }
[data-theme="light"] .now-pill.loading { color: #92400e; border-color: rgba(180,83,9,0.35); }
[data-theme="light"] .settings-modal { box-shadow: var(--glass-highlight), 0 18px 50px rgba(17,18,20,0.22); }
/* Bot UI 13.4: 라이트 모드 — 소식·관리 페이지 헤더를 프로스트 유리 바로, '모두 읽음'은 흰 알약으로 */
[data-theme="light"] .news-head,
[data-theme="light"] .panel-head[data-admin-authenticated] { background: rgba(255,255,255,0.82); border: 1px solid rgba(15,23,42,0.09); border-radius: 14px; padding: 8px 14px; box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 6px 18px rgba(15,23,42,0.06); }
[data-theme="light"] .news-head .news-count { padding: 4px 11px; border-radius: 999px; background: rgba(255,255,255,0.90); border: 1px solid rgba(15,23,42,0.10); color: #0f172a; font-weight: 700; box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 2px 6px rgba(15,23,42,0.05); }
[data-theme="light"] .news-head .news-count:empty { display: none; }
/* Bot UI 13.4: 라이트 모드 통계 진행률 막대 색 — 배터리 그린 · 나머지 블루 */
[data-theme="light"] #battery-bar { background: #10b981; }
[data-theme="light"] #ram-bar, [data-theme="light"] #disk-bar { background: #2563eb; }
[data-theme="light"] .stat-card.low #battery-bar { background: var(--danger); }
/* Bot UI 13.4: 라이트 모드 포커스 링 — 검정 대신 부드러운 블루 */
[data-theme="light"] .nav-btn:focus-visible { outline: 2px solid rgba(59,130,246,0.45); outline-offset: 1px; }
/* Bot UI 13.5: 라이트 모드 — 모바일 검색 플로팅 버튼 · 오버레이 · 하단 입력 알약 */
[data-theme="light"] .mobile-search-fab { background-image: var(--lg-bg); box-shadow: var(--lg-rim), 0 10px 24px rgba(15,23,42,0.16); }
[data-theme="light"] .msearch-pill { box-shadow: inset 0 1px 0 #ffffff, 0 10px 26px rgba(15,23,42,0.12); border-color: rgba(15,23,42,0.08); }
[data-theme="light"] .msearch-submit { background-image: var(--lg-primary-bg); color: var(--lg-primary-ink); border-color: var(--lg-primary-border); box-shadow: var(--lg-primary-rim); }

/* ── Bot UI 12.5: Apple Liquid Glass · 실크 스프링 애니메이션 ── */
/* 글자가 유리 표면 위에서 또렷하게 읽히도록 제목류에만 살짝 그림자를 준다 */
.card-head h2, .panel-head h2, .now-title, .news-head h2, .news-detail-title, .st-title, .settings-head h2, .gate-title, .brand-title {
  text-shadow: 0 1px 3px rgba(0,0,0,0.28);
}
[data-theme="light"] .card-head h2, [data-theme="light"] .panel-head h2, [data-theme="light"] .now-title, [data-theme="light"] .news-head h2, [data-theme="light"] .news-detail-title, [data-theme="light"] .st-title, [data-theme="light"] .settings-head h2, [data-theme="light"] .gate-title, [data-theme="light"] .brand-title {
  text-shadow: none;
}
/* ── Bot UI 13.0: 모든 버튼·알약에 GPU 없는 Apple Liquid Glass (그라데이션 + 상단 스페큘러 림 + 헤어라인 테두리) ── */
.btn-white, .btn-ghost, .btn-add, .btn-text, .btn-x, .side-settings-btn, .settings-close, .play-btn, .pb-icon, .mini-btn, .st-refresh, .news-back, .mh-settings, .search-btn {
  background-color: transparent; background-image: var(--lg-bg); color: var(--lg-ink); border: 1px solid var(--lg-border);
  box-shadow: var(--lg-rim);
}
.btn-white { border-radius: 10px; }
.btn-ghost { border-radius: 999px; }
.btn-add { border-radius: 999px; }
.btn-text { border-radius: 999px; padding: 5px 12px; }
.btn-x { border-radius: 10px; }
.play-btn { border-radius: 50%; }
.pb-icon, .mini-btn, .settings-close, .mh-settings { border-radius: 50%; }
.st-refresh, .news-back { border-radius: 999px; }
/* 검색 버튼: 납작한 흰색 대신 살짝 더 밝은 프로스트 유리 알약 */
.search-form .btn-white, .search-btn {
  background-color: transparent;
  background-image: linear-gradient(135deg, rgba(255,255,255,0.28) 0%, rgba(255,255,255,0.12) 48%, rgba(255,255,255,0.20) 100%);
  color: #ffffff; border: 1px solid rgba(255,255,255,0.24);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.34), inset 0 -1px 0 rgba(255,255,255,0.08), inset 0 0 0 1px rgba(255,255,255,0.08), 0 6px 16px rgba(0,0,0,0.22);
}
[data-theme="light"] .search-form .btn-white, [data-theme="light"] .search-btn {
  background-color: transparent;
  background-image: var(--lg-primary-bg);
  color: var(--lg-primary-ink); border-color: var(--lg-primary-border);
  box-shadow: var(--lg-primary-rim);
}
/* Bot UI 13.2: 애니메이션 느낌 아래 짧은 한 줄 안내 (별도 미리보기 트랙 없음 — 세그먼트 캡슐 자체가 그 속도로 미끄러진다) */
.motion-hint { font-size: clamp(0.58rem, 2.55vw, 0.67rem); color: var(--muted); line-height: 1.35; word-break: keep-all; text-align: center; }
/* Bot UI 17.0: 설정 › 리퀴드 글래스 켜기/끄기 스위치 */
.glass-toggle { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px; border-radius: 12px; border: 1px solid var(--glass-edge); background: var(--card-2); box-shadow: var(--glass-rim); cursor: pointer; }
.glass-toggle-text { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.glass-toggle-title { font-size: 0.84rem; font-weight: 800; color: var(--text); }
.glass-toggle-desc { font-size: 0.72rem; color: var(--muted); line-height: 1.45; word-break: keep-all; }
.glass-switch { appearance: none; -webkit-appearance: none; flex: 0 0 44px; width: 44px; height: 26px; margin: 0; border-radius: 999px; border: 1px solid var(--lg-border); background: var(--lg-bg), var(--card-3); box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), inset 0 0 0 1px rgba(0,0,0,0.12); position: relative; cursor: pointer; }
.glass-switch::after { content: ""; position: absolute; top: 2px; left: 2px; width: 20px; height: 20px; border-radius: 50%; background: linear-gradient(135deg, rgba(255,255,255,0.96), rgba(255,255,255,0.64)); box-shadow: 0 2px 6px rgba(0,0,0,0.3), inset 0 1px 0 rgba(255,255,255,0.9); transition: transform var(--motion-dur, 300ms) var(--ease-spring); }
.glass-switch:checked { border-color: rgba(255,255,255,0.42); }
.glass-switch:checked::after { transform: translateX(18px); }
.glass-switch:focus-visible { outline: 2px solid rgba(255,255,255,0.5); outline-offset: 2px; }

/* ── Bot UI 17.0: 리퀴드 글래스 끄기 (html[data-glass="off"]) ──
   카드·사이드바·플레이어 바·검색·설정 모달의 유리 블러(backdrop-filter)와 광택(그라데이션 시인·림 하이라이트·유리 알약)만 끈다.
   앨범 아트 앰비언트 배경과 가사 배경 블러 슬라이더는 그대로 동작한다 (저사양 lite 모드처럼 배경을 숨기지 않는다). */
html[data-glass="off"] {
  --glass-blur: none;
  --glass-rim: none;
  --glass-highlight: none;
  --lg-bg: none;
  --lg-bg-hover: none;
  --lg-rim: none;
}
html[data-glass="off"] .card,
html[data-glass="off"] .stat-card,
html[data-glass="off"] .sidebar,
html[data-glass="off"] .topbar,
html[data-glass="off"] .player-bar,
html[data-glass="off"] .news-list,
html[data-glass="off"] .news-detail,
html[data-glass="off"] .status-page,
html[data-glass="off"] .lyrics-card,
html[data-glass="off"] .settings-modal,
html[data-glass="off"] .search-results-panel,
html[data-glass="off"] .topbar .search-shell .search-form,
html[data-glass="off"] .topbar .search-shell .search-results-panel,
html[data-glass="off"] .content .card,
html[data-glass="off"][data-fold-rail] .sidebar,
html[data-glass="off"][data-fold-rail] .content .card,
html[data-glass="off"][data-fold-rail] .content .stat-card,
html[data-glass="off"][data-fold-rail] .content .news-list,
html[data-glass="off"][data-fold-rail] .content .news-detail,
html[data-glass="off"][data-fold-rail] .content .status-page,
html[data-glass="off"][data-fold-rail] .fold-rail-search {
  -webkit-backdrop-filter: none !important; backdrop-filter: none !important;
  background-image: none !important;
  box-shadow: 0 4px 12px rgba(0,0,0,0.14) !important;
  background-color: var(--surface-card) !important;
}
html[data-glass="off"] .sidebar, html[data-glass="off"][data-fold-rail] .sidebar { background-color: var(--surface-sidebar) !important; }
html[data-glass="off"] .topbar { background-color: var(--surface-topbar-solid) !important; }
html[data-glass="off"] .player-bar { background-color: var(--surface-player) !important; }
html[data-glass="off"] .settings-modal { background-color: var(--surface-modal) !important; }
html[data-glass="off"] .search-results-panel,
html[data-glass="off"] .topbar .search-shell .search-results-panel { background-color: var(--surface-dropdown) !important; }
html[data-glass="off"] .topbar .search-shell .search-form { background-color: var(--surface-card) !important; }
html[data-glass="off"] .settings-modal.open:not(.is-closing),
html[data-glass="off"] .lyrics-bg-pop { -webkit-backdrop-filter: none !important; backdrop-filter: none !important; }
html[data-glass="off"] .nav-glass-pill,
html[data-glass="off"] .seg-glass-pill,
html[data-glass="off"] .mtab-glass-pill { background-image: none !important; background-color: var(--surface-tint) !important; box-shadow: none !important; }

/* 버튼·카드: 닿으면 살짝 들리고 누르면 짧게 눌리는 촉감 — 애니메이션 느낌(--motion-*)에 따라 확실히 달라진다 */
.btn-white, .btn-ghost, .btn-add, .btn-text, .btn-x, .nav-btn, .side-settings-btn, .settings-close, .play-btn, .pb-icon, .mini-btn, .mtab, .st-refresh, .news-row, .news-back, .mh-settings {
  transition: transform var(--motion-dur, 300ms) var(--ease-spring), background-color 0.2s ease, background-position 0.4s var(--ease-spring), color 0.2s ease, border-color 0.2s ease, box-shadow 0.2s ease, opacity 0.2s ease;
}
@media (hover: hover) {
  .btn-white:hover:not(:disabled), .btn-ghost:hover:not(:disabled), .btn-add:hover:not(:disabled):not(.is-added), .st-refresh:hover, .news-row:hover, .news-back:hover, .btn-text:hover:not(:disabled), .side-settings-btn:hover, .settings-close:hover, .mh-settings:hover, .pb-icon:hover:not(:disabled), .mini-btn:hover:not(:disabled) {
    background-image: var(--lg-bg-hover);
    transform: translateY(calc(-1px * var(--motion-scale, 1))) scale(var(--motion-hover-scale, 1.015));
  }
  .search-form .btn-white:hover:not(:disabled) { background-image: linear-gradient(135deg, rgba(255,255,255,0.38) 0%, rgba(255,255,255,0.18) 48%, rgba(255,255,255,0.28) 100%); }
  .play-btn:hover:not(:disabled) { background-image: var(--lg-bg-hover); transform: scale(var(--motion-hover-scale, 1.015)); }
  .card:hover, .stat-card:hover, .st-metric:hover { transform: translateY(calc(-2px * var(--motion-scale, 1))) scale(var(--motion-hover-scale, 1.015)); }
}
.btn-white:active:not(:disabled), .btn-add:active:not(:disabled), .btn-ghost:active:not(:disabled), .st-refresh:active, .settings-close:active, .side-settings-btn:active, .btn-text:active:not(:disabled), .btn-x:active:not(:disabled), .mh-settings:active, .news-back:active {
  transform: scale(var(--motion-scale-from, 0.98));
}
.play-btn:active:not(:disabled), .pb-icon:active:not(:disabled), .mini-btn:active:not(:disabled), .mtab:active { transform: scale(var(--motion-scale-from, 0.98)); }
.nav-btn:active { transform: scale(var(--motion-scale-from, 0.98)); }
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { animation-duration: 0.001ms !important; animation-iteration-count: 1 !important; transition-duration: 0.001ms !important; }
  .panel:not([hidden]), .search-results-panel:not([hidden]), .track-row, .toast:not([hidden]) { animation: none !important; }
  .card:hover, .stat-card:hover, .st-metric:hover, .btn-white:hover:not(:disabled), .btn-add:hover:not(:disabled), .btn-ghost:hover:not(:disabled), .st-refresh:hover, .news-row:hover, .play-btn:hover:not(:disabled) { transform: none !important; }
  .ambient-layer { transition: opacity 0.2s ease; }
  .nav-glass-pill, .seg-glass-pill { transition: none; }
}

/* ── Bot UI 13.1: Apple Light Liquid Glass — 라이트 모드 전면 개편 (GPU 블러 0 · 순수 CSS 그라데이션·테두리·그림자) ── */
[data-theme="light"] body { background: linear-gradient(145deg, #e7edf6 0%, #eef2f8 50%, #e4e9f2 100%) fixed; }
/* Bot UI 14.2: 풀스크린 고정 그라데이션 재래스터 제거 — 라이트 모드도 단색 배경 (위 줄은 기록용으로 남기고 실제 배경은 단색이 이긴다) */
[data-theme="light"] body { background: #eef2f8; }
[data-theme="light"] .ambient-bg { background: linear-gradient(145deg, #e7edf6 0%, #eef2f8 50%, #e4e9f2 100%); }
[data-theme="light"] .ambient-bg { background: #eef2f8; }
[data-theme="light"] .sidebar { box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), inset -1px 0 0 rgba(15,23,42,0.04), 12px 0 30px rgba(15,23,42,0.07); }
[data-theme="light"] .topbar { box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 8px 22px rgba(15,23,42,0.07); }
[data-theme="light"] .player-bar { box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 -8px 24px rgba(15,23,42,0.07); }
[data-theme="light"] .card, [data-theme="light"] .stat-card { box-shadow: var(--glass-rim), 0 10px 28px rgba(15,23,42,0.07); }
[data-theme="light"] .news-list, [data-theme="light"] .news-detail { box-shadow: var(--glass-rim), 0 10px 28px rgba(15,23,42,0.07); }
[data-theme="light"] .settings-modal { box-shadow: var(--glass-highlight), 0 18px 50px rgba(15,23,42,0.16); }
[data-theme="light"] .nav-btn { color: #475569; }
[data-theme="light"] .nav-btn.active { color: #0f172a; text-shadow: none; }
/* 1차 버튼: 짙은 잉크 유리 알약 — 흰 카드·흰 배경 위에서도 한눈에 들어온다 */
[data-theme="light"] .btn-white,
[data-theme="light"] .search-form .btn-white,
[data-theme="light"] .search-btn,
[data-theme="light"] .btn-add,
[data-theme="light"] .play-btn {
  background-color: transparent;
  background-image: var(--lg-primary-bg);
  color: var(--lg-primary-ink);
  border: 1px solid var(--lg-primary-border);
  box-shadow: var(--lg-primary-rim);
}
[data-theme="light"] .btn-white:hover:not(:disabled),
[data-theme="light"] .search-form .btn-white:hover:not(:disabled),
[data-theme="light"] .search-btn:hover:not(:disabled),
[data-theme="light"] .btn-add:hover:not(:disabled):not(.is-added),
[data-theme="light"] .play-btn:hover:not(:disabled) {
  background-image: var(--lg-primary-bg-hover);
  color: var(--lg-primary-ink);
}
[data-theme="light"] .btn-add.is-added { background-image: none; background-color: var(--ok); color: #ffffff; }
[data-theme="light"] .btn-add.is-blocked, [data-theme="light"] .btn-add[aria-disabled="true"] { background-image: var(--lg-primary-bg); opacity: 0.4; filter: grayscale(1); }
/* 2차 컨트롤: 쿨톤 프로스트 유리 알약 (채널 입장 · 나가기 · 비우기 · 설정 · select) */
[data-theme="light"] .btn-ghost,
[data-theme="light"] .btn-text,
[data-theme="light"] .side-settings-btn,
[data-theme="light"] .select,
[data-theme="light"] .st-refresh,
[data-theme="light"] .news-back,
[data-theme="light"] .settings-close,
[data-theme="light"] .mh-settings {
  background-color: rgba(255,255,255,0.82);
  background-image: none;
  color: #0f172a;
  border: 1px solid rgba(15,23,42,0.12);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.92), 0 2px 6px rgba(15,23,42,0.05);
}
[data-theme="light"] .btn-ghost:hover:not(:disabled),
[data-theme="light"] .btn-text:hover:not(:disabled),
[data-theme="light"] .side-settings-btn:hover,
[data-theme="light"] .select:hover,
[data-theme="light"] .st-refresh:hover,
[data-theme="light"] .news-back:hover {
  background-color: #ffffff;
  background-image: none;
  color: #0f172a;
  border-color: rgba(15,23,42,0.20);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.98), 0 4px 12px rgba(15,23,42,0.10);
}
[data-theme="light"] .select option { background: #ffffff; color: #0f172a; }
/* Bot UI 13.2: 라이트 모드 세그먼트 캡슐 — 쿨톤 트랙 위에 순백 프로스트 유리 알약 */
[data-theme="light"] .theme-seg {
  background: rgba(15,23,42,0.055); border-color: rgba(15,23,42,0.08);
  box-shadow: inset 0 1px 2px rgba(15,23,42,0.08), inset 0 1px 0 rgba(255,255,255,0.55);
}
[data-theme="light"] .seg-glass-pill {
  background: linear-gradient(135deg, #ffffff 0%, rgba(255,255,255,0.86) 48%, #ffffff 100%);
  border-color: rgba(15,23,42,0.12);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.98), inset 0 -1px 0 rgba(15,23,42,0.05), 0 3px 10px rgba(15,23,42,0.12);
}
[data-theme="light"] .theme-opt:focus-visible, [data-theme="light"] .motion-opt:focus-visible { outline-color: rgba(15,23,42,0.35); }

/* ── Bot UI 13.4: 유휴 절전 모드 — 60초 무입력 시 html[data-idle="1"] ──
   디스코드 오디오 재생은 그대로, 대시보드의 CSS 애니메이션만 얼리고 타임머·폴링은 JS 가 멈춘다 */
html[data-idle="1"] *, html[data-idle="1"] *::before, html[data-idle="1"] *::after { animation-play-state: paused !important; }
.idle-pill {
  display: none; position: fixed; right: 14px; bottom: calc(var(--player-h, 72px) + 12px); z-index: 35;
  align-items: center; gap: 6px; padding: 5px 12px; border-radius: 999px;
  font-size: 0.72rem; font-weight: 800; color: var(--muted); white-space: nowrap;
  background: var(--surface-card); border: 1px solid var(--glass-edge);
  box-shadow: var(--glass-rim), 0 8px 20px rgba(0,0,0,0.18); pointer-events: none; user-select: none;
}
html[data-idle="1"] .idle-pill { display: inline-flex; }
/* Bot UI 16.0: 탭을 벗어나거나 창을 최소화하면(visibilitychange) 0ms 만에 깊은 절전 —
   배경 레이어·스크림을 통째로 숨겨 백그라운드 GPU 사용량을 0% 로 만든다 */
html[data-idle="1"] .ambient-bg { display: none !important; }
html[data-idle="1"] .ambient-bg .ambient-layer,
html[data-idle="1"] .ambient-bg .ambient-lyrics-layer,
html[data-idle="1"] .ambient-bg .ambient-scrim { visibility: hidden !important; opacity: 0 !important; animation: none !important; }
/* Bot UI 16.3: 절전 중에는 다시 그리지 않는다 — 유리 표면의 backdrop-filter·filter·애니메이션·전환을 전부 끈다 */
html[data-idle="1"] .card, html[data-idle="1"] .stat-card, html[data-idle="1"] .sidebar, html[data-idle="1"] .topbar,
html[data-idle="1"] .player-bar, html[data-idle="1"] .mini-player, html[data-idle="1"] .settings-modal,
html[data-idle="1"] .search-form, html[data-idle="1"] .search-results-panel, html[data-idle="1"] .nav-glass-pill,
html[data-idle="1"] .seg-glass-pill, html[data-idle="1"] .mtab-glass-pill, html[data-idle="1"] .fold-rail-search,
html[data-idle="1"] .mobile-search-fab, html[data-idle="1"] .lyrics-bg-pop {
  backdrop-filter: none !important; -webkit-backdrop-filter: none !important;
  filter: none !important; animation: none !important; transition: none !important;
}
/* Bot UI 16.3: 유리 블러 0px 은 완전 제거 — blur(0px) saturate(...) 도 매 프레임 백드롭 리드백·셰이더를 쓴다 */
html[data-glass-blur="0"] .card, html[data-glass-blur="0"] .stat-card, html[data-glass-blur="0"] .sidebar, html[data-glass-blur="0"] .topbar,
html[data-glass-blur="0"] .player-bar, html[data-glass-blur="0"] .mini-player, html[data-glass-blur="0"] .news-list,
html[data-glass-blur="0"] .news-detail, html[data-glass-blur="0"] .status-page, html[data-glass-blur="0"] .search-form,
html[data-glass-blur="0"] .search-results-panel, html[data-glass-blur="0"] .fold-rail-search, html[data-glass-blur="0"] .nav-glass-pill,
html[data-glass-blur="0"] .seg-glass-pill, html[data-glass-blur="0"] .mtab-glass-pill, html[data-glass-blur="0"] .settings-modal,
html[data-glass-blur="0"] .lyrics-bg-pop {
  -webkit-backdrop-filter: none !important; backdrop-filter: none !important;
}
[data-theme="light"] .idle-pill { color: #0f172a; background: rgba(255,255,255,0.86); border-color: rgba(15,23,42,0.10); box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 8px 20px rgba(15,23,42,0.08); }
@media (max-width: 640px) {
  .idle-pill { bottom: calc(118px + env(safe-area-inset-bottom, 0px)); right: 10px; font-size: 0.68rem; padding: 4px 10px; }
}

/* ── Bot UI 14.2: 사이드바 탭별 한 줄 설명 + 기능 안내 + 초투명 Liquid Glass 가독성 ── */
.nav-btn .nav-text { display: flex; flex-direction: column; align-items: flex-start; gap: 1px; min-width: 0; flex: 1 1 auto; line-height: 1.2; }
.nav-btn .nav-label { display: inline-flex; align-items: center; gap: 5px; min-width: 0; line-height: 1.2; }
.nav-desc {
  display: block; max-width: 100%; font-size: 0.64rem; font-weight: 600; letter-spacing: -0.015em;
  line-height: 1.25; color: var(--muted-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.nav-btn.active .nav-desc { color: rgba(255, 255, 255, 0.88); }
/* "이 대시보드에서 할 수 있는 것" 접이식 안내 */
.side-guide { flex: 0 0 auto; }
.side-guide-btn {
  appearance: none; display: flex; align-items: center; gap: 5px; width: 100%; padding: 5px 8px;
  border-radius: 9px; border: 1px dashed var(--border-strong); background: transparent;
  color: var(--muted); font-size: 0.68rem; font-weight: 700; line-height: 1.25; cursor: pointer;
  text-align: left; white-space: normal; word-break: keep-all;
}
.side-guide-btn:hover, .side-guide-btn.open { background: var(--surface-hover); color: var(--text); }
.side-guide-icon { font-size: 0.74rem; flex: 0 0 auto; }
.side-guide-pop {
  margin-top: 5px; padding: 7px 9px; border-radius: 10px; max-height: 168px; overflow-y: auto;
  background: var(--surface-card); border: 1px solid var(--border); font-size: 0.67rem; line-height: 1.45;
}
.side-guide-list { margin: 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 4px; }
.side-guide-list li { display: flex; gap: 5px; align-items: baseline; }
.side-guide-list b { flex: 0 0 auto; font-weight: 800; color: var(--text); }
/* 초투명 Liquid Glass 위에서도 사이드바 글자가 또렷하게 읽히도록 다크 모드 대비 보강 + 부드러운 그림자 */
.side-label, .nav-btn, .nav-item, .nav-desc, .brand-sub, .bot-sub, .side-account-sub, .sync, .side-foot, .side-guide-btn, .side-guide-pop {
  text-shadow: 0 1px 6px rgba(0, 0, 0, 0.55);
}
.side-label { color: rgba(255, 255, 255, 0.94); }
.nav-btn, .nav-item { color: rgba(255, 255, 255, 0.92); }
.nav-btn.active { color: #ffffff; }
.nav-desc { color: rgba(255, 255, 255, 0.82); }
.brand-sub, .bot-sub, .side-account-sub { color: rgba(255, 255, 255, 0.86); }
.side-foot { color: rgba(255, 255, 255, 0.90); }
.sync { color: rgba(255, 255, 255, 0.84); }
.side-guide-btn { color: rgba(255, 255, 255, 0.90); }
.side-guide-pop { color: rgba(255, 255, 255, 0.88); }
.side-guide-list b { color: #ffffff; }
/* 라이트 모드 — 무거운 그림자 없이 짙은 슬레이트 글씨로 안전하게 대비 확보 */
[data-theme="light"] .nav-btn.active .nav-desc { color: #334155; }
[data-theme="light"] .side-label, [data-theme="light"] .nav-btn, [data-theme="light"] .nav-item,
[data-theme="light"] .nav-desc, [data-theme="light"] .brand-sub, [data-theme="light"] .bot-sub,
[data-theme="light"] .side-account-sub, [data-theme="light"] .sync, [data-theme="light"] .side-foot,
[data-theme="light"] .side-guide-btn, [data-theme="light"] .side-guide-pop {
  text-shadow: none;
}
[data-theme="light"] .side-label { color: #334155; }
[data-theme="light"] .nav-btn, [data-theme="light"] .nav-item { color: #1e293b; }
[data-theme="light"] .nav-btn.active { color: #0f172a; }
[data-theme="light"] .nav-desc { color: #475569; }
[data-theme="light"] .brand-sub, [data-theme="light"] .bot-sub, [data-theme="light"] .side-account-sub { color: #475569; }
[data-theme="light"] .side-foot { color: #1e293b; }
[data-theme="light"] .sync { color: #475569; }
[data-theme="light"] .side-guide-btn { color: #1e293b; border-color: rgba(15,23,42,0.22); }
[data-theme="light"] .side-guide-pop { color: #334155; background: rgba(255,255,255,0.92); }
[data-theme="light"] .side-guide-list b { color: #0f172a; }
@media (max-width: 640px) {
  .nav-desc, .side-guide { display: none; }
}

/* ── Bot UI 15.0: 실시간 싱크 가사 패널 — 대기열 아래 카드(PC·폴드 기본 펼침) / 휴대폰 바텀 시트 / 전체화면 ── */
.now-head-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.lyrics-toggle { height: 28px; padding: 0 10px; font-size: 0.72rem; font-weight: 700; }
.lyrics-toggle[aria-expanded="true"] { border-color: var(--border-strong); background-image: none; background-color: var(--surface-hover-2); }
/* Bot UI 16.0: 가사 한국어 번역 토글 + 원문 아래 번역 줄(.lyric-tr) */
.lyrics-tr-toggle { height: 28px; padding: 0 10px; font-size: 0.72rem; font-weight: 700; border-radius: 999px; }
.lyrics-tr-toggle[aria-pressed="true"] { color: var(--text); border-color: var(--border-strong); background-image: none; background-color: var(--surface-hover-2); }
.lyrics-tr-toggle[aria-pressed="false"] { opacity: 0.55; }
.lyrics-fs-tr { height: 32px; padding: 0 14px; font-size: 0.8rem; }
.lyric-tr {
  display: block; margin-top: 3px; font-size: 0.84em; font-weight: 500; line-height: 1.4;
  color: var(--muted); opacity: 0.88; word-break: keep-all; overflow-wrap: anywhere;
}
.lyrics-line.is-active .lyric-tr { color: var(--text); opacity: 0.92; }
html[data-lyrics-tr="0"] .lyric-tr { display: none !important; }
[data-theme="light"] .lyric-tr { color: #475569; }
[data-theme="light"] .lyrics-line.is-active .lyric-tr { color: #0f172a; }
#lyrics-panel.lyrics-card.is-fullscreen .lyric-tr { font-size: 0.56em; }
.lyrics-backdrop { display: none; }
.lyrics-card { display: flex; flex-direction: column; gap: 4px; min-height: 260px; }
.lyrics-card[hidden] { display: none !important; }
/* Bot UI 16.5: 헤더는 카드 맨 위 한 줄 고정 · 빈 가사/불러오는 중 문구는 그 아래 남은 영역을 채워 가운데 정렬 */
.lyrics-head { flex: 0 0 auto; width: 100%; margin-bottom: 2px; }
.lyrics-badge { display: inline-flex; align-items: center; padding: 2px 8px; border-radius: 999px; background: var(--surface-tint); border: 1px solid var(--border); font-size: 0.62rem; font-weight: 800; color: var(--muted); letter-spacing: 0; }
.lyrics-badge[hidden] { display: none !important; }
.lyrics-status, .lyrics-empty {
  flex: 1 1 auto; display: flex; align-items: center; justify-content: center;
  width: 100%; min-height: 0; margin: 0; padding: 18px 8px;
  text-align: center; font-size: 0.82rem; color: var(--muted);
}
.lyrics-status[hidden], .lyrics-empty[hidden], .lyrics-list[hidden], .lyrics-plain[hidden] { display: none !important; }
/* Bot UI 15.1: 인라인 리스트는 위·아래 여백을 최소로 — 0:00~인트로 구간에도 첫 가사가 빈 검정 없이 바로 보인다.
   (화면을 채우는 가운데 정렬 스페이서는 전체화면 .is-fullscreen 에서만 쓴다 — Bot UI 16.3 부터 뷰포트 높이 기준 clamp(64px, 28vh, 220px)) */
.lyrics-list {
  position: relative; display: flex; flex-direction: column; gap: 2px;
  flex: 1 1 auto; min-height: 200px; max-height: clamp(300px, 48vh, 560px);
  overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; scrollbar-width: thin;
  padding: 6px 8px; padding-block: 18px 40px;
  /* Bot UI 16.2: 가사 목록을 독립 페인트 컨테이너로 격리해 스크롤 때 페이지 전체 재배치를 막는다 */
  contain: layout paint; touch-action: pan-y; -webkit-overflow-scrolling: touch;
}
.lyrics-line {
  appearance: none; display: block; width: 100%; border: 0; background: transparent; color: var(--text);
  font-family: inherit; font-size: calc(1.04rem * var(--lyric-size-scale, 1)); font-weight: 500; line-height: 1.5; text-align: left;
  opacity: 0.36; padding: 8px 16px; border-radius: 10px; cursor: pointer; word-break: keep-all; overflow-wrap: anywhere;
  transform-origin: left center;
  /* Bot UI 16.2: 줄마다 레이아웃 격리 · 배경색/글자 크기 전환을 빼 가사 스크롤 프레임을 가볍게 */
  contain: layout style;
  transition: color 0.18s ease, opacity 0.18s ease, transform 0.18s ease;
}
.lyrics-line:hover { opacity: 0.72; background: var(--surface-hover); }
.lyrics-line.is-active {
  opacity: 1; color: var(--lyric-active-color, #ffffff); font-weight: var(--lyric-active-weight, 800);
  background: var(--surface-hover-2); box-shadow: none;
  transform: scale(1.03); transform-origin: left center;
  text-shadow: 0 0 18px rgba(255,255,255,0.22);
}
.lyrics-plain { white-space: pre-wrap; word-break: keep-all; overflow-wrap: anywhere; font-size: calc(0.92rem * var(--lyric-size-scale, 1)); line-height: 1.7; color: var(--text); padding: 6px 10px 10px; max-height: clamp(300px, 48vh, 560px); overflow-y: auto; overscroll-behavior: contain; scrollbar-width: thin; contain: layout paint; touch-action: pan-y; -webkit-overflow-scrolling: touch; }
[data-theme="light"] .lyrics-line { color: #0f172a; }
[data-theme="light"] .lyrics-line:hover { background: rgba(15,23,42,0.05); }
[data-theme="light"] .lyrics-line.is-active { color: var(--lyric-active-color, #0f172a); background: rgba(15,23,42,0.07); box-shadow: none; text-shadow: none; }
[data-theme="light"] .lyrics-badge { color: #475569; }
.lyrics-fs-btn { font-weight: 700; }
.lyrics-fs-head { display: none; }
.lyrics-fs-meta { min-width: 0; flex: 1 1 auto; }
.lyrics-fs-title { font-size: clamp(18px, 2.2vw, 24px); font-weight: 700; line-height: 1.3; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; text-align: center; text-shadow: 0 1px 10px rgba(0,0,0,0.35); }
.lyrics-fs-exit { appearance: none; flex: 0 0 auto; border: 1px solid var(--border-strong); background: var(--surface-tint); color: var(--text); font-size: 0.8rem; font-weight: 700; padding: 7px 14px; border-radius: 999px; cursor: pointer; }
/* Bot UI 17.0: 전체화면 가사 헤더의 가사 출처 배지 (YouTube 자막 · NetEase · LRCLIB · QQ Music) — 은은한 반투명 알약 */
.lyrics-fs-source { display: block; width: fit-content; max-width: 100%; margin: 5px auto 0; padding: 2px 10px; border-radius: 999px; background: rgba(12, 16, 24, 0.52); border: 1px solid rgba(255,255,255,0.22); font-size: 0.64rem; font-weight: 800; color: rgba(255,255,255,0.88); letter-spacing: 0.02em; text-shadow: none; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.lyrics-fs-source[hidden] { display: none !important; }
[data-theme="light"] .lyrics-fs-source { background: rgba(255,255,255,0.80); border-color: rgba(15,23,42,0.14); color: #334155; }
#lyrics-panel.lyrics-card.is-fullscreen[data-lyrics-ink="dark"] .lyrics-fs-source { color: #1e293b; background: rgba(255,255,255,0.72); border-color: rgba(15,23,42,0.16); }
.lyrics-fs-exit:hover { background: var(--surface-hover-2); }
[data-theme="light"] .lyrics-fs-title { text-shadow: none; }
/* Bot UI 16.3: 수동 가사 싱크 보정 캡슐(− · 0.0s · +)은 Bot UI 16.3 에서 제거 — 남은 규칙 없음 */
.lyrics-fs-bg-btn[aria-expanded="true"] { background: var(--surface-hover-2); border-color: var(--border-strong); }
/* Bot UI 16.1: 전체화면 가사 헤더 [배경] — 가사 배경 블러 · 진하기를 그 자리에서 바꾸는 플로팅 유리 팝오버 */
.lyrics-bg-pop {
  position: absolute; top: calc(58px + env(safe-area-inset-top, 0px)); right: clamp(16px, 4vw, 40px); z-index: 82;
  width: min(300px, calc(100vw - 24px)); box-sizing: border-box; display: flex; flex-direction: column; gap: 12px;
  padding: 14px 14px 13px; border-radius: 18px; border: 1px solid var(--border-strong);
  background: rgba(18, 20, 26, 0.90); color: var(--text);
  box-shadow: 0 18px 44px rgba(0,0,0,0.46), inset 0 1px 0 rgba(255,255,255,0.16);
  -webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.3);
  backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.3);
}
.lyrics-bg-pop[hidden] { display: none !important; }
/* Bot UI 16.7: 모바일·폴드에서는 전체화면 헤더가 두 줄이라 [배경] 팝오버가 [번역] [배경] [축소] 버튼을 덮었다 —
   버튼 줄 아래로 내리고 오른쪽 여백을 확보해 화면 밖으로 잘리지 않게 한다 (열 때 JS 가 헤더 아래 정확한 위치로 보정). */
@media (max-width: 1024px) {
  .lyrics-bg-pop {
    top: calc(max(14px, env(safe-area-inset-top, 0px)) + 88px);
    right: max(12px, env(safe-area-inset-right, 0px));
    width: min(320px, calc(100vw - 24px));
    max-height: calc(100dvh - 120px); overflow-y: auto;
  }
}
[data-theme="light"] .lyrics-bg-pop { background: rgba(255, 255, 255, 0.94); border-color: rgba(15,23,42,0.14); box-shadow: 0 14px 36px rgba(15,23,42,0.18), inset 0 1px 0 rgba(255,255,255,0.9); }
.lyrics-bg-pop-row { display: flex; flex-direction: column; gap: 6px; }
.lyrics-bg-pop-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: 13px; font-weight: 700; line-height: 1.3; }
.lyrics-bg-pop-val { font-size: 12px; font-weight: 800; color: var(--muted); font-variant-numeric: tabular-nums; }
.lyrics-bg-pop-range { width: 100%; height: 32px; margin: 0; accent-color: #ffffff; cursor: pointer; }
[data-theme="light"] .lyrics-bg-pop-range { accent-color: #0f172a; }
.lyrics-bg-pop-sync { flex-direction: row; align-items: center; justify-content: space-between; padding-top: 2px; }
/* Bot UI 16.2: 다른 가사 후보 — 팝오버 안 후보 표시 + 다음 후보 버튼 */
.lyrics-bg-pop-alt { gap: 8px; }
.lyrics-alt-status { font-size: 11px; font-weight: 700; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.lyrics-alt-next { appearance: none; flex: 0 0 auto; height: 28px; padding: 0 12px; border-radius: 999px; border: 1px solid var(--border-strong); background: var(--surface-tint); color: var(--text); font-size: 0.72rem; font-weight: 800; cursor: pointer; white-space: nowrap; }
.lyrics-alt-next:hover:not(:disabled) { background: var(--surface-hover-2); }
.lyrics-alt-next:disabled { opacity: 0.5; cursor: default; }
@media (max-width: 640px) {
  #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-head { gap: 6px; padding-left: 12px; padding-right: 12px; }
  #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-exit { padding: 6px 10px; font-size: 0.74rem; }
  #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-title { font-size: clamp(15px, 4.2vw, 20px); }
}
@media (max-width: 640px) {
  /* 휴대폰: 가사는 대기열 아래가 아니라 화면 아래에서 올라오는 시트로 보여 준다 */
  html[data-lyrics="1"] #panel-music { animation: none !important; transform: none !important; }
  .lyrics-card {
    position: fixed; left: 0; right: 0; bottom: 0; z-index: 61; max-height: 72vh; overflow-y: auto; margin: 0;
    border-radius: 20px 20px 0 0; padding: 12px 16px calc(18px + env(safe-area-inset-bottom, 0px));
    border-left: 0; border-right: 0; border-bottom: 0;
    box-shadow: 0 -18px 50px rgba(0,0,0,0.55);
  }
  [data-theme="light"] .lyrics-card { box-shadow: 0 -18px 50px rgba(15,23,42,0.14); }
  .lyrics-list, .lyrics-plain { max-height: 46vh; }
  .lyrics-backdrop {
    display: block; position: fixed; inset: 0; z-index: 60; background: var(--backdrop);
    opacity: 0; pointer-events: none; transition: opacity 0.25s ease;
  }
  .lyrics-backdrop.open { opacity: 1; pointer-events: auto; }
  html:not([data-lyrics="1"]) .lyrics-backdrop { display: none; }
}
/* ── Bot UI 15.0: 전체화면 가사 (⛶ 전체화면 · 사이드바 🎤 가사) — 화면을 꽉 채우는 Apple Music 스타일 ── */
#lyrics-panel.lyrics-card.is-fullscreen {
  position: fixed; inset: 0; z-index: 80;
  width: 100vw; height: 100vh; height: 100dvh; max-height: none;
  margin: 0; padding: 0; border: 0; border-radius: 0; box-shadow: none; overflow: hidden;
  background: transparent; background-color: transparent; background-image: none;
  /* Bot UI 16.2: 폴드 .content .card 의 backdrop-filter 가 전체화면 패널에도 남아 있었다 —
     전체 화면 크기 블러는 앰비언트 레이어를 가리거나 검게 만들고 스크롤을 끊는다. 전체화면은 항상 투명. */
  -webkit-backdrop-filter: none; backdrop-filter: none;
  gap: 0;
  /* Bot UI 16.3: .card:hover 의 translateY(-2px) scale(1.015~1.02) 가 전체화면 패널을 화면 밖으로 밀어
     상단 헤더(#lyrics-fs-head)가 반쯤 잘리던 버그 — 전체화면에서는 어떤 hover 변형도 적용하지 않는다 */
  transform: none !important;
}
#lyrics-panel.lyrics-card.is-fullscreen:hover { transform: none !important; }
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-head { display: none; }
/* Bot UI 16.3: 헤더는 top 0 기준 — 상단 안전영역을 max(14px, safe-area) 로 확보하고 버튼은 오른쪽 끝에 붙인다.
   제목은 모든 화면 크기에서 화면 정가운데 기준으로 놓인다 (PC: 절대 가운데 · 폴드/폰: 제목 한 줄 + 버튼 한 줄). */
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-head {
  position: relative; display: flex; align-items: center; justify-content: flex-end; gap: 12px; flex: 0 0 auto;
  padding: max(14px, env(safe-area-inset-top, 0px)) clamp(16px, 4vw, 40px) 10px;
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-meta {
  position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);
  width: max-content; max-width: calc(100% - 2 * clamp(240px, 20vw, 300px)); pointer-events: none;
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-title { text-align: center; }
@media (max-width: 1024px) {
  /* 폴드·폰: 버튼이 넓어 제목을 가운데 절대배치하면 겹친다 — 제목을 윗줄 전체에 가운데 정렬, 버튼은 아래 오른쪽 */
  #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-head { flex-wrap: wrap; justify-content: flex-end; row-gap: 6px; }
  #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-meta {
    position: static; transform: none; order: -1; flex: 1 1 100%; width: 100%; max-width: 100%;
  }
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list,
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-plain {
  flex: 1 1 auto; min-height: 0; max-height: none; width: 100%; max-width: none; margin: 0;
  padding-inline: clamp(16px, 6vw, 96px);
  /* Bot UI 16.3: 퍼센트 padding-block 은 컨테이너 '가로' 기준이라 PC 에서 위 빈칸이 456px 로 커지던 버그 — 뷰포트 높이 기준으로 */
  padding-block: clamp(64px, 28vh, 220px);
  padding-block: clamp(64px, 28dvh, 220px);
  align-items: stretch; border: 0; box-shadow: none; background: transparent;
  /* Bot UI 16.3: 15px 회색 스크롤바가 가운데 컬럼 옆에 떠 보이지 않게 — 가늘고 반투명한 막대를 화면 오른쪽 끝에 */
  scrollbar-width: thin; scrollbar-color: rgba(255,255,255,0.18) transparent;
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list::-webkit-scrollbar,
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-plain::-webkit-scrollbar { width: 5px; height: 5px; }
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list::-webkit-scrollbar-track,
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-plain::-webkit-scrollbar-track { background: transparent; }
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-list::-webkit-scrollbar-thumb,
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-plain::-webkit-scrollbar-thumb { background: rgba(255,255,255,0.18); border-radius: 999px; }
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-list::-webkit-scrollbar-thumb,
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-plain::-webkit-scrollbar-thumb { background: rgba(15,23,42,0.18); }
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-line {
  width: 100%; max-width: 1080px; margin-inline: auto;
  text-align: center; font-size: calc(clamp(20px, 3vw, 34px) * var(--lyric-size-scale, 1));
  line-height: 1.45; padding: 12px 24px; border-radius: 16px; background: transparent; box-shadow: none;
  transform-origin: center center;
  /* Bot UI 16.4: 흰 앨범 아트 위에서도 가사가 또렷하게 읽히도록 다층 그림자 + 비활성 줄 가독성 보정 */
  opacity: 0.62; text-shadow: 0 2px 16px rgba(0,0,0,0.72), 0 0 28px rgba(0,0,0,0.45);
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-line.is-active {
  background: transparent; box-shadow: none; transform: scale(1.05);
  opacity: 1; text-shadow: 0 2px 16px rgba(0,0,0,0.72), 0 0 28px rgba(0,0,0,0.45);
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-line .lyric-tr {
  text-shadow: 0 2px 16px rgba(0,0,0,0.72), 0 0 28px rgba(0,0,0,0.45);
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-title {
  text-shadow: 0 2px 16px rgba(0,0,0,0.72), 0 0 28px rgba(0,0,0,0.45);
}
/* Bot UI 16.4: 전체화면 가사 헤더 버튼([번역] [배경] [축소]) — 흰 아트 위에서도 묻히지 않는 진한 반투명 알약 */
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-tr-toggle,
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-btn,
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-exit {
  background-image: none; background-color: rgba(12, 16, 24, 0.58);
  border: 1px solid rgba(255,255,255,0.24); color: #ffffff;
  text-shadow: 0 1px 8px rgba(0,0,0,0.5);
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-tr-toggle[aria-pressed="true"],
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-bg-btn[aria-expanded="true"] {
  background-color: rgba(12, 16, 24, 0.80); border-color: rgba(255,255,255,0.42); color: #ffffff;
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-tr-toggle[aria-pressed="false"] { opacity: 0.72; color: #ffffff; }
/* Bot UI 16.4: 밝은 아트 + 높은 진하기 → 가사·제목을 짙은 잉크(#0f172a) + 부드러운 흰 헤일로로 뒤집는다 (JS 가 data-lyrics-ink="dark" 설정) */
#lyrics-panel.lyrics-card.is-fullscreen[data-lyrics-ink="dark"] .lyrics-line {
  color: #0f172a; text-shadow: 0 1px 14px rgba(255,255,255,0.86), 0 0 28px rgba(255,255,255,0.58);
}
#lyrics-panel.lyrics-card.is-fullscreen[data-lyrics-ink="dark"] .lyrics-line.is-active {
  color: var(--lyric-active-color, #0f172a); text-shadow: 0 2px 18px rgba(255,255,255,0.92), 0 0 28px rgba(255,255,255,0.62);
}
#lyrics-panel.lyrics-card.is-fullscreen[data-lyrics-ink="dark"] .lyrics-line .lyric-tr { color: #1e293b; }
#lyrics-panel.lyrics-card.is-fullscreen[data-lyrics-ink="dark"] .lyrics-fs-title {
  color: #0f172a; text-shadow: 0 1px 14px rgba(255,255,255,0.86), 0 0 26px rgba(255,255,255,0.58);
}
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-line,
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-line.is-active,
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-title {
  text-shadow: 0 1px 12px rgba(255,255,255,0.85), 0 0 22px rgba(255,255,255,0.55);
}
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-tr-toggle,
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-btn,
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-exit {
  background-color: rgba(255, 255, 255, 0.72); border: 1px solid rgba(15,23,42,0.16); color: #0f172a; text-shadow: none;
}
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-tr-toggle[aria-pressed="true"],
[data-theme="light"] #lyrics-panel.lyrics-card.is-fullscreen .lyrics-fs-bg-btn[aria-expanded="true"] {
  background-color: rgba(255, 255, 255, 0.92); border-color: rgba(15,23,42,0.28); color: #0f172a;
}
#lyrics-panel.lyrics-card.is-fullscreen .lyrics-plain { text-align: center; white-space: pre-wrap; }
/* Bot UI 15.0: 전체화면에서는 기존 앨범아트 프리블러 앰비언트 레이어가 화면 전체를 덮고,
   그 위에 깊은 스크림 · 가사 패널은 투명하게 얹혀 앨범 색감이 살아 있게 비친다 */
html[data-lyrics-fs="1"] .app { z-index: auto; }
html[data-lyrics-fs="1"] .ambient-bg { z-index: 70; }
html[data-lyrics-fs="1"] #panel-music { display: flex !important; animation: none !important; transform: none !important; }
/* Bot UI 15.1: 전체화면 가사 전용 초강력 프리블러 레이어 — 대시보드 '블러 강도' 슬라이더와 무관하게
   가사 영상 썸네일에 박힌 글씨까지 색감만 남기고 뭉개 버린다. 일반 앰비언트 원본 레이어는 숨긴다. */
.ambient-lyrics-layer {
  position: fixed; inset: 0; z-index: 1; background-size: cover; background-position: center; background-repeat: no-repeat;
  contain: strict; transform: none; animation: none; opacity: 0; visibility: hidden;
  transition: opacity 0.5s ease; pointer-events: none;
}
html[data-lyrics-fs="1"] .ambient-layer { display: none; }
html[data-lyrics-fs="1"] .ambient-lyrics-layer.is-ready { opacity: 1; visibility: visible; }
html[data-lyrics-fs="1"] .ambient-bg { background: #06080e; }
html[data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(6, 8, 14, var(--lyrics-bg-dim, 0.55)); }
html[data-theme="light"][data-lyrics-fs="1"] .ambient-bg { background: #f2f6fc; }
html[data-theme="light"][data-lyrics-fs="1"] .ambient-bg .ambient-scrim { background: rgba(242, 246, 252, var(--lyrics-bg-dim, 0.55)); }
html[data-lyrics-fs="1"] .toast { z-index: 85; }

</style>
</head>
<body>
<div class="ambient-bg" id="ambient-bg" aria-hidden="true">
  <div class="ambient-layer" id="ambient-a"></div>
  <div class="ambient-layer" id="ambient-b"></div>
  <div class="ambient-lyrics-layer" id="ambient-lyrics" aria-hidden="true"></div>
  <div class="ambient-scrim"></div>
</div>
<div class="app">
  <aside class="sidebar" id="dashboard-sidebar" aria-label="사이드바">
    <button type="button" class="fold-rail-toggle" id="fold-rail-toggle" aria-label="내비게이션 펼치기" aria-expanded="false" aria-controls="dashboard-sidebar"><span aria-hidden="true">☰</span></button>
    <div class="brand">
      <div class="avatar" id="bot-avatar">
        <span id="bot-avatar-fallback" aria-hidden="true">🎵</span>
        <img id="bot-avatar-img" alt="" hidden>
      </div>
      <div class="brand-text">
        <div class="brand-head">
          <div class="brand-title" id="bot-name">__BOT_NAME__</div>
          <span class="ver-badge" id="version-badge">__VERSION_BADGE__</span>
        </div>
        <div class="brand-sub bot-sub"><span class="brand-role">Web Controller</span></div>
      </div>
    </div>
    <div class="side-label">접속 서버</div>
    <div class="guild-wrap">
      <select id="guild-select" class="select" aria-label="접속 서버"></select>
    </div>
    <nav class="nav" aria-label="대시보드 탭">
      <span class="nav-glass-pill" id="nav-glass-pill" aria-hidden="true"></span>
      <button type="button" class="nav-btn nav-item active" data-tab="music">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>
        <span class="nav-text">
          <span class="nav-label">뮤직 대시보드</span>
          <span class="nav-desc">검색 · 대기열 · 재생 제어</span>
        </span>
      </button>
      <button type="button" class="nav-btn nav-item nav-lyrics-btn" id="nav-lyrics-btn" aria-pressed="false" title="가사 전체화면 켜기/끄기">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2.5" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0"/><path d="M12 17.5V21M8.5 21h7"/></svg>
        <span class="nav-text">
          <span class="nav-label">가사</span>
          <span class="nav-desc">싱크 가사 · 전체화면</span>
        </span>
      </button>
      <button type="button" class="nav-btn nav-item" data-tab="news">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 5h16v14H4z"/><path d="M8 9h8M8 13h8M8 17h5"/></svg>
        <span class="nav-text">
          <span class="nav-label">소식<span class="red-dot nav-dot" id="news-dot" aria-label="새 소식" hidden></span></span>
          <span class="nav-desc">업데이트 내역 · 공지</span>
        </span>
      </button>
      <button type="button" class="nav-btn nav-item" data-tab="status">
        <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="4" y="12" width="3.4" height="8" rx="1"/><rect x="10.3" y="7" width="3.4" height="13" rx="1"/><rect x="16.6" y="3.5" width="3.4" height="16.5" rx="1"/></svg>
        <span class="nav-text">
          <span class="nav-label">상태</span>
          <span class="nav-desc">72시간 가동률 · 핑</span>
        </span>
      </button>
      <button type="button" class="nav-btn nav-item" data-tab="admin">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l7 3v5c0 4.4-2.9 8.1-7 10-4.1-1.9-7-5.6-7-10V6l7-3z"/></svg>
        <span class="nav-text">
          <span class="nav-label">관리 페이지<span class="red-dot nav-dot" id="admin-update-dot" aria-label="새 업데이트" hidden></span></span>
          <span class="nav-desc">배터리 · 재시작 · 권한</span>
        </span>
      </button>
    </nav>
    <div class="side-guide">
      <button type="button" class="side-guide-btn" id="side-guide-btn" aria-expanded="false" aria-controls="side-guide-pop">
        <span class="side-guide-icon" aria-hidden="true">💡</span>
        <span>이 대시보드에서 할 수 있는 것</span>
      </button>
      <div class="side-guide-pop" id="side-guide-pop" role="region" aria-label="이 대시보드에서 할 수 있는 것" hidden>
        <ul class="side-guide-list">__SIDE_GUIDE_ITEMS__</ul>
      </div>
    </div>
    <div class="side-foot">
      <div class="side-account" id="side-account" hidden>
        <div class="avatar" id="side-account-avatar"><span aria-hidden="true">👤</span></div>
        <div class="side-account-meta">
          <div class="side-account-name" id="side-account-name"></div>
          <div class="side-account-sub" id="side-account-sub"></div>
        </div>
      </div>
      <button type="button" class="side-settings-btn" id="settings-btn"><svg class="side-settings-gear" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>설정</button>
      <span class="sync" id="sync-status" aria-live="polite">1.5초 자동 갱신 · 불러오는 중…</span>
    </div>
  </aside>

  <div class="fold-rail-backdrop" id="fold-rail-backdrop" aria-hidden="true"></div>

  <div class="main-col">
    <header class="mobile-header">
      <div class="avatar" id="bot-avatar-m">
        <span id="bot-avatar-fallback-m" aria-hidden="true">🎵</span>
        <img id="bot-avatar-img-m" alt="" hidden>
      </div>
      <div class="mh-title" id="mh-title">__BOT_NAME__</div>
      <select id="guild-select-m" class="select mh-guild" aria-label="접속 서버"></select>
      <button type="button" class="mh-settings" id="settings-btn-m" aria-label="설정" title="설정">⚙️</button>
    </header>
    <header class="topbar">
      <div class="search-shell" id="search-shell">
        <button type="button" class="fold-rail-search" id="fold-rail-search" aria-label="노래 검색" title="검색"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/></svg></button>
        <form class="search-form" id="search-form" role="search">
          <label class="sr-only" for="search-input">노래 검색</label>
          <input id="search-input" class="search-input" type="search" autocomplete="off" maxlength="200" placeholder="노래 제목, 아티스트 또는 YouTube URL 검색...">
          <button type="submit" class="btn-white search-btn" id="search-btn">검색</button>
        </form>
        <article class="search-results-panel" id="search-results-card" role="region" aria-label="검색 결과" hidden>
          <div class="card-head">
            <h2>🔎 검색 결과 <span class="search-live-status" id="search-live-status" hidden>검색 중…</span></h2>
            <button type="button" class="btn-text" id="search-close">닫기</button>
          </div>
          <div id="search-results" class="track-list"></div>
        </article>
      </div>
      <div class="voice-controls">
        <label class="sr-only" for="voice-select">음성 채널 선택</label>
        <select id="voice-select" class="select" aria-label="음성 채널 선택"></select>
        <button type="button" class="btn-ghost" id="join-btn">채널 입장</button>
      </div>
    </header>

    <main class="content">
      <section class="panel" id="panel-music" data-panel="music" aria-label="뮤직 대시보드">
        <article class="card now-card" aria-label="지금 재생 중">
          <div class="now-art" id="now-art">
            <span id="now-art-fallback" aria-hidden="true">🎵</span>
            <img id="now-art-img" alt="" hidden>
            <span class="speaker-badge" aria-hidden="true">
              <svg viewBox="0 0 24 24" fill="currentColor"><path d="M4 9v6h4l5 4V5L8 9H4z"/><path d="M16 8.5a5 5 0 010 7l1.4 1.4a7 7 0 000-9.8L16 8.5z"/></svg>
            </span>
          </div>
          <div class="now-info">
            <div class="now-head-row">
              <span class="now-pill" id="now-pill">NOW PLAYING</span>
              <button type="button" class="btn-ghost lyrics-toggle" id="lyrics-toggle-btn" aria-controls="lyrics-panel" aria-expanded="false" disabled>🎤 가사</button>
            </div>
            <div id="now-body">
              <h2 class="now-title" id="now-title">—</h2>
              <p class="now-uploader" id="now-uploader">—</p>
              <p class="now-requester" id="now-requester">—</p>
            </div>
            <p class="empty" id="now-idle" hidden>지금 재생 중인 곡이 없어요. 검색해서 첫 곡을 추가해 보세요.</p>
          </div>
        </article>

        <article class="card" id="queue-card" aria-label="재생 대기열">
          <div class="card-head">
            <h2>📜 대기열 <span class="count" id="queue-count"></span></h2>
            <div class="card-head-right">
              <button type="button" class="btn-text" id="leave-btn">나가기</button>
              <button type="button" class="btn-text" id="queue-clear">비우기</button>
            </div>
          </div>
          <div id="queue-list" class="track-list"></div>
        </article>

        <article class="card lyrics-card" id="lyrics-panel" aria-label="가사" hidden>
          <div class="card-head lyrics-head">
            <h2>🎤 가사 <span class="lyrics-badge" id="lyrics-badge" hidden></span></h2>
            <div class="card-head-right">
              <button type="button" class="btn-text lyrics-tr-toggle" id="lyrics-tr-toggle-btn" aria-pressed="true" aria-label="가사 한국어 번역">번역</button>
              <button type="button" class="btn-text lyrics-fs-btn" id="lyrics-fullscreen-btn" aria-label="가사 전체화면" aria-pressed="false">⛶ 전체화면</button>
              <button type="button" class="btn-text lyrics-close" id="lyrics-close-btn" aria-label="가사 닫기">닫기</button>
            </div>
          </div>
          <div class="lyrics-fs-head" id="lyrics-fs-head">
            <div class="lyrics-fs-meta">
              <div class="lyrics-fs-title" id="lyrics-fs-title">—</div>
              <div class="lyrics-fs-source" id="lyrics-fs-source" hidden></div>
            </div>
            <button type="button" class="lyrics-fs-exit lyrics-tr-toggle lyrics-fs-tr" id="lyrics-tr-toggle-fs-btn" aria-pressed="true" aria-label="가사 한국어 번역">번역</button>
            <button type="button" class="lyrics-fs-exit lyrics-fs-bg-btn" id="lyrics-fs-bg-btn" aria-expanded="false" aria-controls="lyrics-bg-pop" aria-label="가사 배경 설정">배경</button>
            <button type="button" class="lyrics-fs-exit" id="lyrics-fs-exit-btn" aria-label="전체화면 닫기">축소</button>
          </div>
          <p class="lyrics-status" id="lyrics-status" role="status" aria-live="polite" hidden>가사를 불러오는 중…</p>
          <div class="lyrics-list" id="lyrics-list" role="list" hidden></div>
          <div class="lyrics-plain" id="lyrics-plain" hidden></div>
          <p class="lyrics-empty" id="lyrics-empty" hidden>이 곡의 가사를 찾지 못했어요.</p>
          <div class="lyrics-bg-pop" id="lyrics-bg-pop" role="dialog" aria-label="가사 배경 설정" hidden>
            <div class="lyrics-bg-pop-row">
              <div class="lyrics-bg-pop-head"><label for="lyrics-fs-blur-slider">가사 배경 블러</label><span class="lyrics-bg-pop-val" id="lyrics-fs-blur-value">52%</span></div>
              <input type="range" class="lyrics-bg-pop-range" id="lyrics-fs-blur-slider" min="0" max="100" step="1" value="52" aria-label="가사 배경 블러">
            </div>
            <div class="lyrics-bg-pop-row">
              <div class="lyrics-bg-pop-head"><label for="lyrics-fs-dim-slider">가사 배경 진하기</label><span class="lyrics-bg-pop-val" id="lyrics-fs-dim-value">45%</span></div>
              <input type="range" class="lyrics-bg-pop-range" id="lyrics-fs-dim-slider" min="0" max="100" step="1" value="45" aria-label="가사 배경 진하기">
            </div>
            <div class="lyrics-bg-pop-row lyrics-bg-pop-sync">
              <span class="lyrics-bg-pop-head">다른 가사 <span class="lyrics-alt-status" id="lyrics-alt-status">가사 후보</span></span>
              <button type="button" class="lyrics-alt-next" id="lyrics-alt-next-btn" aria-label="다음 가사 후보로 바꾸기">🔄 다음</button>
            </div>
          </div>
        </article>
        <div class="lyrics-backdrop" id="lyrics-backdrop" hidden></div>
      </section>

      <section class="panel" data-panel="news" aria-label="소식" hidden>
        <div class="news-wrap">
          <div class="news-head">
            <h2>소식</h2>
            <span class="news-count" id="news-count"></span>
          </div>
          <div class="news-list" id="news-list" role="list">
            <p class="news-empty" id="news-loading">소식을 불러오는 중…</p>
          </div>
          <article class="news-detail" id="news-detail" hidden>
            <button type="button" class="news-back" id="news-back">← 소식 목록</button>
            <div class="news-detail-badges">
              <span class="news-detail-badge" id="news-detail-badge">업데이트</span>
              <span class="news-detail-badge" id="news-detail-version" hidden></span>
            </div>
            <h2 class="news-detail-title" id="news-detail-title"></h2>
            <p class="news-detail-date" id="news-detail-date"></p>
            <p class="news-detail-body" id="news-detail-body" hidden></p>
            <ul class="news-detail-list" id="news-detail-list"></ul>
          </article>
        </div>
      </section>

      <section class="panel" data-panel="status" aria-label="상태" hidden>
        __STATUS_PANEL__
      </section>

      <section class="panel" data-panel="admin" aria-label="관리 페이지" hidden>
        __ADMIN_PANEL__
      </section>
    </main>
  </div>
</div>

<footer class="player-bar" id="player-bar" aria-label="플레이어">
  <div class="pb-left">
    <div class="pb-thumb thumb" id="pb-thumb"><span aria-hidden="true">🎵</span></div>
    <div class="pb-meta">
      <div class="pb-title" id="pb-title">재생 중인 곡이 없어요</div>
      <div class="pb-uploader" id="pb-uploader"></div>
    </div>
  </div>
  <div class="pb-center">
    <div class="pb-controls">
      <div class="pb-side left">
        <button type="button" class="pb-icon" id="shuffle-btn" title="셔플 (대기열 2곡 이상)" aria-label="대기열 섞기">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 3h5v5"/><path d="M4 20L21 3"/><path d="M21 16v5h-5"/><path d="M15 15l6 6"/><path d="M4 4l5 5"/></svg>
        </button>
        <button type="button" class="pb-icon" id="repeat-btn" title="반복" aria-label="반복 모드 바꾸기">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 2l4 4-4 4"/><path d="M3 11V9a4 4 0 014-4h14"/><path d="M7 22l-4-4 4-4"/><path d="M21 13v2a4 4 0 01-4 4H3"/></svg>
          <span class="repeat-tag" id="repeat-tag" hidden></span>
        </button>
        <button type="button" class="pb-icon" id="replay-btn" title="처음부터" aria-label="처음부터 다시 재생">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/></svg>
        </button>
      </div>
      <button type="button" class="play-btn" id="play-btn" title="일시정지 / 재개" aria-label="일시정지 / 재개">
        <svg id="icon-pause" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" hidden><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>
        <svg id="icon-play" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>
      </button>
      <div class="pb-side right">
        <button type="button" class="pb-icon" id="skip-btn" title="스킵" aria-label="스킵">
          <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M5 4l10 8-10 8V4z"/><rect x="17" y="4" width="2.5" height="16" rx="1"/></svg>
        </button>
        <button type="button" class="pb-icon" id="stop-btn" title="정지 (대기열 비우기)" aria-label="정지하고 대기열 비우기">
          <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
        </button>
      </div>
    </div>
    <div class="pb-progress">
      <span class="pb-time" id="elapsed">0:00</span>
      <div class="progress" id="progress-wrap">
        <div class="progress-track" aria-hidden="true"><div class="progress-fill" id="progress-fill"></div></div>
        <input type="range" class="progress-range" id="seek-slider" min="0" max="100" step="0.5" value="0" aria-label="재생 위치" disabled>
        <span class="progress-knob" id="progress-knob" aria-hidden="true"></span>
      </div>
      <span class="pb-time total" id="total">0:00</span>
    </div>
  </div>
  <div class="pb-right">
    <!-- Bot UI 13.4: 서버 배터리 15% 이하 · 충전 아님 경고 — 음량 조절 바로 위, 조건이 아니면 hidden -->
    <span class="battery-warning" id="battery-warning" role="status" aria-live="polite" hidden>🪫 서버 배터리 잔량이 15% 이하입니다</span>
    <div class="pb-right-row">
      <button type="button" class="pb-icon" id="mute-btn" title="음소거" aria-label="음소거">🔊</button>
      <input type="range" id="volume-slider" min="0" max="100" step="1" value="100" aria-label="볼륨">
      <span class="pb-vol" id="volume-readout">100%</span>
    </div>
  </div>
</footer>

<nav class="mobile-tabbar" aria-label="모바일 탭">
  <span class="mtab-glass-pill" id="mtab-glass-pill" aria-hidden="true"></span>
  <button type="button" class="mtab active" data-tab="music">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>
    <span>뮤직</span>
  </button>
  <button type="button" class="mtab" data-tab="news">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 5h16v14H4z"/><path d="M8 9h8M8 13h8M8 17h5"/></svg>
    <span class="mtab-label">소식<span class="red-dot mtab-dot" id="news-dot-m" aria-label="새 소식" hidden></span></span>
  </button>
  <button type="button" class="mtab" data-tab="status">
    <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="4" y="12" width="3.4" height="8" rx="1"/><rect x="10.3" y="7" width="3.4" height="13" rx="1"/><rect x="16.6" y="3.5" width="3.4" height="16.5" rx="1"/></svg>
    <span>상태</span>
  </button>
  <button type="button" class="mtab" data-tab="admin">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l7 3v5c0 4.4-2.9 8.1-7 10-4.1-1.9-7-5.6-7-10V6l7-3z"/></svg>
    <span class="mtab-label">관리<span class="red-dot mtab-dot" id="mtab-admin-update-dot" aria-label="새 업데이트" hidden></span></span>
  </button>
</nav>

<div class="mini-player" id="mini-player" role="button" tabindex="0" aria-label="지금 재생 중인 곡 펼치기">
  <div class="mini-progress" aria-hidden="true"><div class="mini-progress-fill" id="mini-progress-fill"></div></div>
  <div class="mini-inner">
    <div class="pb-thumb thumb" id="mini-thumb"><span aria-hidden="true">🎵</span></div>
    <div class="pb-meta">
      <div class="pb-title" id="mini-title">재생 중인 곡이 없어요</div>
      <div class="pb-uploader" id="mini-uploader"></div>
    </div>
    <button type="button" class="mini-btn mini-play" id="mini-play-btn" title="일시정지 / 재개" aria-label="일시정지 / 재개">
      <svg id="mini-icon-pause" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" hidden><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>
      <svg id="mini-icon-play" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>
    </button>
    <button type="button" class="mini-btn" id="mini-skip-btn" title="스킵" aria-label="스킵">
      <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M5 4l10 8-10 8V4z"/><rect x="17" y="4" width="2.5" height="16" rx="1"/></svg>
    </button>
  </div>
</div>

<div class="sheet-backdrop" id="sheet-backdrop"></div>
<section class="now-sheet" id="now-sheet" aria-label="지금 재생 중" aria-hidden="true">
  <button type="button" class="sheet-handle" id="sheet-close-btn" aria-label="닫기"><span></span></button>
  <div class="sheet-art" id="sheet-art">
    <span id="sheet-art-fallback" aria-hidden="true">🎵</span>
    <img id="sheet-art-img" alt="" hidden>
  </div>
  <span class="now-pill" id="sheet-now-pill">NOW PLAYING</span>
  <h2 class="sheet-title" id="sheet-title">재생 중인 곡이 없어요</h2>
  <p class="now-uploader" id="sheet-uploader"></p>
  <p class="now-requester" id="sheet-requester"></p>
  <div class="pb-progress sheet-progress">
    <span class="pb-time" id="sheet-elapsed">0:00</span>
    <div class="progress" id="sheet-progress-wrap">
      <div class="progress-track" aria-hidden="true"><div class="progress-fill" id="sheet-progress-fill"></div></div>
      <input type="range" class="progress-range" id="sheet-seek-slider" min="0" max="100" step="0.5" value="0" aria-label="재생 위치" disabled>
      <span class="progress-knob" id="sheet-progress-knob" aria-hidden="true"></span>
    </div>
    <span class="pb-time total" id="sheet-total">0:00</span>
  </div>
  <div class="sheet-controls">
    <div class="pb-side left">
      <button type="button" class="pb-icon" id="sheet-shuffle-btn" title="셔플 (대기열 2곡 이상)" aria-label="대기열 섞기">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 3h5v5"/><path d="M4 20L21 3"/><path d="M21 16v5h-5"/><path d="M15 15l6 6"/><path d="M4 4l5 5"/></svg>
      </button>
      <button type="button" class="pb-icon" id="sheet-repeat-btn" title="반복" aria-label="반복 모드 바꾸기">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 2l4 4-4 4"/><path d="M3 11V9a4 4 0 014-4h14"/><path d="M7 22l-4-4 4-4"/><path d="M21 13v2a4 4 0 01-4 4H3"/></svg>
        <span class="repeat-tag" id="sheet-repeat-tag" hidden></span>
      </button>
      <button type="button" class="pb-icon" id="sheet-replay-btn" title="처음부터" aria-label="처음부터 다시 재생">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v5h5"/></svg>
      </button>
    </div>
    <button type="button" class="play-btn" id="sheet-play-btn" title="일시정지 / 재개" aria-label="일시정지 / 재개">
      <svg id="sheet-icon-pause" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" hidden><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>
      <svg id="sheet-icon-play" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg>
    </button>
    <div class="pb-side right">
      <button type="button" class="pb-icon" id="sheet-skip-btn" title="스킵" aria-label="스킵">
        <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M5 4l10 8-10 8V4z"/><rect x="17" y="4" width="2.5" height="16" rx="1"/></svg>
      </button>
      <button type="button" class="pb-icon" id="sheet-stop-btn" title="정지 (대기열 비우기)" aria-label="정지하고 대기열 비우기">
        <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2"/></svg>
      </button>
    </div>
  </div>
  <span class="battery-warning sheet-battery-warning" id="sheet-battery-warning" role="status" aria-live="polite" hidden>🪫 서버 배터리 잔량이 15% 이하입니다</span>
  <div class="sheet-volume">
    <button type="button" class="pb-icon" id="sheet-mute-btn" title="음소거" aria-label="음소거">🔊</button>
    <input type="range" id="sheet-volume-slider" min="0" max="100" step="1" value="100" aria-label="볼륨">
    <span class="pb-vol" id="sheet-volume-readout">100%</span>
  </div>
  <button type="button" class="btn-ghost sheet-leave" id="sheet-leave-btn">나가기</button>
</section>

<!-- Bot UI 13.5: 모바일 전용 원형 Liquid Glass 검색 플로팅 버튼 (≤ 640px 에서만 보인다) -->
<button type="button" class="mobile-search-fab" id="mobile-search-fab" aria-label="노래 검색 열기" aria-controls="mobile-search-overlay" title="검색">
  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.2-3.2"/></svg>
</button>

<!-- Bot UI 13.5: 모바일 전용 전체 화면 검색 오버레이 — 상단 뒤로가기 · 가운데 결과/최근 검색 · 하단 입력 알약 (키보드 높이만큼 떠오름) -->
<section class="mobile-search-overlay" id="mobile-search-overlay" role="dialog" aria-modal="true" aria-label="노래 검색" aria-hidden="true">
  <header class="msearch-top">
    <button type="button" class="msearch-back" id="mobile-search-back" aria-label="검색 닫기">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>
    </button>
    <h2 class="msearch-title">검색</h2>
    <button type="button" class="msearch-clear" id="mobile-search-clear" aria-label="검색어 지우기" hidden>✕</button>
  </header>
  <div class="msearch-body" id="mobile-search-body">
    <div class="msearch-recent is-empty" id="mobile-search-recent">
      <h3 class="msearch-recent-title" id="mobile-search-recent-title" hidden>최근 검색</h3>
      <div class="msearch-recent-list" id="mobile-search-recent-list"></div>
      <p class="msearch-empty" id="mobile-search-empty">최근 검색 내용이 없습니다</p>
    </div>
    <div class="msearch-results-wrap" id="mobile-search-results-wrap" hidden>
      <div class="card-head msearch-results-head">
        <h3>🔎 검색 결과 <span class="search-live-status" id="mobile-search-live-status" hidden>검색 중…</span></h3>
      </div>
      <div class="track-list msearch-results" id="mobile-search-results"></div>
    </div>
  </div>
  <form class="msearch-dock" id="mobile-search-form" role="search">
    <div class="msearch-pill">
      <label class="sr-only" for="mobile-search-input">노래 검색</label>
      <input id="mobile-search-input" class="msearch-input" type="search" autocomplete="off" enterkeyhint="search" maxlength="200" placeholder="검색">
      <button type="submit" class="msearch-submit" id="mobile-search-submit" aria-label="검색">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="M20 20l-3.2-3.2"/></svg>
      </button>
    </div>
  </form>
</section>

<div class="settings-backdrop" id="settings-backdrop"></div>
<section class="settings-modal settings-card" id="settings-modal" role="dialog" aria-modal="true" aria-labelledby="settings-title" aria-hidden="true">
  <div class="settings-head">
    <h2 id="settings-title">⚙️ 설정</h2>
    <button type="button" class="settings-close" id="settings-close" aria-label="설정 닫기">✕</button>
  </div>
  <div class="settings-grid">
  <div class="settings-col">
  <div class="settings-section">
    <h3>테마</h3>
    <div class="theme-seg" id="theme-seg" role="radiogroup" aria-label="테마">
      <span class="seg-glass-pill" id="theme-glass-pill" aria-hidden="true"></span>
      <button type="button" class="theme-opt" data-theme-option="dark" role="radio" aria-checked="false">🌙 다크</button>
      <button type="button" class="theme-opt" data-theme-option="light" role="radio" aria-checked="false">☀️ 라이트</button>
      <button type="button" class="theme-opt" data-theme-option="system" role="radio" aria-checked="false">🖥️ 시스템</button>
    </div>
  </div>
  <div class="settings-section">
    <h3>배경 효과</h3>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="ambient-blur-slider">블러 강도</label><span class="ambient-value" id="ambient-blur-value">42%</span></div>
      <input type="range" class="ambient-range" id="ambient-blur-slider" min="0" max="100" step="1" value="42" aria-label="배경 블러 강도">
    </div>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="ambient-opacity-slider">배경 진하기</label><span class="ambient-value" id="ambient-opacity-value">60%</span></div>
      <input type="range" class="ambient-range" id="ambient-opacity-slider" min="0" max="100" step="1" value="60" aria-label="배경 진하기">
    </div>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="glass-blur-slider">유리 블러</label><span class="ambient-value" id="glass-blur-value">10px</span></div>
      <input type="range" class="ambient-range" id="glass-blur-slider" min="0" max="16" step="1" value="10" aria-label="유리 블러">
    </div>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="glass-opacity-slider">유리 투명도</label><span class="ambient-value" id="glass-opacity-value">72%</span></div>
      <input type="range" class="ambient-range" id="glass-opacity-slider" min="0" max="100" step="1" value="72" aria-label="유리 투명도">
    </div>
    <button type="button" class="btn-ghost ambient-reset" id="ambient-reset-btn">기본값</button>
  </div>
  </div>
  <div class="settings-col">
  <div class="settings-section" id="lyric-style-section">
    <h3>가사 스타일</h3>
    <div class="ambient-control">
      <div class="ambient-control-head"><span>글씨 색 (활성 줄)</span><span class="ambient-value" id="lyric-color-value">기본</span></div>
      <div class="lyric-swatches" id="lyric-swatches" role="group" aria-label="활성 가사 줄 색상">
        <button type="button" class="lyric-swatch active" data-lyric-color="auto" aria-label="기본 (다크/라이트 자동)" title="기본" role="radio" aria-checked="true"></button>
        <button type="button" class="lyric-swatch" data-lyric-color="#ffffff" aria-label="화이트" title="화이트" role="radio" aria-checked="false" style="background-color:#ffffff"></button>
        <button type="button" class="lyric-swatch" data-lyric-color="#38bdf8" aria-label="스카이" title="스카이" role="radio" aria-checked="false" style="background-color:#38bdf8"></button>
        <button type="button" class="lyric-swatch" data-lyric-color="#5eead4" aria-label="민트" title="민트" role="radio" aria-checked="false" style="background-color:#5eead4"></button>
        <button type="button" class="lyric-swatch" data-lyric-color="#fb7185" aria-label="핑크" title="핑크" role="radio" aria-checked="false" style="background-color:#fb7185"></button>
        <button type="button" class="lyric-swatch" data-lyric-color="#fbbf24" aria-label="골드" title="골드" role="radio" aria-checked="false" style="background-color:#fbbf24"></button>
        <input type="color" class="lyric-color-picker" id="lyric-color-picker" value="#ffd166" aria-label="직접 색 고르기" title="직접 색 고르기">
      </div>
    </div>
    <div class="ambient-control">
      <div class="ambient-control-head"><span>글씨 두께 (활성 줄)</span></div>
      <div class="theme-seg" id="lyric-weight-seg" role="radiogroup" aria-label="활성 가사 줄 글씨 두께">
        <span class="seg-glass-pill" id="lyric-weight-glass-pill" aria-hidden="true"></span>
        <button type="button" class="theme-opt lyric-weight-opt" data-lyric-weight="600" role="radio" aria-checked="false">600 보통</button>
        <button type="button" class="theme-opt lyric-weight-opt" data-lyric-weight="700" role="radio" aria-checked="false">700 굵게</button>
        <button type="button" class="theme-opt lyric-weight-opt active" data-lyric-weight="800" role="radio" aria-checked="true">800 진하게</button>
        <button type="button" class="theme-opt lyric-weight-opt" data-lyric-weight="900" role="radio" aria-checked="false">900 아주 굵게</button>
      </div>
    </div>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="lyric-size-slider">글씨 크기</label><span class="ambient-value" id="lyric-size-value">100%</span></div>
      <input type="range" class="ambient-range" id="lyric-size-slider" min="80" max="140" step="5" value="100" aria-label="가사 글씨 크기">
    </div>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="lyrics-blur-slider">가사 배경 블러</label><span class="ambient-value" id="lyrics-blur-value">52%</span></div>
      <input type="range" class="ambient-range" id="lyrics-blur-slider" min="0" max="100" step="1" value="52" aria-label="가사 배경 블러">
    </div>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="lyrics-dim-slider">가사 배경 진하기</label><span class="ambient-value" id="lyrics-dim-value">45%</span></div>
      <input type="range" class="ambient-range" id="lyrics-dim-slider" min="0" max="100" step="1" value="45" aria-label="가사 배경 진하기">
    </div>
    <p class="settings-note" id="lyrics-bg-note">가사 전체화면 전용 배경이에요. 뮤직 대시보드의 블러 강도·배경 진하기와 따로 움직여요.</p>
    <button type="button" class="btn-ghost ambient-reset" id="lyric-style-reset-btn">기본값</button>
  </div>
  <div class="settings-section" id="crossfade-section">
    <h3>재생 전환</h3>
    <div class="ambient-control">
      <div class="ambient-control-head"><label for="crossfade-slider">🎧 크로스페이드 (곡 간 전환)</label><span class="ambient-value" id="crossfade-value">3초</span></div>
      <input type="range" class="ambient-range" id="crossfade-slider" min="0" max="10" step="1" value="3" aria-label="크로스페이드 (곡 간 전환)">
    </div>
    <p class="settings-note" id="crossfade-note">삼성 뮤직처럼 곡이 끝나기 직전 다음 노래를 미리 겹쳐 부드럽게 전환해요. 0초면 끔 · 변경하면 모든 청취자에게 바로 적용돼요.</p>
  </div>
  <div class="settings-section">
    <h3>애니메이션 느낌</h3>
    <div class="theme-seg" id="motion-seg" role="radiogroup" aria-label="애니메이션 느낌">
      <span class="seg-glass-pill" id="motion-glass-pill" aria-hidden="true"></span>
      <button type="button" class="motion-opt" data-motion-option="calm" role="radio" aria-checked="false">차분한</button>
      <button type="button" class="motion-opt" data-motion-option="comfort" role="radio" aria-checked="true">컴포트</button>
      <button type="button" class="motion-opt" data-motion-option="lively" role="radio" aria-checked="false">활발한</button>
    </div>
    <p class="motion-hint">차분한(빠르고 담백) · 컴포트(부드러운 글라이드) · 활발한(통통 스프링)</p>
  </div>
  <div class="settings-section">
    <h3>리퀴드 글래스</h3>
    <label class="glass-toggle" for="glass-enabled-toggle">
      <span class="glass-toggle-text">
        <span class="glass-toggle-title">리퀴드 글래스</span>
        <span class="glass-toggle-desc">카드·사이드바·플레이어 바에 유리 블러와 광택 효과를 켜요. 끄면 반투명 단색 표면으로 가볍게 그려요. 배경과 가사 블러는 그대로예요.</span>
      </span>
      <input type="checkbox" class="glass-switch" id="glass-enabled-toggle" role="switch" aria-label="리퀴드 글래스" checked>
    </label>
  </div>
  </div>
  </div>
  <div class="settings-section">
    <h3>계정</h3>
    <div class="settings-account">
      <div class="settings-account-avatar" id="settings-account-avatar"><span aria-hidden="true">👤</span></div>
      <div class="settings-account-meta">
        <div class="settings-account-name" id="settings-account-name">로그인하지 않음</div>
        <div class="settings-account-sub" id="settings-account-sub">공개 모드로 사용 중</div>
      </div>
    </div>
    <a class="btn-white settings-login" id="discord-login-btn" href="/api/auth/login" hidden>🔐 Discord 로그인</a>
    <p class="settings-note" id="settings-login-note" hidden>Discord 로그인은 .env 에 DISCORD_CLIENT_ID · DISCORD_CLIENT_SECRET 을 넣으면 켜져요.</p>
    <button type="button" class="btn-ghost settings-logout" id="settings-logout-btn" hidden>로그아웃</button>
  </div>
  <p class="settings-foot">Bot UI <span id="settings-version">__VERSION_BADGE__</span></p>
</section>

<div id="toast" class="toast" role="status" aria-live="polite" hidden></div>
<!-- Bot UI 13.4: 유휴 절전 모드 — 60초 무입력 시 html[data-idle="1"] 과 함께 보인다 -->
<span class="idle-pill" id="idle-pill" aria-live="polite">💤 절전 중 · 움직이면 깨어남</span>
<script>
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var toastTimer = null;
  var toastHideTimer = null;
  var IS_ADMIN_PAGE = !!document.querySelector("[data-admin-authenticated]");
  var state = {
    status: null,
    selectedGuildId: null,
    selectedChannelId: "",
    voiceManualChannelId: "",
    volumeDragging: false,
    volumeTarget: 100,
    volumeSeq: 0,
    volumeLockUntil: 0,
    volumeTimer: null,
    volumeLastSentAt: 0,
    volumeInFlight: false,
    volumePending: null,
    volumePendingFinal: false,
    lastVolume: 100,
    crossfadeSeconds: 3,
    playerKey: "",
    uptimeBase: 0,
    uptimeBaseAt: 0,
    cumulativeBase: 0,
    cumulativeBaseAt: 0,
    firstStartedAt: 0,
    firstStartedAtText: "",
    uptimeHistory: [],
    uptimeHistorySignature: "",
    uptimeTooltipIndex: -1,
    seekDragging: false,
    seeking: false,
    seekSeq: 0,
    seekLockUntil: 0,
    seekPreview: null,
    seekCommitTarget: null
  };
  // 볼륨 실시간 페이더: 드래그 중 ~80ms 마다 조용히 반영하고, 마지막 명령 뒤에는
  // 잠금 시간 동안 늦게 도착한 폴링이 슬라이더를 옛 값으로 되돌리지 못하게 한다
  var VOLUME_LIVE_THROTTLE_MS = 80;
  // Bot UI 12.4: WebSocket 이 열려 있을 때는 ~28ms(프레임 단위)로 바로바로 보낸다
  var VOLUME_WS_THROTTLE_MS = 28;
  // 볼륨 잠금: 드래그·터치 시작부터 2.5초 동안, 또는 서버가 새 볼륨(target)을 확인해 줄
  // 때까지 늦게 도착한 폴링·옛 응답이 슬라이더·수치를 옛 값으로 되돌리지 못하게 한다
  var VOLUME_LOCK_MS = 2500;
  var VOLUME_CONFIRM_LOCK_MS = 1800;
  // 탐색(seek)은 ffmpeg 재시작이 필요해 포인터를 놓을 때 1번만 보내고, 응답 뒤에도
  // 서버가 새 위치를 확인해 줄 때까지 1.8초 더 잠가 늦은 폴링·틱이 위치를 되돌리지 못하게 한다
  var SEEK_LOCK_MS = 2500;
  var SEEK_CONFIRM_LOCK_MS = 1800;
  var progress = { playing: false, paused: false, base: 0, baseAt: 0, duration: 0, live: false };

  function fmtText(value) {
    if (value === null || value === undefined || value === "") { return "—"; }
    return String(value);
  }
  function setText(id, value) {
    var el = $(id);
    if (!el) { return; }
    var next = fmtText(value);
    if (el.textContent !== next) { el.textContent = next; }
  }
  // SVGElement 는 el.hidden 프로퍼티가 hidden 속성으로 이어지지 않는다(재생/일시정지
  // 아이콘이 영원히 바뀌지 않던 원인). 모든 아이콘 표시 전환은 속성+style 로 확실히 한다.
  function setVisible(el, visible) {
    if (!el) { return; }
    if (visible) {
      el.removeAttribute("hidden");
      el.style.display = "";
    } else {
      el.setAttribute("hidden", "");
      el.style.display = "none";
    }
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
  function pad2(n) { return (n < 10 ? "0" : "") + n; }
  function timeText() {
    var d = new Date();
    return pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }
  function fmtClock(sec) {
    var t = Number(sec);
    if (!isFinite(t) || t < 0) { t = 0; }
    t = Math.floor(t);
    var h = Math.floor(t / 3600);
    var m = Math.floor((t % 3600) / 60);
    var s = t % 60;
    return h > 0 ? h + ":" + pad2(m) + ":" + pad2(s) : m + ":" + pad2(s);
  }
  function setSync(text, isError) {
    var el = $("sync-status");
    if (!el) { return; }
    el.textContent = text;
    el.className = "sync" + (isError ? " error" : "");
  }
  function hideToast() {
    var toast = $("toast");
    if (!toast || toast.hidden) { return; }
    toast.classList.add("is-closing");
    if (toastHideTimer) { clearTimeout(toastHideTimer); }
    toastHideTimer = setTimeout(function () {
      toastHideTimer = null;
      toast.hidden = true;
      toast.classList.remove("is-closing");
    }, 240);
  }
  function showToast(message, kind) {
    var toast = $("toast");
    if (!toast) { return; }
    if (toastHideTimer) { clearTimeout(toastHideTimer); toastHideTimer = null; }
    toast.textContent = message;
    toast.classList.remove("is-closing");
    toast.className = "toast" + (kind ? " " + kind : "");
    toast.hidden = false;
    if (toastTimer) { clearTimeout(toastTimer); }
    toastTimer = setTimeout(function () { toastTimer = null; hideToast(); }, 3600);
  }
  function currentGuildId() {
    var sel = guildSelects[0];
    var value = (sel && sel.value) || state.selectedGuildId || "";
    if (!value && state.status && state.status.selected_guild_id) {
      value = state.status.selected_guild_id;
    }
    return String(value || "");
  }
  function readStored(key) {
    try { return window.localStorage.getItem(key) || ""; } catch (err) { return ""; }
  }
  function storeValue(key, value) {
    try { window.localStorage.setItem(key, value); } catch (err) {}
  }
  function removeStored(key) {
    try { window.localStorage.removeItem(key); } catch (err) {}
  }
  function readSession(key) {
    try { return window.sessionStorage.getItem(key) || ""; } catch (err) { return ""; }
  }
  function storeSession(key, value) {
    try { window.sessionStorage.setItem(key, value); } catch (err) {}
  }

  // ----- 탭 -----
  var tabButtons = Array.prototype.slice.call(document.querySelectorAll(".nav-btn[data-tab], .mtab[data-tab]"));
  var panels = Array.prototype.slice.call(document.querySelectorAll("[data-panel]"));
  // Bot UI 13.1: 지금 보이는 탭 — 숨은 탭의 진행률·가동시간 틱을 통째로 건너뛴다
  var activeTab = "music";
  // Bot UI 14.2: 진행률 그리기 캐시 — 부트 초반 activateTab(initialTab) → renderProgress() 가 먼저 불려도 안전하도록 여기서 초기화한다
  var progressPaint = { pct: "", elapsed: null, total: null };
  function activateTab(name) {
    activeTab = name;
    // Bot UI 14.5: 모바일 🔍 플로팅 검색 버튼은 뮤직 탭에서만 보인다 (다른 탭의 버튼·목록을 가리지 않도록)
    document.documentElement.setAttribute("data-tab", name);
    tabButtons.forEach(function (btn) {
      var on = btn.getAttribute("data-tab") === name;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-current", on ? "page" : "false");
    });
    panels.forEach(function (panel) {
      panel.hidden = panel.getAttribute("data-panel") !== name;
    });
    storeSession("botui_tab", name);
    // Bot UI 14.3: 탭을 바꾸면 이전 탭에서 내려 둔 스크롤 위치가 남지 않게 항상 맨 위에서 시작한다
    // (폴드·태블릿에서 페이지 헤더가 상단 바 뒤에 파묻히던 문제 해결 · 모든 화면 폭에서 안전)
    try {
      window.scrollTo({ top: 0, left: 0, behavior: "auto" });
    } catch (err) {
      try { window.scrollTo(0, 0); } catch (err2) {}
    }
    try {
      if (document.scrollingElement) { document.scrollingElement.scrollTop = 0; }
      var mainScroll = document.querySelector(".main-col");
      if (mainScroll) { mainScroll.scrollTop = 0; }
      var contentScroll = document.querySelector(".content");
      if (contentScroll) { contentScroll.scrollTop = 0; }
    } catch (err3) {}
    scheduleNavGlassPill();
    scheduleMtabGlassPill();
    // Bot UI 15.5: 탭을 바꾸면 폴드에서 내려갔던 하단 플레이어 바를 바로 다시 올린다
    resetFoldPlayerBar();
    // 탭을 바꾸면 그 탭의 시계를 즉시 한 번 그린다 (1000ms 틱은 그동안 쉬고 있었음)
    if (name === "status") { renderUptime(); }
    else if (name === "music") { renderProgress(); }
  }
  var suppressMtabClick = false;
  var suppressMtabClickTimer = null;
  function suppressNextMtabClick() {
    suppressMtabClick = true;
    if (suppressMtabClickTimer) { clearTimeout(suppressMtabClickTimer); }
    suppressMtabClickTimer = setTimeout(function () { suppressMtabClick = false; suppressMtabClickTimer = null; }, 80);
  }
  tabButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (suppressMtabClick) { return; }
      activateTab(btn.getAttribute("data-tab"));
    });
  });
  var initialTab = IS_ADMIN_PAGE ? (readSession("botui_tab") || "music") : "music";
  if (!document.querySelector('[data-panel="' + initialTab + '"]')) { initialTab = "music"; }

  // ----- Bot UI 13.0: 사이드바 Liquid Glass 활성 알약(#nav-glass-pill) — GPU 합성 translate3d 만 사용 -----
  var navEl = document.querySelector(".nav");
  var navGlassPill = $("nav-glass-pill");
  var navPillRaf = 0;
  var railScrub = null;
  function positionNavGlassPill() {
    var centerClientY = arguments.length ? arguments[0] : undefined;
    navPillRaf = 0;
    if (!navEl || !navGlassPill) { return; }
    // Bot UI 15.5: 레일 세로 드래그 중에는 손가락 위치를 따라가느라 다른 스케줄된 재배치를 잠시 무시한다
    if (railScrub && railScrub.dragging && typeof centerClientY !== "number") { return; }
    var activeBtn = navEl.querySelector(".nav-btn.active");
    if (!activeBtn) { navGlassPill.classList.remove("is-ready"); return; }
    var h = activeBtn.offsetHeight;
    var w = navEl.clientWidth || navEl.offsetWidth;
    if (!h || !w) { navGlassPill.classList.remove("is-ready"); return; }
    // Bot UI 15.4: 폴드 접힘 레일에서는 활성 아이콘을 감싸는 44×44 원형 리퀴드 글래스 캡슐,
    // 펼침 드로어(그리고 PC 사이드바)에서는 탭 행 전체를 덮는 알약(border-radius 999px)
    var root = document.documentElement;
    var foldCollapsed = !!root && root.getAttribute("data-fold-rail") === "collapsed";
    var pillW = w;
    var pillH = h;
    var pillY = activeBtn.offsetTop;
    if (foldCollapsed) {
      pillW = 44; pillH = 44; pillY = activeBtn.offsetTop + Math.round((h - 44) / 2);
      // Bot UI 15.5: 손가락이 레일 위를 세로로 쓸 때 캡슐이 손가락을 따라 미끄러진다 (첫·마지막 아이콘 범위로 제한)
      if (typeof centerClientY === "number") {
        var navRect = navEl.getBoundingClientRect();
        var scrubBtns = navEl.querySelectorAll(".nav-btn");
        if (scrubBtns.length) {
          var firstBtn = scrubBtns[0];
          var lastBtn = scrubBtns[scrubBtns.length - 1];
          var minPillY = firstBtn.offsetTop + Math.round((firstBtn.offsetHeight - 44) / 2);
          var maxPillY = lastBtn.offsetTop + Math.round((lastBtn.offsetHeight - 44) / 2);
          var followY = centerClientY - (navRect.top || 0) - 22;
          pillY = Math.max(minPillY, Math.min(maxPillY, followY));
        }
      }
    }
    navGlassPill.style.width = pillW + "px";
    navGlassPill.style.height = pillH + "px";
    navGlassPill.style.transform = "translate3d(0, " + pillY + "px, 0)";
    navGlassPill.classList.add("is-ready");
  }
  function scheduleNavGlassPill() {
    if (!navGlassPill || navPillRaf) { return; }
    navPillRaf = window.requestAnimationFrame(function () { positionNavGlassPill(); });
  }
  if (navEl && navGlassPill) {
    window.addEventListener("resize", scheduleNavGlassPill);
    navEl.addEventListener("scroll", scheduleNavGlassPill, { passive: true });
    window.addEventListener("load", scheduleNavGlassPill);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(scheduleNavGlassPill).catch(function () {});
    }
  }

  // ----- Bot UI 14.2: 사이드바 "이 대시보드에서 할 수 있는 것" 접이식 기능 안내 -----
  var sideGuideBtn = $("side-guide-btn");
  var sideGuidePop = $("side-guide-pop");
  function setSideGuideOpen(open) {
    if (!sideGuideBtn || !sideGuidePop) { return; }
    sideGuidePop.hidden = !open;
    sideGuideBtn.setAttribute("aria-expanded", open ? "true" : "false");
    sideGuideBtn.classList.toggle("open", !!open);
  }
  if (sideGuideBtn && sideGuidePop) {
    setSideGuideOpen(false);
    sideGuideBtn.addEventListener("click", function () {
      setSideGuideOpen(sideGuideBtn.getAttribute("aria-expanded") !== "true");
    });
    document.addEventListener("keydown", function (ev) {
      if (ev && ev.key === "Escape" && sideGuideBtn.getAttribute("aria-expanded") === "true") {
        setSideGuideOpen(false);
      }
    });
  }

  // ----- Bot UI 13.0: 모바일 하단 탭 바 Liquid Glass 알약(#mtab-glass-pill) + 좌우 스와이프 글라이드 -----
  var mobileTabbar = document.querySelector(".mobile-tabbar");
  var mtabGlassPill = $("mtab-glass-pill");
  var MTAB_PILL_W = 48;
  var mtabPillRaf = 0;
  var mtabDrag = null;
  function mtabButtonsList() {
    return Array.prototype.slice.call(document.querySelectorAll(".mtab[data-tab]"));
  }
  function positionMtabGlassPill(centerClientX) {
    mtabPillRaf = 0;
    if (!mobileTabbar || !mtabGlassPill) { return; }
    var barRect = mobileTabbar.getBoundingClientRect();
    if (!barRect.width) { mtabGlassPill.classList.remove("is-ready"); return; }
    var buttons = mtabButtonsList();
    if (!buttons.length) { return; }
    var active = mobileTabbar.querySelector(".mtab.active") || buttons[0];
    var center;
    if (typeof centerClientX === "number") {
      center = centerClientX - barRect.left;
    } else {
      var r = active.getBoundingClientRect();
      center = r.left - barRect.left + r.width / 2;
    }
    var minCenter = MTAB_PILL_W / 2 + 2;
    var maxCenter = barRect.width - MTAB_PILL_W / 2 - 2;
    center = Math.max(minCenter, Math.min(maxCenter, center));
    mtabGlassPill.style.width = MTAB_PILL_W + "px";
    mtabGlassPill.style.transform = "translate3d(" + (center - MTAB_PILL_W / 2) + "px, 0, 0)";
    mtabGlassPill.classList.add("is-ready");
  }
  function scheduleMtabGlassPill() {
    if (!mtabGlassPill || mtabPillRaf) { return; }
    mtabPillRaf = window.requestAnimationFrame(function () { positionMtabGlassPill(); });
  }
  if (mobileTabbar && mtabGlassPill) {
    mobileTabbar.addEventListener("pointerdown", function (ev) {
      if (ev.button !== undefined && ev.button !== 0) { return; }
      var btn = ev.target && ev.target.closest ? ev.target.closest(".mtab[data-tab]") : null;
      if (!btn) { return; }
      mtabDrag = { id: ev.pointerId, startX: ev.clientX, startY: ev.clientY, dragging: false };
    });
    window.addEventListener("pointermove", function (ev) {
      if (!mtabDrag || ev.pointerId !== mtabDrag.id) { return; }
      var dx = ev.clientX - mtabDrag.startX;
      var dy = ev.clientY - mtabDrag.startY;
      if (!mtabDrag.dragging) {
        if (Math.abs(dx) < 8 || Math.abs(dx) < Math.abs(dy)) { return; }
        mtabDrag.dragging = true;
        mtabGlassPill.classList.add("is-dragging");
      }
      positionMtabGlassPill(ev.clientX);
    }, { passive: true });
    var endMtabDrag = function (ev) {
      if (!mtabDrag || (ev && ev.pointerId !== undefined && ev.pointerId !== mtabDrag.id)) { return; }
      var drag = mtabDrag;
      mtabDrag = null;
      if (!drag.dragging) { return; }
      mtabGlassPill.classList.remove("is-dragging");
      suppressNextMtabClick();
      var pointerX = ev && typeof ev.clientX === "number" ? ev.clientX : drag.startX;
      var buttons = mtabButtonsList();
      var best = null;
      var bestDist = Infinity;
      buttons.forEach(function (b) {
        var r = b.getBoundingClientRect();
        var d = Math.abs((r.left + r.width / 2) - pointerX);
        if (d < bestDist) { bestDist = d; best = b; }
      });
      if (best) { activateTab(best.getAttribute("data-tab")); }
      scheduleMtabGlassPill();
    };
    window.addEventListener("pointerup", endMtabDrag, { passive: true });
    window.addEventListener("pointercancel", endMtabDrag, { passive: true });
    window.addEventListener("resize", scheduleMtabGlassPill);
    window.addEventListener("load", scheduleMtabGlassPill);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(scheduleMtabGlassPill).catch(function () {});
    }
  }
  activateTab(initialTab);

  // ----- Bot UI 13.2: iOS식 슬라이딩 세그먼트 Liquid Glass 캡슐 (테마 · 애니메이션 느낌) -----
  var segGroups = Array.prototype.slice.call(document.querySelectorAll(".theme-seg"));
  var segPillRaf = 0;
  function positionSegGlassPills() {
    segPillRaf = 0;
    segGroups.forEach(function (seg) {
      var pill = seg.querySelector(".seg-glass-pill");
      var active = seg.querySelector(".active");
      if (!pill) { return; }
      if (!active || !active.offsetWidth || !seg.offsetWidth) {
        pill.classList.remove("is-ready");
        return;
      }
      pill.style.width = active.offsetWidth + "px";
      pill.style.transform = "translate3d(" + active.offsetLeft + "px, 0, 0)";
      pill.classList.add("is-ready");
    });
  }
  function scheduleSegGlassPills() {
    if (!segGroups.length || segPillRaf) { return; }
    segPillRaf = window.requestAnimationFrame(positionSegGlassPills);
  }
  if (segGroups.length) {
    window.addEventListener("resize", scheduleSegGlassPills);
    window.addEventListener("load", scheduleSegGlassPills);
    if (document.fonts && document.fonts.ready) {
      document.fonts.ready.then(scheduleSegGlassPills).catch(function () {});
    }
  }

  // ----- Bot UI 14.1: 부트 순서 안전 — 부트 중 먼저 불릴 수 있는 표·앰비언트 상태를 여기서 먼저 만든다 -----
  // v14.0: applyTheme() 이 GLASS_SURFACES(var) 보다 먼저 불리면 TypeError 로 <script> 전체가 멈춰
  //       '1.5초 자동 갱신 · 불러오는 중…' 에서 영원히 멈추던 문제 → 유리 투명도 상수·표를 applyTheme 위로 옮기고 가드 추가.
  // v14.0: 부트 중 앰비언트 상태를 먼저 초기화한다 — 초기화 전에 revokeAllAmbientBlobs() 가 불려도 TypeError 0.
  // Bot UI 14.0: 유리 투명도 슬라이더 (0~100% · 기본 72%) — 주요 카드·사이드바·상단바·플레이어 바 표면의 알파를 실시간 조절
  // 낮을수록 더 투명한 Liquid Glass, 높을수록 더 뽀얗고 단단한 프로스트 유리
  var GLASS_OPACITY_KEY = "botui_glass_opacity";
  var GLASS_OPACITY_DEFAULT = 72;
  var GLASS_OPACITY_MAX = 100;
  var glassOpacitySlider = $("glass-opacity-slider");
  var glassOpacityValue = $("glass-opacity-value");
  var GLASS_SURFACES = {
    dark: [
      ["--surface-card", 18, 20, 26, 0.72], ["--surface-sidebar", 14, 15, 20, 0.78],
      ["--surface-topbar", 11, 12, 16, 0.78], ["--surface-player", 14, 15, 20, 0.74],
      ["--surface-header", 11, 12, 16, 0.78], ["--surface-tabbar", 11, 12, 16, 0.90],
      ["--surface-mini", 18, 20, 26, 0.78], ["--surface-sheet", 20, 22, 28, 0.86],
      ["--surface-modal", 22, 24, 30, 0.74], ["--surface-dropdown", 18, 20, 26, 0.86]
    ],
    light: [
      ["--surface-card", 255, 255, 255, 0.82], ["--surface-sidebar", 255, 255, 255, 0.84],
      ["--surface-topbar", 255, 255, 255, 0.82], ["--surface-player", 255, 255, 255, 0.84],
      ["--surface-header", 255, 255, 255, 0.84], ["--surface-tabbar", 255, 255, 255, 0.90],
      ["--surface-mini", 255, 255, 255, 0.84], ["--surface-sheet", 255, 255, 255, 0.92],
      ["--surface-modal", 255, 255, 255, 0.86], ["--surface-dropdown", 255, 255, 255, 0.90]
    ]
  };
  function clampGlassOpacity(raw, fallback) {
    var n = Number(raw);
    if (!isFinite(n)) { return fallback; }
    return Math.max(0, Math.min(GLASS_OPACITY_MAX, Math.round(n)));
  }
  function applyGlassOpacity(percent, persist, restoreDefault) {
    if (!GLASS_SURFACES || !GLASS_SURFACES.dark) { return; }   // Bot UI 14.1: 표가 아직 없으면 조용히 건너뛴다 (부트 순서 방어)
    var value = clampGlassOpacity(percent, GLASS_OPACITY_DEFAULT);
    var rootStyle = document.documentElement.style;
    if (restoreDefault || value === GLASS_OPACITY_DEFAULT) {
      GLASS_SURFACES.dark.concat(GLASS_SURFACES.light).forEach(function (row) {
        rootStyle.removeProperty(row[0]);
      });
      rootStyle.removeProperty("--glass-alpha-scale");   // Bot UI 15.3: 폴드 유리 투명도 기본값(다크 0.58 · 라이트 0.62)으로 복귀
      rootStyle.removeProperty("--settings-modal-bg");   // Bot UI 16.0: 설정 모달 기본 유리 표면으로 복귀
    } else {
      var theme = document.documentElement.getAttribute("data-theme") === "light" ? "light" : "dark";
      var scale = value / GLASS_OPACITY_DEFAULT;
      var modalAlpha = 0;
      GLASS_SURFACES[theme].forEach(function (row) {
        var alpha = Math.max(0, Math.min(1, row[4] * scale));
        rootStyle.setProperty(row[0], "rgba(" + row[1] + "," + row[2] + "," + row[3] + "," + alpha.toFixed(3) + ")");
        if (row[0] === "--surface-modal") { modalAlpha = alpha; }
      });
      rootStyle.setProperty("--glass-alpha-scale", scale.toFixed(3));   // Bot UI 15.3: 폴드 Liquid Glass 표면 알파도 같은 비율로 조절
      // Bot UI 16.0: 설정 모달 표면 — 유리 투명도를 따라가되 글자 대비용 베일을 합쳐 알파를 계산한다
      var veil = theme === "light" ? 0.35 : 0.28;
      var combined = 1 - ((1 - modalAlpha) * (1 - veil));
      var modalRgb = theme === "light" ? "255,255,255" : "14,17,24";
      rootStyle.setProperty("--settings-modal-bg", "rgba(" + modalRgb + "," + combined.toFixed(3) + ")");
    }
    if (glassOpacitySlider) { glassOpacitySlider.value = String(value); }
    if (glassOpacityValue) { glassOpacityValue.textContent = value + "%"; }
    if (persist) { storeValue(GLASS_OPACITY_KEY, String(value)); }
  }
  // Bot UI 13.4/14.1: 앰비언트 렌더 상태 — 부트 중 revokeAllAmbientBlobs() 가 불려도 안전하도록 먼저 초기화한다
  var ambientActive = null;
  var ambientUrl = "";
  var ambientResolvedUrl = "";
  var ambientSeq = 0;
  var ambientReleaseTimer = null;
  var ambientRepaintTimer = null;
  var ambientRepaintCacheable = true;
  var ambientLayerUrls = { a: "", b: "" };
  var ambientPendingPreview = null;
  var ambientSettleTimer = null;
  var ambientPaintedKey = "";
  var ambientRenderKey = "";
  var AMBIENT_CACHE_LIMIT = 3;    // Bot UI 13.4: 12 → 3 (blob: URL·디코드 비트맵 메모리 상한을 작게)
  var AMBIENT_SETTLE_MS = 420;    // 슬라이더 드래그가 멈추고 이만큼 조용하면 미리보기 blob 을 정식 캐시로 승격
  // Bot UI 13.4/14.1/16.8: 블러 강도(%)에 따라 프리블러 캔버스 해상도를 적응형으로 고른다.
  // 0% → 캔버스를 건너뛰고 HD 원본(maxresdefault 등) 직행, 1~9% → 1280×720(또렷한 아트워크·가사),
  // 10~24% → 960×540, 25~100% → 640×360(실키 보케 — 240×135 업스케일 흐릿함 제거).
  // 각 티어의 블러 반지름은 960 캔버스 기준 blurPct * 0.55 를 캔버스 폭 비율로 환산한 값이다.
  // Bot UI 16.8: 품질 0.92 · WebP 우선(색띠 없는 매끄러운 그라데이션) · 미지원 브라우저만 JPEG 0.92 폴백.
  var AMBIENT_TIER_CRISP = { key: "hd", w: 1280, h: 720, blurScale: 0.55 * (1280 / 960), quality: 0.92 };
  var AMBIENT_TIER_MID = { key: "md", w: 960, h: 540, blurScale: 0.55, quality: 0.92 };
  var AMBIENT_TIER_BOKEH = { key: "sm", w: 640, h: 360, blurScale: 0.55 * (640 / 960), quality: 0.92 };
  var AMBIENT_MAX_BLUR_PX = 36;
  var AMBIENT_BLUR_PASSES = 2;
  var AMBIENT_SATURATE = 1.42;
  var AMBIENT_WEBP_SUPPORTED = null;
  var AMBIENT_FADE_MS = 950;
  var ytHdCache = {};
  var ytHdOrder = [];
  var ambientBlurCache = {};
  var ambientBlurOrder = [];
  // Bot UI 16.7/16.8: 전체화면 가사 배경도 뮤직 대시보드와 똑같은 블러 파이프라인을 쓴다 —
  //   ambientTierFor(0% HD 원본 · 1~9% 1280×720 · 10~24% 960×540 · 25%+ 640×360) + ambientBlurPx
  //   (960 캔버스 기준 1%당 0.55px · 화면 폭 비율로 환산하면 티어를 넘어도 같은 기울기라 0→100% 끊김 없이 부드럽다).
  var LYRICS_FS_BG_QUALITY = 0.88;
  var lyricsFsBg = { layer: null, sourceUrl: "", objectUrl: "", renderKey: "", seq: 0, raw: false, bitmapKey: "", luminance: null };

  // ----- Bot UI 12.0: 테마 (다크 · 라이트 · 시스템) -----
  var THEME_KEY = "botui_theme";
  var themeButtons = Array.prototype.slice.call(document.querySelectorAll(".theme-opt[data-theme-option]"));
  function currentThemePref() {
    var saved = readStored(THEME_KEY);
    return (saved === "light" || saved === "system") ? saved : "dark";
  }
  function resolveThemePref(pref) {
    if (pref === "system") {
      return (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) ? "light" : "dark";
    }
    return pref === "light" ? "light" : "dark";
  }
  function applyTheme(pref, persist) {
    var mode = (pref === "light" || pref === "system") ? pref : "dark";
    if (persist) { storeValue(THEME_KEY, mode); }
    var resolved = resolveThemePref(mode);
    document.documentElement.setAttribute("data-theme", resolved);
    document.documentElement.setAttribute("data-theme-pref", mode);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) { meta.setAttribute("content", resolved === "light" ? "#eef2f8" : "#0b0b0c"); }
    themeButtons.forEach(function (btn) {
      var on = btn.getAttribute("data-theme-option") === mode;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
    });
    // Bot UI 13.2: 선택한 테마 옵션으로 Liquid Glass 캡슐을 미끄러뜨린다
    scheduleSegGlassPills();
    // Bot UI 12.5: 배경 진하기를 직접 맞춤하지 않았으면 테마 기본값(다크 60% · 라이트 32%)을 따른다
    syncAmbientOpacityForTheme();
    // Bot UI 14.0: 테마가 바뀌면 유리 투명도도 그 테마의 표면 색으로 다시 계산한다
    applyGlassOpacity(readStored(GLASS_OPACITY_KEY) || GLASS_OPACITY_DEFAULT, false);
    // Bot UI 13.1: 테마가 바뀌면 배경도 다시 그린다
    if (typeof scheduleAmbientRepaint === "function") { scheduleAmbientRepaint(0); }
  }
  themeButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      applyTheme(btn.getAttribute("data-theme-option"), true);
    });
  });
  if (window.matchMedia) {
    var themeMedia = window.matchMedia("(prefers-color-scheme: light)");
    var onThemeMediaChange = function () {
      if (currentThemePref() === "system") { applyTheme("system", false); }
    };
    if (themeMedia.addEventListener) { themeMedia.addEventListener("change", onThemeMediaChange); }
    else if (themeMedia.addListener) { themeMedia.addListener(onThemeMediaChange); }
  }

  // ----- Bot UI 12.5: 애니메이션 느낌 3단계 (차분한 · 컴포트 · 활발한) -----
  var MOTION_KEY = "botui_motion_preset";
  var motionButtons = Array.prototype.slice.call(document.querySelectorAll(".motion-opt[data-motion-option]"));
  function currentMotionValue() {
    var raw = document.documentElement.getAttribute("data-motion") || "comfort";
    return (raw === "calm" || raw === "lively") ? raw : "comfort";
  }
  function applyMotionPreset(preset, persist) {
    var mode = (preset === "calm" || preset === "lively") ? preset : "comfort";
    if (persist) { storeValue(MOTION_KEY, mode); }
    document.documentElement.setAttribute("data-motion", mode);
    // Bot UI 17.0: 리퀴드 글래스가 꺼져 있으면 활발한(lively) 은 컴포트(comfort) 로 보이게만 낮춘다 —
    //   저장값(localStorage)은 lively 그대로라 글래스를 다시 켜면 활발한이 그대로 살아난다
    if (mode === "lively" && document.documentElement.getAttribute("data-glass") === "off") {
      document.documentElement.setAttribute("data-motion", "comfort");
      mode = "comfort";
    }
    motionButtons.forEach(function (btn) {
      var on = btn.getAttribute("data-motion-option") === mode;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
    });
    // Bot UI 13.2: 선택한 프리셋의 속도·스프링(--motion-dur · --ease-spring)으로 세그먼트 캡슐 자체가 미끄러진다
    scheduleSegGlassPills();
  }
  motionButtons.forEach(function (btn) {
    btn.addEventListener("click", function () {
      applyMotionPreset(btn.getAttribute("data-motion-option"), true);
    });
  });
  applyMotionPreset(currentMotionValue(), false);

  // ----- Bot UI 17.0: 리퀴드 글래스 켜기/끄기 (localStorage botui_glass_enabled · html[data-glass="off"]) -----
  //   켜짐(기본): 카드·사이드바·플레이어 바에 유리 블러와 광택 효과
  //   꺼짐: 유리 블러·광택만 끄고 반투명 단색 표면으로 — 앰비언트 배경·가사 블러는 그대로 동작
  //   끄면 활발한(lively) 애니메이션 느낌은 컴포트(comfort) 로 보이게만 낮춘다 (저장값은 lively 유지)
  var GLASS_ENABLED_KEY = "botui_glass_enabled";
  var glassEnabledToggle = $("glass-enabled-toggle");
  function applyGlassEnabled(enabled, persist) {
    var on = enabled !== false && enabled !== 0 && enabled !== "0" && enabled !== "false";
    if (persist) { storeValue(GLASS_ENABLED_KEY, on ? "1" : "0"); }
    if (on) { document.documentElement.removeAttribute("data-glass"); }
    else { document.documentElement.setAttribute("data-glass", "off"); }
    if (glassEnabledToggle) { glassEnabledToggle.checked = on; }
    // 저장된 애니메이션 느낌을 다시 계산한다 — 글래스 끔 + 활발한 → 컴포트로 보이게 (저장값은 그대로)
    var savedMotion = readStored(MOTION_KEY) || "comfort";
    if (savedMotion !== "calm" && savedMotion !== "lively") { savedMotion = "comfort"; }
    applyMotionPreset(savedMotion, false);
    if (typeof scheduleAmbientRepaint === "function") { scheduleAmbientRepaint(0); }
    if (typeof scheduleSegGlassPills === "function") { scheduleSegGlassPills(); }
  }
  if (glassEnabledToggle) {
    glassEnabledToggle.addEventListener("change", function () { applyGlassEnabled(glassEnabledToggle.checked, true); });
  }
  applyGlassEnabled(readStored(GLASS_ENABLED_KEY) !== "0", false);

  // ----- Bot UI 12.5: 배경 효과 (블러 강도 · 배경 진하기) 슬라이더 — 사용자별 localStorage -----
  var AMBIENT_BLUR_KEY = "botui_ambient_blur";
  var AMBIENT_OPACITY_KEY = "botui_ambient_opacity";
  var AMBIENT_DEFAULT_BLUR = 42;          // % — CSS 에서는 42px 로 매핑된다
  var AMBIENT_DEFAULT_OPACITY_DARK = 60;  // %
  var AMBIENT_DEFAULT_OPACITY_LIGHT = 20; // % — Bot UI 13.4: 32 → 20 (라이트 모드 차분한 배경)
  var ambientBlurSlider = $("ambient-blur-slider");
  var ambientOpacitySlider = $("ambient-opacity-slider");
  var ambientBlurValue = $("ambient-blur-value");
  var ambientOpacityValue = $("ambient-opacity-value");
  var ambientResetBtn = $("ambient-reset-btn");
  // Bot UI 13.4/14.1: 리퀴드 글래스 블러(유리 블러) 슬라이더 — 0~16px · 기본 10px · 0px 은 none(블러 비용 0)
  // Bot UI 14.1: HiDPI(2560×1600) 에서 16px 초과 backdrop-filter 는 Intel Arc 에서 버겁다 — 상한 24 → 16
  var GLASS_BLUR_KEY = "botui_glass_blur";
  var GLASS_BLUR_DEFAULT = 10;
  var GLASS_BLUR_MAX = 16;
  var glassBlurSlider = $("glass-blur-slider");
  var glassBlurValue = $("glass-blur-value");
  function clampGlassBlur(raw, fallback) {
    var n = Number(raw);
    if (!isFinite(n)) { return fallback; }
    return Math.max(0, Math.min(GLASS_BLUR_MAX, Math.round(n)));
  }
  function applyGlassBlur(px, persist, restoreDefault) {
    var value = clampGlassBlur(px, GLASS_BLUR_DEFAULT);
    if (restoreDefault) {
      document.documentElement.style.removeProperty("--glass-blur");   // CSS 기본값(blur(10px) saturate(150%))으로 복귀
      document.documentElement.style.removeProperty("--glass-blur-px");   // Bot UI 15.2: 폴드 표면 블러도 기본값으로 복귀
      document.documentElement.removeAttribute("data-glass-blur");
    } else if (value <= 0) {
      document.documentElement.style.setProperty("--glass-blur", "none");   // 0px: GPU 블러 비용 0
      document.documentElement.style.setProperty("--glass-blur-px", "0px");   // Bot UI 15.2: 폴드 backdrop 블러도 0px
      // Bot UI 16.3: 0px 이면 backdrop-filter 자체를 끈다 — blur(0px) saturate(...) 도 매 프레임 백드롭 리드백·셰이더를 쓴다
      document.documentElement.setAttribute("data-glass-blur", "0");
    } else {
      document.documentElement.style.setProperty("--glass-blur", "blur(" + value + "px) saturate(150%)");
      document.documentElement.style.setProperty("--glass-blur-px", value + "px");   // Bot UI 15.2: blur(var(--glass-blur-px)) 용 픽셀 값
      document.documentElement.removeAttribute("data-glass-blur");
    }
    if (glassBlurSlider) { glassBlurSlider.value = String(value); }
    if (glassBlurValue) { glassBlurValue.textContent = value + "px"; }
    if (persist) { storeValue(GLASS_BLUR_KEY, String(value)); }
  }
  // (Bot UI 14.1: GLASS_OPACITY_KEY · GLASS_OPACITY_DEFAULT · GLASS_OPACITY_MAX · GLASS_SURFACES · applyGlassOpacity 는
  //  applyTheme() 보다 위(테마 섹션 앞)로 옮겼다 — 부트 순서상 undefined 참조로 스크립트가 멈추지 않게)
  function clampAmbientPercent(raw, fallback) {
    var n = Number(raw);
    if (!isFinite(n)) { return fallback; }
    return Math.max(0, Math.min(100, Math.round(n)));
  }
  function defaultAmbientOpacity() {
    return document.documentElement.getAttribute("data-theme") === "light" ? AMBIENT_DEFAULT_OPACITY_LIGHT : AMBIENT_DEFAULT_OPACITY_DARK;
  }
  function updateAmbientLabels() {
    if (ambientBlurSlider && ambientBlurValue) { ambientBlurValue.textContent = clampAmbientPercent(ambientBlurSlider.value, AMBIENT_DEFAULT_BLUR) + "%"; }
    if (ambientOpacitySlider && ambientOpacityValue) { ambientOpacityValue.textContent = clampAmbientPercent(ambientOpacitySlider.value, defaultAmbientOpacity()) + "%"; }
  }
  function applyAmbientBlur(percent, persist) {
    var value = clampAmbientPercent(percent, AMBIENT_DEFAULT_BLUR);
    var changed = value !== Math.round(ambientBlurPercent());   // Bot UI 14.1: 값이 그대로면 재렌더 없음
    // 슬라이더는 % 로 보여 주고, 실제 블러 반지름은 같은 숫자의 px 로 매핑한다 (42% → 42px)
    document.documentElement.style.setProperty("--ambient-blur", value + "px");
    if (ambientBlurSlider) { ambientBlurSlider.value = String(value); }
    updateAmbientLabels();
    if (persist) { storeValue(AMBIENT_BLUR_KEY, String(value)); }
    // Bot UI 13.4: 블러 강도가 바뀌면 120ms 디바운스로 적응형 티어 비트맵을 다시 굽는다
    // (드래그 중 미리보기는 cacheable=false — 멈춰서 조용해지면 settleAmbientPreview 가 정식 캐시로 승격)
    // Bot UI 14.1: 같은 블러% 면 다시 굽지 않는다 — URL + 블러% 가 그대로일 때 중복 렌더 금지
    if (changed && typeof scheduleAmbientRepaint === "function") { scheduleAmbientRepaint(120, false); }
  }
  function applyAmbientOpacity(percent, persist) {
    var value = clampAmbientPercent(percent, defaultAmbientOpacity());
    document.documentElement.style.setProperty("--ambient-opacity", String(value / 100));
    if (ambientOpacitySlider) { ambientOpacitySlider.value = String(value); }
    updateAmbientLabels();
    if (persist) { storeValue(AMBIENT_OPACITY_KEY, String(value)); }
  }
  function syncAmbientOpacityForTheme() {
    if (readStored(AMBIENT_OPACITY_KEY) !== "") { return; }
    document.documentElement.style.removeProperty("--ambient-opacity");
    if (ambientOpacitySlider) { ambientOpacitySlider.value = String(defaultAmbientOpacity()); }
    updateAmbientLabels();
  }
  function loadAmbientPrefs() {
    var savedBlur = readStored(AMBIENT_BLUR_KEY);
    if (savedBlur !== "") {
      var blur = clampAmbientPercent(savedBlur, AMBIENT_DEFAULT_BLUR);
      document.documentElement.style.setProperty("--ambient-blur", blur + "px");
      if (ambientBlurSlider) { ambientBlurSlider.value = String(blur); }
    }
    var savedOpacity = readStored(AMBIENT_OPACITY_KEY);
    if (savedOpacity !== "") {
      var opacity = clampAmbientPercent(savedOpacity, defaultAmbientOpacity());
      document.documentElement.style.setProperty("--ambient-opacity", String(opacity / 100));
      if (ambientOpacitySlider) { ambientOpacitySlider.value = String(opacity); }
    } else if (ambientOpacitySlider) {
      ambientOpacitySlider.value = String(defaultAmbientOpacity());
    }
    var savedGlass = readStored(GLASS_BLUR_KEY);
    if (savedGlass !== "") {
      applyGlassBlur(savedGlass, false, false);
    } else if (glassBlurSlider) {
      glassBlurSlider.value = String(GLASS_BLUR_DEFAULT);
    }
    var savedGlassOpacity = readStored(GLASS_OPACITY_KEY);
    if (savedGlassOpacity !== "") {
      applyGlassOpacity(savedGlassOpacity, false);
    } else if (glassOpacitySlider) {
      glassOpacitySlider.value = String(GLASS_OPACITY_DEFAULT);
      if (glassOpacityValue) { glassOpacityValue.textContent = GLASS_OPACITY_DEFAULT + "%"; }
    }
    updateAmbientLabels();
  }
  if (ambientBlurSlider) {
    ambientBlurSlider.addEventListener("input", function () { applyAmbientBlur(ambientBlurSlider.value, true); });
  }
  if (ambientOpacitySlider) {
    ambientOpacitySlider.addEventListener("input", function () { applyAmbientOpacity(ambientOpacitySlider.value, true); });
  }
  if (glassBlurSlider) {
    glassBlurSlider.addEventListener("input", function () { applyGlassBlur(glassBlurSlider.value, true, false); });
  }
  if (glassOpacitySlider) {
    glassOpacitySlider.addEventListener("input", function () { applyGlassOpacity(glassOpacitySlider.value, true, false); });
  }
  if (ambientResetBtn) {
    ambientResetBtn.addEventListener("click", function () {
      removeStored(AMBIENT_BLUR_KEY);
      removeStored(AMBIENT_OPACITY_KEY);
      removeStored(GLASS_BLUR_KEY);
      removeStored(GLASS_OPACITY_KEY);
      document.documentElement.style.removeProperty("--ambient-blur");
      document.documentElement.style.removeProperty("--ambient-opacity");
      if (ambientBlurSlider) { ambientBlurSlider.value = String(AMBIENT_DEFAULT_BLUR); }
      if (ambientOpacitySlider) { ambientOpacitySlider.value = String(defaultAmbientOpacity()); }
      applyGlassBlur(GLASS_BLUR_DEFAULT, false, true);
      applyGlassOpacity(GLASS_OPACITY_DEFAULT, false, true);
      updateAmbientLabels();
      if (typeof scheduleAmbientRepaint === "function") { scheduleAmbientRepaint(0); }
    });
  }
  loadAmbientPrefs();
  applyTheme(currentThemePref(), false);

  // ----- Bot UI 14.4: 크로스페이드 슬라이더 (서버 전역 설정 · 0~10초 · 기본 3초) -----
  // 사용자별 localStorage 가 아니라 서버(/api/action {action:"crossfade"})에 저장되어
  // 모든 청취자·모든 기기에 즉시 똑같이 적용된다.
  var CROSSFADE_MIN = 0;
  var CROSSFADE_MAX = 10;
  var CROSSFADE_DEFAULT = 3;
  var crossfadeSlider = $("crossfade-slider");
  var crossfadeValue = $("crossfade-value");
  var crossfadeDragging = false;
  var crossfadeTimer = null;
  var crossfadeSeq = 0;
  function clampCrossfadeSeconds(raw) {
    var n = Number(raw);
    if (!isFinite(n)) { return CROSSFADE_DEFAULT; }
    return Math.max(CROSSFADE_MIN, Math.min(CROSSFADE_MAX, Math.round(n)));
  }
  function formatCrossfadeLabel(seconds) {
    var value = clampCrossfadeSeconds(seconds);
    return value <= 0 ? "끔" : value + "초";
  }
  function renderCrossfadeSlider(seconds, force) {
    var value = clampCrossfadeSeconds(seconds);
    if (crossfadeValue) { crossfadeValue.textContent = formatCrossfadeLabel(value); }
    if (crossfadeSlider && (force || !crossfadeDragging)) { crossfadeSlider.value = String(value); }
  }
  function syncCrossfadeFromServer(seconds) {
    if (seconds === null || seconds === undefined || seconds === "") { return; }
    if (crossfadeDragging) { return; }
    var value = clampCrossfadeSeconds(seconds);
    state.crossfadeSeconds = value;
    renderCrossfadeSlider(value, false);
  }
  async function sendCrossfade(seconds) {
    var value = clampCrossfadeSeconds(seconds);
    var seq = ++crossfadeSeq;
    var guildId = currentGuildId();
    var payload = { action: "crossfade", seconds: value };
    if (guildId) { payload.guild_id = guildId; }
    var res = null;
    var body = {};
    try {
      res = await fetch("/api/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      });
      try { body = await res.json(); } catch (err) { body = {}; }
    } catch (err) {
      res = null;
      body = {};
    }
    if (seq !== crossfadeSeq) { return; }
    if (!res) {
      showToast("서버에 연결하지 못했어요.", "error");
      return;
    }
    if (!res.ok || body.ok === false) {
      showToast(body.error || "크로스페이드를 바꾸지 못했어요.", "error");
      if (!crossfadeDragging) { renderCrossfadeSlider(state.crossfadeSeconds, true); }
      return;
    }
    var applied = body.crossfade_seconds !== undefined ? body.crossfade_seconds : value;
    state.crossfadeSeconds = clampCrossfadeSeconds(applied);
    if (!crossfadeDragging) {
      renderCrossfadeSlider(state.crossfadeSeconds, true);
      showToast("🎧 크로스페이드: " + formatCrossfadeLabel(state.crossfadeSeconds), "ok");
    }
    if (body.status && typeof body.status === "object") {
      appliedSeq = ++statusSeq;
      if (statusController && statusController.abort) {
        try { statusController.abort(); } catch (err) {}
      }
      statusController = null;
      applyStatus(body.status);
    }
  }
  function commitCrossfadeDrag(immediate) {
    if (!crossfadeDragging && !immediate) { return; }
    crossfadeDragging = false;
    if (crossfadeTimer) { clearTimeout(crossfadeTimer); crossfadeTimer = null; }
    sendCrossfade(state.crossfadeSeconds);
  }
  if (crossfadeSlider) {
    var beginCrossfadeDrag = function () { crossfadeDragging = true; };
    crossfadeSlider.addEventListener("pointerdown", beginCrossfadeDrag);
    crossfadeSlider.addEventListener("touchstart", beginCrossfadeDrag, { passive: true });
    crossfadeSlider.addEventListener("input", function () {
      crossfadeDragging = true;
      var value = clampCrossfadeSeconds(crossfadeSlider.value);
      state.crossfadeSeconds = value;
      renderCrossfadeSlider(value, false);
      if (crossfadeTimer) { clearTimeout(crossfadeTimer); }
      crossfadeTimer = setTimeout(function () {
        crossfadeTimer = null;
        if (!crossfadeDragging) { sendCrossfade(state.crossfadeSeconds); }
      }, 220);
    });
    ["change", "pointerup", "touchend", "pointercancel"].forEach(function (evName) {
      crossfadeSlider.addEventListener(evName, function () {
        if (!crossfadeDragging) { return; }
        commitCrossfadeDrag(true);
      });
    });
    renderCrossfadeSlider(CROSSFADE_DEFAULT, true);
  }

  // ----- Bot UI 15.0: 가사 스타일 (활성 줄 색 · 두께 · 크기 — localStorage · CSS 변수만 · 서버 왕복 0) -----
  var LYRIC_COLOR_KEY = "botui_lyric_color";
  var LYRIC_WEIGHT_KEY = "botui_lyric_weight";
  var LYRIC_SIZE_KEY = "botui_lyric_size";
  var LYRIC_WEIGHT_DEFAULT = 800;
  var LYRIC_SIZE_DEFAULT = 100;
  var LYRIC_SIZE_MIN = 80;
  var LYRIC_SIZE_MAX = 140;
  var LYRIC_COLOR_LABELS = { auto: "기본", "#ffffff": "화이트", "#38bdf8": "스카이", "#5eead4": "민트", "#fb7185": "핑크", "#fbbf24": "골드" };
  var lyricSwatches = Array.prototype.slice.call(document.querySelectorAll(".lyric-swatch"));
  var lyricColorPicker = $("lyric-color-picker");
  var lyricColorValue = $("lyric-color-value");
  var lyricWeightBtns = Array.prototype.slice.call(document.querySelectorAll(".lyric-weight-opt"));
  var lyricSizeSlider = $("lyric-size-slider");
  var lyricSizeValue = $("lyric-size-value");
  var lyricStyleResetBtn = $("lyric-style-reset-btn");
  // Bot UI 16.0: 전체화면 가사 전용 배경 블러·진하기 — 뮤직 대시보드(--ambient-blur · --ambient-opacity)와 완전 별개
  // Bot UI 16.4: 진하기 = 앨범 아트가 얼마나 진하게(선명하게) 보이는지 — 100%=스크림 0.00(원본 그대로) · 0%=스크림 1.00(깊은 베일)
  //   기본 45% → 스크림 0.55 (예전 진하기 55% 때의 기본과 같다)
  var LYRICS_BLUR_KEY = "botui_lyrics_blur";
  var LYRICS_DIM_KEY = "botui_lyrics_dim";
  var LYRICS_BLUR_DEFAULT = 52;
  var LYRICS_DIM_DEFAULT = 45;
  var lyricsBlurSlider = $("lyrics-blur-slider");
  var lyricsBlurValue = $("lyrics-blur-value");
  var lyricsDimSlider = $("lyrics-dim-slider");
  var lyricsDimValue = $("lyrics-dim-value");
  // Bot UI 16.1: 전체화면 가사 헤더 [배경] 팝오버 안의 같은 슬라이더 — 설정 모달과 실시간 양방향 동기화
  var lyricsPopBlurSlider = $("lyrics-fs-blur-slider");
  var lyricsPopBlurValue = $("lyrics-fs-blur-value");
  var lyricsPopDimSlider = $("lyrics-fs-dim-slider");
  var lyricsPopDimValue = $("lyrics-fs-dim-value");
  function clampLyricsBgPercent(raw, fallback) {
    var n = Number(raw);
    if (!isFinite(n)) { return fallback; }
    return Math.max(0, Math.min(100, Math.round(n)));
  }
  // 가사 전체화면 배경의 블러 강도(%) — 슬라이더 값 그대로(기본 52)
  function lyricsBgBlurPx() {
    var raw = document.documentElement.style.getPropertyValue("--lyrics-bg-blur");
    var pct = parseFloat(raw);
    if (!isFinite(pct)) { pct = LYRICS_BLUR_DEFAULT; }
    return Math.max(0, Math.min(100, pct));
  }
  // Bot UI 16.4: 슬라이더를 끌 때(input) 60ms 마다 한 번씩만 비트맵을 다시 굽는다 — 끌자마자 바로 반영
  var lyricsFsBlurRefreshTimer = null;
  function scheduleLyricsFsBlurRefresh() {
    if (lyricsFsBlurRefreshTimer) { return; }
    lyricsFsBlurRefreshTimer = setTimeout(function () {
      lyricsFsBlurRefreshTimer = null;
      if (typeof refreshLyricsFsBackdrop === "function") { refreshLyricsFsBackdrop(); }
    }, 60);
  }
  function applyLyricsBgBlur(raw, persist, restoreDefault) {
    var value = restoreDefault ? LYRICS_BLUR_DEFAULT : clampLyricsBgPercent(raw, LYRICS_BLUR_DEFAULT);
    document.documentElement.style.setProperty("--lyrics-bg-blur", value + "px");
    if (lyricsBlurSlider) { lyricsBlurSlider.value = String(value); }
    if (lyricsBlurValue) { lyricsBlurValue.textContent = value + "%"; }
    if (lyricsPopBlurSlider) { lyricsPopBlurSlider.value = String(value); }
    if (lyricsPopBlurValue) { lyricsPopBlurValue.textContent = value + "%"; }
    if (persist) { storeValue(LYRICS_BLUR_KEY, String(value)); }
    scheduleLyricsFsBlurRefresh();
  }
  function applyLyricsBgDim(raw, persist, restoreDefault) {
    var value = restoreDefault ? LYRICS_DIM_DEFAULT : clampLyricsBgPercent(raw, LYRICS_DIM_DEFAULT);
    // Bot UI 16.4: 진하기 반전 — 값이 클수록 앨범 아트가 선명하게 보인다 (스크림 알파 = (100 - value) / 100)
    document.documentElement.style.setProperty("--lyrics-bg-dim", ((100 - value) / 100).toFixed(2));
    if (lyricsDimSlider) { lyricsDimSlider.value = String(value); }
    if (lyricsDimValue) { lyricsDimValue.textContent = value + "%"; }
    if (lyricsPopDimSlider) { lyricsPopDimSlider.value = String(value); }
    if (lyricsPopDimValue) { lyricsPopDimValue.textContent = value + "%"; }
    if (persist) { storeValue(LYRICS_DIM_KEY, String(value)); }
    // Bot UI 16.4: 스크림 알파가 바뀌면 밝은 배경용 짙은 잉크(data-lyrics-ink) 전환도 바로 다시 판단한다
    if (typeof applyLyricsFsInk === "function") { applyLyricsFsInk(); }
    // Bot UI 16.2: 진하기 슬라이더를 움직였는데 배경 이미지 레이어가 비어 있으면 다시 깔아 준다
    if (typeof isLyricsFsActive === "function" && isLyricsFsActive() && typeof syncLyricsFsBackdrop === "function"
        && lyricsFsBg && !lyricsFsBg.objectUrl) {
      syncLyricsFsBackdrop();
    }
  }
  function normalizeLyricColor(raw) {
    var value = String(raw || "").trim().toLowerCase();
    if (!value || value === "auto" || value === "default") { return "auto"; }
    if (/^#[0-9a-f]{6}$/.test(value)) { return value; }
    if (/^#[0-9a-f]{3}$/.test(value)) {
      return "#" + value.charAt(1) + value.charAt(1) + value.charAt(2) + value.charAt(2) + value.charAt(3) + value.charAt(3);
    }
    return "auto";
  }
  function clampLyricWeight(raw) {
    var n = Number(raw);
    if (!isFinite(n)) { return LYRIC_WEIGHT_DEFAULT; }
    var allowed = [600, 700, 800, 900];
    var best = LYRIC_WEIGHT_DEFAULT;
    var bestDiff = Infinity;
    allowed.forEach(function (w) {
      var diff = Math.abs(w - n);
      if (diff < bestDiff) { bestDiff = diff; best = w; }
    });
    return best;
  }
  function clampLyricSize(raw) {
    var n = Number(raw);
    if (!isFinite(n)) { return LYRIC_SIZE_DEFAULT; }
    return Math.max(LYRIC_SIZE_MIN, Math.min(LYRIC_SIZE_MAX, Math.round(n / 5) * 5));
  }
  function setLyricColorUi(color, customColor) {
    var isAuto = color === "auto";
    if (lyricColorValue) { lyricColorValue.textContent = isAuto ? "기본" : (LYRIC_COLOR_LABELS[color] || String(color).toUpperCase()); }
    lyricSwatches.forEach(function (btn) {
      var on = btn.getAttribute("data-lyric-color") === color;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
    });
    if (lyricColorPicker && customColor) { lyricColorPicker.value = customColor; }
  }
  function applyLyricColor(raw, persist, pickerValue) {
    var color = normalizeLyricColor(raw);
    if (color === "auto") { document.documentElement.style.removeProperty("--lyric-active-color"); }
    else { document.documentElement.style.setProperty("--lyric-active-color", color); }
    var picker = pickerValue || (color !== "auto" ? color : (lyricColorPicker ? lyricColorPicker.value : "#ffd166"));
    setLyricColorUi(color, picker);
    if (persist) { storeValue(LYRIC_COLOR_KEY, color); }
  }
  function applyLyricWeight(raw, persist, fromUi) {
    var weight = clampLyricWeight(raw);
    document.documentElement.style.setProperty("--lyric-active-weight", String(weight));
    lyricWeightBtns.forEach(function (btn) {
      var on = Number(btn.getAttribute("data-lyric-weight")) === weight;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
    });
    if (fromUi && typeof scheduleSegGlassPills === "function") { scheduleSegGlassPills(); }
    if (persist) { storeValue(LYRIC_WEIGHT_KEY, String(weight)); }
  }
  function applyLyricSize(raw, persist) {
    var size = clampLyricSize(raw);
    document.documentElement.style.setProperty("--lyric-size-scale", String(size / 100));
    if (lyricSizeSlider) { lyricSizeSlider.value = String(size); }
    if (lyricSizeValue) { lyricSizeValue.textContent = size + "%"; }
    if (persist) { storeValue(LYRIC_SIZE_KEY, String(size)); }
  }
  lyricSwatches.forEach(function (btn) {
    btn.addEventListener("click", function () { applyLyricColor(btn.getAttribute("data-lyric-color"), true, null); });
  });
  if (lyricColorPicker) {
    lyricColorPicker.addEventListener("input", function () { applyLyricColor(lyricColorPicker.value, true, lyricColorPicker.value); });
    lyricColorPicker.addEventListener("change", function () { applyLyricColor(lyricColorPicker.value, true, lyricColorPicker.value); });
  }
  lyricWeightBtns.forEach(function (btn) {
    btn.addEventListener("click", function () { applyLyricWeight(btn.getAttribute("data-lyric-weight"), true, true); });
  });
  if (lyricSizeSlider) {
    lyricSizeSlider.addEventListener("input", function () { applyLyricSize(lyricSizeSlider.value, true); });
  }
  if (lyricsBlurSlider) {
    lyricsBlurSlider.addEventListener("input", function () { applyLyricsBgBlur(lyricsBlurSlider.value, true, false); });
  }
  if (lyricsDimSlider) {
    lyricsDimSlider.addEventListener("input", function () { applyLyricsBgDim(lyricsDimSlider.value, true, false); });
  }
  if (lyricsPopBlurSlider) {
    lyricsPopBlurSlider.addEventListener("input", function () { applyLyricsBgBlur(lyricsPopBlurSlider.value, true, false); });
  }
  if (lyricsPopDimSlider) {
    lyricsPopDimSlider.addEventListener("input", function () { applyLyricsBgDim(lyricsPopDimSlider.value, true, false); });
  }
  if (lyricStyleResetBtn) {
    lyricStyleResetBtn.addEventListener("click", function () {
      removeStored(LYRIC_COLOR_KEY); removeStored(LYRIC_WEIGHT_KEY); removeStored(LYRIC_SIZE_KEY);
      removeStored(LYRICS_BLUR_KEY); removeStored(LYRICS_DIM_KEY);
      applyLyricColor("auto", false, null);
      applyLyricWeight(LYRIC_WEIGHT_DEFAULT, false, true);
      applyLyricSize(LYRIC_SIZE_DEFAULT, false);
      applyLyricsBgBlur(LYRICS_BLUR_DEFAULT, false, true);
      applyLyricsBgDim(LYRICS_DIM_DEFAULT, false, true);
    });
  }
  (function loadLyricStylePrefs() {
    var savedColor = readStored(LYRIC_COLOR_KEY);
    applyLyricColor(savedColor || "auto", false, null);
    var savedWeight = readStored(LYRIC_WEIGHT_KEY);
    applyLyricWeight(savedWeight || LYRIC_WEIGHT_DEFAULT, false, false);
    var savedSize = readStored(LYRIC_SIZE_KEY);
    applyLyricSize(savedSize || LYRIC_SIZE_DEFAULT, false);
    var savedLyricsBlur = readStored(LYRICS_BLUR_KEY);
    applyLyricsBgBlur(savedLyricsBlur !== "" ? savedLyricsBlur : LYRICS_BLUR_DEFAULT, false, false);
    var savedLyricsDim = readStored(LYRICS_DIM_KEY);
    applyLyricsBgDim(savedLyricsDim !== "" ? savedLyricsDim : LYRICS_DIM_DEFAULT, false, false);
    if (typeof scheduleSegGlassPills === "function") { scheduleSegGlassPills(); }
  })();

  // ----- Bot UI 12.0: ⚙️ 설정 모달 (테마 · 계정 · 로그아웃) -----
  var settingsModal = $("settings-modal");
  var settingsBackdrop = $("settings-backdrop");
  var settingsCloseTimer = null;
  function openSettings() {
    if (!settingsModal) { return; }
    if (settingsCloseTimer) { clearTimeout(settingsCloseTimer); settingsCloseTimer = null; }
    settingsModal.classList.remove("is-closing");
    settingsModal.classList.add("open");
    settingsModal.setAttribute("aria-hidden", "false");
    if (settingsBackdrop) { settingsBackdrop.classList.add("open"); }
    // Bot UI 13.2: 설정을 열 때 세그먼트 캡슐 위치를 한 번 맞춘다
    scheduleSegGlassPills();
  }
  function closeSettings() {
    if (!settingsModal) { return; }
    if (!settingsModal.classList.contains("open")) { return; }
    settingsModal.classList.add("is-closing");
    settingsModal.classList.remove("open");
    settingsModal.setAttribute("aria-hidden", "true");
    if (settingsBackdrop) { settingsBackdrop.classList.remove("open"); }
    if (settingsCloseTimer) { clearTimeout(settingsCloseTimer); }
    settingsCloseTimer = setTimeout(function () {
      settingsCloseTimer = null;
      if (settingsModal && !settingsModal.classList.contains("open")) {
        settingsModal.classList.remove("is-closing");
      }
    }, 620);
  }
  ["settings-btn", "settings-btn-m"].forEach(function (id) {
    var btn = $(id);
    if (btn) { btn.addEventListener("click", openSettings); }
  });
  var settingsCloseBtn = $("settings-close");
  if (settingsCloseBtn) { settingsCloseBtn.addEventListener("click", closeSettings); }
  if (settingsBackdrop) { settingsBackdrop.addEventListener("click", closeSettings); }
  var settingsLogoutBtn = $("settings-logout-btn");
  if (settingsLogoutBtn) {
    settingsLogoutBtn.addEventListener("click", async function () {
      settingsLogoutBtn.disabled = true;
      try {
        await fetch("/api/logout", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Accept": "application/json" }
        });
      } catch (err) {}
      window.location.replace("/");
    });
  }
  function renderAvatarBox(box, url, fallbackText) {
    if (!box) { return; }
    box.replaceChildren();
    if (url && /^https?:\\/\\//i.test(String(url))) {
      var img = document.createElement("img");
      img.alt = "";
      img.src = String(url);
      img.addEventListener("error", function () {
        box.replaceChildren();
        var span = document.createElement("span");
        span.textContent = fallbackText || "👤";
        box.appendChild(span);
      });
      box.appendChild(img);
      return;
    }
    var fb = document.createElement("span");
    fb.textContent = fallbackText || "👤";
    box.appendChild(fb);
  }
  var accountRenderKey = "";
  // Bot UI 14.0: 상태 페이로드에 user 키가 빠져 있어도(예: 예전 WebSocket 푸시) 로그인한
  // Discord 사용자를 잃지 않는다. 명시적 user: null(로그아웃)일 때만 비운다.
  var accountUser = null;
  function renderAccount(data) {
    if (data && Object.prototype.hasOwnProperty.call(data, "user")) {
      accountUser = data.user || null;
    }
    var user = accountUser;
    var oauth = data.discord_oauth || {};
    var isAdmin = data.authenticated === true;
    // Bot UI 13.2: 계정 표시가 그대로면 DOM·아바타를 다시 그리지 않는다
    var accountKey = [
      user ? (user.id || "") : "",
      user ? (user.display_name || "") : "",
      user ? (user.username || "") : "",
      user ? (user.avatar_url || "") : "",
      isAdmin ? "1" : "0",
      oauth.configured ? "1" : "0",
      oauth.login_url || ""
    ].join("|");
    if (accountKey === accountRenderKey) { return; }
    accountRenderKey = accountKey;
    var displayName = user ? (user.display_name || user.username || "Discord 사용자") : "";
    var subParts = [];
    if (user) { subParts.push(user.username ? "@" + user.username : "Discord 로그인"); }
    if (isAdmin) { subParts.push("관리자"); }
    var sub = subParts.join(" · ") || "로그인하지 않음";

    var side = $("side-account");
    if (side) {
      side.hidden = !(user || isAdmin);
      if (user || isAdmin) {
        setText("side-account-name", displayName || "관리자");
        setText("side-account-sub", sub);
        renderAvatarBox($("side-account-avatar"), user ? user.avatar_url : "", user ? "👤" : "🛡️");
      }
    }
    setText("settings-account-name", user ? displayName : (isAdmin ? "관리자" : "로그인하지 않음"));
    if (user) {
      setText("settings-account-sub", sub);
    } else if (isAdmin) {
      setText("settings-account-sub", "관리자 비밀번호 세션");
    } else if (oauth.configured) {
      setText("settings-account-sub", "Discord 로그인으로 닉네임 · 프로필 사진을 표시할 수 있어요");
    } else {
      setText("settings-account-sub", "공개 모드로 사용 중");
    }
    renderAvatarBox($("settings-account-avatar"), user ? user.avatar_url : "", user ? "👤" : (isAdmin ? "🛡️" : "👤"));

    var loginBtn = $("discord-login-btn");
    if (loginBtn) {
      loginBtn.hidden = !!user || !oauth.configured;
      if (oauth.login_url) { loginBtn.setAttribute("href", oauth.login_url); }
    }
    var loginNote = $("settings-login-note");
    if (loginNote) { loginNote.hidden = !!user || !!oauth.configured; }
    var logoutButton = $("settings-logout-btn");
    if (logoutButton) { logoutButton.hidden = !(user || isAdmin); }
  }

  // ----- Bot UI 12.0: 소식 탭 (삼성 멤버스 공지사항 스타일 · 읽음 localStorage) -----
  var SEEN_UPDATES_KEY = "botui_seen_updates";
  var newsEntries = [];
  var newsLoaded = false;
  var selectedNewsId = "";

  function readSeenUpdates() {
    try {
      var raw = window.localStorage.getItem(SEEN_UPDATES_KEY);
      if (raw === null || raw === undefined || raw === "") { return null; }
      var parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) { return null; }
      return parsed.map(function (id) { return String(id); });
    } catch (err) { return null; }
  }
  function writeSeenUpdates(list) {
    try { window.localStorage.setItem(SEEN_UPDATES_KEY, JSON.stringify(list)); } catch (err) {}
  }
  function defaultSeenUpdates(entries) {
    // 처음 방문하면 가장 최근 소식 1개만 안 본 것으로 두고 나머지는 읽은 것으로 본다
    return entries.slice(1).map(function (entry) { return String(entry.id); });
  }
  function effectiveSeenUpdates() {
    var seen = readSeenUpdates();
    if (seen === null) {
      // 소식 목록을 불러오기 전에는 기본 읽음 목록을 저장하지 않는다 (아직 아무것도 모르므로)
      if (!newsEntries.length) { return []; }
      seen = defaultSeenUpdates(newsEntries);
      writeSeenUpdates(seen);
      return seen;
    }
    return seen;
  }
  function markNewsSeen(entry) {
    var seen = effectiveSeenUpdates();
    var id = String(entry.id);
    if (seen.indexOf(id) < 0) { seen.push(id); writeSeenUpdates(seen); }
  }
  function unreadNewsEntries() {
    var seen = effectiveSeenUpdates();
    return newsEntries.filter(function (entry) { return seen.indexOf(String(entry.id)) < 0; });
  }
  function updateNewsDots() {
    var hasUnread = unreadNewsEntries().length > 0;
    [["news-dot", "nav"], ["news-dot-m", "mtab"]].forEach(function (pair) {
      var dot = $(pair[0]);
      if (dot) { dot.hidden = !hasUnread; }
    });
    [".nav-btn[data-tab='news']", ".mtab[data-tab='news']"].forEach(function (sel) {
      var btn = document.querySelector(sel);
      if (btn) {
        btn.classList.toggle("has-unread", hasUnread);
        btn.setAttribute("data-unread", hasUnread ? "1" : "0");
      }
    });
  }
  function setNewsCount() {
    var unread = unreadNewsEntries().length;
    setText("news-count", unread > 0 ? unread + "개 새 소식" : (newsEntries.length ? "모두 읽음" : ""));
  }
  // Bot UI 15.4: 소식 글의 남은 마크다운(**)굵게** · `코드`)을 모양만 입혀 보여 준다.
  // innerHTML 을 쓰지 않고 텍스트 노드 + createElement 로만 만들어서 스크립트가 섞여도 글자로만 보인다 (XSS 0).
  function appendInlineNewsText(parent, text) {
    if (!parent) { return; }
    var raw = String(text === null || text === undefined ? "" : text);
    var pattern = /(\\*\\*[^*\\n]+\\*\\*|`[^`\\n]+`)/g;
    function pushPlain(part) {
      var clean = String(part || "").replace(/\\*\\*/g, "").replace(/`/g, "").replace(/[ \t]{2,}/g, " ");
      if (clean) { parent.appendChild(document.createTextNode(clean)); }
    }
    var last = 0;
    var match;
    while ((match = pattern.exec(raw)) !== null) {
      if (match.index > last) { pushPlain(raw.slice(last, match.index)); }
      var token = match[0];
      var node;
      if (token.charAt(0) === "`") {
        node = document.createElement("code");
        node.className = "news-code";
        node.textContent = token.slice(1, -1);
      } else {
        node = document.createElement("strong");
        node.className = "news-strong";
        node.textContent = token.slice(2, -2);
      }
      parent.appendChild(node);
      last = match.index + token.length;
    }
    if (last < raw.length) { pushPlain(raw.slice(last)); }
  }
  function renderNewsList() {
    var list = $("news-list");
    var detail = $("news-detail");
    if (!list) { return; }
    if (detail && !detail.hidden) { return; }
    list.replaceChildren();
    if (!newsEntries.length) {
      var empty = document.createElement("p");
      empty.className = "news-empty";
      empty.textContent = newsLoaded ? "아직 소식이 없어요." : "소식을 불러오는 중…";
      list.appendChild(empty);
      return;
    }
    var seen = effectiveSeenUpdates();
    newsEntries.forEach(function (entry) {
      var isSeen = seen.indexOf(String(entry.id)) >= 0;
      var row = document.createElement("button");
      row.type = "button";
      row.className = "news-row" + (isSeen ? "" : " unread");
      row.setAttribute("role", "listitem");
      row.setAttribute("data-news-id", String(entry.id));
      var top = document.createElement("span");
      top.className = "news-row-top";
      var tag = document.createElement("span");
      tag.className = "news-tag";
      tag.textContent = entry.tag || (entry.custom ? "공지" : "업데이트");
      top.appendChild(tag);
      // Bot UI 13.4: 안 읽은 점은 왼쪽 거터 대신 배지 바로 옆의 6px 인라인 점으로 — 모든 행이 왼쪽 기준선에 맞는다
      if (!isSeen) {
        var dot = document.createElement("span");
        dot.className = "red-dot row-dot";
        dot.setAttribute("aria-label", "새 소식");
        top.appendChild(dot);
      }
      var title = document.createElement("span");
      title.className = "news-row-title";
      if (entry.title) { appendInlineNewsText(title, entry.title); }
      top.appendChild(title);
      row.appendChild(top);
      var date = document.createElement("span");
      date.className = "news-row-date";
      date.textContent = entry.date_text || entry.date || "";
      row.appendChild(date);
      row.addEventListener("click", function () { openNewsDetail(entry); });
      list.appendChild(row);
    });
    updateNewsDots();
    setNewsCount();
  }
  function openNewsDetail(entry) {
    selectedNewsId = String(entry.id);
    markNewsSeen(entry);
    updateNewsDots();
    setNewsCount();
    renderNewsList();
    var list = $("news-list");
    var detail = $("news-detail");
    if (!detail) { return; }
    if (list) { list.hidden = true; }
    detail.hidden = false;
    setText("news-detail-badge", entry.tag || (entry.custom ? "공지" : "업데이트"));
    var versionEl = $("news-detail-version");
    if (versionEl) {
      var hasVersion = !!entry.version;
      versionEl.hidden = !hasVersion;
      versionEl.textContent = hasVersion ? "Bot UI " + entry.version : "";
    }
    var detailTitle = $("news-detail-title");
    if (detailTitle) {
      detailTitle.replaceChildren();
      if (entry.title) { appendInlineNewsText(detailTitle, entry.title); }
    }
    setText("news-detail-date", entry.date_full || entry.date || "");
    var bodyEl = $("news-detail-body");
    if (bodyEl) {
      bodyEl.hidden = !entry.body;
      bodyEl.replaceChildren();
      if (entry.body) { appendInlineNewsText(bodyEl, entry.body); }
    }
    var ul = $("news-detail-list");
    if (ul) {
      ul.replaceChildren();
      var changes = entry.changes || [];
      changes.forEach(function (line) {
        var li = document.createElement("li");
        appendInlineNewsText(li, line);
        ul.appendChild(li);
      });
      ul.hidden = changes.length === 0;
    }
  }
  function closeNewsDetail() {
    selectedNewsId = "";
    var list = $("news-list");
    var detail = $("news-detail");
    if (detail) { detail.hidden = true; }
    if (list) { list.hidden = false; }
    renderNewsList();
  }
  var newsBackBtn = $("news-back");
  if (newsBackBtn) { newsBackBtn.addEventListener("click", closeNewsDetail); }

  window.__botuiApplyNews = function (entries) {
    if (!Array.isArray(entries)) { return; }
    newsEntries = entries;
    newsLoaded = true;
    updateNewsDots();
    setNewsCount();
    if (selectedNewsId) {
      var found = null;
      newsEntries.forEach(function (entry) { if (String(entry.id) === selectedNewsId) { found = entry; } });
      if (found) { openNewsDetail(found); return; }
      closeNewsDetail();
      return;
    }
    renderNewsList();
  };

  async function loadChangelog() {
    try {
      var res = await fetch("/api/changelog", { credentials: "same-origin", headers: { "Accept": "application/json" } });
      if (!res.ok) { throw new Error("HTTP " + res.status); }
      var body = await res.json();
      if (body && Array.isArray(body.entries)) {
        window.__botuiApplyNews(body.entries);
        return;
      }
      newsLoaded = true;
      renderNewsList();
    } catch (err) {
      newsLoaded = true;
      renderNewsList();
    }
  }
  updateNewsDots();
  loadChangelog();

  // ----- 검색 (Bot UI 12.4: 검색창에 붙은 드롭다운 + 250ms 디바운스 실시간 검색) -----
  var searchInput = $("search-input");
  var searchBtn = $("search-btn");
  // Bot UI 15.1: 폴드 펼침(641~1024px) 왼쪽 판 아래 검색 알약에는 짧은 안내문을 쓴다
  var SEARCH_PLACEHOLDER_WIDE = "노래 제목, 아티스트 또는 YouTube URL 검색...";
  var SEARCH_PLACEHOLDER_FOLD = "노래 · 아티스트 검색";
  function syncFoldSearchPlaceholder() {
    if (!searchInput) { return; }
    var w = Number(window.innerWidth) || 0;
    var want = (w >= 641 && w <= 1024) ? SEARCH_PLACEHOLDER_FOLD : SEARCH_PLACEHOLDER_WIDE;
    if (searchInput.getAttribute("placeholder") !== want) { searchInput.setAttribute("placeholder", want); }
  }
  syncFoldSearchPlaceholder();
  window.addEventListener("resize", syncFoldSearchPlaceholder);

  // ----- Bot UI 15.2: 폴드(641~1024px) 접이식 내비게이션 레일 + 스와이프 드로어 -----
  //   html[data-fold-rail="collapsed"] = 64px 세로 아이콘 레일(기본값) · html[data-fold-rail="open"] = 떠 있는 둥근 드로어
  //   ☰ 토글 · 바깥 딤 배경 탭 · Esc 닫기 · 오른쪽 스와이프로 열기 / 왼쪽 스와이프로 접기 · 마지막 상태를 localStorage 에 기억
  var FOLD_RAIL_KEY = "botui_fold_rail";
  var FOLD_RAIL_MIN = 641;
  var FOLD_RAIL_MAX = 1024;
  var FOLD_RAIL_SWIPE_MIN_DX = 52;
  var FOLD_RAIL_SWIPE_SLOPE = 1.4;
  var foldRailState = "collapsed";
  var foldRailToggle = $("fold-rail-toggle");
  var foldRailBackdrop = $("fold-rail-backdrop");
  var foldRailSearchBtn = $("fold-rail-search");
  var foldRailSidebar = document.querySelector(".sidebar");
  var foldRailAnimTimer = null;
  var foldBackdropTouch = null;
  // 슬라이더·입력·가로 조작 컨트롤 위에서 시작한 손짓은 스와이프로 잡지 않는다 (왼쪽 스와이프 공통 무시 목록)
  // Bot UI 16.0: 72시간 상태 막대 위 가로 드래그(스크럽)·스크롤도 드로어 스와이프에서 제외한다
  var FOLD_RAIL_SWIPE_IGNORE = "input, textarea, select, [contenteditable='true'], [role='slider'], .pb-progress, .progress-wrap, .ambient-range, #uptime-bars, #uptime-timeline, .uptime-bars, .uptime-bar, .uptime-chart, .status-bars, .st-bars, .st-bar";
  // 오른쪽 스와이프(열기)는 빈 공간에서만 — 버튼·링킬·가사 줄·목록·드롭다운 위에서는 열지 않는다
  var FOLD_RAIL_SWIPE_IGNORE_OPEN = FOLD_RAIL_SWIPE_IGNORE + ", button, a, [role='button'], .track-list, .news-list, .lyrics-line, .search-results-panel, .settings-modal, .now-sheet";
  function isFoldRailViewport() {
    var w = Number(window.innerWidth) || 0;
    return w >= FOLD_RAIL_MIN && w <= FOLD_RAIL_MAX;
  }
  function readFoldRailPref() {
    try {
      var saved = window.localStorage.getItem(FOLD_RAIL_KEY);
      return saved === "open" ? "open" : "collapsed";
    } catch (err) {
      return "collapsed";
    }
  }
  function saveFoldRailPref(mode) {
    try { window.localStorage.setItem(FOLD_RAIL_KEY, mode); } catch (err) {}
  }
  // Bot UI 15.4: 닫힘 260ms 동안만 검색 알약이 레일 폭까지 함께 줄어들도록 표시를 잠깐 남긴다
  function clearFoldRailAnim() {
    if (foldRailAnimTimer) { clearTimeout(foldRailAnimTimer); foldRailAnimTimer = null; }
    var root = document.documentElement;
    if (root && root.removeAttribute) { root.removeAttribute("data-fold-rail-transition"); }
  }
  // Bot UI 15.3: 딤 배경 아래에서 세로 스크롤을 이어받을 컨테이너를 찾는다 —
  // .content 전체 스크롤(소식·상태·관리) 또는 가사·대기열처럼 안쪽에서 스크롤되는 목록
  function foldPaneScrollerAt(x, y) {
    var list = null;
    if (typeof document.elementsFromPoint === "function") {
      try { list = document.elementsFromPoint(x, y); } catch (err) { list = null; }
    }
    if (list && list.length) {
      for (var i = 0; i < list.length; i++) {
        var el = list[i];
        if (!el || el === foldRailBackdrop || el === document.body || el === document.documentElement) { continue; }
        if (el.closest && el.closest(".sidebar")) { continue; }
        if (!(el.scrollHeight > el.clientHeight + 1)) { continue; }
        var oy = "";
        try {
          var cs = window.getComputedStyle(el);
          oy = (cs && (cs.overflowY || (cs.getPropertyValue && cs.getPropertyValue("overflow-y")))) || "";
        } catch (err) { oy = ""; }
        if (oy && oy !== "auto" && oy !== "scroll") { continue; }
        return el;
      }
    }
    return document.querySelector(".content");
  }
  function applyFoldRail(mode, persist) {
    var prev = foldRailState;
    var next = mode === "open" ? "open" : "collapsed";
    foldRailState = next;
    var root = document.documentElement;
    var foldViewport = isFoldRailViewport();
    clearFoldRailAnim();
    if (foldViewport) {
      root.setAttribute("data-fold-rail", next);
    } else {
      root.removeAttribute("data-fold-rail");
    }
    // Bot UI 15.4: 레일은 제자리에 그대로 둔 채 같은 레이아웃의 오른쪽 끝(clip-path)과 라벨(opacity)만 260ms 로 접힌다.
    // translate3d 로 통째로 밀어내지 않아 ☰ · 5개 아이콘 · 🔍 가 여닫는 모든 프레임에서 그대로 보인다.
    if (foldViewport && prev !== next && next === "collapsed") {
      root.setAttribute("data-fold-rail-transition", "closing");
      foldRailAnimTimer = setTimeout(function () {
        foldRailAnimTimer = null;
        if (root.getAttribute("data-fold-rail-transition") === "closing") {
          root.removeAttribute("data-fold-rail-transition");
          if (foldRailState === "collapsed" && foldRailSidebar) {
            try { foldRailSidebar.scrollTop = 0; } catch (err) {}
          }
        }
      }, 280);
    } else if (foldViewport && next === "collapsed" && foldRailSidebar) {
      try { foldRailSidebar.scrollTop = 0; } catch (err) {}
    }
    var open = next === "open";
    if (foldRailToggle) {
      foldRailToggle.setAttribute("aria-expanded", open ? "true" : "false");
      foldRailToggle.setAttribute("aria-label", open ? "내비게이션 접기" : "내비게이션 펼치기");
    }
    if (foldRailBackdrop) { foldRailBackdrop.setAttribute("aria-hidden", open ? "false" : "true"); }
    if (persist) { saveFoldRailPref(next); }
    // Bot UI 15.5: 드로어가 열리거나 폴드 화면을 벗어나면 내려갔던 하단 플레이어 바를 바로 다시 올린다
    if (!foldViewport || open) { resetFoldPlayerBar(); }
    // Bot UI 15.4: 레일(44×44 원형) ↔ 드로어(999px 알약)에 맞춰 리퀴드 글래스 캡슐 위치·크기를 다시 잡는다
    scheduleNavGlassPill();
  }
  function toggleFoldRail() {
    if (!isFoldRailViewport()) { return; }
    applyFoldRail(foldRailState === "open" ? "collapsed" : "open", true);
  }
  if (foldRailToggle) {
    foldRailToggle.addEventListener("click", function () { toggleFoldRail(); });
  }
  if (foldRailBackdrop) {
    foldRailBackdrop.addEventListener("click", function () { applyFoldRail("collapsed", true); });
    // Bot UI 15.3: 드로어가 열린 동안 딤 배경 위에서 세로로 쓸어도 오른쪽 판(또는 가사·대기열 목록)이 그대로 스크롤된다
    foldRailBackdrop.addEventListener("touchstart", function (ev) {
      foldBackdropTouch = null;
      if (!isFoldRailViewport() || foldRailState !== "open") { return; }
      var p = foldSwipePoint(ev, false);
      if (!p) { return; }
      foldBackdropTouch = { startX: p.x, startY: p.y, lastY: p.y, scroller: foldPaneScrollerAt(p.x, p.y), moved: false };
    }, { passive: true });
    foldRailBackdrop.addEventListener("touchmove", function (ev) {
      var st = foldBackdropTouch;
      if (!st || !isFoldRailViewport() || foldRailState !== "open") { return; }
      var p = foldSwipePoint(ev, false);
      if (!p) { return; }
      var dx = p.x - st.startX;
      var dyFromStart = p.y - st.startY;
      if (!st.moved) {
        if (Math.abs(dx) < 4 && Math.abs(dyFromStart) < 4) { return; }
        if (Math.abs(dx) > Math.abs(dyFromStart)) { foldBackdropTouch = null; return; }
        st.moved = true;
      }
      var dy = st.lastY - p.y;
      st.lastY = p.y;
      if (dy && st.scroller) {
        st.scroller.scrollTop += dy;
        if (ev.preventDefault) { ev.preventDefault(); }
      }
    }, { passive: false });
    foldRailBackdrop.addEventListener("touchend", function () { foldBackdropTouch = null; }, { passive: true });
    foldRailBackdrop.addEventListener("touchcancel", function () { foldBackdropTouch = null; }, { passive: true });
  }
  if (foldRailSearchBtn) {
    foldRailSearchBtn.addEventListener("click", function () {
      applyFoldRail("open", true);
      if (searchInput) {
        try { searchInput.focus(); } catch (err) {}
        if (String(searchInput.value || "").trim()) { openSearchDropdown(); }
      }
    });
  }
  window.addEventListener("resize", function () { applyFoldRail(foldRailState, false); });
  applyFoldRail(readFoldRailPref(), false);

  // ----- Bot UI 15.5: 폴드(641~1024px) 아래로 스크롤하면 하단 플레이어 바가 따라 내려가 숨는다 -----
  //   .content 또는 안쪽 스크롤 영역(가사·대기열)에서 아래로(delta > 10 · scrollTop > 40) 내리면
  //   html.fold-player-hidden 을 붙여 GPU transform 으로 아래로 미끄러뜨린다.
  //   위로(delta < -6) · 맨 위(scrollTop < 24) · 탭 전환 · 드로어 열림 → 즉시 다시 올린다.
  var FOLD_PLAYER_HIDE_DELTA = 10;
  var FOLD_PLAYER_SHOW_DELTA = 6;
  var FOLD_PLAYER_TOP_ZONE = 40;
  var FOLD_PLAYER_SHOW_TOP = 24;
  var foldPlayerHidden = false;
  var foldPlayerLastTop = 0;
  var foldPlayerScrollerEl = null;
  function setFoldPlayerHidden(hidden) {
    hidden = !!hidden;
    if (foldPlayerHidden === hidden) { return; }
    foldPlayerHidden = hidden;
    var root = document.documentElement;
    if (root && root.classList) { root.classList.toggle("fold-player-hidden", hidden); }
  }
  function resetFoldPlayerBar() {
    foldPlayerScrollerEl = null;
    foldPlayerLastTop = 0;
    setFoldPlayerHidden(false);
  }
  function handleFoldPlayerScroll(el) {
    if (!isFoldRailViewport()) { return; }
    if (foldRailState === "open") { return; }
    if (!el || typeof el.scrollTop !== "number") { return; }
    var y = Number(el.scrollTop) || 0;
    if (foldPlayerScrollerEl !== el) {
      foldPlayerScrollerEl = el;
      foldPlayerLastTop = y;
      return;
    }
    var delta = y - foldPlayerLastTop;
    foldPlayerLastTop = y;
    if (y < FOLD_PLAYER_SHOW_TOP) { setFoldPlayerHidden(false); return; }
    if (delta > FOLD_PLAYER_HIDE_DELTA && y > FOLD_PLAYER_TOP_ZONE) {
      setFoldPlayerHidden(true);
    } else if (delta < -FOLD_PLAYER_SHOW_DELTA) {
      setFoldPlayerHidden(false);
    }
  }
  function bindFoldPlayerScroller(el) {
    if (!el) { return; }
    el.addEventListener("scroll", function () { handleFoldPlayerScroll(el); }, { passive: true });
  }
  bindFoldPlayerScroller(document.querySelector(".content"));
  Array.prototype.forEach.call(
    document.querySelectorAll(".content .lyrics-list, .content .lyrics-plain, .content .track-list"),
    bindFoldPlayerScroller
  );
  window.addEventListener("resize", function () {
    if (!isFoldRailViewport()) { resetFoldPlayerBar(); }
  });

  // ----- Bot UI 15.5: 폴드 접힌 64px 레일 세로 드래그 스크럽 (모바일 하단 탭 바 스와이프와 같은 감각) -----
  //   .sidebar .nav 위에서 |dy| > 8px 이고 |dy| > |dx| 이면 드래그 시작 → #nav-glass-pill 이 손가락을 따라 내려가고
  //   손가락 아래 아이콘에 미리보기 강조(.is-scrub-hover) → 놓으면 그 아이콘 탭으로 깔끔하게 스냅한다.
  //   가로 손짓(|dx| > |dy| * 1.4)은 양보해 오른쪽 스와이프 드로어 열기와 충돌하지 않는다.
  var FOLD_RAIL_SCRUB_MIN_DY = 8;
  var FOLD_RAIL_SCRUB_HORIZONTAL = 1.4;
  var railScrubHoverBtn = null;
  function foldRailNavButtons() {
    if (!navEl || !navEl.querySelectorAll) { return []; }
    return Array.prototype.slice.call(navEl.querySelectorAll(".nav-btn"));
  }
  function foldRailScrubNearest(clientY) {
    var buttons = foldRailNavButtons();
    var best = null;
    var bestDist = Infinity;
    for (var i = 0; i < buttons.length; i++) {
      var r = buttons[i].getBoundingClientRect();
      var center = (r.top || 0) + (r.height || 0) / 2;
      var d = Math.abs(center - clientY);
      if (d < bestDist) { bestDist = d; best = buttons[i]; }
    }
    return best;
  }
  function clearFoldRailScrubHover() {
    if (railScrubHoverBtn && railScrubHoverBtn.classList) {
      railScrubHoverBtn.classList.remove("is-scrub-hover");
    }
    railScrubHoverBtn = null;
  }
  function moveFoldRailScrub(scrub, clientY) {
    if (!navGlassPill) { return; }
    positionNavGlassPill(clientY);
    var best = foldRailScrubNearest(clientY);
    if (best !== railScrubHoverBtn) {
      clearFoldRailScrubHover();
      if (best && best.classList) {
        best.classList.add("is-scrub-hover");
        railScrubHoverBtn = best;
      }
    }
    scrub.hoverBtn = railScrubHoverBtn;
  }
  function endFoldRailScrub(ev, cancelled) {
    var scrub = railScrub;
    if (!scrub) { return; }
    if (ev && ev.pointerId !== undefined && scrub.id !== undefined && ev.pointerId !== scrub.id) { return; }
    railScrub = null;
    if (navGlassPill && navGlassPill.classList) { navGlassPill.classList.remove("is-dragging"); }
    var target = scrub.hoverBtn || railScrubHoverBtn;
    clearFoldRailScrubHover();
    if (!scrub.dragging) { return; }
    if (!cancelled && ev && typeof ev.clientY === "number" && isFinite(ev.clientY)) {
      target = foldRailScrubNearest(ev.clientY) || target;
    }
    var tab = (!cancelled && target && target.getAttribute) ? target.getAttribute("data-tab") : null;
    if (tab) {
      suppressNextMtabClick();
      activateTab(tab);
    } else if (!cancelled && target && target.click) {
      // 가사 버튼처럼 data-tab 이 없는 아이콘은 직접 눌러 주고, 뒤따르는 네이티브 click 은 억제한다
      target.click();
      suppressNextMtabClick();
    } else {
      suppressNextMtabClick();
    }
    scheduleNavGlassPill();
  }
  if (navEl && navGlassPill) {
    navEl.addEventListener("pointerdown", function (ev) {
      railScrub = null;
      if (!isFoldRailViewport() || foldRailState !== "collapsed") { return; }
      var root = document.documentElement;
      if (!root || root.getAttribute("data-fold-rail") !== "collapsed") { return; }
      if (ev && ev.button !== undefined && ev.button !== 0) { return; }
      var x = Number(ev && ev.clientX);
      var y = Number(ev && ev.clientY);
      if (!isFinite(x) || !isFinite(y)) { return; }
      railScrub = { id: ev.pointerId, startX: x, startY: y, lastY: y, dragging: false, hoverBtn: null };
    }, { passive: true });
    window.addEventListener("pointermove", function (ev) {
      var scrub = railScrub;
      if (!scrub) { return; }
      if (ev && ev.pointerId !== undefined && scrub.id !== undefined && ev.pointerId !== scrub.id) { return; }
      if (!isFoldRailViewport() || foldRailState !== "collapsed") { railScrub = null; return; }
      var x = Number(ev && ev.clientX);
      var y = Number(ev && ev.clientY);
      if (!isFinite(x) || !isFinite(y)) { return; }
      var dx = x - scrub.startX;
      var dy = y - scrub.startY;
      if (!scrub.dragging) {
        // 가로 손짓은 스크럽을 포기해 오른쪽 스와이프 드로어 열기와 충돌하지 않는다
        if (Math.abs(dx) > Math.abs(dy) * FOLD_RAIL_SCRUB_HORIZONTAL) { railScrub = null; return; }
        if (Math.abs(dy) < FOLD_RAIL_SCRUB_MIN_DY || Math.abs(dy) <= Math.abs(dx)) { return; }
        scrub.dragging = true;
        if (navGlassPill.classList) { navGlassPill.classList.add("is-dragging"); }
      }
      scrub.lastY = y;
      moveFoldRailScrub(scrub, y);
    }, { passive: true });
    window.addEventListener("pointerup", function (ev) { endFoldRailScrub(ev, false); }, { passive: true });
    window.addEventListener("pointercancel", function (ev) { endFoldRailScrub(ev, true); }, { passive: true });
  }

  // 스와이프 — 터치가 시작된 요소를 기억해 두었다가 손을 뗄 때 가로 이동이 세로보다 확실히 클 때만 반응한다
  var foldSwipeStart = null;
  function foldSwipePoint(ev, useChanged) {
    var list = null;
    if (ev) {
      if (useChanged) { list = ev.changedTouches || ev.touches; }
      else { list = ev.touches || ev.changedTouches; }
    }
    if (!list || !list.length) { return null; }
    var p = list[0];
    if (!p) { return null; }
    var x = Number(p.clientX);
    var y = Number(p.clientY);
    if (!isFinite(x) || !isFinite(y)) { return null; }
    return { x: x, y: y };
  }
  function foldSwipeBlocked(target, ignoreSelector) {
    if (!target || !target.closest) { return false; }
    try { return !!target.closest(ignoreSelector); } catch (err) { return false; }
  }
  document.addEventListener("touchstart", function (ev) {
    foldSwipeStart = null;
    if (!isFoldRailViewport()) { return; }
    if (ev && ev.touches && ev.touches.length > 1) { return; }
    var p = foldSwipePoint(ev, false);
    if (!p) { return; }
    var target = (ev && ev.target) || null;
    foldSwipeStart = {
      x: p.x, y: p.y, target: target,
      blockLeft: foldSwipeBlocked(target, FOLD_RAIL_SWIPE_IGNORE),
      blockRight: foldSwipeBlocked(target, FOLD_RAIL_SWIPE_IGNORE_OPEN)
    };
  }, { passive: true });
  document.addEventListener("touchcancel", function () { foldSwipeStart = null; }, { passive: true });
  document.addEventListener("touchend", function (ev) {
    var start = foldSwipeStart;
    foldSwipeStart = null;
    if (!start || !isFoldRailViewport()) { return; }
    var p = foldSwipePoint(ev, true);
    if (!p) { return; }
    var dx = p.x - start.x;
    var dy = p.y - start.y;
    if (Math.abs(dx) <= FOLD_RAIL_SWIPE_MIN_DX) { return; }
    if (Math.abs(dx) <= Math.abs(dy) * FOLD_RAIL_SWIPE_SLOPE) { return; }
    if (dx > 0) {
      if (start.blockRight || foldRailState === "open") { return; }
      applyFoldRail("open", true);
    } else {
      if (start.blockLeft || foldRailState === "collapsed") { return; }
      applyFoldRail("collapsed", true);
    }
  }, { passive: true });
  // Esc — 열린 폴드 드로어 닫기는 아래 통합 Esc 핸들러(오버레이 우선순위)에서 처리한다
  var searchShell = $("search-shell");
  var searchCard = $("search-results-card");
  var searchList = $("search-results");
  var searchLiveStatus = $("search-live-status");
  var SEARCH_LIVE_DEBOUNCE_MS = 250;
  var searchDebounceTimer = null;
  var searchAbortController = null;
  var searchSeq = 0;
  var searchBusy = false;
  var searchComposing = false;
  var lastSearchQuery = "";

  function isSearchOpen() {
    return !!(searchCard && !searchCard.hidden && !searchCard.classList.contains("is-closing"));
  }
  function setSearchBusy(busy) {
    searchBusy = !!busy;
    if (searchLiveStatus) { searchLiveStatus.hidden = !searchBusy; }
    if (searchList) { searchList.classList.toggle("is-loading", searchBusy); }
  }
  var searchCloseTimer = null;
  function openSearchDropdown() {
    if (!searchCard) { return; }
    if (searchCloseTimer) { clearTimeout(searchCloseTimer); searchCloseTimer = null; }
    cancelDeferredSearchClose();
    searchDeferredClosePending = false;
    searchCard.classList.remove("is-closing");
    searchCard.hidden = false;
    if (searchShell) { searchShell.classList.add("is-open"); }
    // Bot UI 13.2: 닫혀 있는 동안 건너뛴 `+ 추가` 음성 채널 잠금 표시를 열 때 한 번 맞춘다
    syncSearchAddButtons();
  }
  function closeSearchDropdown(clearResults) {
    if (searchShell) { searchShell.classList.remove("is-open"); }
    setSearchBusy(false);
    if (!searchCard) {
      if (clearResults && searchList) { searchList.replaceChildren(); }
      return;
    }
    if (searchCard.hidden || searchCard.classList.contains("is-closing")) {
      searchCard.hidden = true;
      searchCard.classList.remove("is-closing");
      if (clearResults && searchList) { searchList.replaceChildren(); }
      return;
    }
    // Bot UI 13.0: 바로 숨기지 않고 살짝 떠오르며 사라지는 퇴장 애니메이션을 보여 준다
    searchCard.classList.add("is-closing");
    if (searchCloseTimer) { clearTimeout(searchCloseTimer); }
    searchCloseTimer = setTimeout(function () {
      searchCloseTimer = null;
      if (searchCard.classList.contains("is-closing")) {
        searchCard.hidden = true;
        searchCard.classList.remove("is-closing");
        if (clearResults && searchList) { searchList.replaceChildren(); }
      }
    }, 210);
  }
  function clearSearchDebounce() {
    if (searchDebounceTimer) { clearTimeout(searchDebounceTimer); searchDebounceTimer = null; }
  }
  function abortSearchRequest() {
    if (searchAbortController) {
      try { searchAbortController.abort(); } catch (err) {}
      searchAbortController = null;
    }
  }
  function looksLikeUrl(text) {
    return /^https?:\\/\\//i.test(String(text || "").trim());
  }
  function resetSearchState() {
    clearSearchDebounce();
    abortSearchRequest();
    searchSeq += 1;
    lastSearchQuery = "";
  }

  // Bot UI 16.4: 검색 결과 `+ 추가` 클릭 레이스 픽스 —
  //   결과 패널/버튼의 pointerdown 이 먼저 오고 그 click 이 오기 전에 바깥 pointerdown 이 먼저 들어와도
  //   (특히 터치에서 `+ 추가` 를 누르고 바로 다른 곳을 누르면) 목록을 지워 버리지 않고
  //   click 이 처리될 때까지 닫기를 미룬다. 안쪽 pointerdown 은 preventDefault 로 포커스도 빼앗지 않는다.
  var insideSearch = false;
  var searchInsideClickPending = false;
  var searchDeferredClosePending = false;
  var searchDeferredCloseTimer = null;
  var searchInsideResetTimer = null;
  function cancelDeferredSearchClose() {
    if (searchDeferredCloseTimer) { clearTimeout(searchDeferredCloseTimer); searchDeferredCloseTimer = null; }
  }
  function clearInsideSearchResetTimer() {
    if (searchInsideResetTimer) { clearTimeout(searchInsideResetTimer); searchInsideResetTimer = null; }
  }
  function scheduleDeferredSearchClose() {
    // Bot UI 16.4: 바깥 pointerdown 이 안쪽 click 보다 먼저 들어왔다 — 150ms 뒤로 닫기를 미룬다
    searchDeferredClosePending = true;
    cancelDeferredSearchClose();
    searchDeferredCloseTimer = setTimeout(function () {
      searchDeferredCloseTimer = null;
      if (!isSearchOpen()) { searchDeferredClosePending = false; return; }
      searchDeferredClosePending = false;
      resetSearchState();
      closeSearchDropdown(true);
    }, 150);
  }
  function markInsideSearchPointer() {
    insideSearch = true;
    searchInsideClickPending = true;
    cancelDeferredSearchClose();
    clearInsideSearchResetTimer();
    // click 이 오지 않는 경우(포인터 취소 등)를 위한 안전장치
    searchInsideResetTimer = setTimeout(function () {
      searchInsideResetTimer = null;
      searchInsideClickPending = false;
      insideSearch = false;
    }, 700);
  }
  function finishInsideSearchPointer() {
    insideSearch = false;
    searchInsideClickPending = false;
    clearInsideSearchResetTimer();
    cancelDeferredSearchClose();
    if (searchDeferredClosePending) {
      // 바깥 탭이 먼저 들어와 미뤄 둔 닫기 — 이제 click 처리가 끝났으니 바로 닫는다
      searchDeferredClosePending = false;
      resetSearchState();
      closeSearchDropdown(true);
    }
  }
  function isInsideSearchPanelTarget(target) {
    if (!target) { return false; }
    if (searchCard && searchCard.contains && searchCard.contains(target)) { return true; }
    if (target.closest) {
      try {
        if (target.closest(".search-results-panel") || target.closest(".btn-add")) { return true; }
      } catch (err) {}
    }
    return false;
  }
  if (searchCard) {
    ["pointerdown", "mousedown"].forEach(function (evName) {
      searchCard.addEventListener(evName, function (ev) {
        markInsideSearchPointer();
        // 검색창 포커스를 빼앗지 않아 blur·바깥 닫기 핸들러가 먼저 돌 일이 없다
        if (ev && ev.preventDefault) { ev.preventDefault(); }
        if (ev && ev.stopPropagation) { ev.stopPropagation(); }
      });
    });
  }

  function thumbNode(url, extraClass) {
    var box = document.createElement("div");
    box.className = "thumb" + (extraClass ? " " + extraClass : "");
    if (url && /^https?:\\/\\//i.test(String(url))) {
      var img = document.createElement("img");
      img.alt = "";
      img.loading = "lazy";
      img.src = String(url);
      img.addEventListener("error", function () {
        box.removeChild(img);
        box.textContent = "🎵";
      });
      box.appendChild(img);
    } else {
      box.textContent = "🎵";
    }
    return box;
  }
  function setHeroImage(imgId, fallbackId, url) {
    var img = $(imgId);
    var fallback = $(fallbackId);
    if (!img) { return; }
    if (url && /^https?:\\/\\//i.test(String(url))) {
      img.onerror = function () { img.hidden = true; if (fallback) { fallback.hidden = false; } };
      img.onload = function () { img.hidden = false; if (fallback) { fallback.hidden = true; } };
      img.src = String(url);
    } else {
      img.hidden = true;
      img.removeAttribute("src");
      if (fallback) { fallback.hidden = false; }
    }
  }

  // Bot UI 13.5: 데스크톱 드롭다운과 모바일 전체 화면 오버레이가 함께 쓰는 검색 결과 행(+ 추가) 생성기
  function buildSearchResultRow(item, idx, rememberTerm) {
    var row = document.createElement("div");
    row.className = "track-row";
    row.style.animationDelay = Math.min(idx * 35, 210) + "ms";
    row.appendChild(thumbNode(item.thumbnail, ""));
    var meta = document.createElement("div");
    meta.className = "row-meta";
    var title = document.createElement("div");
    title.className = "row-title";
    title.textContent = item.title || "제목 없음";
    meta.appendChild(title);
    var sub = document.createElement("div");
    sub.className = "row-sub";
    sub.textContent = (item.uploader || "알 수 없는 채널") + " · " + (item.duration_text || "알 수 없음");
    meta.appendChild(sub);
    row.appendChild(meta);
    var addBtn = document.createElement("button");
    addBtn.type = "button";
    addBtn.className = "btn-add";
    addBtn.textContent = "+ 추가";
    addBtn.addEventListener("click", function () {
      // Bot UI 16.4: 바깥 탭으로 미뤄 둔 닫기가 있어도 `+ 추가` 가 먼저 처리되게 한다
      finishInsideSearchPointer();
      // Bot UI 12.3: Discord 로그인 사용자가 음성 채널에 없으면 요청 없이 바로 안내한다
      if (isAddBlockedByVoice()) {
        showToast("먼저 음성 채널에 들어가 주세요!", "error");
        return;
      }
      var guildId = currentGuildId();
      if (!guildId) { showToast("접속 서버를 먼저 선택해 주세요.", "error"); return; }
      var voiceSel = $("voice-select");
      var channelId = voiceSel && voiceSel.value ? voiceSel.value : "";
      if (!channelId) { channelId = preferredUserVoiceChannelId(); }
      if (addBtn.disabled) { return; }
      // Bot UI 12.4: 누르자마자 추가 중... 표시 — 이미 재생 중이면 서버가 지연 Track 을
      // 곧바로 대기열에 넣고 status 를 WebSocket 으로 즉시 푸시한다
      addBtn.disabled = true;
      addBtn.classList.add("is-pending");
      addBtn.textContent = "추가 중...";
      var payload = {
        action: "add",
        guild_id: guildId,
        url: item.webpage_url,
        channel_id: channelId || null,
        title: item.title || "",
        uploader: item.uploader || "",
        duration: item.duration_seconds,
        thumbnail: item.thumbnail || ""
      };
      Promise.resolve(sendAction(payload, addBtn)).then(function (ok) {
        addBtn.classList.remove("is-pending");
        if (!ok) {
          addBtn.textContent = "+ 추가";
          addBtn.disabled = false;
          syncAllSearchAddButtons();
          return;
        }
        // Bot UI 13.5: 모바일 오버레이에서 담은 검색어도 최근 검색에 남긴다
        if (rememberTerm) { rememberRecentSearch(rememberTerm); }
        addBtn.classList.add("is-added");
        addBtn.textContent = "✓ 추가됨";
        addBtn.disabled = true;
        setTimeout(function () {
          if (!document.body.contains(addBtn)) { return; }
          addBtn.classList.remove("is-added");
          addBtn.textContent = "+ 추가";
          addBtn.disabled = false;
          syncAllSearchAddButtons();
        }, 900);
      });
    });
    row.appendChild(addBtn);
    // Bot UI 16.4: 버튼 자체에서도 pointerdown/mousedown 기본 동작(포커스 이동)을 막고 안쪽 클릭을 표시한다
    ["pointerdown", "mousedown"].forEach(function (evName) {
      addBtn.addEventListener(evName, function (ev) {
        markInsideSearchPointer();
        if (ev && ev.preventDefault) { ev.preventDefault(); }
      });
    });
    return row;
  }

  function renderSearchResults(results) {
    if (!searchList) { return; }
    searchList.replaceChildren();
    if (!results.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "검색 결과가 없어요. 다른 검색어로 시도해 보세요.";
      searchList.appendChild(empty);
      return;
    }
    results.forEach(function (item, idx) {
      searchList.appendChild(buildSearchResultRow(item, idx));
    });
    syncSearchAddButtons();
  }

  // Bot UI 12.3: Discord 로그인 사용자가 음성 채널에 없으면 `+ 추가`를 흐리게 표시하고
  // 누르면 "먼저 음성 채널에 들어가 주세요!" 토스트만 띄운다 (서버 요청 X).
  function isDiscordUserLoggedIn() {
    var status = state.status || {};
    return !!(status.user && status.user.id);
  }
  function isAddBlockedByVoice() {
    return isDiscordUserLoggedIn() && !preferredUserVoiceChannelId();
  }
  function syncSearchAddButtons() {
    if (!searchList) { return; }
    // Bot UI 13.2: 검색 드롭다운이 닫혀 있으면 버튼을 건드리지 않는다
    if (searchCard && searchCard.hidden) { return; }
    var blocked = isAddBlockedByVoice();
    var buttons = searchList.querySelectorAll(".btn-add");
    for (var i = 0; i < buttons.length; i++) {
      var btn = buttons[i];
      if (blocked) {
        if (!btn.classList.contains("is-blocked")) {
          btn.classList.add("is-blocked");
          btn.setAttribute("aria-disabled", "true");
          btn.title = "먼저 음성 채널에 들어가 주세요!";
        }
      } else if (btn.classList.contains("is-blocked")) {
        btn.classList.remove("is-blocked");
        btn.removeAttribute("aria-disabled");
        btn.removeAttribute("title");
      }
    }
  }

  async function doSearch(options) {
    var opts = options || {};
    var live = !!opts.live;
    clearSearchDebounce();
    var q = searchInput ? searchInput.value.trim() : "";
    if (!q) {
      if (live) {
        // 입력이 비거나 공백만 남으면 드롭다운을 바로 닫는다
        resetSearchState();
        closeSearchDropdown(true);
        return;
      }
      showToast("검색어를 입력해 주세요.", "error");
      if (searchInput) { searchInput.focus(); }
      return;
    }
    if (live && looksLikeUrl(q)) {
      // URL 은 붙여넣는 도중에 자동 검색하지 않는다 (검색·담기 버튼으로 제출할 때만)
      resetSearchState();
      closeSearchDropdown(true);
      return;
    }
    abortSearchRequest();
    var controller = (typeof AbortController !== "undefined") ? new AbortController() : null;
    searchAbortController = controller;
    var seq = ++searchSeq;
    lastSearchQuery = q;
    setSearchBusy(true);
    if (live) {
      // 기존 결과가 있으면 흐리게 둔 채 새 결과로 조용히 교체한다 (깜빡임 없음)
      openSearchDropdown();
      if (searchList && !searchList.children.length) {
        var waiting = document.createElement("p");
        waiting.className = "empty";
        waiting.textContent = "검색 중…";
        searchList.appendChild(waiting);
      }
    } else if (searchBtn) {
      searchBtn.disabled = true;
      searchBtn.textContent = "검색 중…";
    }
    try {
      var searchUrl = "/api/search?q=" + encodeURIComponent(q) + (live ? "&live=1" : "");
      var res = await fetch(searchUrl, {
        credentials: "same-origin",
        headers: { "Accept": "application/json" },
        signal: controller ? controller.signal : undefined
      });
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (seq !== searchSeq) { return; }  // 늦게 도착한 옛 응답은 버린다
      if (!res.ok || body.ok === false) {
        if (!live) { showToast(body.error || "검색하지 못했어요.", "error"); }
        return;
      }
      renderSearchResults(body.results || []);
      openSearchDropdown();
    } catch (err) {
      if (err && err.name === "AbortError") { return; }
      if (seq !== searchSeq) { return; }
      showToast("서버에 연결하지 못했어요.", "error");
    } finally {
      if (seq === searchSeq) {
        setSearchBusy(false);
        searchAbortController = null;
        if (searchBtn) { searchBtn.disabled = false; searchBtn.textContent = "검색"; }
      }
    }
  }

  function scheduleLiveSearch() {
    clearSearchDebounce();
    var q = searchInput ? searchInput.value.trim() : "";
    if (!q || looksLikeUrl(q)) { doSearch({ live: true }); return; }
    // 공백만 붙거나 같은 검색어면 불필요한 요청·취소 없이 그대로 둔다
    if (q === lastSearchQuery && (isSearchOpen() || searchBusy)) { return; }
    searchDebounceTimer = setTimeout(function () {
      searchDebounceTimer = null;
      doSearch({ live: true });
    }, SEARCH_LIVE_DEBOUNCE_MS);
  }

  var searchForm = $("search-form");
  if (searchForm) {
    // Enter · 검색 버튼은 디바운스 없이 바로 검색한다
    searchForm.addEventListener("submit", function (ev) { ev.preventDefault(); doSearch(); });
  }
  if (searchInput) {
    searchInput.addEventListener("compositionstart", function () { searchComposing = true; });
    searchInput.addEventListener("compositionend", function () { searchComposing = false; scheduleLiveSearch(); });
    searchInput.addEventListener("input", function (ev) {
      if (searchComposing || (ev && ev.isComposing)) { return; }
      scheduleLiveSearch();
    });
  }
  var searchClose = $("search-close");
  if (searchClose) {
    searchClose.addEventListener("click", function () {
      resetSearchState();
      closeSearchDropdown(true);
    });
  }
  document.addEventListener("pointerdown", function (ev) {
    if (!isSearchOpen()) { return; }
    var target = ev && ev.target;
    if (isInsideSearchPanelTarget(target)) {
      // 결과 패널·`+ 추가` 안쪽 — 닫지 않고 안쪽 클릭 대기로 표시한다
      markInsideSearchPointer();
      return;
    }
    if (searchShell && target && searchShell.contains && searchShell.contains(target)) {
      return;   // 검색 입력·검색 버튼 등 검색 영역 안쪽 — 닫지 않는다
    }
    // Bot UI 16.4: 방금 `+ 추가` 를 눌렀는데 그 click 이 아직 오지 않았다면 닫기를 click 다음으로 미룬다
    if (insideSearch && searchInsideClickPending) {
      scheduleDeferredSearchClose();
      return;
    }
    resetSearchState();
    closeSearchDropdown(true);
  });

  // ----- 서버 · 음성 채널 선택 -----
  var guildSelects = [$("guild-select"), $("guild-select-m")].filter(Boolean);
  var storedGuild = readStored("botui_guild");
  if (storedGuild) { state.selectedGuildId = storedGuild; }
  guildSelects.forEach(function (sel) {
    sel.addEventListener("change", function () {
      state.selectedGuildId = sel.value;
      state.selectedChannelId = "";
      state.voiceManualChannelId = "";
      var voiceSel = $("voice-select");
      if (voiceSel) { voiceSel.setAttribute("data-key", ""); voiceSel.value = ""; }
      storeValue("botui_guild", state.selectedGuildId);
      guildSelects.forEach(function (other) {
        if (other !== sel) { other.value = sel.value; }
      });
      wsSubscribedGuildId = "";
      subscribeControlWs(state.selectedGuildId);
      refreshStatus();
    });
  });
  var voiceSelect = $("voice-select");
  if (voiceSelect) {
    voiceSelect.addEventListener("change", function () {
      state.selectedChannelId = voiceSelect.value;
      // 사용자가 드롭다운에서 직접 고른 채널은 자동 선택보다 뒤 우선순위로 기억한다
      state.voiceManualChannelId = voiceSelect.value || "";
    });
  }
  function preferredUserVoiceChannelId() {
    var status = state.status || {};
    return status.user_voice_channel_id ? String(status.user_voice_channel_id) : "";
  }
  var joinBtn = $("join-btn");
  if (joinBtn) {
    joinBtn.addEventListener("click", function () {
      var guildId = currentGuildId();
      if (!guildId) { showToast("접속 서버를 먼저 선택해 주세요.", "error"); return; }
      var channelId = voiceSelect && voiceSelect.value ? voiceSelect.value : "";
      if (!channelId) { channelId = preferredUserVoiceChannelId(); }
      if (!channelId) { showToast("음성 채널을 먼저 선택해 주세요.", "error"); return; }
      sendAction({ action: "join", guild_id: guildId, channel_id: channelId }, joinBtn);
    });
  }

  var guildSelectRenderKey = "";
  function renderGuildSelect(data) {
    if (!guildSelects.length) { return; }
    var guilds = data.guilds || [];
    var listKey = guilds.map(function (g) { return g.id + ":" + g.name; }).join("|");
    var want = state.selectedGuildId || data.selected_guild_id || "";
    // Bot UI 13.2: 서버 목록·선택이 그대로면 option 을 다시 만들지 않는다
    var renderKey = listKey + "|sel:" + String(want);
    if (renderKey === guildSelectRenderKey) { return; }
    guildSelectRenderKey = renderKey;
    guildSelects.forEach(function (sel) {
      if (sel.getAttribute("data-key") !== listKey) {
        sel.replaceChildren();
        if (!guilds.length) {
          var none = document.createElement("option");
          none.value = "";
          none.textContent = "서버 없음";
          sel.appendChild(none);
        }
        guilds.forEach(function (g) {
          var opt = document.createElement("option");
          opt.value = g.id;
          opt.textContent = g.name;
          sel.appendChild(opt);
        });
        sel.setAttribute("data-key", listKey);
      }
    });
    if (want) {
      guildSelects.forEach(function (sel) {
        var exists = false;
        for (var i = 0; i < sel.options.length; i++) {
          if (sel.options[i].value === String(want)) { exists = true; break; }
        }
        if (exists) { sel.value = String(want); }
      });
      state.selectedGuildId = String(want);
    }
  }

  function preferredVoiceChannelId(data, channels) {
    // ① 로그인 사용자의 현재 음성 채널 → ② 봇이 연결된 음성 채널 →
    // ③ 사용자가 직접 고른 채널 → ④ 첫 번째 음성 채널
    var userVoiceId = data.user_voice_channel_id ? String(data.user_voice_channel_id) : "";
    var botChannelId = data.player && data.player.channel_id ? String(data.player.channel_id) : "";
    var manualId = state.voiceManualChannelId ? String(state.voiceManualChannelId) : "";
    var firstId = channels.length ? String(channels[0].id) : "";
    var order = [userVoiceId, botChannelId, manualId, firstId];
    for (var i = 0; i < order.length; i++) {
      var candidate = order[i];
      if (!candidate) { continue; }
      for (var j = 0; j < channels.length; j++) {
        if (String(channels[j].id) === candidate) { return candidate; }
      }
    }
    return "";
  }
  var voiceSelectRenderKey = "";
  function renderVoiceSelect(data) {
    if (!voiceSelect) { return; }
    var channels = data.voice_channels || [];
    var userVoiceId = data.user_voice_channel_id ? String(data.user_voice_channel_id) : "";
    var listKey = channels.map(function (c) { return c.id + ":" + c.name; }).join("|") + "|uv:" + userVoiceId;
    var wanted = preferredVoiceChannelId(data, channels);
    // Bot UI 13.2: 채널 목록·선택이 그대로면 option 을 다시 만들거나 value 를 다시 쓰지 않는다
    var renderKey = listKey + "|w:" + wanted + "|v:" + voiceSelect.value;
    if (renderKey === voiceSelectRenderKey) { return; }
    if (voiceSelect.getAttribute("data-key") !== listKey) {
      voiceSelect.replaceChildren();
      var def = document.createElement("option");
      def.value = "";
      def.textContent = channels.length ? "음성 채널 선택" : "음성 채널 없음";
      voiceSelect.appendChild(def);
      channels.forEach(function (c) {
        var opt = document.createElement("option");
        opt.value = String(c.id);
        opt.textContent = c.name + (userVoiceId && userVoiceId === String(c.id) ? " (내 음성 채널)" : "");
        voiceSelect.appendChild(opt);
      });
      voiceSelect.setAttribute("data-key", listKey);
    }
    if (voiceSelect.value !== wanted) { voiceSelect.value = wanted; }
    state.selectedChannelId = voiceSelect.value;
    voiceSelectRenderKey = listKey + "|w:" + wanted + "|v:" + voiceSelect.value;
  }

  // ----- 재생 UI -----
  var queueRenderKey = "";
  function renderQueue(queue, count) {
    var box = $("queue-list");
    if (!box) { return; }
    setText("queue-count", count ? count + "곡" : "");
    // Bot UI 12.5: 대기열이 그대로면 다시 그리지 않아 스크롤·입장 애니메이션이 매 폴링마다
    // 되풀이되지 않는다 (바뀔 때만 부드럽게 새 행이 페이드·슬라이드로 들어온다)
    var key = queue.map(function (it) {
      return [it.title || "", it.uploader || "", it.duration_text || "", it.requester || "", it.thumbnail || ""].join("\\u0001");
    }).join("\\u0002") + "|" + String(count || 0);
    if (key === queueRenderKey) { return; }
    queueRenderKey = key;
    box.replaceChildren();
    if (!queue.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "대기열이 비어 있어요.";
      box.appendChild(empty);
      return;
    }
    queue.forEach(function (item, idx) {
      var row = document.createElement("div");
      row.className = "track-row";
      row.style.animationDelay = Math.min(idx * 35, 210) + "ms";
      row.appendChild(thumbNode(item.thumbnail, "sm"));
      var meta = document.createElement("div");
      meta.className = "row-meta";
      var title = document.createElement("div");
      title.className = "row-title";
      title.textContent = item.title || "제목 없음";
      meta.appendChild(title);
      var sub = document.createElement("div");
      sub.className = "row-sub";
      var bits = [];
      if (item.uploader) { bits.push(item.uploader); }
      bits.push(item.duration_text || "알 수 없음");
      if (item.requester) { bits.push("신청: " + item.requester); }
      sub.textContent = bits.join(" · ");
      meta.appendChild(sub);
      row.appendChild(meta);
      var removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "btn-x";
      removeBtn.title = "대기열에서 빼기";
      removeBtn.setAttribute("aria-label", "대기열에서 빼기");
      removeBtn.textContent = "✕";
      removeBtn.addEventListener("click", function () {
        var guildId = currentGuildId();
        if (!guildId) { return; }
        sendAction({ action: "queue_remove", guild_id: guildId, index: idx }, removeBtn);
      });
      row.appendChild(removeBtn);
      box.appendChild(row);
    });
  }

  function setRunIcons(isPlaying, isPaused) {
    var showPause = !!isPlaying && !isPaused;
    [["icon-pause", "icon-play"], ["mini-icon-pause", "mini-icon-play"], ["sheet-icon-pause", "sheet-icon-play"]].forEach(function (pair) {
      setVisible($(pair[0]), showPause);
      setVisible($(pair[1]), !showPause);
    });
    ["play-btn", "mini-play-btn", "sheet-play-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) {
        btn.setAttribute("aria-label", showPause ? "일시정지" : "재생");
        btn.title = showPause ? "일시정지" : "재생";
      }
    });
  }

  // 드래그 중이거나 seek 응답을 기다리는 잠금 시간에는 폴링·틱이 표시 위치를
  // 옛 위치로 되돌리지 못한다 (seek 후늦게 도착한 /api/status 를 막는다)
  function seekLocked() {
    return !!state.seeking || !!state.seekDragging || Date.now() < state.seekLockUntil;
  }
  function applyProgress(player) {
    var cur = player.current;
    if (!cur) {
      progress.playing = false;
      progress.paused = false;
      progress.base = 0;
      progress.duration = 0;
      progress.live = false;
      state.playerKey = "";
      if (!seekLocked()) {
        state.seekDragging = false;
        state.seeking = false;
        state.seekPreview = null;
      }
      renderProgress();
      return;
    }
    var dur = cur.duration_seconds;
    var live = !!(cur.is_live || dur === null || dur === undefined || Number(dur) <= 0);
    var rawPos = player.position_seconds;
    var hasPos = rawPos !== null && rawPos !== undefined && rawPos !== "" && isFinite(Number(rawPos));
    var pos = hasPos ? Number(rawPos) : 0;
    if (!isFinite(pos) || pos < 0) { pos = 0; }
    var key = String(player.guild_id || "") + "|" + String(cur.title || "") + "|" + String(dur || 0);
    var nowPlaying = !!(player.is_playing && !player.is_paused);
    // Bot UI 17.4: 서버가 주는 위치는 실제 내보낸 PCM 프레임 기준(드리프트 0)이다.
    // 매 상태 스냅샷(1.5초 폴링 · WS 푸시 · 0.5초 위치 틱)마다 기준점을 다시 잡아야
    // 벽시계 보간이 곡 후반으로 갈수록 앞서가지 않는다 (예전엔 2.5초 넘게 어긋났을 때만 맞췄다).
    if (!seekLocked() && hasPos) {
      state.playerKey = key;
      progress.base = pos;
      progress.baseAt = performance.now();
    } else if (!seekLocked()) {
      state.playerKey = key;
    }
    progress.duration = live ? 0 : Number(dur);
    progress.live = live;
    progress.playing = nowPlaying;
    progress.paused = !!player.is_paused;
    renderProgress();
  }
  // Bot UI 17.4: WS `/ws/control` 의 실시간 `position` 틱 — 서버 프레임 시계 기준 위치로
  // 탐색 중이 아닐 때 언제나 다시 기준을 잡는다 (가사 하이라이트가 소리보다 앞서가지 않게)
  function applyPositionTick(msg) {
    if (!msg || isIdleSleeping()) { return; }
    if (seekLocked()) { return; }
    var player = state.status && state.status.player;
    if (!player || !player.current) { return; }
    var pos = Number(msg.position_seconds);
    if (!isFinite(pos) || pos < 0) { return; }
    if (progress.duration > 0) { pos = Math.min(pos, progress.duration); }
    progress.base = pos;
    progress.baseAt = performance.now();
    if (msg.is_playing !== undefined) { progress.playing = !!msg.is_playing; }
    if (msg.is_paused !== undefined) { progress.paused = !!msg.is_paused; }
    renderProgress();
  }
  // Bot UI 15.0: 현재 재생 시각(초) — 폴링 사이도 performance.now() 경과로 부드럽게 보간한다
  function currentProgressSeconds() {
    if ((state.seeking || state.seekDragging) && state.seekPreview !== null && state.seekPreview !== undefined) {
      var preview = Number(state.seekPreview);
      if (isFinite(preview)) { return Math.max(0, preview); }
    }
    var elapsed = progress.base + (progress.playing ? Math.max(0, (performance.now() - progress.baseAt) / 1000) : 0);
    if (progress.duration > 0) { elapsed = Math.min(elapsed, progress.duration); }
    return Math.max(0, elapsed);
  }
  // Bot UI 14.2: 진행률 다시 그리기 — 실제로 바뀐 값만 DOM 에 쓰고,
  // 채워지는 막대는 width %(레이아웃) 대신 transform: scaleX()(합성만) 로 칠한다
  // (2560×1440 창에서 1초마다 레이아웃 스래시가 나지 않게). progressPaint 는 부트 안전을 위해 위에서 초기화한다.
  function renderProgress() {
    var elapsed = currentProgressSeconds();
    if (progress.duration > 0) { elapsed = Math.min(elapsed, progress.duration); }
    // 탐색 중(드래그·응답 대기)에는 미리보기 위치를 그리고, 폴링·250ms 틱은 슬라이더를
    // 되돌리지 않는다.
    var dragging = !!state.seeking || !!state.seekDragging;
    var preview = (dragging && state.seekPreview !== null && state.seekPreview !== undefined) ? Number(state.seekPreview) : null;
    var shown = elapsed;
    if (preview !== null && isFinite(preview)) {
      shown = progress.duration > 0 ? Math.max(0, Math.min(progress.duration, preview)) : Math.max(0, preview);
    }
    var elapsedEl = $("elapsed");
    var totalEl = $("total");
    var fill = $("progress-fill");
    var knob = $("progress-knob");
    var elapsedText = fmtClock(shown);
    var totalText = progress.live ? "LIVE" : fmtClock(progress.duration);
    var pct = progress.duration > 0 ? Math.max(0, Math.min(100, shown / progress.duration * 100)) : 0;
    var pctKey = pct.toFixed(2);
    if (pctKey !== progressPaint.pct) {
      progressPaint.pct = pctKey;
      var scale = "scaleX(" + (pct / 100).toFixed(4) + ")";
      if (fill) { fill.style.transform = scale; }
      if (knob) { knob.style.left = pctKey + "%"; }
      var miniFill = $("mini-progress-fill");
      if (miniFill) { miniFill.style.transform = scale; }
      var sheetFill = $("sheet-progress-fill");
      if (sheetFill) { sheetFill.style.transform = scale; }
      var sheetKnob = $("sheet-progress-knob");
      if (sheetKnob) { sheetKnob.style.left = pctKey + "%"; }
    }
    if (elapsedText !== progressPaint.elapsed) {
      progressPaint.elapsed = elapsedText;
      if (elapsedEl) { elapsedEl.textContent = elapsedText; }
      var sheetElapsed = $("sheet-elapsed");
      if (sheetElapsed) { sheetElapsed.textContent = elapsedText; }
    }
    if (totalText !== progressPaint.total) {
      progressPaint.total = totalText;
      if (totalEl) { totalEl.textContent = totalText; }
      var sheetTotal = $("sheet-total");
      if (sheetTotal) { sheetTotal.textContent = totalText; }
    }
    var hasCur = !!(state.status && state.status.player && state.status.player.current);
    var seekable = hasCur && progress.duration > 0 && !progress.live;
    var maxStr = seekable ? String(progress.duration) : "0";
    var valStr = seekable ? String(Math.max(0, Math.min(progress.duration, elapsed))) : "0";
    ["seek-slider", "sheet-seek-slider"].forEach(function (id) {
      var slider = $(id);
      if (!slider) { return; }
      if (slider.disabled !== !seekable) { slider.disabled = !seekable; }
      if (!seekable) {
        if (slider.value !== "0") { slider.value = "0"; }
        return;
      }
      if (slider.max !== maxStr) { slider.max = maxStr; }
      if (!dragging && slider.value !== valStr) { slider.value = valStr; }
    });
  }
  // Bot UI 13.1: 250ms → 1000ms. 숨김 탭·다른 탭·일시정지 상태에서는 아예 건너뛴다
  // (라벨은 어차피 초 단위 — 상태가 바뀔 때 applyProgress 가 즉시 한 번 그린다)
  var PROGRESS_TICK_MS = 1000;
  var progressTimer = null;
  function progressTick() {
    if (document.hidden) { return; }
    if (activeTab !== "music") { return; }
    if (!progress.playing || !(progress.duration > 0)) { return; }
    if (state.seeking || state.seekDragging) { return; }
    renderProgress();
  }
  progressTimer = setInterval(progressTick, PROGRESS_TICK_MS);

  // ----- 공개 상태 탭 (Bot UI 12.2 — 72시간 가동률 · 연속 가동 · 핑 · 72시간 막대) -----
  var KST_OFFSET_MS = 9 * 3600 * 1000;
  function kstDayIndex(epochMs) {
    return Math.floor((epochMs + KST_OFFSET_MS) / 86400000);
  }
  function fmtUptimeKo(sec) {
    var t = Math.floor(Math.max(0, Number(sec) || 0));
    var d = Math.floor(t / 86400);
    var r = t % 86400;
    var h = Math.floor(r / 3600);
    r = r % 3600;
    var m = Math.floor(r / 60);
    var s = r % 60;
    if (d > 0) { return h > 0 ? d + "일 " + h + "시간" : d + "일"; }
    if (h > 0) { return m > 0 ? h + "시간 " + m + "분" : h + "시간"; }
    if (m > 0) { return s > 0 ? m + "분 " + s + "초" : m + "분"; }
    return s + "초";
  }
  function renderUptime() {
    // Bot UI 13.1: 상태 탭이 보이고 탭이 앞에 있을 때만 그린다 (다른 탭·백그라운드에서는 0%)
    if (document.hidden || activeTab !== "status") { return; }
    if (!state.status) { return; }
    var perfNow = performance.now();
    var secs = state.uptimeBase + Math.max(0, (perfNow - state.uptimeBaseAt) / 1000);
    var cumulative = state.cumulativeBase + Math.max(0, (perfNow - state.cumulativeBaseAt) / 1000);
    var total = Math.floor(Math.max(0, secs));
    var days = 1;
    if (state.firstStartedAt > 0) {
      days = Math.max(1, kstDayIndex(Date.now()) - kstDayIndex(state.firstStartedAt * 1000) + 1);
    } else {
      days = Math.floor(cumulative / 86400) + 1;
    }
    setText("uptime-days", days + "일차");
    var startEl = $("started-at");
    if (startEl) {
      var startDate = state.firstStartedAtText ? state.firstStartedAtText.split(" ")[0] : "";
      startEl.textContent = startDate ? startDate + " 시작" : "";
      startEl.title = "누적 가동시간 " + fmtUptimeKo(cumulative);
    }
    var d = Math.floor(total / 86400);
    var h = Math.floor((total % 86400) / 3600);
    var m = Math.floor((total % 3600) / 60);
    var s = total % 60;
    var clock = "";
    if (d > 0) { clock += d + "일 "; }
    if (d > 0 || h > 0) { clock += h + "시간 "; }
    if (d > 0 || h > 0 || m > 0) { clock += m + "분 "; }
    clock += s + "초";
    setText("uptime-clock", clock);
  }
  var uptimeTimer = setInterval(renderUptime, 1000);

  // ----- 72시간 가동 막대 타임라인 (마우스 호버 툴팁 · 터치/키보드 포커스) -----
  var UPTIME_STATES = ["online", "partial", "offline", "unknown"];
  function uptimeBarText(index) {
    var item = state.uptimeHistory[index];
    if (!item) { return ""; }
    return (item.hour_label || "") + " · " + (item.label || "");
  }
  function uptimeBarsSignature(bars) {
    var parts = [];
    for (var i = 0; i < bars.length; i++) {
      var item = bars[i] || {};
      parts.push((item.hour_label || "") + "|" + (item.state || "") + "|" + (item.label || ""));
    }
    return parts.join(";");
  }
  function updateUptimeCaptionDefault() {
    var index = -1;
    for (var i = state.uptimeHistory.length - 1; i >= 0; i--) {
      var item = state.uptimeHistory[i];
      if (item && item.state && item.state !== "unknown") { index = i; break; }
    }
    setText("uptime-caption", index >= 0 ? uptimeBarText(index) : "시간별 가동 기록 없음");
  }
  function clearUptimeActiveBars() {
    var box = $("uptime-bars");
    if (!box) { return; }
    var active = box.querySelectorAll(".st-bar.is-active");
    for (var i = 0; i < active.length; i++) { active[i].classList.remove("is-active"); }
  }
  function hideUptimeTip() {
    state.uptimeTooltipIndex = -1;
    var tip = $("uptime-tooltip");
    if (tip) { tip.hidden = true; }
    clearUptimeActiveBars();
  }
  function showUptimeTip(index) {
    if (index < 0 || index >= state.uptimeHistory.length) { return; }
    state.uptimeTooltipIndex = index;
    var box = $("uptime-bars");
    var tip = $("uptime-tooltip");
    var text = uptimeBarText(index);
    if (!box) { return; }
    var bars = box.querySelectorAll(".st-bar");
    clearUptimeActiveBars();
    var active = bars[index];
    if (active) { active.classList.add("is-active"); }
    if (tip && active) {
      tip.textContent = text;
      tip.hidden = false;
      var center = active.offsetLeft + active.offsetWidth / 2;
      var half = tip.offsetWidth / 2;
      var minCenter = half + 4;
      var maxCenter = Math.max(minCenter, box.offsetWidth - half - 4);
      center = Math.max(minCenter, Math.min(maxCenter, center));
      tip.style.left = Math.round(center) + "px";
    }
    setText("uptime-caption", text);
  }
  function renderUptimeHistory(bars) {
    var list = [];
    if (Object.prototype.toString.call(bars) === "[object Array]") {
      for (var i = 0; i < bars.length && i < 72; i++) {
        var raw = bars[i] || {};
        var st = String(raw.state || "unknown");
        if (UPTIME_STATES.indexOf(st) < 0) { st = "unknown"; }
        list.push({ hour_label: String(raw.hour_label || ""), state: st, label: String(raw.label || "") });
      }
    }
    state.uptimeHistory = list;
    var sig = uptimeBarsSignature(list);
    if (sig === state.uptimeHistorySignature) {
      if (state.uptimeTooltipIndex >= 0 && state.uptimeTooltipIndex < list.length) {
        showUptimeTip(state.uptimeTooltipIndex);
      }
      return;
    }
    state.uptimeHistorySignature = sig;
    var box = $("uptime-bars");
    if (!box) { return; }
    box.replaceChildren();
    for (var k = 0; k < list.length; k++) {
      var item = list[k];
      var bar = document.createElement("button");
      bar.type = "button";
      bar.className = "st-bar st-" + item.state;
      bar.setAttribute("data-index", String(k));
      bar.setAttribute("aria-label", item.hour_label + " · " + item.label);
      box.appendChild(bar);
    }
    if (state.uptimeTooltipIndex >= 0 && state.uptimeTooltipIndex < list.length) {
      showUptimeTip(state.uptimeTooltipIndex);
    } else {
      hideUptimeTip();
      updateUptimeCaptionDefault();
    }
    // Bot UI 16.0: 모바일에서 좌우로 스크롤되는 막대는 가장 최근(오른쪽 끝 · 현재)이 바로 보이게 스크롤한다
    if (box.scrollWidth > box.clientWidth + 1) { box.scrollLeft = box.scrollWidth; }
  }
  function initUptimeTimeline() {
    var box = $("uptime-bars");
    if (!box) { return; }
    function indexFromEvent(ev) {
      var target = ev && ev.target;
      if (!target || !target.closest) { return -1; }
      var bar = target.closest(".st-bar");
      if (!bar || !box.contains(bar)) { return -1; }
      var idx = Number(bar.getAttribute("data-index"));
      return isFinite(idx) ? idx : -1;
    }
    // 마우스 포인터를 막대 위에 얹기만 해도(클릭 없이) 툴팁이 즉시 뜨고, 막대 사이를 옮기면 따라 움직인다
    box.addEventListener("mouseover", function (ev) {
      var idx = indexFromEvent(ev);
      if (idx >= 0) { showUptimeTip(idx); }
    });
    box.addEventListener("pointerdown", function (ev) {
      var idx = indexFromEvent(ev);
      if (idx >= 0) { showUptimeTip(idx); }
    });
    box.addEventListener("focusin", function (ev) {
      var idx = indexFromEvent(ev);
      if (idx >= 0) { showUptimeTip(idx); }
    });
    box.addEventListener("mouseleave", hideUptimeTip);
    box.addEventListener("focusout", hideUptimeTip);
    document.addEventListener("pointerdown", function (ev) {
      var target = ev && ev.target;
      if (target && target.closest && target.closest("#uptime-bars")) { return; }
      hideUptimeTip();
    });
    var refreshBtn = $("status-refresh-btn");
    if (refreshBtn) {
      refreshBtn.addEventListener("click", function () {
        refreshStatus(true);
      });
    }
  }

  var publicStatusRenderKey = "";
  function applyPublicStatus(data) {
    var uptime = Number(data.uptime_seconds);
    if (!isFinite(uptime) || uptime < 0) { uptime = 0; }
    var cumulative = (data.cumulative_uptime_seconds === null || data.cumulative_uptime_seconds === undefined)
      ? uptime : Number(data.cumulative_uptime_seconds);
    if (!isFinite(cumulative) || cumulative < 0) { cumulative = uptime; }
    var perfNow = performance.now();
    state.uptimeBase = uptime;
    state.uptimeBaseAt = perfNow;
    state.cumulativeBase = cumulative;
    state.cumulativeBaseAt = perfNow;
    if (Number(data.first_started_at) > 0) { state.firstStartedAt = Number(data.first_started_at); }
    state.firstStartedAtText = data.first_started_at_text || data.started_at_text || "";
    // Bot UI 13.2: 공개 상태 표시가 그대로면 DOM 을 건드리지 않는다 (가동 시계는 1초 renderUptime 이 담당)
    var percent = data.uptime_72h_percent;
    var percentText = (percent === null || percent === undefined || !isFinite(Number(percent)))
      ? "-" : Number(percent).toFixed(1) + "%";
    var pingText = (data.ping_ms === null || data.ping_ms === undefined) ? "-" : data.ping_ms + " ms";
    var online = data.ping_ms !== null && data.ping_ms !== undefined;
    var history = data.uptime_history_72h || [];
    var historyKey = "";
    if (Object.prototype.toString.call(history) === "[object Array]") {
      for (var hi = 0; hi < history.length && hi < 72; hi++) {
        var hb = history[hi] || {};
        historyKey += String(hb.hour_label || "") + ":" + String(hb.state || "unknown") + ",";
      }
    }
    var publicKey = [
      data.version || "", percentText, pingText, online ? "1" : "0",
      String(state.firstStartedAt), state.firstStartedAtText,
      String(Math.floor(uptime / 3600)), historyKey
    ].join("|");
    if (publicKey === publicStatusRenderKey) { return; }
    publicStatusRenderKey = publicKey;
    renderUptime();
    setText("uptime-72h-percent", percentText);
    renderUptimeHistory(history);
    setText("ping-main", pingText);
    var dot = $("status-dot");
    if (dot) { dot.classList.toggle("offline", !online); }
    setText("status-title", online ? "정상 가동 중" : "봇 연결 대기 중");
  }

  function updateMuteIcon(volume) {
    var muted = Number(volume) <= 0;
    ["mute-btn", "sheet-mute-btn"].forEach(function (id) {
      var btn = $(id);
      if (!btn) { return; }
      btn.textContent = muted ? "🔇" : "🔊";
      btn.title = muted ? "음소거 해제" : "음소거";
      btn.setAttribute("aria-label", muted ? "음소거 해제" : "음소거");
    });
  }

  function fillThumb(box, url) {
    if (!box) { return; }
    box.replaceChildren();
    if (url && /^https?:\\/\\//i.test(String(url))) {
      var img = document.createElement("img");
      img.alt = "";
      img.src = String(url);
      img.addEventListener("error", function () { box.replaceChildren(); box.textContent = "🎵"; });
      box.appendChild(img);
    } else {
      box.textContent = "🎵";
    }
  }

  function syncVolumeUi(volume) {
    if (!isFinite(volume)) { volume = 100; }
    var target = Math.round(Number(state.volumeTarget));
    var value = Math.round(Number(volume));
    // 드래그 중이거나 잠금 창(서버가 새 볼륨을 확인해 줄 때까지)에는 늦게 도착한
    // 폴링·옛 응답이 슬라이더·수치·음소거 아이콘을 옛 값으로 되돌리지 않게 한다.
    // 서버가 요청한 target 과 같은 값을 보고하면 그때만 잠금을 풀고 반영한다.
    if (state.volumeDragging) { return; }
    if (Date.now() < state.volumeLockUntil && value !== target) { return; }
    state.volumeLockUntil = 0;
    state.volumeTarget = value;
    var slider = $("volume-slider");
    var sheetSlider = $("sheet-volume-slider");
    if (slider) { slider.value = String(volume); }
    if (sheetSlider) { sheetSlider.value = String(volume); }
    setText("volume-readout", volume + "%");
    setText("sheet-volume-readout", volume + "%");
    updateMuteIcon(volume);
    if (volume > 0) { state.lastVolume = volume; }
  }

  var playerRenderKey = "";
  function renderPlayer(player) {
    var cur = player.current;
    var queue = player.queue || [];
    // Bot UI 13.2: 트랙·재생 상태·대기열·반복·셔플·볼륨이 그대로면 DOM·앰비언트를 다시 그리지 않는다
    // (재생 시계는 1000ms renderProgress() 가 담당 — 다른 기기 탐색처럼 위치가 크게 어긋날 때만 다시 맞춘다)
    var queueKey = queue.map(function (it) {
      return [it.title || "", it.uploader || "", it.duration_text || "", it.requester || "", it.thumbnail || ""].join("\u0001");
    }).join("\u0002");
    var playerKey = [
      player.connected ? "1" : "0",
      player.channel_id || "",
      player.channel_name || "",
      player.is_playing ? "1" : "0",
      player.is_paused ? "1" : "0",
      player.loading ? "1" : "0",
      player.repeat || "off",
      player.repeat_label || "",
      player.shuffle ? "1" : "0",
      String(player.queue_count || 0),
      String(player.volume),
      cur ? [cur.title || "", cur.uploader || "", cur.duration_seconds === null || cur.duration_seconds === undefined ? "" : String(cur.duration_seconds), cur.duration_text || "", cur.thumbnail || "", cur.requester || "", cur.is_live ? "1" : "0", cur.video_id || ""].join("\u0001") : "",
      queueKey
    ].join("\u0003");
    if (playerKey === playerRenderKey) {
      if (cur) {
        // Bot UI 17.4: 같은 곡이어도 매 상태 스냅샷의 프레임 기준 위치로 항상 다시 기준을 잡는다
        // (예전엔 2.5초 넘게 어긋났을 때만 맞춰, 폴링 사이 벽시계 보간이 점점 앞서갔다)
        applyProgress(player);
      }
      return;
    }
    playerRenderKey = playerKey;
    var nowBody = $("now-body");
    var nowIdle = $("now-idle");
    var nowArtFallback = $("now-art-fallback");
    var loading = !!player.loading || (!!cur && !!player.connected && !player.is_playing && !player.is_paused);
    ["now-pill", "sheet-now-pill"].forEach(function (id) {
      var pill = $(id);
      if (!pill) { return; }
      pill.classList.toggle("loading", loading);
      pill.textContent = loading ? "불러오는 중..." : "NOW PLAYING";
    });
    if (cur) {
      if (nowBody) { nowBody.hidden = false; }
      if (nowIdle) { nowIdle.hidden = true; }
      setText("now-title", cur.title);
      setText("now-uploader", cur.uploader || "채널 정보 없음");
      setText("now-requester", cur.requester ? "신청자: " + cur.requester : "신청자: 웹 대시보드");
      setHeroImage("now-art-img", "now-art-fallback", cur.thumbnail);
    } else {
      if (nowBody) { nowBody.hidden = true; }
      if (nowIdle) {
        nowIdle.hidden = false;
        if (loading) {
          nowIdle.textContent = "다음 곡을 불러오는 중...";
        } else {
          nowIdle.textContent = player.connected
            ? "지금 재생 중인 곡이 없어요. 검색해서 첫 곡을 추가해 보세요."
            : "봇이 음성 채널에 연결되어 있지 않아요. 음성 채널을 고르고 채널 입장을 눌러 주세요.";
        }
      }
      setHeroImage("now-art-img", "now-art-fallback", null);
      if (nowArtFallback) { nowArtFallback.hidden = false; }
    }
    updateAmbient(cur ? cur.thumbnail : null);

    // 데스크톱 하단 플레이어 바
    fillThumb($("pb-thumb"), cur ? cur.thumbnail : null);
    setText("pb-title", cur ? cur.title : "재생 중인 곡이 없어요");
    setText("pb-uploader", cur ? (cur.uploader || "채널 정보 없음") : (player.channel_name || ""));

    // 모바일 미니플레이어 + 시트
    fillThumb($("mini-thumb"), cur ? cur.thumbnail : null);
    setText("mini-title", cur ? cur.title : (player.connected ? "재생 중인 곡이 없어요" : "음성 채널에 연결되어 있지 않아요"));
    setText("mini-uploader", cur ? (cur.uploader || "채널 정보 없음") : (player.channel_name || ""));
    setText("sheet-title", cur ? cur.title : "재생 중인 곡이 없어요");
    setText("sheet-uploader", cur ? (cur.uploader || "채널 정보 없음") : "");
    setText("sheet-requester", cur ? (cur.requester ? "신청자: " + cur.requester : "신청자: 웹 대시보드") : "");
    if (cur) {
      setHeroImage("sheet-art-img", "sheet-art-fallback", cur.thumbnail);
    } else {
      setHeroImage("sheet-art-img", "sheet-art-fallback", null);
    }

    setRunIcons(player.is_playing, player.is_paused);

    var repeat = player.repeat || "off";
    ["repeat-btn", "sheet-repeat-btn"].forEach(function (id) {
      var btn = $(id);
      if (!btn) { return; }
      btn.classList.toggle("active", repeat !== "off");
      btn.title = "반복: " + (player.repeat_label || "꺼짐");
    });
    ["repeat-tag", "sheet-repeat-tag"].forEach(function (id) {
      var tag = $(id);
      if (!tag) { return; }
      tag.hidden = repeat === "off";
      tag.textContent = repeat === "one" ? "1" : (repeat === "all" ? "ALL" : "");
    });

    ["play-btn", "mini-play-btn", "sheet-play-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) { btn.disabled = !cur; }
    });
    ["skip-btn", "mini-skip-btn", "sheet-skip-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) { btn.disabled = !cur; }
    });
    ["replay-btn", "sheet-replay-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) { btn.disabled = !cur; }
    });
    ["stop-btn", "sheet-stop-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) { btn.disabled = !cur && !(player.queue_count > 0); }
    });
    ["shuffle-btn", "sheet-shuffle-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) { btn.disabled = (player.queue_count || 0) < 2; }
    });
    ["leave-btn", "sheet-leave-btn"].forEach(function (id) {
      var btn = $(id);
      if (btn) { btn.disabled = !player.connected; }
    });
    var queueClear = $("queue-clear");
    if (queueClear) { queueClear.disabled = !(player.queue && player.queue.length); }

    var volume = Number(player.volume);
    syncVolumeUi(volume);

    renderQueue(player.queue || [], player.queue_count || 0);
    applyProgress(player);
    syncLyricsForTrack(cur);
  }

  // ----- 플레이어 바 · 모바일 미니플레이어 · 시트 버튼 -----
  function bindAction(ids, action, extra) {
    ids.forEach(function (id) {
      var btn = $(id);
      if (!btn) { return; }
      btn.addEventListener("click", function (ev) {
        if (ev && ev.stopPropagation) { ev.stopPropagation(); }
        var guildId = currentGuildId();
        if (!guildId) { return; }
        var payload = { action: action, guild_id: guildId };
        if (extra) {
          Object.keys(extra).forEach(function (key) { payload[key] = extra[key]; });
        }
        sendAction(payload, btn);
      });
    });
  }
  // 재생/일시정지 버튼: 누르는 즉시 아이콘을 낙관적으로 뒤집어 반응시키고,
  // 액션 응답에 담긴 권위 있는 상태로 다시 맞춘다
  function togglePlayOptimistic(btn) {
    var guildId = currentGuildId();
    if (!guildId) { return; }
    var player = (state.status && state.status.player) || null;
    if (!player || !player.current) { return; }
    var wasPlaying = !!(player.is_playing && !player.is_paused);
    // 클릭 전에 떠 있던 폴링이 낡은 재생 상태로 되돌리지 않게 무효화한다
    appliedSeq = ++statusSeq;
    if (statusController && statusController.abort) {
      try { statusController.abort(); } catch (err) {}
    }
    statusController = null;
    setRunIcons(!wasPlaying, false);
    player.is_playing = !wasPlaying;
    player.is_paused = wasPlaying;
    sendAction({ action: "toggle_pause", guild_id: guildId }, btn);
  }
  ["play-btn", "mini-play-btn", "sheet-play-btn"].forEach(function (id) {
    var btn = $(id);
    if (!btn) { return; }
    btn.addEventListener("click", function (ev) {
      if (ev && ev.stopPropagation) { ev.stopPropagation(); }
      togglePlayOptimistic(btn);
    });
  });
  bindAction(["skip-btn", "mini-skip-btn", "sheet-skip-btn"], "skip");
  bindAction(["repeat-btn", "sheet-repeat-btn"], "loop");
  bindAction(["shuffle-btn", "sheet-shuffle-btn"], "shuffle");
  bindAction(["stop-btn", "sheet-stop-btn"], "stop");
  bindAction(["replay-btn", "sheet-replay-btn"], "replay");
  bindAction(["leave-btn", "sheet-leave-btn"], "leave");

  // ----- 진행률 바 탐색 (데스크톱 바 + 모바일 시트) -----
  // 드래그 중에는 POST 를 보내지 않는다(ffmpeg -ss 재시작이 순식간에 여러 번 일어나면
  // Termux 오디오가 끊긴다). 포인터를 놓을 때 1번만 보내되, 표시는 즉시 새 위치로
  // 옮기고 응답이 돌아올 때까지 잠가서 느린 폴링·틱이 옛 위치로 되돌리지 못하게 한다.
  function previewSeek(value) {
    state.seekDragging = true;
    state.seeking = true;
    state.seekPreview = value;
    renderProgress();
  }
  function setSeekSliders(value) {
    ["seek-slider", "sheet-seek-slider"].forEach(function (id) {
      var el = $(id);
      if (el && !el.disabled) { el.value = String(value); }
    });
  }
  async function sendSeek(guildId, target, seq) {
    var res = null;
    var body = {};
    try {
      res = await fetch("/api/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ action: "seek", guild_id: guildId, position_seconds: target })
      });
      try { body = await res.json(); } catch (err) { body = {}; }
    } catch (err) {
      res = null;
      body = {};
    }
    if (seq !== state.seekSeq) { return; }   // 더 새로운 탐색이 있으면 옛 응답은 버린다
    state.seeking = false;
    state.seekDragging = false;
    state.seekPreview = null;
    // 응답이 와도 곧바로 잠금을 0 으로 지우지 않는다. 서버 상태가 요청한 새 위치를
    // 확인해 줄 때만 풀고, 아니면 최소 1.8초 더 잠가 늦은 폴링이 옛 위치로 되돌리지 않게 한다.
    var expectedSeek = Number(state.seekCommitTarget);
    var confirmedSeek = false;
    if (body && body.status && typeof body.status === "object") {
      var confirmPlayer = body.status.player || null;
      var confirmPos = confirmPlayer ? Number(confirmPlayer.position_seconds) : NaN;
      if (isFinite(confirmPos) && isFinite(expectedSeek) && Math.abs(confirmPos - expectedSeek) <= 2.5) {
        confirmedSeek = true;
      }
    }
    if (confirmedSeek) {
      state.seekLockUntil = 0;
    } else {
      state.seekLockUntil = Math.max(state.seekLockUntil, Date.now() + SEEK_CONFIRM_LOCK_MS);
    }
    if (!res) {
      showToast("서버에 연결하지 못했어요.", "error");
      refreshStatus(true);
      return;
    }
    if (!res.ok || body.ok === false) {
      showToast(body.error || "위치를 옮기지 못했어요.", "error");
      if (res.status === 401) { refreshStatus(true); }
      state.seekLockUntil = Math.max(state.seekLockUntil, Date.now() + SEEK_CONFIRM_LOCK_MS);
      renderProgress();
      refreshStatus(true);
      return;
    }
    if (body.status && typeof body.status === "object") {
      appliedSeq = ++statusSeq;
      if (statusController && statusController.abort) {
        try { statusController.abort(); } catch (err) {}
      }
      statusController = null;
      var freshPlayer = body.status.player || null;
      var freshCur = freshPlayer && freshPlayer.current;
      if (freshCur) {
        var freshPos = Number(freshPlayer.position_seconds || 0);
        if (isFinite(freshPos) && freshPos >= 0) {
          progress.base = freshPos;
          progress.baseAt = performance.now();
        }
      }
      applyStatus(body.status);
    }
    showToast(body.message || "위치를 옮겼어요.", "ok");
    renderProgress();
    refreshStatus(true);
  }
  function commitSeek(slider) {
    commitSeekTime(Number(slider.value));
  }
  function commitSeekTime(rawTarget) {
    var target = Number(rawTarget);
    if (!isFinite(target) || target < 0) { target = 0; }
    if (progress.duration > 0) { target = Math.min(target, progress.duration); }
    // 포인터를 놓거나 가사 줄을 누르는 즉시 표시 시간·노브를 새 위치로 확정하고,
    // seek 응답이 돌아올 때까지 늦은 폴링·틱이 옛 위치로 되돌리지 못하게 잠근다
    state.seekDragging = false;
    state.seeking = true;
    state.seekPreview = target;
    state.seekCommitTarget = target;
    state.seekLockUntil = Date.now() + SEEK_LOCK_MS;
    var seq = ++state.seekSeq;
    progress.base = target;
    progress.baseAt = performance.now();
    setSeekSliders(target);
    renderProgress();
    if (lyrics.open && lyrics.synced) { updateActiveLyric(true); }
    var guildId = currentGuildId();
    if (!guildId) {
      state.seeking = false;
      state.seekPreview = null;
      state.seekLockUntil = 0;
      return;
    }
    sendSeek(guildId, target, seq);
  }
  ["seek-slider", "sheet-seek-slider"].forEach(function (id) {
    var slider = $(id);
    if (!slider) { return; }
    slider.addEventListener("input", function () {
      if (slider.disabled) { return; }
      var value = Number(slider.value);
      ["seek-slider", "sheet-seek-slider"].forEach(function (otherId) {
        var other = $(otherId);
        if (other && other !== slider) { other.value = String(value); }
      });
      previewSeek(value);
    });
    slider.addEventListener("change", function () {
      if (slider.disabled) { return; }
      commitSeek(slider);
    });
  });

  // ----- Bot UI 15.0: 실시간 싱크 가사 (LRCLIB → NetEase → QQ · 대기열 아래 카드 · 전체화면) -----
  // GET /api/lyrics 가 LRC 를 파싱해 [{time, text}] 로 내려 주면 진행률(progress)과 맞춰
  // 활성 줄만 바꾸고(activeIndex 가 바뀔 때만 DOM 쓰기 · 유휴 GPU 0%), 활성 줄이 바뀔 때만
  // 가운데로 부드럽게 스크롤한다. 줄을 누르면 그 시각으로 탐색(seek)한다.
  var LYRICS_TICK_MS = 250;
  var LYRICS_SCROLL_PAUSE_MS = 4000;
  var LYRICS_USER_SCROLL_GRACE_MS = 2600;
  var LYRICS_CACHE_LIMIT = 20;
  var LYRICS_PHONE_MAX_WIDTH = 640;
  var lyrics = {
    open: false,
    fullscreen: false,
    userCollapsed: false,
    mode: "idle",          // idle | loading | synced | plain | empty | error
    key: "",
    loading: false,
    synced: false,
    hasTranslation: false,
    lines: [],
    plain: "",
    activeIndex: -1,
    fetchSeq: 0,
    controller: null,
    bgPopOpen: false,
    lastUserScrollAt: 0,
    programmaticUntil: 0,
    userScrollUntil: 0,
    lastLyricIdx: -1,
    unchangedTicks: 0,
    tickCount: 0,
    candidateAlt: 0,
    candidateIndex: 0,
    candidateCount: 0,
    candidateSource: "",
    translationSeq: 0,
    translationController: null,
    retryTimer: null,
    retryCount: 0,
    elNodes: [],
    clientCache: {},
    clientCacheOrder: []
  };
  var lyricsPanel = $("lyrics-panel");
  var lyricsBackdrop = $("lyrics-backdrop");
  var lyricsToggleBtn = $("lyrics-toggle-btn");
  var lyricsCloseBtn = $("lyrics-close-btn");
  var lyricsFullscreenBtn = $("lyrics-fullscreen-btn");
  var lyricsFsExitBtn = $("lyrics-fs-exit-btn");
  var lyricsFsTitleEl = $("lyrics-fs-title");
  var lyricsFsSourceEl = $("lyrics-fs-source");
  var navLyricsBtn = $("nav-lyrics-btn");
  var lyricsStatusEl = $("lyrics-status");
  var lyricsListEl = $("lyrics-list");
  var lyricsPlainEl = $("lyrics-plain");
  var lyricsEmptyEl = $("lyrics-empty");
  var lyricsBadgeEl = $("lyrics-badge");
  // Bot UI 16.2: 전체화면 가사 [배경] 팝오버(가사 배경 블러 · 진하기 · 다른 가사 후보)
  var lyricsFsBgBtn = $("lyrics-fs-bg-btn");
  var lyricsBgPop = $("lyrics-bg-pop");
  var lyricsAltStatusEl = $("lyrics-alt-status");
  var lyricsAltNextBtn = $("lyrics-alt-next-btn");

  // Bot UI 16.0: 가사 한국어 번역 — 일본어·영어 가사 아래에 한국어 뜻(.lyric-tr)을 붙인다 (기본 켜짐)
  var LYRICS_TRANSLATE_KEY = "botui_lyrics_translate";
  var lyricsTrToggles = [$("lyrics-tr-toggle-btn"), $("lyrics-tr-toggle-fs-btn")].filter(Boolean);
  var lyricsTranslateOn = readStored(LYRICS_TRANSLATE_KEY) !== "0";
  function applyLyricsTranslateState(persist) {
    if (persist) { storeValue(LYRICS_TRANSLATE_KEY, lyricsTranslateOn ? "1" : "0"); }
    document.documentElement.setAttribute("data-lyrics-tr", lyricsTranslateOn ? "1" : "0");
    lyricsTrToggles.forEach(function (btn) {
      btn.setAttribute("aria-pressed", lyricsTranslateOn ? "true" : "false");
      btn.setAttribute("aria-label", lyricsTranslateOn ? "가사 한국어 번역 끄기" : "가사 한국어 번역 켜기");
    });
  }
  function toggleLyricsTranslate() {
    lyricsTranslateOn = !lyricsTranslateOn;
    applyLyricsTranslateState(true);
    // Bot UI 17.0: 켰을 때 지금 보고 있는 가사에 번역이 없으면 — 가사를 다시 받지 않고 번역만 비동기로 받아 덧붙인다
    var cur = currentLyricsTrack();
    if (lyricsTranslateOn && cur && lyrics.open && (lyrics.mode === "synced" || lyrics.mode === "plain") && !lyrics.hasTranslation) {
      fetchLyricsTranslation(lyrics.fetchSeq, lyrics.key);
    }
  }
  lyricsTrToggles.forEach(function (btn) {
    btn.addEventListener("click", function () { toggleLyricsTranslate(); });
  });
  applyLyricsTranslateState(false);

  // Bot UI 16.3: 수동 가사 싱크 보정 캡슐(− · 0.0s · +) 제거 — 예전에 localStorage 에 남은 botui_lyrics_offset 은
  //   읽지도 쓰지도 않고 항상 0으로 본다 (곡이 -10.5s 처럼 옛 값에 묶여 있지 않게).
  function currentLyricsOffset() { return 0; }

  function clearLyricsNode(el) {
    if (!el) { return; }
    if (typeof el.replaceChildren === "function") { el.replaceChildren(); return; }
    while (el.firstChild) { el.removeChild(el.firstChild); }
  }

  function lyricsTrackKey(cur) {
    if (!cur) { return ""; }
    var dur = Number(cur.duration_seconds);
    var durKey = (isFinite(dur) && dur > 0) ? String(Math.round(dur)) : "0";
    // Bot UI 16.7: 같은 제목·가수·길이라도 유튜브 영상이 바뀌면 다른 곡이다 (YouTube 수동 자막 가사 정확도)
    return String(cur.title || "") + "|" + String(cur.uploader || "") + "|" + durKey + "|" + String(cur.video_id || "");
  }

  function isPhoneLyricsLayout() {
    var width = Number(window.innerWidth);
    return isFinite(width) && width > 0 && width <= LYRICS_PHONE_MAX_WIDTH;
  }

  function currentLyricsTrack() {
    var player = state.status && state.status.player;
    return (player && player.current) || null;
  }

  function updateLyricsFullscreenMeta(cur) {
    if (!lyricsFsTitleEl) { return; }
    var current = cur || currentLyricsTrack();
    var text = "재생 중인 곡이 없어요";
    if (current && current.title) {
      var title = String(current.title || "");
      var artist = String(current.uploader || "");
      text = artist ? (title + " · " + artist) : title;
    }
    if (lyricsFsTitleEl.textContent !== text) { lyricsFsTitleEl.textContent = text; }
  }

  function setLyricsBool(el, visible) {
    if (!el) { return; }
    if (visible) { el.removeAttribute("hidden"); el.hidden = false; }
    else { el.setAttribute("hidden", ""); el.hidden = true; }
  }

  function setLyricsMode(mode, message) {
    lyrics.mode = mode;
    var showStatus = mode === "loading";
    var showList = mode === "synced";
    var showPlain = mode === "plain";
    var showEmpty = mode === "empty" || mode === "error";
    setLyricsBool(lyricsStatusEl, showStatus);
    if (lyricsStatusEl) { lyricsStatusEl.textContent = message || "가사를 불러오는 중…"; }
    setLyricsBool(lyricsListEl, showList);
    setLyricsBool(lyricsPlainEl, showPlain);
    setLyricsBool(lyricsEmptyEl, showEmpty);
    if (showEmpty && lyricsEmptyEl) {
      lyricsEmptyEl.textContent = message || "이 곡의 가사를 찾지 못했어요.";
    }
    if (lyricsBadgeEl) {
      var badge = mode === "synced" ? "싱크 가사" : (mode === "plain" ? "일반 가사" : "");
      lyricsBadgeEl.textContent = badge;
      setLyricsBool(lyricsBadgeEl, !!badge);
    }
    updateLyricsSourceBadge();
  }

  // Bot UI 17.0: 전체화면 가사 헤더의 가사 출처 배지 — YouTube 자막(사람 수동 CC) · NetEase · LRCLIB · QQ Music
  function updateLyricsSourceBadge() {
    if (!lyricsFsSourceEl) { return; }
    var show = (lyrics.mode === "synced" || lyrics.mode === "plain") && !!lyrics.candidateSource;
    if (show) {
      var label = lyricsSourceLabel(lyrics.candidateSource);
      if (lyricsFsSourceEl.textContent !== label) { lyricsFsSourceEl.textContent = label; }
      lyricsFsSourceEl.setAttribute("data-source", String(lyrics.candidateSource || "").toLowerCase());
      lyricsFsSourceEl.setAttribute("aria-label", "가사 출처: " + label);
      setLyricsBool(lyricsFsSourceEl, true);
    } else {
      setLyricsBool(lyricsFsSourceEl, false);
    }
  }

  function lyricsElapsedSeconds() {
    // Bot UI 15.0: 폴링 사이도 보간되는 현재 재생 시각(탐색 미리보기 포함)
    return currentProgressSeconds();
  }

  function currentLyricIndex(elapsed) {
    var lines = lyrics.lines;
    if (!lines || !lines.length) { return -1; }
    var shifted = Number(elapsed) + currentLyricsOffset();
    var low = 0;
    var high = lines.length - 1;
    var found = -1;
    while (low <= high) {
      var mid = (low + high) >> 1;
      if (Number(lines[mid].time) <= shifted + 0.05) { found = mid; low = mid + 1; }
      else { high = mid - 1; }
    }
    return found;
  }

  function centerLyricsLine(lineEl) {
    if (!lyricsListEl || !lineEl) { return; }
    var listHeight = lyricsListEl.clientHeight || 0;
    if (!listHeight) { return; }
    // Bot UI 15.0: 활성 줄을 스크롤 컨테이너 한가운데에 정확히 맞춘다 — scrollIntoView 금지
    var targetTop = (lineEl.offsetTop || 0) - (listHeight / 2) + ((lineEl.offsetHeight || 0) / 2);
    if (targetTop < 0) { targetTop = 0; }
    var maxTop = (lyricsListEl.scrollHeight || 0) - listHeight;
    if (maxTop > 0 && targetTop > maxTop) { targetTop = maxTop; }
    lyrics.programmaticUntil = Date.now() + 600;
    if (typeof lyricsListEl.scrollTo === "function") {
      try { lyricsListEl.scrollTo({ top: targetTop, behavior: "smooth" }); return; } catch (err) {}
    }
    lyricsListEl.scrollTop = targetTop;
  }

  function clearActiveLyricLines() {
    var nodes = lyrics.elNodes || [];
    for (var i = 0; i < nodes.length; i++) {
      var node = nodes[i];
      if (node && node.classList) { node.classList.remove("is-active"); }
    }
  }

  // Bot UI 15.1: 활성 가사 줄은 항상 딱 하나 — 전부 지우고 고른 줄 하나만 켠다 (누른 줄 즉시 반영)
  function setActiveLyricLine(idx) {
    if (!lyrics.synced || !lyrics.lines.length) { return -1; }
    var n = Number(idx);
    if (!isFinite(n) || n < 0 || n >= lyrics.elNodes.length) { n = -1; }
    clearActiveLyricLines();
    lyrics.activeIndex = n;
    lyrics.lastLyricIdx = n;
    lyrics.unchangedTicks = 0;
    var nextEl = n >= 0 ? lyrics.elNodes[n] : null;
    if (nextEl && nextEl.classList) { nextEl.classList.add("is-active"); }
    if (n >= 0 && nextEl && (lyrics.open || lyrics.fullscreen)) { centerLyricsLine(nextEl); }
    return n;
  }

  function updateActiveLyric(forceScroll, precomputedIdx) {
    if (!lyrics.synced || !lyrics.lines.length) { return; }
    var idx = (precomputedIdx === undefined || precomputedIdx === null) ? currentLyricIndex(lyricsElapsedSeconds()) : precomputedIdx;
    if (idx === lyrics.activeIndex && !forceScroll) { return; }   // 바뀐 게 없으면 DOM·스크롤 0
    // Bot UI 15.1: 이전 인덱스가 어긋났어도 활성 줄은 언제나 하나만 — 모든 줄에서 지우고 새 줄만 켠다
    clearActiveLyricLines();
    lyrics.activeIndex = idx;
    lyrics.lastLyricIdx = idx;
    lyrics.unchangedTicks = 0;
    var nextEl = idx >= 0 ? lyrics.elNodes[idx] : null;
    if (nextEl && nextEl.classList) { nextEl.classList.add("is-active"); }
    if ((lyrics.open || lyrics.fullscreen) && idx >= 0 && nextEl) {
      var now = Date.now();
      var recentManual = (now - lyrics.lastUserScrollAt) < LYRICS_SCROLL_PAUSE_MS;
      // Bot UI 16.2: 손가락·휠 스크롤 직후 2.6초는 자동 가운데 스크롤(scrollTo smooth)로 방해하지 않는다
      var inUserGrace = now < lyrics.userScrollUntil;
      if (forceScroll || (!recentManual && !inUserGrace)) { centerLyricsLine(nextEl); }
    }
  }

  function lyricsTick() {
    if (!lyrics.synced || !lyrics.lines.length) { return; }
    if (!lyrics.open && !lyrics.fullscreen) { return; }
    if (document.hidden) { return; }
    // Bot UI 15.0: 대기열 아래 인라인 카드 · 전체화면(다른 탭에서 열어도) 둘 다에서 진행
    if (activeTab !== "music" && !lyrics.fullscreen) { return; }
    if (document.documentElement.getAttribute("data-idle") === "1") { return; }
    if (!progress.playing) { return; }
    // Bot UI 16.2: 활성 줄이 그대로면 DOM·스타일 쓰기 0 — 10초 넘게 같은 줄이면 격틱(500ms)으로 쉬어 간다
    lyrics.tickCount = (lyrics.tickCount || 0) + 1;
    if (lyrics.unchangedTicks > 40 && (lyrics.tickCount % 2) === 1) { return; }
    var nextIdx = currentLyricIndex(lyricsElapsedSeconds());
    if (nextIdx === lyrics.lastLyricIdx) {
      lyrics.unchangedTicks += 1;
      return;
    }
    lyrics.unchangedTicks = 0;
    updateActiveLyric(false, nextIdx);
  }
  var lyricsTimer = setInterval(lyricsTick, LYRICS_TICK_MS);

  // Bot UI 16.2: 번역문이 없거나 원문과 똑같은 '에코' 줄은 그리지 않는다 (혼합 곡에서 한국어 줄이 두 번 찍히던 버그)
  function lyricsTranslationDiffers(original, translated) {
    var tr = String(translated === undefined || translated === null ? "" : translated).trim();
    if (!tr) { return false; }
    var orig = String(original === undefined || original === null ? "" : original).trim();
    return tr.toLowerCase() !== orig.toLowerCase();
  }

  function sanitizePlainTranslation(plain, plainTr) {
    var tr = String(plainTr === undefined || plainTr === null ? "" : plainTr).trim();
    if (!tr) { return ""; }
    var orig = String(plain === undefined || plain === null ? "" : plain).trim();
    if (tr.toLowerCase() === orig.toLowerCase()) { return ""; }
    var origLines = String(plain || "").split("\\n");
    var trLines = tr.split("\\n");
    if (origLines.length === trLines.length) {
      var out = [];
      var any = false;
      for (var i = 0; i < trLines.length; i++) {
        if (lyricsTranslationDiffers(origLines[i], trLines[i])) { out.push(trLines[i].trim()); any = true; }
        else { out.push(""); }
      }
      return any ? out.join("\\n") : "";
    }
    return tr;
  }

  function renderSyncedLyrics(lines) {
    lyrics.synced = true;
    lyrics.lines = lines;
    lyrics.elNodes = [];
    lyrics.activeIndex = -1;
    lyrics.lastLyricIdx = -1;
    lyrics.unchangedTicks = 0;
    lyrics.hasTranslation = false;
    if (lyricsListEl) { clearLyricsNode(lyricsListEl); }
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i] || {};
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "lyrics-line";
      btn.setAttribute("data-time", String(line.time));
      btn.setAttribute("data-index", String(i));
      btn.setAttribute("role", "listitem");
      var textSpan = document.createElement("span");
      textSpan.className = "lyric-text";
      textSpan.textContent = String(line.text === undefined || line.text === null ? "" : line.text);
      btn.appendChild(textSpan);
      var trText = String(line.tr === undefined || line.tr === null ? "" : line.tr).trim();
      // Bot UI 16.2: 빈 번역 · 원문과 같은 에코는 .lyric-tr 을 아예 만들지 않는다
      if (lyricsTranslationDiffers(textSpan.textContent, trText)) {
        var trSpan = document.createElement("span");
        trSpan.className = "lyric-tr";
        trSpan.textContent = trText;
        btn.appendChild(trSpan);
        lyrics.hasTranslation = true;
      }
      (function (timeValue, lineIndex) {
        btn.addEventListener("click", function () { seekToLyricTime(timeValue, lineIndex); });
      })(Number(line.time), i);
      if (lyricsListEl) { lyricsListEl.appendChild(btn); }
      lyrics.elNodes.push(btn);
    }
    setLyricsMode("synced", "");
    if (lyricsListEl) { lyricsListEl.scrollTop = 0; }
    updateActiveLyric(true);
  }

  function renderPlainLyrics(plain, plainTr) {
    lyrics.synced = false;
    lyrics.plain = plain || "";
    lyrics.lines = [];
    lyrics.elNodes = [];
    lyrics.activeIndex = -1;
    lyrics.lastLyricIdx = -1;
    lyrics.unchangedTicks = 0;
    lyrics.hasTranslation = false;
    if (lyricsPlainEl) {
      clearLyricsNode(lyricsPlainEl);
      lyricsPlainEl.textContent = lyrics.plain;
      var cleanTr = sanitizePlainTranslation(lyrics.plain, plainTr);
      if (cleanTr) {
        var trBox = document.createElement("div");
        trBox.className = "lyric-tr lyric-plain-tr";
        trBox.textContent = String(cleanTr);
        lyricsPlainEl.appendChild(trBox);
        lyrics.hasTranslation = true;
      }
      lyricsPlainEl.scrollTop = 0;
    }
    setLyricsMode("plain", "");
  }

  function resetLyricsContent() {
    lyrics.synced = false;
    lyrics.hasTranslation = false;
    lyrics.lines = [];
    lyrics.elNodes = [];
    lyrics.activeIndex = -1;
    lyrics.lastLyricIdx = -1;
    lyrics.unchangedTicks = 0;
    lyrics.plain = "";
    if (lyricsListEl) { clearLyricsNode(lyricsListEl); }
    if (lyricsPlainEl) { clearLyricsNode(lyricsPlainEl); lyricsPlainEl.textContent = ""; }
  }

  function applyLyricsResult(result, key) {
    if (key !== lyrics.key) { return; }
    lyrics.loading = false;
    if (!result || result.ok === false) {
      resetLyricsContent();
      setLyricsMode("error", "가사를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.");
      return;
    }
    if (!result.found) {
      resetLyricsContent();
      // Bot UI 17.3: 연주곡(NetEase·QQ 연주곡 안내 문구뿐 · instrumental)이면 연주곡이라고 알려 준다
      setLyricsMode("empty", result.instrumental ? "가사가 없는 연주곡이에요." : "이 곡의 가사를 찾지 못했어요.");
      return;
    }
    // Bot UI 16.2: 다른 가사 후보 상태 — 후보 번호 / 전체 후보 수 / 출처 (팝오버 '후보 1/4 · NetEase')
    if (typeof result.candidate_index === "number" && isFinite(result.candidate_index)) {
      lyrics.candidateIndex = Math.max(0, Math.floor(result.candidate_index));
    } else {
      lyrics.candidateIndex = 0;
    }
    if (typeof result.candidate_count === "number" && isFinite(result.candidate_count) && result.candidate_count > 0) {
      lyrics.candidateCount = Math.floor(result.candidate_count);
    } else {
      lyrics.candidateCount = 0;
    }
    lyrics.candidateSource = String(result.source || lyrics.candidateSource || "");
    updateLyricsAltUi();
    var lines = [];
    if (result.synced && result.lines && result.lines.length) {
      for (var i = 0; i < result.lines.length; i++) {
        var item = result.lines[i] || {};
        var stamp = Number(item.time);
        if (!isFinite(stamp)) { continue; }
        var lineText = String(item.text === undefined || item.text === null ? "" : item.text);
        var lineTr = String(item.tr === undefined || item.tr === null ? "" : item.tr);
        if (!lyricsTranslationDiffers(lineText, lineTr)) { lineTr = ""; }
        lines.push({ time: stamp, text: lineText, tr: lineTr });
      }
    }
    if (lines.length) { renderSyncedLyrics(lines); return; }
    if (result.plain) { renderPlainLyrics(String(result.plain), result.plain_tr ? String(result.plain_tr) : ""); return; }
    resetLyricsContent();
    setLyricsMode("empty", "이 곡의 가사를 찾지 못했어요.");
  }

  // Bot UI 17.0: 응답에 한국어 번역(tr · plain_tr)이 이미 들어 있는지 (사람 CC 번역 포함)
  function lyricsResultHasTranslation(result) {
    if (!result || result.found === false) { return false; }
    if (result.synced && Array.isArray(result.lines)) {
      for (var i = 0; i < result.lines.length; i++) {
        var item = result.lines[i] || {};
        if (lyricsTranslationDiffers(item.text, item.tr)) { return true; }
      }
      return false;
    }
    return !!(result.plain_tr && String(result.plain_tr).trim());
  }

  // Bot UI 17.0: 노드의 바로 아래 자식 중 .lyric-tr 만 찾는다 (querySelector 대신 children 순회 — 스텁·브라우저 모두 안전)
  function findLyricTrChild(node) {
    if (!node) { return null; }
    var kids = node.children || [];
    for (var k = 0; k < kids.length; k++) {
      var kid = kids[k];
      if (!kid) { continue; }
      if (kid.className === "lyric-tr" || kid.className === "lyric-tr lyric-plain-tr") { return kid; }
      if (kid.classList && (kid.classList.contains("lyric-tr") || kid.classList.contains("lyric-plain-tr"))) { return kid; }
    }
    return null;
  }

  // Bot UI 17.3: 가사 출처 우선순위 — youtube-cc(사람 수동 자막 · 0.00초 싱크)가 언제나 1순위, 그 다음 LRCLIB → NetEase → QQ
  function lyricsSourcePriority(source) {
    var s = String(source || "").toLowerCase();
    if (s === "youtube-cc") { return 0; }
    if (s === "lrclib") { return 1; }
    if (s === "netease") { return 2; }
    if (s === "qq") { return 3; }
    return 4;
  }

  // Bot UI 17.3: 2단계 번역 응답이 1단계 가사와 **같은 가사**인지 — 출처 · 줄 수 · 줄마다 원문 텍스트가 모두 같아야 한다.
  //   다를 때 인덱스만으로 tr 을 옮기면 엉뚱한 줄에 다른 가사 번역(예: '춤추는 인형들')이 붙는다.
  function lyricsTranslationMatchesBase(result) {
    if (!result || result.found === false || !Array.isArray(result.lines)) { return false; }
    if (String(result.source || "") !== String(lyrics.candidateSource || "")) { return false; }
    if (!Array.isArray(lyrics.lines) || result.lines.length !== lyrics.lines.length) { return false; }
    for (var i = 0; i < lyrics.lines.length; i++) {
      var item = result.lines[i] || {};
      var base = lyrics.lines[i] || {};
      var nextText = String(item.text === undefined || item.text === null ? "" : item.text).trim();
      var baseText = String(base.text === undefined || base.text === null ? "" : base.text).trim();
      if (nextText !== baseText) { return false; }
    }
    return true;
  }

  // Bot UI 17.3: 2단계 결과가 1단계보다 **더 좋은 가사**인지 — 더 높은 우선순위 출처(youtube-cc > LRCLIB > NetEase > QQ)이면서
  //   번역이 붙어 있거나, 같은 youtube-cc 가 0.00초 사람 번역 하이브리드(일본어 원문 크게 + 한국어 번역 작게)로 바뀐 경우.
  function lyricsTranslationCanReplaceBase(result) {
    if (!result || result.found === false) { return false; }
    if (!lyricsResultHasTranslation(result)) { return false; }
    var baseSource = String(lyrics.candidateSource || "");
    var nextSource = String(result.source || "");
    if (lyricsSourcePriority(nextSource) < lyricsSourcePriority(baseSource)) { return true; }
    if (nextSource === "youtube-cc" && baseSource === "youtube-cc" && result.translation_provider === "youtube-cc") { return true; }
    return false;
  }

  // Bot UI 17.0/17.3: 두 단계 로딩 ② — 원문 가사가 이미 화면에 뜬 뒤 번역만 기존 줄(.lyric-tr) 위에 덧붙인다 (다시 그리지 않음)
  //   ★ 1단계와 2단계가 같은 가사(출처 · 줄 수 · 줄마다 원문 일치)일 때만 제자리 덧붙인다.
  //   ★ 다르면 인덱스로 섞지 않는다 — 더 좋은 출처(YouTube 자막 하이브리드)일 때만 가사 전체를 깨끗하게 다시 그리고, 아니면 버린다.
  //   반환: { applied, accepted, replaced }
  function overlayLyricsTranslation(result, key) {
    var outcome = { applied: 0, accepted: false, replaced: false };
    if (key !== lyrics.key || !result || result.found === false) { return outcome; }
    if (lyrics.mode === "synced" && lyrics.synced && Array.isArray(result.lines)) {
      if (lyricsTranslationMatchesBase(result)) {
        outcome.accepted = true;
        var count = Math.min(lyrics.lines.length, result.lines.length);
        for (var i = 0; i < count; i++) {
          var item = result.lines[i] || {};
          var line = lyrics.lines[i];
          if (!line) { continue; }
          var tr = String(item.tr === undefined || item.tr === null ? "" : item.tr).trim();
          if (!lyricsTranslationDiffers(line.text, tr)) { continue; }
          line.tr = tr;
          var node = lyrics.elNodes[i];
          if (!node) { continue; }
          var trSpan = findLyricTrChild(node);
          if (!trSpan) {
            trSpan = document.createElement("span");
            trSpan.className = "lyric-tr";
            node.appendChild(trSpan);
          }
          if (trSpan.textContent !== tr) { trSpan.textContent = tr; }
          lyrics.hasTranslation = true;
          outcome.applied += 1;
        }
        if (outcome.applied > 0 && (lyrics.open || lyrics.fullscreen)) {
          // 번역 줄이 붙어 줄 높이가 커졌으니 활성 줄을 다시 가운데로 맞춘다
          lyrics.activeIndex = -1;
          updateActiveLyric(true);
        }
        return outcome;
      }
      if (lyricsTranslationCanReplaceBase(result)) {
        // 더 좋은 출처 가사(예: NetEase → YouTube 자막 일본어 원문 + 사람 한국어 번역) — 통째로 깨끗하게 교체
        applyLyricsResult(result, key);
        outcome.accepted = true;
        outcome.replaced = true;
        outcome.applied = Array.isArray(result.lines) ? result.lines.length : 0;
        return outcome;
      }
      if (window.console && typeof window.console.warn === "function") {
        window.console.warn(
          "가사 번역 응답이 현재 가사와 달라 덧붙이지 않음 (source " + String(lyrics.candidateSource) +
          " → " + String(result.source || "") + ", lines " + lyrics.lines.length + " → " +
          (result.lines ? result.lines.length : 0) + ")"
        );
      }
      return outcome;
    }
    if (lyrics.mode === "plain" && typeof result.plain_tr === "string" && result.plain_tr.trim()) {
      var sameSource = String(result.source || "") === String(lyrics.candidateSource || "");
      var samePlain = (typeof result.plain !== "string") || (String(result.plain).trim() === String(lyrics.plain || "").trim());
      if (sameSource && samePlain) {
        outcome.accepted = true;
        var cleanTr = sanitizePlainTranslation(lyrics.plain, result.plain_tr);
        if (cleanTr && lyricsPlainEl) {
          var trBox = findLyricTrChild(lyricsPlainEl);
          if (!trBox) {
            trBox = document.createElement("div");
            trBox.className = "lyric-tr lyric-plain-tr";
            lyricsPlainEl.appendChild(trBox);
          }
          if (trBox.textContent !== cleanTr) { trBox.textContent = cleanTr; }
          lyrics.hasTranslation = true;
          outcome.applied += 1;
          if (lyrics.open || lyrics.fullscreen) {
            lyrics.activeIndex = -1;
            updateActiveLyric(true);
          }
        }
        return outcome;
      }
      if (lyricsTranslationCanReplaceBase(result)) {
        applyLyricsResult(result, key);
        outcome.accepted = true;
        outcome.replaced = true;
        outcome.applied = 1;
        return outcome;
      }
      return outcome;
    }
    return outcome;
  }

  // Bot UI 17.0/17.3: 두 단계 로딩 ② — [번역] 이 켜져 있을 때 원문을 먼저 그린 뒤 번역(translate=1)만 따로 받아 덧붙인다
  async function fetchLyricsTranslation(seq, key) {
    var cur = currentLyricsTrack();
    if (!cur || !cur.title) { return; }
    if (key !== lyrics.key || seq !== lyrics.fetchSeq) { return; }
    if (lyrics.mode !== "synced" && lyrics.mode !== "plain") { return; }
    // Bot UI 17.3: 번역 캐시도 다른 가사 후보(alt)와 섞이지 않게 후보 번호까지 키에 넣는다
    var trCacheKey = key + "|tr|" + String(lyrics.candidateAlt || 0);
    if (Object.prototype.hasOwnProperty.call(lyrics.clientCache, trCacheKey)) {
      var cachedOverlay = overlayLyricsTranslation(lyrics.clientCache[trCacheKey], key);
      if (cachedOverlay.accepted) { return; }
    }
    if (lyrics.hasTranslation) { return; }
    lyrics.translationSeq += 1;
    var trSeq = lyrics.translationSeq;
    if (lyrics.translationController && typeof lyrics.translationController.abort === "function") {
      try { lyrics.translationController.abort(); } catch (err) {}
    }
    lyrics.translationController = (typeof AbortController === "function") ? new AbortController() : null;
    var outcome = await fetchLyricsJson(
      buildLyricsQueryParams(cur, lyrics.candidateAlt || 0, true), lyrics.translationController
    );
    if (trSeq !== lyrics.translationSeq || key !== lyrics.key || seq !== lyrics.fetchSeq) { return; }
    lyrics.translationController = null;
    var res = outcome.res, body = outcome.body;
    if (!res || !res.ok || !body || body.ok === false || !body.found) { return; }
    var overlayOutcome = overlayLyricsTranslation(body, key);
    if (!overlayOutcome.accepted) { return; }
    // Bot UI 17.3: 같은 가사에 덧붙였거나 더 좋은 출처로 통째로 교체했을 때만 캐시에 남긴다 —
    //   엇갈린 다른 출처 번역은 캐시에도 남기지 않아 다음에 다시 열어도 섞이지 않는다.
    if (overlayOutcome.applied > 0 || overlayOutcome.replaced) {
      rememberLyricsResult(trCacheKey, body);
      if (overlayOutcome.replaced) { rememberLyricsResult(key + "|raw", body); }
    }
  }

  function rememberLyricsResult(key, result) {
    if (!key || !result) { return; }
    if (!Object.prototype.hasOwnProperty.call(lyrics.clientCache, key)) {
      lyrics.clientCacheOrder.push(key);
    }
    lyrics.clientCache[key] = result;
    while (lyrics.clientCacheOrder.length > LYRICS_CACHE_LIMIT) {
      var oldest = lyrics.clientCacheOrder.shift();
      if (oldest && oldest !== key) { delete lyrics.clientCache[oldest]; }
    }
  }

  // Bot UI 17.0/17.1: 가사 JSON 요청 + 상한 시간(타임아웃이면 AbortController 로 끊고 timedOut=true)
  // Bot UI 17.1: 12초 → 25초 — 일반 가사 후보 조회(영문 제목 재검색 포함)와 폰 Termux yt-dlp 수동 자막 추출이
  //   합쳐져 18초 넘게 걸려도(실기기 18.51초) 화면이 "가사를 불러오지 못했어요"로 끊기지 않는다.
  //   캐시에 이미 있는 곡은 서버·브라우저 캐시에서 0.1초 안에 바로 돌아온다.
  var LYRICS_FETCH_TIMEOUT_MS = 25000;
  var LYRICS_RETRY_DELAY_MS = 1200;
  async function fetchLyricsJson(params, controller) {
    var timedOut = false;
    var timer = null;
    if (typeof setTimeout === "function") {
      timer = setTimeout(function () {
        timedOut = true;
        if (controller && typeof controller.abort === "function") {
          try { controller.abort(); } catch (err) {}
        }
      }, LYRICS_FETCH_TIMEOUT_MS);
    }
    var res = null;
    var body = null;
    try {
      res = await fetch("/api/lyrics?" + params, {
        credentials: "same-origin",
        headers: { "Accept": "application/json" },
        signal: controller ? controller.signal : undefined
      });
      try { body = await res.json(); } catch (err) { body = null; }
    } catch (err) {
      res = null;
      body = null;
    }
    if (timer) { clearTimeout(timer); }
    return { res: res, body: body, timedOut: timedOut };
  }

  // Bot UI 17.0: 타임아웃·네트워크 오류일 때만 — 같은 곡에 그대로 있으면 1.2초 뒤 한 번 부드럽게 자동 재시도
  function scheduleLyricsAutoRetry(key, reason) {
    if (window.console && typeof window.console.warn === "function") {
      window.console.warn("가사 불러오기 일시 오류(" + reason + ") — 자동 재시도 예정");
    }
    if (lyrics.retryCount >= 1) { return; }
    if (lyrics.retryTimer) { clearTimeout(lyrics.retryTimer); lyrics.retryTimer = null; }
    lyrics.retryCount += 1;
    lyrics.retryTimer = setTimeout(function () {
      lyrics.retryTimer = null;
      if (key !== lyrics.key) { return; }
      if (!lyrics.open && !lyrics.fullscreen) { return; }
      if (lyrics.mode !== "error") { return; }
      loadLyricsForCurrentTrack(true);
    }, LYRICS_RETRY_DELAY_MS);
  }

  async function loadLyricsForCurrentTrack(force) {
    var player = state.status && state.status.player;
    var cur = player && player.current;
    if (!cur || !cur.title) {
      lyrics.key = "";
      lyrics.fetchSeq += 1;
      lyrics.loading = false;
      resetLyricsContent();
      setLyricsMode("idle", "");
      return;
    }
    var key = lyricsTrackKey(cur);
    if (!force && key === lyrics.key && (lyrics.mode === "synced" || lyrics.mode === "plain")) {
      return;
    }
    if (key !== lyrics.key) {
      lyrics.candidateAlt = 0;
      lyrics.candidateIndex = 0;
      lyrics.candidateCount = 0;
      lyrics.candidateSource = "";
      lyrics.retryCount = 0;
      if (lyrics.retryTimer) { clearTimeout(lyrics.retryTimer); lyrics.retryTimer = null; }
      updateLyricsAltUi();
    }
    lyrics.key = key;
    lyrics.fetchSeq += 1;
    lyrics.translationSeq += 1;
    // Bot UI 16.7: 곡이 바뀌면 진행 중이던 예전 가사 요청을 즉시 취소해 새 곡 가사가 빨리 뜨게 한다
    if (lyrics.controller && typeof lyrics.controller.abort === "function") {
      try { lyrics.controller.abort(); } catch (err) {}
    }
    lyrics.controller = null;
    if (lyrics.translationController && typeof lyrics.translationController.abort === "function") {
      try { lyrics.translationController.abort(); } catch (err) {}
    }
    lyrics.translationController = null;
    var seq = lyrics.fetchSeq;
    lyrics.loading = true;
    resetLyricsContent();
    updateLyricsAltUi();
    var rawCacheKey = key + "|raw";
    // Bot UI 17.3: 번역 캐시도 다른 가사 후보(alt)와 섞이지 않게 후보 번호까지 키에 넣는다
    var trCacheKey = key + "|tr|" + String(lyrics.candidateAlt || 0);
    // Bot UI 17.0: 번역 포함 캐시가 있으면 그걸 바로 (원문 + 번역이 함께 들어 있음 · 즉시 표시)
    var cachedTr = lyricsTranslateOn && Object.prototype.hasOwnProperty.call(lyrics.clientCache, trCacheKey) ? lyrics.clientCache[trCacheKey] : null;
    if (cachedTr) {
      lyrics.loading = false;
      lyrics.retryCount = 0;
      applyLyricsResult(cachedTr, key);
      return;
    }
    // Bot UI 17.0: 번역 없는 원문 캐시가 있으면 먼저 즉시 그린다 — 번역은 뒤이어 덧붙인다
    var cachedRaw = Object.prototype.hasOwnProperty.call(lyrics.clientCache, rawCacheKey) ? lyrics.clientCache[rawCacheKey] : null;
    if (cachedRaw) {
      lyrics.loading = false;
      lyrics.retryCount = 0;
      applyLyricsResult(cachedRaw, key);
      if (lyricsTranslateOn && cachedRaw.found) {
        if (lyricsResultHasTranslation(cachedRaw)) { rememberLyricsResult(trCacheKey, cachedRaw); }
        else if (!lyrics.hasTranslation) { fetchLyricsTranslation(seq, key); }
      }
      return;
    }
    setLyricsMode("loading", "가사를 불러오는 중…");
    // Bot UI 17.0: 두 단계 로딩 — ① 번역 없는 원문 가사를 먼저 받아 즉시 화면에 띄우고(0.5초 안),
    //   ② [번역] 이 켜져 있으면 번역(translate=1)을 비동기로 따로 받아 기존 줄 위에 tr 을 덧붙인다.
    //   예전에는 translate=1 한 번을 기다리느라 가사가 나오기까지 몇 초씩 빈 화면이었다.
    var params = buildLyricsQueryParams(cur, 0, false);
    lyrics.controller = (typeof AbortController === "function") ? new AbortController() : null;
    var outcome = await fetchLyricsJson(params, lyrics.controller);
    if (seq !== lyrics.fetchSeq || key !== lyrics.key) { return; }
    lyrics.controller = null;
    var res = outcome.res, body = outcome.body;
    if (!res || !res.ok || !body || body.ok === false) {
      // Bot UI 17.0: 타임아웃·네트워크 오류는 "가사 없음" 과 구분한다 — 오류 안내를 보여 주고 한 번 자동 재시도
      lyrics.loading = false;
      resetLyricsContent();
      setLyricsMode("error", "가사를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.");
      scheduleLyricsAutoRetry(key, outcome.timedOut ? "시간 초과" : "네트워크 오류");
      return;
    }
    lyrics.retryCount = 0;
    rememberLyricsResult(rawCacheKey, body);
    applyLyricsResult(body, key);
    if (lyricsTranslateOn && body.found) {
      if (lyricsResultHasTranslation(body)) { rememberLyricsResult(trCacheKey, body); }
      else if (!lyrics.hasTranslation) { fetchLyricsTranslation(seq, key); }
    }
  }

  function syncLyricsForTrack(cur) {
    var key = cur ? lyricsTrackKey(cur) : "";
    if (lyricsToggleBtn) { lyricsToggleBtn.disabled = !cur; }
    updateLyricsFullscreenMeta(cur);
    if (!cur && lyrics.fullscreen) { setLyricsFullscreen(false); }
    if (!isPhoneLyricsLayout()) {
      // PC·폴드(≥641px): 곡이 재생 중이면 가사 카드를 대기열 아래에 기본으로 펼쳐 보여 준다
      if (!cur) {
        if (lyrics.open) { setLyricsOpen(false); }
        else if (key !== lyrics.key) {
          lyrics.key = key;
          lyrics.fetchSeq += 1;
          lyrics.loading = false;
          resetLyricsContent();
          setLyricsMode("idle", "");
        }
        return;
      }
      if (!lyrics.userCollapsed && !lyrics.open) { setLyricsOpen(true); }
      if (lyrics.open) {
        if (key !== lyrics.key) { loadLyricsForCurrentTrack(true); }
        return;
      }
      if (key !== lyrics.key) {
        lyrics.key = key;
        lyrics.fetchSeq += 1;
        lyrics.loading = false;
        resetLyricsContent();
        setLyricsMode("idle", "");
      }
      return;
    }
    // 휴대폰(≤640px): [🎤 가사] 버튼을 누르면 바텀 시트로 올라온다
    if (!lyrics.open) {
      if (key !== lyrics.key) {
        lyrics.key = key;
        lyrics.fetchSeq += 1;
        lyrics.loading = false;
        resetLyricsContent();
        setLyricsMode("idle", "");
      }
      return;
    }
    if (key !== lyrics.key) { loadLyricsForCurrentTrack(true); }
  }

  function setLyricsOpen(open, fromUser) {
    open = !!open;
    if (fromUser) { lyrics.userCollapsed = !open && !isPhoneLyricsLayout(); }
    if (!open && lyrics.fullscreen) { setLyricsFullscreen(false); }
    lyrics.open = open;
    if (lyricsPanel) { lyricsPanel.hidden = !lyrics.open; }
    if (lyricsBackdrop) {
      lyricsBackdrop.hidden = !lyrics.open;
      lyricsBackdrop.classList.toggle("open", lyrics.open);
    }
    if (lyrics.open) { document.documentElement.setAttribute("data-lyrics", "1"); }
    else { document.documentElement.removeAttribute("data-lyrics"); }
    if (lyricsToggleBtn) { lyricsToggleBtn.setAttribute("aria-expanded", lyrics.open ? "true" : "false"); }
    if (lyrics.open) {
      lyrics.lastUserScrollAt = 0;
      lyrics.userScrollUntil = 0;
      loadLyricsForCurrentTrack(false);
      if (lyrics.mode === "synced") { lyrics.activeIndex = -1; updateActiveLyric(true); }
    } else {
      lyrics.fetchSeq += 1;
      lyrics.translationSeq += 1;
      if (lyrics.controller && typeof lyrics.controller.abort === "function") {
        try { lyrics.controller.abort(); } catch (err) {}
      }
      lyrics.controller = null;
      if (lyrics.translationController && typeof lyrics.translationController.abort === "function") {
        try { lyrics.translationController.abort(); } catch (err) {}
      }
      lyrics.translationController = null;
      lyrics.loading = false;
      if (lyrics.mode === "loading") { setLyricsMode("idle", ""); }
      setLyricsBgPop(false);
    }
  }

  function setLyricsBgPop(open) {
    open = !!open && !!lyricsBgPop;
    lyrics.bgPopOpen = open;
    if (open) {
      // Bot UI 16.7: 모바일에서 헤더 버튼 줄을 덮지 않도록 헤더 바로 아래(+8px)로 위치를 맞춘다
      var head = $("lyrics-fs-head");
      if (lyricsBgPop && head && typeof head.getBoundingClientRect === "function") {
        try {
          var rect = head.getBoundingClientRect();
          if (rect && rect.bottom > 0) { lyricsBgPop.style.top = Math.round(rect.bottom + 8) + "px"; }
        } catch (err) {}
      }
    }
    if (lyricsBgPop) {
      if (open) { lyricsBgPop.removeAttribute("hidden"); lyricsBgPop.hidden = false; lyricsBgPop.classList.add("open"); }
      else { lyricsBgPop.classList.remove("open"); lyricsBgPop.hidden = true; lyricsBgPop.setAttribute("hidden", ""); }
    }
    if (lyricsFsBgBtn) { lyricsFsBgBtn.setAttribute("aria-expanded", open ? "true" : "false"); }
  }

  function setLyricsFullscreen(on) {
    on = !!on;
    if (on) {
      var cur = currentLyricsTrack();
      if (!cur) { showToast("지금 재생 중인 곡이 없어요.", "error"); return; }
      if (!lyrics.open) {
        lyrics.userCollapsed = false;
        setLyricsOpen(true);
      }
    }
    lyrics.fullscreen = on;
    if (!on) { setLyricsBgPop(false); }
    if (lyricsPanel) { lyricsPanel.classList.toggle("is-fullscreen", on); }
    if (on) { document.documentElement.setAttribute("data-lyrics-fs", "1"); }
    else { document.documentElement.removeAttribute("data-lyrics-fs"); }
    // Bot UI 15.1: 전체화면 전용 초강력 프리블러 배경을 켜고/내린다 (닫을 때는 현재 곡 블롭을 캐시해 둔다)
    syncLyricsFsBackdrop();
    if (lyricsFullscreenBtn) {
      lyricsFullscreenBtn.setAttribute("aria-pressed", on ? "true" : "false");
      lyricsFullscreenBtn.setAttribute("aria-label", on ? "가사 전체화면 닫기" : "가사 전체화면");
      lyricsFullscreenBtn.textContent = on ? "⛶ 축소" : "⛶ 전체화면";
    }
    updateLyricsFullscreenMeta();
    if (on) {
      tabButtons.forEach(function (btn) { btn.classList.remove("active"); btn.setAttribute("aria-current", "false"); });
      if (navLyricsBtn) { navLyricsBtn.classList.add("active"); navLyricsBtn.setAttribute("aria-pressed", "true"); }
    } else {
      if (navLyricsBtn) { navLyricsBtn.classList.remove("active"); navLyricsBtn.setAttribute("aria-pressed", "false"); }
      tabButtons.forEach(function (btn) {
        var onTab = btn.getAttribute("data-tab") === activeTab;
        btn.classList.toggle("active", onTab);
        btn.setAttribute("aria-current", onTab ? "page" : "false");
      });
    }
    scheduleNavGlassPill();
    if (lyrics.open && lyrics.mode === "synced") {
      lyrics.activeIndex = -1;
      updateActiveLyric(true);
    }
  }

  function seekToLyricTime(seconds, lineIndex) {
    var time = Number(seconds);
    if (!isFinite(time) || time < 0) { return; }
    var player = state.status && state.status.player;
    if (!player || !player.current) { showToast("지금 재생 중인 곡이 없어요.", "error"); return; }
    if (!(progress.duration > 0) || progress.live) { showToast("이 곡은 위치를 옮길 수 없어요.", "error"); return; }
    // Bot UI 15.1: 누른 줄을 상태 폴링을 기다리지 않고 그 자리에서 즉시 활성으로 표시한다
    // Bot UI 16.1: 싱크 보정(offset)만큼 앞당겨 탐색한다 — target = Math.max(0, line.time - offset)
    var hasLineIndex = (lineIndex !== undefined && lineIndex !== null);
    if (hasLineIndex) { setActiveLyricLine(Number(lineIndex)); }
    commitSeekTime(Math.max(0, time - currentLyricsOffset()));
    if (hasLineIndex) { setActiveLyricLine(Number(lineIndex)); }
  }

  if (lyricsToggleBtn) {
    lyricsToggleBtn.addEventListener("click", function () { setLyricsOpen(!lyrics.open, true); });
  }
  if (lyricsCloseBtn) {
    lyricsCloseBtn.addEventListener("click", function () { setLyricsOpen(false, true); });
  }
  if (lyricsBackdrop) {
    lyricsBackdrop.addEventListener("click", function () { setLyricsOpen(false, true); });
  }
  if (lyricsFullscreenBtn) {
    lyricsFullscreenBtn.addEventListener("click", function () { setLyricsFullscreen(!lyrics.fullscreen); });
  }
  if (lyricsFsExitBtn) {
    lyricsFsExitBtn.addEventListener("click", function () { setLyricsFullscreen(false); });
  }
  if (lyricsFsBgBtn) {
    lyricsFsBgBtn.addEventListener("click", function () {
      if (!lyrics.fullscreen) { return; }
      setLyricsBgPop(!lyrics.bgPopOpen);
    });
  }
  // Bot UI 16.2: 다른 가사 후보 — 곡별 요청 파라미터(제목 · 아티스트 · 길이 · 번역 · alt) + 후보 표시/전환
  function buildLyricsQueryParams(cur, alt, translate) {
    var params = "title=" + encodeURIComponent(String((cur && cur.title) || "")) + "&artist=" + encodeURIComponent(String((cur && cur.uploader) || ""));
    var duration = Number(cur && cur.duration_seconds);
    if (isFinite(duration) && duration > 0) { params += "&duration=" + encodeURIComponent(String(Math.round(duration))); }
    // Bot UI 16.6: YouTube 영상 ID — 수동 자막(CC) 가사 소스를 먼저 확인하는 데 쓴다
    var videoId = String((cur && cur.video_id) || "");
    if (videoId) { params += "&video_id=" + encodeURIComponent(videoId); }
    // Bot UI 17.0: 두 단계 로딩 — ① 원문은 translate 없이(빠르게) ② 번역은 translate=true 로 따로
    var wantTranslate = (translate === undefined) ? lyricsTranslateOn : !!translate;
    if (wantTranslate) { params += "&translate=1"; }
    if (alt !== undefined && alt !== null && alt !== "" && Number(alt) > 0) { params += "&alt=" + encodeURIComponent(String(Math.round(Number(alt)))); }
    return params;
  }
  function lyricsSourceLabel(source) {
    var s = String(source || "").toLowerCase();
    if (s === "youtube-cc") { return "YouTube 자막"; }
    if (s === "netease") { return "NetEase"; }
    if (s === "qq") { return "QQ Music"; }
    if (s === "lrclib") { return "LRCLIB"; }
    return source ? String(source) : "가사";
  }
  function updateLyricsAltUi() {
    if (lyricsAltStatusEl) {
      var src = lyricsSourceLabel(lyrics.candidateSource);
      if (lyrics.candidateCount > 1) {
        lyricsAltStatusEl.textContent = "후보 " + (lyrics.candidateIndex + 1) + "/" + lyrics.candidateCount + " · " + src;
      } else if (lyrics.candidateCount === 1) {
        lyricsAltStatusEl.textContent = "후보 1/1 · " + src;
      } else {
        lyricsAltStatusEl.textContent = "후보 · " + src;
      }
    }
    if (lyricsAltNextBtn) {
      lyricsAltNextBtn.disabled = !lyrics.key || lyrics.loading || lyrics.candidateCount === 1;
      lyricsAltNextBtn.setAttribute("aria-label", lyrics.candidateCount > 1
        ? ("다음 가사 후보 (" + (((lyrics.candidateIndex + 1) % lyrics.candidateCount) + 1) + "/" + lyrics.candidateCount + ")")
        : "다음 가사 후보로 바꾸기");
    }
  }
  async function switchLyricsCandidate() {
    var cur = currentLyricsTrack();
    if (!cur || !cur.title) { return; }
    if (lyrics.loading) { return; }
    if (lyrics.candidateCount === 1) {
      showToast("다른 가사 후보가 없어요.", "ok");
      return;
    }
    var nextAlt = lyrics.candidateCount > 1
      ? ((lyrics.candidateIndex + 1) % lyrics.candidateCount)
      : (lyrics.candidateAlt + 1);
    lyrics.candidateAlt = nextAlt;
    lyrics.fetchSeq += 1;
    lyrics.translationSeq += 1;
    var seq = lyrics.fetchSeq;
    var key = lyrics.key;
    if (lyrics.controller && typeof lyrics.controller.abort === "function") {
      try { lyrics.controller.abort(); } catch (err) {}
    }
    lyrics.controller = null;
    if (lyrics.translationController && typeof lyrics.translationController.abort === "function") {
      try { lyrics.translationController.abort(); } catch (err) {}
    }
    lyrics.translationController = null;
    lyrics.loading = true;
    updateLyricsAltUi();
    // Bot UI 17.0: 후보도 두 단계 — 원문 후보를 먼저 받아 바로 띄우고 번역은 뒤이어 덧붙인다
    var outcome = await fetchLyricsJson(buildLyricsQueryParams(cur, nextAlt, false), null);
    if (seq !== lyrics.fetchSeq || key !== lyrics.key) { return; }
    lyrics.loading = false;
    var res = outcome.res, body = outcome.body;
    if (!res || !res.ok || !body || body.ok === false || !body.found) {
      updateLyricsAltUi();
      showToast(
        (!res || !res.ok || (body && body.ok === false))
          ? "다른 가사를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요."
          : "이 번호에는 다른 가사가 없어요.",
        "error"
      );
      return;
    }
    rememberLyricsResult(key + "|raw", body);
    applyLyricsResult(body, key);
    if (lyricsTranslateOn) {
      if (lyricsResultHasTranslation(body)) { rememberLyricsResult(key + "|tr|" + String(nextAlt), body); }
      else if (!lyrics.hasTranslation) { fetchLyricsTranslation(seq, key); }
    }
    showToast("가사 후보 " + (lyrics.candidateIndex + 1) + "/" + Math.max(1, lyrics.candidateCount) + " · " + lyricsSourceLabel(lyrics.candidateSource), "ok");
  }
  if (lyricsAltNextBtn) {
    lyricsAltNextBtn.addEventListener("click", function () { switchLyricsCandidate(); });
  }
  updateLyricsAltUi();
  // 팝오버 바깥을 톡 치면 닫힌다 (버튼 · 팝오버 안쪽 탭은 제외)
  document.addEventListener("click", function (ev) {
    if (!lyrics.bgPopOpen) { return; }
    var target = ev && ev.target;
    if (lyricsBgPop && target && lyricsBgPop.contains && lyricsBgPop.contains(target)) { return; }
    if (lyricsFsBgBtn && target && (target === lyricsFsBgBtn || (lyricsFsBgBtn.contains && lyricsFsBgBtn.contains(target)))) { return; }
    setLyricsBgPop(false);
  });
  if (navLyricsBtn) {
    navLyricsBtn.addEventListener("click", function () {
      if (suppressMtabClick) { return; }
      if (lyrics.fullscreen) { setLyricsFullscreen(false); return; }
      setLyricsFullscreen(true);
    });
  }
  // Bot UI 16.2: 가사 영역을 손가락 · 휠 · 포인터로 만지면 2.6초 유예 — 그동안은 자동 가운데 스크롤(smooth)이
  // 손가락 스크롤과 싸우지 않는다 (전체화면 가사 스크롤 끊김 21861.mp4 픽스). 인라인·전체화면 공용 컨테이너.
  function markLyricsUserScroll() {
    var now = Date.now();
    lyrics.userScrollUntil = now + LYRICS_USER_SCROLL_GRACE_MS;
    lyrics.lastUserScrollAt = now;
    lyrics.programmaticUntil = 0;
  }
  [lyricsListEl, lyricsPlainEl].forEach(function (box) {
    if (!box || !box.addEventListener) { return; }
    ["touchstart", "touchmove", "wheel", "pointerdown"].forEach(function (evt) {
      box.addEventListener(evt, markLyricsUserScroll, { passive: true });
    });
    box.addEventListener("scroll", function () {
      if (Date.now() < lyrics.programmaticUntil) { return; }
      lyrics.lastUserScrollAt = Date.now();
      lyrics.userScrollUntil = Date.now() + LYRICS_USER_SCROLL_GRACE_MS;
    }, { passive: true });
  });
  window.addEventListener("resize", function () {
    var cur = currentLyricsTrack();
    syncLyricsForTrack(cur);
    if (lyrics.open && lyrics.synced) { lyrics.activeIndex = -1; updateActiveLyric(true); }
  });
  (function initLyricsUi() {
    lyrics.open = false;
    lyrics.fullscreen = false;
    lyrics.userCollapsed = false;
    setLyricsBgPop(false);
    if (lyricsPanel) { lyricsPanel.hidden = true; lyricsPanel.classList.remove("is-fullscreen"); }
    if (lyricsBackdrop) { lyricsBackdrop.hidden = true; lyricsBackdrop.classList.remove("open"); }
    document.documentElement.removeAttribute("data-lyrics-fs");
    setLyricsBool(lyricsStatusEl, false);
    setLyricsBool(lyricsListEl, false);
    setLyricsBool(lyricsPlainEl, false);
    setLyricsBool(lyricsEmptyEl, false);
    setLyricsBool(lyricsBadgeEl, false);
    if (lyricsToggleBtn) { lyricsToggleBtn.setAttribute("aria-expanded", "false"); lyricsToggleBtn.disabled = true; }
    if (lyricsFullscreenBtn) {
      lyricsFullscreenBtn.setAttribute("aria-pressed", "false");
      lyricsFullscreenBtn.setAttribute("aria-label", "가사 전체화면");
      lyricsFullscreenBtn.textContent = "⛶ 전체화면";
    }
    if (navLyricsBtn) { navLyricsBtn.classList.remove("active"); navLyricsBtn.setAttribute("aria-pressed", "false"); }
  })();

  var queueClearEl = $("queue-clear");
  if (queueClearEl) {
    queueClearEl.addEventListener("click", function () {
      var guildId = currentGuildId();
      if (!guildId) { return; }
      sendAction({ action: "queue_clear", guild_id: guildId }, queueClearEl);
    });
  }
  // ----- 볼륨 실시간 페이더 (DJ 페이더처럼 드래그 중 반영) -----
  function setVolumeUi(value) {
    var num = Number(value);
    if (!isFinite(num)) { return; }
    num = Math.max(0, Math.min(100, Math.round(num)));
    state.volumeTarget = num;
    var slider = $("volume-slider");
    var sheetSlider = $("sheet-volume-slider");
    if (slider) { slider.value = String(num); }
    if (sheetSlider) { sheetSlider.value = String(num); }
    setText("volume-readout", num + "%");
    setText("sheet-volume-readout", num + "%");
    updateMuteIcon(num);
    if (num > 0) { state.lastVolume = num; }
  }
  function queueVolumeSend(level, finalRequest) {
    var num = Number(level);
    if (!isFinite(num)) { return; }
    state.volumePending = Math.max(0, Math.min(100, Math.round(num)));
    state.volumePendingFinal = !!finalRequest;
    if (!state.volumeInFlight) { flushVolumeSend(); }
  }
  async function flushVolumeSend() {
    if (state.volumeInFlight) { return; }
    if (state.volumePending === null) { return; }
    var guildId = currentGuildId();
    if (!guildId) { state.volumePending = null; state.volumePendingFinal = false; return; }
    var wsReady = wsIsOpen();
    var throttleMs = wsReady ? VOLUME_WS_THROTTLE_MS : VOLUME_LIVE_THROTTLE_MS;
    var wait = state.volumePendingFinal ? 0 : (throttleMs - (Date.now() - state.volumeLastSentAt));
    if (wait > 0) {
      if (!state.volumeTimer) {
        state.volumeTimer = setTimeout(function () {
          state.volumeTimer = null;
          flushVolumeSend();
        }, wait);
      }
      return;
    }
    if (state.volumeTimer) { clearTimeout(state.volumeTimer); state.volumeTimer = null; }
    var level = state.volumePending;
    var isFinal = !!state.volumePendingFinal && !state.volumeDragging;
    state.volumePending = null;
    state.volumePendingFinal = false;
    if (wsReady && sendVolumeOverWs(guildId, level, isFinal)) {
      // Bot UI 12.4: WebSocket 이 열려 있으면 HTTP POST 없이 즉시 보낸다.
      // 결과(volume_ack)와 상태 푸시도 WebSocket 으로 따라온다 (HTTP POST 는 자동 폴백).
      state.volumeLastSentAt = Date.now();
      state.volumeSeq += 1;
      state.volumeLockUntil = Math.max(state.volumeLockUntil, Date.now() + VOLUME_LOCK_MS);
      if (state.volumePending !== null) { flushVolumeSend(); }
      return;
    }
    var seq = ++state.volumeSeq;
    state.volumeLastSentAt = Date.now();
    state.volumeInFlight = true;
    state.volumeLockUntil = Math.max(state.volumeLockUntil, Date.now() + VOLUME_LOCK_MS);
    // 드래그 중간 틱은 quiet:true 로 보내 서버가 무거운 상태 스냅샷·디스코드 메시지
    // 수정을 기다리지 않고 state.volume·source.volume 만 즉시 바꾸게 한다
    var payload = { action: "volume", guild_id: guildId, level: level };
    if (!isFinal) { payload.quiet = true; }
    var res = null;
    var body = {};
    try {
      res = await fetch("/api/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      });
      try { body = await res.json(); } catch (err) { body = {}; }
    } catch (err) {
      res = null;
      body = {};
    }
    state.volumeInFlight = false;
    // 더 새로운 볼륨 요청이 없을 때만 이 응답을 화면에 반영한다(옛 응답 무시)
    var isLatest = (seq === state.volumeSeq) && state.volumePending === null;
    if (!res) {
      if (isLatest && !state.volumeDragging) {
        // 잠금은 0 으로 지우지 않는다 — 잠금 창이 끝나면 서버의 실제 볼륨으로 다시 맞춘다
        state.volumeLockUntil = Math.max(state.volumeLockUntil, Date.now() + VOLUME_CONFIRM_LOCK_MS);
        showToast("서버에 연결하지 못했어요.", "error");
      }
    } else if (!res.ok || body.ok === false) {
      if (seq === state.volumeSeq) {
        showToast(body.error || "볼륨을 바꾸지 못했어요.", "error");
        if (res.status === 401) { refreshStatus(true); }
      }
      if (isLatest && !state.volumeDragging) {
        state.volumeLockUntil = Math.max(state.volumeLockUntil, Date.now() + VOLUME_CONFIRM_LOCK_MS);
      }
    } else if (isLatest && !state.volumeDragging) {
      // 응답이 와도 잠금을 0 으로 지우지 않는다. 서버가 새 볼륨(target)을 확인해 줄 때까지
      // 최소 1.8초 더 잠가 두어, 늦게 도착한 quiet 응답·이전 폴링이 슬라이더를 옛 값으로 되돌리지 않게 한다.
      state.volumeLockUntil = Math.max(state.volumeLockUntil, Date.now() + VOLUME_CONFIRM_LOCK_MS);
      if (body.status && typeof body.status === "object") {
        appliedSeq = ++statusSeq;
        if (statusController && statusController.abort) {
          try { statusController.abort(); } catch (err) {}
        }
        statusController = null;
        applyStatus(body.status);
      }
      if (isFinal) { showToast(body.message || "완료했어요.", "ok"); }
    }
    if (state.volumePending !== null) { flushVolumeSend(); }
  }
  function commitVolume(value) {
    var num = Number(value);
    if (!isFinite(num)) { return; }
    num = Math.max(0, Math.min(100, Math.round(num)));
    state.volumeDragging = false;
    state.volumeTarget = num;
    state.volumeLockUntil = Date.now() + VOLUME_LOCK_MS;
    if (state.volumeTimer) { clearTimeout(state.volumeTimer); state.volumeTimer = null; }
    setVolumeUi(num);
    var guildId = currentGuildId();
    if (!guildId) { state.volumeLockUntil = 0; return; }
    // 포인터를 놓으면 대기 중인 스로틀을 취소하고 최종 값을 즉시 보낸다
    queueVolumeSend(num, true);
  }
  function bindVolumeSlider(slider) {
    if (!slider) { return; }
    var pointerMoved = false;
    // 포인터·터치가 슬라이더에 닿는 순간 바로 잠근다. 첫 input 이 오기 전에 도착한
    // 폴링이 옛 볼륨으로 슬라이더를 되돌리지 못하게 하기 위함(모바일 삼성 인터넷 포함)
    function beginVolumePointer() {
      pointerMoved = false;
      state.volumeDragging = true;
      state.volumeLockUntil = Date.now() + VOLUME_LOCK_MS;
    }
    function endVolumePointer() {
      if (state.volumeDragging && !pointerMoved) { state.volumeDragging = false; }
    }
    slider.addEventListener("pointerdown", beginVolumePointer);
    slider.addEventListener("touchstart", beginVolumePointer, { passive: true });
    slider.addEventListener("pointerup", endVolumePointer);
    slider.addEventListener("pointercancel", endVolumePointer);
    slider.addEventListener("touchend", endVolumePointer);
    slider.addEventListener("touchcancel", endVolumePointer);
    slider.addEventListener("input", function () {
      pointerMoved = true;
      state.volumeDragging = true;
      state.volumeLockUntil = Date.now() + VOLUME_LOCK_MS;
      var value = Number(slider.value);
      if (!isFinite(value)) { return; }
      value = Math.max(0, Math.min(100, Math.round(value)));
      state.volumeTarget = value;
      var other = slider.id === "volume-slider" ? $("sheet-volume-slider") : $("volume-slider");
      if (other) { other.value = String(value); }
      setText("volume-readout", value + "%");
      setText("sheet-volume-readout", value + "%");
      updateMuteIcon(value);
      if (value > 0) { state.lastVolume = value; }
      // 조용히(토스트 없이) ~80ms 마다 서버 볼륨을 실시간 반영한다
      queueVolumeSend(value, false);
    });
    slider.addEventListener("change", function () {
      commitVolume(slider.value);
    });
  }
  bindVolumeSlider($("volume-slider"));
  bindVolumeSlider($("sheet-volume-slider"));

  // ----- Bot UI 12.4: 실시간 WebSocket (/ws/control) — 볼륨 즉시 반영 + 상태 실시간 푸시 -----
  var controlWs = null;
  var wsReconnectAttempts = 0;
  var wsReconnectTimer = null;
  var wsSubscribedGuildId = "";
  var wsLastStatusAt = 0;
  var WS_ALIVE_POLL_MS = 12000;

  function wsIsOpen() {
    return !!(controlWs && controlWs.readyState === 1); // WebSocket.OPEN === 1
  }
  function controlWsUrl() {
    var scheme = (window.location.protocol === "https:") ? "wss://" : "ws://";
    return scheme + window.location.host + "/ws/control";
  }
  function sendControlWs(payload) {
    if (!wsIsOpen()) { return false; }
    try {
      controlWs.send(JSON.stringify(payload));
      return true;
    } catch (err) {
      return false;
    }
  }
  function subscribeControlWs(guildId) {
    var gid = String(guildId || "");
    if (!wsIsOpen()) { wsSubscribedGuildId = ""; return; }
    if (gid === wsSubscribedGuildId) { return; }
    wsSubscribedGuildId = gid;
    sendControlWs({ type: "subscribe", guild_id: gid || null });
  }
  function sendVolumeOverWs(guildId, level, isFinal) {
    if (!wsIsOpen()) { return false; }
    var payload = { type: "volume", guild_id: String(guildId), volume: level };
    if (isFinal) { payload.final = true; }
    return sendControlWs(payload);
  }
  function scheduleControlWsReconnect() {
    if (wsReconnectTimer) { return; }
    // 지수 백오프: 0.5s → 1s → 2s → 4s → 8s → 15s (최대 15초)
    var delay = Math.min(15000, 500 * Math.pow(2, Math.min(wsReconnectAttempts, 6)));
    wsReconnectAttempts += 1;
    wsReconnectTimer = setTimeout(function () {
      wsReconnectTimer = null;
      connectControlWs();
    }, delay);
  }
  function handleControlWsMessage(msg) {
    if (!msg || typeof msg !== "object") { return; }
    // Bot UI 16.3: 절전(data-idle="1") 중에는 웹소켓 푸시로도 DOM 을 다시 그리지 않는다 — 깨어날 때 한 번에 동기화
    if (isIdleSleeping()) { return; }
    if (msg.type === "status" && msg.status && typeof msg.status === "object") {
      var incomingGuild = String(msg.status.selected_guild_id || msg.guild_id || "");
      var activeGuild = currentGuildId();
      if (incomingGuild && activeGuild && incomingGuild !== activeGuild) { return; }
      wsLastStatusAt = Date.now();
      // 진행 중인 HTTP 폴링·액션 응답이 늦게 도착해 새 상태를 덮지 못하게 seq 를 앞지르게 한다
      appliedSeq = ++statusSeq;
      if (statusController && statusController.abort) {
        try { statusController.abort(); } catch (err) {}
        statusController = null;
      }
      applyStatus(msg.status);
      setSync("실시간 연결 · " + timeText() + " 갱신", false);
      return;
    }
    if (msg.type === "position" && msg.position_seconds !== undefined) {
      // Bot UI 17.4: 0.5초마다 오는 프레임 기준 재생 위치 — 가사·진행률을 바로 다시 맞춘다
      var posGuild = String(msg.guild_id || "");
      var curGuild = currentGuildId();
      if (posGuild && curGuild && posGuild !== curGuild) { return; }
      wsLastStatusAt = Date.now();
      applyPositionTick(msg);
      return;
    }
    if (msg.type === "volume_ack" || msg.type === "volume") {
      if (msg.guild_id && currentGuildId() && String(msg.guild_id) !== currentGuildId()) { return; }
      if (msg.type === "volume_ack" && msg.ok === false) {
        if (msg.error) { showToast(msg.error, "error"); }
        state.volumeLockUntil = Math.max(state.volumeLockUntil, Date.now() + VOLUME_CONFIRM_LOCK_MS);
        return;
      }
      var vol = Number(msg.volume);
      if (!isFinite(vol)) { return; }
      if (msg.type === "volume_ack") {
        // 내가 보낸 볼륨의 응답: target 과 같을 때만 잠금을 풀고 반영한다
        syncVolumeUi(vol);
        if (msg.final && msg.message) { showToast(msg.message, "ok"); }
      } else if (!state.volumeDragging && Date.now() >= state.volumeLockUntil) {
        // 다른 기기에서 바꾼 볼륨이 실시간으로 따라온다 (드래그·잠금 중에는 슬라이더를 빼앗지 않는다)
        state.volumeLockUntil = 0;
        state.volumeTarget = Math.round(vol);
        syncVolumeUi(vol);
      }
      return;
    }
    if (msg.type === "error" && msg.error) {
      showToast(msg.error, "error");
    }
  }
  function connectControlWs() {
    if (typeof WebSocket === "undefined") { return; }
    if (controlWs && (controlWs.readyState === 0 || controlWs.readyState === 1)) { return; }
    var socket = null;
    try { socket = new WebSocket(controlWsUrl()); } catch (err) { scheduleControlWsReconnect(); return; }
    controlWs = socket;
    wsSubscribedGuildId = "";
    socket.onopen = function () {
      if (socket !== controlWs) { return; }
      wsReconnectAttempts = 0;
      var gid = currentGuildId();
      if (gid) { subscribeControlWs(gid); }
      if (state.volumePending !== null) { flushVolumeSend(); }
      refreshStatus(true);
    };
    socket.onmessage = function (ev) {
      if (socket !== controlWs) { return; }
      var msg = null;
      try { msg = JSON.parse(ev.data); } catch (err) { return; }
      handleControlWsMessage(msg);
    };
    socket.onclose = function () {
      if (socket !== controlWs) { return; }
      controlWs = null;
      wsSubscribedGuildId = "";
      scheduleControlWsReconnect();
      // WebSocket 이 끊기면 1.5초 HTTP 폴링이 자동으로 다시 살아난다
      refreshStatus(true);
    };
    socket.onerror = function () {
      if (socket !== controlWs) { return; }
      try { socket.close(); } catch (err) {}
    };
  }
  connectControlWs();

  function toggleMute(btn) {
    var guildId = currentGuildId();
    if (!guildId) { return; }
    var slider = $("volume-slider") || $("sheet-volume-slider");
    var current = slider ? Number(slider.value) : 100;
    var target = current > 0 ? 0 : (state.lastVolume > 0 ? state.lastVolume : 100);
    commitVolume(target);
  }
  ["mute-btn", "sheet-mute-btn"].forEach(function (id) {
    var btn = $(id);
    if (btn) { btn.addEventListener("click", function () { toggleMute(btn); }); }
  });

  // ----- 모바일 Now Playing 시트 -----
  var nowSheet = $("now-sheet");
  var sheetBackdrop = $("sheet-backdrop");
  function openSheet() {
    if (!nowSheet) { return; }
    nowSheet.classList.add("open");
    nowSheet.setAttribute("aria-hidden", "false");
    if (sheetBackdrop) { sheetBackdrop.classList.add("open"); }
  }
  function closeSheet() {
    if (!nowSheet) { return; }
    nowSheet.classList.remove("open");
    nowSheet.setAttribute("aria-hidden", "true");
    if (sheetBackdrop) { sheetBackdrop.classList.remove("open"); }
  }
  var miniPlayer = $("mini-player");
  if (miniPlayer) {
    miniPlayer.addEventListener("click", openSheet);
    miniPlayer.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); openSheet(); }
    });
  }
  // ----- 스크롤에 따라 모바일 미니플레이어가 하단 탭 바 속으로 빨려 들어간다 -----
  var miniHidden = false;
  var lastScrollY = window.scrollY || document.documentElement.scrollTop || 0;
  var scrollTickPending = false;
  var MINI_HIDE_DELTA = 8;
  var MINI_TOP_ZONE = 40;
  function setMiniHidden(hidden) {
    if (!miniPlayer || miniHidden === hidden) { return; }
    miniHidden = hidden;
    miniPlayer.classList.toggle("is-hidden", hidden);
    miniPlayer.setAttribute("aria-hidden", hidden ? "true" : "false");
  }
  function applyScrollFrame() {
    scrollTickPending = false;
    // Bot UI 13.3: 모바일(≤640px) 미니플레이어 자동 숨김 전용 — 데스크톱·폴더블(>640px)은 DOM·스타일을 건드리지 않는다
    if (window.innerWidth > 640) { return; }
    var y = window.scrollY || document.documentElement.scrollTop || 0;
    var delta = y - lastScrollY;
    lastScrollY = y;
    if (nowSheet && nowSheet.classList.contains("open")) { return; }
    if (y <= MINI_TOP_ZONE) { setMiniHidden(false); return; }
    if (delta > MINI_HIDE_DELTA) { setMiniHidden(true); }
    else if (delta < -MINI_HIDE_DELTA) { setMiniHidden(false); }
  }
  function handleWindowScroll() {
    if (!miniPlayer || scrollTickPending) { return; }
    // Bot UI 13.3: 데스크톱·폴더블(>640px)에서는 rAF 예약조차 하지 않고 즉시 반환 (스크롤 리스너 비용 0)
    if (window.innerWidth > 640) { return; }
    scrollTickPending = true;
    window.requestAnimationFrame(applyScrollFrame);
  }
  window.addEventListener("scroll", handleWindowScroll, { passive: true });

  // ----- Bot UI 13.5: 모바일 전용 검색 플로팅 버튼 · 전체 화면 검색 오버레이 (≤ 640px) -----
  //   상단 `<` 뒤로가기 · 가운데 최근 검색(localStorage 최대 8개)/youtubei 실시간 결과 ·
  //   하단 `검색` 입력 알약(visualViewport 키보드 높이만큼 위로 뜸). Esc · 브라우저 뒤로가기 지원
  var mobileSearchFab = $("mobile-search-fab");
  var mobileSearchOverlay = $("mobile-search-overlay");
  var mobileSearchBack = $("mobile-search-back");
  var mobileSearchClear = $("mobile-search-clear");
  var mobileSearchForm = $("mobile-search-form");
  var mobileSearchInput = $("mobile-search-input");
  var mobileSearchRecentBox = $("mobile-search-recent");
  var mobileSearchRecentTitle = $("mobile-search-recent-title");
  var mobileSearchRecentList = $("mobile-search-recent-list");
  var mobileSearchEmpty = $("mobile-search-empty");
  var mobileSearchResultsWrap = $("mobile-search-results-wrap");
  var mobileSearchResults = $("mobile-search-results");
  var mobileSearchLiveStatus = $("mobile-search-live-status");
  var MOBILE_SEARCH_RECENT_KEY = "botui_recent_searches";
  var MAX_RECENT_SEARCHES = 8;
  var MOBILE_SEARCH_DEBOUNCE_MS = 250;
  var mobileSearchDebounceTimer = null;
  var mobileSearchAbortController = null;
  var mobileSearchSeq = 0;
  var mobileSearchBusy = false;
  var mobileSearchComposing = false;
  var mobileSearchLastQuery = "";
  var mobileSearchHistoryPushed = false;
  var mobileSearchKbRaf = null;

  function isMobileSearchOpen() {
    return !!(mobileSearchOverlay && mobileSearchOverlay.classList.contains("open"));
  }
  function loadRecentSearches() {
    var raw = readStored(MOBILE_SEARCH_RECENT_KEY);
    if (!raw) { return []; }
    try {
      var parsed = JSON.parse(raw);
      if (!Array.isArray(parsed)) { return []; }
      var out = [];
      for (var i = 0; i < parsed.length && out.length < MAX_RECENT_SEARCHES; i++) {
        var term = String(parsed[i] || "").trim();
        if (term && out.indexOf(term) === -1) { out.push(term); }
      }
      return out;
    } catch (err) { return []; }
  }
  function saveRecentSearches(list) {
    try {
      window.localStorage.setItem(MOBILE_SEARCH_RECENT_KEY, JSON.stringify(list.slice(0, MAX_RECENT_SEARCHES)));
    } catch (err) {}
  }
  function removeRecentSearch(term) {
    var list = loadRecentSearches();
    var next = [];
    for (var i = 0; i < list.length; i++) {
      if (list[i] !== term) { next.push(list[i]); }
    }
    saveRecentSearches(next);
    renderRecentSearches(next);
  }
  function rememberRecentSearch(term) {
    var value = String(term || "").trim();
    if (!value) { return; }
    var list = loadRecentSearches();
    var next = [value];
    for (var i = 0; i < list.length; i++) {
      if (list[i] !== value) { next.push(list[i]); }
    }
    next = next.slice(0, MAX_RECENT_SEARCHES);
    saveRecentSearches(next);
    renderRecentSearches(next);
  }
  function renderRecentSearches(list) {
    if (!mobileSearchRecentList || !mobileSearchEmpty) { return; }
    var items = list || loadRecentSearches();
    mobileSearchRecentList.replaceChildren();
    if (mobileSearchRecentTitle) { mobileSearchRecentTitle.hidden = !items.length; }
    mobileSearchEmpty.hidden = !!items.length;
    if (mobileSearchRecentBox) { mobileSearchRecentBox.classList.toggle("is-empty", !items.length); }
    items.forEach(function (term) {
      var row = document.createElement("div");
      row.className = "msearch-recent-row";
      var hit = document.createElement("button");
      hit.type = "button";
      hit.className = "msearch-recent-hit";
      var clock = document.createElement("span");
      clock.setAttribute("aria-hidden", "true");
      clock.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';
      hit.appendChild(clock);
      var label = document.createElement("span");
      label.className = "msearch-recent-term";
      label.textContent = term;
      hit.appendChild(label);
      hit.addEventListener("click", function () {
        if (mobileSearchInput) { mobileSearchInput.value = term; }
        updateMobileSearchClear();
        runMobileSearch(true, term);
      });
      row.appendChild(hit);
      var del = document.createElement("button");
      del.type = "button";
      del.className = "msearch-recent-del";
      del.setAttribute("aria-label", "최근 검색에서 삭제");
      del.textContent = "✕";
      del.addEventListener("click", function (ev) {
        ev.stopPropagation();
        removeRecentSearch(term);
      });
      row.appendChild(del);
      mobileSearchRecentList.appendChild(row);
    });
  }
  function setMobileSearchBusy(busy) {
    mobileSearchBusy = !!busy;
    if (mobileSearchLiveStatus) { mobileSearchLiveStatus.hidden = !mobileSearchBusy; }
    if (mobileSearchResults) { mobileSearchResults.classList.toggle("is-loading", mobileSearchBusy); }
  }
  function showMobileSearchRecent() {
    if (mobileSearchResultsWrap) { mobileSearchResultsWrap.hidden = true; }
    if (mobileSearchRecentBox) { mobileSearchRecentBox.hidden = false; }
  }
  function showMobileSearchResults() {
    if (mobileSearchRecentBox) { mobileSearchRecentBox.hidden = true; }
    if (mobileSearchResultsWrap) { mobileSearchResultsWrap.hidden = false; }
  }
  function updateMobileSearchClear() {
    if (mobileSearchClear && mobileSearchInput) {
      mobileSearchClear.hidden = !mobileSearchInput.value.trim();
    }
  }
  function resetMobileSearchRequest() {
    if (mobileSearchDebounceTimer) { clearTimeout(mobileSearchDebounceTimer); mobileSearchDebounceTimer = null; }
    if (mobileSearchAbortController) {
      try { mobileSearchAbortController.abort(); } catch (err) {}
      mobileSearchAbortController = null;
    }
    mobileSearchSeq += 1;
    mobileSearchLastQuery = "";
    setMobileSearchBusy(false);
  }
  function syncMobileSearchAddButtons() {
    if (!mobileSearchResults || !isMobileSearchOpen()) { return; }
    var blocked = isAddBlockedByVoice();
    var buttons = mobileSearchResults.querySelectorAll(".btn-add");
    for (var i = 0; i < buttons.length; i++) {
      var btn = buttons[i];
      if (blocked) {
        if (!btn.classList.contains("is-blocked")) {
          btn.classList.add("is-blocked");
          btn.setAttribute("aria-disabled", "true");
          btn.title = "먼저 음성 채널에 들어가 주세요!";
        }
      } else if (btn.classList.contains("is-blocked")) {
        btn.classList.remove("is-blocked");
        btn.removeAttribute("aria-disabled");
        btn.removeAttribute("title");
      }
    }
  }
  function syncAllSearchAddButtons() {
    syncSearchAddButtons();
    syncMobileSearchAddButtons();
  }
  function renderMobileSearchResults(results) {
    if (!mobileSearchResults) { return; }
    mobileSearchResults.replaceChildren();
    if (!results.length) {
      var empty = document.createElement("p");
      empty.className = "empty";
      empty.textContent = "검색 결과가 없어요. 다른 검색어로 시도해 보세요.";
      mobileSearchResults.appendChild(empty);
    } else {
      var term = mobileSearchInput ? mobileSearchInput.value.trim() : "";
      results.forEach(function (item, idx) {
        mobileSearchResults.appendChild(buildSearchResultRow(item, idx, term));
      });
    }
    syncMobileSearchAddButtons();
  }
  function updateMobileSearchKeyboard() {
    mobileSearchKbRaf = null;
    var vv = window.visualViewport;
    var kb = 0;
    if (vv && (vv.scale || 1) <= 1.05) {
      var layoutH = window.innerHeight || document.documentElement.clientHeight || 0;
      kb = Math.max(0, Math.round(layoutH - vv.height - (vv.offsetTop || 0)));
    }
    document.documentElement.style.setProperty("--msearch-kb", kb + "px");
  }
  function scheduleMobileSearchKeyboard() {
    if (mobileSearchKbRaf !== null) { return; }
    mobileSearchKbRaf = window.requestAnimationFrame(updateMobileSearchKeyboard);
  }
  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", scheduleMobileSearchKeyboard);
    window.visualViewport.addEventListener("scroll", scheduleMobileSearchKeyboard);
  }
  function openMobileSearch() {
    if (!mobileSearchOverlay || isMobileSearchOpen()) { return; }
    if (window.innerWidth > 640) { return; }
    if (nowSheet && nowSheet.classList.contains("open")) { closeSheet(); }
    mobileSearchOverlay.classList.add("open");
    mobileSearchOverlay.setAttribute("aria-hidden", "false");
    document.documentElement.setAttribute("data-msearch", "1");
    updateMobileSearchClear();
    renderRecentSearches();
    showMobileSearchRecent();
    if (window.history && typeof window.history.pushState === "function" && !mobileSearchHistoryPushed) {
      try {
        window.history.pushState({ botuiMobileSearch: true }, "");
        mobileSearchHistoryPushed = true;
      } catch (err) {}
    }
    updateMobileSearchKeyboard();
    if (mobileSearchInput) {
      // 키보드가 바로 올라오도록 여는 탭 처리 안에서 즉시 포커스한다
      try { mobileSearchInput.focus({ preventScroll: true }); } catch (err) { mobileSearchInput.focus(); }
    }
  }
  function closeMobileSearch(fromPopState) {
    if (!mobileSearchOverlay) { return; }
    resetMobileSearchRequest();
    mobileSearchOverlay.classList.remove("open");
    mobileSearchOverlay.setAttribute("aria-hidden", "true");
    document.documentElement.removeAttribute("data-msearch");
    document.documentElement.style.setProperty("--msearch-kb", "0px");
    if (mobileSearchInput) {
      mobileSearchInput.value = "";
      mobileSearchInput.blur();
    }
    if (mobileSearchResults) { mobileSearchResults.replaceChildren(); }
    if (mobileSearchResultsWrap) { mobileSearchResultsWrap.hidden = true; }
    if (mobileSearchRecentBox) { mobileSearchRecentBox.hidden = false; }
    updateMobileSearchClear();
    if (!fromPopState && mobileSearchHistoryPushed && window.history) {
      mobileSearchHistoryPushed = false;
      if (typeof window.history.back === "function") {
        try { window.history.back(); } catch (err) {}
      }
    } else if (fromPopState) {
      mobileSearchHistoryPushed = false;
    }
  }
  async function runMobileSearch(immediate, forcedQuery) {
    if (mobileSearchDebounceTimer) { clearTimeout(mobileSearchDebounceTimer); mobileSearchDebounceTimer = null; }
    var rawQuery = forcedQuery !== undefined ? forcedQuery : (mobileSearchInput ? mobileSearchInput.value : "");
    var q = String(rawQuery || "").trim();
    if (!q) {
      resetMobileSearchRequest();
      if (mobileSearchResults) { mobileSearchResults.replaceChildren(); }
      showMobileSearchRecent();
      renderRecentSearches();
      return;
    }
    if (!immediate && looksLikeUrl(q)) {
      resetMobileSearchRequest();
      if (mobileSearchResults) { mobileSearchResults.replaceChildren(); }
      showMobileSearchRecent();
      return;
    }
    if (mobileSearchAbortController) {
      try { mobileSearchAbortController.abort(); } catch (err) {}
      mobileSearchAbortController = null;
    }
    var controller = (typeof AbortController !== "undefined") ? new AbortController() : null;
    mobileSearchAbortController = controller;
    var seq = ++mobileSearchSeq;
    mobileSearchLastQuery = q;
    setMobileSearchBusy(true);
    showMobileSearchResults();
    if (mobileSearchResults && !mobileSearchResults.children.length) {
      var waiting = document.createElement("p");
      waiting.className = "empty";
      waiting.textContent = "검색 중…";
      mobileSearchResults.replaceChildren(waiting);
    }
    try {
      var searchUrl = "/api/search?q=" + encodeURIComponent(q) + (immediate ? "" : "&live=1");
      var res = await fetch(searchUrl, {
        credentials: "same-origin",
        headers: { "Accept": "application/json" },
        signal: controller ? controller.signal : undefined
      });
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (seq !== mobileSearchSeq) { return; }
      if (!res.ok || body.ok === false) {
        if (immediate) { showToast(body.error || "검색하지 못했어요.", "error"); }
        return;
      }
      renderMobileSearchResults(body.results || []);
      if (immediate) { rememberRecentSearch(q); }
    } catch (err) {
      if (err && err.name === "AbortError") { return; }
      if (seq !== mobileSearchSeq) { return; }
      showToast("서버에 연결하지 못했어요.", "error");
    } finally {
      if (seq === mobileSearchSeq) {
        setMobileSearchBusy(false);
        mobileSearchAbortController = null;
      }
    }
  }
  function scheduleMobileLiveSearch() {
    if (mobileSearchDebounceTimer) { clearTimeout(mobileSearchDebounceTimer); mobileSearchDebounceTimer = null; }
    var q = mobileSearchInput ? mobileSearchInput.value.trim() : "";
    if (!q || looksLikeUrl(q)) {
      resetMobileSearchRequest();
      if (mobileSearchResults) { mobileSearchResults.replaceChildren(); }
      showMobileSearchRecent();
      renderRecentSearches();
      return;
    }
    if (q === mobileSearchLastQuery && (mobileSearchBusy || (mobileSearchResultsWrap && !mobileSearchResultsWrap.hidden))) { return; }
    mobileSearchDebounceTimer = setTimeout(function () {
      mobileSearchDebounceTimer = null;
      runMobileSearch(false);
    }, MOBILE_SEARCH_DEBOUNCE_MS);
  }
  if (mobileSearchFab) { mobileSearchFab.addEventListener("click", openMobileSearch); }
  if (mobileSearchBack) { mobileSearchBack.addEventListener("click", function () { closeMobileSearch(false); }); }
  if (mobileSearchClear) {
    mobileSearchClear.addEventListener("click", function () {
      if (mobileSearchInput) { mobileSearchInput.value = ""; }
      updateMobileSearchClear();
      resetMobileSearchRequest();
      if (mobileSearchResults) { mobileSearchResults.replaceChildren(); }
      showMobileSearchRecent();
      renderRecentSearches();
      if (mobileSearchInput) { mobileSearchInput.focus(); }
    });
  }
  if (mobileSearchForm) {
    mobileSearchForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      if (mobileSearchComposing) { return; }
      updateMobileSearchClear();
      runMobileSearch(true);
    });
  }
  if (mobileSearchInput) {
    mobileSearchInput.addEventListener("compositionstart", function () { mobileSearchComposing = true; });
    mobileSearchInput.addEventListener("compositionend", function () {
      mobileSearchComposing = false;
      updateMobileSearchClear();
      scheduleMobileLiveSearch();
    });
    mobileSearchInput.addEventListener("input", function (ev) {
      updateMobileSearchClear();
      if (mobileSearchComposing || (ev && ev.isComposing)) { return; }
      scheduleMobileLiveSearch();
    });
  }
  window.addEventListener("popstate", function () {
    if (isMobileSearchOpen()) { closeMobileSearch(true); return; }
    mobileSearchHistoryPushed = false;
  });
  window.addEventListener("resize", function () {
    if (isMobileSearchOpen() && window.innerWidth > 640) { closeMobileSearch(false); }
  });

  // ----- 재생 곡 앨범 아트 앰비언트 블러 배경 (Bot UI 13.4: 블러 강도 적응형 캔버스 + Blob object URL) -----
  // Bot UI 14.1: 앰비언트 상태 변수(ambientActive · ambientBlurCache · ambientBlurOrder · 티어 상수 등)는
  // 부트 중 revokeAllAmbientBlobs() 가 불려도 undefined 가 아니도록 테마 섹션 앞(위쪽)에서 먼저 초기화한다.
  // Bot UI 13.4: blob: URL 회수 — 캐시·화면 레이어·대기 중인 미리보기가 더는 안 쓰면 즉시 revokeObjectURL
  function safeRevokeObjectURL(url) {
    if (typeof url !== "string" || url.indexOf("blob:") !== 0) { return; }
    try { URL.revokeObjectURL(url); } catch (err) {}
  }
  function isAmbientUrlInUse(url) {
    if (!url) { return false; }
    if (ambientLayerUrls.a === url || ambientLayerUrls.b === url) { return true; }
    if (ambientPendingPreview && ambientPendingPreview.url === url) { return true; }
    for (var key in ambientBlurCache) {
      if (Object.prototype.hasOwnProperty.call(ambientBlurCache, key) && ambientBlurCache[key] === url) { return true; }
    }
    return false;
  }
  function tryRevokeAmbientUrl(url) {
    if (typeof url !== "string" || url.indexOf("blob:") !== 0) { return; }
    if (isAmbientUrlInUse(url)) { return; }
    safeRevokeObjectURL(url);
  }
  // Bot UI 13.1: 캐시는 최대 3개로 제한(LRU) — 밀려난 항목이 blob: URL 이면 즉시 회수한다
  function cachePut(store, order, key, value) {
    if (!Object.prototype.hasOwnProperty.call(store, key)) { order.push(key); }
    var prevValue = store[key];
    store[key] = value;
    if (prevValue !== undefined && prevValue !== value) { tryRevokeAmbientUrl(prevValue); }
    while (order.length > AMBIENT_CACHE_LIMIT) {
      var old = order.shift();
      if (old !== key) {
        var oldValue = store[old];
        delete store[old];
        tryRevokeAmbientUrl(oldValue);
      }
    }
  }
  function cacheGet(store, order, key) {
    if (!Object.prototype.hasOwnProperty.call(store, key)) { return null; }
    var idx = order.indexOf(key);
    if (idx >= 0) { order.splice(idx, 1); order.push(key); }
    return store[key];
  }
  // Bot UI 13.0: YouTube 썸네일(i.ytimg.com/vi/{ID}/…)은 320~480px 라 1920 배경에 늘리면 뭉개진다.
  // maxresdefault.jpg(1280×720) → sddefault.jpg(640×480) → 원본 순으로 Image() 로 미리 확인해서
  // 실제로 로드되고 naturalWidth > 120 인 것만 쓴다 (회색 404 플레이스홀더 방지).
  function youtubeVideoIdFromThumb(url) {
    var m = /^https?:\\/\\/i\\.ytimg\\.com\\/vi\\/([A-Za-z0-9_-]{6,})\\/[^/?#]+/i.exec(String(url || ""));
    return m ? m[1] : "";
  }
  // Bot UI 16.6: YouTube/Google 썸네일은 same-origin 프록시(/api/thumb)를 거쳐 캔버스에 그린다.
  //   i.ytimg.com 이 CORS 를 막거나 캔버스가 오염(tainted)돼 블러·밝기 측정이 조용히 실패하던 문제 픽스 —
  //   프록시가 실패하면 원래 외부 주소로 그대로 폴백한다.
  var THUMB_PROXY_HOSTS = {
    "i.ytimg.com": 1, "img.youtube.com": 1, "i9.ytimg.com": 1,
    "lh3.googleusercontent.com": 1, "yt3.ggpht.com": 1
  };
  function isThumbProxyAllowedUrl(url) {
    var m = /^https:\\/\\/([a-z0-9.-]+)(?::443)?(?:[\\/?#]|$)/i.exec(String(url || ""));
    if (!m) { return false; }
    return Object.prototype.hasOwnProperty.call(THUMB_PROXY_HOSTS, m[1].toLowerCase());
  }
  function thumbProxyUrl(url) {
    return "/api/thumb?url=" + encodeURIComponent(String(url || ""));
  }
  function thumbProxySources(url) {
    var list = [];
    var raw = String(url || "");
    if (isThumbProxyAllowedUrl(raw)) { list.push(thumbProxyUrl(raw)); }
    if (raw && list.indexOf(raw) < 0) { list.push(raw); }
    return list;
  }
  function probeAmbientImage(url, onOk, onFail) {
    var img = new Image();
    var done = false;
    var timer = setTimeout(function () { if (done) { return; } done = true; onFail(); }, 4500);
    img.onload = function () {
      if (done) { return; }
      done = true;
      clearTimeout(timer);
      if (img.naturalWidth > 120) { onOk(url); } else { onFail(); }
    };
    img.onerror = function () { if (done) { return; } done = true; clearTimeout(timer); onFail(); };
    img.src = url;
  }
  function resolveAmbientThumb(url, cb) {
    var videoId = youtubeVideoIdFromThumb(url);
    if (!videoId) { cb(url); return; }
    var cachedHd = cacheGet(ytHdCache, ytHdOrder, videoId);
    if (cachedHd) { cb(cachedHd); return; }
    var maxUrl = "https:" + "//i.ytimg.com/vi/" + videoId + "/maxresdefault.jpg";
    var sdUrl = "https:" + "//i.ytimg.com/vi/" + videoId + "/sddefault.jpg";
    probeAmbientImage(maxUrl, function (okUrl) {
      cachePut(ytHdCache, ytHdOrder, videoId, okUrl);
      cb(okUrl);
    }, function () {
      probeAmbientImage(sdUrl, function (okUrl) {
        cachePut(ytHdCache, ytHdOrder, videoId, okUrl);
        cb(okUrl);
      }, function () {
        cachePut(ytHdCache, ytHdOrder, videoId, url);
        cb(url);
      });
    });
  }
  // Bot UI 13.4: 현재 블러 강도(%) — --ambient-blur 는 같은 숫자의 px 로 저장돼 있다 (42% → 42px)
  function ambientBlurPercent() {
    var raw = document.documentElement.style.getPropertyValue("--ambient-blur");
    var pct = parseFloat(raw);
    if (!isFinite(pct)) { pct = AMBIENT_DEFAULT_BLUR; }
    return Math.max(0, Math.min(100, pct));
  }
  // Bot UI 13.4/14.1: 블러 강도에 맞는 프리블러 캔버스 티어 (0%는 null → 캔버스 생략, HD 원본 직행)
  // Bot UI 14.1: 10% 이상에서 640×360 초과 캔버스 금지 — 960×540(CRISP) 은 1~9% 에서만 (Intel Arc 99% 스파이크 방지)
  function ambientTierFor(pct) {
    if (pct <= 0) { return null; }
    if (pct < 10) { return AMBIENT_TIER_CRISP; }
    if (pct < 25) { return AMBIENT_TIER_MID; }
    return AMBIENT_TIER_BOKEH;
  }
  // Bot UI 13.4: 슬라이더 % → 해당 티어 캔버스의 블러 반지름(px)
  function ambientBlurPx(pct, tier) {
    return Math.max(0, Math.min(AMBIENT_MAX_BLUR_PX, pct * tier.blurScale));
  }
  // Bot UI 13.4: 앰비언트 blob: URL·캐시·미리보기·레이어 배경을 전부 비우고 회수 (beforeunload)
  function revokeAllAmbientBlobs() {
    // Bot UI 14.1: 부트 순서 방어 — 상태가 아직 없으면 조용히 건너뛴다
    if (!ambientBlurCache || !ambientBlurOrder || !ambientLayerUrls) { return; }
    if (ambientSettleTimer) { clearTimeout(ambientSettleTimer); ambientSettleTimer = null; }
    if (ambientPendingPreview) { safeRevokeObjectURL(ambientPendingPreview.url); ambientPendingPreview = null; }
    for (var key in ambientBlurCache) {
      if (Object.prototype.hasOwnProperty.call(ambientBlurCache, key)) {
        safeRevokeObjectURL(ambientBlurCache[key]);
        delete ambientBlurCache[key];
      }
    }
    ambientBlurOrder.length = 0;
    safeRevokeObjectURL(ambientLayerUrls.a);
    safeRevokeObjectURL(ambientLayerUrls.b);
    ambientLayerUrls.a = "";
    ambientLayerUrls.b = "";
    ambientPaintedKey = "";
    ambientRenderKey = "";
    var layerA = $("ambient-a");
    var layerB = $("ambient-b");
    var bg = $("ambient-bg");
    if (bg) { bg.classList.remove("has-fallback"); }
    if (layerA) { layerA.style.backgroundImage = ""; layerA.classList.remove("is-fading", "is-fallback"); }
    if (layerB) { layerB.style.backgroundImage = ""; layerB.classList.remove("is-fading", "is-fallback"); }
    // Bot UI 15.1: 전체화면 가사 전용 프리블러 블롭도 함께 회수한다 (beforeunload)
    if (typeof dropLyricsFsBackdrop === "function") { dropLyricsFsBackdrop(); }
  }
  // Bot UI 16.7: 새로 구운 blob: 비트맵이 실제로 디코드(load)된 뒤에만 레이어를 바꾼다 —
  //   슬라이더를 끄는 동안 이전 배경이 잠깐 검게 비는 깜빡임을 막고, 깨진 이미지는 바꾸지 않는다.
  function confirmAmbientImageDecoded(url, cb) {
    if (!url) { cb(false); return; }
    if (typeof Image !== "function") { cb(true); return; }
    var img = null;
    var settled = false;
    var timer = null;
    function done(ok) {
      if (settled) { return; }
      settled = true;
      if (timer) { clearTimeout(timer); }
      cb(!!ok);
    }
    try { img = new Image(); } catch (err) { cb(true); return; }
    timer = setTimeout(function () { done(true); }, 2000);
    img.onload = function () {
      if (img && typeof img.decode === "function") {
        try {
          var promise = img.decode();
          if (promise && typeof promise.then === "function") {
            promise.then(function () { done(true); }, function () { done(true); });
            return;
          }
        } catch (err) {}
      }
      done(true);
    };
    img.onerror = function () { done(false); };
    try { img.src = url; } catch (err) { done(false); }
  }
  // Bot UI 16.8: WebP 인코딩 지원 감지 — 한 번만 확인해 기억한다. Chromium·삼성 인터넷은 WebP 로 구워
  //   그라데이션 색띠가 없고, 미지원 브라우저는 JPEG 0.92 로 깔끔하게 폴백한다.
  function ambientImageMime() {
    if (AMBIENT_WEBP_SUPPORTED === null) {
      try {
        var probe = document.createElement("canvas");
        probe.width = 1;
        probe.height = 1;
        var test = (typeof probe.toDataURL === "function") ? probe.toDataURL("image/webp", 0.9) : "";
        AMBIENT_WEBP_SUPPORTED = (typeof test === "string" && test.indexOf("data:image/webp") === 0);
      } catch (err) {
        AMBIENT_WEBP_SUPPORTED = false;
      }
    }
    return AMBIENT_WEBP_SUPPORTED ? "image/webp" : "image/jpeg";
  }
  // Bot UI 16.8: 2패스 실키 블러 — 각 패스가 blurPx/√2 라 두 번 합치면 같은 강도이면서 그라데이션이
  //   한층 매끄럽다. 1패스는 캔버스보다 blurPx*2 만큼 넓은 임시 캔버스에 굽고(가장자리 클램핑),
  //   2패스가 최종 캔버스에 그대로 그려 가장자리가 투명으로 번지며 어둡게 뭉개지는 것을 막는다.
  function ambientPassRadius(blurPx) {
    return blurPx / Math.sqrt(AMBIENT_BLUR_PASSES);
  }
  function drawAmbientBlurred(canvas, ctx, img, cw, ch, blurPx) {
    var sw = img.naturalWidth || img.width || cw;
    var sh = img.naturalHeight || img.height || ch;
    var sat = " saturate(" + AMBIENT_SATURATE + ")";
    var radius = ambientPassRadius(blurPx);
    var pad = Math.ceil(blurPx * 2) + 2;
    var tmp = document.createElement("canvas");
    tmp.width = cw + pad * 2;
    tmp.height = ch + pad * 2;
    var tctx = null;
    try { tctx = tmp.getContext("2d"); } catch (err) { tctx = null; }
    if (tctx && typeof tctx.filter === "string") {
      var scaleT = Math.max(tmp.width / sw, tmp.height / sh);
      var tw = sw * scaleT;
      var th = sh * scaleT;
      tctx.filter = "blur(" + radius.toFixed(2) + "px)";
      tctx.drawImage(img, (tmp.width - tw) / 2, (tmp.height - th) / 2, tw, th);
      tctx.filter = "none";
      ctx.filter = "blur(" + radius.toFixed(2) + "px)" + sat;
      ctx.drawImage(tmp, -pad, -pad, tmp.width, tmp.height);
      ctx.filter = "none";
      try { tmp.width = 0; tmp.height = 0; } catch (err) {}
      return;
    }
    // 임시 캔버스를 못 쓰는 환경 — 가장자리 여유를 둔 단일 패스로 폴백
    try { tmp.width = 0; tmp.height = 0; } catch (err) {}
    var scale = Math.max((cw + pad * 2) / sw, (ch + pad * 2) / sh);
    var dw = sw * scale;
    var dh = sh * scale;
    if (blurPx > 0) { ctx.filter = "blur(" + blurPx.toFixed(2) + "px)" + sat; }
    else { ctx.filter = "saturate(" + AMBIENT_SATURATE + ")"; }
    ctx.drawImage(img, (cw - dw) / 2, (ch - dh) / 2, dw, dh);
    ctx.filter = "none";
  }
  // Bot UI 16.8: 캔버스를 WebP 우선으로 굽고(미지원이면 JPEG 0.92) blob: URL 로 돌려준다.
  //   toBlob 이 없는 구형 브라우저만 JPEG data: URL 폴백. 오염(tainted) 캔버스는 예외를 잡아 null.
  function encodeAmbientBitmap(canvas, tier, cb) {
    var settled = false;
    function done(url) {
      if (settled) { return; }
      settled = true;
      cb(url || null);
    }
    function dataUrlFallback() {
      try {
        var dataUrl = canvas.toDataURL("image/jpeg", tier.quality);   // 오염(tainted) 캔버스면 여기서 SecurityError
        done(dataUrl || null);
      } catch (err) { done(null); }
    }
    if (typeof canvas.toBlob !== "function") { dataUrlFallback(); return; }
    function tryBlob(type, next) {
      try {
        canvas.toBlob(function (blob) {
          var url = null;
          try {
            if (blob && typeof URL.createObjectURL === "function") {
              // WebP 를 요청했는데 PNG 등 다른 형식으로 떨어졌다면 미지원 — 다음 형식으로 폴백
              if (type === "image/webp" && blob.type && blob.type !== "image/webp" && blob.type !== "image/jpeg") { next(); return; }
              url = URL.createObjectURL(blob);
            }
          } catch (err) { url = null; }
          if (url) { done(url); return; }
          next();
        }, type, tier.quality);
      } catch (err) { next(); }
    }
    if (ambientImageMime() === "image/webp") {
      tryBlob("image/webp", function () {
        tryBlob("image/jpeg", function () { dataUrlFallback(); });
      });
    } else {
      tryBlob("image/jpeg", function () { dataUrlFallback(); });
    }
  }
  // Bot UI 13.4: 앨범 아트를 블러 강도에 맞는 티어 캔버스(1280×720 · 960×540 · 640×360)에 한 번만 그리고
  // base64 data: URL 대신 Blob(object URL) 으로 굽는다 — JS 힙·Blink 문자열 풀에 거대한 문자열이 중복되지 않고
  // 화면에서 내려가면 URL.revokeObjectURL 로 즉시 메모리를 돌려준다. 구형 브라우저만 toDataURL 로 폴백.
  function renderAmbientBitmap(url, tier, blurPx, cb) {
    var cw = tier.w;
    var ch = tier.h;
    var canvas = document.createElement("canvas");
    canvas.width = cw;
    canvas.height = ch;
    var ctx = null;
    try { ctx = canvas.getContext("2d"); } catch (err) { ctx = null; }
    if (!ctx || typeof ctx.filter !== "string") { cb(null); return; }
    // Bot UI 16.6: 허용된 YouTube/Google 썸네일은 same-origin /api/thumb 프록시로 먼저 시도하고,
    //   프록시가 실패하면 원래 외부 주소로 폴백한다 (CORS 오염으로 블러가 조용히 사라지던 문제 픽스).
    var sources = thumbProxySources(url);
    var sourceIndex = 0;
    var done = false;
    var timer = setTimeout(function () { if (done) { return; } done = true; cb(null); }, 5000);
    // Chromium 이 캔버스 백킹 버퍼를 즉시 회수하도록 굽고 나면 크기를 0 으로 비운다
    function releaseCanvas() {
      try { canvas.width = 0; canvas.height = 0; } catch (err) {}
    }
    function finish(result) {
      if (done) { return; }
      done = true;
      clearTimeout(timer);
      cb(result || null);
    }
    function trySource() {
      if (done) { return; }
      if (sourceIndex >= sources.length) { releaseCanvas(); finish(null); return; }
      var src = sources[sourceIndex++];
      var img = new Image();
      img.crossOrigin = "anonymous";   // /api/thumb 은 same-origin, i.ytimg.com 은 ACAO:* — 둘 다 캔버스가 오염되지 않는다
      img.onload = function () {
        if (done) { return; }
        try {
          drawAmbientBlurred(canvas, ctx, img, cw, ch, blurPx);
        } catch (err) {
          releaseCanvas();
          finish(null);
          return;
        }
        encodeAmbientBitmap(canvas, tier, function (result) {
          releaseCanvas();
          if (!result) { finish(null); return; }
          confirmAmbientImageDecoded(result, function (ok) { finish(ok ? result : null); });
        });
      };
      img.onerror = function () {
        if (done) { return; }
        if (sourceIndex < sources.length) { trySource(); return; }   // 프록시 실패 → 원본 직접 주소로 폴백
        releaseCanvas();
        finish(null);
      };
      img.src = src;
    }
    trySource();
  }
  // Bot UI 15.1/16.4: 전체화면 가사 전용 초강력 프리블러 배경 — 대시보드 '블러 강도' 슬라이더와 무관하게
  // 블러가 셉수록 더 작은 캔버스(240×135 → 160×90 → 120×68)에 굽고 화면에 크게 늘려 크리미하게 뭉갠다.
  // html[data-lyrics-fs="1"] 일 때만 그리고, 곡이 바뀌거나 내려가면 blob: URL 을 즉시 회수한다.
  // Bot UI 16.7: 전체화면 가사 배경은 대시보드와 같은 티어·블러 반지름 공식을 그대로 쓴다
  function lyricsFsBgTierFor(pct) {
    return ambientTierFor(Math.max(0, Math.min(100, Number(pct) || 0)));
  }
  function lyricsFsBgBlurRadius(pct, tier) {
    var v = Math.max(0, Math.min(100, Number(pct) || 0));
    if (!tier || v <= 0) { return 0; }
    return ambientBlurPx(v, tier);
  }
  // 현재 블러 설정의 비트맵 키 — 해상도·반지름이 바뀌면 캐시된 blob 을 그대로 쓰지 않고 다시 굽는다
  function lyricsFsBitmapKey(source) {
    var pct = lyricsBgBlurPx();
    var tier = lyricsFsBgTierFor(pct);
    if (!tier) { return String(source || "") + "|off|fs"; }
    return String(source || "") + "|" + tier.key + "|" + lyricsFsBgBlurRadius(pct, tier).toFixed(2) + "|fs";
  }
  function lyricsFsScrimAlpha() {
    var raw = document.documentElement.style.getPropertyValue("--lyrics-bg-dim");
    var alpha = parseFloat(raw);
    if (!isFinite(alpha)) { alpha = (100 - LYRICS_DIM_DEFAULT) / 100; }
    return Math.max(0, Math.min(1, alpha));
  }
  // Bot UI 16.4: 밝은 앨범 아트 + 높은 진하기(스크림 알파 ≤ 0.35, 즉 진하기 ≥ 65%) → 가사·제목을 짙은 잉크로 뒤집는다
  function applyLyricsFsInk() {
    var panel = $("lyrics-panel");
    if (!panel) { return; }
    var lum = lyricsFsBg ? lyricsFsBg.luminance : null;
    var dark = isLyricsFsActive() && typeof lum === "number" && isFinite(lum) && lum >= 0.60 && lyricsFsScrimAlpha() <= 0.35;
    if (dark) { panel.setAttribute("data-lyrics-ink", "dark"); }
    else { panel.removeAttribute("data-lyrics-ink"); }
  }
  function lyricsFsLayer() {
    if (!lyricsFsBg.layer) { lyricsFsBg.layer = $("ambient-lyrics"); }
    return lyricsFsBg.layer;
  }
  function isLyricsFsActive() {
    // Bot UI 16.3: 전체화면 가사 배경 레이어는 data-lyrics-fs="1" 일 때 보인다
    return document.documentElement.getAttribute("data-lyrics-fs") === "1";
  }
  function hideLyricsFsLayer() {
    var layer = lyricsFsLayer();
    if (layer) { layer.classList.remove("is-ready"); }
  }
  function applyLyricsFsLayer(objectUrl) {
    var layer = lyricsFsLayer();
    if (!layer) { return; }
    if (!objectUrl) {
      var old = lyricsFsBg.objectUrl;
      lyricsFsBg.objectUrl = "";
      lyricsFsBg.bitmapKey = "";
      lyricsFsBg.luminance = null;
      layer.style.backgroundImage = "";
      layer.classList.remove("is-ready");
      applyLyricsFsInk();
      if (old) { safeRevokeObjectURL(old); }
      return;
    }
    // Bot UI 16.7: 원본(https:) 썸네일을 바꿀 때도 디코드를 기다린다 — 이전 배경이 검게 비지 않는다
    if (/^https?:/i.test(String(objectUrl))) {
      if (lyricsFsBg.objectUrl === objectUrl) { layer.classList.add("is-ready"); applyLyricsFsInk(); return; }
      confirmAmbientImageDecoded(objectUrl, function (ok) {
        if (!ok || lyricsFsBg.sourceUrl !== objectUrl) { return; }
        if (lyricsFsBg.objectUrl === objectUrl) { layer.classList.add("is-ready"); applyLyricsFsInk(); return; }
        applyLyricsFsLayerNow(objectUrl);
      });
      return;
    }
    applyLyricsFsLayerNow(objectUrl);
  }
  function applyLyricsFsLayerNow(objectUrl) {
    var layer = lyricsFsLayer();
    if (!layer) { return; }
    var prev = lyricsFsBg.objectUrl;
    layer.style.backgroundImage = "url('" + String(objectUrl).replace(/['\"]/g, "") + "')";
    lyricsFsBg.objectUrl = objectUrl;
    layer.classList.add("is-ready");
    applyLyricsFsInk();
    if (prev && prev !== objectUrl) { safeRevokeObjectURL(prev); }
  }
  function dropLyricsFsBackdrop() {
    lyricsFsBg.seq += 1;
    lyricsFsBg.sourceUrl = "";
    lyricsFsBg.renderKey = "";
    lyricsFsBg.raw = false;
    lyricsFsBg.bitmapKey = "";
    lyricsFsBg.luminance = null;
    var old = lyricsFsBg.objectUrl;
    lyricsFsBg.objectUrl = "";
    var layer = lyricsFsLayer();
    if (layer) {
      layer.style.backgroundImage = "";
      layer.classList.remove("is-ready");
    }
    applyLyricsFsInk();
    if (old) { safeRevokeObjectURL(old); }
  }
  // Bot UI 16.4: 렌더된 배경의 평균 밝기(0~1) — 16×9 프로브 캔버스로 가볍게 뽑는다 (CORS 오염은 try/catch 로 무시)
  function measureLyricsFsLuminance(canvas) {
    try {
      var probe = document.createElement("canvas");
      probe.width = 16;
      probe.height = 9;
      var pctx = probe.getContext("2d");
      if (!pctx || typeof pctx.getImageData !== "function") { return null; }
      pctx.drawImage(canvas, 0, 0, 16, 9);
      var pixels = pctx.getImageData(0, 0, 16, 9).data;
      var total = 0;
      var count = 0;
      for (var i = 0; i + 3 < pixels.length; i += 4) {
        total += (0.2126 * pixels[i] + 0.7152 * pixels[i + 1] + 0.0722 * pixels[i + 2]) / 255;
        count += 1;
      }
      if (count <= 0) { return null; }
      return total / count;
    } catch (err) {
      return null;
    }
  }
  function renderLyricsFsBitmap(url, cb) {
    var blurPct = lyricsBgBlurPx();
    var tier = lyricsFsBgTierFor(blurPct);
    // 0% — 대시보드와 같이 캔버스를 건너뛰고 HD 원본을 그대로 쓴다
    if (!tier) { cb(null, null); return; }
    var cw = tier.w;
    var ch = tier.h;
    var blurPx = lyricsFsBgBlurRadius(blurPct, tier);
    var canvas = document.createElement("canvas");
    canvas.width = cw;
    canvas.height = ch;
    var ctx = null;
    try { ctx = canvas.getContext("2d"); } catch (err) { ctx = null; }
    // ctx.filter 미지원 브라우저는 cb(null) → 호출부가 원본 썸네일로 깔끔하게 폴백한다
    if (!ctx || typeof ctx.filter !== "string") { cb(null, null); return; }
    // Bot UI 16.6: CORS 로 캔버스가 오염되면 블러가 통째로 무시되던 문제 — same-origin /api/thumb 프록시를
    //   먼저 시도하고, 프록시가 실패하면 원래 외부 주소로 폴백한다. 둘 다 실패하면 cb(null, null) → 원본 썸네일 폴백.
    var sources = thumbProxySources(url);
    var sourceIndex = 0;
    var done = false;
    var timer = setTimeout(function () { if (done) { return; } done = true; cb(null, null); }, 5000);
    function releaseCanvas() {
      try { canvas.width = 0; canvas.height = 0; } catch (err) {}
    }
    function finish(result, lum) {
      if (done) { return; }
      done = true;
      clearTimeout(timer);
      cb(result || null, (typeof lum === "number" && isFinite(lum)) ? lum : null);
    }
    function trySource() {
      if (done) { return; }
      if (sourceIndex >= sources.length) { releaseCanvas(); finish(null, null); return; }
      var src = sources[sourceIndex++];
      var img = new Image();
      img.crossOrigin = "anonymous";
      img.onload = function () {
        if (done) { return; }
        var avgLum = null;
        try {
          drawAmbientBlurred(canvas, ctx, img, cw, ch, blurPx);
          avgLum = measureLyricsFsLuminance(canvas);
        } catch (err) {
          releaseCanvas();
          finish(null, null);
          return;
        }
        encodeAmbientBitmap(canvas, tier, function (result) {
          releaseCanvas();
          if (!result) { finish(null, null); return; }
          confirmAmbientImageDecoded(result, function (ok) { finish(ok ? result : null, avgLum); });
        });
      };
      img.onerror = function () {
        if (done) { return; }
        if (sourceIndex < sources.length) { trySource(); return; }   // 프록시 실패 → 원본 직접 주소로 폴백
        releaseCanvas();
        finish(null, null);
      };
      img.src = src;
    }
    trySource();
  }
  // Bot UI 16.0/16.4: 가사 배경 블러 슬라이더가 움직이면 현재 곡의 전체화면 프리블러 비트맵을 새 설정으로 다시 굽는다
  function refreshLyricsFsBackdrop() {
    if (!lyricsFsBg || !lyricsFsBg.sourceUrl) { return; }
    if (!isLyricsFsActive()) { return; }
    var source = lyricsFsBg.sourceUrl;
    var key = lyricsFsBitmapKey(source);
    // Bot UI 16.7: 0% — 대시보드처럼 캔버스를 건너뛰고 HD 원본을 그대로 쓴다
    if (!lyricsFsBgTierFor(lyricsBgBlurPx())) {
      lyricsFsBg.seq += 1;
      lyricsFsBg.renderKey = "";
      lyricsFsBg.raw = false;
      lyricsFsBg.bitmapKey = key;
      lyricsFsBg.luminance = null;
      applyLyricsFsLayer(source);
      return;
    }
    var seq = ++lyricsFsBg.seq;
    lyricsFsBg.renderKey = key;
    renderLyricsFsBitmap(source, function (objectUrl, luminance) {
      if (lyricsFsBg.renderKey === key) { lyricsFsBg.renderKey = ""; }
      if (seq !== lyricsFsBg.seq || source !== lyricsFsBg.sourceUrl) { tryRevokeAmbientUrl(objectUrl); return; }
      if (!isLyricsFsActive()) { tryRevokeAmbientUrl(objectUrl); return; }
      // Bot UI 16.2/16.4: 프리블러 비트맵을 못 구워도 원본 썸네일을 깔되 raw=true 로 남겨 다음 동기화에서 다시 굽는다
      if (!objectUrl) {
        lyricsFsBg.raw = true;
        lyricsFsBg.bitmapKey = "";
        lyricsFsBg.luminance = null;
        applyLyricsFsLayer(source);
        return;
      }
      lyricsFsBg.raw = false;
      lyricsFsBg.bitmapKey = key;
      lyricsFsBg.luminance = (typeof luminance === "number" && isFinite(luminance)) ? luminance : null;
      applyLyricsFsLayer(objectUrl);
    });
  }
  function syncLyricsFsBackdrop(resolvedUrl) {
    var layer = lyricsFsLayer();
    if (!layer) { return; }
    var source = typeof resolvedUrl === "string" ? resolvedUrl : (ambientResolvedUrl || "");
    if (!isLyricsFsActive()) {
      hideLyricsFsLayer();
      if (source !== lyricsFsBg.sourceUrl && lyricsFsBg.sourceUrl) { dropLyricsFsBackdrop(); }
      applyLyricsFsInk();
      return;
    }
    if (!source) {
      hideLyricsFsLayer();
      if (lyricsFsBg.sourceUrl) { dropLyricsFsBackdrop(); }
      applyLyricsFsInk();
      return;
    }
    if (source !== lyricsFsBg.sourceUrl) {
      dropLyricsFsBackdrop();
      lyricsFsBg.sourceUrl = source;
    }
    var key = lyricsFsBitmapKey(source);
    // Bot UI 16.7: 0% — 대시보드처럼 HD 원본을 그대로 깐다 (캔버스·블러 없음)
    if (!lyricsFsBgTierFor(lyricsBgBlurPx())) {
      lyricsFsBg.renderKey = "";
      lyricsFsBg.raw = false;
      if (lyricsFsBg.objectUrl !== source || lyricsFsBg.bitmapKey !== key) {
        lyricsFsBg.bitmapKey = key;
        lyricsFsBg.luminance = null;
        applyLyricsFsLayer(source);
      }
      layer.classList.add("is-ready");
      applyLyricsFsInk();
      return;
    }
    if (lyricsFsBg.raw) {
      // 비트맵 실패 폴백으로 원본을 보여 주던 상태 — 원본 표시를 내리고 프리블러 비트맵을 새로 굽는다
      lyricsFsBg.raw = false;
      lyricsFsBg.objectUrl = "";
      lyricsFsBg.bitmapKey = "";
      layer.style.backgroundImage = "";
      layer.classList.remove("is-ready");
    }
    // Bot UI 16.4: 같은 곡이라도 블러 설정(해상도·반지름)이 바뀌었으면 캐시된 blob 을 쓰지 않고 다시 굽는다
    if (lyricsFsBg.objectUrl && lyricsFsBg.bitmapKey === key) {
      layer.classList.add("is-ready");
      applyLyricsFsInk();
      return;
    }
    if (lyricsFsBg.renderKey === key) { return; }
    lyricsFsBg.renderKey = key;
    var seq = lyricsFsBg.seq;
    renderLyricsFsBitmap(source, function (objectUrl, luminance) {
      if (lyricsFsBg.renderKey === key) { lyricsFsBg.renderKey = ""; }
      if (seq !== lyricsFsBg.seq || source !== lyricsFsBg.sourceUrl) { tryRevokeAmbientUrl(objectUrl); return; }
      if (!isLyricsFsActive()) { tryRevokeAmbientUrl(objectUrl); return; }
      // Bot UI 16.2/16.4: 비트맵 실패 시 원본 썸네일 폴백 (raw=true → 다음 동기화에서 다시 시도)
      if (!objectUrl) {
        lyricsFsBg.raw = true;
        lyricsFsBg.bitmapKey = "";
        lyricsFsBg.luminance = null;
        applyLyricsFsLayer(source);
        return;
      }
      lyricsFsBg.raw = false;
      lyricsFsBg.bitmapKey = key;
      lyricsFsBg.luminance = (typeof luminance === "number" && isFinite(luminance)) ? luminance : null;
      applyLyricsFsLayer(objectUrl);
    });
  }
  // Bot UI 14.1: 폴백 레이어(블러 없는 원본)일 때만 .ambient-bg 에 has-fallback 을 달아 스크림 베일을 한 겹 더한다
  function syncAmbientFallbackVeil() {
    var bg = $("ambient-bg");
    if (!bg) { return; }
    var activeLayer = ambientActive === "a" ? $("ambient-a") : (ambientActive === "b" ? $("ambient-b") : null);
    var fallbackOn = !!(activeLayer && activeLayer.classList.contains("is-fallback"));
    bg.classList.toggle("has-fallback", fallbackOn);
  }
  // Bot UI 14.1: will-change: opacity 는 크로스페이드가 끝나는 순간(transitionend) 바로 걷는다 — 상시 유지 금지
  function bindAmbientFadeCleanup() {
    ["ambient-a", "ambient-b"].forEach(function (id) {
      var layer = $(id);
      if (!layer || !layer.addEventListener) { return; }
      layer.addEventListener("transitionend", function (ev) {
        if (ev && ev.target && ev.target !== layer) { return; }
        if (ev && ev.propertyName && ev.propertyName !== "opacity") { return; }
        layer.classList.remove("is-fading");
      });
    });
  }
  bindAmbientFadeCleanup();
  function applyAmbientLayer(url, fallback) {
    var layerA = $("ambient-a");
    var layerB = $("ambient-b");
    if (!layerA || !layerB) { return; }
    if (ambientReleaseTimer) { clearTimeout(ambientReleaseTimer); ambientReleaseTimer = null; }
    if (!url) {
      layerA.classList.remove("active", "is-fading", "is-fallback");
      layerB.classList.remove("active", "is-fading", "is-fallback");
      layerA.style.backgroundImage = "";
      layerB.style.backgroundImage = "";
      tryRevokeAmbientUrl(ambientLayerUrls.a);
      tryRevokeAmbientUrl(ambientLayerUrls.b);
      ambientLayerUrls.a = "";
      ambientLayerUrls.b = "";
      ambientActive = null;
      ambientPaintedKey = "";
      ambientRenderKey = "";
      syncAmbientFallbackVeil();
      return;
    }
    var next = ambientActive === "a" ? "b" : "a";
    var prevKey = next === "a" ? "b" : "a";
    var nextLayer = next === "a" ? layerA : layerB;
    var prevLayer = next === "a" ? layerB : layerA;
    // Bot UI 14.1: fallback 은 CSS 블러가 아니라 '블러 없는 원본 + 낮춘 불투명도 + 스크림 베일' 폴백을 뜻한다
    // ( CSS blur 필터는 어떤 조건에서도 .ambient-layer 에 걸지 않는다 — Intel Arc iGPU 99% 스파이크 원인 )
    if (fallback) { nextLayer.classList.add("is-fallback"); } else { nextLayer.classList.remove("is-fallback"); }
    var oldNextUrl = ambientLayerUrls[next];
    nextLayer.style.backgroundImage = "url('" + url.replace(/['\"]/g, "") + "')";
    ambientLayerUrls[next] = url;
    if (oldNextUrl && oldNextUrl !== url) { tryRevokeAmbientUrl(oldNextUrl); }
    nextLayer.classList.add("is-fading");   // 크로스페이드 중에만 will-change: opacity
    prevLayer.classList.add("is-fading");
    nextLayer.classList.add("active");
    prevLayer.classList.remove("active");
    ambientActive = next;
    syncAmbientFallbackVeil();
    // 0.9초 크로스페이드가 끝나면 이전 레이어의 비트맵을 놓아준다 (비디오 메모리·blob URL 회수)
    ambientReleaseTimer = setTimeout(function () {
      ambientReleaseTimer = null;
      var nowActive = ambientActive === "a" ? layerA : (ambientActive === "b" ? layerB : null);
      if (prevLayer === nowActive) { return; }
      var prevUrl = ambientLayerUrls[prevKey];
      prevLayer.style.backgroundImage = "";
      ambientLayerUrls[prevKey] = "";
      prevLayer.classList.remove("is-fading", "is-fallback");
      nextLayer.classList.remove("is-fading");
      syncAmbientFallbackVeil();
      tryRevokeAmbientUrl(prevUrl);   // Bot UI 13.4: 캐시에 없고 화면에서도 내려간 blob: URL 은 즉시 회수
    }, AMBIENT_FADE_MS);
  }
  // Bot UI 13.4: (url, 티어, 블러 반지름) 단위 키 — 같은 곡이라도 해상도 티어·강도별로 따로 캐시된다
  function ambientCacheKey(url, tier, blurPx) {
    return String(url) + "|" + (tier ? tier.key : "off") + "|" + blurPx.toFixed(2) + "|full";
  }
  // Bot UI 13.4: 슬라이더 드래그 중 미리보기 blob 은 캐시에 남기지 않고, 드래그가 멈춰 조용해지면
  // (AMBIENT_SETTLE_MS) 현재 곡+티어 키로 정식 캐시에 승격한다. 다음 미리보기로 바뀌면 이전 blob 은 회수.
  function dropPendingAmbientPreview() {
    if (ambientSettleTimer) { clearTimeout(ambientSettleTimer); ambientSettleTimer = null; }
    if (ambientPendingPreview) {
      tryRevokeAmbientUrl(ambientPendingPreview.url);
      ambientPendingPreview = null;
    }
  }
  function settleAmbientPreview() {
    ambientSettleTimer = null;
    var pending = ambientPendingPreview;
    ambientPendingPreview = null;
    if (!pending) { return; }
    if (!ambientResolvedUrl) { tryRevokeAmbientUrl(pending.url); return; }
    var pct = ambientBlurPercent();
    var tier = ambientTierFor(pct);
    if (!tier) { tryRevokeAmbientUrl(pending.url); return; }
    var blurPx = ambientBlurPx(pct, tier);
    if (ambientCacheKey(ambientResolvedUrl, tier, blurPx) !== pending.key) { tryRevokeAmbientUrl(pending.url); return; }
    cachePut(ambientBlurCache, ambientBlurOrder, pending.key, pending.url);
  }
  function setPendingAmbientPreview(key, url) {
    if (ambientPendingPreview && ambientPendingPreview.url !== url) {
      tryRevokeAmbientUrl(ambientPendingPreview.url);   // 슬라이더 드래그가 이전 미리보기 blob 을 대체
    }
    ambientPendingPreview = { key: key, url: url };
    if (ambientSettleTimer) { clearTimeout(ambientSettleTimer); }
    ambientSettleTimer = setTimeout(settleAmbientPreview, AMBIENT_SETTLE_MS);
  }
  // cacheable === false: 슬라이더 드래그 중 미리보기 — 캐시에 영구 저장하지 않는다
  function paintAmbient(resolvedUrl, cacheable) {
    if (!resolvedUrl) { return; }
    var allowCache = cacheable !== false;
    var seq = ambientSeq;
    var pct = ambientBlurPercent();
    var tier = ambientTierFor(pct);
    if (!tier) {
      // Bot UI 13.4: 0% — 캔버스·블러를 건너뛰고 HD 원본(maxresdefault.jpg / sddefault.jpg / 원본)을 그대로 깐다 (가장 선명)
      dropPendingAmbientPreview();
      var zeroKey = String(resolvedUrl) + "|off|full";
      if (zeroKey !== ambientPaintedKey || !ambientActive) {
        ambientPaintedKey = zeroKey;
        ambientRenderKey = "";
        applyAmbientLayer(resolvedUrl, false);
      }
      return;
    }
    var blurPx = ambientBlurPx(pct, tier);
    var key = ambientCacheKey(resolvedUrl, tier, blurPx);
    // Bot UI 14.1: 같은 URL·블러% (같은 캐시 키) 를 이미 칠했으면 다시 굽거나 다시 크로스페이드하지 않는다
    if (key === ambientPaintedKey && ambientActive) { ambientRenderKey = ""; return; }
    if (allowCache) {
      var cached = cacheGet(ambientBlurCache, ambientBlurOrder, key);
      if (cached) {
        ambientPaintedKey = key;
        ambientRenderKey = "";
        if (cached === "css") { applyAmbientLayer(resolvedUrl, true); }
        else { applyAmbientLayer(cached, false); }
        return;
      }
    }
    // Bot UI 14.1: 같은 키를 이미 굽는 중이면 중복 캔버스 작업을 건너뛴다
    if (key === ambientRenderKey) { return; }
    ambientRenderKey = key;
    renderAmbientBitmap(resolvedUrl, tier, blurPx, function (objectUrl) {
      if (key === ambientRenderKey) { ambientRenderKey = ""; }
      if (seq !== ambientSeq || resolvedUrl !== ambientResolvedUrl) { tryRevokeAmbientUrl(objectUrl); return; }
      if (pct !== ambientBlurPercent()) { tryRevokeAmbientUrl(objectUrl); return; }   // 슬라이더를 움직인 사이 도착한 옛 티어 결과는 버린다
      if (!objectUrl) {
        cachePut(ambientBlurCache, ambientBlurOrder, key, "css");
        ambientPaintedKey = key;
        applyAmbientLayer(resolvedUrl, true);   // CSS 폴백 (CSS 블러 없음 — 원본+스크림 베일 · GPU 0%)
        return;
      }
      ambientPaintedKey = key;
      if (allowCache) {
        dropPendingAmbientPreview();
        cachePut(ambientBlurCache, ambientBlurOrder, key, objectUrl);
        applyAmbientLayer(objectUrl, false);
      } else {
        setPendingAmbientPreview(key, objectUrl);
        applyAmbientLayer(objectUrl, false);
      }
    });
  }
  function scheduleAmbientRepaint(delay, cacheable) {
    if (!ambientResolvedUrl) { return; }
    ambientRepaintCacheable = cacheable !== false;
    if (ambientRepaintTimer) { clearTimeout(ambientRepaintTimer); }
    ambientRepaintTimer = setTimeout(function () {
      ambientRepaintTimer = null;
      if (!ambientResolvedUrl) { return; }
      // Bot UI 16.3: 절전 중에는 앰비언트를 다시 그리지 않는다 (깨우기에서 복구)
      if (isIdleSleeping()) { return; }
      paintAmbient(ambientResolvedUrl, ambientRepaintCacheable);
    }, typeof delay === "number" ? delay : 90);
  }
  function updateAmbient(thumbnail) {
    var layerA = $("ambient-a");
    var layerB = $("ambient-b");
    if (!layerA || !layerB) { return; }
    var url = thumbnail ? String(thumbnail) : "";
    if (url && !/^https?:/i.test(url)) { url = ""; }
    if (url === ambientUrl) { return; }
    ambientUrl = url;
    var seq = ++ambientSeq;
    if (!url) {
      ambientResolvedUrl = "";
      applyAmbientLayer("", false);
      syncLyricsFsBackdrop("");
      return;
    }
    resolveAmbientThumb(url, function (resolvedUrl) {
      if (seq !== ambientSeq || url !== ambientUrl) { return; }
      ambientResolvedUrl = resolvedUrl;
      paintAmbient(resolvedUrl);
      syncLyricsFsBackdrop(resolvedUrl);
    });
  }

  // Bot UI 13.4: 페이지를 떠날 때 남아 있던 blob: URL 을 전부 회수한다
  window.addEventListener("beforeunload", function () {
    if (typeof revokeAllAmbientBlobs === "function") { revokeAllAmbientBlobs(); }
  });

  if (sheetBackdrop) { sheetBackdrop.addEventListener("click", closeSheet); }
  var sheetCloseBtn = $("sheet-close-btn");
  if (sheetCloseBtn) { sheetCloseBtn.addEventListener("click", closeSheet); }

  // ----- 공통 액션 전송 -----
  async function sendAction(payload, button) {
    if (button) { button.disabled = true; }
    var actionOk = false;
    try {
      var res = await fetch("/api/action", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload)
      });
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (!res.ok || body.ok === false) {
        showToast(body.error || "명령을 처리하지 못했어요.", "error");
        if (res.status === 401) { refreshStatus(true); }
      } else {
        actionOk = true;
        showToast(body.message || "완료했어요.", "ok");
        if (body.status && typeof body.status === "object") {
          // 액션 응답에 담긴 최신 스냅샷으로 폴링을 기다리지 않고 즉시 화면을 갱신한다
          appliedSeq = ++statusSeq;
          if (statusController && statusController.abort) {
            try { statusController.abort(); } catch (err) {}
          }
          statusController = null;
          applyStatus(body.status);
        }
      }
      if (typeof onActionDone === "function" && onActionDone(payload)) {
        return actionOk;
      }
      refreshStatus(true);
    } catch (err) {
      showToast("서버에 연결하지 못했어요.", "error");
    } finally {
      if (button && document.body.contains(button)) { button.disabled = false; }
    }
    return actionOk;
  }

  // ----- Bot UI 13.4: 관리자 전용 새 업데이트 빨간 점 (관리 페이지 · 모바일 관리) -----
  function applyAdminUpdateDot(data) {
    // data.authenticated === true && data.update_available === true 일 때만 보인다 (공개 응답엔 필드 자체가 없다)
    var show = !!data && data.authenticated === true && data.update_available === true;
    ["admin-update-dot", "mtab-admin-update-dot"].forEach(function (id) {
      var dot = $(id);
      if (dot && dot.hidden !== !show) { dot.hidden = !show; }
    });
  }

  // ----- Bot UI 13.4: 서버 배터리 15% 이하 · 충전 아님 경고 알약 (음량 조절 위) -----
  var batteryWarnHideTimer = null;
  function batteryWarningMotionMs() {
    try {
      var raw = getComputedStyle(document.documentElement).getPropertyValue("--motion-dur");
      var ms = parseFloat(raw);
      if (isFinite(ms)) { return Math.max(0, ms); }
    } catch (err) {}
    return 300;
  }
  function applyBatteryWarning(data) {
    var low = !!data && data.low_battery_warning === true;
    var pct = null;
    if (low && data.authenticated === true && data.low_battery_pct !== null && data.low_battery_pct !== undefined && isFinite(Number(data.low_battery_pct))) {
      pct = Math.round(Number(data.low_battery_pct));
    }
    var text = "🪫 서버 배터리 잔량이 15% 이하입니다" + (pct !== null ? " (" + pct + "%)" : "");
    var els = [$("battery-warning"), $("sheet-battery-warning")];
    var leaving = false;
    els.forEach(function (el) {
      if (!el) { return; }
      if (el.textContent !== text) { el.textContent = text; }
      if (low) {
        el.classList.remove("is-leaving");
        if (el.hidden) { el.hidden = false; }
      } else if (!el.hidden) {
        el.classList.add("is-leaving");
        leaving = true;
      }
    });
    if (low) {
      if (batteryWarnHideTimer) { clearTimeout(batteryWarnHideTimer); batteryWarnHideTimer = null; }
      return;
    }
    if (leaving && !batteryWarnHideTimer) {
      batteryWarnHideTimer = setTimeout(function () {
        batteryWarnHideTimer = null;
        els.forEach(function (el) {
          if (!el) { return; }
          el.hidden = true;
          el.classList.remove("is-leaving");
        });
      }, batteryWarningMotionMs());
    }
  }

  // ----- 상태 적용 -----
  function applyStatus(data) {
    // Bot UI 16.3: 절전(data-idle="1") 중에는 어떤 경로로도 화면을 다시 그리지 않는다 (깨우기에서 refreshStatus(true) 1회)
    if (isIdleSleeping()) { return; }
    state.status = data;
    if (data.version) {
      var ver = String(data.version).replace(/^Bot UI\\s*/i, "");
      setText("version-badge", "v" + ver);
      setText("settings-version", "v" + ver);
    }
    var botName = data.bot_name || (data.bot && data.bot.name) || "";
    if (botName) {
      ["bot-name", "mh-title"].forEach(function (id) {
        var nameEl = $(id);
        if (nameEl && nameEl.textContent !== botName) { nameEl.textContent = botName; }
      });
      var nextTitle = botName + " 대시보드";
      if (document.title !== nextTitle) { document.title = nextTitle; }
    }
    if (data.authenticated === false && IS_ADMIN_PAGE) {
      // 관리자 화면을 열어 둔 사이 세션이 끝났으면 공개 화면으로 다시 그린다
      window.location.reload();
      return;
    }
    // Bot UI 13.2: 아바타 URL 이 그대로면 img.src·onload/onerror 를 다시 붙이지 않는다 (1.5초 폴링 무DOM)
    if (data.bot && data.bot.avatar_url) {
      [["bot-avatar-img", "bot-avatar-fallback"], ["bot-avatar-img-m", "bot-avatar-fallback-m"]].forEach(function (pair) {
        var avatarImg = $(pair[0]);
        var avatarFallback = $(pair[1]);
        if (!avatarImg) { return; }
        if (avatarImg.getAttribute("data-src") !== data.bot.avatar_url) {
          avatarImg.setAttribute("data-src", data.bot.avatar_url);
          avatarImg.onload = function () { avatarImg.hidden = false; if (avatarFallback) { avatarFallback.hidden = true; } };
          avatarImg.onerror = function () { avatarImg.hidden = true; if (avatarFallback) { avatarFallback.hidden = false; } };
          avatarImg.src = data.bot.avatar_url;
        }
      });
    }
    renderAccount(data);
    applyPublicStatus(data);
    applyAdminUpdateDot(data);
    applyBatteryWarning(data);
    syncCrossfadeFromServer(data.crossfade_seconds);
    renderGuildSelect(data);
    renderVoiceSelect(data);
    if (wsIsOpen()) { subscribeControlWs(currentGuildId()); }
    // Bot UI 12.3: 로그인 사용자의 음성 채널 입장 여부에 따라 검색 결과 `+ 추가` 모양 갱신
    syncSearchAddButtons();
    syncMobileSearchAddButtons();
    if (data.player) { renderPlayer(data.player); }
    if (typeof applyAdminParts === "function") { applyAdminParts(data); }
  }

  // 1.5초마다 폴링하되, 탭이 숨겨지면 멈추고, 느린 응답이 새 상태를 덮어쓰지 않게 한다
  var POLL_INTERVAL_MS = 1500;
  var statusController = null;
  var statusSeq = 0;
  var appliedSeq = 0;
  var pollTimer = null;
  async function refreshStatus(force) {
    if (document.hidden && !force) { return; }
    // Bot UI 16.3: 절전 중에는 폴링·강제 동기화 모두 멈춘다 — wakeFromIdleSleep 이 data-idle 를 지운 뒤 한 번만 부른다
    if (isIdleSleeping()) { return; }
    // Bot UI 12.4: WebSocket 실시간 푸시가 살아 있으면 1.5초 폴링은 쉬고 가끔만 안전 확인한다
    // (WebSocket 이 끊기면 wsIsOpen() 이 false 가 되어 곧바로 1.5초 HTTP 폴링으로 폴백된다)
    if (!force && wsIsOpen() && (Date.now() - wsLastStatusAt) < WS_ALIVE_POLL_MS) { return; }
    var seq = ++statusSeq;
    if (statusController && statusController.abort) {
      try { statusController.abort(); } catch (err) {}
    }
    var controller = (typeof AbortController !== "undefined") ? new AbortController() : null;
    statusController = controller;
    try {
      var guildId = currentGuildId();
      var url = "/api/status" + (guildId ? "?guild_id=" + encodeURIComponent(guildId) : "");
      var res = await fetch(url, {
        credentials: "same-origin",
        headers: { "Accept": "application/json" },
        signal: controller ? controller.signal : undefined
      });
      if (!res.ok) { throw new Error("HTTP " + res.status); }
      var data = await res.json();
      if (seq < appliedSeq) { return; }
      appliedSeq = seq;
      applyStatus(data);
      var every = Number(data.auto_refresh_seconds || 1.5);
      setSync(every + "초 자동 갱신 · " + timeText() + " 갱신", false);
    } catch (err) {
      if (err && err.name === "AbortError") { return; }
      if (seq === statusSeq) {
        setSync("연결을 다시 시도하는 중… (" + timeText() + ")", true);
      }
    } finally {
      if (statusController === controller) { statusController = null; }
    }
  }
  function startPolling() {
    stopPolling();
    if (document.hidden) { return; }
    pollTimer = setInterval(function () {
      // Bot UI 13.1: 탭이 숨겨지면 폴링 타이머 자체를 멈춘다 (보일 때 visibilitychange 가 다시 시작)
      if (document.hidden) { stopPolling(); return; }
      refreshStatus(false);
    }, POLL_INTERVAL_MS);
  }
  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  // ----- 관리 페이지 비밀번호 게이트 (입력 → /login) -----
  function initGates() {
    var forms = Array.prototype.slice.call(document.querySelectorAll("form.gate-form"));
    forms.forEach(function (form) {
      form.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        var input = form.querySelector('input[name="password"]');
        var errorEl = form.parentElement ? form.parentElement.querySelector(".gate-error") : null;
        var submitBtn = form.querySelector('button[type="submit"]');
        var password = input ? input.value : "";
        if (!password) {
          if (errorEl) { errorEl.textContent = "비밀번호를 입력해 주세요."; errorEl.hidden = false; }
          return;
        }
        if (submitBtn) { submitBtn.disabled = true; }
        if (errorEl) { errorEl.hidden = true; }
        try {
          var res = await fetch("/login", {
            method: "POST",
            headers: { "Content-Type": "application/x-www-form-urlencoded" },
            credentials: "same-origin",
            body: "password=" + encodeURIComponent(password),
            redirect: "manual"
          });
          var success = res.type === "opaqueredirect" || (res.status >= 200 && res.status < 400);
          if (success) {
            var check = await fetch("/api/status", { credentials: "same-origin", headers: { "Accept": "application/json" } });
            var body = {};
            try { body = await check.json(); } catch (err) { body = {}; }
            if (body.authenticated === true) {
              window.location.reload();
              return;
            }
          }
          if (errorEl) { errorEl.textContent = "비밀번호가 맞지 않아요. 다시 입력해 주세요."; errorEl.hidden = false; }
          if (input) { input.value = ""; input.focus(); }
        } catch (err) {
          form.submit();
        } finally {
          if (submitBtn) { submitBtn.disabled = false; }
        }
      });
    });
  }

  if (typeof initAdminParts === "function") { initAdminParts(); }
  initUptimeTimeline();
  initGates();
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) {
      // Bot UI 13.4/16.0: 절전·숨김에서 돌아오면 즉시 깨운다 (data-idle 해제 · 배경 복구 · 타이머 재개)
      if (typeof wakeFromIdleSleep === "function") { wakeFromIdleSleep(); }
      refreshStatus(true);
      startPolling();
      // Bot UI 13.1: 숨김 동안 건너뛴 진행률·가동시간 시계를 복귀 즉시 한 번 맞춘다
      renderProgress();
      renderUptime();
    } else {
      // Bot UI 16.0: 다른 탭으로 가거나 창이 가려지면 0ms 만에 깊은 절전 + 배경 숨김 (GPU 0%)
      sleepHiddenTab();
      stopPolling();
    }
  });

  // ----- Bot UI 13.4: 유휴 절전 모드 — 60초 동안 입력이 없으면 data-idle="1" -----
  // 디스코드 오디오 재생은 그대로 두고, 대시보드의 폴링·진행률·가동시간 시계와 CSS 애니메이션만 멈춘다
  var IDLE_SLEEP_MS = 60000;
  var idleTimer = null;
  var idleActivityResetAt = 0;
  function isIdleSleeping() {
    return document.documentElement.getAttribute("data-idle") === "1";
  }
  function pauseIdleTimers() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
    if (progressTimer) { clearInterval(progressTimer); progressTimer = null; }
    if (uptimeTimer) { clearInterval(uptimeTimer); uptimeTimer = null; }
    if (lyricsTimer) { clearInterval(lyricsTimer); lyricsTimer = null; }
  }
  function resumeIdleTimers() {
    if (!progressTimer) { progressTimer = setInterval(progressTick, PROGRESS_TICK_MS); }
    if (!uptimeTimer) { uptimeTimer = setInterval(renderUptime, 1000); }
    if (!lyricsTimer) { lyricsTimer = setInterval(lyricsTick, LYRICS_TICK_MS); }
    startPolling();
  }
  function enterIdleSleep() {
    idleTimer = null;
    if (document.hidden || isIdleSleeping()) { return; }
    // Bot UI 16.3: 전체화면 가사는 보는 동안 가사가 계속 넘어가야 한다 — 60초 무입력만으로는 절전에 들어가지 않는다
    // (탭을 숨기면 sleepHiddenTab 이 즉시 data-idle="1" 로 깊은 절전 · 절전 중에는 한 프레임도 그리지 않는다)
    if (document.documentElement.getAttribute("data-lyrics-fs") === "1") {
      idleTimer = setTimeout(enterIdleSleep, IDLE_SLEEP_MS);
      return;
    }
    document.documentElement.setAttribute("data-idle", "1");
    // 디스코드 오디오 재생은 그대로 — 대시보드의 폴링·진행률·가동시간 시계만 멈춘다 (CPU·GPU ~0%)
    pauseIdleTimers();
  }
  // Bot UI 16.0: 다른 탭으로 이동·창 최소화·화면 가림(document.hidden) → 0ms 지연 없이 즉시 깊은 절전.
  // html[data-idle="1"] 이면 CSS 가 앰비언트 배경·스크림을 통째로 숨겨 GPU 사용량을 0% 로 만든다.
  function sleepHiddenTab() {
    if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
    document.documentElement.setAttribute("data-idle", "1");
    pauseIdleTimers();
  }
  window.addEventListener("pagehide", function () { sleepHiddenTab(); });
  window.addEventListener("pageshow", function () {
    if (document.hidden) { return; }
    if (typeof wakeFromIdleSleep === "function") { wakeFromIdleSleep(); }
  });
  function wakeFromIdleSleep() {
    if (idleTimer) { clearTimeout(idleTimer); idleTimer = null; }
    var wasSleeping = isIdleSleeping();
    if (wasSleeping) {
      document.documentElement.removeAttribute("data-idle");
      resumeIdleTimers();
      refreshStatus(true);
      renderProgress();
      renderUptime();
      // Bot UI 16.2: 유휴 절전에서 깨어나면 전체화면 가사 배경 레이어를 다시 확인해 깐다
      if (typeof syncLyricsFsBackdrop === "function") { syncLyricsFsBackdrop(); }
    }
    idleTimer = setTimeout(enterIdleSleep, IDLE_SLEEP_MS);
    return wasSleeping;
  }
  function handleIdleActivity() {
    var now = Date.now();
    // 1초에 한 번만 타이머를 다시 잡는다 (pointermove·scroll 이벤트 도배 방지 · passive)
    if (now - idleActivityResetAt < 1000 && !isIdleSleeping()) { return; }
    idleActivityResetAt = now;
    wakeFromIdleSleep();
  }
  ["pointermove", "keydown", "touchstart", "wheel", "scroll"].forEach(function (evt) {
    window.addEventListener(evt, handleIdleActivity, { passive: true });
  });
  idleTimer = setTimeout(enterIdleSleep, IDLE_SLEEP_MS);

  refreshStatus(true);
  startPolling();
__ADMIN_SCRIPT__
  // Bot UI 13.0: ESC — 가장 위에 열린 오버레이부터 차례로 닫는다
  //   ① 설정 모달 → ② 열린 시트·상세·확인 상자 → ③ 통합 검색 결과 드롭다운
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") { return; }
    if (isMobileSearchOpen()) { closeMobileSearch(false); return; }
    if (lyrics.bgPopOpen) { setLyricsBgPop(false); return; }
    if (settingsModal && settingsModal.classList.contains("open")) { closeSettings(); return; }
    if (nowSheet && nowSheet.classList.contains("open")) { closeSheet(); return; }
    // Bot UI 15.2: 폴드에서 열린 내비게이션 드로어 — 전체화면 가사·인라인 가사 카드보다 먼저 닫는다
    if (foldRailState === "open" && isFoldRailViewport()) { applyFoldRail("collapsed", true); return; }
    if (lyrics.fullscreen) { setLyricsFullscreen(false); return; }
    if (lyrics.open) { setLyricsOpen(false, true); return; }
    if (typeof closeConfirm === "function" && typeof pendingConfirm !== "undefined" && pendingConfirm) { closeConfirm(); return; }
    var openNewsDetail = $("news-detail");
    var newsPanel = document.querySelector('[data-panel="news"]');
    if (openNewsDetail && !openNewsDetail.hidden && newsPanel && !newsPanel.hidden) { closeNewsDetail(); return; }
    if (ev.key === "Escape" && isSearchOpen()) {
      resetSearchState();
      closeSearchDropdown(true);
    }
  });
})();
</script>
</body>
</html>
"""

# ---------------------------------------------------------------------------
# 공개 / 관리자 화면 조각 (render_dashboard_html 이 토큰 자리에 끼워 넣는다)
# ---------------------------------------------------------------------------
STATUS_PANEL_HTML = """<div class="status-page" id="status-page">
  <header class="st-head">
    <div class="st-title-row">
      <span class="st-dot offline" id="status-dot" aria-hidden="true"></span>
      <span class="sr-only">온라인 상태 표시등</span>
      <h2 class="st-title" id="status-title">봇 연결 대기 중</h2>
    </div>
    <p class="st-desc">누구나 열람 가능한 최근 3일(72시간) 봇 가동 및 점검 기록입니다.</p>
    <button type="button" class="st-refresh" id="status-refresh-btn" aria-label="상태 새로고침">↻ 새로고침</button>
  </header>
  <hr class="st-divider">
  <section class="st-metrics" aria-label="봇 상태 요약">
    <article class="st-metric">
      <h3>최근 72시간 가동률</h3>
      <p class="st-value" id="uptime-72h-percent">-</p>
    </article>
    <article class="st-metric">
      <h3>현재 연속 가동 시간</h3>
      <p class="st-value" id="uptime-clock">-</p>
      <p class="st-sub" title="누적 가동시간 · 가동일수">누적 <span id="uptime-days">-</span> · <span id="started-at">—</span></p>
      <span class="sr-only">이번 실행 · 실시간으로 올라가요</span>
    </article>
    <article class="st-metric">
      <h3>Discord 게이트웨이 핑</h3>
      <p class="st-value" id="ping-main" title="디스코드 웹소켓 지연">-</p>
    </article>
  </section>
  <section class="st-timeline-section" aria-label="72시간 가동 기록">
    <div class="st-timeline-labels"><span>72시간 전 (3일 전)</span><span>현재</span></div>
    <div class="st-timeline" id="uptime-timeline">
      <div class="uptime-bars-wrap">
        <div class="st-tooltip" id="uptime-tooltip" role="tooltip" hidden></div>
        <div class="st-bars" id="uptime-bars" role="group" aria-label="72시간 가동 막대"></div>
      </div>
    </div>
    <div class="st-legend" aria-label="범례">
      <span class="st-leg"><i class="st-swatch online" aria-hidden="true"></i>정상 가동</span>
      <span class="st-leg"><i class="st-swatch partial" aria-hidden="true"></i>재시작 / 점검 (일부 가동)</span>
      <span class="st-leg"><i class="st-swatch offline" aria-hidden="true"></i>오프라인 (꺼짐)</span>
      <span class="st-leg"><i class="st-swatch unknown" aria-hidden="true"></i>기록 이전</span>
    </div>
    <p class="st-caption" id="uptime-caption" aria-live="polite">시간별 가동 기록 없음</p>
  </section>
</div>"""

GATE_ADMIN_HTML = """<div class="card gate-card">
  <div class="gate-icon" aria-hidden="true">🔒</div>
  <h2 class="gate-title">🔒 관리자 전용</h2>
  <p class="gate-lead">관리자 비밀번호를 입력하세요</p>
  <form method="post" action="/login" class="gate-form" data-gate="admin">
    <label class="sr-only" for="gate-password-admin">관리자 비밀번호</label>
    <input id="gate-password-admin" name="password" type="password" autocomplete="current-password" placeholder="관리자 비밀번호" required>
    <button type="submit" class="btn-white">로그인</button>
  </form>
  <p class="gate-error" role="alert" hidden></p>
  <p class="gate-hint">폰 상태와 봇 제어 기능은 관리자 비밀번호를 입력한 뒤 쓸 수 있어요.</p>
</div>"""

ADMIN_PANEL_AUTH_HTML = """<div class="panel-head" data-admin-authenticated="1">
  <h2>🛡️ 관리 페이지</h2>
  <div class="panel-head-right">
    <span class="admin-badge" id="admin-badge">관리자</span>
    <form method="post" action="/logout" class="logout-form" id="logout-form">
      <button type="submit" class="btn-ghost">로그아웃</button>
    </form>
  </div>
</div>
<section class="stat-grid" aria-label="폰 상태">
  <article class="stat-card" id="battery-card">
    <h3>🔋 배터리</h3>
    <p class="big" id="battery-main">—</p>
    <div class="bar" aria-hidden="true"><span id="battery-bar"></span></div>
    <p class="sub" id="battery-sub">—</p>
    <p class="warn" id="battery-warn" hidden>⚠️ 배터리가 부족해요! 충전기를 꽂아 주세요.</p>
  </article>
  <article class="stat-card" id="ram-card">
    <h3>🧠 RAM</h3>
    <p class="big" id="ram-main">—</p>
    <div class="bar" aria-hidden="true"><span id="ram-bar"></span></div>
    <p class="sub" id="ram-sub">—</p>
  </article>
  <article class="stat-card" id="disk-card">
    <h3>💾 저장공간</h3>
    <p class="big" id="disk-main">—</p>
    <div class="bar" aria-hidden="true"><span id="disk-bar"></span></div>
    <p class="sub" id="disk-sub">—</p>
  </article>
  <article class="stat-card" id="shutdown-card">
    <h3>🕒 이전 꺼짐</h3>
    <p class="big" id="shutdown-text">—</p>
  </article>
</section>
<section class="card" aria-label="업데이트 허용 사용자">
  <div class="card-head"><h2>👥 업데이트 허용 사용자</h2></div>
  <p class="sub">이 사용자들은 디스코드에서 ?업데이트·?재시작·?상태를 쓸 수 있어요. (봇 주인 + 지정 인원)</p>
  <div id="allowed-users" class="chips"></div>
  <form class="allowed-add-form" id="allowed-user-form" autocomplete="off">
    <label class="sr-only" for="allowed-user-input">Discord ID 입력</label>
    <input id="allowed-user-input" class="notice-input allowed-add-input" type="text" inputmode="numeric" maxlength="25" placeholder="Discord ID 입력" aria-label="Discord ID 입력">
    <button type="submit" class="btn-white allowed-add-btn" id="allowed-user-add">+ 추가</button>
  </form>
</section>
<section class="card" aria-label="소식 작성">
  <div class="card-head"><h2>📢 소식 작성</h2><span class="count">관리자 공지 · 업데이트</span></div>
  <p class="sub">여기서 등록한 소식은 모두의 <b>소식</b> 탭 맨 위에 올라오고, 아직 안 본 사람에게는 <b>소식</b> 글자 옆 빨간 점으로 알려 줘요.</p>
  <form class="notice-form" id="notice-form">
    <label class="sr-only" for="notice-title">소식 제목</label>
    <input id="notice-title" class="notice-input" type="text" maxlength="80" placeholder="소식 제목 (예: 이번 주 서버 점검 안내)" autocomplete="off" required>
    <label class="sr-only" for="notice-body">소식 내용</label>
    <textarea id="notice-body" class="notice-textarea" maxlength="2000" placeholder="소식 내용을 적어 주세요. 줄바꿈도 그대로 보여요." required></textarea>
    <label class="notice-notify" for="notice-notify-discord">
      <input type="checkbox" id="notice-notify-discord" checked>
      <span>디스코드에도 알림 보내기</span>
    </label>
    <div class="notice-row">
      <label class="sr-only" for="notice-tag">소식 태그</label>
      <select id="notice-tag" class="select" aria-label="소식 태그">
        <option value="공지">공지</option>
        <option value="업데이트">업데이트</option>
      </select>
      <button type="submit" class="btn-white" id="notice-submit">등록</button>
    </div>
  </form>
  <div class="notice-list" id="notice-list"></div>
</section>
<section class="card" aria-label="봇 제어">
  <div class="card-head"><h2>⚙️ 봇 제어</h2></div>
  <div class="row" id="main-controls">
    <button type="button" class="btn-white" id="restart-btn">🔄 봇 재시작</button>
    <button type="button" class="btn-ghost" id="update-btn">⬇️ 업데이트</button>
    <span class="update-hint" id="update-hint" hidden>새 업데이트 있음</span>
  </div>
  <div class="confirm-box" id="confirm-box" hidden>
    <p id="confirm-text"></p>
    <div class="row">
      <button type="button" class="btn-white" id="confirm-yes">확인</button>
      <button type="button" class="btn-ghost" id="confirm-no">취소</button>
    </div>
  </div>
  <div class="update-status" id="update-status" hidden role="status" aria-live="polite">
    <p class="update-status-line" id="update-status-text"></p>
    <p class="update-status-detail" id="update-status-detail" hidden></p>
    <ul class="update-commits" id="update-commits" hidden></ul>
    <p class="update-status-time" id="update-status-time" hidden></p>
  </div>
  <p class="hint">업데이트는 깃허브에서 새 코드를 받아 적용한 뒤 봇을 재시작해요. 재시작·업데이트는 확인을 한 번 더 눌러야 실행돼요.</p>
</section>"""

ADMIN_STYLE_CSS = """#shutdown-card .big { font-size: clamp(14px, 1.8vw, 18px); font-weight: 700; line-height: 1.3; overflow-wrap: anywhere; word-break: break-word; }
.confirm-box { margin-top: 10px; padding: 12px 14px; border: 1px solid var(--danger); border-radius: 12px; background: var(--danger-bg); }
.confirm-box p { font-weight: 700; font-size: 0.92rem; }
.update-status { margin-top: 10px; padding: 10px 12px; border: 1px solid var(--border); border-radius: 12px; background: var(--card-2); }
.update-status.pending { border-color: rgba(255, 255, 255, 0.28); }
.update-status.ok { border-color: rgba(74, 222, 128, 0.45); }
.update-status.error { border-color: var(--danger); background: var(--danger-bg); }
.update-status-line { font-size: 0.9rem; font-weight: 700; }
.update-status-detail { margin-top: 4px; font-size: 0.82rem; color: var(--muted); word-break: break-word; }
.update-commits { margin: 6px 0 0; padding-left: 18px; font-size: 0.82rem; color: var(--muted); }
.update-commits li { margin: 2px 0; word-break: break-word; }
.update-status-time { margin-top: 4px; font-size: 0.75rem; color: var(--muted); }
/* Bot UI 13.4: 관리자 전용 새 업데이트 있음 — 업데이트 버튼 옆 작은 알약 */
.update-hint { display: inline-flex; align-items: center; gap: 5px; height: 26px; padding: 0 10px; border-radius: 999px; font-size: 0.72rem; font-weight: 800; white-space: nowrap; color: #ff6b62; background: rgba(255,59,48,0.14); border: 1px solid rgba(255,59,48,0.36); }
.update-hint::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: #ff3b30; flex: 0 0 6px; }
.update-hint[hidden] { display: none; }
[data-theme="light"] .update-hint { color: #d92d20; background: rgba(255,59,48,0.09); border-color: rgba(255,59,48,0.30); }
.notice-form { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
.notice-row { display: flex; gap: 8px; align-items: center; }
.notice-row .select { width: auto; min-width: 104px; }
.notice-row .btn-white { height: 38px; padding: 0 16px; }
.notice-notify { display: inline-flex; align-items: center; gap: 8px; align-self: flex-start; font-size: 0.8rem; font-weight: 700; color: var(--muted); cursor: pointer; user-select: none; }
.notice-notify input[type="checkbox"] { width: 17px; height: 17px; margin: 0; accent-color: #5865F2; cursor: pointer; }
.notice-input, .notice-textarea { width: 100%; background: var(--card-2); color: var(--text); border: 1px solid var(--border); border-radius: 10px; padding: 9px 11px; font-size: 0.86rem; font-family: inherit; }
.notice-input:focus, .notice-textarea:focus { outline: none; border-color: var(--border-strong); }
.notice-textarea { min-height: 82px; resize: vertical; line-height: 1.5; }
.notice-list { display: flex; flex-direction: column; gap: 6px; margin-top: 10px; }
.notice-item { display: flex; align-items: center; gap: 8px; padding: 9px 11px; border-radius: 10px; background: var(--card-2); border: 1px solid var(--border); }
.notice-item-meta { min-width: 0; flex: 1 1 auto; }
.notice-item-title { font-size: 0.84rem; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.notice-item-sub { font-size: 0.7rem; color: var(--muted); margin-top: 2px; }
.notice-item .btn-x { flex: 0 0 auto; width: auto; padding: 0 10px; font-size: 0.74rem; font-weight: 700; }
/* Bot UI 14.0: 업데이트 허용 사용자 — 닉네임 (ID) 칩 · 주인 배지 · × 해제 · Discord ID 인라인 추가 */
.allowed-add-form { display: flex; gap: 8px; align-items: center; margin-top: 10px; }
.allowed-add-input { flex: 1 1 auto; min-width: 0; }
.allowed-add-btn { flex: 0 0 auto; height: 38px; padding: 0 14px; white-space: nowrap; }
.allowed-chip { display: inline-flex; align-items: center; gap: 6px; padding: 5px 6px 5px 10px; border-radius: 999px; }
.allowed-chip-name { font-weight: 700; color: var(--text); }
.allowed-chip-id { font-size: 0.72rem; color: var(--muted-2); font-variant-numeric: tabular-nums; }
.allowed-owner-badge { padding: 1px 7px; border-radius: 999px; font-size: 0.66rem; font-weight: 800; color: #f59e0b; background: rgba(245,158,11,0.14); border: 1px solid rgba(245,158,11,0.32); }
.allowed-chip-x { appearance: none; border: 0; background: transparent; color: var(--muted-2); width: 22px; height: 22px; border-radius: 50%; cursor: pointer; font-size: 0.9rem; line-height: 1; display: inline-flex; align-items: center; justify-content: center; padding: 0; }
.allowed-chip-x:hover { color: var(--danger); background: var(--danger-bg); }
.allowed-chip-x:disabled { opacity: 0.25; cursor: default; }"""

ADMIN_SCRIPT_JS = """
  // 웹 업데이트 진행 단계·결과를 관리 페이지에 계속 보여 준다 (토스트처럼 사라지지 않는다)
  function renderLastUpdate(info) {
    var box = $("update-status");
    if (!box) { return; }
    if (!info || !info.status || info.status === "idle") {
      box.hidden = true;
      box.className = "update-status";
      return;
    }
    var status = String(info.status);
    var text = info.message || "";
    if (!text) {
      if (status === "fetching") { text = "업데이트 확인 중..."; }
      else if (status === "merging") { text = "새 버전 적용 중..."; }
      else if (status === "restarting") { text = "업데이트 완료 · 재시작 중..."; }
      else if (status === "up-to-date") { text = "이미 최신 버전이에요"; }
      else if (status === "updated") { text = "업데이트 완료"; }
      else if (status === "error") { text = "업데이트 실패"; }
    }
    box.hidden = false;
    box.className = "update-status" + (
      status === "error" ? " error" : ((status === "up-to-date" || status === "updated") ? " ok" : " pending")
    );
    setText("update-status-text", text);
    var detail = $("update-status-detail");
    if (detail) {
      var detailText = info.detail ? String(info.detail) : "";
      if (status === "error" && detailText) { detailText = "오류: " + detailText; }
      detail.textContent = detailText;
      detail.hidden = !detailText;
    }
    var list = $("update-commits");
    if (list) {
      list.replaceChildren();
      var commits = info.commits || [];
      commits.forEach(function (subject) {
        var li = document.createElement("li");
        li.textContent = String(subject);
        list.appendChild(li);
      });
      list.hidden = commits.length === 0;
    }
    var timeEl = $("update-status-time");
    if (timeEl) {
      var stamp = info.updated_at_text ? ("🕒 " + info.updated_at_text) : "";
      if (status === "updated" && info.version) {
        stamp = "Bot UI " + info.version + (stamp ? " · " + stamp : "");
      }
      timeEl.textContent = stamp;
      timeEl.hidden = !stamp;
    }
  }

  var pendingConfirm = null;

  // Bot UI 14.0: 업데이트 허용 사용자 — {id, name, is_owner} 객체·예전 ID 문자열 둘 다 받는다
  function normalizeAllowedUser(item) {
    if (item && typeof item === "object") {
      var id = String(item.id || "").trim();
      var name = String(item.name || "").trim() || id;
      return { id: id, name: name, is_owner: !!item.is_owner };
    }
    var rawId = String(item || "").trim();
    return { id: rawId, name: rawId, is_owner: false };
  }
  function allowedUsersKey(users) {
    return (users || []).map(function (item) {
      var u = normalizeAllowedUser(item);
      return u.id + ":" + u.name + ":" + (u.is_owner ? "1" : "0");
    }).join(",");
  }
  function renderAllowedUsers(users) {
    var allowedBox = $("allowed-users");
    if (!allowedBox) { return; }
    allowedBox.replaceChildren();
    var list = (users || []).map(normalizeAllowedUser).filter(function (u) { return !!u.id; });
    if (!list.length) {
      var none = document.createElement("span");
      none.className = "sub";
      none.textContent = "허용된 사용자가 없어요.";
      allowedBox.appendChild(none);
      return;
    }
    list.forEach(function (u) {
      var chip = document.createElement("span");
      chip.className = "chip allowed-chip" + (u.is_owner ? " is-owner" : "");
      chip.setAttribute("data-user-id", u.id);
      if (u.name && u.name !== u.id) {
        var nameEl = document.createElement("span");
        nameEl.className = "allowed-chip-name";
        nameEl.textContent = u.name;
        chip.appendChild(nameEl);
        var idEl = document.createElement("span");
        idEl.className = "allowed-chip-id";
        idEl.textContent = "(" + u.id + ")";
        chip.appendChild(idEl);
      } else {
        var rawEl = document.createElement("span");
        rawEl.className = "allowed-chip-name allowed-chip-id";
        rawEl.textContent = u.id;
        chip.appendChild(rawEl);
      }
      if (u.is_owner) {
        var badge = document.createElement("span");
        badge.className = "allowed-owner-badge";
        badge.textContent = "주인";
        chip.appendChild(badge);
      }
      var removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "allowed-chip-x";
      removeBtn.textContent = "×";
      removeBtn.title = u.is_owner ? "봇 주인은 해제할 수 없어요" : "허용 사용자 해제";
      removeBtn.setAttribute("aria-label", (u.is_owner ? "봇 주인 " : "") + u.id + " 허용 해제");
      removeBtn.hidden = u.is_owner;
      removeBtn.disabled = u.is_owner;
      if (!u.is_owner) {
        removeBtn.addEventListener("click", function () { removeAllowedUser(u.id, removeBtn); });
      }
      chip.appendChild(removeBtn);
      allowedBox.appendChild(chip);
    });
  }
  async function removeAllowedUser(userId, button) {
    if (!userId) { return; }
    if (button) { button.disabled = true; }
    try {
      var res = await fetch("/api/allowed-users/" + encodeURIComponent(userId), {
        method: "DELETE",
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      });
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (!res.ok || body.ok === false) {
        showToast(body.error || "허용 사용자를 해제하지 못했어요.", "error");
        if (button) { button.disabled = false; }
        return;
      }
      showToast(body.message || "✅ 허용 사용자를 해제했어요.", "ok");
      if (body.status) { applyStatus(body.status); }
      else if (typeof refreshStatus === "function") { refreshStatus(true); }
    } catch (err) {
      showToast("서버에 연결하지 못했어요.", "error");
      if (button) { button.disabled = false; }
    }
  }
  async function addAllowedUser(rawId, inputEl, button) {
    var userId = String(rawId || "").trim();
    if (!/^\\d{1,25}$/.test(userId)) {
      showToast("숫자로 된 Discord 사용자 ID를 입력해 주세요.", "error");
      if (inputEl) { inputEl.focus(); }
      return;
    }
    if (button) { button.disabled = true; }
    try {
      var res = await fetch("/api/allowed-users", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify({ user_id: userId })
      });
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (!res.ok || body.ok === false) {
        showToast(body.error || "허용 사용자를 추가하지 못했어요.", "error");
        return;
      }
      showToast(body.message || "✅ 허용 사용자를 추가했어요.", "ok");
      if (inputEl) { inputEl.value = ""; }
      if (body.status) { applyStatus(body.status); }
      else if (typeof refreshStatus === "function") { refreshStatus(true); }
    } catch (err) {
      showToast("서버에 연결하지 못했어요.", "error");
    } finally {
      if (button) { button.disabled = false; }
    }
  }
  function initAllowedUsersForm() {
    var form = $("allowed-user-form");
    if (!form) { return; }
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      addAllowedUser($("allowed-user-input") ? $("allowed-user-input").value : "", $("allowed-user-input"), $("allowed-user-add"));
    });
  }

  var adminPartsRenderKey = "";
  function applyAdminParts(data) {
    if (data.authenticated !== true) { return; }
    var bat = data.battery || {};
    var ram = data.ram || {};
    var disk = data.disk || {};
    // Bot UI 13.2: 관리 카드 값이 그대로면 DOM(허용 사용자 칩·바·업데이트 목록)을 다시 그리지 않는다
    var adminPartsKey = [
      JSON.stringify(data.last_update || null),
      data.update_available ? "1" : "0", data.latest_commit_short || "", data.remote_version || "",
      data.last_shutdown_text || "",
      bat.available ? "1" : "0", bat.low ? "1" : "0", String(bat.capacity), bat.status_label || "", String(bat.temp_c), bat.text || "",
      ram.available ? "1" : "0", String(ram.percent), ram.text || "",
      disk.available ? "1" : "0", String(disk.free_gb), String(disk.used_percent), String(disk.total_gb),
      allowedUsersKey(data.allowed_users)
    ].join("|");
    if (adminPartsKey === adminPartsRenderKey) { return; }
    adminPartsRenderKey = adminPartsKey;
    renderLastUpdate(data.last_update);
    var updateHint = $("update-hint");
    if (updateHint) {
      var hasUpdate = data.update_available === true;
      // Bot UI 15.4: 해시(799ea4b) 대신 새 버전(● 새 업데이트 있음 · v15.4)을 보여 준다 — 버전을 못 읽을 때만 짧은 해시로 폴백
      var updateTag = "";
      if (hasUpdate) {
        if (data.remote_version) { updateTag = "v" + data.remote_version; }
        else if (data.latest_commit_short) { updateTag = data.latest_commit_short; }
      }
      var hintText = "새 업데이트 있음" + (updateTag ? (" · " + updateTag) : "");
      if (updateHint.textContent !== hintText) { updateHint.textContent = hintText; }
      if (updateHint.hidden !== !hasUpdate) { updateHint.hidden = !hasUpdate; }
    }
    setText("shutdown-text", data.last_shutdown_text);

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
        var warn = $("battery-warn");
        if (warn) { warn.hidden = !bat.low; }
      } else {
        batteryCard.classList.remove("low");
        setText("battery-main", "—");
        setBar("battery-bar", null);
        setText("battery-sub", "배터리 정보를 읽지 못했어요");
        var warnElse = $("battery-warn");
        if (warnElse) { warnElse.hidden = true; }
      }
    }

    if (ram.available) {
      setText("ram-main", (ram.percent === null || ram.percent === undefined) ? "—" : ram.percent + "%");
      setBar("ram-bar", ram.percent);
      setText("ram-sub", ram.text || "—");
    } else {
      setText("ram-main", "—");
      setBar("ram-bar", null);
      setText("ram-sub", "메모리 정보를 읽지 못했어요");
    }

    if (disk.available) {
      setText("disk-main", (disk.free_gb === null || disk.free_gb === undefined) ? "—" : "여유 " + disk.free_gb + " GB");
      setBar("disk-bar", disk.used_percent);
      setText("disk-sub", "전체 " + fmtText(disk.total_gb) + " GB · " + fmtText(disk.used_percent) + "% 사용");
    } else {
      setText("disk-main", "—");
      setBar("disk-bar", null);
      setText("disk-sub", "저장공간 정보를 읽지 못했어요");
    }

    var allowedBox = $("allowed-users");
    if (allowedBox) {
      renderAllowedUsers(data.allowed_users || []);
    }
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
      // 확인을 누른 즉시 "확인 중..." 상태를 박스에 띄우고, 결과는 폴링으로 계속 받아 보여 준다
      renderLastUpdate({ status: "fetching", message: "업데이트 확인 중..." });
      setSync("업데이트를 진행하고 있어요. 잠시만 기다려 주세요…", false);
      return true;
    }
    return false;
  }
  // Bot UI 12.0 — 관리자 소식 작성·삭제 (.notices.json)
  function renderNoticeManager(entries) {
    var list = $("notice-list");
    if (!list) { return; }
    list.replaceChildren();
    var custom = (entries || []).filter(function (entry) { return entry && entry.custom; });
    if (!custom.length) {
      var empty = document.createElement("p");
      empty.className = "sub";
      empty.textContent = "아직 관리자가 등록한 소식이 없어요.";
      list.appendChild(empty);
      return;
    }
    custom.forEach(function (entry) {
      var item = document.createElement("div");
      item.className = "notice-item";
      var meta = document.createElement("div");
      meta.className = "notice-item-meta";
      var title = document.createElement("div");
      title.className = "notice-item-title";
      title.textContent = (entry.tag ? "[" + entry.tag + "] " : "") + (entry.title || "");
      meta.appendChild(title);
      var sub = document.createElement("div");
      sub.className = "notice-item-sub";
      sub.textContent = (entry.date_text || entry.date || "");
      meta.appendChild(sub);
      item.appendChild(meta);
      var del = document.createElement("button");
      del.type = "button";
      del.className = "btn-x";
      del.textContent = "삭제";
      del.title = "소식 삭제";
      del.setAttribute("aria-label", "소식 삭제");
      del.addEventListener("click", function () { deleteNotice(entry.id, del); });
      item.appendChild(del);
      list.appendChild(item);
    });
  }
  async function refreshNoticeManager() {
    try {
      var res = await fetch("/api/changelog", { credentials: "same-origin", headers: { "Accept": "application/json" } });
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (body && Array.isArray(body.entries)) {
        renderNoticeManager(body.entries);
        if (typeof window.__botuiApplyNews === "function") { window.__botuiApplyNews(body.entries); }
      }
    } catch (err) {}
  }
  async function deleteNotice(noticeId, button) {
    if (!noticeId) { return; }
    if (button) { button.disabled = true; }
    try {
      var res = await fetch("/api/notices/" + encodeURIComponent(noticeId), {
        method: "DELETE",
        credentials: "same-origin",
        headers: { "Accept": "application/json" }
      });
      var body = {};
      try { body = await res.json(); } catch (err) { body = {}; }
      if (!res.ok || body.ok === false) {
        showToast(body.error || "소식을 삭제하지 못했어요.", "error");
        if (button) { button.disabled = false; }
        return;
      }
      showToast(body.message || "🗑️ 소식을 삭제했어요.", "ok");
      if (Array.isArray(body.entries)) {
        renderNoticeManager(body.entries);
        if (typeof window.__botuiApplyNews === "function") { window.__botuiApplyNews(body.entries); }
      }
    } catch (err) {
      showToast("서버에 연결하지 못했어요.", "error");
      if (button) { button.disabled = false; }
    }
  }
  function initNoticeManager() {
    var form = $("notice-form");
    if (!form) { return; }
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var titleEl = $("notice-title");
      var bodyEl = $("notice-body");
      var tagEl = $("notice-tag");
      var notifyEl = $("notice-notify-discord");
      var submitBtn = $("notice-submit");
      var title = titleEl ? titleEl.value.trim() : "";
      var text = bodyEl ? bodyEl.value.trim() : "";
      var tag = tagEl ? tagEl.value : "공지";
      var notifyDiscord = notifyEl ? !!notifyEl.checked : true;
      if (!title) { showToast("소식 제목을 입력해 주세요.", "error"); if (titleEl) { titleEl.focus(); } return; }
      if (!text) { showToast("소식 내용을 입력해 주세요.", "error"); if (bodyEl) { bodyEl.focus(); } return; }
      if (submitBtn) { submitBtn.disabled = true; }
      try {
        var res = await fetch("/api/notices", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "Accept": "application/json" },
          body: JSON.stringify({ title: title, body: text, tag: tag, notify_discord: notifyDiscord })
        });
        var data = {};
        try { data = await res.json(); } catch (err) { data = {}; }
        if (!res.ok || data.ok === false) {
          showToast(data.error || "소식을 등록하지 못했어요.", "error");
          return;
        }
        if (notifyDiscord && data.discord_notified === false && data.discord_notify_error) {
          showToast("소식은 등록했어요. 디스코드 알림 실패: " + data.discord_notify_error, "error");
        } else {
          showToast(data.message || "📢 소식을 등록했어요.", "ok");
        }
        if (titleEl) { titleEl.value = ""; }
        if (bodyEl) { bodyEl.value = ""; }
        if (Array.isArray(data.entries)) {
          renderNoticeManager(data.entries);
          if (typeof window.__botuiApplyNews === "function") { window.__botuiApplyNews(data.entries); }
        }
      } catch (err) {
        showToast("서버에 연결하지 못했어요.", "error");
      } finally {
        if (submitBtn) { submitBtn.disabled = false; }
      }
    });
    refreshNoticeManager();
  }

  function initAdminParts() {
    initNoticeManager();
    initAllowedUsersForm();
    $("restart-btn").addEventListener("click", function () { openConfirm("restart"); });
    $("update-btn").addEventListener("click", function () { openConfirm("update"); });
    $("confirm-no").addEventListener("click", closeConfirm);
    $("confirm-yes").addEventListener("click", function () {
      var action = pendingConfirm;
      closeConfirm();
      if (action) { sendAction({ action: action }); }
    });
    var logoutForm = $("logout-form");
    if (logoutForm) {
      logoutForm.addEventListener("submit", async function (ev) {
        ev.preventDefault();
        try {
          await fetch("/logout", { method: "POST", credentials: "same-origin", redirect: "manual" });
          window.location.href = "/";
        } catch (err) {
          logoutForm.submit();
        }
      });
    }
  }
"""


# Bot UI 12.1 — Discord OAuth2 로그인 전용 전체 화면 (#login-gate)
LOGIN_GATE_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="dark light">
<meta name="theme-color" content="#0b0b0c">
<meta name="robots" content="noindex, nofollow">
<title>__BOT_NAME__ · Discord 로그인</title>
<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/variable/pretendardvariable-dynamic-subset.min.css">
<script>
(function () {
  "use strict";
  try {
    var saved = window.localStorage.getItem("botui_theme") || "dark";
    var pref = (saved === "light" || saved === "system") ? saved : "dark";
    var resolved = pref;
    if (pref === "system") {
      resolved = (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) ? "light" : "dark";
    }
    document.documentElement.setAttribute("data-theme", resolved);
    document.documentElement.setAttribute("data-theme-pref", pref);
  } catch (err) {
    document.documentElement.setAttribute("data-theme", "dark");
    document.documentElement.setAttribute("data-theme-pref", "dark");
  }
})();
</script>
<style>
:root {
  color-scheme: dark;
  --bg: #0b0b0c;
  --surface-card: rgba(24,24,27,0.86);
  --text: #f5f5f7;
  --muted: #9b9ba3;
  --muted-2: #6f6f78;
  --border: rgba(255,255,255,0.08);
  --border-strong: rgba(255,255,255,0.16);
  --avatar-bg: linear-gradient(135deg, #2b2b31, #18181b);
  --shadow: 0 18px 48px rgba(0,0,0,0.52);
  --login-glow: rgba(88,101,242,0.24);
  --login-glow-2: rgba(124,58,237,0.14);
}
[data-theme="light"] {
  color-scheme: light;
  --bg: #eef2f8;
  --surface-card: rgba(255,255,255,0.86);
  --text: #0f172a;
  --muted: #475569;
  --muted-2: #64748b;
  --border: rgba(15,23,42,0.09);
  --border-strong: rgba(15,23,42,0.18);
  --avatar-bg: linear-gradient(135deg, #e2e8f0, #f8fafc);
  --shadow: 0 18px 48px rgba(15,23,42,0.12);
  --login-glow: rgba(88,101,242,0.16);
  --login-glow-2: rgba(168,85,247,0.10);
}
[data-theme="light"] body { background: linear-gradient(145deg, #e7edf6 0%, #eef2f8 50%, #e4e9f2 100%) fixed; }
/* Bot UI 14.2: 로그인 게이트 풀스크린 고정 그라데이션 제거 — 단색 배경 (GPU 0%) */
[data-theme="light"] body { background: #eef2f8; }
[data-theme="light"] .login-card { background: var(--surface-card); border-color: rgba(15,23,42,0.09); box-shadow: inset 0 1px 0 rgba(255,255,255,0.95), 0 18px 48px rgba(15,23,42,0.12); }
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; min-height: 100vh; min-height: 100dvh; background: var(--bg); color: var(--text);
  font-family: "Pretendard Variable", Pretendard, -apple-system, BlinkMacSystemFont, "Segoe UI", "Apple SD Gothic Neo", "Noto Sans KR", sans-serif;
  -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale;
  line-height: 1.45; overflow-x: hidden; -webkit-text-size-adjust: 100%;
}
button { font-family: inherit; }
.login-gate {
  position: relative; isolation: isolate; min-height: 100vh; min-height: 100dvh;
  display: flex; align-items: center; justify-content: center;
  padding: 76px 20px 44px;
}
.login-gate::before {
  content: ""; position: fixed; inset: 0; z-index: -1; pointer-events: none;
  /* Bot UI 14.2: 100vw×100vh 를 덮던 거대 방사형 그라데이션 2겹을 제거 — 풀스크린 합성 비용 0 의 단색 배경만 둔다 */
  background: var(--bg);
}
.login-theme-toggle {
  position: fixed; top: calc(14px + env(safe-area-inset-top, 0px)); right: calc(14px + env(safe-area-inset-right, 0px)); z-index: 2;
  appearance: none; display: inline-flex; align-items: center; gap: 6px; min-height: 36px; padding: 0 12px;
  border-radius: 999px; border: 1px solid var(--lg-border, var(--border)); background: var(--lg-bg, var(--surface-card)); color: var(--text);
  font-size: 0.78rem; font-weight: 700; cursor: pointer; box-shadow: inset 0 1px 0 rgba(255,255,255,0.34), 0 4px 12px rgba(0,0,0,0.18);
  touch-action: manipulation; -webkit-tap-highlight-color: transparent;
}
.login-theme-toggle:hover { color: var(--text); border-color: var(--border-strong); }
.login-theme-toggle:focus-visible { outline: 2px solid #5865F2; outline-offset: 2px; }
.login-card {
  width: min(100%, 392px); display: flex; flex-direction: column; align-items: center; text-align: center;
  padding: 36px 28px 28px; border-radius: 24px; border: 1px solid var(--border);
  background: var(--surface-card);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.28), inset 0 -1px 0 rgba(255,255,255,0.05), var(--shadow);
}
.login-avatar {
  width: 76px; height: 76px; flex: 0 0 76px; border-radius: 50%; overflow: hidden;
  display: flex; align-items: center; justify-content: center; font-size: 32px;
  background: var(--avatar-bg); border: 1px solid var(--border-strong);
}
.login-avatar img { width: 100%; height: 100%; object-fit: cover; display: block; }
.login-brand { display: flex; align-items: center; justify-content: center; gap: 8px; margin-top: 16px; min-width: 0; }
.login-name { font-size: 1.38rem; font-weight: 800; letter-spacing: -0.02em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%; }
.login-version {
  flex: 0 0 auto; font-size: 0.68rem; font-weight: 800; padding: 2px 8px; border-radius: 999px;
  background: rgba(255,255,255,0.09); border: 1px solid var(--border); color: var(--text); white-space: nowrap;
}
[data-theme="light"] .login-version { background: rgba(17,18,20,0.06); }
.login-subtitle { margin: 10px 0 24px; color: var(--muted); font-size: 0.92rem; line-height: 1.6; word-break: keep-all; }
.login-discord-btn {
  appearance: none; display: inline-flex; align-items: center; justify-content: center; gap: 9px;
  width: 100%; min-height: 50px; padding: 0 18px; border-radius: 14px;
  background: linear-gradient(135deg, rgba(255,255,255,0.24) 0%, rgba(255,255,255,0.06) 48%, rgba(255,255,255,0.14) 100%), #5865F2; color: #ffffff; font-size: 0.95rem; font-weight: 800; text-decoration: none;
  border: 1px solid rgba(255,255,255,0.24);
  box-shadow: inset 0 1px 0 rgba(255,255,255,0.34), inset 0 -1px 0 rgba(255,255,255,0.08), inset 0 0 0 1px rgba(255,255,255,0.08), 0 12px 28px rgba(88,101,242,0.32); transition: transform 0.15s ease, filter 0.15s ease;
  touch-action: manipulation; -webkit-tap-highlight-color: transparent;
}
.login-discord-btn:hover { filter: brightness(1.08); transform: translateY(-1px); }
.login-discord-btn:active { transform: translateY(0); }
.login-discord-btn:focus-visible { outline: 3px solid rgba(88,101,242,0.5); outline-offset: 2px; }
.login-discord-btn svg { width: 20px; height: 20px; flex: 0 0 20px; }
.login-foot { margin-top: 18px; font-size: 0.72rem; color: var(--muted-2); }
@media (max-width: 480px) {
  .login-gate { padding: 68px 16px 32px; }
  .login-card { padding: 30px 20px 24px; border-radius: 20px; }
  .login-avatar { width: 68px; height: 68px; flex-basis: 68px; font-size: 28px; }
  .login-name { font-size: 1.25rem; }
  .login-subtitle { font-size: 0.86rem; margin-bottom: 20px; }
  .login-discord-btn { min-height: 48px; font-size: 0.92rem; }
}
@media (max-height: 430px) {
  .login-gate { align-items: flex-start; padding-top: 58px; }
  .login-card { padding: 20px 22px 18px; }
  .login-avatar { width: 56px; height: 56px; flex-basis: 56px; font-size: 24px; }
  .login-brand { margin-top: 10px; }
  .login-subtitle { margin: 6px 0 14px; }
  .login-foot { margin-top: 10px; }
}
</style>
</head>
<body>
<main class="login-gate" id="login-gate" aria-label="Discord 로그인">
  <button type="button" class="login-theme-toggle" id="login-theme-toggle" aria-label="테마 전환">☀️ 라이트</button>
  <section class="login-card" aria-labelledby="login-bot-name">
    <div class="login-avatar" id="login-bot-avatar" aria-hidden="true">__AVATAR_INNER__</div>
    <div class="login-brand">
      <span class="login-name" id="login-bot-name">__BOT_NAME__</span>
      <span class="login-version">__VERSION_BADGE__</span>
    </div>
    <p class="login-subtitle">Discord 계정으로 로그인하면 내 서버와 음악을 바로 제어할 수 있어요.</p>
    <a class="login-discord-btn" id="discord-login-cta" href="/api/auth/login">
      <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M20.317 4.37a19.79 19.79 0 00-4.885-1.515.074.074 0 00-.079.037c-.21.375-.444.864-.608 1.25a18.27 18.27 0 00-5.487 0 12.64 12.64 0 00-.617-1.25.077.077 0 00-.079-.037A19.736 19.736 0 003.677 4.37a.07.07 0 00-.032.027C.533 9.046-.32 13.58.099 18.057a.082.082 0 00.031.057 19.9 19.9 0 005.993 3.03.078.078 0 00.084-.028 14.09 14.09 0 001.226-1.994.076.076 0 00-.041-.106 13.107 13.107 0 01-1.872-.892.077.077 0 01-.008-.128 10.2 10.2 0 00.372-.292.074.074 0 01.077-.01c3.928 1.793 8.18 1.793 12.062 0a.074.074 0 01.078.01c.12.098.246.198.373.292a.077.077 0 01-.006.127 12.299 12.299 0 01-1.873.892.077.077 0 00-.041.107c.36.698.772 1.362 1.225 1.993a.076.076 0 00.084.028 19.839 19.839 0 006.002-3.03.077.077 0 00.032-.054c.5-5.177-.838-9.674-3.549-13.66a.061.061 0 00-.031-.03zM8.02 15.33c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.956-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.956 2.418-2.157 2.418zm7.975 0c-1.183 0-2.157-1.085-2.157-2.419 0-1.333.955-2.419 2.157-2.419 1.21 0 2.176 1.096 2.157 2.42 0 1.333-.946 2.418-2.157 2.418z"/></svg>
      <span>Discord로 로그인</span>
    </a>
    <p class="login-foot">Bot UI <span>__VERSION_BADGE__</span></p>
  </section>
</main>
<script>
(function () {
  "use strict";
  var root = document.documentElement;
  var toggle = document.getElementById("login-theme-toggle");
  function currentTheme() { return root.getAttribute("data-theme") === "light" ? "light" : "dark"; }
  function syncToggle() {
    if (!toggle) { return; }
    var light = currentTheme() === "light";
    toggle.textContent = light ? "🌙 다크" : "☀️ 라이트";
    toggle.setAttribute("aria-label", light ? "다크 테마로 전환" : "라이트 테마로 전환");
    toggle.setAttribute("aria-pressed", light ? "true" : "false");
  }
  syncToggle();
  if (toggle) {
    toggle.addEventListener("click", function () {
      var next = currentTheme() === "light" ? "dark" : "light";
      root.setAttribute("data-theme", next);
      root.setAttribute("data-theme-pref", next);
      try { window.localStorage.setItem("botui_theme", next); } catch (err) {}
      var meta = document.querySelector('meta[name="theme-color"]');
      if (meta) { meta.setAttribute("content", next === "light" ? "#eef2f8" : "#0b0b0c"); }
      syncToggle();
    });
  }
})();
</script>
</body>
</html>
"""


def render_login_gate_html(
    version_text: str,
    *,
    bot_name: str = "Bot UI",
    avatar_url: Optional[str] = None,
) -> str:
    """Discord OAuth2 로그인 전에 보여 주는 전체 화면 로그인 게이트 HTML.

    대시보드 DOM(.app · .player-bar · .mobile-tabbar · .mini-player) 없이 깔끔한
    로그인 카드만 그린다. `version_text` 는 `render_dashboard_html` 와 같이 이미
    html.escape 된 값이다.
    """
    version_core = version_text.rsplit(" ", 1)[-1] if " " in version_text else version_text
    badge = "v" + version_core
    safe_bot_name = html.escape(str(bot_name).strip()) if str(bot_name or "").strip() else "Bot UI"
    safe_avatar_url = _safe_http_url(str(avatar_url or "")) or ""
    if safe_avatar_url:
        avatar_inner = f'<img src="{html.escape(safe_avatar_url, quote=True)}" alt="">'
    else:
        avatar_inner = '<span aria-hidden="true">🎵</span>'
    return (
        LOGIN_GATE_HTML
        .replace("__BOT_NAME__", safe_bot_name)
        .replace("__VERSION_BADGE__", badge)
        .replace("__AVATAR_INNER__", avatar_inner)
    )


# Bot UI 14.2: 사이드바 "이 대시보드에서 할 수 있는 것" 안내 문구 — 공개 화면에는 관리자 전용 하드웨어·제어 문구를 넣지 않는다
SIDE_GUIDE_ITEMS_ADMIN = (
    '<li><b>뮤직</b><span>노래 검색·추가 · 재생/일시정지 · 스킵 · 볼륨 · 대기열</span></li>'
    '<li><b>소식</b><span>버전별 업데이트 내역 · 관리자 공지</span></li>'
    '<li><b>상태</b><span>72시간 가동률 · 연속 가동 시간 · 핑</span></li>'
    '<li><b>관리</b><span>배터리 · RAM · 저장공간 · 봇 재시작 · 업데이트 · 허용 사용자 (관리자)</span></li>'
)
SIDE_GUIDE_ITEMS_PUBLIC = (
    '<li><b>뮤직</b><span>노래 검색·추가 · 재생/일시정지 · 스킵 · 볼륨 · 대기열</span></li>'
    '<li><b>소식</b><span>버전별 업데이트 내역 · 공지</span></li>'
    '<li><b>상태</b><span>72시간 가동률 · 연속 가동 시간 · 핑</span></li>'
    '<li><b>관리</b><span>관리자 비밀번호로 로그인하면 서버 상태와 봇 제어 기능이 열려요</span></li>'
)


def render_dashboard_html(
    version_text: str, *, authenticated: bool, bot_name: str = "Bot UI"
) -> str:
    """대시보드 HTML 을 만든다 (`version_text` 는 이미 html.escape 된 값).

    `bot_name` 은 디스코드 봇의 실제 표시 이름(예: `리마인`)이며, 비어 있거나 봇이 아직
    로그인 전(`bot.user is None`)이면 `Bot UI` 로 폴백한다. 제목·사이드바·모바일 헤더에
    서버 렌더 초기값으로 넣고, 이후 `/api/status` 응답(`bot_name`)으로 계속 맞춘다.

    공개 화면은 뮤직 대시보드(검색·담기·재생 제어·대기열·볼륨)를 열고, `상태`·`관리 페이지`
    탭에는 관리자 비밀번호 로그인 게이트만 넣는다. 관리자로 로그인하면 상태 카드(핑·업타임·
    음성 연결)와 폰 상태(배터리·RAM·저장공간·이전 꺼짐)·허용 사용자·봇 제어(재시작·업데이트)
    가 들어간 전체 화면을 보여 준다. 공개 화면 HTML 에는 관리자 전용 카드·스크립트 조각이
    아예 들어가지 않는다.
    """
    version_core = version_text.rsplit(" ", 1)[-1] if " " in version_text else version_text
    badge = "v" + version_core
    safe_bot_name = html.escape(str(bot_name).strip()) if str(bot_name or "").strip() else "Bot UI"
    if authenticated:
        replacements = {
            "__BOT_NAME__": safe_bot_name,
            "__VERSION_BADGE__": badge,
            "__STATUS_PANEL__": STATUS_PANEL_HTML,
            "__ADMIN_PANEL__": ADMIN_PANEL_AUTH_HTML,
            "__ADMIN_STYLE__": ADMIN_STYLE_CSS,
            "__ADMIN_SCRIPT__": ADMIN_SCRIPT_JS,
            "__SIDE_GUIDE_ITEMS__": SIDE_GUIDE_ITEMS_ADMIN,
        }
    else:
        replacements = {
            "__BOT_NAME__": safe_bot_name,
            "__VERSION_BADGE__": badge,
            "__STATUS_PANEL__": STATUS_PANEL_HTML,
            "__ADMIN_PANEL__": GATE_ADMIN_HTML,
            "__ADMIN_STYLE__": "",
            "__ADMIN_SCRIPT__": "",
            "__SIDE_GUIDE_ITEMS__": SIDE_GUIDE_ITEMS_PUBLIC,
        }
    page = DASHBOARD_PAGE_HTML
    for token, value in replacements.items():
        page = page.replace(token, value)
    return page

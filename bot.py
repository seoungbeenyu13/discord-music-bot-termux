#!/usr/bin/env python3
"""🎵 폰(Termux)에서 돌리는 가벼운 디스코드 유튜브 노래봇.

Python + discord.py[voice] + yt-dlp + ffmpeg 만으로 동작합니다.
Java/Lavalink 없이 한 대의 안드로이드 폰에서 RAM과 배터리를 아끼는 구성입니다.
"""

import array
import asyncio
import copy
import difflib
import enum
import html
import inspect
import json
import logging
import math
import os
import platform
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

import web_dashboard

load_dotenv()

# ---------------------------------------------------------------------------
# 설정 (값은 .env 파일에서 바꿀 수 있어요)
# ---------------------------------------------------------------------------
TOKEN = (os.getenv("DISCORD_TOKEN") or "").strip()
GUILD_ID_RAW = (os.getenv("GUILD_ID") or "").strip()


def resolve_bot_prefix(environ=None) -> str:
    """명령 접두사를 환경변수에서 읽는다. (기본: ?)

    Termux는 설치 경로를 PREFIX 환경변수(/data/data/com.termux/files/usr)에 넣기 때문에
    봇 명령 접두사는 BOT_PREFIX 에서만 읽고, PREFIX 는 절대 사용하지 않는다.
    """
    env = os.environ if environ is None else environ
    return (env.get("BOT_PREFIX") or "?").strip() or "?"


BOT_PREFIX = resolve_bot_prefix()
LOG_LEVEL = (os.getenv("LOG_LEVEL") or "INFO").upper()
COOKIES_FILE = (os.getenv("YTDL_COOKIES_FILE") or "").strip()

# 봇 코드가 있는 폴더 (?업데이트 의 git 작업 디렉토리)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Bot UI 이름·버전 (VERSION 파일: 자잘한 패치 +0.1(.5까지), 큰 기능 업데이트 +1.0)
BOT_UI_NAME = "Bot UI"
DEFAULT_BOT_UI_VERSION = "17.4"
VERSION_FILE = os.path.join(BASE_DIR, "VERSION")


def _to_script_text(text: str) -> str:
    """ASCII 영문자를 수학 볼드 스크립트(𝓑𝓸𝓽)로 바꾼다. 한글·공백·기호는 그대로 둔다."""
    chars: List[str] = []
    for ch in text or "":
        if "A" <= ch <= "Z":
            chars.append(chr(0x1D4D0 + ord(ch) - ord("A")))
        elif "a" <= ch <= "z":
            chars.append(chr(0x1D4EA + ord(ch) - ord("a")))
        else:
            chars.append(ch)
    return "".join(chars)


def _to_bold_digits(text: str) -> str:
    """ASCII 숫자 0~9를 수학 볼드 숫자(𝟎~𝟗)로 바꾼다. 점·공백 등은 그대로 둔다."""
    chars: List[str] = []
    for ch in text or "":
        if "0" <= ch <= "9":
            chars.append(chr(0x1D7CE + ord(ch) - ord("0")))
        else:
            chars.append(ch)
    return "".join(chars)


# 환영 메시지용 필기체풍 표기 (𝓑𝓸𝓽 𝓤𝓘) — 바꾸려면 이 한 줄만 고치면 된다.
BOT_UI_DISPLAY_NAME = _to_script_text(BOT_UI_NAME)


def load_bot_ui_version(path: Optional[str] = None) -> str:
    """`VERSION` 파일에서 Bot UI 버전을 읽는다. 없거나 비어 있으면 기본값(17.4)."""
    target = path or VERSION_FILE
    try:
        with open(target, "r", encoding="utf-8") as fh:
            version = fh.read().strip()
    except (OSError, ValueError, TypeError):
        return DEFAULT_BOT_UI_VERSION
    return version or DEFAULT_BOT_UI_VERSION


def format_bot_ui_version(version: Optional[str] = None) -> str:
    """`Bot UI 17.4` 처럼 평문 버전 표기를 만든다 (?상태·?도움말 용)."""
    ver = (version or "").strip() or load_bot_ui_version()
    return f"{BOT_UI_NAME} {ver}"


def format_bot_ui_brand(version: Optional[str] = None) -> str:
    """`𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*` 처럼 스타일을 입힌 Bot UI 버전 표기를 만든다 (?버전 용)."""
    ver = (version or "").strip() or load_bot_ui_version()
    return f"{BOT_UI_DISPLAY_NAME} *{_to_bold_digits(ver)}*"


def format_startup_greeting(version: Optional[str] = None) -> str:
    """봇 시작 환영 메시지. 예: `환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟑.𝟎*`"""
    ver = (version or "").strip() or load_bot_ui_version()
    return f"환영합니다 {format_bot_ui_brand(ver)}"


def resolve_bot_owner_id(environ=None) -> int:
    """`?업데이트` 를 허용할 디스코드 사용자 ID 를 환경변수 BOT_OWNER_ID 에서 읽는다.

    비어 있거나 숫자가 아니면 0을 돌려주고, 그때는 discord.py 의 `is_owner()`
    (봇 토큰 계정의 주인)로 판단한다.
    """
    env = os.environ if environ is None else environ
    raw = (env.get("BOT_OWNER_ID") or "").strip()
    return int(raw) if raw.isdigit() else 0


BOT_OWNER_ID = resolve_bot_owner_id()
UPDATE_TIMEOUT_SECONDS = 30.0          # git fetch/merge 최대 대기 시간(초)
UPDATE_COMMIT_TIMEOUT_SECONDS = 10.0   # git log·rev-parse 최대 대기 시간(초)
UPDATE_NOTES_MAX_LINES = 5            # 업데이트 완료 메시지에 보여 줄 내용 줄 수
UPDATE_NOTE_MAX_LENGTH = 70           # 업데이트 내용 한 줄 최대 길이
UPDATE_REASON_MAX_LENGTH = 100        # 커밋 본문 `사유:` 줄 최대 길이
# 커밋 본문에서 `사유: ...` 로 시작하는 줄을 찾을 때 쓰는 접두사 (대소문자 구분)
UPDATE_REASON_PREFIX = "사유:"
# git log 레코드/필드 구분자: 제목·본문에 절대 겹치지 않는 제어문자
UPDATE_RECORD_SEPARATOR = "\x1e"
UPDATE_FIELD_SEPARATOR = "\x1f"
UPDATE_LOG_PRETTY_FORMAT = "%s%x1f%b%x1e"
# ?최근 업데이트 내용 에서 보여 줄 최근 커밋 제목 수 (성빈 님 요청: 제일 최근에 있었던 내용 3개)
RECENT_UPDATE_DEFAULT_LIMIT = 3
RECENT_UPDATE_EMPTY_MESSAGE = "최근 업데이트 내역을 불러오지 못했어요."
RECENT_UPDATE_SPACED_TERMS = {
    "최근업데이트내용",
    "최근업데이트",
    "최근패치노트",
    "패치노트",
    "업데이트내용",
    "changelog",
}

COLOR_PLAYING = 0x5865F2
COLOR_IDLE = 0x95A5A6

MAX_SEARCH_RESULTS = 5  # `ytsearch5:검색어`처럼 여러 곡을 요청했을 때의 최대 개수
MAX_QUEUE_LINES = 10    # 대기열 임베드에 보여 줄 최대 곡 수 (초과분은 `...외 N곡`)
MAX_PLAYLIST_TRACKS = 100  # 플레이리스트 URL에서 한 번에 가져올 최대 곡 수 (무한 Mix 방지)

VOLUME_MIN = 0          # 볼륨 최소 (%)
VOLUME_MAX = 100        # 볼륨 최대 (%)
VOLUME_STEP = 10        # 버튼 한 번에 바뀌는 볼륨 (%)
VOLUME_RANGE_ERROR = "0~100 사이의 숫자를 입력해 주세요."

# ── Bot UI 14.4: 크로스페이드 (삼성 뮤직풍 곡 간 전환) ──────────────────
# 곡이 끝나기 직전 crossfade_seconds 동안 다음 곡을 미리 겹쳐 부드럽게 전환한다.
# 0 = 끔(즉시 컷) · 1~10초 · 기본 3초 · .bot_status.json 에 저장되어 재시작 뒤에도 유지된다.
CROSSFADE_DEFAULT_SECONDS = 3
CROSSFADE_MIN_SECONDS = 0
CROSSFADE_MAX_SECONDS = 10
CROSSFADE_RANGE_ERROR = "0~10 사이의 숫자를 입력해 주세요."
CROSSFADE_STATUS_KEY = "crossfade_seconds"
# Bot UI 15.1/16.4: 다음 곡 프리페치 리드 타임 — 곡이 끝나기 max(crossfade + 6, 20)초 전에 시작한다.
# (Bot UI 16.4: 10초 → 20초. 새로 추가한 곡의 스트림 해석·ffmpeg 기동·선버퍼링이 3초 크로스페이드
#  창이 열기 전에 이미 끝나 있도록 넉넉히 20초 전에 시작한다)
CROSSFADE_PREFETCH_LEAD_SECONDS = 20.0
CROSSFADE_PREFETCH_EXTRA_SECONDS = 6.0
# 재생 중 곡의 남은 시간을 확인하는 주기 (가벼운 asyncio.sleep — 오디오 스레드를 막지 않는다)
CROSSFADE_POLL_INTERVAL_SECONDS = 0.25
# Discord PCM: 48kHz · stereo · signed 16-bit LE → 192,000 bytes/sec · 3,840 bytes/20ms frame
PCM_BYTES_PER_SECOND = 48000 * 2 * 2
PCM_FRAME_BYTES = 3840
PCM_FRAME_SECONDS = 0.02


def clamp_crossfade_seconds(
    value: object, default: int = CROSSFADE_DEFAULT_SECONDS
) -> int:
    """크로스페이드 초를 0~10 정수로 보정한다 (숫자가 아니면 default)."""
    try:
        fallback = max(
            CROSSFADE_MIN_SECONDS, min(CROSSFADE_MAX_SECONDS, int(default))
        )
    except (TypeError, ValueError):
        fallback = CROSSFADE_DEFAULT_SECONDS
    if isinstance(value, bool) or value is None:
        return fallback
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number):
        return fallback
    rounded = int(round(number))
    return max(CROSSFADE_MIN_SECONDS, min(CROSSFADE_MAX_SECONDS, rounded))


def coerce_crossfade_seconds(value: object) -> Optional[int]:
    """API·명령용 — 숫자가 아니면 None, 숫자면 0~10 으로 보정한 정수."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    rounded = int(round(number))
    return max(CROSSFADE_MIN_SECONDS, min(CROSSFADE_MAX_SECONDS, rounded))


def format_crossfade_label(seconds: object) -> str:
    """`0` → `끔`, `3` → `3초` 처럼 표시용 문구를 만든다."""
    value = clamp_crossfade_seconds(seconds)
    return "끔" if value <= 0 else f"{value}초"


def crossfade_prefetch_lead_seconds(crossfade_seconds: object) -> float:
    """곡이 끝나기 몇 초 전에 다음 곡 프리페치를 시작할지 — max(crossfade + 6, 20)초.

    Bot UI 16.4: 기본 20초 전(10초 → 20초 상향). 10초 페이드여도 fade + 6 = 16초 < 20초라
    항상 20초 이상 전에 스트림 해석·ffmpeg 기동·선버퍼링을 시작해 3초 페이드 창 전에 준비를 끝낸다.
    """
    try:
        fade = float(crossfade_seconds)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        fade = float(CROSSFADE_DEFAULT_SECONDS)
    if not math.isfinite(fade) or fade < 0:
        fade = float(CROSSFADE_DEFAULT_SECONDS)
    return max(CROSSFADE_PREFETCH_LEAD_SECONDS, fade + CROSSFADE_PREFETCH_EXTRA_SECONDS)


def mix_crossfade_frames(outgoing: bytes, incoming: bytes, progress: float) -> bytes:
    """두 PCM(48kHz stereo signed 16-bit LE) 프레임을 선형 크로스페이드로 섞는다.

    progress 0.0 = 100% 현재 곡, 0.5 = 50% + 50%, 1.0 = 100% 다음 곡.
    표준 라이브러리 `array('h')` 만 사용해 Python 3.13+ 에서 제거되는 `audioop` 에 의존하지
    않는다. 합산 결과가 int16 범위를 넘으면 [-32768, 32767] 로 클램프한다.
    """
    try:
        p = float(progress)
    except (TypeError, ValueError):
        p = 0.0
    if p != p:  # NaN
        p = 0.0
    p = max(0.0, min(1.0, p))
    if p <= 0.0:
        return bytes(outgoing or b"")
    if p >= 1.0:
        return bytes(incoming or b"")
    a_bytes = bytes(outgoing or b"")
    b_bytes = bytes(incoming or b"")
    a_even = len(a_bytes) - (len(a_bytes) % 2)
    b_even = len(b_bytes) - (len(b_bytes) % 2)
    a = array.array("h")
    if a_even:
        a.frombytes(a_bytes[:a_even])
    b = array.array("h")
    if b_even:
        b.frombytes(b_bytes[:b_even])
    if sys.byteorder != "little":
        if len(a):
            a.byteswap()
        if len(b):
            b.byteswap()
    la = len(a)
    lb = len(b)
    n = max(la, lb)
    out = array.array("h", [0]) * n
    gain_a = 1.0 - p
    gain_b = p
    for i in range(n):
        sample_a = a[i] if i < la else 0
        sample_b = b[i] if i < lb else 0
        value = int(sample_a * gain_a + sample_b * gain_b)
        if value > 32767:
            value = 32767
        elif value < -32768:
            value = -32768
        out[i] = value
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()

# 플레이어 메시지 수정 최소 간격(초). Discord 메시지 수정 Rate Limit(약 5회/5초) 대응.
PLAYER_EDIT_DEBOUNCE_SECONDS = 1.0
# 플레이어 메시지 HTTP 요청이 무한정 대기하지 않도록 하는 타임아웃(초)
PLAYER_EDIT_TIMEOUT_SECONDS = 10.0

# ffmpeg가 오류 없이(error=None) 너무 일찍 끝났을 때도 스트리밍 실패로 간주하는 기준
STREAM_EARLY_EXIT_SECONDS = 8.0          # 재생 시작 후 이 시간 안에 종료되면 실패로 본다
STREAM_FAILURE_MIN_DURATION = 30.0       # 길이 비교는 이 길이 이상인 곡에만 적용
STREAM_FAILURE_RATIO = 0.5               # 곡 길이의 절반 미만에서 끊기면 실패
STREAM_FAILURE_CAP_SECONDS = 20.0        # 절반 기준의 상한(긴 곡도 20초까지만)

# Discord: 만료된 인터랙션(Unknown interaction)
EXPIRED_INTERACTION_CODE = 10062

# 유튜브에서 오디오 스트림 URL만 뽑아오기 위한 yt-dlp 설정
# bestaudio 가 막혀도 worstaudio/worst 까지 내려가 재생을 시도한다.
YTDL_DOWNLOAD_FORMAT = "bestaudio/best/worstaudio/worst"
YTDL_OPTIONS = {
    "format": YTDL_DOWNLOAD_FORMAT,
    "noplaylist": True,       # 플레이리스트 URL은 첫 영상만 (폰 부담 최소화)
    "quiet": True,
    "no_warnings": True,
    "nocheckcertificate": True,
    "default_search": "ytsearch1",
    "cachedir": False,        # Termux 저장공간/권한 문제 방지
    "skip_download": True,
    # IPv6/IPv4 불일치로 googlevideo가 403을 내는 경우를 막기 위해 IPv4로 고정
    "source_address": "0.0.0.0",
    # player_client는 강제하지 않고 yt-dlp가 기본 클라이언트를 자동 선택하게 둔다.
    # tv/tv_simply 계열을 직접 지정하면 YouTube가 "This video is DRM protected"를
    # 돌려주는 경우가 있었기 때문이다.
}
if COOKIES_FILE:
    YTDL_OPTIONS["cookiefile"] = os.path.expanduser(COOKIES_FILE)

# 기본 클라이언트가 그래도 DRM 오류를 내면 tv 계열을 피해 android 클라이언트로 1회 재시도한다.
YTDL_DRM_FALLBACK_EXTRACTOR_ARGS = {
    "youtube": {
        "player_client": ["android"],
    }
}

# 끊김 방지 FFmpeg 옵션 (스트리밍 재생용)
FFMPEG_BEFORE_OPTIONS = (
    "-nostdin "
    "-reconnect 1 "
    "-reconnect_streamed 1 "
    "-reconnect_delay_max 5"
)
# 로컬 임시 파일 재생용 (네트워크 재연결 옵션 없음)
FFMPEG_LOCAL_BEFORE_OPTIONS = "-nostdin"
FFMPEG_OPTIONS = "-vn"

# 직통 HTTPS 스트림(유튜브 googlevideo URL)을 ffmpeg 로 바로 읽을 때 쓰는 재연결 옵션.
# yt-dlp 서브프로세스 파이프와 달리 URL 로 바로 연결하므로 재연결 대기 상한을 2초로 줄인다.
DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS = (
    "-nostdin "
    "-reconnect 1 "
    "-reconnect_streamed 1 "
    "-reconnect_delay_max 2"
)


def format_seek_seconds(start_seconds: float) -> str:
    """ffmpeg `-ss` 에 넣을 초 문자열 (음수·NaN 은 0)."""
    try:
        value = float(start_seconds)
    except (TypeError, ValueError):
        value = 0.0
    if value != value or value in (float("inf"), float("-inf")) or value <= 0:
        return ""
    return f"{value:.3f}"


# Bot UI 17.4: 탐색(seek) 선버퍼링 상한 — ffmpeg·네트워크가 멈춰도 대시보드 탐색이
# state.lock 에서 영원히 잠기지 않게 한다. 시간을 넘기면 소스를 정리(ffmpeg 종료)하고 복구로 넘어간다.
SEEK_PREBUFFER_TIMEOUT_SECONDS = 4.0
SEEK_PIPE_PREBUFFER_TIMEOUT_SECONDS = 10.0
# 곡 맨 끝(또는 그 이후)로 탐색하면 남은 오디오가 0이라 선버퍼가 0프레임으로 실패한다.
# 항상 이만큼은 남겨 그 위치부터 재생이 시작되게 한다.
SEEK_MIN_REMAINING_SECONDS = 0.25


def build_direct_ffmpeg_before_options(
    http_headers: Optional[Dict[str, str]] = None,
    *,
    start_seconds: float = 0.0,
) -> str:
    """직통 HTTPS 스트림용 FFmpegPCMAudio before_options 를 만든다.

    `-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 2` 에
    yt-dlp 가 준 http_headers(User-Agent·Cookie·Referer 등)를 -user_agent / -headers 로 붙인다.
    start_seconds > 0 이면 입력 앞에 `-ss <초>` 를 붙여 그 위치부터 읽는다(대시보드 탐색).
    """
    header_options = format_ffmpeg_headers(http_headers)
    base = DIRECT_STREAM_FFMPEG_BEFORE_OPTIONS
    seek = format_seek_seconds(start_seconds)
    if seek:
        base = f"-ss {seek} {base}"
    if header_options:
        return f"{base} {header_options}"
    return base


TEMP_AUDIO_PREFIX = "discord-music-bot-"

logger = logging.getLogger("music-bot")


def is_expired_interaction_error(exc: Optional[BaseException]) -> bool:
    """만료된 인터랙션(404 Not Found / error code 10062) 오류인지 확인한다.

    CommandInvokeError/AppCommandError 등으로 감싸진 경우에도 original/cause를 따라가며 검사한다.
    """
    seen: Set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "code", None) == EXPIRED_INTERACTION_CODE:
            return True
        text = str(current)
        if str(EXPIRED_INTERACTION_CODE) in text or "Unknown interaction" in text:
            return True
        original = getattr(current, "original", None)
        if isinstance(original, BaseException) and id(original) not in seen:
            current = original
            continue
        current = getattr(current, "__cause__", None)
    return False


async def safe_defer(ctx: commands.Context, *, ephemeral: bool = False) -> bool:
    """ctx.defer()를 안전하게 호출한다.

    슬래시 명령이 3초 안에 응답하지 못하면 Discord가 10062(Unknown interaction)를 돌려주는데,
    이때 예외로 명령 전체가 실패하지 않도록 잡는다. 접두사 명령에서는 ctx.defer()가 no-op이다.
    """
    try:
        await ctx.defer(ephemeral=ephemeral)
        return True
    except discord.InteractionResponded:
        return True
    except discord.HTTPException as exc:
        if is_expired_interaction_error(exc):
            logger.warning(
                "defer 실패: 인터랙션이 이미 만료됨(10062) — 채널 응답으로 계속 진행"
            )
        else:
            logger.warning(
                "defer 실패(HTTP %s): %s — 계속 진행",
                getattr(exc, "status", "?"),
                exc,
            )
        return False


async def safe_send(ctx: commands.Context, content: Optional[str] = None, **kwargs):
    """ctx.send를 호출하고, 만료된 인터랙션(10062) 등으로 실패하면 ctx.channel.send로 폴백한다."""
    try:
        return await ctx.send(content, **kwargs)
    except discord.InteractionResponded:
        logger.warning("이미 응답된 인터랙션 — 채널 메시지로 폴백")
    except discord.HTTPException as exc:
        if is_expired_interaction_error(exc):
            logger.warning("만료된 인터랙션(10062)이라 ctx.send 실패 — 채널 메시지로 폴백")
        else:
            logger.warning(
                "ctx.send 실패(HTTP %s) — 채널 메시지로 폴백 시도: %s",
                getattr(exc, "status", "?"),
                exc,
            )

    channel = getattr(ctx, "channel", None)
    if channel is None:
        return None
    fallback_kwargs = dict(kwargs)
    # ephemeral은 인터랙션 전용이라 일반 채널 전송에서는 넘기면 안 된다
    fallback_kwargs.pop("ephemeral", None)
    try:
        return await channel.send(content, **fallback_kwargs)
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("채널 폴백 메시지 전송도 실패: %s", exc)
        return None


async def safe_interaction_reply(
    interaction: discord.Interaction, content: Optional[str] = None, **kwargs
) -> None:
    """버튼 인터랙션에 응답한다. 이미 응답했거나 만료된 경우에도 예외를 전파하지 않는다."""
    is_done = getattr(interaction.response, "is_done", None)
    done = bool(is_done()) if callable(is_done) else False
    try:
        if done:
            followup = getattr(interaction, "followup", None)
            if followup is not None:
                await followup.send(content, **kwargs)
            return
        await interaction.response.send_message(content, **kwargs)
    except discord.InteractionResponded:
        followup = getattr(interaction, "followup", None)
        if followup is None:
            return
        try:
            await followup.send(content, **kwargs)
        except discord.HTTPException as exc:
            if not is_expired_interaction_error(exc):
                logger.warning("인터랙션 후속 응답 실패: %s", exc)
    except discord.HTTPException as exc:
        if is_expired_interaction_error(exc):
            logger.warning("만료된 인터랙션(10062) 응답 무시")
        else:
            logger.warning(
                "인터랙션 응답 실패(HTTP %s): %s", getattr(exc, "status", "?"), exc
            )


async def send_admin_private(
    ctx: commands.Context,
    *,
    content: Optional[str] = None,
    embed: Optional[discord.Embed] = None,
) -> None:
    """관리자 단축어 제어 결과를 관리자 본인에게만 보낸다.

    - 슬래시 명령(`/단축어`): 인터랙션 응답을 ephemeral(나만 보기)로 보낸다.
      이미 응답했으면 followup 으로 ephemeral 전송한다.
    - 접두사 명령(`?단축어`): 작성자에게 DM 으로 보낸다.
      DM 이 막혀 있거나(Forbidden·HTTPException) 보낼 수 없으면 채널에 대신
      올리지 않고 조용히 넘어간다.
    - 모든 전송에 allowed_mentions=none 을 붙여 대상 사용자에게 알림이 가지 않게 한다.
    """
    payload: Dict[str, object] = {"allowed_mentions": discord.AllowedMentions.none()}
    if embed is not None:
        payload["embed"] = embed

    interaction = getattr(ctx, "interaction", None)
    if interaction is not None:
        response = getattr(interaction, "response", None)
        is_done = getattr(response, "is_done", None)
        done = bool(is_done()) if callable(is_done) else False

        async def _send_followup() -> None:
            followup = getattr(interaction, "followup", None)
            followup_send = getattr(followup, "send", None)
            if callable(followup_send):
                await followup_send(content, ephemeral=True, **payload)

        try:
            if not done and response is not None:
                send_message = getattr(response, "send_message", None)
                if callable(send_message):
                    await send_message(content, ephemeral=True, **payload)
                    return
            await _send_followup()
        except discord.InteractionResponded:
            try:
                await _send_followup()
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("관리자 단축어 비공개 후속 응답 실패: %s", exc)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("관리자 단축어 비공개 응답 실패: %s", exc)
        return

    author = getattr(ctx, "author", None)
    if author is None:
        author = getattr(getattr(ctx, "message", None), "author", None)
    author_send = getattr(author, "send", None)
    if not callable(author_send):
        return
    try:
        await author_send(content=content, **payload)
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("관리자 단축어 DM 전송 실패 — 채널에 올리지 않고 무시: %s", exc)


# ---------------------------------------------------------------------------
# 유틸리티
# ---------------------------------------------------------------------------
def ensure_opus_loaded() -> bool:
    """Termux에서 libopus를 찾지 못하는 경우를 대비해 여러 이름/경로를 시도한다."""
    try:
        if discord.opus.is_loaded():
            return True
    except Exception:
        pass

    candidates = []
    # Termux가 설치 경로를 넣어 두는 PREFIX 환경변수 (봇 명령 접두사 BOT_PREFIX와 무관)
    termux_prefix = os.environ.get("PREFIX")
    if termux_prefix:
        candidates.extend(
            [
                os.path.join(termux_prefix, "lib", "libopus.so"),
                os.path.join(termux_prefix, "lib", "libopus.so.0"),
            ]
        )
    candidates.extend(["libopus.so.0", "libopus.so", "opus"])

    for name in candidates:
        try:
            discord.opus.load_opus(name)
            if discord.opus.is_loaded():
                logger.info("libopus 로드 성공: %s", name)
                return True
        except Exception:
            continue

    logger.warning(
        "libopus를 불러오지 못했어요. Termux에서 `pkg install ffmpeg` 후 다시 시도해 보세요."
    )
    return False


def volume_percent(volume: float) -> int:
    """0.0~1.0 볼륨을 0~100 사이의 정수 퍼센트로 바꾼다."""
    return max(VOLUME_MIN, min(VOLUME_MAX, int(round(volume * 100))))


def format_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return "알 수 없음"
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def safe_title(text: Optional[str], limit: int = 80) -> str:
    """마크다운 링크를 깨뜨리지 않도록 제목을 안전하게 다듬는다."""
    title = (text or "제목 없음").replace("[", "(").replace("]", ")")
    title = discord.utils.escape_markdown(title)
    if len(title) > limit:
        title = title[: limit - 1] + "…"
    return title


def safe_plain_text(text: Optional[str], limit: int = 80) -> str:
    """링크 없이 임베드 설명에 표시할 일반 텍스트를 안전하게 다듬는다. (대괄호는 유지)"""
    value = discord.utils.escape_markdown(text or "제목 없음")
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return value


def format_ffmpeg_headers(http_headers: Optional[Dict[str, str]]) -> str:
    """yt-dlp의 http_headers를 ffmpeg의 -user_agent / -headers 인자로 바꾼다.

    ffmpeg에는 헤더를 CRLF로 구분한 한 덩어리 문자열로 넘기고,
    discord.py가 before_options를 shlex.split으로 나누므로 각 값을 shlex.quote로 감싼다.
    """
    if not http_headers:
        return ""

    user_agent: Optional[str] = None
    header_lines: List[str] = []
    for key, value in http_headers.items():
        if key is None or value is None:
            continue
        name = str(key).strip()
        if not name or any(ch in name for ch in "\r\n:"):
            continue
        # 헤더 값에 개행이 들어가 다른 헤더를 주입하지 못하도록 한 줄로 접는다.
        val = " ".join(str(value).splitlines()).strip()
        if not val:
            continue
        if name.lower() == "user-agent":
            if user_agent is None:
                user_agent = val
            continue
        header_lines.append(f"{name}: {val}")

    parts: List[str] = []
    if user_agent:
        parts.append(f"-user_agent {shlex.quote(user_agent)}")
    if header_lines:
        raw_headers = "".join(f"{line}\r\n" for line in header_lines)
        parts.append(f"-headers {shlex.quote(raw_headers)}")
    return " ".join(parts)


def build_ffmpeg_before_options(
    http_headers: Optional[Dict[str, str]] = None,
    *,
    local_path: Optional[str] = None,
) -> str:
    """FFmpegPCMAudio의 before_options를 만든다.

    local_path가 있으면 네트워크 옵션/헤더 없이 로컬 파일만 재생한다.
    """
    if local_path:
        return FFMPEG_LOCAL_BEFORE_OPTIONS
    header_options = format_ffmpeg_headers(http_headers)
    if header_options:
        return f"{FFMPEG_BEFORE_OPTIONS} {header_options}"
    return FFMPEG_BEFORE_OPTIONS


# yt-dlp 표준출력 → ffmpeg 표준입력 파이프 스트리밍 (임시 파일 없이 바로 재생)
PIPE_YTDLP_FORMAT = "bestaudio[ext=webm]/bestaudio/best/worstaudio/worst"
PIPE_PROCESS_TERMINATE_TIMEOUT_SECONDS = 2.0
# yt-dlp가 한 번에 읽고 쓰는 양을 늘려 작은 조각이 띄엄띄엄 오는 현상을 줄인다
PIPE_YTDLP_BUFFER_SIZE = "64K"
# 파이프 버퍼도 넉넉히 잡아 폰(Termux)의 순간적인 CPU/IO 지연을 흡수한다
PIPE_PROCESS_BUFSIZE = 65536
# stdin 파이프(`-`)에는 before_options를 쓰지 않는다.
# 최신 Termux ffmpeg는 `-thread_queue_size`를 입력 URL `-`에 적용하면
# "cannot be applied to input url" 오류로 즉시 종료하므로 완전히 제거했다.
PIPE_FFMPEG_BEFORE_OPTIONS = None
# 파이프 재생은 FFmpeg 오디오 필터 없이 원본 그대로 넘긴다.
# `-af aresample=async=1:first_pts=0` 는 곡 시작 첫 버스트에서 PTS·리샘플을 건드려
# 초반 배속 현상을 일으키므로 제거했다. (BEFORE_OPTIONS 도 쓰지 않는다)
PIPE_FFMPEG_OPTIONS = FFMPEG_OPTIONS
# 파이프를 시도할 유튜브 player_client 순서. None = yt-dlp 기본 자동 선택.
# 첫 시도(기본)가 403·'봇 확인'·포맷 없음 등으로 실패하면 android → web_embedded → web_safari 순으로 폴백한다.
# (2026 yt-dlp 지침: tv 클라이언트는 깨져 있어 피하고 web_embedded·android·web_safari 를 사용)
PIPE_PLAYER_CLIENT_SEQUENCE: Tuple[Optional[str], ...] = (
    None,
    "android",
    "web_embedded",
    "web_safari",
)
# 직통 스트림(재생 직전 in-process yt_dlp.YoutubeDL)에서 시도할 youtube player_client 순서.
# 2026-12 yt-dlp 기본 클라이언트 tv_samsung 은 tcl 변종 플레이어 JS(n/sig 챌린지)를 Node/Deno 로
# 풀어야 해서 폰(Termux) CPU 로는 resolve 하나에 23~30초가 걸렸다.
# visionos·ios_producer 는 JS 챌린지도 PO 토큰도 없이 동작해 가장 빠르므로 먼저 시도하고,
# 실패하면 tv_samsung → android → web_embedded → web_safari → 기본(None) 순으로 안전하게 폴백한다.
# (맨 끝 None 은 yt-dlp 기본 자동 선택으로, 예전 동작을 그대로 보장하는 안전망이다)
DIRECT_STREAM_PLAYER_CLIENT_SEQUENCE: Tuple[Optional[str], ...] = (
    "visionos",
    "ios_producer",
    "tv_samsung",
    "android",
    "web_embedded",
    "web_safari",
    None,
)
# 쿠키 파일(YTDL_COOKIES_FILE)로 로그인해 추출할 때 yt-dlp 가 지원하지 않아 건너뛰는 클라이언트
DIRECT_STREAM_COOKIE_UNSUPPORTED_CLIENTS: Tuple[str, ...] = ("visionos", "ios_producer")
# 직통 스트림이 ffmpeg 시작 단계(선버퍼 0프레임, 예: HTTP 403)에서 실패했을 때
# 다른 player_client 로 다시 시도할 최대 횟수. 곡 시작이 20~30초로 늘어나지 않도록
# 2회(처음 클라이언트 포함 최대 3개 클라이언트)로 제한한다.
DIRECT_STREAM_START_FAILURE_MAX_RETRIES = 2
# 직통 스트림 시작 실패 후 재시도에서 건너뛸 클라이언트.
# tv_samsung 은 tcl 플레이어 JS 챌린지 때문에 resolve 에 20~30초가 걸리고,
# None 은 yt-dlp 기본 자동 선택이라 실패 클라이언트를 피하는 재시도에 쓰기 어렵다.
DIRECT_STREAM_RETRY_SKIP_CLIENTS: Tuple[Optional[str], ...] = ("tv_samsung", None)
# 파이프·임시 다운로드 폴백에서 차례로 시도할 클라이언트(기본 자동 선택 제외)
PIPE_FALLBACK_PLAYER_CLIENTS: Tuple[str, ...] = tuple(
    client for client in PIPE_PLAYER_CLIENT_SEQUENCE if client
)
# discord.py AudioPlayer 는 20ms마다 source.read() 를 부르며 벽시계 기준으로 속도를 맞춘다.
# yt-dlp 최초 연결로 첫 read() 가 1~2초 멈추면 그만큼 뒤처졌다가 한꺼번에 따라잡느라
# 곡 시작 부분이 배속처럼 들린다. voice_client.play() 전에 미리 PCM 을 채워 둬서 막는다.
# 1프레임 = 20ms = 3840바이트(48kHz × 2ch × 2bytes × 20ms) → 15프레임 = 0.3초.
# 곡 초반 배속뿐 아니라 와이파이가 순간적으로 끊기는 상황도 이 버퍼로 흡수한다.
# Bot UI 12.3: 재생 시작 전 선버퍼를 0.6초(30프레임) → 0.3초(15프레임)로 줄여
# 첫 소리까지의 대기를 ~0.3초 줄인다. 나머지 1.5초(75프레임) 링 버퍼는 재생이
# 시작되자마자 백그라운드 리더가 계속 채워 안티-배속 버퍼를 유지한다.
PIPE_PREBUFFER_FRAMES = 15
# 시작 쿠션(0.3초) — advance() 가 play() 전에 채우는 프레임 수
PIPE_STARTUP_CUSHION_FRAMES = PIPE_PREBUFFER_FRAMES
PIPE_PREBUFFER_FRAME_MS = 20
PIPE_PREBUFFER_FRAME_BYTES = 3840
# Bot UI 12.0 — 재생 중에도 백그라운드 리더 스레드가 1.5초 앞까지 PCM 프레임을 계속 채워 둔다.
# (deque maxlen 으로 상한을 두고, 가득 차면 리더가 잠시 기다려 오래된 프레임을 버리지 않는다)
BACKGROUND_BUFFER_TARGET_FRAMES = 75            # 75프레임 × 20ms = 1.5초
BACKGROUND_BUFFER_FULL_WAIT_SECONDS = 0.5       # 버퍼가 가득 찼을 때 리더가 기다리는 시간
BACKGROUND_BUFFER_READ_TIMEOUT_SECONDS = 0.02   # 소비자가 빈 버퍼를 잠깐 기다리는 최대 시간(한 프레임)
BACKGROUND_BUFFER_MAX_SILENCE_FRAMES = 100      # 버퍼가 2초 넘게 비면 트랙을 끝낸다
BACKGROUND_BUFFER_SILENCE_FRAME = b"\x00" * PIPE_PREBUFFER_FRAME_BYTES
BACKGROUND_BUFFER_JOIN_TIMEOUT_SECONDS = 0.5
# yt-dlp stderr는 계속 읽어 비우되(파이프 막힘 방지) 마지막 일부만 보관한다
PIPE_STDERR_MAX_BYTES = 4096
PIPE_STDERR_LOG_LIMIT = 400
PIPE_STDERR_DRAIN_READ_SIZE = 1024


def next_pipe_player_client(current: Optional[str]) -> Optional[str]:
    """파이프 재생이 실패했을 때 다음에 시도할 player_client. 더 없으면 None."""
    sequence = PIPE_PLAYER_CLIENT_SEQUENCE
    if current is None:
        index = 0
    else:
        try:
            index = sequence.index(current)
        except ValueError:
            return None
    if index + 1 < len(sequence):
        return sequence[index + 1]
    return None


# 마지막으로 성공한 youtube player_client (None = yt-dlp 기본 자동 선택).
# 다음 곡부터는 이 클라이언트를 먼저 시도해 실패 클라이언트를 반복 탐색하며 낭비하는 시간을 없앤다.
_LAST_WORKING_PLAYER_CLIENT: Optional[str] = None
_PLAYER_CLIENT_MEMORY_LOCK = threading.Lock()


def remember_working_player_client(client: Optional[str]) -> None:
    """성공한 player_client 를 기억한다. None(기본 자동 선택)이 성공하면 기억을 비운다."""
    global _LAST_WORKING_PLAYER_CLIENT
    normalized = (client or "").strip() or None
    with _PLAYER_CLIENT_MEMORY_LOCK:
        _LAST_WORKING_PLAYER_CLIENT = normalized


def get_last_working_player_client() -> Optional[str]:
    with _PLAYER_CLIENT_MEMORY_LOCK:
        return _LAST_WORKING_PLAYER_CLIENT


def reset_player_client_memory() -> None:
    """테스트용: 기억한 player_client 를 초기화한다."""
    remember_working_player_client(None)


def forget_working_player_client(client: Optional[str]) -> bool:
    """실패한 player_client 가 기억 중일 때만 기억을 비운다.

    예) visionos URL 이 ffmpeg 에서 403 을 내 시작에 실패했으면 visionos 를 기억에서 지워
    다음 곡(또는 같은 곡의 재시도)이 실패한 클라이언트로 고정되지 않게 한다.
    """
    global _LAST_WORKING_PLAYER_CLIENT
    normalized = (client or "").strip() or None
    with _PLAYER_CLIENT_MEMORY_LOCK:
        if _LAST_WORKING_PLAYER_CLIENT is None or _LAST_WORKING_PLAYER_CLIENT != normalized:
            return False
        _LAST_WORKING_PLAYER_CLIENT = None
        return True


def direct_stream_player_client_sequence() -> Tuple[Optional[str], ...]:
    """직통 스트림 추출에 쓸 클라이언트 순서.

    쿠키 파일로 로그인해 추출하면 yt-dlp 가 쿠키를 지원하지 않는 visionos·ios_producer 를
    건너뛰므로, 그때는 해당 클라이언트를 빼고 순서를 만든다.
    """
    if COOKIES_FILE:
        filtered = tuple(
            client
            for client in DIRECT_STREAM_PLAYER_CLIENT_SEQUENCE
            if client not in DIRECT_STREAM_COOKIE_UNSUPPORTED_CLIENTS
        )
        if filtered:
            return filtered
    return DIRECT_STREAM_PLAYER_CLIENT_SEQUENCE


def ordered_player_clients(
    exclude_clients: Iterable[Optional[str]] = (),
) -> Tuple[Optional[str], ...]:
    """직통 스트림 클라이언트 순서에서 마지막으로 성공한 클라이언트를 맨 앞으로 올린 순서.

    exclude_clients 에 넣은 클라이언트(시작에 실패한 클라이언트 등)는 순서에서 뺀다.
    """
    excluded = tuple(exclude_clients or ())
    sequence = direct_stream_player_client_sequence()
    remembered = get_last_working_player_client()
    if remembered and remembered not in excluded:
        ordered = (remembered,) + tuple(
            client for client in sequence if client != remembered
        )
    else:
        ordered = sequence
    if not excluded:
        return ordered
    return tuple(client for client in ordered if client not in excluded)


def direct_stream_retry_skip_clients(
    failed_clients: Iterable[Optional[str]] = (),
) -> Tuple[Optional[str], ...]:
    """직통 스트림 시작 실패(403·선버퍼 0프레임) 뒤 재시도에서 제외할 클라이언트 목록."""
    skip: List[Optional[str]] = []
    for client in list(DIRECT_STREAM_RETRY_SKIP_CLIENTS) + list(failed_clients or ()):
        if client not in skip:
            skip.append(client)
    return tuple(skip)


def direct_stream_retry_clients(
    failed_clients: Iterable[Optional[str]] = (),
) -> Tuple[Optional[str], ...]:
    """시작에 실패한 클라이언트를 건너뛰었을 때 남는 직통 스트림 재시도 클라이언트 순서."""
    skip = set(direct_stream_retry_skip_clients(failed_clients))
    return tuple(c for c in direct_stream_player_client_sequence() if c not in skip)


def detect_ytdlp_js_runtime() -> Optional[str]:
    """yt-dlp가 JavaScript 챌린지에 쓸 수 있는 JS 런타임을 찾는다 (deno 우선, 다음 node).

    둘 다 없으면 None을 돌려주고, 호출 쪽에서 `--js-runtimes` 를 생략한다.
    """
    for runtime in ("deno", "node"):
        if shutil.which(runtime):
            return runtime
    return None


def build_ytdlp_pipe_command(
    webpage_url: str, *, player_client: Optional[str] = None
) -> List[str]:
    """유튜브 영상을 표준출력(`-o -`)으로 바로 흘려보내는 yt-dlp 명령을 만든다.

    `yt-dlp` 실행 파일이 PATH 에 없는 Termux 환경에서도 되도록
    지금 봇을 돌리는 파이썬으로 `python -m yt_dlp` 를 실행한다.
    player_client 를 주면 `--extractor-args youtube:player_client=<client>` 로
    유튜브 클라이언트를 지정한다(예: android). None 이면 yt-dlp 기본 선택에 맡긴다.
    deno/node JS 런타임이 설치돼 있으면 `--js-runtimes <runtime>` 을 붙이고,
    없으면 붙이지 않는다(없어도 명령이 실패하지 않는다).
    """
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-playlist",
        "--quiet",
        "--no-warnings",
        "--force-ipv4",
        "--buffer-size",
        PIPE_YTDLP_BUFFER_SIZE,
        "-f",
        PIPE_YTDLP_FORMAT,
        "-o",
        "-",
    ]
    js_runtime = detect_ytdlp_js_runtime()
    if js_runtime:
        command.extend(["--js-runtimes", js_runtime])
    if player_client:
        command.extend(["--extractor-args", f"youtube:player_client={player_client}"])
    if COOKIES_FILE:
        command.extend(["--cookies", os.path.expanduser(COOKIES_FILE)])
    command.append(webpage_url)
    return command


# 직통 스트림 빠른 경로: 매 곡 `python -m yt_dlp` 서브프로세스를 새로 띄우는 콜드 스타트를 피한다
DIRECT_STREAM_YTDLP_FORMAT = PIPE_YTDLP_FORMAT


@dataclass
class DirectStreamResult:
    """in-process yt-dlp 가 뽑아 준 직통 HTTPS 스트림 정보."""

    url: str
    http_headers: Dict[str, str] = field(default_factory=dict)
    player_client: Optional[str] = None
    # 캐시에서 바로 꺼낸 결과인지 / 이번 추출에서 시도한 클라이언트 수 ([timing] 로그용)
    from_cache: bool = False
    attempts: int = 0


# webpage_url → (DirectStreamResult, 만료 시각 epoch) 인메모리 TTL 캐시.
# 같은 곡을 다시 틀거나 반복 재생할 때도 매번 23~30초씩 resolve 하던 것을 바로 재사용한다.
# googlevideo URL 의 expire= 쿼리(있으면 expire-60초, 없으면 기본 15분)까지 유효한 항목만 보관한다.
DIRECT_STREAM_CACHE_DEFAULT_TTL_SECONDS = 15 * 60
DIRECT_STREAM_CACHE_EXPIRY_MARGIN_SECONDS = 60
DIRECT_STREAM_CACHE_MAX_ENTRIES = 48
_DIRECT_STREAM_CACHE: "OrderedDict[str, Tuple[DirectStreamResult, float]]" = OrderedDict()
_DIRECT_STREAM_CACHE_LOCK = threading.Lock()


@dataclass
class ResolvedStreamEntry:
    """Bot UI 12.3 — 검색 직후 미리 풀어 둔 오디오 스트림 + 곡 메타데이터.

    사용자가 검색 결과의 `+ 추가`를 누르기 전에 `prefetch_track_stream` 이 채워 두면
    `extract_tracks` 가 yt-dlp 를 다시 부르지 않고 곧바로 Track 을 만들어 준다.
    """

    result: DirectStreamResult
    title: str = ""
    uploader: str = ""
    duration: Optional[float] = None
    thumbnail: Optional[str] = None
    is_live: bool = False


# Bot UI 12.3 — 짧은 TTL(3분) · 최대 32개 '미리 푼 스트림' 캐시 (정규화한 영상 주소가 키).
# 검색 상위 1~2곡을 미리 풀어 두고, 실제 재생/추가가 끝나면 이 캐시를 먼저 본다.
# 실패한 조회는 캐시하지 않는다.
STREAM_CACHE_TTL_SECONDS = 180
STREAM_CACHE_MAX_ENTRIES = 32
# 검색 결과 상위 몇 곡을 미리 풀지 / `+ 추가`가 진행 중인 미리 풀기를 기다려 주는 최대 시간
SEARCH_PREFETCH_COUNT = 1
PREFETCH_JOIN_TIMEOUT_SECONDS = 6.0
_RESOLVED_STREAM_CACHE: "OrderedDict[str, Tuple[ResolvedStreamEntry, float]]" = OrderedDict()
_RESOLVED_STREAM_CACHE_LOCK = threading.Lock()


def normalize_stream_cache_key(url: str) -> str:
    """영상 주소를 캐시 키로 정규화한다 — youtube.com/watch?v=ID · youtu.be/ID · shorts/ID 를 하나로."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return raw
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    video_id = ""
    if host == "youtu.be":
        video_id = parsed.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "m.youtube.com", "music.youtube.com"):
        if parsed.path == "/watch":
            video_id = (urllib.parse.parse_qs(parsed.query).get("v") or [""])[0].strip()
        elif parsed.path.startswith(("/shorts/", "/embed/", "/live/")):
            parts = parsed.path.strip("/").split("/")
            video_id = parts[1] if len(parts) > 1 else ""
    if video_id:
        return f"https://www.youtube.com/watch?v={video_id}"
    return raw


def _copy_resolved_stream_entry(
    entry: ResolvedStreamEntry, *, from_cache: bool
) -> ResolvedStreamEntry:
    result = entry.result
    copied_result = DirectStreamResult(
        url=result.url,
        http_headers=dict(result.http_headers or {}),
        player_client=result.player_client,
        from_cache=from_cache,
        attempts=0 if from_cache else result.attempts,
    )
    return ResolvedStreamEntry(
        result=copied_result,
        title=entry.title,
        uploader=entry.uploader,
        duration=entry.duration,
        thumbnail=entry.thumbnail,
        is_live=entry.is_live,
    )


def cache_resolved_stream_entry(
    url: str, entry: ResolvedStreamEntry, *, now: Optional[float] = None
) -> bool:
    """미리 푼 스트림을 정규화 주소 키로 TTL 캐시에 저장한다. 스트림 URL 이 없으면 저장하지 않는다."""
    key = normalize_stream_cache_key(url)
    if not key or entry is None or not is_http_stream_url(entry.result.url):
        return False
    now_ts = time.time() if now is None else float(now)
    stored = _copy_resolved_stream_entry(entry, from_cache=False)
    with _RESOLVED_STREAM_CACHE_LOCK:
        _RESOLVED_STREAM_CACHE.pop(key, None)
        _RESOLVED_STREAM_CACHE[key] = (stored, now_ts + STREAM_CACHE_TTL_SECONDS)
        while len(_RESOLVED_STREAM_CACHE) > STREAM_CACHE_MAX_ENTRIES:
            _RESOLVED_STREAM_CACHE.popitem(last=False)
    return True


def get_cached_resolved_stream_entry(
    url: str, *, now: Optional[float] = None
) -> Optional[ResolvedStreamEntry]:
    """캐시에 있고 아직 TTL 안인 미리 푼 스트림을 돌려준다 (result.from_cache=True)."""
    key = normalize_stream_cache_key(url)
    if not key:
        return None
    now_ts = time.time() if now is None else float(now)
    with _RESOLVED_STREAM_CACHE_LOCK:
        entry = _RESOLVED_STREAM_CACHE.get(key)
        if entry is None:
            return None
        stored, expires_at = entry
        if now_ts >= expires_at:
            _RESOLVED_STREAM_CACHE.pop(key, None)
            return None
        _RESOLVED_STREAM_CACHE.move_to_end(key)
        return _copy_resolved_stream_entry(stored, from_cache=True)


def clear_resolved_stream_cache() -> None:
    """테스트용: 미리 푼 스트림 캐시를 비운다."""
    with _RESOLVED_STREAM_CACHE_LOCK:
        _RESOLVED_STREAM_CACHE.clear()


def _direct_stream_cache_ttl(
    result: DirectStreamResult, now: Optional[float] = None
) -> float:
    """직통 스트림 URL 의 남은 유효 시간(초). expire= 가 있으면 expire-60초, 없으면 기본 TTL."""
    now_ts = time.time() if now is None else float(now)
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlparse(result.url).query)
    except ValueError:
        query = {}
    expire_raw = (query.get("expire") or [""])[0].strip()
    if expire_raw:
        try:
            expire_ts = float(expire_raw)
        except (TypeError, ValueError):
            expire_ts = 0.0
        if expire_ts > 0:
            return max(
                0.0,
                expire_ts - DIRECT_STREAM_CACHE_EXPIRY_MARGIN_SECONDS - now_ts,
            )
    return float(DIRECT_STREAM_CACHE_DEFAULT_TTL_SECONDS)


def _copy_direct_stream_result(
    result: DirectStreamResult, *, from_cache: bool, attempts: int
) -> DirectStreamResult:
    return DirectStreamResult(
        url=result.url,
        http_headers=dict(result.http_headers or {}),
        player_client=result.player_client,
        from_cache=from_cache,
        attempts=attempts,
    )


def cache_direct_stream_result(
    webpage_url: str, result: DirectStreamResult, *, now: Optional[float] = None
) -> bool:
    """직통 스트림 결과를 webpage_url 키로 TTL 캐시에 저장한다. TTL 이 0 이하면 저장하지 않는다."""
    key = (webpage_url or "").strip()
    if not key or result is None or not is_http_stream_url(result.url):
        return False
    now_ts = time.time() if now is None else float(now)
    ttl = _direct_stream_cache_ttl(result, now_ts)
    if ttl <= 0:
        return False
    stored = _copy_direct_stream_result(
        result, from_cache=False, attempts=result.attempts
    )
    with _DIRECT_STREAM_CACHE_LOCK:
        _DIRECT_STREAM_CACHE.pop(key, None)
        _DIRECT_STREAM_CACHE[key] = (stored, now_ts + ttl)
        while len(_DIRECT_STREAM_CACHE) > DIRECT_STREAM_CACHE_MAX_ENTRIES:
            _DIRECT_STREAM_CACHE.popitem(last=False)
    return True


def get_cached_direct_stream_result(
    webpage_url: str, *, now: Optional[float] = None
) -> Optional[DirectStreamResult]:
    """캐시에 있고 아직 유효한 직통 스트림 결과를 돌려준다 (from_cache=True).

    Bot UI 12.3: 검색 직후 미리 풀어 둔 스트림(ResolvedStreamEntry, 3분 TTL)을 먼저 본다.
    """
    prefetched = get_cached_resolved_stream_entry(webpage_url, now=now)
    if prefetched is not None:
        return prefetched.result
    key = (webpage_url or "").strip()
    if not key:
        return None
    now_ts = time.time() if now is None else float(now)
    with _DIRECT_STREAM_CACHE_LOCK:
        entry = _DIRECT_STREAM_CACHE.get(key)
        if entry is None:
            return None
        result, expires_at = entry
        if now_ts >= expires_at:
            _DIRECT_STREAM_CACHE.pop(key, None)
            return None
        _DIRECT_STREAM_CACHE.move_to_end(key)
        return _copy_direct_stream_result(result, from_cache=True, attempts=0)


def invalidate_cached_direct_stream_result(webpage_url: str) -> bool:
    """캐시에서 webpage_url 항목을 지운다. 지웠으면 True. 미리 푼 스트림 캐시도 함께 지운다."""
    removed_resolved = False
    norm_key = normalize_stream_cache_key(webpage_url)
    if norm_key:
        with _RESOLVED_STREAM_CACHE_LOCK:
            removed_resolved = _RESOLVED_STREAM_CACHE.pop(norm_key, None) is not None
    key = (webpage_url or "").strip()
    if not key:
        return removed_resolved
    with _DIRECT_STREAM_CACHE_LOCK:
        return _DIRECT_STREAM_CACHE.pop(key, None) is not None or removed_resolved


def clear_direct_stream_cache() -> None:
    """테스트용: 직통 스트림 URL 캐시를 비운다. 미리 푼 스트림 캐시도 함께 비운다."""
    with _DIRECT_STREAM_CACHE_LOCK:
        _DIRECT_STREAM_CACHE.clear()
    clear_resolved_stream_cache()


def is_http_stream_url(url: Optional[str]) -> bool:
    """ffmpeg 로 바로 읽을 수 있는 http/https URL 인지 확인한다."""
    text = (url or "").strip()
    if not text:
        return False
    try:
        parsed = urllib.parse.urlparse(text)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def build_direct_url_ytdl_options(
    player_client: Optional[str] = None,
) -> dict:
    """직통 스트림 URL 추출용 in-process yt-dlp 옵션을 만든다.

    파이프 명령의 `-f PIPE_YTDLP_FORMAT`·`--js-runtimes`·`--extractor-args` 와 같은 조건을
    Python API 옵션으로 맞추고, extract_flat=False · download=False · noplaylist=True 로
    실제 오디오 포맷의 직통 URL 과 http_headers 를 받는다.
    """
    options = copy.deepcopy(YTDL_OPTIONS)
    options.update(
        {
            "format": DIRECT_STREAM_YTDLP_FORMAT,
            "noplaylist": True,
            "extract_flat": False,
            "skip_download": True,
        }
    )
    js_runtime = detect_ytdlp_js_runtime()
    if js_runtime:
        options["js_runtimes"] = {js_runtime: {}}
    if COOKIES_FILE:
        options["cookiefile"] = os.path.expanduser(COOKIES_FILE)
    options.pop("extractor_args", None)
    if player_client:
        options["extractor_args"] = {
            "youtube": {"player_client": [player_client]}
        }
    return options


def direct_stream_from_info(
    info, *, player_client: Optional[str] = None
) -> Optional[DirectStreamResult]:
    """yt-dlp 추출 결과에서 ffmpeg 로 바로 읽을 HTTPS 스트림 URL 과 http_headers 를 꺼낸다."""
    if not isinstance(info, dict):
        return None
    entries = info.get("entries")
    if entries is not None:
        entries = [entry for entry in entries if entry]
        if not entries:
            return None
        info = entries[0]
    if info.get("live_status") == "is_upcoming":
        return None
    selected = MusicBot._select_stream_format(info)
    if not isinstance(selected, dict):
        return None
    stream_url = str(selected.get("url") or "").strip()
    if not is_http_stream_url(stream_url):
        return None
    headers = MusicBot._http_headers_from(info, selected)
    return DirectStreamResult(
        url=stream_url, http_headers=headers, player_client=player_client
    )


# ?재생 시작까지 단계별 소요 시간을 Termux 로그 한 줄로 남긴다.
# [timing] track="..." search=X.XXs resolve=X.XXs prebuffer=X.XXs total=X.XXs mode=direct|pipe|download client=<name>
def format_play_timing_log(
    track: Optional[str],
    *,
    search: float = 0.0,
    resolve: float = 0.0,
    prebuffer: float = 0.0,
    total: float = 0.0,
    mode: str = "pipe",
    client: Optional[str] = None,
    cache: Optional[str] = None,
    tries: Optional[int] = None,
) -> str:
    title = " ".join(str(track or "제목 없음").split()).replace('"', "'")[:60]
    client_name = (client or "").strip() or "default"
    line = (
        f'[timing] track="{title}" '
        f"search={max(0.0, float(search)):.2f}s "
        f"resolve={max(0.0, float(resolve)):.2f}s "
        f"prebuffer={max(0.0, float(prebuffer)):.2f}s "
        f"total={max(0.0, float(total)):.2f}s "
        f"mode={mode} client={client_name}"
    )
    if cache:
        line += f" cache={cache}"
    if tries is not None:
        line += f" tries={max(0, int(tries))}"
    return line


def spawn_ytdlp_pipe_process(command: Sequence[str]) -> subprocess.Popen:
    """yt-dlp 파이프 프로세스를 띄운다. (테스트에서 가짜 프로세스로 바꿔 끼우는 지점)

    stderr 는 파이프로 받아 PipedYTDLSource 가 PipeStderrDrain 으로 계속 비운다.
    (읽지 않고 두면 파이프 버퍼가 차서 yt-dlp 가 멈출 수 있다)
    """
    return subprocess.Popen(
        list(command),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=PIPE_PROCESS_BUFSIZE,
    )


class PipeStderrDrain:
    """yt-dlp stderr 를 백그라운드 스레드로 계속 읽으며 마지막 일부만 보관한다.

    stderr 를 subprocess.DEVNULL 로 버리면 403·'봇 확인' 같은 실패 원인이 로그에
    전혀 남지 않고, 파이프를 비우지 않으면 버퍼가 차서 프로세스가 멈춘다.
    그래서 스레드 하나로 끝까지 읽어 비우면서 마지막 PIPE_STDERR_MAX_BYTES 바이트만 남긴다.
    """

    def __init__(self, stream) -> None:
        self._stream = stream
        self._lock = threading.Lock()
        self._buffer = bytearray()
        self._thread: Optional[threading.Thread] = None
        if stream is not None:
            self._thread = threading.Thread(
                target=self._drain, name="ytdlp-pipe-stderr", daemon=True
            )
            self._thread.start()

    def _drain(self) -> None:
        stream = self._stream
        if stream is None:
            return
        reader = getattr(stream, "read1", None) or stream.read
        try:
            while True:
                chunk = reader(PIPE_STDERR_DRAIN_READ_SIZE)
                if not chunk:
                    break
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8", "replace")
                with self._lock:
                    self._buffer.extend(chunk)
                    overflow = len(self._buffer) - PIPE_STDERR_MAX_BYTES
                    if overflow > 0:
                        del self._buffer[:overflow]
        except Exception:
            # 스트림이 닫히는 등으로 읽기가 끝나면 조용히 멈춘다
            pass

    def tail(
        self, limit: int = PIPE_STDERR_LOG_LIMIT, *, wait_timeout: float = 0.0
    ) -> str:
        if wait_timeout > 0:
            self.finish(wait_timeout)
        limit = max(1, int(limit))
        with self._lock:
            data = bytes(self._buffer[-limit:])
        return data.decode("utf-8", "replace").strip()

    def finish(self, timeout: Optional[float] = None) -> None:
        thread = self._thread
        if thread is not None and thread.is_alive():
            try:
                thread.join(timeout)
            except RuntimeError:
                pass


class PlaybackClock:
    """Bot UI 17.4: 실제 내보낸 PCM 프레임으로 재생 경과를 세는 드리프트 없는 시계.

    지금까지는 `time.monotonic() - state.current_started_at`(벽시계)으로 재생 위치를 셌는데,
    S22+ Termux 에서는 discord.py AudioPlayer 가 프레임을 내보내는 사이사이 CPU·네트워크가
    잠깐 멈추면 벽시계만 앞서가고 실제 소리는 그만큼 늦어진다. 그래서 가사 하이라이트가
    곡 초반에는 1~2초, 후반으로 갈수록 점점 더 앞서갔다.
    이 시계는 오디오 스레드가 source.read() 로 실제로 꺼낸 PCM 바이트 수만 센다
    (48kHz stereo 16-bit = 192,000 bytes/s, 20ms 한 프레임 = 3,840 bytes).
    일시정지 중에는 AudioPlayer 가 read() 를 부르지 않으므로 자동으로 멈추고,
    seek 나 크로스페이드 인계 때는 시작 오프셋(base)만 바꿔 끊김 없이 이어진다.
    """

    def __init__(self, base_seconds: float = 0.0) -> None:
        self._lock = threading.Lock()
        self._base = self._clamp_base(base_seconds)
        self._bytes = 0

    @staticmethod
    def _clamp_base(value: object) -> float:
        try:
            number = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(number) or number < 0:
            return 0.0
        return number

    def add_bytes(self, nbytes: int) -> None:
        """오디오 스레드가 실제로 내보낸 PCM 바이트를 적립한다."""
        try:
            count = int(nbytes)
        except (TypeError, ValueError):
            return
        if count <= 0:
            return
        with self._lock:
            self._bytes += count

    def reset(self, base_seconds: float = 0.0) -> None:
        """새 곡(크로스페이드 인계 등) 시작 — 시작 오프셋을 바꾸고 프레임 셈을 0부터 다시 한다."""
        base = self._clamp_base(base_seconds)
        with self._lock:
            self._base = base
            self._bytes = 0

    def elapsed(self) -> float:
        with self._lock:
            return self._base + (self._bytes / float(PCM_BYTES_PER_SECOND))

    def frames_read(self) -> float:
        """지금까지 꺼낸 20ms PCM 프레임 수 (진단·테스트용)."""
        with self._lock:
            return self._bytes / float(PCM_FRAME_BYTES)

    def bytes_read(self) -> int:
        with self._lock:
            return self._bytes


class ClockPCMVolumeTransformer(discord.PCMVolumeTransformer):
    """Bot UI 17.4: PCMVolumeTransformer 를 감싸 실제로 내보낸 프레임을 PlaybackClock 에 적립한다.

    이 객체가 vc.play() 로 AudioPlayer 에 넘어가는 최종 소스이므로, read() 가 돌려준 바이트가
    곧 디스코드로 나간 프레임이다. 크로스페이드 인계 때 transformer.original 만 바뀌어도
    바깥의 이 객체는 그대로라 같은 시계가 계속 이어 센다.
    """

    def __init__(
        self,
        original: discord.AudioSource,
        volume: float = 1.0,
        *,
        clock: Optional[PlaybackClock] = None,
    ) -> None:
        super().__init__(original, volume=volume)
        self.clock = clock

    def read(self) -> bytes:
        data = super().read()
        clock = self.clock
        if clock is not None and data:
            clock.add_bytes(len(data))
        return data


class PrebufferedAudioSource(discord.AudioSource):
    """PCM 프레임을 재생 전에 미리 읽어 두고, 재생 중에는 백그라운드로 계속 채우는 래퍼.

    discord.py AudioPlayer 는 20ms마다 source.read() 를 부르며 벽시계 기준으로 속도를 맞춘다.
    첫 read() 가 스트림 연결로 멈추면 그만큼 뒤처졌다가 한꺼번에 따라잡느라 곡 시작 부분이
    배속처럼 들린다. voice_client.play() 전에 미리 PCM 을 채워 둬서 막는다.

    Bot UI 12.0 부터는 재생 중에도 데몬 리더 스레드(`start_background_reader()`)가
    PCM 프레임을 최대 1.5초(75프레임) 앞까지 계속 읽어 두는 링 버퍼로 동작한다.
    네트워크·ffmpeg 가 잠깐 멈춰도 AudioPlayer 의 read() 가 막히지 않아
    밀린 프레임을 몰아 보내는 '배속' 현상이 생기지 않는다.

    `background_reader` 를 켜지 않으면(기본값 — 기존 단위 테스트 호환) 예전처럼
    버퍼가 빈 뒤 audio.read() 를 동기 호출한다.
    """

    def __init__(
        self,
        audio: Optional[discord.AudioSource] = None,
        *,
        background_reader: bool = False,
    ) -> None:
        self.audio: Optional[discord.AudioSource] = audio
        self._closed = False
        # 선버퍼링·백그라운드 리더가 채우는 PCM 프레임 (read() 가 먼저 여기서 꺼낸다)
        self._buffer: Deque[bytes] = deque()
        self._buffer_lock = threading.Condition()
        self._eof = False
        self._reader_thread: Optional[threading.Thread] = None
        self._reader_started = False
        self._reader_busy = False
        self._background_enabled = bool(background_reader)
        self._background_target = BACKGROUND_BUFFER_TARGET_FRAMES
        self._silence_frames = 0

    def prebuffer(self, frames: int = PIPE_PREBUFFER_FRAMES) -> int:
        """재생 시작 전에 PCM 프레임을 미리 읽어 버퍼에 채워 둔다. (동기 · 기존과 동일)

        `asyncio.to_thread` 로 실행해 이벤트 루프를 막지 않으며, 채운 프레임 수를
        돌려준다. 0이면 즉시 EOF(스트림 시작 실패)라는 뜻이다.
        EOF 를 만나거나 `cleanup()` 이 불리면 그자리에서 멈춘다.
        """
        target = max(0, int(frames))
        with self._buffer_lock:
            if self._closed:
                return len(self._buffer)
            audio = self.audio
            buffered = len(self._buffer)
        if audio is None or buffered >= target:
            return buffered
        while buffered < target:
            with self._buffer_lock:
                if self._closed:
                    break
            try:
                chunk = audio.read()
            except Exception:
                logger.debug("선버퍼링 중 read 오류(무시)", exc_info=True)
                break
            if not chunk:
                with self._buffer_lock:
                    self._eof = True
                break
            with self._buffer_lock:
                if self._closed:
                    break
                self._buffer.append(chunk)
            buffered += 1
        return buffered

    # ----- Bot UI 12.0: 재생 중 연속 백그라운드 리더(링 버퍼) -----
    def start_background_reader(self, max_frames: Optional[int] = None) -> bool:
        """재생 중에도 PCM 프레임을 계속 채우는 데몬 리더 스레드를 시작한다.

        버퍼가 `max_frames`(기본 75프레임 = 1.5초)에 도달하면 리더는 소비자가 꺼낼
        때까지 잠시 기다린다. 이미 시작했거나 닫혔거나 EOF 면 False.
        """
        target = BACKGROUND_BUFFER_TARGET_FRAMES
        if max_frames is not None:
            try:
                target = max(1, int(max_frames))
            except (TypeError, ValueError):
                target = BACKGROUND_BUFFER_TARGET_FRAMES
        with self._buffer_lock:
            if self._closed or self._eof:
                return False
            if (
                self._reader_started
                and self._reader_thread is not None
                and self._reader_thread.is_alive()
            ):
                return False
            self._background_enabled = True
            self._background_target = target
            # 링 버퍼 상한(maxlen)은 목표 프레임 수와 같게 둔다. 가득 차면 리더가 기다리므로
            # 정상 동작에서는 오래된 프레임이 버려지지 않는다 (예외적 경합의 안전판).
            if self._buffer.maxlen != target:
                self._buffer = deque(self._buffer, maxlen=target)
            self._reader_started = True
            thread = threading.Thread(
                target=self._background_read_loop,
                name="botui-audio-reader",
                daemon=True,
            )
            self._reader_thread = thread
        thread.start()
        return True

    def _background_read_loop(self) -> None:
        """빈 자리가 있으면 audio.read() 를 읽어 버퍼에 채운다 (락을 잡은 채 읽지 않는다)."""
        try:
            while True:
                with self._buffer_lock:
                    while (
                        not self._closed
                        and not self._eof
                        and len(self._buffer) >= self._background_target
                    ):
                        self._buffer_lock.wait(timeout=BACKGROUND_BUFFER_FULL_WAIT_SECONDS)
                    if self._closed or self._eof:
                        return
                    audio = self.audio
                    self._reader_busy = True
                if audio is None:
                    with self._buffer_lock:
                        self._reader_busy = False
                        self._eof = True
                        self._buffer_lock.notify_all()
                    return
                try:
                    chunk = audio.read()
                except Exception:
                    logger.debug(
                        "백그라운드 버퍼 읽기 오류 — 스트림 종료로 처리", exc_info=True
                    )
                    chunk = b""
                with self._buffer_lock:
                    self._reader_busy = False
                    if self._closed:
                        return
                    if not chunk:
                        self._eof = True
                        self._buffer_lock.notify_all()
                        return
                    self._buffer.append(chunk)
                    self._buffer_lock.notify_all()
        except Exception:
            logger.debug("백그라운드 오디오 리더 스레드 종료", exc_info=True)
            with self._buffer_lock:
                self._reader_busy = False
                self._eof = True
                self._buffer_lock.notify_all()

    def _read_from_ring_buffer(self) -> bytes:
        """링 버퍼에서 프레임을 꺼낸다. 잠깐 비면 Condition 으로 짧게 기다린다."""
        deadline = time.monotonic() + BACKGROUND_BUFFER_READ_TIMEOUT_SECONDS
        with self._buffer_lock:
            while True:
                if self._buffer:
                    chunk = self._buffer.popleft()
                    self._silence_frames = 0
                    self._buffer_lock.notify_all()
                    return chunk
                if self._closed or self._eof:
                    return b""
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._buffer_lock.wait(timeout=min(remaining, 0.01))
            # 잠깐 기다려도 비어 있고 EOF 도 아니다. 여기서 길게 막으면 AudioPlayer 가
            # 뒤처졌다가 한꺼번에 따라잡으며 '배속'이 되므로, 짧은 무음 프레임으로 박자를
            # 맞춰 두고 리더가 데이터를 넣는 대로 이어 재생한다.
            if self._closed or self._eof:
                return b""
            self._silence_frames += 1
            if self._silence_frames > BACKGROUND_BUFFER_MAX_SILENCE_FRAMES:
                return b""
        return BACKGROUND_BUFFER_SILENCE_FRAME

    def read(self) -> bytes:
        if self._background_enabled:
            if not self._reader_started:
                self.start_background_reader()
            if self._reader_started:
                return self._read_from_ring_buffer()
        with self._buffer_lock:
            if self._buffer:
                return self._buffer.popleft()
            if self._closed or self._eof:
                return b""
            audio = self.audio
        if audio is None:
            return b""
        return audio.read()

    def is_opus(self) -> bool:
        return bool(self.audio is not None and self.audio.is_opus())

    def _mark_closed(self) -> bool:
        """닫힘 표시를 하고 버퍼를 비운다(처음 한 번만 True)."""
        with self._buffer_lock:
            if self._closed:
                return False
            self._closed = True
            self._eof = True
            self._buffer.clear()
            self._silence_frames = 0
            self._buffer_lock.notify_all()
            return True

    def _join_background_reader(self) -> None:
        thread = self._reader_thread
        if thread is None or thread is threading.current_thread():
            return
        try:
            if thread.is_alive():
                thread.join(timeout=BACKGROUND_BUFFER_JOIN_TIMEOUT_SECONDS)
        except RuntimeError:
            pass

    def cleanup(self) -> None:
        """오디오 소스를 정리한다. 여러 번 불려도 안전하다."""
        if not self._mark_closed():
            return
        audio = self.audio
        cleanup = getattr(audio, "cleanup", None)
        if callable(cleanup):
            try:
                cleanup()
            except Exception:
                logger.debug("오디오 소스 정리 중 오류(무시)", exc_info=True)
        # audio.cleanup() 이 스트림을 닫아 리더 스레드의 read() 를 깨운 뒤 합류한다
        self._join_background_reader()


class CrossfadeAudioSource(discord.AudioSource):
    """실시간 PCM 크로스페이드 믹서 (Bot UI 14.4 · 삼성 뮤직풍).

    현재 곡(outgoing) 프레임과 다음 곡(incoming) 프레임을 곡이 끝나기 전
    `remaining_seconds` 동안 선형(1.0→0.0 / 0.0→1.0)으로 섞는다. 프레임 진행에 따라
    incoming 비율이 0→1 로 올라가고, 끝나면 incoming 을 통째로 재생(pass-through)하며
    `on_handoff(source, True, incoming_seconds)` 를 한 번 부른다. 이 콜백은 AudioPlayer
    스레드에서 불리므로 봇이 이벤트 루프로 넘긴 뒤 transformer.original 을 incoming 으로
    교체한다. incoming 이 먼저 끝나면 페이드를 취소하고 `on_handoff(source, False, 0)` 을
    부른다. 모든 처리는 순수 파이썬 array('h') 로 이뤄지며 오디오 스레드를 막지 않는다.
    """

    def __init__(
        self,
        outgoing_source: discord.AudioSource,
        incoming_source: discord.AudioSource,
        *,
        remaining_seconds: float,
        fade_seconds: float = CROSSFADE_DEFAULT_SECONDS,
        on_handoff=None,
    ) -> None:
        self._outgoing: Optional[discord.AudioSource] = outgoing_source
        self._incoming: Optional[discord.AudioSource] = incoming_source
        self._pass_through: Optional[discord.AudioSource] = None
        try:
            remaining = float(remaining_seconds)
        except (TypeError, ValueError):
            remaining = 0.0
        if remaining != remaining or remaining <= 0:
            remaining = PCM_FRAME_SECONDS
        self._fade_seconds = max(0.0, float(fade_seconds or 0.0))
        self._total_frames = max(1, int(round(remaining / PCM_FRAME_SECONDS)))
        self._frames_consumed = 0
        self._incoming_bytes = 0
        self._on_handoff = on_handoff
        self._handed_off = False
        self._closed = False
        self._lock = threading.Lock()

    def remaining_seconds(self) -> float:
        """처음 붙었을 때 기준 남은 페이드 프레임 비율 (테스트·디버그용)."""
        return max(0.0, 1.0 - (self._frames_consumed / float(self._total_frames)))

    def read(self) -> bytes:
        with self._lock:
            if self._closed:
                return b""
            pass_through = self._pass_through
            outgoing = self._outgoing
            incoming = self._incoming
        if pass_through is not None:
            return pass_through.read()
        if incoming is None:
            return outgoing.read() if outgoing is not None else b""
        out_frame = outgoing.read() if outgoing is not None else b""
        try:
            in_frame = incoming.read()
        except Exception:
            logger.debug("크로스페이드 다음 곡 read 오류 — 페이드 취소", exc_info=True)
            in_frame = b""
        if not in_frame:
            # 들어오는 곡이 일찍 끝남(짧은 곡 · 스트림 실패) — 페이드를 접고 현재 곡을 그대로 재생
            self._abort_fade()
            return out_frame
        if not out_frame:
            # 현재 곡이 예상보다 일찍 끝남 — 이미 재생 중인 다음 곡으로 바로 인계
            self._incoming_bytes += len(in_frame)
            self._finish_handoff()
            return in_frame
        progress = min(1.0, self._frames_consumed / float(self._total_frames))
        self._frames_consumed += 1
        self._incoming_bytes += len(in_frame)
        mixed = mix_crossfade_frames(out_frame, in_frame, progress)
        if self._frames_consumed >= self._total_frames:
            self._finish_handoff()
        return mixed

    def _abort_fade(self) -> None:
        with self._lock:
            if self._handed_off or self._closed:
                return
            self._handed_off = True
            self._incoming = None
        self._fire(False, 0.0)

    def _finish_handoff(self) -> None:
        with self._lock:
            if self._handed_off or self._closed:
                return
            self._handed_off = True
            incoming = self._incoming
            self._pass_through = incoming
            self._outgoing = None
            self._incoming = None
            seconds = self._incoming_bytes / float(PCM_BYTES_PER_SECOND)
        self._fire(True, seconds)

    def _fire(self, handed_off: bool, incoming_seconds: float) -> None:
        callback = self._on_handoff
        if not callable(callback):
            return
        try:
            callback(self, bool(handed_off), float(incoming_seconds))
        except Exception:
            logger.debug("크로스페이드 인계 콜백 오류(무시)", exc_info=True)

    def is_opus(self) -> bool:
        return False

    def detach(self) -> None:
        """인계 뒤 소유권을 넘겼으므로 정리 없이 참조만 비운다."""
        with self._lock:
            self._outgoing = None
            self._incoming = None
            self._pass_through = None

    def cleanup(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._handed_off = True
            sources = (self._outgoing, self._incoming, self._pass_through)
            self._outgoing = None
            self._incoming = None
            self._pass_through = None
        seen: Set[int] = set()
        for source in sources:
            if source is None or id(source) in seen:
                continue
            seen.add(id(source))
            cleanup = getattr(source, "cleanup", None)
            if callable(cleanup):
                try:
                    cleanup()
                except Exception:
                    logger.debug("크로스페이드 소스 정리 오류(무시)", exc_info=True)


class DirectStreamAudioSource(PrebufferedAudioSource):
    """유튜브 직통 HTTPS 스트림 URL 을 ffmpeg 로 바로 읽는 소스.

    in-process yt-dlp 가 뽑은 URL 과 http_headers 를 FFmpegPCMAudio 에 직접 넘겨
    `python -m yt_dlp` 서브프로세스 콜드 스타트와 임시 파일 없이 재생한다.
    """

    def __init__(
        self,
        stream_url: str,
        *,
        http_headers: Optional[Dict[str, str]] = None,
        player_client: Optional[str] = None,
        executable: str = "ffmpeg",
        start_seconds: float = 0.0,
    ) -> None:
        self.stream_url = stream_url
        self.http_headers = {
            str(key): str(value)
            for key, value in dict(http_headers or {}).items()
            if key is not None and value is not None
        }
        self.player_client = player_client
        self.executable = executable
        self.start_seconds = max(0.0, float(start_seconds or 0.0))
        self.before_options = build_direct_ffmpeg_before_options(
            self.http_headers, start_seconds=self.start_seconds
        )
        super().__init__(None)
        try:
            self.audio = discord.FFmpegPCMAudio(
                stream_url,
                executable=executable,
                before_options=self.before_options,
                options=FFMPEG_OPTIONS,
            )
        except Exception:
            self.cleanup()
            raise


class PipedYTDLSource(PrebufferedAudioSource):
    """yt-dlp 표준출력 → ffmpeg 표준입력 파이프로 디스크 저장 없이 재생하는 소스."""

    def __init__(
        self,
        webpage_url: str,
        *,
        executable: str = "ffmpeg",
        player_client: Optional[str] = None,
        start_seconds: float = 0.0,
    ) -> None:
        super().__init__(None)
        self.webpage_url = webpage_url
        self.player_client = player_client
        self.start_seconds = max(0.0, float(start_seconds or 0.0))
        self.command = build_ytdlp_pipe_command(webpage_url, player_client=player_client)
        self.process: Optional[subprocess.Popen] = None
        self._stderr = PipeStderrDrain(None)
        self._failure_logged = False

        self.process = spawn_ytdlp_pipe_process(self.command)
        self._stderr = PipeStderrDrain(getattr(self.process, "stderr", None))
        try:
            ffmpeg_options = PIPE_FFMPEG_OPTIONS
            seek = format_seek_seconds(self.start_seconds)
            if seek:
                # stdin 파이프는 입력 탐색이 안 되므로 출력 옵션 `-ss` 로 그 지점까지 건너뛴다
                ffmpeg_options = f"{ffmpeg_options} -ss {seek}"
            ffmpeg_kwargs: Dict[str, object] = {
                "executable": executable,
                "pipe": True,
                "options": ffmpeg_options,
            }
            if PIPE_FFMPEG_BEFORE_OPTIONS:
                ffmpeg_kwargs["before_options"] = PIPE_FFMPEG_BEFORE_OPTIONS
            self.audio = discord.FFmpegPCMAudio(self.process.stdout, **ffmpeg_kwargs)
        except Exception:
            self.cleanup()
            raise

    def _poll_returncode(self) -> Optional[int]:
        proc = self.process
        if proc is None:
            return None
        try:
            return proc.poll()
        except Exception:
            return None

    def failure_snapshot(self) -> Optional[Dict[str, object]]:
        """yt-dlp 파이프가 스스로 비정상 종료(returncode != 0)했으면 오류 정보를 돌려준다.

        ffmpeg가 일찍 끝난 이유가 403·'봇 확인' 같은 파이프 자체의 시작 실패인지
        구분하는 데 쓰며, 이때만 stderr 마지막 ~400자를 로그로 남긴다.
        """
        code = self._poll_returncode()
        if code in (None, 0):
            return None
        stderr_tail = self._stderr.tail(
            PIPE_STDERR_LOG_LIMIT, wait_timeout=PIPE_PROCESS_TERMINATE_TIMEOUT_SECONDS
        )
        self._log_failure_once(code, stderr_tail)
        return {
            "returncode": code,
            "stderr": stderr_tail,
            "player_client": self.player_client,
        }

    def _log_failure_once(self, code: int, stderr_tail: str) -> None:
        if self._failure_logged:
            return
        self._failure_logged = True
        logger.warning(
            "yt-dlp 파이프 비정상 종료(code=%s, player_client=%s): %s",
            code,
            self.player_client or "default",
            stderr_tail or "(stderr 없음)",
        )

    def cleanup(self) -> None:
        """ffmpeg 와 yt-dlp 프로세스를 모두 정리한다. 여러 번 불려도 안전하다."""
        if not self._mark_closed():
            return
        # yt-dlp 를 먼저 끝내서 ffmpeg 표준입력 파이프가 EOF 되게 한 뒤,
        # discord.py 의 파이프 writer 스레드가 끝나길 기다렸다가 ffmpeg 를 정리한다.
        # (cleanup 뒤 _stdin 이 MISSING 이 된 상태를 writer 스레드가 만지지 않도록)
        self._terminate_process()
        audio = self.audio
        writer_thread = getattr(audio, "_pipe_writer_thread", None)
        join = getattr(writer_thread, "join", None)
        if callable(join):
            try:
                join(timeout=PIPE_PROCESS_TERMINATE_TIMEOUT_SECONDS)
            except Exception:
                pass
        cleanup = getattr(audio, "cleanup", None)
        if callable(cleanup):
            try:
                cleanup()
            except Exception:
                logger.debug("ffmpeg 파이프 정리 중 오류(무시)", exc_info=True)
        # 백그라운드 리더 스레드가 ffmpeg 표준출력 read() 에서 빠져나오길 잠깐 기다린다
        self._join_background_reader()

    def _terminate_process(self) -> None:
        proc = self.process
        if proc is None:
            self._stderr.finish(timeout=PIPE_PROCESS_TERMINATE_TIMEOUT_SECONDS)
            return
        terminated_by_us = False
        try:
            if proc.poll() is None:
                terminated_by_us = True
                proc.terminate()
                try:
                    proc.wait(timeout=PIPE_PROCESS_TERMINATE_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=PIPE_PROCESS_TERMINATE_TIMEOUT_SECONDS)
                    except subprocess.TimeoutExpired:
                        logger.warning(
                            "yt-dlp 파이프 프로세스를 종료하지 못했어요 (pid=%s)",
                            getattr(proc, "pid", "?"),
                        )
        except Exception:
            logger.debug("yt-dlp 파이프 프로세스 종료 중 오류(무시)", exc_info=True)
        finally:
            self._stderr.finish(timeout=PIPE_PROCESS_TERMINATE_TIMEOUT_SECONDS)
            if not terminated_by_us:
                code = self._poll_returncode()
                if code not in (None, 0):
                    self._log_failure_once(
                        code, self._stderr.tail(PIPE_STDERR_LOG_LIMIT)
                    )
            for name in ("stdout", "stdin", "stderr"):
                stream = getattr(proc, name, None)
                close = getattr(stream, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass


def is_drm_download_error(exc: Exception) -> bool:
    """yt-dlp 예외 메시지에 DRM 관련 문구가 있는지 대소문자 구분 없이 확인한다."""
    return "drm" in str(exc).lower()


# run_with_drm_fallback 기본 폴백 클라이언트(기존 동작 유지: android 1회)
DEFAULT_DRM_FALLBACK_PLAYER_CLIENTS: Tuple[str, ...] = ("android",)


# yt-dlp 기본 클라이언트가 실패했을 때 다른 클라이언트로 다시 시도할 만한 오류 문구
YOUTUBE_CLIENT_FALLBACK_ERROR_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "http error 403",
    "403: forbidden",
    "unable to download api page",
    "requested format is not available",
    "only images are available",
)


def is_youtube_client_fallback_error(exc: Exception) -> bool:
    """기본 클라이언트 문제(DRM·403·'봇 확인')로 android 재시도가 의미 있는 오류인지."""
    if is_drm_download_error(exc):
        return True
    low = str(exc).lower()
    return any(marker in low for marker in YOUTUBE_CLIENT_FALLBACK_ERROR_MARKERS)


def build_drm_fallback_ytdl_options(
    base_options: Optional[dict] = None, *, player_client: str = "android"
) -> dict:
    """YTDL_OPTIONS(또는 지정한 옵션)에 DRM 폴백용 extractor_args를 얹은 복사본을 만든다."""
    source = YTDL_OPTIONS if base_options is None else base_options
    options = copy.deepcopy(source)
    options["extractor_args"] = {
        "youtube": {"player_client": [player_client or "android"]}
    }
    return options


def looks_like_playlist_url(query: str) -> bool:
    """URL이 재생목록(플레이리스트) 링크인지 확인한다. (list= 파라미터 또는 /playlist 경로)"""
    text = (query or "").strip()
    if not text:
        return False
    candidate = text if "://" in text else f"https://{text}"
    try:
        parsed = urllib.parse.urlparse(candidate)
    except ValueError:
        return "list=" in text or "/playlist" in text
    if "/playlist" in parsed.path:
        return True
    return "list" in urllib.parse.parse_qs(parsed.query)


def build_playlist_ytdl_options(base_options: Optional[dict] = None) -> dict:
    """플레이리스트 전체를 빠르게 훑기 위한 yt-dlp 옵션을 만든다.

    extract_flat으로 영상별 스트림 URL은 나중에 재생 직전에 하나씩 풀고,
    playlistend로 무한 YouTube Mix 같은 재생목록이 끝없이 길어지지 않게 제한한다.
    """
    source = YTDL_OPTIONS if base_options is None else base_options
    options = copy.deepcopy(source)
    options.update(
        {
            "noplaylist": False,
            "extract_flat": "in_playlist",
            "playlistend": MAX_PLAYLIST_TRACKS,
        }
    )
    return options


def build_search_ytdl_options(base_options: Optional[dict] = None) -> dict:
    """검색어(`ytsearch1:`) 결과를 가볍게 훑기 위한 yt-dlp 옵션을 만든다.

    extract_flat으로 제목·길이·영상 주소만 받고 실제 오디오 포맷은 파이프 yt-dlp가
    재생하면서 한 번만 풀게 해, 검색어 재생 시 같은 영상의 포맷을 두 번 조회하던
    지연을 없앤다.
    """
    source = YTDL_OPTIONS if base_options is None else base_options
    options = copy.deepcopy(source)
    options.update(
        {
            "extract_flat": "in_playlist",
            # Bot UI 12.3: 검색 폴백은 가볍고 빠르게 — 소켓 대기 5초·경고 끄기·지연 플레이리스트
            "socket_timeout": 5,
            "no_warnings": True,
            "quiet": True,
            "lazy_playlist": True,
        }
    )
    return options


def run_with_drm_fallback(
    attempt,
    base_options: Optional[dict] = None,
    *,
    before_retry=None,
    should_retry=None,
    fallback_clients: Optional[Sequence[str]] = None,
    on_success=None,
):
    """attempt(options)를 실행하고, DRM·유튜브 클라이언트 오류면 다른 클라이언트로 재시도한다.

    attempt()는 받은 옵션으로 실제 yt-dlp 호출을 수행하는 함수다.
    should_retry 를 주면 그 판정 함수로 재시도 여부를 정한다(기본: DRM 오류만).
    fallback_clients 를 주면 그 순서대로(예: android → web_embedded → web_safari) 차례로 시도하고,
    없으면 기존처럼 android 클라이언트로 1회만 재시도한다.
    재시도 전에 before_retry가 있으면 호출해 이전 시도의 임시 파일을 정리할 수 있다.
    on_success(client) 가 있으면 성공한 클라이언트(None = 기본 자동 선택)를 알려 준다.
    """
    base = copy.deepcopy(YTDL_OPTIONS if base_options is None else base_options)
    predicate = should_retry or is_drm_download_error
    clients = (
        tuple(fallback_clients)
        if fallback_clients is not None
        else DEFAULT_DRM_FALLBACK_PLAYER_CLIENTS
    )
    try:
        result = attempt(base)
    except yt_dlp.utils.DownloadError as exc:
        last_error: yt_dlp.utils.DownloadError = exc
    else:
        if on_success is not None:
            on_success(None)
        return result

    for client in clients:
        if not predicate(last_error):
            raise last_error
        if is_drm_download_error(last_error):
            logger.warning(
                "YouTube DRM 오류 감지 — %s 클라이언트로 재시도: %s", client, last_error
            )
        else:
            logger.warning(
                "YouTube 클라이언트 오류 감지 — %s 클라이언트로 재시도: %s",
                client,
                last_error,
            )
        if before_retry is not None:
            before_retry()
        try:
            result = attempt(build_drm_fallback_ytdl_options(base, player_client=client))
        except yt_dlp.utils.DownloadError as exc:
            last_error = exc
        else:
            if on_success is not None:
                on_success(client)
            return result
    raise last_error


# ---------------------------------------------------------------------------
# Bot UI 12.3 — 초고속 검색 (직통 youtubei + TTL 검색 캐시)
# ---------------------------------------------------------------------------
# 검색 결과는 자주 같은 검색어를 다시 찾으므로 10분 TTL · 최대 128개 인메모리 캐시.
# 키는 (공백 정리·소문자 검색어, 개수) — 반복 검색은 yt-dlp 를 부르지 않고 ~1ms 에 돌려준다.
SEARCH_CACHE_TTL_SECONDS = 600
SEARCH_CACHE_MAX_ENTRIES = 128
_SEARCH_CACHE: "OrderedDict[Tuple[str, int], Tuple[List[Dict[str, Any]], float]]" = OrderedDict()
_SEARCH_CACHE_LOCK = threading.Lock()
# 직접 YouTube 검색(youtubei/v1/search) — yt-dlp 프로세스·초기화 없이 한 번의 POST 로 끝낸다.
YOUTUBE_INNERTUBE_SEARCH_URL = "https://www.youtube.com/youtubei/v1/search?prettyPrint=false"
YOUTUBE_INNERTUBE_API_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
YOUTUBE_INNERTUBE_CLIENT_NAME = "WEB"
YOUTUBE_INNERTUBE_CLIENT_VERSION = "2.20241226.01.00"
SEARCH_DIRECT_TIMEOUT_SECONDS = 2.5


def normalize_search_cache_key(query: str, limit: int) -> Tuple[str, int]:
    """검색 캐시 키 — 앞뒤·연속 공백 정리 + 소문자 + 요청 개수."""
    text = " ".join((query or "").lower().split())
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = MAX_SEARCH_RESULTS
    return text, max(1, min(count, MAX_SEARCH_RESULTS))


def _copy_search_results(results: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [dict(item) for item in results if isinstance(item, dict)]


def get_cached_search_results(
    query: str, limit: int = MAX_SEARCH_RESULTS, *, now: Optional[float] = None
) -> Optional[List[Dict[str, Any]]]:
    """캐시에 있고 아직 TTL 안이면 검색 결과 사본을, 아니면 None 을 돌려준다."""
    key = normalize_search_cache_key(query, limit)
    if not key[0]:
        return None
    now_ts = time.time() if now is None else float(now)
    with _SEARCH_CACHE_LOCK:
        entry = _SEARCH_CACHE.get(key)
        if entry is None:
            return None
        results, expires_at = entry
        if now_ts >= expires_at:
            _SEARCH_CACHE.pop(key, None)
            return None
        _SEARCH_CACHE.move_to_end(key)
        return _copy_search_results(results)


def cache_search_results(
    query: str,
    limit: int,
    results: Sequence[Dict[str, Any]],
    *,
    now: Optional[float] = None,
) -> bool:
    """검색 결과를 TTL 캐시에 저장한다. 빈 결과는 캐시하지 않는다. 오래된 항목부터 내보낸다."""
    key = normalize_search_cache_key(query, limit)
    if not key[0] or not results:
        return False
    now_ts = time.time() if now is None else float(now)
    stored = _copy_search_results(results)
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE.pop(key, None)
        _SEARCH_CACHE[key] = (stored, now_ts + SEARCH_CACHE_TTL_SECONDS)
        while len(_SEARCH_CACHE) > SEARCH_CACHE_MAX_ENTRIES:
            _SEARCH_CACHE.popitem(last=False)
    return True


def clear_search_cache() -> None:
    """테스트용: 검색 TTL 캐시를 비운다."""
    with _SEARCH_CACHE_LOCK:
        _SEARCH_CACHE.clear()


def _youtubei_text(value: Any) -> str:
    """youtubei 응답의 텍스트 노드(simpleText / runs / content)에서 문자열만 꺼낸다."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        simple = value.get("simpleText")
        if isinstance(simple, str) and simple.strip():
            return simple.strip()
        runs = value.get("runs")
        if isinstance(runs, list):
            text = "".join(
                str(run.get("text") or "")
                for run in runs
                if isinstance(run, dict)
            ).strip()
            if text:
                return text
        content = value.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def parse_youtubei_duration(text: str) -> Optional[int]:
    """`4:41` · `1:02:03` 같은 길이 문자열을 초로 바꾼다. 해석 못 하면 None."""
    raw = (text or "").strip()
    if not raw:
        return None
    parts = raw.split(":")
    if not 1 <= len(parts) <= 3:
        return None
    total = 0
    for part in parts:
        part = part.strip()
        if not part.isdigit():
            return None
        total = total * 60 + int(part)
    return total


def _iter_video_renderers(node: Any) -> Iterable[Dict[str, Any]]:
    """youtubei 검색 응답 JSON 트리에서 videoRenderer 들을 순서대로 찾는다."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "videoRenderer" and isinstance(value, dict):
                yield value
            else:
                yield from _iter_video_renderers(value)
    elif isinstance(node, list):
        for item in node:
            yield from _iter_video_renderers(item)


def _video_renderer_is_live(vr: Dict[str, Any]) -> bool:
    for badge in vr.get("badges") or []:
        if not isinstance(badge, dict):
            continue
        renderer = badge.get("metadataBadgeRenderer") or {}
        label = str(renderer.get("label") or "").strip().upper()
        style = str(renderer.get("style") or "").strip().upper()
        if "LIVE" in label or "LIVE" in style:
            return True
    for overlay in vr.get("thumbnailOverlays") or []:
        if not isinstance(overlay, dict):
            continue
        status = overlay.get("thumbnailOverlayTimeStatusRenderer") or {}
        if str(status.get("style") or "").upper() == "LIVE":
            return True
    return False


def parse_youtubei_search_response(
    payload: Any, limit: int = MAX_SEARCH_RESULTS
) -> List[Dict[str, Any]]:
    """youtubei/v1/search JSON 응답에서 영상 검색 결과를 검색 API 공통 dict 모양으로 뽑는다.

    - 예정 라이브(upcomingEventData)·재생 시간 없는 쇼츠/광고는 건너뛴다.
    - 결과 모양: {id, title, uploader, duration, thumbnail, webpage_url, is_live}
    """
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = MAX_SEARCH_RESULTS
    count = max(1, min(count, MAX_SEARCH_RESULTS))
    results: List[Dict[str, Any]] = []
    for vr in _iter_video_renderers(payload):
        video_id = str(vr.get("videoId") or "").strip()
        if not video_id:
            continue
        if vr.get("upcomingEventData"):
            continue  # 시작 전 라이브 예약
        is_live = _video_renderer_is_live(vr)
        length_text = _youtubei_text(vr.get("lengthText"))
        duration: Optional[int] = parse_youtubei_duration(length_text)
        if duration is None and not is_live:
            continue  # 길이 없는 항목(쇼츠·재생 불가)은 거른다
        title = _youtubei_text(vr.get("title")) or "제목 없음"
        uploader = (
            _youtubei_text(vr.get("ownerText"))
            or _youtubei_text(vr.get("longBylineText"))
            or _youtubei_text(vr.get("shortBylineText"))
        )
        thumbnail: Optional[str] = None
        thumbnails = (vr.get("thumbnail") or {}).get("thumbnails") or []
        if thumbnails and isinstance(thumbnails[-1], dict):
            thumbnail = thumbnails[-1].get("url")
        results.append(
            {
                "id": video_id,
                "title": title,
                "uploader": uploader,
                "duration": duration,
                "thumbnail": thumbnail,
                "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
                "is_live": bool(is_live),
            }
        )
        if len(results) >= count:
            break
    return results


def search_youtube_direct(
    query: str,
    limit: int = MAX_SEARCH_RESULTS,
    *,
    timeout: float = SEARCH_DIRECT_TIMEOUT_SECONDS,
) -> List[Dict[str, Any]]:
    """yt-dlp 없이 youtubei/v1/search 에 한 번 POST 해서 검색 결과를 바로 받는다 (~0.5초)."""
    text = (query or "").strip()
    if not text:
        return []
    payload = {
        "context": {
            "client": {
                "clientName": YOUTUBE_INNERTUBE_CLIENT_NAME,
                "clientVersion": YOUTUBE_INNERTUBE_CLIENT_VERSION,
                "hl": "ko",
                "gl": "KR",
            }
        },
        "query": text,
    }
    url = f"{YOUTUBE_INNERTUBE_SEARCH_URL}&key={YOUTUBE_INNERTUBE_API_KEY}"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept-Language": "ko-KR,ko;q=0.9",
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
            ),
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
    data = json.loads(body.decode("utf-8", "replace"))
    return parse_youtubei_search_response(data, limit)


def _extract_youtube_video_id(url: str) -> str:
    """유튜브 주소에서 영상 ID(v=...)만 꺼낸다. 없으면 빈 문자열."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return ""
    if parsed.netloc.lower().endswith("youtu.be"):
        return parsed.path.strip("/").split("/")[0]
    query = urllib.parse.parse_qs(parsed.query)
    video_id = (query.get("v") or [""])[0].strip()
    if video_id:
        return video_id
    parts = parsed.path.strip("/").split("/")
    if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live"):
        return parts[1]
    return ""


def _search_results_from_ytdlp_flat(
    text: str, count: int
) -> List[Dict[str, Any]]:
    """yt-dlp flat 검색(`ytsearchN:`) 폴백 — 직통 youtubei 검색이 실패했을 때만 쓴다.

    extract_flat 이라 오디오 포맷을 풀지 않으므로 DRM 폴백 재시도 없이 한 번만 부른다.
    """
    target = f"ytsearch{count}:{text}"
    options = build_search_ytdl_options()
    with yt_dlp.YoutubeDL(options) as ydl:
        info = ydl.extract_info(target, download=False)
    if not isinstance(info, dict):
        return []
    entries = info.get("entries")
    if entries is None:
        entries = [info]
    results: List[Dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("_type") in ("playlist", "multi_video"):
            continue
        if entry.get("live_status") == "is_upcoming":
            continue
        webpage_url = (entry.get("webpage_url") or entry.get("original_url") or "").strip()
        raw_url = (entry.get("url") or "").strip()
        if raw_url.startswith(("http://", "https://")) and not webpage_url:
            webpage_url = raw_url
        video_id = str(entry.get("id") or "").strip()
        if not webpage_url:
            if video_id:
                webpage_url = f"https://www.youtube.com/watch?v={video_id}"
        if not webpage_url:
            continue
        if not video_id:
            video_id = _extract_youtube_video_id(webpage_url)
        thumbnail = entry.get("thumbnail")
        if not thumbnail:
            thumbnails = entry.get("thumbnails") or []
            if thumbnails and isinstance(thumbnails[-1], dict):
                thumbnail = thumbnails[-1].get("url")
        results.append(
            {
                "id": video_id,
                "title": entry.get("title") or "제목 없음",
                "uploader": entry.get("uploader") or entry.get("channel") or "",
                "duration": entry.get("duration"),
                "thumbnail": thumbnail,
                "webpage_url": webpage_url,
                "is_live": bool(entry.get("is_live")),
            }
        )
        if len(results) >= count:
            break
    return results


def extract_search_results_sync(
    query: str,
    limit: int = MAX_SEARCH_RESULTS,
    *,
    allow_ytdlp_fallback: bool = True,
) -> List[Dict[str, Any]]:
    """웹 대시보드 검색용 — 유튜브 영상 검색 결과를 가벼운 dict 목록으로 돌려준다.

    Bot UI 12.3 최적화:
    1. TTL 10분·128개 인메모리 검색 캐시 (같은 검색어는 즉시 ~1ms)
    2. youtubei/v1/search 직통 POST (~0.5초, yt-dlp 초기화 없음)
    3. 위가 실패하거나 0건이면 yt-dlp flat 검색(`ytsearchN:`)으로 폴백

    Bot UI 12.5: `allow_ytdlp_fallback=False` (실시간 타이핑 검색 live=1) 면
    youtubei 직통만 쓰고 yt-dlp 프로세스는 전혀 띄우지 않는다.
    """
    text = (query or "").strip()
    if not text:
        return []
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = MAX_SEARCH_RESULTS
    count = max(1, min(count, MAX_SEARCH_RESULTS))

    cached = get_cached_search_results(text, count)
    if cached is not None:
        return cached

    results: List[Dict[str, Any]] = []
    try:
        results = search_youtube_direct(text, count)
    except Exception as exc:
        logger.debug("직통 유튜브 검색 실패 — yt-dlp 폴백: %s", exc)
        results = []
    if not results and allow_ytdlp_fallback:
        try:
            results = _search_results_from_ytdlp_flat(text, count)
        except Exception as exc:
            logger.warning("yt-dlp flat 검색 실패: %s", exc)
            results = []
    if results:
        cache_search_results(text, count, results)
    return results


def remove_local_file(path: Optional[str]) -> None:
    """로컬 폴백으로 내려받은 임시 오디오 파일과 빈 임시 폴더를 정리한다."""
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        logger.warning("임시 파일을 삭제하지 못했어요: %s", path)
    parent = os.path.dirname(path)
    if parent and os.path.basename(parent).startswith(TEMP_AUDIO_PREFIX):
        try:
            if os.path.isdir(parent) and not os.listdir(parent):
                os.rmdir(parent)
        except OSError:
            pass


class MusicError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 오류."""


# ---------------------------------------------------------------------------
# OP.GG 롤 전적 조회
# ---------------------------------------------------------------------------
OPGG_REGION = "kr"
OPGG_DEFAULT_TAG = "KR1"
OPGG_TIMEOUT_SECONDS = 20.0
OPGG_SOCK_CONNECT_SECONDS = 10.0
OPGG_MAX_ATTEMPTS = 2  # 첫 시도 + 타임아웃·연결 오류 시 1회 자동 재시도
OPGG_MAX_CHAMPIONS = 3
OPGG_MAX_RECENT_GAMES = 5
OPGG_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
OPGG_HEADERS = {
    "User-Agent": OPGG_USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}
OPGG_NOT_FOUND_MESSAGE = "존재하지 않는 소환사예요. 닉네임#태그를 확인해 주세요."
OPGG_PARSE_ERROR_MESSAGE = (
    "OP.GG 페이지에서 전적 정보를 찾지 못했어요. 잠시 후 다시 시도해 주세요."
)
OPGG_TIER_NAMES = {
    "iron": "아이언",
    "bronze": "브론즈",
    "silver": "실버",
    "gold": "골드",
    "platinum": "플래티넘",
    "emerald": "에메랄드",
    "diamond": "다이아몬드",
    "master": "마스터",
    "grandmaster": "그랜드마스터",
    "challenger": "챌린저",
    "unranked": "언랭크",
}
OPGG_APEX_TIERS = {"master", "grandmaster", "challenger"}
OPGG_RESULT_LABELS = {
    "WIN": "**승리**",
    "LOSE": "**패배**",
    "REMAKE": "**무효**",
    "DRAW": "**무승부**",
}
OPGG_EMBED_SPACER = "\u200b"

# OP.GG가 영문으로 주는 챔피언 이름을 한국어로 바꾼다.
# Riot Data Dragon ko_KR(16.24.1, 173명) 기준 내장 매핑이라 네트워크가 없거나
# Data Dragon 요청이 실패해도 항상 한국어 이름이 나온다. 첫 조회 때 Data Dragon
# 목록을 한 번 더 불러와 최신 챔피언을 보강한다.
OPGG_CHAMPION_KO = {
    "Aatrox": "아트록스",
    "Ahri": "아리",
    "Akali": "아칼리",
    "Akshan": "아크샨",
    "Alistar": "알리스타",
    "Ambessa": "암베사",
    "Amumu": "아무무",
    "Anivia": "애니비아",
    "Annie": "애니",
    "Aphelios": "아펠리오스",
    "Ashe": "애쉬",
    "Aurelion Sol": "아우렐리온 솔",
    "Aurora": "오로라",
    "Azir": "아지르",
    "Bard": "바드",
    "Bel'Veth": "벨베스",
    "Blitzcrank": "블리츠크랭크",
    "Brand": "브랜드",
    "Braum": "브라움",
    "Briar": "브라이어",
    "Caitlyn": "케이틀린",
    "Camille": "카밀",
    "Cassiopeia": "카시오페아",
    "Cho'Gath": "초가스",
    "Corki": "코르키",
    "Darius": "다리우스",
    "Diana": "다이애나",
    "Dr. Mundo": "문도 박사",
    "Draven": "드레이븐",
    "Ekko": "에코",
    "Elise": "엘리스",
    "Evelynn": "이블린",
    "Ezreal": "이즈리얼",
    "Fiddlesticks": "피들스틱",
    "Fiora": "피오라",
    "Fizz": "피즈",
    "Galio": "갈리오",
    "Gangplank": "갱플랭크",
    "Garen": "가렌",
    "Gnar": "나르",
    "Gragas": "그라가스",
    "Graves": "그레이브즈",
    "Gwen": "그웬",
    "Hecarim": "헤카림",
    "Heimerdinger": "하이머딩거",
    "Hwei": "흐웨이",
    "Illaoi": "일라오이",
    "Irelia": "이렐리아",
    "Ivern": "아이번",
    "Janna": "잔나",
    "Jarvan IV": "자르반 4세",
    "Jax": "잭스",
    "Jayce": "제이스",
    "Jhin": "진",
    "Jinx": "징크스",
    "K'Sante": "크산테",
    "Kai'Sa": "카이사",
    "Kalista": "칼리스타",
    "Karma": "카르마",
    "Karthus": "카서스",
    "Kassadin": "카사딘",
    "Katarina": "카타리나",
    "Kayle": "케일",
    "Kayn": "케인",
    "Kennen": "케넨",
    "Kha'Zix": "카직스",
    "Kindred": "킨드레드",
    "Kled": "클레드",
    "Kog'Maw": "코그모",
    "LeBlanc": "르블랑",
    "Lee Sin": "리 신",
    "Leona": "레오나",
    "Lillia": "릴리아",
    "Lissandra": "리산드라",
    "Locke": "로크",
    "Lucian": "루시안",
    "Lulu": "룰루",
    "Lux": "럭스",
    "Malphite": "말파이트",
    "Malzahar": "말자하",
    "Maokai": "마오카이",
    "Master Yi": "마스터 이",
    "Mel": "멜",
    "Milio": "밀리오",
    "Miss Fortune": "미스 포츈",
    "Mordekaiser": "모데카이저",
    "Morgana": "모르가나",
    "Naafiri": "나피리",
    "Nami": "나미",
    "Nasus": "나서스",
    "Nautilus": "노틸러스",
    "Neeko": "니코",
    "Nidalee": "니달리",
    "Nilah": "닐라",
    "Nocturne": "녹턴",
    "Nunu & Willump": "누누와 윌럼프",
    "Olaf": "올라프",
    "Orianna": "오리아나",
    "Ornn": "오른",
    "Pantheon": "판테온",
    "Poppy": "뽀삐",
    "Pyke": "파이크",
    "Qiyana": "키아나",
    "Quinn": "퀸",
    "Rakan": "라칸",
    "Rammus": "람머스",
    "Rek'Sai": "렉사이",
    "Rell": "렐",
    "Renata Glasc": "레나타 글라스크",
    "Renekton": "레넥톤",
    "Rengar": "렝가",
    "Riven": "리븐",
    "Rumble": "럼블",
    "Ryze": "라이즈",
    "Samira": "사미라",
    "Sejuani": "세주아니",
    "Senna": "세나",
    "Seraphine": "세라핀",
    "Sett": "세트",
    "Shaco": "샤코",
    "Shen": "쉔",
    "Shyvana": "쉬바나",
    "Singed": "신지드",
    "Sion": "사이온",
    "Sivir": "시비르",
    "Skarner": "스카너",
    "Smolder": "스몰더",
    "Sona": "소나",
    "Soraka": "소라카",
    "Swain": "스웨인",
    "Sylas": "사일러스",
    "Syndra": "신드라",
    "Tahm Kench": "탐 켄치",
    "Taliyah": "탈리야",
    "Talon": "탈론",
    "Taric": "타릭",
    "Teemo": "티모",
    "Thresh": "쓰레쉬",
    "Tristana": "트리스타나",
    "Trundle": "트런들",
    "Tryndamere": "트린다미어",
    "Twisted Fate": "트위스티드 페이트",
    "Twitch": "트위치",
    "Udyr": "우디르",
    "Urgot": "우르곳",
    "Varus": "바루스",
    "Vayne": "베인",
    "Veigar": "베이가",
    "Vel'Koz": "벨코즈",
    "Vex": "벡스",
    "Vi": "바이",
    "Viego": "비에고",
    "Viktor": "빅토르",
    "Vladimir": "블라디미르",
    "Volibear": "볼리베어",
    "Warwick": "워윅",
    "Wukong": "오공",
    "Xayah": "자야",
    "Xerath": "제라스",
    "Xin Zhao": "신 짜오",
    "Yasuo": "야스오",
    "Yone": "요네",
    "Yorick": "요릭",
    "Yunara": "유나라",
    "Yuumi": "유미",
    "Zaahen": "자헨",
    "Zac": "자크",
    "Zed": "제드",
    "Zeri": "제리",
    "Ziggs": "직스",
    "Zilean": "질리언",
    "Zoe": "조이",
    "Zyra": "자이라",
    # Data Dragon id가 표시 이름과 다른 챔피언 별칭
    "MonkeyKing": "오공",
    "Nunu": "누누와 윌럼프",
    "Renata": "레나타 글라스크",
}
OPGG_POSITION_NAMES_KO = {
    "TOP": "탑",
    "JUNGLE": "정글",
    "JNG": "정글",
    "MID": "미드",
    "MIDDLE": "미드",
    "ADC": "원딜",
    "BOT": "원딜",
    "BOTTOM": "원딜",
    "DUO_CARRY": "원딜",
    "SUPPORT": "서폿",
    "SUP": "서폿",
    "UTILITY": "서폿",
    "DUO_SUPPORT": "서폿",
    "NONE": "",
}
OPGG_QUEUE_NAMES_KO = {
    "Ranked Solo/Duo": "솔로랭크",
    "Ranked Solo": "솔로랭크",
    "Solo/Duo": "솔로랭크",
    "Solo Ranked": "솔로랭크",
    "Ranked Flex": "자유랭크",
    "Ranked Flex 5v5": "자유랭크",
    "Flex Ranked": "자유랭크",
    "Flex": "자유랭크",
    "Swiftplay": "신속 대전",
    "Normal": "일반",
    "Quickplay": "일반",
    "Normal Draft": "일반",
    "Normal Blind": "일반",
    "Draft Pick": "일반",
    "Blind Pick": "일반",
    "ARAM": "무작위 총력전",
    "ARAM 5v5": "무작위 총력전",
    "Intermediate": "AI 상대 대전",
    "Intro": "AI 상대 대전",
    "Beginner": "AI 상대 대전",
    "Bot": "AI 상대 대전",
    "Co-op vs AI": "AI 상대 대전",
    "Coop vs AI": "AI 상대 대전",
    "Arena": "아레나",
    "URF": "우르프",
    "ARURF": "우르프",
    "Custom": "사용자 설정",
    "Custom Game": "사용자 설정",
    "One for All": "원 포 올",
    "Ultimate Spellbook": "궁극기 주문서",
    "Clash": "격전",
}

DDRAGON_VERSIONS_URL = "https://ddragon.leagueoflegends.com/api/versions.json"
DDRAGON_CHAMPION_URL_TEMPLATE = (
    "https://ddragon.leagueoflegends.com/cdn/{version}/data/ko_KR/champion.json"
)
DDRAGON_TIMEOUT_SECONDS = 2.0


def _normalize_opgg_key(text: str) -> str:
    """챔피언/포지션/큐 이름 비교용 키: 소문자로 만들고 공백·기호를 제거한다."""
    return re.sub(r"[^0-9a-z가-힣]", "", (text or "").lower())


OPGG_CHAMPION_KO_INDEX = {
    _normalize_opgg_key(name): korean for name, korean in OPGG_CHAMPION_KO.items()
}
OPGG_POSITION_NAMES_KO_INDEX = {
    _normalize_opgg_key(code): korean for code, korean in OPGG_POSITION_NAMES_KO.items()
}
OPGG_QUEUE_NAMES_KO_INDEX = {
    _normalize_opgg_key(name): korean for name, korean in OPGG_QUEUE_NAMES_KO.items()
}
# Data Dragon에서 런타임에 불러온 챔피언 한국어 이름(내장 매핑을 덮어쓴다)
_OPGG_CHAMPION_KO_REMOTE: Dict[str, str] = {}
_DDRAGON_CHAMPION_LOAD_ATTEMPTED = False

OPGG_FLIGHT_CHUNK_RE = re.compile(
    r'self\.__next_f\.push\(\[1,\s*("(?:[^"\\]|\\.)*")\s*\]\)'
)
OPGG_PROFILE_ICON_RE = re.compile(
    r'https?://[^"\\\s]+/profile_icons/profileIcon\d+\.[A-Za-z0-9]+'
)
OPGG_SUMMONER_OBJ_RE = re.compile(r'"summoner":(\{[^{}]*\})')


class OpggError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 OP.GG 조회 오류."""

    def __init__(self, message: str, *, not_found: bool = False) -> None:
        super().__init__(message)
        self.not_found = not_found


@dataclass
class SummonerQuery:
    name: str
    tag: str

    @property
    def display(self) -> str:
        return f"{self.name}#{self.tag}"


@dataclass
class RankInfo:
    tier: str = ""          # 예: "Diamond 1" (빈 값이면 언랭크)
    lp: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0

    @property
    def is_unranked(self) -> bool:
        text = (self.tier or "").strip().lower()
        return not text or text in ("unranked", "언랭크")


@dataclass
class ChampionStat:
    name: str
    games: int = 0
    wins: int = 0
    losses: int = 0
    win_rate: float = 0.0
    kda: Optional[float] = None


@dataclass
class RecentGame:
    result: str = ""
    champion: str = ""
    kills: int = 0
    deaths: int = 0
    assists: int = 0
    kda_text: str = ""
    queue_name: str = ""
    position: str = ""


@dataclass
class SummonerProfile:
    name: str
    tag: str
    level: Optional[int] = None
    profile_icon_url: Optional[str] = None
    solo_rank: Optional[RankInfo] = None
    flex_rank: Optional[RankInfo] = None
    champions: List[ChampionStat] = field(default_factory=list)
    recent_games: List[RecentGame] = field(default_factory=list)
    url: str = ""


def parse_summoner_query(raw: str) -> SummonerQuery:
    """'닉네임#태그' 입력을 닉네임/태그로 나눈다. 태그를 빼면 KR1로 본다."""
    text = (raw or "").strip().replace("＃", "#")
    if not text:
        raise ValueError("소환사 닉네임을 입력해 주세요.")
    if "#" in text:
        name, _, tag = text.rpartition("#")
        name = name.strip()
        tag = tag.strip()
    else:
        name, tag = text, ""
    if not name:
        raise ValueError("소환사 닉네임을 입력해 주세요.")
    if not tag:
        tag = OPGG_DEFAULT_TAG
    return SummonerQuery(name=name, tag=tag)


def build_opgg_url(name: str, tag: str) -> str:
    # https://op.gg/summoners/... 는 308 리다이렉트를 한 번 더 거치므로
    # 리다이렉트 없이 바로 열리는 /lol/summoners/ 경로를 쓴다.
    return (
        f"https://op.gg/lol/summoners/{OPGG_REGION}/"
        f"{urllib.parse.quote(name)}-{urllib.parse.quote(tag)}"
    )


def build_opgg_ai_url(name: str, tag: str) -> str:
    return (
        f"https://op.gg/lol/summoners/{OPGG_REGION}/"
        f"{urllib.parse.quote(name)}-{urllib.parse.quote(tag)}/ai.json"
    )


def extract_opgg_flight(html_text: str) -> str:
    """OP.GG 페이지(Next.js App Router)의 self.__next_f.push RSC 페이로드를 합친다."""
    chunks: List[str] = []
    for match in OPGG_FLIGHT_CHUNK_RE.finditer(html_text or ""):
        try:
            chunk = json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(chunk, str):
            chunks.append(chunk)
    return "".join(chunks)


def _coerce_int(value, default: Optional[int] = None) -> Optional[int]:
    try:
        return int(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return default


def _extract_summoner_identity(flight: str) -> Tuple[Optional[str], Optional[str]]:
    match = OPGG_SUMMONER_OBJ_RE.search(flight or "")
    if not match:
        return None, None
    try:
        data = json.loads(match.group(1))
    except (json.JSONDecodeError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    name = str(data.get("summonerName") or data.get("gameName") or "").strip()
    tag = str(data.get("tagline") or "").strip()
    return (name or None), (tag or None)


def _extract_profile_icon_and_level(flight: str) -> Tuple[Optional[str], Optional[int]]:
    match = OPGG_PROFILE_ICON_RE.search(flight or "")
    if not match:
        return None, None
    icon_url = match.group(0)
    window = flight[match.end(): match.end() + 1200]
    level_match = re.search(r'"children":(\d+)\}\]', window)
    level = int(level_match.group(1)) if level_match else None
    return icon_url, level


def _slice_rank_section(
    flight: str, label: str, next_labels: Iterable[str], max_len: int = 15000
) -> Optional[str]:
    marker = f'"children":"{label}"'
    idx = flight.find(marker)
    if idx == -1:
        return None
    end = len(flight)
    for next_label in next_labels:
        next_idx = flight.find(f'"children":"{next_label}"', idx + len(marker))
        if next_idx != -1:
            end = min(end, next_idx)
    return flight[idx: min(end, idx + max_len)]


def _parse_rank_section(section: Optional[str]) -> Optional[RankInfo]:
    if not section:
        return None
    tier_match = re.search(r'"className":"text-xl","children":"([^"]+)"', section)
    if not tier_match:
        if '"children":"Unranked"' in section:
            return RankInfo(tier="")
        return None
    tier = tier_match.group(1).strip()
    lp_match = re.search(r'"children":\["([\d,]+)"," LP"\]', section)
    wl_match = re.search(r'"children":\[(\d+),"W"," ",(\d+),"L"\]', section)
    wr_match = re.search(r'"children":\["Win rate"," ",(\d+(?:\.\d+)?),"%"\]', section)
    return RankInfo(
        tier=tier,
        lp=_coerce_int(lp_match.group(1), 0) if lp_match else 0,
        wins=int(wl_match.group(1)) if wl_match else 0,
        losses=int(wl_match.group(2)) if wl_match else 0,
        win_rate=float(wr_match.group(1)) if wr_match else 0.0,
    )


def _parse_champion_stats(flight: str) -> List[ChampionStat]:
    marker = '"initialChampionStats":'
    idx = (flight or "").find(marker)
    if idx == -1:
        return []
    try:
        data, _ = json.JSONDecoder().raw_decode(flight, idx + len(marker))
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(data, list):
        return []

    stats: List[ChampionStat] = []
    for item in data:
        if not isinstance(item, dict) or item.get("is_all_champions"):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name.isdigit():
            continue
        wins = _coerce_int(item.get("win"), 0) or 0
        losses = _coerce_int(item.get("lose"), 0) or 0
        games = _coerce_int(item.get("play"), 0) or 0
        if games <= 0:
            games = wins + losses
        if games <= 0:
            continue
        raw_rate = item.get("win_rate")
        try:
            win_rate = float(raw_rate)
        except (TypeError, ValueError):
            win_rate = wins / games * 100
        kda: Optional[float] = None
        kda_obj = item.get("kda")
        if isinstance(kda_obj, dict):
            try:
                kda = float(kda_obj.get("kda"))
            except (TypeError, ValueError):
                kda = None
        stats.append(
            ChampionStat(
                name=name,
                games=games,
                wins=wins,
                losses=losses,
                win_rate=win_rate,
                kda=kda,
            )
        )
    stats.sort(key=lambda champ: (champ.games, champ.win_rate), reverse=True)
    return stats


def _parse_ai_identity(
    ai_data: dict,
) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[str]]:
    identity = ai_data.get("identity")
    if not isinstance(identity, dict):
        return None, None, None, None
    name = str(identity.get("gameName") or "").strip() or None
    tag = str(identity.get("tagline") or "").strip() or None
    level = _coerce_int(identity.get("level"))
    icon = identity.get("profileImageUrl") or None
    return name, tag, level, (str(icon) if icon else None)


def _parse_ai_ranks(ai_data: dict) -> Tuple[Optional[RankInfo], Optional[RankInfo]]:
    rank_data = ai_data.get("rank")
    entries = rank_data.get("entries") if isinstance(rank_data, dict) else None
    solo: Optional[RankInfo] = None
    flex: Optional[RankInfo] = None
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        queue_type = str(entry.get("queueType") or "").upper()
        raw_tier = str(entry.get("tier") or "").strip()
        if not raw_tier:
            continue
        tier = " ".join(
            part.capitalize() if part.isalpha() else part for part in raw_tier.split()
        )
        try:
            win_rate = float(entry.get("winRate") or 0)
        except (TypeError, ValueError):
            win_rate = 0.0
        rank = RankInfo(
            tier=tier,
            lp=_coerce_int(entry.get("lp"), 0) or 0,
            wins=_coerce_int(entry.get("wins"), 0) or 0,
            losses=_coerce_int(entry.get("losses"), 0) or 0,
            win_rate=win_rate,
        )
        if "SOLO" in queue_type and solo is None:
            solo = rank
        elif "FLEX" in queue_type and flex is None:
            flex = rank
    return solo, flex


def _parse_ai_recent_champions(ai_data: dict) -> List[ChampionStat]:
    items = ai_data.get("recentChampions")
    if not isinstance(items, list):
        return []
    stats: List[ChampionStat] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name or name.isdigit():
            continue
        wins = _coerce_int(item.get("wins"), 0) or 0
        losses = _coerce_int(item.get("losses"), 0) or 0
        games = wins + losses
        if games <= 0:
            continue
        try:
            win_rate = float(item.get("winRate"))
        except (TypeError, ValueError):
            win_rate = wins / games * 100
        stats.append(
            ChampionStat(
                name=name,
                games=games,
                wins=wins,
                losses=losses,
                win_rate=win_rate,
            )
        )
    stats.sort(key=lambda champ: (champ.games, champ.win_rate), reverse=True)
    return stats


def _parse_ai_recent_games(ai_data: dict) -> List[RecentGame]:
    items = ai_data.get("recentGames")
    if not isinstance(items, list):
        return []
    games: List[RecentGame] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        champion = str(item.get("champion") or "").strip()
        if not champion:
            continue
        kills = _coerce_int(item.get("kills"), 0) or 0
        deaths = _coerce_int(item.get("deaths"), 0) or 0
        assists = _coerce_int(item.get("assists"), 0) or 0
        kda_text = str(item.get("kda") or "").strip()
        if not kda_text:
            kda_text = f"{(kills + assists) / max(deaths, 1):.2f}:1"
        games.append(
            RecentGame(
                result=str(item.get("result") or "").upper(),
                champion=champion,
                kills=kills,
                deaths=deaths,
                assists=assists,
                kda_text=kda_text,
                queue_name=str(item.get("queueName") or "").strip(),
                position=str(item.get("position") or "").strip(),
            )
        )
        if len(games) >= OPGG_MAX_RECENT_GAMES:
            break
    return games


def parse_opgg_page(
    html_text: str,
    query: Optional[SummonerQuery] = None,
    ai_data: Optional[dict] = None,
) -> SummonerProfile:
    """OP.GG 소환사 페이지 HTML(+선택적 ai.json)에서 전적 정보를 뽑는다."""
    flight = extract_opgg_flight(html_text)
    name, tag = _extract_summoner_identity(flight)
    icon, level = _extract_profile_icon_and_level(flight)
    solo = _parse_rank_section(
        _slice_rank_section(flight, "Ranked Solo/Duo", ("Ranked Flex", "Ranked 5s"))
    )
    flex = _parse_rank_section(
        _slice_rank_section(
            flight,
            "Ranked Flex",
            ("Ranked 5s", "Activity time overview", "S2026 play style", "Performance"),
        )
    )
    champions = _parse_champion_stats(flight)
    recent_games: List[RecentGame] = []

    if isinstance(ai_data, dict):
        ai_name, ai_tag, ai_level, ai_icon = _parse_ai_identity(ai_data)
        name = name or ai_name
        tag = tag or ai_tag
        if level is None:
            level = ai_level
        icon = icon or ai_icon
        ai_solo, ai_flex = _parse_ai_ranks(ai_data)
        if solo is None:
            solo = ai_solo
        if flex is None:
            flex = ai_flex
        if not champions:
            champions = _parse_ai_recent_champions(ai_data)
        recent_games = _parse_ai_recent_games(ai_data)

    if query is not None:
        name = name or query.name
        tag = tag or query.tag
    name = name or ""
    tag = tag or OPGG_DEFAULT_TAG
    return SummonerProfile(
        name=name,
        tag=tag,
        level=level,
        profile_icon_url=icon,
        solo_rank=solo,
        flex_rank=flex,
        champions=champions[:OPGG_MAX_CHAMPIONS],
        recent_games=recent_games[:OPGG_MAX_RECENT_GAMES],
        url=build_opgg_url(name, tag),
    )


def _flight_looks_like_summoner(flight: str) -> bool:
    return (
        '"summoner":' in flight
        or '"children":"Ranked Solo/Duo"' in flight
        or '"initialChampionStats":' in flight
    )


async def _fetch_opgg_text(session: aiohttp.ClientSession, url: str) -> Tuple[int, str]:
    async with session.get(url) as resp:
        text = await resp.text(errors="replace")
        return resp.status, text


async def _fetch_opgg_ai_text(session: aiohttp.ClientSession, url: str) -> Tuple[int, str]:
    try:
        return await _fetch_opgg_text(session, url)
    except Exception as exc:  # ai.json은 보조 소스라 실패해도 HTML만으로 계속 진행
        logger.debug("OP.GG ai.json 요청 실패(무시): %s", exc)
        return 0, ""


async def fetch_opgg_summoner(
    query: SummonerQuery, *, timeout: float = OPGG_TIMEOUT_SECONDS
) -> SummonerProfile:
    page_url = build_opgg_url(query.name, query.tag)
    ai_url = build_opgg_ai_url(query.name, query.tag)
    timeout_cfg = aiohttp.ClientTimeout(
        total=timeout, sock_connect=min(OPGG_SOCK_CONNECT_SECONDS, timeout)
    )
    page_status, page_text, ai_status, ai_text = 0, "", 0, ""
    for attempt in range(1, OPGG_MAX_ATTEMPTS + 1):
        try:
            async with aiohttp.ClientSession(
                headers=OPGG_HEADERS, timeout=timeout_cfg
            ) as session:
                (page_status, page_text), (ai_status, ai_text), _ = await asyncio.gather(
                    _fetch_opgg_text(session, page_url),
                    _fetch_opgg_ai_text(session, ai_url),
                    ensure_champion_ko_names(session),
                )
            break
        except (asyncio.TimeoutError, TimeoutError) as exc:
            if attempt < OPGG_MAX_ATTEMPTS:
                logger.warning(
                    "OP.GG 응답 시간 초과(%d/%d회) — 자동 재시도: %s",
                    attempt,
                    OPGG_MAX_ATTEMPTS,
                    exc,
                )
                continue
            logger.warning("OP.GG 응답 시간 초과(%d/%d회): %s", attempt, OPGG_MAX_ATTEMPTS, exc)
            raise OpggError(
                "OP.GG 응답이 너무 늦어요. 인터넷 연결을 확인하고 다시 시도해 주세요."
            ) from exc
        except aiohttp.ClientError as exc:
            if attempt < OPGG_MAX_ATTEMPTS:
                logger.warning(
                    "OP.GG 요청 실패(%d/%d회) — 자동 재시도: %s",
                    attempt,
                    OPGG_MAX_ATTEMPTS,
                    exc,
                )
                continue
            logger.warning("OP.GG 요청 실패: %s", exc)
            raise OpggError(
                "OP.GG에 연결하지 못했어요. 인터넷 연결을 확인하고 다시 시도해 주세요."
            ) from exc
        except Exception as exc:
            logger.warning("OP.GG 요청 중 오류: %s", exc)
            raise OpggError(
                "OP.GG 전적을 불러오지 못했어요. 잠시 후 다시 시도해 주세요."
            ) from exc

    if page_status == 404:
        raise OpggError(OPGG_NOT_FOUND_MESSAGE, not_found=True)
    if page_status != 200:
        raise OpggError(
            f"OP.GG에서 정보를 가져오지 못했어요 (HTTP {page_status}). "
            "잠시 후 다시 시도해 주세요."
        )

    ai_data: Optional[dict] = None
    if ai_status == 200 and ai_text:
        try:
            parsed_ai = json.loads(ai_text)
        except (json.JSONDecodeError, ValueError):
            parsed_ai = None
        if isinstance(parsed_ai, dict) and parsed_ai.get("error") is None:
            ai_data = parsed_ai

    flight = extract_opgg_flight(page_text)
    if not _flight_looks_like_summoner(flight):
        if "Not found" in page_text or "Couldn't find" in page_text:
            raise OpggError(OPGG_NOT_FOUND_MESSAGE, not_found=True)
        raise OpggError(OPGG_PARSE_ERROR_MESSAGE)

    profile = parse_opgg_page(page_text, query=query, ai_data=ai_data)
    if not profile.name:
        profile.name = query.name
    if not profile.tag:
        profile.tag = query.tag
    if not profile.url:
        profile.url = page_url
    return profile


def format_tier_name(tier: str) -> str:
    """OP.GG 티어 문자열(예: 'Diamond 1')을 한국어 표시로 바꾼다."""
    text = (tier or "").strip()
    if not text:
        return "언랭크"
    parts = text.split()
    key = parts[0].lower()
    korean = OPGG_TIER_NAMES.get(key, parts[0])
    if key in OPGG_APEX_TIERS:
        return korean
    if len(parts) > 1:
        return f"{korean} {parts[1]}"
    return korean


def translate_champion_name(name: str) -> str:
    """OP.GG의 영문 챔피언 이름을 한국어 이름으로 바꾼다. 모르는 이름은 그대로 둔다."""
    text = (name or "").strip()
    if not text:
        return ""
    key = _normalize_opgg_key(text)
    return _OPGG_CHAMPION_KO_REMOTE.get(key) or OPGG_CHAMPION_KO_INDEX.get(key) or text


def translate_position(position: str) -> str:
    """OP.GG의 포지션 코드(TOP/MID/ADC 등)를 한국어로 바꾼다."""
    text = (position or "").strip()
    if not text:
        return ""
    return OPGG_POSITION_NAMES_KO_INDEX.get(_normalize_opgg_key(text), text)


def translate_queue_name(queue_name: str) -> str:
    """OP.GG의 게임 모드/큐 이름을 한국어로 바꾼다."""
    text = (queue_name or "").strip()
    if not text:
        return ""
    key = _normalize_opgg_key(text)
    if key in OPGG_QUEUE_NAMES_KO_INDEX:
        return OPGG_QUEUE_NAMES_KO_INDEX[key]
    # 'ARAM Mayhem', 'Ranked Solo/Duo 5v5'처럼 살짝 다른 표기도 키워드로 맞춘다.
    if "swift" in key:
        return "신속 대전"
    if "aram" in key:
        return "무작위 총력전"
    if "urf" in key:
        return "우르프"
    if "arena" in key:
        return "아레나"
    if "custom" in key:
        return "사용자 설정"
    if "flex" in key:
        return "자유랭크"
    if "solo" in key:
        return "솔로랭크"
    if any(word in key for word in ("coop", "intermediate", "beginner", "intro", "bot")):
        return "AI 상대 대전"
    if any(word in key for word in ("normal", "quick", "draft", "blind")):
        return "일반"
    return text


def _parse_ddragon_champion_ko(payload) -> Dict[str, str]:
    """Data Dragon champion.json 응답에서 {정규화된 id: 한국어 이름}을 뽑는다."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return {}
    mapping: Dict[str, str] = {}
    for champ in data.values():
        if not isinstance(champ, dict):
            continue
        champ_id = str(champ.get("id") or "").strip()
        korean = str(champ.get("name") or "").strip()
        if champ_id and korean:
            mapping[_normalize_opgg_key(champ_id)] = korean
    return mapping


async def _fetch_ddragon_champion_ko(session) -> Dict[str, str]:
    """최신 버전 확인 → ko_KR champion.json 순서로 Data Dragon을 읽는다."""
    async with session.get(DDRAGON_VERSIONS_URL) as resp:
        if resp.status != 200:
            return {}
        versions_text = await resp.text(errors="replace")
    versions = json.loads(versions_text)
    if not isinstance(versions, list) or not versions:
        return {}
    version = str(versions[0]).strip()
    if not version:
        return {}
    url = DDRAGON_CHAMPION_URL_TEMPLATE.format(version=version)
    async with session.get(url) as resp:
        if resp.status != 200:
            return {}
        champion_text = await resp.text(errors="replace")
    return _parse_ddragon_champion_ko(json.loads(champion_text))


async def ensure_champion_ko_names(session=None) -> None:
    """Riot Data Dragon의 ko_KR 챔피언 목록을 프로세스당 한 번만 불러와 캐시한다.

    짧은 타임아웃으로 시도하고, 실패하거나 시간이 초과돼도 내장 OPGG_CHAMPION_KO
    매핑이 있으므로 한국어 이름은 항상 나온다.
    """
    global _DDRAGON_CHAMPION_LOAD_ATTEMPTED
    if _DDRAGON_CHAMPION_LOAD_ATTEMPTED:
        return
    _DDRAGON_CHAMPION_LOAD_ATTEMPTED = True
    try:
        if session is not None:
            mapping = await asyncio.wait_for(
                _fetch_ddragon_champion_ko(session), timeout=DDRAGON_TIMEOUT_SECONDS
            )
        else:
            timeout_cfg = aiohttp.ClientTimeout(total=DDRAGON_TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(
                headers=OPGG_HEADERS, timeout=timeout_cfg
            ) as own_session:
                mapping = await _fetch_ddragon_champion_ko(own_session)
    except Exception as exc:
        logger.debug("Data Dragon 챔피언 한국어 목록 로드 실패 — 내장 매핑 사용: %s", exc)
        return
    if mapping:
        _OPGG_CHAMPION_KO_REMOTE.update(mapping)


def format_win_rate(value: float) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0"
    if abs(number - round(number)) < 0.05:
        return str(int(round(number)))
    return f"{number:.1f}"


def format_rank_value(rank: Optional[RankInfo]) -> str:
    if rank is None or rank.is_unranked:
        return "언랭크"
    tier = format_tier_name(rank.tier)
    return (
        f"**{tier}** · {rank.lp:,} LP\n"
        f"{rank.wins}승 {rank.losses}패 · 승률 {format_win_rate(rank.win_rate)}%"
    )


def format_champion_line(champ: ChampionStat) -> str:
    name = safe_plain_text(translate_champion_name(champ.name), 30)
    parts = [
        f"**{name}**",
        f"{champ.games}판",
        f"승률 {format_win_rate(champ.win_rate)}%",
    ]
    if champ.kda is not None:
        parts.append(f"KDA {champ.kda:.2f}")
    return " · ".join(parts)


def format_recent_game_kda(game: RecentGame) -> str:
    """최근 게임 KDA 문자열. 퍼펙트 KDA는 굵게 강조한다."""
    raw = (game.kda_text or "").strip()
    if raw:
        bare = re.sub(r"^kda\s*", "", raw, flags=re.IGNORECASE).strip()
        if bare.lower() == "perfect":
            return "**KDA Perfect**"
        return f"KDA {bare}"
    if game.deaths <= 0 and (game.kills + game.assists) > 0:
        return "**KDA Perfect**"
    ratio = (game.kills + game.assists) / max(game.deaths, 1)
    return f"KDA {ratio:.2f}:1"


def format_recent_game_line(game: RecentGame) -> str:
    result = (game.result or "").strip()
    label = OPGG_RESULT_LABELS.get(
        result.upper(), f"**{safe_plain_text(result or '결과 없음', 12)}**"
    )
    champion = safe_plain_text(translate_champion_name(game.champion), 30)
    position = translate_position(game.position)
    position_text = f" ({safe_plain_text(position, 12)})" if position else ""
    queue_name = translate_queue_name(game.queue_name)
    line = (
        f"{label} · **{champion}**{position_text} · "
        f"{game.kills}/{game.deaths}/{game.assists} · {format_recent_game_kda(game)}"
    )
    # 최근 게임은 어떤 모드로 했는지 매번 보여 준다(솔로랭크 포함).
    if queue_name:
        line += f" · {safe_plain_text(queue_name, 30)}"
    return line


def _clip_embed_value(text: str, limit: int = 1024) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# ---------------------------------------------------------------------------
# 위키백과·나무위키 검색
# ---------------------------------------------------------------------------
WIKI_USER_AGENT = "DiscordMusicBot/1.0"
WIKI_TIMEOUT_SECONDS = 8.0
WIKI_SUMMARY_URL = "https://ko.wikipedia.org/api/rest_v1/page/summary/"
WIKI_OPENSEARCH_URL = "https://ko.wikipedia.org/w/api.php"
WIKI_HEADERS = {"User-Agent": WIKI_USER_AGENT}
WIKI_MAX_EXTRACT_CHARS = 500
WIKI_NOT_FOUND_MESSAGE = "위키백과에서 문서를 찾지 못했어요."

# 웹 검색 결과 — DuckDuckGo HTML(API 키 없음). Google SERP는 JS 챌린지라 직접 긁지 않는다.
DDG_HTML_SEARCH_URL = "https://html.duckduckgo.com/html/"
DDG_TIMEOUT_SECONDS = 8.0
DDG_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"
)
DDG_HEADERS = {
    "User-Agent": DDG_USER_AGENT,
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.6",
}
WEB_SEARCH_MAX_RESULTS = 3
WEB_SEARCH_TITLE_MAX_CHARS = 70
WEB_SEARCH_SNIPPET_MAX_CHARS = 120
WEB_SEARCH_RESULTS_FIELD_NAME = "웹 검색 결과"

# 웹 검색 결과 임베드용 대표 사진(썸네일) — DuckDuckGo 이미지 검색 JSON
DDG_IMAGE_PAGE_URL = "https://duckduckgo.com/"
DDG_IMAGE_API_URL = "https://duckduckgo.com/i.js"
DDG_IMAGE_REFERER = "https://duckduckgo.com/"
DDG_IMAGE_TIMEOUT_SECONDS = 6.0
DDG_IMAGE_SAFE_SEARCH_PARAM = "1"  # p=1: SafeSearch 켜기
DDG_IMAGE_CANDIDATE_LIMIT = 5
# 브라우저가 이미지 API 를 부를 때 보내는 fetch 헤더 — 없으면 DDG 가 202 challenge 를 준다.
DDG_IMAGE_FETCH_HEADERS = {
    "Accept": "*/*",
    "Referer": DDG_IMAGE_REFERER,
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
    "sec-ch-ua-mobile": "?1",
    "sec-ch-ua-platform": '"Android"',
}
_DDG_VQD_RE = re.compile(r"vqd=[\"']?([0-9-]+)[\"']?")
_DDG_IMAGE_SKIP_KEYWORDS = ("bannerpop",)

_WIKI_URL_LIKE_RE = re.compile(
    r"^(?:https?://|www\.)|://|\.(?:com|net|org|kr|io|co|me|tv|app|dev|gg|wiki)(?:[/?#]|$)",
    re.IGNORECASE,
)
# ㅋㅋ·ㅎㅎ·ㅇㅇ·ㅠㅠ·ㅇㅋ 처럼 자음/모음(자모)만 이은 웃음·추임새 입력
_WIKI_JAMO_ONLY_RE = re.compile(r"^[ㄱ-ㅎㅏ-ㅣ]+$")


class WikiError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 위키백과 조회 오류."""

    def __init__(self, message: str, *, not_found: bool = False) -> None:
        super().__init__(message)
        self.not_found = not_found


@dataclass
class WikiSummary:
    title: str
    extract: str
    wikipedia_url: str
    thumbnail_url: Optional[str] = None


@dataclass
class WebSearchResult:
    title: str
    url: str
    snippet: str = ""


def is_valid_wiki_shorthand(term: str) -> bool:
    """`?검색어` 단축 입력으로 위키백과·웹 검색을 찾아도 되는지 판단한다."""
    text = (term or "").strip()
    if not text:
        return False
    # 한 글자 입력이나 기호·숫자로 시작하는 입력은 오타/장난으로 본다
    if len(text) < 2:
        return False
    if not text[0].isalnum() or text[0].isdigit():
        return False
    if not any(ch.isalpha() for ch in text):
        return False
    if _WIKI_URL_LIKE_RE.search(text):
        return False
    # ㅋㅋ, ㅎㅎ, ㅇㅇ, ㄴㄴ, ㄷㄷ, ㄱㄱ, ㅠㅠ, ㅜㅜ, ㅇㅋ 같은 자모만 이은 추임새는 검색하지 않는다
    if _WIKI_JAMO_ONLY_RE.fullmatch(text):
        return False
    return True


def build_wikipedia_summary_url(query: str) -> str:
    return WIKI_SUMMARY_URL + urllib.parse.quote((query or "").strip())


def build_wikipedia_opensearch_url(query: str) -> str:
    params = urllib.parse.urlencode(
        {
            "action": "opensearch",
            "search": (query or "").strip(),
            "limit": 1,
            "namespace": 0,
            "format": "json",
        }
    )
    return f"{WIKI_OPENSEARCH_URL}?{params}"


def build_wikipedia_url(title: str) -> str:
    return f"https://ko.wikipedia.org/wiki/{urllib.parse.quote((title or '').replace(' ', '_'))}"


def build_namuwiki_url(title: str) -> str:
    return f"https://namu.wiki/w/{urllib.parse.quote((title or '').strip())}"


def build_namuwiki_search_url(query: str) -> str:
    return f"https://namu.wiki/Search?q={urllib.parse.quote((query or '').strip())}"


def build_google_search_url(query: str) -> str:
    return (
        "https://www.google.com/search?q="
        f"{urllib.parse.quote_plus((query or '').strip())}&hl=ko"
    )


def build_duckduckgo_search_url(query: str) -> str:
    return f"{DDG_HTML_SEARCH_URL}?q={urllib.parse.quote_plus((query or '').strip())}"


def truncate_wiki_extract(text: str, limit: int = WIKI_MAX_EXTRACT_CHARS) -> str:
    """위키백과 요약을 문장/단어 경계에서 ~500자 안으로 다듬는다."""
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    window = cleaned[: max(1, limit - 1)].rstrip()
    cut = window
    for sep in (". ", "다.", "! ", "? "):
        idx = window.rfind(sep)
        if idx >= limit // 2:
            cut = window[: idx + len(sep)].rstrip()
            break
    else:
        idx = window.rfind(" ")
        if idx >= limit // 2:
            cut = window[:idx].rstrip()
    return cut + "…"


def parse_opensearch_title(payload: object) -> Optional[str]:
    if (
        isinstance(payload, list)
        and len(payload) >= 2
        and isinstance(payload[1], list)
        and payload[1]
    ):
        title = str(payload[1][0] or "").strip()
        return title or None
    return None


def parse_wiki_summary(payload: object, query: str = "") -> Optional[WikiSummary]:
    """REST summary 응답에서 제목·요약·썸네일·문서 URL을 뽑는다."""
    if not isinstance(payload, dict):
        return None
    if str(payload.get("type") or "").strip().lower() == "disambiguation":
        return None
    title = str(payload.get("title") or "").strip()
    extract = truncate_wiki_extract(str(payload.get("extract") or ""))
    if not title or not extract:
        return None
    content_urls = payload.get("content_urls")
    desktop = content_urls.get("desktop") if isinstance(content_urls, dict) else None
    page_url = str(desktop.get("page") or "").strip() if isinstance(desktop, dict) else ""
    if not page_url:
        page_url = build_wikipedia_url(title)
    thumbnail = payload.get("thumbnail")
    thumbnail_url = (
        str(thumbnail.get("source") or "").strip()
        if isinstance(thumbnail, dict)
        else ""
    )
    return WikiSummary(
        title=title,
        extract=extract,
        wikipedia_url=page_url,
        thumbnail_url=thumbnail_url or None,
    )


async def _fetch_wiki_json(
    session: aiohttp.ClientSession, url: str
) -> Tuple[int, Optional[object]]:
    async with session.get(url) as resp:
        status = resp.status
        text = await resp.text(errors="replace")
    if not text:
        return status, None
    try:
        return status, json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return status, None


async def fetch_wikipedia_summary(
    query: str, *, timeout: float = WIKI_TIMEOUT_SECONDS
) -> WikiSummary:
    """한국어 위키백과 REST summary를 조회한다. 실패 시 opensearch로 제목을 보정한다."""
    cleaned = (query or "").strip()
    if not cleaned:
        raise WikiError(WIKI_NOT_FOUND_MESSAGE, not_found=True)
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(
            headers=WIKI_HEADERS, timeout=timeout_cfg
        ) as session:
            status, payload = await _fetch_wiki_json(
                session, build_wikipedia_summary_url(cleaned)
            )
            summary = parse_wiki_summary(payload, cleaned) if status == 200 else None
            if summary is None and status in (200, 404):
                os_status, os_payload = await _fetch_wiki_json(
                    session, build_wikipedia_opensearch_url(cleaned)
                )
                if os_status == 200:
                    resolved_title = parse_opensearch_title(os_payload)
                    if resolved_title and resolved_title != cleaned:
                        resolved_status, resolved_payload = await _fetch_wiki_json(
                            session, build_wikipedia_summary_url(resolved_title)
                        )
                        if resolved_status == 200:
                            summary = parse_wiki_summary(resolved_payload, cleaned)
    except (asyncio.TimeoutError, TimeoutError) as exc:
        raise WikiError(
            "위키백과 응답이 너무 늦어요. 잠시 후 다시 시도해 주세요."
        ) from exc
    except aiohttp.ClientError as exc:
        logger.warning("위키백과 요청 실패: %s", exc)
        raise WikiError(
            "위키백과에 연결하지 못했어요. 잠시 후 다시 시도해 주세요."
        ) from exc
    except Exception as exc:
        logger.warning("위키백과 요청 중 오류: %s", exc)
        raise WikiError(
            "위키백과 문서를 불러오지 못했어요. 잠시 후 다시 시도해 주세요."
        ) from exc

    if summary is not None:
        return summary
    if status in (200, 404):
        raise WikiError(WIKI_NOT_FOUND_MESSAGE, not_found=True)
    raise WikiError(
        f"위키백과에서 정보를 가져오지 못했어요 (HTTP {status}). 잠시 후 다시 시도해 주세요."
    )


def build_wiki_not_found_message(query: str) -> str:
    cleaned = (query or "").strip()
    return (
        f"'{safe_plain_text(cleaned, 60)}'에 대한 검색 결과를 찾지 못했어요.\n"
        f"[나무위키에서 검색]({build_namuwiki_search_url(cleaned)})  ·  "
        f"[구글에서 검색]({build_google_search_url(cleaned)})"
    )


# ----- DuckDuckGo HTML 검색 결과 파싱 (표준 라이브러리만 사용) -----
_DDG_HTML_TAG_RE = re.compile(r"<[^>]+>")
_DDG_RESULT_ELEMENT_RE = re.compile(
    r'<(a|div)\b'
    r'([^>]*\bclass\s*=\s*["\'][^"\']*(?:result__a|result__snippet)[^"\']*["\'][^>]*)>'
    r"(.*?)</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_DDG_CLASS_ATTR_RE = re.compile(r'\bclass\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
_DDG_HREF_ATTR_RE = re.compile(r'\bhref\s*=\s*["\']([^"\']*)["\']', re.IGNORECASE)
_DDG_SPACE_RE = re.compile(r"\s+")


def is_duckduckgo_ad_href(href: str) -> bool:
    """DuckDuckGo 광고 링크(y.js)인지 판단한다."""
    raw = html.unescape((href or "").strip()).lower()
    return "duckduckgo.com/y.js" in raw or "ad_provider=" in raw


def unwrap_duckduckgo_url(href: str) -> str:
    """DDG 결과 링크(`//duckduckgo.com/l/?uddg=...`)에서 실제 대상 URL을 꺼낸다."""
    raw = html.unescape((href or "").strip())
    if not raw:
        return ""
    normalized = f"https:{raw}" if raw.startswith("//") else raw
    parsed = urllib.parse.urlsplit(normalized)
    host = (parsed.netloc or "").lower()
    if host.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        params = urllib.parse.parse_qs(parsed.query)
        target = (params.get("uddg") or [""])[0].strip()
        if not target:
            return ""
        normalized = target
        parsed = urllib.parse.urlsplit(normalized)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return normalized


def clean_web_search_text(text: str) -> str:
    """검색 결과 HTML 조각에서 태그를 지우고 엔티티를 풀어 한 줄로 다듬는다."""
    without_tags = _DDG_HTML_TAG_RE.sub(" ", text or "")
    return _DDG_SPACE_RE.sub(" ", html.unescape(without_tags)).strip()


def parse_duckduckgo_html(
    html_text: str, *, limit: int = WEB_SEARCH_MAX_RESULTS
) -> List[WebSearchResult]:
    """DuckDuckGo HTML 검색 결과에서 제목·실제 URL·요약을 뽑는다. 광고(y.js)는 건너뛴다."""
    if not html_text or limit <= 0:
        return []
    results: List[WebSearchResult] = []
    pending: Optional[WebSearchResult] = None
    collecting_snippet = False

    def flush() -> None:
        nonlocal pending
        if pending is not None and pending.title and pending.url:
            results.append(pending)
        pending = None

    for match in _DDG_RESULT_ELEMENT_RE.finditer(html_text):
        attrs, inner = match.group(2), match.group(3)
        class_match = _DDG_CLASS_ATTR_RE.search(attrs)
        classes = (class_match.group(1) if class_match else "").split()
        if "result__a" in classes:
            flush()
            collecting_snippet = False
            href_match = _DDG_HREF_ATTR_RE.search(attrs)
            href = href_match.group(1) if href_match else ""
            if is_duckduckgo_ad_href(href):
                continue
            title = clean_web_search_text(inner)
            target_url = unwrap_duckduckgo_url(href)
            if not title or not target_url:
                continue
            pending = WebSearchResult(title=title, url=target_url, snippet="")
            collecting_snippet = True
        elif (
            "result__snippet" in classes
            and collecting_snippet
            and pending is not None
        ):
            if not pending.snippet:
                pending.snippet = clean_web_search_text(inner)
            collecting_snippet = False

    flush()
    return results[:limit]


async def fetch_web_search_results(
    query: str,
    *,
    limit: int = WEB_SEARCH_MAX_RESULTS,
    timeout: float = DDG_TIMEOUT_SECONDS,
) -> List[WebSearchResult]:
    """DuckDuckGo HTML에서 웹 검색 결과를 가져온다. 실패·시간 초과는 조용히 빈 목록."""
    cleaned = (query or "").strip()
    if not cleaned or limit <= 0:
        return []
    url = build_duckduckgo_search_url(cleaned)
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(
            headers=DDG_HEADERS, timeout=timeout_cfg
        ) as session:
            async with session.get(url) as resp:
                if resp.status != 200:
                    logger.debug("DuckDuckGo 검색 응답 HTTP %s (무시)", resp.status)
                    return []
                body = await resp.text(errors="replace")
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.debug("DuckDuckGo 검색 시간 초과(무시): %s", exc)
        return []
    except aiohttp.ClientError as exc:
        logger.debug("DuckDuckGo 검색 요청 실패(무시): %s", exc)
        return []
    except Exception as exc:
        logger.debug("DuckDuckGo 검색 중 오류(무시): %s", exc)
        return []
    return parse_duckduckgo_html(body, limit=limit)


def build_duckduckgo_vqd_url(query: str) -> str:
    """DuckDuckGo 검색 페이지(vqd 토큰 발급용) URL을 만든다."""
    return f"{DDG_IMAGE_PAGE_URL}?q={urllib.parse.quote_plus((query or '').strip())}"


def build_duckduckgo_image_api_url(query: str, vqd: str) -> str:
    """DuckDuckGo 이미지 검색 API URL. `p=1` 로 SafeSearch 를 켠다."""
    cleaned = (query or "").strip()
    token = (vqd or "").strip()
    return (
        f"{DDG_IMAGE_API_URL}?l=kr-kr&o=json&q={urllib.parse.quote_plus(cleaned)}"
        f"&vqd={urllib.parse.quote(token, safe='')}&p={DDG_IMAGE_SAFE_SEARCH_PARAM}"
    )


def extract_ddg_vqd(html_text: str) -> Optional[str]:
    """DuckDuckGo 검색 페이지 HTML 에서 vqd 토큰을 꺼낸다. 없으면 None."""
    if not html_text:
        return None
    match = _DDG_VQD_RE.search(html_text)
    if not match:
        return None
    token = match.group(1).strip()
    return token or None


def _is_valid_image_thumbnail_url(url: str, *, require_https: bool = False) -> bool:
    """임베드 썸네일로 쓸 수 있는 이미지 URL 인지 판단한다."""
    candidate = (url or "").strip()
    if not candidate or candidate.lower().startswith("data:"):
        return False
    parsed = urllib.parse.urlsplit(candidate)
    scheme = parsed.scheme.lower()
    if require_https:
        if scheme != "https":
            return False
    elif scheme not in ("http", "https"):
        return False
    if not parsed.netloc:
        return False
    path = (parsed.path or "").lower()
    if path.endswith(".svg"):
        return False
    return True


def pick_ddg_image_url(payload: object) -> Optional[str]:
    """DuckDuckGo 이미지 검색 JSON 에서 대표 썸네일 URL 하나를 고른다.

    앞쪽 5개 결과의 `thumbnail`(없거나 https 가 아니면 `image`)을 살펴보고,
    data URI·.svg·bannerpop 같은 광고 URL 은 다른 유효한 결과가 있을 때 건넌다.
    """
    if not isinstance(payload, dict):
        return None
    results = payload.get("results")
    if not isinstance(results, list):
        return None
    fallback: Optional[str] = None
    for entry in results[:DDG_IMAGE_CANDIDATE_LIMIT]:
        if not isinstance(entry, dict):
            continue
        for key in ("thumbnail", "image"):
            value = entry.get(key)
            if not isinstance(value, str):
                continue
            candidate = value.strip()
            if not _is_valid_image_thumbnail_url(candidate, require_https=True):
                continue
            lowered = candidate.lower()
            if any(keyword in lowered for keyword in _DDG_IMAGE_SKIP_KEYWORDS):
                if fallback is None:
                    fallback = candidate
                continue
            return candidate
    return fallback


async def fetch_web_image_url(
    query: str, *, timeout: float = DDG_IMAGE_TIMEOUT_SECONDS
) -> Optional[str]:
    """DuckDuckGo 이미지 검색에서 웹 검색 결과용 대표 사진 URL을 가져온다.

    실패·시간 초과·vqd 없음·잘못된 JSON 은 모두 조용히 None 을 돌려준다.
    """
    cleaned = (query or "").strip()
    if not cleaned:
        return None
    headers = dict(DDG_HEADERS)
    headers["Referer"] = DDG_IMAGE_REFERER
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(
            headers=headers, timeout=timeout_cfg
        ) as session:
            async with session.get(build_duckduckgo_vqd_url(cleaned)) as resp:
                if resp.status != 200:
                    logger.debug("DuckDuckGo vqd 응답 HTTP %s (무시)", resp.status)
                    return None
                html_text = await resp.text(errors="replace")
            vqd = extract_ddg_vqd(html_text)
            if not vqd:
                logger.debug("DuckDuckGo vqd 토큰 없음(무시): %s", cleaned)
                return None
            async with session.get(
                build_duckduckgo_image_api_url(cleaned, vqd),
                headers=DDG_IMAGE_FETCH_HEADERS,
            ) as resp:
                if resp.status != 200:
                    logger.debug("DuckDuckGo 이미지 응답 HTTP %s (무시)", resp.status)
                    return None
                body = await resp.text(errors="replace")
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.debug("DuckDuckGo 이미지 검색 시간 초과(무시): %s", exc)
        return None
    except aiohttp.ClientError as exc:
        logger.debug("DuckDuckGo 이미지 요청 실패(무시): %s", exc)
        return None
    except Exception as exc:
        logger.debug("DuckDuckGo 이미지 검색 중 오류(무시): %s", exc)
        return None
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    return pick_ddg_image_url(payload)


def _safe_web_url(url: str) -> str:
    """마크다운 링크 `[제목](URL)` 안에서 깨지지 않게 URL을 다듬는다."""
    return (
        (url or "")
        .strip()
        .replace(" ", "%20")
        .replace("(", "%28")
        .replace(")", "%29")
        .replace("<", "%3C")
        .replace(">", "%3E")
    )


def _safe_web_link_label(
    text: str, limit: int = WEB_SEARCH_TITLE_MAX_CHARS
) -> str:
    label = clean_web_search_text(text or "")
    label = label.replace("[", "(").replace("]", ")")
    label = discord.utils.escape_markdown(label).replace("@", "@\u200b")
    if len(label) > limit:
        label = label[: limit - 1] + "…"
    return label


def _safe_web_snippet(
    text: str, limit: int = WEB_SEARCH_SNIPPET_MAX_CHARS
) -> str:
    snippet = clean_web_search_text(text or "")
    snippet = snippet.replace("[", "(").replace("]", ")")
    snippet = discord.utils.escape_markdown(snippet).replace("@", "@\u200b")
    if len(snippet) > limit:
        snippet = snippet[: limit - 1] + "…"
    return snippet


def format_web_search_lines(
    results: Sequence[WebSearchResult], *, limit: int = WEB_SEARCH_MAX_RESULTS
) -> str:
    """웹 검색 결과를 임베드 필드용 컴팩트한 줄 목록으로 다듬는다."""
    items: List[str] = []
    for item in list(results or ())[:limit]:
        title = _safe_web_link_label(item.title)
        url = _safe_web_url(item.url)
        if not title or not url:
            continue
        snippet = _safe_web_snippet(item.snippet)
        line = f"[{title}]({url})"
        if snippet:
            line += f"\n{snippet}"
        items.append(line)
    return "\n\n".join(items)


# ----- 웹 검색 결과 요약 (외부 AI/API 없이 표준 라이브러리만 사용) -----
WEB_SUMMARY_MAX_SENTENCES = 4          # 요약에 보여 줄 최대 문장 수
WEB_SUMMARY_MAX_SOURCE_RESULTS = 5     # 요약에 활용할 최대 검색 결과 수
WEB_SUMMARY_MIN_SENTENCE_CHARS = 12    # 이보다 짧은 조각은 문장으로 보지 않는다
WEB_SUMMARY_FALLBACK_MAX_CHARS = 160   # 완전한 문장이 없을 때 보여 줄 스니펫 최대 길이
_WEB_EDIT_MARKERS = ("[편집]", "(편집)", "[편집하기]", "(편집하기)")
_WEB_SECTION_NUMBER_RE = re.compile(r"^\s*\d+(?:\.\d+)+\.?\s*")
_WEB_ELLIPSIS_RE = re.compile(r"(?:\.{2,}|…+|⋯+)")
_WEB_NOISE_PHRASE_RE = re.compile(r"(?:자세히\s*보기|더\s*보기|자세한\s+내용은)")
_WEB_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])(?:\s+|(?=[가-힣A-Za-z]))")
_WEB_SENTENCE_END_RE = re.compile(r"[.!?]$")
_WEB_HANGUL_RE = re.compile(r"[가-힣]")
_WEB_LETTER_RE = re.compile(r"[가-힣A-Za-z]")
_WEB_QUERY_SPLIT_RE = re.compile(r"[^0-9A-Za-z가-힣]+")
_WEB_NORM_RE = re.compile(r"[^0-9A-Za-z가-힣]+")


def _clean_web_snippet_text(text: str) -> str:
    """스니펫에서 편집 표시·안내 문구·섹션 번호를 지우고 공백을 정리한다."""
    cleaned = clean_web_search_text(text or "")
    for marker in _WEB_EDIT_MARKERS:
        cleaned = cleaned.replace(marker, " ")
    cleaned = _WEB_NOISE_PHRASE_RE.sub(" ", cleaned)
    cleaned = _WEB_SECTION_NUMBER_RE.sub("", cleaned)
    return _DDG_SPACE_RE.sub(" ", cleaned).strip()


def _split_web_snippet_sentences(text: str) -> List[str]:
    """스니펫 하나에서 완전한 문장만 추려 낸다.

    `3.3.` 같은 섹션 번호와 `(편집)`·`자세...`·`ku...` 처럼 말줄임표에서 잘린
    조각은 버리고, 문장 부호로 끝나는 12자 이상의 문장만 남긴다.
    """
    cleaned = _clean_web_snippet_text(text)
    if not cleaned:
        return []
    # (조각, 뒤에서 말줄임, 앞에서 단어 중간 잘림) — 말줄임표 양옆 글자로 판단한다.
    chunks: List[Tuple[str, bool, bool]] = []
    pos = 0
    mid_word_start = False
    for match in _WEB_ELLIPSIS_RE.finditer(cleaned):
        before = cleaned[match.start() - 1] if match.start() > 0 else " "
        after = cleaned[match.end()] if match.end() < len(cleaned) else " "
        chunks.append((cleaned[pos:match.start()], True, mid_word_start))
        mid_word_start = before.isalnum() and after.isalnum()
        pos = match.end()
    chunks.append((cleaned[pos:], False, mid_word_start))

    sentences: List[str] = []
    for chunk, cut_at_end, starts_mid_word in chunks:
        chunk = _WEB_SECTION_NUMBER_RE.sub("", chunk).strip()
        if not chunk:
            continue
        pieces = [
            piece.strip()
            for piece in _WEB_SENTENCE_SPLIT_RE.split(chunk)
            if piece.strip()
        ]
        if starts_mid_word and pieces:
            # 말줄임표 바로 뒤가 단어 중간이면 첫 조각은 잘린 조각이다.
            if not _WEB_SENTENCE_END_RE.search(pieces[0]):
                pieces = pieces[1:]
        if cut_at_end and pieces and not _WEB_SENTENCE_END_RE.search(pieces[-1]):
            # 말줄임표 앞 마지막 조각이 문장으로 끝나지 않았으면 잘린 조각이다.
            pieces = pieces[:-1]
        for piece in pieces:
            piece = piece.strip(" ·-—")
            if len(piece) < WEB_SUMMARY_MIN_SENTENCE_CHARS:
                continue
            if not _WEB_SENTENCE_END_RE.search(piece):
                continue
            if _WEB_ELLIPSIS_RE.search(piece):
                continue
            if not _WEB_LETTER_RE.search(piece):
                continue
            sentences.append(piece)
    return sentences


def _web_query_tokens(query: str) -> List[str]:
    tokens: List[str] = []
    for raw in _WEB_QUERY_SPLIT_RE.split(query or ""):
        token = raw.strip().lower()
        if len(token) >= 2 and token not in tokens:
            tokens.append(token)
    return tokens


def _norm_web_sentence(text: str) -> str:
    return _WEB_NORM_RE.sub("", text or "").lower()


def _is_near_duplicate_sentence(norm: str, seen: Sequence[str]) -> bool:
    if not norm:
        return True
    for other in seen:
        if norm == other or norm in other or other in norm:
            return True
        if abs(len(norm) - len(other)) <= max(4, len(norm) // 5):
            if difflib.SequenceMatcher(None, norm, other).ratio() >= 0.85:
                return True
    return False


def _trim_web_summary_fallback(text: str) -> str:
    """완전한 문장이 없을 때 쓰는 스니펫 다듬기(말줄임표·섹션 번호 제거 후 안전하게 자름)."""
    fallback = _WEB_ELLIPSIS_RE.sub(" ", text or "")
    fallback = _WEB_SECTION_NUMBER_RE.sub("", fallback)
    fallback = _DDG_SPACE_RE.sub(" ", fallback).strip(" ·-—,")
    if not _WEB_LETTER_RE.search(fallback):
        return ""
    if len(fallback) > WEB_SUMMARY_FALLBACK_MAX_CHARS:
        cut = fallback[:WEB_SUMMARY_FALLBACK_MAX_CHARS].rstrip()
        space = cut.rfind(" ")
        if space >= WEB_SUMMARY_FALLBACK_MAX_CHARS // 2:
            cut = cut[:space]
        fallback = cut.rstrip(" ,.;:") + "…"
    return fallback


def summarize_web_results(
    results: Sequence[WebSearchResult],
    *,
    query: str = "",
    max_sentences: int = WEB_SUMMARY_MAX_SENTENCES,
) -> str:
    """웹 검색 결과 스니펫에서 깔끔한 문장만 최대 max_sentences개 추려 한 문단으로 잇는다.

    외부 AI/API 없이 표준 라이브러리만으로 동작한다. 한국어 문장이 있으면 한국어를
    먼저 고르고, 검색어가 들어간 문장을 우선하며, 중복·잘린 조각은 버린다.
    """
    if max_sentences <= 0:
        return ""
    tokens = _web_query_tokens(query)
    candidates: List[Tuple[int, str, bool, bool]] = []
    fallback_snippets: List[str] = []
    for item in list(results or ())[:WEB_SUMMARY_MAX_SOURCE_RESULTS]:
        snippet = getattr(item, "snippet", "") or ""
        cleaned = _clean_web_snippet_text(snippet)
        if cleaned:
            fallback_snippets.append(cleaned)
        for sentence in _split_web_snippet_sentences(snippet):
            lowered = sentence.lower()
            relevant = any(token in lowered for token in tokens)
            is_korean = bool(_WEB_HANGUL_RE.search(sentence))
            candidates.append((len(candidates), sentence, is_korean, relevant))

    if not candidates:
        for cleaned in fallback_snippets:
            fallback = _trim_web_summary_fallback(cleaned)
            if fallback:
                return fallback
        return ""

    # 한국어 문장 → 검색어 관련 문장 → 먼저 나온 문장 순으로 고른다.
    ordered = sorted(
        candidates,
        key=lambda entry: (0 if entry[2] else 1, 0 if entry[3] else 1, entry[0]),
    )
    picked: List[str] = []
    seen: List[str] = []
    for _index, sentence, _is_korean, _relevant in ordered:
        norm = _norm_web_sentence(sentence)
        if _is_near_duplicate_sentence(norm, seen):
            continue
        seen.append(norm)
        picked.append(sentence)
        if len(picked) >= max_sentences:
            break
    return " ".join(picked).strip()


def limit_summary_sentences(
    text: str, *, max_sentences: int = WEB_SUMMARY_MAX_SENTENCES
) -> str:
    """요약 글에서 앞쪽 최대 max_sentences개의 문장만 남긴다(이미 짧으면 그대로)."""
    cleaned = _DDG_SPACE_RE.sub(" ", text or "").strip()
    if not cleaned:
        return ""
    if max_sentences <= 0:
        return ""
    pieces = [
        piece.strip()
        for piece in _WEB_SENTENCE_SPLIT_RE.split(cleaned)
        if piece.strip()
    ]
    if len(pieces) <= max_sentences:
        return cleaned
    return " ".join(pieces[:max_sentences]).strip()


def _safe_web_summary(text: str) -> str:
    """요약 문단을 디스코드 임베드에 안전하게 넣을 수 있게 다듬는다."""
    summary = _DDG_SPACE_RE.sub(" ", text or "").strip()
    if not summary:
        return ""
    summary = summary.replace("[", "(").replace("]", ")")
    summary = discord.utils.escape_markdown(summary).replace("@", "@\u200b")
    return summary


def build_web_search_embed(
    query: str,
    web_results: Sequence[WebSearchResult],
    *,
    thumbnail_url: Optional[str] = None,
) -> discord.Embed:
    """위키백과 문서가 없을 때 보여 줄 웹 검색 결과 임베드(최대 4문장 요약)."""
    cleaned = (query or "").strip()
    title_text = cleaned if len(cleaned) <= 80 else cleaned[:79] + "…"
    summary = summarize_web_results(
        web_results, query=cleaned, max_sentences=WEB_SUMMARY_MAX_SENTENCES
    )
    description = _safe_web_summary(summary) or "웹 검색 결과가 없어요."
    embed = discord.Embed(
        title=f"검색 결과: {title_text}",
        description=_clip_embed_value(description, 4096),
        color=COLOR_PLAYING,
    )
    links = (
        f"[나무위키에서 검색]({build_namuwiki_search_url(cleaned)})  ·  "
        f"[구글에서 검색]({build_google_search_url(cleaned)})"
    )
    embed.add_field(name="더 보기", value=_clip_embed_value(links), inline=False)
    if _is_valid_image_thumbnail_url(thumbnail_url):
        embed.set_thumbnail(url=thumbnail_url.strip())
    return embed


# ---------------------------------------------------------------------------
# 봇·폰 상태 (?상태) — 새 외부 패키지 없이 표준 라이브러리만 사용
# ---------------------------------------------------------------------------
STATUS_FILE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".bot_status.json"
)
STATUS_HEARTBEAT_SECONDS = 30.0  # 실행 중 생존 시각을 기록하는 주기(초)
# 72시간 가동 이력 (Bot UI 12.2) — 시간대별 온라인 틱·재시작·꺼짐 기록
UPTIME_HISTORY_FILE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".uptime_history.json"
)
UPTIME_HISTORY_WINDOW_HOURS = 72   # 상태 페이지에 보여 주는 시간대 막대 수
UPTIME_HISTORY_RETENTION_HOURS = 96  # 이보다 오래된 시간대는 지워 파일을 작게 유지
UPTIME_STATE_ONLINE = "online"
UPTIME_STATE_PARTIAL = "partial"
UPTIME_STATE_OFFLINE = "offline"
UPTIME_STATE_UNKNOWN = "unknown"
UPTIME_STATE_LABELS = {
    UPTIME_STATE_ONLINE: "정상 가동",
    UPTIME_STATE_PARTIAL: "재시작 / 점검 (일부 가동)",
    UPTIME_STATE_OFFLINE: "오프라인 (꺼짐)",
    UPTIME_STATE_UNKNOWN: "기록 이전",
}
UPTIME_STATE_WEIGHTS = {
    UPTIME_STATE_ONLINE: 1.0,
    UPTIME_STATE_PARTIAL: 0.5,
    UPTIME_STATE_OFFLINE: 0.0,
}
BATTERY_SYS_DIR = "/sys/class/power_supply/battery"
TERMUX_BATTERY_STATUS_TIMEOUT_SECONDS = 4.0  # termux-battery-status CLI 최대 대기(초)
LOW_BATTERY_THRESHOLD_PERCENT = 15   # 이 값 미만으로 떨어지면 배터리 부족 알림
LOW_BATTERY_RESET_PERCENT = 20       # 이 값 이상 회복(또는 충전 시작)하면 알림 상태 초기화
LOW_BATTERY_CHECK_INTERVAL_SECONDS = 60.0  # 배터리 부족 확인 주기(초)
LOW_BATTERY_ALERT_COLOR = 0xE67E22   # 주황 (배터리 부족 알림 임베드)
LOW_BATTERY_CMD_COLOR = 0xE74C3C     # 빨강 (?배터리 15% 미만·충전 아님 강조)
BATTERY_READ_FAILED_MESSAGE = (
    "배터리 정보를 읽지 못했어요. Termux:API 앱과 `termux-api` 패키지를 확인해 주세요."
)
GIB = 1024 ** 3
KST = timezone(timedelta(hours=9))
# 누적 가동일수 기준일 — Bot UI 를 처음 켠 날(2026-12-21 00:00 KST).
# `.bot_status.json` 에 first_started_at 이 생기면 그 값을 쓰고, 없을 때만 이 값으로 시드한다.
DEFAULT_BOT_FIRST_STARTED_AT = datetime(
    2026, 12, 21, 0, 0, 0, tzinfo=KST
).timestamp()

BATTERY_STATUS_LABELS = {
    "charging": "충전 중",
    "discharging": "사용 중",
    "full": "완충",
    "not charging": "충전 안 함",
}


def format_uptime(seconds: Optional[float]) -> str:
    """초 단위 업타임을 한국어로 다듬는다. 예: 45초 · 1시간 23분 · 2일 3시간."""
    try:
        total = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}일 {hours}시간" if hours else f"{days}일"
    if hours:
        return f"{hours}시간 {minutes}분" if minutes else f"{hours}시간"
    if minutes:
        return f"{minutes}분 {secs}초" if secs else f"{minutes}분"
    return f"{secs}초"


def format_downtime(seconds: Optional[float]) -> str:
    """꺼져 있던 시간을 한국어로 다듬는다. 예: 1분 미만 · 3분 12초 · 1시간 20분."""
    try:
        total = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        total = 0
    if total < 60:
        return "1분 미만"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}일 {hours}시간" if hours else f"{days}일"
    if hours:
        return f"{hours}시간 {minutes}분" if minutes else f"{hours}시간"
    return f"{minutes}분 {secs}초" if secs else f"{minutes}분"


def format_kst_timestamp(epoch: Optional[float]) -> str:
    """에포크 시각을 한국 시간(Asia/Seoul) `MM/DD HH:MM:SS` 로 표시한다."""
    if epoch is None:
        return ""
    try:
        moment = datetime.fromtimestamp(float(epoch), tz=KST)
    except (OverflowError, OSError, TypeError, ValueError):
        return ""
    return moment.strftime("%m/%d %H:%M:%S")


def format_ping(latency_seconds: Optional[float]) -> str:
    """디스코드 웹소켓 지연(초)을 `123 ms` 로 표시한다. 측정 전(NaN)·이상값은 안내 문구로 대신한다."""
    if latency_seconds is None:
        return "측정 중"
    try:
        millis = float(latency_seconds) * 1000.0
    except (TypeError, ValueError):
        return "측정 중"
    if not math.isfinite(millis) or millis < 0:
        return "측정 중"
    return f"{round(millis)} ms"


def parse_meminfo(text: str) -> Optional[Tuple[int, int]]:
    """`/proc/meminfo` 내용에서 (전체 바이트, 사용 가능 바이트)를 뽑는다.

    MemAvailable 이 없으면 MemFree 로 대신한다. 전체 메모리를 못 읽으면 None.
    """
    values: Dict[str, int] = {}
    for line in (text or "").splitlines():
        match = re.match(
            r"^\s*(MemTotal|MemAvailable|MemFree):\s*(\d+)\s*kB\b", line
        )
        if not match:
            continue
        values.setdefault(match.group(1), int(match.group(2)))
    total_kb = values.get("MemTotal")
    available_kb = values.get("MemAvailable", values.get("MemFree"))
    if not total_kb or total_kb <= 0 or available_kb is None:
        return None
    return total_kb * 1024, max(0, available_kb) * 1024


def read_meminfo(path: str = "/proc/meminfo") -> Optional[Tuple[int, int]]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return parse_meminfo(fh.read())
    except OSError:
        return None


def format_memory_text(memory: Optional[Tuple[int, int]]) -> Optional[str]:
    if not memory:
        return None
    total_bytes, available_bytes = memory
    if total_bytes <= 0:
        return None
    used_bytes = max(0, total_bytes - max(0, available_bytes))
    percent = round(used_bytes / total_bytes * 100)
    return (
        f"사용 {used_bytes / GIB:.1f} GB / 전체 {total_bytes / GIB:.1f} GB "
        f"({percent}%)"
    )


def read_disk_usage(path: str = "."):
    try:
        return shutil.disk_usage(path)
    except OSError:
        return None


def format_disk_text(usage) -> Optional[str]:
    if usage is None:
        return None
    total = getattr(usage, "total", None)
    free = getattr(usage, "free", None)
    if not total or free is None:
        return None
    return f"여유 {max(0, free) / GIB:.1f} GB / 전체 {total / GIB:.1f} GB"


def _read_sys_file(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return None


def _read_sysfs_battery_status(base_dir: str) -> Dict[str, object]:
    """`/sys/class/power_supply/battery` 파일을 직접 읽는다. 읽을 수 있는 값만 담는다.

    `temp` 는 0.1°C 단위(예: 345 -> 34.5°C)이고, 범위를 벗어난 값은 무시한다.
    """
    result: Dict[str, object] = {}
    capacity_raw = _read_sys_file(os.path.join(base_dir, "capacity"))
    if capacity_raw is not None and re.match(r"^\d+$", capacity_raw):
        capacity = int(capacity_raw)
        if 0 <= capacity <= 100:
            result["capacity"] = capacity
    status_raw = _read_sys_file(os.path.join(base_dir, "status"))
    if status_raw:
        result["status"] = status_raw
    temp_raw = _read_sys_file(os.path.join(base_dir, "temp"))
    if temp_raw is not None:
        try:
            temp_tenths = float(temp_raw)
        except ValueError:
            temp_tenths = None
        if (
            temp_tenths is not None
            and math.isfinite(temp_tenths)
            and -500 <= temp_tenths <= 1500
        ):
            result["temp_c"] = temp_tenths / 10.0
    return result


def _coerce_battery_capacity(value: object) -> Optional[int]:
    """0~100 정수 배터리 잔량만 인정한다. (bool·소수·범위 밖·문자열 오류는 None)"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not re.match(r"^\d+(?:\.0+)?$", text):
            return None
        value = float(text)
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or not number.is_integer():
        return None
    capacity = int(number)
    if 0 <= capacity <= 100:
        return capacity
    return None


def _coerce_battery_temp_c(value: object) -> Optional[float]:
    """섭씨 온도로 볼 수 있는 값(-50~150°C, 유한한 수)만 인정한다."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        temp_c = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(temp_c) or not (-50.0 <= temp_c <= 150.0):
        return None
    return temp_c


def parse_termux_battery_json(raw: object) -> Dict[str, object]:
    """`termux-battery-status` 가 출력한 JSON 을 capacity/status/temp_c 로 바꾼다.

    `percentage` → `capacity`, `status` → `status`, `temperature`(°C) → `temp_c`.
    `plugged` 는 충전 판별 보조용이라 반환 값에는 넣지 않는다.
    """
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return {}
    text = raw.strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    result: Dict[str, object] = {}
    capacity = _coerce_battery_capacity(data.get("percentage"))
    if capacity is not None:
        result["capacity"] = capacity
    status = data.get("status")
    if isinstance(status, str) and status.strip():
        result["status"] = status.strip()
    temp_c = _coerce_battery_temp_c(data.get("temperature"))
    if temp_c is not None:
        result["temp_c"] = temp_c
    return result


def read_termux_battery_status(
    timeout: float = TERMUX_BATTERY_STATUS_TIMEOUT_SECONDS,
) -> Dict[str, object]:
    """Termux:API 의 `termux-battery-status` CLI 로 배터리 정보를 읽는다. 실패하면 빈 dict."""
    executable = shutil.which("termux-battery-status")
    if not executable:
        return {}
    try:
        completed = subprocess.run(
            [executable],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if getattr(completed, "returncode", 1) != 0:
        return {}
    return parse_termux_battery_json(getattr(completed, "stdout", ""))


def read_battery_status(base_dir: str = BATTERY_SYS_DIR) -> Dict[str, object]:
    """안드로이드(Termux) 배터리 정보를 읽는다. 읽을 수 있는 값만 담는다.

    먼저 `/sys/class/power_supply/battery` 파일을 직접 읽고, 최신 안드로이드
    SELinux 환경에서 `capacity` 를 못 읽으면 Termux:API 의 `termux-battery-status`
    CLI 출력(JSON)으로 대신 채운다. `temp_c` 는 섭씨(°C)이며 범위를 벗어난 값은 무시한다.
    """
    result = _read_sysfs_battery_status(base_dir)
    if "capacity" in result:
        return result
    fallback = read_termux_battery_status()
    for key, value in fallback.items():
        result.setdefault(key, value)
    return result


CHARGING_STATUS_VALUES = {"charging", "full"}

def is_battery_charging(battery: Optional[Dict[str, object]]) -> bool:
    """충전 중(또는 완충)으로 볼 수 있으면 True. 불확실한 상태는 충전 아님으로 본다."""
    if not isinstance(battery, dict):
        return False
    status = str(battery.get("status") or "").strip().lower()
    if status in CHARGING_STATUS_VALUES:
        return True
    plugged = str(battery.get("plugged") or "").strip().upper()
    if plugged.startswith("PLUGGED_"):
        return True
    return False


def battery_capacity_percent(battery: Optional[Dict[str, object]]) -> Optional[int]:
    if not isinstance(battery, dict):
        return None
    return _coerce_battery_capacity(battery.get("capacity"))


def should_reset_low_battery_alert(battery: Optional[Dict[str, object]]) -> bool:
    """배터리 부족 알림 상태를 풀 때인지: 잔량 20% 이상으로 회복되거나 충전을 시작했을 때."""
    capacity = battery_capacity_percent(battery)
    if capacity is not None and capacity >= LOW_BATTERY_RESET_PERCENT:
        return True
    return is_battery_charging(battery)


def should_send_low_battery_alert(
    battery: Optional[Dict[str, object]], *, already_alerted: bool = False
) -> bool:
    """지금 배터리 부족 알림을 보내야 하는지: 15% 미만 · 충전 아님 · 아직 안 보냄."""
    if already_alerted:
        return False
    capacity = battery_capacity_percent(battery)
    if capacity is None or capacity >= LOW_BATTERY_THRESHOLD_PERCENT:
        return False
    return not is_battery_charging(battery)


def build_low_battery_embed(battery: Dict[str, object]) -> discord.Embed:
    """배터리 부족 알림용 임베드 (잔량·온도·상태와 충전 안내)."""
    capacity = battery_capacity_percent(battery) or 0
    embed = discord.Embed(
        title="🔋 봇 배터리가 부족해요!",
        description=(
            f"봇이 돌아가는 폰의 배터리가 **{capacity}%** 남았어요.\n"
            "충전기를 꽂아 주세요!"
        ),
        color=LOW_BATTERY_ALERT_COLOR,
    )
    embed.add_field(name="현재 잔량", value=f"{capacity}%", inline=True)
    temp_c = battery.get("temp_c")
    if temp_c is not None:
        try:
            embed.add_field(name="온도", value=f"{float(temp_c):.1f}°C", inline=True)
        except (TypeError, ValueError):
            pass
    status = battery.get("status")
    if status:
        label = BATTERY_STATUS_LABELS.get(str(status).strip().lower())
        embed.add_field(name="상태", value=label or str(status), inline=True)
    embed.add_field(
        name="안내",
        value=(
            f"{LOW_BATTERY_THRESHOLD_PERCENT}% 미만일 때 한 번만 알려요. "
            f"충전기를 꽂거나 {LOW_BATTERY_RESET_PERCENT}% 이상 회복하면 다시 알림을 보낼 수 있어요."
        ),
        inline=False,
    )
    return embed


def channel_can_send_messages(channel, member) -> bool:
    """채널에 봇이 메시지를 보낼 권한(send_messages)이 있는지 확인한다."""
    permissions_for = getattr(channel, "permissions_for", None)
    if not callable(permissions_for) or member is None:
        return False
    try:
        permissions = permissions_for(member)
    except Exception:
        return False
    return bool(getattr(permissions, "send_messages", False))


def choose_guild_alert_channel(guild):
    """길드에서 배터리 부족 알림을 보낼 채널 한 곳을 고른다.

    `system_channel` 이 전송 가능하면 그곳, 아니면 전송 권한이 있는 첫 텍스트 채널.
    """
    if guild is None:
        return None
    member = getattr(guild, "me", None)
    system_channel = getattr(guild, "system_channel", None)
    if system_channel is not None and channel_can_send_messages(system_channel, member):
        return system_channel
    for channel in getattr(guild, "text_channels", None) or []:
        if channel_can_send_messages(channel, member):
            return channel
    return None


def format_battery_text(battery: Optional[Dict[str, object]]) -> Optional[str]:
    """배터리 잔량/온도가 하나도 없으면 None 을 돌려 필드 자체를 빼게 한다."""
    if not battery:
        return None
    parts: List[str] = []
    capacity = battery.get("capacity")
    if capacity is not None:
        status = battery.get("status")
        label = BATTERY_STATUS_LABELS.get(str(status).strip().lower()) if status else None
        if label:
            parts.append(f"{capacity}% ({label})")
        else:
            parts.append(f"{capacity}%")
    temp_c = battery.get("temp_c")
    if temp_c is not None:
        try:
            parts.append(f"{float(temp_c):.1f}°C")
        except (TypeError, ValueError):
            pass
    if not parts:
        return None
    return " · ".join(parts)


def build_battery_embed(battery: Optional[Dict[str, object]]) -> Optional[discord.Embed]:
    """`?배터리` 응답 임베드. 잔량·충전 상태·온도를 한눈에 보여 준다.

    읽을 수 있는 값이 하나도 없으면 None. 잔량이 15% 미만이고 충전 중이 아니면
    빨간색으로 강조하고 충전 안내를 덧붙인다.
    """
    text = format_battery_text(battery)
    if not text:
        return None
    low = should_send_low_battery_alert(battery)
    description = text
    if low:
        description += "\n⚠️ 배터리가 부족해요! 충전기를 꽂아 주세요."
    return discord.Embed(
        title="🔋 배터리 상태",
        description=description,
        color=LOW_BATTERY_CMD_COLOR if low else COLOR_PLAYING,
    )


def read_status_record(path: Optional[str] = None) -> Dict[str, object]:
    """`.bot_status.json` 을 읽는다. 없거나 깨져 있으면 빈 dict."""
    target = path or STATUS_FILE_PATH
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def extract_crossfade_seconds(
    record: Dict[str, object], default: int = CROSSFADE_DEFAULT_SECONDS
) -> int:
    """`.bot_status.json` 기록에서 크로스페이드 초를 꺼낸다 (없으면 default, 항상 0~10)."""
    if not isinstance(record, dict) or CROSSFADE_STATUS_KEY not in record:
        return clamp_crossfade_seconds(default)
    return clamp_crossfade_seconds(record.get(CROSSFADE_STATUS_KEY), default)


def load_crossfade_seconds(
    path: Optional[str] = None, environ=None
) -> int:
    """크로스페이드 설정을 읽는다 — `.bot_status.json` 우선, 없으면 `CROSSFADE_SECONDS`, 기본 3초."""
    record = read_status_record(path)
    if isinstance(record, dict) and CROSSFADE_STATUS_KEY in record:
        return extract_crossfade_seconds(record)
    env = os.environ if environ is None else environ
    raw = (env.get("CROSSFADE_SECONDS") or "").strip()
    if raw:
        return clamp_crossfade_seconds(raw)
    return CROSSFADE_DEFAULT_SECONDS


def save_crossfade_seconds(seconds: object, path: Optional[str] = None) -> bool:
    """크로스페이드 초를 `.bot_status.json` 에 원자적으로 저장한다(다른 필드 보존)."""
    value = clamp_crossfade_seconds(seconds)
    target = path or STATUS_FILE_PATH
    payload: Dict[str, object] = dict(read_status_record(target))
    payload[CROSSFADE_STATUS_KEY] = value
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def coerce_channel_id(value: object) -> Optional[int]:
    """양의 정수 채널 ID만 유효한 ID로 본다. (bool·0·음수·문자열 오류는 None)"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        channel_id = value
    elif isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return None
        channel_id = int(text)
    else:
        return None
    return channel_id if channel_id > 0 else None


def extract_startup_channel_id(record: Dict[str, object]) -> Optional[int]:
    """`.bot_status.json` 기록에서 마지막 `?업데이트` 채널 ID를 꺼낸다."""
    if not isinstance(record, dict):
        return None
    return coerce_channel_id(record.get("startup_channel_id"))


def extract_announced_version(record: Dict[str, object]) -> str:
    """`.bot_status.json` 에 저장된 '마지막으로 디스코드에 안내한 Bot UI 버전' 을 꺼낸다 (Bot UI 15.4 기능)."""
    if not isinstance(record, dict):
        return ""
    value = record.get("announced_version")
    return value.strip() if isinstance(value, str) else ""


def save_announced_version(version: object, path: Optional[str] = None) -> bool:
    """마지막으로 디스코드에 안내한 Bot UI 버전을 `.bot_status.json` 에 저장한다(다른 필드 보존)."""
    text = str(version or "").strip()[:20]
    if not text:
        return False
    target = path or STATUS_FILE_PATH
    payload: Dict[str, object] = dict(read_status_record(target))
    payload["announced_version"] = text
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def extract_low_battery_alerted(record: Dict[str, object]) -> bool:
    """`.bot_status.json` 기록에서 배터리 부족 알림을 이미 보냈는지 꺼낸다."""
    if not isinstance(record, dict):
        return False
    return record.get("low_battery_alerted") is True


def coerce_uptime_seconds(value: object) -> Optional[float]:
    """0 이상의 유한한 실수만 업타임 누적 초로 인정한다 (음수·NaN·bool 거부)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        try:
            seconds = float(value)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def extract_first_started_at(record: Dict[str, object]) -> Optional[float]:
    """`.bot_status.json` 에 저장된 누적 가동일수 기준 시각(에포크 초)을 꺼낸다."""
    if not isinstance(record, dict):
        return None
    return _coerce_epoch(record.get("first_started_at"))


def extract_accumulated_uptime_seconds(record: Dict[str, object]) -> float:
    """`.bot_status.json` 에 저장된 이전 실행들의 누적 가동시간(초)을 꺼낸다."""
    if not isinstance(record, dict):
        return 0.0
    seconds = coerce_uptime_seconds(record.get("accumulated_uptime_seconds"))
    return seconds if seconds is not None else 0.0


def save_low_battery_alerted(alerted: bool, path: Optional[str] = None) -> bool:
    """배터리 부족 알림 발송 상태를 `.bot_status.json` 에 저장한다(다른 필드는 보존)."""
    target = path or STATUS_FILE_PATH
    payload: Dict[str, object] = dict(read_status_record(target))
    if alerted:
        payload["low_battery_alerted"] = True
    else:
        payload.pop("low_battery_alerted", None)
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def resolve_welcome_channel_id(environ=None) -> Optional[int]:
    """`.env` 의 WELCOME_CHANNEL_ID 에서 시작 환영 메시지 채널 ID를 읽는다."""
    env = os.environ if environ is None else environ
    return coerce_channel_id(env.get("WELCOME_CHANNEL_ID"))


def write_status_record(
    path: Optional[str] = None,
    *,
    last_alive_at: float,
    stopped_at: Optional[float] = None,
    startup_channel_id: Optional[int] = None,
    first_started_at: Optional[float] = None,
    accumulated_uptime_seconds: Optional[float] = None,
) -> bool:
    """`.bot_status.json` 에 생존(또는 정상 종료) 시각을 원자적으로 기록한다.

    기존 파일에 `startup_channel_id`·`first_started_at`·`accumulated_uptime_seconds`
    가 있으면 함께 보존한다(스키마 하위 호환). 누적 가동일수 기준 시각과 누적
    가동시간은 인자로 넘기면 그 값으로 갱신하고, 없으면 기존 값을 유지한다.
    """
    target = path or STATUS_FILE_PATH
    existing = read_status_record(target)
    payload: Dict[str, object] = {"last_alive_at": float(last_alive_at)}
    if stopped_at is not None:
        payload["stopped_at"] = float(stopped_at)
    resolved_channel_id = coerce_channel_id(startup_channel_id)
    if resolved_channel_id is None:
        resolved_channel_id = extract_startup_channel_id(existing)
    if resolved_channel_id is not None:
        payload["startup_channel_id"] = resolved_channel_id
    if extract_low_battery_alerted(existing):
        payload["low_battery_alerted"] = True
    resolved_first_started_at = _coerce_epoch(first_started_at)
    if resolved_first_started_at is None:
        resolved_first_started_at = extract_first_started_at(existing)
    if resolved_first_started_at is not None:
        payload["first_started_at"] = resolved_first_started_at
    resolved_accumulated = coerce_uptime_seconds(accumulated_uptime_seconds)
    if resolved_accumulated is None and isinstance(existing, dict):
        resolved_accumulated = coerce_uptime_seconds(
            existing.get("accumulated_uptime_seconds")
        )
    if resolved_accumulated is not None:
        payload["accumulated_uptime_seconds"] = resolved_accumulated
    # 웹 대시보드 업데이트 메모는 생존·종료 기록을 다시 쓸 때도 유지한다
    if isinstance(existing, dict) and isinstance(existing.get("last_web_update"), dict):
        payload["last_web_update"] = existing["last_web_update"]
    # Bot UI 15.4: 마지막으로 디스코드에 안내한 버전도 하트비트 기록이 지우지 않게 보존한다
    announced_version = extract_announced_version(existing) if isinstance(existing, dict) else ""
    if announced_version:
        payload["announced_version"] = announced_version
    # Bot UI 14.4: 크로스페이드 설정(0 포함)도 생존 하트비트 기록이 지우지 않게 보존한다
    if isinstance(existing, dict) and CROSSFADE_STATUS_KEY in existing:
        payload[CROSSFADE_STATUS_KEY] = extract_crossfade_seconds(existing)
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def save_startup_channel_id(channel_id: object, path: Optional[str] = None) -> bool:
    """`?업데이트` 를 실행한 채널 ID를 `.bot_status.json` 에 저장한다.

    기존 기록(생존·종료 시각 등)은 그대로 두고 `startup_channel_id` 만 갱신한다.
    """
    valid = coerce_channel_id(channel_id)
    if valid is None:
        return False
    target = path or STATUS_FILE_PATH
    payload: Dict[str, object] = dict(read_status_record(target))
    payload["startup_channel_id"] = valid
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def save_last_web_update(note: Dict[str, object], path: Optional[str] = None) -> bool:
    """웹 대시보드 업데이트 결과 메모를 `.bot_status.json` 에 저장한다(다른 필드 보존)."""
    if not isinstance(note, dict):
        return False
    target = path or STATUS_FILE_PATH
    payload: Dict[str, object] = dict(read_status_record(target))
    clean: Dict[str, object] = {}
    for key in ("status", "version", "updated_at"):
        value = note.get(key)
        if value is not None and not isinstance(value, (dict, list)):
            clean[key] = value
    commits = note.get("commits")
    if isinstance(commits, (list, tuple)):
        clean["commits"] = [
            str(item)[:120] for item in list(commits)[:5] if str(item).strip()
        ]
    payload["last_web_update"] = clean
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def _coerce_epoch(value: object) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        epoch = float(value)
    elif isinstance(value, str):
        try:
            epoch = float(value)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(epoch) or epoch <= 0:
        return None
    return epoch


def extract_last_offline_at(record: Dict[str, object]) -> Optional[float]:
    """이전 실행이 마지막으로 살아 있던/꺼진 시각(에포크 초)을 고른다.

    정상 종료 기록(`stopped_at`)이 생존 시각(`last_alive_at`)과 같거나 뒤면 그 값을,
    비정상 종료(크래시·배터리 방전)라면 마지막 하트비트(`last_alive_at`)를 쓴다.
    """
    if not isinstance(record, dict):
        return None
    stopped_at = _coerce_epoch(record.get("stopped_at"))
    last_alive_at = _coerce_epoch(record.get("last_alive_at"))
    if stopped_at is not None and (last_alive_at is None or stopped_at >= last_alive_at):
        return stopped_at
    return last_alive_at


# ---------------------------------------------------------------------------
# 72시간 가동 이력 (.uptime_history.json · Bot UI 12.2)
#   - 시간대 키: 에포크 초 // 3600 정수 (UTC·KST 공통 — 9시간 차이라 경계가 같다)
#   - 버킷 하나 = {"online": 틱 수, "restarts": 횟수, "shutdowns": 횟수, "offline": 0/1}
#   - 상태: online(정상 가동) / partial(재시작·점검) / offline(꺼짐) / unknown(기록 이전)
# ---------------------------------------------------------------------------
def uptime_hour_key(epoch: object) -> int:
    """에포크 초를 시간대 정수로 내림한다."""
    value = _coerce_epoch(epoch)
    if value is None:
        return 0
    return int(math.floor(value / 3600.0))


def _coerce_hour_key(value: object) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        key = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            return None
        key = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text.isdigit():
            return None
        key = int(text)
    else:
        return None
    return key if key >= 0 else None


def _empty_uptime_history() -> Dict[str, object]:
    return {"first_hour": None, "hours": {}}


def _new_uptime_entry() -> Dict[str, int]:
    return {"online": 0, "restarts": 0, "shutdowns": 0, "offline": 0}


def _normalize_uptime_entry(raw: object) -> Optional[Dict[str, int]]:
    if not isinstance(raw, dict):
        return None
    entry: Dict[str, int] = {}
    for name in ("online", "restarts", "shutdowns", "offline"):
        value = raw.get(name, 0)
        if isinstance(value, bool):
            value = 1 if value else 0
        if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            value = 0
        entry[name] = max(0, int(value))
    return entry


def read_uptime_history(path: Optional[str] = None) -> Dict[str, object]:
    """`.uptime_history.json` 을 읽는다. 없거나 깨져 있으면 빈 기록."""
    target = path or UPTIME_HISTORY_FILE_PATH
    history = _empty_uptime_history()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return history
    if not isinstance(data, dict):
        return history
    hours: Dict[int, Dict[str, int]] = {}
    raw_hours = data.get("hours")
    if isinstance(raw_hours, dict):
        for key, raw_entry in raw_hours.items():
            hour = _coerce_hour_key(key)
            entry = _normalize_uptime_entry(raw_entry)
            if hour is not None and entry is not None:
                hours[hour] = entry
    first_hour = _coerce_hour_key(data.get("first_hour"))
    if first_hour is None and hours:
        first_hour = min(hours)
    history["first_hour"] = first_hour
    history["hours"] = hours
    return history


def write_uptime_history(
    history: Dict[str, object], path: Optional[str] = None
) -> bool:
    """`.uptime_history.json` 을 원자적으로 저장한다(tmp 파일 → os.replace)."""
    if not isinstance(history, dict):
        return False
    target = path or UPTIME_HISTORY_FILE_PATH
    hours: Dict[str, Dict[str, int]] = {}
    raw_hours = history.get("hours")
    if isinstance(raw_hours, dict):
        for key, raw_entry in raw_hours.items():
            hour = _coerce_hour_key(key)
            entry = _normalize_uptime_entry(raw_entry)
            if hour is not None and entry is not None:
                hours[str(hour)] = entry
    payload = {
        "first_hour": _coerce_hour_key(history.get("first_hour")),
        "hours": {key: hours[key] for key in sorted(hours, key=int)},
    }
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, separators=(",", ":"))
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def record_uptime_activity(
    history: Dict[str, object],
    epoch: object,
    *,
    online: int = 0,
    restarts: int = 0,
    shutdowns: int = 0,
) -> Optional[int]:
    """지정한 시간대 버킷에 온라인 틱·재시작·정상 종료 횟수를 더한다."""
    value = _coerce_epoch(epoch)
    if value is None or not isinstance(history, dict):
        return None
    hour = uptime_hour_key(value)
    hours = history.setdefault("hours", {})
    if not isinstance(hours, dict):
        hours = {}
        history["hours"] = hours
    entry = hours.get(hour)
    if not isinstance(entry, dict):
        entry = _new_uptime_entry()
        hours[hour] = entry
    entry["online"] = max(0, int(entry.get("online", 0) or 0)) + max(0, int(online))
    entry["restarts"] = max(0, int(entry.get("restarts", 0) or 0)) + max(0, int(restarts))
    entry["shutdowns"] = max(0, int(entry.get("shutdowns", 0) or 0)) + max(0, int(shutdowns))
    entry["offline"] = max(0, int(entry.get("offline", 0) or 0))
    first_hour = _coerce_hour_key(history.get("first_hour"))
    if first_hour is None or hour < first_hour:
        history["first_hour"] = hour
    return hour


def fill_uptime_gap(
    history: Dict[str, object],
    last_alive_epoch: object,
    now_epoch: object,
    *,
    window_hours: int = UPTIME_HISTORY_WINDOW_HOURS,
) -> List[int]:
    """마지막 생존 시각과 지금 사이의 빈 시간대(최근 72시간 안)를 오프라인으로 채운다."""
    last_value = _coerce_epoch(last_alive_epoch)
    now_value = _coerce_epoch(now_epoch)
    if last_value is None or now_value is None or not isinstance(history, dict):
        return []
    last_hour = uptime_hour_key(last_value)
    now_hour = uptime_hour_key(now_value)
    if last_hour >= now_hour:
        return []
    earliest = now_hour - max(1, int(window_hours)) + 1
    start = max(last_hour + 1, earliest)
    hours = history.setdefault("hours", {})
    if not isinstance(hours, dict):
        hours = {}
        history["hours"] = hours
    filled: List[int] = []
    for hour in range(start, now_hour):
        if hours.get(hour) is None:
            entry = _new_uptime_entry()
            entry["offline"] = 1
            hours[hour] = entry
            filled.append(hour)
    if filled:
        first_hour = _coerce_hour_key(history.get("first_hour"))
        smallest = min(filled)
        if first_hour is None or smallest < first_hour:
            history["first_hour"] = smallest
    return filled


def prune_uptime_history(
    history: Dict[str, object],
    now_epoch: object,
    *,
    retention_hours: int = UPTIME_HISTORY_RETENTION_HOURS,
) -> int:
    """보존 기간(기본 96시간)보다 오래된 시간대 기록을 지운다."""
    now_value = _coerce_epoch(now_epoch)
    if now_value is None or not isinstance(history, dict):
        return 0
    hours = history.get("hours")
    if not isinstance(hours, dict):
        return 0
    cutoff = uptime_hour_key(now_value) - max(1, int(retention_hours)) + 1
    stale = [key for key in hours if isinstance(key, int) and key < cutoff]
    for key in stale:
        del hours[key]
    return len(stale)


def classify_uptime_hour(
    entry: object, hour: Optional[int] = None, first_hour: Optional[int] = None
) -> str:
    """시간대 버킷 하나의 상태를 online/partial/offline/unknown 중 하나로 정한다."""
    if not isinstance(entry, dict):
        if hour is not None and first_hour is not None and hour >= first_hour:
            return UPTIME_STATE_OFFLINE
        return UPTIME_STATE_UNKNOWN
    try:
        restarts = int(entry.get("restarts", 0) or 0)
        online = int(entry.get("online", 0) or 0)
        shutdowns = int(entry.get("shutdowns", 0) or 0)
        offline = int(entry.get("offline", 0) or 0)
    except (TypeError, ValueError):
        return UPTIME_STATE_UNKNOWN
    if restarts > 0:
        return UPTIME_STATE_PARTIAL
    if online > 0 or shutdowns > 0:
        return UPTIME_STATE_ONLINE
    if offline > 0:
        return UPTIME_STATE_OFFLINE
    return UPTIME_STATE_OFFLINE


def format_uptime_hour_label(hour: int) -> str:
    """시간대 정수를 KST `12/26 20시` 표기로 바꾼다."""
    try:
        moment = datetime.fromtimestamp(int(hour) * 3600, tz=KST)
    except (OverflowError, OSError, TypeError, ValueError):
        return ""
    return moment.strftime("%m/%d %H시")


def build_uptime_history_72h(
    history: Optional[Dict[str, object]],
    now_epoch: Optional[object] = None,
    *,
    window_hours: int = UPTIME_HISTORY_WINDOW_HOURS,
) -> List[Dict[str, str]]:
    """최근 72시간(KST 시간대) 막대 목록 — 가장 오래된 시간이 왼쪽, 현재 시간이 오른쪽."""
    now_value = _coerce_epoch(now_epoch)
    if now_value is None:
        now_value = time.time()
    now_hour = uptime_hour_key(now_value)
    hours: Dict[int, Dict[str, int]] = {}
    first_hour: Optional[int] = None
    if isinstance(history, dict):
        raw_hours = history.get("hours")
        if isinstance(raw_hours, dict):
            for key, raw_entry in raw_hours.items():
                hour = _coerce_hour_key(key)
                entry = _normalize_uptime_entry(raw_entry)
                if hour is not None and entry is not None:
                    hours[hour] = entry
        first_hour = _coerce_hour_key(history.get("first_hour"))
    if first_hour is None and hours:
        first_hour = min(hours)
    bars: List[Dict[str, str]] = []
    for hour in range(now_hour - max(1, int(window_hours)) + 1, now_hour + 1):
        state = classify_uptime_hour(hours.get(hour), hour, first_hour)
        bars.append(
            {
                "hour_label": format_uptime_hour_label(hour),
                "state": state,
                "label": UPTIME_STATE_LABELS.get(state, ""),
            }
        )
    return bars


def compute_uptime_72h_percent(bars: object) -> Optional[float]:
    """72시간 막대에서 가동률(%)을 계산한다 — online 1.0 · partial 0.5 · offline 0.0, unknown 제외."""
    if not isinstance(bars, (list, tuple)):
        return None
    total = 0.0
    counted = 0
    for bar in bars:
        if not isinstance(bar, dict):
            continue
        weight = UPTIME_STATE_WEIGHTS.get(str(bar.get("state") or ""))
        if weight is None:
            continue
        total += weight
        counted += 1
    if counted <= 0:
        return None
    return round(total * 100.0 / counted, 1)


def format_voice_text(voice_clients, guild_count: int) -> str:
    connected = 0
    playing = 0
    for vc in voice_clients or []:
        is_connected = getattr(vc, "is_connected", None)
        if not (callable(is_connected) and is_connected()):
            continue
        connected += 1
        is_playing = getattr(vc, "is_playing", None)
        is_paused = getattr(vc, "is_paused", None)
        if (callable(is_playing) and is_playing()) or (
            callable(is_paused) and is_paused()
        ):
            playing += 1
    return (
        f"{connected}개 채널 연결 중 ({playing}개 재생 중) · "
        f"{int(guild_count or 0)}개 서버"
    )


def format_environment_text() -> str:
    return f"Python {platform.python_version()} · discord.py {discord.__version__}"


# ---------------------------------------------------------------------------
# 아침 브리핑 (?브리핑) — 춘천 날씨·미세먼지·강원중 급식·주요 뉴스
# ---------------------------------------------------------------------------
BRIEFING_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".briefing_config.json"
)
BRIEFING_CHECK_INTERVAL_SECONDS = 30.0  # 스케줄 확인 주기(초)
BRIEFING_WINDOW_MINUTES = 5             # 정각을 놓쳐도 이 시간 안에 켜지면 한 번 보냄
BRIEFING_TIMEOUT_SECONDS = 15.0


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    if value < minimum or value > maximum:
        return default
    return value


NEIS_OFFICE_CODE = (os.getenv("NEIS_OFFICE_CODE") or "K10").strip() or "K10"
NEIS_SCHOOL_CODE = (os.getenv("NEIS_SCHOOL_CODE") or "7812108").strip() or "7812108"
SCHOOL_NAME = (os.getenv("SCHOOL_NAME") or "강원중학교").strip() or "강원중학교"
SCHOOL_GRADE = (os.getenv("SCHOOL_GRADE") or "1").strip() or "1"
SCHOOL_CLASS = (os.getenv("SCHOOL_CLASS") or "2").strip() or "2"
NEIS_API_KEY = (os.getenv("NEIS_API_KEY") or "").strip()
WEATHER_CITY_NAME = (os.getenv("WEATHER_CITY_NAME") or "춘천").strip() or "춘천"
BRIEFING_HOUR = _env_int("BRIEFING_HOUR", 7, 0, 23)
BRIEFING_MINUTE = _env_int("BRIEFING_MINUTE", 0, 0, 59)
BRIEFING_CHANNEL_ID = (os.getenv("BRIEFING_CHANNEL_ID") or "").strip()

WEATHER_LATITUDE = 37.8813
WEATHER_LONGITUDE = 127.7298
OPEN_METEO_WEATHER_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AIR_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
NEIS_MEAL_URL = "https://open.neis.go.kr/hub/mealServiceDietInfo"
# 시간표 — kschoolinfo(1순위, 키 없이 7교시 전체) → NEIS(대체, 키가 없으면 5줄까지)
KSCHOOLINFO_TIMETABLE_URL = "https://kschoolinfo.com/api/v1/timetable"
NEIS_TIMETABLE_URL = "https://open.neis.go.kr/hub/misTimetable"
TIMETABLE_TIMEOUT_SECONDS = 10.0

# 주요 뉴스 (Google News 한국 RSS) — 표준 라이브러리 xml.etree.ElementTree 로 파싱
NEWS_RSS_URL = "https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko"
NEWS_TIMEOUT_SECONDS = 8.0
NEWS_USER_AGENT = "Mozilla/5.0"
NEWS_RSS_HEADERS = {"User-Agent": NEWS_USER_AGENT}
MAX_BRIEFING_NEWS = 4
NEWS_TITLE_LIMIT = 80
NEWS_FIELD_CHAR_BUDGET = 1000  # Discord 필드 값 한도(1024자)보다 여유 있게

BRIEFING_MEAL_EMPTY_MESSAGE = "오늘은 등록된 급식이 없어요. (주말·방학·휴교일)"
BRIEFING_WEATHER_ERROR_MESSAGE = "날씨 정보를 불러오지 못했어요. 잠시 후 다시 시도해 주세요."
BRIEFING_AIR_ERROR_MESSAGE = "미세먼지 정보를 불러오지 못했어요. 잠시 후 다시 시도해 주세요."
BRIEFING_MEAL_ERROR_MESSAGE = "급식 정보를 불러오지 못했어요. 잠시 후 다시 시도해 주세요."
BRIEFING_NEWS_ERROR_MESSAGE = "뉴스를 불러오지 못했어요."
BRIEFING_NEWS_EMPTY_MESSAGE = "표시할 주요 뉴스가 없어요."
BRIEFING_GENERIC_ERROR_MESSAGE = "브리핑을 불러오는 중 문제가 생겼어요. 잠시 후 다시 시도해 주세요."

# 급식 전용 명령 (?급식) — 급식 메뉴만 보여 준다.
MEAL_EMPTY_MESSAGE = "오늘은 등록된 급식이 없어요. (주말·방학·휴교일)"
MEAL_ERROR_MESSAGE = "급식 정보를 불러오지 못했어요."

# 시간표 전용 명령 (?시간표) 과 브리핑 시간표 필드
TIMETABLE_EMPTY_MESSAGE = "등록된 시간표가 없어요. (주말·방학·휴교일)"
TIMETABLE_ERROR_MESSAGE = "시간표를 불러오지 못했어요."
BRIEFING_TIMETABLE_EMPTY_MESSAGE = "등록된 시간표가 없어요."
BRIEFING_TIMETABLE_ERROR_MESSAGE = "시간표를 불러오지 못했어요."

KOREAN_WEEKDAYS = ("월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일")

# WMO 날씨 코드 → 한국어 설명
WMO_WEATHER_CODES: Dict[int, str] = {
    0: "맑음",
    1: "대체로 맑음",
    2: "구름 많음",
    3: "흐림",
    45: "안개",
    48: "안개",
    51: "이슬비",
    53: "이슬비",
    55: "이슬비",
    56: "어는 이슬비",
    57: "어는 이슬비",
    61: "비",
    63: "비",
    65: "비",
    66: "어는 비",
    67: "어는 비",
    71: "눈",
    73: "눈",
    75: "눈",
    77: "눈",
    80: "소나기",
    81: "소나기",
    82: "소나기",
    85: "눈 소나기",
    86: "눈 소나기",
    95: "천둥번개",
    96: "천둥번개",
    99: "천둥번개",
}

ALLERGY_NUMBER_RE = re.compile(r"\s*\(\s*(?:\d+\s*\.\s*)*\d+\s*\.?\s*\)")
BR_TAG_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


@dataclass
class WeatherInfo:
    temperature: Optional[float]
    apparent_temperature: Optional[float]
    weather_code: Optional[int]
    temp_max: Optional[float]
    temp_min: Optional[float]
    precipitation_probability: Optional[float]


@dataclass
class AirQualityInfo:
    pm10: Optional[float]
    pm2_5: Optional[float]


@dataclass
class NewsItem:
    title: str
    link: str = ""


@dataclass
class BriefingData:
    weather: Optional[WeatherInfo] = None
    air_quality: Optional[AirQualityInfo] = None
    meal_menu: Optional[List[str]] = None  # None = 등록된 급식 없음
    timetable: Optional[List[Tuple[int, str]]] = None  # None/[] = 등록된 시간표 없음
    news: List[NewsItem] = field(default_factory=list)
    weather_failed: bool = False
    air_failed: bool = False
    meal_failed: bool = False
    timetable_failed: bool = False
    news_failed: bool = False


def _coerce_float(value: object) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def weather_code_to_korean(code: object) -> str:
    """WMO 날씨 코드를 한국어 설명으로 바꾼다."""
    num = _coerce_float(code)
    if num is None:
        return "알 수 없음"
    return WMO_WEATHER_CODES.get(int(num), "알 수 없음")


def pm10_grade(value: object) -> str:
    """미세먼지(PM10) 등급 — <=30 좋음, <=80 보통, <=150 나쁨, 나머지 매우 나쁨."""
    num = _coerce_float(value)
    if num is None:
        return "정보 없음"
    if num <= 30:
        return "좋음"
    if num <= 80:
        return "보통"
    if num <= 150:
        return "나쁨"
    return "매우 나쁨"


def pm2_5_grade(value: object) -> str:
    """초미세먼지(PM2.5) 등급 — <=15 좋음, <=35 보통, <=75 나쁨, 나머지 매우 나쁨."""
    num = _coerce_float(value)
    if num is None:
        return "정보 없음"
    if num <= 15:
        return "좋음"
    if num <= 35:
        return "보통"
    if num <= 75:
        return "나쁨"
    return "매우 나쁨"


def to_kst(moment: Optional[datetime] = None) -> datetime:
    """naive 시각은 KST로 보고, 다른 시간대 시각은 KST로 바꾼다."""
    if moment is None:
        return datetime.now(KST)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=KST)
    return moment.astimezone(KST)


BRIEFING_DISABLE_WORDS = {
    "해제",
    "끄기",
    "삭제",
    "비활성화",
    "없음",
    "off",
    "disable",
}
BRIEFING_DEFAULT_WORDS = {"", "켜기", "설정", "on", "enable"}


@dataclass(frozen=True)
class BriefingTimeOption:
    """`?브리핑설정` 인자를 해석한 결과. action 은 "set" · "off" · "error" 중 하나다."""

    action: str
    hour: Optional[int] = None
    minute: Optional[int] = None
    error: Optional[str] = None

    @property
    def is_set(self) -> bool:
        return self.action == "set"

    @property
    def is_off(self) -> bool:
        return self.action == "off"

    @property
    def is_error(self) -> bool:
        return self.action == "error"


def build_briefing_time_error_message(prefix: Optional[str] = None) -> str:
    """시간 형식이 잘못됐을 때 예시와 함께 보여 줄 안내 문구."""
    p = BOT_PREFIX if prefix is None else prefix
    return (
        "시간을 이해하지 못했어요. 예: "
        f"`{p}브리핑설정 6시`, `{p}브리핑설정 6시 30분`, "
        f"`{p}브리핑설정 07:20`, `{p}브리핑설정 해제`"
    )


def format_briefing_time_korean(hour: int, minute: int) -> str:
    """(6, 0) -> '오전 6시 00분', (13, 30) -> '오후 1시 30분'."""
    period = "오전" if hour < 12 else "오후"
    display_hour = hour % 12 or 12
    return f"{period} {display_hour}시 {minute:02d}분"


def parse_briefing_time_and_mode(text: str) -> BriefingTimeOption:
    """`?브리핑설정` 뒤에 붙은 글자를 시각(시/분) 또는 해제 동작으로 해석한다.

    - `""`(빼기), `"켜기"`, `"설정"`, `"on"` -> 기본 시각 (보통 07:00)
    - `"해제"`, `"끄기"`, `"삭제"`, `"off"` -> 해제
    - `"6시"`, `"6시 30분"`, `"6시30분"`, `"6시 반"` -> 한국어 시각 표기
    - `"07:20"`, `"7:20"`, `"06:00"` -> 콜론 표기
    - `"오전 6시"`, `"오후 1시"`, `"오후 1시 30분"`, `"오전 07:20"` -> 오전/오후 표기
    - `"6"`, `"7"`, `"13"` -> 시간 정수만 (분은 0)
    """
    raw = (text or "").strip()
    normalized = re.sub(r"\s+", " ", raw).lower()

    if normalized in BRIEFING_DISABLE_WORDS:
        return BriefingTimeOption(action="off")
    if normalized in BRIEFING_DEFAULT_WORDS:
        return BriefingTimeOption("set", BRIEFING_HOUR, BRIEFING_MINUTE)

    meridiem: Optional[str] = None
    body = normalized
    for prefix, value in (("오전", "am"), ("오후", "pm"), ("am", "am"), ("pm", "pm")):
        if body.startswith(prefix):
            meridiem = value
            body = body[len(prefix):].strip()
            break
    if not body:
        return BriefingTimeOption("error", error=build_briefing_time_error_message())

    hour: Optional[int] = None
    minute: Optional[int] = None

    colon_match = re.fullmatch(r"(\d{1,2})\s*[:：]\s*(\d{1,2})", body)
    if colon_match:
        hour = int(colon_match.group(1))
        minute = int(colon_match.group(2))
    else:
        korean_match = re.fullmatch(
            r"(\d{1,2})\s*시(?:\s*(?:(\d{1,2})\s*(?:분)?|(반)))?", body
        )
        if korean_match:
            hour = int(korean_match.group(1))
            if korean_match.group(3):
                minute = 30
            elif korean_match.group(2) is not None:
                minute = int(korean_match.group(2))
            else:
                minute = 0
        else:
            plain_match = re.fullmatch(r"(\d{1,2})", body)
            if plain_match:
                hour = int(plain_match.group(1))
                minute = 0

    if hour is None or minute is None:
        return BriefingTimeOption("error", error=build_briefing_time_error_message())

    if meridiem is not None:
        if not 0 <= hour <= 12:
            return BriefingTimeOption("error", error=build_briefing_time_error_message())
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return BriefingTimeOption("error", error=build_briefing_time_error_message())

    return BriefingTimeOption("set", hour, minute)


def is_briefing_window(
    moment: Optional[datetime] = None,
    hour: Optional[int] = None,
    minute: Optional[int] = None,
) -> bool:
    """지정한 시각(기본 매일 07:00 KST)과 놓침 보정 창(5분) 안인지 확인한다."""
    kst_now = to_kst(moment)
    target_hour = BRIEFING_HOUR if hour is None else hour
    target_minute = BRIEFING_MINUTE if minute is None else minute
    now_minutes = kst_now.hour * 60 + kst_now.minute
    start_minutes = target_hour * 60 + target_minute
    elapsed = (now_minutes - start_minutes) % (24 * 60)
    return elapsed < BRIEFING_WINDOW_MINUTES


def _first_daily_value(daily: Dict[str, object], key: str) -> Optional[float]:
    values = daily.get(key)
    if isinstance(values, list) and values:
        return _coerce_float(values[0])
    return _coerce_float(values)


def parse_weather_payload(payload: object) -> Optional[WeatherInfo]:
    """Open-Meteo forecast 응답을 WeatherInfo로 바꾼다. 형식이 어긋나면 None."""
    if not isinstance(payload, dict):
        return None
    current = payload.get("current")
    daily = payload.get("daily")
    if not isinstance(current, dict) or not isinstance(daily, dict):
        return None
    temperature = _coerce_float(current.get("temperature_2m"))
    apparent = _coerce_float(current.get("apparent_temperature"))
    code_num = _coerce_float(current.get("weather_code"))
    if temperature is None and apparent is None and code_num is None:
        return None
    return WeatherInfo(
        temperature=temperature,
        apparent_temperature=apparent,
        weather_code=int(code_num) if code_num is not None else None,
        temp_max=_first_daily_value(daily, "temperature_2m_max"),
        temp_min=_first_daily_value(daily, "temperature_2m_min"),
        precipitation_probability=_first_daily_value(
            daily, "precipitation_probability_max"
        ),
    )


def parse_air_quality_payload(payload: object) -> Optional[AirQualityInfo]:
    """Open-Meteo air-quality 응답에서 현재 PM10·PM2.5 값을 꺼낸다."""
    if not isinstance(payload, dict):
        return None
    current = payload.get("current")
    if not isinstance(current, dict):
        return None
    pm10 = _coerce_float(current.get("pm10"))
    pm2_5 = _coerce_float(current.get("pm2_5"))
    if pm10 is None and pm2_5 is None:
        return None
    return AirQualityInfo(pm10=pm10, pm2_5=pm2_5)


def strip_allergy_numbers(text: str) -> str:
    """NEIS 메뉴의 알레르기 번호 표시(예: `(1.2.5.6.)`)를 떼어 낸다."""
    cleaned = ALLERGY_NUMBER_RE.sub("", text or "")
    return re.sub(r"\s+", " ", cleaned).strip()


def parse_meal_payload(payload: object) -> Optional[List[str]]:
    """NEIS 급식 응답에서 오늘의 중식 메뉴를 뽑는다. 급식이 없으면(INFO-200) None."""
    if not isinstance(payload, dict):
        return None
    top_result = payload.get("RESULT")
    if isinstance(top_result, dict) and str(top_result.get("CODE", "")).upper() == "INFO-200":
        return None
    sections = payload.get("mealServiceDietInfo")
    if not isinstance(sections, list):
        return None
    rows: List[dict] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        head = section.get("head")
        if isinstance(head, list):
            for item in head:
                if not isinstance(item, dict):
                    continue
                result = item.get("RESULT")
                if isinstance(result, dict) and str(result.get("CODE", "")).upper() == "INFO-200":
                    return None
        row = section.get("row")
        if isinstance(row, list):
            rows.extend(r for r in row if isinstance(r, dict))
    if not rows:
        return None
    # 중식(MMEAL_SC_CODE=2)을 우선하고, 없으면 첫 식사 행을 쓴다.
    chosen = None
    for row in rows:
        if str(row.get("MMEAL_SC_CODE", "")).strip() == "2":
            chosen = row
            break
    if chosen is None:
        chosen = rows[0]
    dish_text = str(chosen.get("DDISH_NM") or "")
    lines: List[str] = []
    for part in BR_TAG_RE.split(dish_text):
        item = strip_allergy_numbers(part)
        if item:
            lines.append(item)
    return lines or None


def parse_news_rss(
    xml_text: object, limit: int = MAX_BRIEFING_NEWS
) -> Optional[List[NewsItem]]:
    """Google News 한국 RSS XML에서 상위 기사(제목·링크)를 뽑는다.

    XML이 깨져 있거나 형식이 어긋나면 None(실패), 정상 XML이면 기사 목록(0개일 수 있음)을 돌려준다.
    """
    if isinstance(xml_text, str):
        if not xml_text.strip():
            return None
        payload: object = xml_text.encode("utf-8")
    elif isinstance(xml_text, (bytes, bytearray)):
        payload = bytes(xml_text)
    else:
        return None
    try:
        root = ET.fromstring(payload)
    except (ET.ParseError, ValueError, TypeError):
        return None
    channel = root.find("channel")
    if channel is None:
        return None
    items: List[NewsItem] = []
    for item in channel.findall("item"):
        if len(items) >= limit:
            break
        title = re.sub(r"\s+", " ", item.findtext("title") or "").strip()
        if not title:
            continue
        link = (item.findtext("link") or "").strip()
        items.append(NewsItem(title=title, link=link))
    return items


def _sanitize_news_link(link: object) -> str:
    """`[제목](링크)` 마크다운을 깨뜨리는 문자를 링크에서 제거한다."""
    url = str(link or "").strip()
    if not url or not re.match(r"^https?://", url, re.IGNORECASE):
        return ""
    if any(ch.isspace() for ch in url) or any(ch in url for ch in "()<>"):
        url = (
            url.replace("<", "%3C")
            .replace(">", "%3E")
            .replace("(", "%28")
            .replace(")", "%29")
        )
        url = re.sub(r"\s", "%20", url)
    return url


def format_news_text(
    items: Iterable[NewsItem],
    *,
    max_items: int = MAX_BRIEFING_NEWS,
    budget: int = NEWS_FIELD_CHAR_BUDGET,
) -> str:
    """주요 뉴스 목록을 임베드 필드용 텍스트로 만든다.

    `1. [제목](링크)` 형식을 기본으로 하고, 링크까지 넣으면 글자 예산(budget)을 넘는 기사는
    링크 없이 `1. 제목`으로 남긴다. 제목만으로도 예산을 넘으면 뒤에서부터 덜어 낸다.
    """
    selected = [
        item for item in (items or []) if re.sub(r"\s+", " ", item.title or "").strip()
    ][:max_items]
    if not selected:
        return ""

    plain_lines: List[str] = []
    linked_lines: List[Optional[str]] = []
    for index, item in enumerate(selected, start=1):
        title = safe_title(item.title, NEWS_TITLE_LIMIT)
        plain_line = f"{index}. {title}"
        link = _sanitize_news_link(item.link)
        plain_lines.append(plain_line)
        linked_lines.append(f"{index}. [{title}]({link})" if link else None)

    while len(plain_lines) > 1 and len("\n".join(plain_lines)) > budget:
        plain_lines.pop()
        linked_lines.pop()

    lines = list(plain_lines)
    for index, linked_line in enumerate(linked_lines):
        if linked_line is None:
            continue
        candidate = lines[:index] + [linked_line] + lines[index + 1:]
        if len("\n".join(candidate)) <= budget:
            lines = candidate
    return "\n".join(lines)[:budget]


def build_weather_url() -> str:
    query = urllib.parse.urlencode(
        {
            "latitude": WEATHER_LATITUDE,
            "longitude": WEATHER_LONGITUDE,
            "current": "temperature_2m,apparent_temperature,weather_code",
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "Asia/Seoul",
            "forecast_days": 1,
        },
        safe=",/:",
    )
    return f"{OPEN_METEO_WEATHER_URL}?{query}"


def build_air_quality_url() -> str:
    query = urllib.parse.urlencode(
        {
            "latitude": WEATHER_LATITUDE,
            "longitude": WEATHER_LONGITUDE,
            "current": "pm10,pm2_5",
            "timezone": "Asia/Seoul",
        },
        safe=",/:",
    )
    return f"{OPEN_METEO_AIR_URL}?{query}"


def build_meal_url(ymd: Optional[str] = None) -> str:
    target_ymd = ymd or to_kst().strftime("%Y%m%d")
    query = urllib.parse.urlencode(
        {
            "Type": "json",
            "ATPT_OFCDC_SC_CODE": NEIS_OFFICE_CODE,
            "SD_SCHUL_CODE": NEIS_SCHOOL_CODE,
            "MLSV_YMD": target_ymd,
        }
    )
    return f"{NEIS_MEAL_URL}?{query}"


async def _briefing_get_json(
    session: aiohttp.ClientSession, url: str
) -> Tuple[int, Optional[object]]:
    async with session.get(url) as resp:
        status = resp.status
        text = await resp.text(errors="replace")
    if not text:
        return status, None
    try:
        return status, json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return status, None


async def _briefing_get_text(
    session: aiohttp.ClientSession,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: Optional[float] = None,
) -> Tuple[int, str]:
    kwargs: Dict[str, object] = {}
    if headers:
        kwargs["headers"] = headers
    if timeout is not None:
        kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout)
    async with session.get(url, **kwargs) as resp:
        status = resp.status
        text = await resp.text(errors="replace")
    return status, text or ""


def _briefing_ok_payload(result: object) -> Optional[object]:
    if isinstance(result, BaseException) or not isinstance(result, tuple):
        return None
    status, payload = result[0], result[1]
    if status != 200 or payload is None:
        return None
    return payload


async def fetch_news_rss(
    session: aiohttp.ClientSession, url: Optional[str] = None
) -> Optional[List[NewsItem]]:
    """Google News 한국 RSS를 받아 파싱한다. 실패(HTTP 오류·깨진 XML)하면 None."""
    status, text = await _briefing_get_text(
        session,
        url or NEWS_RSS_URL,
        headers=NEWS_RSS_HEADERS,
        timeout=NEWS_TIMEOUT_SECONDS,
    )
    if status != 200 or not text.strip():
        return None
    return parse_news_rss(text)


async def fetch_briefing_data(
    moment: Optional[datetime] = None, *, timeout: float = BRIEFING_TIMEOUT_SECONDS
) -> BriefingData:
    """춘천 날씨·미세먼지·강원중 급식·주요 뉴스를 한 번에 조회한다. 실패한 항목은 플래그만 세운다."""
    kst_now = to_kst(moment)
    ymd = kst_now.strftime("%Y%m%d")
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    data = BriefingData()
    try:
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            weather_res, air_res, meal_res, news_res, timetable_res = await asyncio.gather(
                _briefing_get_json(session, build_weather_url()),
                _briefing_get_json(session, build_air_quality_url()),
                _briefing_get_json(session, build_meal_url(ymd)),
                # 뉴스는 8초 제한·브라우저 User-Agent 로 따로 요청한다.
                fetch_news_rss(session, NEWS_RSS_URL),
                # 시간표는 kschoolinfo → NEIS 폴백을 자체 세션으로 처리한다.
                fetch_timetable(kst_now, timeout=timeout),
                return_exceptions=True,
            )
    except Exception as exc:
        logger.warning("아침 브리핑 조회 실패: %s", exc)
        return BriefingData(
            weather_failed=True,
            air_failed=True,
            meal_failed=True,
            timetable_failed=True,
            news_failed=True,
        )

    weather_payload = _briefing_ok_payload(weather_res)
    if weather_payload is None:
        logger.warning("아침 브리핑 날씨 조회 실패: %s", weather_res)
        data.weather_failed = True
    else:
        data.weather = parse_weather_payload(weather_payload)
        if data.weather is None:
            data.weather_failed = True

    air_payload = _briefing_ok_payload(air_res)
    if air_payload is None:
        logger.warning("아침 브리핑 미세먼지 조회 실패: %s", air_res)
        data.air_failed = True
    else:
        data.air_quality = parse_air_quality_payload(air_payload)
        if data.air_quality is None:
            data.air_failed = True

    meal_payload = _briefing_ok_payload(meal_res)
    if meal_payload is None:
        logger.warning("아침 브리핑 급식 조회 실패: %s", meal_res)
        data.meal_failed = True
    else:
        data.meal_menu = parse_meal_payload(meal_payload)

    if isinstance(timetable_res, BaseException) or not isinstance(timetable_res, list):
        logger.warning("아침 브리핑 시간표 조회 실패: %s", timetable_res)
        data.timetable_failed = True
    else:
        data.timetable = timetable_res

    if isinstance(news_res, BaseException) or not isinstance(news_res, list):
        logger.warning("아침 브리핑 뉴스 조회 실패: %s", news_res)
        data.news_failed = True
    else:
        data.news = news_res
    return data


def _format_temperature(value: object) -> str:
    num = _coerce_float(value)
    return f"{num:.1f}°C" if num is not None else "-"


def format_weather_text(weather: WeatherInfo) -> str:
    status = weather_code_to_korean(weather.weather_code)
    current_line = (
        f"현재 {_format_temperature(weather.temperature)} · "
        f"체감 {_format_temperature(weather.apparent_temperature)} · {status}"
    )
    prob = _coerce_float(weather.precipitation_probability)
    prob_text = f"{int(round(prob))}%" if prob is not None else "-"
    daily_line = (
        f"최저 {_format_temperature(weather.temp_min)} / "
        f"최고 {_format_temperature(weather.temp_max)} · 강수확률 {prob_text}"
    )
    return f"{current_line}\n{daily_line}"


def format_air_quality_text(air: AirQualityInfo) -> str:
    pm10 = _coerce_float(air.pm10)
    pm2_5 = _coerce_float(air.pm2_5)
    pm10_text = f"{int(round(pm10))} ({pm10_grade(pm10)})" if pm10 is not None else "정보 없음"
    pm2_5_text = (
        f"{int(round(pm2_5))} ({pm2_5_grade(pm2_5)})" if pm2_5 is not None else "정보 없음"
    )
    return f"미세먼지(PM10) {pm10_text} · 초미세먼지(PM2.5) {pm2_5_text}"


def build_briefing_embed(
    data: BriefingData, moment: Optional[datetime] = None
) -> discord.Embed:
    """아침 브리핑 임베드 — 이모지 없는 깔끔한 텍스트 스타일."""
    kst_now = to_kst(moment)
    weekday = KOREAN_WEEKDAYS[kst_now.weekday()]
    title = (
        f"{kst_now.year}년 {kst_now.month:02d}월 {kst_now.day:02d}일 "
        f"({weekday}) 아침 브리핑"
    )
    embed = discord.Embed(title=title, color=COLOR_PLAYING)

    if data.weather_failed or data.weather is None:
        weather_value = BRIEFING_WEATHER_ERROR_MESSAGE
    else:
        weather_value = format_weather_text(data.weather)

    if data.air_failed or data.air_quality is None:
        air_value = BRIEFING_AIR_ERROR_MESSAGE
    else:
        air_value = format_air_quality_text(data.air_quality)

    if data.meal_failed:
        meal_value = BRIEFING_MEAL_ERROR_MESSAGE
    elif data.meal_menu:
        meal_value = format_meal_lines(data.meal_menu)
    else:
        meal_value = BRIEFING_MEAL_EMPTY_MESSAGE

    if data.timetable_failed:
        timetable_value = BRIEFING_TIMETABLE_ERROR_MESSAGE
    elif data.timetable:
        timetable_value = (
            format_timetable_lines(data.timetable) or BRIEFING_TIMETABLE_EMPTY_MESSAGE
        )
    else:
        timetable_value = BRIEFING_TIMETABLE_EMPTY_MESSAGE

    if data.news_failed:
        news_value = BRIEFING_NEWS_ERROR_MESSAGE
    elif data.news:
        news_value = format_news_text(data.news)
        if not news_value:
            news_value = BRIEFING_NEWS_EMPTY_MESSAGE
    else:
        news_value = BRIEFING_NEWS_EMPTY_MESSAGE

    embed.add_field(
        name=f"{WEATHER_CITY_NAME} 날씨",
        value=_clip_embed_value(weather_value),
        inline=False,
    )
    embed.add_field(name="미세먼지", value=_clip_embed_value(air_value), inline=False)
    embed.add_field(name="강원중학교 급식", value=_clip_embed_value(meal_value), inline=False)
    embed.add_field(
        name=f"오늘 시간표 ({SCHOOL_GRADE}학년 {SCHOOL_CLASS}반)",
        value=_clip_embed_value(timetable_value),
        inline=False,
    )
    embed.add_field(name="주요 뉴스", value=_clip_embed_value(news_value), inline=False)
    return embed


# ---------------------------------------------------------------------------
# 급식 (?급식 · /급식) — 강원중학교 오늘의 급식 메뉴만
# ---------------------------------------------------------------------------
# 중1이 좋아할 만한 급식 메뉴 키워드 (이모지 대신 ★ 표시를 붙인다)
FAVORITE_MEAL_KEYWORDS: Tuple[str, ...] = (
    # 고기·튀김·메인
    "돈까스", "돈가스", "치즈까스", "치킨", "닭강정", "탕수육", "깐풍기", "유린기",
    "제육", "불고기", "삼겹", "오겹", "갈비", "떡갈비", "함박", "스테이크",
    "소시지", "소세지", "비엔나", "핫도그", "치즈", "샤브", "한우", "너겟", "텐더",
    "카츠", "타코야키", "타코야끼", "규동", "덮밥", "폭립", "보쌈", "훈제오리",
    # 면·분식·패스트푸드
    "떡볶이", "라볶이", "짜장", "짬뽕", "우동", "볶음우동", "스파게티", "파스타",
    "라면", "피자", "햄버거", "버거", "샌드위치", "토스트", "브리또", "만두",
    "군만두", "물만두", "튀김", "김말이", "감자튀김", "포테이토", "웨지", "핫바",
    "어묵바", "볶음밥", "오므라이스", "카레",
    # 디저트·단 음료 (맛있는 우유는 포함, 흰우유 같은 일반 우유는 제외 키워드로 막는다)
    "맛탕", "케이크", "케익", "초코", "브라우니", "쿠키", "마카롱", "와플", "크로플",
    "도넛", "츄러스", "푸딩", "젤리", "아이스크림", "빙수", "요거트", "요구르트",
    "에이드", "스무디", "주스", "딸기우유", "바나나우유", "커피우유", "맛우유",
)
FAVORITE_MEAL_EXCLUDE_KEYWORDS: Tuple[str, ...] = (
    "김치", "깍두기", "석박지", "무침", "나물", "흰우유", "두유",
)


def is_favorite_meal_item(item: str) -> bool:
    """급식 메뉴 한 줄이 중1이 좋아할 만한 메뉴인지 판단한다.

    김치·깍두기·무침·나물 같은 반찬과 흰우유는 키워드가 겹쳐도(예: 보쌈김치)
    제외한다. '밥'은 제외 목록에 넣지 않아 볶음밥·덮밥은 그대로 좋아하는 메뉴로 잡는다.
    """
    text = re.sub(r"\s+", "", item or "")
    if not text:
        return False
    if any(word in text for word in FAVORITE_MEAL_EXCLUDE_KEYWORDS):
        return False
    return any(word in text for word in FAVORITE_MEAL_KEYWORDS)


def highlight_favorite_meal_item(item: str) -> str:
    """좋아할 만한 급식 메뉴면 ★ 표시를 붙인 굵은 글씨로 돌려준다."""
    cleaned = (item or "").strip()
    if not cleaned:
        return cleaned
    if is_favorite_meal_item(cleaned):
        return f"★ **{cleaned}**"
    return cleaned


def format_meal_lines(menu: Optional[Iterable[str]]) -> str:
    """급식 메뉴 목록을 줄바꿈 텍스트로 만든다. 좋아할 메뉴에는 ★ 표시를 붙인다.

    `?급식`과 `?브리핑`의 급식 필드가 함께 쓰는 포맷터다.
    """
    if not menu:
        return ""
    return "\n".join(
        highlight_favorite_meal_item(item)
        for item in menu
        if (item or "").strip()
    )


class MealError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 급식 조회 오류."""


def _neis_result_code(payload: object) -> Optional[str]:
    """NEIS 응답의 RESULT 코드(최상위 또는 head 안)를 대문자로 꺼낸다."""
    if not isinstance(payload, dict):
        return None
    top_result = payload.get("RESULT")
    if isinstance(top_result, dict) and top_result.get("CODE"):
        return str(top_result.get("CODE")).strip().upper()
    sections = payload.get("mealServiceDietInfo")
    if isinstance(sections, list):
        for section in sections:
            head = section.get("head") if isinstance(section, dict) else None
            if not isinstance(head, list):
                continue
            for item in head:
                if not isinstance(item, dict):
                    continue
                result = item.get("RESULT")
                if isinstance(result, dict) and result.get("CODE"):
                    return str(result.get("CODE")).strip().upper()
    return None


async def fetch_neis_meal(
    moment: Optional[datetime] = None, *, timeout: float = BRIEFING_TIMEOUT_SECONDS
) -> Optional[List[str]]:
    """오늘(KST) 강원중학교 급식 메뉴만 NEIS API에서 가져온다.

    급식이 없으면(INFO-200·빈 응답) None, 요청·응답이 실패하면 MealError를 던진다.
    """
    ymd = to_kst(moment).strftime("%Y%m%d")
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            status, payload = await _briefing_get_json(session, build_meal_url(ymd))
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.warning("급식 조회 시간 초과: %s", exc)
        raise MealError(MEAL_ERROR_MESSAGE) from exc
    except aiohttp.ClientError as exc:
        logger.warning("급식 조회 요청 실패: %s", exc)
        raise MealError(MEAL_ERROR_MESSAGE) from exc
    except Exception as exc:
        logger.warning("급식 조회 중 오류: %s", exc)
        raise MealError(MEAL_ERROR_MESSAGE) from exc

    if status != 200 or payload is None:
        logger.warning("급식 조회 실패: HTTP %s payload=%r", status, payload)
        raise MealError(MEAL_ERROR_MESSAGE)

    code = _neis_result_code(payload)
    if code is not None and code not in ("INFO-000", "INFO-200"):
        logger.warning("급식 조회 실패: NEIS %s", code)
        raise MealError(MEAL_ERROR_MESSAGE)

    return parse_meal_payload(payload)


def build_meal_embed(
    menu: Optional[List[str]],
    moment: Optional[datetime] = None,
    *,
    failed: bool = False,
) -> discord.Embed:
    """급식 메뉴 임베드 — 이모지 없는 깔끔한 텍스트 스타일. 급식 메뉴만 담는다."""
    kst_now = to_kst(moment)
    weekday = KOREAN_WEEKDAYS[kst_now.weekday()]
    title = (
        f"{kst_now.year}년 {kst_now.month:02d}월 {kst_now.day:02d}일 "
        f"({weekday}) {SCHOOL_NAME} 급식"
    )
    if failed:
        description = MEAL_ERROR_MESSAGE
    else:
        description = format_meal_lines(menu) or MEAL_EMPTY_MESSAGE
    return discord.Embed(
        title=title,
        description=_clip_embed_value(description, 4096),
        color=COLOR_PLAYING,
    )


# ---------------------------------------------------------------------------
# 시간표 (?시간표 · /시간표) — 강원중학교 오늘·어제·내일 시간표
# ---------------------------------------------------------------------------
# kschoolinfo(1순위) → NEIS(대체) 순서로 조회한다. 둘 다 키 없이 동작하지만
# NEIS 는 키가 없으면 한 번에 5교시까지만 돌려주므로 kschoolinfo 를 먼저 쓴다.
HOLIDAY_SUBJECT_SUFFIXES: Tuple[str, ...] = ("휴업일", "휴무일", "휴일")
HOLIDAY_SUBJECT_WORDS: Tuple[str, ...] = ("방학", "개교기념일", "재량휴업", "공휴일")


class TimetableError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 시간표 조회 오류."""


def _is_placeholder_subject(subject: str) -> bool:
    """토요휴업일·방학·공휴일처럼 수업이 없는 날 표시만 담긴 과목인지 판단한다."""
    text = re.sub(r"\s+", "", subject or "")
    if not text:
        return True
    if text.endswith(HOLIDAY_SUBJECT_SUFFIXES):
        return True
    return any(word in text for word in HOLIDAY_SUBJECT_WORDS)


def build_timetable_url(
    date_str: str,
    office_code: Optional[str] = None,
    school_code: Optional[str] = None,
    grade: Optional[str] = None,
    class_nm: Optional[str] = None,
) -> str:
    """kschoolinfo 시간표 API(1순위) URL을 만든다. date_str 은 YYYYMMDD."""
    query = urllib.parse.urlencode(
        {
            "eduCode": office_code if office_code is not None else NEIS_OFFICE_CODE,
            "schoolCode": school_code if school_code is not None else NEIS_SCHOOL_CODE,
            "grade": grade if grade is not None else SCHOOL_GRADE,
            "class": class_nm if class_nm is not None else SCHOOL_CLASS,
            "date": date_str,
        }
    )
    return f"{KSCHOOLINFO_TIMETABLE_URL}?{query}"


def build_neis_timetable_url(
    date_str: str,
    office_code: Optional[str] = None,
    school_code: Optional[str] = None,
    grade: Optional[str] = None,
    class_nm: Optional[str] = None,
    api_key: Optional[str] = None,
) -> str:
    """NEIS 시간표 API(대체) URL을 만든다. NEIS_API_KEY 가 있으면 KEY 로 붙인다."""
    params = {
        "Type": "json",
        "pIndex": "1",
        "pSize": "20",
        "ATPT_OFCDC_SC_CODE": office_code if office_code is not None else NEIS_OFFICE_CODE,
        "SD_SCHUL_CODE": school_code if school_code is not None else NEIS_SCHOOL_CODE,
        "AY": date_str[:4],
        "ALL_TI_YMD": date_str,
        "GRADE": grade if grade is not None else SCHOOL_GRADE,
        "CLASS_NM": class_nm if class_nm is not None else SCHOOL_CLASS,
    }
    key = NEIS_API_KEY if api_key is None else api_key
    if key:
        params["KEY"] = key
    return f"{NEIS_TIMETABLE_URL}?{urllib.parse.urlencode(params)}"


def parse_kschoolinfo_timetable(payload: object) -> List[Tuple[int, str]]:
    """kschoolinfo 응답에서 (교시, 과목) 목록을 교시 순으로 뽑는다."""
    if not isinstance(payload, dict) or not payload.get("ok"):
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        return []
    entries: List[Tuple[int, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        subject_raw = row.get("subject")
        subject = str(subject_raw).strip() if subject_raw is not None else ""
        if not subject or _is_placeholder_subject(subject):
            continue
        try:
            period = int(row.get("period"))
        except (TypeError, ValueError):
            continue
        entries.append((period, subject))
    entries.sort(key=lambda item: (item[0], item[1]))
    return entries


def _neis_timetable_result_code(payload: object) -> Optional[str]:
    """NEIS 시간표 응답의 RESULT 코드(최상위 또는 head 안)를 대문자로 꺼낸다."""
    if not isinstance(payload, dict):
        return None
    top_result = payload.get("RESULT")
    if isinstance(top_result, dict) and top_result.get("CODE"):
        return str(top_result.get("CODE")).strip().upper()
    sections = payload.get("misTimetable")
    if isinstance(sections, list):
        for section in sections:
            head = section.get("head") if isinstance(section, dict) else None
            if not isinstance(head, list):
                continue
            for item in head:
                if not isinstance(item, dict):
                    continue
                result = item.get("RESULT")
                if isinstance(result, dict) and result.get("CODE"):
                    return str(result.get("CODE")).strip().upper()
    return None


def parse_neis_timetable(payload: object) -> List[Tuple[int, str]]:
    """NEIS misTimetable 응답에서 (교시, 과목) 목록을 교시 순으로 뽑는다."""
    if not isinstance(payload, dict):
        return []
    sections = payload.get("misTimetable")
    if not isinstance(sections, list):
        return []
    entries: List[Tuple[int, str]] = []
    for section in sections:
        rows = section.get("row") if isinstance(section, dict) else None
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            subject_raw = row.get("ITRT_CNTNT")
            subject = str(subject_raw).strip() if subject_raw is not None else ""
            if not subject or _is_placeholder_subject(subject):
                continue
            period_raw = row.get("PERIO", row.get("PERIOD"))
            try:
                period = int(str(period_raw).strip())
            except (TypeError, ValueError):
                continue
            entries.append((period, subject))
    entries.sort(key=lambda item: (item[0], item[1]))
    return entries


def format_timetable_lines(entries: Optional[Iterable[object]]) -> str:
    """시간표 (교시, 과목[, 교실]) 목록을 `1교시 수학` 형태의 줄바꿈 텍스트로 만든다."""
    if not entries:
        return ""
    lines: List[str] = []
    for entry in entries:
        classroom = None
        if isinstance(entry, dict):
            period = entry.get("period")
            subject = entry.get("subject")
            classroom = entry.get("classroom")
        else:
            try:
                period = entry[0]
                subject = entry[1]
                classroom = entry[2] if len(entry) > 2 else None
            except (TypeError, IndexError, KeyError):
                continue
        subject_text = str(subject).strip() if subject is not None else ""
        period_text = str(period).strip() if period is not None else ""
        if not subject_text or not period_text:
            continue
        line = f"{period_text}교시 {subject_text}"
        classroom_text = str(classroom).strip() if classroom else ""
        if classroom_text:
            line += f" ({classroom_text})"
        lines.append(line)
    return "\n".join(lines)


def parse_timetable_day_offset(option: Optional[str]) -> int:
    """`?시간표` 옵션에서 날짜 오프셋을 정한다. (내일=+1, 어제=-1, 오늘·빈 값=0)

    `내일`과 `어제`가 섞여 들어오면 기존 규칙대로 `내일`을 먼저 본다.
    """
    text = (option or "").strip()
    if "내일" in text:
        return 1
    if "어제" in text:
        return -1
    return 0


async def fetch_timetable(
    moment: Optional[datetime] = None, *, timeout: float = TIMETABLE_TIMEOUT_SECONDS
) -> List[Tuple[int, str]]:
    """오늘(KST) 강원중학교 시간표를 kschoolinfo → NEIS 순서로 가져온다.

    주말·방학·휴교일처럼 등록된 시간표가 없으면 빈 목록을 돌려주고,
    두 곳 모두 실패하면 TimetableError를 던진다.
    """
    date_str = to_kst(moment).strftime("%Y%m%d")
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    primary_failed: object = None
    try:
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            status, payload = await _briefing_get_json(session, build_timetable_url(date_str))
        if status == 200 and isinstance(payload, dict) and payload.get("ok"):
            return parse_kschoolinfo_timetable(payload)
        primary_failed = f"HTTP {status}"
    except Exception as exc:  # 시간 초과·연결 오류 등
        primary_failed = exc

    logger.warning("시간표 1차 조회(kschoolinfo) 실패: %s — NEIS로 대체", primary_failed)
    try:
        async with aiohttp.ClientSession(timeout=timeout_cfg) as session:
            status, payload = await _briefing_get_json(
                session, build_neis_timetable_url(date_str)
            )
        if status != 200 or not isinstance(payload, dict):
            raise ValueError(f"HTTP {status}")
        code = _neis_timetable_result_code(payload)
        if code is not None and code not in ("INFO-000", "INFO-200"):
            raise ValueError(f"NEIS {code}")
        return parse_neis_timetable(payload)
    except Exception as exc:
        logger.warning("시간표 2차 조회(NEIS) 실패: %s", exc)
        raise TimetableError(TIMETABLE_ERROR_MESSAGE) from exc


def build_timetable_embed(
    entries: Optional[Iterable[object]],
    moment: Optional[datetime] = None,
    *,
    failed: bool = False,
) -> discord.Embed:
    """시간표 임베드 — 이모지 없는 깔끔한 텍스트 스타일. 시간표만 담는다."""
    kst_now = to_kst(moment)
    weekday = KOREAN_WEEKDAYS[kst_now.weekday()]
    title = (
        f"{kst_now.year}년 {kst_now.month:02d}월 {kst_now.day:02d}일 "
        f"({weekday}) {SCHOOL_NAME} {SCHOOL_GRADE}학년 {SCHOOL_CLASS}반 시간표"
    )
    if failed:
        description = TIMETABLE_ERROR_MESSAGE
    else:
        description = format_timetable_lines(entries) or TIMETABLE_EMPTY_MESSAGE
    return discord.Embed(
        title=title,
        description=_clip_embed_value(description, 4096),
        color=COLOR_PLAYING,
    )


def read_briefing_config(path: Optional[str] = None) -> Dict[str, object]:
    """`.briefing_config.json` 을 읽는다. 없거나 깨져 있으면 빈 설정으로 시작한다."""
    target = path or BRIEFING_CONFIG_PATH
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["guilds"] = data.get("guilds") if isinstance(data.get("guilds"), dict) else {}
    data["last_sent"] = data.get("last_sent") if isinstance(data.get("last_sent"), dict) else {}
    return data


def write_briefing_config(
    config: Dict[str, object], path: Optional[str] = None
) -> bool:
    """`.briefing_config.json` 에 서버별 브리핑 채널과 마지막 발송 날짜를 원자적으로 저장한다."""
    target = path or BRIEFING_CONFIG_PATH
    guilds = config.get("guilds") if isinstance(config, dict) else None
    last_sent = config.get("last_sent") if isinstance(config, dict) else None
    payload = {
        "guilds": guilds if isinstance(guilds, dict) else {},
        "last_sent": last_sent if isinstance(last_sent, dict) else {},
    }
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def _coerce_briefing_hour(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return default
    return hour if 0 <= hour <= 23 else default


def _coerce_briefing_minute(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        minute = int(value)
    except (TypeError, ValueError):
        return default
    return minute if 0 <= minute <= 59 else default


def configured_briefing_targets(
    config: Dict[str, object], env_channel_id: Optional[str] = None
) -> List[Tuple[int, int, int]]:
    """`.env` 기본 채널과 서버별 설정 채널을 `(channel_id, hour, minute)` 목록으로 중복 없이 모은다.

    `hour`/`minute` 이 없는 예전 설정 항목은 기본 시각(BRIEFING_HOUR:BRIEFING_MINUTE)으로 본다.
    같은 채널이 여러 항목에 있으면 먼저 나온 설정을 쓴다.
    """
    targets: List[Tuple[int, int, int]] = []
    seen: Set[int] = set()

    def add(value: object, hour: object = None, minute: object = None) -> None:
        try:
            channel_id = int(str(value).strip())
        except (TypeError, ValueError):
            return
        if channel_id <= 0 or channel_id in seen:
            return
        resolved_hour = _coerce_briefing_hour(hour, BRIEFING_HOUR)
        resolved_minute = _coerce_briefing_minute(minute, BRIEFING_MINUTE)
        seen.add(channel_id)
        targets.append((channel_id, resolved_hour, resolved_minute))

    raw_env = BRIEFING_CHANNEL_ID if env_channel_id is None else env_channel_id
    add(raw_env, BRIEFING_HOUR, BRIEFING_MINUTE)
    guilds = config.get("guilds") if isinstance(config, dict) else None
    if isinstance(guilds, dict):
        for entry in guilds.values():
            if isinstance(entry, dict):
                add(entry.get("channel_id"), entry.get("hour"), entry.get("minute"))
            else:
                add(entry, BRIEFING_HOUR, BRIEFING_MINUTE)
    return targets


def configured_briefing_channel_ids(
    config: Dict[str, object], env_channel_id: Optional[str] = None
) -> List[int]:
    """`.env` 의 BRIEFING_CHANNEL_ID 와 서버별 설정 채널을 중복 없이 모은다."""
    return [
        channel_id
        for channel_id, _, _ in configured_briefing_targets(config, env_channel_id)
    ]


class RepeatMode(enum.Enum):
    OFF = "off"
    ONE = "one"
    ALL = "all"

    @property
    def label(self) -> str:
        return {
            RepeatMode.OFF: "꺼짐",
            RepeatMode.ONE: "한 곡 🔂",
            RepeatMode.ALL: "전체 🔁",
        }[self]

    def next_mode(self) -> "RepeatMode":
        order = [RepeatMode.OFF, RepeatMode.ONE, RepeatMode.ALL]
        return order[(order.index(self) + 1) % len(order)]

    @classmethod
    def parse(cls, value: Optional[str]) -> Optional["RepeatMode"]:
        if value is None:
            return None
        key = value.strip().lower().replace(" ", "")
        mapping = {
            "off": cls.OFF,
            "꺼짐": cls.OFF,
            "없음": cls.OFF,
            "none": cls.OFF,
            "0": cls.OFF,
            "one": cls.ONE,
            "한곡": cls.ONE,
            "single": cls.ONE,
            "1": cls.ONE,
            "all": cls.ALL,
            "전체": cls.ALL,
            "queue": cls.ALL,
            "2": cls.ALL,
        }
        return mapping.get(key)


@dataclass
class Track:
    title: str
    stream_url: str
    webpage_url: str
    duration: Optional[float]
    requester: discord.abc.User
    uploader: Optional[str] = None
    thumbnail: Optional[str] = None
    is_live: bool = False
    http_headers: Dict[str, str] = field(default_factory=dict)
    local_path: Optional[str] = None
    retried_download: bool = False
    # 파이프 재생에 쓴 youtube player_client (None = yt-dlp 기본, "android" = 1회 폴백 시도)
    pipe_player_client: Optional[str] = None
    # 직통 URL 을 뽑아 준 youtube player_client (타이밍 로그·기억용)
    stream_player_client: Optional[str] = None
    # 직통 스트림 URL 을 인메모리 캐시에서 꺼냈는지 (0프레임 실패 시 캐시를 버리고 재추출)
    stream_from_cache: bool = False
    # 캐시된 URL 이 시작에 실패해 캐시를 버리고 새로 추출한 적이 있는지 (1회만 재시도)
    cache_refresh_attempted: bool = False
    # 직통 스트림 시작(선버퍼 0프레임, 예: 403)에 실패한 player_client 목록 (재시도에서 건너뛴다)
    direct_failed_clients: List[Optional[str]] = field(default_factory=list)
    # 직통 스트림 시작 실패 후 다른 클라이언트로 재시도한 횟수
    direct_retry_count: int = 0
    # 직통 스트림 재생을 이미 시도해 실패했는지 (True 면 파이프 경로로 바로 간다)
    direct_attempted: bool = False
    # 검색 결과처럼 extract_flat으로 받은 트랙: 스트림 URL을 미리 풀지 않고
    # 파이프 yt-dlp가 재생하면서 포맷을 한 번만 해석한다.
    deferred_to_pipe: bool = False

    @property
    def duration_text(self) -> str:
        if self.is_live:
            return "🔴 LIVE"
        return format_duration(self.duration)

    @property
    def link_text(self) -> str:
        name = safe_title(self.title)
        if self.webpage_url:
            return f"[{name}]({self.webpage_url})"
        return name

    @property
    def needs_stream_resolution(self) -> bool:
        """플레이리스트에서 지연 추출해 아직 오디오 스트림 URL이 비어 있는 트랙인지."""
        if self.local_path:
            return False
        if self.deferred_to_pipe:
            # 검색 결과는 파이프 yt-dlp가 재생하면서 포맷을 한 번만 푼다
            return False
        return not (self.stream_url or "").strip()


@dataclass
class CrossfadeSession:
    """한 곡 재생 동안의 크로스페이드 감시·준비 상태 (Bot UI 14.4 · 15.1).

    watchdog(`_crossfade_watch_loop`)가 남은 시간을 확인해 끝나기 `max(crossfade + 6, 10)`초 전에
    다음 곡 소스를 백그라운드로 준비하고(prefetch), 끝나기 `crossfade`초 전에
    `CrossfadeAudioSource` 를 현재 PCMVolumeTransformer.original 에 끼워 넣는다.
    Bot UI 15.1 부터는 프리페치 단계별 타이밍(resolve_ms · prebuffer_ms · total_ms)을 기록한다.
    """

    guild_id: int
    outgoing_track: "Track"
    outgoing_token: int
    outgoing_raw: Optional[discord.AudioSource]
    token_holder: List[int]
    loop: asyncio.AbstractEventLoop
    guild: Any = None
    candidate_track: Optional["Track"] = None
    from_queue: bool = False
    repeat_copy: bool = False
    popped: bool = False
    append_outgoing_on_handoff: bool = False
    prepared_source: Optional[discord.AudioSource] = None
    incoming_raw: Optional[discord.AudioSource] = None
    prepared_ready: bool = False
    prefetch_started: bool = False
    prefetch_failed: bool = False
    prefetch_task: Optional[asyncio.Task] = None
    prefetch_started_at: Optional[float] = None
    prefetch_remaining_at_start: Optional[float] = None
    prefetch_resolve_ms: float = 0.0
    prefetch_prebuffer_ms: float = 0.0
    prefetch_total_ms: float = 0.0
    prefetch_source_kind: str = ""
    prefetch_ready_at: Optional[float] = None
    fade_wait_logged: bool = False
    cancelled: bool = False
    fade_started: bool = False
    fade_source: Optional["CrossfadeAudioSource"] = None
    handoff_done: bool = False
    finished: bool = False
    task: Optional[asyncio.Task] = None


@dataclass
class GuildState:
    """서버(길드)마다 독립적으로 유지되는 재생 상태."""

    guild_id: int
    queue: Deque[Track] = field(default_factory=deque)
    current: Optional[Track] = None
    current_source: Optional[discord.AudioSource] = None
    repeat: RepeatMode = RepeatMode.OFF
    text_channel: Optional[discord.abc.Messageable] = None
    player_message: Optional[discord.Message] = None
    player_view: Optional[discord.ui.View] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    token: int = 0              # 오래된 '재생 종료' 콜백을 무시하기 위한 번호표
    skip_requested: bool = False
    volume: float = 1.0         # 서버별 볼륨 (0.0 ~ 1.0, 기본 100%)
    current_started_at: Optional[float] = None   # 현재 곡 재생 시작 시각 (time.monotonic)
    # Bot UI 17.4: 실제 내보낸 PCM 프레임 기준 재생 시계 (가사·진행률 드리프트 0)
    playback_clock: Optional["PlaybackClock"] = None
    # Bot UI 14.4: 크로스페이드 — 현재 곡의 가공 전 원본 소스·토큰 상자·감시 세션
    current_raw_source: Optional[discord.AudioSource] = None
    token_holder: Optional[List[int]] = None
    crossfade_session: Optional["CrossfadeSession"] = None
    last_player_edit_at: float = 0.0             # 마지막 플레이어 메시지 수정 시각 (time.monotonic)
    player_edit_task: Optional[asyncio.Task] = None
    player_edit_pending: bool = False
    player_edit_create_if_missing: bool = False
    player_edit_interaction: Optional[discord.Interaction] = None
    player_edit_view: Optional[discord.ui.View] = None
    player_edit_due_at: float = 0.0
    player_edit_requested_at: float = 0.0
    player_edit_inflight: bool = False
    player_edit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Bot UI 16.4: 대기열 #1 즉시 프리페치 — 같은 Track 객체엔 중복 태스크를 만들지 않고 #1 이 바뀌면 취소한다
    queue_head_prefetch_track: Optional["Track"] = None
    queue_head_prefetch_task: Optional[asyncio.Task] = None


# ---------------------------------------------------------------------------
# 봇 주인 전용 업데이트 (?업데이트) — fetch 진행률 바 + fast-forward 적용 + 재시작
# ---------------------------------------------------------------------------
UPDATE_OWNER_ONLY_MESSAGE = "봇 주인만 사용할 수 있는 명령어예요."
UPDATE_ALREADY_LATEST_MESSAGE = "이미 최신 버전이에요."

# 봇 주인 전용 재시작 (?재시작) — git pull 없이 봇만 재시작 (?업데이트 와 같은 권한)
RESTART_ANNOUNCE_MESSAGE = "🔄 봇을 재시작할게요."
RESTART_FAILED_MESSAGE = (
    "❌ 봇을 재시작하지 못했어요. 터미널에서 봇을 다시 켜 주세요. ({detail})"
)

# 음성 채널 입장 (?입장) — 봇을 호출자가 있는 음성 채널로 부른다
JOIN_NO_VOICE_MESSAGE = "먼저 음성 채널에 들어가 주세요."
JOIN_ALREADY_MESSAGE = "이미 같은 음성 채널에 있어요."
JOIN_SUCCESS_MESSAGE = "🔊 **{channel}** 채널에 입장했어요."

# 진행률 구간 (fetch 0~85%):
#   Enumerating 0~5% → Counting 5~15% → Compressing 15~30%
#   → Receiving 30~75% → Resolving 75~85%
#   → merge --ff-only 85~95% → 재시작 준비 95~100% → 완료 100%
UPDATE_PROGRESS_START = 0
UPDATE_PROGRESS_ENUMERATING_FROM = 0
UPDATE_PROGRESS_ENUMERATING_TO = 5
UPDATE_PROGRESS_COUNTING_FROM = 5
UPDATE_PROGRESS_COUNTING_TO = 15
UPDATE_PROGRESS_COMPRESSING_FROM = 15
UPDATE_PROGRESS_COMPRESSING_TO = 30
UPDATE_PROGRESS_RECEIVING_FROM = 30
UPDATE_PROGRESS_RECEIVING_TO = 75
UPDATE_PROGRESS_RESOLVING_FROM = 75
UPDATE_PROGRESS_RESOLVING_TO = 85
UPDATE_PROGRESS_MERGING = 85
UPDATE_PROGRESS_RESTARTING = 95
UPDATE_PROGRESS_DONE = 100
# 디스코드 rate limit(429)을 피하려고 진행률 메시지 수정은 이 간격·증가폭 이상일 때만 한다.
UPDATE_PROGRESS_MIN_INTERVAL_SECONDS = 0.5
UPDATE_PROGRESS_MIN_DELTA = 5

GIT_PROGRESS_PHASE_LABELS = {
    "enumerating": "목록 확인 중",
    "counting": "객체 확인 중",
    "compressing": "압축 중",
    "receiving": "다운로드 중",
    "resolving": "적용 준비 중",
}

# git fetch --progress stderr 단계별 구간 (전체 업데이트 0~85% 안에서 이어 붙인다)
GIT_PROGRESS_PHASE_RANGES = {
    "enumerating": (UPDATE_PROGRESS_ENUMERATING_FROM, UPDATE_PROGRESS_ENUMERATING_TO),
    "counting": (UPDATE_PROGRESS_COUNTING_FROM, UPDATE_PROGRESS_COUNTING_TO),
    "compressing": (UPDATE_PROGRESS_COMPRESSING_FROM, UPDATE_PROGRESS_COMPRESSING_TO),
    "receiving": (UPDATE_PROGRESS_RECEIVING_FROM, UPDATE_PROGRESS_RECEIVING_TO),
    "resolving": (UPDATE_PROGRESS_RESOLVING_FROM, UPDATE_PROGRESS_RESOLVING_TO),
}

_GIT_ENUMERATING_OBJECTS_RE = re.compile(r"Enumerating objects:\s*(?:(\d+)%)?")
_GIT_COUNTING_OBJECTS_RE = re.compile(r"Counting objects:\s*(\d+)%")
_GIT_COMPRESSING_OBJECTS_RE = re.compile(r"Compressing objects:\s*(\d+)%")
_GIT_RECEIVING_OBJECTS_RE = re.compile(r"Receiving objects:\s*(\d+)%")
_GIT_RESOLVING_DELTAS_RE = re.compile(r"Resolving deltas:\s*(\d+)%")


# ---------------------------------------------------------------------------
# ?업데이트 허용 사용자 (?업데이트허용 · ?업데이트해제 · ?업데이트금지)
# ---------------------------------------------------------------------------
UPDATE_ALLOWED_USERS_FILE_PATH = os.path.join(BASE_DIR, ".update_allowed_users.json")

# `?업데이트 허용 @유저` · `?업데이트 해제 @유저` · `?업데이트 금지 @유저` 처럼
# `?업데이트` 뒤에 붙여 쓸 수 있는 하위 명령 단어
UPDATE_ALLOW_SUBCOMMANDS = {"허용", "추가", "allow", "add"}
UPDATE_REVOKE_SUBCOMMANDS = {"해제", "금지", "제거", "삭제", "revoke", "deny", "remove"}
# `?업데이트 허용 보기` · `?상태 허용 목록` · `?상태허용 list` 처럼 목록 보기를 뜻하는 말
UPDATE_LIST_SUBCOMMANDS = {"보기", "목록", "list", "view", "확인"}
UPDATE_TARGET_MENTION_RE = re.compile(r"^<@!?(\d+)>")
UPDATE_TARGET_ID_RE = re.compile(r"^\d{1,25}$")

UPDATE_ALLOWED_LIST_TITLE = "?업데이트·?상태·?배터리 허용 사용자"
UPDATE_ALLOWED_SHARED_COMMANDS_LINE = (
    "- 함께 허용되는 명령: ?업데이트 · ?재시작 · ?상태 · ?배터리"
)
UPDATE_ALLOWED_ADDED_MESSAGE = "✅ {mention} 님을 ?업데이트 허용 목록에 추가했어요."
UPDATE_ALLOWED_ALREADY_MESSAGE = "ℹ️ {mention} 님은 이미 허용 목록에 있어요."
UPDATE_ALLOWED_OWNER_ALREADY_MESSAGE = "봇 주인은 이미 ?업데이트 를 쓸 수 있어요."
UPDATE_ALLOWED_BOT_MESSAGE = "봇 계정은 허용 목록에 넣을 수 없어요."
UPDATE_ALLOWED_REMOVED_MESSAGE = "✅ {mention} 님을 ?업데이트 허용 목록에서 뺐어요."
UPDATE_ALLOWED_NOT_IN_LIST_MESSAGE = "ℹ️ {mention} 님은 허용 목록에 없어요."
UPDATE_ALLOWED_OWNER_CANNOT_REMOVE_MESSAGE = "봇 주인은 해제할 수 없어요."
UPDATE_ALLOWED_ENV_ONLY_MESSAGE = (
    "ℹ️ {mention} 님은 .env 의 UPDATE_ALLOWED_IDS 에 있어서 명령어로는 뺄 수 없어요."
)
UPDATE_ALLOWED_USAGE_ALLOW_MESSAGE = (
    "사용자를 찾지 못했어요. 예: `?업데이트허용 @멘션` 또는 `?업데이트허용 123456789012345678`"
)
UPDATE_ALLOWED_USAGE_REVOKE_MESSAGE = (
    "해제할 사용자를 @멘션 또는 ID로 붙여 주세요. "
    "예: `?업데이트해제 @멘션` · `?업데이트금지 @멘션`"
)
UPDATE_ALLOWED_USAGE_UPDATE_MESSAGE = (
    "`?업데이트` 는 인자 없이 실행해요. 허용 관리는 "
    "`?업데이트허용 @멘션` · `?업데이트금지 @멘션` 을 써 주세요."
)
UPDATE_ALLOWED_SAVE_ERROR_MESSAGE = "❌ 허용 목록을 저장하지 못했어요."


def load_update_allowed_ids(path: Optional[str] = None) -> Set[int]:
    """`.update_allowed_users.json` 에서 ?업데이트 허용 사용자 ID를 읽는다.

    저장 구조: {"allowed_user_ids": [123, ...]} — 배열만 있거나 예전 키
    ("users"·"ids")가 남아 있어도 읽어 준다. 없거나 깨져 있으면 빈 집합.
    """
    target = path or UPDATE_ALLOWED_USERS_FILE_PATH
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return set()
    raw_ids = data
    if isinstance(data, dict):
        raw_ids = data.get("allowed_user_ids", data.get("users", data.get("ids", [])))
    if not isinstance(raw_ids, (list, tuple, set)):
        return set()
    allowed: Set[int] = set()
    for item in raw_ids:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            if item > 0:
                allowed.add(item)
            continue
        text = str(item or "").strip()
        if text.isdigit() and int(text) > 0:
            allowed.add(int(text))
    return allowed


def save_update_allowed_ids(ids, path: Optional[str] = None) -> bool:
    """?업데이트 허용 사용자 ID들을 `.update_allowed_users.json` 에 원자적으로 저장한다."""
    target = path or UPDATE_ALLOWED_USERS_FILE_PATH
    cleaned: List[int] = []
    for item in ids or []:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            if item > 0:
                cleaned.append(item)
            continue
        text = str(item or "").strip()
        if text.isdigit() and int(text) > 0:
            cleaned.append(int(text))
    payload = {"allowed_user_ids": sorted(set(cleaned))}
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def parse_update_allowed_ids_env(environ=None) -> Set[int]:
    """환경변수 UPDATE_ALLOWED_IDS(쉼표 구분)에서 허용 사용자 ID를 읽는다."""
    env = os.environ if environ is None else environ
    raw = env.get("UPDATE_ALLOWED_IDS") or ""
    allowed: Set[int] = set()
    for chunk in str(raw).split(","):
        text = chunk.strip()
        if not text:
            continue
        mention = UPDATE_TARGET_MENTION_RE.match(text)
        if mention:
            allowed.add(int(mention.group(1)))
            continue
        if text.isdigit() and int(text) > 0:
            allowed.add(int(text))
    return allowed


def parse_target_user_id(raw: Optional[str]) -> Optional[int]:
    """`<@123>`, `<@!123>`, 또는 숫자 ID `123` 에서 디스코드 사용자 ID를 뽑는다."""
    text = (raw or "").strip()
    if not text:
        return None
    mention = UPDATE_TARGET_MENTION_RE.match(text)
    if mention:
        return int(mention.group(1))
    if UPDATE_TARGET_ID_RE.match(text):
        value = int(text)
        return value if value > 0 else None
    return None


def resolve_update_target_user_id(ctx, raw: Optional[str] = None) -> Optional[int]:
    """멘션 문자열·숫자 ID·ctx.message.mentions 를 모두 살펴 대상 사용자 ID를 찾는다."""
    text = (raw or "").strip()
    parsed = parse_target_user_id(text)
    if parsed is not None:
        return parsed
    if not text:
        return None
    mentions = getattr(getattr(ctx, "message", None), "mentions", None) or []
    if mentions:
        first_token = text.split(None, 1)[0]
        for user in mentions:
            user_id = getattr(user, "id", None)
            if user_id is None:
                continue
            if first_token in (f"<@{user_id}>", f"<@!{user_id}>"):
                return int(user_id)
        if first_token.startswith("@") or first_token.startswith("<@"):
            first_id = getattr(mentions[0], "id", None)
            return int(first_id) if first_id is not None else None
    return None


def format_update_allowed_list(
    owner_id: Optional[int], allowed_ids: Iterable[int], env_ids: Iterable[int] = ()
) -> str:
    """`?업데이트허용` 목록 응답을 만든다 (봇 주인 + 추가된 사용자 + 환경변수)."""
    allowed = sorted({int(i) for i in allowed_ids if i})
    env_allowed = sorted({int(i) for i in env_ids if i})
    owner_line = f"<@{owner_id}>" if owner_id else "봇 토큰 계정 주인"
    extra = [f"<@{uid}>" for uid in allowed if uid != owner_id]
    extra_line = ", ".join(extra) if extra else "없음"
    lines = [
        UPDATE_ALLOWED_LIST_TITLE,
        UPDATE_ALLOWED_SHARED_COMMANDS_LINE,
        f"- 봇 주인: {owner_line}",
        f"- 추가 허용: {extra_line}",
    ]
    env_extra = [f"<@{uid}>" for uid in env_allowed if uid != owner_id and uid not in allowed]
    if env_extra:
        lines.append(f"- 환경변수 UPDATE_ALLOWED_IDS: {', '.join(env_extra)}")
    return "\n".join(lines)


def format_progress_bar(percent: int, width: int = 8) -> str:
    """0~100 진행률을 `[███░░░░░] 40%` 같은 이모지 없는 텍스트 바로 만든다."""
    try:
        value = int(percent)
    except (TypeError, ValueError):
        value = 0
    value = max(0, min(100, value))
    try:
        bar_width = max(1, int(width))
    except (TypeError, ValueError):
        bar_width = 8
    filled = value * bar_width // 100
    return f"[{'█' * filled}{'░' * (bar_width - filled)}] {value}%"


def parse_git_progress_line(line: str) -> Optional[Tuple[str, int]]:
    """git --progress 출력 한 줄에서 (단계, 0~100 진행률)을 뽑는다. 진행률 줄이 아니면 None.

    Enumerating·Counting·Compressing·Receiving·Resolving 모든 단계를 구분한다.
    `Enumerating objects: 5, done.` 처럼 % 없이 개수만 오면 진행률은 0 으로 둔다.
    """
    if not line:
        return None
    text = line.strip()
    if not text:
        return None
    for phase, pattern in (
        ("receiving", _GIT_RECEIVING_OBJECTS_RE),
        ("resolving", _GIT_RESOLVING_DELTAS_RE),
        ("counting", _GIT_COUNTING_OBJECTS_RE),
        ("compressing", _GIT_COMPRESSING_OBJECTS_RE),
        ("enumerating", _GIT_ENUMERATING_OBJECTS_RE),
    ):
        match = pattern.search(text)
        if not match:
            continue
        raw = match.group(1) if match.groups() else None
        if raw is None:
            return (phase, 0)
        return (phase, max(0, min(100, int(raw))))
    return None


def map_git_progress_percent(phase: str, raw_percent: int) -> int:
    """git 단계별 진행률을 전체 업데이트 진행률(0~85%)로 옮긴다."""
    raw = max(0, min(100, int(raw_percent)))
    bounds = GIT_PROGRESS_PHASE_RANGES.get(phase)
    if bounds is None:
        return UPDATE_PROGRESS_START
    start, end = bounds
    return start + raw * (end - start) // 100


def format_update_progress_message(percent: int, label: str = "") -> str:
    """`업데이트를 진행합니다.` 멘트와 진행률 바가 들어간 상태 메시지를 만든다."""
    # 디스코드 모바일에서 한 줄에 들어가도록 괄호 없이 짧게 붙인다: `[████████] 100% 완료`
    suffix = f" {label}" if label else ""
    return f"업데이트를 진행합니다.\n{format_progress_bar(percent)}{suffix}"


def format_update_error_message(detail: str = "") -> str:
    if detail:
        return f"❌ 업데이트에 실패했어요: {detail}"
    return "❌ 업데이트에 실패했어요. 잠시 후 다시 시도해 주세요."


def _update_progress_clock() -> float:
    """진행률 메시지 스로틀에 쓰는 시계 (테스트에서 바꿔 끼울 수 있게 함수로 둠)."""
    return time.monotonic()


class UpdateProgressReporter:
    """`?업데이트` 진행 상황을 상태 메시지에 스로틀해서 반영한다."""

    def __init__(
        self,
        ctx: commands.Context,
        status_msg,
        *,
        clock=None,
        min_interval: float = UPDATE_PROGRESS_MIN_INTERVAL_SECONDS,
        min_delta: int = UPDATE_PROGRESS_MIN_DELTA,
    ) -> None:
        self.ctx = ctx
        self.status_msg = status_msg
        self.clock = clock or _update_progress_clock
        self.min_interval = min_interval
        self.min_delta = min_delta
        self.percent = UPDATE_PROGRESS_START
        self.phase = "start"
        self.last_shown_percent = UPDATE_PROGRESS_START
        self.last_shown_phase = "start"
        self.last_edit_at = self.clock()
        self.edit_count = 0

    async def _apply_edit(self, text: str) -> None:
        """상태 메시지를 수정한다. 수정 실패는 업데이트를 막지 않는다."""
        self.edit_count += 1
        editor = getattr(self.status_msg, "edit", None)
        if callable(editor):
            try:
                await editor(content=text)
            except Exception as exc:
                logger.warning("업데이트 진행 메시지 수정 실패 — 무시하고 계속: %s", exc)
            return
        # 상태 메시지를 못 받은 경우(특이한 목 등)에는 새 메시지로 폴백한다.
        try:
            await safe_send(self.ctx, text)
        except Exception as exc:
            logger.warning("업데이트 진행 메시지 전송 실패 — 무시하고 계속: %s", exc)

    async def show_stage(self, percent: int, label: str) -> None:
        """중요 단계(병합 중·재시작 준비 중 등)는 스로틀을 건너뛰고 바로 보여 준다."""
        self.percent = max(self.percent, int(percent))
        self.phase = label
        self.last_edit_at = self.clock()
        self.last_shown_percent = self.percent
        self.last_shown_phase = label
        await self._apply_edit(format_update_progress_message(self.percent, label))

    async def show_message(self, text: str) -> None:
        self.last_edit_at = self.clock()
        await self._apply_edit(text)

    async def show_complete(self, subjects: Optional[List[str]] = None) -> None:
        lines = [
            "업데이트를 진행합니다.",
            f"{format_progress_bar(UPDATE_PROGRESS_DONE)} 완료",
        ]
        note_lines = format_update_notes(subjects)
        if note_lines:
            lines.extend(note_lines)
        lines.append("봇을 재시작할게요.")
        self.percent = UPDATE_PROGRESS_DONE
        self.phase = "done"
        self.last_shown_percent = UPDATE_PROGRESS_DONE
        self.last_shown_phase = "done"
        self.last_edit_at = self.clock()
        await self._apply_edit("\n".join(lines))

    async def show_error(self, text: str) -> None:
        self.phase = "error"
        await self.show_message(text)

    async def on_git_progress_line(self, line: str) -> None:
        """git --progress stderr 한 줄을 받아 필요할 때만 상태 메시지를 고친다."""
        parsed = parse_git_progress_line(line)
        if parsed is None:
            return
        phase, raw = parsed
        percent = map_git_progress_percent(phase, raw)
        if percent < self.percent:
            percent = self.percent
        if phase == self.phase and percent <= self.percent:
            return
        self.phase = phase
        self.percent = percent
        phase_changed = phase != self.last_shown_phase
        delta = percent - self.last_shown_percent
        if not phase_changed and delta < self.min_delta:
            return
        if (self.clock() - self.last_edit_at) < self.min_interval:
            return
        label = GIT_PROGRESS_PHASE_LABELS.get(phase, "")
        self.last_edit_at = self.clock()
        self.last_shown_percent = percent
        self.last_shown_phase = phase
        await self._apply_edit(format_update_progress_message(percent, label))


async def _run_git_streaming(
    args: List[str],
    *,
    directory: str = BASE_DIR,
    timeout: float = UPDATE_TIMEOUT_SECONDS,
    on_stderr_line=None,
) -> Tuple[int, str, str]:
    """shell 없이 git 명령을 실행하며 stderr 를 실시간으로 줄 단위 전달한다."""
    env = os.environ.copy()
    # 비밀번호·인증 프롬프트로 멈춰 30초를 기다리다 끊기는 일을 막는다.
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=directory,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def _read_stdout() -> str:
        data = await proc.stdout.read()
        return (data or b"").decode("utf-8", errors="replace")

    async def _read_stderr() -> str:
        chunks: List[bytes] = []
        buffer = bytearray()
        while True:
            chunk = await proc.stderr.read(1)
            if not chunk:
                break
            chunks.append(chunk)
            if chunk in (b"\r", b"\n"):
                if buffer:
                    line = buffer.decode("utf-8", errors="replace")
                    buffer.clear()
                    if line.strip() and on_stderr_line is not None:
                        await on_stderr_line(line)
            else:
                buffer.extend(chunk)
        if buffer:
            line = buffer.decode("utf-8", errors="replace")
            if line.strip() and on_stderr_line is not None:
                await on_stderr_line(line)
        return b"".join(chunks).decode("utf-8", errors="replace")

    async def _pump() -> Tuple[str, str]:
        stdout_text, stderr_text = await asyncio.gather(
            _read_stdout(), _read_stderr()
        )
        await proc.wait()
        return stdout_text, stderr_text

    try:
        stdout_text, stderr_text = await asyncio.wait_for(_pump(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    return (
        proc.returncode if proc.returncode is not None else 1,
        stdout_text,
        stderr_text,
    )


async def run_git_fetch_with_progress(
    on_stderr_line=None,
    directory: str = BASE_DIR,
    timeout: float = UPDATE_TIMEOUT_SECONDS,
) -> Tuple[int, str, str]:
    """`git fetch --progress origin` 을 실행하며 진행률 줄을 실시간으로 넘긴다."""
    return await _run_git_streaming(
        ["fetch", "--progress", "origin"],
        directory=directory,
        timeout=timeout,
        on_stderr_line=on_stderr_line,
    )


async def is_head_equal_to_fetch_head(
    directory: str = BASE_DIR,
    timeout: float = UPDATE_COMMIT_TIMEOUT_SECONDS,
) -> bool:
    """`HEAD` 와 `FETCH_HEAD` 가 같은 커밋인지 확인한다 (이미 최신 판별용)."""
    try:
        head_code, head_out, _ = await _run_git(
            ["rev-parse", "HEAD"], directory=directory, timeout=timeout
        )
        fetch_code, fetch_out, _ = await _run_git(
            ["rev-parse", "FETCH_HEAD"], directory=directory, timeout=timeout
        )
    except Exception:
        return False
    if head_code != 0 or fetch_code != 0:
        return False
    head_sha = (head_out or "").strip()
    fetch_sha = (fetch_out or "").strip()
    return bool(head_sha) and head_sha == fetch_sha


async def _run_git(
    args: List[str],
    *,
    directory: str = BASE_DIR,
    timeout: float = UPDATE_TIMEOUT_SECONDS,
) -> Tuple[int, str, str]:
    """shell 없이 git 명령을 실행하고 (종료 코드, stdout, stderr)를 돌려준다."""
    env = os.environ.copy()
    # 비밀번호·인증 프롬프트로 멈춰 30초를 기다리다 끊기는 일을 막는다.
    env["GIT_TERMINAL_PROMPT"] = "0"
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=directory,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except Exception:
            pass
        raise
    return (
        proc.returncode if proc.returncode is not None else 1,
        (stdout or b"").decode("utf-8", errors="replace"),
        (stderr or b"").decode("utf-8", errors="replace"),
    )


async def fetch_git_head_sha(
    directory: str = BASE_DIR,
    timeout: float = UPDATE_COMMIT_TIMEOUT_SECONDS,
) -> str:
    """`git rev-parse HEAD` 로 지금 HEAD 커밋 해시를 읽는다. 실패하면 빈 문자열."""
    try:
        returncode, stdout, _ = await _run_git(
            ["rev-parse", "HEAD"], directory=directory, timeout=timeout
        )
    except Exception:
        return ""
    if returncode != 0:
        return ""
    for line in (stdout or "").splitlines():
        line = line.strip()
        if line:
            return line
    return ""


async def fetch_git_update_subjects(
    prev_head: str = "",
    directory: str = BASE_DIR,
    timeout: float = UPDATE_COMMIT_TIMEOUT_SECONDS,
) -> List[str]:
    """`prev_head..HEAD` 의 새 커밋 제목과 `사유:` 줄을 커밋 해시 없이 읽는다.

    `git log --format=%s%x1f%b%x1e --no-merges {prev_head}..HEAD` 결과(최신 커밋부터)를
    돌려주고, prev_head 가 없거나 범위가 비면 `git log -1` 로 폴백한다.
    본문에 `사유: ...` 줄이 있으면 `제목\n사유: 내용` 항목으로, 없으면 `제목`만 돌려준다.
    실패하면 빈 목록.
    """
    log_format = f"--format={UPDATE_LOG_PRETTY_FORMAT}"
    entries: List[str] = []
    if prev_head:
        try:
            code, stdout, _ = await _run_git(
                ["log", log_format, "--no-merges", f"{prev_head}..HEAD"],
                directory=directory,
                timeout=timeout,
            )
        except Exception:
            code, stdout = 1, ""
        if code == 0:
            entries = format_git_update_entries(stdout or "")
    if not entries:
        try:
            code, stdout, _ = await _run_git(
                ["log", "-1", log_format], directory=directory, timeout=timeout
            )
        except Exception:
            return []
        if code != 0:
            return []
        entries = format_git_update_entries(stdout or "")
    return entries


def parse_git_update_log(stdout: str) -> List[Tuple[str, str]]:
    """`%x1e`/`%x1f` 로 구분된 git log 출력에서 (제목, 본문) 쌍을 꺼낸다.

    구분자가 하나도 없는 예전 형식(줄마다 제목)도 그대로 읽는다.
    """
    text = stdout or ""
    if UPDATE_RECORD_SEPARATOR not in text and UPDATE_FIELD_SEPARATOR not in text:
        return [(line, "") for line in text.splitlines() if line.strip()]
    records: List[Tuple[str, str]] = []
    for raw in text.split(UPDATE_RECORD_SEPARATOR):
        raw = raw.strip("\r\n")
        if not raw.strip():
            continue
        if UPDATE_FIELD_SEPARATOR in raw:
            subject, body = raw.split(UPDATE_FIELD_SEPARATOR, 1)
        else:
            subject, body = raw, ""
        records.append((subject, body))
    return records


def extract_update_reason(body: str) -> str:
    """커밋 본문에서 `사유:` 로 시작하는 첫 줄의 내용을 꺼낸다 (없으면 빈 문자열)."""
    for line in (body or "").splitlines():
        stripped = line.strip()
        if not stripped.startswith(UPDATE_REASON_PREFIX):
            continue
        content = stripped[len(UPDATE_REASON_PREFIX):].strip()
        if content:
            return content
    return ""


def join_update_entry(title: str, reason: str) -> str:
    """제목과 사유를 `제목` 또는 `제목\n사유: 내용` 한 항목으로 묶는다."""
    if reason:
        return f"{title}\n{UPDATE_REASON_PREFIX} {reason}"
    return title


def format_git_update_entries(stdout: str) -> List[str]:
    """git log 출력을 제목(+본문의 `사유:` 줄) 항목 목록으로 바꾼다.

    제목·사유의 정리(해시 제거·말줄임·멘션 차단)는 쓰는 쪽에서 한다.
    """
    entries: List[str] = []
    for subject, body in parse_git_update_log(stdout):
        subject = subject.strip()
        if not subject:
            continue
        entries.append(join_update_entry(subject, extract_update_reason(body)))
    return entries


def clean_update_text(text: str, limit: int = UPDATE_NOTE_MAX_LENGTH) -> str:
    """업데이트 내용 한 줄을 다듬는다 (공백 정리·말줄임·마크다운 이스케이프·멘션 차단)."""
    line = " ".join((text or "").split())
    if not line:
        return ""
    if len(line) > limit:
        cut = line[: limit - 1].rstrip()
        last_space = cut.rfind(" ")
        if last_space >= limit // 2:
            cut = cut[:last_space].rstrip()
        line = cut + "…"
    line = discord.utils.escape_markdown(line)
    return line.replace("@", "@\u200b")


def clean_update_note_line(subject: str, limit: int = UPDATE_NOTE_MAX_LENGTH) -> str:
    """커밋 제목을 업데이트 내용 한 줄로 다듬는다.

    - 앞뒤 공백을 정리하고, 혹시 섞여 있는 커밋 해시(7~40자 hex)를 떼어 낸다.
    - `요약: 자세한 설명` 꼴이면 앞의 요약만 쓴다 (요약이 6자 이상일 때).
    - 너무 길면 limit(기본 70자) 안에서 말줄임표로 자른다.
    - 마크다운 기호를 이스케이프하고, @everyone 같은 멘션이 알림이 가지 않게 끊는다.
    """
    line = " ".join((subject or "").split())
    if not line:
        return ""
    line = re.sub(r"^[0-9a-fA-F]{7,40}\s+", "", line).strip()
    if ":" in line:
        summary = line.split(":", 1)[0].strip()
        if len(summary) >= 6:
            line = summary
    return clean_update_text(line, limit)


def format_update_notes(subjects: Optional[List[str]]) -> List[str]:
    """새 커밋 제목 목록을 완료 메시지의 `업데이트 내용` 줄로 정리한다.

    각 항목이 `제목\n사유: 내용` 이면 제목 아래 두 칸 들여쓴 `사유:` 줄을 붙이고,
    사유가 없는 항목은 예전처럼 `- 제목` 한 줄만 보여 준다.
    최대 UPDATE_NOTES_MAX_LINES개 항목까지 보여 주고, 나머지는 `...외 N건`으로 줄인다.
    보여 줄 내용이 없으면 빈 목록을 돌려줘 섹션 자체를 생략한다.
    """
    entries: List[List[str]] = []
    for subject in (subjects or []):
        parts = [part.strip() for part in (subject or "").splitlines() if part.strip()]
        if not parts:
            continue
        title = clean_update_note_line(parts[0])
        if not title:
            continue
        rendered = [f"- {title}"]
        for extra in parts[1:]:
            if not extra.startswith(UPDATE_REASON_PREFIX):
                continue
            reason = clean_update_text(
                extra[len(UPDATE_REASON_PREFIX):].strip(), UPDATE_REASON_MAX_LENGTH
            )
            if reason:
                rendered.append(f"  {UPDATE_REASON_PREFIX} {reason}")
        entries.append(rendered)
    if not entries:
        return []
    lines = ["업데이트 내용"]
    for rendered in entries[:UPDATE_NOTES_MAX_LINES]:
        lines.extend(rendered)
    extra = len(entries) - UPDATE_NOTES_MAX_LINES
    if extra > 0:
        lines.append(f"...외 {extra}건")
    return lines


async def fetch_recent_update_lines(
    limit: int = RECENT_UPDATE_DEFAULT_LIMIT,
    directory: str = BASE_DIR,
    timeout: float = UPDATE_COMMIT_TIMEOUT_SECONDS,
) -> List[str]:
    """최근 커밋 제목(+본문의 `사유:` 줄)을 커밋 해시 없이 최신순으로 limit개 읽는다.

    `git log -n {limit} --pretty=format:%s%x1f%b%x1e` 결과를 `clean_update_note_line` 로
    다듬어 빈 줄은 버리고 돌려준다. 본문에 `사유: ...` 줄이 있으면 `제목\n사유: 내용`
    항목으로 만들고, 없으면 제목만 돌려준다.
    git 이 없거나 저장소가 아니거나 시간 초과로 실패하면 빈 목록.
    """
    try:
        count = int(limit)
    except (TypeError, ValueError):
        count = RECENT_UPDATE_DEFAULT_LIMIT
    if count <= 0:
        return []
    try:
        code, stdout, _ = await _run_git(
            [
                "log",
                "-n",
                str(count),
                f"--pretty=format:{UPDATE_LOG_PRETTY_FORMAT}",
            ],
            directory=directory,
            timeout=timeout,
        )
    except Exception:
        return []
    if code != 0:
        return []
    lines: List[str] = []
    for subject, body in parse_git_update_log(stdout or ""):
        note = clean_update_note_line(subject)
        if not note:
            continue
        reason = extract_update_reason(body)
        if reason:
            reason = clean_update_text(reason, UPDATE_REASON_MAX_LENGTH)
        lines.append(join_update_entry(note, reason))
        if len(lines) >= count:
            break
    return lines


def is_recent_update_term(term: str) -> bool:
    """`최근 업데이트 내용`·`최근 업데이트`처럼 띄어 쓴 요청인지 확인한다 (띄어쓰기 무시)."""
    compact = "".join((term or "").split()).lower()
    return compact in RECENT_UPDATE_SPACED_TERMS


def format_recent_update_lines(lines: Optional[List[str]]) -> List[str]:
    """최근 업데이트 항목을 `- 제목`(+ 있으면 들여쓴 `  사유: ...`) 불릿 줄로 정리한다.

    최대 RECENT_UPDATE_DEFAULT_LIMIT개 항목만 보여 주고, 빈 줄은 넣지 않는다.
    사유가 없는 항목은 예전처럼 `- 제목` 한 줄만 나온다.
    """
    bullets: List[str] = []
    for entry in (lines or [])[:RECENT_UPDATE_DEFAULT_LIMIT]:
        parts = [part.strip() for part in (entry or "").splitlines() if part.strip()]
        if not parts:
            continue
        bullets.append(f"- {parts[0]}")
        for extra in parts[1:]:
            bullets.append(f"  {extra}")
    return bullets


def build_recent_updates_embed(lines: Optional[List[str]]) -> discord.Embed:
    """`?최근 업데이트 내용` 응답 임베드. 이모지·커밋 해시 없이 최근 내용만 담는다."""
    embed = discord.Embed(
        title=f"최근 업데이트 내용 ({format_bot_ui_version()})",
        color=COLOR_PLAYING,
    )
    bullets = format_recent_update_lines(lines)
    embed.description = "\n".join(bullets) if bullets else RECENT_UPDATE_EMPTY_MESSAGE
    return embed


def is_git_up_to_date_output(output: str) -> bool:
    """`git pull` 출력이 이미 최신 상태인지 알려 준다 (영어·한국어 git)."""
    text = output or ""
    lowered = text.lower()
    return (
        "already up to date" in lowered
        or "already up-to-date" in lowered
        or "이미 최신" in text
        or "이미 업데이트" in text
    )


def summarize_git_error(stdout: str, stderr: str, limit: int = 160) -> str:
    """git 오류 출력에서 사용자에게 보여 줄 짧은 한 줄을 고른다."""
    text = (stderr or "").strip() or (stdout or "").strip()
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    chosen = lines[0]
    for line in lines:
        lowered = line.lower()
        if lowered.startswith("fatal:") or lowered.startswith("error:"):
            chosen = line
            break
    return safe_plain_text(chosen, limit)


def build_restart_argv() -> List[str]:
    """재시작할 때 os.execv 에 넘길 인자 목록."""
    return [sys.executable, os.path.abspath(__file__), *sys.argv[1:]]


def restart_process() -> None:
    """표준 출력·오류를 비운 뒤 현재 프로세스를 새 코드로 교체한다 (os.execv)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass
    os.execv(sys.executable, build_restart_argv())


# ---------------------------------------------------------------------------
# 노래 단축어 (?단축어) — 사용자별 개인 단축어
# ---------------------------------------------------------------------------
SHORTCUTS_FILE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), ".shortcuts.json"
)
SHORTCUT_NAME_MAX_LENGTH = 20
SHORTCUT_EMPTY_MESSAGE = "저장된 단축어가 없어요."
SHORTCUT_USAGE_LINES = (
    f"`{BOT_PREFIX}단축어 설정 N 엔믹스 노래` 처럼 저장하면 `{BOT_PREFIX}N` 한 글자로 바로 재생돼요. "
    f"목록은 `{BOT_PREFIX}단축어`, 삭제는 `{BOT_PREFIX}단축어 삭제 N`"
)
SHORTCUT_LIST_ACTIONS = {"목록", "list", "보기"}
SHORTCUT_ADD_ACTIONS = {"추가", "설정", "add", "set"}
SHORTCUT_DELETE_ACTIONS = {"삭제", "제거", "del", "rm"}
SHORTCUT_ALL_ACTIONS = {"전체", "all"}
# `<@123...>` · `<@!123...>` 멘션 또는 15~22자리 숫자 사용자 ID (짧은 숫자·일반 이름은 대상으로 보지 않는다)
SHORTCUT_TARGET_MENTION_RE = re.compile(r"^<@!?(\d+)>")
SHORTCUT_TARGET_ID_RE = re.compile(r"^(\d{15,22})(?:\s+|$)")
SHORTCUT_ADMIN_ONLY_MESSAGE = "관리자만 사용할 수 있어요."
SHORTCUT_ADMIN_TARGET_MESSAGE = "관리자만 다른 사람의 단축어를 관리할 수 있어요."
# 봇에 명령어가 아직 등록되기 전이거나 별도 인스턴스로 검사할 때도 막아 두는 기본 예약 이름
SHORTCUT_RESERVED_DEFAULT_NAMES = {
    "p",
    "play",
    "플레이",
    "v",
    "vol",
    "volume",
    "재생",
    "버전",
    "version",
    "ver",
    "상태",
    "핑",
    "ping",
    "status",
    "검색",
    "위키",
    "사전",
    "wiki",
    "급식",
    "점심",
    "메뉴",
    "시간표",
    "수업",
    "브리핑",
    "아침브리핑",
    "날씨",
    "업데이트",
    "업뎃",
    "update",
    "최근업데이트",
    "업데이트내용",
    "패치노트",
    "changelog",
    "도움말",
    "help",
    "h",
    "명령어",
    "단축어",
    "shortcut",
    "단축",
}


def strip_shortcut_prefix(name: str) -> str:
    """단축어 이름 앞의 접두사(? 등)와 앞뒤 공백을 떼어 낸다. (대소문자는 유지)"""
    text = (name or "").strip()
    prefixes = [prefix for prefix in (BOT_PREFIX, "?") if prefix]
    while text:
        stripped = False
        for prefix in prefixes:
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
                stripped = True
                break
        if not stripped:
            break
    return text


def normalize_shortcut_name(name: str) -> str:
    """단축어 이름을 조회 키로 정규화한다. (? 접두사 제거 · 공백 정리 · 소문자)"""
    return strip_shortcut_prefix(name).lower()


def shortcut_reserved_names(bot=None) -> Set[str]:
    """단축어 이름으로 쓸 수 없는 명령어·별칭 이름 모음 (봇에 등록된 명령어 동적 확인)."""
    names: Set[str] = set(SHORTCUT_RESERVED_DEFAULT_NAMES)
    target = bot if bot is not None else globals().get("bot")
    all_commands = getattr(target, "all_commands", None)
    if isinstance(all_commands, dict):
        for key, command in all_commands.items():
            names.add(normalize_shortcut_name(key))
            names.add(normalize_shortcut_name(getattr(command, "name", "")))
            for alias in getattr(command, "aliases", ()) or ():
                names.add(normalize_shortcut_name(alias))
    names.discard("")
    return names


def validate_shortcut_name(
    name: str, bot=None
) -> Tuple[Optional[str], Optional[str]]:
    """단축어 이름을 검사한다.

    문제가 없으면 (표시용 이름, None)을, 문제가 있으면 (None, 오류 메시지)를 돌려준다.
    """
    display = strip_shortcut_prefix(name)
    if not display or not normalize_shortcut_name(display):
        return None, f"단축어 이름을 입력해 주세요. 예: `{BOT_PREFIX}단축어 설정 N 엔믹스 노래`"
    if any(ch.isspace() for ch in display):
        return None, (
            f"단축어 이름에는 공백을 넣을 수 없어요. ({SHORTCUT_NAME_MAX_LENGTH}자 이내 한 단어)"
        )
    if len(display) > SHORTCUT_NAME_MAX_LENGTH:
        return None, f"단축어 이름은 {SHORTCUT_NAME_MAX_LENGTH}자 이내로 입력해 주세요."
    if normalize_shortcut_name(display) in shortcut_reserved_names(bot):
        return None, f"`{display}` 은(는) 이미 있는 명령어라 단축어 이름으로 쓸 수 없어요."
    return display, None


def read_shortcuts(path: Optional[str] = None) -> Dict[str, object]:
    """`.shortcuts.json` 을 읽는다. 없거나 깨져 있으면 빈 저장소로 시작한다.

    저장 구조: {"users": {"<user_id>": {"<key>": {"name": "N", "query": "엔믹스 노래"}}}}
    사용자마다 개인 단축어를 따로 가진다. 예전 "guilds" 키가 남아 있어도 무시한다.
    """
    target = path or SHORTCUTS_FILE_PATH
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    users = data.get("users")
    if not isinstance(users, dict):
        users = {}
    cleaned_users: Dict[str, Dict[str, Dict[str, str]]] = {}
    for user_key, entries in users.items():
        if not isinstance(entries, dict):
            continue
        cleaned_entries: Dict[str, Dict[str, str]] = {}
        for key, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            display = str(entry.get("name") or "").strip()
            query = str(entry.get("query") or "").strip()
            if not str(key).strip() or not display or not query:
                continue
            cleaned_entries[str(key)] = {"name": display, "query": query}
        if cleaned_entries:
            cleaned_users[str(user_key)] = cleaned_entries
    return {"users": cleaned_users}


def write_shortcuts(data: Dict[str, object], path: Optional[str] = None) -> bool:
    """`.shortcuts.json` 을 원자적으로 저장한다. (임시 파일 + os.replace)"""
    target = path or SHORTCUTS_FILE_PATH
    users = data.get("users") if isinstance(data, dict) else None
    payload = {"users": users if isinstance(users, dict) else {}}
    temp_path = f"{target}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(temp_path, target)
        return True
    except OSError:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return False


def get_user_shortcuts(
    data: Dict[str, object], user_id: object
) -> Dict[str, Dict[str, str]]:
    """저장소에서 한 사용자의 단축어 사전을 꺼낸다. 없으면 빈 dict."""
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, dict) or user_id is None:
        return {}
    entries = users.get(str(user_id))
    return entries if isinstance(entries, dict) else {}


def lookup_shortcut(
    data: Dict[str, object], user_id: object, name: str
) -> Optional[Dict[str, str]]:
    """사용자 단축어에서 이름(대소문자 무시)으로 검색어를 찾는다. 없으면 None."""
    key = normalize_shortcut_name(name)
    if not key:
        return None
    entry = get_user_shortcuts(data, user_id).get(key)
    if not isinstance(entry, dict):
        return None
    query = str(entry.get("query") or "").strip()
    if not query:
        return None
    display = str(entry.get("name") or "").strip() or key
    return {"name": display, "query": query}


def extract_shortcut_target(text: str) -> Tuple[Optional[str], str]:
    """단축어 관리 대상 앞부분에서 사용자 ID 를 떼어 낸다.

    `<@123...>`·`<@!123...>` 멘션 또는 공백/끝으로 구분된 15~22자리 숫자만
    사용자 ID 로 본다. ("N" 같은 이름이나 짧은 숫자는 그대로 남긴다)
    결과는 (사용자 ID 또는 None, 나머지 문자열).
    """
    raw = (text or "").strip()
    mention = SHORTCUT_TARGET_MENTION_RE.match(raw)
    if mention:
        return mention.group(1), raw[mention.end():].strip()
    numeric = SHORTCUT_TARGET_ID_RE.match(raw)
    if numeric:
        return numeric.group(1), raw[numeric.end():].strip()
    return None, raw


def is_bot_owner_candidate(user, bot=None) -> bool:
    """BOT_OWNER_ID 또는 봇의 owner_id/owner_ids 와 비교해 봇 주인인지 동기로 확인한다.

    BOT_OWNER_ID 가 설정돼 있으면 그 ID 만 봇 주인으로 본다 (기존 is_bot_owner 와 같은 우선순위).
    """
    user_id = getattr(user, "id", None)
    if user_id is None:
        return False
    if BOT_OWNER_ID:
        return user_id == BOT_OWNER_ID
    if bot is None:
        return False
    owner_id = getattr(bot, "owner_id", None)
    if owner_id is not None:
        return user_id == owner_id
    owner_ids = getattr(bot, "owner_ids", None)
    if owner_ids:
        return user_id in owner_ids
    return False


def can_manage_all_shortcuts(ctx) -> bool:
    """단축어 전체 관리 권한이 있는지 확인한다.

    봇 주인(BOT_OWNER_ID · 봇 owner_id/owner_ids)이거나 서버에서
    administrator · manage_guild 권한이 있으면 True.
    guild_permissions 가 없는 DM·모의 객체에서는 권한 없음(False)으로 본다.
    """
    author = getattr(ctx, "author", None)
    if author is None:
        author = getattr(getattr(ctx, "message", None), "author", None)
    if is_bot_owner_candidate(author, getattr(ctx, "bot", None)):
        return True
    permissions = getattr(author, "guild_permissions", None)
    if permissions is None:
        return False
    return bool(
        getattr(permissions, "administrator", False)
        or getattr(permissions, "manage_guild", False)
    )


# ---------------------------------------------------------------------------
# 한글 끝말잇기 미니 게임 (?끝말잇기 · ?참가)
# ---------------------------------------------------------------------------
WORDCHAIN_MODE_MULTI = "multi"
WORDCHAIN_MODE_BOT = "bot"
WORDCHAIN_MODE_LABELS = {
    WORDCHAIN_MODE_MULTI: "멀티플레이",
    WORDCHAIN_MODE_BOT: "봇 대전 (1:1)",
}
WORDCHAIN_PHASE_LOBBY = "lobby"
WORDCHAIN_PHASE_PLAYING = "playing"
WORDCHAIN_LOBBY_SECONDS = 5
WORDCHAIN_TURN_SECONDS = 8
WORDCHAIN_MAX_STRIKES = 3
WORDCHAIN_BOT_NAME = "봇"
WORDCHAIN_WORD_RE = re.compile(r"^[가-힣]{2,}$")
WORDCHAIN_START_ALIASES = {"시작", "start", "멀티", "multi", "함께", "여럿"}
WORDCHAIN_BOT_MODE_ALIASES = {"봇", "솔로", "bot", "solo", "1:1"}
WORDCHAIN_END_ALIASES = {"종료", "중지", "끝", "포기", "stop", "end"}
WORDCHAIN_STATUS_ALIASES = {"상태", "status"}
WORDCHAIN_JOIN_ALIASES = {"참여", "참가", "join"}
WORDCHAIN_LEAVE_ALIASES = {"나가기", "퇴장", "leave"}
WORDCHAIN_NO_GAME_MESSAGE = "진행 중인 끝말잇기가 없어요."
WORDCHAIN_LOOKUP_FAILED_MESSAGE = "단어를 확인하지 못했어요. 잠시 후 다시 시도해 주세요."
WORDCHAIN_WIKI_TIMEOUT_SECONDS = 5.0
# /summary/{word} 가 404 일 때 띄어쓰기·다른 표기까지 찾아 주는 한국어 위키백과 검색 API
WORDCHAIN_WIKI_SEARCH_URL = "https://ko.wikipedia.org/w/api.php"
WORDCHAIN_WIKI_SEARCH_LIMIT = 5
WORDCHAIN_WIKI_SEARCH_TIMEOUT_SECONDS = 4.0

HANGUL_BASE = 0xAC00
HANGUL_CHOSEONG = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
HANGUL_JUNGSEONG = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
# 두음법칙에서 'ㄹ·ㄴ'이 'ㅇ'으로 바뀌는 모음: ㅑ ㅒ ㅕ ㅖ ㅛ ㅠ ㅣ
HANGUL_Y_I_JUNGSEONG_INDEXES = frozenset({2, 3, 6, 7, 12, 17, 20})
_HANGUL_CHOSEONG_IEUNG = HANGUL_CHOSEONG.index("ㅇ")
_HANGUL_CHOSEONG_NIEUN = HANGUL_CHOSEONG.index("ㄴ")
_HANGUL_CHOSEONG_RIEUL = HANGUL_CHOSEONG.index("ㄹ")


def decompose_hangul_syllable(char: str) -> Optional[Tuple[str, str, str]]:
    """한글 음절 한 글자를 (초성, 중성, 종성) 으로 나눈다. 한글 음절이 아니면 None."""
    if not isinstance(char, str) or len(char) != 1 or not ("가" <= char <= "힣"):
        return None
    code = ord(char) - HANGUL_BASE
    cho = code // 588
    jung = (code % 588) // 28
    jong = code % 28
    return HANGUL_CHOSEONG[cho], HANGUL_JUNGSEONG[jung], (str(jong) if jong else "")


def _hangul_syllable_index(char: str) -> Optional[Tuple[int, int, int]]:
    if not isinstance(char, str) or len(char) != 1 or not ("가" <= char <= "힣"):
        return None
    code = ord(char) - HANGUL_BASE
    return code // 588, (code % 588) // 28, code % 28


def _compose_hangul_syllable(cho: int, jung: int, jong: int) -> str:
    return chr(HANGUL_BASE + cho * 588 + jung * 28 + jong)


def recompose_hangul_syllable(cho: str, jung: str, jong: str) -> Optional[str]:
    """(초성, 중성, 종성)으로 한글 음절을 다시 만든다. 잘못된 값이면 None."""
    if cho not in HANGUL_CHOSEONG or jung not in HANGUL_JUNGSEONG:
        return None
    jong_index = 0 if not jong else (int(jong) if str(jong).isdigit() else -1)
    if jong_index < 0 or jong_index > 27:
        return None
    return _compose_hangul_syllable(
        HANGUL_CHOSEONG.index(cho), HANGUL_JUNGSEONG.index(jung), jong_index
    )


def allowed_start_chars(prev_word: str) -> Set[str]:
    """앞 단어의 마지막 글자로 시작할 수 있는 첫 글자 집합 (두음법칙 포함).

    - 마지막 글자 그대로는 항상 허용한다.
    - 초성 'ㄹ'은 'ㅑ·ㅒ·ㅕ·ㅖ·ㅛ·ㅠ·ㅣ' 앞에서 'ㅇ'으로, 그 밖의 모음 앞에서는
      'ㄴ'으로 바뀐다. (리→이, 량→양, 력→역, 류→유, 률→율 / 라→나, 래→내,
      로→노, 뢰→뇌, 루→누, 르→느)
    - 초성 'ㄴ'은 'ㅑ·ㅒ·ㅕ·ㅖ·ㅛ·ㅠ·ㅣ' 앞에서 'ㅇ'으로 바뀐다.
      (녀→여, 뇨→요, 뉴→유, 니→이)
    """
    word = (prev_word or "").strip()
    if not word:
        return set()
    parts = _hangul_syllable_index(word[-1])
    if parts is None:
        return set()
    cho, jung, jong = parts
    allowed: Set[str] = {word[-1]}
    if cho == _HANGUL_CHOSEONG_RIEUL:
        alt = (
            _HANGUL_CHOSEONG_IEUNG
            if jung in HANGUL_Y_I_JUNGSEONG_INDEXES
            else _HANGUL_CHOSEONG_NIEUN
        )
        allowed.add(_compose_hangul_syllable(alt, jung, jong))
    elif cho == _HANGUL_CHOSEONG_NIEUN and jung in HANGUL_Y_I_JUNGSEONG_INDEXES:
        allowed.add(_compose_hangul_syllable(_HANGUL_CHOSEONG_IEUNG, jung, jong))
    return allowed


def is_valid_wordchain_format(word: str) -> bool:
    """끝말잇기 단어 형식: 공백·숫자·자모 없이 한글 음절 2글자 이상."""
    return bool(WORDCHAIN_WORD_RE.fullmatch(word or ""))


# 일상에서 자주 쓰는 깔끔한 한글 명사 사전 (API 키 없이 바로 검증).
# 봇 대답 풀(WORDCHAIN_BOT_POOL)은 이 목록에서 이어 갈 단어가 없는 단어와
# 막힌 끝글자(늄·륨·듐·녘 등)를 뺀다.
WORDCHAIN_WORDS: Tuple[str, ...] = (
    "가방", "가사", "가수", "가위", "가족", "가지", "각도기", "간장", "간호사", "갈매기",
    "갈비", "감독", "감자", "감정", "강물", "강아지", "개구리", "개미", "개학", "거리",
    "거미", "거북이", "거실", "거울", "건전지", "검도", "검사", "검은색", "게임", "결혼식",
    "경찰관", "경찰서", "경험", "계곡", "계단", "계란", "계산기", "계절", "계획", "고구마",
    "고등어", "고등학생", "고래", "고모", "고민", "고슴도치", "고양이", "고추", "고추장", "고향",
    "골목", "골프", "공기", "공연", "공원", "공책", "과일", "과학", "과학자", "광고",
    "광장", "교과서", "교문", "교사", "교수", "교실", "구름", "국수", "국어", "군인",
    "궁궐", "귀뚜라미", "그네", "그림", "극장", "근육", "금붕어", "급식", "급식실", "기관사",
    "기념일", "기린", "기분", "기쁨", "기술", "기술자", "기억", "기자", "기적", "기차",
    "기차역", "김밥", "김치", "까마귀", "까치", "꿀벌", "꿈나라", "나라", "나무", "나비",
    "나침반", "낚시", "남극", "남매", "남자", "낮잠", "내과", "내용", "내일", "냉장고",
    "노란색", "노래", "노래방", "노력", "노트북", "녹차", "놀이공원", "놀이터", "농구", "농부",
    "누나", "눈동자", "눈사람", "눈송이", "눈썹", "뉴스", "늑대", "다람쥐", "다리", "단풍",
    "달걀", "달나라", "달력", "달리기", "달빛", "달팽이", "당구", "당근", "대학생", "도넛",
    "도마뱀", "도서관", "도시", "도전", "독서", "독수리", "돌고래", "동네", "동물원", "동생",
    "동전", "동화", "돼지", "된장", "두꺼비", "두더지", "두려움", "두루미", "두부", "드라마",
    "등산", "디자이너", "딸기", "떡국", "라디오", "라면", "램프", "레고", "레몬", "로봇",
    "리듬", "마늘", "마우스", "마을", "마음", "마카롱", "만두", "만화", "망고", "매실차",
    "매트리스", "머리", "메뚜기", "메모", "메시지", "멜로디", "멜론", "명절", "모기", "모니터",
    "모래", "모자", "모험", "목걸이", "목수", "목욕탕", "목표", "무릎", "무지개", "무화과",
    "문구점", "문어", "문학", "문화재", "물개", "물고기", "미꾸라지", "미끄럼틀", "미술", "미술관",
    "미용사", "미용실", "민들레", "바나나", "바다", "바닥", "바둑", "바람", "박물관", "박쥐",
    "반장", "반지", "발가락", "발명가", "발목", "방문", "방송", "방울", "방학", "방향",
    "배구", "배달원", "배드민턴", "배우", "배추", "백조", "백화점", "버섯", "버스", "버스터미널",
    "버터", "번개", "벚꽃", "베개", "베란다", "변호사", "별빛", "별자리", "병아리", "병원",
    "보라색", "보물", "복숭아", "복싱", "볶음밥", "볼링", "부모님", "부엉이", "분노", "분필",
    "분홍색", "불가사리", "불고기", "불꽃놀이", "브로콜리", "블록", "블루베리", "비둘기", "비밀", "비빔밥",
    "비행기", "빌라", "빛깔", "빛살", "빨간색", "뿌리", "사과", "사랑", "사마귀", "사물함",
    "사슴", "사이다", "사자", "사진", "사진가", "사촌", "사탕", "산소", "삼겹살", "삼촌",
    "상어", "상자", "상점", "상추", "새벽", "새우", "색깔", "샌드위치", "생각", "생강",
    "생일", "샤프", "서랍", "서리", "서점", "석류", "선물", "선반", "선생님", "선장",
    "선풍기", "설탕", "섬마을", "성게", "성공", "성문", "성적", "세계", "세탁기", "소금",
    "소나무", "소리", "소바", "소방관", "소방서", "소설", "소원", "소파", "소풍", "소행성",
    "손가락", "손톱", "송이버섯", "수박", "수소", "수업", "수영", "수정과", "수제비", "수족관",
    "수첩", "수학", "숙부", "숙제", "숙주나물", "숲속", "슈퍼마켓", "스노보드", "스마트폰", "스캐너",
    "스케이트", "스키", "스파게티", "스피커", "슬리퍼", "슬픔", "시간", "시간표", "시계", "시골",
    "시금치", "시냇물", "시소", "시인", "시장", "시집", "시험", "식당", "식빵", "식탁",
    "식혜", "신문", "신발", "신발장", "신생아", "실패", "심장", "씨름", "씨앗", "아기",
    "아버지", "아보카도", "아이", "아이스크림", "아침", "아파트", "악기", "악어", "안개", "안경",
    "알람", "애니메이션", "애호박", "액자", "앨범", "앵무새", "야구", "약국", "약사", "약속",
    "양궁", "양말", "양배추", "양파", "어깨", "어른", "어린이", "어머니", "어부", "언니",
    "얼룩말", "얼음", "에어컨", "엘리베이터", "여우", "여행", "역사", "연구원", "연어", "연필",
    "열매", "열쇠", "염소", "엽서", "영상", "영어", "영화", "영화관", "오렌지", "오리",
    "오빠", "오이", "오전", "오징어", "오토바이", "오후", "올빼미", "옷장", "와플", "요거트",
    "요리사", "요트", "욕실", "용기", "우동", "우비", "우산", "우유", "우정", "우주",
    "우주선", "우주인", "우체국", "운동선수", "운동장", "운동화", "운동회", "원숭이", "웹사이트", "위성",
    "유도", "유성", "유적지", "은하수", "은행", "은행나무", "음악", "음악가", "의사", "의자",
    "이마", "이메일", "이모", "이불", "이어폰", "이웃", "인공위성", "인내", "인터넷", "인형",
    "일기", "일기장", "입술", "입학", "입학식", "잎사귀", "자동차", "자두", "자매", "자몽",
    "자유", "자전거", "작가", "잠수함", "잠자리", "잡지", "장갑", "장기", "장난감", "장미",
    "장어", "장화", "저녁", "전구", "전자레인지", "전통", "점수", "점심", "정의", "제빵사",
    "젤리", "조각가", "조개", "조명", "조종사", "족구", "졸업", "졸업식", "종소리", "주방",
    "주스", "주택", "줄기", "줄넘기", "중력", "중학생", "지갑", "지구", "지구본", "지도",
    "지렁이", "지리", "지우개", "지진", "지폐", "지하철", "지혜", "진달래", "진리", "집배원",
    "찜질방", "참기름", "참새", "참외", "참치", "창문", "채소", "책꽂이", "책상", "천둥",
    "천장", "철교", "청소기", "청소년", "체리", "체스", "체육", "체육관", "초등학생", "초록색",
    "초밥", "초콜릿", "축구", "축제", "춤꾼", "충전기", "치아", "치즈", "치킨", "친구",
    "친척", "칠판", "침대", "침팬지", "카레", "카메라", "카페", "칼국수", "캠핑", "캥거루",
    "커피", "컴퍼스", "컴퓨터", "케이크", "코끼리", "코뿔소", "코코넛", "콘서트", "콜라", "콩나물",
    "쿠키", "크루아상", "키보드", "키위", "타조", "탁구", "탄산수", "태권도", "태블릿", "태양",
    "태풍", "택시", "터널", "터미널", "테니스", "테이블", "테이프", "텔레비전", "토끼", "토마토",
    "트럭", "파도", "파란색", "파리", "파스타", "파인애플", "파프리카", "판다", "판사", "팬케이크",
    "퍼즐", "펭귄", "편의점", "편지", "평등", "평화", "포도", "폭포", "폭풍", "풀잎",
    "프로그래머", "프린터", "피구", "피망", "피부", "피자", "필통", "하늘", "하루", "하마",
    "하얀색", "하키", "학교", "학생", "할머니", "할아버지", "해바라기", "해변", "해파리", "핸드볼",
    "핸드폰", "햄버거", "햇살", "행복", "행성", "허리", "헤드폰", "헬리콥터", "현관", "혈액",
    "형제", "호랑이", "호수", "홍시", "홍차", "화가", "화분", "화산", "화장대", "회계사",
    "후추", "휴가", "희망", "히터",
)
WORDCHAIN_WORD_SET = frozenset(WORDCHAIN_WORDS)
WORDCHAIN_DEAD_END_FINALS = frozenset({"늄", "륨", "듐", "녘", "쁨", "튬", "뷁"})


def _build_wordchain_first_index(words: Iterable[str]) -> Dict[str, Tuple[str, ...]]:
    index: Dict[str, List[str]] = {}
    for word in words:
        index.setdefault(word[0], []).append(word)
    return {char: tuple(items) for char, items in index.items()}


WORDCHAIN_FIRST_INDEX = _build_wordchain_first_index(WORDCHAIN_WORDS)


def wordchain_has_followup(word: str) -> bool:
    """이 단어의 마지막 글자(두음법칙 포함)로 시작해 이을 수 있는 다른 단어가 있는지."""
    for start in allowed_start_chars(word):
        for candidate in WORDCHAIN_FIRST_INDEX.get(start, ()):
            if candidate != word:
                return True
    return False


WORDCHAIN_BOT_POOL: Tuple[str, ...] = tuple(
    word
    for word in WORDCHAIN_WORDS
    if word[-1] not in WORDCHAIN_DEAD_END_FINALS and wordchain_has_followup(word)
)


@dataclass
class WordChainGame:
    """채널 하나에서 진행 중인 끝말잇기 상태."""

    channel_id: int
    mode: str = WORDCHAIN_MODE_MULTI
    phase: str = WORDCHAIN_PHASE_PLAYING
    starter_id: int = 0
    starter_name: str = ""
    participants: Set[int] = field(default_factory=set)
    participant_names: Dict[int, str] = field(default_factory=dict)
    current_word: str = ""
    last_player_id: Optional[int] = None
    last_player_name: str = ""
    chain_count: int = 0
    used_words: Set[str] = field(default_factory=set)
    strikes: Dict[int, int] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    turn_task: Optional[asyncio.Task] = field(default=None, repr=False, compare=False)

    def cancel_turn_task(self) -> None:
        """진행 중인 턴 제한 타이머를 안전하게 취소한다."""
        task = self.turn_task
        self.turn_task = None
        if task is None or task.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()

    def required_starts(self) -> Set[str]:
        if not self.current_word:
            return set()
        return allowed_start_chars(self.current_word)

    def add_participant(self, user_id: int, display_name: str = "") -> bool:
        if user_id in self.participants:
            return False
        self.participants.add(user_id)
        self.participant_names[user_id] = display_name or str(user_id)
        return True

    def remove_participant(self, user_id: int) -> bool:
        if user_id not in self.participants:
            return False
        self.participants.discard(user_id)
        self.participant_names.pop(user_id, None)
        if self.last_player_id == user_id:
            self.last_player_id = None
            self.last_player_name = ""
        return True

    def participant_label(self, user_id: int) -> str:
        return self.participant_names.get(user_id) or str(user_id)


@dataclass(frozen=True)
class WordChainTurnCheck:
    ok: bool
    code: str = ""
    message: str = ""


def format_wordchain_starts(starts: Iterable[str]) -> str:
    """허용 시작 글자들을 `리 · 이` 처럼 한 줄로 보여 준다."""
    return " · ".join(sorted(set(starts)))


def format_wordchain_start_label(starts: Iterable[str]) -> str:
    """허용 시작 글자들을 `'리' 또는 '이'` 처럼 안내 문장용으로 만든다."""
    ordered = sorted(set(starts))
    if not ordered:
        return ""
    if len(ordered) == 1:
        return f"'{ordered[0]}'"
    return " 또는 ".join(f"'{char}'" for char in ordered)


def check_wordchain_turn(game: WordChainGame, user_id: int, word: str) -> WordChainTurnCheck:
    """단어를 받아들이기 전에 형식·차례·중복·시작 글자를 순서대로 확인한다."""
    if not is_valid_wordchain_format(word):
        return WordChainTurnCheck(
            False, "format", "2글자 이상 한글 단어만 입력할 수 있어요."
        )
    if user_id not in game.participants:
        return WordChainTurnCheck(False, "not_participant", "이 게임의 참가자가 아니에요.")
    if game.phase != WORDCHAIN_PHASE_PLAYING:
        return WordChainTurnCheck(False, "lobby", "아직 모집 중이에요. 잠시 뒤 시작해요.")
    if game.mode == WORDCHAIN_MODE_MULTI and game.last_player_id == user_id:
        return WordChainTurnCheck(
            False,
            "same_player",
            "연속으로 두 번 칠 수 없어요. 다른 사람 차례를 기다려 주세요.",
        )
    if word in game.used_words:
        return WordChainTurnCheck(False, "duplicate", f"이미 사용한 단어예요: {word}")
    starts = game.required_starts()
    if starts and word[0] not in starts:
        return WordChainTurnCheck(
            False,
            "wrong_start",
            f"{format_wordchain_start_label(starts)}로 시작하는 단어를 입력해 주세요. "
            f"(앞 단어: {game.current_word})",
        )
    return WordChainTurnCheck(True)


def apply_wordchain_word(
    game: WordChainGame, user_id: int, user_name: str, word: str
) -> None:
    """참가자가 낸 단어를 게임 상태에 반영한다."""
    game.used_words.add(word)
    game.current_word = word
    game.last_player_id = user_id
    game.last_player_name = user_name
    game.chain_count += 1


def apply_wordchain_bot_word(game: WordChainGame, word: str) -> None:
    """봇이 낸 대답 단어를 게임 상태에 반영한다."""
    game.used_words.add(word)
    game.current_word = word
    game.last_player_id = None
    game.last_player_name = WORDCHAIN_BOT_NAME
    game.chain_count += 1


def pick_wordchain_opening_word(
    used_words: Optional[Iterable[str]] = None, *, rng=None
) -> str:
    """멀티플레이 첫 단어를 WORDCHAIN_BOT_POOL 에서 고른다."""
    used = set(used_words or ())
    candidates = [word for word in WORDCHAIN_BOT_POOL if word not in used]
    if not candidates:
        return ""
    chooser = rng.choice if rng is not None else random.choice
    return chooser(candidates)


def pick_wordchain_bot_word(
    prev_word: str,
    used_words: Iterable[str],
    *,
    pool: Optional[Sequence[str]] = None,
    rng=None,
) -> Optional[str]:
    """앞 단어에 이어 갈 수 있는, 아직 쓰지 않은 봇 대답 단어를 고른다. 없으면 None."""
    used = set(used_words or ())
    starts = allowed_start_chars(prev_word)
    source = WORDCHAIN_BOT_POOL if pool is None else tuple(pool)
    candidates = [word for word in source if word not in used and word and word[0] in starts]
    if not candidates:
        return None
    chooser = rng.choice if rng is not None else random.choice
    return chooser(candidates)


class WordChainLookupError(Exception):
    """한국어 위키백과에서 단어 존재를 확인하지 못했을 때(타임아웃·연결 오류)."""


def build_wordchain_wiki_url(word: str) -> str:
    return WIKI_SUMMARY_URL + urllib.parse.quote((word or "").strip())


def parse_wordchain_wiki_summary(status: int, payload: object) -> bool:
    """위키백과 REST summary 응답으로 실제 낱말인지 판정한다.

    HTTP 200 이고 title 또는 extract 가 있으면 standard·disambiguation 모두 인정한다.
    404 면 없는 단어(False), 그 밖의 HTTP 오류는 WordChainLookupError.
    """
    if status == 404:
        return False
    if status != 200:
        raise WordChainLookupError(f"HTTP {status}")
    if not isinstance(payload, dict):
        return False
    title = str(payload.get("title") or "").strip()
    extract = str(payload.get("extract") or "").strip()
    return bool(title or extract)


def build_wordchain_wiki_search_url(word: str) -> str:
    """한국어 위키백과 검색 API 주소. (상위 5개 검색 결과) """
    query = urllib.parse.quote((word or "").strip())
    return (
        f"{WORDCHAIN_WIKI_SEARCH_URL}?action=query&list=search"
        f"&srsearch={query}&srlimit={WORDCHAIN_WIKI_SEARCH_LIMIT}&format=json"
    )


def _normalize_wordchain_search_text(text: str) -> str:
    """검색 비교용으로 모든 공백을 지운다. (사과 주스 ↔ 사과주스)"""
    return re.sub(r"\s+", "", text or "")


def _strip_wiki_search_snippet(snippet: str) -> str:
    """검색 결과 snippet 에서 HTML 태그를 지우고 엔티티를 풀어 준다."""
    return html.unescape(re.sub(r"<[^>]+>", "", snippet or ""))


def parse_wordchain_wiki_search(payload: object, word: str) -> bool:
    """한국어 위키백과 검색 결과 상위 5개에서 단어가 실제로 쓰이는지 판정한다.

    공백을 지운 제목이 단어와 같거나(사과주스 ↔ 사과 주스), 괄호를 뺀 제목·요약
    안에 같은 낱말이 정확히 들어 있으면 인정한다. 검색 결과가 없거나 상관없으면 거절.
    """
    target = _normalize_wordchain_search_text((word or "").strip())
    if not target or not isinstance(payload, dict):
        return False
    query = payload.get("query")
    if not isinstance(query, dict):
        return False
    items = query.get("search")
    if not isinstance(items, list):
        return False
    separators = r"[\s,·/\\|:;\[\]{}<>\"'“”‘’()]+"
    for item in items[:WORDCHAIN_WIKI_SEARCH_LIMIT]:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        if title:
            # 1) 제목 전체가 같은 단어 (공백 무시: 사과주스 ↔ 사과 주스)
            if _normalize_wordchain_search_text(title) == target:
                return True
            # 2) 괄호 설명을 뺀 제목 안에 한 낱말로 정확히 들어 있는지
            title_no_parens = re.sub(r"\([^)]*\)", " ", title)
            for token in re.split(separators, title_no_parens):
                if _normalize_wordchain_search_text(token) == target:
                    return True
        # 3) HTML 태그를 지운 요약에 공백을 빼고 같은 단어가 들어 있는지
        snippet = _strip_wiki_search_snippet(str(item.get("snippet") or ""))
        if target in _normalize_wordchain_search_text(snippet):
            return True
    return False


async def fetch_wordchain_wiki_word(
    word: str, *, timeout: float = WORDCHAIN_WIKI_TIMEOUT_SECONDS
) -> bool:
    """한국어 위키백과 REST summary 로 확인하고, 404 면 검색 API로 한 번 더 확인한다."""
    url = build_wordchain_wiki_url(word)
    timeout_cfg = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(
            headers=WIKI_HEADERS, timeout=timeout_cfg
        ) as session:
            status, payload = await _fetch_wiki_json(session, url)
    except (asyncio.TimeoutError, TimeoutError) as exc:
        raise WordChainLookupError("위키백과 응답 시간 초과") from exc
    except aiohttp.ClientError as exc:
        raise WordChainLookupError(str(exc)) from exc
    if status != 404:
        return parse_wordchain_wiki_summary(status, payload)
    # 404: 정확한 제목 문서가 없으니 검색 API로 띄어쓰기·다른 표기까지 찾아 본다
    search_url = build_wordchain_wiki_search_url(word)
    search_timeout_cfg = aiohttp.ClientTimeout(
        total=min(timeout, WORDCHAIN_WIKI_SEARCH_TIMEOUT_SECONDS)
    )
    try:
        async with aiohttp.ClientSession(
            headers=WIKI_HEADERS, timeout=search_timeout_cfg
        ) as session:
            search_status, search_payload = await _fetch_wiki_json(session, search_url)
    except (asyncio.TimeoutError, TimeoutError) as exc:
        raise WordChainLookupError("위키백과 검색 응답 시간 초과") from exc
    except aiohttp.ClientError as exc:
        raise WordChainLookupError(str(exc)) from exc
    if search_status != 200:
        raise WordChainLookupError(f"HTTP {search_status}")
    return parse_wordchain_wiki_search(search_payload, word)


async def is_valid_wordchain_word(
    word: str, *, timeout: float = WORDCHAIN_WIKI_TIMEOUT_SECONDS
) -> bool:
    """내장 사전(WORDCHAIN_WORDS)에 있으면 바로 True, 없으면 위키백과로 확인한다."""
    cleaned = (word or "").strip()
    if not is_valid_wordchain_format(cleaned):
        return False
    if cleaned in WORDCHAIN_WORD_SET:
        return True
    return await fetch_wordchain_wiki_word(cleaned, timeout=timeout)


def normalize_wordchain_option(option: Optional[str]) -> Tuple[str, Optional[str]]:
    """`?끝말잇기` 인자를 (동작, 값) 으로 바꾼다.

    동작: "start"(값 multi/bot) · "end" · "status" · "join" · "leave" · "unknown"
    """
    text = (option or "").strip().lower()
    if not text or text in WORDCHAIN_START_ALIASES:
        return "start", WORDCHAIN_MODE_MULTI
    if text in WORDCHAIN_BOT_MODE_ALIASES:
        return "start", WORDCHAIN_MODE_BOT
    if text in WORDCHAIN_END_ALIASES:
        return "end", None
    if text in WORDCHAIN_STATUS_ALIASES:
        return "status", None
    if text in WORDCHAIN_JOIN_ALIASES:
        return "join", None
    if text in WORDCHAIN_LEAVE_ALIASES:
        return "leave", None
    return "unknown", None


def wordchain_turn_rule_text() -> str:
    """매 턴 시간 제한과 무효 단어 기회(기본 3번)를 안내하는 한 줄."""
    return (
        f"매 턴 {WORDCHAIN_TURN_SECONDS}초 제한! 시간 초과하면 탈락, "
        f"무효 단어는 기회 {WORDCHAIN_MAX_STRIKES}번까지 계속할 수 있어요."
    )


def build_wordchain_start_embed(game: WordChainGame) -> discord.Embed:
    mode_label = WORDCHAIN_MODE_LABELS.get(game.mode, game.mode)
    embed = discord.Embed(title=f"끝말잇기 시작 · {mode_label}", color=COLOR_PLAYING)
    turn_rule = wordchain_turn_rule_text() + "\n"
    if game.mode == WORDCHAIN_MODE_BOT:
        embed.description = (
            "2글자 이상 한글 단어를 치면 봇이 바로 답해요.\n"
            "두음법칙도 인정돼요 (예: 력 → 역).\n"
            + turn_rule
            + f"끝내려면 `{BOT_PREFIX}끝말잇기 종료`"
        )
    else:
        embed.description = (
            "2글자 이상 한글 단어로 이어 가요. 두음법칙도 인정돼요 (예: 력 → 역).\n"
            "같은 사람이 연달아 두 번 칠 수 없어요.\n"
            + turn_rule
            + f"참여: `{BOT_PREFIX}참가` · `{BOT_PREFIX}끝말잇기 참여` · "
            f"나가기: `{BOT_PREFIX}끝말잇기 나가기` · "
            f"끝내기: `{BOT_PREFIX}끝말잇기 종료`"
        )
    return embed


def build_wordchain_summary_embed(game: WordChainGame) -> discord.Embed:
    embed = discord.Embed(title="끝말잇기 종료", color=COLOR_IDLE)
    embed.add_field(
        name="모드", value=WORDCHAIN_MODE_LABELS.get(game.mode, game.mode), inline=True
    )
    embed.add_field(name="이어간 횟수", value=f"{game.chain_count}번", inline=True)
    embed.add_field(name="마지막 단어", value=game.current_word or "없음", inline=True)
    embed.add_field(name="사용 단어 수", value=f"{len(game.used_words)}개", inline=True)
    return embed


def build_wordchain_status_embed(game: WordChainGame) -> discord.Embed:
    embed = discord.Embed(title="끝말잇기 상태", color=COLOR_PLAYING)
    starts = game.required_starts()
    if game.phase == WORDCHAIN_PHASE_LOBBY:
        next_text = "모집 중 (곧 시작)"
    elif starts:
        next_text = format_wordchain_starts(starts)
    else:
        next_text = "자유롭게 첫 단어 입력"
    embed.add_field(
        name="모드", value=WORDCHAIN_MODE_LABELS.get(game.mode, game.mode), inline=True
    )
    embed.add_field(name="현재 단어", value=game.current_word or "없음", inline=True)
    embed.add_field(name="다음 시작 글자", value=next_text, inline=True)
    embed.add_field(name="이어간 횟수", value=f"{game.chain_count}번", inline=True)
    embed.add_field(name="마지막 플레이어", value=game.last_player_name or "없음", inline=True)
    embed.add_field(
        name="참가자",
        value=(
            f"{len(game.participants)}명 · 참여: `{BOT_PREFIX}참가` / "
            f"`{BOT_PREFIX}끝말잇기 참여`"
        ),
        inline=False,
    )
    chances_text = " · ".join(
        f"{game.participant_label(uid)} "
        f"{max(WORDCHAIN_MAX_STRIKES - game.strikes.get(uid, 0), 0)}/{WORDCHAIN_MAX_STRIKES}"
        for uid in sorted(game.participants)
    ) or "없음"
    embed.add_field(
        name="남은 기회",
        value=(
            f"무효 단어는 기회 {WORDCHAIN_MAX_STRIKES}번까지 · {chances_text}"
        ),
        inline=False,
    )
    return embed


# ---------------------------------------------------------------------------
# 봇 본체
# ---------------------------------------------------------------------------
class MusicBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # `?재생` 같은 접두사 명령어에 필요
        intents.voice_states = True
        super().__init__(
            command_prefix=commands.when_mentioned_or(BOT_PREFIX),
            intents=intents,
            help_command=None,
        )
        self.states: Dict[int, GuildState] = {}
        self._extract_semaphore = asyncio.Semaphore(2)
        self._temp_files: Set[str] = set()
        self._background_tasks: Set[asyncio.Task] = set()
        # Bot UI 12.3 — 검색 상위 곡의 오디오 스트림을 미리 푸는 백그라운드 태스크 (정규화 주소 → Task)
        self._prefetch_tasks: Dict[str, asyncio.Task] = {}
        # 업타임 기준 시각 (단조 시계라 시스템 시계가 바뀌어도 흔들리지 않는다)
        self.started_at: float = time.monotonic()
        # 누적 가동일수·가동시간 (.bot_status.json 에 저장되어 재시작 후에도 이어진다)
        self.first_started_at: float = DEFAULT_BOT_FIRST_STARTED_AT
        self.prior_uptime_seconds: float = 0.0
        # 마지막으로 꺼져 있던 시각·시간 (.bot_status.json 에서 읽어 채운다)
        self.status_file_path: str = STATUS_FILE_PATH
        # Bot UI 14.4: 크로스페이드 기본 3초 (0~10, .bot_status.json 에 저장되어 재시작 뒤에도 유지)
        self.crossfade_seconds: int = load_crossfade_seconds(self.status_file_path)
        # 72시간 가동 이력 파일 (.uptime_history.json · Bot UI 12.2)
        self.uptime_history_path: str = UPTIME_HISTORY_FILE_PATH
        self.last_offline_at: Optional[float] = None
        self.last_downtime_seconds: Optional[float] = None
        self._status_tracking: bool = False
        self._status_heartbeat_task: Optional[asyncio.Task] = None
        # 아침 브리핑 설정 파일 (.briefing_config.json)
        self.briefing_config_path: str = BRIEFING_CONFIG_PATH
        self._briefing_task: Optional[asyncio.Task] = None
        # 사용자별 노래 단축어 저장 파일 (.shortcuts.json)
        self.shortcuts_path: str = SHORTCUTS_FILE_PATH
        # ?업데이트 허용 사용자 저장 파일 (.update_allowed_users.json)
        self.update_allowed_users_path: str = UPDATE_ALLOWED_USERS_FILE_PATH
        # 시작 환영 메시지는 프로세스당 한 번만 보낸다 (게이트웨이 재연결 스팸 방지)
        self._startup_greeting_sent: bool = False
        # Bot UI 15.4: 새 버전 업데이트 안내도 프로세스당 한 번만 (게이트웨이 재연결 스팸 방지)
        self._update_announcement_sent: bool = False
        # JS 런타임(deno/node) 부재 경고는 프로세스당 한 번만 남긴다
        self._js_runtime_warning_logged: bool = False
        # 채널별 한글 끝말잇기 게임 상태·잠금·5초 모집 카운트다운 태스크
        self.wordchain_games: Dict[int, WordChainGame] = {}
        self._wordchain_locks: Dict[int, asyncio.Lock] = {}
        self._wordchain_lobby_tasks: Dict[int, asyncio.Task] = {}
        # 실시간 웹 대시보드 (setup_hook 에서 비동기로 시작, close() 에서 정리)
        self.web_dashboard: Optional[web_dashboard.DashboardServer] = None

    # ----- 시작 -----
    async def setup_hook(self) -> None:
        # 이전 실행의 마지막 생존/종료 시각을 먼저 읽고 새 생존 시각을 기록한다.
        self.record_startup_status()
        self.start_status_heartbeat()
        self.start_briefing_scheduler()
        try:
            await self.start_web_dashboard()
        except Exception:
            # 대시보드 문제로 봇 본체 실행을 막지 않는다
            logger.exception("웹 대시보드 시작 중 예상 못 한 오류 — 봇은 계속 실행합니다.")
        ensure_opus_loaded()
        guild_id = int(GUILD_ID_RAW) if GUILD_ID_RAW.isdigit() else None
        try:
            if guild_id:
                guild_obj = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild_obj)
                synced = await self.tree.sync(guild=guild_obj)
                logger.info("서버(%s) 슬래시 명령어 동기화 완료: %d개", guild_id, len(synced))
            else:
                synced = await self.tree.sync()
                logger.info(
                    "전역 슬래시 명령어 동기화 완료: %d개 (반영까지 최대 1시간 걸릴 수 있음)",
                    len(synced),
                )
        except Exception:
            logger.exception("슬래시 명령어 동기화 실패 — 봇은 계속 실행합니다.")

    # ----- 실시간 웹 대시보드 (web_dashboard.py) -----
    def _notify_dashboard_status(self, guild_id: Optional[int] = None) -> None:
        """Bot UI 12.4: 재생·대기열 변화를 웹 대시보드 WebSocket 클라이언트에 즉시 푸시한다.

        대시보드가 없거나 오류가 나도 재생 흐름을 막지 않도록 모든 예외를 삼킨다.
        """
        try:
            web_dashboard.schedule_status_broadcast(self, guild_id)
        except Exception:
            logger.debug("웹 대시보드 상태 푸시 예약 실패(무시)", exc_info=True)

    async def start_web_dashboard(self) -> bool:
        """실시간 웹 대시보드 서버를 시작한다. 이미 떠 있으면 다시 켜지 않는다.

        `WEB_DASHBOARD_ENABLED=0` 이면 건너뛰고, 포트 바인딩 같은 오류가 나도
        봇 본체 실행을 막지 않도록 예외를 잡아 False 만 돌려준다.
        """
        if not web_dashboard.resolve_dashboard_enabled():
            logger.info("웹 대시보드가 꺼져 있어요 (WEB_DASHBOARD_ENABLED=0).")
            return False
        server = self.web_dashboard
        if server is not None and server.is_running:
            return False
        try:
            if server is None:
                server = web_dashboard.DashboardServer(self)
                self.web_dashboard = server
            started = await server.start()
            return started
        except Exception as exc:
            logger.warning(
                "웹 대시보드를 시작하지 못했어요 — 봇은 그대로 실행합니다: %s", exc
            )
            return False

    async def stop_web_dashboard(self) -> None:
        """대시보드 서버를 정리한다 (close() · restart_after_update() 생명주기)."""
        server = self.web_dashboard
        if server is None:
            return
        try:
            await server.stop()
        except Exception:
            logger.debug("웹 대시보드 종료 중 오류(무시)", exc_info=True)

    def log_missing_js_runtime_warning(self) -> bool:
        """yt-dlp 가 쓸 JS 런타임(deno/node)이 없으면 Termux 로그에 한 번만 경고한다."""
        if self._js_runtime_warning_logged:
            return False
        if detect_ytdlp_js_runtime() is not None:
            return False
        self._js_runtime_warning_logged = True
        logger.warning(
            'JS 런타임(deno/node)이 없어요. 유튜브 403/포맷 오류 방지를 위해 실행 권장: '
            'pip install -U "yt-dlp[default]" && pkg install -y nodejs'
        )
        return True

    async def on_ready(self) -> None:
        logger.info("로그인 완료: %s (ID: %s)", self.user, getattr(self.user, "id", "?"))
        self.log_missing_js_runtime_warning()
        try:
            await self.change_presence(
                status=discord.Status.online,
                activity=discord.Activity(type=discord.ActivityType.listening, name="/재생"),
            )
        except Exception:
            logger.exception("상태 메시지 변경 실패")
        await self.send_startup_greeting()
        try:
            await self.send_update_announcement()
        except Exception:
            logger.debug("업데이트 안내 처리 중 오류(무시)", exc_info=True)

    async def send_update_announcement(self) -> bool:
        """`VERSION` 이 마지막으로 안내한 버전(`.bot_status.json` 의 `announced_version`)과 다르면
        `Bot UI v15.4 업데이트 안내` 임베드를 소식 알림 채널에 한 번 보낸다 (Bot UI 15.4).

        - `?업데이트` · 웹 `업데이트` → 재시작 → `on_ready` 에서 이 함수가 불린다.
        - 같은 버전은 두 번 올리지 않는다 (`announced_version` 에 기록).
        - 알림 채널이 없으면 조용히 건너뛰고, 실패해도 예외를 밖으로 던지지 않는다.
        """
        if getattr(self, "_update_announcement_sent", False):
            return False
        self._update_announcement_sent = True
        try:
            version = str(load_bot_ui_version() or "").strip()
            if not version:
                return False
            status_path = getattr(self, "status_file_path", None) or STATUS_FILE_PATH
            if extract_announced_version(read_status_record(status_path)) == version:
                return False
            entry = None
            try:
                for item in web_dashboard.load_changelog_entries():
                    if str(item.get("version") or "").strip() == version:
                        entry = item
                        break
            except Exception:
                entry = None
            try:
                embed = web_dashboard.build_update_announcement_embed(version, entry)
            except Exception:
                logger.debug("업데이트 안내 임베드를 만들지 못했어요", exc_info=True)
                return False
            try:
                channels = await web_dashboard.collect_notice_discord_channels(self)
            except Exception:
                channels = []
            if not channels:
                logger.debug("업데이트 안내를 보낼 디스코드 채널이 없어 건너뜁니다.")
                return False
            sent = 0
            for channel in channels:
                send = getattr(channel, "send", None)
                if not callable(send):
                    continue
                try:
                    result = send(embed=embed)
                    if inspect.isawaitable(result):
                        await asyncio.wait_for(
                            result, timeout=web_dashboard.NOTICE_DISCORD_TIMEOUT_SECONDS
                        )
                    sent += 1
                except Exception as exc:
                    logger.warning(
                        "업데이트 안내 전송 실패(%s): %s",
                        getattr(channel, "id", "?"),
                        safe_plain_text(str(exc), 80),
                    )
            if sent <= 0:
                return False
            save_announced_version(version, status_path)
            return True
        except Exception:
            logger.debug("업데이트 안내 처리 중 오류(무시)", exc_info=True)
            return False

    # ----- 상태 -----
    def get_state(self, guild_id: int) -> GuildState:
        state = self.states.get(guild_id)
        if state is None:
            state = GuildState(guild_id)
            self.states[guild_id] = state
        return state

    # ----- Bot UI 14.4: 크로스페이드 (삼성 뮤직풍 실시간 PCM 크로스페이드) -----
    def get_crossfade_seconds(self) -> int:
        return clamp_crossfade_seconds(
            getattr(self, "crossfade_seconds", CROSSFADE_DEFAULT_SECONDS),
            CROSSFADE_DEFAULT_SECONDS,
        )

    def set_crossfade_seconds(
        self, seconds: object, *, persist: bool = True, path: Optional[str] = None
    ) -> int:
        """크로스페이드 초(0~10)를 저장하고 재생 중인 곡에도 바로 반영한다."""
        value = clamp_crossfade_seconds(seconds, self.get_crossfade_seconds())
        self.crossfade_seconds = value
        if persist:
            target = path or getattr(self, "status_file_path", None) or STATUS_FILE_PATH
            save_crossfade_seconds(value, target)
        # 0(끔)으로 바꾸면 아직 페이드가 시작되지 않은 예약(prefetch)을 정리한다
        for state in list(getattr(self, "states", {}).values()):
            session = getattr(state, "crossfade_session", None)
            if (
                value <= 0
                and session is not None
                and not getattr(session, "fade_started", False)
            ):
                self.cancel_crossfade(state, restore=False)
        # 0 보다 큰 값으로 바꿨는데 감시 세션이 없으면 재생 중인 곡부터 바로 켠다
        if value > 0:
            for guild_id in list(getattr(self, "states", {}).keys()):
                try:
                    self._ensure_crossfade_session(guild_id)
                except Exception:
                    logger.debug("크로스페이드 감시 재개 오류(무시)", exc_info=True)
        return value

    async def handle_crossfade(
        self, ctx: commands.Context, seconds: Optional[int]
    ) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버(길드)에서만 사용할 수 있는 명령어예요.")
            return
        if seconds is None:
            current = self.get_crossfade_seconds()
            await safe_send(
                ctx,
                f"🎧 현재 크로스페이드: **{format_crossfade_label(current)}** — "
                "곡이 바뀔 때 다음 노래를 미리 겹쳐 부드럽게 전환해요. "
                "(`?크로스페이드 0~10`)",
            )
            return
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            await safe_send(ctx, f"❌ 크로스페이드는 {CROSSFADE_RANGE_ERROR}")
            return
        applied = self.set_crossfade_seconds(
            clamp_crossfade_seconds(seconds, self.get_crossfade_seconds())
        )
        self._notify_dashboard_status(getattr(guild, "id", None))
        if applied <= 0:
            await safe_send(
                ctx,
                "🎧 크로스페이드를 **끔**으로 설정했어요. "
                "(곡이 끝나면 바로 다음 곡으로 넘어가요)",
            )
        else:
            await safe_send(
                ctx,
                f"🎧 크로스페이드를 **{applied}초**로 설정했어요. "
                f"곡이 끝나기 {applied}초 전부터 다음 노래를 겹쳐 부드럽게 전환해요.",
            )

    @staticmethod
    def _reset_track_for_repeat(track: Track) -> Track:
        """반복 재생으로 다시 대기열에 넣기 전 직통 스트림 재시도 상태를 초기화한다."""
        track.direct_attempted = False
        track.direct_retry_count = 0
        if isinstance(getattr(track, "direct_failed_clients", None), list):
            track.direct_failed_clients.clear()
        track.cache_refresh_attempted = False
        if getattr(track, "seek_seconds", 0):
            track.seek_seconds = 0
        return track

    def _clone_track_for_repeat_crossfade(self, track: Track) -> Track:
        clone = replace(track)
        clone.http_headers = dict(track.http_headers or {})
        clone.direct_failed_clients = []
        clone.direct_attempted = False
        clone.direct_retry_count = 0
        clone.cache_refresh_attempted = False
        clone.seek_seconds = 0
        return clone

    def cancel_crossfade(
        self,
        state: GuildState,
        *,
        restore: bool = True,
        only_before_fade: bool = False,
    ) -> None:
        """진행 중인 크로스페이드 감시·예약 소스를 정리한다.

        restore=True  → 페이드 시작 때 대기열에서 꺼내 둔 다음 곡을 대기열 맨 앞으로 되돌린다
        restore=False → 되돌리지 않고 임시 파일만 정리한다 (정지·나가기처럼 대기열을 비울 때)
        only_before_fade=True → 이미 페이드가 시작된 전환은 건드리지 않는다
        """
        session = getattr(state, "crossfade_session", None)
        if session is None:
            return
        if only_before_fade and getattr(session, "fade_started", False):
            return
        state.crossfade_session = None
        session.cancelled = True
        session.finished = True
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        for task in (session.task, session.prefetch_task):
            if task is not None and not task.done() and task is not current_task:
                try:
                    task.cancel()
                except Exception:
                    pass
        session.task = None
        session.prefetch_task = None
        if not session.fade_started:
            prepared = session.prepared_source
            session.prepared_source = None
            session.incoming_raw = None
            session.prepared_ready = False
            if prepared is not None:
                self._cleanup_source(prepared)
        elif session.fade_source is not None:
            # 페이드가 시작된 뒤라면 실제 소스 정리는 _cleanup_source(current_source) 가 맡는다
            session.fade_source = None
        if session.popped and not session.handoff_done:
            candidate = session.candidate_track
            session.popped = False
            if candidate is not None:
                if restore:
                    try:
                        state.queue.appendleft(candidate)
                    except Exception:
                        pass
                    # Bot UI 16.4: 대기열 #1 으로 되돌아온 후보도 바로 미리 풀기 대상이다
                    try:
                        self._prefetch_queue_head_now(getattr(session, "guild_id", None), state)
                    except Exception:
                        pass
                else:
                    self._cleanup_track(candidate)
        session.candidate_track = None

    def _start_crossfade_watch(
        self,
        guild,
        state: GuildState,
        track: Optional[Track],
        raw_source: Optional[discord.AudioSource],
        token: int,
        token_holder: List[int],
    ) -> Optional[CrossfadeSession]:
        """새 곡 재생 시작 시 크로스페이드 감시 세션을 만든다 (필요 없으면 None)."""
        if self.get_crossfade_seconds() <= 0:
            return None
        if track is None or raw_source is None:
            return None
        if getattr(track, "is_live", False):
            return None
        duration = getattr(track, "duration", None)
        if duration is None or isinstance(duration, bool):
            return None
        try:
            duration_value = float(duration)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(duration_value) or duration_value <= 0:
            return None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        old = getattr(state, "crossfade_session", None)
        if old is not None:
            self.cancel_crossfade(state, restore=False)
        session = CrossfadeSession(
            guild_id=int(getattr(guild, "id", 0) or 0),
            outgoing_track=track,
            outgoing_token=int(token),
            outgoing_raw=raw_source,
            token_holder=token_holder,
            loop=loop,
            guild=guild,
        )
        state.crossfade_session = session
        try:
            session.task = loop.create_task(
                self._crossfade_watch_loop(guild, state, session)
            )
            self._track_background_task(session.task)
        except Exception:
            state.crossfade_session = None
            return None
        return session

    def _ensure_crossfade_session(self, guild_id: int) -> Optional[CrossfadeSession]:
        if self.get_crossfade_seconds() <= 0:
            return None
        state = self.get_state(guild_id)
        if getattr(state, "crossfade_session", None) is not None:
            return state.crossfade_session
        guild = self.get_guild(guild_id)
        if guild is None:
            return None
        vc = getattr(guild, "voice_client", None)
        if vc is None or not vc.is_connected():
            return None
        if not (vc.is_playing() or vc.is_paused()):
            return None
        track = state.current
        raw = getattr(state, "current_raw_source", None)
        if track is None or raw is None:
            return None
        holder = getattr(state, "token_holder", None)
        if not isinstance(holder, list) or not holder:
            holder = [int(getattr(state, "token", 0) or 0)]
            state.token_holder = holder
        return self._start_crossfade_watch(guild, state, track, raw, state.token, holder)

    def _pick_crossfade_candidate(
        self, state: GuildState, outgoing_track: Track
    ) -> Tuple[Optional[Track], bool, bool]:
        """다음 곡 후보를 고른다 — (track, 대기열에서 뺄지, 반복 복사본인지)."""
        repeat = getattr(state, "repeat", RepeatMode.OFF)
        if repeat == RepeatMode.ONE:
            return self._clone_track_for_repeat_crossfade(outgoing_track), False, True
        try:
            queue = state.queue
            first = queue[0] if len(queue) > 0 else None
        except Exception:
            first = None
        if first is not None:
            return first, True, False
        if repeat == RepeatMode.ALL:
            return self._clone_track_for_repeat_crossfade(outgoing_track), False, True
        return None, False, False

    async def _crossfade_watch_loop(
        self, guild, state: GuildState, session: CrossfadeSession
    ) -> None:
        """재생 중 곡의 남은 시간을 감시해 prefetch·페이드 시작을 예약한다.

        Bot UI 17.4: 남은 시간을 벽시계가 아니라 실제 내보낸 PCM 프레임 시계(PlaybackClock)로
        잰다. 곡 후반의 CPU 지연으로 벽시계가 앞서가면 곡이 끝나기도 전에 다음 곡을 겹쳐
        부르게 되므로, 프레임 시계로 '진짜 남은 오디오'를 기준으로 예약한다.
        프레임 시계가 없는 상태(구 단위 테스트 등)에서만 예전처럼 벽시계를 쓴다.
        """
        try:
            now0 = time.monotonic()
            started_at = getattr(state, "current_started_at", None)
            try:
                wall_elapsed = (
                    max(0.0, now0 - float(started_at))
                    if started_at is not None
                    else 0.0
                )
            except (TypeError, ValueError):
                wall_elapsed = 0.0
            last = now0
            while True:
                await asyncio.sleep(CROSSFADE_POLL_INTERVAL_SECONDS)
                if (
                    session.cancelled
                    or session.finished
                    or getattr(state, "crossfade_session", None) is not session
                ):
                    return
                if (
                    state.token != session.outgoing_token
                    or state.current is not session.outgoing_track
                ):
                    return
                vc = getattr(guild, "voice_client", None)
                if vc is None or not vc.is_connected():
                    return
                now = time.monotonic()
                if vc.is_paused():
                    last = now
                    continue
                clock = getattr(state, "playback_clock", None)
                if isinstance(clock, PlaybackClock):
                    # Bot UI 17.4: 실제로 내보낸 프레임 기준 경과 (일시정지 중엔 read()가 없어 멈춰 있다)
                    active_elapsed = max(0.0, float(clock.elapsed()))
                else:
                    wall_elapsed += max(0.0, now - last)
                    active_elapsed = wall_elapsed
                last = now
                duration = getattr(session.outgoing_track, "duration", None)
                try:
                    duration_value = float(duration)
                except (TypeError, ValueError):
                    return
                remaining = duration_value - active_elapsed
                if remaining <= -1.5:
                    return  # 곡이 끝나면 after 콜백이 advance() 를 부른다
                fade_seconds = self.get_crossfade_seconds()
                if fade_seconds <= 0:
                    continue
                lead_seconds = crossfade_prefetch_lead_seconds(fade_seconds)
                # 1) 끝나기 max(crossfade + 6, 10)초 전: 다음 곡 소스를 백그라운드로 준비한다
                if (
                    not session.prefetch_started
                    and not session.prefetch_failed
                    and session.prepared_source is None
                    and remaining <= lead_seconds
                ):
                    candidate, from_queue, repeat_copy = (
                        self._pick_crossfade_candidate(state, session.outgoing_track)
                    )
                    if candidate is not None:
                        session.prefetch_started = True
                        session.candidate_track = candidate
                        session.from_queue = from_queue
                        session.repeat_copy = repeat_copy
                        session.prefetch_started_at = time.monotonic()
                        session.prefetch_remaining_at_start = max(0.0, remaining)
                        logger.info(
                            "크로스페이드 프리페치 시작 [prefetch_start] remaining_s=%.1f lead_s=%.1f fade_s=%s: %s",
                            max(0.0, remaining),
                            lead_seconds,
                            fade_seconds,
                            safe_title(getattr(candidate, "title", ""), 50),
                        )
                        session.prefetch_task = asyncio.create_task(
                            self._prepare_crossfade_candidate(guild, state, session)
                        )
                        self._track_background_task(session.prefetch_task)
                # 2) 페이드 시작 시각(남은 crossfade 초)을 넘겼는데 아직 준비가 안 됐다면 한 번 경고한다
                if (
                    remaining <= fade_seconds
                    and not session.prepared_ready
                    and not session.fade_started
                    and not session.fade_wait_logged
                ):
                    session.fade_wait_logged = True
                    logger.warning(
                        "크로스페이드 준비 지연 [fade_wait] remaining_s=%.1f fade_s=%s resolve_ms=%.0f prebuffer_ms=%.0f prefetch_started=%s",
                        max(0.0, remaining),
                        fade_seconds,
                        session.prefetch_resolve_ms,
                        session.prefetch_prebuffer_ms,
                        session.prefetch_started,
                    )
                # 3) 끝나기 crossfade 초 전 & 준비 완료: 실제 페이드를 시작한다
                if (
                    remaining <= fade_seconds
                    and session.prepared_ready
                    and session.prepared_source is not None
                    and not session.fade_started
                ):
                    started = await self._begin_crossfade(
                        guild, state, session, remaining, fade_seconds
                    )
                    if started:
                        return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("크로스페이드 감시 루프 오류(무시)", exc_info=True)

    async def _prepare_crossfade_candidate(
        self, guild, state: GuildState, session: CrossfadeSession
    ) -> None:
        """다음 곡 소스를 백그라운드에서 미리 해석·선버퍼링한다 (재생 스레드 비차단).

        Bot UI 15.1: 단계별 소요 시간(resolve_ms · prebuffer_ms · total_ms)을 로그로 남기고
        CrossfadeSession 에도 기록해 Termux 에서 전환 지연의 원인을 바로 확인할 수 있다.
        """
        track = session.candidate_track
        if track is None:
            return
        started_at = session.prefetch_started_at
        if started_at is None:
            started_at = time.monotonic()
            session.prefetch_started_at = started_at
        title = getattr(track, "title", "?")
        timing: Dict[str, object] = {
            "resolve_ms": 0.0,
            "prebuffer_ms": 0.0,
            "source_kind": "",
        }
        source: Optional[discord.AudioSource] = None
        try:
            source = await self._build_crossfade_track_source(track, timing=timing)
        except asyncio.CancelledError:
            if source is not None:
                self._cleanup_source(source)
            raise
        except Exception:
            logger.debug(
                "크로스페이드 다음 곡 준비 실패(무시): %s",
                title,
                exc_info=True,
            )
            source = None
        resolve_ms = float(timing.get("resolve_ms") or 0.0)
        prebuffer_ms = float(timing.get("prebuffer_ms") or 0.0)
        source_kind = str(timing.get("source_kind") or "")
        session.prefetch_resolve_ms = resolve_ms
        session.prefetch_prebuffer_ms = prebuffer_ms
        session.prefetch_source_kind = source_kind
        if session.cancelled or getattr(state, "crossfade_session", None) is not session:
            if source is not None:
                self._cleanup_source(source)
            return
        total_ms = max(0.0, (time.monotonic() - started_at) * 1000.0)
        session.prefetch_total_ms = total_ms
        if source is None:
            session.prefetch_failed = True
            session.prefetch_started = False
            session.candidate_track = None
            session.from_queue = False
            session.repeat_copy = False
            logger.info(
                "크로스페이드 프리페치 실패 [prefetch_failed] resolve_ms=%.0f prebuffer_ms=%.0f total_ms=%.0f: %s",
                resolve_ms,
                prebuffer_ms,
                total_ms,
                safe_title(title, 50),
            )
            return
        ready_at = time.monotonic()
        session.prefetch_ready_at = ready_at
        remaining_at_start = session.prefetch_remaining_at_start
        remaining_text = "?"
        if remaining_at_start is not None:
            remaining_now = max(0.0, float(remaining_at_start) - (ready_at - started_at))
            remaining_text = f"{remaining_now:.1f}"
        session.prepared_source = source
        session.incoming_raw = source
        session.prepared_ready = True
        logger.info(
            "크로스페이드 프리페치 준비 완료 [prefetch_ready] resolve_ms=%.0f prebuffer_ms=%.0f total_ms=%.0f remaining_s=%s source=%s: %s",
            resolve_ms,
            prebuffer_ms,
            total_ms,
            remaining_text,
            source_kind or "?",
            safe_title(title, 50),
        )

    async def _build_crossfade_track_source(
        self, track: Track, timing: Optional[Dict[str, object]] = None
    ) -> Optional[discord.AudioSource]:
        """advance() 의 직통 스트림(→파이프 폴백) 경로를 재사용해 다음 곡 소스를 만든다.

        Bot UI 15.1: 스트림 해석(resolve_ms)과 선버퍼링(prebuffer_ms) 시간을 따로 잰다.
        무거운 작업은 모두 asyncio.to_thread / 백그라운드 리더 스레드에서 돌아
        오디오 재생 스레드를 막지 않는다. 이미 유효한 stream_url 이 있으면 다시 해석하지 않는다.
        """
        stats = timing if isinstance(timing, dict) else {}
        stats.setdefault("resolve_ms", 0.0)
        stats.setdefault("prebuffer_ms", 0.0)
        stats.setdefault("source_kind", "")

        async def _resolve_timed(awaitable):
            started = time.perf_counter()
            try:
                return await awaitable
            finally:
                stats["resolve_ms"] = float(stats.get("resolve_ms") or 0.0) + (
                    time.perf_counter() - started
                ) * 1000.0

        async def _prebuffer_timed(target):
            started = time.perf_counter()
            try:
                return await asyncio.to_thread(target.prebuffer)
            finally:
                stats["prebuffer_ms"] = float(stats.get("prebuffer_ms") or 0.0) + (
                    time.perf_counter() - started
                ) * 1000.0

        if track.needs_stream_resolution:
            await _resolve_timed(self.resolve_track_stream(track))
        raw_source: Optional[discord.AudioSource] = None
        if track.local_path:
            ffmpeg_source = discord.FFmpegPCMAudio(
                track.local_path,
                before_options=build_ffmpeg_before_options(
                    track.http_headers, local_path=track.local_path
                ),
                options=FFMPEG_OPTIONS,
            )
            wrapped = PrebufferedAudioSource(ffmpeg_source)
            buffered = await _prebuffer_timed(wrapped)
            if buffered <= 0:
                wrapped.cleanup()
                return None
            raw_source = wrapped
            stats["source_kind"] = "local"
        else:
            stream_url = (track.stream_url or "").strip()
            direct_headers = dict(track.http_headers or {})
            direct_client = (
                track.stream_player_client or get_last_working_player_client()
            )
            if (
                not track.direct_attempted
                and not is_http_stream_url(stream_url)
                and track.webpage_url
            ):
                try:
                    async with self._extract_semaphore:
                        direct_result = await _resolve_timed(
                            asyncio.to_thread(
                                self._extract_direct_stream_sync,
                                track.webpage_url,
                            )
                        )
                except Exception:
                    logger.debug(
                        "크로스페이드 직통 스트림 추출 예외(무시)", exc_info=True
                    )
                    direct_result = None
                if direct_result is not None:
                    stream_url = direct_result.url
                    direct_headers = direct_result.http_headers
                    direct_client = direct_result.player_client
                    track.stream_url = stream_url
                    track.http_headers = direct_headers
                    track.stream_player_client = direct_client
                    track.stream_from_cache = direct_result.from_cache
            if not track.direct_attempted and is_http_stream_url(stream_url):
                direct_source: Optional[DirectStreamAudioSource] = None
                try:
                    direct_source = DirectStreamAudioSource(
                        stream_url,
                        http_headers=direct_headers,
                        player_client=direct_client,
                    )
                except Exception:
                    logger.debug(
                        "크로스페이드 직통 스트림 소스 생성 실패 — 파이프로 폴백",
                        exc_info=True,
                    )
                    direct_source = None
                if direct_source is not None:
                    buffered = await _prebuffer_timed(direct_source)
                    if buffered > 0:
                        raw_source = direct_source
                        stats["source_kind"] = "direct"
                        remember_working_player_client(direct_client)
                    else:
                        direct_source.cleanup()
                        if track.webpage_url:
                            invalidate_cached_direct_stream_result(track.webpage_url)
                        forget_working_player_client(direct_client)
                        if (
                            direct_client is not None
                            and direct_client not in track.direct_failed_clients
                        ):
                            track.direct_failed_clients.append(direct_client)
                        track.direct_attempted = True
            if raw_source is None and track.webpage_url:
                used_client = track.pipe_player_client
                if used_client is None:
                    remembered = get_last_working_player_client()
                    used_client = (
                        remembered
                        if remembered in PIPE_PLAYER_CLIENT_SEQUENCE
                        else PIPE_PLAYER_CLIENT_SEQUENCE[0]
                    )
                track.pipe_player_client = used_client
                pipe_source = PipedYTDLSource(
                    track.webpage_url, player_client=used_client
                )
                buffered = await _prebuffer_timed(pipe_source)
                if buffered > 0:
                    raw_source = pipe_source
                    stats["source_kind"] = "pipe"
                    remember_working_player_client(used_client)
                else:
                    pipe_source.cleanup()
                    return None
            if raw_source is None and track.stream_url:
                try:
                    ffmpeg_source = discord.FFmpegPCMAudio(
                        track.stream_url,
                        before_options=build_ffmpeg_before_options(
                            track.http_headers
                        ),
                        options=FFMPEG_OPTIONS,
                    )
                except Exception:
                    logger.debug("크로스페이드 ffmpeg 폴백 생성 실패", exc_info=True)
                    ffmpeg_source = None
                if ffmpeg_source is not None:
                    wrapped = PrebufferedAudioSource(ffmpeg_source)
                    buffered = await _prebuffer_timed(wrapped)
                    if buffered <= 0:
                        wrapped.cleanup()
                        return None
                    raw_source = wrapped
                    stats["source_kind"] = "ffmpeg"
        if raw_source is None:
            return None
        start_reader = getattr(raw_source, "start_background_reader", None)
        if callable(start_reader):
            start_reader()
        return raw_source

    def _discard_crossfade_prepared(self, session: CrossfadeSession) -> None:
        """검증 실패(대기열 변경 등)로 준비해 둔 소스를 버리고 다시 예약할 수 있게 되돌린다."""
        prepared = session.prepared_source
        session.prepared_source = None
        session.incoming_raw = None
        session.prepared_ready = False
        if prepared is not None:
            self._cleanup_source(prepared)
        session.candidate_track = None
        session.from_queue = False
        session.repeat_copy = False
        session.popped = False
        session.prefetch_started = False
        session.prefetch_failed = False

    async def _begin_crossfade(
        self,
        guild,
        state: GuildState,
        session: CrossfadeSession,
        remaining_seconds: float,
        fade_seconds: int,
    ) -> bool:
        """끝나기 crossfade 초 전 — 준비된 다음 곡을 현재 소스에 끼워 실시간 믹싱을 시작한다."""
        async with state.lock:
            if (
                session.cancelled
                or session.finished
                or getattr(state, "crossfade_session", None) is not session
            ):
                return False
            if (
                state.token != session.outgoing_token
                or state.current is not session.outgoing_track
            ):
                return False
            candidate = session.candidate_track
            prepared = session.prepared_source
            if candidate is None or prepared is None or not session.prepared_ready:
                return False
            vc = getattr(guild, "voice_client", None)
            if vc is None or not vc.is_connected():
                return False
            if session.from_queue:
                queue = state.queue
                if len(queue) == 0 or queue[0] is not candidate:
                    self._discard_crossfade_prepared(session)
                    return False
            else:
                if state.repeat not in (RepeatMode.ONE, RepeatMode.ALL):
                    self._discard_crossfade_prepared(session)
                    return False
            transformer = state.current_source
            if not isinstance(transformer, discord.PCMVolumeTransformer):
                current_source = getattr(vc, "source", None)
                if isinstance(current_source, discord.PCMVolumeTransformer):
                    transformer = current_source
                else:
                    self._discard_crossfade_prepared(session)
                    return False
            outgoing_raw = session.outgoing_raw
            if outgoing_raw is None:
                self._discard_crossfade_prepared(session)
                return False
            if session.from_queue:
                state.queue.popleft()
                session.popped = True
                session.append_outgoing_on_handoff = (
                    state.repeat == RepeatMode.ALL
                )
            fade_source = CrossfadeAudioSource(
                outgoing_raw,
                prepared,
                remaining_seconds=max(0.05, remaining_seconds),
                fade_seconds=fade_seconds,
                on_handoff=lambda src, ok, sec, s=session: (
                    self._crossfade_handoff_from_thread(s, ok, sec)
                ),
            )
            session.fade_source = fade_source
            session.prepared_source = None
            session.prepared_ready = False
            session.incoming_raw = prepared
            session.fade_started = True
            transformer.original = fade_source
            logger.info(
                "크로스페이드 시작 (남은 %.1fs · 페이드 %s초): %s → %s",
                max(0.0, float(remaining_seconds or 0.0)),
                fade_seconds,
                safe_title(getattr(session.outgoing_track, "title", ""), 40),
                safe_title(getattr(candidate, "title", ""), 40),
            )
            self._notify_dashboard_status(session.guild_id)
            return True

    def _reset_playback_clock_for_handoff(
        self, session: CrossfadeSession, incoming_seconds: float
    ) -> None:
        """Bot UI 17.4: 크로스페이드 인계가 끝난 바로 그 프레임에서 다음 곡의 재생 시계를 다시 잡는다.

        다음 곡은 페이드 구간에 이미 `incoming_seconds` 만큼 섞여 나갔으므로 그 값에서 시작해
        이후 read() 프레임을 이어 센다. 오디오 스레드에서 바로 부르므로 벽시계·이벤트 루프
        지연 없이 정확히 그 지점부터 다음 곡 위치가 0.00초로 맞는다.
        """
        try:
            states = getattr(self, "states", None) or {}
            state = states.get(session.guild_id)
            if (
                state is None
                or session.cancelled
                or session.finished
                or getattr(state, "crossfade_session", None) is not session
                or state.token != session.outgoing_token
                or state.current is not session.outgoing_track
            ):
                return
            clock = getattr(state, "playback_clock", None)
            if isinstance(clock, PlaybackClock):
                clock.reset(incoming_seconds)
        except Exception:
            logger.debug("크로스페이드 인계 재생 시계 초기화 오류(무시)", exc_info=True)

    def _crossfade_handoff_from_thread(
        self, session: CrossfadeSession, handed_off: bool, incoming_seconds: float
    ) -> None:
        try:
            if handed_off:
                self._reset_playback_clock_for_handoff(session, incoming_seconds)
            loop = session.loop
            if loop is None or loop.is_closed():
                return
            asyncio.run_coroutine_threadsafe(
                self._complete_crossfade_handoff(session, handed_off, incoming_seconds),
                loop,
            )
        except Exception:
            logger.exception("크로스페이드 인계 콜백 처리 실패")

    async def _complete_crossfade_handoff(
        self, session: CrossfadeSession, handed_off: bool, incoming_seconds: float
    ) -> None:
        """오디오 스레드가 인계를 마치면 NOW PLAYING·대기열·토큰·대시보드를 갱신한다."""
        guild = getattr(session, "guild", None) or self.get_guild(session.guild_id)
        if guild is None:
            return
        state = self.get_state(session.guild_id)
        if session.cancelled or session.finished:
            return
        async with state.lock:
            if session.cancelled or session.finished:
                return
            if getattr(state, "crossfade_session", None) is not session:
                return
            if (
                state.token != session.outgoing_token
                or state.current is not session.outgoing_track
            ):
                return
            candidate = session.candidate_track
            incoming = session.incoming_raw
            if candidate is None or incoming is None:
                return
            vc = getattr(guild, "voice_client", None)
            if not handed_off:
                self._abort_crossfade_handoff(guild, state, session, candidate, incoming)
                return
            transformer = state.current_source
            if not isinstance(transformer, discord.PCMVolumeTransformer):
                current_source = getattr(vc, "source", None)
                if isinstance(current_source, discord.PCMVolumeTransformer):
                    transformer = current_source
            if isinstance(transformer, discord.PCMVolumeTransformer):
                transformer.original = incoming
            if session.fade_source is not None:
                try:
                    session.fade_source.detach()
                except Exception:
                    pass
            outgoing = session.outgoing_track
            if session.from_queue:
                if state.repeat == RepeatMode.ALL:
                    self._reset_track_for_repeat(outgoing)
                    state.queue.append(outgoing)
                else:
                    self._cleanup_track(outgoing)
            # repeat_copy: 원본과 복사본이 같은 임시 파일(local_path)을 공유하므로 파일은 지우지 않는다
            session.handoff_done = True
            session.finished = True
            session.candidate_track = None
            state.crossfade_session = None
            state.current = candidate
            state.current_raw_source = incoming
            try:
                played_seconds = max(0.0, float(incoming_seconds or 0.0))
            except (TypeError, ValueError):
                played_seconds = 0.0
            state.current_started_at = time.monotonic() - played_seconds
            state.token += 1
            new_token = state.token
            holder = session.token_holder
            if isinstance(holder, list) and holder:
                holder[0] = new_token
            else:
                holder = [new_token]
            state.token_holder = holder
            outgoing_raw = session.outgoing_raw
            if outgoing_raw is not None and outgoing_raw is not incoming:
                try:
                    asyncio.get_running_loop().run_in_executor(
                        None, self._cleanup_source, outgoing_raw
                    )
                except Exception:
                    pass
            logger.info(
                "크로스페이드 인계 완료 (다음 곡 %.1fs 재생됨): %s",
                played_seconds,
                safe_title(getattr(candidate, "title", ""), 50),
            )
            self.request_player_update(state, create_if_missing=True)
            self._notify_dashboard_status(session.guild_id)
            self._start_crossfade_watch(
                guild, state, candidate, incoming, new_token, holder
            )

    def _abort_crossfade_handoff(
        self,
        guild,
        state: GuildState,
        session: CrossfadeSession,
        candidate: Track,
        incoming: discord.AudioSource,
    ) -> None:
        """페이드 중이던 다음 곡이 먼저 끝났을 때 — 원래 소스로 되돌리고 다음 곡을 복원한다."""
        vc = getattr(guild, "voice_client", None)
        transformer = state.current_source
        if not isinstance(transformer, discord.PCMVolumeTransformer):
            current_source = getattr(vc, "source", None)
            if isinstance(current_source, discord.PCMVolumeTransformer):
                transformer = current_source
        if (
            isinstance(transformer, discord.PCMVolumeTransformer)
            and session.outgoing_raw is not None
        ):
            transformer.original = session.outgoing_raw
        if session.fade_source is not None:
            try:
                session.fade_source.detach()
            except Exception:
                pass
        if session.popped and session.from_queue:
            try:
                state.queue.appendleft(candidate)
            except Exception:
                pass
            session.popped = False
        self._cleanup_source(incoming)
        session.cancelled = True
        session.finished = True
        session.candidate_track = None
        state.crossfade_session = None
        logger.warning(
            "크로스페이드 중 다음 곡 스트림이 먼저 끝나 페이드를 취소했어요: %s",
            safe_title(getattr(candidate, "title", ""), 50),
        )
        self._notify_dashboard_status(session.guild_id)

    # ----- 임시 오디오 파일 -----
    def _register_temp_file(self, path: str) -> None:
        if path:
            self._temp_files.add(path)

    def _cleanup_track(self, track: Optional[Track]) -> None:
        if track is None or not track.local_path:
            return
        remove_local_file(track.local_path)
        self._temp_files.discard(track.local_path)

    def _cleanup_tracks(self, tracks: Iterable[Optional[Track]]) -> None:
        for track in tracks:
            self._cleanup_track(track)

    @staticmethod
    def _cleanup_source(source: Optional[discord.AudioSource]) -> None:
        """재생 중인 오디오 소스(파이프의 yt-dlp·ffmpeg 프로세스 포함)를 정리한다."""
        if source is None:
            return
        cleanup = getattr(source, "cleanup", None)
        if callable(cleanup):
            try:
                cleanup()
            except Exception:
                logger.debug("오디오 소스 정리 중 오류(무시)", exc_info=True)

    def cleanup_all_temp_files(self) -> None:
        for path in list(self._temp_files):
            remove_local_file(path)
        self._temp_files.clear()

    async def close(self) -> None:
        await self.stop_web_dashboard()
        for state in self.states.values():
            self.cancel_pending_player_update(state)
            self.cancel_crossfade(state, restore=False)
            self._cleanup_source(state.current_source)
            state.current_source = None
        if self._briefing_task is not None and not self._briefing_task.done():
            self._briefing_task.cancel()
        for task in list(self._wordchain_lobby_tasks.values()):
            if not task.done():
                task.cancel()
        self._wordchain_lobby_tasks.clear()
        for game in list(self.wordchain_games.values()):
            game.cancel_turn_task()
        for task in list(self._background_tasks):
            if not task.done():
                task.cancel()
        self._background_tasks.clear()
        try:
            self.cleanup_all_temp_files()
        finally:
            if self._status_tracking:
                self.mark_clean_shutdown()
            await super().close()

    # ----- 유튜브 검색/추출 -----
    def _extract_info_sync(
        self, target: str, options: Optional[dict] = None, *, remember_client: bool = False
    ):
        def attempt(options: dict):
            with yt_dlp.YoutubeDL(options) as ydl:
                return ydl.extract_info(target, download=False)

        return run_with_drm_fallback(
            attempt,
            options,
            on_success=remember_working_player_client if remember_client else None,
        )

    def _extract_direct_stream_sync(
        self,
        webpage_url: str,
        *,
        use_cache: bool = True,
        exclude_clients: Iterable[Optional[str]] = (),
    ) -> Optional[DirectStreamResult]:
        """in-process yt_dlp.YoutubeDL 로 직통 HTTPS 스트림 URL 을 뽑는다.

        매 곡 `python -m yt_dlp` 서브프로세스를 새로 띄우는 콜드 스타트가 없다.
        같은 webpage_url 로 뽑아 둔 URL 이 TTL 안이면 캐시에서 바로 돌려준다(from_cache=True).
        없으면 기억해 둔 player_client(ordered_player_clients)부터 시도하고, 클라이언트 오류면
        다음 클라이언트로 넘어간다. 성공한 결과는 캐시에 저장하고 클라이언트를 기억해
        다음 곡에 먼저 쓴다.
        exclude_clients 는 직통 시작 실패(403·0프레임) 뒤 재시도에서 건너뛸 클라이언트다.
        """
        excluded = tuple(exclude_clients or ())
        if use_cache:
            cached = get_cached_direct_stream_result(webpage_url)
            if cached is not None:
                if cached.player_client in excluded:
                    # 실패한 클라이언트로 캐시된 URL 은 버리고 다시 뽑는다
                    invalidate_cached_direct_stream_result(webpage_url)
                else:
                    return cached
        last_error: Optional[Exception] = None
        attempts = 0
        for client in ordered_player_clients(exclude_clients=excluded):
            attempts += 1
            options = build_direct_url_ytdl_options(player_client=client)
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(webpage_url, download=False)
            except yt_dlp.utils.DownloadError as exc:
                last_error = exc
                logger.warning(
                    "직통 스트림 추출 실패(%s 클라이언트): %s", client or "default", exc
                )
                forget_working_player_client(client)
                if not is_youtube_client_fallback_error(exc):
                    return None
                continue
            except Exception as exc:
                logger.debug(
                    "직통 스트림 추출 중 예외(%s): %s",
                    client or "default",
                    exc,
                    exc_info=True,
                )
                return None
            result = direct_stream_from_info(info, player_client=client)
            if result is None:
                logger.warning(
                    "직통 스트림 URL 없음(%s 클라이언트) — 파이프로 폴백: %s",
                    client or "default",
                    webpage_url,
                )
                return None
            result.attempts = attempts
            result.from_cache = False
            remember_working_player_client(client)
            cache_direct_stream_result(webpage_url, result)
            return result
        if last_error is not None:
            logger.warning("직통 스트림 추출 실패 — 파이프로 폴백: %s", last_error)
        return None

    # ----- Bot UI 12.3: 검색 결과 스트림 미리 풀기 (prefetch) -----
    @staticmethod
    def _prefetch_entry_from_info(info: Any) -> Optional[ResolvedStreamEntry]:
        """yt-dlp 추출 결과(info)에서 미리 풀기 캐시 항목(스트림 + 메타데이터)을 만든다."""
        if not isinstance(info, dict):
            return None
        if info.get("entries") is not None:
            entries = [entry for entry in (info.get("entries") or []) if isinstance(entry, dict)]
            if not entries:
                return None
            info = entries[0]
        if info.get("live_status") == "is_upcoming":
            return None
        result = direct_stream_from_info(
            info, player_client=get_last_working_player_client()
        )
        if result is None:
            return None
        duration = info.get("duration")
        return ResolvedStreamEntry(
            result=result,
            title=str(info.get("title") or ""),
            uploader=str(info.get("uploader") or info.get("channel") or ""),
            duration=(
                float(duration)
                if isinstance(duration, (int, float)) and not isinstance(duration, bool)
                else None
            ),
            thumbnail=info.get("thumbnail") or None,
            is_live=bool(info.get("is_live")),
        )

    async def _run_prefetch_track_stream(
        self, url: str
    ) -> Optional[ResolvedStreamEntry]:
        """백그라운드에서 한 곡의 info·오디오 스트림을 미리 풀어 3분 TTL 캐시에 넣는다."""
        try:
            async with self._extract_semaphore:
                info = await asyncio.to_thread(
                    self._extract_info_sync, url, None, remember_client=True
                )
            entry = self._prefetch_entry_from_info(info)
            if entry is None:
                return None
            cache_resolved_stream_entry(url, entry)
            logger.info(
                "[prefetch] 검색 결과 스트림 미리 풀기 완료: %s",
                entry.title or url,
            )
            return entry
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("검색 결과 스트림 미리 풀기 실패(무시): %s — %s", url, exc)
            return None

    def _ensure_prefetch_task(self, url: str) -> Optional[asyncio.Task]:
        """url 의 미리 풀기 태스크를 돌려준다. 이미 캐시에 있거나 진행 중이면 새로 만들지 않는다."""
        key = normalize_stream_cache_key(url)
        if not key:
            return None
        if get_cached_resolved_stream_entry(key) is not None:
            return None
        existing = self._prefetch_tasks.get(key)
        if existing is not None and not existing.done():
            return existing
        task = asyncio.create_task(self._run_prefetch_track_stream(key))
        self._prefetch_tasks[key] = task
        self._background_tasks.add(task)

        def _done(finished: asyncio.Task, cache_key: str = key) -> None:
            self._background_tasks.discard(finished)
            if self._prefetch_tasks.get(cache_key) is finished:
                self._prefetch_tasks.pop(cache_key, None)
            if not finished.cancelled():
                try:
                    finished.exception()
                except Exception:
                    pass

        task.add_done_callback(_done)
        return task

    async def prefetch_track_stream(self, url: str) -> Optional[ResolvedStreamEntry]:
        """검색 결과 상위 곡의 오디오 스트림을 미리 풀어 캐시한다 (실패해도 조용히 무시).

        대시보드 `/api/search` 는 이 코루틴을 fire-and-forget 태스크로 띄우므로
        검색 응답을 절대 기다리게 하지 않는다. 이미 캐시에 있거나 진행 중이면 재사용한다.
        """
        key = normalize_stream_cache_key(url)
        if not key:
            return None
        cached = get_cached_resolved_stream_entry(key)
        if cached is not None:
            return cached
        task = self._ensure_prefetch_task(key)
        if task is None:
            return get_cached_resolved_stream_entry(key)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    # ----- Bot UI 16.4: 대기열 #1 즉시 프리페치 -----
    def _apply_prefetched_stream_entry(self, track: Track, entry: ResolvedStreamEntry) -> bool:
        """미리 푼 스트림 캐시 항목을 지연 Track 에 채워 넣는다 (다시 yt-dlp 를 부르지 않는다)."""
        if track is None or entry is None or entry.result is None:
            return False
        url = (entry.result.url or "").strip()
        if not url:
            return False
        track.stream_url = url
        track.http_headers = dict(entry.result.http_headers or {})
        if entry.result.player_client is not None:
            track.stream_player_client = entry.result.player_client
        track.stream_from_cache = True
        if (not track.title or track.title == "제목 없음") and entry.title:
            track.title = entry.title
        if track.duration is None and entry.duration is not None:
            track.duration = entry.duration
        if not track.uploader and entry.uploader:
            track.uploader = entry.uploader
        if not track.thumbnail and entry.thumbnail:
            track.thumbnail = entry.thumbnail
        if entry.is_live:
            track.is_live = True
        return True

    def _prefetch_queue_head_now(
        self, guild_id: Optional[int] = None, state: Optional[GuildState] = None
    ) -> Optional[asyncio.Task]:
        """Bot UI 16.4: 대기열 맨 앞(#1) 곡이 바뀌면 20초 리드 타임을 기다리지 않고 그 곡의 스트림을 즉시 미리 푼다.

        - 현재 재생 중인 곡이 있고 대기열 #1 이 있을 때만 동작한다.
        - 같은 Track 객체면 중복 태스크를 만들지 않고 돌려주며, #1 이 바뀌면 이전 태스크를 깔끔히 취소한다.
        - 이미 재생 가능한 직통 stream_url 이 있는 곡(해석할 것 없음)은 건너뛴다.
        """
        if state is None and guild_id is not None:
            try:
                state = self.get_state(guild_id)
            except Exception:
                return None
        if state is None:
            return None
        current = getattr(state, "current", None)
        try:
            head = state.queue[0] if (current is not None and len(state.queue) > 0) else None
        except Exception:
            head = None
        prev_track = getattr(state, "queue_head_prefetch_track", None)
        prev_task = getattr(state, "queue_head_prefetch_task", None)
        if head is None or head is not prev_track:
            # #1 이 바뀌었거나 비었다 — 이전에 걸어 둔 즉시 프리페치를 취소한다
            if prev_task is not None and not prev_task.done():
                try:
                    prev_task.cancel()
                except Exception:
                    pass
            state.queue_head_prefetch_task = None
            state.queue_head_prefetch_track = None
            if head is None:
                return None
        elif prev_task is not None and not prev_task.done():
            return prev_task  # 같은 곡 객체 — 중복 태스크 금지
        url = (getattr(head, "webpage_url", "") or "").strip()
        if not url:
            return None
        # 이미 재생 가능한 직통 stream_url 이 있으면 해석할 것이 없다 (재해석 호출 0번)
        if not getattr(head, "needs_stream_resolution", False) and is_http_stream_url(
            getattr(head, "stream_url", "")
        ):
            return None
        try:
            task = asyncio.create_task(self._run_queue_head_prefetch(state, head))
        except RuntimeError:
            return None
        state.queue_head_prefetch_track = head
        state.queue_head_prefetch_task = task
        self._track_background_task(task)

        def _done(
            finished: asyncio.Task,
            target_state: GuildState = state,
            target_track: Track = head,
        ) -> None:
            if getattr(target_state, "queue_head_prefetch_task", None) is finished:
                target_state.queue_head_prefetch_task = None
                if getattr(target_state, "queue_head_prefetch_track", None) is target_track:
                    target_state.queue_head_prefetch_track = None
            if not finished.cancelled():
                try:
                    finished.exception()
                except Exception:
                    pass

        task.add_done_callback(_done)
        return task

    async def _run_queue_head_prefetch(
        self, state: GuildState, track: Track
    ) -> Optional[ResolvedStreamEntry]:
        """대기열 #1 곡의 스트림을 지금 푼다 — prefetch_track_stream 캐시를 채우고 Track 에도 바로 반영한다."""
        url = (getattr(track, "webpage_url", "") or "").strip()
        if not url:
            return None
        entry = await self.prefetch_track_stream(url)
        if entry is None:
            return None
        try:
            head = state.queue[0] if len(state.queue) > 0 else None
        except Exception:
            head = None
        if head is not track:
            return entry  # 그새 #1 이 바뀌었다 — 캐시만 남기고 Track 은 건드리지 않는다
        if getattr(track, "needs_stream_resolution", False):
            self._apply_prefetched_stream_entry(track, entry)
        return entry

    async def _wait_for_prefetched_track(
        self, url: str
    ) -> Optional[ResolvedStreamEntry]:
        """미리 풀어 둔 스트림이 있으면 바로, 진행 중이면 끝날 때까지 잠깐 기다려 돌려준다."""
        cached = get_cached_resolved_stream_entry(url)
        if cached is not None:
            return cached
        key = normalize_stream_cache_key(url)
        task = self._prefetch_tasks.get(key) if key else None
        if task is None or task.done():
            return get_cached_resolved_stream_entry(url)
        try:
            await asyncio.wait_for(
                asyncio.shield(task), timeout=PREFETCH_JOIN_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            return get_cached_resolved_stream_entry(url)
        except asyncio.CancelledError:
            raise
        except Exception:
            return get_cached_resolved_stream_entry(url)
        return get_cached_resolved_stream_entry(url)

    def _track_from_prefetched_entry(
        self, webpage_url: str, entry: ResolvedStreamEntry, requester: discord.abc.User
    ) -> Track:
        """미리 푼 스트림 캐시 항목으로 yt-dlp 를 다시 부르지 않고 Track 을 만든다."""
        result = entry.result
        return Track(
            title=entry.title or "제목 없음",
            stream_url=result.url,
            webpage_url=normalize_stream_cache_key(webpage_url) or webpage_url,
            duration=entry.duration,
            requester=requester,
            uploader=entry.uploader or None,
            thumbnail=entry.thumbnail,
            is_live=entry.is_live,
            http_headers=dict(result.http_headers or {}),
            stream_player_client=result.player_client,
            stream_from_cache=True,
        )

    async def search_tracks(
        self,
        query: str,
        limit: int = MAX_SEARCH_RESULTS,
        *,
        prefetch: bool = True,
        live: bool = False,
    ) -> List[Dict[str, Any]]:
        """웹 대시보드 검색용 — 유튜브 검색 결과를 dict 목록으로 돌려준다.

        Bot UI 12.3: 검색이 끝나면 상위 곡의 오디오 스트림을 백그라운드에서 미리 풀어
        `+ 추가`를 눌렀을 때 곧바로 재생할 수 있게 한다 (응답은 기다리지 않음).
        Bot UI 12.5: `live=True`(타이핑 중 실시간 검색)나 `prefetch=False` 면
        prefetch_track_stream(yt-dlp)을 전혀 띄우지 않고, youtubei 직통만 쓴다.
        """
        async with self._extract_semaphore:
            if live:
                results = await asyncio.to_thread(
                    extract_search_results_sync,
                    query,
                    limit,
                    allow_ytdlp_fallback=False,
                )
            else:
                results = await asyncio.to_thread(extract_search_results_sync, query, limit)
        if prefetch and not live:
            for item in (results or [])[:SEARCH_PREFETCH_COUNT]:
                if not isinstance(item, dict):
                    continue
                url = item.get("webpage_url") or item.get("url")
                if url:
                    try:
                        self._ensure_prefetch_task(str(url))
                    except RuntimeError:
                        pass
        return results

    async def extract_tracks(self, query: str, requester: discord.abc.User) -> List[Track]:
        query = (query or "").strip()
        if not query:
            raise MusicError("검색어나 유튜브 URL을 입력해 주세요.")

        looks_like_url = (
            query.startswith("http://")
            or query.startswith("https://")
            or query.startswith("www.")
            or "youtube.com" in query
            or "youtu.be" in query
        )
        is_search_query = not looks_like_url
        if looks_like_url or query.startswith("ytsearch"):
            target = query
        else:
            target = f"ytsearch1:{query}"

        playlist_query = looks_like_url and looks_like_playlist_url(query)
        # Bot UI 12.3: 검색 직후 미리 풀어 둔(또는 진행 중인) 스트림이 있으면
        # yt-dlp 를 다시 부르지 않고 곧바로 Track 으로 돌려준다
        if looks_like_url and not playlist_query:
            prefetched = await self._wait_for_prefetched_track(query)
            if prefetched is not None:
                return [self._track_from_prefetched_entry(query, prefetched, requester)]
        if playlist_query:
            extract_options = build_playlist_ytdl_options()
        elif is_search_query:
            # 검색 결과는 extract_flat으로 제목·길이·영상 주소만 먼저 받고,
            # 실제 오디오 포맷은 파이프 yt-dlp가 재생하면서 한 번만 해석하게 한다
            extract_options = build_search_ytdl_options()
        else:
            extract_options = None

        async with self._extract_semaphore:
            try:
                info = await asyncio.to_thread(
                    self._extract_info_sync,
                    target,
                    extract_options,
                    remember_client=looks_like_url and not playlist_query,
                )
            except yt_dlp.utils.DownloadError as exc:
                raise MusicError(self._friendly_ytdlp_error(exc)) from exc
            except Exception as exc:
                logger.exception("yt-dlp 추출 중 예외")
                raise MusicError(f"유튜브 정보를 가져오지 못했어요: {exc}") from exc

        if not info:
            raise MusicError("검색 결과가 없어요.")

        entries = info.get("entries")
        is_playlist = playlist_query or (
            isinstance(info, dict) and info.get("_type") == "playlist"
        )
        if entries is not None:
            tracks: List[Track] = []
            limit = MAX_PLAYLIST_TRACKS if is_playlist else MAX_SEARCH_RESULTS
            for entry in entries:
                if entry is None:
                    continue
                if is_search_query:
                    track = self._track_from_flat_entry(entry, requester)
                elif is_playlist:
                    track = self._track_from_playlist_entry(entry, requester)
                else:
                    track = self._track_from_info(entry, requester)
                if track is not None:
                    if is_search_query:
                        track.deferred_to_pipe = True
                    tracks.append(track)
                if len(tracks) >= limit:
                    break
            if not tracks:
                raise MusicError("재생할 수 있는 영상을 찾지 못했어요.")
            return tracks

        if is_search_query:
            track = self._track_from_flat_entry(info, requester)
        else:
            track = self._track_from_info(info, requester)
        if track is None:
            raise MusicError("재생할 수 있는 오디오를 찾지 못했어요.")
        if is_search_query:
            track.deferred_to_pipe = True
        return [track]

    @staticmethod
    def _is_visionos_url(url: Optional[str]) -> bool:
        """googlevideo URL의 클라이언트 표시(c=)가 VISIONOS인지 확인한다."""
        if not url:
            return False
        try:
            query = urllib.parse.urlparse(url).query
            clients = urllib.parse.parse_qs(query).get("c", [])
            if any(str(value).strip().upper() == "VISIONOS" for value in clients):
                return True
        except ValueError:
            pass
        return "c=visionos" in url.lower()

    @staticmethod
    def _http_headers_from(info: dict, fmt: Optional[dict] = None) -> Dict[str, str]:
        """선택된 포맷의 http_headers를 우선 사용하고, 없으면 info의 것을 쓴다."""
        source = None
        if isinstance(fmt, dict) and fmt.get("http_headers"):
            source = fmt.get("http_headers")
        elif info.get("http_headers"):
            source = info.get("http_headers")
        if not source:
            return {}
        return {
            str(key): str(value)
            for key, value in dict(source).items()
            if key is not None and value is not None
        }

    @classmethod
    def _select_stream_format(cls, info: dict) -> Optional[dict]:
        """포맷 목록에서 VISIONOS가 아닌 오디오 포맷을 우선 선택한다."""
        formats = [f for f in (info.get("formats") or []) if f.get("url")]
        if formats:

            def has_audio(fmt: dict) -> bool:
                return fmt.get("acodec") not in (None, "none")

            def is_audio_only(fmt: dict) -> bool:
                return has_audio(fmt) and fmt.get("vcodec") == "none"

            groups = [
                [f for f in formats if is_audio_only(f) and not cls._is_visionos_url(f.get("url"))],
                [f for f in formats if has_audio(f) and not cls._is_visionos_url(f.get("url"))],
                [f for f in formats if is_audio_only(f)],
                [f for f in formats if has_audio(f)],
            ]
            for group in groups:
                if group:
                    return group[-1]
        if info.get("url"):
            return info
        return None

    @classmethod
    def _track_from_info(cls, info: dict, requester: discord.abc.User) -> Optional[Track]:
        if not info:
            return None
        if info.get("live_status") == "is_upcoming":
            return None

        selected = cls._select_stream_format(info)
        if selected is None:
            return None
        stream_url = selected.get("url")
        if not stream_url:
            return None

        return Track(
            title=info.get("title") or "제목 없음",
            stream_url=stream_url,
            webpage_url=info.get("webpage_url") or info.get("original_url") or "",
            duration=info.get("duration"),
            requester=requester,
            uploader=info.get("uploader") or info.get("channel"),
            thumbnail=info.get("thumbnail"),
            is_live=bool(info.get("is_live")),
            http_headers=cls._http_headers_from(info, selected),
        )

    @classmethod
    def _track_from_flat_entry(cls, entry: dict, requester: discord.abc.User) -> Optional[Track]:
        """extract_flat으로 가져온 플레이리스트 항목을 스트림 URL 없는 Track으로 만든다."""
        if not entry:
            return None
        if entry.get("live_status") == "is_upcoming":
            return None
        if entry.get("_type") in ("playlist", "multi_video"):
            return None

        webpage_url = (entry.get("webpage_url") or entry.get("original_url") or "").strip()
        raw_url = (entry.get("url") or "").strip()
        video_id = entry.get("id")
        if raw_url.startswith("http://") or raw_url.startswith("https://"):
            if not webpage_url or not webpage_url.startswith(("http://", "https://")):
                webpage_url = raw_url
        elif raw_url:
            video_id = video_id or raw_url
        if webpage_url and not webpage_url.startswith(("http://", "https://")):
            video_id = video_id or webpage_url
            webpage_url = ""
        if not webpage_url and video_id:
            webpage_url = f"https://www.youtube.com/watch?v={video_id}"
        if not webpage_url:
            return None

        thumbnail = entry.get("thumbnail")
        if not thumbnail:
            thumbnails = entry.get("thumbnails") or []
            if thumbnails and isinstance(thumbnails[-1], dict):
                thumbnail = thumbnails[-1].get("url")

        return Track(
            title=entry.get("title") or "제목 없음",
            stream_url="",
            webpage_url=webpage_url,
            duration=entry.get("duration"),
            requester=requester,
            uploader=entry.get("uploader") or entry.get("channel"),
            thumbnail=thumbnail,
            is_live=bool(entry.get("is_live")),
        )

    @classmethod
    def _track_from_playlist_entry(cls, entry: dict, requester: discord.abc.User) -> Optional[Track]:
        """플레이리스트 항목이 이미 스트림 정보를 갖고 있으면 그대로, 아니면 flat 항목으로 만든다."""
        if not entry:
            return None
        url = entry.get("url") or ""
        if entry.get("formats") or "googlevideo.com" in url:
            return cls._track_from_info(entry, requester)
        return cls._track_from_flat_entry(entry, requester)

    async def resolve_track_stream(self, track: Track) -> Track:
        """지연 추출된 트랙의 실제 오디오 stream_url과 http_headers를 지금 채운다.

        재생 직전에 noplaylist=True로 영상 하나만 추출하며, DRM 폴백은 _extract_info_sync가 처리한다.
        재생할 수 없으면 MusicError를 던진다.
        """
        if not track.needs_stream_resolution:
            return track
        if not track.webpage_url:
            raise MusicError("재생할 수 있는 영상 주소가 없어요.")
        # Bot UI 16.4: 대기열 #1 즉시 프리페치가 채워 둔 스트림이 있으면 다시 해석하지 않고 그대로 쓴다
        prefetched = get_cached_resolved_stream_entry(track.webpage_url)
        if prefetched is not None and self._apply_prefetched_stream_entry(track, prefetched):
            return track

        async with self._extract_semaphore:
            try:
                info = await asyncio.to_thread(
                    self._extract_info_sync, track.webpage_url, remember_client=True
                )
            except yt_dlp.utils.DownloadError as exc:
                raise MusicError(self._friendly_ytdlp_error(exc)) from exc
            except Exception as exc:
                logger.exception("지연 스트림 추출 중 예외: %s", track.title)
                raise MusicError(f"유튜브 정보를 가져오지 못했어요: {exc}") from exc

        if not isinstance(info, dict):
            raise MusicError("재생할 수 있는 오디오를 찾지 못했어요.")
        if info.get("entries") is not None:
            entries = [entry for entry in (info.get("entries") or []) if entry]
            if not entries:
                raise MusicError("재생할 수 있는 오디오를 찾지 못했어요.")
            info = entries[0]

        resolved = self._track_from_info(info, track.requester)
        if resolved is None or not resolved.stream_url:
            if info.get("live_status") == "is_upcoming":
                raise MusicError("아직 시작하지 않은 라이브 영상이에요.")
            raise MusicError("재생할 수 있는 오디오를 찾지 못했어요.")

        track.stream_url = resolved.stream_url
        track.http_headers = resolved.http_headers
        if resolved.webpage_url:
            track.webpage_url = resolved.webpage_url
        if (not track.title or track.title == "제목 없음") and resolved.title:
            track.title = resolved.title
        if track.duration is None and resolved.duration is not None:
            track.duration = resolved.duration
        if not track.uploader and resolved.uploader:
            track.uploader = resolved.uploader
        if not track.thumbnail and resolved.thumbnail:
            track.thumbnail = resolved.thumbnail
        track.is_live = resolved.is_live
        return track

    # ----- 로컬 폴백 다운로드 -----
    @staticmethod
    def _build_downloaded_track(track: Track, local_path: str) -> Track:
        return Track(
            title=track.title,
            stream_url=track.stream_url,
            webpage_url=track.webpage_url,
            duration=track.duration,
            requester=track.requester,
            uploader=track.uploader,
            thumbnail=track.thumbnail,
            is_live=track.is_live,
            http_headers=dict(track.http_headers),
            local_path=local_path,
            retried_download=True,
        )

    def _download_track_sync(self, track: Track) -> Optional[str]:
        """yt-dlp로 오디오를 임시 폴더에 내려받아 파일 경로를 돌려준다."""
        tmp_dir = tempfile.mkdtemp(prefix=TEMP_AUDIO_PREFIX, dir=tempfile.gettempdir())
        outtmpl = os.path.join(tmp_dir, "audio.%(ext)s")
        base_options = copy.deepcopy(YTDL_OPTIONS)
        base_options.pop("skip_download", None)
        base_options.update(
            {
                "format": YTDL_DOWNLOAD_FORMAT,
                "outtmpl": outtmpl,
                "noprogress": True,
            }
        )

        def attempt(options: dict) -> Optional[str]:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(track.webpage_url, download=True)
                path = None
                if isinstance(info, dict):
                    downloads = info.get("requested_downloads") or []
                    if downloads and isinstance(downloads[0], dict):
                        path = downloads[0].get("filepath")
                    if not path:
                        path = info.get("filepath")
                    if not path:
                        try:
                            path = ydl.prepare_filename(info)
                        except Exception:
                            path = None
            if path and os.path.isfile(path):
                return path
            for name in sorted(os.listdir(tmp_dir)):
                candidate = os.path.join(tmp_dir, name)
                if os.path.isfile(candidate):
                    return candidate
            return None

        def clear_tmp_files() -> None:
            for name in os.listdir(tmp_dir):
                candidate = os.path.join(tmp_dir, name)
                if os.path.isfile(candidate):
                    try:
                        os.remove(candidate)
                    except OSError:
                        pass

        try:
            path = run_with_drm_fallback(
                attempt,
                base_options,
                before_retry=clear_tmp_files,
                should_retry=is_youtube_client_fallback_error,
                fallback_clients=PIPE_FALLBACK_PLAYER_CLIENTS,
                on_success=remember_working_player_client,
            )
            if path:
                return path
            shutil.rmtree(tmp_dir, ignore_errors=True)
            logger.warning("로컬 폴백 다운로드 결과 파일이 없어요: %s", track.title)
            return None
        except Exception:
            logger.exception("로컬 폴백 다운로드 실패: %s", track.title)
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return None

    async def _create_fallback_track(self, track: Track) -> Optional[Track]:
        """스트리밍 재생 실패 시 한 번만 로컬 다운로드로 재시도할 트랙을 만든다."""
        if track.local_path is not None or track.retried_download:
            return None
        if not track.webpage_url:
            return None
        try:
            local_path = await asyncio.to_thread(self._download_track_sync, track)
        except Exception:
            logger.exception("로컬 폴백 다운로드 준비 실패: %s", track.title)
            return None
        if not local_path:
            return None
        self._register_temp_file(local_path)
        return self._build_downloaded_track(track, local_path)

    @staticmethod
    def _friendly_ytdlp_error(exc: Exception) -> str:
        msg = str(exc)
        low = msg.lower()
        if ("confirm you" in low and "bot" in low) or "sign in" in low:
            return (
                "유튜브가 '봇이 아닌지 확인'을 요구했어요. "
                "`pip install -U yt-dlp`로 업데이트한 뒤 다시 시도해 보세요."
            )
        if "private" in low:
            return "비공개 영상이라 재생할 수 없어요."
        if "age" in low and ("restrict" in low or "confirm" in low):
            return "연령 제한 영상이라 재생할 수 없어요."
        if "unavailable" in low or "not available" in low:
            return "재생할 수 없는 영상이에요 (삭제·지역 제한 등)."
        if "unsupported url" in low:
            return "지원하지 않는 링크예요. 유튜브 URL이나 검색어를 넣어 주세요."
        if "timed out" in low or "timeout" in low:
            return "유튜브 응답이 너무 늦어요. 인터넷 연결을 확인하고 다시 시도해 주세요."
        if "drm" in low:
            return "DRM으로 보호된 영상이라 재생할 수 없어요."
        first_line = msg.replace("ERROR:", "").strip().splitlines()[0] if msg.strip() else ""
        return f"유튜브 정보를 가져오지 못했어요: {first_line[:150]}"

    # ----- 음성 채널 -----
    async def ensure_voice(self, ctx: commands.Context) -> Optional[discord.VoiceClient]:
        guild = ctx.guild
        author = ctx.author
        if guild is None:
            return None
        if (
            not isinstance(author, discord.Member)
            or author.voice is None
            or author.voice.channel is None
        ):
            await safe_send(ctx, "🔊 먼저 사용자가 음성 채널에 들어가 주세요!")
            return None

        channel = author.voice.channel
        vc = guild.voice_client
        if vc is not None and vc.is_connected():
            if vc.channel is not None and vc.channel.id != channel.id:
                try:
                    await vc.move_to(channel)
                except Exception as exc:
                    await safe_send(ctx, f"❌ 음성 채널로 이동하지 못했어요: {exc}")
                    return None
            return vc

        me = guild.me
        if me is not None:
            perms = channel.permissions_for(me)
            if not (perms.connect and perms.speak):
                await safe_send(ctx,
                    "🎙️ 봇이 이 음성 채널에 **연결**하고 **말하기** 할 권한이 없어요. "
                    "채널 권한을 확인해 주세요."
                )
                return None

        try:
            return await channel.connect(timeout=25.0, reconnect=True, self_deaf=True)
        except asyncio.TimeoutError:
            await safe_send(ctx, "❌ 음성 채널 연결 시간이 초과됐어요. 다시 시도해 주세요.")
            return None
        except discord.opus.OpusNotLoaded:
            await safe_send(ctx,
                "❌ libopus를 불러오지 못했어요. Termux에서 `pkg install ffmpeg` 후 다시 시도해 주세요."
            )
            return None
        except discord.ClientException as exc:
            await safe_send(ctx, f"❌ 음성 채널에 연결하지 못했어요: {exc}")
            return None

    async def handle_join(self, ctx: commands.Context) -> None:
        """`?입장` — 봇을 호출자가 있는 음성 채널로 부르고 결과를 알려준다."""
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        author = ctx.author
        if (
            not isinstance(author, discord.Member)
            or author.voice is None
            or author.voice.channel is None
        ):
            await safe_send(ctx, JOIN_NO_VOICE_MESSAGE)
            return

        channel = author.voice.channel
        vc = guild.voice_client
        if vc is not None and vc.is_connected():
            vc_channel = getattr(vc, "channel", None)
            if vc_channel is not None and vc_channel.id == channel.id:
                await safe_send(ctx, JOIN_ALREADY_MESSAGE)
                return

        # 이미 다른 채널에 있으면 ensure_voice 가 이동하고, 없으면 새로 연결한다.
        # 권한 부족·연결 오류 안내는 ensure_voice 가 사용자에게 보낸다.
        joined = await self.ensure_voice(ctx)
        if joined is None:
            return
        await safe_send(
            ctx,
            JOIN_SUCCESS_MESSAGE.format(
                channel=safe_plain_text(getattr(channel, "name", None), 50)
            ),
        )

    # ----- 임베드 -----
    def build_now_playing_embed(self, state: GuildState) -> discord.Embed:
        track = state.current
        if track is None:
            return discord.Embed(
                description="🔇 지금 재생 중인 곡이 없어요.\n`/재생 검색어`로 노래를 틀어 보세요!",
                color=COLOR_IDLE,
            )

        embed = discord.Embed(
            title="🎵 지금 재생 중",
            description=f"**{track.link_text}**",
            color=COLOR_PLAYING,
        )
        embed.add_field(name="⏱️ 길이", value=track.duration_text, inline=True)
        embed.add_field(name="🙋 요청", value=safe_title(track.requester.display_name, 30), inline=True)
        embed.add_field(name="🔁 반복", value=state.repeat.label, inline=True)
        embed.add_field(name="📜 대기열", value=f"{len(state.queue)}곡", inline=True)
        embed.add_field(name="🔊 볼륨", value=f"{volume_percent(state.volume)}%", inline=True)
        if track.uploader:
            embed.add_field(name="📺 채널", value=safe_title(track.uploader, 40), inline=True)
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        embed.set_footer(text=f"{BOT_PREFIX}도움말 = 명령어 목록 · 아래 버튼으로 조작")
        return embed

    @staticmethod
    def _requester_name(track: Track) -> str:
        name = getattr(track.requester, "display_name", None) or getattr(
            track.requester, "name", None
        )
        return safe_plain_text(name or "알 수 없음", 30)

    @classmethod
    def _queue_track_text(cls, track: Track) -> str:
        title = safe_plain_text(track.title)
        uploader = safe_plain_text(track.uploader, 40) if track.uploader else ""
        label = f"{title} - {uploader}" if uploader else title
        return f"{label} (신청: {cls._requester_name(track)})"

    def build_queue_embed(self, state: GuildState) -> discord.Embed:
        queue_list = list(state.queue)
        embed = discord.Embed(
            title=f"재생 대기열 ({len(queue_list)}곡)",
            color=COLOR_PLAYING,
        )

        lines: List[str] = []
        if state.current is not None:
            lines.append(
                f"현재 재생: {safe_plain_text(state.current.title)} "
                f"(신청: {self._requester_name(state.current)})"
            )

        if not queue_list:
            if lines:
                lines.append("")
            lines.append("대기열이 비어 있어요. `/재생 검색어`로 곡을 추가해 보세요!")
            embed.description = "\n".join(lines)
            return embed

        lines.append("")
        for idx, track in enumerate(queue_list[:MAX_QUEUE_LINES], start=1):
            lines.append(f"{idx}. {self._queue_track_text(track)}")
        if len(queue_list) > MAX_QUEUE_LINES:
            lines.append("")
            lines.append(f"...외 {len(queue_list) - MAX_QUEUE_LINES}곡")

        description = "\n".join(lines)
        if len(description) > 4000:
            description = description[:3999] + "…"
        embed.description = description
        return embed

    async def notify(self, state: GuildState, content: Optional[str] = None, **kwargs) -> None:
        """채널 알림을 백그라운드 태스크로 보낸다. (429 대기가 재생 흐름을 막지 않도록 기다리지 않는다)"""
        channel = state.text_channel
        if channel is None:
            return

        async def _send() -> None:
            try:
                await channel.send(content, **kwargs)
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning(
                    "메시지 전송 실패 (channel=%s): %s", getattr(channel, "id", "?"), exc
                )

        self._track_background_task(asyncio.create_task(_send()))

    # ----- 플레이어 메시지 쓰로틀링 / 디바운스 -----
    def _track_background_task(self, task: asyncio.Task) -> asyncio.Task:
        """참조를 유지해 GC를 막고, 완료 시 예외를 로그로 남긴다."""
        self._background_tasks.add(task)

        def _discard(done_task: asyncio.Task) -> None:
            self._background_tasks.discard(done_task)
            if done_task.cancelled():
                return
            exc = done_task.exception()
            if exc is not None:
                logger.warning("백그라운드 작업 오류: %s", exc)

        task.add_done_callback(_discard)
        return task

    def player_edit_remaining(self, state: GuildState) -> float:
        """마지막 플레이어 메시지 수정 후 최소 간격까지 남은 시간(초)."""
        if state.last_player_edit_at <= 0:
            return 0.0
        elapsed = time.monotonic() - state.last_player_edit_at
        return max(0.0, PLAYER_EDIT_DEBOUNCE_SECONDS - elapsed)

    def cancel_pending_player_update(self, state: GuildState) -> None:
        state.player_edit_pending = False
        state.player_edit_create_if_missing = False
        state.player_edit_interaction = None
        state.player_edit_view = None
        task = state.player_edit_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            if state.player_edit_inflight:
                # 진행 중인 HTTP(PATCH) 요청은 취소하지 않고 끝나게 둔다
                return
            state.player_edit_task = None
            task.cancel()
        else:
            state.player_edit_task = None

    def request_player_update(
        self,
        state: GuildState,
        *,
        create_if_missing: bool = False,
        force: bool = False,
        interaction: Optional[discord.Interaction] = None,
        view: Optional[discord.ui.View] = None,
    ) -> Optional[asyncio.Task]:
        """플레이어 메시지 갱신을 백그라운드 디바운스 태스크로 예약한다.

        호출자는 HTTP 응답(PATCH)을 기다리지 않으므로 state.lock 안에서 불러도
        429 대기 때문에 재생 시작·전환이 밀리지 않는다.
        마지막 요청 후 PLAYER_EDIT_DEBOUNCE_SECONDS(1초)가 지나면 마지막 상태 1번만 반영한다.
        """
        if state.text_channel is None:
            # 채널이 없으면 새 메시지는 보낼 수 없지만, 이미 있는 플레이어 메시지 수정은 가능하다
            if state.player_message is None:
                return None
            create_if_missing = False
        state.player_edit_pending = True
        state.player_edit_create_if_missing = (
            state.player_edit_create_if_missing or create_if_missing
        )
        if interaction is not None:
            state.player_edit_interaction = interaction
            state.player_edit_view = view

        now = time.monotonic()
        state.player_edit_requested_at = now
        existing = state.player_edit_task
        if force:
            state.player_edit_due_at = now
            if (
                existing is not None
                and not existing.done()
                and existing is not asyncio.current_task()
                and not state.player_edit_inflight
            ):
                existing.cancel()
                existing = None
        else:
            earliest = max(state.last_player_edit_at + PLAYER_EDIT_DEBOUNCE_SECONDS, now)
            state.player_edit_due_at = max(
                state.player_edit_due_at, earliest, now + PLAYER_EDIT_DEBOUNCE_SECONDS
            )

        if existing is None or existing.done():
            existing = asyncio.create_task(self._player_edit_worker(state))
            state.player_edit_task = existing
            self._track_background_task(existing)
        return existing

    async def _player_edit_worker(self, state: GuildState) -> None:
        try:
            while state.player_edit_pending:
                wait_for = state.player_edit_due_at - time.monotonic()
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
                if not state.player_edit_pending:
                    break
                # 디바운스 시간이 더 남았으면(요청이 또 들어왔으면) 다시 기다린다
                if state.player_edit_due_at - time.monotonic() > 0:
                    continue
                state.player_edit_pending = False
                create_if_missing = state.player_edit_create_if_missing
                state.player_edit_create_if_missing = False
                interaction = state.player_edit_interaction
                view = state.player_edit_view
                requested_at = state.player_edit_requested_at
                state.player_edit_interaction = None
                state.player_edit_view = None
                await self._apply_player_update(
                    state,
                    create_if_missing=create_if_missing,
                    interaction=interaction,
                    view=view,
                    requested_at=requested_at,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("플레이어 메시지 디바운스 갱신 실패")
        finally:
            if state.player_edit_task is asyncio.current_task():
                state.player_edit_task = None

    async def _apply_player_update(
        self,
        state: GuildState,
        *,
        create_if_missing: bool,
        interaction: Optional[discord.Interaction] = None,
        view: Optional[discord.ui.View] = None,
        requested_at: float = 0.0,
    ) -> None:
        async with state.player_edit_lock:
            state.player_edit_inflight = True
            try:
                # 대기 중에 이미 더 최신 상태로 직접 수정됐다면 중복 PATCH를 생략한다
                already_fresh = requested_at > 0 and state.last_player_edit_at >= requested_at
                if not already_fresh:
                    if create_if_missing:
                        await self._update_player_message_now(state)
                    else:
                        await self._edit_player_message_now(state)

                # /현재곡 메시지처럼 플레이어 메시지와 다른 메시지의 버튼을 눌렀다면
                # 지연(defer)된 인터랙션도 최종 상태로 마무리한다.
                if (
                    interaction is not None
                    and getattr(interaction, "message", None) is not None
                    and (
                        state.player_message is None
                        or interaction.message.id != state.player_message.id
                    )
                ):
                    edit_original = getattr(interaction, "edit_original_response", None)
                    if callable(edit_original):
                        embed = self.build_now_playing_embed(state)
                        state.last_player_edit_at = time.monotonic()
                        try:
                            await asyncio.wait_for(
                                edit_original(embed=embed, view=view),
                                timeout=PLAYER_EDIT_TIMEOUT_SECONDS,
                            )
                        except asyncio.TimeoutError:
                            logger.warning("디바운스된 인터랙션 응답 수정 시간 초과")
                        except discord.HTTPException as exc:
                            if not is_expired_interaction_error(exc):
                                logger.warning("디바운스된 인터랙션 응답 수정 실패: %s", exc)
            finally:
                state.player_edit_inflight = False

    async def _update_player_message_now(self, state: GuildState) -> None:
        """지금 즉시 플레이어 메시지를 갱신한다. (없으면 새로 보낸다) 호출자가 player_edit_lock을 잡고 부른다."""
        channel = state.text_channel
        if channel is None:
            return
        embed = self.build_now_playing_embed(state)

        if state.player_message is not None:
            view = state.player_view or PlayerView(self, state.guild_id)
            state.player_view = view
            state.last_player_edit_at = time.monotonic()
            try:
                await asyncio.wait_for(
                    state.player_message.edit(embed=embed, view=view),
                    timeout=PLAYER_EDIT_TIMEOUT_SECONDS,
                )
                return
            except asyncio.TimeoutError:
                logger.warning("플레이어 메시지 수정 시간 초과 — 다음 갱신에서 다시 시도할게요")
                return
            except discord.NotFound:
                old_view = state.player_view
                state.player_message = None
                state.player_view = None
                if old_view is not None:
                    old_view.stop()
            except (discord.Forbidden, discord.HTTPException) as exc:
                logger.warning("플레이어 메시지 수정 실패: %s", exc)
                return

        view = PlayerView(self, state.guild_id)
        state.last_player_edit_at = time.monotonic()
        try:
            state.player_message = await asyncio.wait_for(
                channel.send(embed=embed, view=view),
                timeout=PLAYER_EDIT_TIMEOUT_SECONDS,
            )
            state.player_view = view
        except asyncio.TimeoutError:
            logger.warning("플레이어 메시지 전송 시간 초과")
            view.stop()
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("플레이어 메시지 전송 실패: %s", exc)
            view.stop()

    async def _edit_player_message_now(self, state: GuildState) -> None:
        """이미 떠 있는 플레이어 메시지만 즉시 수정한다. 호출자가 player_edit_lock을 잡고 부른다."""
        if state.player_message is None:
            return
        embed = self.build_now_playing_embed(state)
        state.last_player_edit_at = time.monotonic()
        try:
            await asyncio.wait_for(
                state.player_message.edit(embed=embed),
                timeout=PLAYER_EDIT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning("플레이어 메시지 수정 시간 초과 — 다음 갱신에서 다시 시도할게요")
        except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
            if not is_expired_interaction_error(exc):
                logger.warning("플레이어 메시지 수정 실패: %s", exc)
            state.player_message = None
            if state.player_view is not None:
                state.player_view.stop()
                state.player_view = None

    async def update_player_message(self, state: GuildState, *, force: bool = False) -> None:
        """플레이어 메시지를 갱신하고, 없으면 새로 보낸다.

        마지막 수정 후 1초 안에 다시 요청이 오면 바로 수정하지 않고
        디바운스 태스크로 마지막 상태 1번만 반영한다.
        """
        if state.text_channel is None:
            return
        if not force and self.player_edit_remaining(state) > 0:
            self.request_player_update(state, create_if_missing=True)
            return
        if force:
            self.cancel_pending_player_update(state)
        async with state.player_edit_lock:
            await self._update_player_message_now(state)

    async def refresh_player_message(self, state: GuildState, *, force: bool = False) -> None:
        """이미 떠 있는 플레이어 메시지가 있을 때만 조용히 내용을 갱신한다. (디바운스 적용)"""
        if state.player_message is None:
            return
        if not force and self.player_edit_remaining(state) > 0:
            self.request_player_update(state, create_if_missing=False)
            return
        if force:
            self.cancel_pending_player_update(state)
        async with state.player_edit_lock:
            await self._edit_player_message_now(state)

    async def respond_to_player_view(
        self,
        interaction: discord.Interaction,
        state: GuildState,
        view: Optional[discord.ui.View] = None,
        *,
        fallback_content: Optional[str] = None,
    ) -> None:
        """PlayerView 버튼 응답을 쓰로틀링한다.

        마지막 플레이어 메시지 수정 후 1초 안에 들어온 버튼 요청은
        interaction.response.defer()로 인터랙션만 즉시 ACK하고, 실제 메시지 수정은
        디바운스 태스크가 1초 뒤 마지막 상태 1번만 반영한다.
        """
        if self.player_edit_remaining(state) > 0:
            try:
                await interaction.response.defer()
            except discord.InteractionResponded:
                pass
            except discord.HTTPException as exc:
                if not is_expired_interaction_error(exc):
                    logger.warning("버튼 인터랙션 defer 실패: %s", exc)
            self.request_player_update(
                state,
                create_if_missing=False,
                interaction=interaction,
                view=view or state.player_view,
            )
            return

        embed = self.build_now_playing_embed(state)
        # 대기 중이던 디바운스 갱신은 이 최신 상태로 대체되므로 취소한다
        self.cancel_pending_player_update(state)
        state.last_player_edit_at = time.monotonic()
        try:
            await interaction.response.edit_message(embed=embed, view=view)
        except discord.InteractionResponded:
            self.request_player_update(state, create_if_missing=False)
            return
        except discord.NotFound as exc:
            if not is_expired_interaction_error(exc):
                logger.warning("버튼 응답 메시지 수정 실패: %s", exc)
            self.request_player_update(state, create_if_missing=False)
            return
        except discord.HTTPException as exc:
            logger.warning(
                "버튼 응답 메시지 수정 실패(HTTP %s): %s", getattr(exc, "status", "?"), exc
            )
            try:
                await interaction.response.send_message(
                    fallback_content or "✅ 적용했어요.", ephemeral=True
                )
            except discord.HTTPException as send_exc:
                if not is_expired_interaction_error(send_exc):
                    logger.warning("버튼 대체 응답 전송 실패: %s", send_exc)
            return

        # /현재곡 메시지의 버튼을 눌렀다면 플레이어 메시지도 같이 갱신
        if (
            state.player_message is not None
            and getattr(interaction, "message", None) is not None
            and state.player_message.id != interaction.message.id
        ):
            await self.refresh_player_message(state)

    # ----- 재생 흐름 -----
    def _after_callback(self, guild_id: int, token: int, error: Optional[Exception]) -> None:
        """오디오 스레드에서 호출되므로 메인 이벤트 루프로 안전하게 넘긴다."""
        try:
            loop = self.loop
            if loop is None or loop.is_closed():
                return
            asyncio.run_coroutine_threadsafe(
                self._handle_playback_finished(guild_id, token, error), loop
            )
        except Exception:
            logger.exception("재생 종료 콜백 처리 실패")

    async def _handle_playback_finished(
        self, guild_id: int, token: int, error: Optional[Exception]
    ) -> None:
        guild = self.get_guild(guild_id)
        if guild is None:
            return
        state = self.get_state(guild_id)
        await self.advance(guild, state, finished_token=token, error=error)
        # Bot UI 12.4: 곡이 끝나 다음 곡으로 넘어간 직후 대시보드에 즉시 알린다
        self._notify_dashboard_status(guild_id)

    @staticmethod
    def _iter_source_chain(source: Optional[discord.AudioSource]):
        """PCMVolumeTransformer.original·CrossfadeAudioSource 내부 소스까지 펼쳐 순회한다."""
        stack = [source]
        seen: Set[int] = set()
        while stack:
            current = stack.pop()
            if current is None or id(current) in seen:
                continue
            seen.add(id(current))
            yield current
            if isinstance(current, CrossfadeAudioSource):
                stack.append(getattr(current, "_outgoing", None))
                stack.append(getattr(current, "_incoming", None))
                stack.append(getattr(current, "_pass_through", None))
            original = getattr(current, "original", None)
            if original is not None:
                stack.append(original)

    @staticmethod
    def _snapshot_pipe_failure(
        source: Optional[discord.AudioSource],
    ) -> Optional[Dict[str, object]]:
        """PCMVolumeTransformer 로 감싼 소스에서 PipedYTDLSource 를 찾아 실패 정보를 얻는다."""
        for current in MusicBot._iter_source_chain(source):
            if isinstance(current, PipedYTDLSource):
                try:
                    return current.failure_snapshot()
                except Exception:
                    logger.debug(
                        "yt-dlp 파이프 실패 확인 중 오류(무시)", exc_info=True
                    )
                    return None
        return None

    @staticmethod
    def _source_is_direct_stream(source: Optional[discord.AudioSource]) -> bool:
        """PCMVolumeTransformer 로 감싼 소스 체인에 DirectStreamAudioSource 가 있는지 확인한다."""
        for current in MusicBot._iter_source_chain(source):
            if isinstance(current, DirectStreamAudioSource):
                return True
        return False

    def _handle_prebuffer_cancelled(
        self,
        state: GuildState,
        track: Track,
        source: discord.AudioSource,
        vc: discord.VoiceClient,
        token_before: int,
    ) -> str:
        """선버퍼링 중 스킵·정지·나가기·연결 끊김을 정리하고 'return' 또는 'continue' 를 돌려준다."""
        source.cleanup()
        self._cleanup_track(track)
        state.current = None
        state.current_source = None
        state.current_started_at = None
        state.playback_clock = None
        state.skip_requested = False
        logger.info(
            "선버퍼링 중 재생이 취소돼 play() 를 부르지 않아요: %s",
            track.title,
        )
        if not vc.is_connected() or state.token != token_before:
            return "return"
        return "continue"

    def is_abnormal_stream_end(
        self,
        state: GuildState,
        track: Track,
        error: Optional[Exception],
        skip_requested: bool,
    ) -> bool:
        """ffmpeg가 스트리밍을 비정상적으로 일찍 끝냈는지 판단한다.

        discord.py의 FFmpegPCMAudio는 ffmpeg가 403/연결 끊김으로 비정상 종료(exit != 0)해도
        after(error)에 error=None을 넘긴다. 그래서 error가 없을 때는 재생 시작 시각과
        곡 길이를 함께 보고 조기 종료를 스트리밍 실패로 간주한다.
        (5초짜리 짧은 영상이 정상 종료된 경우는 오탐하지 않는다)
        """
        if skip_requested:
            return False
        if error is not None:
            return True
        # 이미 로컬 파일로 재생 중이거나 한 번 로컬 폴백을 시도한 곡은 다시 폴백하지 않는다
        if track.local_path is not None or track.retried_download:
            return False
        if track.is_live:
            return False
        started_at = state.current_started_at
        clock = getattr(state, "playback_clock", None)
        elapsed: Optional[float] = None
        # Bot UI 17.4: 실제로 내보낸 PCM 프레임 시계가 있으면 그걸 쓴다 (벽시계 드리프트 무시)
        if isinstance(clock, PlaybackClock):
            clock_elapsed = max(0.0, float(clock.elapsed()))
            if clock_elapsed > 0:
                elapsed = clock_elapsed
        if elapsed is None:
            if started_at is None:
                return False
            elapsed = max(0.0, time.monotonic() - started_at)
        duration = track.duration

        # 길이를 아는 곡이 사실상 끝까지 재생됐다면 정상 종료로 본다.
        # (짧은 영상이 8초 안에 끝나는 것을 실패로 오탐하지 않기 위함)
        if duration is not None and duration > 0:
            tolerance = min(1.0, duration * 0.25)
            if elapsed >= duration - tolerance:
                return False

        # 재생 시작 후 8초 안에 끊긴 경우
        if elapsed < STREAM_EARLY_EXIT_SECONDS:
            return True
        # 길이가 긴 곡(30초 이상)이 절반 또는 20초 미만에서 끊긴 경우
        if duration is not None and duration >= STREAM_FAILURE_MIN_DURATION:
            if elapsed < min(duration * STREAM_FAILURE_RATIO, STREAM_FAILURE_CAP_SECONDS):
                return True
        return False

    async def _recover_from_pipe_failure(
        self,
        state: GuildState,
        track: Track,
        pipe_failure: Optional[Dict[str, object]],
    ) -> None:
        """파이프 재생 실패를 다음 player_client 재시도나 로컬 폴백으로 넘긴다.

        pipe_failure 가 있으면(yt-dlp 가 403·'봇 확인' 등으로 비정상 종료) 같은 곡을
        다음 클라이언트로 대기열 맨 앞에 다시 넣고, 더 시도할 클라이언트가 없거나
        pipe_failure 가 없으면 임시 파일로 한 번 내려받아 재시도한다.
        """
        pipe_retry_track: Optional[Track] = None
        if (
            pipe_failure is not None
            and track.local_path is None
            and not track.retried_download
            and track.webpage_url
        ):
            next_client = next_pipe_player_client(track.pipe_player_client)
            if next_client is not None:
                pipe_retry_track = replace(
                    track, pipe_player_client=next_client
                )
        if pipe_retry_track is not None:
            state.queue.appendleft(pipe_retry_track)
            # 중간 재시도는 Termux 로그에만 남기고 디스코드 채팅에는 보내지 않는다
            logger.warning(
                "yt-dlp 파이프 재생 실패(code=%s) — %s 클라이언트로 1회 재시도: %s",
                pipe_failure.get("returncode"),
                pipe_retry_track.pipe_player_client,
                track.title,
            )
            return
        fallback_track: Optional[Track] = None
        if (
            track.local_path is None
            and not track.retried_download
            and track.webpage_url
        ):
            # 숨은 로컬 폴백 시도도 로그에만 남긴다
            logger.warning(
                "yt-dlp 파이프 재생 실패 — 임시 파일 다운로드 폴백 시도: %s",
                track.title,
            )
            fallback_track = await self._create_fallback_track(track)
        if fallback_track is not None:
            state.queue.appendleft(fallback_track)
            logger.warning(
                "임시 파일 다운로드 폴백 준비 완료 — 로컬 재생으로 1회 재시도: %s",
                track.title,
            )
            return
        # 모든 재시도와 로컬 폴백까지 실패해 건너뛸 때만 디스코드에 한 줄 알린다
        await self.notify(
            state,
            f"⚠️ **{safe_title(track.title, 50)}** 재생 중 문제가 생겨 "
            "다음 곡으로 넘어갔어요.",
        )

    async def advance(
        self,
        guild: discord.Guild,
        state: GuildState,
        *,
        finished_token: Optional[int] = None,
        error: Optional[Exception] = None,
        search_seconds: Optional[float] = None,
        play_started_at: Optional[float] = None,
    ) -> None:
        """다음 곡을 꺼내 재생한다. (재생 종료 콜백 포함)"""
        async with state.lock:
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                self.cancel_crossfade(state, restore=False)
                self._cleanup_source(state.current_source)
                state.current_source = None
                state.current_raw_source = None
                state.token_holder = None
                self._cleanup_track(state.current)
                state.current = None
                state.current_started_at = None
                state.playback_clock = None
                state.skip_requested = False
                return

            if finished_token is not None:
                if finished_token != state.token:
                    return  # 이미 지나간 곡의 콜백
            elif vc.is_playing() or vc.is_paused():
                return  # 이미 재생 중이면 가로채지 않는다

            finished = state.current
            skip_requested = state.skip_requested
            state.skip_requested = False

            if finished is not None:
                # Bot UI 14.4: 이전 곡의 크로스페이드 감시·예약 소스를 먼저 정리한다
                self.cancel_crossfade(state, restore=False)
                # 이전 곡의 파이프(yt-dlp·ffmpeg) 프로세스를 정리한다.
                # 정리하기 전에 yt-dlp 가 스스로 비정상 종료(403·'봇 확인' 등)했는지와
                # 직통 스트림 소스였는지 확인해 둔다.
                pipe_failure = self._snapshot_pipe_failure(state.current_source)
                was_direct_source = self._source_is_direct_stream(state.current_source)
                self._cleanup_source(state.current_source)
                state.current_source = None
                state.current_raw_source = None
                failed = self.is_abnormal_stream_end(state, finished, error, skip_requested)
                if failed:
                    if error is not None:
                        logger.warning("재생 오류: %r", error)
                    else:
                        elapsed = (
                            time.monotonic() - state.current_started_at
                            if state.current_started_at is not None
                            else 0.0
                        )
                        logger.warning(
                            "스트리밍이 비정상 종료됨(error=None, 재생 %.1f초, 길이 %s) "
                            "— 폴백 시도: %s",
                            elapsed,
                            finished.duration,
                            finished.title,
                        )
                    if was_direct_source and not finished.direct_attempted:
                        # 직통 스트림이 중간에 끊겼으면 먼저 기존 yt-dlp 파이프로 1회 재시도한다
                        finished.direct_attempted = True
                        state.queue.appendleft(finished)
                        logger.warning(
                            "직통 스트림 재생이 비정상 종료됨 — yt-dlp 파이프로 1회 재시도: %s",
                            finished.title,
                        )
                    else:
                        await self._recover_from_pipe_failure(
                            state, finished, pipe_failure
                        )
                        self._cleanup_track(finished)
                elif skip_requested:
                    self._cleanup_track(finished)
                elif state.repeat in (RepeatMode.ONE, RepeatMode.ALL):
                    # Bot UI 14.3: 반복 재생은 곡이 끝난 직후 0.3초 직통 스트림으로 바로 다시 시작해야 한다.
                    # 1회차에 direct_attempted=True 가 남으면 2회차부터 느린 yt-dlp 파이프(10~15초)로
                    # 떨어지므로, 다시 대기열에 넣기 전에 직통 스트림 재시도 상태를 초기화한다.
                    # stream_url 은 그대로 둔다 — 실제로 403 이 나면 기존 재시도 로직이 새 URL 로 갱신한다.
                    finished.direct_attempted = False
                    finished.direct_retry_count = 0
                    finished.direct_failed_clients.clear()
                    if getattr(finished, "seek_seconds", 0):
                        finished.seek_seconds = 0
                    if state.repeat == RepeatMode.ONE:
                        state.queue.appendleft(finished)
                    else:
                        state.queue.append(finished)
                else:
                    self._cleanup_track(finished)
            state.current_started_at = None
            state.playback_clock = None

            advance_started_at = (
                play_started_at if play_started_at is not None else time.monotonic()
            )
            base_search_seconds = max(0.0, float(search_seconds or 0.0))

            while state.queue:
                track = state.queue.popleft()
                resolve_seconds = 0.0
                prebuffer_seconds = 0.0
                resolve_cache: Optional[str] = None
                resolve_tries: Optional[int] = None
                mode = "download"
                client_name: Optional[str] = None
                if track.needs_stream_resolution:
                    # 플레이리스트에서 지연 추출한 곡: 재생 직전에 스트림 URL을 채운다
                    resolve_started = time.monotonic()
                    try:
                        await self.resolve_track_stream(track)
                    except MusicError as exc:
                        logger.warning(
                            "대기열 곡을 건너뜀(스트림 추출 실패): %s — %s", track.title, exc
                        )
                        self._cleanup_track(track)
                        await self.notify(
                            state,
                            f"⚠️ **{safe_title(track.title, 50)}** 은(는) 재생할 수 없어 "
                            f"건너뛰었어요. ({exc})",
                        )
                        continue
                    except Exception as exc:
                        logger.exception("대기열 곡 스트림 추출 중 예외: %s", track.title)
                        self._cleanup_track(track)
                        await self.notify(
                            state,
                            f"⚠️ **{safe_title(track.title, 50)}** 을(를) 재생하지 못했어요: {exc}",
                        )
                        continue
                    finally:
                        resolve_seconds += time.monotonic() - resolve_started
                try:
                    raw_source: Optional[discord.AudioSource] = None
                    if track.local_path:
                        mode = "download"
                        client_name = get_last_working_player_client()
                        raw_source = discord.FFmpegPCMAudio(
                            track.local_path,
                            before_options=build_ffmpeg_before_options(
                                track.http_headers, local_path=track.local_path
                            ),
                            options=FFMPEG_OPTIONS,
                        )
                    else:
                        stream_url = (track.stream_url or "").strip()
                        direct_headers = dict(track.http_headers or {})
                        direct_client = (
                            track.stream_player_client or get_last_working_player_client()
                        )
                        # ── 1) 직통 URL → ffmpeg 빠른 경로 (yt-dlp 서브프로세스 콜드 스타트 없음) ──
                        if (
                            not track.direct_attempted
                            and not is_http_stream_url(stream_url)
                            and track.webpage_url
                        ):
                            # 검색·플레이리스트 지연 트랙: 이미 읽어 둔 in-process yt_dlp 로 직통 URL 을 뽑는다
                            resolve_started = time.monotonic()
                            direct_extract_kwargs: Dict[str, object] = {}
                            if (
                                track.direct_retry_count > 0
                                and track.direct_failed_clients
                            ):
                                # 시작에 실패한 클라이언트(예: 403 visionos)를 건너뛰고
                                # 느린 tv_samsung·None 도 빼고 다시 뽑는다
                                direct_extract_kwargs["exclude_clients"] = (
                                    direct_stream_retry_skip_clients(
                                        track.direct_failed_clients
                                    )
                                )
                            try:
                                async with self._extract_semaphore:
                                    direct_result = await asyncio.to_thread(
                                        self._extract_direct_stream_sync,
                                        track.webpage_url,
                                        **direct_extract_kwargs,
                                    )
                            except Exception:
                                logger.debug(
                                    "직통 스트림 추출 준비 중 예외(무시)", exc_info=True
                                )
                                direct_result = None
                            resolve_seconds += time.monotonic() - resolve_started
                            if direct_result is not None:
                                resolve_cache = (
                                    "hit" if direct_result.from_cache else "miss"
                                )
                                resolve_tries = direct_result.attempts
                                stream_url = direct_result.url
                                direct_headers = direct_result.http_headers
                                direct_client = direct_result.player_client
                                track.stream_url = stream_url
                                track.http_headers = direct_headers
                                track.stream_player_client = direct_client
                                track.stream_from_cache = direct_result.from_cache
                        if not track.direct_attempted and is_http_stream_url(stream_url):
                            direct_source: Optional[DirectStreamAudioSource] = None
                            try:
                                direct_source = DirectStreamAudioSource(
                                    stream_url,
                                    http_headers=direct_headers,
                                    player_client=direct_client,
                                )
                            except Exception:
                                logger.debug(
                                    "직통 스트림 소스 생성 실패 — 파이프로 폴백",
                                    exc_info=True,
                                )
                                direct_source = None
                            if direct_source is not None:
                                # play() 전에 0.6초(30프레임)를 미리 채워 둔다.
                                # (첫 read() 가 스트림 연결로 멈추면 AudioPlayer 가 뒤처졌다가
                                #  곡 초반을 배속으로 따라잡는 현상이 생긴다)
                                token_before_prebuffer = state.token
                                prebuffer_started = time.monotonic()
                                buffered = await asyncio.to_thread(direct_source.prebuffer)
                                prebuffer_seconds += time.monotonic() - prebuffer_started
                                if (
                                    state.skip_requested
                                    or state.token != token_before_prebuffer
                                    or direct_source._closed
                                    or not vc.is_connected()
                                ):
                                    action = self._handle_prebuffer_cancelled(
                                        state, track, direct_source, vc, token_before_prebuffer
                                    )
                                    if action == "return":
                                        return
                                    continue
                                if buffered > 0:
                                    raw_source = direct_source
                                    mode = "direct"
                                    client_name = direct_client
                                    remember_working_player_client(direct_client)
                                else:
                                    direct_source.cleanup()
                                    if track.webpage_url:
                                        invalidate_cached_direct_stream_result(
                                            track.webpage_url
                                        )
                                    # 시작에 실패한 클라이언트(예: 403 visionos)는 기억에서 지우고
                                    # 재시도에서 건너뛴다 — 실패 클라이언트로 고정되지 않게 한다
                                    forget_working_player_client(direct_client)
                                    if (
                                        direct_client is not None
                                        and direct_client
                                        not in track.direct_failed_clients
                                    ):
                                        track.direct_failed_clients.append(
                                            direct_client
                                        )
                                    if (
                                        track.stream_from_cache
                                        and not track.cache_refresh_attempted
                                        and track.webpage_url
                                    ):
                                        # 캐시된 URL 이 시작에 실패 → 캐시를 버리고 새로 추출해 1회 재시도
                                        track.cache_refresh_attempted = True
                                        track.stream_url = ""
                                        track.http_headers = {}
                                        track.stream_player_client = None
                                        track.stream_from_cache = False
                                        state.queue.appendleft(track)
                                        logger.warning(
                                            "캐시된 직통 스트림 URL 시작 실패(선버퍼 0프레임) — "
                                            "캐시를 버리고 새로 추출: %s",
                                            track.title,
                                        )
                                        continue
                                    retry_clients = direct_stream_retry_clients(
                                        track.direct_failed_clients
                                    )
                                    if (
                                        track.webpage_url
                                        and track.stream_player_client is not None
                                        and retry_clients
                                        and track.direct_retry_count
                                        < DIRECT_STREAM_START_FAILURE_MAX_RETRIES
                                    ):
                                        # 바로 파이프로 폴백하지 않고 실패 클라이언트를 건너뛰어
                                        # 다음 직통 클라이언트로 1~2회만 재시도한다
                                        track.direct_retry_count += 1
                                        track.stream_url = ""
                                        track.http_headers = {}
                                        track.stream_player_client = None
                                        track.stream_from_cache = False
                                        state.queue.appendleft(track)
                                        logger.warning(
                                            "직통 스트림 시작 실패(선버퍼 0프레임, client=%s) — "
                                            "%s 클라이언트로 재시도(%d/%d): %s",
                                            direct_client or "default",
                                            retry_clients[0] or "default",
                                            track.direct_retry_count,
                                            DIRECT_STREAM_START_FAILURE_MAX_RETRIES,
                                            track.title,
                                        )
                                        continue
                                    track.direct_attempted = True
                                    logger.warning(
                                        "직통 스트림 시작 실패(선버퍼 0프레임) — "
                                        "yt-dlp 파이프로 폴백: %s",
                                        track.title,
                                    )
                        # ── 2) 기존 yt-dlp → ffmpeg 파이프 실시간 스트리밍 폴백 ──
                        if raw_source is None and track.webpage_url:
                            used_client = track.pipe_player_client
                            if used_client is None:
                                # 파이프는 기존 폴백 순서(android → web_embedded → web_safari)를 쓰므로
                                # 그 순서에 없는 직통 전용 클라이언트(visionos 등)는 맨 앞에 두지 않는다
                                remembered = get_last_working_player_client()
                                if remembered in PIPE_PLAYER_CLIENT_SEQUENCE:
                                    used_client = remembered
                                else:
                                    used_client = PIPE_PLAYER_CLIENT_SEQUENCE[0]
                            track.pipe_player_client = used_client
                            raw_source = PipedYTDLSource(
                                track.webpage_url,
                                player_client=used_client,
                            )
                            token_before_prebuffer = state.token
                            prebuffer_started = time.monotonic()
                            buffered = await asyncio.to_thread(raw_source.prebuffer)
                            prebuffer_seconds += time.monotonic() - prebuffer_started
                            if (
                                state.skip_requested
                                or state.token != token_before_prebuffer
                                or raw_source._closed
                                or not vc.is_connected()
                            ):
                                action = self._handle_prebuffer_cancelled(
                                    state, track, raw_source, vc, token_before_prebuffer
                                )
                                if action == "return":
                                    return
                                continue
                            if buffered <= 0:
                                # 즉시 EOF → 파이프 시작 실패. 가짜 재생 없이 바로 복구한다
                                pipe_failure = raw_source.failure_snapshot()
                                raw_source.cleanup()
                                logger.warning(
                                    "yt-dlp 파이프 시작 실패(선버퍼 0프레임, code=%s, "
                                    "player_client=%s): %s",
                                    pipe_failure.get("returncode") if pipe_failure else None,
                                    used_client or "default",
                                    track.title,
                                )
                                await self._recover_from_pipe_failure(
                                    state, track, pipe_failure
                                )
                                self._cleanup_track(track)
                                continue
                            mode = "pipe"
                            client_name = used_client
                            remember_working_player_client(used_client)
                        if raw_source is None:
                            if not track.direct_attempted and track.stream_url:
                                # URL 이 http/https 가 아니어도 기존처럼 FFmpeg 에 직접 넘겨 본다
                                raw_source = discord.FFmpegPCMAudio(
                                    track.stream_url,
                                    before_options=build_ffmpeg_before_options(
                                        track.http_headers
                                    ),
                                    options=FFMPEG_OPTIONS,
                                )
                                mode = "direct"
                                client_name = get_last_working_player_client()
                            else:
                                logger.warning(
                                    "재생할 스트림 URL 이 없어 건너봀: %s", track.title
                                )
                                self._cleanup_track(track)
                                continue
                    # PCMVolumeTransformer로 감싸 재생 중에도 볼륨을 바로 바꿀 수 있게 한다
                    # Bot UI 17.4: 실제로 내보낸 PCM 프레임을 재는 드리프트 없는 재생 시계
                    playback_clock = PlaybackClock(0.0)
                    source = ClockPCMVolumeTransformer(
                        raw_source, volume=state.volume, clock=playback_clock
                    )
                    state.token += 1
                    token = state.token
                    # Bot UI 14.4: 크로스페이드 인계 때 토큰을 바꿔치기할 수 있는 1칸 상자
                    token_box = [token]
                    state.token_holder = token_box
                    state.current = track
                    state.current_source = source
                    state.current_raw_source = raw_source
                    state.playback_clock = playback_clock
                    vc.play(
                        source,
                        after=lambda e, gid=guild.id, box=token_box: self._after_callback(
                            gid, box[0], e
                        ),
                    )
                    # Bot UI 12.0: play() 직후부터 백그라운드 리더가 1.5초치 PCM 을 계속 채워
                    # 링 버퍼를 유지한다 (선버퍼 30프레임을 먼저 꺼내는 동안 벌써 채워진다)
                    start_reader = getattr(raw_source, "start_background_reader", None)
                    if callable(start_reader):
                        start_reader()
                    state.current_started_at = time.monotonic()
                    # Bot UI 14.4: 곡이 끝나기 (crossfade + 3)초 전에 다음 곡을 준비하는 감시 시작
                    # (Bot UI 17.4: 감시도 벽시계가 아닌 이 프레임 시계로 남은 시간을 잰다)
                    self._start_crossfade_watch(
                        guild, state, track, raw_source, token, token_box
                    )
                    # Bot UI 16.4: 대기열 #1 이 새로 생겼으면 20초 리드 타임을 기다리지 않고 바로 미리 푼다
                    self._prefetch_queue_head_now(getattr(guild, "id", None), state)
                    # Bot UI 12.4: 곡이 시작되자마자 웹 대시보드에 새 상태를 푸시한다
                    self._notify_dashboard_status(guild.id)
                    # 단계별 소요 시간을 Termux 로그 한 줄로 남긴다 (다음 ?재생 때 병목 진단용)
                    logger.info(
                        "%s",
                        format_play_timing_log(
                            track.title,
                            search=base_search_seconds,
                            resolve=resolve_seconds,
                            prebuffer=prebuffer_seconds,
                            total=time.monotonic() - advance_started_at,
                            mode=mode,
                            client=client_name,
                            cache=resolve_cache,
                            tries=resolve_tries,
                        ),
                    )
                except discord.opus.OpusNotLoaded:
                    logger.exception("libopus 미로드로 재생 실패")
                    self._cleanup_source(state.current_source)
                    state.current_source = None
                    state.current_raw_source = None
                    self._cleanup_track(track)
                    state.current = None
                    state.current_started_at = None
                    state.playback_clock = None
                    await self.notify(
                        state,
                        "⚠️ libopus를 불러오지 못했어요. Termux에서 `pkg install ffmpeg` 후 "
                        "봇을 다시 켜 주세요.",
                    )
                    return
                except Exception as exc:
                    logger.exception("곡 재생 시작 실패: %s", track.title)
                    self._cleanup_source(state.current_source)
                    state.current_source = None
                    state.current_raw_source = None
                    self._cleanup_track(track)
                    state.current = None
                    state.current_started_at = None
                    state.playback_clock = None
                    await self.notify(
                        state,
                        f"⚠️ **{safe_title(track.title, 50)}** 을(를) 재생하지 못했어요: {exc}",
                    )
                    continue

                # 플레이어 메시지 갱신은 백그라운드 디바운스 태스크로 맡기고 바로 반환한다.
                # (state.lock을 잡은 채 PATCH를 기다리지 않아 재생 전환이 밀리지 않는다)
                self.request_player_update(state, create_if_missing=True)
                return

            # 대기열이 비었다
            self.cancel_crossfade(state, restore=False)
            state.current = None
            state.current_source = None
            state.current_raw_source = None
            state.current_started_at = None
            state.playback_clock = None
            state.token += 1
            self.request_player_update(state, create_if_missing=True)
            # Bot UI 12.4: 곡이 끝나 멈출 때도 대시보드에 즉시 알린다
            self._notify_dashboard_status(guild.id)

    @staticmethod
    def _build_seek_pipe_source(track: Track, offset: float) -> "PipedYTDLSource":
        """탐색(seek)용 yt-dlp 파이프 소스 — stdin 파이프는 출력 `-ss` 로 건너뛴다."""
        used_client = track.pipe_player_client
        if used_client is None:
            remembered = get_last_working_player_client()
            used_client = (
                remembered
                if remembered in PIPE_PLAYER_CLIENT_SEQUENCE
                else PIPE_PLAYER_CLIENT_SEQUENCE[0]
            )
        track.pipe_player_client = used_client
        return PipedYTDLSource(
            track.webpage_url,
            player_client=used_client,
            start_seconds=offset,
        )

    async def _prebuffer_seek_source(
        self,
        raw_source: discord.AudioSource,
        timeout_seconds: float = SEEK_PREBUFFER_TIMEOUT_SECONDS,
    ) -> Tuple[int, float]:
        """탐색용 새 소스를 선버퍼링한다 (Bot UI 17.4: 상한 시간 — 멈춘 ffmpeg 에서 잠기지 않게).

        시간 안에 프레임이 안 오면 소스를 정리(ffmpeg 종료)해 `read()` 를 깨우고 0을 돌려준다.
        선버퍼가 없는 소스(로컬 FFmpegPCMAudio)는 그대로 재생할 수 있으므로 (1, 0.0) 이다.
        돌려주는 값: (채운 프레임 수, 걸린 시간 ms).
        """
        prebuffer = getattr(raw_source, "prebuffer", None)
        if not callable(prebuffer):
            return 1, 0.0
        started = time.monotonic()
        try:
            buffered = await asyncio.wait_for(
                asyncio.to_thread(prebuffer),
                timeout=max(0.5, float(timeout_seconds)),
            )
        except asyncio.TimeoutError:
            logger.warning(
                "탐색 선버퍼링 시간 초과(%.1fs) — 소스를 정리하고 다른 경로로 재시도",
                float(timeout_seconds),
            )
            try:
                self._cleanup_source(raw_source)
            except Exception:
                pass
            return 0, (time.monotonic() - started) * 1000.0
        except Exception:
            logger.debug("탐색 선버퍼링 중 오류 — 소스 정리", exc_info=True)
            try:
                self._cleanup_source(raw_source)
            except Exception:
                pass
            return 0, (time.monotonic() - started) * 1000.0
        elapsed_ms = (time.monotonic() - started) * 1000.0
        buffered_count = int(buffered or 0)
        if buffered_count <= 0:
            try:
                self._cleanup_source(raw_source)
            except Exception:
                pass
        return buffered_count, elapsed_ms

    async def _recover_seek_source(
        self,
        track: Track,
        offset: float,
        failed_kind: str,
    ) -> Optional[Tuple[discord.AudioSource, str, bool, float]]:
        """Bot UI 17.4: 탐색(seek) 소스가 시작에 실패했을 때 복구 경로를 차례로 시도한다.

        1) 만료·실패한 직통 URL 캐시를 버리고 새 URL 재추출 → 그 URL 로 입력 -ss 선버퍼링
        2) yt-dlp 파이프 + 출력 -ss (PipedYTDLSource)
        돌려주는 값: (소스, source_kind, input_seek, prebuffer_ms) — 모두 실패하면 None.
        """
        if failed_kind == "direct":
            client = track.stream_player_client or get_last_working_player_client()
            forget_working_player_client(client)
            if client is not None and client not in track.direct_failed_clients:
                track.direct_failed_clients.append(client)
            if track.webpage_url:
                try:
                    invalidate_cached_direct_stream_result(track.webpage_url)
                except Exception:
                    pass
            track.stream_url = ""
            track.http_headers = {}
            track.stream_player_client = None
            track.stream_from_cache = False
            if track.webpage_url and not track.direct_attempted:
                excluded = direct_stream_retry_skip_clients(track.direct_failed_clients)
                fresh = None
                try:
                    async with self._extract_semaphore:
                        fresh = await asyncio.to_thread(
                            self._extract_direct_stream_sync,
                            track.webpage_url,
                            exclude_clients=excluded,
                        )
                except Exception:
                    logger.debug("탐색 중 직통 URL 재추출 실패(무시)", exc_info=True)
                    fresh = None
                if fresh is not None and is_http_stream_url(fresh.url):
                    fresh_source: Optional[DirectStreamAudioSource] = None
                    try:
                        fresh_source = DirectStreamAudioSource(
                            fresh.url,
                            http_headers=dict(fresh.http_headers or {}),
                            player_client=fresh.player_client,
                            start_seconds=offset,
                        )
                    except Exception:
                        logger.debug("탐색 직통 소스 재생성 실패(무시)", exc_info=True)
                        fresh_source = None
                    if fresh_source is not None:
                        buffered, prebuffer_ms = await self._prebuffer_seek_source(
                            fresh_source, SEEK_PREBUFFER_TIMEOUT_SECONDS
                        )
                        if buffered > 0:
                            track.stream_url = fresh.url
                            track.http_headers = dict(fresh.http_headers or {})
                            track.stream_player_client = fresh.player_client
                            track.stream_from_cache = False
                            logger.info(
                                "탐색 직통 URL 재추출 성공 — 새 URL 로 탐색 재시도: %s",
                                safe_title(getattr(track, "title", ""), 40),
                            )
                            return fresh_source, "direct", True, prebuffer_ms
                        self._cleanup_source(fresh_source)
                # 새 직통 URL 로도 탐색 시작 실패 → 이 곡은 파이프 경로로
                track.direct_attempted = True
        if track.webpage_url:
            if failed_kind == "pipe":
                # 파이프 첫 시도가 실패했으면 다음 player_client 로 한 번 더 시도한다
                next_client = next_pipe_player_client(track.pipe_player_client)
                if next_client is not None:
                    track.pipe_player_client = next_client
            pipe_source: Optional[PipedYTDLSource] = None
            try:
                pipe_source = self._build_seek_pipe_source(track, offset)
            except Exception:
                logger.debug("탐색 파이프 소스 생성 실패(무시)", exc_info=True)
                pipe_source = None
            if pipe_source is not None:
                buffered, prebuffer_ms = await self._prebuffer_seek_source(
                    pipe_source, SEEK_PIPE_PREBUFFER_TIMEOUT_SECONDS
                )
                if buffered > 0:
                    logger.info(
                        "탐색 파이프 폴백으로 재시도 성공 — 출력 -ss: %s",
                        safe_title(getattr(track, "title", ""), 40),
                    )
                    return pipe_source, "pipe", False, prebuffer_ms
                self._cleanup_source(pipe_source)
        return None

    async def seek_current(
        self, guild: discord.Guild, state: GuildState, position_seconds: float
    ) -> None:
        """현재 곡을 `position_seconds` 위치부터 다시 재생한다 (대시보드 탐색).

        `state.current`·대기열·반복·볼륨·일시정지 상태는 그대로 두고, ffmpeg 소스만
        `-ss <초>` 로 새로 만들어 `state.current_started_at` 기준점을 옮긴다.
        Bot UI 15.1: `-ss` 는 항상 `-i` 앞(입력 탐색 — 빠른 seek)에 넣는다. 이미 있는 직통
        stream_url 을 그대로 재사용하고, 파이프 입력만 예외적으로 출력 `-ss` 로 건너뛴다.
        이전 소스 정리(ffmpeg 종료·리더 스레드 합류)는 새 재생을 막지 않도록 백그라운드로 돌린다.
        Bot UI 17.4: 직통 URL 시작 실패(만료·403)·선버퍼링 멈춤에도 바로 실패하지 않고
        새 URL 재추출 → yt-dlp 파이프(출력 -ss) 순으로 복구하며, 재생 시계는 실제 내보낸
        PCM 프레임 기준(PlaybackClock)으로 그 위치에서 다시 시작한다.
        """
        async with state.lock:
            seek_started_at = time.monotonic()
            resolve_ms = 0.0
            prebuffer_ms = 0.0
            source_kind = "local"
            input_seek = True
            vc = guild.voice_client
            track = state.current
            if vc is None or not vc.is_connected():
                raise MusicError("봇이 음성 채널에 없어요.")
            if track is None:
                raise MusicError("지금 재생 중인 곡이 없어요.")
            if track.is_live:
                raise MusicError("라이브 스트림은 위치를 옮길 수 없어요.")
            was_paused = bool(vc.is_paused())
            was_playing = bool(vc.is_playing())
            if not (was_playing or was_paused):
                raise MusicError("지금 재생 중인 곡이 없어요.")
            offset = max(0.0, float(position_seconds))
            if track.duration is not None and track.duration > 0:
                offset = min(
                    offset,
                    max(0.0, float(track.duration) - SEEK_MIN_REMAINING_SECONDS),
                )

            raw_source: Optional[discord.AudioSource] = None
            if track.local_path:
                source_kind = "local"
                before = build_ffmpeg_before_options(
                    track.http_headers, local_path=track.local_path
                )
                seek = format_seek_seconds(offset)
                if seek:
                    before = f"-ss {seek} {before}"
                raw_source = discord.FFmpegPCMAudio(
                    track.local_path,
                    before_options=before,
                    options=FFMPEG_OPTIONS,
                )
            else:
                stream_url = (track.stream_url or "").strip()
                if is_http_stream_url(stream_url):
                    source_kind = "direct"
                    raw_source = DirectStreamAudioSource(
                        stream_url,
                        http_headers=dict(track.http_headers or {}),
                        player_client=(
                            track.stream_player_client
                            or get_last_working_player_client()
                        ),
                        start_seconds=offset,
                    )
                elif track.webpage_url:
                    # Bot UI 15.1: 파이프(yt-dlp 콜드 스타트 + 출력 -ss 디코드 건너뛰기)로 떨어지기 전에
                    # 캐시에 남아 있는 직통 URL 이 있으면 재해석 0ms 로 즉시 입력 -ss 탐색한다
                    cached_direct = None
                    if not track.direct_attempted:
                        try:
                            cached_direct = get_cached_direct_stream_result(
                                track.webpage_url
                            )
                        except Exception:
                            cached_direct = None
                    if cached_direct is not None and is_http_stream_url(
                        cached_direct.url
                    ):
                        source_kind = "direct"
                        track.stream_url = cached_direct.url
                        track.http_headers = dict(cached_direct.http_headers or {})
                        track.stream_player_client = cached_direct.player_client
                        track.stream_from_cache = True
                        raw_source = DirectStreamAudioSource(
                            cached_direct.url,
                            http_headers=dict(cached_direct.http_headers or {}),
                            player_client=cached_direct.player_client,
                            start_seconds=offset,
                        )
                    else:
                        source_kind = "pipe"
                        input_seek = False   # stdin 파이프는 출력 -ss 로만 건너뛴다
                        raw_source = self._build_seek_pipe_source(track, offset)
                elif stream_url:
                    source_kind = "ffmpeg"
                    before = build_ffmpeg_before_options(track.http_headers)
                    seek = format_seek_seconds(offset)
                    if seek:
                        before = f"-ss {seek} {before}"
                    raw_source = discord.FFmpegPCMAudio(
                        stream_url,
                        before_options=before,
                        options=FFMPEG_OPTIONS,
                    )
                else:
                    raise MusicError("이 곡은 재생 위치를 옮길 수 없어요.")

            timeout_seconds = (
                SEEK_PIPE_PREBUFFER_TIMEOUT_SECONDS
                if source_kind == "pipe"
                else SEEK_PREBUFFER_TIMEOUT_SECONDS
            )
            buffered, prebuffer_ms = await self._prebuffer_seek_source(
                raw_source, timeout_seconds
            )
            if buffered <= 0:
                # Bot UI 17.4: 만료된 직통 URL·탐색 시작 실패를 바로 실패로 끝내지 않고
                # 새 URL 재추출 → yt-dlp 파이프(출력 -ss) 순으로 복구한다
                recovered = await self._recover_seek_source(track, offset, source_kind)
                if recovered is None:
                    raise MusicError("선택한 위치에서 재생을 시작하지 못했어요.")
                raw_source, source_kind, input_seek, recovered_ms = recovered
                prebuffer_ms += recovered_ms

            # 이전 곡의 after 콜백이 다음 곡으로 넘기지 않도록 먼저 토큰을 올린다
            # Bot UI 14.4: 탐색 전 크로스페이드 예약(꺼내 둔 다음 곡 포함)을 정리한다
            self.cancel_crossfade(state, restore=True)
            state.token += 1
            token = state.token
            token_box = [token]
            state.token_holder = token_box
            old_source = state.current_source
            try:
                vc.stop()
            except Exception:
                logger.debug("탐색 전 기존 재생 정지 중 오류(무시)", exc_info=True)
            state.current_source = None
            state.current_raw_source = None
            # Bot UI 17.4: 탐색 뒤 재생 시계는 이 위치(offset)에서 실제 프레임부터 다시 센다
            playback_clock = PlaybackClock(offset)
            source = ClockPCMVolumeTransformer(
                raw_source, volume=state.volume, clock=playback_clock
            )
            state.current_source = source
            state.current = track
            state.current_raw_source = raw_source
            state.playback_clock = playback_clock
            vc.play(
                source,
                after=lambda e, gid=guild.id, box=token_box: self._after_callback(
                    gid, box[0], e
                ),
            )
            # Bot UI 12.0: 탐색 후 재생에서도 백그라운드 리더가 1.5초치 PCM 을 계속 채운다
            start_reader = getattr(raw_source, "start_background_reader", None)
            if callable(start_reader):
                start_reader()
            # Bot UI 15.1: 이전 소스 정리는 새 재생을 막지 않도록 백그라운드로 돌린다
            # (ffmpeg 종료·리더 스레드 합류를 기다리다 첫 소리가 늦어지던 것을 없앤다)
            if old_source is not None:
                try:
                    asyncio.get_running_loop().run_in_executor(
                        None, self._cleanup_source, old_source
                    )
                except Exception:
                    self._cleanup_source(old_source)
            state.current_started_at = time.monotonic() - offset
            self._start_crossfade_watch(guild, state, track, raw_source, token, token_box)
            if was_paused:
                vc.pause()
            total_ms = (time.monotonic() - seek_started_at) * 1000.0
            logger.info(
                "탐색 완료 [seek] position_s=%.2f source=%s input_seek=%s resolve_ms=%.0f prebuffer_ms=%.0f total_ms=%.0f: %s",
                offset,
                source_kind,
                "on" if (input_seek and offset > 0) else "off",
                resolve_ms,
                prebuffer_ms,
                total_ms,
                safe_title(getattr(track, "title", ""), 40),
            )
            self.request_player_update(state, create_if_missing=True)

    # ----- 명령어 처리 -----
    async def handle_play(self, ctx: commands.Context, query: str) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버(길드)에서만 사용할 수 있는 명령어예요.")
            return

        # 슬래시 명령은 3초 안에 응답해야 하므로 먼저 '생각 중' 상태로 만들어 둔다.
        # (접두사 명령에서는 아무 일도 하지 않음)
        # 429 대기·네트워크 지연으로 3초를 넘겨 인터랙션이 만료(10062)돼도 크래시하지 않는다.
        await safe_defer(ctx)

        play_started_at = time.monotonic()
        # Bot UI 12.3: 음성 채널 입장과 유튜브 추출을 동시에 시작해 대기 시간을 겹친다.
        # (예전에는 ensure_voice 가 끝난 뒤에야 extract_tracks 를 시작해 두 시간이 더해졌다)
        async def _extract_for_play():
            try:
                return await self.extract_tracks(query, ctx.author)
            except MusicError as exc:
                return exc

        voice_task = asyncio.create_task(self.ensure_voice(ctx))
        extract_task = asyncio.create_task(_extract_for_play())
        vc, extracted = await asyncio.gather(voice_task, extract_task)
        if vc is None:
            return
        if isinstance(extracted, MusicError):
            await safe_send(ctx, f"❌ {extracted}")
            return
        tracks = extracted
        search_seconds = time.monotonic() - play_started_at

        state = self.get_state(guild.id)
        state.text_channel = ctx.channel

        was_idle = (
            not state.queue
            and state.current is None
            and not vc.is_playing()
            and not vc.is_paused()
        )
        state.queue.extend(tracks)
        # Bot UI 16.4: 이미 재생 중일 때 새 곡이 대기열 #1 이 되면 20초를 기다리지 않고 바로 스트림을 미리 푼다
        self._prefetch_queue_head_now(getattr(guild, "id", None), state)

        # advance() 는 파이프 생성·선버퍼링으로 몇 초 걸릴 수 있으므로
        # 확인 메시지를 먼저 보내 디스코드가 오래 조용하지 않게 한다.
        is_playlist_query = looks_like_playlist_url(query) and (
            query.startswith("http") or "youtube" in query or "youtu.be" in query
        )
        if is_playlist_query:
            await safe_send(
                ctx,
                f"🎶 플레이리스트에서 **{len(tracks)}곡**을 대기열에 추가했어요!",
            )
        elif was_idle:
            await safe_send(ctx, f"▶️ **{safe_title(tracks[0].title, 60)}** 재생을 시작할게요!")
        elif len(tracks) == 1:
            await safe_send(
                ctx,
                f"➕ 대기열에 추가: **{safe_title(tracks[0].title, 60)}** "
                f"(대기열 {len(state.queue)}곡)",
            )
        else:
            await safe_send(ctx, f"➕ 대기열에 {len(tracks)}곡을 추가했어요.")

        await self.advance(
            guild,
            state,
            search_seconds=search_seconds,
            play_started_at=play_started_at,
        )

    async def handle_skip(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        vc = guild.voice_client
        state = self.get_state(guild.id)
        if vc is None or (not vc.is_playing() and not vc.is_paused()):
            await safe_send(ctx, "⏭️ 지금 재생 중인 곡이 없어요.")
            return

        title: Optional[str] = None
        async with state.lock:
            if state.current is not None:
                title = state.current.title
                state.skip_requested = True
                # Bot UI 14.4: 페이드 중이면 꺼내 둔 다음 곡을 대기열 맨 앞으로 되돌린다
                self.cancel_crossfade(state, restore=True)
                vc.stop()
                self._cleanup_source(state.current_source)
                state.current_source = None
                state.current_raw_source = None

        if title is None:
            await safe_send(ctx, "⏭️ 지금 재생 중인 곡이 없어요.")
        else:
            await safe_send(ctx, f"⏭️ 건너뛰었어요: **{safe_title(title, 60)}**")

    async def handle_pause(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if vc is None or not vc.is_connected():
            await safe_send(ctx, "⏸️ 봇이 음성 채널에 없어요.")
            return
        if vc.is_playing():
            vc.pause()
            await safe_send(ctx, "⏸️ 일시정지했어요. `/재개`로 다시 재생할 수 있어요.")
        elif vc.is_paused():
            await safe_send(ctx, "⏸️ 이미 일시정지 상태예요. `/재개`를 사용해 주세요.")
        else:
            await safe_send(ctx, "지금 재생 중인 곡이 없어요.")

    async def handle_resume(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        vc = guild.voice_client if guild else None
        if vc is None or not vc.is_connected():
            await safe_send(ctx, "▶️ 봇이 음성 채널에 없어요.")
            return
        if vc.is_paused():
            vc.resume()
            await safe_send(ctx, "▶️ 다시 재생할게요!")
        elif vc.is_playing():
            await safe_send(ctx, "▶️ 이미 재생 중이에요.")
        else:
            await safe_send(ctx, "재생 중인 곡이 없어요. `/재생`으로 노래를 틀어 보세요.")

    async def handle_stop(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        vc = guild.voice_client
        state = self.get_state(guild.id)
        if vc is None or not vc.is_connected():
            await safe_send(ctx, "⏹️ 봇이 음성 채널에 없어요.")
            return

        async with state.lock:
            self.cancel_crossfade(state, restore=False)
            removed = list(state.queue)
            if state.current is not None:
                removed.append(state.current)
            state.queue.clear()
            state.repeat = RepeatMode.OFF
            state.skip_requested = False
            state.current = None
            state.current_started_at = None
            state.playback_clock = None
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            else:
                state.token += 1
                # state.lock을 잡은 채 PATCH를 기다리지 않고 백그라운드로 바로 예약한다
                self.request_player_update(state, create_if_missing=True, force=True)
            self._cleanup_source(state.current_source)
            state.current_source = None
            state.current_raw_source = None
            self._cleanup_tracks(removed)

        await safe_send(ctx, "⏹️ 재생을 멈추고 대기열을 비웠어요. (봇은 채널에 그대로 있어요)")

    async def handle_leave(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        vc = guild.voice_client
        state = self.get_state(guild.id)
        if vc is None or not vc.is_connected():
            await safe_send(ctx, "👋 봇이 이미 음성 채널에 없어요.")
            return

        async with state.lock:
            self.cancel_crossfade(state, restore=False)
            removed = list(state.queue)
            if state.current is not None:
                removed.append(state.current)
            state.queue.clear()
            state.repeat = RepeatMode.OFF
            state.skip_requested = False
            state.current = None
            state.current_started_at = None
            state.playback_clock = None
            state.token += 1  # 나가면서 생기는 콜백은 무시
            await vc.disconnect(force=False)
            self._cleanup_source(state.current_source)
            state.current_source = None
            state.current_raw_source = None
            self._cleanup_tracks(removed)

        self.cancel_pending_player_update(state)
        if state.player_message is not None:
            try:
                await asyncio.wait_for(
                    state.player_message.edit(
                        embed=discord.Embed(
                            description="👋 음성 채널에서 나왔어요. 또 부르면 바로 갈게요!",
                            color=COLOR_IDLE,
                        ),
                        view=None,
                    ),
                    timeout=PLAYER_EDIT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                logger.warning("나가기 플레이어 메시지 수정 시간 초과")
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                if not is_expired_interaction_error(exc):
                    logger.warning("나가기 플레이어 메시지 수정 실패: %s", exc)
            state.player_message = None
            if state.player_view is not None:
                state.player_view.stop()
                state.player_view = None

        await safe_send(ctx, "👋 음성 채널에서 나왔어요.")

    async def handle_queue(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        state = self.get_state(guild.id)
        await safe_send(ctx, embed=self.build_queue_embed(state))

    async def handle_now_playing(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        state = self.get_state(guild.id)
        view = PlayerView(self, guild.id)
        await safe_send(ctx, embed=self.build_now_playing_embed(state), view=view)

    async def handle_repeat(self, ctx: commands.Context, mode: Optional[str]) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        state = self.get_state(guild.id)
        if mode is None:
            state.repeat = state.repeat.next_mode()
        else:
            parsed = RepeatMode.parse(mode)
            if parsed is None:
                await safe_send(ctx, "❌ 반복 모드는 `꺼짐`, `한곡`, `전체` 중 하나로 입력해 주세요.")
                return
            state.repeat = parsed

        await self.refresh_player_message(state)
        await safe_send(ctx, f"🔁 반복 모드: **{state.repeat.label}**")

    def apply_volume(self, state: GuildState, vc, level: int) -> int:
        """볼륨(%)을 0~100으로 고정해 state와 재생 중인 소스에 즉시 반영한다."""
        clamped = max(VOLUME_MIN, min(VOLUME_MAX, int(level)))
        state.volume = clamped / 100.0
        source = getattr(vc, "source", None)
        if isinstance(source, discord.PCMVolumeTransformer):
            source.volume = state.volume
        return clamped

    async def handle_volume(self, ctx: commands.Context, level: Optional[int]) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버(길드)에서만 사용할 수 있는 명령어예요.")
            return
        state = self.get_state(guild.id)
        if level is None:
            await safe_send(ctx, f"🔊 현재 볼륨: **{volume_percent(state.volume)}%**")
            return
        if not (VOLUME_MIN <= level <= VOLUME_MAX):
            await safe_send(ctx, f"❌ {VOLUME_RANGE_ERROR}")
            return

        applied = self.apply_volume(state, guild.voice_client, level)
        await self.refresh_player_message(state)
        await safe_send(ctx, f"🔊 볼륨을 **{applied}%**로 설정했어요.")

    async def handle_shuffle(self, ctx: commands.Context) -> None:
        guild = ctx.guild
        if guild is None:
            await safe_send(ctx, "서버에서만 사용할 수 있는 명령어예요.")
            return
        state = self.get_state(guild.id)
        if len(state.queue) < 2:
            await safe_send(ctx, "🔀 대기열에 2곡 이상 있어야 순서를 섞을 수 있어요.")
            return
        items = list(state.queue)
        random.shuffle(items)
        state.queue.clear()
        state.queue.extend(items)
        await self.refresh_player_message(state)
        await safe_send(ctx, f"🔀 대기열 {len(items)}곡의 순서를 섞었어요!")

    # ----- OP.GG 전적 -----
    def build_record_embed(self, profile: SummonerProfile) -> discord.Embed:
        display_name = safe_plain_text(profile.name, 40)
        display_tag = safe_plain_text(profile.tag, 20)
        embed = discord.Embed(
            title=f"{display_name}#{display_tag} 전적",
            url=profile.url or None,
            color=COLOR_PLAYING,
        )
        if profile.level is not None:
            level_text = f"**Lv. {profile.level}**"
        else:
            level_text = "**Lv. 정보 없음**"
        # 레벨과 랭크 필드 사이에 여백을 한 줄 둔다.
        embed.description = f"{level_text}\n{OPGG_EMBED_SPACER}"
        if profile.profile_icon_url:
            embed.set_thumbnail(url=profile.profile_icon_url)

        embed.add_field(
            name="솔로/듀오",
            value=_clip_embed_value(format_rank_value(profile.solo_rank)),
            inline=True,
        )
        embed.add_field(
            name="자유랭크",
            value=_clip_embed_value(format_rank_value(profile.flex_rank)),
            inline=True,
        )

        if profile.champions:
            champ_lines = [
                f"{idx}. {format_champion_line(champ)}"
                for idx, champ in enumerate(
                    profile.champions[:OPGG_MAX_CHAMPIONS], start=1
                )
            ]
            champ_value = "\n\n".join(champ_lines)
        else:
            champ_value = "챔피언 기록이 없어요."
        embed.add_field(
            name="모스트 챔피언",
            value=_clip_embed_value(champ_value),
            inline=False,
        )

        if profile.recent_games:
            game_lines = [
                format_recent_game_line(game)
                for game in profile.recent_games[:OPGG_MAX_RECENT_GAMES]
            ]
            recent_value = "\n\n".join(game_lines)
        else:
            recent_value = "최근 게임 기록이 없어요."
        embed.add_field(
            name="최근 게임",
            value=_clip_embed_value(recent_value),
            inline=False,
        )
        return embed

    async def handle_record(self, ctx: commands.Context, raw_query: str) -> None:
        try:
            query = parse_summoner_query(raw_query)
        except ValueError:
            await safe_send(
                ctx,
                f"❌ 소환사 닉네임을 입력해 주세요. 예: `{BOT_PREFIX}전적 Hide on bush#KR1`",
            )
            return

        await safe_defer(ctx)
        try:
            profile = await fetch_opgg_summoner(query)
        except OpggError as exc:
            await safe_send(ctx, f"❌ {exc}")
            return
        except Exception:
            logger.exception("OP.GG 전적 조회 중 예외")
            await safe_send(
                ctx, "❌ 전적을 불러오는 중 문제가 생겼어요. 잠시 후 다시 시도해 주세요."
            )
            return

        await safe_send(ctx, embed=self.build_record_embed(profile))

    # ----- 위키백과·나무위키 검색 -----
    def build_wiki_embed(
        self,
        summary: WikiSummary,
        web_results: Sequence[WebSearchResult] = (),
    ) -> discord.Embed:
        embed = discord.Embed(
            title=safe_plain_text(summary.title, 100),
            url=summary.wikipedia_url or None,
            description=_clip_embed_value(
                limit_summary_sentences(
                    summary.extract, max_sentences=WEB_SUMMARY_MAX_SENTENCES
                )
            ),
            color=COLOR_PLAYING,
        )
        if summary.thumbnail_url:
            embed.set_thumbnail(url=summary.thumbnail_url)
        namu_url = build_namuwiki_url(summary.title)
        google_url = build_google_search_url(summary.title)
        links = (
            f"[위키백과에서 보기]({summary.wikipedia_url})  ·  "
            f"[나무위키에서 보기]({namu_url})  ·  "
            f"[구글에서 보기]({google_url})"
        )
        web_value = format_web_search_lines(web_results)
        if web_value:
            embed.add_field(
                name=WEB_SEARCH_RESULTS_FIELD_NAME,
                value=_clip_embed_value(web_value),
                inline=False,
            )
        embed.add_field(name="더 보기", value=_clip_embed_value(links), inline=False)
        return embed

    async def handle_search(self, ctx: commands.Context, raw_query: str) -> None:
        query = (raw_query or "").strip()
        if not query:
            await safe_send(
                ctx,
                f"검색어를 입력해 주세요. 예: `{BOT_PREFIX}검색 아이유`",
            )
            return

        await safe_defer(ctx)
        # 위키백과 요약과 웹 검색 결과를 동시에 조회한다(웹 검색 실패는 빈 목록으로 흡수).
        summary_result, web_result = await asyncio.gather(
            fetch_wikipedia_summary(query),
            fetch_web_search_results(query, limit=WEB_SEARCH_MAX_RESULTS),
            return_exceptions=True,
        )
        if isinstance(web_result, BaseException) and not isinstance(
            web_result, Exception
        ):
            raise web_result  # CancelledError 등 취소는 그대로 전파
        web_results: List[WebSearchResult] = (
            [item for item in web_result if isinstance(item, WebSearchResult)]
            if isinstance(web_result, list)
            else []
        )

        if isinstance(summary_result, WikiSummary):
            await safe_send(
                ctx, embed=self.build_wiki_embed(summary_result, web_results)
            )
            return
        if isinstance(summary_result, WikiError):
            if not summary_result.not_found:
                await safe_send(ctx, f"❌ {summary_result}")
            elif web_results:
                # 위키백과에 없을 때만 대표 사진을 찾는다(위키 조회는 빠르게 유지).
                thumbnail_url = await fetch_web_image_url(query)
                await safe_send(
                    ctx,
                    embed=build_web_search_embed(
                        query, web_results, thumbnail_url=thumbnail_url
                    ),
                )
            else:
                await safe_send(ctx, build_wiki_not_found_message(query))
            return
        if isinstance(summary_result, Exception):
            logger.error("위키백과 검색 중 예외", exc_info=summary_result)
            await safe_send(
                ctx, "❌ 위키백과 문서를 불러오는 중 문제가 생겼어요. 잠시 후 다시 시도해 주세요."
            )
            return
        await safe_send(ctx, build_wiki_not_found_message(query))

    async def handle_wiki_shorthand(self, ctx: commands.Context, term: str) -> bool:
        """`?리센느`처럼 명령어가 아닌 단축 입력을 위키백과에서 찾는다.

        위키백과에 있으면 가볍게 위키 임베드만 보내고(구글·나무위키 링크 포함) 웹 검색은 생략한다.
        위키백과에 없으면 DuckDuckGo 웹 검색 상위 3개로 이어서 찾고, 둘 다 없으면 조용히 넘어간다.
        """
        cleaned = (term or "").strip()
        if not is_valid_wiki_shorthand(cleaned):
            return False
        try:
            summary = await fetch_wikipedia_summary(cleaned)
        except WikiError as exc:
            if not exc.not_found:
                logger.debug("위키백과 단축 검색 실패(무시): %s — %s", cleaned, exc)
                return False
            try:
                web_result, image_result = await asyncio.gather(
                    fetch_web_search_results(cleaned, limit=3),
                    fetch_web_image_url(cleaned),
                    return_exceptions=True,
                )
            except Exception:
                logger.exception("단축 검색 웹 검색 중 예외(무시): %s", cleaned)
                return False
            if isinstance(web_result, BaseException) and not isinstance(
                web_result, Exception
            ):
                raise web_result
            if isinstance(image_result, BaseException) and not isinstance(
                image_result, Exception
            ):
                raise image_result
            if isinstance(web_result, Exception):
                logger.debug(
                    "단축 검색 웹 검색 중 예외(무시): %s — %s", cleaned, web_result
                )
                return False
            web_results: List[WebSearchResult] = (
                [item for item in web_result if isinstance(item, WebSearchResult)]
                if isinstance(web_result, list)
                else []
            )
            if not web_results:
                logger.debug("위키백과·웹 검색 결과 없음(무시): %s", cleaned)
                return False
            thumbnail_url = image_result if isinstance(image_result, str) else None
            await safe_send(
                ctx,
                embed=build_web_search_embed(
                    cleaned, web_results, thumbnail_url=thumbnail_url
                ),
            )
            return True
        except Exception:
            logger.exception("위키백과 단축 검색 중 예외(무시): %s", cleaned)
            return False
        await safe_send(ctx, embed=self.build_wiki_embed(summary))
        return True

    # ----- 봇·폰 상태 (?상태) -----
    def current_session_uptime_seconds(self) -> float:
        """이번 실행이 켜져 있던 시간(초) — 재시작하면 0부터 다시 올라간다."""
        try:
            return max(0.0, time.monotonic() - float(self.started_at))
        except (TypeError, ValueError):
            return 0.0

    def current_cumulative_uptime_seconds(self) -> float:
        """이전 실행들의 누적 가동시간 + 이번 실행 시간(초)."""
        prior = coerce_uptime_seconds(getattr(self, "prior_uptime_seconds", 0.0)) or 0.0
        return prior + self.current_session_uptime_seconds()

    def status_uptime_fields(self) -> Dict[str, float]:
        """`.bot_status.json` 에 함께 기록할 누적 가동일수 기준 시각·누적 가동시간."""
        first_started = _coerce_epoch(getattr(self, "first_started_at", None))
        if first_started is None:
            first_started = DEFAULT_BOT_FIRST_STARTED_AT
        return {
            "first_started_at": first_started,
            "accumulated_uptime_seconds": self.current_cumulative_uptime_seconds(),
        }

    def record_startup_status(self, now: Optional[float] = None) -> None:
        """이전 실행 기록으로 꺼져 있던 시간을 계산하고, 새 생존 시각을 기록한다.

        `.bot_status.json` 의 `first_started_at`(누적 가동일수 기준일)과
        `accumulated_uptime_seconds`(이전 실행들의 누적 가동시간)를 읽어 이어받는다.
        기준일이 없으면 `DEFAULT_BOT_FIRST_STARTED_AT`(2026-12-21 00:00 KST)로 시드한다.
        """
        current = time.time() if now is None else now
        record = read_status_record(self.status_file_path)
        offline_at = extract_last_offline_at(record)
        if offline_at is not None and offline_at <= current:
            self.last_offline_at = offline_at
            self.last_downtime_seconds = max(0.0, current - offline_at)
        else:
            self.last_offline_at = None
            self.last_downtime_seconds = None
        first_started = extract_first_started_at(record)
        if first_started is None:
            first_started = DEFAULT_BOT_FIRST_STARTED_AT
        self.first_started_at = first_started
        self.prior_uptime_seconds = extract_accumulated_uptime_seconds(record)
        self._status_tracking = True
        write_status_record(
            self.status_file_path,
            last_alive_at=current,
            **self.status_uptime_fields(),
        )
        # 72시간 가동 이력: 꺼져 있던 빈 시간대는 offline 으로 채우고, 이번 시간대를 online 틱으로 연다
        try:
            history = read_uptime_history(self.uptime_history_path)
            if offline_at is not None and offline_at <= current:
                fill_uptime_gap(history, offline_at, current)
            record_uptime_activity(history, current, online=1)
            prune_uptime_history(history, current)
            write_uptime_history(history, self.uptime_history_path)
        except Exception:
            logger.debug("업타임 이력 시작 기록 중 오류(무시)", exc_info=True)
        if self.last_offline_at is not None:
            logger.info(
                "이전 종료: %s (%s 동안 꺼짐)",
                format_kst_timestamp(self.last_offline_at),
                format_downtime(self.last_downtime_seconds),
            )

    def record_uptime_tick(
        self,
        now: Optional[float] = None,
        *,
        online: int = 0,
        restarts: int = 0,
        shutdowns: int = 0,
    ) -> bool:
        """72시간 가동 이력의 현재 시간대 버킷에 틱·재시작·종료를 더하고 저장한다."""
        current = time.time() if now is None else now
        try:
            history = read_uptime_history(self.uptime_history_path)
            record_uptime_activity(
                history, current, online=online, restarts=restarts, shutdowns=shutdowns
            )
            prune_uptime_history(history, current)
            return write_uptime_history(history, self.uptime_history_path)
        except Exception:
            logger.debug("업타임 이력 기록 중 오류(무시)", exc_info=True)
            return False

    def mark_uptime_restart_event(self, now: Optional[float] = None) -> bool:
        """정상 재시작(?업데이트·?재시작·웹 재시작) 직전에 현재 시간대를 partial 로 표시한다."""
        return self.record_uptime_tick(now, restarts=1)

    def uptime_history_snapshot(self, now: Optional[float] = None) -> Dict[str, object]:
        """상태 페이지용 최근 72시간 막대와 가동률을 만든다."""
        current = time.time() if now is None else float(now)
        history = read_uptime_history(self.uptime_history_path)
        bars = build_uptime_history_72h(history, current)
        return {"percent": compute_uptime_72h_percent(bars), "bars": bars}

    def write_alive_heartbeat(self, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else now
        written = write_status_record(
            self.status_file_path,
            last_alive_at=current,
            **self.status_uptime_fields(),
        )
        # 30초 하트비트마다 현재 시간대를 online 틱으로 센다
        self.record_uptime_tick(current, online=1)
        return written

    def mark_clean_shutdown(self, now: Optional[float] = None) -> bool:
        current = time.time() if now is None else now
        written = write_status_record(
            self.status_file_path,
            last_alive_at=current,
            stopped_at=current,
            **self.status_uptime_fields(),
        )
        self.record_uptime_tick(current, online=1, shutdowns=1)
        return written

    async def _status_heartbeat_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_battery_check = loop.time() + LOW_BATTERY_CHECK_INTERVAL_SECONDS
        while True:
            await asyncio.sleep(STATUS_HEARTBEAT_SECONDS)
            self.write_alive_heartbeat()
            if loop.time() < next_battery_check:
                continue
            next_battery_check = loop.time() + LOW_BATTERY_CHECK_INTERVAL_SECONDS
            try:
                await self.check_low_battery_alert()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("배터리 부족 알림 확인 중 오류")

    def collect_low_battery_alert_channels(self) -> List[object]:
        """서버(길드)마다 배터리 부족 알림을 보낼 채널 1곳을 고른다."""
        channels: List[object] = []
        for guild in getattr(self, "guilds", None) or []:
            channel = choose_guild_alert_channel(guild)
            if channel is not None:
                channels.append(channel)
        return channels

    async def check_low_battery_alert(self) -> bool:
        """배터리가 15% 미만이고 충전 중이 아니면 서버 채팅에 한 번 알린다.

        한 번 보낸 뒤에는 20% 이상 회복(또는 충전 시작) 전까지 다시 보내지 않는다.
        발송 상태는 `.bot_status.json` 의 `low_battery_alerted` 로 기록·복원한다.
        """
        try:
            battery = await asyncio.to_thread(read_battery_status)
        except Exception:
            logger.exception("배터리 상태 확인 중 오류")
            return False
        if not isinstance(battery, dict):
            return False
        alerted = extract_low_battery_alerted(read_status_record(self.status_file_path))
        if should_reset_low_battery_alert(battery):
            if alerted:
                save_low_battery_alerted(False, self.status_file_path)
            return False
        if not should_send_low_battery_alert(battery, already_alerted=alerted):
            return False
        embed = build_low_battery_embed(battery)
        sent_count = 0
        for channel in self.collect_low_battery_alert_channels():
            try:
                await channel.send(embed=embed)
            except Exception as exc:
                logger.warning(
                    "배터리 부족 알림 전송 실패 (channel=%s): %s",
                    getattr(channel, "id", "?"),
                    exc,
                )
                continue
            sent_count += 1
        if sent_count > 0:
            save_low_battery_alerted(True, self.status_file_path)
        return sent_count > 0

    def start_status_heartbeat(self) -> None:
        task = self._status_heartbeat_task
        if task is not None and not task.done():
            return
        self._status_tracking = True
        self._status_heartbeat_task = self._track_background_task(
            asyncio.create_task(self._status_heartbeat_loop())
        )

    def build_status_embed(self) -> discord.Embed:
        user_name = getattr(getattr(self, "user", None), "name", None)
        title = f"{user_name} 상태" if user_name else "리마인 봇 상태"
        embed = discord.Embed(title=title, color=COLOR_PLAYING)

        embed.add_field(
            name="디스코드 핑", value=format_ping(self.latency), inline=True
        )
        embed.add_field(
            name="켜진 시간",
            value=format_uptime(time.monotonic() - self.started_at),
            inline=True,
        )

        if self.last_offline_at is not None and self.last_downtime_seconds is not None:
            offline_text = (
                f"{format_kst_timestamp(self.last_offline_at)} "
                f"({format_downtime(self.last_downtime_seconds)} 동안 꺼짐)"
            )
        else:
            offline_text = "기록 없음 (첫 실행)"
        embed.add_field(name="이전 꺼짐", value=offline_text, inline=False)

        embed.add_field(
            name="음성 연결",
            value=format_voice_text(self.voice_clients, len(self.guilds)),
            inline=False,
        )

        memory_text = format_memory_text(read_meminfo())
        if memory_text:
            embed.add_field(name="메모리 (RAM)", value=memory_text, inline=True)

        disk_text = format_disk_text(read_disk_usage())
        if disk_text:
            embed.add_field(name="저장공간", value=disk_text, inline=True)

        battery_text = format_battery_text(read_battery_status())
        if battery_text:
            embed.add_field(name="배터리", value=battery_text, inline=True)

        embed.add_field(
            name="환경", value=format_environment_text(), inline=False
        )
        embed.add_field(name="버전", value=format_bot_ui_version(), inline=False)
        return embed

    async def handle_status(self, ctx: commands.Context, option: str = "") -> None:
        """`?상태` — 봇 주인·공통 허용 사용자만. `?상태 허용|해제|금지 ...` 는 허용 관리로 보낸다."""
        tokens = (option or "").strip().split(None, 1)
        head = tokens[0] if tokens else ""
        rest = tokens[1] if len(tokens) > 1 else ""
        sub = head.lstrip("?").lower()
        if sub in UPDATE_ALLOW_SUBCOMMANDS:
            await self.handle_update_allow(ctx, rest)
            return
        if sub in UPDATE_REVOKE_SUBCOMMANDS:
            await self.handle_update_revoke(ctx, rest)
            return
        if not await self.is_update_allowed(ctx.author):
            await safe_send(ctx, UPDATE_OWNER_ONLY_MESSAGE)
            return
        await safe_send(ctx, embed=self.build_status_embed())

    async def handle_battery(self, ctx: commands.Context) -> None:
        """폰 배터리 잔량·충전 상태·온도를 보여 준다 (`?배터리` / `/배터리`). 봇 주인·공통 허용 사용자만."""
        if not await self.is_update_allowed(ctx.author):
            await safe_send(ctx, UPDATE_OWNER_ONLY_MESSAGE)
            return
        try:
            battery = await asyncio.to_thread(read_battery_status)
        except Exception:
            logger.exception("배터리 상태 읽기 중 오류")
            battery = {}
        embed = build_battery_embed(battery)
        if embed is None:
            await safe_send(ctx, BATTERY_READ_FAILED_MESSAGE)
            return
        await safe_send(ctx, embed=embed)

    async def handle_version(self, ctx: commands.Context) -> None:
        """현재 Bot UI 버전을 `𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟓.𝟎*`처럼 담백하게 보여준다."""
        await safe_send(ctx, content=format_bot_ui_brand())

    async def handle_recent_updates(self, ctx: commands.Context) -> None:
        """최근 커밋 제목 3개를 커밋 해시 없이 `?최근 업데이트 내용` 임베드로 보여 준다."""
        lines = await fetch_recent_update_lines()
        await safe_send(ctx, embed=build_recent_updates_embed(lines))

    # ----- 봇 주인 전용 업데이트 (?업데이트) -----
    async def is_bot_owner(self, user) -> bool:
        """BOT_OWNER_ID 가 있으면 그 ID 로, 없으면 봇 토큰 계정의 주인인지 확인한다."""
        if BOT_OWNER_ID:
            return getattr(user, "id", None) == BOT_OWNER_ID
        try:
            return await self.is_owner(user)
        except Exception:
            logger.exception("봇 주인 확인 중 오류")
            return False

    def resolve_owner_id_for_update_list(self) -> Optional[int]:
        """허용 목록에 보여 줄 봇 주인 ID를 찾는다 (BOT_OWNER_ID → owner_id → owner_ids)."""
        if BOT_OWNER_ID:
            return int(BOT_OWNER_ID)
        owner_id = getattr(self, "owner_id", None)
        if owner_id:
            try:
                return int(owner_id)
            except (TypeError, ValueError):
                pass
        owner_ids = getattr(self, "owner_ids", None)
        if owner_ids:
            try:
                return int(sorted(owner_ids)[0])
            except (TypeError, ValueError, IndexError):
                pass
        return None

    def update_allowed_path(self) -> str:
        """`?업데이트` 허용 목록 파일 경로 (테스트에서 바꿔 끼울 수 있게 인스턴스 값을 쓴다)."""
        return getattr(self, "update_allowed_users_path", UPDATE_ALLOWED_USERS_FILE_PATH)

    async def is_update_allowed(self, user) -> bool:
        """봇 주인이거나 `.update_allowed_users.json` · UPDATE_ALLOWED_IDS 로 허용된 사용자인지.

        `?업데이트`·`?재시작`·`?상태`·`?배터리` 가 함께 쓰는 공통 허용 목록이다.
        허용 목록 관리·단축어 전체 관리 같은 다른 주인 전용 권한에는 쓰지 않는다.
        """
        if await self.is_bot_owner(user):
            return True
        user_id = getattr(user, "id", None)
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False
        allowed = load_update_allowed_ids(self.update_allowed_path()) | parse_update_allowed_ids_env()
        return uid in allowed

    async def handle_update_allow(self, ctx: commands.Context, raw: str = "") -> None:
        """봇 주인 전용: 공통 허용 사용자 목록 보기·추가 (?업데이트허용 · ?상태허용)."""
        if not await self.is_bot_owner(ctx.author):
            await safe_send(ctx, UPDATE_OWNER_ONLY_MESSAGE)
            return
        text = (raw or "").strip()
        path = self.update_allowed_path()
        if not text or text.lower() in UPDATE_LIST_SUBCOMMANDS:
            await safe_send(
                ctx,
                format_update_allowed_list(
                    self.resolve_owner_id_for_update_list(),
                    load_update_allowed_ids(path),
                    parse_update_allowed_ids_env(),
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        target_id = resolve_update_target_user_id(ctx, text)
        if target_id is None:
            await safe_send(ctx, UPDATE_ALLOWED_USAGE_ALLOW_MESSAGE)
            return
        owner_id = self.resolve_owner_id_for_update_list()
        mention = f"<@{target_id}>"
        if owner_id is not None and target_id == owner_id:
            await safe_send(ctx, UPDATE_ALLOWED_OWNER_ALREADY_MESSAGE)
            return
        bot_user = getattr(getattr(self, "_connection", None), "user", None)
        bot_user_id = getattr(bot_user, "id", None)
        if bot_user_id is not None and target_id == int(bot_user_id):
            await safe_send(ctx, UPDATE_ALLOWED_BOT_MESSAGE)
            return
        if target_id in parse_update_allowed_ids_env():
            await safe_send(ctx, UPDATE_ALLOWED_ALREADY_MESSAGE.format(mention=mention))
            return
        allowed = load_update_allowed_ids(path)
        if target_id in allowed:
            await safe_send(ctx, UPDATE_ALLOWED_ALREADY_MESSAGE.format(mention=mention))
            return
        allowed.add(target_id)
        if not save_update_allowed_ids(allowed, path):
            await safe_send(ctx, UPDATE_ALLOWED_SAVE_ERROR_MESSAGE)
            return
        await safe_send(ctx, UPDATE_ALLOWED_ADDED_MESSAGE.format(mention=mention))

    async def handle_update_revoke(self, ctx: commands.Context, raw: str = "") -> None:
        """봇 주인 전용: 공통 허용 사용자 해제 (?업데이트해제 · ?업데이트금지 · ?상태해제 · ?상태금지)."""
        if not await self.is_bot_owner(ctx.author):
            await safe_send(ctx, UPDATE_OWNER_ONLY_MESSAGE)
            return
        text = (raw or "").strip()
        path = self.update_allowed_path()
        if not text:
            await safe_send(ctx, UPDATE_ALLOWED_USAGE_REVOKE_MESSAGE)
            return
        target_id = resolve_update_target_user_id(ctx, text)
        if target_id is None:
            await safe_send(ctx, UPDATE_ALLOWED_USAGE_REVOKE_MESSAGE)
            return
        owner_id = self.resolve_owner_id_for_update_list()
        mention = f"<@{target_id}>"
        if owner_id is not None and target_id == owner_id:
            await safe_send(ctx, UPDATE_ALLOWED_OWNER_CANNOT_REMOVE_MESSAGE)
            return
        allowed = load_update_allowed_ids(path)
        if target_id not in allowed:
            if target_id in parse_update_allowed_ids_env():
                await safe_send(ctx, UPDATE_ALLOWED_ENV_ONLY_MESSAGE.format(mention=mention))
            else:
                await safe_send(ctx, UPDATE_ALLOWED_NOT_IN_LIST_MESSAGE.format(mention=mention))
            return
        allowed.discard(target_id)
        if not save_update_allowed_ids(allowed, path):
            await safe_send(ctx, UPDATE_ALLOWED_SAVE_ERROR_MESSAGE)
            return
        await safe_send(ctx, UPDATE_ALLOWED_REMOVED_MESSAGE.format(mention=mention))

    async def restart_after_update(self) -> None:
        """정상 종료 표시를 남기고 봇을 정리한 뒤 같은 인자로 프로세스를 다시 실행한다."""
        # 재시작이 있는 시간대는 72시간 가동 이력에서 '재시작 / 점검 (일부 가동)' 으로 남긴다.
        self.mark_uptime_restart_event()
        # 재시작 직전에 정상 종료 시각을 남겨 ?상태 가 크래시로 보지 않게 한다.
        self.mark_clean_shutdown()
        try:
            await self.close()
        except Exception:
            logger.exception("재시작 전 종료 정리 중 오류 — 그래도 재시작합니다")
        restart_process()

    async def handle_restart(self, ctx: commands.Context) -> None:
        """`?재시작` — git pull 없이 봇만 재시작한다 (?업데이트 허용 사용자와 같은 권한)."""
        if not await self.is_update_allowed(ctx.author):
            await safe_send(ctx, UPDATE_OWNER_ONLY_MESSAGE)
            return
        # 안내 메시지 전송이 실패해도 재시작 자체는 막지 않는다.
        try:
            await safe_send(ctx, RESTART_ANNOUNCE_MESSAGE)
        except Exception as exc:
            logger.warning("재시작 안내 메시지 전송 실패 — 무시하고 재시작: %s", exc)
        # 재시작 후 시작 환영 메시지를 이 채널로 보내도록 기록한다 (?업데이트 와 동일).
        channel_id = getattr(getattr(ctx, "channel", None), "id", None)
        if channel_id is not None:
            save_startup_channel_id(channel_id, self.status_file_path)
        try:
            await self.restart_after_update()
        except Exception as exc:
            logger.exception("봇 재시작 실패")
            await safe_send(
                ctx,
                RESTART_FAILED_MESSAGE.format(detail=safe_plain_text(str(exc), 80)),
            )

    async def handle_update(self, ctx: commands.Context, option: str = "") -> None:
        # `?업데이트 금지 @유저` · `?업데이트 해제 @유저` · `?업데이트 허용 @유저` 처럼
        # 첫 단어가 하위 명령이면 업데이트 대신 허용 관리로 보낸다 (둘 다 봇 주인 전용).
        tokens = (option or "").strip().split(None, 1)
        head = tokens[0] if tokens else ""
        rest = tokens[1] if len(tokens) > 1 else ""
        sub = head.lstrip("?").lower()
        if sub in UPDATE_ALLOW_SUBCOMMANDS:
            await self.handle_update_allow(ctx, rest)
            return
        if sub in UPDATE_REVOKE_SUBCOMMANDS:
            await self.handle_update_revoke(ctx, rest)
            return
        if not await self.is_update_allowed(ctx.author):
            await safe_send(ctx, UPDATE_OWNER_ONLY_MESSAGE)
            return
        if head:
            await safe_send(ctx, UPDATE_ALLOWED_USAGE_UPDATE_MESSAGE)
            return

        await safe_defer(ctx)
        status_msg = await safe_send(
            ctx,
            format_update_progress_message(UPDATE_PROGRESS_START, "확인 중"),
        )
        reporter = UpdateProgressReporter(ctx, status_msg)

        try:
            fetch_code, fetch_stdout, fetch_stderr = await run_git_fetch_with_progress(
                reporter.on_git_progress_line
            )
        except asyncio.TimeoutError:
            await reporter.show_error(
                f"❌ 업데이트가 {int(UPDATE_TIMEOUT_SECONDS)}초 안에 끝나지 않아 중단했어요. "
                "인터넷 연결을 확인하고 다시 시도해 주세요."
            )
            return
        except FileNotFoundError:
            await reporter.show_error(
                "❌ git을 찾을 수 없어요. Termux에서 `pkg install git` 후 다시 시도해 주세요."
            )
            return
        except OSError as exc:
            logger.warning("git fetch 실행 오류: %s", exc)
            await reporter.show_error(
                f"❌ 업데이트 명령을 실행하지 못했어요: {safe_plain_text(str(exc), 120)}"
            )
            return

        if fetch_code != 0:
            detail = summarize_git_error(fetch_stdout, fetch_stderr)
            await reporter.show_error(format_update_error_message(detail))
            return

        if await is_head_equal_to_fetch_head():
            await reporter.show_message(UPDATE_ALREADY_LATEST_MESSAGE)
            return

        # 85%: git merge --ff-only 로 새 커밋을 적용한다 (85% → 95%)
        await reporter.show_stage(UPDATE_PROGRESS_MERGING, "병합 중")

        # merge 전의 HEAD 를 기억해 두었다가 새로 받은 커밋 제목만 골라낸다.
        prev_head = await fetch_git_head_sha()

        try:
            merge_code, merge_stdout, merge_stderr = await _run_git(
                ["merge", "--ff-only", "FETCH_HEAD"]
            )
        except asyncio.TimeoutError:
            await reporter.show_error(
                f"❌ 업데이트가 {int(UPDATE_TIMEOUT_SECONDS)}초 안에 끝나지 않아 중단했어요. "
                "인터넷 연결을 확인하고 다시 시도해 주세요."
            )
            return
        except FileNotFoundError:
            await reporter.show_error(
                "❌ git을 찾을 수 없어요. Termux에서 `pkg install git` 후 다시 시도해 주세요."
            )
            return
        except OSError as exc:
            logger.warning("git merge 실행 오류: %s", exc)
            await reporter.show_error(
                f"❌ 업데이트 명령을 실행하지 못했어요: {safe_plain_text(str(exc), 120)}"
            )
            return

        combined = f"{merge_stdout}\n{merge_stderr}"
        if merge_code != 0:
            detail = summarize_git_error(merge_stdout, merge_stderr)
            await reporter.show_error(format_update_error_message(detail))
            return
        if is_git_up_to_date_output(combined):
            await reporter.show_message(UPDATE_ALREADY_LATEST_MESSAGE)
            return

        # 95%: 적용이 끝나 재시작 준비 (95% → 100%)
        await reporter.show_stage(UPDATE_PROGRESS_RESTARTING, "재시작 준비 중")

        subjects = await fetch_git_update_subjects(prev_head)
        await reporter.show_complete(subjects)

        # 재시작 후 시작 환영 메시지를 이 채널로 보내도록 기록한다.
        channel_id = getattr(getattr(ctx, "channel", None), "id", None)
        if channel_id is not None:
            save_startup_channel_id(channel_id, self.status_file_path)

        try:
            await self.restart_after_update()
        except Exception as exc:
            logger.exception("봇 재시작 실패")
            await reporter.show_error(
                "❌ 업데이트는 됐지만 자동 재시작에 실패했어요. "
                f"터미널에서 봇을 다시 켜 주세요. ({safe_plain_text(str(exc), 80)})"
            )

    # ----- 아침 브리핑 (?브리핑 / ?브리핑설정) -----
    def start_briefing_scheduler(self) -> None:
        task = self._briefing_task
        if task is not None and not task.done():
            return
        self._briefing_task = self._track_background_task(
            asyncio.create_task(self._briefing_loop())
        )

    async def _briefing_loop(self) -> None:
        while True:
            try:
                await self.run_briefing_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("아침 브리핑 스케줄 처리 중 오류")
            await asyncio.sleep(BRIEFING_CHECK_INTERVAL_SECONDS)

    async def _resolve_channel_by_id(self, channel_id: int):
        channel = self.get_channel(channel_id)
        if channel is not None:
            return channel
        fetch_channel = getattr(self, "fetch_channel", None)
        if fetch_channel is not None:
            try:
                return await fetch_channel(channel_id)
            except Exception as exc:
                logger.warning("채널(%s)을 찾지 못했어요: %s", channel_id, exc)
        return None

    async def _resolve_briefing_channel(self, channel_id: int):
        return await self._resolve_channel_by_id(channel_id)

    # ----- 시작 환영 메시지 (Bot UI) -----
    def resolve_startup_greeting_channel_id(self) -> Optional[int]:
        """환영 메시지를 보낼 채널을 고른다.

        우선순위: WELCOME_CHANNEL_ID > 마지막 ?업데이트 채널 > 브리핑 채널 > 없음.
        """
        welcome = resolve_welcome_channel_id()
        if welcome is not None:
            return welcome
        saved = extract_startup_channel_id(read_status_record(self.status_file_path))
        if saved is not None:
            return saved
        config = read_briefing_config(self.briefing_config_path)
        for channel_id in configured_briefing_channel_ids(config):
            valid = coerce_channel_id(channel_id)
            if valid is not None:
                return valid
        return None

    async def send_startup_greeting(self) -> bool:
        """프로세스 시작 후 한 번만 `환영합니다 Bot UI ...` 메시지를 보낸다.

        게이트웨이 재연결 때 다시 보내지 않도록 `_startup_greeting_sent` 로 막는다.
        """
        if self._startup_greeting_sent:
            return False
        self._startup_greeting_sent = True
        channel_id = self.resolve_startup_greeting_channel_id()
        if channel_id is None:
            logger.debug("시작 환영 메시지를 보낼 채널이 없어 건너뜁니다.")
            return False
        channel = await self._resolve_channel_by_id(channel_id)
        if channel is None:
            logger.warning("시작 환영 메시지 채널(%s)을 찾지 못해 건너뜁니다.", channel_id)
            return False
        try:
            await channel.send(format_startup_greeting())
        except (discord.Forbidden, discord.NotFound, discord.HTTPException) as exc:
            logger.warning("시작 환영 메시지 전송 실패(%s): %s", channel_id, exc)
            return False
        return True

    async def run_briefing_tick(self, now: Optional[datetime] = None) -> List[int]:
        """채널별 설정 시각(기본 07:00~07:04 KST 창)이면 그 채널에 하루 한 번만 브리핑을 보낸다."""
        moment = to_kst(now)
        today_ymd = moment.strftime("%Y%m%d")
        config = read_briefing_config(self.briefing_config_path)
        last_sent = config.get("last_sent")
        if not isinstance(last_sent, dict):
            last_sent = {}
            config["last_sent"] = last_sent
        pending = [
            channel_id
            for channel_id, hour, minute in configured_briefing_targets(config)
            if str(last_sent.get(str(channel_id), "")) != today_ymd
            and is_briefing_window(moment, hour, minute)
        ]
        if not pending:
            return []

        targets = []
        for channel_id in pending:
            channel = await self._resolve_briefing_channel(channel_id)
            if channel is None:
                logger.warning("아침 브리핑 대상 채널(%s)을 찾지 못해 건너뜁니다.", channel_id)
                continue
            targets.append((channel_id, channel))
        if not targets:
            return []

        data = await fetch_briefing_data(moment)
        embed = build_briefing_embed(data, moment)
        sent: List[int] = []
        for channel_id, channel in targets:
            try:
                await channel.send(embed=embed)
            except Exception as exc:
                logger.warning("아침 브리핑 전송 실패(%s): %s", channel_id, exc)
                continue
            last_sent[str(channel_id)] = today_ymd
            sent.append(channel_id)
        if sent:
            write_briefing_config(config, self.briefing_config_path)
        return sent

    async def handle_meal(self, ctx: commands.Context) -> None:
        """오늘의 급식 메뉴만 조회해 임베드로 보낸다 (?급식 / /급식)."""
        await safe_defer(ctx)
        moment = to_kst()
        try:
            menu = await fetch_neis_meal(moment)
        except MealError:
            await safe_send(ctx, embed=build_meal_embed(None, moment, failed=True))
            return
        except Exception:
            logger.exception("급식 조회 중 예외")
            await safe_send(ctx, embed=build_meal_embed(None, moment, failed=True))
            return
        await safe_send(ctx, embed=build_meal_embed(menu, moment))

    async def handle_timetable(self, ctx: commands.Context, option: str = "") -> None:
        """오늘·어제·내일(옵션: 어제/내일)의 시간표를 조회해 임베드로 보낸다 (?시간표 / /시간표)."""
        await safe_defer(ctx)
        kst_now = to_kst()
        day_offset = parse_timetable_day_offset(option)
        target = kst_now + timedelta(days=day_offset)
        try:
            entries = await fetch_timetable(target)
        except TimetableError:
            await safe_send(ctx, embed=build_timetable_embed(None, target, failed=True))
            return
        except Exception:
            logger.exception("시간표 조회 중 예외")
            await safe_send(ctx, embed=build_timetable_embed(None, target, failed=True))
            return
        await safe_send(ctx, embed=build_timetable_embed(entries, target))

    async def handle_briefing(self, ctx: commands.Context) -> None:
        await safe_defer(ctx)
        try:
            data = await fetch_briefing_data()
        except Exception:
            logger.exception("아침 브리핑 조회 중 예외")
            await safe_send(ctx, BRIEFING_GENERIC_ERROR_MESSAGE)
            return
        await safe_send(ctx, embed=build_briefing_embed(data))

    async def handle_briefing_config(
        self,
        ctx: commands.Context,
        option: Optional[str] = "",
        *,
        now: Optional[datetime] = None,
    ) -> None:
        guild = getattr(ctx, "guild", None)
        channel = getattr(ctx, "channel", None)
        if guild is None or getattr(guild, "id", None) is None:
            await safe_send(ctx, "이 명령어는 서버 채널에서만 사용할 수 있어요.")
            return
        if channel is None or getattr(channel, "id", None) is None:
            await safe_send(ctx, "채널 정보를 확인하지 못했어요. 잠시 후 다시 시도해 주세요.")
            return

        parsed = parse_briefing_time_and_mode(option or "")
        if parsed.is_error:
            await safe_send(
                ctx, parsed.error or build_briefing_time_error_message()
            )
            return

        config = read_briefing_config(self.briefing_config_path)
        guilds = config.get("guilds")
        if not isinstance(guilds, dict):
            guilds = {}
            config["guilds"] = guilds
        guild_key = str(guild.id)

        if parsed.is_off:
            if guild_key not in guilds:
                await safe_send(ctx, "이 서버에는 아침 브리핑이 설정되어 있지 않아요.")
                return
            guilds.pop(guild_key, None)
            if not write_briefing_config(config, self.briefing_config_path):
                await safe_send(ctx, "브리핑 설정을 저장하지 못했어요. 잠시 후 다시 시도해 주세요.")
                return
            await safe_send(ctx, "이 서버의 아침 브리핑 설정을 해제했어요.")
            return

        try:
            channel_id = int(channel.id)
        except (TypeError, ValueError):
            await safe_send(ctx, "채널 정보를 확인하지 못했어요. 잠시 후 다시 시도해 주세요.")
            return
        hour = parsed.hour if parsed.hour is not None else BRIEFING_HOUR
        minute = parsed.minute if parsed.minute is not None else BRIEFING_MINUTE
        guilds[guild_key] = {"channel_id": channel_id, "hour": hour, "minute": minute}
        if not write_briefing_config(config, self.briefing_config_path):
            await safe_send(ctx, "브리핑 설정을 저장하지 못했어요. 잠시 후 다시 시도해 주세요.")
            return

        time_label = format_briefing_time_korean(hour, minute)
        kst_now = to_kst(now)
        today_ymd = kst_now.strftime("%Y%m%d")
        last_sent = config.get("last_sent")
        if not isinstance(last_sent, dict):
            last_sent = {}
        already_sent_today = str(last_sent.get(str(channel_id), "")) == today_ymd
        diff_minutes = (kst_now.hour * 60 + kst_now.minute) - (hour * 60 + minute)
        if already_sent_today:
            note = "\n오늘 브리핑은 이미 보냈어요. 새 시각으로는 내일부터 보내요."
        elif 0 <= diff_minutes < BRIEFING_WINDOW_MINUTES:
            note = f"\n오늘 {time_label}에 보내 드릴게요."
        elif diff_minutes < 0:
            note = f"\n오늘 {time_label}부터 적용돼요."
        else:
            note = f"\n오늘 {time_label}은 이미 지나서 내일부터 보내요."

        await safe_send(
            ctx,
            f"이 채널에 매일 **{time_label}** 아침 브리핑이 설정됐어요.{note} "
            f"지금 바로 보려면 `{BOT_PREFIX}브리핑`을 입력해 주세요.",
        )

    async def handle_briefing_set(
        self, ctx: commands.Context, mode: Optional[str] = None
    ) -> None:
        """예전 이름 — `handle_briefing_config` 로 그대로 넘긴다."""
        await self.handle_briefing_config(ctx, mode)

    # ----- 노래 단축어 (?단축어) -----
    @staticmethod
    def _shortcut_author(ctx: commands.Context):
        author = getattr(ctx, "author", None)
        if author is None:
            author = getattr(getattr(ctx, "message", None), "author", None)
        return author

    @classmethod
    def _shortcut_user_id(cls, ctx: commands.Context) -> Optional[str]:
        user_id = getattr(cls._shortcut_author(ctx), "id", None)
        if user_id is None:
            return None
        text = str(user_id).strip()
        return text or None

    @classmethod
    def _shortcut_display_name(cls, ctx: commands.Context) -> str:
        author = cls._shortcut_author(ctx)
        name = (
            getattr(author, "display_name", None)
            or getattr(author, "name", None)
            or "나"
        )
        return str(name)

    def find_shortcut(
        self, user_id: object, name: str
    ) -> Optional[Dict[str, str]]:
        """저장된 사용자 단축어 하나를 이름으로 찾는다."""
        if user_id is None:
            return None
        return lookup_shortcut(read_shortcuts(self.shortcuts_path), user_id, name)

    async def handle_shortcut_invocation(
        self, ctx: commands.Context, term: str
    ) -> bool:
        """`?N` 처럼 저장된 단축어로 부르면 그 검색어로 바로 재생한다.

        위키·웹 단축 검색보다 먼저 불러서 한 글자 단축어(?N, ?n)도 동작한다.
        """
        tokens = (term or "").split(None, 1)
        if not tokens:
            return False
        shortcut = self.find_shortcut(self._shortcut_user_id(ctx), tokens[0])
        if shortcut is None:
            return False
        await self.handle_play(ctx, shortcut["query"])
        return True

    def _shortcut_member_name(self, ctx: commands.Context, user_id: object) -> Optional[str]:
        """같은 서버 멤버면 표시 이름을 찾는다. (없으면 None)"""
        guild = getattr(ctx, "guild", None)
        get_member = getattr(guild, "get_member", None) if guild is not None else None
        if not callable(get_member):
            return None
        try:
            member = get_member(int(str(user_id)))
        except (TypeError, ValueError):
            return None
        if member is None:
            return None
        name = getattr(member, "display_name", None) or getattr(member, "name", None)
        return str(name) if name else None

    def _shortcut_target_label(self, ctx: commands.Context, user_id: object) -> str:
        """목록·제목용 대상 표기 — 멤버 표시 이름이 있으면 이름, 없으면 `<@user_id>`."""
        name = self._shortcut_member_name(ctx, user_id)
        if name:
            return safe_plain_text(name, 40)
        return f"<@{user_id}>"

    async def _caller_can_manage_all_shortcuts(self, ctx: commands.Context) -> bool:
        """단축어 전체 관리 권한 확인 — can_manage_all_shortcuts + discord.py is_owner 폴백."""
        if can_manage_all_shortcuts(ctx):
            return True
        author = self._shortcut_author(ctx)
        if author is None or BOT_OWNER_ID:
            return False
        # 실제 명령 컨텍스트(ctx.bot is self)에서 owner_id 가 비어 있을 때만 is_owner 로 확인한다.
        if getattr(ctx, "bot", None) is not self:
            return False
        try:
            return bool(await self.is_owner(author))
        except Exception:
            logger.exception("봇 주인 확인 중 오류")
            return False

    async def _resolve_shortcut_target(
        self, ctx: commands.Context, own_user_id: str, text: str
    ) -> Tuple[Optional[str], str, Optional[str]]:
        """앞쪽의 `<@유저>`/사용자 ID 를 관리 대상으로 해석한다.

        (대상 user_id, 남은 문자열, 권한 오류 메시지 또는 None) 을 돌려준다.
        대상을 적지 않았거나 자기 자신이면 기존처럼 내 단축어를 다룬다.
        다른 사람을 지정했는데 관리 권한이 없으면 오류 메시지를 함께 돌려준다.
        """
        target_id, remainder = extract_shortcut_target(text)
        if not target_id or str(target_id) == str(own_user_id):
            return str(own_user_id), remainder, None
        if not await self._caller_can_manage_all_shortcuts(ctx):
            return None, remainder, SHORTCUT_ADMIN_TARGET_MESSAGE
        return str(target_id), remainder, None

    def build_shortcut_list_embed(
        self,
        ctx: commands.Context,
        entries: Dict[str, Dict[str, str]],
        *,
        with_usage: bool = False,
        target_user_id: Optional[str] = None,
    ) -> discord.Embed:
        if target_user_id is None:
            owner = safe_plain_text(self._shortcut_display_name(ctx), 40)
        else:
            owner = self._shortcut_target_label(ctx, target_user_id)
        embed = discord.Embed(title=f"{owner}님의 단축어", color=COLOR_PLAYING)
        lines: List[str] = []
        ordered = sorted(
            entries.values(),
            key=lambda entry: str(entry.get("name") or "").lower(),
        )
        for entry in ordered:
            display = safe_plain_text(entry.get("name") or "", 40)
            query = safe_plain_text(entry.get("query") or "", 100)
            lines.append(f"`{BOT_PREFIX}{display}` -> {query}")
        embed.description = _clip_embed_value(
            "\n".join(lines) or SHORTCUT_EMPTY_MESSAGE, 4000
        )
        if with_usage:
            embed.add_field(
                name="사용법",
                value=_clip_embed_value(SHORTCUT_USAGE_LINES),
                inline=False,
            )
        return embed

    def build_all_shortcuts_embed(
        self, ctx: commands.Context, data: Dict[str, object]
    ) -> discord.Embed:
        """저장된 모든 사용자의 단축어를 모아 보여 주는 임베드."""
        embed = discord.Embed(title="전체 단축어", color=COLOR_PLAYING)
        users = data.get("users") if isinstance(data, dict) else None
        blocks: List[str] = []
        if isinstance(users, dict):
            for raw_id in sorted(users.keys(), key=lambda value: str(value)):
                entries = get_user_shortcuts(data, raw_id)
                if not entries:
                    continue
                label = self._shortcut_target_label(ctx, raw_id)
                lines = [f"**{label}**"]
                for entry in sorted(
                    entries.values(),
                    key=lambda item: str(item.get("name") or "").lower(),
                ):
                    display = safe_plain_text(entry.get("name") or "", 40)
                    query = safe_plain_text(entry.get("query") or "", 100)
                    lines.append(f"`{BOT_PREFIX}{display}` -> {query}")
                blocks.append("\n".join(lines))
        embed.description = _clip_embed_value(
            "\n\n".join(blocks) or SHORTCUT_EMPTY_MESSAGE, 4000
        )
        return embed

    async def _reply_shortcut(
        self,
        ctx: commands.Context,
        target_user_id: Optional[str],
        *,
        content: Optional[str] = None,
        embed: Optional[discord.Embed] = None,
    ) -> None:
        """단축어 응답을 보낸다.

        다른 사람 대상(관리자 제어)이면 관리자 본인에게만(DM·ephemeral) 보내고,
        내 단축어 대상이면 기존처럼 채널에 보낸다.
        """
        if target_user_id is None:
            if embed is not None:
                await safe_send(ctx, embed=embed)
            else:
                await safe_send(ctx, content)
            return
        await send_admin_private(ctx, content=content, embed=embed)

    async def _send_shortcut_list(
        self,
        ctx: commands.Context,
        entries: Dict[str, Dict[str, str]],
        *,
        with_usage: bool = False,
        target_user_id: Optional[str] = None,
    ) -> None:
        if not entries:
            if with_usage:
                await self._reply_shortcut(
                    ctx,
                    target_user_id,
                    content=f"{SHORTCUT_EMPTY_MESSAGE}\n{SHORTCUT_USAGE_LINES}",
                )
            else:
                await self._reply_shortcut(
                    ctx, target_user_id, content=SHORTCUT_EMPTY_MESSAGE
                )
            return
        await self._reply_shortcut(
            ctx,
            target_user_id,
            embed=self.build_shortcut_list_embed(
                ctx, entries, with_usage=with_usage, target_user_id=target_user_id
            ),
        )

    async def _send_shortcut_action_reply(
        self, ctx: commands.Context, target_user_id: Optional[str], content: str
    ) -> None:
        """단축어 저장·삭제 응답. 다른 사람 대상이면 누구의 단축어인지 앞에 붙인다."""
        if target_user_id is None:
            await safe_send(ctx, content)
            return
        label = self._shortcut_target_label(ctx, target_user_id)
        # 다른 사람을 지정한 응답은 관리자 본인에게만 보내고 멘션 알림도 끈다.
        await send_admin_private(ctx, content=f"{label}님의 {content}")

    async def _save_shortcut(
        self,
        ctx: commands.Context,
        data: Dict[str, object],
        user_id: str,
        entries: Dict[str, Dict[str, str]],
        rest: str,
        *,
        target_user_id: Optional[str] = None,
    ) -> None:
        parts = (rest or "").strip().split(None, 1)
        raw_name = parts[0] if parts else ""
        query = parts[1].strip() if len(parts) > 1 else ""
        display, error = validate_shortcut_name(raw_name)
        if error:
            await self._reply_shortcut(ctx, target_user_id, content=error)
            return
        if not query:
            await self._reply_shortcut(
                ctx,
                target_user_id,
                content=(
                    f"검색어나 URL을 함께 입력해 주세요. "
                    f"예: `{BOT_PREFIX}단축어 설정 {display} 엔믹스 노래`"
                ),
            )
            return

        key = normalize_shortcut_name(display)
        entries[key] = {"name": display, "query": query}
        users = data.get("users")
        if not isinstance(users, dict):
            users = {}
            data["users"] = users
        users[user_id] = entries
        if not write_shortcuts(data, self.shortcuts_path):
            await self._reply_shortcut(
                ctx,
                target_user_id,
                content="단축어를 저장하지 못했어요. 잠시 후 다시 시도해 주세요.",
            )
            return
        await self._send_shortcut_action_reply(
            ctx,
            target_user_id,
            f"단축어 {BOT_PREFIX}{display} -> {query} 저장했어요.",
        )

    async def _delete_shortcut(
        self,
        ctx: commands.Context,
        data: Dict[str, object],
        user_id: str,
        entries: Dict[str, Dict[str, str]],
        target: str,
        *,
        target_user_id: Optional[str] = None,
    ) -> None:
        key = normalize_shortcut_name(target)
        if not key:
            await self._reply_shortcut(
                ctx,
                target_user_id,
                content=f"삭제할 단축어 이름을 입력해 주세요. 예: `{BOT_PREFIX}단축어 삭제 N`",
            )
            return
        if key not in entries:
            if not entries:
                await self._reply_shortcut(
                    ctx, target_user_id, content=SHORTCUT_EMPTY_MESSAGE
                )
            else:
                await self._reply_shortcut(
                    ctx,
                    target_user_id,
                    content=f"`{strip_shortcut_prefix(target)}` 단축어를 찾지 못했어요.",
                )
            return

        removed = entries.pop(key)
        display = removed.get("name") or strip_shortcut_prefix(target) or key
        users = data.get("users")
        if not isinstance(users, dict):
            users = {}
            data["users"] = users
        if entries:
            users[user_id] = entries
        else:
            users.pop(user_id, None)
        if not write_shortcuts(data, self.shortcuts_path):
            await self._reply_shortcut(
                ctx,
                target_user_id,
                content="단축어를 삭제하지 못했어요. 잠시 후 다시 시도해 주세요.",
            )
            return
        await self._send_shortcut_action_reply(
            ctx,
            target_user_id,
            f"단축어 {BOT_PREFIX}{display} 삭제했어요.",
        )

    async def handle_shortcut(self, ctx: commands.Context, option: str = "") -> None:
        """`?단축어` — 사용자별 개인 노래 단축어 목록·설정·삭제.

        관리자(administrator · manage_guild)와 봇 주인은 `전체` 로 모든 사용자의
        단축어를 보고, `<@유저|사용자 ID>` 를 지정해 다른 사람의 단축어를 관리한다.
        """
        guild = getattr(ctx, "guild", None)
        if guild is None or getattr(guild, "id", None) is None:
            await safe_send(ctx, "이 명령어는 서버 채널에서만 사용할 수 있어요.")
            return
        user_id = self._shortcut_user_id(ctx)
        if user_id is None:
            await safe_send(ctx, "사용자 정보를 확인하지 못했어요. 잠시 후 다시 시도해 주세요.")
            return

        text = (option or "").strip()
        action = ""
        rest = ""
        if text:
            parts = text.split(None, 1)
            action = parts[0]
            rest = parts[1].strip() if len(parts) > 1 else ""
        action_key = action.lower()

        data = read_shortcuts(self.shortcuts_path)
        entries = get_user_shortcuts(data, user_id)

        # 관리자·봇 주인 전용: 저장된 모든 사용자의 단축어 보기
        if action_key in SHORTCUT_ALL_ACTIONS:
            if not await self._caller_can_manage_all_shortcuts(ctx):
                await safe_send(ctx, SHORTCUT_ADMIN_ONLY_MESSAGE)
                return
            users = data.get("users")
            has_any = isinstance(users, dict) and any(
                get_user_shortcuts(data, raw_id) for raw_id in users
            )
            if not has_any:
                await send_admin_private(ctx, content=SHORTCUT_EMPTY_MESSAGE)
                return
            await send_admin_private(
                ctx, embed=self.build_all_shortcuts_embed(ctx, data)
            )
            return

        if not text:
            await self._send_shortcut_list(ctx, entries, with_usage=False)
            return

        # `?단축어 목록 [<@유저|ID>]` — 관리자는 다른 사람의 단축어도 볼 수 있다
        if action_key in SHORTCUT_LIST_ACTIONS:
            target_id, _, permission_error = await self._resolve_shortcut_target(
                ctx, user_id, rest
            )
            if permission_error:
                await safe_send(ctx, permission_error)
                return
            if target_id == user_id:
                await self._send_shortcut_list(ctx, entries, with_usage=False)
                return
            await self._send_shortcut_list(
                ctx,
                get_user_shortcuts(data, target_id),
                with_usage=False,
                target_user_id=target_id,
            )
            return

        if action_key == "설정" and not rest:
            await self._send_shortcut_list(ctx, entries, with_usage=True)
            return

        if action_key in SHORTCUT_ADD_ACTIONS:
            if action_key == "설정":
                sub_parts = rest.split(None, 1)
                if sub_parts and sub_parts[0].lower() in SHORTCUT_DELETE_ACTIONS:
                    after_delete = sub_parts[1].strip() if len(sub_parts) > 1 else ""
                    target_id, remainder, permission_error = (
                        await self._resolve_shortcut_target(ctx, user_id, after_delete)
                    )
                    if permission_error:
                        await safe_send(ctx, permission_error)
                        return
                    target_entries = (
                        entries
                        if target_id == user_id
                        else get_user_shortcuts(data, target_id)
                    )
                    shortcut_name = remainder.split(None, 1)[0] if remainder else ""
                    await self._delete_shortcut(
                        ctx,
                        data,
                        target_id,
                        target_entries,
                        shortcut_name,
                        target_user_id=None if target_id == user_id else target_id,
                    )
                    return

            target_id, remainder, permission_error = await self._resolve_shortcut_target(
                ctx, user_id, rest
            )
            if permission_error:
                await safe_send(ctx, permission_error)
                return
            target_entries = (
                entries if target_id == user_id else get_user_shortcuts(data, target_id)
            )
            if action_key == "설정" and not remainder:
                await self._send_shortcut_list(
                    ctx,
                    target_entries,
                    with_usage=True,
                    target_user_id=None if target_id == user_id else target_id,
                )
                return
            await self._save_shortcut(
                ctx,
                data,
                target_id,
                target_entries,
                remainder,
                target_user_id=None if target_id == user_id else target_id,
            )
            return

        if action_key in SHORTCUT_DELETE_ACTIONS:
            target_id, remainder, permission_error = await self._resolve_shortcut_target(
                ctx, user_id, rest
            )
            if permission_error:
                await safe_send(ctx, permission_error)
                return
            target_entries = (
                entries if target_id == user_id else get_user_shortcuts(data, target_id)
            )
            shortcut_name = remainder.split(None, 1)[0] if remainder else ""
            await self._delete_shortcut(
                ctx,
                data,
                target_id,
                target_entries,
                shortcut_name,
                target_user_id=None if target_id == user_id else target_id,
            )
            return

        await safe_send(
            ctx,
            f"알 수 없는 단축어 명령이에요. 예: `{BOT_PREFIX}단축어 설정 N 엔믹스 노래` · "
            f"`{BOT_PREFIX}단축어 목록` · `{BOT_PREFIX}단축어 삭제 N` · "
            f"`{BOT_PREFIX}단축어 전체` (관리자)",
        )

    # ----- 한글 끝말잇기 (?끝말잇기 · ?참가) -----
    def _get_wordchain_lock(self, channel_id: int) -> asyncio.Lock:
        lock = self._wordchain_locks.get(channel_id)
        if lock is None:
            lock = asyncio.Lock()
            self._wordchain_locks[channel_id] = lock
        return lock

    @staticmethod
    def _display_name(user) -> str:
        name = getattr(user, "display_name", None) or getattr(user, "name", None)
        return str(name) if name else str(getattr(user, "id", "?"))

    async def _react_wordchain(self, message, emoji: str) -> None:
        add_reaction = getattr(message, "add_reaction", None)
        if not callable(add_reaction):
            return
        try:
            await add_reaction(emoji)
        except (discord.Forbidden, discord.HTTPException, discord.NotFound):
            pass
        except Exception:
            logger.debug("끝말잇기 반응 추가 실패(무시)", exc_info=True)

    async def _send_wordchain_channel(self, channel, content=None, **kwargs) -> None:
        send = getattr(channel, "send", None)
        if not callable(send):
            return
        try:
            await send(content, **kwargs)
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.warning("끝말잇기 메시지 전송 실패: %s", exc)

    def _cancel_wordchain_lobby_task(self, channel_id: int) -> None:
        task = self._wordchain_lobby_tasks.pop(channel_id, None)
        if task is None or task.done():
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if task is not current:
            task.cancel()

    def _remove_wordchain_game(self, channel_id: int) -> Optional[WordChainGame]:
        game = self.wordchain_games.pop(channel_id, None)
        self._cancel_wordchain_lobby_task(channel_id)
        if game is not None:
            game.cancel_turn_task()
        return game

    def _start_wordchain_turn_timer(
        self, channel_id: int, channel, game: WordChainGame
    ) -> Optional[asyncio.Task]:
        """현재 턴의 8초 제한 타이머를 취소하고 새로 시작한다."""
        game.cancel_turn_task()
        if game.phase != WORDCHAIN_PHASE_PLAYING:
            return None
        try:
            task = asyncio.create_task(
                self._run_wordchain_turn_countdown(channel_id, channel, game)
            )
        except RuntimeError:
            # 실행 중인 이벤트 루프가 없으면 타이머를 만들지 않는다
            return None
        game.turn_task = task
        return task

    async def _run_wordchain_turn_countdown(
        self, channel_id: int, channel, game: WordChainGame
    ) -> None:
        """WORDCHAIN_TURN_SECONDS초 안에 단어가 이어지지 않으면 게임을 끝낸다."""
        turn_marker = game.chain_count
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        try:
            try:
                await asyncio.sleep(WORDCHAIN_TURN_SECONDS)
            except asyncio.CancelledError:
                return
            async with self._get_wordchain_lock(channel_id):
                current = self.wordchain_games.get(channel_id)
                if current is not game or game.phase != WORDCHAIN_PHASE_PLAYING:
                    return
                if game.chain_count != turn_marker:
                    # 그 사이 단어가 이어져 턴이 넘어갔다
                    return
                self._remove_wordchain_game(channel_id)
                if game.mode == WORDCHAIN_MODE_BOT:
                    await self._send_wordchain_channel(
                        channel,
                        "시간 초과! 8초 안에 입력하지 못했어요. 봇 승리!",
                        embed=build_wordchain_summary_embed(game),
                    )
                else:
                    await self._send_wordchain_channel(
                        channel,
                        "시간 초과! 8초 안에 이어가지 못해 게임이 끝났어요.",
                        embed=build_wordchain_summary_embed(game),
                    )
        finally:
            if current_task is not None and game.turn_task is current_task:
                game.turn_task = None

    async def _eliminate_wordchain_player(
        self,
        channel_id: int,
        channel,
        game: WordChainGame,
        user_id: int,
        user_name: str,
    ) -> None:
        """기회를 모두 쓴 참가자를 탈락시킨다 (기회 3번 다 쓰면 탈락!)."""
        if game.mode == WORDCHAIN_MODE_BOT:
            self._remove_wordchain_game(channel_id)
            await self._send_wordchain_channel(
                channel,
                f"{user_name} 님 탈락! 봇 승리!",
                embed=build_wordchain_summary_embed(game),
            )
            return

        had_multiple = len(game.participants) >= 2
        game.remove_participant(user_id)
        remaining = sorted(game.participants)
        if len(remaining) == 0:
            self._remove_wordchain_game(channel_id)
            await self._send_wordchain_channel(
                channel,
                f"{user_name} 님 탈락! 게임 종료!",
                embed=build_wordchain_summary_embed(game),
            )
            return
        if len(remaining) == 1 and had_multiple:
            winner_name = game.participant_label(remaining[0])
            self._remove_wordchain_game(channel_id)
            await self._send_wordchain_channel(
                channel,
                f"{user_name} 님 탈락! {winner_name} 님 승리!",
                embed=build_wordchain_summary_embed(game),
            )
            return
        # 남은 참가자가 2명 이상이면 게임을 계속하고 8초 타이머를 다시 시작한다
        self._start_wordchain_turn_timer(channel_id, channel, game)
        await self._send_wordchain_channel(
            channel,
            f"{user_name} 님 탈락! (남은 참가자 {len(remaining)}명)",
        )

    async def _apply_wordchain_strike(
        self,
        channel_id: int,
        channel,
        game: WordChainGame,
        user_id: int,
        user_name: str,
        reason: str,
    ) -> int:
        """무효 단어 한 번에 기회를 1씩 깎고, 남은 기회를 알려 준다.

        남은 기회가 있으면 턴 타이머는 그대로 두고(연속 오답으로 시간 벌이 방지),
        0이 되면 기존 탈락 로직으로 내보낸다. 남은 기회를 돌려준다.
        """
        strikes = game.strikes.get(user_id, 0) + 1
        game.strikes[user_id] = strikes
        remaining = max(WORDCHAIN_MAX_STRIKES - strikes, 0)
        await self._send_wordchain_channel(
            channel, f"{reason} (남은 기회 {remaining}/{WORDCHAIN_MAX_STRIKES})"
        )
        if remaining <= 0:
            await self._eliminate_wordchain_player(
                channel_id, channel, game, user_id, user_name
            )
        return remaining

    async def handle_wordchain(
        self, ctx: commands.Context, mode: Optional[str] = None
    ) -> None:
        action, value = normalize_wordchain_option(mode)
        if action == "unknown":
            await safe_send(
                ctx,
                f"알 수 없는 모드예요. `{BOT_PREFIX}끝말잇기` (멀티) · "
                f"`{BOT_PREFIX}끝말잇기 봇` (1:1) · `{BOT_PREFIX}끝말잇기 상태` · "
                f"`{BOT_PREFIX}끝말잇기 종료`",
            )
            return
        if action == "join":
            await self.handle_wordchain_join(ctx)
            return
        if action == "leave":
            await self.handle_wordchain_leave(ctx)
            return
        channel = getattr(ctx, "channel", None)
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            await safe_send(ctx, "이 채널에서는 끝말잇기를 할 수 없어요.")
            return
        lock = self._get_wordchain_lock(channel_id)
        async with lock:
            if action == "status":
                game = self.wordchain_games.get(channel_id)
                if game is None:
                    await safe_send(ctx, WORDCHAIN_NO_GAME_MESSAGE)
                    return
                await safe_send(ctx, embed=build_wordchain_status_embed(game))
                return
            if action == "end":
                game = self._remove_wordchain_game(channel_id)
                if game is None:
                    await safe_send(ctx, WORDCHAIN_NO_GAME_MESSAGE)
                    return
                await safe_send(ctx, embed=build_wordchain_summary_embed(game))
                return
            existing = self.wordchain_games.get(channel_id)
            if existing is not None:
                mode_label = WORDCHAIN_MODE_LABELS.get(existing.mode, existing.mode)
                await safe_send(
                    ctx,
                    f"이 채널에 이미 끝말잇기가 진행 중이에요 ({mode_label}).\n"
                    f"`{BOT_PREFIX}끝말잇기 상태`로 확인하거나 "
                    f"`{BOT_PREFIX}끝말잇기 종료`로 끝낼 수 있어요.",
                )
                return
            await self._start_wordchain_game(ctx, channel, value or WORDCHAIN_MODE_MULTI)

    async def _start_wordchain_game(self, ctx, channel, mode: str) -> None:
        channel_id = channel.id
        author = ctx.author
        user_id = getattr(author, "id", 0)
        user_name = self._display_name(author)
        if mode == WORDCHAIN_MODE_BOT:
            game = WordChainGame(
                channel_id=channel_id,
                mode=WORDCHAIN_MODE_BOT,
                phase=WORDCHAIN_PHASE_PLAYING,
                starter_id=user_id,
                starter_name=user_name,
            )
            game.add_participant(user_id, user_name)
            self.wordchain_games[channel_id] = game
            await safe_send(ctx, embed=build_wordchain_start_embed(game))
            self._start_wordchain_turn_timer(channel_id, channel, game)
            return

        # 멀티플레이는 5초 모집(lobby) 뒤에 시작한다.
        game = WordChainGame(
            channel_id=channel_id,
            mode=WORDCHAIN_MODE_MULTI,
            phase=WORDCHAIN_PHASE_LOBBY,
            starter_id=user_id,
            starter_name=user_name,
        )
        game.add_participant(user_id, user_name)
        self.wordchain_games[channel_id] = game
        await safe_send(
            ctx,
            f"끝말잇기 모집 중! {WORDCHAIN_LOBBY_SECONDS}초 안에 `{BOT_PREFIX}참가`를 입력해 주세요. "
            f"(현재 {len(game.participants)}명)\n"
            f"{wordchain_turn_rule_text()}\n"
            f"`{BOT_PREFIX}끝말잇기 참여`도 같은 명령이에요. · "
            f"끝내려면 `{BOT_PREFIX}끝말잇기 종료`",
        )
        self._wordchain_lobby_tasks[channel_id] = asyncio.create_task(
            self._run_wordchain_lobby_countdown(channel_id, channel, game)
        )

    async def _run_wordchain_lobby_countdown(
        self, channel_id: int, channel, game: WordChainGame
    ) -> None:
        try:
            try:
                await asyncio.sleep(WORDCHAIN_LOBBY_SECONDS)
            except asyncio.CancelledError:
                return
            async with self._get_wordchain_lock(channel_id):
                current = self.wordchain_games.get(channel_id)
                if current is not game or game.phase != WORDCHAIN_PHASE_LOBBY:
                    return
                opening = pick_wordchain_opening_word(game.used_words)
                if opening:
                    game.used_words.add(opening)
                    game.current_word = opening
                game.phase = WORDCHAIN_PHASE_PLAYING
                names = [game.participant_label(uid) for uid in sorted(game.participants)]
                turn_rule = wordchain_turn_rule_text()
                if opening:
                    starts_text = format_wordchain_starts(game.required_starts())
                    await self._send_wordchain_channel(
                        channel,
                        f"끝말잇기 시작! 참가자: {', '.join(names)} ({len(names)}명)\n"
                        f"{turn_rule}\n"
                        f"첫 단어: **{opening}** → 다음 시작 글자: **{starts_text}**",
                    )
                else:
                    await self._send_wordchain_channel(
                        channel,
                        f"끝말잇기 시작! 참가자: {', '.join(names)} ({len(names)}명)\n"
                        f"{turn_rule}\n"
                        "첫 단어를 자유롭게 입력해 주세요.",
                    )
                self._start_wordchain_turn_timer(channel_id, channel, game)
        finally:
            try:
                current_task = asyncio.current_task()
            except RuntimeError:
                current_task = None
            if self._wordchain_lobby_tasks.get(channel_id) is current_task:
                self._wordchain_lobby_tasks.pop(channel_id, None)

    async def handle_wordchain_join(self, ctx: commands.Context) -> None:
        channel = getattr(ctx, "channel", None)
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            await safe_send(ctx, "이 채널에서는 끝말잇기를 할 수 없어요.")
            return
        lock = self._get_wordchain_lock(channel_id)
        async with lock:
            game = self.wordchain_games.get(channel_id)
            if game is None:
                await safe_send(
                    ctx,
                    f"진행 중인 끝말잇기가 없어요. `{BOT_PREFIX}끝말잇기`로 시작해 주세요.",
                )
                return
            if game.mode != WORDCHAIN_MODE_MULTI:
                await safe_send(ctx, "봇 대전은 시작한 사람만 참가할 수 있어요.")
                return
            if game.phase != WORDCHAIN_PHASE_LOBBY:
                await safe_send(
                    ctx,
                    f"이미 진행 중인 게임이에요. 다음 판에 {BOT_PREFIX}참가해 주세요!",
                )
                return
            author = ctx.author
            user_id = getattr(author, "id", 0)
            user_name = self._display_name(author)
            message = getattr(ctx, "message", None)
            if user_id in game.participants:
                await self._react_wordchain(message, "✅")
                await safe_send(
                    ctx, f"이미 참가 중이에요. (현재 {len(game.participants)}명)"
                )
                return
            game.add_participant(user_id, user_name)
            await self._react_wordchain(message, "✅")
            await safe_send(
                ctx, f"{user_name} 님 참가 완료! (현재 {len(game.participants)}명)"
            )

    async def handle_wordchain_leave(self, ctx: commands.Context) -> None:
        channel = getattr(ctx, "channel", None)
        channel_id = getattr(channel, "id", None)
        if channel_id is None:
            await safe_send(ctx, "이 채널에서는 끝말잇기를 할 수 없어요.")
            return
        lock = self._get_wordchain_lock(channel_id)
        async with lock:
            game = self.wordchain_games.get(channel_id)
            if game is None:
                await safe_send(ctx, WORDCHAIN_NO_GAME_MESSAGE)
                return
            author = ctx.author
            user_id = getattr(author, "id", 0)
            if user_id not in game.participants:
                await safe_send(ctx, "참가 중인 끝말잇기가 없어요.")
                return
            user_name = game.participant_label(user_id)
            game.remove_participant(user_id)
            if not game.participants:
                self._remove_wordchain_game(channel_id)
                await safe_send(
                    ctx,
                    "참여자가 모두 나가서 끝말잇기를 종료했어요.",
                    embed=build_wordchain_summary_embed(game),
                )
                return
            await safe_send(
                ctx, f"{user_name} 님 나가기 완료. (현재 {len(game.participants)}명)"
            )

    async def on_message(self, message: discord.Message) -> None:
        """끝말잇기 참가자의 한글 단어만 턴으로 받고, 나머지는 기존 명령 처리로 넘긴다."""
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return
        content = getattr(message, "content", None) or ""
        # `?`로 시작하는 명령과 공백이 있는 일반 채팅은 끝말잇기 턴으로 가로채지 않는다.
        if (
            not content.startswith(BOT_PREFIX)
            and content == content.strip()
            and WORDCHAIN_WORD_RE.fullmatch(content)
        ):
            if await self.handle_wordchain_message(message):
                return
        await self.process_commands(message)

    async def handle_wordchain_message(self, message) -> bool:
        """진행 중인 끝말잇기 채널의 참가자 단어 메시지를 처리한다.

        게임이 없거나 로비(모집) 중이거나 참가자가 아니면 False 를 돌려 일반 채팅으로 흘려보낸다.
        단어 턴으로 처리했으면(거절·사전 실패 포함) True.
        """
        channel = getattr(message, "channel", None)
        channel_id = getattr(channel, "id", None)
        if channel_id is None or channel_id not in self.wordchain_games:
            return False
        lock = self._get_wordchain_lock(channel_id)
        async with lock:
            game = self.wordchain_games.get(channel_id)
            if game is None or game.phase != WORDCHAIN_PHASE_PLAYING:
                return False
            content = getattr(message, "content", None) or ""
            word = content.strip()
            if not is_valid_wordchain_format(word) or content != word:
                return False
            author = getattr(message, "author", None)
            user_id = getattr(author, "id", 0)
            # 참가자 명단에 없는 사람의 채팅은 조용히 일반 채팅으로 둔다.
            if user_id not in game.participants:
                return False
            user_name = self._display_name(author)
            check = check_wordchain_turn(game, user_id, word)
            if not check.ok:
                await self._react_wordchain(message, "❌")
                if check.code in ("duplicate", "wrong_start"):
                    # 무효 단어는 기회를 1번 깎고, 남은 기회가 0이면 탈락한다
                    await self._apply_wordchain_strike(
                        channel_id, channel, game, user_id, user_name, check.message
                    )
                else:
                    # 연속 입력(차례 위반)은 기회를 깎지 않고 안내만 한다
                    await self._send_wordchain_channel(channel, check.message)
                return True
            try:
                valid = await is_valid_wordchain_word(word)
            except WordChainLookupError as exc:
                # 네트워크·API 타임아웃은 참가자 잘못이 아니므로 탈락시키지 않는다
                logger.debug("끝말잇기 단어 확인 실패(무시): %s — %s", word, exc)
                await self._send_wordchain_channel(channel, WORDCHAIN_LOOKUP_FAILED_MESSAGE)
                return True
            if not valid:
                await self._react_wordchain(message, "❌")
                await self._apply_wordchain_strike(
                    channel_id,
                    channel,
                    game,
                    user_id,
                    user_name,
                    f"사전에 없는 단어 같아요: {word}",
                )
                return True
            await self._react_wordchain(message, "✅")
            apply_wordchain_word(game, user_id, user_name, word)
            if game.mode == WORDCHAIN_MODE_BOT:
                reply = pick_wordchain_bot_word(word, game.used_words)
                if reply is None:
                    self._remove_wordchain_game(channel_id)
                    await self._send_wordchain_channel(
                        channel,
                        f"봇이 이을 단어를 찾지 못했어요! {user_name} 님 승리!",
                    )
                    return True
                apply_wordchain_bot_word(game, reply)
                await self._send_wordchain_channel(
                    channel,
                    f"봇: **{reply}** → 다음 시작 글자: "
                    f"**{format_wordchain_starts(allowed_start_chars(reply))}**",
                )
            else:
                await self._send_wordchain_channel(
                    channel,
                    f"**{word}** → 다음 시작 글자: "
                    f"**{format_wordchain_starts(allowed_start_chars(word))}**",
                )
            self._start_wordchain_turn_timer(channel_id, channel, game)
            return True

    async def handle_command_not_found(self, ctx: commands.Context) -> None:
        message = getattr(ctx, "message", None)
        content = getattr(message, "content", None)
        if not isinstance(content, str) or not content.startswith(BOT_PREFIX):
            return
        term = content[len(BOT_PREFIX):].strip()
        # `?최근 업데이트 내용` 처럼 띄어 쓴 요청은 위키·웹 검색보다 먼저 최근 업데이트로 답한다.
        if is_recent_update_term(term):
            await self.handle_recent_updates(ctx)
            return
        # 사용자 단축어(?N)를 위키·웹 단축 검색보다 먼저 확인한다 (한 글자 단축어도 동작).
        if await self.handle_shortcut_invocation(ctx, term):
            return
        await self.handle_wiki_shorthand(ctx, term)

    # ----- 오류 처리 -----
    async def on_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if isinstance(error, commands.CommandNotFound):
            await self.handle_command_not_found(ctx)
            return
        if is_expired_interaction_error(error):
            # 429 대기 등으로 3초를 넘겨 인터랙션이 만료된 경우 — 스택 없이 조용히 넘긴다
            logger.warning("만료된 인터랙션(10062) 명령 오류 무시: %s", error)
            return
        if isinstance(error, commands.MissingRequiredArgument):
            await safe_send(
                ctx,
                f"❌ `{ctx.command.qualified_name}` 에 `{error.param.name}` 값을 넣어 주세요. "
                f"예: `{BOT_PREFIX}재생 아이유 좋은날`",
            )
            return
        logger.error("명령어 처리 오류: %s", getattr(ctx.command, "qualified_name", "?"), exc_info=error)
        try:
            await safe_send(ctx, "❌ 명령어 처리 중 문제가 생겼어요. 터미널 로그를 확인해 주세요.")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 버튼 UI (⏯️ 일시정지/재개 · ⏭️ 스킵 · 🔁 반복 · ⏹️ 정지)
# ---------------------------------------------------------------------------
class PlayerView(discord.ui.View):
    def __init__(self, bot: MusicBot, guild_id: int) -> None:
        super().__init__(timeout=None)
        self.bot = bot
        self.guild_id = guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        guild = interaction.guild
        if guild is None or guild.id != self.guild_id:
            await safe_interaction_reply(
                interaction, "이 서버의 버튼이 아니에요.", ephemeral=True
            )
            return False
        vc = guild.voice_client
        if vc is not None and vc.is_connected():
            voice_state = getattr(interaction.user, "voice", None)
            if (
                voice_state is None
                or voice_state.channel is None
                or vc.channel is None
                or voice_state.channel.id != vc.channel.id
            ):
                await safe_interaction_reply(
                    interaction,
                    "🎧 봇과 같은 음성 채널에 있을 때만 조작할 수 있어요.",
                    ephemeral=True,
                )
                return False
        return True

    @discord.ui.button(label="일시정지/재개", emoji="⏯️", style=discord.ButtonStyle.primary, row=0)
    async def toggle_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if vc is None or not vc.is_connected():
            await safe_interaction_reply(interaction, "봇이 음성 채널에 없어요.", ephemeral=True)
            return
        if vc.is_playing():
            vc.pause()
            await safe_interaction_reply(interaction, "⏸️ 일시정지했어요.", ephemeral=True)
        elif vc.is_paused():
            vc.resume()
            await safe_interaction_reply(interaction, "▶️ 다시 재생할게요.", ephemeral=True)
        else:
            await safe_interaction_reply(interaction, "지금 재생 중인 곡이 없어요.", ephemeral=True)

    @discord.ui.button(label="스킵", emoji="⏭️", style=discord.ButtonStyle.secondary, row=0)
    async def skip_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        vc = guild.voice_client if guild else None
        if vc is None or (not vc.is_playing() and not vc.is_paused()):
            await safe_interaction_reply(interaction, "지금 재생 중인 곡이 없어요.", ephemeral=True)
            return

        state = self.bot.get_state(guild.id)
        title: Optional[str] = None
        async with state.lock:
            if state.current is not None and (vc.is_playing() or vc.is_paused()):
                title = state.current.title
                state.skip_requested = True
                vc.stop()
                self.bot._cleanup_source(state.current_source)
                state.current_source = None

        if title is None:
            await safe_interaction_reply(interaction, "지금 재생 중인 곡이 없어요.", ephemeral=True)
        else:
            await safe_interaction_reply(
                interaction, f"⏭️ 건너뛰었어요: **{safe_title(title, 50)}**", ephemeral=True
            )

    @discord.ui.button(label="반복", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def repeat_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await safe_interaction_reply(interaction, "서버에서만 사용할 수 있어요.", ephemeral=True)
            return
        state = self.bot.get_state(guild.id)
        state.repeat = state.repeat.next_mode()
        await self.bot.respond_to_player_view(
            interaction,
            state,
            self,
            fallback_content=f"🔁 반복 모드: **{state.repeat.label}**",
        )

    @discord.ui.button(label="정지", emoji="⏹️", style=discord.ButtonStyle.danger, row=0)
    async def stop_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await safe_interaction_reply(interaction, "서버에서만 사용할 수 있어요.", ephemeral=True)
            return
        vc = guild.voice_client
        if vc is None or not vc.is_connected():
            await safe_interaction_reply(interaction, "봇이 음성 채널에 없어요.", ephemeral=True)
            return

        state = self.bot.get_state(guild.id)
        async with state.lock:
            removed = list(state.queue)
            if state.current is not None:
                removed.append(state.current)
            state.queue.clear()
            state.repeat = RepeatMode.OFF
            state.skip_requested = False
            state.current = None
            state.current_started_at = None
            state.playback_clock = None
            if vc.is_playing() or vc.is_paused():
                vc.stop()
            else:
                state.token += 1
                # state.lock을 잡은 채 PATCH를 기다리지 않고 백그라운드로 바로 예약한다
                self.bot.request_player_update(state, create_if_missing=True, force=True)
            self.bot._cleanup_source(state.current_source)
            state.current_source = None
            self.bot._cleanup_tracks(removed)

        await safe_interaction_reply(
            interaction, "⏹️ 재생을 멈추고 대기열을 비웠어요.", ephemeral=True
        )

    @discord.ui.button(label="-10%", emoji="🔉", style=discord.ButtonStyle.secondary, row=1)
    async def volume_down_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change_volume_by(interaction, -VOLUME_STEP)

    @discord.ui.button(label="+10%", emoji="🔊", style=discord.ButtonStyle.secondary, row=1)
    async def volume_up_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change_volume_by(interaction, VOLUME_STEP)

    async def _change_volume_by(self, interaction: discord.Interaction, delta: int) -> None:
        guild = interaction.guild
        if guild is None:
            await safe_interaction_reply(interaction, "서버에서만 사용할 수 있어요.", ephemeral=True)
            return
        state = self.bot.get_state(guild.id)
        new_level = max(
            VOLUME_MIN,
            min(VOLUME_MAX, volume_percent(state.volume) + delta),
        )
        self.bot.apply_volume(state, guild.voice_client, new_level)
        await self.bot.respond_to_player_view(
            interaction,
            state,
            self,
            fallback_content=f"🔊 볼륨: **{new_level}%**",
        )


# ---------------------------------------------------------------------------
# 도움말 (음악 · 기능 탭)
# ---------------------------------------------------------------------------
HELP_CATEGORY_MUSIC = "music"
HELP_CATEGORY_FEATURES = "features"
HELP_FEATURES_ALIASES = {"기능", "기타", "유틸", "info", "tools", "util"}
HELP_VIEW_TIMEOUT_SECONDS = 180

# 각 항목: (명령어 이름, 짧은 설명, inline 여부). `{p}` 는 현재 접두사(기본 ?)로 치환된다.
HELP_MUSIC_COMMANDS: Tuple[Tuple[str, str, bool], ...] = (
    ("재생 <검색어 또는 URL>", "노래를 대기열에 추가하고 재생 (별칭: p, play)", False),
    ("스킵", "현재 곡 건너뛰기 (s, skip)", True),
    ("일시정지 / {p}재개", "일시정지 / 다시 재생", True),
    ("정지", "재생 멈추고 대기열 비우기", True),
    ("대기열", "대기열 보기 (q, queue)", True),
    ("현재곡", "지금 재생 중인 곡 보기 (np)", True),
    ("반복 [꺼짐|한곡|전체]", "반복 모드 바꾸기 (빼면 순서대로 순환)", True),
    ("볼륨 [0~100]", "볼륨 조절 (빼면 현재 볼륨 확인)", True),
    (
        "크로스페이드 [0~10초]",
        "곡 전환 시 다음 노래를 미리 겹쳐 부드럽게 (0 = 끔 · 별칭: crossfade, 페이드)",
        True,
    ),
    ("셔플", "대기열 순서 섞기", True),
    (
        "단축어 설정 <이름> <검색어|URL>",
        (
            "내 단축어 저장 후 {p}이름으로 바로 재생 "
            "(목록 {p}단축어 · 삭제 {p}단축어 삭제 <이름> · 별칭: shortcut, 단축) · "
            "관리자는 {p}단축어 전체 · @유저 지정"
        ),
        False,
    ),
    ("입장", "봇을 내 음성 채널로 부르기 (들어와, 소환)", True),
    ("나가기", "음성 채널에서 나가기", True),
)

HELP_FEATURE_COMMANDS: Tuple[Tuple[str, str, bool], ...] = (
    (
        "전적 <닉네임#태그>",
        "OP.GG 롤 전적 조회 (태그 생략 시 KR1 · 별칭: lol, 롤, opgg)",
        True,
    ),
    (
        "끝말잇기 [봇|상태|종료]",
        (
            "한글 끝말잇기 미니 게임 (빼면 멀티·5초 모집 뒤 `{p}참가`로 참여 · "
            "봇 1:1 · 두음법칙 허용 · 매 턴 8초 제한 · 기회 3번 (3번 틀리면 탈락) · 별칭: 끝말, wordchain)"
        ),
        True,
    ),
    (
        "검색 <검색어>",
        "위키백과·웹 요약 및 나무위키·구글 링크 ({p}검색어 도 가능 · 위키, 사전, wiki)",
        True,
    ),
    (
        "상태",
        (
            "봇 주인·허용된 사용자 전용: 봇 핑·업타임·폰 상태 확인 "
            "(핑, status · {p}상태 허용/해제/금지 로 공통 허용 관리)"
        ),
        True,
    ),
    (
        "배터리",
        "봇 주인·허용된 사용자 전용: 폰 배터리 잔량·충전 상태·온도 확인 (battery, 잔량)",
        True,
    ),
    ("버전", "현재 Bot UI 버전 확인 (version, ver)", True),
    (
        "최근업데이트",
        (
            "최근 업데이트 내용 3개 보기 (패치노트, 업데이트내용 · "
            "{p}최근 업데이트 내용)"
        ),
        True,
    ),
    (
        "브리핑",
        "오늘의 춘천 날씨·미세먼지·강원중 급식 보기 (아침브리핑, 날씨)",
        True,
    ),
    (
        "브리핑설정 [시간|해제]",
        "매일 지정한 시각 자동 브리핑 (예: 6시, 7시 30분 · 브리핑채널)",
        True,
    ),
    ("급식", "강원중학교 오늘 급식만 확인 (점심, 메뉴)", True),
    ("시간표", "강원중학교 오늘·어제·내일 시간표 확인 (수업)", True),
    (
        "업데이트",
        "봇 주인 전용(허용 지정 사용자 포함): 깃허브 최신 코드 받아 재시작 (업뎃, update)",
        True,
    ),
    (
        "업데이트허용 [@멘션|ID]",
        (
            "봇 주인 전용: ?업데이트·?상태·?배터리 공통 허용 사용자 추가·목록 보기 "
            "(업뎃허용, 상태허용, allowupdate)"
        ),
        True,
    ),
    (
        "업데이트해제 <@멘션|ID>",
        (
            "봇 주인 전용: ?업데이트·?상태·?배터리 공통 허용 해제 "
            "(업데이트금지, 업뎃해제, 업뎃금지, 상태해제, 상태금지, revokeupdate)"
        ),
        True,
    ),
    (
        "재시작",
        (
            "봇 주인 전용(허용 지정 사용자 포함): 깃허브 최신 코드 받기 없이 "
            "봇만 재시작 (restart, 리스타트, 리부트)"
        ),
        True,
    ),
)


def normalize_help_category(category: Optional[str]) -> str:
    """도움말 인자를 `music` 또는 `features` 로 맞춘다. (기본·모르는 값은 음악)"""
    text = (category or "").strip().lower()
    tokens = text.split()
    key = tokens[0] if tokens else ""
    if key in HELP_FEATURES_ALIASES or key in (HELP_CATEGORY_FEATURES, "feature"):
        return HELP_CATEGORY_FEATURES
    return HELP_CATEGORY_MUSIC


def build_help_embed(category: str = HELP_CATEGORY_MUSIC) -> discord.Embed:
    """이모지 없이 담백한 도움말 임베드를 만든다. (음악 또는 기능)"""
    resolved = normalize_help_category(category)
    if resolved == HELP_CATEGORY_FEATURES:
        title = f"기능 명령어 · {format_bot_ui_version()}"
        commands = HELP_FEATURE_COMMANDS
    else:
        title = f"음악 명령어 · {format_bot_ui_version()}"
        commands = HELP_MUSIC_COMMANDS

    embed = discord.Embed(title=title, color=COLOR_PLAYING)
    for name, value, inline in commands:
        embed.add_field(
            name=f"{BOT_PREFIX}{name.format(p=BOT_PREFIX)}",
            value=value.format(p=BOT_PREFIX),
            inline=inline,
        )
    return embed


class HelpView(discord.ui.View):
    """도움말의 `음악`·`기능` 탭 버튼. 누구나 눌러 바로 전환할 수 있다."""

    def __init__(self, category: str = HELP_CATEGORY_MUSIC) -> None:
        super().__init__(timeout=HELP_VIEW_TIMEOUT_SECONDS)
        self.category = normalize_help_category(category)
        self.music_button = discord.ui.Button(label="음악", row=0)
        self.features_button = discord.ui.Button(label="기능", row=0)
        self.music_button.callback = self.on_music_button
        self.features_button.callback = self.on_features_button
        self._apply_button_styles()
        self.add_item(self.music_button)
        self.add_item(self.features_button)

    def _apply_button_styles(self) -> None:
        self.music_button.style = (
            discord.ButtonStyle.primary
            if self.category == HELP_CATEGORY_MUSIC
            else discord.ButtonStyle.secondary
        )
        self.features_button.style = (
            discord.ButtonStyle.primary
            if self.category == HELP_CATEGORY_FEATURES
            else discord.ButtonStyle.secondary
        )

    async def _show_category(
        self, interaction: discord.Interaction, category: str
    ) -> None:
        self.category = normalize_help_category(category)
        self._apply_button_styles()
        try:
            await interaction.response.edit_message(
                embed=build_help_embed(self.category), view=self
            )
        except discord.InteractionResponded:
            pass
        except discord.HTTPException as exc:
            if not is_expired_interaction_error(exc):
                logger.warning(
                    "도움말 탭 전환 실패(HTTP %s): %s",
                    getattr(exc, "status", "?"),
                    exc,
                )

    async def on_music_button(self, interaction: discord.Interaction) -> None:
        await self._show_category(interaction, HELP_CATEGORY_MUSIC)

    async def on_features_button(self, interaction: discord.Interaction) -> None:
        await self._show_category(interaction, HELP_CATEGORY_FEATURES)


# ---------------------------------------------------------------------------
# 명령어 등록 (슬래시 + 접두사 하이브리드)
# ---------------------------------------------------------------------------
bot = MusicBot()


@bot.hybrid_command(
    name="재생",
    aliases=["p", "play", "플레이"],
    description="유튜브 URL 또는 검색어로 노래를 재생합니다.",
)
@app_commands.describe(query="유튜브 URL 또는 검색어 (예: 아이유 좋은날)")
async def play_command(ctx: commands.Context, *, query: str) -> None:
    await bot.handle_play(ctx, query)


@bot.hybrid_command(
    name="스킵",
    aliases=["s", "skip", "next", "다음곡"],
    description="현재 재생 중인 곡을 건너뜁니다.",
)
async def skip_command(ctx: commands.Context) -> None:
    await bot.handle_skip(ctx)


@bot.hybrid_command(
    name="일시정지",
    aliases=["pause", "멈춤"],
    description="현재 곡을 일시정지합니다.",
)
async def pause_command(ctx: commands.Context) -> None:
    await bot.handle_pause(ctx)


@bot.hybrid_command(
    name="재개",
    aliases=["resume", "unpause", "다시재생"],
    description="일시정지한 곡을 다시 재생합니다.",
)
async def resume_command(ctx: commands.Context) -> None:
    await bot.handle_resume(ctx)


@bot.hybrid_command(
    name="정지",
    aliases=["stop", "멈춰"],
    description="재생을 멈추고 대기열을 비웁니다.",
)
async def stop_command(ctx: commands.Context) -> None:
    await bot.handle_stop(ctx)


@bot.hybrid_command(
    name="대기열",
    aliases=["queue", "q", "목록"],
    description="현재 대기열을 보여줍니다.",
)
async def queue_command(ctx: commands.Context) -> None:
    await bot.handle_queue(ctx)


@bot.hybrid_command(
    name="현재곡",
    aliases=["nowplaying", "np", "지금곡"],
    description="지금 재생 중인 곡을 보여줍니다.",
)
async def nowplaying_command(ctx: commands.Context) -> None:
    await bot.handle_now_playing(ctx)


@bot.hybrid_command(
    name="반복",
    aliases=["loop", "repeat"],
    description="반복 모드를 바꿉니다. (꺼짐 / 한 곡 / 전체)",
)
@app_commands.describe(mode="꺼짐 · 한곡 · 전체 (빼면 순서대로 바뀝니다)")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="꺼짐", value="off"),
        app_commands.Choice(name="한 곡", value="one"),
        app_commands.Choice(name="전체", value="all"),
    ]
)
async def repeat_command(ctx: commands.Context, mode: Optional[str] = None) -> None:
    await bot.handle_repeat(ctx, mode)


@bot.hybrid_command(
    name="볼륨",
    aliases=["volume", "vol", "v"],
    description="볼륨을 0~100% 사이에서 조절합니다. (빼면 현재 볼륨 확인)",
)
@app_commands.describe(level="볼륨 (0~100, 빼면 현재 볼륨 확인)")
async def volume_command(ctx: commands.Context, level: Optional[int] = None) -> None:
    await bot.handle_volume(ctx, level)


@bot.hybrid_command(
    name="크로스페이드",
    aliases=["crossfade", "페이드"],
    description="곡이 바뀔 때 다음 노래를 미리 겹쳐 부드럽게 전환합니다. (0~10초 · 0 = 끔)",
)
@app_commands.describe(seconds="크로스페이드 초 (0~10, 0 = 끔 · 빼면 현재 설정 확인)")
async def crossfade_command(ctx: commands.Context, seconds: Optional[int] = None) -> None:
    await bot.handle_crossfade(ctx, seconds)


@bot.hybrid_command(
    name="셔플",
    aliases=["shuffle", "섞기"],
    description="대기열의 곡 순서를 무작위로 섞습니다.",
)
async def shuffle_command(ctx: commands.Context) -> None:
    await bot.handle_shuffle(ctx)


@bot.hybrid_command(
    name="나가기",
    aliases=["leave", "disconnect", "나감"],
    description="봇을 음성 채널에서 나가게 합니다.",
)
async def leave_command(ctx: commands.Context) -> None:
    await bot.handle_leave(ctx)


@bot.hybrid_command(
    name="입장",
    aliases=["들어와", "소환"],
    description="봇을 지금 들어가 있는 음성 채널로 부르고 입장시킵니다.",
)
async def join_command(ctx: commands.Context) -> None:
    await bot.handle_join(ctx)


@bot.hybrid_command(
    name="단축어",
    aliases=["shortcut", "단축"],
    description="노래·플레이리스트를 짧은 명령어로 바로 재생하는 사용자별 개인 단축어를 설정합니다.",
)
@app_commands.describe(
    option=(
        "비우면 내 단축어 목록 · `설정 N 엔믹스 노래` 처럼 저장 · `삭제 N` 으로 삭제 · "
        "관리자는 `전체` 와 `<@유저|ID>` 지정 가능"
    )
)
async def shortcut_command(ctx: commands.Context, *, option: str = "") -> None:
    await bot.handle_shortcut(ctx, option)


@bot.hybrid_command(
    name="전적",
    aliases=["lol", "롤", "opgg"],
    description="OP.GG에서 리그 오브 레전드 소환사의 전적을 조회합니다.",
)
@app_commands.describe(query="소환사 닉네임#태그 (예: Hide on bush#KR1 · 태그 생략 시 KR1)")
async def record_command(ctx: commands.Context, *, query: str) -> None:
    await bot.handle_record(ctx, query)


@bot.hybrid_command(
    name="끝말잇기",
    aliases=["끝말", "wordchain"],
    description="한글 끝말잇기 미니 게임을 시작하고 진행합니다. (멀티 · 봇 1:1)",
)
@app_commands.describe(
    mode="비우면 멀티플레이(5초 모집) · 봇(솔로/1:1) · 상태 · 종료 · 참여 · 나가기"
)
async def wordchain_command(ctx: commands.Context, mode: Optional[str] = None) -> None:
    await bot.handle_wordchain(ctx, mode)


@bot.hybrid_command(
    name="참가",
    aliases=["참여", "join"],
    description="5초 모집 중인 끝말잇기에 참가합니다.",
)
async def wordchain_join_command(ctx: commands.Context) -> None:
    await bot.handle_wordchain_join(ctx)


@bot.hybrid_command(
    name="검색",
    aliases=["위키", "사전", "wiki"],
    description="위키백과와 웹에서 찾아 요약과 나무위키·구글 링크를 보여줍니다.",
)
@app_commands.describe(query="찾을 검색어 (예: 리센느)")
async def search_command(ctx: commands.Context, *, query: str) -> None:
    await bot.handle_search(ctx, query)


@bot.hybrid_command(
    name="상태",
    aliases=["핑", "ping", "status"],
    description="봇 주인·허용된 사용자 전용: 봇과 폰의 상태(핑·업타임·메모리·저장공간·배터리)를 확인합니다.",
)
@app_commands.describe(
    option=(
        "비우면 상태 보기 · `허용 [@멘션|ID|보기]` · `해제 <@멘션|ID>` · `금지 <@멘션|ID>` "
        "(허용 관리는 봇 주인 전용)"
    )
)
async def status_command(ctx: commands.Context, *, option: str = "") -> None:
    await bot.handle_status(ctx, option)


@bot.hybrid_command(
    name="배터리",
    aliases=["battery", "잔량"],
    description="봇 주인·허용된 사용자 전용: 봇이 돌아가는 폰의 배터리 잔량·충전 상태·온도를 확인합니다.",
)
async def battery_command(ctx: commands.Context) -> None:
    await bot.handle_battery(ctx)


@bot.hybrid_command(
    name="버전",
    aliases=["version", "ver"],
    description="현재 Bot UI 버전을 보여줍니다.",
)
async def version_command(ctx: commands.Context) -> None:
    await bot.handle_version(ctx)


@bot.hybrid_command(
    name="최근업데이트",
    aliases=["패치노트", "업데이트내용", "changelog"],
    description="최근 업데이트 내용 3개를 커밋 해시 없이 보여줍니다.",
    ignore_extra=True,
)
async def recent_updates_command(ctx: commands.Context) -> None:
    await bot.handle_recent_updates(ctx)


@bot.hybrid_command(
    name="급식",
    aliases=["점심", "메뉴"],
    description="강원중학교 오늘의 급식 메뉴만 확인합니다.",
)
async def meal_command(ctx: commands.Context) -> None:
    await bot.handle_meal(ctx)


@bot.hybrid_command(
    name="시간표",
    aliases=["수업"],
    description="강원중학교 오늘·어제·내일 시간표를 확인합니다.",
)
@app_commands.describe(option="비우면 오늘 · `어제`는 어제 · `내일`은 내일 시간표")
async def timetable_command(ctx: commands.Context, *, option: str = "") -> None:
    await bot.handle_timetable(ctx, option)


@bot.hybrid_command(
    name="브리핑",
    aliases=["아침브리핑", "날씨"],
    description="오늘의 춘천 날씨·미세먼지·강원중학교 급식을 바로 보여줍니다. (`설정 ...`으로 자동 브리핑 설정)",
)
@app_commands.describe(
    option="비우면 오늘 브리핑 바로 보기 · `설정 6시`처럼 쓰면 자동 브리핑 설정"
)
async def briefing_command(ctx: commands.Context, *, option: str = "") -> None:
    text = (option or "").strip()
    if text.startswith("설정"):
        rest = text[len("설정"):].strip()
        await bot.handle_briefing_config(ctx, rest)
        return
    await bot.handle_briefing(ctx)


@bot.hybrid_command(
    name="브리핑설정",
    aliases=["브리핑채널"],
    description="이 채널을 매일 지정한 시각에 자동 브리핑 채널로 설정하거나 해제합니다.",
)
@app_commands.describe(option="시각 (예: 6시, 6시 30분, 07:20) 또는 해제 · 빼면 07:00")
async def briefing_config_command(ctx: commands.Context, *, option: str = "") -> None:
    await bot.handle_briefing_config(ctx, option)


@bot.hybrid_command(
    name="업데이트",
    aliases=["업뎃", "update"],
    description="봇 주인 전용: 깃허브 최신 코드를 받아 봇을 재시작합니다. (허용·해제·금지로 허용 사용자 관리)",
)
@app_commands.describe(
    option="비우면 업데이트 실행 · `허용 @유저` · `해제 @유저` · `금지 @유저`"
)
async def update_command(ctx: commands.Context, *, option: str = "") -> None:
    await bot.handle_update(ctx, option)


@bot.hybrid_command(
    name="업데이트허용",
    aliases=["업뎃허용", "상태허용", "allowupdate"],
    description="봇 주인 전용: ?업데이트·?상태·?배터리 공통 허용 사용자를 추가하거나 목록을 보여줍니다.",
)
@app_commands.describe(target="비우면 또는 `보기`·`목록`·`list` 면 허용 목록 보기 · @멘션 또는 사용자 ID")
async def update_allow_command(ctx: commands.Context, *, target: str = "") -> None:
    await bot.handle_update_allow(ctx, target)


@bot.hybrid_command(
    name="업데이트해제",
    aliases=[
        "업데이트금지",
        "업뎃해제",
        "업뎃금지",
        "상태해제",
        "상태금지",
        "revokeupdate",
    ],
    description="봇 주인 전용: ?업데이트·?상태·?배터리 공통 허용 사용자를 목록에서 뺍니다.",
)
@app_commands.describe(target="@멘션 또는 사용자 ID")
async def update_revoke_command(ctx: commands.Context, *, target: str = "") -> None:
    await bot.handle_update_revoke(ctx, target)


@bot.hybrid_command(
    name="재시작",
    aliases=["restart", "리스타트", "리부트"],
    description="봇 주인 전용: 깃허브 업데이트 없이 봇만 재시작합니다. (?업데이트 허용 사용자 포함)",
)
async def restart_command(ctx: commands.Context) -> None:
    await bot.handle_restart(ctx)


@bot.hybrid_command(
    name="도움말",
    aliases=["help", "h", "명령어"],
    description="사용할 수 있는 명령어를 음악·기능 탭으로 보여줍니다.",
)
@app_commands.describe(category="음악 또는 기능 (빼면 음악)")
async def help_command(ctx: commands.Context, *, category: str = "") -> None:
    resolved = normalize_help_category(category)
    await safe_send(
        ctx,
        embed=build_help_embed(resolved),
        view=HelpView(resolved),
        ephemeral=True,
    )


@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction, error: app_commands.AppCommandError
) -> None:
    if is_expired_interaction_error(error):
        # 429 대기 등으로 3초를 넘겨 인터랙션이 만료된 경우 — 스택 없이 조용히 넘긴다
        logger.warning("만료된 인터랙션(10062) 슬래시 명령 오류 무시: %s", error)
        return
    logger.error("슬래시 명령어 오류", exc_info=error)
    msg = "❌ 명령어 처리 중 문제가 생겼어요. 잠시 후 다시 시도해 주세요."
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException as exc:
        if not is_expired_interaction_error(exc):
            logger.warning("슬래시 오류 메시지 전송 실패: %s", exc)
        channel = getattr(interaction, "channel", None)
        if channel is not None:
            try:
                await channel.send(msg)
            except (discord.Forbidden, discord.HTTPException):
                pass
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 실행
# ---------------------------------------------------------------------------
def setup_logging() -> None:
    logging.basicConfig(
        level=getattr(logging, LOG_LEVEL, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.http").setLevel(logging.WARNING)


def main() -> None:
    setup_logging()
    if not TOKEN or TOKEN.startswith("여기에"):
        print("❌ DISCORD_TOKEN이 아직 설정되지 않았어요.")
        print("   1) cp .env.example .env")
        print("   2) .env 파일을 열어 DISCORD_TOKEN= 뒤에 봇 토큰을 붙여넣으세요.")
        sys.exit(1)

    try:
        bot.run(TOKEN, log_handler=None)
    except discord.LoginFailure:
        print(
            "❌ 봇 토큰이 올바르지 않아요.\n"
            "   Discord Developer Portal > Bot > Reset Token 에서 다시 복사해 .env 에 넣어 주세요."
        )
        sys.exit(1)
    except discord.PrivilegedIntentsRequired:
        print(
            "❌ Message Content Intent 가 꺼져 있어요.\n"
            "   Developer Portal > Bot > Privileged Gateway Intents 에서 Message Content Intent 를 켜 주세요."
        )
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n👋 봇을 종료합니다.")
    finally:
        bot.cleanup_all_temp_files()


if __name__ == "__main__":
    main()

#!/usr/bin/env bash
# 🎵 Termux(안드로이드 폰)용 디스코드 노래봇 설치 스크립트
#
# 사용법 (Termux 안에서):
#   chmod +x setup_termux.sh
#   ./setup_termux.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

IS_TERMUX=0
if [ -d "/data/data/com.termux/files/usr" ]; then
  IS_TERMUX=1
fi

echo "🎵 디스코드 노래봇 Termux 설치를 시작합니다..."
echo "📂 설치 위치: $SCRIPT_DIR"

if [ "$IS_TERMUX" -eq 1 ]; then
  echo ""
  echo "📦 [1/4] 패키지 목록 업데이트 및 업그레이드..."
  pkg update -y
  pkg upgrade -y

  echo ""
  echo "📦 [2/4] 필수 패키지 설치 중..."
  echo "   python · ffmpeg · git · clang · make · rust · binutils · libsodium · libffi · openssl · nodejs"
  pkg install -y python ffmpeg git clang make rust binutils libsodium libffi openssl nodejs

  echo ""
  echo "🔐 PyNaCl 빌드 오류 방지: Termux 저장소의 python-pynacl 설치 시도..."
  pkg install -y python-pynacl || echo "ℹ️  python-pynacl 을 설치하지 못했습니다. pip 빌드로 진행합니다."
else
  echo ""
  echo "ℹ️  Termux가 아닌 환경으로 보여 패키지 설치(pkg)는 건너뜁니다."
fi

echo ""
echo "🐍 [3/4] 파이썬 패키지 설치 중..."
python -m pip install --upgrade pip setuptools wheel || echo "ℹ️  pip 업그레이드는 건너뜁니다."

if [ "$IS_TERMUX" -eq 1 ]; then
  export SODIUM_INSTALL=system

  # 🦀 davey(Rust/maturin) 빌드용 환경변수
  export ANDROID_API_LEVEL="${ANDROID_API_LEVEL:-$(getprop ro.build.version.sdk 2>/dev/null || echo 24)}"
  ANDROID_API_LEVEL="${ANDROID_API_LEVEL:-24}"
  export ANDROID_API_LEVEL

  if [ -z "${CARGO_BUILD_TARGET:-}" ]; then
    case "$(uname -m)" in
      aarch64|arm64)     CARGO_BUILD_TARGET="aarch64-linux-android" ;;
      armv7l|armv8l|arm) CARGO_BUILD_TARGET="armv7-linux-androideabi" ;;
      x86_64|amd64)      CARGO_BUILD_TARGET="x86_64-linux-android" ;;
      i686|i386|x86)      CARGO_BUILD_TARGET="i686-linux-android" ;;
      *)                 CARGO_BUILD_TARGET="$(uname -m)-linux-android" ;;
    esac
  fi
  export CARGO_BUILD_TARGET
  echo "🦀 Rust 빌드 환경: ANDROID_API_LEVEL=$ANDROID_API_LEVEL, CARGO_BUILD_TARGET=$CARGO_BUILD_TARGET"
fi

if ! python -m pip install --no-cache-dir -r requirements.txt; then
  if [ "$IS_TERMUX" -eq 1 ]; then
    echo ""
    echo "⚠️  일반 pip 설치 실패 — Termux 저장소 패키지로 보완한 뒤 다시 시도합니다..."
    pkg install -y python-pynacl python-aiohttp || true
    export SODIUM_INSTALL=system
    python -m pip install --no-cache-dir -r requirements.txt
  else
    echo "❌ pip 설치에 실패했습니다. 인터넷 연결과 위 로그를 확인해 주세요."
    exit 1
  fi
fi

# 유튜브 403/포맷 오류 방지를 위해 JS 런타임이 포함된 yt-dlp[default] 를 설치한다
# (nodejs 는 위 패키지 설치 단계에서 함께 설치된다)
echo ""
echo "🎬 유튜브 JS 런타임용 yt-dlp[default] 설치 중..."
python -m pip install --no-cache-dir --upgrade "yt-dlp[default]" || \
  echo "ℹ️  yt-dlp[default] 설치를 건너뒀습니다. 필요하면 나중에 'pip install -U \"yt-dlp[default]\" && pkg install -y nodejs' 를 실행해 주세요."

if [ ! -f ".env" ]; then
  cp .env.example .env
  echo ""
  echo "📝 [4/4] .env 파일을 새로 만들었습니다."
else
  echo ""
  echo "📝 [4/4] 기존 .env 파일을 그대로 둡니다."
fi

echo ""
echo "🔒 termux-wake-lock (백그라운드 종료 방지) 설정..."
if [ "$IS_TERMUX" -eq 1 ]; then
  if command -v termux-wake-lock >/dev/null 2>&1; then
    termux-wake-lock || true
    echo "   ✅ termux-wake-lock 을 켰습니다. (화면을 꺼도 봇이 계속 실행돼요)"
  else
    echo "   💡 termux-wake-lock 명령이 없어요. Termux 알림창에서 'Acquire wakelock'을 눌러 주세요."
  fi
else
  echo "   💡 Termux에서는 실행 전에 'termux-wake-lock' 명령을 한 번 실행해 주세요."
fi

echo ""
echo "✅ 설치 완료! 이제 아래 순서로 실행하세요."
echo ""
echo "  1) nano .env      → DISCORD_TOKEN= 뒤에 봇 토큰을 붙여넣고 저장 (Ctrl+O, Enter, Ctrl+X)"
echo "  2) termux-wake-lock"
echo "  3) python bot.py"
echo ""
echo "💡 슬래시 명령어가 안 보이면 잠시 기다리거나 .env 에 GUILD_ID=서버ID 를 넣어 다시 실행해 보세요."

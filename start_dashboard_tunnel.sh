#!/usr/bin/env bash
# 🌐 Bot UI 실시간 웹 대시보드 — Cloudflare 무료 퀵 터널 실행 스크립트
#
# 사용법 (Termux 안에서):
#   ./start_dashboard_tunnel.sh
#
# - 먼저 봇(`python bot.py`)이 켜져 있어야 대시보드(기본 127.0.0.1:8080)가 열려 있어요.
# - 이 스크립트는 `cloudflared tunnel --url http://127.0.0.1:8080` 을 실행해
#   https://xxxxx.trycloudflare.com 같은 임시 HTTPS 주소를 바로 발급합니다.
#   (주소는 이 터널을 끌 때까지 유효하고, 다시 켜면 새 주소가 나와요)
# - 고정 도메인을 쓰고 싶다면 README 의 "고정 도메인(내 도메인)으로 쓰기" 를 보세요:
#     cloudflared tunnel login
#     cloudflared tunnel create bot-ui-dashboard
#     cloudflared tunnel route dns bot-ui-dashboard dashboard.example.com
#     cloudflared tunnel run --url http://127.0.0.1:8080 bot-ui-dashboard
# - 대시보드 포트를 바꿨다면 .env 의 WEB_DASHBOARD_PORT 를 고치면 이 스크립트가 읽어요.

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

read_env_port() {
  # .env 에 적어 둔 WEB_DASHBOARD_PORT 값만 조용히 읽어 온다 (다른 값은 읽지/출력하지 않음)
  local file="$1" line value
  [ -f "$file" ] || return 0
  line="$(grep -E '^[[:space:]]*WEB_DASHBOARD_PORT=' "$file" | tail -n 1 || true)"
  [ -n "$line" ] || return 0
  value="${line#*=}"
  value="${value%%#*}"
  value="${value//[[:space:]]/}"
  value="${value//\"/}"
  value="${value//\'/}"
  value="${value//$'\r'/}"
  printf '%s' "$value"
}

ENV_PORT="$(read_env_port "$SCRIPT_DIR/.env")"
PORT="${WEB_DASHBOARD_PORT:-${ENV_PORT:-8080}}"
case "$PORT" in
  ''|*[!0-9]*) PORT=8080 ;;
esac
TARGET_URL="http://127.0.0.1:${PORT}"

if ! command -v cloudflared >/dev/null 2>&1; then
  cat <<'EOF'
❌ cloudflared 가 설치되어 있지 않아요.

Termux 에서 아래 중 하나로 설치해 주세요:
  1) pkg install -y cloudflared
  2) 패키지가 없으면 공식 바이너리:
       pkg install -y curl
       curl -L -o "$PREFIX/bin/cloudflared" https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64
       chmod +x "$PREFIX/bin/cloudflared"
     (arm64 가 아닌 기기는 cloudflared-linux-arm / cloudflared-linux-amd64 로 바꿔 주세요)
EOF
  exit 1
fi

echo "🌐 Bot UI 대시보드 터널을 엽니다 → ${TARGET_URL}"
echo "   잠시 뒤 출력되는 https://....trycloudflare.com 주소를 폰/PC 브라우저에서 여세요."
echo "   비밀번호: Termux 의 봇 시작 로그 또는 봇 폴더의 .dashboard_secret 파일"
echo "   멈추려면 Ctrl+C"
echo

exec cloudflared tunnel --url "$TARGET_URL" --no-autoupdate

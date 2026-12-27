# 🎵 폰용 디스코드 노래봇 (Termux)

남는 안드로이드 폰에서 **Termux**로 돌리는 가벼운 유튜브 노래봇입니다.
Java/Lavalink 없이 **Python + discord.py[voice] + yt-dlp + ffmpeg** 만으로 동작해서 RAM과 배터리를 아껴요.

## 폴더 구성

| 파일 | 역할 |
|---|---|
| `bot.py` | 봇 본체 (슬래시 명령 + `?` 접두사 명령 + 버튼 UI) |
| `web_dashboard.py` | 실시간 웹 대시보드 (aiohttp 내장 · 로그인 · 상태/제어 API · 소식 · 설정 · Discord OAuth2 · 반응형 HTML) |
| `CHANGELOG.json` | 대시보드 `소식` 탭에 보여 줄 버전별 업데이트 내역 (읽기 전용) |
| `start_dashboard_tunnel.sh` | Cloudflare 무료 터널(`cloudflared`)로 대시보드를 밖에서도 HTTPS 접속 |
| `VERSION` | Bot UI 버전 (현재 `17.4` — 자잘한 패치 +0.1(.5까지), 큰 기능·신규 기능 업데이트 +1.0) |
| `requirements.txt` | 파이썬 패키지 목록 |
| `setup_termux.sh` | Termux 원클릭 설치 스크립트 |
| `.env.example` | 토큰 설정 예시 (복사해서 `.env` 로 사용) |
| `README.md` | 이 안내서 |

---

## 1. Termux 설치

- **F-Droid (권장)**: https://f-droid.org/packages/com.termux/
- **GitHub 공식 releases (권장)**: https://github.com/termux/termux-app/releases

> ⚠️ **Play 스토어판 Termux는 구버전이라 패키지 설치·빌드가 자주 실패해요.** 꼭 F-Droid나 GitHub 공식판을 쓰세요.

---

## 2. 디스코드 봇 만들기 & 서버에 초대

1. https://discord.com/developers/applications 접속 → **New Application** → 이름 입력 → Create
2. 왼쪽 **Bot** 탭 → **Reset Token** → 표시된 토큰 복사
   - 토큰은 창을 닫으면 다시 못 보니 바로 메모해 두세요.
3. 같은 **Bot** 탭 아래 **Privileged Gateway Intents** → **Message Content Intent** 를 **켜기(ON)**
   - `?재생` 같은 접두사 명령에 필요해요.
   - Server Members Intent, Presence Intent는 꺼 둬도 됩니다.
4. 왼쪽 **OAuth2** → **URL Generator**
   - **Scopes**: `bot`, `applications.commands` 체크
   - **Bot Permissions**: `View Channels`, `Send Messages`, `Embed Links`, `Read Message History`, `Connect`, `Speak` 체크
   - 아래에 생성된 URL을 복사해 브라우저에서 열고 → 봇을 넣을 서버를 고른 뒤 **승인(초대)**

---

## 3. 폰에 옮기고 설치하기

1. `discord-music-bot-termux.zip` 을 폰의 **Download(다운로드)** 폴더에 복사
2. Termux 앱을 열고 아래 명령을 한 줄씩 입력:

```bash
pkg install -y unzip
termux-setup-storage
cd ~/storage/downloads
unzip discord-music-bot-termux.zip
cd discord-music-bot-termux
chmod +x setup_termux.sh
./setup_termux.sh
```

- `termux-setup-storage` 를 처음 실행하면 파일 접근 허용 창이 떠요 → **허용**
- `setup_termux.sh` 가 아래를 자동으로 처리해요:
  - `pkg update -y && pkg upgrade -y`
  - `python`, `ffmpeg`, `git`, `clang`, `make`, `libsodium`, `libffi`, `openssl`, `nodejs` 설치
  - `python-pynacl` 설치 시도 + `SODIUM_INSTALL=system pip install --no-cache-dir -r requirements.txt`
  - 유튜브 JS 런타임용 `yt-dlp[default]` 설치 (`nodejs` 포함 권장)
  - `.env` 파일 생성 (없을 때만)
  - `termux-wake-lock` 실행 (백그라운드 종료 방지)
- 중간에 `y/N` 을 물으면 `y` 입력. 처음 설치는 폰 성능에 따라 몇 분 걸릴 수 있어요.

---

## 4. 봇 토큰 넣기

```bash
nano .env
```

`DISCORD_TOKEN=여기에_봇_토큰을_붙여넣으세요` 의 `=` 뒤를 지우고 2단계에서 복사한 토큰을 붙여넣으세요.

저장: `Ctrl+O` → `Enter` → `Ctrl+X` 로 나오기

---

## 5. 실행

```bash
termux-wake-lock
python bot.py
```

- `로그인 완료: ...` 가 뜨면 성공! 🎉
- 함께 `웹 대시보드 시작: http://127.0.0.1:8080 · 로그인 비밀번호: ...` 로그가 한 줄 나와요 — 브라우저에서 그 주소를 열고 비밀번호를 넣으면 실시간 대시보드가 보여요. 밖에서도 보려면 `./start_dashboard_tunnel.sh` (아래 🌐 실시간 웹 대시보드 절 참고)
- `termux-wake-lock` 은 화면을 꺼도 봇이 계속 돌게 해 줘요. (Termux 알림창의 **Acquire wakelock** 버튼을 눌러도 됩니다)
- 끄려면 Termux에서 `Ctrl+C` (끈 뒤 `termux-wake-unlock` 으로 웨이크락 해제)
- 다음부터 켤 때는:

```bash
cd ~/storage/downloads/discord-music-bot-termux
termux-wake-lock
python bot.py
```

> 💡 폰 설정 → 앱 → Termux → 배터리 → **제한 없음(최적화 예외)** 으로 해 두면 화면을 꺼도 잘 안 꺼져요.

### 🔋 배터리 상태 · 15% 미만 자동 알림 (termux-api)

최신 안드로이드(SELinux) 기기에서는 봇이 `/sys/class/power_supply/battery` 를 직접 읽지 못해 `?상태` 에 배터리가 안 뜰 수 있어요. 이때는 Termux:API 의 `termux-battery-status` 로 대신 읽어요.

1. **Termux:API 앱** 설치 (F-Droid 또는 GitHub 공식 releases — Play 스토어판 Termux와 같이 쓰지 마세요)
2. Termux에서 `pkg install termux-api` 실행
3. `termux-battery-status` 를 한 번 실행해 `{"percentage": 78, "status": "DISCHARGING", ...}` 같은 JSON이 나오는지 확인

이제 `?상태` 에 배터리 잔량·상태·온도가 표시돼요. (sysfs 로 읽히면 `termux-battery-status` 는 부르지 않아요)

배터리만 빠르게 보고 싶으면 `?배터리`(별칭 `?battery`, `?잔량` · `/배터리`)를 치세요. 잔량·충전 상태·온도를 한눈에 보여 주고, 잔량이 **15% 미만이고 충전 중이 아니면** 빨간색으로 강조해요. 읽지 못하면 Termux:API 앱과 `termux-api` 패키지를 확인하라는 안내를 보내요. `?상태`·`?배터리` 는 봇 주인과 공통 허용 목록(`?업데이트허용`·`?상태허용`)에 있는 사용자만 쓸 수 있어요.

또한 봇은 60초마다 배터리를 확인해 **15% 미만이고 충전 중이 아닐 때** 서버 채팅(`system_channel` → 전송 권한이 있는 첫 텍스트 채널, 서버당 1곳)에 `🔋 봇 배터리가 부족해요!` 알림을 한 번 보내요. 잔량이 **20% 이상으로 회복되거나 충전기를 꽂으면** 다시 알림을 보낼 수 있고, 같은 방전 구간에서 봇을 재시작해도 중복으로 보내지 않아요(`.bot_status.json` 의 `low_battery_alerted`).

---

## Bot UI 버전과 시작 환영 메시지

- 봇 이름은 **Bot UI** 이고 현재 버전은 `VERSION` 파일에 적혀 있어요 (`17.4`).
- 버전 규칙: 자잘한 패치는 `0.1`씩 올려요 (`X.0 → X.1 → X.2 → X.3 → X.4 → X.5 → (X+1).0`). `.5` 다음 자잘한 패치는 다음 메이저 `(X+1).0` 으로 넘어가고, 큰 기능·신규 기능 업데이트는 `1.0`씩 올려요 (`6.0 → 7.0 → 8.0 → 8.1 → 8.2 → 8.3 → 9.0`, 예: `9.0 → 9.1 → 9.2 → 9.3 → 9.4 → 9.5 → 10.0 → 10.1 → 10.2 → 10.3 → 10.4 → 10.5 → 11.0 → 11.1 → 11.2 → 11.3 → 11.4 → 11.5 → 12.0 → 12.1 → 12.2 → 12.3 → 12.4 → 12.5 → 13.0 → 13.1 → 13.2 → 13.3 → 13.4 → 13.5 → 14.0 → 14.1 → 14.2 → 14.3 → 14.4 → 14.5 → 15.0 → 15.1 → 15.2 → 15.3 → 15.4 → 16.0 → 16.1 → 16.4 → 16.5 → 16.6 → 16.7 → 16.8 → 16.9 → 17.0 → 17.1 → 17.2 → 17.3 → 17.4`).
- 봇을 켜면 Discord에 `환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*` 메시지를 프로세스당 한 번 보내요. (게이트웨이 재연결 때는 다시 보내지 않아요)
- 보낼 채널은 `WELCOME_CHANNEL_ID` → 마지막 `?업데이트`·`?재시작` 을 실행한 채널 → 아침 브리핑 채널 순으로 고르고, 모두 없으면 조용히 건너뜁니다.
- `?상태` 와 `?도움말` 에도 `Bot UI 17.4` 가 표시돼요.

---

## 🌐 실시간 웹 대시보드 & Cloudflare 터널 (Bot UI 17.4)

봇을 켜면 `discord.py` 가 이미 쓰는 `aiohttp` 만으로 **웹 대시보드**가 함께 열려요. 추가로 `pip install` 할 패키지는 없어요.

- 주소: `http://127.0.0.1:8080` (기본값은 이 폰 안에서만 접속돼요)
- **뮤직 대시보드 (공개)**: 로그인 없이 `GET /` 가 바로 열려요. 사이드바의 **접속 서버** 선택, 상단 **검색**(노래 제목·아티스트·YouTube URL, 최대 5곡) → **+ 추가**, **음성 채널 선택 → 채널 입장**, NOW PLAYING 카드, 대기열(빼기·비우기), 하단 플레이어 바(셔플 · 반복 · 처음부터 · 재생/일시정지 · 스킵 · 정지 · **눌러서 위치를 옮기는 진행률 바** · 볼륨/음소거)를 누구나 쓸 수 있어요.
- **소식 탭 (공개 · Bot UI 12.0)**: 삼성 멤버스 `공지사항` 스타일의 차분한 목록이에요. `CHANGELOG.json` 의 버전별 업데이트와 관리자가 `관리 페이지 → 📢 소식 작성` 에서 올린 공지가 최신순으로 보이고, 아직 안 본 소식은 **빨간 점 + 굵은 글씨**로 표시돼요. 누르면 버전 배지 · 전체 날짜 · 변경 요약을 볼 수 있고, 읽은 소식은 `localStorage`(`botui_seen_updates`)에 기억돼 흐리게 바뀌며 다 읽으면 `소식` 글자 옆 빨간 점이 사라져요.
- **⚙️ 설정 (사이드바 아래 · 모바일 헤더)**: **테마 `다크` / `라이트` / `시스템`** 을 즉시 바꿔요 (`localStorage` `botui_theme`, `<head>` 인라인 스크립트로 첫 화면 깜빡임 없음). 로그인 상태(관리자 · Discord 사용자)를 보여 주고 **`로그아웃`**(`POST /api/logout`)으로 관리자·Discord 세션을 한 번에 지워요. 사이드바는 하단 고정 플레이어 바(72px) 위에서 끝나 `⚙️ 설정` 버튼과 계정 배지가 가리지 않아요.
- **🔐 Discord OAuth2 로그인 (선택)**: `.env` 에 `DISCORD_CLIENT_ID` · `DISCORD_CLIENT_SECRET` · `DISCORD_REDIRECT_URI` 를 넣으면 켜져요. **로그인 전에는 대시보드보다 전체 화면 `#login-gate` Discord 로그인 화면이 먼저** 뜨고(다크/라이트 토글 포함), 로그인하면 대시보드가 열리며 **로그아웃하면 다시 로그인 화면으로 돌아와요**. Discord 닉네임 · 프로필 사진이 표시되고, 곡을 담으면 신청자가 그 사람의 표시 이름으로 남으며, 접속 서버 목록이 **내가 속한 서버 ∩ 봇이 들어간 서버**로 자동으로 좁혀져요. 로그인한 사용자가 음성 채널에 들어가 있으면 `user_voice_channel_id` 를 내려 주어 음성 채널 드롭다운 · `+ 추가` · `채널 입장` 이 그 채널을 먼저 자동으로 골라요. 관리 페이지는 여전히 관리자 비밀번호 로그인 전용이라 친구가 Discord 로그인해도 재시작 · 업데이트 · 배터리는 볼 수 없어요. 키가 없으면 기존처럼 공개 + 관리자 비밀번호 모드로 100% 그대로 동작해요.
- **📢 소식 작성 → 디스코드 알림**: 관리 페이지 `📢 소식 작성` 카드에서 **`디스코드에도 알림 보내기`**(기본 체크)를 켜고 등록하면, 봇의 기존 시작/알림 채널(`resolve_startup_greeting_channel_id` → 없으면 서버마다 배터리 부족 알림과 같은 채널 1곳)로 `📢 [공지]` / `✨ [업데이트]` 임베드를 보내요. 제목·본문은 한도에 맞게 자르고 푸터에 `https://ysb131211.dev` 를 붙여요. Discord 전송이 실패해도 소식은 그대로 저장되고 응답은 `ok: true` · `discord_notified: false` · `discord_notify_error` 로 알려 줘요.
- **상태 탭 (공개 · Bot UI 12.3)**: 로그인 없이 **72시간 가동률·상태 페이지**가 열려요. 상단에 상태 표시등(`#22c55e` 초록 `정상 가동 중` / `#ef4444` 빨강 `봇 연결 대기 중`) · 설명(`누구나 열람 가능한 최근 3일(72시간) 봇 가동 및 점검 기록입니다.`) · **`↻ 새로고침`** 버튼이 있고, **최근 72시간 가동률** · **현재 연속 가동 시간**(실시간 초 단위, 아래에 `누적 N일차 · 2026-12-21 시작` 배지 — 가동일수는 `.bot_status.json` 의 `first_started_at` 기준 KST 날짜 차이 + 1, 2026-12-26 은 `6일차`) · **Discord 게이트웨이 핑** 3개 카드가 모바일 1열·폴더블/데스크톱 3열로 놓여요. 아래 **72시간 막대 타임라인**은 1칸 = KST 1시간(가장 오래된 칸 왼쪽 → 현재 칸 오른쪽)이며 `정상 가동`(다크 흰색/라이트 진한 잉크) · `재시작 / 점검 (일부 가동)`(회색) · `오프라인 (꺼짐)`(빨강) · `기록 이전`(흐림)을 범례로 보여 줘요. 마우스 포인터를 막대에 **얹기만 해도(클릭 없이)** 막대 위에 `12/26 20시 · 정상 가동` 툴팁이 뜨고 막대 사이를 옮기면 따라 움직이며, 터치·키보드 포커스도 같은 캡션을 보여 줘요. 이력은 `.uptime_history.json`(gitignore)에 시간대별로 저장되고, 30초 하트비트마다 online 틱 · `?업데이트`/`?재시작`/웹 재시작 때 `partial` · 부팅 때 꺼져 있던 빈 시간대는 `offline` · 기록 전 시간대는 `unknown` 으로 계산해 96시간 지난 기록은 자동으로 정리해요. `GET /api/status` 공개 응답에 `uptime_72h_percent`(online 1.0 · partial 0.5 · offline 0.0, unknown 제외)와 `uptime_history_72h` 72칸이 들어가요.
- **관리 페이지 탭 (관리자 전용)**: 비밀번호를 입력하기 전에는 `관리자 비밀번호를 입력하세요` 로그인 카드만 보이고, 로그인하면 🔋 배터리 · 🧠 RAM · 💾 저장공간 · 이전 꺼짐 · 업데이트 허용 사용자 · **🔄 봇 재시작** · **⬇️ 업데이트** · 로그아웃이 열려요.
- **관리자 로그인**: `POST /login` 으로 비밀번호를 확인하면 30일 동안 유효한 `HttpOnly` · `SameSite=Lax` 서명 쿠키로 유지되고, `cloudflared` 가 붙이는 `X-Forwarded-Proto: https` 를 보면 쿠키에 `Secure` 도 자동으로 붙어요.
- **비밀번호**: `.env` 의 `DASHBOARD_PASSWORD`(우선) → `WEB_DASHBOARD_PASSWORD` → 봇 폴더의 `.dashboard_secret` 파일 → 없으면 랜덤 비밀번호를 만들어 `.dashboard_secret` 에 저장(권한 600)하고, 봇을 켤 때 Termux 시작 로그에 한 줄로 보여 줘요. (`cat .dashboard_secret` 로 나중에 확인해도 돼요 · `.env` · `.dashboard_secret` · 관리자 소식 `.notices.json` · 72시간 가동 이력 `.uptime_history.json` · 로그인 세션 `.dashboard_sessions.json` 은 `.gitignore` 에 들어 있어 깃허브에 올라가지 않아요 · `CHANGELOG.json` 은 읽기 전용이라 관리자 소식은 `.notices.json` 에만 저장돼요)
- 디스코드 봇 토큰·`.env` 원문·비밀번호·쿠키는 어떤 응답에도 내보내지 않아요.

### 공개 / 관리자 권한 분리 (탭 구분)

| 탭 | 볼 수 있는 것 | 로그인 |
|---|---|---|
| `뮤직 대시보드` (공개) | 서버·음성 채널 선택 · 검색/추가 · NOW PLAYING · **🎤 실시간 싱크 가사(LRCLIB · 활성 줄 강조 · 줄 클릭 탐색)** · 대기열 · 셔플 · 반복 · 처음부터 · 재생/일시정지 · 스킵 · 정지 · 탐색(seek) · 나가기 · 볼륨 | 불필요 |
| `소식` (공개) | 버전별 업데이트 · 관리자 공지 목록(안 본 소식 빨간 점) · 상세 변경 내역 · 읽음 상태 | 불필요 |
| `상태` (공개) | 상태 표시등(정상 가동 중 / 봇 연결 대기 중) · ↻ 새로고침 · 최근 72시간 가동률 · 현재 연속 가동 시간(누적 `N일차` · 시작일) · Discord 게이트웨이 핑 · 72시간 막대 타임라인+호버 툴팁+범례 | 불필요 |
| `관리 페이지` (관리자) | 🔋 배터리(15% 미만·충전 아님 강조) · 🧠 RAM · 💾 저장공간 · 🕒 이전 꺼짐 · 👥 업데이트 허용 사용자(`닉네임 (ID)` 칩 · `+ 추가` · `×` 해제) · 🔄 봇 재시작 · ⬇️ 업데이트 · 로그아웃 | `DASHBOARD_PASSWORD` / `.dashboard_secret` |

- `GET /api/status?guild_id=...`: 비인증 요청에도 **200** 으로 공개 필드만 내려 주고(`authenticated: false`), 뮤직 대시보드(서버·음성 채널·재생 상태)와 공개 상태(가동일수·가동시간·핑)에 필요한 값만 담아요. `bot_name` 에는 지금 연결된 디스코드 봇의 실제 표시 이름이 들어가요. `auto_refresh_seconds` 는 `1.5` 이며, 화면은 1.5초마다 폴링하고 탭이 숨겨지면 멈춰요. `crossfade_seconds`(Bot UI 14.4 · 0~10 · 기본 3)도 공개 필드로 내려가 대시보드 설정 슬라이더가 모든 기기에서 같은 값을 보여 줘요. `battery` · `ram` · `disk` · `last_shutdown_text` · `allowed_users` 는 관리자 로그인 시에만(`authenticated: true`) 내려 주며, 비인증 요청에서는 하드웨어도 읽지 않아요.
- `GET /ws/control`: Bot UI 12.4 실시간 WebSocket — `{"type":"volume","guild_id":"...","volume":0~100}` 를 보내면 서버가 메모리에서 즉시 볼륨을 바꾸고 `{"type":"volume_ack","guild_id","volume","ok":true}` 로 답해요. 같은 서버를 보는 다른 기기에는 `{"type":"volume",...}` 를 전파하고, 모든 액션 직후·곡 시작/종료마다 `{"type":"status","status":...}` 스냅샷을 푸시해요. `{"type":"subscribe","guild_id":"..."}` 로 보는 서버를 구독해요. Discord OAuth2 가 켜져 있으면 로그인 세션 쿠키 없는 연결은 **401** 로 거절해요.
- `GET /api/changelog`: 공개 소식 목록 — `CHANGELOG.json` 의 버전별 업데이트 + 관리자가 `.notices.json` 에 올린 공지를 최신순으로 합쳐 돌려줘요 (`entries`).
- `POST /api/notices` · `DELETE /api/notices/{id}`: 관리자 전용 소식 작성 · 삭제 (미인증은 **401 Unauthorized** · `.notices.json` 에 원자적으로 저장, `CHANGELOG.json` 은 읽기 전용).
- `POST /api/allowed-users` · `DELETE /api/allowed-users/{user_id}` (Bot UI 14.0): 관리자 전용 업데이트 허용 사용자 추가 · 해제 (미인증 **401** · 봇 주인 해제 **400** · `.update_allowed_users.json` 에 원자적으로 저장하고 최신 `status` 를 돌려줘요). `/api/status.allowed_users` 는 `{ "id": "...", "name": "닉네임", "is_owner": bool }` 목록이에요.
- gzip (Bot UI 14.0 · 14.5): `GET /` · `/admin` · `/login` · `/api/status` · `/api/lyrics` 는 `Accept-Encoding: gzip` 요청에 `Content-Encoding: gzip` 으로 압축해 보내요 (~500KB → ~75KB).
- `GET /api/auth/login` · `GET /api/auth/callback`: Discord OAuth2 로그인(CSRF `state` 쿠키 · 서버 세션 쿠키 `HttpOnly` · `SameSite=Lax` · access token 은 서버에만 있고 클라이언트로 내보내지 않음). 환경변수가 없으면 **503** JSON 안내로 꺼져 있어요.
- `POST /api/logout`: 관리자 세션 + Discord 세션 쿠키를 모두 지워요.
- `GET /api/search?q=...` · `POST /api/search`: 영상 검색 결과(최대 5곡)를 제목·채널·길이·썸네일·주소로 돌려줘요 (Bot UI 12.3: youtubei 직통 검색 + 10분 TTL 캐시, 실패 시에만 yt-dlp flat 폴백).
- `GET /api/lyrics?title=...&artist=...&duration=...` (Bot UI 15.0): 공개 싱크 가사 API — 무료·API 키 없이 **LRCLIB** → **NetEase Cloud Music** → **QQ Music** 순서로 곡을 찾아 `{ ok, found, synced, lines: [{ time, text }], plain, source }` JSON으로 돌려줘요 (`source` 는 실제로 찾은 `"lrclib"` · `"netease"` · `"qq"`). `(가사 \I Lyrics)` · `[가사/번역]` · `(Official Video)` · `[MV]` · `[4K]` · 앞뒤 장식 이모지 · `Official MV : …` 같은 유튜브 제목 잡음을 걷어내고 `아티스트 - 곡명`을 분리한 뒤 아티스트·길이를 대조해 다른 곡·커버·반주는 거절해요(각 단계 4초 타임아웃 · `User-Agent: Bot UI 15.0`). 결과는 메모리 LRU 캐시(최대 60곡 · 찾음 6시간 · 못 찾음 30분 부정 캐시)에 담기고, 타임아웃·네트워크 오류에서도 `{ ok: true, found: false }` 로 조용히 끝나 `/api/status`·재생을 막지 않아요. 제목이 없으면 400.
- `POST /api/action`: `skip` · `toggle_pause` · `leave` · `join` · `add`/`enqueue`(Bot UI 12.3 — Discord 로그인 사용자가 음성 채널에 없으면 400 `먼저 음성 채널에 들어가 주세요!`) · `loop`/`repeat` · `volume` · **`crossfade`(Bot UI 14.4 — `seconds: 0~10`, 0 = 끔 · guild_id 없이도 전역 설정 · 숫자 아님 400 · `.bot_status.json` 에 저장)** · `queue_remove` · `queue_clear` · `shuffle` · `stop` · `replay` · `seek`(`position_seconds`, 0~길이로 보정, 라이브·재생 없음은 오류) 는 로그인 없이 허용, `restart` · `update` 는 관리자 전용이라 미인증 요청은 **401 Unauthorized** 로 거절해요. 모든 음악 액션 응답에는 최신 `status` 스냅샷이 함께 들어가 화면이 폴링을 기다리지 않고 즉시 갱신돼요.
- 비인증 `관리 페이지` 탭에는 `🔒 관리자 전용` / `관리자 비밀번호를 입력하세요` 로그인 카드(비밀번호 입력 + 로그인 버튼)만 보여요. 로그인하면 같은 30일 쿠키로 `상태`·`관리 페이지`가 함께 유지돼요.

### 대시보드에 있는 것

| 영역 | 내용 |
|---|---|
| 사이드바 (PC) | 봇 아바타 · **실제 디스코드 봇 이름**(`bot.user.display_name`/`name`, 로그인 전이면 `Bot UI`) + `v17.4` 배지 · `Web Controller`(줄바꿈 없이) · **접속 서버** 드롭다운 · `뮤직 대시보드`(`검색 · 대기열 · 재생 제어`) / `🎤 가사`(`싱크 가사 · 전체화면`) / `소식`(`업데이트 내역 · 공지`, 안 본 소식 있으면 **빨간 점**) / `상태`(`72시간 가동률 · 핑`) / `관리 페이지`(`배터리 · 재시작 · 권한`) 탭 — 탭 라벨 아래 한 줄 설명 · **💡 이 대시보드에서 할 수 있는 것** 접이식 안내 · 로그인 계정(Discord 닉네임 · 프사) · **`⚙️ 설정`** 버튼 · 1.5초 자동 갱신 표시 (초투명 유리에서도 `접속 서버` 라벨이 또렷한 고대비 글씨 · 데스크톱·폴드에서는 바깥 셸이 화면에 고정되어 사이드바가 페이지와 함께 스크롤되지 않고 오른쪽 콘텐츠 판만 스크롤돼요) |
| 상단 바 | 노래 검색 입력 + **검색** 버튼 · **음성 채널 선택** 드롭다운 + **채널 입장** 버튼 |
| 뮤직 대시보드 | **🔎 검색 결과** 카드(`닫기`, `+ 추가`) · **NOW PLAYING** 카드(120px 앨범 아트·스피커 배지·제목·채널·신청자, 곡 준비 중엔 `불러오는 중...` 표시 · **`🎤 가사` 토글 버튼**) · **📜 대기열** 카드(`✕` 빼기 · `비우기` · `나가기`) · **🎤 가사** 카드(**대기열 바로 아래** · PC·폴드 기본 펼침 · 헤더 `⛶ 전체화면`/`닫기` · 싱크 가사 활성 줄 강조·가운데 자동 스크롤·줄 클릭 탐색 / 일반 가사 / `이 곡의 가사를 찾지 못했어요.`) |
| 하단 플레이어 바 (PC) | 썸네일·제목·채널 · 셔플 · 반복 · 처음부터 / 흰색 원형 재생·일시정지 / 스킵 · 정지 · **누르거나 끌어서 위치를 옮기는 진행률 바**(경과 — 총 길이, 놓을 때 1번만 탐색하고 응답이 올 때까지 잠금) · 음소거 + 볼륨 슬라이더 + `%` (높이 72px, 타임스탬프가 잘리지 않게 여백 확보 · **드래그 중 ~80ms 마다 실시간 반영(디제잉 페이더식)**, 놓을 때 최종 값 확정) |
| 소식 탭 | 삼성 멤버스 공지사항 스타일 목록 — `[Bot UI 17.4] …` 제목 + `12. 27.` 날짜, 안 본 소식은 빨간 점 · 굵게, 누르면 버전 배지 · 전체 날짜 · 변경 요약 상세 보기(`← 소식 목록`) · 관리자 공지(`공지` / `업데이트`)도 같은 목록에 표시 |
| ⚙️ 설정 모달 | PC(≥900px) **2열 넓은 그리드(`min(820px, 92vw)`)** · **테마**(다크 / 라이트 / 시스템) · **애니메이션 느낌**(차분한 / 컴포트 / 활발한) 슬라이딩 Liquid Glass 세그먼트 캡슐 · 배경 효과 슬라이더(블러 강도 · 배경 진하기 · 유리 블러 · 유리 투명도) · **가사 스타일**(활성 줄 색 프리셋 `기본`·`화이트`·`스카이`·`민트`·`핑크`·`골드` + 직접 색 고르기, 글씨 두께 `600 보통`~`900 아주 굵게`, 글씨 크기 80~140%, `기본값`) · **🎧 크로스페이드 (곡 간 전환)** 슬라이더(0~10초 · 기본 3초 · 0 = `끔` · 서버 전역 설정) · **리퀴드 글래스** 켜기/끄기 토글(기본 켜짐 · 끄면 유리 블러·광택만 끄고 앨범 아트 배경·가사 배경 블러는 그대로) · 현재 계정(Discord 닉네임 · 프사 · 관리자 여부) · **🔐 Discord 로그인** / **로그아웃** — 유리 투명도 0% 에서도 글자가 비치지 않는 불투명 표면(`rgba(14,17,24,0.94)` / 라이트 `rgba(255,255,255,0.96)`) |
| 상태 탭 | 상태 표시등 + **정상 가동 중** · ↻ 새로고침 · **최근 72시간 가동률**(`99.2%` / `-`) · **현재 연속 가동 시간**(`1시간 23분 45초`, 실시간) + `누적 6일차 · 2026-12-21 시작` · **Discord 게이트웨이 핑**(`120 ms`) · **72시간 막대 타임라인** + `정상 가동` · `재시작 / 점검 (일부 가동)` · `오프라인 (꺼짐)` · `기록 이전` 범례 + 호버 툴팁(`12/26 20시 · 정상 가동`) |
| 관리 페이지 탭 | **4칸 컴팩트 통계 그리드**(모바일·갤럭시 폴드 펼침 2×2 · 데스크톱 4열 한 줄): 🔋 배터리 · 🧠 RAM · 💾 저장공간 · 🕒 이전 꺼짐 · 👥 업데이트 허용 사용자 · **📢 소식 작성**(제목 · `공지`/`업데이트` 태그 · 내용 · `등록` · 등록한 소식 `삭제`) · **🔄 봇 재시작 · ⬇️ 업데이트** (페이지 안 확인 상자에서 `확인` 을 한 번 더 — `confirm()` 팝업 없음 · 업데이트 버튼 아래에 진행 단계·결과 박스: `확인 중...` → `이미 최신 버전이에요` / `업데이트 완료 · 재시작 중...` / `오류: ...` + 받은 커밋 목록) |
| 모바일 (≤640px) | 봇 아바타 + 실제 봇 이름 + 접속 서버 pill 헤더(32px 아바타) · 음성 채널 행(인라인 검색창은 숨김) · 가로형 NOW PLAYING 카드(76px 아트 · `🎤 가사` 버튼 → 화면 아래에서 올라오는 가사 바텀 시트, 시트 헤더 `⛶ 전체화면` 으로 몰입형 전체화면 가사) · 플랫 카드 스택(중첩 박스 없이 헤어라인·여백) · 하단 탭 바(`뮤직`/`소식`/`상태`/`관리` 4탭, 슬림 54px, `소식` 글자 옆 빨간 점, 탭 전환 정상) · 헤더 `⚙️` 설정 버튼 · **오른쪽 아래 원형 Liquid Glass `🔍` 검색 플로팅 버튼(`#mobile-search-fab`)** → 전체 화면 검색 오버레이(상단 `<` · 최근 검색 최대 8개 · 하단 키보드 추적 `검색` 입력 알약) · 미니플레이어(스크롤 내리면 하단 탭 바 속으로 빨려 들어가듯 숨고 올리면 다시 나타남 · 탭하면 큰 앨범 아트·탐색 가능한 진행률·셔플/반복/처음부터·재생/스킵/정지·볼륨·나가기 시트) |
| 앰비언트 배경 | 재생 곡 앨범 아트를 블러 처리한 배경이 UI 뒤에서 곡마다 부드럽게 교체(없으면 딥 차콜 `#0b0b0c`), 카드는 반투명 단색(rgba) + 테두리·림 하이라이트 유리 표면 (`--glass-sheen` 그라데이션 레이어 제거) |

갤럭시 Z 폴드 펼침·태블릿(641~1024px)은 `@media (min-width: 641px) and (max-width: 1024px)` 전용 폴드 UI(**Bot UI 15.5·16.0·16.4 — 스크롤 따라 내려가는 플레이어 바 · 100% 음량 표시 꽉 차게 · 64px 레일 세로 드래그 스크럽 · 중첩 유리 블러 제거**: 기본값은 화면을 넓게 쓰는 64px 세로 아이콘 레일 (☰ 토글 + 무채색 미니멀 원형 아이콘 5개 + 아래 🔍 검색 아이콘)이고 오른쪽 콘텐츠는 항상 `margin-left: 64px` 고정이라 드로어를 여닫아도 재배치가 없어요. 레일과 드로어는 **하나의 같은 레이아웃**이라 왼쪽 64px 기둥의 아이콘은 열고 닫는 모든 프레임에서 제자리에 그대로 남고, 닫힘은 `clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0)` ↔ 펼침 `clip-path: inset(0 0 0 0 round 22px)` 로 오른쪽 끝만 260ms `cubic-bezier(0.22, 1, 0.36, 1)` 동안 잘라 내며 라벨 층(브랜드 · 메뉴 글씨 · 프로필 · 설정 · 서버 · 안내)이 `opacity` 로 함께 페이드해요 (통째로 밀어내던 `translate3d(-108%)` 슬라이드 없음 · 빈칸 없음). ☰ · 오른쪽 스와이프로 `min(300px, 38vw)` · 모서리 22px 둥근 플로팅 드로어가 `transform: translate3d(10px, 0, 0)` ↔ `translate3d(0, 0, 0)` 로 10px 떠오르고, 바깥 딤 배경(`transition: opacity 240ms ease`)을 톡 누르거나 왼쪽 스와이프 · Esc 로 접혀요. 활성 탭 하이라이트는 평평한 회색 배경이 아니라 PC와 같은 **슬라이딩 리퀴드 글래스 캡슐(`#nav-glass-pill`)** 이 맡아요 — 펼침 드로어에서는 `border-radius: 999px` 알약, 접힌 레일에서는 활성 아이콘을 감싸는 **44×44 원형 캡슐**로 미끄러지듯 옮겨 다니고, 스펙큘러 테두리 + 위쪽 안쪽 하이라이트 + 글래스 그라데이션으로 빛나요(16.0부터 바깥 `.sidebar` 블러 안의 중첩 `backdrop-filter: blur(10px) saturate(1.5)` 를 뺐어요 — 블러 없이 반짝임만 유지). 폴드 버튼(`.nav button` · `#fold-rail-toggle` · `#fold-rail-search` · `.fold-rail-backdrop`)에는 `-webkit-tap-highlight-color: transparent` 로 안드로이드 기본 파란 사각 터치 플래시를 없앴어요. 폴드 카드 · 드로어 · 검색 알약은 `rgba(24,26,32,0.58)`(라이트 `rgba(255,255,255,0.62)`) 반투명 프로스트 + `-webkit-backdrop-filter`/`backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45)` + `inset 0 1px 0` 스펙큘러 림의 Liquid Glass 표면이고, 유리 투명도·유리 블러 슬라이더를 그대로 따라요. 드로어가 열린 상태에서도 드로어 안과 딤 배경 위 세로 스와이프가 오른쪽 판 · 가사 · 대기열을 부드럽게 스크롤해요. 16.0에서는 아래로 스크롤하면 하단 플레이어 바가 GPU `transform: translate3d(0, 0, 0)` ↔ `translate3d(0, 115%, 0)` + `opacity: 0` 으로 260ms 동안 미끄러져 내려가고(위로 스크롤 · 맨 위 · 탭 전환 · 드로어 열림이면 즉시 복귀, 바닥 🔍 아이콘도 같은 속도로 내려옴), 접힌 64px 레일의 `.nav` 는 `touch-action: none` 으로 세로 드래그 스크럽이 되고(펼침 `open` 은 `touch-action: pan-y`), 활성 캡슐은 `will-change: transform` + `translate3d` 만으로 움직여요. 폴드 플레이어 바는 오른쪽 여백 16px · 음량 슬라이더 56px · `#volume-readout` 줄바꿈/축소 금지 + 최소 폭 34px 로 `100%` 가 잘리지 않아요. `html[data-perf="lite"]` 에서는 즉시 스냅 · 불투명 단색)로, 데스크톱(1024px 초과)은 사이드바 + 상단 바 + 콘텐츠 + 하단 플레이어 바의 3영역 레이아웃으로 맞춰져요. PC(≥1025px)와 휴대폰(≤640px) 레이아웃은 폴드 UI와 완전히 분리돼 있어요. **다크 · 라이트 · 시스템** 테마를 `⚙️ 설정` 에서 바로 바꿀 수 있고(라이트 테마는 삼성 멤버스처럼 밝은 회색 바탕 · 흰 카드 · 진한 글씨), 한 페이지 안에 스타일·스크립트가 다 들어 있고 글씨체만 Pretendard CDN(jsdelivr)에서 불러와요.

### ⏱️ Bot UI 17.4 — 가사 싱크 0.00초 고정(프레임 시계) · 쪼개진 한국어 자막 합치기 · 위치 이동(탐색) 자동 복구

- **재생 위치를 벽시계가 아니라 실제로 내보낸 PCM 프레임으로**: `time.monotonic() - current_started_at` 벽시계는 S22+ Termux 에서 프레임이 미세하게 밀릴 때마다 앞서가, 가사 하이라이트가 곡 초반 1~2초 빠르고 후반으로 갈수록 점점 더 앞서갔어요. 이제 `ClockPCMVolumeTransformer` 가 AudioPlayer 로 실제 내보낸 3,840바이트(20ms) 프레임 수를 `PlaybackClock` 에 적립해 `elapsed = 시작 오프셋 + 프레임 × 0.02초` 로 셉니다 — 곡 시작부터 끝까지 드리프트 0.00초예요.
- **시작 지연·일시정지·크로스페이드까지 정확**: 첫 프레임을 꺼내기 전에는 시계가 0.00초(ffmpeg 기동·버퍼 지연 무시), 일시정지 중에는 `read()` 가 없어 그 자리에서 멈춥니다. 크로스페이드 인계 순간에는 다음 곡이 페이드에서 이미 나간 구간(`incoming_seconds`)에서 시계를 다시 잡아 전환 직후에도 가사가 어긋나지 않아요. 크로스페이드 감시(`_crossfade_watch_loop`)와 조기 종료 판정도 같은 프레임 시계를 씁니다.
- **0.5초 실시간 위치 틱**: `/ws/control` 이 구독한 서버가 재생 중이면 0.5초마다 `type: "position"`(프레임 기준 `position_seconds`)을 밀어 주고, 클라이언트는 매 상태 스냅샷·위치 틱마다 기준점을 다시 잡아요(예전엔 2.5초 넘게 어긋났을 때만 다시 맞췄고, 0.5초 틱 사이만 벽시계로 보간). `/api/status.position_seconds` 도 프레임 시계를 씁니다.
- **쪼개진 유튜브 `ko` 자막 병합**: `So0ba8NuUq0` `神のまにまに` 에서 자막 제작자가 `そうさ 神のまにまに みんなありがと` 를 `그래` + `신의 뜻대로 모두 고마워` 두 큐로 쪼개 놓아 한국어만 큰 글씨로 튀어나오던 줄을, 직전 일본어 원문 줄의 `tr` 에 합쳐(`그래 신의 뜻대로 모두 고마워`) 보여 줘요. 조건은 직전 매칭 cue 와의 간격 3.0초 이하 · 다음 매칭 일본어 줄보다 앞 · 자기 원문 줄 없음이고, 3.0초를 넘으면 예전처럼 남겨요.
- **위치 이동(탐색) 실패 자동 복구**: 직통 스트림 주소가 만료(403)됐거나 입력 `-ss` 시작이 실패하면 바로 실패로 끝내지 않고 ① 캐시를 버리고 새 직통 URL 재추출 → ② yt-dlp 파이프(출력 `-ss`) 순으로 복구해 탐색을 이어 가요. 선버퍼링에는 상한(직통 4초 · 파이프 10초)을 둬 ffmpeg·네트워크가 멈춰도 `state.lock` 이 영원히 잠기지 않게 했고, 곡 맨 끝을 눌러도 항상 0.25초를 남겨 마지막 구간부터 재생돼요.
- **테스트 · 버전 17.4**: `tests/test_bot.py`·`tests/test_web_dashboard.py` 에 17.4 회귀 테스트 추가 — 프레임 시계(벽시계·일시정지·seek 오프셋·크로스페이드 인계 재조정), `/api/status`·WS `position` 틱이 프레임 위치를 쓰는지, QuickJS 로 위치 틱·스냅샷 재기준 잡기·탐색 중 위치 유지, 쪼개진 `ko` cue 병합과 3.0초 초과 시 유지, 만료 직통 URL → 새 URL 재추출 → 파이프 폴백 복구와 선버퍼 타임아웃 확인.

### 🛡️ Bot UI 17.3 — 가사 번역 엇갈림 차단 · 다른 출처 번역 섞임 픽스 · 가사 조회 캐시 통일

- **2단계 번역 엇갈림 차단 (춤추는 인형들 픽스)**: 라이브에서 1단계 원문 가사(YouTube 수동 자막 한국어 54줄) 위에 2단계 번역 응답(NetEase 일본어 79줄 + DeepL 번역)이 줄 번호만 맞춰 복사돼, `어쩔 방법도 없이 자기 혐오` 아래에 `춤추는 인형들` 이 붙던 문제를 막았어요.
- **같은 가사일 때만 아래에 붙인다**: 2단계 번역은 1단계 가사와 **출처 · 줄 수 · 줄마다 원문 글자**가 모두 같을 때만 기존 줄(.lyric-tr)에 제자리로 덧붙여요. DOM 줄 노드는 그대로 재사용해요.
- **더 좋은 출처면 통째로 교체**: 출처나 줄 수나 원문이 다르면 인덱스로 섞지 않아요. 1단계가 NetEase 가사인데 2단계가 YouTube 자막 하이브리드(일본어 원문 크게 + 사람 한국어 번역 작게 · 0.00초 싱크)처럼 더 좋은 출처에 번역이 있을 때만 가사 전체를 깨끗하게 다시 그려요. 어긋난 다른 출처 번역은 화면에도 번역 캐시에도 남기지 않아요.
- **1·2단계 가사 조회 캐시 키 통일**: `lyrics_lookup_cache_key()` 로 원문 요청과 `translate=1` 요청이 같은 키를 써서, 번역 요청이 다시 Piped·yt-dlp·NetEase 를 경쟁시켜 다른 출처로 엇갈리지 않아요. `translate=1` 은 Phase 1 이 캐시한 바로 그 줄들만 번역해요.
- **첫 응답부터 하이브리드**: `cc_ko_only`(YouTube 한국어 수동 자막 단독)일 때 병렬 `lookup_task` 를 `asyncio.shield` + 상한 대기로 끝까지 기다려, 첫 응답부터 일본어 원문(큰 글씨) + 사람 한국어 번역(작은 글씨 · 0.00초 싱크) 하이브리드를 돌려줘요.
- **yt-dlp 실패 이유 한 줄 로그 · 부정 캐시 오염 방지**: 유튜브 수동 자막 조회가 예외·오류로 비면 `YouTube 자막 yt-dlp 수동 자막 없음(영상ID): 이유` 를 한 줄로 남기고, 그 실패는 30분 "수동 자막 없음" 캐시로 굳히지 않아 다음 요청에서 다시 시도해요. 예외 없이 수동 자막이 진짜 없을 때는 자동 생성 자막 개수를 함께 남겨요.
- **연주곡 안내 문구 거절**: NetEase·QQ 가 연주곡에 넣는 한 줄짜리 안내 문구(`纯音乐，请欣赏` · `纯音乐` · `没有填词` · `instrumental`)뿐이면 가사가 없는 곡(`found: False`, `instrumental: True`)으로 보고, 화면에는 `가사가 없는 연주곡이에요.` 를 보여 줘요.
- **테스트 · 버전 17.3**: `tests/test_web_dashboard.py` 에 17.3 회귀 테스트 추가 — QuickJS 로 1단계 youtube-cc 54줄 + 2단계 netease 79줄 DeepL(`춤추는 인형들`) → 엉뚱한 줄에 붙지 않음, 같은 출처·줄 수·원문 → DOM 재사용 .lyric-tr 덧붙임, 더 좋은 youtube-cc 하이브리드 → 통째로 깨끗하게 교체, 같은 출처·다른 원문 → 덧붙이지 않음, HTTP API 로 `translate=1` 이 캐시된 1단계 결과만 번역·재조회 0, yt-dlp 실패 로그·부정 캐시 방지 확인.

### 🎶 Bot UI 17.2 — 일본어 원문(큰 글씨) + 유튜브 한국어 수동 자막(아래 사람 번역 · 0.00초 싱크) · yt-dlp 14초

- **일본어 원문 크게 · 유튜브 한국어 수동 자막은 아래 사람 번역으로**: 유튜브 영상에 사람이 올린 수동 자막이 `ko` 하나뿐이고(`So0ba8NuUq0` `神のまにまに` 3D Live Cover 등) 원문 자막이 없으면, 큰 글씨에는 병렬로 받아 둔 `LRCLIB`·`NetEase`·`QQ` 의 깨끗한 일본어·외국어 원문 싱크 가사를 띄우고 작은 글씨에는 유튜브 `ko` 수동 자막의 사람 한국어 번역을 그대로 붙여요.
- **0.00초 싱크 유지**: 가사 줄 시각은 유튜브 `ko` 수동 자막의 타임스탬프를 그대로 써요. 원문 가사가 곡 시작 2~5초 차이로 어긋나도 median 이동량(offset)과 순서 지키기 정렬로 짝지어요. 원문 앞머리의 제목·가수·크레딧 줄(`神のまにまに` · `Dancing Dolls` · `작곡: …`)은 걷어 내고 곡 중간의 같은 가사는 그대로 남겨요.
- **한국어 원곡은 그대로**: `FANFARE!` · `체포하겠어` 처럼 `LRCLIB`·`NetEase`·`QQ` 원문이 이미 한국어인 곡에는 일본어/외국어 원문을 끼워 넣지 않아요. 외부 원문 가사도 없고 유튜브 원문 자막도 없으면 예전처럼 유튜브 `ko` 수동 자막만 깨끗하게 보여 줘요.
- **`[번역]` 토글**: 끄면 아래 `.lyric-tr`(사람 번역)만 숨고 0.00초 싱크의 원문 가사만 크게 보여요. 사람 번역이 이미 붙은 가사는 기계 번역으로 덮어쓰지 않아요.
- **yt-dlp 수동 자막 추출 14초**: S22+ Termux 실측 9~12초(`R_B4tmy2DVA` `출항/抜錨` COVER — 수동 `en`·`ja`·`ko` 자막이 있는데도 8초에서 끊겼어요)를 놓치지 않도록 `YT_CC_YTDLP_TIMEOUT_SECONDS` 8.0 → **14.0초**, `YT_CC_YTDLP_WAIT_SECONDS` 8.5 → **14.5초**, `YT_CC_TIMEOUT_SECONDS` 12.0 → **18.0초**로 늘렸어요. `LYRICS_FETCH_TIMEOUT_MS = 25000` 안에 들어오고 찾은 자막은 6시간 캐시돼요.
- **테스트 · 버전 17.2**: `tests/test_web_dashboard.py` 에 17.2 회귀 테스트 추가 — `So0ba8NuUq0` ko 단독 자막 + NetEase 일본어 원문(머리줄 포함) → `source: "youtube-cc"` · 큰 글씨 `思い通りにいかないことだらけ` · 아래 `tr: "내 생각대로 되지 않는 것들 투성이"` · `time: 27.078` · `translation_provider: "youtube-cc"`, 한국어 원곡의 깨끗한 유지, 원문 없을 때 ko 폴백, `attach_lyrics_translation()` 이 사람 번역을 덮어쓰지 않음, 14초/14.5초/18초 상수 확인.

### 🎯⚡ Bot UI 17.1 — 유튜브 수동 자막 yt-dlp 직통 복구 · 가사 요청 25초 대기 · Piped 2초

- **폰 Termux yt-dlp 로 수동 자막(CC) 직통 추출**: 라이브에서 `yt-dlp --list-subs "https://youtu.be/So0ba8NuUq0"` 를 직접 돌리면 `ko Korean vtt, srt, …` 수동 자막이 나오는데도, 대시보드 가사는 `[NetEase]` 로 나오던 문제를 고쳤어요. 원인은 `fetch_lyrics()` 가 `fetch_youtube_cc_lyrics(..., ytdlp_fallback=False)` 로 불러 Piped 가 실패하면 yt-dlp 를 아예 건너뛰던 것이었어요. 이제 `ytdlp_fallback=True` 로 불러 Piped 가 실패·예외·빈 응답이면 **즉시** 폰의 yt-dlp(8초)가 유튜브 수동 자막을 직접 추출해요.
- **visionos 클라이언트 재시도**: yt-dlp 기본 클라이언트가 실패하거나 막히면 `--extractor-args youtube:player_client=visionos` 로 한 번 더 시도해요 (성빈 님 S22+ Termux 에서 visionos player API JSON 이 정상 추출되는 것을 확인).
- **Piped 2.0초 · yt-dlp 대기 8.5초**: Piped 대기 시간을 2.5초 → 2.0초로 줄이고, 커버·라이브 영상은 yt-dlp 수동 자막 결과를 최대 8.5초까지 기다려요. 커버·라이브 표기가 없는 일반 곡은 병렬로 받아 둔 LRCLIB·NetEase·QQ 결과를 바로 돌려주고, yt-dlp 가 뒤늦게 수동 자막을 찾으면 가사 캐시를 youtube-cc 로 조용히 올려 둬요. yt-dlp 실패·타임아웃이 일반 가사 결과를 삼키지 않도록 `asyncio.shield` 로 보호해요.
- **Termux 로그 한 줄**: `YouTube 자막 추출 성공 (yt-dlp): So0ba8NuUq0 ko 62줄` · `YouTube 자막 추출 성공 (piped): …` 처럼 어느 쪽에서 자막을 얻었는지 한 줄 정보 로그로 남겨요. 수동 자막을 찾은 영상은 6시간 캐시(타임아웃·예외 실패는 30분 "없음" 캐시에 남기지 않음)해요.
- **가사 요청 25초 대기**: 라이브에서 `아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)` 가 LRCLIB 에서 진짜 싱크 가사를 찾았는데도 18.51초 걸려 프론트의 12초 AbortController 에 끊겨 "가사를 불러오지 못했어요" 가 뜨던 문제를 고쳤어요. 가사 요청 상한을 12초 → **25초**로 늘려 일반 가사 검색(영문 제목 재검색 포함)과 yt-dlp 수동 자막 추출이 합쳐져 18초 넘게 걸려도 화면이 끊기지 않아요. 캐시에 있는 곡은 그대로 0.1초 안에 돌아와요.
- **테스트 · 버전 17.1**: `tests/test_web_dashboard.py` 에 17.1 회귀 테스트 추가 — Piped `StreamExtractException` + yt-dlp 수동 `ko` 자막 → `source: "youtube-cc"` 와 실제 `ko` 줄, Piped·yt-dlp 둘 다 실패 → 병렬 LRCLIB/NetEase 보존, visionos 클라이언트 재시도 옵션, 늦게 도착한 yt-dlp 의 캐시 업그레이드, 25초 가사 요청 상한 확인.

### 💨✨ Bot UI 17.0 — 가사 번역 60초 멈춤 픽스 · 가사 0.5초 즉시 표시 · 출처 배지 · 리퀴드 글래스 토글

- **가사 번역 60초 멈춤 픽스 (1~2.5초 목표)**: 라이브에서 70줄 곡을 번역하면 60초 넘게 응답이 없었어요. 제미나이 번역 요청에 생각 토큰을 끄는 설정(`thinkingConfig: {"thinkingBudget": 0}`)을 넣고, 요청 하나의 제한 시간을 20초에서 10초로 줄이고, 전체 제미나이 시간을 10초로 단단히 제한했어요. 묶음을 반으로 쪼개 재귀 재시도하던 경로를 없애고, 일시 오류(429·5xx·시간 초과)만 10초 예산 안에서 한 번 짧게 재시도한 뒤 바로 다음 번역기로 넘어가요. 모델이 생각 토큰 설정을 거부(HTTP 400)하면 그 설정만 빼고 한 번 더 시도해요.
- **무료 번역 폴백도 시간 상한**: Google 번역과 MyMemory 폴백 전체에 6초 예산을 두어, 여러 묶음을 순서대로 부르다 수십 초 기다리게 하지 않아요.
- **가사 0.5초 즉시 표시 (두 단계 로딩)**: 곡을 바꾸면 [번역] 이 켜져 있어도 먼저 번역 없는 원문 가사를 받아 바로 화면에 띄우고, 번역은 뒤이어 비동기로 받아 기존 줄 아래에 덧붙여요. 가사가 나오기까지 빈 화면으로 기다리지 않아요.
- **가사 미리 받기 · Piped 2.5초**: 유튜브 자막(Piped) 조회 제한 시간을 3.5초에서 2.5초로 줄였어요. 재생 중인 곡과 대기열 1번 곡의 가사는 상태를 주고받을 때 백그라운드로 미리 받아 두어 가사 패널을 열면 바로 떠요.
- **Piped 실패·타임아웃이 가사를 삼키지 않는다**: 병렬로 받아 둔 LRCLIB·NetEase·QQ 결과가 있는데 유튜브 자막(Piped)이 실패하거나 늦으면, 기다리지 않고 그 결과를 그대로 보여 줘요. 가사 서버가 타임아웃·5xx 로 실패해 "못 찾음" 이 나온 경우에는 30분 "가사 없음" 캐시를 남기지 않아요.
- **타임아웃·네트워크 오류 구분 + 자동 재시도**: 가사를 불러오다 시간이 초과되거나 네트워크가 끊긴 것은 "가사를 찾지 못했어요" 와 다른 오류 안내로 보여 주고, 같은 곡에 그대로 있으면 1.2초 뒤 한 번 부드럽게 자동 재시도해요.
- **가사 출처 배지**: 전체화면 가사 헤더에 `YouTube 자막` · `NetEase` · `LRCLIB` · `QQ Music` 처럼 이 곡 가사의 출처를 은은한 반투명 알약으로 보여 줘요. 유튜브에 사람이 올린 수동 자막이 있는지, 없어서 일반 가사로 넘어갔는지 한눈에 알 수 있어요.
- **커버 표기 판별 보강**: `cover` · `[cover]` · `(cover)` · `【cover】` · `커버` · `[커버]` · `(커버)` · `【커버】` · `歌ってみた` · `불러보았다` · `(원곡 | 작곡가)` · ` / ` · ` x ` 표기를 모두 커버·우타이테 영상으로 알아봐요.
- **저사양 그래픽 모드 → 리퀴드 글래스 토글**: 설정의 저사양 그래픽 모드를 없애고 **리퀴드 글래스** 켜기/끄기 토글 하나로 바꿨어요(기본 켜짐 · 브라우저에 기억). 끄면 카드·사이드바·플레이어 바의 유리 블러와 광택만 꺼서 반투명 단색 표면으로 가볍게 그리고, 앨범 아트 배경과 가사 배경 블러 슬라이더는 그대로 동작해요. 또 리퀴드 글래스가 꺼져 있으면 애니메이션 느낌이 `활발한` 일 때 화면만 `컴포트` 로 낮춰 보여 주고, 다시 켜면 저장해 둔 `활발한` 이 그대로 살아나요.
- **테스트 · 버전 17.0**: 제미나이 생각 토큰 설정·10초 상한·분할 재시도 제거·400 재시도, 두 단계 가사 로딩(원문 먼저 · 번역 덧붙임), 커버 표기·가사 출처 배지, Piped 실패가 LRCLIB 결과를 삼키지 않는지, 리퀴드 글래스 토글과 애니메이션 느낌 낮춤을 회귀 테스트로 확인해요.

### 🎯🎤 Bot UI 16.9 — 모든 유튜브 영상 수동 자막(CC) 무조건 1순위 · 제미나이 가사 번역 안정화

- **모든 유튜브 영상에서 수동 자막(CC) 무조건 1순위**: 라이브에서 `(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린` 처럼 `cover`/`커버` 키워드가 없는 제목이 `is_youtube_cc_priority_title()` 에서 `False` 로 빠져 수동 자막을 아예 건너뛰던 버그를 고쳤어요. 이제 `fetch_lyrics()` 는 `video_id` 가 있으면 **제목 키워드와 무관하게** YouTube 수동 자막(CC)을 Piped API(3.5초)로 `LRCLIB · NetEase · QQ` 와 **동시에** 확인해요. 사람이 올린 수동 자막(`autoGenerated == False`)이 있으면 `youtube-cc` 가 항상 1순위(0.00초 싱크 + 사람이 만든 한국어 번역)이고, 자막이 없거나 Piped 가 3.5초 안에 답하지 않으면 병렬로 받아 둔 `LRCLIB · NetEase · QQ` 결과를 추가 지연 없이 그대로 돌려줘요(`ytdlp_fallback=False` — yt-dlp 6초 폴백은 `fetch_youtube_cc_lyrics()` 직접 호출 · `alt` 후보에만 남겨요).
- **제목 패턴 보강**: `is_youtube_cc_priority_title()` 이 키워드 없이도 `(원곡 | 작곡가)` 세로줄 괄호 · ` / ` 빗금 · ` x ` 콜라보 표기를 커버·우타이테 제목으로 알아봐요.
- **제미나이 가사 번역 경화 (긴 곡 반쪽만 google 로 섞이던 라이브 버그)**: 70줄 긴 곡에서 한 묶음이 `maxOutputTokens: 4096` 에 걸려 `finishReason=MAX_TOKENS` 로 잘리자 그 묶음만 `google` 번역으로 폴백해 `provider: "google,gemini"` (`하나님의 주님` 같은 기계 번역)가 섞이던 문제를 고쳤어요. `_gemini_translate_lines_batch()` 가 줄 수·글자 수에 맞춰 **`maxOutputTokens` 를 최소 `8192` · 최대 `32768`** 로 계산하고, 일시 오류(HTTP 429/5xx · `timeout` · `MAX_TOKENS` · 긴 묶음 줄 수 불일치 · 빈 응답)는 **1회 재시도**(`LYRICS_TRANSLATE_GEMINI_MAX_ATTEMPTS = 2` · MAX_TOKENS 시 출력 한도 2배)하고, 그래도 `MAX_TOKENS`·줄 수 불일치면 **묶음을 반으로 나눠** 제미나이로 끝까지 번역해요.
- **폴백 이유 한 줄 경고 로그**: 제미나이가 실패해 다른 제공자·무료 번역으로 넘어갈 때마다 `HTTP 429 (RESOURCE_EXHAUSTED · …)` · `timeout(20s)` · `finishReason=MAX_TOKENS(maxOutputTokens=…)` · `줄 수 불일치(기대 N, 응답 M)` · `빈 응답` · `JSON 파싱 실패` 처럼 정확한 이유를 `logger.warning` 한 줄로 남겨요. `_lyrics_translate_http_post_json()` 도 실패 응답 본문에서 상태·메시지를 뽑아 `_LYRICS_TRANSLATE_HTTP_LAST_ERROR` 에 남기고, 한 곡 안에서 유료→무료 번역이 섞일 때는 `가사 번역 유료 제공자 실패로 무료 google 폴백 — …` 경고를 더해 Termux 로그에서 바로 확인할 수 있어요.
- **테스트 · 버전 16.9**: `tests/test_web_dashboard.py` 에 16.9 회귀 테스트 추가 — 커버·MV 키워드 없는 `(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x 아오쿠모 린` 제목 + `video_id` + Piped 수동 자막(`autoGenerated: false`) → `source: "youtube-cc"` 1순위(사람 한국어 번역), 수동 자막 없음 → yt-dlp 6초 대기 없이 `LRCLIB · NetEase · QQ` 폴백, `is_youtube_cc_priority_title()` 의 `(원곡 | 작곡가)` · ` / ` · ` x ` 패턴, 70줄 일본어 가사가 `gemini` 한 곳에서 잘림·타임아웃 없이 끝나는지(`maxOutputTokens ≥ 8192` · 1~2묶음), `MAX_TOKENS` 1회 재시도(출력 한도 2배) · 반으로 나눠 복구 · `HTTP 429`·`timeout` 정확한 폴백 경고 로그 확인. `VERSION` · `bot.py`(`𝟏𝟔.𝟗`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### 🖼️✨ Bot UI 16.8 — 고해상도 실키 보케 블러 · 2패스 블러 · YouTube 자막 Piped 빠른 조회

- **고해상도 프리블러 캔버스 (240×135 업스케일 흐릿함 제거)**: `AMBIENT_TIER_*` 를 올렸어요 — 0% HD 원본 그대로(캔버스 생략) · 1~9% **`1280×720`** (`blurScale: 0.55 * (1280 / 960)`) · 10~24% **`960×540`** (`blurScale: 0.55`) · 25~100% **`640×360`** (`blurScale: 0.55 * (640 / 960)`). 세 티어 모두 **`quality: 0.92`** 이고 대시보드·전체화면 가사 배경이 같은 `ambientTierFor()` · `ambientBlurPx()` 파이프라인을 함께 써요. 240×135 JPEG 0.75 를 9배 늘리던 흐릿한 배경이 사라져요.
- **WebP 우선 인코딩 · JPEG 0.92 폴백**: `ambientImageMime()` 이 `canvas.toDataURL("image/webp")` 로 지원 여부를 한 번만 확인해 `encodeAmbientBitmap()` 이 **`image/webp`** 로 먼저 굽고(그라데이션 색띠 없음), 미지원 브라우저·WebP 실패 시 **`image/jpeg` 0.92** 로 자연스럽게 폴백해요. `toBlob` 이 없는 구형 브라우저만 JPEG data: URL 로 폴백하고 blob: URL 회수는 그대로예요.
- **2패스 실키 블러 · 가장자리 클램핑**: `drawAmbientBlurred()` 가 각 패스 `blurPx / √2` 로 두 번 흐리게 해(합치면 같은 강도) 그라데이션이 한층 매끄러워요. 1패스는 캔버스보다 **`pad = Math.ceil(blurPx * 2) + 2`** 만큼 넓은 임시 캔버스에 굽고 2패스가 최종 캔버스에 그대로 그려 가장자리가 투명으로 번지며 어둡게 뭉개지는 것을 막아요.
- **실키 보케 강도 · 색감 유지**: `AMBIENT_MAX_BLUR_PX` 를 **24 → 36** 으로 올려 640×360 캔버스에서도 100%까지 일정하게 깊어지고, 과할 정도로 빠지지 않게 `saturate(1.65)` 대신 **`saturate(1.42)`** 로 색감을 살짝만 올려요. 블러 이미지는 곡·티어·강도마다 한 번만 구워 정적 blob: 로 두므로 실행 중 GPU 부담은 그대로 0% 수준이에요.
- **YouTube 자막 가사 Piped 경량 조회 (yt-dlp 타임아웃 픽스)**: `/api/lyrics?video_id=...` 가 8.9초 동안 yt-dlp 만 기다리다 4초 타임아웃으로 아무 자막도 못 찾던 라이브 실패를 고쳤어요. 이제 `_youtube_cc_probe_subtitles_piped()` 가 **Piped API(`https://api.piped.private.coffee/streams/<video_id>`)** 를 **3.5초** 타임아웃으로 먼저 호출해 `subtitles` 배열에서 **`autoGenerated is False`(사람이 올린 수동 자막)만** 고르고(`code` · `mimeType` → `ttml`/`vtt`/`json3`/`srt`), 실패·빈 응답일 때만 yt-dlp 를 **6초** 상한으로 2차 폴백해요. 전체 상한은 `YT_CC_TIMEOUT_SECONDS = 12.0` — 실패하면 `YouTube 자막 Piped 조회 실패(...)` · `YouTube 자막 yt-dlp 폴백 시간 초과(...)` 한 줄 경고를 남겨 Termux 로그에서 정확한 이유를 바로 볼 수 있어요.
- **테스트 · 버전 16.8**: `tests/test_web_dashboard.py` · `tests/test_bot.py` 에 16.8 회귀 테스트 추가 — `1280×720` / `960×540` / `640×360` 티어와 `quality: 0.92`, `AMBIENT_MAX_BLUR_PX = 36`, 2패스 블러(`blurPx/√2` · `saturate(1.42)` · `pad = ceil(blurPx*2)+2` 가장자리 클램핑), `image/webp` 우선 + `image/jpeg` 0.92 폴백 QuickJS 테스트, Piped API 응답에서 수동 자막(`autoGenerated: false`)만 골라 `source: "youtube-cc"` · `translation_provider: "youtube-cc"` 로 돌려주고 yt-dlp 가 타임아웃해도 성공하는지 확인. `VERSION` · `bot.py`(`𝟏𝟔.𝟖`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### 🎨🖼️ Bot UI 16.7 — 블러 0~100% 매끄럽게 · 깜빡임 없는 배경 전환 · 유튜브 자막 보강 · 가사 번역 말투 통일 · 가사 로딩 속도

- **CSP `img-src` 에 `blob:` 누락 픽스 (검은 배경의 진짜 원인)**: `SECURITY_HEADERS` 의 Content-Security-Policy 가 `img-src 'self' data: https:;` 라서 `canvas.toBlob()` → `URL.createObjectURL(blob)` 로 구운 프리블러 비트맵이 **Chromium·삼성 인터넷에서 전부 조용히 차단**되고 있었어요. `img-src 'self' data: blob: https:;` 로 고쳐 대시보드 앰비언트(`ambient-a`/`ambient-b`) 와 전체화면 가사 배경(`ambient-lyrics`) 모두 실제로 보이게 했어요. 모바일에서 `가사 배경 진하기 100%` + 블러 41/87/98% 가 새까맣게 보이던 문제(22132)도 같은 원인이었어요.
- **전체화면 가사 배경 = 뮤직 대시보드와 같은 파이프라인**: `LYRICS_FS_BG_TIERS`(240×135/160×90/120×68) · `4 + pct * 0.24` 바닥 블러 공식을 없애고, `lyricsFsBgTierFor()` · `lyricsFsBgBlurRadius()` 가 대시보드와 같은 **`ambientTierFor()` + `ambientBlurPx()`** 를 그대로 써요(0% HD 원본 · 1~9% 960×540 · 10~24% 640×360 · 25%+ 240×135 · 960 캔버스 기준 1%당 0.55px, 화면 폭 비율로 환산하면 티어를 넘어도 같은 기울기). `saturate(1.65)` · `pad = ceil(blurPx*2)+2` · `tier.quality` 까지 동일해서 1%부터 100%까지 30%대의 평평한 구간이나 티어 경계의 급점프 없이 선명한 아트 → 실키 보케가 매끄럽게 깊어져요. 슬라이더(`가사 배경 블러` · `가사 배경 진하기`)는 그대로 독립이에요.
- **슬라이더 드래그 중 깜빡임(검은 화면) 제거**: 새 프리블러 비트맵을 `confirmAmbientImageDecoded()` 로 실제 디코드(`Image().onload`/`decode()`) 확인한 뒤에만 레이어를 교체해요. 디코드 전까지 현재 활성 레이어를 그대로 두고, 실패한 이미지(`onerror`)는 적용하지 않아요(`renderAmbientBitmap()` · `renderLyricsFsBitmap()` · `applyLyricsFsLayer()` 공통).
- **모바일 `[배경]` 팝오버 겹침 픽스**: `@media (max-width: 1024px)` 에서 `.lyrics-bg-pop` 을 헤더 버튼 줄 아래(`top: calc(max(14px, env(safe-area-inset-top, 0px)) + 88px)`) · `right: max(12px, env(safe-area-inset-right, 0px))` · `width: min(320px, calc(100vw - 24px))` 로 내리고, 열 때 `setLyricsBgPop()` 이 `#lyrics-fs-head` 의 `getBoundingClientRect().bottom + 8` 로 정확히 맞춰요. `[번역] [배경] [축소]` 버튼을 덮거나 화면 밖으로 잘리지 않아요.
- **YouTube 수동 자막(CC) 실전 보강**: BCP-47 지역 변형(`ko-KR` · `ja-JP` · `en-US` · `en-GB` · `zh-Hans` 등)을 대표 코드 우선으로 매칭하는 `_yt_cc_find_lang()`, `srv3`/`ttml` XML 자막 파서(`_yt_cc_parse_xml()`), JSON3 `)]}'` 접두사 · `dDurationMs` 없는 롤링 큐 보정, 제작·번역 크레딧 줄(한국어·일본어·영어) 거르기, 시간이 겹치거나 0.25초 안에 이어지는 같은 문장만 합치는 중복 큐 정리, 원문 한 줄에 한국어 번역이 여러 큐로 나뉜 경우 공백으로 이어 붙이는 `pair_youtube_captions()` 를 넣었어요. 4초 타임아웃 · LRCLIB · NetEase · QQ 폴백 · 영상 ID별 6시간/30분 캐시 유지. `serialize_track()` 은 `webpage_url` · `original_url` · `id` 순으로 `video_id` 를 뽑아 `watch?v=` · `youtu.be/` · `music.youtube.com/watch?v=` · `/shorts/` · `/live/` 주소를 모두 처리해요.
- **가사 번역 품질 보강**: 제미나이 기본 모델 **`gemini-3.8-flash`** · `x-goog-api-key` 헤더 유지. `_parse_llm_translation_text()` 가 마크다운 코드 펜스(닫는 펜스 누락 포함) · 앞뒤 설명 · 불릿을 걷어 내고, 번호가 건너뛰어도 순서가 맞으면 등장 순서대로 받아요. `harmonize_lyrics_speech_register()` 가 한 곡의 번역문에서 존댓말(`~입니다`/`~해요`)과 반말(`~해`/`~한다`)이 섞이면 다수 말투를 기준으로 안전한 어미만 바꿔 말투를 하나로 맞춰요. 한국어 줄은 감지 단계에서 건너뛰고(외부 요청 0), 사람이 만든 YouTube 자막 번역(`tr`, `translation_provider: "youtube-cc"`)은 기계 번역으로 덮어쓰지 않아요. 제공자 보고는 `youtube-cc` · `gemini` · `openai` · `deepl` · `google` · `mymemory` 그대로예요. API 키는 환경변수에서만 읽어요.
- **가사 로딩 속도**: `lyricsTrackKey()` 에 `video_id` 를 포함해 같은 제목이라도 다른 영상이면 새로 찾고, 곡이 바뀌면 진행 중이던 `/api/lyrics` 요청을 `AbortController` 로 즉시 취소하고 `resetLyricsContent()` · `가사를 불러오는 중…` 으로 예전 가사를 바로 지워요. `buildLyricsQueryParams()` 는 `video_id` · `duration` · `translate` · `alt` 를 그대로 싣고, `GET /` · `/api/status` gzip · 하드웨어 캐시 · `/api/thumb` 캐시 히트 즉답(`Cache-Control: public, max-age=21600`, `Cross-Origin-Resource-Policy: same-origin`) 을 유지해요.
- **테스트 · 버전 16.7**: `tests/test_web_dashboard.py` · `tests/test_bot.py` 에 16.7 회귀 테스트 추가 — CSP `img-src` 에 `blob:` 포함, 슬라이더 드래그 중 활성 레이어 유지 · 디코드 전 교체 금지 QuickJS 테스트, 전체화면 가사 배경이 대시보드와 같은 티어·블러 곡선을 쓰는지 1/10/28/50/100% 확인, 모바일 팝오버 위치 CSS·JS 확인, YouTube 자막 BCP-47 변형 · XML · 크레딧 · 중복 큐 · 원문+번역 묶기, `video_id` 추출 다섯 가지 주소 모양, Gemini 번역 파서(코드 펜스 · 번호 건너뛰기 · 1:1 줄 수 · 말투 통일 · 한국어 줄 건너뛰기 · `youtube-cc` 보존) 확인. `VERSION` · `bot.py`(`𝟏𝟔.𝟕`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### 🎬🖼️ Bot UI 16.6 — 유튜브 수동 자막(CC) 가사 · 사람 한국어 번역 · 썸네일 프록시로 전체화면 가사 블러 복구 · 제미나이 기본 모델 gemini-3.8-flash

- **YouTube 수동 자막(CC) 가사 소스 (`"유튜브 자막에서 커버곡이나 이런거는"`)**: 현재 곡에 유튜브 영상 ID(`serialize_track` 이 `webpage_url` 에서 뽑아 `video_id` 로 내려 줌 · `/api/lyrics?video_id=...`)가 있고 제목이 커버·라이브·MV·가사 영상(`is_youtube_cc_priority_title()` — `cover` · `커버` · `live` · `라이브` · `3d` · `mv` · `가사` · `lyrics` · `ver.` · `acoustic` · `remix` · `불러보았다` · `歌ってみた` · `【…】`)이면 LRCLIB · NetEase · QQ 보다 먼저 **YouTube 에 사람이 올린 수동 자막(`subtitles`)** 만 확인해요 (자동 생성 자막 `automatic_captions` 는 쓰지 않아요). yt-dlp 로 자막 목록만 읽고(≤4초 타임아웃) JSON3 · WebVTT · SRT 를 파싱(`parse_youtube_captions()`)해 0.00초부터 정확한 싱크 가사로 보여 줘요.
  - **사람 한국어 번역 짝짓기**: 원문(`ja` 우선 → `en` → 기타)과 `ko` 사람 번역 자막이 함께 있으면 시간 겹침으로 1:1 짝지어(`pair_youtube_captions()`) 원문 줄 아래에 사람 번역을 그대로 답니다(`translation_provider: "youtube-cc"` — 기계 번역을 전혀 거치지 않으며, `attach_lyrics_translation()` 도 이 번역을 덮어쓰지 않고 그대로 돌려줘요). `ko` 만 있으면 한국어 싱크 가사만, 원문만 있으면 원문 싱크 가사만 보여 주고 번역은 `[번역]` 토글을 켤 때만 붙어요.
  - **정제 · 캐시 · 폴백**: HTML·`<c>`·`<00:00:01.000>` 태그와 엔티티를 걷어 내고, `자막 제작:` 같은 크레딧 줄 · 기호만 있는 줄 · `[Music]` 표시는 버리고, 겹쳐 반복되는 자막 큐는 하나로 합쳐요. 영상 ID별 LRU 캐시(최대 40개 · 찾음 6시간 · 없음 30분), 자막이 없거나 4초 안에 못 받으면 그동안 함께 돌린 LRCLIB · NetEase · QQ 결과로 조용히 폴백해요. 모든 유튜브 영상은 `다른 가사`(`?alt=N`, `_lookup_all_lyrics_candidates(..., video_id=...)`) 후보에서도 YouTube 자막을 고를 수 있어요.
- **썸네일 same-origin 프록시 · 전체화면 가사 블러 복구 (`f_01 -> f_02 -> f_04`)**: `i.ytimg.com` 썸네일을 `img.crossOrigin = "anonymous"` 로 직접 읽다가 CORS 거절·캔버스 오염으로 `renderLyricsFsBitmap()` 이 조용히 원본 썸네일로 폴백해 가사 배경 블러 0→36→57% 가 아무 변화도 없고 밝기 감지(`measureLyricsFsLuminance`)도 깨지던 문제를 고쳤어요. `GET /api/thumb?url=<encoded>` 가 **https + 허용 호스트(`i.ytimg.com` · `img.youtube.com` · `i9.ytimg.com` · `lh3.googleusercontent.com` · `yt3.ggpht.com`)만** 통과시키는 엄격한 SSRF 허용 목록으로 업스트림을 대신 받아 와요(5초 타임아웃 · 3MB 상한 · `Content-Type: image/…` 검증 · 리다이렉트도 매번 재검증 · 최대 32개 LRU · 6시간 TTL · `Cache-Control: public, max-age=21600`). `renderLyricsFsBitmap()` 과 `renderAmbientBitmap()` 은 허용된 썸네일이면 `/api/thumb?url=...` 를 먼저 시도하고, 프록시가 실패하면 원래 외부 주소로 폴백해요. 이제 블러 0~100% 가 실제로 바뀌고 밝은 아트에서의 짙은 잉크 전환도 제대로 동작해요.
- **저사양 모드 안내**: `isAmbientLite()` 일 때 `#lyrics-fs-blur-slider` 아래에 `저사양 모드에서는 블러가 꺼져 있어요` 라는 작은 흐린 안내(`#lyrics-fs-lite-hint`)를 보여 주고, `진하기` 스크림(`--lyrics-bg-dim`)은 저사양·일반 모드 모두에서 바로 반영돼요.
- **제미나이 기본 모델 교체**: Google 이 `gemini-2.0-flash` 에 HTTP 404(`models/gemini-2.0-flash is no longer available`) 를 돌려줘 기본 모델을 **`gemini-3.8-flash`** 로 바꿨어요(`LYRICS_TRANSLATE_GEMINI_DEFAULT_MODEL` · `.env.example` · README).
- **테스트 · 버전 16.6**: `tests/test_web_dashboard.py` 에 16.6 회귀 테스트 추가 — `/api/thumb` (허용 `i.ytimg.com` 프록시·캐시 히트 1회 · SSRF 호스트 400 · 비이미지 502 · `Cache-Control` 확인), `renderLyricsFsBitmap()`/`renderAmbientBitmap()` 이 `/api/thumb?url=...` 를 먼저 요청하고 프록시 실패 시 원본 주소로 폴백하는 QuickJS 테스트, 저사양 모드 블러 안내 표시·진하기 스크림 반영 테스트, `is_youtube_cc_priority_title()` · VTT/JSON3/SRT 파싱(태그 제거 · 크레딧 제거 · 중복 큐 합치기) · `ja+ko` 짝짓기 · 커버 영상에서 `youtube-cc` 우선 선택과 자막 없을 때 폴백 · `?alt=N` 후보 포함 · `translation_provider: "youtube-cc"` 보존 · `/api/lyrics?video_id=` 엔드포인트 테스트. `VERSION` · `bot.py`(`𝟏𝟔.𝟔`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### 🌐🎤 Bot UI 16.5 — 한국어 곡명 영문 제목 자동 재검색 · 가사 없음 안내 가운데 정렬

- **한국어 곡명 영문 제목 자동 폴백 (`"그렇다고 아예 안뜨는거 좀 / 찾을 생각을 해야지"`)**: 한국어 제목으로 LRCLIB · NetEase · QQ 세 소스가 모두 0건이면, 곡명에 한글이 있고 괄호에 영문 별칭이 이미 없는 경우에 한해 곡명을 무료 Google Translate `gtx`(`sl=ko&tl=en`, 24시간 메모리 캐시)로 번역해 다시 세 소스를 병렬 조회해요. 예: `아일릿(ILLIT) - 체포하겠어 (가사/Lyrics)`(182초) → `"I'll arrest you"` / `"I'm arresting you"` → 앞의 `I'll` · `I` · `will` · `going to` 를 걷어 내고 `-ing` 진행형은 기본형으로 바꾼 키워드 `arrest you` + 괄호 속 영문 아티스트 별칭 `ILLIT` → LRCLIB `you re under arrest` · ILLit · 181.0초 · 싱크 44줄과 정확히 맞아요 (실기기 응답 확인). 영문 후보도 번역 제목과의 엄격한 제목 겹침(겹침 0이면 거절) + 재생 길이 ±6초 이내(순위 0~1)만 인정해서, 같은 가수의 다른 곡 `Cherish (My Love)`(182초)나 길이가 18초 다른 후보는 100% 거절해요.
- **가사 없음·불러오는 중 안내 문구 가운데 정렬 (`photo-9cb499de881a43ca8ca13cbba13d5e48.jpg`)**: `.lyrics-head` 를 `flex: 0 0 auto; width: 100%;` 로 카드 맨 위 한 줄에 고정하고, `.lyrics-status` · `.lyrics-empty` 를 `flex: 1 1 auto; display: flex; align-items: center; justify-content: center; width: 100%;` 로 바꿔 헤더 아래 남은 영역 한가운데에 가지런히 놓았어요. `이 곡의 가사를 찾지 못했어요.` 가 `🎤 가사` · `[번역] [전체화면] [닫기]` 옆이 아니라 빈 본문 가운데에 자리해요.
- **테스트 · 버전 16.5**: `tests/test_web_dashboard.py` 에 16.5 회귀 테스트 추가 — `I'll` · `I` · `will` · `going to` 키워드 제거와 제목 겹침 점수, 아일릿 `체포하겠어` → `You’re Under Arrest` 영문 제목 자동 폴백(모의 LRCLIB · 182초)과 24시간 번역 캐시, `Cherish (My Love)` 거절 · 길이 190초 거절 · 괄호 영문 별칭 시 번역 생략 · 번역 실패 안전 종료, `.lyrics-head` 한 줄 고정 · `.lyrics-status`/`.lyrics-empty` 중앙 정렬 CSS·DOM 구조 검사. `VERSION` · `bot.py`(`𝟏𝟔.𝟓`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### ⚡➕🎨 Bot UI 16.4 — 가사 3소스 병렬 검색 · `+ 추가` 클릭 레이스 픽스 · 20초 프리페치·대기열 #1 즉시 프리페치 · 전체화면 가사 배경 반전/강화 · 밝은 아트 가독성

- **가사 3소스 병렬 검색 (`3× faster!` · `"가사 로딩도 좀 느려"`)**: `_lookup_lyrics_candidates()` 가 LRCLIB → NetEase → QQ 를 차례로 기다리지 않고 `asyncio.gather` 로 세 소스를 동시에 조회해요(소스별 제목 후보 순회 + `asyncio.wait_for` 로 `LYRICS_CANDIDATES_BUDGET_SECONDS` 예산 유지). 16.4 의 엄격한 규칙은 그대로 — 제목 겹침이 없으면 거절, `翻唱` 팬 커버는 뒤로 밀고, 길이 ±6초 이내 싱크 최우선(25초 초과는 마지막 수단), 같은 순위면 소스 순서(LRCLIB 우선)가 이겨요. 캐시 · `/api/lyrics?alt=N` 동작 불변.
- **아티스트 이름을 곡명으로 검색하던 버그 (`아일릿(ILLIT) - 체포하겠어` → `ILLIT` → `Cherish (My Love)`)**: `build_lyrics_query_candidates()` 는 이제 `아티스트 - 곡명` 제목에서 아티스트 이름(`ILLIT` · `아일릿`)을 `(곡명, '')` 단독 후보로 절대 내보내지 않아요. 곡명은 `체포하겠어` 하나뿐이고 `(체포하겠어, 아일릿(ILLIT))` · `(체포하겠어, 아일릿)` · `(체포하겠어, ILLIT)` · `(체포하겠어, 업로더)` · `(체포하겠어, '')` 순서로만 찾아요. 아티스트 없는 마지막 후보는 ±6초 이내로 길이가 맞는 싱크만 받아들여 다른 가수의 같은 제목 곡을 막아요.
- **검색 결과 `+ 추가` 클릭 레이스 픽스 (`20261227-0528-33…mp4`)**: `.search-results-panel` · `.btn-add` 의 `pointerdown`/`mousedown` 에서 `preventDefault()` + `stopPropagation()` 으로 검색창 포커스를 빼앗지 않고 안쪽 클릭 대기(`insideSearch` · `searchInsideClickPending`)를 표시해요. `+ 추가` 를 누른 뒤 곧바로 바깥을 눌러 바깥 `pointerdown` 이 먼저 들어와도(터치 지연) 목록을 지우지 않고 150ms 뒤로 닫기를 미뤄서 `click` 핸들러가 `/api/action` (add) 을 반드시 보내게 했어요. `finishInsideSearchPointer()` 가 클릭 처리 뒤 예약된 닫기를 취소해요.
- **20초 프리페치 리드 + 대기열 #1 즉시 프리페치 (`"새로 재생하는거는 크로스페이드가 작동을 안함 / 다음곡 로딩이 너무느려서"`)**: `CROSSFADE_PREFETCH_LEAD_SECONDS` 를 10초 → **20초**로 올려(`crossfade_prefetch_lead_seconds` = max(crossfade + 6, 20)) 곡이 끝나기 20초 전에 다음 곡 스트림을 미리 풀어 선버퍼링을 끝내요. 재생 중에 새 곡이 대기열 #1(index 0)이 되면 `_prefetch_queue_head_now()` 가 `prefetch_track_stream` 을 즉시 백그라운드로 시작하고(`prefab` Track 캐시 + Track 에 스트림 바로 채움), 같은 Track 객체엔 중복 태스크를 만들지 않으며 #1 이 바뀌면 이전 태스크를 취소해요. `resolve_track_stream()` 도 미리 푼 스트림 캐시를 먼저 써요.
- **전체화면 가사 배경 `진하기` 반전 (`"반대임"` · `20261227-0546-18…mp4`)**: 슬라이더 값이 클수록 배경(앨범 아트)이 선명하게 보여요 — 스크림 알파 = `(100 - 값) / 100` (`0%` = 검은 베일 1.00 · `100%` = 원본 그대로 0.00), 기본값은 45%(알파 0.55, 예전 55% 와 같은 어둠)로 바꿨어요. 설정 모달 · 팝오버 슬라이더 값 · 라벨도 45%.
- **전체화면 가사 배경 블러 강화 (`"그리고 너무 효과가 블러 잘안먹음"`)**: 블러 강도(%) → 캔버스 티어 **0~49% 240×135 · 50~79% 160×90 · 80~100% 120×68** + 흐림 반지름 **0%(0px) · 1~100%(4~28px, `4 + pct * 0.24`)** 로 `ctx.filter = "blur(r px) saturate(1.4)"`. `input` 마다 60ms 디바운스로 바로 다시 구워 끌자마자 반영되고, `lyricsFsBitmapKey()` 로 해상도·반지름이 바뀌면 캐시된 blob 을 쓰지 않고 다시 구워요. `ctx.filter` 미지원 · 비트맵 실패 시 `raw = true` 로 표시해 원본 썸네일로 폴백하고 다음 동기화에서 다시 시도해요(정상 모드에서는 프리블러 blob 이 항상 원본을 대신해요).
- **밝은 앨범 아트에서도 또렷한 가사 (`"100% 쫙 당기면 아예 글자가 안보임"` · `photo-d629e30…jpg`)**: 전체화면 `.lyrics-line` · `.lyric-tr` · `.lyrics-fs-title` 에 다층 `text-shadow: 0 2px 16px rgba(0,0,0,0.72), 0 0 28px rgba(0,0,0,0.45)`(라이트 테마는 밝은 헤일로), 헤더 버튼 `[번역] [배경] [축소]` 에 진한 반투명 알약 `rgba(12, 16, 24, 0.58)` + 헤어라인 테두리. 비활성 가사 줄은 전체화면에서 `opacity: 0.62` 로 살짝 올렸어요.
- **적응형 잉크 (`"방금 너가 말한거 처럼 해도"`)**: 오프스크린 캔버스의 평균 밝기를 16×9 프로브(`getImageData`, try/catch 로 CORS 오염 무시)로 재서, `lum ≥ 0.60` 이고 스크림 알파 `≤ 0.35`(진하기 ≥ 65%) 면 `#lyrics-panel[data-lyrics-ink="dark"]` 로 가사 · 제목이 짙은 잉크 `#0f172a` + 부드러운 흰 헤일로로 뒤집혀요.
- **테스트 · 버전 16.4**: 3소스 병렬 가사 조회(동시 실행 · 가장 맞는 후보 선택), `build_lyrics_query_candidates` 아티스트 이름 단독 후보 금지, 검색 `+ 추가` `pointerdown` 보호 QuickJS 회귀 테스트, 대기열 #1 즉시 프리페치 · 20초 리드 테스트, 진하기 반전 · 블러 티어/반지름 · 적응형 잉크 테스트 추가. `VERSION` · `bot.py`(`𝟏𝟔.𝟒`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### 🎌📐 Bot UI 16.4 — 원곡 일본어 가사 우선 · 전체화면 가사 배경 복구 · 가사 가운데 정렬 · 모바일 여백

- **원곡 일본어 가사 우선 검색 (`출항 (抜錨(발묘) / 나나호시 관현악단 ナナホシ管弦楽団) | 아카네 리제(Akane Lize) 【COVER】` 픽스)**: 중첩 괄호까지 짝을 맞춰 읽고, 괄호 속 일본어 원곡 제목 · 원곡 가수(`抜錨` + `ナナホシ管弦楽団`)를 뽑아 한국어 번역 제목(`출항`) · 커버 가수(`아카네 리제`)보다 먼저 검색해요. 그래서 2:36 짜리 중국 팬 커버 LRC가 아니라 3:28 원곡 가사의 타임스탬프를 잡아요.
- **팬 업로드 크레딧 제거 · 커버 가사 후순위**: `翻唱` · `图源` · `作词` · `作曲` · `编曲` · `混音` · `母带` · `制作` · `词曲` · `原唱` · `LRC` · `字幕` · `翻译` 뒤에 `:`/`：` 가 붙은 머리말 줄을 지워요. `翻唱` 이 남아 있던 팬 커버 후보는 원곡 · 공식 가사가 있으면 길이가 맞아도 뒤로 밀어요.
- **곡명이 겹치지 않으면 다른 곡으로 거절 (`아일릿(ILLIT) - 체포하겠어` → `Cherish (My Love)` 픽스)**: LRCLIB · NetEase · QQ 세 가사 선택기 모두 검색어 곡명과 후보 곡명의 부분 문자열 · 공유 토큰 · 글자 2-그램 겹침을 확인해요. 겹침이 0이면 아티스트 · 길이가 비슷해도 다른 곡으로 보고 거절 — 잘못된 가사를 보여 주는 대신 찾지 못했어요 라고 알려요.
- **전체화면 가사 배경 복구 (저사양 모드 포함)**: `data-perf="lite"` 에서도 전체화면 가사를 열면 앨범 아트 원본을 흐림 없이 정적으로 깔고(`--lyrics-bg-dim` 진하기 0~100% 즉시 반영 · 캔버스 · objectURL 0), `data-idle="1"` 절전 중에는 배경을 통째로 숨겨 한 프레임도 그리지 않아요. 60초 무입력 절전은 전체화면 가사가 열려 있으면 들어가지 않아요(탭을 숨기면 즉시 깊은 절전).
- **헤더 잘림 · 정렬 · 스크롤바 수정**: `.card:hover` 의 `translateY(-2px) scale(1.015~1.02)` 가 전체화면 패널을 화면 밖으로 밀어 상단 제목이 반쯤 잘리던 버그를 `transform: none !important` 로 막았어요. 헤더는 `max(14px, env(safe-area-inset-top))` 여백을 두고, 제목은 PC · 폴드 · 휴대폰 모두 화면 정가운데에 와요(폴드 · 폰은 제목 한 줄 + `[번역] [배경] [축소]` 버튼 한 줄). 가사 목록은 화면 오른쪽 끝까지 `width: 100%`, 스크롤바는 5px 반투명 막대, 각 줄은 `max-width: 1080px` 가운데 정렬이에요. 위쪽 빈칸은 퍼센트 `padding-block`(가로 기준) 대신 `clamp(64px, 28vh, 220px)` 로 바꿨어요.
- **수동 가사 싱크 조절(− · 0.0s · +) 제거**: 인라인 헤더 · 전체화면 헤더 · 배경 팝오버에서 캡슐을 없앴어요. `localStorage` 에 남은 `botui_lyrics_offset` 값은 읽지도 쓰지도 않고 항상 0으로 봐요.
- **모바일 여백 (`22128.jpg` · `22130.jpg` 픽스)**: `≤640px` 에서 NOW PLAYING 카드 `14px 16px` 여백 · 아트 84px · 15px 제목 · 스피커 배지와 음표 아이콘 안 겹침, 관리 페이지 2×2 통계 카드 `12px 13px` · 보조 글씨 11.5px, 하단 여백 200px 로 맨 아래 업데이트 카드가 미니플레이어에 걸치지 않아요.
- **그래픽 · 절전 다이어트**: 저사양 모드의 글꼴 강제 교체(`Malgun Gothic`)를 없애 토글 순간 글리프 재래스터 스파이크를 지웠어요. 유리 블러 0px 이면 `html[data-glass-blur="0"]` 으로 `backdrop-filter` 를 아예 끄고, `html[data-idle="1"]` 절전 중에는 `.ambient-bg` 를 통째로 숨기고 유리 표면의 `backdrop-filter` · `filter` · 애니메이션 · 전환을 모두 끕니다. 절전 중 웹소켓 푸시 · 폴링 · 앰비언트 재그리기도 멈추고, 깨어날 때 한 번에 동기화해요.
- **테스트 · 버전 16.4**: `tests/test_web_dashboard.py` 에 16.4 회귀 테스트 추가 — 원곡 일본어 제목 우선 후보 순서, 중첩 괄호 정리, `翻唱`/`图源` 크레딧 제거와 커버 후순위, ILLIT `체포하겠어` 대 `Cherish (My Love)` 제목 겹침 거절, 전체화면 헤더 · 스크롤바 · 가운데 정렬 CSS, 저사양 · 절전 배경 QuickJS, 유리 블러 0px 속성. `VERSION` · `bot.py`(`𝟏𝟔.𝟒`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### ✍️ Bot UI 16.4 — 시적인 가사 번역 · 다른 가사 후보 · 폴드 검색 겹침 수정 · 전체화면 가사 배경 수정 · 스크롤 최적화

- **가사 한국어 번역 다중 제공자 체인 (선택 키 · `.env` 에만)**: 우선순위는 **`GEMINI_API_KEY` → `OPENAI_API_KEY` → `DEEPL_API_KEY` → 무료 Google Translate(`gtx`) → `MyMemory`** 예요. 키가 없거나 제공자가 실패하면 다음 제공자로 조용히 넘어가요. 제미나이는 REST `generateContent`(기본 모델 `gemini-3.8-flash`, `GEMINI_MODEL` 로 변경), 오픈에이아이는 `/v1/chat/completions`(기본 `gpt-4o-mini`, `OPENAI_MODEL`), 딥엘은 키가 `:fx` 로 끝나면 `https://api-free.deepl.com/v2/translate`, 아니면 `https://api.deepl.com/v2/translate` 를 써요. LLM 에는 번호 매긴 가사 줄을 **자연스럽고 시적인 한국어**(반말/존댓말 말투 통일 · 곡의 감정 유지)로 번역해 **줄 수가 정확히 같은 JSON 배열 또는 번호 목록**으로 받도록 요청하고, 줄 수가 다르면 딥엘/무료로 깔끔하게 폴백해요.
- **줄별 언어 감지 — 혼합 곡 · 에코 금지 (21853.jpg 픽스)**: 한국어와 영어/일본어가 섞인 곡(예: 이찬혁 — 멸종위기사랑)은 **줄마다** 언어를 따로 판별해요. 한글이 절반 이상인 줄은 번역하지 않고 빈 `tr` 로 두며(외부 요청 0 · 에코 0), 외국어 줄만 `ja`(가나 있음) · `zh-CN`(한자만) · `en`(라틴 글자) 으로 묶어 **명시적 원문 언어**(`sl=ja` · `sl=en` · `sl=zh-CN`)로 번역해요 — `sl=auto` 를 쓰지 않아 곡 전체를 한국어로 오인하던 문제를 없앴어요. 번역문이 원문과 똑같은 에코 줄은 백엔드와 프런트엔드 양쪽에서 `.lyric-tr` 을 아예 그리지 않아요.
- **번역 캐시 제공자 분리**: 캐시 키가 `(원문 sha1, 제공자 태그, 목표 언어)` 예) `"<sha1>|gemini:gemini-3.8-flash|ko"` · `"<sha1>|deepl-free|ko"` · `"<sha1>|free|ko"` 라서, 나중에 키를 넣어도 옛 무료 번역 캐시를 쓰지 않고 바로 새 번역으로 바뀌어요. 응답에는 `translation_provider` 도 함께 붙어요.
- **다른 가사 후보 (`GET /api/lyrics?alt=N`)**: `alt=0, 1, 2 …` 로 **LRCLIB · NetEase · QQ** 모든 소스와 제목 후보에서 찾은 가사 후보를 싱크 우선 → 길이 근접 순위 → 소스 순서로 정렬한 목록을 순환해요(응답에 `candidate_index` · `candidate_count` · `candidate_next_index`). 전체화면 가사 `[배경]` 팝오버 안에 **`🔄 다음`** 버튼과 `후보 1/4 · NetEase` 같은 후보 표시를 더해, 노래에 맞지 않는 팬 가사가 떴을 때 한 번 누르면 다음 후보로 바로 바뀌어요.
- **가사 싱크 조절 범위 ±60초**: `botui_lyrics_offset` 클램프를 ±15초에서 **±60초**로 넓혔어요(0.5초 간격 유지). 인트로가 긴 커버 · 뮤직비디오 가사도 맞출 수 있어요.
- **폴드 검색 버튼 겹침 수정 (21862.jpg 픽스)**: 폴드에서 `.topbar` 가 `.main-col`(flex)의 자식이라 기본 규칙의 `z-index: 25` 로 겹침 문맥을 만들었고, 그 안의 `.topbar .search-shell`(`z-index: 45`)이 드로어(`40`) · 딤 배경(`30`) 뒤에 깔려 흐릿하고 눌리지 않았어요. 폴드 `.topbar` 에 **`z-index: auto`** 를 줘 겹침 문맥을 없앴고, `.search-shell` 에 `opacity: 1; pointer-events: auto;` 를 못박아 접힌 🔍 버튼과 펼친 드로어 검색창 모두 드로어 위에서 또렷하게 보이고 입력돼요.
- **전체화면 가사 배경 수정 (21865.mp4 픽스)**: `#lyrics-panel.lyrics-card.is-fullscreen` 에 남아 있던 폴드 `.content .card` 의 `backdrop-filter`(전체 화면 블러)를 **`none`** 으로 지워 앰비언트 레이어를 가리지 않게 했어요. `.ambient-lyrics-layer`(`z-index: 1`)가 현재 곡 썸네일 블롭을 받아 앰비언트 배경(`z-index: 70`) 위에 뜨고, `.ambient-scrim`(`z-index: 2`)의 `rgba(6, 8, 14, var(--lyrics-bg-dim))` 가 **진하기 0% = 맑은 앨범 색감 → 100% = 짙은 검은 베일**, **블러 0~100% = 선명 → 뭉갠 색감**을 그대로 보여 줘요. 프리블러 비트맵을 못 구워도 원본 썸네일로 폴백하고, 절전에서 깨어나거나 진하기를 움직일 때 빈 배경이면 다시 깔아요.
- **가사 스크롤 끊김 수정 (21861.mp4 픽스)**: 가사 목록(`#lyrics-list`) · 일반 가사(`#lyrics-plain`)를 `touchstart · touchmove · wheel · pointerdown · scroll` 로 만지면 **2.6초 유예**(`userScrollUntil`)가 걸려 `lyricsTick` 의 자동 가운데 `scrollTo({ behavior: "smooth" })` 가 손가락 스크롤과 싸우지 않아요. 활성 줄 번호가 그대로면(`lastLyricIdx`) DOM·스타일 쓰기 0 으로 바로 돌아가고, 10초 넘게 같으면 격틱(500ms)으로 쉬어 가며 `document.hidden` · `data-idle="1"` 에서는 즉시 멈춰요.
- **브라우저 리소스 다이어트**: `transition: all` 0건 유지, `.lyrics-line` 전환에서 `background-color` · `font-size` 를 빼고 `contain: layout style` 을 줬어요. 스크롤 목록 `.lyrics-list` · `.lyrics-plain` · `.track-list` 에 `contain: layout paint; touch-action: pan-y; -webkit-overflow-scrolling: touch;` 를, `.lyrics-line` · `.track-row` · `.news-row` 에 레이아웃 격리를 넣었어요. 반복 행에 무거운 그림자·블러는 없고, 폴드 카드의 중첩 `backdrop-filter` 도 전체화면 가사에서 제거했어요. 앰비언트 `blob:` URL 회수(캐시 3개 LRU · 곡 전환 · beforeunload)는 그대로예요.
- **테스트 · 버전 16.4**: `tests/test_web_dashboard.py` 에 16.4 회귀 테스트 추가 — 혼합 한국어+영어 곡의 줄별 번역(`sl=en` 명시 · 한국어 줄 빈 `tr`), Gemini · OpenAI · DeepL(`:fx` 무료 vs 프로 끝점) 우선순위와 캐시 분리, LLM JSON 배열/번호 목록 파싱과 불일치 폴백, `alt=N` 후보 순환, 폴드 `.topbar` 겹침 문맥 검사, 전체화면 가사 배경 CSS/QuickJS 검사, 스크롤 유예·틱 스킵. `VERSION` · `bot.py`(`𝟏𝟔.𝟒`) · README · `.env.example` · CHANGELOG.json · 대시보드 미니앱 메타 갱신.

### 🔍🎚️ Bot UI 16.4 — 폴드 검색 버튼·검색창 복구 · 가사 싱크 조절 · 전체화면 가사 배경 바로 조절

- **폴드 검색 버튼 · 검색창 복구 (`@media (min-width: 641px) and (max-width: 1024px)` 전용)**: 16.0 에서 펼친 드로어(`.sidebar` `z-index: 40`)와 딤 배경(`.fold-rail-backdrop` `z-index: 30`)이 검색 위젯(`.topbar .search-shell`, `z-index: 28`)보다 위로 올라가 64px 레일의 `#fold-rail-search` 원형 🔍 버튼과 펼침 드로어의 `🔍 노래 · 아티스트 검색` 알약이 가려져 사라져 보였어요. 이제 폴드 블록 안에서 `.topbar .search-shell` 을 `z-index: 45` 로 올려 드로어 · 딤 배경 · 플레이어 바 위에 항상 보이게 했어요. 접힌 레일에서는 `justify-content: center` 로 44×44 버튼을 64px 기둥 한가운데(좌우 10px)에 고정하고, 아래로 스크롤해 플레이어 바가 내려가면(`html.fold-player-hidden`) 버튼도 `translate3d(0, var(--player-h, 72px), 0)` 으로 함께 내려와요.
- **가사 싱크 조절 (− · 0.0s · +)**: 커버 · MV · 다른 인트로의 영상은 원곡 싱크 가사와 ±1~4초 어긋날 수 있어요. 인라인 가사 헤더(`.lyrics-head`), 전체화면 가사 헤더(`#lyrics-fs-head`), 전체화면 배경 팝오버 세 곳 모두에 같은 `.lyrics-offset-ctl` (`data-lyrics-offset="-1|0|1"`) 버튼을 두고 **0.5초씩 ±15초** 안에서 조절해요. 가운데 `0.0s` 표시를 누르면 바로 초기화돼요.
- **곡별 싱크 기억**: `localStorage` `botui_lyrics_offset` 에 정규화한 제목 · 아티스트(또는 영상 ID)를 키로 한 JSON 맵으로 저장하고 최대 80곡까지 기억해요. 활성 줄 선택은 `elapsed + offset`, 가사 줄 클릭 탐색은 `target = Math.max(0, line.time - offset)` 으로 보정해 강조와 이동이 같은 기준을 써요.
- **전체화면 [배경] 팝오버**: 전체화면 가사 헤더에 `[배경]` 버튼(`#lyrics-fs-bg-btn`)을 더하면 플로팅 유리 팝오버(`#lyrics-bg-pop`)가 열려 **가사 배경 블러**(`#lyrics-fs-blur-slider`) · **가사 배경 진하기**(`#lyrics-fs-dim-slider`) · **싱크 조절** 을 그 자리에서 바꿀 수 있어요. 설정 모달의 `#lyrics-blur-slider` · `#lyrics-dim-slider` 와 `localStorage`(`botui_lyrics_blur` · `botui_lyrics_dim`) · CSS 변수(`--lyrics-bg-blur` · `--lyrics-bg-dim`)를 실시간으로 공유하고, 바깥을 누르거나 `Esc` 로 깔끔하게 닫혀요.
- **가사 후보 길이 근접 순위 (NetEase · QQ · LRCLIB)**: 재생 곡의 `duration`과 가사 후보의 길이 차이를 단계로 나눠 고르게 했어요 — **±2.5초 · ±6초 이내 최우선**, ±15초 그다음, ±25초, **25초 초과는 다른 가까운 후보가 없을 때만 쓰는 마지막 수단**으로 크게 감점해요. 후보 길이를 결과(`duration`)에 담아 `_lookup_lyrics_candidates()` 가 ±6초 이내 싱크를 찾으면 바로 멈추고, 그보다 먼 후보는 다른 후보 · 다른 소스까지 훑어 가장 가까운 것을 골라요(예: 재생 259초일 때 210초 다른 버전보다 257초 싱크 후보가 이겨요).

### 🌐 Bot UI 16.0 — 가사 한국어 번역 · 가사 전용 배경 블러/진하기 · 고정 앰비언트(그래픽 99% 해결) · 탭 숨김 즉시 절전 · 72시간 막대 픽스 · 설정 창 스크롤 · 폴드 하단 빈 띠 픽스

- **가사 한국어 번역 (일본어 · 영어 가사)**: `GET /api/lyrics?translate=1` 또는 `GET /api/lyrics/translate` 가 무료 · API 키 없는 Google Translate(`translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=ko&dt=t`)로 줄을 줄바꿈으로 묶어 **1~2번의 요청**으로 한국어 뜻을 붙이고, 실패하면 MyMemory 폴백 · 실패해도 예외 없이 `translated: False`. 가나(히라가나·가타카나)가 2자 이상이면 일본어, 한자가 많고 한글이 없으면 중국어, 영문 단어 3개 이상이면 영어로 감지하고 **한국어 가사는 감지 단계에서 바로 건너뛰어(`translation_skipped: "korean"`) 외부 요청 0회**. 결과는 `(원문 해시, ko)` LRU 캐시(80개 · 24시간)로 다시 틀면 0ms. 각 줄에 `tr`(일반 가사는 `plain_tr`)을 붙여요.
- **가사 화면 번역 줄 · [번역] 토글**: 인라인 가사 헤더(`#lyrics-tr-toggle-btn`)와 전체화면 헤더(`#lyrics-tr-toggle-fs-btn`)에 `[번역]` 토글 버튼(`localStorage` `botui_lyrics_translate`, 기본 켜짐 · `html[data-lyrics-tr="0"]`이면 `.lyric-tr` 숨김). 원문 `.lyric-text` 아래에 `.lyric-tr` 번역 줄이 부드럽게 붙고 활성 줄 강조 · 클릭 탐색(seek)도 그대로예요.
- **가사 전용 배경 블러 · 진하기 (대시보드와 완전 별개)**: `⚙️ 설정 › 가사 스타일` 에 `가사 배경 블러`(0~100%, 기본 52%, `botui_lyrics_blur` → `--lyrics-bg-blur`) · `가사 배경 진하기`(0~100%, 기본 55%, `botui_lyrics_dim` → `--lyrics-bg-dim`) 추가. 뮤직 대시보드의 `블러 강도`·`배경 진하기`(`--ambient-blur` · `--ambient-opacity`)와 따로 움직이고, `기본값` 버튼이 함께 되돌려요. 블러를 바꾸면 현재 곡의 240×135 전체화면 프리블러(`renderLyricsFsBitmap`)를 새 반지름으로 다시 구워요.
- **배경 드리프트 제거 + 그래픽 99% 해결**: `.ambient-bg` · `.ambient-layer` · `.ambient-lyrics-layer` 를 `position: fixed; inset: 0; transform: none; animation: none;` 으로 고정 — 움직이는 `@keyframes` 나 스크롤 연동 `transform` 없이 곡이 바뀔 때만 `opacity` 0.9초 크로스페이드. 정적 카드·레이어의 상시 `will-change` 없음(움직이는 드로어 · 드래그 알약 · 플레이어 바에만), 닫힌 모달·숨김 패널은 `backdrop-filter: none` · `display: none` 유지.
- **다른 탭/최소화 즉시 깊은 절전 + 배경 숨김**: `visibilitychange` 에서 `document.hidden` 이면 0ms 지연으로 `sleepHiddenTab()` → `html[data-idle="1"]` · 폴링/진행률/가동시간/가사 타이머 정지(`pauseIdleTimers`) · `html[data-idle="1"] .ambient-bg { display: none !important; }` 와 `.ambient-layer/.ambient-lyrics-layer/.ambient-scrim { visibility: hidden !important; opacity: 0 !important; animation: none !important; }` 로 백그라운드 GPU 0%. 돌아오면 즉시 `data-idle` 해제 · 배경 복구 · 상태 1회 동기화(`pagehide`/`pageshow` 도 처리).
- **72시간 상태 막대 3종 픽스**: ① 폴드 가로 스와이프 제외 목록(`FOLD_RAIL_SWIPE_IGNORE`)에 `.uptime-bars` · `.uptime-bar` · `.uptime-chart` · `.status-bars`(+`#uptime-bars` · `.st-bars` · `.st-bar`) 추가 — 막대 위 좌우 드래그로 드로어가 열리지 않음. ② 폴드 `.sidebar` `z-index: 40`(펼친 드로어도 40) · `.fold-rail-backdrop` `z-index: 30` + 열린 드로어 표면 알파 보강(`calc(var(--glass-alpha, 0.58) + 0.18)`)으로 흰 막대·카드가 드로어 위/사이로 비치지 않음. ③ 모바일(`≤640px`) `.st-bars` `overflow-x: auto; -webkit-overflow-scrolling: touch; gap: 3px; padding-bottom: 4px;` + `.st-bar { min-width: 6px; flex: 0 0 6px; }`, 렌더 후 `scrollLeft = scrollWidth` 로 가장 최근(`현재`)이 바로 보임.
- **`#settings-modal` 정리**: `.settings-modal.settings-card` `max-height: min(88dvh, 760px); overflow-y: auto; -webkit-overflow-scrolling: touch; overscroll-behavior: contain; padding: 18px 18px 26px` 로 `로그아웃` 버튼까지 항상 스크롤로 닿음. 표면은 `--settings-modal-bg`(유리 투명도에서 유리 알파 + 대비 베일 합성) · 유리 블러(`var(--glass-blur)`)를 따라감.
- **폴드 하단 빈 띠 픽스**: 플레이어 바가 내려가 숨은 뒤 그 자리가 비어 보이던 문제 — `.main-col` 의 `padding-bottom: calc(var(--player-h)+48px)` 잘라내기를 없애고(`padding-bottom: 0`) 내용은 화면 끝까지 스크롤되며, 아래 여백은 `.content { padding: 10px 16px calc(var(--player-h, 72px) + 28px); }` 가 맡아요. `html.fold-player-hidden .sidebar { bottom: 0; }` · `.fold-rail-backdrop { bottom: 0; }` 로 64px 레일과 딤 배경도 화면 아래 끝까지 이어져요.

### 📱 Bot UI 15.5 — 스크롤 따라 내려가는 폴드 플레이어 바 · 100% 음량 표시 · 레일 세로 드래그 스크럽 · 중첩 유리 블러 제거

- **폴드 하단 플레이어 바 스크롤 자동 숨김 (`@media (min-width: 641px) and (max-width: 1024px)` 전용 — PC ≥1025px / 휴대폰 ≤640px 불변)**: `.content` (또는 가사 · 대기열 안쪽 스크롤)을 아래로(`delta > 10` · `scrollTop > 40`) 내리면 `html.fold-player-hidden` 을 붙여 `.player-bar` 가 `transform: translate3d(0, 115%, 0)` + `opacity: 0` 으로 260ms `cubic-bezier(0.22, 1, 0.36, 1)` 동안 화면 아래로 미끄러져 숨어요(레이아웃 재배치 0 · `will-change: transform`). 위로(`delta < -6`) · 맨 위(`scrollTop < 24`) · 탭 전환 · 드로어 열림이면 즉시 다시 올라오고, 바닥 `🔍` 아이콘(`.fold-rail-search`)도 `translate3d(0, var(--player-h, 72px), 0)` 으로 같은 속도로 내려와 빈 자리가 어색하지 않아요. `html[data-perf="lite"]` 에서는 즉시 스냅.
- **`100%` 음량 표시 잘림 수정**: 폴드 `.player-bar` 오른쪽 여백을 `16px` 로 넓히고, 음량 슬라이더를 `56px` (`min-width: 0; flex: 0 1 56px`)로 줄이며, `.pb-vol` · `#volume-readout` 에 `white-space: nowrap; flex: 0 0 auto; min-width: 34px; flex-shrink: 0` 을 줘서 오른쪽 끝에서 `100%` 가 잘리지 않아요.
- **폴드 접힌 64px 레일 세로 드래그 스크럽**: `.sidebar .nav` 위에서 세로로 끌면(`|dy| > 8px && |dy| > |dx|`) `#nav-glass-pill` 이 손가락을 따라 `translate3d(0, y, 0)` 으로 미끄러지고, 손가락 아래 아이콘에 `.is-scrub-hover` 미리보기 강조가 붙어요. 손을 떼면 그 아이콘 탭(가사 아이콘이면 가사 전체화면)으로 깔끔하게 스냅하고 뒤따르는 click 은 억제해요. 접힌 상태에서만 `html[data-fold-rail="collapsed"] .sidebar .nav { touch-action: none; }` 으로 잠그고, 펼침 `open` 에서는 기존처럼 `touch-action: pan-y` 로 드로어가 스크롤돼요. 가로 손짓(`|dx| > |dy| * 1.4`)은 양보해 오른쪽 스와이프 드로어 열기와 충돌하지 않아요.
- **중첩 유리 블러 제거 (끊김 픽스)**: 바깥 `.sidebar` 의 `blur(14px)` 안에 또 `backdrop-filter: blur(10px) saturate(1.5)` 를 걸던 `.sidebar .nav-glass-pill` 에서 블러를 빼고, 스펙큘러 테두리 · 위쪽 안쪽 하이라이트 · 글래스 그라데이션만으로 반짝임을 유지해요. `will-change: transform` + `backface-visibility: hidden` 으로 `translate3d` 만 사용해 캡슐이 120fps 로 미끄러져요.
- **가사 검색 제목 후보 확장**: `(4K) 신의 뜻대로 ( 神のまにまに | れるりり) / 텐코 시부키 x ...` 같은 커버 제목에서 괄호 속 원곡 · 작곡가 쌍(`|`, `-`, `/`)과 괄호 속 원곡명, `/` · `(` 앞 메인 제목을 우선순위 후보로 꺼내 `build_lyrics_query_candidates()` 가 만들어요. LRCLIB → NetEase → QQ 를 소스별로 후보 전체에 훑어 첫 싱크 LRC 에서 멈추고, 전체 시도는 9초 예산 안으로 제한해요.
- **테스트**: `tests/test_web_dashboard.py` 에 15.5 회귀 테스트 추가 — 플레이어 바 GPU `translate3d` 숨김 · lite 즉시 스냅 · `100%` 여백/줄바꿈 방지 CSS · QuickJS 스크롤 숨김/복귀(아래 · 위 · 맨 위 · 탭 전환 · 드로어) · 레일 세로 드래그 스크럽 · 중첩 블러 제거 · `(神のまにまに, れるりり)` 후보 추출 · 후보 순차 조회.
- **버전 15.5**: `VERSION` · `bot.py` (`DEFAULT_BOT_UI_VERSION="15.5"` · `𝟏𝟓.𝟓`) · README · `.env.example` · `CHANGELOG.json` · 대시보드 미니앱 메타 갱신.

### 📱 Bot UI 15.4 — 폴드 레일 상시 유지 클립 드로어 · 활성 글래스 캡슐 복원 · 새 업데이트 v버전 표시

- **드로어 닫힘 '팍 사라짐' 픽스 (`@media (min-width: 641px) and (max-width: 1024px)` 전용 — PC ≥1025px / 휴대폰 ≤640px 불변)**: 15.3 은 닫힐 때 `aside.sidebar` 를 통째로 `transform: translate3d(-108%, 0, 0); opacity: 0` 으로 화면 밖까지 밀어내 280ms 동안 64px 아이콘이 통째로 사라지고 빈칸이 생긴 뒤 레일이 툭 튀어나왔어요. 이제 레일과 드로어는 **하나의 같은 레이아웃**을 공유해요 — 왼쪽 64px 기둥에 ☰ · 뮤직 · 가사 · 소식 · 상태 · 관리 아이콘(무채색 원형 40px)이 늘 제자리에 있고, 펼침 라벨(브랜드 · 메뉴 글씨 · 프로필 · 설정 · 서버 · 안내)은 그 오른쪽에 놓여요. 접힘은 `clip-path: inset(0 calc(100% - 64px) 0 0 round 0px 18px 18px 0)` · 펼침은 `clip-path: inset(0 0 0 0 round 22px)` 로 오른쪽 끝만 260ms `cubic-bezier(0.22, 1, 0.36, 1)` 동안 잘라 내고, 라벨 층은 `opacity` 1↔0 으로 함께 페이드해요. `transform: translate3d(10px, 0, 0)` ↔ `translate3d(0, 0, 0)` 로 드로어만 10px 떠오르고, 레이아웃 재배치(reflow)는 없어요. ☰ · 5개 아이콘 · 🔍 가 어느 프레임에도 그대로 보이고, 닫히는 260ms 동안 검색 알약(`.topbar .search-shell`)도 레일 폭까지 함께 줄어든 뒤 🔍 원형 버튼으로 바뀌어요. `.fold-rail-closing` · `@keyframes foldDrawerIn` 은 제거했어요.
- **펼침 드로어 구성**: 64px 기둥(☰ → 메뉴 5개 → 프로필 · 설정 · 동기화 카드 → 접속 서버 → 💡 안내), 브랜드(아바타 + 봇 이름 + 버전 배지 + Web Controller)는 ☰ 오른쪽 위. 빨간 알림 점(소식 · 관리 페이지)은 아이콘 모서리에 남고, 접힘에서는 `overflow-y: hidden` 으로 레일이 스크롤되지 않아요.
- **폴드 Liquid Glass 활성 캡슐 복원**: 15.2 에서 `.sidebar .nav-glass-pill { display: none; }` 로 숨겼던 `#nav-glass-pill` 을 폴드에도 켰어요 — 스펙큘러 테두리(`1px solid rgba(255,255,255,0.28)`) + 위쪽 안쪽 하이라이트(`inset 0 1px 0 rgba(255,255,255,0.55)`) + 글래스 그라데이션 + `backdrop-filter: blur(10px) saturate(1.5)`. `positionNavGlassPill()` 이 펼침 드로어에서는 탭 행 전체를 덮는 `border-radius: 999px` 알약, 접힌 레일에서는 활성 아이콘을 감싸는 **44×44 원형 캡슐**로 옮겨 다녀요 (`width` · `height` · `transform` 260ms). 평평한 회색 활성 배경은 제거했고 `html[data-perf="lite"]` 에서는 그라데이션 · 블러 · 그림자 없이 불투명 단색으로 즉시 스냅해요.
- **파란 사각 터치 플래시 제거**: `.nav button, .nav-btn, #fold-rail-toggle, #fold-rail-search, .fold-rail-backdrop { -webkit-tap-highlight-color: transparent; }` 를 전역에 추가하고 폴드 버튼 규칙에도 넣었어요.
- **`● 새 업데이트 있음 · v15.4` — 해시 대신 버전 표시**: `check_update_available()` 이 새 `origin/main` 커밋의 `VERSION` 을 읽어(`git show <sha>:VERSION` → 로컬에 없으면 GitHub raw URL, 정확한 커밋 SHA 고정) `remote_version` · `remote_commit` 을 함께 돌려주고, `/api/status` 관리자 응답에도 붙여요(공개 응답에는 없음). 관리 페이지 '새 업데이트 있음' 알약은 `● 새 업데이트 있음 · v15.4` 로 표시하고, 버전을 못 읽을 때만 짧은 커밋 해시로 폴백해요. `latest_commit_short` 는 그대로 유지해요.
- **소식 탭 글 정리**: 코드 조각 대신 평문 한국어만 — `CHANGELOG.json` 의 최근 항목(15.4~13.5)을 짧고 읽기 쉬운 문장으로 다시 썼어요(별표 · 백틱 · CSS 조각 · 함수 이름 없음). 서버 `sanitize_changelog_text()` 가 마크다운 장식을 한 번 더 걷어 내고, 대시보드 소식 상세는 `innerHTML` 없이 DOM 노드로만 만들어 혹시 남은 `**굵게**` · `` `코드` `` 도 안전하게 굵은 글씨 · 작은 코드 배지로 보여 줘요(XSS 0).
- **업데이트 뒤 디스코드 새 버전 안내**: `?업데이트` · 웹 `업데이트` 로 재시작했을 때 `VERSION` 이 마지막 안내 버전(`.bot_status.json` 의 `announced_version`)과 다르면 `Bot UI v15.4 업데이트 안내` 임베드를 소식 알림 채널에 한 번 올려요(요약 + 정리된 불릿, 알림 채널이 없으면 조용히 건너뜀, 같은 버전은 두 번 올리지 않음).
- **유지되는 것**: 폴드 Liquid Glass(`--glass-alpha` · `--glass-blur-px` · `saturate(1.45)`), 딤 배경(`opacity 240ms`)과 딤 위 세로 스크롤 포워딩, 스와이프 열기/닫기(52px · 기울기 1.4), Esc 닫기, `localStorage` `botui_fold_rail` 기억, 저사양(`html[data-perf="lite"]`) 즉시 스냅.
- **PC(≥1025px) · 휴대폰(≤640px) 불변**: 새 규칙은 모두 `@media (min-width: 641px) and (max-width: 1024px)` 블록 안에만 있어요.
- **테스트**: `tests/test_web_dashboard.py` 에 15.4 회귀 테스트 추가 — `clip-path` 접힘/펼침 · `translate3d(-108%` 부재 · 글래스 캡슐(44×44 ↔ 999px) · `-webkit-tap-highlight-color: transparent` · `v{remote_version}` 배지와 해시 폴백 · `_read_remote_version()` git → GitHub raw 폴백.
- **버전 15.4**: `VERSION` · `bot.py` (`DEFAULT_BOT_UI_VERSION="15.4"` · `𝟏𝟓.𝟒`) · README · `.env.example` · `CHANGELOG.json` · 대시보드 미니앱 메타 갱신.

### 📱 Bot UI 15.3 — 폴드 120fps GPU 드로어 · 리퀴드 글래스 복원 · 드로어 연 채 스크롤 픽스

- **드로어 애니메이션 픽스 (뚝뚝 끊김 제거)**: 오른쪽 판 `.main-col` 은 드로어 상태와 상관없이 항상 `margin-left: 64px` 고정이라 열고 닫을 때 레이아웃 재배치(reflow)가 없어요. 15.2 의 `width` · `top` · `left` · `bottom` · `padding` · `border-radius` · `margin-left` 전환을 전부 걷어내고, 펼침 드로어(`html[data-fold-rail="open"] .sidebar`)는 `@keyframes foldDrawerIn` 으로 `transform: translate3d(-108%, 0, 0) → translate3d(0, 0, 0)` · `opacity: 0 → 1` 만 280ms `cubic-bezier(0.22, 1, 0.36, 1)` 동안 GPU 합성으로 움직여요(`will-change: transform` 은 플로팅 드로어에만). 닫을 때도 `applyFoldRail()` 이 `.fold-rail-closing` 클래스를 280ms 붙여 `translate3d(-108%, 0, 0)` · `opacity: 0` 으로 왼쪽 밖으로 미끄러뜨린 뒤 64px 레일로 전환하고, 닫힘 슬라이드 중에는 `:not(.fold-rail-closing)` 로 접힘 자식 규칙을 건너뛰어 내용이 먼저 팝하지 않아요. 딤 배경(`#fold-rail-backdrop`)은 `transition: opacity 240ms ease` 로 opacity 만 바뀌고, `html[data-perf="lite"]` 는 즉시 스냅이에요.
- **리퀴드 글래스 복원**: 폴드 블록 안에 `--glass-alpha-base: 0.58`(다크) / `0.62`(라이트) · `--glass-alpha-scale: 1` · `--glass-alpha: calc(var(--glass-alpha-base) * var(--glass-alpha-scale))` · `--glass-blur-px: 14px` 토큰을 두고 카드 · 뉴스 · 상태 · 관리 통계 · 레일/드로어 · 검색 알약 · 검색 아이콘에 `background: rgba(24, 26, 32, var(--glass-alpha, 0.58))` (라이트 `rgba(255,255,255,var(--glass-alpha, 0.62))`) · `border: 1px solid rgba(255,255,255,0.14)` (라이트 `rgba(255,255,255,0.72)`) · `box-shadow: … inset 0 1px 0 rgba(255,255,255,0.22)` (라이트 `0.9`) · `-webkit-backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45)` + `backdrop-filter: blur(var(--glass-blur-px, 14px)) saturate(1.45)` 를 입혔어요. 설정의 **유리 투명도** 슬라이더는 `applyGlassOpacity()` 가 `--glass-alpha-scale`(`유리 투명도 / 72`)을 갱신해 폴드 표면 알파도 조절하고, **유리 블러** 슬라이더의 `--glass-blur-px` 와도 동기화돼요. `html[data-perf="lite"]` 는 `backdrop-filter: none !important` · 그림자 0 · 불투명 단색. 15.2 의 무채색 원형 라인 SVG 아이콘은 그대로예요.
- **드로어 연 채 스크롤 픽스**: 펼침 드로어 `aside.sidebar` 에 `overflow-y: auto; overflow-x: hidden; -webkit-overflow-scrolling: touch; overscroll-behavior: contain; touch-action: pan-y;` 를 주고 내부 `.nav` 이중 스크롤을 풀었어요. 딤 배경(`#fold-rail-backdrop`, `touch-action: none; overscroll-behavior: contain`) 위에서 세로로 쓸면 `foldPaneScrollerAt()` 이 `document.elementsFromPoint()` 로 아래의 스크롤 컨테이너(`.content` · `.lyrics-list` · `.track-list`)를 찾아 `touchmove` 델타를 `scrollTop` 에 전달하고 `preventDefault()` 로 브라우저 팬과 경쟁하지 않아요. 배경을 톡 누르면 그대로 닫혀요. `.main-col` · `.content` 에도 `touch-action: pan-y` 를 더했어요.
- **PC(≥1025px) · 휴대폰(≤640px) 불변**: 새 규칙은 전부 `@media (min-width: 641px) and (max-width: 1024px)` 블록 안에만 있어요.

### 📱 Bot UI 15.2 — 삼성 Members 폴드 접이식 레일 · 스와이프 드로어 · 무채색 미니멀 아이콘 · 폴드 블러 픽스 · 설정 글씨 확대

- **접이식 내비게이션 레일 (`@media (min-width: 641px) and (max-width: 1024px)` 전용 — PC ≥1025px / 휴대폰 ≤640px 불변)**: `html[data-fold-rail="collapsed"] { --side-w: 64px; }`(기본값) · `html[data-fold-rail="open"] { --side-w: min(300px, 38vw); }`. 오른쪽 `.main-col` 은 `margin-left: var(--side-w)` 로 부드럽게 넓어져 접힌 상태에서 화면의 약 93%를 차지해요.
- **접힘(64px 세로 아이콘 레일)**: 맨 위 `☰` 토글(`#fold-rail-toggle`) + 뮤직 · 가사 · 소식 · 상태 · 관리 5개 원형 아이콘 + 맨 아래 44px 🔍 검색 아이콘(`#fold-rail-search`, 누르면 드로어가 열리며 검색창으로 포커스). 텍스트 라벨 · 프로필 카드 · 서버 선택 · 기능 안내 · 설정은 숨기고, 라벨 글자는 `font-size: 0` 으로 접어 스크린리더에는 남겨요.
- **펼침(플로팅 드로어)**: `top/left: 10px` · `bottom: calc(var(--player-h) + 10px)` · `width: min(300px, 38vw)` · `border-radius: 22px` · `z-index: 40`(검색 위젯 `z-index: 45`)으로 화면 위에 떠오르고, 프로필 카드(seongbeen + 설정) · 서버 선택 · 알약 메뉴 · 맨 아래 `🔍 노래 · 아티스트 검색` 알약을 그대로 보여 줘요. 뒤에는 딤 배경(`#fold-rail-backdrop`)이 깔려 바깥을 누르면 닫혀요.
- **스와이프 제스처**: 오른쪽 판 · 레일의 빈 공간을 오른쪽으로(`dx > 52px`, `|dx| > |dy| × 1.4`) 쓸면 열리고, 어디든 왼쪽으로(`dx < -52px`) 쓸면 접혀요. `input` · `textarea` · `select` · `[role="slider"]` · `.pb-progress` 같은 슬라이더 · 입력 · 가로 조작 컨트롤 위에서 시작한 손짓은 무시하고, 여는 오른쪽 스와이프는 버튼 · 링크 · 가사 줄 · 목록 위에서는 동작하지 않아요.
- **상태 기억 · Esc**: 마지막 상태를 `localStorage` `botui_fold_rail` 에 저장하고(기본값 `collapsed`), 통합 Esc 핸들러가 열린 드로어를 가사 카드보다 먼저 닫아요. 화면 폭이 폴드를 벗어나면 `data-fold-rail` 속성을 제거해 PC · 휴대폰 레이아웃에 아무 영향도 주지 않아요.
- **무채색 미니멀 아이콘**: 무지개색 원형 배지(`#2f7cf6` · `#7c5cff` · `#34c759` · `#0ea5a4` · `#ff9500`)를 없애고 뉴트럴 원형 배경(`rgba(255,255,255,0.08)` 다크 / `rgba(0,0,0,0.06)` 라이트 · 활성 시 살짝 진하게) 위 `stroke-width: 1.8` 무채색 라인 SVG(`#f2f4f8` 다크 / `#1c1e24` 라이트)로 바꿨어요. 가사 탭의 🎤 이모지도 라인 마이크 SVG 로, 사이드바 `⚙️ 설정` 버튼도 무채색 라인 기어 SVG(`.side-settings-gear`)로 교체했고, 소식 · 관리 페이지의 빨간 알림 점(`#news-dot` · `#admin-update-dot`)은 접힌 레일에서도 버튼 모서리에 남아요.
- **폴드 유리 블러 픽스**: 폴드 블록의 불투명 덮어쓰기(`background: #ffffff` · `var(--surface-topbar-solid)`)를 걷어내고 카드 · 뉴스 · 상태 페이지 · 플로팅 드로어 · 검색 알약 · 검색 결과에 `-webkit-backdrop-filter: blur(var(--glass-blur-px, 12px))` 와 `backdrop-filter: blur(var(--glass-blur-px, 12px))` 를 함께 걸어요(Samsung Internet · Android WebView 호환). `--glass-blur-px` 는 설정의 유리 블러 슬라이더와 동기화되고 0px 이면 꺼지며, `html[data-perf="lite"]` 는 즉시 스냅 · 블러 · 그림자 · 그라데이션 0 · 불투명 단색이에요.
- **설정 창 글씨 확대**: `#settings-modal` 제목(`⚙️ 설정`) 19px 굵게 · 섹션 제목(테마 · 배경 효과 · 가사 스타일 · 재생 전환 · 애니메이션 느낌 · 성능 · 계정) 14px 고대비 · 조작부 라벨 · 값 · 세그먼트 버튼(다크/라이트/시스템 · 600~900 두께 · 차분한/컴포트/활발한 · 저사양 그래픽 모드 · 기본값 · 로그아웃) 13~14px · 도움말 12.5px(`line-height: 1.45`).

### 📱 Bot UI 15.1 — 갤럭시 Z 폴드 One UI 38:62 레이아웃 · 전체화면 가사 전용 프리블러 · 가사 클릭 탐색 · 크로스페이드 딜레이 픽스

- **삼성 One UI풍 폴드 레이아웃 (`@media (min-width: 641px) and (max-width: 1024px)` 전용 — PC ≥1025px / 휴대폰 ≤640px 불변)**: `:root { --side-w: max(240px, 38%); }` 로 왼쪽 38% 내비게이션 판 + 오른쪽 62% 콘텐츠 판을 나눠요. 왼쪽 판에는 편안한 프로필 카드(`seoungbeen` + `⚙️ 설정`) · 서버 선택 · 둥근 알약 내비게이션 행(뮤직 대시보드 · 가사 · 소식 · 상태 · 관리 페이지 순서, 탭별 색 원형 28px 아이콘 배지: 파랑 · 보라 · 초록 · 청록 · 주황, 활성 알약 하이라이트, 탭 설명 숨김으로 여유) · 맨 아래 왼손 엄지 자리에 떠 있는 **🔍 검색 알약(42px)** 이 있어요. 검색 결과는 왼쪽 내비게이션을 가리지 않고 오른쪽 62% 판 위에 둥근 카드로 열리고, 폴드에서는 검색 안내문이 `노래 · 아티스트 검색` 으로 짧아져요.
- **오른쪽 62% 콘텐츠 판**: 균형 잡힌 카드 패딩(`14px 16px`) · `border-radius: 22px` · `gap: 14px` 로 NOW PLAYING · 대기열 · 가사(또는 활성 탭)가 정사각형 화면에 딱 맞게 들어가요. `html[data-lyrics="1"]` 인 폴드 뮤직 탭에서는 `NOW PLAYING → 대기열(max 30%) → 가사(flex: 1)` 로 한 화면에 고정해 페이지를 내리지 않아도 활성 가사가 늘 제자리에 보여요. 상단 바는 음성 채널 선택·`채널 입장` 만 남긴 투명 한 줄, 하단 플레이어 바는 컴팩트 3열 그대로예요.
- **바깥 앱 셸 고정 (데스크톱 · 폴드)**: `@media (min-width: 641px)` 에서 `html, body, .app, .main-col` 을 `100dvh` 로 잠그고 오른쪽 `.content` 만 `overflow-y: auto; overscroll-behavior: contain` 으로 독립 스크롤해요 — 왼쪽 사이드바(계정 · `⚙️ 설정`)가 페이지와 함께 흔들리지 않아요.
- **전체화면 가사 전용 프리블러 배경**: 위 15.0 가사 절의 "전체화면 전용 초강력 프리블러 배경" 참고 — 블러 강도 0% 여도 가사 영상에 박힌 글씨가 비치지 않아요.
- **가사 줄 하나만 활성 · 클릭 즉시 반영 · 빠른 탐색**: 누른 줄을 상태 폴링 없이 즉시 `.is-active` 로 표시하고, 모든 줄을 지운 뒤 한 줄만 켜 두 줄이 동시에 강조되는 버그를 없앴어요. 왼쪽 세로 흰 막대(`box-shadow: inset`)를 없애고 은은한 둥근 배경 알약 + `transform-origin: left center` + `padding: 8px 16px` 로 첫 글자(`원`)가 잘리지 않아요. 인라인 리스트의 위·아래 여백은 `18px 40px` 로 줄여 0:00 인트로 구간에도 빈 검정 공간 없이 첫 가사가 바로 보여요(큰 중앙 정렬 스페이서 `max(120px, 38%)` 는 전체화면 전용). 서버 `seek_current` 는 `-ss` 를 항상 `-i` 앞(입력 탐색)에 두고, 캐시된 직통 URL 이 있으면 재해석 없이 그것으로 탐색하며 이전 ffmpeg 정리는 백그라운드로 돌려 첫 소리까지의 지연을 줄였어요(`[seek] … input_seek=on total_ms=…` 로그).
- **사이드바 순서**: `뮤직 대시보드 → 🎤 가사 → 소식 → 상태 → 관리 페이지` — `#nav-glass-pill` 도 이 순서를 그대로 따라 미끄러져요.
- **크로스페이드 딜레이 픽스**: 리드 타임을 `max(crossfade + 6, 10)`초 전으로 늘려 전환이 늦어지던 문제를 고쳤어요(기본 3초 페이드 유지 · 프리페치 타이밍 로그 추가).

### 🎤 실시간 싱크 가사 (LRCLIB → NetEase → QQ · 무료 · API 키 없음) · 전체화면 · 가사 스타일 (Bot UI 15.0)

- **한국 신곡 멀티소스 폴백 (무료 · API 키 없음)**: `fetch_lyrics(title, artist, duration)` 가 **LRCLIB** → **NetEase Cloud Music**(`/api/cloudsearch/pc` + `/api/song/lyric`) → **QQ Music**(`c.y.qq.com` 검색 + base64 LRC) 순서로 시도해요. 각 단계 4초 타임아웃 · 실패는 조용히 다음 소스로 넘어가고 `/api/status`·재생을 막지 않아요. 응답 `source` 는 실제로 찾은 `"lrclib"` · `"netease"` · `"qq"` — 실기기에서 `이찬혁 - 멸종위기사랑 (가사 \I Lyrics)` 이 NetEase 에서 64줄 싱크 가사로 잡혀요.
- **엄격한 곡 매칭**: NetEase 가 한국어 곡명 대신 영문 곡명만 줘도(`멸종위기사랑` → `Endangered Love`) 아티스트(한국어 `tns` 포함)와 ±2.5초 길이가 맞을 때만 같은 곡으로 인정해요. QQ 는 `아이유 ↔ IU` 표기 차이를 길이로 보완하고, 반주·가라오케·MR·다른 아티스트 커버·길이가 15초 넘게 다른 곡은 거절해요. 작사·작곡·세션 크레딧 줄은 걷어내요.
- **유튜브 제목 청소**: `(가사 \I Lyrics)` · `(가사 | Lyrics)` · `(가사/Lyrics)` · `[가사/번역]` · `(Official Video)` · `[MV]` · `[M/V]` · `[4K]` · `(Live)` · `(feat. …)` · `ft.` 처럼 괄호 안에 가사·Lyrics·MV·Official 같은 낱말이 있으면 구분자와 상관없이 지우고, 앞뒤 장식 이모지(🎵 🔥 ★)와 `Official MV : …` 같은 `:` 앞 홍보 문구도 걷어내요.
- **대기열 아래 상시 가사 카드**: 가사 패널(`#lyrics-panel`)은 `NOW PLAYING → 📜 대기열(#queue-card) → 🎤 가사` 순서로 **대기열 바로 아래**에 있어요. PC(≥1025px)·갤럭시 Z 폴드 펼침(641~1024px)에서는 곡이 재생 중이면 **기본으로 펼쳐져** 있고 `NOW PLAYING` 의 `🎤 가사` 토글·헤더 `닫기`로 접고 펼 수 있어요. 휴대폰(≤640px)은 `🎤 가사` 버튼으로 여는 **바텀 시트** 그대로예요.
- **정확한 실시간 싱크**: `currentProgressSeconds()` 가 상태 폴링(1.5초) 사이도 `performance.now()` 경과로 부드럽게 보간하고, 250ms `lyricsTick()` 이 활성 줄을 따라가요. 일시정지↔재생 전환 때 기준점을 다시 잡아 시간이 튀지 않아요. **활성 줄이 바뀔 때만** DOM·스크롤을 만지고(같으면 0%), 활성 줄은 `scrollTo({ top, behavior: lite ? "auto" : "smooth" })` 로 스크롤 컨테이너 안에서 **정확히 가운데**에 옵니다(인라인은 `padding-block: 18px 40px` · 화면을 채우는 전체화면 `.is-fullscreen` 에서만 `padding-block: max(120px, 38%)` 스페이서로 첫 줄·마지막 줄까지 중앙 정렬, `scrollIntoView` 미사용). 사용자가 4초 안에 직접 스크롤하면 잠시 멈춰요.
- **진한 활성/흐린 비활성 · 활성 줄은 항상 하나 (Bot UI 15.1)**: 비활성 줄은 `opacity: 0.36; font-weight: 500`, 활성 줄은 `opacity: 1` + 밝은 색(`--lyric-active-color`, 기본 다크 `#ffffff` / 라이트 `#0f172a`) + 굵기(`--lyric-active-weight`, 기본 800) + 은은한 둥근 배경 알약(`border-radius: 10px`, 왼쪽 세로 막대 없음) + `scale(1.03)` 으로 Apple Music처럼 또렷하게 구분돼요. `transform-origin: left center`(인라인) / `center center`(전체화면) + `padding: 8px 16px` · `overflow-x: hidden` 으로 첫 글자가 잘리지 않아요. `clearActiveLyricLines()` · `setActiveLyricLine(idx)` 가 모든 줄에서 `.is-active` 를 지운 뒤 한 줄만 켜고, 가사 줄을 누르면 그 줄을 즉시 활성으로 표시한 채 바로 탐색(seek)해요.
- **⛶ 전체화면 가사**: `#lyrics-panel` 헤더의 **`⛶ 전체화면`**(`#lyrics-fullscreen-btn`) 또는 사이드바 **`🎤 가사`**(`#nav-lyrics-btn`, 하위 라벨 `싱크 가사 · 전체화면`)를 누르면 `#lyrics-panel.is-fullscreen` + `html[data-lyrics-fs="1"]` 로 **`inset: 0; width: 100vw; height: 100dvh; border-radius: 0`** 인 몰입형 화면이 열려요 — 같은 가사 DOM·클릭 seek 를 그대로 재사용해 중복 폴링·GPU 낭비가 없어요. 상단에 **곡 제목 · 아티스트**(`#lyrics-fs-title`, `clamp(18px, 2.2vw, 24px)` 굵기 700)와 `축소` 버튼(`#lyrics-fs-exit-btn`), `Esc` 로 닫으면 원래 탭·레이아웃으로 돌아와요. 다른 탭에서 사이드바로 열어도 활성 탭은 그대로 보존되고, 전체화면 중에는 슬라이딩 글래스 알약(`#nav-glass-pill`)이 사이드바 `🎤 가사` 위로 이동해요.
- **전체화면 전용 초강력 프리블러 배경 (Bot UI 15.1)**: 대시보드 **`블러 강도` 슬라이더와 완전히 별개**로, 전체화면 가사(`html[data-lyrics-fs="1"]`)에서만 `240×135` 오프스크린 캔버스에 `blur(52px)` 을 한 번 구워 `#ambient-lyrics`(`.ambient-lyrics-layer`)에 깔아요 — 가사 영상 썸네일에 박힌 글씨까지 색감만 남기고 뭉개 버리고, 일반 앰비언트 원본 레이어(`.ambient-layer`)는 숨겨요. 그 위에 깊은 스크림(다크 `rgba(6,8,14,0.62)` · 라이트 `rgba(242,246,252,0.72)`)을 얹어 싱크 가사가 선명하게 읽혀요. 곡이 바뀌거나 전체화면을 떠나거나 `beforeunload` 때 `URL.revokeObjectURL` 로 즉시 회수하고, `html[data-perf="lite"]` 에서는 캔버스·블러 없이 불투명 단색 배경 · 그림자/애니메이션 0이에요.
- **가사 스타일 설정**: `⚙️ 설정 → 가사 스타일` 에서 활성 줄 색(프리셋 `기본`·`화이트`·`스카이`·`민트`·`핑크`·`골드` + `<input type="color">` 직접 선택), 글씨 두께(`600 보통` · `700 굵게` · `800 진하게` · `900 아주 굵게`, 기본 800), 글씨 크기(80~140%, 기본 100%), `기본값` 리셋을 바꿀 수 있어요. `localStorage`(`botui_lyric_color` · `botui_lyric_weight` · `botui_lyric_size`)에만 저장하고 CSS 변수 `--lyric-active-color` · `--lyric-active-weight` · `--lyric-size-scale` 만 바꿔 서버 왕복·GPU 부담이 없어요. 설정 창은 PC(≥900px)에서 **2열 넓은 그리드**로 배치돼요.
- **일반 가사 · 없는 곡**: 싱크가 없는 곡은 일반 가사를 읽기 좋게 표시(배지 `일반 가사`), 못 찾으면 **`이 곡의 가사를 찾지 못했어요.`**, 통신 실패면 `가사를 불러오지 못했어요. 잠시 뒤 다시 시도해 주세요.` 를 조용히 보여 줘요.
- **캐시**: 메모리 LRU `LyricsCache` (최대 60곡 · 찾음 6시간 · 못 찾음 30분 부정 캐시). `clear_lyrics_cache()` · `lyrics_cache_size()` 제공.
- **저사양 모드(`html[data-perf="lite"]`)**: 가사 패널·전체화면 모두 box-shadow · transition · animation 이 없고, 스크롤도 즉시(부드러운 스크롤 없음) 움직여요.

### 🎧 삼성 뮤직풍 실시간 PCM 크로스페이드 · ?크로스페이드 · 대시보드 슬라이더 (Bot UI 14.4)

- **삼성 뮤직처럼 곡이 바뀔 때 다음 노래를 미리 겹쳐 부드럽게 전환**: 기본 **3초**, **0~10초** 사이에서 고를 수 있어요(0 = 끔 / 즉시 컷).
- **다음 곡 미리 준비**: 현재 곡 길이를 알 때 곡이 끝나기 **`max(크로스페이드 + 6, 10)`초 전**(Bot UI 15.1 — 기본 3초 페이드면 10초 전 · 10초 페이드면 16초 전)에 다음 곡 스트림을 백그라운드 태스크로 미리 해석(직통 스트림 → yt-dlp 파이프 폴백)·선버퍼링해 둬요 — 재생 중인 오디오 스레드를 절대 막지 않아요. Termux 에서 스트림 해석 + ffmpeg 기동 + 선버퍼링(4~6초)이 끝난 뒤 여유 있게 3초 페이드를 시작하도록 앞당겼어요. 다음 곡이 없고 반복도 꺼져 있으면 예약하지 않아요.
- **프리페치 타이밍 로그 (Bot UI 15.1)**: `크로스페이드 프리페치 시작 [prefetch_start] remaining_s=… lead_s=… fade_s=…` → `크로스페이드 프리페치 준비 완료 [prefetch_ready] resolve_ms=… prebuffer_ms=… total_ms=… remaining_s=… source=direct|pipe|local|ffmpeg` → `크로스페이드 시작 [fade_start]`(준비 여유 · resolve/prebuffer/total ms) 로그로 Termux 에서도 전환 시간을 바로 확인할 수 있어요. 페이드 시작 시각을 넘기면 `[fade_wait]` 경고를 한 번 남겨요.
- **실시간 PCM 믹싱**: 곡이 끝나기 **크로스페이드 초 전**부터 `CrossfadeAudioSource` 가 현재 곡(`1.0 → 0.0`)과 다음 곡(`0.0 → 1.0`)의 48kHz 스테레오 16-bit PCM 프레임을 선형으로 섞어요. `mix_crossfade_frames()` 는 표준 라이브러리 `array('h')` 만 써서 Python 3.13+ 에서 제거되는 `audioop` 에 의존하지 않고, int16 범위 `[-32768, 32767]` 로 클램프해요.
- **끊김 없는 인계**: 현재 곡이 끝나면 이미 페이드로 재생 중이던 다음 곡을 그대로 이어 가요 — 다음 곡의 첫 크로스페이드 구간이 **두 번 재생되지 않아요**. `NOW PLAYING` 임베드 · 웹 대시보드(WebSocket 포함) · 진행률(`current_started_at` 보정) · 대기열(한 곡/전체 반복 포함)도 한 번에 갱신돼요.
- **안전한 취소·복원**: 스킵 · 정지 · 나가기 · 탐색(seek) · 대기열 비우기/제거 때는 예약된 ffmpeg/yt-dlp 프로세스를 깨끗이 정리하고, 페이드 시작 때 대기열에서 꺼내 둔 다음 곡은 스킵·탐색에서는 맨 앞으로 되돌려요. 다음 곡 스트림이 먼저 끊기면 페이드를 접고 현재 곡을 그대로 재생해요.
- **설정 방법 3가지**:
  - 대시보드 **`⚙️ 설정 → 재생 전환 → 🎧 크로스페이드 (곡 간 전환)`** 슬라이더(`#crossfade-slider`, 0~10초, 0 = `끔` / 3 = `3초`) — 놓으면 `POST /api/action {action:"crossfade", seconds}` 로 저장되어 모든 청취자·기기에 바로 적용돼요.
  - Discord 명령 **`/크로스페이드 [0~10]`** (`?크로스페이드`, 별칭 `?crossfade`, `?페이드`) — 인자를 빼면 현재 설정 확인.
  - `.env` 의 `CROSSFADE_SECONDS`(선택) 또는 `.bot_status.json` 의 `crossfade_seconds`(대시보드·명령이 저장) — `?업데이트`·`?재시작` 뒤에도 유지돼요.

### 📱 갤럭시 Z 폴드 펼침 전용 UI · 🔁 반복 재생 0.3초 즉시 시작 (Bot UI 14.3)

- **PC·휴대폰 레이아웃은 100% 그대로**: 새 규칙은 전부 `@media (min-width: 641px) and (max-width: 1024px)` 블록 하나 안에만 들어 있어요. 데스크톱(≥1025px)과 휴대폰(≤640px)의 CSS는 한 줄도 바꾸지 않고, 정사각형에 가까운 폴드 펼침 화면에서만 전용 레이아웃이 적용돼요.
- **184px 슬림 폴드 사이드바**: `:root { --side-w: 184px; }` 로 메인 작업 영역에 숨 쉴 공간을 주고, 브랜드·탭 설명(`.nav-desc`)·기능 안내·계정 카드·`⚙️ 설정` 버튼을 폴드 높이에 맞게 컴팩트하게 다듬었어요. 탭 설명은 0.61rem 한 줄(`white-space: nowrap; overflow: hidden; text-overflow: ellipsis`)로 줄바꿈 없이 또렷하고, 사이드바는 하단 고정 플레이어 바(72px) 위에서 끝나 `설정` 버튼과 계정 카드가 항상 보여요.
- **깔끔한 한 줄 상단 바**: 검색창 placeholder `노래 제목, 아티스트 또는 YouTube URL 검색...` 이 잘리지 않도록 음성 채널 선택(`clamp(94px, 16vw, 146px)`)·`채널 입장` 버튼·검색 버튼을 슬림하게 맞추고, 검색창은 `flex: 1 1 260px`로 남는 폭을 모두 써요(아주 좁은 641~670px에서만 음성 컨트롤 줄이 깔끔하게 다음 줄로 내려가요). 상단 바 배경은 `var(--surface-topbar-solid)` 불투명 표면으로 바꿔 스크롤되는 내용이 비쳐 보이지 않아요.
- **하단 스크롤 여백 대폭 확대**: 폴드에서 `.main-col { padding-bottom: calc(var(--player-h, 72px) + 48px); }` + `.content { padding: 12px 14px 24px; }` 로 마지막 카드 아래 여유를 144px 확보해요. 관리 페이지의 `📢 소식 작성` `등록` 버튼, `⚙️ 봇 제어`, 소식 목록의 마지막 항목까지 고정 `.player-bar` 위로 전부 스크롤돼요.
- **관리 페이지 통계 2×2 그리드**: `.stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }` 로 배터리 · RAM · 저장공간 · 이전 꺼짐을 2×2로 배치해 `여유 169.4 GB` · `12/27 00:22:52 (1분 미만 동안 꺼짐)` 같은 값이 3줄로 찢어지지 않아요.
- **컴팩트 폴드 플레이어 바**: 3열 트랙(`minmax(0,1fr) minmax(250px,1.45fr) minmax(0,0.85fr)`)과 8px 간격, 27px 아이콘·31px 재생 버튼·64px 볼륨 슬라이더·작은 타임스탬프로 곡 제목 · 진행률 · 재생 버튼 · 볼륨이 좁은 폭에서도 빽빽하지 않게 들어가요.
- **탭 전환 시 스크롤 맨 위로 초기화**: `activateTab()` 이 탭을 바꿀 때마다 `window.scrollTo({ top: 0, left: 0, behavior: "auto" })` 와 `.main-col` · `.content` · `document.scrollingElement` 의 `scrollTop = 0` 으로 되돌려, 이전 탭에서 내려 둔 스크롤 때문에 새 탭 헤더가 상단 바 뒤에 파묻히는 문제를 없앴어요(모든 화면 폭에서 안전).
- **🔁 반복 재생 0.3초 즉시 시작 (보너스 버그픽스)**: 한 곡 반복(`RepeatMode.ONE`) · 전체 반복(`RepeatMode.ALL`)으로 곡을 다시 대기열에 넣기 전에 `finished.direct_attempted = False` · `finished.direct_retry_count = 0` · `finished.direct_failed_clients.clear()` 로 직통 스트림 재시도 상태를 초기화하고 `seek_seconds` 가 있으면 `0` 으로 되돌려요. 1회차에 남은 직통 실패 흔적 때문에 2회차부터 느린 `yt-dlp` 파이프(10~15초)로 떨어지던 문제가 사라져, 노래가 끝나면 `0.3s` 직통 스트림(`DirectStreamAudioSource`)으로 바로 다시 시작해요. 신선한 `stream_url` 은 그대로 두고 실제 403 이면 기존 재시도 로직이 새 URL 로 갱신해요.

### ✨ 사이드바 탭별 한 줄 설명 · 초투명 유리 가독성 · Intel Arc GPU 100% 완전 제거 (Bot UI 14.2)

- **사이드바 탭별 한 줄 설명**: 각 탭 라벨 바로 아래에 `검색 · 대기열 · 재생 제어`(뮤직 대시보드) · `업데이트 내역 · 공지`(소식) · `72시간 가동률 · 핑`(상태) · `배터리 · 재시작 · 권한`(관리 페이지) 를 `.nav-desc` 한 줄로 보여 줘요. 0.64rem 컴팩트 타이포로 Fold/PC 사이드바가 빽빽해지지 않고, 모바일(≤640px)에서는 `@media (max-width: 640px) { .nav-desc, .side-guide { display: none; } }` 로 숨어 하단 탭 바에는 전혀 나오지 않아요.
- **💡 이 대시보드에서 할 수 있는 것**: 사이드바 내비게이션 아래 `#side-guide-btn` 버튼을 누르면 `#side-guide-pop` 안내가 펼쳐져 뮤직 · 소식 · 상태 · 관리에서 무엇을 할 수 있는지 4줄로 보여 줘요. `aria-expanded` 동기화 · Escape 로 닫기.
- **초투명 유리 위에서도 또렷한 글씨 (`접속 서버` 라벨)**: 유리 투명도를 낮춰 배경 아트워크가 비쳐도 `.side-label` · `.nav-btn`/`.nav-item` · `.nav-desc` · `.brand-sub`/`.bot-sub` · `.side-account-sub` · `.sync` · `.side-foot` 가 사라지지 않도록 다크 모드에 고대비 알파(0.82~0.94) + `text-shadow: 0 1px 6px rgba(0, 0, 0, 0.55)` 를 적용했어요. 라이트 모드는 `text-shadow: none` + 짙은 슬레이트(`#0f172a`~`#475569`) 글씨로 무거운 그림자 없이 대비를 확보해요.
- **닫힌 `backdrop-filter` 완전 제거 (Intel Arc GPU 100% 원인 ①)**: `.settings-modal` 과 `.search-results-panel` 은 평소 `backdrop-filter: none; -webkit-backdrop-filter: none;` 이고, `.settings-modal.open:not(.is-closing)` · `.search-results-panel:not([hidden]):not(.is-closing)` 로 **실제로 보일 때만** `var(--glass-blur)` 를 켜요. 페이지 전체에서 유리 블러 토큰은 이 두 규칙에만 있습니다.
- **앰비언트 레이어 `translateZ(0)` + 저사양 모드 완전 차단 (원인 ②)**: `.ambient-layer` 는 `transform: translateZ(0)` 정적 비트맵으로 두고 `filter` · `mix-blend-mode` 를 쓰지 않아요. `html[data-perf="lite"]` 에서는 `.ambient-bg` · `.ambient-layer` · `.ambient-scrim` 을 `display: none !important` 로 완전히 숨기고, `backdrop-filter: none !important` + 모든 카드 · 사이드바 · 플레이어 바 · 버튼 · 입력 · 모바일 요소의 `box-shadow: none !important`, `transition/animation: none !important` 를 적용해요.
- **무한 펄스는 보일 때만 (원인 ③)**: `searchPulse` · `pillPulse` 는 숨김 패널(`.search-results-panel[hidden]`, `.search-results-panel.is-closing`), 숨김 알약(`.now-pill[hidden]`), 닫힌 시트(`.now-sheet:not(.open) .now-pill.loading`), 유휴(`html[data-idle="1"]`), 저사양 모드에서 `animation: none !important` 로 완전히 정지해요.
- **진행률 막대 `transform: scaleX()` + 바뀐 값만 갱신 (원인 ③)**: `.progress-fill` · `.mini-progress-fill` 을 `width: 0%` 대신 `width: 100%; transform: scaleX(0); transform-origin: left center;` 로 바꾸고, `renderProgress()` 는 `scaleX(...)` 만 갱신해요. `progressPaint` 캐시로 경과 · 총 길이 · 퍼센트 · 슬라이더 값이 그대로면 DOM 에 쓰지 않고, `progressTick()` 은 재생 중 · 뮤직 탭 · 화면 표시 중일 때만 돕니다.
- **풀스크린 그라데이션 제거 (원인 ④)**: 로그인 게이트 `.login-gate::before` 의 `100vw × 100vh` `radial-gradient` 2겹을 `background: var(--bg)` 단색으로 바꾸고, 라이트 모드 `body` 의 `fixed` 고정 그라데이션도 `#eef2f8` 단색이 이기도록 덮었어요(`CSS.supports` 분기 없음).

### 🏎️ Intel Arc 99% GPU 스파이크 완전 제거 · 저사양 모드 부팅 멈춤 핫픽스 · 유리 블러 16px 상한 (Bot UI 14.1)

- **`.ambient-layer.is-fallback` 풀스크린 CSS blur 완전 제거**: 캔버스 프리블러가 실패(구형 브라우저 · CORS 차단 · `toBlob` 오류)했을 때 붙던 `.is-fallback` 이 `100vw × 100vh` 레이어에 `filter: blur(min(var(--ambient-blur, 42px), 18px)) saturate(1.65)` 셰이더를 걸어 **Intel Arc iGPU 를 99%** 까지 태우던 원인을 없앴어요. 이제 폴백은 **CSS blur 필터 0** — 블러 없는 원본 이미지를 살짝 낮춘 불투명도(`--ambient-opacity × 0.78`)로 깔고 `.ambient-bg.has-fallback .ambient-scrim` 베일을 한 겹 더해 부드럽게만 보여 줘요(라이트 모드 베일 포함). 어떤 조건에서도 풀스크린 요소에 CSS `filter: blur(...)` 를 쓰지 않아요.
- **적응형 캔버스 상한 — 10% 이상은 640×360 이하**: `ambientTierFor(pct)` 를 `0%` HD 원본 직행 · `1~9%` 960×540(`AMBIENT_TIER_CRISP`) · `10~24%` 640×360(`AMBIENT_TIER_MID`) · `25%+` 240×135(`AMBIENT_TIER_BOKEH`) 로 조정해 10% 이상에서 640×360 을 넘는 캔버스를 만들지 않아요.
- **중복 렌더 금지**: `ambientPaintedKey` · `ambientRenderKey` 로 같은 URL·블러%(같은 캐시 키)를 이미 칠했거나 굽는 중이면 다시 캔버스를 굽지 않고 크로스페이드도 반복하지 않아요. 블러 슬라이더도 값이 그대로면 재렌더하지 않아요.
- **`will-change: opacity` 는 크로스페이드 중에만**: 이전 레이어에도 전환 중에만 붙이고, `transitionend`(opacity) 와 0.9초 타이머 중 먼저 오는 쪽에서 즉시 걷어요.
- **유리 블러 상한 24px → 16px**: `.search-results-panel` · `.settings-modal` 두 오버레이에만 쓰는 `--glass-blur` 슬라이더 최대값을 16px 로 낮춰 HiDPI(2560×1600)에서 부담을 줄였어요(기본 10px · 0px 이면 `none`).
- **`/api/status` 하드웨어 캐시 — 요청 경로 2.03s → 수 ms**: 1.5초마다 폴링하는 `/api/status` 가 매 요청마다 `read_battery_status()` → `termux-battery-status` 서브프로세스(안드로이드 S22+ Termux 에서 ~1.5–2초)를 인라인으로 기다려 대시보드 요청이 쌓이고 멈추던 문제를 고쳤어요. 이제 배터리·RAM·저장공간 판독은 `HARDWARE_CACHE_TTL_SECONDS = 30.0` TTL 메모리 캐시(`get_cached_hardware_snapshot`)에 저장되고, 오래되면 백그라운드 데몬 스레드가 비동기로 갱신해요(stale-while-revalidate). `handle_status` · `_build_admin_status_payload` · 액션 스냅샷 · WebSocket 상태 푸시는 모두 캐시 스냅샷만 읽어 **요청 경로에서 서브프로세스를 절대 기다리지 않아요**. 대시보드 `on_startup` 이 배터리 캐시를 미리 데우고 15초(`HARDWARE_REFRESH_INTERVAL_SECONDS`)마다 비동기 루프로 갱신하며, 공개(비인증) 응답은 배터리 경고 불리언용으로 배터리만 갱신하고 RAM·저장공간은 읽지 않아요(관리자 인증 요청이 한 번 오면 셋 다 갱신).
- **저사양 모드 부팅 멈춤 핫픽스 (v14.0 회귀)**: `botui_perf_mode=lite` 로 저장된 기기에서 대시보드를 열면 `applyPerfMode()` 가 부트 중 `revokeAllAmbientBlobs()` 를 부르는데, 그 안의 `ambientBlurOrder` 가 아직 초기화되지 않아 `TypeError` 가 나고 `<script>` 전체가 멈춰 **`1.5초 자동 갱신 · 불러오는 중…`** 에서 영원히 멈추던 버그를 고쳤어요. 앰비언트 상태 변수와 유리 투명도 상수(`GLASS_OPACITY_KEY` · `GLASS_SURFACES` 등)를 부트 초기화보다 위로 옮기고 방어 가드를 넣어, 이제 저사양 모드에서도 `/api/status` 폴링 · 서버 목록 · 계정 카드가 바로 채워져요.

### ⚡ gzip 7배 빠른 로딩 · 30일 로그인 세션 · 유리 투명도 슬라이더 · 업데이트 허용 사용자 웹 관리 (Bot UI 14.0)

- **gzip 응답 압축**: `GET /` · `/admin` · `/login` · `/api/status` 의 큰 응답을 `Content-Encoding: gzip` 으로 압축해요. 인라인 HTML/CSS/JS 가 ~500KB 인 첫 화면이 ~75KB 로 줄어 Cloudflare 터널에서도 6~7배 빠르게 뜨고, `Accept-Encoding: gzip` 이 없는 요청·WebSocket·512B 미만 응답은 그대로 둬요(`Vary: Accept-Encoding`).
- **30일 로그인 세션**: 관리자·Discord 세션 TTL 과 쿠키 `Max-Age` 를 7일 → **30일**로 늘렸어요. 세션 파일 `.dashboard_sessions.json` 은 언제나 `web_dashboard.py` 옆 폴더의 절대경로로 고정하고(`resolve_sessions_path`), 쿠키 속성은 `Path=/; HttpOnly; SameSite=Lax; Secure`(`X-Forwarded-Proto` · `CF-Visitor: https`)로 통일했어요. 세션 파일을 불러오거나 쿠키 조회가 실패하면 토큰 원문 없이 짧은 로그만 남겨요.
- **계정 카드 `관리자 / 관리자` 수정**: WebSocket `/ws/control` 상태 푸시에도 로그인한 Discord 사용자(`user`)를 항상 실어 보내고, 클라이언트 `renderAccount` 가 `user` 키가 빠진 페이로드에서도 마지막으로 알던 Discord 사용자를 유지해요.
- **유리 투명도 슬라이더 (0~100%)**: ⚙️ 설정 › 배경 효과에 추가 (`localStorage` `botui_glass_opacity` · 기본 72%). 낮추면 더 투명한 Liquid Glass, 높이면 더 뽀얗고 단단한 프로스트 유리 — 카드 · 사이드바 · 상단바 · 플레이어 바 · 시트 · 모달 · 드롭다운 표면(`--surface-*`)의 알파가 실시간으로 바뀌고 `기본값` 버튼으로 함께 되돌려요.
- **저사양 그래픽 모드 설명 최신화**: `배경 이미지·유리 블러·애니메이션·그림자를 모두 꺼서 CPU·GPU 부담을 확 낮춰요.`
- **업데이트 허용 사용자 웹 관리**: 관리 페이지 카드가 `닉네임 (ID)` 칩 · `주인` 배지 · `×` 해제 버튼 · `Discord ID 입력 → + 추가` 인라인 폼을 보여 줘요. 추가·해제는 `POST /api/allowed-users` · `DELETE /api/allowed-users/{user_id}` 로 저장되고 화면이 즉시 갱신돼요.

### 📊 72시간 가동률·상태 페이지 (Bot UI 12.2)

- 상태 탭이 **72시간 가동률·상태 페이지**로 새로워졌어요. 상단 상태 표시등(`#22c55e` 정상 가동 중 / `#ef4444` 봇 연결 대기 중) + `↻ 새로고침`, 3개 카드(**최근 72시간 가동률** · **현재 연속 가동 시간** + `누적 N일차 · 2026-12-21 시작` · **Discord 게이트웨이 핑**)가 모바일 1열·폴더블/데스크톱 3열로 배치되고 다크·라이트 테마 변수(`--white`, `--card-2`, `--track-bg`)를 그대로 써서 두 테마 모두 또렷해요.
- **72시간 막대 타임라인**: 72칸(1칸 = KST 1시간, 오래된 칸 왼쪽 → 현재 칸 오른쪽)이 카드 전체 너비를 꽉 채워요. 막대는 `정상 가동`(다크 흰색 / 라이트 진한 잉크) · `재시작 / 점검 (일부 가동)`(`#6b7280`) · `오프라인 (꺼짐)`(`#ef4444`) · `기록 이전`(흐린 트랙)으로 칠하고, 아래 범례가 같은 색을 보여 줘요.
- **호버 툴팁(클릭 없음)**: 마우스 포인터를 막대 위에 얹기만(`mouseover`/`pointerenter`) 하면 막대 위에 `12/26 20시 · 정상 가동` 같은 툴팁이 즉시 뜨고, 막대 사이를 옮기면 따라 움직이며, `mouseleave` 에 숨겨요. 호버 중인 막대는 `scaleY(1.08)` + 밝아짐으로 강조돼요. 터치(`pointerdown`)·키보드(`focusin`)에서도 같은 툴팁과 아래 캡션이 보여요.
- **저장**: `.uptime_history.json` 에 시간대별 버킷(`online`, `restarts`, `shutdowns`, `offline`)을 원자적으로 저장해요. 30초 하트비트·시작·정상 종료가 `online` 틱, `?업데이트`·`?재시작`·웹 재시작(`restart_after_update`)은 현재 시간대를 `partial` 로 표시, 부팅 때 마지막 생존 시각 이후의 빈 시간대(최근 72시간)는 `offline` 으로 채우고, 기록 전 시간대는 `unknown` 이에요. 96시간보다 오래된 버킷은 지워 파일을 작게 유지해요.
- **API**: `GET /api/status` 공개 응답에 `uptime_72h_percent`(online 1.0 · partial 0.5 · offline 0.0, unknown 제외, 기록 없으면 `null`)와 `uptime_history_72h` 정확히 72개(`{hour_label, state, label}`)가 추가됐어요. 기존 `uptime_days` · `cumulative_uptime_seconds` · `first_started_at_text` · `uptime_seconds` · `ping_ms` 는 그대로 유지돼요.

### 🔍 모바일 검색 플로팅 버튼 · 전체 화면 검색 오버레이 · 최근 검색 8개 · 키보드 추적 입력 알약 (Bot UI 13.5)

- **모바일 전용 (≤ 640px)**: 상단 크롬의 큰 인라인 검색창을 숨겨(`.topbar .search-shell { display: none; }`) 봇 헤더 + 음성 채널 선택 행만 깔끔하게 남겼어요. 데스크톱·폴더블(> 640px)은 기존 가운데 520px 상단 검색창과 드롭다운을 그대로 써요.
- **원형 Liquid Glass 검색 플로팅 버튼 `#mobile-search-fab`**: 오른쪽 아래(`right: 16px; bottom: calc(124px + env(safe-area-inset-bottom, 0px))`), 미니플레이어·하단 탭 바 위에 떠 있는 54px 원형 유리 버튼(삼성 인터넷 검색 버튼 느낌). 스크롤로 미니플레이어가 숨으면 `#mini-player.is-hidden ~ .mobile-search-fab` 로 탭 바 바로 위(`68px`)까지 내려오고, 누르면 `--motion-dur · --ease-spring` 스프링으로 눌려요.
- **전체 화면 검색 오버레이 `#mobile-search-overlay`**: 버튼을 누르면 `translate3d(0, 14px → 0)` 스프링 페이드/슬라이드로 열려요. `Esc` · 상단 `<` 뒤로가기(`#mobile-search-back`) · 브라우저 뒤로가기(`history.pushState` + `popstate`)로 닫히고, 640px 초과로 창이 커지면 자동으로 닫혀요. 열려 있는 동안 `html[data-msearch=\"1\"]` 로 배경 스크롤을 잠가요.
- **상단 바**: 44×44 `<` 셰브론 버튼 + 차분한 `검색` 타이틀 + 입력 중일 때만 보이는 `✕` 지우기(`#mobile-search-clear`).
- **가운데 스크롤 영역**: 검색어가 비어 있으면 최근 검색 목록(시계 아이콘 + 검색어 + 개별 삭제 `✕`), 하나도 없으면 가운데 **`최근 검색 내용이 없습니다`**(`#mobile-search-empty`). 입력을 시작하면 250ms 디바운스 실시간 youtubei 검색 결과(`/api/search?q=...&live=1`)가 데스크톱과 같은 `+ 추가` 행(`buildSearchResultRow` 공유 · 음성 채널 미입장 시 `먼저 음성 채널에 들어가 주세요!` 토스트 + `.btn-add.is-blocked`)으로 흘러넘쳐요. Enter/제출 버튼은 prefetch 포함 일반 검색을 바로 보내요.
- **최근 검색**: `localStorage` 키 `botui_recent_searches` 에 최신순으로 저장하고 `MAX_RECENT_SEARCHES = 8` 개로 잘라요(중복 제거). Enter 제출 · 최근 검색어 탭 · 오버레이에서 `+ 추가` 성공 시 기록돼요.
- **하단 입력 알약 `#mobile-search-form`**: `검색` placeholder 를 가진 52px 둥근 유리 알약 + 원형 검색 제출 버튼. 열면 즉시 autofocus 로 가상 키보드가 바로 올라와요. `window.visualViewport` 의 `resize` · `scroll`(rAF 스로틀)로 `--msearch-kb` 를 계산해 `.msearch-dock { transform: translate3d(0, calc(-1 * var(--msearch-kb, 0px)), 0); }` 으로 입력 알약이 **가상 키보드 바로 위**에 떠오르고, 결과 스크롤 영역도 키보드에 가리지 않게 아래 패딩을 늘려요.
- **테마·저사양 모드**: `--surface-search-overlay` · `--surface-search-pill` 로 다크·라이트를 모두 지원하고, 오버레이에는 `backdrop-filter` 를 쓰지 않으며 `transform` · `opacity` 전환만 써요. `html[data-perf=\"lite\"]` 에서는 그림자를 끄고 오버레이를 불투명 단색으로 보여 줘요. 데스크톱·폴더블에서는 FAB·오버레이 모두 `display: none` 이에요.
- **저사양 모드 경량화 ('저사양은 더 먹음' 수정)**: `html[data-perf=\"lite\"] *` 전체 와일드카드 스타일 재계산을 제거하고 `.search-results-panel` · `.settings-modal` · `.card` · `.stat-card` · `.sidebar` · `.topbar` · `.player-bar` · `.ambient-layer` · `.mobile-search-overlay` · `.mobile-search-fab` · `.nav-glass-pill` · `.seg-glass-pill` · `.mtab-glass-pill` 대상 선택자만 명시했어요. 저사양에서는 `html[data-perf=\"lite\"] .ambient-bg, .ambient-layer, .ambient-scrim { display: none !important; }` 로 풀스크린 그라데이션 레이어·스크림을 아예 숨기고 `html[data-perf=\"lite\"] body { background: var(--bg) !important; }` 로 단색 배경만 남겨 스크롤 재래스터 0 · GPU 0% 로 만들어요. `applyAmbientLiteBackdrop()` 도 더 이상 그라데이션을 칠하지 않고 blob: URL 회수와 레이어 비우기만 해요.
- **'활발한' 애니메이션 RAM 완화**: `[data-motion=\"lively\"]` 를 `--ease-spring: cubic-bezier(0.34, 1.75, 0.5, 1)` · `--motion-dur: 420ms` · `--motion-dist: 14px` · `--motion-scale-from: 0.96` · `--motion-hover-scale: 1.02` 로 조정해 통통 스프링 성격은 유지하면서 Chrome 합성 레이어 텍스처(RAM 600MB 스파이크)를 절반으로 줄였어요.

### 🖼️ 블러 강도 적응형 앰비언트 배경 · RAM 누수 수정 · 라이트 모드 통일 · 모바일 여백 · 유휴 절전 · 유리 블러 (Bot UI 13.4)

- **왜 흐릿했나**: 13.1 의 프리블러 캔버스가 항상 `192×108` 로 고정돼 있어, `블러 강도` 슬라이더를 낮춰 앨범 아트·가사를 보이게 하면 `1920×1080` 으로 늘릴 때 뭉개지고 픽셀이 튀었어요. 이제 캔버스 해상도가 블러 강도에 맞춰 **적응형**으로 바뀌어요(화면에는 여전히 정적 비트맵 한 장만 그려 풀스크린 CSS `filter: blur()` 는 0).
- **0% — HD 원본 직행**: 블러 강도를 0% 로 내리면 캔버스를 아예 거치지 않고 `maxresdefault.jpg`(1280×720) → `sddefault.jpg`(640×480) → 원본 순으로 고른 **선명한 HD 이미지**를 그대로 깔아요.
- **1~14% — 960×540 캔버스**: 앨범 아트·가사가 또렷이 보이는 구간. `960×540` 오프스크린 캔버스에 `ctx.filter = blur(blurPct × 0.55px) saturate(1.65)` 로 굽고 JPEG 품질 **0.88** 로 저장해요(14% → 7.7px).
- **15~24% — 640×360 캔버스**: 중간 블러 구간. `640×360` 캔버스에 같은 비율의 블러(960 기준 ×0.55 를 캔버스 폭 비율로 환산)로 굽고 품질 **0.88** 로 저장해요.
- **25%+ — 240×135 초경량 캔버스**: 실키한 보케 구간. `240×135` 캔버스에 비례 블러(42% → 약 5.78px, 240 기준)로 굽고 JPEG 품질 **0.75** 로 저장해 GPU·VRAM 부담이 거의 0 에 가까워요.
- **RAM 누수 수정 (CPU 최대 12% 유지 · RAM 400~500MB → 작게)**: 13.1~13.3 은 `canvas.toDataURL()` 로 만든 **거대한 base64 `data:` 문자열**을 `ambientBlurCache` 에 최대 12개까지 들고 있어, JS 힙·Blink 문자열 풀·디코드 ImageResource 에 같은 비트맵이 중복으로 남았어요. 이제 `canvas.toBlob(..., "image/jpeg", tier.quality)` + `URL.createObjectURL(blob)` 으로 구워 `blob:` URL 만 들고 있고, `canvas.toBlob` 이 없는 구형 브라우저에서만 `toDataURL` 로 폴백해요.
- **blob: URL 즉시 회수 (`URL.revokeObjectURL`)**: ① 이전 앰비언트 레이어의 `0.9초` 크로스페이드가 끝나 비울 때 ② LRU 캐시에서 밀려날 때(`cachePut`) ③ 슬라이더 드래그가 이전 미리보기 blob 을 대체할 때 ④ `data-perf="lite"` 저사양 모드 전환 · `beforeunload` 때(`revokeAllAmbientBlobs`) 회수해요. `tryRevokeAmbientUrl` 이 캐시·레이어·대기 중 미리보기 어디에서도 안 쓰는 `blob:` URL 만 revoke 해서 화면이 깜빡이지 않아요.
- **캐시 상한 12 → 3 · 드래그 중간 미리보기는 비캐시**: `AMBIENT_CACHE_LIMIT = 3`, 키는 `(url, 티어, blurPx)` 그대로예요. 슬라이더를 끄는 동안의 미리보기(`scheduleAmbientRepaint(120, false)`)는 캐시에 남기지 않고, 손을 멈춰 `AMBIENT_SETTLE_MS`(420ms) 조용해진 뒤에만 `settleAmbientPreview` 가 정식 캐시로 승격해요. 슬라이더를 움직이는 사이 도착한 옛 티어 결과는 버려 최신 강도만 보여요.
- **캔버스 버퍼 즉시 해제**: `toBlob` 완료·실패·타임아웃 직후 `releaseCanvas()` 가 `canvas.width = 0; canvas.height = 0;` 으로 Chromium 백킹 버퍼를 바로 비워요.
- **폴백·저사양 모드 그대로**: CORS 로 캔버스가 오염되거나 `ctx.filter` 미지원이면 기존 CSS `background-image` 폴백(`.is-fallback`, 블러 18px 제한)을 쓰고, `html[data-perf="lite"]` 저사양 그래픽 모드는 캔버스·필터 없이 정적 그라데이션을 유지해요.
- **모바일 소식 행 컴팩트화**: `@media (max-width: 640px)` 에서 `.news-row` 는 `padding: 10px 12px; gap: 6px;`, `.news-row-top` 은 `gap: 6px`, `.news-row-date` 는 `padding-left: 0` 으로 바뀌어요. 왼쪽에 따로 자리를 차지하던 빨간 점 거터를 없애고, 안 읽은 점은 `업데이트`/`공지` 배지 바로 옆의 6px 인라인 점(`.red-dot.row-dot`)으로 붙여 모든 행이 왼쪽 기준선에 맞고 휴대폰 폭을 꽉 써요.
- **모바일 여백 개선 (≤640px)**: 대기열 빼기 버튼(`.track-row .btn-x`)을 38px 박스에서 **28×28 보더리스 톤 아이콘**(`padding: 0; font-size: 13px; background-color: var(--surface-tint)`)으로 줄여 곡 제목 폭을 넓혔어요. NOW PLAYING 카드는 아트 **76px**(`border-radius: 12px`) · 스피커 배지 **24px** · `gap: 12px; padding: 12px`, 대기열 헤더의 `나가기`·`비우기` 는 `padding: 5px 11px; font-size: 12px`, `.main-col` 하단 스크롤 여백은 **156px** 로 늘려 마지막 행이 미니플레이어에 가리지 않아요.
- **관리자 전용 새 업데이트 빨간 점**: 서버가 **5분(300초)** 마다 한 번, 백그라운드 비동기 태스크로 `git rev-parse HEAD` 와 `git ls-remote origin refs/heads/main`(timeout 4초 · 실패 시 `origin/main` 폴백)을 비교해 관리자 인증 `/api/status` 에만 `update_available` · `latest_commit_short` 를 내려줘요. 공개 응답에는 절대 넣지 않고, `/api/status` 는 캐시된 값만 읽어 기다리지 않아요. 사이드바 **관리 페이지** · 모바일 **관리** 탭에 7px `#ff3b30` 빨간 점(`#admin-update-dot` · `#mtab-admin-update-dot`)이 `data.authenticated === true && data.update_available === true` 일 때만 보이고, 관리 페이지의 `업데이트` 버튼 옆에는 **`● 새 업데이트 있음 · v15.4`** 알약(`#update-hint`)이 떠요 — Bot UI 15.4 부터 `remote_version`(`VERSION`) · `remote_commit` 도 함께 내려줘 커밋 해시 대신 새 버전을 보여 주고, 버전을 못 읽을 때만 `latest_commit_short` 로 폴백해요.
- **서버 배터리 15% 이하 경고 알약**: 서버 배터리가 **15% 이하이고 충전 중이 아닐 때** 플레이어 바 음량 조절 바로 위에 `🪫 서버 배터리 잔량이 15% 이하입니다` Liquid Glass 알약(`#battery-warning`, 모바일 시트 `#sheet-battery-warning`)이 떠요(관리자는 `(12%)` 처럼 잔량 % 도 표시). 공개 `/api/status` 에는 안전한 불리언 `low_battery_warning` 만, `low_battery_pct` 는 관리자 인증 응답에만 들어가고 메모리·저장공간·온도·충전 상태는 공개하지 않아요. 조건이 아니면 `hidden`, 등장·퇴장은 `--motion-dur` · `--ease-spring` 전환을 따라요.
- **라이트 모드 색·표면 통일**: 상태 탭 72시간 막대가 정상 가동 **`#10b981`**(호버 `#059669`) · 재시작 `#cbd5e1` · 기록 이전 `#e2e8f0` 로 바뀌어 초록 `정상 가동 중` 점과 맞고, 소식 헤더(`.news-head`)와 관리 페이지 헤더(`.panel-head[data-admin-authenticated]`)는 `rgba(255,255,255,0.82)` 프로스트 유리 바로, `모두 읽음` 은 흰 알약으로 다듬었어요. 라이트 모드 기본 앰비언트 진하기는 `0.32 → 0.20` 에 `rgba(241,245,249,0.45)` 라이트 베일을 덧대 밝은 썸네일도 차분하고, 통계 진행률 막대는 배터리 `#10b981` · 메모리/저장공간 `#2563eb`, `.nav-btn:focus-visible` 링은 `rgba(59,130,246,0.45)` 블루예요.
- **유휴 절전 모드**: 60초(`IDLE_SLEEP_MS = 60000`) 동안 `pointermove` · `keydown` · `touchstart` · `wheel` · `scroll`(1초 스로틀 · `passive`) 입력이 없으면 `html[data-idle="1"]` 로 들어가 폴링 · 진행률 · 가동시간 타이머를 멈추고 CSS 애니메이션을 `animation-play-state: paused` 로 얼려요(디스코드 오디오 재생은 그대로). 오른쪽 아래 `💤 절전 중 · 움직이면 깨어남` 알약이 보이고, 첫 입력이나 탭 복귀(`visibilitychange`) 때 즉시 깨어나 타이머를 재개하고 `refreshStatus(true)` 로 상태를 맞춰요.
- **유리 블러 슬라이더 (⚙️ 설정 › 배경 효과)**: `유리 블러`(`#glass-blur-slider`, `0~24px`, 기본 `10px`, `localStorage` `botui_glass_blur`)를 움직이면 `--glass-blur` 가 즉시 `blur(Npx) saturate(150%)` 로 바뀌고, `0px` 이면 `none` 이 되어 GPU 블러 비용이 0 이 돼요. `기본값` 버튼이 배경 블러·진하기와 함께 유리 블러도 되돌려요.

### 📐 관리 통계 4칸 컴팩트 그리드 · 스크롤 CPU·RAM 절감 최적화 (Bot UI 13.3)

- **4칸을 한 공간에 알차게**: 관리 페이지의 🔋 배터리 · 🧠 RAM · 💾 저장공간 · 🕒 이전 꺼짐 카드를 `.stat-grid` 하나의 컴팩트 그리드로 묶었어요. 모바일(≤640px)은 **2×2 그리드**(`repeat(2, minmax(0, 1fr))`, gap 8px)라 화면 1/3 안에 네 통계가 한눈에 들어오고, 태블릿·폴더블(641~1024px)과 데스크톱(>1024px)은 **4열 한 줄**(`repeat(4, minmax(0, 1fr))`, gap 10px)이에요.
- **납작해진 카드**: padding `10px 12px`, 제목 `0.72rem`, 지표 숫자 `clamp(16px, 2.2vw, 22px)`, 진행률 막대 `height: 4px`, 보조 줄 `font-size: 11px; line-height: 1.3` 로 줄여 카드가 화면을 크게 차지하지 않아요.
- **이전 꺼짐 줄바꿈**: `#shutdown-card .big` 은 `clamp(14px, 1.8vw, 18px)` · `overflow-wrap: anywhere` 로 좁은 2×2 칸에서도 `12/26 22:33:07 (1분 54초 동안 꺼짐)` 이 넘치지 않고 깔끔하게 줄바꿈돼요.
- **Liquid Glass 유지**: 다크·라이트 테마의 유리 표면(`--glass-sheen`, `--surface-card`, `--glass-rim`)과 소프트 섀도우 마감은 그대로 유지했어요.
- **스크롤 리스너 0비용**: `handleWindowScroll` · `applyScrollFrame` 이 `window.innerWidth > 640` 이면 rAF 예약·DOM·스타일 변경 없이 즉시 반환해요. 스크롤 리스너는 `{ passive: true }` 그대로 모바일(≤640px) 미니플레이어 자동 숨김에만 반응해요.
- **리페인트 격리**: `.sidebar` · `.player-bar` · `.now-sheet` 에 `contain: layout paint;` 를 추가해 메인 콘텐츠를 스크롤해도 사이드바·플레이어 바를 다시 칠하지 않아요. (`#search-results-card` 드롭다운이 있는 `.topbar` 는 잘리지 않도록 제외)
- **저사양 모드 글꼴 RAM 절약**: `html[data-perf="lite"]` 에서는 `font-family: -apple-system, BlinkMacSystemFont, "Malgun Gothic", "Segoe UI", "Apple SD Gothic Neo", sans-serif` 로 바꿔 Pretendard 가변 글꼴의 한글 글리프 아틀라스를 내려놓아요.
- **저사양 모드 스크롤 GPU 절감**: `html[data-perf="lite"]` 의 `.card` · `.stat-card` · `.sidebar` · `.topbar` · `.player-bar` · `.btn-white` · `.btn-ghost` · `.btn-add` · `.nav-glass-pill` · `.seg-glass-pill` 은 `box-shadow: none !important;` 로 다층 그림자 래스터화를 끄고 `1px` 헤어라인 테두리만 남겨요.
- **불필요한 펄스 제거**: `.search-live-status:not([hidden])::before`(검색 중)와 `.now-pill.loading:not([hidden])::before`(로딩 중)일 때만 `searchPulse` · `pillPulse` 가 돌고, hidden·비로딩 상태에서는 `animation: none` 이에요.

### ✨ iOS 슬라이딩 세그먼트 Liquid Glass 캡슐 · 1.5초 폴링 무DOM 최적화 (Bot UI 13.2)

- **세그먼트 캡슐 하나가 미끄러진다**: `⚙️ 설정` 의 **테마**(다크 · 라이트 · 시스템)와 **애니메이션 느낌**(차분한 · 컴포트 · 활발한) 세그먼트 트랙 안에 Liquid Glass 캡슐(`.seg-glass-pill`, `#theme-glass-pill` · `#motion-glass-pill`)을 하나씩 두고, 활성 옵션 위치·너비에 맞춰 `transform: translate3d(Xpx, 0, 0)` 로 미끄러뜨려요. `차분한`·`컴포트`·`활발한` 을 누르면 별도 미리보기 없이 **세그먼트 캡슐 자체**가 그 프리셋의 `--motion-dur` · `--ease-spring` 으로 바로 움직여요 — 차분한(160ms · 빠르고 담백), 컴포트(300ms · 부드러운 글라이드), 활발한(520ms · `cubic-bezier(0.34, 1.9, 0.5, 1)` 통통 스프링).
- **깔끔해진 설정 UI**: 별도 `#motion-preview` ✨ 미리보기 트랙과 두 줄 캡션을 통째로 없앴어요. 옵션 버튼마다 따로 붙던 활성 배경·테두리·그림자와 호버 글래스 박스도 제거해 활성 표시는 글씨 색·굵기만 남기고, `애니메이션 느낌` 아래에는 짧은 한 줄 안내(`차분한(빠르고 담백) · 컴포트(부드러운 글라이드) · 활발한(통통 스프링)`)만 둬요.
- **다크 · 라이트 마감**: 다크 테마는 오목한 트랙 위 반투명 Liquid Glass 캡슐, 라이트 테마는 쿨톤 트랙 위 순백 프로스트 유리 캡슐 + 크리스프한 스페큘러 림·소프트 섀도우로 두 테마 모두 또렷해요. 키보드 포커스에는 `:focus-visible` 링이 보여요.
- **1.5초 폴링 무DOM 가드**: `applyStatus()` 가 바뀐 게 없으면 DOM 노드를 전혀 건드리지 않아요. 봇 아바타는 `data-src` 가 다를 때만 `img.src`·`onload`/`onerror` 를 갱신하고, `document.title` · `bot-name` · `mh-title` · `setText` 는 값이 바뀔 때만 써요.
- **렌더 함수 핑거프린트**: `renderAccount`(계정 ID·이름·역할·아바타·OAuth) · `applyPublicStatus`(가동 시간대·72시간 기록·핑) · `renderGuildSelect` · `renderVoiceSelect` · `renderPlayer`(트랙·재생/일시정지·대기열·반복·셔플·볼륨) · `applyAdminParts`(배터리·RAM·디스크·업데이트·허용 사용자)가 값이 그대로면 즉시 반환해 유휴 폴링의 DOM 변형이 0이에요. 재생 시계는 1000ms `renderProgress()` 가 맡고, 다른 기기에서 탐색해 위치가 2.5초 넘게 어긋날 때만 다시 맞춰요.
- **검색 `+ 추가` 잠금 표시**: 검색 드롭다운(`#search-results-card`)이 닫혀 있으면 `syncSearchAddButtons()` 가 바로 반환하고, 드롭다운을 열 때와 검색 결과를 그릴 때만 버튼 클래스를 비교해 바꿔요.
- **소식 뒤로가기 캡슐 여백**: 소식 상세의 `← 소식 목록` 버튼(`.news-back`)에 `padding: 8px 18px; white-space: nowrap;` 을 줘 둥근 Liquid Glass 캡슐 곡선에 글자가 붙지 않게 했어요.

### ⚡ GPU·CPU·RAM 초경량 최적화 · 라이트 모드 Apple Liquid Glass 전면 개편 (Bot UI 13.1)

- **앰비언트 배경 프리블러 캔버스**: 풀스크린 레이어에 상시 걸려 있던 `filter: blur(42px) saturate(1.7)` · `will-change: opacity` 를 걷어냈어요. 앨범 아트를 **192×108 오프스크린 `<canvas>`** 에 `ctx.filter = blur(px) saturate(1.65)` 로 한 번만 그리고 `data:` URL 로 구워, 화면은 작은 정적 비트맵을 늘려 그리기만 해요. GPU·VRAM 부담이 90% 이상 줄고, 블러 강도 슬라이더(`0~100%`)는 `% × 0.14` 배율(42% → 5.88px, 최대 14px)로 즉시 다시 구워 반영돼요.
- **크로스페이드 후 비트맵 해제**: `0.9초` opacity 전환이 끝나면 이전 레이어의 `background-image` 를 비워 VRAM·RAM 을 바로 돌려줘요. `will-change: opacity` 는 크로스페이드 중(`.is-fading`)에만 잠깐 붙어요.
- **자동 폴백**: `img.crossOrigin = "anonymous"` 로 못 불러오거나(비-CORS 이미지), 구형 브라우저 · `ctx.filter` 미지원 · 캔버스 오염(`SecurityError`)이면 기존 CSS `background-image` 경로(`.is-fallback`, 블러 18px 제한)로 조용히 넘어가요.
- **저사양 그래픽 모드 수정 (13.0 버그)**: 13.0 의 `html[data-perf="lite"] .ambient-layer { filter: blur(min(...)) }` 는 Intel iGPU·Chrome 에서 풀스크린 블러 셰이더를 매 프레임 다시 컴파일해 **오히려 더 느려졌어요**. 이제 `lite` 는 `backdrop-filter: none !important` · `filter: none !important` · `transition: none !important` · `animation: none !important` 로 필터·전환·애니메이션을 전부 끄고, 앰비언트 배경도 캔버스 블러를 건너뛰고 아주 싼 정적 그라데이션만 깔아 GPU ~0% 로 즉각 반응해요.
- **진행률 틱 250ms → 1000ms**: 라벨이 초 단위라 1초면 충분해요. `document.hidden` · 뮤직 탭이 아닐 때 · 일시정지/미재생 · 탐색 드래그 중에는 아예 건너뛰고, 상태 변경 · 탭 전환 · 탭 복귀 때 즉시 한 번 그려요.
- **가동시간 틱은 상태 탭에서만**: `renderUptime` 은 `document.hidden` 이 아니고 `activeTab === "status"` 일 때만 DOM 을 갱신해요. 상태 탭으로 바꾸면 바로 한 번 그리고 그때만 1초마다 올라가요.
- **숨김 탭 정리 · 캐시 상한**: `pollTimer` 는 탭이 숨겨지면 타이머 자체를 멈추고 돌아오면 `refreshStatus(true)` 와 함께 다시 시작해요. `ytHdCache` · `ambientBlurCache` 는 LRU 로 최대 12개만 유지해 장시간 재생에도 RAM 이 늘지 않아요. `.nav-glass-pill` · `.mtab-glass-pill` · `.mini-player` 의 영구 `will-change` 도 제거했어요.
- **라이트 모드 Apple Light Liquid Glass**: 흐릿한 단색 배경을 쿨톤 그라데이션(`linear-gradient(145deg, #e7edf6 0%, #eef2f8 50%, #e4e9f2 100%)`)으로 바꾸고, 카드 · 사이드바 · 상단 바 · 플레이어 바는 `rgba(255,255,255,0.82~0.86)` 프로스트 흰 유리 + `1px solid rgba(15,23,42,0.09)` 헤어라인 + `inset 0 1px 0 rgba(255,255,255,0.95)` 스페큘러 림 + `0 10px 28px rgba(15,23,42,0.07)` 소프트 섀도우로 띄웠어요(추가 GPU 블러 0).
- **라이트 모드 활성 알약 · 버튼**: 흰 위 흰색이라 안 보이던 `#nav-glass-pill` · `#mtab-glass-pill` 은 쿨톤 프로스트 캡슐(`rgba(15,23,42,0.09) → 0.04` + `rgba(15,23,42,0.11)` 테두리 + `#0f172a` 잉크)로, 1차 버튼(`.btn-white` · `.search-btn` · `.btn-add` · `.play-btn`)은 짙은 잉크 유리 알약(`linear-gradient(135deg, #27272a, #111827)` + 순백 글씨)으로 바꿨어요. 2차 컨트롤(채널 입장 · 나가기 · 비우기 · ⚙️ 설정 · select)은 `rgba(255,255,255,0.82)` 알약에 호버 시 순백으로 또렷해지고, 글씨는 `--text: #0f172a` · `--muted: #475569` 슬레이트 계열이에요.

### 🧊 리퀴드 글래스 사이드바 · GPU 최적화 · 배경 화질 · 스프링 프리셋 · 퇴장 애니메이션 (Bot UI 13.0)

- **중앙 슬림 검색창**: 데스크톱(1024px 초과)에서 상단 바를 3열 그리드(`1fr · min(520px, …) · 1fr`)로 바꿔 통합 검색창(`#search-shell`)과 바로 아래 이어 붙는 검색 결과 드롭다운(`#search-results-card`)을 **최대 520px · 가운데 정렬**로 보여 줘요. 1025~1360px의 좁은 노트북 화면에서는 음성 채널 드롭다운·`채널 입장` 버튼과 겹치지 않게 가운데 폭이 자동으로 줄고, 폴더블·태블릿(641~1024px)·모바일(≤640px)은 전체 폭 그대로예요. 상단 바 `z-index: 25` · 드롭다운 `z-index: 60`으로 `NOW PLAYING`·`대기열` 위에 떠서 가려지지 않아요.
- **Apple Liquid Glass**: 카드 · 사이드바 · 상단 바 · 플레이어 바 · 검색창 · 검색 드롭다운 · 설정 모달 · 모바일 시트 · 탭 바에 `backdrop-filter: blur(22px) saturate(165%)`(＋`-webkit-backdrop-filter`) 반투명 유리 표면과 `inset 0 1px 0 rgba(255,255,255,0.14)` 하이라이트 · 헤어라인 테두리를 적용했어요. 다크 카드 `rgba(18,20,26,0.72)` · 라이트 카드 `rgba(255,255,255,0.78)` 바탕으로 항상 또렷하게 읽혀요.
- **실크 스프링 애니메이션**: `--ease-spring: cubic-bezier(0.22, 1, 0.36, 1)`과 GPU 합성(`transform`·`opacity`)만 사용해 탭 패널 전환(`panelIn`, 260ms), 검색 드롭다운(`searchDropIn`), 설정 모달 · 모바일 시트, 버튼 호버 들림(`translateY(-1px)`) · 누름(`scale(0.97)`), 대기열 · 검색 결과 행 순차 등장(`rowIn`)을 부드럽게 만들었어요. `prefers-reduced-motion: reduce` 에서는 모두 꺼져요.
- **애니메이션 느낌 3단계 (⚙️ 설정)**: `차분한`(calm · `cubic-bezier(0.25, 0.1, 0.25, 1)`) · `컴포트`(comfort · 기본 · `cubic-bezier(0.22, 1, 0.36, 1)`) · `활발한`(lively · `cubic-bezier(0.34, 1.56, 0.64, 1)` · `--motion-scale: 1.05`). `<html data-motion>` 과 `localStorage` `botui_motion_preset` 으로 사용자마다 따로 저장돼요.
- **설정 › 배경 효과**: `블러 강도`(0~100%, 기본 **42%** → `--ambient-blur: 42px`)와 `배경 진하기`(0~100%, 다크 기본 60% · 라이트 기본 32% → `--ambient-opacity: 0.60 / 0.32`) 슬라이더가 움직이는 즉시 반영돼요. `기본값` 버튼은 두 슬라이더를 되돌리고 `localStorage` 키(`botui_ambient_blur` · `botui_ambient_opacity`)를 지워요.
- **앰비언트 배경**: “블러는 연하고 배경은 진하게” — `filter: blur(var(--ambient-blur, 42px)) saturate(1.7)`(68px → 42px), 다크 `.ambient-layer.active` `opacity: 0.60`, 라이트 `0.32`.
- **가독성 · 타이포그래피**: Pretendard 가변 웹폰트(`cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/...`)를 대시보드 · 로그인 화면에 연결하고 `-webkit-font-smoothing: antialiased` · `-moz-osx-font-smoothing: grayscale` 을 적용했어요. 보조 글자 대비를 올렸고(`--muted: #b8becb` 다크 · `#4b5160` 라이트), 유리 위 제목류에는 `text-shadow: 0 1px 3px rgba(0,0,0,0.28)` 을 얹었어요(라이트에선 해제).
- **로그인 유지 (중요 버그 수정)**: `?업데이트` · `?재시작` 뒤 Discord 로그인이 `관리자 / 관리자` 로 풀리던 문제를 고쳤어요. Discord OAuth2 세션과 관리자 세션을 `.dashboard_sessions.json`(권한 `0600` · 임시 파일 + `os.replace` 원자적 저장 · `.gitignore`)에 영속 저장하고, 서버가 다시 시작될 때 유효한 세션을 다시 불러와요. 만료된 항목은 불러오기 · 저장 때 정리하고, `/logout` · `/api/logout` · `/api/auth/logout` 에서 저장 항목을 지우고 재사용을 막아요. 토큰 값은 로그에 남기지 않아요.
- **ESC로 닫기**: 전역 `keydown` 핸들러 하나로 ① 설정 모달 → ② 모바일 Now Playing 시트 · 관리자 확인 상자 · 소식 상세 → ③ 통합 검색 결과 드롭다운 순서로 가장 위에 열린 것부터 `Escape` 로 닫혀요.

### 🔌 실시간 WebSocket · 통합 검색창 · 실시간 검색 (Bot UI 12.4)

- **실시간 WebSocket `/ws/control`**: aiohttp 내장 `WebSocketResponse` 만 써서 추가 패키지 없이 열려요. 프런트는 `ws://`/`wss://` 로 `location.protocol` 에 맞춰 연결하고 끊기면 지수 백오프(0.5초 → 1초 → 2초 → … 최대 15초)로 다시 연결해요.
- **볼륨 실시간 페이더**: 슬라이더를 끄는 동안(약 28ms 간격) `{"type":"volume","guild_id":"...","volume":0~100}` 을 보내면 서버가 `state.volume` 과 `voice_client.source`(PCMVolumeTransformer) 볼륨을 **즉시 메모리에서** 바꾸고 `volume_ack` 로 답해요. 디스크 쓰기를 기다리지 않고 0~100 으로 보정하며, 같은 서버를 보는 다른 기기(PC·폰)에도 새 볼륨을 즉시 전파해요. WebSocket 이 끊기면 기존 `POST /api/action` 볼륨 호출이 자동 폴백이에요.
- **실시간 상태 푸시**: `broadcast_status(guild_id)` 가 연결된 클라이언트마다 권한에 맞는 최신 `status` 스냅샷을 밀어 줘요. 모든 액션(add·skip·toggle_pause·stop·replay·shuffle·loop·seek·join·leave·queue_remove·queue_clear·volume) 직후와 `bot.py` 의 곡 시작·종료(advance · 재생 종료 콜백)때 호출되고, 화면은 `applyStatus()` 로 대기 시간 없이 즉시 갱신해요. WebSocket 이 살아 있으면 1.5초 HTTP 폴링은 쉬고 가끔만 안전 확인하며, 끊기면 곧바로 1.5초 폴링으로 돌아가요.
- **통합 검색창 + 결과 드롭다운**: 검색창과 결과 패널을 `.search-shell` 하나로 묶어 결과 패널(`.search-results-panel`)이 검색창 **바로 아래**에 같은 너비로 붙어 열려요(`position: absolute; left: 0; right: 0; top: 100%`). 검색창 하단 모서리와 결과 패널 상단 모서리를 평평하게 맞대(`border-top: 0`, 아래쪽 라운드만) 하나의 패널처럼 보이고, 오버레이 드롭다운이라 NOW PLAYING·대기열을 밀어내지 않아요. `닫기`·`Escape`·바깥 클릭으로 닫히고 다크·라이트·휴대폰·폴더블·PC 모두에서 읽기 좋아요.
- **실시간 검색**: `#search-input` 에 타이핑하면 **250ms 디바운스** 뒤 자동 검색해요(Enter·`검색` 버튼은 디바운스 없이 즉시). `AbortController` 와 `searchSeq` 로 늦게 도착한 옛 응답을 버리고, 빈 입력·공백만 남으면 드롭다운을 바로 닫으며 `http(s)://` URL 은 자동 검색하지 않아요. 드롭다운 헤더의 `검색 중…` 표시와 함께 기존 결과는 흐리게 둔 채 새 결과로 조용히 바뀌고, 한글 IME 조합 중에는 조합이 끝난 뒤 검색해요.
- **대기열 추가 즉시 반응**: 이미 재생 중인 서버에서 검색 결과의 메타데이터(`title` · `uploader` · `duration` · `thumbnail` · `url`)를 함께 보내면, 서버가 yt-dlp 추출을 기다리지 않고 **지연 Track**(`stream_url=""`, 재생 직전에 `resolve_track_stream` 이 채움)을 곧바로 대기열에 넣고 `prefetch_track_stream` 을 백그라운드로 시작해요(~0.1초). 버튼은 `추가 중...` → `✓ 추가됨` 으로 반응하고 새 대기열은 WebSocket `status` 푸시로 즉시 모든 화면에 반영돼요. 재생목록·URL 직접 추가·첫 곡 즉시 재생은 기존 경로 그대로예요.
- **앨범 아트 앰비언트 배경 강화**: 다크 테마 `.ambient-layer.active` 불투명도 `0.28 → 0.55`, 라이트 테마 `0.14 → 0.30`, `filter: blur(68px) saturate(1.65)` 로 앨범 색을 더 진하고 선명하게 깔아요. 글자 가독성을 위해 스크림(`--scrim`)은 조금 옅게 조정했어요.

### ⚡ 검색·재생 초고속 최적화 · 음성 채널 입장 확인 (Bot UI 12.3)

- **검색이 ~4초 → ~0.5초**: `GET/POST /api/search` 가 yt-dlp 를 새로 띄우는 대신 **YouTube `youtubei/v1/search` 에 직통 POST 한 번**(타임아웃 2.5초)으로 결과를 받아요. 실패하거나 0건일 때만 yt-dlp flat 검색(`extract_flat`, `socket_timeout: 5`, `no_warnings`, `quiet`, `lazy_playlist`, DRM 폴백 재시도 없음)으로 폴백해요.
- **반복 검색은 즉시(~1ms)**: 검색어(공백 정리·소문자)+개수를 키로 **10분 TTL · 최대 128개** 인메모리 검색 캐시(`SEARCH_CACHE_TTL_SECONDS = 600`)가 오래된 항목부터 내보내며 결과를 돌려줘요.
- **`+ 추가` → 첫 소리까지 대기 단축**: 검색이 끝나면 상위 1~2곡의 오디오 스트림을 백그라운드에서 미리 풀어(검색 응답은 기다리지 않음) **3분 TTL · 최대 32개** 스트림 캐시(`STREAM_CACHE_TTL_SECONDS = 180`, 정규화한 `youtube.com/watch?v=ID` 키)에 넣어요. `+ 추가` 를 누르면 진행 중인 미리 풀기를 기다려 yt-dlp 를 다시 부르지 않고 바로 재생하고, 실제 재생 경로(`_extract_direct_stream_sync`)도 이 캐시를 먼저 봐요(실패한 조회는 캐시하지 않음 · 403/DRM 폴백은 그대로).
- **음성 채널 입장과 곡 추출을 동시에**: 웹 대시보드 `add` 와 `?재생` 은 `perform_join`/`ensure_voice` 와 `extract_tracks` 를 `asyncio.gather` 로 동시에 시작해 두 대기 시간을 겹쳐요.
- **선버퍼 0.6초 → 0.3초**: `PIPE_PREBUFFER_FRAMES = 15`(0.3초)만 채우고 바로 `play()` 한 뒤, 1.5초(75프레임) 링 버퍼는 재생 중 백그라운드 리더가 계속 채워요.
- **음성 채널에 없으면 대기열 추가 불가**: Discord OAuth2 로 로그인한 사용자는 그 서버 음성 채널에 들어가 있지 않으면 `add` 가 **400** `먼저 음성 채널에 들어가 주세요!` 로 거절돼요(음성 채널 연결·곡 추출 없음 · 대기열 그대로). 화면에서도 `+ 추가` 가 흐리게 표시되고, 누르면 서버 요청 없이 같은 토스트만 띄워요. (Discord 로그인이 꺼져 있으면 기존처럼 동작해요)
- **토스트 정리**: 하단 흰 토스트를 더 납작하고 차분하게(패딩·글자 크기·그림자 축소, 테두리 추가) 다듬어 아래 카드를 덜 가려요.
- **72시간 가동 막대 툴팁·호버 다듬기**: 툴팁을 막대 바로 위 전용 여백(`.uptime-bars-wrap`, `padding-top: 34px`) 안에 붙여 `72시간 전 (3일 전)` · `현재` 라벨을 가리지 않게 했어요. 다크 테마는 짙은 표면(`#18181b`) + 밝은 글씨(`#f9fafb`) + 밝은 테두리, 라이트 테마는 흰 표면 + 진한 글씨로 고대비이며 `transition: none` 으로 커서를 즉시 따라와요. 호버한 흰 막대는 검정을 1% 섞은 살짝 탁한 흰색(`#fcfcfc`)으로 가라앉고(라이트 테마는 `#2a2b30`), 기록 이전(`unknown`) 막대도 흰색으로 채워 72칸 막대 줄이 또렷하게 보여요 — 상태 값·`기록 이전` 툴팁 문구·가동률(`unknown` 제외) 계산은 그대로예요.

### ✨ 설정 노출 · 로그인 화면 우선 · 음성 채널 자동 선택 (Bot UI 12.1)

- 사이드바가 고정 하단 플레이어 바 위에서 끝나도록 바닥 여백을 확보해 **`⚙️ 설정` 버튼과 계정 배지가 절대 가리지 않아요**(폴더블·노트북·데스크톱 모두). 모바일 헤더의 `⚙️` 설정 버튼도 38px 터치 영역으로 유지돼요.
- Discord OAuth2 가 켜져 있으면 **대시보드보다 전체 화면 Discord 로그인 화면이 먼저** 뜨고, `Discord로 로그인` → OAuth2 콜백 → 대시보드로 이어져요. OAuth2 키가 없으면 기존 공개 + 관리자 비밀번호 대시보드가 바로 열려요.
- Discord 로그인 사용자가 음성 채널에 들어가 있으면 `GET /api/status` 의 `user_voice_channel_id` · `user_voice_channel_name` 으로 알려 주고, 드롭다운은 **① 내 음성 채널 → ② 봇 연결 채널 → ③ 직접 고른 채널 → ④ 첫 채널** 순으로 자동 선택하며 `+ 추가` · `채널 입장` 도 내 음성 채널을 먼저 써요.
- 관리자 소식 등록 시 `디스코드에도 알림 보내기`(기본 체크)로 Discord 임베드 알림을 보내고, 실패해도 소식은 저장돼요.

### 🎧 배속 방지 백그라운드 버퍼 (Bot UI 12.0)

재생이 시작되면 `PrebufferedAudioSource` 의 데몬 리더 스레드가 PCM 프레임을 **최대 1.5초(75프레임)** 앞까지 계속 읽어 링 버퍼에 채워 둬요. 와이파이나 ffmpeg 가 0.1~1.5초 멈춰도 `discord.py` 의 20ms 재생 시계가 밀리지 않아, 밀린 프레임을 한꺼번에 몰아 보내던 **갑자기 배속되는 현상**이 생기지 않아요. 버퍼가 잠깐 비면 무음 프레임으로 박자를 지키고, `cleanup()` · EOF · 2초 넘는 정지에서는 스레드를 깔끔하게 정리해요.

### 환경변수 (`.env`)

| 변수 | 기본값 | 설명 |
|---|---|---|
| `WEB_DASHBOARD_ENABLED` | `1` | `0` 이면 웹 대시보드를 끕니다 |
| `WEB_DASHBOARD_HOST` | `127.0.0.1` | `cloudflared` 뒤에서 안전하게 이 폰 안에서만 듣게 해요. 집 와이파이에서 직접 접속하려면 `0.0.0.0` |
| `WEB_DASHBOARD_PORT` | `8080` | 대시보드 포트 |
| `DASHBOARD_PASSWORD` | (비어 있음) | (우선) 관리 페이지 비밀번호를 직접 정할 때 여기에 입력 |
| `WEB_DASHBOARD_PASSWORD` | (비어 있음) | (이전 이름) 같은 역할 — 비워 두면 `.dashboard_secret` 을 읽고, 없으면 랜덤 비밀번호를 자동 생성·저장 |
| `DISCORD_CLIENT_ID` | (비어 있음 · 예: `1555953956918919199`) | (선택) Discord OAuth2 로그인용 앱 Client ID — 앱 `리마인` 의 값 |
| `DISCORD_CLIENT_SECRET` | (비어 있음) | (선택) Discord Developer Portal → OAuth2 → Client Secret. **비밀값 — `.env` 에만 넣고 깃허브에 올리지 마세요** |
| `DISCORD_REDIRECT_URI` | `https://ysb131211.dev/api/auth/callback` | (선택) Discord OAuth2 Redirect URI — Developer Portal → OAuth2 → Redirects 에 같은 주소를 등록해 두세요 |

#### 🔐 Discord OAuth2 로그인 켜기 (Termux · `.env`)

1. Discord Developer Portal → 내 앱 `리마인` → **OAuth2 → Redirects** 에 `https://ysb131211.dev/api/auth/callback` 가 등록돼 있는지 확인
2. **OAuth2 → Client Secret → Reset Secret** 으로 받은 값을 Termux `.env` 에 넣기 (봇 토큰과 별개라 봇이 끊기지 않아요):

```bash
cat >> ~/discord-music-bot-termux/.env <<'EOF'
DISCORD_CLIENT_ID=1555953956918919199
DISCORD_CLIENT_SECRET=여기에_클라이언트_시크릿
DISCORD_REDIRECT_URI=https://ysb131211.dev/api/auth/callback
EOF
EOF
```

3. 봇을 재시작하면 대시보드 `⚙️ 설정` 에 **🔐 Discord 로그인** 버튼이 나타나요. 두 값이 없으면 이 버튼과 안내가 조용히 숨겨지고 기존 공개 + 관리자 비밀번호 모드로 그대로 동작해요. Client Secret 은 어떤 응답 · 화면에도 내보내지 않아요.

> 포트가 이미 쓰이고 있어 대시보드가 안 열려도 **봇 본체는 그대로 실행돼요** (Termux 로그에 경고만 남아요).

### 밖에서 접속 — Cloudflare 무료 터널 (`start_dashboard_tunnel.sh`)

봇이 켜져 있는 Termux에서 아래를 실행하면 `https://....trycloudflare.com` 주소가 바로 나와요.

```bash
pkg install -y cloudflared     # 처음 한 번만 (패키지가 없으면 아래 공식 바이너리 방법)
./start_dashboard_tunnel.sh
```

- 스크립트가 `cloudflared tunnel --url http://127.0.0.1:${WEB_DASHBOARD_PORT:-8080}` 를 실행하고, 출력된 `trycloudflare.com` 주소를 폰/PC 브라우저에서 열면 돼요.
- `cloudflared` 가 없으면 Termux용 설치 안내를 보여 주고 멈춰요. 패키지가 없으면 공식 바이너리를 `$PREFIX/bin/cloudflared` 에 내려받아 쓰면 돼요 (`curl -L -o "$PREFIX/bin/cloudflared" https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-arm64 && chmod +x "$PREFIX/bin/cloudflared"`).
- `trycloudflare.com` 주소는 **임시 주소**라 터널을 끄면 사라지고 다시 열면 새 주소가 나와요. 공개 대시보드는 로그인 없이 열리고, 관리자 기능(폰 상태·재시작·업데이트)은 **비밀번호 로그인**을 해야 볼 수 있어요.
- 멈추려면 터널을 연 Termux에서 `Ctrl+C` (봇은 그대로 돌아요).

**고정 도메인(내 도메인)으로 쓰기** — Cloudflare 에 올려 둔 도메인이 있다면:

```bash
cloudflared tunnel login
cloudflared tunnel create bot-ui-dashboard
cloudflared tunnel route dns bot-ui-dashboard dashboard.example.com
cloudflared tunnel run --url http://127.0.0.1:8080 bot-ui-dashboard
```

---

## 6. 디스코드에서 사용하기

1. 봇이 초대된 서버의 **음성 채널에 들어가기** (봇은 `/재생` 할 때 같은 채널로 자동 입장해요)
2. 채팅창에 `/` 를 치면 명령어 목록이 떠요. 예: `/재생 아이유 좋은날`
3. 재생 메시지 아래 버튼 **⏯️ ⏭️ 🔁 ⏹️ · 🔉 🔊** 로도 조작할 수 있어요.

### 명령어

> 접두사 명령의 기본 기호는 `?` 이며, `.env` 의 `BOT_PREFIX` 값으로 바꿀 수 있어요.
> (Termux는 설치 경로를 `PREFIX` 환경변수에 넣기 때문에 봇은 `PREFIX` 대신 `BOT_PREFIX` 를 사용합니다.)

| 슬래시 명령 | 접두사(`?`) | 설명 |
|---|---|---|
| `/재생 <검색어 또는 URL>` | `?재생 ...` (`?p`, `?play`) | 유튜브 검색 또는 URL로 재생·대기열 추가 |
| `/스킵` | `?스킵` (`?skip`, `?s`) | 현재 곡 건너뛰기 |
| `/일시정지` | `?일시정지` (`?pause`) | 일시정지 |
| `/재개` | `?재개` (`?resume`) | 다시 재생 |
| `/정지` | `?정지` (`?stop`) | 재생 멈추고 대기열 비우기 (채널은 유지) |
| `/대기열` | `?대기열` (`?q`, `?queue`) | 대기열 보기 |
| `/현재곡` | `?현재곡` (`?np`) | 지금 재생 중인 곡 보기 |
| `/반복 [꺼짐/한곡/전체]` | `?반복 [꺼짐/한곡/전체]` | 반복 모드 (인자 빼면 꺼짐 → 한 곡 → 전체 순환) |
| `/볼륨 [0~100]` | `?볼륨 [0~100]` (`?vol`, `?volume`, `?v`) | 볼륨을 0~100% 사이에서 조절 (인자 빼면 현재 볼륨 확인) |
| `/크로스페이드 [0~10]` | `?크로스페이드 [0~10]` (`?crossfade`, `?페이드`) | 곡이 바뀔 때 다음 노래를 미리 겹쳐 부드럽게 전환할 시간 (0~10초 · 기본 3초 · 0 = 끔 · 인자 빼면 현재 설정 확인 · `.bot_status.json` 에 저장되어 재시작 뒤에도 유지) |
| `/셔플` | `?셔플` (`?shuffle`) | 대기열 순서 무작위로 섞기 |
| `/전적 <닉네임#태그>` | `?전적 <닉네임#태그>` (`?lol`, `?롤`, `?opgg`) | OP.GG에서 롤 소환사 전적 조회 (티어·승률·모스트 챔피언·최근 게임, 태그 생략 시 KR1) |
| `/단축어` | `?단축어` (`?shortcut`, `?단축`) | 사용자별 개인 노래 단축어 — `?단축어 설정 N 엔믹스 노래` 로 저장하면 `?N` 한 글자로 바로 재생, 목록은 `?단축어`·`?단축어 목록`, 삭제는 `?단축어 삭제 N` (`?단축어 설정` 만 치면 목록과 사용법, `?단축어 설정 삭제 N`·`?단축어 추가`·`?단축어 제거` 도 돼요). 관리자(서버 `관리자` 또는 `서버 관리` 권한)·봇 주인은 `?단축어 전체` 로 모든 사용자의 단축어를 보고 `?단축어 목록 <@유저 또는 ID>`·`?단축어 설정 <@유저 또는 ID> N 엔믹스 노래`·`?단축어 삭제 <@유저 또는 ID> N` 으로 다른 사람의 단축어를 관리해요 |
| `/끝말잇기 [봇|상태|종료]` | `?끝말잇기 [시작|봇|상태|종료|참여|나가기]` (`?끝말`, `?wordchain`) | 한글 끝말잇기 미니 게임 — 빼면 멀티플레이(5초 모집 뒤 `?참가`로 참여, 같은 사람 연속 금지), `봇`(솔로/1:1)은 봇과 바로 대결, 두음법칙(력→역 등) 허용, **매 턴 8초 제한**·**기회 3번 (3번 틀리면 땡 탈락)**, `상태`·`종료`로 확인·요약 |
| `/참가` | `?참가` (`?참여`, `?join`) | 5초 모집 중인 멀티플레이 끝말잇기에 참가 (게임 시작 뒤에는 다음 판에 `?참가` 안내) |
| `/검색 <검색어>` | `?검색 <검색어>` (`?위키`, `?사전`, `?wiki`) | 한국어 위키백과 문서 요약(최대 4문장) + 웹 검색 결과(DuckDuckGo HTML 상위 3개) + 나무위키·구글 링크 |
| `/상태 [허용|해제|금지]` | `?상태` (`?핑`, `?ping`, `?status`) | 봇 주인·허용된 사용자 전용(공통 허용 목록): 봇 핑·업타임, 마지막 꺼짐, 폰 메모리·저장공간·배터리·온도 확인 (배터리는 termux-api 폴백) — `?상태 허용 [@멘션|ID|보기]`·`?상태 해제 @멘션`·`?상태 금지 @멘션` 으로 허용 관리(봇 주인 전용) |
| `/배터리` | `?배터리` (`?battery`, `?잔량`) | 봇 주인·허용된 사용자 전용(공통 허용 목록): 폰 배터리 잔량·충전 상태·온도 확인 (15% 미만·충전 중이 아니면 빨간색 강조) |
| `/버전` | `?버전` (`?version`, `?ver`) | 현재 Bot UI 버전 표시 (`𝓑𝓸𝓽 𝓤𝓘 *𝟏𝟕.𝟒*`) |
| `/최근업데이트` | `?최근업데이트` (`?패치노트`, `?업데이트내용`, `?changelog` · `?최근 업데이트 내용`) | 최근 업데이트 내용 3개를 커밋 해시 없이 불릿 목록으로 보여 줘요 |
| `/브리핑` | `?브리핑` (`?아침브리핑`, `?날씨`) | 오늘의 춘천 날씨·미세먼지·강원중학교 급식·오늘 시간표·주요 뉴스(Google News 한국 상위 4개) 바로 보기 (`?브리핑 설정 6시`처럼 쓰면 자동 브리핑 설정) |
| `/브리핑설정 [시간|해제]` | `?브리핑설정 [시간|해제]` (`?브리핑채널`, `?브리핑 설정 ...`) | 이 채널을 매일 지정한 시각(기본 07:00 KST)에 자동 아침 브리핑 채널로 설정 (`해제`/`off` 로 끄기 · 예: `?브리핑설정 6시`, `?브리핑 설정 6시 30분`, `?브리핑설정 07:20`) |
| `/급식` | `?급식` (`?점심`, `?메뉴`) | 강원중학교 오늘 급식만 확인 (점심, 메뉴) — 날씨·미세먼지·뉴스 없이 급식 메뉴만 보여 주고, 좋아할 만한 메뉴에는 `★` 표시를 붙여요 |
| `/시간표 [오늘|어제|내일]` | `?시간표 [오늘|어제|내일]` (`?수업`) | 강원중학교 오늘·어제·내일 시간표 확인 (기본 오늘, `?시간표 어제`로 어제, `?시간표 내일`로 내일 시간표) — 1교시부터 과목만 깔끔하게 보여 줘요 |
| `/업데이트` | `?업데이트` (`?업뎃`, `?update`) | 봇 주인 전용(허용 지정 사용자 포함): 깃허브에서 최신 코드를 받아 `%` 진행률 바로 보여 주고 봇 재시작 — `?업데이트 허용 @유저`·`?업데이트 해제 @유저`·`?업데이트 금지 @유저` 로 허용 관리도 돼요 |
| `/업데이트허용 [@멘션|ID]` | `?업데이트허용 [@멘션|ID]` (`?업뎃허용`, `?상태허용`, `?allowupdate` · `?업데이트 허용 [@멘션|ID|보기]`·`?업데이트 허용 보기`·`?업데이트 허용 목록`·`?상태 허용 [@멘션|ID|보기]`·`?상태허용 보기`) | 봇 주인 전용: `?업데이트`·`?재시작`·`?상태`·`?배터리` 공통 허용 사용자 추가·목록 보기 (인자 없거나 `보기`·`목록`·`list` 면 봇 주인 + 허용 목록 보기 · `.update_allowed_users.json` 에 저장) |
| `/업데이트해제 <@멘션|ID>` | `?업데이트해제 <@멘션|ID>` (`?업데이트금지`, `?업뎃해제`, `?업뎃금지`, `?상태해제`, `?상태금지`, `?revokeupdate` · `?업데이트 해제/금지 @멘션` · `?상태 해제/금지 @멘션`) | 봇 주인 전용: `?업데이트`·`?재시작`·`?상태`·`?배터리` 공통 허용 목록에서 사용자 빼기 |
| `/재시작` | `?재시작` (`?restart`, `?리스타트`, `?리부트`) | 봇 주인 전용(허용 지정 사용자 포함): 깃허브에서 새 코드를 받지 않고 봇만 재시작 (`?업데이트` 와 같은 권한 · 다른 사람이 쓰면 `봇 주인만 사용할 수 있는 명령어예요.`) |
| `/입장` | `?입장` (`?들어와`, `?소환`) | 누구나: 봇을 내가 들어가 있는 음성 채널로 부르기 (음성 채널에 없으면 안내 · 이미 같은 채널이면 `이미 같은 음성 채널에 있어요.` · 다른 채널이면 그 채널로 이동) |
| `/나가기` | `?나가기` (`?leave`) | 음성 채널에서 나가기 |
| `/도움말 [음악|기능]` | `?도움말 [음악|기능]` (`?help`, `?h`, `?명령어`) | 명령어 목록 보기 — **음악**·**기능** 탭 버튼으로 바로 전환 (빼면 음악, `?도움말 기능`처럼 인자로 시작 탭 선택) |

> `?전적 Hide on bush` 처럼 `#태그`를 빼면 KR1로 조회해요. 닉네임에 띄어쓰기가 있어도 그대로 입력하면 돼요.
> `?단축어 설정 N 엔믹스 노래` 처럼 저장하면 `?N` 한 글자로 그 노래·플레이리스트를 바로 재생해요. 단축어는 **사람마다 개인 전용**이라 같은 서버의 다른 사람이 `?N` 을 자기 노래로 따로 설정해도 서로 겹치지 않고, 봇이 있는 다른 서버에서도 `?N` 이 내 단축어로 동작해요. `?단축어` 또는 `?단축어 목록` 으로 내 단축어 보기, `?단축어 설정` 만 치면 목록과 사용법, `?단축어 삭제 N`(별칭 `?단축어 제거`, `?단축어 설정 삭제 N`)으로 삭제, `?단축어 추가 N 검색어` 도 `설정` 과 같아요. 사용자별 단축어는 `.shortcuts.json` 에 저장되고, 이미 있는 명령어·별칭(`재생`, `p`, `vol` 등)은 단축어 이름으로 쓸 수 없어요. 단축어 조회는 위키·웹 단축 검색(`?단어`)보다 먼저 확인해서 한 글자 이름도 위키 검색에 가로채이지 않아요.
> 관리자(서버 `관리자`(`administrator`) 또는 `서버 관리`(`manage_guild`) 권한)와 봇 주인은 모든 사용자의 단축어를 제어할 수 있어요 — `?단축어 전체`(별칭 `all`)로 저장된 모든 사용자의 단축어를 한눈에 보고, `?단축어 목록 <@유저|ID>`, `?단축어 설정 <@유저|ID> <이름> <검색어|URL>`, `?단축어 삭제 <@유저|ID> <이름>`(또는 `?단축어 설정 삭제 <@유저|ID> <이름>`)처럼 멘션(`<@유저>`)이나 15~22자리 숫자 사용자 ID 를 앞에 붙여 다른 사람의 단축어를 조회·설정·삭제해요. 일반 사용자가 `?단축어 전체` 를 부르면 `관리자만 사용할 수 있어요.`, 다른 사람을 지정하면 `관리자만 다른 사람의 단축어를 관리할 수 있어요.` 라고 답해요. 대상 없는 `?단축어 ...` 명령과 `?N` 단축 재생은 기존처럼 내 단축어를 그대로 사용해요. 관리자 제어 결과(전체 목록·다른 사람의 목록·설정·삭제 응답과 오류 안내)는 채널에 올리지 않고 관리자 본인에게만 보내요 — 슬래시 명령(`/단축어`)은 나만 보기(`ephemeral`), 접두사 명령(`?단축어`)은 DM 으로 보내고, DM 이 막혀 있으면 채널에 대신 올리지 않고 조용히 넘어가요. 다른 사람의 단축어를 다룰 때는 멘션 알림도 꺼요(`allowed_mentions=none`).
> `?끝말잇기`(또는 `?끝말잇기 시작`)를 치면 이 채널에서 **멀티플레이 끝말잇기**가 5초 모집으로 열려요 — `끝말잇기 모집 중! 5초 안에 ?참가...` 메시지 뒤 5초 안에 `?참가`(또는 `?참여`, `?끝말잇기 참여`)를 누르면 참가하고, 5초가 지나면 참가자 명단과 함께 첫 단어·다음 시작 글자가 공개돼요. 참가자만 채팅 단어가 턴으로 들어가고, 참가하지 않은 사람의 채팅은 평소처럼 지나가요. 같은 사람이 연달아 두 번 칠 수 없고, 매 턴 **8초 제한**이 있어 8초 안에 단어를 이어 가지 못하면 `시간 초과! 8초 안에 이어가지 못해 게임이 끝났어요.` 로 게임이 끝나요. 이미 쓴 단어·앞 단어의 마지막 글자(두음법칙 포함, 예: 력→역·리→이·녀→여)로 시작하지 않는 단어·2글자 미만이나 한글이 아닌 단어·사전에 없는 단어는 `❌` 반응과 한 줄 안내(`남은 기회 2/3` 등)가 붙고 **기회 3번** 중 한 번을 써요 — 세 번까지는 계속할 수 있고(턴 타이머는 그대로 흘러가요), 세 번째 틀리면 탈락해요(멀티에서 남은 참가자가 1명이면 그 사람이 승리, 2명 이상이면 게임이 계속되고 8초 타이머가 다시 시작돼요. 단, 위키백과 응답 타임아웃 같은 네트워크 오류나 연속 입력·참가자가 아닌 사람은 기회를 깎거나 탈락시키지 않아요). `?끝말잇기 봇`(별칭 `솔로`, `1:1`)은 5초 기다림 없이 시작한 사람과 봇이 바로 1:1로 번갈아 치고, 받아들인 단어에는 `✅` 반응이 붙어요. 내장 일상 명사 사전(약 670개)에 있으면 바로 통과하고, 없는 단어는 한국어 위키백과 REST 요약으로 확인한 뒤 404면 검색 API로 한 번 더 확인해 `사과주스`(사과 주스)·`불닭볶음면`(불닭 볶음면)·`텐코시부키`(텐코 시부키)처럼 띄어쓰기가 달라도 실제로 쓰이는 낱말이면 통과하고, 상관없는 검색 결과뿐이면 탈락해요(네트워크 실패 시 턴을 뺏지 않고 잠시 후 다시 시도하라고 안내). `?끝말잇기 상태`는 현재 단어·다음 시작 글자·이어간 횟수·마지막 플레이어·참가자 수·남은 기회를, `?끝말잇기 종료`는 모드·이어간 횟수·마지막 단어·사용 단어 수 요약을 보여 줘요. `?끝말잇기 나가기`로 참가를 뺄 수 있고, 마지막 참가자가 나가면 게임이 끝나요.
> `?검색 리센느` 처럼 위키백과에서 문서를 찾아 최대 4문장 요약과 나무위키·구글 링크를 보여 주고, DuckDuckGo HTML 검색(API 키 불필요)에서 상위 3개 웹 검색 결과를 함께 붙여요. 위키백과 문서가 없으면 DuckDuckGo 이미지 검색에서 대표 사진(썸네일)을 함께 붙이고, 웹 검색 결과를 최대 4문장으로 깔끔하게 요약해 보여 주고, 둘 다 없으면 나무위키·구글 검색 링크를 안내해요. `?단어` 처럼 명령어 없이 `?` 뒤에 검색어만 붙여도(`?리센느`, `?아이유`) 위키백과에서 자동으로 찾아요. 위키백과에 있으면 빠르게 위키 요약을 보여 주고, 일치하는 문서가 없으면 DuckDuckGo 웹 검색 상위 3개 결과와 대표 사진(썸네일)으로 이어서 찾아요. 위키백과·웹 검색 둘 다 결과가 없거나 `?ㅋㅋ`·`?ㅇㅇ`·`?ㅎㅎ` 같은 자모 추임새, 한 글자, 숫자·기호·URL 입력이면 조용히 넘어가요.
> `?최근 업데이트 내용`(별칭 `?최근업데이트`, `?최근 업데이트`, `?패치노트`, `?업데이트내용`, `?changelog`)은 봇 폴더에서 `git log -n 3 --pretty=format:%s%x1f%b%x1e` 로 최근 커밋 제목 3개를 커밋 해시 없이 읽어 `- 제목` 불릿으로 깔끔하게 보여 줘요. 커밋 본문에 `사유: ...` 줄이 있으면 제목 아래 두 칸 들여쓴 `  사유: ...` 줄로 함께 보여 주고, 없으면 제목만 보여 줘요. 띄어쓰기가 달라도(`?최근 업데이트 내용`, `?최근업데이트 내용`) 똑같이 동작하고 위키·웹 검색으로 넘어가지 않아요. git 로그를 읽지 못하면 `최근 업데이트 내역을 불러오지 못했어요.` 라고 답해요.
> `ytsearch5:검색어` 처럼 입력하면 검색 결과 최대 5곡을 한 번에 대기열에 넣을 수 있어요.
> 플레이리스트 URL은 재생목록의 모든 곡을 한 번에 대기열에 넣어요 (무한 Mix를 막기 위해 최대 100곡까지).
> 목록은 가벼운 정보만 먼저 불러오고, 실제 오디오 주소는 곡을 재생하기 직전에 하나씩 가져와서 폰 부담을 줄입니다. 검색어 재생도 제목·길이·영상 주소만 먼저 빠르게 확인하고, 포맷은 파이프 재생에서 한 번만 풀어 바로 반응합니다.
> `?상태`는 봇이 30초마다 `.bot_status.json` 에 생존 시각을 기록해, 다음에 켰을 때 얼마나 꺼져 있었는지(`이전 꺼짐`)도 보여 줘요.
> `?상태` 의 배터리 항목은 `/sys/class/power_supply/battery` 를 먼저 읽고, 못 읽으면 `termux-battery-status`(Termux:API) JSON의 `percentage`·`status`·`temperature` 로 대신 채워요. 배터리가 15% 미만이고 충전 중이 아니면 서버 채팅에 한 번 자동으로 알려요. `?배터리` 는 잔량·충전 상태·온도만 한 줄로 보여 주고, 15% 미만이라 부족하면 빨간색으로 강조해요. `?상태`·`?핑`·`?ping`·`?status`·`/상태` 와 `?배터리`·`?battery`·`?잔량`·`/배터리` 는 봇 주인과 공통 허용 목록에 있는 사용자만 쓸 수 있고, 다른 사람이 부르면 `봇 주인만 사용할 수 있는 명령어예요.` 라고 답해요. `?상태 허용`·`?상태허용`·`?상태 허용 보기`·`?상태허용 보기` 는 같은 공통 허용 목록을 보여 주고, `?상태 허용 @멘션`·`?상태 해제 @멘션`·`?상태 금지 @멘션` 으로 추가·해제할 수 있어요(모두 봇 주인 전용).
> `?브리핑설정`을 하면 매일 07:00(KST)에 그 채널로 춘천 날씨·미세먼지·강원중학교 급식·주요 뉴스 브리핑을 자동으로 보내 줘요. 주요 뉴스는 Google News 한국 RSS(`https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko`)에서 상위 4개 기사를 읽어 와 `1. [제목](링크)` 형태로 보여 주고(필드가 1000자를 넘지 않게 링크가 긴 기사는 제목만 표시), 뉴스만 실패해도 나머지 섹션은 그대로 보내요. 새 외부 패키지 없이 파이썬 표준 라이브러리 `xml.etree.ElementTree`로 XML을 파싱해요. `?브리핑설정 6시`, `?브리핑설정 6시 30분`, `?브리핑설정 07:20`, `?브리핑 설정 6시 30분`처럼 시각을 함께 쓰면 그 채널의 브리핑 시각이 바뀌고, `?브리핑설정 해제`로 끌 수 있어요. (`오전 6시`, `오후 1시`, `13시`, `6시30분` 같은 표기도 돼요) 서버별 채널과 시각(`hour`·`minute`) 설정은 `.briefing_config.json` 에 저장되고, 하루에 한 번만 보내도록 마지막 발송 날짜도 함께 기록해요. `.env` 의 `BRIEFING_CHANNEL_ID` 로 기본 발송 채널을 지정할 수 있고, `BRIEFING_HOUR`·`BRIEFING_MINUTE`·`WEATHER_CITY_NAME`·`NEIS_OFFICE_CODE`·`NEIS_SCHOOL_CODE`·`SCHOOL_NAME`·`SCHOOL_GRADE`·`SCHOOL_CLASS`·`NEIS_API_KEY` 로 세부 값을 바꿀 수 있어요. (Open-Meteo·NEIS API 모두 키 없이 동작해요)
> `?시간표`는 `어제`·`내일` 옵션으로 전날·다음 날 시간표를 볼 수 있어요(기본은 오늘). `kschoolinfo.com` 시간표 API(키 없이 7교시 전체)를 먼저 쓰고, 실패하면 NEIS `misTimetable` 로 대체해요. 학년·반은 `.env` 의 `SCHOOL_GRADE`(기본 1)·`SCHOOL_CLASS`(기본 2)로 바꾸고, NEIS 대체 조회에 키가 필요하면 `NEIS_API_KEY` 를 넣어요. `?브리핑` 에도 `오늘 시간표 (1학년 2반)` 필드가 들어가고, 주말·방학·휴교일이면 `등록된 시간표가 없어요.`, 조회에 실패하면 `시간표를 불러오지 못했어요.` 만 그 필드에 표시해요.
> `?업데이트`(별칭 `?업뎃`, `?update`)는 봇 주인 전용이에요. 봇 토큰 계정의 주인(또는 `.env` 의 `BOT_OWNER_ID`)만 쓸 수 있고, 여기에 더해 봇 주인이 `?업데이트허용 @멘션`(별칭 `?업뎃허용`, `?상태허용`, `?allowupdate` · 숫자 사용자 ID 도 가능 · 인자 없거나 `보기`·`목록`·`list` 면 허용 목록 보기)으로 지정한 사람이나 `.env` 의 `UPDATE_ALLOWED_IDS`(쉼표 구분)에 넣은 사람도 `?업데이트`·`?재시작`·`?상태`·`?배터리` 를 쓸 수 있어요. 다른 사람이 부르면 `봇 주인만 사용할 수 있는 명령어예요.` 라고 답해요. 허용 목록은 `.update_allowed_users.json` 에 저장되고(재시작 없이 바로 반영), `?업데이트해제 @멘션`(별칭 `?업데이트금지`, `?업뎃해제`, `?업뎃금지`, `?상태해제`, `?상태금지`, `?revokeupdate` · `?업데이트 해제 @멘션`·`?업데이트 금지 @멘션`·`?상태 해제 @멘션`·`?상태 금지 @멘션` 도 같아요)으로 바로 뺄 수 있어요. `?업데이트허용`·`?업데이트해제`·`?업데이트금지`·`?상태허용`·`?상태해제`·`?상태금지`·`?상태 허용/해제/금지` 는 봇 주인만 쓸 수 있고(허용된 사람은 다른 사람을 추가·해제할 수 없어요), 이 공통 허용은 `?업데이트`·`?재시작`·`?상태`·`?배터리` 에 함께 적용되고 단축어 전체 관리 같은 다른 주인·관리자 권한에는 영향이 없어요. 봇 폴더에서 `git fetch --progress origin` 로 새 커밋을 받으며 `업데이트를 진행합니다.` 멘트와 `[███░░░░░] 40%` 같은 진행률 바를 메시지로 계속 보여 줘요 (디스코드 제한을 피하려고 진행률이 5% 이상 오르거나 단계가 바뀔 때만 0.5초 간격으로 수정). fetch stderr 의 모든 진행 단계를 실시간으로 반영해 `Enumerating objects` 0~5% → `Counting objects` 5~15% → `Compressing objects` 15~30% → `Receiving objects` 30~75% → `Resolving deltas` 75~85% 로 이어지고, `git merge --ff-only FETCH_HEAD` 는 `85% 병합 중`, 재시작 준비는 `95% 재시작 준비 중` 으로 보여 준 뒤 `100% 완료` 로 끝내요. 받은 커밋이 없으면(`HEAD` == `FETCH_HEAD`) `이미 최신 버전이에요.` 라고 끝내고, 새 커밋이 있으면 merge 전 `git rev-parse HEAD` 로 이전 HEAD 를 기억해 두고 `git merge --ff-only FETCH_HEAD` 로 적용한 뒤, 이전 HEAD..HEAD 의 새 커밋 제목만(`git log --format=%s%x1f%b%x1e --no-merges 이전HEAD..HEAD`) 완료 메시지의 `업데이트 내용` 으로 최대 5개(`...외 N건`) 보여 주고(커밋 해시 없이, `요약: 자세한 설명` 꼴이면 요약만, 본문에 `사유: ...` 줄이 있으면 제목 아래 `  사유: ...` 줄로 함께 표시) 정상 종료 표시(`.bot_status.json`)를 남기고 `os.execv` 로 봇을 다시 실행해요. git 오류·시간 초과면 짧은 오류만 보여 주고 재시작하지 않아요.

### 버튼 UI

| 버튼 | 동작 |
|---|---|
| ⏯️ 일시정지/재개 | 재생 중이면 일시정지, 멈춰 있으면 다시 재생 |
| ⏭️ 스킵 | 현재 곡 건너뛰기 |
| 🔁 반복 | 반복 모드 순환 (꺼짐 → 한 곡 → 전체) |
| ⏹️ 정지 | 재생 멈추고 대기열 비우기 |
| 🔉 -10% | 볼륨을 10% 내리기 (0% 밑으로는 내려가지 않음) |
| 🔊 +10% | 볼륨을 10% 올리기 (100% 위로는 올라가지 않음) |

---

## 7. 자주 나는 문제

- **`PyNaCl` / `libopus` 빌드 오류**: `pkg install -y python-pynacl` 후 `SODIUM_INSTALL=system pip install --no-cache-dir -r requirements.txt` 다시 실행
- **`ffmpeg: not found`**: `pkg install -y ffmpeg`
- **슬래시 명령어가 안 보여요**: 전역 동기화는 최대 1시간 걸릴 수 있어요. 빨리 쓰려면 `.env` 에 `GUILD_ID=서버ID`(숫자)를 넣고 `python bot.py` 다시 실행
  - 서버 ID 복사: 디스코드 설정 → 고급 → **개발자 모드** 켜기 → 서버 우클릭 → **서버 ID 복사**
- **`Message Content Intent` 오류 / `?명령` 무반응**: Developer Portal > Bot > Privileged Gateway Intents 에서 **Message Content Intent** 가 켜져 있는지 확인
- **유튜브가 "Sign in to confirm you're not a bot" 오류를 내요**:
  1. `pip install -U yt-dlp` 로 업데이트 후 다시 시도
  2. `pkg install -y nodejs` 설치 후 재시도
  3. 그래도 안 되면 유튜브 로그인 상태에서 만든 `cookies.txt` 를 폰에 두고 `.env` 에 `YTDL_COOKIES_FILE=/sdcard/Download/cookies.txt` 추가
- **`Requested format is not available` / `Only images are available` 오류가 나요**: 유튜브가 오디오 포맷을 막았을 때 나는 오류예요. 봇은 `android` → `web_embedded` → `web_safari` 클라이언트를 바꿔 가며 조용히 자동으로 다시 시도하고(중간 실패는 Termux 로그에만 남아요), 그래도 안 되면 임시 파일로 한 번 더 시도해요. 모두 실패해 건너뛸 때만 디스코드에 `재생 중 문제가 생겨 다음 곡으로 넘어갔어요.` 한 줄을 보내요. 그래도 막히면 Termux에서 한 줄만 실행해 주세요:
  ```bash
  pip install -U "yt-dlp[default]" && pkg install -y nodejs
  ```
  (`nodejs` 는 선택이지만 있으면 봇이 `--js-runtimes node` 를 자동으로 붙여요. 없어도 봇은 그대로 동작해요.)
- **재생이 끊기거나 배속이 들쭉날쭉해요**: 재생을 시작하기 전에 **0.6초(30프레임) 선버퍼링**으로 PCM을 미리 채워 두어, yt-dlp 첫 연결이 느려 곡 시작이 배속되는 현상과 와이파이가 잠깐 끊기는 순간을 흡수해요. 파이프 버퍼(`--buffer-size 64K` · 64KB)도 들어 있고, 최신 Termux ffmpeg와 충돌하던 `-thread_queue_size` 입력 옵션과 곡 초반 배속을 일으키던 `aresample=async=1:first_pts=0` 필터는 제거했어요. 그래도 심하면 화면 꺼짐 방지·배터리 최적화 예외 설정과 인터넷 상태를 확인해 주세요.
- **화면을 끄면 봇이 멈춰요**: `termux-wake-lock` 실행 + 배터리 최적화 예외 설정 확인
- **토큰을 바꾸고 싶어요**: Developer Portal > Bot > **Reset Token** 으로 새 토큰을 받아 `.env` 의 `DISCORD_TOKEN` 만 바꾸고 다시 실행
- **봇을 다른 서버에서도 쓰고 싶어요**: 2단계의 초대 URL로 그 서버에 다시 초대하면 돼요 (서버별 대기열은 따로 관리됩니다)

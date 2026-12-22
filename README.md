# 🎵 폰용 디스코드 노래봇 (Termux)

남는 안드로이드 폰에서 **Termux**로 돌리는 가벼운 유튜브 노래봇입니다.
Java/Lavalink 없이 **Python + discord.py[voice] + yt-dlp + ffmpeg** 만으로 동작해서 RAM과 배터리를 아껴요.

## 폴더 구성

| 파일 | 역할 |
|---|---|
| `bot.py` | 봇 본체 (슬래시 명령 + `?` 접두사 명령 + 버튼 UI) |
| `VERSION` | Bot UI 버전 (현재 `6.2` — 자잘한 패치 +0.1(.3까지), 큰 기능·신규 기능 업데이트 +1.0) |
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
  - `python`, `ffmpeg`, `git`, `clang`, `make`, `libsodium`, `libffi`, `openssl` 설치
  - `python-pynacl` 설치 시도 + `SODIUM_INSTALL=system pip install --no-cache-dir -r requirements.txt`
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
- `termux-wake-lock` 은 화면을 꺼도 봇이 계속 돌게 해 줘요. (Termux 알림창의 **Acquire wakelock** 버튼을 눌러도 됩니다)
- 끄려면 Termux에서 `Ctrl+C` (끈 뒤 `termux-wake-unlock` 으로 웨이크락 해제)
- 다음부터 켤 때는:

```bash
cd ~/storage/downloads/discord-music-bot-termux
termux-wake-lock
python bot.py
```

> 💡 폰 설정 → 앱 → Termux → 배터리 → **제한 없음(최적화 예외)** 으로 해 두면 화면을 꺼도 잘 안 꺼져요.

---

## Bot UI 버전과 시작 환영 메시지

- 봇 이름은 **Bot UI** 이고 현재 버전은 `VERSION` 파일에 적혀 있어요 (`6.2`).
- 버전 규칙: 자잘한 패치는 `0.1`씩 올려요 (`X.0 → X.1 → X.2 → X.3 → (X+1).0`). `.3` 다음 자잘한 패치는 다음 메이저 `(X+1).0` 으로 넘어가고, 큰 기능·신규 기능 업데이트는 `1.0`씩 올려요 (`6.0 → 7.0 → 8.0`).
- 봇을 켜면 Discord에 `환영합니다 𝓑𝓸𝓽 𝓤𝓘 *𝟔.𝟐*` 메시지를 프로세스당 한 번 보내요. (게이트웨이 재연결 때는 다시 보내지 않아요)
- 보낼 채널은 `WELCOME_CHANNEL_ID` → 마지막 `?업데이트` 를 실행한 채널 → 아침 브리핑 채널 순으로 고르고, 모두 없으면 조용히 건너뜁니다.
- `?상태` 와 `?도움말` 에도 `Bot UI 6.2` 이 표시돼요.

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
| `/셔플` | `?셔플` (`?shuffle`) | 대기열 순서 무작위로 섞기 |
| `/전적 <닉네임#태그>` | `?전적 <닉네임#태그>` (`?lol`, `?롤`, `?opgg`) | OP.GG에서 롤 소환사 전적 조회 (티어·승률·모스트 챔피언·최근 게임, 태그 생략 시 KR1) |
| `/검색 <검색어>` | `?검색 <검색어>` (`?위키`, `?사전`, `?wiki`) | 한국어 위키백과 문서 요약(최대 4문장) + 웹 검색 결과(DuckDuckGo HTML 상위 3개) + 나무위키·구글 링크 |
| `/상태` | `?상태` (`?핑`, `?ping`, `?status`) | 봇 핑·업타임, 마지막 꺼짐, 폰 메모리·저장공간·배터리·온도 확인 |
| `/버전` | `?버전` (`?version`, `?ver`) | 현재 Bot UI 버전 표시 (`𝓑𝓸𝓽 𝓤𝓘 *𝟔.𝟐*`) |
| `/브리핑` | `?브리핑` (`?아침브리핑`, `?날씨`) | 오늘의 춘천 날씨·미세먼지·강원중학교 급식·오늘 시간표·주요 뉴스(Google News 한국 상위 4개) 바로 보기 (`?브리핑 설정 6시`처럼 쓰면 자동 브리핑 설정) |
| `/브리핑설정 [시간|해제]` | `?브리핑설정 [시간|해제]` (`?브리핑채널`, `?브리핑 설정 ...`) | 이 채널을 매일 지정한 시각(기본 07:00 KST)에 자동 아침 브리핑 채널로 설정 (`해제`/`off` 로 끄기 · 예: `?브리핑설정 6시`, `?브리핑 설정 6시 30분`, `?브리핑설정 07:20`) |
| `/급식` | `?급식` (`?점심`, `?메뉴`) | 강원중학교 오늘 급식만 확인 (점심, 메뉴) — 날씨·미세먼지·뉴스 없이 급식 메뉴만 보여 주고, 좋아할 만한 메뉴에는 `★` 표시를 붙여요 |
| `/시간표 [오늘|내일]` | `?시간표 [오늘|내일]` (`?수업`) | 강원중학교 오늘·내일 시간표 확인 (기본 오늘, `?시간표 내일`로 내일 시간표) — 1교시부터 과목만 깔끔하게 보여 줘요 |
| `/업데이트` | `?업데이트` (`?업뎃`, `?update`) | 봇 주인 전용: 깃허브에서 최신 코드를 받아 `%` 진행률 바로 보여 주고 봇 재시작 |
| `/나가기` | `?나가기` (`?leave`) | 음성 채널에서 나가기 |
| `/도움말` | `?도움말` (`?help`) | 명령어 목록 보기 |

> `?전적 Hide on bush` 처럼 `#태그`를 빼면 KR1로 조회해요. 닉네임에 띄어쓰기가 있어도 그대로 입력하면 돼요.
> `?검색 리센느` 처럼 위키백과에서 문서를 찾아 최대 4문장 요약과 나무위키·구글 링크를 보여 주고, DuckDuckGo HTML 검색(API 키 불필요)에서 상위 3개 웹 검색 결과를 함께 붙여요. 위키백과 문서가 없으면 DuckDuckGo 이미지 검색에서 대표 사진(썸네일)을 함께 붙이고, 웹 검색 결과를 최대 4문장으로 깔끔하게 요약해 보여 주고, 둘 다 없으면 나무위키·구글 검색 링크를 안내해요. `?단어` 처럼 명령어 없이 `?` 뒤에 검색어만 붙여도(`?리센느`, `?아이유`) 위키백과에서 자동으로 찾아요. 위키백과에 있으면 빠르게 위키 요약을 보여 주고, 일치하는 문서가 없으면 DuckDuckGo 웹 검색 상위 3개 결과와 대표 사진(썸네일)으로 이어서 찾아요. 위키백과·웹 검색 둘 다 결과가 없거나 `?ㅋㅋ`·`?ㅇㅇ`·`?ㅎㅎ` 같은 자모 추임새, 한 글자, 숫자·기호·URL 입력이면 조용히 넘어가요.
> `ytsearch5:검색어` 처럼 입력하면 검색 결과 최대 5곡을 한 번에 대기열에 넣을 수 있어요.
> 플레이리스트 URL은 재생목록의 모든 곡을 한 번에 대기열에 넣어요 (무한 Mix를 막기 위해 최대 100곡까지).
> 목록은 가벼운 정보만 먼저 불러오고, 실제 오디오 주소는 곡을 재생하기 직전에 하나씩 가져와서 폰 부담을 줄입니다.
> `?상태`는 봇이 30초마다 `.bot_status.json` 에 생존 시각을 기록해, 다음에 켰을 때 얼마나 꺼져 있었는지(`이전 꺼짐`)도 보여 줘요.
> `?브리핑설정`을 하면 매일 07:00(KST)에 그 채널로 춘천 날씨·미세먼지·강원중학교 급식·주요 뉴스 브리핑을 자동으로 보내 줘요. 주요 뉴스는 Google News 한국 RSS(`https://news.google.com/rss?hl=ko&gl=KR&ceid=KR:ko`)에서 상위 4개 기사를 읽어 와 `1. [제목](링크)` 형태로 보여 주고(필드가 1000자를 넘지 않게 링크가 긴 기사는 제목만 표시), 뉴스만 실패해도 나머지 섹션은 그대로 보내요. 새 외부 패키지 없이 파이썬 표준 라이브러리 `xml.etree.ElementTree`로 XML을 파싱해요. `?브리핑설정 6시`, `?브리핑설정 6시 30분`, `?브리핑설정 07:20`, `?브리핑 설정 6시 30분`처럼 시각을 함께 쓰면 그 채널의 브리핑 시각이 바뀌고, `?브리핑설정 해제`로 끌 수 있어요. (`오전 6시`, `오후 1시`, `13시`, `6시30분` 같은 표기도 돼요) 서버별 채널과 시각(`hour`·`minute`) 설정은 `.briefing_config.json` 에 저장되고, 하루에 한 번만 보내도록 마지막 발송 날짜도 함께 기록해요. `.env` 의 `BRIEFING_CHANNEL_ID` 로 기본 발송 채널을 지정할 수 있고, `BRIEFING_HOUR`·`BRIEFING_MINUTE`·`WEATHER_CITY_NAME`·`NEIS_OFFICE_CODE`·`NEIS_SCHOOL_CODE`·`SCHOOL_NAME`·`SCHOOL_GRADE`·`SCHOOL_CLASS`·`NEIS_API_KEY` 로 세부 값을 바꿀 수 있어요. (Open-Meteo·NEIS API 모두 키 없이 동작해요)
> `?시간표`는 `kschoolinfo.com` 시간표 API(키 없이 7교시 전체)를 먼저 쓰고, 실패하면 NEIS `misTimetable` 로 대체해요. 학년·반은 `.env` 의 `SCHOOL_GRADE`(기본 1)·`SCHOOL_CLASS`(기본 2)로 바꾸고, NEIS 대체 조회에 키가 필요하면 `NEIS_API_KEY` 를 넣어요. `?브리핑` 에도 `오늘 시간표 (1학년 2반)` 필드가 들어가고, 주말·방학·휴교일이면 `등록된 시간표가 없어요.`, 조회에 실패하면 `시간표를 불러오지 못했어요.` 만 그 필드에 표시해요.
> `?업데이트`(별칭 `?업뎃`, `?update`)는 봇 주인 전용이에요. 봇 토큰 계정의 주인(또는 `.env` 의 `BOT_OWNER_ID`)만 쓸 수 있고, 다른 사람이 부르면 `봇 주인만 사용할 수 있는 명령어예요.` 라고 답해요. 봇 폴더에서 `git fetch --progress origin` 로 새 커밋을 받으며 `업데이트를 진행합니다.` 멘트와 `[███░░░░░] 40%` 같은 진행률 바를 메시지로 계속 보여 줘요 (디스코드 제한을 피하려고 진행률이 10% 이상 오르거나 단계가 바뀔 때만 0.8초 간격으로 수정). 받은 커밋이 없으면(`HEAD` == `FETCH_HEAD`) `이미 최신 버전이에요.` 라고 끝내고, 새 커밋이 있으면 merge 전 `git rev-parse HEAD` 로 이전 HEAD 를 기억해 두고 `git merge --ff-only FETCH_HEAD` 로 적용한 뒤, 이전 HEAD..HEAD 의 새 커밋 제목만(`git log --format=%s --no-merges 이전HEAD..HEAD`) 완료 메시지의 `업데이트 내용` 으로 최대 5줄(`...외 N건`) 보여 주고(커밋 해시 없이, `요약: 자세한 설명` 꼴이면 요약만) 정상 종료 표시(`.bot_status.json`)를 남기고 `os.execv` 로 봇을 다시 실행해요. git 오류·시간 초과면 짧은 오류만 보여 주고 재시작하지 않아요.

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
- **화면을 끄면 봇이 멈춰요**: `termux-wake-lock` 실행 + 배터리 최적화 예외 설정 확인
- **토큰을 바꾸고 싶어요**: Developer Portal > Bot > **Reset Token** 으로 새 토큰을 받아 `.env` 의 `DISCORD_TOKEN` 만 바꾸고 다시 실행
- **봇을 다른 서버에서도 쓰고 싶어요**: 2단계의 초대 URL로 그 서버에 다시 초대하면 돼요 (서버별 대기열은 따로 관리됩니다)

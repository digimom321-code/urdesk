# URDesk 사용 설명서

처음이라면 [설치](#install) → [5분 데모 체험](#demo) → [첫 실행](#first) → [큐 작성](#queue) → [실행](#resume) 순서로 진행하세요.

[화면 읽기](#dashboard) · [사이트 설정](#sites) · [자격 증명](#credentials) · [MCP](#mcp) · [결과 해석](#ledger) · [FAQ](#faq) · [보안](#security) · [Skydive 브리지](#skydive) · [이슈 양식](#issue)

## 0. 한눈에 보는 동작

```text
Windows 트레이 ─┬─ 계정 관리 ─┬─ 사이트 설정 ── sites.yaml
                │             └─ 자격 증명 ─── Windows 자격 증명 관리자
                ├─ 세션 갱신 ─── 사이트 엔진 ── 전용 Chrome 프로필
                │                   │
                └─ 큐 실행·중지 ─┐  │ 허용된 기관 경로
CLI ────────────────────────────┼──┴─ 수집 엔진 ── OpenAlex 등 공개 원문 조회
MCP 클라이언트 ─ stdio ─ harvest ┘        │
                                      ├─ 검증한 PDF와 보고서 → out/
                                      └─ 원장과 세션 상태 ──→ state/
                                                │
                         대시보드 ← 최신 상태 요약 ┴→ CLI / MCP status
```

트레이가 대시보드 서버를 실행합니다. CLI와 MCP는 같은 작업 폴더의 설정과 원장을 직접 읽으므로 트레이를 닫아도 `status`를 호출할 수 있습니다. 로그인과 원문 검색을 실행하면 사이트 또는 외부 서비스로 요청을 보냅니다.

> 화면 예시 · [트레이 메뉴](SCREENSHOTS/tray.png)와 [수집 현황](SCREENSHOTS/dashboard.png)

<a id="install"></a>

## 1. 설치

### 1.1 Python과 Git 준비

Windows 10 이상에서 Python 3.11 이상과 Git을 설치합니다. Python 설치 시 실행기(py)를 포함합니다. PowerShell을 새로 열고 버전을 확인합니다.

```powershell
py -3 --version
git --version
```

### 1.2 저장소 복제와 가상환경

`OWNER`를 저장소 소유자 이름으로 바꿉니다. 쓰기 권한이 있는 로컬 폴더에서 실행하세요. 아래 명령은 저장소 폴더 이름을 `URDesk`로 정합니다.

```powershell
git clone https://github.com/OWNER/URDesk.git URDesk
Set-Location .\URDesk
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

이후 명령은 **저장소 최상위 폴더**에서 가상환경을 활성화한 상태를 가정합니다. 스크립트 실행 정책 때문에 활성화가 막히면 각 명령의 `python` 대신 `.\.venv\Scripts\python.exe`를 사용하세요.

가상 문헌으로 화면부터 둘러보려면 여기서 [5분 데모](#demo)로 이동하세요. 데모는 개인 설정과 기관 계정 없이 실행할 수 있습니다.

### 1.3 설정과 Chrome 확인

```powershell
if (!(Test-Path .\ur_config.yaml)) { Copy-Item .\config.example.yaml .\ur_config.yaml }
New-Item -ItemType Directory -Force .\state | Out-Null
python -c "from ur.siteauth import chrome_executable; print(chrome_executable())"
python ur_cli.py status
```

Chrome 실행 파일 경로가 나오면 설치 확인이 끝납니다. 찾지 못하면 Google Chrome을 기본 위치에 설치하고 다시 확인합니다. `status`에서 빈 기본 큐의 `voice.total`과 `voice.remaining`은 모두 0입니다. 이 단계에는 기관 계정과 Zotero가 필요하지 않습니다.

- `ur_config.yaml`에 큐·원장·저장 위치를 지정합니다. 상대 경로는 작업 폴더 기준입니다. PDF 저장 위치는 `staging_dir`입니다.
- `sites.yaml`은 첫 사이트를 저장할 때 만듭니다. [예시 파일](../sites.example.yaml)의 `.invalid` 주소는 설명용입니다.
- 소스 실행 시 작업 폴더는 저장소 루트, 빌드 실행 시 기본값은 실행 파일이 있는 폴더입니다. `URDESK_HOME`으로 공통 폴더를 지정할 수 있습니다. 설정 파일은 작업 폴더에서 먼저 찾고, 이후 `~/.urdesk/ur_config.yaml`을 확인합니다.

### 1.4 개발 모드 또는 실행 파일

**개발 모드**에서는 아래 한 줄로 시작합니다. PowerShell 창을 열어 두세요.

```powershell
python tray_app.py
```

**실행 파일**을 만들려면 먼저 트레이를 종료하고 가상환경에서 PyInstaller를 설치합니다. 빌드할 때 같은 이름의 이전 출력 폴더가 있다면 그 안의 개인 자료를 먼저 안전한 곳으로 옮깁니다.

```powershell
python -m pip install pyinstaller
python -m PyInstaller --onedir --windowed --name URDeskTray `
  --copy-metadata keyring --collect-all playwright --hidden-import keyring.backends.Windows `
  --hidden-import win32cred --hidden-import pystray._win32 --hidden-import ur.siteladder `
  --exclude-module ur.voice_recovery --exclude-module lib_fetch tray_app.py
$env:URDESK_HOME = (Get-Location).Path
.\dist\URDeskTray\URDeskTray.exe
```

위 명령으로 시작하면 개발 모드와 같은 큐를 읽습니다. 환경변수는 현재 PowerShell에서 시작한 프로세스에 적용됩니다. 별도 폴더에 설치한다면 `dist/URDeskTray/` 전체를 옮기고, 실행 파일 옆에 예시 설정을 `ur_config.yaml`로 복사하세요. 개인 설정은 빌드에 포함하지 않습니다.

> 스크린샷 자리 · `SCREENSHOTS/install.png` — 가상환경에서 Python 버전, Chrome 확인과 빈 큐 상태

<a id="demo"></a>

## 5분 데모 체험

### 1분 · 가상 데이터 만들기

설치 1.2까지 마친 뒤 저장소 최상위 폴더에서 실행합니다.

```powershell
python tools/make_demo_state.py
python ur_cli.py status --state-dir demo_state
```

생성기는 저장소의 `demo_state/`에 가상 문헌 80건의 `voice_queue.csv`, 최근 72시간의 `voice_ledger.jsonl`, 가상 사이트 3곳의 `sessions.json`을 만듭니다. 문헌마다 무작위 8자리 키와 `10.9999/demo.001` 같은 가상 DOI를 부여합니다. 다시 실행하면 데모 기록을 새로 만듭니다.

CLI 결과에서 `demo`가 `true`이고 `voice.total`이 80인지 확인합니다. `--state-dir`은 현재 터미널 위치를 기준으로 폴더를 찾습니다. 다른 위치에서 실행할 때는 데모 폴더의 절대 경로를 따옴표로 감싸서 지정하세요. CLI에서는 `status`에만 사용할 수 있습니다.

### 2분 · URDeskTray로 대시보드 열기

```powershell
python tray_app.py --state-dir demo_state
```

빌드판을 쓰면 위 명령 대신 `.\dist\URDeskTray\URDeskTray.exe --state-dir .\demo_state`를 실행합니다. 알림 영역에서 아이콘 위에 마우스를 올려 **URDesk · 데모**를 찾고 우클릭한 뒤 **대시보드 열기**를 누릅니다. 데모는 별도 로컬 포트를 자동으로 배정합니다. 진행률 아래에 **데모 · 읽기 전용**이 보이는지 확인하세요.

| 화면에서 찾을 값 | 원장에 들어 있는 가상 기록 |
|---|---|
| 보유 56건 | `SECURED` 34건, `SECURED_PREPRINT` 4건, `DUPLICATE` 18건 |
| 미처리 10건 | `FAILED_TECH` 6건, `FAILED_CONTENT` 4건 |
| 미해결 12건 | `UNSOLVED` 12건 |
| 식별자 확인 종료 2건 | `NO_IDENT` 2건 |

진행률은 최종 판정을 마친 **70/80**입니다. [대시보드 전체 화면](SCREENSHOTS/dashboard.png) 아래의 **최근 원장 20건**에서 각 항목의 상태와 `aiohttp`, `curl_cffi`, `cdp`, `viewer_capture` 점검 계층을 확인하세요.

### 2분 · 세션 확인과 종료

**계정 관리 열기**를 누릅니다. 가상 대학 도서관은 `● 로그인됨`, 학술 DB는 `○ 미로그인`, 공개 아카이브는 `? 미확인`으로 표시됩니다. 데모는 가상 세션 정보만 읽습니다. 실제 자격 증명 조회, 사이트 변경, 로그인 갱신과 수집은 비활성화됩니다.

![가상 사이트 세 곳의 세션 상태와 읽기 전용 계정 관리 창](SCREENSHOTS/cred_dialog.png)

데모 트레이에서 **종료**를 누릅니다. 다른 터미널에서는 `python tray_app.py --state-dir demo_state --quit`으로 해당 데모만 종료할 수 있습니다. 일반 모드는 [설정과 Chrome 확인](#install) 후 `python tray_app.py`로 시작합니다. 데모 실행 로그와 잠금 파일은 `demo_state/` 안에 저장하며 이 폴더는 Git에서 제외합니다.

<a id="first"></a>

## 2. 첫 실행과 계정 등록

1. 작업 표시줄 오른쪽의 숨겨진 아이콘까지 펼쳐 파란 **UR** 아이콘을 찾습니다. 우클릭한 뒤 **계정 관리 열기**를 선택합니다.
2. **+ 사이트 추가**를 누릅니다. 알아보기 쉬운 **표시 이름**과 기관에서 안내한 **로그인 URL**을 넣습니다. 인증 직후의 일회용 주소는 피합니다.
3. **아이디**와 **비밀번호** 칸에 직접 입력합니다. 고급 설정을 비우면 호스트 이름에서 사이트 키를 만듭니다. 예시 명령과 동일하게 사용하려면 **고급 설정 → 사이트 키**에 `university_library`를 지정합니다.
4. **저장 후 세션 테스트**를 누릅니다. 전용 Chrome 창에서 추가 인증을 요구하면 직접 완료합니다. 나중에 테스트하려면 **저장**을 누르고 목록에서 **세션 갱신**을 선택합니다.
5. **비밀번호 등록** 열의 `●`는 보관 완료, **마지막 세션 상태**의 `● 로그인됨`은 실제 로그인 확인을 뜻합니다. `○ 미로그인`은 직접 확인이 필요하고, `? 미확인`은 아직 성공 여부를 판정할 수 없는 상태입니다.

비밀번호는 Windows 자격 증명 관리자에 저장됩니다. URDesk의 YAML, CSV, 원장 파일에 비밀번호를 기록하지 않습니다. Chrome의 쿠키와 로그인 세션은 별도 프로필에 남을 수 있습니다.

![URDesk 트레이 메뉴](SCREENSHOTS/tray.png)

> 스크린샷 자리 · `SCREENSHOTS/account.png` — 계정 관리 창과 빈 사이트 추가 양식

<a id="queue"></a>

## 3. 수집 큐 만들기

### 3.1 CSV 저장

기본 큐 경로는 `state/voice_queue.csv`입니다. 아래 내용을 UTF-8 CSV 파일로 저장합니다. 연습용 가상 서지이므로 실제 수집 전에는 이용 가능한 문헌으로 바꾸세요.

```csv
itemKey,doi,title,year,journal
demo-01,10.0000/urdesk.demo.01,지역 도서관의 자료 보존 연구,2024,도서관 연구
demo-02,,"도시의 소리, 계절과 시간",2023,환경 기록
demo-03,10.0000/urdesk.demo.03,Open Collections and Reading Rooms,2025,Example Library Studies
```

| 열 | 입력 규칙 |
|---|---|
| `itemKey` | 문헌마다 고유하고 변하지 않는 키를 씁니다. 빈칸이면 DOI 또는 제목의 SHA-256 앞 16자리를 사용합니다. 중복 키는 오류가 납니다. |
| `doi` | DOI 또는 DOI가 담긴 URL을 넣습니다. 없으면 비웁니다. |
| `title` | 문헌 제목입니다. 쉼표가 들어가면 위 두 번째 행처럼 큰따옴표로 감쌉니다. |
| `year` | 발행 연도를 네 자리로 씁니다. 모르면 비워 둡니다. |
| `journal` | 학술지나 학회 이름입니다. 값이 없으면 마지막 쉼표까지 남깁니다. |

열 이름의 대소문자를 지키세요. 기존 6열 큐의 `status`도 읽습니다. 새 큐에는 이 열을 추가할 필요가 없습니다. DOI와 제목이 모두 없으면 해당 행을 수정해야 합니다. 같은 원장을 계속 쓰는 동안 다른 문헌에 이전 키를 재사용하지 마세요.

### 3.2 공개 원문을 찾는 순서

1. 기본 수집기는 캐시를 확인하고 OpenAlex에서 DOI로 공개 PDF 후보를 찾습니다. DOI가 없으면 제목으로 최대 5개를 조회합니다. 공백·기호와 대소문자를 정리한 제목이 같고, 입력한 연도까지 맞는 후보에서 DOI를 얻습니다. 연도를 비우면 제목으로만 대조합니다.
2. 공개 HTTPS 후보를 받아 PDF 구조와 첫 페이지의 DOI 또는 제목을 검증합니다. 기본 설정의 `lanes.priority`는 비어 있으므로 기관 프록시 경로는 꺼져 있습니다.
3. DOI를 특정할 수 없으면 `NO_IDENT`, DOI는 있지만 자동 경로가 없으면 `NEED_HUMAN`으로 끝날 수 있습니다. [결과 표](#ledger)에서 후속 조치를 확인하세요.
4. 추가 복구 기능(`voice --recover`)에는 OpenAlex, Unpaywall, Semantic Scholar, CORE, OpenAIRE가 있습니다. 이 기능은 기존 원장, 별도 기관 환경과 Chrome 연결을 전제로 합니다. Unpaywall 연락처는 `UNPAYWALL_EMAIL` 환경변수로 전달합니다. 기본 CSV 실행만으로 추가 복구 단계가 시작되지는 않습니다.

`python ur_cli.py status`에서 `voice.total`이 예시 기준 3인지 확인합니다. 이 명령은 원문을 요청하지 않습니다.

> 스크린샷 자리 · `SCREENSHOTS/queue.png` — 5열 헤더와 DOI가 빈 두 번째 행

<a id="resume"></a>

## 4. 큐 실행·중단·이어하기

### 4.1 실행 대상 선택

| 실행 방법 | 큐와 동작 |
|---|---|
| 트레이 **큐 실행** | `voice.queue`를 최대 30분 예산으로 처리합니다. 미처리 항목이 없으면 바로 끝납니다. |
| 트레이 **상태 보기** | 전체·보유·미처리 건수를 알림으로 표시합니다. |
| 트레이 **큐 중지** | 중지를 요청합니다. 진행 중인 작업 정리 후 알림을 기다립니다. |
| 트레이 **종료** | 실행 중인 작업에 중지를 요청하고 정리가 끝나면 대시보드도 닫습니다. |

터미널에서 같은 큐를 점검하려면 첫 명령을 사용합니다. 두 번째 명령은 **실제 수집**을 시작합니다. 같은 작업을 트레이와 CLI에서 동시에 실행하지 마세요.

```powershell
python ur_cli.py harvest --queue voice --budget-minutes 30 --dry-run
python ur_cli.py harvest --queue voice --budget-minutes 30
```

`--dry-run`은 준비한 CSV와 원장을 읽어 `out/voice/VOICE_ALL_DRY_RUN.md`를 씁니다. 다른 문헌 큐를 실행하려면 `state/lit_queue.csv`를 만들고 `--queue lit`를 쓰거나 CSV 절대 경로를 지정합니다. 예를 들어 아래는 별도 큐 점검입니다.

```powershell
$queue = (Resolve-Path .\state\lit_queue.csv).Path
python ur_cli.py harvest --queue $queue --budget-minutes 10 --dry-run
```

기본 큐와 같은 파일을 절대 경로로 주면 기본 큐로 처리합니다. 그 외 별도 큐들은 `state/lit_queue_ledger.jsonl`을 공유합니다.

### 4.2 진행 출력 읽기

CLI는 이번 실행에서 새로 최종 판정한 항목이 50건 늘 때마다 표준 오류 스트림에 진행 상황을 씁니다. 짧은 큐는 마지막 JSON만 보일 수 있습니다.

```text
[50/80] passed=43 failed=7 remain=30 elapsed=2.4m
```

- `passed`는 검증을 통과했거나 이미 보유한 건수입니다. 중복도 포함합니다.
- `failed`는 판정을 마쳤지만 확보하지 못한 건수입니다. 수동 확인 대상도 포함합니다.
- `remain`은 아직 최종 판정 전인 건수입니다. 예시에서는 80건 중 30건이 남았습니다.
- 마지막 JSON의 `remaining`, `counts`, `reason`, `report`를 확인합니다. `remaining=0`이어도 `NEED_HUMAN`이 남을 수 있습니다.

### 4.3 다시 시작하기

CLI에서는 **Ctrl+C**를 한 번 누르고 보고서 작성을 기다립니다. 트레이에서는 **큐 중지**를 사용합니다. `STOP_REQUESTED`는 중지 요청, `INTERRUPTED`는 키보드 중단, `BUDGET_EXHAUSTED`는 시간 예산 소진입니다. 이미 시작한 요청을 정리하는 시간이 추가될 수 있습니다.

같은 작업 폴더에서 **큐 실행**을 다시 누르거나 같은 CLI 명령을 실행하세요. 원장에 한 줄씩 추가한 기록 중 각 `itemKey`의 최신 상태가 기준입니다. 완료한 파일은 경로와 SHA-256을 대조하고, 검증되지 않은 파일과 진행 중이던 항목은 다시 처리할 수 있습니다. `FAILED_FINAL`, `NO_IDENT`, `NEED_HUMAN`, `UNSOLVED`도 최종 판정입니다. 재실행을 위해 원장을 지우지 마세요.

> 스크린샷 자리 · `SCREENSHOTS/progress.png` — 진행 출력과 중지 사유가 담긴 종료 결과

<a id="dashboard"></a>

## 5. 대시보드

일반 모드에서는 트레이의 **대시보드 열기**를 선택하거나 같은 PC에서 [http://127.0.0.1:8787](http://127.0.0.1:8787)을 엽니다. [데모 모드](#demo)에서는 해당 트레이의 **대시보드 열기**로 접속합니다. **새로고침**을 누르면 최신 기록을 다시 읽습니다.

| 영역 | 읽는 법 |
|---|---|
| 전체·보유·미처리·미해결 | 기본 큐의 총 행 수, 보유 상태 수, 최종 판정 전 항목 수, `UNSOLVED` 수입니다. |
| 큐 진행률 | 전체에서 미처리를 뺀 비율과 트레이의 작업 상태입니다. 별도 CLI 작업 중에는 트레이 상태가 대기일 수 있습니다. |
| 원장 상태 | 기본 큐의 키별 최신 판정을 집계합니다. 기록이 없는 키는 `PENDING`입니다. |
| 사이트 세션 | 사이트별 마지막 점검 결과와 시각입니다. 현재 상태를 확인하려면 계정 관리에서 **세션 갱신**을 누릅니다. |
| 최근 원장 20건 | 기본 원장의 최근 이벤트를 최신순으로 보여 줍니다. 같은 키가 여러 번 보일 수 있고 `ladder`가 없으면 `—`로 표시합니다. |

아래 예시에서는 80건 중 70건을 판정했고 그중 56건을 보유했습니다. 일반 모드의 별도 문헌 큐는 CLI `status`의 `ledgers.lit_queue`에서 확인합니다.

![가상 문헌 80건과 사이트 세션 3개, 최근 원장 20건이 표시된 대시보드](SCREENSHOTS/dashboard.png)

<a id="sites"></a>

## 6. 사이트 등록 심화

[sites.example.yaml](../sites.example.yaml)에는 자리 표시용 `sample_library`와 가상의 `university_library`가 있습니다. 실제로 쓸 항목만 `sites.yaml`의 `sites:` 아래에 둡니다. 기존 등록 내역이 있으면 해당 항목만 편집합니다. YAML을 직접 편집할 때는 트레이를 종료합니다.

### 6.1 필드별 설정

| 필드 | 용도와 조건 |
|---|---|
| `sites.<site_key>` | 영문 소문자로 시작하고 소문자·숫자·밑줄·하이픈을 사용합니다. 최대 63자이며 등록 후 화면에서 키를 바꿀 수 없습니다. |
| `display_name` | 계정 관리와 대시보드에 표시할 이름입니다. |
| `login_url` | 공식 HTTPS 로그인 주소입니다. 계정, 일회용 코드, 세션 토큰을 포함하지 마세요. |
| `session_url` | 기존 로그인을 우선 확인할 선택 주소입니다. 로그인 URL과 프로토콜, 호스트, 포트가 같아야 합니다. |
| `fields.id`, `fields.pw` | 아이디 입력란과 비밀번호 입력란의 CSS 셀렉터입니다. `fields: {}`로 두면 자동 탐지합니다. |
| `submit` | 양식 제출 버튼의 CSS 셀렉터입니다. |
| `success_marker` | 로그인 뒤에만 보이는 본문 문구입니다. 예를 들어 `로그아웃`이나 `Sign out`입니다. CSS를 쓰는 칸은 `fields`와 `submit`입니다. |
| `profile` | 기본값은 `.urdesk-profiles/<site_key>`입니다. `.chrome-cdp`나 `.chrome-cdp-이름`도 지원하며 접미사는 영문 소문자·숫자·밑줄·하이픈으로 씁니다. 사이트마다 다른 폴더를 지정합니다. |
| `concurrency` | 같은 사이트에서 동시에 허용할 작업 수입니다. 정수 1~16, 기본 1입니다. 기관 정책 내에서 설정합니다. |
| `cooldown_seconds` | 같은 사이트에서 작업 시작 사이의 최소 간격입니다. 0~3600초, 기본 2초입니다. |
| `sleep_seconds` | 세션 확인 등을 반복할 때 기다리는 시간입니다. 0.1~30초, 기본 0.5초입니다. |
| `export_selector` | 단건 점검의 마지막 단계에서 열린 페이지에 내보내기 버튼이 있는지 확인하는 선택 셀렉터입니다. |

회원 등록만으로 출판사별 수집 주소를 추론할 수는 없습니다. 기관에서 자동 이용을 허용하고 공식 경로를 제공한 경우에만 `ur_config.yaml`의 `login.site_key`를 등록 키에 맞추고, 해당 `adapters`의 주소와 `lanes.priority`를 설정하세요. 예시의 `.invalid` 주소는 교체해야 합니다. 기존 기관별 복구 모듈은 `URDESK_LIBRARY_HOST`와 `URDESK_PROXY_HOST`로 호스트 이름을 읽고 별도의 기관 설정도 참조합니다.

### 6.2 자동 탐지와 수동 로그인

화면에 보이는 비밀번호 입력란이 하나면 같은 양식에서 앞쪽의 텍스트·이메일 입력란과 제출 버튼을 찾습니다. 명시한 셀렉터가 우선합니다. 로그인 사이트와 제출 대상의 출처를 확인하며, 양식의 전송 방식이 POST인지 점검합니다. 로그인 성공 뒤 찾아낸 셀렉터와 성공 문구를 저장할 수 있습니다.

### 6.3 등록 사례 — SSO·모달 로그인 사이트

국립중앙도서관(`nlk`), DBpia(`dbpia`), KISS(`kiss`)는 각기 다른 로그인 구조의 등록 사례다. 셋 모두 자격 값은 Windows 자격 증명 관리자 단일처에 두고, 사이트 정의 파일에는 셀렉터와 URL만 둔다.

- **국립중앙도서관(`nlk`) — SSO 리디렉션형.** 로그인 버튼이 정부통합인증(`/oidc/auth`)으로 이어지고, 로그인 화면 주소는 요청마다 `tx`·`state` 같은 일회용 파라미터를 새로 받는다. 이런 사이트는 로그인 화면 주소를 등록하지 않고 출처(`https://www.nl.go.kr/`)를 `login_url`로 둔다. 로그인 성공 후 같은 출처로 돌아오므로 성공 문구(`로그아웃`) 확인이 그 출처에서 동작한다. 장기이용증(온라인 DB ID)으로 로그인하면 자료검색의 Web DB 진입이 세션 인증으로 열린다.
- **DBpia(`dbpia`) — 표준 양식형.** 로그인 페이지에 양식이 고정돼 있어 셀렉터를 그대로 등록한다. 이때 `name` 속성만으로 셀렉터를 쓰면 숨김 B2B 변형 양식의 같은 이름 입력란과 겹쳐 단일성 검사(count 1)에 걸린다 — 실측(2026-12-19)에서는 폼 아이디로 스코프를 좁혀 해결했다(`#dev_loginForm input[name=userId]`). 성공 표시는 헤더의 `내서재`다: 로그아웃 컨트롤이 아이콘으로만 있어 본문 텍스트에 나오지 않는 사이트가 있다.
- **KISS(`kiss`) — 모달형.** 로그인 양식이 홈페이지의 숨김 모달(`#modalLogin`) 안에 있다. 사람이 로그인 링크를 눌러 모달을 여는 방식이며, 성공 판정은 기본 마커(`LOGOUT`·`로그아웃` 등)로 한다. UI 언어 토글이 있어 고정 문구 대신 기본 마커를 쓰는 것이 안전하다. KISS는 로그인 뒤 헤더에 권한 잔여일을 `(D-176)` 형태로 표시하므로, 성공 표시와 만료 신호를 한 셀렉터로 함께 읽을 수 있다(`success_marker: (D-`).

**권한 만료 탐지와 알람.** 기관·개인 권한에는 유효 기간이 있다(nlk 장기이용증, DBpia 개인회원 발급+90일, KISS 발급+180일). 권한이 만료되면 세션 점검이 `LOGIN_NEEDED`(미로그인)로 떨어지는데, 이것이 만료 신호다. 트레이는 세션 점검이 `LOGIN_NEEDED`나 `SITE_UNAVAILABLE`로 끝나면 즉시 알림을 띄운다 — `사이트 키 · 로그인 필요(사유) — 계정 관리에서 갱신하세요`. 사람이 취소한 `CANCELLED`는 알리지 않는다. 갱신은 사람이 하고, 이 점검 자체는 원장을 변경하지 않는다.

비밀번호 칸이 사라지고 등록한 출처의 본문에 성공 문구가 보여야 로그인으로 판정합니다. 성공 문구를 생략하면 `LOGOUT`, `로그아웃`, `My Page`, `마이페이지`를 찾습니다. 공용 화면에도 나오는 문구를 지정하면 잘못 판정할 수 있습니다.

여러 단계의 SSO, 다른 출처로 이동하는 인증, 일회용 코드, CAPTCHA에서는 직접 확인해야 할 수 있습니다. **LOGIN_NEEDED** 배너를 보면 전용 Chrome 창에서 인증을 마치고 등록 사이트로 돌아옵니다. 기본 대기 시간은 180초입니다. 출처가 바뀐 화면에서는 배너가 보이지 않을 수 있습니다.

원격 데스크톱에서는 URDesk를 시작한 Windows 사용자 세션에 다시 연결합니다. 해당 세션의 Chrome에서 인증을 끝낸 뒤 **세션 갱신**을 누릅니다. 시간 안에 돌아오기 어렵다면 아래처럼 대기 시간을 지정합니다. URL과 키는 등록한 값으로 바꿉니다.

```powershell
python ur_cli.py site login university_library --manual-wait 300
python ur_cli.py site check university_library https://library.example.invalid/catalog
```

두 번째 명령은 등록한 출처의 한 주소에서 이용 가능 여부를 점검합니다. `DENIED` 또는 `RATE_LIMIT`이면 점검을 중단하고 이용 조건을 확인하세요.

> 스크린샷 자리 · `SCREENSHOTS/site-settings.png` — 고급 설정과 직접 로그인을 요청하는 배너

<a id="credentials"></a>

## 7. 자격 증명 관리

Windows용 `keyring` 백엔드인 `WinVaultKeyring`을 사용합니다. 등록 키 하나에 `URDesk.<site_key>` 형식의 Windows 일반 자격 증명 하나를 연결합니다. 같은 Windows 사용자로 실행한 여러 설치본은 같은 키의 자격 증명을 공유하므로 서로 다른 사이트에 같은 키를 쓰지 마세요.

| 명령 | 사용 시점 |
|---|---|
| `python ur_cli.py cred add university_library` | 숨겨진 입력 프롬프트에서 계정을 새로 등록하거나 갱신합니다. |
| `python ur_cli.py cred list` | 등록 키와 마스킹된 등록 상태를 봅니다. |
| `python ur_cli.py cred del university_library` | 지정한 키의 Windows 자격 증명을 삭제합니다. 사이트 설정은 별도로 관리합니다. |

비밀번호를 바꿨다면 **계정 관리 → 선택 편집**에서 새 비밀번호를 입력하고 **저장 후 세션 테스트**를 누릅니다. CLI에서는 같은 키로 `cred add`를 다시 실행합니다. 기존 세션이 유효하면 새 비밀번호를 검사하기 전에 로그인됨으로 표시될 수 있습니다. 새 값을 확인하려면 전용 창에서 로그아웃하고 다시 테스트합니다.

화면의 **삭제**는 사이트 설정과 저장된 계정을 함께 삭제합니다. 기존 Chrome 로그인 세션은 별도로 로그아웃하세요.

> 스크린샷 자리 · `SCREENSHOTS/credentials.png` — 가상 사이트 키만 보이는 등록 목록

<a id="mcp"></a>

## 8. MCP 연동

저장소 루트의 `ur_mcp_server.py`가 표준 입출력(stdio)으로 클라이언트와 통신합니다. 클라이언트가 Python 프로세스를 직접 시작합니다. 대시보드 주소를 서버 주소로 입력할 필요가 없습니다.

| 도구 | 역할 |
|---|---|
| `status` | 인자 없이 큐, 원장, 호스트 대기 상태와 설정된 프록시 통계를 읽습니다. |
| `harvest` | `queue`와 `budget_minutes`를 받아 수집합니다. 기본 `dry_run`은 `false`입니다. |
| `attach_check` | 기존 첨부 후보 파일의 SHA-256을 로컬에서 점검합니다. |
| `voice_report` | 추가 복구 단계의 최종 보고서에서 상태별 집계를 읽습니다. 기본 큐의 진행 상황은 `status`로 확인하세요. |

세 예시는 설치 폴더를 `C:\Tools\URDesk`로 가정합니다. 아래 명령으로 실제 절대 경로 두 개를 확인한 다음 바꾸세요. JSON의 역슬래시는 두 번, TOML의 작은따옴표 문자열에서는 한 번 씁니다. 기존 서버가 있으면 해당 목록 안에 `urdesk` 항목만 추가하세요.

```powershell
(Resolve-Path .\.venv\Scripts\python.exe).Path
(Resolve-Path .\ur_mcp_server.py).Path
python ur_cli.py status
```

### 8.1 Claude Desktop

Windows의 `%APPDATA%\Claude\claude_desktop_config.json`에 등록합니다.

```json
{
  "mcpServers": {
    "urdesk": {
      "command": "C:\\Tools\\URDesk\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Tools\\URDesk\\ur_mcp_server.py"],
      "env": {
        "URDESK_HOME": "C:\\Tools\\URDesk",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

Claude Desktop을 완전히 종료했다가 다시 엽니다. 새 대화에서 연결된 도구 목록에 `urdesk`가 있는지 확인하고 “URDesk의 status 도구만 빈 인자 {}로 호출해서 전체와 미처리 건수를 알려 줘”라고 요청합니다. 도구 호출 내역의 `voice.total`과 `voice.remaining`을 확인합니다.

### 8.2 Codex

`~/.codex/config.toml`에 다음 표를 추가합니다. 별도 구성 디렉터리를 쓰는 경우 활성 프로필의 파일에 넣습니다.

```toml
[mcp_servers.urdesk]
command = 'C:\Tools\URDesk\.venv\Scripts\python.exe'
args = ['C:\Tools\URDesk\ur_mcp_server.py']
cwd = 'C:\Tools\URDesk'

[mcp_servers.urdesk.env]
URDESK_HOME = 'C:\Tools\URDesk'
PYTHONIOENCODING = 'utf-8'
```

Codex를 다시 시작합니다. CLI에서는 `codex mcp list`로 등록을 확인할 수 있습니다. 새 세션에서 “urdesk 서버의 status({})만 호출하고 ledgers.voice.items를 보여 줘”라고 요청합니다. 빈 원장의 `items`는 0입니다.

### 8.3 Antigravity CLI

`~/.gemini/config/mcp_config.json`에 등록합니다.

```json
{
  "mcpServers": {
    "urdesk": {
      "command": "C:\\Tools\\URDesk\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Tools\\URDesk\\ur_mcp_server.py"],
      "env": {
        "URDESK_HOME": "C:\\Tools\\URDesk",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

Antigravity CLI를 종료하고 새 세션을 엽니다. “urdesk의 status 도구만 인자 {}로 호출하고 voice.counts를 보여 줘”라고 요청합니다. 빈 큐의 결과는 `{}`입니다.

세 클라이언트 모두 도구 실행 기록과 CLI의 `status` 결과를 대조합니다. 값이 다르면 `root`와 `config`가 같은 위치를 가리키는지 로컬에서 먼저 확인하세요. 상태 응답에는 로컬 경로와 호스트 이름이 포함될 수 있습니다. 외부 클라이언트에 전달할 정보 범위를 확인하세요.

> 스크린샷 자리 · `SCREENSHOTS/mcp-status.png` — 경로를 가린 상태에서 세 클라이언트의 도구 호출 결과

<a id="ledger"></a>

## 9. 결과와 원장 이해

### 원장 규칙
v0.6.2부터 쓰기 작업은 기본적으로 임시 원장에 기록합니다.
프로덕션 진입점에서만 `production_ledger()`를 명시적으로 지정해 운영 원장에 기록합니다.

| 기본 위치 | 내용 |
|---|---|
| `_incoming/_voice_ur/` | 검증한 PDF를 보관합니다. 형식 점검에 실패한 HTML도 남을 수 있으므로 확장자와 판정을 확인하세요. |
| `out/voice/VOICE_ALL.md` | 기본 큐의 종료 사유, 상태별 통계와 경로입니다. |
| `state/voice_ledger.jsonl` | 기본 큐의 항목별 처리 이력입니다. 한 줄이 하나의 JSON 이벤트입니다. |
| `out/litfetch/QUEUE.md`, `state/lit_queue_ledger.jsonl` | 별도 문헌 큐의 보고서와 원장입니다. |
| `state/site_ledger.jsonl`, `state/sessions.json` | 사이트 점검 이력과 마지막 세션 상태입니다. |

### 9.1 상태 코드

| 상태 | 해석과 다음 행동 |
|---|---|
| `PENDING` | 아직 기록이 없는 항목입니다. 같은 큐로 시작합니다. |
| `OA_DONE` | 공개 경로를 점검했고 기관 경로의 처리를 기다립니다. |
| `PASS_MATCH` / `SECURED` | 각각 기본 수집 또는 추가 복구에서 검증한 원문입니다. `path`에서 파일을 엽니다. |
| `SECURED_PREPRINT` | 공개된 출판 전 원고를 확보했습니다. 인용 전에 게재판과 버전을 확인하세요. |
| `SAVE_AS_DUP` / `DUPLICATE` | 같은 해시의 기존 파일을 찾았습니다. `path`가 가리키는 실물을 사용합니다. |
| `HAVE_FILE` | 준비 단계에서 이미 보유한 것으로 분류한 파일입니다. |
| `NO_IDENT` | 검색 가능한 식별자를 확인하지 못했습니다. 제목과 연도를 검토합니다. |
| `NEED_HUMAN` | 자동으로 확보할 경로가 확인되지 않았습니다. 이용 권한과 제공 경로를 확인합니다. |
| `UNSOLVED` | 추가 복구 후에도 검증한 원문이 없습니다. `reason_code`나 최종 보고서의 사유를 봅니다. |
| `FAILED_TECH` | 기술적 실패를 기록한 중간 상태입니다. 재실행 때 재시도 대상으로 읽을 수 있습니다. |
| `FAILED_CONTENT` | 응답에서 기대한 콘텐츠를 확인하지 못했습니다. 데모 집계에서는 미처리에 포함됩니다. |
| `FAILED_FINAL` | 재시도 후에도 확보하지 못한 최종 상태입니다. `failure`와 `source`를 확인합니다. |
| `FAIL_HTTP_*`, `FAIL_HTML`, `FAIL_FORMAT`, `FAIL_RENDER`, `FAIL_MATCH` | 상세 실패 사유입니다. HTTP 응답, 로그인 HTML, 잘못된 PDF 형식, 렌더링 방식, 서지 불일치를 구분합니다. |

`FAILED_*`의 접미사에 따라 중간·최종 판정이 달라집니다. 한 항목에 여러 줄이 있으면 마지막 줄의 `status`를 먼저 보고 이전 이력에서 원인을 찾습니다.

### 9.2 점검 계층과 파일 검증

사이트 단건 점검의 `ladder`는 판정을 내린 단계입니다. `HTTP_HEAD`는 응답 헤더, `CURL_HEAD`는 다른 HTTP 클라이언트의 헤더, `BROWSER_SESSION`은 로그인 세션, `PUBLISHER_EXPORT`는 열린 탭의 내보내기 요소를 확인합니다. 이전에 성공했던 단계부터 다시 점검할 수 있습니다.

전송 오류나 메서드 미지원일 때 다음 단계로 넘어갑니다. 접근 거부(403·407·451)와 요청 제한(429)은 그 단계에서 끝납니다. 사이트 점검의 `AVAILABLE`은 접근 가능 판정입니다. PDF 확보 여부는 문헌 원장의 상태로 확인합니다.

SHA-256은 파일 내용으로 계산한 64자리 16진수 지문입니다. 먼저 PDF를 열 수 있는지, 첫 페이지의 DOI 또는 제목이 맞는지 검사하고, 저장 뒤 파일 해시를 비교합니다. 해시가 같으면 기록 당시와 같은 바이트인지 확인할 수 있습니다. 판본과 서지 일치 여부는 별도로 확인합니다.

기본 큐의 최근 PDF 한 건을 PowerShell에서 대조하려면 아래 명령을 사용합니다. 원장이 생긴 뒤에 실행하세요.

```powershell
$entry = Get-Content .\state\voice_ledger.jsonl -Encoding UTF8 |
  ForEach-Object { $_ | ConvertFrom-Json } |
  Where-Object { $_.sha256 -and $_.path -like '*.pdf' } |
  Select-Object -Last 1
if ($entry -and (Test-Path -LiteralPath $entry.path -PathType Leaf)) {
  (Get-FileHash -Algorithm SHA256 -LiteralPath $entry.path).Hash -eq $entry.sha256
} else {
  Write-Output '대조할 PDF와 원장 경로를 확인하세요.'
}
```

`True`는 일치입니다. `False`이면 파일을 사용하기 전에 해당 원장의 경로와 파일 변경 이력을 확인합니다. 기존 보관 폴더를 중복 대조에 포함하려면 `dup_scan_roots`에 읽을 수 있는 폴더를 명시합니다. 기본값은 빈 목록입니다.

> 스크린샷 자리 · `SCREENSHOTS/ledger.png` — 가상 항목의 상태와 해시 대조 결과

<a id="faq"></a>

## 10. 문제 해결 FAQ

### 로그인에 실패합니다

로그인 시작 주소와 마지막 성공 화면의 출처를 확인합니다. 화면에 비밀번호 칸이 여러 개 있거나 성공 문구가 바뀌었으면 **선택 편집 → 고급 설정**에서 셀렉터와 문구를 수정합니다. 사이트 키가 `cred list`에 있는지도 확인합니다.

### 403 또는 429가 표시됩니다

큐를 멈추고 해당 기관의 구독 범위와 자동 이용 정책을 확인합니다. 429에서는 서비스가 안내한 대기 시간을 지키세요. 접근 거부가 계속되면 기관 담당자에게 문의합니다.

### 세션이 만료되거나 LOGIN_NEEDED가 반복됩니다

전용 Chrome 창에서 직접 로그인하고 **세션 갱신**을 누릅니다. 비밀번호가 바뀌었으면 [자격 증명](#credentials)을 갱신하세요. 원격 접속 시 로그인한 Windows 사용자와 세션이 동일한지 확인합니다.

### LOGIN_BLOCK이 표시되고 프록시 수집이 멈춥니다

프록시 수집 경로에서 로그인 실패가 3회 반복되면 **LOGIN_BLOCK** 상태로 일시 중단됩니다. 이는 사람 로그인을 기다리는 `LOGIN_NEEDED` 대기와 다른 코드다: LOGIN_BLOCK은 실패 누적으로 해당 회차에서 프록시 경로가 멈췄음을 뜻합니다. 세션을 갱신한 뒤 큐를 다시 실행하세요.

### 한글 경로나 출력이 깨집니다

PowerShell 창에서 다음을 실행하고 같은 창에서 다시 시작합니다. CSV와 YAML은 UTF-8로 저장합니다. 공백을 포함한 경로는 따옴표로 감쌉니다.

```powershell
chcp.com 65001
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
python ur_cli.py status
```

### fitz 또는 pymupdf를 가져올 수 없습니다

URDesk의 PDF 모듈은 PyMuPDF입니다. 가상환경을 확인하고 별도 패키지 `fitz`가 설치되어 있다면 그 패키지만 제거한 뒤 PyMuPDF를 다시 설치합니다.

```powershell
python -m pip show fitz PyMuPDF
python -m pip uninstall fitz
python -m pip install --force-reinstall "PyMuPDF>=1.24"
python -c "import pymupdf; print(pymupdf.__file__)"
```

### 트레이 아이콘이 보이지 않습니다

알림 영역의 숨겨진 아이콘과 `out/tray/tray.log`의 `TRAY_READY`를 확인합니다. 개발 모드에서는 `python tray_app.py --accounts`로 계정 창을 열어 봅니다. 이미 실행한 인스턴스가 있으면 그 창을 엽니다. 개발 모드와 빌드판 중 하나만 시작하세요.

### 대시보드가 열리지 않습니다

트레이가 실행 중인지 확인합니다. `DASHBOARD_PORT_UNAVAILABLE`이면 `Get-NetTCPConnection -LocalPort 8787`로 기존 사용 프로세스를 확인합니다. 503이 보이면 `python ur_cli.py status`에서 설정 파일과 CSV 헤더, 중복 키, 원장의 JSON 형식을 점검합니다.

### PyInstaller가 hidden import를 찾지 못합니다

가상환경에서 `python -m pip check`를 실행하고 `build/URDeskTray/warn-URDeskTray.txt`를 확인합니다. [빌드 명령](#install)의 `--windowed`를 `--console`로 바꿔 실제 오류 모듈을 확인합니다. Windows 백엔드가 누락되면 `--hidden-import keyring.backends.Windows`, `--hidden-import win32cred`, `--hidden-import pystray._win32`를 확인합니다. Playwright 드라이버가 없으면 `--collect-all playwright`와 실행 파일 옆의 `_internal` 폴더를 확인하세요.

> 스크린샷 자리 · `SCREENSHOTS/diagnostics.png` — 경로를 가린 오류 코드와 빌드 경고

<a id="security"></a>

## 11. 보안 원칙

- 자격 증명은 계정 관리 창 또는 `cred add`의 숨김 입력으로만 등록합니다. YAML, CSV, 명령행 인자, 채팅, 이슈에 평문을 남기지 마세요.
- **공유 폴더와 공개 저장소에서 제외**할 자료는 `ur_config.yaml`, `sites.yaml`, `.env`, `state/`, `out/`, CSV, JSONL, 로그, 원문, 백업, `profiles/`, `.urdesk-profiles/`, `.chrome-cdp` 및 `.chrome-cdp-*`입니다. 빌드 폴더도 실행 후 개인 데이터가 생길 수 있습니다.
- `.chrome-cdp`는 기관 프록시 로그인 쿠키와 브라우저 세션이 남을 수 있는 전용 프로필입니다. Chrome을 닫아도 세션이 유지될 수 있습니다. 디버깅 포트를 외부에 공개하거나 프로필을 전달하지 마세요. 공용 PC에서는 기관 로그아웃까지 확인하세요.
- Google Drive를 선택할 경우 작업 폴더는 동기화 범위 밖에 두세요. `.gitignore`는 Git의 추적만 제어합니다. 공유가 허용된 파일만 별도로 선별합니다.
- 사이트 주소나 셀렉터를 변경한 뒤에는 공식 로그인 화면과 제출 대상을 확인합니다. 원격 인증 화면을 촬영하거나 다른 사람에게 인증 코드를 맡기지 마세요.

> 스크린샷 자리 · `SCREENSHOTS/security.png` — 가상 폴더 이름으로 표시한 동기화 제외 범위

<a id="skydive"></a>

## 12.5 Skydive 브리지 — 원장 1행 규칙 [트랙2]

Skydive(자동화 작업)가 이 작업 폴더의 영역에서 어떤 일을 끝냈을 때, 그 결과를
`state/site_ledger.jsonl`에 **한 행**으로 남긴다. 이 행은 사람이 나중에
「반복 가치가 있는가」를 판단해 레시피(`recipes.yaml`)로 승격할지 고르는
근거 목록이 된다. 승격은 사람의 몫이고, 원장 행 자체는 증거일 뿐이다.

```json
{"time": "<ISO 8601>", "site": "<앱·사이트 식별자>", "operation": "skydive",
 "ladder": "BRIDGE", "status": "<COMPLETED|FAILED|…>", "reason": "<한 줄 요약>",
 "actor": "SKYDIVE", "task": "<작업 식별자>"}
```

- `actor: "SKYDIVE"`는 이 브리지 전용이다 — RECIPE(러너)·DT-1(재로그인)·
  세션 점검 행과 절대 섞지 않는다. 행 수 추적도 이 actor 기준으로만 한다.
- Skydive 작업은 이 행 한 줄 외에 원장에 쓰지 않는다. 상세 기록은 Skydive
  자신의 로그 영역에 두고, 원장은 「무엇이 끝났나」의 대장으로만 쓴다.
- 같은 작업을 반복할 가치가 보이면: ① 화면 정보 확인 → ② 레시피 초안 작성
  (permission·wait_marker 확정) → ③ `recipe_runner.py` 실측 → ④ 승격.
  마커 없는 작업은 자기 보고만으로 성공을 주장할 수 없으므로 승격 금지.

<a id="issue"></a>

## 12. 트러블 슈팅 로그 템플릿

아래 양식을 이슈 본문에 복사하고 해당하는 항목만 남기세요. 원문, 원장 전체, 인증 URL과 개인 경로는 제외합니다. 재현용으로는 [가상 CSV](#queue)를 사용하세요.

```text
제목  [기능] 발생한 현상
URDesk 버전 또는 커밋
Windows 버전 / Python 버전 / Chrome 버전
실행 방식  개발 모드 / 빌드판 / CLI / MCP 클라이언트
발생 시각과 시간대
큐 종류와 행 수
재현 단계
  1.
  2.
  3.
기대한 결과
실제 결과
상태 코드 / HTTP 코드 / ladder / reason
진행 수치  passed=  failed=  remain=
세션 상태  로그인됨 / 미로그인 / 미확인
개인정보를 제거한 로그  최대 10줄
이미 확인한 사항
재현 빈도
첨부  가상 데이터로 재현한 화면만
```

> 스크린샷 자리 · `SCREENSHOTS/issue.png` — 실제 계정과 경로를 제거한 이슈 예시

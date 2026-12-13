# URDesk

URDesk는 Windows PC에서 문헌 원문을 수집하고 정리하는 무료 로컬 도구입니다. 유료 API 없이 시작할 수 있습니다.

CSV에 DOI와 제목을 담으면 공개 원문을 먼저 찾고, 검증한 PDF와 처리 이력을 PC에 저장합니다. 중간에 멈춰도 같은 큐로 이어서 작업할 수 있습니다.

## 화면

| 트레이 메뉴 | 데모 계정 관리 |
|:---:|:---:|
| <img src="docs/SCREENSHOTS/tray.png" alt="상태 보기, 계정 관리, 큐 실행과 중지 메뉴" width="202"> | <img src="docs/SCREENSHOTS/cred_dialog.png" alt="가상 사이트 세 곳의 로그인됨, 미로그인, 미확인 상태" width="610"> |

<details>
<summary>수집 대시보드 전체 화면 보기 · 가상 문헌 80건, 상태 7종, 최근 원장 20건</summary>

![문헌 80건의 진행률, 원장 상태별 건수, 사이트 세션과 최근 20건](docs/SCREENSHOTS/dashboard.png)

</details>

## Demo mode

1. 설치 후 가상환경에서 `python tools/make_demo_state.py`로 가상 문헌 80건과 사이트 3개를 만듭니다.
2. `python tray_app.py --state-dir demo_state`로 읽기 전용 데모를 엽니다.
3. 트레이의 **URDesk · 데모**에서 **대시보드 열기**와 **계정 관리 열기**를 선택하세요. [5분 데모 체험](docs/USAGE.md#demo)

## 핵심 기능

- **트레이 상주** — 작업 표시줄에서 큐를 시작하거나 멈추고 진행률을 확인합니다.
- **사이트별 자동 로그인** — 등록한 사이트의 로그인 양식을 확인하고, 추가 인증이 필요하면 Chrome에서 직접 마칩니다.
- **OS 보안 저장** — 계정 정보는 Windows 자격 증명 관리자가 보관합니다.
- **차단 우선 처리** — 사이트 단건 점검에서 접근 거부나 요청 한도 응답이 오면 다음 점검 단계로 넘어가지 않습니다.
- **공개 원문(OA) 리졸버** — OpenAlex에서 공개 PDF 후보를 찾습니다. 추가 복구 단계에서는 Unpaywall 등도 사용합니다.

## 빠른 시작

Git으로 복제한 저장소의 최상위 폴더에서 PowerShell을 엽니다. 아래는 처음 설치할 때 쓰는 명령입니다.

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path .\ur_config.yaml)) { Copy-Item .\config.example.yaml .\ur_config.yaml }
.\.venv\Scripts\python.exe tray_app.py
```

1. 알림 영역의 파란 **UR** 아이콘을 우클릭합니다. **대시보드 열기**에서 처음에는 전체 0건이 보입니다.
2. [CSV 예시](docs/USAGE.md#queue)에 맞춰 `state/voice_queue.csv`를 만듭니다. 기관 로그인이 필요하면 **계정 관리 열기 → + 사이트 추가**에서 등록합니다.
3. 이용 조건을 확인한 뒤 **큐 실행**을 누릅니다. PDF는 `_incoming/_voice_ur/`, 보고서는 `out/voice/VOICE_ALL.md`에서 확인합니다.

[설치와 첫 실행](docs/USAGE.md#install) · [중단과 이어하기](docs/USAGE.md#resume) · [MCP 등록](docs/USAGE.md#mcp) · [문제 해결](docs/USAGE.md#faq)

## 시스템 요구사항

Windows 10 이상, Python 3.11 이상, Google Chrome이 필요합니다. 소스 복제에는 Git을 사용합니다. Google Drive는 선택 사항입니다. 공개 원문 검색과 사이트 로그인에는 인터넷 연결을 사용합니다.

## 법적·윤리적 이용

- 각 서비스의 이용약관과 저작권 조건을 준수하고 이용 권한이 있는 원문만 수집하세요.
- 소속 기관의 전자자료 이용 정책과 자동 수집 허용 범위를 먼저 확인하세요.
- `robots.txt`와 요청 제한을 존중하고 접근 거부나 과도한 요청 안내를 받으면 중단하세요.

## 라이선스

[MIT 라이선스](LICENSE)를 따릅니다.

## About

URDesk is a free, local-first Windows tool for collecting and organizing research papers. It looks for open-access copies first, verifies PDFs, and records progress so you can resume a queue. No paid API is required.

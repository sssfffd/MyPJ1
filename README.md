# crossreview - 크로스 레포 횡전개 코드리뷰

A 레포에서 개발한 기능(원본)과 B 레포에 같은 내용을 옮긴 작업(횡전개)의 **브랜치 전체 누적 diff** 를 비교해서,
원본 개발 내용이 횡전개에 누락 없이 적용됐는지 판정하는 데스크톱 프로그램입니다.
표준 라이브러리 + git 만 사용합니다.

```
crossreview.py   내부 로직 전부 (검색 · diff 추출 · hunk 짝짓기 · AI 검증 · 저장 · 프로그램 창 · 빌드)
ui.html          화면
```

## 실행 / 빌드

```
python crossreview.py          실행
python crossreview.py build    dist/crossreview.exe 빌드 (콘솔 창 없는 단일 exe, 화면 포함)
```

- 실행하면 **프로그램 창**이 열립니다. PC 에 있는 Edge(없으면 Chrome)를 주소창 없는 앱 모드 창으로 띄우는 방식이라
  설치할 것이 없습니다. 이 PC 안(127.0.0.1)에서만 동작하고 실행마다 바뀌는 토큰이 있어야 응답하므로 다른 PC 나
  다른 웹사이트에서는 접근할 수 없습니다. 창을 닫으면 프로그램도 종료됩니다.
- 빌드하는 PC 에만 PyInstaller 가 필요합니다 (`pip install pyinstaller`). exe 를 쓰는 PC 는 git 만 있으면 됩니다.
- exe 옆에 `settings.json`(처음 실행 시 기본값으로 생성), `state.json`(마지막 입력값), `crossreview_out/`(결과)이 생깁니다.

## 사용 방법

1. **① 원본 건**: 레포를 고르고 건 ID(예: `ABC-101`)를 검색 → 후보가 자동 선택됨
2. **② 횡전개 건**: 같은 방식
3. **[비교 시작]**

검색어에는 건 ID · 브랜치명 · 머지 커밋 sha · PR 번호(`#12`) 무엇이든 넣을 수 있습니다.
브랜치가 남아 있는지, 머지 커밋이 무엇인지, 어떤 방식으로 diff 를 뽑을지는 프로그램이 판단합니다.

- **상세 설정** (접혀 있음, 안 열어도 됨): 건 ID 문자열 차이 무시, 파일 제외 패턴(`*.md, test/*`), AI 추가 요청
- **커밋 단위 선택 (고급)** (접혀 있음): 브랜치 안의 커밋을 골라 그 커밋들의 누적 diff 로 비교. 주의 사항은 화면에 표시
- 결과 화면: 왼쪽 전체 판정 + 파일 목록, 가운데 위 리뷰 결과(항목별 판정 · AI 의견), 가운데 아래 원본 ↔ 횡전개 diff
  - diff 색: 초록 추가 / 빨강 삭제 / **노랑 상대편에 없는 변경** / **주황 달라진 글자**, `n` / `p` 로 항목 이동
  - 파일마다 "AI 다시 검증"(추가 요청 입력 가능), "보낸 프롬프트"(요청/응답 원문)
  - 다크 모드는 Windows 설정을 따라갑니다

## diff 추출 방식 (자동 선택)

| 상황 | 방식 |
|---|---|
| 브랜치가 있고 아직 머지 전 | (a) `git diff $(git merge-base <기준> <브랜치>)..<브랜치>` |
| 브랜치가 삭제됨 (머지 커밋 M) | (b) `git diff M^1..M` |
| squash 머지 / 단일 커밋 | (b) `git diff C^..C` |
| 같은 브랜치가 여러 번 머지됨, 머지 후 재커밋 | 머지별 `M^1..M` + 미머지 구간을 **임시 인덱스에서 차례로 적용해 하나의 누적 diff** 로 만듦 (작업 폴더는 건드리지 않음). 실패하면 구간별 diff 를 합침 |
| PR 번호 | ① 기준 브랜치 머지 메시지의 `pull request #N` → ② Bitbucket REST API (환경 변수 `BITBUCKET_TOKEN`) → ③ Bitbucket Server PR ref `refs/pull-requests/N/from` |
| fast-forward 로 머지됨 | 분기점을 알 수 없으므로 커밋 단위 선택 (건 ID 가 있는 커밋을 미리 선택) |

- 기준 브랜치는 `settings.json` 의 `base_branches`(기본 master, main, develop) 중 **분기점이 가장 가까운 것**을 고릅니다.
- 머지 메시지는 Bitbucket Server(`Merge pull request #N in P/r from feature/x to master`), Bitbucket Cloud(`Merged in feature/x (pull request #N)`), git 기본(`Merge branch 'feature/x'`) 형식을 인식합니다.
- 기준 브랜치에서 feature 로 받아온 변경(master → feature 머지)은 자동으로 빠집니다. feature 브랜치에 직접 올라온 다른 건의 커밋은 빠지지 않으므로, 커밋 메시지에 건 ID 가 없는 커밋이 있으면 경고합니다.

## 판정은 AI 만 합니다

자체 규칙으로 판정하지 않습니다. 정상 / 누락 / 변경 / 추가 판정과 근거는 모두 AI 응답입니다.
**AI 가 응답하지 않으면 결과를 만들지 않고 "AI API 가 동작하지 않습니다" 경고창을 띄웁니다.**

- 비교 시작 시 먼저 AI 연결을 확인하고, 안 되면 diff 추출 전에 바로 경고창
- 도중에 한 파일이라도 재시도(`ai_retries`) 후 실패하거나, 응답이 JSON 이 아니거나, 판정이 빠진 항목이 있으면 중단 → 경고창 (결과 저장 안 함)
- "AI 다시 검증" 이 실패하면 경고창만 뜨고 기존 결과는 그대로
- 상단 **🔌 AI 연결 확인** 버튼으로 언제든 연결 테스트
- 실패한 실행의 호출 기록: `crossreview_out/_ai_failed/<시각>.jsonl`, 요약은 `crossreview_out/ai_history.log`

AI 에 보내기 전에 로컬에서 하는 일은 **어떤 hunk 끼리 같이 보낼지 짝짓는 것**뿐입니다 (판정 아님).

1. 파일 짝: 경로 동일 → 정규화 경로 일치(`path_rules`, 건 ID 치환) → 파일명 일치 → 변경 내용 유사도
2. hunk 짝: 같은 파일 안에서 라인 번호와 무관하게 유사도로 1:1 (`hunk_match_threshold`). 짝이 없으면 "원본에만"/"횡전개에만"
3. 짝 없는 hunk 는 다른 파일까지 찾아 "위치 이동 가능성" 메모를 AI 에 같이 전달

- 파일 하나의 hunk 들을 하나의 프롬프트로 묶어 보냄. `max_prompt_chars` 를 넘으면 항목 단위로 나눠 보냄
- 시스템 프롬프트 고정 (`SYSTEM_PROMPT`): 정상 / 누락 / 변경 / 추가(사유 추정), JSON 응답

## 사내 AI API 연결 - 고칠 곳

**`crossreview.py` 의 `call_llm(system_prompt, user_prompt)` 함수 하나만 고치면 됩니다** (파일에서 `★★★` 로 검색).

- 받는 것: 시스템 프롬프트(판정 기준), 사용자 프롬프트(파일 하나의 hunk 들)
- 돌려줄 것: AI 응답 **문자열**
- 실패 시: 예외를 던지면 됨 (재시도 · 타임아웃 · 로그 · 경고창은 바깥에서 처리)
- 기본 구현은 OpenAI 호환 `chat/completions` 형식 예시입니다. `settings.json` 의 `ai_url`, `ai_model` 과
  환경 변수 `AI_API_KEY`(이름은 `ai_api_key_env` 로 변경 가능)를 읽습니다. 사내 API 형식이 다르면
  요청 body 를 만드는 부분과 응답에서 글자를 꺼내는 마지막 줄만 바꾸면 됩니다.
- 판정 기준/응답 형식을 바꾸려면 바로 위의 `SYSTEM_PROMPT`, 응답 해석은 `parse_ai()` 입니다.

## 결과 파일

```
crossreview_out/<시각>_<원본ID>_vs_<횡전개ID>/
    report.html      보고서 (브라우저로 열람/공유)
    result.json      전체 결과 (화면의 '이전 결과' 로 다시 열기)
    source.diff      원본 누적 diff
    target.diff      횡전개 누적 diff
    ai_calls.jsonl   AI 호출 이력
```

## settings.json 주요 항목

| 키 | 기본값 | 설명 |
|---|---|---|
| `repo_roots` | 홈 폴더 | 이 아래의 git 레포를 목록에 표시 |
| `base_branches` | master, main, develop | 기준 브랜치 후보 |
| `fetch_before_search` | true | 검색 전 `git fetch` (레포당 5분에 한 번) |
| `exclude` | `*.md`, `test/*` | 제외 패턴 기본값 |
| `path_rules` / `content_rules` | [] | `{"side": "both\|source\|target", "from": 정규식, "to": 바꿀 값}` |
| `hunk_match_threshold` / `identical_threshold` | 0.5 / 0.97 | 매칭 / 동일 기준 |
| `ai_url` / `ai_model` | "" | 사내 AI API 주소 / 모델명 (`call_llm()` 기본 구현이 사용) |
| `ai_api_key_env` | AI_API_KEY | API 키를 담은 환경 변수 이름 (키는 파일에 적지 않음) |
| `ai_timeout_sec` / `ai_retries` | 180 / 2 | 호출 1회 제한 시간 / 실패 시 재시도 횟수 |
| `max_prompt_chars` | 30000 | 프롬프트 1회 최대 글자수 |
| `bitbucket_url` / `bitbucket_token_env` | "" / BITBUCKET_TOKEN | PR 번호 API 조회용 (토큰은 환경 변수로) |

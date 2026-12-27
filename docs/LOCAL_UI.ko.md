# ACS 로컬 조회 화면

설치한 ACS가 수집한 기록을 로컬 브라우저에서 조회한다. 별도의 웹 빌드나 Obsidian 설치는 필요 없다. 설치본에 `ui`가 없다면 이 저장소에서 다음 명령을 사용한다.

```powershell
uv run --frozen agent-context-substrate ui
```

기본 경로는 기존 CLI와 같이 설치 설정을 참조한다. 다른 데이터 폴더를 볼 때는 `--project-root`에 **data 폴더를 포함한 상위 폴더**, `--wiki-root`에 위키 폴더를 지정한다. `--no-browser`는 브라우저 자동 실행만 끈다. 기본 포트는 자동 할당되고 종료는 터미널에서 Ctrl+C로 한다.

## 범위와 읽기 방식

- **프로젝트 홈**에서 최근 검증과 작업을 확인한다. 프로젝트 목록은 `data/memory/*.json`에서 가져온다. 목록이 비어 있으면 [작업 명세 등록 방법](MEMORY_POINTERS.ko.md)을 확인한다. 앱 설치나 대화 수집만으로 작업 명세가 생기지는 않는다.
- **기억 탐색**에서 작업을 선택하거나 `/`로 검색창에 이동한 뒤 Enter를 누른다. 작업명, 주제, 구간·근거 ID, 관계를 검색한다. 원문 전체는 검색하지 않는다. 서버는 상태와 마지막 통과 시각을 계산할 때 연결된 구간을 읽는다. 대규모 프로젝트에서는 조회가 느려질 수 있다. 브라우저는 원문 열기를 눌렀을 때만 해당 구간의 마스킹된 메시지를 받는다. 자동 판정은 실제 앱 검증을 보증하지 않는다.
- **검토함**에서 현재 Markdown과 제안 차이, 영향 문서·섹션, 근거를 확인한다. 패치는 제안 생성 당시의 변경 전후를 비교하므로 현재 파일과 다를 수 있다. 원문은 메시지 ID가 명시된 인용만 연다. 파일 보기는 마스킹된 Markdown 텍스트를 표시한다. 미리보기는 기본 제목·목록·강조를 지원하고 HTML과 외부 콘텐츠를 실행하지 않는다. Obsidian 링크는 같은 이름의 보관함이 등록된 경우에 사용한다.
- **운영 · 비용**에서 수집 진단, 마지막 처리 성공, 대기·재시도, 모델별 사용량과 예산 소진 이력을 확인한다. 진단에는 계측 오류도 포함된다. 최근 성공 시각은 파일 무결성 검증 시각과 다르다. SQLite의 미반영 변경 등으로 큐를 안전하게 읽을 수 없으면 미확인으로 표시한다. 예산 소진 이력은 현재 잔액을 뜻하지 않는다. [계측](MEASUREMENTS.ko.md) 경로는 저장소 내부의 `ACS_TOKEN_TELEMETRY_PATH` 또는 기본 `data/index/token_telemetry.jsonl`이다. 요율 파일은 `data/index/token_rates.json`이다. 사용량이나 요율이 불충분하면 비용은 미상이다.

**프로젝트 선택과 `--memory-project`는 작업 및 기억 탐색에만 적용된다.** 검토함과 운영 기록은 지정한 ACS 저장소 전체를 조회한다. 민감한 자료를 분리하려면 별도의 데이터 및 위키 루트를 사용한다.

서버는 127.0.0.1에서만 실행된다. 실행 URL에는 세션 비밀값이 있으므로 공유하지 않는다. 브라우저가 주소에서 비밀값을 제거한 뒤 탭의 세션 저장소에 보관한다. 서버를 재시작하면 새 주소를 사용한다. 마스킹은 경로, 이메일, 토큰 등 알려진 양식에 적용되며 모든 개인정보를 찾아내지는 못한다. 화면에는 승인·편집·실행 기능이 없다.

## CLI 대조와 개발 검증

```powershell
agent-context-substrate ui --json
agent-context-substrate ui --json memory --memory-project acs --query hook
agent-context-substrate ui --json evidence --memory-project acs --item <구간-ID>
agent-context-substrate ui --json reviews
agent-context-substrate ui --json review --item <검토-ID>
agent-context-substrate ui --json review-evidence --item <검토-ID>
agent-context-substrate ui --json operations
```

예시의 ID와 프로젝트는 본인의 값으로 바꾼다. 브라우저와 CLI가 동일한 조회 함수를 사용한다. 아래 검사는 합성 자료를 사용한다. 마지막 명령만 Chrome과 Playwright가 필요하다.

```powershell
uv run --frozen --extra dev python -m pytest -q -p no:cacheprovider
uv run --no-project --with ruff ruff check src tests
uv run --no-project --with playwright --with pytest python -m pytest tests/browser_ui.py -q
```

Windows Python 3.13 전체 검사에서 912건 통과, 16건 건너뜀(심볼릭 링크 권한, zstandard, Hermes 환경). 별도 Chrome 검사에서 1380×920, 390×844 두 조건 모두 통과했다. 검색, 원문 공개 시점과 마스킹, Markdown 텍스트와 변경 비교, 비용 미상, 다시 로드, 조회 전후 파일 내용 일치를 확인했다. 실사용 데이터, Obsidian 외부 앱 실행 및 Ubuntu에서의 이번 변경은 미검증이다.

## 실사용 비교 과제 10건

동일한 프로젝트 복사본에서 정답과 근거를 먼저 확정한다. 기존 CLI와 Obsidian 조합 및 새 화면의 수행 순서를 번갈아 배정한다. 각 과제 제시부터 답과 근거 제출까지 초 단위 시간, 정오, 누락을 두 방식별로 기록한다. 원문과 채점표는 저장소 밖에 보관한다.

1. 진행 중인 작업과 차단된 작업을 구분한다.
2. 마지막 검증 통과 시각과 해당 근거를 찾는다.
3. 특정 결정을 뒷받침하는 메시지 ID를 찾는다.
4. 두 작업이 공유하는 구간과 의존 관계를 확인한다.
5. 교체된 구간과 현재 구간을 구분한다.
6. 수집이 실패한 단계와 사유를 찾는다.
7. 대기·재시도와 조회 불가 상태를 구분한다.
8. 현재 문서와 제안 내용이 다른 부분을 찾는다.
9. 정정의 영향을 받는 문서와 섹션을 찾는다.
10. 미계측 모델과 예산 소진 단계를 찾는다.

저장소 루트에서 표를 만든다. 개인 폴더에 이미 같은 이름의 폴더가 있으면 새 이름을 사용한다.

```powershell
$comparison = Join-Path $env:USERPROFILE 'Documents/ACS-ui-comparison-01'
agent-context-substrate quality-review prepare-tasks --project-root . --output $comparison
```

생성된 `ui-tasks.csv`에서 `suggested_first`에 적힌 방식부터 시작하고, 한 과제의 두 결과를 같은 행에 기록한다. `cli_obsidian_seconds`와 `ui_seconds`에는 각 방식의 시간을 양수로 입력한다. `outcome` 열에는 `correct`(근거까지 맞음), `incorrect`(제출 답변이나 근거가 틀림), `omitted`(답변이나 필요한 근거를 제출하지 못함) 중 하나를 쓴다. 아직 하지 않은 과제는 비워 둔다.

```powershell
agent-context-substrate quality-review score-tasks --project-root . --directory $comparison
```

두 방식 모두 제출하고 시간을 기록한 과제끼리 처리 시간 중앙값을 비교한다. 10건의 쌍이 모두 갖춰지고, UI 중앙값이 CLI·Obsidian 대비 30% 이상 줄며, 오판 건수가 늘지 않아야 기준을 통과한다. 도구는 오판과 누락을 따로 집계하고 둘을 합한 오류 수도 출력한다. 답안이 누락되거나 시간이 빠진 과제가 있으면 증거 부족으로 표시한다.

점수는 입력한 기록에 대한 집계이며 실제 사람 평가 여부는 미확인으로 표시한다. 아직 사람 대상 비교 결과는 없으며, 결과가 확인될 때까지 쓰기 기능 확대는 보류한다.

# ACS 수집 진단과 품질 기준선

대상은 [#30](https://github.com/jjuck/agent-context-substrate/issues/30)과 [#31](https://github.com/jjuck/agent-context-substrate/issues/31)이다. 설치본과 개발본이 같은 코드를 사용하는지 먼저 확인한다. 아래 예시는 PowerShell에서 저장소 루트를 기준으로 실행한다.

## Stop 수집 경로 점검

```powershell
agent-context-substrate doctor-codex --project-root . --json --fail-on-issues
agent-context-substrate health --project-root . --json --fail-on-warn
agent-context-substrate hook-traces --project-root . --adapter codex --limit 20
agent-context-substrate hook-traces --project-root . --adapter claude --limit 20
```

- `doctor-codex`의 `stop_trace`와 `health`의 `hooks`에서 마지막 수신·등록·성공 시각과 미종결 수를 확인한다. 등록 전 실패는 빈 큐에서도 경고한다. 명시적인 실패가 없는 진행 중 작업에는 300초의 유예 시간을 둔다. 수신 자체가 없는 정상 유휴는 경고하지 않는다.
- `hook-traces --trace-id ID`로 한 건의 최초 작업, 교체된 작업 체인, 최종 시도 횟수, 복구 산출물 경로를 확인한다. 기본 로그는 `data/index/{codex,claude}_hook_events.jsonl`이다. 별도 로그를 지정했다면 `--event-log`를 사용한다. 프로젝트 루트를 확인할 수 없는 설정 오류는 해당 프로젝트에 기록할 수 없다.
- 기존 로그에는 추적 ID가 없다. 마지막 등록 이후의 구형 실패는 진단에 포함하되 20건의 증거로 소급 집계하지 않는다. 구형 수신 시각은 등록·실패·건너뜀 기록에서 추정한다. 복구 파일이 사라지면 과거 작업도 미확인으로 표시될 수 있다.
- 실제 앱 검증에는 앱의 적격 Stop을 별도로 대조한다. 누락된 이벤트는 로그만으로 발견할 수 없다. 테스트용 프로젝트와 운영 프로젝트를 섞지 않는다. 최근 20건이 실제 앱의 연속 Stop과 일치하고 `window.receipts`와 `completed_with_artifacts`가 모두 20인지 확인한다. `superseded_with_artifacts`는 그중 후속 작업이 완료된 부분집합이다. 건너뜀은 창에서 제외하며 상단 집계는 전체 로그 기준이다.
- 원본이 이동한 Claude 세션은 같은 ID로 다시 찾는다. 복원할 원본과 일치하는 완료 기록이 모두 없으면 재시도 전에 원본을 복구한다. zstd 디코더가 없으면 훅 실행 Python 3.11~3.13 환경에 `zstandard`를 설치하거나 Python 3.14 이상을 사용한다. 진단 명령은 작업을 재실행하지 않는다.
- 기존 SQLite 큐에 후속 작업 ID와 산출물 필드를 추가한다. 최초 쓰기 전에는 기존 큐를 백업한다. 로그와 상세 출력에는 로컬 경로가 있으므로 공개 이슈에 그대로 올리지 않는다.

## 검색 평가

```powershell
$private = Join-Path $HOME 'Documents/ACS-evaluation'
New-Item -ItemType Directory -Force -Path $private | Out-Null
$corpus = 'tests/fixtures/retrieval_eval_0b'
agent-context-substrate eval-retrieval --corpus $corpus --split development --backend hybrid --compare-recent --repeats 3 --context-chars 12000 --baseline "$corpus/baseline.hybrid.development.json" --fail-on-regression
agent-context-substrate eval-retrieval --corpus $corpus --split holdout --backend hybrid --compare-recent --repeats 3 --context-chars 12000 --json | Set-Content -Encoding utf8 "$private/holdout.json"
```

6개 유형별 10문항을 작업 단위로 개발용 30개와 검증용 30개로 나눈 합성 자료다. 답이 있는 25문항과 답 없는 5문항을 각 분할에 배정한다. 검증용은 비교 대상 확정 후에만 실행하고, 반복 조정에는 개발용을 사용한다. `baseline.*.json`에는 장비에 의존하는 지연을 제외한 지표를 저장한다.

- 질의의 `before`는 배타적 상한이다. 해당 시각 이후와 시각을 알 수 없는 자료를 제외하고 임시 폴더에서 그래프와 색인을 재구성한다. `as_of`는 Atom 이력 조회용이다. 시각이 없는 위키 파일은 `snapshot.json`의 `files`에 `"wiki/Page.md": {"available_at": "2025-01-15T12:00:00Z"}`처럼 등록한다. 소스와 파생본이 여러 번 수정된 경우 과거 버전을 복원하지는 않는다.
- `--live`도 원본 파일을 수정하지 않는다. 구형 자료는 확인 가능한 세션 종료 시각을 보조 기준으로 쓴다. 시점별 자료 범위가 달라 과거의 전체 색인 검색 수치와 직접 비교하지 않는다. 원본 세션 쌍은 작업 연속성 관찰용이며 같은 폴더의 직전 작업이 실제 정답이라는 보장은 없다.
- `conditions`의 질의·스냅샷 지문, 실행 환경, 예산을 맞춰 비교한다. `recent_only`는 질의와 무관하게 최근 3개 세션 문맥을 공급한다. 두 경로의 문맥 한도는 문자 기준이다. 제목과 발췌문의 길이는 실제 모델 과금 토큰과 다르다.
- `metric_counts`는 적중 수와 분모를 제공한다. MRR 분자는 최초 적중 순위 역수의 합이다. 전체 근거 회수율은 요구한 근거가 모두 발견된 질의 비율이다. 검색 p50·p95에는 임시 색인 구축과 질의 재작성 시간이 포함되지 않는다. 금지된 근거 노출, 답 없는 질문에서 결과 반환, 실제 답변의 오답 확정은 각각 별도 지표다.

### 0B 합성 검증셋 기준값

Windows, Python 3.13, 질의 확장 끔, 12,000자, 최근 세션 3개를 기준으로 측정했다. 장비별 지연은 실행 결과 JSON에서 확인한다. 아래 수치는 실제 사용자의 작업 복구 성공률로 해석할 수 없다.

| 검색 경로 | Recall@5 | Recall@10 | 모든 근거 회수@10 | MRR |
|---|---:|---:|---:|---:|
| Lexical | 21/25 | 23/25 | 22/25 | 0.5374 |
| Hybrid | 19/25 | 25/25 | 25/25 | 0.5782 |
| 최근 세션만 | 0/25 | 0/25 | 0/25 | 0 |

최근 세션만 제공하면 관련 없는 시험 기록이 먼저 선택된다. Hybrid에서 정답 근거가 상위 10개에 모두 들어왔지만 금지 근거도 16/25건에서 함께 나왔다. 답이 없는 5건에서 빈 결과를 반환한 건은 0건이다. 이후 재정렬 실험에서는 이 두 지표도 함께 비교한다.

## 사람 검토표

```powershell
$wiki = Join-Path $HOME 'Documents/LLM Wiki'
agent-context-substrate quality-review prepare --project-root . --wiki-root $wiki --output "$private/review-01" --retrieval-report "$private/holdout.json"
agent-context-substrate quality-review score --directory "$private/review-01"
```

새 폴더를 사용한다. 기존 검토표는 덮어쓰지 않는다. `manifest.json`은 ID와 자료 위치, 파일 지문, 모델·버전을 연결한다. 표본은 기본 시드 `acs-0b-v1`과 관찰 가능한 상태·후속 작업 유무를 이용해 골고루 선택한다. 자료가 변경되면 이전 기록을 보존하고 새 표를 만든다. 표와 원문을 저장소에 넣지 않는다.

| 파일 | 작성 방법 |
|---|---|
| summary.csv | 세션 30건을 원문과 대조한다. actual_state에는 completed, active, blocked, unknown 중 하나를 넣는다. 원문의 핵심 결정 수와 복구한 수, 명시된 다음 작업 수와 누락 수, 만들어 낸 다음 작업 수와 근거 없는 완료 건수를 차례로 기록한다. |
| wiki.csv | 주제 10개에서 근거가 필요한 문장 수와 지지된 문장 수를 입력한다. 근거 일치·필수 정보 충족·최신성·가독성·중복 억제를 각각 1~5점으로 평가한다. 마지막 두 열에는 핵심 오류와 유실된 사용자 편집 횟수를 넣는다. |
| answers.csv | 검색 보고서를 지정하면 생성된다. 실제 답변을 허용 근거 및 금지 결론과 대조한다. 잘못된 결론을 확정했으면 1, 그렇지 않으면 0으로 표시한다. 답변을 생성하지 않은 경우 비워 둔다. |

미채점 행은 분모에서 제외한다. 분모가 없으면 값은 null이다. `next_step_miss`는 명시된 다음 작업이 있는 진행·중단 세션 중 하나 이상 누락된 세션의 비율이다. 검토자와 검토 조건은 notes에 남긴다.

## 토큰 계측

```powershell
$env:ACS_TOKEN_TELEMETRY_PATH = Join-Path $private 'usage.jsonl'
# 이 환경을 상속한 ACS 프로세스에서 요약·검색·위키 작업을 실행한다.
agent-context-substrate token-usage --path $env:ACS_TOKEN_TELEMETRY_PATH
Remove-Item Env:ACS_TOKEN_TELEMETRY_PATH
```

기본은 꺼져 있다. 이미 실행 중인 앱·Worker에는 새 셸 환경변수가 자동으로 전달되지 않는다. 다른 경로의 기존 로그와 구분해 새 측정 파일을 사용한다. 입력·출력 본문 대신 호출 단계, 모델, 버전, 입력 해시, 시도 결과와 사용량을 남긴다. 미계측 호출 비율과 각 합계에 포함된 호출 수를 함께 확인한다. 비캐시 입력은 캐시가 포함된 입력에서 읽기 캐시를 한 번만 빼며 두 값이 모두 측정된 호출만 집계한다. 별도 문맥 주입 추정량은 이 합계에 더하지 않는다.

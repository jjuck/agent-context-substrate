# ACS 수집 진단과 품질 기준선

대상은 [#30](https://github.com/jjuck/agent-context-substrate/issues/30)과 [#31](https://github.com/jjuck/agent-context-substrate/issues/31)이다. 설치본과 개발본이 같은 코드를 사용하는지 먼저 확인한다. 아래 예시는 PowerShell에서 저장소 루트를 기준으로 실행한다.

2026-12-27의 [품질 검증 기록](QUALITY_VALIDATION.ko.md)은 기준판과 후보를 같은 평가기로 측정한 결과와 실사용에 필요한 증거를 구분한다. 아래 날짜별 결과는 당시 코드의 기록이다.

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

### 앱의 별도 기록과 대조하기

Codex 앱에서 확인한 적격 Stop을 시간순으로 별도 CSV에 기록한다. UTF-8과 UTF-8 BOM을 지원한다. 첫 행은 `session_id,turn_id`이고 한 줄에 한 쌍을 입력한다. 훅 로그에서 이 명단을 복제하면 훅 자체가 받지 못한 Stop을 발견할 수 없다. 파일은 저장소와 위키 밖에 보관한다.

```powershell
$private = Join-Path $HOME 'Documents/ACS-evaluation'
agent-context-substrate hook-traces --adapter codex --project-root . --expected-stops "$private/expected-stops.csv"
```

- 명단 대조는 ID와 경로를 출력하지 않는다. 한 번만 수신한 이벤트인지, 같은 추적 ID와 턴으로 큐에 등록했는지, 같은 스레드의 최종 작업이 완료됐는지, 복구 JSON이 해당 세션에 속하고 필수 필드가 있는지 확인한다. 세션별 파일은 후속 작업이 덮어쓸 수 있어 과거 바이트까지 증명하지 않는다.
- `all_expected_verified`는 입력한 명단에 대한 판정이다. `twenty_expected_verified`는 서로 다른 20쌍을 정확히 입력했고 순서와 모든 증거가 맞을 때만 참이다. 중복·누락·깨진 기록·검증할 수 없는 큐와 산출물은 실패 사유를 집계한다. 기록 중인 SQLite WAL에만 있는 변경은 읽기 전용 검사에서 아직 보이지 않을 수 있다.
- `unlisted_intervening_receipts`가 0이 아니면 명단 사이의 추가 수신이 같은 앱에서 발생한 적격 Stop인지 대조한다. 순서를 판정할 수 없으면 값은 null이다. 두 플래그 모두 데스크톱 앱 출처나 연속성을 보증하지 않으며 `app_provenance`에 이를 표시한다. CLI 시험과 실제 앱 표본을 합산하지 않는다.

### 데스크톱 완료 기록을 별도로 대조하기

[읽기 전용 대조 스크립트](../scripts/audit_desktop_stops.py)는 명시한 시점 이후 시작부터 종료까지 확인된 데스크톱 턴을 독립적으로 센다. 이미 제한 모드로 설정된 Codex 홈과 설정 파일을 지정한다. 다음 예시의 시작 시점은 실제 설정 적용 시점으로 교체한다. 일반 작업 폴더와 설정의 저장 루트가 같은 경우에는 해당 폴더 한 곳만 지정한다.

```powershell
$homeDir = Join-Path $HOME '.codex'
$config = Join-Path $homeDir 'plugins/agent-context-substrate/local_config.json'
$settings = Get-Content -LiteralPath $config -Raw -Encoding utf8 | ConvertFrom-Json
rtk proxy .venv/Scripts/python.exe scripts/audit_desktop_stops.py --local-config $config --codex-home $homeDir --since '2026-12-23T12:03:20Z' --workspace (Get-Location).Path --workspace $settings.project_root
```

설정에서 허용한 루트와 정확히 일치하는 작업 폴더만 선택한다. 앱 상태 DB와 원본 헤더의 작업 폴더·세션·출처를 대조하고, CLI·파생 세션·미완료·중단·시작 시점을 가로지른 작업은 완료 수에 넣지 않는다. 압축·이동·미확인 자료와 시간 순서 문제는 별도 항목으로 확인한다. 원본은 읽는 시점의 파일 크기까지만 확인한다. 검사용 ID 목록은 임시 폴더에서 대조한 뒤 정리하며 표준 출력에는 집계만 남긴다.

`receipt_comparison.verified_completed`는 복구 산출물까지 확인한 수다. `verified_superseded`는 그중 후속 작업으로 대체된 수다. 상태 DB·대화·훅 로그의 관찰 시점은 조금씩 다를 수 있다. 턴 완료만으로 앱이 Stop을 보내야 했는지, 연속 20건이 맞는지 확정할 수 없다. 위 CSV 대조와 실제 앱 확인을 함께 사용한다.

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

### 일반 지식 검색 재정렬 결과 · 2026-12-23

위 표와 같은 합성 검증용 30문항을 사용했다. 기존 기준선 파일은 그대로 유지한다. 일반 지식 검색에서 한국어 조사와 영문 복수형을 처리하고, 질의 핵심어의 일치 개수와 코드 식별자, 이유·후속 작업·정정 같은 질문 의도를 반영했다. 날짜를 요청하면 날짜 근거가 있는 구절을 확인한다. 날짜 형식이나 파싱 방법을 묻는 질문에는 날짜 값을 요구하지 않는다.

| 검색 경로 | 상위 5개 적중 | 상위 10개 적중 | 모든 근거 회수@10 | MRR | 금지 근거 노출@10 | 답 없는 질문에 빈 결과 |
|---|---:|---:|---:|---:|---:|---:|
| Lexical | 25/25 | 25/25 | 25/25 | 1.0000 | 9/25 | 5/5 |
| Hybrid | 25/25 | 25/25 | 25/25 | 0.9600 | 9/25 | 5/5 |

금지 근거는 해당 질문에서 정답으로 삼으면 안 되는 자료다. 첫 정답 순위가 높아져도 하위 결과에 잘못된 자료가 섞일 수 있다. 이 평가는 일반 지식 검색에 한정한다. 별도의 프로젝트 관계 검색과 대화 검색, 복구 모드 또는 실제 모델의 응답 정확도에 그대로 적용하지 않는다. 날짜 형식과 질문 유형 분류는 규칙 기반이다.

### 시험 자료 구분과 실제 대화 재생 · 2026-12-25

같은 작업명을 포함하는 별도 시험 환경 자료가 재개·결정 이유·정정 질의에서 실제 근거와 함께 노출됐다. 개발용 25문항 중 13건이 이 유형이었다. 일반 지식 검색에서 시험 자료임을 밝히면서 적용 대상이 아니라고 명시한 구절을 제외한다. 시험값 자체를 묻는 경우에는 조회할 수 있다. 한 문단에 시험값과 실제 결정이 있으면 제외 구간 밖의 근거로 발췌문을 다시 만든다. 전체 원문은 그대로 유지한다. 표기가 없거나 서로 다른 문단에 흩어져 있으면 놓칠 수 있다.

기존 설치본과 변경본을 같은 합성 검증용 자료로 비교했다. 어휘 검색과 혼합 검색 모두 금지 근거 노출은 **9/25 → 0/25**였다. 두 방식 모두 상위 5개 적중과 상위 10개 전체 근거 회수는 각각 25/25, 무응답 정답은 5/5를 유지했다. 첫 정답 순위 점수(MRR)는 각각 1.0000, 0.9600으로 같았다. 같은 형식의 시험 자료가 반복되는 회귀 검증이다. 실제 오답률을 의미하지 않는다.

실제 검색은 [세션 검증 기록](LIVE_VALIDATION.ko.md)을 참고한다. 실제 대화의 혼동 가능 자료는 검색 전 정한 경쟁 근거와 대조했다. 합성 자료의 금지 근거 ID와 정의·분모가 다르다.

### 요청별 요약과 최신성 측정 · 2026-12-25

1. 기존 패킷은 보존한다. 승인된 같은 대화의 복사본에서 이전 실행본과 후보 실행본으로 각각 패킷을 생성한다. 대화 색인도 분리한다.
2. 동일 질문에서 미리보기만으로 필요한 근거가 모두 보이는지, 첫 결과 또는 상위 5개를 열면 확인할 수 있는지 구분한다. 대화 검색은 같은 세션에서 최대 2개다. 답이 없는 질문은 빈 결과와 미검증 안내를 구분한다.
3. 최신값과 과거값을 따로 질문한다. 원본 시각과 가져온 순서를 뒤집고, 시간대·동일 날짜·시각 누락을 포함한다. 원본 메시지와 시각이 맞는지 확인하고 기존 구절 참조를 다시 연다.
4. 다른 작업의 수치가 섞인 질문 수도 별도로 기록한다. 이번 [실제 재생 결과](LIVE_VALIDATION.ko.md)는 개발 중 반복 확인한 표본이다. 이후 별도 세션과 다른 단위로 재평가한다.

### 환경·시점 구분 회귀 시험 · 2026-12-25

한국어·영어 질문 10개와 서로 다른 6개 가상 Codex 세션을 고정했다. 최종화 파이프라인을 거쳐 패킷과 원문을 만든다. 최신·초기 값과 환경 간 비교를 포함해 8문항은 기대하는 값과 섞이면 안 되는 값을 지정했고, 나머지 2문항은 요청한 측정값이 없다. 아래 표는 상위 5개 제목과 미리보기에서 판정한 결과다. [실제 대화](LIVE_VALIDATION.ko.md)는 원문까지 열어 채점하므로 기준이 다르다.

| 경로 | 첫 결과 적중 | 필요한 값 모두 반환 | 다른 환경·시점 값 노출 | 미측정 시 빈 결과 |
|---|---:|---:|---:|---:|
| 지식 어휘 검색 | 8→8/8 | 7→8/8 | 4→0/8 | 0→2/2 |
| 지식 혼합 검색 | 6→8/8 | 5→8/8 | 7→0/8 | 0→2/2 |
| 대화 검색 | 8→8/8 | 8→8/8 | 8→0/8 | 0→2/2 |

이 자료의 혼합 검색은 세션 후보를 병합한다. 위키와 원자 지식 문서가 없는 자료다. 실제 위키 문서를 색인하는 별도 시험에서 실행 환경별 소제목을 확인했다. 아래 명령은 현재 작업본을 검증한다.

```powershell
uv run pytest -q -s tests/test_evidence_scope_eval.py
uv run pytest -q tests/test_measurement_attribution.py tests/test_conversation_index.py tests/test_query_expansion.py
```

별도 성능 점검에서는 Windows Python 3.13.3과 SQLite 3.47.1에서 가상 대화 20세션, 960구절, 질문 7개를 사용했다. 직전 설치본과 세션별 상한 옵션을 추가하기 직전의 후보를 단일 스레드에서 교대로 실행했다. 빌드별로 색인 생성 포함 56회, 기존 색인 사용 504회를 측정했다. OS 파일 캐시는 유지했다.

| 검색 | 직전 빌드 중앙값 / 95백분위 | 후보 중앙값 / 95백분위 |
|---|---:|---:|
| 색인 생성 포함 | 69.66 / 95.44 ms | 71.98 / 82.78 ms |
| 기존 색인 사용 | 6.64 / 8.14 ms | 8.48 / 14.99 ms |

환경을 구분하는 문장 검사에 시간이 더 든다. 환경 간 비교 질문은 중앙값 7.16→14.68 ms였다. 실행 시점에 따라 이전 설치본의 시간도 크게 달라졌으므로 같은 실행 안의 상대 비교에만 쓴다.

## 사람 검토표

```powershell
$wiki = Join-Path $HOME 'Documents/LLM Wiki'
agent-context-substrate quality-review prepare --project-root . --wiki-root $wiki --output "$private/review-01" --retrieval-report "$private/holdout.json"
agent-context-substrate quality-review score --directory "$private/review-01" --project-root . --wiki-root $wiki --retrieval-report "$private/holdout.json"
```

새 폴더를 사용한다. 기존 검토표는 덮어쓰지 않는다. `manifest.json`은 ID와 자료 위치, 파일 지문, 모델·버전을 연결한다. 표본은 기본 시드 `acs-0b-v1`과 관찰 가능한 상태·후속 작업 유무를 이용해 골고루 선택한다. 자료가 변경되면 이전 기록을 보존하고 새 표를 만든다. 표와 원문을 저장소에 넣지 않는다.

| 파일 | 작성 방법 |
|---|---|
| summary.csv | 세션 30건을 원문과 대조한다. actual_state에는 completed, active, blocked, unknown 중 하나를 넣는다. 원문의 핵심 결정 수와 복구한 수, 명시된 다음 작업 수와 누락 수, 만들어 낸 다음 작업 수와 근거 없는 완료 건수를 차례로 기록한다. |
| wiki.csv | 주제 10개에서 근거가 필요한 문장 수와 지지된 문장 수를 입력한다. 근거 일치·필수 정보 충족·최신성·가독성·중복 억제를 각각 1~5점으로 평가한다. 마지막 두 열에는 핵심 오류와 유실된 사용자 편집 횟수를 넣는다. |
| answers.csv | 검색 보고서를 지정하면 생성된다. 실제 답변을 허용 근거 및 금지 결론과 대조한다. 잘못된 결론을 확정했으면 1, 그렇지 않으면 0으로 표시한다. 답변을 생성하지 않은 경우 비워 둔다. |

미채점 행은 분모에서 제외한다. 분모가 없으면 값은 null이다. `next_step_miss`는 명시된 다음 작업이 있는 진행·중단 세션 중 하나 이상 누락된 세션의 비율이다. 검토자와 검토 조건은 notes에 남긴다.

위키가 없거나 검색 답변만 평가할 때는 아래처럼 필요한 검토표만 만든다. `--topics 0`이면 위키 위치를 읽지 않는다. `--sessions 0`이면 실세션 원문 표본을 만들지 않는다. 응답 검토에는 합성 검증용 30문항을 포함한 검색 보고서와 별도로 작성한 실제 답변이 필요하다.

```powershell
agent-context-substrate quality-review prepare --project-root . --sessions 0 --topics 0 --retrieval-report "$private/holdout.json" --output "$private/answers-01"
agent-context-substrate quality-review score --directory "$private/answers-01" --retrieval-report "$private/holdout.json"
agent-context-substrate quality-review prepare-tasks --project-root . --output "$private/tasks-01"
agent-context-substrate quality-review score-tasks --project-root . --directory "$private/tasks-01"
```

검토표의 `acceptance.status`는 표본이 부족하거나 분모가 없으면 `insufficient_evidence`, 충분한 검토에서 기준을 충족하면 `passed`, 미달하면 `failed`다. 해당 표본을 모두 채점해야 한다. 요약 30세션, 위키 10주제, 답변 30문항의 기준을 각각 적용한다. 요약에서는 완료와 미완료를 포함하고 답변에서는 근거 없는 질문의 잘못된 확정을 별도로 확인한다. 사람이 검토했다는 사실과 표본의 출처는 CSV만으로 입증할 수 없어 `review_provenance.status`를 `unverified`로 표시한다.

`score`에 원본 위치를 하나라도 지정하면 표본이 있는 각 영역의 경로가 모두 필요하다. 세션은 `--project-root`, 위키는 `--wiki-root`, 답변은 `--retrieval-report`를 지정한다. 원문·요약·위키와 보고서를 표본 추출 시점의 지문과 대조하고 보고서의 문항 순서와 분류도 확인한다. 누락·교체가 있으면 채점을 중단한다. `source_integrity.status`는 전체 대조 통과 시 `verified_unchanged`, 원본 위치 없이 CSV만 계산할 때는 `unchecked`다. 원본의 동일성을 확인해도 평점의 정확성은 별도 검토가 필요하다.

화면 검증은 [동일 과제 10개](LOCAL_UI.ko.md)를 CLI·Obsidian 조합과 읽기 전용 화면으로 각각 수행한다. ID와 과제 문구를 유지한다. 행 순서를 바꿔도 되지만 과제를 교체하면 채점이 거부된다. 모두 제출·채점·측정한 경우만 두 방식의 시간 중앙값과 오판 수를 비교한다. 누락된 과제는 오류로 집계하고 승인은 보류한다.

## 토큰 계측

```powershell
$env:ACS_TOKEN_TELEMETRY_PATH = Join-Path $private 'usage.jsonl'
# 이 환경을 상속한 ACS 프로세스에서 요약·검색·위키 작업을 실행한다.
agent-context-substrate token-usage --path $env:ACS_TOKEN_TELEMETRY_PATH
Remove-Item Env:ACS_TOKEN_TELEMETRY_PATH
```

기본은 꺼져 있다. 이미 실행 중인 앱·Worker에는 새 셸 환경변수가 자동으로 전달되지 않는다. 다른 경로의 기존 로그와 구분해 새 측정 파일을 사용한다. 입력·출력 본문 대신 호출 단계, 모델, 버전, 입력 해시, 시도 결과와 사용량을 남긴다. 미계측 호출 비율과 각 합계에 포함된 호출 수를 함께 확인한다. 비캐시 입력은 캐시가 포함된 입력에서 읽기 캐시를 한 번만 빼며 두 값이 모두 측정된 호출만 집계한다. 별도 문맥 주입 추정량은 이 합계에 더하지 않는다.

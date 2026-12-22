# 위키 근거 검토와 비용 측정

[#35](https://github.com/jjuck/agent-context-substrate/issues/35)와 [#36](https://github.com/jjuck/agent-context-substrate/issues/36)의 운영 절차다. 아래 PowerShell 예시는 ACS가 설치된 환경에서 실행한다. 위키 원문과 검토 기록은 외부로 공유하지 않는다.

## 주제와 근거

- `wiki-compile --define`으로 등록한 페이지와 대체 이름은 주제 문서 경로가 맡는다. 문장 패치 경로는 이 대상을 계획·적용 단계에서 제외한다. 이름·별칭 충돌과 공백과 대소문자를 정규화한 동일 범위를 거부한다. 의미상 비슷한 주제는 사람이 확인한다.
- 문장·표 행별로 섹션, 메모 번호, 세션, 인용, 가능한 경우 원문 메시지 ID를 기록한다. 승인된 정정·철회가 영향을 준 페이지는 기본 검색에서 제외하고 `wiki-review --wiki-root`에서 영향 섹션과 출처를 보여 준다. 기존 문서의 인용 관계가 없으면 본문 및 참조 문자열을 대조하므로 의역을 모두 감지하지는 못한다.
- 게시 전에 기존 수동 편집, 원문 변경, 근거 무효화, 미해결 충돌을 검사한다. 검증 결과에 conflict가 있으면 양쪽 출처를 검토한 뒤 재작성한다. 판정기 오류는 일시적인 연결·시간 초과 등만 제한적으로 재시도한다.
- `--publish`는 diff를 보여 준다. 실제 쓰기는 `--publish --yes`로 구분한다. 백업과 작업 기록은 `data/wiki_patches/compile-backups/`에 둔다. 중단된 게시 작업은 다음 게시에서 복구하며, 복구 중 제3의 파일 내용이 발견되면 자동 덮어쓰기를 거부한다.
- `wiki-review`의 patch와 compile별 집계는 이벤트 기록을 시작한 시점부터 유효하다. 대기 일수는 기록된 대기 구간의 합계이며 편집 시간은 직접 기록한 값만 합산한다. 검토 시간이 0이면 아직 입력하지 않았을 수도 있다.

```powershell
$wiki = Join-Path $HOME 'Documents/LLM Wiki'
agent-context-substrate wiki-review --project-root . --wiki-root $wiki
agent-context-substrate wiki-compile --project-root . --wiki-root $wiki
agent-context-substrate wiki-compile --project-root . --wiki-root $wiki --topic '주제 이름' --build --incremental --escalate-read
agent-context-substrate wiki-compile --project-root . --wiki-root $wiki --topic '주제 이름' --publish
```

`--incremental`은 이전 검증본의 섹션 구성이 유효하고 바뀐 메모가 일부 섹션에만 대응하면 해당 섹션만 다시 작성한다. 정의·요약·용어 변경, 메모 추가·삭제, 정정 판 변경, 불명확한 대응, 모델이나 스키마 변경 등에서는 전체 작성으로 돌아갈 수 있다. 사실 검증에서는 다른 근거의 모순도 확인한다. 변경되지 않은 동일한 검증 요청만 재사용한다. `--force`는 재작성을 강제한다.

`--escalate-read`는 인용 검증이 실패하면 check 모델로 한 번 재검증한다. 예를 들어 `--model read:claude=haiku --model check:claude=sonnet`으로 구분한다. 같은 모델·effort를 지정하면 추가 호출하지 않는다. 인증 오류나 예산 소진이 상위 모델 호출의 근거가 되지 않는다. 실제 가격과 사용 가능 모델은 별도 확인한다.

## 10개 주제 검토

```powershell
$private = Join-Path $HOME 'Documents/ACS-evaluation'
agent-context-substrate wiki-review --project-root . --prepare-before "$private/before" --prepare-after "$private/after" --output "$private/wiki-review-01" --topics 10
agent-context-substrate wiki-review --project-root . --score "$private/wiki-review-01"
```

두 디렉터리에서 상대 경로가 같은 문서 10개를 골라 원문과 지문을 고정한다. wiki-paired.csv의 전후 20행에 원문 근거를 확인한 사람이 수치와 출처를 기록한다. 10개 이상 전부 검토하고 근거 지지율 95% 이상, 각 항목 평균 4/5 이상, 핵심 오류와 편집 손실 0건이어야 통과한다. 주제 합병으로 파일 이름이 바뀐 경우 같은 주제끼리 맞춘 사본을 사용한다.

## 사용량 수집과 상한 적용

계측은 기본적으로 꺼져 있다. 7일간 기록한 뒤 추천값을 검토한다. 아래 설정은 이 셸에서 새로 시작하는 프로세스에 적용된다. 실행 중인 앱의 환경은 바뀌지 않는다.

```powershell
$private = Join-Path $HOME 'Documents/ACS-evaluation'
New-Item -ItemType Directory -Force -Path $private | Out-Null
$env:ACS_TOKEN_TELEMETRY_PATH = Join-Path $private 'usage.jsonl'
$env:ACS_CONTEXT_PROFILE = 'standard'
agent-context-substrate token-usage --path $env:ACS_TOKEN_TELEMETRY_PATH
```

- standard는 일반 검색 결과 약 1,500토큰, deep은 약 4,000토큰이다. 검색 시 `--context-profile deep`으로 변경한다. 두 프로필의 SessionStart는 검색 안내까지 포함해 약 600토큰과 4,000자 상한을 적용한다. ASCII 4자, 나머지 1자를 각각 1토큰으로 추정한다. 모델 실측과 구분한다.
- budget_recommendations는 오늘을 제외한 UTC 7일에 매일 계측된 입력이 있고 해당 호출들의 입력 누락이 없을 때 계산한다. 일별 총량·단계별 일별 합계·단계별 호출량 각각의 p95에 20% 여유를 더한다. 자동으로 설정하지 않는다.
- 검토한 정수 상한만 별도 JSON에 담아 `$env:ACS_TOKEN_BUDGET_CONFIG = Join-Path $private 'limits.json'`으로 지정한다. daily_input_tokens는 하루 합계, daily_stage_input_tokens는 단계별 하루 합계, stage_input_tokens는 단계별 단일 호출 상한이다. 0은 차단이며, 생략한 범위는 별도로 제한하지 않는다. 동일 예산을 공유할 프로세스에는 동일한 절대 경로를 지정한다.
- 공급자 호출 전 프롬프트와 스키마의 UTF-8 바이트 수로 보수적으로 예약한다. 실측 입력으로 정산하므로 숨은 문맥·다중 턴으로 실사용량이 예상을 넘을 수 있다. 공급자 과금의 절대 상한은 아니다. 측정값이 없거나 프로세스가 중단되면 예약을 유지한다. 추천값이 이 보수적 추정치보다 작을 수 있어 실제 요청 크기를 함께 확인한다.
- 예산이 설정되면 Stop은 큐 등록으로 돌아가며 백그라운드 Worker가 처리한다. 모델 한도가 소진돼도 원문 저장과 로컬 검색을 유지한다. 위키 작성 도중 소진되면 게시를 차단한다. 다음 예산 구간에 같은 build 명령을 실행해 저장된 읽기·초안·검증 단계부터 재개한다.
- 한도를 해제하려면 해당 셸에서 `Remove-Item Env:ACS_TOKEN_BUDGET_CONFIG`를 사용한다. 측정 파일과 예약 DB는 개인 경로에 둔다.

## 동일 품질의 비용 비교

각 측정군마다 새 JSONL을 쓰고 동일한 작업을 수행할 때 `ACS_TELEMETRY_TASK_ID`에 같은 ID를 지정한다. 작업을 실제로 검토한 다음만 verdict를 기록한다. 실행 성공 자체는 품질 판정이 아니다.

```powershell
$env:ACS_TELEMETRY_TASK_ID = 'task-01'
# 해당 작업을 이 셸에서 실행하고 출력과 근거를 검토한다.
agent-context-substrate token-quality --task-id task-01 --quality-version review-v1 --verdict pass
agent-context-substrate token-usage --path "$private/candidate.jsonl" --baseline "$private/baseline.jsonl"
```

모든 호출이 작업에 귀속되고 두 집합의 작업·검토 버전과 통과 판정이 일치하며 입력과 캐시값이 모두 측정되어야 절감률을 계산한다. 출력, 지연, 재시도, 미계측 비율과 별도 문맥 주입량도 살핀다. `--rates rates.json`은 확인한 동일 통화의 백만 토큰당 단가를 사용한다. 예시 형식은 `{"currency":"USD","models":{"provider/model":{"input":1,"cached":0.1,"output":2}}}`이며 숫자는 예시다. 캐시 쓰기 등 별도 요율이 필요한 경우 이 단순 요율표로 총비용을 확정하지 않는다.

## 재현 가능한 로컬 실험

```powershell
python scripts/benchmark_wiki.py
python -m pytest -q tests/test_wiki_compile.py tests/test_wiki_safety.py tests/test_token_budget.py tests/test_cost_paths.py
```

합성 10개 주제에서 섹션 하나의 근거만 변경하고 전체 재작성과 비교한다. 이 실험은 결정적인 모의 작성기를 쓰며, 동일 결과와 요청의 바이트 크기를 확인한다. 실제 모델 토큰, 원문과 대조한 사람의 품질 판정 및 7일 사용량 기준을 대체하지 않는다.

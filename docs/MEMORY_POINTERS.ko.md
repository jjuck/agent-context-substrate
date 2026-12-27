# 작업과 원문 연결하기

[#32](https://github.com/jjuck/agent-context-substrate/issues/32)의 첫 구현은 사람이 연결을 지정한다. ACS 저장소 루트와 기억 대상 프로젝트를 구분한다. 원본 메시지는 기존 export에만 남긴다. 전역 검색 순위에는 영향을 주지 않는다.

## 1. 프로젝트 연결 명세

아래는 합성 예제다. 실제로 가져올 때는 로컬 JSON 파일에 프로젝트 별칭, 원본 세션 ID, 메시지 ID와 선택적인 Atom 참조를 채운다. 별칭은 해당 프로젝트의 절대 작업 경로다. 이전 위치와 worktree 경로를 함께 등록할 수 있다. 다른 프로젝트의 별칭과 겹치거나 이미 귀속된 세션을 다시 등록하면 거부한다.

```json
{
  "project_id": "acs",
  "base_revision": 0,
  "aliases": ["C:/work/acs", "C:/branches/acs"],
  "tasks": [
    {"id":"hook","topic":"codex","title":"Stop 오류 확인","episodes":["test","app"]},
    {"id":"queue","title":"큐 등록 확인","episodes":["test"]}
  ],
  "episodes": [
    {"id":"test","source":"codex","session_id":"a","start":3,"end":5,"atoms":["claim:c1"]},
    {"id":"app","source":"claude-code","session_id":"b","start":1,"end":1}
  ]
}
```

- `source`는 codex, claude-code, hermes 중 하나다. 원문 위치는 순서대로 `data/exports/raw/codex`, `data/exports/raw/claude`, `data/exports` 아래의 세션 ID 기반 JSON 또는 JSON.gz다. Hermes의 채널 이름은 세션 헤더에 남는다. cwd가 없는 Hermes 자료는 명시적 세션 배정을 사용한다.
- `start`와 `end`는 줄 번호가 아닌 메시지 ID이고 양 끝을 포함한다. 중간 ID가 건너뛰어도 저장된 순서를 사용한다. `atoms`는 생략할 수 있다. 제공하면 해당 세션의 인용 메시지가 모두 구간에 속해야 한다. 구형 Hermes 기본 접두사는 명시적으로 지정한 세션의 원본이 단 한 어댑터에 존재할 때만 해석한다.
- 프로젝트·주제·작업·구간 ID에는 영문, 숫자, 점, 밑줄, 하이픈을 쓴다. 한글 제목은 title에 넣는다. 폴더 이동 시 이전 별칭을 유지하고 새 경로를 추가한다. 전체 명세를 다시 제출할 때 직전 revision을 base_revision으로 넣는다. 동일 명세 재실행은 새 판을 만들지 않는다.
- 같은 ID로 다른 원문을 덮어쓸 수 없다. 재분할할 때는 기존 구간을 명세에서 제거하고 새 구간마다 `"replaces":"test"`처럼 이전 ID를 적는다. 작업의 episodes 목록도 갱신한다. 하나의 원문 구간을 여러 작업에 연결할 수 있다.

## 2. 가져오기와 조회

```powershell
agent-context-substrate memory-index --project-root . --project-id acs --spec "$HOME/acs-links.json"
agent-context-substrate memory-index --project-root . --project-id acs
agent-context-substrate expand-hit --project-root . --memory-project acs --hit-id episode:test --json
agent-context-substrate expand-hit --project-root . --memory-project acs --hit-id c1 --revision 1 --json
agent-context-substrate expand-hit --project-root . --memory-project acs --hit-id claim:c1 --as-of 2026-12-21T12:00:00+09:00 --json
agent-context-substrate memory-index --project-root . --project-id acs --rebuild
```

`--spec`는 프로젝트별 판 이력을 `data/memory/<project>.json`에 기록하고 파생 TopicMap과 역참조를 `data/index/memory/<project>.json`에 만든다. `--rebuild`는 파생 파일만 갱신한다. 나머지 조회는 읽기 전용이며 오래된 파생 파일을 신뢰하지 않는다. 두 경로는 Git에서 제외된다. 프로젝트 범위는 잘못된 참조 방지용이며 운영체제 접근 권한을 대체하지 않는다.

`graph.nodes`의 episode에 저장된 hit_id, `episode:<id>`, 연결한 Atom의 원래 ID나 종류가 붙은 ID, 기존 Atom 검색 hit_id를 사용할 수 있다. 프로젝트를 생략한 기존 검색 결과 확장 동작은 유지한다. `reverse`에서 구간을 참조하는 작업과 세션·Atom별 구간을 찾을 수 있다.

`--revision`은 연결 명세의 판을 지정한다. `--as-of`는 시간대가 있는 ISO 시각으로 당시의 연결 명세와 정정 원장을 함께 조회한다. 원문은 별도 보관하지 않으므로 과거 판도 파일과 지문이 일치해야 열린다.

Atom은 요약에서 뽑은 결정이나 주장처럼 근거와 연결된 정보 한 건이다. 저장된 `content_key`는 문장의 표기를 정리한 뒤 계산한 식별값이다. 예전 자료에 이 값이 없으면 현재 문장으로 계산한다. 값이 있는데 문장과 일치하지 않으면 해당 행을 검색 결과에서 제외하고, 연결된 구간을 열 때는 `unavailable`을 반환한다. 원문과 승인된 정정 내역을 먼저 확인한다. 색인을 다시 만들어도 잘못 저장된 문장과 식별값이 복구되지는 않는다.

| 상태 | 의미 |
|---|---|
| ok / archived | 현재 파일 또는 압축 원본에서 지문이 일치한 메시지만 반환 |
| missing / unavailable | 해당 판·파일·구간 부재 또는 읽기·검증 실패 |
| restricted | 프로젝트나 출처가 다르거나 읽을 권한이 없음 |
| withdrawn | 정정·철회된 근거가 포함되어 현재 본문을 보류 |
| changed | 원문 지문 또는 연결된 Atom의 내용 변경 |
| replaced / ambiguous | 재분할 또는 복수 후보. candidates를 확인해 명시적으로 선택 |

## 3. 격리된 재현

```powershell
python -m pytest -q tests/test_memory_pointers.py
```

합성 훅 사례는 수정 기록과 임시 큐 성공을 한 구간에, 실제 앱 검증 대기를 별도 세션에 둔다. 두 작업에서 같은 구간을 열고 조회 전후 파일 크기·수정 시각이 같은지 검사한다. 운영 큐나 위키는 변경하지 않는다.

## 4. 프로젝트 범위 검색 실험 (#33)

기본 검색과 SessionStart는 기존 동작을 유지한다. 프로젝트를 명시해야 새 검색이 실행된다. 먼저 위 명세를 가져온다. 아래 예시는 기존 명세의 최상위 필드에 추가할 수 있는 관계 목록이다. 실제 연결에는 근거가 필요하다.

```json
{
  "relations": [
    {"source":"hook","type":"depends_on","target":"queue","evidence":"test"},
    {"source":"hook","type":"resolved_by","target":"test","basis":"inferred","status":"proposed"}
  ]
}
```

- `continues`는 현재 작업에서 이전 작업으로, `depends_on`은 선행 작업으로 향한다. `resolved_by`는 작업에서 해결 근거인 Episode로 향하고 별도 evidence가 없으면 대상 자체를 근거로 쓴다.
- 같은 경로나 제목만으로 연결하지 않는다. `basis: inferred`는 기본 proposed다. 사람이 검토한 뒤 명세에 `approved: true`와 `status: active`를 함께 지정한다. 예시의 격리 큐 검증은 실제 앱 해결 근거로 승인하지 않는다. 명세에서 관계를 삭제할 때는 새 base_revision을 적용한다.
- 과거 판은 `--as-of`로 지정한다. 현재 시점에서 historical·proposed 관계, 근거가 철회되거나 손상된 연결은 확장하지 않는다. 역참조 키는 `incoming:task:<id>` 또는 `incoming:episode:<id>`다.

```powershell
agent-context-substrate search-knowledge --project-root . --memory-project acs --query "Stop 오류" --memory-stage tree --json
agent-context-substrate search-knowledge --project-root . --memory-project acs --query "Stop 오류" --memory-stage relations --edge-type depends_on --direction out --graph-budget 5 --json
agent-context-substrate search-knowledge --project-root . --memory-project acs --query "Stop 오류" --memory-stage episodes --context-chars 12000 --context-tokens 4000 --json
```

`tree`는 작업 제목·주제 및 해당 프로젝트에 연결된 Atom을 검색한다. 공개 범위가 확인된 Atom의 FTS5 순위를 RRF로 합치고, 세션 재개·심볼·결정 이유·시간 표현을 구분한다. `relations`는 상위 5개 후보에서 근거가 있는 관계를 한 단계만 따라간다. 방향, 관계 종류, 허브 한도와 검색 예산을 적용한다. `episodes`는 여기에 원문 구간 재정렬을 추가한다. Atom이 없는 구간의 원문 직접 탐색은 처음 50개로 제한한다. 대규모 프로젝트의 전수 원문 검색은 별도로 recall을 사용한다.

기본 후보 상한은 50개다. 결과의 provenance에 route, path, 세션과 근거 ID가 포함된다. 반환한 hit_id를 같은 프로젝트의 expand-hit에 전달하면 원문을 연다. 과거 조회는 같은 --as-of를 전달한다. 프로젝트에 연결되지 않은 Wiki·전역 원문을 그대로 노출하지 않는다. 이 경로는 knowledge 모드 전용이며 질의 확장, 이력 포함, include-raw와 조합하지 않는다.

문자 한도는 제목과 본문 발췌 합계다. 선택적인 토큰 한도는 반환할 JSON 목록을 UTF-8로 인코딩한 바이트 수를 상한으로 쓰는 보수적 추정이다. 모델 자체의 토큰 계측과 다르다. 진단은 Python의 `search_knowledge(..., diagnostics={})`에 빈 사전을 전달해 경로·그래프 로딩 시간·제외된 구간별 사유를 확인할 수 있다.

## 5. 비교 측정

```powershell
python scripts/benchmark_memory.py --split development --repeats 3
python scripts/benchmark_memory.py --split development --auto --interleave --repeats 10
python scripts/benchmark_memory.py --split holdout --interleave --repeats 10
python scripts/benchmark_memory.py --split holdout --auto --interleave --repeats 10
python -m pytest -q tests/test_memory_search.py tests/test_memory_pointers.py
```

기존 0B 합성 자료를 시점에 따라 필터링한 뒤 임시 폴더에서 원문 구간을 만든다. 자료 본문의 한영 주제 표제를 작업 제목으로 쓰고, 별도 시험용 작업공간은 연결하지 않는다. 앞뒤 세션이 명시된 기록만 continues로 연결한다. 이 작업은 질의 및 정답 라벨을 읽지 않는다. 프로젝트 범위와 제목이라는 추가 정보가 있으므로 기존 검색 대비 차이 전체를 관계 그래프 효과로 해석할 수 없다.

### 2026-12-27 설치 후보 재측정

`--interleave`는 같은 질문의 다섯 검색 경로를 번갈아 실행한다. 5회 단위로 각 경로가 실행되는 순번을 맞춘다. 10회면 어느 경로 직후에 실행하는지도 균형을 이룬다. 첫 검색 결과를 채점하고 반복 중 순위나 근거가 바뀌면 `conditions.stable`을 거짓으로 기록하고 종료 코드 1을 반환한다. 아래는 저장소에서 빌드한 휠을 직접 실행하는 명령이다.

```powershell
$wheel = (Get-ChildItem dist/quality-v25/*.whl).FullName
@'
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_path("scripts/benchmark_memory.py", run_name="__main__")
'@ | python -I -B - $wheel --split holdout --auto --interleave --repeats 10
```

[동일 후보 휠](QUALITY_VALIDATION.ko.md)로 일반 혼합 검색과 작업 트리·관계·구간 경로를 비교했다. Windows Python 3.13에서 12,000자 한도, 질문당 10회 교차 실행의 중앙값, 자동 구간 분할을 적용한 검증 결과다. 회수는 허용된 근거를 하나 이상 찾은 문항 수, 전체 근거는 필요한 것을 모두 찾은 문항 수다.

| 방식 | 회수@5 | 전체 근거@5 | MRR | 금지@10 | 답 없을 때 빈 결과 | p50 / p95 (ms) |
|---|---:|---:|---:|---:|---:|---:|
| 일반 혼합 | 25/25 | 25/25 | 0.96 | 0/25 | 5/5 | 11.455 / 19.982 |
| 최근 3개 세션 | 0/25 | 0/25 | 0.00 | 0/25 | 0/5 | 7.512 / 8.429 |
| 작업 트리 | 25/25 | 25/25 | 0.98 | 0/25 | 5/5 | 11.298 / 14.699 |
| 관계 확장 | 25/25 | 25/25 | 0.98 | 0/25 | 5/5 | 11.487 / 14.774 |
| 구간 재정렬 | 25/25 | 25/25 | 0.96 | 0/25 | 5/5 | 11.210 / 14.541 |

검증 자료에서 일반 혼합 검색 대비 p95 변화는 작업 트리 −26.4%, 관계 확장 −26.1%, 구간 재정렬 −27.2%다. 그래프를 읽는 데 걸린 시간의 p95와 각 검색 경로 p95의 비율은 작업 트리 1.485ms(10.1%), 관계 확장 1.508ms(10.2%), 구간 재정렬 1.533ms(10.5%)다. 이 비율은 서로 다른 두 분포의 95% 지점으로 계산했다.

수동 구간의 검증 자료에서는 일반 혼합 18.987ms, 구간 재정렬 13.886ms로 측정됐다. 회수·MRR·금지·빈 결과는 자동 분할 때와 같았다. 자동 분할 개발 자료의 일반 혼합은 19.121ms, 구간 재정렬은 13.818ms였다. 세 실행 모두 반복 간 순위와 근거가 일정했다. 이 자료에서 관계 확장으로 추가 적중은 확인되지 않았다. 최근 세션 경로는 질의와 무관하게 최근 기록을 전달한다.

경로별로 모아서 세 번씩 실행한 이전 측정에서는 자동 분할 검증 자료의 일반 혼합과 구간 재정렬 p95가 v18에서 17.474→38.983ms, v19에서 112.453→33.258ms로 엇갈렸다. 단일 실행의 수치로 개선 폭을 판단하기 어려워 교차 방식으로 다시 측정했다. v19부터 프로젝트와 근거를 한 번 확인한 결과는 같은 검색 안에서 재사용하고, 순위만 필요한 중간 단계에서는 미리보기를 만들지 않는다. 전역 기본값과 저장 방식은 유지한다.

### 초기 구현 때의 기록

Windows Python 3.13, Hybrid, 12,000자, 질의별 3회 중앙값을 사용한 합성 검증 결과다. 지연은 장비와 실행 시점에 따라 달라진다.

| 방식 | Recall@5 | 전체 근거@5 | MRR | p50 (ms) | p95 (ms) |
|---|---:|---:|---:|---:|---:|
| 기존 | 19/25 | 18/25 | 0.5782 | 24.87 | 49.44 |
| 최근 3개 세션 | 0/25 | 0/25 | 0 | 13.60 | 16.48 |
| 트리 | 25/25 | 25/25 | 0.98 | 30.32 | 36.40 |
| 관계 확장 | 25/25 | 25/25 | 0.98 | 30.50 | 35.61 |
| 구간 재정렬 | 25/25 | 25/25 | 0.96 | 30.24 | 36.28 |

개발셋의 Recall@5는 기존 21/25, 세 실험 경로 모두 25/25였다. 검증셋의 금지 근거 반환은 기존 16/25에서 실험 경로 0/25로 줄었다. 그래프 로딩 p95와 전체 검색 p95의 비율은 약 6%여서 SQLite 간선 색인은 보류한다. 답 없는 5문항 모두 결과가 반환됐고 실제 답변 생성과 허위 확정 여부는 미측정이다. 관계 확장의 독립적인 적중률 증가나 실제 작업 복구 개선은 확인되지 않았다. 실제 연결 명세에서 다중 세션 질의·답 없음·정정 이력을 별도 평가하고 자동 분할 도입 후 다시 측정한다.

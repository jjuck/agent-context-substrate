# 프로젝트 검색 경로 전환과 복구

[#38](https://github.com/jjuck/agent-context-substrate/issues/38)은 한 프로젝트의 검색을 기존 순위에서 작업·관계 기반 검색으로 전환하는 선택 기능이다. `search-knowledge --rollout-project`로 호출할 때만 전환 상태를 따른다. 일반 검색, 수동 `--memory-project` 검색, 세션 시작 동작, 요약 방식과 앱 설치 설정은 그대로 유지된다. 전역 기본 전환은 보류한다.

## 시작 전

- Python 3.11 이상을 사용한다. 개발본은 저장소에서 `uv sync --frozen --extra dev`로 설치한다. 배포본 검증은 [릴리스 체크리스트](RELEASE_CHECKLIST.md)를 따른다.
- [작업 명세](MEMORY_POINTERS.ko.md)가 이미 등록된 프로젝트를 선택한다. 구버전에 작업 명세가 없으면 복사본에서 먼저 원문 세션과 메시지 범위를 확인해 등록한다. 잘못 귀속된 세션은 자동 추정으로 고치지 않는다.
- 먼저 한 프로젝트를 위한 전용 ACS 및 위키 복사본에서 시험한다. 원본 저장소와 위키, 설정은 별도로 백업한다. 비교는 모델·게시기·백필 작업을 호출하지 않는다. 외부 워커 설정은 바꾸지 않으므로 자동 게시 및 수집이 중지된 복사본에서 수행한다.
- **복사 범위는 ACS 저장소 전체의 지원 자료다.** 다른 프로젝트의 등록 정보, 압축 원문, 승인 이력, 위키 Markdown도 포함될 수 있다. 실행별로 같은 규모의 여유 공간을 확보한다. 로그인 정보나 설치 설정 파일은 복제 대상으로 삼지 않고 알려진 설정의 지문만 기록한다. 대화 자체에 민감 정보가 있을 수 있으므로 `data/migrations/`를 공유하거나 배포하지 않는다.

## 비교하고 전환하기

PowerShell 예시다. 세 경로는 로컬 시험용 폴더와 JSON 파일로 바꾼다. 질의 파일은 저장소 밖에 UTF-8 JSON 배열로 준비한다. 예를 들어 `["Decoder 오류", "마지막 검증 결과"]`처럼 실제로 정답을 확인할 수 있는 질문을 포함한다.

```powershell
$root = 'D:\ACS-pilot'
$wiki = 'D:\Wiki-pilot'
$id = 'acs'
$queries = 'D:\private\questions.json'
$target = @('--project-id', $id, '--project-root', $root, '--wiki-root', $wiki)
$search = @('--rollout-project', $id, '--project-root', $root, '--wiki-root', $wiki)

agent-context-substrate migration prepare @target --queries $queries
agent-context-substrate migration status @target
agent-context-substrate search-knowledge @search --query 'Decoder 오류' --json
```

`prepare`는 실행 ID별로 `data/migrations/<id>/<run>/shadow/`에 자료와 지문 목록을 남기고 복사본의 작업 색인을 재구축한다. 원본 SQLite 파일을 복제하지 않는다. 원장·등록 판, 원문과 근거 연결, 중복, 누락, 프로젝트 소유권, 철회 차단과 색인 ID를 대조한다. `completed`는 검증된 구간 수다. 세션별로는 `finalized`(완료), `untracked`(원장에 없는 기존 자료), `incomplete`(미완료), `missing_recovery`(기록된 복구 파일 누락·불일치)를 구분한다. 명세에 없는 과거 Stop의 수집 성공을 보증하지 않는다.

- **building** 중단되면 같은 명령으로 재개한다. 원본이나 질의가 달라졌다면 `prepare`에 `--restart`를 붙여 별도 실행을 시작한다. 이전 파일은 유지된다.
- **blocked** 진단 코드와 개수를 확인한다. 안전하지 않은 비교는 종료 코드 1을 반환한다. 근거를 보완하고 다시 준비한다.
- **ready** 질의 순번별 상위 5개 결과의 익명화된 ID와 교집합 수를 확인한다. `unscoped_hit_count`는 기존 전체 검색 건수다. `legacy_hit_ids`는 그중 프로젝트 귀속이 확인되는 기존 경로의 결과, `scoped_hit_ids`는 새 검색 결과다. 복사본은 파일 기반으로 비교한다. 운영 복귀 시 기존 SQLite 검색 색인이 최신이면 그 순위도 반영되어 차이가 날 수 있다.

익명 ID의 일치율은 정답률이 아니다. 아래처럼 같은 질문을 복사본에서 두 방식으로 확인한다. 기존 경로는 통합된 검색 결과를 그대로 노출하지 않고 해당 프로젝트의 원문 구간으로 연결되는 항목만 보여준다. 연결된 항목이 없으면 빈 결과가 나올 수 있다. 현재 경로의 근거를 열 때는 해당 결과의 `hit_id`를 사용한다. CLI 원문에는 민감한 내용이 있을 수 있다.

```powershell
agent-context-substrate search-knowledge --project-root $root --wiki-root $wiki --memory-project $id --backend lexical --query 'Decoder 오류' --json
agent-context-substrate expand-hit --project-root $root --wiki-root $wiki --memory-project $id --hit-id '<hit_id>'
$run = '<검토한 ready 보고서의 run 값>'
agent-context-substrate migration activate @target --reviewed-run $run
agent-context-substrate search-knowledge @search --query 'Decoder 오류' --json
```

활성화는 비교 기록과 백업, 현재 원본을 다시 대조한다. 내용이 달라졌다면 재비교한다. **active** 상태에서는 실제 최신 원장과 등록 자료를 조회한다. 복사본에서 검증한 검색 방식을 사용하므로 복사본의 오래된 결정을 응답에 주입하지 않는다. 시범 단계에서는 매 검색 전 근거를 대조하므로 큰 저장소의 지연 시간은 별도 측정한다.

## 즉시 복귀와 재전환

잘못된 원문, 다른 프로젝트 자료, 철회된 지식 또는 편집 손실이 발견되면 먼저 복귀한다. 조회 시 안전 검증에 실패하면 결과 반환을 중단한다. 복귀 명령은 원문이나 백업을 읽을 수 없어도 전환 상태를 해제한다. 유효하지 않은 프로젝트 근거가 남아 있으면 복귀 후에도 조회를 차단하므로 원본을 확인한다.

```powershell
agent-context-substrate migration rollback @target
agent-context-substrate migration replay @target
agent-context-substrate migration status @target
```

복귀는 전환 상태만 바꾼다. 현재 원장이나 위키를 과거 사본으로 일괄 교체하지 않는다. `replay`는 현재 원장의 승인·정정·철회를 다시 계산해 프로젝트 파생 색인을 재구축한다. 원장 이벤트를 중복 추가하지 않는다. 다시 전환하려면 새 `prepare` 결과를 검토하고 새 실행 ID로 활성화한다.

### 필요한 위키 파일만 선택 복원

일반 복귀에는 위키 복원이 필요 없다. 현재 실행이 **rolled_back**일 때만, 새 비교를 시작하기 전에 수행한다. 변경 당시 별도 보관한 **변경 직후의 SHA-256 지문**을 사용한다. 현재 지문을 무조건 입력하면 그 이후의 사용자 편집을 구별할 수 없다. 기록이 없거나 불일치하면 파일 차이를 직접 검토하고 수동 병합한다.

```powershell
agent-context-substrate migration restore-wiki @target --reviewed-run $run --page 'Guides/Decoder.md' --expected-sha256 '<변경 직후 지문>'
```

기존 Markdown 파일만 복원한다. 백업 지문과 현재 파일 지문을 검사하고, 덮어쓰기 전 내용을 실행 폴더의 `displaced/<지문>`에 보존한다. 다른 편집기와 동기화 도구는 잠시 중지한다. 확인과 파일 교체 사이에 외부 프로그램이 편집하는 상황까지 보장하지 않는다. 복사본은 자동 삭제하지 않는다.

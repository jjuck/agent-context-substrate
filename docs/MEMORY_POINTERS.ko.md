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

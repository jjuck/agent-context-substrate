# 대화 구간별 복구 실험 (#34)

기본값은 기존 세션 요약과 브리프다. 기존 파일을 바꾸기 전에 별도 폴더에 비교본을 만든다. 이 문서의 명령은 저장소 루트의 PowerShell 기준이다.

## 브리프를 읽기 전용으로 비교하기

```powershell
$preview = Join-Path $HOME 'Documents/ACS-evaluation/episodes-01'
agent-context-substrate rebuild-recovery-briefs --project-root . --episodes --dry-run --preview-dir $preview --json
```

- 새 폴더에 세션별로 before와 after를 함께 저장한다. 개인 대화와 작업 경로가 포함될 수 있다. 저장소와 위키 밖의 비공개 경로를 사용한다. --preview-dir을 생략하면 비교 통계만 출력한다.
- --session-id를 반복하면 일부 세션만 비교할 수 있다. 원본 대화가 없거나 읽히지 않는 경우 실패 목록을 확인한다. 자동 주입 문맥뿐인 입력은 skipped_no_messages로 분리한다.
- 확인한 세션만 다음 명령으로 교체한다. 입력 내용과 기존 브리프를 다시 대조한다. 비교 후 변경됐거나 검토본이 일치하지 않으면 거부한다. 한 번에 여러 ID를 지정하면 세션 단위로 반영되므로 실패 결과도 함께 확인한다.

```powershell
agent-context-substrate rebuild-recovery-briefs --project-root . --episodes --apply-preview $preview --session-id SESSION_ID --json
agent-context-substrate search-knowledge --project-root . --mode recovery --query "결정 이유" --json
agent-context-substrate expand-hit --project-root . --hit-id HIT_ID --json
```

## 구간과 상태의 의미

- 요청 전환, 정정, 중단, 검증 후 다음 사용자 발화, 일반 대화 차례를 경계 후보로 쓴다. 결과는 해당 요청 구간에 붙인다. 실제 의미가 같은 여러 차례가 나뉠 수 있다. 단일 작업은 한 구간을 유지할 수 있다.
- ID는 출처·세션·첫 메시지 ID에서 계산한다. 내용 및 근거 변경은 input_hash로 확인한다. 구간 요약은 요청, 결정, 이유, 제안, 실패, 도구 확인, 실행 보고, 미확인 사항과 후속 행동을 구분한다. 세션 전체에 걸친 결정은 근거 메시지와 여러 구간 ID를 함께 남긴다.
- 기존 Unit.state는 그대로 둔다. episode_recovery.state는 마지막 구간의 completed, active, blocked, unknown 중 하나다. 완료는 명시적 사용자 확인 또는 도구 검사 통과와 실행 보고가 함께 있고 미해결 신호가 없을 때만 표시한다. 검사 범위와 과업 전체가 일치하는지는 별도의 검토 대상이다. completed에는 후속 행동을 추가하지 않는다. Unit에서만 찾은 후속 작업은 미확인 제안으로 표시한다.
- 사용자 정정이 있으면 직전 명시적 목표 전환 이후의 앞 구간을 현재 요약에서 제외한다. 문장 단위로 어느 결정이 바뀌었는지 모호한 경우 관련 없는 내용까지 제외될 수 있다. 승인된 Atom 정정·철회가 영향을 미친 브리프는 재생성 전까지 복구 검색과 SessionStart에서 제외한다.
- 긴 대화는 #29에서 생성한 누적 노트의 접두부 해시가 일치할 때만 재사용한다. 조회와 비교는 새 모델 호출을 하지 않는다. 원문이 달라진 구간의 옛 검색 ID는 현재 구간으로 자동 연결하지 않는다.

## 새 세션에 선택적으로 적용하기

```powershell
$env:ACS_EPISODE_RECOVERY = '1'
$env:ACS_EPISODE_MICROS = '1'
```

두 설정은 독립적이다. 첫 번째는 새 finalize에서 구간별 브리프를 생성한다. 두 번째는 V2 요약을 사용 중일 때 구간별로 기존 요약 백엔드를 호출한다. 현재 셸의 환경을 상속한 프로세스에만 적용된다. 이미 실행 중인 앱에는 영향을 주지 않는다. 첫 처리의 모델 호출 수는 구간 수만큼 증가할 수 있다.

Micro 요약은 data/cache/episode_micros에 따로 캐시하고 기존 소비자에게는 호환되는 Micro 한 개와 Unit을 제공한다. 전체 입력이 같으면 Unit까지 재사용한다. 변경된 구간이 있으면 해당 Micro와 합산된 Unit을 갱신한다. 환경변수를 해제하면 이후 실행은 기존 동작으로 돌아간다. 이미 적용한 브리프는 자동 복원되지 않으므로 검토본을 보관한다.

```powershell
Remove-Item Env:ACS_EPISODE_MICROS -ErrorAction SilentlyContinue
Remove-Item Env:ACS_EPISODE_RECOVERY -ErrorAction SilentlyContinue
```

## 작업 트리와 연결하기

[프로젝트 연결 명세](MEMORY_POINTERS.ko.md)의 episodes 항목에 수동 start와 end 대신 다음 형식을 사용할 수 있다.

```json
{"id":"history","source":"codex","session_id":"SESSION_ID","auto":true}
```

tasks에서 history를 참조하면 해당 세션의 유효한 구간으로 펼친다. 새 프로젝트를 자동 배정하지 않는다. Atom을 지정하면 근거가 한 구간 안에 포함되어야 한다. 관계 근거로 참조한 그룹이 여러 구간으로 나뉘면 구간을 명시해야 한다. 원문이 바뀌면 명세를 다시 가져와야 한다.

## 검증 기록

```powershell
python -m pytest -q tests/test_episode_recovery.py
python scripts/benchmark_memory.py --split holdout --repeats 3
python scripts/benchmark_memory.py --split holdout --repeats 3 --auto
```

실제 세션은 #31 표본에서 주입 문맥만 있는 1건을 제외하고 같은 추출 순서에서 한 건을 보충했다. 운영 브리프 파일을 쓰지 않고 30건을 비교했다.

| 관측 대상 | 결과 |
|---|---|
| 구간 | 397개, 사용자 정정으로 앞 구간 9개 제외 |
| 휴리스틱 백엔드 격리 재생 | 최초 Micro 388회 및 Unit 30회, 동일 입력 재실행 0회, 30건 모두 파일 동일 |
| 기존 Unit 결정 문구와 완전히 일치한 브리프 항목 | 기존 25/73, 새 방식 71/73 |
| 다음 행동과 열린 질문이 모두 없는 브리프 | 26/30 → 21/30 |
| 상태 판정 | active 24, blocked 6. 실제 완료 건 분류 성능은 미확인 |
| 합성 수동 / 자동 구간 검색 | Recall@5 각각 25/25, MRR 각각 0.96. 구간 재정렬 p95 각각 42.69 / 35.58ms |

전체 이력 dry-run에서는 194건 중 193건을 1,705개 구간으로 재구성했다. 주입 문맥뿐인 1건은 건너뛰었고 실패는 없었다. 다음 행동과 열린 질문이 모두 없는 브리프는 169건에서 128건으로 줄었다. 마지막 구간 기준 상태는 active 143건, blocked 42건, unknown 8건, completed 0건이다. Codex·Claude 원본의 마지막 구간 중 도구 검사 통과와 실행 보고가 함께 감지된 3건에는 모두 미확인 신호도 있었다. 완료 분류의 재현율과 한국어 부정 표현에 대한 판별은 추가 검토가 필요하다. 이 수치로 실제 완료된 세션 수를 추정하지 않는다.

후속 행동이 있는 8건 가운데 7건은 Unit에서 가져온 미확인 제안이다. 문구 일치 건수는 기존 요약의 보존 정도만 보여 준다. 실제 결정의 정확성과 누락은 [원문 검토표](MEASUREMENTS.ko.md)에서 따로 평가한다. 합성 검색은 세션당 하나의 짧은 근거 위주이므로 분할 경계가 복잡한 대화의 성능을 입증하지 않는다. 실제 모델 비용과 품질, 원문 대조 기준의 결정 회수율 90%, 미완료 작업 후속 행동 누락률 20% 이하, 거짓 완료 및 완료 후 허위 작업 0건은 승인 전 검증 항목이다.

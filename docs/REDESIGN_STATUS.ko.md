# ACS 개편 진행 현황과 남은 구현

2026-12-22 · main 구현 기준 [b5a73d8](https://github.com/jjuck/agent-context-substrate/commit/b5a73d8) · [전체 추적 #39](https://github.com/jjuck/agent-context-substrate/issues/39) · [설계 제안](plans/ACS_REDESIGN.ko.md)

**실행 이슈 9개 중 7개(#30~36)는 코드와 자동 테스트가 있고 실사용 검증이 남아 있다.** 다음 구현은 읽기 전용 로컬 UI(#37), 그다음은 프로젝트별 전환·롤백과 배포 검증(#38)이다. 작성 시점에 실행 이슈 9개와 추적 이슈가 모두 열려 있다. 이 문서의 구현 여부와 GitHub 종료 여부는 별도로 관리한다.

## 지금 확인된 범위

| 단계 | 구현 근거 | 확인된 결과 | 남은 검증 |
|---|---|---|---|
| [#30 수집 추적](https://github.com/jjuck/agent-context-substrate/issues/30) | [6a0b25c](https://github.com/jjuck/agent-context-substrate/commit/6a0b25c) | 과거 큐 등록 전 실패 60건 감지. 격리된 합성 Stop 20건 모두 복구 파일 생성 | 실제 앱의 연속 적격 Stop 20건을 앱 기록과 대조. 최신 작업으로 대체된 경우 최종 파일까지 확인 |
| [#31 평가·계측](https://github.com/jjuck/agent-context-substrate/issues/31) | [6a0b25c](https://github.com/jjuck/agent-context-substrate/commit/6a0b25c) | 합성 질의 60개를 개발·검증 각 30개로 분리. 시점 제한 실세션 26쌍에서 기존 Auto 적중 3/26, 최근 세션만 7/26 | 직전 세션이 정답인지 검토하고 실제 답변의 오답 확정, 모델별 사용량 누락을 측정 |
| [#32 작업 트리와 포인터](https://github.com/jjuck/agent-context-substrate/issues/32) | [be528c8](https://github.com/jjuck/agent-context-substrate/commit/be528c8) | 다대다 구간 연결, 원문 지문·시점 조회, 역참조 구현. 실제 Claim 15건 연결 검사 | 운영 프로젝트 복사본에서 별칭·이동·재색인·정정과 Hermes 원문을 대조 |
| [#33 관계 검색](https://github.com/jjuck/agent-context-substrate/issues/33) | [a88a66f](https://github.com/jjuck/agent-context-substrate/commit/a88a66f) | 합성 검증 Recall@5가 19/25에서 25/25로 개선. 트리만으로도 25/25 | 답 없는 5건 모두 결과를 반환했다. 실제 답변의 허위 확정과 관계만의 추가 효과, 프로젝트 혼입·철회 재노출을 검증 |
| [#34 구간별 복구](https://github.com/jjuck/agent-context-substrate/issues/34) | [3f27998](https://github.com/jjuck/agent-context-substrate/commit/3f27998) | 실제 30건을 휴리스틱으로 재실행했을 때 추가 요약 호출 0회. 기존 Unit 결정 문구 보존 25/73 → 71/73 | 원문 대조로 핵심 결정 회수율 90% 이상, 명시적 후속 작업 누락률 20% 이하, 허위 완료·후속 작업 0건 확인 |
| [#35 위키 품질](https://github.com/jjuck/agent-context-substrate/issues/35) | [b5a73d8](https://github.com/jjuck/agent-context-substrate/commit/b5a73d8) | 문서별 쓰기 경로 분리, 근거 정정·철회 전파, 게시 충돌 차단·복구, 검토 이력 구현 | 실제 10개 주제를 사람이 전후 대조. 근거 지지율 95% 이상, 5개 항목 각각 평균 4/5 이상, 핵심 오류·편집 손실 0건 확인 |
| [#36 토큰 예산](https://github.com/jjuck/agent-context-substrate/issues/36) | [b5a73d8](https://github.com/jjuck/agent-context-substrate/commit/b5a73d8) | 호출 예약·정산, 문맥 예산, 증분 작성과 중단 후 재개 구현. 합성 실험에서 요청 크기 46.57% 감소 | 7일 실측으로 상한 검토. 동일 품질의 성공 작업당 비캐시 입력 25% 이상 절감과 총비용 비증가 확인 |

### 검증 결과 해석

- Windows Python 3.13에서 전체 테스트 890건 통과, 13건 건너뜀. Ruff와 Git 공백 검사를 통과했다. Windows 심볼릭 링크 권한으로 12건, Hermes 실행 환경 부재로 1건을 건너뛰었다. Ubuntu CI 및 설치 앱의 운영 결과는 별도 확인한다.
- #33은 프로젝트 범위와 작업 제목을 추가한 합성 실험이다. #34의 자동·수동 구간 검색은 모두 25/25였으나 짧은 대화 중심이다. 실제 다중 작업 세션으로 일반화하기 어렵다.
- #34의 전체 이력 dry-run에서 194건 중 193건을 처리했고 주입 문맥뿐인 1건은 제외했다. 완료 판정은 0건이었다. 명시적으로 완료한 사례를 포함해 완료 누락과 한국어 부정 표현을 먼저 점검한다. 기존 결정과의 문구 일치율은 원문 정확도를 보장하지 않는다.
- #35·36의 모의 작성기 실험은 주제 10개에서 섹션 하나씩을 변경했다. 전체 작성과 증분 작성의 본문·근거가 모두 일치했고 프롬프트와 스키마는 83,743 → 44,746바이트였다. 실제 모델 토큰, 청구액, 사람 평가 점수는 미측정이다.

## 남은 구현과 순서

### 1. [#37 읽기 전용 로컬 UI](https://github.com/jjuck/agent-context-substrate/issues/37) · 선행 #35, #36

- [ ] CLI와 공유할 조회 코드를 분리하고 프로젝트 홈에 활성 작업, 마지막 검증 시각, 수집 공백 및 실패 원인을 표시한다.
- [ ] 작업 트리에서 시간순 작업 기록과 한 단계 관계를 탐색하고, 요청한 경우에만 마스킹한 근거를 연다. 검색 결과가 선택된 이유와 정정 이력을 함께 보여 준다.
- [ ] 검토함에서 현재 문서, 제안 diff, 근거와 영향받는 섹션을 나란히 비교한다. Obsidian이 없어도 Markdown 미리보기와 파일 열기가 동작해야 한다.
- [ ] 운영 화면에 단계·모델별 사용량, 미계측률, 대기·재시도, 예산 소진 상태를 연결한다. 알 수 없는 비용을 0으로 표시하지 않는다.
- [ ] 루프백에만 바인딩하고 요청 출처·세션·허용 경로를 검증한다. 원장과 위키에 쓰지 않는지, 범위 밖 접근이 거부되는지 시험한다.

**완료 판단** — CLI와 화면의 상태·근거가 일치해야 한다. 기존 CLI와 Obsidian 조합 대비 근거 확인·장애 진단 10개 과제의 중앙 처리 시간이 30% 이상 감소하고 오판이 늘지 않을 때만 쓰기 기능 확대를 검토한다.

### 2. [#38 단계적 이전과 배포](https://github.com/jjuck/agent-context-substrate/issues/38) · 선행 #37

- [ ] 원문·원장 판·색인 버전·설정·위키 지문 목록을 만들고 한 프로젝트 복사본에 병행 색인을 구축한다. 자동 게시를 끈 상태에서 같은 질의로 누락·중복을 대조한다.
- [ ] 프로젝트별 전환과 복귀 기능을 구현한다. 잘못된 원문 연결, 프로젝트 혼입, 철회 지식 재노출, 편집 손실 중 하나라도 발견되면 이전 경로로 돌아간다. 전환 후 승인·정정은 원장에서 재적용한다.
- [ ] 신규 설치, 업그레이드, 중단 후 재개, 롤백과 재전환을 시험한다. 원문·기존 ID·승인 이력·수동 편집 손실은 모두 0건이어야 한다.
- [ ] 개발본과 설치본의 패키지·훅 자산을 대조하고 Windows·Ubuntu CI, Codex·Claude 실제 앱, Hermes 결과를 분리해 [릴리스 체크리스트](RELEASE_CHECKLIST.md)에 기록한다.

**최종 인수 시나리오** — 실제 앱에서 작업을 종료한 뒤 새 세션이 최신 결정, 검증된 결과와 미확인 사항을 구분하고 정확한 원문을 열어야 한다. 뒤늦은 정정을 승인하면 현재 응답에서 옛 결론은 사라지고 과거 시점 조회에서만 확인할 수 있어야 한다.

## 운영 전 확인할 설정

| 기능 | 사용 경로 | 현재 판단 |
|---|---|---|
| 수집·품질 측정 | [측정 절차](MEASUREMENTS.ko.md) | 실제 Stop 기록과 합성 테스트를 분리한다. 원문과 채점표는 저장소 밖에 보관한다. |
| 프로젝트 범위 검색 | [작업 명세와 검색](MEMORY_POINTERS.ko.md) | `--memory-project`를 지정할 때 사용한다. 전역 기본값 전환은 보류한다. |
| 구간별 복구 | [미리보기와 선택 교체](EPISODE_RECOVERY.ko.md) | `ACS_EPISODE_RECOVERY`와 `ACS_EPISODE_MICROS`는 독립적인 선택 사항이다. 일괄 교체 전 복사본을 확인한다. |
| 위키와 비용 | [위키 검토·예산 가이드](WIKI_COST_REVIEW.ko.md) | `--incremental`로 비교하고 게시 전 diff를 확인한다. 실측 전 추천 상한을 자동 적용하지 않는다. |

7일 계측과 사람 검토는 시간이 필요하므로 UI 개발과 병행할 수 있다. SQLite 간선 색인은 그래프 로딩이 검색 p95의 30% 이상을 반복 점유할 때 비교한다. 기존 합성 실험에서는 약 6%였다. Graphify, 임베딩, 자체 Markdown 편집기와 위키 쓰기 UI는 별도 근거가 생길 때 재검토한다.

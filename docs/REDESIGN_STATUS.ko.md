# ACS 개편 진행 현황과 남은 구현

2026-12-27 · #37~38 로컬 검증 · #30~36 기준 [b5a73d8](https://github.com/jjuck/agent-context-substrate/commit/b5a73d8) · [전체 추적 #39](https://github.com/jjuck/agent-context-substrate/issues/39) · [설계 제안](plans/ACS_REDESIGN.ko.md)

**실행 이슈 9개(#30~38)에 코드와 자동 테스트가 있다.** [고정 검색 시험](QUALITY_VALIDATION.ko.md)은 계획의 기준을 충족했다. [세션 복구](EPISODE_RECOVERY.ko.md)는 합성 시험을 통과했다. 허용된 ACS 두 폴더용 [기존 훅 실행 환경](LIVE_VALIDATION.ko.md)에 패키지만 교체했다. 데스크톱 연속 수집, 사람 검토와 실제 비용 자료가 부족해 전역 전환과 공개 배포는 보류한다.

## 지금 확인된 범위

| 항목 | 확인된 결과 | 남은 인수 조건 |
|---|---|---|
| [수집](LIVE_VALIDATION.ko.md) | 허용한 ACS 두 경로에서 확인한 앱 완료 후보 3건 모두 최종 복구 확인. CLI 시험은 별도 집계 | 실제 데스크톱 적격 20건 연속 대조. 과거 큐 등록 전 실패 1건은 원본 미확인 |
| [검색](QUALITY_VALIDATION.ko.md) | 검증 자료에서 어휘·혼합 모두 전체 근거 25/25, 금지 문구 0/25, 빈 결과 5/5. 추가 9묶음의 옛 결론 노출 0/39 | 여러 폴더의 대화 검색 p95 변화가 +10.52%, 재측정 +9.77%로 기준에 근접. 독립적인 실제 답변 검토 필요 |
| [복구](EPISODE_RECOVERY.ko.md) | 합성 결정 62/63 보존, 후속 작업 누락 0/36, 허위 완료 0/46 | 실제 세션 30건 이상을 상태별로 대조. CLI 고정 응답 제외 |
| [위키·비용](WIKI_COST_REVIEW.ko.md) | 합성 주제 10개 × 변경 범위 6가지에서 본문·근거 60/60 일치. 1~4개 섹션 변경 시 추정 입력 37~44% 절감, 전체나 공통 정의 변경 시 0% | 실제 주제 10개 사람 검토와 7일 계측. 같은 품질의 작업에 비캐시 입력 25% 절감 및 비용 비증가 |
| [조회 화면](LOCAL_UI.ko.md) | 설치본의 데스크톱·소형 화면 브라우저 시험 통과 | CLI·Obsidian과 같은 과제 10개에서 처리 시간 중앙값 30% 이상 절감 및 오판 비증가 |
| [이전·배포](RELEASE_CHECKLIST.md) | [프로젝트 전환과 복귀](MIGRATION.ko.md), 격리 Codex·Claude CLI의 종료 및 다음 세션 복구 확인 | 실제 프로필과 데스크톱 검증, 배포 후보 커밋의 Windows·Ubuntu CI |

실사용 검토는 [측정 절차](MEASUREMENTS.ko.md)를 따른다. 평가 자료가 변경되면 기존 판과 섞지 않고 별도 표본으로 다시 고정한다. 복구·검색·위키의 합성 통과 수치만으로 실제 사용 승인을 내리지 않는다.

## #30~36 최초 구현 때의 기록

아래 표와 설명은 최초 구현 시점의 수치다. 이후 검증 결과는 위 표에서 확인한다.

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

## 구현 후 검증과 남은 작업

### 1. [#37 읽기 전용 로컬 UI](https://github.com/jjuck/agent-context-substrate/issues/37) · 선행 #35, #36

- [x] CLI와 공유할 조회 코드를 분리하고 프로젝트 홈에 활성 작업, 마지막 검증 시각, 수집 공백 및 실패 원인을 표시한다.
- [x] 작업 트리에서 시간순 작업 기록과 한 단계 관계를 탐색하고, 요청한 경우에만 마스킹한 근거를 연다. 검색 결과가 선택된 이유와 정정 이력을 함께 보여 준다.
- [x] 검토함에서 현재 문서, 제안 diff, 근거와 영향받는 섹션을 나란히 비교한다. Obsidian이 없어도 Markdown 미리보기와 파일 열기가 동작해야 한다.
- [x] 운영 화면에 단계·모델별 사용량, 미계측률, 대기·재시도, 예산 소진 상태를 연결한다. 알 수 없는 비용을 0으로 표시하지 않는다.
- [x] 루프백에만 바인딩하고 요청 출처·세션·허용 경로를 검증한다. 원장과 위키에 쓰지 않는지, 범위 밖 접근이 거부되는지 시험한다.

**완료 판단** — CLI와 화면의 상태·근거가 일치해야 한다. 기존 CLI와 Obsidian 조합 대비 근거 확인·장애 진단 10개 과제의 중앙 처리 시간이 30% 이상 감소하고 오판이 늘지 않을 때만 쓰기 기능 확대를 검토한다.

### 2. [#38 단계적 이전과 배포](https://github.com/jjuck/agent-context-substrate/issues/38) · 선행 #37

- [x] 원문·원장 판·색인 버전·설정·위키 지문 목록을 만들고 한 프로젝트 복사본에 병행 색인을 구축한다. 자동 게시를 끈 상태에서 같은 질의로 누락·중복을 대조한다.
- [x] 프로젝트별 전환과 복귀 기능을 구현한다. 잘못된 원문 연결, 프로젝트 혼입, 철회 지식 재노출, 편집 손실 중 하나라도 발견되면 이전 경로로 돌아간다. 전환 후 승인·정정은 원장에서 재적용한다.
- [x] 신규 설치, 업그레이드, 중단 후 재개, 롤백과 재전환을 시험한다. 원문·기존 ID·승인 이력·수동 편집 손실은 모두 0건이어야 한다.
- [x] 개발본과 설치본의 패키지·훅 자산을 대조하고 Windows·Ubuntu CI, Codex·Claude 실제 앱, Hermes 결과를 분리해 [릴리스 체크리스트](RELEASE_CHECKLIST.md)에 기록한다.

- [ ] 후보 커밋의 [Windows·Ubuntu CI](https://github.com/jjuck/agent-context-substrate/actions/workflows/ci.yml?query=branch%3Amain)를 확인하고 실제 앱별 종료부터 새 세션 복구까지 검증한다. 실사용 오류·품질·비용과 UI 과제 평가를 확인한 뒤 기본 활성화 여부를 결정한다.

**최종 인수 시나리오** — 실제 앱에서 작업을 종료한 뒤 새 세션이 최신 결정, 검증된 결과와 미확인 사항을 구분하고 정확한 원문을 열어야 한다. 뒤늦은 정정을 승인하면 현재 응답에서 옛 결론은 사라지고 과거 시점 조회에서만 확인할 수 있어야 한다.

## 운영 전 확인할 설정

| 기능 | 사용 경로 | 현재 판단 |
|---|---|---|
| 수집·품질 측정 | [측정 절차](MEASUREMENTS.ko.md) | 실제 Stop 기록과 합성 테스트를 분리한다. 원문과 채점표는 저장소 밖에 보관한다. |
| 프로젝트 범위 검색 | [작업 명세와 검색](MEMORY_POINTERS.ko.md) | `--memory-project`를 지정할 때 사용한다. 전역 기본값 전환은 보류한다. |
| 구간별 복구 | [미리보기와 선택 교체](EPISODE_RECOVERY.ko.md) | `ACS_EPISODE_RECOVERY`와 `ACS_EPISODE_MICROS`는 독립적인 선택 사항이다. 일괄 교체 전 복사본을 확인한다. |
| 위키와 비용 | [위키 검토·예산 가이드](WIKI_COST_REVIEW.ko.md) | `--incremental`로 비교하고 게시 전 diff를 확인한다. 실측 전 추천 상한을 자동 적용하지 않는다. |

7일 계측과 사람 검토는 실제 앱 검증과 병행할 수 있다. SQLite 간선 색인은 그래프 로딩이 검색 p95의 30% 이상을 반복 점유할 때 비교한다. [자동 분할 검증 자료](MEMORY_POINTERS.ko.md)에서는 10.1~10.5%였다. Graphify, 임베딩, 자체 Markdown 편집기와 위키 쓰기 UI는 별도 근거가 생길 때 재검토한다.

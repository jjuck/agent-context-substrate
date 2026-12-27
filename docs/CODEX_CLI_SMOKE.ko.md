# Codex CLI 격리 수집·복구 시험

설치된 Codex CLI가 첫 세션의 `Stop` 훅을 실행해 ACS 복구 자료를 생성하고, 별도로 시작한 두 번째 세션의 `SessionStart` 훅이 그 자료를 모델 요청에 추가하는지 확인한다. 루프백 응답 서버가 합성 답변을 반환하므로 모델 품질과 데스크톱 앱의 연속 Stop 20건은 별도로 검증한다.

## 실행 환경

외부 송신이 차단되고 루프백은 허용된 별도 시험 환경에서 진행한다. 네트워크 어댑터를 연결하지 않은 시험 VM에 설치본과 검증 대상 휠을 미리 복사하는 방식으로 구성할 수 있다. 실제 계정, 대화 기록, 사용자 설정, 자격증명 저장소, 관리 훅과 MCP 서버가 없는 환경을 사용한다. 별도 환경이 준비되지 않으면 [Stop 훅 회귀 테스트](../tests/test_hook_trace.py)와 [시작 훅 회귀 테스트](../tests/test_session_start.py)를 실행할 수 있다. 이 경우 설치된 Codex의 실제 훅 실행은 미검증으로 남긴다.

임시 `CODEX_HOME`과 프로젝트의 제한 모드는 각각 일반 사용자 설정과 프로젝트 설정을 분리한다. 시스템 설정이나 관리 정책은 별도로 적용될 수 있다. 모델 URL을 루프백으로 지정하는 설정과 읽기 전용 도구 정책에도 Codex 프로세스 자체의 외부 송신을 차단하는 기능은 없다. 시험 환경에서 네트워크 경계와 설정 출처를 확인하고, 공식 훅 화면에 예상한 두 항목 외의 훅이 나타나면 종료한다. [설정 우선순위](https://developers.openai.com/zh-Hans/docs/config-file/config-basic) · [훅의 출처와 신뢰](https://developers.openai.com/de-DE/docs/hooks)

## 임시 구성

1. 새 `acs-codex-smoke-<임의 ID>` 디렉터리 아래에 `codex-home`, `acs-artifacts`, `wiki`, `verify-venv`를 둔다. 승인된 테스트 저장소 하나만 작업 폴더로 지정한다. 다른 대화나 운영 위키를 복사하지 않는다.
2. 휠의 SHA-256을 후보 패키지와 대조하고, 캐시되었거나 사전에 반입된 의존성으로 임시 가상 환경에 오프라인 설치한다. 바이너리는 실제 설치의 `codex.exe`를 직접 지정한다. PATH의 shim을 통해 자동으로 버전을 선택하지 않는다.
3. 자식 프로세스에 필요한 Windows 시스템 변수만 전달한다. `CODEX_HOME`, 프로필, 앱 데이터와 임시 디렉터리는 시험 트리 안에 새로 만든다. 시험 설정에서 자격증명 저장소를 파일 방식으로 지정하고 빈 상태를 확인한다. 저장소의 프로젝트 구성은 신뢰하지 않으며 CLI 샌드박스는 `read-only`, 승인 정책은 `never`를 사용한다.
4. `codex-home/plugins/agent-context-substrate` 아래에 설치한 휠에서 가져온 `hooks/codex_stop_finalize.py`와 임시 `local_config.json`을 둔다. 아래 값의 경로 자리에는 시험 환경의 실제 절대 경로를 기입한다.

| 설정 키 | 시험 값 |
| --- | --- |
| `project_root`, `wiki_root`, `codex_home` | 각각 임시 `acs-artifacts`, `wiki`, `codex-home` |
| `python_executable` | 임시 가상 환경의 Python 실행 파일 |
| `workspace_scope`, `allowed_workspace_roots` | `restricted`, 승인된 테스트 저장소 하나를 담은 배열 |
| `trigger_strategy` | `hook-enqueue` |
| `summary_mode`, `wiki_auto_mode`, `wiki_write_judge_mode` | 각각 `heuristic`, `off`, `off` |
| `watcher_fallback` | `false` |
| `codex_session_start_enabled`, `session_start_search_hint` | 각각 `true`, `false` |

`codex-home/hooks.json`에 명령 훅 두 개만 등록한다. `<python>`은 임시 Python이며 공백이 포함된 경로는 인수별로 인용한다.

| 이벤트 | 조건 | 명령 |
| --- | --- | --- |
| `Stop` | 빈 `matcher` | `<python> -I <임시 플러그인>/hooks/codex_stop_finalize.py` |
| `SessionStart` | `startup` | `<python> -I -m agent_context_substrate.codex_start --plugin-root <임시 플러그인>` |

위 임시 환경으로 Codex TUI를 열고 시작 검토 화면 또는 `/hooks`에서 각 항목의 명령과 출처를 확인해 개별적으로 신뢰한다. 프로젝트 선택 화면이 나타나면 제한 모드로 연다. 별도 데몬을 포함하지 않은 Windows 패키지에서 데몬 경로 오류가 나면 활성 TUI를 닫고 `--no-daemon`으로 실행한다. 두 항목이 활성화됐으면 사용자 프롬프트를 보내지 않고 종료한다. 신뢰 기록은 해당 임시 프로필에 남겨 실제 시험에서도 같은 정의를 사용한다.

## 고정 응답 서버와 두 세션 실행

- 임시 모델 공급자의 `base_url`을 `http://127.0.0.1:<포트>/v1`로 지정한다. `wire_api = "responses"`, `requires_openai_auth = false`, `supports_websockets = false`를 사용한다. 서버는 같은 주소에만 바인딩하고 `POST /v1/responses`, 지정한 시험 모델, 크기가 제한된 JSON 요청만 받는다. 인증 헤더가 들어오는 요청은 거절한다. [Responses 공급자 설정 예시](https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server)
- 서버는 `text/event-stream`으로 `response.created`, `response.output_item.added`, `response.output_text.delta`, `response.output_item.done`, `response.completed` 순서의 합성 텍스트 응답 한 개를 보낸다. 함수 호출이나 도구 호출 항목을 보내지 않는다. 시험 중 서버에는 세션 구분, 입력에 포함된 표식 수와 역할만 기록한다.
- 두 호출 모두 동일한 임시 프로필과 승인된 작업 폴더에서 직접 실행한다. `codex.exe exec --json --sandbox read-only --cd <테스트 저장소> <합성 프롬프트>`의 JSON 출력에서 각각 새 세션 ID와 완료 이벤트를 확인한다.
- 첫 세션 A의 프롬프트에 한 번만 쓰는 표식(예를 들어 `ACS_SMOKE_<임의 ID>`)과 “다음 단계로 시험 결과를 확인한다”는 요청을 넣는다. 고정 응답에도 같은 표식과 후속 조치를 넣는다. 먼저 ACS Stop 완료를 기다린 뒤 표식 없는 프롬프트로 새 세션 B를 시작한다. `resume`, `fork`, 기존 세션 ID를 사용하지 않는다.
- B의 고정 응답은 표식을 반복하지 않는 짧은 문장으로 돌려준다. 실제 B의 루프백 요청 `input`과 합성 롤아웃에서 `developer` 문맥에 A의 표식이 한 번 포함됐는지 확인하고 B의 Stop 완료까지 기다린다.

## 결과 판정과 정리

- Linux에서 두 세션이 같은 폴더를 가리키는지도 확인한다. 실제 CLI 실험에서 상태 DB는 원래 경로의 대문자까지 소문자로 기록했고, 훅과 원본 헤더는 대소문자를 보존했다. ACS는 세션 ID가 일치하고 두 절대 경로가 대소문자만 다를 때 헤더의 표기를 사용한다. 서로 다른 Linux 폴더의 경로 비교는 대소문자를 구분한다. [관련 회귀 시험](../tests/test_codex_workspace_case.py)을 참고한다.
- `acs-artifacts/data/index/codex_hook_events.jsonl`에서 각 세션의 `received → enqueued → finalized`가 서로 다른 추적 ID로 이어져야 한다. 큐가 작업을 갱신했다면 `refreshed` 이후 같은 세션의 최종 산출물을 확인한다. 두 복구 파일과 다른 참조 산출물은 임시 `acs-artifacts` 안에서 열려야 한다.
- A에는 이전 복구 표식이 포함된 개발자 문맥이 없어야 한다. B의 주입 문맥은 A를 가리키고 B 자신을 가리키지 않아야 한다. B의 응답·원문 내보내기·복구 파일에 A 표식이 다시 수집되지 않았는지 확인한다. 합성 응답에 표식이 있다는 사실만으로 주입 성공을 판정하지 않는다.
- Stop 수신이 없으면 격리 TUI에서 훅 출처와 신뢰 상태를 다시 본다. 등록 전 실패가 있으면 로그의 실패 분류부터 확인한다. 최종화는 됐으나 B에 문맥이 없으면 두 세션 ID, 작업 폴더, `startup` 조건과 `codex_session_start_enabled`를 대조한다.
- 기록에는 휠 해시·Codex 버전·작업 범위·각 단계의 건수와 경과 시간만 남긴다. 후속 패키지를 비교할 때 새 임시 디렉터리를 사용한다. 정리할 때 절대 경로로 확인한 이번 실행의 `acs-codex-smoke-<임의 ID>` 하나만 폐기한다.

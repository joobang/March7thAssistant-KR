# N150 Git 및 PR 검토

2026-12-09 KST에 GitHub 원격을 다시 확인했다. origin은 `joobang/March7thAssistant-KR`이고 원격 `main`은 `79e88d572f4310fee6801478e31b737250d52271`이었다. 두 로컬 체크아웃에 `upstream` 리모트는 설정되어 있지 않았다.

| 대상 | 확인한 기준 |
| --- | --- |
| 일반 체크아웃 `C:\Users\tkarn\workspace\March7thAssistant-KR` | `main` `e2c3881a`, 깨끗한 작업 트리 |
| 실제 실행 체크아웃 `C:\Users\tkarn\workspace\March7thAssistant-N150` | `codex/n150-event-navigation` `9b4ca862`, 추적 파일 변경 6개 |
| 실제 GUI | N150 체크아웃의 `.venv\Scripts\pythonw.exe app.py`, Python 3.14.8. 기존 로그와 실행 기록은 `userdata\logs` |
| 통합 기준 | GUI 커밋 `9e90f86`·`8ce6005`, 기존 6개 파일 체크포인트 `bcf50a0` |
| 하네스 | 실제 체크아웃 `555b344`, 재개와 실행 문서 `5af7be3` |

작업 사본에 원본 HEAD와 미커밋 diff를 보존했다. 실제 체크아웃과 기준의 내용이 일치하는지 확인한 뒤 기존 로컬 변경을 별도의 커밋으로 기록했다. 기존 GUI 프로세스의 명령줄은 실제 N150 소스 경로를 가리켰으므로 PyInstaller 패키지를 재빌드할 필요는 없었다.

| PR | 판단 | 근거 |
| --- | --- | --- |
| [#1](https://github.com/joobang/March7thAssistant-KR/pull/1) | ALREADY_APPLIED | 한국어 OCR, 화면 구역, 재생·점검 도구. PR에 한국어 프레임 재생 및 현지화 검사 16개 통과 기록. |
| [#2](https://github.com/joobang/March7thAssistant-KR/pull/2) | ALREADY_APPLIED | 로비부터 신규 입장과 구역 이동까지 기존 GUI의 단일 탐사 작업에 연결. 오프라인 검사 62개 기록. |
| [#3](https://github.com/joobang/March7thAssistant-KR/pull/3) | MERGE (로컬) | 작업 목록을 좁은 창에서 위로 배치하고 설정 페이지에 가로 스크롤 허용. 헤더 폭은 표시 영역에 맞춤. 두 커밋을 로컬에 반영. |
| [#4](https://github.com/joobang/March7thAssistant-KR/pull/4) | ALREADY_APPLIED | `난이도 I`와 OCR 결과 `난이도1`을 동일하게 판정. 난이도 회귀 검사 기록. |
| [#5](https://github.com/joobang/March7thAssistant-KR/pull/5) | PARTIAL | 로컬의 기존 GUI 브리지, 미완료 구역 전투 탐색, 후진·재정렬과 재탐색을 유지. `1e1aca9`가 도입한 미완료 목표의 재진입 횟수 무제한 예외를 병합하지 않음. PR의 실기 증거는 5/13 구역 0/3에서 재시도만 증가한 것을 보여 준다. |

GitHub API에서 PR #1–#5의 파일 목록을 확인했다. 제출된 리뷰는 각 PR에서 0건이었다. 원본 프로젝트에서도 작업 페이지의 폭 제한과 헤더 배치를 다룬 수정이 확인됐다. 이번에는 포크의 PR #3에서 검증한 변경만 사용했다. [설정 카드와 좁은 창 수정](https://github.com/moesnow/March7thAssistant/commit/4666e5f6d3a0b8c7d3e763fa1ee40f8398e83496), [작업 헤더 수정](https://github.com/moesnow/March7thAssistant/commit/503fd478483a2004fa3ee4cfd50f6f4d30868d1d)

N150의 Windows 작업 영역은 1080×1872였다. Windows Qt 검사는 820×740의 작업 화면에서 차분화 우주 실행 버튼이 표시 영역에 들어오고 창 폭을 넓힌 후 작업 선택이 유지되는지 확인했다. 추가 Windows 검사에서 모드·난이도 선택과 저장, 저사양 호환 옵션 접근, 실행 중 중지 버튼의 접근을 확인했다. 기존 N150 GUI를 새 코드로 재시작한 화면은 확인하지 못했다.

하네스 이전 보존 체크아웃에서 GUI 테스트를 포함한 전체 재생 검사 434개 중 401개가 통과했고 33개가 실패했다. 기존 전투 탐색, 구역 전환, 테스트 모의 객체와 기대값 관련 실패를 기준에 기록했다. 하네스와 GUI, 구역 복구 집중 검사는 33개 통과했다. 읽기 전용 Codex CLI 응답과 대시보드 인증 HTTP 200·미인증 401을 확인했다.

# Plostack

프로젝트에서 담당자와 작업 범위를 정할 때 `plostack:orchestration-harness`로 시작합니다. 요청이 한 가지 전문 작업으로 한정되면 해당 스킬을 바로 부릅니다.

| 호출 | 담당 |
| --- | --- |
| [`plostack:orchestration-harness`](skills/orchestration-harness/SKILL.md) | PM·담당자·프로젝트 세션, 작업공간과 워커 배정, Vault·도구·승인·정리 |
| [`plostack:design-harness`](skills/design-harness/SKILL.md) | DESIGN.md 최초 선택·공식 근거, 제품 UI 문구와 접근성 구현·검수 |
| [`plostack:project-qa`](skills/project-qa/SKILL.md) | 개발과 운영 구분, 영향별 회귀 검사와 독립 검증 |
| [`plostack:daily-work-log`](skills/daily-work-log/SKILL.md) | 본인 일지 작성과 날짜·사람별 기록 조회 |
| [`plostack:blog-post-autopilot`](skills/blog-post-autopilot/SKILL.md) | 글 한 편의 조사·초안·검토와 승인된 게시·색인 요청 |
| [`plostack:kpop-shortform-autopilot`](skills/kpop-shortform-autopilot/SKILL.md) | 주제 조사·현지화·렌더링·승인된 게시와 재조회 |

## 역할

[역할별 작업 범위](skills/orchestration-harness/references/roles.md)는 Codex TOML과 Claude Code Markdown이 공유합니다. `developer-junior`, `developer-senior`, `designer`, `researcher`, `reviewer`를 제공합니다. Claude Code에서는 설치한 플러그인의 `agents/*.md`를 사용합니다. Codex의 사용자 설정에서는 [등록 예시](examples/codex-agents.toml)를 참고해 필요한 역할만 `agents/*.toml`에 연결합니다. 기존 `[agents.*]` 항목이 있으면 해당 경로를 바꿉니다.

특정 모델과 강도를 유지하려면 Git 밖의 사용자별 역할 TOML에 `model`, `model_reasoning_effort`와 해당 역할의 `sandbox_mode`를 두고 `developer_instructions`에서 설치한 이 패키지의 역할 TOML 절대 경로를 가리킵니다. 이 경우 `config_file`은 사용자별 TOML을 지정합니다. 업무 지침은 패키지에서만 편집합니다.

## 기기 설정

1. 필요한 [호스트 항목](examples/host.toml)만 `~/.config/plostack/host.toml`에 작성합니다. 봇 등록·담당자·도구·Vault·시간대·블로그 대상은 해당 환경에서 확인합니다. 스킬을 수행하는 에이전트가 관련 항목만 읽습니다. 새 Orca Codex 워커 배정표는 선택 사항입니다.
2. 숏폼은 [예시](examples/shortform.example.json)를 참고해 `~/.config/plostack/shortform.json`에 채널 ID·문구와 로컬 경로를 지정합니다. 디렉터리는 0700, 파일은 0600으로 제한합니다. 인증 정보는 별도 파일이나 제공자 환경 변수에서 읽습니다. 채널 ID를 지정하지 않으면 YouTube 게시가 차단됩니다.
3. 로컬 설정·자격 증명·사용자 자산·생성 결과·QA 기록은 설치 폴더와 Git 밖에 보관합니다. 호스트 설정으로 실행 승인을 대신할 수 없습니다.

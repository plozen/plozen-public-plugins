# PLOZEN Public Plugins

Codex와 Claude Code가 [Plostack](plugins/plostack/README.md) 한 패키지를 공유합니다. 유지보수 원본은 `plugins/plostack/`입니다. 공통 작업 규칙은 [orchestration-harness](plugins/plostack/skills/orchestration-harness/SKILL.md)에서 관리합니다.

## 설치

Codex에서는 공개 마켓플레이스 또는 로컬 원본 중 하나를 등록합니다.

```sh
codex plugin marketplace add plozen/plozen-public-plugins
codex plugin add plostack@plostack
```

개발 환경은 첫 명령의 저장소 이름 자리에 저장소 루트 절대 경로를 씁니다. Git으로 등록한 마켓플레이스는 `codex plugin marketplace upgrade plostack`로 갱신합니다. 로컬 등록은 원본에서 작업하고 해당 버전의 설치 캐시에 변경분을 반영합니다.

Claude Code에서는 다음 두 명령을 사용합니다.

```text
/plugin marketplace add plozen/plozen-public-plugins
/plugin install plostack@plostack
```

## 유지보수

- Codex 카탈로그는 `.agents/plugins/marketplace.json`, Claude Code 카탈로그는 `.claude-plugin/marketplace.json`입니다. 두 런타임의 플러그인 매니페스트와 Claude 카탈로그 버전을 함께 갱신합니다. `.opencode/marketplace.json`은 같은 원본을 가리키는 호환 후보입니다.
- [사용자 지침 템플릿](templates/AGENTS.md)과 [설정 예시](plugins/plostack/examples/)에 실제 계정·담당자·경로를 기록하지 않습니다. 이전 설치를 전환할 때는 사용자 설정을 먼저 백업하고 새 패키지 하나로 호출과 역할 경로를 바꿉니다. 이전 원본과 자격 증명은 별도로 보존합니다.
- 오프라인 회귀 검사는 Python 3.11 이상과 FFmpeg·ffprobe가 있는 환경에서 `python3 -B tests/run.py`로 실행합니다. 모델·실제 게시 계정은 필요하지 않습니다.

# Plostack

Plostack은 Codex와 Claude Code에서 쓸 수 있는 작업 오케스트레이션 플러그인입니다.

- [프로젝트 QA](skills/project-qa/SKILL.md)는 변경 영향에 따른 자체 확인, 독립 Playwright 검증, 중요 변경의 회귀 테스트와 전체 검수를 안내합니다. Codex에서는 `plostack:project-qa`로 호출합니다.
- [작업 규칙](skills/public-orchestration-harness/SKILL.md)은 프로젝트 작업공간, 승인된 전달과 운영 배포 후 정리를 안내합니다. 환경별 QA 도구와 원격 조치의 승인 범위는 사용자·환경·저장소 지침을 따릅니다.

## Codex 설치

PLOZEN public marketplace를 등록합니다.

```bash
codex plugin marketplace add plozen/plozen-public-plugins
```

Git marketplace로 등록된 경우 runtime cache를 갱신합니다.

```bash
codex plugin marketplace upgrade plozen-public-plugins
```

그 다음 Codex에서 plugin directory를 열고 Plostack을 활성화합니다.

```text
/plugins
```

개발 중 local source를 직접 등록하려면 저장소 경로를 marketplace source로 추가합니다.

```bash
git clone https://github.com/plozen/plozen-public-plugins.git ~/.codex/plozen-public-plugins
codex plugin marketplace add ~/.codex/plozen-public-plugins
```

local source 등록은 `upgrade` 대상이 아니므로, 변경 후 runtime cache 검증으로 반영 상태를 확인합니다. 등록 또는 cache 갱신 후에는 새 Codex 세션에서 plugin 목록을 확인합니다.

## Claude Code 설치

PLOZEN public marketplace를 등록한 뒤 플러그인을 설치합니다.

```text
/plugin marketplace add plozen/plozen-public-plugins
/plugin install plostack@plozen-public-plugins
```

## 업데이트

Git marketplace 설치 기준:

```bash
codex plugin marketplace upgrade plozen-public-plugins
```

로컬 source를 직접 등록한 경우:

```bash
cd ~/.codex/plozen-public-plugins
git pull
```

그 다음 runtime cache 반영 상태를 검증합니다.

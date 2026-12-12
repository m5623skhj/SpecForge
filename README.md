# SpecForge

SpecForge는 사람이 확인한 PR 리뷰의 오탐과 누락을 모아 리뷰 규칙을 개선합니다. 기존 규칙과 후보 규칙을 같은 변경 내역에서 비교하고, 품질·비용·시간 기준을 통과한 경우에만 초안 PR을 엽니다. 최종 병합은 담당자가 결정합니다.

**운영 설정은 [specforge.toml](specforge.toml) 한 파일에서 변경합니다.** 각 항목 옆에 단위와 허용 범위를 적었습니다. 설정 변경은 기본 브랜치에 병합한 뒤 새 실행부터 적용됩니다.

## 설정 바꾸기

| 바꾸려는 항목 | 설정 키 | 적용 방식 |
| --- | --- | --- |
| 분석 주기와 표본 | `batch.weekdays`, `min_prs`, `validation_percent` | UTC 요일과 판정 완료 PR 수를 지정합니다. 검증 비율을 빼고 남은 표본은 개선에 사용합니다. |
| 개선 근거 | `batch.min_evidence_prs` | 동일 규칙에서 오탐·부분 유효·누락이 발생한 서로 다른 PR 수의 하한입니다. |
| 보관 기간 | `batch.retention_days`, `archive_days` | 리뷰·판정·검증 보고서와 병합 이력의 만료일을 각각 설정합니다. 저장소의 아티팩트 보관 한도 안에서 지정합니다. |
| 모델과 예산 | `model.*` | 모델명, 입력 문자 수, 출력 토큰 수, 요청 제한 시간, 토큰 단가를 지정합니다. 단가는 비용 추정용 예시이므로 계약 단가에 맞춥니다. |
| 품질 변화 | `quality.min_f1_gain_pp`, `min_precision_gain_pp`, `min_recall_gain_pp` | 각각 최소 변화량을 %p로 지정합니다. 0은 하락 금지입니다. |
| 치명적 결함 | `quality.min_p1_cases`, `max_p1_misses`, `max_new_p1_false` | 검증에 필요한 확정 P1 수, 기존 P1 누락과 신규 P1 오탐의 허용 건수를 지정합니다. |
| 비용·시간 | `quality.max_cost_growth_percent`, `max_time_growth_percent` | 기준 대비 평균 추정 비용과 평균 모델 응답 시간의 증가 상한을 %로 지정합니다. |
| 재검증 | `quality.retry_margin_pp`, `max_runs` | F1 변화가 하한에 근접하면 양쪽을 반복 실행합니다. 최초 비교도 횟수에 포함됩니다. |
| 사람 승인 | `approval.required_reviews`, `reviewers` | 최신 커밋의 승인 인원과 허용할 GitHub 로그인 목록을 지정합니다. 빈 목록이면 쓰기 권한자 전체가 대상입니다. |

예를 들어 판정 완료 PR 40건 중 10건을 검증에 쓰려면 기존 `[batch]`의 `min_prs = 40`, `validation_percent = 25`로 변경합니다. 월·목에 분석하려면 `weekdays = [1, 4]`로 지정합니다. 설정을 바꿀 때 워크플로와 스킬을 수정할 필요가 없습니다.

## 시작하기

1. 리뷰 대상 저장소의 기본 브랜치에 `skills/`, `specforge/`, `tests/`, `specforge.toml`, `.gitignore`와 [.github/workflows](.github/workflows)의 워크플로를 함께 배치합니다. 한 저장소에서 리뷰와 개선을 모두 실행합니다.
2. GitHub Actions Secret에 `OPENAI_API_KEY`를 추가합니다. 실행기는 OpenAI Chat Completions의 JSON 모드를 사용합니다. 모델에 변경 내역과 리뷰 의견을 전송할 수 있는 저장소에서만 사용하세요.
3. 개선안 자동 게시가 필요할 때만 저장소 Actions 설정에서 GitHub Actions의 PR 생성을 허용합니다. 기본 브랜치 보호 규칙에 **`specforge/quality`와 `specforge/approval`** 을 필수 상태 검사로 등록하고 병합 전 최신 브랜치 반영을 요구합니다. 상태 검사 등록 전에는 실패한 검사만으로 병합이 차단되지 않습니다.
4. 같은 저장소에서 일반 PR을 열고 리뷰 댓글의 실행 번호로 아래 판정 절차를 진행합니다. 표본이 모이면 **Actions → SpecForge Improve → Run workflow**에서 기본 브랜치를 선택해 수동 실행할 수 있습니다.

로컬에서는 Python 3.11 이상으로 설정과 테스트를 확인합니다. 추가 패키지나 API 키가 필요하지 않습니다.

```sh
python -B -m specforge.workflows check
python -B -m unittest discover -s tests -v
```

## 연동 확인

- **무료 검사** — 브랜치에 push하거나 PR을 열면 [SpecForge Check](.github/workflows/check.yml)의 `test` 작업이 시크릿 없이 설정과 테스트를 검사합니다. 같은 저장소의 일반 PR에서는 별도 Review 작업이 유료 호출을 할 수 있습니다.
- **실제 연결 검사** — 기본 브랜치에 배포한 후 **Actions → SpecForge Check → Run workflow**에서 기본 브랜치를 고르고 `live`를 체크합니다. 테스트 통과 후 GitHub API를 확인하고 리뷰 스킬·규칙과 짧은 합성 diff를 OpenAI에 한 번 전송합니다. PR을 만들거나 판정 표본을 저장하지 않습니다. 재실행은 별도 과금될 수 있습니다.
- **오류 확인** — `OPENAI_API_KEY is missing`이면 **Settings → Secrets and variables → Actions → Repository secrets**를 확인합니다. HTTP 401은 키, 403·404는 프로젝트 권한과 모델명, 429는 한도와 잔액을 확인합니다.

공개 저장소에서는 키를 TOML·댓글·커밋에 넣지 않습니다. `.env`, 개인 인증서, `record.json`, 로컬 로그는 Git에서 제외합니다. Actions에 올린 아티팩트와 PR 댓글은 공개될 수 있으므로 비공개 코드나 실제 고객 데이터를 넣지 마세요. 외부 포크는 자동 리뷰 대상에서 제외하며, 포크의 리뷰 규칙 검증은 쓰기 권한자의 명시적인 `/specforge verify`가 필요합니다.

## 파이프라인

```mermaid
flowchart TD
    A["PR 생성 또는 새 커밋"] --> B["review · 변경 내역과 지적 기록"]
    B --> C["triage · 사람 리뷰와 후속 수정 대조"]
    C --> D["담당자가 판정 확정"]
    D --> E{"분석 요일 또는 수동 실행 · 표본 충분?"}
    E -->|부족| F["추가 판정 대기"]
    E -->|충분| G["같은 PR을 묶어 설정 비율로 분리"]
    G --> H["개선용 · 반복 오류 확인"]
    H -->|근거 부족| I["기존 규칙 유지"]
    H -->|근거 충족| J["improve · 규칙 한 줄 변경"]
    G --> K["검증용 + 별도 회귀 사례"]
    K --> L["기존 결과 재사용 또는 재실행"]
    K --> M["후보 규칙으로 독립 리뷰"]
    J --> M
    L --> N{"품질 · P1 · 비용 · 시간 비교"}
    M --> N
    N -->|경계값| O["횟수 한도 내 양쪽 재검증"]
    O --> N
    N -->|미확정 또는 한도 소진| P["수동 판정 대기"]
    N -->|미달| I
    N -->|통과| Q["검증 보고서를 담은 초안 PR"]
    Q --> R{"최신 커밋 검증과 담당자 승인"}
    R -->|변경| M
    R -->|통과 후 병합| S["이력과 회귀 사례 보관 · 사용한 PR 제외"]
```

## 리뷰 판정하기

쓰기 권한이 있는 담당자가 PR의 일반 댓글로 `/specforge triage 123456`을 입력합니다. `123456`은 리뷰 댓글에 표시된 Actions 실행 번호입니다. 제안된 JSON을 검토하고 아래처럼 **새 댓글**로 확정합니다. 첫 줄 다음에 코드 블록 기호 없이 JSON을 붙입니다.

```text
/specforge confirm 123456
{"regression":false,"labels":[
  {"path":"lib.py","line":12,"rule":"COMMON-01","severity":"P2","verdict":"false","reason":"호출 전에 빈 입력을 검사함"},
  {"path":"lib.py","line":25,"rule":"COMMON-02","severity":"P1","verdict":"missed","reason":"예외 발생 시 기존 데이터가 손실됨"}
]}
```

- 원래 지적의 `path`, `line`, `rule`은 그대로 유지합니다. `valid`는 유효, `partial`은 부분 유효, `false`는 오탐, `missed`는 누락입니다. `deferred`와 `uncertain`은 점수에서 제외합니다. 확인한 문제가 전혀 없다면 `labels`는 빈 배열입니다.
- 검증에서 처음 발견한 지적은 보고서의 `unknown`에 기록합니다. 원래 PR에 전체 판정을 다시 제출하면서 해당 항목을 `missed` 또는 `false`로 추가하고 재실행합니다. 같은 PR은 가장 최근 확정 댓글만 사용합니다.
- 계속 검증할 사례는 `regression`을 `true`로 설정합니다. 이 PR은 일반 표본 수에 포함하지 않고 검증에만 추가합니다. 회귀 사례도 보관 기한이 지나면 만료됩니다.

## 스킬과 GitHub Actions

| 워크플로 | 실행과 책임 |
| --- | --- |
| [check.yml](.github/workflows/check.yml) | push·PR·수동 실행에서 오프라인 테스트를 수행합니다. 기본 브랜치 수동 실행 시 선택한 경우에만 실제 API를 점검합니다. |
| [review.yml](.github/workflows/review.yml) | 같은 저장소의 초안이 아닌 PR을 열거나 갱신할 때 [review](skills/review/SKILL.md)가 [규칙 목록](skills/review/rules.md)을 적용합니다. 커밋 SHA, 버전 해시, 모델과 실행 통계, 지적을 기록합니다. |
| [feedback.yml](.github/workflows/feedback.yml) | 판정 댓글로 [triage](skills/triage/SKILL.md)를 호출하거나 판정을 저장합니다. GitHub 리뷰 제출·변경·철회 시 승인 재검사를 요청합니다. |
| [improve.yml](.github/workflows/improve.yml) | 매일 UTC 02시 17분에 설정 요일을 확인합니다. 수동 실행은 요일 제한을 건너뜁니다. [improve](skills/improve/SKILL.md)가 반복 오류가 있는 규칙 한 줄을 제안하고 검증을 통과하면 별도 게시 작업이 초안 PR을 엽니다. |
| [verify.yml](.github/workflows/verify.yml) | 기본 브랜치의 설정과 [평가 코드](specforge/core.py)로 PR의 최신 SHA를 검사합니다. 자동 생성 PR의 워크플로가 승인 대기 상태이거나 상태 검사가 누락되면 담당자가 PR에 `/specforge verify`를 남겨 재검사할 수 있습니다. |
| [archive.yml](.github/workflows/archive.yml) | 리뷰 스킬·규칙 PR 병합 후 변경 전후 SHA, PR 설명, 최종 검증 결과와 회귀 사례를 보관합니다. 보관된 보고서의 일반 표본은 다음 분석에서 제외합니다. |

## 검증과 승인

- **데이터 분리** — 최근 확정된 고유 PR을 설정 건수만큼 선택합니다. PR 번호 해시로 정렬한 뒤 검증 건수를 반올림하고 양쪽에 최소 한 건씩 배정합니다. 개선 스킬에는 개선용 사례만 전달합니다.
- **비교 조건** — 당시 두 SHA로 변경 내역을 복원하고 해시를 확인합니다. 기준 스킬·명세·모델 설정이 같으면 첫 비교에서 기존 결과를 재사용합니다. 실제 모델 버전이 달라지면 기준도 다시 실행합니다. 후보에는 기존 지적, 정답, 후속 수정을 전달하지 않습니다.
- **품질** — 파일·줄·규칙이 일치해야 같은 문제로 집계합니다. 부분 유효는 발견으로 계산합니다. 반복 비교 시 전체 TP·FP·FN으로 Precision, Recall, F1을 구하고 P1 회귀는 한 번이라도 발생한 고유 사례를 셉니다. 근거 부족, 미판정 지적 또는 반복 한도 내 결론이 나지 않으면 게시하지 않습니다.
- **승인** — 리뷰 규칙·스킬 변경에 다른 파일을 섞을 수 없습니다. 설정·스킬·실행기·워크플로 변경에는 기존 설정의 승인 조건을 적용합니다. PR 작성자, 봇, 중복 승인, 이전 커밋 승인은 제외합니다. 일반 프로젝트 PR에는 이 승인 인원 제한을 적용하지 않습니다.

GitHub API에서 변경 내역을 읽고 기본 브랜치의 실행기만 실행합니다. 일부 토큰과 비밀번호 패턴을 가리지만 모든 민감 정보 제거를 보장하지 않습니다. 리뷰 댓글과 [Actions 아티팩트](https://docs.github.com/en/rest/actions/artifacts)는 저장소 열람자가 볼 수 있습니다. 원본 코드와 리뷰 근거가 비공개여야 한다면 비공개 저장소에서 사용하세요.

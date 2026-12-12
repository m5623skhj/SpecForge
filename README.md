# SpecForge

SpecForge는 코드·스킬·명세서 변경을 검토하고, 리뷰 규칙과 등록된 작업 지시를 개선합니다. 실제 PR의 판정 기록이나 실행 예제에서 반복되는 오류를 찾고, 독립된 검증 데이터에서 기준을 통과한 변경만 초안 PR로 제안합니다. 최종 병합은 담당자가 결정합니다.

**운영 설정은 [specforge.toml](specforge.toml) 한 파일에서 변경합니다.** 각 항목 옆에 단위와 허용 범위를 적었습니다. 설정 변경은 기본 브랜치에 병합한 뒤 새 실행부터 적용됩니다.

## 어떤 대상을 평가하나요?

| 대상 | PR에서 정적으로 검토할 내용 | 실행 벤치마크 지표 |
| --- | --- | --- |
| [코드](skills/review/rules.md) | 경계값, 자원 관리, 동시성 | 파일·줄·규칙·심각도가 일치한 지적의 F1 |
| [스킬](skills/review-skill/rules.md) | 지시 충돌, 입력·출력, 하위 스킬, 권한, 종료 조건 | 기대 결과를 충족한 사례 비율 |
| [명세서](skills/review-specification/rules.md) | 요구사항 충돌, 예외 조건, 측정 가능성, 호환성 | 충족한 요구사항 비율 |

PR에서는 변경된 텍스트만 검토합니다. 스킬이나 명세가 **실제로 어떤 결과를 내는지** 확인하려면 해당 파일과 입력·기대 결과를 [벤치마크](benchmarks)에 등록합니다. 모델에는 지시문과 입력만 전달하고 [평가기](specforge/benchmark.py)가 기대 결과와 비교합니다. 모델이 생성한 코드나 셸 명령을 실행하지 않습니다.

## 설정 바꾸기

| 바꾸려는 항목 | 설정 키 | 적용 방식 |
| --- | --- | --- |
| 대상과 경로 | `targets.<대상>.enabled`, `patterns` | 저장소 상대 경로를 skill → specification → code 순으로 분류합니다. `*`는 하위 경로도 포함합니다. 비활성 대상은 건너뜁니다. |
| 대상별 검증 | `targets.<대상>.min_benchmark_percent`, `max_regressions` | 벤치마크 최소 점수와 기존 성공 사례의 실패 허용 건수를 지정합니다. 대상별 `quality`는 공통값을 덮어씁니다. |
| 작업 스킬·명세 개선 | `batch.min_failed_cases`, `quality.min_task_gain_pp` | 개선용 실패 사례 수와 검증 점수의 최소 개선 폭을 지정합니다. |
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

1. 리뷰 대상 저장소의 기본 브랜치에 `skills/`, `specs/`, `benchmarks/`, `specforge/`, `tests/`, `specforge.toml`, `.gitignore`와 [.github/workflows](.github/workflows)의 워크플로를 함께 배치합니다. 한 저장소에서 리뷰와 개선을 모두 실행합니다.
2. GitHub Actions Secret에 `OPENAI_API_KEY`를 추가합니다. 실행기는 OpenAI Chat Completions의 JSON 모드를 사용합니다. 모델에 변경 내역과 리뷰 의견을 전송할 수 있는 저장소에서만 사용하세요.
3. 개선안 자동 게시가 필요할 때만 저장소 Actions 설정에서 GitHub Actions의 PR 생성을 허용합니다. 기본 브랜치 보호 규칙에 **`specforge/quality`와 `specforge/approval`** 을 필수 상태 검사로 등록하고 병합 전 최신 브랜치 반영을 요구합니다. 상태 검사 등록 전에는 실패한 검사만으로 병합이 차단되지 않습니다.
4. 같은 저장소에서 일반 PR을 열고 리뷰 댓글의 실행 번호로 아래 판정 절차를 진행합니다. 표본이 모이면 **Actions → SpecForge Improve → Run workflow**에서 기본 브랜치를 선택해 수동 실행할 수 있습니다.

로컬에서는 Python 3.11 이상으로 설정과 테스트를 확인합니다. 추가 패키지나 API 키가 필요하지 않습니다.

```sh
python -B -m specforge.workflows check
python -B -m specforge.benchmark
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
    A["SpecForge 실행"] --> B["PR 생성·갱신"]
    A --> C["등록된 작업을 수동 선택"]
    B --> D["파일별 분류 · 코드 / 스킬 / 명세서"]
    D --> E["대상별 리뷰 → 사람 판정 → PR별 기록"]
    E --> F{"표본과 반복 오류가 충분한가?"}
    F -->|아니요| X["기존 버전 유지"]
    F -->|예| G["개선용과 검증용 PR 분리"]
    G --> H["개선용 PR로 규칙 한 줄 수정 제안"]
    H --> I{"검증 PR에서 품질·P1·비용·시간 통과?"}
    I -->|미달 또는 미확정| X
    C --> J["개선용 입력으로 기존 스킬·명세 실행"]
    J --> K{"반복 실패가 충분한가?"}
    K -->|아니요| X
    K -->|예| L["실패 사례로 지시문 한 줄 수정 제안"]
    I -->|통과| M["별도 벤치마크에서 기존·후보 실행"]
    L --> M
    M --> N{"대상별 점수와 회귀 기준 통과?"}
    N -->|아니요| X
    N -->|예| O["보고서와 초안 PR 생성"]
    O --> P["최신 커밋 재검증 및 담당자 승인"]
    P --> Q["사람이 병합 → 결과와 회귀 사례 보관"]
```

## 벤치마크 사용법

**현재 성능 측정** — Actions → SpecForge Check → Run workflow에서 기본 브랜치를 선택합니다. `live`는 해제하고 `benchmark`에 아래 이름 하나를 넣습니다. 해당 작업의 로그에 점수와 통과한 사례 ID가 출력됩니다. 로컬에서는 `OPENAI_API_KEY` 환경 변수를 설정하고 `python -B -m specforge.benchmark --live skills/triage/SKILL.md`처럼 실행합니다.

| 입력할 이름 | 측정 대상 | 검증 사례 |
| --- | --- | --- |
| `code` | 코드 리뷰어 | [빈 입력 처리와 정상 코드](benchmarks/code/review.json) |
| `skill` | 스킬 리뷰어 | [출력 형식 충돌과 정상 지시](benchmarks/skill/review.json) |
| `specification` | 명세 리뷰어 | [나이 제한 충돌과 정상 조건](benchmarks/specification/review.json) |
| `skills/triage/SKILL.md` | 판정 스킬 자체 | [보류·오탐 분류](benchmarks/skill/triage.json) |
| `specs/priority.md` | 심각도 명세 자체 | [단일·복수 영향의 우선순위](benchmarks/specification/priority.json) |

**개선안 만들기** — Actions → SpecForge Improve → Run workflow에서 `suite`에 같은 이름을 입력합니다. 리뷰어는 사람이 판정한 PR 표본을 사용합니다. 비워 두면 정기 실행처럼 코드·스킬·명세서 순으로 첫 개선안까지 검사합니다. 작업 경로를 지정한 경우에만 해당 작업의 `training`을 실행해 실패를 수집합니다. 기존·후보에 같은 `cases`를 주고, 작업별 최소 점수·회귀·점수 상승·비용·시간을 모두 검사합니다. 자동 게시 대상은 등록된 한 파일의 규칙 또는 본문 한 줄입니다.

**새 작업 등록** — [판정 스킬 예제](benchmarks/skill/triage.json)처럼 `benchmarks/skill/*.json` 또는 `benchmarks/specification/*.json`에 `subject`, `training`, `cases`를 정의합니다. 대상은 일반 `skills/.../SKILL.md` 또는 `specs/...md` 파일입니다. 사례의 `id`와 `input`은 두 집합에서 중복될 수 없습니다. `expected`의 필드와 값은 일치해야 하고 배열은 길이와 순서까지 비교합니다. 추가 설명 필드는 허용합니다. 개선 스킬, 평가 코드, 정답, 운영 설정은 자동 수정 대상에서 제외됩니다.

실제 모델을 사용하는 측정과 개선에는 호출 비용이 발생합니다. 측정은 사례당 한 번, 변경 비교는 사례당 기존·후보 각각 한 번 호출합니다. 기본 제공 예제는 경로별 동작을 점검하는 소규모 표본입니다. 실제 품질 판단 전에는 독립적인 정상·결함 사례를 추가하세요.

## 비공개 비교 실험

공개 예제와 별도로 로컬에서 A(최소 요청과 규칙 ID 안내), B(기본 리뷰 스킬), D(자동 개선 후보)를 비교할 수 있습니다. C(사람이 개선한 스킬)는 별도 작성본이 없어 제외합니다. 이 실험은 코드·스킬·명세서의 **변경 사항을 검토하는 능력**을 평가합니다.

1. Git에서 제외한 `.specforge/pilot/`에 `manifest.json`, `inputs/<집합>/<ID>.diff`, `gold/<집합>/<ID>.json`을 둡니다. 실제 입력과 정답은 공개 저장소에 포함되지 않습니다. 각 입력은 한 파일을 추가하는 diff입니다.
2. `python -B -m specforge.experiment`로 입력 해시, 정답 줄 범위, 원본 그룹의 집합 간 중복을 검사합니다. `training`에서만 개선하고 `validation`과 `holdout`에서는 고정한 후보를 비교합니다.
3. 로컬 `OPENAI_API_KEY`와 비용 한도를 확인한 뒤 `python -B -m specforge.experiment --live`를 실행합니다. 유료 호출입니다. `[experiment]`의 횟수와 추정 비용 한도를 적용하고 기존 요청은 `ledger/`에서 재사용합니다. 기록을 지우면 누적 사용량을 추적할 수 없습니다.
4. `results.json`과 집합별 `*-details.json`에서 결과를 확인합니다. 파일·규칙·줄 번호가 정확히 일치하는 항목부터 매칭하고 그다음 허용 줄 범위를 사용합니다. 미매칭 지적은 잠정 오탐으로 집계하므로 별도 검토가 필요합니다. 자동 개선 근거가 부족하면 해당 대상의 D는 B 결과를 재사용합니다. 결과를 자동 게시하지 않습니다.

### 저장된 리뷰의 의미 기반 재채점

기존 실험이 끝나면 [재채점 실행기](specforge/rescore.py)가 개선용 데이터를 제외하고 검증과 최종 평가를 따로 집계합니다. 리뷰 생성과 개선 제안에는 GPT-4.1-mini를 사용합니다. 채점 방식 C에서는 [GPT-6.1 Terra Medium](skills/review-facts/SKILL.md)이 근거와 대안별 효과를 추출하고 [Python](specforge/scoring.py)이 점수를 계산합니다. 이 경로는 로컬 벤치마크에 적용하며 GitHub PR 판정과 운영 스킬을 자동 변경하지 않습니다.

```mermaid
flowchart TD
    A[고정된 리뷰와 확장 정답지] --> B[입력 해시와 잔여 예산 확인]
    B --> C{독립 예제의 결함과 수정안 구분 성공?}
    C -->|실패| X[중단 및 원인 검토]
    C -->|성공| D[Terra가 익명 리뷰의 사실관계 추출]
    D --> E[Python이 결함별 일대일 매칭과 F1 계산]
    D --> J[Python이 대안별 해결 조건과 남은 조건을 비교]
    E --> F{판정 충돌·위험·혼합 대안·감사 표본?}
    J --> F
    F -->|예| G[사람이 독립 판정]
    F -->|아니요| H[품질 게이트]
    G --> H
    H --> I[검증 및 최종 평가 보고서]
```

1. 원본 `gold/`를 보존하고 `.specforge/pilot/oracle.json`에 사례 ID별 객체를 추가합니다. `gold_hash`는 기존 정답 JSON을 `service.encode`한 문자열의 SHA-256입니다. `defects`는 원본 순서대로 `defect_id`, `condition`, `root_cause`, `impact`, `expected_fix`, `acceptable_alternatives`를 담습니다. 정상 사례는 빈 배열과 `forbidden_claims`에 정상인 근거를 넣습니다.
2. `python -B -m specforge.rescore`로 과금 없이 준비 상태를 확인합니다. `--calibrate`는 결함 식별·부분 해결·요구사항 변경·복수 대안을 유료로 검사합니다. `--live`는 두 검증을 모두 통과해야 본 평가를 시작합니다. 이미 완료된 요청은 저장된 응답을 재사용합니다. 한 사례의 여러 리뷰를 섞어 한 요청으로 보내며 지적이 없으면 호출을 생략합니다.
3. `facts-criteria/results.json`과 단계별 상세 기록에서 검출 F1, 정상 사례 오탐률, 품질 점수를 확인합니다. 같은 결함에는 가장 높은 점수 한 건만 인정하고 나머지는 오탐으로 집계합니다. 해결책이 틀려도 발견 사실은 유지합니다. 품질 점수는 누락을 0점으로 포함한 전체 정답 결함의 평균입니다. `remedy_percent`는 발견한 결함에서 얻은 해결책 점수의 백분율입니다.
4. `facts-criteria/audit.json`은 비교군과 AI 판정이 없는 검수용 입력입니다. 검수자는 별도 JSON에 동일한 `fingerprint`를 유지하고 `cases`의 각 값을 [검수 형식](skills/review-judge/SKILL.md)의 `{"decisions":[...]}`로 작성합니다. `python -B -m specforge.rescore --human 판정파일.json`으로 누적 판정 전체를 반영합니다. API 호출 없이 저장한 결과로 다시 집계합니다. `new`와 `uncertain`은 계속 검수 대상으로 남깁니다. 검수 전 수치는 잠정치입니다.

**해결책 판정** — 동시에 필요한 단계는 하나로 묶고 선택 가능한 대안은 따로 평가합니다. 완전 해결은 2점, 일부 실패만 해결하면 1점, 효과가 없거나 기존 정상 동작을 깨거나 요구사항을 바꾸면 0점입니다. 대안별 점수가 다르면 1점으로 잠정 집계합니다. 혼합 대안, 요구사항 변경, 회귀, 효과 불명은 사람이 검토합니다. 예를 들어 기본값을 허용 범위에 맞추는 안과 허용 범위 자체를 넓히는 안을 함께 제시하면 각각 2점과 0점입니다.

**부분 해결 판단** — 각 대안이 충족한 조건(`restored`)과 여전히 실패하는 조건(`outstanding`)을 따로 기록합니다. 예를 들어 필수 항목 두 개 중 하나를 복원한 제안은 전체 작업이 여전히 실패해도 1점입니다. 조건이 양쪽에 중복되거나 둘 다 비어 있으면 검수로 넘깁니다. 기존 정상 동작의 회귀와 필수 요건 완화는 우선해서 0점으로 처리합니다. 조건을 추출하는 과정에는 여전히 모델의 판단이 들어갑니다.

**채점 방식 비교 절차** — 기준선과 새 후보를 같은 사례로 비교합니다. 개발 사례에서 오류 원인을 찾아 수정하고 별도 검증과 과거 사례 재평가를 거쳐 후보를 먼저 확정합니다. 마지막으로 보류해 둔 사례에서 결함 매칭, 명확한 해결책 점수, 검수 전환과 위험한 만점 판정을 따로 확인합니다. 지적 순서를 바꿔 재실행한 결과는 독립 표본에 더하지 않습니다.

[설정](specforge.toml)의 `scoring.weights` 합계는 100입니다. `scoring.random_audit_percent`는 재현 가능한 무작위 검수 비율입니다. `scoring.quality`는 기존 품질 기준에 점수 개선 폭·정상 사례 오탐률 증가·미확정 건수 제한을 더합니다. 미검수 건이 있으면 최종 승인을 보류합니다. `scoring.judge`에서 채점 모델, 추론 수준, 단가, 출력 한도와 별도 채점 예산을 설정합니다. 현재는 Terra 단가를 검증하며 검증 요청과 재채점을 합쳐 최대 25회·추정 1달러입니다. 원본 실험 비용은 별도입니다.

검수 시 [정답 검토](skills/oracle-review/SKILL.md), [채점 신뢰도 확인](skills/judge-calibration/SKILL.md), [실패 원인 분석](skills/failure-analysis/SKILL.md) 지침을 사용합니다. 최종 평가 사례와 검수 전 판정은 개선 입력에서 제외합니다.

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
- 검증에서 처음 발견한 지적은 보고서의 `unknown`에 기록합니다. 원래 PR에 전체 판정을 다시 제출하면서 해당 항목을 `missed` 또는 `false`로 추가하고 재실행합니다. 혼합 PR도 하나의 댓글로 판정합니다. 파일 경로에 따라 대상별로 나누고 각 대상에서 PR별 최신 판정을 사용합니다.
- 계속 검증할 사례는 `regression`을 `true`로 설정합니다. 이 PR은 일반 표본 수에 포함하지 않고 검증에만 추가합니다. 회귀 사례도 보관 기한이 지나면 만료됩니다.

## 스킬과 GitHub Actions

| 워크플로 | 실행과 책임 |
| --- | --- |
| [check.yml](.github/workflows/check.yml) | push·PR·수동 실행에서 오프라인 테스트를 수행합니다. 기본 브랜치 수동 실행에서 선택한 연결 검사 또는 벤치마크에만 API를 호출합니다. |
| [review.yml](.github/workflows/review.yml) | 같은 저장소의 일반 PR에서 [코드](skills/review/SKILL.md)·[스킬](skills/review-skill/SKILL.md)·[명세](skills/review-specification/SKILL.md)별로 한 번씩 호출합니다. 변경된 대상만 실행하며 벤치마크 파일은 제외합니다. |
| [feedback.yml](.github/workflows/feedback.yml) | 판정 댓글로 [triage](skills/triage/SKILL.md)를 호출하거나 판정을 저장합니다. GitHub 리뷰 제출·변경·철회 시 승인 재검사를 요청합니다. |
| [improve.yml](.github/workflows/improve.yml) | 매일 UTC 02시 17분에 설정 요일을 확인합니다. 수동 실행은 요일 제한을 건너뜁니다. [improve](skills/improve/SKILL.md)가 규칙 또는 작업 지시 한 줄의 수정을 제안하고 검증을 통과하면 별도 게시 작업이 초안 PR을 엽니다. |
| [verify.yml](.github/workflows/verify.yml) | 기본 브랜치의 설정과 [평가 코드](specforge/core.py)로 PR의 최신 SHA를 검사합니다. 자동 생성 PR의 워크플로가 승인 대기 상태이거나 상태 검사가 누락되면 담당자가 PR에 `/specforge verify`를 남겨 재검사할 수 있습니다. |
| [archive.yml](.github/workflows/archive.yml) | 리뷰어나 등록 작업의 PR 병합 후 변경 전후 SHA, PR 설명, 최종 검증 결과와 회귀 사례를 보관합니다. 보관된 보고서의 일반 표본은 다음 분석에서 제외합니다. |

## 검증과 승인

- **데이터 분리** — 최근 확정된 고유 PR을 설정 건수만큼 선택합니다. PR 번호 해시로 정렬한 뒤 검증 건수를 반올림하고 양쪽에 최소 한 건씩 배정합니다. 개선 스킬에는 개선용 사례만 전달합니다.
- **비교 조건** — 당시 두 SHA로 변경 내역을 복원하고 해시를 확인합니다. 기준 스킬·명세·모델 설정이 같으면 첫 비교에서 기존 결과를 재사용합니다. 실제 모델 버전이 달라지면 기준도 다시 실행합니다. 후보에는 기존 지적, 정답, 후속 수정을 전달하지 않습니다.
- **PR 표본 품질** — 파일·줄·규칙이 일치해야 같은 문제로 집계합니다. 부분 유효는 발견으로 계산합니다. 반복 비교 시 전체 TP·FP·FN으로 Precision, Recall, F1을 구하고 P1 회귀는 한 번이라도 발생한 고유 사례를 셉니다. 근거 부족, 미판정 지적 또는 반복 한도 내 결론이 나지 않으면 게시하지 않습니다.
- **승인** — 리뷰어 한 종류나 등록된 작업 하나를 변경할 때 다른 대상·정답·정책 파일을 섞을 수 없습니다. 설정·스킬·실행기·워크플로 변경에는 기존 설정의 승인 조건을 적용합니다. PR 작성자, 봇, 중복 승인, 이전 커밋 승인은 제외합니다. 일반 프로젝트 PR에는 이 승인 인원 제한을 적용하지 않습니다.

GitHub API에서 변경 내역을 읽고 기본 브랜치의 실행기만 실행합니다. 일부 토큰과 비밀번호 패턴을 가리지만 모든 민감 정보 제거를 보장하지 않습니다. 리뷰 댓글과 [Actions 아티팩트](https://docs.github.com/en/rest/actions/artifacts)는 저장소 열람자가 볼 수 있습니다. 원본 코드와 리뷰 근거가 비공개여야 한다면 비공개 저장소에서 사용하세요.

# 민감 변경 PR에서 사람 승인이 적용된 범위

공개 API 샘플 PR #23에서는 두 커밋 모두 CI가 성공했다. 첫 커밋에 대한 사람 승인으로 `review-guide/human`이 통과했고, 바로 다음 커밋에서는 같은 검사가 다시 실패했다. 두 번째 커밋도 별도 승인과 재실행을 거쳐 병합됐다. PR은 보호된 base의 `sensitive_paths`에 포함된 `.review/**`를 변경했다. 당시 설정은 Codex `0.169.0`, `gpt-6-luna`, `low`, AI 관찰 모드였고 전용 게시 App ID는 `5780251`이었다. [PR 변경 파일](https://github.com/NyongCho/code-review-guide-sample/pull/23/files) · [당시 설정](https://github.com/NyongCho/code-review-guide-sample/blob/1c5cc0d053bfbaed63ac44680a7353a7ceff3e9b/.review/config.json)

## 공개 API 샘플

아래는 전용 App이 게시한 완료 검사다. 시간은 2026년 11월 UTC이고, 실행 링크는 해당 시도를 가리킨다.

| 시점 | PR head | 리뷰 실행 | `review-guide/ci` | `review-guide/human` |
| --- | --- | --- | --- | --- |
| 18일 07:48, 승인 전 | `ed68645` | [44261377573 시도 1](https://github.com/NyongCho/code-review-guide-sample/actions/runs/44261377573/attempts/1) | [success](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/134655401137) | [failure](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/134655403911) |
| 18일 07:56, 첫 승인 후 | `ed68645` | [같은 실행 시도 2](https://github.com/NyongCho/code-review-guide-sample/actions/runs/44261377573/attempts/2) | [success](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/134659861403) | [success](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/134659864729) |
| 18일 08:07, 새 커밋 | `67f89f7` | [44263408251 시도 1](https://github.com/NyongCho/code-review-guide-sample/actions/runs/44263408251/attempts/1) | [success](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/134664897963) | [failure](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/134664902287) |
| 20일 02:05, 새 승인 후 | `67f89f7` | [같은 실행 시도 2](https://github.com/NyongCho/code-review-guide-sample/actions/runs/44263408251/attempts/2) | [success](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/136029032732) | [success](https://api.github.com/repos/NyongCho/code-review-guide-sample/check-runs/136029035353) |

두 승인 모두 `NyongCho/code-review-guide-sample`의 `main`에서 실행됐다. `base_sha`와 `policy_sha`는 모두 `1c5cc0d053bfbaed63ac44680a7353a7ceff3e9b`였고 `kind`는 `human-review`였다. 공개 댓글의 전체 binding으로 계산한 SHA-256이 각 승인 workflow에서 성공한 `approve-<digest>` job 이름과 일치했다. 보호 환경 `review-approval`의 승인 기록에는 두 번 모두 `NyongCho` 한 명이 해당 head를 명시했다.

| PR head | `input_digest` | 승인 근거 |
| --- | --- | --- |
| `ed68645b60774f53458e1eff9d93087d9b1abefe` | `c4c3d4494adf5676e6465d777aadc4488503b7f0f206a5afcd0b5e9bed3f3797` | [원본 binding](https://github.com/NyongCho/code-review-guide-sample/pull/23#issuecomment-6972439993) · [보호 환경 승인](https://api.github.com/repos/NyongCho/code-review-guide-sample/actions/runs/44261680919/approvals) · [일치한 job](https://github.com/NyongCho/code-review-guide-sample/actions/runs/44261680919/job/134656326330) |
| `67f89f7455067a838bc8683ed07b1fa7120e9b7f` | `57e162ad205c760838437813e8215f5f786fdd15859c86d36b9a58376aff27d2` | [원본 binding](https://github.com/NyongCho/code-review-guide-sample/pull/23#issuecomment-6972798705) · [보호 환경 승인](https://api.github.com/repos/NyongCho/code-review-guide-sample/actions/runs/44263550285/approvals) · [일치한 job](https://github.com/NyongCho/code-review-guide-sample/actions/runs/44263550285/job/134662544416) |

당시 실행기는 진입과 결과 게시 때 모두 `main`의 최신 브랜치 요구(`strict`), 관리자 적용, CI·사람 필수 검사의 App ID를 GitHub에서 확인했다. 따라서 표의 `failure` 두 건은 머지에 필요한 조건을 충족하지 못했다. PR #23에서 그 시점의 `mergeStateStatus` 또는 실제 머지 요청의 응답은 확보하지 못했다. 별도 PR #7에서는 같은 이름의 성공 검사가 있어도 지정된 App의 사람 검사가 실패한 head의 머지를 GitHub가 HTTP 405로 거절했다. [보호 설정 조회 시점](https://github.com/NyongCho/code-review-guide-sample/blob/1c5cc0d053bfbaed63ac44680a7353a7ceff3e9b/.review/bin/review_guide/pipeline.py#L153-L163) · [검사 출처와 보호 설정 검증](https://github.com/NyongCho/code-review-guide-sample/blob/1c5cc0d053bfbaed63ac44680a7353a7ceff3e9b/.review/bin/review_guide/github.py#L113-L125) · [PR #7의 거절 기록](https://github.com/NyongCho/code-review-guide/blob/87c038f6dcaca0cc5218c1beb02caa0c9734f7bb/docs/validation.md#L68-L70)

PR #23은 20일 02:06 UTC에 `b4b2348`로 병합됐다. 최종 재실행에서 AI 결과는 `incomplete`였고, 관찰 모드에서 CI와 사람 검사는 모두 통과했다. [최종 리뷰 댓글](https://github.com/NyongCho/code-review-guide-sample/pull/23#issuecomment-7028088361) · [병합 기록](https://github.com/NyongCho/code-review-guide-sample/commit/b4b23480928082cdd8ac6daee7020e419fe9f9e6)

## 비공개 구독 샘플

기본 브랜치 보호가 비활성이었고 규칙 집합 API는 플랜 업그레이드를 요구했다. 유일한 PR 실행은 전용 App 토큰을 발급하는 진입 단계에서 실패한 뒤 후속 job 76개를 생략했다. 이 경로에서는 승인 전 머지 차단, 동일 입력 승인, 새 커밋 재승인 모두 미검증이다. [비공개 PR 선행 작업 #7](https://github.com/NyongCho/code-review-guide/issues/7) · [모드별 승인 검증 #9](https://github.com/NyongCho/code-review-guide/issues/9)

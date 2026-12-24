export type RecruitmentPositionOption = {
  code: string
  title: string
  version: number
}

export type RecruitmentApplicationSummary = {
  position_code: string
  version: number
}

export type RecruitmentAssessment = {
  passed: boolean
  valid_until: string | null
}

export function recruitmentPositionTitle(
  positions: readonly RecruitmentPositionOption[],
  recruitment: RecruitmentApplicationSummary
) {
  return (
    positions.find(
      ({ code, version }) =>
        code === recruitment.position_code && version === recruitment.version
    )?.title || recruitment.position_code
  )
}

export function recruitmentResultText(
  result: { passed: boolean } | null | undefined
) {
  return result == null ? "待登记" : result.passed ? "已通过" : "未通过"
}

export function recruitmentAssessmentText(
  assessment: RecruitmentAssessment | null | undefined,
  now = Date.now()
) {
  if (assessment == null) return "待登记"
  if (!assessment.passed) return "未通过"
  const validUntil = assessment.valid_until
    ? Date.parse(assessment.valid_until)
    : Number.NaN
  return Number.isFinite(validUntil) && validUntil <= now
    ? "已通过，已过期"
    : "已通过"
}

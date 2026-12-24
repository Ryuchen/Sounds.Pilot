/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import {
  recruitmentAssessmentText,
  recruitmentPositionTitle,
  recruitmentResultText,
} from "./provider-registration.ts"

const providerRoot = resolve(dirname(fileURLToPath(import.meta.url)), "../..")
const authSource = readFileSync(resolve(providerRoot, "src/pages/Auth.tsx"), "utf8")
const registrationStart = authSource.indexOf("function InitialRegistrationPage()")
const registrationEnd = authSource.indexOf("type AuditionInfo")
assert.notEqual(registrationStart, -1)
assert.notEqual(registrationEnd, -1)
const registrationSource = authSource.slice(registrationStart, registrationEnd)

function between(source: string, start: string, end: string) {
  const from = source.indexOf(start)
  assert.notEqual(from, -1, `missing ${start}`)
  const to = source.indexOf(end, from)
  assert.notEqual(to, -1, `missing ${end}`)
  return source.slice(from, to)
}

void test("首次入驻读取开放岗位，普通入驻与空岗位不增加强制选择", () => {
  assert.match(
    authSource,
    /type RecruitmentPosition = \{[\s\S]*?code: string[\s\S]*?title: string[\s\S]*?version: number/
  )
  assert.match(registrationSource, /anonymous<Rules>\("\/provider-registration\/rules\/"\)/)
  assert.match(registrationSource, /Array\.isArray\(data\.recruitment_positions\)/)
  assert.match(registrationSource, /positions\.length > 0 \|\| positionCode !== ""/)
  assert.match(registrationSource, /<option value="">普通入驻（不选择招聘岗位）<\/option>/)
  assert.match(
    registrationSource,
    /mode === "apply" &&\s*!resubmit &&\s*rules\.data &&\s*\(positions\.length > 0 \|\| positionCode !== ""\)/
  )
})

void test("首次选择招聘才提交三字段，普通入驻与材料补交都不带", () => {
  const payloadSource = between(
    registrationSource,
    "const data = new FormData()",
    "next = await anonymous("
  )
  const recruitmentAppends =
    payloadSource.match(
      /data\.append\("(?:position_code|expected_position_version|client_request_id)"/g
    ) ?? []
  assert.equal(recruitmentAppends.length, 3)
  const recruitmentBlock = payloadSource.slice(
    payloadSource.indexOf("if (!resubmit && position) {")
  )
  assert.match(
    recruitmentBlock,
    /data\.append\("position_code", position\.code\)[\s\S]*?data\.append\("expected_position_version", String\(position\.version\)\)[\s\S]*?data\.append\("client_request_id", currentAttempt\.id\)/
  )
  assert.match(
    registrationSource,
    /resubmit\s*\?\s*"\/provider-registration\/resubmit\/"\s*:\s*"\/provider-registration\/"/
  )
  const formType = between(authSource, "type RegistrationForm = {", "}")
  assert.doesNotMatch(formType, /position_code/)
})

void test("提交前重读规则，停招、版本变化或读取失败均阻止提交", () => {
  const guard = between(
    registrationSource,
    "if (!resubmit && positionCode) {",
    "const data = new FormData()"
  )
  assert.match(guard, /await rules\.reload\(\)/)
  assert.match(
    guard,
    /if \(!fresh \|\| !Array\.isArray\(fresh\.recruitment_positions\)\)[\s\S]*?setError\([\s\S]*?return/
  )
  assert.match(guard, /const latest = fresh\.recruitment_positions\.find/)
  assert.match(guard, /if \(!latest\)[\s\S]*?setError\([\s\S]*?return/)
  assert.match(
    guard,
    /if \(previous && previous\.version !== latest\.version\)[\s\S]*?setError\([\s\S]*?return/
  )
  assert.match(guard, /position = latest/)
  assert.match(
    registrationSource,
    /暂时无法核对本店招聘岗位，未提交申请，请保留填写内容稍后重试。/
  )
  assert.match(
    registrationSource,
    /所选招聘岗位已停止报名，未提交申请，请重新选择岗位或普通入驻。/
  )
  assert.match(
    registrationSource,
    /招聘岗位规则已更新为 v\$\{latest\.version\}，请核对后重新提交。/
  )
})

void test("未知结果保留输入与同一请求号，内容变化换号且敏感输入不持久化", () => {
  const requestBlock = between(
    registrationSource,
    "if (!resubmit && position) {",
    "next = await anonymous("
  )
  assert.match(requestBlock, /requestId\("registration"\)/)
  assert.match(
    registrationSource,
    /const attempt = useRef<\{ revision: number; id: string \} \| null>\(null\)/
  )
  assert.match(
    requestBlock,
    /if \(\s*!currentAttempt \|\|\s*currentAttempt\.revision !== submissionRevision\.current\s*\)/
  )
  assert.doesNotMatch(
    requestBlock,
    /JSON\.stringify|form\.|photos|file\.|password|real_name|id_number|phone/
  )
  const fieldBlock = between(registrationSource, "function field(", "function changePosition(")
  assert.match(fieldBlock, /submissionRevision\.current \+= 1/)
  const positionBlock = between(registrationSource, "function changePosition(", "function clearDraft()")
  assert.match(positionBlock, /submissionRevision\.current \+= 1/)
  const confirmationInput = between(registrationSource, "确认密码", "</Field>")
  assert.match(confirmationInput, /setConfirmation\(e\.target\.value\)/)
  assert.doesNotMatch(confirmationInput, /submissionRevision/)
  const uploadBlock = between(
    registrationSource,
    'accept="image/jpeg,image/png,image/webp"',
    "</Field>"
  )
  assert.match(uploadBlock, /submissionRevision\.current \+= 1/)
  assert.match(registrationSource, /setNeedsCheck\(true\)/)
  assert.match(registrationSource, /核对申请状态/)
  assert.match(registrationSource, /原账号和密码核对申请状态/)
  assert.doesNotMatch(
    registrationSource,
    /保持内容重试沿用原请求号|修改内容会换新号|原请求号|换新号/
  )
  assert.match(authSource, /function failureConflict\(/)
  assert.match(registrationSource, /const conflict = failureConflict\(cause\)/)
  assert.match(
    registrationSource,
    /if \(!resubmit && positionCode && conflict\)\s*void rules\.reload\(\)\.catch\(\(\) => \{\}\)/
  )
  assert.match(
    registrationSource,
    /if \(!conflict && uncertain\(cause\)\) setNeedsCheck\(true\)/
  )
  const statusBlock = between(
    registrationSource,
    'if (mode === "status") {',
    "let position: RecruitmentPosition | null = null"
  )
  assert.match(statusBlock, /next\.username/)
  assert.match(statusBlock, /查询结果与待核对账号不一致/)
  assert.match(statusBlock, /clearDraft\(\)/)
  assert.match(statusBlock, /setResult\(next\)/)
  const clearBlock = between(registrationSource, "function clearDraft()", "function valid()")
  assert.match(clearBlock, /setPhotos\(\{\}\)/)
  assert.match(clearBlock, /setForm\(/)
  assert.match(clearBlock, /setConfirmation\(""\)/)
  assert.match(clearBlock, /attempt\.current = null/)
  assert.match(clearBlock, /setNeedsCheck\(false\)/)
  assert.doesNotMatch(registrationSource, /localStorage|sessionStorage/)
  const catchBlock = between(
    registrationSource,
    "} catch (cause) {",
    "} finally {"
  )
  assert.match(
    catchBlock,
    /mode === "status" && needsCheck && failureStatus\(cause\) === 400/
  )
  assert.match(catchBlock, /未查询到原申请，已保留填写内容，可按原内容重新提交。/)
  assert.match(catchBlock, /setError\(message\(cause\)\)/)
  assert.doesNotMatch(catchBlock, /attempt\.current = null/)
  assert.doesNotMatch(catchBlock, /setPhotos\(\{\}\)|setForm\(/)
})

void test("查询申请进度展示招聘岗位、培训考核与考核有效期", () => {
  assert.match(authSource, /recruitment\?: RecruitmentSummary/)
  assert.match(authSource, /recruitment_progress\?: RecruitmentProgress/)
  assert.match(authSource, /training: \{ passed: boolean \} \| null/)
  assert.match(
    authSource,
    /assessment: \{ passed: boolean; valid_until: string \| null \} \| null/
  )
  assert.match(
    registrationSource,
    /anonymous\("\/provider-registration\/status\/"/
  )
  assert.match(registrationSource, /本期培训/)
  assert.match(registrationSource, /本期考核/)
  assert.match(registrationSource, /考核有效期至/)
  assert.match(
    registrationSource,
    /recruitmentPositionTitle\(positions, resultRecruitment\)/
  )
  assert.doesNotMatch(
    registrationSource,
    /positions\.find\(\(\{ code \}\) => code === resultRecruitment\.position_code\)/
  )
  assert.match(
    registrationSource,
    /date\(resultProgress\.assessment\?\.valid_until\)/
  )
  assert.match(
    registrationSource,
    /recruitmentResultText\(resultProgress\.training\)/
  )
  assert.match(
    registrationSource,
    /recruitmentAssessmentText\(resultProgress\.assessment\)/
  )
  assert.match(registrationSource, /mode === "apply" && resubmit && resultRecruitment/)
})

void test("招聘岗位标题按岗位代码和规则版本匹配，过期考核明确标注", () => {
  const positions = [
    { code: "coach", title: "教练", version: 2 },
    { code: "host", title: "主持", version: 3 },
  ]
  assert.equal(
    recruitmentPositionTitle(positions, { position_code: "coach", version: 2 }),
    "教练"
  )
  assert.equal(
    recruitmentPositionTitle(positions, { position_code: "coach", version: 1 }),
    "coach"
  )
  assert.equal(
    recruitmentPositionTitle(positions, { position_code: "host", version: 2 }),
    "host"
  )
  assert.equal(
    recruitmentPositionTitle(positions, { position_code: "retired", version: 1 }),
    "retired"
  )
  const now = Date.parse("2026-01-10T00:00:00Z")
  assert.equal(
    recruitmentAssessmentText(
      { passed: true, valid_until: "2026-01-09T23:59:59Z" },
      now
    ),
    "已通过，已过期"
  )
  assert.equal(
    recruitmentAssessmentText(
      { passed: true, valid_until: "2026-01-11T00:00:00Z" },
      now
    ),
    "已通过"
  )
  assert.equal(
    recruitmentAssessmentText({ passed: false, valid_until: null }, now),
    "未通过"
  )
  assert.equal(recruitmentAssessmentText(null, now), "待登记")
  assert.equal(recruitmentResultText(null), "待登记")
  assert.equal(recruitmentResultText({ passed: true }), "已通过")
  assert.equal(recruitmentResultText({ passed: false }), "未通过")
})

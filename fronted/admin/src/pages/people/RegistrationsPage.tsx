import { useCallback, useEffect, useMemo, useRef, useState } from "react"
import { request } from "@/api/request"
import { AdminFilters } from "@/components/AdminFilters"
import {
  DataPageState,
  DataTable,
  Feedback,
  Field,
  Pagination,
  RefreshButton,
  useList,
  useLiveReload,
  useLoad,
  type Row,
} from "@/components/business"
import { Button } from "@/components/ui/button"
import { useAdminAuth } from "@/lib/auth"
import {
  RecordHeading as PageHeader,
  RecordNotice,
} from "../OrderRecordVisual"
import { buildRegistrationColumns } from "./RegistrationColumns"
import { RegistrationConfirmDialog } from "./RegistrationConfirmDialog"
import { RegistrationDetailDialog } from "./RegistrationDetailDialog"
import { RecruitmentPositions } from "./RecruitmentPositions"
import {
  buildRecruitmentAssessmentContext,
  hasRecruitmentAdmitAccess,
  hasRecruitmentViewAccess,
  pendingRegistrationAdmission,
  readReentryProgress,
  registrationHasRecruitment,
  resolveRegistrationReview,
  validAssessmentResultId,
  type ReentryProgress,
  type RegistrationReviewDraft,
} from "./people-helpers"

export function RegistrationsPage() {
  const [query, setQuery] = useState<Row>({ status: "PENDING", search: "" })
  const [searchDraft, setSearchDraft] = useState("")
  const list = useList("provider-registrations", query)
  const reloadPending = useRef(false)
  const [id, setId] = useState<number | null>(null)
  const current = useLoad(
    async () =>
      id
        ? (await request<Row>({ url: `/provider-registrations/${id}/` })).data
        : null,
    [id],
  )
  const [action, setAction] = useState<"approve" | "reject" | null>(null)
  const [reviewDraft, setReviewDraft] =
    useState<RegistrationReviewDraft | null>(null)
  const review = resolveRegistrationReview(reviewDraft, id, current.data)
  // 与 useState 的 setter 用法保持一致：既接受新对象，也接受基于当前草稿的更新函数。
  function setReview(update: Row | ((old: Row) => Row)) {
    setReviewDraft({
      id,
      data: typeof update === "function" ? update(review) : update,
    })
  }
  const auth = useAdminAuth()
  const canAudit = auth.hasPerm("registration:audit")
  const canViewRecruitment = hasRecruitmentViewAccess(auth.hasPerm)
  const canAdmitRecruitment = hasRecruitmentAdmitAccess(auth.hasPerm)
  const [, setReviewVersion] = useState(0)
  useEffect(() => {
    const update = () => setReviewVersion((value) => value + 1)
    window.addEventListener("pilot:admin-reviews", update)
    window.addEventListener("storage", update)
    return () => {
      window.removeEventListener("pilot:admin-reviews", update)
      window.removeEventListener("storage", update)
    }
  }, [])
  const pendingAdmission = pendingRegistrationAdmission(id)
  const hasRecruitment = registrationHasRecruitment(current.data)
  const shouldCheckReentry =
    id != null &&
    current.data != null &&
    current.data.status === "APPROVED" &&
    hasRecruitment &&
    canViewRecruitment
  const reentry = useLoad<ReentryProgress | null>(
    async () => {
      if (!shouldCheckReentry || id == null) return null
      const result = await request<unknown>({
        url: `/provider-registrations/${id}/reentry/`,
      })
      return readReentryProgress(result.data)
    },
    [id, shouldCheckReentry],
  )
  const reentryLoading = shouldCheckReentry && reentry.loading
  const reentryError = shouldCheckReentry ? reentry.error : ""
  const reentrySettled =
    !shouldCheckReentry || (!reentryLoading && !reentryError)
  const assessmentContext = useMemo(
    () =>
      canViewRecruitment && reentrySettled
        ? buildRecruitmentAssessmentContext(id, current.data, reentry.data)
        : null,
    [id, current.data, reentry.data, reentrySettled, canViewRecruitment],
  )
  const assessmentKey = assessmentContext?.key ?? ""
  const [assessmentSelection, setAssessmentSelection] = useState<{
    key: string
    id: number | null
  }>({ key: "", id: null })
  const assessmentSelectionStale =
    current.loading ||
    !!current.error ||
    assessmentSelection.key !== assessmentKey
  if (
    assessmentSelectionStale &&
    (assessmentSelection.key !== assessmentKey || assessmentSelection.id !== null)
  ) {
    setAssessmentSelection({ key: assessmentKey, id: null })
  }
  const assessmentResultId =
    assessmentContext &&
    !assessmentSelectionStale &&
    assessmentSelection.key === assessmentContext.key
      ? assessmentSelection.id
      : null
  const handleAssessmentChange = useCallback(
    (next: number | null) => {
      setAssessmentSelection({
        key: assessmentKey,
        id: validAssessmentResultId(next),
      })
    },
    [assessmentKey, setAssessmentSelection],
  )
  const recheck = async () => {
    await current.reload()
    if (shouldCheckReentry) await reentry.reload()
  }
  useLiveReload(list.reload)
  const columns = buildRegistrationColumns({
    canAudit,
    onSelect: setId,
  })
  // 相同筛选也主动重读；条件或页码变化交给 useList，已有请求不重复发起。
  const applyQuery = (next: Row) => {
    if (JSON.stringify(next) === JSON.stringify(query)) {
      if (list.page !== 1) {
        list.setPage(1)
      } else if (!list.loading && !reloadPending.current) {
        reloadPending.current = true
        void list.reload().finally(() => {
          reloadPending.current = false
        })
      }
      return
    }
    list.setPage(1)
    setQuery(next)
  }
  const resetFilters = () => {
    setSearchDraft("")
    applyQuery({ status: "PENDING", search: "" })
  }
  return (
    <DataPageState
      loading={list.loading}
      hasSnapshot={!!list.data}
      error={list.error}
      retry={list.reload}
      skeleton="registrations"
    >
      <div className="admin-registrations-page space-y-4">
        <PageHeader
          tone="feature"
          tag="注册审核"
          metrics={[
            {
              label: query.status === "PENDING" ? "等待审核" : "符合筛选",
              value: list.total,
            },
            {
              label: "本页现金待核验",
              value: list.rows.filter(
                (row) => row.status === "PENDING" && row.deposit_mode === "CASH",
              ).length,
            },
            {
              label: "本页待补充资料",
              value: list.rows.filter((row) => row.status === "REJECTED")
                .length,
            },
          ]}
          title="注册审核"
          description="核对实名材料与押金，审核通过后开通业务账号。"
        >
          <RefreshButton loading={list.loading} reload={list.reload} />
          <RecruitmentPositions />
        </PageHeader>
        <RecordNotice title="私密材料仅限授权审核">
          请核对证件正反面、姓名与号码；现金押金还须核实实际到账，不能仅凭图片通过。
        </RecordNotice>
        <Feedback message={list.error} retry={list.reload} />
        <DataTable
          snapshotAvailable={!!list.data}
          toolbar={
            <form
              onSubmit={(event) => {
                event.preventDefault()
                applyQuery({ ...query, search: searchDraft.trim() })
              }}
            >
              <AdminFilters
                primary={
                  <>
                    <Field
                      field={{
                        key: "registration-search",
                        label: "账号 / 姓名 / 手机号",
                      }}
                      value={searchDraft}
                      onChange={setSearchDraft}
                    />
                    <Field
                      field={{
                        key: "registration-status",
                        label: "审核状态",
                        type: "select",
                        options: [
                          ["PENDING", "待审核"],
                          ["APPROVED", "已通过"],
                          ["REJECTED", "已退回"],
                        ],
                      }}
                      value={query.status}
                      onChange={(value) =>
                        applyQuery({ ...query, status: value })
                      }
                    />
                  </>
                }
                actions={
                  <>
                    <Button type="submit">
                      查询申请
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      onClick={resetFilters}
                    >
                      重置
                    </Button>
                  </>
                }
              />
            </form>
          }
          title="注册申请列表"
          description={`本页 ${list.rows.length} 人`}
          empty="没有匹配的申请"
          emptyDescription="调整关键词或切换审核状态后再查看。"
          emptyAction={
            <Button variant="outline" onClick={resetFilters}>
              返回待审核
            </Button>
          }
          minWidth={1080}
          rows={list.rows}
          error={list.error}
          retry={list.reload}
          loading={list.loading}
          columns={columns}
        />
        <Pagination
          snapshotAvailable={!!list.data}
          page={list.page}
          total={list.total}
          loading={list.loading}
          onChange={list.setPage}
          pageSize={list.pageSize}
          onPageSizeChange={list.setPageSize}
        />
        <RegistrationDetailDialog
          id={id}
          data={current.data}
          loading={current.loading}
          error={current.error}
          reload={current.reload}
          canAudit={canAudit}
          canAdmitRecruitment={canAdmitRecruitment}
          canViewRecruitment={canViewRecruitment}
          assessmentContext={assessmentContext}
          assessmentResultId={assessmentResultId}
          onAssessmentChange={handleAssessmentChange}
          reentryLoading={reentryLoading}
          reentryError={reentryError}
          reentryReload={reentry.reload}
          pendingAdmission={pendingAdmission}
          onRecheck={recheck}
          review={review}
          setReview={setReview}
          onClose={() => {
            setAction(null)
            setId(null)
            setAssessmentSelection({ key: "", id: null })
          }}
          onApprove={() => setAction("approve")}
          onReject={() => setAction("reject")}
        />
        {action && current.data && (
          <RegistrationConfirmDialog
            action={action}
            id={id}
            data={current.data}
            loading={current.loading}
            error={current.error}
            review={review}
            canAudit={canAudit}
            canAdmitRecruitment={canAdmitRecruitment}
            assessmentContext={assessmentContext}
            assessmentResultId={assessmentResultId}
            pendingAdmission={pendingAdmission}
            onRecheck={recheck}
            onClose={() => setAction(null)}
            onSubmitted={() => {
              setAction(null)
              setId(null)
              setAssessmentSelection({ key: "", id: null })
              void list.reload()
            }}
          />
        )}
      </div>
    </DataPageState>
  )
}

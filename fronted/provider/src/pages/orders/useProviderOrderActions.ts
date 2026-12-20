import { mutateAndReload } from "@pilot/shared"
import { useState } from "react"
import { api, message, requestId, uncertain } from "@/lib/provider"
import {
  executeProviderOrderAction,
  isGrabTeamRequired,
} from "./order-helpers"
import type {
  Application,
  Order,
  OrderActionKind,
  OrderActionState,
  TeammateOption,
} from "./order-types"

export function useProviderOrderActions({
  availabilityBusy,
  dataLoading,
  dataError,
  reloadAll,
  guardView,
  setDetailId,
  setNotice,
}: {
  availabilityBusy: boolean
  dataLoading: boolean
  dataError: string
  reloadAll: () => Promise<unknown>
  guardView: () => () => boolean
  setDetailId: (orderId: number | null) => void
  setNotice: (text: string) => void
}) {
  const [action, setAction] = useState<OrderActionState | null>(null)
  const [file, setFile] = useState<File | null>(null)
  const [recording, setRecording] = useState<number | null>(null)
  const [recordingBusy, setRecordingBusy] = useState(false)
  const [partner, setPartner] = useState("")
  const [teammates, setTeammates] = useState<TeammateOption[]>([])
  const [teammateLoading, setTeammateLoading] = useState(false)
  const [teammateError, setTeammateError] = useState("")
  const [busy, setBusy] = useState(false)

  const needsTeam = isGrabTeamRequired(action)

  async function open(
    kind: OrderActionKind,
    order: Order,
    application?: Application,
    returnToDetail = false,
  ) {
    if (busy || availabilityBusy || dataLoading || dataError) {
      setNotice("请先刷新订单并核对最新状态。")
      return
    }
    if (returnToDetail) setDetailId(null)
    setNotice("")
    setFile(null)
    setRecording(null)
    setPartner("")
    setTeammates([])
    setTeammateError("")
    setAction({
      kind,
      order,
      application,
      returnToDetail,
      requestId: requestId(kind === "grab" ? "grab" : "fulfillment"),
    })
    if (
      kind === "grab" &&
      order.requires_boss_selection &&
      order.required_team_size === 2
    ) {
      if (!order.can_team_apply) {
        setNotice("当前订单暂不可组队，请刷新订单或联系客服。")
        setAction(null)
        return
      }
      setTeammateLoading(true)
      try {
        setTeammates(
          await api<TeammateOption[]>(`/orders/orders/${order.id}/teammates/`),
        )
      } catch (cause) {
        setTeammateError(message(cause))
      } finally {
        setTeammateLoading(false)
      }
    }
  }

  async function submit() {
    if (!action || busy || dataLoading || dataError) return
    setBusy(true)
    setNotice("")
    const currentAction = action
    try {
      let successNotice = ""
      const outcome = await mutateAndReload({
        role: "provider",
        isCurrent: guardView(),
        reload: reloadAll,
        mutate: async () => {
          successNotice = await executeProviderOrderAction({
            action: currentAction,
            needsTeam,
            recording,
            partner,
            file,
            post: api,
          })
        },
      })
      if (outcome.stale) return
      if (outcome.error) throw outcome.error
      setNotice(successNotice)
      setAction(null)
      if (currentAction.returnToDetail) setDetailId(currentAction.order.id)
    } catch (cause) {
      setNotice(
        uncertain(cause)
          ? "操作结果未确认，请刷新订单核对，暂勿重新提交。"
          : message(cause),
      )
      setAction(null)
    } finally {
      setBusy(false)
    }
  }

  return {
    action,
    setAction,
    file,
    setFile,
    recording,
    setRecording,
    recordingBusy,
    setRecordingBusy,
    partner,
    setPartner,
    teammates,
    teammateLoading,
    teammateError,
    busy,
    open,
    submit,
  }
}

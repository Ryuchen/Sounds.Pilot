import { request } from "./request"
import type { Row } from "@/components/business"

export const dashboardApi = {
  stats: (silent = false) =>
    request<Row>({ url: "/dashboard/stats", method: "get", silent }),
}

export const playerDashboardApi = {
  stats: (params?: Record<string, any>, silent = false) =>
    request<Row>({ url: "/dashboard/player", method: "get", params, silent }),
}

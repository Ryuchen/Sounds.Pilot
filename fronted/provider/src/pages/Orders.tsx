// 陪玩订单、组队报名与预约域入口页：各子域模块已按职责拆至 ./orders/，此处仅保留薄壳导出以维持既有路由与调用契约。
export type { OrderStatus, PaymentStatus } from "@pilot/shared"
export { RefundSummary } from "./orders/RefundSummary"
export { OrdersPage } from "./orders/OrdersPage"
export { ApplicationsPage } from "./orders/ApplicationsPage"
export { ApplicationDetailPage } from "./orders/ApplicationDetailPage"
export { ReservationsPage } from "./orders/ReservationsPage"

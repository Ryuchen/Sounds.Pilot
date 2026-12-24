// 订单与派单域入口页：各子域模块已按职责拆至 ./orders/，此处仅保留薄壳导出以维持既有路由与调用契约。
export type { OrderStatus, PaymentStatus } from "@pilot/shared"
export { default } from "./orders/OrdersPage"

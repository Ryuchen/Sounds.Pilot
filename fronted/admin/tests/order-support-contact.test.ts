import assert from "node:assert/strict"
import { dirname, resolve } from "node:path"
import { after, test } from "node:test"
import { fileURLToPath } from "node:url"
import { createElement } from "react"
import { renderToStaticMarkup } from "react-dom/server"
import { createServer } from "vite"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const server = await createServer({
  root,
  configFile: false,
  logLevel: "silent",
  resolve: { alias: { "@": resolve(root, "src") } },
  ssr: { noExternal: ["react-router"] },
  server: { middlewareMode: true, watch: { ignored: ["**/*"] } },
})
after(() => server.close())

const { MemoryRouter } = await server.ssrLoadModule("react-router")
const columnsMod = await server.ssrLoadModule(
  "/src/pages/orders/OrderColumns.tsx",
)
const asideMod = await server.ssrLoadModule(
  "/src/pages/orders/OrderDetailAside.tsx",
)

const baseRow = {
  id: 4,
  entity_no: "ORD-4",
  created_at: "2026-12-01T10:00:00Z",
  customer_name: "老板甲",
  customer_username: "boss_a",
  service_name_snapshot: "护航单",
  game_rounds: 1,
  escort_mode_display: "单陪",
  amount: 1200,
  coin_units_per_coin: 10,
  status: "PENDING",
  payment_status: "PAID",
  payment_status_display: "已支付",
  dispatch_route: "STAFF",
}

const columns = columnsMod.buildOrderColumns({
  hasPerm: () => true,
  onSelectDetail: () => {},
  onOperation: () => {},
})
const supportColumn = columns.find(
  (column: { key: string }) => column.key === "support_contact_name_snapshot",
)
const amountColumn = columns.find(
  (column: { key: string }) => column.key === "amount",
)
const orderNoColumn = columns.find(
  (column: { key: string }) => column.key === "order_no",
)
const customerColumn = columns.find(
  (column: { key: string }) => column.key === "customer_name",
)
if (!supportColumn || !amountColumn || !orderNoColumn || !customerColumn) {
  throw new Error("订单列缺失")
}

function supportListHtml(row: Record<string, unknown>): string {
  return renderToStaticMarkup(supportColumn.render({ ...baseRow, ...row }))
}

function detailHtml(row: Record<string, unknown>): string {
  return renderToStaticMarkup(
    createElement(
      MemoryRouter,
      null,
      createElement(asideMod.OrderDetailAside, {
        orderId: 4,
        row: { ...baseRow, ...row },
        hasPerm: () => true,
        onOperation: () => {},
      }),
    ),
  )
}

test("客服编号数字存在时列表和详情都显示编号，不误报未记录客服", () => {
  const row = {
    responsible_staff: 2,
    support_contact_name_snapshot: "",
    support_contact: null,
  }
  const listHtml = supportListHtml(row)
  assert.match(listHtml, /客服编号 2/)
  assert.doesNotMatch(listHtml, /—/)

  const html = detailHtml(row)
  assert.match(html, /客服编号 2/)
  assert.doesNotMatch(html, /未记录客服/)
  assert.doesNotMatch(html, /下单时间/)
  const amountHtml = renderToStaticMarkup(
    amountColumn.render({ ...baseRow, ...row }),
  )
  assert.match(amountHtml, />120\s+浪花</)
  assert.doesNotMatch(amountHtml, /1200/)
  assert.match(
    renderToStaticMarkup(customerColumn.render({ ...baseRow, ...row })),
    /老板甲/,
  )
  assert.match(
    renderToStaticMarkup(orderNoColumn.render({ ...baseRow, ...row })),
    /ORD-4/,
  )
})

test("responsible_staff 无有效数字时不造编号，保留空态", () => {
  for (const value of [
    null,
    undefined,
    0,
    -1,
    1.5,
    "2",
    Number.NaN,
    { id: 2 },
  ]) {
    const row = {
      responsible_staff: value,
      support_contact_name_snapshot: "",
      support_contact: null,
    }
    const listHtml = supportListHtml(row)
    assert.doesNotMatch(listHtml, /客服编号/)
    assert.match(listHtml, /—/)

    const html = detailHtml(row)
    assert.doesNotMatch(html, /客服编号/)
    assert.match(html, /未记录客服/)
  }
})

test("门店客服名片与负责客服账号分开展示，保留原名片优先关系", () => {
  const both = {
    responsible_staff: 2,
    support_contact_name_snapshot: "名片客服甲",
    support_contact: { id: 7, name: "备用名片" },
  }
  const bothList = supportListHtml(both)
  assert.match(bothList, /名片客服甲/)
  assert.doesNotMatch(bothList, /备用名片/)
  assert.match(bothList, /客服编号 2/)
  const bothDetail = detailHtml(both)
  assert.match(bothDetail, /名片客服甲/)
  assert.match(bothDetail, /客服编号 2/)
  assert.doesNotMatch(bothDetail, /下单时间/)

  const contextName = {
    responsible_staff: 2,
    support_contact_name_snapshot: "",
    support_contact: { id: 7, name: "上下文名片" },
  }
  const contextList = supportListHtml(contextName)
  assert.match(contextList, /上下文名片/)
  assert.match(contextList, /客服编号 2/)
  const contextDetail = detailHtml(contextName)
  assert.match(contextDetail, /上下文名片/)
  assert.match(contextDetail, /客服编号 2/)

  const cardOnly = {
    responsible_staff: null,
    support_contact_name_snapshot: "仅名片客服",
    support_contact: null,
  }
  const cardOnlyList = supportListHtml(cardOnly)
  assert.match(cardOnlyList, /仅名片客服/)
  assert.doesNotMatch(cardOnlyList, /客服编号/)
  const cardOnlyDetail = detailHtml(cardOnly)
  assert.match(cardOnlyDetail, /仅名片客服/)
  assert.doesNotMatch(cardOnlyDetail, /客服编号/)
  assert.doesNotMatch(cardOnlyDetail, /未记录客服/)
})

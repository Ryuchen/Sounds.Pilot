const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const { chromium } = require('playwright')

const fixture = JSON.parse(fs.readFileSync(0, 'utf8'))
const backend = new URL(fixture.backend)
assert.equal(backend.hostname, '127.0.0.1')
const origins = {
  shenglang: 'http://sl.pilot.localhost:' + backend.port,
  xinan: 'http://xa.pilot.localhost:' + backend.port,
}
const dist = path.resolve(__dirname, '../fronted/provider/dist')
const pass = '/api/users/provider-pass/'
const evidence = process.env.PILOT_PASS_BROWSER_EVIDENCE
const sessionKey = slug => 'pilot:store:' + slug + ':pilot:fronted:provider:session:v1'
const session = name => JSON.stringify({ ...fixture.actors[name], sessionId: 'isolated-pass-' + name })
const legacyKey = 'pilot:store:shenglang:pilot:fronted:fund:provider:' + fixture.actors.sibling.user.id
  + ':/users/provider-pass/:{"days":1,"tier":"BRONZE"}'
const receiptButton = page => page.getByRole('button', { name: '按原号查回', exact: true })
const button = (page, name) => page.getByRole('button', { name, exact: true })
const buyBronze = page => button(page.locator('section').filter({ has: page.getByRole('heading', { name: '铜卡通行证' }) }), '采购1天')
const row = (page, id) => page.getByRole('article', { name: '购买记录 #' + id, exact: true })
const records = page => page.getByRole('region', { name: '采购记录', exact: true })
const writes = [], checks = [], errors = []
let interrupt, simultaneousLookup, stage = 'starting'
let liveServerQueue = Promise.resolve()

async function routeRequest(route) {
  const req = route.request(), url = new URL(req.url())
  if (!Object.values(origins).includes(url.origin)) return route.abort()
  if (!url.pathname.startsWith('/api/')) {
    const file = path.resolve(dist, '.' + (url.pathname === '/' ? '/index.html' : url.pathname))
    if (!file.startsWith(dist + path.sep) || !fs.existsSync(file)) return route.fulfill({ status: 404 })
    return route.fulfill({ path: file })
  }
  const post = req.method() === 'POST' && url.pathname.startsWith(pass)
  const payload = post ? req.postDataJSON() : null
  const fault = post && interrupt?.path === url.pathname ? interrupt.when : null
  if (fault) interrupt = null
  if (fault === 'before') {
    writes.push({ path: url.pathname, id: payload.client_request_id, sent: false })
    return route.abort('connectionreset')
  }
  // Django's in-memory LiveServerTestCase shares one SQLite connection per alias.
  const forward = liveServerQueue.then(() => route.fetch({
    url: backend.origin + url.pathname + url.search, headers: { ...req.headers(), host: url.host }, maxRedirects: 0,
  }))
  liveServerQueue = forward.then(() => {}, () => {})
  const response = await forward
  if (post) {
    const body = await response.json()
    if (url.pathname === pass + 'resolve/') {
      checks.push({ id: payload.client_request_id, operation: payload.operation, status: body.data?.status || response.status(),
        purchase: body.data?.purchase_id })
      if (simultaneousLookup?.id === payload.client_request_id) {
        simultaneousLookup.arrivals++
        if (simultaneousLookup.arrivals === 2) simultaneousLookup.release()
        await simultaneousLookup.wait
      }
    } else if (url.pathname === pass || url.pathname.endsWith('/refund/')) {
      writes.push({ path: url.pathname, id: payload.client_request_id, sent: true, code: body.code })
    }
    if (fault === 'after') {
      assert.equal(body.code, 0, 'The business transaction must commit before losing its response')
      return route.abort('connectionreset')
    }
  }
  return route.fulfill({ response })
}

async function open(page, slug) {
  await page.goto(origins[slug] + '/#/pass')
  await page.getByRole('heading', { name: '接单通行证' }).waitFor()
  await page.getByText('当前通行证', { exact: true }).waitFor()
}

async function changeLogin(otherTab, name) {
  await otherTab.evaluate(([key, value]) => localStorage.setItem(key, value), [sessionKey('shenglang'), session(name)])
}

async function screenshot(page, name) {
  await page.evaluate(() => document.fonts.ready)
  const layout = await page.evaluate(() => ({
    width: innerWidth, content: document.documentElement.scrollWidth,
    font: getComputedStyle(document.querySelector('main') || document.body).fontFamily,
  }))
  assert.ok(layout.content <= layout.width, JSON.stringify(layout))
  assert.match(layout.font, /MiSans/i)
  if (evidence) {
    fs.mkdirSync(evidence, { recursive: true })
    await page.screenshot({ path: path.join(evidence, name + '.png') })
  }
}

async function buy(page, withPoints) {
  await buyBronze(page).click()
  const dialog = page.getByRole('alertdialog').or(page.getByRole('dialog'))
  if (withPoints) {
    await dialog.getByLabel('选择使用积分（选填）').fill('200')
    await button(dialog, '试算').click()
    await dialog.getByText(/实际使用 200 积分/).waitFor()
  }
  await button(dialog, '确认采购').click()
  await receiptButton(page).waitFor()
}

async function main() {
  const browser = await chromium.launch({ executablePath: process.env.PILOT_BROWSER_CHROMIUM || undefined,
    args: ['--no-proxy-server'] })
  const context = await browser.newContext({ viewport: { width: 390, height: 844 }, locale: 'zh-CN',
    reducedMotion: 'reduce', serviceWorkers: 'block', storageState: { cookies: [], origins: [
      { origin: origins.shenglang, localStorage: [
        { name: sessionKey('shenglang'), value: session('owner') },
        { name: legacyKey, value: fixture.legacy_payload.client_request_id },
      ] },
      { origin: origins.xinan, localStorage: [{ name: sessionKey('xinan'), value: session('neighbor') }] },
    ] } })
  context.setDefaultTimeout(12_000)
  await context.route('**/*', route => routeRequest(route).catch(async error => {
    errors.push(error.message)
    await route.abort().catch(() => {})
  }))
  await context.routeWebSocket('**/*', socket => socket.close())
  context.on('page', page => page.on('pageerror', error => errors.push(error.message)))
  const page = await context.newPage()
  try {
    stage = 'mobile-history'
    await open(page, 'shenglang')
    await records(page).getByRole('article').first().waitFor()
    assert.equal(await records(page).getByRole('article').count(), 20)
    await button(page, '查看全部记录').click()
    await button(page, '下一页').click()
    const original = row(page, fixture.oldest)
    await original.getByText('已退款', { exact: true }).waitFor()
    assert.equal(await records(page).getByRole('article').count(), 1)
    assert.ok(await button(page, '下一页').isDisabled())
    for (const text of ['实付 18 浪花', '积分抵扣 200 积分，抵 2 浪花', '退回 18 浪花，退回 200 积分']) {
      await original.getByText(text, { exact: true }).waitFor()
    }
    await page.evaluate(() => window.scrollTo(0, document.documentElement.scrollHeight))
    await screenshot(page, 'mobile-history')
    await button(page, '上一页').click()
    await records(page).getByText('已过期', { exact: true }).first().waitFor()
    assert.equal(await records(page).getByRole('article').count(), 20)

    stage = 'lost-purchase'
    interrupt = { path: pass, when: 'after' }
    await buy(page, true)
    const purchaseRequest = writes.at(-1).id
    await page.reload()
    await page.getByText('购买请求号 ' + purchaseRequest, { exact: true }).waitFor()
    await button(page, '查看全部记录').click()
    await button(page, '下一页').click()
    await row(page, fixture.oldest).waitFor()

    stage = 'same-store-new-login'
    const twin = await context.newPage()
    await twin.setViewportSize({ width: 1366, height: 1024 })
    await open(twin, 'shenglang')
    await changeLogin(twin, 'sibling')
    await page.getByText('购买请求号 ' + fixture.legacy_payload.client_request_id, { exact: true }).waitFor()
    await row(page, fixture.queued).getByText('待生效', { exact: true }).waitFor()
    assert.equal(await row(page, fixture.oldest).count(), 0)
    assert.equal(await page.getByText('购买请求号 ' + purchaseRequest, { exact: true }).count(), 0)
    assert.equal(await page.getByText('第 2 页', { exact: true }).count(), 0)
    await twin.reload()
    await receiptButton(twin).click()
    await twin.getByText('已查回原购买回执，购买记录 #' + fixture.queued + '。').waitFor()
    await row(twin, fixture.queued).scrollIntoViewIfNeeded()
    await screenshot(twin, 'desktop-queued-pass')

    stage = 'lost-refund'
    const refundPath = pass + fixture.queued + '/refund/'
    interrupt = { path: refundPath, when: 'after' }
    await button(row(twin, fixture.queued), '申请退款').click()
    await button(twin, '确认退款').click()
    await receiptButton(twin).waitFor()
    const refundRequest = writes.at(-1).id
    await twin.reload()
    await receiptButton(twin).click()
    await twin.getByText('已查回原退款回执，购买记录 #' + fixture.queued + '。').waitFor()
    await row(twin, fixture.queued).getByText('已退款', { exact: true }).waitFor()

    stage = 'recover-original-owner'
    await changeLogin(twin, 'owner')
    await page.getByText('购买请求号 ' + purchaseRequest, { exact: true }).waitFor()
    assert.equal(await row(page, fixture.queued).count(), 0)
    await twin.reload()
    let release
    const wait = new Promise(resolve => { release = resolve })
    simultaneousLookup = { id: purchaseRequest, wait, release, arrivals: 0 }
    await Promise.all([receiptButton(page).click(), receiptButton(twin).click()])
    await Promise.all([page, twin].map(tab => tab.getByText(/已查回原购买回执/).waitFor()))
    assert.equal(simultaneousLookup.arrivals, 2)
    simultaneousLookup = null
    await receiptButton(page).waitFor({ state: 'hidden' })
    const bought = checks.find(item => item.id === purchaseRequest && item.status === 'COMMITTED')
    assert.ok(bought?.purchase)
    await row(page, bought.purchase).getByText('已生效', { exact: true }).waitFor()

    stage = 'conflicting-saved-payload'
    const changedKey = 'pilot:store:shenglang:pilot:fronted:fund:provider:' + fixture.actors.owner.user.id
      + ':/users/provider-pass/:{"days":1,"tier":"SILVER"}'
    await twin.evaluate(([key, id]) => localStorage.setItem(key, id), [changedKey, purchaseRequest])
    await receiptButton(page).click()
    await page.getByText('请求号与原操作或原内容不符，请核对原记录', { exact: true }).waitFor()
    assert.equal(await page.evaluate(key => localStorage.getItem(key), changedKey), purchaseRequest)
    assert.ok(checks.some(item => item.id === purchaseRequest && item.status === 409))

    stage = 'other-store-and-unknown'
    const neighbor = await context.newPage()
    await open(neighbor, 'xinan')
    await button(neighbor, '查看全部记录').click()
    await row(neighbor, fixture.oldest).getByText('实付 40 星辉', { exact: true }).waitFor()
    assert.equal(await records(neighbor).getByRole('article').count(), 1)
    const wrongStore = await neighbor.evaluate(async ({ pass, token, payload }) => {
      const headers = { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' }
      const history = await fetch(pass + 'purchases/', { headers })
      const lookup = await fetch(pass + 'resolve/', { method: 'POST', headers,
        body: JSON.stringify({ client_request_id: payload.client_request_id, operation: 'purchase', payload }) })
      return [history.status, lookup.status, (await history.json()).data, (await lookup.json()).data]
    }, { pass, token: fixture.actors.owner.token, payload: fixture.legacy_payload })
    assert.deepEqual(wrongStore, [401, 401, undefined, undefined])
    interrupt = { path: pass, when: 'before' }
    await buy(neighbor, false)
    const unknown = writes.at(-1).id
    for (let attempt = 0; attempt < 2; attempt++) {
      await neighbor.reload()
      await receiptButton(neighbor).click()
      await neighbor.getByText('请求号 ' + unknown + ' 的结果仍待核对，已保留原记录。').waitFor()
      assert.ok(await buyBronze(neighbor).isDisabled())
    }
    assert.equal(writes.length, 3)
    assert.deepEqual(writes.map(item => [item.path, item.sent, item.code]), [
      [pass, true, 0], [refundPath, true, 0], [pass, false, undefined],
    ])
    assert.equal(checks.filter(item => item.id === unknown && item.status === 'UNKNOWN').length, 2)
    assert.deepEqual(errors, [])
    const proof = { chrome: browser.version(), viewports: [page.viewportSize(), twin.viewportSize()],
      purchase_request: purchaseRequest, purchase_id: bought.purchase,
      refund_request: refundRequest, refund_purchase_id: fixture.queued, unknown_request: unknown, writes, checks }
    console.log(JSON.stringify(proof))
  } catch (error) {
    throw new Error(stage + ': ' + error.message + '\n' + errors.join('\n') + '\n' +
      (await page.locator('body').innerText()).slice(0, 900))
  } finally { await browser.close() }
}

main().catch(error => { console.error(error.message); process.exitCode = 1 })

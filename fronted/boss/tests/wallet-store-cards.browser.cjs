const assert = require('node:assert/strict')
const { spawn } = require('node:child_process')
const { once } = require('node:events')
const net = require('node:net')
const path = require('node:path')
const readline = require('node:readline')

const { PILOT_CARD_BOSS_SOURCE: source, PILOT_CARD_BOSS_EVIDENCE: evidence,
  PILOT_CARD_BOSS_PYTHON: python, PILOT_CARD_BOSS_PLAYWRIGHT: playwright } = process.env
assert.ok(source && evidence && python && playwright, 'Supply the isolated source, fixture, Python and Playwright paths')
const { chromium, request } = require(playwright)
const { expect } = require(playwright + '/test')
const hosts = { 'sl.pilot.localhost': 'shenglang', 'xa.pilot.localhost': 'xinan' }
const left = 'sl.pilot.localhost', right = 'xa.pilot.localhost'
const cardsPath = '/api/wallet/store-cards/'
const detailPath = `${cardsPath}74002/`
const refreshPath = '/api/users/refresh/'

async function localPort() {
  const server = net.createServer()
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  const port = server.address().port
  await new Promise(resolve => server.close(resolve))
  return port
}

async function run() {
  const env = { PATH: process.env.PATH, LANG: process.env.LANG || 'en_US.UTF-8', PYTHONDONTWRITEBYTECODE: '1' }
  const fixture = spawn(python, ['-u', path.join(evidence, 'fixture.py')], {
    cwd: path.join(source, 'services/backend'),
    env: { ...env, DJANGO_SETTINGS_MODULE: 'config.isolated_control_fast_test_settings',
      PYTHONPATH: path.join(source, 'services/backend'), PILOT_CARD_BOSS_EVIDENCE: evidence },
  })
  const fixtureExit = once(fixture, 'close')
  const events = new Map(), pending = new Map()
  const lines = readline.createInterface({ input: fixture.stdout })
  lines.on('line', line => {
    if (!line.startsWith('{')) return
    const event = JSON.parse(line)
    events.set(event.event, event)
    pending.get(event.event)?.(event)
  })
  fixture.stderr.on('data', chunk => process.stderr.write(chunk))

  function readEvent(name) {
    if (events.has(name)) return Promise.resolve(events.get(name))
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error(`Fixture event unavailable: ${name}`)), 30000)
      pending.set(name, event => { clearTimeout(timer); pending.delete(name); resolve(event) })
      fixtureExit.then(([code]) => { clearTimeout(timer); reject(new Error(`Fixture exited ${code}: ${name}`)) })
    })
  }

  let browser, backend, vite, viteExit
  try {
    const { port: apiPort, sessions } = await readEvent('ready')
    const port = await localPort()
    const origin = host => `http://${host}:${port}`
    const allowedOrigins = new Set(Object.keys(hosts).map(origin))
    vite = spawn(process.execPath, [path.join(source, 'fronted/node_modules/vite/bin/vite.js'),
      '--host', '127.0.0.1', '--port', String(port), '--strictPort'], {
      cwd: path.join(source, 'fronted/boss'), env: { ...env, PILOT_API_PROXY: 'http://127.0.0.1:1' },
    })
    viteExit = once(vite, 'close')
    vite.stderr.on('data', chunk => process.stderr.write(chunk))
    await expect.poll(async () => (await fetch(`http://127.0.0.1:${port}/`).catch(() => null))?.status).toBe(200)
    backend = await request.newContext({ baseURL: `http://127.0.0.1:${apiPort}` })
    browser = await chromium.launch({ channel: 'chrome', headless: true,
      args: ['--host-resolver-rules=MAP sl.pilot.localhost 127.0.0.1, MAP xa.pilot.localhost 127.0.0.1'] })

    const requests = [], pageErrors = [], unexpectedWrites = []
    async function open(width, height, sessionByHost, displayFixture = false) {
      const context = await browser.newContext({ viewport: { width, height }, reducedMotion: 'reduce',
        isMobile: width < 768, hasTouch: width < 768, serviceWorkers: 'block' })
      await context.routeWebSocket('**/*', socket => socket.close())
      await context.addInitScript(({ sessionByHost, hosts }) => {
        const session = sessionByHost[location.hostname]
        if (session) localStorage.setItem(`pilot:store:${hosts[location.hostname]}:pilot:fronted:boss:session:v1`,
          JSON.stringify({ ...session, sessionId: 'isolated-card-owner' }))
      }, { sessionByHost, hosts })
      await context.route('**/*', async route => {
        const req = route.request(), url = new URL(req.url()), method = req.method()
        if (!allowedOrigins.has(url.origin)) return route.abort('blockedbyclient')
        if (!url.pathname.startsWith('/api/')) return route.continue()
        if (method !== 'GET' && url.pathname !== refreshPath) {
          unexpectedWrites.push({ method, pathname: url.pathname })
          return route.abort('blockedbyclient')
        }
        if (displayFixture && url.pathname === '/api/wallet/transactions/') {
          return route.fulfill({ status: 503, json: { code: 503, msg: '流水暂时不可用' } })
        }
        try {
          const res = await backend.fetch(url.pathname + url.search, {
            method, headers: { ...req.headers(), host: url.host }, data: req.postDataBuffer() || undefined,
            timeout: 9000, maxRedirects: 0,
          })
          if (url.pathname.startsWith(cardsPath) || url.pathname === refreshPath) {
            requests.push({ host: url.hostname, pathname: url.pathname, status: res.status() })
          }
          if (displayFixture && res.ok() && url.pathname === detailPath) {
            const body = await res.json()
            body.data.received_fen = 1500
            body.data.payment_verification_status = 'VERIFIED'
            body.data.payments[0].received_fen = 1200
            body.data.payments[0].trade_no = 'private-display-probe'
            body.data.payments[1].received_fen = 300
            return await route.fulfill({ status: 200, json: body })
          }
          return await route.fulfill({ status: res.status(), headers: res.headers(), body: await res.body() })
        } catch {
          return route.abort('failed').catch(() => {})
        }
      })
      const page = await context.newPage()
      page.setDefaultTimeout(12000)
      page.on('pageerror', error => pageErrors.push(String(error.message).split('\n')[0]))
      return { context, page }
    }

    const both = { [left]: sessions[left].owner, [right]: sessions[right].owner }
    const list = page => page.locator('.boss-store-cards')
    const toggle = page => list(page).getByRole('button', { name: /详情 · 卡号 74002/ })
    async function visit(page, host) {
      await page.goto(`${origin(host)}/#/wallet`)
      await expect(page.getByRole('heading', { name: '我的钱包' })).toBeVisible()
    }
    async function noHorizontalScroll(page) {
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth))
    }

    const mobile = await open(390, 844, both)
    await visit(mobile.page, left)
    await expect(list(mobile.page)).toContainText('150 浪花')
    assert.ok(!requests.some(row => row.pathname === detailPath), 'Details should wait for expansion')
    await toggle(mobile.page).tap()
    await expect(toggle(mobile.page)).toHaveAttribute('aria-expanded', 'true')
    await expect(list(mobile.page)).toContainText('按原价的 99% 计费')
    await expect(list(mobile.page)).toContainText('31')
    await expect(list(mobile.page).getByText('待核', { exact: true })).toHaveCount(3)
    await expect(list(mobile.page)).not.toContainText(/private-card|¥12\.00|¥3\.00/)
    assert.ok((await toggle(mobile.page).boundingBox()).height >= 44)
    await noHorizontalScroll(mobile.page)
    await list(mobile.page).evaluate(section => section.scrollIntoView({ block: 'center', behavior: 'instant' }))
    await list(mobile.page).screenshot({ path: path.join(evidence, 'mobile-390.png') })
    await visit(mobile.page, right)
    await expect(list(mobile.page)).toContainText('90 星辉')
    await expect(toggle(mobile.page)).toHaveAttribute('aria-expanded', 'false')
    await expect(list(mobile.page)).not.toContainText('150 浪花')
    console.log('390×844: original terms, pending payments, 44px touch target and same-tab store change passed.')

    const desk = await open(1440, 1000, both)
    await visit(desk.page, right)
    await toggle(desk.page).focus()
    await desk.page.keyboard.press('Enter')
    await expect(list(desk.page)).toContainText('按原价的 95% 计费')
    await expect(list(desk.page)).toContainText('暂无可查证的购买或续充记录')
    await expect(list(desk.page)).not.toContainText('按原价的 99% 计费')
    await noHorizontalScroll(desk.page)
    await desk.page.screenshot({ path: path.join(evidence, 'desktop-1440.png'), fullPage: true })
    await desk.page.keyboard.press('Enter')
    await expect(toggle(desk.page)).toHaveAttribute('aria-expanded', 'false')
    await expect(toggle(desk.page)).toBeFocused()
    console.log('1440×1000: second-store terms, empty payment records, keyboard expand/collapse passed.')

    const empty = await open(390, 844, { [left]: sessions[left].empty })
    await visit(empty.page, left)
    await expect(list(empty.page)).toContainText('暂无店存卡')
    await expect(list(empty.page)).not.toContainText('74002')
    const wrong = await open(390, 844, { [right]: sessions[left].owner })
    const startWrong = requests.length
    await wrong.page.goto(`${origin(right)}/#/wallet`)
    await expect.poll(() => requests.slice(startWrong).some(row => row.host === right
      && row.pathname === refreshPath && row.status === 401)).toBe(true)
    await expect(list(wrong.page).getByText('90 星辉')).toHaveCount(0)
    const foreign = await backend.get(cardsPath, { headers: {
      host: right, Authorization: `Bearer ${sessions[left].owner.token}`,
    } })
    assert.equal(foreign.status(), 401)
    console.log('The empty owner sees no cards. The store entry and card API reject the foreign-store session.')

    const display = await open(390, 844, both, true)
    await visit(display.page, left)
    await expect(display.page.getByRole('alert')).toContainText('流水暂时不可用')
    await toggle(display.page).tap()
    await expect(list(display.page)).toContainText('¥15.00')
    await expect(list(display.page)).toContainText('¥12.00')
    await expect(list(display.page)).toContainText('¥3.00')
    await expect(list(display.page)).not.toContainText('private-display-probe')
    console.log('Display-only response fixture: known fen formats as RMB, private fields stay hidden, and the card works with a ledger error.')

    await visit(mobile.page, left)
    await toggle(mobile.page).tap()
    await expect(list(mobile.page)).toContainText('开卡时条款')
    fixture.stdin.write('retire-shenglang\n')
    await readEvent('retired')
    const startRetired = requests.length
    await mobile.page.evaluate(() => window.dispatchEvent(new Event('boss:changed')))
    await expect.poll(() => requests.slice(startRetired).some(row => row.host === left
      && row.pathname.startsWith(cardsPath) && row.status === 401)).toBe(true)
    await expect(list(mobile.page).getByText(/150 浪花|开卡时条款/)).toHaveCount(0)
    await expect.poll(() => requests.slice(startRetired).some(row => row.pathname === refreshPath && row.status === 401)).toBe(true)
    console.log('Retired business cycle: the real card request and refresh reject the old session, and displayed values clear.')
    assert.deepEqual(unexpectedWrites, [])
    assert.deepEqual(pageErrors, [])
    fixture.stdin.write('stop\n')
    const verified = await readEvent('verified')
    const [exitCode] = await fixtureExit
    assert.equal(exitCode, 0)
    console.log(`Real card, receipt and wallet data stayed unchanged across ${verified.stores.length} stores.`)
  } finally {
    await browser?.close()
    await backend?.dispose()
    if (vite?.exitCode === null) vite.kill()
    if (viteExit) await viteExit
    if (fixture.exitCode === null) fixture.stdin.end('stop\n')
    await fixtureExit
  }
}

run().catch(error => { console.error(error.message); process.exitCode = 1 })

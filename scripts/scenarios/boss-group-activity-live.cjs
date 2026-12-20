/* Boss group activity through a built app and a real isolated Django live server. */
const assert = require('node:assert/strict')
const fs = require('node:fs')
const http = require('node:http')
const path = require('node:path')
const { chromium } = require('playwright')

const endpoint = '/api/chat/user-groups/mine/'
const hosts = { 'sl.pilot.localhost': 'shenglang', 'xa.pilot.localhost': 'xinan' }
const build = path.resolve(__dirname, '../../fronted/boss/dist')
const mediaTypes = {
  '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml',
  '.png': 'image/png', '.webp': 'image/webp', '.woff': 'font/woff', '.woff2': 'font/woff2',
}

async function localEntry(backend) {
  assert.equal(new URL(backend).hostname, '127.0.0.1')
  const server = http.createServer((request, response) => {
    const url = new URL(request.url, 'http://' + request.headers.host)
    if (!Object.hasOwn(hosts, url.hostname)) return response.writeHead(404).end()
    if (url.pathname.startsWith('/api/')) {
      const upstream = http.request(backend + url.pathname + url.search, {
        method: request.method, headers: request.headers,
      }, result => {
        response.writeHead(result.statusCode, result.headers)
        result.pipe(response)
      })
      upstream.on('error', () => response.writeHead(502).end())
      request.pipe(upstream)
      return
    }
    if (!url.pathname.startsWith('/boss/')) return response.writeHead(404).end()
    const file = path.resolve(build, url.pathname.slice('/boss/'.length) || 'index.html')
    if (!file.startsWith(build + path.sep) || !fs.statSync(file, { throwIfNoEntry: false })?.isFile()) {
      return response.writeHead(404).end()
    }
    response.writeHead(200, { 'Content-Type': mediaTypes[path.extname(file)] || 'application/octet-stream' })
    fs.createReadStream(file).pipe(response)
  })
  await new Promise((resolve, reject) => server.once('error', reject).listen(0, '127.0.0.1', resolve))
  return server
}

async function openScene(browser, port, input, scene) {
  const mobile = scene.viewport.width < 768
  const context = await browser.newContext({ viewport: scene.viewport, reducedMotion: 'reduce', serviceWorkers: 'block' })
  context.setDefaultTimeout(12000)
  try {
    await context.route('**/*', route => {
      const url = new URL(route.request().url())
      return Object.hasOwn(hosts, url.hostname) && url.port === String(port) ? route.continue() : route.abort()
    })
    const key = `pilot:store:${hosts[scene.host]}:pilot:fronted:boss:session:v1`
    await context.addInitScript(({ key, session }) => {
      if (!localStorage.getItem(key)) localStorage.setItem(key, JSON.stringify(session))
    }, { key, session: scene.session })
    const page = await context.newPage()
    const errors = [], reads = []
    page.on('pageerror', error => errors.push(error.message))
    page.on('response', response => {
      if (new URL(response.url()).pathname === endpoint) reads.push([response.request().method(), response.status()])
    })
    const origin = `http://${scene.host}:${port}`
    const screenshot = async name => {
      if (input.evidence && name) await page.screenshot({ path: path.join(input.evidence, `${name}.png`), fullPage: !mobile })
    }
    await page.goto(`${origin}/boss/#/messages`, { waitUntil: 'domcontentloaded' })
    if (scene.disabled) {
      await page.getByRole('heading', { name: '门店已停用', exact: true }).waitFor()
      assert.deepEqual(reads, [])
      assert.deepEqual(errors, [])
      return { store: hosts[scene.host], disabled: true, reads }
    }
    await page.getByRole('heading', { name: '消息中心', exact: true }).waitFor()
    const groupTab = page.getByRole('button', { name: '群活动', exact: true })
    const firstRead = page.waitForResponse(response => new URL(response.url()).pathname === endpoint &&
      response.status() === (scene.forbidden ? 403 : 200))
    if (mobile) await groupTab.click()
    else await groupTab.press('Enter')
    const wire = await (await firstRead).json()
    const groups = page.getByRole('region', { name: '已加入的群' })
    const activities = page.getByRole('region', { name: '收到的活动' })
    if (scene.forbidden) {
      await page.getByRole('alert').filter({ hasText: '群和活动待核对' }).waitFor()
      assert.equal(await groups.count(), 0)
      assert.equal(await activities.count(), 0)
      assert.deepEqual(errors, [])
      await screenshot(scene.screenshot)
      return { store: hosts[scene.host], forbidden: true, reads }
    }
    if (scene.groups.length) await groups.getByText(scene.groups[0], { exact: true }).waitFor()
    else await groups.getByText('暂无已加入的群', { exact: true }).waitFor()
    if (scene.activities.length) await activities.getByText(scene.activities[0], { exact: true }).waitFor()
    else await activities.getByText('暂无收到的群活动', { exact: true }).waitFor()
    assert.deepEqual(wire.data.groups.items.map(item => item.name), scene.groups)
    assert.deepEqual(wire.data.activity_receipts.items.map(item => item.title), scene.activities)
    assert.equal(await groups.getByRole('listitem').count(), scene.groups.length)
    assert.equal(await activities.getByRole('listitem').count(), scene.activities.length)
    if (scene.previous) assert.equal(await activities.getByText('旧账号周期', { exact: true }).count(), scene.previous)
    for (const hidden of scene.hidden || []) assert.equal(await page.getByText(hidden, { exact: true }).count(), 0)
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth), true)
    assert.equal(await groups.getByRole('link').count(), 0)
    assert.equal(await activities.getByRole('link').count(), 0)
    if (mobile) {
      assert.ok((await groupTab.boundingBox()).height >= 44)
      await page.locator('.boss-message-content').evaluate(panel => panel.scrollIntoView({ block: 'center' }))
      const received = await activities.boundingBox()
      const bottomNav = await page.getByRole('navigation', { name: '手机端导航' }).boundingBox()
      assert.ok(received.y >= 0 && received.y + received.height <= bottomNav.y, 'activity rows can scroll above bottom navigation')
    }
    await screenshot(scene.screenshot)

    if (scene.nextGroups) {
      const readPage = number => page.waitForResponse(response => {
        const url = new URL(response.url())
        return url.pathname === endpoint && url.searchParams.get('page') === String(number) && response.status() === 200
      })
      const secondPage = readPage(2)
      await page.getByRole('button', { name: '下一页', exact: true }).click()
      assert.deepEqual((await (await secondPage).json()).data.groups.items.map(item => item.name), scene.nextGroups)
      await groups.getByText(scene.nextGroups[0], { exact: true }).waitFor()
      assert.equal(await groups.getByRole('listitem').count(), scene.nextGroups.length)
      assert.equal(await page.getByRole('button', { name: '下一页', exact: true }).isEnabled(), false)
      const back = readPage(1)
      await page.getByRole('button', { name: '上一页', exact: true }).click()
      await back
      await groups.getByText(scene.groups[0], { exact: true }).waitFor()
    }
    if (scene.wrongToken) {
      const wrongStoreStatus = await page.evaluate(async ({ endpoint, token }) =>
        (await fetch(endpoint, { headers: { Authorization: `Bearer ${token}` } })).status,
      { endpoint, token: scene.wrongToken })
      assert.equal(wrongStoreStatus, 401)
    }
    if (scene.switchTo) {
      const anotherTab = await context.newPage()
      await anotherTab.goto(`${origin}/boss/#/messages`, { waitUntil: 'domcontentloaded' })
      await anotherTab.evaluate(({ key, session }) => localStorage.setItem(key, JSON.stringify(session)),
        { key, session: scene.switchTo })
      await groups.getByText('暂无已加入的群', { exact: true }).waitFor()
      await activities.getByText('暂无收到的群活动', { exact: true }).waitFor()
      for (const lastLogin of [...scene.groups, ...scene.activities]) {
        assert.equal(await page.getByText(lastLogin, { exact: true }).count(), 0)
      }
      await screenshot('changed-login')
      await anotherTab.close()
    }
    assert.ok(reads.length > 0 && reads.every(([method]) => method === 'GET'))
    assert.deepEqual(errors, [])
    return { store: hosts[scene.host], groups: scene.groups, activities: scene.activities, reads }
  } finally {
    await context.close()
  }
}

async function main() {
  const input = JSON.parse(fs.readFileSync(0, 'utf8'))
  const server = await localEntry(input.backend)
  let browser
  try {
    browser = await chromium.launch({ executablePath: process.env.PILOT_BOSS_TEST_CHROME || undefined,
      headless: true, args: ['--no-proxy-server', '--disable-background-networking'] })
    for (const scene of input.scenes) {
      const result = await openScene(browser, server.address().port, input, scene)
      process.stdout.write(JSON.stringify(result) + '\n')
    }
  } finally {
    if (browser) await browser.close()
    server.close()
  }
}

main().catch(error => { console.error(error.stack || error); process.exitCode = 1 })

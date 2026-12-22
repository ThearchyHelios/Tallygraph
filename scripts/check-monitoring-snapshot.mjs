// Only called by check-monitoring-snapshot.py against its private, disposable database.
import assert from 'node:assert/strict'
import { createHash, randomUUID } from 'node:crypto'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, samples] = process.argv.slice(2)
assert(/^\d+$/.test(port) && out)
const base = 'http://127.0.0.1:' + port
const snapshot = '/api/monitoring/runtime-snapshot'
const headers = { 'X-AgentLab-Request': '1' }
const password = randomUUID()
const browser = await chromium.launch({ executablePath: resolveChrome(), headless: true })
const errors = [], outside = [], uploads = []
const log = { browser: browser.version(), access: {}, windows: [] }
const open = p => p.getByRole('button', { name: '导出运行状态', exact: true })
const clean = text => assert(!text.includes('SITE_CANARY'), 'private field disclosed')
const navigate = async p => {
  await p.goto(base + '/monitoring/watches')
  await p.waitForLoadState('networkidle')
}
const makePage = async () => {
  const page = await browser.newPage({ viewport: { width: 1440, height: 960 }, serviceWorkers: 'block' })
  page.setDefaultTimeout(6500)
  page.on('pageerror', e => errors.push(e.name))
  await page.route('**/*', async route => {
    const req = route.request()
    if (!req.url().startsWith(base + '/')) {
      outside.push(req.method())
      return route.abort()
    }
    if (req.method() !== 'GET') uploads.push(req.method())
    return route.continue()
  })
  return page
}
const hash = bytes => createHash('sha256').update(bytes).digest('hex')
const page = await makePage()
const dialog = page.getByRole('dialog', { name: '导出运行状态' })
const button = name => dialog.getByRole('button', { name, exact: true })
const download = button('下载 JSON')
const json = dialog.locator('pre')
const ready = async days => {
  await dialog.locator('button:enabled', { hasText: '下载 JSON' }).waitFor()
  const text = await json.textContent()
  clean(text)
  clean(await dialog.textContent())
  const data = JSON.parse(text)
  assert.equal(data.window_days, days)
  assert.equal(data.format, 'agentlab.monitoring.v1')
  return text
}
const pause = () => new Promise(resolve => setTimeout(resolve, 150))
const pending = []
function hold() {
  const acquired = Promise.withResolvers()
  const release = Promise.withResolvers()
  pending.push(async route => {
    const response = await route.fetch()
    acquired.resolve((await response.json()).generated_at_utc)
    await release.promise
    await route.fulfill({ response }).catch(() => {}) // Aborted in the browser after a newer selection.
  })
  return { acquired: acquired.promise, release: release.resolve }
}

try {
  await page.route('**/api/monitoring/runtime-snapshot*', async route => {
    assert.equal(route.request().method(), 'GET')
    log.windows.push(Number(new URL(route.request().url()).searchParams.get('days')))
    const handler = pending.shift()
    if (handler) await handler(route)
    else await route.continue()
  })
  await navigate(page)
  assert.equal(log.windows.length, 0)
  const first = hold()
  await open(page).click()
  await first.acquired
  assert(await download.isDisabled())
  const second = hold()
  await button('近 1 天').click()
  await second.acquired
  await button('近 30 天').click()
  const chosen = await ready(30)
  second.release()
  first.release()
  await pause()
  assert.deepEqual(log.windows, [7, 1, 30])
  assert.equal(await ready(30), chosen)
  assert.match(await dialog.innerText(), /登录.*关闭|未开启登录/)
  assert.match(await dialog.innerText(), /全实例/)
  assert.match(await dialog.innerText(), /因子未闭合/)
  assert.match(await dialog.innerText(), /模型离线/)
  assert.match(await dialog.innerText(), /摘要已回退/)
  log.oldResponsesDiscarded = true
  await dialog.screenshot({ path: join(out, 'browser.off.png') })

  // A late response from a closed dialog cannot replace a newer response
  // for the same duration, even though the day count matches.
  const stale = hold()
  await button('刷新状态').click()
  const stamp = await stale.acquired
  assert(await download.isDisabled())
  await page.keyboard.press('Escape')
  await open(page).click()
  const reopened = await ready(30)
  assert.notEqual(JSON.parse(reopened).generated_at_utc, stamp)
  stale.release()
  await pause()
  assert.equal(await ready(30), reopened)
  log.closeAndReopen = true

  pending.push(route => route.fulfill({ status: 500, json: { detail: 'SITE_CANARY_ERROR' } }))
  await button('近 7 天').click()
  await button('重试').waitFor()
  clean(await dialog.textContent())
  assert(await download.isDisabled() && await json.count() === 0)
  await button('重试').click()
  const recovered = await ready(7)
  await button('刷新状态').click()
  assert.notEqual(await ready(7), recovered)
  log.retryAndRefresh = true

  function changeResponse(mutate) {
    pending.push(async route => {
      const result = await (await route.fetch()).json()
      mutate(result)
      await route.fulfill({ json: result })
    })
  }
  const malformed = [
    data => { data.current.watches.SITE_CANARY_KEY = 1 },
    data => { data.recent_reports[0].planner = 'SITE_CANARY_PLANNER' },
    data => { data.diagnostics.findings[0].reason = 'SITE_CANARY_REASON' },
    data => { data.diagnostics.findings[0].status = 'SITE_CANARY_STATUS' },
    data => { data.diagnostics.report_signals.SITE_CANARY_NESTED_KEY = 0 },
    data => { data.diagnostics.findings[0].message = 'SITE_CANARY_MESSAGE' },
    data => { data.generated_at_utc = '2026-02-29T12:00:00Z' },
    data => { data.runtime.schema_fingerprint = 'SITE_CANARY_FINGERPRINT' },
    data => { data.runtime.scheduler_configured = 1 },
    data => { data.window_days = 30 },
    data => { data.observations.count = -1 },
    data => { data.observations.gate.normal = 1001 },
    data => { data.recent_reports = Array(21).fill(data.recent_reports[0]) },
    data => { data.format = 'SITE_CANARY_FORMAT' },
  ]
  for (const mutate of malformed) {
    changeResponse(mutate)
    const received = page.waitForResponse(r => r.url().includes(snapshot))
    await (await button('重试').isVisible() ? button('重试') : button('刷新状态')).click()
    await received
    await button('重试').waitFor()
    assert(await download.isDisabled() && await json.count() === 0)
    clean(await dialog.textContent())
  }
  log.malformedRejected = malformed.length
  changeResponse(data => {
    delete data.diagnostics
    delete data.recent_reports[0].incomplete_event_evidence_count
  })
  await button('重试').click()
  await ready(7)
  assert.match(await dialog.innerText(), /旧版/)
  log.legacyWarning = true
  if (samples) {
    const advice = JSON.parse(readFileSync('frontend/src/pages/monitoring/snapshotAdvice.json', 'utf8'))
    log.replayed = {}
    for (const name of ['normal', 'fault', 'recovered']) {
      const data = JSON.parse(readFileSync(join(samples, name + '.json'), 'utf8'))
      pending.push(route => route.fulfill({ json: data }))
      await button('刷新状态').click()
      assert.deepEqual(JSON.parse(await ready(7)), data)
      const rendered = await dialog.innerText()
      for (const { reason } of data.diagnostics.findings) {
        const [title, action] = advice[reason]
        assert(rendered.includes(title) && rendered.includes(action))
      }
      log.replayed[name] = data.diagnostics.findings.length
      if (name === 'recovered') await dialog.getByText(advice.linked_success[0], { exact: true }).scrollIntoViewIfNeeded()
      await dialog.screenshot({ path: join(out, 'browser.' + name + '.png') })
    }
  }
  await button('近 1 天').click()
  const preview = await ready(1)
  await dialog.locator('summary', { hasText: '预览完整下载内容' }).click()
  assert(await json.isVisible())
  assert.equal(JSON.parse(preview).diagnostics.login_enabled, false)
  const before = log.windows.length
  // Change the state on the server only. No preview refresh or export
  // request should occur just because the user clicks Download.
  const admin = page.request
  const login = await admin.put(base + '/api/auth/settings', {
    headers, data: { mode: 'local', bootstrap: { username: 'operator', password } },
  })
  assert.equal(login.status(), 200)
  const latest = await admin.get(base + snapshot + '?days=1')
  assert.equal(latest.status(), 200)
  assert.equal(latest.headers()['cache-control'], 'no-store')
  log.cacheControl = latest.headers()['cache-control']
  assert.equal((await latest.json()).diagnostics.login_enabled, true)
  assert.equal(await json.textContent(), preview)
  const downloading = page.waitForEvent('download')
  await download.click()
  const file = await downloading
  const bytes = readFileSync(await file.path())
  clean(bytes.toString('utf8'))
  assert(bytes.equals(Buffer.from(preview, 'utf8')))
  assert.equal(log.windows.length, before)
  log.download = {
    previewBytes: Buffer.byteLength(preview), fileBytes: bytes.length, previewSha256: hash(preview),
    fileSha256: hash(bytes), extraRequests: log.windows.length - before, stateChangedBeforeClick: true,
  }
  log.access.off = 'visible with warning'
  await page.reload()
  await open(page).click()
  await ready(7)
  assert.doesNotMatch(await dialog.innerText(), /登录.*关闭|未开启登录/)
  log.access.admin = latest.status()
  await page.setViewportSize({ width: 390, height: 844 })
  assert(await dialog.locator('[data-modal-body]').evaluate(el => el.scrollWidth <= el.clientWidth))
  await dialog.screenshot({ path: join(out, 'browser.narrow.png') })
  await dialog.locator('summary', { hasText: '预览完整下载内容' }).click()
  assert(await dialog.locator('[data-modal-body]').evaluate(el => el.scrollWidth <= el.clientWidth))
  log.narrowPreviewWidth = page.viewportSize().width

  const checkRole = async role => {
    const other = await makePage()
    let user
    if (role !== 'anonymous') {
      const username = 'test_' + role
      const created = await admin.post(base + '/api/users', { headers, data: { username, role, password } })
      assert.equal(created.status(), 201)
      user = await created.json()
      assert.equal((await other.request.post(base + '/api/auth/login', { headers, data: { username, password } })).status(), 200)
    }
    let requests = 0
    other.on('request', r => { if (r.url().includes(snapshot)) requests++ })
    await navigate(other)
    if (role === 'admin') {
      await open(other).click()
      await other.getByRole('dialog').locator('button:enabled', { hasText: '下载 JSON' }).waitFor()
      const changed = await admin.patch(base + '/api/users/' + user.id, { headers, data: { role: 'builder' } })
      assert.equal(changed.status(), 200)
      await other.getByRole('button', { name: '刷新状态', exact: true }).click()
      await other.getByText(/管理员权限/).first().waitFor()
      assert(await other.getByRole('button', { name: '下载 JSON' }).isDisabled())
      assert.equal(await other.getByRole('dialog').locator('pre').count(), 0)
      await other.keyboard.press('Escape')
      await open(other).waitFor({ state: 'detached' })
      log.access.downgrade = 'preview cleared and button removed'
    }
    assert.equal(await open(other).count(), 0)
    assert.equal(requests, role === 'admin' ? 2 : 0)
    const response = await other.request.get(base + snapshot)
    assert.equal(response.status(), role === 'anonymous' ? 401 : 403)
    assert(!(await response.text()).includes('observations'))
    if (role !== 'admin') log.access[role] = { http: response.status(), automaticRequests: requests }
    await other.close()
  }
  for (const role of ['anonymous', 'user', 'builder', 'admin']) await checkRole(role)
  assert.deepEqual(errors, [])
  assert.deepEqual(outside, [])
  assert.deepEqual(uploads, [])
  assert.equal(pending.length, 0)
  log.pageErrors = errors.length
  log.externalRequests = outside.length
  log.pageWrites = uploads.length
  log.canaryLeaks = 0
  writeFileSync(join(out, 'browser.json'), JSON.stringify(log, null, 2) + '\n')
  console.log(log)
} finally {
  await browser.close()
}

import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'
import {checkWatchAccess} from './check-watch-access.mjs'
import {checkWatchInspector} from './check-watch-inspector.mjs'

const [port, out, scene, title] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const base = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_WATCH_LOGIN
delete process.env.AGENTLAB_WATCH_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const errors = []
const page = await browser.newPage({serviceWorkers: 'block'})
page.setDefaultTimeout(10000)
page.on('pageerror', e => errors.push(e.message))
await page.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort())
const button = name => page.getByRole('button', {name, exact: true})
const rows = page.getByRole('button', {name: /提醒 \d\d/})
const name = id => title + '提醒 ' + id
const select = id => rows.filter({hasText: name(id)}).click()
const heading = id => page.getByRole('heading', {name: name(id), exact: true})
const more = button('加载更多监控')
let release
try {
  await page.goto(base + '/monitoring/watches')
  await page.locator('#login-username').fill('reader')
  await page.locator('#login-password').fill(password)
  await button('登录').click()
  await heading('53').waitFor()
  assert.equal(await rows.count(), 50)
  assert.equal(await rows.filter({hasText: name('54')}).count(), 0)

  await checkWatchInspector({browser, page, base, out, password, title, rows, errors})

  // Return the previous selection only after the new one is visible.
  const held = new Promise(resolve => { release = resolve })
  const first = '/api/monitoring/watches/rule-52'
  await page.route(base + first, async route => {
    const response = await route.fetch()
    await held
    await route.fulfill({response})
  }, {times: 1})
  const started = page.waitForRequest(base + first)
  const finished = page.waitForResponse(base + first)
  await select('52')
  await started
  await select('51')
  await heading('51').waitFor()
  release()
  await (await finished).finished()
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  assert(await heading('51').isVisible(), '较慢的旧请求覆盖了当前选择')
  await button('编辑配置').click()
  assert.equal(await page.getByPlaceholder('请输入业务监控名称').inputValue(), name('51'))
  await button('取消').click()

  await button('已启用').click()
  await page.getByText(/暂无监控任务|没有符合条件的监控/).waitFor()
  assert.equal(await button('编辑配置').count(), 0)
  await button('草稿').click()
  await more.waitFor()
  const next = page.waitForResponse(r => {
    const route = new URL(r.url())
    return route.pathname === '/api/monitoring/watches' && route.searchParams.get('state') === 'draft' &&
      route.searchParams.get('cursor') === 'rule-04'
  })
  await more.click()
  assert((await next).ok())
  await rows.filter({hasText: name('01')}).waitFor()
  assert.equal(await rows.count(), 53)
  assert.equal(new Set(await rows.allTextContents()).size, 53)
  assert.equal(await more.count(), 0)
  await select('01')
  await heading('01').waitFor()
  const target = await heading('01').boundingBox()
  assert(target.y >= 0 && target.y + target.height <= page.viewportSize().height, '选择末页监控后详情应在视口内')
  assert.equal(await rows.count(), 53)
  await button('编辑配置').click()
  assert.equal(await page.getByPlaceholder('请输入业务监控名称').inputValue(), name('01'))
  assert.equal(await page.getByLabel('异常阈值', {exact: true}).inputValue(), '1')
  await page.screenshot({path: join(out, 'older-watch.png')})
  const updated = name('01') + '（已核对）'
  await page.getByPlaceholder('请输入业务监控名称').fill(updated)
  const saved = page.waitForResponse(r => r.url().endsWith('/watches/rule-01') && r.request().method() === 'PATCH')
  await button('仅存草稿').click()
  const response = await saved
  assert(response.ok())
  assert.equal((await response.json()).name, updated)
  await page.getByRole('heading', {name: updated, exact: true}).waitFor()
  assert.equal(await rows.count(), 53)
  assert.equal(await rows.filter({hasText: updated}).getAttribute('aria-pressed'), 'true')
  await checkWatchAccess({browser, base, password, out, page, errors})
  assert.deepEqual(errors, [])
} catch (e) {
  await page.screenshot({path: join(out, 'failure.png')})
  console.error(scene, (await page.locator('body').innerText()).slice(-260))
  throw e
} finally {
  release?.()
  await browser.close()
}

import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'
import { professionalNavigation } from './lib/navigation.mjs'

const [port, out, scene, name] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_WORK_LOGIN
delete process.env.AGENTLAB_WORK_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const errors = []
const denied = []
const requests = []
const chat = scene === 'support'
const directory = scene !== 'retail'
const daily = ['/work', '/chat', '/metrics', '/monitoring', '/apps', '/manage']
const nav = page => page.getByRole('navigation', {name: '主导航', exact: true})
const links = page => nav(page).locator('li > a[aria-keyshortcuts]').evaluateAll(els => els.map(el => el.getAttribute('href')))
const work = page => page.locator('[data-work-page="personal"]')
const management = page => page.locator('[data-work-page="management"]')
const btn = (scope, name) => scope.getByRole('button', {name, exact: true})
const capture = (page, file) => page.screenshot({path: join(out, file + '.png')})
const row = (page, text) => work(page).getByRole('link').filter({hasText: text})
async function login(user) {
  const page = await browser.newPage({serviceWorkers: 'block', viewport: {width: 1280, height: 860}})
  page.setDefaultTimeout(10000)
  page.on('pageerror', e => errors.push(e.message))
  page.on('response', r => {
    if (r.status() === 403) denied.push([user, new URL(r.url()).pathname])
  })
  await page.route('**/*', r => r.request().url().startsWith(url + '/') ? r.continue() : r.abort())
  if (user === 'reader') page.on('request', r => requests.push(new URL(r.url()).pathname))
  await page.goto(url + '/work')
  await page.locator('#login-username').fill(user)
  await page.locator('#login-password').fill(password)
  await btn(page, '登录').click()
  await work(page).waitFor()
  return page
}
try {
  const reader = await login('reader')
  const expected = ['/work', ...(chat ? ['/chat'] : []), ...(directory ? ['/metrics'] : []), '/monitoring', '/apps']
  assert.deepEqual(await links(reader), expected)
  const task = name + '月报审批'
  const incident = name + '低于预期'
  const workspace = name + '待核对'
  const proposal = page => page.getByRole('region', {name: '口径建议'}).getByRole('link').filter({hasText: name})
  for (const item of [task, incident, workspace]) await row(reader, item).waitFor()
  if (directory) await proposal(reader).waitFor()
  else assert.equal(await work(reader).getByText('口径建议').count(), 0)
  assert.equal(await work(reader).getByRole('alert').count(), 0)
  assert.doesNotMatch(await work(reader).innerText(), /eligible_total|facts|SELECT|COUNT\(/i)
  const find = work(reader).getByLabel('查找工作事项')
  await find.fill(name)
  await find.press('Enter')
  await row(reader, workspace).waitFor()
  await work(reader).getByLabel('事项类别').selectOption('modeling')
  assert.equal(await row(reader, task).count(), 0)
  await find.fill('不相干的工作区')
  await find.press('Enter')
  await work(reader).getByText('没有匹配的事项。').waitFor()
  await btn(work(reader), '清除筛选').click()
  await row(reader, workspace).waitFor()
  await row(reader, task).waitFor()
  await capture(reader, 'daily')
  await professionalNavigation(reader)
  const professional = [...(chat ? ['/chat'] : []), '/apps', '/monitoring', '/modeling', '/settings']
  assert.deepEqual(await links(reader), professional)
  await reader.reload()
  await row(reader, task).waitFor()
  assert.deepEqual(await links(reader), professional)
  await capture(reader, 'professional')
  await btn(nav(reader), '切换到日常导航').click()
  await row(reader, task).click()
  await reader.locator('[data-task-page]').getByText(task, {exact: true}).first().waitFor()
  await reader.goBack()
  await row(reader, incident).click()
  await reader.locator('main').getByText(incident, {exact: true}).first().waitFor()
  assert.match(reader.url(), /\/monitoring\/incidents\/[^/]+$/)
  await reader.goBack()
  await row(reader, workspace).click()
  await reader.getByText(name + '是否含撤销记录？', {exact: true}).first().waitFor()
  assert.equal(new URL(reader.url()).searchParams.get('tab'), 'questions')
  await reader.goBack()
  if (directory) {
    await proposal(reader).click()
    await reader.locator('[data-proposal]').waitFor()
    assert.equal(await btn(reader, '审核建议').count(), scene === 'subscriptions' ? 1 : 0)
    await reader.goBack()
  }
  await reader.setViewportSize({width: 390, height: 844})
  const unavailable = '**/api/work/incidents'
  await reader.route(unavailable, r => r.fulfill({status: 503, json: {detail: '简报暂不可用'}}))
  await btn(work(reader), '刷新').click()
  const retry = btn(work(reader).getByRole('region', {name: '监控异常'}), '重试')
  await retry.waitFor()
  await row(reader, task).waitFor()
  await row(reader, workspace).waitFor()
  assert.ok(await work(reader).evaluate(el => el.scrollWidth <= el.clientWidth + 2))
  await capture(reader, 'partial')
  await reader.unroute(unavailable)
  await retry.click()
  await row(reader, incident).waitFor()
  assert.equal(await work(reader).getByRole('alert').count(), 0)
  await reader.goto(url + '/manage')
  await reader.waitForURL(url + '/apps')
  assert.equal(await management(reader).count(), 0)
  assert.deepEqual(requests.filter(path => /^\/api\/(?:semantic-metrics|ontology|ledger\/calibers|workflows)\b/.test(path)), [])
  if (!directory) assert.deepEqual(requests.filter(path => /^\/api\/(chat\/definitions|work\/(proposals|requests))/.test(path)), [])
  assert.ok(!requests.includes('/api/work/maintenance'))
  assert.ok(!requests.includes('/api/work/capacity'))
  for (const user of ['maintainer', 'editor']) {
    const page = await login(user)
    assert.deepEqual(await links(page), daily)
    await nav(page).locator('a[href="/manage"]').click()
    const view = management(page)
    await proposal(view).waitFor()
    await view.getByRole('region', {name: '监控维护'}).getByRole('link').filter({hasText: name}).waitFor()
    assert.equal(await view.locator('a[href="/settings/identity"]').count(), user === 'editor' ? 1 : 0)
    assert.equal(await view.locator('a[href="/settings/audit"]').count(), user === 'editor' ? 1 : 0)
    assert.equal(await view.locator('a[href="/data/ontology"]').count(), 1)
    const capacity = view.locator('[data-capacity]')
    await capacity.locator('summary').click()
    assert.equal(await capacity.locator('[data-workload]').count(), 6)
    const replay = capacity.locator('[data-workload=replay]')
    assert.match(await replay.innerText(), /执行中 1 \/ 1/)
    assert.match(await replay.innerText(), /排队 1 项/)
    assert.match(await replay.innerText(), /最长等待 \d+ 秒/)
    if (user === 'editor') await capture(page, 'management')
    await proposal(view).click()
    await btn(page, '审核建议').waitFor()
    await page.keyboard.press('Alt+KeyW')
    await work(page).waitFor()
    await page.keyboard.press('Alt+KeyG')
    await view.waitFor()
    await professionalNavigation(page)
    assert.equal((await links(page)).length, 14)
    await page.keyboard.press('Alt+KeyI')
    await page.locator('[data-definition-directory]').waitFor()
  }
  assert.deepEqual(denied, [])
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'result.json'), JSON.stringify({
    scene, name, daily: expected, professional, task, incident, workspace, directory, reviewed: true,
    recovered: true, roleChecks: ['reader', 'maintainer', 'editor'],
  }))
} finally {
  await browser.close()
}

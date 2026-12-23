import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, sourceId, draft] = process.argv.slice(2)
assert(/^\d+$/.test(port) && sourceId && draft)
const base = 'http://127.0.0.1:' + port
const saved = '/api/datasources/' + sourceId
const browser = await chromium.launch({ executablePath: resolveChrome(), headless: true })
const page = await browser.newPage({ viewport: { width: 1360, height: 940 }, serviceWorkers: 'block' })
page.setDefaultTimeout(10000)
await page.route('**/*', route => route.request().url().startsWith(base + '/') ? route.continue() : route.abort())
const errors = []
const preflights = []
page.on('pageerror', error => errors.push(error.message))
page.on('request', request => {
  const path = new URL(request.url()).pathname
  if (path.endsWith('/preflight')) preflights.push(path)
})
page.on('response', res => {
  if (res.status() >= 500) errors.push(res.status() + ' ' + res.url())
})
const button = (name, root = page) => root.getByRole('button', { name, exact: true })
const card = page.getByRole('article', { name: '数据源 yf' })
const other = button('添加其他数据源')
const newConnection = button('新建数据库连接')
const save = button('保存并关联到当前空间')
const pathField = page.getByPlaceholder('/path/to/readonly.db')
const fileLabel = page.getByText(/文件绝对路径|数据库文件路径/)
const workspaces = '/api/modeling/workspaces'

async function clickFor(control, path, method = 'POST') {
  const response = page.waitForResponse(r => new URL(r.url()).pathname === path && r.request().method() === method)
  await control.click()
  const res = await response
  assert(res.ok(), method + ' ' + path + ' → ' + res.status())
  return res.json()
}

async function create(name, withSource) {
  await button('新建建模空间').click()
  await page.getByTestId('workspace-name').fill(name)
  if (withSource) await page.getByRole('checkbox', { name: /yf/ }).check()
  const workspace = await clickFor(button('创建空白建模空间'), workspaces)
  assert.deepEqual(workspace.source_ids, withSource ? [sourceId] : [])
  await page.waitForURL(url => url.searchParams.get('ws') === workspace.id)
  return workspace.id
}

async function checkSaved(cachedTables) {
  const result = await clickFor(button('重新体检', card), saved + '/preflight')
  assert.equal(result.kind, 'oracle')
  assert.equal(result.ok, true, result.summary)
  assert.equal(result.table_count, cachedTables)
  assert.match(result.summary, /上次同步/)
  await button('重新体检', card).waitFor()
  await card.getByText('连接正常', { exact: true }).waitFor()
  await card.getByRole('status').getByText(result.summary, { exact: true }).waitFor()
}

try {
  await page.goto(base + '/modeling')
  await create('业务分析', true)
  await card.waitFor()
  const summary = await card.innerText()
  for (const text of [/oracle/i, /只读/, /尚未体检/, /最近同步/, /可用表\s*1/]) assert.match(summary, text)
  assert(!await newConnection.isVisible() && !await pathField.isVisible() && !await save.isVisible())
  assert(!await fileLabel.count())
  assert(!await page.getByTestId('upload-datasource-file').count())
  await card.screenshot({ path: join(out, 'linked.png') })

  await clickFor(button('查看表结构', card), saved + '/schema', 'GET')
  await card.getByText(/order_id/).first().waitFor()
  assert.doesNotMatch(await card.innerText(), /amount_due/)
  await checkSaved(1)
  assert.deepEqual(preflights, [saved + '/preflight'])
  const { job } = await clickFor(button('同步表结构', card), saved + '/introspect')
  assert.equal(job.source_id, sourceId)
  // HTTP 202 alone does not mean that the new tables have become available.
  await card.filter({ hasText: /可用表\s*2/ }).waitFor()
  await card.getByText(/amount_due/).first().waitFor()
  await card.screenshot({ path: join(out, 'synced.png') })
  await page.reload()
  await card.filter({ hasText: /可用表\s*2/ }).waitFor()
  assert.match(await card.innerText(), /连接正常/)
  await button('查看表结构', card).click()
  await card.getByText(/amount_due/).first().waitFor()
  assert.match(await card.innerText(), /yf_shipments/)
  await button('收起表结构', card).click()
  await page.getByRole('heading', { name: '接入业务数据来源', exact: true }).evaluate(el => el.scrollIntoView({ block: 'start' }))
  await page.screenshot({ path: join(out, 'onboarding.png') })
  await button('继续下一步').click()
  await page.getByRole('heading', { name: '导入业务规范与核对报表', exact: true }).and(page.locator(':focus')).waitFor()

  // A saved check must never enable a new draft. Even a valid draft loses
  // its check as soon as the target changes.
  await other.click()
  await newConnection.click()
  const connector = page.getByRole('combobox', { name: '连接器类型' })
  assert.equal(await connector.inputValue(), '')
  assert(!await pathField.isVisible() && !await fileLabel.count())
  await connector.selectOption('oracle')
  await page.getByPlaceholder('ORCLPDB1').waitFor()
  assert(!await pathField.isVisible() && !await fileLabel.count())
  await connector.selectOption('sqlite')
  await page.getByPlaceholder(/erp_ro_db/).fill('sales_draft')
  assert(await save.isDisabled())
  const test = button('运行 5 项连接与权限测试')
  await pathField.fill(draft + '.missing')
  const failed = await clickFor(test, '/api/datasources/preflight')
  assert.equal(failed.error_category, 'file_missing')
  const draftFailure = page.locator('fieldset').getByRole('status').filter({ hasText: failed.summary })
  await draftFailure.waitFor()
  assert.doesNotMatch(await card.innerText(), /文件路径|无法打开/)
  await checkSaved(2)
  assert(await draftFailure.isVisible())
  assert(await save.isDisabled())
  await pathField.fill(draft)
  const valid = await clickFor(test, '/api/datasources/preflight')
  assert.deepEqual(valid.sample_tables, ['draft_only'])
  await save.and(page.locator(':enabled')).waitFor()
  assert.doesNotMatch(await card.innerText(), /draft_only/)
  await pathField.fill(draft + '.changed')
  assert(await save.isDisabled())
  assert(!await page.getByText(/draft_only/).count())

  // A blank workspace must still allow attaching the same saved connection.
  const blank = await create('空白空间', false)
  const existing = page.getByRole('button', { name: /选用已有数据源/ })
  await card.waitFor({ state: 'detached' })
  await existing.waitFor()
  assert(!await card.count() && !await pathField.isVisible())
  await existing.click()
  await clickFor(page.getByRole('button', { name: /yf/i }), workspaces + '/' + blank, 'PATCH')
  await card.waitFor()
  assert(!await newConnection.isVisible() && !await pathField.isVisible())
  assert.deepEqual(preflights, [saved + '/preflight', '/api/datasources/preflight',
    saved + '/preflight', '/api/datasources/preflight'])
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'modeling.json'), JSON.stringify({ browser: browser.version(), preflights }))
} catch (error) {
  writeFileSync(join(out, 'failure.txt'), await page.locator('body').innerText())
  await page.screenshot({ path: join(out, 'failure.png') })
  throw error
} finally {
  await browser.close()
}

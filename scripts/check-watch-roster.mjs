import assert from 'node:assert/strict'
import {join} from 'node:path'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, scene, label] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const base = 'http://127.0.0.1:' + port
const url = base + '/monitoring/watches'
const password = process.env.AGENTLAB_WATCH_LOGIN
delete process.env.AGENTLAB_WATCH_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const errors = []
const writes = []
const page = await browser.newPage({serviceWorkers: 'block', viewport: {width: 1280, height: 900}})
page.setDefaultTimeout(10000)
page.on('pageerror', e => errors.push(e.message))
page.on('request', req => {
  if (req.method() !== 'GET' && req.url().endsWith('/api/monitoring/watches')) writes.push(req.method())
})
await page.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort())
const button = name => page.getByRole('button', {name, exact: true})
const roster = page.getByTestId('watch-roster')
const object = name => roster.getByRole('checkbox', {name: new RegExp(name)})
const save = button('保存新版本并准备回放')
const confirm = button('确认名单并填入表单')
const response = async (path, action) => {
  const done = page.waitForResponse(r => r.url().endsWith(path) && r.request().method() === 'POST')
  await action()
  const result = await done
  assert(result.ok(), await result.text())
  return result.json()
}
async function edit(id) {
  await page.goto(url + '?watch=' + id)
  await button('编辑配置').click()
  const preview = await response('/' + id + '/validate', () => button('核对跟踪名单').click())
  assert(preview.valid, JSON.stringify(preview.issues))
  await roster.waitFor()
  return preview.target_preview
}
const shot = file => page.screenshot({path: join(out, file + '.png'), animations: 'disabled'})
try {
  await page.goto(url)
  await page.locator('#login-username').fill('reader')
  await page.locator('#login-password').fill(password)
  await button('登录').click()
  await button('新建指标跟踪').click()
  await page.getByLabel('监控指标').selectOption('eligible_total')
  await button('设为全量范围').click()
  await page.getByRole('button', {name: /^逐个检查/}).click()
  await page.getByLabel('如何处理新增对象').selectOption('require_approval')
  const preview = await response('/watches/preview-draft', () => save.click())
  assert(preview.valid && preview.target_preview.roster_missing)
  assert.equal(await roster.getByRole('checkbox').count(), 2)
  assert.match(await roster.innerText(), new RegExp(label))
  assert.doesNotMatch(await roster.innerText(), /m2|visitor/)
  assert(await confirm.isDisabled())
  assert.deepEqual(writes, [])
  await object('m1').check()
  await shot('roster')
  await confirm.click()
  assert.match(await page.getByTestId('watch-review').innerText(), /名单中的 1 个对象/)
  const first = await response('/versions', () => save.click())
  assert.deepEqual(writes, ['POST'])
  const original = [{account: 'm1'}]
  assert.deepEqual(first.monitoring_target.object_snapshot, original)
  const summary = page.getByTestId('watch-summary')
  await summary.getByText(/已确认的跟踪名单/).click()
  assert.match(await summary.innerText(), /m1/)
  assert.doesNotMatch(await summary.innerText(), /m3/)

  const id = first.watch_id
  const initial = await edit(id)
  assert.deepEqual(initial.snapshot_objects, original)
  assert.deepEqual(initial.pending_new_objects.map(o => o.scope), [{account: 'm3'}])
  assert(await object('m1').isChecked())
  assert(!await object('m3').isChecked())
  await object('m3').check()
  await page.getByRole('dialog', {name: '核对跟踪名单'}).getByRole('button', {name: '取消'}).click()
  await page.getByLabel('连续期数', {exact: true}).fill('3')
  const second = await response('/' + id + '/versions', () => save.click())
  assert.deepEqual(second.monitoring_target, first.monitoring_target)
  assert.equal(second.rule.consecutive, 3)

  await edit(id)
  await object('m1').uncheck()
  assert(await confirm.isDisabled())
  const search = page.getByLabel('搜索名单')
  await search.fill('m3')
  assert.equal(await roster.getByRole('checkbox').count(), 1)
  await object('m3').check()
  await search.fill('')
  assert.match(await roster.innerText(), /新增 1 个.*移除 1 个/)
  await shot('changed')
  await confirm.click()
  const third = await response('/' + id + '/versions', () => save.click())
  assert.equal(third.monitoring_target.object_snapshot_version, 2)
  assert.deepEqual(third.monitoring_target.object_snapshot, [{account: 'm3'}])
  const history = await (await page.request.get(base + '/api/monitoring/watches/' + id + '/versions')).json()
  assert.deepEqual(history.items.find(v => v.version === 1).monitoring_target.object_snapshot, original)
  const updated = await edit(id)
  assert.deepEqual(updated.pending_new_objects.map(o => o.scope), original)

  await edit('limited')
  await object('m3').check()
  assert(await confirm.isDisabled())
  assert.match(await roster.innerText(), /超过 1 个对象的上限/)
  await object('m1').uncheck()
  assert(await confirm.isEnabled())

  const legacy = await edit('legacy')
  assert(legacy.roster_missing)
  assert(await confirm.isDisabled())
  const saving = page.waitForRequest(req => req.url().endsWith('/legacy/validate'))
  await object('m1').check()
  await confirm.click()
  const replacement = await response('/legacy/versions', () => save.click())
  assert.deepEqual((await saving).postDataJSON().config.monitoring_target.object_snapshot, original)
  assert.deepEqual(replacement.monitoring_target.object_snapshot, original)
  assert.deepEqual(errors, [])
} catch (error) {
  console.error(scene, (await page.locator('body').innerText()).slice(-500))
  await shot('failure')
  throw error
} finally {
  await browser.close()
}

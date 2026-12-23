import assert from 'node:assert/strict'
import {join} from 'node:path'
import {writeFileSync} from 'node:fs'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, scene, selection] = process.argv.slice(2)
const {ref, key, otherKey, otherRef, plans, outsider, legacyKey, legacyRef} = JSON.parse(selection)
const origin = 'http://127.0.0.1:' + port
const path = '/monitoring/plans'
const target = '?definition=' + encodeURIComponent(ref)
const requirement = {
  retail: '使用当前零售销售额口径，仅按区域拆分。请生成方案。',
  subscription: '使用当前订阅月活口径，仅按区域拆分。请生成方案。',
  support: '使用当前客服评分口径，仅按区域拆分。请生成方案。',
}[scene]
const browser = await chromium.launch({executablePath: resolveChrome(), headless: true})
const page = await browser.newPage({serviceWorkers: 'block', viewport: {width: 1440, height: 920}})
const control = name => page.getByTestId('plan-' + name)
const option = async value => control('metric').locator('option').evaluateAll(
  (options, key) => options.find(item => item.value === key)?.textContent.split(' · ')[0], value)
async function assertSelectedName(value) {
  const heading = await page.getByRole('region', {name: '指定指标的归因方案'}).getByRole('heading').textContent()
  const name = heading.split(' · ')[0]
  assert(name && !name.includes('rows_table') && !name.includes('sales_log'))
  assert.equal(await option(value), name)
  return name
}
const writes = []
const errors = []
const reads = []
const shot = name => page.screenshot({path: join(out, name + '.png')})
page.on('pageerror', err => errors.push(err.message))
page.on('request', r => {
  if (!r.url().includes('/api/monitoring/')) return
  const events = r.method() === 'GET' ? reads : writes
  events.push(new URL(r.url()).pathname)
})
page.setDefaultTimeout(10000)
await page.route('**/*', r => r.request().url().startsWith(origin + '/') ? r.continue() : r.abort())
try {
  const other = '?definition=' + encodeURIComponent(otherRef)
  for (const route of [path + '?definition=outdated', path + target + '&definition=other',
    path + '/' + outsider + target, path + '/' + plans[0] + other]) {
    await page.goto(origin + route)
    await page.getByRole('alert').first().waitFor()
    assert.equal(await control('prompt').count(), 0)
    assert.equal(await control('save').count(), 0)
    assert(!(await page.locator('body').innerText()).includes('其他人的方案'))
  }
  assert(!reads.includes('/api' + path + '/' + outsider))

  await page.goto(origin + path + '?definition=' + encodeURIComponent(legacyRef))
  await control('prompt').waitFor()
  assert.equal(await control('metric').inputValue(), legacyKey)
  assert.equal(await assertSelectedName(legacyKey), '门店销售达成率')
  assert.equal(await control('title').inputValue(), '门店销售达成率变化分析')
  assert(await control('metric').isDisabled())
  await shot('legacy')
  await page.goto(origin + path + other)
  await control('prompt').waitFor()
  assert.equal(await control('metric').inputValue(), otherKey)
  assert(await control('metric').isDisabled())
  const otherName = await assertSelectedName(otherKey)
  assert.equal(await control('choice').count(), 0)
  assert.equal(await control('prompt').inputValue(), '')
  assert.deepEqual(writes, [])
  // State is passed by the app router. No user text is part of the shared URL.
  await page.evaluate(({url, requirement}) => {
    const state = {usr: {requirement}, key: crypto.randomUUID(), idx: history.state.idx + 1}
    history.pushState(state, '', url)
    dispatchEvent(new PopStateEvent('popstate', {state}))
  }, {url: path + target, requirement})
  await control('choice').waitFor()
  assert.equal(await control('choice').getByRole('link').count(), 2)
  assert(!reads.some(p => plans.some(id => p.endsWith('/' + id))))
  assert.equal(await control('prompt').count(), 0)
  await shot('choices')
  await control('choose-' + plans[0]).click()
  await control('prompt').waitFor()
  assert.equal(await control('metric').inputValue(), key)
  assert(await control('metric').isDisabled())
  const expected = await assertSelectedName(key)
  assert.notEqual(expected, otherName)
  assert.equal(await control('prompt').inputValue(), requirement)
  assert.equal(await control('objective').inputValue(), '每月复核变化最大的区域')
  assert((await control('title').inputValue()).endsWith('按地区'))
  assert(await control('save').isDisabled())
  assert(!page.url().includes(encodeURIComponent(requirement)))
  await control('node-holidays').waitFor()
  assert.deepEqual(writes, [])
  await shot('edit')
  await control('choices').click()
  await control('separate').click()
  assert.equal(await control('metric').inputValue(), key)
  assert.equal(await control('prompt').inputValue(), requirement)
  assert.equal(await control('objective').inputValue(), '')
  assert.equal(await control('node-holidays').count(), 0)
  assert.deepEqual(writes, [])
  if (process.env.AGENTLAB_PLAN_LIVE_MODEL) {
    const generating = page.waitForResponse(r => r.url().endsWith('/plans/assist'), {timeout: 60000})
    await control('generate').click()
    const response = await generating
    assert.equal(response.status(), 200)
    const requested = response.request().postDataJSON()
    assert.equal(requested.metric_key, key)
    assert.equal(requested.definition_ref, ref)
    assert.equal(requested.message, requirement)
    assert.equal(requested.plan_id, undefined)
    const suggestion = await response.json()
    assert(suggestion.audit.is_real_llm)
    assert.equal(suggestion.audit.model_name, process.env.AGENTLAB_PLAN_LIVE_MODEL)
    assert(suggestion.proposal.nodes.some(n => n.kind === 'dimension' && n.dimension === 'region'))
    assert.deepEqual(writes, ['/api' + path + '/assist'])
    writeFileSync(join(out, 'audit.json'), JSON.stringify({model: suggestion.audit.model_name,
      real: suggestion.audit.is_real_llm, nodes: suggestion.proposal.nodes.length}))
    await shot('suggestion')
    await control('apply').click()
    assert.deepEqual(writes, ['/api' + path + '/assist'])
  } else {
    await control('add-dimension').click()
    await control('node-label').fill('按区域拆分')
    await control('node-dimension').selectOption('region')
  }
  const saving = page.waitForResponse(r => r.request().method() === 'POST' && r.url().endsWith(path))
  await control('save').click()
  const response = await saving
  assert.equal(response.status(), 201)
  const saved = await response.json()
  assert.equal(saved.metric_key, key)
  assert.equal(response.request().postDataJSON().definition_ref, ref)
  assert(!plans.includes(saved.id) && !saved.active_version && !saved.runs.length)
  await page.waitForURL(origin + path + '/' + saved.id)
  await control('metric').waitFor()
  assert.equal(await control('metric').inputValue(), key)
  assert.equal(await option(key), expected)
  assert.equal(await option(otherKey), otherName)
  assert.equal(await control('prompt').inputValue(), '')
  await page.goto(origin + path)
  await control('metric').waitFor()
  assert.equal(await control('metric').inputValue(), '')
  assert.equal(await option(key), expected)
  assert.equal(await option(otherKey), otherName)
  assert.equal(await control('title').inputValue(), '')
  assert.equal(await control('prompt').count(), 0)
  assert.equal(await option(legacyKey), '门店销售达成率')
  assert.deepEqual(writes.filter(url => !url.endsWith('/assist')), ['/api' + path])
  assert.deepEqual(errors, [])
} catch (e) {
  await shot('failure')
  throw e
} finally {
  await browser.close()
}

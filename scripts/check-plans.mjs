import assert from 'node:assert/strict'
import {join} from 'node:path'
import {writeFileSync} from 'node:fs'
import {chromium} from '../frontend/node_modules/playwright-core/index.mjs'
import {resolveChrome} from './lib/env.mjs'

const [port, out, scene, key] = process.argv.slice(2)
assert(/^\d+$/.test(port) && ['retail', 'subscription', 'support'].includes(scene))
const base = 'http://127.0.0.1:' + port
const browser = await chromium.launch({executablePath: resolveChrome(), headless: true})
const page = await browser.newPage({viewport: {width: 1440, height: 1000}, serviceWorkers: 'block'})
page.setDefaultTimeout(15000)
await page.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort())
const errors = []
const log = {scene, models: []}
page.on('pageerror', e => errors.push(e.message))
const at = name => page.getByTestId('plan-' + name)
const screenshot = name => page.screenshot({path: join(out, name + '.png'), fullPage: true})
async function act(button, suffix, method = 'POST') {
  const response = page.waitForResponse(r => r.request().method() === method && r.url().endsWith(suffix), {timeout: 150000})
  await at(button).click()
  const res = await response
  assert(res.ok(), (await res.text()).slice(0, 360))
  const result = await res.json()
  if (suffix.endsWith('/assist')) {
    assert.equal(result.audit.provider_kind, 'real')
    assert.equal(result.audit.is_real_llm, true)
    assert.equal(result.audit.model_name, process.env.AGENTLAB_PLAN_LIVE_MODEL)
    log.models.push(result.audit)
  }
  return result
}
try {
  await page.goto(base + '/monitoring/plans')
  await at('metric').selectOption(key)
  if (scene === 'retail') {
    const doc = '按区域分析销售额下降。经营部采用支付金额，财务要求扣除退款，先确认以哪个口径为准。'
    const loaded = page.waitForResponse(r => r.url().endsWith('/plans/document'))
    await at('document').setInputFiles({name: '经营规则.md', mimeType: 'text/markdown', buffer: Buffer.from(doc)})
    assert.equal((await (await loaded).json()).text, doc)
    await at('prompt').fill('先帮我确认销售额统计口径。')
    const interview = await act('ask', '/plans/assist')
    assert(interview.questions.length && interview.references.includes(doc))
    await at('answer-0').fill('使用已发布的经营口径，支付金额不扣退款。')
    await screenshot('interview')
    await at('prompt').fill('请生成方案，第一步按区域核查，两期销售额下降时人工检查是否缺货，标记为假设。')
    const answer = await act('generate', '/plans/assist')
    assert(answer.proposal.nodes.some(n => n.kind === 'dimension' && n.dimension === 'region'))
    assert.equal((await (await page.request.get(base + '/api/monitoring/plans')).json()).plans.length, 0)
    await screenshot('suggestion')
    await at('apply').click()
    const region = answer.proposal.nodes.find(n => n.kind === 'dimension' && n.dimension === 'region')
    await at('node-' + region.id).click()
    assert.equal(await at('node-label').inputValue(), region.label)
  } else {
    await at('add-dimension').click()
    await at('node-label').fill('按区域对比')
    await at('node-dimension').selectOption('region')
  }
  await at('add-investigation').click()
  await at('node-label').fill('请核查同期的活动记录')
  await at('node-condition').selectOption('drop')
  await at('node-threshold').fill('1')
  const saved = await act('save', '/plans')
  const step = saved.draft.nodes.find(n => n.label === '请核查同期的活动记录')
  assert(step.parent_id && saved.draft.nodes.some(n => n.id === step.parent_id))
  assert.equal(saved.active_version, null)
  await page.waitForURL('**/plans/' + saved.id)
  await page.reload()
  await at('node-' + step.id).click()
  assert.equal(await at('node-threshold').inputValue(), '1')
  await at('node-countercheck').fill('与没有活动的同期记录对比')
  const edited = await act('save', '/plans/' + saved.id, 'PUT')
  assert.equal(edited.revision, 2)
  assert(edited.draft.nodes.find(n => n.id === step.id).countercheck.includes('没有活动'))
  await screenshot('edited')
  await at('tab-trial').click()
  await at('base-0').fill('2026-04')
  await at('target-0').fill('2026-05')
  const trial = await act('trial', '/trial')
  const run = trial.runs[0]
  assert.equal(run.status, 'passed', JSON.stringify(run.pairs))
  assert(run.current && run.pairs[0].results.some(r => r.status === 'verified'))
  assert(Math.abs(run.pairs[0].target_value - {retail: 40, subscription: 3, support: 8.48}[scene]) < 0.0001)
  await at('run-result').waitFor()
  await screenshot('trial')
  await at('reason').fill('主管已核对两期读数和人工复核事项')
  const released = await act('publish', '/publish')
  assert.equal(released.active_version, 1)
  assert.equal(released.versions[0].trial_id, run.id)
  await at('tab-history').click()
  assert.equal(await at('history-version').inputValue(), '1')
  await at('run-' + run.id).click()
  await screenshot('history')
  await at('tab-maintenance').click()
  const unit = {retail: '元', subscription: '人', support: '分'}[scene]
  await at('revision-prompt').fill('仅把人工检查活动记录的触发条件改为下降 5 ' + unit + '时，保留其他步骤和名称。')
  const revision = await act('revise', '/plans/assist')
  const next = revision.proposal.nodes.find(n => n.id === step.id)
  assert.equal(next.threshold, 5)
  assert.deepEqual(revision.audit.changes.updated, [step.id])
  await at('impact-summary').waitFor()
  assert((await at('impact-summary').innerText()).includes('触发门槛'))
  assert.deepEqual((await (await page.request.get(base + '/api/monitoring/plans/' + saved.id)).json()).draft, edited.draft)
  await screenshot('impact')
  await at('accept-revision').click()
  const revised = await act('save', '/plans/' + saved.id, 'PUT')
  assert.equal(revised.active_version, 1)
  assert.equal(revised.draft.nodes.find(n => n.id === step.id).threshold, 5)
  assert.deepEqual(revised.versions[0].draft, edited.draft)
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'result.json'), JSON.stringify({...log, steps: edited.draft.nodes.length}))
} catch (e) {
  console.error((await page.locator('body').innerText()).slice(-1000))
  await screenshot('failure')
  throw e
} finally {
  await browser.close()
}

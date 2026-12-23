import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, scene, name] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_DIRECTORY_LOGIN
delete process.env.AGENTLAB_DIRECTORY_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const errors = []
const restricted = []
const owner = {retail: '财务核对组', support: '客服组', subscriptions: '会员组'}[scene]
const identity = scene === 'retail' ? '独立指标' : '建模发布的指标'
const button = (scope, name) => scope.getByRole('button', {name, exact: true})
const directory = page => page.locator('[data-definition-directory]')
const picture = (page, file) => page.screenshot({path: join(out, file + '.png')})
async function signIn(username) {
  const page = await browser.newPage({serviceWorkers: 'block'})
  page.on('pageerror', e => errors.push(e.message))
  page.setDefaultTimeout(10000)
  await page.route('**/*', r => r.request().url().startsWith(url + '/') ? r.continue() : r.abort())
  if (username === 'reader') page.on('request', r => {
    const path = new URL(r.url()).pathname
    if (/^\/api\/(?:semantic-metrics|ontology|ledger\/calibers|workflows)\b/.test(path)) restricted.push(path)
  })
  await page.goto(url + '/metrics')
  await page.locator('#login-username').fill(username)
  await page.locator('#login-password').fill(password)
  await button(page, '登录').click()
  await directory(page).getByRole('searchbox').waitFor()
  return page
}
try {
  const reader = await signIn('reader')
  const view = directory(reader)
  await view.getByRole('searchbox').fill('月度核对')
  const local = view.getByRole('button').filter({hasText: identity})
  const monthly = view.getByRole('button').filter({hasText: '工作流已发布口径'})
  assert.match(await monthly.innerText(), /普通发布/)
  assert.equal(await view.locator('[aria-pressed]').count(), 2)
  assert.doesNotMatch(await view.innerText(), /指标管理|内部草案|eligible|biz_day|visitor|SELECT|COUNT\(/i)
  await picture(reader, 'directory')
  await local.click()
  await monthly.click()
  await button(view, '对比两项').click()
  const comparison = view.getByRole('table', {name: '口径逐项对比'})
  await comparison.waitFor()
  assert.deepEqual(await comparison.getByRole('row').filter({hasText: '哪些记录计入'}).getByRole('cell').allTextContents(),
    ['仅计入目录确认的有效记录', '含撤销记录'])
  await button(view, '返回目录').click()
  await local.click()
  await button(view, '查看说明').click()
  const actions = view.locator('[data-definition-actions]')
  await actions.waitFor()
  assert.doesNotMatch(await actions.innerText(), /打开原工作流|管理指标卡片|前往建模维护/)
  const previous = reader.url()
  const ref = new URL(previous).searchParams.get('ref')
  assert.match(ref, /^[a-f0-9]{64}$/)
  await reader.setViewportSize({width: 390, height: 844})
  await reader.reload()
  await actions.waitFor()
  assert.ok(await view.evaluate(el => el.scrollWidth <= el.clientWidth + 2))
  await picture(reader, 'assessment')
  await button(view, '维护口径').click()
  await view.getByLabel('业务负责人', {exact: true}).fill(owner)
  await view.getByLabel('修改、退回或撤销原因').fill('明确每月台账核对人')
  await button(view, '预览修改').click()
  await button(view, '确认提交建议').click()
  await view.locator('[data-proposal]').waitFor()

  const builder = await signIn('maintainer')
  await builder.goto(url + '/metrics?pending=1')
  const review = directory(builder)
  await button(review, '查看详情').click()
  assert.equal(new URL(builder.url()).searchParams.get('ref'), ref)
  await button(review, '维护口径').click()
  await button(review, '审核建议').click()
  await review.locator('[data-review]').waitFor()
  await picture(builder, 'review')
  await button(review, '确认发布').click()
  await review.getByText('已发布新修订', {exact: true}).waitFor()
  await button(review, '返回说明').click()
  await review.getByRole('table').getByText(owner, {exact: true}).waitFor()
  const current = builder.url()
  const currentRef = new URL(current).searchParams.get('ref')
  assert.notEqual(currentRef, ref)
  if (scene === 'retail') {
    await review.getByRole('link', {name: '管理指标卡片'}).click()
    await builder.locator('[data-semantic-metric]').waitFor()
    assert.equal(await builder.locator('[data-semantic-metric]').count(), 1)
    assert.ok((await builder.locator('[data-semantic-metric]').innerText()).includes(name))
    await picture(builder, 'source')
    const wrong = new URL(builder.url())
    wrong.searchParams.set('version', '99')
    await builder.goto(wrong.href)
    await builder.getByText(/无法核对所选指标/).waitFor()
    assert.equal(await builder.locator('[data-semantic-metric]').count(), 0)
  } else {
    const link = await review.getByRole('link', {name: '前往建模维护'}).getAttribute('href')
    const target = new URL(link, url)
    assert.equal(target.pathname, '/modeling')
    assert.equal(target.searchParams.get('metric'), 'eligible_total')
    assert.equal(target.searchParams.get('version'), '1')
    await picture(builder, 'source')
  }
  await reader.goto(previous)
  await view.getByRole('alert').waitFor()
  assert.equal(await actions.count(), 0)
  await reader.goto(current)
  await view.getByRole('table').getByText(owner, {exact: true}).waitFor()
  await view.getByRole('button', {name: /用这份口径提问/}).click()
  const chosen = reader.locator('[data-chosen-definition]')
  await chosen.waitFor()
  assert.ok((await chosen.innerText()).includes(identity))
  assert.equal(await reader.getByRole('textbox', {name: '向数据提问'}).inputValue(), name)
  assert.deepEqual(restricted, [])
  await reader.goto(current)
  const watch = actions.getByRole('link', {name: '新建监控'})
  assert.equal(new URL(await watch.getAttribute('href'), url).searchParams.get('definition'), currentRef)
  await watch.click()
  const dialog = reader.getByRole('dialog')
  await dialog.getByText(/已从口径目录选择/).waitFor()
  assert.ok((await dialog.innerText()).includes(name))
  await picture(reader, 'watch')
  const metric = dialog.getByLabel('监控指标')
  assert(await metric.isDisabled())
  const selected = await metric.inputValue()
  assert.equal(selected, 'eligible_total')
  await button(dialog, '自然语言起草').click()
  assert.equal(await dialog.getByRole('button', {name: /快速模板/}).count(), 1)
  const message = '每天上午九点检查，连续两期比上周同日下降 10% 时提醒。'
  await dialog.getByLabel('业务监控需求').fill(message)
  const model = process.env.AGENTLAB_WATCH_LIVE_MODEL
  const parsing = reader.waitForResponse(r => r.url().endsWith('/watches/parse-nl'), model ? {timeout: 36000} : {})
  await button(dialog, 'AI 生成结构化草稿').click()
  const response = await parsing
  assert(response.ok())
  assert.deepEqual(response.request().postDataJSON(), {
    prompt: message, preferred_metric_key: selected, definition_ref: currentRef,
  })
  const draft = await response.json()
  assert.equal(draft.metric_key, selected)
  if (model) {
    assert.equal(draft.model_meta.provider_kind, 'real')
    assert.equal(draft.model_meta.model_name, model)
    assert.equal(draft.model_meta.is_real_llm, true)
    assert.equal(draft.parser_source, 'llm_assisted')
  }
  assert.equal(await metric.inputValue(), selected)
  assert(await metric.isDisabled())
  assert.equal(await dialog.getByLabel('调度 Cron').inputValue(), '0 9 * * *')
  assert.equal(await dialog.getByLabel('连续期数', {exact: true}).inputValue(), '2')
  await button(dialog, '设为全量范围').click()
  assert(await button(dialog, '仅存草稿').isDisabled())
  const checking = reader.waitForResponse(r => r.url().endsWith('/watches/preview-draft'))
  await dialog.getByTestId('preview-watch-draft-btn').click()
  const preview = await checking
  assert.equal(preview.request().postDataJSON().config.definition_ref, currentRef)
  assert.equal((await preview.json()).valid, true)
  for (const box of await dialog.getByTestId('watch-confirm').getByRole('checkbox').all()) await box.check()
  assert(await button(dialog, '仅存草稿').isEnabled())
  await picture(reader, 'watch-draft')
  assert.deepEqual(errors, [])
  writeFileSync(join(out, 'result.json'), JSON.stringify({
    scene, name, identity, owner, compared: true, staleRejected: true, chatSelected: true, watchSelected: true,
    watch: {parser: draft.parser_source, model: draft.model_meta.model_name, sameDefinition: true},
  }))
} finally {
  await browser.close()
}

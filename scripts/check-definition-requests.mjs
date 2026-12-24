import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chromium } from '../frontend/node_modules/playwright-core/index.mjs'
import { resolveChrome } from './lib/env.mjs'

const [port, out, industry, name] = process.argv.slice(2)
assert.match(port, /^\d+$/)
const url = 'http://127.0.0.1:' + port
const password = process.env.AGENTLAB_REQUEST_LOGIN
delete process.env.AGENTLAB_REQUEST_LOGIN
const browser = await chromium.launch({executablePath: process.env.CHROME_BIN || resolveChrome(), headless: true})
const errors = []
const restricted = []
const button = (scope, name) => scope.getByRole('button', {name, exact: true})
const link = (scope, name) => scope.getByRole('link', {name, exact: true})
const state = (page, value) => page.locator('[data-request-status="' + value + '"]')
const picture = (page, file) => page.screenshot({path: join(out, file + '.png')})
const proposal = {retail: '收款核对规则已更新', support: '结单归属需重新确认', subscriptions: '会员核对改用新规则'}[industry]
async function login(username) {
  const page = await browser.newPage({serviceWorkers: 'block'})
  page.setDefaultTimeout(9500)
  page.on('pageerror', e => errors.push(e.message))
  await page.route('**/*', route => route.request().url().startsWith(url + '/') ? route.continue() : route.abort())
  if (username !== 'maintainer') page.on('request', r => {
    const path = new URL(r.url()).pathname
    if (/^\/api\/(?:semantic-metrics|ontology|ledger\/calibers|workflows)\b/.test(path)) restricted.push(path)
  })
  await page.goto(url + '/metrics')
  await page.locator('#login-username').fill(username)
  await page.locator('#login-password').fill(password)
  await button(page, '登录').click()
  await page.locator('[data-definition-directory]').getByRole('searchbox').waitFor()
  return page
}
async function choose(page) {
  await page.goto(url + '/metrics')
  await page.getByRole('button').filter({hasText: '独立指标'}).click()
  await button(page, '查看说明').click()
  await page.locator('[data-definition-actions]').waitFor()
  return page.url()
}
async function send(page, original, deletion = false) {
  await page.goto(original)
  await link(page, '申请停用或删除').click()
  const view = page.locator('[data-new-request]')
  assert.ok(await view.getByRole('radio', {name: /申请停用/}).isChecked())
  if (deletion) await view.getByRole('radio', {name: '申请删除'}).check()
  await view.getByLabel('申请原因').fill(proposal)
  await button(view, '预览申请').click()
  const preview = view.locator('[data-request-preview]')
  await preview.waitFor()
  assert.match(await preview.locator('[data-change-policy]').innerText(), /核对关联使用方/)
  assert.match(await preview.innerText(), deletion ? /无法从申请恢复/ : /提出恢复/)
  if (!deletion) await picture(page, 'request')
  await button(view, '确认提交申请').click()
  await state(page, 'submit').waitFor()
  assert.equal(await button(page, '核对并通过申请').count(), 0)
  return page.url()
}
async function openQueue(page, route, original) {
  await page.goto(url + route)
  const queue = page.getByRole('region', {name: '指标变更申请'})
  await queue.getByRole('link').filter({hasText: name}).click()
  await page.waitForURL(original)
}
async function execute(reviewer, builder, reader, ticket, operation) {
  await openQueue(reviewer, '/work', ticket)
  await button(reviewer, '核对并通过申请').click()
  await reviewer.locator('[data-request-preview]').waitFor()
  if (operation === '停用') await picture(reviewer, 'review')
  await button(reviewer, '确认通过申请').click()
  await state(reviewer, 'approve').waitFor()
  assert.equal(await link(reviewer, '前往指标管理确认执行').count(), 0)
  await openQueue(builder, '/manage', ticket)
  await link(builder, '前往指标管理确认执行').click()
  await button(builder, '核对并执行' + operation).click()
  await builder.locator('[data-request-preview]').waitFor()
  assert.equal(new URL(builder.url()).pathname, '/ledger/calibers')
  if (operation === '停用') await picture(builder, 'execution')
  // Approval and execution preview must not affect what the applicant can use.
  await reader.goto(url + '/metrics')
  await reader.getByRole('button').filter({hasText: '工作流已发布口径'}).waitFor()
  assert.equal(await reader.getByRole('button').filter({hasText: '独立指标'}).count(), operation === '恢复' ? 0 : 1)
  await button(builder, '确认执行' + operation).click()
  await state(builder, 'execute').waitFor()
  await reader.goto(ticket)
  await state(reader, 'execute').waitFor()
  assert.doesNotMatch(await state(reader, 'execute').innerText(), /eligible_total|SELECT|COUNT\(|facts|biz_day/i)
}
try {
  const reader = await login('reader')
  const reviewer = await login('reviewer')
  const builder = await login('maintainer')
  const original = await choose(reader)
  let ticket = await send(reader, original)
  if (industry === 'retail') {
    await button(reader, '撤回申请').click()
    await button(reader, '确认撤回申请').click()
    await state(reader, 'withdraw').waitFor()
    ticket = await send(reader, original)
  } else if (industry === 'support') {
    await openQueue(reviewer, '/work', ticket)
    await reviewer.getByLabel('驳回原因').fill('月底仍要复查')
    await button(reviewer, '驳回申请').click()
    await button(reviewer, '确认驳回申请').click()
    await state(reviewer, 'reject').waitFor()
    await reader.reload()
    assert.match(await state(reader, 'reject').innerText(), /月底仍要复查/)
    ticket = await send(reader, original)
  }
  await execute(reviewer, builder, reader, ticket, '停用')
  await reader.goto(original)
  await reader.locator('[data-definition-directory]').getByRole('alert').waitFor()
  await link(reader, '申请记录').click()
  const recover = reader.getByRole('link').filter({hasText: '可申请恢复'})
  await recover.waitFor()
  const reason = '申请恢复原指标，新规则延期'
  await reader.goto(url + '/chat')
  const input = reader.getByRole('textbox', {name:'向数据提问'})
  await input.fill(reason)
  await input.press('Enter')
  await button(reader, '继续核对').click()
  await link(reader, '查看全部申请').waitFor()
  await recover.waitFor()
  assert.equal(await reader.locator('[data-definition-requests] li').count(), 1)
  await recover.click()
  assert.equal(await reader.getByLabel('恢复原因').inputValue(), reason)
  assert.ok(!reader.url().includes(encodeURIComponent(reason)))
  await reader.setViewportSize({width: 390, height: 844})
  await reader.getByLabel('恢复原因').fill('新规则延期，需使用原口径')
  assert.ok(await state(reader, 'execute').evaluate(el => el.scrollWidth <= el.clientWidth + 2))
  await picture(reader, 'recovery')
  await button(reader, '申请恢复').click()
  await button(reader, '确认提交申请').click()
  await state(reader, 'submit').waitFor()
  assert.equal(new URL(await link(reader, '原停用申请').getAttribute('href'), url).href, ticket)
  await execute(reviewer, builder, reader, reader.url(), '恢复')
  const current = await choose(reader)
  assert.notEqual(current, original)
  if (industry === 'retail') {
    await reader.goto(url + '/metrics')
    await reader.getByRole('button').filter({hasText: '工作流已发布口径'}).click()
    await button(reader, '查看说明').click()
    await link(reader, '申请停用或删除').waitFor()
    const linked = await send(reader, reader.url(), true)
    assert.equal(await link(reader, '查看口径及原发布入口').count(), 0)
    await openQueue(reviewer, '/work', linked)
    await button(reviewer, '核对并通过申请').click()
    await button(reviewer, '确认通过申请').click()
    await state(reviewer, 'approve').waitFor()
    await openQueue(builder, '/manage', linked)
    assert.match(await state(builder, 'approve').innerText(), /不能单独删除或停用/)
    assert.equal(await link(builder, '前往指标管理确认执行').count(), 0)
    await link(builder, '查看口径及原发布入口').click()
    await link(builder, '打开原工作流').waitFor()
  }
  if (industry === 'subscriptions') {
    await execute(reviewer, builder, reader, await send(reader, current, true), '删除')
    assert.equal(await button(reader, '申请恢复').count(), 0)
  }
  assert.deepEqual(errors, [])
  assert.deepEqual(restricted, [])
  writeFileSync(join(out, 'result.json'), JSON.stringify({
    industry, name, restored: true, changedOnlyAfterConfirmation: true, duplicateNameSeparated: true,
    withdrawn: industry === 'retail', rejected: industry === 'support', deleted: industry === 'subscriptions',
  }))
} finally {
  await browser.close()
}

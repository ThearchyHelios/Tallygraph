import assert from 'node:assert/strict'
import {join} from 'node:path'

export async function checkWatchInspector({browser, page, base, out, password, title, rows, errors}) {
  const watches = base + '/api/monitoring/watches/'
  const name = id => title + '提醒 ' + id
  const row = id => rows.filter({hasText: name(id)})
  const heading = id => page.getByRole('heading', {name: name(id), exact: true})
  const button = name => page.getByRole('button', {name, exact: true})
  const choose = id => row(id).getByText(title, {exact: true}).click()
  const failure = route => route.fulfill({status: 503, json: {detail: '临时故障'}})

  // The selected row and main content survive a partial failure. Retry only that section.
  const health = watches + 'rule-49/health'
  await page.route(health, failure, {times: 1})
  const unhealthy = page.waitForResponse(health)
  await choose('49')
  assert.equal((await unhealthy).status(), 503)
  await heading('49').waitFor()
  assert.equal(await row('49').getAttribute('aria-pressed'), 'true')
  assert.equal(new URL(page.url()).searchParams.get('watch'), 'rule-49')
  const retry = button('重试加载健康状态')
  await retry.waitFor()
  await button('版本记录 (0)').waitFor()
  await button('历史观察记录 (0)').waitFor()
  await page.screenshot({path: join(out, 'retry-health.png'), animations: 'disabled'})
  const reloaded = []
  const watchRequests = request => {
    if (request.url().startsWith(watches)) reloaded.push(request.url())
  }
  page.on('request', watchRequests)
  await retry.click()
  await page.getByRole('heading', {name: '检查进展'}).waitFor()
  page.off('request', watchRequests)
  assert.deepEqual(reloaded, [health])

  // Auxiliary reads must not block configuration, and a late suggestion cannot replace a manual date.
  let release
  const held = new Promise(resolve => { release = resolve })
  const context = watches + 'rule-50/context'
  await page.route(context, async route => {
    const response = await route.fetch()
    await held
    await route.fulfill({response})
  }, {times: 1})
  const started = page.waitForRequest(context)
  const finished = page.waitForResponse(context)
  await page.route(watches + 'rule-50/versions', failure, {times: 1})
  await page.route(watches + 'rule-50/observations?limit=40', failure, {times: 1})
  try {
    await choose('50')
    await started
    await heading('50').waitFor()
    await page.getByText('正在加载建议检查周期…').waitFor()
    const input = page.getByLabel('手动检查周期', {exact: true})
    await input.fill('2026-12-03')
    await button('版本记录 (读取失败)').click()
    assert.equal(await page.getByText('尚未保存过配置版本').count(), 0)
    await button('重试加载版本记录').click()
    await button('版本记录 (1)').waitFor()
    await button('历史观察记录 (读取失败)').click()
    assert.equal(await page.getByText('尚无检查观察记录').count(), 0)
    await button('重试加载历史观察记录').click()
    await page.getByText('尚无检查观察记录').waitFor()
    await page.screenshot({path: join(out, 'pending-period.png'), animations: 'disabled'})
    release()
    assert.ok((await finished).ok())
    await page.getByText('正在加载建议检查周期…').waitFor({state: 'detached'})
    assert.equal(await input.inputValue(), '2026-12-03')
  } finally {
    release()
  }

  // Browser history and reload follow the chosen watch, including the first selection.
  await page.goBack()
  await heading('49').waitFor()
  await page.goBack()
  await heading('53').waitFor()
  await page.goForward()
  await heading('49').waitFor()
  await page.route(base + '/api/monitoring/watches', failure, {times: 1})
  await page.reload()
  await heading('49').waitFor()
  await button('重新加载清单').click()
  await row('49').waitFor()
  assert.equal(await row('49').getAttribute('aria-pressed'), 'true')
  assert.ok(await heading('49').isVisible())

  // A missing data source or failed health calculation does not revoke access.
  await page.route(context, route => route.fulfill({
    status: 404, json: {detail: '指标已失效', code: 'metric_not_found'}
  }), {times: 1})
  await page.route(watches + 'rule-50/health', route => route.fulfill({
    status: 404, json: {detail: '无法计算健康状态', code: 'watch_not_found'}
  }), {times: 1})
  await choose('50')
  await heading('50').waitFor()
  await button('重试加载建议检查周期').waitFor()
  await button('重试加载健康状态').click()
  await page.getByRole('heading', {name: '检查进展'}).waitFor()
  assert.ok(await button('立即检查并归因').isDisabled())
  const suggested = page.waitForResponse(context)
  await button('重试加载建议检查周期').click()
  assert.ok((await suggested).ok())
  await page.getByText('正在加载建议检查周期…').waitFor({state: 'detached'})
  assert.ok(await button('立即检查并归因').isEnabled())

  await page.route(watches + 'rule-48', failure, {times: 1})
  await choose('48')
  await button('重新加载详情').waitFor()
  assert.equal(await row('48').getAttribute('aria-pressed'), 'true')
  assert.equal(await heading('49').count(), 0)
  assert.equal(await button('编辑配置').count(), 0)
  assert.equal(await page.getByText(/请选择左侧监控任务/).count(), 0)
  await button('重新加载详情').click()
  await heading('48').waitFor()
  await page.route(watches + 'rule-47/health', route => route.fulfill({
    json: {watch_id: 'rule-47', healthy: true}
  }), {times: 1})
  await page.route(watches + 'rule-47', failure, {times: 1})
  await choose('47')
  await button('重新加载详情').waitFor()
  await choose('47')
  await heading('47').waitFor()
  await button('重试加载健康状态').waitFor()
  assert.equal(await page.getByText('运行健康', {exact: true}).count(), 0)

  // Revocation in a child request invalidates the detail as a whole.
  await page.route(watches + 'rule-46/health', route => route.fulfill({
    status: 403, json: {detail: '监控权限已变更', code: 'watch_forbidden'}
  }), {times: 1})
  await choose('46')
  await page.getByText(/这条监控已不可用或你没有查看权限/).waitFor()
  assert.equal(await heading('46').count(), 0)
  assert.equal(await button('编辑配置').count(), 0)
  await page.route(watches + 'rule-45', failure, {times: 1})
  await choose('45')
  await page.getByText('暂时无法加载监控详情。').waitFor()
  await choose('53')
  await heading('53').waitFor()
  assert.equal(await button('重新加载详情').count(), 0)

  // Admin starts in the ordinary navigation, opens a legacy draft and a saved watch.
  const admin = await browser.newPage({serviceWorkers: 'block'})
  admin.setDefaultTimeout(10000)
  admin.on('pageerror', e => errors.push(e.message))
  try {
    await admin.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort())
    await admin.goto(base + '/monitoring')
    await admin.locator('#login-username').fill('editor')
    await admin.locator('#login-password').fill(password)
    await admin.getByRole('button', {name: '登录', exact: true}).click()
    await admin.getByRole('navigation', {name: '智能监控子导航'}).getByRole('link', {name: '我的监控'}).click()
    assert.equal(new URL(admin.url()).search, '')
    await admin.getByRole('heading', {name: name('54')}).waitFor()
    await admin.getByRole('button', {name: /提醒 50/}).getByText(title, {exact: true}).click()
    await admin.getByRole('heading', {name: name('50')}).waitFor()
    await admin.getByRole('button', {name: '版本记录 (1)'}).waitFor()
    await admin.getByRole('heading', {name: '检查进展'}).waitFor()
    await admin.getByText('正在加载建议检查周期…').waitFor({state: 'detached'})
    await admin.screenshot({path: join(out, 'admin-selection.png'), animations: 'disabled'})
  } catch (e) {
    await admin.screenshot({path: join(out, 'admin-failure.png')})
    throw e
  } finally {
    await admin.context().close()
  }
}

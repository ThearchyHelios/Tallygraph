import assert from 'node:assert/strict'
import {join} from 'node:path'

export async function checkWatchAccess({browser, base, password, out, page, errors}) {
  const observer = await browser.newPage({serviceWorkers: 'block'})
  observer.on('pageerror', e => errors.push(e.message))
  observer.setDefaultTimeout(10000)
  await observer.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort())
  const blocked = []
  observer.on('request', req => {
    if (req.method() !== 'GET' && req.url().includes('/api/monitoring/')) blocked.push(req.method())
  })
  const button = (scope, name) => scope.getByRole('button', {name, exact: true})
  try {
    await observer.goto(base + '/monitoring')
    await observer.locator('#login-username').fill('observer')
    await observer.locator('#login-password').fill(password)
    await button(observer, '登录').click()
    await observer.getByRole('link', {name: '创建第一条监控'}).click()
    const empty = observer.getByRole('dialog')
    await empty.getByText('暂无可用于监控的指标').waitFor()
    assert.equal(await empty.getByRole('combobox').count(), 0)
    assert.equal(await button(empty, 'AI 生成结构化草稿').count(), 0)
    assert.equal(await button(empty, '仅存草稿').count(), 0)
    assert.equal(await empty.getByRole('link', {name: '查看指标目录'}).count(), 0)
    assert.doesNotMatch(await empty.innerText(), /预计覆盖|设为全量范围|配置校验通过/)
    await observer.screenshot({path: join(out, 'no-metrics.png')})
    await empty.getByRole('link', {name: '提出建模需求'}).click()
    await observer.getByLabel('业务说明', {exact: true}).waitFor()
    assert.deepEqual(blocked, [])
  } catch (e) {
    await observer.screenshot({path: join(out, 'empty-failure.png')})
    throw e
  } finally {
    await observer.context().close()
  }

  // The authorized reader must be able to distinguish an unavailable service from an empty result.
  const fail = route => route.fulfill({status: 503, json: {detail: '服务暂时不可用'}})
  await page.route(base + '/api/monitoring/watches', fail, {times: 1})
  await page.goto(base + '/monitoring/watches')
  const list = page.getByRole('region', {name: '监控清单'})
  await list.getByText(/暂时无法加载监控清单/).waitFor()
  assert.doesNotMatch(await list.innerText(), /暂无监控任务|没有符合条件/)
  await button(list, '重新加载清单').click()
  await list.getByRole('button', {name: /提醒 53/}).waitFor()
  await page.route(base + '/api/monitoring/metrics', fail, {times: 1})
  await page.goto(base + '/monitoring/watches?create=1')
  const dialog = page.getByRole('dialog')
  await dialog.getByText('暂时无法加载监控指标').waitFor()
  assert.doesNotMatch(await dialog.innerText(), /暂无可用于监控的指标|预计覆盖/)
  await page.screenshot({path: join(out, 'retry-metrics.png')})
  await button(dialog, '重新加载指标').click()
  await button(dialog, '结构化表单配置').click()
  const metric = dialog.getByLabel('监控指标')
  assert.equal(await metric.inputValue(), '')
  assert.doesNotMatch(await dialog.innerText(), /预计覆盖|设为全量范围/)
  await page.route(base + '/api/monitoring/metrics/eligible_total/context', fail, {times: 1})
  await metric.selectOption('eligible_total')
  await dialog.getByText(/暂时无法核对业务对象/).waitFor()
  assert.doesNotMatch(await dialog.innerText(), /预计覆盖/)
  await button(dialog, '重新加载业务对象').click()
  await button(dialog, '设为全量范围').waitFor()
  assert.doesNotMatch(await dialog.innerText(), /预计覆盖/)
  await button(dialog, '设为全量范围').click()
  await dialog.getByText(/预计覆盖/).waitFor()
  assert.deepEqual(errors, [])
}

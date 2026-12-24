import assert from 'node:assert/strict'
import test from 'node:test'
import { buildHierarchy, fromCatalog, fromDefinition, treeRows } from '../frontend/src/pages/ledger/metricHierarchy.ts'

const factor = ref => ({kind: 'factor', ref})
const driver = ref => ({kind: 'upstream_driver', ref, lag_periods: 1})
const item = (ref, ...relations) => ({ref, name: ref, group: 'source', source: '来源', relations})
const rows = (tree, visible = tree.byRef.keys(), collapsed = []) =>
  treeRows(tree.roots, new Set(visible), new Set(collapsed)).map(r => r.node)

test('共享项在每条直接引用下均可找到，折叠和搜索不改变原指标', () => {
  const tree = buildHierarchy([item('A',factor('C')),item('B',factor('C')),item('C',driver('A')),item('D')])
  const hits = rows(tree,['C'])
  assert.deepEqual(hits.map(n => n.label), ['A','C','B','C'])
  assert.equal(hits[1].item, hits[3].item)
  assert.deepEqual(rows(tree,['C'],['A']).map(n => n.label), ['A','B','C'])
  assert.equal(tree.parents.get('C').length,2)
  assert.deepEqual([...tree.shared], ['C'])
  assert.equal(rows(tree).filter(n => n.item?.ref === 'D').length,1)
  assert.equal(rows(tree).filter(n => n.via?.kind === 'upstream_driver').length,1)
})

test('无根的旧循环、断开的引用和重复关系不会让指标消失或反复展开', () => {
  const tree = buildHierarchy([item('A',factor('B'),factor('B'),factor('A')),item('B',factor('A')),item('C',driver('missing'))])
  const visible = rows(tree).filter(n => n.item)
  assert.equal(visible.length,4)
  assert.equal(visible.filter(n => n.reference).length,1)
  assert.deepEqual(visible.filter(n => !n.reference).map(n=>n.item.ref).sort(), ['A','B','C'])
})

test('同名的口径卡来源分别成组，不能用业务名称猜出一条关系', () => {
  const input = ['one','two'].map(ref => fromDefinition({ref, name:'实收', caption:'同名', kind:'published', group_ref:ref}))
  const tree = buildHierarchy(input)
  assert.equal(tree.sources.length,2)
  assert.equal(tree.roots.length,0)
  assert.equal(tree.parents.size,0)
})

test('层级由已生效的关系构成，停用项可管理，候选、驳回、未授权目标不当成子项', () => {
  const metric = (id, status='enabled') => ({id, key:id, name:id, status})
  const sources = [
    {...metric('A'),links:['confirmed','verified','proposed','rejected','confirmed','confirmed'].map((status,i) =>
      ({status, kind:'factor',target_metric_key:String.fromCharCode(66+i)}))},
    ...['B','C','D','E'].map(id => metric(id)), metric('F','disabled'),
  ]
  const tree = buildHierarchy(fromCatalog(sources,[]))
  assert.deepEqual(tree.children.get('A').map(link => link.ref),['B','C'])
  assert.equal(tree.byRef.size,6)
})

test('长链中大量交叉引用的展开数受节点与边数限制', () => {
  const count = 6000
  const chain = Array.from({length: count}, (_,i)=>item(String(i),factor(String(i+1)),factor(String(i+2))))
  const visible = rows(buildHierarchy(chain))
  assert.equal(visible.length,2*count-2)
  assert.equal(visible.filter(n=>!n.reference).length,count)
})

test('一个指标同属多个角色只按直接引用它的不同父指标判断共享', () => {
  const both = item('A', {...factor('C'),role:'numerator'}, {...factor('C'),role:'denominator'})
  assert.equal(buildHierarchy([both, item('C')]).shared.size, 0)
  const wide = Array.from({length: 6000}, (_, i) => item(String(i), factor('C')))
  const tree = buildHierarchy([both, item('C'), ...wide])
  assert.deepEqual([...tree.shared], ['C'])
  assert.equal(tree.parents.get('C').length, 6002)
})

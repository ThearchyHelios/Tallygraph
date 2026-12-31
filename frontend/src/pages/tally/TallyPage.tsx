import { Fragment, useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { ArrowDownRight, ArrowRight, ArrowUpRight, Bell, BookCheck, ChartNoAxesCombined, Factory,
  FileSearch, GitBranch, History as HistoryIcon, Inbox as Mail, Layers, LoaderCircle, MessageSquareText,
  Network, RefreshCw, ScanSearch, ShieldCheck, SlidersHorizontal, Split } from 'lucide-react'
import { PageHeader } from '../../components/ui'
import type { TallyInvestigationRecordV4 } from '@agentlab/sdk'
import { actionKey, investigationEdition, send, useJob, useRemote, type Catalog, type Plan, type Release, type Result } from './api'
import { InvestigationV4, InvestigationDeskV4 } from './InvestigationV4'
import { ErrorLine } from './common'
import { QueryForm, exampleQuery } from './QueryForm'
import { ResultView } from './ResultView'
import { CompositeDiscovery } from './CompositeDiscovery'
import { PlatformCutover } from './PlatformCutover'
import { History } from './History'
import { Modeling } from './Modeling'
import { Inbox } from './Report'
import { Watches } from './Watch'
import { Ask, SemanticQuestion } from './Ask'
import { available } from './AskReview'
import { InquiryDesk } from './Inquiry'
import { StatusPill } from './ui/primitives'
import './tally.css'

// Illustrative values for the synthetic 1050 fixture only. Import always plans and executes on the server.
function FactoryPreview() {
  const [share, setShare] = useState(false)
  const rows = share ? [['甲线', 75, 25], ['乙线', 25, 75]] as const
    : [['甲线', 72, 74], ['乙线', 48, 50], ['全厂', 66, 56]] as const
  return <div className="tg-factory-preview">
    <div className="tg-segmented" role="group" aria-label="示例预览指标">
      <button type="button" aria-pressed={!share} onClick={() => setShare(false)}>产能利用率</button>
      <button type="button" aria-pressed={share} onClick={() => setShare(true)}>产能占比</button>
    </div>
    <table>
      <caption className="sr-only">1050 工厂合成示例 · {share ? '产能占比' : '产能利用率'}</caption>
      <thead><tr><th scope="col">范围</th><th scope="col">12 月 15 日</th><th scope="col">12 月 22 日</th></tr></thead>
      <tbody>{rows.map(([name, before, after]) => <tr key={name}>
        <th scope="row">{name}</th><td>{before}%</td>
        <td className={after > before ? 'tg-positive' : 'tg-negative'}>
          {after > before ? <ArrowUpRight size={15} aria-hidden /> : <ArrowDownRight size={15} aria-hidden />}
          {after}%
        </td>
      </tr>)}</tbody>
    </table>
    {share && <p>乙线的产能占比提高，拉低了全厂的加权平均值。</p>}
  </div>
}

function Welcome({ catalog, onDone }: { catalog: Catalog; onDone: (value: Result) => void }) {
  const job = useJob()
  const example = () => job.run(async () => {
    const r = await send<Release>('/examples/factory')
    const request = exampleQuery(r)
    const plan = await send<Plan>('/plan', request)
    onDone(await send<Result>('/execute', { request, plan_id: plan.plan_id, key: actionKey() }))
  })
  return <section className="tg-hero tg-panel tg-welcome">
    <div className="tg-stack tg-intro">
      <div className="tg-line tg-kicker"><ChartNoAxesCombined size={18} aria-hidden />TallyGraph 2.0</div>
      <h2>看清指标变化的来源</h2>
      <p>同一指标，哪一部分变了？对照两期数据，分清组内表现和业务结构各自的影响。</p>
      <ul className="tg-pillars">
        <li><BookCheck size={17} aria-hidden /><div><strong>确定性口径</strong>按已批准的公式和业务日界取数。</div></li>
        <li><Split size={17} aria-hidden /><div><strong>精确归因反抵消</strong>找出总量变化里相互抵消的增减项。</div></li>
        <li><ShieldCheck size={17} aria-hidden /><div><strong>零业务库离线复核</strong>用封存原件复算，无需重连业务库。</div></li>
      </ul>
      {catalog.builder ? <div><Link className="btn btn-primary" to="/tally/models"><GitBranch size={15} aria-hidden /> 从已有数据建模</Link></div>
        : <p className="tg-note">当前没有获准访问的发布，请联系口径负责人开通使用权限。</p>}
    </div>
    {catalog.admin && <article className="tg-sample tg-stack">
      <strong className="tg-line"><Factory size={17} aria-hidden />1050 工厂 · 辛普森悖论交互示例</strong>
      <h3>两条产线的效率都提高了，为什么全厂效率反而下降？</h3>
      <FactoryPreview />
      <p>导入只读合成数据，发布示例口径并分析两期班报。</p>
      <button className="btn" type="button" onClick={example} disabled={job.busy}>
        {job.busy ? '正在建立示例并分析…' : '导入并分析示例'}<ArrowRight size={14} aria-hidden />
      </button>
      <ErrorLine message={job.error} />
    </article>}
  </section>
}

function QueryMode({ asking }: { asking: boolean }) {
  return <div className="tg-segmented tg-query-mode" role="group" aria-label="查询方式">
    <Link to="/tally" aria-current={!asking ? 'page' : undefined} title="直接填写查询条件">
      <SlidersHorizontal size={15} aria-hidden />结构化条件查询
    </Link>
    <Link to="/tally/ask" aria-current={asking ? 'page' : undefined} title="用业务问题匹配口径、日期和维度">
      <MessageSquareText size={15} aria-hidden />自然语言问数
    </Link>
  </div>
}

function isInvestigationV4(record?: Result | TallyInvestigationRecordV4 | null): record is TallyInvestigationRecordV4 {
  return !!record && 'edition' in record && record.edition === investigationEdition
}

export default function TallyPage() {
  const { section, id } = useParams()
  const location = useLocation()
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const [epoch, refresh] = useState(0)
  const scroll = useRef<HTMLDivElement>(null)
  const reload = () => refresh(i => i + 1)
  const { data, error } = useRemote<Catalog>('/catalog', epoch)
  const from = params.get('from')
  const recordId = section === 'records' ? id : !section ? from : undefined
  const record = useRemote<Result | TallyInvestigationRecordV4>(recordId ? '/records/' + encodeURIComponent(recordId) : null, epoch)
  const done = (value: Result | TallyInvestigationRecordV4) => { reload(); navigate('/tally/records/' + value.id) }
  const legacy = isInvestigationV4(record.data) ? undefined : record.data
  const investigation = isInvestigationV4(record.data) ? record.data : undefined
  const groups = [
    { label: '分析', tabs: [
      { to: '', title: '查询与归因', icon: ChartNoAxesCombined },
      { to: 'discovery', title: '计划与多维排查', icon: Network },
      { to: 'investigation-v4', title: '多轮调查', icon: FileSearch },
      ...(data?.releases.some(r => Object.keys(r.inquiry_scopes ?? {}).length) ?
        [{ to: 'investigations', title: '单点调查', icon: ScanSearch }] : []),
    ] },
    { label: '资产与复核', tabs: [
      { to: 'history', title: '历史与复核', icon: HistoryIcon },
      { to: 'watches', title: '监控', icon: Bell },
      { to: 'inbox', title: '报告交付', icon: Mail },
    ] },
    { label: '治理与平台', tabs: [
      ...(data?.builder ? [{ to: 'models', title: '建模与发布', icon: Layers }] : []),
      { to: 'platform', title: '平台切换', icon: GitBranch },
    ] },
  ]
  const active = section === 'records' ? (investigation ? 'investigation-v4' : 'history') : section === 'ask' ? '' : section || ''
  const activeTab = useRef<HTMLAnchorElement>(null)
  useEffect(() => { scroll.current?.scrollTo?.(0, 0) }, [location.pathname])
  useEffect(() => { activeTab.current?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' }) }, [active, data])
  const releases = data?.releases.filter(r => r.uses.includes('explore')) ?? []
  const count = releases.filter(available).length
  const chosen = params.get('release')
  if (chosen) releases.sort((a, b) => Number(b.release_id === chosen) - Number(a.release_id === chosen))
  const seed = from && legacy?.analysis && releases.some(r => r.release_id === legacy.release?.release_id)
    ? legacy.request : undefined
  const loading = (!data && !error) || (recordId && !record.data && !record.error)
  return <div className="tg-root" data-tally="">
    <PageHeader title="语义与归因" subtitle="TallyGraph 2.0" icon={<ChartNoAxesCombined size={15} />}
      actions={<div className="tg-context">
        {data && <span aria-live="polite"><StatusPill tone={count ? 'good' : 'neutral'}>
          {count} 个可用指标
        </StatusPill></span>}
        {!!releases.length && section !== 'ask' && <Link to="/tally/ask" className="tg-link" aria-label="快速问数">
          <MessageSquareText size={14} aria-hidden />问数
        </Link>}
        <button className="btn btn-xs btn-ghost" type="button" onClick={reload} aria-label="刷新">
          <RefreshCw size={13} aria-hidden /><span>刷新</span>
        </button>
      </div>} />
    <nav className="tg-nav" aria-label="语义与归因">
      {groups.map(({ label, tabs }, i) => <Fragment key={label}>
        {i > 0 && <span className="tg-nav-sep" aria-hidden />}
        <div className="tg-nav-group" role="group" aria-label={label}>
          {tabs.map(x => <Link key={x.to} to={x.to ? '/tally/' + x.to : '/tally'}
            ref={active === x.to ? activeTab : undefined} aria-current={active === x.to ? 'page' : undefined}>
            <x.icon size={15} aria-hidden />{x.title}
          </Link>)}
        </div>
      </Fragment>)}
    </nav>
    <div className="tg-scroll" ref={scroll}>
      <div className="tg-body">
        <ErrorLine message={error || record.error} />
        {loading && <div className="tg-loading" role="status"><LoaderCircle size={19} aria-hidden />
          {data ? '正在加载分析记录…' : '正在加载指标目录…'}
        </div>}
        {data && section === 'investigation-v4' && <InvestigationDeskV4 catalog={data} onDone={done} key={epoch} />}
        {data && section === 'records' && investigation && <InvestigationV4 key={investigation.id}
          record={investigation} builder={data.builder} onDone={done} />}
        {data && section === 'records' && legacy && <ResultView key={legacy.id} result={legacy}
          builder={data.builder} onDone={done} onRefresh={reload} askRefresh={epoch} />}
        {data && section === 'discovery' && <CompositeDiscovery releases={releases} key={epoch} />}
        {data && section === 'platform' && <PlatformCutover key={epoch} catalog={data} onRefresh={reload} />}
        {data && section === 'history' && <History onDone={done} refresh={epoch} />}
        {data && section === 'investigations' && <InquiryDesk releases={data.releases} onDone={done} />}
        {data && section === 'inbox' && <Inbox refresh={epoch} reload={reload} />}
        {data && section === 'watches' && <Watches key={id} uid={id} refresh={epoch} reload={reload} />}
        {data?.builder && section === 'models' && <Modeling catalog={data} refresh={epoch} reload={reload} />}
        {data && (section === 'ask' || (!section && (!from || record.data))) && (releases.length > 0 ?
          <div className="tg-stack">
            <QueryMode asking={section === 'ask' || !!seed?.question} />
            {section === 'ask' ? <Ask key={location.key + '/' + epoch} releases={releases} onDone={done} /> :
              seed?.question ? <SemanticQuestion key={JSON.stringify([from, record.data?.fingerprint, epoch])}
                initial={seed.question} initialRelease={seed.release_id} scope={seed.source_ids}
                releases={releases} onDone={done} /> :
              <QueryForm key={from || chosen || releases[0].release_id} releases={releases} seed={seed} onDone={done} />}
          </div>
          : <Welcome catalog={data} onDone={done} />)}
      </div>
    </div>
  </div>
}

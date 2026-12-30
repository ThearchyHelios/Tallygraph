import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { ArrowRight, Bell, Network, ChartNoAxesCombined, Factory, FileSearch, GitBranch, History as HistoryIcon, Inbox as Mail, Layers, RefreshCw } from 'lucide-react'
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
import { InquiryDesk } from './Inquiry'
import './tally.css'

function Welcome({ catalog, onDone }: { catalog: Catalog; onDone: (value: Result) => void }) {
  const job = useJob()
  const example = () => job.run(async () => {
    const r = await send<Release>('/examples/factory')
    const request = exampleQuery(r)
    const plan = await send<Plan>('/plan', request)
    onDone(await send<Result>('/execute', { request, plan_id: plan.plan_id, key: actionKey() }))
  })
  return <section className="tg-hero tg-panel">
    <div className="tg-stack">
      <div className="tg-meta">TALLYGRAPH　/　2.0</div>
      <h2>看清指标变化的来源</h2>
      <p>按批准口径对照两期原值，区分组内表现与业务结构的变化，再从真实业务记录调查可能原因。</p>
      {catalog.builder ? <div><Link className="btn btn-primary" to="/tally/models"><GitBranch size={15} aria-hidden /> 从已有数据建模</Link></div>
        : <p className="tg-note">当前没有获准访问的发布，请联系口径负责人开通使用权限。</p>}
    </div>
    {catalog.admin && <div className="tg-sample tg-stack">
      <strong><Factory size={16} aria-hidden /> 1050 工厂 · 合成示例</strong>
      <h3>两条产线都表现得更好，全厂效率为什么下降了？</h3>
      <p>导入 4 份只读示例表，批准示例口径，分析 12 月 15 日与 22 日的生产数据。</p>
      <div><button className="btn btn-ghost" type="button" onClick={example} disabled={job.busy}>
        {job.busy ? '正在建立示例并分析…' : '导入并分析示例'}<ArrowRight size={14} aria-hidden />
      </button></div>
      <ErrorLine message={job.error} />
    </div>}
  </section>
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
  const tabs = [
    { to: '', title: '查询与归因', icon: ChartNoAxesCombined },
    { to: 'discovery', title: '计划与多维排查', icon: Network },
    { to: 'investigation-v4', title: '多轮调查', icon: FileSearch },
    { to: 'history', title: '历史与复核', icon: HistoryIcon },
    ...(data?.releases.some(r => Object.keys(r.inquiry_scopes ?? {}).length) ?
      [{ to: 'investigations', title: '单点调查', icon: FileSearch }] : []),
    { to: 'watches', title: '监控', icon: Bell },
    { to: 'inbox', title: '报告交付', icon: Mail },
    ...(data?.builder ? [{ to: 'models', title: '建模与发布', icon: Layers }] : []),
    { to: 'platform', title: '平台切换', icon: GitBranch },
  ]
  const active = section === 'records' ? (investigation ? 'investigation-v4' : 'history') : section === 'ask' ? '' : section || ''
  useEffect(() => { scroll.current?.scrollTo(0, 0) }, [location.pathname])
  const releases = data?.releases.filter(r => r.uses.includes('explore')) ?? []
  const chosen = params.get('release')
  if (chosen) releases.sort((a, b) => Number(b.release_id === chosen) - Number(a.release_id === chosen))
  const seed = from && legacy?.analysis && releases.some(r => r.release_id === legacy.release?.release_id)
    ? legacy.request : undefined
  return <div className="tg-root" data-tally="">
    <PageHeader title="语义与归因" subtitle="TallyGraph 2.0" icon={<ChartNoAxesCombined size={15} />}
      actions={<button className="btn btn-xs btn-ghost" type="button" onClick={reload}><RefreshCw size={13} aria-hidden />刷新</button>} />
    <nav className="tg-nav" aria-label="语义与归因">
      {tabs.map(x => <Link key={x.to} to={x.to ? '/tally/' + x.to : '/tally'} aria-current={active === x.to ? 'page' : undefined}>
        <x.icon size={15} aria-hidden />{x.title}
      </Link>)}
    </nav>
    <div className="tg-scroll" ref={scroll}>
      <div className="tg-body">
        <ErrorLine message={error || record.error} />
        {!data && !error && <p role="status">正在加载指标目录…</p>}
        {data && section === 'investigation-v4' && <InvestigationDeskV4 catalog={data} onDone={done} key={epoch} />}
        {data && section === 'records' && investigation && <InvestigationV4 key={investigation.id}
          record={investigation} builder={data.builder} onDone={done} />}
        {data && section === 'records' && legacy && <ResultView key={legacy.id} result={legacy}
          builder={data.builder} onDone={done} onRefresh={reload} askRefresh={epoch} />}
        {data && section === 'discovery' && <CompositeDiscovery releases={releases} key={epoch} />}
        {data && section === 'platform' && <PlatformCutover key={epoch} catalog={data} onRefresh={reload} />}
        {data && section === 'history' && <History onDone={done} refresh={epoch} />}
        {data && section === 'investigations' && <InquiryDesk releases={data.releases} onDone={done} />}
        {data && section === 'ask' && (releases.length ?
          <Ask key={location.key + '/' + epoch} releases={releases} onDone={done} /> : <Welcome catalog={data} onDone={done} />)}
        {data && section === 'inbox' && <Inbox refresh={epoch} reload={reload} />}
        {data && section === 'watches' && <Watches key={id} uid={id} refresh={epoch} reload={reload} />}
        {data?.builder && section === 'models' && <Modeling catalog={data} refresh={epoch} reload={reload} />}
        {data && !section && (!from || record.data) && (releases.length > 0 ?
          seed?.question ? <SemanticQuestion key={JSON.stringify([from, record.data?.fingerprint, epoch])}
            initial={seed.question} initialRelease={seed.release_id} scope={seed.source_ids}
            releases={releases} onDone={done} /> :
          <div className="tg-stack">
            <Link to="/tally/ask" className="tg-link">用业务问题匹配口径、日期和维度 <ArrowRight size={14} aria-hidden /></Link>
            <QueryForm key={from || chosen || releases[0].release_id} releases={releases} seed={seed} onDone={done} />
          </div>
          : <Welcome catalog={data} onDone={done} />)}
      </div>
    </div>
  </div>
}

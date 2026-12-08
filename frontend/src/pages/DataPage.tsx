import { Database } from 'lucide-react'
import { PageHeader, TabPanel, Tabs, useTabRoute } from '../components/ui'
import { useDatasources } from '../store/catalog'
import { CanonicalEntitiesView } from './catalog/CanonicalEntitiesView'
import { DataSourcesTab } from './DataSourcesTab'
import type { DataView } from './DataSourcesTab'

/**
 * 「数据」：接进来的库、上传的表格，以及跨源统一业务本体（标准实体 · 对象拓扑 · 离散事件流）。
 *
 * 地址：/data/databases、/data/tables、/data/ontology；/data 落到数据库。
 */
type DataTabKey = DataView | 'ontology'

const TABS: { key: DataTabKey; label: string }[] = [
  { key: 'databases', label: '数据库' },
  { key: 'tables', label: '表格' },
  { key: 'ontology', label: '业务本体' },
]

export function DataPage() {
  const [tab, setTab] = useTabRoute(TABS.map((t) => t.key), 'databases')
  const { list: sources } = useDatasources()
  const isOntology = tab === 'ontology'

  return (
    <div className="flex h-full flex-col">
      <PageHeader
        icon={<Database size={13} />}
        title="数据"
        subtitle="管理已接入数据库、上传表格与跨源业务本体（标准实体、对象关系拓扑、异常事件流绑定）"
      />
      <Tabs tabs={TABS} active={tab} onChange={setTab} label="数据" idPrefix="data" />
      <TabPanel
        idPrefix="data"
        tabKey={tab}
        className={isOntology ? 'flex min-h-0 flex-1 flex-col overflow-hidden' : 'min-h-0 flex-1 overflow-y-auto'}
      >
        {isOntology ? (
          <CanonicalEntitiesView sources={sources} />
        ) : (
          <div className="mx-auto max-w-4xl p-4">
            {/* 数据库与表格两个标签共用同一个实例：切标签不重拉、不卸载卡片 */}
            <DataSourcesTab view={tab as DataView} />
          </div>
        )}
      </TabPanel>
    </div>
  )
}

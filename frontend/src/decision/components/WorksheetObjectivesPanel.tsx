/**
 * 工作表优化目标与硬约束面板（供 WorksheetView 使用）。
 */
import { ArrowDown, ArrowUp, Target } from 'lucide-react'
import type { RankingMode, WorksheetObjective } from '../../api/decisions'

export function WorksheetObjectivesPanel({
  objectives,
  hardConstraints,
  objWeights,
  objDirections,
  rankingMode,
  onRankingModeChange,
  onWeightChange,
  onDirectionToggle,
}: {
  objectives: WorksheetObjective[]
  hardConstraints: string[]
  objWeights: Record<string, number>
  objDirections: Record<string, 'maximize' | 'minimize'>
  rankingMode: RankingMode
  onRankingModeChange: (mode: RankingMode) => void
  onWeightChange: (key: string, weight: number) => void
  onDirectionToggle: (key: string) => void
}) {
  const isMultiObjective = objectives.length >= 2
  const totalWeight = objectives.reduce((acc, o) => acc + Math.max(0, objWeights[o.key] ?? o.weight), 0) || 1

  return (
    <section className="rounded-lg border bg-panel p-3.5 space-y-3" data-worksheet-objectives="">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-xs font-semibold text-fg">
          <Target size={14} className="text-[var(--accent)]" aria-hidden />
          <span>优化目标与硬约束</span>
        </div>
        {isMultiObjective && (
          <div className="flex items-center gap-1 text-2xs" data-ranking-mode-toggle="">
            <span className="text-faint">多目标排序：</span>
            <button
              type="button"
              className={`btn btn-xs ${rankingMode === 'weighted' ? 'btn-primary' : 'btn-ghost'}`}
              onClick={() => onRankingModeChange('weighted')}
              data-ranking-mode="weighted"
            >
              加权综合
            </button>
            <button
              type="button"
              className={`btn btn-xs ${rankingMode === 'lexicographic' ? 'btn-primary' : 'btn-ghost'}`}
              onClick={() => onRankingModeChange('lexicographic')}
              data-ranking-mode="lexicographic"
            >
              主目标优先（打平比次目标）
            </button>
          </div>
        )}
      </div>

      <div className="grid gap-2 sm:grid-cols-2">
        {objectives.map((obj) => {
          const curDir = objDirections[obj.key] ?? obj.direction
          const curWeight = objWeights[obj.key] ?? obj.weight
          const sharePct = Math.round((Math.max(0, curWeight) / totalWeight) * 100)
          return (
            <div
              key={obj.key}
              className="rounded-md border bg-bg p-2.5 text-2xs space-y-1.5"
              data-objective-item={obj.key}
            >
              <div className="flex flex-wrap items-center justify-between gap-1.5">
                <div className="flex items-center gap-1.5">
                  <span className="font-semibold text-fg">{obj.label}</span>
                  {obj.unit && <span className="text-faint">（{obj.unit}）</span>}
                </div>
                <button
                  type="button"
                  className="inline-flex items-center gap-1 rounded border bg-panel px-1.5 py-0.5 font-medium text-fg hover:border-[var(--accent)]"
                  onClick={() => onDirectionToggle(obj.key)}
                  title="点击切换该目标的优化方向"
                  data-obj-direction={obj.key}
                >
                  {curDir === 'maximize' ? (
                    <>
                      <ArrowUp size={10} className="text-[var(--st-done)]" aria-hidden /> 越大越好
                    </>
                  ) : (
                    <>
                      <ArrowDown size={10} className="text-[var(--accent)]" aria-hidden /> 越小越好
                    </>
                  )}
                </button>
              </div>
              {isMultiObjective && (
                <div className="flex items-center gap-2">
                  <span className="text-faint shrink-0">权重</span>
                  <input
                    type="range"
                    min={0.05}
                    max={1}
                    step={0.05}
                    value={Math.min(1, Math.max(0.05, curWeight))}
                    onChange={(e) => onWeightChange(obj.key, Number(e.target.value))}
                    className="flex-1 accent-[var(--accent)]"
                    aria-label={`${obj.label} 权重`}
                    data-obj-weight={obj.key}
                  />
                  <span className="tnum w-10 text-right font-medium text-fg">{sharePct}%</span>
                </div>
              )}
            </div>
          )
        })}
      </div>

      <div className="flex flex-wrap items-center gap-1.5 border-t pt-2 text-2xs" data-worksheet-constraints="">
        <span className="font-medium text-dim">硬约束（违反则不可行，严禁标为领先）：</span>
        {hardConstraints.length === 0 ? (
          <span className="text-faint">当前未设置硬约束</span>
        ) : (
          hardConstraints.map((c, idx) => (
            <span key={idx} className="mono rounded border bg-bg px-2 py-0.5 text-fg">
              {c}
            </span>
          ))
        )}
      </div>
    </section>
  )
}

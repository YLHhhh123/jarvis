/**
 * 连线图部分：画布 + 阶段时间线 + 节点详情。
 */

import { useState } from 'react'
import { useJarvis } from '../../state/JarvisContext'
import { FlowCanvas } from './FlowCanvas'
import { NodeDetail } from './NodeDetail'
import { StageTimeline } from './StageTimeline'
import type { NodeId } from './layerData'

export function FlowPage() {
  const { health, turn, streaming } = useJarvis()
  const [selected, setSelected] = useState<NodeId | null>(null)

  return (
    <div className="flex h-full w-full flex-col lg:flex-row">
      <div className="flex min-w-0 flex-1 flex-col">
        <div className="min-h-0 flex-1">
          <FlowCanvas
            health={health.health}
            stage={turn?.finishedAt === null ? (turn?.stage ?? null) : null}
            busy={streaming}
            selected={selected}
            onSelect={setSelected}
          />
        </div>
        <StageTimeline turn={turn} />
      </div>

      {selected ? <NodeDetail node={selected} health={health.health} onClose={() => setSelected(null)} /> : null}
    </div>
  )
}

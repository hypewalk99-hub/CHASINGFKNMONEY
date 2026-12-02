import { useState } from 'react'
import { ChevronDown, ChevronRight, Wrench } from 'lucide-react'

interface ToolCallCardProps {
  toolName: string
  args?: unknown
  result?: unknown
  hasResult: boolean
}

export function ToolCallCard({ toolName, args, result, hasResult }: ToolCallCardProps) {
  const [open, setOpen] = useState(false)
  return (
    <div className="rounded-lg border border-[#344054] bg-[#0C111D] text-xs">
      <button
        onClick={() => setOpen((v) => !v)}
        className="w-full flex items-center gap-2 px-3 py-2 text-left cursor-pointer hover:bg-[#1e2d3d] rounded-lg"
      >
        {open ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
        <Wrench className="w-3.5 h-3.5 text-[#00FFA7]" />
        <span className="font-mono text-[#D0D5DD]">{toolName}</span>
        <span
          className={`ml-auto px-2 py-0.5 rounded-full border ${
            hasResult
              ? 'border-[#00FFA7]/40 text-[#00FFA7] bg-[#00FFA7]/10'
              : 'border-amber-500/40 text-amber-400 bg-amber-500/10'
          }`}
        >
          {hasResult ? 'concluída' : 'em execução'}
        </span>
      </button>
      {open && (
        <div className="px-3 pb-3 space-y-2">
          <div>
            <div className="text-[#667085] mb-1">Argumentos</div>
            <pre className="bg-[#182230] border border-[#344054] rounded p-2 overflow-x-auto max-h-40 text-[#D0D5DD]">
              {JSON.stringify(args ?? {}, null, 2)}
            </pre>
          </div>
          {hasResult && (
            <div>
              <div className="text-[#667085] mb-1">Resultado</div>
              <pre className="bg-[#182230] border border-[#344054] rounded p-2 overflow-x-auto max-h-48 text-[#D0D5DD]">
                {JSON.stringify(result ?? null, null, 2)}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

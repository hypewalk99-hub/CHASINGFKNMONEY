import { useState } from 'react'
import { Check, MessageSquare, ShieldAlert, X } from 'lucide-react'
import { apiClient, type Approval } from '../api/client'

interface ApprovalCardProps {
  approval: Pick<Approval, 'id' | 'toolName' | 'summary' | 'payload'> & { agentName?: string }
  onDecided?: (decision: 'approve' | 'reject', resumed: boolean) => void
}

export function ApprovalCard({ approval, onDecided }: ApprovalCardProps) {
  const [comment, setComment] = useState('')
  const [showComment, setShowComment] = useState(false)
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const decide = async (decision: 'approve' | 'reject') => {
    setBusy(true)
    setError(null)
    try {
      const res = await apiClient.decideApproval(approval.id, decision, comment.trim() || undefined)
      setOutcome(
        decision === 'approve'
          ? `Aprovado${res.resumed ? ' — workflow retomado' : ''}.`
          : 'Rejeitado.',
      )
      onDecided?.(decision, res.resumed)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Falha ao registrar decisão.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="rounded-xl border border-amber-500/50 bg-amber-500/10 p-4 space-y-3">
      <div className="flex items-start gap-2">
        <ShieldAlert className="w-5 h-5 text-amber-400 shrink-0 mt-0.5" />
        <div className="flex-1 min-w-0">
          <div className="text-sm font-semibold text-amber-300">Aprovação necessária</div>
          <div className="text-sm text-[#F9FAFB] mt-0.5">{approval.summary}</div>
          <div className="text-xs font-mono text-[#667085] mt-1">
            {approval.agentName ? `${approval.agentName} • ` : ''}
            {approval.toolName} • {approval.id}
          </div>
        </div>
      </div>

      {approval.payload !== null && approval.payload !== undefined && (
        <pre className="text-xs bg-[#0C111D] border border-[#344054] rounded p-2 overflow-x-auto max-h-40 text-[#D0D5DD]">
          {JSON.stringify(approval.payload, null, 2)}
        </pre>
      )}

      {outcome ? (
        <div className="text-sm text-[#00FFA7]">{outcome}</div>
      ) : (
        <>
          {showComment && (
            <textarea
              value={comment}
              onChange={(e) => setComment(e.target.value)}
              placeholder="Comentário (opcional)"
              rows={2}
              className="w-full px-3 py-2 rounded-lg bg-[#0C111D] border border-[#344054] text-sm focus:outline-none focus:border-[#00FFA7]"
            />
          )}
          <div className="flex flex-wrap items-center gap-2">
            <button
              disabled={busy}
              onClick={() => void decide('approve')}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#00FFA7] text-[#0C111D] text-sm font-semibold disabled:opacity-50 cursor-pointer"
            >
              <Check className="w-4 h-4" /> Aprovar
            </button>
            <button
              disabled={busy}
              onClick={() => void decide('reject')}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-red-500/15 border border-red-500/40 text-red-300 text-sm font-semibold disabled:opacity-50 cursor-pointer"
            >
              <X className="w-4 h-4" /> Rejeitar
            </button>
            <button
              onClick={() => setShowComment((v) => !v)}
              className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-xs text-[#D0D5DD] hover:bg-[#1e2d3d] cursor-pointer"
            >
              <MessageSquare className="w-3.5 h-3.5" /> Comentário
            </button>
          </div>
        </>
      )}

      {error && <div className="text-xs text-red-300">{error}</div>}
    </div>
  )
}

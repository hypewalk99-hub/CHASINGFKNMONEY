import { useMemo, useState } from 'react'
import { Check, ChevronDown, ChevronRight, Clock, Code2, FileText, ShieldAlert, ShieldBan, ShieldCheck, X } from 'lucide-react'
import { apiClient, type Approval, type SecurityGateReport } from '../api/client'
import { buildLineDiff } from '../office/diff'
import { CEO_CARD_KINDS, friendlyAgentName, humanizeSummary, stripTechnicalIds } from '../office/humanize'

interface ApprovalCardProps {
  approval: Pick<Approval, 'id' | 'toolName' | 'summary' | 'payload'> & { agentName?: string }
  onDecided?: (decision: 'approve' | 'reject', resumed: boolean) => void
  onDefer?: () => void
}

const ROUTE_LABELS: Record<string, string> = {
  evolution: 'Melhoria de Habilidade',
  new_skill: 'Nova Habilidade',
  agent_proposal: 'Novo Especialista',
  office_tool: 'Nova Ferramenta Interna',
  coder: 'Código no Sandbox',
}

function riskBadge(level: string) {
  const normalized = level.toLowerCase()
  if (normalized === 'alto') {
    return (
      <span className="px-2 py-0.5 text-[11px] font-semibold rounded-full bg-red-500/15 text-red-300 border border-red-500/40">
        Risco alto
      </span>
    )
  }
  if (normalized === 'medio' || normalized === 'médio') {
    return (
      <span className="px-2 py-0.5 text-[11px] font-semibold rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/40">
        Risco médio
      </span>
    )
  }
  return (
    <span className="px-2 py-0.5 text-[11px] font-semibold rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/40">
      Risco baixo
    </span>
  )
}

export function ApprovalCard({ approval, onDecided, onDefer }: ApprovalCardProps) {
  const [comment, setComment] = useState('')
  const [showDiff, setShowDiff] = useState(false)
  const [showTech, setShowTech] = useState(false)
  const [busy, setBusy] = useState(false)
  const [outcome, setOutcome] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const payload = (
    approval.payload && typeof approval.payload === 'object' ? approval.payload : {}
  ) as Record<string, unknown>

  const route = String(payload.route || '')
  const routeLabel = ROUTE_LABELS[route] ?? 'Decisão da Equipe'
  const riskLevel = String(payload.riskLevel || (route === 'evolution' || route === 'new_skill' ? 'baixo' : 'medio'))
  const cleanTitle = stripTechnicalIds(String(payload.title || '')) || humanizeSummary(approval.summary)
  const executiveSummary =
    String(payload.executiveSummary || '').trim() || humanizeSummary(approval.summary)
  const proofSummary =
    String(payload.proofSummary || '').trim() ||
    [payload.pytestDetail, payload.reviewSummary].filter(Boolean).join(' — ')
  const files = Array.isArray(payload.files)
    ? payload.files.filter((f): f is string => typeof f === 'string' && f.trim().length > 0)
    : []
  const scoreBefore = typeof payload.scoreBefore === 'number' ? payload.scoreBefore : null
  const scoreAfter = typeof payload.scoreAfter === 'number' ? payload.scoreAfter : null
  const securityGate =
    payload.securityGate && typeof payload.securityGate === 'object'
      ? (payload.securityGate as SecurityGateReport)
      : null
  const beforeContent = String(payload.beforeContent || '')
  const afterContent = String(
    payload.afterContent || payload.skillContent || (payload.agentSpec ? JSON.stringify(payload.agentSpec, null, 2) : ''),
  )
  const hasDiffContent = Boolean(beforeContent.trim() || afterContent.trim())
  const diffLines = useMemo(
    () => (showDiff && hasDiffContent ? buildLineDiff(beforeContent, afterContent) : []),
    [showDiff, hasDiffContent, beforeContent, afterContent],
  )

  const decide = async (decision: 'approve' | 'reject', quarantineHours?: number) => {
    setBusy(true)
    setError(null)
    try {
      const effectiveComment =
        comment.trim() || (quarantineHours ? 'Alvo colocado em quarentena de 24h pelo CEO.' : undefined)
      const res = await apiClient.decideApproval(approval.id, decision, effectiveComment, quarantineHours)
      setOutcome(
        decision === 'approve'
          ? `Aprovado${res.resumed ? ' e aplicado na equipe' : ''}.`
          : quarantineHours
            ? 'Rejeitado e colocado em quarentena por 24h.'
            : comment.trim()
              ? 'Rejeitado — seu motivo virou regra para a equipe não repetir.'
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
    <div className="rounded-xl border border-purple-400/50 bg-[#131b2b] p-4 space-y-3 shadow-sm">
      <div className="flex items-start gap-2.5">
        <ShieldAlert className="w-5 h-5 text-purple-300 shrink-0 mt-0.5" />
        <div className="flex-1 min-w-0 space-y-1.5">
          <div className="flex flex-wrap items-center gap-2">
            <span
              title={CEO_CARD_KINDS.approval.hint}
              className="px-2 py-0.5 text-[11px] font-bold rounded-full bg-emerald-500/20 text-[#00FFA7] border border-[#00FFA7]/50"
            >
              {CEO_CARD_KINDS.approval.badge}
            </span>
            <span className="px-2 py-0.5 text-[11px] font-semibold rounded-full bg-purple-500/15 text-purple-200 border border-purple-400/40">
              {routeLabel}
            </span>
            {riskBadge(riskLevel)}
            {securityGate && (
              <span
                title={securityGate.summary}
                className={`inline-flex items-center gap-1 px-2 py-0.5 text-[11px] font-semibold rounded-full border ${
                  securityGate.status === 'blocked'
                    ? 'bg-red-500/15 text-red-300 border-red-500/40'
                    : securityGate.status === 'warnings'
                      ? 'bg-amber-500/15 text-amber-300 border-amber-500/40'
                      : 'bg-emerald-500/15 text-emerald-300 border-emerald-500/40'
                }`}
              >
                <ShieldCheck className="w-3 h-3" />
                {securityGate.status === 'blocked' ? 'Portão bloqueado' : 'Segurança verificada'}
              </span>
            )}
            {approval.agentName && (
              <span className="text-[11px] text-[#98A2B3]">
                por {friendlyAgentName(approval.agentName)}
              </span>
            )}
          </div>
          <div className="space-y-1 pt-0.5">
            <div className="text-xs text-[#F9FAFB] leading-snug">
              <span className="text-[#98A2B3] font-medium">O que o agente quer fazer: </span>
              <span className="font-semibold">{cleanTitle}</span>
            </div>
            <div className="text-xs text-[#D0D5DD] leading-snug">
              <span className="text-[#98A2B3] font-medium">Por que ajuda a empresa: </span>
              {executiveSummary}
            </div>
          </div>
        </div>
      </div>

      {/* Prova objetiva + nota antes/depois + arquivos */}
      {(proofSummary || scoreBefore !== null || files.length > 0) && (
        <div className="p-2.5 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1.5 text-xs">
          {(scoreBefore !== null || scoreAfter !== null) && (
            <div className="flex items-center gap-2 font-semibold text-emerald-300">
              <span>Nota de qualidade:</span>
              <span className="font-mono">
                {scoreBefore !== null ? `${Math.round(scoreBefore * 100)}%` : '—'} →{' '}
                {scoreAfter !== null ? `${Math.round(scoreAfter * 100)}%` : '—'}
              </span>
            </div>
          )}
          {proofSummary && <div className="text-[#D0D5DD]">{proofSummary}</div>}
          {files.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
              <FileText className="w-3.5 h-3.5 text-[#667085]" />
              {files.map((f) => (
                <span
                  key={f}
                  className="px-2 py-0.5 rounded bg-[#182230] border border-[#344054] font-mono text-[11px] text-[#D0D5DD]"
                >
                  {f}
                </span>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Comparativo Antes x Depois */}
      {hasDiffContent && (
        <div className="space-y-2">
          <button
            type="button"
            onClick={() => setShowDiff((v) => !v)}
            className="inline-flex items-center gap-1.5 text-xs font-medium text-[#00FFA7] hover:underline cursor-pointer"
          >
            {showDiff ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
            {beforeContent.trim() ? 'Ver Antes × Depois (comparativo)' : 'Ver conteúdo da entrega'}
          </button>

          {showDiff && (
            <div className="rounded-lg bg-[#0C111D] border border-[#344054] p-2 max-h-56 overflow-auto font-mono text-[11px] leading-relaxed">
              {diffLines.map((line, idx) => (
                <div
                  key={idx}
                  className={
                    line.kind === 'add'
                      ? 'bg-emerald-500/15 text-emerald-200 px-1.5 rounded-sm whitespace-pre-wrap'
                      : line.kind === 'del'
                        ? 'bg-red-500/15 text-red-200 px-1.5 rounded-sm line-through opacity-80 whitespace-pre-wrap'
                        : 'text-[#98A2B3] px-1.5 whitespace-pre-wrap'
                  }
                >
                  {line.kind === 'add' ? '+ ' : line.kind === 'del' ? '- ' : '  '}
                  {line.text || ' '}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {outcome ? (
        <div className="text-sm font-medium text-[#00FFA7]">{outcome}</div>
      ) : (
        <>
          <input
            type="text"
            value={comment}
            onChange={(e) => setComment(e.target.value)}
            placeholder="Motivo da rejeição ou orientação (opcional — vira regra p/ equipe)..."
            className="w-full px-3 py-1.5 rounded-lg bg-[#0C111D] border border-[#344054] text-xs text-[#F9FAFB] placeholder-[#667085] focus:outline-none focus:border-[#00FFA7]"
          />
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={busy}
              onClick={() => void decide('approve')}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-[#00FFA7] text-[#0C111D] text-xs font-semibold disabled:opacity-50 cursor-pointer"
            >
              <Check className="w-4 h-4" /> Manda ver
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void decide('reject')}
              className="flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-red-500/15 border border-red-500/40 text-red-300 text-xs font-semibold disabled:opacity-50 cursor-pointer"
            >
              <X className="w-4 h-4" /> Não quero
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                if (onDefer) {
                  onDefer()
                } else {
                  setOutcome('Guardada para você decidir depois.')
                }
              }}
              className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg bg-[#182230] border border-[#344054] text-[#D0D5DD] hover:text-[#F9FAFB] text-xs font-medium disabled:opacity-50 cursor-pointer"
            >
              <Clock className="w-3.5 h-3.5" /> Depois
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void decide('reject', 24)}
              title="Rejeitar e pausar novas tentativas neste alvo por 24 horas"
              className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg bg-amber-500/15 border border-amber-500/40 text-amber-200 text-xs font-semibold disabled:opacity-50 cursor-pointer"
            >
              <ShieldBan className="w-3.5 h-3.5" /> Quarentena 24h
            </button>
          </div>
        </>
      )}

      <div className="pt-1 border-t border-[#344054]/60">
        <button
          type="button"
          onClick={() => setShowTech((v) => !v)}
          className="inline-flex items-center gap-1 text-[11px] text-[#667085] hover:text-[#D0D5DD] cursor-pointer"
        >
          <Code2 className="w-3 h-3" />
          {showTech ? 'Ocultar dados técnicos' : 'Ver dados técnicos'}
        </button>
        {showTech && (
          <div className="mt-2 space-y-1.5">
            <div className="text-[11px] font-mono text-[#667085]">
              {approval.agentName ? `${approval.agentName} • ` : ''}
              {approval.toolName} • {approval.id}
            </div>
            {approval.payload !== null && approval.payload !== undefined && (
              <pre className="text-[11px] bg-[#0C111D] border border-[#344054] rounded p-2 overflow-x-auto max-h-40 text-[#D0D5DD]">
                {JSON.stringify(approval.payload, null, 2)}
              </pre>
            )}
          </div>
        )}
      </div>

      {error && <div className="text-xs text-red-300">{error}</div>}
    </div>
  )
}

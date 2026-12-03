// Traduções e formatadores de linguagem simples para o CEO (sem jargão técnico).
import type { Approval, OfficeDeskStatus, OfficeHandoff } from '../api/client'

const STAGE_LABELS: Record<string, string> = {
  estudioso: 'Buscando oportunidades',
  triagem: 'Triagem inicial',
  triagem_pular: 'Descartado na triagem',
  pesquisador: 'Pesquisa com evidências',
  coder: 'Implementando solução',
  coder_devolvido: 'Devolvido para ajustes',
  evolution: 'Melhorando habilidade',
  revisor: 'Revisão de qualidade',
  revisor_rejeitado: 'Revisor reprovou',
  aprovacoes_pendentes: 'Pronto para sua decisão',
  erro_controlado: 'Imprevisto técnico',
  new_skill: 'Criando habilidade',
  agent_proposal: 'Propondo especialista',
  office_tool: 'Criando ferramenta',
  livre: 'Disponível',
}

const AGENT_FRIENDLY_NAME: Record<string, string> = {
  estudioso: 'Estudioso',
  triagem: 'Triagem',
  pesquisador: 'Pesquisador',
  coder: 'Coder',
  evolution: 'Evolution',
  revisor: 'Revisor',
  painel: 'Sua Aprovação',
  arquivo: 'Arquivo de Entregas',
}

export function friendlyAgentName(raw: string | null | undefined): string {
  if (!raw) return 'Equipe'
  const key = raw.trim().toLowerCase()
  return AGENT_FRIENDLY_NAME[key] ?? raw
}

export function humanizeStage(stage: string | null | undefined): string {
  if (!stage) return 'Disponível'
  const key = stage.trim().toLowerCase()
  return STAGE_LABELS[key] ?? stage.replace(/_/g, ' ')
}

export function humanizeDeskStatus(status: OfficeDeskStatus): string {
  switch (status) {
    case 'trabalhando':
      return 'Trabalhando'
    case 'aguardando_revisao':
      return 'Aguardando revisão'
    case 'devolvido':
      return 'Em ajuste'
    case 'aguardando_aprovacao':
      return 'Esperando seu OK'
    case 'livre':
      return 'Livre'
  }
}

/** Remove prefixos/IDs técnicos como t-123abc, (a1b2c3d4), [Esteira] para leitura humana. */
export function stripTechnicalIds(text: string): string {
  return text
    .replace(/\[Esteira\]\s*/gi, '')
    .replace(/\((?:[a-f0-9]{6,}|t-[a-z0-9-]+|opp-[a-z0-9-]+)\)/gi, '')
    .replace(/\b(?:t|opp|apr|ses|relay)-[a-z0-9]{4,}\b/gi, '')
    .replace(/\s{2,}/g, ' ')
    .trim()
}

export function humanizeSummary(raw: string | null | undefined, stage?: string | null): string {
  const text = (raw ?? '').trim()
  const lower = text.toLowerCase()
  const st = (stage ?? '').trim().toLowerCase()

  if (!text) {
    if (st === 'revisor_rejeitado') return 'Revisor reprovou: não melhorou o suficiente'
    if (st === 'erro_controlado') return 'Houve um imprevisto técnico, mas a fila segue livre'
    if (st === 'aprovacoes_pendentes') return 'Pronto para você aprovar ou rejeitar'
    return 'Aguardando próxima tarefa'
  }

  if (lower.includes('não atingiu ganho mínimo') || lower.includes('holdout')) {
    return 'Revisor reprovou: não melhorou o suficiente'
  }
  if (st === 'revisor_rejeitado' || lower.startsWith('reprovado após')) {
    const reason = text.replace(/^reprovado após \d+ voltas:\s*/i, '').trim()
    const cleanReason = stripTechnicalIds(reason)
    return cleanReason
      ? `Revisor reprovou: ${cleanReason}`
      : 'Revisor reprovou: não atingiu o padrão esperado'
  }
  if (lower.startsWith('devolvido ao coder')) {
    const reason = text.replace(/^devolvido ao coder[^:]*:\s*/i, '').trim()
    const cleanReason = stripTechnicalIds(reason)
    return cleanReason ? `Voltou para ajuste: ${cleanReason}` : 'Voltou para ajuste antes da entrega'
  }
  if (lower.startsWith('enviado para aprovações pendentes')) {
    const clean = stripTechnicalIds(text.replace(/^enviado para aprovações pendentes[^:]*:\s*/i, ''))
    return clean ? `Pronto para seu OK: ${clean}` : 'Pronto para você aprovar ou rejeitar'
  }
  if (lower.startsWith('falha controlada') || st === 'erro_controlado') {
    return 'Imprevisto técnico no ciclo; fila liberada automaticamente'
  }
  if (lower.includes('nenhuma oportunidade nova')) {
    return 'Sem novidades na fila por enquanto'
  }
  if (lower.includes('outro ticket já está ativo')) {
    return 'Aguardando a tarefa atual concluir'
  }
  if (lower.startsWith('scout descartou')) {
    const reason = stripTechnicalIds(text.replace(/^scout descartou[^:]*:\s*/i, ''))
    return reason ? `Descartado na triagem: ${reason}` : 'Descartado na triagem por baixo retorno'
  }
  return stripTechnicalIds(text)
}

export function isNoGainRejection(h: OfficeHandoff): boolean {
  const st = h.stage.toLowerCase()
  const sum = h.summary.toLowerCase()
  return (
    st === 'revisor_rejeitado' ||
    sum.includes('reprovado') ||
    sum.includes('não atingiu ganho') ||
    sum.includes('sem ganho')
  )
}

export function isApprovedOrCompletedHandoff(h: OfficeHandoff): boolean {
  const st = h.stage.toLowerCase()
  if (st === 'aprovacoes_pendentes') return true
  if (h.toAgent === 'arquivo' && !isNoGainRejection(h) && st !== 'erro_controlado' && st !== 'triagem_pular') {
    return true
  }
  return false
}

/** Normaliza nome do alvo/skill para detectar reprovações repetidas em loop falso. */
export function normalizeTargetName(rawTitle: string): string {
  return rawTitle
    .replace(/^\[[^\]]+\]\s*/g, '')
    .replace(/^(?:evoluir|melhorar|revisar|corrigir|skill|alvo)\s*[:\-]?\s*/i, '')
    .trim()
    .toLowerCase()
}

export interface LoopWarning {
  targetLabel: string
  consecutiveRejections: number
}

/** Detecta se o mesmo alvo/skill teve 3+ reprovações seguidas sem ganho recente. */
export function detectFalseLoop(handoffs: readonly OfficeHandoff[]): LoopWarning | null {
  const counts = new Map<string, { label: string; count: number; broken: boolean }>()

  // handoffs já chegam do mais recente para o mais antigo
  for (const h of handoffs) {
    const rawTitle = stripTechnicalIds(h.ticketTitle || '')
    if (!rawTitle) continue
    const key = normalizeTargetName(rawTitle)
    if (!key) continue

    const entry = counts.get(key) ?? { label: rawTitle, count: 0, broken: false }
    if (entry.broken) continue

    if (isNoGainRejection(h)) {
      entry.count += 1
      counts.set(key, entry)
    } else if (isApprovedOrCompletedHandoff(h)) {
      entry.broken = true
      counts.set(key, entry)
    }
  }

  let worst: LoopWarning | null = null
  for (const item of counts.values()) {
    if (item.count >= 3 && (!worst || item.count > worst.consecutiveRejections)) {
      worst = { targetLabel: item.label, consecutiveRejections: item.count }
    }
  }
  return worst
}

export interface RealDeliveryItem {
  id: string
  title: string
  summary: string
  atIso: string
  kind: 'aprovada' | 'concluida'
}

export function buildRealDeliveries(
  approvals: readonly Approval[],
  handoffs: readonly OfficeHandoff[],
  limit = 6,
): RealDeliveryItem[] {
  const seen = new Set<string>()
  const items: RealDeliveryItem[] = []

  for (const ap of approvals) {
    if (ap.status !== 'approved') continue
    const cleanSummary = humanizeSummary(ap.summary)
    const key = normalizeTargetName(cleanSummary) || ap.id
    if (seen.has(key)) continue
    seen.add(key)
    items.push({
      id: `ap:${ap.id}`,
      title: cleanSummary,
      summary: `Aprovado por você (${friendlyAgentName(ap.agentName)})`,
      atIso: ap.decidedAt || ap.createdAt,
      kind: 'aprovada',
    })
  }

  for (const h of handoffs) {
    if (h.toAgent !== 'arquivo') continue
    if (isNoGainRejection(h) || h.stage === 'erro_controlado' || h.stage === 'triagem_pular') continue
    const title = stripTechnicalIds(h.ticketTitle || '') || humanizeSummary(h.summary, h.stage)
    const key = normalizeTargetName(title) || `h:${h.ticketId}`
    if (seen.has(key)) continue
    seen.add(key)
    items.push({
      id: `h:${h.id}`,
      title,
      summary: humanizeSummary(h.summary, h.stage),
      atIso: h.createdAt,
      kind: 'concluida',
    })
  }

  items.sort((a, b) => Date.parse(b.atIso) - Date.parse(a.atIso))
  return items.slice(0, limit)
}

export function formatRelativeSeconds(isoOrMs: string | number | null, nowMs = Date.now()): string {
  if (isoOrMs === null) return 'sem registro'
  const ts = typeof isoOrMs === 'number' ? isoOrMs : Date.parse(isoOrMs)
  if (!Number.isFinite(ts)) return 'sem registro'
  const diffSec = Math.max(0, Math.floor((nowMs - ts) / 1000))
  if (diffSec < 5) return 'agora'
  if (diffSec < 60) return `há ${diffSec}s`
  const min = Math.floor(diffSec / 60)
  if (min < 60) return `há ${min} min`
  const hr = Math.floor(min / 60)
  if (hr < 24) return `há ${hr}h`
  return `há ${Math.floor(hr / 24)}d`
}

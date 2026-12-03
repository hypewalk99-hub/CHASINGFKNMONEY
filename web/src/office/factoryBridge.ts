// Adaptador entre os contratos de /api/agents/active + SSE + /api/approvals e o motor 2D.
import type {
  Approval,
  OfficeActiveTicket,
  OfficeDesk,
  OfficeDeskStatus,
  OfficeHandoff,
  OfficeRelayStatus,
} from '../api/client'
import { humanizeStage, humanizeSummary, stripTechnicalIds } from './humanize'
import type { AppearanceParts } from './shared/appearance'
import { hash32 } from './shared/hash'
import type { AccountInfo, ActivityKind, AgentInfo, AgentStatus, OfficeSnapshot } from './shared/types'

export const OFFICE_PIPELINE_DESKS = [
  'estudioso',
  'triagem',
  'pesquisador',
  'coder',
  'evolution',
  'revisor',
] as const

export type PipelineDeskId = (typeof OFFICE_PIPELINE_DESKS)[number]

export interface CharacterPreset {
  id: PipelineDeskId
  name: string
  role: string
  look: 'f' | 'm'
  seatRank: number
  color: string
  short: string
  activityKind: ActivityKind
  activityIcon: string
  parts: AppearanceParts
}

export const CHARACTER_PRESETS: Record<PipelineDeskId, CharacterPreset> = {
  estudioso: {
    id: 'estudioso',
    name: 'Estudioso',
    role: 'Garimpo de oportunidades e radar',
    look: 'm',
    seatRank: 0,
    color: '#f59e0b',
    short: 'E',
    activityKind: 'web',
    activityIcon: '🔭',
    parts: {
      skin: '#eab894',
      hair: '#3f2c22',
      hairStyle: 'side_part',
      topStyle: 'sweater',
      top: '#2f4c7d',
      topAccent: '#e8e3d6',
      bottom: '#2e3e5e',
      accessory: 'glasses',
      accessoryColor: '#5a3a28',
      facialHair: 'stubble',
    },
  },
  triagem: {
    id: 'triagem',
    name: 'Triagem',
    role: 'Filtro scout e roteamento',
    look: 'f',
    seatRank: 1,
    color: '#06b6d4',
    short: 'T',
    activityKind: 'plan',
    activityIcon: '🧭',
    parts: {
      skin: '#f6cfb0',
      hair: '#5f3c28',
      hairStyle: 'ponytail',
      topStyle: 'polo',
      top: '#36b0b0',
      topAccent: '#f4f4f0',
      bottom: '#2c2c35',
      accessory: 'headphones',
      accessoryColor: '#2b2b33',
    },
  },
  pesquisador: {
    id: 'pesquisador',
    name: 'Pesquisador',
    role: 'Pesquisa IterResearch com evidências',
    look: 'm',
    seatRank: 2,
    color: '#8b5cf6',
    short: 'P',
    activityKind: 'search',
    activityIcon: '🔎',
    parts: {
      skin: '#bd8560',
      hair: '#2b2530',
      hairStyle: 'curly',
      topStyle: 'jacket',
      top: '#2f3b55',
      topAccent: '#dfe7ef',
      bottom: '#3f5f8c',
      accessory: 'glasses',
      accessoryColor: '#2b2b33',
    },
  },
  coder: {
    id: 'coder',
    name: 'Coder',
    role: 'Implementação e pytest no sandbox',
    look: 'm',
    seatRank: 3,
    color: '#00FFA7',
    short: 'C',
    activityKind: 'edit',
    activityIcon: '💻',
    parts: {
      skin: '#ffe2cc',
      hair: '#2b2530',
      hairStyle: 'spiky',
      topStyle: 'hoodie',
      top: '#3d4352',
      topAccent: '#00FFA7',
      bottom: '#2c2c35',
      accessory: 'headphones',
      accessoryColor: '#36b0b0',
    },
  },
  evolution: {
    id: 'evolution',
    name: 'Evolution',
    role: 'Evolução de skills com holdout',
    look: 'f',
    seatRank: 4,
    color: '#ec4899',
    short: 'V',
    activityKind: 'skill',
    activityIcon: '🧬',
    parts: {
      skin: '#d69f78',
      hair: '#8e3b2b',
      hairStyle: 'wavy',
      topStyle: 'blouse',
      top: '#e47aa8',
      topAccent: '#f4f4f0',
      bottom: '#2e3e5e',
      accessory: 'earrings',
      accessoryColor: '#f2c14e',
    },
  },
  revisor: {
    id: 'revisor',
    name: 'Revisor',
    role: 'Auditoria AST, regras e DoD',
    look: 'f',
    seatRank: 5,
    color: '#38bdf8',
    short: 'R',
    activityKind: 'test',
    activityIcon: '🛡️',
    parts: {
      skin: '#9a6444',
      hair: '#2b2530',
      hairStyle: 'bun',
      topStyle: 'shirt_tie',
      top: '#f4f4f0',
      topAccent: '#2f4c7d',
      bottom: '#2c2c35',
      accessory: 'glasses',
      accessoryColor: '#2b2b33',
    },
  },
}

const ROOM_ID = 'holding-esteira'

function truncateText(text: string, max = 46): string {
  const clean = text.replace(/\s+/g, ' ').trim()
  return clean.length > max ? `${clean.slice(0, Math.max(1, max - 1)).trimEnd()}…` : clean
}

function parseIsoMs(iso: string | null | undefined, fallback: number): number {
  if (!iso) return fallback
  const ms = Date.parse(iso)
  return Number.isFinite(ms) ? ms : fallback
}

function normalizeAgentKey(raw: string | null | undefined): PipelineDeskId | null {
  if (!raw) return null
  const lower = raw.trim().toLowerCase()
  if ((OFFICE_PIPELINE_DESKS as readonly string[]).includes(lower)) return lower as PipelineDeskId
  if (lower.includes('estudioso')) return 'estudioso'
  if (lower.includes('triagem') || lower.includes('scout')) return 'triagem'
  if (lower.includes('pesquisador') || lower.includes('research')) return 'pesquisador'
  if (lower.includes('coder')) return 'coder'
  if (lower.includes('evolution') || lower.includes('skill')) return 'evolution'
  if (lower.includes('revisor') || lower.includes('review')) return 'revisor'
  return null
}

function resolveErrorTarget(
  desks: readonly OfficeDesk[],
  handoffs: readonly OfficeHandoff[],
  activeTicket: OfficeActiveTicket | null,
  relay: OfficeRelayStatus | null,
  streamError?: string | null,
): { agentId: PipelineDeskId | null; message: string | null } {
  const rawError = streamError?.trim() || relay?.lastError?.trim() || ''
  const hasRelayError = relay?.lastStatus === 'error' || Boolean(rawError)

  for (const d of desks) {
    if (d.stage === 'erro_controlado') {
      const id = normalizeAgentKey(d.agentName)
      if (id) {
        return {
          agentId: id,
          message: truncateText(humanizeSummary(rawError || d.lastHandoffSummary, 'erro_controlado')),
        }
      }
    }
  }

  if (!hasRelayError) return { agentId: null, message: null }

  const activeKey = normalizeAgentKey(activeTicket?.currentAgent)
  if (activeKey) {
    return {
      agentId: activeKey,
      message: truncateText(humanizeSummary(rawError || 'Falha durante a tarefa', 'erro_controlado')),
    }
  }

  const latest = handoffs[0]
  if (latest) {
    const fromKey = normalizeAgentKey(latest.fromAgent)
    if (fromKey) {
      return {
        agentId: fromKey,
        message: truncateText(humanizeSummary(rawError || latest.summary, latest.stage)),
      }
    }
    const toKey = normalizeAgentKey(latest.toAgent)
    if (toKey) {
      return {
        agentId: toKey,
        message: truncateText(humanizeSummary(rawError || latest.summary, latest.stage)),
      }
    }
  }

  return { agentId: 'estudioso', message: 'Imprevisto técnico no ciclo' }
}

function mapDeskStatus(
  status: OfficeDeskStatus,
  hasPendingApproval: boolean,
): { agentStatus: AgentStatus; reviewStatus?: 'aguardando_revisao' | 'devolvido' } {
  if (hasPendingApproval || status === 'aguardando_aprovacao') {
    return { agentStatus: 'waiting' }
  }
  if (status === 'trabalhando') {
    return { agentStatus: 'working' }
  }
  if (status === 'aguardando_revisao') {
    return { agentStatus: 'shell', reviewStatus: 'aguardando_revisao' }
  }
  if (status === 'devolvido') {
    return { agentStatus: 'shell', reviewStatus: 'devolvido' }
  }
  return { agentStatus: 'idle' }
}

export interface BridgeInput {
  desks: readonly OfficeDesk[]
  handoffs: readonly OfficeHandoff[]
  activeTicket: OfficeActiveTicket | null
  relay: OfficeRelayStatus | null
  approvals: readonly Approval[]
  streamError?: string | null
  paused?: boolean
  rev: number
  now?: number
}

export function buildOfficeSnapshot(input: BridgeInput): OfficeSnapshot {
  const now = input.now ?? Date.now()
  const deskMap = new Map<PipelineDeskId, OfficeDesk>()
  for (const d of input.desks) {
    const key = normalizeAgentKey(d.agentName)
    if (key) deskMap.set(key, d)
  }

  const pendingByAgent = new Map<PipelineDeskId, Approval[]>()
  for (const ap of input.approvals) {
    if (ap.status !== 'pending') continue
    const key = normalizeAgentKey(ap.agentName)
    if (!key) continue
    const list = pendingByAgent.get(key) ?? []
    list.push(ap)
    pendingByAgent.set(key, list)
  }

  const errInfo = resolveErrorTarget(
    input.desks,
    input.handoffs,
    input.activeTicket,
    input.relay,
    input.streamError,
  )

  const accounts: AccountInfo[] = []
  const agents: AgentInfo[] = []

  for (const deskId of OFFICE_PIPELINE_DESKS) {
    const preset = CHARACTER_PRESETS[deskId]
    const desk = deskMap.get(deskId)
    const pendingApprovals = pendingByAgent.get(deskId) ?? []
    const rawStatus: OfficeDeskStatus = desk?.status ?? 'livre'
    const mapped = mapDeskStatus(rawStatus, pendingApprovals.length > 0)
    const updatedMs = parseIsoMs(desk?.updatedAt, now - 120_000)

    const isActiveOwner =
      input.activeTicket && normalizeAgentKey(input.activeTicket.currentAgent) === deskId

    const rawTicketLabel =
      desk?.ticketTitle ||
      (isActiveOwner ? input.activeTicket?.title : null) ||
      desk?.lastHandoffSummary ||
      ''
    const ticketLabel = stripTechnicalIds(rawTicketLabel)

    const rawStageLabel = desk?.stage || (isActiveOwner ? input.activeTicket?.stage : null) || ''
    const stageHuman = rawStageLabel ? humanizeStage(rawStageLabel) : ''
    const summaryHuman = humanizeSummary(desk?.lastHandoffSummary, rawStageLabel)

    const activityText =
      rawStatus === 'trabalhando'
        ? truncateText(
            ticketLabel
              ? stageHuman
                ? `${stageHuman}: ${ticketLabel}`
                : ticketLabel
              : stageHuman || 'Trabalhando agora',
          )
        : rawStatus === 'devolvido'
          ? truncateText(summaryHuman || ticketLabel || 'Voltou para ajuste')
          : rawStatus === 'aguardando_revisao'
            ? truncateText(ticketLabel || 'Aguardando revisão')
            : input.paused
              ? 'Fábrica pausada pelo CEO'
              : truncateText(summaryHuman || 'Pronto e atento na sala')

    const waitingReason = humanizeSummary(
      pendingApprovals[0]?.summary ||
        (rawStatus === 'aguardando_aprovacao' ? desk?.lastHandoffSummary || desk?.ticketTitle : null) ||
        'Esperando seu OK',
    )

    const cycleError = errInfo.agentId === deskId ? errInfo.message : null

    const accountId = `acc:${deskId}`
    accounts.push({
      id: accountId,
      short: preset.short,
      name: preset.name,
      color: preset.color,
      configDir: deskId,
      sessions: mapped.agentStatus === 'working' ? 1 : 0,
    })

    agents.push({
      id: deskId,
      kind: 'main',
      roomId: ROOM_ID,
      name: preset.name,
      look: preset.look,
      role: desk?.role || preset.role,
      title: ticketLabel || undefined,
      sessionId: `desk:${deskId}`,
      account: accountId,
      status: mapped.agentStatus,
      waitingFor: mapped.agentStatus === 'waiting' ? truncateText(waitingReason, 60) : undefined,
      activity:
        mapped.agentStatus === 'working' || mapped.reviewStatus
          ? {
              id: `${deskId}:${rawStatus}:${desk?.lastHandoffId ?? 0}:${rawStageLabel}:${ticketLabel}`,
              kind: preset.activityKind,
              icon: preset.activityIcon,
              text: activityText,
              at: updatedMs,
              error: Boolean(cycleError),
            }
          : undefined,
      recent: [],
      tasks: [],
      model: desk?.modelAlias || undefined,
      startedAt: updatedMs,
      lastEventAt: input.paused ? updatedMs : now,
      statusSince: input.paused ? updatedMs : now,
      seed: hash32(`chasingfknmoney:${deskId}`),
      parts: preset.parts,
      seatRank: preset.seatRank,
      reviewStatus: mapped.reviewStatus,
      cycleError,
    })
  }

  return {
    rev: input.rev,
    serverTime: now,
    rooms: [
      {
        id: ROOM_ID,
        name: input.activeTicket
          ? `Em andamento: ${truncateText(stripTechnicalIds(input.activeTicket.title), 24)}`
          : 'Fábrica 24/7',
        path: 'CHASINGFKNMONEY',
        slot: 0,
        seed: 4242,
        createdAt: 1,
      },
    ],
    agents,
    accounts,
  }
}

export function deskStatusLabel(status: OfficeDeskStatus): string {
  switch (status) {
    case 'trabalhando':
      return 'Trabalhando'
    case 'aguardando_revisao':
      return 'Aguardando Revisão'
    case 'devolvido':
      return 'Devolvido'
    case 'aguardando_aprovacao':
      return 'Aguardando Aprovação'
    case 'livre':
      return 'Livre'
  }
}

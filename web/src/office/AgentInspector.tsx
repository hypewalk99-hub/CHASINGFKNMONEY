import { useCallback, useEffect, useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  BookOpen,
  Bot,
  BrainCircuit,
  Code2,
  Cpu,
  Lock,
  MessagesSquare,
  Plus,
  RotateCcw,
  Save,
  ShieldCheck,
  Sparkles,
  Ticket,
  Undo2,
  Unlock,
  X,
} from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import {
  apiClient,
  type AgentMemoryResponse,
  type Approval,
  type OfficeActiveTicket,
  type OfficeDesk,
  type OfficeDeskStatus,
  type OfficeHandoff,
  type OfficeRelayStatus,
} from '../api/client'
import { ApprovalCard } from '../components/ApprovalCard'
import { CHARACTER_PRESETS, type PipelineDeskId } from './factoryBridge'
import {
  friendlyAgentName,
  humanizeDeskStatus,
  humanizeStage,
  humanizeSummary,
  stripTechnicalIds,
} from './humanize'

interface AgentInspectorProps {
  agentName: string
  desk: OfficeDesk | null
  activeTicket: OfficeActiveTicket | null
  handoffs: OfficeHandoff[]
  approvals: Approval[]
  relay: OfficeRelayStatus | null
  showTechnicalDetails: boolean
  onToggleTechnicalDetails: () => void
  onClose: () => void
  onDecided: () => void
  initialTab?: 'activity' | 'brain'
}

function statusPill(status: OfficeDeskStatus) {
  const styles: Record<OfficeDeskStatus, string> = {
    trabalhando: 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/50',
    aguardando_revisao: 'bg-sky-500/15 text-sky-300 border-sky-500/40',
    devolvido: 'bg-amber-500/15 text-amber-300 border-amber-500/50',
    aguardando_aprovacao: 'bg-purple-500/15 text-purple-300 border-purple-500/40',
    livre: 'bg-slate-500/15 text-slate-300 border-slate-500/40',
  }
  const cls = styles[status] ?? styles.livre
  return (
    <span className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-medium rounded-full border ${cls}`}>
      {status === 'trabalhando' && (
        <span className="w-1.5 h-1.5 rounded-full bg-[#00FFA7] animate-pulse" />
      )}
      {humanizeDeskStatus(status)}
    </span>
  )
}

const BLOCK_LABELS: Record<string, string> = {
  persona: 'Quem sou (Persona)',
  foco_ceo: 'Foco que você pediu (CEO)',
  aprendizados: 'Aprendizados do dia',
  equipe: 'Consciência da Equipe',
}

const TRUST_LABELS: Record<string, { label: string; cls: string }> = {
  ceo_verified: { label: 'Verificado pelo CEO', cls: 'bg-[#00FFA7]/15 text-[#00FFA7] border-[#00FFA7]/40' },
  internal_tool: { label: 'Interno', cls: 'bg-sky-500/15 text-sky-300 border-sky-500/40' },
  untrusted_external: { label: 'Fonte externa', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/40' },
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  return date.toLocaleTimeString('pt-BR', { hour12: false })
}

export function AgentInspector({
  agentName,
  desk,
  activeTicket,
  handoffs,
  approvals,
  relay,
  showTechnicalDetails,
  onToggleTechnicalDetails,
  onClose,
  onDecided,
  initialTab,
}: AgentInspectorProps) {
  const navigate = useNavigate()
  const [tab, setTab] = useState<'activity' | 'brain'>(initialTab ?? 'activity')

  useEffect(() => {
    if (initialTab) setTab(initialTab)
  }, [initialTab, agentName])
  const [memoryData, setMemoryData] = useState<AgentMemoryResponse | null>(null)
  const [draftBlocks, setDraftBlocks] = useState<Record<string, string>>({})
  const [newFact, setNewFact] = useState('')
  const [memoryBusy, setMemoryBusy] = useState(false)
  const [memoryMsg, setMemoryMsg] = useState<string | null>(null)
  const [memoryErr, setMemoryErr] = useState<string | null>(null)

  const loadMemory = useCallback(async () => {
    setMemoryErr(null)
    try {
      const data = await apiClient.getAgentMemory(agentName)
      setMemoryData(data)
      const nextDraft: Record<string, string> = {}
      for (const blk of data.coreBlocks) {
        nextDraft[blk.blockKey] = blk.content
      }
      setDraftBlocks(nextDraft)
    } catch (err) {
      setMemoryErr(err instanceof Error ? err.message : 'Falha ao carregar cérebro do agente.')
    }
  }, [agentName])

  useEffect(() => {
    setMemoryMsg(null)
    setMemoryErr(null)
    void loadMemory()
  }, [loadMemory])

  const saveCoreMemory = async () => {
    if (!memoryData || memoryBusy) return
    setMemoryBusy(true)
    setMemoryErr(null)
    setMemoryMsg(null)
    try {
      const blocks = memoryData.coreBlocks
        .filter((b) => b.blockKey !== 'equipe')
        .map((b) => ({
          blockKey: b.blockKey,
          content: draftBlocks[b.blockKey] ?? b.content,
          readOnly: b.readOnly,
        }))
      const updated = await apiClient.updateAgentMemory(agentName, { blocks })
      setMemoryData(updated)
      const nextDraft: Record<string, string> = {}
      for (const blk of updated.coreBlocks) {
        nextDraft[blk.blockKey] = blk.content
      }
      setDraftBlocks(nextDraft)
      setMemoryMsg('Memória Nuclear salva!')
    } catch (err) {
      setMemoryErr(err instanceof Error ? err.message : 'Erro ao salvar memória.')
    } finally {
      setMemoryBusy(false)
    }
  }

  const toggleBlockReadOnly = async (blockKey: string, currentReadOnly: boolean) => {
    if (!memoryData || memoryBusy || blockKey === 'equipe') return
    setMemoryBusy(true)
    setMemoryErr(null)
    setMemoryMsg(null)
    try {
      const updated = await apiClient.updateAgentMemory(agentName, {
        blockKey,
        content: draftBlocks[blockKey],
        readOnly: !currentReadOnly,
      })
      setMemoryData(updated)
      const nextDraft: Record<string, string> = {}
      for (const blk of updated.coreBlocks) {
        nextDraft[blk.blockKey] = blk.content
      }
      setDraftBlocks(nextDraft)
      setMemoryMsg(
        !currentReadOnly
          ? `Bloco '${blockKey}' travado em somente leitura para o agente.`
          : `Bloco '${blockKey}' liberado para edição do agente.`,
      )
    } catch (err) {
      setMemoryErr(err instanceof Error ? err.message : 'Erro ao alternar bloqueio do bloco.')
    } finally {
      setMemoryBusy(false)
    }
  }

  const undoCoreBlock = async (blockKey: string) => {
    if (!memoryData || memoryBusy) return
    setMemoryBusy(true)
    setMemoryErr(null)
    setMemoryMsg(null)
    try {
      const updated = await apiClient.undoAgentMemoryBlock(agentName, blockKey)
      setMemoryData(updated)
      const nextDraft: Record<string, string> = {}
      for (const blk of updated.coreBlocks) {
        nextDraft[blk.blockKey] = blk.content
      }
      setDraftBlocks(nextDraft)
      setMemoryMsg(`Última edição de '${blockKey}' desfeita!`)
    } catch (err) {
      setMemoryErr(err instanceof Error ? err.message : 'Não há edição anterior para desfazer.')
    } finally {
      setMemoryBusy(false)
    }
  }

  const addCeoFact = async () => {
    const factText = newFact.trim()
    if (!factText || memoryBusy) return
    setMemoryBusy(true)
    setMemoryErr(null)
    setMemoryMsg(null)
    try {
      const updated = await apiClient.updateAgentMemory(agentName, {
        fact: factText,
        scope: agentName,
      })
      setMemoryData(updated)
      setNewFact('')
      setMemoryMsg('Fato verificado ensinado ao agente!')
    } catch (err) {
      setMemoryErr(err instanceof Error ? err.message : 'Erro ao gravar fato.')
    } finally {
      setMemoryBusy(false)
    }
  }

  const preset = CHARACTER_PRESETS[agentName as PipelineDeskId]
  const displayName = preset?.name ?? friendlyAgentName(agentName)
  const role = desk?.role || preset?.role || 'Especialista da equipe'
  const status: OfficeDeskStatus = desk?.status ?? 'livre'

  const agentHandoffs = handoffs
    .filter((h) => h.fromAgent === agentName || h.toAgent === agentName)
    .slice(0, 8)

  const agentApprovals = approvals.filter(
    (a) => a.agentName.toLowerCase() === agentName.toLowerCase(),
  )
  const otherApprovals = approvals.filter(
    (a) => a.agentName.toLowerCase() !== agentName.toLowerCase(),
  )

  const isTicketOwner = activeTicket?.currentAgent === agentName
  const hasStageError =
    desk?.stage === 'erro_controlado' ||
    (relay?.lastStatus === 'error' && (isTicketOwner || handoffs[0]?.fromAgent === agentName))

  const cleanTicketTitle = activeTicket ? stripTechnicalIds(activeTicket.title) : ''
  const cleanDeskTicket = desk?.ticketTitle ? stripTechnicalIds(desk.ticketTitle) : ''

  return (
    <aside className="w-full xl:w-[380px] shrink-0 rounded-xl bg-[#182230] border border-[#344054] flex flex-col max-h-[540px] overflow-hidden">
      {/* Cabeçalho */}
      <div className="px-4 py-3 border-b border-[#344054] flex items-start justify-between gap-3 bg-[#0C111D]/60">
        <div className="min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <span
              className="w-6 h-6 rounded-md flex items-center justify-center text-xs font-bold text-[#0C111D] shrink-0"
              style={{ backgroundColor: preset?.color ?? '#00FFA7' }}
            >
              {preset?.short ?? displayName.slice(0, 1).toUpperCase()}
            </span>
            <h2 className="text-base font-bold text-[#F9FAFB] truncate">{displayName}</h2>
            {statusPill(status)}
          </div>
          <p className="text-xs text-[#667085] mt-1">{role}</p>
        </div>
        <button
          type="button"
          onClick={onClose}
          title="Fechar inspetor"
          className="p-1 rounded-lg text-[#667085] hover:text-[#F9FAFB] hover:bg-[#1e2d3d] cursor-pointer"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      {/* Corpo com scroll */}
      <div className="flex-1 overflow-y-auto p-4 space-y-4">
        <button
          type="button"
          onClick={() => navigate(`/chat?agent=${encodeURIComponent(agentName)}`)}
          className="w-full inline-flex items-center justify-center gap-2 px-3 py-2 rounded-lg bg-[#00FFA7] text-[#0C111D] text-xs font-semibold hover:opacity-90 cursor-pointer"
        >
          <MessagesSquare className="w-3.5 h-3.5" />
          Conversar com este agente
        </button>

        {/* Abas Atividade / Cérebro do Agente */}
        <div className="grid grid-cols-2 gap-1 p-1 rounded-lg bg-[#0C111D] border border-[#344054]">
          <button
            type="button"
            onClick={() => setTab('activity')}
            className={`inline-flex items-center justify-center gap-1.5 py-1.5 rounded-md text-xs font-medium cursor-pointer ${
              tab === 'activity'
                ? 'bg-[#1a2744] text-[#00FFA7]'
                : 'text-[#98A2B3] hover:text-[#F9FAFB]'
            }`}
          >
            <Bot className="w-3.5 h-3.5" />
            Atividade
          </button>
          <button
            type="button"
            onClick={() => {
              setTab('brain')
              void loadMemory()
            }}
            className={`inline-flex items-center justify-center gap-1.5 py-1.5 rounded-md text-xs font-medium cursor-pointer ${
              tab === 'brain'
                ? 'bg-[#1a2744] text-[#00FFA7]'
                : 'text-[#98A2B3] hover:text-[#F9FAFB]'
            }`}
          >
            <BrainCircuit className="w-3.5 h-3.5" />
            Cérebro do Agente
          </button>
        </div>

        {tab === 'brain' ? (
          <div className="space-y-4 text-xs">
            {memoryErr && (
              <div className="p-2.5 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300">
                {memoryErr}
              </div>
            )}
            {memoryMsg && (
              <div className="p-2.5 rounded-lg bg-[#00FFA7]/10 border border-[#00FFA7]/40 text-[#00FFA7]">
                {memoryMsg}
              </div>
            )}

            {/* Memória Nuclear (estilo Letta) */}
            <div className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] space-y-3">
              <div className="flex items-center justify-between">
                <span className="uppercase tracking-wider font-semibold text-[#D0D5DD] inline-flex items-center gap-1.5">
                  <BrainCircuit className="w-3.5 h-3.5 text-[#00FFA7]" />
                  Memória Nuclear
                </span>
                <button
                  type="button"
                  disabled={memoryBusy || !memoryData}
                  onClick={() => void saveCoreMemory()}
                  className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-[#00FFA7] text-[#0C111D] font-semibold text-[11px] hover:opacity-90 disabled:opacity-40 cursor-pointer"
                >
                  <Save className="w-3 h-3" />
                  {memoryBusy ? 'Salvando...' : 'Salvar Memória'}
                </button>
              </div>
              {(memoryData?.coreBlocks ?? []).map((blk) => {
                const draftVal = draftBlocks[blk.blockKey] ?? blk.content
                const isEquipe = blk.blockKey === 'equipe'
                const charLimit = blk.charLimit ?? 1200
                const isReadOnly = Boolean(blk.readOnly || isEquipe)
                return (
                  <div key={blk.blockKey} className="space-y-1.5">
                    <div className="flex items-center justify-between gap-2 text-[11px] text-[#98A2B3]">
                      <span className="font-medium text-[#F9FAFB] inline-flex items-center gap-1.5 min-w-0 truncate">
                        {isReadOnly && <Lock className="w-3 h-3 text-amber-300 shrink-0" />}
                        <span className="truncate">{BLOCK_LABELS[blk.blockKey] ?? blk.blockKey}</span>
                      </span>
                      <div className="flex items-center gap-1.5 shrink-0">
                        <span className="text-[10px] font-mono text-[#667085]">
                          {draftVal.length}/{charLimit}
                        </span>
                        {blk.blockKey === 'foco_ceo' && (
                          <button
                            type="button"
                            disabled={memoryBusy}
                            onClick={() => void toggleBlockReadOnly(blk.blockKey, Boolean(blk.readOnly))}
                            title={isReadOnly ? 'Destravar foco para o agente' : 'Travar foco como somente leitura para o agente'}
                            className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[10px] cursor-pointer disabled:opacity-40 ${
                              isReadOnly
                                ? 'bg-amber-500/15 border-amber-500/40 text-amber-300'
                                : 'bg-[#182230] border-[#344054] text-[#98A2B3] hover:text-[#F9FAFB]'
                            }`}
                          >
                            {isReadOnly ? <Unlock className="w-2.5 h-2.5" /> : <Lock className="w-2.5 h-2.5" />}
                            {isReadOnly ? 'Travado' : 'Travar'}
                          </button>
                        )}
                        {!isEquipe && (
                          <button
                            type="button"
                            disabled={memoryBusy || !blk.canUndo}
                            onClick={() => void undoCoreBlock(blk.blockKey)}
                            title={blk.canUndo ? 'Desfazer última edição deste bloco' : 'Sem histórico anterior para desfazer'}
                            className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded border border-[#344054] bg-[#182230] text-[10px] text-[#D0D5DD] hover:border-[#00FFA7]/50 hover:text-[#00FFA7] disabled:opacity-35 cursor-pointer"
                          >
                            <Undo2 className="w-2.5 h-2.5" />
                            Desfazer edição
                          </button>
                        )}
                      </div>
                    </div>
                    {blk.description && (
                      <div className="text-[10px] text-[#667085] leading-snug">{blk.description}</div>
                    )}
                    <textarea
                      rows={isEquipe ? 3 : 2}
                      readOnly={isEquipe}
                      disabled={isEquipe}
                      maxLength={charLimit}
                      value={draftVal}
                      onChange={(e) =>
                        setDraftBlocks((prev) => ({ ...prev, [blk.blockKey]: e.target.value }))
                      }
                      className={`w-full px-2.5 py-1.5 rounded-md border text-xs focus:outline-none ${
                        isEquipe
                          ? 'bg-[#121926] border-[#344054]/60 text-[#98A2B3] cursor-not-allowed'
                          : 'bg-[#182230] border-[#344054] text-[#F9FAFB] focus:border-[#00FFA7]'
                      }`}
                    />
                    <div className="flex items-center justify-between text-[10px] text-[#667085]">
                      <span>{isEquipe ? 'Gerenciado pelo sistema (read_only)' : blk.isDefault ? 'padrão' : `por ${blk.updatedBy}`}</span>
                      {typeof blk.historyCount === 'number' && blk.historyCount > 0 && (
                        <span>{blk.historyCount} versão(ões) no histórico</span>
                      )}
                    </div>
                  </div>
                )
              })}
            </div>

            {/* Carteira Exclusiva de Skills */}
            <div className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] space-y-2">
              <div className="uppercase tracking-wider font-semibold text-[#D0D5DD] inline-flex items-center gap-1.5">
                <BookOpen className="w-3.5 h-3.5 text-[#00FFA7]" />
                Carteira de Skills ({memoryData?.skills.length ?? 0})
              </div>
              {(memoryData?.skills ?? []).length === 0 ? (
                <div className="text-[#667085]">Nenhuma skill vinculada ainda.</div>
              ) : (
                <div className="space-y-1.5">
                  {(memoryData?.skills ?? []).map((sk) => (
                    <div
                      key={sk.name}
                      className="p-2 rounded-md bg-[#182230] border border-[#344054] space-y-0.5"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-[11px] font-semibold text-[#F9FAFB] truncate">
                          {sk.name}
                        </span>
                        <div className="flex items-center gap-1 shrink-0">
                          {sk.evolved && (
                            <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300 text-[10px]">
                              <Sparkles className="w-2.5 h-2.5" /> evoluída
                            </span>
                          )}
                          {sk.lastScore !== null && (
                            <span className="font-mono text-[10px] text-[#00FFA7]">
                              {Math.round(sk.lastScore * 100)}%
                            </span>
                          )}
                        </div>
                      </div>
                      {sk.description && (
                        <div className="text-[11px] text-[#98A2B3] line-clamp-2">{sk.description}</div>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </div>

            {/* Fatos Verificados & Memória Temporal */}
            <div className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] space-y-2">
              <div className="uppercase tracking-wider font-semibold text-[#D0D5DD]">
                Fatos Ativos ({memoryData?.facts.length ?? 0})
              </div>
              <form
                onSubmit={(e) => {
                  e.preventDefault()
                  void addCeoFact()
                }}
                className="flex items-center gap-1.5"
              >
                <input
                  type="text"
                  value={newFact}
                  onChange={(e) => setNewFact(e.target.value)}
                  placeholder="Ensinar regra ou fato verificado..."
                  className="flex-1 px-2.5 py-1.5 rounded-md bg-[#182230] border border-[#344054] text-xs text-[#F9FAFB] placeholder-[#667085] focus:outline-none focus:border-[#00FFA7]"
                />
                <button
                  type="submit"
                  disabled={!newFact.trim() || memoryBusy}
                  className="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-md bg-[#1a2744] border border-[#00FFA7]/40 text-[#00FFA7] text-[11px] font-semibold disabled:opacity-40 cursor-pointer"
                >
                  <Plus className="w-3 h-3" /> Ensinar
                </button>
              </form>
              {(memoryData?.facts ?? []).slice(0, 6).map((fact) => {
                const badge = TRUST_LABELS[fact.trustLevel] ?? TRUST_LABELS.internal_tool
                return (
                  <div key={fact.id} className="p-2 rounded bg-[#182230] border border-[#344054] space-y-1">
                    <div className="flex items-center justify-between gap-2">
                      <span className={`px-1.5 py-0.5 rounded border text-[10px] ${badge.cls}`}>
                        {badge.label}
                      </span>
                      <span className="text-[10px] text-[#667085]">{fact.agentScope}</span>
                    </div>
                    <div className="text-[#F9FAFB] break-words">{fact.fact}</div>
                  </div>
                )
              })}
            </div>
          </div>
        ) : (
          <>
            {/* Situação atual */}
        <div className="p-2.5 rounded-lg bg-[#0C111D] border border-[#344054] flex items-center justify-between gap-2 text-xs">
          <div className="min-w-0">
            <div className="text-[#667085] flex items-center gap-1">
              <Bot className="w-3.5 h-3.5" /> Momento atual
            </div>
            <div className="text-[#F9FAFB] font-medium truncate mt-0.5">
              {humanizeStage(desk?.stage)} • {formatTime(desk?.updatedAt)}
            </div>
          </div>
          <button
            type="button"
            onClick={onToggleTechnicalDetails}
            className={`inline-flex items-center gap-1 px-2 py-1 rounded border text-[11px] shrink-0 cursor-pointer ${
              showTechnicalDetails
                ? 'bg-[#1a2744] border-[#00FFA7]/40 text-[#00FFA7]'
                : 'bg-[#182230] border-[#344054] text-[#667085] hover:text-[#D0D5DD]'
            }`}
          >
            <Code2 className="w-3 h-3" />
            Detalhes técnicos
          </button>
        </div>

        {showTechnicalDetails && (
          <div className="grid grid-cols-2 gap-2 text-xs">
            <div className="p-2 rounded-lg bg-[#0C111D] border border-[#344054]">
              <div className="flex items-center gap-1 text-[#667085] mb-0.5">
                <Cpu className="w-3 h-3" /> Modelo
              </div>
              <div className="font-mono text-[#00FFA7] truncate">
                {desk?.modelAlias || 'dinâmico'}
              </div>
            </div>
            <div className="p-2 rounded-lg bg-[#0C111D] border border-[#344054]">
              <div className="text-[#667085] mb-0.5">Estágio bruto</div>
              <div className="font-mono text-[#D0D5DD] truncate">{desk?.stage || 'livre'}</div>
            </div>
          </div>
        )}

        {desk?.contextPressure && (
          <div
            className={`p-2.5 rounded-lg border text-xs space-y-1.5 ${
              desk.contextPressure.thresholdState === 'critical'
                ? 'bg-red-500/10 border-red-500/40 text-red-200'
                : desk.contextPressure.thresholdState === 'warn'
                  ? 'bg-amber-500/10 border-amber-500/40 text-amber-200'
                  : 'bg-[#0C111D] border-[#344054] text-[#D0D5DD]'
            }`}
          >
            <div className="flex items-center justify-between gap-2">
              <span className="text-[11px] uppercase tracking-wider font-semibold">
                Pressão de Contexto
              </span>
              <span className="font-mono text-[11px] font-semibold">
                {desk.contextPressure.usagePercent.toFixed(1)}% · {desk.contextPressure.paceLabel}
              </span>
            </div>
            <div className="w-full h-1.5 rounded-full bg-[#182230] overflow-hidden">
              <div
                className={`h-full transition-all ${
                  desk.contextPressure.thresholdState === 'critical'
                    ? 'bg-red-400'
                    : desk.contextPressure.thresholdState === 'warn'
                      ? 'bg-amber-400'
                      : 'bg-[#00FFA7]'
                }`}
                style={{ width: `${Math.min(100, Math.max(2, desk.contextPressure.usagePercent))}%` }}
              />
            </div>
            <div className="text-[11px] opacity-80 font-mono">
              {desk.contextPressure.usedTokens.toLocaleString('pt-BR')} /{' '}
              {desk.contextPressure.contextWindowTokens.toLocaleString('pt-BR')} tokens (última 1h)
            </div>
          </div>
        )}

        {typeof desk?.trustScore === 'number' && (
          <div className="p-2.5 rounded-lg bg-[#0C111D] border border-[#344054] text-xs space-y-1.5">
            <div className="flex items-center justify-between gap-2">
              <span className="inline-flex items-center gap-1 text-[11px] uppercase tracking-wider font-semibold text-[#D0D5DD]">
                <ShieldCheck className="w-3.5 h-3.5 text-[#00FFA7]" />
                Confiança do Especialista
              </span>
              <span
                className={`font-mono text-[11px] font-bold ${
                  desk.trustScore >= 0.9
                    ? 'text-[#00FFA7]'
                    : desk.trustScore >= 0.7
                      ? 'text-sky-300'
                      : 'text-amber-300'
                }`}
              >
                {Math.round(desk.trustScore * 100)}%
              </span>
            </div>
            <div className="w-full h-1.5 rounded-full bg-[#182230] overflow-hidden">
              <div
                className={`h-full transition-all ${
                  desk.trustScore >= 0.9
                    ? 'bg-[#00FFA7]'
                    : desk.trustScore >= 0.7
                      ? 'bg-sky-400'
                      : 'bg-amber-400'
                }`}
                style={{ width: `${Math.min(100, Math.max(4, Math.round(desk.trustScore * 100)))}%` }}
              />
            </div>
          </div>
        )}

        {/* Erro de ciclo, se aplicável */}
        {hasStageError && (relay?.lastError || desk?.lastHandoffSummary) && (
          <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/40 text-red-200 text-xs flex items-start gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5 text-red-400" />
            <div className="break-words space-y-1">
              <div className="font-semibold text-red-100">Atenção neste agente</div>
              <div>
                {showTechnicalDetails
                  ? relay?.lastError || desk?.lastHandoffSummary
                  : humanizeSummary(relay?.lastError || desk?.lastHandoffSummary, 'erro_controlado')}
              </div>
            </div>
          </div>
        )}

        {/* Tarefa atual */}
        <div className="p-3 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1.5">
          <div className="flex items-center justify-between text-xs text-[#667085]">
            <span className="inline-flex items-center gap-1.5 uppercase tracking-wider font-medium">
              <Ticket className="w-3.5 h-3.5 text-[#00FFA7]" />
              {isTicketOwner ? 'Tarefa em Andamento' : 'Último Assunto'}
            </span>
            {isTicketOwner && activeTicket && activeTicket.reviewReturns > 0 && (
              <span className="inline-flex items-center gap-1 text-amber-300 font-medium">
                <RotateCcw className="w-3 h-3" /> {activeTicket.reviewReturns} ajuste(s)
              </span>
            )}
          </div>
          {isTicketOwner && activeTicket ? (
            <>
              <div className="text-sm font-semibold text-[#F9FAFB]">
                {cleanTicketTitle || activeTicket.title}
              </div>
              <div className="text-xs text-[#D0D5DD]">
                Etapa: {humanizeStage(activeTicket.stage)}
              </div>
              {showTechnicalDetails && (
                <div className="text-[11px] font-mono text-[#667085]">
                  {activeTicket.id} • {activeTicket.stage || '—'}
                  {activeTicket.track ? ` • ${activeTicket.track}` : ''}
                </div>
              )}
            </>
          ) : cleanDeskTicket ? (
            <>
              <div className="text-sm font-medium text-[#F9FAFB]">{cleanDeskTicket}</div>
              <div className="text-xs text-[#D0D5DD]">
                {showTechnicalDetails
                  ? desk?.lastHandoffSummary
                  : humanizeSummary(desk?.lastHandoffSummary, desk?.stage)}
              </div>
              {showTechnicalDetails && desk?.ticketId && (
                <div className="text-[11px] font-mono text-[#667085]">{desk.ticketId}</div>
              )}
            </>
          ) : (
            <div className="text-xs text-[#667085]">
              {humanizeSummary(desk?.lastHandoffSummary, desk?.stage)}
            </div>
          )}
        </div>

        {/* Aprovações pendentes */}
        {(agentApprovals.length > 0 || otherApprovals.length > 0) && (
          <div className="space-y-2">
            <div className="flex items-center gap-1.5 text-xs uppercase tracking-wider text-purple-300 font-semibold">
              <ShieldCheck className="w-4 h-4" />
              Esperando seu OK ({agentApprovals.length || approvals.length})
            </div>
            {(agentApprovals.length > 0 ? agentApprovals : otherApprovals).map((item) => (
              <ApprovalCard key={item.id} approval={item} onDecided={onDecided} />
            ))}
          </div>
        )}

        {/* Últimas passagens deste agente */}
        <div className="space-y-2">
          <div className="text-xs uppercase tracking-wider text-[#667085] font-medium">
            Movimentações Recentes ({agentHandoffs.length})
          </div>
          {agentHandoffs.length === 0 ? (
            <div className="text-xs text-[#667085] p-3 rounded-lg bg-[#0C111D] border border-[#344054]">
              Nenhuma movimentação recente para {displayName}.
            </div>
          ) : (
            <div className="space-y-2">
              {agentHandoffs.map((h) => (
                <div
                  key={h.id}
                  className="p-2.5 rounded-lg bg-[#0C111D] border border-[#344054] space-y-1 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 font-medium truncate">
                      <span className="text-[#D0D5DD]">{friendlyAgentName(h.fromAgent)}</span>
                      <ArrowRight className="w-3 h-3 text-[#00FFA7] shrink-0" />
                      <span className="text-[#00FFA7]">{friendlyAgentName(h.toAgent)}</span>
                    </div>
                    <span className="font-mono text-[10px] text-[#667085] shrink-0">
                      {formatTime(h.createdAt)}
                    </span>
                  </div>
                  <div className="text-[#F9FAFB] break-words">
                    {showTechnicalDetails ? h.summary : humanizeSummary(h.summary, h.stage)}
                  </div>
                  <div className="text-[11px] text-[#667085] truncate">
                    {stripTechnicalIds(h.ticketTitle)}
                    {showTechnicalDetails ? ` • ${h.ticketId} • ${h.stage}` : ''}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
          </>
        )}
      </div>
    </aside>
  )
}

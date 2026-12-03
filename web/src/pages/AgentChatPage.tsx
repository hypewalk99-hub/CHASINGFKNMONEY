import { useEffect, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Send, Square } from 'lucide-react'
import {
  ApiError,
  apiClient,
  streamChat,
  type AgentSummary,
  type Approval,
  type ChatStreamEvent,
} from '../api/client'
import { ApprovalCard } from '../components/ApprovalCard'
import { ToolCallCard } from '../components/ToolCallCard'

type ChatItem =
  | { kind: 'user'; id: string; text: string }
  | { kind: 'agent'; id: string; text: string }
  | { kind: 'tool'; id: string; callId: string; toolName: string; args: unknown; result?: unknown; hasResult: boolean }
  | { kind: 'approval'; id: string; approvalId: string; toolName: string; summary: string; payload: unknown }
  | { kind: 'error'; id: string; text: string }

let counter = 0
const nextId = () => `i${++counter}`

const AGENT_PARAM_MAP: Record<string, string> = {
  triagem: 'triage',
  triage: 'triage',
  pesquisador: 'research',
  research: 'research',
  revisor: 'reviewer',
  reviewer: 'reviewer',
  estudioso: 'estudioso',
  coder: 'coder',
  evolution: 'evolution',
  'agent-factory': 'agent-factory',
  scheduler: 'scheduler',
}

const AGENT_FRIENDLY_LABELS: Record<string, string> = {
  estudioso: 'Estudioso',
  triage: 'Triagem',
  research: 'Pesquisador',
  coder: 'Coder',
  evolution: 'Evolution',
  reviewer: 'Revisor',
  'agent-factory': 'Fábrica de Agentes',
  scheduler: 'Agendador',
}

function normalizeAgentOption(raw: string | null): string {
  if (!raw) return ''
  const key = raw.trim().toLowerCase()
  return AGENT_PARAM_MAP[key] ?? raw.trim()
}

export function AgentChatPage() {
  const [params] = useSearchParams()
  const requestedAgent = normalizeAgentOption(params.get('agent'))
  const [agents, setAgents] = useState<AgentSummary[]>([])
  const [agentName, setAgentName] = useState(() => requestedAgent)
  const [sessionId, setSessionId] = useState<string | undefined>(undefined)
  const [items, setItems] = useState<ChatItem[]>([])
  const [input, setInput] = useState('')
  const [streaming, setStreaming] = useState(false)
  const [pending, setPending] = useState<Approval[]>([])
  const abortRef = useRef<AbortController | null>(null)
  const bottomRef = useRef<HTMLDivElement | null>(null)

  const loadPending = async () => {
    try {
      const res = await apiClient.getApprovals('pending')
      setPending(res.approvals)
    } catch {
      setPending([])
    }
  }

  useEffect(() => {
    apiClient
      .getAgents()
      .then((res) => {
        setAgents(res.agents)
        if (res.agents.length > 0) {
          setAgentName((cur) => {
            if (requestedAgent && res.agents.some((a) => a.name === requestedAgent)) {
              return requestedAgent
            }
            if (cur && res.agents.some((a) => a.name === cur)) return cur
            return res.agents[0].name
          })
        }
      })
      .catch((err) =>
        setItems((prev) => [
          ...prev,
          { kind: 'error', id: nextId(), text: err instanceof Error ? err.message : 'Falha ao listar agentes.' },
        ]),
      )
    void loadPending()
  }, [requestedAgent])

  useEffect(() => {
    if (requestedAgent && agents.some((a) => a.name === requestedAgent)) {
      setAgentName((cur) => {
        if (cur !== requestedAgent) {
          setSessionId(undefined)
          setItems([])
          return requestedAgent
        }
        return cur
      })
    }
  }, [requestedAgent, agents])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [items])

  const handleEvent = (event: ChatStreamEvent) => {
    switch (event.type) {
      case 'session':
        setSessionId(event.sessionId)
        break
      case 'message':
        setItems((prev) => {
          const last = prev[prev.length - 1]
          if (last && last.kind === 'agent' && event.partial) {
            return [...prev.slice(0, -1), { ...last, text: last.text + event.text }]
          }
          if (last && last.kind === 'agent' && !event.partial && last.id.startsWith('p')) {
            return [...prev.slice(0, -1), { ...last, id: nextId(), text: event.text }]
          }
          return [...prev, { kind: 'agent', id: event.partial ? `p${nextId()}` : nextId(), text: event.text }]
        })
        break
      case 'tool_call':
        setItems((prev) => [
          ...prev,
          { kind: 'tool', id: nextId(), callId: event.callId, toolName: event.toolName, args: event.args, hasResult: false },
        ])
        break
      case 'tool_result':
        setItems((prev) =>
          prev.map((it) =>
            it.kind === 'tool' && it.callId === event.callId
              ? { ...it, result: event.result, hasResult: true }
              : it,
          ),
        )
        break
      case 'needs_approval':
        setItems((prev) => [
          ...prev,
          {
            kind: 'approval',
            id: nextId(),
            approvalId: event.approvalId,
            toolName: event.toolName,
            summary: event.summary,
            payload: event.payload,
          },
        ])
        void loadPending()
        break
      case 'error':
        setItems((prev) => [...prev, { kind: 'error', id: nextId(), text: `${event.code}: ${event.detail}` }])
        break
      case 'done':
        setSessionId(event.sessionId)
        break
    }
  }

  const send = async () => {
    const message = input.trim()
    if (!message || !agentName || streaming) return
    setInput('')
    setItems((prev) => [...prev, { kind: 'user', id: nextId(), text: message }])
    setStreaming(true)
    const controller = new AbortController()
    abortRef.current = controller
    try {
      await streamChat({ sessionId, agentName, message }, handleEvent, controller.signal)
    } catch (err) {
      if (!(err instanceof DOMException && err.name === 'AbortError')) {
        const text =
          err instanceof ApiError
            ? err.status === 401
              ? `Não autorizado (${err.code}): token local ausente ou expirado.`
              : `${err.message} (${err.code})`
            : err instanceof Error
              ? err.message
              : 'Falha no streaming.'
        setItems((prev) => [...prev, { kind: 'error', id: nextId(), text }])
      }
    } finally {
      setStreaming(false)
      abortRef.current = null
    }
  }

  const stop = () => abortRef.current?.abort()
  const showPendingPanel = params.get('approvals') === 'pending' || pending.length > 0

  return (
    <div className="space-y-4 h-full flex flex-col">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold">Chat</h1>
          <p className="text-sm text-[#667085]">
            Converse com um agente em tempo real (SSE) e aprove pausas <code>RequestInput</code>.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={agentName}
            onChange={(e) => {
              setAgentName(e.target.value)
              setSessionId(undefined)
              setItems([])
            }}
            className="px-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm focus:outline-none focus:border-[#00FFA7]"
          >
            {agents.map((a) => (
              <option key={a.name} value={a.name}>
                {AGENT_FRIENDLY_LABELS[a.name] ? `${AGENT_FRIENDLY_LABELS[a.name]} (${a.name})` : a.name}
              </option>
            ))}
          </select>
          <button
            onClick={() => {
              setSessionId(undefined)
              setItems([])
            }}
            className="px-3 py-2 rounded-lg bg-[#182230] border border-[#344054] text-sm hover:bg-[#1e2d3d] cursor-pointer"
          >
            Nova conversa
          </button>
        </div>
      </div>

      {showPendingPanel && pending.length > 0 && (
        <section className="space-y-2">
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-sm font-semibold text-amber-300">
              Aprovações pendentes ({pending.length})
            </h2>
            {pending.length > 1 && (
              <button
                type="button"
                onClick={() => {
                  void apiClient
                    .rejectAllPendingApprovals('Limpeza em lote pelo painel.')
                    .then(() => loadPending())
                }}
                className="px-2.5 py-1 rounded-md bg-red-500/15 border border-red-500/40 text-red-300 text-xs hover:bg-red-500/25 cursor-pointer"
              >
                Rejeitar todas ({pending.length})
              </button>
            )}
          </div>
          {pending.map((ap) => (
            <ApprovalCard key={ap.id} approval={ap} onDecided={() => void loadPending()} />
          ))}
        </section>
      )}

      <div className="flex-1 min-h-[40vh] max-h-[60vh] overflow-y-auto rounded-xl bg-[#182230] border border-[#344054] p-4 space-y-3">
        {items.length === 0 && (
          <div className="text-sm text-[#667085] text-center py-10">
            Envie uma mensagem para {agentName || 'um agente'} para iniciar.
          </div>
        )}
        {items.map((it) => {
          if (it.kind === 'user')
            return (
              <div key={it.id} className="flex justify-end">
                <div className="max-w-[80%] px-3.5 py-2 rounded-xl bg-[#1a2744] border border-[#00FFA7]/30 text-sm whitespace-pre-wrap">
                  {it.text}
                </div>
              </div>
            )
          if (it.kind === 'agent')
            return (
              <div key={it.id} className="flex justify-start">
                <div className="max-w-[80%] px-3.5 py-2 rounded-xl bg-[#0C111D] border border-[#344054] text-sm whitespace-pre-wrap">
                  {it.text}
                </div>
              </div>
            )
          if (it.kind === 'tool')
            return (
              <ToolCallCard
                key={it.id}
                toolName={it.toolName}
                args={it.args}
                result={it.result}
                hasResult={it.hasResult}
              />
            )
          if (it.kind === 'approval')
            return (
              <ApprovalCard
                key={it.id}
                approval={{
                  id: it.approvalId,
                  toolName: it.toolName,
                  summary: it.summary,
                  payload: it.payload,
                  agentName,
                }}
                onDecided={() => void loadPending()}
              />
            )
          return (
            <div key={it.id} className="p-3 rounded-lg bg-red-500/10 border border-red-500/40 text-red-300 text-sm">
              {it.text}
            </div>
          )
        })}
        <div ref={bottomRef} />
      </div>

      <form
        onSubmit={(e) => {
          e.preventDefault()
          void send()
        }}
        className="flex gap-2"
      >
        <input
          value={input}
          onChange={(e) => setInput(e.target.value)}
          placeholder={`Mensagem para ${agentName || 'o agente'}...`}
          disabled={streaming}
          className="flex-1 px-4 py-2.5 rounded-lg bg-[#182230] border border-[#344054] text-sm focus:outline-none focus:border-[#00FFA7] disabled:opacity-60"
        />
        {streaming ? (
          <button
            type="button"
            onClick={stop}
            className="flex items-center gap-1.5 px-4 py-2.5 rounded-lg bg-red-500/15 border border-red-500/40 text-red-300 text-sm font-semibold cursor-pointer"
          >
            <Square className="w-4 h-4" /> Parar
          </button>
        ) : (
          <button
            type="submit"
            disabled={!input.trim() || !agentName}
            className="flex items-center gap-1.5 px-4 py-2.5 rounded-lg bg-[#00FFA7] text-[#0C111D] text-sm font-semibold disabled:opacity-50 cursor-pointer"
          >
            <Send className="w-4 h-4" /> Enviar
          </button>
        )}
      </form>
    </div>
  )
}

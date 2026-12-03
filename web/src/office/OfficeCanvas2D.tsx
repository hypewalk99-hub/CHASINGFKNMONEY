import { useEffect, useRef, useState } from 'react'
import { Maximize2, Moon, Sun, SunMoon, ZoomIn, ZoomOut } from 'lucide-react'
import type {
  Approval,
  OfficeActiveTicket,
  OfficeDesk,
  OfficeHandoff,
  OfficeRelayStatus,
} from '../api/client'
import { SoundBoard } from './audio/board'
import { DEFAULT_SOUND_SETTINGS } from './audio/scheduler'
import { buildOfficeSnapshot, CHARACTER_PRESETS, OFFICE_PIPELINE_DESKS, type PipelineDeskId } from './factoryBridge'
import { formatRelativeSeconds } from './humanize'
import type { AgentInfo, OfficeSnapshot } from './shared/types'
import { createOfficeWorld, type DaylightMode, type OfficeWorldApi } from './world'

interface OfficeCanvas2DProps {
  desks: OfficeDesk[]
  handoffs: OfficeHandoff[]
  activeTicket: OfficeActiveTicket | null
  relay: OfficeRelayStatus | null
  approvals: Approval[]
  selectedAgent: string | null
  onSelectAgent: (agentName: string | null) => void
  soundEnabled: boolean
  notificationsEnabled: boolean
  streamError?: string | null
  daylightMode: DaylightMode
  onDaylightModeChange: (mode: DaylightMode) => void
  paused?: boolean
}

export function OfficeCanvas2D({
  desks,
  handoffs,
  activeTicket,
  relay,
  approvals,
  selectedAgent,
  onSelectAgent,
  soundEnabled,
  notificationsEnabled,
  streamError,
  daylightMode,
  onDaylightModeChange,
  paused = false,
}: OfficeCanvas2DProps) {
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const worldRef = useRef<OfficeWorldApi | null>(null)
  const soundBoardRef = useRef<SoundBoard | null>(null)
  const revRef = useRef(0)
  const prevWaitingRef = useRef<Set<string>>(new Set())
  const prevCyclesRef = useRef<number | null>(null)
  const latestSnapshotRef = useRef<OfficeSnapshot | null>(null)
  const hoveredIdRef = useRef<string | null>(null)
  const [hoverTip, setHoverTip] = useState<{ agent: AgentInfo; x: number; y: number } | null>(null)
  const onSelectRef = useRef(onSelectAgent)
  onSelectRef.current = onSelectAgent

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return

    const board = new SoundBoard()
    board.configure(soundEnabled, DEFAULT_SOUND_SETTINGS)
    soundBoardRef.current = board

    const world = createOfficeWorld(canvas, {
      showNames: true,
      bubbles: 'important',
      liveliness: 'lively',
      dayNight: daylightMode !== 'day',
      daylight: daylightMode,
      theme: 'none',
      paused,
    })
    worldRef.current = world

    const offSelect = world.onSelect((sel) => {
      onSelectRef.current(sel?.type === 'agent' ? sel.id : null)
    })

    let hoverRaf = 0
    const syncHoverPos = () => {
      const id = hoveredIdRef.current
      if (!id) {
        setHoverTip(null)
        return
      }
      const agent = latestSnapshotRef.current?.agents.find((a) => a.id === id)
      const pos = world.screenPositionOf(id)
      if (agent && pos) {
        setHoverTip({ agent, x: pos.x, y: pos.y })
      } else {
        setHoverTip(null)
      }
      hoverRaf = requestAnimationFrame(syncHoverPos)
    }

    const offHover = world.onHover((id) => {
      hoveredIdRef.current = id
      cancelAnimationFrame(hoverRaf)
      if (id) syncHoverPos()
      else setHoverTip(null)
    })

    const offSound = world.onSound?.((cue) => {
      board.play(cue.kind, cue)
    })

    const unlockAudio = () => {
      void board.unlock()
    }
    canvas.addEventListener('pointerdown', unlockAudio, { passive: true })

    return () => {
      cancelAnimationFrame(hoverRaf)
      canvas.removeEventListener('pointerdown', unlockAudio)
      offSound?.()
      offHover()
      offSelect()
      world.destroy()
      worldRef.current = null
      soundBoardRef.current = null
    }
    // Inicializa uma única vez ao montar o canvas
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const board = soundBoardRef.current
    if (!board) return
    board.configure(soundEnabled, DEFAULT_SOUND_SETTINGS)
    if (soundEnabled) void board.unlock()
  }, [soundEnabled])

  useEffect(() => {
    worldRef.current?.setOptions({
      dayNight: daylightMode !== 'day',
      daylight: daylightMode,
      paused,
    })
  }, [daylightMode, paused])

  useEffect(() => {
    const world = worldRef.current
    if (!world) return
    const currentSel = world.getSelection()
    const currentId = currentSel?.type === 'agent' ? currentSel.id : null
    if (selectedAgent !== currentId) {
      world.select(selectedAgent ? { type: 'agent', id: selectedAgent } : null, {
        focus: Boolean(selectedAgent),
      })
    }
  }, [selectedAgent])

  useEffect(() => {
    const world = worldRef.current
    if (!world) return
    revRef.current += 1
    const snapshot = buildOfficeSnapshot({
      desks,
      handoffs,
      activeTicket,
      relay,
      approvals,
      streamError,
      paused,
      rev: revRef.current,
    })
    latestSnapshotRef.current = snapshot
    world.applySnapshot(snapshot)

    // Detecta novos agentes aguardando aprovação para chime + notificação opcional
    const waitingNow = new Set(
      snapshot.agents.filter((a) => a.status === 'waiting').map((a) => a.id),
    )
    const newlyWaiting = [...waitingNow].filter((id) => !prevWaitingRef.current.has(id))
    prevWaitingRef.current = waitingNow

    if (newlyWaiting.length > 0) {
      if (soundEnabled) {
        soundBoardRef.current?.play('chime', { gain: 0.9 })
      }
      if (
        notificationsEnabled &&
        typeof Notification !== 'undefined' &&
        Notification.permission === 'granted'
      ) {
        const who = snapshot.agents.find((a) => a.id === newlyWaiting[0])
        try {
          new Notification('Holding Cockpit — Aprovação necessária', {
            body: who
              ? `${who.name}: ${who.waitingFor || 'Aguardando sua decisão.'}`
              : 'Um agente aguarda sua aprovação no Escritório.',
          })
        } catch {
          // Navegador pode restringir Notification em contextos específicos
        }
      }
    }

    // Celebração sutil quando um ciclo conclui sem erro
    const completed = relay?.cyclesCompleted ?? 0
    if (
      prevCyclesRef.current !== null &&
      completed > prevCyclesRef.current &&
      relay?.lastStatus !== 'error'
    ) {
      const winner =
        handoffs[0]?.fromAgent &&
        (OFFICE_PIPELINE_DESKS as readonly string[]).includes(handoffs[0].fromAgent)
          ? handoffs[0].fromAgent
          : 'revisor'
      world.celebrateAgent(winner)
      if (soundEnabled) soundBoardRef.current?.play('pop', { gain: 0.7 })
    }
    prevCyclesRef.current = completed
  }, [desks, handoffs, activeTicket, relay, approvals, streamError, paused, soundEnabled, notificationsEnabled])

  const cycleDaylight = () => {
    const order: DaylightMode[] = ['auto', 'day', 'night']
    const next = order[(order.indexOf(daylightMode) + 1) % order.length]
    onDaylightModeChange(next)
  }

  return (
    <div className="relative w-full h-[540px] rounded-xl overflow-hidden border border-[#344054] bg-[#0C111D] select-none">
      <canvas ref={canvasRef} className="w-full h-full block" />

      {/* HoverTip flutuante sobre o boneco sob o cursor */}
      {hoverTip && (() => {
        const a = hoverTip.agent
        const preset = CHARACTER_PRESETS[a.id as PipelineDeskId]
        const statusText =
          a.status === 'waiting'
            ? `Esperando seu OK${a.waitingFor ? `: ${a.waitingFor}` : ''}`
            : a.status === 'working'
              ? 'Trabalhando agora'
              : a.status === 'shell'
                ? 'Em revisão'
                : paused
                  ? 'Pausado'
                  : 'Pronto para próxima'
        const taskText = a.activity?.text || a.title || preset?.role || ''
        const canvasW = canvasRef.current?.clientWidth || 720
        const clampedX = Math.max(120, Math.min(canvasW - 120, hoverTip.x))
        const showBelow = hoverTip.y < 95
        const clampedY = showBelow ? hoverTip.y + 38 : Math.max(8, hoverTip.y - 10)
        return (
          <div
            className="pointer-events-none absolute z-20 w-56 rounded-lg border border-[#344054] bg-[#0C111D]/95 px-2.5 py-2 text-xs shadow-xl backdrop-blur-sm"
            style={{
              left: `${clampedX}px`,
              top: `${clampedY}px`,
              transform: showBelow ? 'translate(-50%, 0)' : 'translate(-50%, -100%)',
            }}
          >
            <div className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 min-w-0">
                <span
                  className="w-2 h-2 rounded-full shrink-0"
                  style={{ backgroundColor: preset?.color || '#00FFA7' }}
                />
                <span className="font-semibold text-[#F9FAFB] truncate">{a.name}</span>
              </div>
              <span className="font-mono text-[10px] text-[#98A2B3] shrink-0">
                {formatRelativeSeconds(a.statusSince)}
              </span>
            </div>
            <div className="text-[11px] font-medium text-[#00FFA7] mt-0.5 truncate">{statusText}</div>
            {taskText && (
              <div className="text-[11px] text-[#D0D5DD] line-clamp-2 mt-0.5 leading-snug">{taskText}</div>
            )}
          </div>
        )
      })()}

      {/* Controles de câmera e iluminação */}
      <div className="absolute bottom-3 right-3 flex items-center gap-1.5 bg-[#0C111D]/85 backdrop-blur-sm border border-[#344054] rounded-lg p-1 shadow-lg">
        <button
          type="button"
          onClick={() => worldRef.current?.zoomBy(1.35)}
          title="Aproximar (+)"
          className="p-1.5 rounded text-[#D0D5DD] hover:bg-[#1e2d3d] hover:text-[#F9FAFB] cursor-pointer"
        >
          <ZoomIn className="w-4 h-4" />
        </button>
        <button
          type="button"
          onClick={() => worldRef.current?.zoomBy(0.74)}
          title="Afastar (-)"
          className="p-1.5 rounded text-[#D0D5DD] hover:bg-[#1e2d3d] hover:text-[#F9FAFB] cursor-pointer"
        >
          <ZoomOut className="w-4 h-4" />
        </button>
        <button
          type="button"
          onClick={() => worldRef.current?.overview()}
          title="Enquadrar escritório (0)"
          className="p-1.5 rounded text-[#D0D5DD] hover:bg-[#1e2d3d] hover:text-[#F9FAFB] cursor-pointer"
        >
          <Maximize2 className="w-4 h-4" />
        </button>
        <div className="w-px h-4 bg-[#344054]" />
        <button
          type="button"
          onClick={cycleDaylight}
          title={`Iluminação: ${daylightMode === 'auto' ? 'Automática' : daylightMode === 'day' ? 'Sempre dia' : 'Sempre noite'}`}
          className="flex items-center gap-1 px-2 py-1 rounded text-xs text-[#D0D5DD] hover:bg-[#1e2d3d] hover:text-[#F9FAFB] cursor-pointer"
        >
          {daylightMode === 'day' ? (
            <Sun className="w-3.5 h-3.5 text-amber-300" />
          ) : daylightMode === 'night' ? (
            <Moon className="w-3.5 h-3.5 text-sky-300" />
          ) : (
            <SunMoon className="w-3.5 h-3.5 text-[#00FFA7]" />
          )}
          <span className="hidden sm:inline">
            {daylightMode === 'auto' ? 'Auto' : daylightMode === 'day' ? 'Dia' : 'Noite'}
          </span>
        </button>
      </div>

      {/* Legenda compacta */}
      <div className="absolute bottom-3 left-3 hidden sm:flex flex-wrap items-center gap-2.5 bg-[#0C111D]/85 backdrop-blur-sm border border-[#344054] rounded-lg px-2.5 py-1.5 text-[11px] text-[#D0D5DD]">
        <span className="inline-flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-[#00FFA7]" /> Trabalhando
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-[#ffcf4a]" /> Aprovação
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-sky-400" /> Revisão
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-amber-500" /> Devolvido
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-red-500" /> Erro
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="w-2 h-2 rounded-full bg-slate-400" /> Livre (lounge/copa)
        </span>
      </div>
    </div>
  )
}

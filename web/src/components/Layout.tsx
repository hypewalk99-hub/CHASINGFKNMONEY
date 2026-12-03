import { useEffect, useState, type ReactNode } from 'react'
import { NavLink, useLocation } from 'react-router-dom'
import {
  Activity,
  Bot,
  BookOpen,
  BrainCircuit,
  Building2,
  ChevronDown,
  ChevronRight,
  Coins,
  FolderCode,
  HeartPulse,
  KanbanSquare,
  MessagesSquare,
  ShieldCheck,
  Wrench,
} from 'lucide-react'
import { PendingApprovalsPill } from './PendingApprovalsPill'

interface LayoutProps {
  operatorName: string
  children: ReactNode
}

const mainNavItems = [
  { to: '/', label: 'Escritório', icon: Building2, end: true },
  { to: '/chat', label: 'Chat', icon: MessagesSquare, end: false },
  { to: '/tasks', label: 'Tarefas', icon: KanbanSquare, end: false },
  { to: '/agents', label: 'Agentes', icon: Bot, end: false },
  { to: '/costs', label: 'Custos & Cotas', icon: Coins, end: false },
]

const technicalNavItems = [
  { to: '/overview', label: 'Visão Geral', icon: Activity },
  { to: '/heartbeats', label: 'Heartbeats', icon: HeartPulse },
  { to: '/skills', label: 'Skills', icon: BookOpen },
  { to: '/memory', label: 'Memória', icon: BrainCircuit },
  { to: '/workspace', label: 'Workspace', icon: FolderCode },
]

export function Layout({ operatorName, children }: LayoutProps) {
  const location = useLocation()
  const isTechRoute = technicalNavItems.some((item) => location.pathname.startsWith(item.to))
  const [techOpen, setTechOpen] = useState(isTechRoute)

  useEffect(() => {
    if (isTechRoute) setTechOpen(true)
  }, [isTechRoute])

  return (
    <div className="flex min-h-screen bg-[#0C111D] text-[#F9FAFB]">
      <aside className="w-64 shrink-0 border-r border-[#344054] bg-[#0a0f1a] flex flex-col">
        <div className="px-5 py-5 border-b border-[#344054]">
          <div className="flex items-center gap-2.5">
            <div className="h-8 w-8 rounded-lg bg-[#00FFA7]/15 border border-[#00FFA7]/40 flex items-center justify-center text-[#00FFA7] font-bold text-sm">
              CF
            </div>
            <div>
              <div className="text-sm font-bold tracking-wide text-[#F9FAFB]">
                CHASINGFKNMONEY
              </div>
              <div className="text-xs text-[#667085]">Holding Cockpit</div>
            </div>
          </div>
        </div>

        <nav className="flex-1 p-3 space-y-1 overflow-y-auto">
          {mainNavItems.map((item) => {
            const Icon = item.icon
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  `flex items-center gap-3 px-3 py-2.5 rounded-lg text-sm font-medium transition-colors ${
                    isActive
                      ? 'bg-[#1a2744] text-[#00FFA7] border border-[#00FFA7]/30'
                      : 'text-[#D0D5DD] hover:bg-[#1e2d3d] hover:text-[#F9FAFB]'
                  }`
                }
              >
                <Icon className="w-4 h-4 shrink-0" />
                <span>{item.label}</span>
              </NavLink>
            )
          })}

          <div className="pt-3 mt-3 border-t border-[#344054]/70">
            <button
              type="button"
              onClick={() => setTechOpen((v) => !v)}
              className="w-full flex items-center justify-between px-3 py-2 rounded-lg text-xs font-semibold uppercase tracking-wider text-[#98A2B3] hover:bg-[#1e2d3d] hover:text-[#F9FAFB] cursor-pointer"
            >
              <span className="inline-flex items-center gap-2">
                <Wrench className="w-3.5 h-3.5 text-[#667085]" />
                Bastidores Técnicos
              </span>
              {techOpen ? <ChevronDown className="w-3.5 h-3.5" /> : <ChevronRight className="w-3.5 h-3.5" />}
            </button>

            {techOpen && (
              <div className="mt-1 space-y-1 pl-2">
                {technicalNavItems.map((item) => {
                  const Icon = item.icon
                  return (
                    <NavLink
                      key={item.to}
                      to={item.to}
                      className={({ isActive }) =>
                        `flex items-center gap-3 px-3 py-2 rounded-lg text-sm font-medium transition-colors ${
                          isActive
                            ? 'bg-[#1a2744] text-[#00FFA7] border border-[#00FFA7]/30'
                            : 'text-[#D0D5DD] hover:bg-[#1e2d3d] hover:text-[#F9FAFB]'
                        }`
                      }
                    >
                      <Icon className="w-4 h-4 shrink-0" />
                      <span>{item.label}</span>
                    </NavLink>
                  )
                })}
              </div>
            )}
          </div>
        </nav>

        <div className="p-4 border-t border-[#344054] text-xs text-[#667085] space-y-1">
          <div className="flex items-center gap-2 text-[#D0D5DD]">
            <ShieldCheck className="w-4 h-4 text-[#00FFA7]" />
            <span>Modo Local Single-User</span>
          </div>
          <div>Operador: {operatorName}</div>
        </div>
      </aside>

      <div className="flex-1 min-w-0 flex flex-col">
        <header className="h-12 shrink-0 border-b border-[#344054] bg-[#0a0f1a]/60 px-6 flex items-center justify-end">
          <PendingApprovalsPill />
        </header>
        <main className="flex-1 min-w-0 p-6 overflow-y-auto">{children}</main>
      </div>
    </div>
  )
}

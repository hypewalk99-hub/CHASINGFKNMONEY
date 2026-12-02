import type { ReactNode } from 'react'
import { NavLink } from 'react-router-dom'
import {
  Activity,
  Bot,
  BookOpen,
  BrainCircuit,
  Building2,
  Coins,
  FolderCode,
  HeartPulse,
  KanbanSquare,
  MessagesSquare,
  ShieldCheck,
} from 'lucide-react'
import { PendingApprovalsPill } from './PendingApprovalsPill'

interface LayoutProps {
  operatorName: string
  children: ReactNode
}

const navItems = [
  { to: '/', label: 'Visão Geral', icon: Activity },
  { to: '/office', label: 'Escritório', icon: Building2 },
  { to: '/chat', label: 'Chat', icon: MessagesSquare },
  { to: '/agents', label: 'Agentes', icon: Bot },
  { to: '/tasks', label: 'Tarefas', icon: KanbanSquare },
  { to: '/heartbeats', label: 'Heartbeats', icon: HeartPulse },
  { to: '/costs', label: 'Custos & Cotas', icon: Coins },
  { to: '/skills', label: 'Skills', icon: BookOpen },
  { to: '/memory', label: 'Memória', icon: BrainCircuit },
  { to: '/workspace', label: 'Workspace', icon: FolderCode },
]

export function Layout({ operatorName, children }: LayoutProps) {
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

        <nav className="flex-1 p-3 space-y-1">
          {navItems.map((item) => {
            const Icon = item.icon
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.to === '/'}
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

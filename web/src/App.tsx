import { useEffect, useState } from 'react'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { apiClient } from './api/client'
import { Layout } from './components/Layout'
import { AgentChatPage } from './pages/AgentChatPage'
import { AgentsPage } from './pages/AgentsPage'
import { CostsPage } from './pages/CostsPage'
import { HeartbeatsPage } from './pages/HeartbeatsPage'
import { MemoryPage } from './pages/MemoryPage'
import { OfficePage } from './pages/OfficePage'
import { OverviewPage } from './pages/OverviewPage'
import { SkillsPage } from './pages/SkillsPage'
import { TasksPage } from './pages/TasksPage'
import { WorkspacePage } from './pages/WorkspacePage'

export function App() {
  const [operatorName, setOperatorName] = useState('Operador Local')
  const [ready, setReady] = useState(false)

  useEffect(() => {
    let active = true
    apiClient
      .initSession()
      .then(({ me }) => {
        if (active && me.user?.name) {
          setOperatorName(me.user.name)
        }
      })
      .catch(() => {
        // Permite renderizar o shell mesmo se o backend ainda estiver subindo
      })
      .finally(() => {
        if (active) setReady(true)
      })
    return () => {
      active = false
    }
  }, [])

  if (!ready) {
    return (
      <div className="min-h-screen bg-[#0C111D] text-[#D0D5DD] flex items-center justify-center text-sm">
        Inicializando Holding Cockpit...
      </div>
    )
  }

  return (
    <BrowserRouter>
      <Layout operatorName={operatorName}>
        <Routes>
          <Route path="/" element={<OfficePage />} />
          <Route path="/office" element={<OfficePage />} />
          <Route path="/overview" element={<OverviewPage />} />
          <Route path="/chat" element={<AgentChatPage />} />
          <Route path="/agents" element={<AgentsPage />} />
          <Route path="/tasks" element={<TasksPage />} />
          <Route path="/heartbeats" element={<HeartbeatsPage />} />
          <Route path="/costs" element={<CostsPage />} />
          <Route path="/skills" element={<SkillsPage />} />
          <Route path="/memory" element={<MemoryPage />} />
          <Route path="/workspace" element={<WorkspacePage />} />
          <Route path="*" element={<Navigate to="/" replace />} />
        </Routes>
      </Layout>
    </BrowserRouter>
  )
}

export default App

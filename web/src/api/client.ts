export interface AuthNeedsSetupResponse {
  needsSetup: boolean
  mode: string
}

export interface AuthMeResponse {
  user: {
    id: string
    name: string
    role: string
  }
  sessionToken: string
}

export interface WorkspaceSettingsResponse {
  workspaceRoot: string
  sandboxDir: string
  protectedPaths: string[]
  blockSymlinksAndJunctions: boolean
}

export type ServiceStatus = 'ok' | 'degraded' | 'offline' | 'disabled'

export interface ServiceHealth {
  status: ServiceStatus
  url: string | null
  latencyMs: number | null
  models?: string[]
}

export interface OverviewResponse {
  status: 'ok' | 'degraded'
  uptimeSeconds: number
  services: {
    litellm: ServiceHealth
    ollama: ServiceHealth
    phoenix: ServiceHealth
  }
  metrics: {
    activeAgents: number
    pendingApprovals: number
    totalSkills: number
    memoryEntries: number
    todayCostUsd: number
  }
  recentSessions: Array<{
    sessionId: string
    userId: string
    status: string
    updatedAt: string
  }>
}

export interface ActiveAgentSession {
  sessionId: string
  agentName: string
  status: string
  waitingForInput: boolean
  startedAt: string
  updatedAt: string
}

export interface AgentSummary {
  name: string
  role: string
  modelAlias: string
  status: string
  skillsCount: number
}

export interface AgentDetail {
  name: string
  role: string
  modelAlias: string
  fallbackAliases: string[]
  status: string
  skills: string[]
  recentRuns: Array<{
    sessionId?: string
    status?: string
    startedAt?: string
    updatedAt?: string
  }>
}

export interface CostsSummaryResponse {
  periodDays: number
  totalCostUsd: number
  totalTokens: number
  totalRequests: number
  byAlias: Array<{
    alias: string
    requests: number
    inputTokens: number
    outputTokens: number
    costUsd: number
    cooldownActive: boolean
  }>
}

export interface DailyCostsResponse {
  days: Array<{
    date: string
    requests: number
    inputTokens: number
    outputTokens: number
    costUsd: number
  }>
}

export interface ImageCostsResponse {
  totalCostUsd: number
  totalCalls: number
  items: Array<{
    routineId: string
    alias: string
    calls: number
    costUsd: number
    lastRunAt: string
  }>
}

export interface SkillSummary {
  name: string
  source: 'factory' | 'agents'
  path: string
  description: string
  hasReferences: boolean
}

export interface SkillDetail extends SkillSummary {
  content: string
  files: string[]
}

export interface MemoryEntrySummary {
  id: string
  filepath: string
  agentName: string
  summary: string
  updatedAt: string
}

export interface MemoryDetail {
  filepath: string
  agentName: string
  content: string
  updatedAt: string
}

export interface WorkspaceNode {
  name: string
  path: string
  type: 'directory' | 'file'
  size?: number
  protected: boolean
  children?: WorkspaceNode[]
}

export interface WorkspaceTreeResponse {
  root: string
  items: WorkspaceNode[]
}

export interface WorkspaceFileResponse {
  path: string
  content: string
  encoding: string
  size: number
}

export class ApiError extends Error {
  status: number
  code: string

  constructor(status: number, code: string, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.code = code
  }
}

let inMemorySessionToken: string | null = null

export function setSessionToken(token: string | null): void {
  inMemorySessionToken = token
}

export function getSessionToken(): string | null {
  return inMemorySessionToken
}

async function request<T>(
  path: string,
  options: RequestInit & { requireToken?: boolean } = {},
): Promise<T> {
  const { requireToken = false, headers: customHeaders, ...rest } = options
  const headers = new Headers(customHeaders)

  if (rest.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }
  if (requireToken && inMemorySessionToken) {
    headers.set('X-Factory-Token', inMemorySessionToken)
  }

  const response = await fetch(path, { ...rest, headers })
  if (!response.ok) {
    let detail = `Erro HTTP ${response.status}`
    let code = 'HTTP_ERROR'
    try {
      const payload = (await response.json()) as { detail?: string; code?: string }
      if (payload.detail) detail = payload.detail
      if (payload.code) code = payload.code
    } catch {
      // mantém mensagem padrão
    }
    throw new ApiError(response.status, code, detail)
  }

  return (await response.json()) as T
}

export const apiClient = {
  async initSession(): Promise<{ needsSetup: boolean; me: AuthMeResponse }> {
    const needsSetupResp = await request<AuthNeedsSetupResponse>('/api/auth/needs-setup')
    const me = await request<AuthMeResponse>('/api/auth/me')
    setSessionToken(me.sessionToken)
    return { needsSetup: needsSetupResp.needsSetup, me }
  },

  getOverview(): Promise<OverviewResponse> {
    return request<OverviewResponse>('/api/overview')
  },

  getWorkspaceSettings(): Promise<WorkspaceSettingsResponse> {
    return request<WorkspaceSettingsResponse>('/api/settings/workspace')
  },

  getActiveAgents(): Promise<{ active: ActiveAgentSession[] }> {
    return request<{ active: ActiveAgentSession[] }>('/api/agents/active')
  },

  getAgents(): Promise<{ agents: AgentSummary[] }> {
    return request<{ agents: AgentSummary[] }>('/api/agents')
  },

  getAgentDetail(name: string): Promise<AgentDetail> {
    return request<AgentDetail>(`/api/agents/${encodeURIComponent(name)}`)
  },

  getCosts(days = 30): Promise<CostsSummaryResponse> {
    return request<CostsSummaryResponse>(`/api/costs?days=${days}`)
  },

  getDailyCosts(days = 14): Promise<DailyCostsResponse> {
    return request<DailyCostsResponse>(`/api/costs/daily?days=${days}`)
  },

  getImageCosts(): Promise<ImageCostsResponse> {
    return request<ImageCostsResponse>('/api/routines/image-costs')
  },

  getSkills(source?: 'factory' | 'agents'): Promise<{ skills: SkillSummary[] }> {
    const query = source ? `?source=${encodeURIComponent(source)}` : ''
    return request<{ skills: SkillSummary[] }>(`/api/skills${query}`)
  },

  getSkillDetail(name: string): Promise<SkillDetail> {
    return request<SkillDetail>(`/api/skills/${encodeURIComponent(name)}`)
  },

  getMemory(q?: string, limit = 50): Promise<{ entries: MemoryEntrySummary[]; total: number }> {
    const params = new URLSearchParams()
    if (q) params.set('q', q)
    params.set('limit', String(limit))
    return request<{ entries: MemoryEntrySummary[]; total: number }>(`/api/memory?${params.toString()}`)
  },

  getMemoryByAgent(name: string): Promise<{ agentName: string; entries: MemoryEntrySummary[] }> {
    return request<{ agentName: string; entries: MemoryEntrySummary[] }>(
      `/api/memory/agents/${encodeURIComponent(name)}`,
    )
  },

  getMemoryFile(filepath: string): Promise<MemoryDetail> {
    const encoded = filepath
      .split('/')
      .map((part) => encodeURIComponent(part))
      .join('/')
    return request<MemoryDetail>(`/api/memory/${encoded}`)
  },

  getWorkspaceTree(path = ''): Promise<WorkspaceTreeResponse> {
    const query = path ? `?path=${encodeURIComponent(path)}` : ''
    return request<WorkspaceTreeResponse>(`/api/workspace/tree${query}`)
  },

  getWorkspaceFile(path: string): Promise<WorkspaceFileResponse> {
    return request<WorkspaceFileResponse>(`/api/workspace/file?path=${encodeURIComponent(path)}`)
  },

  updateWorkspaceFile(path: string, content: string): Promise<{ path: string; size: number; updated: boolean }> {
    return request('/api/workspace/file', {
      method: 'PUT',
      requireToken: true,
      body: JSON.stringify({ path, content }),
    })
  },

  createWorkspaceFile(path: string, content: string): Promise<{ path: string; size: number; created: boolean }> {
    return request('/api/workspace/file', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify({ path, content }),
    })
  },

  deleteWorkspaceFile(path: string): Promise<{ path: string; deleted: boolean }> {
    return request(`/api/workspace/file?path=${encodeURIComponent(path)}`, {
      method: 'DELETE',
      requireToken: true,
    })
  },

  createWorkspaceFolder(path: string): Promise<{ path: string; created: boolean }> {
    return request('/api/workspace/folder', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify({ path }),
    })
  },

  renameWorkspaceItem(
    fromPath: string,
    toPath: string,
  ): Promise<{ fromPath: string; toPath: string; renamed: boolean }> {
    return request('/api/workspace/rename', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify({ fromPath, toPath }),
    })
  },
}

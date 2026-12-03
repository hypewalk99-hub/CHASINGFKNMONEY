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

export type OfficeDeskStatus =
  | 'trabalhando'
  | 'aguardando_revisao'
  | 'devolvido'
  | 'aguardando_aprovacao'
  | 'livre'

export interface ContextPressureInfo {
  agentName?: string
  model?: string
  tokensIn: number
  tokensOut: number
  usedTokens: number
  contextWindowTokens: number
  usagePercent: number
  thresholdState: 'ok' | 'warn' | 'critical' | string
  paceLabel: 'Estável' | 'Subindo' | 'Queima rápida' | string
}

export interface ContextPressureSummary {
  highestPercent: number
  highestAgent: string | null
  warnCount: number
  criticalCount: number
  alertActive: boolean
}

export interface StalledRunsSummary {
  status: 'healthy' | 'stalled' | 'healed' | string
  stalledCount: number
  healedTodayCount: number
  recentHeals?: Array<{
    targetType: string
    targetId: string
    agentName: string
    status: string
    evidenceAgeMs: number
    lockAgeMs: number
    actionTaken: string
    createdAt: string
  }>
}

export interface HallStructuredHandoff {
  goal?: string
  currentResult?: string
  doneWhen?: string
  blockers?: string[]
  nextOwner?: string
}

export interface HallCard {
  cardKey: string
  ticketId: string | null
  ideaId: number | null
  title: string
  stage: string
  ownerAgent: string | null
  lockedBy: string | null
  lockedAt: string | null
  completedSpeakers: string[]
  nextSpeaker: string | null
  updatedAt: string
}

export interface HallMessage {
  id: number
  cardKey: string
  ticketId: string | null
  ideaId: number | null
  agentName: string
  stage: string
  summary: string
  handoff: HallStructuredHandoff | null
  createdAt: string
}

export interface OfficeHallResponse {
  speakerOrder: string[]
  cards: HallCard[]
  messages: HallMessage[]
  activeLocks: Array<{ cardKey: string; lockedBy: string; lockedAt: string | null }>
}

export interface OfficeDesk {
  agentName: string
  role: string
  status: OfficeDeskStatus
  ticketId: string | null
  ticketTitle: string | null
  stage: string | null
  lastHandoffId: number | null
  lastHandoffSummary: string
  modelAlias: string
  updatedAt: string | null
  contextPressure?: ContextPressureInfo
  trustScore?: number
}

export interface OfficeHandoff {
  id: number
  ticketId: string
  ticketTitle: string
  fromAgent: string
  toAgent: string
  stage: string
  status: OfficeDeskStatus
  summary: string
  attempt: number
  createdAt: string
}

export interface OfficeActiveTicket {
  id: string
  title: string
  stage: string
  currentAgent: string
  track: string
  reviewReturns: number
  status: string
  updatedAt: string | null
}

export interface OfficeRelayStatus {
  lastStatus: string
  lastTicketId: string | null
  lastError: string | null
  cyclesCompleted: number
  nextAllowedAt: string | null
  cooldownRemainingSeconds: number
  updatedAt: string | null
}

export interface OfficeBottleneckStage {
  stage: string
  avgSeconds: number
  samples: number
}

export interface HourlyActivityBucket {
  hour: number
  activeMinutes: number
  waitingMinutes: number
}

export interface OfficeMetrics {
  powerStatus: 'A todo vapor' | 'Ritmo normal' | 'Devagar' | 'Quase parados' | 'Pausada' | string
  activePercentLastHour: number
  usefulDeliveries24h: number
  bottleneckStage: OfficeBottleneckStage | null
  activeAgentsToday: number
  totalAgents: number
  activeSkillsToday: number
  totalSkills: number
  waitWallMsToday?: number
  contextPressure?: ContextPressureSummary
  stalledRuns?: StalledRunsSummary
  securityPostureScore?: number
  hourlyActivity?: HourlyActivityBucket[]
  litellmQuota: {
    requestsToday: number
    tokensToday: number
    costUsdToday: number
    cooldownAliases: string[]
    totalAliases: number
    healthyAliases: number
  }
}

export interface ActiveAgentsResponse {
  active: ActiveAgentSession[]
  desks?: OfficeDesk[]
  handoffs?: OfficeHandoff[]
  activeTicket?: OfficeActiveTicket | null
  activeTickets?: OfficeActiveTicket[]
  relay?: OfficeRelayStatus
  metrics?: OfficeMetrics
}

export interface OfficeStreamEvent extends ActiveAgentsResponse {
  type: 'office_snapshot' | 'error'
  detail?: string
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

// ---- Onda 2: chat SSE, aprovações, tasks e heartbeats ----

export type ChatStreamEvent =
  | { type: 'session'; sessionId: string }
  | { type: 'tool_call'; callId: string; toolName: string; args: unknown }
  | { type: 'tool_result'; callId: string; toolName: string; result: unknown }
  | { type: 'message'; role: string; text: string; partial?: boolean }
  | {
      type: 'needs_approval'
      approvalId: string
      toolName: string
      summary: string
      payload: unknown
    }
  | { type: 'done'; sessionId: string; status: string }
  | { type: 'error'; code: string; detail: string }

export interface ChatStreamRequest {
  sessionId?: string
  agentName: string
  message: string
}

export type ApprovalStatus = 'pending' | 'approved' | 'rejected'

export interface Approval {
  id: string
  sessionId: string
  agentName: string
  toolName: string
  summary: string
  payload: unknown
  status: ApprovalStatus
  createdAt: string
  decidedAt: string | null
}

export interface ApprovalDecisionResponse {
  id: string
  sessionId: string
  status: ApprovalStatus
  resumed: boolean
  result: unknown
  promotion?: unknown
  quarantine?: unknown
}

export type OfficeFocusMode = 'balanced' | 'evolution' | 'tools' | 'manual_only'
export type OfficeCadenceMode = 'economico' | 'normal' | 'turbo'

export interface QuarantinedTarget {
  targetKey: string
  targetKind: string
  targetLabel: string
  consecutiveFailures: number
  resetCount: number
  reason: string
  quarantinedUntil: string | null
  remainingSeconds: number
  active: boolean
  updatedAt: string
}

export interface OfficeControlResponse {
  paused: boolean
  pauseReason: string
  focusMode: OfficeFocusMode
  cadenceMode?: OfficeCadenceMode
  cadenceSeconds?: number
  maxParallelTickets?: 1 | 2 | 3
  livingTeamMode?: boolean
  effectivePriorities: string[]
  updatedAt: string | null
  quarantines: QuarantinedTarget[]
}

export interface AgentCoreMemoryBlock {
  agentName: string
  blockKey: string
  content: string
  description?: string
  readOnly?: boolean
  charLimit?: number
  charCount?: number
  canUndo?: boolean
  historyCount?: number
  updatedAt: string | null
  updatedBy: string
  isDefault: boolean
}

export interface AgentMemoryFact {
  id: number
  agentScope: string
  factKey: string
  fact: string
  tags?: string[]
  trustLevel: 'ceo_verified' | 'internal_tool' | 'untrusted_external' | string
  source: string
  validFrom: string
  validTo: string | null
}

export interface AgentSkillWalletItem {
  name: string
  description: string
  path: string
  exists: boolean
  evolved: boolean
  rounds: number
  acceptedRounds: number
  lastScore: number | null
  lastRoundAt: string | null
}

export interface AgentMemoryResponse {
  agentName: string
  coreBlocks: AgentCoreMemoryBlock[]
  facts: AgentMemoryFact[]
  skills: AgentSkillWalletItem[]
}

export interface PromotedCapability {
  id: number
  kind: 'skill' | 'agent' | 'tool' | 'evolution' | string
  name: string
  summary: string
  overlayPath: string
  branchName: string | null
  prUrl: string | null
  canRun: boolean
  canPublishPr: boolean
  createdAt: string
}

export interface CapabilityRunResult {
  id: number
  name: string
  status: string
  ranAt: string
  summary: string
  report: Record<string, unknown>
}

export interface CapabilityPublishPrResult {
  published: boolean
  id: number
  branch: string
  prUrl: string
}

export interface SecurityGateReport {
  status: 'passed' | 'warnings' | 'blocked' | string
  checkedFiles: string[]
  toolsUsed: string[]
  blockingFindings: string[]
  warnings: string[]
  summary: string
}

export interface SecurityPosture {
  isolationMode: 'mxc_appcontainer' | 'python_sandbox_only' | string
  mxcAvailable: boolean
  montyAvailable: boolean
  montyVersion: string | null
  sastTools: { ruff?: boolean; bandit?: boolean; gitleaks?: boolean }
  litellmLoopbackOnly: boolean
  summary: string
}

export type OfficeRoomMode = 'observacao' | 'self_build' | 'pausada'

export interface OfficeRoom {
  id: string
  name: string
  description: string
  mode: OfficeRoomMode
  readonly: boolean
  targetPath: string
  updatedAt: string | null
  updatedBy: string
}

export interface OfficeRoomsResponse {
  rooms: OfficeRoom[]
  securityPosture: SecurityPosture
}

export type OfficeIdeaCategory =
  | 'melhoria_escritorio'
  | 'novo_agente'
  | 'nova_ferramenta'
  | 'nova_skill'

export interface OfficeIdea {
  id: number
  proposedBy: string
  category: OfficeIdeaCategory
  title: string
  benefit: string
  effort: string
  status: 'pending' | 'approved' | 'dismissed'
  taskId: string | null
  decisionReason: string
  createdAt: string
  decidedAt: string | null
}

export interface OfficeWorkProduct {
  id: number
  type: string
  agentName: string
  ticketId: string
  title: string
  summary: string
  filesChanged: string[]
  filesCount: number
  reviewState: 'none' | 'pending_review' | 'approved' | 'rejected' | 'needs_changes' | string
  branchOrUrl: string
  steps: number
  durationMs: number
  payloadHash?: string | null
  receiptVerified?: boolean
  createdAt: string
}

export type TaskStatus = 'todo' | 'in_progress' | 'blocked' | 'done'
export type TaskPriority = 'low' | 'medium' | 'high'

export interface Task {
  id: string
  title: string
  description: string | null
  status: TaskStatus
  priority: TaskPriority
  assignedAgent: string | null
  lockedBy: string | null
  lockedAt: string | null
  resultSummary?: string | null
  createdAt: string
  updatedAt: string
}

export interface TaskCreateInput {
  title: string
  description?: string
  priority?: TaskPriority
  assignedAgent?: string
}

export type TaskUpdateInput = Partial<
  Pick<Task, 'title' | 'description' | 'status' | 'priority' | 'assignedAgent'>
>

export type HeartbeatTrigger = 'interval' | 'new_task' | 'mention' | 'manual' | 'approval_decision'

export interface Heartbeat {
  name: string
  trigger: HeartbeatTrigger
  schedule: string
  agentName: string
  enabled: boolean
  maxTurns: number
  timeoutSeconds: number
  lastRunAt: string | null
  lastStatus: string | null
}

export interface HeartbeatTriggerResponse {
  name: string
  triggered: boolean
  status: string
  triggeredAt: string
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

  getActiveAgents(): Promise<ActiveAgentsResponse> {
    return request<ActiveAgentsResponse>('/api/agents/active')
  },

  triggerOfficeCycle(force = true): Promise<{ triggered: boolean; status: string }> {
    return request<{ triggered: boolean; status: string }>('/api/office/cycle', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify({ force }),
    })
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

  getApprovals(status: ApprovalStatus | 'all' = 'pending'): Promise<{ approvals: Approval[] }> {
    return request<{ approvals: Approval[] }>(`/api/approvals?status=${status}`)
  },

  decideApproval(
    approvalId: string,
    decision: 'approve' | 'reject',
    comment?: string,
    quarantineHours?: number,
  ): Promise<ApprovalDecisionResponse> {
    const body: Record<string, unknown> = { decision }
    if (comment) body.comment = comment
    if (quarantineHours) body.quarantineHours = quarantineHours
    return request<ApprovalDecisionResponse>(`/api/approvals/${encodeURIComponent(approvalId)}`, {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify(body),
    })
  },

  getOfficeControl(): Promise<OfficeControlResponse> {
    return request<OfficeControlResponse>('/api/office/control')
  },

  updateOfficeControl(input: {
    paused?: boolean
    pauseReason?: string
    focusMode?: OfficeFocusMode
    cadenceMode?: OfficeCadenceMode
    maxParallelTickets?: 1 | 2 | 3
    livingTeamMode?: boolean
  }): Promise<OfficeControlResponse> {
    return request<OfficeControlResponse>('/api/office/control', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify(input),
    })
  },

  getAgentMemory(agentName: string): Promise<AgentMemoryResponse> {
    return request<AgentMemoryResponse>(`/api/office/agents/${encodeURIComponent(agentName)}/memory`)
  },

  updateAgentMemory(
    agentName: string,
    body: {
      blockKey?: string
      content?: string
      readOnly?: boolean
      description?: string
      charLimit?: number
      blocks?: Array<{
        blockKey: string
        content?: string
        readOnly?: boolean
        description?: string
        charLimit?: number
      }>
      fact?: string
      factKey?: string
      scope?: string
      tags?: string[]
    },
  ): Promise<AgentMemoryResponse> {
    return request<AgentMemoryResponse>(`/api/office/agents/${encodeURIComponent(agentName)}/memory`, {
      method: 'PUT',
      requireToken: true,
      body: JSON.stringify(body),
    })
  },

  undoAgentMemoryBlock(agentName: string, blockKey: string): Promise<AgentMemoryResponse> {
    return request<AgentMemoryResponse>(
      `/api/office/agents/${encodeURIComponent(agentName)}/memory/${encodeURIComponent(blockKey)}/undo`,
      {
        method: 'POST',
        requireToken: true,
      },
    )
  },

  getCapabilities(): Promise<{ capabilities: PromotedCapability[] }> {
    return request<{ capabilities: PromotedCapability[] }>('/api/office/capabilities')
  },

  runCapability(capId: number): Promise<CapabilityRunResult> {
    return request<CapabilityRunResult>(`/api/office/capabilities/${capId}/run`, {
      method: 'POST',
      requireToken: true,
    })
  },

  publishCapabilityPr(capId: number): Promise<CapabilityPublishPrResult> {
    return request<CapabilityPublishPrResult>(`/api/office/capabilities/${capId}/publish-pr`, {
      method: 'POST',
      requireToken: true,
    })
  },

  getOfficeRooms(): Promise<OfficeRoomsResponse> {
    return request<OfficeRoomsResponse>('/api/office/rooms')
  },

  setOfficeRoomMode(
    roomId: string,
    mode: OfficeRoomMode,
  ): Promise<{ room: OfficeRoom; rooms: OfficeRoom[]; securityPosture: SecurityPosture }> {
    return request(`/api/office/rooms/${encodeURIComponent(roomId)}/mode`, {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify({ mode }),
    })
  },

  getOfficeIdeas(status: 'all' | 'pending' | 'approved' | 'dismissed' = 'all'): Promise<{ ideas: OfficeIdea[] }> {
    return request<{ ideas: OfficeIdea[] }>(`/api/office/ideas?status=${status}`)
  },

  getWorkProducts(limit = 30): Promise<{ workProducts: OfficeWorkProduct[] }> {
    return request<{ workProducts: OfficeWorkProduct[] }>(`/api/office/work-products?limit=${limit}`)
  },

  getOfficeHall(cardKey?: string, limit = 30): Promise<OfficeHallResponse> {
    const params = new URLSearchParams({ limit: String(limit) })
    if (cardKey) params.set('card_key', cardKey)
    return request<OfficeHallResponse>(`/api/office/hall?${params.toString()}`)
  },

  approveOfficeIdea(ideaId: number): Promise<{ idea: OfficeIdea; task: unknown; alreadyApproved: boolean }> {
    return request(`/api/office/ideas/${ideaId}/approve`, {
      method: 'POST',
      requireToken: true,
    })
  },

  dismissOfficeIdea(ideaId: number, reason = ''): Promise<{ idea: OfficeIdea }> {
    return request(`/api/office/ideas/${ideaId}/dismiss`, {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify({ reason }),
    })
  },

  quarantineTarget(input: {
    targetKey: string
    targetLabel?: string
    targetKind?: string
    hours?: number
    reason?: string
  }): Promise<{ quarantined: unknown; quarantines: QuarantinedTarget[] }> {
    return request('/api/office/quarantine', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify(input),
    })
  },

  releaseQuarantine(
    targetKey: string,
  ): Promise<{ released: boolean; targetKey: string; quarantines: QuarantinedTarget[] }> {
    return request(`/api/office/quarantine/${encodeURIComponent(targetKey)}`, {
      method: 'DELETE',
      requireToken: true,
    })
  },

  rejectAllPendingApprovals(comment?: string): Promise<{ rejected: number }> {
    return request<{ rejected: number }>('/api/approvals/reject-pending', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify(comment ? { comment } : {}),
    })
  },

  getTasks(status?: TaskStatus): Promise<{ tasks: Task[] }> {
    const query = status ? `?status=${status}` : ''
    return request<{ tasks: Task[] }>(`/api/tasks${query}`)
  },

  createTask(input: TaskCreateInput): Promise<Task> {
    return request<Task>('/api/tasks', {
      method: 'POST',
      requireToken: true,
      body: JSON.stringify(input),
    })
  },

  getTask(taskId: string): Promise<Task> {
    return request<Task>(`/api/tasks/${encodeURIComponent(taskId)}`)
  },

  updateTask(taskId: string, patch: TaskUpdateInput): Promise<Task> {
    return request<Task>(`/api/tasks/${encodeURIComponent(taskId)}`, {
      method: 'PATCH',
      requireToken: true,
      body: JSON.stringify(patch),
    })
  },

  getHeartbeats(): Promise<{ heartbeats: Heartbeat[] }> {
    return request<{ heartbeats: Heartbeat[] }>('/api/heartbeats')
  },

  updateHeartbeat(name: string, patch: { enabled: boolean }): Promise<Heartbeat> {
    return request<Heartbeat>(`/api/heartbeats/${encodeURIComponent(name)}`, {
      method: 'PATCH',
      requireToken: true,
      body: JSON.stringify(patch),
    })
  },

  triggerHeartbeat(name: string): Promise<HeartbeatTriggerResponse> {
    return request<HeartbeatTriggerResponse>(`/api/heartbeats/${encodeURIComponent(name)}/trigger`, {
      method: 'POST',
      requireToken: true,
    })
  },
}

/**
 * Inscreve no feed SSE ao vivo do Escritório (`/api/agents/active/stream`).
 */
export function subscribeOfficeStream(
  onSnapshot: (event: OfficeStreamEvent) => void,
  onConnectionChange?: (connected: boolean) => void,
): () => void {
  const source = new EventSource('/api/agents/active/stream')
  source.onopen = () => {
    onConnectionChange?.(true)
  }
  source.onmessage = (msg) => {
    try {
      const parsed = JSON.parse(msg.data) as OfficeStreamEvent
      if (parsed.type === 'office_snapshot') {
        onConnectionChange?.(true)
        onSnapshot(parsed)
      }
    } catch {
      // ignora frame malformado
    }
  }
  source.onerror = () => {
    onConnectionChange?.(false)
  }
  return () => {
    source.close()
  }
}

/**
 * Consome `POST /api/chat/stream` (SSE) via fetch + ReadableStream.
 * Chama `onEvent` para cada frame `data: {...}`; encerra ao fim do stream ou ao abortar.
 */
export async function streamChat(
  req: ChatStreamRequest,
  onEvent: (event: ChatStreamEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const headers = new Headers({
    'Content-Type': 'application/json',
    Accept: 'text/event-stream',
  })
  if (inMemorySessionToken) headers.set('X-Factory-Token', inMemorySessionToken)

  const response = await fetch('/api/chat/stream', {
    method: 'POST',
    headers,
    body: JSON.stringify(req),
    signal,
  })

  if (!response.ok || !response.body) {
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

  const reader = response.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''

  const flushLine = (rawLine: string) => {
    const line = rawLine.replace(/\r$/, '')
    if (!line.startsWith('data:')) return
    const data = line.slice(5).trim()
    if (!data) return
    try {
      const raw = JSON.parse(data) as Record<string, unknown>
      const kind = String(raw.type ?? '')
      if (kind === 'message') {
        const text = String(raw.text ?? raw.content ?? raw.delta ?? '')
        onEvent({
          type: 'message',
          role: String(raw.role ?? 'model'),
          text,
          partial: Boolean(raw.partial),
        })
      } else if (kind === 'tool_call') {
        onEvent({
          type: 'tool_call',
          callId: String(raw.callId ?? raw.id ?? ''),
          toolName: String(raw.toolName ?? raw.name ?? 'tool'),
          args: raw.args,
        })
      } else if (kind === 'tool_result') {
        onEvent({
          type: 'tool_result',
          callId: String(raw.callId ?? raw.id ?? ''),
          toolName: String(raw.toolName ?? raw.name ?? 'tool'),
          result: 'result' in raw ? raw.result : raw.output,
        })
      } else {
        onEvent(raw as unknown as ChatStreamEvent)
      }
    } catch {
      // ignora frame malformado
    }
  }

  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      let newline = buffer.indexOf('\n')
      while (newline >= 0) {
        flushLine(buffer.slice(0, newline))
        buffer = buffer.slice(newline + 1)
        newline = buffer.indexOf('\n')
      }
    }
    buffer += decoder.decode()
    if (buffer) flushLine(buffer)
  } finally {
    reader.releaseLock()
  }
}

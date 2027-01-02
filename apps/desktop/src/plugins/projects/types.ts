/**
 * Projects desktop types: linked threads, their immutable settlement, and the
 * active supervised work items the Projects panel shows. Presentation-only:
 * the backend owns every value; the renderer mirrors what the gateway reports.
 */

export type ProjectsThreadState = 'open' | 'settled'

/**
 * Cross-project handoff destination. The thread itself never transfers; this
 * points at the destination project's own color-coded chat.
 */
export interface ProjectsThreadHandoff {
  /** Direct link recorded by the backend (e.g. `hermes://project/<id>/chat?...`). */
  destinationChatLink: string
  /** Stored session id of the destination project's owner chat. */
  targetChatId: string
  targetProjectColor?: string
  targetProjectId: string
  targetProjectLabel: string
}

/** What a settled thread decided or changed. Immutable once written. */
export interface ProjectsThreadSettlement {
  /** True when the settlement changed or decided something the user must see. */
  consequential: boolean
  evidenceRefs?: string[]
  handoff?: ProjectsThreadHandoff
  obligations?: string[]
  outcome: string
  /** The message where the settlement outcome landed in the parent chat. */
  outcomeMessageId?: string
  settledAt: string
}

/** A short-lived parallel conversation anchored to one parent message. */
export interface ProjectsThread {
  anchorMessageId: string
  messageCount: number
  parentSessionId: string
  projectId: string
  /** Convenience destination for notes, drafts and evidence; never a sandbox. */
  suggestedFolder?: string
  settlement?: ProjectsThreadSettlement
  state: ProjectsThreadState
  threadSessionId: string
}

export type ProjectsWaitKind = 'external' | 'operator' | 'quota' | 'question' | null

export type ProjectsWorkStatus = 'active' | 'blocked' | 'done' | 'waiting'

/** One active supervised outcome shown in the Projects panel. */
export interface ProjectsWorkItem {
  assignmentId: string
  attempt: number
  assigneeTitle: string
  evidenceRefs: string[]
  lastMaterialChange: string
  /** Count only — question content and secrets never enter Projects state. */
  linkedQuestionCount: number
  /** Independent of work status: a moving project can still need the user here. */
  needsUser: boolean
  nextOrWait: string
  outcome: string
  projectId: string
  status: ProjectsWorkStatus
  supervisorTitle: string
  waitKind: ProjectsWaitKind
}

/** What a follow-up on a settled thread carries into its fresh thread. */
export interface ProjectsFollowUpInput {
  anchorMessageId: string
  fromThreadId: string
  outcome: string
  parentSessionId: string
  request: string
}

/** One validated role glyph spec (paths in a 16×16 viewBox plus optional hubs). */
export interface ProjectsRoleIconSpec {
  circles?: Array<{ cx: number; cy: number; r: number }>
  color?: string
  paths?: string[]
  source?: string
  strokeWidth?: number | string
  stroke_width?: number | string
}

export interface ProjectsRoleAssignment {
  icon?: null | ProjectsRoleIconSpec
  invalid_reason?: null | string
  profile?: string
  role?: null | string
  source?: null | string
}

export interface ProjectsRoleProfileState {
  active_segment_to_root: Record<string, string>
  assignments: Record<string, ProjectsRoleAssignment>
}

export interface ProjectsRoleRow {
  icon?: null | ProjectsRoleIconSpec
  invalid_reason?: null | string
  name: string
}

/** Live profile-scoped roles snapshot (assignments, role icons, sibling profiles). */
export interface ProjectsRolesState {
  active_segment_to_root: Record<string, string>
  assignments: Record<string, ProjectsRoleAssignment>
  icons?: Record<string, ProjectsRoleIconSpec>
  palette?: Record<string, { icon: string }>
  profiles?: Record<string, ProjectsRoleProfileState>
  roles: ProjectsRoleRow[]
}

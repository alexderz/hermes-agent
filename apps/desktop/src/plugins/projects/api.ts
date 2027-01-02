/**
 * Projects' typed backend door: `ctx.rest` calls to this plugin's own namespace
 * (`/api/plugins/projects`). Reads project state and requests a real follow-up
 * thread; a missing/disabled route is a clean empty state, never an error.
 */

import type { PluginRestOptions } from '@hermes/plugin-sdk'

import type { ProjectsRolesState, ProjectsThread, ProjectsWorkItem } from './types'

export type RestFn = <T>(path: string, options?: PluginRestOptions) => Promise<T>

export interface ProjectsApiContext {
  rest: RestFn
}

export type ProjectsRestScope = Pick<PluginRestOptions, 'connectionId' | 'profile'>

export interface ProjectsStateSnapshot {
  rolesState: ProjectsRolesState | null
  threads: ProjectsThread[]
  workItems: ProjectsWorkItem[]
}

export interface ApiResult<T> {
  data: T
  status: number
}

const REFUSAL_TAIL = /(?:^|Error:\s+)([1-5]\d{2}):\s*([\s\S]*)$/

interface ErrorEnvelope {
  body: null | Record<string, unknown>
  status: number
}

/** The `"<status>: <json>"` tail a route refusal carries. The desktop bridge
 *  rethrows it as `Error: Error invoking remote method 'hermes:api': Error: 409:
 *  {...}`, so the envelope is matched at the start or directly after `Error:`,
 *  never on an incidental number inside prose. */
function errorEnvelope(error: unknown): ErrorEnvelope | null {
  if (!error || typeof error !== 'object') {
    return null
  }

  const statusCode = 'statusCode' in error ? error.statusCode : undefined
  const message = error instanceof Error ? error.message : ''
  const match = REFUSAL_TAIL.exec(message)
  const status = typeof statusCode === 'number' ? statusCode : match ? Number(match[1]) : 0

  if (!status) {
    return null
  }

  const raw = match ? match[2] : ''

  try {
    const parsed = JSON.parse(raw)

    return parsed && typeof parsed === 'object' && !Array.isArray(parsed)
      ? { body: parsed as Record<string, unknown>, status }
      : { body: null, status }
  } catch {
    return { body: null, status }
  }
}

async function call<T>(rest: RestFn, path: string, options?: PluginRestOptions): Promise<ApiResult<T>> {
  try {
    return { data: await rest<T>(path, options), status: 200 }
  } catch (error) {
    const envelope = errorEnvelope(error)

    if (envelope) {
      return { data: (envelope.body ?? {}) as T, status: envelope.status }
    }

    throw error
  }
}

export class ProjectsApiError extends Error {
  readonly code: string
  readonly status: number

  constructor(status: number, code: string) {
    super(code || `http_${status}`)
    this.name = 'ProjectsApiError'
    this.status = status
    this.code = code
  }
}

function errorCode(data: unknown): string {
  if (data && typeof data === 'object' && !Array.isArray(data)) {
    const error = (data as Record<string, unknown>).error

    if (typeof error === 'string') {
      return error
    }
  }

  return ''
}

export function emptyProjectsState(): ProjectsStateSnapshot {
  return { threads: [], workItems: [], rolesState: null }
}

function normalizeRolesState(value: unknown): ProjectsRolesState | null {
  if (!value || typeof value !== 'object' || Array.isArray(value)) {
    return null
  }

  const record = value as Partial<ProjectsRolesState>

  return {
    active_segment_to_root:
      record.active_segment_to_root && typeof record.active_segment_to_root === 'object'
        ? record.active_segment_to_root
        : {},
    assignments:
      record.assignments && typeof record.assignments === 'object' && !Array.isArray(record.assignments)
        ? record.assignments
        : {},
    ...(record.icons && typeof record.icons === 'object' && !Array.isArray(record.icons)
      ? { icons: record.icons }
      : {}),
    ...(record.palette && typeof record.palette === 'object' && !Array.isArray(record.palette)
      ? { palette: record.palette }
      : {}),
    ...(record.profiles && typeof record.profiles === 'object' && !Array.isArray(record.profiles)
      ? { profiles: record.profiles }
      : {}),
    roles: Array.isArray(record.roles) ? record.roles : []
  }
}

/** Fetch the active profile's Projects snapshot. A missing route (404) or a
 *  disabled plugin answers with an empty state so stock views stay untouched. */
export async function fetchProjectsState(
  ctx: ProjectsApiContext,
  scope?: ProjectsRestScope
): Promise<ProjectsStateSnapshot> {
  const result = await call<unknown>(ctx.rest, '/state', scope)
  const code = errorCode(result.data)

  if (result.status === 404 || code === 'plugin_disabled') {
    return emptyProjectsState()
  }

  if (result.status >= 400) {
    throw new ProjectsApiError(result.status, code || `http_${result.status}`)
  }

  const data =
    result.data && typeof result.data === 'object' && !Array.isArray(result.data)
      ? (result.data as Record<string, unknown>)
      : {}

  return {
    threads: Array.isArray(data.threads) ? (data.threads as ProjectsThread[]) : [],
    workItems: Array.isArray(data.workItems) ? (data.workItems as ProjectsWorkItem[]) : [],
    rolesState: normalizeRolesState(data.rolesState)
  }
}

/** Create a real follow-up thread on a settled source thread. The source is
 *  never reopened or mutated; the backend returns the new `ProjectsThread`. */
export async function createFollowUpThread(
  ctx: ProjectsApiContext,
  threadId: string,
  title?: string
): Promise<ProjectsThread> {
  const trimmed = title?.trim() ?? ''
  const body = trimmed ? { title: trimmed } : {}
  const result = await call<unknown>(ctx.rest, `/threads/${encodeURIComponent(threadId)}/follow-up`, {
    method: 'POST',
    body
  })

  if (result.status >= 400) {
    throw new ProjectsApiError(result.status, errorCode(result.data) || `http_${result.status}`)
  }

  const thread = result.data as Partial<ProjectsThread> | null

  if (!thread || typeof thread !== 'object' || typeof thread.threadSessionId !== 'string' || !thread.threadSessionId) {
    throw new ProjectsApiError(502, 'session_create_failed')
  }

  return thread as ProjectsThread
}

const FOLLOW_UP_ERROR_TEXT: Record<string, string> = {
  gateway_unavailable: 'Follow up is unavailable while the gateway is offline.',
  not_found: 'That thread could not be found.',
  not_settled: 'Only settled threads can start a follow-up.',
  plugin_disabled: 'Projects is not enabled for this profile.',
  session_create_failed: 'Could not create the follow-up session.',
  thread_register_failed: 'Could not register the follow-up thread.'
}

export function followUpErrorMessage(error: unknown): string {
  if (error instanceof ProjectsApiError) {
    return FOLLOW_UP_ERROR_TEXT[error.code] ?? 'Could not start follow-up.'
  }

  if (error instanceof Error && error.message) {
    return error.message
  }

  return 'Could not start follow-up.'
}

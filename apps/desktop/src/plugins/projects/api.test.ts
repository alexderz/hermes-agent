import { describe, expect, it, vi } from 'vitest'

import type { ProjectsApiContext, RestFn } from './api'
import { createFollowUpThread, fetchProjectsState, followUpErrorMessage, ProjectsApiError } from './api'
import type { ProjectsThread } from './types'

const refusal = (status: number, body: Record<string, unknown>): Error =>
  new Error(`Error invoking remote method 'hermes:api': Error: ${status}: ${JSON.stringify(body)}`)

const thread: ProjectsThread = {
  anchorMessageId: 'outcome-1',
  messageCount: 0,
  parentSessionId: 'parent-1',
  projectId: 'project-1',
  state: 'open',
  threadSessionId: 'session-real-1'
}

describe('projects api', () => {
  it('normalizes the live state payload', async () => {
    const rest = vi.fn(async () => ({
      rolesState: { active_segment_to_root: {}, assignments: {}, roles: [] },
      threads: [thread],
      workItems: [{ assignmentId: 'a1' }]
    }))
    const ctx: ProjectsApiContext = { rest: rest as unknown as RestFn }

    const state = await fetchProjectsState(ctx)

    expect(rest).toHaveBeenCalledWith('/state', undefined)
    expect(state.threads).toEqual([thread])
    expect(state.workItems).toEqual([{ assignmentId: 'a1' }])
    expect(state.rolesState).toEqual({ active_segment_to_root: {}, assignments: {}, roles: [] })
  })

  it('passes an explicit profile and connection scope to the state route', async () => {
    const rest = vi.fn(async () => ({ rolesState: null, threads: [], workItems: [] }))
    const ctx: ProjectsApiContext = { rest: rest as unknown as RestFn }

    await fetchProjectsState(ctx, { connectionId: 'remote-1', profile: 'peer' })

    expect(rest).toHaveBeenCalledWith('/state', { connectionId: 'remote-1', profile: 'peer' })
  })

  it('returns empty state for a missing route or disabled plugin', async () => {
    for (const error of [
      refusal(404, { error: 'not_found', ok: false }),
      refusal(403, { error: 'plugin_disabled', ok: false })
    ]) {
      const ctx: ProjectsApiContext = {
        rest: vi.fn(async () => {
          throw error
        }) as unknown as RestFn
      }

      expect(await fetchProjectsState(ctx)).toEqual({ rolesState: null, threads: [], workItems: [] })
    }
  })

  it('keeps non-disabled refusals and transport failures visible', async () => {
    const unavailable: ProjectsApiContext = {
      rest: vi.fn(async () => {
        throw refusal(503, { error: 'busy', ok: false })
      }) as unknown as RestFn
    }

    await expect(fetchProjectsState(unavailable)).rejects.toBeInstanceOf(ProjectsApiError)

    const transport: ProjectsApiContext = {
      rest: vi.fn(async () => {
        throw new Error('socket closed')
      }) as unknown as RestFn
    }

    await expect(fetchProjectsState(transport)).rejects.toThrow('socket closed')
  })

  it('posts a follow-up to the encoded thread route and returns the real thread', async () => {
    const rest = vi.fn(async () => thread)
    const ctx: ProjectsApiContext = { rest: rest as unknown as RestFn }

    const created = await createFollowUpThread(ctx, 'thread/with space', '  Next step  ')

    expect(rest).toHaveBeenCalledWith('/threads/thread%2Fwith%20space/follow-up', {
      method: 'POST',
      body: { title: 'Next step' }
    })
    expect(created).toEqual(thread)
  })

  it('omits the title field when none is supplied and rejects malformed threads', async () => {
    const rest = vi.fn(async () => thread)
    const ctx: ProjectsApiContext = { rest: rest as unknown as RestFn }

    await createFollowUpThread(ctx, 'settled-1')
    expect(rest).toHaveBeenCalledWith('/threads/settled-1/follow-up', { method: 'POST', body: {} })

    const malformed: ProjectsApiContext = {
      rest: vi.fn(async () => ({ state: 'open' })) as unknown as RestFn
    }

    await expect(createFollowUpThread(malformed, 'settled-1')).rejects.toMatchObject({
      code: 'session_create_failed',
      status: 502
    })
  })

  it('maps follow-up refusals into stable errors and user-facing text', async () => {
    const ctx: ProjectsApiContext = {
      rest: vi.fn(async () => {
        throw refusal(503, { error: 'gateway_unavailable', ok: false })
      }) as unknown as RestFn
    }

    const failure = await createFollowUpThread(ctx, 'settled-1').catch((error: unknown) => error)

    expect(failure).toBeInstanceOf(ProjectsApiError)
    expect(failure).toMatchObject({ code: 'gateway_unavailable', status: 503 })
    expect(followUpErrorMessage(failure)).toBe('Follow up is unavailable while the gateway is offline.')
    expect(followUpErrorMessage(new Error('unexpected'))).toBe('unexpected')
  })
})

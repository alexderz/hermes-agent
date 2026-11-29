import { describe, expect, it } from 'vitest'

import { createApi, projectSafeReceipt } from './api'

describe('projectSafeReceipt', () => {
  it('keeps only the env receipt keys the route accepts', () => {
    expect(
      projectSafeReceipt(
        'secret_env',
        { name: 'API_KEY' },
        { kind: 'secret_env', name: 'API_KEY', path: '/ignored', stored_as: 'API_KEY' }
      )
    ).toEqual({ kind: 'secret_env', name: 'API_KEY', stored_as: 'API_KEY' })
  })

  it('does not invent byte_count when only bytes was returned', () => {
    const receipt = projectSafeReceipt(
      'secret_file',
      { path: '/tmp/value', mode: '0600' },
      { kind: 'secret_file', bytes: 12, saved_to: '/tmp/value' }
    )

    expect(receipt).toEqual({
      bytes: 12,
      kind: 'secret_file',
      mode: '0600',
      path: '/tmp/value',
      saved_to: '/tmp/value'
    })
    expect(receipt).not.toHaveProperty('byte_count')
  })

  it('keeps byte_count only when the native result returned it', () => {
    const receipt = projectSafeReceipt(
      'secret_file',
      { path: '/tmp/value' },
      { byte_count: 7, kind: 'secret_file' }
    )

    expect(receipt).toEqual({ byte_count: 7, kind: 'secret_file', path: '/tmp/value' })
    expect(receipt).not.toHaveProperty('bytes')
  })

  it('refuses a receipt for a question without facts', () => {
    expect(projectSafeReceipt('secret_env', {}, { kind: 'secret_env', name: 'API_KEY' })).toEqual({})
  })
})

describe('createApi refusal envelopes', () => {
  const refusal = (status: number, body: Record<string, unknown>): Error =>
    new Error(`Error invoking remote method 'hermes:api': Error: ${status}: ${JSON.stringify(body)}`)

  it('recovers the refusal the desktop bridge rethrows behind its IPC method name', async () => {
    // The real bridge wraps the route's `409: {json}` inside its own error text, so a
    // start-anchored match reads nothing and every refusal became "Delivery unknown".
    const api = createApi(async () => {
      throw refusal(409, { error: 'nothing_sent', kind: 'refused', ok: false, settled_question_ids: ['q1'] })
    })

    const result = await api.submit('press', ['q1', 'q2'], { q1: 'yes', q2: 'no' })

    expect(result.status).toBe(409)
    expect(result.data).toMatchObject({ error: 'nothing_sent', settled_question_ids: ['q1'] })
  })

  it('keeps reading an unwrapped "<status>: <json>" message', async () => {
    const api = createApi(async () => {
      throw new Error('503: {"ok":false,"error":"busy"}')
    })

    expect((await api.list('session')).status).toBe(503)
  })

  it('never invents a refusal for a failure that carries no status', async () => {
    const api = createApi(async () => {
      throw new Error('socket closed')
    })

    await expect(api.list('session')).rejects.toThrow('socket closed')
  })

  it('recovers a refusal the bridge prefixes with its request tag', async () => {
    // Main logs `[hermes:api POST /api/plugins/x] Error: 409: {...}` on a failed
    // forward, and that tagged text is what a refusal reaches the pane as.
    const api = createApi(async () => {
      throw new Error('[hermes:api POST /api/plugins/session-questions/questions/list] Error: 409: {"error":"conflict","ok":false}')
    })

    const result = await api.list('session')

    expect(result.status).toBe(409)
    expect(result.data).toMatchObject({ error: 'conflict' })
  })

  it('does not read an incidental number with a colon as a status envelope', async () => {
    const api = createApi(async () => {
      throw new Error('timed out after 100: ms')
    })

    await expect(api.list('session')).rejects.toThrow('timed out after 100: ms')
  })
})

import { describe, expect, it, vi } from 'vitest'

import { createApi, projectSafeReceipt, type RequestFn } from './api'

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
    const receipt = projectSafeReceipt('secret_file', { path: '/tmp/value' }, { byte_count: 7, kind: 'secret_file' })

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
      throw new Error(
        '[hermes:api POST /api/plugins/session-questions/questions/list] Error: 409: {"error":"conflict","ok":false}'
      )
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

describe('createApi secret.capture profile routing', () => {
  const rest = vi.fn()
  const mockRequest = () =>
    vi.fn(async (_method: string, _params: Record<string, unknown>) => ({
      kind: 'secret_env',
      name: 'API_KEY',
      stored_as: 'API_KEY'
    }))

  it('omits profile only when no profile getter is given or it returns blank/null/undefined', async () => {
    const request = mockRequest()
    const rpc = request as unknown as RequestFn

    await createApi(rest, rpc).captureSecret('s1', 'q1', 'val-1')
    await createApi(rest, rpc, () => '   ').captureSecret('s1', 'q2', 'val-2')
    await createApi(rest, rpc, () => null).captureSecret('s1', 'q3', 'val-3')
    await createApi(rest, rpc, () => undefined).captureSecret('s1', 'q4', 'val-4')

    expect(request.mock.calls).toEqual([
      ['secret.capture', { question_id: 'q1', session_id: 's1', value: 'val-1' }],
      ['secret.capture', { question_id: 'q2', session_id: 's1', value: 'val-2' }],
      ['secret.capture', { question_id: 'q3', session_id: 's1', value: 'val-3' }],
      ['secret.capture', { question_id: 'q4', session_id: 's1', value: 'val-4' }]
    ])
  })

  it('passes the trimmed active profile including default and tracks live profile switches', async () => {
    let active: null | string = '  secondary  '
    const request = mockRequest()
    const api = createApi(rest, request as unknown as RequestFn, () => active)

    await api.captureSecret('s-unattached', 'q-sec', 'val-sec')
    active = 'work'
    await api.captureSecret('s-work', 'q-work', 'val-work')
    active = '  default  '
    await api.captureSecret('s-def', 'q-def', 'val-def')

    expect(request.mock.calls).toEqual([
      ['secret.capture', { profile: 'secondary', question_id: 'q-sec', session_id: 's-unattached', value: 'val-sec' }],
      ['secret.capture', { profile: 'work', question_id: 'q-work', session_id: 's-work', value: 'val-work' }],
      ['secret.capture', { profile: 'default', question_id: 'q-def', session_id: 's-def', value: 'val-def' }]
    ])
  })
})

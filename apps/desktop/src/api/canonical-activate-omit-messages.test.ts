import { JsonRpcGatewayClient } from '@hermes/shared'
import { afterEach, expect, test, vi } from 'vitest'

import { CanonicalDesktopProtocol } from './canonical-protocol'
import { HermesGateway } from './client'

afterEach(() => {
  vi.restoreAllMocks()
})

test('session.activate preserves omit_messages: true', () => {
  const frame = new CanonicalDesktopProtocol().prepare('session.activate', {
    omit_messages: true,
    profile: 'work',
    session_id: 's'
  })

  expect(new CanonicalDesktopProtocol().wire('session.activate', frame)).toBe('session.resume')
  expect(frame).toEqual({
    omit_messages: true,
    profile: 'work',
    session_id: 's',
    source: 'desktop'
  })
})

test('session.activate preserves omit_messages: false', () => {
  const frame = new CanonicalDesktopProtocol().prepare('session.activate', {
    omit_messages: false,
    session_id: 's'
  })

  expect(frame).toEqual({
    omit_messages: false,
    session_id: 's',
    source: 'desktop'
  })
})

test('session.activate leaves omit_messages off when the caller did not pass it', () => {
  const frame = new CanonicalDesktopProtocol().prepare('session.activate', { session_id: 's' })

  expect(frame).toEqual({ session_id: 's', source: 'desktop' })
  expect(frame).not.toHaveProperty('omit_messages')
})

test('a canonical session.activate forwards omit_messages on the resume wire', async () => {
  vi.spyOn(JsonRpcGatewayClient.prototype, 'connect').mockResolvedValue()

  const wire = vi.spyOn(JsonRpcGatewayClient.prototype, 'request').mockResolvedValue({
    info: {},
    messages: [],
    prompts: [],
    session_id: 's',
    stored_session_id: 's'
  } as never)

  const client = new HermesGateway()

  await client.connect('ws://localhost/api/ws?native_dial=fixture&ticket=fixture')
  await client.request('session.activate', { omit_messages: true, profile: 'work', session_id: 's' })

  expect(wire).toHaveBeenCalledWith(
    'session.resume',
    expect.objectContaining({
      omit_messages: true,
      profile: 'work',
      session_id: 's',
      source: 'desktop'
    }),
    expect.anything(),
    undefined
  )
})

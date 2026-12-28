import { useStore } from '@nanostores/react'
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { useRuntimeMessageRepository } from '@/app/chat/runtime-repository'
import type { ServerRequestContext } from '@/app/session/hooks/use-message-stream/gateway-event/server-request-context'
import { handleServerRequest } from '@/app/session/hooks/use-message-stream/gateway-event/server-requests'
import { I18nProvider } from '@/i18n'
import { type ChatMessage, restorePendingClarifyToolCall } from '@/lib/chat-messages'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $gateway } from '@/store/gateway'
import { $notifications, clearNotifications } from '@/store/notifications'
import { $activeGatewayProfile } from '@/store/profile'
import {
  $secretRequest,
  clearAllPrompts,
  clearSecretRequest,
  readSecretDraft,
  type SecretRequest,
  setSecretRequest
} from '@/store/prompts'
import { hasOpenServerRequest, rememberServerRequest, resetServerRequestsForTests } from '@/store/server-requests'
import { $activeSessionId, $connection } from '@/store/session'

import { SecretCard } from './secret-card'

const request: SecretRequest = {
  connectionId: 'conn-a',
  profile: 'default',
  sessionId: 's1',
  requestId: 'r1',
  envVar: 'TEST_KEY',
  prompt: 'Enter key'
}

const tree = (r: SecretRequest) => (
  <I18nProvider configClient={null}>
    <SecretCard key={JSON.stringify(r)} request={r} />
  </I18nProvider>
)

function ActiveSecret() {
  const active = useStore($secretRequest)

  return active ? (
    <SecretCard
      key={JSON.stringify([active.connectionId, active.profile, active.sessionId, active.requestId])}
      request={active}
    />
  ) : null
}

afterEach(() => {
  cleanup()
  clearAllPrompts()
  clearNotifications()
  resetServerRequestsForTests()
  $gateway.set(null)
  $activeSessionId.set(null)
  $activeGatewayProfile.set('default')
  $connection.set(null)
})

describe('inline secret entry', () => {
  it('keeps an in-memory draft across blur, visibility, scroll and session remount; isolates it by scope', () => {
    setSecretRequest(request)
    const respond = vi.fn()
    rememberServerRequest({ id: 'r1', method: 'secret', params: {}, respond, fail: vi.fn() })
    $gateway.set({ request: vi.fn() } as never)
    const view = render(tree(request))
    const input = screen.getByLabelText('TEST_KEY') as HTMLInputElement
    fireEvent.change(input, { target: { value: 'dummy-value' } })
    act(() => setSecretRequest({ ...request })) // open_requests replay of the same request
    expect(readSecretDraft(request)).toBe('dummy-value')
    fireEvent.blur(input)
    fireEvent(window.document, new Event('visibilitychange'))
    fireEvent.scroll(window)
    fireEvent.keyDown(input, { key: 'Escape' })
    fireEvent.pointerDown(window.document.body)
    expect(respond).not.toHaveBeenCalled()
    expect(input.value).toBe('dummy-value')
    const other = { ...request, sessionId: 's2', requestId: 'r2', profile: 'other' }
    expect(readSecretDraft({ ...request, profile: 'other' })).toBe('')
    expect(readSecretDraft({ ...request, connectionId: 'conn-b' })).toBe('')
    expect(readSecretDraft({ ...request, sessionId: 's2' })).toBe('')
    expect(readSecretDraft({ ...request, requestId: 'r2' })).toBe('')
    view.rerender(tree(other))
    expect((screen.getByLabelText('TEST_KEY') as HTMLInputElement).value).toBe('')
    view.rerender(tree(request))
    expect((screen.getByLabelText('TEST_KEY') as HTMLInputElement).value).toBe('dummy-value')
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect(respond).toHaveBeenCalledExactlyOnceWith({ value: 'dummy-value' })
    expect(readSecretDraft(request)).toBe('')
  })

  it('keeps each session draft when the active session changes away and back', () => {
    const other = { ...request, sessionId: 's2', requestId: 'r2', profile: 'other' }
    $activeSessionId.set('s1')
    $connection.set({ connectionId: 'conn-a', mode: 'ssh' } as never)
    setSecretRequest(request)
    setSecretRequest(other)
    render(
      <I18nProvider configClient={null}>
        <ActiveSecret />
      </I18nProvider>
    )
    fireEvent.change(screen.getByLabelText('TEST_KEY'), { target: { value: 'dummy-a' } })
    act(() => {
      $activeSessionId.set('s2')
      $activeGatewayProfile.set('other')
    })
    expect((screen.getByLabelText('TEST_KEY') as HTMLInputElement).value).toBe('')
    fireEvent.change(screen.getByLabelText('TEST_KEY'), { target: { value: 'dummy-b' } })
    act(() => {
      $activeSessionId.set('s1')
      $activeGatewayProfile.set('default')
    })
    expect((screen.getByLabelText('TEST_KEY') as HTMLInputElement).value).toBe('dummy-a')
    act(() => {
      $activeSessionId.set('s2')
      $activeGatewayProfile.set('other')
    })
    expect((screen.getByLabelText('TEST_KEY') as HTMLInputElement).value).toBe('dummy-b')
  })

  it('wipes drafts on cancellation, including backend withdrawal', () => {
    setSecretRequest(request)
    const respond = vi.fn()
    rememberServerRequest({ id: 'r1', method: 'secret', params: {}, respond, fail: vi.fn() })
    $gateway.set({ request: vi.fn() } as never)
    const view = render(tree(request))
    fireEvent.change(screen.getByLabelText('TEST_KEY'), { target: { value: 'dummy-value' } })
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(respond).toHaveBeenCalledExactlyOnceWith({ value: '' })
    expect(readSecretDraft(request)).toBe('')
    view.unmount()
    setSecretRequest(request)
    render(tree(request))
    fireEvent.change(screen.getByLabelText('TEST_KEY'), { target: { value: 'other-dummy' } })
    act(() => clearSecretRequest('s1', 'r1', request))
    expect(readSecretDraft(request)).toBe('')
  })

  it('keeps an open draft across a stale running=false prompt cleanup', () => {
    setSecretRequest(request)
    rememberServerRequest({ id: 'r1', method: 'secret', params: {}, respond: vi.fn(), fail: vi.fn() })
    const view = render(tree(request))
    fireEvent.change(screen.getByLabelText('TEST_KEY'), { target: { value: 'dummy-value' } })
    clearAllPrompts('s1', 'turn-end', true, request)
    expect(readSecretDraft(request)).toBe('dummy-value')
    view.unmount()
  })

  it.each(['Save', 'Cancel'])(
    'wipes a stale draft and gives neutral feedback when %s finds no open server request',
    action => {
      setSecretRequest(request)
      $gateway.set({ request: vi.fn() } as never)
      render(tree(request))
      const input = screen.getByLabelText('TEST_KEY') as HTMLInputElement
      fireEvent.change(input, { target: { value: 'dummy-stale' } })
      fireEvent.click(screen.getByRole('button', { name: action }))
      expect(input.value).toBe('')
      expect(readSecretDraft(request)).toBe('')
      expect($notifications.get()).toMatchObject([{ kind: 'info', message: 'This request is no longer open.' }])
      expect(JSON.stringify($notifications.get())).not.toContain('dummy-stale')
      fireEvent.click(screen.getByRole('button', { name: action }))
      expect($notifications.get()).toHaveLength(1)
    }
  )

  it('keeps card and draft open on offline Save with reconnect toast, then succeeds after reconnect', () => {
    $activeSessionId.set('s1')
    $connection.set({ connectionId: 'conn-a', mode: 'ssh' } as never)
    setSecretRequest(request)
    const respond = vi.fn().mockReturnValueOnce(false).mockReturnValueOnce(true)
    rememberServerRequest({ id: 'r1', method: 'secret', params: {}, respond, fail: vi.fn() })
    $gateway.set({ request: vi.fn() } as never)
    render(
      <I18nProvider configClient={null}>
        <ActiveSecret />
      </I18nProvider>
    )

    const input = screen.getByLabelText('TEST_KEY') as HTMLInputElement
    fireEvent.change(input, { target: { value: 'dummy-offline' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(respond).toHaveBeenCalledExactlyOnceWith({ value: 'dummy-offline' })
    expect($secretRequest.get()?.requestId).toBe('r1')
    expect(input.value).toBe('dummy-offline')
    expect(readSecretDraft(request)).toBe('dummy-offline')
    expect(hasOpenServerRequest('r1')).toBe(true)
    expect($notifications.get()).toMatchObject([
      {
        kind: 'error',
        title: 'Could not send secret',
        message: 'Hermes is offline right now. Reconnect, then send it again.',
        action: { label: 'Reconnect' }
      }
    ])
    expect($notifications.get()[0]?.action?.onClick).toEqual(expect.any(Function))
    expect(JSON.stringify($notifications.get())).not.toContain('dummy-offline')
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(respond).toHaveBeenCalledTimes(2)
    expect(respond).toHaveBeenNthCalledWith(2, { value: 'dummy-offline' })
    expect($secretRequest.get()).toBeNull()
    expect(screen.queryByLabelText('TEST_KEY')).toBeNull()
    expect(readSecretDraft(request)).toBe('')
    expect(hasOpenServerRequest('r1')).toBe(false)
  })

  it('forgets the open server request and clears card on offline Cancel', () => {
    $activeSessionId.set('s1')
    $connection.set({ connectionId: 'conn-a', mode: 'ssh' } as never)
    setSecretRequest(request)
    const respond = vi.fn().mockReturnValue(false)
    rememberServerRequest({ id: 'r1', method: 'secret', params: {}, respond, fail: vi.fn() })
    $gateway.set({ request: vi.fn() } as never)
    render(
      <I18nProvider configClient={null}>
        <ActiveSecret />
      </I18nProvider>
    )

    fireEvent.change(screen.getByLabelText('TEST_KEY'), { target: { value: 'dummy-offline-cancel' } })
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    expect(respond).toHaveBeenCalledExactlyOnceWith({ value: '' })
    expect(hasOpenServerRequest('r1')).toBe(false)
    expect($secretRequest.get()).toBeNull()
    expect(screen.queryByLabelText('TEST_KEY')).toBeNull()
    expect(readSecretDraft(request)).toBe('')
    expect($notifications.get()).toEqual([])
  })

  it('clears the card and shows neutral feedback on Save when the request is already closed', () => {
    $activeSessionId.set('s1')
    $connection.set({ connectionId: 'conn-a', mode: 'ssh' } as never)
    setSecretRequest(request)
    $gateway.set({ request: vi.fn() } as never)
    render(
      <I18nProvider configClient={null}>
        <ActiveSecret />
      </I18nProvider>
    )

    fireEvent.change(screen.getByLabelText('TEST_KEY'), { target: { value: 'dummy-closed' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))

    expect(hasOpenServerRequest('r1')).toBe(false)
    expect($secretRequest.get()).toBeNull()
    expect(screen.queryByLabelText('TEST_KEY')).toBeNull()
    expect(readSecretDraft(request)).toBe('')
    expect($notifications.get()).toMatchObject([{ kind: 'info', message: 'This request is no longer open.' }])
    expect(JSON.stringify($notifications.get())).not.toContain('dummy-closed')
  })

  it('projects one request-bound clarify row and retains its binding through runtime normalization', () => {
    const base: ChatMessage[] = [
      {
        id: 'm1',
        role: 'assistant',
        pending: true,
        parts: [
          {
            type: 'tool-call',
            toolName: 'clarify',
            toolCallId: 'call1',
            args: { secret_env: 'TEST_KEY' },
            argsText: '{}'
          }
        ]
      }
    ]

    const first = restorePendingClarifyToolCall(base, { tool_id: 'r1', args: {} }).messages
    const replay = restorePendingClarifyToolCall(first, { tool_id: 'r1', args: {} }).messages
    const parts = replay.flatMap(message => message.parts.filter(part => part.type === 'tool-call'))
    expect(parts).toHaveLength(1)
    expect(parts[0]).toMatchObject({ clarifyRequestId: 'r1' })
    const { result } = renderHook(() => useRuntimeMessageRepository(replay))
    expect(result.current.messages[0].message.content[0]).toMatchObject({ clarifyRequestId: 'r1' })
  })
})

describe('delegated secret provenance', () => {
  const deps: ServerRequestContext['deps'] = {
    activeSessionIdRef: { current: 's1' },
    sessionInterrupted: () => false,
    sessionStateByRuntimeIdRef: { current: new Map() },
    updateSessionState: (_sid, update) => update(createClientSessionState('s1')),
    upsertToolCall: () => undefined
  }

  const provenance = {
    caller_kind: 'operator',
    destination_summary: 'profile .env as WEATHER_TOKEN',
    requested_by: 'model',
    runtime: 'codex',
    session_id: 'sess-prov'
  }

  function delegatedRequest(extra: Record<string, unknown> = {}): SecretRequest {
    return {
      ...request,
      envVar: 'WEATHER_TOKEN',
      prompt: 'Model wording stays outside the provenance panel',
      provenance: {
        callerKind: 'operator',
        destinationSummary: 'profile .env as WEATHER_TOKEN',
        requestedBy: 'model',
        runtime: 'codex',
        sessionId: 'sess-prov',
        ...extra
      }
    }
  }

  function openFromWire(metadata: unknown) {
    $activeSessionId.set('s1')
    $activeGatewayProfile.set('default')
    $connection.set({ connectionId: 'conn-a', mode: 'ssh' } as never)
    handleServerRequest(
      {
        connectionId: 'conn-a',
        fail: vi.fn(),
        id: 'r-prov',
        method: 'secret',
        params: {
          env_var: 'WEATHER_TOKEN',
          metadata,
          prompt: 'Enter the token',
          session_id: 's1'
        },
        profile: 'default',
        respond: vi.fn()
      },
      deps,
      's1'
    )
  }

  it('parses machine-supplied provenance, including repeat refusal and an existing-key fingerprint', () => {
    openFromWire({
      provenance: {
        ...provenance,
        existing_key_fingerprint: { algorithm: 'sha256', prefix: 'a1b2c3d4e5f6' },
        repeat_refusal: { key: 'WEATHER_TOKEN', minutes_ago: 0 }
      }
    })

    expect($secretRequest.get()?.provenance).toEqual({
      callerKind: 'operator',
      destinationSummary: 'profile .env as WEATHER_TOKEN',
      existingKeyFingerprint: { algorithm: 'sha256', prefix: 'a1b2c3d4e5f6' },
      repeatRefusal: { key: 'WEATHER_TOKEN', minutesAgo: 0 },
      requestedBy: 'model',
      runtime: 'codex',
      sessionId: 'sess-prov'
    })
  })

  it('leaves blank or whitespace-only mandatory provenance unanswered', () => {
    const respond = vi.fn()
    const fields = ['requested_by', 'session_id', 'runtime', 'caller_kind', 'destination_summary'] as const

    for (const blank of ['', '   ', '\n\t ']) {
      for (const field of fields) {
        clearSecretRequest()
        resetServerRequestsForTests()
        respond.mockClear()
        handleServerRequest(
          {
            connectionId: 'conn-a',
            fail: vi.fn(),
            id: 'r-blank',
            method: 'secret',
            params: {
              env_var: 'WEATHER_TOKEN',
              metadata: { provenance: { ...provenance, [field]: blank } },
              prompt: 'Enter the token',
              session_id: 's1'
            },
            profile: 'default',
            respond
          },
          deps,
          's1'
        )
        expect($secretRequest.get()).toBeFalsy()
        expect(hasOpenServerRequest('r-blank')).toBe(false)
        expect(respond).not.toHaveBeenCalled()
      }
    }

    clearSecretRequest()
    resetServerRequestsForTests()
    openFromWire({
      provenance: { ...provenance, repeat_refusal: { key: '  ', minutes_ago: 1 } }
    })
    expect($secretRequest.get()).toBeFalsy()
    expect(hasOpenServerRequest('r-prov')).toBe(false)

    clearSecretRequest()
    resetServerRequestsForTests()
    openFromWire({
      provenance: { ...provenance, existing_key_fingerprint: { algorithm: ' ', prefix: 'abc' } }
    })
    expect($secretRequest.get()).toBeFalsy()
    expect(hasOpenServerRequest('r-prov')).toBe(false)
  })

  it('leaves malformed provenance unanswered instead of opening a card', () => {
    const respond = vi.fn()

    handleServerRequest(
      {
        connectionId: 'conn-a',
        fail: vi.fn(),
        id: 'r-prov',
        method: 'secret',
        params: {
          env_var: 'WEATHER_TOKEN',
          metadata: { provenance: 'spoofed' },
          prompt: 'Enter the token',
          session_id: 's1'
        },
        profile: 'default',
        respond
      },
      deps,
      's1'
    )

    expect($secretRequest.get()).toBeFalsy()
    expect(hasOpenServerRequest('r-prov')).toBe(false)
    expect(respond).not.toHaveBeenCalled()

    clearSecretRequest()
    resetServerRequestsForTests()
    openFromWire({ provenance: { requested_by: 1, session_id: null } })
    expect($secretRequest.get()).toBeFalsy()
    expect(hasOpenServerRequest('r-prov')).toBe(false)
  })

  it('keeps a renderable panel when only optional provenance fields are invalid', () => {
    openFromWire({
      provenance: {
        ...provenance,
        existing_key_fingerprint: { algorithm: 'sha256' },
        repeat_refusal: { key: 'WEATHER_TOKEN', minutes_ago: -1 }
      }
    })

    expect($secretRequest.get()?.provenance).toEqual({
      callerKind: 'operator',
      destinationSummary: 'profile .env as WEATHER_TOKEN',
      requestedBy: 'model',
      runtime: 'codex',
      sessionId: 'sess-prov'
    })
    expect(hasOpenServerRequest('r-prov')).toBe(true)
  })

  it('renders requested-by-model facts apart from the model prompt', () => {
    const view = render(tree(delegatedRequest()))
    const panel = view.container.querySelector('[data-slot="secret-provenance"]')

    expect(panel?.textContent).toContain('Requested by model')
    expect(panel?.textContent).toContain('sess-prov')
    expect(panel?.textContent).toContain('codex')
    expect(panel?.textContent).toContain('operator')
    expect(panel?.textContent).toContain('profile .env as WEATHER_TOKEN')
    expect(panel?.textContent).not.toContain('Model wording stays outside the provenance panel')
    expect(screen.getByText('Chat')).toBeTruthy()
    expect(screen.getByText('Runtime')).toBeTruthy()
    expect(screen.getByText('Caller')).toBeTruthy()
    expect(screen.getByText('Destination')).toBeTruthy()
  })

  it.each([
    [0, 'You refused WEATHER_TOKEN less than a minute ago'],
    [1, 'You refused WEATHER_TOKEN 1 minute ago'],
    [12, 'You refused WEATHER_TOKEN 12 minutes ago']
  ])('warns when the same key was refused %s minutes ago', (minutes: number, expected: string) => {
    render(tree(delegatedRequest({ repeatRefusal: { key: 'WEATHER_TOKEN', minutesAgo: minutes } })))

    expect(screen.getByRole('status').textContent).toBe(expected)
  })

  it('requires an explicit overwrite confirmation before Save, and Cancel never confirms', () => {
    const respond = vi.fn()

    const parked = delegatedRequest({
      existingKeyFingerprint: { algorithm: 'sha256', prefix: 'a1b2c3d4e5f6' }
    })

    setSecretRequest(parked)
    rememberServerRequest({ fail: vi.fn(), id: 'r1', method: 'secret', params: {}, respond })
    $gateway.set({ request: vi.fn() } as never)
    render(tree(parked))

    expect(screen.getByRole('alert').textContent).toContain('WEATHER_TOKEN')
    expect(screen.getByRole('alert').textContent).toContain('SHA256 prefix: a1b2c3d4e5f6')

    const input = screen.getByLabelText('WEATHER_TOKEN')
    const save = screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement
    const box = screen.getByRole('checkbox') as HTMLInputElement

    expect(box.type).toBe('checkbox')
    expect(box.checked).toBe(false)
    fireEvent.change(input, { target: { value: 'dummy-value' } })
    expect(save.disabled).toBe(true)
    fireEvent.submit(input.closest('form')!)
    expect(respond).not.toHaveBeenCalled()

    fireEvent.click(box)
    expect(save.disabled).toBe(false)
    fireEvent.click(save)
    expect(respond).toHaveBeenCalledExactlyOnceWith({ confirm_overwrite: true, value: 'dummy-value' })
    expect(JSON.stringify($notifications.get())).not.toContain('dummy-value')
    expect(readSecretDraft(parked)).toBe('')

    cleanup()
    respond.mockClear()
    clearNotifications()
    setSecretRequest(parked)
    rememberServerRequest({ fail: vi.fn(), id: 'r1', method: 'secret', params: {}, respond })
    $gateway.set({ request: vi.fn() } as never)
    render(tree(parked))
    fireEvent.change(screen.getByLabelText('WEATHER_TOKEN'), { target: { value: 'dummy-cancel' } })
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(respond).toHaveBeenCalledExactlyOnceWith({ value: '' })
    expect(JSON.stringify(respond.mock.calls)).not.toContain('confirm_overwrite')
    expect(JSON.stringify(respond.mock.calls)).not.toContain('dummy-cancel')
  })

  it('leaves a non-delegated secret card without a provenance panel', () => {
    const view = render(tree(request))

    expect(view.container.querySelector('[data-slot="secret-provenance"]')).toBeNull()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })
})

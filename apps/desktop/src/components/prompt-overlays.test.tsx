import { JsonRpcRequestChannel } from '@hermes/shared'
import { useStore } from '@nanostores/react'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ServerRequestContext } from '@/app/session/hooks/use-message-stream/gateway-event/server-request-context'
import { handleServerRequest } from '@/app/session/hooks/use-message-stream/gateway-event/server-requests'
import { SecretCard } from '@/components/assistant-ui/clarify/secret-card'
import { I18nProvider } from '@/i18n'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $gateway } from '@/store/gateway'
import { notify, notifyError } from '@/store/notifications'
import {
  $secretRequest,
  $sudoRequest,
  clearAllPrompts,
  sessionSecretRequest,
  sessionVaultCodeRequest,
  sessionVaultSaveLoginRequest,
  sessionVaultUnlockRequest,
  setSecretRequest,
  setSudoRequest,
  setVaultCodeRequest,
  setVaultSaveLoginRequest,
  setVaultUnlockRequest
} from '@/store/prompts'
import { hasOpenServerRequest, rememberServerRequest, resetServerRequestsForTests } from '@/store/server-requests'
import { $activeSessionId } from '@/store/session'

import { AppPromptOverlays, PromptOverlays } from './prompt-overlays'

vi.mock('@/lib/haptics', () => ({ triggerHaptic: vi.fn() }))
vi.mock('@/store/notifications', () => ({ notify: vi.fn(), notifyError: vi.fn() }))

function SecretHarness({ sessionId }: { sessionId: string | null }) {
  const request = useStore(sessionSecretRequest(sessionId))

  return request ? <SecretCard key={request.requestId} request={request} /> : null
}

function renderPrompts(sessionId: string | null = 's1') {
  render(
    <I18nProvider configClient={null}>
      <PromptOverlays sessionId={sessionId} />
      <SecretHarness sessionId={sessionId} />
    </I18nProvider>
  )
}

beforeEach(() => {
  resetServerRequestsForTests()
})

afterEach(() => {
  cleanup()
  clearAllPrompts()
  resetServerRequestsForTests()
  $activeSessionId.set(null)
  $gateway.set(null)
  vi.clearAllMocks()
})

describe('PromptOverlays', () => {
  it('answers a Bot Screen install sudo card once from the app shell while a chat is mounted', async () => {
    const respond = vi.fn()

    const deps: ServerRequestContext['deps'] = {
      activeSessionIdRef: { current: 's1' },
      sessionInterrupted: () => false,
      sessionStateByRuntimeIdRef: { current: new Map() },
      updateSessionState: (_sid, update) => update(createClientSessionState('s1')),
      upsertToolCall: () => undefined
    }

    $activeSessionId.set('s1')
    $gateway.set({ request: vi.fn() } as never)
    expect(
      handleServerRequest(
        {
          fail: vi.fn(),
          id: 'bot-screen-install',
          method: 'display.install.sudo',
          params: {},
          profile: 'default',
          respond
        },
        deps,
        null
      )
    ).toBe(true)

    // The window shell's sessionless overlay beside a live chat's own overlay.
    render(
      <I18nProvider configClient={null}>
        <AppPromptOverlays />
        <PromptOverlays sessionId="s1" />
      </I18nProvider>
    )

    expect(screen.getAllByRole('dialog')).toHaveLength(1)
    fireEvent.change(screen.getByPlaceholderText('sudo password'), { target: { value: 'pw' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => expect(respond).toHaveBeenCalledExactlyOnceWith({ value: 'pw' }))
    expect(hasOpenServerRequest('bot-screen-install')).toBe(false)
  })

  it('shows the full command from the sudo request before accepting a password', () => {
    const command = `sudo install -m 755 '${'/tmp/path segment/'.repeat(24)}helper' /usr/local/bin/helper\n&& sudo /usr/local/bin/helper --version`
    const respond = vi.fn()

    const deps: ServerRequestContext['deps'] = {
      activeSessionIdRef: { current: 's1' },
      sessionInterrupted: () => false,
      sessionStateByRuntimeIdRef: { current: new Map() },
      updateSessionState: (_sid, update) => update(createClientSessionState('s1')),
      upsertToolCall: () => undefined
    }

    $activeSessionId.set('s1')
    $gateway.set({ request: vi.fn() } as never)
    handleServerRequest(
      {
        fail: vi.fn(),
        id: 'sudo-command',
        method: 'sudo',
        params: { command, session_id: 's1' },
        profile: 'default',
        respond
      },
      deps,
      's1'
    )
    renderPrompts()

    const preview = screen.getByRole('region', { name: 'Command' })
    const password = screen.getByPlaceholderText('sudo password')

    expect(preview.textContent).toBe(command)
    expect(preview.compareDocumentPosition(password) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(respond).not.toHaveBeenCalled()

    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
    expect(respond).toHaveBeenCalledExactlyOnceWith({ value: '' })
  })

  it('answers the live sudo request with an empty value on Cancel and clears the dialog', async () => {
    const respond = vi.fn()
    const request = vi.fn()

    $activeSessionId.set('s1')
    $gateway.set({ request } as never)
    rememberServerRequest({ fail: vi.fn(), id: 'sudo-1', method: 'sudo', params: {}, respond })
    setSudoRequest({ requestId: 'sudo-1', sessionId: 's1' })

    renderPrompts()

    expect(screen.getByText('Administrator password')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    await waitFor(() => expect($sudoRequest.get()).toBeNull())
    expect(respond).toHaveBeenCalledWith({ value: '' })
    expect(hasOpenServerRequest('sudo-1')).toBe(false)
    expect(request).not.toHaveBeenCalled()
    expect(notifyError).not.toHaveBeenCalled()
  })

  it('keeps a sudo card open when its socket dropped, then sends the password once it is back', async () => {
    const channel = new JsonRpcRequestChannel()
    const sent: string[] = []
    const transport = { send: (text: string) => void sent.push(text) }

    channel.attach(transport)
    channel.onRequest(req => {
      rememberServerRequest(req)
      setSudoRequest({ requestId: req.id, sessionId: 's1' })
    })
    channel.handleFrame(JSON.stringify({ id: 'sudo-1', jsonrpc: '2.0', method: 'sudo', params: { session_id: 's1' } }))
    channel.detach(new Error('socket closed'))

    $activeSessionId.set('s1')
    $gateway.set({ request: vi.fn() } as never)
    renderPrompts()

    fireEvent.change(screen.getByPlaceholderText('sudo password'), { target: { value: 'pw' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    // Nothing reached a backend: the card stays up to answer again and says why.
    await waitFor(() => expect(notifyError).toHaveBeenCalledTimes(1))
    expect(sent).toEqual([])
    expect($sudoRequest.get()).toMatchObject({ requestId: 'sudo-1' })
    expect(hasOpenServerRequest('sudo-1')).toBe(true)
    expect(String(vi.mocked(notifyError).mock.calls[0][0])).toContain('Hermes is offline right now')

    channel.attach(transport)
    fireEvent.change(screen.getByPlaceholderText('sudo password'), { target: { value: 'pw' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))

    await waitFor(() => expect($sudoRequest.get()).toBeNull())
    expect(sent.map(frame => JSON.parse(frame))).toEqual([{ id: 'sudo-1', jsonrpc: '2.0', result: { value: 'pw' } }])
    expect(hasOpenServerRequest('sudo-1')).toBe(false)
  })

  it('closes a sudo or vault card on Escape while its socket is down', async () => {
    const cards = [
      { card: () => $sudoRequest.get(), show: (id: string) => setSudoRequest({ requestId: id, sessionId: 's1' }) },
      {
        card: () => sessionVaultUnlockRequest('s1').get(),
        show: (id: string) =>
          setVaultUnlockRequest({ backend: 'bitwarden', displayName: 'Bitwarden', requestId: id, sessionId: 's1' })
      },
      {
        card: () => sessionVaultSaveLoginRequest('s1').get(),
        show: (id: string) =>
          setVaultSaveLoginRequest({ origin: 'https://github.com', requestId: id, sessionId: 's1', site: 'github.com' })
      },
      {
        card: () => sessionVaultCodeRequest('s1').get(),
        show: (id: string) => setVaultCodeRequest({ hint: '', requestId: id, sessionId: 's1', site: 'github.com' })
      }
    ]

    $activeSessionId.set('s1')
    $gateway.set({ request: vi.fn() } as never)

    for (const [index, { card, show }] of cards.entries()) {
      const id = `card-${index}`
      const channel = new JsonRpcRequestChannel()
      const sent: string[] = []

      channel.attach({ send: (text: string) => void sent.push(text) })
      channel.onRequest(req => rememberServerRequest(req))
      channel.handleFrame(JSON.stringify({ id, jsonrpc: '2.0', method: 'prompt', params: { session_id: 's1' } }))
      channel.detach(new Error('socket closed'))
      show(id)
      renderPrompts()

      // A refusal needs no answer: the card closes locally and the backend times out the request.
      fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })

      await waitFor(() => expect(card()).toBeNull())
      expect(sent).toEqual([])
      expect(hasOpenServerRequest(id)).toBe(false)
      cleanup()
    }

    expect(notifyError).not.toHaveBeenCalled()
  })

  it('dismisses a stale sudo dialog when the gateway no longer has the request open', async () => {
    const request = vi.fn()

    $activeSessionId.set('s1')
    $gateway.set({ request } as never)
    // No server request registered under this id: it expired / was cancelled.
    setSudoRequest({ requestId: 'sudo-1', sessionId: 's1' })

    renderPrompts()

    expect(screen.getByText('Administrator password')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    await waitFor(() => expect($sudoRequest.get()).toBeNull())
    expect(request).not.toHaveBeenCalled()
    expect(notifyError).not.toHaveBeenCalled()
  })

  it('does not skip secret entry on Escape after a focus handoff', () => {
    const respond = vi.fn()
    $activeSessionId.set('s1')
    $gateway.set({ request: vi.fn() } as never)
    rememberServerRequest({ fail: vi.fn(), id: 'secret-handoff', method: 'secret', params: {}, respond })
    setSecretRequest({ envVar: 'TEST_SECRET', prompt: 'Paste a secret', requestId: 'secret-handoff', sessionId: 's1' })
    renderPrompts()

    const input = screen.getByPlaceholderText('TEST_SECRET')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(input.closest('[data-slot="secret-inline"]')).toBeTruthy()
    expect(window.document.activeElement).not.toBe(input)
    fireEvent.change(input, { target: { value: 'dummy-value' } })
    fireEvent.blur(input)
    fireEvent.keyDown(input, { key: 'Escape' })

    expect(respond).not.toHaveBeenCalled()
    expect((input as HTMLInputElement).value).toBe('dummy-value')
    expect($secretRequest.get()?.requestId).toBe('secret-handoff')
  })

  it('keeps an inline secret card through Escape while its socket is down', () => {
    const channel = new JsonRpcRequestChannel()
    const sent: string[] = []

    channel.attach({ send: (text: string) => void sent.push(text) })
    channel.onRequest(req => rememberServerRequest(req))
    channel.handleFrame(
      JSON.stringify({ id: 'secret-down', jsonrpc: '2.0', method: 'prompt', params: { session_id: 's1' } })
    )
    channel.detach(new Error('socket closed'))

    $activeSessionId.set('s1')
    $gateway.set({ request: vi.fn() } as never)
    setSecretRequest({ envVar: 'TEST_SECRET', prompt: 'p', requestId: 'secret-down', sessionId: 's1' })
    renderPrompts()

    const input = screen.getByPlaceholderText('TEST_SECRET')

    expect(screen.queryByRole('dialog')).toBeNull()
    expect(input.closest('[data-slot="secret-inline"]')).toBeTruthy()
    fireEvent.keyDown(input, { key: 'Escape' })

    expect($secretRequest.get()?.requestId).toBe('secret-down')
    expect(sent).toEqual([])
    expect(hasOpenServerRequest('secret-down')).toBe(true)
    expect(notifyError).not.toHaveBeenCalled()
  })

  it('answers the live secret request with an empty value on Cancel and clears the dialog', async () => {
    const respond = vi.fn()
    const request = vi.fn()

    $activeSessionId.set('s1')
    $gateway.set({ request } as never)
    rememberServerRequest({ fail: vi.fn(), id: 'secret-1', method: 'secret', params: {}, respond })
    setSecretRequest({ envVar: 'TEST_SECRET', prompt: 'Paste a secret', requestId: 'secret-1', sessionId: 's1' })

    renderPrompts()

    expect(screen.getByText('TEST_SECRET')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    await waitFor(() => expect($secretRequest.get()).toBeNull())
    expect(respond).toHaveBeenCalledWith({ value: '' })
    expect(hasOpenServerRequest('secret-1')).toBe(false)
    expect(request).not.toHaveBeenCalled()
    expect(notifyError).not.toHaveBeenCalled()
  })

  it('dismisses a stale secret card with neutral feedback when the request is no longer open', async () => {
    const request = vi.fn()

    $activeSessionId.set('s1')
    $gateway.set({ request } as never)
    setSecretRequest({ envVar: 'TEST_SECRET', prompt: 'Paste a secret', requestId: 'secret-1', sessionId: 's1' })

    renderPrompts()

    expect(screen.getByText('TEST_SECRET')).toBeTruthy()

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

    await waitFor(() => expect($secretRequest.get()).toBeNull())
    expect(request).not.toHaveBeenCalled()
    expect(notifyError).not.toHaveBeenCalled()
    expect(notify).toHaveBeenCalledExactlyOnceWith({ kind: 'info', message: 'This request is no longer open.' })
  })
})

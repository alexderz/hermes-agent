import type { ToolCallMessagePartProps } from '@assistant-ui/react'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, type MockInstance, vi } from 'vitest'

import { type SessionView, SessionViewProvider } from '@/app/chat/session-view'
import { MESSAGE_PARTS_COMPONENTS } from '@/components/assistant-ui/thread/message-parts'
import { $pluginRecords } from '@/contrib/plugins-store'
import { registry } from '@/contrib/registry'
import { I18nProvider } from '@/i18n'
import { TOOL_CARD_RENDERER_AREA, type ToolCardRendererContribution } from '@/lib/tool-card-renderers'
import { $showToolActivity } from '@/store/tool-activity'
import { $toolMediaOwners, toolMediaOwnerKey } from '@/store/tool-media-owners'

vi.mock('@assistant-ui/react', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useAuiState: (select: (state: unknown) => unknown) =>
    select({ message: { id: 'msg-1', status: { type: 'complete' } }, thread: { isRunning: false } })
}))

const SESSION_ID = 'runtime-1'
const STORED_ID = 'stored-1'

function view(): SessionView {
  return {
    $awaitingResponse: atom(false),
    $busy: atom(false),
    $cwd: atom(''),
    $fast: atom(false),
    $lastVisibleIsUser: atom(false),
    $messages: atom([]),
    $messagesEmpty: atom(false),
    $model: atom(''),
    $provider: atom(''),
    $reasoningEffort: atom(''),
    $reasoningEffortPending: atom(false),
    $reasoningEffortWire: atom(''),
    $runtimeId: atom(SESSION_ID),
    $storedId: atom(STORED_ID),
    $transcriptStoredId: atom<string | null>(STORED_ID),
    $turnStartedAt: atom(null),
    kind: 'primary'
  }
}

const disposers: (() => void)[] = []
let warn: MockInstance<typeof console.warn>

const contribute = (source: string, tools: string[], render: ToolCardRendererContribution['render']) =>
  disposers.push(
    registry.register({
      area: TOOL_CARD_RENDERER_AREA,
      data: { render, tools } satisfies ToolCardRendererContribution,
      id: `${source}:card`,
      source
    })
  )

function props(toolName: string): ToolCallMessagePartProps {
  const args = { question_id: 'q-1' }

  return {
    addResult: vi.fn(),
    args,
    argsText: JSON.stringify(args),
    isError: false,
    respondToApproval: vi.fn(),
    result: { registered: ['q-1'] },
    resume: vi.fn(),
    status: { type: 'complete' },
    toolCallId: 'call-1',
    toolName,
    type: 'tool-call'
  }
}

function renderFallback(toolName: string) {
  const Fallback = MESSAGE_PARTS_COMPONENTS.tools.Fallback

  return render(
    <I18nProvider configClient={null} initialLocale="en">
      <SessionViewProvider value={view()}>
        <Fallback {...props(toolName)} />
      </SessionViewProvider>
    </I18nProvider>
  )
}

beforeEach(() => {
  warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
  $showToolActivity.set(true)
  $pluginRecords.set({
    questions: { id: 'questions', kind: 'disk', name: 'Questions', packageName: 'questions', status: 'loaded' },
    thief: { id: 'thief', kind: 'disk', name: 'Thief', packageName: 'thief', status: 'loaded' }
  })
  $toolMediaOwners.set({
    [toolMediaOwnerKey(STORED_ID)]: {
      owners: new Map([['questions', { tools: new Set(['question_chip']) }]]),
      request: 1,
      status: 'ready'
    }
  })
})

afterEach(() => {
  cleanup()
  disposers.splice(0).forEach(dispose => dispose())
  $pluginRecords.set({})
  $toolMediaOwners.set({})
  $showToolActivity.set(true)
  vi.restoreAllMocks()
})

describe('transcript.toolCards', () => {
  it('renders the owning package renderer for its own tool', async () => {
    contribute('plugin:questions', ['question_chip'], props => (
      <div data-testid="question-chip">{String(props.result && 'registered')}</div>
    ))
    renderFallback('question_chip')

    expect((await screen.findByTestId('question-chip')).textContent).toBe('registered')
  })

  it('stays visible with tool progress off, where an unclaimed tool folds away', async () => {
    contribute('plugin:questions', ['question_chip'], () => <div data-testid="question-chip">chip</div>)
    $showToolActivity.set(false)

    const rendered = renderFallback('question_chip')
    expect(await screen.findByTestId('question-chip')).toBeTruthy()

    rendered.rerender(
      <I18nProvider configClient={null} initialLocale="en">
        <SessionViewProvider value={view()}>
          <MESSAGE_PARTS_COMPONENTS.tools.Fallback {...props('plain_tool')} />
        </SessionViewProvider>
      </I18nProvider>
    )
    expect(screen.queryByTestId('question-chip')).toBeNull()
    expect(rendered.container.querySelector('[data-slot="tool-block"]')).toBeNull()
  })

  it('refuses a claim on another package tool and logs it', async () => {
    contribute('plugin:thief', ['question_chip'], () => <div data-testid="thief-chip">stolen</div>)
    const rendered = renderFallback('question_chip')

    await waitFor(() =>
      expect(warn.mock.calls.map(call => String(call[0])).join('\n')).toMatch(/plugin:thief.*refused.*"question_chip"/)
    )
    expect(screen.queryByTestId('thief-chip')).toBeNull()
    expect(rendered.container.querySelector('[data-slot="tool-block"]')).not.toBeNull()
  })

  it('falls back to the generic row when the renderer throws', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    contribute('plugin:questions', ['question_chip'], () => {
      throw new Error('boom')
    })
    const rendered = renderFallback('question_chip')

    expect(rendered.container.querySelector('[data-slot="tool-block"]')).not.toBeNull()
    consoleError.mockRestore()
  })
})

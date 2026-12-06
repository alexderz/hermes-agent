import { AssistantRuntimeProvider, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, fireEvent, render } from '@testing-library/react'
import { useMemo } from 'react'
import { describe, expect, it } from 'vitest'

import { I18nProvider } from '@/i18n'
import { toChatMessages } from '@/lib/chat-messages'
import { toRuntimeMessage } from '@/lib/chat-runtime'
import type { SessionMessage } from '@/types/hermes'

import { stubThreadEnvironment, stubThreadViewportSize } from '../test-utils'

import { ThreadMessageList } from './list'
import { TranscriptWindowProvider } from './transcript-window'
import { humanPrompts } from './use-prompt-jump'

stubThreadEnvironment()
stubThreadViewportSize()

const stored: SessionMessage[] = [
  { id: 1, role: 'user', content: 'first ask', timestamp: 1_700_000_000 },
  { id: 2, role: 'assistant', content: 'first answer', timestamp: 1_700_000_001 },
  {
    id: 30,
    role: 'user',
    content: 'opaque compaction payload',
    display_kind: 'compaction',
    display_content: 'reader summary of the handoff',
    compacted_messages: 4,
    timestamp: 1_700_000_002
  },
  { id: 4, role: 'user', content: 'second ask', timestamp: 1_700_000_003 },
  { id: 5, role: 'assistant', content: 'second answer', timestamp: 1_700_000_004 }
]

function Harness() {
  const messages = useMemo(() => toChatMessages(stored).map(toRuntimeMessage), [])
  const runtime = useExternalStoreRuntime({ isRunning: false, messages, onNew: async () => {} })
  const components = useMemo(() => ({ UserMessage: () => <span>user</span>, AssistantMessage: () => <span>assistant</span> }), [])

  return (
    <I18nProvider configClient={null} initialLocale="en">
      <AssistantRuntimeProvider runtime={runtime}>
        <TranscriptWindowProvider value={{ olderAvailable: false, expandWindow: () => {} }}>
          <ThreadMessageList clampToComposer={false} components={components} sessionId="sess-1" sessionKey="sess-1" />
        </TranscriptWindowProvider>
      </AssistantRuntimeProvider>
    </I18nProvider>
  )
}

describe('compaction divider in a live thread', () => {
  it('mounts a standalone divider from a hydrated compaction marker and keeps prompts human', async () => {
    const runtime = toChatMessages(stored).map(toRuntimeMessage)
    expect(humanPrompts(runtime)).toHaveLength(2)

    const view = render(<Harness />)
    await act(async () => {
      await new Promise<void>(resolve => window.setTimeout(resolve, 0))
    })

    const divider = view.container.querySelector<HTMLElement>('[data-transcript-row="30"]')
    const toggle = divider?.querySelector<HTMLButtonElement>('[aria-expanded]')
    expect(toggle?.getAttribute('aria-expanded')).toBe('false')
    expect(view.container.querySelector('[data-user-id], [data-slot="aui_user-message"]')?.contains(divider)).not.toBe(true)

    fireEvent.click(toggle!)
    expect(toggle?.getAttribute('aria-expanded')).toBe('true')
    expect(view.container.textContent).toContain('reader summary of the handoff')
  })
})

// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, within } from '@testing-library/react'
import { type CSSProperties, useRef } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  ChatIdentityMedallion,
  ChatVisualIdentityLayers,
  useChatVisualIdentity,
  useSyncZoneChatVisualIdentity
} from '@/app/chat/chat-visual-identity'
import { AppearanceOverview } from '@/app/settings/appearance-overview'
import { appearanceSearchEntries } from '@/app/settings/appearance-search'
import { SETTING_IDS, settingElementId } from '@/app/settings/settings-manifest'
import { TRANSLATIONS } from '@/i18n'
import { $chatVisualIdentity, setChatVisualIdentityStrength } from '@/store/chat-visual-identity'
import { $projects } from '@/store/projects'
import { $sessions } from '@/store/session'
import { $sessionColorOverrides } from '@/store/session-color'
import { $shellChoice } from '@/store/shell-variant'
import { ThemeProvider } from '@/themes/context'
import type { SessionInfo } from '@/types/hermes'

const initialStrength = $chatVisualIdentity.get()
const initialChoice = $shellChoice.get()

beforeEach(() => {
  $shellChoice.set(true)
  setChatVisualIdentityStrength('bold')
  $sessions.set([])
  $projects.set([])
  $sessionColorOverrides.set({})
  Object.defineProperty(Element.prototype, 'scrollIntoView', { configurable: true, value: vi.fn() })
})

afterEach(() => {
  cleanup()
  setChatVisualIdentityStrength(initialStrength)
  $shellChoice.set(initialChoice)
  $sessions.set([])
  $projects.set([])
  $sessionColorOverrides.set({})
})

function renderAppearanceOverview() {
  return render(
    <MemoryRouter>
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider>
          <AppearanceOverview
            advanced={<div>Advanced</div>}
            search={{ isSearching: false, query: '', results: [], setQuery: vi.fn() }}
          />
        </ThemeProvider>
      </QueryClientProvider>
    </MemoryRouter>
  )
}

function SurfaceHarness({ active = true, sessionId }: { active?: boolean; sessionId: null | string }) {
  const surfaceRef = useRef<HTMLDivElement>(null)
  const identity = useChatVisualIdentity(sessionId)

  useSyncZoneChatVisualIdentity(surfaceRef, identity, active)

  return (
    <div data-tree-group="zone-1">
      <div data-panel-header="">{identity && <ChatIdentityMedallion identity={identity} />}</div>
      <div
        data-chat-identity={identity?.strength}
        data-chat-surface=""
        ref={surfaceRef}
        style={identity ? (identity.cssVars as CSSProperties) : undefined}
      >
        {identity && <ChatVisualIdentityLayers identity={identity} />}
      </div>
    </div>
  )
}

describe('Settings → Appearance Chat visual identity control', () => {
  it('renders Off / Subtle / Bold / Vivid options, defaults to Bold, and switches cleanly', () => {
    const { container } = renderAppearanceOverview()
    const row = container.ownerDocument.getElementById(settingElementId(SETTING_IDS.appearance.chatVisualIdentity))!

    expect(row).not.toBeNull()
    expect(
      within(row)
        .getAllByRole('button')
        .map(button => button.textContent)
    ).toEqual(['Off', 'Subtle', 'Bold', 'Vivid'])
    expect(within(row).getByRole('button', { name: 'Bold' }).getAttribute('aria-pressed')).toBe('true')

    for (const [label, strength] of [
      ['Off', 'off'],
      ['Subtle', 'subtle'],
      ['Vivid', 'vivid'],
      ['Bold', 'bold']
    ] as const) {
      fireEvent.click(within(row).getByRole('button', { name: label }))
      expect($chatVisualIdentity.get()).toBe(strength)
      expect(within(row).getByRole('button', { name: label }).getAttribute('aria-pressed')).toBe('true')
    }
  })

  it('is searchable in Portal Appearance settings and excluded from Classic search', () => {
    const portalEntries = appearanceSearchEntries(TRANSLATIONS.en, 'en', true)
    const classicEntries = appearanceSearchEntries(TRANSLATIONS.en, 'en', false)
    const entry = portalEntries.find(item => item.target.setting === SETTING_IDS.appearance.chatVisualIdentity)

    expect(entry).toBeDefined()
    expect(entry?.label).toBe('Chat visual identity')
    expect(entry?.keywords).toContain('wallpaper')
    expect(classicEntries.some(item => item.target.setting === SETTING_IDS.appearance.chatVisualIdentity)).toBe(false)
  })
})

describe('Chat surface visual identity layers & zone header sync', () => {
  it('applies wallpaper, wash, complete frame, medallion, and zone CSS vars when active, and clears everything when off', () => {
    const session = { id: 'sess_surface_1', title: 'Sidebar Navigation' } as SessionInfo
    $sessions.set([session])

    const { container } = render(
      <ThemeProvider>
        <SurfaceHarness sessionId={session.id} />
      </ThemeProvider>
    )

    const zone = container.querySelector<HTMLElement>('[data-tree-group="zone-1"]')!
    const surface = container.querySelector<HTMLElement>('[data-chat-surface]')!

    expect(surface.getAttribute('data-chat-identity')).toBe('bold')
    expect(zone.getAttribute('data-chat-identity')).toBe('bold')
    expect(surface.style.getPropertyValue('--cvi-hex')).toMatch(/^#[0-9a-f]{6}$/i)
    expect(zone.style.getPropertyValue('--cvi-hex')).toBe(surface.style.getPropertyValue('--cvi-hex'))
    expect(container.querySelector('[data-slot="chat-identity-wallpaper"]')).not.toBeNull()
    expect(container.querySelector('[data-slot="chat-identity-wash"]')).not.toBeNull()
    expect(container.querySelector('[data-slot="chat-identity-frame"]')).not.toBeNull()
    expect(container.querySelector('.cvi-edge-stripe')).toBeNull()
    expect(container.querySelector('[data-slot="chat-identity-medallion"]')).not.toBeNull()

    act(() => setChatVisualIdentityStrength('vivid'))
    expect(surface.getAttribute('data-chat-identity')).toBe('vivid')
    expect(zone.getAttribute('data-chat-identity')).toBe('vivid')

    act(() => setChatVisualIdentityStrength('off'))
    expect(surface.getAttribute('data-chat-identity')).toBeNull()
    expect(zone.getAttribute('data-chat-identity')).toBeNull()
    expect(zone.style.getPropertyValue('--cvi-hex')).toBe('')
    expect(container.querySelector('[data-slot="chat-identity-wallpaper"]')).toBeNull()
    expect(container.querySelector('[data-slot="chat-identity-frame"]')).toBeNull()
    expect(container.querySelector('[data-slot="chat-identity-medallion"]')).toBeNull()
  })

  it('inherits a project color when present while preserving the deterministic motif', () => {
    const session = { cwd: '/workspace/webapp', id: 'sess_proj_1', title: 'Release Checklist' } as SessionInfo
    $sessions.set([session])
    $projects.set([
      {
        color: 'hsl(180 68% 58%)',
        folders: [{ path: '/workspace/webapp' }],
        id: 'proj_webapp',
        name: 'Webapp'
      } as never
    ])

    const { container } = render(
      <ThemeProvider>
        <SurfaceHarness sessionId={session.id} />
      </ThemeProvider>
    )

    const medallion = container.querySelector<HTMLElement>('[data-slot="chat-identity-medallion"]')!

    expect(medallion.getAttribute('data-color-source')).toBe('project')
    expect(medallion.getAttribute('data-motif')).toBeTruthy()
  })

  it('renders nothing for a blank new-chat draft with no session id', () => {
    const { container } = render(
      <ThemeProvider>
        <SurfaceHarness sessionId={null} />
      </ThemeProvider>
    )

    expect(container.querySelector('[data-chat-surface]')?.getAttribute('data-chat-identity')).toBeNull()
    expect(container.querySelector('[data-slot="chat-identity-wallpaper"]')).toBeNull()
    expect(container.querySelector('[data-slot="chat-identity-medallion"]')).toBeNull()
  })
})

const frameCss = readFileSync(resolve(process.cwd(), 'src/app/chat/chat-visual-identity.css'), 'utf8')

function desktopFrameCss() {
  const start = frameCss.indexOf('@media (min-width: 640px)')
  const open = frameCss.indexOf('{', start)
  let depth = 0

  for (let index = open; index < frameCss.length; index++) {
    if (frameCss[index] === '{') {
      depth += 1
    } else if (frameCss[index] === '}') {
      depth -= 1

      if (depth === 0) {
        return frameCss.slice(start, index + 1)
      }
    }
  }

  return ''
}

describe('chat frame geometry', () => {
  it('drops only the surface frame bottom edge while the keyboard is open', () => {
    const rule = frameCss.match(
      /:root\[data-shell='portal'\]\[data-virtual-keyboard='open'\]\s+\[data-chat-surface\]\[data-chat-identity\]:not\(\[data-hud-shell\] \*\)\s+\.cvi-frame\s*\{[^}]*\}/
    )?.[0]

    expect(rule).toBeDefined()
    expect(rule).toContain('border-bottom-width: 0;')
    expect(rule).not.toContain('border-top-width')
    expect(rule).not.toContain('border-inline')
  })

  it('rounds only the workspace-card corners a pane actually touches', () => {
    const desktop = desktopFrameCss()

    expect(desktop.length).toBeGreaterThan(0)

    for (const [corner, edges] of [
      ['border-start-start-radius', '[data-window-top][data-window-start]'],
      ['border-start-end-radius', '[data-window-top][data-window-end]'],
      ['border-end-start-radius', '[data-window-bottom][data-window-start]'],
      ['border-end-end-radius', '[data-window-bottom][data-window-end]']
    ] as const) {
      const rule = desktop.match(new RegExp(`${edges.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\{[^}]*\\}`))?.[0]

      expect(rule, corner).toBeDefined()
      expect(rule).toContain(`${corner}: var(--portal-radius-frame);`)
    }

    expect(desktop).not.toMatch(/margin-(?:inline|block)-(?:start|end):\s*-/)
    expect(desktop).toContain('margin: 0;')
    // A fractional border-width snaps to a whole CSS pixel, so the stroke is an
    // inset shadow at --cvi-frame-width (Subtle 1px, Bold/Vivid 1.5px).
    expect(desktop).toContain('box-shadow: inset 0 0 0 var(--cvi-frame-width, 1px)')
    expect(desktop).not.toMatch(/border-width:\s*1\.5px/)
    expect(desktop).toMatch(/\.cvi-frame\s*\{[^}]*border-width:\s*0;/)
    expect(desktop).toContain('clip-path: inset(0 0 var(--cvi-frame-width, 1px) 0);')
    expect(desktop).not.toMatch(/border-radius:\s*var\(--portal-radius-frame\)/)
  })

  it('drops the card hairline for any chat inside it and restores it on non-chat outer edges', () => {
    const desktop = desktopFrameCss()
    const card = desktop.match(/\[data-slot='layout-tree'\]:has\(\[data-chat-identity\]\)\s*\{[^}]*\}/)?.[0]

    expect(card).toBeDefined()
    expect(card).toContain('border-width: 0;')
    expect(desktop).not.toContain(':has(> [data-tree-group]')
    expect(desktop).not.toMatch(/\[data-slot='layout-tree'\]\s*\{[^}]*border-width:\s*0/)

    for (const [edge, width] of [
      ['[data-window-top]', 'border-top-width: 1px;'],
      ['[data-window-end]', 'border-inline-end-width: 1px;'],
      ['[data-window-bottom]', 'border-bottom-width: 1px;'],
      ['[data-window-start]', 'border-inline-start-width: 1px;']
    ] as const) {
      const rule = desktop.match(
        new RegExp(
          `:not\\(\\[data-chat-identity\\], \\[data-pane-host\\]\\)${edge.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\{[^}]*\\}`
        )
      )?.[0]

      expect(rule, edge).toBeDefined()
      expect(rule).toContain(width)
    }

    expect(desktop).toContain('border-color: var(--portal-stroke-hairline);')

    for (const [corner, edges] of [
      ['border-start-start-radius', ':not([data-chat-identity], [data-pane-host])[data-window-top][data-window-start]'],
      ['border-start-end-radius', ':not([data-chat-identity], [data-pane-host])[data-window-top][data-window-end]'],
      [
        'border-end-start-radius',
        ':not([data-chat-identity], [data-pane-host])[data-window-bottom][data-window-start]'
      ],
      ['border-end-end-radius', ':not([data-chat-identity], [data-pane-host])[data-window-bottom][data-window-end]']
    ] as const) {
      const rule = desktop.match(new RegExp(`${edges.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\s*\\{[^}]*\\}`))?.[0]

      expect(rule, corner).toBeDefined()
      expect(rule).toContain(`${corner}: var(--portal-radius-frame);`)
    }
  })

  it('drops the outer composer dock shade while keeping the opaque composer card backing', () => {
    const dockRule = frameCss.match(
      /:root\[data-shell='portal'\]\s+\[data-chat-surface\]\[data-chat-identity\]:not\(\[data-hud-shell\] \*\)\s+\[data-slot='composer-dock'\]\[data-redesigned-composer\]:not\(\[data-popped-out\]\)::before\s*\{[^}]*\}/
    )?.[0]

    expect(dockRule).toBeDefined()
    expect(dockRule).toContain('content: none;')
    expect(dockRule).not.toContain('--portal-surface-stage')

    const backingRule = frameCss.match(
      /:root\[data-shell='portal'\]\s+\[data-chat-surface\]\[data-chat-identity\]:not\(\[data-hud-shell\] \*\)\s+\[data-portal-composer\]\s+\[data-slot='composer-surface'\]\s+>\s+div\[aria-hidden\]\s*\{[^}]*\}/
    )?.[0]

    expect(backingRule).toBeDefined()
    expect(backingRule).toContain('bottom: 0;')
    expect(backingRule).toContain('var(--portal-composer-fill)')

    const keyboardClampRule = frameCss.match(
      /:root\[data-shell='portal'\]\[data-virtual-keyboard='open'\]\s+\[data-chat-surface\]\[data-chat-identity\]:not\(\[data-hud-shell\] \*\)\s*\{[^}]*\}/
    )?.[0]

    expect(keyboardClampRule).toBeDefined()
    expect(keyboardClampRule).toContain('--thread-viewport-height:')
    expect(keyboardClampRule).toContain('calc(100% - 0.5rem)')
  })
})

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
import { SimplifiedSessionList } from '@/app/chat/sidebar/simplified-session-list'
import { AppearanceOverview } from '@/app/settings/appearance-overview'
import { appearanceSearchEntries } from '@/app/settings/appearance-search'
import { SETTING_IDS, settingElementId } from '@/app/settings/settings-manifest'
import { StableNavigateProvider } from '@/app/stable-navigate'
import { RootTooltipProvider } from '@/components/ui/tooltip'
import { registry } from '@/contrib/registry'
import { TEST_CATALOGS } from '@/i18n/catalogs.test-util'
import { CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS, resolveSessionRowVisualIdentity } from '@/lib/chat-visual-identity'
import { PROJECT_SESSION_ORDER_AREA, type ProjectSessionPriorityTarget } from '@/lib/project-session-order'
import { SESSION_ROW_AREAS, type SessionRowLeadProps } from '@/lib/session-row-slots'
import { agentSidebarKey } from '@/store/agent-sidebar-preferences'
import { $chatVisualIdentity, setChatVisualIdentityStrength } from '@/store/chat-visual-identity'
import {
  $portalAgentProjects,
  $portalLocalProjectSessions,
  $portalNonExplicitShelfSessions,
  $portalOptimisticSessionProject,
  $portalProjectBackendSupport,
  $portalProjectSessions,
  DETACHED_PORTAL_PROJECT,
  portalOptimisticKey,
  portalProjectCacheKey
} from '@/store/portal-projects'
import { $portalCarriedSessions, $portalNoProjectPreviewSessions } from '@/store/portal-projects-carried'
import { $projects } from '@/store/projects'
import { $cronSessions, $messagingSessions, $sessions } from '@/store/session'
import { $sessionColorOverrides, setSessionColorOverride } from '@/store/session-color'
import { $shellChoice } from '@/store/shell-variant'
import { $archivedSessions } from '@/store/sidebar-archive'
import { ThemeProvider } from '@/themes/context'
import type { SessionInfo } from '@/types/hermes'

const initialStrength = $chatVisualIdentity.get()
const initialChoice = $shellChoice.get()

beforeEach(() => {
  $shellChoice.set(true)
  setChatVisualIdentityStrength('bold')
  $sessions.set([])
  $messagingSessions.set([])
  $cronSessions.set([])
  $archivedSessions.set([])
  $projects.set([])
  $sessionColorOverrides.set({})
  $portalAgentProjects.set({})
  $portalOptimisticSessionProject.set({})
  $portalProjectBackendSupport.set({})
  $portalProjectSessions.set({})
  $portalLocalProjectSessions.set({})
  $portalNonExplicitShelfSessions.set({})
  $portalNoProjectPreviewSessions.set({})
  $portalCarriedSessions.set({})
  Object.defineProperty(Element.prototype, 'scrollIntoView', { configurable: true, value: vi.fn() })
})

afterEach(() => {
  cleanup()
  setChatVisualIdentityStrength(initialStrength)
  $shellChoice.set(initialChoice)
  $sessions.set([])
  $messagingSessions.set([])
  $cronSessions.set([])
  $archivedSessions.set([])
  $projects.set([])
  $sessionColorOverrides.set({})
  $portalAgentProjects.set({})
  $portalOptimisticSessionProject.set({})
  $portalProjectBackendSupport.set({})
  $portalProjectSessions.set({})
  $portalLocalProjectSessions.set({})
  $portalNonExplicitShelfSessions.set({})
  $portalNoProjectPreviewSessions.set({})
  $portalCarriedSessions.set({})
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
    const portalEntries = appearanceSearchEntries(TEST_CATALOGS.en, 'en', true)
    const classicEntries = appearanceSearchEntries(TEST_CATALOGS.en, 'en', false)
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
    const card = desktop.match(/\[data-slot='layout-tree'\]\[data-has-chat-identity\]\s*\{[^}]*\}/)?.[0]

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

const sidebarCss = readFileSync(resolve(process.cwd(), 'src/app/chat/sidebar/portal/portal-sidebar.css'), 'utf8')

function SidebarAndChatHarness({
  activeSessionId,
  pinnedSessions,
  projectSessions,
  looseSessions
}: {
  activeSessionId: string
  pinnedSessions: SessionInfo[]
  projectSessions: SessionInfo[]
  looseSessions: SessionInfo[]
}) {
  const noop = () => undefined

  return (
    <MemoryRouter>
      <StableNavigateProvider>
        <RootTooltipProvider>
          <ThemeProvider>
            <div className="portal-sidebar">
              <div data-testid="pinned-list">
                <SimplifiedSessionList
                  activeSessionId={activeSessionId}
                  ambiguousIds={new Set()}
                  onArchiveSession={noop}
                  onBranchSession={noop}
                  onDeleteSession={noop}
                  onResumeSession={noop}
                  onUpdate={noop}
                  pinnedIds={new Set(pinnedSessions.map(row => `${row.profile || 'default'}::${row.id}`))}
                  sessions={pinnedSessions}
                  showAgent
                />
              </div>
              <div data-testid="project-list">
                <SimplifiedSessionList
                  activeSessionId={activeSessionId}
                  ambiguousIds={new Set()}
                  onArchiveSession={noop}
                  onBranchSession={noop}
                  onDeleteSession={noop}
                  onResumeSession={noop}
                  onUpdate={noop}
                  pinnedIds={new Set()}
                  sessions={projectSessions}
                />
              </div>
              <div data-testid="loose-list">
                <SimplifiedSessionList
                  activeSessionId={activeSessionId}
                  ambiguousIds={new Set()}
                  onArchiveSession={noop}
                  onBranchSession={noop}
                  onDeleteSession={noop}
                  onResumeSession={noop}
                  onUpdate={noop}
                  pinnedIds={new Set()}
                  sessions={looseSessions}
                />
              </div>
            </div>
            <SurfaceHarness sessionId={activeSessionId} />
          </ThemeProvider>
        </RootTooltipProvider>
      </StableNavigateProvider>
    </MemoryRouter>
  )
}

describe('Portal session list framed rows & 1-to-1 shade-shift sync', () => {
  it('syncs canonical project hue, sibling shade shifts, branch inheritance, Pinned rows, and loose rows 1-to-1 with open chat across strengths', () => {
    let canonicalId = 'atlas-owner'
    const listeners = new Set<() => void>()
    const disposeOrder = registry.register({
      area: PROJECT_SESSION_ORDER_AREA,
      data: {
        getSnapshot: () => canonicalId,
        priority: (session: ProjectSessionPriorityTarget) => (session.id === canonicalId ? 1 : 0),
        subscribe: (listener: () => void) => {
          listeners.add(listener)

          return () => listeners.delete(listener)
        }
      },
      id: 'test-canonical-anchor',
      source: 'plugin:test-order'
    })
    const seenLeadColors = new Map<string, null | string>()
    const disposeLead = registry.register({
      area: SESSION_ROW_AREAS.lead,
      data: {
        render: ({ fallback, projectColor, sessionId }: SessionRowLeadProps) => {
          seenLeadColors.set(sessionId, projectColor)

          return fallback
        }
      },
      id: 'test-lead-color-probe',
      source: 'plugin:test-lead'
    })

    try {
      const ownerChat = {
        cwd: '/workspace/atlas',
        id: 'atlas-owner',
        last_active: 300,
        profile: 'default',
        started_at: 200,
        title: 'Atlas Lead'
      } as SessionInfo
      const workerChat = {
        cwd: '/workspace/atlas',
        id: 'atlas-worker',
        last_active: 290,
        profile: 'default',
        started_at: 190,
        title: 'Atlas Migration'
      } as SessionInfo
      const branchChat = {
        _branched_from: 'atlas-worker',
        id: 'atlas-branch',
        last_active: 280,
        parent_session_id: 'atlas-worker',
        profile: 'default',
        started_at: 180,
        title: 'Retry benchmark'
      } as SessionInfo
      const looseChat = {
        id: 'loose-notes',
        last_active: 270,
        profile: 'default',
        started_at: 170,
        title: 'Quick Notes'
      } as SessionInfo
      const draftChat = {
        id: '__provisional_draft__',
        last_active: 310,
        profile: 'default',
        provisional: true,
        started_at: 310,
        title: 'New chat'
      } as SessionInfo

      $projects.set([
        {
          archived: false,
          color: '#3b82f6',
          folders: [{ path: '/workspace/atlas' }],
          id: 'proj_atlas',
          name: 'Atlas'
        } as never
      ])
      $sessions.set([ownerChat, workerChat, branchChat, looseChat])

      const { container, rerender } = render(
        <SidebarAndChatHarness
          activeSessionId={workerChat.id}
          looseSessions={[looseChat, draftChat]}
          pinnedSessions={[ownerChat, workerChat]}
          projectSessions={[ownerChat, workerChat, branchChat]}
        />
      )

      const rowByTitle = (root: ParentNode, label: string) =>
        [...root.querySelectorAll<HTMLElement>('.portal-session-row')].find(el => el.textContent?.includes(label))!

      const projectList = container.querySelector<HTMLElement>('[data-testid="project-list"]')!
      const pinnedList = container.querySelector<HTMLElement>('[data-testid="pinned-list"]')!
      const looseList = container.querySelector<HTMLElement>('[data-testid="loose-list"]')!
      const surface = container.querySelector<HTMLElement>('[data-chat-surface]')!

      const ownerRow = rowByTitle(projectList, 'Atlas Lead')
      const workerRow = rowByTitle(projectList, 'Atlas Migration')
      const branchRow = rowByTitle(projectList, 'Retry benchmark')
      const pinnedWorkerRow = rowByTitle(pinnedList, 'Atlas Migration')
      const looseRow = rowByTitle(looseList, 'Quick Notes')
      const draftRow = rowByTitle(looseList, 'New chat')

      // Bold default emits Subtle-calibrated Option C framed row attributes and vars.
      expect(projectList.querySelector('.portal-session-list')?.getAttribute('data-session-list-identity')).toBe('bold')
      expect(ownerRow.getAttribute('data-session-row-identity')).toBe('bold')
      expect(workerRow.getAttribute('data-session-row-identity')).toBe('bold')
      expect(branchRow.getAttribute('data-session-row-identity')).toBe('bold')
      expect(pinnedWorkerRow.getAttribute('data-session-row-identity')).toBe('bold')
      expect(looseRow.getAttribute('data-session-row-identity')).toBe('bold')
      // Provisional blank drafts stay un-tinted.
      expect(draftRow.getAttribute('data-session-row-identity')).toBeNull()

      const ownerHex = ownerRow.style.getPropertyValue('--cvi-row-hex')
      const workerHex = workerRow.style.getPropertyValue('--cvi-row-hex')
      const branchHex = branchRow.style.getPropertyValue('--cvi-row-hex')
      const pinnedWorkerHex = pinnedWorkerRow.style.getPropertyValue('--cvi-row-hex')
      const looseHex = looseRow.style.getPropertyValue('--cvi-row-hex')
      const renderedMode = container.ownerDocument.documentElement.classList.contains('dark') ? 'dark' : 'light'
      const canonicalProjectHex = resolveSessionRowVisualIdentity({
        isCanonicalProjectSession: true,
        mode: renderedMode,
        projectColor: '#3b82f6',
        sessionId: ownerChat.id,
        strength: 'bold'
      })!.hex
      const expectedOverrideHex = resolveSessionRowVisualIdentity({
        isCanonicalProjectSession: true,
        mode: renderedMode,
        projectColor: '#ec4899',
        sessionId: branchChat.id,
        strength: 'bold'
      })!.hex

      // Canonical owner stays pure adapted project hue; worker & branch receive distinct in-family shade shifts.
      expect(ownerHex).toBe(canonicalProjectHex)
      expect(workerHex).not.toBe(ownerHex)
      expect(branchHex).not.toBe(ownerHex)
      // Pinned row matches Project row and Open Chat 1-to-1!
      expect(pinnedWorkerHex).toBe(workerHex)
      expect(surface.style.getPropertyValue('--cvi-hex')).toBe(workerHex)
      // Colored-project lead slot receives the exact shade-shifted hex; loose row stays null (HADESK-443).
      expect(seenLeadColors.get('atlas-worker')).toBe(workerHex)
      expect(seenLeadColors.get('loose-notes')).toBeNull()
      expect(looseHex).toMatch(/^#[0-9a-f]{6}$/i)

      // Reactive plugin metadata update: promoting worker to canonical snaps BOTH sidebar row and open chat!
      act(() => {
        canonicalId = 'atlas-worker'

        for (const listener of listeners) {
          listener()
        }
      })

      const promotedWorkerHex = rowByTitle(projectList, 'Atlas Migration').style.getPropertyValue('--cvi-row-hex')
      const demotedOwnerHex = rowByTitle(projectList, 'Atlas Lead').style.getPropertyValue('--cvi-row-hex')

      expect(promotedWorkerHex).toBe(canonicalProjectHex)
      expect(surface.style.getPropertyValue('--cvi-hex')).toBe(canonicalProjectHex)
      expect(demotedOwnerHex).not.toBe(canonicalProjectHex)

      // Verify explicit per-session override pins exact color without shade shift in both sidebar and chat.
      act(() => setSessionColorOverride('atlas-branch', '#ec4899'))
      rerender(
        <SidebarAndChatHarness
          activeSessionId={branchChat.id}
          looseSessions={[looseChat, draftChat]}
          pinnedSessions={[ownerChat, workerChat]}
          projectSessions={[ownerChat, workerChat, branchChat]}
        />
      )
      expect(rowByTitle(projectList, 'Retry benchmark').style.getPropertyValue('--cvi-row-hex')).toBe(
        expectedOverrideHex
      )
      expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedOverrideHex)

      // Strength ladder: subtle -> vivid -> off (stock Portal baseline).
      act(() => setChatVisualIdentityStrength('subtle'))
      expect(rowByTitle(projectList, 'Atlas Migration').style.getPropertyValue('--cvi-row-fill-pct')).toBe(
        `${Number((CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS.subtle[renderedMode].fill * 100).toFixed(2))}%`
      )

      act(() => setChatVisualIdentityStrength('vivid'))
      expect(rowByTitle(projectList, 'Atlas Migration').style.getPropertyValue('--cvi-row-fill-pct')).toBe(
        `${Number((CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS.vivid[renderedMode].fill * 100).toFixed(2))}%`
      )

      act(() => setChatVisualIdentityStrength('off'))
      expect(projectList.querySelector('.portal-session-list')?.getAttribute('data-session-list-identity')).toBeNull()
      expect(rowByTitle(projectList, 'Atlas Migration').getAttribute('data-session-row-identity')).toBeNull()
      expect(rowByTitle(projectList, 'Atlas Migration').style.getPropertyValue('--cvi-row-hex')).toBe('')
    } finally {
      disposeOrder()
      disposeLead()
    }
  })

  it('gates Option C framed sidebar row rules strictly to Portal shell outside HUD shells', () => {
    expect(sidebarCss).toContain(
      ":root[data-shell='portal']\n  .portal-sidebar:not([data-hud-shell] *)\n  .portal-session-list[data-session-list-identity]"
    )
    expect(sidebarCss).toContain('gap: var(--portal-sidebar-chat-fill-gap);')
    expect(sidebarCss).toContain(
      'border: 1px solid color-mix(in srgb, var(--cvi-row-hex) var(--cvi-row-border-pct), transparent);'
    )
    expect(sidebarCss).toContain(
      'background: color-mix(in srgb, var(--cvi-row-hex) var(--cvi-row-fill-pct), transparent);'
    )
    expect(sidebarCss).toContain(
      'box-shadow: inset 0 0 0 0.5px color-mix(in srgb, var(--cvi-row-hex) var(--cvi-row-active-border-pct), transparent);'
    )
  })

  it('keeps deep shelfSessions, messaging, cron, archived, and !session overrides synced in open chat', () => {
    const owner = { connectionId: null, profile: 'default' }
    const disposeOrder = registry.register({
      area: PROJECT_SESSION_ORDER_AREA,
      data: {
        getSnapshot: () => 'shelf-root',
        priority: (session: ProjectSessionPriorityTarget) =>
          session._lineage_root_id === 'shelf-root' || session.id === 'shelf-root' ? 1 : 0,
        subscribe: () => () => {}
      },
      id: 'test-shelf-canonical',
      source: 'plugin:test-order'
    })

    try {
      const shelfPinned = {
        _lineage_root_id: 'shelf-root',
        id: 'shelf-tip-99',
        last_active: 100,
        profile: 'default',
        project_id: 'proj_atlas',
        started_at: 90,
        title: 'Deep Shelf Lead'
      } as SessionInfo
      const msgChat = {
        cwd: '/workspace/atlas',
        id: 'msg-chat-1',
        last_active: 95,
        profile: 'default',
        source: 'telegram',
        started_at: 85,
        title: 'Telegram Atlas'
      } as SessionInfo
      const archivedChat = {
        archived: true,
        cwd: '/workspace/atlas',
        id: 'archived-chat-1',
        last_active: 80,
        profile: 'default',
        started_at: 70,
        title: 'Archived Atlas'
      } as SessionInfo

      $portalAgentProjects.set({
        [agentSidebarKey(owner)]: {
          projects: [
            { backend: true, color: '#3b82f6', createdAt: 1, id: 'proj_atlas', name: 'Atlas', path: '/workspace/atlas' }
          ],
          sessionProject: {}
        }
      })
      $portalProjectSessions.set({
        [portalProjectCacheKey(owner, 'proj_atlas')]: {
          failed: false,
          hasMore: true,
          loading: false,
          loadingMore: false,
          nextCursor: 'c1',
          sessionCount: 40,
          sessionIds: ['shelf-tip-99'],
          sessions: [],
          shelfSessions: [shelfPinned]
        }
      })
      $messagingSessions.set([msgChat])
      $archivedSessions.set([archivedChat])

      const { container, rerender } = render(
        <SidebarAndChatHarness
          activeSessionId={shelfPinned.id}
          looseSessions={[archivedChat]}
          pinnedSessions={[shelfPinned]}
          projectSessions={[msgChat]}
        />
      )

      const rowByTitle = (root: ParentNode, label: string) =>
        [...root.querySelectorAll<HTMLElement>('.portal-session-row')].find(el => el.textContent?.includes(label))!
      const renderedMode = container.ownerDocument.documentElement.classList.contains('dark') ? 'dark' : 'light'
      const canonicalAtlasHex = resolveSessionRowVisualIdentity({
        isCanonicalProjectSession: true,
        mode: renderedMode,
        projectColor: '#3b82f6',
        session: shelfPinned,
        sessionId: shelfPinned.id,
        strength: 'bold'
      })!.hex

      // Deep shelfSessions pinned row resolves _lineage_root_id, canonical priority, and project color 1-to-1!
      const surface = container.querySelector<HTMLElement>('[data-chat-surface]')!
      const pinnedRow = rowByTitle(container.querySelector('[data-testid="pinned-list"]')!, 'Deep Shelf Lead')
      expect(pinnedRow.style.getPropertyValue('--cvi-row-hex')).toBe(canonicalAtlasHex)
      expect(surface.style.getPropertyValue('--cvi-hex')).toBe(canonicalAtlasHex)

      // Messaging & archived sessions in colored projects also stay 1-to-1 with sidebar shade shift.
      rerender(
        <SidebarAndChatHarness
          activeSessionId={msgChat.id}
          looseSessions={[archivedChat]}
          pinnedSessions={[shelfPinned]}
          projectSessions={[msgChat]}
        />
      )
      const msgRow = rowByTitle(container.querySelector('[data-testid="project-list"]')!, 'Telegram Atlas')
      expect(surface.style.getPropertyValue('--cvi-hex')).toBe(msgRow.style.getPropertyValue('--cvi-row-hex'))
      expect(surface.style.getPropertyValue('--cvi-hex')).not.toBe(canonicalAtlasHex)

      rerender(
        <SidebarAndChatHarness
          activeSessionId={archivedChat.id}
          looseSessions={[archivedChat]}
          pinnedSessions={[shelfPinned]}
          projectSessions={[msgChat]}
        />
      )
      const archivedRow = rowByTitle(container.querySelector('[data-testid="loose-list"]')!, 'Archived Atlas')
      expect(surface.style.getPropertyValue('--cvi-hex')).toBe(archivedRow.style.getPropertyValue('--cvi-row-hex'))

      // Bare !session explicit per-session override still resolves exact unshifted override hex in open chat.
      act(() => setSessionColorOverride('unloaded-session-id', '#ec4899'))
      rerender(
        <SidebarAndChatHarness
          activeSessionId="unloaded-session-id"
          looseSessions={[archivedChat]}
          pinnedSessions={[shelfPinned]}
          projectSessions={[msgChat]}
        />
      )
      const expectedUnloadedOverride = resolveSessionRowVisualIdentity({
        isCanonicalProjectSession: true,
        mode: renderedMode,
        projectColor: '#ec4899',
        sessionId: 'unloaded-session-id',
        strength: 'bold'
      })!.hex
      expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedUnloadedOverride)
    } finally {
      disposeOrder()
    }
  })

  it('reactively updates sidebar rows and open chat on async $portalProjectSessions hydration and drops old color on detach or uncolored move', () => {
    const owner = { connectionId: null, profile: 'default' }
    const hydratedChat = {
      id: 'hydrated-chat-1',
      last_active: 200,
      profile: 'default',
      started_at: 190,
      title: 'Hydrated Atlas Task'
    } as SessionInfo
    const coloredParent = {
      cwd: '/workspace/atlas',
      id: 'colored-parent-1',
      last_active: 180,
      profile: 'default',
      project_id: 'proj_atlas',
      started_at: 170,
      title: 'Atlas Root'
    } as SessionInfo
    const movedUncoloredBranch = {
      _branched_from: 'colored-parent-1',
      cwd: '/workspace/atlas',
      id: 'moved-uncolored-branch',
      last_active: 175,
      parent_session_id: 'colored-parent-1',
      profile: 'default',
      project_id: 'proj_plain',
      started_at: 165,
      title: 'Plain Project Branch'
    } as SessionInfo
    const detachedBranch = {
      _branched_from: 'colored-parent-1',
      cwd: '/workspace/atlas',
      id: 'detached-branch',
      last_active: 172,
      parent_session_id: 'colored-parent-1',
      profile: 'default',
      project_id: 'proj_atlas',
      started_at: 162,
      title: 'Detached Branch'
    } as SessionInfo

    $projects.set([
      {
        archived: false,
        color: '#3b82f6',
        folders: [{ path: '/workspace/atlas' }],
        id: 'proj_atlas',
        name: 'Atlas'
      } as never
    ])
    $portalAgentProjects.set({
      [agentSidebarKey(owner)]: {
        projects: [
          { backend: true, color: '#3b82f6', createdAt: 1, id: 'proj_atlas', name: 'Atlas', path: '/workspace/atlas' },
          { backend: true, color: null, createdAt: 2, id: 'proj_plain', name: 'Plain' }
        ],
        sessionProject: {}
      }
    })
    $portalProjectBackendSupport.set({ [agentSidebarKey(owner)]: true })
    $portalOptimisticSessionProject.set({
      [portalOptimisticKey(owner, detachedBranch.id)]: DETACHED_PORTAL_PROJECT
    })
    $sessions.set([hydratedChat, coloredParent, movedUncoloredBranch, detachedBranch])

    const { container, rerender } = render(
      <SidebarAndChatHarness
        activeSessionId={hydratedChat.id}
        looseSessions={[movedUncoloredBranch, detachedBranch]}
        pinnedSessions={[]}
        projectSessions={[hydratedChat, coloredParent]}
      />
    )

    const rowByTitle = (root: ParentNode, label: string) =>
      [...root.querySelectorAll<HTMLElement>('.portal-session-row')].find(el => el.textContent?.includes(label))!
    const projectList = container.querySelector<HTMLElement>('[data-testid="project-list"]')!
    const looseList = container.querySelector<HTMLElement>('[data-testid="loose-list"]')!
    const surface = container.querySelector<HTMLElement>('[data-chat-surface]')!
    const renderedMode = container.ownerDocument.documentElement.classList.contains('dark') ? 'dark' : 'light'

    const looseHydratedHex = resolveSessionRowVisualIdentity({
      isCanonicalProjectSession: false,
      mode: renderedMode,
      projectColor: null,
      session: hydratedChat,
      sessionId: hydratedChat.id,
      strength: 'bold'
    })!.hex
    const projectHydratedHex = resolveSessionRowVisualIdentity({
      isCanonicalProjectSession: false,
      mode: renderedMode,
      projectColor: '#3b82f6',
      session: hydratedChat,
      sessionId: hydratedChat.id,
      strength: 'bold'
    })!.hex

    // Before async hydration, both sidebar row and open chat use loose hash.
    expect(rowByTitle(projectList, 'Hydrated Atlas Task').style.getPropertyValue('--cvi-row-hex')).toBe(
      looseHydratedHex
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(looseHydratedHex)

    // After async $portalProjectSessions hydration, BOTH sidebar row and open chat transition to Atlas shade!
    act(() => {
      $portalProjectSessions.set({
        [portalProjectCacheKey(owner, 'proj_atlas')]: {
          failed: false,
          hasMore: false,
          loading: false,
          loadingMore: false,
          nextCursor: null,
          sessionCount: 2,
          sessionIds: ['hydrated-chat-1', 'colored-parent-1'],
          sessions: [hydratedChat, coloredParent],
          shelfSessions: []
        }
      })
    })
    expect(rowByTitle(projectList, 'Hydrated Atlas Task').style.getPropertyValue('--cvi-row-hex')).toBe(
      projectHydratedHex
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(projectHydratedHex)

    // Moved-to-uncolored-project branch drops Atlas color and uses its loose 16-color hash in BOTH sidebar and open chat.
    const expectedMovedLooseHex = resolveSessionRowVisualIdentity({
      isCanonicalProjectSession: false,
      mode: renderedMode,
      projectColor: null,
      session: movedUncoloredBranch,
      sessionId: movedUncoloredBranch.id,
      strength: 'bold'
    })!.hex
    rerender(
      <SidebarAndChatHarness
        activeSessionId={movedUncoloredBranch.id}
        looseSessions={[movedUncoloredBranch, detachedBranch]}
        pinnedSessions={[]}
        projectSessions={[hydratedChat, coloredParent]}
      />
    )
    expect(rowByTitle(looseList, 'Plain Project Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedMovedLooseHex
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedMovedLooseHex)

    // Optimistically detached branch also drops Atlas color in BOTH sidebar and open chat.
    const expectedDetachedLooseHex = resolveSessionRowVisualIdentity({
      isCanonicalProjectSession: false,
      mode: renderedMode,
      projectColor: null,
      session: detachedBranch,
      sessionId: detachedBranch.id,
      strength: 'bold'
    })!.hex
    rerender(
      <SidebarAndChatHarness
        activeSessionId={detachedBranch.id}
        looseSessions={[movedUncoloredBranch, detachedBranch]}
        pinnedSessions={[]}
        projectSessions={[hydratedChat, coloredParent]}
      />
    )
    expect(rowByTitle(looseList, 'Detached Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedDetachedLooseHex
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedDetachedLooseHex)
  })

  it('reactively updates both sidebar rows and open chat when fork parents hydrate asynchronously into carried, archived, or messaging stores', () => {
    const owner = { connectionId: null, profile: 'default' }
    const carriedBranch = {
      _branched_from: 'async-carried-parent',
      id: 'branch-from-carried',
      last_active: 220,
      parent_session_id: 'async-carried-parent',
      profile: 'default',
      started_at: 210,
      title: 'Carried Branch'
    } as SessionInfo
    const archivedBranch = {
      _branched_from: 'async-archived-parent',
      id: 'branch-from-archived',
      last_active: 215,
      parent_session_id: 'async-archived-parent',
      profile: 'default',
      started_at: 205,
      title: 'Archived Branch'
    } as SessionInfo
    const messagingBranch = {
      _branched_from: 'async-messaging-parent',
      id: 'branch-from-messaging',
      last_active: 212,
      parent_session_id: 'async-messaging-parent',
      profile: 'default',
      started_at: 202,
      title: 'Messaging Branch'
    } as SessionInfo

    $projects.set([
      {
        archived: false,
        color: '#3b82f6',
        folders: [{ path: '/workspace/atlas' }],
        id: 'proj_atlas',
        name: 'Atlas'
      } as never
    ])
    $sessions.set([carriedBranch, archivedBranch, messagingBranch])

    const { container, rerender } = render(
      <SidebarAndChatHarness
        activeSessionId={carriedBranch.id}
        looseSessions={[carriedBranch, archivedBranch, messagingBranch]}
        pinnedSessions={[]}
        projectSessions={[]}
      />
    )

    const rowByTitle = (root: ParentNode, label: string) =>
      [...root.querySelectorAll<HTMLElement>('.portal-session-row')].find(el => el.textContent?.includes(label))!
    const looseList = container.querySelector<HTMLElement>('[data-testid="loose-list"]')!
    const surface = container.querySelector<HTMLElement>('[data-chat-surface]')!
    const renderedMode = container.ownerDocument.documentElement.classList.contains('dark') ? 'dark' : 'light'

    const expectedHex = (row: SessionInfo, projectColor: null | string) =>
      resolveSessionRowVisualIdentity({
        isCanonicalProjectSession: false,
        mode: renderedMode,
        projectColor,
        session: row,
        sessionId: row.id,
        strength: 'bold'
      })!.hex

    // Before fork parents hydrate, all three branches start on their loose 16-color hash.
    expect(rowByTitle(looseList, 'Carried Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedHex(carriedBranch, null)
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedHex(carriedBranch, null))

    // 1. Async hydration into $portalCarriedSessions updates BOTH sidebar row and open chat 1-to-1.
    act(() => {
      $portalCarriedSessions.set({
        'async-carried-parent': {
          agent: agentSidebarKey(owner),
          carriedAt: 1,
          row: {
            cwd: '/workspace/atlas',
            id: 'async-carried-parent',
            last_active: 200,
            profile: 'default',
            started_at: 190,
            title: 'Carried Parent'
          } as SessionInfo,
          tombstones: new Map()
        }
      })
    })
    expect(rowByTitle(looseList, 'Carried Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedHex(carriedBranch, '#3b82f6')
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedHex(carriedBranch, '#3b82f6'))

    // 2. Async hydration into $archivedSessions updates BOTH sidebar row and open chat 1-to-1.
    rerender(
      <SidebarAndChatHarness
        activeSessionId={archivedBranch.id}
        looseSessions={[carriedBranch, archivedBranch, messagingBranch]}
        pinnedSessions={[]}
        projectSessions={[]}
      />
    )
    expect(rowByTitle(looseList, 'Archived Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedHex(archivedBranch, null)
    )
    act(() => {
      $archivedSessions.set([
        {
          archived: true,
          cwd: '/workspace/atlas',
          id: 'async-archived-parent',
          last_active: 180,
          profile: 'default',
          started_at: 170,
          title: 'Archived Parent'
        } as SessionInfo
      ])
    })
    expect(rowByTitle(looseList, 'Archived Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedHex(archivedBranch, '#3b82f6')
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedHex(archivedBranch, '#3b82f6'))

    // 3. Async hydration into $messagingSessions updates BOTH sidebar row and open chat 1-to-1.
    rerender(
      <SidebarAndChatHarness
        activeSessionId={messagingBranch.id}
        looseSessions={[carriedBranch, archivedBranch, messagingBranch]}
        pinnedSessions={[]}
        projectSessions={[]}
      />
    )
    expect(rowByTitle(looseList, 'Messaging Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedHex(messagingBranch, null)
    )
    act(() => {
      $messagingSessions.set([
        {
          cwd: '/workspace/atlas',
          id: 'async-messaging-parent',
          last_active: 185,
          profile: 'default',
          source: 'telegram',
          started_at: 175,
          title: 'Messaging Parent'
        } as SessionInfo
      ])
    })
    expect(rowByTitle(looseList, 'Messaging Branch').style.getPropertyValue('--cvi-row-hex')).toBe(
      expectedHex(messagingBranch, '#3b82f6')
    )
    expect(surface.style.getPropertyValue('--cvi-hex')).toBe(expectedHex(messagingBranch, '#3b82f6'))
  })
})

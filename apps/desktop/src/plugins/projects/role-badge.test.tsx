import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { RootTooltipProvider } from '@/components/ui/tooltip'

import { ProjectsRoleBadge } from './role-badge'
import { resetProjectsState, setProjectsRolesState } from './store'
import type { ProjectsRolesState } from './types'

const state: ProjectsRolesState = {
  active_segment_to_root: { 'segment-1': 'root-1' },
  assignments: {
    'root-1': { invalid_reason: null, role: 'owner', source: 'explicit' },
    'invalid-1': { invalid_reason: 'file too large', role: 'owner', source: 'explicit' }
  },
  roles: [{ icon: null, name: 'owner' }]
}

function renderBadge(props: Partial<Parameters<typeof ProjectsRoleBadge>[0]> = {}) {
  return render(
    <RootTooltipProvider>
      <ProjectsRoleBadge
        dotState="idle"
        fallback={<span data-testid="default-dot" />}
        projectColor={null}
        sessionId="root-1"
        {...props}
      />
    </RootTooltipProvider>
  )
}

afterEach(() => {
  cleanup()
  resetProjectsState()
})

describe('ProjectsRoleBadge', () => {
  it('returns the default dot when role state is not hydrated or no role applies', () => {
    for (const sessionId of ['root-1', 'plain-session']) {
      const { unmount } = renderBadge({ sessionId })

      expect(screen.getByTestId('default-dot')).toBeTruthy()
      expect(screen.queryByTestId('projects-role-badge')).toBeNull()
      unmount()
    }

    setProjectsRolesState({ ...state, assignments: {} })

    renderBadge({ sessionId: 'root-1' })

    expect(screen.getByTestId('default-dot')).toBeTruthy()
    expect(screen.queryByTestId('projects-role-badge')).toBeNull()
  })

  it('renders the owner glyph tinted by project colour on an idle session and resolves lineage segments', () => {
    setProjectsRolesState(state)

    renderBadge({ projectColor: '#3b82f6', sessionId: 'segment-1' })

    const badge = screen.getByTestId('projects-role-badge')
    const svg = badge.querySelector('svg')

    expect(badge.getAttribute('aria-label')).toBe('Role: owner')
    expect(badge.getAttribute('role')).toBe('img')
    expect(svg).not.toBeNull()
    expect(svg?.getAttribute('stroke-width')).toBe('1.4')
    expect(svg?.getAttribute('style')).toContain('color: rgb(59, 130, 246)')
    expect(svg?.style.color).toBe('rgb(59, 130, 246)')
  })

  it('tints by role palette colour when there is no project colour and marks live status', () => {
    setProjectsRolesState(state)

    renderBadge({ dotState: 'working', projectColor: null, statusLabel: 'Session running', sessionId: 'root-1' })

    const badge = screen.getByTestId('projects-role-badge')
    const svg = badge.querySelector('svg')

    expect(badge.getAttribute('aria-label')).toBe('Role: owner · Session running')
    expect(badge.getAttribute('role')).toBe('status')
    expect(svg?.getAttribute('stroke-width')).toBe('1.65')
    expect(svg?.style.color).toBe('var(--ui-accent)')
  })

  it('renders an invalid role as an accessible alert glyph', () => {
    setProjectsRolesState(state)

    renderBadge({ sessionId: 'invalid-1', statusLabel: 'Session running' })

    const badge = screen.getByTestId('projects-role-badge')

    expect(badge.getAttribute('role')).toBe('status')
    expect(badge.getAttribute('aria-label')).toBe('Role owner invalid: file too large · Session running')
    expect(badge.textContent).toBe('!')
    expect(badge.querySelector('svg')).toBeNull()
  })
})

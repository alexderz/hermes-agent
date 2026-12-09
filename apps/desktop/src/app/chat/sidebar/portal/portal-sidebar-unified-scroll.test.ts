import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, expect, it } from 'vitest'

const here = path.dirname(fileURLToPath(import.meta.url))
const css = readFileSync(path.join(here, 'portal-sidebar.css'), 'utf8')
const sidebar = readFileSync(path.join(here, 'portal-sidebar.tsx'), 'utf8')
const groups = readFileSync(path.join(here, 'portal-agent-groups.tsx'), 'utf8')
const chats = readFileSync(path.join(here, 'portal-group-chats.tsx'), 'utf8')

function block(selector: string): string {
  const start = css.indexOf(selector)

  expect(start, selector).toBeGreaterThanOrEqual(0)
  const open = css.indexOf('{', start)
  let depth = 0

  for (let i = open; i < css.length; i += 1) {
    if (css[i] === '{') {
      depth += 1
    } else if (css[i] === '}') {
      depth -= 1

      if (depth === 0) {
        return css.slice(open + 1, i)
      }
    }
  }

  throw new Error(`unclosed ${selector}`)
}

describe('portal sidebar unified scroll', () => {
  it('keeps one scrollport under the header and none inside Agents or This device', () => {
    const scroll = block('.portal-sidebar-scroll {')

    expect(scroll).toContain('overflow-y: auto')
    expect(scroll).toContain('flex: 1 1 auto')
    expect(scroll).toContain('min-height: 0')
    expect(block('.portal-sidebar .portal-sidebar-content {')).toContain('overflow: hidden')
    expect(block('.portal-sidebar .portal-section-scroll {')).toContain('overflow: visible')
    expect(block('.portal-sidebar .portal-section-scroll {')).not.toContain('overflow-y: auto')
    expect(block(".portal-sidebar [data-slot='pinned-section'][data-open='true'] {")).toContain('max-height: none')
    expect(block('.portal-hidden-agents {')).toContain('overflow: visible')
    expect(block('.portal-hidden-agents {')).not.toContain('overflow-y: auto')
    expect(
      block(".portal-sidebar [data-slot='gateway-group'][data-open='true'] > [data-slot='gateway-heading'] {")
    ).toContain('position: static')
    expect(css).not.toContain('max-height: 45%')
    expect(css).not.toContain('max-height: 50%')
    expect(css).not.toContain('position: sticky')
  })

  it('puts usage, New chat, Pinned and Agents in the marked scroll root, not the header', () => {
    const markup = sidebar.slice(sidebar.lastIndexOf('return ('))
    const headAt = markup.indexOf('<PortalSidebarHead')
    const rootAt = markup.indexOf('data-sidebar-scroll-root')
    const usageAt = markup.indexOf('<PortalSidebarMobileUsage')
    const newChatAt = markup.indexOf('<SimplifiedNewSession')
    const sectionsAt = markup.indexOf('sections()}')

    expect(headAt).toBeGreaterThanOrEqual(0)
    expect(rootAt).toBeGreaterThan(headAt)
    expect(usageAt).toBeGreaterThan(rootAt)
    expect(newChatAt).toBeGreaterThan(rootAt)
    expect(sectionsAt).toBeGreaterThan(rootAt)
    expect(groups).not.toContain('FadeScroll')
    expect(groups).not.toContain('overflow-y-auto')
    expect(chats).not.toContain('FadeScroll')
    expect(chats).not.toContain('maxHeight="12rem"')
  })

  it('tightens touch-drawer section gaps without dropping the row target', () => {
    const touch = block("html[data-portal-touch-drawer][data-shell='portal'] .portal-sidebar {")

    expect(touch).toContain('--portal-sidebar-scroll-gap: 0.25rem')
    expect(touch).toContain('--portal-sidebar-label-top: 0')
    expect(touch).toContain('--portal-sidebar-section-gap: 0.25rem')
    expect(css).toContain('min-height: var(--portal-touch-target)')
  })
})

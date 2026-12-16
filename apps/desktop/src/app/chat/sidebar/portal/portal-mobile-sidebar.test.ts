// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, expect, it } from 'vitest'

const here = path.dirname(fileURLToPath(import.meta.url))
const desktopRoot = path.resolve(here, '../../../../../')

function readDesktop(rel: string): string {
  return readFileSync(path.join(desktopRoot, rel), 'utf8')
}

function mediaBlock(css: string, query: string): string {
  const blocks: string[] = []
  let searchFrom = 0

  while (true) {
    const start = css.indexOf(query, searchFrom)

    if (start < 0) {
      break
    }

    const open = css.indexOf('{', start)
    let depth = 0
    let closed = false

    for (let i = open; i < css.length; i += 1) {
      if (css[i] === '{') {
        depth += 1
      } else if (css[i] === '}') {
        depth -= 1

        if (depth === 0) {
          blocks.push(css.slice(open, i + 1))
          searchFrom = i + 1
          closed = true
          break
        }
      }
    }

    if (!closed) {
      throw new Error(`unclosed ${query}`)
    }
  }

  expect(blocks.length).toBeGreaterThan(0)

  return blocks.join('\n')
}

interface StyleRule {
  order: number
  selector: string
  style: CSSStyleDeclaration
}

function mediaMatches(query: string, width: number): boolean {
  const parts = query.split(',').map(part => part.trim())

  return parts.some(part => {
    const max = part.match(/max-width:\s*([\d.]+)px/)
    const min = part.match(/min-width:\s*([\d.]+)px/)

    if (!max && !min) {
      return false
    }

    if (max && width > Number(max[1])) {
      return false
    }

    if (min && width < Number(min[1])) {
      return false
    }

    return true
  })
}

function collectRules(rules: CSSRuleList, width: number, out: StyleRule[], order: { n: number }): void {
  for (const rule of rules) {
    if (rule.type === CSSRule.MEDIA_RULE) {
      const media = rule as CSSMediaRule

      if (mediaMatches(media.conditionText || media.media.mediaText, width)) {
        collectRules(media.cssRules, width, out, order)
      }
    } else if (rule.type === CSSRule.STYLE_RULE) {
      const styleRule = rule as CSSStyleRule

      out.push({ order: order.n, selector: styleRule.selectorText, style: styleRule.style })
      order.n += 1
    }
  }
}

function readBalanced(source: string, open: number): string {
  let depth = 0

  for (let i = open; i < source.length; i += 1) {
    if (source[i] === '(') {
      depth += 1
    } else if (source[i] === ')') {
      depth -= 1

      if (depth === 0) {
        return source.slice(open + 1, i)
      }
    }
  }

  return source.slice(open + 1)
}

function splitTopLevel(source: string): string[] {
  const parts: string[] = []
  let depth = 0
  let start = 0

  for (let i = 0; i < source.length; i += 1) {
    if (source[i] === '(') {
      depth += 1
    } else if (source[i] === ')') {
      depth -= 1
    } else if (source[i] === ',' && depth === 0) {
      parts.push(source.slice(start, i))
      start = i + 1
    }
  }

  parts.push(source.slice(start))

  return parts
}

function skipIdent(source: string, index: number): number {
  let i = index

  while (i < source.length && /[\w-]/.test(source[i])) {
    i += 1
  }

  return i
}

type Spec = [number, number, number]

function compareSpec(left: Spec, right: Spec): number {
  for (let i = 0; i < 3; i += 1) {
    if (left[i] !== right[i]) {
      return left[i] - right[i]
    }
  }

  return 0
}

/** Specificity of one complex selector. `:is` / `:not` / `:has` take their most specific argument. */
function specOf(selector: string): Spec {
  let a = 0
  let b = 0
  let c = 0
  let i = 0

  while (i < selector.length) {
    const fn = /^:(is|not|has|where)\(/.exec(selector.slice(i))

    if (fn) {
      const open = i + fn[0].length - 1
      const inner = readBalanced(selector, open)

      if (fn[1] !== 'where') {
        let best: Spec = [0, 0, 0]

        for (const arg of splitTopLevel(inner)) {
          const spec = specOf(arg)

          if (compareSpec(spec, best) > 0) {
            best = spec
          }
        }

        a += best[0]
        b += best[1]
        c += best[2]
      }

      i = open + inner.length + 2
      continue
    }

    const ch = selector[i]

    if (ch === ' ' || ch === '>' || ch === '+' || ch === '~' || ch === '\n') {
      i += 1
      continue
    }

    if (ch === '#') {
      a += 1
      i = skipIdent(selector, i + 1)
      continue
    }

    if (ch === '.') {
      b += 1
      i = skipIdent(selector, i + 1)
      continue
    }

    if (ch === '[') {
      b += 1
      i = selector.indexOf(']', i) + 1
      continue
    }

    if (ch === ':') {
      if (selector[i + 1] === ':') {
        c += 1
        i = skipIdent(selector, i + 2)
        continue
      }

      b += 1
      i = skipIdent(selector, i + 1)

      if (selector[i] === '(') {
        const inner = readBalanced(selector, i)

        i += inner.length + 2
      }

      continue
    }

    if (/[a-zA-Z*]/.test(ch)) {
      c += 1
      i = skipIdent(selector, i)
      continue
    }

    i += 1
  }

  return [a, b, c]
}

function matchingSpec(element: Element, selector: string): Spec | null {
  let best: Spec | null = null

  for (const part of splitTopLevel(selector)) {
    const trimmed = part.trim()

    if (!trimmed || !element.matches(trimmed)) {
      continue
    }

    const spec = specOf(trimmed)

    if (!best || compareSpec(spec, best) > 0) {
      best = spec
    }
  }

  return best
}

function installSheet(css: string): CSSStyleSheet {
  const style = document.createElement('style')

  style.textContent = css.replace(/\/\*[\s\S]*?\*\//g, '')
  document.head.appendChild(style)

  return style.sheet!
}

function winning(element: Element, property: string, rules: StyleRule[]): string {
  let best: { important: boolean; order: number; spec: Spec; value: string } | null = null

  for (const rule of rules) {
    const spec = matchingSpec(element, rule.selector)
    const value = rule.style.getPropertyValue(property)

    if (!spec || !value) {
      continue
    }

    const important = rule.style.getPropertyPriority(property) === 'important'
    let better = !best

    if (best && !better) {
      if (important !== best.important) {
        better = important
      } else if (compareSpec(spec, best.spec) > 0) {
        better = true
      } else if (compareSpec(spec, best.spec) === 0 && rule.order >= best.order) {
        better = true
      }
    }

    if (better) {
      best = { important, order: rule.order, spec, value }
    }
  }

  return best?.value ?? ''
}

function rulesAt(sheet: CSSStyleSheet, width: number): StyleRule[] {
  const out: StyleRule[] = []

  collectRules(sheet.cssRules, width, out, { n: 0 })

  return out
}

describe('compact portal sidebar readability', () => {
  it('keeps the desktop collapsed rail at the traffic-light width and narrows only compact hosts without lights', () => {
    const navStore = readDesktop('src/store/global-nav.ts')
    const nav = readDesktop('src/app/chat/sidebar/simplified-global-nav.tsx')

    expect(navStore).toContain('export const GLOBAL_NAV_COLLAPSED_WIDTH = 80')
    expect(navStore).toContain('export const GLOBAL_NAV_COMPACT_WIDTH = 56')
    expect(navStore).toContain('export function compactGlobalNavWidth')
    expect(nav).toContain('compactGlobalNavWidth(compactNavHost(connection))')
    expect(nav).not.toContain('compact ? GLOBAL_NAV_COLLAPSED_WIDTH')
    expect(nav).not.toContain('compact ? GLOBAL_NAV_COMPACT_WIDTH')
  })

  it('does not subtract the rail from the 340px panel cap on compact, and trims the scrim to 2.5rem', () => {
    const css = readDesktop('src/app/redesign/tokens/space.css')
    const compact = mediaBlock(css, '@media (max-width: 639.98px)')
    const base = css.slice(0, css.indexOf('@media (max-width: 639.98px)'))

    expect(base).toContain(
      '--portal-sheet-width: min(var(--sessions-pane-width), calc((100vw - 3.5rem) / var(--browser-ui-scale, 1)))'
    )
    expect(base).toContain(
      '--portal-sheet-panel-width: calc(var(--portal-sheet-width) - var(--portal-rail-width) + var(--portal-rail-reserve))'
    )
    expect(compact).toContain('--portal-rail-width: 3.5rem')
    expect(compact).toContain('min(\n      var(--sessions-pane-width)')
    expect(compact).toContain('(100vw - 2.5rem) / var(--browser-ui-scale, 1) - var(--portal-rail-width)')
    expect(compact).not.toContain('100vw - 3.5rem')
    expect(compact).toContain('--portal-rail-reserve: 0px')
  })

  it('tightens nested branch indent on compact without changing the desktop indent', () => {
    const css = readDesktop('src/app/redesign/tokens/sidebar.css')
    const compact = mediaBlock(css, '@media (max-width: 639.98px)')

    expect(css).toContain('--portal-sidebar-branch-indent: 1.5rem;')
    expect(compact).toContain('--portal-sidebar-branch-indent: var(--portal-space-compact);')
    expect(compact).toContain('--portal-sidebar-branch-pad: var(--portal-sidebar-bleed);')
  })
})

describe('compact sidebar cascade', () => {
  const shell = installSheet(readDesktop('src/app/redesign/portal-shell.css'))
  const sidebar = installSheet(readDesktop('src/app/chat/sidebar/portal/portal-sidebar.css'))
  const tokens = installSheet(
    readDesktop('src/app/redesign/tokens/space.css') + readDesktop('src/app/redesign/tokens/sidebar.css')
  )

  function fixture(): {
    aside: HTMLElement
    badge: HTMLElement
    brand: HTMLElement
    branchMeta: HTMLElement
    header: HTMLElement
    main: HTMLElement
    meta: HTMLElement
    search: HTMLElement
  } {
    document.documentElement.dataset.shell = 'portal'
    document.body.innerHTML = `
      <nav class="portal-rail" data-collapsed="true" data-slot="global-nav">
        <div class="portal-nav-header">
          <span class="portal-nav-wing-badge" data-slot="global-nav-badge"></span>
          <span class="portal-nav-brand">Hermes Agent</span>
          <button class="portal-nav-search-btn" type="button"></button>
        </div>
      </nav>
      <div class="portal-agent-sessions">
        <div class="portal-session-item" data-actions="">
          <div class="portal-session-row">
            <span data-slot="session-row-leading"></span>
            <span class="portal-session-main" data-slot="session-main">
              <button class="portal-session-open" type="button"><span class="portal-session-title">Title</span></button>
              <span class="portal-session-aside" data-slot="session-aside">
                <span class="portal-session-meta"></span>
              </span>
            </span>
          </div>
        </div>
        <div class="portal-branch-list">
          <div class="portal-session-row">
            <span class="portal-session-main">
              <button class="portal-session-open" type="button"></button>
              <span class="portal-session-aside">
                <span class="portal-session-meta"></span>
              </span>
            </span>
          </div>
        </div>
      </div>
    `
    const q = (selector: string) => document.querySelector<HTMLElement>(selector)!

    return {
      aside: q('.portal-session-item .portal-session-aside'),
      badge: q('.portal-nav-wing-badge'),
      brand: q('.portal-nav-brand'),
      branchMeta: q('.portal-branch-list .portal-session-meta'),
      header: q('.portal-nav-header'),
      main: q('.portal-session-item .portal-session-main'),
      meta: q('.portal-session-item .portal-session-meta'),
      search: q('.portal-nav-search-btn')
    }
  }

  it('counts selector specificity the way the cascade does', () => {
    expect(specOf('.portal-agent-sessions .portal-branch-list .portal-session-meta')).toEqual([0, 3, 0])
    expect(specOf('.portal-agent-sessions .portal-branch-list .portal-session-aside .portal-session-meta')).toEqual([
      0, 4, 0
    ])
    expect(specOf('.portal-session-aside .portal-session-meta')).toEqual([0, 2, 0])
  })

  it('hides the brand and search on the compact rail and centres the header', () => {
    const nodes = fixture()
    const compact = rulesAt(shell, 360)
    const desktop = rulesAt(shell, 800)

    expect(winning(nodes.brand, 'display', compact)).toBe('none')
    expect(winning(nodes.search, 'display', compact)).toBe('none')
    expect(winning(nodes.badge, 'display', compact)).not.toBe('none')
    expect(winning(nodes.header, 'justify-content', compact)).toBe('center')
    expect(winning(nodes.header, 'padding-inline', compact)).toBe('0px')
    expect(winning(nodes.brand, 'display', desktop)).not.toBe('none')
  })

  it('stacks the title column only below 640px and clears the branch-row margin', () => {
    const nodes = fixture()
    const compact = rulesAt(sidebar, 360)
    const desktop = rulesAt(sidebar, 800)

    expect(winning(nodes.main, 'display', desktop)).toBe('contents')
    expect(winning(nodes.aside, 'display', desktop)).toBe('contents')
    expect(winning(nodes.main, 'display', compact)).toBe('flex')
    expect(winning(nodes.main, 'flex-direction', compact)).toBe('column')
    expect(winning(nodes.aside, 'display', compact)).toBe('flex')
    expect(winning(nodes.aside, 'align-items', compact)).toBe('center')
    expect(winning(nodes.aside, 'max-height', compact)).toBe('')
    expect(winning(nodes.aside, 'overflow', compact)).toBe('')
    expect(winning(nodes.aside, 'padding-inline-start', compact)).toBe('')
    expect(winning(nodes.meta, 'margin-inline-start', compact)).toBe('0px')
    expect(winning(nodes.branchMeta, 'margin-inline-start', compact)).toBe('0px')
    expect(winning(nodes.main, 'display', desktop)).not.toBe('flex')
  })

  it('keeps the compact scrim at 2.5rem and the browser rail token at 3.5rem', () => {
    document.documentElement.dataset.shell = 'portal'
    const compact = rulesAt(tokens, 360)
    const root = document.documentElement

    expect(winning(root, '--portal-rail-width', compact)).toBe('3.5rem')
    expect(winning(root, '--portal-sheet-panel-max-width', compact)).toContain('2.5rem')
    expect(winning(root, '--portal-sheet-panel-max-width', compact)).not.toContain('3.5rem')
  })

  it('hides the rail on the sessions sheet and starts that drawer flush at x=0', () => {
    const css = readDesktop('src/app/redesign/portal-shell.css')
    const compact = mediaBlock(css, '@media (max-width: 639.98px)')

    expect(compact).toContain("[data-portal-sheet='page'], [data-portal-sheet='nav']")
    expect(compact).toContain("[data-compact-rail-lights][data-portal-sheet='sessions']")
    expect(compact).not.toContain(
      ":is([data-portal-sheet='sessions'], [data-portal-sheet='page'], [data-portal-sheet='nav'])"
    )
    expect(compact).toContain('inset-inline-start: 0;')
    expect(compact).toContain('var(--sessions-pane-max-width)')
    expect(compact).toContain('(100vw - 2.5rem) / var(--browser-ui-scale, 1))')
    expect(compact).not.toContain(
      "not([data-compact-rail-lights])[data-portal-sheet='sessions'] {\n    --portal-sheet-panel-width: min(\n      var(--sessions-pane-max-width),\n      calc((100vw - 2.5rem) / var(--browser-ui-scale, 1) - var(--portal-rail-width))"
    )
  })

  it('hides the permanent rail on an unfolded touch drawer and keeps it on a fine-pointer medium window', () => {
    const nodes = fixture()
    const root = document.documentElement
    const wideEnough = rulesAt(shell, 800)

    root.setAttribute('data-portal-touch-drawer', '')
    expect(winning(nodes.brand.parentElement!.parentElement!, 'display', wideEnough)).toBe('none')

    root.removeAttribute('data-portal-touch-drawer')
    expect(winning(nodes.brand.parentElement!.parentElement!, 'display', wideEnough)).not.toBe('none')
  })
})

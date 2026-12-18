import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { describe, expect, it } from 'vitest'

/**
 * Keyboard-open Portal chrome. jsdom's CSS engine hangs on these stylesheets' nested
 * :is/:has and container queries, so this walks the source as a rule tree (media and
 * container context included) and checks which declarations actually apply. Pixel
 * geometry is measured in Chromium, not here.
 */

const here = dirname(fileURLToPath(import.meta.url))
const desktop = join(here, '../../../../..')

function read(rel: string): string {
  return readFileSync(join(desktop, rel), 'utf8')
}

interface CssRule {
  at: string[]
  declarations: Map<string, string>
  selector: string
}

function skipComment(source: string, index: number): number {
  if (source.startsWith('/*', index)) {
    const end = source.indexOf('*/', index + 2)

    return end === -1 ? source.length : end + 2
  }

  return index
}

/** Brace-aware rule walk. At-rules keep their condition so a declaration can be
 *  told apart from the same property in a different media or container query. */
function parseRules(source: string): CssRule[] {
  const rules: CssRule[] = []
  const at: string[] = []
  let i = 0

  while (i < source.length) {
    i = skipComment(source, i)

    if (i >= source.length) {
      break
    }

    if (source[i] === '}') {
      at.pop()
      i += 1
      continue
    }

    if (/\s/.test(source[i]!)) {
      i += 1
      continue
    }

    const open = source.indexOf('{', i)

    if (open === -1) {
      break
    }

    const prelude = source.slice(i, open).replace(/\s+/g, ' ').trim()

    if (prelude.startsWith('@')) {
      at.push(prelude)
      i = open + 1
      continue
    }

    const close = source.indexOf('}', open)

    if (close === -1) {
      break
    }

    const declarations = new Map<string, string>()

    for (const raw of source.slice(open + 1, close).split(';')) {
      const line = raw.replace(/\/\*[\s\S]*?\*\//g, '').trim()
      const colon = line.indexOf(':')

      if (colon === -1) {
        continue
      }

      declarations.set(line.slice(0, colon).trim(), line.slice(colon + 1).trim())
    }

    rules.push({ at: [...at], declarations, selector: prelude })
    i = close + 1
  }

  return rules
}

function matches(rule: CssRule, selectorPart: string, atIncludes?: string): boolean {
  const selector = rule.selector.includes(selectorPart)
  const at = atIncludes
    ? rule.at.some(condition => condition.includes(atIncludes)) || rule.selector.includes(atIncludes)
    : true

  return selector && at
}

function decl(rules: CssRule[], selectorPart: string, property: string, atIncludes?: string): string | undefined {
  const hits = rules.filter(rule => matches(rule, selectorPart, atIncludes) && rule.declarations.has(property))

  return hits.at(-1)?.declarations.get(property)
}

const composer = parseRules(read('src/app/redesign/portal-composer.css'))
const stage = parseRules(read('src/app/chat/stage.css'))
const shell = parseRules(read('src/app/redesign/portal-shell.css'))
const chip = parseRules(read('src/components/chat-identity-chip.css'))
const thread = parseRules(read('src/components/assistant-ui/thread/redesign.css'))
const styles = read('src/styles.css')

const KEYBOARD = "[data-virtual-keyboard='open']"
const NARROW = 'max-width: 639.98px'

describe('portal keyboard-open space', () => {
  it('caps the card, editor, attachments and dock on every open keyboard, folded or unfolded', () => {
    const surface = composer.filter(
      rule =>
        matches(rule, KEYBOARD) &&
        rule.selector.includes('[data-portal-composer]') &&
        rule.selector.includes("[data-slot='composer-surface']") &&
        !rule.at.some(condition => condition.includes(NARROW))
    )

    expect(surface.at(-1)?.declarations.get('padding')).toBe('4px 6px')
    expect(surface.at(-1)?.declarations.get('--composer-input-max-height')).toBe('3.75rem')
    expect(surface.at(-1)?.selector).toContain(':not([data-dictating], [data-voice-active])')

    expect(decl(composer, "[data-slot='composer-rich-input']", 'max-height', KEYBOARD)).toBe('3.75rem')

    const attachments = composer.find(
      rule =>
        matches(rule, KEYBOARD) &&
        rule.selector.includes("[data-slot='composer-attachments']") &&
        !rule.at.some(condition => condition.includes(NARROW))
    )

    expect(attachments?.declarations.get('flex-wrap')).toBe('nowrap')
    expect(attachments?.declarations.get('overflow-x')).toBe('auto')
    expect(attachments?.declarations.get('padding')).toBe('4px 2px 2px')
    expect(attachments?.declarations.get('max-height')).toBe('calc(2rem + 6px)')
    expect(decl(composer, "[data-slot='composer-attachment']", 'max-height', KEYBOARD)).toBe('2rem')

    expect(decl(stage, KEYBOARD, '--portal-composer-dock-floor')).toBe('2px')
    expect(decl(stage, KEYBOARD, '--portal-composer-dock-fade')).toBe('2px')
    expect(stage.find(rule => matches(rule, KEYBOARD))?.at.some(condition => condition.includes(NARROW))).toBe(false)
    expect(decl(composer, KEYBOARD, '--thread-last-message-clearance')).toBe(
      'calc(var(--composer-surface-measured-height) + 0.75rem)'
    )
  })

  it('keeps one row at every width while the keyboard is open, even when the draft wraps', () => {
    const row = composer.find(
      rule =>
        matches(rule, KEYBOARD) &&
        !rule.at.some(condition => condition.includes(NARROW)) &&
        rule.selector.includes('.portal-composer-body:not([data-dictating], [data-voice-active])') &&
        rule.declarations.has('grid-template-areas')
    )

    expect(row?.declarations.get('grid-template-areas')?.replace(/\s+/g, ' ')).toBe(
      "'q q q' 'chips chips chips' 'add field tools'"
    )
    expect(row?.declarations.get('align-items')).toBe('end')
    expect(row?.selector.includes('[data-expanded]')).toBe(false)

    expect(
      composer.some(
        rule => matches(rule, KEYBOARD) && rule.declarations.get('grid-template-areas')?.includes('field field field')
      )
    ).toBe(false)

    expect(
      composer.some(
        rule =>
          matches(rule, KEYBOARD) &&
          !rule.at.some(condition => condition.includes(NARROW)) &&
          rule.selector.includes('.portal-composer-model:not([data-menu-open])') &&
          rule.declarations.get('display') === 'none'
      )
    ).toBe(true)
    expect(
      composer.some(
        rule =>
          matches(rule, KEYBOARD) &&
          !rule.at.some(condition => condition.includes(NARROW)) &&
          rule.selector.includes('.portal-composer-voice') &&
          rule.selector.includes('[data-dictating]') &&
          rule.declarations.get('display') === 'none'
      )
    ).toBe(true)

    expect(
      decl(
        composer,
        ".portal-composer-body[data-expanded]:not([data-dictating], [data-voice-active]) [data-slot='composer-rich-input']",
        'padding',
        KEYBOARD
      )
    ).toBe('3px 4px')

    const shrink = composer.find(
      rule =>
        rule.at.some(condition => condition.includes('max-width: 400px')) &&
        rule.declarations.has('--composer-control-size')
    )

    expect(shrink?.declarations.get('--composer-control-size')).toBe('2rem')
    expect(shrink?.at.some(condition => condition.includes(NARROW))).toBe(true)
    expect(shrink?.selector).toContain(':not([data-dictating], [data-voice-active])')

    const squared = composer.find(
      rule =>
        matches(rule, KEYBOARD, NARROW) &&
        rule.declarations.get('width') === 'var(--composer-control-size)' &&
        rule.selector.includes(':is(button, a)')
    )

    expect(squared?.selector).toContain(":not([data-testid='model-pill'])")
  })

  it('trims the chat bar and hides only the floating agent chip while a keyboard is open', () => {
    expect(decl(shell, KEYBOARD, '--portal-chat-bar-height')).toBe('2.5rem')
    expect(shell.find(rule => rule.declarations.get('--portal-chat-bar-height') === '2.5rem')?.at).toEqual([])
    expect(decl(shell, KEYBOARD, 'max-height')).toBe('2rem')
    expect(
      chip
        .find(rule => rule.selector.includes("[data-placement='floating']") && rule.selector.includes(KEYBOARD))
        ?.declarations.get('display')
    ).toBe('none')
    expect(
      chip.some(
        rule => rule.selector.includes("[data-placement='band']") && rule.declarations.get('display') === 'none'
      )
    ).toBe(false)
  })

  it('hides the prompt-jump pill and tightens the last-line gap while a keyboard is open', () => {
    expect(styles).toContain(
      ":root[data-shell='portal'][data-virtual-keyboard='open'] [data-prompt-jump] .thread-jump-button[data-edge='top']"
    )
    expect(styles).toContain('display: none !important')

    expect(decl(thread, "[data-slot='aui_message-group']", 'padding-bottom', KEYBOARD)).toBe('0')
    expect(decl(thread, "[data-slot='aui_msg-actions']", 'padding', KEYBOARD)).toBe('0')
    expect(decl(thread, '.aui-message-actions-touch', 'height', KEYBOARD)).toBe('1.375rem')
    expect(decl(thread, '.aui-message-actions-touch', 'margin', KEYBOARD)).toBe('0')

    const touch = thread.find(
      rule =>
        rule.selector.includes('.aui-message-actions-touch') &&
        rule.selector.includes('button') &&
        rule.declarations.has('min-height')
    )

    expect(touch?.declarations.get('min-height')).toBe('1.375rem')
    expect(touch?.declarations.get('height')).toBe('1.375rem')
    expect(
      touch?.at.some(condition => condition.includes('pointer: coarse') || condition.includes('hover: none'))
    ).toBe(true)
    expect(touch?.selector).toContain(KEYBOARD)
  })

  it('does not restyle the closed keyboard or the classic composer', () => {
    const resting = composer.find(
      rule =>
        rule.selector === ":root[data-shell='portal'] [data-portal-composer] [data-slot='composer-surface']" &&
        rule.declarations.has('padding')
    )

    expect(resting?.declarations.get('padding')).toBe('7px 7px 9px')
    expect(resting?.selector.includes(KEYBOARD)).toBe(false)

    expect(
      shell.some(
        rule => !rule.selector.includes(KEYBOARD) && rule.declarations.get('--portal-chat-bar-height') === '2.5rem'
      )
    ).toBe(false)
    expect(
      composer.some(
        rule => rule.declarations.get('padding') === '4px 6px' && !rule.selector.includes('[data-portal-composer]')
      )
    ).toBe(false)
  })
})

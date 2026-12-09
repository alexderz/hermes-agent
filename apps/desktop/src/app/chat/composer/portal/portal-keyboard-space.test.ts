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
    expect(surface.at(-1)?.declarations.get('--composer-input-max-height')).toBe('4.5rem')
    expect(surface.at(-1)?.selector).toContain(':not(:has([data-dictating], [data-voice-active]))')

    expect(
      decl(
        composer,
        "[data-slot='composer-rich-input']",
        'max-height',
        KEYBOARD
      )
    ).toBe('4.5rem')

    const attachments = composer.find(
      rule =>
        matches(rule, KEYBOARD) &&
        rule.selector.includes("[data-slot='composer-attachments']") &&
        !rule.at.some(condition => condition.includes(NARROW))
    )

    expect(attachments?.declarations.get('flex-wrap')).toBe('nowrap')
    expect(attachments?.declarations.get('overflow-x')).toBe('auto')
    expect(attachments?.declarations.get('max-height')).toBe('2.25rem')
    expect(
      decl(composer, "[data-slot='composer-attachment']", 'max-height', KEYBOARD)
    ).toBe('2rem')

    expect(decl(stage, KEYBOARD, '--portal-composer-dock-floor')).toBe('2px')
    expect(decl(stage, KEYBOARD, '--portal-composer-dock-fade')).toBe('2px')
    expect(stage.find(rule => matches(rule, KEYBOARD))?.at.some(condition => condition.includes(NARROW))).toBe(false)
  })

  it('collapses the resting row only below 640px, and keeps an open model menu and dictation', () => {
    const row = composer.find(
      rule =>
        matches(rule, KEYBOARD, NARROW) &&
        rule.selector.includes('.portal-composer-body:not([data-expanded], [data-dictating], [data-voice-active])') &&
        rule.declarations.has('grid-template-areas')
    )

    expect(row?.declarations.get('grid-template-areas')?.replace(/\s+/g, ' ')).toBe("'q q q' 'chips chips chips' 'add field tools'")
    expect(row?.declarations.get('align-items')).toBe('center')

    const grown = composer.find(
      rule =>
        matches(rule, KEYBOARD, NARROW) &&
        rule.selector.includes('.portal-composer-body[data-expanded]:not([data-dictating], [data-voice-active])') &&
        rule.declarations.has('grid-template-areas')
    )

    expect(grown?.declarations.get('grid-template-areas')?.replace(/\s+/g, ' ')).toContain("'field field field'")
    expect(grown?.declarations.get('grid-template-areas')?.replace(/\s+/g, ' ')).toContain("'add . tools'")

    expect(
      composer.some(
        rule =>
          matches(rule, KEYBOARD, NARROW) &&
          rule.selector.includes(".portal-composer-model:not(:has([aria-expanded='true']))") &&
          rule.declarations.get('display') === 'none'
      )
    ).toBe(true)
    expect(
      composer.some(
        rule =>
          matches(rule, KEYBOARD, NARROW) &&
          rule.selector.includes('.portal-composer-voice') &&
          !rule.selector.includes('[data-dictating]') === false &&
          rule.declarations.get('display') === 'none'
      )
    ).toBe(true)

    const shrink = composer.find(rule => rule.at.some(condition => condition.includes('max-width: 380px')) && rule.declarations.has('--composer-control-size'))

    expect(shrink?.declarations.get('--composer-control-size')).toBe('2rem')
    expect(shrink?.at.some(condition => condition.includes(NARROW))).toBe(true)
    expect(shrink?.selector).toContain(':not([data-dictating], [data-voice-active])')

    expect(
      composer.some(
        rule => matches(rule, KEYBOARD) && rule.selector.includes('grid-template-areas') && !rule.at.some(condition => condition.includes(NARROW))
      )
    ).toBe(false)
  })

  it('trims the chat bar and hides only the floating agent chip while a keyboard is open', () => {
    expect(decl(shell, KEYBOARD, '--portal-chat-bar-height')).toBe('2.5rem')
    expect(shell.find(rule => rule.declarations.get('--portal-chat-bar-height') === '2.5rem')?.at).toEqual([])
    expect(decl(shell, KEYBOARD, 'max-height')).toBe('2rem')
    expect(
      chip.find(rule => rule.selector.includes("[data-placement='floating']") && rule.selector.includes(KEYBOARD))?.declarations.get('display')
    ).toBe('none')
    expect(chip.some(rule => rule.selector.includes("[data-placement='band']") && rule.declarations.get('display') === 'none')).toBe(false)
  })

  it('does not restyle the closed keyboard or the classic composer', () => {
    const resting = composer.find(
      rule =>
        rule.selector === ":root[data-shell='portal'] [data-portal-composer] [data-slot='composer-surface']" &&
        rule.declarations.has('padding')
    )

    expect(resting?.declarations.get('padding')).toBe('7px 7px 9px')
    expect(resting?.selector.includes(KEYBOARD)).toBe(false)

    expect(shell.some(rule => !rule.selector.includes(KEYBOARD) && rule.declarations.get('--portal-chat-bar-height') === '2.5rem')).toBe(false)
    expect(
      composer.some(
        rule =>
          rule.declarations.get('padding') === '4px 6px' &&
          !rule.selector.includes('[data-portal-composer]')
      )
    ).toBe(false)
  })
})

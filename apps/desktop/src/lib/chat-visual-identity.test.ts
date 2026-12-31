import { beforeEach, describe, expect, it } from 'vitest'

import {
  buildChatIdentityTileUrl,
  CHAT_VISUAL_IDENTITY_COLORS,
  CHAT_VISUAL_IDENTITY_MOTIFS,
  CHAT_VISUAL_IDENTITY_PRESETS,
  CHAT_VISUAL_IDENTITY_PROJECT_SHADES,
  CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS,
  CHAT_VISUAL_IDENTITY_TAB_PRESETS,
  chatTabIdentityCssVars,
  clearChatIdentityTileCache,
  fnv1a32,
  getContrastInk,
  parseCssColorToRgb,
  resolveChatVisualIdentity,
  resolveSessionRowVisualIdentity
} from '@/lib/chat-visual-identity'
import type { SessionInfo } from '@/types/hermes'

describe('chat-visual-identity core resolver', () => {
  beforeEach(() => {
    clearChatIdentityTileCache()
  })

  it('defines 16 unique jewel-tone fallback color pairs with valid dark and light hex values', () => {
    expect(CHAT_VISUAL_IDENTITY_COLORS).toHaveLength(16)

    const ids = new Set(CHAT_VISUAL_IDENTITY_COLORS.map(color => color.id))
    const names = new Set(CHAT_VISUAL_IDENTITY_COLORS.map(color => color.name))

    expect(ids.size).toBe(16)
    expect(names.size).toBe(16)

    for (const color of CHAT_VISUAL_IDENTITY_COLORS) {
      expect(color.dark).toMatch(/^#[0-9a-f]{6}$/i)
      expect(color.light).toMatch(/^#[0-9a-f]{6}$/i)
      expect(color.dark).not.toBe(color.light)
    }
  })

  it('defines 20 unique minimalist SVG motifs including the 3-spot asymmetric mushroom', () => {
    expect(CHAT_VISUAL_IDENTITY_MOTIFS).toHaveLength(20)

    const ids = new Set(CHAT_VISUAL_IDENTITY_MOTIFS.map(motif => motif.id))
    const names = new Set(CHAT_VISUAL_IDENTITY_MOTIFS.map(motif => motif.name))

    expect(ids.size).toBe(20)
    expect(names.size).toBe(20)

    for (const motif of CHAT_VISUAL_IDENTITY_MOTIFS) {
      expect(motif.shapes.length).toBeGreaterThan(0)
    }

    const mushroom = CHAT_VISUAL_IDENTITY_MOTIFS.find(motif => motif.id === 'mushroom')!
    const spots = mushroom.shapes.filter(shape => shape.kind === 'circle')

    expect(spots).toEqual([
      { kind: 'circle', cx: 17.2, cy: 20, r: 2.2 },
      { kind: 'circle', cx: 26.4, cy: 15, r: 1.7 },
      { kind: 'circle', cx: 32.4, cy: 21.6, r: 1.2 }
    ])
  })

  it('produces stable deterministic fnv1a32 hashes and preserves identity across lineage rotations', () => {
    const h1 = fnv1a32('sess_01j9nav8k2')
    const h2 = fnv1a32('sess_01j9nav8k2')

    expect(h1).toBe(h2)
    expect(h1).toBeGreaterThanOrEqual(0)
    expect(fnv1a32('sess_01j9nav8k2:motif')).not.toBe(h1)

    const rootSession = { id: 'sess_root_1' } as SessionInfo
    const rotatedSession = { id: 'sess_tip_2', _lineage_root_id: 'sess_root_1' } as SessionInfo

    const fromRoot = resolveChatVisualIdentity({
      mode: 'dark',
      session: rootSession,
      sessionId: rootSession.id,
      strength: 'bold'
    })!
    const fromTip = resolveChatVisualIdentity({
      mode: 'dark',
      session: rotatedSession,
      sessionId: rotatedSession.id,
      strength: 'bold'
    })!

    expect(fromTip.durableId).toBe('sess_root_1')
    expect(fromTip.colorIndex).toBe(fromRoot.colorIndex)
    expect(fromTip.motifIndex).toBe(fromRoot.motifIndex)
    expect(fromTip.hex).toBe(fromRoot.hex)
    expect(fromTip.motif.id).toBe(fromRoot.motif.id)
  })

  it('parses hex, rgb, and hsl CSS colors accurately', () => {
    expect(parseCssColorToRgb('#14b8a6')).toEqual({ r: 20, g: 184, b: 166 })
    expect(parseCssColorToRgb('#0af')).toEqual({ r: 0, g: 170, b: 255 })
    expect(parseCssColorToRgb('rgb(59, 130, 246)')).toEqual({ r: 59, g: 130, b: 246 })
    expect(parseCssColorToRgb('rgba(244, 63, 94, 0.9)')).toEqual({ r: 244, g: 63, b: 94 })
    expect(parseCssColorToRgb('hsl(180 68% 58%)')).toEqual({ r: 75, g: 221, b: 221 })
    expect(parseCssColorToRgb('hsl(0, 100%, 50%)')).toEqual({ r: 255, g: 0, b: 0 })
    expect(parseCssColorToRgb('not-a-color')).toBeNull()
  })

  it('inherits project colors while keeping the per-chat deterministic motif, and falls back cleanly', () => {
    const baseline = resolveChatVisualIdentity({
      mode: 'dark',
      sessionId: 'sess_project_demo',
      strength: 'bold'
    })!
    const inheritedDark = resolveChatVisualIdentity({
      mode: 'dark',
      projectColor: 'hsl(210 68% 58%)',
      sessionId: 'sess_project_demo',
      strength: 'bold'
    })!
    const inheritedLight = resolveChatVisualIdentity({
      mode: 'light',
      projectColor: 'hsl(210 68% 58%)',
      sessionId: 'sess_project_demo',
      strength: 'bold'
    })!
    const invalidFallback = resolveChatVisualIdentity({
      mode: 'dark',
      projectColor: 'invalid-color',
      sessionId: 'sess_project_demo',
      strength: 'bold'
    })!

    expect(baseline.colorSource).toBe('hash')
    expect(inheritedDark.colorSource).toBe('project')
    expect(inheritedLight.colorSource).toBe('project')
    expect(inheritedDark.motif.id).toBe(baseline.motif.id)
    expect(inheritedLight.motif.id).toBe(baseline.motif.id)
    // Light mode adapts bright HSL project colors darker for legibility on light backgrounds.
    expect(inheritedLight.hex).not.toBe(inheritedDark.hex)
    expect(invalidFallback.colorSource).toBe('hash')
    expect(invalidFallback.hex).toBe(baseline.hex)
  })

  it('builds and memoizes dense 104x104 staggered brick SVG data-URI tiles', () => {
    const owl = CHAT_VISUAL_IDENTITY_MOTIFS.find(motif => motif.id === 'owl')!
    const url1 = buildChatIdentityTileUrl(owl, '#14b8a6')
    const url2 = buildChatIdentityTileUrl(owl, '#14b8a6')

    expect(url1).toBe(url2)
    expect(url1.startsWith('url("data:image/svg+xml,')).toBe(true)

    const decoded = decodeURIComponent(url1.slice('url("data:image/svg+xml,'.length, -2))

    expect(decoded).toContain('width="104" height="104" viewBox="0 0 104 104"')
    expect(decoded).toContain('stroke="#14b8a6" stroke-width="2.1"')
    expect(decoded).toContain('translate(26 26) rotate(-11) scale(0.56)')
    expect(decoded).toContain('translate(78 26) rotate(13) scale(0.50)')
    expect(decoded).toContain('translate(52 78) rotate(10) scale(0.56)')
    expect(decoded).toContain('translate(0 78) rotate(-13) scale(0.50)')
    expect(decoded).toContain('translate(104 78) rotate(-13) scale(0.50)')
    expect(decoded).not.toContain('currentColor')
  })

  it('returns null when strength is off or sessionId is empty, and matches calibrated presets for subtle/bold/vivid', () => {
    expect(resolveChatVisualIdentity({ mode: 'dark', sessionId: 'sess_1', strength: 'off' })).toBeNull()
    expect(resolveChatVisualIdentity({ mode: 'dark', sessionId: '   ', strength: 'bold' })).toBeNull()

    for (const strength of ['subtle', 'bold', 'vivid'] as const) {
      for (const mode of ['dark', 'light'] as const) {
        const resolved = resolveChatVisualIdentity({ mode, sessionId: 'sess_preset_check', strength })!
        const expected = CHAT_VISUAL_IDENTITY_PRESETS[strength][mode]

        expect(resolved.preset).toEqual(expected)
        expect(resolved.cssVars['--cvi-tile-opacity']).toBe(String(expected.tileOpacity))
        expect(resolved.cssVars['--cvi-wash']).toBe(String(expected.wash))
        expect(resolved.cssVars['--cvi-header-tint']).toBe(String(expected.headerTint))
        expect(resolved.cssVars['--cvi-bubble-fill']).toBe(String(expected.bubbleFill))
        expect(resolved.cssVars['--cvi-bubble-border']).toBe(String(expected.bubbleBorder))
        expect(resolved.cssVars['--cvi-composer-ring']).toBe(String(expected.composerRing))
        expect(resolved.cssVars['--cvi-stripe-opacity']).toBe(String(expected.stripeOpacity))
        expect(resolved.cssVars['--cvi-frame-pct']).toBe(`${Number((expected.stripeOpacity * 0.78 * 100).toFixed(2))}%`)
        expect(resolved.cssVars['--cvi-frame-width']).toBe(strength === 'subtle' ? '1px' : '1.5px')
        expect(resolved.cssVars['--cvi-hex']).toBe(resolved.hex)
        expect(resolved.cssVars['--cvi-rgb']).toBe(resolved.rgb)
      }
    }
  })

  it('computes WCAG-safe contrast ink for bright vs deep jewel tones', () => {
    expect(getContrastInk('#eab308')).toBe('#080814')
    expect(getContrastInk('#2dd4bf')).toBe('#080814')
    expect(getContrastInk('#4338ca')).toBe('#ffffff')
    expect(getContrastInk('#9f1239')).toBe('#ffffff')
  })

  it('keeps canonical project sessions on the pure adapted project hue and applies deterministic in-family shade shifts to siblings', () => {
    const projectHex = '#3b82f6'

    const toHsl = (hex: string) => {
      const { b, g, r } = parseCssColorToRgb(hex)!
      const rn = r / 255
      const gn = g / 255
      const bn = b / 255
      const max = Math.max(rn, gn, bn)
      const min = Math.min(rn, gn, bn)
      const d = max - min
      const l = (max + min) / 2

      if (d === 0) {
        return { h: 0, l: l * 100, s: 0 }
      }

      const s = d / (1 - Math.abs(2 * l - 1))
      let h = max === rn ? ((gn - bn) / d) % 6 : max === gn ? (bn - rn) / d + 2 : (rn - gn) / d + 4
      h *= 60

      if (h < 0) {
        h += 360
      }

      return { h, l: l * 100, s: s * 100 }
    }

    const circularHueDiff = (a: number, b: number) => {
      const diff = Math.abs(a - b) % 360

      return diff > 180 ? 360 - diff : diff
    }

    expect(CHAT_VISUAL_IDENTITY_PROJECT_SHADES.length).toBeGreaterThanOrEqual(6)

    for (const mode of ['dark', 'light'] as const) {
      const canonical = resolveChatVisualIdentity({
        isCanonicalProjectSession: true,
        mode,
        projectColor: projectHex,
        sessionId: 'sess_owner_anchor',
        strength: 'bold'
      })!
      const canonicalHsl = toHsl(canonical.hex)

      expect(canonical.colorSource).toBe('project')
      expect(canonical.shaded).toBe(false)

      const siblingHexes = new Set<string>()

      for (let i = 0; i < 12; i += 1) {
        const sibling = resolveChatVisualIdentity({
          isCanonicalProjectSession: false,
          mode,
          projectColor: projectHex,
          sessionId: `sess_worker_${i}`,
          strength: 'bold'
        })!
        const siblingHsl = toHsl(sibling.hex)

        expect(sibling.colorSource).toBe('project')
        expect(sibling.shaded).toBe(true)
        expect(sibling.hex).not.toBe(canonical.hex)
        // Stays clearly within the project's hue family and safe dark/light legibility bands.
        expect(circularHueDiff(siblingHsl.h, canonicalHsl.h)).toBeLessThanOrEqual(29)

        if (mode === 'dark') {
          expect(siblingHsl.l).toBeGreaterThanOrEqual(49)
          expect(siblingHsl.l).toBeLessThanOrEqual(67)
          expect(siblingHsl.s).toBeGreaterThanOrEqual(57)
        } else {
          expect(siblingHsl.l).toBeGreaterThanOrEqual(29)
          expect(siblingHsl.l).toBeLessThanOrEqual(45)
          expect(siblingHsl.s).toBeGreaterThanOrEqual(57)
        }

        siblingHexes.add(sibling.hex)
      }

      expect(siblingHexes.size).toBeGreaterThanOrEqual(4)
    }

    // Lineage rotation preserves the exact shade shift.
    const rootSibling = resolveChatVisualIdentity({
      mode: 'dark',
      projectColor: projectHex,
      session: { id: 'sess_root_worker' } as SessionInfo,
      sessionId: 'sess_root_worker',
      strength: 'bold'
    })!
    const rotatedSibling = resolveChatVisualIdentity({
      mode: 'dark',
      projectColor: projectHex,
      session: { _lineage_root_id: 'sess_root_worker', id: 'sess_tip_worker' } as SessionInfo,
      sessionId: 'sess_tip_worker',
      strength: 'bold'
    })!

    expect(rotatedSibling.hex).toBe(rootSibling.hex)
    expect(rotatedSibling.shaded).toBe(true)

    // Loose/uncolored sessions ignore isCanonicalProjectSession and stay on the 16-color hash.
    const looseA = resolveChatVisualIdentity({
      isCanonicalProjectSession: true,
      mode: 'dark',
      projectColor: null,
      sessionId: 'sess_loose_1',
      strength: 'bold'
    })!
    const looseB = resolveChatVisualIdentity({
      isCanonicalProjectSession: false,
      mode: 'dark',
      projectColor: null,
      sessionId: 'sess_loose_1',
      strength: 'bold'
    })!

    expect(looseA.colorSource).toBe('hash')
    expect(looseA.shaded).toBe(false)
    expect(looseA.hex).toBe(looseB.hex)
  })

  it('handles near-neutral grayscale project colors cleanly without introducing unwanted chroma', () => {
    const shifted = resolveChatVisualIdentity({
      mode: 'dark',
      projectColor: '#808080',
      sessionId: 'sess_grey_sibling',
      strength: 'bold'
    })!
    const rgb = parseCssColorToRgb(shifted.hex)!

    expect(shifted.colorSource).toBe('project')
    expect(shifted.shaded).toBe(true)
    expect(Math.max(rgb.r, rgb.g, rgb.b) - Math.min(rgb.r, rgb.g, rgb.b)).toBeLessThanOrEqual(2)
  })

  it('resolves lightweight sidebar row visual identity with 1-to-1 hex parity, exact subtle-calibrated Option C ladder, and zero tile overhead', () => {
    expect(resolveSessionRowVisualIdentity({ mode: 'dark', sessionId: 'sess_1', strength: 'off' })).toBeNull()
    expect(resolveSessionRowVisualIdentity({ mode: 'dark', sessionId: '   ', strength: 'bold' })).toBeNull()

    const cases = [
      { isCanonicalProjectSession: true, projectColor: '#3b82f6', sessionId: 'sess_proj_owner' },
      { isCanonicalProjectSession: false, projectColor: '#3b82f6', sessionId: 'sess_proj_worker_a' },
      { isCanonicalProjectSession: false, projectColor: '#f97316', sessionId: 'sess_proj_worker_b' },
      { isCanonicalProjectSession: false, projectColor: null, sessionId: 'sess_loose_chat' }
    ] as const

    for (const strength of ['subtle', 'bold', 'vivid'] as const) {
      for (const mode of ['dark', 'light'] as const) {
        const expectedPreset = CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS[strength][mode]

        for (const testCase of cases) {
          const row = resolveSessionRowVisualIdentity({ ...testCase, mode, strength })!
          const chat = resolveChatVisualIdentity({ ...testCase, mode, strength })!

          // Exact 1-to-1 hex & RGB parity between sidebar row and open chat.
          expect(row.hex).toBe(chat.hex)
          expect(row.rgb).toBe(chat.rgb)
          expect(row.colorSource).toBe(chat.colorSource)
          expect(row.shaded).toBe(chat.shaded)

          // Lightweight payload: no wallpaper tile or motif payload built.
          expect('tileUrl' in row).toBe(false)
          expect('motif' in row).toBe(false)

          // Exact Option C CSS custom property calibration.
          expect(row.preset).toEqual(expectedPreset)
          expect(row.cssVars['--cvi-row-hex']).toBe(row.hex)
          expect(row.cssVars['--cvi-row-fill-pct']).toBe(`${Number((expectedPreset.fill * 100).toFixed(2))}%`)
          expect(row.cssVars['--cvi-row-border-pct']).toBe(`${Number((expectedPreset.border * 100).toFixed(2))}%`)
          expect(row.cssVars['--cvi-row-hover-fill-pct']).toBe(
            `${Number((expectedPreset.hoverFill * 100).toFixed(2))}%`
          )
          expect(row.cssVars['--cvi-row-hover-border-pct']).toBe(
            `${Number((expectedPreset.hoverBorder * 100).toFixed(2))}%`
          )
          expect(row.cssVars['--cvi-row-active-fill-pct']).toBe(
            `${Number((expectedPreset.activeFill * 100).toFixed(2))}%`
          )
          expect(row.cssVars['--cvi-row-active-border-pct']).toBe(
            `${Number((expectedPreset.activeBorder * 100).toFixed(2))}%`
          )
        }
      }
    }

    // Verify approved Option C calibration values explicitly (default bold = preview Subtle).
    expect(CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS.bold.dark).toEqual({
      activeBorder: 0.68,
      activeFill: 0.16,
      border: 0.26,
      fill: 0.06,
      hoverBorder: 0.44,
      hoverFill: 0.11
    })
    expect(CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS.bold.light).toEqual({
      activeBorder: 0.62,
      activeFill: 0.12,
      border: 0.24,
      fill: 0.05,
      hoverBorder: 0.4,
      hoverFill: 0.09
    })
  })

  it('derives multi-chat tab CSS custom properties matching the resolved chat hex and strength ladder', () => {
    for (const strength of ['subtle', 'bold', 'vivid'] as const) {
      for (const mode of ['dark', 'light'] as const) {
        const expectedPreset = CHAT_VISUAL_IDENTITY_TAB_PRESETS[strength][mode]
        const chat = resolveChatVisualIdentity({
          isCanonicalProjectSession: true,
          mode,
          projectColor: '#14b8a6',
          sessionId: 'sess_tab_identity',
          strength
        })!
        const tabVars = chatTabIdentityCssVars(chat)

        expect(tabVars['--cvi-tab-hex']).toBe(chat.hex)
        expect(tabVars['--cvi-tab-fill-pct']).toBe(`${Number((expectedPreset.fill * 100).toFixed(2))}%`)
        expect(tabVars['--cvi-tab-border-pct']).toBe(`${Number((expectedPreset.border * 100).toFixed(2))}%`)
        expect(tabVars['--cvi-tab-hover-fill-pct']).toBe(`${Number((expectedPreset.hoverFill * 100).toFixed(2))}%`)
        expect(tabVars['--cvi-tab-hover-border-pct']).toBe(`${Number((expectedPreset.hoverBorder * 100).toFixed(2))}%`)
        expect(tabVars['--cvi-tab-active-fill-pct']).toBe(`${Number((expectedPreset.activeFill * 100).toFixed(2))}%`)
        expect(tabVars['--cvi-tab-active-border-pct']).toBe(
          `${Number((expectedPreset.activeBorder * 100).toFixed(2))}%`
        )
      }
    }
  })
})

import { sessionPinId } from '@/store/session'
import type { SessionInfo } from '@/types/hermes'

export type ChatVisualIdentityStrength = 'off' | 'subtle' | 'bold' | 'vivid'
export type ActiveChatVisualIdentityStrength = Exclude<ChatVisualIdentityStrength, 'off'>
export type ChatVisualIdentityMode = 'dark' | 'light'

export const CHAT_VISUAL_IDENTITY_STRENGTHS = ['off', 'subtle', 'bold', 'vivid'] as const
export const DEFAULT_CHAT_VISUAL_IDENTITY_STRENGTH: ChatVisualIdentityStrength = 'bold'

export function isChatVisualIdentityStrength(value: unknown): value is ChatVisualIdentityStrength {
  return value === 'off' || value === 'subtle' || value === 'bold' || value === 'vivid'
}

export interface ChatVisualIdentityColor {
  readonly id: string
  readonly name: string
  readonly dark: string
  readonly light: string
}

/** 16 paired jewel-tone fallback colors (luminous dark + refined light). */
export const CHAT_VISUAL_IDENTITY_COLORS: readonly ChatVisualIdentityColor[] = [
  { id: 'peacock-teal', name: 'Peacock Teal', dark: '#14b8a6', light: '#0d7a72' },
  { id: 'sapphire', name: 'Sapphire', dark: '#3b82f6', light: '#1d4ed8' },
  { id: 'cobalt-indigo', name: 'Cobalt Indigo', dark: '#6366f1', light: '#4338ca' },
  { id: 'royal-amethyst', name: 'Royal Amethyst', dark: '#8b5cf6', light: '#6d28d9' },
  { id: 'orchid-plum', name: 'Orchid Plum', dark: '#c026d3', light: '#86198f' },
  { id: 'magenta-rose', name: 'Magenta Rose', dark: '#ec4899', light: '#be185d' },
  { id: 'ruby-crimson', name: 'Ruby Crimson', dark: '#f43f5e', light: '#be123c' },
  { id: 'coral-vermilion', name: 'Coral Vermilion', dark: '#f97316', light: '#c2410c' },
  { id: 'amber-topaz', name: 'Amber Topaz', dark: '#f59e0b', light: '#b45309' },
  { id: 'citrine-gold', name: 'Citrine Gold', dark: '#eab308', light: '#854d0e' },
  { id: 'peridot-leaf', name: 'Peridot Leaf', dark: '#84cc16', light: '#4d7c0f' },
  { id: 'emerald-jade', name: 'Emerald Jade', dark: '#10b981', light: '#047857' },
  { id: 'seafoam-mint', name: 'Seafoam Mint', dark: '#2dd4bf', light: '#0f766e' },
  { id: 'cerulean-sky', name: 'Cerulean Sky', dark: '#0ea5e9', light: '#0369a1' },
  { id: 'periwinkle-slate', name: 'Periwinkle Slate', dark: '#818cf8', light: '#4f46e5' },
  { id: 'garnet-wine', name: 'Garnet Wine', dark: '#e11d48', light: '#9f1239' }
] as const

export type ChatVisualIdentityMotifShape =
  | { readonly kind: 'path'; readonly d: string }
  | { readonly kind: 'circle'; readonly cx: number; readonly cy: number; readonly r: number; readonly filled?: boolean }

export interface ChatVisualIdentityMotif {
  readonly id: string
  readonly name: string
  readonly shapes: readonly ChatVisualIdentityMotifShape[]
}

const p = (d: string): ChatVisualIdentityMotifShape => ({ kind: 'path', d })
const c = (cx: number, cy: number, r: number, filled?: boolean): ChatVisualIdentityMotifShape =>
  filled ? { kind: 'circle', cx, cy, r, filled: true } : { kind: 'circle', cx, cy, r }

/** 20 crisp minimalist inline SVG motifs on viewBox="0 0 48 48". */
export const CHAT_VISUAL_IDENTITY_MOTIFS: readonly ChatVisualIdentityMotif[] = [
  {
    id: 'rabbit',
    name: 'Rabbit',
    shapes: [
      p('M22 18 C20 11 21 6 24 6 C26.5 6 27 11 26 17'),
      p('M19 18.5 C16.2 12.5 16.5 7.8 19.3 7.8 C20.8 7.8 21.8 10.2 22 13.5'),
      p(
        'M26 17 C31 17 34.2 19.8 34.2 23.4 C34.2 26 31.8 27.6 28.6 27.6 C27.2 29.8 27.4 32.8 29 34.8 C30.6 34.6 32.6 34.8 33.4 36.2 C34.2 37.6 33.2 39 31.2 39 L19.8 39 C15.4 39 12.6 36.6 12.5 32.6 C12.4 26.8 15.6 20.8 21 19'
      ),
      p('M12.5 32.5 C9.4 32.4 8.2 35.4 10.2 37.4 C11.4 38.4 13.2 38 14 36.8'),
      p('M18.2 39 C17.8 34.5 20.6 32.2 23.8 33.6'),
      c(29.4, 21.6, 1, true)
    ]
  },
  {
    id: 'antelope',
    name: 'Antelope',
    shapes: [
      p('M23.5 18 C21.5 11.2 16.5 7 10 8.2 C13.2 10 16.5 13 18.8 18.2'),
      p('M27 17.5 C25.5 11.5 22 7.2 16.2 6.8'),
      p('M21.2 20.6 L16.2 19.6 L19.8 23.6'),
      p(
        'M24 18 C27.8 18 30.2 19.6 35.8 23.6 C37 24.5 36.6 26.6 35 27.1 L29.6 28.2 C27.4 28.8 26 30.8 25.5 34.4 L25 40.5'
      ),
      p('M19.2 24.2 C17.6 29.2 16.2 35 15.8 40.5'),
      p('M13 40.5 L28 40.5'),
      c(28.6, 22.4, 1, true)
    ]
  },
  {
    id: 'spaceship',
    name: 'Spaceship',
    shapes: [
      p('M24 6 C29.5 12 31.4 20 30.5 31 L17.5 31 C16.6 20 18.5 12 24 6 Z'),
      p('M19.2 15.2 Q24 17.4 28.8 15.2'),
      c(24, 22, 3.1),
      p('M17.5 24.8 L11.5 32.4 L12.6 35.4 L17.8 31.2'),
      p('M30.5 24.8 L36.5 32.4 L35.4 35.4 L30.2 31.2'),
      p('M20.5 31 L19.6 34.5 L28.4 34.5 L27.5 31'),
      p('M21.4 37.5 Q24 42.4 26.6 37.5')
    ]
  },
  {
    id: 'compass',
    name: 'Compass',
    shapes: [
      c(24, 24, 17),
      p('M24 7 L24 10.6 M24 37.4 L24 41 M7 24 L10.6 24 M37.4 24 L41 24'),
      p('M32 16 L26.4 26.4 L16 32 L21.6 21.6 Z'),
      p('M21.6 21.6 L26.4 26.4'),
      c(24, 24, 1.4)
    ]
  },
  {
    id: 'owl',
    name: 'Owl',
    shapes: [
      p(
        'M15 10.5 L19.6 14.2 Q24 12.8 28.4 14.2 L33 10.5 L32.6 17.8 C35 21 36 26 34.5 32 C33 37 29 40 24 40 C19 40 15 37 13.5 32 C12 26 13 21 15.4 17.8 Z'
      ),
      c(19.5, 20.6, 3.2),
      c(28.5, 20.6, 3.2),
      c(19.5, 20.6, 0.9, true),
      c(28.5, 20.6, 0.9, true),
      p('M24 22.8 L22.3 25.2 L24 27.3 L25.7 25.2 Z'),
      p('M14.2 26.2 C18 28.2 19.4 33 18.6 38 M33.8 26.2 C30 28.2 28.6 33 29.4 38'),
      p('M21.5 31.8 L24 33.4 L26.5 31.8')
    ]
  },
  {
    id: 'whale',
    name: 'Whale',
    shapes: [
      p(
        'M12.5 27.5 C15 21 20.4 17 28.2 17 C35.2 17 40 21 40 27.5 C40 31.5 36.6 33.5 31.6 33.5 L20.2 33.5 C15.8 33.5 13.4 31 12.5 27.5 Z'
      ),
      p('M12.5 27.2 C9.8 25.4 6.6 23.8 6.2 20.2 C9.2 20.4 11.8 22.2 13.2 24.8'),
      p('M12.5 27.6 C9.8 28.8 7 30.2 6.6 33.4 C9.4 33 11.8 31.4 13.4 29.4'),
      p('M32 29.6 Q36.2 29.6 39.6 28.4'),
      p('M23.5 33.5 Q25.5 30 29.5 29.6'),
      p('M29.4 14 C29.4 10.8 27.4 9.2 25.4 9.8 M29.4 14 C29.4 10.8 31.4 9.2 33.4 9.8'),
      p('M8 38.5 Q16 36.5 24 38.5 T40 38.5'),
      c(34.5, 24.4, 1, true)
    ]
  },
  {
    id: 'mountain',
    name: 'Mountain',
    shapes: [
      p('M6.5 36.5 L20.5 12.5 L31.2 31.2'),
      p('M25.6 23.2 L32.2 16.5 L41.5 36.5'),
      p('M15.6 21 L18.6 23.2 L21.2 20.2 L24.6 22.6'),
      p('M29.4 20.8 L32.2 22.6 L35 20.2'),
      p('M5 36.5 L43 36.5')
    ]
  },
  {
    id: 'lantern',
    name: 'Lantern',
    shapes: [
      p('M20 11 A4 4 0 0 1 28 11'),
      p('M17.5 13.2 L30.5 13.2 L33 16.5 L15 16.5 Z'),
      p('M16.2 16.5 L18.2 35.5 L29.8 35.5 L31.8 16.5'),
      p('M24 21.5 C26.6 24.6 26.8 28.2 24 30 C21.2 28.2 21.4 24.6 24 21.5 Z'),
      p('M15.5 35.5 L32.5 35.5 L30.8 39 L17.2 39 Z')
    ]
  },
  {
    id: 'cactus',
    name: 'Cactus',
    shapes: [
      p('M21 39 L21 12 A3 3 0 0 1 27 12 L27 39'),
      p('M21 24 L15.5 24 A2.5 2.5 0 0 1 13 21.5 L13 16.8 A2.2 2.2 0 0 1 17.4 16.8 L17.4 20 L21 20'),
      p('M27 28 L32.5 28 A2.5 2.5 0 0 0 35 25.5 L35 21.5 A2.2 2.2 0 0 0 30.6 21.5 L30.6 24 L27 24'),
      p('M24 14 L24 35.5'),
      p('M11.5 39 L36.5 39')
    ]
  },
  {
    id: 'octopus',
    name: 'Octopus',
    shapes: [
      p('M17.5 26.5 C15.6 24.6 15 22 15 19.4 C15 13 19 9 24 9 C29 9 33 13 33 19.4 C33 22 32.4 24.6 30.5 26.5'),
      p('M18 26.5 C14.5 28.5 10 29 9 33 C8.4 35.4 10.4 37.2 12.6 36.2 C13.8 35.5 13.8 33.8 12.6 33.2'),
      p('M21 27.5 C20 32.4 16.6 35 16.6 38.2 C16.6 40 18.8 40.4 20 39'),
      p('M24 28 L24 39.8'),
      p('M27 27.5 C28 32.4 31.4 35 31.4 38.2 C31.4 40 29.2 40.4 28 39'),
      p('M30 26.5 C33.5 28.5 38 29 39 33 C39.6 35.4 37.6 37.2 35.4 36.2 C34.2 35.5 34.2 33.8 35.4 33.2'),
      c(20.5, 19.5, 1.2, true),
      c(27.5, 19.5, 1.2, true)
    ]
  },
  {
    id: 'fox',
    name: 'Fox',
    shapes: [
      p('M11 21 L12 9.5 L20.4 16.5 L27.6 16.5 L36 9.5 L37 21 L24 38.5 Z'),
      p('M14.2 14.5 L14.6 18.5 M33.8 14.5 L33.4 18.5'),
      p('M11 21 L20.4 27.5 L24 38.5 M37 21 L27.6 27.5 L24 38.5'),
      p('M17.5 23 L20.5 24.2 M30.5 23 L27.5 24.2'),
      c(24, 36.2, 1.4, true)
    ]
  },
  {
    id: 'sailboat',
    name: 'Sailboat',
    shapes: [
      p('M24 8 L24 32.5'),
      p('M24 10 L37.2 29.5 L24 29.5 Z'),
      p('M21.4 14.2 L12 29.5 L21.4 29.5 Z'),
      p('M9 32.5 L39 32.5 L35.5 37.5 L12.5 37.5 Z'),
      p('M7 40.5 Q15.5 38.5 24 40.5 T41 40.5')
    ]
  },
  {
    id: 'telescope',
    name: 'Telescope',
    shapes: [
      p('M11 23 L34.5 12.5 L37.6 19.2 L13.5 28.2 Z'),
      p('M34.5 12.5 L36.8 11.4 L40 18.4 L37.6 19.2'),
      p('M11 23 L8.4 24.2 L10.4 28.6 L13.5 28.2'),
      c(23.5, 24.6, 2.2),
      p('M22.4 26.6 L15.5 40 M23.5 26.8 L23.5 40 M24.7 26.6 L32 40')
    ]
  },
  {
    id: 'acorn',
    name: 'Acorn',
    shapes: [
      p('M24 11.5 C24 9 25.6 7.5 27.6 7.5'),
      p('M12.5 21 C12.5 14.5 17.5 11.5 24 11.5 C30.5 11.5 35.5 14.5 35.5 21 Z'),
      p('M14.8 17.8 L33.2 17.8 M19 14.2 L17.6 17.8 M24 13.4 L24 17.8 M29 14.2 L30.4 17.8'),
      p('M15 21 C15 30.5 19 36.5 24 39.5 C29 36.5 33 30.5 33 21'),
      p('M24 39.5 L24 41.2')
    ]
  },
  {
    id: 'crane',
    name: 'Crane',
    shapes: [
      p('M17 29 L26 24 L32 29 L24 33 Z'),
      p('M21 26.5 L28 9.5 L33 24.5'),
      p('M21 26.5 L18 14 L24.5 20.5'),
      p('M32 29 L38 17.5 L42 19.5 L38.2 21.2'),
      p('M17 29 L8.5 18 L14 29.5 L24 33')
    ]
  },
  {
    id: 'lighthouse',
    name: 'Lighthouse',
    shapes: [
      p('M19.5 38 L21.4 20 L26.6 20 L28.5 38'),
      p('M20.8 25.5 L27.2 25.5 M20.2 31.5 L27.8 31.5'),
      p('M18.2 20 L29.8 20'),
      p('M20.5 20 L20.5 14.5 L27.5 14.5 L27.5 20'),
      p('M19.5 14.5 L24 9.2 L28.5 14.5'),
      p('M16.2 16.5 L9.5 14.4 M16.2 18.6 L10.5 19.6 M31.8 16.5 L38.5 14.4 M31.8 18.6 L37.5 19.6'),
      p('M12 38 L36 38')
    ]
  },
  {
    id: 'mushroom',
    name: 'Mushroom',
    shapes: [
      p(
        'M10 25 C10 15.5 16 10.5 24 10.5 C32 10.5 38 15.5 38 25 C38 26.5 36.8 27.5 35 27.5 L13 27.5 C11.2 27.5 10 26.5 10 25 Z'
      ),
      c(17.2, 20, 2.2),
      c(26.4, 15, 1.7),
      c(32.4, 21.6, 1.2),
      p('M19.5 27.5 L18.5 37.5 C18.5 39 20.6 40 24 40 C27.4 40 29.5 39 29.5 37.5 L28.5 27.5'),
      p('M15 27.5 L16 25 M33 27.5 L32 25')
    ]
  },
  {
    id: 'key',
    name: 'Key',
    shapes: [
      c(16.5, 16.5, 7.5),
      c(16.5, 16.5, 3),
      p('M22 22 L38.8 38.8'),
      p('M32.4 32.4 L28.8 36 M36.4 36.4 L33.4 39.4')
    ]
  },
  {
    id: 'feather',
    name: 'Feather',
    shapes: [
      p('M10 39 C17 31.5 25 22.5 36.5 11'),
      p(
        'M15 33.5 C13.5 26 17.6 18 24 13.5 L22.8 17.2 L27 12.2 C30.5 10.5 34 10 37 10.5 C37.8 13.5 37.2 16.8 35.2 20.2 L29.8 24.5 L33.5 23.5 C29.5 30 22.5 34.5 15 33.5 Z'
      )
    ]
  },
  {
    id: 'comet',
    name: 'Comet',
    shapes: [
      p('M32 8.5 L34.2 13.8 L39.5 16 L34.2 18.2 L32 23.5 L29.8 18.2 L24.5 16 L29.8 13.8 Z'),
      p('M24.2 12.6 L12.4 24.4'),
      p('M24.2 23.8 L9.2 38.8'),
      p('M35.4 23.8 L23.6 35.6')
    ]
  }
] as const

export interface ChatVisualIdentityPresetTokens {
  readonly tileOpacity: number
  readonly wash: number
  readonly headerTint: number
  readonly bubbleFill: number
  readonly bubbleBorder: number
  readonly composerRing: number
  readonly stripeOpacity: number
}

export const CHAT_VISUAL_IDENTITY_PRESETS: Record<
  ActiveChatVisualIdentityStrength,
  Record<ChatVisualIdentityMode, ChatVisualIdentityPresetTokens>
> = {
  subtle: {
    dark: {
      tileOpacity: 0.1,
      wash: 0.1,
      headerTint: 0.12,
      bubbleFill: 0.12,
      bubbleBorder: 0.32,
      composerRing: 0.4,
      stripeOpacity: 0.65
    },
    light: {
      tileOpacity: 0.11,
      wash: 0.07,
      headerTint: 0.1,
      bubbleFill: 0.09,
      bubbleBorder: 0.28,
      composerRing: 0.38,
      stripeOpacity: 0.65
    }
  },
  bold: {
    dark: {
      tileOpacity: 0.19,
      wash: 0.19,
      headerTint: 0.22,
      bubbleFill: 0.22,
      bubbleBorder: 0.58,
      composerRing: 0.72,
      stripeOpacity: 0.92
    },
    light: {
      tileOpacity: 0.18,
      wash: 0.14,
      headerTint: 0.17,
      bubbleFill: 0.15,
      bubbleBorder: 0.48,
      composerRing: 0.65,
      stripeOpacity: 0.9
    }
  },
  vivid: {
    dark: {
      tileOpacity: 0.29,
      wash: 0.28,
      headerTint: 0.32,
      bubbleFill: 0.3,
      bubbleBorder: 0.8,
      composerRing: 0.92,
      stripeOpacity: 1
    },
    light: {
      tileOpacity: 0.27,
      wash: 0.21,
      headerTint: 0.24,
      bubbleFill: 0.22,
      bubbleBorder: 0.7,
      composerRing: 0.85,
      stripeOpacity: 1
    }
  }
}

export interface SessionRowVisualIdentityPresetTokens {
  readonly fill: number
  readonly border: number
  readonly hoverFill: number
  readonly hoverBorder: number
  readonly activeFill: number
  readonly activeBorder: number
}

/** Gentle Option C framed-row calibration relative to open-chat strength:
 *  default `bold` renders the subtle framed-row calibration while keeping open chats bold;
 *  `subtle` steps one notch lighter and `vivid` steps up to bold row contrast. */
export const CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS: Record<
  ActiveChatVisualIdentityStrength,
  Record<ChatVisualIdentityMode, SessionRowVisualIdentityPresetTokens>
> = {
  subtle: {
    dark: {
      fill: 0.04,
      border: 0.18,
      hoverFill: 0.08,
      hoverBorder: 0.34,
      activeFill: 0.12,
      activeBorder: 0.52
    },
    light: {
      fill: 0.035,
      border: 0.16,
      hoverFill: 0.07,
      hoverBorder: 0.3,
      activeFill: 0.09,
      activeBorder: 0.48
    }
  },
  bold: {
    dark: {
      fill: 0.06,
      border: 0.26,
      hoverFill: 0.11,
      hoverBorder: 0.44,
      activeFill: 0.16,
      activeBorder: 0.68
    },
    light: {
      fill: 0.05,
      border: 0.24,
      hoverFill: 0.09,
      hoverBorder: 0.4,
      activeFill: 0.12,
      activeBorder: 0.62
    }
  },
  vivid: {
    dark: {
      fill: 0.11,
      border: 0.44,
      hoverFill: 0.17,
      hoverBorder: 0.64,
      activeFill: 0.24,
      activeBorder: 0.92
    },
    light: {
      fill: 0.085,
      border: 0.38,
      hoverFill: 0.13,
      hoverBorder: 0.56,
      activeFill: 0.18,
      activeBorder: 0.86
    }
  }
}

/** Tab-strip visual identity calibration: slightly stronger than sidebar rows so inactive tabs
 *  remain distinct against tinted headers/custom skins while active tabs pop cleanly. */
export const CHAT_VISUAL_IDENTITY_TAB_PRESETS: Record<
  ActiveChatVisualIdentityStrength,
  Record<ChatVisualIdentityMode, SessionRowVisualIdentityPresetTokens>
> = {
  subtle: {
    dark: {
      fill: 0.09,
      border: 0.34,
      hoverFill: 0.15,
      hoverBorder: 0.52,
      activeFill: 0.24,
      activeBorder: 0.72
    },
    light: {
      fill: 0.07,
      border: 0.28,
      hoverFill: 0.13,
      hoverBorder: 0.44,
      activeFill: 0.19,
      activeBorder: 0.64
    }
  },
  bold: {
    dark: {
      fill: 0.15,
      border: 0.48,
      hoverFill: 0.22,
      hoverBorder: 0.66,
      activeFill: 0.32,
      activeBorder: 0.88
    },
    light: {
      fill: 0.12,
      border: 0.4,
      hoverFill: 0.18,
      hoverBorder: 0.58,
      activeFill: 0.26,
      activeBorder: 0.8
    }
  },
  vivid: {
    dark: {
      fill: 0.23,
      border: 0.66,
      hoverFill: 0.3,
      hoverBorder: 0.84,
      activeFill: 0.42,
      activeBorder: 0.96
    },
    light: {
      fill: 0.17,
      border: 0.54,
      hoverFill: 0.24,
      hoverBorder: 0.72,
      activeFill: 0.33,
      activeBorder: 0.9
    }
  }
}

export interface ProjectShadeOffset {
  readonly deltaH: number
  readonly deltaL: number
}

/** Curated non-zero in-family hue/lightness offsets for sibling chats inside a colored project.
 *  Canonical/top-priority project sessions remain on the pure adapted project hue (0, 0). */
export const CHAT_VISUAL_IDENTITY_PROJECT_SHADES: readonly ProjectShadeOffset[] = [
  { deltaH: -18, deltaL: 4 },
  { deltaH: 18, deltaL: 3 },
  { deltaH: -26, deltaL: -2 },
  { deltaH: 26, deltaL: -3 },
  { deltaH: -11, deltaL: -4 },
  { deltaH: 11, deltaL: 5 },
  { deltaH: -22, deltaL: 2 },
  { deltaH: 22, deltaL: 1 }
] as const

/** Deterministic FNV-1a 32-bit hash (unsigned). */
export function fnv1a32(input: string): number {
  let hash = 0x811c9dc5

  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i)
    hash = Math.imul(hash, 0x01000193)
  }

  return hash >>> 0
}

export interface RgbColor {
  readonly r: number
  readonly g: number
  readonly b: number
}

const clampChannel = (value: number): number => Math.max(0, Math.min(255, Math.round(value)))

function rgbToHex({ r, g, b }: RgbColor): string {
  const hex = (v: number) => clampChannel(v).toString(16).padStart(2, '0')

  return `#${hex(r)}${hex(g)}${hex(b)}`
}

function rgbToHsl({ r, g, b }: RgbColor): { h: number; s: number; l: number } {
  const rn = r / 255
  const gn = g / 255
  const bn = b / 255
  const max = Math.max(rn, gn, bn)
  const min = Math.min(rn, gn, bn)
  const delta = max - min
  const l = (max + min) / 2

  if (delta === 0) {
    return { h: 0, s: 0, l: l * 100 }
  }

  const s = delta / (1 - Math.abs(2 * l - 1))
  let h = 0

  if (max === rn) {
    h = ((gn - bn) / delta) % 6
  } else if (max === gn) {
    h = (bn - rn) / delta + 2
  } else {
    h = (rn - gn) / delta + 4
  }

  h *= 60

  if (h < 0) {
    h += 360
  }

  return { h, s: s * 100, l: l * 100 }
}

function hslToRgb(h: number, s: number, l: number): RgbColor {
  const hue = ((h % 360) + 360) % 360
  const sat = Math.max(0, Math.min(100, s)) / 100
  const light = Math.max(0, Math.min(100, l)) / 100
  const cVal = (1 - Math.abs(2 * light - 1)) * sat
  const x = cVal * (1 - Math.abs(((hue / 60) % 2) - 1))
  const m = light - cVal / 2

  let r1 = 0
  let g1 = 0
  let b1 = 0

  if (hue < 60) {
    ;[r1, g1, b1] = [cVal, x, 0]
  } else if (hue < 120) {
    ;[r1, g1, b1] = [x, cVal, 0]
  } else if (hue < 180) {
    ;[r1, g1, b1] = [0, cVal, x]
  } else if (hue < 240) {
    ;[r1, g1, b1] = [0, x, cVal]
  } else if (hue < 300) {
    ;[r1, g1, b1] = [x, 0, cVal]
  } else {
    ;[r1, g1, b1] = [cVal, 0, x]
  }

  return {
    r: clampChannel((r1 + m) * 255),
    g: clampChannel((g1 + m) * 255),
    b: clampChannel((b1 + m) * 255)
  }
}

const HEX_3_RE = /^#([0-9a-f]{3})$/i
const HEX_6_RE = /^#([0-9a-f]{6})(?:[0-9a-f]{2})?$/i
const RGB_FN_RE =
  /^rgba?\(\s*([+-]?\d*\.?\d+%?)\s*[,\s]\s*([+-]?\d*\.?\d+%?)\s*[,\s]\s*([+-]?\d*\.?\d+%?)(?:\s*[,/]\s*[+-]?\d*\.?\d+%?)?\s*\)$/i
const HSL_FN_RE =
  /^hsla?\(\s*([+-]?\d*\.?\d+)(deg|rad|grad|turn)?\s*[,\s]\s*([+-]?\d*\.?\d+)%\s*[,\s]\s*([+-]?\d*\.?\d+)%(?:\s*[,/]\s*[+-]?\d*\.?\d+%?)?\s*\)$/i

function parseRgbChannel(raw: string): number | null {
  const isPercent = raw.endsWith('%')
  const num = Number.parseFloat(isPercent ? raw.slice(0, -1) : raw)

  if (!Number.isFinite(num)) {
    return null
  }

  return clampChannel(isPercent ? (num / 100) * 255 : num)
}

/** Parse `#hex`, `rgb(...)`/`rgba(...)`, or `hsl(...)`/`hsla(...)` CSS colors into RGB. */
export function parseCssColorToRgb(input: string): RgbColor | null {
  const trimmed = input.trim()

  if (!trimmed) {
    return null
  }

  const hex3 = HEX_3_RE.exec(trimmed)

  if (hex3) {
    const [r, g, b] = hex3[1]!

    return {
      r: Number.parseInt(r + r, 16),
      g: Number.parseInt(g + g, 16),
      b: Number.parseInt(b + b, 16)
    }
  }

  const hex6 = HEX_6_RE.exec(trimmed)

  if (hex6) {
    const digits = hex6[1]!

    return {
      r: Number.parseInt(digits.slice(0, 2), 16),
      g: Number.parseInt(digits.slice(2, 4), 16),
      b: Number.parseInt(digits.slice(4, 6), 16)
    }
  }

  const rgbMatch = RGB_FN_RE.exec(trimmed)

  if (rgbMatch) {
    const r = parseRgbChannel(rgbMatch[1]!)
    const g = parseRgbChannel(rgbMatch[2]!)
    const b = parseRgbChannel(rgbMatch[3]!)

    if (r === null || g === null || b === null) {
      return null
    }

    return { r, g, b }
  }

  const hslMatch = HSL_FN_RE.exec(trimmed)

  if (hslMatch) {
    let hue = Number.parseFloat(hslMatch[1]!)
    const unit = hslMatch[2]?.toLowerCase()
    const sat = Number.parseFloat(hslMatch[3]!)
    const light = Number.parseFloat(hslMatch[4]!)

    if (!Number.isFinite(hue) || !Number.isFinite(sat) || !Number.isFinite(light)) {
      return null
    }

    if (unit === 'rad') {
      hue = (hue * 180) / Math.PI
    } else if (unit === 'grad') {
      hue *= 0.9
    } else if (unit === 'turn') {
      hue *= 360
    }

    return hslToRgb(hue, sat, light)
  }

  return null
}

/** Tune an inherited project/session color for crisp dark/light surface legibility. */
function adaptColorForMode(rgb: RgbColor, mode: ChatVisualIdentityMode): RgbColor {
  const { h, s, l } = rgbToHsl(rgb)

  if (mode === 'light') {
    if (l > 44) {
      return hslToRgb(h, Math.min(88, Math.max(s, 58)), Math.max(30, Math.min(42, l - 16)))
    }

    return rgb
  }

  if (l < 44) {
    return hslToRgb(h, Math.min(88, Math.max(s, 58)), Math.max(52, Math.min(64, l + 16)))
  }

  return rgb
}

/** Apply a deterministic in-family HSL shade shift for sibling chats inside a colored project. */
function applyProjectShade(rgb: RgbColor, mode: ChatVisualIdentityMode, durableId: string): RgbColor {
  const adapted = adaptColorForMode(rgb, mode)
  const { h, s, l } = rgbToHsl(adapted)
  const offset =
    CHAT_VISUAL_IDENTITY_PROJECT_SHADES[fnv1a32(`${durableId}:shade`) % CHAT_VISUAL_IDENTITY_PROJECT_SHADES.length]!

  if (s < 8) {
    const shiftedL =
      mode === 'light' ? Math.max(26, Math.min(44, l + offset.deltaL)) : Math.max(48, Math.min(68, l + offset.deltaL))

    return hslToRgb(h, s, shiftedL)
  }

  const targetS = mode === 'light' ? Math.max(58, Math.min(90, s)) : Math.max(58, Math.min(92, s))
  const targetL =
    mode === 'light' ? Math.max(30, Math.min(44, l + offset.deltaL)) : Math.max(50, Math.min(66, l + offset.deltaL))

  return hslToRgb(h + offset.deltaH, targetS, targetL)
}

/** Compute WCAG-safe foreground ink (`#080814` vs `#ffffff`) for a filled jewel-tone CTA. */
export function getContrastInk(hex: string): '#080814' | '#ffffff' {
  const rgb = parseCssColorToRgb(hex)

  if (!rgb) {
    return '#ffffff'
  }

  const lin = [rgb.r, rgb.g, rgb.b].map(value => {
    const channel = value / 255

    return channel <= 0.03928 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4
  })
  const luminance = 0.2126 * lin[0]! + 0.7152 * lin[1]! + 0.0722 * lin[2]!
  const contrastWhite = 1.05 / (luminance + 0.05)
  const contrastDark = (luminance + 0.05) / 0.0518

  return contrastDark > contrastWhite ? '#080814' : '#ffffff'
}

export function serializeMotifShapes(motif: ChatVisualIdentityMotif, fillColor: string): string {
  return motif.shapes
    .map(shape => {
      if (shape.kind === 'path') {
        return `<path d="${shape.d}"/>`
      }

      return shape.filled
        ? `<circle cx="${shape.cx}" cy="${shape.cy}" r="${shape.r}" fill="${fillColor}" stroke="none"/>`
        : `<circle cx="${shape.cx}" cy="${shape.cy}" r="${shape.r}"/>`
    })
    .join('')
}

const TILE_CACHE_MAX = 512
const tileUrlCache = new Map<string, string>()

/** Build a memoized dense 104×104 staggered-brick seamless repeating SVG wallpaper data URL. */
export function buildChatIdentityTileUrl(motif: ChatVisualIdentityMotif, hex: string): string {
  const key = `${motif.id}:${hex}`
  const cached = tileUrlCache.get(key)

  if (cached) {
    return cached
  }

  const body = serializeMotifShapes(motif, hex)
  const group = `<g fill="none" stroke="${hex}" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round">${body}</g>`
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg" width="104" height="104" viewBox="0 0 104 104">' +
    `<g transform="translate(26 26) rotate(-11) scale(0.56) translate(-24 -24)">${group}</g>` +
    `<g transform="translate(78 26) rotate(13) scale(0.50) translate(-24 -24)">${group}</g>` +
    `<g transform="translate(52 78) rotate(10) scale(0.56) translate(-24 -24)">${group}</g>` +
    `<g transform="translate(0 78) rotate(-13) scale(0.50) translate(-24 -24)">${group}</g>` +
    `<g transform="translate(104 78) rotate(-13) scale(0.50) translate(-24 -24)">${group}</g>` +
    '</svg>'
  const dataUrl = `url("data:image/svg+xml,${encodeURIComponent(svg)}")`

  if (tileUrlCache.size >= TILE_CACHE_MAX) {
    const oldest = tileUrlCache.keys().next().value

    if (oldest !== undefined) {
      tileUrlCache.delete(oldest)
    }
  }

  tileUrlCache.set(key, dataUrl)

  return dataUrl
}

/** Clear tile cache (useful in tests). */
export function clearChatIdentityTileCache(): void {
  tileUrlCache.clear()
}

export interface ResolveChatVisualIdentityOptions {
  readonly sessionId: string
  readonly session?: null | SessionInfo
  readonly projectColor?: null | string
  /** Keep the canonical/top-priority project session (or explicit override) on the pure project hue. */
  readonly isCanonicalProjectSession?: boolean
  readonly mode: ChatVisualIdentityMode
  readonly strength: ChatVisualIdentityStrength
}

export interface ResolvedSessionRowVisualIdentity {
  readonly durableId: string
  readonly strength: ActiveChatVisualIdentityStrength
  readonly mode: ChatVisualIdentityMode
  readonly colorSource: 'project' | 'hash'
  readonly colorIndex: number
  readonly colorName: string
  readonly hex: string
  readonly rgb: string
  readonly shaded: boolean
  readonly preset: SessionRowVisualIdentityPresetTokens
  readonly cssVars: Readonly<Record<string, string>>
}

export interface ResolvedChatVisualIdentity {
  readonly durableId: string
  readonly strength: ActiveChatVisualIdentityStrength
  readonly mode: ChatVisualIdentityMode
  readonly colorSource: 'project' | 'hash'
  readonly colorIndex: number
  readonly colorName: string
  readonly hex: string
  readonly rgb: string
  readonly shaded: boolean
  readonly sendInk: '#080814' | '#ffffff'
  readonly motifIndex: number
  readonly motif: ChatVisualIdentityMotif
  readonly tileUrl: string
  readonly preset: ChatVisualIdentityPresetTokens
  readonly cssVars: Readonly<Record<string, string>>
}

const pct = (value: number): string => `${Number((value * 100).toFixed(2))}%`

/** Derive CSS custom properties for Portal sidebar framed session rows. */
export function sessionRowVisualIdentityCssVars(
  hex: string,
  preset: SessionRowVisualIdentityPresetTokens
): Readonly<Record<string, string>> {
  return {
    '--cvi-row-hex': hex,
    '--cvi-row-fill-pct': pct(preset.fill),
    '--cvi-row-border-pct': pct(preset.border),
    '--cvi-row-hover-fill-pct': pct(preset.hoverFill),
    '--cvi-row-hover-border-pct': pct(preset.hoverBorder),
    '--cvi-row-active-fill-pct': pct(preset.activeFill),
    '--cvi-row-active-border-pct': pct(preset.activeBorder)
  }
}

/** Derive CSS custom properties for multi-chat tabs, overflow rows, and compact tab pickers. */
export function chatTabVisualIdentityCssVars(
  hex: string,
  preset: SessionRowVisualIdentityPresetTokens
): Readonly<Record<string, string>> {
  return {
    '--cvi-tab-hex': hex,
    '--cvi-tab-fill-pct': pct(preset.fill),
    '--cvi-tab-border-pct': pct(preset.border),
    '--cvi-tab-hover-fill-pct': pct(preset.hoverFill),
    '--cvi-tab-hover-border-pct': pct(preset.hoverBorder),
    '--cvi-tab-active-fill-pct': pct(preset.activeFill),
    '--cvi-tab-active-border-pct': pct(preset.activeBorder)
  }
}

/** Derive `--cvi-tab-*` CSS custom properties straight from a resolved chat visual identity. */
export function chatTabIdentityCssVars(identity: ResolvedChatVisualIdentity): Readonly<Record<string, string>> {
  return chatTabVisualIdentityCssVars(identity.hex, CHAT_VISUAL_IDENTITY_TAB_PRESETS[identity.strength][identity.mode])
}

interface ResolvedSessionColorCore {
  readonly colorIndex: number
  readonly colorName: string
  readonly colorSource: 'project' | 'hash'
  readonly hex: string
  readonly rgb: string
  readonly shaded: boolean
}

function resolveSessionIdentityColor({
  durableId,
  isCanonicalProjectSession = false,
  mode,
  projectColor
}: {
  readonly durableId: string
  readonly isCanonicalProjectSession?: boolean
  readonly mode: ChatVisualIdentityMode
  readonly projectColor?: null | string
}): ResolvedSessionColorCore {
  const colorIndex = fnv1a32(durableId) % CHAT_VISUAL_IDENTITY_COLORS.length
  const fallbackColor = CHAT_VISUAL_IDENTITY_COLORS[colorIndex]!
  const parsedProjectRgb = projectColor ? parseCssColorToRgb(projectColor) : null
  const colorSource: 'project' | 'hash' = parsedProjectRgb ? 'project' : 'hash'

  let hex: string
  let rgbObj: RgbColor
  let shaded = false

  if (parsedProjectRgb) {
    if (isCanonicalProjectSession) {
      rgbObj = adaptColorForMode(parsedProjectRgb, mode)
    } else {
      rgbObj = applyProjectShade(parsedProjectRgb, mode, durableId)
      shaded = true
    }

    hex = rgbToHex(rgbObj)
  } else {
    hex = mode === 'light' ? fallbackColor.light : fallbackColor.dark
    rgbObj = parseCssColorToRgb(hex)!
  }

  return {
    colorIndex,
    colorName: colorSource === 'project' ? 'Project' : fallbackColor.name,
    colorSource,
    hex,
    rgb: `${rgbObj.r}, ${rgbObj.g}, ${rgbObj.b}`,
    shaded
  }
}

/** Lightweight sidebar-row resolver sharing the exact color & shade-shift logic with
 *  `resolveChatVisualIdentity`, while skipping SVG wallpaper tile generation. */
export function resolveSessionRowVisualIdentity({
  isCanonicalProjectSession = false,
  mode,
  projectColor,
  session,
  sessionId,
  strength
}: ResolveChatVisualIdentityOptions): ResolvedSessionRowVisualIdentity | null {
  if (strength === 'off') {
    return null
  }

  const durableId = (session ? sessionPinId(session) : sessionId).trim()

  if (!durableId) {
    return null
  }

  const color = resolveSessionIdentityColor({
    durableId,
    isCanonicalProjectSession,
    mode,
    projectColor
  })
  const preset = CHAT_VISUAL_IDENTITY_SIDEBAR_PRESETS[strength][mode]

  return {
    durableId,
    strength,
    mode,
    ...color,
    preset,
    cssVars: sessionRowVisualIdentityCssVars(color.hex, preset)
  }
}

/** Derive CSS custom properties for `[data-chat-surface]` and its zone header. */
export function chatVisualIdentityCssVars(
  identity: Omit<ResolvedChatVisualIdentity, 'cssVars'>
): Readonly<Record<string, string>> {
  const { hex, mode, preset, rgb, sendInk, tileUrl } = identity
  const bubbleEndFactor = mode === 'light' ? 0.68 : 0.72
  const bubbleShadowFactor = mode === 'light' ? 0.25 : 0.35
  const stripeShadowFactor = mode === 'light' ? 0.28 : 0.45

  return {
    '--cvi-hex': hex,
    '--cvi-rgb': rgb,
    '--cvi-send-ink': sendInk,
    '--cvi-tile-url': tileUrl,
    '--cvi-tile-opacity': String(preset.tileOpacity),
    '--cvi-wash': String(preset.wash),
    '--cvi-header-tint': String(preset.headerTint),
    '--cvi-bubble-fill': String(preset.bubbleFill),
    '--cvi-bubble-border': String(preset.bubbleBorder),
    '--cvi-composer-ring': String(preset.composerRing),
    '--cvi-stripe-opacity': String(preset.stripeOpacity),
    // Percentage-ready values for token-safe CSS color-mix() without calc() nesting.
    '--cvi-wash-pct': pct(preset.wash),
    '--cvi-wash-soft-pct': pct(preset.wash * 0.85),
    '--cvi-wash-top-pct': pct(preset.wash * 0.44),
    '--cvi-wash-bottom-pct': pct(preset.wash * 0.22),
    '--cvi-header-pct': pct(preset.headerTint),
    '--cvi-header-mid-pct': pct(preset.headerTint * 0.56),
    '--cvi-header-end-pct': pct(preset.headerTint * 0.34),
    '--cvi-bubble-fill-pct': pct(preset.bubbleFill),
    '--cvi-bubble-fill-end-pct': pct(preset.bubbleFill * bubbleEndFactor),
    '--cvi-bubble-border-pct': pct(preset.bubbleBorder),
    '--cvi-bubble-shadow-pct': pct(preset.bubbleFill * bubbleShadowFactor),
    '--cvi-composer-ring-pct': pct(preset.composerRing),
    '--cvi-composer-halo-pct': pct(preset.composerRing * 0.16),
    '--cvi-composer-halo-focus-pct': pct(Math.min(1, preset.composerRing * 0.28)),
    '--cvi-composer-tint-top-pct': pct(preset.headerTint * 0.34),
    '--cvi-composer-tint-end-pct': pct(preset.headerTint * 0.14),
    '--cvi-stripe-shadow-pct': pct(preset.stripeOpacity * stripeShadowFactor),
    // Thin complete frame: same strength ladder as the old stripe, drawn as a hairline.
    '--cvi-frame-pct': pct(preset.stripeOpacity * 0.78),
    '--cvi-frame-width': identity.strength === 'subtle' ? '1px' : '1.5px'
  }
}

export function resolveChatVisualIdentity({
  isCanonicalProjectSession = false,
  mode,
  projectColor,
  session,
  sessionId,
  strength
}: ResolveChatVisualIdentityOptions): ResolvedChatVisualIdentity | null {
  if (strength === 'off') {
    return null
  }

  const durableId = (session ? sessionPinId(session) : sessionId).trim()

  if (!durableId) {
    return null
  }

  const motifIndex = fnv1a32(`${durableId}:motif`) % CHAT_VISUAL_IDENTITY_MOTIFS.length
  const motif = CHAT_VISUAL_IDENTITY_MOTIFS[motifIndex]!
  const color = resolveSessionIdentityColor({
    durableId,
    isCanonicalProjectSession,
    mode,
    projectColor
  })
  const sendInk = getContrastInk(color.hex)
  const tileUrl = buildChatIdentityTileUrl(motif, color.hex)
  const preset = CHAT_VISUAL_IDENTITY_PRESETS[strength][mode]

  const base = {
    durableId,
    strength,
    mode,
    ...color,
    sendInk,
    motifIndex,
    motif,
    tileUrl,
    preset
  }

  return {
    ...base,
    cssVars: chatVisualIdentityCssVars(base)
  }
}

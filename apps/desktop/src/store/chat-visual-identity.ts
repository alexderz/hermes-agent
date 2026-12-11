import {
  type ChatVisualIdentityStrength,
  DEFAULT_CHAT_VISUAL_IDENTITY_STRENGTH,
  isChatVisualIdentityStrength
} from '@/lib/chat-visual-identity'
import { type Codec, persistentAtom } from '@/lib/persisted'

export const CHAT_VISUAL_IDENTITY_STORAGE_KEY = 'hermes.desktop.chatVisualIdentity'

const chatVisualIdentityCodec: Codec<ChatVisualIdentityStrength> = {
  decode: raw => {
    const trimmed = raw.trim()

    return isChatVisualIdentityStrength(trimmed) ? trimmed : DEFAULT_CHAT_VISUAL_IDENTITY_STRENGTH
  },
  encode: value => (isChatVisualIdentityStrength(value) ? value : DEFAULT_CHAT_VISUAL_IDENTITY_STRENGTH)
}

/** Per-chat visual identity strength (`off` | `subtle` | `bold` | `vivid`). Defaults to `bold`. */
export const $chatVisualIdentity = persistentAtom<ChatVisualIdentityStrength>(
  CHAT_VISUAL_IDENTITY_STORAGE_KEY,
  DEFAULT_CHAT_VISUAL_IDENTITY_STRENGTH,
  chatVisualIdentityCodec
)

export function setChatVisualIdentityStrength(strength: ChatVisualIdentityStrength): void {
  if (!isChatVisualIdentityStrength(strength)) {
    return
  }

  $chatVisualIdentity.set(strength)
}

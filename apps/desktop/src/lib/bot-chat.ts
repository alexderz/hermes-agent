/** Canonical stored title for a profile's Bot Chat (matches backend CANONICAL_BOT_CHAT_TITLE). */
export const CANONICAL_BOT_CHAT_TITLE = 'Bot Chat'

/** Whether a stored title identifies a canonical Bot Chat session. */
export function isBotChatTitle(title: null | string | undefined): boolean {
  return typeof title === 'string' && title.trim() === CANONICAL_BOT_CHAT_TITLE
}

/** Whether a session row carries the canonical Bot Chat title. */
export function hasBotChatTitle(session: { title?: null | string } | null | undefined): boolean {
  return isBotChatTitle(session?.title)
}

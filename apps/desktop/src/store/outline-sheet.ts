import { atom } from 'nanostores'

/** Which session's outline sheet is open. Null when closed. */
export const $outlineSessionId = atom<string | null>(null)

export function openOutlineSheet(sessionId: string): void {
  if (!sessionId) {
    return
  }

  $outlineSessionId.set(sessionId)
}

export function closeOutlineSheet(): void {
  $outlineSessionId.set(null)
}

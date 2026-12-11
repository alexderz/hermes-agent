import { isBrowserHostedDesktop } from '@/lib/platform'

/**
 * Browser hosts (Android Chrome/PWA and desktop browsers) replace chat history.
 * A back swipe must not reopen a previous chat. Native Electron keeps a real
 * stack so the titlebar Back/Forward buttons and mouse history buttons still
 * switch chats.
 */
export function shouldReplaceChatHistory(): boolean {
  return isBrowserHostedDesktop()
}

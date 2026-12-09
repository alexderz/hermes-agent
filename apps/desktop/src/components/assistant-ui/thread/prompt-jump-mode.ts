import { useStore } from '@nanostores/react'

import { $widthClass } from '@/app/redesign/breakpoints'
import { $touchPointer } from '@/lib/touch-interaction'

/**
 * Phones under 640px, and a coarse pointer on the browser host, replace the
 * sticky prompt with the top jump pill. Wide fine-pointer desktops keep the
 * sticky bubble and its pin.
 *
 * Portal's `$narrowViewport` is every width below 1024. That would also restyle
 * a medium fine-pointer window, so this uses the compact width class — the
 * same `< 640` query the retired narrow atom followed.
 */
export function useTopPromptPillMode(): boolean {
  const compact = useStore($widthClass) === 'compact'
  const touch = useStore($touchPointer)

  return compact || touch
}

import { useStore } from '@nanostores/react'

import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { triggerHaptic } from '@/lib/haptics'
import { $touchPointer } from '@/lib/touch-interaction'
import { cn } from '@/lib/utils'

interface ProfileNewSessionButtonProps {
  label: string
  onNewSession: () => void
}

/** Trailing "+" button placed as a sibling of a profile dropdown's radio item
 *  (never nested inside it) so tapping starts a new session directly in that
 *  profile without switching the sidebar or wiping open tabs. */
export function ProfileNewSessionButton({ label, onNewSession }: ProfileNewSessionButtonProps) {
  const { t } = useI18n()
  const touchPointer = useStore($touchPointer)
  const ariaLabel = t.profiles.newSessionIn?.(label) ?? `New session in ${label}`

  return (
    <Tip label={ariaLabel}>
      <Button
        aria-label={ariaLabel}
        className={cn(
          'shrink-0 text-(--ui-text-tertiary) hover:bg-(--ui-control-hover-background) hover:text-foreground',
          touchPointer && 'size-8'
        )}
        data-slot="profile-new-session-button"
        onClick={event => {
          event.preventDefault()
          event.stopPropagation()
          triggerHaptic('selection')
          onNewSession()
        }}
        onPointerDown={event => event.stopPropagation()}
        size="icon-xs"
        type="button"
        variant="ghost"
      >
        <Codicon aria-hidden="true" name="add" size="0.75rem" />
      </Button>
    </Tip>
  )
}

import { useStore } from '@nanostores/react'
import type { ComponentProps } from 'react'

import { Button } from '@/components/ui/button'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { Eye, EyeOff } from '@/lib/icons'
import { $portalPinnedSectionOpen, $portalPinnedShowDetails } from '@/store/agent-sidebar-preferences'
import { recordIaAction } from '@/store/ia-metrics'

import { FocusedSessionList } from './focused-session-list'
import { PortalSectionHeader } from './portal/portal-section-header'

interface DetailsToggleProps {
  hideLabel: string
  showLabel: string
}

/** The eye at the end of Pinned's caption: shows or hides each row's agent and machine. It comes
 *  up on hover or focus while details show, and stays in view while they are hidden, so the
 *  shorter rows always point back to the control that shortened them. */
function PinnedDetailsToggle({ hideLabel, showLabel }: DetailsToggleProps) {
  const shown = useStore($portalPinnedShowDetails)
  const label = shown ? hideLabel : showLabel

  return (
    <Tip label={label}>
      <Button
        aria-label={label}
        className="portal-section-action portal-pinned-details-toggle"
        data-testid="portal-pinned-details-toggle"
        onClick={() => $portalPinnedShowDetails.set(!shown)}
        size="icon-xs"
        variant="ghost"
      >
        {shown ? <Eye aria-hidden /> : <EyeOff aria-hidden />}
      </Button>
    </Tip>
  )
}

/** Pinned is drawn only while it holds rows (HADESK-132); an empty one is the sidebar's own drop
 *  shelf (see PortalPinnedShelf). In the unified full-sidebar scroll layout, Pinned flows directly
 *  inside `[data-sidebar-scroll-root]` with no inner scroll box or resize sash. */
export function SimplifiedPinnedSessions(props: ComponentProps<typeof FocusedSessionList>) {
  const { t } = useI18n()
  const pinsOpen = useStore($portalPinnedSectionOpen)
  const showDetails = useStore($portalPinnedShowDetails)

  return (
    <section
      aria-label={t.sidebar.pinned}
      className="portal-section"
      data-details-hidden={showDetails ? undefined : ''}
      data-open={pinsOpen}
      data-session-pin-drop=""
      data-slot="pinned-section"
    >
      <PortalSectionHeader
        action={
          // The eye governs rows; a collapsed Pinned has none on screen.
          pinsOpen && (
            <PinnedDetailsToggle hideLabel={t.sidebar.hidePinnedDetails} showLabel={t.sidebar.showPinnedDetails} />
          )
        }
        label={t.sidebar.pinned}
        onToggle={() => {
          recordIaAction(pinsOpen ? 'ia.section.pinned_collapsed' : 'ia.section.pinned_expanded')
          $portalPinnedSectionOpen.set(!pinsOpen)
        }}
        open={pinsOpen}
      />
      {pinsOpen && (
        <div className="portal-section-scroll">
          <FocusedSessionList {...props} agentDetails={showDetails} showAgent />
        </div>
      )}
    </section>
  )
}

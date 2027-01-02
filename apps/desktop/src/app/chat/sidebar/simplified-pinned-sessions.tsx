import { useStore } from '@nanostores/react'
import { type ComponentProps, useMemo } from 'react'

import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger
} from '@/components/ui/dropdown-menu'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { Eye, EyeOff } from '@/lib/icons'
import {
  $portalPinnedByActivity,
  $portalPinnedSectionOpen,
  $portalPinnedShowDetails
} from '@/store/agent-sidebar-preferences'
import { recordIaAction } from '@/store/ia-metrics'

import { FocusedSessionList } from './focused-session-list'
import { byChatActivity, type TurnActivity } from './portal/agent-chat-order'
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

function PinnedOrderMenu({ updated }: { updated: boolean }) {
  const { t } = useI18n()
  const f = t.sidebar.filter

  return (
    <DropdownMenu>
      <Tip label={f.ordering}>
        <DropdownMenuTrigger asChild>
          <Button
            aria-label={f.ordering}
            className="portal-section-action"
            size="icon-xs"
            type="button"
            variant="ghost"
          >
            <Codicon aria-hidden name={updated ? 'clock' : 'list-ordered'} size="0.875rem" />
          </Button>
        </DropdownMenuTrigger>
      </Tip>
      <DropdownMenuContent align="end">
        <DropdownMenuRadioGroup
          onValueChange={value => $portalPinnedByActivity.set(value === 'updated')}
          value={updated ? 'updated' : 'manual'}
        >
          <DropdownMenuRadioItem value="manual">{f.manual}</DropdownMenuRadioItem>
          <DropdownMenuRadioItem value="updated">{f.updated}</DropdownMenuRadioItem>
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

interface PinnedSessionsProps extends ComponentProps<typeof FocusedSessionList> {
  turnActivity?: TurnActivity
}

/** Pinned is drawn only while it holds rows (HADESK-132); an empty one is the sidebar's own drop
 *  shelf (see PortalPinnedShelf). In the unified full-sidebar scroll layout, Pinned flows directly
 *  inside `[data-sidebar-scroll-root]` with no inner scroll box or resize sash. */
export function SimplifiedPinnedSessions({ turnActivity, ...props }: PinnedSessionsProps) {
  const { t } = useI18n()
  const byActivity = useStore($portalPinnedByActivity)
  // Explicit sidebar sorts supply already ranked rows, without a manual reorder callback.
  const updated = Boolean(props.onReorder && byActivity)
  const sessions = useMemo(
    () => (updated ? [...props.sessions].sort(byChatActivity(turnActivity)) : props.sessions),
    [props.sessions, turnActivity, updated]
  )
  const pinsOpen = useStore($portalPinnedSectionOpen)
  const showDetails = useStore($portalPinnedShowDetails)

  return (
    <section
      aria-label={t.sidebar.pinned}
      className="portal-section"
      data-details-hidden={showDetails ? undefined : ''}
      data-many={pinsOpen && sessions.length > 2 ? '' : undefined}
      data-open={pinsOpen}
      data-session-pin-drop=""
      data-slot="pinned-section"
    >
      <PortalSectionHeader
        action={
          pinsOpen && (
            <>
              {props.onReorder && sessions.length > 1 && <PinnedOrderMenu updated={updated} />}
              <PinnedDetailsToggle hideLabel={t.sidebar.hidePinnedDetails} showLabel={t.sidebar.showPinnedDetails} />
            </>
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
          <FocusedSessionList
            {...props}
            agentDetails={showDetails}
            onReorder={updated ? undefined : props.onReorder}
            preserveRootOrder={!updated}
            sessions={sessions}
            showAgent
          />
        </div>
      )}
    </section>
  )
}

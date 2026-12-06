import { Codicon } from '@/components/ui/codicon'
import { useI18n } from '@/i18n'
import { openFindBar } from '@/store/find-in-page'
import { openOutlineSheet } from '@/store/outline-sheet'

/** Touch-reachable Search and Outline controls for the chat header. */
export function ChatHeaderActions({ sessionId }: { sessionId: string | null }) {
  const { t } = useI18n()

  return (
    <div className="pointer-events-auto flex shrink-0 items-center">
      <button
        aria-label={t.assistant.thread.search}
        className="flex min-h-11 min-w-11 items-center justify-center rounded-md text-(--ui-text-secondary) hover:bg-(--ui-control-hover-background)"
        onClick={openFindBar}
        type="button"
      >
        <Codicon name="search" size="1rem" />
      </button>
      <button
        aria-label={t.assistant.thread.outline}
        className="flex min-h-11 min-w-11 items-center justify-center rounded-md text-(--ui-text-secondary) hover:bg-(--ui-control-hover-background) disabled:opacity-40"
        disabled={!sessionId}
        onClick={() => { if (sessionId) {openOutlineSheet(sessionId)} }}
        type="button"
      >
        <Codicon name="list-tree" size="1rem" />
      </button>
    </div>
  )
}

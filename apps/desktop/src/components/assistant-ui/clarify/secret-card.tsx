import { useState } from 'react'

import { ClarifyShell } from '@/components/assistant-ui/clarify/core/shell'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { useI18n } from '@/i18n'
import { $gateway } from '@/store/gateway'
import { reconnectAction } from '@/store/gateway-reconnect'
import { notify, notifyError } from '@/store/notifications'
import {
  clearSecretRequest,
  readSecretDraft,
  type SecretProvenance,
  type SecretRequest,
  writeSecretDraft
} from '@/store/prompts'
import { forgetServerRequest, hasOpenServerRequest, respondToServerRequest } from '@/store/server-requests'

function repeatWhen(
  provenance: SecretProvenance,
  lessThanMinute: string,
  oneMinute: string,
  minutes: (count: number) => string
): string {
  const ago = provenance.repeatRefusal?.minutesAgo ?? 0

  if (ago === 0) {
    return lessThanMinute
  }

  if (ago === 1) {
    return oneMinute
  }

  return minutes(ago)
}

function fingerprintLabel(provenance: SecretProvenance): string {
  const finger = provenance.existingKeyFingerprint

  if (!finger) {
    return ''
  }

  return `${finger.algorithm.toUpperCase()} prefix: ${finger.prefix}`
}

/** The draft never enters the transcript or a persistent store. */
export function SecretCard({ request }: { request: SecretRequest }) {
  const { t } = useI18n()
  const [value, setValue] = useState(() => readSecretDraft(request))
  const [submitting, setSubmitting] = useState(false)
  const [overwriteConfirmed, setOverwriteConfirmed] = useState(false)
  const destination = request.destination
  const provenance = request.provenance
  const needsOverwrite = Boolean(provenance?.existingKeyFingerprint)
  const owner = destination?.group ? `${destination.owner}:${destination.group}` : (destination?.owner ?? '')

  function payload(answer: string): { confirm_overwrite?: true; value: string } {
    if (answer && needsOverwrite && overwriteConfirmed) {
      return { confirm_overwrite: true, value: answer }
    }

    return { value: answer }
  }

  function send(answer: string) {
    if (submitting) {
      return
    }

    if (answer && needsOverwrite && !overwriteConfirmed) {
      return
    }

    if (!$gateway.get()) {
      notifyError(new Error(t.prompts.gatewayDisconnected), t.prompts.secretSendFailed, { action: reconnectAction() })

      return
    }

    setSubmitting(true)

    try {
      const sent = respondToServerRequest(request.requestId, payload(answer))

      if (!sent && hasOpenServerRequest(request.requestId)) {
        if (answer) {
          notifyError(new Error(t.prompts.gatewayDisconnected), t.prompts.secretSendFailed, {
            action: reconnectAction()
          })
          setSubmitting(false)

          return
        }

        forgetServerRequest(request.requestId)
        setValue('')
        clearSecretRequest(request.sessionId, request.requestId, request)

        return
      }

      setValue('')
      clearSecretRequest(request.sessionId, request.requestId, request)

      if (!sent) {
        notify({ kind: 'info', message: t.prompts.secretNoLongerOpen })
      }
    } catch (error) {
      notifyError(error, t.prompts.secretSendFailed)
      setSubmitting(false)
    }
  }

  return (
    <form
      className="min-w-0"
      data-slot="secret-inline"
      onSubmit={event => {
        event.preventDefault()
        send(value)
      }}
    >
      <ClarifyShell className="grid min-w-0 gap-3">
        {provenance && (
          <section
            aria-label={t.prompts.secretMachineSupplied}
            className="grid min-w-0 gap-2 rounded-md border border-(--ui-stroke-secondary) p-2 text-xs"
            data-slot="secret-provenance"
          >
            <div className="flex items-center gap-2">
              {provenance.requestedBy === 'model' ? (
                <Badge variant="warn">{t.prompts.secretRequestedByModel}</Badge>
              ) : (
                <span className="font-medium">{t.prompts.secretMachineSupplied}</span>
              )}
            </div>
            <dl className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-0.5">
              {(
                [
                  [t.prompts.secretProvenanceSession, provenance.sessionId],
                  [t.prompts.secretProvenanceRuntime, provenance.runtime],
                  [t.prompts.secretProvenanceCaller, provenance.callerKind],
                  [t.prompts.secretProvenanceDestination, provenance.destinationSummary]
                ] as const
              ).map(([label, fact]) => (
                <div className="contents" key={label}>
                  <dt className="text-(--ui-text-secondary)">{label}</dt>
                  <dd className="min-w-0 break-all font-mono">{fact}</dd>
                </div>
              ))}
            </dl>
            {provenance.repeatRefusal && (
              <p
                className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-amber-700 dark:text-amber-300"
                role="status"
              >
                {t.prompts.secretRepeatRefusal(
                  provenance.repeatRefusal.key,
                  repeatWhen(
                    provenance,
                    t.prompts.secretRepeatLessThanMinute,
                    t.prompts.secretRepeatOneMinute,
                    t.prompts.secretRepeatMinutes
                  )
                )}
              </p>
            )}
            {needsOverwrite && (
              <p
                className="rounded-md border border-destructive/40 bg-destructive/10 px-2 py-1 text-destructive"
                role="alert"
              >
                {t.prompts.secretOverwriteWarning(request.envVar || t.prompts.secretTitle, fingerprintLabel(provenance))}
              </p>
            )}
          </section>
        )}
        <div>
          <div className="font-medium break-all">{request.envVar || t.prompts.secretTitle}</div>
          <div className="text-(--ui-text-secondary)">{request.prompt || t.prompts.secretDesc}</div>
        </div>
        {destination && (
          <section aria-label={t.prompts.secretSavedTo} className="grid min-w-0 gap-1 text-xs">
            <span className="text-(--ui-text-secondary)">{t.prompts.secretSavedTo}</span>
            <code className="font-mono break-all whitespace-pre-wrap">{destination.path}</code>
            <span className="text-(--ui-text-secondary)">{t.prompts.secretFileFacts(destination.mode, owner)}</span>
          </section>
        )}
        <Input
          aria-label={request.envVar || t.prompts.secretPlaceholder}
          autoComplete="off"
          disabled={submitting}
          onChange={event => {
            setValue(event.target.value)
            writeSecretDraft(request, event.target.value)
          }}
          placeholder={request.envVar || t.prompts.secretPlaceholder}
          type="password"
          value={value}
        />
        {needsOverwrite && (
          <label className="flex items-start gap-2 text-xs">
            <input
              checked={overwriteConfirmed}
              disabled={submitting}
              onChange={event => setOverwriteConfirmed(event.target.checked)}
              type="checkbox"
            />
            <span>{t.prompts.secretOverwriteConfirm}</span>
          </label>
        )}
      </ClarifyShell>
      <div className="mt-2 flex justify-end gap-2">
        <Button disabled={submitting} onClick={() => send('')} type="button" variant="ghost">
          {t.common.cancel}
        </Button>
        <Button disabled={submitting || !value || (needsOverwrite && !overwriteConfirmed)} type="submit">
          {t.common.save}
        </Button>
      </div>
    </form>
  )
}

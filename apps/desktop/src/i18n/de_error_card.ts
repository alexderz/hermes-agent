import type { Translations } from './types'
import type { DataPolicyErrorCopy } from './types_data_policy'

type ThreadCopy = Translations['assistant']['thread']

// Error-card copy outside the per-code entries (lib/error-surface-copy.ts): the layer fallbacks used when a
// failure code has no own entry, and the data_policy_denied free-model card with its action labels.
type ErrorCardCopyKey =
  | 'errorLayerBodies'
  | 'errorLayers'
  | keyof DataPolicyErrorCopy
  | 'errorLoginTitle'
  | 'errorLoginSignedOut'
  | 'errorLoginLimit'
  | 'errorLoginLimitNoReset'
  | 'errorLoginLimitWeekly'
  | 'errorLoginLimit5h'
  | 'errorLoginLimitQuota'
  | 'errorLoginMissing'
  | 'errorLoginUnknown'

export const deErrorCard: Pick<ThreadCopy, ErrorCardCopyKey> = {
  errorUpgradePlan: 'Tarif upgraden',
  errorChooseCompressionModel: 'Komprimierungsmodell wählen',
  errorDataPolicyFreeModel: {
    title: 'Kostenlose Modelle können diesen Chat nicht lesen',
    body: 'Dieser Chat enthält ein Ergebnis aus einer verbundenen App, und kostenlose Modelle trainieren möglicherweise mit Ihren Daten. Upgraden Sie Ihren Tarif, um ein Modell zu nutzen, das das nicht tut, oder starten Sie einen neuen Chat ohne dieses Ergebnis.'
  },
  errorLoginTitle: label => `${label} ist nicht verfügbar`,
  errorLoginSignedOut: label =>
    `Die Anmeldung „${label}“ ist abgemeldet. Erneuern Sie sie in der offiziellen App für dieses Konto — die Anmeldung über Hermes wird für diese Anmeldung nicht verwendet. Warten Sie auf die Erneuerung oder wählen Sie ein anderes Modell; eine andere Anmeldung oder ein anderes Modell kann mit einem kalten Cache starten.`,
  errorLoginLimit: (label, limit, time) =>
    `Die Anmeldung „${label}“ hat ihr ${limit} erreicht. Es wird um ${time} zurückgesetzt. Warten Sie auf das Zurücksetzen oder wählen Sie ein anderes Modell — eine andere Anmeldung oder ein anderes Modell kann mit einem kalten Cache starten.`,
  errorLoginLimitNoReset: (label, limit) =>
    `Die Anmeldung „${label}“ hat ihr ${limit} erreicht. Warten Sie auf das Zurücksetzen des Nutzungsfensters oder wählen Sie ein anderes Modell — eine andere Anmeldung oder ein anderes Modell kann mit einem kalten Cache starten.`,
  errorLoginLimitWeekly: 'wöchentliches Limit',
  errorLoginLimit5h: '5-Stunden-Limit',
  errorLoginLimitQuota: 'Kontingent',
  errorLoginMissing: label =>
    `Die Anmeldung „${label}“, an die dieser Chat gebunden war, ist nicht mehr konfiguriert. Wählen Sie ein anderes Modell, um fortzufahren — eine andere Anmeldung oder ein anderes Modell kann mit einem kalten Cache starten.`,
  errorLoginUnknown: label =>
    `Für die Anmeldung „${label}“ liegen keine aktuellen Nutzungsdaten vor. Warten Sie und prüfen Sie erneut, oder wählen Sie ein anderes Modell — eine andere Anmeldung oder ein anderes Modell kann mit einem kalten Cache starten.`,
  errorLayers: {
    auth: 'Problem bei der Anmeldung',
    billing: 'Kein Guthaben mehr',
    disk: 'Festplatte voll',
    endpoint: 'Modellserver nicht erreichbar',
    gateway: 'Nachricht konnte nicht gesendet werden',
    generic: 'Antwort konnte nicht fertiggestellt werden',
    provider: 'KI-Dienst meldet einen Fehler',
    runtime: 'Problem in Hermes aufgetreten',
    streaming: 'Die Antwort wurde abgebrochen'
  },
  errorLayerBodies: {
    auth: 'Der KI-Dienst hat Ihre Anmeldung abgelehnt. Prüfen Sie die Zugangsdaten für diesen Anbieter und senden Sie Ihre Nachricht erneut.',
    billing:
      'Ihr Konto hat bei diesem Anbieter kein Guthaben mehr. Laden Sie Guthaben auf oder wechseln Sie den Anbieter und senden Sie erneut.',
    disk: 'Ihre Festplatte ist voll, daher konnte Hermes dieses Gespräch nicht speichern. Geben Sie Speicherplatz frei und versuchen Sie es erneut.',
    endpoint:
      'Hermes erreicht Ihren eigenen Modellserver nicht. Prüfen Sie, ob er läuft, und senden Sie Ihre Nachricht erneut.',
    gateway:
      'Beim Starten dieser Antwort ist in Hermes ein internes Problem aufgetreten. Senden Sie Ihre Nachricht erneut; wenn es bestehen bleibt, senden Sie Diagnosedaten.',
    generic:
      'Beim Antworten ist etwas schiefgelaufen. Versuchen Sie es erneut oder kopieren Sie die Details, wenn es bestehen bleibt.',
    provider:
      'Der KI-Dienst konnte diese Anfrage nicht abschließen. Versuchen Sie es gleich erneut oder wechseln Sie den Anbieter.',
    runtime:
      'Beim Starten dieser Antwort ist in Hermes ein internes Problem aufgetreten. Senden Sie Ihre Nachricht erneut; wenn es bestehen bleibt, senden Sie Diagnosedaten.',
    streaming:
      'Die Verbindung ist abgebrochen, bevor die Antwort fertig war. Versuchen Sie es erneut, um sie noch einmal zu senden.'
  }
}

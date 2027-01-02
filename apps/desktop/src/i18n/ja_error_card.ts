import type { Translations } from './types'
import type { DataPolicyErrorCopy } from './types_data_policy'
import type { ErrorLoginRecoveryCopy } from './types_login_recovery'

type ThreadCopy = Translations['assistant']['thread']

// Error-card copy outside the per-code entries (lib/error-surface-copy.ts): the layer fallbacks used when a
// failure code has no own entry, and the data_policy_denied free-model card with its action labels.
// Partial like the rest of this locale: an untranslated layer falls back to English.
export const jaErrorCard: Pick<ThreadCopy, keyof DataPolicyErrorCopy | keyof ErrorLoginRecoveryCopy> & {
  [K in 'errorLayerBodies' | 'errorLayers']: Partial<ThreadCopy[K]>
} = {
  errorUpgradePlan: 'プランをアップグレード',
  errorChooseCompressionModel: '圧縮モデルを選ぶ',
  errorDataPolicyFreeModel: {
    title: '無料モデルはこのチャットを読めません',
    body: 'このチャットには接続済みアプリの結果が含まれており、無料モデルはあなたのデータで学習する可能性があります。アップグレードして学習しないモデルを使うか、その結果を含まない新しいチャットを開始してください。'
  },
  errorLoginTitle: label => `${label} は利用できません`,
  errorLoginSignedOut: label =>
    `ログイン「${label}」はサインアウトされています。そのアカウントの公式アプリで再認証してください（このログインは Hermes 経由ではサインインしません）。再認証を待つか、別のモデルを選択してください。別のログインやモデルではコールドキャッシュから開始される場合があります。`,
  errorLoginLimit: (label, limit, time) =>
    `ログイン「${label}」は${limit}に達しました。${time}にリセットされます。リセットを待つか、別のモデルを選択してください。別のログインやモデルではコールドキャッシュから開始される場合があります。`,
  errorLoginLimitNoReset: (label, limit) =>
    `ログイン「${label}」は${limit}に達しました。利用枠のリセットを待つか、別のモデルを選択してください。別のログインやモデルではコールドキャッシュから開始される場合があります。`,
  errorLoginLimitWeekly: '週間上限',
  errorLoginLimit5h: '5時間上限',
  errorLoginLimitQuota: 'クォータ',
  errorLoginMissing: label =>
    `このチャットに固定されていたログイン「${label}」は設定されていません。続行するには別のモデルを選択してください。別のログインやモデルではコールドキャッシュから開始される場合があります。`,
  errorLoginUnknown: label =>
    `ログイン「${label}」の現在の使用量データがありません。しばらく待ってから再確認するか、別のモデルを選択してください。別のログインやモデルではコールドキャッシュから開始される場合があります。`,
  errorLayers: {
    auth: '認証エラー',
    billing: 'クレジット不足',
    disk: 'ディスク容量不足',
    endpoint: 'カスタムエンドポイントのエラー',
    gateway: 'メッセージを送信できませんでした',
    generic: 'ターンが失敗しました',
    provider: 'プロバイダーのエラー',
    runtime: 'ローカルランタイムのエラー',
    streaming: 'ストリーミング接続のエラー'
  },
  errorLayerBodies: {
    generic:
      'Hermes の返信中に問題が発生しました。再試行してください。問題が続く場合はエラー詳細をコピーしてください。',
    provider:
      'AI サービスがリクエストを完了できませんでした。少し待って再試行するか、プロバイダーを切り替えてください。',
    endpoint: 'カスタムモデルサーバーに接続できません。サーバーが起動しているか確認し、メッセージを再送してください。',
    streaming: '返信が完了する前に接続が切れました。再試行してもう一度送信してください。'
  }
}

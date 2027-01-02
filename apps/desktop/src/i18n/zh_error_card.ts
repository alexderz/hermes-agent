import type { Translations } from './types'
import type { DataPolicyErrorCopy } from './types_data_policy'
import type { ErrorLoginRecoveryCopy } from './types_login_recovery'

type ThreadCopy = Translations['assistant']['thread']

// Error-card copy outside the per-code entries (lib/error-surface-copy.ts): the layer fallbacks used when a
// failure code has no own entry, and the data_policy_denied free-model card with its action labels.
// Partial like the rest of this locale: an untranslated layer falls back to English.
export const zhErrorCard: Pick<ThreadCopy, keyof DataPolicyErrorCopy | keyof ErrorLoginRecoveryCopy> & {
  [K in 'errorLayerBodies' | 'errorLayers']: Partial<ThreadCopy[K]>
} = {
  errorUpgradePlan: '升级套餐',
  errorChooseCompressionModel: '选择压缩模型',
  errorDataPolicyFreeModel: {
    title: '免费模型无法读取此聊天',
    body: '此聊天包含来自已连接应用的结果，而免费模型可能会用你的数据进行训练。升级套餐后即可使用不训练的模型，或新建一个不含该结果的聊天。'
  },
  errorLoginTitle: label => `${label} 不可用`,
  errorLoginSignedOut: label =>
    `登录“${label}”已退出。请在该账号的官方应用中重新登录——此登录不通过 Hermes 完成登录。请等待重新登录，或选择其他模型；切换登录或模型可能会从冷缓存开始。`,
  errorLoginLimit: (label, limit, time) =>
    `登录“${label}”已达到${limit}，将于 ${time} 重置。请等待重置，或选择其他模型——切换登录或模型可能会从冷缓存开始。`,
  errorLoginLimitNoReset: (label, limit) =>
    `登录“${label}”已达到${limit}。请等待用量窗口重置，或选择其他模型——切换登录或模型可能会从冷缓存开始。`,
  errorLoginLimitWeekly: '每周限额',
  errorLoginLimit5h: '5 小时限额',
  errorLoginLimitQuota: '配额',
  errorLoginMissing: label =>
    `此聊天绑定的登录“${label}”已不再配置。请选择其他模型继续——切换登录或模型可能会从冷缓存开始。`,
  errorLoginUnknown: label =>
    `暂无登录“${label}”的当前用量数据。请稍后再检查，或选择其他模型——切换登录或模型可能会从冷缓存开始。`,
  errorLayers: {
    auth: '认证错误',
    billing: '额度不足',
    disk: '磁盘已满',
    endpoint: '自定义端点错误',
    gateway: '无法发送你的消息',
    generic: '本轮失败',
    provider: '模型服务商错误',
    runtime: '本地运行时错误',
    streaming: '流式连接错误'
  },
  errorLayerBodies: {
    generic: 'Hermes 回复时出现问题。请重试；若问题持续，请复制错误详情。',
    provider: 'AI 服务无法完成此请求。请稍后重试或切换服务商。',
    endpoint: 'Hermes 无法连接到你的自定义模型服务器。请确认它正在运行，然后重新发送消息。',
    streaming: '回复完成前连接已断开。请重试以重新发送。'
  }
}

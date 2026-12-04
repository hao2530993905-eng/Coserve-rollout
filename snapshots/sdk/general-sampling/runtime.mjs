/** 将通用采样的生产插件接入原生 SDK 会话回放。 */
import { fileURLToPath } from 'node:url'
import { apply as sampling } from '../../../Coserve_rollout/sampling/runtime.ts'

export const inject = ['tools', 'systemPrompt']

/** @param {import('@deepseek-ai/cordis').Context} ctx - SDK 快照运行时。 */
export function apply(ctx) {
  sampling(ctx, { input: fileURLToPath(new URL('./task.json', import.meta.url)),
    directory: process.env.COSERVE_HOME, repo: fileURLToPath(new URL('../../../', import.meta.url)),
    model: 'deepseek-v4-flash', maxTokens: 1024, timeoutMs: 120000, toolPrompt: '' })
}

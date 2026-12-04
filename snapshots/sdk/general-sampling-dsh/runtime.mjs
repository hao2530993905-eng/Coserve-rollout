/** 将普通 DSH 采样的生产插件接入原生 SDK 会话回放。 */
import { fileURLToPath } from 'node:url'
import { apply as sampling } from '../../../Coserve_rollout/sampling/runtime.ts'
import { apply as workspace } from '../../../Coserve_rollout/sampling/workspace.ts'

export const inject = ['tools', 'systemPrompt', 'shell', 'sandboxPolicy']

/** @param {import('@deepseek-ai/cordis').Context} ctx - SDK 快照运行时。 */
export function apply(ctx) {
  sampling(ctx, { input: fileURLToPath(new URL('../general-sampling/task.json', import.meta.url)),
    directory: process.env.COSERVE_HOME, repo: fileURLToPath(new URL('../../../', import.meta.url)),
    model: 'deepseek-v4-flash', maxTokens: 1024, timeoutMs: 120000, toolPrompt: '', worker: true })
  if (process.platform === 'win32') workspace(ctx, {
    repo: fileURLToPath(new URL('../../../', import.meta.url)), workspace: process.cwd(),
    directory: process.env.COSERVE_HOME, timeoutMs: 120000,
  })
  ctx.on('agent/created', ({ agent }) => {
    // This text-only fixture names its real workspace as '.' on every platform.
    agent.ctx.systemPrompt.context({ name: 'working-directory:current', order: 0, required: true,
      text: 'Current working directory: ".".', interpolate: false })
    agent.ctx.systemPrompt.context({ name: 'sandbox:policy', order: 1, interpolate: false,
      text: 'Current DSH file policy: workspace-write. The session workspace is ".".' })
  })
}

/** 在原生 SDK 会话中应用初始指令、注册模拟工具与免费真实 MCP，并保存原始事件。 */
import type { Context } from '@deepseek-ai/cordis'
import z from '@deepseek-ai/schemastery'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-tools'
import { appendFileSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { installToolAgent } from '../src/tool/tool-agent.ts'
import { parseToolTask, type MockTool } from '../src/tool/task-config.ts'
import type { DeepSeekHarness } from '../../packages/sdk/client/src/index.ts'
import { mountSampleTools, RealTools } from './dependencies.ts'

/** SDK-side sampling plugin identity. */
export const name = 'general-sampling'
/** Services supplied by the native SDK profiles. */
export const inject = ['systemPrompt', 'tools']
/** One sample's input and model settings. */
export const Config = z.object({ input: z.string(), directory: z.string(), repo: z.string(),
  model: z.string(), maxTokens: z.number(), timeoutMs: z.number(), toolPrompt: z.string(), worker: z.boolean().default(false) })

/** Apply task instructions and per-session mock tools through native registrations.
 * @param ctx - SDK runtime context.
 * @param config - Sample paths and simulator model settings.
 */
export function apply(ctx: Context, config: { input: string; directory: string; repo: string;
  model: string; maxTokens: number; timeoutMs: number; toolPrompt: string; worker?: boolean }): void {
  const task: { instructions: { role: string; content: string }[]; tools: MockTool[]; real_tools?: unknown } = JSON.parse(readFileSync(config.input, 'utf8'))
  const runtimes = new Set<DeepSeekHarness>()
  const headers = new Set<string>()
  ctx.on('session/event', (session, event) => {
    const directory = config.worker && session.header.parentSession ? join(config.directory, 'children', session.id) : config.directory
    mkdirSync(directory, { recursive: true })
    if (!headers.has(session.id)) {
      writeFileSync(join(directory, config.worker ? 'header.json' : `${session.id}.header.json`), JSON.stringify(session.header))
      headers.add(session.id)
    }
    appendFileSync(join(directory, 'events.jsonl'), JSON.stringify(config.worker ? event : { sessionId: session.id, event }) + '\n')
  })
  ctx.on('agent/created', async ({ agent }) => {
    if (config.worker && agent.session.header.parentSession) return
    if (!config.worker) agent.ctx.systemPrompt.context({ name: 'working-directory:current', order: 0, text: '', required: true })
    if (task.instructions.length) agent.ctx.systemPrompt.section({ name: 'sampling:task', order: 0,
      ...(config.worker ? {} : { complete: true }), interpolate: false, text: task.instructions.map(item => item.content).join('\n\n') })
    const closeRealTools = await mountSampleTools(agent, RealTools.parse(task.real_tools),
      join(config.directory, 'workspace'), config.timeoutMs)
    agent.ctx.effect(() => () => closeRealTools(), 'sampling.real-tools')
    if (task.tools.length) {
      const toolAgent = await installToolAgent(agent, parseToolTask({ tools: task.tools,
        context: { data_mode: 'synthetic', rules: task.instructions.map(item => item.content) } }), {
        repo: config.repo, directory: join(config.directory, 'tool-agent'), prompt: config.toolPrompt,
        model: config.model, maxTokens: config.maxTokens, timeoutMs: config.timeoutMs,
        startupTimeoutMs: config.timeoutMs, env: process.env, runtimes,
        onFailure: () => { agent.cancel({ kind: 'user' }) },
      })
      agent.ctx.effect(() => () => toolAgent.close(), 'sampling.tool-agent')
    }
  })
}

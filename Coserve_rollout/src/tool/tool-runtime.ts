/** 在独立 SDK 进程记录 tool-agent 的原生会话，并禁止它调用真实工具。 */
import type { Context } from '@deepseek-ai/cordis'
import z from '@deepseek-ai/schemastery'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-tools'
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

/** Standalone simulator plugin identity. */
export const name = 'rollout-tool-runtime'
/** Services supplied by the sdk-minimal profile. */
export const inject = ['sessions', 'tools', 'systemPrompt']
/** Private evidence directory and literal simulator instruction. */
export const Config = z.object({ directory: z.string(), prompt: z.string() })
/** Persist simulator requests and responses independently of the worker transcript.
 * @param ctx - Private SDK profile context.
 * @param config - Prompt and per-sample evidence directory.
 */
export function apply(ctx: Context, config: { directory: string; prompt: string }): void {
  mkdirSync(config.directory, { recursive: true })
  const headers = new Set<string>()
  ctx.systemPrompt.section({ name: 'rollout:tool-simulator', order: 0, text: config.prompt, interpolate: false, complete: true })
  ctx.on('agent/created', ({ agent }) => {
    const tools = ctx.tools.schemas(agent).map(tool => tool.name)
    if (tools.length) throw new Error(`tool-agent 不应获得执行工具：${tools.join(', ')}`)
  })
  ctx.on('session/event', (session, event) => {
    if (!headers.has(session.id)) {
      writeFileSync(join(config.directory, `${session.id}.header.json`), JSON.stringify(session.header, null, 2))
      headers.add(session.id)
    }
    appendFileSync(join(config.directory, 'events.jsonl'), JSON.stringify({ sessionId: session.id, event }) + '\n')
  })
}

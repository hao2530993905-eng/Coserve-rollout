/** 为每条采样启动独立 tool-agent，通过原生工具注册接入执行 Agent。 */
import type { Agent } from '@deepseek-ai/dsh-agent'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-tools'
import type { JsonValue } from '@deepseek-ai/dsh-util-values'
import { z } from 'zod'
import { mkdirSync, writeFileSync, appendFileSync } from 'node:fs'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { DeepSeekHarness } from '../../../packages/sdk/client/src/index.ts'
import { rolloutModelPatch } from '../runtime/model-config.ts'
import { ToolSimulator, MockToolError, ToolEnvironmentError, type ToolInference } from './simulator.ts'
import type { ToolTaskConfig } from './task-config.ts'
import { parseToolTask } from './task-config.ts'

/** Create an owned, lazily started sdk-minimal simulator process.
 * @param options - Model, private directory and child-process ownership.
 * @returns Inference function and idempotent shutdown; abort waits for child teardown.
 */
export function openToolInference(options: {
  repo: string; directory: string; prompt: string; model: string; maxTokens: number; timeoutMs: number; startupTimeoutMs: number
  runtimes: Set<DeepSeekHarness>
  env: NodeJS.ProcessEnv
}) {
  mkdirSync(options.directory, { recursive: true })
  const workspace = join(options.directory, 'workspace')
  mkdirSync(workspace, { recursive: true })
  const patch = join(options.directory, 'sdk.patch.json')
  writeFileSync(join(options.directory, 'prompt.txt'), options.prompt + '\n')
  writeFileSync(patch, JSON.stringify([
    ...rolloutModelPatch([options.model], options.maxTokens),
    ...['tool-fs', 'tool-working-directory', 'persistent-bash', 'persistent-pwsh'].map(id => ({ id, disabled: true })),
    { id: 'system-prompt', config: { includeHarnessIdentity: false, includeRuntimeContext: false } },
    { id: 'attachment-local', config: { coserveHome: options.directory } },
    { insert: [{ id: 'rollout-tool-runtime', name: pathToFileURL(join(options.repo, 'Coserve_rollout/src/tool/tool-runtime.ts')).href,
      config: { directory: options.directory, prompt: options.prompt } }] },
  ], null, 2))
  const harness = new DeepSeekHarness({
    profile: 'sdk-minimal', coserveHome: join(options.directory, 'home'), processCwd: options.repo, cwd: workspace,
    patches: [patch], provider: 'deepseek-official', model: options.model, maxTokens: options.maxTokens,
    initializeTimeoutMs: options.startupTimeoutMs, requestTimeoutMs: options.timeoutMs,
    env: { ...options.env, NODE_OPTIONS: `--import ${import.meta.resolve('tsx/esm')}` },
  })
  options.runtimes.add(harness)
  let closing: Promise<void> | undefined
  let sequence = 0
  const close = (): Promise<void> => {
    closing ??= harness.close().finally(() => options.runtimes.delete(harness))
    return closing
  }
  const infer: ToolInference = async (input, callerSignal) => {
    if (closing) throw new ToolEnvironmentError('tool-agent 进程已关闭')
    const signal = AbortSignal.any([callerSignal, AbortSignal.timeout(options.timeoutMs)])
    signal.throwIfAborted()
    let abortedClose: Promise<void> | undefined
    const abort = () => { abortedClose = close(); void abortedClose.catch(error => console.error('tool-agent shutdown failed:', error)) }
    signal.addEventListener('abort', abort, { once: true })
    try {
      const result = await harness.session(`tool-${++sequence}`).run(JSON.stringify(input))
      signal.throwIfAborted()
      if (result.finishReason !== 'completed') throw new ToolEnvironmentError(`tool-agent 未正常结束：${result.finishReason}`)
      return result.finalResponse
    } finally {
      signal.removeEventListener('abort', abort)
      await abortedClose
    }
  }
  return { infer, close }
}

/** Project public text and completed tool results, excluding system content and reasoning.
 * @param agent - Agent that made the current tool call.
 * @returns Public dialogue available to the simulator.
 */
export function publicToolHistory(agent: Agent): JsonValue {
  return agent.session.deriveMessages().flatMap(message => {
    if (message.role !== 'user' && message.role !== 'assistant' && message.role !== 'tool') return []
    if (message.role === 'user' && message.source.kind !== 'user') return []
    const text = message.content.filter(block => block.type === 'text').map(block => block.text).join('\n')
    return text ? [{ role: message.role, text }] : []
  })
}

/** Register only the task's declarations in the worker scope; unrelated tools remain untouched.
 * @param agent - Owner of all registrations.
 * @param config - Task-supplied schemas and optional public system instruction.
 * @param simulator - Per-sample state owner.
 * @returns Disposer to invoke only after worker and descendant calls have drained.
 */
export function registerTaskTools(agent: Agent, config: ToolTaskConfig, simulator: ToolSimulator): () => void {
  for (const tool of config.tools) {
    if (agent.ctx.tools.get(tool.function.name, agent)) throw new ToolEnvironmentError(`模拟工具与现有工具重名：${tool.function.name}；请修改任务 schema，不能覆盖真实工具`)
  }
  const disposers: (() => void)[] = []
  const businessResults = new Map<string, JsonValue>()
  try {
    if (config.systemPrompt) disposers.push(agent.ctx.systemPrompt.section({
      name: 'rollout:task-instructions', order: 1, text: config.systemPrompt, interpolate: false,
    }))
    for (const tool of config.tools) disposers.push(agent.ctx.tools.register({
      ...tool.function,
      output: { schema: {}, render: (_args, value) => [{ type: 'text', text: typeof value === 'string' ? value : JSON.stringify(value) }] },
      async execute(args, exec) {
        const caller = exec.agent ?? agent
        const key = `${caller.id}:${exec.callId}`
        try {
          return await simulator.execute({ id: key, name: exec.name, arguments: z.json().parse(args), history: publicToolHistory(caller) }, exec.signal)
        } catch (error) {
          if (error instanceof MockToolError) businessResults.set(key, error.result)
          throw error
        }
      },
      finalizeContent(exec, result) {
        const key = `${(exec.agent ?? agent).id}:${exec.callId}`
        if (!result.isError || !businessResults.has(key)) return undefined
        const value = businessResults.get(key)!
        businessResults.delete(key)
        return [{ type: 'text', text: typeof value === 'string' ? value : JSON.stringify(value) }]
      },
    }))
  } catch (error) { for (const dispose of disposers.reverse()) dispose(); throw error }
  return () => { for (const dispose of disposers.reverse()) dispose(); businessResults.clear() }
}

/** Bind simulator, private evidence and scoped registrations to one native worker.
 * @param agent - Native worker created by the batch scheduler.
 * @param task - Explicit tool settings validated by the CLI.
 * @param options - SDK launch settings and parent-tree cancellation callback.
 * @returns Health check and cleanup owned by the sample.
 */
export async function installToolAgent(agent: Agent, task: ToolTaskConfig, options: Parameters<typeof openToolInference>[0] & { onFailure: () => void }) {
  task = parseToolTask({ ...task, first_system_prompt: task.systemPrompt })
  const runtime = openToolInference(options)
  const simulator = new ToolSimulator(task, agent.id, runtime.infer, entry => {
    appendFileSync(join(options.directory, 'calls.jsonl'), JSON.stringify(entry) + '\n')
  }, error => {
    writeFileSync(join(options.directory, 'environment-failure.json'), JSON.stringify({ kind: error.kind, message: error.message, cause: String(error.cause ?? '') }, null, 2))
    options.onFailure()
  })
  let dispose: (() => void) | undefined
  try { dispose = registerTaskTools(agent, task, simulator) }
  catch (error) { await runtime.close(); throw error }
  let closing: Promise<void> | undefined
  return {
    assertHealthy: () => simulator.assertHealthy(),
    close(): Promise<void> {
      closing ??= (async () => {
        try {
          const results = await Promise.allSettled([runtime.close(), simulator.drain()])
          for (const result of results) if (result.status === 'rejected') throw result.reason
        } finally {
          dispose?.()
          writeFileSync(join(options.directory, 'state.json'), JSON.stringify(simulator.snapshot(), null, 2))
        }
      })()
      return closing
    },
  }
}

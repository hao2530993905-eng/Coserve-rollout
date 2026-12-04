/** 启动与工程 Agent 配对的用户 Agent，驱动自主多轮对话并记录结果。 */
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { SessionRequestId } from '@deepseek-ai/dsh-api-session-controller/types'
import { brandString } from '@deepseek-ai/dsh-brand'
import { randomUUID } from 'node:crypto'
import { mkdirSync, writeFileSync, appendFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { pathToFileURL } from 'node:url'
import { repositoryRoot as repo } from '../paths.ts'
import { openUserObservation } from './user-observation.ts'
import { DeepSeekHarness } from '../../../packages/sdk/client/src/index.ts'
import { rolloutModelPatch } from '../runtime/model-config.ts'
/** Fill the user persona with this rollout's private task instruction.
 * @param template - User persona containing the literal {instruction} placeholder.
 * @param instruction - Full task assigned to this user.
 * @returns Persona text with all instruction placeholders replaced literally.
 */
export function renderUserPrompt(template: string, instruction: string): string {
  return template.replaceAll('{instruction}', () => instruction)
}

/** Interpret only a standalone stop marker as a conversation control signal.
 * @param text - The native user's final assistant message.
 * @returns A literal message or finish decision; empty output throws.
 */
export function parseUserDecision(text: string): { action: 'send'; message: string } | { action: 'finish'; reason: string } {
  if (!text.trim()) throw new Error('User agent must return a non-empty message or ###STOP###')
  if (text.trim() === '###STOP###') return { action: 'finish', reason: '###STOP###' }
  return { action: 'send', message: text }
}

/** Run an owned input interval through the native controller, including descendant work.
 * @param ctx - Running DSH host.
 * @param agent - Fixed recipient; never selected by model output.
 * @param message - User content to persist through the original prompt API.
 * @param timeoutMs - Maximum duration before cancellation of this Agent and its children.
 * @returns Last answer, interval tool errors and request identity; failures stop dependent work.
 */
export async function nativeExchange(ctx: Context, agent: Agent, message: string, timeoutMs: number) {
  const start = agent.session.seq
  const requestId = brandString<SessionRequestId>(randomUUID())
  let expired = false
  let drain: Promise<void> | undefined
  const timer = setTimeout(() => {
    expired = true
    agent.cancel({ kind: 'user' })
    drain = ctx.subagents.drainDescendants([agent])
    void drain.catch(error => console.error('Paired conversation cancellation failed:', error))
  }, timeoutMs)
  try {
    await ctx.sessionController.prompt({ sessionId: agent.session.id, requestId, mode: 'queue',
      content: [{ type: 'text', text: message }], clientTimeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    }, AbortSignal.timeout(timeoutMs))
    if (expired) {
      agent.cancel({ kind: 'user' })
      await ctx.subagents.drainDescendants([agent])
      await agent.whenIdle()
      throw new Error('Paired conversation timed out during message admission')
    }
    while (true) {
      await agent.whenIdle()
      const seq = agent.session.seq
      const children = await ctx.subagents.waitForTreeWork(agent)
      if (!children && agent.status === 'idle' && agent.session.seq === seq) break
    }
    const events = agent.session.snapshotEvents().filter(event => event.seq > start)
    const end = events.findLast(event => event.type === 'turn/end')
    if (expired || end?.type !== 'turn/end' || end.data.reason.kind !== 'completed') throw new Error(`Paired conversation did not complete: ${expired ? 'timeout' : end?.type === 'turn/end' ? end.data.reason.kind : 'missing turn/end'}`)
    const answer = events.findLast(event => event.type === 'assistant/message')
    const text = answer?.type === 'assistant/message' ? answer.data.message.content.filter(block => block.type === 'text').map(block => block.text).join('') : ''
    const toolErrors = events.filter(event => event.type === 'tool/result' && event.data.message.isError)
    return { requestId, answer: text, toolErrors }
  } finally { clearTimeout(timer); await drain }
}

/** Launch a private native DSH SDK process and bind it to one CoServe worker for its lifetime.
 * @param ctx - Original Web host and native Session services.
 * @param worker - This rollout's CoServe Agent.
 * @param options - Prompt snapshot, resource budgets, logging and shutdown ownership.
 * @returns Pair outcome; reaching the round limit is distinct from user-requested finish.
 */
export async function runUserAgent(ctx: Context, worker: Agent, options: {
  directory: string; workspace: string; prompt: string; task: string; model: string; chatUrl: string; cadUrl: string
  maxTurns: number; maxTokens: number; timeoutMs: number
  runtimes: Set<DeepSeekHarness>; stopped: () => boolean; startupTimeoutMs: number
  fixtureMarker: string
  fixture?: (userId: string) => Promise<{ verify: () => void; dispose: () => void }>
}) {
  const userId = `${worker.session.id}-user`
  const directory = join(options.directory, 'user-agent')
  mkdirSync(directory, { recursive: true })
  const browserDirectory = join(directory, 'browser')
  mkdirSync(browserDirectory, { recursive: true })
  mkdirSync(options.workspace, { recursive: true })
  const prompt = renderUserPrompt(options.prompt, options.task) + `

环境观察与交互：
你有独立的真实浏览器，可以通过原生浏览器工具打开、截图、点击、旋转或缩放你所属的 CoServe/CAD 页面。先用 user_observe 获取本组页面地址、可见消息和待处理请求；需要检查外观、工具图片或附件时自己按需打开页面并截图，不要只凭助手自述判断成果。页面显示预览示例、加载中或构建失败时，不能认定任务完成。需要页面文字和元素时使用 browser_snapshot；导航返回快照文件路径不等于已经读过页面。只操作 user_observe 提供的本组页面，不访问其他任务、私有提示词、隐藏推理或后台内部数据。
可以实际调用工具；不要把工具调用写进最终聊天消息，也不要代替 CoServe 建模或修改工程源码。
输入 phase=interaction 时，CoServe 正在等待你作决定。使用 user_observe 读取问题，通过 user_respond 提交所有待处理答案。权限只针对明确的对象和本次操作决定；信息不足或超出任务需要时拒绝，不无条件授权。这个阶段的最终文字仅作为交互记录，不作为新聊天消息发送。
输入 phase=message 时，最终文字才会原样发送给 CoServe；确认目标完成后只输出 ###STOP###。
`
  const home = join(dirname(options.workspace), 'user-dsh-home')
  const observation = await openUserObservation(worker, { directory, chatUrl: options.chatUrl, cadUrl: options.cadUrl })
  try {
    const patch = join(directory, 'sdk.patch.json')
    writeFileSync(patch, JSON.stringify([
      ...rolloutModelPatch([options.model], options.maxTokens),
      ...['tool-fs', 'tool-working-directory', 'persistent-bash', 'persistent-pwsh'].map(id => ({ id, disabled: true })),
      { id: 'system-prompt', config: { personaPrefix: prompt, includeHarnessIdentity: false, includeRuntimeContext: false } },
      { id: 'attachment-local', config: { coserveHome: directory } },
      { insert: [
        { id: 'user-browser-use', name: pathToFileURL(join(repo, 'packages/browser-use/browser-use/src/index.ts')).href },
        { id: 'user-browser', name: pathToFileURL(join(repo, 'Coserve_rollout/src/user/user-browser.ts')).href, config: { endpoint: observation.url, chatUrl: options.chatUrl, cadUrl: options.cadUrl, directory: browserDirectory } },
        { id: 'rollout-user-runtime', name: pathToFileURL(join(repo, 'Coserve_rollout/src/user/user-runtime.ts')).href,
        config: { directory, marker: options.fixtureMarker } }] },
    ], null, 2))
    const harness = new DeepSeekHarness({
      profile: 'sdk-minimal', coserveHome: home, processCwd: repo, cwd: options.workspace,
      patches: [patch], provider: options.fixtureMarker ? 'user-fixture' : 'deepseek-official',
      model: options.fixtureMarker ? 'fixture' : options.model, maxTokens: options.maxTokens,
      initializeTimeoutMs: options.startupTimeoutMs, requestTimeoutMs: options.timeoutMs,
      env: { ...process.env, NODE_OPTIONS: `--import ${import.meta.resolve('tsx/esm')}` },
    })
    options.runtimes.add(harness)
    let fixture: Awaited<ReturnType<NonNullable<typeof options.fixture>>> | undefined
    try {
      if (options.stopped()) return { state: 'cancelled', reason: 'Batch stopped', completedTurns: 0 }
      await harness.start()
      const user = harness.session(userId)
      writeFileSync(join(directory, 'prompt.txt'), prompt + '\n')
      writeFileSync(join(options.directory, 'pair.json'), JSON.stringify({ workerSessionId: worker.session.id, userSessionId: userId, userWorkspace: options.workspace,
        chatUrl: options.chatUrl, cadUrl: options.cadUrl, browserDirectory, userAttachmentHome: directory,
        userHome: home, userProfile: 'sdk-minimal', userTransport: 'stdio-jsonrpc', maxTurns: options.maxTurns }, null, 2))
      fixture = await options.fixture?.(userId)
      let feedback: Record<string, unknown> = { request: '请生成第一条用户消息。', maximumAssistantTurns: options.maxTurns }
      let completedTurns = 0
      let userTurn = 0
      let outcome: { state: string; reason: string; completedTurns: number } | undefined
      const invokeUser = async (input: Record<string, unknown>) => {
        let timer: ReturnType<typeof setTimeout> | undefined
        const userResult = await Promise.race([
          user.run(JSON.stringify({ ...input, instruction: options.task }), { onNotification: notification => {
            appendFileSync(join(directory, 'notifications.jsonl'), JSON.stringify(notification) + '\n')
          } }),
          new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error('Independent user agent timed out')), options.timeoutMs) }),
        ]).finally(() => clearTimeout(timer))
        if (userResult.finishReason !== 'completed') throw new Error(`Independent user agent ended: ${userResult.finishReason}; ${userResult.finalResponse}; inspect user-agent/events.jsonl`)
        const turnDirectory = join(directory, 'turns', String(++userTurn))
        mkdirSync(turnDirectory, { recursive: true })
        writeFileSync(join(turnDirectory, 'answer.txt'), userResult.finalResponse)
        writeFileSync(join(directory, 'answer.txt'), userResult.finalResponse)
        return userResult
      }
      while (!options.stopped()) {
        const userResult = await invokeUser({ ...feedback, phase: 'message' })
        const decision = parseUserDecision(userResult.finalResponse)
        if (decision.action === 'finish') {
          outcome = { state: 'finished', reason: decision.reason, completedTurns }
          break
        }
        if (completedTurns === options.maxTurns) {
          outcome = { state: 'turn-limit', reason: 'User requested another message after the configured limit', completedTurns }
          break
        }
        if (options.stopped()) break
        const execution = nativeExchange(ctx, worker, decision.message, options.timeoutMs).then(
          result => ({ kind: 'done' as const, result }), error => ({ kind: 'error' as const, error }),
        )
        let result: Awaited<ReturnType<typeof nativeExchange>>
        while (true) {
          const notice = observation.wait()
          const next = await Promise.race([execution, notice.promise.then(() => ({ kind: 'interaction' as const }))]).finally(() => notice.dispose())
          if (next.kind === 'error') throw next.error
          if (next.kind === 'done') { result = next.result; break }
          const waiting = observation.pendingIds()
          await invokeUser({ phase: 'interaction', request: 'CoServe 正在等待用户决策，请使用 user_observe 查看并通过 user_respond 回应。', completedTurns, remainingTurns: options.maxTurns - completedTurns })
          if (observation.pendingIds().some(id => waiting.includes(id))) throw new Error('User agent returned without answering the pending interaction')
        }
        completedTurns++
        appendFileSync(join(options.directory, 'dialogue.jsonl'), JSON.stringify({ turn: completedTurns, userSessionId: userId, workerSessionId: worker.session.id,
          userTurn, ...result, message: decision.message }) + '\n')
        feedback = { assistantReply: result.answer, toolErrors: result.toolErrors.map(event => event.type === 'tool/result' ? event.data.message.content.filter(block => block.type === 'text').map(block => block.text).join('\n') : ''), completedTurns, remainingTurns: options.maxTurns - completedTurns }
      }
      outcome ??= { state: 'cancelled', reason: 'Batch stopped', completedTurns }
      fixture?.verify()
      writeFileSync(join(options.directory, 'pair-status.json'), JSON.stringify(outcome, null, 2))
      return outcome
    } finally {
      try { await harness.close() }
      finally { options.runtimes.delete(harness); fixture?.dispose() }
    }
  } finally { await observation.close() }
}

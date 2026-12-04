/** 提供本组会话的可见消息、待答问题和权限请求，记录用户操作。 */
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { SessionEvent } from '@deepseek-ai/dsh-session'
import type { AskUserQuestionAnswer, AskUserQuestionItem } from '@deepseek-ai/dsh-user-questions'
import { UserQuestionError } from '@deepseek-ai/dsh-user-questions'
import type { ApprovalOutcome } from '@deepseek-ai/dsh-user-approval'
import type {} from '@deepseek-ai/dsh-user-questions'
import type {} from '@deepseek-ai/dsh-user-approval'
import { createServer } from 'node:http'
import { randomUUID } from 'node:crypto'
import { appendFileSync } from 'node:fs'
import { join } from 'node:path'
import { z } from 'zod'

const answerSchema = z.object({ answers: z.array(z.object({ id: z.string(), selected: z.array(z.string()), custom: z.string().optional() })) })
const responseSchema = z.object({ request_id: z.string(), answers: answerSchema.shape.answers.optional(), decision: z.enum(['allowed-once', 'rejected', 'cancelled']).optional() })

/** Project message content without exposing reasoning, system inputs or private runtime state.
 * @param events - Native events belonging to the fixed worker.
 * @param after - Last event sequence already observed.
 * @returns User/assistant text and tool card content; images are viewed through the browser.
 */
export function visibleMessages(events: readonly SessionEvent[], after: number): {
  seq: number; type: string; tool?: string; arguments?: string; content?: string; imagesAvailableInPage?: boolean
}[] {
  return events.filter(event => event.seq > after).flatMap<{ seq: number; type: string; tool?: string; arguments?: string; content?: string; imagesAvailableInPage?: boolean }>(event => {
    if (event.type !== 'assistant/message' && event.type !== 'user/message' && event.type !== 'tool/result' && event.type !== 'tool/call') return []
    if (event.type === 'user/message' && event.data.source.kind !== 'user') return []
    if (event.type === 'tool/call') return [{ seq: event.seq, type: event.type, tool: event.data.name, arguments: event.data.arguments }]
    const message = event.type === 'user/message' ? event.data : event.data.message
    return [{ seq: event.seq, type: event.type,
      content: message.content.filter(block => block.type === 'text').map(block => block.text).join('\n'),
      imagesAvailableInPage: message.content.some(block => block.type === 'image'),
    }]
  })
}

type Pending = {
  view: { id: string; kind: 'question'; questions: AskUserQuestionItem[] } | { id: string; kind: 'approval'; toolName: string; reason: string }
  respond(value: z.infer<typeof responseSchema>): void
  cancel(): void
}

/** Bind a private observation endpoint and answerers to one worker.
 * @param worker - Sole CoServe recipient, including its native scoped answerer services.
 * @param options - User-facing page locations and observation log directory.
 * @returns Endpoint for the independent SDK, pending-request notifications and awaited cleanup.
 */
export async function openUserObservation(worker: Agent, options: { directory: string; chatUrl: string; cadUrl: string }) {
  const pending = new Map<string, Pending>()
  const listeners = new Set<() => void>()
  const prefix = `/${randomUUID()}`
  let closed = false
  const notify = () => { for (const listener of listeners) listener() }
  const log = (action: string, value: unknown) => appendFileSync(join(options.directory, 'observations.jsonl'), JSON.stringify({ time: Date.now(), action, value }) + '\n')
  const state = (after = -1) => ({ workerSessionId: worker.id, status: worker.status, chatUrl: options.chatUrl, cadUrl: options.cadUrl,
    lastSeq: worker.session.seq, pending: [...pending.values()].map(item => item.view), messages: visibleMessages(worker.session.snapshotEvents(), after) })
  function claim<T>(view: Pending['view'], signal: AbortSignal | undefined, decode: (value: z.infer<typeof responseSchema>) => T, cancelled: () => T | Promise<T>): Promise<T> {
    if (closed || signal?.aborted) return Promise.resolve(cancelled())
    const result = Promise.withResolvers<T>()
    let settled = false
    const cancel = () => { if (settled) return; settled = true; result.resolve(cancelled()) }
    pending.set(view.id, { view, cancel, respond(value) {
      if (settled) throw new Error('The decision request is no longer pending in this rollout')
      const answer = decode(value)
      log('decision', { request: view, answer })
      settled = true
      result.resolve(answer)
    } })
    signal?.addEventListener('abort', cancel, { once: true })
    log('request', view)
    notify()
    return result.promise.finally(() => { signal?.removeEventListener('abort', cancel); pending.delete(view.id); notify() })
  }
  const disposers = [
    worker.ctx.on('user-questions/request', (request, next) => {
      if (request.agent !== worker) return next()
      return claim<AskUserQuestionAnswer>({ id: randomUUID(), kind: 'question', questions: request.questions }, request.signal, value => {
        const answer = answerSchema.parse(value)
        if (answer.answers.length !== request.questions.length || new Set(answer.answers.map(row => row.id)).size !== request.questions.length) throw new Error('Answer each requested question exactly once')
        for (const question of request.questions) {
          const row = answer.answers.find(item => item.id === question.id)
          if (!row || new Set(row.selected).size !== row.selected.length || row.selected.some(label => !question.options?.some(option => option.label === label))) throw new Error('Answer contains an unknown question, option or duplicate choice')
          if (!question.multiSelect && row.selected.length + (row.custom ? 1 : 0) > 1) throw new Error('This question accepts one answer')
          if (row.selected.length === 0 && !row.custom?.trim()) throw new Error('An answer must select an option or provide text')
          if (question.intent?.kind === 'approval' && row.custom) throw new Error('Approval choices do not accept free text')
          if (question.intent?.kind === 'approval' && question.intent.always && row.selected.includes(question.intent.always)) throw new Error('User agent may grant only this operation, not permanent permission')
        }
        return { answers: answer.answers.map(row => ({ id: row.id, selected: row.selected, ...(row.custom === undefined ? {} : { custom: row.custom }) })) }
      }, () => Promise.reject(new UserQuestionError('User observation closed or question cancelled before an answer', 'ASK_ABORTED')))
    }, { prepend: true }),
    worker.ctx.on('approval/request', (request, next) => {
      if (request.agent !== worker) return next()
      return claim<ApprovalOutcome>({ id: randomUUID(), kind: 'approval', toolName: request.toolName, reason: request.reason ?? '' }, request.signal,
        value => { if (!value.decision) throw new Error('Approval requires an explicit decision'); return value.decision }, () => 'cancelled')
    }, { prepend: true }),
  ]
  const server = createServer((request, response) => {
    void (async () => {
      const url = new URL(request.url ?? '/', 'http://127.0.0.1')
      if (closed || !url.pathname.startsWith(`${prefix}/`)) { response.writeHead(404).end(); return }
      response.setHeader('Content-Type', 'application/json')
      if (request.method === 'GET' && url.pathname === `${prefix}/observe`) {
        const after = Number(url.searchParams.get('after') ?? -1)
        if (!Number.isSafeInteger(after) || after < -1) throw new Error('after must be an event sequence or -1')
        const value = state(after)
        log('observe', value)
        response.end(JSON.stringify(value))
      } else if (request.method === 'POST' && url.pathname === `${prefix}/respond`) {
        let body = ''
        for await (const chunk of request) { body += String(chunk); if (body.length > 65536) throw new Error('Response exceeds 64 KiB') }
        const value = responseSchema.parse(JSON.parse(body))
        const item = pending.get(value.request_id)
        if (!item) throw new Error('The decision request is no longer pending in this rollout')
        item.respond(value)
        response.end(JSON.stringify({ accepted: true }))
      } else response.writeHead(404).end()
    })().catch(error => { if (!response.writableEnded) response.writeHead(400).end(JSON.stringify({ error: error instanceof Error ? error.message : String(error) })) })
  })
  try { await new Promise<void>((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) }) }
  catch (error) { disposers.forEach(dispose => dispose()); throw error }
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('User observation server has no TCP address')
  return {
    url: `http://127.0.0.1:${address.port}${prefix}`,
    pendingIds: () => [...pending.keys()],
    wait() {
      const change = Promise.withResolvers<void>()
      const listener = () => { if (pending.size > 0 || closed) change.resolve() }
      listeners.add(listener)
      listener()
      return { promise: change.promise, dispose: () => listeners.delete(listener) }
    },
    async close() {
      closed = true
      for (const item of pending.values()) item.cancel()
      disposers.forEach(dispose => dispose())
      notify()
      server.closeAllConnections()
      await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()))
    },
  }
}

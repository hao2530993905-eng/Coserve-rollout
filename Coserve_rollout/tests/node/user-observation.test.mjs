/** 验证用户可见消息、提问应答和权限操作的范围与记录。 */
import assert from 'node:assert/strict'
import { mkdtemp, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { openUserObservation, visibleMessages } from '../../src/user/user-observation.ts'

test('observations omit system inputs, reasoning and internal injected messages', () => {
  const events = [
    { seq: 0, type: 'system/message', data: { content: 'SECRET_SYSTEM' } },
    { seq: 1, type: 'user/message', data: { source: { kind: 'user' }, content: [{ type: 'text', text: 'Make a box' }] } },
    { seq: 2, type: 'user/message', data: { source: { kind: 'runtime-context' }, content: [{ type: 'text', text: 'SECRET_CONTEXT' }] } },
    { seq: 3, type: 'assistant/message', data: { message: { content: [{ type: 'reasoning', text: 'SECRET_REASONING' }, { type: 'text', text: 'Building' }] } } },
    { seq: 4, type: 'tool/call', data: { name: 'cad_workbench', arguments: '{"action":"state"}' } },
    { seq: 5, type: 'tool/result', data: { message: { content: [{ type: 'text', text: 'Visible result' }, { type: 'image', attachment: 'SECRET_IMAGE_REF' }] } } },
  ]
  const messages = visibleMessages(events, -1)
  assert.equal(messages.length, 4)
  assert.doesNotMatch(JSON.stringify(messages), /SECRET_/)
  assert.equal(messages.at(-1).imagesAvailableInPage, true)
  assert.deepEqual(visibleMessages(events, 4), [messages.at(-1)])
})

test('pending questions reject cross-pair and invalid replies, and cancellation releases the wait', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'coserve-observation-'))
  t.after(() => rm(directory, { recursive: true, force: true }))
  async function create(id) {
    const handlers = new Map()
    const worker = { id, status: 'running', session: { seq: 0, snapshotEvents: () => [] },
      ctx: { on(name, listener) { handlers.set(name, listener); return () => handlers.delete(name) } } }
    const bridge = await openUserObservation(worker, { directory, chatUrl: 'http://localhost/chat', cadUrl: 'http://localhost/cad' })
    let closure
    const close = () => closure ??= bridge.close()
    t.after(close)
    return { worker, handlers, bridge, close }
  }
  const a = await create('a')
  const b = await create('b')
  const next = () => { throw new Error('Paired request must be claimed') }
  const questions = [{ id: 'size', question: 'Choose size', options: [{ label: 'Small' }, { label: 'Large' }] }]
  const notice = a.bridge.wait()
  t.after(() => notice.dispose())
  const result = a.handlers.get('user-questions/request')({ agent: a.worker, questions }, next)
  await notice.promise
  const observation = await (await fetch(`${a.bridge.url}/observe`)).json()
  assert.equal(observation.pending.length, 1)
  const request_id = observation.pending[0].id
  const answer = { request_id, answers: [{ id: 'size', selected: ['Small'] }] }
  const send = (bridge, body) => fetch(`${bridge.url}/respond`, { method: 'POST', body: JSON.stringify(body) })
  assert.equal((await send(b.bridge, answer)).status, 400)
  assert.equal((await send(a.bridge, { ...answer, answers: [{ id: 'size', selected: ['Not offered'] }] })).status, 400)
  assert.equal(a.bridge.pendingIds().length, 1)
  assert.equal((await send(a.bridge, answer)).status, 200)
  assert.deepEqual(await result, { answers: answer.answers })
  assert.equal(a.bridge.pendingIds().length, 0)

  const controller = new AbortController()
  const cancelled = a.handlers.get('user-questions/request')({ agent: a.worker, questions, signal: controller.signal }, next)
  const rejected = assert.rejects(cancelled, error => error.code === 'ASK_ABORTED')
  controller.abort()
  await rejected
  assert.equal(a.bridge.pendingIds().length, 0)

  const permission = a.handlers.get('user-questions/request')({ agent: a.worker, questions: [{
    id: 'permission', question: 'Grant access?', detail: 'One fixture directory only',
    options: [{ label: 'Allow once' }, { label: 'Reject' }, { label: 'Always allow' }],
    intent: { kind: 'approval', approve: 'Allow once', reject: 'Reject', always: 'Always allow' },
  }] }, next)
  const permissionId = a.bridge.pendingIds()[0]
  const grant = label => ({ request_id: permissionId, answers: [{ id: 'permission', selected: [label] }] })
  assert.equal((await send(a.bridge, grant('Always allow'))).status, 400)
  assert.equal((await send(a.bridge, grant('Allow once'))).status, 200)
  assert.deepEqual(await permission, { answers: [{ id: 'permission', selected: ['Allow once'] }] })
  let delegated = false
  await a.handlers.get('user-questions/request')({ agent: b.worker, questions }, async () => { delegated = true; return { answers: [] } })
  assert.equal(delegated, true)

  const closing = new AbortController()
  const unfinished = a.handlers.get('user-questions/request')({ agent: a.worker, questions, signal: closing.signal }, next)
  const aborted = assert.rejects(unfinished, error => error.code === 'ASK_ABORTED')
  closing.abort()
  await a.close()
  await aborted
})

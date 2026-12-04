/** 验证并发优化驱动的请求与取消互不干扰。 */
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { OptimizationDriver } from '../../../packages/client/ui-castudio/src/optimization-driver.ts'

function fixture(workerId) {
  let phase = 'awaiting_proposal'
  let signal
  const proposal = Promise.withResolvers()
  const started = Promise.withResolvers()
  const submissions = []
  const task = { id: 'same-task-id', projectId: 'same-project-id', workspacePath: workerId, revision: 1 }
  const request = async (path, body) => {
    if (path.endsWith('/driver')) return { available: true }
    if (path.endsWith('/pending')) return phase === 'awaiting_proposal' ? [{ ...task, phase }] : []
    if (path.endsWith('/claim')) {
      phase = 'claimed'
      return { task: { ...task, phase }, proposal: { token: workerId, attempt: 1, prompt: 'fixture' } }
    }
    if (path.endsWith('/proposal')) { submissions.push(body); phase = 'building' }
    return { ...task, phase }
  }
  const runtime = {
    openSession: async () => `session-${workerId}`,
    propose: async (_task, _session, _prompt, cancellation) => {
      signal = cancellation
      started.resolve()
      return proposal.promise
    },
  }
  return {
    driver: new OptimizationDriver(request, runtime, { workerId, proposalTimeoutMs: 5000 }),
    proposal, started, submissions,
    get signal() { return signal },
    cancel() { phase = 'cancelled' },
  }
}

test('independent optimization drivers overlap and cancellation does not cross backend routes', { timeout: 10000 }, async () => {
  const a = fixture('worker-a')
  const b = fixture('worker-b')
  try {
    await Promise.all([a.driver.tick(), b.driver.tick()])
    await Promise.all([a.started.promise, b.started.promise])
    assert.equal(a.signal.aborted, false)
    assert.equal(b.signal.aborted, false)
    a.cancel()
    await a.driver.tick()
    assert.equal(a.signal.aborted, true)
    assert.equal(b.signal.aborted, false)
    a.proposal.resolve({ code: 'late-a', rationale: '', changes: [], childId: 'a' })
    b.proposal.resolve({ code: 'candidate-b', rationale: '', changes: [], childId: 'b' })
    await Promise.all([a.driver.drain(), b.driver.drain()])
    assert.deepEqual(a.submissions, [])
    assert.equal(b.submissions.length, 1)
    assert.equal(b.submissions[0].code, 'candidate-b')
    assert.equal(b.submissions[0].token, 'worker-b')
    assert.equal(b.submissions[0].sessionId, 'session-worker-b')
  } finally {
    a.proposal.resolve({ code: 'cleanup', rationale: '', changes: [], childId: 'a' })
    b.proposal.resolve({ code: 'cleanup', rationale: '', changes: [], childId: 'b' })
    await Promise.all([a.driver.dispose(), b.driver.dispose()])
  }
})

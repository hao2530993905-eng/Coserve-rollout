/** 为配对用户 Agent 提供确定性的对话、权限和工具检查场景。 */
import assert from 'node:assert/strict'
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import { SessionId } from '@deepseek-ai/dsh-session/types'
import type { GenerateOptions } from '@deepseek-ai/dsh-llm'
import { defineTool } from '@deepseek-ai/dsh-tools'
import { readFileSync, writeFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { MockAdapter, textResponse, toolCallResponse } from '../../../packages/core/agent-loop/tests/mock-adapter.ts'

/** Rendezvous after SDK initialization; verify process, message and CAD separation.
 * @param ctx - CoServe host, which must not contain the user Sessions.
 * @param userId - Private Session in the separate SDK process.
 * @param worker - Fixed CoServe recipient.
 * @param marker - Unique test task marker.
 * @param project - Expected CAD project.
 * @param directory - Per-pair evidence directory.
 * @returns Verification and native fixture cleanup.
 */
export async function preparePairCheck(ctx: Context, userId: string, worker: Agent, marker: string, project: string, directory: string) {
  const runtime = JSON.parse(readFileSync(join(directory, 'user-agent/runtime.json'), 'utf8'))
  assert.equal(runtime.profile, 'sdk-minimal')
  assert.equal(runtime.webLoaded, false)
  assert.equal(runtime.cadToolLoaded, false)
  assert.notEqual(runtime.pid, process.pid)
  assert.equal(ctx.agents.get(SessionId(userId)), undefined)
  const response = await fetch(`${process.env.COSERVE_CHECK_COORDINATOR}/users`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ marker, pid: runtime.pid }), signal: AbortSignal.timeout(120000),
  })
  if (!response.ok) throw new Error(`User process rendezvous failed: ${await response.text()}`)
  const pids: unknown = await response.json()
  assert(Array.isArray(pids) && pids.length === 2 && pids.every(pid => typeof pid === 'number'))
  const other = marker === 'PAIR_A' ? 'PAIR_B' : 'PAIR_A'
  const provider = `fixture-worker-${worker.id}`
  class CatalogAdapter extends MockAdapter {
    override providerInfo(id: string) { return { id, name: 'Pair fixture' } }
    override listModels() { return Promise.resolve([{ provider, id: 'fixture', name: 'Fixture' }]) }
  }
  const approvalTool = `pair_request_approval_${marker}`
  let cadObserved = 0
  const adapter = new CatalogAdapter([1, 2].flatMap(round => [
    (options: GenerateOptions) => {
      assert.doesNotMatch(JSON.stringify(options.messages), new RegExp(other))
      assert.doesNotMatch(JSON.stringify(options.messages), /maximumAssistantTurns/)
      assert.doesNotMatch(JSON.stringify(options.messages), /PRIVATE_QUESTION_NOTE|PRIVATE_APPROVAL_NOTE/)
      assert.match(JSON.stringify(options.messages), new RegExp(marker))
      return round === 1
        ? toolCallResponse('question', 'ask_user_question', { questions: [{ id: 'size', question: `${marker}: choose the size`, options: [{ label: `${marker}_CHOICE` }, { label: 'Other size' }] }] })
        : toolCallResponse('approval', approvalTool, {})
    },
    (options: GenerateOptions) => {
      assert.match(JSON.stringify(options.messages.at(-1)), round === 1 ? new RegExp(`${marker}_CHOICE`) : new RegExp(marker === 'PAIR_A' ? 'allowed-once' : 'rejected'))
      return toolCallResponse(`state-${round}`, 'cad_workbench', { action: 'state' })
    },
    (options: GenerateOptions) => {
      assert.match(JSON.stringify(options.messages), new RegExp(project))
      cadObserved++
      return textResponse(`${marker}_RESULT_${round}`)
    },
  ]))
  const unregisterTool = ctx.tools.register(defineTool({
    name: approvalTool, description: 'Keyless fixture: request one harmless user decision without performing an operation.', parameters: {},
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
    async execute(_args, exec) {
      assert.equal(exec.agent, worker)
      return await ctx.approval.request({ agent: worker, toolName: approvalTool, callId: exec.callId, reason: `${marker}: fixture only, no side effects`, signal: exec.signal })
    },
  }))
  ctx.approval.setPolicy(worker, 'ask')
  const dispose = ctx.llm.registerAdapter([provider], adapter)
  try { await ctx.sessionController.selectModel({ sessionId: worker.id, provider, model: 'fixture' }) }
  catch (error) { unregisterTool(); dispose(); throw error }
  return { dispose() { unregisterTool(); dispose() }, verify() {
    assert.equal(new Set(pids).size, 2)
    assert.equal(adapter.requests.length, 6)
    assert.equal(cadObserved, 2)
    assert.equal(ctx.agents.get(SessionId(userId)), undefined)
    assert.equal(ctx.sessions.get(SessionId(userId)), undefined)
    const userEvents = readFileSync(join(directory, 'user-agent/events.jsonl'), 'utf8')
    assert.doesNotMatch(userEvents, new RegExp(other))
    assert.match(userEvents, /maximumAssistantTurns/)
    assert.match(userEvents, /PRIVATE_QUESTION_NOTE/)
    assert.match(userEvents, /PRIVATE_APPROVAL_NOTE/)
    const observations = readFileSync(join(directory, 'user-agent/observations.jsonl'), 'utf8')
    assert.doesNotMatch(observations, new RegExp(other))
    assert.match(observations, /"kind":"question"/)
    assert.match(observations, /"kind":"approval"/)
    const native = readFileSync(join(directory, 'events.jsonl'), 'utf8')
    assert.doesNotMatch(native, /PRIVATE_QUESTION_NOTE|PRIVATE_APPROVAL_NOTE/)
    assert.match(native, /"type":"approval\/decided"/)
    assert.equal(readdirSync(join(directory, 'user-agent/browser')).filter(name => name.endsWith('.png')).length, 2)
    writeFileSync(join(directory, 'user-agent-check.json'), JSON.stringify({ passed: true, marker, userSession: userId, workerSession: worker.id,
      userPid: runtime.pid, coservePid: process.pid, independentUserProcesses: pids,
      userAbsentFromCoserve: true, profile: runtime.profile, webLoadedInUser: false, cadLoadedInUser: false,
      project, assistantTurns: 2, userBrowserScreenshotsInModelInput: 2, nativeQuestionsAnswered: true,
      approvalDecision: marker === 'PAIR_A' ? 'allowed-once' : 'rejected', privateInteractionNotesNotForwarded: true, paidModelRequests: 0 }, null, 2))
  } }
}

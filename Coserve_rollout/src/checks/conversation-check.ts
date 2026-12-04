/** 使用模拟模型检查多轮消息投递、会话记录和取消行为。 */
import assert from 'node:assert/strict'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { SessionRequestId } from '@deepseek-ai/dsh-api-session-controller/types'
import { brandString } from '@deepseek-ai/dsh-brand'
import { MockAdapter, textResponse, toolCallResponse } from '../../../packages/core/agent-loop/tests/mock-adapter.ts'

/** Install a zero-inference fixture for two scheduled messages and a later native follow-up.
 * @param ctx - Original Web host.
 * @param agent - Existing sample Session owner.
 * @param origin - Sample-owned CAD origin.
 * @param project - Expected CAD project.
 * @param directory - Verification output directory.
 * @returns Verification and adapter cleanup functions.
 */
export async function prepareConversationCheck(ctx: Context, agent: Agent, origin: string, project: string, directory: string) {
  const provider = `conversation-check-${agent.id}`
  let projectObserved = false
  class ConversationAdapter extends MockAdapter {
    override providerInfo(id: string) { return { id, name: 'Conversation fixture' } }
    override listModels() { return Promise.resolve([{ provider, id: 'fixture', name: 'Fixture' }]) }
  }
  const adapter = new ConversationAdapter([
    textResponse('FIRST_REPLY'),
    options => {
      assert.match(JSON.stringify(options.messages), /FIRST_MARKER/)
      assert.match(JSON.stringify(options.messages), /FIRST_REPLY/)
      return textResponse('SECOND_REPLY')
    },
    options => {
      assert.match(JSON.stringify(options.messages), /SECOND_REPLY/)
      return toolCallResponse('retained-cad-state', 'cad_workbench', { action: 'state' })
    },
    options => {
      assert.match(JSON.stringify(options.messages), new RegExp(project))
      projectObserved = true
      return textResponse('FOLLOWUP_REPLY')
    },
  ])
  const dispose = ctx.llm.registerAdapter([provider], adapter)
  try {
    await ctx.sessionController.selectModel({ sessionId: agent.session.id, provider, model: 'fixture' })
  } catch (error) {
    dispose()
    throw error
  }
  return { dispose, async verify() {
    assert.equal(adapter.requests.length, 2)
    const response = await fetch(`${origin}/api/projects`, { signal: AbortSignal.timeout(10000) })
    assert.equal(response.status, 200)
    await ctx.sessionController.prompt({ sessionId: agent.session.id, requestId: brandString<SessionRequestId>(randomUUID()),
      mode: 'queue', content: [{ type: 'text', text: 'Inspect this same CAD project in a later follow-up.' }], clientTimeZone: 'UTC',
    }, AbortSignal.timeout(30000))
    await agent.whenIdle()
    assert.equal(adapter.requests.length, 4)
    assert.equal(projectObserved, true)
    writeFileSync(join(directory, 'conversation-check.json'), JSON.stringify({ passed: true, sessionId: agent.session.id,
      scheduledMessages: 2, followupMessages: 1, contextRetained: true, cadProject: project, modelRequests: 0 }, null, 2))
  } }
}

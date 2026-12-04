/** 检查子 Agent 的工程执行、项目归属和视口访问。 */
import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { SubagentActivation } from '@deepseek-ai/dsh-subagent'
import { MockAdapter, textResponse, toolCallResponse } from '../../../packages/core/agent-loop/tests/mock-adapter.ts'
import { shellTool, shellQuote } from '../runtime/shell-command.ts'
import type { Browser } from 'playwright'
import type { GenerateOptions, StreamChunk } from '@deepseek-ai/dsh-llm'
import { openStudioViewport, type StudioViewport } from '../engineering/viewport.ts'

/** Check spawned/forked children against their parent's real CAD backend.
 * @param ctx - Running original Web profile.
 * @param parent - Sample's scoped Agent.
 * @param workspace - Expected inherited working directory.
 * @param project - Expected CAD project identifier.
 * @param browser - Batch browser used to open the child's native CAD instance.
 * @param workbenchUrl - Parent project URL; each child uses its own client identifier.
 * @returns Routing, file and cancellation evidence; throws on any failed assertion.
 */
export async function verifySubagents(ctx: Context, parent: Agent, workspace: string, project: string, browser: Browser, workbenchUrl: string) {
  const rows = []
  for (const provider of ['spawn', 'fork']) {
    const route = `check-${parent.id}-${provider}`
    const file = `child-${provider}.txt`
    const viewportReady = Promise.withResolvers<void>()
    class ViewportAdapter extends MockAdapter {
      override async *stream(options: GenerateOptions): AsyncIterable<StreamChunk> {
        await viewportReady.promise
        yield* super.stream(options)
      }
    }
    const adapter = new ViewportAdapter([
      toolCallResponse('cad-state', 'cad_workbench', { action: 'state' }),
      toolCallResponse('workspace-write', shellTool, { description: 'Write the child workspace isolation marker', command: process.platform === 'win32'
        ? `Set-Content -LiteralPath ${shellQuote(file)} -Value ${shellQuote(project)}; (Get-Location).Path`
        : `printf '%s\\n' ${shellQuote(project)} > ${shellQuote(file)} && pwd` }),
      textResponse('CHECK_OK'),
    ])
    const unregister = ctx.llm.registerAdapter([route], adapter)
    let child: SubagentActivation | undefined
    let viewport: StudioViewport | undefined
    try {
      child = await ctx.subagents.startActivation({ provider, parent, delivery: 'caller', label: `${provider} isolation check`,
        signal: AbortSignal.timeout(60000), agentOptions: { provider: route, model: 'fixture' },
        prompt: [{ type: 'text', text: 'Run the prepared tool checks.' }],
      })
      const url = new URL(workbenchUrl)
      url.searchParams.set('client', String(child.childId))
      viewport = await openStudioViewport(browser, url.href, project)
      viewportReady.resolve()
      const agent = ctx.agents.get(child.childId)
      assert(agent)
      const result = await child.result
      assert.equal(result.stopReason, 'completed', JSON.stringify(result))
      assert.equal(agent.session.header.cwd, workspace)
      const events = agent.session.snapshotEvents()
      const state = events.find(event => event.type === 'tool/result' && event.data.message.toolCallId === 'cad-state')
      assert(state?.type === 'tool/result' && !state.data.message.isError, JSON.stringify(state))
      assert(JSON.stringify(state.data.message.content).includes(project), 'child must use its own parent CAD project')
      assert.equal((await readFile(join(workspace, file), 'utf8')).trim(), project)
      rows.push({ provider, childId: child.childId, cwd: agent.session.header.cwd, project, file, fixtureRequests: adapter.requests.length })
    } finally {
      viewportReady.resolve()
      try { await child?.dispose() }
      finally { try { await viewport?.close() } finally { unregister() } }
    }
  }
  const hanging = [new MockAdapter(['hang']), new MockAdapter(['hang'])]
  const registrations = hanging.map((adapter, i) => ctx.llm.registerAdapter([`cancel-${parent.id}-${i}`], adapter))
  const children: SubagentActivation[] = []
  try {
    for (let i = 0; i < 2; i++) children.push(await ctx.subagents.startActivation({ provider: 'spawn', parent, delivery: 'caller',
      label: `Cancellation check ${i}`, signal: AbortSignal.timeout(60000),
      agentOptions: { provider: `cancel-${parent.id}-${i}`, model: 'fixture' }, prompt: [{ type: 'text', text: 'Wait for cancellation.' }],
    }))
    const signal = AbortSignal.timeout(15000)
    while (hanging.some(adapter => adapter.requests.length === 0)) await delay(20, undefined, { signal })
    await children[0]!.dispose()
    assert.equal((await children[0]!.result).stopReason, 'aborted')
    assert.equal(hanging[1]!.requests[0]!.signal?.aborted, false, 'cancelling one child must leave the sibling running')
    assert.equal(ctx.agents.get(children[1]!.childId)?.status, 'running')
    await children[1]!.dispose()
    assert.equal((await children[1]!.result).stopReason, 'aborted')
    return { passed: true, modelApiCalls: 0, children: rows, siblingCancellationIsolated: true }
  } finally {
    await Promise.all(children.map(child => child.dispose()))
    registrations.forEach(unregister => unregister())
  }
}

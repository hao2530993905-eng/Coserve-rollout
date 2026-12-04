/** 为用户 Agent 注册观察、交互应答工具和检查模式使用的模拟模型。 */
import type { Context } from '@deepseek-ai/cordis'
import { appendFileSync, mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import assert from 'node:assert/strict'
import z from '@deepseek-ai/schemastery'
import type {} from '@deepseek-ai/dsh-llm'
import type { GenerateOptions } from '@deepseek-ai/dsh-llm'

/** Standalone SDK-side plugin identity. */
export const name = 'rollout-user-runtime'
/** The standalone profile supplies native model and Session services. */
export const inject = ['llm', 'sessions', 'tools']
/** Per-process log directory and optional zero-inference fixture. */
export const Config = z.object({ directory: z.string(), marker: z.string() })

/** Persist private native events without registering any Session in the CoServe host.
 * @param ctx - Standalone sdk-minimal context.
 * @param config - Private output location; marker is empty in real runs.
 */
export async function apply(ctx: Context, config: { directory: string; marker: string }) {
  mkdirSync(config.directory, { recursive: true })
  writeFileSync(join(config.directory, 'runtime.json'), JSON.stringify({ pid: process.pid, parentPid: process.ppid,
    profile: 'sdk-minimal', home: process.env.COSERVE_HOME, webLoaded: !!ctx.get('webApp'), cadToolLoaded: !!ctx.tools.get('cad_workbench') }, null, 2))
  ctx.on('agent/created', ({ agent }) => {
    const tools = ctx.tools.schemas(agent).map(tool => tool.name)
    writeFileSync(join(config.directory, 'tools.json'), JSON.stringify({ browserProviderLoaded: !!ctx.get('browserUse'), tools }, null, 2))
    if (!['user_observe', 'user_respond'].every(name => tools.includes(name)) || !tools.some(name => name.endsWith('__browser_take_screenshot'))) {
      throw new Error('User observation/browser plugin did not activate; inspect user-agent/tools.json and SDK startup diagnostics')
    }
  })
  ctx.on('session/event', (session, event) => {
    writeFileSync(join(config.directory, 'header.json'), JSON.stringify(session.header, null, 2))
    appendFileSync(join(config.directory, 'events.jsonl'), JSON.stringify(event) + '\n')
  })
  if (!config.marker) return
  const { MockAdapter, textResponse, toolCallResponse } = await import('../../../packages/core/agent-loop/tests/mock-adapter.ts')
  const { z: parser } = await import('zod')
  const marker = config.marker
  const other = marker === 'PAIR_A' ? 'PAIR_B' : 'PAIR_A'
  const observationSchema = parser.object({ workerSessionId: parser.string(), chatUrl: parser.string(), cadUrl: parser.string(),
    pending: parser.array(parser.object({ id: parser.string(), kind: parser.enum(['question', 'approval']), questions: parser.array(parser.object({ id: parser.string() })).optional() })) })
  let pages: { chatUrl: string; cadUrl: string } | undefined
  const check = (options: GenerateOptions) => {
    assert.doesNotMatch(JSON.stringify(options.messages), new RegExp(other))
    assert(options.tools)
    assert(options.tools.some(tool => tool.name === 'user_observe'))
    assert(options.tools.some(tool => tool.name === 'user_respond'))
    assert(!options.tools.some(tool => tool.name === 'cad_workbench'))
  }
  const lastText = (options: GenerateOptions) => {
    const message = options.messages.at(-1)
    assert(message?.role === 'tool')
    return message.content.filter(block => block.type === 'text').map(block => block.text).join('\n')
  }
  const observe = (options: GenerateOptions) => {
    check(options)
    return toolCallResponse('observe', 'user_observe', {})
  }
  const browse = (options: GenerateOptions, name: string, args: object) => {
    check(options)
    const tool = options.tools?.find(tool => tool.name.endsWith(`__${name}`))
    assert(tool, `Original browser tool ${name} must be available`)
    return toolCallResponse(name, tool.name, args)
  }
  const screenshot = (options: GenerateOptions) => {
    assert.doesNotMatch(lastText(options), /Error:|image unavailable|ERR_/)
    assert.match(lastText(options), /button|heading|generic|ref=/, 'Explicit native snapshot must return page text, not only a file path')
    return browse(options, 'browser_take_screenshot', { type: 'png', scale: 'css' })
  }
  const assertImage = (options: GenerateOptions) => {
    check(options)
    assert(options.messages.at(-1)?.content.some(block => block.type === 'image'), 'Real browser image must reach the next model request')
  }
  const respond = (options: GenerateOptions, kind: 'question' | 'approval') => {
    const observation = observationSchema.parse(JSON.parse(lastText(options)))
    assert.equal(observation.pending.length, 1)
    const request = observation.pending[0]!
    assert.equal(request.kind, kind)
    return toolCallResponse('respond', 'user_respond', { request_id: request.id, ...(kind === 'approval'
      ? { decision: marker === 'PAIR_A' ? 'allowed-once' : 'rejected' }
      : { answers: [{ id: request.questions?.[0]?.id, selected: [`${marker}_CHOICE`] }] }) })
  }
  class VisualFixture extends MockAdapter {
    override async resolveModel(provider: string, model: string) {
      return { ...await super.resolveModel(provider, model), inputModalities: ['text', 'image'] as const }
    }
  }
  const adapter = new VisualFixture([
    observe,
    options => {
      const observation = observationSchema.parse(JSON.parse(lastText(options)))
      pages = observation
      assert.equal(observation.pending.length, 0)
      return browse(options, 'browser_navigate', { url: observation.chatUrl })
    },
    options => browse(options, 'browser_snapshot', {}),
    screenshot,
    options => {
      assertImage(options)
      return textResponse(`${marker} first request`)
    },
    observe,
    options => respond(options, 'question'),
    options => {
      assert.match(lastText(options), /"accepted":true/)
      return textResponse(`${marker}_PRIVATE_QUESTION_NOTE`)
    },
    observe,
    options => {
      assert.match(JSON.stringify(options.messages), new RegExp(`${marker}_RESULT_1`))
      const observation = observationSchema.parse(JSON.parse(lastText(options)))
      assert.equal(observation.cadUrl, pages?.cadUrl)
      return browse(options, 'browser_navigate', { url: observation.cadUrl })
    },
    options => browse(options, 'browser_snapshot', {}),
    screenshot,
    options => {
      assertImage(options)
      return textResponse(`${marker} follow-up`)
    },
    observe,
    options => respond(options, 'approval'),
    options => {
      assert.match(lastText(options), /"accepted":true/)
      return textResponse(`${marker}_PRIVATE_APPROVAL_NOTE`)
    },
    options => {
      check(options)
      assert.match(JSON.stringify(options.messages), new RegExp(`${marker}_RESULT_2`))
      return textResponse(marker === 'PAIR_A' ? '###STOP###' : `${marker} request beyond the limit`)
    },
  ])
  ctx.effect(() => ctx.llm.registerAdapter(['user-fixture'], adapter), 'user-runtime.fixture')
}

/** 验证模拟工具的输入范围、状态连续性、环境失败、作用域隔离和取消行为。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, writeFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Context } from '@deepseek-ai/cordis'
import SystemPrompt from '@deepseek-ai/dsh-system-prompt'
import Tools from '@deepseek-ai/dsh-tools'
import { createScope, bindScopeParent } from '@deepseek-ai/dsh-scope'
import { parseToolTask, loadToolTask } from '../../src/tool/task-config.ts'
import { ToolSimulator, ToolEnvironmentError, MockToolError } from '../../src/tool/simulator.ts'
import { registerTaskTools, publicToolHistory } from '../../src/tool/tool-agent.ts'

const declaration = { type: 'function', function: { name: 'counter', description: 'Increase a private counter', parameters: {
  type: 'object', properties: { amount: { type: 'integer', minimum: 1 } }, required: ['amount'], additionalProperties: false,
} }, outputSchema: { type: 'integer' } }
const config = () => parseToolTask({ tools: [declaration], initialState: { count: 0 } })
const call = (id = 'one', amount = 1) => ({ id, name: 'counter', arguments: { amount }, history: [] })
const response = (input, overrides = {}) => JSON.stringify({ tool_call_id: input.tool_call.id, status: 'ok',
  tool_result: input.state.count + input.tool_call.arguments.amount,
  state: { count: input.state.count + input.tool_call.arguments.amount }, error: null, ...overrides })
const simulator = (infer, failure = () => {}, task = config()) => new ToolSimulator(task, 'sample', infer, () => {}, failure)
const signal = () => new AbortController().signal

test('only explicit schemas enable simulation; referenced collector configs resolve beside the task file', async t => {
  const root = await mkdtemp(join(tmpdir(), 'coserve-tools-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  await writeFile(join(root, 'input.json'), JSON.stringify({ tools: [declaration], first_system_prompt: 'Public instructions', expected_answer: 'PRIVATE' }))
  assert.equal(await loadToolTask({ id: 'plain' }, join(root, 'tasks.json'), true), undefined)
  await assert.rejects(loadToolTask({ tools: [declaration] }, join(root, 'tasks.json'), false), /--tool-agent/)
  const task = await loadToolTask({ toolConfig: 'input.json' }, join(root, 'tasks.json'), true)
  assert.equal(task.systemPrompt, 'Public instructions')
  assert(!JSON.stringify(task).includes('PRIVATE'))
  await assert.rejects(loadToolTask({ tools: [declaration], toolConfig: 'input.json' }, join(root, 'tasks.json'), true))
  assert.throws(() => parseToolTask({ tools: [declaration, declaration] }), /重复/)
  assert.throws(() => parseToolTask({ tools: [{ ...declaration, function: { ...declaration.function, name: 'run_code' } }] }), /保留/)
  assert.throws(() => parseToolTask({ tools: [{ ...declaration, function: { ...declaration.function, parameters: { type: 'object', madeUpConstraint: true } } }] }), /unknown keyword/)
})

test('queued mutations see the previous committed state; retries do not repeat effects', async () => {
  const started = Promise.withResolvers()
  const release = Promise.withResolvers()
  const seen = []
  const sim = simulator(async input => {
    seen.push(input.state.count)
    if (seen.length === 1) { started.resolve(); await release.promise }
    return response(input)
  })
  const first = sim.execute(call(), signal())
  await started.promise
  const second = sim.execute(call('two', 2), signal())
  assert.deepEqual(seen, [0])
  release.resolve()
  assert.deepEqual(await Promise.all([first, second]), [1, 3])
  assert.deepEqual(seen, [0, 1])
  assert.equal(await sim.execute(call(), signal()), 1)
  assert.deepEqual(sim.snapshot(), { count: 3 })
  assert.equal(seen.length, 2)
  const other = simulator(async input => response(input))
  assert.equal(await other.execute(call(), signal()), 1)
})

test('draft-07 argument constraints reject invalid input before inference', async () => {
  let requested = false
  const sim = simulator(async input => { requested = true; return response(input) })
  await assert.rejects(sim.execute(call('bad', 0), signal()), MockToolError)
  assert.equal(requested, false)
  assert.deepEqual(sim.snapshot(), { count: 0 })
  assert.equal(await sim.execute(call('valid'), signal()), 1)
})

test('tool registration requires an explicit object root and preserves argument constraints', async () => {
  const parameters = { properties: { amount: { type: 'integer', minimum: 1 } }, required: ['amount'], additionalProperties: false }
  for (const invalid of [parameters, { type: 'array' }, { type: ['object', 'null'] }]) {
    assert.throws(() => parseToolTask({ tools: [{ ...declaration, function: { ...declaration.function, parameters: invalid } }] }), /必须声明 type: object/)
  }
  const schema = { type: 'object', ...parameters }
  const task = parseToolTask({ tools: [{ ...declaration, function: { ...declaration.function, parameters: schema } }], initialState: { count: 0 } })
  assert.deepEqual(task.tools[0].function.parameters, schema)
  let requests = 0
  const sim = simulator(async input => { requests++; return response(input) }, () => {}, task)
  for (const [id, args] of [['missing', {}], ['wrong-type', { amount: '1' }], ['below-minimum', { amount: 0 }], ['extra', { amount: 1, extra: true }]]) {
    await assert.rejects(sim.execute({ ...call(id), arguments: args }, signal()), MockToolError)
  }
  assert.equal(requests, 0)
  assert.equal(await sim.execute(call('valid'), signal()), 1)
  assert.equal(requests, 1)
})

test('business errors preserve tool-native output and may be followed by another call', async () => {
  const sim = simulator(async input => input.tool_call.id === 'bad' ? response(input, {
    status: 'tool_error', tool_result: { code: 'NOT_FOUND' }, state: input.state, error: { code: 'NOT_FOUND', message: 'missing' },
  }) : response(input))
  await assert.rejects(sim.execute(call('bad'), signal()), error => error instanceof MockToolError && error.result.code === 'NOT_FOUND')
  assert.equal(await sim.execute(call(), signal()), 1)
})

test('wrapped arrays and strings reach the simulator as named inputs with their original constraints', async () => {
  for (const [original, valid, invalid] of [
    [{ type: 'array', items: { type: 'string' }, minItems: 1 }, ['egg'], [[], [1]]],
    [{ type: 'string', minLength: 3 }, 'egg', ['', 123]],
  ]) {
    const task = parseToolTask({ tools: [{ ...declaration, function: { ...declaration.function, parameters: {
      type: 'object', properties: { input: original }, required: ['input'], additionalProperties: false,
    } } }] })
    let requests = 0
    const sim = simulator(async input => {
      requests++
      assert.deepEqual(input.tool_call.arguments, { input: valid })
      return JSON.stringify({ tool_call_id: input.tool_call.id, status: 'ok', tool_result: 1, state: {}, error: null })
    }, () => {}, task)
    for (const [index, args] of [valid, {}, ...invalid.map(input => ({ input }))].entries()) {
      await assert.rejects(sim.execute({ ...call(`bad-${index}`), arguments: args }, signal()), MockToolError)
    }
    assert.equal(requests, 0)
    assert.equal(await sim.execute({ ...call('valid'), arguments: { input: valid } }, signal()), 1)
    assert.equal(requests, 1)
  }
})

test('invalid simulator output stops the environment and never commits unvalidated state', async () => {
  for (const reply of [() => 'invalid', input => response(input, { tool_call_id: 'wrong' }),
    input => response(input, { tool_result: 'not integer' }), input => response(input, { error: { code: 'x', message: 'x' } }),
    input => response(input, { status: 'environment_error', tool_result: null, error: { code: 'MISSING', message: 'missing fixture' } })]) {
    let failure
    const sim = simulator(async input => reply(input), error => { failure = error })
    await assert.rejects(sim.execute(call(), signal()), ToolEnvironmentError)
    assert(failure instanceof ToolEnvironmentError)
    assert.deepEqual(sim.snapshot(), { count: 0 })
    await assert.rejects(sim.execute(call('next'), signal()), ToolEnvironmentError)
    assert.throws(() => sim.assertHealthy(), ToolEnvironmentError)
  }
})

test('cancellation rejects late responses and drains queued calls without committing state', async () => {
  const started = Promise.withResolvers()
  const release = Promise.withResolvers()
  const abort = new AbortController()
  const sim = simulator(async input => { started.resolve(); await release.promise; return response(input) })
  const first = assert.rejects(sim.execute(call(), abort.signal), /cancelled/)
  await started.promise
  const second = assert.rejects(sim.execute(call('queued'), abort.signal), /cancelled/)
  abort.abort(new Error('cancelled'))
  release.resolve()
  await Promise.all([first, second, sim.drain()])
  assert.deepEqual(sim.snapshot(), { count: 0 })
})

test('native scoped registrations retain real tools and isolate same-named mocks across workers', async t => {
  const ctx = new Context()
  t.after(() => ctx.fiber.dispose())
  await ctx.plugin(SystemPrompt, {})
  await ctx.plugin(Tools)
  const real = { name: 'real_cad', description: 'real', parameters: { type: 'object' },
    output: { schema: {}, render: () => [] }, execute: async () => 'real' }
  ctx.tools.register(real)
  async function worker(id) {
    const agent = { id, session: { deriveMessages: () => [] } }
    let scope
    await ctx.plugin(Object.assign(inner => { scope = createScope(inner, agent) }, { inject: ['tools', 'systemPrompt'] }))
    agent.ctx = scope.ctx
    return { agent, scope }
  }
  const a = await worker('a'), b = await worker('b')
  const disposeA = registerTaskTools(a.agent, config(), simulator(async input => response(input)))
  const disposeB = registerTaskTools(b.agent, config(), simulator(async input => response(input)))
  assert.equal(ctx.tools.get('counter'), undefined)
  assert.notEqual(ctx.tools.get('counter', a.agent), ctx.tools.get('counter', b.agent))
  assert.equal(ctx.tools.get('real_cad', a.agent), real)
  assert.throws(() => registerTaskTools(a.agent, config(), simulator(async input => response(input))), /重名/)
  const collide = parseToolTask({ tools: [{ ...declaration, function: { ...declaration.function, name: 'real_cad' } }] })
  assert.throws(() => registerTaskTools(a.agent, collide, simulator(async input => response(input))), /重名/)
  const child = await worker('child')
  bindScopeParent(child.agent, a.agent)
  assert.equal(ctx.tools.get('counter', child.agent), ctx.tools.get('counter', a.agent))
  await child.scope.dispose()
  disposeA()
  assert.equal(ctx.tools.get('counter', a.agent), undefined)
  assert(ctx.tools.get('counter', b.agent))
  disposeB()
  assert.equal(ctx.tools.get('real_cad', a.agent), real)
})

test('simulator history excludes system prompts, reasoning and non-text content', () => {
  const agent = { session: { deriveMessages: () => [
    { role: 'system', content: [{ type: 'text', text: 'PRIVATE_SYSTEM' }] },
    { role: 'assistant', content: [{ type: 'reasoning', text: 'PRIVATE_THOUGHT' }, { type: 'text', text: 'public' }] },
    { role: 'user', source: { kind: 'user' }, content: [{ type: 'image', text: 'PRIVATE_BINARY' }] },
    { role: 'user', source: { kind: 'runtime-context' }, content: [{ type: 'text', text: 'PRIVATE_CONTEXT' }] },
    { role: 'tool', content: [{ type: 'text', text: 'public tool' }] },
  ] } }
  assert.deepEqual(publicToolHistory(agent), [{ role: 'assistant', text: 'public' }, { role: 'tool', text: 'public tool' }])
})

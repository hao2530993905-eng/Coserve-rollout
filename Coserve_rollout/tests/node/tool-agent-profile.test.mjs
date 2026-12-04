/** 通过真实 sdk-minimal 启动链路和本地模型服务验证模拟调用、取证及子进程取消。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises'
import { spawn } from 'node:child_process'
import { tmpdir } from 'node:os'
import { join, resolve, basename } from 'node:path'
import { Context } from '@deepseek-ai/cordis'
import SystemPrompt from '@deepseek-ai/dsh-system-prompt'
import Tools from '@deepseek-ai/dsh-tools'
import * as NativeToolExecutor from '@deepseek-ai/dsh-tool-executor-native'
import { createScope } from '@deepseek-ai/dsh-scope'
import { executeToolFixture } from '@deepseek-ai/dsh-tool-testkit'
import { installToolAgent, openToolInference } from '../../src/tool/tool-agent.ts'
import { parseToolTask } from '../../src/tool/task-config.ts'

function sendText(res, text) {
  const events = [
    { type: 'message_start', message: { id: 'msg-fixture', model: 'fixture', usage: { input_tokens: 5, output_tokens: 0 } } },
    { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
    { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text } },
    { type: 'content_block_stop', index: 0 },
    { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 10 } },
    { type: 'message_stop' },
  ]
  sendEvents(res, events)
}

function sendEvents(res, events) {
  res.writeHead(200, { 'Content-Type': 'text/event-stream' })
  res.end(events.map(event => `event: ${event.type}\ndata: ${JSON.stringify(event)}\n\n`).join(''))
}

async function endpoint(t, handler) {
  const errors = []
  const server = createServer((req, res) => {
    void (async () => {
      let body = ''
      for await (const chunk of req) body += chunk
      await handler(JSON.parse(body), res)
    })().catch(error => { errors.push(error); console.error('Local model fixture:', error); res.writeHead(400).end('fixture failed') })
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  t.after(async () => {
    server.closeAllConnections()
    await new Promise((done, reject) => server.close(error => error ? reject(error) : done()))
  })
  return `http://127.0.0.1:${server.address().port}`
}

async function options(t, url) {
  const directory = await mkdtemp(join(tmpdir(), 'coserve-tool-profile-'))
  return { repo: resolve('.'), directory, prompt: '只返回当前工具调用的 JSON 结果。PRIVATE_SIMULATOR', model: 'fixture', maxTokens: 1024,
    timeoutMs: 120000, startupTimeoutMs: 120000, runtimes: new Set(),
    env: { ...process.env, DEEPSEEK_API_KEY: 'fixture-key', DEEPSEEK_BASE_URL: url } }
}

test('native tool dispatch launches a tool-free SDK simulator and persists state outside the solver result', async t => {
  const requests = []
  const url = await endpoint(t, (body, res) => {
    requests.push(body)
    assert.equal(body.tools?.length ?? 0, 0)
    assert.match(JSON.stringify(body.system), /PRIVATE_SIMULATOR/)
    const input = body.messages.flatMap(message => message.content).filter(block => block.type === 'text')
      .map(block => { try { return JSON.parse(block.text) } catch (_nonJsonContext) { return null } }).find(value => value?.scenario_id)
    assert(input)
    assert.deepEqual(input.tool_call.arguments, { input: ['item'] })
    sendText(res, JSON.stringify({ tool_call_id: input.tool_call.id, status: 'ok', tool_result: input.state.count + 1,
      state: { count: input.state.count + 1, private: 'PRIVATE_STATE' }, error: null }))
  })
  const settings = await options(t, url)
  const ctx = new Context()
  let runtime
  t.after(async () => {
    try { await runtime?.close() }
    finally {
      try { await ctx.fiber.dispose() }
      finally { await rm(settings.directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 }) }
    }
  })
  await ctx.plugin(SystemPrompt, {})
  await ctx.plugin(Tools)
  await ctx.plugin(NativeToolExecutor)
  const worker = { id: 'worker-fixture', session: { deriveMessages: () => [{ role: 'user', source: { kind: 'user' }, content: [{ type: 'text', text: 'increase' }] }] } }
  await ctx.plugin(Object.assign(inner => { worker.ctx = createScope(inner, worker).ctx }, { inject: ['tools', 'systemPrompt'] }))
  const task = parseToolTask({
    tools: [{ type: 'function', function: { name: 'counter', description: 'increase', parameters: {
      type: 'object', properties: { input: { type: 'array', items: { type: 'string' }, minItems: 1 } },
      required: ['input'], additionalProperties: false,
    } } }],
    initialState: { count: 0 },
  })
  let failure
  runtime = await installToolAgent(worker, task, { ...settings, onFailure: () => { failure = true } })
  const observed = []
  for (const id of ['one', 'two']) {
    const result = await executeToolFixture(ctx, { agent: worker, name: 'counter', arguments: { input: ['item'] }, callId: id, signal: new AbortController().signal })
    assert.equal(result.isError, false, JSON.stringify(result))
    observed.push(result.content)
  }
  assert.deepEqual(observed, [[{ type: 'text', text: '1' }], [{ type: 'text', text: '2' }]])
  assert.equal(failure, undefined)
  assert.equal(requests.length, 2)
  await runtime.close()
  assert.equal(settings.runtimes.size, 0)
  assert.equal(ctx.tools.get('counter', worker), undefined)
  assert.deepEqual(JSON.parse(await readFile(join(settings.directory, 'state.json'), 'utf8')), { count: 2, private: 'PRIVATE_STATE' })
  const events = await readFile(join(settings.directory, 'events.jsonl'), 'utf8')
  assert.match(events, /request\/header/)
  assert.match(events, /PRIVATE_SIMULATOR/)
  assert.match(events, /PRIVATE_STATE/)
})

test('aborting an in-flight native simulator call reaps its SDK child before settling', async t => {
  const requested = Promise.withResolvers()
  const url = await endpoint(t, (_body, res) => { requested.resolve(); res.writeHead(200, { 'Content-Type': 'text/event-stream' }); res.flushHeaders() })
  const settings = await options(t, url)
  const runtime = openToolInference(settings)
  t.after(async () => {
    try { await runtime.close() }
    finally { await rm(settings.directory, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 }) }
  })
  const abort = new AbortController()
  const rejected = assert.rejects(runtime.infer({ tool_call: { id: 'one' } }, abort.signal))
  await requested.promise
  abort.abort(new Error('cancel fixture'))
  await rejected
  assert.equal(settings.runtimes.size, 0)
  await assert.rejects(runtime.infer({}, new AbortController().signal), /已关闭/)
})

test('CLI --tool-agent runs an explicit task through the original Web profile and records the final tool state', async t => {
  let simulations = 0, workerSteps = 0
  const url = await endpoint(t, (body, res) => {
    if (body.model === 'fixture-tool') {
      const input = body.messages.flatMap(message => message.content).filter(block => block.type === 'text')
        .map(block => { try { return JSON.parse(block.text) } catch (_nonJsonContext) { return null } }).find(value => value?.scenario_id)
      assert(input)
      assert.equal(input.state.count, 0)
      simulations++
      sendText(res, JSON.stringify({ tool_call_id: input.tool_call.id, status: 'ok', tool_result: 2, state: { count: 2, private: 'PRIVATE_CLI_STATE' }, error: null }))
    } else {
      assert.equal(body.model, 'fixture-worker')
      assert(body.tools.some(tool => tool.name === 'counter'))
      assert.doesNotMatch(JSON.stringify(body.messages), /PRIVATE_CLI_STATE/)
      if (++workerSteps === 1) sendEvents(res, [
        { type: 'message_start', message: { id: 'worker-msg', model: body.model, usage: { input_tokens: 5, output_tokens: 0 } } },
        { type: 'content_block_start', index: 0, content_block: { type: 'tool_use', id: 'increase', name: 'counter', input: {} } },
        { type: 'content_block_delta', index: 0, delta: { type: 'input_json_delta', partial_json: '{"amount":2}' } },
        { type: 'content_block_stop', index: 0 },
        { type: 'message_delta', delta: { stop_reason: 'tool_use' }, usage: { output_tokens: 5 } },
        { type: 'message_stop' },
      ])
      else {
        const results = body.messages.flatMap(message => message.content).filter(block => block.type === 'tool_result')
        assert.equal(results.at(-1).is_error ?? false, false)
        assert.deepEqual(results.at(-1).content, [{ type: 'text', text: '2' }])
        sendText(res, 'COUNTER_OK 2')
      }
    }
  })
  const directory = await mkdtemp(join(tmpdir(), 'coserve-cli-tools-'))
  const id = basename(directory)
  let output = ''
  t.after(async () => {
    const batch = /Batch ([0-9a-f-]+):/.exec(output)?.[1]
    const paths = [directory, resolve('Coserve_rollout/output', id), ...(batch ? [resolve('Coserve_rollout/.runtime', batch)] : [])]
    for (const path of paths) await rm(path, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 })
  })
  const taskFile = join(directory, 'tasks.json')
  await writeFile(join(directory, 'runtime.json'), JSON.stringify({ executable: 'python' }))
  await writeFile(taskFile, JSON.stringify([{ id, prompt: '把计数器增加2，返回结果。', tools: [{
    type: 'function', function: { name: 'counter', description: 'Increase count', parameters: { type: 'object', properties: { amount: { type: 'integer' } }, required: ['amount'] } },
  }], initialState: { count: 0 } }]))
  const child = spawn(process.execPath, ['--import', 'tsx/esm', 'Coserve_rollout/run.ts', '--tool-agent', '--tasks-file', taskFile, '--task-id', id, '--no-open'], {
    cwd: resolve('.'), windowsHide: true, detached: process.platform !== 'win32', stdio: ['ignore', 'pipe', 'pipe'],
    env: { ...process.env, COSERVE_API_KEY: 'fixture-key', COSERVE_BASE_URL: url, COSERVE_MODEL: 'fixture-worker', COSERVE_TOOL_MODEL: 'fixture-tool',
      COSERVE_SAMPLES: '1', COSERVE_WORKERS: '1', COSERVE_AGENT_PRESET: 'minimal', COSERVE_CAD_VIEWPORTS: '0',
      COSERVE_CASTUDIO_TEMPLATE_DIR: directory, COSERVE_ROLLOUT_TIMEOUT_MS: '120000', COSERVE_TOOL_TIMEOUT_MS: '120000' },
  })
  child.stdout.on('data', chunk => { output += chunk })
  child.stderr.on('data', chunk => { output += chunk })
  const timeout = setTimeout(() => {
    if (process.platform === 'win32') {
      const killer = spawn('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
      killer.on('error', error => { console.error(error); child.kill() })
    } else process.kill(-child.pid, 'SIGKILL')
  }, 420000)
  let code
  try { [code] = await once(child, 'close') } finally { clearTimeout(timeout) }
  assert.equal(code, 0, output)
  assert.equal(simulations, 1)
  assert.equal(workerSteps, 2)
  const batch = /Batch ([0-9a-f-]+):/.exec(output)?.[1]
  assert(batch, output)
  const sample = resolve('Coserve_rollout/output', id, batch, 'sample-0')
  assert.equal((await readFile(join(sample, 'answer.txt'), 'utf8')).trim(), 'COUNTER_OK 2')
  assert.deepEqual(JSON.parse(await readFile(join(sample, 'tool-agent/state.json'), 'utf8')), { count: 2, private: 'PRIVATE_CLI_STATE' })
  assert.match(await readFile(join(sample, 'events.jsonl'), 'utf8'), /counter/)
})

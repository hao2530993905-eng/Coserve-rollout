/** 验证免费 MCP 按采样隔离、同服务只连接一次，并在失败和结束后关闭。 */
import assert from 'node:assert/strict'
import test from 'node:test'
import { mountSampleTools, RealTools } from '../../sampling/dependencies.ts'

function fixture(fail = false) {
  const calls = [], closed = [], sections = []
  const agent = { ctx: {
    plugin(_plugin, config) {
      calls.push(config)
      const fiber = fail ? Promise.reject(new Error('connection failed')) : Promise.resolve()
      fiber.dispose = async () => { closed.push(config.serverName) }
      return fiber
    },
    tools: { schemas: () => [{ name: 'mcp__fixture__one' }, { name: 'mcp__fixture__two' }] },
    systemPrompt: { section: value => sections.push(value) },
  } }
  return { agent, calls, closed, sections }
}

const implementation = { transport: 'stdio', serverName: 'fixture', command: 'python', args: ['{workspace}/server.py'] }

test('two tools sharing one real MCP connect once and close once', async () => {
  const f = fixture()
  const tools = RealTools.parse(['one', 'two'].map(tool_name => ({ tool_name, source: 'public-source', mcp: implementation })))
  const close = await mountSampleTools(f.agent, tools, '/sample', 10000)
  assert.equal(f.calls.length, 1)
  assert.deepEqual(f.calls[0].args, ['/sample/server.py'])
  assert.equal(f.sections.length, 2)
  await Promise.all([close(), close()])
  assert.deepEqual(f.closed, ['fixture'])
})

test('startup failure closes the MCP instance before reporting failure', async () => {
  const f = fixture(true)
  const tools = RealTools.parse([{ tool_name: 'one', source: 'public-source', mcp: implementation }])
  await assert.rejects(mountSampleTools(f.agent, tools, '/sample', 10000), /connection failed/u)
  assert.deepEqual(f.closed, ['fixture'])
})

test('different definitions using one server name fail and release the previous instance', async () => {
  const f = fixture()
  const tools = RealTools.parse([{ tool_name: 'one', source: 'public-source', mcp: implementation },
    { tool_name: 'two', source: 'public-source', mcp: { ...implementation, args: ['other.py'] } }])
  await assert.rejects(mountSampleTools(f.agent, tools, '/sample', 10000), /Conflicting free MCP configuration/u)
  assert.equal(f.calls.length, 1)
  assert.deepEqual(f.closed, ['fixture'])
})

test('cleanup still closes other servers when one disposal fails', async () => {
  const f = fixture()
  f.agent.ctx.tools.schemas = () => [{ name: 'mcp__fixture__one' }, { name: 'mcp__other__two' }]
  const plugin = f.agent.ctx.plugin
  f.agent.ctx.plugin = (definition, config) => {
    const fiber = plugin(definition, config)
    if (config.serverName === 'fixture') fiber.dispose = async () => { f.closed.push('fixture'); throw new Error('dispose failed') }
    return fiber
  }
  const tools = RealTools.parse([{ tool_name: 'one', source: 'public-source', mcp: implementation },
    { tool_name: 'two', source: 'public-source', mcp: { ...implementation, serverName: 'other' } }])
  const close = await mountSampleTools(f.agent, tools, '/sample', 10000)
  await assert.rejects(close(), /Free MCP cleanup failed/u)
  assert.deepEqual(new Set(f.closed), new Set(['fixture', 'other']))
})

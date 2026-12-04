/** 把采集到的附件放入独立工作区，并把已核验的免费 MCP 直接挂到本条采样 Agent。 */
import type { Agent } from '@deepseek-ai/dsh-agent'
import * as McpClient from '@deepseek-ai/dsh-mcp-client'
import type {} from '@deepseek-ai/dsh-tools'
import type {} from '@deepseek-ai/dsh-system-prompt'
import { copyFile, mkdir } from 'node:fs/promises'
import { dirname, isAbsolute, relative, resolve, sep } from 'node:path'
import { z } from 'zod'

/** 采集器保存的工作区输入文件。 */
export const InputFiles = z.array(z.object({ source: z.string(), name: z.string() })).default([])
const stringMap = z.record(z.string(), z.string())
const mcpConfig = z.discriminatedUnion('transport', [
  z.object({ transport: z.literal('stdio'), serverName: z.string(), command: z.string(),
    args: z.array(z.string()).default([]), env: stringMap.default({}) }),
  z.object({ transport: z.literal('streamable-http'), serverName: z.string(), url: z.string(), headers: stringMap.default({}) }),
])
/** 免费真实工具的公开实现来源与启动配置；解析时拒绝未知传输方式。 */
export const RealTools = z.array(z.object({ tool_name: z.string(), source: z.string(), mcp: mcpConfig })).default([])

/** Copy the dataset's companion files into one independent sample workspace.
 * @param workspace - This sample's workspace directory.
 * @param inputs - Downloaded resources and their relative names.
 * @returns Resolves after all files are available to native tools.
 */
export async function stageSampleInputs(workspace: string, inputs: z.infer<typeof InputFiles>): Promise<void> {
  for (const input of inputs) {
    const target = resolve(workspace, input.name)
    const local = relative(workspace, target)
    if (local === '..' || local.startsWith('..' + sep) || isAbsolute(local)) throw new Error(`Input path leaves workspace: ${input.name}`)
    await mkdir(dirname(target), { recursive: true })
    await copyFile(input.source, target)
  }
}

/** Mount verified free implementations as real MCP tools, with Agent-owned cleanup.
 * @param agent - The execution Agent; simulated tools are registered separately.
 * @param tools - Parsed MCP implementations approved by the collection catalog.
 * @param workspace - Independent workspace containing the downloaded implementation files.
 * @param timeoutMs - Startup and call budget for this sampling run.
 * @returns Idempotent asynchronous cleanup, also run if mounting fails.
 */
export async function mountSampleTools(agent: Agent, tools: z.infer<typeof RealTools>, workspace: string,
  timeoutMs: number): Promise<() => Promise<void>> {
  const disposers: (() => Promise<void>)[] = []
  const mounted = new Map<string, string>()
  let closing: Promise<void> | undefined
  const close = () => closing ??= (async () => {
    const results = await Promise.allSettled([...disposers].reverse().map(dispose => dispose()))
    const errors = results.filter(result => result.status === 'rejected').map(result => result.reason)
    if (errors.length) throw new AggregateError(errors, 'Free MCP cleanup failed')
  })()
  const expand = (value: string) => value.replaceAll('{workspace}', workspace).replace(/\{env:([^}]+)\}/gu, (_, name: string) => {
    const resolved = process.env[name]
    if (resolved === undefined) throw new Error(`Missing free tool credential: ${name}`)
    return resolved
  })
  try {
    for (const tool of tools) {
      const raw = tool.mcp
      const config = raw.transport === 'stdio'
        ? { ...raw, command: expand(raw.command), args: raw.args.map(expand), cwd: workspace,
          env: Object.fromEntries(Object.entries(raw.env).map(([key, value]) => [key, expand(value)])) }
        : { ...raw, url: expand(raw.url), headers: Object.fromEntries(Object.entries(raw.headers).map(([key, value]) => [key, expand(value)])) }
      const signature = JSON.stringify(config)
      if (mounted.has(raw.serverName)) {
        if (mounted.get(raw.serverName) !== signature) throw new Error(`Conflicting free MCP configuration: ${raw.serverName}`)
      } else {
        const fiber = agent.ctx.plugin(McpClient, McpClient.Config({ ...config,
          failOnStartupError: true, startupTimeoutMs: timeoutMs, toolCallTimeoutMs: timeoutMs }))
        disposers.push(async () => { await fiber.dispose() })
        await fiber
        mounted.set(raw.serverName, signature)
      }
      const prefix = `mcp__${raw.serverName}__`
      const names = agent.ctx.tools.schemas(agent).map(item => item.name).filter(name => name.startsWith(prefix))
      if (!names.length) throw new Error(`Free tool implementation registered no tools: ${tool.tool_name}`)
      agent.ctx.systemPrompt.section({ name: `sampling:real-tool:${raw.serverName}:${tool.tool_name}`, order: 1, interpolate: false,
        text: `数据集工具 ${tool.tool_name} 的真实实现已接入，可调用：${names.join(', ')}` })
    }
  } catch (error) {
    try { await close() }
    catch (cleanupError) { throw new AggregateError([error, cleanupError], 'Free MCP startup and cleanup failed') }
    throw error
  }
  return close
}

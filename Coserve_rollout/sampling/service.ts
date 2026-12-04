/** 在完整 CoServe Web 服务中创建采样项目、加载原生技能并执行对话。 */
import type { Context } from '@deepseek-ai/cordis'
import schema from '@deepseek-ai/schemastery'
import { z } from 'zod'
import { createServer } from 'node:http'
import { appendFileSync, mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { SessionId } from '@deepseek-ai/dsh-session/types'
import type { SessionRequestId } from '@deepseek-ai/dsh-api-session-controller/types'
import { brandString } from '@deepseek-ai/dsh-brand'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type {} from '@deepseek-ai/dsh-api-session-controller'
import type {} from '@deepseek-ai/dsh-workspace'
import type {} from '@deepseek-ai/dsh-web-app'
import type {} from '@deepseek-ai/dsh-client-connection'
import type {} from '@deepseek-ai/dsh-subagent'
import type {} from '@deepseek-ai/dsh-skill'
import type {} from '@deepseek-ai/dsh-tools'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-cmdline'
import type { DeepSeekHarness } from '../../packages/sdk/client/src/index.ts'
import { installToolAgent } from '../src/tool/tool-agent.ts'
import { parseToolTask } from '../src/tool/task-config.ts'
import { prepareWorkspacePermissions } from '../src/runtime/workspace-permissions.ts'
import { launchViewportBrowser, openStudioViewport, type StudioViewport } from '../src/engineering/viewport.ts'
import { InputFiles, mountSampleTools, RealTools, stageSampleInputs } from './dependencies.ts'

/** Native Web extension identity. */
export const name = 'general-sampling-service'
/** The production Web services own all sample sessions and capability scopes. */
export const inject = ['sessionController', 'workspaceRegistry', 'webApp', 'connection', 'subagents', 'skills', 'tools', 'systemPrompt']
/** Batch service and model configuration. */
export const Config = schema.object({ repo: schema.string(), directory: schema.string(), token: schema.string(),
  backendUrl: schema.string(), model: schema.string(), maxTokens: schema.number(), toolModel: schema.string(),
  toolMaxTokens: schema.number(), timeoutMs: schema.number() })
/** Settings shared by the launcher and native Web plugin. */
export interface Config {
  repo: string; directory: string; token: string; backendUrl: string; model: string; maxTokens: number
  toolModel: string; toolMaxTokens: number; timeoutMs: number
}
const command = z.discriminatedUnion('operation', [
  z.object({ operation: z.literal('create'), directory: z.string(), task: z.object({ id: z.string(), dataset: z.string(),
    prompt: z.string(), instructions: z.array(z.object({ role: z.string(), content: z.string() })), tools: z.array(z.json()),
    inputs: InputFiles, real_tools: RealTools, source: z.json() }) }),
  z.object({ operation: z.literal('turn'), sessionId: z.string(), message: z.string() }),
  z.object({ operation: z.literal('close'), sessionId: z.string() }),
  z.object({ operation: z.literal('shutdown') }),
])
interface Sample {
  agent: Agent; directory: string; answer: string; finishReason: string
  tools?: Awaited<ReturnType<typeof installToolAgent>>
  viewport?: StudioViewport
  closeRealTools?: () => Promise<void>
}

/** Attach sampling control to the production Web application.
 * @param ctx - Full CoServe Web context.
 * @param config - Batch directories and simulator settings.
 */
export function apply(ctx: Context, config: Config): void {
  const ready = ctx.get('appReady')!
  const exit = ctx.get('appExit')!
  const samples = new Map<string, Sample>()
  const captures = new Map<string, Sample>()
  const headers = new Set<string>()
  const runtimes = new Set<DeepSeekHarness>()
  let browser: ReturnType<typeof launchViewportBrowser> | undefined
  ctx.on('session/event', (session, event) => {
    const sample = captures.get(session.id) ?? (session.header.parentSession ? captures.get(session.header.parentSession) : undefined)
    if (!sample) return
    captures.set(session.id, sample)
    const directory = session.id === sample.agent.session.id ? sample.directory : join(sample.directory, 'children', session.id)
    mkdirSync(directory, { recursive: true })
    if (!headers.has(session.id)) {
      writeFileSync(join(directory, 'header.json'), JSON.stringify(session.header, null, 2))
      headers.add(session.id)
    }
    appendFileSync(join(directory, 'events.jsonl'), JSON.stringify(event) + '\n')
    if (session.id !== sample.agent.session.id) return
    if (event.type === 'assistant/message') {
      sample.answer = event.data.message.content.filter(block => block.type === 'text').map(block => block.text).join('')
    }
    if (event.type === 'turn/end') sample.finishReason = event.data.reason.kind
  })
  async function project(path: string, body: object): Promise<unknown> {
    const response = await fetch(config.backendUrl + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
    if (!response.ok) throw new Error(`CAStudio ${path}: ${response.status} ${await response.text()}`)
    return response.json()
  }
  async function close(sample: Sample): Promise<void> {
    sample.agent.cancel({ kind: 'user' })
    await ctx.subagents.drainDescendants([sample.agent])
    await sample.agent.whenIdle()
    await sample.closeRealTools?.()
    await sample.tools?.close()
    await sample.viewport?.close()
  }
  async function dispatch(input: z.infer<typeof command>): Promise<object> {
    if (input.operation === 'shutdown') {
      setImmediate(() => exit(0))
      return { closed: true }
    }
    if (input.operation === 'create') {
      const { task, directory } = input
      mkdirSync(directory, { recursive: true })
      writeFileSync(join(directory, 'task.json'), JSON.stringify(task, null, 2))
      const createdProject = z.object({ id: z.string() }).parse(await project('/api/projects', { name: `${task.dataset} / ${task.id}` }))
      const prepared = z.object({ workspacePath: z.string() }).parse(await project(`/api/dsh/projects/${createdProject.id}/prepare`, {}))
      await stageSampleInputs(prepared.workspacePath, task.inputs)
      // Generated projects inside this checkout must keep their own instruction and skill root.
      await promisify(execFile)('git', ['init', '--quiet', '--', prepared.workspacePath], { windowsHide: true })
      await prepareWorkspacePermissions(config.repo, prepared.workspacePath, directory)
      const workspace = await ctx.workspaceRegistry.create(prepared.workspacePath, task.id)
      const sessionId = SessionId(randomUUID())
      await ctx.sessionController.create({ sessionId, workspaceId: workspace.id, agentPreset: 'standard' })
      await ctx.sessionController.selectModel({ sessionId, provider: 'deepseek-official', model: config.model })
      const found = await ctx.sessionController.resolveAgent(sessionId)
      if ('error' in found) throw found.error
      const agent = found.agent
      agent.options.maxTokens = config.maxTokens
      const sample: Sample = { agent, directory, answer: '', finishReason: '' }
      writeFileSync(join(directory, 'header.json'), JSON.stringify(agent.session.header, null, 2))
      headers.add(sessionId)
      writeFileSync(join(directory, 'events.jsonl'), agent.session.snapshotEvents().map(event => JSON.stringify(event) + '\n').join(''))
      samples.set(sessionId, sample)
      captures.set(sessionId, sample)
      const workbenchUrl = `${config.backendUrl}/?embedded=1&harness=dsh&project=${createdProject.id}&client=${sessionId}`
      sample.viewport = await openStudioViewport(await (browser ??= launchViewportBrowser()), workbenchUrl, createdProject.id)
      if (task.instructions.length) agent.ctx.systemPrompt.section({ name: 'sampling:task', order: 0, interpolate: false,
        text: task.instructions.map(item => item.content).join('\n\n') })
      sample.closeRealTools = await mountSampleTools(agent, task.real_tools, prepared.workspacePath, config.timeoutMs)
      if (task.tools.length) sample.tools = await installToolAgent(agent, parseToolTask({ tools: task.tools,
        context: { data_mode: 'synthetic', rules: task.instructions.map(item => item.content) } }), {
          repo: config.repo, directory: join(directory, 'tool-agent'), model: config.toolModel,
          prompt: readFileSync(join(config.repo, 'Coserve_rollout/config/tool-agent-prompt.txt'), 'utf8'),
          maxTokens: config.toolMaxTokens, timeoutMs: config.timeoutMs, startupTimeoutMs: config.timeoutMs, env: process.env, runtimes,
          onFailure: () => agent.cancel({ kind: 'user' }),
        })
      const skills = (await ctx.skills.list({ scope: agent, cwd: prepared.workspacePath })).map(skill => skill.name)
      const tools = ctx.tools.schemas(agent).map(tool => tool.name)
      const setup = { sessionId, workspace: prepared.workspacePath, projectId: createdProject.id, skills, tools,
        profile: 'web', preset: 'standard', backendUrl: config.backendUrl, workbenchUrl,
        nativeSessionRoot: join(config.directory, 'home/sessions') }
      writeFileSync(join(directory, 'setup.json'), JSON.stringify(setup, null, 2))
      return setup
    }
    const sample = samples.get(input.sessionId)!
    if (input.operation === 'close') {
      await close(sample)
      return { closed: true }
    }
    sample.answer = ''; sample.finishReason = ''
    await ctx.sessionController.prompt({ sessionId: sample.agent.session.id, requestId: brandString<SessionRequestId>(randomUUID()),
      mode: 'queue', content: [{ type: 'text', text: input.message }], clientTimeZone: Intl.DateTimeFormat().resolvedOptions().timeZone }, new AbortController().signal)
    while (true) {
      await sample.agent.whenIdle()
      const seq = sample.agent.session.seq
      const children = await ctx.subagents.waitForTreeWork(sample.agent)
      if (!children && sample.agent.status === 'idle' && sample.agent.session.seq === seq) break
    }
    sample.tools?.assertHealthy()
    return { answer: sample.answer, finishReason: sample.finishReason }
  }
  const server = createServer((request, response) => {
    void (async () => {
      if (request.headers.authorization !== `Bearer ${config.token}`) { response.writeHead(401); response.end(); return }
      const chunks: Buffer[] = []
      for await (const chunk of request) chunks.push(Buffer.from(chunk))
      const result = await dispatch(command.parse(JSON.parse(Buffer.concat(chunks).toString('utf8'))))
      response.writeHead(200, { 'Content-Type': 'application/json' }); response.end(JSON.stringify(result))
    })().catch(error => { response.writeHead(500, { 'Content-Type': 'application/json' }); response.end(JSON.stringify({ error: String(error) })) })
  })
  ctx.effect(() => ready.onReady(() => {
    server.listen(0, '127.0.0.1', () => {
      const address = server.address()
      if (!address || typeof address === 'string') throw new Error('Sampling control listener has no TCP address')
      const readyFile = join(config.directory, 'service.json')
      writeFileSync(readyFile + '.tmp', JSON.stringify({
        controlUrl: `http://127.0.0.1:${address.port}`, webUrl: ctx.connection.authenticatedUrl(ctx.webApp.getAdvertisedUrl()),
        backendUrl: config.backendUrl, profile: 'web', preset: 'standard', pid: process.pid,
      }, null, 2))
      renameSync(readyFile + '.tmp', readyFile)
    })
  }), 'sampling.ready')
  ctx.effect(() => async () => {
    const closing = new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()))
    await Promise.all([...samples.values()].map(close))
    if (browser) await (await browser).close()
    await closing
  }, 'sampling.shutdown')
}

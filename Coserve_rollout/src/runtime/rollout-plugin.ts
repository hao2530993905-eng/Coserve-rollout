/** 在原生 DSH 中调度任务采样，连接项目准备、对话执行、取证和验收。 */
import type { Context } from '@deepseek-ai/cordis'
import z from '@deepseek-ai/schemastery'
import type {} from '@deepseek-ai/dsh-api-session-controller'
import type { SessionRequestId } from '@deepseek-ai/dsh-api-session-controller/types'
import { brandString } from '@deepseek-ai/dsh-brand'
import type {} from '@deepseek-ai/dsh-subagent'
import type {} from '@deepseek-ai/dsh-cmdline'
import type {} from '@deepseek-ai/dsh-tools'
import type {} from '@deepseek-ai/dsh-agent-preset-registry'
import { SessionId } from '@deepseek-ai/dsh-session/types'
import type { Agent } from '@deepseek-ai/dsh-agent'
import { appendFileSync, mkdirSync, writeFileSync, readdirSync, readFileSync } from 'node:fs'
import { join, resolve, relative, isAbsolute } from 'node:path'
import { randomUUID } from 'node:crypto'
import { prepareWorkspacePermissions } from './workspace-permissions.ts'
import type {} from '@deepseek-ai/dsh-user-approval/types'
import type {} from '@deepseek-ai/dsh-workspace'
import type {} from '@deepseek-ai/dsh-web-app'
import type {} from '@deepseek-ai/dsh-client-connection'
import { prepareCadCheck, executeCheckTool } from '../checks/validation.ts'
import { launchViewportBrowser, openStudioViewport, type StudioViewport } from '../engineering/viewport.ts'
import assert from 'node:assert/strict'
import { shellTool, pythonCommand } from './shell-command.ts'
import type { DeepSeekHarness } from '../../../packages/sdk/client/src/index.ts'
import { sceneRuntime, EnvironmentNotReadyError, type SceneTask } from '../engineering/task-runtime.ts'
import { stageTaskInputs } from './task-inputs.ts'
import { ConcurrencyLimit } from '../../../castudio/server/concurrency.ts'
import type { ResourceLimits } from './resources.ts'
import { installToolAgent } from '../tool/tool-agent.ts'
import { ToolEnvironmentError } from '../tool/simulator.ts'

/** Loader plugin identity. */
export const name = 'coserve-rollout'
/** Use the same Session owner and tools as the CoServe application. */
export const inject = ['sessionController', 'subagents', 'tools', 'systemPrompt', 'agentPresets', 'workspaceRegistry', 'webApp', 'connection', 'llm', 'agents', 'sessions', 'approval', 'workingDirectory']
/** Batch settings supplied by the local launcher. */
export const Config = z.object({
  repo: z.string(), runtime: z.string(), templateDirectory: z.string(),
  preset: z.string(), sampleIndex: z.number(), backendOrigin: z.string(), backendDataDirectory: z.string(), cadGateUrl: z.string(), checkCoordinator: z.string(),
  batch: z.string(), output: z.string(), model: z.string(),
  maxTokens: z.number().min(1),
  samples: z.number().min(1), concurrency: z.number().min(1),
  prepareWorkers: z.number().min(1), computeWorkers: z.number().min(1),
  evaluationWorkers: z.number().min(1), numericalThreads: z.number().min(1),
  timeoutMs: z.number().min(1), check: z.boolean(),
  backendStartupTimeoutMs: z.number().min(1),
  parallelCheck: z.boolean(), cadSmoke: z.boolean(), subagentCheck: z.boolean(), keepOpen: z.boolean(), viewports: z.boolean(),
  interactive: z.boolean(), conversationCheck: z.boolean(),
  userAgent: z.boolean(), userAgentCheck: z.boolean(), userPrompt: z.string(), userModel: z.string(), userMaxTurns: z.number().min(1), userMaxTokens: z.number().min(1),
  toolAgent: z.boolean(), toolPrompt: z.string(), toolModel: z.string(), toolMaxTokens: z.number().min(1), toolTimeoutMs: z.number().min(1),
  prepareOnly: z.boolean().default(false),
  // The task-owned parser validates simulator fields before any registration or model request.
  tasks: z.array(z.object({ id: z.string(), prompt: z.string(), turns: z.array(z.string()), catalog: z.string().default(''), sceneId: z.string().default(''), inputs: z.array(z.string()).default([]), toolAgent: z.any() })),
})
/** Settings for one original Web runtime, supplied by the process scheduler. */
export interface BatchConfig extends ResourceLimits {
  preset: string; sampleIndex: number; backendOrigin: string; backendDataDirectory: string; cadGateUrl: string; checkCoordinator: string
  repo: string; runtime: string; templateDirectory: string
  batch: string; output: string; model: string
  samples: number; concurrency: number; timeoutMs: number; maxTokens: number; check: boolean
  backendStartupTimeoutMs: number
  parallelCheck: boolean; cadSmoke: boolean; subagentCheck: boolean; keepOpen: boolean; viewports: boolean
  interactive: boolean; conversationCheck: boolean
  userAgent: boolean; userAgentCheck: boolean; userPrompt: string; userModel: string; userMaxTurns: number; userMaxTokens: number
  toolAgent: boolean; toolPrompt: string; toolModel: string; toolMaxTokens: number; toolTimeoutMs: number
  prepareOnly?: boolean
  tasks: SceneTask[]
}
interface Capture { directory: string; root: string; answer: string; toolErrorCount: number; turn: number; reason?: string | undefined }

/** Attach scheduling after the original application has finished booting.
 * @param ctx - CoServe's running Web host.
 * @param config - Validated batch configuration.
 */
export function apply(ctx: Context, config: BatchConfig): void {
  const ready = ctx.get('appReady')
  const appExit = ctx.get('appExit')
  if (!ready || !appExit) throw new Error('Rollouts must launch through dsh web')
  const exit = appExit
  const captures = new Map<string, Capture>()
  const active = new Set<Agent>()
  const userRuntimes = new Set<DeepSeekHarness>()
  const interactiveEnd = Promise.withResolvers<void>()
  let stopped = false
  const preparationCancellation = new AbortController()
  const preparation = new ConcurrencyLimit(config.prepareWorkers)
  const evaluation = new ConcurrencyLimit(config.evaluationWorkers)
  let work: Promise<void> | undefined
  const cadGate = config.cadGateUrl ? { url: config.cadGateUrl } : undefined
  let viewportBrowser: Awaited<ReturnType<typeof launchViewportBrowser>> | undefined
  const timeline = (phase: string, details: object = {}) => appendFileSync(join(config.runtime, 'timeline.jsonl'), JSON.stringify({ time: Date.now(), phase, ...details }) + '\n')
  ctx.on('session/event', (session, event) => {
    let capture = captures.get(session.id)
    if (!capture && session.header.parentSession) {
      capture = captures.get(session.header.parentSession)
      if (capture) captures.set(session.id, capture)
    }
    if (!capture) return
    const directory = session.id === capture.root ? capture.directory : join(capture.directory, 'children', session.id)
    mkdirSync(directory, { recursive: true })
    writeFileSync(join(directory, 'header.json'), JSON.stringify(session.header, null, 2))
    appendFileSync(join(directory, 'events.jsonl'), JSON.stringify(event) + '\n')
    if (event.type === 'tool/result' && event.data.message.isError) capture.toolErrorCount++
    if (event.type === 'approval/asked' || event.type === 'approval/decided') {
      appendFileSync(join(directory, 'approvals.jsonl'), JSON.stringify(event) + '\n')
      if (event.type === 'approval/asked') console.warn(`Session ${session.id} is waiting for approval from ${config.userAgent ? 'the paired user agent' : 'the DSH Web page'}: ${event.data.reason ?? event.data.toolName}`)
    }
    if (session.id === capture.root && event.type === 'assistant/message') {
      capture.answer = event.data.message.content.filter(block => block.type === 'text').map(block => block.text).join('')
      writeFileSync(join(directory, 'answer.txt'), capture.answer)
    }
    if (session.id === capture.root && event.type === 'turn/start') {
      capture.answer = ''
      capture.reason = undefined
      capture.turn++
    }
    if (session.id === capture.root && event.type === 'turn/end') {
      capture.reason = event.data.reason.kind
      const turnDirectory = join(directory, 'turns', String(capture.turn))
      mkdirSync(turnDirectory, { recursive: true })
      writeFileSync(join(turnDirectory, 'answer.txt'), capture.answer)
      writeFileSync(join(turnDirectory, 'status.json'), JSON.stringify({ finishReason: capture.reason, cumulativeToolErrorCount: capture.toolErrorCount }, null, 2))
    }
  })
  async function request(origin: string, path: string, projectName: string): Promise<unknown> {
    const response = await fetch(`${origin}${path}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: projectName }), signal: AbortSignal.timeout(30000),
    })
    if (!response.ok) throw new Error(`CAStudio ${path}: HTTP ${response.status}`)
    return response.json()
  }
  async function sample(task: SceneTask, index: number, worker: number): Promise<void> {
    const directory = join(config.output, task.id, config.batch, `sample-${index}`)
    mkdirSync(directory, { recursive: true })
    const sessionId = SessionId(`${config.batch}-${task.id}-${index}`)
    const capture: Capture = { directory, root: sessionId, answer: '', toolErrorCount: 0, turn: 0 }
    captures.set(sessionId, capture)
    timeline('sample-queued', { task: task.id, index, worker, sessionId })
    let releasePreparation: (() => void) | undefined
    let agent: Agent | undefined
    let timer: ReturnType<typeof setTimeout> | undefined
    let cancellation: Promise<void> | undefined
    let expired = false
    const backend = { origin: config.backendOrigin, dataDirectory: config.backendDataDirectory }
    let viewport: StudioViewport | undefined
    let releaseFixture: (() => void) | undefined
    let verifyConversation: (() => Promise<void>) | undefined
    let scene: ReturnType<typeof sceneRuntime> | undefined
    let sceneStarted = false
    let executionFailed = false
    let toolRuntime: Awaited<ReturnType<typeof installToolAgent>> | undefined
    try {
      if (stopped) return
      releasePreparation = await preparation.acquire(preparationCancellation.signal)
      if (stopped) return
      timeline('sample-start', { task: task.id, index, worker, sessionId })
      console.log(`worker-${worker} ${task.id}/${index}: preparing environment`)
      const preset = config.preset
      const origin = backend.origin
      const metadata = await ctx.agentPresets.resolve(preset)
      if (metadata.broken) throw new Error(metadata.broken)
      const availablePresets = (await ctx.agentPresets.list()).map(row => row.id)
      writeFileSync(join(directory, 'worker.json'), JSON.stringify({ worker, origin, dataDirectory: backend.dataDirectory, preset, availablePresets, pid: process.pid, home: process.env.COSERVE_HOME, temp: process.env.TEMP }, null, 2))
      const projectName = `Rollout ${config.batch} ${task.id}/${index}`
      const project = await request(origin, '/api/projects', projectName)
      if (!project || typeof project !== 'object' || !('id' in project) || typeof project.id !== 'string') throw new Error('Invalid CAStudio project response')
      const prepared = await request(origin, `/api/dsh/projects/${encodeURIComponent(project.id)}/prepare`, projectName)
      if (!prepared || typeof prepared !== 'object' || !('workspacePath' in prepared) || typeof prepared.workspacePath !== 'string') throw new Error('Invalid CAStudio prepared workspace')
      const projectRelative = relative(resolve(backend.dataDirectory, 'projects'), resolve(prepared.workspacePath))
      if (projectRelative.startsWith('..') || isAbsolute(projectRelative)) throw new Error('CAStudio returned a workspace outside the batch project directory')
      await stageTaskInputs(prepared.workspacePath, task.inputs ?? [])
      try { await prepareWorkspacePermissions(config.repo, prepared.workspacePath, directory) }
      catch (error) { stopped = true; throw error }
      if (stopped) return
      const workbenchUrl = `${origin}/?embedded=1&harness=dsh&project=${encodeURIComponent(project.id)}&client=${encodeURIComponent(sessionId)}`
      appendFileSync(join(prepared.workspacePath, 'AGENTS.md'), [
        '', '## 批量采样运行环境', '',
        `本次工作目录：${prepared.workspacePath}`,
        '业务输入文件放在本项目 inputs/；成果保存在本项目。每条采样使用自己的项目和工作目录。',
        `${shellTool} 工具的 workdir 参数必须是目录路径，不展开环境变量或 ~。省略 workdir 即在本次工作目录运行；需要其他目录时先取得真实绝对路径。`,
        config.viewports
          ? '调度器为本项目维护独立的后台 CAD 工作台页面，cad_workbench 已连接本项目。文件建模、构建和发布仍使用项目技能中的 HTTP API。'
          : '本项目未启动 CAD 视口。文件建模、构建、发布与导出使用项目技能中的 HTTP API；未连接工作台时不要调用视口操作。',
        `需要视口时可打开：${workbenchUrl}`, '',
      ].join('\n'))
      console.log(`worker-${worker} ${task.id}/${index}: CAD workbench ${workbenchUrl}`)
      if (viewportBrowser) viewport = await openStudioViewport(viewportBrowser, workbenchUrl, project.id)
      if (task.catalog || task.sceneId) {
        if (viewport) await viewport.ready()
        scene = sceneRuntime({ task, repo: config.repo, templateDirectory: config.templateDirectory, directory,
          backend: origin, dataRoot: backend.dataDirectory, project: project.id, workspace: prepared.workspacePath,
          runId: `${config.batch}-${task.id}-${index}`, sessionId, viewportReady: !!viewport, timeoutMs: config.timeoutMs })
        if (!await scene.prepare(preparationCancellation.signal)) throw new EnvironmentNotReadyError(directory)
        console.log(`${task.id}/${index}: environment READY`)
        timeline('environment-ready', { task: task.id, index, worker, sessionId })
        if (config.prepareOnly) return
      }
      releasePreparation()
      releasePreparation = undefined
      const workspace = await ctx.workspaceRegistry.create(prepared.workspacePath, `${task.id} / sample-${index}`)
      const created = await ctx.sessionController.create({ sessionId, workspaceId: workspace.id, agentPreset: preset })
      if (created.sessionId !== sessionId) throw new Error('Rollout unexpectedly reused another Session')
      await ctx.sessionController.rename({ sessionId, title: `${task.id} / sample-${index}` })
      await ctx.sessionController.selectModel({ sessionId, provider: 'deepseek-official', model: config.model })
      const found = await ctx.sessionController.resolveAgent(sessionId)
      if ('error' in found) throw found.error
      agent = found.agent
      agent.options.maxTokens = config.maxTokens
      active.add(agent)
      if (config.toolAgent && task.toolAgent) {
        const owner = agent
        toolRuntime = await installToolAgent(agent, task.toolAgent, {
          repo: config.repo, directory: join(directory, 'tool-agent'), prompt: config.toolPrompt, model: config.toolModel,
          maxTokens: config.toolMaxTokens, timeoutMs: config.toolTimeoutMs, startupTimeoutMs: config.backendStartupTimeoutMs,
          runtimes: userRuntimes, env: process.env, onFailure: () => {
            owner.cancel({ kind: 'user' })
            cancellation = ctx.subagents.drainDescendants([owner])
            void cancellation.catch(error => console.error('Mock tool environment cancellation failed:', error))
          },
        })
      }
      const skills = readdirSync(join(prepared.workspacePath, '.agents', 'skills'))
      const hasCadTool = ctx.tools.get('cad_workbench', agent) !== undefined
      writeFileSync(join(directory, 'setup.json'), JSON.stringify({
        worker, origin, workbenchUrl, dataDirectory: backend.dataDirectory,
        project, workspacePath: prepared.workspacePath, workspaceId: workspace.id, sessionId, preset: created.agentPreset,
        skills, cad_workbench: hasCadTool, prompt: task.prompt, turns: task.turns, interactive: config.interactive,
      }, null, 2))
      if (preset !== 'minimal' && (!hasCadTool || !skills.includes('castudio') || !skills.includes('cadflow'))) throw new Error('Original CoServe CAD composition is incomplete')
      if (scene) { await scene.start(); sceneStarted = true }
      if (config.userAgent) {
        const projectId = project.id
        const { runUserAgent } = await import('../user/user-agent.ts')
        const fixture = config.userAgentCheck ? await import('../checks/user-agent-check.ts') : undefined
        const outcome = await runUserAgent(ctx, agent, {
          directory, chatUrl: ctx.connection.authenticatedUrl(ctx.webApp.getAdvertisedUrl()), cadUrl: workbenchUrl, workspace: join(config.runtime, `worker-${worker}`, `${task.id}-${index}`, 'user-workspace'),
          prompt: config.userPrompt, task: task.turns.join('\n'), model: config.userModel,
          maxTurns: config.userMaxTurns, maxTokens: config.userMaxTokens, timeoutMs: config.timeoutMs,
          runtimes: userRuntimes, stopped: () => stopped, startupTimeoutMs: config.backendStartupTimeoutMs,
          fixtureMarker: config.userAgentCheck ? task.prompt : '',
          ...(fixture ? { fixture: (userId: string) => fixture.preparePairCheck(ctx, userId, agent!, task.prompt, projectId, directory) } : {}),
        })
        console.log(`${task.id}/${index}: paired user agent ${outcome.state}, ${outcome.completedTurns} CoServe turns`)
        toolRuntime?.assertHealthy()
        return
      }
      if (config.interactive) {
        timeline('interactive-ready', { sessionId, origin, project: project.id })
        writeFileSync(join(directory, 'status.json'), JSON.stringify({ state: 'interactive-ready', sessionId }))
        console.log(`${task.id}/${index}: ready for messages in the original Web session; CAD backend retained until process exit`)
        await interactiveEnd.promise
        toolRuntime?.assertHealthy()
        return
      }
      if (config.conversationCheck) {
        const { prepareConversationCheck } = await import('../checks/conversation-check.ts')
        const fixture = await prepareConversationCheck(ctx, agent, origin, project.id, directory)
        releaseFixture = fixture.dispose
        verifyConversation = fixture.verify
      }
      if (config.subagentCheck) {
        if (!viewportBrowser) throw new Error('--subagent-check requires COSERVE_CAD_VIEWPORTS=1')
        const { verifySubagents } = await import('../checks/subagent-check.ts')
        const report = await verifySubagents(ctx, agent, prepared.workspacePath, project.id, viewportBrowser, workbenchUrl)
        writeFileSync(join(directory, 'subagent-check.json'), JSON.stringify(report, null, 2))
        console.log(`${task.id}: spawn/fork CAD routing, workspace writes and child cancellation passed (no model API calls)`)
        return
      }
      let prompt = task.prompt
      if (cadGate) {
        const python = await prepareCadCheck(config.repo, prepared.workspacePath, origin, project.id, task.id, cadGate.url)
        prompt = `这是一个已准备好源文件的最小 CAD 并发验收任务。不要读取其他文件或技能，不要派子代理，不要调用视口。只调用一次 ${shellTool}，在默认工作目录执行 ${pythonCommand(python, 'cad-check.py')}。等待脚本完成，成功后只回复 CAD_OK，失败则报告错误。脚本会通过本项目 CAD 服务构建并发布长方体，保存 STEP/STL/GLB 和校验结果。`
        if (config.parallelCheck) {
          const result = await executeCheckTool(ctx, agent, shellTool, {
            description: 'Build and check the isolated CAD project',
            command: pythonCommand(python, 'cad-check.py'), timeoutMs: 180000,
          })
          writeFileSync(join(directory, 'tool-check.json'), JSON.stringify(result, null, 2))
        }
      }
      if (config.check) {
        console.log(`worker-${worker} ${task.id}/${index}: ${preset}, cad_workbench, ${skills.join(', ')}`)
        return
      }
      const plannedTurns = [...(cadGate ? [prompt] : task.turns)]
      for (const [turnIndex, turnPrompt] of plannedTurns.entries()) {
        if (stopped) return
        capture.reason = undefined
        capture.answer = ''
        expired = false
        const runningAgent = agent
        timer = setTimeout(() => {
          expired = true
          runningAgent.cancel({ kind: 'user' })
          cancellation = ctx.subagents.drainDescendants([runningAgent])
          void cancellation.catch(error => { console.error('Descendant cancellation failed:', error) })
        }, config.timeoutMs)
        timeline('prompt-start', { sessionId, turnIndex, modelRequest: !config.parallelCheck && !config.conversationCheck })
        if (!config.parallelCheck) await ctx.sessionController.prompt({
          sessionId, requestId: brandString<SessionRequestId>(randomUUID()), mode: 'queue',
          content: [{ type: 'text', text: turnPrompt }],
          clientTimeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
        }, new AbortController().signal)
        while (!config.parallelCheck) {
          await agent.whenIdle()
          const seq = agent.session.seq
          const children = await ctx.subagents.waitForTreeWork(agent)
          if (!children && agent.status === 'idle' && agent.session.seq === seq) break
        }
        if (config.parallelCheck) capture.reason = 'completed'
        toolRuntime?.assertHealthy()
        timeline('prompt-end', { sessionId, toolErrorCount: capture.toolErrorCount })
        writeFileSync(join(directory, 'status.json'), JSON.stringify({ finishReason: capture.reason, timedOut: expired, toolErrorCount: capture.toolErrorCount }, null, 2))
        if (expired || capture.reason !== 'completed') throw new Error(`Rollout ended: ${expired ? 'timeout' : capture.reason}; see events.jsonl`)
        clearTimeout(timer)
        timer = undefined
        if (scene && turnIndex === 0) {
          const followup = await scene.followup()
          if (followup) plannedTurns.push(followup)
        } else if (scene && turnIndex === 1) scene.followupSent()

      }
      await verifyConversation?.()
      if (config.conversationCheck) assert.equal(capture.reason, 'completed')
      if (cadGate) {
        if (viewport) {
          await viewport.ready(true)
          const state = await executeCheckTool(ctx, agent, 'cad_workbench', { action: 'state' })
          assert(state && typeof state === 'object' && 'project' in state)
          assert.deepEqual(state.project && typeof state.project === 'object' && 'id' in state.project ? state.project.id : null, project.id)
          const fit = await executeCheckTool(ctx, agent, 'cad_workbench', { action: 'fit', view: task.id === 'cad-small' ? 'top' : 'front' })
          const snapshot = await executeCheckTool(ctx, agent, 'cad_workbench', { action: 'snapshot' })
          writeFileSync(join(directory, 'viewport-check.json'), JSON.stringify({ state, fit, snapshot }, null, 2))
          await viewport.page.screenshot({ path: join(directory, 'workbench.png') })
        }
        const response = await fetch(`${config.checkCoordinator}/cad`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ marker: task.id, workspace: prepared.workspacePath, origin, project: project.id }),
          signal: AbortSignal.timeout(config.timeoutMs),
        })
        if (!response.ok) throw new Error(`Concurrent CAD verification failed: ${await response.text()}`)
        writeFileSync(join(config.runtime, 'validation.json'), await response.text())
      }
      console.log(`worker-${worker} ${task.id}/${index}: completed, ${capture.answer.length} answer characters, ${capture.toolErrorCount} tool errors`)
    } catch (error) {
      executionFailed = true
      try { toolRuntime?.assertHealthy() } catch (failure) { error = failure }
      if (error instanceof ToolEnvironmentError) writeFileSync(join(directory, 'environment-failure.json'), JSON.stringify({
        state: 'ENV_ERROR', component: 'tool-agent', task_id: task.id, message: error.message,
      }, null, 2))
      if (task.catalog && !sceneStarted && !(error instanceof EnvironmentNotReadyError)) {
        writeFileSync(join(directory, 'environment-failure.json'), JSON.stringify({
          state: 'ENV_NOT_READY', task_id: task.id, scene_id: task.sceneId, task_prompt_requests: 0,
          reason: error instanceof Error ? error.message : String(error), failed_at: new Date().toISOString(),
        }, null, 2))
      }
      throw error
    } finally {
      releasePreparation?.()
      if (timer) clearTimeout(timer)
      try {
        try {
          if (agent) {
            agent.cancel({ kind: 'user' })
            await ctx.subagents.drainDescendants([agent])
            await agent.whenIdle()
          }
          await cancellation
        } finally {
          if (scene && sceneStarted) {
            console.log(`${task.id}/${index}: waiting for evaluation`)
            const release = await evaluation.acquire()
            try {
              timeline('evaluation-start', { task: task.id, index, sessionId })
              await scene.finalize(expired ? 'timeout' : stopped ? 'cancelled' : executionFailed ? 'failed' : 'completed')
              const path = join(directory, 'evaluation.json')
              const grade: unknown = JSON.parse(readFileSync(path, 'utf8'))
              if (!grade || typeof grade !== 'object' || !('evaluation' in grade) || typeof grade.evaluation !== 'string') throw new Error(`Invalid evaluation result: ${path}`)
              console.log(`${task.id}/${index}: evaluation=${grade.evaluation}; ${path}`)
            } finally { release(); timeline('evaluation-end', { task: task.id, index, sessionId }) }
          }
        }
      } finally {
        try { await toolRuntime?.close() }
        finally {
          releaseFixture?.()
          try { await viewport?.close() }
          finally {
            if (agent) active.delete(agent)
            timeline('sample-end', { sessionId, task: task.id, index, worker })
          }
        }
      }
    }
  }
  async function run(): Promise<void> {
    if (config.viewports) viewportBrowser = await launchViewportBrowser()
    const queue = config.tasks.flatMap(task => Array.from({ length: config.samples }, (_, index) => ({ task, index: config.sampleIndex + index })))
    let next = 0
    let failed = false
    try { await Promise.all(Array.from({ length: Math.min(config.concurrency, queue.length) }, async (_, worker) => {
      while (!stopped) {
        const item = queue[next++]
        if (!item) return
        try { await sample(item.task, item.index, worker) }
        catch (error) {
          failed = true
          const directory = join(config.output, item.task.id, config.batch, `sample-${item.index}`)
          const message = error instanceof Error ? error.stack ?? error.message : String(error)
          writeFileSync(join(directory, 'error.txt'), message)
          writeFileSync(join(directory, 'failure.json'), JSON.stringify({
            worker, task: item.task.id, sample: item.index, time: new Date().toISOString(), message,
            kind: error instanceof ToolEnvironmentError ? 'environment_error' : 'rollout_error',
          }, null, 2))
          console.error(`${item.task.id}/${item.index}: ${message}`)
        }
      }
    })) } finally {
      await viewportBrowser?.close()
    }
    writeFileSync(join(config.runtime, 'batch-status.json'), JSON.stringify({ completedAt: new Date().toISOString(), failed, stopped }, null, 2))
    if (config.keepOpen) console.log(`Batch finished. Session history remains available at ${ctx.connection.authenticatedUrl(ctx.webApp.getAdvertisedUrl())}; press Ctrl+C to exit.`)
    else exit(failed || stopped ? 1 : 0)
  }
  const stopMessage = (message: unknown) => {
    if (message && typeof message === 'object' && 'type' in message && message.type === 'coserve-rollout-stop') exit(0)
  }
  process.on('message', stopMessage)
  ctx.effect(() => () => process.off('message', stopMessage), 'rollout.stop-message')
  ctx.effect(() => ready.onReady(() => {
    writeFileSync(join(config.runtime, 'web.json'), JSON.stringify({ url: ctx.connection.authenticatedUrl(ctx.webApp.getAdvertisedUrl()), batch: config.batch, pid: process.pid }, null, 2))
    process.send?.({ type: 'coserve-rollout-ready' })
    work = run().catch(error => { console.error(error); exit(1) })
  }), 'rollout.ready')
  ctx.effect(() => async () => {
    stopped = true
    preparationCancellation.abort()
    interactiveEnd.resolve()
    const userClosures = [...userRuntimes].map(runtime => runtime.close())
    const usersClosed = Promise.allSettled(userClosures)
    for (const agent of active) agent.cancel({ kind: 'user' })
    try { await ctx.subagents.drainDescendants([...active]) }
    finally {
      for (const result of await usersClosed) if (result.status === 'rejected') console.error('Independent model runtime shutdown failed:', result.reason)
      await work
    }
  }, 'rollout.shutdown')
}

/** 管理批次共用的 DSH Web 应用和 CAStudio 服务的启动与关闭。 */
import { spawn, type ChildProcess } from 'node:child_process'
import { writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { startStudioWorker } from './studio-worker.ts'
import type { BatchConfig } from './rollout-plugin.ts'
import { startCheckCoordinator } from '../checks/process-check-coordinator.ts'
import { numericalThreadEnvironment } from '../../../castudio/server/process.ts'
import { rolloutModelPatch } from './model-config.ts'

/** Launch the native multi-session Web profile; stop services after Web exit.
 * @param config - All tasks and the shared concurrency limit.
 * @param options - Startup deadline and browser-opening preference.
 * @returns The Web application's exit status, or one after cancellation.
 */
export async function launchSharedHost(config: BatchConfig, options: { startupTimeoutMs: number; noOpen: boolean }): Promise<number> {
  const controller = new AbortController()
  const stop = () => controller.abort()
  process.on('SIGINT', stop)
  process.on('SIGTERM', stop)
  let backend: Awaited<ReturnType<typeof startStudioWorker>> | undefined
  let coordinator: Awaited<ReturnType<typeof startCheckCoordinator>> | undefined
  try {
    coordinator = await startCheckCoordinator(config)
    backend = await startStudioWorker({ repo: config.repo, templateDirectory: config.templateDirectory,
      dataDirectory: join(config.runtime, 'castudio'), logDirectory: config.runtime, startupTimeoutMs: config.backendStartupTimeoutMs,
      resources: config })
    if (controller.signal.aborted) return 1
    const patch = join(config.runtime, 'rollout.patch.json')
    const hostConfig: BatchConfig = { ...config, backendOrigin: backend.origin, backendDataDirectory: backend.dataDirectory,
      cadGateUrl: coordinator.cadGateUrl, checkCoordinator: coordinator.url }
    await writeFile(patch, JSON.stringify([
      { id: 'ui-castudio', config: { url: backend.origin } },
      ...rolloutModelPatch([config.model, config.userModel], config.maxTokens),
      { id: 'agent-default-model', config: { provider: 'deepseek-official', model: config.model } },
      { insert: [{ id: 'coserve-rollout', name: pathToFileURL(join(config.repo, 'Coserve_rollout/src/runtime/rollout-plugin.ts')).href, config: hostConfig }] },
    ], null, 2))
    const code = await runHost(config.repo, patch, { ...process.env,
      ...numericalThreadEnvironment(config.numericalThreads),
      COSERVE_HOME: join(config.runtime, 'home'), COSERVE_CASTUDIO_URL: backend.origin,
      STUDIO_DATA_DIR: backend.dataDirectory, COSERVE_CHECK_COORDINATOR: coordinator.url,
      DEEPSEEK_API_KEY: process.env.COSERVE_API_KEY ?? process.env.DEEPSEEK_API_KEY ?? '',
      DEEPSEEK_BASE_URL: process.env.COSERVE_BASE_URL ?? process.env.DEEPSEEK_BASE_URL ?? 'https://api.deepseek.com/anthropic',
    }, controller.signal, options)
    return controller.signal.aborted ? 1 : code
  } catch (error) {
    await writeFile(join(config.runtime, 'batch-status.json'), JSON.stringify({ failed: true, stopped: controller.signal.aborted,
      completedAt: new Date().toISOString(), message: error instanceof Error ? error.message : String(error) }, null, 2))
    throw error
  } finally {
    try { await backend?.stop() }
    finally {
      try { await coordinator?.close() }
      finally { process.off('SIGINT', stop); process.off('SIGTERM', stop) }
    }
  }
}

/** Own the original CLI process and its descendants until exit or cancellation. */
function runHost(repo: string, patch: string, env: NodeJS.ProcessEnv, signal: AbortSignal,
  options: { startupTimeoutMs: number; noOpen: boolean }): Promise<number> {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ['--import', 'tsx/esm', join(repo, 'apps/cli/lib/bin.js'),
      '--profile', 'web', '--patch', patch, ...(options.noOpen ? ['--no-open'] : []), '--port', '0'], {
      cwd: repo, env, windowsHide: true, detached: process.platform !== 'win32', stdio: ['ignore', 'inherit', 'inherit', 'ipc'],
    })
    let closed = false
    let stopping = false
    let startupError: Error | undefined
    let forced: ReturnType<typeof setTimeout> | undefined
    const stop = () => {
      if (closed || stopping) return
      stopping = true
      if (child.connected) child.send({ type: 'coserve-rollout-stop' }, () => { /* Deadline below owns failed IPC delivery. */ })
      forced = setTimeout(() => killTree(child), 15000)
    }
    const deadline = setTimeout(() => { startupError = new Error(`CoServe host startup timed out; see ${patch}`); stop() }, options.startupTimeoutMs)
    child.on('message', message => {
      if (message && typeof message === 'object' && 'type' in message && message.type === 'coserve-rollout-ready') clearTimeout(deadline)
    })
    signal.addEventListener('abort', stop, { once: true })
    child.once('error', error => { startupError = error })
    child.once('close', code => {
      closed = true
      clearTimeout(deadline)
      clearTimeout(forced)
      signal.removeEventListener('abort', stop)
      if (startupError) reject(startupError)
      else resolve(code ?? 1)
    })
    if (signal.aborted) stop()
  })
}

/** Terminate only this host's process tree after graceful shutdown expires. */
function killTree(child: ChildProcess): void {
  if (!child.pid) return
  if (process.platform === 'win32') {
    const killer = spawn('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore' })
    killer.on('error', error => { console.error('Host process-tree termination failed:', error); child.kill() })
  } else {
    try { process.kill(-child.pid, 'SIGKILL') }
    catch (error) { if (!(error instanceof Error && 'code' in error && error.code === 'ESRCH')) console.error('Host process-tree termination failed:', error) }
  }
}

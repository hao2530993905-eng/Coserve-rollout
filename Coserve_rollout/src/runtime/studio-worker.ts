/** 准备独立后端数据目录与解释器配置，并管理 CAStudio 服务进程。 */
import { copyFile, mkdir, readFile, writeFile } from 'node:fs/promises'
import { appendFileSync, writeFileSync, existsSync } from 'node:fs'
import { join, resolve } from 'node:path'
import { startCAStudioService } from '../../../apps/desktop/src/castudio-service.ts'
import type { CAStudioService } from '../../../apps/desktop/src/castudio-service.ts'
import { numericalThreadEnvironment } from '../../../castudio/server/process.ts'
import type { ResourceLimits } from './resources.ts'

/** A batch backend, stopped through the desktop's process-tree owner. */
export interface StudioWorker {
  origin: string
  dataDirectory: string
  stop(): Promise<void>
}

/** Start a fresh backend using the installed CAD runtime configuration.
 * @param options - Repo, configuration source, and batch-owned data directory.
 * @returns Backend identity and its idempotent process-tree disposer.
 */
export async function startStudioWorker(options: {
  repo: string; templateDirectory: string; dataDirectory: string; logDirectory: string; startupTimeoutMs: number; quiet?: boolean; port?: number
  resources?: ResourceLimits
}): Promise<StudioWorker> {
  const logPath = join(options.logDirectory, 'backend.log')
  await mkdir(options.logDirectory, { recursive: true })
  writeFileSync(logPath, '')
  const dataDirectory = resolve(options.dataDirectory)
  const temp = join(dataDirectory, 'tmp')
  await mkdir(temp, { recursive: true })
  let copied = 0
  // Only interpreter/solver configuration is copied; projects, credentials and caches are not.
  for (const name of ['runtime.json', 'parametric-runtime.json', 'structural-runtime.json', 'thermal-runtime.json', 'cylinder-runtime.json']) {
    try { await copyFile(join(options.templateDirectory, name), join(dataDirectory, name)); copied++ }
    catch (error) {
      if (!(error instanceof Error && 'code' in error && error.code === 'ENOENT')) throw error
    }
  }
  if (copied === 0) throw new Error(`No CAD runtime configuration found in ${options.templateDirectory}; set COSERVE_CASTUDIO_TEMPLATE_DIR to the configured CAStudio data directory`)
  if (!existsSync(join(dataDirectory, 'runtime.json')) && existsSync(join(dataDirectory, 'parametric-runtime.json'))) {
    const runtime: unknown = JSON.parse(await readFile(join(dataDirectory, 'parametric-runtime.json'), 'utf8'))
    if (!runtime || typeof runtime !== 'object' || !('python' in runtime) || typeof runtime.python !== 'string') throw new Error('parametric-runtime.json must name its Python executable')
    await writeFile(join(dataDirectory, 'runtime.json'), JSON.stringify({ executable: runtime.python }))
    appendFileSync(logPath, `CAD build runtime uses configured parametric Python: ${runtime.python}\n`)
  }
  const origin = `http://127.0.0.1:${options.port ?? 0}`
  const service: CAStudioService = startCAStudioService({
    origin, executable: process.execPath,
    readyTimeoutMs: options.startupTimeoutMs,
    environment: {
      ...process.env, COSERVE_CASTUDIO_DIR: join(options.repo, 'castudio'),
      ...(options.resources ? { ...numericalThreadEnvironment(options.resources.numericalThreads), COSERVE_COMPUTE_WORKERS: String(options.resources.computeWorkers) } : {}),
      COSERVE_CASTUDIO_AUTOSTART: '1', STUDIO_DATA_DIR: dataDirectory,
      STUDIO_HMR: '0',
      TEMP: temp, TMP: temp, TMPDIR: temp,
    },
    log: (level, message) => {
      const line = `${new Date().toISOString()} [${level}] [${origin}] ${message}`
      try { appendFileSync(logPath, line + '\n') }
      catch (error) { console.error(`Cannot append CAStudio log ${logPath}:`, error) }
      if (!options.quiet) console[level === 'info' ? 'log' : level](line)
    },
  })
  try {
    const state = await service.outcome
    if (state !== 'running') throw new Error(`CAStudio startup failed: ${state} (${origin}); see ${logPath}`)
    return { origin: service.origin, dataDirectory, stop: () => service.stop() }
  } catch (error) {
    await service.stop()
    throw error
  }
}

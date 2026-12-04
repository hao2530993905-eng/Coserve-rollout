/** 调用 Python 场景运行时，完成目录加载、环境准备、取证和验收。 */
import { readFile } from 'node:fs/promises'
import { appendFileSync } from 'node:fs'
import { join } from 'node:path'
import { runProcess } from '../../../castudio/server/process.ts'
import type { ToolTaskConfig } from '../tool/task-config.ts'

/** Native task identity retained by every scheduler layer. */
export interface SceneTask {
  id: string
  prompt: string
  turns: string[]
  catalog?: string | undefined
  sceneId?: string | undefined
  inputs?: string[] | undefined
  toolAgent?: ToolTaskConfig | undefined
}

/** Preparation failed before a task prompt was sent; detailed evidence is already retained. */
export class EnvironmentNotReadyError extends Error {
  constructor(directory: string) { super(`ENV_NOT_READY; no task prompt was sent; see ${join(directory, 'environment-failure.json')}`) }
}

/** Locate the configured CAD interpreter without importing or running submitted source.
 * @param templateDirectory - Original CAStudio runtime configuration directory.
 * @returns The configured Python executable.
 */
export async function scenePython(templateDirectory: string): Promise<string> {
  const value: unknown = JSON.parse(await readFile(join(templateDirectory, 'parametric-runtime.json'), 'utf8'))
  if (!value || typeof value !== 'object' || !('python' in value) || typeof value.python !== 'string') throw new Error('Scene runtime requires parametric-runtime.json with its CAD Python executable')
  return value.python
}

/** Run a finite worker with output retained on the scheduler side.
 * @param options - Trusted worker arguments, working directory and log file.
 * @returns Exit code; nonzero codes distinguish preparation and evaluation errors.
 */
export async function sceneCommand(options: { repo: string; templateDirectory: string; args: string[]; log: string;
  signal?: AbortSignal | undefined; threads?: number; timeoutMs?: number | undefined }): Promise<number> {
  const python = await scenePython(options.templateDirectory)
  const result = await runProcess(python, ['-X', 'utf8', '-m', 'task_runtime', ...options.args], {
    cwd: join(options.repo, 'Coserve_rollout'), ...(options.signal ? { signal: options.signal } : {}),
    ...(options.threads !== undefined ? { threads: options.threads } : {}),
    timeout: options.timeoutMs ?? 900000, output: text => appendFileSync(options.log, text),
  })
  if (result.timedOut) throw new Error('Scene runtime timed out; inspect the scheduler log')
  if (options.signal?.aborted) throw new Error('Scene runtime cancelled')
  return result.code ?? 2
}

/** Bind one prepared scene to its original Web Session and common finalization.
 * @param options - This sample's actual backend and project bindings.
 * @returns Prepare/start/followup/finalize operations sharing those bindings.
 */
export function sceneRuntime(options: {
  task: SceneTask; repo: string; templateDirectory: string; directory: string; backend: string
  dataRoot: string; project: string; workspace: string; runId: string; sessionId: string; viewportReady: boolean; timeoutMs: number
  signal?: AbortSignal | undefined
}) {
  if (!options.task.catalog || !options.task.sceneId) throw new Error('Scene requires both catalog and sceneId')
  const common = ['--catalog', options.task.catalog, '--task-id', options.task.id, '--output', options.directory, '--session-id', options.sessionId]
  const command = (command: string, extra: string[] = [], signal?: AbortSignal) => sceneCommand({ ...options, signal, timeoutMs: options.timeoutMs + 60000,
    args: [command, ...common, ...extra], log: join(options.directory, 'scene-runtime.log') })
  return {
    async prepare(signal?: AbortSignal): Promise<boolean> {
      const code = await command('prepare', ['--backend', options.backend, '--data-root', options.dataRoot,
        '--project', options.project, '--workspace', options.workspace, '--run-id', options.runId,
        ...(options.viewportReady ? ['--viewport-ready'] : [])], signal)
      if (code === 3) return false
      if (code !== 0) throw new Error(`Scene preparation worker exited ${code}; see scene-runtime.log`)
      return true
    },
    async start(): Promise<void> {
      if (await command('start') !== 0) throw new Error('Scene execution start failed; see scene-runtime.log')
    },
    async followup(): Promise<string | undefined> {
      const catalog: unknown = JSON.parse(await readFile(options.task.catalog!, 'utf8'))
      if (!catalog || typeof catalog !== 'object' || !('tasks' in catalog) || !catalog.tasks || typeof catalog.tasks !== 'object') throw new Error('Invalid scene catalog')
      const task: unknown = Reflect.get(catalog.tasks, options.task.id)
      if (!task || typeof task !== 'object' || !('interaction' in task) || !task.interaction) return undefined
      if (await command('first-delivery') !== 0) throw new Error('First-delivery gate failed; follow-up was not sent; see scene-runtime.log')
      if (!('scene' in task) || !task.scene || typeof task.scene !== 'object' || !('user_side_dialogue' in task.scene) || !Array.isArray(task.scene.user_side_dialogue)) throw new Error('Missing user-side dialogue')
      const message: unknown = task.scene.user_side_dialogue[0]
      if (!message || typeof message !== 'object' || !('message' in message) || typeof message.message !== 'string') throw new Error('Invalid follow-up message')
      return message.message
    },
    followupSent(): void {
      appendFileSync(join(options.directory, 'dialogue.jsonl'), JSON.stringify({ turn: 2, session_id: options.sessionId, project_id: options.project, at: new Date().toISOString() }) + '\n')
    },
    async finalize(execution: 'completed' | 'failed' | 'cancelled' | 'timeout'): Promise<void> {
      const code = await command('finalize', ['--execution', execution, '--settle-timeout', String(options.timeoutMs / 1000)])
      if (code !== 0) throw new Error(`Evidence/grade worker exited ${code}; see scene-runtime.log and evaluation.json`)
    },
  }
}

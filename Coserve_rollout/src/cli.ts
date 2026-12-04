/** 解析启动参数和任务配置，启动 rollout 批次或执行离线重验。 */
import { mkdir, readFile } from 'node:fs/promises'
import { existsSync } from 'node:fs'
import { loadEnvFile } from 'node:process'
import { resolve, join } from 'node:path'
import { rolloutRoot as root, repositoryRoot as repo } from './paths.ts'
import { homedir } from 'node:os'
import { randomUUID } from 'node:crypto'
import { launchSharedHost } from './runtime/shared-host.ts'
import { sceneCommand, type SceneTask } from './engineering/task-runtime.ts'
import { resourceLimits } from './runtime/resources.ts'
import { loadToolTask } from './tool/task-config.ts'

if (existsSync(join(root, '.env'))) loadEnvFile(join(root, '.env'))
const resources = resourceLimits(process.env)
const check = process.argv.includes('--check')
const smoke = process.argv.includes('--smoke')
const parallelCheck = process.argv.includes('--parallel-check')
const cadSmoke = process.argv.includes('--cad-smoke')
const subagentCheck = process.argv.includes('--subagent-check')
if (process.argv.includes('--scope-check')) throw new Error('--scope-check belongs to the archived isolation implementation; use --parallel-check for project concurrency')
const conversationCheck = process.argv.includes('--conversation-check')
const interactive = process.argv.includes('--interactive')
const userAgentCheck = process.argv.includes('--user-agent-check')
const userAgent = process.argv.includes('--user-agent') || userAgentCheck
const toolAgent = process.argv.includes('--tool-agent')
if (toolAgent && (check || smoke || parallelCheck || cadSmoke || subagentCheck || conversationCheck || userAgentCheck)) throw new Error('--tool-agent cannot be combined with check modes')
if (userAgent && (interactive || check || smoke || parallelCheck || cadSmoke || subagentCheck || conversationCheck)) throw new Error('--user-agent cannot be combined with interactive or other check modes')
if (interactive && (check || smoke || parallelCheck || cadSmoke || subagentCheck || conversationCheck || process.argv.includes('--exit-after'))) throw new Error('--interactive cannot be combined with checks or --exit-after')
const viewports = process.env.COSERVE_CAD_VIEWPORTS !== '0'
const keepOpen = interactive || process.argv.includes('--keep-open')
const batch = randomUUID()
const runtime = join(root, '.runtime', batch)
await mkdir(runtime, { recursive: true })
const templateDirectory = resolve(process.env.COSERVE_CASTUDIO_TEMPLATE_DIR
  ?? process.env.STUDIO_DATA_DIR
  ?? join(process.env.COSERVE_HOME ?? join(homedir(), '.coserve'), 'castudio'))
const argument = (name: string): string | undefined => {
  const index = process.argv.indexOf(name)
  if (index < 0) return undefined
  const value = process.argv[index + 1]
  if (!value || value.startsWith('--')) throw new Error(`${name} requires a value`)
  return value
}
const catalogPath = argument('--task-catalog')
const tasksFile = resolve(repo, argument('--tasks-file') ?? join(root, 'config/tasks.json'))
if (catalogPath && process.argv.includes('--tasks-file')) throw new Error('--tasks-file and --task-catalog cannot be combined')
const requestedTask = argument('--task-id')
const requestedScene = argument('--scene-id')
const prepareOnly = process.argv.includes('--prepare-only')
const regrade = argument('--regrade')
if (!catalogPath && (requestedScene || prepareOnly)) throw new Error('Scene selection and --prepare-only require --task-catalog')
if (catalogPath && toolAgent) throw new Error('--tool-agent currently requires an ordinary --tasks-file')
if (catalogPath && (check || smoke || parallelCheck || cadSmoke || subagentCheck || conversationCheck || userAgent || interactive)) throw new Error('A scene catalog uses its own fixed public prompt and user-side dialogue; do not combine it with checks, --user-agent or --interactive')
if (regrade) {
  const destination = resolve(argument('--evaluation-output') ?? join(regrade, '..', 'regrade.json'))
  process.exitCode = await sceneCommand({ repo, templateDirectory, threads: resources.numericalThreads,
    args: ['evaluate', '--evidence', resolve(regrade), '--output', destination],
    log: join(runtime, 'regrade.log') })
  console.log(`Evaluation result: ${destination}`)
  console.log(`Regrade log: ${join(runtime, 'regrade.log')}`)
} else {
{
  let catalogTasks: unknown
  if (catalogPath) {
    const file = resolve(catalogPath)
    const generated = join(runtime, 'catalog-tasks.json')
    const code = await sceneCommand({ repo, templateDirectory, threads: resources.numericalThreads, args: ['catalog', '--catalog', file, '--output', generated], log: join(runtime, 'catalog.log') })
    if (code !== 0) throw new Error(`Catalog validation failed; see ${join(runtime, 'catalog.log')}`)
    catalogTasks = JSON.parse(await readFile(generated, 'utf8'))
  }
  const input: unknown = catalogPath ? catalogTasks : userAgentCheck
    ? [{ id: 'pair-a', prompt: 'PAIR_A' }, { id: 'pair-b', prompt: 'PAIR_B' }]
    : conversationCheck
    ? [{ id: 'conversation', turns: ['Remember FIRST_MARKER.', 'Recall the previous message.'] }]
    : parallelCheck || cadSmoke || subagentCheck
    ? [{ id: 'cad-small', prompt: '' }, { id: 'cad-large', prompt: '' }].map(task => ({ ...task, prompt: 'Run the prepared CAD check.' }))
    : check || smoke
    ? [{ id: check ? 'check' : 'smoke', prompt: 'Reply with exactly OK. Do not use tools.' }]
    : JSON.parse(await readFile(tasksFile, 'utf8'))
  if (!Array.isArray(input) || input.length === 0 || !input.every(task =>
    task && typeof task.id === 'string' && /^[a-zA-Z0-9_-]+$/.test(task.id)
    && (task.inputs === undefined || (Array.isArray(task.inputs) && task.inputs.every((path: unknown) => typeof path === 'string' && path.trim())))
    && ((typeof task.prompt === 'string' && task.prompt.trim() && task.turns === undefined)
      || (task.prompt === undefined && Array.isArray(task.turns) && task.turns.length > 0 && task.turns.every((turn: unknown) => typeof turn === 'string' && turn.trim()))))) throw new Error('Each task requires a safe id and either prompt or a non-empty turns array of strings')
  let tasks: SceneTask[] = await Promise.all(input.filter(task => !requestedTask || task.id === requestedTask).map(async task => ({ id: task.id, prompt: task.prompt ?? task.turns[0], turns: task.turns ?? [task.prompt],
    toolAgent: await loadToolTask(task, tasksFile, toolAgent),
    ...(task.inputs ? { inputs: task.inputs.map((path: string) => resolve(repo, path)) } : {}),
    ...(catalogPath ? { catalog: resolve(catalogPath), sceneId: task.sceneId } : {}) })))
  if (requestedTask) tasks = tasks.filter(task => task.id === requestedTask)
  if (requestedScene) tasks = tasks.filter(task => task.sceneId === requestedScene)
  if (tasks.length === 0) throw new Error('No task matches the requested task/scene IDs')
  if (toolAgent && !tasks.some(task => task.toolAgent)) throw new Error('--tool-agent 需要任务显式提供 tools 或 toolConfig，不会推断或接管现有工具')
  if (new Set(tasks.map(task => task.id)).size !== tasks.length) throw new Error('Task ids must be unique')
  const samples = check || smoke || parallelCheck || cadSmoke || subagentCheck || conversationCheck || userAgentCheck ? 1 : Number(process.env.COSERVE_SAMPLES ?? (catalogPath ? 1 : 4))
  const concurrency = parallelCheck || cadSmoke || subagentCheck || userAgentCheck ? 2 : Number(process.env.COSERVE_WORKERS ?? process.env.COSERVE_CONCURRENCY ?? 2)
  const timeoutMs = Number(process.env.COSERVE_ROLLOUT_TIMEOUT_MS ?? 900000)
  const startupTimeoutMs = Number(process.env.COSERVE_STARTUP_TIMEOUT_MS ?? 120000)
  const backendStartupTimeoutMs = Number(process.env.COSERVE_BACKEND_STARTUP_TIMEOUT_MS ?? 120000)
  const maxTokens = Number(process.env.COSERVE_MAX_TOKENS ?? 49152)
  const userMaxTurns = userAgentCheck ? 2 : Number(process.env.COSERVE_USER_MAX_TURNS ?? 3)
  const userMaxTokens = Number(process.env.COSERVE_USER_MAX_TOKENS ?? 1024)
  const userPrompt = userAgent ? await readFile(resolve(root, process.env.COSERVE_USER_PROMPT_FILE ?? 'config/user-agent-prompt.txt'), 'utf8') : ''
  const toolPrompt = toolAgent ? await readFile(resolve(root, process.env.COSERVE_TOOL_PROMPT_FILE ?? 'config/tool-agent-prompt.txt'), 'utf8') : ''
  const toolMaxTokens = Number(process.env.COSERVE_TOOL_MAX_TOKENS ?? 8192)
  const toolTimeoutMs = Number(process.env.COSERVE_TOOL_TIMEOUT_MS ?? 120000)
  if (toolAgent && !toolPrompt.trim()) throw new Error('Tool agent prompt file is empty')
  if (userAgent && !userPrompt.trim()) throw new Error('User agent prompt file is empty')
  for (const value of [samples, concurrency, timeoutMs, startupTimeoutMs, backendStartupTimeoutMs, maxTokens, userMaxTurns, userMaxTokens, toolMaxTokens, toolTimeoutMs]) {
    if (!Number.isSafeInteger(value) || value < 1) throw new Error('Samples, concurrency and timeout must be positive integers')
  }
  if (interactive && tasks.length * samples > concurrency) throw new Error('Interactive Sessions occupy a slot until exit: set COSERVE_WORKERS >= task count × COSERVE_SAMPLES')
  const preset = process.env.COSERVE_AGENT_PRESET ?? 'standard'
  if (!['standard', 'ptc', 'minimal', 'cordis'].includes(preset)) throw new Error('COSERVE_AGENT_PRESET must be standard, ptc, minimal or cordis')
  if (preset === 'minimal' && (parallelCheck || cadSmoke || subagentCheck || userAgentCheck)) throw new Error('CAD tool checks require standard, ptc or cordis')
  console.log(`Batch ${batch}: original web profile / ${preset}; ${tasks.length * samples} samples, up to ${concurrency} concurrent Sessions in one Web application`)
  console.log(`CAD runtime configuration source: ${templateDirectory}`)
  console.log(`Resource limits: prepare=${resources.prepareWorkers}, backend compute=${resources.computeWorkers}, evaluation=${resources.evaluationWorkers}, numerical threads=${resources.numericalThreads}`)
  process.exitCode = await launchSharedHost({
    repo, runtime, templateDirectory, batch, output: join(root, 'output'), tasks, samples, concurrency,
    timeoutMs, backendStartupTimeoutMs, maxTokens, check, parallelCheck, cadSmoke, subagentCheck, keepOpen, viewports,
    interactive, conversationCheck, userAgent, userAgentCheck, userPrompt, userMaxTurns, userMaxTokens,
    toolAgent, toolPrompt, toolMaxTokens, toolTimeoutMs,
    toolModel: process.env.COSERVE_TOOL_MODEL ?? process.env.COSERVE_MODEL ?? 'deepseek-flash',
    userModel: process.env.COSERVE_USER_MODEL ?? process.env.COSERVE_MODEL ?? 'deepseek-flash',
    model: process.env.COSERVE_MODEL ?? 'deepseek-flash', preset, sampleIndex: 0,
    backendOrigin: '', backendDataDirectory: '', cadGateUrl: '', checkCoordinator: '',
    prepareOnly, ...resources,
  }, { startupTimeoutMs, noOpen: process.argv.includes('--no-open') })
}
}

/** 启动真实 CAStudio 后端，运行无需模型调用的场景与验收集成检查。 */
import { spawn } from 'node:child_process'
import { mkdir, open } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { rolloutRoot as root, repositoryRoot as repo } from '../../src/paths.ts'
import { homedir } from 'node:os'
import { randomUUID } from 'node:crypto'
import { startStudioWorker } from '../../src/runtime/studio-worker.ts'
import { scenePython } from '../../src/engineering/task-runtime.ts'

const output = join(root, 'output/selected8-validation', randomUUID())
const templateDirectory = resolve(process.env.COSERVE_CASTUDIO_TEMPLATE_DIR ?? join(homedir(), '.coserve/castudio'))
await mkdir(output, { recursive: true })
const backend = await startStudioWorker({ repo, templateDirectory,
  dataDirectory: join(output, 'backend'), logDirectory: output, startupTimeoutMs: 120000 })
try {
  const python = await scenePython(templateDirectory)
  const log = await open(join(output, 'integration.log'), 'w')
  try {
    process.exitCode = await new Promise<number>((done, reject) => {
      const child = spawn(python, ['-X', 'utf8', '-m', 'task_runtime.integration', '--backend', backend.origin,
        '--data-root', backend.dataDirectory, '--output', output, ...['--thermal','--robust','--dialogue','--parameters'].filter(flag => process.argv.includes(flag))],
      { cwd: root, windowsHide: true, stdio: ['ignore', log.fd, log.fd] })
      child.once('error', reject)
      child.once('close', code => done(code ?? 1))
    })
  } finally { await log.close() }
} finally { await backend.stop() }
console.log(`Real backend control results: ${output}`)

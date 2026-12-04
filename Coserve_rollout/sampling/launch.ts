/** 启动独立 CAStudio 后端，再以正式 Web profile 启动完整 CoServe Agent。 */
import { spawn } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { startStudioWorker } from '../src/runtime/studio-worker.ts'
import { rolloutModelPatch } from '../src/runtime/model-config.ts'
import type { Config } from './service.ts'

const config: Omit<Config, 'backendUrl'> & { dshBin: string; templateDirectory: string } = JSON.parse(readFileSync(process.argv[2]!, 'utf8'))
const backend = await startStudioWorker({ repo: config.repo, templateDirectory: config.templateDirectory,
  dataDirectory: join(config.directory, 'castudio'), logDirectory: config.directory, startupTimeoutMs: 90000 })
try {
  const { dshBin, templateDirectory: _templateDirectory, ...serviceConfig } = config
  const patch = join(config.directory, 'web.patch.json')
  writeFileSync(patch, JSON.stringify([
    ...rolloutModelPatch([config.model], config.maxTokens),
    { id: 'agent-default-model', config: { provider: 'deepseek-official', model: config.model } },
    { id: 'ui-castudio', config: { url: backend.origin } },
    { insert: [{ id: 'general-sampling-service', name: pathToFileURL(join(config.repo, 'Coserve_rollout/sampling/service.ts')).href,
      config: { ...serviceConfig, backendUrl: backend.origin } }] },
  ], null, 2))
  const javascript = /\.[cm]?js$/.test(dshBin)
  const args = ['--profile', 'web', '--patch', patch, '--no-open', '--port', '0']
  const child = spawn(javascript ? process.execPath : dshBin,
    javascript ? ['--import', 'tsx/esm', dshBin, ...args] : args, {
      cwd: config.repo, windowsHide: true, stdio: 'inherit',
      env: { ...process.env, COSERVE_CASTUDIO_URL: backend.origin, STUDIO_DATA_DIR: backend.dataDirectory },
    })
  process.exitCode = await new Promise<number>((resolve, reject) => {
    child.once('error', reject)
    child.once('close', code => resolve(code ?? 1))
  })
} finally {
  await backend.stop()
}

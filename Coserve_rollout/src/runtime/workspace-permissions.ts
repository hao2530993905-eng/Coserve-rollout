/** 为每条采样准备工作目录及其终端、文件访问权限配置。 */
import { spawn } from 'node:child_process'
import { mkdir, open, readFile, readdir } from 'node:fs/promises'
import { join } from 'node:path'
import { resolvePwshPath } from '../../../packages/shell/pwsh-local/src/resolve.ts'

/** Repair only this workspace before any model tools run; retain recovery records.
 * @param repo - Repository containing the original diagnostic script.
 * @param workspace - This sample's workspace, also the repair limit.
 * @param output - Sample output directory for logs and recovery records.
 * @returns Resolves on a complete diagnostic run; rejects on partial or failed repair.
 */
export async function prepareWorkspacePermissions(repo: string, workspace: string, output: string): Promise<void> {
  if (process.platform !== 'win32') return
  const recovery = join(output, 'acl-recovery')
  await mkdir(recovery, { recursive: true })
  const logPath = join(output, 'permissions.log')
  const log = await open(logPath, 'w')
  // Let the selected PowerShell version establish its own module search path.
  const environment = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/KEY|PASSWORD|SECRET|TOKEN/i.test(key) && key.toLowerCase() !== 'psmodulepath'))
  const executable = resolvePwshPath(undefined, environment)
  const script = join(repo, 'packages/sandbox/sandbox-windows-acl/assets/diagnose-windows-sandbox-acl/scripts/diagnose-windows-sandbox-acl.ps1')
  try {
    await log.write(`PowerShell executable: ${executable}\nWorkspace: ${workspace}\n`)
    await new Promise<void>((done, reject) => {
      // Execution policy applies only to this trusted repair process, not model tools.
      const child = spawn(executable, ['-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-File', script,
        '-Path', workspace, '-AllowRoot', workspace, '-Out', recovery], {
        windowsHide: true, env: environment, stdio: ['ignore', log.fd, log.fd],
      })
      child.once('error', reject)
      child.once('close', code => code === 0 ? done() : reject(new Error(`Workspace permission repair exited ${code}; see ${logPath}`)))
    })
  } catch (error) {
    await log.write(`\nPermission preparation failed: ${String(error)}\n`)
    throw new Error(`Workspace permission preparation failed using ${executable}; see ${logPath}`, { cause: error })
  } finally {
    await log.close()
  }
  const reports = (await readdir(recovery)).filter(name => name.startsWith('acl-report-') && name.endsWith('.jsonl'))
  if (reports.length !== 1) throw new Error(`Expected one workspace permission report; see ${recovery}`)
  const records: unknown[] = (await readFile(join(recovery, reports[0]!), 'utf8')).trim().split(/\r?\n/).map(line => JSON.parse(line))
  const summary = records.find(record => typeof record === 'object' && record !== null && 'kind' in record && record.kind === 'summary')
  if (!summary || typeof summary !== 'object' || !('status' in summary) || summary.status !== 'completed'
    || !('details' in summary) || !summary.details || typeof summary.details !== 'object'
    || !('scanTruncated' in summary.details) || summary.details.scanTruncated !== false) {
    throw new Error(`Workspace permission diagnosis was incomplete; see ${logPath}`)
  }
}

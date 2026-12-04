/** 在普通 DSH 采样开始前修复 Windows 工作目录权限，并验证原生 PowerShell 启动。 */
import type { Context } from '@deepseek-ai/cordis'
import z from '@deepseek-ai/schemastery'
import type {} from '@deepseek-ai/dsh-shell'
import type {} from '@deepseek-ai/dsh-sandbox-policy'
import { writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { prepareWorkspacePermissions } from '../src/runtime/workspace-permissions.ts'

/** Windows sampling startup plugin identity. */
export const name = 'sampling-workspace'
/** Native SDK services used by the confined startup check. */
export const inject = ['shell', 'sandboxPolicy']
/** Workspace and evidence paths for one sample. */
export const Config = z.object({ repo: z.string(), workspace: z.string(), directory: z.string(), timeoutMs: z.number() })

/** Block model requests until directory preparation and the native shell check succeed.
 * @param ctx - Native SDK runtime with its configured shell and sandbox policy.
 * @param config - Per-sample workspace, evidence directory, and time budget.
 */
export function apply(ctx: Context, config: { repo: string; workspace: string; directory: string; timeoutMs: number }): void {
  ctx.on('agent/created', async ({ agent }) => {
    if (agent.session.header.parentSession) return
    await prepareWorkspacePermissions(config.repo, config.workspace, config.directory)
    const execution = await ctx.shell.execute(ctx.shell.resolve({
      command: "Write-Output 'DSH_WORKSPACE_READY'", workdir: config.workspace, timeoutMs: config.timeoutMs,
      sandboxPolicy: ctx.sandboxPolicy.resolve({ session: agent.session }),
    }))
    const result = await execution.result()
    const report = join(config.directory, 'workspace-check.json')
    writeFileSync(report, JSON.stringify(result, null, 2))
    if (result.exitCode !== 0 || result.timedOut || result.aborted || result.stdout.text.trim() !== 'DSH_WORKSPACE_READY') {
      throw new Error(`DSH 工作目录的 PowerShell 启动验证失败；见 ${report}`)
    }
  })
}

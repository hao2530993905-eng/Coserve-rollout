/** 为用户 Agent 接入限于本组聊天与 CAD 页面的浏览器工具。 */
import type { Context } from '@deepseek-ai/cordis'
import { defineTool } from '@deepseek-ai/dsh-tools'
import { mountSessionMcp } from '../../../packages/experimental/browser-use-runtime/src/mcp.ts'
import { createRequire } from 'node:module'
import { dirname, join } from 'node:path'
import z from '@deepseek-ai/schemastery'

/** SDK-side browser provider identity. */
export const name = 'rollout-user-browser'
/** The original browser runtime owns Session resources and model-visible image admission. */
export const inject = ['browserUse', 'agents', 'tools', 'systemPrompt', 'workingDirectory']
/** Only the paired host can supply these locations. */
export const Config = z.object({ endpoint: z.string(), chatUrl: z.string(), cadUrl: z.string(), directory: z.string() })

/** Mount the original Session MCP runtime and thin adapters to the paired native answerers.
 * @param ctx - Independent sdk-minimal runtime.
 * @param config - Fixed CoServe/CAD URLs and private observation endpoint.
 */
export function apply(ctx: Context, config: { endpoint: string; chatUrl: string; cadUrl: string; directory: string }): void {
  const require = createRequire(new URL('../../../packages/experimental/browser-use-playwright-mcp/package.json', import.meta.url))
  const cli = join(dirname(require.resolve('@playwright/mcp/package.json')), 'cli.js')
  const args = [cli, '--browser', process.platform === 'win32' ? 'msedge' : 'chromium', '--isolated', '--headless',
    '--caps', 'vision', '--block-service-workers', '--output-dir', config.directory, '--allowed-origins', [...new Set([config.chatUrl, config.cadUrl].map(url => new URL(url).origin))].join(';')]
  if (process.env.COSERVE_BROWSER_EXECUTABLE) args.push('--executable-path', process.env.COSERVE_BROWSER_EXECUTABLE)
  const env = Object.fromEntries(Object.keys(process.env).filter(key => key.toUpperCase().startsWith('PLAYWRIGHT_MCP_')).map(key => [key, '']))
  mountSessionMcp(ctx, { name: 'playwright-mcp', exclusive: false, command: process.execPath, args, env, toolCallTimeoutMs: 60000 })
  ctx.tools.register(defineTool({
    name: 'user_observe',
    description: 'Read your paired CoServe conversation, current status, page URLs and pending questions/approval requests. Does not take screenshots. Use the native browser tools to inspect pages, tool cards, attachments and CAD geometry whenever needed.',
    parameters: { after_seq: { type: 'integer', description: 'Read messages after this event sequence; omit for all visible messages.' } },
    output: { schema: { type: 'string' }, render: (_args, value) => [{ type: 'text', text: value }] },
    async execute(args, exec) {
      const url = new URL(`${config.endpoint}/observe`)
      if (args.after_seq !== undefined) url.searchParams.set('after', String(args.after_seq))
      const response = await fetch(url, { signal: exec.signal })
      if (!response.ok) throw new Error(`User observation failed: ${await response.text()}`)
      return await response.text()
    },
  }))
  ctx.tools.register(defineTool({
    name: 'user_respond',
    description: 'Answer one pending question or approval from user_observe. Uses the original CoServe answerer service. For questions, answer every question id using selected option labels or custom text. For approvals, choose allowed-once, rejected or cancelled after reviewing the exact scope. No permanent permission changes.',
    parameters: {
      request_id: { type: 'string', required: true, description: 'Pending request id from user_observe; belongs only to your paired CoServe session.' },
      decision: { type: 'string', enum: ['allowed-once', 'rejected', 'cancelled'], description: 'Only for an approval request.' },
      answers: { type: 'array', description: 'Only for questions; include one answer per question.', items: { type: 'object', additionalProperties: false, properties: {
        id: { type: 'string', required: true }, selected: { type: 'array', items: { type: 'string' }, required: true }, custom: { type: 'string' },
      } } },
    },
    output: { schema: { type: 'object', properties: { accepted: { type: 'boolean', required: true } }, additionalProperties: false },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }] },
    async execute(args, exec) {
      const response = await fetch(`${config.endpoint}/respond`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(args), signal: exec.signal })
      if (!response.ok) throw new Error(`User decision rejected: ${await response.text()}`)
      return { accepted: true }
    },
  }))
}

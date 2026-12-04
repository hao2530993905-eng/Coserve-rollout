/** 准备原生工具检查文件，并校验真实 CAD 构建的输出及并发行为。 */
import assert from 'node:assert/strict'
import { createServer, type ServerResponse } from 'node:http'
import { readFile, writeFile, copyFile } from 'node:fs/promises'
import { join } from 'node:path'
import { createHash } from 'node:crypto'
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import { ToolCallId } from '@deepseek-ai/dsh-llm'
import { randomUUID } from 'node:crypto'

/** Hold both real Python builds until both processes have reached the gate. */
export async function createCadGate() {
  const arrivals = new Map<string, { at: number; response: ServerResponse }>()
  const expected = new Set(['cad-small', 'cad-large'])
  const server = createServer((req, res) => {
    const marker = req.url?.slice(1) ?? ''
    if (!expected.has(marker) || arrivals.has(marker)) { res.writeHead(400).end(); return }
    arrivals.set(marker, { at: Date.now(), response: res })
    if (arrivals.size === expected.size) for (const arrival of arrivals.values()) arrival.response.end('both builds running')
  })
  await new Promise<void>((done, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', done) })
  const address = server.address()
  assert(address && typeof address !== 'string')
  return {
    url: `http://127.0.0.1:${address.port}`,
    arrivals: () => [...arrivals].map(([marker, value]) => ({ marker, at: value.at })),
    async close() {
      for (const value of arrivals.values()) if (!value.response.writableEnded) value.response.writeHead(503).end('test stopped')
      server.closeAllConnections()
      await new Promise<void>((done, reject) => server.close(error => error ? reject(error) : done()))
    },
  }
}

/** Prepare identical filenames in two independently owned project directories. */
export async function prepareCadCheck(repo: string, workspace: string, origin: string, project: string, marker: string, gate: string) {
  const dimensions = marker === 'cad-small' ? [20, 10, 5] : [30, 12, 4]
  await copyFile(join(repo, 'Coserve_rollout/scripts/checks/cad-check.py'), join(workspace, 'cad-check.py'))
  await writeFile(join(workspace, 'cad-check.json'), JSON.stringify({ origin, project, marker, dimensions, gate }))
  const response = await fetch(`${origin}/api/runtime`)
  assert(response.ok)
  const runtime = await response.json() as { executable: string }
  assert.equal(typeof runtime.executable, 'string')
  return runtime.executable
}

/** Exercise the Agent's original scoped executor without a model request.
 * @param ctx - Running application context.
 * @param agent - Session that owns tool scope and sandbox settings.
 * @param name - Original tool name.
 * @param args - Tool arguments.
 * @returns Canonical tool result; rejects errors and nonzero command exits.
 */
export async function executeCheckTool(ctx: Context, agent: Agent, name: string, args: object) {
  const batch = await ctx.tools.execute({ agent, signal: AbortSignal.timeout(240000), calls: [
    { type: 'tool-call', id: ToolCallId(randomUUID()), name, arguments: JSON.stringify(args) },
  ] })
  const result = batch.results[0]!.result
  assert(!result.isError, JSON.stringify(result))
  if (name === 'pwsh' || name === 'bash') {
    assert(result.value && typeof result.value === 'object' && 'exitCode' in result.value, JSON.stringify(result))
    assert.equal(result.value.exitCode, 0, JSON.stringify(result))
  }
  return result.value
}

/** Compare independently exported geometry, simultaneous process lifetimes, and file identities. */
export async function verifyCadResults(rows: { marker: string; workspace: string; origin: string; project: string }[]) {
  assert.equal(rows.length, 2, 'both samples must reach validation')
  assert.equal(rows[0]!.origin, rows[1]!.origin)
  assert.notEqual(rows[0]!.project, rows[1]!.project)
  assert.notEqual(rows[0]!.workspace, rows[1]!.workspace)
  const results = await Promise.all(rows.map(async row => {
    const result = JSON.parse(await readFile(join(row.workspace, 'cad-result.json'), 'utf8'))
    assert.equal(result.marker, row.marker)
    assert(Math.abs(result.volume - (row.marker === 'cad-small' ? 1000 : 1440)) < 1e-5)
    const step = await readFile(join(row.workspace, result.published, 'artifacts', 'box.step'))
    const glb = await readFile(join(row.workspace, result.published, 'artifacts', 'box.glb'))
    assert.equal(glb.toString('ascii', 0, 4), 'glTF')
    assert(step.toString().includes('ISO-10303-21'))
    return { ...row, ...result, stepSha256: createHash('sha256').update(step).digest('hex') }
  }))
  assert.notEqual(results[0].stepSha256, results[1].stepSha256, 'same filenames must hold different geometry')
  assert.notEqual(results[0].pid, results[1].pid)
  const overlapMs = (Math.min(...results.map(result => result.finished)) - Math.max(...results.map(result => result.started))) * 1000
  assert(overlapMs > 0, 'real Python build processes must overlap')
  return { passed: true, overlapMs, results }
}

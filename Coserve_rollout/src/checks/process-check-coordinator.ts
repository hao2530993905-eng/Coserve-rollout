/** 协调并发检查的同步屏障，汇总各项目的 CAD 检查结果。 */
import { createServer, type ServerResponse } from 'node:http'
import { randomUUID } from 'node:crypto'
import { writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import assert from 'node:assert/strict'
import { createCadGate, verifyCadResults } from './validation.ts'
import type { BatchConfig } from '../runtime/rollout-plugin.ts'

/** Coordinate concurrent fixture builds and independent User Agent processes.
 * @param config - Determines which two-party checks need an HTTP rendezvous.
 * @returns Local URLs, failure notification and asynchronous server cleanup.
 */
export async function startCheckCoordinator(config: BatchConfig) {
  const gate = config.parallelCheck || config.cadSmoke ? await createCadGate() : undefined
  const users = new Map<string, { pid: number; response: ServerResponse }>()
  const cad = new Map<string, { row: { marker: string; workspace: string; origin: string; project: string }; response: ServerResponse }>()
  const pending = new Set<ServerResponse>()
  let failure: string | undefined
  const fail = (message: string) => {
    failure = message
    for (const response of pending) if (!response.writableEnded) response.writeHead(500).end(message)
  }
  if (!gate && !config.userAgentCheck) return { url: '', cadGateUrl: '', fail, close: async () => {} }
  const prefix = `/${randomUUID()}`
  const server = createServer((request, response) => {
    void (async () => {
      if (failure) { response.writeHead(500).end(failure); return }
      if (request.method !== 'POST' || !request.url?.startsWith(`${prefix}/`)) { response.writeHead(404).end(); return }
      let body = ''
      for await (const chunk of request) {
        body += String(chunk)
        if (body.length > 16384) throw new Error('Check request exceeds 16 KiB')
      }
      const parsed: unknown = JSON.parse(body)
      const route = request.url.slice(prefix.length)
      pending.add(response)
      response.once('close', () => pending.delete(response))
      if (route === '/users' && config.userAgentCheck) {
        assert(parsed && typeof parsed === 'object' && 'marker' in parsed && typeof parsed.marker === 'string' && 'pid' in parsed && typeof parsed.pid === 'number')
        const row = { marker: parsed.marker, pid: parsed.pid }
        if (!['PAIR_A', 'PAIR_B'].includes(row.marker) || users.has(row.marker)) throw new Error('Unexpected or duplicate user check marker')
        users.set(row.marker, { pid: row.pid, response })
        if (users.size === 2) {
          const pids = [...users.values()].map(user => user.pid)
          if (new Set(pids).size !== 2) throw new Error('User processes must be distinct')
          for (const user of users.values()) user.response.end(JSON.stringify(pids))
        }
      } else if (route === '/cad' && gate) {
        assert(parsed && typeof parsed === 'object' && 'marker' in parsed && typeof parsed.marker === 'string'
          && 'workspace' in parsed && typeof parsed.workspace === 'string' && 'origin' in parsed && typeof parsed.origin === 'string'
          && 'project' in parsed && typeof parsed.project === 'string')
        const row = { marker: parsed.marker, workspace: parsed.workspace, origin: parsed.origin, project: parsed.project }
        if (!['cad-small', 'cad-large'].includes(row.marker) || cad.has(row.marker)) throw new Error('Unexpected or duplicate CAD check marker')
        cad.set(row.marker, { row, response })
        if (cad.size === 2) {
          const report = await verifyCadResults([...cad.values()].map(value => value.row))
          await writeFile(join(config.runtime, 'validation.json'), JSON.stringify({ ...report, gateArrivals: gate.arrivals() }, null, 2))
          console.log(`CAD validation passed: real build overlap ${report.overlapMs.toFixed(0)} ms`)
          for (const value of cad.values()) value.response.end(JSON.stringify(report))
        }
      } else response.writeHead(404).end()
    })().catch(error => {
      const message = error instanceof Error ? error.message : String(error)
      if (!response.writableEnded) response.writeHead(500).end(message)
      fail(message)
    })
  })
  try {
    await new Promise<void>((resolve, reject) => { server.once('error', reject); server.listen(0, '127.0.0.1', resolve) })
  } catch (error) { await gate?.close(); throw error }
  const address = server.address()
  if (!address || typeof address === 'string') throw new Error('Check coordinator has no TCP address')
  return {
    url: `http://127.0.0.1:${address.port}${prefix}`, cadGateUrl: gate?.url ?? '', fail,
    async close() {
      fail('Check coordinator stopped')
      server.closeAllConnections()
      try { await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve())) }
      finally { await gate?.close() }
    },
  }
}

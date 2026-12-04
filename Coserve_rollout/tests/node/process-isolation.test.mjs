/** 验证并发子进程的工作目录、环境和取消行为互不干扰。 */
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, writeFile, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { setTimeout as delay } from 'node:timers/promises'
import { test } from 'node:test'
import { runProcess } from '../../../castudio/server/process.ts'

test('cancelling one solver process tree leaves the concurrent tree and its output intact', { timeout: 30000 }, async () => {
  const root = await mkdtemp(join(tmpdir(), 'coserve-process-check-'))
  const controllers = [new AbortController(), new AbortController()]
  const runs = []
  const fixture = join(root, 'fixture.cjs')
  await writeFile(fixture, `
const { spawn } = require('node:child_process');
const fs = require('node:fs');
if (process.argv[2] === 'grandchild') {
  process.send({ ready: true });
  const timer = setInterval(() => {
    if (!fs.existsSync('release')) return;
    clearInterval(timer);
    fs.writeFileSync('result.txt', process.argv[3]);
    process.disconnect();
  }, 20);
} else {
  const child = spawn(process.execPath, [__filename, 'grandchild', process.argv[2]], {
    windowsHide: true, stdio: ['ignore', 'inherit', 'inherit', 'ipc']
  });
  child.once('message', () => console.log(JSON.stringify({ parent: process.pid, child: child.pid })));
  child.once('exit', code => process.exitCode = code || 0);
}
`)
  const alive = pid => {
    try { process.kill(pid, 0); return true }
    catch (error) { if (error.code === 'ESRCH') return false; throw error }
  }
  try {
    const readiness = []
    for (let i = 0; i < 2; i++) {
      const cwd = join(root, String(i))
      await mkdir(cwd)
      const ready = Promise.withResolvers()
      let output = ''
      const run = runProcess(process.execPath, [fixture, `worker-${i}`], {
        cwd, signal: controllers[i].signal, timeout: 20000,
        output: text => {
          output += text
          const line = output.split('\n')[0]
          if (output.includes('\n')) {
            try { ready.resolve(JSON.parse(line)) } catch (error) { ready.reject(error) }
          }
        },
      })
      runs.push(run)
      readiness.push(Promise.race([ready.promise, run.then(() => { throw new Error(`Worker ${i} exited before readiness: ${output}`) })]))
    }
    const [a, b] = await Promise.all(readiness)
    for (const pid of [a.parent, a.child, b.parent, b.child]) assert(alive(pid), `process ${pid} must overlap`)
    controllers[0].abort()
    const cancelled = await runs[0]
    assert.equal(cancelled.timedOut, false)
    const deadline = AbortSignal.timeout(5000)
    while (alive(a.parent) || alive(a.child)) await delay(20, undefined, { signal: deadline })
    assert(alive(b.parent) && alive(b.child), 'peer tree must survive cancellation')
    await writeFile(join(root, '1', 'release'), '')
    assert.deepEqual(await runs[1], { code: 0, timedOut: false })
    assert.equal(await readFile(join(root, '1', 'result.txt'), 'utf8'), 'worker-1')
    await assert.rejects(readFile(join(root, '0', 'result.txt')), { code: 'ENOENT' })
  } finally {
    controllers.forEach(controller => controller.abort())
    await Promise.allSettled(runs)
    await rm(root, { recursive: true, force: true })
  }
})

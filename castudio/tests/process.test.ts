import test from 'node:test';
import assert from 'node:assert/strict';
import os from 'node:os';
import path from 'node:path';
import { runProcess, ProcessRunner, numericalThreadEnvironment } from '../server/process.js';

test('solver subprocess receives the configured engine root without inheriting credentials', async () => {
  const keys = ['COSERVE_THERMOFORGE_ROOT', 'CASTUDIO_TEST_SECRET'] as const;
  const previous = keys.map(key => process.env[key]);
  const engine = path.join(os.tmpdir(), 'custom thermal engine');
  try {
    process.env.COSERVE_THERMOFORGE_ROOT = engine;
    process.env.CASTUDIO_TEST_SECRET = 'fixture-only';
    let output = '';
    const result = await runProcess(process.execPath, ['-e',
      'console.log(JSON.stringify({root:process.env.COSERVE_THERMOFORGE_ROOT,secret:process.env.CASTUDIO_TEST_SECRET}))'],
      { cwd: os.tmpdir(), timeout: 10000, output: text => { output += text; } });
    assert.equal(result.code, 0);
    assert.equal(result.timedOut, false);
    assert.deepEqual(JSON.parse(output), { root: engine });
  } finally {
    keys.forEach((key, index) => {
      if (previous[index] === undefined) delete process.env[key];
      else process.env[key] = previous[index];
    });
  }
});

test('numerical thread limits reach real children through the scrubbed environment', async () => {
  let output = '';
  const result = await runProcess(process.execPath, ['-e', 'console.log(JSON.stringify(process.env))'], {
    cwd: os.tmpdir(), threads: 1, timeout: 30000, output: text => { output += text; },
  });
  assert.deepEqual(result, { code: 0, timedOut: false });
  const env = JSON.parse(output);
  for (const [key, value] of Object.entries(numericalThreadEnvironment(1))) assert.equal(env[key], value);
});

test('persistent editor and queued cancellation leave finite-compute capacity reusable', { timeout: 60000 }, async () => {
  const runner = new ProcessRunner(1), running = new AbortController(), waiting = new AbortController();
  let markReady!: () => void;
  const ready = new Promise<void>(resolve => { markReady = resolve; });
  const first = runner.run(process.execPath, ['-e', "console.log('ready');setInterval(()=>{},1000)"], {
    cwd: os.tmpdir(), signal: running.signal, timeout: 45000,
    output: text => { if (text.includes('ready')) markReady(); },
  });
  try {
    await Promise.race([ready, first.then(() => { throw new Error('child exited before readiness'); })]);
    let started = false;
    const queued = runner.run(process.execPath, ['-e', "console.log('unexpected')"], {
      cwd: os.tmpdir(), signal: waiting.signal, timeout: 30000, output: () => { started = true; },
    });
    const editor = await runner.run(process.execPath, ['-e', ''], {
      persistent: true, cwd: os.tmpdir(), timeout: 30000, output: () => {},
    });
    assert.deepEqual(editor, { code: 0, timedOut: false });
    waiting.abort();
    await assert.rejects(queued, /执行已取消/);
    assert.equal(started, false);
  } finally { running.abort(); await first; }
  await assert.rejects(runner.run(path.join(os.tmpdir(), 'nonexistent-coserve-executable'), [], {
    cwd: os.tmpdir(), timeout: 30000, output: () => {},
  }), { code: 'ENOENT' });
  const result = await runner.run(process.execPath, ['-e', ''], { cwd: os.tmpdir(), timeout: 30000, output: () => {} });
  assert.deepEqual(result, { code: 0, timedOut: false });
});

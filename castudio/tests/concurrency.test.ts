import test from 'node:test';
import assert from 'node:assert/strict';
import { ConcurrencyLimit } from '../server/concurrency.js';

test('finite work waits for a permit, skips cancelled waiters and releases once', async () => {
  const queue = new ConcurrencyLimit(2);
  const first = await queue.acquire(), second = await queue.acquire();
  const cancelled = new AbortController();
  const third = queue.acquire(cancelled.signal);
  let admitted = false;
  const fourth = queue.acquire().then(release => { admitted = true; return release; });
  cancelled.abort();
  await assert.rejects(third, /执行已取消/);
  assert.equal(admitted, false);
  first(); first();
  const releaseFourth = await fourth;
  let fifthAdmitted = false;
  const fifth = queue.acquire().then(release => { fifthAdmitted = true; return release; });
  await Promise.resolve();
  assert.equal(fifthAdmitted, false, 'an idempotent release cannot create an extra slot');
  second();
  (await fifth)();
  releaseFourth();
});

test('abort after admission cannot release a running operation permit', async () => {
  const queue = new ConcurrencyLimit(1), signal = new AbortController();
  const release = await queue.acquire(signal.signal);
  signal.abort();
  let admitted = false;
  const waiting = queue.acquire().then(release => { admitted = true; return release; });
  await assert.rejects(queue.acquire(signal.signal), /执行已取消/);
  assert.equal(admitted, false);
  release();
  (await waiting)();
});

test('invalid resource limits are rejected before any work starts', () => {
  for (const value of [0, -1, 1.5, NaN, Infinity]) assert.throws(() => new ConcurrencyLimit(value), /positive integer/);
});

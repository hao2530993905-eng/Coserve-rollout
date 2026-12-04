/** 验证资源并发参数的默认值、自定义值和非法配置处理。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { resourceLimits } from '../../src/runtime/resources.ts'

test('resource admission defaults do not change conversation concurrency', () => {
  assert.deepEqual(resourceLimits({ COSERVE_WORKERS: '32', COSERVE_SAMPLES: '4' }), {
    prepareWorkers: 2, computeWorkers: 2, evaluationWorkers: 1, numericalThreads: 1,
  })
  assert.deepEqual(resourceLimits({ COSERVE_PREPARE_WORKERS: '1', COSERVE_COMPUTE_WORKERS: '3',
    COSERVE_EVALUATION_WORKERS: '2', COSERVE_NUMERICAL_THREADS: '4' }), {
    prepareWorkers: 1, computeWorkers: 3, evaluationWorkers: 2, numericalThreads: 4,
  })
  for (const key of ['COSERVE_PREPARE_WORKERS', 'COSERVE_COMPUTE_WORKERS', 'COSERVE_EVALUATION_WORKERS', 'COSERVE_NUMERICAL_THREADS']) {
    for (const value of ['0', '-1', '1.2', '', 'unlimited']) assert.throws(() => resourceLimits({ [key]: value }), new RegExp(key))
  }
})

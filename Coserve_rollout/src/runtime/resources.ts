/** 解析并校验环境准备、后端计算和验收的并发资源配置。 */
/** Independently adjustable admission limits for a batch's heavy operations. */
export interface ResourceLimits {
  prepareWorkers: number
  computeWorkers: number
  evaluationWorkers: number
  numericalThreads: number
}

/** Read and validate resource limits before any Python worker or backend starts.
 * @param env Launcher environment, including the loaded rollout .env file.
 * @returns Explicit limits for host configuration and child environments.
 */
export function resourceLimits(env: NodeJS.ProcessEnv): ResourceLimits {
  const read = (key: string, fallback: number) => {
    const value = Number(env[key] ?? fallback)
    if (!Number.isSafeInteger(value) || value < 1) throw new Error(`${key} must be a positive integer`)
    return value
  }
  return {
    prepareWorkers: read('COSERVE_PREPARE_WORKERS', 2),
    computeWorkers: read('COSERVE_COMPUTE_WORKERS', 2),
    evaluationWorkers: read('COSERVE_EVALUATION_WORKERS', 1),
    numericalThreads: read('COSERVE_NUMERICAL_THREADS', 1),
  }
}

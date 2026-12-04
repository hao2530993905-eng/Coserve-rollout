import { spawn } from 'node:child_process';
import { StringDecoder } from 'node:string_decoder';
import path from 'node:path';
import { ConcurrencyLimit } from './concurrency.js';

/** Numerical libraries receive these limits before importing NumPy or a solver.
 * @param threads Positive integer thread count per library and process.
 * @returns Environment variables shared by scene workers and backend subprocesses.
 */
export function numericalThreadEnvironment(threads: number): NodeJS.ProcessEnv {
  if (!Number.isSafeInteger(threads) || threads < 1) throw new Error('Numerical threads must be a positive integer');
  return Object.fromEntries(['OPENBLAS_NUM_THREADS', 'OPENBLAS_DEFAULT_NUM_THREADS', 'OMP_NUM_THREADS', 'OMP_THREAD_LIMIT',
    'MKL_NUM_THREADS', 'NUMEXPR_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS', 'BLIS_NUM_THREADS'].map(key => [key, String(threads)]));
}

/** Finite subprocess admission owned by one backend Store; interactive daemons bypass it. */
export class ProcessRunner {
  private readonly limit: ConcurrencyLimit;
  /** @param concurrency Maximum finite subprocesses within this backend. */
  constructor(concurrency: number) { this.limit = new ConcurrencyLimit(concurrency); }
  /** Queue finite work; timeout starts when the child launches, cancellation also removes waiters.
   * @param executable Program to spawn.
   * @param args Program arguments without shell expansion.
   * @param options Child ownership and execution settings; persistent is only for interactive servers.
   * @returns Child exit status after actual exit, with the permit released on success or failure.
   */
  readonly run = async (executable: string, args: string[], options: Parameters<typeof runProcess>[2] & { persistent?: boolean }) => {
    if (options.persistent) return runProcess(executable, args, options);
    const release = await this.limit.acquire(options.signal);
    try { return await runProcess(executable, args, options); }
    finally { release(); }
  };
}

/** Spawn a scrubbed child and await exit; an omitted threads setting inherits numeric-library limits.
 * @param executable Program to spawn.
 * @param args Program arguments without shell expansion.
 * @param options Working directory, optional cancellation/thread override, execution timeout and output sink.
 * @returns Exit code and independent timeout status after the process exits.
 */
export function runProcess(executable: string, args: string[], options: { cwd: string; signal?: AbortSignal; threads?: number; timeout: number; output: (text: string) => void }) {
  return new Promise<{ code: number | null; timedOut: boolean }>((resolve, reject) => {
    if (options.signal?.aborted) { reject(new Error('执行已取消')); return; }
    const env: NodeJS.ProcessEnv = {};
    for (const [key, value] of Object.entries(process.env)) if (/^(path|systemroot|windir|comspec|pathext|temp|tmp|home|userprofile|lang|lc_.*|processor_architecture|processor_architew6432|ld_library_path|dyld_library_path|cadflow_core_library|cuda_path|thermal_cuda_backend|coserve_thermoforge_root|openblas_num_threads|openblas_default_num_threads|omp_num_threads|omp_thread_limit|mkl_num_threads|numexpr_num_threads|veclib_maximum_threads|blis_num_threads)$/i.test(key)) env[key] = value;
    if (options.threads !== undefined) Object.assign(env, numericalThreadEnvironment(options.threads));
    Object.assign(env, { PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8', PYTHONUNBUFFERED: '1' });
    const child = spawn(executable, args, { cwd: process.platform === 'win32' ? path.toNamespacedPath(options.cwd) : options.cwd, env, shell: false, windowsHide: true, detached: process.platform !== 'win32', stdio: ['ignore', 'pipe', 'pipe'] });
    let finished = false, timedOut = false, stopping = false;
    const stop = () => {
      if (finished || stopping || !child.pid) return; stopping = true;
      if (process.platform === 'win32') {
        const killer = spawn('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true, stdio: 'ignore', shell: false });
        killer.on('error', () => { if (!finished) child.kill(); });
      } else { try { process.kill(-child.pid, 'SIGKILL'); } catch { child.kill('SIGKILL'); } }
    };
    const timer = setTimeout(() => { timedOut = true; stop(); }, options.timeout);
    options.signal?.addEventListener('abort', stop, { once: true });
    const cleanup = () => { finished = true; clearTimeout(timer); options.signal?.removeEventListener('abort', stop); };
    const stdout = new StringDecoder('utf8'), stderr = new StringDecoder('utf8');
    child.stdout.on('data', chunk => options.output(stdout.write(chunk)));
    child.stderr.on('data', chunk => options.output(stderr.write(chunk)));
    child.on('error', error => { cleanup(); reject(error); });
    child.on('close', code => { options.output(stdout.end() + stderr.end()); cleanup(); resolve({ code, timedOut }); });
    if (options.signal?.aborted) stop();
  });
}

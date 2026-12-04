/** FIFO admission for finite work; each caller releases its own permit in finally. */
export class ConcurrencyLimit {
  private used = 0;
  private waiting: { grant: () => void; cancel: () => void }[] = [];

  /** @param capacity Maximum admitted operations, a positive integer. */
  constructor(private readonly capacity: number) {
    if (!Number.isSafeInteger(capacity) || capacity < 1) throw new Error('Concurrency must be a positive integer');
  }

  /** Wait for capacity. Cancellation removes an unstarted waiter; admitted work owns cancellation.
   * @param signal Optional cancellation while waiting; absent means wait until admitted.
   * @returns An idempotent release function.
   */
  acquire(signal?: AbortSignal): Promise<() => void> {
    if (signal?.aborted) return Promise.reject(new Error('执行已取消'));
    return new Promise((resolve, reject) => {
      const entry = {
        grant: () => {
          signal?.removeEventListener('abort', entry.cancel);
          this.used++;
          let released = false;
          resolve(() => {
            if (released) return;
            released = true;
            this.used--;
            this.waiting.shift()?.grant();
          });
        },
        cancel: () => {
          const index = this.waiting.indexOf(entry);
          if (index < 0) return;
          this.waiting.splice(index, 1);
          signal?.removeEventListener('abort', entry.cancel);
          reject(new Error('执行已取消'));
        },
      };
      if (this.used < this.capacity) entry.grant();
      else {
        this.waiting.push(entry);
        signal?.addEventListener('abort', entry.cancel, { once: true });
        if (signal?.aborted) entry.cancel();
      }
    });
  }
}

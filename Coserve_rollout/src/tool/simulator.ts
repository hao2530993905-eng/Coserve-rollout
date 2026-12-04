/** 串行执行模拟工具，隔离每条采样的状态并校验模型返回协议。 */
import { z } from 'zod'
import type { JsonValue } from '@deepseek-ai/dsh-util-values'
import { deepEqualJson } from '@deepseek-ai/dsh-util-values'
import { compileToolSchema, type ToolTaskConfig } from './task-config.ts'

const envelope = z.object({
  tool_call_id: z.string(), status: z.enum(['ok', 'tool_error', 'environment_error']),
  tool_result: z.json(), state: z.record(z.string(), z.json()),
  error: z.object({ code: z.string(), message: z.string() }).catchall(z.json()).nullable(),
}).strict()
/** Simulator failure; the rollout owner must stop the sample without grading solver behavior. */
export class ToolEnvironmentError extends Error {
  readonly kind = 'tool-agent-environment'
}
/** Tool-native business failure; its public result may be shown to the solver. */
export class MockToolError extends Error {
  constructor(readonly result: JsonValue) { super(typeof result === 'string' ? result : JSON.stringify(result)) }
}
/** One native SDK model invocation; implementation must drain owned work before settling. */
export type ToolInference = (input: JsonValue, signal: AbortSignal) => Promise<string>

/** Stateful simulator owned by one sample, shared by that sample's scoped tool definitions. */
export class ToolSimulator {
  private state: Record<string, JsonValue>
  private tail: Promise<void> = Promise.resolve()
  private failure: ToolEnvironmentError | undefined
  private readonly completed = new Map<string, { name: string; args: JsonValue; response: z.infer<typeof envelope> }>()
  private readonly validators
  constructor(private readonly config: ToolTaskConfig, private readonly scenario: string, private readonly infer: ToolInference,
    private readonly record: (entry: JsonValue) => void, private readonly onFailure: (error: ToolEnvironmentError) => void) {
    this.state = structuredClone(config.initialState)
    this.validators = new Map(config.tools.map(tool => [tool.function.name, {
      args: compileToolSchema(tool.function.parameters), output: tool.outputSchema ? compileToolSchema(tool.outputSchema) : undefined,
    }]))
  }
  /** Serialize one call and commit state only after protocol validation and cancellation checks.
   * @param call - Native tool identity, JSON arguments, and public conversation text.
   * @param signal - Native caller cancellation.
   * @returns Only the tool-native result; business failures throw MockToolError.
   */
  async execute(call: { id: string; name: string; arguments: JsonValue; history: JsonValue }, signal: AbortSignal): Promise<JsonValue> {
    const previous = this.tail
    const settled = Promise.withResolvers<void>()
    this.tail = settled.promise
    await previous
    try {
      signal.throwIfAborted()
      if (this.failure) throw this.failure
      const validator = this.validators.get(call.name)
      if (!validator) throw new ToolEnvironmentError(`未声明的模拟工具：${call.name}`)
      const cached = this.completed.get(call.id)
      if (cached) {
        if (cached.name !== call.name || !deepEqualJson(cached.args, call.arguments)) throw new ToolEnvironmentError('同一工具调用 ID 对应不同参数')
        return this.result(cached.response)
      }
      if (!validator.args(call.arguments)) {
        const result = { code: 'INVALID_ARGUMENTS', message: JSON.stringify(validator.args.errors) }
        this.record({ call, status: 'tool_error', tool_result: result })
        throw new MockToolError(result)
      }
      const input = { scenario_id: this.scenario, tools: this.config.tools, tool_call: { id: call.id, name: call.name, arguments: call.arguments },
        context: this.config.context, state: this.state, history: call.history }
      // JSON round-trip detaches the state from an in-process test adapter as well as the SDK transport.
      const text = await this.infer(JSON.parse(JSON.stringify(input)) as JsonValue, signal)
      signal.throwIfAborted()
      const response = envelope.parse(JSON.parse(text))
      if (response.tool_call_id !== call.id) throw new ToolEnvironmentError('tool-agent 返回的调用 ID 不匹配')
      if ((response.status === 'ok') !== (response.error === null)) throw new ToolEnvironmentError('tool-agent status 与 error 不一致')
      if (response.status === 'environment_error') throw new ToolEnvironmentError(`${response.error?.code}: ${response.error?.message}`)
      if (response.status === 'ok' && validator.output && !validator.output(response.tool_result)) throw new ToolEnvironmentError(`tool_result 不符合输出 schema：${JSON.stringify(validator.output.errors)}`)
      this.record({ call, ...response })
      this.state = structuredClone(response.state)
      this.completed.set(call.id, { name: call.name, args: structuredClone(call.arguments), response })
      return this.result(response)
    } catch (error) {
      if (error instanceof MockToolError || signal.aborted) throw error
      this.failure ??= error instanceof ToolEnvironmentError ? error : new ToolEnvironmentError('tool-agent 执行或返回协议无效', { cause: error })
      this.onFailure(this.failure)
      throw this.failure
    } finally { settled.resolve() }
  }
  private result(response: z.infer<typeof envelope>): JsonValue {
    if (response.status === 'tool_error') throw new MockToolError(response.tool_result)
    return structuredClone(response.tool_result)
  }
  /** Wait for every queued call to settle before unregistering tools. */
  async drain(): Promise<void> { await this.tail }
  /** Return a detached final state for private evidence. */
  snapshot(): Record<string, JsonValue> { return structuredClone(this.state) }
  /** Re-throw the terminal environment failure after native worker cancellation completes. */
  assertHealthy(): void { if (this.failure) throw this.failure }
}

/** 加载任务显式声明的模拟工具及其私有初始化资料，校验 JSON Schema。 */
import { readFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { z } from 'zod'
import { Ajv, type ValidateFunction } from 'ajv'
import addFormats from 'ajv-formats'

const record = z.record(z.string(), z.json())
const fn = z.object({ name: z.string().regex(/^[a-zA-Z0-9_-]{1,64}$/), description: z.string().default(''), parameters: record })
const rawTool = z.union([
  z.object({ type: z.literal('function'), function: fn, outputSchema: record.optional() }),
  fn.extend({ outputSchema: record.optional() }),
])
/** Canonical, task-owned mock tool declaration. */
export interface MockTool {
  type: 'function'
  function: z.infer<typeof fn>
  outputSchema?: z.infer<typeof record> | undefined
}
/** Resolved per-task inputs; context and initialState stay private to the simulator. */
export interface ToolTaskConfig {
  tools: MockTool[]
  context: z.infer<typeof record>
  initialState: z.infer<typeof record>
  systemPrompt: string
}
const settings = z.object({
  tools: z.array(rawTool).min(1),
  context: record.default({ data_mode: 'synthetic' }), initialState: record.default({}),
  first_system_prompt: z.string().default(''),
})

/** Compile complete draft-07 schemas without dropping constraints or fetching remote references.
 * @param schema - Task-supplied parameter or output schema.
 * @returns A validator; unsupported dialects, keywords and references fail before startup.
 */
export function compileToolSchema(schema: z.infer<typeof record>): ValidateFunction {
  const ajv = new Ajv({ allErrors: true, strict: true, strictTypes: false, allowUnionTypes: true })
  addFormats(ajv)
  return ajv.compile(schema)
}

/** Validate explicit definitions, including duplicate and reserved names.
 * @param input - Inline task fields or a collector input JSON object.
 * @returns Detached settings suitable for the batch patch.
 */
export function parseToolTask(input: unknown): ToolTaskConfig {
  const parsed = settings.parse(input)
  const tools: MockTool[] = parsed.tools.map(tool => 'function' in tool
    ? tool : { type: 'function', function: { name: tool.name, description: tool.description, parameters: tool.parameters }, ...(tool.outputSchema ? { outputSchema: tool.outputSchema } : {}) })
  const names = new Set<string>()
  for (const tool of tools) {
    const { name, parameters } = tool.function
    if (name === 'run_code' || names.has(name)) throw new Error(`模拟工具名重复或保留：${name}`)
    if (parameters.type !== 'object') throw new Error(`工具 ${name} 的 parameters 必须声明 type: object`)
    compileToolSchema(parameters)
    if (tool.outputSchema) compileToolSchema(tool.outputSchema)
    names.add(name)
  }
  return { tools, context: parsed.context, initialState: parsed.initialState, systemPrompt: parsed.first_system_prompt }
}

/** Resolve only explicit tools; ordinary tasks never acquire inferred mock capabilities.
 * @param task - Untrusted task JSON entry.
 * @param taskFile - Absolute path used to resolve toolConfig relative paths.
 * @param enabled - Whether --tool-agent was requested.
 * @returns Validated simulation settings, or undefined for ordinary tasks.
 */
export async function loadToolTask(task: Record<string, unknown>, taskFile: string, enabled: boolean): Promise<ToolTaskConfig | undefined> {
  if (task.tools === undefined && task.toolConfig === undefined) return undefined
  if (!enabled) throw new Error(`任务 ${String(task.id)} 声明了模拟工具，请加 --tool-agent`)
  if (task.tools !== undefined && task.toolConfig !== undefined) throw new Error('tools 与 toolConfig 只能选一个')
  if (task.toolConfig !== undefined) {
    const path = z.string().min(1).parse(task.toolConfig)
    const input: unknown = JSON.parse(await readFile(resolve(dirname(taskFile), path), 'utf8'))
    return parseToolTask(input)
  }
  return parseToolTask(task)
}

/** 为原生会话回放注册生产模拟工具；仅固定模拟器的模型响应。 */
import { parseToolTask } from '../../../Coserve_rollout/src/tool/task-config.ts'
import { ToolSimulator } from '../../../Coserve_rollout/src/tool/simulator.ts'
import { registerTaskTools } from '../../../Coserve_rollout/src/tool/tool-agent.ts'

export const inject = ['tools', 'systemPrompt']

/** @param {import('@deepseek-ai/cordis').Context} ctx - 快照运行时。 */
export function apply(ctx) {
  ctx.systemPrompt.section({ name: 'coserve:snapshot', order: 0, complete: true, interpolate: false,
    text: 'Use the task-provided counter tool, then report its result. Private simulator state is unavailable to the user.' })
  ctx.on('agent/created', ({ agent }) => {
    // Counter calls have no filesystem inputs; '.' names the real cwd without a platform-specific path.
    agent.ctx.systemPrompt.context({ name: 'working-directory:current', order: 0, required: true,
      text: 'Current working directory: ".".', interpolate: false })
    const task = parseToolTask({ tools: [{ type: 'function', function: { name: 'counter', description: 'Increase the task counter and return its value.',
      parameters: { type: 'object', properties: { amount: { type: 'integer', minimum: 1 } }, required: ['amount'], additionalProperties: false } },
      outputSchema: { type: 'integer' } }], initialState: { count: 0 } })
    const simulator = new ToolSimulator(task, 'snapshot', async input => JSON.stringify({ tool_call_id: input.tool_call.id,
      status: 'ok', tool_result: input.state.count + input.tool_call.arguments.amount,
      state: { count: input.state.count + input.tool_call.arguments.amount, private: 'SIMULATOR_PRIVATE' }, error: null,
    }), () => {}, error => { throw error })
    registerTaskTools(agent, task, simulator)
  })
}

/** 验证用户提示词替换和自主多轮对话的停止标记解析。 */
import test from 'node:test'
import assert from 'node:assert/strict'
import { parseUserDecision, renderUserPrompt } from '../../src/user/user-agent.ts'

test('only a standalone stop marker finishes the conversation', () => {
  assert.deepEqual(parseUserDecision(' \n###STOP###\n'), { action: 'finish', reason: '###STOP###' })
  for (const message of ['修改长度为 30 mm', '请不要输出 ###STOP###，任务还没完成', '{"action":"finish","reason":"example"}']) {
    assert.deepEqual(parseUserDecision(message), { action: 'send', message })
  }
  assert.throws(() => parseUserDecision(' \n'))
})

test('instruction substitution preserves literal replacement characters and task content', () => {
  const instruction = '预算 $100，保留 $&、$` 和 {instruction} 原文'
  assert.equal(renderUserPrompt('Instruction:\n{instruction}\n规则', instruction), `Instruction:\n${instruction}\n规则`)
  assert.equal(renderUserPrompt('{instruction} / {instruction}', instruction), `${instruction} / ${instruction}`)
})

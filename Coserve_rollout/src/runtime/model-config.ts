/** 生成执行模型和用户 Agent 使用的模型服务配置补丁。 */
/** Declare selectable models and omit DeepSeek-only request extensions.
 * @param models - Wire model IDs used by the owning profile.
 * @param maxTokens - Profile output limit, including compaction requests.
 * @returns Loader patches for the native Messages provider and request extensions.
 */
export function rolloutModelPatch(models: readonly string[], maxTokens: number) {
  return [
    { id: 'llm-deepseek', config: {
      maxTokens,
      models: [...new Set(models)].map(id => ({ id, name: id, inputModalities: ['text', 'image'] })),
    } },
    { id: 'plugin-package-inventory-deepseek', disabled: true },
    { id: 'session-log-deepseek', disabled: true },
  ]
}

/** 定位 rollout 项目与父仓库，供各层代码解析配置、数据和启动文件。 */
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

/** rollout 项目根目录，不随调用者的工作目录变化。 */
export const rolloutRoot = resolve(dirname(fileURLToPath(import.meta.url)), '..')

/** 包含 DSH 和 CAStudio 源码及构建产物的父仓库目录。 */
export const repositoryRoot = resolve(rolloutRoot, '..')

/** 从指定素材目录创建电机演示项目，并将项目位置写回素材目录。 */
import { Store } from '../server/storage.js'
import { promises as fs } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const source = path.resolve(process.argv[2] ?? process.env.COSERVE_MOTOR_VIDEO_DIR ?? path.join(root, 'resources/motor-video'))
const files = ['build_motor.py', 'thermal_geometry.py']
for (const file of files) await fs.access(path.join(source, file))
const store = new Store(path.resolve(process.env.STUDIO_DATA_DIR ?? path.join(root, '.studio')))
await store.init()
const project = await store.createProject('三相异步电机 · 建模与热分析')
const workspace = store.workspace(project.id)
for (const file of files) await fs.copyFile(path.join(source, file), path.join(workspace, file))
await fs.writeFile(path.join(source, 'project.json'), JSON.stringify({ id: project.id, workspace }))
console.log(project.id)

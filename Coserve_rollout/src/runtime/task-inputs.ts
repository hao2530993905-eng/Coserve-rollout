/** 把任务指定的输入文件或目录复制到该采样的 inputs 目录。 */
import { cp, lstat, mkdir, readdir } from 'node:fs/promises'
import { basename, join } from 'node:path'

async function rejectLinks(path: string): Promise<void> {
  const entry = await lstat(path)
  if (entry.isSymbolicLink()) throw new Error('Task inputs must be ordinary files/directories, not links')
  if (entry.isDirectory()) {
    for (const child of await readdir(path)) await rejectLinks(join(path, child))
  } else if (!entry.isFile()) throw new Error('Unsupported task input')
}

/** Stage one independent copy of the supplied files for this sample.
 * @param workspace - New project's working directory.
 * @param inputs - Absolute file or directory paths selected by the user.
 * @returns Resolves after every copy finishes; rejects links or duplicate names.
 */
export async function stageTaskInputs(workspace: string, inputs: readonly string[]): Promise<void> {
  const names = new Set<string>()
  for (const source of inputs) {
    const name = basename(source)
    const key = process.platform === 'win32' ? name.toLowerCase() : name
    if (names.has(key)) throw new Error(`Duplicate task input name: ${name}`)
    names.add(key)
    await rejectLinks(source)
    await mkdir(join(workspace, 'inputs'), { recursive: true })
    await cp(source, join(workspace, 'inputs', name), { recursive: true, errorOnExist: true, force: false })
  }
}

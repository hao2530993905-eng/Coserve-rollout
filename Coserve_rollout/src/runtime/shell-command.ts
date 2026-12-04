/** 按操作系统选择原生终端工具，并生成安全引用路径的命令。 */
export const shellTool = process.platform === 'win32' ? 'pwsh' : 'bash'

/** Quote a literal argument for the platform's shell.
 * @param value - Literal argument, with no shell expansion.
 * @returns Quoted PowerShell or Bash argument.
 */
export function shellQuote(value: string): string {
  return `'${value.replaceAll("'", process.platform === 'win32' ? "''" : "'\"'\"'")}'`
}

/** Format a Python invocation for the platform's original shell tool.
 * @param python - Configured interpreter path.
 * @param script - Workspace-relative script filename.
 * @returns Command preserving both paths as literal arguments.
 */
export function pythonCommand(python: string, script: string): string {
  return `${process.platform === 'win32' ? '& ' : ''}${shellQuote(python)} -X utf8 ${shellQuote(script)}`
}

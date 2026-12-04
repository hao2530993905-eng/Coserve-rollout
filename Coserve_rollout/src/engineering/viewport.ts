/** 创建并管理工程采样使用的 CAD 浏览器视口。 */
import { chromium, type Browser, type BrowserContext, type Page } from 'playwright'
import { parseCAStudioViewports } from '@deepseek-ai/dsh-castudio-context'
import { setTimeout as delay } from 'node:timers/promises'

/** One sample's frontend, with no shared cookies or local storage. */
export interface StudioViewport {
  page: Page
  close(): Promise<void>
  ready(model?: boolean): Promise<void>
}

/** Launch a private headless browser using the repository's existing Playwright dependency.
 * @returns Browser owned by this batch; callers must close it after its contexts.
 */
export function launchViewportBrowser(): Promise<Browser> {
  return chromium.launch({ headless: true,
    ...(process.env.COSERVE_BROWSER_EXECUTABLE
      ? { executablePath: process.env.COSERVE_BROWSER_EXECUTABLE }
      : {}),
  })
}

/** Open the original CAD frontend for one project.
 * @param browser - Batch-owned browser.
 * @param url - Exact workbench URL supplied by the sample owner.
 * @param project - Project whose viewport must report readiness.
 * @returns Context owner, readiness check, and page for acceptance screenshots.
 */
export async function openStudioViewport(browser: Browser, url: string, project: string): Promise<StudioViewport> {
  const context: BrowserContext = await browser.newContext({ viewport: { width: 1280, height: 800 } })
  try {
    const page = await context.newPage()
    const location = new URL(url)
    const origin = location.origin
    const client = location.searchParams.get('client')
    const ready = async (model = false): Promise<void> => {
      const signal = AbortSignal.timeout(60000)
      while (true) {
        signal.throwIfAborted()
        const response = await fetch(`${origin}/api/dsh/viewports`, { signal })
        if (!response.ok) throw new Error(`Viewport listing returned HTTP ${response.status}`)
        const rows = parseCAStudioViewports(await response.json())
        if (!rows) throw new Error('Invalid CAStudio viewport response')
        const row = rows.find(row => row.id === project && (!client || row.client === client))
        if (row && (!model || (!row.state.model.demo && row.state.model.status === 'ready' && row.state.meshes.length > 0))) return
        await delay(200, undefined, { signal })
      }
    }
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 60000 })
    await ready()
    return { page, ready, close: () => context.close() }
  } catch (error) {
    await context.close()
    throw error
  }
}

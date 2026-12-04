import 'dotenv/config';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import express from 'express';
import { createApp } from './app.js';
const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const { app, optimizations, builds, thermal, thermalEditor,structural, parametric, cylinderObjects, cadInspections } = await createApp(path.resolve(process.env.STUDIO_DATA_DIR || path.join(root, '.studio')));
if (process.argv.includes('--dev')) {
  const { createServer } = await import('vite');
  const disableHmr = process.env.STUDIO_HMR === '0';
  const vite = await createServer({ root, server: { middlewareMode: true, hmr: disableHmr ? false : undefined, ws: disableHmr ? false : undefined }, appType: 'spa' });
  app.use(vite.middlewares);
} else {
  app.use(express.static(path.join(root, 'dist')));
  app.get('/{*path}', (_req, res) => res.sendFile(path.join(root, 'dist', 'index.html')));
}
const port = Number(process.env.STUDIO_PORT || 4317);
const server = app.listen(port, '127.0.0.1', () => {
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('CAStudio did not bind a TCP listener');
  console.log(`CadFlow Studio → http://127.0.0.1:${address.port}`);
  process.send?.({ type: 'castudio-ready', port: address.port });
});
for (const signal of ['SIGINT', 'SIGTERM'] as const) process.once(signal, () => { void optimizations.dispose().then(()=>Promise.allSettled([builds.dispose(), thermal.dispose(), thermalEditor.dispose(),structural.dispose(), parametric.dispose(), cylinderObjects.dispose(), cadInspections.dispose()])).finally(() => process.exit(0)); });

// 开发入口：启动 Vite dev server + Electron（Electron 会自动拉起 Python 后端）。
// 一个命令、零额外依赖（不引 concurrently / wait-on）。
import { createServer } from 'vite'
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import path from 'node:path'
import electronPath from 'electron'

const uiDir = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

const server = await createServer({
  root: uiDir,
  server: { host: '127.0.0.1', port: 5173 },
})
await server.listen()
const address = server.httpServer.address()
const devUrl = `http://127.0.0.1:${address.port}`
console.log(`[dev] renderer: ${devUrl}`)

const child = spawn(electronPath, [uiDir], {
  cwd: uiDir,
  stdio: 'inherit',
  env: { ...process.env, GUARDIAN_DEV_URL: devUrl },
})

let closing = false
async function shutdown(code = 0) {
  if (closing) return
  closing = true
  try {
    await server.close()
  } catch {
    // ignore
  }
  process.exit(code)
}

child.on('exit', (code) => shutdown(code ?? 0))
process.on('SIGINT', () => {
  child.kill()
})

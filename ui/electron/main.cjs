// Electron 主进程：
// 1. 若已有外部后端（python pc_agent/main.py --gui 通过 GUARDIAN_API_URL 传入），直接连接；
// 2. 否则自己是后端宿主：启动 `python pc_agent/main.py --api-server --api-port <free>`，
//    健康检查通过后打开窗口，退出时结束后端子进程。
const { app, BrowserWindow, Menu, dialog, shell } = require('electron')
const { spawn } = require('node:child_process')
const path = require('node:path')
const net = require('node:net')
const http = require('node:http')

const uiDir = path.resolve(__dirname, '..')
const repoRoot = path.resolve(uiDir, '..')

let backend = null
let win = null

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.once('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address()
      server.close(() => resolve(port))
    })
  })
}

function checkHealth(port) {
  return new Promise((resolve) => {
    const req = http.get(
      { host: '127.0.0.1', port, path: '/api/health', timeout: 800 },
      (res) => {
        res.resume()
        resolve(res.statusCode === 200)
      },
    )
    req.on('error', () => resolve(false))
    req.on('timeout', () => {
      req.destroy()
      resolve(false)
    })
  })
}

async function waitForHealth(port, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (await checkHealth(port)) return true
    if (backend && backend.exitCode !== null) return false
    await new Promise((resolve) => setTimeout(resolve, 150))
  }
  return false
}

function pythonCommand() {
  if (process.env.GUARDIAN_PYTHON) return process.env.GUARDIAN_PYTHON
  return process.platform === 'win32' ? 'python' : 'python3'
}

async function startBackend() {
  const port = await freePort()
  backend = spawn(
    pythonCommand(),
    ['pc_agent/main.py', '--api-server', '--api-port', String(port)],
    {
      cwd: repoRoot,
      env: { ...process.env, PYTHONUNBUFFERED: '1' },
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    },
  )
  backend.stdout.on('data', (chunk) => process.stdout.write(`[backend] ${chunk}`))
  backend.stderr.on('data', (chunk) => process.stderr.write(`[backend] ${chunk}`))
  backend.on('error', (err) => {
    process.stderr.write(`[backend] spawn failed: ${err.message}\n`)
  })
  const ok = await waitForHealth(port)
  if (!ok) throw new Error('Python 后端启动失败（请确认 python 命令可用，或设置 GUARDIAN_PYTHON）')
  return `http://127.0.0.1:${port}`
}

function createWindow(apiUrl) {
  win = new BrowserWindow({
    width: 1040,
    height: 720,
    minWidth: 820,
    minHeight: 560,
    show: false,
    autoHideMenuBar: true,
    backgroundColor: '#ffffff',
    title: '安全管家',
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })
  win.once('ready-to-show', () => win.show())
  win.on('closed', () => {
    win = null
  })
  win.webContents.setWindowOpenHandler(({ url }) => {
    shell.openExternal(url)
    return { action: 'deny' }
  })

  const devUrl = process.env.GUARDIAN_DEV_URL
  if (devUrl) {
    const url = new URL(devUrl)
    url.searchParams.set('api', apiUrl)
    win.loadURL(url.toString())
  } else {
    win.loadFile(path.join(uiDir, 'dist', 'index.html'), {
      query: { api: apiUrl },
    })
  }
}

function stopBackend() {
  if (backend && backend.exitCode === null) {
    try {
      backend.kill()
    } catch {
      // ignore
    }
  }
  backend = null
}

app.whenReady().then(async () => {
  Menu.setApplicationMenu(null)
  try {
    const apiUrl = process.env.GUARDIAN_API_URL || (await startBackend())
    createWindow(apiUrl)
  } catch (err) {
    dialog.showErrorBox('安全管家', err.message || String(err))
    app.quit()
  }
})

app.on('window-all-closed', () => app.quit())
app.on('before-quit', stopBackend)
app.on('will-quit', stopBackend)

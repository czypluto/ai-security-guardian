// Electron 主进程：
// 1. 若已有外部后端（python pc_agent/main.py --gui 通过 GUARDIAN_API_URL 传入），直接连接；
// 2. 否则自己是后端宿主：启动 `python pc_agent/main.py --api-server --api-port <free>`，
//    健康检查通过后打开窗口，退出时结束后端子进程。
// 3. 关闭窗口默认隐藏到系统托盘（后台继续监控），通过托盘菜单退出。
const { app, BrowserWindow, Menu, Tray, nativeImage, dialog, shell } = require('electron')
const { spawn } = require('node:child_process')
const path = require('node:path')
const net = require('node:net')
const http = require('node:http')

const uiDir = path.resolve(__dirname, '..')
const repoRoot = path.resolve(uiDir, '..')
const iconPath = path.join(uiDir, 'assets', process.platform === 'win32' ? 'icon.ico' : 'icon.png')

let backend = null
let win = null
let tray = null
let trayTimer = null
let isQuitting = false

const trayIconPaths = {
  safe: path.join(uiDir, 'assets', 'icon-safe.png'),
  warning: path.join(uiDir, 'assets', 'icon-warning.png'),
  danger: path.join(uiDir, 'assets', 'icon-danger.png'),
}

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

function showWindow() {
  if (!win || win.isDestroyed()) return
  win.setSkipTaskbar(false)
  if (win.isMinimized()) win.restore()
  try {
    win.restore()
  } catch {
    // ignore
  }
  win.show()
  win.moveTop()
  win.focus()
  if (process.platform === 'win32') {
    // 后台进程启动时窗口可能继承隐藏/最小化状态，短暂置顶一次确保带到前台
    win.setAlwaysOnTop(true)
    win.setAlwaysOnTop(false)
  }
}

function createTray() {
  try {
    let image = nativeImage.createFromPath(iconPath)
    if (process.platform !== 'win32') {
      image = image.resize({ width: 16, height: 16 })
    }
    tray = new Tray(image)
    tray.setToolTip('安全管家')
    tray.setContextMenu(
      Menu.buildFromTemplate([
        { label: '显示窗口', click: showWindow },
        { type: 'separator' },
        {
          label: '退出',
          click: () => {
            isQuitting = true
            app.quit()
          },
        },
      ]),
    )
    tray.on('click', showWindow)
    tray.on('double-click', showWindow)
  } catch (err) {
    process.stderr.write(`[tray] create failed: ${err.message}\n`)
  }
}

function startTrayStatusPolling(apiUrl) {
  let parsed
  try {
    parsed = new URL(apiUrl)
  } catch {
    return
  }
  const labels = { safe: '安全', warning: '警告', danger: '危险' }
  const poll = () => {
    if (!tray) return
    const req = http.get(
      {
        hostname: parsed.hostname,
        port: parsed.port,
        path: '/api/state',
        timeout: 1000,
      },
      (res) => {
        let raw = ''
        res.on('data', (chunk) => (raw += chunk))
        res.on('end', () => {
          try {
            const state = JSON.parse(raw)
            const level = ['safe', 'warning', 'danger'].includes(state.sec_level)
              ? state.sec_level
              : 'safe'
            const image = nativeImage.createFromPath(trayIconPaths[level])
            if (!image.isEmpty()) tray.setImage(image)
            tray.setToolTip(`安全管家 · ${labels[level]}`)
          } catch {
            // ignore malformed state
          }
        })
      },
    )
    req.on('error', () => {})
    req.on('timeout', () => req.destroy())
  }
  poll()
  trayTimer = setInterval(poll, 3000)
}

function createWindow(apiUrl) {  win = new BrowserWindow({
    width: 1040,
    height: 720,
    minWidth: 820,
    minHeight: 560,
    show: false,
    autoHideMenuBar: true,
    backgroundColor: '#ffffff',
    title: '安全管家',
    icon: iconPath,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  })
  win.once('ready-to-show', () => {
    showWindow()
    setTimeout(showWindow, 300)
  })
  // 兜底：某些后台启动环境下 Windows 会继承 SW_SHOWMINIMIZED，重复唤醒几次
  setTimeout(showWindow, 1200)
  setTimeout(showWindow, 2400)
  win.on('close', (event) => {
    if (!isQuitting) {
      event.preventDefault()
      win.hide()
    }
  })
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

if (process.platform === 'win32') {
  app.setAppUserModelId('com.guardian.security')
}

app.whenReady().then(async () => {
  Menu.setApplicationMenu(null)
  try {
    const apiUrl = process.env.GUARDIAN_API_URL || (await startBackend())
    createTray()
    createWindow(apiUrl)
    startTrayStatusPolling(apiUrl)
  } catch (err) {
    dialog.showErrorBox('安全管家', err.message || String(err))
    app.quit()
  }
})

app.on('activate', showWindow)
app.on('window-all-closed', () => app.quit())
app.on('before-quit', () => {
  isQuitting = true
  if (trayTimer) {
    clearInterval(trayTimer)
    trayTimer = null
  }
  stopBackend()
})
app.on('will-quit', stopBackend)

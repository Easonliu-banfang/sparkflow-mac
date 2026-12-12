import Cocoa
import WebKit
import Darwin

// MARK: - 路径与常量

let home = NSHomeDirectory()
let baseDir = home + "/Library/Application Support/DouYinSparkFlow"
let appDir = baseDir + "/app"
let venvPython = baseDir + "/venv/bin/python"
let browsersPath = baseDir + "/ms-playwright"
let stateDir = baseDir + "/state"
let logDir = baseDir + "/logs"

let WEB_PORT: Int = configuredWebPort()
let LOGIN_PORT = 18090

// 端口以设置文件为准：用户在面板里改了端口，下次启动不会连错地方。
func configuredWebPort() -> Int {
    let path = appDir + "/webui_settings.json"
    guard let data = FileManager.default.contents(atPath: path),
          let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
          let port = obj["ui_port"] as? Int, port > 1024, port < 65536 else {
        return 8787
    }
    return port
}


func isPortOpen(_ port: Int) -> Bool {
    let s = socket(AF_INET, SOCK_STREAM, 0)
    if s < 0 { return false }
    defer { close(s) }
    var addr = sockaddr_in()
    addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
    addr.sin_family = sa_family_t(AF_INET)
    addr.sin_port = in_port_t(UInt16(port).bigEndian)
    addr.sin_addr.s_addr = inet_addr("127.0.0.1")
    let r = withUnsafePointer(to: &addr) { ptr -> Int32 in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
            connect(s, sa, socklen_t(MemoryLayout<sockaddr_in>.size))
        }
    }
    return r == 0
}

// MARK: - 后台服务管理

final class Backend {
    private var webProc: Process?
    private var loginProc: Process?
    private(set) var ownsProcesses = false

    func prepareDirs() {
        let fm = FileManager.default
        for d in [baseDir, logDir, stateDir, stateDir + "/login-profile", stateDir + "/browser-profiles"] {
            try? fm.createDirectory(atPath: d, withIntermediateDirectories: true)
        }
    }

    @discardableResult
    private func spawn(_ exe: String, _ args: [String], logName: String, env extra: [String: String]) -> Process? {
        guard FileManager.default.isExecutableFile(atPath: exe) else {
            NSLog("missing executable: \(exe)")
            return nil
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        p.currentDirectoryURL = URL(fileURLWithPath: appDir)

        var env = ProcessInfo.processInfo.environment
        env["PLAYWRIGHT_BROWSERS_PATH"] = browsersPath
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["LANG"] = "en_US.UTF-8"
        env["TZ"] = TimeZone.current.identifier
        for (k, v) in extra { env[k] = v }
        p.environment = env

        let logPath = logDir + "/" + logName
        rotateIfNeeded(logPath)
        FileManager.default.createFile(atPath: logPath, contents: nil)
        if let fh = FileHandle(forWritingAtPath: logPath) {
            fh.seekToEndOfFile()
            p.standardOutput = fh
            p.standardError = fh
        }
        do {
            try p.run()
            return p
        } catch {
            NSLog("spawn failed \(exe): \(error)")
            return nil
        }
    }

    // uvicorn 的访问日志没有自带轮转，长期用会一直长；超过 5MB 就换一份。
    private func rotateIfNeeded(_ path: String) {
        let fm = FileManager.default
        guard let attrs = try? fm.attributesOfItem(atPath: path),
              let size = attrs[.size] as? Int, size > 5 * 1024 * 1024 else { return }
        let old = path + ".1"
        try? fm.removeItem(atPath: old)
        try? fm.moveItem(atPath: path, toPath: old)
    }

    func start() {
        prepareDirs()

        // 扫码登录用的本机 Chromium（headful），供 Web 面板调用
        if !isPortOpen(LOGIN_PORT) {
            loginProc = spawn(venvPython, ["login_desktop_server.py"], logName: "login-desktop.log", env: [
                "LOGIN_DESKTOP_MODE": "native",
                "LOGIN_DESKTOP_API_PORT": String(LOGIN_PORT),
                "LOGIN_PROFILE_DIR": stateDir + "/login-profile",
                "LOGIN_DESKTOP_PROXY_MODE": "direct",
                "LOGIN_DESKTOP_IDLE_TIMEOUT_SECONDS": "7200",
            ])
        }

        // 主 Web 控制台
        if !isPortOpen(WEB_PORT) {
            webProc = spawn(venvPython, ["main.py", "--web", "--host", "127.0.0.1", "--port", String(WEB_PORT)], logName: "web.log", env: [
                "SPARKFLOW_LOGIN_DESKTOP_API_URL": "http://127.0.0.1:\(LOGIN_PORT)",
                "SPARKFLOW_LOGIN_DESKTOP_MODE": "native",
            ])
        }

        // 只有自己拉起来的进程才在退出时收掉；端口上已经有别人跑的服务就只当遥控器
        ownsProcesses = (webProc != nil || loginProc != nil)
    }

    private func postQuietly(_ url: String) {
        guard let u = URL(string: url) else { return }
        var req = URLRequest(url: u)
        req.httpMethod = "POST"
        req.timeoutInterval = 1.5
        let sem = DispatchSemaphore(value: 0)
        URLSession.shared.dataTask(with: req) { _, _, _ in sem.signal() }.resume()
        _ = sem.wait(timeout: .now() + 2)
    }

    func stop() {
        guard ownsProcesses else { return }
        postQuietly("http://127.0.0.1:\(LOGIN_PORT)/close")

        let procs = [webProc, loginProc].compactMap { $0 }.filter { $0.isRunning }
        for p in procs { p.terminate() }

        let deadline = Date().addingTimeInterval(3.0)
        while Date() < deadline {
            if procs.allSatisfy({ !$0.isRunning }) { break }
            usleep(100_000)
        }
        for p in procs where p.isRunning {
            kill(p.processIdentifier, SIGKILL)
        }

        // 兜底：只清掉「本应用的扫码登录浏览器」（靠 user-data-dir 精确定位），
        // 不碰定时任务用的 headless 浏览器，避免退出 App 时把正在跑的任务打断。
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/pkill")
        task.arguments = ["-f", "DouYinSparkFlow/state/login-profile"]
        try? task.run()
        task.waitUntilExit()
    }
}

// MARK: - 应用

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var overlay: NSView!
    var statusLabel: NSTextField!
    var spinner: NSProgressIndicator!
    var statusItem: NSStatusItem?
    let backend = Backend()
    private var popups: [NSWindow] = []

    private var pollTimer: Timer?
    private var waited: Double = 0
    private let maxWait: Double = 150

    func applicationDidFinishLaunching(_ notification: Notification) {
        // 单实例：已经开着一个就把它叫到前面，本进程直接退出，
        // 否则两个实例会共用同一套后台服务，先退出的那个把服务一起带走。
        if let bid = Bundle.main.bundleIdentifier {
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bid)
                .filter { $0.processIdentifier != ProcessInfo.processInfo.processIdentifier }
            if let other = others.first {
                // 菜单栏应用没有 Dock 图标可点，重复启动时要让已在跑的实例把窗口亮出来
                DistributedNotificationCenter.default().postNotificationName(
                    NSNotification.Name("ai.workbuddy.douyin.sparkflow.show"),
                    object: nil, userInfo: nil, deliverImmediately: true)
                other.activate(options: [.activateAllWindows])
                usleep(300_000)
                NSApp.terminate(nil)
                return
            }
        }

        buildMenu()
        buildWindow()
        setupStatusItem()

        DistributedNotificationCenter.default().addObserver(
            self,
            selector: #selector(handleShowRequest),
            name: NSNotification.Name("ai.workbuddy.douyin.sparkflow.show"),
            object: nil)

        backend.start()
        ensureSchedulerAgent()
        setStatus("正在启动本地服务…")
        pollTimer = Timer.scheduledTimer(withTimeInterval: 0.35, repeats: true) { [weak self] _ in
            self?.tick()
        }
    }

    // MARK: 定时任务（launchd）
    // macOS 的 crontab 不可靠：写进去了也不执行，睡眠期间错过的时间点也不补跑。
    // 这里改用 LaunchAgent：每 5 分钟唤醒一次 bin/scheduler.py，由它判断
    // 是否在发送窗口内、是否到了间隔，满足才真正跑 main.py --doTask。
    private let schedulerLabel = "ai.workbuddy.douyin.sparkflow.scheduler"

    private func schedulerPlistPath() -> String {
        NSHomeDirectory() + "/Library/LaunchAgents/\(schedulerLabel).plist"
    }

    private func schedulerPlistContent() -> String {
        """
        <?xml version="1.0" encoding="UTF-8"?>
        <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
        <plist version="1.0">
        <dict>
            <key>Label</key><string>\(schedulerLabel)</string>
            <key>ProgramArguments</key>
            <array>
                <string>\(venvPython)</string>
                <string>\(baseDir)/bin/scheduler.py</string>
            </array>
            <key>EnvironmentVariables</key>
            <dict>
                <key>PLAYWRIGHT_BROWSERS_PATH</key><string>\(browsersPath)</string>
                <key>PYTHONUNBUFFERED</key><string>1</string>
                <key>LANG</key><string>en_US.UTF-8</string>
            </dict>
            <key>StartInterval</key><integer>300</integer>
            <key>RunAtLoad</key><false/>
            <key>StandardOutPath</key><string>/dev/null</string>
            <key>StandardErrorPath</key><string>\(logDir)/scheduler.err.log</string>
            <key>ProcessType</key><string>Interactive</string>
            <key>LimitLoadToSessionType</key><string>Aqua</string>
        </dict>
        </plist>
        """
    }

    private func ensureSchedulerAgent() {
        let plistPath = schedulerPlistPath()
        let content = schedulerPlistContent()

        // 自愈：文件丢了或被改坏就重写（内容只跟安装路径有关）
        let existing = try? String(contentsOfFile: plistPath, encoding: .utf8)
        let changed = (existing != content)
        if changed {
            try? FileManager.default.createDirectory(
                atPath: (plistPath as NSString).deletingLastPathComponent,
                withIntermediateDirectories: true)
            do {
                try content.write(toFile: plistPath, atomically: true, encoding: .utf8)
                launcherLog("scheduler plist 已写入")
            } catch {
                launcherLog("scheduler plist 写入失败: \(error)")
                return
            }
        }

        let uid = String(getuid())
        let loaded = isSchedulerLoaded(uid: uid)
        if loaded && !changed { return }
        if loaded {
            // 内容变了要重新加载才会生效
            runLaunchctl(["bootout", "gui/\(uid)/\(schedulerLabel)"], note: "bootout")
        }
        runLaunchctl(["bootstrap", "gui/\(uid)", plistPath], note: "bootstrap")
        runLaunchctl(["kickstart", "gui/\(uid)/\(schedulerLabel)"], note: "kickstart")
    }

    private func isSchedulerLoaded(uid: String) -> Bool {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        p.arguments = ["print", "gui/\(uid)/\(schedulerLabel)"]
        p.standardOutput = FileHandle(forWritingAtPath: "/dev/null")
        p.standardError = FileHandle(forWritingAtPath: "/dev/null")
        do { try p.run() } catch { return false }
        p.waitUntilExit()
        return p.terminationStatus == 0
    }

    private func runLaunchctl(_ args: [String], note: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        p.arguments = args
        do {
            try p.run()
            p.waitUntilExit()
            launcherLog("scheduler \(note) exit=\(p.terminationStatus)")
        } catch {
            launcherLog("scheduler \(note) 启动失败: \(error)")
        }
    }

    private func launcherLog(_ message: String) {
        let path = logDir + "/launcher.log"
        let line = ISO8601DateFormatter().string(from: Date()) + " " + message + "\n"
        if let fh = FileHandle(forWritingAtPath: path) {
            fh.seekToEndOfFile()
            fh.write(Data(line.utf8))
            try? fh.close()
        } else {
            try? line.write(toFile: path, atomically: true, encoding: .utf8)
        }
    }

    private func buildWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1280, height: 880)
        window = NSWindow(contentRect: rect,
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        window.title = "抖音火花助手"
        window.delegate = self
        window.minSize = NSSize(width: 900, height: 640)
        window.center()
        window.setFrameAutosaveName("SparkFlowMainWindow")

        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")

        webView = WKWebView(frame: rect, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        window.contentView = webView

        // 启动遮罩
        let ov = NSView(frame: rect)
        ov.autoresizingMask = [.width, .height]
        ov.wantsLayer = true
        ov.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor

        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false

        spinner = NSProgressIndicator()
        spinner.style = .spinning
        spinner.controlSize = .regular
        spinner.startAnimation(nil)

        let title = NSTextField(labelWithString: "抖音火花助手")
        title.font = NSFont.systemFont(ofSize: 20, weight: .semibold)

        statusLabel = NSTextField(labelWithString: "正在启动本地服务…")
        statusLabel.font = NSFont.systemFont(ofSize: 12)
        statusLabel.textColor = .secondaryLabelColor

        stack.addArrangedSubview(spinner)
        stack.addArrangedSubview(title)
        stack.addArrangedSubview(statusLabel)
        ov.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: ov.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: ov.centerYAnchor),
        ])
        window.contentView?.addSubview(ov)
        overlay = ov

        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func setStatus(_ text: String) {
        DispatchQueue.main.async { self.statusLabel?.stringValue = text }
    }

    private func tick() {
        waited += 0.35
        if isPortOpen(WEB_PORT) {
            pollTimer?.invalidate()
            pollTimer = nil
            setStatus("服务已就绪，正在加载控制台…")
            loadConsole()
            return
        }
        if waited > maxWait {
            pollTimer?.invalidate()
            pollTimer = nil
            spinner?.stopAnimation(nil)
            setStatus("启动超时。日志：\n" + logDir + "/web.log")
        }
    }

    private func loadConsole() {
        var req = URLRequest(url: URL(string: "http://127.0.0.1:\(WEB_PORT)/")!)
        req.cachePolicy = .reloadIgnoringLocalCacheData
        webView.load(req)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if overlay != nil {
            overlay.isHidden = true
            overlay.removeFromSuperview()
            overlay = nil
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        setStatus("连接本地服务失败，稍后自动重试…")
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.5) { [weak self] in
            guard let self = self else { return }
            if isPortOpen(WEB_PORT) { self.loadConsole() }
        }
    }

    // 允许在系统浏览器里打开外链；本机地址（二维码等）用内置小窗口，
    // 因为系统浏览器没有面板的登录 cookie，打开只会看到 401。
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        guard let url = navigationAction.request.url else { return nil }
        let host = (url.host ?? "").lowercased()
        if host == "127.0.0.1" || host == "localhost" {
            openPopup(url)
        } else {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    private func openPopup(_ url: URL) {
        popups.removeAll { !$0.isVisible }
        let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 860),
                         styleMask: [.titled, .closable, .resizable],
                         backing: .buffered, defer: false)
        w.title = "登录二维码"
        w.isReleasedWhenClosed = false
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        let wv = WKWebView(frame: w.contentRect(forFrameRect: w.frame), configuration: cfg)
        wv.autoresizingMask = [.width, .height]
        w.contentView = wv
        w.center()
        popups.append(w)
        wv.load(URLRequest(url: url))
        w.makeKeyAndOrderFront(nil)
    }

    // MARK: JS 原生对话框
    // WKWebView 不实现这些回调时，window.confirm() 会直接返回 false，
    // 页面里"确定/取消"的确认框就会静默变成"取消"（保存登录态时正是如此）。

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "抖音火花助手"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        present(alert) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "抖音火花助手"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        present(alert) { response in
            completionHandler(response == .alertFirstButtonReturn)
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = "抖音火花助手"
        alert.informativeText = prompt
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.window.initialFirstResponder = field
        present(alert) { response in
            completionHandler(response == .alertFirstButtonReturn ? field.stringValue : nil)
        }
    }

    private func present(_ alert: NSAlert, completion: @escaping (NSApplication.ModalResponse) -> Void) {
        if let win = window, win.isVisible {
            alert.beginSheetModal(for: win) { response in completion(response) }
        } else {
            completion(alert.runModal())
        }
    }

    // 菜单栏常驻：关窗口只是收起来，服务继续跑，Dock 里不留图标
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        sender.orderOut(nil)
        return false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showConsole()
        return true
    }

    @objc private func showConsole() {
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    @objc private func handleShowRequest() {
        DispatchQueue.main.async { self.showConsole() }
    }

    private func setupStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = item.button {
            if let image = NSImage(systemSymbolName: "flame.fill", accessibilityDescription: "抖音火花助手") {
                image.isTemplate = true
                button.image = image
                button.imagePosition = .imageOnly
            } else {
                // 极老的系统没有这个 SF Symbol，退化成文字，保证一定有入口
                button.title = "火花"
            }
            button.toolTip = "抖音火花助手"
        }
        let menu = NSMenu()
        menu.addItem(withTitle: "打开控制台", action: #selector(showConsole), keyEquivalent: "")
        menu.addItem(withTitle: "在浏览器中打开", action: #selector(openInBrowser), keyEquivalent: "")
        menu.addItem(withTitle: "重新载入", action: #selector(reload), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "打开数据文件夹", action: #selector(openDataFolder), keyEquivalent: "")
        menu.addItem(withTitle: "打开日志文件夹", action: #selector(openLogs), keyEquivalent: "")
        menu.addItem(.separator())
        menu.addItem(withTitle: "退出（并停止后台服务）", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.menu = menu
        statusItem = item
    }


    func applicationWillTerminate(_ notification: Notification) {
        pollTimer?.invalidate()
        backend.stop()
    }

    // MARK: 菜单

    private func buildMenu() {
        let main = NSMenu()

        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        appMenu.addItem(withTitle: "关于抖音火花助手", action: #selector(about), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "打开数据文件夹", action: #selector(openDataFolder), keyEquivalent: "")
        appMenu.addItem(withTitle: "打开日志文件夹", action: #selector(openLogs), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        appMenu.addItem(withTitle: "退出（并停止后台服务）", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        // 编辑菜单：WKWebView 的复制/粘贴/全选靠菜单项的 responder chain 触发，
        // 没有这个菜单，⌘C / ⌘V / ⌘A 在网页里全是哑的（输入框也粘不进去）。
        let editItem = NSMenuItem()
        main.addItem(editItem)
        let editMenu = NSMenu(title: "编辑")
        editItem.submenu = editMenu

        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        let redoItem = editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        redoItem.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "复制", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")

        let viewItem = NSMenuItem()
        main.addItem(viewItem)
        let viewMenu = NSMenu(title: "视图")
        viewItem.submenu = viewMenu
        viewMenu.addItem(withTitle: "重新载入", action: #selector(reload), keyEquivalent: "r")
        viewMenu.addItem(withTitle: "在浏览器中打开", action: #selector(openInBrowser), keyEquivalent: "b")
        viewMenu.addItem(.separator())
        viewMenu.addItem(withTitle: "实际大小", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "0")

        NSApp.mainMenu = main
    }

    @objc private func about() {
        let a = NSAlert()
        a.messageText = "抖音火花助手 (DouYin SparkFlow)"
        a.informativeText = "本地封装版 · 数据目录：\n" + baseDir + "\n\n服务地址：http://127.0.0.1:\(WEB_PORT)"
        a.runModal()
    }

    @objc private func openDataFolder() {
        NSWorkspace.shared.open(URL(fileURLWithPath: baseDir))
    }

    @objc private func openLogs() {
        NSWorkspace.shared.open(URL(fileURLWithPath: logDir))
    }

    @objc private func reload() {
        loadConsole()
    }

    @objc private func openInBrowser() {
        NSWorkspace.shared.open(URL(string: "http://127.0.0.1:\(WEB_PORT)/")!)
    }
}

// MARK: - 入口

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
// .accessory：只在菜单栏出现，不占 Dock、不进 ⌘Tab
app.setActivationPolicy(.accessory)
app.run()

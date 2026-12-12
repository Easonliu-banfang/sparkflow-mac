import Foundation
import AppKit

// MARK: - 后台服务管理

/// 拉起 python 后端（web + login_desktop），退出时收掉自己拉起的进程。
/// 原则不变：端口上已经有服务在跑，就只当客户端，不重复拉起。
final class ServerManager {
    static let shared = ServerManager()

    private var webProc: Process?
    private var loginProc: Process?
    private(set) var ownsProcesses = false

    private init() {}

    // MARK: 路径

    private var venvPython: String {
        Paths.base.appendingPathComponent("venv/bin/python").path
    }
    private var browsersPath: String {
        Paths.base.appendingPathComponent("ms-playwright").path
    }
    private var loginProfileDir: String {
        Paths.state.appendingPathComponent("login-profile").path
    }
    private var schedulerScript: String {
        Paths.base.appendingPathComponent("bin/scheduler.py").path
    }
    private var schedulerLabel: String { "ai.workbuddy.douyin.sparkflow.scheduler" }

    private var loginPort: Int { 18090 }

    // MARK: 端口探测

    private func isPortOpen(_ port: Int) -> Bool {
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

    // MARK: 目录

    private func prepareDirs() {
        let fm = FileManager.default
        for d in [Paths.base.path, Paths.logs.path, Paths.state.path,
                  loginProfileDir] {
            try? fm.createDirectory(atPath: d, withIntermediateDirectories: true)
        }
    }

    // MARK: 启动子进程

    @discardableResult
    private func spawn(_ exe: String, _ args: [String], logName: String,
                       env extra: [String: String]) -> Process? {
        guard FileManager.default.isExecutableFile(atPath: exe) else {
            Trace.log("server: missing executable \(exe)")
            return nil
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: exe)
        p.arguments = args
        p.currentDirectoryURL = Paths.app

        var env = ProcessInfo.processInfo.environment
        env["PLAYWRIGHT_BROWSERS_PATH"] = browsersPath
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["LANG"] = "en_US.UTF-8"
        env["TZ"] = TimeZone.current.identifier
        for (k, v) in extra { env[k] = v }
        p.environment = env

        let logPath = Paths.logs.appendingPathComponent(logName).path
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
            Trace.log("server: spawn failed \(exe): \(error)")
            return nil
        }
    }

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

        // 扫码登录用的本机 Chromium（headful），独立进程 18090
        if !isPortOpen(loginPort) {
            loginProc = spawn(venvPython, ["login_desktop_server.py"],
                              logName: "login-desktop.log", env: [
                "LOGIN_DESKTOP_MODE": "native",
                "LOGIN_DESKTOP_API_PORT": String(loginPort),
                "LOGIN_PROFILE_DIR": loginProfileDir,
                "LOGIN_DESKTOP_PROXY_MODE": "direct",
                "LOGIN_DESKTOP_IDLE_TIMEOUT_SECONDS": "7200",
            ])
        }

        // 主 Web 控制台
        if !isPortOpen(Paths.webPort) {
            webProc = spawn(venvPython,
                            ["main.py", "--web", "--host", "127.0.0.1",
                             "--port", String(Paths.webPort)],
                            logName: "web.log", env: [
                "SPARKFLOW_LOGIN_DESKTOP_API_URL": "http://127.0.0.1:\(loginPort)",
                "SPARKFLOW_LOGIN_DESKTOP_MODE": "native",
            ])
        }

        // 只有自己拉起来的进程才在退出时收掉
        ownsProcesses = (webProc != nil || loginProc != nil)
        ensureSchedulerAgent()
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
        postQuietly("http://127.0.0.1:\(loginPort)/close")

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

        // 兜底：只清掉本应用的扫码登录浏览器
        let task = Process()
        task.executableURL = URL(fileURLWithPath: "/usr/bin/pkill")
        task.arguments = ["-f", "DouYinSparkFlow/state/login-profile"]
        try? task.run()
        task.waitUntilExit()
    }

    // MARK: 定时任务（launchd）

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
                <string>\(schedulerScript)</string>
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
            <key>StandardErrorPath</key><string>\(Paths.logs.appendingPathComponent("scheduler.err.log").path)</string>
            <key>ProcessType</key><string>Interactive</string>
            <key>LimitLoadToSessionType</key><string>Aqua</string>
        </dict>
        </plist>
        """
    }

    private func ensureSchedulerAgent() {
        let plistPath = schedulerPlistPath()
        let content = schedulerPlistContent()

        let existing = try? String(contentsOfFile: plistPath, encoding: .utf8)
        let changed = (existing != content)
        if changed {
            try? FileManager.default.createDirectory(
                atPath: (plistPath as NSString).deletingLastPathComponent,
                withIntermediateDirectories: true)
            do {
                try content.write(toFile: plistPath, atomically: true, encoding: .utf8)
            } catch {
                Trace.log("server: scheduler plist 写入失败 \(error)")
                return
            }
        }

        let uid = String(getuid())
        let loaded = isSchedulerLoaded(uid: uid)
        if loaded && !changed { return }
        if loaded {
            runLaunchctl(["bootout", "gui/\(uid)/\(schedulerLabel)"])
        }
        runLaunchctl(["bootstrap", "gui/\(uid)", plistPath])
        runLaunchctl(["kickstart", "gui/\(uid)/\(schedulerLabel)"])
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

    private func runLaunchctl(_ args: [String]) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
        p.arguments = args
        do {
            try p.run()
            p.waitUntilExit()
        } catch {
            Trace.log("server: launchctl \(args.first ?? "") 失败 \(error)")
        }
    }
}

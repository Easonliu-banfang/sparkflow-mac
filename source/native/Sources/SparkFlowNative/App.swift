import SwiftUI
import AppKit

@main
struct SparkFlowNativeApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @StateObject private var state = AppState.shared

    var body: some Scene {
        // 只有一个菜单栏图标。原生控制台窗口已经删掉（界面只留网页版），
        // 所以这里不再有 WindowGroup：没有窗口可开，也就不会一启动就弹出
        // 那个「已经被删掉的控制台」。MenuBarExtra 同时负责起后台服务和退出收进程。
        MenuBarExtra {
            MenuBarPanel()
                .environmentObject(state)
        } label: {
            Image(systemName: "flame.fill")
        }
        .menuBarExtraStyle(.menu)
    }
}

enum WindowID {
    static let main = "sparkflow-main"
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        // 开发用：`SparkFlowNative --snapshot <png>` 把今日页离屏渲染成图片后退出。
        // 沙箱里拿不到屏幕录制权限，这是唯一能核对 UI 的办法。
        let args = CommandLine.arguments
        if args.contains("--clicktest") {
            ClickTest.run()
            return
        }

        if args.contains("--uitest") {
            let pane = args.firstIndex(of: "--page").flatMap { index -> String? in
                index + 1 < args.count ? args[index + 1] : nil
            } ?? "today"
            UITest.run(pane: pane)
            return
        }

        if args.contains("--apitest") {
            APITest.run()
            return
        }

        if let index = args.firstIndex(of: "--snapshot"), index + 1 < args.count {
            let page = args.count > index + 2 ? args[index + 2] : "today"
            Snapshot.render(to: args[index + 1], page: page)
            return
        }

        // 接管后端：端口没跑就拉起（web + login_desktop + scheduler），
        // 原生版独立撑起整套服务。
        ServerManager.shared.start()

        // 服务状态要和窗口无关地持续刷新，否则菜单栏里的数字会停在启动那一刻
        Trace.log("launch: windowCount=\(NSApp.windows.count) policy=\(NSApp.activationPolicy().rawValue)")
        MainActor.assumeIsolated {
            AppState.shared.start()
        }

        // 启动后直接把网页版打开：原生控制台已经删掉，浏览器是唯一入口。
        // 服务是刚 spawn 出来的，端口还没 listen，这里先等它就绪，
        // 否则浏览器会先拿到一个「无法连接」，用户看到的就是白屏。
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) {
            self.openWebConsoleWhenReady(attempt: 0)
        }

        Task { @MainActor in
            let first = await ProgressLoader.load()
            if first != ProgressCache.shared.snapshot {
                ProgressCache.shared.snapshot = first
            }
        }

        // 头像走 AsyncImage + URLCache，把缓存池调大；再定时刷新头像映射
        URLCache.shared = URLCache(memoryCapacity: 64 * 1024 * 1024,
                                   diskCapacity: 256 * 1024 * 1024)
        Task { @MainActor in
            await AvatarStore.shared.refresh()
            while !Task.isCancelled {
                try? await Task.sleep(for: .seconds(60))
                await AvatarStore.shared.refresh()
            }
        }
    }

    /// 端口就绪后再开浏览器；最多等 15 秒，超时也照样打开，
    /// 让浏览器自己报「连不上」比让用户点了没反应更容易排查。
    private func openWebConsoleWhenReady(attempt: Int) {
        if APIClient.isServerUp() || attempt >= 30 {
            Trace.log("launch: open web console attempt=\(attempt)")
            ExternalApps.openWebConsole()
            return
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
            self.openWebConsoleWhenReady(attempt: attempt + 1)
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        ServerManager.shared.stop()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        // 菜单栏常驻：关窗口只是收起来，服务继续跑
        false
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        // 点 Dock / 再次双击 app：没有原生窗口可显示，打开网页版即可。
        ExternalApps.openWebConsole()
        return true
    }
}

extension Notification.Name {
    static let sparkflowShowWindow = Notification.Name("ai.workbuddy.douyin.sparkflow.native.show")
    /// 让页面内部能请求切换侧边栏分区（例如今日页的「执行进度」按钮）。
    static let sparkflowSelectPane = Notification.Name("ai.workbuddy.douyin.sparkflow.native.pane")
}

// MARK: - 菜单栏

/// 菜单：在浏览器中打开 / 重新载入 · 数据文件夹 / 日志文件夹 · 退出。
/// 原来的「打开控制台」已去掉：控制台只用浏览器那一套，原生窗口不再作为入口。
struct MenuBarPanel: View {
    @EnvironmentObject private var state: AppState

    var body: some View {
        Button("在浏览器中打开") {
            Trace.log("menubar: open in browser")
            ExternalApps.openWebConsole()
        }

        Button("重新载入") {
            Trace.log("menubar: reload")
            Task { await state.refresh() }
        }

        Divider()

        Button("打开数据文件夹") {
            NSWorkspace.shared.open(Paths.base)
        }

        Button("打开日志文件夹") {
            NSWorkspace.shared.open(Paths.logs)
        }

        Divider()

        Button("退出（并停止后台服务）") {
            Trace.log("menubar: quit")
            NSApp.terminate(nil)
        }
    }
}

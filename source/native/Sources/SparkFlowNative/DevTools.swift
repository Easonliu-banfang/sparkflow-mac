import SwiftUI
import AppKit

// 开发期自检工具。都靠命令行参数触发，正常运行不会走到。
//
//   --snapshot <png> [page]   离屏渲染某一页（today/accounts/login/logs/send/auto/settings/progress）
//   --apitest                 用 App 自己的网络层打一遍写接口，参数取当前值（幂等）
//   --uitest  [--page x]      打开真实窗口并 dump 视图树（类型/坐标/是否可点）
//   --clicktest               程序化选中侧边栏每一行，看详情区是否跟着换

// MARK: - 离屏渲染

enum Snapshot {
    @MainActor
    static func render(to path: String, page: String = "today") {
        Task { @MainActor in
            let state = AppState.shared
            await state.refresh()

            let full = page == "window"
            let tall = page == "auto" || page == "send" || page == "login"
            let size = full ? CGSize(width: 1000, height: 680)
                : (tall ? CGSize(width: 782, height: 1500) : CGSize(width: 782, height: 640))
            let body: AnyView
            switch page {
            case "window": body = AnyView(RootView().environmentObject(state))
            case "accounts": body = AnyView(AccountsView())
            case "login": body = AnyView(LoginWorkspaceView())
            case "logs": body = AnyView(LogsView())
            case "send": body = AnyView(SendSettingsView())
            case "auto": body = AnyView(AutoReplyView())
            case "settings": body = AnyView(SystemSettingsView())
            case "progress": body = AnyView(ProgressView())
            default: body = AnyView(TodayView())
            }

            // NSHostingView 走真实渲染路径，ScrollView / Form 都能出内容；
            // ImageRenderer 对这两类容器只画背景。
            let host = NSHostingView(rootView: body.environmentObject(state))
            host.frame = NSRect(origin: .zero, size: size)

            let window = NSWindow(
                contentRect: NSRect(origin: .zero, size: size),
                styleMask: [.borderless],
                backing: .buffered,
                defer: false
            )
            window.contentView = host
            window.layoutIfNeeded()
            host.layoutSubtreeIfNeeded()

            try? await Task.sleep(for: .seconds(1.2))
            host.layoutSubtreeIfNeeded()
            host.display()

            guard let rep = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
                FileHandle.standardError.write(Data("snapshot: no rep\n".utf8))
                NSApp.terminate(nil)
                return
            }
            host.cacheDisplay(in: host.bounds, to: rep)
            if let png = rep.representation(using: .png, properties: [:]) {
                try? png.write(to: URL(fileURLWithPath: path))
                FileHandle.standardError.write(Data("snapshot: \(path)\n".utf8))
            }
            window.contentView = nil
            NSApp.terminate(nil)
        }
    }
}

// MARK: - 接口自检

/// 只读探测：绝不写配置。之前这里用「保存」接口做验证，结果把
/// ignoreKeywords 之类的字段覆盖成了空值 —— 自检不该有副作用。
enum APITest {
    @MainActor
    static func run() {
        Task { @MainActor in
            var out = "==== apitest (read-only) ====\n"

            func probe(_ label: String, _ body: @escaping () async throws -> Data) async {
                do {
                    let data = try await body()
                    let text = String(decoding: data.prefix(120), as: UTF8.self)
                    out += "[OK]   \(label) → \(text.replacingOccurrences(of: "\n", with: " "))\n"
                } catch {
                    out += "[FAIL] \(label) → \(error.localizedDescription)\n"
                }
            }

            await probe("GET /api/ops/overview") {
                try await WebClient.shared.getData("/api/ops/overview")
            }
            await probe("GET /api/task-progress") {
                try await WebClient.shared.getData("/api/task-progress")
            }
            await probe("GET /login-desktop/status") {
                try await WebClient.shared.getData("/login-desktop/status")
            }

            // preview 只做解析，不落盘
            let send = LocalData.sendSettings()
            let schedule = String(format: "%02d:00-%02d:00/%dm",
                                  send.startHour, send.endHour, send.scheduleIntervalMinutes)
            await probe("POST /ops/schedule/preview") {
                try await WebClient.shared.post("/ops/schedule/preview",
                                                ["daily_schedule": schedule])
            }

            Trace.log(out)
            FileHandle.standardError.write(Data(out.utf8))
            NSApp.terminate(nil)
        }
    }
}

// MARK: - 视图树自检

enum UITest {
    @MainActor
    static func run(pane: String) {
        Task { @MainActor in
            let state = AppState.shared
            await state.refresh()

            let size = CGSize(width: 1060, height: 720)
            let window = NSWindow(
                contentRect: NSRect(origin: .zero, size: size),
                styleMask: [.titled, .resizable],
                backing: .buffered,
                defer: false
            )

            let root = RootView()
                .environmentObject(state)
                .frame(width: size.width, height: size.height)

            let host = NSHostingView(rootView: root)
            host.frame = NSRect(origin: .zero, size: size)
            window.contentView = host
            window.makeKeyAndOrderFront(nil)
            window.layoutIfNeeded()
            host.layoutSubtreeIfNeeded()

            try? await Task.sleep(for: .seconds(2.0))
            host.layoutSubtreeIfNeeded()

            var out = "==== uitest pane=\(pane) ====\n"
            out += "window frame=\(window.frame) visible=\(window.isVisible)\n"
            Self.walk(host, depth: 0, out: &out, budget: 900)
            out += "==== end ====\n"

            Trace.log(out)
            FileHandle.standardError.write(Data(out.utf8))
            window.contentView = nil
            NSApp.terminate(nil)
        }
    }

    private static func walk(_ view: NSView, depth: Int, out: inout String, budget: Int) {
        guard depth < 14, out.count < 90_000 else { return }

        let indent = String(repeating: "  ", count: depth)
        let type = String(describing: type(of: view))
        var line = "\(indent)\(type) \(fmt(view.frame))"

        if view.isHidden { line += " hidden" }
        if view.alphaValue < 1 { line += " alpha=\(String(format: "%.2f", view.alphaValue))" }
        if let control = view as? NSControl {
            line += control.isEnabled ? " enabled" : " DISABLED"
            if let button = view as? NSButton, !button.title.isEmpty {
                line += " title=[" + button.title + "]"
            }
        }
        out += line + "\n"

        let children = view.subviews
        if children.count > budget { return }
        for child in children {
            walk(child, depth: depth + 1, out: &out, budget: budget)
        }
    }

    private static func fmt(_ rect: NSRect) -> String {
        String(format: "[%.0f,%.0f %.0fx%.0f]", rect.minX, rect.minY, rect.width, rect.height)
    }
}

// MARK: - 侧边栏点击自检

enum ClickTest {
    @MainActor
    static func run() {
        Task { @MainActor in
            let state = AppState.shared
            await state.refresh()

            let size = CGSize(width: 1060, height: 720)
            let window = NSWindow(
                contentRect: NSRect(origin: .zero, size: size),
                styleMask: [.titled, .resizable],
                backing: .buffered, defer: false
            )
            let host = NSHostingView(rootView: RootView().environmentObject(state))
            host.frame = NSRect(origin: .zero, size: size)
            window.contentView = host
            window.makeKeyAndOrderFront(nil)
            window.layoutIfNeeded()
            host.layoutSubtreeIfNeeded()
            try? await Task.sleep(for: .seconds(1.5))

            guard let outline = Self.findTable(host) else {
                Trace.log("clicktest: sidebar list not found")
                NSApp.terminate(nil)
                return
            }

            var out = "==== clicktest ====\n"
            out += "rows=\(outline.numberOfRows)\n"

            for row in 0..<outline.numberOfRows {
                outline.selectRowIndexes(IndexSet(integer: row), byExtendingSelection: false)
                if let delegate = outline.delegate {
                    delegate.tableViewSelectionDidChange?(
                        Notification(name: NSTableView.selectionDidChangeNotification, object: outline)
                    )
                }
                try? await Task.sleep(for: .milliseconds(420))
                host.layoutSubtreeIfNeeded()
                out += "row \(row) → detail=\(Self.detailSignature(host))\n"
            }

            Trace.log(out)
            FileHandle.standardError.write(Data(out.utf8))
            window.contentView = nil
            NSApp.terminate(nil)
        }
    }

    private static func findTable(_ view: NSView) -> NSTableView? {
        if let table = view as? NSTableView { return table }
        for child in view.subviews {
            if let found = findTable(child) { return found }
        }
        return nil
    }

    private static func detailSignature(_ host: NSView) -> String {
        guard let split = findSplit(host), split.arrangedSubviews.count > 1 else {
            return "no-split"
        }
        var names: [String] = []
        collect(split.arrangedSubviews[1], into: &names, depth: 0)
        return "\(names.count) views"
    }

    private static func findSplit(_ view: NSView) -> NSSplitView? {
        if let split = view as? NSSplitView { return split }
        for child in view.subviews {
            if let found = findSplit(child) { return found }
        }
        return nil
    }

    private static func collect(_ view: NSView, into names: inout [String], depth: Int) {
        guard depth < 8, names.count < 60 else { return }
        names.append(String(describing: type(of: view)))
        for child in view.subviews { collect(child, into: &names, depth: depth + 1) }
    }
}

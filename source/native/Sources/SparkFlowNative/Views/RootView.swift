import SwiftUI
import AppKit

// MARK: - 导航

enum Pane: String, CaseIterable, Identifiable {
    case today, progress, send, autoReply, accounts, settings, logs

    var id: String { rawValue }

    var title: String {
        switch self {
        case .today: return "今日"
        case .progress: return "执行进度"
        case .send: return "续火花"
        case .autoReply: return "智能回复"
        case .accounts: return "账号与登录"
        case .settings: return "设置"
        case .logs: return "运行日志"
        }
    }

    /// 网页版用的是轮廓图标，不是填充图标。
    var icon: String {
        switch self {
        case .today: return "sun.max"
        case .progress: return "waveform.path.ecg"
        case .send: return "paperplane"
        case .autoReply: return "sparkles"
        case .accounts: return "person.2"
        case .settings: return "slider.horizontal.3"
        case .logs: return "doc.text"
        }
    }

    /// 主组五项，其余收在「管理」下 —— 和网页侧边栏的分组一致。
    static let primary: [Pane] = [.today, .progress, .send, .autoReply, .accounts]
    static let managed: [Pane] = [.settings, .logs]
}

// MARK: - 主窗口

struct RootView: View {
    @EnvironmentObject private var state: AppState
    @State private var selection: Pane? = .today
    @AppStorage("sparkflow-theme") private var theme = ""

    var body: some View {
        NavigationSplitView {
            SidebarView(selection: $selection)
                .navigationSplitViewColumnWidth(min: 208, ideal: 216, max: 260)
                .onChange(of: selection) { _, new in
                    Trace.log("sidebar: select \(new?.rawValue ?? "nil")")
                }
                .onReceive(NotificationCenter.default.publisher(for: .sparkflowSelectPane)) { note in
                    if let raw = note.object as? String, let pane = Pane(rawValue: raw) {
                        selection = pane
                    }
                }
        } detail: {
            detail(for: selection ?? .today)
        }
        .frame(minWidth: 880, minHeight: 620)
        .preferredColorScheme(colorSchemeOverride)
    }

    private var colorSchemeOverride: ColorScheme? {
        switch theme {
        case "light": return .light
        case "dark": return .dark
        default: return nil   // 跟随系统
        }
    }

    @ViewBuilder
    private func detail(for pane: Pane) -> some View {
        switch pane {
        case .today: TodayView()
        case .progress: ProgressView()
        case .accounts: AccountsView()
        case .send: SendSettingsView()
        case .autoReply: AutoReplyView()
        case .settings: SystemSettingsView()
        case .logs: LogsView()
        }
    }
}

// MARK: - 外部入口

/// 原生窗口 + 系统浏览器两个入口。旧壳已合并进原生版，不再有第三个入口。
enum ExternalApps {
    static var webConsoleURL: URL { Paths.baseURL }

    static func openWebConsole() {
        NSWorkspace.shared.open(webConsoleURL)
    }
}

// MARK: - 侧边栏

/// 照着网页版侧边栏做的：品牌头 + 轮廓图标 + 橙色半透明选中块。
/// 系统 List 的选中态是蓝色实心，改不动，所以这里自己画。
struct SidebarView: View {
    @Binding var selection: Pane?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            brand

            VStack(spacing: 2) {
                ForEach(Pane.primary) { pane in
                    SidebarRow(pane: pane, isSelected: selection == pane) {
                        selection = pane
                    }
                }
            }
            .padding(.horizontal, 10)

            Text("管理")
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.tertiary)
                .padding(.leading, 24)
                .padding(.top, 28)
                .padding(.bottom, 8)

            VStack(spacing: 2) {
                ForEach(Pane.managed) { pane in
                    SidebarRow(pane: pane, isSelected: selection == pane) {
                        selection = pane
                    }
                }
            }
            .padding(.horizontal, 10)

            Spacer(minLength: 0)

            accountBar
        }
        .padding(.top, 16)
        .background(.ultraThinMaterial)
    }

    /// 侧边栏底部账户条，照网页版 who-avatar / who-copy：头像 + 用户名 + 设置。
    @AppStorage("sparkflow-theme") private var theme = ""
    @Environment(\.colorScheme) private var colorScheme

    private var accountBar: some View {
        let username = LocalData.panelSettings().username
        return VStack(spacing: 0) {
            Divider().padding(.horizontal, 12)

            HStack(spacing: 10) {
                Circle()
                    .fill(Theme.flame.opacity(0.14))
                    .frame(width: 32, height: 32)
                    .overlay(
                        Text(String(username.prefix(1)))
                            .font(.system(size: 14, weight: .semibold, design: .rounded))
                            .foregroundStyle(Theme.flame)
                    )

                VStack(alignment: .leading, spacing: 1) {
                    Text(username.isEmpty ? "本机" : username)
                        .font(.system(size: 12.5, weight: .semibold))
                    Text("本机 · 免登录")
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                }

                Spacer(minLength: 8)

                // 深浅色切换，和网页版 data-theme-toggle 一致：
                // 浅色显示月亮（点切深色），深色显示太阳（点切浅色）
                Button {
                    theme = (colorScheme == .dark) ? "light" : "dark"
                } label: {
                    Image(systemName: colorScheme == .dark ? "sun.max" : "moon")
                        .font(.system(size: 13))
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .help(colorScheme == .dark ? "切换到浅色模式" : "切换到深色模式")
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 12)
        }
    }

    private var brand: some View {
        HStack(spacing: 10) {
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .fill(LinearGradient(
                    colors: [Theme.ember, Theme.flame],
                    startPoint: .topLeading,
                    endPoint: .bottomTrailing
                ))
                .frame(width: 34, height: 34)
                .overlay(
                    Image(systemName: "flame.fill")
                        .font(.system(size: 17, weight: .medium))
                        .foregroundStyle(.white)
                )
                .shadow(color: Theme.flame.opacity(0.3), radius: 5, y: 2)

            VStack(alignment: .leading, spacing: 0) {
                Text("续火花")
                    .font(.system(size: 17, weight: .bold))
                Text("SparkFlow")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 18)
        .padding(.bottom, 20)
    }
}

struct SidebarRow: View {
    let pane: Pane
    let isSelected: Bool
    let action: () -> Void

    @State private var hovered = false
    @Environment(\.colorScheme) private var colorScheme

    var body: some View {
        Button(action: action) {
            HStack(spacing: 12) {
                Image(systemName: pane.icon)
                    .font(.system(size: 15, weight: .regular))
                    .frame(width: 22, alignment: .center)
                    .foregroundStyle(isSelected ? Theme.flame : Color.secondary)

                Text(pane.title)
                    .font(.system(size: 14.5, weight: isSelected ? .semibold : .regular))
                    .foregroundStyle(isSelected ? Theme.flame : Color.primary)

                Spacer(minLength: 0)
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 7)
            .background(
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(fillColor)
            )
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovered = $0 }
    }

    private var fillColor: Color {
        if isSelected {
            return Theme.flame.opacity(colorScheme == .dark ? 0.20 : 0.14)
        }
        return hovered ? Color.primary.opacity(0.06) : .clear
    }
}

// MARK: - 页面标题

/// 去掉 navigationTitle 后，Form 类页面顶上补一个大标题，和今日/账号页保持一致。
struct PageTitle: View {
    let text: String

    var body: some View {
        Text(text)
            .font(.system(size: 22, weight: .bold))
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 20)
            .padding(.top, 14)
            .padding(.bottom, 6)
            .background(Color(nsColor: .windowBackgroundColor))
    }
}

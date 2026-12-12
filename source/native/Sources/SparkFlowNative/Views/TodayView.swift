import SwiftUI

// MARK: - 今日

struct TodayView: View {
    @EnvironmentObject private var state: AppState

    var body: some View {
        ScrollView {
            TodayContent()
                .padding(.horizontal, 34)
                .padding(.top, 24)
                .padding(.bottom, 36)
        }
        .background(Color(nsColor: .windowBackgroundColor))
    }
}

/// 内容单独抽出来，离屏渲染（--snapshot）时不受 ScrollView 限制。
struct TodayContent: View {
    @EnvironmentObject private var state: AppState

    @State private var pendingAction: TodayAction?
    @State private var actionNote: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 22) {
            header
            bannerView
            primaryCard
            if state.overview.summary.attention > 0 { attentionNote }
            autoReplySection
            accountsSection
        }
        .alert(pendingAction?.title ?? "", isPresented: Binding(
            get: { pendingAction != nil },
            set: { if !$0 { pendingAction = nil } }
        )) {
            Button("取消", role: .cancel) { pendingAction = nil }
            Button(pendingAction?.acceptLabel ?? "确认") {
                if let action = pendingAction { run(action) }
                pendingAction = nil
            }
        } message: {
            Text(message(for: pendingAction))
        }
    }

    // MARK: 标题

    private var header: some View {
        HStack(alignment: .top, spacing: 16) {
            VStack(alignment: .leading, spacing: 5) {
                Text("今天")
                    .font(.system(size: 27, weight: .bold))
                Text(subtitle)
                    .font(.system(size: 12.5))
                    .foregroundStyle(.secondary)
                if let actionNote {
                    Text(actionNote)
                        .font(.system(size: 11.5))
                        .foregroundStyle(Theme.flame)
                }
            }
            Spacer(minLength: 12)
            actionButtons
        }
        .padding(.bottom, 2)
    }

    private var actionButtons: some View {
        HStack(spacing: 8) {
            Button {
                pendingAction = .retryFailed
            } label: {
                HStack(spacing: 5) {
                    Image(systemName: "arrow.counterclockwise").font(.system(size: 10.5))
                    Text("补发异常").font(.system(size: 12))
                    Text("\(state.overview.summary.attention)")
                        .font(.system(size: 10.5, weight: .semibold))
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(Capsule().fill(Color.primary.opacity(0.08)))
                }
                .padding(.horizontal, 11)
                .padding(.vertical, 5)
            }
            .buttonStyle(.bordered)
            .controlSize(.regular)
            .disabled(state.overview.task.running || state.overview.summary.attention == 0)

            Button {
                pendingAction = .resendAll
            } label: {
                HStack(spacing: 5) {
                    Image(systemName: "paperplane.fill").font(.system(size: 10.5))
                    Text("全部重发").font(.system(size: 12))
                }
                .padding(.horizontal, 11)
                .padding(.vertical, 5)
            }
            .buttonStyle(.borderedProminent)
            .tint(Theme.flame)
            .controlSize(.regular)
            .disabled(state.overview.task.running || state.overview.summary.total == 0)
        }
    }

    private func message(for action: TodayAction?) -> String {
        guard let action else { return "" }
        switch action {
        case .retryFailed:
            return "将补发 \(state.overview.summary.attention) 个没发出去的目标（失败或受账号异常影响）。确认继续吗？"
        case .resendAll:
            return "这会向 \(state.overview.summary.total) 个好友目标再次发送消息（包括今天已经成功的），完成后还会接着跑一次群聊保活。确认继续吗？"
        }
    }

    private var taskBanner: String {
        if state.overview.task.running {
            return "发送任务运行中，已运行约 \(state.overview.task.ageSeconds) 秒"
        }
        if state.overview.task.stale {
            return "检测到过期任务锁，下次启动任务时会自动清理"
        }
        return "当前没有发送任务运行"
    }

    private var bannerView: some View {
        HStack(spacing: 9) {
            if state.overview.task.running {
                ProgressView().controlSize(.small)
            } else {
                Image(systemName: state.overview.task.stale
                      ? "exclamationmark.triangle.fill" : "info.circle.fill")
                    .font(.system(size: 12))
                    .foregroundStyle(state.overview.task.stale ? Theme.warn : Color.secondary)
            }
            Text(taskBanner)
                .font(.system(size: 12, weight: .medium))
                .lineLimit(1)
            Spacer()
        }
        .padding(.horizontal, 14)
        .frame(height: 36)
        .background(
            RoundedRectangle(cornerRadius: 11)
                .fill((state.overview.task.running ? Theme.flame : Color.primary).opacity(0.06))
        )
    }

    // MARK: 动作

    enum TodayAction {
        case retryFailed, resendAll

        var title: String {
            switch self {
            case .retryFailed: return "补发异常目标"
            case .resendAll: return "全部重发"
            }
        }

        var acceptLabel: String {
            switch self {
            case .retryFailed: return "开始补发"
            case .resendAll: return "确认全部重发"
            }
        }

        var path: String {
            switch self {
            case .retryFailed: return "/ops/run-failed"
            case .resendAll: return "/ops/run-now"
            }
        }
    }

    private func run(_ action: TodayAction) {
        let attention = state.overview.summary.attention
        let total = state.overview.summary.total
        actionNote = "正在启动…"
        Trace.log("today: run \(action.path)")
        Task {
            do {
                _ = try await WebClient.shared.post(action.path)
                await MainActor.run {
                    actionNote = action == .retryFailed
                        ? "已启动补发 \(attention) 个目标"
                        : "已启动全部重发，向 \(total) 个好友目标发送"
                    // 网页版提交后是 redirect("/progress")，原生版对应跳到执行进度页
                    NotificationCenter.default.post(
                        name: .sparkflowSelectPane, object: Pane.progress.rawValue)
                }
                try? await Task.sleep(for: .seconds(1))
                await state.refresh()
            } catch {
                Trace.log("today: run \(action.path) FAILED \(error.localizedDescription)")
                await MainActor.run { actionNote = "启动失败：\(error.localizedDescription)" }
            }
        }
    }

    private var subtitle: String {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "zh_CN")
        formatter.dateFormat = "M月d日 EEEE"
        let date = formatter.string(from: Date())
        return "\(date) · \(state.updatedText)"
    }

    private var statusPill: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(pillColor)
                .frame(width: 6.5, height: 6.5)
            Text(state.statusText)
                .font(.system(size: 11.5, weight: .medium))
                .foregroundStyle(.secondary)
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 6)
        .background(Capsule().fill(Color.primary.opacity(0.05)))
        .overlay(Capsule().strokeBorder(Color.primary.opacity(0.05), lineWidth: 1))
    }

    private var pillColor: Color {
        if !state.serverUp { return Theme.bad }
        return state.overview.task.running ? Theme.warn : Theme.ok
    }

    // MARK: 主卡片

    private var primaryCard: some View {
        HStack(alignment: .top, spacing: 0) {
            sparkBlock
            verticalRule
            groupBlock
                .frame(width: 208, alignment: .leading)
        }
        .padding(.horizontal, 26)
        .padding(.vertical, 24)
        .background(cardShape)
    }

    private var verticalRule: some View {
        Rectangle()
            .fill(Color.primary.opacity(0.07))
            .frame(width: 1)
            .frame(maxHeight: .infinity)
            .padding(.horizontal, 26)
    }

    private var sparkBlock: some View {
        VStack(alignment: .leading, spacing: 15) {
            sectionLabel("今天已续上", icon: "flame.fill", tint: Theme.flame)

            HStack(alignment: .firstTextBaseline, spacing: 7) {
                Text("\(state.overview.summary.sent)")
                    .font(.system(size: 50, weight: .medium, design: .rounded))
                    .contentTransition(.numericText())
                Text("/ \(state.overview.summary.total)")
                    .font(.system(size: 24, weight: .medium, design: .rounded))
                    .foregroundStyle(.tertiary)
                Text("个火花")
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundStyle(.secondary)
                    .padding(.leading, 1)
            }

            progressBar

            Spacer(minLength: 10)

            HStack(spacing: 18) {
                legend("成功", state.overview.summary.confirmed, Theme.flame)
                legend("待发送", state.overview.summary.pending, Color.secondary.opacity(0.3))
                Spacer(minLength: 12)
                Text(state.overview.schedule.nextTriggerDisplay.isEmpty
                     ? "—"
                     : "下一轮 \(state.overview.schedule.nextTriggerDisplay)")
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var progressBar: some View {
        GeometryReader { proxy in
            let ratio = state.overview.summary.total > 0
                ? min(1, Double(state.overview.summary.sent) / Double(state.overview.summary.total))
                : 0
            ZStack(alignment: .leading) {
                Capsule()
                    .fill(Color.primary.opacity(0.07))
                Capsule()
                    .fill(Theme.sparkGradient)
                    .frame(width: proxy.size.width * ratio)
                    .animation(.smooth(duration: 0.5), value: ratio)
            }
        }
        .frame(height: 6)
    }

    private func legend(_ text: String, _ value: Int, _ color: Color) -> some View {
        HStack(spacing: 5) {
            Circle().fill(color).frame(width: 6, height: 6)
            Text(text).font(.system(size: 11.5)).foregroundStyle(.secondary)
            Text("\(value)")
                .font(.system(size: 11.5, weight: .semibold))
                .monospacedDigit()
                .foregroundStyle(.secondary)
        }
    }

    private var groupBlock: some View {
        let summary = state.groupPing
        return VStack(alignment: .leading, spacing: 16) {
            sectionLabel("群聊保活", icon: "bubble.left.and.bubble.right.fill", tint: .secondary)

            if summary.isActive {
                HStack(alignment: .firstTextBaseline, spacing: 7) {
                    Text("\(summary.todaySent)")
                        .font(.system(size: 38, weight: .medium, design: .rounded))
                        .contentTransition(.numericText())
                    Text("/ \(summary.total)")
                        .font(.system(size: 19, weight: .medium, design: .rounded))
                        .foregroundStyle(.tertiary)
                    Text("个群")
                        .font(.system(size: 12.5, weight: .medium))
                        .foregroundStyle(.secondary)
                }

                VStack(alignment: .leading, spacing: 5) {
                    groupLine("待保活", summary.pending, .secondary)
                    if summary.due > 0 {
                        groupLine("已到期", summary.due, Theme.warn)
                    }
                }

                Text(footer)
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                Text("—")
                    .font(.system(size: 40, weight: .semibold, design: .rounded))
                    .foregroundStyle(.tertiary)
                Text("未启用")
                    .font(.system(size: 12))
                    .foregroundStyle(.secondary)
                Text("去「续火花」页开启后，这里会显示今天保活了几个群。")
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func groupLine(_ text: String, _ value: Int, _ color: Color) -> some View {
        HStack(spacing: 5) {
            Circle().fill(color.opacity(0.55)).frame(width: 6, height: 6)
            Text(text).font(.system(size: 11.5)).foregroundStyle(.secondary)
            Text("\(value)")
                .font(.system(size: 11.5, weight: .semibold))
                .monospacedDigit()
                .foregroundStyle(.secondary)
        }
    }

    private var footer: String {
        let base = "每 \(state.groupPing.intervalDays) 天一轮"
        guard !state.groupPing.lastSentDisplay.isEmpty else { return base }
        return base + "\n最近 \(state.groupPing.lastSentDisplay)"
    }

    private func sectionLabel(_ text: String, icon: String, tint: Color) -> some View {
        HStack(spacing: 6) {
            Image(systemName: icon)
                .font(.system(size: 11.5, weight: .semibold))
                .foregroundStyle(tint)
            Text(text)
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(.secondary)
        }
    }

    private var cardShape: some View {
        RoundedRectangle(cornerRadius: 18, style: .continuous)
            .fill(Color(nsColor: .controlBackgroundColor))
            .overlay(
                RoundedRectangle(cornerRadius: 18, style: .continuous)
                    .strokeBorder(Color.primary.opacity(0.05), lineWidth: 1)
            )
    }

    // MARK: 账号

    // MARK: 智能回复概览

    private var autoReplySection: some View {
        let ar = state.overview.autoReply
        return VStack(alignment: .leading, spacing: 10) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 3) {
                    Text("智能回复")
                        .font(.system(size: 15, weight: .semibold))
                    Text("今天自动监听到的会话与 AI 判定结果，点任一行可去设置页调整话术。")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 12)
                Button {
                    NotificationCenter.default.post(name: .sparkflowSelectPane, object: Pane.progress.rawValue)
                } label: {
                    Label("执行进度", systemImage: "waveform.path.ecg")
                        .font(.system(size: 11.5))
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }
            .padding(.leading, 4)

            VStack(alignment: .leading, spacing: 14) {
                HStack(spacing: 8) {
                    HStack(spacing: 5) {
                        Circle()
                            .fill(ar.listening ? Theme.ok : Color.secondary.opacity(0.4))
                            .frame(width: 6, height: 6)
                        Text(ar.listening ? "监听中" : "未监听")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(ar.listening ? Theme.ok : .secondary)
                    }
                    .padding(.horizontal, 8)
                    .padding(.vertical, 3)
                    .background(Capsule().fill((ar.listening ? Theme.ok : Color.secondary).opacity(0.10)))

                    Text(ar.headline)
                        .font(.system(size: 11.5))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)

                    Spacer(minLength: 8)

                    if !ar.account.isEmpty {
                        Text("账号 \(ar.account)")
                            .font(.system(size: 11))
                            .foregroundStyle(.tertiary)
                    }
                }

                HStack(spacing: 0) {
                    arMetric("今日已回复", "\(ar.sent)",
                             ar.evaluated > 0 ? "占评估数的 \(ar.replyRate)%" : "今天还没有评估记录")
                    Rectangle().fill(Color.primary.opacity(0.09)).frame(width: 1, height: 42)
                    arMetric("今日已评估", "\(ar.evaluated)", "涉及 \(ar.conversations) 个会话")
                    Rectangle().fill(Color.primary.opacity(0.09)).frame(width: 1, height: 42)
                    arMetric("队列待处理", "\(ar.queueCount)",
                             ar.queueCount > 0 ? "正在按发起时间排队" : "当前没有积压")
                    Rectangle().fill(Color.primary.opacity(0.09)).frame(width: 1, height: 42)
                    arMetric("未读会话", "\(ar.unreadTotal)", "共扫描到 \(ar.conversationCount) 个会话")
                }

                Divider()

                VStack(alignment: .leading, spacing: 6) {
                    Text("最近动态")
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(.secondary)

                    if ar.recent.isEmpty {
                        Text("今天还没有自动回复记录，监听器一有发现就会显示在这里。")
                            .font(.system(size: 11.5))
                            .foregroundStyle(.tertiary)
                    } else {
                        ForEach(ar.recent) { row in
                            HStack(spacing: 8) {
                                Text(String(row.name.prefix(1)))
                                    .font(.system(size: 10.5, weight: .semibold))
                                    .frame(width: 18, height: 18)
                                    .background(Circle().fill(Color.primary.opacity(0.07)))
                                Text(row.name)
                                    .font(.system(size: 11.5))
                                    .lineLimit(1)
                                Text(row.text)
                                    .font(.system(size: 11.5))
                                    .foregroundStyle(.secondary)
                                    .lineLimit(1)
                                Spacer(minLength: 8)
                                Text(row.display)
                                    .font(.system(size: 10.5))
                                    .foregroundStyle(.tertiary)
                            }
                        }
                    }
                }
            }
            .padding(18)
            .background(cardShape)
        }
    }

    private func arMetric(_ label: String, _ value: String, _ help: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(label)
                .font(.system(size: 10.5))
                .foregroundStyle(.tertiary)
            Text(value)
                .font(.system(size: 20, weight: .semibold, design: .rounded))
                .monospacedDigit()
            Text(help)
                .font(.system(size: 10))
                .foregroundStyle(.tertiary)
                .lineLimit(1)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 4)
    }

    private var accountsSection: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("账号")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(.secondary)
                .padding(.leading, 4)

            VStack(spacing: 0) {
                let rows = state.overview.friendAccounts
                if rows.isEmpty {
                    Text("还没有启用的账号")
                        .font(.system(size: 13))
                        .foregroundStyle(.tertiary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 18)
                        .padding(.vertical, 16)
                } else {
                    ForEach(Array(rows.enumerated()), id: \.element.id) { index, account in
                        AccountRowView(account: account)
                        if index < rows.count - 1 {
                            Divider().padding(.leading, 60)
                        }
                    }
                }
            }
            .background(cardShape)
        }
    }

    // MARK: 提示

    private var attentionNote: some View {
        HStack(spacing: 9) {
            Image(systemName: "exclamationmark.triangle.fill")
                .font(.system(size: 12))
                .foregroundStyle(Theme.warn)
            Text("\(state.overview.summary.attention) 个目标没发出去")
                .font(.system(size: 12.5, weight: .medium))
            Text("发送失败或受账号异常影响，去网页版看明细")
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
            Spacer()
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 11)
        .background(
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .fill(Theme.warn.opacity(0.08))
        )
        .overlay(
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .strokeBorder(Theme.warn.opacity(0.18), lineWidth: 1)
        )
    }
}

// MARK: - 账号行

struct AccountRowView: View {
    let account: OverviewSnapshot.AccountRow

    var body: some View {
        HStack(spacing: 13) {
            Text(String(account.displayName.prefix(1)))
                .font(.system(size: 13.5, weight: .semibold, design: .rounded))
                .foregroundStyle(Theme.flame)
                .frame(width: 30, height: 30)
                .background(
                    RoundedRectangle(cornerRadius: 8, style: .continuous)
                        .fill(Theme.flame.opacity(0.12))
                )

            VStack(alignment: .leading, spacing: 1.5) {
                Text(account.displayName)
                    .font(.system(size: 13.5, weight: .medium))
                    .lineLimit(1)
                Text("\(account.confirmed)/\(account.total) 已成功")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.tertiary)
            }

            Spacer(minLength: 16)

            miniProgress

            HStack(spacing: 5) {
                Circle()
                    .fill(levelColor)
                    .frame(width: 6, height: 6)
                Text(levelText)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
            .frame(width: 58, alignment: .trailing)
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 12)
    }

    private var miniProgress: some View {
        let ratio = account.total > 0 ? Double(account.confirmed) / Double(account.total) : 0
        return ZStack(alignment: .leading) {
            Capsule().fill(Color.primary.opacity(0.07))
            Capsule().fill(Theme.sparkGradient).frame(width: max(0, 104 * ratio))
        }
        .frame(width: 104, height: 4)
    }

    private var levelColor: Color {
        switch account.state {
        case "healthy": return Theme.ok
        case "attention", "paused": return Theme.bad
        case "pending": return Theme.warn
        default: return Color.secondary.opacity(0.4)
        }
    }

    private var levelText: String {
        switch account.state {
        case "healthy": return "正常"
        case "attention": return "异常"
        case "paused": return "已暂停"
        case "pending": return "待发送"
        case "warning": return "注意"
        default: return account.state.isEmpty ? "—" : account.state
        }
    }
}

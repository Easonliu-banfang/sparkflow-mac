import SwiftUI
import Combine

// MARK: - 进度数据

struct InProgressItem: Identifiable, Equatable {
    var id: String { name + startedDisplay }
    let name: String
    let startedDisplay: String
    let label: String
    let status: String
    let attempts: Int
}

struct StepItem: Identifiable, Equatable {
    let id: Int
    let key: String
    let label: String
    let hint: String
    let state: String   // active / done / pending / failed
}

struct RunTargetRow: Identifiable, Equatable {
    var id: String { name }
    let name: String
    let label: String
    let tone: String
    let reason: String
    let content: String
    let durationSeconds: Int
    let finishedDisplay: String
}

struct RunRecord: Identifiable, Equatable {
    let id: String
    let channelLabel: String
    let finishedDisplay: String
    let durationSeconds: Int
    let statusLabel: String
    let tone: String
    let okCount: Int
    let failedCount: Int
    let totalCount: Int
    let targets: [RunTargetRow]
}

struct ProgressSnapshot: Equatable {
    var running = false
    var channelLabel = ""
    var account = ""
    var target = ""
    var stage = ""
    var note = ""
    var ageSeconds = 0
    var stepCurrent = 0
    var stepTotal = 0
    var steps: [StepItem] = []
    var inProgress: [InProgressItem] = []
    var history: [RunRecord] = []
}

enum ProgressLoader {
    static func load() async -> ProgressSnapshot {
        guard let url = URL(string: "/api/task-progress", relativeTo: Paths.baseURL)?.absoluteURL,
              let data = try? await URLSession.shared.data(from: url).0,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return ProgressSnapshot()
        }

        var out = ProgressSnapshot()
        out.running = (root["running"] as? Bool) ?? false
        out.channelLabel = LocalData.str(root["channelLabel"])
        out.account = LocalData.str(root["account"])
        out.target = LocalData.str(root["target"])
        out.stage = LocalData.str(root["stage"])
        out.note = LocalData.str(root["note"])
        out.ageSeconds = (root["ageSeconds"] as? Int) ?? 0
        out.stepCurrent = (root["stepCurrent"] as? Int) ?? 0
        out.stepTotal = (root["stepTotal"] as? Int) ?? 0

        out.steps = (root["steps"] as? [[String: Any]] ?? []).enumerated().map { index, row in
            StepItem(
                id: index,
                key: LocalData.str(row["key"]),
                label: LocalData.str(row["label"]),
                hint: LocalData.str(row["hint"]),
                state: LocalData.str(row["state"], fallback: "pending")
            )
        }

        out.inProgress = (root["inProgress"] as? [[String: Any]] ?? []).map { row in
            InProgressItem(
                name: LocalData.str(row["name"], fallback: "未命名会话"),
                startedDisplay: LocalData.str(row["startedDisplay"]),
                label: LocalData.str(row["label"], fallback: "排队中"),
                status: LocalData.str(row["status"]),
                attempts: (row["attempts"] as? Int) ?? 0
            )
        }

        out.history = (root["history"] as? [[String: Any]] ?? []).map { row in
            let counts = row["counts"] as? [String: Any] ?? [:]
            let targets = (row["rows"] as? [[String: Any]] ?? []).map { item in
                RunTargetRow(
                    name: LocalData.str(item["name"], fallback: "未命名目标"),
                    label: LocalData.str(item["label"]),
                    tone: LocalData.str(item["tone"]),
                    reason: LocalData.str(item["reason"]),
                    content: LocalData.str(item["content"]),
                    durationSeconds: (item["durationSeconds"] as? Int) ?? 0,
                    finishedDisplay: LocalData.str(item["finishedDisplay"])
                )
            }
            return RunRecord(
                id: LocalData.str(row["runId"], fallback: UUID().uuidString),
                channelLabel: LocalData.str(row["channelLabel"]),
                finishedDisplay: LocalData.str(row["finishedDisplay"], fallback: "—"),
                durationSeconds: (row["durationSeconds"] as? Int) ?? 0,
                statusLabel: LocalData.str(row["statusLabel"], fallback: "完成"),
                tone: LocalData.str(row["tone"]),
                okCount: (counts["ok"] as? Int) ?? 0,
                failedCount: (counts["failed"] as? Int) ?? 0,
                totalCount: (counts["total"] as? Int) ?? 0,
                targets: targets
            )
        }
        return out
    }
}

// MARK: - 页面

struct ProgressView: View {
    @State private var snapshot = ProgressCache.shared.snapshot
    @State private var expanded: Set<String> = []

    // 用 @State 持有：写成 let 的话，页面每次重建都会新建一个 publisher，
    // 计时被重置，刷新周期会漂移。
    @State private var timer = Timer.publish(every: 5, on: .main, in: .common).autoconnect()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 22) {
                header
                if snapshot.running { liveCard }
                inProgressSection
                historySection
            }
            .padding(.horizontal, 30)
            .padding(.top, 22)
            .padding(.bottom, 30)
        }
        .background(Color(nsColor: .windowBackgroundColor))
        .task { await reload() }
        .onReceive(timer) { _ in Task { await reload() } }
    }

    private var header: some View {
        HStack(alignment: .firstTextBaseline) {
            Text("执行进度")
                .font(.system(size: 26, weight: .bold))
            Spacer()
            Button {
                NotificationCenter.default.post(
                    name: .sparkflowSelectPane, object: Pane.autoReply.rawValue)
            } label: {
                Label("监听设置", systemImage: "sparkles")
                    .font(.system(size: 11.5))
            }
            .buttonStyle(.bordered)
            .controlSize(.small)

            Text(snapshot.running ? "运行中" : "空闲")
                .font(.system(size: 11.5, weight: .medium))
                .foregroundStyle(.secondary)
                .padding(.horizontal, 10)
                .padding(.vertical, 5)
                .background(Capsule().fill(Color.primary.opacity(0.05)))
        }
    }

    private var liveCard: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 8) {
                Image(systemName: "bolt.fill")
                    .foregroundStyle(Theme.flame)
                Text(snapshot.channelLabel.isEmpty ? "发送任务" : snapshot.channelLabel)
                    .font(.system(size: 13, weight: .semibold))
                if !snapshot.account.isEmpty {
                    Text("· \(snapshot.account)")
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if !snapshot.target.isEmpty {
                    Text(snapshot.target)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }

            if !snapshot.steps.isEmpty {
                stepBar
                VStack(alignment: .leading, spacing: 7) {
                    ForEach(snapshot.steps) { step in
                        HStack(spacing: 8) {
                            Image(systemName: stepIcon(step.state))
                                .font(.system(size: 10))
                                .foregroundStyle(stepColor(step.state))
                                .frame(width: 12)
                            Text(step.label)
                                .font(.system(size: 12))
                                .foregroundStyle(step.state == "pending" ? .tertiary : .primary)
                            if !step.hint.isEmpty && step.state == "active" {
                                Text(step.hint)
                                    .font(.system(size: 11))
                                    .foregroundStyle(.secondary)
                            }
                        }
                    }
                }
            }

            if !snapshot.note.isEmpty {
                Text(snapshot.note)
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
        }
        .padding(20)
        .background(card)
    }

    private var stepBar: some View {
        let total = max(1, snapshot.stepTotal)
        let ratio = min(1, Double(snapshot.stepCurrent) / Double(total))
        return VStack(alignment: .leading, spacing: 6) {
            GeometryReader { proxy in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.primary.opacity(0.07))
                    Capsule().fill(Theme.sparkGradient)
                        .frame(width: proxy.size.width * ratio)
                        .animation(.smooth(duration: 0.35), value: ratio)
                }
            }
            .frame(height: 5)
            Text("\(snapshot.stepCurrent)/\(total) 步 · 已 \(max(1, snapshot.ageSeconds / 60)) 分钟")
                .font(.system(size: 10.5))
                .foregroundStyle(.tertiary)
        }
    }

    private func stepIcon(_ state: String) -> String {
        switch state {
        case "done": return "checkmark.circle.fill"
        case "active": return "circle.dotted"
        case "failed": return "xmark.circle.fill"
        default: return "circle"
        }
    }

    private func stepColor(_ state: String) -> Color {
        switch state {
        case "done": return Theme.ok
        case "active": return Theme.flame
        case "failed": return Theme.bad
        default: return Color.secondary.opacity(0.35)
        }
    }

    private var inProgressSection: some View {
        VStack(alignment: .leading, spacing: 10) {
            VStack(alignment: .leading, spacing: 3) {
                Text("进行中")
                    .font(.system(size: 15, weight: .semibold))
                Text("系统一检测到的新消息，按发起时间从早到晚排队回复。")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
            }
            .padding(.leading, 4)

            VStack(spacing: 0) {
                HStack(spacing: 12) {
                    Text("目标会话").frame(width: 200, alignment: .leading)
                    Text("发起时间").frame(width: 110, alignment: .leading)
                    Text("状态")
                    Spacer()
                }
                .font(.system(size: 11, weight: .medium))
                .foregroundStyle(.tertiary)
                .padding(.horizontal, 16)
                .padding(.top, 12)
                .padding(.bottom, 8)

                Divider().padding(.horizontal, 16)

                if snapshot.inProgress.isEmpty {
                    Text("当前没有进行中的回复任务。")
                        .font(.system(size: 12))
                        .foregroundStyle(.tertiary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 16)
                        .padding(.vertical, 14)
                } else {
                    ForEach(snapshot.inProgress) { item in
                        HStack(spacing: 12) {
                            Text(item.name)
                                .font(.system(size: 12))
                                .lineLimit(1)
                                .frame(width: 200, alignment: .leading)
                            Text(item.startedDisplay)
                                .font(.system(size: 11.5).monospacedDigit())
                                .foregroundStyle(.secondary)
                                .frame(width: 110, alignment: .leading)
                            Text(statusText(item))
                                .font(.system(size: 11))
                                .foregroundStyle(Theme.warn)
                            Spacer()
                        }
                        .padding(.horizontal, 16)
                        .padding(.vertical, 9)
                    }
                }
            }
            .background(card)
        }
    }

    private func statusText(_ item: InProgressItem) -> String {
        if item.status == "retrying" && item.attempts > 0 {
            return "\(item.label)（第 \(item.attempts) 次）"
        }
        return item.label
    }

    private var historySection: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("运行历史")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(.secondary)
                .padding(.leading, 4)

            if snapshot.history.isEmpty {
                Text("还没有运行记录")
                    .font(.system(size: 12.5))
                    .foregroundStyle(.tertiary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(20)
                    .background(card)
            } else {
                VStack(spacing: 0) {
                    ForEach(Array(snapshot.history.enumerated()), id: \.element.id) { index, run in
                        runRow(run)
                        if index < snapshot.history.count - 1 {
                            Divider().padding(.leading, 16)
                        }
                    }
                }
                .background(card)
            }
        }
    }

    @ViewBuilder
    private func runRow(_ run: RunRecord) -> some View {
        let isOpen = expanded.contains(run.id)

        VStack(spacing: 0) {
            Button {
                if run.targets.isEmpty {
                    return
                }
                if isOpen { expanded.remove(run.id) } else { expanded.insert(run.id) }
            } label: {
                HStack(spacing: 12) {
                    Image(systemName: isOpen ? "chevron.down" : "chevron.right")
                        .font(.system(size: 9, weight: .semibold))
                        .foregroundStyle(Color.secondary)
                        .frame(width: 10)
                        .opacity(run.targets.isEmpty ? 0 : 1)

                    Text(run.finishedDisplay)
                        .font(.system(size: 12).monospacedDigit())
                        .frame(width: 96, alignment: .leading)

                    Text(run.channelLabel)
                        .font(.system(size: 12))
                        .foregroundStyle(.secondary)
                        .frame(width: 74, alignment: .leading)

                    HStack(spacing: 10) {
                        if run.okCount > 0 { pill("成功 \(run.okCount)", Theme.ok) }
                        if run.failedCount > 0 { pill("失败 \(run.failedCount)", Theme.bad) }
                        if run.okCount == 0 && run.failedCount == 0 {
                            Text(run.statusLabel)
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                        }
                    }

                    Spacer()

                    Text(durationText(run.durationSeconds))
                        .font(.system(size: 11.5).monospacedDigit())
                        .foregroundStyle(.tertiary)
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 11)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if isOpen {
                VStack(spacing: 0) {
                    ForEach(run.targets) { row in
                        HStack(spacing: 10) {
                            Circle()
                                .fill(toneColor(row.tone))
                                .frame(width: 5, height: 5)
                            Text(row.name)
                                .font(.system(size: 12))
                                .lineLimit(1)
                                .frame(width: 150, alignment: .leading)
                            Text(row.label)
                                .font(.system(size: 11.5))
                                .foregroundStyle(toneColor(row.tone))
                                .frame(width: 40, alignment: .leading)
                            Text(row.content.isEmpty ? row.reason : row.content)
                                .font(.system(size: 11.5))
                                .foregroundStyle(.secondary)
                                .lineLimit(1)
                            Spacer()

                            // 群保活是并发发送，每个目标的 durationSeconds 都等于
                            // run 总时长；真正「各自不同」的是完成时刻，这里显示它。
                            Text(row.finishedDisplay.isEmpty
                                 ? durationText(row.durationSeconds)
                                 : row.finishedDisplay)
                                .font(.system(size: 11).monospacedDigit())
                                .foregroundStyle(.tertiary)
                        }
                        .padding(.leading, 38)
                        .padding(.trailing, 16)
                        .padding(.vertical, 7)
                    }
                }
                .padding(.bottom, 8)
                .background(Color.primary.opacity(0.02))
            }
        }
    }

    private func pill(_ text: String, _ color: Color) -> some View {
        Text(text)
            .font(.system(size: 10.5, weight: .medium))
            .foregroundStyle(color)
            .padding(.horizontal, 7)
            .padding(.vertical, 2.5)
            .background(Capsule().fill(color.opacity(0.12)))
    }

    private func toneColor(_ tone: String) -> Color {
        switch tone {
        case "ok": return Theme.ok
        case "bad": return Theme.bad
        case "weak": return Theme.warn
        default: return Color.secondary.opacity(0.4)
        }
    }

    private func durationText(_ seconds: Int) -> String {
        seconds >= 60 ? "\(seconds / 60) 分 \(String(format: "%02d", seconds % 60)) 秒" : "\(seconds) 秒"
    }

    private var card: some View {
        RoundedRectangle(cornerRadius: 16, style: .continuous)
            .fill(Color(nsColor: .controlBackgroundColor))
            .overlay(
                RoundedRectangle(cornerRadius: 16, style: .continuous)
                    .strokeBorder(Color.primary.opacity(0.05), lineWidth: 1)
            )
    }

    private func reload() async {
        let fresh = await ProgressLoader.load()
        // 数据一样就不赋值，避免每 5 秒把整张表重新布局一次
        if fresh != snapshot {
            snapshot = fresh
            ProgressCache.shared.snapshot = fresh
        }
    }
}

import SwiftUI
import Combine

// MARK: - 账号

struct AccountsView: View {
    @State private var accounts: [LocalData.Account] = LocalData.accounts()
    @State private var busy: [String: String] = [:]      // id -> 正在做什么
    @State private var message: String?
    @State private var editing: LocalData.Account?
    @State private var renaming: LocalData.Account?
    @State private var showLogin = false
    @State private var merging: LocalData.Account?
    @State private var confirmDelete: LocalData.Account?

    // 用 @State 持有：写成 let 的话，页面每次重建都会新建一个 publisher，
    // 计时被重置，刷新周期会漂移。
    @State private var timer = Timer.publish(every: 6, on: .main, in: .common).autoconnect()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                header
                if let message {
                    banner(message)
                }
                if accounts.isEmpty {
                    emptyState
                } else {
                    ForEach(accounts) { account in
                        AccountCard(
                            account: account,
                            busy: busy[account.id] ?? "",
                            onToggle: { toggle(account) },
                            onPatrol: { patrol(account) },
                            onRefresh: { refreshFriends(account) },
                            onEdit: { editing = account },
                            onDelete: { confirmDelete = account },
                            onRefreshAll: { refreshAllFriends(account) },
                            onRelogin: { relogin(account) },
                            onRename: { renaming = account },
                            onMerge: { merging = account }
                        )
                    }
                }
            }
            .padding(.horizontal, 30)
            .padding(.top, 22)
            .padding(.bottom, 32)
        }
        .background(Color(nsColor: .windowBackgroundColor))
        .task { reload() }
        .onReceive(timer) { _ in reload() }
        .sheet(item: $editing) { account in
            TargetsSheet(account: account) { newTargets in
                saveTargets(account, newTargets)
            }
        }
        .sheet(item: $merging) { source in
            MergeSheet(source: source,
                       others: accounts.filter { $0.id != source.id }) { target in
                merge(source, into: target)
            }
        }
        .sheet(isPresented: $showLogin) {
            LoginWorkspaceView()
                .frame(width: 940, height: 660)
        }
        .sheet(item: $renaming) { account in
            RenameSheet(account: account) { newName in
                rename(account, to: newName)
            }
        }
        .alert("删除账号", isPresented: Binding(
            get: { confirmDelete != nil },
            set: { if !$0 { confirmDelete = nil } }
        )) {
            Button("取消", role: .cancel) { confirmDelete = nil }
            Button("删除", role: .destructive) {
                if let target = confirmDelete { delete(target) }
                confirmDelete = nil
            }
        } message: {
            Text("将删除「\(confirmDelete?.name ?? "")」及其全部发送记录，不可恢复。")
        }
    }

    private var header: some View {
        HStack(alignment: .firstTextBaseline) {
            Text("账号与登录")
                .font(.system(size: 26, weight: .bold))
            Spacer()
            Button {
                Trace.log("accounts: open login sheet")
                PendingLogin.shared.accountID = nil
                showLogin = true
            } label: {
                Label("扫码登录新账号", systemImage: "qrcode")
                    .font(.system(size: 11.5))
            }
            .buttonStyle(.bordered)
            .controlSize(.small)

            Button {
                reload()
            } label: {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.borderless)
            .foregroundStyle(.secondary)
        }
    }

    private func banner(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 12))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 9).fill(Color.primary.opacity(0.04)))
    }

    private var emptyState: some View {
        VStack(spacing: 10) {
            Image(systemName: "person.crop.circle.badge.plus")
                .font(.system(size: 28))
                .foregroundStyle(.tertiary)
            Text("还没有账号")
                .font(.system(size: 13, weight: .medium))
            Text("去「登录工作区」扫码添加")
                .font(.system(size: 12))
                .foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
        .padding(.vertical, 40)
        .background(
            RoundedRectangle(cornerRadius: 16)
                .fill(Color(nsColor: .controlBackgroundColor))
                .overlay(RoundedRectangle(cornerRadius: 16)
                    .strokeBorder(Color.primary.opacity(0.05), lineWidth: 1))
        )
    }

    // MARK: 操作

    private func reload() {
        let fresh = LocalData.accounts()
        if fresh != accounts { accounts = fresh }
    }

    private func toggle(_ account: LocalData.Account) {
        // 乐观更新：先本地翻转，开关立刻有反馈；后端失败再由下一次 reload 刷回
        if let index = accounts.firstIndex(where: { $0.id == account.id }) {
            accounts[index].enabled.toggle()
        }
        run(account, "切换") { try await WebClient.shared.post("/accounts/\(account.id)/toggle-enabled") }
    }

    private func patrol(_ account: LocalData.Account) {
        run(account, "立即巡查",
            statusPath: "/accounts/\(account.id)/patrol/status") {
            try await WebClient.shared.post("/accounts/\(account.id)/patrol")
        }
    }

    private func refreshFriends(_ account: LocalData.Account) {
        run(account, "刷新好友",
            statusPath: "/accounts/\(account.id)/friends/refresh/status") {
            try await WebClient.shared.post("/accounts/\(account.id)/friends/refresh/async")
        }
    }

    private func delete(_ account: LocalData.Account) {
        run(account, "删除") { try await WebClient.shared.post("/accounts/\(account.id)/delete") }
    }

    private func refreshAllFriends(_ account: LocalData.Account) {
        run(account, "刷新全部好友",
            statusPath: "/accounts/\(account.id)/friends/refresh/status") {
            try await WebClient.shared.post("/accounts/\(account.id)/friends/refresh/async")
        }
    }

    private func relogin(_ account: LocalData.Account) {
        Trace.log("accounts: relogin \(account.name)")
        PendingLogin.shared.accountID = account.id
        showLogin = true
    }

    private func merge(_ source: LocalData.Account, into target: LocalData.Account) {
        Trace.log("accounts: merge \(source.name) into \(target.name)")
        run(source, "合并") {
            try await WebClient.shared.post("/accounts/\(source.id)/merge-into",
                                            ["target_account_ref": target.accountRef])
        }
    }

    private func rename(_ account: LocalData.Account, to name: String) {
        let trimmed = name.trimmingCharacters(in: .whitespaces)
        guard !trimmed.isEmpty, trimmed != account.name else { return }
        run(account, "改显示名") {
            // targets_absent=1：声明「这次不改目标」，否则后端会把目标清空
            try await WebClient.shared.post("/accounts/\(account.id)/update", [
                "username": trimmed,
                "targets_absent": "1",
                "enabled": account.enabled ? "on" : "",
            ])
        }
    }

    private func saveTargets(_ account: LocalData.Account, _ targets: [String]) {
        // 目标好友的字段名是 `targets`（多值）。targets_absent=1 是「这次不改目标」，
        // 传错会把好友列表整个清空。
        // enabled 必须显式带：这个接口总是会重写 enabled，缺省就变「停用」
        var fields: [(String, String)] = [
            ("username", account.name),
            ("enabled", account.enabled ? "on" : ""),
        ]
        for target in targets { fields.append(("targets", target)) }
        run(account, "保存目标") { try await WebClient.shared.post("/accounts/\(account.id)/update", fields) }
    }

    /// 点完只是「已派发」，真正跑在后台：轮询 status 把进度写在按钮行上，
    /// 否则用户会以为没反应。网页版也是这么做的。
    private func watch(_ account: LocalData.Account, _ label: String, _ path: String) async {
        for _ in 0..<24 {
            try? await Task.sleep(for: .seconds(1.5))
            guard let data = try? await WebClient.shared.getData(path),
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                return
            }
            let state = (obj["state"] as? String) ?? ""
            if state == "done" || state == "idle" { return }
            if state == "running" {
                var text = label + "中"
                if let collected = obj["collected"] as? Int {
                    text += " · 已 \(collected) 个"
                } else if let stage = obj["stage"] as? String, !stage.isEmpty, stage != "done" {
                    text += " · \(stage)"
                }
                await MainActor.run { busy[account.id] = text }
            }
        }
    }

    /// 统一处理“忙碌态 + 提示 + 刷新”，避免每个按钮各写一遍。
    private func run(_ account: LocalData.Account, _ label: String,
                     statusPath: String? = nil,
                     _ action: @escaping () async throws -> Void) {
        Trace.log("accounts: \(label) account=\(account.name)")
        busy[account.id] = label
        Task {
            do {
                try await action()
                if let statusPath {
                    await watch(account, label, statusPath)
                }
                await MainActor.run {
                    message = "\(account.name)：\(label)已完成"
                    busy[account.id] = nil
                    reload()
                }
            } catch {
                Trace.log("accounts: \(label) FAILED \(error.localizedDescription)")
                await MainActor.run {
                    message = "\(account.name)：\(label)失败（\(error.localizedDescription)）"
                    busy[account.id] = nil
                }
            }
        }
    }
}

// MARK: - 账号卡片

struct AccountCard: View {
    @Environment(\.colorScheme) private var colorScheme

    var shadowOpacity: Double { colorScheme == .dark ? 0.28 : 0.05 }

    let account: LocalData.Account
    let busy: String
    let onToggle: () -> Void
    let onPatrol: () -> Void
    let onRefresh: () -> Void
    let onEdit: () -> Void
    let onDelete: () -> Void
    var onRefreshAll: () -> Void = {}
    var onRelogin: () -> Void = {}
    var onRename: () -> Void = {}
    var onMerge: () -> Void = {}

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 13) {
                Text(String(account.name.prefix(1)))
                    .font(.system(size: 15, weight: .semibold, design: .rounded))
                    .foregroundStyle(Theme.flame)
                    .frame(width: 36, height: 36)
                    .background(RoundedRectangle(cornerRadius: 10).fill(Theme.flame.opacity(0.12)))

                VStack(alignment: .leading, spacing: 3) {
                    Text(account.name)
                        .font(.system(size: 14, weight: .semibold))
                    HStack(spacing: 6) {
                        pill(account.loginLabel, level: account.loginLevel)
                            .help(account.loginHint)
                        pill(account.identityLabel, level: account.identityLevel)
                        if let patrol = account.patrolLabel {
                            pill(patrol, level: .warn)
                                .help(account.patrolCheckedAt.isEmpty
                                      ? "最近一次巡查"
                                      : "最近一次巡查：\(account.patrolCheckedAt)")
                        }
                        pill(account.enabled ? "已启用" : "已停用",
                             level: account.enabled ? .ok : .warn)
                        Text("\(account.cookieCount) cookie · \(account.targets.count) 个目标")
                            .font(.system(size: 11))
                            .foregroundStyle(.tertiary)
                    }
                }

                Spacer()

                Toggle("", isOn: Binding(
                    get: { account.enabled },
                    set: { _ in onToggle() }
                ))
                .labelsHidden()
                .toggleStyle(.switch)
                .controlSize(.small)
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 14)

            if !account.targets.isEmpty {
                Divider().padding(.leading, 18)
                targetRow
            }

            Divider().padding(.leading, 18)

            HStack(spacing: 8) {
                actionButton("立即巡查", "stethoscope", onPatrol)
                actionButton("刷新好友", "arrow.triangle.2.circlepath", onRefresh)
                actionButton("刷新全部好友", "arrow.clockwise", onRefreshAll)
                actionButton("编辑目标", "slider.horizontal.3", onEdit)

                Menu {
                    Button("重新登录") { onRelogin() }
                    Button("编辑显示名") { onRename() }
                    Button("合并到该账号") { onMerge() }
                } label: {
                    Image(systemName: "ellipsis")
                        .font(.system(size: 11.5))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 4)
                        .background(Capsule().fill(Color.primary.opacity(0.09)))
                }
                .menuStyle(.borderlessButton)
                .menuIndicator(.hidden)
                .fixedSize()

                Spacer()

                // busy 固定宽度：点按钮后这里从空变文字，若宽度随之变化，
                // 整张卡会跳。用固定 frame + 透明度，出现/消失都不动布局。
                HStack(spacing: 5) {
                    ProgressView()
                        .controlSize(.mini)
                        .opacity(busy.isEmpty ? 0 : 1)
                    Text(busy)
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
                .frame(width: 168, alignment: .leading)

                Button(action: onDelete) {
                    Image(systemName: "trash")
                        .font(.system(size: 11.5))
                        .foregroundStyle(Theme.bad.opacity(0.8))
                }
                .buttonStyle(.borderless)
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 10)
        }
        .background(
            RoundedRectangle(cornerRadius: 16)
                .fill(Color(nsColor: .controlBackgroundColor))
                .overlay(RoundedRectangle(cornerRadius: 16)
                    .strokeBorder(Color.primary.opacity(0.08), lineWidth: 1))
        )
        .shadow(color: .black.opacity(shadowOpacity), radius: 9, y: 2)
        .opacity(account.enabled ? 1 : 0.55)
    }

    private func pill(_ text: String, level: LocalData.Account.LoginLevel) -> some View {
        let tint: Color = {
            switch level {
            case .ok: return Theme.ok
            case .warn: return Theme.warn
            case .bad: return Theme.bad
            case .idle: return Color.secondary
            }
        }()
        return Text(text)
            .font(.system(size: 10.5, weight: .medium))
            .foregroundStyle(tint)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(Capsule().fill(tint.opacity(0.12)))
    }

    private var targetRow: some View {
        HStack(alignment: .top, spacing: 8) {
            Text("目标")
                .font(.system(size: 11.5))
                .foregroundStyle(.tertiary)
                .padding(.top, 3)
                .frame(width: 30, alignment: .leading)
            FlowLayout(spacing: 6) {
                ForEach(account.targets, id: \.self) { target in
                    Text(target)
                        .font(.system(size: 11.5))
                        .padding(.horizontal, 8)
                        .padding(.vertical, 3)
                        .background(Capsule().fill(Color.primary.opacity(0.09)))
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 10)
    }

    private func actionButton(_ title: String, _ icon: String, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 4) {
                Image(systemName: icon).font(.system(size: 10.5))
                Text(title).font(.system(size: 11.5))
            }
            .padding(.horizontal, 9)
            .padding(.vertical, 4)
            .background(Capsule().fill(Color.primary.opacity(0.09)))
        }
        .buttonStyle(.plain)
    }
}

// MARK: - 编辑目标

struct TargetsSheet: View {
    let account: LocalData.Account
    let onSave: ([String]) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var text = ""
    @State private var newTarget = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("编辑目标 · \(account.name)")
                .font(.system(size: 15, weight: .semibold))
            Text("每行一个好友名，和抖音里显示的完全一致。")
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)

            TextEditor(text: $text)
                .font(.system(size: 12.5, design: .monospaced))
                .scrollContentBackground(.hidden)
                .frame(height: 200)
                .padding(8)
                .background(RoundedRectangle(cornerRadius: 9).fill(Color.primary.opacity(0.035)))
                .overlay(RoundedRectangle(cornerRadius: 9)
                    .strokeBorder(Color.primary.opacity(0.07), lineWidth: 1))

            HStack {
                Text("\(currentTargets.count) 个目标")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.secondary)
                Spacer()
                Button("取消") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("保存") {
                    onSave(currentTargets)
                    dismiss()
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 460)
        .onAppear {
            text = account.targets.joined(separator: "\n")
        }
    }

    private var currentTargets: [String] {
        text.split(separator: "\n")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
    }
}

// MARK: - 自动换行布局

/// 目标标签一行放不下自动折行，比 HStack 更耐长名字。
struct FlowLayout: Layout {
    var spacing: CGFloat = 6

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let width = proposal.width ?? 300
        var x: CGFloat = 0, y: CGFloat = 0, lineHeight: CGFloat = 0
        for view in subviews {
            let size = view.sizeThatFits(.unspecified)
            if x + size.width > width, x > 0 {
                x = 0
                y += lineHeight + spacing
                lineHeight = 0
            }
            x += size.width + spacing
            lineHeight = max(lineHeight, size.height)
        }
        return CGSize(width: width, height: y + lineHeight)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize,
                       subviews: Subviews, cache: inout ()) {
        var x = bounds.minX, y = bounds.minY, lineHeight: CGFloat = 0
        for view in subviews {
            let size = view.sizeThatFits(.unspecified)
            if x + size.width > bounds.maxX, x > bounds.minX {
                x = bounds.minX
                y += lineHeight + spacing
                lineHeight = 0
            }
            view.place(at: CGPoint(x: x, y: y), proposal: ProposedViewSize(size))
            x += size.width + spacing
            lineHeight = max(lineHeight, size.height)
        }
    }
}

// MARK: - 改显示名

struct RenameSheet: View {
    let account: LocalData.Account
    let onSave: (String) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var name = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("编辑显示名")
                .font(.system(size: 15, weight: .semibold))
            Text("只影响界面显示，不参与任何登录校验。")
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
            TextField("显示名", text: $name)
                .textFieldStyle(.roundedBorder)
            HStack {
                Spacer()
                Button("取消") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("保存") {
                    onSave(name)
                    dismiss()
                }
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 360)
        .onAppear { name = account.name }
    }
}

// MARK: - 跨页状态

/// 「重新登录」要从账号页带着账号跳到登录工作区，用一个小单例传递。
@MainActor
final class PendingLogin {
    static let shared = PendingLogin()
    var accountID: String?
    private init() {}
}


// MARK: - 合并账号

struct MergeSheet: View {
    let source: LocalData.Account
    let others: [LocalData.Account]
    let onMerge: (LocalData.Account) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var picked: String = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("合并到该账号")
                .font(.system(size: 15, weight: .semibold))
            Text("把「\(source.name)」的目标和发送记录并到另一个账号，然后删除这条重复记录。")
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            if others.isEmpty {
                Text("没有可合并的目标账号")
                    .font(.system(size: 12))
                    .foregroundStyle(.tertiary)
            } else {
                Picker("保留哪个账号", selection: $picked) {
                    Text("选择").tag("")
                    ForEach(others) { account in
                        Text(account.name).tag(account.id)
                    }
                }
            }

            HStack {
                Spacer()
                Button("取消") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("合并") {
                    if let target = others.first(where: { $0.id == picked }) {
                        onMerge(target)
                    }
                    dismiss()
                }
                .buttonStyle(.borderedProminent)
                .disabled(picked.isEmpty)
                .keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 420)
    }
}

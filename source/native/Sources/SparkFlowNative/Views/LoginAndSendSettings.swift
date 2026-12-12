import SwiftUI
import Combine
import AppKit

// MARK: - 登录工作区

struct LoginWorkspaceView: View {
    @State private var status: [String: Any] = [:]
    @State private var workspace: [String: Any] = [:]
    @State private var qrImage: NSImage?
    @State private var busy = ""
    @State private var note: String?
    @State private var accounts: [LocalData.Account] = []
    @State private var pickedAccount = ""

    // 手动 Cookie 登录
    @State private var cookieText = ""
    @State private var displayName = ""
    @State private var overwrite = false
    @State private var overwriteAccount = ""

    // 用 @State 持有：写成 let 的话，页面每次重建都会新建一个 publisher，
    // 计时被重置，刷新周期会漂移。
    @State private var timer = Timer.publish(every: 3, on: .main, in: .common).autoconnect()

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                header
                HStack(alignment: .top, spacing: 18) {
                    qrPanel
                    VStack(spacing: 14) {
                        statusCard
                        actionsCard
                        saveCard
                    }
                    .frame(width: 320)
                }
                cookieLoginCard
            }
            .padding(.horizontal, 26)
            .padding(.top, 20)
            .padding(.bottom, 28)
        }
        .background(Color(nsColor: .windowBackgroundColor))
        .task {
            accounts = LocalData.accounts()
            if let pending = PendingLogin.shared.accountID {
                pickedAccount = pending
                overwriteAccount = pending
                overwrite = true
                PendingLogin.shared.accountID = nil
            }
            await poll()
        }
        .onReceive(timer) { _ in Task { await poll() } }
    }

    private var header: some View {
        HStack(alignment: .firstTextBaseline) {
            Text("登录工作区")
                .font(.system(size: 26, weight: .bold))
            Spacer()
            statusPill
        }
    }

    private var statusPill: some View {
        HStack(spacing: 6) {
            Circle().fill(stateColor).frame(width: 6.5, height: 6.5)
            Text(stateText).font(.system(size: 11.5, weight: .medium)).foregroundStyle(.secondary)
        }
        .padding(.horizontal, 11)
        .padding(.vertical, 6)
        .background(Capsule().fill(Color.primary.opacity(0.05)))
    }

    private var qrPanel: some View {
        VStack(spacing: 12) {
            ZStack {
                RoundedRectangle(cornerRadius: 14)
                    .fill(qrImage == nil ? Color.primary.opacity(0.045) : Color.white)
                    .frame(width: 268, height: 268)
                if let qrImage {
                    Image(nsImage: qrImage)
                        .resizable()
                        .interpolation(.high)
                        .frame(width: 244, height: 244)
                } else {
                    VStack(spacing: 8) {
                        Image(systemName: "qrcode")
                            .font(.system(size: 34))
                            .foregroundStyle(.quaternary)
                        Text(busy.isEmpty ? "还没有二维码，点「打开独立浏览器」" : busy)
                            .font(.system(size: 12))
                            .foregroundStyle(.secondary)
                            .multilineTextAlignment(.center)
                    }
                    .padding(.horizontal, 20)
                }
            }
            .overlay(RoundedRectangle(cornerRadius: 14).strokeBorder(Color.primary.opacity(0.08)))

            HStack(spacing: 8) {
                Button("刷新二维码") { refreshQR() }
                    .controlSize(.small)
                Text("用抖音 App 扫码，扫完点「验证并保存」")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            }
        }
        .padding(18)
        .background(card)
    }

    private var statusCard: some View {
        VStack(alignment: .leading, spacing: 9) {
            HStack {
                Text("工作区")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(.secondary)
                Spacer()
                Button("重新检查") { Task { await poll() } }
                    .controlSize(.mini)
                    .buttonStyle(.borderless)
            }

            row("当前地址", LocalData.str(status["current_url"], fallback: "—"), copyable: true)
            row("登录状态", stateText)
            row("账号", LocalData.str(status["username"], fallback: "—"))

            let queue = workspacePosition
            if !queue.isEmpty {
                Text(queue)
                    .font(.system(size: 11))
                    .foregroundStyle(Theme.warn)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(card)
    }

    private var actionsCard: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("操作")
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(.secondary)

            Button { act("/login-desktop/open", "打开浏览器") } label: {
                Label("打开独立浏览器", systemImage: "safari").frame(maxWidth: .infinity)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.small)

            HStack(spacing: 8) {
                Button { act("/login-desktop/focus", "带到前台") } label: {
                    Text("把窗口带到前台").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .controlSize(.small)

                Button { act("/login-desktop/focus", "显示登录浏览器") } label: {
                    Text("显示登录浏览器").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }

            HStack(spacing: 8) {
                Button { act("/login-desktop/close", "结束登录") } label: {
                    Text("结束登录并关闭浏览器").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .controlSize(.small)

                Button { act("/login-desktop/release", "关闭登录界面") } label: {
                    Text("关闭登录界面").frame(maxWidth: .infinity)
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
            }

            Button { act("/login-desktop/reset", "强制重置") } label: {
                Label("强制重置", systemImage: "arrow.counterclockwise.circle")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .foregroundStyle(Theme.bad)
            .help("清空登录工作区的浏览器状态，下次重新开始")
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(card)
    }

    private var saveCard: some View {
        VStack(alignment: .leading, spacing: 9) {
            Text("保存登录态")
                .font(.system(size: 12, weight: .semibold))
                .foregroundStyle(.secondary)

            Picker("", selection: $pickedAccount) {
                Text("新建账号").tag("")
                ForEach(accounts) { account in
                    Text(account.name).tag(account.id)
                }
            }
            .labelsHidden()

            Button { saveLogin() } label: {
                Text("验证并保存").frame(maxWidth: .infinity)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.small)
            .disabled(busy == "保存中")

            if let note {
                Text(note)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(14)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(card)
    }

    private var cookieLoginCard: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("用 Cookie 登录")
                .font(.system(size: 13, weight: .semibold))
            Text("不想扫码时，粘贴已登录浏览器导出的 Cookie。支持扩展导出的 JSON 数组、name=value; … 请求头原串或单个 Cookie 值。保存前会在真实浏览器里验证，通过后才写入账号。")
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)

            LabeledContent("显示名（可选）") {
                TextField("不填则用抖音昵称", text: $displayName)
                    .multilineTextAlignment(.trailing)
            }

            VStack(alignment: .leading, spacing: 4) {
                Text("Cookie 内容")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                TextEditor(text: $cookieText)
                    .font(.system(size: 11.5, design: .monospaced))
                    .scrollContentBackground(.hidden)
                    .padding(6)
                    .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.05)))
                    .frame(height: 110)
            }

            Toggle("覆盖指定账号的登录态（不勾选则自动匹配或新建）", isOn: $overwrite)

            if overwrite {
                Picker("要覆盖的账号", selection: $overwriteAccount) {
                    ForEach(accounts) { account in
                        Text(account.name).tag(account.id)
                    }
                }
            }

            HStack {
                Spacer()
                Button("验证并保存") { saveCookies() }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .disabled(cookieText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .padding(16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(card)
    }

    private func row(_ label: String, _ value: String, copyable: Bool = false) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Text(label)
                .font(.system(size: 11.5))
                .foregroundStyle(.tertiary)
                .frame(width: 52, alignment: .leading)
            Text(value.isEmpty ? "—" : value)
                .font(.system(size: 11.5))
                .foregroundStyle(.secondary)
                .lineLimit(1)
                .truncationMode(.middle)
            if copyable && !value.isEmpty && value != "—" {
                Button {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(value, forType: .string)
                    note = "地址已复制"
                } label: {
                    Image(systemName: "doc.on.doc").font(.system(size: 9))
                }
                .buttonStyle(.plain)
                .foregroundStyle(.tertiary)
            }
            Spacer(minLength: 0)
        }
    }

    private var card: some View {
        RoundedRectangle(cornerRadius: 16)
            .fill(Color(nsColor: .controlBackgroundColor))
            .overlay(RoundedRectangle(cornerRadius: 16)
                .strokeBorder(Color.primary.opacity(0.06), lineWidth: 1))
    }

    // MARK: 状态

    private var stateText: String {
        if LocalData.str(status["login_state"]) == "logged_in" { return "已登录" }
        if status["running"] as? Bool == true { return "等待扫码" }
        return "未启动"
    }

    private var stateColor: Color {
        if LocalData.str(status["login_state"]) == "logged_in" { return Theme.ok }
        if status["running"] as? Bool == true { return Theme.warn }
        return Color.secondary.opacity(0.4)
    }

    private var workspacePosition: String {
        let state = LocalData.str(workspace["state"])
        if state == "queued" {
            let position = (workspace["position"] as? Int) ?? 0
            let remain = (workspace["remaining_seconds"] as? Int) ?? 0
            return "排队中 · 第 \(position) 位，约 \(remain) 秒后轮到"
        }
        if state == "active", let user = workspace["active_username"] as? String, !user.isEmpty {
            return "工作区占用中 · \(user)"
        }
        return ""
    }

    // MARK: 动作

    private func poll() async {
        status = (try? await WebClient.loginAPI("/status")) ?? [:]
        if let data = try? await WebClient.shared.getData("/login-desktop/workspace-status"),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let ws = obj["workspace"] as? [String: Any] {
            workspace = ws
        }
        if qrImage == nil, status["running"] as? Bool == true {
            await loadQR()
        }
    }

    private func act(_ path: String, _ label: String) {
        Trace.log("login: \(label)")
        Task {
            _ = try? await WebClient.shared.post(path)
            if label.contains("结束") || label.contains("关闭") || label.contains("重置") {
                await MainActor.run { qrImage = nil }
            }
            try? await Task.sleep(for: .seconds(1))
            await poll()
        }
    }

    private func refreshQR() {
        Trace.log("login: refresh qr")
        Task {
            _ = try? await WebClient.shared.post("/login-desktop/qr/refresh")
            try? await Task.sleep(for: .seconds(1))
            await loadQR()
        }
    }

    private func loadQR() async {
        guard let data = try? await WebClient.shared.getData("/login-desktop/qr"),
              let image = NSImage(data: data) else { return }
        await MainActor.run { qrImage = image }
    }

    private func saveLogin() {
        Trace.log("login: save to account")
        guard let account = accounts.first(where: { $0.id == pickedAccount }) else {
            note = "先选择一个账号，或直接点「用 Cookie 登录」新建"
            return
        }
        busy = "保存中"
        note = nil
        Task {
            do {
                try await WebClient.shared.post("/login-desktop/save", [
                    "display_name": account.name,
                    "relogin_unique_id": account.id,
                ])
                await MainActor.run {
                    note = "已保存到 \(account.name)"
                    busy = ""
                    accounts = LocalData.accounts()
                }
            } catch {
                await MainActor.run {
                    note = "保存失败：\(error.localizedDescription)"
                    busy = ""
                }
            }
        }
    }

    private func saveCookies() {
        Trace.log("login: save cookies")
        note = nil
        var fields: [String: String] = ["cookie_input": cookieText]
        if !displayName.trimmingCharacters(in: .whitespaces).isEmpty {
            fields["display_name"] = displayName
        }
        if overwrite, !overwriteAccount.isEmpty {
            fields["relogin_unique_id"] = overwriteAccount
        }
        Task {
            do {
                let data = try await WebClient.shared.post("/accounts/cookies", fields)
                var message = "Cookie 已验证并保存"
                if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                   let text = obj["message"] as? String {
                    message = text
                }
                await MainActor.run {
                    note = message
                    cookieText = ""
                    displayName = ""
                    accounts = LocalData.accounts()
                }
            } catch {
                await MainActor.run { note = "Cookie 保存失败：\(error.localizedDescription)" }
            }
        }
    }
}
// MARK: - 续火花设置

struct SendSettingsView: View {
    @State private var send = LocalData.SendSettings()
    @State private var group = LocalData.GroupPingSettings()
    @State private var pickers: [LocalData.FriendPicker] = LocalData.friendPickers()

    @State private var variantsText = ""
    @State private var groupVariantsText = ""
    @State private var dailySchedule = ""
    @State private var search = ""
    @State private var saved: String?
    @State private var preview: String?
    @State private var busy = ""
    @State private var saveTask: Task<Void, Never>?
    @State private var ready = false

    var body: some View {
        Form {
            Section {
                friendArea
            } header: {
                Text("目标好友")
            } footer: {
                Text("勾选后自动保存，只有勾选的好友会收到续火花。")
                    .font(.system(size: 11))
            }

            Section("发送内容") {
                VStack(alignment: .leading, spacing: 5) {
                    Text("每行一条，每次随机选一条")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    TextEditor(text: $variantsText)
                        .font(.system(size: 12))
                        .scrollContentBackground(.hidden)
                        .padding(6)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.055)))
                        .frame(height: 86)
                }
            }

            Section("发送节奏") {
                HStack {
                    Text("消息最短间隔（秒）")
                    Spacer()
                    TextField("", value: $send.intervalMin, format: .number)
                        .frame(width: 60)
                        .multilineTextAlignment(.trailing)
                }
                HStack {
                    Text("消息最长间隔（秒）")
                    Spacer()
                    TextField("", value: $send.intervalMax, format: .number)
                        .frame(width: 60)
                        .multilineTextAlignment(.trailing)
                }
                Picker("发送顺序", selection: $send.shuffleTargets) {
                    Text("随机打乱").tag(true)
                    Text("按列表顺序").tag(false)
                }
            }

            Section {
                TextField("自动发送窗口（触发间隔固定 20 分钟）",
                          text: $dailySchedule)
                HStack {
                    Text("格式：10:00-18:00/20m，或 10:00 表示每天一次")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button("预览效果") { previewSchedule() }
                        .controlSize(.small)
                }
            } header: {
                Text("调度")
            }

            Section("群聊保活") {
                Toggle("启用状态", isOn: $group.enabled)
                Stepper("发送周期（天）：\(group.intervalDays)",
                        value: $group.intervalDays, in: 1...29)
                HStack {
                    Text("发送时段（整点）")
                    Spacer()
                    Picker("", selection: $group.startHour) {
                        ForEach(0..<24, id: \.self) { Text("\($0):00").tag($0) }
                    }
                    .labelsHidden().frame(width: 84)
                    Text("–")
                    Picker("", selection: $group.endHour) {
                        ForEach(0..<24, id: \.self) { Text("\($0):00").tag($0) }
                    }
                    .labelsHidden().frame(width: 84)
                }
                VStack(alignment: .leading, spacing: 5) {
                    Text("发送内容（每行一条，每次随机选一条）")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    TextEditor(text: $groupVariantsText)
                        .font(.system(size: 12))
                        .scrollContentBackground(.hidden)
                        .padding(6)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.055)))
                        .frame(height: 62)
                }
                groupPicker

                HStack(spacing: 8) {
                    Button("测试发送") { testSend("/ops/group-ping/test", "群保活") }
                        .controlSize(.small)
                    Button("重新扫描群聊") { rescanGroups() }
                        .controlSize(.small)
                    if !busy.isEmpty {
                        Text(busy).font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                    Spacer()
                }
            }

            Section {
                HStack(spacing: 8) {
                    Button("测试发送") { testSend("/ops/friends/test", "好友") }
                        .controlSize(.small)
                    Button("刷新好友列表") { refreshFriends() }
                        .controlSize(.small)
                    if !busy.isEmpty {
                        Text(busy).font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                    Spacer()
                    if let saved {
                        Text(saved).font(.system(size: 11.5)).foregroundStyle(.tertiary)
                    }
                }
            }
        }
        .formStyle(.grouped)
        .safeAreaInset(edge: .top, spacing: 0) { PageTitle(text: "续火花") }
        .task {
            load()
            ready = true
        }
        .onChange(of: send) { _ in if ready { scheduleSave() } }
        .onChange(of: group) { _ in if ready { scheduleSave() } }
        .onChange(of: variantsText) { _ in if ready { scheduleSave() } }
        .onChange(of: groupVariantsText) { _ in if ready { scheduleSave() } }
        .onChange(of: dailySchedule) { _ in if ready { scheduleSave() } }
        .alert("发送计划预览", isPresented: Binding(
            get: { preview != nil },
            set: { if !$0 { preview = nil } }
        )) {
            Button("好") { preview = nil }
        } message: {
            Text(preview ?? "")
        }
    }

    // MARK: 好友选择

    private var friendArea: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
                TextField("搜索好友昵称", text: $search)
                    .textFieldStyle(.plain)
                    .font(.system(size: 12))
                if !search.isEmpty {
                    Button {
                        search = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .font(.system(size: 11))
                            .foregroundStyle(.tertiary)
                    }
                    .buttonStyle(.plain)
                }
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 5)
            .background(Capsule().fill(Color.primary.opacity(0.06)))

            if pickers.isEmpty {
                Text("还没有扫到好友，点下面的「刷新好友列表」")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.tertiary)
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 16) {
                        ForEach(pickers) { picker in
                            VStack(alignment: .leading, spacing: 10) {
                                HStack {
                                    Text(picker.accountName)
                                        .font(.system(size: 12, weight: .semibold))
                                        .foregroundStyle(.secondary)
                                    Spacer()
                                    Text("已选 \(picker.selected.count) / \(picker.friends.count)")
                                        .font(.system(size: 10.5))
                                        .foregroundStyle(.tertiary)
                                }

                                // 行式选人，和「会话单独配置」同款：头像 + 名字 + 右侧勾选
                                VStack(spacing: 1) {
                                    ForEach(filtered(picker), id: \.self) { name in
                                        let on = picker.selected.contains(name)
                                        Button {
                                            toggle(picker, name)
                                        } label: {
                                            HStack(spacing: 10) {
                                                AvatarView(name: name, size: 30, highlight: on)
                                                Text(name)
                                                    .font(.system(size: 12.5))
                                                    .foregroundStyle(on ? Theme.flame : Color.primary)
                                                    .lineLimit(1)
                                                Spacer(minLength: 8)
                                                Image(systemName: on ? "checkmark.circle.fill" : "circle")
                                                    .font(.system(size: 16))
                                                    .foregroundStyle(on ? Theme.flame : Color.secondary.opacity(0.4))
                                            }
                                            .padding(.horizontal, 6)
                                            .padding(.vertical, 5)
                                            .contentShape(Rectangle())
                                        }
                                        .buttonStyle(.plain)
                                    }
                                }
                            }
                        }
                    }
                }
                .frame(height: 220)
            }
        }
    }

    private func filtered(_ picker: LocalData.FriendPicker) -> [String] {
        guard !search.isEmpty else { return picker.friends }
        return picker.friends.filter { $0.localizedCaseInsensitiveContains(search) }
    }

    private func toggle(_ picker: LocalData.FriendPicker, _ name: String) {
        guard let index = pickers.firstIndex(where: { $0.accountID == picker.accountID }) else { return }
        if pickers[index].selected.contains(name) {
            pickers[index].selected.remove(name)
        } else {
            pickers[index].selected.insert(name)
        }
        let updated = pickers[index]
        Trace.log("sendSettings: toggle \(name) on=\(updated.selected.contains(name))")

        // 目标字段是 `targets`（多值），不是 targets_absent
        var fields: [(String, String)] = [
            ("username", updated.accountName),
            ("enabled", updated.enabled ? "on" : ""),
        ]
        for target in updated.selected.sorted() {
            fields.append(("targets", target))
        }
        Task {
            _ = try? await WebClient.shared.post("/accounts/\(updated.accountID)/update", fields)
        }
    }

    private var groupPicker: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("保活哪些群（不勾选＝全部扫描到的群）")
                .font(.system(size: 11))
                .foregroundStyle(.secondary)

            let names = group.scannedGroups.isEmpty ? group.groups : group.scannedGroups
            if names.isEmpty {
                Text("还没有扫到群聊，点下面的「重新扫描群聊」")
                    .font(.system(size: 11.5))
                    .foregroundStyle(.tertiary)
            } else {
                // 和目标好友一致：头像 + 名字 + 右侧勾选
                ScrollView {
                    VStack(spacing: 1) {
                        ForEach(names, id: \.self) { name in
                            let picked = group.groups.contains(name)
                            Button {
                                if picked {
                                    group.groups.removeAll { $0 == name }
                                } else {
                                    group.groups.append(name)
                                }
                            } label: {
                                HStack(spacing: 10) {
                                    AvatarView(name: name, size: 30, highlight: picked)
                                    Text(name)
                                        .font(.system(size: 12.5))
                                        .foregroundStyle(picked ? Theme.flame : Color.primary)
                                        .lineLimit(1)
                                    Spacer(minLength: 8)
                                    Image(systemName: picked ? "checkmark.circle.fill" : "circle")
                                        .font(.system(size: 16))
                                        .foregroundStyle(picked ? Theme.flame : Color.secondary.opacity(0.4))
                                }
                                .padding(.horizontal, 6)
                                .padding(.vertical, 5)
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }
                .frame(height: 160)
            }
        }
    }

    // MARK: 动作

    private func load() {
        send = LocalData.sendSettings()
        group = LocalData.groupPingSettings()
        pickers = LocalData.friendPickers()
        variantsText = send.variants.joined(separator: "\n")
        groupVariantsText = group.variants.joined(separator: "\n")
        dailySchedule = String(format: "%02d:00-%02d:00/%dm",
                               send.startHour, send.endHour, send.scheduleIntervalMinutes)
    }

    /// 网页版续火花页是「改完自动保存」，这里用防抖复刻：
    /// 停止输入 0.9 秒后才落盘，避免每敲一个字符就发一次请求。
    private func scheduleSave() {
        saveTask?.cancel()
        saveTask = Task { @MainActor in
            try? await Task.sleep(for: .seconds(0.9))
            saved = "保存中…"
            await save()
        }
    }

    private func save() {
        Trace.log("sendSettings: save")
        Task {
            let variants = variantsText.split(separator: "\n")
                .map { $0.trimmingCharacters(in: .whitespaces) }
                .filter { !$0.isEmpty }

            _ = try? await WebClient.shared.post("/config", [
                // 网页只有一个「发送内容」框：第一行兼作 messageTemplate
                "messageTemplate": variants.first ?? "",
                "messageVariants": variants.joined(separator: "\n"),
                "shuffleTargets": send.shuffleTargets ? "on" : "",
                "taskCount": String(send.taskCount),
                "messageIntervalSecondsMin": String(send.intervalMin),
                "messageIntervalSecondsMax": String(send.intervalMax),
            ])

            _ = try? await WebClient.shared.post("/ops/schedule", ["daily_schedule": dailySchedule])

            var groupFields: [(String, String)] = [
                ("enabled", group.enabled ? "on" : ""),
                ("intervalDays", String(group.intervalDays)),
                ("window", "\(group.startHour)-\(group.endHour)"),
                ("groupMessageVariants", groupVariantsText),
            ]
            for name in group.groups { groupFields.append(("groups", name)) }
            _ = try? await WebClient.shared.post("/ops/group-ping", groupFields)

            await MainActor.run {
                let formatter = DateFormatter()
                formatter.dateFormat = "HH:mm"
                saved = "已自动保存 " + formatter.string(from: Date())
            }
        }
    }

    private func previewSchedule() {
        Task {
            let data = try? await WebClient.shared.post("/ops/schedule/preview",
                                                        ["daily_schedule": dailySchedule])
            var text = "无法解析"
            if let data,
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let message = obj["message"] as? String {
                text = message
            }
            await MainActor.run { preview = text }
        }
    }

    private func testSend(_ path: String, _ label: String) {
        busy = "测试发送中…"
        Trace.log("sendSettings: test \(label)")
        Task {
            let data = try? await WebClient.shared.post(path)
            var note = "已发送"
            if let data,
               let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let message = obj["message"] as? String {
                note = message
            }
            await MainActor.run {
                busy = ""
                saved = note
            }
        }
    }

    private func rescanGroups() {
        busy = "重新扫描群聊中…"
        Trace.log("sendSettings: rescan groups")
        Task {
            // 后端 group_ping.py --list 同步跑，可能 30~120 秒，默认 30s 超时不够
            do {
                _ = try await WebClient.shared.post("/ops/group-ping/scan", timeout: 130)
                let fresh = LocalData.groupPingSettings()
                await MainActor.run {
                    group = fresh
                    busy = ""
                    saved = "群列表已重新扫描"
                }
            } catch {
                Trace.log("sendSettings: rescan groups FAILED \(error.localizedDescription)")
                await MainActor.run {
                    busy = ""
                    saved = "扫描失败：\(error.localizedDescription)"
                }
            }
        }
    }

    private func refreshFriends() {
        busy = "刷新好友列表中…"
        Trace.log("sendSettings: refresh friends")
        Task {
            for picker in pickers {
                _ = try? await WebClient.shared.post(
                    "/accounts/\(picker.accountID)/friends/refresh/async")
            }
            // 轮询刷新状态，跑完再读结果，而不是干等 2 秒
            for _ in 0..<30 {
                try? await Task.sleep(for: .seconds(1.5))
                if let first = pickers.first,
                   let data = try? await WebClient.shared.getData(
                    "/accounts/\(first.accountID)/friends/refresh/status"),
                   let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                   (obj["state"] as? String) == "done" {
                    break
                }
            }
            let fresh = LocalData.friendPickers()
            await MainActor.run {
                pickers = fresh
                busy = ""
                saved = "好友列表已刷新"
            }
        }
    }
}

import SwiftUI
import Combine
import AppKit

// MARK: - 智能回复

struct AutoReplyView: View {
    @State private var daemonRunning = false
    @State private var daemonStatus: [String: Any] = [:]
    @State private var saved: String?
    @State private var conversations: [LocalData.ConversationConfig] = LocalData.conversationConfigs()
    @State private var conversationFilter = "all"
    @State private var editingConversation: LocalData.ConversationConfig?

    // 用 @State 持有：写成 let 的话，页面每次重建都会新建一个 publisher，
    // 计时被重置，刷新周期会漂移。
    @State private var timer = Timer.publish(every: 5, on: .main, in: .common).autoconnect()

    private var filteredConversations: [LocalData.ConversationConfig] {
        switch conversationFilter {
        case "group": return conversations.filter { $0.isGroup }
        case "friend": return conversations.filter { !$0.isGroup }
        default: return conversations
        }
    }

    private func runOnce() {
        Trace.log("autoReply: run once")
        Task {
            _ = try? await WebClient.shared.post("/ops/auto-reply/run-now")
            await MainActor.run { saved = "已触发一轮检查" }
        }
    }

    private func saveConversation(_ conv: LocalData.ConversationConfig, enabled: Bool) {
        Task {
            var fields: [String: String] = [
                "name": conv.name,
                "action": "save",
                "model": conv.model,
                "systemPrompt": conv.systemPrompt,
                "ignoreKeywords": conv.ignoreKeywords.joined(separator: "\n"),
            ]
            if enabled { fields["enabled"] = "on" }
            if conv.isGroup { fields["isGroup"] = "on" }
            if !conv.groupReplyPolicy.isEmpty { fields["groupReplyPolicy"] = conv.groupReplyPolicy }
            _ = try? await WebClient.shared.post("/ops/auto-reply/conversation", fields)
            let fresh = LocalData.conversationConfigs()
            await MainActor.run { conversations = fresh }
        }
    }

    var body: some View {
        Form {
            Section {
                HStack {
                    Circle()
                        .fill(daemonRunning ? Theme.ok : Color.secondary.opacity(0.4))
                        .frame(width: 7, height: 7)
                    Text(daemonRunning ? "监听中" : "未监听")
                        .font(.system(size: 12, weight: .medium))
                    Spacer()
                    Button("立即执行一轮") { runOnce() }
                        .controlSize(.small)
                    Button(daemonRunning ? "停止监听" : "开始监听") {
                        toggleDaemon()
                    }
                    .controlSize(.small)
                }

                if !daemonStatus.isEmpty {
                    HStack(spacing: 14) {
                        daemonMetric("今日已回复", daemonStatus["repliesToday"])
                        daemonMetric("待处理", daemonStatus["pendingCount"])
                        daemonMetric("会话", daemonStatus["conversationCount"])
                        if let scan = daemonStatus["lastScanAt"] as? String, !scan.isEmpty {
                            Text("最近扫描 \(formatShort(parseISO(scan)))")
                                .font(.system(size: 11))
                                .foregroundStyle(.tertiary)
                        }
                        Spacer()
                    }
                }
            } header: {
                Text("运行状态")
            } footer: {
                Text(statusFooter)
                    .font(.system(size: 11))
            }

            Section {
                Picker("", selection: $conversationFilter) {
                    Text("全部").tag("all")
                    Text("群聊").tag("group")
                    Text("私信").tag("friend")
                }
                .pickerStyle(.segmented)
                .labelsHidden()

                if filteredConversations.isEmpty {
                    Text("还没有扫到会话")
                        .font(.system(size: 11.5))
                        .foregroundStyle(.tertiary)
                } else {
                    ForEach(filteredConversations) { conv in
                        HStack(spacing: 10) {
                            AvatarView(name: conv.name, size: 28)
                            Text(conv.name)
                                .font(.system(size: 12.5))
                                .lineLimit(1)
                            if conv.hasOverride {
                                Text("已配置")
                                    .font(.system(size: 10))
                                    .foregroundStyle(Theme.flame)
                                    .padding(.horizontal, 5)
                                    .padding(.vertical, 1)
                                    .background(Capsule().fill(Theme.flame.opacity(0.12)))
                            }
                            Spacer(minLength: 8)
                            Toggle("", isOn: Binding(
                                get: { conv.enabled },
                                set: { on in saveConversation(conv, enabled: on) }
                            ))
                            .labelsHidden()
                            .toggleStyle(.switch)
                            .controlSize(.mini)
                            Button("编辑") { editingConversation = conv }
                                .controlSize(.small)
                        }
                    }
                }
            } header: {
                Text("会话单独配置")
            } footer: {
                Text("只对个别会话生效：可以单独开关、换模型或写专属提示词。")
                    .font(.system(size: 11))
            }

        }
        .formStyle(.grouped)
        .safeAreaInset(edge: .top, spacing: 0) { PageTitle(text: "智能回复") }
        .task { load() }
        .sheet(item: $editingConversation) { conv in
            ConversationSheet(conversation: conv, defaultModel: LocalData.autoReplySettings().model) {
                conversations = LocalData.conversationConfigs()
                saved = "已保存 \(conv.name) 的配置"
            }
        }
        .onReceive(timer) { _ in
            Task {
                daemonStatus = await daemonInfo()
                daemonRunning = (daemonStatus["alive"] as? Bool) ?? false
            }
        }
    }

    private func load() {
        conversations = LocalData.conversationConfigs()
        Task {
            daemonStatus = await daemonInfo()
            daemonRunning = (daemonStatus["alive"] as? Bool) ?? false
        }
    }

    private func daemonIsRunning() async -> Bool {
        let info = await daemonInfo()
        return (info["alive"] as? Bool) ?? false
    }

    /// 拉取 daemon 的完整状态（alive / status / repliesToday / pendingCount …）
    private func daemonInfo() async -> [String: Any] {
        guard let url = URL(string: "/api/task-progress", relativeTo: Paths.baseURL)?.absoluteURL,
              let data = try? await URLSession.shared.data(from: url).0,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return [:]
        }
        return root["daemon"] as? [String: Any] ?? [:]
    }

    private func daemonMetric(_ label: String, _ value: Any?) -> some View {
        HStack(spacing: 4) {
            Text(label).font(.system(size: 11)).foregroundStyle(.secondary)
            Text("\(value as? Int ?? 0)")
                .font(.system(size: 11, weight: .semibold).monospacedDigit())
        }
    }

    private var statusFooter: String {
        if let saved { return saved }
        return "监听器常驻后台，扫到新私信就按设置判断要不要回。"
    }

    private func toggleDaemon() {
        Trace.log("autoReply: toggle daemon")
        let path = daemonRunning
            ? "/ops/auto-reply/daemon/stop"
            : "/ops/auto-reply/daemon/start"
        Task {
            _ = try? await WebClient.shared.post(path)
            try? await Task.sleep(for: .seconds(1))
            let running = await daemonIsRunning()
            await MainActor.run {
                daemonRunning = running
                saved = running ? "已开始监听" : "已停止监听"
            }
        }
    }

}

// MARK: - 系统设置

/// 分组名和顺序完全照网页版 settings 页：运维操作 / 系统 / 智能回复·全局接口 /
/// 系统消息推送 / 本机。
struct SystemSettingsView: View {
    @State private var panel = LocalData.PanelSettings()
    @State private var autoReply = LocalData.AutoReplySettings()
    @State private var notify = LocalData.SysNotify()

    @State private var port = "8787"
    @State private var apiKey = ""
    @State private var saved: String?
    @State private var busy = ""
    @State private var saveTask: Task<Void, Never>?
    @State private var ready = false
    @State private var testResult: String?
    @State private var keywordsText = ""
    @State private var availableModels: [String] = []

    var body: some View {
        Form {
            Section {
                HStack(spacing: 8) {
                    Button("刷新代理订阅") { op("/ops/proxy/refresh", "刷新代理订阅") }
                        .controlSize(.small)
                    Button("重启代理") { op("/ops/proxy/restart", "重启代理") }
                        .controlSize(.small)
                    Button("发送测试通知") { testNotification() }
                        .controlSize(.small)
                    if !busy.isEmpty {
                        Text(busy).font(.system(size: 11)).foregroundStyle(.secondary)
                    }
                    Spacer()
                }
            } header: {
                Text("运维操作")
            }

            Section("系统") {
                TextField("Compose 根目录", text: $panel.composeRoot)
                TextField("任务日志文件", text: $panel.logFile)
                TextField("代理刷新脚本", text: $panel.proxyScript)
                TextField("登录桌面 API", text: $panel.loginDesktopURL)

                Picker("抖音网络出口", selection: $panel.networkMode) {
                    Text("直连（默认）").tag("direct")
                    Text("Mihomo（高级）").tag("mihomo")
                }
                if panel.networkMode == "mihomo" {
                    TextField("Mihomo 代理地址", text: $panel.proxyURL)
                }

                LabeledContent("Web 控制台端口") {
                    TextField("", text: $port)
                        .multilineTextAlignment(.trailing)
                        .frame(width: 80)
                }
            }

            Section("智能回复 · 全局接口") {
                Toggle("全局开关", isOn: $autoReply.enabled)
                Picker("回复范围（粗筛：先决定扫描哪些类型）", selection: $autoReply.scope) {
                    Text("仅好友私信").tag("friends")
                    Text("仅群聊").tag("groups")
                    Text("好友与群聊").tag("both")
                }
                TextField("接口地址", text: $autoReply.baseURL)
                LabeledContent("模型") {
                    HStack(spacing: 6) {
                        if availableModels.isEmpty {
                            TextField("", text: $autoReply.model)
                                .multilineTextAlignment(.trailing)
                        } else {
                            Picker("", selection: $autoReply.model) {
                                ForEach(allModels, id: \.self) { model in
                                    Text(model).tag(model)
                                }
                            }
                            .labelsHidden()
                        }
                        Button("检测") { detectModels() }
                            .controlSize(.small)
                    }
                }
                LabeledContent("API Key") {
                    TextField("", text: $apiKey)
                        .multilineTextAlignment(.trailing)
                }
                HStack(spacing: 8) {
                    Button("测试连接") { testConnection() }
                        .controlSize(.small)
                    if let testResult {
                        Text(testResult)
                            .font(.system(size: 11.5))
                            .foregroundStyle(testResult.hasPrefix("连接成功") ? Theme.ok : .secondary)
                            .lineLimit(2)
                    }
                    Spacer()
                }
                TextField("回复附加声明（每条回复后另起一行）", text: $autoReply.signature)
                Stepper("回复字数上限：\(autoReply.maxChars)",
                        value: $autoReply.maxChars, in: 10...200, step: 10)
                Stepper("模型 token 上限：\(autoReply.maxTokens)",
                        value: $autoReply.maxTokens, in: 100...4000, step: 100)
                Stepper("上下文条数（我与对方合计）：\(autoReply.historyMessages)",
                        value: $autoReply.historyMessages, in: 0...200, step: 10)
                Stepper("扫描间隔（秒）：\(autoReply.pollSeconds)",
                        value: $autoReply.pollSeconds, in: 2...120, step: 1)
                Toggle("群里只在被 @ 时回复（全局；私信不受影响）",
                       isOn: $autoReply.replyOnlyWhenMentioned)

                VStack(alignment: .leading, spacing: 5) {
                    Text("系统提示词")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                    TextEditor(text: $autoReply.systemPrompt)
                        .font(.system(size: 12))
                        .scrollContentBackground(.hidden)
                        .padding(6)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.055)))
                        .frame(height: 110)
                }

                VStack(alignment: .leading, spacing: 5) {
                    HStack {
                        Text("安全规则：命中即不回复的关键词（每行一个）")
                            .font(.system(size: 11))
                            .foregroundStyle(.secondary)
                        Spacer()
                        Button("恢复默认") {
                            keywordsText = ["转账", "借钱", "借我", "验证码", "银行卡",
                                            "密码", "身份证", "支付宝", "微信支付"]
                                .joined(separator: "\n")
                        }
                        .controlSize(.small)
                    }
                    TextEditor(text: $keywordsText)
                        .font(.system(size: 12))
                        .scrollContentBackground(.hidden)
                        .padding(6)
                        .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.055)))
                        .frame(height: 78)
                }
            }

            Section {
                Toggle("总开关", isOn: $notify.enabled)
                Toggle("提示音", isOn: $notify.sound)
                Toggle("自动回复：会话名、对方原话、实际发出的回复（含附加声明）",
                       isOn: $notify.autoReply)
                Toggle("好友续火花：目标总数、成功数、失败数与失败对象",
                       isOn: $notify.streak)
                Toggle("群聊保活：成功发送的群与失败原因",
                       isOn: $notify.groupPing)
            } header: {
                Text("系统消息推送")
            } footer: {
                Text("通过 macOS 通知中心推送结果。修改后自动保存。")
                    .font(.system(size: 11))
            }

            Section("本机") {
                LabeledContent("本机用户名") {
                    HStack(spacing: 8) {
                        TextField("", text: $panel.username)
                            .multilineTextAlignment(.trailing)
                        Button("保存用户名") { saveUsername() }
                            .controlSize(.small)
                    }
                }
            }

            Section {
                HStack {
                    if let saved {
                        Text(saved).font(.system(size: 11.5)).foregroundStyle(.tertiary)
                    }
                    Spacer()
                }
            }
        }
        .formStyle(.grouped)
        .safeAreaInset(edge: .top, spacing: 0) { PageTitle(text: "设置") }
        .task {
            load()
            ready = true
        }
        .onChange(of: panel) { _ in if ready { scheduleSave() } }
        .onChange(of: autoReply) { _ in if ready { scheduleSave() } }
        .onChange(of: notify) { _ in if ready { scheduleSave() } }
        .onChange(of: port) { _ in if ready { scheduleSave() } }
        .onChange(of: keywordsText) { _ in if ready { scheduleSave() } }
    }

    private func load() {
        panel = LocalData.panelSettings()
        autoReply = LocalData.autoReplySettings()
        notify = LocalData.sysNotify()
        port = String(panel.port)
        keywordsText = autoReply.ignoreKeywords.joined(separator: "\n")
        apiKey = LocalData.autoReplyAPIKey()

        // 自动检测模型列表，成功后就变成下拉选择，不用手动点「检测」
        if availableModels.isEmpty {
            Task {
                let key = apiKey.isEmpty ? LocalData.autoReplyAPIKey() : apiKey
                let models = await ModelTester.fetchModels(
                    baseURL: autoReply.baseURL, apiKey: key)
                if !models.isEmpty {
                    await MainActor.run { availableModels = models }
                }
            }
        }
    }

    private func scheduleSave() {
        saveTask?.cancel()
        saveTask = Task { @MainActor in
            try? await Task.sleep(for: .seconds(0.9))
            saved = "保存中…"
            await save()
        }
    }

    private var allModels: [String] {
        var list = availableModels
        if !autoReply.model.isEmpty && !list.contains(autoReply.model) {
            list.insert(autoReply.model, at: 0)
        }
        return list
    }

    private func detectModels() {
        let key = apiKey.isEmpty ? LocalData.autoReplyAPIKey() : apiKey
        testResult = "检测模型中…"
        Trace.log("settings: detect models")
        Task {
            let models = await ModelTester.fetchModels(
                baseURL: autoReply.baseURL, apiKey: key)
            await MainActor.run {
                availableModels = models
                testResult = models.isEmpty
                    ? "没检测到模型（检查接口地址和 API Key）"
                    : "检测到 \(models.count) 个模型"
            }
        }
    }

    private func testConnection() {
        // 没填新 key 就用本地已保存的完整 key 测试
        let key = apiKey.isEmpty ? LocalData.autoReplyAPIKey() : apiKey
        testResult = "测试中…"
        Task {
            let result = await ModelTester.test(
                baseURL: autoReply.baseURL, model: autoReply.model, apiKey: key)
            await MainActor.run { testResult = result }
        }
    }

    private func save() {
        Trace.log("settings: save")
        Task {
            _ = try? await WebClient.shared.post("/settings", [
                "ui_port": port,
                "compose_root": panel.composeRoot,
                "ops_log_file": panel.logFile,
                "proxy_refresh_script": panel.proxyScript,
                "login_desktop_api_url": panel.loginDesktopURL,
                "douyin_network_mode": panel.networkMode,
                "douyin_proxy_url": panel.proxyURL,
            ])

            var arFields: [String: String] = [
                "enabled": autoReply.enabled ? "on" : "",
                "scope": autoReply.scope,
                "baseUrl": autoReply.baseURL,
                "model": autoReply.model,
                "signature": autoReply.signature,
                "maxChars": String(autoReply.maxChars),
                "maxTokens": String(autoReply.maxTokens),
                "historyMessages": String(autoReply.historyMessages),
                "pollSeconds": String(autoReply.pollSeconds),
                "replyOnlyWhenMentioned": autoReply.replyOnlyWhenMentioned ? "on" : "",
                "systemPrompt": autoReply.systemPrompt,
                // 后端按行解析，不是逗号
                "ignoreKeywords": keywordsText,
            ]
            if !apiKey.isEmpty { arFields["apiKey"] = apiKey }
            _ = try? await WebClient.shared.post("/ops/auto-reply", arFields)

            _ = try? await WebClient.shared.post("/settings/notifications", [
                "system_enabled": notify.enabled ? "on" : "",
                "system_sound": notify.sound ? "on" : "",
                "system_autoReply": notify.autoReply ? "on" : "",
                "system_streak": notify.streak ? "on" : "",
                "system_groupPing": notify.groupPing ? "on" : "",
            ])

            await MainActor.run {
                let formatter = DateFormatter()
                formatter.dateFormat = "HH:mm"
                saved = "已自动保存 " + formatter.string(from: Date())
                apiKey = LocalData.autoReplyAPIKey()
            }
        }
    }

    private func testNotification() {
        busy = "发送通知中…"
        Trace.log("settings: test notification")
        Task {
            _ = try? await WebClient.shared.post("/settings/notifications/test")
            await MainActor.run { busy = "" }
        }
    }

    private func saveUsername() {
        Trace.log("settings: save username")
        Task {
            _ = try? await WebClient.shared.post("/account/username",
                                                 ["username": panel.username])
            await MainActor.run { saved = "用户名已保存" }
        }
    }

    private func op(_ path: String, _ label: String) {
        busy = "\(label)中…"
        Task {
            _ = try? await WebClient.shared.post(path)
            await MainActor.run { busy = "" }
        }
    }
}


// MARK: - 会话单独配置

struct ConversationSheet: View {
    let conversation: LocalData.ConversationConfig
    let defaultModel: String
    let onSaved: () -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var model = ""
    @State private var prompt = ""
    @State private var keywords = ""
    @State private var policy = ""
    @State private var enabled = true

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 6) {
                Text(conversation.name)
                    .font(.system(size: 15, weight: .semibold))
                Text(conversation.isGroup ? "群聊" : "私信")
                    .font(.system(size: 10))
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(Capsule().fill(Color.primary.opacity(0.07)))
            }

            Toggle("对这个会话启用自动回复", isOn: $enabled)

            LabeledContent("模型") {
                TextField(defaultModel.isEmpty ? "留空表示用全局模型" : "留空表示用 \(defaultModel)",
                          text: $model)
                    .multilineTextAlignment(.trailing)
            }

            if conversation.isGroup {
                Picker("群聊语境判断", selection: $policy) {
                    Text("跟随全局").tag("")
                    Text("智能").tag("smart")
                    Text("宽松").tag("all")
                }
            }

            VStack(alignment: .leading, spacing: 4) {
                Text("专属提示词（留空跟随全局）")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                TextEditor(text: $prompt)
                    .font(.system(size: 12))
                    .scrollContentBackground(.hidden)
                    .padding(6)
                    .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.05)))
                    .frame(height: 150)
            }

            VStack(alignment: .leading, spacing: 4) {
                Text("关键词（命中的话不回复，每行一个）")
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                TextEditor(text: $keywords)
                    .font(.system(size: 12))
                    .scrollContentBackground(.hidden)
                    .padding(6)
                    .background(RoundedRectangle(cornerRadius: 7).fill(Color.primary.opacity(0.05)))
                    .frame(height: 70)
            }

            HStack {
                Button("恢复默认") {
                    resetToDefault()
                }
                .controlSize(.small)
                Spacer()
                Button("取消") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                Button("保存") { save() }
                    .keyboardShortcut(.defaultAction)
                    .buttonStyle(.borderedProminent)
            }
        }
        .padding(20)
        .frame(width: 520)
        .onAppear {
            model = conversation.model
            prompt = conversation.systemPrompt
            keywords = conversation.ignoreKeywords.joined(separator: "\n")
            policy = conversation.groupReplyPolicy
            enabled = conversation.enabled
        }
    }

    private func save() {
        var fields: [String: String] = [
            "name": conversation.name,
            "action": "save",
            "model": model,
            "systemPrompt": prompt,
            "ignoreKeywords": keywords,
        ]
        if enabled { fields["enabled"] = "on" }
        if conversation.isGroup { fields["isGroup"] = "on" }
        if !policy.isEmpty { fields["groupReplyPolicy"] = policy }
        Trace.log("autoReply: save conversation \(conversation.name)")
        Task {
            _ = try? await WebClient.shared.post("/ops/auto-reply/conversation", fields)
            await MainActor.run {
                onSaved()
                dismiss()
            }
        }
    }

    private func resetToDefault() {
        Trace.log("autoReply: reset conversation \(conversation.name)")
        Task {
            _ = try? await WebClient.shared.post("/ops/auto-reply/conversation", [
                "name": conversation.name,
                "action": "reset",
            ])
            await MainActor.run {
                onSaved()
                dismiss()
            }
        }
    }
}

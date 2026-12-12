import Foundation

// MARK: - 本地数据源

/// 读文件而不是爬 HTML。只读，不会和后端抢锁；写操作统一走 WebClient。
enum LocalData {

    // MARK: 账号

    struct Account: Identifiable, Equatable {
        var id: String
        var name: String
        var accountRef: String
        var enabled: Bool
        var targets: [String]
        var cookieCount: Int
        var loginState: String
        var loginReason: String
        var health: String
        var healthReason: String
        var friendCount: Int
        var confirmedToday: Int
        var verifiedAt: String
        var platformUID: String
        var loginCategory: String
        var patrolConclusion: String
        var patrolCheckedAt: String

        /// 口径照网页版：unverified 只是「验证程序没跑通」，登录本身通常没问题，
        /// 用黄色提示而不是红色故障。
        enum LoginLevel { case ok, warn, bad, idle }

        var loginLabel: String {
            switch loginState {
            case "verified": return "登录态已核验"
            case "verifying": return "登录态验证中"
            case "unverified": return "登录态未能验证"
            case "login_required": return "需重新登录"
            default: return loginState.isEmpty ? "登录态未知" : loginState
            }
        }

        var loginLevel: LoginLevel {
            switch loginState {
            case "login_required": return .bad
            case "unverified": return .warn
            case "verifying": return .idle
            case "verified": return .ok
            default: return .idle
            }
        }

        var loginHint: String {
            if loginState == "unverified" {
                return loginReason.isEmpty
                    ? "登录态未能验证；定时发送不受影响"
                    : "\(loginReason)；定时发送不受影响"
            }
            if loginState == "login_required" { return "需要重新扫码登录" }
            return loginLabel
        }

        var loginOK: Bool { loginLevel != .bad }

        /// 口径照 `identity.identity_state()`：身份冲突 > 无法核实 > 已核实 > 待核实
        var identityState: String {
            if loginCategory == "identity_unverified" { return "unverified" }
            return platformUID.isEmpty ? "legacy" : "verified"
        }

        var identityLabel: String {
            switch identityState {
            case "verified": return "身份已核实"
            case "conflict": return "身份冲突"
            case "unverified": return "身份暂时无法核实"
            case "pending_confirmation": return "待一次确认"
            default: return "身份待核实"
            }
        }

        var identityLevel: LoginLevel {
            switch identityState {
            case "verified": return .ok
            case "conflict": return .bad
            case "unverified": return .warn
            default: return .idle
            }
        }

        /// 网页只在巡查结论不是「正常」时才显示这枚标签
        var patrolLabel: String? {
            guard !patrolConclusion.isEmpty, patrolConclusion != "ok" else { return nil }
            switch patrolConclusion {
            case "problems": return "巡查：发现问题"
            case "login_failed": return "巡查：登录态失效"
            case "incomplete": return "巡查：未完成"
            case "skipped": return "巡查：已跳过"
            default: return "巡查：\(patrolConclusion)"
            }
        }
    }

    static func accounts() -> [Account] {
        guard let data = try? Data(contentsOf: Paths.app.appendingPathComponent("usersData.json")),
              let list = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] else {
            return []
        }

        return list.map { row in
            let verification = row["login_verification"] as? [String: Any] ?? [:]
            let health = row["account_health"] as? [String: Any] ?? [:]
            let indexMeta = row["friend_index_meta"] as? [String: Any] ?? [:]
            let history = row["message_history"] as? [String: Any] ?? [:]

            // 今日已确认：账本里 sentAt 是今天的
            let today = Calendar.current.startOfDay(for: Date())
            let confirmed = history.values.compactMap { value -> Int? in
                guard let entry = value as? [String: Any],
                      let sent = parseISO(entry["sentAt"] as? String),
                      sent >= today,
                      (entry["needsVerification"] as? Bool) != true else { return nil }
                return 1
            }.count

            return Account(
                id: str(row["unique_id"], fallback: str(row["account_ref"])),
                name: str(row["username"], fallback: "未命名账号"),
                accountRef: str(row["account_ref"]),
                enabled: (row["enabled"] as? Bool) ?? true,
                targets: (row["targets"] as? [String]) ?? [],
                cookieCount: (row["cookies"] as? [Any])?.count ?? 0,
                loginState: str(verification["state"]),
                loginReason: str(verification["reason"]),
                health: str(health["healthy"] as? Bool == false ? "unhealthy" : "ok"),
                healthReason: str(health["reason"]),
                friendCount: (indexMeta["scannedCount"] as? Int) ?? 0,
                confirmedToday: confirmed,
                verifiedAt: str(verification["verifiedAt"], fallback: str(verification["checkedAt"])),
                platformUID: str(row["platform_uid"]),
                loginCategory: str(verification["category"]),
                patrolConclusion: str((row["patrol"] as? [String: Any])?["conclusion"]),
                patrolCheckedAt: formatShort(
                    parseISO(str((row["patrol"] as? [String: Any])?["checkedAt"]))
                )
            )
        }
    }

    // MARK: 好友选择

    struct FriendPicker: Identifiable, Equatable {
        var id: String { accountID }
        var accountID: String
        var accountName: String
        var enabled: Bool
        var friends: [String]
        var selected: Set<String>
    }

    /// 续火花页的「目标好友」列表：好友索引里扫到的全部好友 + 当前已勾选的目标。
    static func friendPickers() -> [FriendPicker] {
        guard let data = try? Data(contentsOf: Paths.app.appendingPathComponent("usersData.json")),
              let list = try? JSONSerialization.jsonObject(with: data) as? [[String: Any]] else {
            return []
        }

        return list.compactMap { row in
            let enabled = (row["enabled"] as? Bool) ?? true
            guard enabled else { return nil }

            let index = row["friend_index"] as? [String: Any] ?? [:]
            let targets = (row["targets"] as? [String]) ?? []

            // 好友索引里的名字 + 已选目标（目标可能还没被扫进索引）
            var names = Set(index.keys)
            names.formUnion(targets)

            return FriendPicker(
                accountID: str(row["unique_id"], fallback: str(row["account_ref"])),
                accountName: str(row["username"], fallback: "账号"),
                enabled: (row["enabled"] as? Bool) ?? true,
                friends: names.sorted(),
                selected: Set(targets)
            )
        }
    }

    // MARK: 发送设置

    struct SendSettings: Equatable {
        var messageTemplate = ""
        var variants: [String] = []
        var intervalMin = 25
        var intervalMax = 90
        var shuffleTargets = true
        var taskCount = 1
        var windowEnabled = true
        var startHour = 10
        var endHour = 18
        var scheduleIntervalMinutes = 20
    }

    static func sendSettings() -> SendSettings {
        var out = SendSettings()
        let config = Paths.readJSON(Paths.config)
        out.messageTemplate = str(config["messageTemplate"])
        out.taskCount = (config["taskCount"] as? Int) ?? 1

        let strategy = config["sendStrategy"] as? [String: Any] ?? [:]
        out.variants = (strategy["messageVariants"] as? [String]) ?? []
        out.intervalMin = (strategy["messageIntervalSecondsMin"] as? Int) ?? 25
        out.intervalMax = (strategy["messageIntervalSecondsMax"] as? Int) ?? 90
        out.shuffleTargets = (strategy["shuffleTargets"] as? Bool) ?? true

        let window = config["dailySendWindow"] as? [String: Any] ?? [:]
        out.windowEnabled = (window["enabled"] as? Bool) ?? true
        out.startHour = (window["startHour"] as? Int) ?? 10
        out.endHour = (window["endHour"] as? Int) ?? 18
        out.scheduleIntervalMinutes = (window["scheduleIntervalMinutes"] as? Int) ?? 20
        return out
    }

    // MARK: 群保活设置

    struct GroupPingSettings: Equatable {
        var enabled = false
        var intervalDays = 7
        var variants: [String] = []
        var groups: [String] = []
        var scannedGroups: [String] = []
        var startHour = 10
        var endHour = 18
    }

    static func groupPingSettings() -> GroupPingSettings {
        var out = GroupPingSettings()
        let config = Paths.readJSON(Paths.config)
        let cfg = config["groupPing"] as? [String: Any] ?? [:]
        out.enabled = (cfg["enabled"] as? Bool) ?? false
        out.intervalDays = (cfg["intervalDays"] as? Int) ?? 7
        out.variants = (cfg["messageVariants"] as? [String]) ?? []
        out.groups = (cfg["groups"] as? [String]) ?? []
        out.startHour = (cfg["windowStartHour"] as? Int) ?? 10
        out.endHour = (cfg["windowEndHour"] as? Int) ?? 18

        let state = Paths.readJSON(Paths.groupPingState)
        out.scannedGroups = (state["_names"] as? [String]) ?? []
        return out
    }

    // MARK: 智能回复设置

    struct AutoReplySettings: Equatable {
        var enabled = false
        var scope = "friends"
        var baseURL = ""
        var model = ""
        var apiKeyMask = ""
        var signature = ""
        var systemPrompt = ""
        var ignoreKeywords: [String] = []
        var replyOnlyWhenMentioned = false
        var maxChars = 60
        var groupReplyPolicy = "smart"
        var maxTokens = 400
        var historyMessages = 50
        var pollSeconds = 5
    }

    /// 完整 API Key（测试连接用）；给 UI 的是掩码。
    static func autoReplyAPIKey() -> String {
        let config = Paths.readJSON(Paths.config)
        let cfg = config["autoReply"] as? [String: Any] ?? [:]
        return str(cfg["apiKey"])
    }

    static func autoReplySettings() -> AutoReplySettings {
        var out = AutoReplySettings()
        let config = Paths.readJSON(Paths.config)
        let cfg = config["autoReply"] as? [String: Any] ?? [:]
        out.enabled = (cfg["enabled"] as? Bool) ?? false
        out.scope = str(cfg["scope"], fallback: "friends")
        out.baseURL = str(cfg["baseUrl"])
        out.model = str(cfg["model"])
        out.signature = str(cfg["signature"])
        out.systemPrompt = str(cfg["systemPrompt"])
        out.ignoreKeywords = (cfg["ignoreKeywords"] as? [String]) ?? []
        out.replyOnlyWhenMentioned = (cfg["replyOnlyWhenMentioned"] as? Bool) ?? false
        out.maxChars = (cfg["maxChars"] as? Int) ?? 60
        out.groupReplyPolicy = str(cfg["groupReplyPolicy"], fallback: "smart")
        out.maxTokens = (cfg["maxTokens"] as? Int) ?? 400
        out.historyMessages = (cfg["historyMessages"] as? Int) ?? 50
        out.pollSeconds = (cfg["pollSeconds"] as? Int) ?? 5

        let key = str(cfg["apiKey"])
        out.apiKeyMask = key.isEmpty ? "" : "已配置 ····" + String(key.suffix(4))
        return out
    }

    // MARK: 会话单独配置

    struct ConversationConfig: Identifiable, Equatable {
        var id: String { name }
        var name: String
        var isGroup: Bool
        var enabled: Bool
        var model: String
        var systemPrompt: String
        var ignoreKeywords: [String]
        var groupReplyPolicy: String
        var hasOverride: Bool   // 有过单独配置才能「恢复默认」
    }

    /// 会话列表 = 已有单独配置的 + 自动回复扫到过的（state 里的记录）。
    static func conversationConfigs() -> [ConversationConfig] {
        let config = Paths.readJSON(Paths.config)
        let stored = (config["autoReply"] as? [String: Any])?["conversationConfigs"] as? [String: Any] ?? [:]
        let state = Paths.readJSON(Paths.state.appendingPathComponent("auto-reply.json"))
        let groupNames = Set((Paths.readJSON(Paths.config)["groupPing"] as? [String: Any])?["groups"] as? [String] ?? [])

        var names = Set(stored.keys)
        for key in state.keys where !key.hasPrefix("_" ) {
            names.insert(key)
        }

        return names.sorted().map { name in
            let cfg = stored[name] as? [String: Any] ?? [:]
            let isGroup = groupNames.contains(name)
            return ConversationConfig(
                name: name,
                isGroup: isGroup,
                enabled: (cfg["enabled"] as? Bool) ?? true,
                model: str(cfg["model"]),
                systemPrompt: str(cfg["systemPrompt"]),
                ignoreKeywords: (cfg["ignoreKeywords"] as? [String]) ?? [],
                groupReplyPolicy: str(cfg["groupReplyPolicy"]),
                hasOverride: !cfg.isEmpty
            )
        }
    }

    // MARK: 面板设置

    struct PanelSettings: Equatable {
        var port = 8787
        var host = "127.0.0.1"
        var logFile = ""
        var networkMode = "direct"
        var proxyURL = ""
        var loginDesktopURL = ""
        var username = ""
        var composeRoot = ""
        var proxyScript = ""
    }

    static func panelSettings() -> PanelSettings {
        var out = PanelSettings()
        let raw = Paths.readJSON(Paths.webSettings)
        out.port = (raw["ui_port"] as? Int) ?? 8787
        out.host = str(raw["ui_host"], fallback: "127.0.0.1")
        out.logFile = str(raw["ops_log_file"])
        out.networkMode = str(raw["douyin_network_mode"], fallback: "direct")
        out.proxyURL = str(raw["douyin_proxy_url"])
        out.loginDesktopURL = str(raw["login_desktop_api_url"])
        out.username = str(raw["admin_username"], fallback: "本机")
        out.composeRoot = str(raw["compose_root"])
        out.proxyScript = str(raw["proxy_refresh_script"])
        return out
    }

    // MARK: 系统通知

    struct SysNotify: Equatable {
        var enabled = false
        var sound = true
        var autoReply = true
        var streak = true
        var groupPing = true
    }

    static func sysNotify() -> SysNotify {
        var out = SysNotify()
        let raw = Paths.readJSON(Paths.webSettings)
        let cfg = raw["sys_notify"] as? [String: Any] ?? [:]
        out.enabled = (cfg["enabled"] as? Bool) ?? false
        out.sound = (cfg["sound"] as? Bool) ?? true
        out.autoReply = (cfg["autoReply"] as? Bool) ?? true
        out.streak = (cfg["streak"] as? Bool) ?? true
        out.groupPing = (cfg["groupPing"] as? Bool) ?? true
        return out
    }

    // MARK: 日志

    static func logTail(_ file: String, lines: Int = 200) -> [String] {
        let url = Paths.logs.appendingPathComponent(file)
        guard let handle = try? FileHandle(forReadingFrom: url) else { return [] }
        defer { try? handle.close() }

        let size = (try? handle.seekToEnd()) ?? 0
        let window: UInt64 = 256 * 1024
        let offset = size > window ? size - window : 0
        try? handle.seek(toOffset: offset)
        guard let data = try? handle.readToEnd() else { return [] }

        let text = String(decoding: data, as: UTF8.self)
        return text.split(separator: "\n", omittingEmptySubsequences: false)
            .suffix(lines)
            .map(String.init)
    }

    static let logFiles: [(String, String)] = [
        ("app.log", "主日志"),
        ("web.log", "Web 服务"),
        ("scheduler.log", "调度器"),
        ("group-ping.log", "群聊保活"),
        ("launcher.log", "启动器"),
    ]

    // MARK: 小工具

    static func str(_ value: Any?, fallback: String = "") -> String {
        if let text = value as? String, !text.isEmpty { return text }
        if let number = value as? NSNumber { return number.stringValue }
        return fallback
    }
}

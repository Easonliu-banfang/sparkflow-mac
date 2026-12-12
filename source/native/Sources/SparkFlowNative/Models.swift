import Foundation

// MARK: - /api/ops/overview

/// 后端 `get_overview_snapshot()` 的镜像。字段全部按“可能缺失”处理：
/// 这个 JSON 是给网页的轮询接口，偶尔会少字段，缺一个不该让整页白屏。
struct OverviewSnapshot: Decodable, Equatable {
    var now: String = ""
    var schedule: Schedule = Schedule()
    var task: TaskState = TaskState()
    var summary: DaySummary = DaySummary()
    var accounts: [AccountRow] = []

    enum CodingKeys: String, CodingKey {
        case now, schedule, task, summary, accounts, autoReply
    }

    var autoReply = AutoReply()

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        now = (try? c.decode(String.self, forKey: .now)) ?? ""
        schedule = (try? c.decode(Schedule.self, forKey: .schedule)) ?? Schedule()
        task = (try? c.decode(TaskState.self, forKey: .task)) ?? TaskState()
        summary = (try? c.decode(DaySummary.self, forKey: .summary)) ?? DaySummary()
        accounts = (try? c.decode([AccountRow].self, forKey: .accounts)) ?? []
        autoReply = (try? c.decode(AutoReply.self, forKey: .autoReply)) ?? AutoReply()
    }

    init() {}

    struct Schedule: Decodable, Equatable {
        var label: String = ""
        var nextTriggerDisplay: String = ""
        var remainingTargets: Int = 0

        enum CodingKeys: String, CodingKey {
            case label, nextTriggerDisplay, remainingTargets
        }

        init() {}

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            label = (try? c.decode(String.self, forKey: .label)) ?? ""
            nextTriggerDisplay = (try? c.decode(String.self, forKey: .nextTriggerDisplay)) ?? ""
            remainingTargets = (try? c.decode(Int.self, forKey: .remainingTargets)) ?? 0
        }
    }

    struct TaskState: Decodable, Equatable {
        var running: Bool = false
        var stale: Bool = false
        var ageSeconds: Int = 0

        enum CodingKeys: String, CodingKey { case running, stale, ageSeconds }

        init() {}

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            running = (try? c.decode(Bool.self, forKey: .running)) ?? false
            stale = (try? c.decode(Bool.self, forKey: .stale)) ?? false
            ageSeconds = (try? c.decode(Int.self, forKey: .ageSeconds)) ?? 0
        }
    }

    struct DaySummary: Decodable, Equatable {
        var enabledAccounts: Int = 0
        var total: Int = 0
        var confirmed: Int = 0
        var pageEcho: Int = 0
        var receiptOnly: Int = 0
        var failed: Int = 0
        var blocked: Int = 0
        var attention: Int = 0
        var pending: Int = 0
        var unprocessed: Int = 0
        var remaining: Int = 0
        var lastConfirmedAt: String = ""
        var allConfirmed: Bool = false

        enum CodingKeys: String, CodingKey {
            case enabledAccounts, total, confirmed, pageEcho, receiptOnly
            case failed, blocked, attention, pending, unprocessed, remaining
            case lastConfirmedAt, allConfirmed
        }

        init() {}

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            enabledAccounts = (try? c.decode(Int.self, forKey: .enabledAccounts)) ?? 0
            total = (try? c.decode(Int.self, forKey: .total)) ?? 0
            confirmed = (try? c.decode(Int.self, forKey: .confirmed)) ?? 0
            pageEcho = (try? c.decode(Int.self, forKey: .pageEcho)) ?? 0
            receiptOnly = (try? c.decode(Int.self, forKey: .receiptOnly)) ?? 0
            failed = (try? c.decode(Int.self, forKey: .failed)) ?? 0
            blocked = (try? c.decode(Int.self, forKey: .blocked)) ?? 0
            attention = (try? c.decode(Int.self, forKey: .attention)) ?? 0
            pending = (try? c.decode(Int.self, forKey: .pending)) ?? 0
            unprocessed = (try? c.decode(Int.self, forKey: .unprocessed)) ?? 0
            remaining = (try? c.decode(Int.self, forKey: .remaining)) ?? 0
            lastConfirmedAt = (try? c.decode(String.self, forKey: .lastConfirmedAt)) ?? ""
            allConfirmed = (try? c.decode(Bool.self, forKey: .allConfirmed)) ?? false
        }

        /// 页面口径的“已发送”：成功 + 页面回显 + 仅回执。
        var sent: Int { confirmed + pageEcho + receiptOnly }

        var percent: Int {
            guard total > 0 else { return 0 }
            return Int((Double(sent) * 100 / Double(total)).rounded())
        }
    }

    struct AutoReply: Decodable, Equatable {
        var alive = false
        var listening = false
        var current = ""
        var account = ""
        var lastScanDisplay = ""
        var sent = 0
        var evaluated = 0
        var conversations = 0
        var queueCount = 0
        var conversationCount = 0
        var unreadTotal = 0
        var recent: [RecentRow] = []

        struct RecentRow: Decodable, Identifiable, Equatable {
            var id: String { name + display }
            var name = ""
            var display = ""
            var text = ""
            var label = ""
        }

        init() {}

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            alive = (try? c.decode(Bool.self, forKey: .alive)) ?? false
            listening = (try? c.decode(Bool.self, forKey: .listening)) ?? false
            current = (try? c.decode(String.self, forKey: .current)) ?? ""
            account = (try? c.decode(String.self, forKey: .account)) ?? ""
            lastScanDisplay = (try? c.decode(String.self, forKey: .lastScanDisplay)) ?? ""

            let today = (try? c.decode([String: Int].self, forKey: .today)) ?? [:]
            sent = today["sent"] ?? 0
            evaluated = today["evaluated"] ?? 0
            conversations = today["conversations"] ?? 0

            let queue = (try? c.decode([String: JSONValue].self, forKey: .queue)) ?? [:]
            if case .number(let value)? = queue["count"] { queueCount = Int(value) }
            else { queueCount = (try? c.decode([String: Int].self, forKey: .queue))?["count"] ?? 0 }

            let scan = (try? c.decode([String: Int].self, forKey: .scan)) ?? [:]
            conversationCount = scan["conversationCount"] ?? 0
            unreadTotal = scan["unreadTotal"] ?? 0

            recent = (try? c.decode([RecentRow].self, forKey: .recent)) ?? []
        }

        enum CodingKeys: String, CodingKey {
            case alive, listening, current, account, lastScanDisplay
            case today, scan, queue, recent
        }

        init(from row: [String: Any]) {
            alive = (row["alive"] as? Bool) ?? false
            listening = (row["listening"] as? Bool) ?? false
            current = LocalData.str(row["current"])
            account = LocalData.str(row["account"])
            lastScanDisplay = LocalData.str(row["lastScanDisplay"])
            let today = row["today"] as? [String: Any] ?? [:]
            sent = (today["sent"] as? Int) ?? 0
            evaluated = (today["evaluated"] as? Int) ?? 0
            conversations = (today["conversations"] as? Int) ?? 0
            let scan = row["scan"] as? [String: Any] ?? [:]
            conversationCount = (scan["conversationCount"] as? Int) ?? 0
            unreadTotal = (scan["unreadTotal"] as? Int) ?? 0
            let queue = row["queue"] as? [String: Any] ?? [:]
            queueCount = (queue["count"] as? Int) ?? 0
            recent = (row["recent"] as? [[String: Any]] ?? []).map { item in
                RecentRow(
                    name: LocalData.str(item["name"]),
                    display: LocalData.str(item["display"]),
                    text: LocalData.str(item["reply"], fallback: LocalData.str(item["text"])),
                    label: LocalData.str(item["label"])
                )
            }
        }

        var replyRate: Int {
            evaluated > 0 ? Int((Double(sent) * 100 / Double(evaluated)).rounded(.down)) : 0
        }

        var headline: String {
            if listening && !current.isEmpty { return "正在处理 \(current)" }
            if listening {
                return lastScanDisplay.isEmpty
                    ? "正在扫描会话列表"
                    : "正在扫描会话列表 · 最近一次 \(lastScanDisplay)"
            }
            return "监听器未启动，去「智能回复」页开启后这里会实时更新"
        }
    }

    enum JSONValue: Decodable {
        case number(Double), other
        init(from decoder: Decoder) throws {
            let container = try decoder.singleValueContainer()
            if let value = try? container.decode(Double.self) { self = .number(value) }
            else { self = .other }
        }
    }

    struct AccountRow: Decodable, Identifiable, Equatable {
        var uniqueId: String = ""
        var displayName: String = ""
        var state: String = ""
        var total: Int = 0
        var confirmed: Int = 0
        var attention: Int = 0
        var pending: Int = 0
        var lastConfirmedAt: String = ""

        var id: String { uniqueId }

        enum CodingKeys: String, CodingKey {
            case uniqueId, displayName, state, total, confirmed
            case attention, pending, lastConfirmedAt
        }

        init() {}

        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            uniqueId = (try? c.decode(String.self, forKey: .uniqueId)) ?? ""
            displayName = (try? c.decode(String.self, forKey: .displayName)) ?? ""
            state = (try? c.decode(String.self, forKey: .state)) ?? ""
            total = (try? c.decode(Int.self, forKey: .total)) ?? 0
            confirmed = (try? c.decode(Int.self, forKey: .confirmed)) ?? 0
            attention = (try? c.decode(Int.self, forKey: .attention)) ?? 0
            pending = (try? c.decode(Int.self, forKey: .pending)) ?? 0
            lastConfirmedAt = (try? c.decode(String.self, forKey: .lastConfirmedAt)) ?? ""
        }

        /// 群聊保活那一行由后端合成为伪账号，UI 里单独展示。
        var isGroupPing: Bool { uniqueId == "group-ping" }
    }
}

// MARK: - 展示层派生

extension OverviewSnapshot {
    var runningLabel: String {
        guard task.running else { return "空闲" }
        let minutes = max(1, task.ageSeconds / 60)
        return "运行中 · 已 \(minutes) 分钟"
    }

    var friendAccounts: [AccountRow] {
        accounts.filter { !$0.isGroupPing }
    }

    var groupAccount: AccountRow? {
        accounts.first { $0.isGroupPing }
    }
}

import Foundation

// MARK: - 路径

/// 所有本地文件的位置，和后端 Python 侧保持同一套约定。
enum Paths {
    static let base = FileManager.default
        .homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/DouYinSparkFlow", isDirectory: true)

    static var app: URL { base.appendingPathComponent("app", isDirectory: true) }
    static var state: URL { base.appendingPathComponent("state", isDirectory: true) }
    static var logs: URL { base.appendingPathComponent("logs", isDirectory: true) }

    static var config: URL { app.appendingPathComponent("config.json") }
    static var webSettings: URL { app.appendingPathComponent("webui_settings.json") }
    static var groupPingState: URL { state.appendingPathComponent("group-ping.json") }

    /// 端口以设置文件为准：用户在面板里改了端口，客户端不能连错地方。
    static var webPort: Int {
        guard let data = try? Data(contentsOf: webSettings),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let port = obj["ui_port"] as? Int, port > 1024, port < 65536 else {
            return 8787
        }
        return port
    }

    static var baseURL: URL { URL(string: "http://127.0.0.1:\(webPort)")! }

    /// 扫码登录跑在独立进程（18090），地址以设置文件为准。
    static var loginDesktopBase: URL {
        let raw = readJSON(webSettings)["login_desktop_api_url"] as? String ?? ""
        let fallback = URL(string: "http://127.0.0.1:18090")
        return URL(string: raw.isEmpty ? "" : raw) ?? fallback ?? Paths.baseURL
    }

    static func readJSON(_ url: URL) -> [String: Any] {
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return [:]
        }
        return obj
    }
}

// MARK: - 群聊保活

/// 群保活的展示数据。口径必须和 `group_ping_summary()` 一致：
/// 总数是「设置里勾选的群」，不是扫描到的全部群。
struct GroupPingSummary: Equatable {
    var enabled = false
    var intervalDays = 7
    var total = 0
    var todaySent = 0
    var pending = 0
    var due = 0
    var lastSent: Date?

    var isActive: Bool { enabled && total > 0 }

    var lastSentDisplay: String { formatShort(lastSent) }

    static func load() -> GroupPingSummary {
        var summary = GroupPingSummary()

        let config = Paths.readJSON(Paths.config)
        let groupCfg = config["groupPing"] as? [String: Any] ?? [:]
        summary.enabled = groupCfg["enabled"] as? Bool ?? false
        summary.intervalDays = max(1, groupCfg["intervalDays"] as? Int ?? 7)

        let selected = (groupCfg["groups"] as? [String] ?? [])
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }

        let state = Paths.readJSON(Paths.groupPingState)
        let scanned = state["_names"] as? [String] ?? []

        // 勾选了就只统计勾选的；没勾选才回落到扫描到的全部群。
        let allow = Set(selected)
        summary.total = allow.isEmpty ? scanned.count : allow.count

        let now = Date()
        let calendar = Calendar.current
        var fresh = 0
        var latest: Date?

        for (name, value) in state where name != "_names" {
            if !allow.isEmpty && !allow.contains(name) { continue }
            guard let info = value as? [String: Any],
                  let last = parseISO(info["lastSent"] as? String) else { continue }

            if calendar.isDateInToday(last) { summary.todaySent += 1 }

            if let dueDate = calendar.date(byAdding: .day, value: summary.intervalDays, to: last),
               dueDate > now {
                fresh += 1
            } else {
                summary.due += 1
            }

            if latest == nil || last > latest! { latest = last }
        }

        summary.pending = max(0, summary.total - fresh)
        summary.lastSent = latest
        return summary
    }
}

// MARK: - 时间工具

private let isoFormatters: [ISO8601DateFormatter] = {
    let fractional = ISO8601DateFormatter()
    fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    let plain = ISO8601DateFormatter()
    plain.formatOptions = [.withInternetDateTime]
    return [fractional, plain]
}()

func parseISO(_ raw: String?) -> Date? {
    guard let raw, !raw.isEmpty else { return nil }
    for formatter in isoFormatters {
        if let date = formatter.date(from: raw) { return date }
    }
    return nil
}

/// 后端统一输出「MM-dd HH:mm」，网页和原生看到的应该是同一串字符。
func formatShort(_ date: Date?) -> String {
    guard let date else { return "" }
    let formatter = DateFormatter()
    formatter.dateFormat = "MM-dd HH:mm"
    return formatter.string(from: date)
}

// MARK: - 交互日志

/// UI 里点不到东西时，只能靠日志判断「action 没触发」还是「触发了但失败」。
enum Trace {
    static func log(_ message: String) {
        let path = Paths.logs.appendingPathComponent("native.log")
        let stamp = ISO8601DateFormatter().string(from: Date())
        let line = Data("[\(stamp)] \(message)\n".utf8)
        if let handle = try? FileHandle(forWritingTo: path) {
            handle.seekToEndOfFile()
            handle.write(line)
            try? handle.close()
        } else {
            try? line.write(to: path)
        }
    }
}

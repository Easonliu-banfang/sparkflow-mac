import Foundation
import SwiftUI

@MainActor
final class AppState: ObservableObject {
    /// 窗口和菜单栏共用同一份状态：菜单栏也要能显示实时数字。
    static let shared = AppState()

    @Published private(set) var overview = OverviewSnapshot()
    @Published private(set) var groupPing = GroupPingSummary()
    @Published private(set) var serverUp = false
    @Published private(set) var lastUpdated: Date?
    @Published private(set) var lastError: String?
    @Published private(set) var isRefreshing = false

    private var pollTask: Task<Void, Never>?

    private init() {}

    var isRunning: Bool { overview.task.running }

    func start() {
        guard pollTask == nil else { return }
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(for: .seconds(4))
            }
        }
    }

    func stop() {
        pollTask?.cancel()
        pollTask = nil
    }

    func refresh() async {
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }

        let up = APIClient.isServerUp()
        serverUp = up
        guard up else {
            lastError = "本地服务未运行"
            return
        }

        do {
            let snapshot = try await APIClient.shared.fetchOverview()
            // 数据没变就不发通知：@Published 只要赋值就会让整棵树重算，
            // 轮询间隔一到就重绘一次，用户看到的就是「页面自己在抖」。
            if snapshot != overview { overview = snapshot }

            let ping = GroupPingSummary.load()
            if ping != groupPing { groupPing = ping }

            lastUpdated = Date()
            lastError = nil
        } catch {
            lastError = error.localizedDescription
        }
    }

    // MARK: 派生文案

    var headline: String {
        guard overview.summary.total > 0 else { return "还没有要续的火花" }
        if overview.summary.remaining > 0 {
            return "今天还差 \(overview.summary.remaining) 个火花"
        }
        return "今天的火花都续上了"
    }

    var statusText: String {
        if !serverUp { return "服务未运行" }
        if overview.task.running { return overview.runningLabel }
        return "服务运行中"
    }

    var updatedText: String {
        guard let lastUpdated else { return "尚未同步" }
        // 到分钟足够，秒级变化会让副标题宽度每轮都抖一下
        let formatter = DateFormatter()
        formatter.dateFormat = "HH:mm"
        return "更新于 " + formatter.string(from: lastUpdated)
    }
}

/// 进度数据在页面切换之间保留一份，避免每次进页面都从空表格加载一次。
@MainActor
final class ProgressCache {
    static let shared = ProgressCache()
    var snapshot = ProgressSnapshot()
    private init() {}
}

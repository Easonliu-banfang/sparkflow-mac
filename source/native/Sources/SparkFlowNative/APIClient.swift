import Foundation

enum APIError: LocalizedError {
    case offline
    case badStatus(Int)
    case decoding(String)

    var errorDescription: String? {
        switch self {
        case .offline: return "本地服务没有响应"
        case .badStatus(let code): return "服务返回 \(code)"
        case .decoding(let detail): return "数据解析失败：\(detail)"
        }
    }
}

/// 客户端：读后端数据；进程由 ServerManager 拉起。
actor APIClient {
    static let shared = APIClient()

    private let session: URLSession

    init() {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 6
        config.timeoutIntervalForResource = 12
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        session = URLSession(configuration: config)
    }

    /// 端口探测用裸 socket，比发一个 HTTP 请求快，也不用等超时。
    nonisolated static func isServerUp(port: Int = Paths.webPort) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(port).bigEndian)
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")

        let result = withUnsafePointer(to: &addr) { pointer -> Int32 in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                connect(fd, sockaddrPointer, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return result == 0
    }

    func fetchOverview() async throws -> OverviewSnapshot {
        var request = URLRequest(url: Paths.baseURL.appendingPathComponent("api/ops/overview"))
        request.setValue("application/json", forHTTPHeaderField: "Accept")

        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse else { throw APIError.offline }
        guard (200..<300).contains(http.statusCode) else { throw APIError.badStatus(http.statusCode) }

        do {
            return try JSONDecoder().decode(OverviewSnapshot.self, from: data)
        } catch {
            throw APIError.decoding(String(describing: error))
        }
    }
}

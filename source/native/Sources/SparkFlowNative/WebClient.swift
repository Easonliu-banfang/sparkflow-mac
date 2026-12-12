import Foundation

/// 写操作走的是网页同一套 form POST：cookie + session 里的 csrf_token。
/// 后端一行都不用改，原生客户端就是个更聪明的浏览器。
actor WebClient {
    static let shared = WebClient()

    private let session: URLSession
    private var csrfToken: String?

    init() {
        let config = URLSessionConfiguration.default
        config.httpCookieStorage = .shared
        config.httpShouldSetCookies = true
        config.httpCookieAcceptPolicy = .always
        config.timeoutIntervalForRequest = 30
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        session = URLSession(configuration: config)
    }

    /// token 存在 session 里，抓一次就能一直用；过期（服务重启）时重抓。
    private func token() async throws -> String {
        if let csrfToken { return csrfToken }
        var request = URLRequest(url: Paths.baseURL)
        request.setValue("text/html", forHTTPHeaderField: "Accept")
        let (data, _) = try await session.data(for: request)
        let html = String(decoding: data, as: UTF8.self)
        guard let found = Self.extractCSRF(html) else { throw APIError.offline }
        csrfToken = found
        return found
    }

    static func extractCSRF(_ html: String) -> String? {
        guard let start = html.range(of: "name=\"csrf_token\" value=\"") else { return nil }
        let rest = html[start.upperBound...]
        guard let end = rest.firstIndex(of: "\"") else { return nil }
        return String(rest[..<end])
    }

    @discardableResult
    func post(_ path: String, _ fields: [String: String] = [:],
              timeout: TimeInterval = 30) async throws -> Data {
        try await post(path, fields.map { ($0.key, $0.value) }, timeout: timeout)
    }

    /// 多值字段（群保活的 groups、智能回复的 targets）必须保留重复 key。
    @discardableResult
    func post(_ path: String, _ fields: [(String, String)],
              timeout: TimeInterval = 30) async throws -> Data {
        var result = try await send(path, fields, token: try await token(), timeout: timeout)
        if result.0 == 403 {
            // 403 通常是 token 失效：重抓一次再试，避免用户看到莫名其妙的失败
            csrfToken = nil
            result = try await send(path, fields, token: try await token(), timeout: timeout)
        }
        guard let http = result.1 as? HTTPURLResponse else { throw APIError.offline }
        guard (200..<400).contains(http.statusCode) else { throw APIError.badStatus(http.statusCode) }
        return result.2
    }

    private func send(_ path: String, _ fields: [(String, String)], token: String,
                      timeout: TimeInterval) async throws
        -> (Int, URLResponse?, Data) {
        guard let url = URL(string: path, relativeTo: Paths.baseURL)?.absoluteURL else {
            throw APIError.offline
        }
        var body = fields
        body.append(("csrf_token", token))

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = timeout
        request.setValue("application/x-www-form-urlencoded; charset=utf-8",
                         forHTTPHeaderField: "Content-Type")
        // 让后端走 json_saved 分支（静默保存，不返回 303）
        request.setValue("XMLHttpRequest", forHTTPHeaderField: "X-Requested-With")
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        request.httpBody = Self.formEncode(body)

        let (data, response) = try await session.data(for: request)
        let code = (response as? HTTPURLResponse)?.statusCode ?? 0
        return (code, response, data)
    }

    /// 后端读的是 form，百分号编码要严格：URLQueryAllowed 不转义 & 和 =。
    static func formEncode(_ fields: [(String, String)]) -> Data {
        let allowed = CharacterSet(
            charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"
        )
        let pairs = fields.map { key, value in
            let k = key.addingPercentEncoding(withAllowedCharacters: allowed) ?? key
            let v = value.addingPercentEncoding(withAllowedCharacters: allowed) ?? value
            return "\(k)=\(v)"
        }
        return Data(pairs.joined(separator: "&").utf8)
    }

    /// 登录工作区的二维码、日志下载这类 GET 资源。
    func getData(_ path: String) async throws -> Data {
        guard let url = URL(string: path, relativeTo: Paths.baseURL)?.absoluteURL else {
            throw APIError.offline
        }
        var request = URLRequest(url: url)
        request.httpMethod = "GET"
        let (data, response) = try await session.data(for: request)
        guard let http = response as? HTTPURLResponse, (200..<300).contains(http.statusCode) else {
            throw APIError.badStatus(0)
        }
        return data
    }

    /// 登录桌面服务（18090）的 JSON 接口，和 webui 是两套。
    nonisolated static func loginAPI(_ path: String) async throws -> [String: Any] {
        let base = Paths.loginDesktopBase
        guard let url = URL(string: path, relativeTo: base)?.absoluteURL else { throw APIError.offline }
        var request = URLRequest(url: url)
        request.timeoutInterval = 8
        let (data, _) = try await URLSession.shared.data(for: request)
        return (try? JSONSerialization.jsonObject(with: data) as? [String: Any]) ?? [:]
    }
}

// MARK: - 模型连接测试

/// 用「接口地址 + 模型 + API Key」发一个最小请求（max_tokens=1），
/// 验证配置能不能通。OpenAI 兼容接口都认 /chat/completions。
enum ModelTester {
    static func test(baseURL: String, model: String, apiKey: String) async -> String {
        var url = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        url = url.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        if url.isEmpty { return "先填接口地址" }

        var endpoint = url
        if !endpoint.contains("/chat/completions") {
            endpoint += "/chat/completions"
        }
        guard let u = URL(string: endpoint) else { return "接口地址格式不对" }

        var request = URLRequest(url: u)
        request.httpMethod = "POST"
        request.timeoutInterval = 20
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !apiKey.isEmpty {
            request.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        }
        let body: [String: Any] = [
            "model": model,
            "messages": [["role": "user", "content": "ping"]],
            "max_tokens": 1,
        ]
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)

        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            if code == 200 {
                return "连接成功"
            }
            let text = String(decoding: data.prefix(220), as: UTF8.self)
                .replacingOccurrences(of: "\n", with: " ")
            return "返回 \(code)\(text.isEmpty ? "" : "：\(text)")"
        } catch {
            return "连接失败：\(error.localizedDescription)"
        }
    }

    /// 拉取 OpenAI 兼容接口的模型列表（GET {baseURL}/models）。
    static func fetchModels(baseURL: String, apiKey: String) async -> [String] {
        var url = baseURL.trimmingCharacters(in: .whitespacesAndNewlines)
        url = url.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        if url.isEmpty { return [] }

        let endpoint = url.contains("/models") ? url : url + "/models"
        guard let u = URL(string: endpoint) else { return [] }

        var request = URLRequest(url: u)
        request.timeoutInterval = 20
        if !apiKey.isEmpty {
            request.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        }
        do {
            let (data, response) = try await URLSession.shared.data(for: request)
            guard (response as? HTTPURLResponse)?.statusCode == 200 else { return [] }
            if let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any],
               let list = obj["data"] as? [[String: Any]] {
                return list.compactMap { $0["id"] as? String }
            }
            return []
        } catch {
            return []
        }
    }
}

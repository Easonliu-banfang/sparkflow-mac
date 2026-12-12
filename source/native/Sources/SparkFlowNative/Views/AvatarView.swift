import SwiftUI

// MARK: - 头像缓存

/// 会话头像 URL 来自 daemon 的 conversationAvatars（抖音 CDN）。
/// 这里缓存「名字 → 头像 URL」映射，两个页面共享；图片本身交给 URLCache 缓存。
@MainActor
final class AvatarStore: ObservableObject {
    static let shared = AvatarStore()

    @Published private(set) var avatars: [String: String] = [:]

    private init() {}

    func refresh() async {
        guard let url = URL(string: "/api/task-progress", relativeTo: Paths.baseURL)?.absoluteURL,
              let data = try? await URLSession.shared.data(from: url).0,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let daemon = root["daemon"] as? [String: Any],
              let avatars = daemon["conversationAvatars"] as? [String: String] else {
            return
        }
        if avatars != self.avatars {
            self.avatars = avatars
        }
    }

    func url(for name: String) -> URL? {
        guard let raw = avatars[name], !raw.isEmpty else { return nil }
        return URL(string: raw)
    }
}

// MARK: - 头像视图

/// 有头像图就显示头像（AsyncImage 走 URLCache 缓存），没有就用首字母彩色圆形。
struct AvatarView: View {
    let name: String
    var size: CGFloat = 32
    var highlight: Bool = false

    var body: some View {
        Group {
            if let url = AvatarStore.shared.url(for: name) {
                AsyncImage(url: url, transaction: Transaction(animation: .easeOut(duration: 0.15))) { phase in
                    switch phase {
                    case .success(let image):
                        image.resizable().scaledToFill()
                    case .failure:
                        initial
                    default:
                        initial
                    }
                }
                .frame(width: size, height: size)
                .clipShape(Circle())
            } else {
                initial
            }
        }
        .overlay(
            Circle().strokeBorder(
                highlight ? Theme.flame : Color.primary.opacity(0.06),
                lineWidth: highlight ? 2 : 1
            )
        )
    }

    private var initial: some View {
        ZStack {
            Circle().fill(avatarColor)
            Text(String(name.prefix(1)))
                .font(.system(size: size * 0.42, weight: .semibold, design: .rounded))
                .foregroundStyle(.white)
        }
        .frame(width: size, height: size)
    }

    private var avatarColor: Color {
        let sum = name.unicodeScalars.reduce(0) { $0 + Int($1.value) }
        let hue = Double(sum % 360) / 360.0
        return Color(hue: hue, saturation: 0.55, brightness: 0.80)
    }
}

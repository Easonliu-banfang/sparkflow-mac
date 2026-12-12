import SwiftUI

/// 沿用网页版「warm spark」的品牌色，但表面材质交给系统，
/// 这样深色模式、强调色、辅助功能都不用再单独适配。
enum Theme {
    static let flame = Color(red: 1.0, green: 0.353, blue: 0.122)   // #ff5a1f
    static let ember = Color(red: 1.0, green: 0.647, blue: 0.227)   // #ffa53a
    static let ok = Color(red: 0.137, green: 0.529, blue: 0.361)    // #23875c
    static let warn = Color(red: 0.651, green: 0.416, blue: 0.0)    // #a66a00
    static let bad = Color(red: 0.788, green: 0.212, blue: 0.180)   // #c9362e

    static let sparkGradient = LinearGradient(
        colors: [ember, flame],
        startPoint: .topLeading,
        endPoint: .bottomTrailing
    )
}

extension View {
    /// 统一的卡片外观：系统背景 + 极细描边 + 轻投影。
    func cardSurface(radius: CGFloat = 18, padding: CGFloat = 20) -> some View {
        self
            .padding(padding)
            .background(
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .fill(Color(nsColor: .controlBackgroundColor))
            )
            .overlay(
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .strokeBorder(Color.primary.opacity(0.06), lineWidth: 1)
            )
            .shadow(color: .black.opacity(0.05), radius: 10, y: 3)
    }
}

/// 大号数字：圆体 + 等宽，和网页的 tabular-nums 对齐。
struct MetricNumber: View {
    let value: String
    var unit: String?
    var size: CGFloat = 44

    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 6) {
            Text(value)
                .font(.system(size: size, weight: .bold, design: .rounded))
                .monospacedDigit()
                .contentTransition(.numericText())
            if let unit {
                Text(unit)
                    .font(.system(size: size * 0.4, weight: .semibold))
                    .foregroundStyle(.secondary)
            }
        }
    }
}

/// 语义化状态点，替代网页里的 status-chip。
struct StatusDot: View {
    enum Level { case ok, warn, bad, idle }

    let level: Level
    var label: String?

    var body: some View {
        HStack(spacing: 6) {
            Circle()
                .fill(color)
                .frame(width: 7, height: 7)
            if let label {
                Text(label)
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var color: Color {
        switch level {
        case .ok: return Theme.ok
        case .warn: return Theme.warn
        case .bad: return Theme.bad
        case .idle: return .secondary
        }
    }
}

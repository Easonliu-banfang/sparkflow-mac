import SwiftUI
import Combine

struct LogsView: View {
    @State private var selected = "app.log"
    @State private var lines: [String] = LocalData.logTail("app.log", lines: 400)
    @State private var follow = true
    @State private var filter = ""

    // 用 @State 持有：写成 let 的话，页面每次重建都会新建一个 publisher，
    // 计时被重置，刷新周期会漂移。
    @State private var timer = Timer.publish(every: 5, on: .main, in: .common).autoconnect()

    var body: some View {
        VStack(spacing: 0) {
            PageTitle(text: "运行日志")
            toolbar
            Divider()
            logBody
        }
        .background(Color(nsColor: .windowBackgroundColor))
        .task { reload() }
        .onReceive(timer) { _ in if follow { reload() } }
        .onChange(of: selected) { _, _ in reload() }
    }

    private var toolbar: some View {
        HStack(spacing: 12) {
            Picker("", selection: $selected) {
                ForEach(LocalData.logFiles, id: \.0) { file, title in
                    Text(title).tag(file)
                }
            }
            .labelsHidden()
            .frame(width: 150)

            HStack(spacing: 5) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
                TextField("筛选", text: $filter)
                    .textFieldStyle(.plain)
                    .font(.system(size: 12))
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .background(Capsule().fill(Color.primary.opacity(0.05)))
            .frame(width: 170)

            Spacer()

            Toggle("自动刷新", isOn: $follow)
                .toggleStyle(.switch)
                .controlSize(.mini)

            Button {
                reload()
            } label: {
                Image(systemName: "arrow.clockwise")
            }
            .buttonStyle(.borderless)

            Button {
                NSWorkspace.shared.open(Paths.logs)
            } label: {
                Image(systemName: "folder")
            }
            .buttonStyle(.borderless)
        }
        .padding(.horizontal, 18)
        .padding(.vertical, 10)
    }

    private var logBody: some View {
        ScrollViewReader { proxy in
            ScrollView {
                LazyVStack(alignment: .leading, spacing: 1) {
                    ForEach(Array(visible.enumerated()), id: \.offset) { index, line in
                        Text(line)
                            .font(.system(size: 11, design: .monospaced))
                            .foregroundStyle(color(for: line))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .id(index)
                    }
                }
                .padding(14)
            }
            .onChange(of: lines.count) { _, _ in
                guard follow, let last = visible.last else { return }
                withAnimation(.easeOut(duration: 0.15)) {
                    proxy.scrollTo(visible.count - 1, anchor: .bottom)
                }
                _ = last
            }
        }
    }

    private var visible: [String] {
        guard !filter.isEmpty else { return lines }
        return lines.filter { $0.localizedCaseInsensitiveContains(filter) }
    }

    private func color(for line: String) -> Color {
        if line.contains("ERROR") { return Theme.bad }
        if line.contains("WARNING") { return Theme.warn }
        if line.contains("[WEB_TRIGGER]") { return Theme.flame.opacity(0.85) }
        return .secondary
    }

    private func reload() {
        let fresh = LocalData.logTail(selected, lines: 400)
        if fresh != lines { lines = fresh }
    }
}

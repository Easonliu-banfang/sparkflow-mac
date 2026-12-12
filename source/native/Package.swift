// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "SparkFlowNative",
    platforms: [.macOS(.v14)],
    targets: [
        .executableTarget(
            name: "SparkFlowNative",
            path: "Sources/SparkFlowNative",
            swiftSettings: [.swiftLanguageMode(.v5)]
        )
    ]
)

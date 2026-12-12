#!/bin/bash
# 构建原生版并打包成 .app。
# 注意：必须用 SDK 26.5 —— CLT 的 27 SDK 里 @State 等 SwiftUI 属性改成了宏实现，
# 但对应的 libSwiftUIMacros.dylib 只有 Xcode 才带，CLT 下会报 plugin not found。
set -euo pipefail

BASE="$HOME/Library/Application Support/DouYinSparkFlow"
SDK="/Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk"
APP="${1:-$HOME/Applications/火花助手.app}"
LEGACY_ICON="$HOME/Applications/抖音火花助手.app/Contents/Resources/AppIcon.icns"

cd "$BASE/native"

echo "==> 编译 (SDK 26.5)"
SDKROOT="$SDK" swift build -c release --disable-sandbox

BIN="$(SDKROOT="$SDK" swift build -c release --disable-sandbox --show-bin-path)/SparkFlowNative"

echo "==> 打包 $APP"
# 不用 rm -rf：覆盖式更新，避免删除动作被安全策略拦截
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
rm -f "$APP/Contents/MacOS/SparkFlowNative.cstemp" 2>/dev/null || true
cp "$BIN" "$APP/Contents/MacOS/SparkFlowNative"

if [ -f "$LEGACY_ICON" ]; then
  cp "$LEGACY_ICON" "$APP/Contents/Resources/AppIcon.icns"
fi

cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key>
    <string>火花助手</string>
    <key>CFBundleDisplayName</key>
    <string>火花助手（原生）</string>
    <key>CFBundleExecutable</key>
    <string>SparkFlowNative</string>
    <key>CFBundleIdentifier</key>
    <string>ai.workbuddy.douyin.sparkflow.native</string>
    <key>CFBundleVersion</key>
    <string>0.1.0</string>
    <key>CFBundleShortVersionString</key>
    <string>0.1.0</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>LSMinimumSystemVersion</key>
    <string>14.0</string>
    <key>LSUIElement</key>
    <true/>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSAppTransportSecurity</key>
    <dict>
        <key>NSAllowsLocalNetworking</key>
        <true/>
        <key>NSExceptionDomains</key>
        <dict>
            <key>127.0.0.1</key>
            <dict>
                <key>NSExceptionAllowsInsecureHTTPLoads</key>
                <true/>
                <key>NSIncludesSubdomains</key>
                <true/>
            </dict>
            <key>localhost</key>
            <dict>
                <key>NSExceptionAllowsInsecureHTTPLoads</key>
                <true/>
                <key>NSIncludesSubdomains</key>
                <true/>
            </dict>
        </dict>
    </dict>
</dict>
</plist>
PLIST

codesign --force --sign - "$APP" >/dev/null 2>&1 || echo "   (未签名，本地运行通常没问题)"

echo "==> 完成：$APP"

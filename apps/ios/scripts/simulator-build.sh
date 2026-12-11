#!/usr/bin/env bash
# Builds Sift.app for the iOS Simulator straight from the sources with swiftc, actool and
# codesign: no Xcode project, so XcodeGen isn't needed. Debug configuration, like the Sift
# scheme's Debug build: Swift 6 language mode, DEBUG defined, -Onone. Output: apps/ios/build/.
#
# Usage: apps/ios/scripts/simulator-build.sh [--run] [--device <udid|name>] [--open] [-- <launch args>]
#
#   --run             also boot the simulator if needed, install the app and launch it
#   --device <x>      simulator UDID or name, e.g. "iPhone 16 Pro". Default: a booted iPhone,
#                     else iPhone 16 Pro, else the last iPhone `simctl list` shows (newest runtime)
#   --open            with --run: bring up the Simulator app too
#   -- <args>         with --run: launch arguments, e.g. -- -SiftOpenSettings
#
# Product name, versions, deployment target and display name come from project.yml; the bundle
# id and team from Config/Base.xcconfig and the optional Config/Local.xcconfig. The fixed
# Info.plist keys below mirror project.yml's `info.properties`: keep them in sync.
set -euo pipefail

IOS_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
BUILD_DIR="$IOS_DIR/build"

die() {
    echo "simulator-build: $*" >&2
    exit 1
}

usage() {
    sed -n '2,/^set -euo/p' "$0" | sed -e '$d' -e 's/^# \{0,1\}//'
}

RUN=0
OPEN=0
DEVICE=""
LAUNCH_ARGS=()
while [[ $# -gt 0 ]]; do
    case $1 in
        --run) RUN=1 ;;
        --open) OPEN=1 ;;
        --device | -d)
            [[ $# -ge 2 ]] || die "--device needs a simulator UDID or name"
            DEVICE=$2
            shift
            ;;
        --device=*) DEVICE=${1#--device=} ;;
        -h | --help)
            usage
            exit 0
            ;;
        --)
            shift
            LAUNCH_ARGS=("$@")
            break
            ;;
        *) die "unknown option '$1' (see --help)" ;;
    esac
    shift
done
if [[ $RUN -eq 0 ]] && { [[ $OPEN -eq 1 ]] || [[ ${#LAUNCH_ARGS[@]} -gt 0 ]]; }; then
    die "--open and launch arguments need --run"
fi

# ----- settings from project.yml and Config/*.xcconfig -----

# The first `key: value` in project.yml with a scalar value (no YAML parser needed for these).
yml() {
    awk -v key="$1" '$1 == key ":" && NF >= 2 { value = $2; gsub(/"/, "", value); print value; exit }' \
        "$IOS_DIR/project.yml"
}

# `KEY = value` from Config/Base.xcconfig; Config/Local.xcconfig is included last, so it wins.
xcconfig() {
    local file value=""
    for file in "$IOS_DIR/Config/Base.xcconfig" "$IOS_DIR/Config/Local.xcconfig"; do
        [[ -f $file ]] || continue
        value=$(awk -v key="$1" -v value="$value" '
            { sub(/\/\/.*/, "") }
            $0 ~ "^[ \t]*" key "[ \t]*=" { sub("^[ \t]*" key "[ \t]*=[ \t]*", ""); sub(/[ \t]+$/, ""); value = $0 }
            END { print value }' "$file")
    done
    printf '%s\n' "$value"
}

PRODUCT=$(yml PRODUCT_NAME)
DISPLAY_NAME=$(yml CFBundleDisplayName)
VERSION=$(yml MARKETING_VERSION)
BUILD_NUMBER=$(yml CURRENT_PROJECT_VERSION)
DEPLOYMENT_TARGET=$(yml deploymentTarget)
REGION=$(yml developmentLanguage)
BUNDLE_ID=$(xcconfig SIFT_BUNDLE_ID)
TEAM_ID=$(xcconfig SIFT_TEAM_ID)
for setting in PRODUCT DISPLAY_NAME VERSION BUILD_NUMBER DEPLOYMENT_TARGET REGION BUNDLE_ID; do
    [[ -n ${!setting} ]] || die "couldn't read $setting from project.yml or Config/*.xcconfig"
done

SDK=$(xcrun --sdk iphonesimulator --show-sdk-path 2>/dev/null) || die "no iOS Simulator SDK: install Xcode"
TRIPLE="$(uname -m)-apple-ios$DEPLOYMENT_TARGET-simulator"
APP="$BUILD_DIR/$PRODUCT.app"
CORE="$BUILD_DIR/SiftCore"
SWIFTC=(xcrun --sdk iphonesimulator swiftc -target "$TRIPLE" -sdk "$SDK" -swift-version 6 -D DEBUG -Onone -g)

rm -rf "${APP:?}" "${CORE:?}" "${APP:?}.dSYM"
mkdir -p "$APP" "$CORE"

# ----- 1. SiftCore (the local Swift package) as a static library + module -----

echo "==> SiftCore ($TRIPLE)"
"${SWIFTC[@]}" -parse-as-library -module-name SiftCore -D SWIFT_PACKAGE \
    -emit-module -emit-module-path "$CORE/SiftCore.swiftmodule" \
    -emit-library -static -o "$CORE/libSiftCore.a" \
    "$IOS_DIR"/SiftCore/Sources/SiftCore/*.swift

# ----- 2. The app executable, linked against SiftCore -----

# The Simulator reads entitlements from this section instead of a provisioning profile, as in
# Xcode's simulator builds. Without it the Keychain refuses the app (errSecMissingEntitlement),
# so Settings couldn't save the token.
APP_ID=${TEAM_ID:+$TEAM_ID.}$BUNDLE_ID
ENTITLEMENTS="$BUILD_DIR/$PRODUCT.app-Simulated.xcent"
cat >"$ENTITLEMENTS" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>application-identifier</key>
	<string>$APP_ID</string>
	<key>keychain-access-groups</key>
	<array>
		<string>$APP_ID</string>
	</array>
</dict>
</plist>
EOF

echo "==> $PRODUCT.app ($BUNDLE_ID $VERSION ($BUILD_NUMBER))"
SOURCES=()
while IFS= read -r -d '' source; do
    SOURCES+=("$source")
done < <(find "$IOS_DIR/Sift" -name '*.swift' -print0 | sort -z)
[[ ${#SOURCES[@]} -gt 0 ]] || die "no Swift sources under $IOS_DIR/Sift"
"${SWIFTC[@]}" -parse-as-library -module-name "$PRODUCT" \
    -I "$CORE" -L "$CORE" -lSiftCore \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __entitlements -Xlinker "$ENTITLEMENTS" \
    -emit-executable -o "$APP/$PRODUCT" "${SOURCES[@]}"
if [[ -d "$APP/$PRODUCT.dSYM" ]]; then
    mv "$APP/$PRODUCT.dSYM" "$APP.dSYM" # debug symbols stay next to the bundle, not in it
fi

# ----- 3. Asset catalog (AccentColor -> NSAccentColorName in the partial Info.plist) -----

echo "==> assets"
PARTIAL_PLIST="$BUILD_DIR/assetcatalog_generated_info.plist"
if ! xcrun actool "$IOS_DIR/Sift/Resources/Assets.xcassets" \
    --compile "$APP" --platform iphonesimulator --minimum-deployment-target "$DEPLOYMENT_TARGET" \
    --target-device iphone --app-icon AppIcon --accent-color AccentColor \
    --output-partial-info-plist "$PARTIAL_PLIST" \
    --output-format human-readable-text --notices --warnings --errors >"$BUILD_DIR/actool.log" 2>&1; then
    cat "$BUILD_DIR/actool.log" >&2
    die "actool failed"
fi
if grep -q -E 'com\.apple\.actool\.(document|compilation)\.(warnings|errors)' "$BUILD_DIR/actool.log"; then
    cat "$BUILD_DIR/actool.log" >&2
fi

# ----- 4. Info.plist: project.yml's info.properties plus the keys Xcode adds -----

PLIST="$APP/Info.plist"
cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
	<key>CFBundleDevelopmentRegion</key>
	<string>$REGION</string>
	<key>CFBundleDisplayName</key>
	<string>$DISPLAY_NAME</string>
	<key>CFBundleExecutable</key>
	<string>$PRODUCT</string>
	<key>CFBundleIdentifier</key>
	<string>$BUNDLE_ID</string>
	<key>CFBundleInfoDictionaryVersion</key>
	<string>6.0</string>
	<key>CFBundleName</key>
	<string>$PRODUCT</string>
	<key>CFBundlePackageType</key>
	<string>APPL</string>
	<key>CFBundleShortVersionString</key>
	<string>$VERSION</string>
	<key>CFBundleSupportedPlatforms</key>
	<array>
		<string>iPhoneSimulator</string>
	</array>
	<key>CFBundleVersion</key>
	<string>$BUILD_NUMBER</string>
	<key>DTPlatformName</key>
	<string>iphonesimulator</string>
	<key>ITSAppUsesNonExemptEncryption</key>
	<false/>
	<key>LSRequiresIPhoneOS</key>
	<true/>
	<key>MinimumOSVersion</key>
	<string>$DEPLOYMENT_TARGET</string>
	<key>NSAppTransportSecurity</key>
	<dict>
		<key>NSAllowsLocalNetworking</key>
		<true/>
	</dict>
	<key>UIApplicationSceneManifest</key>
	<dict>
		<key>UIApplicationSupportsMultipleScenes</key>
		<false/>
	</dict>
	<key>UIDeviceFamily</key>
	<array>
		<integer>1</integer>
	</array>
	<key>UILaunchScreen</key>
	<dict/>
	<key>UISupportedInterfaceOrientations</key>
	<array>
		<string>UIInterfaceOrientationPortrait</string>
	</array>
</dict>
</plist>
EOF
/usr/libexec/PlistBuddy -c "Merge '$PARTIAL_PLIST'" "$PLIST" >/dev/null
plutil -lint -s "$PLIST"
printf 'APPL????' >"$APP/PkgInfo"

# ----- 5. Ad-hoc signature (enough for the Simulator) -----

codesign --force --sign - --timestamp=none "$APP" 2>"$BUILD_DIR/codesign.log" || {
    cat "$BUILD_DIR/codesign.log" >&2
    die "codesign failed"
}
codesign --verify "$APP"
echo "Built $APP"

[[ $RUN -eq 1 ]] || exit 0

# ----- 6. Optional: boot, install, launch -----

# "name|udid|state" for every available simulator; newer runtimes come later.
devices() {
    xcrun simctl list devices available |
        sed -n -E 's/^[[:space:]]+(.+) \(([0-9A-Fa-f-]{36})\) \(([^)]+)\)[[:space:]]*$/\1|\2|\3/p'
}

DEVICES=$(devices)
if [[ -z $DEVICE ]]; then
    UDID=$(awk -F'|' '$1 ~ /^iPhone/ && $3 == "Booted" { print $2; exit }' <<<"$DEVICES")
    [[ -n $UDID ]] || UDID=$(awk -F'|' '$1 == "iPhone 16 Pro" { udid = $2 } END { print udid }' <<<"$DEVICES")
    [[ -n $UDID ]] || UDID=$(awk -F'|' '$1 ~ /^iPhone/ { udid = $2 } END { print udid }' <<<"$DEVICES")
    [[ -n $UDID ]] || die "no available iPhone simulator (add one in Xcode > Window > Devices and Simulators)"
else
    # A name can exist once per runtime: prefer a booted one, else the newest runtime's.
    UDID=$(awk -F'|' -v wanted="$DEVICE" '
        $1 == wanted || toupper($2) == toupper(wanted) { udid = $2; if ($3 == "Booted") booted = $2 }
        END { print (booted != "" ? booted : udid) }' <<<"$DEVICES")
    [[ -n $UDID ]] || die "no available simulator named or with UDID '$DEVICE' (see: xcrun simctl list devices available)"
fi
NAME=$(awk -F'|' -v udid="$UDID" '$2 == udid { print $1; exit }' <<<"$DEVICES")

echo "==> $NAME ($UDID)"
xcrun simctl bootstatus "$UDID" -b >/dev/null
if [[ $OPEN -eq 1 ]]; then
    # Xcode 27 replaced Simulator.app with Device Hub. Not fatal: the app still runs headless.
    open "$(dirname "$(xcode-select -p)")/Applications/DeviceHub.app" 2>/dev/null ||
        open -a Simulator --args -CurrentDeviceUDID "$UDID" 2>/dev/null ||
        open "$(xcode-select -p)/Applications/Simulator.app" --args -CurrentDeviceUDID "$UDID" 2>/dev/null ||
        echo "warning: Simulator.app not found; the app runs headless (xcrun simctl io $UDID screenshot shot.png)" >&2
fi
xcrun simctl install "$UDID" "$APP"
xcrun simctl launch --terminate-running-process "$UDID" "$BUNDLE_ID" ${LAUNCH_ARGS[@]+"${LAUNCH_ARGS[@]}"}

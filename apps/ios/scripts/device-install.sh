#!/usr/bin/env bash
# Build SIFT for a real iPhone, sign it with the team in Config/Local.xcconfig, install and launch it.
#
# Usage: apps/ios/scripts/device-install.sh [<udid|name>]
#   With no argument, uses the first connected physical iPhone.
#
# Needs: Xcode with your Apple ID added (Xcode > Settings > Accounts), Config/Local.xcconfig
# (SIFT_TEAM_ID, SIFT_BUNDLE_ID), XcodeGen, and the phone connected with Developer Mode on.
# A free Personal Team signs apps for 7 days: run this again to reinstall.
set -euo pipefail

IOS_DIR=$(cd "$(dirname "$0")/.." && pwd)
WANTED=${1:-}

die() { echo "error: $*" >&2; exit 1; }

[[ -f "$IOS_DIR/Config/Local.xcconfig" ]] ||
    die "no Config/Local.xcconfig (cp Config/Local.xcconfig.example Config/Local.xcconfig and fill in your team)"
BUNDLE_ID=$(sed -n -E 's/^SIFT_BUNDLE_ID[[:space:]]*=[[:space:]]*([^[:space:]]+).*/\1/p' "$IOS_DIR/Config/Local.xcconfig")
[[ -n $BUNDLE_ID ]] || die "SIFT_BUNDLE_ID is empty in Config/Local.xcconfig"

# "udid|name" for each connected physical device.
JSON=$(mktemp)
trap 'rm -f "$JSON"' EXIT
xcrun devicectl list devices --json-output "$JSON" >/dev/null
DEVICES=$(/usr/bin/python3 -I - "$JSON" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
for d in data.get("result", {}).get("devices", []):
    hw = d.get("hardwareProperties", {})
    conn = d.get("connectionProperties", {})
    if hw.get("reality") != "physical" or hw.get("deviceType") != "iPhone":
        continue
    if conn.get("tunnelState") == "unavailable" and conn.get("pairingState") != "paired":
        continue
    print(f'{hw.get("udid", "")}|{d.get("deviceProperties", {}).get("name", "")}')
PY
)
if [[ -n $WANTED ]]; then
    UDID=$(awk -F'|' -v w="$WANTED" '$1 == w || $2 == w { print $1; exit }' <<<"$DEVICES")
else
    UDID=$(awk -F'|' 'NF { print $1; exit }' <<<"$DEVICES")
fi
[[ -n $UDID ]] || die "no connected iPhone found (plug it in, unlock it, trust this Mac)"
NAME=$(awk -F'|' -v u="$UDID" '$1 == u { print $2; exit }' <<<"$DEVICES")
echo "==> $NAME ($UDID)"

echo "==> generate project"
(cd "$IOS_DIR" && xcodegen generate --quiet)

echo "==> build and sign"
DERIVED="$IOS_DIR/build/device"
xcodebuild -project "$IOS_DIR/Sift.xcodeproj" -scheme Sift -configuration Release \
    -destination "id=$UDID" -derivedDataPath "$DERIVED" \
    -allowProvisioningUpdates -quiet build
APP="$DERIVED/Build/Products/Release-iphoneos/Sift.app"
[[ -d $APP ]] || die "build finished but $APP is missing"

echo "==> install"
xcrun devicectl device install app --device "$UDID" "$APP" >/dev/null

echo "==> launch"
if ! xcrun devicectl device process launch --device "$UDID" "$BUNDLE_ID" >/dev/null 2>&1; then
    echo "Installed. iOS blocked the launch: on the phone open Settings > General >"
    echo "VPN & Device Management, trust your Apple ID, then open SIFT from the Home Screen."
    exit 0
fi
echo "Installed and launched. Free Personal Team: reinstall within 7 days (make ios-device)."

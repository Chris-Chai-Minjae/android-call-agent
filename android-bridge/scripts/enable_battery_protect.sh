#!/usr/bin/env bash
set -euo pipefail

SERIAL="${ADB_SERIAL:-${CALL_AGENT_ADB_SERIAL:-${FLIP4_ADB_SERIAL:-}}}"
if [[ -n "$SERIAL" && "$SERIAL" != "<YOUR_ADB_SERIAL>" ]]; then
  ADB=(adb -s "$SERIAL")
else
  ADB=(adb)
fi

read_batt_full_capacity() {
  "${ADB[@]}" shell 'su -c "cat /sys/class/power_supply/battery/batt_full_capacity"' 2>/dev/null | tr -d '\r\n'
}

print_state() {
  local label="$1"
  local full_cap
  full_cap="$(read_batt_full_capacity || echo N/A)"
  echo "=== ${label} ==="
  "${ADB[@]}" shell 'su -c "echo ro.build.version.oneui=$(getprop ro.build.version.oneui); echo protect_battery=$(settings get global protect_battery); echo battery_protection_threshold=$(settings get global battery_protection_threshold); echo battery_protection_recharge_level=$(settings get global battery_protection_recharge_level)"'
  echo "batt_full_capacity=${full_cap}"
  "${ADB[@]}" shell 'su -c "dumpsys battery"' | grep -E "level:|mProtectBatteryMode|mProtectionThreshold|mFullCapacityEnable|Adaptive Protect"
}

print_state "BEFORE"

echo "Applying battery_protection_threshold=80..."
"${ADB[@]}" shell 'su -c "settings put global battery_protection_threshold 80"'

SELECTED_MODE=""
for candidate in 1 3 4; do
  echo "Testing protect_battery=${candidate}..."
  "${ADB[@]}" shell "su -c 'settings put global protect_battery ${candidate}'"
  sleep 1

  FULL_VAL="$(read_batt_full_capacity || echo N/A)"
  DUMP_OUT="$("${ADB[@]}" shell 'su -c "dumpsys battery"' | grep -E "mProtectBatteryMode|mProtectionThreshold|mFullCapacityEnable|Adaptive Protect" || true)"
  echo "batt_full_capacity=${FULL_VAL}"
  echo "$DUMP_OUT"

  FULL_ENABLE="$(printf '%s\n' "$DUMP_OUT" | grep -E "mFullCapacityEnable:" | awk '{print $2}' | tr -d '\r' || true)"
  THRESH_VAL="$(printf '%s\n' "$DUMP_OUT" | grep -E "mProtectionThreshold:" | awk '{print $2}' | tr -d '\r' || true)"
  NOT_ADAPTIVE="$(printf '%s\n' "$DUMP_OUT" | grep -F "[Not Battery Adaptive Protect Mode]" || true)"

  if [[ "$FULL_VAL" == 80* ]] || [[ "$FULL_ENABLE" == "true" && "$THRESH_VAL" == "80" && -n "$NOT_ADAPTIVE" ]]; then
    SELECTED_MODE="$candidate"
    echo "80% battery protection engaged with protect_battery=${candidate} (batt_full_capacity=${FULL_VAL}, mFullCapacityEnable=${FULL_ENABLE})"
    break
  fi
done

print_state "AFTER"

if [[ -z "$SELECTED_MODE" ]]; then
  echo "ERROR: Could not confirm 80% hardware cap across candidates (1, 3, 4)." >&2
  exit 1
fi

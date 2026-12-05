#!/system/bin/sh
# Magisk /data/adb/service.d/ boot autostart script for rooted Samsung Android (12~14) wireless LAN bridge.
# Install on your rooted Samsung Android device:
#   adb -s <YOUR_ADB_SERIAL> push android-bridge/scripts/magisk_service_flip4_bridge.sh /data/local/tmp/
#   adb -s <YOUR_ADB_SERIAL> shell 'su -c "mv /data/local/tmp/magisk_service_flip4_bridge.sh /data/adb/service.d/99-flip4-bridge.sh && chmod 755 /data/adb/service.d/99-flip4-bridge.sh"'
#   Generate a random token into /data/local/tmp/flip4-bridge.token (chmod 600) before rebooting.

REMOTE_DEX="/data/local/tmp/flip4-bridge.dex"
TOKEN_FILE="/data/local/tmp/flip4-bridge.token"
LOG_FILE="/data/local/tmp/flip4-bridge.log"
ENV_FILE="/data/local/tmp/flip4-bridge.env"
CONTROL_PORT="18765"
AUDIO_PORT="18766"
BRIDGE_BIND_HOST=""

if [ -f "$ENV_FILE" ]; then
    . "$ENV_FILE"
fi

if [ ! -f "$REMOTE_DEX" ]; then
    echo "flip4-bridge: DEX missing at $REMOTE_DEX" >> "$LOG_FILE" 2>/dev/null || true
    exit 0
fi

# Wait for Android boot completion (up to 120s)
waited=0
while [ "$waited" -lt 120 ]; do
    if [ "$(getprop sys.boot_completed 2>/dev/null)" = "1" ]; then
        break
    fi
    sleep 2
    waited=$((waited + 2))
done

# Wait for wlan0 IPv4 address (up to 120s)
wlan_ip=""
waited=0
while [ "$waited" -lt 120 ]; do
    wlan_ip="$(ip -4 -o addr show dev wlan0 2>/dev/null | sed -n 's/.*inet \([0-9.]*\)\/.*/\1/p' | head -n 1)"
    if [ -n "$wlan_ip" ]; then
        break
    fi
    sleep 2
    waited=$((waited + 2))
done

bind_host="$BRIDGE_BIND_HOST"
if [ -z "$bind_host" ]; then
    bind_host="$wlan_ip"
fi

if [ -z "$bind_host" ]; then
    echo "flip4-bridge: wlan0 IPv4 unavailable; aborting startup" >> "$LOG_FILE" 2>/dev/null || true
    exit 1
fi

if [ "$bind_host" != "127.0.0.1" ]; then
    if [ ! -s "$TOKEN_FILE" ]; then
        echo "flip4-bridge: refusing LAN bind without non-empty $TOKEN_FILE" >> "$LOG_FILE" 2>/dev/null || true
        exit 1
    fi
    chmod 600 "$TOKEN_FILE" 2>/dev/null || true
fi

pkill -f "[c]om.flip4.bridge.Main" >/dev/null 2>&1 || true
sleep 1

if [ -s "$TOKEN_FILE" ]; then
    nohup setsid env CLASSPATH="$REMOTE_DEX" /system/bin/app_process64 /system/bin \
        com.flip4.bridge.Main \
        --bind-host "$bind_host" \
        --control-port "$CONTROL_PORT" \
        --audio-port "$AUDIO_PORT" \
        --auth-token-file "$TOKEN_FILE" \
        </dev/null >>"$LOG_FILE" 2>&1 &
else
    nohup setsid env CLASSPATH="$REMOTE_DEX" /system/bin/app_process64 /system/bin \
        com.flip4.bridge.Main \
        --bind-host "$bind_host" \
        --control-port "$CONTROL_PORT" \
        --audio-port "$AUDIO_PORT" \
        </dev/null >>"$LOG_FILE" 2>&1 &
fi

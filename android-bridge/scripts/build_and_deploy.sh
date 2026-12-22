#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
SRC_DIR="${BRIDGE_DIR}/src"
BUILD_DIR="${BRIDGE_DIR}/build"
CLASSES_DIR="${BUILD_DIR}/classes"
DEX_OUT="${BUILD_DIR}/flip4-bridge.dex"

SERIAL="${ADB_SERIAL:-${CALL_AGENT_ADB_SERIAL:-${FLIP4_ADB_SERIAL:-}}}"
ANDROID_JAR="${ANDROID_JAR:-$HOME/Library/Android/sdk/platforms/android-34/android.jar}"
D8_BIN="${D8_BIN:-$HOME/Library/Android/sdk/build-tools/34.0.0/d8}"
REMOTE_DEX="/data/local/tmp/flip4-bridge.dex"
REMOTE_LOG="/data/local/tmp/flip4-bridge.log"
CONTROL_PORT="${BRIDGE_CONTROL_PORT:-18765}"
AUDIO_PORT="${BRIDGE_AUDIO_PORT:-18766}"
BIND_HOST="${BRIDGE_BIND_HOST:-127.0.0.1}"
AUTH_TOKEN_FILE="${BRIDGE_AUTH_TOKEN_FILE:-}"

if [[ ! -f "$ANDROID_JAR" ]]; then
  echo "ERROR: android.jar not found at $ANDROID_JAR" >&2
  exit 1
fi
if [[ ! -x "$D8_BIN" ]]; then
  echo "ERROR: d8 not found at $D8_BIN" >&2
  exit 1
fi

rm -rf "$CLASSES_DIR" "$DEX_OUT" "${BUILD_DIR}/classes.dex"
mkdir -p "$CLASSES_DIR"

JAVA_FILES=()
while IFS= read -r f; do
  JAVA_FILES+=("$f")
done < <(find "$SRC_DIR" -name '*.java' | sort)

echo "Compiling ${#JAVA_FILES[@]} Java sources (source/target 11)..."
javac -source 11 -target 11 -Xlint:-options -classpath "$ANDROID_JAR" -d "$CLASSES_DIR" "${JAVA_FILES[@]}"

ANON_CLASSES="$(find "$CLASSES_DIR" -name '*$[0-9]*.class')"
if [[ -n "$ANON_CLASSES" ]]; then
  echo "ERROR: Anonymous inner classes detected (unsupported by d8):" >&2
  echo "$ANON_CLASSES" >&2
  exit 1
fi

CLASS_FILES=()
while IFS= read -r f; do
  CLASS_FILES+=("$f")
done < <(find "$CLASSES_DIR" -name '*.class' | sort)

echo "Dexing ${#CLASS_FILES[@]} class files with d8..."
"$D8_BIN" --min-api 31 --lib "$ANDROID_JAR" --output "$BUILD_DIR" "${CLASS_FILES[@]}"
mv "${BUILD_DIR}/classes.dex" "$DEX_OUT"
ls -lh "$DEX_OUT"

if [[ -n "$SERIAL" && "$SERIAL" != "<YOUR_ADB_SERIAL>" ]]; then
  ADB=(adb -s "$SERIAL")
else
  ADB=(adb)
fi
echo "Pushing DEX to ${SERIAL:-default-adb-device}:${REMOTE_DEX}..."
"${ADB[@]}" push "$DEX_OUT" "$REMOTE_DEX"

MAIN_ARGS="--bind-host ${BIND_HOST} --control-port ${CONTROL_PORT} --audio-port ${AUDIO_PORT}"
if [[ -n "$AUTH_TOKEN_FILE" ]]; then
  MAIN_ARGS="${MAIN_ARGS} --auth-token-file ${AUTH_TOKEN_FILE}"
fi

echo "Restarting on-device flip4-bridge root daemon..."
"${ADB[@]}" shell 'su -c "pkill -f \"[c]om.flip4.bridge.Main\" || true"' >/dev/null 2>&1 || true
sleep 1
"${ADB[@]}" shell "su -c 'nohup setsid env CLASSPATH=${REMOTE_DEX} /system/bin/app_process64 /system/bin com.flip4.bridge.Main ${MAIN_ARGS} </dev/null >${REMOTE_LOG} 2>&1 &'"

if [[ "$BIND_HOST" == "127.0.0.1" ]]; then
  "${ADB[@]}" forward "tcp:${CONTROL_PORT}" "tcp:${CONTROL_PORT}"
  "${ADB[@]}" forward "tcp:${AUDIO_PORT}" "tcp:${AUDIO_PORT}"
fi

HEALTH_URL="http://${BIND_HOST}:${CONTROL_PORT}/health"
BRIDGE_TOKEN=""
if [[ -n "$AUTH_TOKEN_FILE" ]]; then
  BRIDGE_TOKEN="$("${ADB[@]}" shell "su -c 'cat \"${AUTH_TOKEN_FILE}\"'" | tr -d '\r\n')"
fi

for i in $(seq 1 20); do
  if [[ -n "$BRIDGE_TOKEN" ]]; then
    if printf 'header = "Authorization: Bearer %s"\n' "$BRIDGE_TOKEN" | curl -sf -K - "$HEALTH_URL" >/dev/null 2>&1; then
      echo "flip4-bridge is up on ${BIND_HOST}:${CONTROL_PORT} (audio ${AUDIO_PORT}, auth enabled)."
      exit 0
    fi
  else
    if curl -sf "$HEALTH_URL" >/dev/null 2>&1; then
      echo "flip4-bridge is up on ${BIND_HOST}:${CONTROL_PORT} (audio ${AUDIO_PORT})."
      exit 0
    fi
  fi
  sleep 0.5
done

echo "ERROR: flip4-bridge failed to answer /health. Device log:" >&2
"${ADB[@]}" shell "cat ${REMOTE_LOG}" >&2
exit 1

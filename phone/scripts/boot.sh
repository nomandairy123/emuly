#!/usr/bin/env bash
# Boot the Android emulator inside a Codespace, wait for boot.
# Run inside codespace: bash boot.sh [cold|resume] [AVD_NAME]
# Every boot is a cold boot. The raw emulator runs with -no-snapshot, which
# skips the snapshot load and stops the snapshot save on exit.
# Measured 2026-11-09 (issue #15): after a codespace restart a snapshot load
# costs 163-201 s while a cold boot costs 108-145 s, and the save costs ~20 s
# on every stop. The Android CLI path was removed because
# `android emulator start --cold` still saved a 1.76 GB snapshot.
# The first argument is accepted for compatibility and ignored.
set -euo pipefail
# shellcheck disable=SC2034 # progress.sh reads it
PH_PRODUCER=boot
source "$(dirname "$0")/progress.sh"
source "$(dirname "$0")/env.sh"

MODE="${1:-cold}" # accepted for compatibility with POST /boot; every boot is cold
AVD_NAME="${2:-$AVD_NAME}"
LOG=/tmp/emulator.log
PORT=$EMULATOR_CONSOLE_PORT

# A cold boot starts every Google app at once on a cold disk, so some miss their
# startup limits and Android shows "isn't responding" dialogs. They recover by
# themselves; hide the dialogs so the first screen is usable (issue #15).
hide_anr_dialogs() {
  adb -s "emulator-$PORT" shell settings put global hide_error_dialogs 1 >/dev/null 2>&1 || true
}

# KVM access re-fix (resets on every codespace stop/start)
kvm_fix || exit 1

# Refuse to double-start (bracket trick so pkill via ssh can't kill itself).
# issue #15 P3: a wake can reach here while setup's early boot still runs, so join
# that boot instead of returning before Android is ready for POST /boot.
if qemu_running; then
  echo "ALREADY RUNNING. Attach with: adb connect localhost:$PORT"
  adb start-server >/dev/null 2>&1 || true
  joined=0
  # Check first, so an already booted phone returns at once. No ph_begin here: the
  # boot that owns qemu writes the boot progress records.
  # Check every second: the old 5 s step added up to 5 s to every ready time.
  for _ in $(seq 1 600); do
    if boot_completed; then
      joined=1; break
    fi
    qemu_running || { echo "EMULATOR DIED while joining. Last log:"; tail -20 "$LOG" 2>/dev/null || true; exit 1; }
    sleep 1
  done
  [ "$joined" = 1 ] || { echo "TIMEOUT: emulator did not finish booting."; exit 1; }
  hide_anr_dialogs
  echo "BOOTED (joined): adb -s emulator-$PORT"
  exit 0
fi

avd_dir="$HOME/.android/avd/${AVD_NAME}.avd"
[ -d "$avd_dir" ] || { echo "FATAL: AVD $AVD_NAME missing. Run setup.sh first."; exit 1; }

# A qemu process killed mid-snapshot leaves a lock behind. The next start then
# fails with: FATAL | A snapshot operation for '<avd>' is pending and timeout
# has expired. No qemu runs at this point (checked above), so every lock is stale.
mapfile -t stale_locks < <(
  find "$avd_dir" -maxdepth 3 -type f -name '*.lock' 2>/dev/null
  if [ -f "$avd_dir.lock" ]; then echo "$avd_dir.lock"; fi
)
if [ "${#stale_locks[@]}" -gt 0 ]; then
  echo "removing stale emulator locks: ${stale_locks[*]}"
  rm -f -- "${stale_locks[@]}"
fi

# Screen preset from the server (lib/shared/device-presets.ts), written by setup as device.env.
# Every boot is cold, so a config.ini edit here takes effect now. A missing device.env (a phone
# set up by an old server) gets the generic 720x1440 screen, not the 320x640 avdmanager default.
DEVICE_ENV="$HOME/emuly/device.env"
# shellcheck disable=SC1090
[ ! -f "$DEVICE_ENV" ] || source "$DEVICE_ENV"
# An old server wrote empty sizes for "generic": those also get 720x1440.
if [ -z "${EMULY_LCD_WIDTH:-}" ]; then
  EMULY_PRESET=generic EMULY_DEVICE="" EMULY_LCD_WIDTH=720 EMULY_LCD_HEIGHT=1440 EMULY_LCD_DENSITY=320
fi
cfg="$avd_dir/config.ini"
if [ -f "$cfg" ]; then
  # set_cfg (env.sh) for this one file. Self-contained: lib/shared/device-presets.test.ts runs this block alone.
  cfg_set() { sed -i "/^$1[ ]*=/d" "$cfg"; echo "$1=$2" >> "$cfg"; }
  cfg_set hw.lcd.width "$EMULY_LCD_WIDTH"
  cfg_set hw.lcd.height "$EMULY_LCD_HEIGHT"
  cfg_set hw.lcd.density "$EMULY_LCD_DENSITY"
  # A phone moved to a preset without a device id must not keep the old one.
  if [ -n "${EMULY_DEVICE:-}" ]; then cfg_set hw.device.name "$EMULY_DEVICE"; else sed -i '/^hw.device.name[ ]*=/d' "$cfg"; fi
  echo "preset: ${EMULY_PRESET:-generic} ${EMULY_LCD_WIDTH}x${EMULY_LCD_HEIGHT} ${EMULY_LCD_DENSITY}dpi"
fi

# 2 guest cores: cold boot 68 s -> 35 s and no startup ANRs (1 core before).
# 4 guest cores gave no further boot gain and left less CPU for SwiftShader and the encoder.
# 3 cores (tested 2026-12-01, 23 boots) saved under 1 s of boot but made scrolling pauses ~3x longer
# while the host was busy. Revisit only if the host CPU budget or the video pipeline changes.
if [ -f "$avd_dir/config.ini" ]; then
  set_cfg "$avd_dir/config.ini" hw.cpu.ncore 2
fi

# 8 GB guest RAM. avdmanager writes hw.ramSize=96M, and the emulator then gives Android ~3.8 GB.
# Measured 2026-11-15 on standardLinux32gb (16 GB host), 2560x1600, 2 cores, warm disk:
#   default: boot 32.9 s, Android free 2000 MB, 4 app kills, qemu 4519 MB, host free 10279 MB
#   8192:    boot 33.0 s, Android free 5938 MB, 0 app kills, qemu 4671 MB, host free 10097 MB
# The boot time does not change; the gain is that apps the user opens stay in memory.
# The host pays only for pages Android uses, so the cost at boot is ~150 MB.
if [ -f "$avd_dir/config.ini" ]; then
  set_cfg "$avd_dir/config.ini" hw.ramSize 8192
fi

ph_begin adb_init
adb start-server >/dev/null 2>&1 || true
ph_end

# --- Raw emulator with verified headless flags (suite must stay explicit) ---
# No -no-audio: scrcpy captures Android's audio output inside the guest, so the phone needs an
# audio device. The host has no sound card; the emulator logs "Could not init 'pa' audio driver"
# and boots normally (2026-11-18: cold boot 51.5 s). With -no-audio, scrcpy sends only silence.
# Keep SwiftShader. On Bright Fox (2026-12-01, emulator 37.3.10, 2 guest cores,
# Auto stream), SwANGLE showed the first picture sooner in all four cold-boot pairs
# (median 36.7 s -> 31.4 s). Icons appeared sooner in only two pairs, and the median
# wait from picture to icons grew from 12.7 s to 16.8 s. The median 95th-percentile
# scrolling frame gap grew from 168 ms to 231 ms, with longer gaps in three pairs.
flags=(-no-window -no-boot-anim -gpu swiftshader -no-metrics
       -feature -Vulkan -camera-back virtualscene -camera-front emulated -port "$PORT"
       -no-snapshot)
# -no-snapshot skips the load AND stops the save on exit. The save is the 2.5 GB
# ram.bin write that made every stop take ~20 s and every wake load it again.
# Writable system (docs/writable-system-plan.md): off unless the runner wrote system.env
# (POST /system/writable). Separate from device.env, so setup never turns it off.
SYSTEM_ENV="$HOME/emuly/system.env"
EMULY_WRITABLE_SYSTEM=0
# shellcheck disable=SC1090
[ ! -f "$SYSTEM_ENV" ] || source "$SYSTEM_ENV"
if [ "$EMULY_WRITABLE_SYSTEM" = "1" ]; then
  flags+=(-writable-system)
  echo "system: writable"
fi
if [ "$MODE" = "resume" ]; then
  echo "note: resume requested; every boot is cold (issue #15)"
fi

# Egress: every guest TCP connection goes through the local proxy
# (phone/scripts/proxy8080.py on 127.0.0.1:8080, reached by the guest as
# 10.0.2.2:8080). The runner gateway (egress.mjs on 127.0.0.1:8792) is not used:
# it never starts (phone/runner/ws.cjs is missing), so the phone had no internet.
# Proxy down = no internet for the phone (fail closed). It never goes direct.
# Start the proxy here if nothing is listening on 127.0.0.1:8080 yet, so a
# fresh Codespace (or a restarted one) boots the phone with internet.
PROXY_PORT=8080
PROXY_URL="http://127.0.0.1:$PROXY_PORT"
proxy_listening() { (exec 3<> /dev/tcp/127.0.0.1/$PROXY_PORT) 2>/dev/null; }
proxy_up() { [ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 -x "$PROXY_URL" https://example.com)" = "200" ]; }
if ! proxy_listening; then
  echo "Starting local egress proxy on 127.0.0.1:$PROXY_PORT ..."
  setsid nohup python3 "$(cd "$(dirname "$0")" && pwd)/proxy8080.py" > /tmp/proxy8080.log 2>&1 < /dev/null &
  for _ in $(seq 1 30); do
    proxy_up && break
    sleep 1
  done
  proxy_up || { echo "ERROR: local egress proxy did not come up on 127.0.0.1:$PROXY_PORT (see /tmp/proxy8080.log)"; exit 1; }
fi
echo "Local egress proxy is up on 127.0.0.1:$PROXY_PORT."
flags+=(-http-proxy "http://10.0.2.2:8080")
# DNS goes to egress-dns.mjs on 127.0.0.77:53 (127.0.0.53 is systemd-resolved). Port 53 needs
# a copy of node with cap_net_bind_service. If that fails, DNS stays on the codespace resolver.
source "$(dirname "$0")/node-path.sh"
node53=/tmp/emuly-node53
if [ ! -x "$node53" ] && command -v node >/dev/null; then
  cp "$(command -v node)" "$node53" && sudo -n setcap cap_net_bind_service=+ep "$node53" 2>/dev/null || rm -f "$node53"
fi
if [ -x "$node53" ] && ! pgrep -f "emuly-node53 .*egress-dns.mj[s]" >/dev/null; then
  setsid nohup "$node53" "$(cd "$(dirname "$0")/../runner" && pwd)/egress-dns.mjs" >/tmp/emuly-dns.log 2>&1 </dev/null &
  for _ in $(seq 1 20); do grep -q "emuly dns on" /tmp/emuly-dns.log 2>/dev/null && break; sleep 0.1; done
fi
if pgrep -f "emuly-node53 .*egress-dns.mj[s]" >/dev/null; then
  flags+=(-dns-server 8.8.8.8)
else
  echo "note: egress dns did not start; the phone uses the codespace resolver"
fi

# Keep the previous boot's log so a bad boot can be compared with the last one.
mv -f "$LOG" "$LOG.cli" 2>/dev/null || true
# Phase code stays "fallback_boot": diagnostics map it to bootMethod=raw_fallback.
ph_begin fallback_boot
# The log reader's shell sends its own output to /dev/null first. Before, that shell kept boot.sh's
# stdout open, so the runner's POST /boot waited the full 10 min timeout after Android was ready.
setsid "$SDK_DIR/emulator/emulator" -avd "$AVD_NAME" "${flags[@]}" \
  > >(exec >/dev/null 2>&1; exec nohup setsid python3 "$(dirname "$0")/bounded-log.py" "$LOG") 2>&1 </dev/null &
EMU_PID=$!
ph_end
echo "emulator started pid=$EMU_PID avd=$AVD_NAME mode=cold port=$PORT"

booted=0
ph_begin boot_completed
for _ in $(seq 1 600); do
  sleep 1
  if boot_completed; then
    booted=1; break
  fi
  kill -0 "$EMU_PID" 2>/dev/null || { echo "EMULATOR DIED. Last log:"; tail -20 "$LOG"; exit 1; }
done
[ "$booted" = 1 ] || { echo "TIMEOUT: no boot in 10 min. Last log:"; tail -20 "$LOG"; exit 1; }
ph_end

# Writable system: -writable-system only allows a remount. `remount` turns off verity and sets up
# the overlay; the first time it asks for a reboot. Agents cannot do this (the adb proxy refuses
# remount and reboot, and `su 0 mount -o remount,rw` fails under verity), so boot does it here.
if [ "$EMULY_WRITABLE_SYSTEM" = "1" ]; then
  out=$(timeout 120 adb -s "emulator-$PORT" shell su 0 remount 2>&1 || true)
  if printf '%s' "$out" | grep -qi "reboot"; then
    echo "system: verity off, rebooting once"
    adb -s "emulator-$PORT" shell su 0 reboot >/dev/null 2>&1 || true
    # Wait for the old boot to end, then for the new one.
    for _ in $(seq 1 60); do boot_completed || break; sleep 1; done
    booted=0
    for _ in $(seq 1 600); do
      sleep 1
      if boot_completed; then booted=1; break; fi
      kill -0 "$EMU_PID" 2>/dev/null || { echo "EMULATOR DIED after the remount reboot. Last log:"; tail -20 "$LOG"; exit 1; }
    done
    [ "$booted" = 1 ] || { echo "TIMEOUT: no boot in 10 min after the remount reboot."; exit 1; }
    out=$(timeout 120 adb -s "emulator-$PORT" shell su 0 remount 2>&1 || true)
  fi
  if printf '%s' "$out" | grep -q "Remount succeeded"; then echo "system: /system is writable"
  else echo "system: remount failed: $(printf '%s' "$out" | tail -1)"; fi
fi

hide_anr_dialogs
echo "BOOTED (cold): adb -s emulator-$PORT"
adb -s "emulator-$PORT" shell getprop ro.build.version.release | sed 's/^/android=/'

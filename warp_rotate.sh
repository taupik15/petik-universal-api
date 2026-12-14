#!/bin/sh
# Petik v1.20: rotasi identitas Cloudflare WARP (IP keluar YouTube) tanpa biaya.
# Make-before-break: tunnel baru dibuat dan diverifikasi dulu di port cadangan,
# baru ditukar di pool.txt, lalu tunnel lama dimatikan setelah masa tenggang
# supaya unduhan yang sedang jalan tidak terputus.
#
# Dua pemicu:
#   1. Terjadwal : satu slot bergiliran tiap WARP_ROTATE_INTERVAL_SECONDS, hanya bila
#                  ada aktivitas YouTube dalam 2x interval terakhir (hemat registrasi).
#   2. Reaktif   : app.py membuat file rotate-<port> saat tunnel kena bot-check/429;
#                  slot itu diganti segera (jeda minimal WARP_ROTATE_MIN_GAP_SECONDS).
set -u

ROOT="${WARP_STATE_DIR:-/tmp/warp}"
POOL="$ROOT/pool.txt"
BASE="${WARP_SOCKS_PORT:-40000}"
SIZE="${WARP_POOL_SIZE:-2}"
INTERVAL="${WARP_ROTATE_INTERVAL_SECONDS:-600}"
MIN_GAP="${WARP_ROTATE_MIN_GAP_SECONDS:-120}"
GRACE="${WARP_ROTATE_GRACE_SECONDS:-90}"
SPARE_OFFSET=100
STATUS="$ROOT/rotate-status.json"
TICK="${WARP_ROTATE_TICK_SECONDS:-10}"

num() { case "$1" in ''|*[!0-9]*) echo "$2" ;; *) echo "$1" ;; esac; }
INTERVAL="$(num "$INTERVAL" 600)"; MIN_GAP="$(num "$MIN_GAP" 120)"; GRACE="$(num "$GRACE" 90)"
SIZE="$(num "$SIZE" 2)"; BASE="$(num "$BASE" 40000)"; TICK="$(num "$TICK" 10)"
[ "$INTERVAL" -lt 180 ] && INTERVAL=180
[ "$MIN_GAP" -lt 30 ] && MIN_GAP=30
[ "$TICK" -lt 1 ] && TICK=1

ROTATIONS=0
FAILURES=0
LAST_OK=0
LAST_FAIL=0
NEXT_SLOT=0

now() { date +%s; }
log() { echo "[Petik WARP-rotate] $*"; }

write_status() {
  tmp="$STATUS.tmp"
  printf '{"enabled":true,"intervalSeconds":%s,"minGapSeconds":%s,"graceSeconds":%s,"rotations":%s,"failures":%s,"lastRotationEpoch":%s,"lastFailureEpoch":%s}\n' \
    "$INTERVAL" "$MIN_GAP" "$GRACE" "$ROTATIONS" "$FAILURES" "$LAST_OK" "$LAST_FAIL" > "$tmp" 2>/dev/null && mv "$tmp" "$STATUS" 2>/dev/null
}

# state/<slot>: baris "port dir"
state_file() { echo "$ROOT/slot-$1.state"; }

slot_port() {
  f="$(state_file "$1")"
  if [ -s "$f" ]; then cut -d' ' -f1 "$f"; else echo $((BASE + $1)); fi
}
slot_dir() {
  f="$(state_file "$1")"
  if [ -s "$f" ]; then cut -d' ' -f2- "$f"; else echo "$ROOT/$1"; fi
}

pool_lock() {
  lock_dir="$ROOT/.pool.lock"
  tries=0
  while ! mkdir "$lock_dir" 2>/dev/null; do
    tries=$((tries + 1))
    if [ "$tries" -ge 50 ]; then
      l_age=$(( $(now) - $(stat -c %Y "$lock_dir" 2>/dev/null || echo 0) ))
      if [ "$l_age" -ge 30 ]; then
        rmdir "$lock_dir" 2>/dev/null || rm -rf "$lock_dir" 2>/dev/null || true
      fi
      tries=0
    fi
    sleep 0.2 2>/dev/null || sleep 1
  done
}

pool_unlock() {
  rmdir "$ROOT/.pool.lock" 2>/dev/null || true
}

cap_log() {
  f="$1"
  [ -f "$f" ] || return 0
  sz="$(wc -c < "$f" 2>/dev/null || echo 0)"
  if [ "$sz" -gt 65536 ]; then
    tail -n 200 "$f" > "$f.tmp.$$" 2>/dev/null && mv "$f.tmp.$$" "$f" 2>/dev/null || rm -f "$f.tmp.$$"
  fi
}

pool_replace_or_add() {
  # $1 = URL lama, $2 = URL baru
  pool_lock
  tmp="$POOL.rot.$$"
  rc=0
  if [ -f "$POOL" ] && grep -qxF "$1" "$POOL" 2>/dev/null; then
    sed "s#^$1\$#$2#" "$POOL" > "$tmp" || rc=1
  else
    { [ -f "$POOL" ] && cat "$POOL"; echo "$2"; } > "$tmp" || rc=1
  fi
  if [ "$rc" -eq 0 ]; then
    mv "$tmp" "$POOL" || rc=1
  else
    rm -f "$tmp"
  fi
  pool_unlock
  return "$rc"
}

start_new_tunnel() {
  # $1 = dir baru, $2 = port baru. Return 0 bila tunnel terverifikasi warp=on.
  d="$1"; p="$2"
  rm -rf "$d"; mkdir -p "$d" || return 1
  (
    cd "$d" || exit 1
    n=0
    while [ "$n" -lt 3 ] && [ ! -s wgcf-account.toml ]; do
      wgcf register --accept-tos >>"/tmp/petik-wgcf-rot.log" 2>&1 || sleep $((4 + n * 4))
      n=$((n + 1))
    done
    [ -s wgcf-account.toml ] || exit 1
    wgcf generate >>"/tmp/petik-wgcf-rot.log" 2>&1 || exit 1
    [ -s wgcf-profile.conf ] || exit 1
    { cat wgcf-profile.conf; printf '\n[Socks5]\nBindAddress = 127.0.0.1:%s\n' "$p"; } > wireproxy.conf
    GOMEMLIMIT="${WARP_GOMEMLIMIT:-24MiB}" GOGC=50 wireproxy -c wireproxy.conf >"/tmp/petik-wireproxy-rot-$p.log" 2>&1 &
    echo $! > wireproxy.pid
    i=0
    while [ "$i" -lt 15 ]; do
      trace="$(curl -fsS --max-time 6 --socks5-hostname "127.0.0.1:${p}" https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null || true)"
      if printf '%s' "$trace" | grep -Eq '^warp=(on|plus)'; then
        echo "$(printf '%s' "$trace" | sed -n 's/^ip=//p' | head -n 1)" > egress.txt
        exit 0
      fi
      i=$((i + 1)); sleep 1
    done
    kill "$(cat wireproxy.pid 2>/dev/null)" 2>/dev/null
    exit 1
  )
}

stop_tunnel_later() {
  # $1 = dir lama. Matikan setelah masa tenggang, di latar belakang.
  old="$1"
  (
    sleep "$GRACE"
    pid="$(cat "$old/wireproxy.pid" 2>/dev/null || true)"
    [ -n "$pid" ] && kill "$pid" 2>/dev/null
    rm -rf "$old"
  ) &
}

rotate_slot() {
  slot="$1"; reason="$2"
  # Slot 0 memakai akun WARP+ buatan pengguna bila WGCF_ACCOUNT_TOML_B64 diisi: jangan dibuang.
  if [ "$slot" = "0" ] && [ -n "${WGCF_ACCOUNT_TOML_B64:-}" ]; then
    log "slot 0 dilewati (memakai WGCF_ACCOUNT_TOML_B64)"
    return 0
  fi
  old_port="$(slot_port "$slot")"
  old_dir="$(slot_dir "$slot")"
  home_port=$((BASE + slot))
  if [ "$old_port" = "$home_port" ]; then new_port=$((home_port + SPARE_OFFSET)); else new_port=$home_port; fi
  cap_log "/tmp/petik-wgcf-rot.log"
  cap_log "/tmp/petik-warp-rotate.log"
  cap_log "/tmp/petik-wireproxy-rot-${old_port}.log"
  new_dir="$ROOT/$slot-g$(now)"
  log "rotasi slot $slot ($reason): port $old_port -> $new_port"
  if start_new_tunnel "$new_dir" "$new_port"; then
    if pool_replace_or_add "socks5h://127.0.0.1:${old_port}" "socks5h://127.0.0.1:${new_port}"; then
      echo "$new_port $new_dir" > "$(state_file "$slot")"
      ROTATIONS=$((ROTATIONS + 1)); LAST_OK="$(now)"
      stop_tunnel_later "$old_dir"
      log "slot $slot siap (egress $(cat "$new_dir/egress.txt" 2>/dev/null))"
      return 0
    fi
    kill "$(cat "$new_dir/wireproxy.pid" 2>/dev/null)" 2>/dev/null; rm -rf "$new_dir"
  else
    kill "$(cat "$new_dir/wireproxy.pid" 2>/dev/null)" 2>/dev/null; rm -rf "$new_dir"
  fi
  FAILURES=$((FAILURES + 1)); LAST_FAIL="$(now)"
  log "slot $slot gagal diganti; tunnel lama tetap dipakai"
  return 1
}

file_age() {
  # umur file dalam detik; 999999 bila tidak ada
  [ -e "$1" ] || { echo 999999; return; }
  m="$(stat -c %Y "$1" 2>/dev/null || echo 0)"
  echo $(( $(now) - m ))
}

slot_last_rotate() {
  f="$ROOT/slot-$1.last_rotate"
  if [ -s "$f" ]; then num "$(cat "$f" 2>/dev/null)" 0; else echo 0; fi
}

set_slot_last_rotate() {
  echo "$2" > "$ROOT/slot-$1.last_rotate" 2>/dev/null || true
}

[ "$SIZE" -lt 1 ] && SIZE=1
log "aktif: interval ${INTERVAL}s, jeda minimal per-slot ${MIN_GAP}s, tenggang ${GRACE}s, slot ${SIZE}"
write_status
# Beri waktu singkat bagi tunnel awal di start.sh selesai bergabung ke pool.
sleep "${WARP_ROTATE_INITIAL_DELAY_SECONDS:-20}"
LAST_SCHEDULED="$(now)"

while :; do
  sleep "$TICK"
  t="$(now)"
  did=0
  # 1) reaktif: tunnel yang baru kena blokir (jeda MIN_GAP dilacak per-slot)
  s=0
  while [ "$s" -lt "$SIZE" ]; do
    port="$(slot_port "$s")"
    flag="$ROOT/rotate-$port"
    if [ -e "$flag" ]; then
      last_slot="$(slot_last_rotate "$s")"
      if [ $((t - last_slot)) -ge "$MIN_GAP" ]; then
        rm -f "$flag"
        rotate_slot "$s" "diblokir YouTube"
        set_slot_last_rotate "$s" "$(now)"
        did=1
        write_status
      fi
    fi
    s=$((s + 1))
  done
  [ "$did" = "1" ] && continue
  # 2) terjadwal: hanya bila YouTube dipakai belakangan ini dan slot terkait sudah lewat MIN_GAP
  if [ $((t - LAST_SCHEDULED)) -ge "$INTERVAL" ]; then
    LAST_SCHEDULED="$t"
    if [ "$(file_age "$ROOT/active")" -le $((INTERVAL * 2)) ]; then
      last_slot="$(slot_last_rotate "$NEXT_SLOT")"
      if [ $((t - last_slot)) -ge "$MIN_GAP" ]; then
        rotate_slot "$NEXT_SLOT" "terjadwal"
        set_slot_last_rotate "$NEXT_SLOT" "$(now)"
        write_status
      fi
      NEXT_SLOT=$(( (NEXT_SLOT + 1) % SIZE ))
    fi
  fi
done

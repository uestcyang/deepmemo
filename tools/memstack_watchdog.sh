#!/bin/bash
# memstack_watchdog — keeps the memory stack's `systemd --user` units alive.
#
# Why this exists, given systemd already has Restart= and `enable`:
#   enable              only covers boot
#   Restart=on-failure  only covers crashes
#   neither covers      "somebody ran `systemctl stop` and never started it again"
# That third case is the one that actually bit us: a clean stop of the embedding
# service left every write returning 503 for about two hours - no crash, no
# failed unit, nothing red anywhere. This script closes that hole.
#
# Install as a cron job or a systemd timer, e.g. every 5 minutes:
#   */5 * * * * /path/to/memstack_watchdog.sh
#
# Config (all optional):
#   MEMSTACK_UNITS          space-separated `systemd --user` units to keep up
#   MEMSTACK_OPTIONAL       subset of UNITS that may be skipped under pressure
#   MEMSTACK_LOG            log file
#   MEMSTACK_YIELD          marker file; if present, OPTIONAL units are not
#                           started (a higher-priority job wants the RAM back)
#   MEMSTACK_MIN_AVAIL_KB   don't start an OPTIONAL unit below this MemAvailable,
#                           so a restart can't trigger an OOM cascade
set -u

UNITS=${MEMSTACK_UNITS:-"qdrant deepmemo embedding"}
OPTIONAL=${MEMSTACK_OPTIONAL:-""}
LOG=${MEMSTACK_LOG:-"$HOME/.deepmemo/watchdog.log"}
YIELD=${MEMSTACK_YIELD:-"/tmp/memstack_yield"}
MIN_AVAIL_KB=${MEMSTACK_MIN_AVAIL_KB:-12582912}   # 12 GiB

mkdir -p "$(dirname "$LOG")"
ts() { date '+%F %T'; }

is_optional() {
  case " $OPTIONAL " in *" $1 "*) return 0 ;; *) return 1 ;; esac
}

for u in $UNITS; do
  st=$(systemctl --user is-active "$u" 2>&1)
  [ "$st" = "active" ] && continue
  # "activating" is a healthy transient state. Restarting here would kill a unit
  # in the middle of loading a model - always let it finish.
  [ "$st" = "activating" ] && { echo "$(ts) $u activating, waiting" >>"$LOG"; continue; }

  if is_optional "$u"; then
    if [ -f "$YIELD" ]; then
      echo "$(ts) $u down but $YIELD present (yield), skip" >>"$LOG"; continue
    fi
    avail_kb=$(awk '/MemAvailable/{print $2}' /proc/meminfo 2>/dev/null || echo 0)
    if [ "${avail_kb:-0}" -lt "$MIN_AVAIL_KB" ]; then
      echo "$(ts) $u down, MemAvailable=${avail_kb}kB < ${MIN_AVAIL_KB}kB, skip (OOM guard)" >>"$LOG"
      continue
    fi
  fi

  echo "$(ts) $u state=$st -> starting" >>"$LOG"
  if systemctl --user start "$u" 2>>"$LOG"; then
    echo "$(ts) $u started ok" >>"$LOG"
  else
    echo "$(ts) $u START FAILED (see journalctl --user -u $u)" >>"$LOG"
    touch /tmp/memstack_watchdog_alert
  fi
done

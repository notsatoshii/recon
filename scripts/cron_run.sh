#!/usr/bin/env bash
#
# cron_run.sh -- cron entry point for the daily brief.
#
# Root's crontab (times are KST, the droplet's zone):
#   0 5 * * * /bin/bash /home/recon/recon-v2/scripts/cron_run.sh
#
# cron runs lines with /bin/sh, which has no `source`; the v1 lines failed on that silently.
# This launcher loads the env file itself, takes a lock so two runs never overlap, logs to
# logs/cron.log, and sends ONE Telegram message when the run fails, no brief lands, or the brief was not
# delivered (run.json delivery.telegram false on an untagged run with Telegram on).
# Pipeline: the Python orchestrator (recon/orchestrator.py, Phase B) since 2026-10-04, after two
# live validation runs. If it does not finish (no fresh run.json: record, the last phase, writes it after
# deliver), it is retried once with --resume (only the failed phase and the ones after it run again). The bash pipeline (run_recon.sh) runs on the same
# day's package only when the orchestrator produced no takes, and only after the orchestrator's memory
# snapshot is put back (orchestrator.py --restore-state), so bash never writes a second memory and state
# entry for the day. Tagged runs (--run-id) never fall back to bash: run_recon.sh writes briefs/<today>.
# RECON_PIPELINE=bash in the env file goes back to bash only.
# The debate: RECON_DEBATE=1 in the env file runs Phase D (docs/v2/phase-d-debate-upgrade.md: Delphi round,
# cross-exam on resolvable indicators, judge, pre-mortem), on since 2026-10-18 after 4 replays and 1 tagged live run
# passed. Its production gate is the calibration gate (brier_report.py -> config/questions/calibration.json), not the
# Phase C spread probe. Unset or 0 here means off (default below); c runs the old Phase C debate.
# A tagged run (--run-id) leaves RECON_DEBATE unset so the orchestrator's tagged default (debate on) applies, and its
# brief is looked for in briefs/<run-id>/.
# Arguments go to the pipeline. --no-telegram (validation runs) also silences the alert.
#
set -uo pipefail

RECON_HOME="${RECON_HOME:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"; export RECON_HOME
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin${PATH:+:$PATH}"
export HOME="${HOME:-/root}"
mkdir -p "$RECON_HOME/logs"
exec >>"$RECON_HOME/logs/cron.log" 2>&1

# Env file discovery: same order as run_recon.sh
for _f in "${RECON_ENV:-}" "$RECON_HOME/.recon.env" "$RECON_HOME/../.recon.env" "$HOME/.recon.env" /home/recon/.recon.env; do
    [ -n "$_f" ] && [ -f "$_f" ] && { set -a; source "$_f"; set +a; break; }
done

stamp() { date '+%Y-%m-%d %H:%M:%S'; }
quiet=0
RUN_ID=""
prev=""
RESUME_ARGS=()
skip_next=0
for a in "$@"; do
    [ "$a" = "--no-telegram" ] && quiet=1
    [ "$prev" = "--run-id" ] && RUN_ID="$a"
    case "$a" in --run-id=*) RUN_ID="${a#--run-id=}" ;; esac
    # the --resume retry drops --from-phase / --resume (mutually exclusive with it)
    if [ "$skip_next" = 1 ]; then skip_next=0
    elif [ "$a" = "--from-phase" ]; then skip_next=1
    elif [ "$a" != "--resume" ] && [ "${a#--from-phase=}" = "$a" ]; then RESUME_ARGS+=("$a")
    fi
    prev="$a"
done

# Debate switch (see above): the env file sets RECON_DEBATE=1 (Phase D, on since 2026-10-18).
# A tagged run leaves it unset: an explicit 0 would override the orchestrator's tagged default (debate on).
if [ -n "$RUN_ID" ]; then
    unset RECON_DEBATE
else
    export RECON_DEBATE="${RECON_DEBATE:-0}"
fi

alert() {
    echo "[$(stamp)] ALERT: $1"
    if [ "$quiet" = 1 ]; then echo "[$(stamp)] (alert not sent: --no-telegram)"; return; fi
    if [ -z "${RECON_TELEGRAM_TOKEN:-}" ] || [ -z "${RECON_TELEGRAM_CHAT_ID:-}" ]; then
        echo "[$(stamp)] (alert not sent: Telegram not configured)"; return
    fi
    # The token stays in the environment, never on a command line.
    python3 - "$1" <<'PY'
import json, os, sys, urllib.request
data = json.dumps({"chat_id": os.environ["RECON_TELEGRAM_CHAT_ID"], "text": sys.argv[1][:3500]}).encode()
req = urllib.request.Request(
    "https://api.telegram.org/bot" + os.environ["RECON_TELEGRAM_TOKEN"] + "/sendMessage",
    data=data, headers={"Content-Type": "application/json"})
try:
    urllib.request.urlopen(req, timeout=15)
except Exception as e:
    print(f"telegram alert failed: {type(e).__name__}")
PY
}

exec 9>"$RECON_HOME/logs/.cron_run.lock"
if ! flock -n 9; then
    echo "[$(stamp)] another RECON run holds the lock; not starting a second one"
    exit 0
fi

# A full disk stopped every run from 2026-12-07 to 12-27. Check before starting, so the message says why.
free_mb=$(df -Pm "$RECON_HOME" | awk 'NR==2 {print $4}')
if [ "${free_mb:-0}" -lt "${RECON_MIN_FREE_MB:-1024}" ]; then
    alert "RECON did not run: the server disk is full (${free_mb:-0} MB free). Space must be cleared first."
    exit 1
fi

TODAY=$(date +%Y-%m-%d)
RUN="${RUN_ID:-$TODAY}"
BRIEF="$RECON_HOME/briefs/$RUN/07_daily_brief.md"
DAY_LOG="$RECON_HOME/logs/$RUN.log"
started=$(date +%s)
PIPELINE="${RECON_PIPELINE:-orchestrator}"
echo "[$(stamp)] cron_run: start $PIPELINE (run $RUN, debate ${RECON_DEBATE:-tagged default}) $*"

brief_landed() {
    [ -f "$BRIEF" ] && [ "$(stat -c %Y "$BRIEF")" -ge "$started" ] && head -c 400 "$BRIEF" | grep -q '^# RECON DAILY BRIEF'
}
# The orchestrator writes 07_daily_brief.md inside its synthesis phase, before checks, deliver (Telegram,
# archive, knowledge DB) and record. A run that dies after synthesis has a fresh brief that was never sent,
# so for the orchestrator success is run.json (written by record, the last phase, after deliver) newer than
# the start; --resume then redoes only checks / deliver / record. The bash pipeline keeps brief_landed.
RUN_JSON="$RECON_HOME/briefs/$RUN/run.json"
orch_done() {
    brief_landed && [ -f "$RUN_JSON" ] && [ "$(stat -c %Y "$RUN_JSON")" -ge "$started" ]
}

if [ "$PIPELINE" = "bash" ]; then
    timeout --kill-after=120 3h /bin/bash "$RECON_HOME/scripts/run_recon.sh" "$@"; rc=$?
else
    timeout --kill-after=120 2h python3 "$RECON_HOME/recon/orchestrator.py" "$@"; rc=$?
    # First fallback: one --resume of the orchestrator, which redoes only the failed phase and those after it
    # (a brief written by synthesis but never delivered or recorded counts as not done: orch_done)
    if ! orch_done; then
        if brief_landed; then why_retry="brief written but run not finished (deliver or record missing)"; else why_retry="no brief"; fi
        echo "[$(stamp)] orchestrator exit $rc, $why_retry: retrying once with --resume"
        timeout --kill-after=120 1h python3 "$RECON_HOME/recon/orchestrator.py" "${RESUME_ARGS[@]}" --resume; rc=$?
    fi
    # Last fallback: the bash pipeline, only when the orchestrator produced no takes (a v1 run is ~61 calls),
    # never for a tagged run, and only after the orchestrator's memory snapshot is put back
    if ! orch_done; then
        if [ -n "$RUN_ID" ]; then
            echo "[$(stamp)] orchestrator --resume exit $rc, run not finished for tagged run $RUN_ID: no bash fallback"
        elif [ -f "$RECON_HOME/briefs/$RUN/phases/takes.json" ]; then
            echo "[$(stamp)] orchestrator --resume exit $rc, run not finished, but takes exist: no bash fallback (it would redo ~61 calls)"
        else
            echo "[$(stamp)] orchestrator --resume exit $rc, no takes: restoring memory, then run_recon.sh --skip-collect"
            python3 "$RECON_HOME/recon/orchestrator.py" "${RESUME_ARGS[@]}" --restore-state || echo "[$(stamp)] --restore-state failed (exit $?)"
            # The bash pipeline writes agent memory even when every AI call failed (2026-12-29 and 30: error text and
            # empty lessons in the memory files). Keep a copy and put it back when no brief lands.
            keep=$(mktemp -d) && cp -a "$RECON_HOME/config/agent_memory" "$RECON_HOME/config/agent_state" "$keep/" 2>/dev/null
            timeout --kill-after=120 2h /bin/bash "$RECON_HOME/scripts/run_recon.sh" --skip-collect "$@"; rc=$?
            used_bash=1
            if ! brief_landed && [ -d "$keep/agent_memory" ] && [ -d "$keep/agent_state" ]; then
                cp -a "$keep/agent_memory/." "$RECON_HOME/config/agent_memory/"
                cp -a "$keep/agent_state/." "$RECON_HOME/config/agent_state/"
                echo "[$(stamp)] no brief from the bash pipeline: agent memory and state put back"
            fi
            [ -n "$keep" ] && rm -rf "$keep"
        fi
    fi
fi

landed=0
if [ "$PIPELINE" = "bash" ] || [ "${used_bash:-0}" = 1 ]; then
    brief_landed && landed=1
else
    orch_done && landed=1
fi

mins=$(( ($(date +%s) - started) / 60 ))
if [ "$rc" -ne 0 ] || [ "$landed" -ne 1 ]; then
    why="exit $rc"; [ "$rc" -eq 124 ] && why="timed out"
    [ "$rc" -eq 0 ] && why="no brief was written"
    [ "$landed" -ne 1 ] && brief_landed && why="$why; a brief was written but the run did not finish (deliver or record), so it may not have been sent"
    last=$(grep -v '^\s*$' "$DAY_LOG" 2>/dev/null | tail -n 4 | cut -c1-200)
    alert "RECON daily brief failed on $TODAY ($why, ${mins} min). Last log lines:
$last
Log: $DAY_LOG"
    exit 1
fi

echo "[$(stamp)] cron_run: brief landed in ${mins} min ($(wc -w < "$BRIEF") words)"
# Delivery: an orchestrator run that finished but did not send every Telegram chunk records delivery.telegram
# false (status 'partial'). On an untagged run with Telegram on, that brief never reached the chat: alert.
undelivered=0
if [ "$PIPELINE" != "bash" ] && [ "${used_bash:-0}" != 1 ] && [ -z "$RUN_ID" ] && [ "$quiet" != 1 ] \
   && [ -n "${RECON_TELEGRAM_TOKEN:-}" ] && [ -n "${RECON_TELEGRAM_CHAT_ID:-}" ] \
   && python3 -c 'import json, sys; d = json.load(open(sys.argv[1], encoding="utf-8")).get("delivery") or {}; sys.exit(0 if d.get("telegram") is False else 1)' "$RUN_JSON" 2>/dev/null; then
    undelivered=1
    alert "RECON daily brief for $TODAY was written but Telegram delivery failed or was partial (run.json delivery.telegram false). Brief: $BRIEF
Log: $DAY_LOG"
fi
# One message when a social feed goes down and one when it is back, not one a day.
if [ -z "$RUN_ID" ]; then
    for feed in twitter reddit; do
        mark="$RECON_HOME/logs/.feed_down_$feed"
        if head -c 600 "$RECON_HOME/data-sources/$feed/latest.md" 2>/dev/null | grep -q "SOURCE UNAVAILABLE"; then
            [ -f "$mark" ] || { alert "RECON: the $feed feed is down. $(sed -n '/SOURCE UNAVAILABLE/{n;p;q}' "$RECON_HOME/data-sources/$feed/latest.md" | cut -c1-300)"; touch "$mark"; }
        elif [ -f "$mark" ]; then
            rm -f "$mark"; alert "RECON: the $feed feed is back."
        fi
    done
fi
# Run record for the RUBRIC recon page (read-only on the run files; failure is not fatal)
python3 "$RECON_HOME/recon/export.py" >/dev/null 2>&1 || echo "[$(stamp)] export.py failed (non-fatal)"
[ "$undelivered" = 1 ] && exit 1
exit 0

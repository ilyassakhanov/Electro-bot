#!/usr/bin/env bash
# Load test the bot against mock.py in the "loadtest" namespace.
#
#   KUBECONFIG=<file> loadtest/run.sh --context <name> <results-dir>
#   KUBECONFIG=<file> loadtest/run.sh --context <name> cleanup
#
# <name> is the current context (or its cluster) and must contain electro-loadtest.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(dirname "$HERE")
NS=loadtest
# The chart names resources after the release and labels them accordingly
BOT=deploy/my-app-electro
SELENIUM=deploy/my-app-electro-selenium
BOT_LABEL=app.kubernetes.io/name=electro
SELENIUM_LABEL=app.kubernetes.io/name=my-app-electro-selenium

die() { echo "run.sh: $*" >&2; exit 1; }
usage() { die "usage: KUBECONFIG=<file> run.sh --context <name> (<results-dir> | cleanup)"; }
log() { echo "[$(date +%H:%M:%S)] $*"; }

# macOS has no timeout(1): t SECONDS command...
t() {
    python3 -I -c '
import subprocess, sys
try:
    sys.exit(subprocess.call(sys.argv[2:], timeout=float(sys.argv[1])))
except subprocess.TimeoutExpired:
    sys.exit("timed out after %ss: %s" % (sys.argv[1], " ".join(sys.argv[2:])))
' "$@"
}

[ $# -eq 3 ] && [ "$1" = --context ] || usage
expected=$2
action=$3
case $expected in
    *electro-loadtest*) ;;
    *) die "refusing: '$expected' does not contain electro-loadtest" ;;
esac
[ -n "${KUBECONFIG:-}" ] || die "refusing: set KUBECONFIG explicitly"
[ -f "$KUBECONFIG" ] || die "refusing: KUBECONFIG is not a file: $KUBECONFIG"
context=$(t 20 kubectl config current-context)
cluster=$(t 20 kubectl config view --minify -o 'jsonpath={.contexts[0].context.cluster}')
[ "$expected" = "$context" ] || [ "$expected" = "$cluster" ] ||
    die "refusing: current context '$context' (cluster '$cluster') is not '$expected'"

# k SECONDS kubectl-args...: always on the checked context
k() {
    local secs=$1
    shift
    t "$secs" kubectl --context "$context" "$@"
}
kn() {
    local secs=$1
    shift
    k "$secs" -n "$NS" "$@"
}

if [ "$action" = cleanup ]; then
    k 330 delete namespace "$NS" --ignore-not-found --wait=true --timeout=300s
    exit 0
fi

results=$action
mkdir -p "$results/image"
tmp=$(mktemp -d)
top_pid=
deployed=

# Logs of the current and, after a restart, the previous containers
save_logs() { # path-prefix
    local pair name target
    for pair in "bot=$BOT" "selenium=$SELENIUM"; do
        name=${pair%%=*}
        target=${pair#*=}
        kn 20 logs "$target" --tail=2000 >"$1$name.log" 2>&1 || true
        kn 20 logs "$target" --previous --tail=2000 >"$1$name.previous.log" 2>/dev/null ||
            rm -f "$1$name.previous.log"
    done
}

# Runs on every exit once something is deployed. No Secrets: only pods are described.
collect_final() {
    log "collecting logs"
    kn 20 get events --sort-by=.lastTimestamp >"$results/events.txt" 2>&1
    {
        kn 20 get pods -o wide
        kn 20 describe pods
    } >"$results/pods.txt" 2>&1
    save_logs "$results/"
}

finish() {
    local rc=$?
    set +e
    if [ -n "$top_pid" ]; then kill "$top_pid" 2>/dev/null; fi
    if [ -n "$deployed" ]; then collect_final; fi
    rm -rf "$tmp"
    exit "$rc"
}
trap finish EXIT

configmap() { # name --from-file...
    local name=$1
    shift
    kn 60 create configmap "$name" "$@" --dry-run=client -o yaml | kn 60 apply -f -
}

# --show-only so that the chart's Secret is never rendered: the dummy one is in manifests.yaml
render() { # template file
    t 60 helm template my-app "$REPO/charts/my-app" --namespace "$NS" \
        --set config.botname=loadtest_bot --show-only "templates/$1"
}

rollout() { kn 620 rollout status "$1" --timeout=600s; }

wait_polling() {
    local rc=0
    kn 200 exec deploy/mock -- python /mock/mock.py wait-polling --timeout 180 || rc=$?
    if [ "$rc" -ne 0 ]; then
        log "the bot did not start polling the mock (exit $rc), see the bot log in $results"
    fi
    return "$rc"
}

wait_selenium() {
    kn 150 exec session-driver -- python -c '
import json, time, urllib.request
end = time.time() + 120
while time.time() < end:
    try:
        with urllib.request.urlopen("http://selenium:4444/status", timeout=5) as r:
            if json.load(r)["value"]["ready"]:
                raise SystemExit(0)
    except OSError:
        pass
    time.sleep(2)
raise SystemExit("selenium is not ready")
'
}

restart_selenium() {
    log "restarting Selenium"
    kn 60 rollout restart "$SELENIUM" &&
        rollout "$SELENIUM" &&
        wait_selenium
}

restart_bot() {
    log "restarting the bot"
    kn 60 rollout restart "$BOT" &&
        rollout "$BOT" &&
        wait_polling
}

# Restart count and cgroup counters of the bot and Selenium
snapshot() { # path-prefix
    local pair name target label
    for pair in "electro=$BOT_LABEL=$BOT" "selenium=$SELENIUM_LABEL=$SELENIUM"; do
        name=${pair%%=*}
        target=${pair##*=}
        label=${pair#*=}
        label=${label%=*}
        {
            kn 30 get pods -l "$label" -o 'jsonpath={range .items[*]}{"podinfo "}{.metadata.name}{" "}{.status.containerStatuses[0].restartCount}{" "}{.status.containerStatuses[0].lastState.terminated.reason}{"\n"}{end}'
            # shellcheck disable=SC2016 # expanded in the container
            kn 30 exec "$target" -- sh -c 'echo "pod $(hostname)"; cd /sys/fs/cgroup && grep . memory.current memory.peak memory.events cpu.stat'
        } >"$1.$name" 2>&1 || true
    done
}

# Pod state after a scenario, taken before anything is restarted. Best effort.
collect() { # scenario
    local out=$results/$1.state.txt name
    save_logs "$results/$1."
    snapshot "$tmp/after"
    {
        echo "## added by this scenario"
        for name in electro selenium; do
            t 30 python3 -I "$HERE/counters.py" "$name" "$tmp/before.$name" "$tmp/after.$name"
        done
        echo "## pods: name, restarts, last termination reason"
        kn 30 get pods -o 'jsonpath={range .items[*]}{.metadata.name}{" "}{.status.containerStatuses[*].restartCount}{" "}{.status.containerStatuses[*].lastState.terminated.reason}{"\n"}{end}'
        for name in electro selenium; do
            echo "## $name raw (cumulative since container start, so is memory.peak)"
            cat "$tmp/after.$name"
        done
        echo "## selenium status"
        kn 30 exec session-driver -- python -c 'import urllib.request
print(urllib.request.urlopen("http://selenium:4444/status", timeout=10).read().decode())'
    } >"$out" 2>&1 || true
    if grep -Eq 'oom_kill=[1-9]' "$out"; then
        log "$1: OOM kill seen, see $out"
    fi
}

scenario() { # name messages rate timeout
    local name=$1 n=$2 rate=$3 limit=$4 rc=0
    log "$name: $n message(s), rate $rate/s (0 = at once)"
    snapshot "$tmp/before"
    kn $((limit + 60)) exec deploy/mock -- python /mock/mock.py drive \
        --n "$n" --rate "$rate" --timeout "$limit" >"$results/$name.json" || rc=$?
    cat "$results/$name.json"
    collect "$name"
    if [ "$rc" -ne 0 ]; then
        log "$name: not all messages were answered (exit $rc)"
        # before any restart, or the new bot is handed the unacknowledged updates
        kn 30 exec deploy/mock -- python /mock/mock.py reset || die "could not reset the mock"
        # bot first: the old one could open a session on the new Selenium, then be killed
        restart_bot || die "the bot did not come back"
        restart_selenium || die "Selenium did not come back"
    elif ! grep -q '"errors": 0,' "$results/$name.json"; then
        # a failed scrape leaks its Selenium session (no driver.quit())
        log "$name: error replies"
        restart_selenium || die "Selenium did not come back"
    fi
    return "$rc"
}

clear_cache() { kn 60 exec "$BOT" -- rm -f /app/data/times.json; }

sessions() { # parallel
    local name=sessions-$1 rc=0
    log "$name"
    snapshot "$tmp/before"
    kn 500 exec session-driver -- python /code/sessions.py "$1" >"$results/$name.json" || rc=$?
    cat "$results/$name.json"
    collect "$name"
    if [ "$rc" -ne 0 ] || ! grep -q '"errors": \[\]' "$results/$name.json"; then
        log "$name: failed sessions"
        restart_selenium || die "Selenium did not come back"
    fi
}

log "preparing namespace $NS"
# the session driver runs the image the chart gives the bot
render my-app.yaml >"$tmp/bot.yaml"
image=$(sed -n 's/^ *image: "\{0,1\}\(ilyassakhanov\/[^"]*\)"\{0,1\}$/\1/p' "$tmp/bot.yaml")
[ -n "$image" ] || die "cannot find the bot image in the rendered chart"
sed "s|BOT_IMAGE|$image|" "$HERE/manifests.yaml" >"$tmp/manifests.yaml"
render config.yaml >"$tmp/config.yaml"

k 60 create namespace "$NS" --dry-run=client -o yaml | k 60 apply -f -
configmap mock-code --from-file="$HERE/mock.py"
configmap bot-code --from-file="$REPO/containers/app/telega.py" \
    --from-file="$REPO/containers/app/webbot.py" --from-file="$HERE/sessions.py"
kn 150 delete pod session-driver --ignore-not-found --wait=true --timeout=120s
deployed=yes
k 60 apply -f "$tmp/manifests.yaml"
kn 60 apply -f "$tmp/config.yaml"
kn 620 wait --for=condition=Ready pod/session-driver --timeout=600s

log "comparing the image's code with git HEAD"
: >"$results/image-vs-head.diff"
for file in telega.py webbot.py; do
    kn 60 exec session-driver -- cat "/app/$file" >"$results/image/$file"
    t 30 git -C "$REPO" show "HEAD:containers/app/$file" >"$tmp/$file"
    diff -u --label "HEAD/$file" --label "image/$file" "$tmp/$file" "$results/image/$file" \
        >>"$results/image-vs-head.diff" || true
done
if [ -s "$results/image-vs-head.diff" ]; then
    log "WARNING: the image differs from git HEAD, see $results/image-vs-head.diff"
    log "the test runs the repo's working tree code, not the image's"
else
    log "the image matches git HEAD"
fi

log "deploying the bot and Selenium from the chart"
render app-storage.yaml >"$tmp/storage.yaml"
render selenium.yml >"$tmp/selenium.yaml"
kn 60 apply -f "$tmp/storage.yaml"
kn 60 apply -f "$tmp/selenium.yaml"
k 60 patch --local -f "$tmp/bot.yaml" \
    --patch-file "$HERE/bot-patch.yaml" -o yaml >"$tmp/bot-patched.yaml"
# never start a bot that would talk to the real Telegram or PRE
has_env() { grep -A1 -E "name: $1\$" "$tmp/bot-patched.yaml" | grep -E "value: $2\$" >/dev/null; }
if ! has_env TELEGRAM_BASE_URL http://mock:8080/bot || ! has_env PRE_URL http://mock:8080/pre/login; then
    die "refusing to apply the bot: the mock URLs are missing from the patched manifest"
fi
kn 60 apply -f "$tmp/bot-patched.yaml"
# pick up changed ConfigMaps on a rerun (subPath mounts never update)
kn 60 rollout restart deploy/mock
rollout deploy/mock
restart_selenium
# parallel sessions beyond this only queue
kn 30 exec session-driver -- python -c '
import json, urllib.request
with urllib.request.urlopen("http://selenium:4444/status", timeout=10) as r:
    print(sum(node["maxSessions"] for node in json.load(r)["value"]["nodes"]))
' >"$results/selenium-max-sessions.txt" || log "could not read maxSessions"
restart_bot

(
    while true; do
        date '+## %H:%M:%S'
        kn 20 top pod --containers || true
        k 20 top node || true
        sleep 10
    done
) >"$results/top.txt" 2>&1 &
top_pid=$!

clear_cache
scenario smoke 1 0 180 || die "smoke test failed, stopping; see $results"
# an error reply counts as a reply, so check that the scrape itself worked
grep -q '"errors": 0,' "$results/smoke.json" ||
    die "smoke: the bot replied with an error, stopping; see $results"
kn 60 exec "$BOT" -- test -f /app/data/times.json ||
    die "smoke: /app/data/times.json was not written, stopping; see $results"

# about 15 s of load each; the timeout includes draining the backlog
for rate in 1 5 20 50; do
    scenario "cached-$rate" $((rate * 15)) "$rate" 180 || true
done

for i in 1 2 3; do
    clear_cache
    scenario "cold-$i" 1 0 120 || true
done

clear_cache
scenario burst 50 0 180 || true

for parallel in 1 2 4; do
    sessions "$parallel"
done

t 30 python3 -I - "$results" <<'PY' | tee "$results/summary.txt"
import glob, json, os, sys
fmt = '{:<12}{:>8}{:>9}{:>12}{:>9}{:>8}{:>9}{:>9}{:>9}{:>8}'
print(fmt.format('scenario', 'sent', 'replied', 'unanswered', 'drained', 'errors',
                 'p50 s', 'p95 s', 'max s', 'msg/s'))
for path in sorted(glob.glob(os.path.join(sys.argv[1], '*.json')), key=os.path.getmtime):
    name = os.path.basename(path)[:-5]
    try:
        with open(path) as f:
            r = json.load(f)
    except ValueError:
        print(name, 'no result')
        continue
    if 'parallel' in r:
        print('{}: {}/{} ok, seconds {}'.format(name, r['ok'], r['parallel'], r['seconds']))
        continue
    # percentiles cover answered messages only
    bound = '' if r['drained'] else '>='
    times = ['-' if r[key] is None else bound + str(round(r[key], 2))
             for key in ('p50', 'p95', 'max')]
    rate = r['replies_per_s']
    print(fmt.format(name, r['sent'], r['replied'], r['sent'] - r['replied'],
                     'yes' if r['drained'] else 'no', r['errors'], *times,
                     '-' if rate is None else round(rate, 2)))
try:
    with open(os.path.join(sys.argv[1], 'selenium-max-sessions.txt')) as f:
        print('selenium maxSessions:', f.read().strip() or 'unknown')
except OSError:
    print('selenium maxSessions: unknown')
PY
log "done: $results"
log "remove the namespace with: run.sh --context $expected cleanup"

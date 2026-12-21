#!/usr/bin/env bash
# Entry point for the OPM image. The first word picks what to run; anything else is run as given.
#
#   holds                 the review page on 0.0.0.0:8765 inside the container
#                         (compose publishes it on 127.0.0.1 only)
#   meter [ARGS]          real/real_meter.py, pointed at $OLLAMA_URL and $OPM_HOLDS_URL;
#                         your own --url or --holds-url win, because argparse keeps the last one
#   fourway [ARGS]        real/fourway.py (the four-way test), pointed at $OLLAMA_URL
#   bench [MB,...]        real_meter.py --bench (default 10,100), no model needed
#   test [NAMES]          every test_*.py in real/ and claude_hook/, or the ones named; no model
#   sim [ARGS]            sim/chores_run.py (default --backend mock); --base-url defaults to $OLLAMA_URL
#   selfcheck             checks that bubblewrap can build its sandbox here, and that Ollama
#                         and the review page answer
#   help                  this text
set -euo pipefail
cd /opt/opm/real

OLLAMA_URL="${OLLAMA_URL:-http://host.docker.internal:11434}"
OPM_HOLDS_URL="${OPM_HOLDS_URL:-http://holds:8765}"

bwrap_ok() {
    # The same flags the meter uses (real_meter.bwrap_cmd), on a throwaway folder.
    local d; d="$(mktemp -d)"
    if bwrap --ro-bind /usr /usr --ro-bind /bin /bin --ro-bind /lib /lib \
             $( [ -e /lib64 ] && echo --ro-bind /lib64 /lib64 ) --ro-bind /etc /etc \
             --bind "$d" /work --chdir /work --dev /dev --proc /proc --tmpfs /tmp \
             --unshare-all --die-with-parent bash -c 'echo hi > f && cat f' >/tmp/bwrap.out 2>&1; then
        rm -rf "$d"; return 0
    fi
    rm -rf "$d"; return 1
}

need_bwrap() {
    if ! bwrap_ok; then
        echo "bubblewrap cannot build its sandbox in this container:" >&2
        sed 's/^/  /' /tmp/bwrap.out >&2
        echo "Run 'docker compose run --rm meter selfcheck' for what to change. OPM will not run" >&2
        echo "commands without its sandbox." >&2
        exit 2
    fi
}

results_ok() {
    # $1: the results folder as the container sees it, $2: the same folder in the repo
    if [ -w "$1" ]; then return 0; fi
    echo "OPM can't write its results to $2 (owned by user $(stat -c %u "$1"), but the container" >&2
    echo "runs as user $(id -u)). Docker makes that folder as root when it doesn't exist yet." >&2
    echo "Fix it on your machine, in the repo's main folder:" >&2
    echo '    sudo chown -R $(id -u):$(id -g) real/results sim/results' >&2
    echo "If id -u on your machine isn't $(id -u), rebuild the image as your user too:" >&2
    echo '    OPM_UID=$(id -u) OPM_GID=$(id -g) docker compose build' >&2
    return 1
}

cmd="${1:-help}"; [ $# -gt 0 ] && shift
case "$cmd" in
  holds)
    exec python3 -m uvicorn holds:app --host 0.0.0.0 --port "${HOLD_PORT:-8765}" --log-level warning ;;
  meter)
    need_bwrap
    results_ok /opt/opm/real/results real/results || exit 2
    exec python3 real_meter.py --url "$OLLAMA_URL" --holds-url "$OPM_HOLDS_URL" "$@" ;;
  fourway)
    need_bwrap
    results_ok /opt/opm/real/results real/results || exit 2
    exec python3 fourway.py --url "$OLLAMA_URL" "$@" ;;
  bench)
    need_bwrap
    exec python3 real_meter.py --bench "${1:-10,100}" ;;
  test)
    # Every test_*.py in real/ and claude_hook/ (the hook folder, where it exists), or only the
    # names given: docker compose run --rm meter test test_bypasses test_loops
    need_bwrap
    cd /opt/opm
    if [ $# -gt 0 ]; then
        files=()
        for n in "$@"; do
            n="${n%.py}"; f=""
            for d in real claude_hook; do [ -f "$d/$n.py" ] && { f="$d/$n.py"; break; }; done
            [ -n "$f" ] || { echo "no test named $n in real/ or claude_hook/" >&2; exit 2; }
            files+=("$f")
        done
    else
        shopt -s nullglob; files=(real/test_*.py claude_hook/test_*.py); shopt -u nullglob
    fi
    failed=()
    for f in "${files[@]}"; do
        echo; echo "===== $f"
        if grep -q '^import pytest\|^from pytest\|^    import pytest' "$f"; then
            (cd "$(dirname "$f")" && python3 -m pytest -q "$(basename "$f")") || failed+=("$f")
        else
            (cd "$(dirname "$f")" && python3 "$(basename "$f")") || failed+=("$f")
        fi
    done
    echo; echo "===== ${#files[@]} test files, ${#failed[@]} failed${failed:+: ${failed[*]}}"
    [ ${#failed[@]} -eq 0 ] ;;
  sim)
    results_ok /opt/opm/sim/results sim/results || exit 2
    cd /opt/opm/sim
    case " $* " in *" --backend "*) ;; *) set -- --backend mock "$@" ;; esac
    case " $* " in *" --base-url "*) ;; *) set -- --base-url "$OLLAMA_URL" "$@" ;; esac
    exec python3 chores_run.py "$@" ;;
  selfcheck)
    rc=0
    if bwrap_ok; then
        echo "ok    bubblewrap sandbox (user, mount, pid, net, ipc and uts namespaces)"
    else
        rc=1
        echo "FAIL  bubblewrap sandbox:"; sed 's/^/        /' /tmp/bwrap.out
        echo "      The meter needs to create namespaces inside the container. compose.yaml already"
        echo "      sets security_opt (seccomp profile docker/seccomp-bwrap.json, apparmor and"
        echo "      systempaths unconfined). If you started the container another way, use the same"
        echo "      options. On Ubuntu 23.10+ hosts, also see docs/DOCKER.md (AppArmor and user namespaces)."
    fi
    if results_ok /opt/opm/real/results real/results 2>/dev/null && results_ok /opt/opm/sim/results sim/results 2>/dev/null; then
        echo "ok    results folders real/results and sim/results are writable"
    else
        rc=1
        echo "FAIL  results folders:"
        { results_ok /opt/opm/real/results real/results && results_ok /opt/opm/sim/results sim/results; } 2>&1 | sed 's/^/        /' || true
    fi
    if python3 -c "import requests,sys; requests.get(sys.argv[1] + '/api/tags', timeout=3).raise_for_status()" "$OLLAMA_URL" 2>/dev/null; then
        echo "ok    Ollama at $OLLAMA_URL"
    else
        echo "--    Ollama not reachable at $OLLAMA_URL (needed for model runs, not for tests or bench)"
    fi
    if python3 -c "import requests,sys; requests.get(sys.argv[1] + '/api/holds', timeout=3).raise_for_status()" "$OPM_HOLDS_URL" 2>/dev/null; then
        echo "ok    review page at $OPM_HOLDS_URL"
    else
        echo "--    review page not reachable at $OPM_HOLDS_URL (needed for --conditions human; start it with docker compose up -d)"
    fi
    exit $rc ;;
  help|-h|--help)
    awk 'NR>1 && !/^#/{exit} NR>1{sub(/^# ?/,""); print}' "$0" ;;
  *)
    exec "$cmd" "$@" ;;
esac

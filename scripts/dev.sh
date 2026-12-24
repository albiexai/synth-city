#!/bin/bash
# Development server startup script
# Starts both backend and frontend in development mode

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
PROJECT_ROOT="$(cd "$PROJECT_ROOT" && pwd -P)"
BACKEND_DIR="$PROJECT_ROOT/backend"
FRONTEND_DIR="$PROJECT_ROOT/frontend"
BACKEND_PORT=8000
FRONTEND_PORT=5173

ACTION="start"
HOST=""

usage() {
    cat <<EOF
Usage: $0 [start|stop|restart] [--host <host>]

Commands:
  start           Start backend and frontend dev servers (default)
  stop            Stop Albiex Synth City dev servers for this checkout
  restart         Stop then start the dev servers

Options:
  --host <host>   Bind both backend and frontend to the given host (e.g. 0.0.0.0)
  -h, --help      Show this help message
EOF
}

if [[ $# -gt 0 && "$1" != -* ]]; then
    ACTION="$1"
    shift
fi

while [[ $# -gt 0 ]]; do
    case "$1" in
        --host)
            if [ -z "${2:-}" ]; then
                echo "Error: --host requires a value."
                usage
                exit 1
            fi
            HOST="$2"
            shift 2
            ;;
        --host=*)
            HOST="${1#*=}"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1"
            usage
            exit 1
            ;;
    esac
done

case "$ACTION" in
    start|stop|restart)
        ;;
    *)
        echo "Unknown command: $ACTION"
        usage
        exit 1
        ;;
esac

BACKEND_PID=""
FRONTEND_PID=""
CLEANED_UP=0

is_project_process() {
    local pid="$1"
    local command cwd
    command="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"

    case "$command" in
        *"$BACKEND_DIR/venv/"*|*"$FRONTEND_DIR/node_modules/"*|*"$PROJECT_ROOT"*)
            return 0
            ;;
    esac

    case "$cwd" in
        "$PROJECT_ROOT"|"$PROJECT_ROOT"/*)
            return 0
            ;;
    esac

    return 1
}

listeners_on_port() {
    local port="$1"
    if command -v lsof >/dev/null 2>&1; then
        lsof -tiTCP:"$port" -sTCP:LISTEN -n -P 2>/dev/null || true
    fi
}

collect_dev_server_pids() {
    {
        pgrep -f "$BACKEND_DIR/venv/bin/uvicorn app.main:app" 2>/dev/null || true
        pgrep -f "npm run dev" 2>/dev/null || true
        pgrep -f "$FRONTEND_DIR/node_modules/.bin/vite" 2>/dev/null || true
        listeners_on_port "$BACKEND_PORT"
        listeners_on_port "$FRONTEND_PORT"
    } | while read -r pid; do
        [ -n "$pid" ] || continue
        if is_project_process "$pid"; then
            echo "$pid"
        fi
    done | sort -u
}

collect_process_tree() {
    local pid="$1"
    local child
    [ -n "$pid" ] || return 0
    ps -p "$pid" >/dev/null 2>&1 || return 0
    echo "$pid"
    for child in $(pgrep -P "$pid" 2>/dev/null || true); do
        collect_process_tree "$child"
    done
}

# Kill a process and its entire descendant tree
kill_tree() {
    local pid="$1"
    local pids
    [ -z "$pid" ] && return 0
    pids="$(collect_process_tree "$pid" | sort -rn | tr '\n' ' ')"
    [ -n "$pids" ] || return 0
    kill -TERM $pids 2>/dev/null || true
    # Give them a moment, then force-kill anything left
    sleep 1
    kill -KILL $pids 2>/dev/null || true
}

cleanup() {
    [ "$CLEANED_UP" -eq 1 ] && return
    CLEANED_UP=1
    echo ""
    echo "Shutting down servers..."
    kill_tree "$BACKEND_PID"
    kill_tree "$FRONTEND_PID"
    wait 2>/dev/null || true
}

stop_servers() {
    local quiet="${1:-}"
    local pids
    pids="$(collect_dev_server_pids)"

    if [ -z "$pids" ]; then
        [ "$quiet" = "quiet" ] || echo "No Albiex Synth City dev servers found for this checkout."
        return 0
    fi

    [ "$quiet" = "quiet" ] || echo "Stopping Albiex Synth City dev servers..."
    for pid in $pids; do
        kill_tree "$pid"
    done
    [ "$quiet" = "quiet" ] || echo "Stopped Albiex Synth City dev servers."
}

ensure_port_available() {
    local port="$1"
    local label="$2"
    local pid

    for pid in $(listeners_on_port "$port"); do
        if ! is_project_process "$pid"; then
            echo "Error: $label port $port is already in use by another process:"
            ps -p "$pid" -o pid=,command= 2>/dev/null || true
            exit 1
        fi
    done
}

wait_for_backend() {
    local host="$1"
    local url="http://${host}:${BACKEND_PORT}/health" # answers without a credential, also with sign-in on
    local attempts=60

    if ! command -v curl >/dev/null 2>&1; then
        echo "curl not found; waiting briefly for backend startup..."
        sleep 2
        return 0
    fi

    echo "Waiting for backend readiness..."
    for _ in $(seq 1 "$attempts"); do
        if curl -fsS --max-time 1 "$url" >/dev/null 2>&1; then
            echo "Backend is ready."
            return 0
        fi
        if ! kill -0 "$BACKEND_PID" 2>/dev/null; then
            echo "Error: backend process exited before becoming ready."
            exit 1
        fi
        sleep 0.5
    done

    echo "Error: backend did not become ready at $url"
    exit 1
}

auth_status() {
    curl -fsS --max-time 2 "http://$1:$2/api/v1/auth/status" 2>/dev/null || true
}

instance_id_in() {
    [[ "$1" =~ \"instance_id\":\ *\"([0-9a-f-]{36})\" ]] && echo "${BASH_REMATCH[1]}"
}

# Who listens on the web port: none, vite, other or unknown.
# /proc shows the listeners of every user. lsof hides those of other users.
web_port_owner() {
    local listeners sockets pid inode
    if [ ! -r /proc/net/tcp ]; then
        echo unknown
        return
    fi
    listeners="$(cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk -v port="$(printf ':%04X' "$FRONTEND_PORT")" \
        '$4 == "0A" && substr($2, length($2) - 4) == port { print $10 }')"
    if [ -z "$listeners" ]; then
        echo none
        return
    fi
    sockets="$(for pid in $(collect_process_tree "$FRONTEND_PID"); do readlink "/proc/$pid/fd/"* 2>/dev/null; done)"
    for inode in $listeners; do
        if [[ "$sockets" != *"socket:[$inode]"* ]]; then
            echo other
            return
        fi
    done
    echo vite
}

# With required sign-in on, print a one-time link when the web app is up. Nothing here stops the servers.
print_sign_in_link() {
    local sign_in="./scripts/synth-city sign-in --port $FRONTEND_PORT"
    local controller web instance owner="" before reason end
    controller="$(auth_status "$BACKEND_CONNECT_HOST" "$BACKEND_PORT")"
    if [[ "$controller" != *'"local_signin_available"'* ]]; then
        return # required sign-in is off
    fi
    instance="$(instance_id_in "$controller")"

    echo ""
    case "$HOST" in
        ""|localhost|127.0.0.1) ;;
        *) echo "Other computers need GitHub sign-in or an SSH tunnel to this one." ;;
    esac
    case "$HOST" in
        ""|localhost|127.0.0.1|0.0.0.0) ;;
        *)
            echo "No sign-in link: with --host $HOST, nothing listens on localhost."
            return
            ;;
    esac

    end=$((SECONDS + 30))
    while true; do
        if ! kill -0 "$BACKEND_PID" 2>/dev/null || ! kill -0 "$FRONTEND_PID" 2>/dev/null; then
            echo "No sign-in link: a server has ended."
            return
        fi
        web="$(auth_status localhost "$FRONTEND_PORT")"
        before="$owner"
        owner="$(web_port_owner)"
        # Another program can pass requests on to this controller, so the right id is not enough: its page would get
        # the code. Look twice, because a listener can close between the two reads of /proc.
        if [ "$owner" = other ] && [ "$before" = other ]; then
            echo "No sign-in link: another program uses port $FRONTEND_PORT. The web app can be on another port."
            return
        fi
        if [ -n "$instance" ] && [ -n "$web" ] && [[ "$owner" == vite || "$owner" == unknown ]]; then
            break
        fi
        if [ "$SECONDS" -ge "$end" ]; then
            echo "No sign-in link: the web app did not answer on port $FRONTEND_PORT."
            return
        fi
        sleep 0.5
    done

    if [ "$(instance_id_in "$web")" != "$instance" ]; then
        echo "No sign-in link: the web app uses another controller."
    elif [[ ! "$web" =~ \"local_signin_available\":\ *true ]]; then
        echo "No sign-in link: the controller does not take the web app for a local one."
    elif [ "$owner" = unknown ]; then
        echo "This system does not show who uses port $FRONTEND_PORT. For a sign-in link, run: $sign_in"
    elif [ ! -t 1 ]; then
        echo "For a sign-in link, run this in a terminal: $sign_in"
    else
        # The command writes the link straight to the terminal. Only its reason for a failure is kept.
        {
            reason="$(bash "$SCRIPT_DIR/synth-city" sign-in --port "$FRONTEND_PORT" 2>&1 >&3 3>&-)" ||
                echo "No sign-in link: ${reason##*$'\n'}"
        } 3>&1
    fi
}

check_dependencies() {
    # Check if backend venv exists
    if [ ! -d "$BACKEND_DIR/venv" ]; then
        echo "Error: Backend virtual environment not found."
        echo "Run ./scripts/install.sh first."
        exit 1
    fi

    # Check if frontend node_modules exists
    if [ ! -d "$FRONTEND_DIR/node_modules" ]; then
        echo "Error: Frontend dependencies not installed."
        echo "Run ./scripts/install.sh first."
        exit 1
    fi
}

start_servers() {
    echo "Starting Albiex Synth City development servers..."
    check_dependencies
    stop_servers quiet
    ensure_port_available "$BACKEND_PORT" "Backend"
    ensure_port_available "$FRONTEND_PORT" "Frontend"

    trap 'cleanup; exit 130' SIGINT
    trap 'cleanup; exit 143' SIGTERM
    trap cleanup EXIT

    BACKEND_HOST_ARGS=()
    FRONTEND_HOST_ARGS=()
    if [ -n "$HOST" ]; then
        BACKEND_HOST_ARGS=(--host "$HOST")
        FRONTEND_HOST_ARGS=(-- --host "$HOST")
        echo "Binding servers to host: $HOST"
    fi

    # Start backend
    BACKEND_DISPLAY_HOST="${HOST:-localhost}"
    echo "Starting backend server on http://${BACKEND_DISPLAY_HOST}:${BACKEND_PORT}..."
    cd "$BACKEND_DIR"
    source venv/bin/activate
    uvicorn app.main:app --reload --port "$BACKEND_PORT" "${BACKEND_HOST_ARGS[@]}" &
    BACKEND_PID=$!
    BACKEND_CONNECT_HOST="${HOST:-127.0.0.1}"
    if [ "$BACKEND_CONNECT_HOST" = "0.0.0.0" ]; then
        BACKEND_CONNECT_HOST="127.0.0.1"
    fi
    wait_for_backend "$BACKEND_CONNECT_HOST"

    # Start frontend
    echo "Starting frontend server on http://${BACKEND_DISPLAY_HOST}:${FRONTEND_PORT}..."
    cd "$FRONTEND_DIR"
    npm run dev "${FRONTEND_HOST_ARGS[@]}" &
    FRONTEND_PID=$!

    echo ""
    echo "Development servers started!"
    echo "  - Backend:  http://${BACKEND_DISPLAY_HOST}:${BACKEND_PORT}"
    echo "  - Frontend: http://${BACKEND_DISPLAY_HOST}:${FRONTEND_PORT}"
    echo "  - API Docs: http://${BACKEND_DISPLAY_HOST}:${BACKEND_PORT}/docs"
    echo ""
    echo "Press Ctrl+C to stop all servers."
    print_sign_in_link || true

    # Wait for either process to exit, then clean up the other
    wait -n 2>/dev/null || true
    cleanup
}

case "$ACTION" in
    start)
        start_servers
        ;;
    stop)
        stop_servers
        ;;
    restart)
        stop_servers
        start_servers
        ;;
esac

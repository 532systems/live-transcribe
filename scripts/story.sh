#!/usr/bin/env bash
# Start, stop and check the processes of the story service on the second machine by hand
# (for development; in normal operation systemd runs them, see deploy/).
#   scripts/story.sh start|stop|restart|status [llm|image|voice|story ...]
# Default: llm, image and story, plus voice if its environment (.venv-voice) exists.
# Each process writes logs/<name>.log and logs/<name>.pid.
set -u
cd "$(dirname "$0")/.."
mkdir -p logs
ALL="llm image story"
[ -d .venv-voice ] && ALL="llm image voice story"

command_of() {
  case "$1" in
    llm)   echo "scripts/serve_llm.sh" ;;
    image) echo "env PYTHONPATH=src .venv-story/bin/python -m livestory.workers.image" ;;
    voice) echo "env PYTHONPATH=src .venv-voice/bin/python -m livestory.workers.voice" ;;
    story) echo "env PYTHONPATH=src .venv-story/bin/python -m livestory -v" ;;
  esac
}
running() { [ -f "logs/$1.pid" ] && kill -0 "$(cat "logs/$1.pid")" 2>/dev/null; }
start() {
  running "$1" && { echo "$1: already running (pid $(cat "logs/$1.pid"))"; return; }
  setsid nohup $(command_of "$1") > "logs/$1.log" 2>&1 &
  echo $! > "logs/$1.pid"
  echo "$1: started (pid $!)"
}
stop() {
  running "$1" || { echo "$1: not running"; rm -f "logs/$1.pid"; return; }
  local pid; pid=$(cat "logs/$1.pid")
  kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null      # the whole process group: vLLM has children
  for _ in $(seq 1 40); do kill -0 "$pid" 2>/dev/null || break; sleep 0.25; done
  kill -0 "$pid" 2>/dev/null && { kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid"; }
  rm -f "logs/$1.pid"; echo "$1: stopped"
}
status() {
  local health=""
  case "$1" in
    llm)   health=$(curl -s -o /dev/null -w "health %{http_code}" -m 2 http://127.0.0.1:8081/health) ;;
    image) health=$(curl -s -m 2 http://127.0.0.1:8082/health) ;;
    voice) health=$(curl -s -m 2 http://127.0.0.1:8083/health) ;;
  esac
  if running "$1"; then echo "$1: running (pid $(cat "logs/$1.pid")) $health"; else echo "$1: not running $health"; fi
}

action="${1:-status}"; shift || true
names="${*:-$ALL}"
for name in $names; do
  case "$action" in
    start) start "$name" ;;
    stop) stop "$name" ;;
    restart) stop "$name"; start "$name" ;;
    status) status "$name" ;;
    *) echo "usage: $0 start|stop|restart|status [llm|image|voice|story ...]"; exit 2 ;;
  esac
done

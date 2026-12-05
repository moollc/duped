#!/bin/zsh
cd "${0:A:h}" || exit 1
port=8787
url="http://127.0.0.1:$port"

if /usr/bin/nc -4 -z -w 1 127.0.0.1 "$port" >/dev/null 2>&1 ||
    /usr/bin/nc -6 -z -w 1 ::1 "$port" >/dev/null 2>&1; then
  print -u2 "Port $port is already in use. Stop the existing service and start Duped again."
  exit 1
fi
if ! command -v python3 >/dev/null; then
  print -u2 'Python 3 is required to start Duped.'
  exit 1
fi

startup_log=$(/usr/bin/mktemp -t duped-start) || {
  print -u2 'Could not create a temporary startup file.'
  exit 1
}
print "Starting Duped at $url"
python3 server.py --port "$port" >"$startup_log" &
server_pid=$!
stop_server() {
  if kill -0 "$server_pid" 2>/dev/null; then
    kill -TERM "$server_pid" 2>/dev/null
    wait "$server_pid" 2>/dev/null
  fi
  /bin/rm -f "$startup_log"
}
trap 'stop_server' EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

deadline=$((SECONDS + 10))
while (( SECONDS < deadline )); do
  if ! kill -0 "$server_pid" 2>/dev/null; then
    print -u2 'Duped exited before it was ready. See the server message above.'
    exit 1
  fi
  # The Python child prints its startup line after binding the loopback sockets.
  if [[ -s "$startup_log" ]]; then
    health=$(/usr/bin/curl --noproxy '*' --silent --fail --max-time 2 "$url/api/health")
    if [[ "$health" == '{"ok": true, "app": "duped"}' ]] && kill -0 "$server_pid" 2>/dev/null; then
      print "Duped is ready at $url. Press Ctrl-C to stop."
      if ! /usr/bin/open "$url"; then
        print -u2 "Could not open the browser. Open $url manually."
      fi
      wait "$server_pid"
      exit $?
    fi
  fi
  sleep 0.2
done

print -u2 'Duped did not become ready within 10 seconds. See the server output above and try again.'
exit 1

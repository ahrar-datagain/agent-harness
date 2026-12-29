#!/bin/bash
# The listener writes this client beside its address. Its path in approved commands stays the same across releases.
LC_ALL=C
provider=$1 event=$2 wait=1
nothing() {
    [ "$provider" = antigravity ] && echo '{}'
    exit 0
}
case $event in
    SessionStart | PreToolUse) wait=15 ;;
    # The bash of a Mac waits for nothing if this is no whole number. Fractions came with 4.0: https://tiswww.case.edu/php/chet/bash/NEWS
    Stop) [ "$provider" = antigravity ] && wait=13 || wait=5 ;;
    PreCompact) wait=3 ;;
    *) (( BASH_VERSINFO[0] >= 4 )) && wait=0.25 ;;
esac
{ read -r port key <"${0%/*}/address" && exec 3<>"/dev/tcp/127.0.0.1/$port"; } 2>/dev/null || nothing
# A large result is read at once. On Linux a socket can't be opened again: https://man7.org/linux/man-pages/man2/open.2.html
if [[ -S /dev/stdin ]]; then
    IFS= read -r -d '' body
else
    body=$(</dev/stdin)
fi
trap '' PIPE
printf 'POST /agent-harness-listener-v1/%s/%s HTTP/1.1\r\nX-Harness-Key: %s\r\nX-Harness-T3Code-Thread-Id: %s\r\nX-Harness-Harness-Radar: %s\r\nX-Harness-Claude-Config-Dir: %s\r\nX-Harness-T3Code-Home: %s\r\nContent-Length: %d\r\n\r\n%s' \
    "$event" "$provider" "$key" "$T3CODE_THREAD_ID" "$HARNESS_RADAR" "$CLAUDE_CONFIG_DIR" "$T3CODE_HOME" "${#body}" "$body" >&3 2>/dev/null || nothing
IFS= read -r -t "$wait" status <&3 || nothing
[[ $status == *' 200 '* ]] || nothing
size=0
while IFS= read -r -t 1 line <&3 && [ "$line" != $'\r' ]; do
    case $line in Content-Length:*) line=${line%$'\r'} size=${line#*: } ;; esac
done
[ "$size" -gt 0 ] && IFS= read -r -t 1 -n "$size" -d '' reply <&3 || nothing
printf '%s' "$reply"

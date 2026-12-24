#!/bin/sh
# Executed inside the Postfix container. The only input is a single line on stdin.
set -eu
set +x
umask 077
ulimit -c 0
cd /opt/postfix/conf
action=${1:-check}
case "$action" in check|install) ;; *) exit 2 ;; esac
IFS= read -r key
printf '%s\n' "$key" | grep -Eq '^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$' || exit 2
if IFS= read -r unexpected; then exit 2; fi
test ! -L zugbrief_sasl.db
if test -f zugbrief_sasl.db && test "$(stat -c %u:%g:%a zugbrief_sasl.db)" = 0:0:600 &&
   current=$(postmap -q zugbrief.com hash:/opt/postfix/conf/zugbrief_sasl) &&
   test "$current" = "$key:$key"; then
    echo current
    exit 0
fi
if test "$action" = check; then echo pending; exit 0; fi
stage=$(mktemp -d /opt/postfix/conf/.zugbrief.XXXXXXXX)
trap 'rm -f -- "$stage/map.db"; rmdir "$stage"' EXIT
printf 'zugbrief.com %s:%s\n' "$key" "$key" | postmap -i "hash:$stage/map"
chmod 0600 "$stage/map.db"
test "$(stat -c %u:%g:%a "$stage/map.db")" = 0:0:600
test "$(postmap -q zugbrief.com "hash:$stage/map")" = "$key:$key"
mv -fT "$stage/map.db" zugbrief_sasl.db
echo installed

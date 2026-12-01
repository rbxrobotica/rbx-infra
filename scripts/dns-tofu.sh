#!/usr/bin/env bash
set -euo pipefail

if (($# == 0)); then
  printf 'Usage: %s COMMAND [ARGS...]\n' "$0" >&2
  exit 2
fi

scripts_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
state_store=${RBX_DNS_STATE_PASS_DIR:-"$HOME/.local/share/rbx-dns-state/pass"}
export PGHOST=127.0.0.1 PGPORT=15473 PGDATABASE=rbx_tofu_dns PGSSLMODE=require
export TF_WORKSPACE=default
export PDNS_SERVER_URL=http://127.0.0.1:18083
unset PG_CONN_STR PGSERVICE PGSERVICEFILE PGOPTIONS TF_ENCRYPTION
PGUSER=$(PASSWORD_STORE_DIR="$state_store" pass show pg-user)
PGPASSWORD=$(PASSWORD_STORE_DIR="$state_store" pass show pg-password)
TF_VAR_dns_state_passphrase=$(PASSWORD_STORE_DIR="$state_store" pass show state-passphrase)
export PGUSER PGPASSWORD TF_VAR_dns_state_passphrase

umask 077
tunnels=$(mktemp -d "${XDG_RUNTIME_DIR:-/tmp}/rbx-dns-tofu.XXXXXX")
db_host=${RBX_DNS_STATE_SSH_HOST:-root@161.97.147.76}
dns_host=${RBX_DNS_POWERDNS_SSH_HOST:-pantera}
close_tunnels() {
  local socket host
  for socket in db dns; do
    host=$db_host
    if [[ "$socket" == dns ]]; then host=$dns_host; fi
    if [[ -S "$tunnels/$socket" ]]; then
      ssh -S "$tunnels/$socket" -O exit -- "$host" >/dev/null 2>&1 || true
    fi
  done
  rmdir -- "$tunnels"
}
trap close_tunnels EXIT

ssh_options=(-f -N -M -o BatchMode=yes -o StrictHostKeyChecking=yes
  -o ForwardAgent=no -o ExitOnForwardFailure=yes -o ConnectTimeout=8
  -o ServerAliveInterval=15 -o ServerAliveCountMax=3)
ssh "${ssh_options[@]}" -S "$tunnels/db" -L 127.0.0.1:15473:127.0.0.1:5432 -- "$db_host"

tofu_command=(tofu -chdir="$scripts_dir/../infra/terraform/dns" "$@")
case "$1" in
  init|state|show|validate)
    "${tofu_command[@]}"
    ;;
  *)
    ssh "${ssh_options[@]}" -S "$tunnels/dns" -L 127.0.0.1:18083:127.0.0.1:8081 -- "$dns_host"
    "$scripts_dir/dns-tofu-env.sh" "${tofu_command[@]}"
    ;;
esac

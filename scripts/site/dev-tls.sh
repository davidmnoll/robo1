#!/usr/bin/env bash
set -euo pipefail
remote=(gcloud compute ssh robot-gateway-api-dev --project=robo1-489405 --zone=us-central1-a
        --quiet --tunnel-through-iap --ssh-key-expire-after=20m --ssh-flag=-T)
helper=/usr/local/sbin/robo1-dev-caddy-state
restore_to() {
  gcloud secrets versions access latest --secret=robo1-dev-caddy-recovery --project=robo1-489405 |
    "${remote[@]}" --command="sudo $helper $1"
}
case "${1:-}" in
  prepare)
    "${remote[@]}" --command="sudo install -m 755 /dev/stdin $helper.next && sudo mv $helper.next $helper" <scripts/site/dev-caddy-state.py
    status=$("${remote[@]}" --command="sudo $helper present")
    case "$status" in
      ready) ;;
      missing) restore_to restore ;;
      *) echo "Unexpected TLS recovery status" >&2; exit 1 ;;
    esac
    "${remote[@]}" --command="sudo $helper backup"
    ;;
  drill) restore_to drill ;;
  *) exit 2 ;;
esac

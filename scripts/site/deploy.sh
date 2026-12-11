#!/usr/bin/env bash
# Publish the already-built dashboard to the gateway for this branch.
set -euo pipefail
case "$1" in
  www.robo1.app) vm=robot-gateway-api ;;
  dev.robo1.app) vm=robot-gateway-api-dev ;;
  *) exit 2 ;;
esac
test -s web/dist/index.html
if [[ "$1" == dev.robo1.app ]]; then
  bash scripts/site/dev-tls.sh prepare
fi
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
cp scripts/site/install.sh "$stage/"
cp -R web/dist "$stage/site"
tar -C "$stage" -czf - install.sh site | gcloud compute ssh "$vm" \
  --project=robo1-489405 --zone=us-central1-a --quiet --tunnel-through-iap \
  --ssh-key-expire-after=20m --ssh-flag=-T \
  --command="set -eu; d=\$(mktemp -d); trap 'rm -rf \"\$d\"' EXIT; tar -C \"\$d\" -xzf -; sudo bash \"\$d/install.sh\" '$1' \"\$d/site\""

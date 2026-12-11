#!/usr/bin/env bash
# Run on the dev VM after the new API has passed its readiness check.
set -euo pipefail
release=$1
repository=${release%:*}
[[ $release =~ ^gcr\.io/robo1-489405/robot-gateway:dev-[0-9a-f]{40}$ ]]
[[ $(docker inspect --format '{{.Config.Image}}' robot-gateway) == "$release" ]]
directory=/etc/robot-gateway
history="$directory/healthy-images"

# Before the first managed deployment, active-image records the previous healthy release.
history_tmp=$(mktemp "$directory/healthy-images.XXXXXX")
trap 'rm -f "$history_tmp"' EXIT
{
  echo "$release"
  if [[ -s "$directory/active-image" ]]; then cat "$directory/active-image"; fi
  if [[ -s "$history" ]]; then cat "$history"; fi
} | awk 'NF && !seen[$0]++ && ++count<=3' > "$history_tmp"
mv "$history_tmp" "$history"
printf '%s\n' "$release" > "$directory/active-image.next"
mv "$directory/active-image.next" "$directory/active-image"

# Docker lists newest images first. Backfill rollback slots on the first managed deploy.
slots=$((3 - $(wc -l < "$history")))
images=$(docker image ls --format '{{.Repository}}:{{.Tag}}' "$repository")
for image in $images; do
  [[ ${image##*:} =~ ^dev-[0-9a-f]{40}$ ]] || continue
  if grep -Fxq "$image" "$history"; then continue; fi
  if (( slots > 0 )); then
    slots=$((slots - 1))
    continue
  fi
  users=$(docker ps -aq --filter "ancestor=$image")
  if [[ -z $users ]]; then docker image rm "$image"; fi
done
df -h /

#!/usr/bin/env bash
# Start a built image and check the page loads and data lands in /config.
#   packaging/smoke_docker.sh wanted:test
set -euo pipefail
IMAGE="${1:?image name}"
NAME="wanted-smoke-$$"
VOL="wanted-smoke-$$"
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; docker volume rm "$VOL" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker run -d --name "$NAME" -p 127.0.0.1:8792:8787 -v "$VOL:/config" "$IMAGE" >/dev/null
for i in $(seq 1 60); do
  if curl -fsS -o /tmp/wanted-smoke.html http://127.0.0.1:8792/; then break; fi
  sleep 1
done
curl -fsS -o /dev/null http://127.0.0.1:8792/ || { docker logs "$NAME"; exit 1; }
grep -q "restart the container" /tmp/wanted-smoke.html || { echo "Docker restart hint missing"; exit 1; }
docker exec "$NAME" test -f /config/data/wanted.db || { echo "data/ is not in /config"; exit 1; }
docker logs "$NAME"
echo "Docker smoke test passed."

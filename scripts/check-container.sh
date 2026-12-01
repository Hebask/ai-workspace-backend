#!/usr/bin/env bash
set -euo pipefail

root=$(git rev-parse --show-toplevel)
cd "$root"
override=$(mktemp)
project="workspace-smoke-${RANDOM}"
export JWT_SECRET
JWT_SECRET=$(python3 -c 'import secrets; print(secrets.token_hex(32))')

cat > "$override" <<'YAML'
services:
  api:
    build:
      secrets: [build_ca]
    ports: !override
      - "127.0.0.1::8000"
  mcp:
    build:
      secrets: [build_ca]
  mongo:
    volumes: !reset []
    tmpfs: ["/data/db:rw,size=1024m"]
secrets:
  build_ca:
    file: /etc/ssl/certs/ca-certificates.crt
YAML

compose=(docker compose --project-name "$project" -f docker-compose.yml -f "$override")
trap '"${compose[@]}" down --volumes >/dev/null 2>&1 || true; rm -f -- "$override"' EXIT
MONGO_URI=mongodb://mongo:27017 docker compose -f docker-compose.atlas.yml config --quiet
# Use the direct Compose builder for this explicitly mounted host CA bundle.
COMPOSE_BAKE=false "${compose[@]}" up --build --detach --wait --wait-timeout 90
target="http://$("${compose[@]}" port api 8000)"

python3 - "$target" <<'PY'
import json
import secrets
import sys
from urllib.request import Request, urlopen

base = sys.argv[1]
for endpoint in ("health", "ready", "openapi.json"):
    with urlopen(f"{base}/{endpoint}", timeout=8) as response:
        assert response.status == 200

payload = json.dumps({
    "email": "smoke-" + secrets.token_hex(4) + "@example.org",
    "password": secrets.token_urlsafe(24),
}).encode()
request = Request(f"{base}/auth/register", data=payload, headers={"Content-Type": "application/json"})
with urlopen(request, timeout=8) as response:
    token = json.load(response)["access_token"]
request = Request(f"{base}/auth/me", headers={"Authorization": f"Bearer {token}"})
with urlopen(request, timeout=8) as response:
    assert json.load(response)["plan"] == "free"
print("Workspace stack responded to liveness, readiness and a real registration.")
PY

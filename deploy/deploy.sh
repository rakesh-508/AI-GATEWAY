#!/usr/bin/env bash
# Deploy or update, ON THE SERVER:   cd /opt/tomato && bash deploy/deploy.sh
#   pull code → build image → start Postgres/Redis → migrate → (first time) seed demo data → start all → health check
set -euo pipefail
cd "$(dirname "$0")/.."
DC="docker compose -f docker-compose.prod.yml"

[ -f .env ] || { echo "Missing .env: cp deploy/.env.production.example .env and fill it in"; exit 1; }
for v in DOMAIN POSTGRES_PASSWORD ADMIN_TOKEN GROQ_API_KEY GEMINI_API_KEY; do
  grep -q "^$v=." .env || { echo "Set $v in .env"; exit 1; }
done

echo "==> Code"
git pull --ff-only || echo "(no git pull: local changes or no remote)"

echo "==> Build image"
$DC build

echo "==> Database + Redis"
$DC up -d postgres redis
$DC run --rm migrate

if ! grep -q "^AGENT_API_KEY=." .env; then
  echo "==> First deploy: demo data (team 'demo', agent key, prompt, dataset)"
  OUT=$($DC run --rm -T migrate python -m tomato.seed | tail -1)
  AGENT_KEY=$(echo "$OUT" | python3 -c "import sys,json; print(json.load(sys.stdin)['keys'].get('refund-agent',''))")
  DEMO_KEY=$(echo "$OUT" | python3 -c "import sys,json; print(json.load(sys.stdin)['keys'].get('demo',''))")
  if [ -n "$AGENT_KEY" ]; then
    sed -i "s|^AGENT_API_KEY=.*|AGENT_API_KEY=$AGENT_KEY|" .env
    grep -q "^AGENT_API_KEY=" .env || echo "AGENT_API_KEY=$AGENT_KEY" >> .env
  fi
  if [ -n "$DEMO_KEY" ]; then
    umask 077; echo "$DEMO_KEY" > ~/tomato-demo-key.txt
    echo "    demo team key saved to ~/tomato-demo-key.txt (only you can read it; it goes in the README as the test login)"
  fi
fi

echo "==> Start everything"
$DC up -d --remove-orphans

echo "==> Health check"
DOMAIN=$(grep ^DOMAIN= .env | cut -d= -f2)
for i in $(seq 1 40); do
  if curl -fsS "https://$DOMAIN/healthz" >/dev/null 2>&1; then
    echo "    gateway:        https://$DOMAIN/healthz  OK"
    curl -fsS -o /dev/null "https://$DOMAIN/" && echo "    admin UI:       https://$DOMAIN/  OK"
    $DC ps --format "table {{.Service}}\t{{.Status}}"
    exit 0
  fi
  sleep 3
done
echo "Not healthy after 2 minutes. Look at: $DC logs --tail 50 caddy gateway"
exit 1

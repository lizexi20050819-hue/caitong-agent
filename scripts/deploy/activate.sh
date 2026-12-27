#!/bin/bash
# Installed by the server administrator. Never execute scripts from the upload on the host.
set -Eeuo pipefail
umask 077
cd /opt/caitong
rev=$1
[[ $rev =~ ^[a-f0-9]{7,40}$ ]]
rel="releases/$rev"
exec 9>releases/.lock
flock -n 9 || { echo "Another release is running"; exit 1; }
test -d "$rel"
test ! -e "$rel/previous"
test "$(docker compose config --services | sort | xargs)" = 'backend frontend postgres redis worker'
test -f "$rel/frontend-vue/dist/index.html"
test -f "$rel/data/prompts/system.md"
test ! -L data
test ! -L data/prompts
diff --strip-trailing-cr -qr backend/migrations "$rel/backend/migrations" || { echo "Schema changes require a maintenance release"; exit 1; }
cp -p compose.prod.yaml "$rel/compose.previous.yaml"
sed -E 's#(image: caitong-(app|web):)[a-f0-9]+$#\1'"$rev"'#' compose.prod.yaml > "$rel/compose.next.yaml"
test "$(grep -c "image: caitong-app:$rev$" "$rel/compose.next.yaml")" = 2
test "$(grep -c "image: caitong-web:$rev$" "$rel/compose.next.yaml")" = 1
# These fixed base images provide the site's installed Python dependencies and Nginx.
# Build before stopping traffic. Neither image executes uploaded code at build time.
docker build --pull=false -q -t "caitong-app:$rev" --label "org.opencontainers.image.revision=$rev" -f - "$rel/backend" <<'DOCKER'
FROM caitong-app:b9e563d
RUN rm -rf /app/backend
COPY . /app/backend/
DOCKER
docker build --pull=false -q -t "caitong-web:$rev" --label "org.opencontainers.image.revision=$rev" -f - "$rel/frontend-vue/dist" <<'DOCKER'
FROM caitong-web:dd4042f
RUN rm -rf /usr/share/nginx/html/*
COPY . /usr/share/nginx/html/
DOCKER
docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges --read-only --tmpfs /app/backend/app/services/.cache:rw,size=8m --tmpfs /tmp:rw,size=64m --memory 750m --pids-limit 128 -e OPENBLAS_NUM_THREADS=1 -v "$PWD/$rel/data/prompts:/app/data/prompts:ro" "caitong-app:$rev" python -c 'from backend.app import main,worker; from backend.app.services import agent; assert len(agent.TOOL_MAP)==13 and len(agent.SYSTEM_PROMPT)>500'
docker run --rm --network none "caitong-web:$rev" sh -ec 'test -r /usr/share/nginx/html/index.html && test -d /usr/share/nginx/html/assets'
check_idle() {
  count=$(docker compose exec -T postgres psql -U caitong -d caitong -Atc "select count(*) from agent_runs where status in ('queued','running')")
  if [[ "$count" != 0 ]]; then echo "Active jobs: $count. Retry when idle."; return 1; fi
}
start_app() {
  docker compose up --no-build --pull never --no-deps -d --wait --wait-timeout 100 backend worker frontend
}
recover() {
  trap - ERR
  set +e
  echo "Restoring previous release"
  cp -p "$rel/compose.previous.yaml" compose.prod.yaml
  for folder in backend frontend-vue data/prompts; do
    if [[ -d "$rel/previous/$folder" || ( "$folder" = data/prompts && -f "$rel/previous/no-prompts" ) ]]; then
      if [[ -e "$folder" ]]; then mv "$folder" "$rel/failed-${folder##*/}"; fi
      if [[ -d "$rel/previous/$folder" ]]; then mv "$rel/previous/$folder" "$folder"; fi
    fi
  done
  start_app && echo "Previous release restored"
  exit 1
}
check_idle
mkdir -p "$rel/previous/data"
trap recover ERR
docker compose stop frontend
check_idle
docker compose exec -T postgres pg_dump -U caitong -d caitong -Fc > "$rel/backup.dump"
docker compose exec -T postgres pg_restore -l < "$rel/backup.dump" > "$rel/backup.list"
grep -q 'TABLE DATA public conversations' "$rel/backup.list"
for folder in backend frontend-vue data/prompts; do
  if [[ -d "$folder" ]]; then mv "$folder" "$rel/previous/$folder"; else test "$folder" = data/prompts; touch "$rel/previous/no-prompts"; fi
  cp -a "$rel/$folder" "$folder"
done
install -m 644 "$rel/compose.next.yaml" compose.prod.yaml
start_app
curl -fsS --retry 3 --retry-connrefused --max-time 5 http://127.0.0.1:18080/health | grep -q '"ok"'
curl -fsS --max-time 5 http://127.0.0.1:18080/caitong-agent/ | cmp - "$rel/frontend-vue/dist/index.html"
for service in backend worker; do
  docker compose exec -T "$service" python -c 'from backend.app.services import agent; assert agent.SYSTEM_PROMPT == (agent._PROMPTS_DIR / "system.md").read_text(encoding="utf-8").strip()'
done
trap - ERR
docker compose ps --format '{{.Service}} {{.Image}} {{.Health}}'
echo "Released $rev"

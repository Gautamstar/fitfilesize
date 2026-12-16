#!/bin/sh
# Deploy the latest main to k3s. The Kubernetes replacement for deploy.sh and
# autodeploy.sh: it runs every two minutes from the fitfilesize-k8s-deploy
# systemd timer (see RUNBOOK.md), or by hand:
#
#   /opt/fitfilesize/deploy/k8s/deploy.sh            # deploy main if it is new
#   FORCE=1 /opt/fitfilesize/deploy/k8s/deploy.sh    # deploy main again anyway
#   journalctl -t fitfilesize-k8s-deploy             # what it did
#
# What changed from the Compose flow:
#   - No build on the server. CI builds the image and pushes it to GHCR,
#     tagged with the commit SHA; this script only names that tag.
#   - It waits for CI. The timer sees a merge within two minutes, but the
#     image takes a few more to build, so until CI's "image" job has passed
#     for the commit, this script does nothing and tries again next time.
#   - Kubernetes does the rollout. The new API pod must pass its readiness
#     probe before the old one stops (maxUnavailable: 0), so a broken image
#     never takes the site down: the old pods keep serving and the rollout
#     just does not finish. Undo it with:
#       kubectl -n fitfilesize rollout undo deploy/api deploy/worker
#
# A commit that fails is tried once, like autodeploy.sh: the next attempt
# waits for a new commit (or for FORCE=1).
set -u
cd "$(dirname "$0")/../.." || exit 1
TAG=fitfilesize-k8s-deploy
STATE=${STATE_DIRECTORY:-/var/lib/fitfilesize}
TRIED=$STATE/k8s-deploy-tried
WRAP=$STATE/k8s-overlay
IMAGE=ghcr.io/gautamstar/fitfilesize
# Public repo, so reading CI results needs no token. Unauthenticated calls
# are limited to 60 an hour; this makes at most one per new commit per run.
CHECKS=https://api.github.com/repos/Gautamstar/fitfilesize/commits

log() { logger -t "$TAG" "$*"; echo "$*"; }

# One deploy at a time, the same lock the Compose scripts use, so the old
# and new timers can never deploy at once while both exist.
exec 9>/run/lock/fitfilesize-deploy.lock
# A timer run just skips; a person who asked (FORCE=1) is told why nothing happened.
flock -n 9 || { [ -n "${FORCE:-}" ] && { log "another deploy is running"; exit 1; }; exit 0; }

# The script runs with set -u but not set -e, so every step that matters is
# checked by hand and stops the deploy with a log line.
mkdir -p "$STATE" || { log "could not create $STATE"; exit 1; }

git fetch -q origin main 2>/dev/null || { log "fetch failed"; exit 0; }
want=$(git rev-parse origin/main)
running=$(kubectl -n fitfilesize get deploy api -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true)
if [ -z "${FORCE:-}" ]; then
  [ "${running##*:}" = "$want" ] && exit 0
  [ -f "$TRIED" ] && [ "$(cat "$TRIED")" = "$want" ] && exit 0
fi

# Has CI built and pushed the image for this commit? The check run is named
# after the job in .github/workflows/ci.yml. One commit can have several:
# a pull request run (where the image job is always "skipped") and the push
# run on main. Any success wins; anything still running means wait; a
# skipped one means the push run has not reached the image job yet.
ci=$(curl -fsS "$CHECKS/$want/check-runs?check_name=image&filter=all" | python3 -c '
import json, sys
runs = json.load(sys.stdin)["check_runs"]
if any(r["conclusion"] == "success" for r in runs):
    print("completed/success")
elif not runs or any(r["status"] != "completed" for r in runs):
    print("pending")
else:
    latest = max(runs, key=lambda r: r["id"])
    print("completed/" + str(latest["conclusion"]))
') || { log "could not read CI status for $want"; exit 0; }
case "$ci" in
  completed/success) ;;
  completed/skipped) exit 0 ;;  # only the pull request run so far: try again next run
  completed/*) log "CI image job for $want ended $ci; not deploying"; echo "$want" >"$TRIED"; exit 0 ;;
  *) exit 0 ;;  # still building, or not started: try again next run
esac

# The manifests come from the same commit as the image. Only move forward: a
# server checkout that has drifted is left for a person.
if ! git merge-base --is-ancestor HEAD "$want"; then
  log "HEAD $(git rev-parse --short HEAD) is not behind origin/main; not deploying"
  echo "$want" >"$TRIED"
  exit 0
fi
git merge -q --ff-only "$want" || { log "git merge --ff-only $want failed; not deploying"; echo "$want" >"$TRIED"; exit 1; }
echo "$want" >"$TRIED"

# Point the prod overlay at this commit's image without editing the checkout:
# a small kustomization outside the repo that includes overlays/prod and
# overrides the tag. (kustomize refuses absolute paths, hence the relative one.)
mkdir -p "$WRAP" || { log "could not create $WRAP"; exit 1; }
rel=$(python3 -c 'import os, sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' \
  "$(pwd -P)/deploy/k8s/overlays/prod" "$(cd "$WRAP" && pwd -P)") || { log "could not work out the overlay path"; exit 1; }
cat >"$WRAP/kustomization.yaml" <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - $rel
images:
  - name: $IMAGE
    newTag: $want
EOF

log "deploying $(git log -1 --format='%h %s' "$want")"
if ! out=$(kubectl apply -k "$WRAP" 2>&1 && kubectl apply -k deploy/k8s/monitoring/overlays/prod 2>&1); then
  log "apply of $want failed: $(printf '%s' "$out" | tail -5)"
  exit 1
fi

# Wait for the new pods. Workers can take a while: each old one finishes its
# current run first (up to 120 s grace).
for d in api worker; do
  if ! kubectl -n fitfilesize rollout status "deploy/$d" --timeout=600s >/dev/null 2>&1; then
    log "rollout of $d for $want did not finish; old pods keep serving. See: kubectl -n fitfilesize get pods; kubectl -n fitfilesize describe deploy/$d"
    exit 1
  fi
done
log "deployed $(git rev-parse --short HEAD)"

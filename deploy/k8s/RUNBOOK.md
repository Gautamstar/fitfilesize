# Runbook: moving the FitFileSize backend from Docker Compose to k3s

This moves the live backend on the VPS (OVHcloud VPS-1: 2 vCores, 4 GB RAM,
2 GB swap, 40 GB disk, Ubuntu 24.04, x86_64) from Docker Compose to k3s (a
lightweight Kubernetes distribution) on the same machine.

**Expected downtime: about one minute**, during step 6. Everything before it
runs next to the live site without touching it. Do step 6 at a quiet hour.

**Rollback** at any point is section 8: stop k3s, start the Compose stack
again. The Compose files and scripts stay untouched for at least a week.

**The box is shared.** Two other workloads run on it and must keep running
through every step: the `godcode-sync` Docker container (about 210 MiB) and
`saffron-stream.service`, an ffmpeg YouTube stream (about 70 MiB, a few % CPU).
So Docker stays installed for good, and every Compose command below names
the FitFileSize project file explicitly; nothing here stops Docker itself.

Commands run on the server as `ubuntu`, from `/opt/fitfilesize`, unless they
say otherwise. Steps marked **(you)** involve a secret: type it on the server
yourself. It never goes into chat, a file, or git.

---

## 0. How the pieces fit

| Compose today | k3s after the move |
| --- | --- |
| `api` service | `deploy/api` + Service `api:8000` (same name and port, so the tunnel route does not change) |
| `worker` x2 | `deploy/worker`, 1 to 2 replicas, scaled by KEDA from the Redis queues |
| `redis` | `deploy/redis` + Service `redis:6379` |
| `cloudflared` | `deploy/cloudflared`, token from Secret `cloudflared-tunnel` |
| volumes `data`, `usage` | PVCs `data`, `usage` on k3s local-path storage |
| `deploy/.env` | ConfigMap from `deploy/k8s/base/app.env` + three hand-made Secrets |
| `docker compose up --build` on the server | CI builds the image and pushes it to GHCR; `deploy/k8s/deploy.sh` applies it |
| `watchdog.sh` timer | liveness probes on every pod |
| nothing | Grafana Alloy sends metrics to Grafana Cloud |

Three Secrets are created by hand on the server, in step 4 and step 6:

| Secret | Namespace | Holds | Comes from |
| --- | --- | --- | --- |
| `ghcr-pull` | fitfilesize | GitHub token with only `read:packages` | GitHub > Settings > Developer settings > Personal access tokens (classic) |
| `grafana-cloud` | monitoring | remote-write URL, instance ID, token with only `metrics:write` | Grafana Cloud portal: your stack > Prometheus > Details, and Access Policies |
| `cloudflared-tunnel` | fitfilesize | the tunnel token (the `TUNNEL_TOKEN` in `deploy/.env` today) | already on the server |

---

## 1. Before the day (no effect on the live site)

1. **Merge `k8s` into `main`** (needs Gautam's go-ahead). The old autodeploy
   timer deploys it through Compose within two minutes. That is safe: the new
   code runs under Compose unchanged (the metrics server stays off without
   `FITPDF_METRICS_PORT`). Check the live site afterwards
   (`curl -s https://api.fitfilesize.com/health`, then one real compression).
2. **Check CI built the image for that commit**: the `image` job is green on
   the merge commit in GitHub Actions.
3. **Make two tokens (you)** and keep them in your password manager:
   - a GitHub classic token with only `read:packages` (for `ghcr-pull`);
   - a Grafana Cloud token on the access policy
     `fitfilesize-alloy-metrics-write` (portal > Access Policies > Add token).
     Make a separate one for the server instead of reusing the local one, so
     either can be revoked alone.
4. **Check the tunnel's route** (checked 2026-12-16: cloudflared's own log
   shows `originService=http://api:8000`, so nothing needs changing). To
   recheck: `docker logs deploy-cloudflared-1 2>&1 | grep -o 'originService=[^ ]*' | sort -u`,
   or in Cloudflare Zero Trust > Networks > Tunnels
   > your tunnel > Public Hostnames. The service for `api.fitfilesize.com`
   must be `http://api:8000`. If it names anything else, note it: the
   Kubernetes Service is called `api`, so change the route to
   `http://api:8000` during step 6.
5. **Check the renewal date** of the VPS in the OVHcloud manager, and that
   the automated backup ran in the last day.
6. **Check free disk and memory** on the server:
   ```sh
   df -h /          # want at least 10 GB free (k3s images, the app image, KEDA)
   free -m
   ```

## 2. Install k3s (no effect on the live site)

1. **Firewall.** ufw denies all incoming traffic, and on this box "incoming"
   includes traffic from pods to the host (Alloy reading the kubelet's memory
   numbers) and between pods. Allow only the pod network (10.42.0.0/16) and
   the service network (10.43.0.0/16). Nothing new is opened to the internet;
   the k3s API on port 6443 stays blocked from outside.
   ```sh
   sudo ufw allow from 10.42.0.0/16 comment 'k3s pods'
   sudo ufw allow from 10.43.0.0/16 comment 'k3s services'
   sudo ufw status
   ```
2. **Install k3s**, pinned to the version tested locally:
   ```sh
   curl -sfL https://get.k3s.io | INSTALL_K3S_VERSION='v1.36.4+k3s1' sh -s - \
     --disable traefik \
     --disable servicelb \
     --secrets-encryption \
     --kubelet-arg=pod-max-pids=256
   ```
   - `--disable traefik`: no ingress controller (the program that routes web
     traffic into a cluster). The tunnel is the only way in.
   - `--disable servicelb`: no load balancer either; nothing is published on
     the host.
   - `--secrets-encryption`: Secrets are encrypted at rest in k3s's database,
     so the three tokens are not stored in plain text on disk.
   - `--kubelet-arg=pod-max-pids=256`: the `pids_limit: 256` from Compose,
     per pod. It stops a fork bomb in a Ghostscript run from exhausting the
     host's process table.
3. **kubectl for `ubuntu`.** k3s writes its admin kubeconfig readable by root
   only. Give `ubuntu` a private copy instead of loosening that file:
   ```sh
   mkdir -p ~/.kube
   sudo install -m 600 -o ubuntu -g ubuntu /etc/rancher/k3s/k3s.yaml ~/.kube/config
   # k3s's kubectl reads /etc/rancher/k3s/k3s.yaml unless KUBECONFIG says otherwise
   sed -i '1i export KUBECONFIG=$HOME/.kube/config' ~/.bashrc
   export KUBECONFIG=$HOME/.kube/config
   kubectl get nodes                    # Ready
   kubectl top node                     # k3s alone used ~490 MiB locally
   ```
4. **Check the two kubelet settings that matter here:**
   ```sh
   kubectl get --raw "/api/v1/nodes/$(kubectl get nodes -o jsonpath='{.items[0].metadata.name}')/proxy/configz" \
     | python3 -m json.tool | grep -iE 'podPidsLimit|swapBehavior|failSwapOn'
   ```
   - `podPidsLimit: 256` must be there.
   - Swap: Kubernetes by default does not let pods use swap (`NoSwap`), so a
     pod that reaches its memory limit is OOMKilled (killed by the kernel for
     using too much memory) instead of slowing down in swap as a Compose
     container could. Measured peaks (about 712 MiB against 1 GiB limits) leave
     room, and the host itself, k3s and the page cache still use swap.

## 3. Install KEDA (no effect on the live site)

Pinned to the version tested locally (see `base/worker-scaledobject.yaml`):

```sh
kubectl apply --server-side \
  -f https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2.yaml
# all three (operator, metrics server, admission webhook): step 5 needs the webhook
kubectl -n keda wait --for=condition=Available deploy --all --timeout=300s
kubectl top pods -n keda             # ~90 MiB together locally
```

## 4. Namespaces and the first two Secrets (no effect on the live site)

```sh
kubectl apply -f deploy/k8s/base/namespace.yaml
kubectl apply -f deploy/k8s/monitoring/base/namespace.yaml
```

**(you)** Each block reads the token without echoing it, so it is not shown
and not saved in shell history.

```sh
printf 'GitHub read:packages token: '; stty -echo; read -r T; stty echo; echo
kubectl -n fitfilesize create secret docker-registry ghcr-pull \
  --docker-server=ghcr.io --docker-username=Gautamstar --docker-password="$T"
unset T

printf 'Grafana Cloud token: '; stty -echo; read -r T; stty echo; echo
kubectl -n monitoring create secret generic grafana-cloud \
  --from-literal=url='<Remote Write Endpoint>' \
  --from-literal=username='<Username / Instance ID>' \
  --from-literal=password="$T"
unset T
```

The tunnel Secret is NOT created yet. That is deliberate: without it the new
cloudflared cannot start, so the whole Kubernetes stack can run and be checked
while Compose keeps serving visitors.

## 5. Stage the new stack (no effect on the live site)

```sh
sudo install -d -o ubuntu -g ubuntu /var/lib/fitfilesize
FORCE=1 deploy/k8s/deploy.sh
```

This applies the prod overlay with the image for the current `main` commit,
plus Alloy. Then check:

```sh
kubectl -n fitfilesize get pods
#   api, worker, redis: Running and READY 1/1
#   cloudflared: CreateContainerConfigError (no tunnel Secret yet; expected)
kubectl -n fitfilesize exec deploy/api -- python -c \
  "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/health').read().decode())"
#   {"ok":true,"redis":true,"worker":true}
kubectl -n monitoring get pods       # alloy Running
kubectl top pods -A                  # memory with both stacks up
free -m
```

Optional end-to-end test without the tunnel: from your Mac,
`ssh -L 8000:localhost:8000 ubuntu@<server>` in one terminal, then on the
server `kubectl -n fitfilesize port-forward svc/api 8000:8000`, and compress
a file through `http://localhost:8000/docs`.

In Grafana Cloud the dashboard now shows the server's pods next to any local
ones (pod names differ).

## 6. Cut over (about a minute of downtime)

1. **Stop the k3s API** while Compose still serves visitors, so the counts
   file can be copied safely in step 3 without adding to the downtime:
   ```sh
   kubectl -n fitfilesize scale deploy/api --replicas=0
   kubectl -n fitfilesize wait --for=delete pod -l app=api --timeout=120s
   ```
2. **Stop the old timers, then Compose.** The timers would otherwise redeploy
   Compose or restart its containers halfway through. `stop` keeps the
   containers and volumes for rollback. A worker in the middle of a run gets
   up to two minutes to finish it, so check `docker compose ... ps` first and
   pick a moment with nothing running. **Downtime starts here.**
   ```sh
   sudo systemctl disable --now fitfilesize-autodeploy.timer fitfilesize-watchdog.timer
   docker compose -f deploy/docker-compose.yml --env-file deploy/.env stop
   ```
3. **Copy the daily counts** into the new `usage` volume. Both paths are
   looked up and checked before anything is copied: an empty path would
   otherwise copy to `/usage.db` at the root of the disk.
   ```sh
   OLD=$(docker inspect "$(docker compose -f deploy/docker-compose.yml --env-file deploy/.env ps -aq api)" \
         -f '{{range .Mounts}}{{if eq .Destination "/usage"}}{{.Source}}{{end}}{{end}}')
   NEW=$(kubectl get pv "$(kubectl -n fitfilesize get pvc usage -o jsonpath='{.spec.volumeName}')" \
         -o jsonpath='{.spec.hostPath.path}{.spec.local.path}')
   echo "from '$OLD' to '$NEW'"
   if sudo test -f "$OLD/usage.db" && sudo test -d "$NEW"; then
     sudo cp -p "$OLD/usage.db" "$NEW/usage.db" && sudo chown 10001:10001 "$NEW/usage.db" && echo copied
   else
     echo "NOT copied: check the two paths above"
   fi
   kubectl -n fitfilesize scale deploy/api --replicas=1
   kubectl -n fitfilesize rollout status deploy/api --timeout=180s
   ```
   Uploads in `data` are not copied: they live for minutes, and anyone with a
   run in progress gets the page's "the server restarted" message and uploads
   again.
4. **(you) Create the tunnel Secret** from the token already in
   `deploy/.env`, without printing it:
   ```sh
   # strip optional quotes, as Compose does when it reads .env
   T=$(sed -n 's/^TUNNEL_TOKEN=//p' deploy/.env | sed "s/^[\"']//; s/[\"']\$//")
   if [ -n "$T" ]; then
     kubectl -n fitfilesize delete secret cloudflared-tunnel --ignore-not-found
     kubectl -n fitfilesize create secret generic cloudflared-tunnel --from-literal=token="$T"
   else
     echo "TUNNEL_TOKEN is empty in deploy/.env"
   fi
   unset T
   # replicas back to 1 in case a rollback (section 8) set them to 0
   kubectl -n fitfilesize scale deploy/cloudflared --replicas=1
   kubectl -n fitfilesize rollout restart deploy/cloudflared
   kubectl -n fitfilesize rollout status deploy/cloudflared --timeout=120s
   kubectl -n fitfilesize logs deploy/cloudflared | grep -i 'registered tunnel connection'
   ```
   If step 1.4 found a different route, change it to `http://api:8000` in
   the Cloudflare dashboard now. **Downtime ends** when cloudflared
   registers.
5. **Verify from outside:**
   ```sh
   curl -s https://api.fitfilesize.com/health          # {"ok":true,...}
   curl -s -o /dev/null -w '%{http_code}\n' https://api.fitfilesize.com/metrics   # 404
   ```
   Then compress a real file on https://fitfilesize.com, check the Grafana
   dashboard shows the request, and run the live-site check
   (`fitfilesize-verify-live`).

## 7. Turn on deploys from main

The Kubernetes deploy timer replaces `fitfilesize-autodeploy`:

```sh
sudo tee /etc/systemd/system/fitfilesize-k8s-deploy.service >/dev/null <<'UNIT'
[Unit]
Description=Deploy FitFileSize to k3s when main has a new built image
After=k3s.service network-online.target

[Service]
Type=oneshot
User=ubuntu
Environment=KUBECONFIG=/home/ubuntu/.kube/config
StateDirectory=fitfilesize
ExecStart=/opt/fitfilesize/deploy/k8s/deploy.sh
UNIT
sudo tee /etc/systemd/system/fitfilesize-k8s-deploy.timer >/dev/null <<'UNIT'
[Unit]
Description=Check for new FitFileSize images every two minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=2min

[Install]
WantedBy=timers.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable --now fitfilesize-k8s-deploy.timer
systemctl list-timers fitfilesize-k8s-deploy
```

Test it with the next small merge to `main`: within a few minutes of CI
going green, `journalctl -t fitfilesize-k8s-deploy` shows "deployed".

## 8. Rollback to Compose

Use this if something is wrong and cannot be fixed quickly. About a minute of
downtime again.

```sh
kubectl -n fitfilesize scale deploy/cloudflared --replicas=0   # stop taking traffic
sudo systemctl disable --now fitfilesize-k8s-deploy.timer 2>/dev/null
# note where k3s keeps the counts while kubectl still works (k3s stops next)
NEW=$(kubectl get pv "$(kubectl -n fitfilesize get pvc usage -o jsonpath='{.spec.volumeName}')" \
      -o jsonpath='{.spec.hostPath.path}{.spec.local.path}'); echo "k3s counts: $NEW"
sudo systemctl stop k3s
sudo /usr/local/bin/k3s-killall.sh          # stops every pod; k3s data stays on disk
docker compose -f deploy/docker-compose.yml --env-file deploy/.env start
sudo systemctl enable --now fitfilesize-autodeploy.timer fitfilesize-watchdog.timer
curl -s https://api.fitfilesize.com/health
```

If the counts in k3s's `usage.db` are newer, copy it back before
`docker compose start`: find `OLD` as in step 6.3, then
`sudo cp -p "$NEW/usage.db" "$OLD/usage.db" && sudo chown 10001:10001 "$OLD/usage.db"`. A bad *deploy* (not a bad platform) needs no full
rollback: `kubectl -n fitfilesize rollout undo deploy/api deploy/worker`.

To go forward again later: `sudo systemctl start k3s`, then step 6.

## 9. After a clean week

- Remove the Compose leftovers: `docker compose -f deploy/docker-compose.yml --env-file deploy/.env down`,
  `sudo systemctl disable --now fitfilesize-autodeploy.timer fitfilesize-watchdog.timer`,
  delete their unit files, and remove the old `fitfilesize-api` images
  (`docker image rm fitfilesize-api`). Keep Docker itself: `godcode-sync`
  runs on it. Do not run `docker system prune -a`, which could remove that
  project's images too.
- Retire `deploy/watchdog.sh`, `deploy/autodeploy.sh`, `deploy/deploy.sh` and
  `deploy/docker-compose.yml` in a separate pull request, and drop `k8s` from
  the push branches in `.github/workflows/ci.yml`.
- Update the Deploy section of README.md.

## Day to day

| Task | Command |
| --- | --- |
| What is running | `kubectl -n fitfilesize get pods,hpa` |
| Logs | `kubectl -n fitfilesize logs deploy/api --tail=50` (or `deploy/worker`, `-l app=worker`) |
| Memory | `kubectl top pods -A` and the Grafana dashboard |
| Daily counts | `kubectl -n fitfilesize exec deploy/api -- python -m fitpdf.web.usage` |
| Undo a deploy | `kubectl -n fitfilesize rollout undo deploy/api deploy/worker` |
| Redeploy main | `FORCE=1 /opt/fitfilesize/deploy/k8s/deploy.sh` |
| Deploy history | `journalctl -t fitfilesize-k8s-deploy` |
| Renew a token | delete and recreate its Secret (step 4 or 6.4), then `kubectl -n <ns> rollout restart deploy/<name>` |

Things that expire or need a decision later:
- The `ghcr-pull` token's expiry date. When it lapses, running pods keep
  running, but the next deploy fails with `ImagePullBackOff`.
- The Grafana Cloud token's expiry date, if one was set.
- k3s, KEDA, Alloy and cloudflared versions are pinned; upgrade them on
  purpose, one at a time, after trying the new version on the local cluster.

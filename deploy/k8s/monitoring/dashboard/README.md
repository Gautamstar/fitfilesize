# FitFileSize Grafana Dashboard

`fitfilesize.json` is the Grafana dashboard for the FitFileSize cluster. It is stored as JSON in git so the dashboard is versioned alongside the code and Kubernetes manifests, and can be re-imported into any Grafana instance without rebuilding panels by hand.

## How to Import into Grafana Cloud

1. Open your Grafana Cloud workspace.
2. Go to **Dashboards > New > Import**.
3. Click **Upload dashboard JSON file** and select `deploy/k8s/monitoring/dashboard/fitfilesize.json`.
4. Under **Prometheus**, pick your Grafana Cloud Prometheus data source (the JSON uses a `${DS_PROMETHEUS}` input variable instead of a hard-coded data source ID, so Grafana prompts you to bind it on import).
5. Click **Import**.

The dashboard opens with a default time range of the last 1 hour and refreshes every 30 seconds.

## Panels and PromQL

Every query below uses PromQL (Prometheus Query Language, the language Prometheus and Grafana use to filter and aggregate time-series metrics). Metrics come from two places: the FitFileSize API and worker pods (scraped on their internal port 9100), and cAdvisor (the container resource monitor built into the Kubernetes kubelet).

### 1. HTTP Request Rate

Shows how many HTTP requests per second reach the API in total, plus separate lines for `2xx` (success), `4xx` (client errors such as invalid uploads or rate limits), and `5xx` (server errors).

```promql
sum(rate(fitpdf_http_requests_total[5m]))
sum(rate(fitpdf_http_requests_total{status=~"2.."}[5m]))
sum(rate(fitpdf_http_requests_total{status=~"4.."}[5m]))
sum(rate(fitpdf_http_requests_total{status=~"5.."}[5m]))
```

`fitpdf_http_requests_total` is a counter (a number that only goes up until the pod restarts). `rate(...[5m])` turns that counter into requests per second averaged over the last 5 minutes, and `sum(...)` adds all routes and methods together.

### 2. HTTP 5xx Error Rate

Shows the percentage of requests that returned a `5xx` server error, with a red threshold line at 1%.

```promql
(sum(rate(fitpdf_http_requests_total{status=~"5.."}[5m])) or vector(0))
  / sum(rate(fitpdf_http_requests_total[5m]))
```

A Prometheus counter series for `status="500"` does not exist until the first 500 error happens. Wrapping the numerator in `or vector(0)` keeps the graph at `0%` when the site is healthy instead of showing "No data".

### 3. HTTP Request Latency (p95 & p50) and Top Routes by p95 Latency

The time series plots `p95` (the 95th percentile, meaning 95% of requests finish faster than this number) alongside `p50` (the median, or typical request). The horizontal bar gauge ranks the slowest route templates by `p95`. Both exclude `/api/jobs/{job_id}/events` because Server-Sent Events (long-lived HTTP streams that push progress updates) stay open for minutes and would distort normal API latency.

```promql
histogram_quantile(0.95, sum by (le) (rate(fitpdf_http_request_duration_seconds_bucket[5m])))
histogram_quantile(0.50, sum by (le) (rate(fitpdf_http_request_duration_seconds_bucket[5m])))
topk(10, histogram_quantile(0.95, sum by (le, route) (rate(fitpdf_http_request_duration_seconds_bucket[5m]))))
```

`fitpdf_http_request_duration_seconds_bucket` is a histogram (a metric that counts how many observations fell into predefined duration buckets labeled by `le`, short for "less than or equal to"). `histogram_quantile` estimates a percentile from those bucket counts. Keeping `route` in `sum by (le, route)` computes one `p95` per matched route template, and `topk(10, ...)` keeps the 10 slowest routes.

### 4. Job Queue Length

Shows how many compression jobs are waiting (`queued`) or actively running (`running`) in Redis, stacked across both queues (`fitpdf` for visitor compressions and `fitpdf-prepare` for head-start runs).

```promql
sum by (queue, state) (fitpdf_queue_jobs)
```

`fitpdf_queue_jobs` is a gauge (a number that can go up or down), read from Redis whenever the API is scraped. KEDA (Kubernetes Event-Driven Autoscaling, the add-on that scales the worker Deployment from Redis) scales workers using the sum of these same four counts.

### 5. Worker Replicas (Stat and Time Series)

Shows the current number of healthy worker pods and their history over time. KEDA scales workers between a minimum of 1 (never 0, because `/health` returns 503 with no worker registered) and a maximum of 2 (capped by the 4 GB server memory budget).

```promql
count(up{namespace="fitfilesize", app="worker"} == 1)
```

`up` is a synthetic metric Prometheus creates for every scrape target (`1` when the scrape succeeded, `0` when it failed). Counting where `up == 1` for `app="worker"` gives the number of live worker pods.

### 6. Job Completions per Minute and Job Duration (p95 & p50)

The first panel shows finished worker jobs per minute grouped by `outcome` (`success`, `failure`, or `killed`, where `killed` means the forked RQ work-horse process died from a signal such as an out-of-memory kill). The second shows `p95` and `p50` job duration in seconds.

```promql
sum by (outcome) (rate(fitpdf_jobs_total[5m])) * 60
histogram_quantile(0.95, sum by (le) (rate(fitpdf_job_duration_seconds_bucket[5m])))
histogram_quantile(0.50, sum by (le) (rate(fitpdf_job_duration_seconds_bucket[5m])))
```

Multiplying `rate(...[5m])` (jobs per second) by `60` converts the rate to jobs per minute, which is easier to read for low-volume background jobs.

### 7. Pod Memory Usage and Namespace Memory Total (4 GB Box)

The time series plots working-set RAM (memory the Linux kernel cannot easily evict, which is what Kubernetes checks against a pod's memory limit) per pod in the `fitfilesize` namespace. Compare each line to its hard limit: `api` 1Gi, `worker` 1Gi, `redis` 256Mi, `cloudflared` 128Mi. The stat panel sums all pods in `fitfilesize` against the 4 GB host, turning yellow at 2.5 GiB and red at 3.2 GiB to leave headroom for k3s, KEDA, the metrics agent, and the OS.

```promql
sum by (pod) (container_memory_working_set_bytes{namespace="fitfilesize"})
sum(container_memory_working_set_bytes{namespace="fitfilesize"})
```

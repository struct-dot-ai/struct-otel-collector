# Struct Collector

The Struct Collector sends host, Kubernetes and service telemetry from your own
environment to [Struct](https://struct.ai). It is the upstream
[OpenTelemetry Collector (contrib)](https://github.com/open-telemetry/opentelemetry-collector-contrib)
with Struct's configuration: a base config that sends to Struct ingest, and presets
you add for what you run (hosts, Kubernetes, Docker, Postgres, MySQL, Redis, MongoDB,
Kafka, Redpanda, Temporal, NGINX, ClickHouse, Google Cloud Logging over Pub/Sub,
any Prometheus endpoint, and OTLP from your own applications).

Each release publishes three things under one version, `<upstream>-<n>`: the
upstream collector release it wraps, then Struct's revision of it.

| What | Where |
|---|---|
| Linux installer | `struct-otel-collector-install.sh` and its `.sha256`, on each [release](https://github.com/struct-dot-ai/struct-otel-collector/releases) |
| Container image | `docker.io/structai/struct-otel-collector:<version>`, for `linux/amd64` and `linux/arm64`. The same image is at `ghcr.io/struct-dot-ai/struct-otel-collector:<version>` |
| Helm chart | the chart repository `https://struct-dot-ai.github.io/struct-otel-collector`, chart `struct-otel-collector`, version `<version>` |

There is no `latest` image tag. Use the version of the
[latest release](https://github.com/struct-dot-ai/struct-otel-collector/releases/latest).

## Install

You need an ingest key from your Struct workspace. The key is never a command-line
argument: it travels in the environment, in a root-only file, or on standard input.

### Linux, with systemd

```bash
read -rs STRUCT_INGEST_KEY && export STRUCT_INGEST_KEY   # paste the key; nothing is shown
curl -fsSL https://struct.ai/install/collector.sh \
  | sudo --preserve-env=STRUCT_INGEST_KEY bash -s -- --presets hosts --environment production
```

Where `sudo` refuses `--preserve-env`, put the key in a root-only file first:

```bash
sudo sh -c 'umask 077 && cat > /root/struct-ingest-key'   # paste the key, then Ctrl-D
curl -fsSL https://struct.ai/install/collector.sh \
  | sudo bash -s -- --presets hosts --environment production --ingest-key-file /root/struct-ingest-key
```

`https://struct.ai/install/collector.sh` redirects to the installer of the
[latest release](https://github.com/struct-dot-ai/struct-otel-collector/releases/latest). To check the download
before running it, fetch `struct-otel-collector-install.sh.sha256` from that release and compare it
with `sha256sum`. The installer checks the
SHA-256 of the upstream collector it downloads. `--dry-run` shows what it would do,
`--uninstall` removes it, and `--help` lists every option and preset.

### Kubernetes

```bash
helm repo add struct https://struct-dot-ai.github.io/struct-otel-collector
helm repo update
printf '%s' "$STRUCT_INGEST_KEY" | helm install struct-otel-collector struct/struct-otel-collector \
  --version <version> --namespace struct --create-namespace --set-file ingest.key=/dev/stdin \
  --set environment=production --set clusterName=prod-1
```

Helm reads `<upstream>-<n>` as a pre-release, so `--version` is required. The chart
deploys the Docker Hub image; to pull the copy on GitHub's registry instead, add
`--set image.repository=ghcr.io/struct-dot-ai/struct-otel-collector`.

### Docker

```bash
docker run -e STRUCT_INGEST_KEY structai/struct-otel-collector:<version> \
  --config=/etc/struct-otel-collector/config.yaml \
  --config=/etc/struct-otel-collector/presets/hosts.yaml
```

Each preset is one more `--config` argument. If Docker Hub's limits on anonymous pulls
get in the way, use `ghcr.io/struct-dot-ai/struct-otel-collector:<version>`, the same
image.

## Google Cloud Logging over Pub/Sub (`gcp-pubsub-logs`)

The `gcp-pubsub-logs` preset reads Cloud Logging `LogEntry` JSON messages from a
Google Cloud Pub/Sub pull subscription (Cloud Run request and stdout/stderr logs,
GKE, Cloud Functions, GCE, load balancers, audit logs) and forwards them to Struct.

### 1. Set up GCP (sink, topic, subscription, IAM)

```bash
PROJECT_ID="my-gcp-project"
TOPIC="struct-logs"
SUBSCRIPTION="struct-logs-sub"
COLLECTOR_SA="struct-collector@${PROJECT_ID}.iam.gserviceaccount.com"

# 1. Create a Pub/Sub topic and a dedicated Pull subscription.
#    If you already export Cloud Logging to a topic for another tool (e.g. Datadog),
#    you can create a second subscription on that existing topic to run side by side.
gcloud pubsub topics create "$TOPIC" --project="$PROJECT_ID"
gcloud pubsub subscriptions create "$SUBSCRIPTION" \
  --topic="$TOPIC" \
  --project="$PROJECT_ID"

# 2. Create a Cloud Logging sink targeting the topic (omit --log-filter to export all logs)
#    and grant its writer identity permission to publish.
gcloud logging sinks create struct-pubsub-sink \
  "pubsub.googleapis.com/projects/${PROJECT_ID}/topics/${TOPIC}" \
  --project="$PROJECT_ID" \
  --log-filter='resource.type="cloud_run_revision"'

SINK_WRITER="$(gcloud logging sinks describe struct-pubsub-sink \
  --project="$PROJECT_ID" --format='value(writerIdentity)')"
gcloud pubsub topics add-iam-policy-binding "$TOPIC" \
  --project="$PROJECT_ID" \
  --member="$SINK_WRITER" \
  --role="roles/pubsub.publisher"

# 3. Grant the collector's service account Pub/Sub Subscriber on the subscription.
gcloud pubsub subscriptions add-iam-policy-binding "$SUBSCRIPTION" \
  --project="$PROJECT_ID" \
  --member="serviceAccount:${COLLECTOR_SA}" \
  --role="roles/pubsub.subscriber"
```

### 2. Run the collector

On GCE, GKE (with Workload Identity), or Cloud Run, the collector uses Application
Default Credentials (ADC) automatically. Outside GCP, mount a service account JSON
key file readable by the collector and set `GOOGLE_APPLICATION_CREDENTIALS` to its path.

**Docker or Cloud Run:**

```bash
docker run \
  -e STRUCT_INGEST_KEY \
  -e OTEL_RESOURCE_ATTRIBUTES="deployment.environment.name=production,deployment.environment=production" \
  -e STRUCT_COLLECTOR_RESOURCE_DETECTORS='[env]' \
  -e STRUCT_GCP_PUBSUB_PROJECT="my-gcp-project" \
  -e STRUCT_GCP_PUBSUB_SUBSCRIPTION="projects/my-gcp-project/subscriptions/struct-logs-sub" \
  -e GOOGLE_APPLICATION_CREDENTIALS="/var/secrets/gcp/key.json" \
  -v /path/to/key.json:/var/secrets/gcp/key.json:ro \
  structai/struct-otel-collector:<version> \
  --config=/etc/struct-otel-collector/config.yaml \
  --config=/etc/struct-otel-collector/presets/gcp-pubsub-logs.yaml
```

Omit `-e GOOGLE_APPLICATION_CREDENTIALS` and `-v ...` on Cloud Run or GCE when using
an attached service account. Setting `STRUCT_COLLECTOR_RESOURCE_DETECTORS='[env]'`
prevents the collector container's own host or instance attributes from being stamped
onto logs forwarded for other services.

**GKE (Helm chart):**

Add `gcp-pubsub-logs` to `cluster.presets`, pass `STRUCT_GCP_PUBSUB_SUBSCRIPTION` in
`cluster.env`, and bind the cluster `ServiceAccount` with GKE Workload Identity
(`cluster.serviceAccountAnnotations`), or mount a key Secret with `cluster.extraVolumes`
and `cluster.extraVolumeMounts`:

```yaml
cluster:
  presets:
    - kubernetes-cluster
    - gcp-pubsub-logs
  serviceAccountAnnotations:
    iam.gke.io/gcp-service-account: struct-collector@my-gcp-project.iam.gserviceaccount.com
  env:
    - name: STRUCT_GCP_PUBSUB_SUBSCRIPTION
      value: projects/my-gcp-project/subscriptions/struct-logs-sub
```

**Linux (`install.sh`):**

```bash
STRUCT_INGEST_KEY="pk-..." \
STRUCT_GCP_PUBSUB_SUBSCRIPTION="projects/my-gcp-project/subscriptions/struct-logs-sub" \
GOOGLE_APPLICATION_CREDENTIALS="/etc/struct-otel-collector/gcp-key.json" \
  sudo --preserve-env=STRUCT_INGEST_KEY,STRUCT_GCP_PUBSUB_SUBSCRIPTION,GOOGLE_APPLICATION_CREDENTIALS \
  bash struct-otel-collector-install.sh --presets gcp-pubsub-logs --environment production
```

### What it maps and operating notes

- **Decoding**: Uses the built-in `google_cloud_logentry_encoding` extension to decode
  `LogEntry` JSON into OpenTelemetry logs (timestamps, severity, trace/span IDs for
  log-to-trace correlation, `httpRequest` fields, `sourceLocation`, `gcp.project`,
  `cloud.resource_id` from `logName`, `gcp.resource_type`, and `gcp.label.*`).
- **Resource mapping**: Sets `service.name` from `resource.labels.service_name` (Cloud
  Run), `job_name` (Cloud Run jobs), `function_name` (Cloud Functions), `module_id` (App
  Engine), or `container_name` / `pod_name` (GKE), falling back to
  `STRUCT_GCP_PUBSUB_LOGS_SERVICE_NAME` (`gcp-logs`). Sets `cloud.provider` (`gcp`),
  `cloud.account.id`, `cloud.region`, `cloud.availability_zone`, `k8s.*`, and `host.id`
  when present in the `LogEntry`.
- **Structured `jsonPayload`**: Lifts top-level keys of `jsonPayload` into log record
  attributes and promotes `message` or `msg` to the log body.
- **Scaling and cost**: Multiple collector replicas can share one pull subscription;
  Pub/Sub load-balances messages across them. Run the collector in the same GCP region as
  your logs and Pub/Sub traffic to avoid cross-region egress charges. See the header of
  `config/presets/gcp-pubsub-logs.yaml` for flow-control tuning settings.

## What is in this repository

| Path | What |
|---|---|
| `Dockerfile` | The image: the upstream collector with `config/` baked in |
| `config/config.yaml`, `config/presets/` | The base config and one file per preset |
| `chart/struct-otel-collector/` | The Helm chart |
| `install/install.sh` | The Linux installer; `scripts/build-installer.py` builds the single-file version a release publishes |
| `scripts/release.py`, `scripts/publish.sh` | The release rules and checks, and the release commands |
| `tests/` | The tests below |

## Development

The tests need Python 3.10 or later, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
uv run python tests/test_install.py      # the installer, no Docker
uv run python tests/test_configs.py      # every config and preset through the collector's own validate
uv run python tests/test_chart.py        # the Helm chart
uv run python tests/test_end_to_end.py   # the built image against a stand-in for Struct ingest
uv run --group dev python -m pytest -q tests/test_release.py   # the release rules
```

`tests/manual_presets_live.py` and `tests/manual_install_live.py` run presets against real
services and the installer under systemd, in containers. CI runs the default tests on every
pull request.

The upstream version is pinned in three places that change together: `FROM` in the
`Dockerfile`, `UPSTREAM_VERSION` and its checksums in `install/install.sh`, and the chart's
version.

## Releasing

A maintainer sets `version` and `appVersion` in `chart/struct-otel-collector/Chart.yaml` to
the next `<upstream>-<n>`, merges that to `main`, and pushes the tag `v<version>` on that
commit. The [release workflow](.github/workflows/release.yml) checks the tag, runs the tests,
and waits for a second maintainer to approve. It then pushes the image to Docker Hub and to
GitHub's registry, publishes the chart to the chart repository, and releases the installer
last.

## Help

Documentation is at [docs.struct.ai](https://docs.struct.ai).

## License

Apache License 2.0; see [LICENSE](LICENSE). The image contains the upstream
OpenTelemetry Collector, which is also licensed under Apache License 2.0.

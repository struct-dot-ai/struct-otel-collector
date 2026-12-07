# Struct Collector

The Struct Collector sends host, Kubernetes and service telemetry from your own
environment to [Struct](https://struct.ai). It is the upstream
[OpenTelemetry Collector (contrib)](https://github.com/open-telemetry/opentelemetry-collector-contrib)
with Struct's configuration: a base config that sends to Struct ingest, and presets
you add for what you run (hosts, Kubernetes, Docker, Postgres, MySQL, Redis, MongoDB,
Kafka, Redpanda, Temporal, NGINX, ClickHouse, any Prometheus endpoint, OTLP from
your own applications, and a copy of what a Datadog Agent sends).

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

## Copy from a Datadog Agent (`datadog-copy`)

For services that already send to Datadog. The Datadog Agent can send each payload it
sends to Datadog once more, unchanged, to a second address: its "additional endpoints"
settings. The `datadog-copy` preset makes the Struct Collector that second address. It
turns the Agent's traces, logs and metrics into OpenTelemetry and sends them to Struct
with the collector's ingest key. The applications, their Datadog libraries and what the
Agent sends to Datadog stay as they are.

Run the collector near the Agent, not across the internet: it answers the Agent at once
and holds data on disk while Struct ingest cannot be reached. Also set the Agent's trace
connection limit as step 2 shows: without it, a collector that stops answering makes the
Agent drop spans it sends to Datadog as well.

It needs Datadog Agent 7.8x or later and this collector from upstream 0.166.0: the
Agent's newer trace format arrives as zero spans on older collectors. Datadog documents
additional endpoints for sending to several Datadog organisations; sending to another
address works, but Datadog does not promise to keep it working.

### 1. Run the collector

The preset listens on `127.0.0.1:8226` (`STRUCT_DATADOG_ENDPOINT`), so it is reachable
from the same machine or pod only. Port 8226, not the Agent's own 8126, so both fit on
one host. The receiver accepts any API key: open it to other machines (`0.0.0.0:8226`)
only on a network you trust.

On a Linux host that runs the Agent:

```bash
curl -fsSL https://struct.ai/install/collector.sh \
  | sudo --preserve-env=STRUCT_INGEST_KEY bash -s -- --presets datadog-copy --environment production
```

With Docker, next to an Agent container on the same Docker network:

```bash
docker run -d --name struct-collector --network <agent-network> -e STRUCT_INGEST_KEY \
  -e STRUCT_DATADOG_ENDPOINT=0.0.0.0:8226 structai/struct-otel-collector:<version> \
  --config=/etc/struct-otel-collector/config.yaml \
  --config=/etc/struct-otel-collector/presets/datadog-copy.yaml
```

In Kubernetes, run it as its own Deployment with a Service in front, in the namespace that
holds the ingest key Secret (the Helm chart above creates `struct-otel-collector` with the key
under `ingest-key`):

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: struct-datadog-copy
  namespace: struct
spec:
  replicas: 2
  selector:
    matchLabels: {app: struct-datadog-copy}
  template:
    metadata:
      labels: {app: struct-datadog-copy}
    spec:
      securityContext: {runAsNonRoot: true, runAsUser: 10001, runAsGroup: 10001, fsGroup: 10001}
      containers:
        - name: collector
          image: docker.io/structai/struct-otel-collector:<version>
          args:
            - --config=/etc/struct-otel-collector/config.yaml
            - --config=/etc/struct-otel-collector/presets/datadog-copy.yaml
          env:
            - name: STRUCT_INGEST_KEY
              valueFrom: {secretKeyRef: {name: struct-otel-collector, key: ingest-key}}
            - name: STRUCT_DATADOG_ENDPOINT
              value: 0.0.0.0:8226
            - name: STRUCT_COLLECTOR_RESOURCE_DETECTORS
              value: "[env]"
          ports:
            - {name: datadog, containerPort: 8226}
            - {name: health, containerPort: 13133}
          readinessProbe: {httpGet: {path: /, port: health}}
          resources:
            requests: {cpu: 100m, memory: 200Mi}
            limits: {memory: 512Mi}
          volumeMounts:
            - {name: state, mountPath: /var/lib/struct-otel-collector}
      volumes:
        - {name: state, emptyDir: {}}
---
apiVersion: v1
kind: Service
metadata:
  name: struct-datadog-copy
  namespace: struct
spec:
  selector: {app: struct-datadog-copy}
  ports:
    - {name: datadog, port: 8226, targetPort: datadog}
```

The Agents then send to `struct-datadog-copy.struct.svc.cluster.local:8226`.

On Cloud Run, add the collector as a second container (a sidecar) in the same service.
Containers in one Cloud Run instance share one network, so the default `127.0.0.1:8226`
works. Make the application container depend on the collector so the collector starts first.

### 2. Point the Agent at it

Set these on the Agent, with the collector's address in place of `<collector>`: `127.0.0.1`
when both run on one machine. Write `127.0.0.1`, not `localhost`: the Agent can resolve
`localhost` to the IPv6 address `::1`, where the collector does not listen. The API key
in them is required by the Agent but not checked by the collector, which sends to Struct
with its own ingest key: any non-empty value works, and the ingest key does not need to be
on the Agent.

A host or Kubernetes Agent (environment of the Agent's containers, for example `datadog.env`
in Datadog's Helm chart, or `DD_` variables in the Agent's systemd environment):

```bash
DD_APM_ADDITIONAL_ENDPOINTS='{"http://<collector>:8226": ["struct"]}'     # traces
DD_ADDITIONAL_ENDPOINTS='{"http://<collector>:8226": ["struct"]}'         # metrics
DD_LOGS_CONFIG_FORCE_USE_HTTP=true                                        # logs over HTTP, never TCP
DD_LOGS_CONFIG_ADDITIONAL_ENDPOINTS='[{"api_key": "struct", "Host": "<collector>", "Port": 8226, "use_ssl": false, "is_reliable": false}]'   # logs
DD_APM_CONFIG_TRACE_WRITER_CONNECTION_LIMIT=100                           # Datadog keeps every span if the collector stops answering
```

The same in `datadog.yaml`:

```yaml
additional_endpoints:
  "http://<collector>:8226": ["struct"]
apm_config:
  additional_endpoints:
    "http://<collector>:8226": ["struct"]
  trace_writer:
    connection_limit: 100
logs_config:
  force_use_http: true
  additional_endpoints:
    - {api_key: struct, Host: <collector>, Port: 8226, use_ssl: false, is_reliable: false}
```

`force_use_http` keeps logs on HTTP: without it the Agent can fall back to TCP, a form the
collector cannot read. `is_reliable: false` makes the copy best effort: the Agent
drops a copy it cannot deliver rather than retrying it.

`trace_writer.connection_limit` protects the spans the Agent sends to Datadog. The Agent's
trace writer holds one waiting payload per destination and splits its connections (5 by
default) between Datadog and the copy, so the copy gets 2. When the collector stops
answering (every replica gone or frozen), each send to it waits 10 seconds and is tried
4 times. The copy's 2 connections fill up, the writer stops, and the Agent refuses new
spans from the applications (`429 Too Many Requests`), so Datadog loses them too. With
100, each destination gets 50 connections: a copy that never answers then takes up to
50 waiting payloads while Datadog's payloads go out as usual. That covers an Agent
sending up to about one trace payload a second (the Agent sends one every 5 seconds, or
sooner each 3.2 MB). Each waiting payload stays in the Agent's memory until it is sent
or dropped.

In a test on Kubernetes (k3s) with Agent 7.86 and two collector replicas, at 400 spans a
second, the copy collector was killed, scaled to 0, frozen for 60 seconds and for
5 minutes, slowed by 3 seconds, restarted with a rolling update, crashed in one replica and
lost one pod. Without the setting, Datadog lost 6 to 11 percent of the spans sent in a run
with a 60-second outage and 35 percent with a 5-minute outage. With it, Datadog received
every span in every case, with no duplicates and no errors in the applications, for both
`is_reliable` settings, and Datadog's logs and metrics stayed complete. The copy loses
what is sent while the collector is down (64 percent of the spans in the 5-minute freeze),
and can receive some spans, logs and metric points twice after an outage or a slowdown.

serverless-init (Cloud Run), in the application container's environment, with the collector
as a sidecar:

```bash
DD_APM_ADDITIONAL_ENDPOINTS='{"http://127.0.0.1:8226": ["struct"]}'
DD_ADDITIONAL_ENDPOINTS='{"http://127.0.0.1:8226": ["struct"]}'
DD_LOGS_CONFIG_ADDITIONAL_ENDPOINTS='[{"api_key": "struct", "Host": "127.0.0.1", "Port": 8226, "use_ssl": false, "is_reliable": true}]'
DD_APM_CONFIG_TRACE_WRITER_CONNECTION_LIMIT=100
```

Here the log copy is `is_reliable: true`, unlike on a full Agent. serverless-init 1.12.1
with an `is_reliable: false` log copy delivered only part of the log lines, to Datadog as
well as to the copy (in a test of 6,001 lines, Datadog received 3,752 to 4,761 of them,
whether the copy went to this collector or to a second Datadog intake); with
`is_reliable: true` both received all 6,001. serverless-init sends synchronously, so a copy
that is slow or refuses makes it lose Datadog data too: that is why the collector runs
beside it rather than across the internet. serverless-init always sends logs over HTTP, so
it needs no `force_use_http`. In a local test of serverless-init 1.12.1 with the collector
frozen for 60 seconds, the connection limit kept every span in Datadog (without it 7 percent
were lost), but Datadog received 8,040 of the run's 36,000 spans twice.

The Agent sends host metadata to `/intake/`, which the collector does not accept. The Agent
logs `405 Method Not Allowed ... /intake/` now and then and retries; nothing else is
affected.

### What arrives in Struct

Struct receives what the Agent keeps after sampling, the same as Datadog.

| Datadog | In Struct |
|---|---|
| Spans | One span each, with the same trace ID (128-bit), span ID and parent, timing, error status (as `ERROR`, with `error.message`, `error.type` and `error.stack` attributes) and tags. The span name is Datadog's operation name; the resource is the attribute `dd.span.Resource`. `env` and `version` become `deployment.environment.name` and `service.version`. The span type (`web`, `sql`) is not kept; `web` gives kind server. A span whose service differs from its parent's is filed under the base service, with its own as the span attribute `service.name` (ddtrace for Python); with dd-trace for Node.js its own service is lost |
| JSON log lines | The message becomes the body, the other fields attributes, the level the severity, and `dd.trace_id`/`dd.span_id` the trace link. The preset also reads pino and bunyan lines (`msg`, a numeric `level`, a nested `dd` object). Datadog's log pipelines (parsers, remappers) do not run |
| DogStatsD count | A delta sum per 10-second interval, not marked monotonic, with the attribute `datadog.metric.as_type=rate`; its values add up to the count |
| Gauge, set | A gauge; a set is the number of distinct values in the interval |
| Histogram | Gauges `.avg`, `.median`, `.max`, `.95percentile` and a delta sum `.count`, as the Agent computes them |
| Distribution | A delta exponential histogram with the count, sum, minimum and maximum |
| Tags | Attributes. `env`, `service`, `version`, `host` and some others (such as `region` to `cloud.region`) become resource attributes |
| The Agent's own metrics | Left out by default: `datadog.*` (the Agent's telemetry) and `system.*`, `ntp.*` (its built-in host checks), about 200 names. `STRUCT_DATADOG_AGENT_METRICS=keep` sends them. Metrics from other Agent integrations pass through |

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

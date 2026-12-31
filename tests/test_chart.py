"""The Helm chart lints, renders, and what it renders runs on the image.

Helm is run from a pinned container image, so no local install is needed. The
rendered DaemonSet and Deployment are then taken at their word: the arguments
and environment each one gives the collector are passed to the collector's own
`validate` on the image this checkout builds.

Requires Docker.

Usage:
    uv run python tests/test_chart.py
    # Or: uv run pytest tests/test_chart.py -v
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import ssl
import subprocess
import tarfile
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml
from harness import (
    CONFIG_DIR,
    CHART_DIR,
    PACKAGE_DIR,
    PRESETS_DIR,
    RUN_ID,
    build_image,
    docker,
    docker_command,
    env_args,
    kubernetes_args,
    wait_for,
    remove_image,
    remove_work_dir,
    run_tests,
    validate,
)

HELM_IMAGE = "alpine/helm:3.16.4"
KEY = "pk-chart-test"
READ_ONLY_VERBS = {"get", "list", "watch"}


def helm(*args: str):
    """Run Helm on the chart, named `/chart` in the arguments.

    Uses a `helm` on PATH when there is one (GitHub's runners ship it), so CI pulls
    nothing for it; otherwise the pinned image. STRUCT_TEST_HELM_IMAGE=1 forces the image.
    """
    if shutil.which("helm") and not os.environ.get("STRUCT_TEST_HELM_IMAGE"):
        local = [str(CHART_DIR) if arg == "/chart" else arg for arg in args]
        return subprocess.run(["helm", *local], check=False, capture_output=True, text=True, timeout=120)
    return docker("run", "--rm", "-v", f"{CHART_DIR}:/chart:ro", HELM_IMAGE, *args)


def render(*set_args: str, expect_failure: bool = False) -> list[dict[str, Any]]:
    flags: list[str] = []
    for item in set_args:
        flags += (["--set-json", item[5:]] if item.startswith("json:") else ["--set", item])
    result = helm("template", "demo", "/chart", "--namespace", "struct", *flags)
    if expect_failure:
        assert result.returncode != 0, "the chart rendered when it should have refused"
        return [{"error": result.stderr}]
    assert result.returncode == 0, f"helm template failed:\n{result.stdout}\n{result.stderr}"
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


def one(docs: list[dict], kind: str, suffix: str = "") -> dict:
    matches = [d for d in docs if d["kind"] == kind and d["metadata"]["name"].endswith(suffix)]
    assert len(matches) == 1, f"expected one {kind} ending {suffix!r}, got {[d['metadata']['name'] for d in matches]}"
    return matches[0]


def container(workload: dict) -> dict:
    containers = workload["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    return containers[0]


def env_by_name(workload: dict) -> dict[str, dict]:
    return {entry["name"]: entry for entry in container(workload)["env"]}


def literal_env(workload: dict) -> dict[str, str]:
    """The container's environment as the collector would see it, with stand-ins for
    the values Kubernetes fills in from the Secret and from the pod's own fields."""
    stand_ins = {"metadata.name": "pod-1", "metadata.namespace": "struct", "spec.nodeName": "node-1",
                 "status.hostIP": "10.255.255.2"}
    env: dict[str, str] = {}
    for name, entry in env_by_name(workload).items():
        if "value" in entry:
            # As Kubernetes does: $(NAME) is a variable defined earlier in the list.
            env[name] = re.sub(r"\$\(([A-Z0-9_]+)\)", lambda found: env.get(found.group(1), found.group(0)), entry["value"])
        elif "secretKeyRef" in entry["valueFrom"]:
            env[name] = KEY
        else:
            env[name] = stand_ins[entry["valueFrom"]["fieldRef"]["fieldPath"]]
    return env


def test_chart_lints() -> None:
    result = helm("lint", "/chart", "--strict", "--set", f"ingest.key={KEY}")
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


def test_default_render_has_a_collector_per_node_and_one_for_the_cluster() -> None:
    docs = render(f"ingest.key={KEY}", "environment=production", "clusterName=prod-1")
    kinds = sorted(d["kind"] for d in docs)
    assert kinds == ["ClusterRole", "ClusterRole", "ClusterRoleBinding", "ClusterRoleBinding", "DaemonSet",
                     "Deployment", "Secret", "ServiceAccount", "ServiceAccount"], kinds

    node, cluster = one(docs, "DaemonSet"), one(docs, "Deployment")
    assert container(node)["args"] == [
        "--config=/etc/struct-otel-collector/config.yaml",
        "--config=/etc/struct-otel-collector/presets/kubernetes-node.yaml",
    ]
    assert container(cluster)["args"] == [
        "--config=/etc/struct-otel-collector/config.yaml",
        "--config=/etc/struct-otel-collector/presets/kubernetes-cluster.yaml",
    ]
    assert cluster["spec"]["replicas"] == 1, "a second cluster collector would send everything twice"

    secret = one(docs, "Secret")
    assert secret["stringData"] == {"ingest-key": KEY}
    for workload in (node, cluster):
        env = env_by_name(workload)
        # The key reaches the pod from the Secret, never as a literal in the pod spec.
        assert env["STRUCT_INGEST_KEY"]["valueFrom"]["secretKeyRef"] == {
            "name": secret["metadata"]["name"], "key": "ingest-key"}
        assert KEY not in yaml.safe_dump(workload)
        assert env["STRUCT_INGEST_URL"]["value"] == "https://ingest.struct.ai"
        security = container(workload)["securityContext"]
        assert security["allowPrivilegeEscalation"] is False and security["readOnlyRootFilesystem"] is True
        mounts = {m["mountPath"] for m in container(workload)["volumeMounts"]}
        assert "/var/lib/struct-otel-collector" in mounts, "a read-only root filesystem needs the state directory mounted"

    node_env = env_by_name(node)
    assert node_env["K8S_NODE_NAME"]["valueFrom"]["fieldRef"]["fieldPath"] == "spec.nodeName"
    assert node_env["K8S_NODE_IP"]["valueFrom"]["fieldRef"]["fieldPath"] == "status.hostIP"
    node_mounts = {m["mountPath"]: m for m in container(node)["volumeMounts"]}
    assert node_mounts["/var/log/pods"]["readOnly"] is True
    assert cluster["spec"]["template"]["spec"]["securityContext"]["runAsNonRoot"] is True


def test_identity_is_the_node_for_the_node_collector_and_the_cluster_for_the_cluster_collector() -> None:
    docs = render(f"ingest.key={KEY}", "environment=production", "clusterName=prod-1")
    node, cluster = one(docs, "DaemonSet"), one(docs, "Deployment")
    shared = "deployment.environment.name=production,deployment.environment=production,k8s.cluster.name=prod-1"

    # The node collector names its node, which Kubernetes fills in from the pod's own field.
    # `env` is the first detector, so this wins over the pod name the system detector finds.
    node_env = env_by_name(node)
    assert node_env["OTEL_RESOURCE_ATTRIBUTES"]["value"] == (
        f"{shared},k8s.node.name=$(K8S_NODE_NAME),host.name=$(K8S_NODE_NAME)")
    names = [entry["name"] for entry in container(node)["env"]]
    assert names.index("K8S_NODE_NAME") < names.index("OTEL_RESOURCE_ATTRIBUTES"), (
        "Kubernetes only expands $(K8S_NODE_NAME) when it is defined earlier in the list")
    assert "STRUCT_COLLECTOR_RESOURCE_DETECTORS" not in node_env, "on a node the cloud detectors find the node"

    # The cluster collector carries no host at all: only what the environment says.
    cluster_env = env_by_name(cluster)
    assert cluster_env["OTEL_RESOURCE_ATTRIBUTES"]["value"] == shared
    assert cluster_env["STRUCT_COLLECTOR_RESOURCE_DETECTORS"]["value"] == "[env]"
    base = yaml.safe_load((CONFIG_DIR / "config.yaml").read_text())
    detectors = base["processors"]["resource_detection/struct"]["detectors"]
    assert detectors == "${env:STRUCT_COLLECTOR_RESOURCE_DETECTORS:-[env, system, ec2, ecs, gcp, azure]}", detectors

    # With no environment and no cluster name the node still names itself.
    bare = render(f"ingest.key={KEY}")
    assert env_by_name(one(bare, "DaemonSet"))["OTEL_RESOURCE_ATTRIBUTES"]["value"] == (
        "k8s.node.name=$(K8S_NODE_NAME),host.name=$(K8S_NODE_NAME)")
    assert "OTEL_RESOURCE_ATTRIBUTES" not in env_by_name(one(bare, "Deployment"))


KUBELET_PROBE = f"struct-otel-collector-test-kubelet-{RUN_ID}"


def kubelet_scrape_error(endpoint: str) -> str:
    """Run the kubernetes-node preset's kubelet receiver, exactly as the preset defines it,
    against `endpoint` where no kubelet answers, and return the error of its first scrape."""
    receiver = yaml.safe_load((PRESETS_DIR / "kubernetes-node.yaml").read_text())["receivers"]["kubelet_stats"]
    config = yaml.safe_dump({
        "receivers": {"kubelet_stats": receiver}, "exporters": {"debug": {}},
        "service": {"telemetry": {"metrics": {"level": "none"}},
                    "pipelines": {"metrics": {"receivers": ["kubelet_stats"], "exporters": ["debug"]}}},
    })
    env = {"STRUCT_TEST_CONFIG": config, "STRUCT_KUBELET_ENDPOINT": endpoint, "K8S_NODE_NAME": "node-1",
           "STRUCT_KUBERNETES_INTERVAL": "1s"}
    docker("rm", "-f", KUBELET_PROBE)
    try:
        docker("run", "-d", "--name", KUBELET_PROBE, *env_args(env), *kubernetes_args(), build_image(),
               "--config=env:STRUCT_TEST_CONFIG", check=True)

        def failed_scrape() -> str | None:
            logs = docker("logs", KUBELET_PROBE)
            for line in ((logs.stderr or "") + (logs.stdout or "")).splitlines():
                if "call to /stats/summary endpoint failed" in line:
                    return line
            return None

        return wait_for(failed_scrape, timeout=60, what=f"the kubelet receiver's first scrape of {endpoint}", interval=0.5)
    finally:
        docker("rm", "-f", KUBELET_PROBE)


def test_the_kubelet_is_reached_at_the_nodes_address_and_ipv6_can_be_bracketed() -> None:
    def kubelet(*extra: str) -> tuple[dict, dict[str, str]]:
        node = one(render(f"ingest.key={KEY}", *extra), "DaemonSet")
        names = [entry["name"] for entry in container(node)["env"]]
        assert names.index("K8S_NODE_IP") < names.index("STRUCT_KUBELET_ENDPOINT"), "$(K8S_NODE_IP) must be defined first"
        return node, env_by_name(node)

    node, env = kubelet()
    assert env["STRUCT_KUBELET_ENDPOINT"]["value"] == "https://$(K8S_NODE_IP):10250"
    assert literal_env(node)["STRUCT_KUBELET_ENDPOINT"] == "https://10.255.255.2:10250"

    # An IPv6 node address is only a valid URL host in brackets, and an IPv4 one only without,
    # so the form is the cluster's to choose.
    node, env = kubelet("node.kubeletEndpoint=https://[$(K8S_NODE_IP)]:10250")
    assert env["STRUCT_KUBELET_ENDPOINT"]["value"] == "https://[$(K8S_NODE_IP)]:10250"

    # `validate` accepts any string here, so the forms are checked where they fail: the
    # receiver's first scrape, with no kubelet to answer. Without brackets the URL cannot be
    # parsed; with them the request is made to that address.
    bare = kubelet_scrape_error("https://2001:db8::1:10250")
    assert "invalid port" in bare, bare
    bracketed = kubelet_scrape_error("https://[2001:db8::1]:10250")
    assert "invalid port" not in bracketed and "https://[2001:db8::1]:10250/stats/summary" in bracketed, bracketed

    error = render(f"ingest.key={KEY}", "node.kubeletEndpoint=", expect_failure=True)[0]["error"]
    assert "node.kubeletEndpoint is required" in error, error


def test_the_node_collector_reads_pod_logs_and_nothing_else_of_the_node() -> None:
    docs = render(f"ingest.key={KEY}")
    node = one(docs, "DaemonSet")
    host_paths = {volume["hostPath"]["path"] for volume in node["spec"]["template"]["spec"]["volumes"] if "hostPath" in volume}
    assert host_paths == {"/var/log/pods", "/var/lib/docker/containers", "/var/lib/struct-otel-collector"}, host_paths
    spec = node["spec"]["template"]["spec"]
    assert not spec.get("hostNetwork") and not spec.get("hostPID"), "the node collector stays in its own namespaces"
    assert container(node)["securityContext"]["capabilities"] == {"drop": ["ALL"], "add": ["DAC_READ_SEARCH"]}

    # The hosts preset describes the machine the collector runs on. In a pod that is the pod.
    for half in ("node", "cluster"):
        error = render(f"ingest.key={KEY}", f'json:{half}.presets=["kubernetes-{half}","hosts"]', expect_failure=True)[0]["error"]
        assert "hosts preset is for the Linux install" in error, error


def test_rbac_is_read_only_and_each_collector_has_its_own_account() -> None:
    docs = render(f"ingest.key={KEY}")
    roles = [d for d in docs if d["kind"] == "ClusterRole"]
    for role in roles:
        for rule in role["rules"]:
            assert set(rule["verbs"]) <= READ_ONLY_VERBS, f"{role['metadata']['name']}: {rule}"
            assert "secrets" not in rule["resources"], "the collector never reads Secrets"
    node_role = one(docs, "ClusterRole", "-node")
    assert {"apiGroups": [""], "resources": ["nodes/stats"], "verbs": ["get"]} in node_role["rules"]
    # Everything the node collector may read: its node's stats, and pods and namespaces.
    assert sorted(resource for rule in node_role["rules"] for resource in rule["resources"]) == [
        "namespaces", "nodes/stats", "pods"], node_role["rules"]
    cluster_role = one(docs, "ClusterRole", "-cluster")
    assert any("events.k8s.io" in rule["apiGroups"] for rule in cluster_role["rules"])

    for component, kind in (("node", "DaemonSet"), ("cluster", "Deployment")):
        account = one(docs, kind)["spec"]["template"]["spec"]["serviceAccountName"]
        assert account.endswith(f"-{component}")
        assert one(docs, "ServiceAccount", f"-{component}")["metadata"]["name"] == account
        binding = one(docs, "ClusterRoleBinding", f"-{component}")
        assert binding["roleRef"]["name"] == one(docs, "ClusterRole", f"-{component}")["metadata"]["name"]
        assert binding["subjects"] == [{"kind": "ServiceAccount", "name": account, "namespace": "struct"}]


def test_the_key_is_required_unless_a_secret_is_named() -> None:
    error = render(expect_failure=True)[0]["error"]
    assert "ingest.key" in error and "ingest.existingSecret" in error, error

    docs = render("ingest.existingSecret=my-secret", "ingest.existingSecretKey=key")
    assert not [d for d in docs if d["kind"] == "Secret"], "no Secret is created when one is named"
    for kind in ("DaemonSet", "Deployment"):
        reference = env_by_name(one(docs, kind))["STRUCT_INGEST_KEY"]["valueFrom"]["secretKeyRef"]
        assert reference == {"name": "my-secret", "key": "key"}


def test_each_half_can_be_switched_off() -> None:
    docs = render(f"ingest.key={KEY}", "node.enabled=false")
    assert not [d for d in docs if d["kind"] == "DaemonSet"]
    assert not [d for d in docs if d["metadata"]["name"].endswith("-node")], "node-only objects were still rendered"
    docs = render(f"ingest.key={KEY}", "cluster.enabled=false")
    assert not [d for d in docs if d["kind"] == "Deployment"]
    assert not [d for d in docs if d["metadata"]["name"].endswith("-cluster")]


def test_presets_settings_and_extra_config_reach_the_collector() -> None:
    docs = render(
        f"ingest.key={KEY}",
        'json:cluster.presets=["kubernetes-cluster","redis"]',
        'json:cluster.env=[{"name":"STRUCT_REDIS_ENDPOINT","value":"redis.default.svc:6379"}]',
        'json:cluster.extraConfig={"processors":{"memory_limiter":{"limit_mib":300}}}',
    )
    cluster = one(docs, "Deployment")
    assert container(cluster)["args"] == [
        "--config=/etc/struct-otel-collector/config.yaml",
        "--config=/etc/struct-otel-collector/presets/kubernetes-cluster.yaml",
        "--config=/etc/struct-otel-collector/presets/redis.yaml",
        "--config=/etc/struct-otel-collector-extra/extra.yaml",
    ]
    assert env_by_name(cluster)["STRUCT_REDIS_ENDPOINT"]["value"] == "redis.default.svc:6379"
    extra = one(docs, "ConfigMap", "-cluster-extra")
    assert yaml.safe_load(extra["data"]["extra.yaml"]) == {"processors": {"memory_limiter": {"limit_mib": 300}}}
    mounts = {m["mountPath"]: m["name"] for m in container(cluster)["volumeMounts"]}
    volumes = {v["name"]: v for v in cluster["spec"]["template"]["spec"]["volumes"]}
    assert volumes[mounts["/etc/struct-otel-collector-extra"]]["configMap"]["name"] == extra["metadata"]["name"]
    # The node collector asked for none, so it gets none.
    assert not [d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"].endswith("-node-extra")]


def test_default_presets_exist_in_the_image() -> None:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    for half in ("node", "cluster"):
        for preset in values[half]["presets"]:
            assert (PRESETS_DIR / f"{preset}.yaml").is_file(), f"{half}.presets names {preset}, which the image lacks"


def test_what_the_chart_renders_validates_on_the_image() -> None:
    """The exact arguments and environment of each rendered workload, given to the collector."""
    docs = render(f"ingest.key={KEY}", "environment=production", "clusterName=prod-1")
    for kind in ("DaemonSet", "Deployment"):
        workload = one(docs, kind)
        # The host paths the pod mounts read-only exist in the pod; give the test container stand-ins.
        host_mounts = [m["mountPath"] for m in container(workload)["volumeMounts"] if m.get("readOnly")]
        result = validate(container(workload)["args"], literal_env(workload), kubernetes=True, empty_mounts=host_mounts)
        assert result.returncode == 0, f"{kind}:\n{result.stdout}\n{result.stderr}"


def load_script(name: str):
    """One of the package's scripts, as a module."""
    spec = importlib.util.spec_from_file_location(name.replace("-", "_").removesuffix(".py"), PACKAGE_DIR / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def image_files() -> list[str]:
    """Every path in the image this checkout builds."""
    created = docker("create", build_image(), check=True).stdout.strip()
    try:
        export = subprocess.Popen([*docker_command(), "export", created], stdout=subprocess.PIPE)
        with tarfile.open(fileobj=export.stdout, mode="r|") as archive:
            names = [member.name for member in archive]
        assert export.wait(timeout=300) == 0, "docker export failed"
        return names
    finally:
        docker("rm", "-f", created)


def chart_package() -> bytes:
    """The chart as `helm package` packs it: what a release pushes."""
    if shutil.which("helm") and not os.environ.get("STRUCT_TEST_HELM_IMAGE"):
        with tempfile.TemporaryDirectory() as directory:
            result = helm("package", "/chart", "--destination", directory)
            assert result.returncode == 0, f"helm package failed:\n{result.stdout}\n{result.stderr}"
            (packed,) = Path(directory).glob("*.tgz")
            return packed.read_bytes()
    result = docker(
        "run", "--rm", "-v", f"{CHART_DIR}:/chart:ro", "--entrypoint", "sh", HELM_IMAGE,
        "-c", "helm package /chart --destination /tmp >/dev/null && base64 /tmp/*.tgz",
    )
    assert result.returncode == 0, f"helm package failed:\n{result.stdout}\n{result.stderr}"
    return base64.b64decode(result.stdout)


def test_nothing_internal_is_in_the_image_the_chart_package_or_the_installer() -> None:
    """A release publishes these three and nothing else. None holds an AGENTS.md, a test or a tests directory."""
    release = load_script("release.py")
    files, chart, installer = image_files(), chart_package(), load_script("build-installer.py").build()
    counted = release.check_contents(files, chart, installer)
    # The checks looked at the real things: every config file is in the image and in the installer.
    configs = sorted(path.relative_to(CONFIG_DIR).as_posix() for path in CONFIG_DIR.rglob("*.yaml"))
    assert counted["installer config files"] == len(configs), counted
    for name in configs:
        assert f"etc/struct-otel-collector/{name}" in files, f"the image has no {name}"
    assert counted["chart files"] == sum(1 for path in CHART_DIR.rglob("*") if path.is_file()), counted
    # And the check does refuse: the same image with one test file, or an AGENTS.md, in it.
    for added in ("etc/struct-otel-collector/AGENTS.md", "etc/struct-otel-collector/tests/harness.py", "test_configs.py"):
        try:
            release.check_contents([*files, added], chart, installer)
        except release.ReleaseError as error:
            assert added in str(error), error
        else:
            raise AssertionError(f"an image with {added} was accepted")


class LocalRegistry:
    """Minimal in-process OCI v2 HTTPS registry on 127.0.0.1 for local push-image rehearsals."""

    def __init__(self, cert_dir: Path) -> None:
        self.blobs: dict[str, bytes] = {}
        self.manifests: dict[tuple[str, str], tuple[str, str, bytes]] = {}
        self._uploads: dict[str, bytearray] = {}
        self._lock = threading.Lock()
        self.cert_file = cert_dir / "registry.crt"
        key_file = cert_dir / "registry.key"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                "-days", "2", "-keyout", str(key_file), "-out", str(self.cert_file),
            ],
            check=True, capture_output=True, text=True,
        )
        registry = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _read_body(self) -> bytes:
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                    chunks: list[bytes] = []
                    while True:
                        size_line = self.rfile.readline().strip()
                        if not size_line:
                            break
                        size = int(size_line.split(b";", 1)[0], 16)
                        if size == 0:
                            while self.rfile.readline().strip():
                                pass
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.read(2)  # trailing CRLF
                    return b"".join(chunks)
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length) if length else b""

            def _reply(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body and self.command != "HEAD":
                    self.wfile.write(body)

            def _route(self) -> tuple[str, dict[str, list[str]]]:
                parsed = urllib.parse.urlsplit(self.path)
                return parsed.path, urllib.parse.parse_qs(parsed.query)

            def do_GET(self) -> None:
                self._serve_read(send_body=True)

            def do_HEAD(self) -> None:
                self._serve_read(send_body=False)

            def _serve_read(self, *, send_body: bool) -> None:
                path, _ = self._route()
                if path in ("/v2", "/v2/"):
                    self._reply(200)
                    return
                blob = re.fullmatch(r"/v2/(.+)/blobs/(sha256:[0-9a-f]{64})", path)
                if blob:
                    with registry._lock:
                        data = registry.blobs.get(blob.group(2))
                    if data is None:
                        self._reply(404)
                        return
                    self.send_response(200)
                    self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Docker-Content-Digest", blob.group(2))
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if send_body:
                        self.wfile.write(data)
                    return
                manifest = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", path)
                if manifest:
                    with registry._lock:
                        entry = registry.manifests.get((manifest.group(1), manifest.group(2)))
                    if entry is None:
                        self._reply(404)
                        return
                    content_type, digest, data = entry
                    self.send_response(200)
                    self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
                    self.send_header("Content-Type", content_type)
                    self.send_header("Docker-Content-Digest", digest)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if send_body:
                        self.wfile.write(data)
                    return
                self._reply(404)

            def do_POST(self) -> None:
                path, query = self._route()
                match = re.fullmatch(r"/v2/(.+)/blobs/uploads/?", path)
                if not match:
                    self._reply(404)
                    return
                repo = match.group(1)
                if "mount" in query:
                    digest = query["mount"][0]
                    with registry._lock:
                        if digest in registry.blobs:
                            self._reply(201, headers={"Docker-Content-Digest": digest, "Location": f"/v2/{repo}/blobs/{digest}"})
                            return
                body = self._read_body()
                if "digest" in query:
                    digest = query["digest"][0]
                    with registry._lock:
                        registry.blobs[digest] = body
                    self._reply(201, headers={"Docker-Content-Digest": digest, "Location": f"/v2/{repo}/blobs/{digest}"})
                    return
                upload_id = uuid4().hex
                with registry._lock:
                    registry._uploads[upload_id] = bytearray(body)
                self._reply(
                    202,
                    headers={
                        "Location": f"/v2/{repo}/blobs/uploads/{upload_id}",
                        "Docker-Upload-UUID": upload_id,
                        "Range": f"0-{max(len(body) - 1, 0)}",
                    },
                )

            def do_PATCH(self) -> None:
                path, _ = self._route()
                match = re.fullmatch(r"/v2/(.+)/blobs/uploads/([^/]+)", path)
                if not match:
                    self._reply(404)
                    return
                repo, upload_id = match.groups()
                body = self._read_body()
                with registry._lock:
                    buf = registry._uploads.get(upload_id)
                    if buf is None:
                        self._reply(404)
                        return
                    buf.extend(body)
                    end = max(len(buf) - 1, 0)
                self._reply(
                    202,
                    headers={
                        "Location": f"/v2/{repo}/blobs/uploads/{upload_id}",
                        "Docker-Upload-UUID": upload_id,
                        "Range": f"0-{end}",
                    },
                )

            def do_PUT(self) -> None:
                path, query = self._route()
                upload = re.fullmatch(r"/v2/(.+)/blobs/uploads/([^/]+)", path)
                if upload:
                    repo, upload_id = upload.groups()
                    body = self._read_body()
                    digest = query.get("digest", [""])[0]
                    with registry._lock:
                        buf = registry._uploads.pop(upload_id, None)
                        if buf is None:
                            self._reply(404)
                            return
                        buf.extend(body)
                        data = bytes(buf)
                        actual = f"sha256:{hashlib.sha256(data).hexdigest()}"
                        if digest and actual != digest:
                            self._reply(400)
                            return
                        registry.blobs[actual] = data
                    self._reply(201, headers={"Docker-Content-Digest": actual, "Location": f"/v2/{repo}/blobs/{actual}"})
                    return
                manifest = re.fullmatch(r"/v2/(.+)/manifests/([^/]+)", path)
                if manifest:
                    repo, reference = manifest.groups()
                    body = self._read_body()
                    digest = f"sha256:{hashlib.sha256(body).hexdigest()}"
                    content_type = self.headers.get("Content-Type") or "application/vnd.oci.image.manifest.v1+json"
                    with registry._lock:
                        registry.manifests[(repo, reference)] = (content_type, digest, body)
                        registry.manifests[(repo, digest)] = (content_type, digest, body)
                    self._reply(201, headers={"Docker-Content-Digest": digest})
                    return
                self._reply(404)

            def log_message(self, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(certfile=str(self.cert_file), keyfile=str(key_file))
        self._server.socket = tls.wrap_socket(self._server.socket, server_side=True)
        self.address = f"127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def test_publish_build_rehearsal_uses_pinned_digest_and_passes_contents_check() -> None:
    """Exercise scripts/publish.sh build and multi-platform push-image against a local OCI registry."""
    import urllib.error
    import urllib.request

    release = load_script("release.py")
    version, upstream = release.check_package(release.read_package(PACKAGE_DIR))
    tag = f"struct-otel-collector-publish-test:{RUN_ID}"
    builder = f"struct-otel-collector-test-{RUN_ID}"
    pushed_refs: list[str] = []
    with tempfile.TemporaryDirectory() as dist:
        registry = LocalRegistry(Path(dist))
        local_images = (
            f"{registry.address}/mirror-a/struct-otel-collector",
            f"{registry.address}/mirror-b/struct-otel-collector",
        )
        helm_cmd = "helm"
        if not (shutil.which("helm") and not os.environ.get("STRUCT_TEST_HELM_IMAGE")):
            wrapper = Path(dist) / "helm-wrapper.sh"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                f"exec {shlex.join(docker_command())} run --rm "
                f"-v {shlex.quote(str(PACKAGE_DIR))}:/work:ro "
                f"-v {shlex.quote(dist)}:{shlex.quote(dist)} "
                f"-w /work {shlex.quote(HELM_IMAGE)} \"$@\"\n"
            )
            wrapper.chmod(0o755)
            helm_cmd = str(wrapper)
        env = {
            **os.environ,
            "VERSION": version,
            "UPSTREAM": upstream,
            "DIST": dist,
            "LOCAL_TAG": tag,
            "DOCKER": " ".join(docker_command()),
            "HELM": helm_cmd,
        }
        try:
            built = subprocess.run(
                ["bash", str(PACKAGE_DIR / "scripts" / "publish.sh"), "build"],
                cwd=PACKAGE_DIR, env=env, capture_output=True, text=True, timeout=600,
            )
            assert built.returncode == 0, f"publish.sh build failed:\n{built.stdout}\n{built.stderr}"
            checked = subprocess.run(
                [
                    "python3", str(PACKAGE_DIR / "scripts" / "release.py"), "check-contents",
                    "--image-files", str(Path(dist) / "image-files.txt"),
                    "--chart", str(Path(dist) / f"struct-otel-collector-{version}.tgz"),
                    "--installer", str(Path(dist) / "struct-otel-collector-install.sh"),
                ],
                cwd=PACKAGE_DIR, capture_output=True, text=True, timeout=60,
            )
            assert checked.returncode == 0, f"check-contents failed:\n{checked.stdout}\n{checked.stderr}"

            # Multi-platform push-image rehearsal: both architectures (linux/amd64, linux/arm64)
            # pushed under two destination names to the in-process local HTTPS registry, verified
            # with release.py check-public (trusting the test cert) and --version.
            docker(
                "buildx", "create", "--name", builder, "--driver", "docker-container",
                "--driver-opt", "network=host", check=True, timeout=180,
            )
            docker("buildx", "inspect", "--bootstrap", "--builder", builder, check=True, timeout=180)
            push_env = {
                **env,
                "BUILDX_BUILDER": builder,
                "LOCAL_REGISTRY": "1",
                "IMAGES": " ".join(local_images),
            }
            pushed = subprocess.run(
                ["bash", str(PACKAGE_DIR / "scripts" / "publish.sh"), "push-image"],
                cwd=PACKAGE_DIR, env=push_env, capture_output=True, text=True, timeout=600,
            )
            assert pushed.returncode == 0, f"publish.sh push-image failed:\n{pushed.stdout}\n{pushed.stderr}"
            digest = json.loads((Path(dist) / "image.json").read_text())["containerimage.digest"]
            assert digest.startswith("sha256:"), digest
            pushed_refs = [f"{name}@{digest}" for name in local_images]
            client_tls = ssl.create_default_context(cafile=str(registry.cert_file))

            def fetch_local(url: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
                req = urllib.request.Request(url, headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=30, context=client_tls) as resp:
                        return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
                except urllib.error.HTTPError as err:
                    return err.code, {k.lower(): v for k, v in err.headers.items()}, err.read()

            release.check_public(
                version,
                images=local_images,
                get=lambda url, accept: release.anonymous_get(url, accept, fetch=fetch_local),
                scheme="https",
            )
            ver_out = docker("run", "--rm", pushed_refs[0], "--version", check=True)
            assert upstream in (ver_out.stdout + ver_out.stderr), ver_out.stdout + ver_out.stderr

            # A syntactically valid nonexistent digest must fail fatally on push-image without
            # falling back to the mutable tag or creating either registry tag.
            bogus_dir = Path(dist) / "bogus"
            shutil.copytree(
                PACKAGE_DIR,
                bogus_dir,
                ignore=shutil.ignore_patterns(".git", ".venv", "dist", "__pycache__", ".pytest_cache"),
            )
            bogus_ref = f"{upstream}@sha256:{'0' * 64}"
            (bogus_dir / "Dockerfile").write_text(
                re.sub(
                    r"^FROM .*$",
                    f"FROM otel/opentelemetry-collector-contrib:{bogus_ref}",
                    (bogus_dir / "Dockerfile").read_text(),
                    count=1,
                    flags=re.MULTILINE,
                )
            )
            bad_images = (
                f"{registry.address}/bad-a/struct-otel-collector",
                f"{registry.address}/bad-b/struct-otel-collector",
            )
            bad_dist = Path(dist) / "bad-dist"
            bad_dist.mkdir()
            bogus = subprocess.run(
                ["bash", str(bogus_dir / "scripts" / "publish.sh"), "push-image"],
                cwd=bogus_dir,
                env={**push_env, "DIST": str(bad_dist), "IMAGES": " ".join(bad_images)},
                capture_output=True, text=True, timeout=180,
            )
            assert bogus.returncode != 0, "push-image succeeded with a nonexistent upstream digest"
            assert ("bad-a/struct-otel-collector", version) not in registry.manifests
            assert ("bad-b/struct-otel-collector", version) not in registry.manifests
        finally:
            docker("buildx", "rm", "-f", builder)
            docker("rmi", "-f", tag, *pushed_refs)
            registry.close()


TESTS = [
    test_chart_lints,
    test_default_render_has_a_collector_per_node_and_one_for_the_cluster,
    test_rbac_is_read_only_and_each_collector_has_its_own_account,
    test_the_key_is_required_unless_a_secret_is_named,
    test_each_half_can_be_switched_off,
    test_presets_settings_and_extra_config_reach_the_collector,
    test_identity_is_the_node_for_the_node_collector_and_the_cluster_for_the_cluster_collector,
    test_the_kubelet_is_reached_at_the_nodes_address_and_ipv6_can_be_bracketed,
    test_the_node_collector_reads_pod_logs_and_nothing_else_of_the_node,
    test_default_presets_exist_in_the_image,
    test_what_the_chart_renders_validates_on_the_image,
    test_nothing_internal_is_in_the_image_the_chart_package_or_the_installer,
    test_publish_build_rehearsal_uses_pinned_digest_and_passes_contents_check,
]


def _cleanup() -> None:
    remove_image()
    remove_work_dir()


def teardown_module() -> None:  # pytest
    _cleanup()


if __name__ == "__main__":
    run_tests(TESTS, cleanup=_cleanup)

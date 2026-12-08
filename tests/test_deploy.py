"""Deployment files (SPEC §14): rendered manifests follow the rules, without needing a cluster.

The Kustomize tests render with ``kubectl kustomize`` and are skipped when kubectl is missing
(CI has it). They copy ``deploy/k8s`` to a temporary folder with a dummy ``secret.env``, so the
repository is never written to.
"""

import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import kind_secret

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
KIND_OVERLAY = DEPLOY / "k8s" / "overlays" / "kind"
NAMESPACE = "order-ops"
API_IMAGE = "order-ops-api"

Doc = dict[str, Any]

needs_kubectl = pytest.mark.skipif(shutil.which("kubectl") is None, reason="kubectl not installed")


def render(path: Path) -> list[Doc]:
    """Run ``kubectl kustomize`` on ``path`` and parse the documents."""
    result = subprocess.run(  # noqa: S603 - fixed arguments, no shell
        ["kubectl", "kustomize", str(path)],  # noqa: S607 - kubectl from PATH by design
        capture_output=True,
        text=True,
        check=True,
    )
    return [doc for doc in yaml.safe_load_all(result.stdout) if doc]


@pytest.fixture(scope="module")
def k8s_copy(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """``deploy/k8s`` copied to a temporary folder, with a dummy secret file for the overlay."""
    target = tmp_path_factory.mktemp("deploy") / "k8s"
    shutil.copytree(DEPLOY / "k8s", target, ignore=shutil.ignore_patterns("secret.env"))
    (target / "overlays" / "kind" / "secret.env").write_text(
        kind_secret.render("dummy-password"), encoding="utf-8"
    )
    return target


@pytest.fixture(scope="module")
def base_docs(k8s_copy: Path) -> list[Doc]:
    return render(k8s_copy / "base")


@pytest.fixture(scope="module")
def kind_docs(k8s_copy: Path) -> list[Doc]:
    return render(k8s_copy / "overlays" / "kind")


def find(docs: list[Doc], kind: str, name: str) -> Doc:
    matches = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(matches) == 1, f"{kind}/{name}: {len(matches)} found"
    return matches[0]


def pod_specs(docs: list[Doc]) -> Iterator[tuple[str, Doc]]:
    """Every pod template in ``docs``, with a label for error messages."""
    for doc in docs:
        if doc["kind"] in ("Deployment", "StatefulSet", "Job"):
            yield f"{doc['kind']}/{doc['metadata']['name']}", doc["spec"]["template"]["spec"]


def containers(spec: Doc) -> list[Doc]:
    return [*spec.get("initContainers", []), *spec["containers"]]


def seed_job() -> Doc:
    doc: Doc = yaml.safe_load((KIND_OVERLAY / "seed-job.yaml").read_text(encoding="utf-8"))
    return doc


# --- rendering ----------------------------------------------------------------------------------


@needs_kubectl
def test_kind_overlay_has_every_component(kind_docs: list[Doc]) -> None:
    kinds = sorted({(d["kind"], d["metadata"]["name"]) for d in kind_docs})
    assert kinds == [
        ("ConfigMap", "api-config"),
        ("Deployment", "api"),
        ("EnvoyProxy", "kind-node-port"),
        ("Gateway", NAMESPACE),
        ("GatewayClass", "envoy"),
        ("HTTPRoute", "api"),
        ("Job", "migrate"),
        ("Namespace", NAMESPACE),
        ("Secret", "order-ops-secrets"),
        ("Service", "api"),
        ("Service", "postgres"),
        ("StatefulSet", "postgres"),
    ]


@needs_kubectl
def test_namespaced_resources_are_in_order_ops_and_gatewayclass_is_not(
    kind_docs: list[Doc],
) -> None:
    for doc in kind_docs:
        namespace = doc["metadata"].get("namespace")
        if doc["kind"] in ("Namespace", "GatewayClass"):  # cluster-scoped
            assert namespace is None, doc["kind"]
        else:
            assert namespace == NAMESPACE, f"{doc['kind']}/{doc['metadata']['name']}"


# --- images and pods ----------------------------------------------------------------------------


@needs_kubectl
def test_every_image_has_an_explicit_tag(kind_docs: list[Doc]) -> None:
    for label, spec in pod_specs(kind_docs):
        for container in containers(spec):
            image = container["image"]
            assert re.fullmatch(r"[a-z0-9./-]+:[A-Za-z0-9._-]+", image), f"{label}: {image}"
            assert not image.endswith(":latest"), f"{label}: {image}"


@needs_kubectl
def test_kind_overlay_uses_the_placeholder_tag_make_replaces(kind_docs: list[Doc]) -> None:
    images = {
        c["image"]
        for _, spec in pod_specs(kind_docs)
        for c in containers(spec)
        if c["image"].startswith(API_IMAGE)
    }
    assert images == {f"{API_IMAGE}:dev"}
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "s|image: $(IMAGE):dev|image: $(IMAGE):$(TAG)|" in makefile


@needs_kubectl
def test_pods_run_locked_down(kind_docs: list[Doc]) -> None:
    for label, spec in pod_specs(kind_docs):
        assert spec["automountServiceAccountToken"] is False, label
        assert spec["securityContext"]["runAsNonRoot"] is True, label
        assert spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault", label
        for container in containers(spec):
            security = container["securityContext"]
            assert security["allowPrivilegeEscalation"] is False, label
            assert security["capabilities"]["drop"] == ["ALL"], label


@needs_kubectl
def test_api_containers_use_a_read_only_filesystem(kind_docs: list[Doc]) -> None:
    for label, spec in pod_specs(kind_docs):
        for container in containers(spec):
            if container["image"].startswith(API_IMAGE):
                assert container["securityContext"]["readOnlyRootFilesystem"] is True, label


@needs_kubectl
def test_api_deployment_probes_resources_and_rollout(kind_docs: list[Doc]) -> None:
    deployment = find(kind_docs, "Deployment", "api")
    (api,) = deployment["spec"]["template"]["spec"]["containers"]

    assert deployment["spec"]["replicas"] >= 2
    assert deployment["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert api["readinessProbe"]["httpGet"]["path"] == "/health/ready"
    assert api["livenessProbe"]["httpGet"]["path"] == "/health"
    assert set(api["resources"]["requests"]) == {"cpu", "memory"}
    assert set(api["resources"]["limits"]) == {"cpu", "memory"}
    assert api["lifecycle"]["preStop"]["exec"]["command"][0] == "sleep"


@needs_kubectl
def test_database_url_comes_only_from_the_secret(kind_docs: list[Doc]) -> None:
    for label, spec in pod_specs(kind_docs):
        for container in containers(spec):
            for env in container.get("env", []):
                if env["name"] in ("ORDER_OPS_DATABASE_URL", "POSTGRES_PASSWORD"):
                    assert "value" not in env, f"{label}: {env['name']} is a literal"
                    assert env["valueFrom"]["secretKeyRef"]["name"] == "order-ops-secrets"


# --- exposure -----------------------------------------------------------------------------------


@needs_kubectl
def test_only_the_api_is_routed_and_no_service_is_exposed(kind_docs: list[Doc]) -> None:
    for doc in kind_docs:
        if doc["kind"] == "Service":
            assert doc["spec"].get("type", "ClusterIP") == "ClusterIP", doc["metadata"]["name"]
    route = find(kind_docs, "HTTPRoute", "api")
    backends = [b["name"] for rule in route["spec"]["rules"] for b in rule["backendRefs"]]
    assert backends == ["api"]


@needs_kubectl
def test_kind_exposes_the_gateway_on_the_node_port_kind_maps(kind_docs: list[Doc]) -> None:
    proxy = find(kind_docs, "EnvoyProxy", "kind-node-port")
    service = proxy["spec"]["provider"]["kubernetes"]["envoyService"]
    gateway = find(kind_docs, "Gateway", NAMESPACE)
    cluster = yaml.safe_load((DEPLOY / "kind" / "cluster.yaml").read_text(encoding="utf-8"))
    (mapping,) = cluster["nodes"][0]["extraPortMappings"]

    assert service["type"] == "NodePort"
    assert service["patch"]["value"]["spec"]["ports"] == [{"port": 80, "nodePort": 30080}]
    assert gateway["spec"]["infrastructure"]["parametersRef"]["name"] == "kind-node-port"
    assert gateway["spec"]["listeners"][0]["port"] == 80
    assert mapping["containerPort"] == 30080
    assert mapping["hostPort"] == 8088
    assert mapping["listenAddress"] == "127.0.0.1"


# --- what stays out of base ---------------------------------------------------------------------


@needs_kubectl
def test_base_has_no_secret_seed_or_environment_details(base_docs: list[Doc]) -> None:
    kinds = {d["kind"] for d in base_docs}
    assert "Secret" not in kinds  # each environment provides its own
    assert "EnvoyProxy" not in kinds  # how the Gateway is exposed is an overlay decision
    assert all(d["metadata"]["name"] != "seed" for d in base_docs)
    for label, spec in pod_specs(base_docs):
        for container in containers(spec):
            image = container["image"]
            assert image == API_IMAGE or image.startswith("postgres:"), f"{label}: {image}"


def test_seed_job_is_kind_only_and_never_writes_a_file() -> None:
    job = seed_job()
    (container,) = job["spec"]["template"]["spec"]["containers"]
    kustomization = (KIND_OVERLAY / "kustomization.yaml").read_text(encoding="utf-8")

    assert container["command"] == ["python", "-m", "scripts.seed", "--no-env-file"]
    assert container["image"] == f"{API_IMAGE}:dev"
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert "seed-job.yaml" not in kustomization  # applied on demand by make kind-seed


# --- secrets and image --------------------------------------------------------------------------


def test_kind_secret_file_is_git_ignored() -> None:
    result = subprocess.run(  # noqa: S603 - fixed arguments, no shell
        ["git", "check-ignore", "-q", str(KIND_OVERLAY / "secret.env")],  # noqa: S607
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0


def test_kind_secret_creates_matching_password_once(tmp_path: Path) -> None:
    path = tmp_path / "secret.env"

    assert kind_secret.ensure_secret_file(path) is True
    first = path.read_text(encoding="utf-8")
    assert kind_secret.ensure_secret_file(path) is False
    assert path.read_text(encoding="utf-8") == first  # an existing cluster keeps its password

    values = dict(line.split("=", 1) for line in first.splitlines())
    password = values["POSTGRES_PASSWORD"]
    assert len(password) >= 24
    assert values["ORDER_OPS_DATABASE_URL"] == (
        f"postgresql+psycopg://order_ops:{password}@postgres:5432/order_ops"
    )
    assert kind_secret.ensure_secret_file(tmp_path / "other.env") is True
    assert (tmp_path / "other.env").read_text(encoding="utf-8") != first  # random each time


def test_kind_secret_main_reports_without_printing_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "secret.env"
    monkeypatch.setattr(kind_secret, "SECRET_PATH", path)

    assert kind_secret.main() == 0
    assert kind_secret.main() == 0

    output = capsys.readouterr().out
    password = path.read_text(encoding="utf-8").split("\n")[0].split("=", 1)[1]
    assert output.startswith("Created") and "Kept existing" in output
    assert password not in output


def test_image_runs_as_non_root_and_keeps_secrets_out() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert re.search(r"^USER 10001:10001$", dockerfile, re.MULTILINE)
    assert ":latest" not in dockerfile
    assert ignore[ignore.index("*") :][:1] == ["*"]  # deny by default
    assert {"**/.env", "**/.env.*"} <= set(ignore)
    assert "!tests/" not in ignore and "!mcp_server/" not in ignore

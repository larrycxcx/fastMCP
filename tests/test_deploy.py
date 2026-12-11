"""Deployment files (SPEC §14): rendered manifests follow the rules, without needing a cluster.

The Kustomize tests render with ``kubectl kustomize`` and are skipped when kubectl is missing
(CI has it). They copy ``deploy/k8s`` to a temporary folder with a dummy ``secret.env``, so the
repository is never written to. Both overlays are checked against the application-layer rules
of the shared platform (SPEC §14.3).
"""

import re
import shutil
import subprocess
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts import deploy_secret

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"
LOCAL_OVERLAY = DEPLOY / "k8s" / "overlays" / "local"
NAMESPACE = "order-ops"
API_IMAGE = "order-ops-api"
OVERLAYS = ("local", "cloud")
HOSTS = {"local": "order-ops.localhost", "cloud": "order-ops.lcxwork.com"}
# Kinds a project may not define on the shared platform (platform SPEC §3.1).
PLATFORM_KINDS = {"Gateway", "GatewayClass", "EnvoyProxy", "ClusterRole", "ClusterRoleBinding"}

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
    (target / "overlays" / "local" / "secret.env").write_text(
        deploy_secret.render("dummy-password"), encoding="utf-8"
    )
    return target


@pytest.fixture(scope="module")
def rendered(k8s_copy: Path) -> dict[str, list[Doc]]:
    """Both overlays and the base, rendered once."""
    docs = {name: render(k8s_copy / "overlays" / name) for name in OVERLAYS}
    docs["base"] = render(k8s_copy / "base")
    return docs


@pytest.fixture(scope="module")
def local_docs(rendered: dict[str, list[Doc]]) -> list[Doc]:
    return rendered["local"]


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
    doc: Doc = yaml.safe_load((LOCAL_OVERLAY / "seed-job.yaml").read_text(encoding="utf-8"))
    return doc


def cpu(value: str) -> Decimal:
    """Kubernetes CPU quantity in cores (``100m``, ``1``)."""
    return Decimal(value[:-1]) / 1000 if value.endswith("m") else Decimal(value)


def memory(value: str) -> int:
    """Kubernetes memory quantity in MiB (``128Mi``, ``1Gi``)."""
    if value.endswith("Gi"):
        return int(value[:-2]) * 1024
    assert value.endswith("Mi"), value
    return int(value[:-2])


def pod_resources(spec: Doc) -> dict[str, Decimal]:
    """Requests and limits a pod is charged against the quota (init containers run first)."""
    totals: dict[str, Decimal] = {}
    for key in ("requests", "limits"):
        app_cpu = sum((cpu(c["resources"][key]["cpu"]) for c in spec["containers"]), Decimal(0))
        app_mem = sum(memory(c["resources"][key]["memory"]) for c in spec["containers"])
        init = spec.get("initContainers", [])
        init_cpu = max((cpu(c["resources"][key]["cpu"]) for c in init), default=Decimal(0))
        init_mem = max((memory(c["resources"][key]["memory"]) for c in init), default=0)
        totals[f"{key}.cpu"] = max(app_cpu, init_cpu)
        totals[f"{key}.memory"] = Decimal(max(app_mem, init_mem))
    return totals


# --- rendering ----------------------------------------------------------------------------------


@needs_kubectl
def test_local_overlay_has_every_component(local_docs: list[Doc]) -> None:
    kinds = sorted({(d["kind"], d["metadata"]["name"]) for d in local_docs})
    assert kinds == [
        ("ConfigMap", "api-config"),
        ("Deployment", "api"),
        ("HTTPRoute", "api"),
        ("Job", "migrate"),
        ("LimitRange", "defaults"),
        ("Namespace", NAMESPACE),
        ("ResourceQuota", NAMESPACE),
        ("Secret", "order-ops-secrets"),
        ("Service", "api"),
        ("Service", "postgres"),
        ("StatefulSet", "postgres"),
    ]


@needs_kubectl
def test_cloud_overlay_has_no_secret_and_no_seed(rendered: dict[str, list[Doc]]) -> None:
    kinds = {(d["kind"], d["metadata"]["name"]) for d in rendered["cloud"]}
    assert ("Secret", "order-ops-secrets") not in kinds  # created out of band (SPEC §14.6)
    assert all(name != "seed" for _, name in kinds)


# --- application-layer limits (platform SPEC §3.1) ----------------------------------------------


@needs_kubectl
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_overlay_stays_in_the_application_layer(
    rendered: dict[str, list[Doc]], overlay: str
) -> None:
    for doc in rendered[overlay]:
        label = f"{overlay}: {doc['kind']}/{doc['metadata']['name']}"
        assert doc["kind"] not in PLATFORM_KINDS, label
        if doc["kind"] == "Namespace":
            assert doc["metadata"]["name"] == NAMESPACE, label
        else:
            assert doc["metadata"].get("namespace") == NAMESPACE, label
        if doc["kind"] == "Service":
            assert doc["spec"].get("type", "ClusterIP") == "ClusterIP", label
    for label, spec in pod_specs(rendered[overlay]):
        assert not spec.get("hostNetwork"), label
        for container in containers(spec):
            assert all("hostPort" not in p for p in container.get("ports", [])), label


@needs_kubectl
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_namespace_joins_the_gateway_and_enforces_restricted_pods(
    rendered: dict[str, list[Doc]], overlay: str
) -> None:
    labels = find(rendered[overlay], "Namespace", NAMESPACE)["metadata"]["labels"]
    assert labels["gateway-access"] == "true"
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"


@needs_kubectl
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_route_attaches_to_the_shared_gateway_with_the_overlay_host(
    rendered: dict[str, list[Doc]], overlay: str
) -> None:
    routes = [d for d in rendered[overlay] if d["kind"] == "HTTPRoute"]
    assert [r["metadata"]["name"] for r in routes] == ["api"]
    (route,) = routes
    assert route["spec"]["parentRefs"] == [{"name": "public", "namespace": "gateway"}]
    assert route["spec"]["hostnames"] == [HOSTS[overlay]]
    (rule,) = route["spec"]["rules"]
    assert rule["matches"] == [{"path": {"type": "PathPrefix", "value": "/"}}]
    assert rule["backendRefs"] == [{"name": "api", "port": 80}]


@needs_kubectl
def test_cloud_route_is_declared_public_for_its_own_auth(rendered: dict[str, list[Doc]]) -> None:
    """Platform SPEC §10: no SecurityPolicy, so the route says why it may be open."""
    route = find(rendered["cloud"], "HTTPRoute", "api")
    reason = route["metadata"]["annotations"]["platform.lcxwork.com/public"]
    assert "API key" in reason
    assert not any(d["kind"] == "SecurityPolicy" for d in rendered["cloud"])


# --- images and pods ----------------------------------------------------------------------------


@needs_kubectl
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_every_image_has_an_explicit_tag(rendered: dict[str, list[Doc]], overlay: str) -> None:
    for label, spec in pod_specs(rendered[overlay]):
        for container in containers(spec):
            image = container["image"]
            assert re.fullmatch(r"[a-z0-9./:-]+:[A-Za-z0-9._-]+", image), f"{label}: {image}"
            assert not image.endswith(":latest"), f"{label}: {image}"


@needs_kubectl
def test_overlays_use_the_placeholder_tag_make_replaces(rendered: dict[str, list[Doc]]) -> None:
    for overlay in OVERLAYS:
        images = {
            c["image"]
            for _, spec in pod_specs(rendered[overlay])
            for c in containers(spec)
            if c["image"].startswith(API_IMAGE)
        }
        assert images == {f"{API_IMAGE}:dev"}, overlay
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert "IMAGE_PLACEHOLDER = order-ops-api:dev" in makefile
    assert "sed 's|image: $(IMAGE_PLACEHOLDER)$$|image: $(IMAGE):$(TAG)|'" in makefile


@needs_kubectl
@pytest.mark.parametrize("overlay", OVERLAYS)
def test_pods_meet_the_restricted_profile(rendered: dict[str, list[Doc]], overlay: str) -> None:
    docs = rendered[overlay] + ([seed_job()] if overlay == "local" else [])
    for label, spec in pod_specs(docs):
        assert spec["automountServiceAccountToken"] is False, label
        assert spec["enableServiceLinks"] is False, label  # platform SPEC §6
        assert spec["securityContext"]["runAsNonRoot"] is True, label
        assert spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault", label
        for container in containers(spec):
            security = container["securityContext"]
            assert security["allowPrivilegeEscalation"] is False, label
            assert security["capabilities"]["drop"] == ["ALL"], label


@needs_kubectl
def test_api_containers_use_a_read_only_filesystem(local_docs: list[Doc]) -> None:
    for label, spec in pod_specs(local_docs):
        for container in containers(spec):
            if container["image"].startswith(API_IMAGE):
                assert container["securityContext"]["readOnlyRootFilesystem"] is True, label


@needs_kubectl
def test_api_deployment_probes_resources_and_rollout(local_docs: list[Doc]) -> None:
    deployment = find(local_docs, "Deployment", "api")
    (api,) = deployment["spec"]["template"]["spec"]["containers"]

    assert deployment["spec"]["replicas"] >= 2
    assert deployment["spec"]["strategy"]["rollingUpdate"]["maxUnavailable"] == 0
    assert api["readinessProbe"]["httpGet"]["path"] == "/health/ready"
    assert api["livenessProbe"]["httpGet"]["path"] == "/health"
    assert api["lifecycle"]["preStop"]["exec"]["command"][0] == "sleep"


@needs_kubectl
def test_every_container_sets_requests_and_limits(local_docs: list[Doc]) -> None:
    for label, spec in pod_specs([*local_docs, seed_job()]):
        for container in containers(spec):
            assert set(container["resources"]["requests"]) == {"cpu", "memory"}, label
            assert set(container["resources"]["limits"]) == {"cpu", "memory"}, label


@needs_kubectl
def test_workloads_fit_the_quota_at_the_busiest_moments_of_a_release(
    local_docs: list[Doc],
) -> None:
    """``make deploy`` runs the migrate Job before it changes the Deployment, so the two peaks
    are: the Job next to the running pods, and the rollout with one surge pod plus one old pod
    that still counts while it terminates (SPEC §14.3)."""
    deployment = find(local_docs, "Deployment", "api")
    replicas = deployment["spec"]["replicas"]
    surge = deployment["spec"]["strategy"]["rollingUpdate"]["maxSurge"]
    postgres = find(local_docs, "StatefulSet", "postgres")
    jobs = [find(local_docs, "Job", "migrate"), seed_job()]

    api = pod_resources(deployment["spec"]["template"]["spec"])
    db = pod_resources(postgres["spec"]["template"]["spec"])
    job = {key: max(pod_resources(j["spec"]["template"]["spec"])[key] for j in jobs) for key in api}
    hard = find(local_docs, "ResourceQuota", NAMESPACE)["spec"]["hard"]

    for key, value in hard.items():
        limit = cpu(value) if key.endswith("cpu") else Decimal(memory(value))
        during_job = api[key] * replicas + db[key] + job[key]
        during_rollout = api[key] * (replicas + surge + 1) + db[key]
        assert during_job <= limit, f"{key}: {during_job} while a Job runs, quota {value}"
        assert during_rollout <= limit, f"{key}: {during_rollout} in a rollout, quota {value}"


def test_deploy_runs_the_migration_before_changing_the_api() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    recipe = makefile[makefile.index("\ndeploy:") :]
    first = recipe.index("apply -l 'app.kubernetes.io/component!=api'")
    wait = recipe.index("$(call wait_for_job,migrate)")
    second = recipe.index("$(RENDER) | $(KCTL) apply -f -")
    assert first < wait < second
    api_file = (DEPLOY / "k8s" / "base" / "api.yaml").read_text(encoding="utf-8")
    api = find(list(yaml.safe_load_all(api_file)), "Deployment", "api")
    assert api["metadata"]["labels"]["app.kubernetes.io/component"] == "api"


@needs_kubectl
def test_database_url_comes_only_from_the_secret(local_docs: list[Doc]) -> None:
    for label, spec in pod_specs([*local_docs, seed_job()]):
        for container in containers(spec):
            for env in container.get("env", []):
                if env["name"] in ("ORDER_OPS_DATABASE_URL", "POSTGRES_PASSWORD"):
                    assert "value" not in env, f"{label}: {env['name']} is a literal"
                    assert env["valueFrom"]["secretKeyRef"]["name"] == "order-ops-secrets"


@needs_kubectl
def test_only_the_api_is_routed(local_docs: list[Doc]) -> None:
    route = find(local_docs, "HTTPRoute", "api")
    backends = [b["name"] for rule in route["spec"]["rules"] for b in rule["backendRefs"]]
    assert backends == ["api"]


# --- what stays out of base ---------------------------------------------------------------------


@needs_kubectl
def test_base_has_no_secret_seed_or_environment_details(
    rendered: dict[str, list[Doc]],
) -> None:
    base = rendered["base"]
    assert "Secret" not in {d["kind"] for d in base}  # each environment provides its own
    assert all(d["metadata"]["name"] != "seed" for d in base)
    assert "hostnames" not in find(base, "HTTPRoute", "api")["spec"]  # set by the overlay
    for label, spec in pod_specs(base):
        for container in containers(spec):
            image = container["image"]
            assert image == API_IMAGE or image.startswith("postgres:"), f"{label}: {image}"


def test_seed_job_is_local_only_and_never_writes_a_file() -> None:
    job = seed_job()
    (container,) = job["spec"]["template"]["spec"]["containers"]
    local = (LOCAL_OVERLAY / "kustomization.yaml").read_text(encoding="utf-8")
    cloud_dir = DEPLOY / "k8s" / "overlays" / "cloud"

    assert container["command"] == ["python", "-m", "scripts.seed", "--no-env-file"]
    assert container["image"] == f"{API_IMAGE}:dev"
    assert container["securityContext"]["readOnlyRootFilesystem"] is True
    assert "seed-job.yaml" not in local  # applied on demand by make deploy-seed
    assert not list(cloud_dir.glob("seed*"))


def test_no_cluster_or_gateway_definitions_remain() -> None:
    assert not (DEPLOY / "kind").exists()  # the cluster comes from the platform repository
    assert not (DEPLOY / "k8s" / "base" / "gateway.yaml").exists()
    assert not (DEPLOY / "k8s" / "overlays" / "kind").exists()


# --- secrets and image --------------------------------------------------------------------------


def test_local_secret_file_is_git_ignored() -> None:
    result = subprocess.run(  # noqa: S603 - fixed arguments, no shell
        ["git", "check-ignore", "-q", str(LOCAL_OVERLAY / "secret.env")],  # noqa: S607
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0


def test_deploy_secret_creates_matching_password_once(tmp_path: Path) -> None:
    path = tmp_path / "secret.env"

    assert deploy_secret.ensure_secret_file(path) is True
    first = path.read_text(encoding="utf-8")
    assert deploy_secret.ensure_secret_file(path) is False
    assert path.read_text(encoding="utf-8") == first  # an existing cluster keeps its password

    values = dict(line.split("=", 1) for line in first.splitlines())
    password = values["POSTGRES_PASSWORD"]
    assert len(password) >= 24
    assert values["ORDER_OPS_DATABASE_URL"] == (
        f"postgresql+psycopg://order_ops:{password}@postgres:5432/order_ops"
    )
    assert deploy_secret.ensure_secret_file(tmp_path / "other.env") is True
    assert (tmp_path / "other.env").read_text(encoding="utf-8") != first  # random each time


def test_deploy_secret_main_reports_without_printing_the_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "secret.env"
    monkeypatch.setattr(deploy_secret, "SECRET_PATH", path)

    assert deploy_secret.main() == 0
    assert deploy_secret.main() == 0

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

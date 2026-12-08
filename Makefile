# Common developer commands. Requires uv (https://docs.astral.sh/uv/) and Docker.
UV ?= uv

# Container image and local Kubernetes (SPEC §14). kind and kubectl can be given full paths.
KIND ?= kind
KUBECTL ?= kubectl
KIND_CLUSTER ?= order-ops
KIND_HTTP_PORT ?= 8088
ENVOY_GATEWAY_VERSION ?= v1.10.0
IMAGE ?= order-ops-api
# The git SHA; uncommitted changes add a timestamp so every build gets a new tag and rolls out.
TAG := $(shell git rev-parse --short HEAD)$(shell git diff --quiet HEAD -- 2>/dev/null || echo -dirty-$$(date +%s))
KCTL = $(KUBECTL) --context kind-$(KIND_CLUSTER)
KIND_OVERLAY = deploy/k8s/overlays/kind
# kind's config with KIND_HTTP_PORT filled in; rewritten on every `make kind-up`, git-ignored.
KIND_CONFIG = .kind-cluster.yaml

.PHONY: help install up down migrate seed run test lint format mcp-inspect mcp-docs \
	image image-multiarch kind-up kind-down kind-secret kind-deploy kind-seed

help:
	@echo "install  - install dependencies into .venv"
	@echo "up/down  - start/stop PostgreSQL via Docker Compose"
	@echo "migrate  - apply Alembic migrations"
	@echo "seed     - load demo tenants and API keys (writes .env.local)"
	@echo "run      - start the API with reload on port 8000"
	@echo "test     - run tests with coverage"
	@echo "lint     - ruff (lint + format check) and mypy"
	@echo "format   - apply ruff fixes and formatting"
	@echo "mcp-inspect - open the MCP Inspector against the MCP server (needs Node.js 22+)"
	@echo "mcp-docs - regenerate docs/mcp-tools.md from the MCP server's tool list"
	@echo "image    - build the API image for this machine, tagged with the git SHA"
	@echo "image-multiarch - build for linux/amd64 and linux/arm64 (pushes if REGISTRY is set)"
	@echo "kind-up/kind-down - create/delete the local kind cluster with Envoy Gateway"
	@echo "kind-secret - create the git-ignored dev Secret file (random passwords) if missing"
	@echo "kind-deploy - build, load and deploy to kind, run migrations, wait for the rollout"
	@echo "kind-seed   - load demo data in kind and print the new API keys (once)"

install:
	$(UV) sync

up:
	docker compose up -d --wait db

down:
	docker compose down

migrate:
	$(UV) run alembic upgrade head

seed:
	$(UV) run python -m scripts.seed

run:
	$(UV) run uvicorn app.main:app --reload --port 8000

test:
	$(UV) run pytest --cov --cov-report=term-missing

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .
	$(UV) run mypy

format:
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

# Starts the MCP server over stdio inside the MCP Inspector, with the agent-debug key
# (ORDER_OPS_DEBUG_API_KEY from the environment or .env.local), so debugging calls can be
# told apart from real use in the logs and the usage log.
mcp-inspect:
	npx -y @modelcontextprotocol/inspector $(UV) run python -m mcp_server.server --debug-key

# Regenerates docs/mcp-tools.md from what the MCP server advertises (no API needed).
# `make test` fails when the committed copy is stale.
mcp-docs:
	$(UV) run python -m scripts.mcp_docs

# --- Container image and local Kubernetes (SPEC §14) -------------------------------------------

image:
	docker build -t $(IMAGE):$(TAG) .

# Both architectures (Oracle Cloud's free tier is Arm). Without REGISTRY the result stays in the
# local image store; with it, e.g. REGISTRY=ghcr.io/<user>, the image is pushed.
image-multiarch:
	docker buildx build --platform linux/amd64,linux/arm64 \
		-t $(if $(REGISTRY),$(REGISTRY)/)$(IMAGE):$(TAG) $(if $(REGISTRY),--push,--load) .

# Waits for Job $(1) to finish; on failure prints its logs and stops make.
define wait_for_job
	@echo "Waiting for Job $(1)..."; \
	for i in $$(seq 1 150); do \
		state=$$($(KCTL) -n order-ops get job $(1) \
			-o jsonpath='{.status.conditions[?(@.status=="True")].type}'); \
		case "$$state" in \
			*Complete*) echo "Job $(1) completed."; exit 0 ;; \
			*Failed*) $(KCTL) -n order-ops logs job/$(1) --all-containers --tail=50; \
				echo "Job $(1) failed."; exit 1 ;; \
		esac; \
		sleep 2; \
	done; \
	echo "Job $(1) did not finish in time."; exit 1
endef

kind-up:
	@if $(KIND) get clusters | grep -qx "$(KIND_CLUSTER)"; then \
		echo "Cluster $(KIND_CLUSTER) already exists."; \
	else \
		sed 's/hostPort: 8088/hostPort: $(KIND_HTTP_PORT)/' deploy/kind/cluster.yaml > $(KIND_CONFIG) \
		&& $(KIND) create cluster --name $(KIND_CLUSTER) --config $(KIND_CONFIG) --wait 180s; \
	fi
	$(KCTL) apply --server-side --force-conflicts \
		-f https://github.com/envoyproxy/gateway/releases/download/$(ENVOY_GATEWAY_VERSION)/install.yaml
	$(KCTL) -n envoy-gateway-system wait --for=condition=Available deployment/envoy-gateway --timeout=300s

kind-down:
	$(KIND) delete cluster --name $(KIND_CLUSTER)

kind-secret:
	$(UV) run python -m scripts.kind_secret

# The overlay names the image tag `dev`; it is replaced with the tag built here, so each build
# rolls out. A Job cannot be changed in place, so the previous migrate run is deleted first.
kind-deploy: kind-secret image
	$(KIND) load docker-image $(IMAGE):$(TAG) --name $(KIND_CLUSTER)
	-$(KCTL) -n order-ops delete job migrate --ignore-not-found
	$(KUBECTL) kustomize $(KIND_OVERLAY) | sed 's|image: $(IMAGE):dev|image: $(IMAGE):$(TAG)|' \
		| $(KCTL) apply -f -
	$(call wait_for_job,migrate)
	$(KCTL) -n order-ops rollout status deployment/api --timeout=300s
	@echo "API: http://localhost:$(KIND_HTTP_PORT)/api/v1 (image $(IMAGE):$(TAG))"

# Runs with the image the API is running. The raw keys are printed once, from the Job's logs.
kind-seed:
	-$(KCTL) -n order-ops delete job seed --ignore-not-found
	@image=$$($(KCTL) -n order-ops get deployment api -o jsonpath='{.spec.template.spec.containers[0].image}'); \
		sed "s|image: $(IMAGE):dev|image: $$image|" $(KIND_OVERLAY)/seed-job.yaml | $(KCTL) apply -f -
	$(call wait_for_job,seed)
	@$(KCTL) -n order-ops logs job/seed

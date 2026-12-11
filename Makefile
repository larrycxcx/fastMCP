# Common developer commands. Requires uv (https://docs.astral.sh/uv/) and Docker.
UV ?= uv

# Container image and Kubernetes on the shared platform (SPEC §14). The cluster and its gateway
# come from the platform repository (`make up` there). kubectl can be given a full path.
KUBECTL ?= kubectl
CONTEXT ?= k3d-apps
OVERLAY ?= local
# The platform's local registry; in the cloud, e.g. REGISTRY=ghcr.io/<owner>.
REGISTRY ?= localhost:5005
HOST_HTTP_PORT ?= 8088
IMAGE = $(REGISTRY)/order-ops-api
# The git SHA; uncommitted changes add a timestamp so every build gets a new tag and rolls out.
TAG := $(shell git rev-parse --short HEAD)$(shell git diff --quiet HEAD -- 2>/dev/null || echo -dirty-$$(date +%s))
KCTL = $(KUBECTL) --context $(CONTEXT)
OVERLAY_DIR = deploy/k8s/overlays/$(OVERLAY)
# Manifests name the image order-ops-api:dev; make replaces it with the image it just pushed.
IMAGE_PLACEHOLDER = order-ops-api:dev
# A checkout of the platform repository, for its rule checker (`make check-layer`).
PLATFORM_DIR ?= ../platform
CHECK_LAYER = $(UV) run python $(PLATFORM_DIR)/tools/check_app_layer.py --namespace order-ops

.PHONY: help install up down migrate seed run test lint format mcp-inspect mcp-docs \
	image image-multiarch deploy-secret deploy deploy-seed undeploy status check-layer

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
	@echo "image    - build the API image for this machine as REGISTRY/order-ops-api:<git sha>"
	@echo "image-multiarch - build for linux/amd64 and linux/arm64 and push to REGISTRY"
	@echo "deploy-secret - create the git-ignored local Secret file (random password) if missing"
	@echo "deploy   - build, push, apply OVERLAY to CONTEXT, run migrations, wait for the rollout"
	@echo "deploy-seed - load demo data (local overlay only) and print the new API keys (once)"
	@echo "undeploy - delete the order-ops namespace, database included"
	@echo "status   - pods, route and recent events of the order-ops namespace"
	@echo "check-layer - the platform's rule checker on both overlays and the seed Job (PLATFORM_DIR)"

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

# --- Container image and Kubernetes on the shared platform (SPEC §14) ---------------------------

image:
	docker build -t $(IMAGE):$(TAG) .

# Both architectures (Oracle Cloud's free tier is Arm), pushed to REGISTRY.
image-multiarch:
	docker buildx build --platform linux/amd64,linux/arm64 -t $(IMAGE):$(TAG) --push .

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

deploy-secret:
	$(UV) run python -m scripts.deploy_secret

# The overlay with the image just built.
RENDER = $(KUBECTL) kustomize $(OVERLAY_DIR) | sed 's|image: $(IMAGE_PLACEHOLDER)$$|image: $(IMAGE):$(TAG)|'

# Only the local overlay has a Secret file; the cloud Secret is created out of band.
# Two steps: everything but the API Deployment, then (once the migrate Job has succeeded) the
# Deployment. So the new code never runs on an old schema, a failed migration leaves the old pods
# serving, and the Job never runs during the rollout (SPEC §14.3, quota).
# A Job cannot be changed in place, so the previous migrate run is deleted first.
deploy: $(if $(filter local,$(OVERLAY)),deploy-secret) image
	docker push -q $(IMAGE):$(TAG)
	-$(KCTL) -n order-ops delete job migrate --ignore-not-found
	$(RENDER) | $(KCTL) apply -l 'app.kubernetes.io/component!=api' -f -
	$(call wait_for_job,migrate)
	$(RENDER) | $(KCTL) apply -f -
	$(KCTL) -n order-ops rollout status deployment/api --timeout=300s
	@echo "Deployed $(IMAGE):$(TAG) to $(CONTEXT) ($(OVERLAY))."
	@$(if $(filter local,$(OVERLAY)),echo "API: http://order-ops.localhost:$(HOST_HTTP_PORT)/api/v1")

# Runs with the image the API is running. The raw keys are printed once, from the Job's logs.
deploy-seed:
	@if [ "$(OVERLAY)" != local ]; then echo "The seed Job exists only in the local overlay."; exit 1; fi
	-$(KCTL) -n order-ops delete job seed --ignore-not-found
	@image=$$($(KCTL) -n order-ops get deployment api -o jsonpath='{.spec.template.spec.containers[0].image}'); \
		sed "s|image: $(IMAGE_PLACEHOLDER)$$|image: $$image|" $(OVERLAY_DIR)/seed-job.yaml | $(KCTL) apply -f -
	$(call wait_for_job,seed)
	@$(KCTL) -n order-ops logs job/seed

# Removes this project only; the cluster, the gateway and other namespaces stay.
undeploy:
	$(KCTL) delete namespace order-ops --ignore-not-found --wait=true --timeout=180s

# The platform's own check of the application-layer rules (platform SPEC §3.1, §6). The seed Job
# is applied on its own, so it is checked without the namespace-wide rules. The local overlay
# needs its git-ignored secret.env to render, so a fresh checkout (CI) creates one first.
check-layer: deploy-secret
	$(KUBECTL) kustomize deploy/k8s/overlays/local | $(CHECK_LAYER)
	$(KUBECTL) kustomize deploy/k8s/overlays/cloud | $(CHECK_LAYER) --cloud
	$(CHECK_LAYER) --partial < deploy/k8s/overlays/local/seed-job.yaml

status:
	$(KCTL) -n order-ops get pods,svc,httproute,resourcequota
	$(KCTL) -n order-ops get events --sort-by=.lastTimestamp | tail -15

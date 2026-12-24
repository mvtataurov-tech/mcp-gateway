# --------------------------------------------------------------------------- #
# mcp-gateway — developer / CI entrypoints
#
#   make test            — unit/contract-тесты (pytest, testpaths=tests)
#   make test-e2e        — E2E многоподового сценария (testcontainers, Docker)
#   make lint-helm       — helm lint в обоих режимах state store
#   make template-helm   — helm template в обоих режимах
#   make validate-manifests — kubeconform -strict по рендеру обоих режимов
# --------------------------------------------------------------------------- #
HELM_CHART  := ./helm/mcp-gateway
KUBECONFORM ?= kubeconform
PYTEST      ?= pytest

REDIS_MODE_VALUES := \
  --set stateStore.mode=redis \
  --set redis.externalUrl=redis://redis-cache.mcp-system.svc.cluster.local:6379/0

.PHONY: help test lint-helm template-helm validate-manifests helm-check test-e2e

help:
	@grep -E '^## |^#   make' Makefile | sed 's/^# \?//'

test:
	$(PYTEST)

lint-helm:
	helm lint $(HELM_CHART)
	helm lint $(HELM_CHART) --set stateStore.mode=redis --set redis.enabled=true
	helm lint $(HELM_CHART) $(REDIS_MODE_VALUES)

template-helm:
	helm template mcp-gateway $(HELM_CHART) > /dev/null
	helm template mcp-gateway $(HELM_CHART) --set stateStore.mode=redis --set redis.enabled=true > /dev/null
	helm template mcp-gateway $(HELM_CHART) $(REDIS_MODE_VALUES) > /dev/null

validate-manifests:
	@command -v $(KUBECONFORM) >/dev/null 2>&1 || { echo "kubeconform не найден (https://github.com/yannh/kubeconform)"; exit 1; }
	helm template mcp-gateway $(HELM_CHART) | $(KUBECONFORM) -strict -summary
	helm template mcp-gateway $(HELM_CHART) --set stateStore.mode=redis --set redis.enabled=true | $(KUBECONFORM) -strict -summary
	helm template mcp-gateway $(HELM_CHART) $(REDIS_MODE_VALUES) | $(KUBECONFORM) -strict -summary

helm-check: lint-helm template-helm validate-manifests

test-e2e:
	$(PYTEST) tests/e2e --run-e2e -q

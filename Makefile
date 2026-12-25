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

# обязательные значения: без них чарт намеренно не рендерится
BASE_VALUES := \
  --set secret.teClientSecret=ci-only-secret \
  --set 'networkPolicy.egressIdpCidrs={10.0.0.0/8}'

EMBEDDED_REDIS_VALUES := $(BASE_VALUES) \
  --set stateStore.mode=redis \
  --set redis.enabled=true \
  --set secret.redisPassword=ci-only-password

REDIS_MODE_VALUES := $(BASE_VALUES) \
  --set stateStore.mode=redis \
  --set redis.externalUrl=redis://redis-cache.mcp-system.svc.cluster.local:6379/0 \
  --set networkPolicy.redisExternalCidr=10.30.0.0/16

.PHONY: help test lint-helm template-helm validate-manifests helm-check test-e2e

help:
	@grep -E '^## |^#   make' Makefile | sed 's/^# \?//'

test:
	$(PYTEST)

lint-helm:
	helm lint $(HELM_CHART) $(BASE_VALUES)
	helm lint $(HELM_CHART) $(EMBEDDED_REDIS_VALUES)
	helm lint $(HELM_CHART) $(REDIS_MODE_VALUES)

template-helm:
	helm template mcp-gateway $(HELM_CHART) $(BASE_VALUES) > /dev/null
	helm template mcp-gateway $(HELM_CHART) $(EMBEDDED_REDIS_VALUES) > /dev/null
	helm template mcp-gateway $(HELM_CHART) $(REDIS_MODE_VALUES) > /dev/null

validate-manifests:
	@command -v $(KUBECONFORM) >/dev/null 2>&1 || { echo "kubeconform не найден (https://github.com/yannh/kubeconform)"; exit 1; }
	helm template mcp-gateway $(HELM_CHART) $(BASE_VALUES) | $(KUBECONFORM) -strict -summary
	helm template mcp-gateway $(HELM_CHART) $(EMBEDDED_REDIS_VALUES) | $(KUBECONFORM) -strict -summary
	helm template mcp-gateway $(HELM_CHART) $(REDIS_MODE_VALUES) | $(KUBECONFORM) -strict -summary

helm-check: lint-helm template-helm validate-manifests

test-e2e:
	$(PYTEST) tests/e2e --run-e2e -q

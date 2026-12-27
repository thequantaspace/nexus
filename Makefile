# Copyright 2026 The Nexus Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

GO_SERVICES := auth messaging search
PY_SERVICES := workspace notification
RS_SERVICES := realtime-gateway video
SERVICE_CHARTS := auth workspace messaging realtime-gateway notification video search
OPERATORS := $(SERVICE_CHARTS) redis postgres
CHARTS := $(OPERATORS)
# Rust builds take gigabytes per service, so we delete target/ (debug and release) after each run, also a failed one.
# "make test CARGO_CLEAN=" keeps it, for faster repeated runs.
CARGO_CLEAN ?= cargo clean --quiet
GEN_OPERATORS := $(foreach o,$(OPERATORS),$(if $(wildcard charts/$(o)/values.schema.json),$(o)))

.PHONY: test lint contract-test store-contract-test images chart-test dashboards crds crd-check rbac rbac-check goldens golden-check \
	generator-test blueprint-test install-blueprints install-operators check-operators operator-test tenant-run

test:
	@set -e; \
	for s in $(GO_SERVICES); do echo "==> test $$s"; (cd services/$$s && go test -race ./...); done; \
	for s in $(PY_SERVICES); do echo "==> test $$s"; (cd services/$$s && uv run pytest); done; \
	for s in $(RS_SERVICES); do echo "==> test $$s"; (cd services/$$s && trap "$(CARGO_CLEAN)" EXIT && cargo test); done

lint:
	@set -e; \
	for s in $(GO_SERVICES); do echo "==> lint $$s"; (cd services/$$s && go vet ./... && golangci-lint run --config ../../.golangci.yml ./...); done; \
	for s in $(PY_SERVICES); do echo "==> lint $$s"; (cd services/$$s && uv run ruff check && uv run ruff format --check); done; \
	for s in $(RS_SERVICES); do echo "==> lint $$s"; (cd services/$$s && trap "$(CARGO_CLEAN)" EXIT && cargo fmt --check && cargo clippy --all-targets -- -D warnings); done

contract-test:
	hack/contract-test.sh

# The auth UserStore contract suite on memory and on a throwaway Postgres pod in the kind cluster `tlm`.
store-contract-test:
	hack/store-contract-test.sh

images:
	hack/build-images.sh

chart-test:
	@set -e; \
	for c in $(CHARTS); do echo "==> helm lint $$c"; helm lint --strict charts/$$c -n tenant-t1 --set tenantName=t1; done; \
	cd tests/charts && uv run pytest -q

dashboards:
	kubectl apply -k deploy/dashboards

# Generators write the generated files and nothing else does. Each -check target fails on drift.
crds:
	hack/gen-crds.py

crd-check:
	hack/gen-crds.py --check

rbac:
	@set -e; for o in $(GEN_OPERATORS); do hack/gen-operator-rbac.sh $$o; done

rbac-check:
	@set -e; for o in $(GEN_OPERATORS); do hack/gen-operator-rbac.sh --check $$o; done

goldens:
	cd tests/blueprints && uv run python resolver.py

golden-check:
	cd tests/blueprints && uv run python resolver.py --check

# Needs a cluster with the ServiceMonitor and CloudNativePG CRDs, to map kinds to resources (KUBE_CONTEXT, default kind-tlm).
generator-test:
	cd tests/generators && uv run pytest -q

# Needs a cluster with the ServiceBlueprint CRD, for server-side dry-runs (KUBE_CONTEXT, default kind-tlm).
blueprint-test:
	cd tests/blueprints && uv run pytest -q

install-blueprints:
	kubectl apply --server-side -f blueprints/

install-operators:
	hack/install-operators.sh

# Nine Deployments Available, nine CRDs Established, the eight default blueprints present and search not registered.
check-operators:
	tests/operators/check_operators.sh

# Kind suite, needs the cluster `tlm` with operators and blueprints installed. Rerunnable; it creates and
# deletes its own ExtendedNamespaces (m5t-*). About 12 minutes: the kinds run in parallel and the idempotency wait is 130 s.
operator-test:
	cd tests/operators && uv run python -m unittest -q test_clock && uv run python run.py lifecycle

# Free and subscription tenants with every CR, quota usage, a rolling update, PDBs and anti-affinity.
tenant-run:
	cd tests/operators && uv run python run.py tenant

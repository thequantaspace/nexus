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

GO_SERVICES := auth messaging
PY_SERVICES := workspace notification
RS_SERVICES := realtime-gateway video
CHARTS := auth workspace messaging realtime-gateway notification video

.PHONY: test lint contract-test images chart-test dashboards

test:
	@set -e; \
	for s in $(GO_SERVICES); do echo "==> test $$s"; (cd services/$$s && go test -race ./...); done; \
	for s in $(PY_SERVICES); do echo "==> test $$s"; (cd services/$$s && uv run pytest); done; \
	for s in $(RS_SERVICES); do echo "==> test $$s"; (cd services/$$s && cargo test); done

lint:
	@set -e; \
	for s in $(GO_SERVICES); do echo "==> lint $$s"; (cd services/$$s && go vet ./... && golangci-lint run --config ../../.golangci.yml ./...); done; \
	for s in $(PY_SERVICES); do echo "==> lint $$s"; (cd services/$$s && uv run ruff check && uv run ruff format --check); done; \
	for s in $(RS_SERVICES); do echo "==> lint $$s"; (cd services/$$s && cargo fmt --check && cargo clippy --all-targets -- -D warnings); done

contract-test:
	hack/contract-test.sh

images:
	hack/build-images.sh

chart-test:
	@set -e; \
	for c in $(CHARTS); do echo "==> helm lint $$c"; helm lint --strict charts/$$c -n tenant-t1 --set tenantName=t1; done; \
	cd tests/charts && uv run pytest -q

dashboards:
	kubectl apply -k deploy/dashboards

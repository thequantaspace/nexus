# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
# Build from the repository root: docker build -f operators/helm/messaging/Dockerfile .
# The chart is copied from charts/messaging at build time, so there is no second copy in the tree.
FROM quay.io/operator-framework/helm-operator:v1.42.3@sha256:80e0787ff36e85129d7983dc219736ba8a61e69857fbe46ec7389fddcbbf92f1
ENV HOME=/opt/helm
COPY operators/helm/messaging/watches.yaml ${HOME}/watches.yaml
COPY charts/messaging ${HOME}/helm-charts/messaging
WORKDIR ${HOME}

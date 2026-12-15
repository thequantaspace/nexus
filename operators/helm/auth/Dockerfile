# Copyright 2026 The Nexus Authors
# SPDX-License-Identifier: Apache-2.0
# Build from the repository root: docker build -f operators/helm/auth/Dockerfile .
# The chart is copied from charts/auth at build time, so there is no second copy in the tree.
FROM quay.io/operator-framework/helm-operator:v1.42.3@sha256:80e0787ff36e85129d7983dc219736ba8a61e69857fbe46ec7389fddcbbf92f1
ENV HOME=/opt/helm
COPY operators/helm/auth/watches.yaml ${HOME}/watches.yaml
COPY charts/auth ${HOME}/helm-charts/auth
WORKDIR ${HOME}

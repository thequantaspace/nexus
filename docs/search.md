# Nexus: search service

## Purpose

Answers full-text search over the tenant's messages. We added it in TLM milestone 10 as the seventh service, to show that an app can add a kind to TLM with no TLM code change.

## Endpoints

- `GET /search?q=…&limit=20`, routed through the tenant gateway
- `/healthz` and `/readyz`

There is no `POST /index`: search keeps nothing to index, so a call to it gets the mux's 404.

### `GET /search`

It takes `Authorization: Bearer <jwt>` (see auth's [Tokens](auth.md#tokens)).

| Response | Meaning |
|---|---|
| `200 {"query":"<q>","results":[message…]}` | The messages holding every word of `q`, newest first, as messaging returns them |
| `400 {"error":"invalid_request"}` | `q` is missing, blank or over 200 bytes, or `limit` isn't 1 to 100 |
| `401 {"error":"unauthorized"}` with `WWW-Authenticate: Bearer` | A missing or bad token |
| `503 {"error":"unavailable"}` | Messaging failed or couldn't be reached |

Every response on 8443 carries `X-Nexus-Service: search`.

## How it works

Search is a facade (ADR 0001 decision 79, shape A). We verify the token ourselves, then call messaging's internal `GET /messages/search` over mTLS, forwarding the caller's token, and pass its results through. Messaging admits us because our client certificate's DNS SAN `search` is in its `INTERNAL_CLIENTS`. The work happens in messaging's Postgres, on a GIN index over a generated `tsvector` column ([messaging](messaging.md)).

Search keeps no data and gets no database (owner answer Q1-A), so the postgres chart creates no `search` role, database or Secret, and the postgres goldens are unchanged.

A query can carry personal data, so we never log or trace it, nor the token. Metrics and spans carry the route template `route="/search"`, not the query string. Each request logs one line with the route and an `outcome` code. The gateway access log drops query strings (decision 47) and the Collector strips them (decision 50).

## Config

| Var | Default | Meaning |
|---|---|---|
| `TENANT_NAME` | required | The tenant, on every metric and span, and the `tenant` claim we accept |
| `JWT_SECRET` | required | From the Secret `auth-jwt`. Logged only as set |
| `MESSAGING_URL` | `https://messaging:8443` | Where we run the query |
| `TLS_DIR` | `/etc/nexus/tls` | Our certificate, key and `ca.crt`, for the listener and for our calls to messaging |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://otel-collector:4318` | Where spans go |
| `PORT`, `ADMIN_PORT` | `8443`, `9090` | Set by the chart |

Written in Go, from auth's skeleton, with the same module versions.

## Scaling

The plan's default replicas (1 on free, 2 on subscription), plus an HPA, a PodDisruptionBudget and preferred anti-affinity on subscription. Requests are 10m CPU and 16Mi memory and limits are 100m and 64Mi, as for the other Go services; search fits both plans' quotas.

## Helm chart and operator

- Chart at `/charts/search`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, the JWT secret name and `messagingUrl`. It mounts only `search-tls`.
- Its Helm operator lives at `/operators/helm/search` and watches the `SearchService` kind in `nexus.quantaspace.com/v1alpha1`. `make install-operators` installs it with the other eight, so the CRD exists before anyone registers the blueprint.
- The TLM tenant operator gets `searchservices` and `searchservices/status` from `deploy/tlm/tenant-operator-rbac.yaml`, not from TLM.
- The tenant operator creates the CR after auth and messaging are ready.

## Optional ServiceBlueprint

The blueprint lives at `blueprints/extra/search.yaml`:

```yaml
apiVersion: tlm.quantaspace.com/v1alpha1
kind: ServiceBlueprint
metadata:
  name: search
spec:
  target:
    apiVersion: nexus.quantaspace.com/v1alpha1
    kind: SearchService
  dependsOn: [auth, messaging]
  eligibility:
    plans: [free, subscription]
  defaultEnablement: optOut
  valueMapping:
    tenantName: tenant.name
    replicaCount: plan.replicas
    autoscaling: plan.autoscaling
    podDisruptionBudget: plan.pdb
    podAntiAffinity: plan.pdb
  readiness:
    condition: Deployed
  ingress:
    - {path: /search, pathType: Exact, servicePort: 8443}
```

We depend on auth for the `auth-jwt` Secret and on messaging for the query; postgres still comes first, through messaging. The query string is not part of the path match, so one `Exact` route serves `GET /search?q=…`, while `/search/` and `/searchx` get the gateway's 404.

## Why it is "extra"

We keep search out of the default catalog. `make install-blueprints` applies `blueprints/*.yaml` without recursing, and the TLM contract fixtures copy the same glob, so neither picks up `extra/`. The TLM e2e hard-codes the default catalog's routes and free service set, so adding search there would change every earlier group. Instead the default catalog stays at eight, and the TLM demo and e2e register search on demand and remove it afterwards:

```sh
kubectl apply --server-side -f blueprints/extra/search.yaml   # every eligible tenant gets search
kubectl delete serviceblueprint search                       # TLM prunes it from every tenant
```

Install the operator before you register the blueprint. A blueprint whose kind is not served yet waits in `TargetKindNotServed` until the next reconcile.

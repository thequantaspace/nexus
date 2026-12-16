# Nexus: notification service

## Purpose

Sends email alerts for mentions and DMs, plus the workspace admin's welcome email.

## Endpoints

- `POST /welcome` is internal. The operator calls it during bootstrap.
- `/healthz` and `/readyz`

We removed `POST /notify` in milestone 10 (owner default QA3): mention and DM email is out of scope, so the route now answers `404 not_found`. Every answer on 8443, the 404s and 405s included, carries `X-Nexus-Service: notification`, and errors are `{"error":"<code>"}`.

## Welcome email

- Goes to `spec.admin.email` once the admin account is created as pending.
- Subject: "Welcome to \<product name>". The product name is the chart value `productName` (env `PRODUCT_NAME`, default `Nexus`). It lives with the app, not in TLM, because the product is the app's and TLM must not name it.
- Contains the admin's first name, the tenant URL, a setup link of the form `https://<subdomain>.<rootDomain>/setup?token=<token>`, the link's expiry, a line saying the link works once, and a line saying we never send passwords by email. It never contains a password. The message has a plain-text part and an HTML part with every value escaped.
- When it succeeds, the operator sets `status.invitationSent` to true, so the invite is never sent twice.
- If the token expires before activation, setting the annotation `tlm.quantaspace.com/resend-invite` on the Tenant to a new value issues a new token and sends the invite again. The operator records the value it acted on in `status.inviteResendHandled`, so applying the same value again does nothing.

### `POST /welcome`

It implements the `inviteAdmin` hook of TLM's onboarding contract, version 1. It serves only an internal client: a certificate that chains to `platform-ca`, has the `clientAuth` extended key usage, and has a DNS SAN exactly equal to an entry in `INTERNAL_CLIENTS` (the chart sets `tlm-tenant-operator.tlm-system.svc`). Auth applies the same rule, described in `docs/auth.md`. URI, email and IP SANs and the subject CN never count. We read the extended key usage from the certificate's DER ourselves (`notification/peer.py`), because Python's `ssl` module doesn't expose it. The request carries the header `Idempotency-Key: tlm-invite-<Tenant UID>-<first 16 hex characters of SHA-256(token)>` and this body:

```json
{"email": "admin@example.com", "firstName": "Jane", "lastName": "Doe", "tenantURL": "https://<host>", "setupURL": "https://<host>/setup?token=<t>", "expiresAt": "<RFC 3339>"}
```

| Response | Meaning |
|---|---|
| `202 {"status":"sent"}` | The mail server accepted the message |
| `200 {"status":"duplicate"}` | A replica sent this key in the last 7 days, so we sent nothing |
| `503 {"error":"in_flight"}` | Another request, on this replica or another, is still sending this key after we waited 5 s. TLM treats every 5xx as retryable, and its retry gets `duplicate` once that send lands |
| `503 {"error":"store_unavailable"}` | We couldn't reach the tenant's Redis, so we sent nothing. TLM retries |
| `502 {"error":"smtp_unavailable"}` | The mail server failed. We released the key's claim, so TLM's retry sends |
| `400 {"error":"invalid_request"}` | A missing or malformed key or body. We never echo the values. `email` must be exactly one bare address: we parse it and require the result to equal the input, as auth does, so `a,b@example.com` or `Jane <j@example.com>` can't add recipients |
| `403 {"error":"forbidden_client"}` | The caller isn't an internal client |

We send with plain SMTP to `SMTP_HOST:SMTP_PORT`, with no authentication and no TLS, which decision 44 allows for the demo Mailpit. The send has a 5 s timeout on each socket operation, the connect included, and runs in a worker thread. TLM's operator gives a whole hook call 10 s, so a mail server that is down, or whose packets a policy drops, still gets the operator a `502 smtp_unavailable` rather than a timeout. The `Message-ID` comes from the idempotency key, so a resent duplicate carries the same one.

**Dedupe.** We claim each key in the tenant's Redis before we send, so the claim holds across replicas and notification restarts (tlm-platform ADR 0001 decision 56). The Redis key is `notification:welcome:<Idempotency-Key>`, and its value is `in-flight` or `sent`:

1. We run `SET <key> in-flight NX EX 120`. If we win, we send.
2. If the key holds `sent`, we answer `duplicate` without sending.
3. If the key holds `in-flight`, another request is sending. We read it every 100 ms for up to 5 s. When it turns `sent` we answer `duplicate`. When it disappears (that send failed) we claim it again. When it is still `in-flight` we answer `503 in_flight`. Our Redis calls add at most about 2 s, so we stay inside the operator's 10 s budget.
4. After the mail server accepts the message we run `SET <key> sent EX 604800` (7 days). That outlives the 72 h setup link, so a replay within the link's life never resends.
5. If the send fails we `DEL` the key, so a retry can send, and answer `502`.

We keep the `in-flight` TTL short (120 s) so a replica that dies mid-send blocks retries for two minutes, not for days. It still outlasts the slowest send, since each SMTP socket operation has a 5 s timeout. Two narrow at-least-once windows remain. In the first, a replica dies after the mail server accepts the message but before it writes `sent`. In the second, Redis fails just after the send, so we can't write `sent`: we still answer `202`, and the `in-flight` claim blocks other senders until it expires. In both, a retry more than 120 s later sends a second, identical email with the same `Message-ID` and the same single-use link. Our Redis also keeps no persistence, so a Redis restart drops every claim, and a replay after it sends again. That needs the operator to have missed its own status write too, so delivery stays at least once, as decision 46 allows.

We never send without a claim. If Redis doesn't answer, we answer `503 store_unavailable`. Each Redis call, the connect included, times out after 1 s and gets one retry, so a Redis that is down costs a request about 2 s. Requests with the same key on one replica also wait for each other on an in-process lock, so they don't poll Redis.

**Telemetry.** The counter `nexus_notification_emails_total{tenant, kind="welcome", result}` counts `sent`, `duplicate`, `failed`, `in_flight` and `store_unavailable`. The request span gets `tenant` and `outcome`. A child span, `smtp.send`, carries only `tenant` and `result`. Each request logs one line with the tenant, the first 12 hex characters of the key's SHA-256 and the result. No log line or span holds the recipient, the names, the subject, the body or the link.

## Config

Env vars:

| Var | Default | Meaning |
|---|---|---|
| `SMTP_HOST`, `SMTP_PORT` | `mailpit.platform-mail.svc.cluster.local.`, `1025` | The mail server. For the demo, the platform's shared Mailpit, whose web UI shows the emails. We use an absolute name, with the trailing dot. A relative name with fewer than 5 dots walks the pod's DNS search list first. On kind that list ends in the node's `localdomain`, which CoreDNS forwards upstream and waits out, so every send lost 10 s |
| `PRODUCT_NAME` | `Nexus` | The product name in the subject and the body |
| `MAIL_FROM` | `no-reply@example.com` | The sender |
| `INTERNAL_CLIENTS` | empty | Comma-separated client certificate DNS SANs allowed on `POST /welcome`. Empty allows nobody |
| `STORE_BACKEND` | `memory` | Where the claims live. `redis` in a tenant (the chart sets it). `memory` keeps them in one process, for tests |
| `REDIS_HOST`, `REDIS_PORT`, `REDIS_PASSWORD` | `redis`, `6379`, none | The tenant's Redis. The chart reads all three from the `host`, `port` and `password` keys of the `redis-auth` Secret, which the redis chart creates. `REDIS_PASSWORD` is required with `STORE_BACKEND=redis`. We keep it out of the config we log at startup |

The redis chart serves TLS only (`port 0`, `tls-port 6379`) and requires a client certificate (`tls-auth-clients yes`). So we connect over TLS, verify the server certificate against `TLS_DIR/ca.crt` and the name `redis`, and present this pod's own `notification-tls` certificate, which has the `clientAuth` usage and chains to the same CA. `REDIS_HOST` stays the relative name `redis`, because the server certificate's SAN is `redis` and the first search domain, `<namespace>.svc.cluster.local`, answers it at once.

Tenant pods can't reach Mailpit by default (decision 22). Our blueprint declares `platformEgress: [mail]`, so the extended namespace operator writes `allow-egress-platform-mail` in each tenant namespace. That policy lets only pods labelled `tlm.quantaspace.com/service: notification` reach Mailpit, and only on TCP 1025. We need no ExternalName Service. A real deployment swaps Mailpit for a real mail provider through `smtp.host` and `smtp.port`.

## Scaling

The plan's default replicas.

## Helm chart and operator

- Chart at `/charts/notification`. Its `values.yaml` defaults are the image, `replicaCount: 1`, `smtp.host`, `smtp.port`, `storeBackend: redis`, `redis.secretName: redis-auth`, `productName`, `mailFrom` and `internalClients`. No secret lives in values: the Redis credentials come from the Secret by `secretKeyRef`. Its pods carry `tlm.quantaspace.com/service: notification`, outside the selector, which the mail egress policy selects on.
- Its Helm operator lives at `/operators/helm/notification` and watches the `NotificationService` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates its CR after auth and redis are ready. It triggers the welcome email only once this CR reports Ready.

## Default ServiceBlueprint

```yaml
apiVersion: tlm.quantaspace.com/v1alpha1
kind: ServiceBlueprint
metadata:
  name: notification
spec:
  target:
    apiVersion: nexus.quantaspace.com/v1alpha1
    kind: NotificationService
  dependsOn: [auth, redis]
  eligibility:
    plans: [free, subscription]
  defaultEnablement: optOut
  valueMapping:
    tenantName: tenant.name
    replicaCount: plan.replicas
    podDisruptionBudget: plan.pdb
    podAntiAffinity: plan.pdb
  readiness:
    condition: Deployed
  # Only this blueprint's pods may reach the platform SMTP server (decision 44).
  platformEgress: [mail]
  onboarding:
    inviteAdmin: {path: /welcome, servicePort: 8443}
```

TLM never names notification. It sends the invite through whichever applicable blueprint declares `onboarding.inviteAdmin`, after the admin exists.

We give notification no route: all of its endpoints are internal and stay reachable only inside the tenant namespace, over mutual TLS (decision 33). We map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32), and we leave out `autoscaling` because this chart has no HPA.

The invite needs this service. If a Tenant disables `notification`, no applicable blueprint declares `inviteAdmin`, so no invite is sent and `status.invitationSent` stays false. The admin is still created. The tenant operator keeps the setup link in the Secret `tlm-admin-invite` in the tenant namespace, under the key `setupURL`, and writes one event on the Tenant, `InvitationNotSent`, that names that Secret. Someone with access to the namespace delivers the link by hand.

This departs from the original design, which put the link itself in the Tenant's events. Anyone who can read events would see a live token there, and events aren't protected the way Secrets are. So the token stays in a Secret, and the event only points to it.

## Implementation

Written in Python. Its only state is the welcome claims, in the tenant's Redis (`notification/claims.py`), behind the `ClaimStore` interface. `MemoryClaimStore` backs the unit tests. `tests/test_claims.py` runs one contract suite against the memory store, the Redis store on a fake client, and, when `NOTIFICATION_TEST_REDIS_URL` names one, a real Redis.

Because notification now depends on redis, a Tenant can't disable `redis` while `notification` is enabled (tlm-platform ADR 0001 decisions 4 and 59).

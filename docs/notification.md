# Nexus: notification service

## Purpose

Sends email alerts for mentions and DMs, plus the workspace admin's welcome email.

## Endpoints

- `POST /notify` is internal. The messaging service calls it. Not built yet: it answers 501.
- `POST /welcome` is internal. The operator calls it during bootstrap.
- `/healthz` and `/readyz`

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
| `200 {"status":"duplicate"}` | We sent this key in the last 24 hours, so we sent nothing |
| `502 {"error":"smtp_unavailable"}` | The mail server failed. We didn't record the key, so TLM's retry sends |
| `400 {"error":"invalid_request"}` | A missing or malformed key or body. We never echo the values. `email` must be exactly one bare address: we parse it and require the result to equal the input, as auth does, so `a,b@example.com` or `Jane <j@example.com>` can't add recipients |
| `403 {"error":"forbidden_client"}` | The caller isn't an internal client |

We send with plain SMTP to `SMTP_HOST:SMTP_PORT`, with no authentication and no TLS, which decision 44 allows for the demo Mailpit. The send has a 5 s timeout on each socket operation, the connect included, and runs in a worker thread. TLM's operator gives a whole hook call 10 s, so a mail server that is down, or whose packets a policy drops, still gets the operator a `502 smtp_unavailable` rather than a timeout. The `Message-ID` comes from the idempotency key, so a resent duplicate carries the same one.

**Dedupe.** We remember each key in process memory for 24 hours after SMTP accepts its message, up to 10,000 keys. Concurrent requests with the same key wait for each other, so only one sends. We keep no store, so this is best effort: a retry that reaches another replica, or comes after a restart, sends a second, identical email with the same single-use link. TLM accepted that at-least-once window: it lies only between a successful send and the operator's status write.

**Telemetry.** The counter `nexus_notification_emails_total{tenant, kind="welcome", result}` counts `sent`, `duplicate` and `failed`. The request span gets `tenant` and `outcome`. A child span, `smtp.send`, carries only `tenant` and `result`. Each request logs one line with the tenant, the first 12 hex characters of the key's SHA-256 and the result. No log line or span holds the recipient, the names, the subject, the body or the link.

## Config

Env vars:

| Var | Default | Meaning |
|---|---|---|
| `SMTP_HOST`, `SMTP_PORT` | `mailpit.platform-mail.svc.cluster.local.`, `1025` | The mail server. For the demo, the platform's shared Mailpit, whose web UI shows the emails. We use an absolute name, with the trailing dot. A relative name with fewer than 5 dots walks the pod's DNS search list first. On kind that list ends in the node's `localdomain`, which CoreDNS forwards upstream and waits out, so every send lost 10 s |
| `PRODUCT_NAME` | `Nexus` | The product name in the subject and the body |
| `MAIL_FROM` | `no-reply@example.com` | The sender |
| `INTERNAL_CLIENTS` | empty | Comma-separated client certificate DNS SANs allowed on `POST /welcome`. Empty allows nobody |

Tenant pods can't reach Mailpit by default (decision 22). Our blueprint declares `platformEgress: [mail]`, so the extended namespace operator writes `allow-egress-platform-mail` in each tenant namespace. That policy lets only pods labelled `tlm.quantaspace.com/service: notification` reach Mailpit, and only on TCP 1025. We need no ExternalName Service. A real deployment swaps Mailpit for a real mail provider through `smtp.host` and `smtp.port`.

## Scaling

The plan's default replicas.

## Helm chart and operator

- Chart at `/charts/notification`. Its `values.yaml` defaults are the image, `replicaCount: 1`, `smtp.host`, `smtp.port`, `productName`, `mailFrom` and `internalClients`. Its pods carry `tlm.quantaspace.com/service: notification`, outside the selector, which the mail egress policy selects on.
- Its Helm operator lives at `/operators/helm/notification` and watches the `NotificationService` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates its CR after auth is ready. It triggers the welcome email only once this CR reports Ready.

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
  dependsOn: [auth]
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

Written in Python. It's stateless, and keeps no data store of its own.

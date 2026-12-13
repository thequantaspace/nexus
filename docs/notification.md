# Nexus: notification service

## Purpose

Sends email alerts for mentions and DMs, plus the workspace admin's welcome email.

## Endpoints

- `POST /notify` is internal. The messaging service calls it.
- `POST /welcome` is internal. The operator calls it during bootstrap.
- `/healthz` and `/readyz`

## Welcome email

- Goes to `spec.admin.email` once the admin account is created as pending.
- Subject: "Welcome to \<product name>". The product name is a platform setting, because the name isn't final yet.
- Contains the admin's first name, the tenant URL, and a setup link of the form `https://<subdomain>.<rootDomain>/setup?token=<token>`. It never contains a password.
- When it succeeds, the operator sets `status.invitationSent` to true, so the invite is never sent twice.
- If the token expires before activation, adding the annotation `tlm.quantaspace.com/resend-invite` to the Tenant issues a new token and sends the invite again.

## Config

Env vars: `SMTP_HOST` and `SMTP_PORT`. For the demo, point them at a Mailpit or MailHog container so the emails can be viewed in a web UI.

## Scaling

The plan's default replicas.

## Helm chart and operator

- Chart at `/charts/notification`. Its `values.yaml` defaults are the image, `replicaCount: 1`, `smtp.host` and `smtp.port`.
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
```

We give notification no route: all of its endpoints are internal and stay reachable only inside the tenant namespace, over mutual TLS (decision 33). We map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32), and we leave out `autoscaling` because this chart has no HPA.

The invite needs this service. If a Tenant disables `notification`, no invite is sent, and the setup link is written to the Tenant's events for an operator to deliver by hand.

## Implementation

Written in Python. It's stateless, and keeps no data store of its own.

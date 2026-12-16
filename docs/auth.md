# Nexus: auth service

## Purpose

Handles users, logins and tokens for one tenant. Every other service depends on it, so the operator deploys it first and holds back the rest until it's ready.

## Endpoints

- `POST /login` signs a user in and returns a JWT. Routed.
- `GET /setup` serves the page behind the setup link, a minimal HTML form. Routed.
- `POST /setup` completes the admin invite. It takes the setup token and the new password. Routed.
- `POST /users` creates the admin. Internal only.
- `GET /users/status` reports the admin's state. Internal only.
- `GET /validate` checks a token. Internal: it gets no route, and no service calls it, because every service verifies tokens itself (see [Tokens](#tokens)).
- `/healthz` and `/readyz`. With the Postgres store, `/readyz` also pings the database, with a 1 s limit.

Every response on 8443, including the mux's 404 and 405, carries `X-Nexus-Service: auth`, so a caller can tell which service answered.

`POST /users` and `GET /users/status` implement TLM's onboarding contract, version 1: the `provisionAdmin` and `adminStatus` hooks in our blueprint. They have no route (decision 33). On 8443, they serve only an internal client, which the chart sets to `tlm-tenant-operator.tlm-system.svc`. Every other client, including the shared Gateway's `tlm-gateway` and other tenant services, gets `403 {"error":"forbidden_client"}`.

### `POST /users`

The request carries the header `Idempotency-Key: tlm-admin-<Tenant UID>` and a JSON body. TLM's fields are the first four. `role` comes from the blueprint's `fields`.

```json
{"firstName": "Jane", "lastName": "Doe", "email": "admin@example.com", "reissueSetupToken": false, "role": "workspace-admin"}
```

| Response | Meaning |
|---|---|
| `201 {"state":"pending","setupToken":"<t>","setupTokenExpiresAt":"<RFC 3339>"}` | We created the admin and its first setup token |
| `200 {"state":"pending"}` | A replay of the same key, so we create nothing and return no token |
| `200 {"state":"pending","setupToken":...,"setupTokenExpiresAt":...}` | A reissue (`reissueSetupToken: true`), which makes every earlier token invalid |
| `200 {"state":"active"}` | A replay after the admin finished setup |
| `409 {"error":"already_active"}` | A reissue for an admin who is already active |
| `409 {"error":"email_taken"}` | The email belongs to a user created under another key |
| `422 {"error":"idempotency_key_reused"}` | The key was used with another email |
| `400 {"error":"invalid_request"}` | A missing or malformed key or body |
| `403 {"error":"forbidden_client"}` | The caller isn't an internal client |
| `503 {"error":"unavailable"}` | The store failed, so the caller retries |

We compare and store the email in lower case. We check `email_taken` under the unique constraint, not with an earlier read, so two concurrent calls can't both create a user. A reissue for a key we don't know creates the admin, as a plain call would. Responses that carry a token are `Cache-Control: no-store`.

### `GET /users/status?key=<idempotency key>`

It answers `200 {"state":"pending"}` or `200 {"state":"active"}`, or `404 {"error":"not_found"}` for a key we don't know. TLM polls it until the admin is active.

**Internal client rule.** Notification applies the same rule to `POST /welcome`. A caller is an internal client when all three hold:

- Its certificate chains to `platform-ca`. The TLS handshake checks this, because the listener requires a client certificate signed by `ca.crt`.
- The certificate has the `clientAuth` extended key usage. A certificate without the extension doesn't qualify.
- One of its DNS SANs, in any position, equals an entry in `INTERNAL_CLIENTS` exactly.

URI, email and IP SANs and the subject CN never count, even when they hold the right value. We match DNS SANs only because `platform-ca` issues our service names as DNS SANs. The operator's old bare name, `tlm-tenant-operator`, is no longer accepted.

### `GET /setup` and `POST /setup`

`GET /setup?token=<t>` returns an HTML form, with the token in a hidden field and HTML-escaped, and two password fields. It never looks the token up, so it reveals nothing about which tokens exist, and it answers 200 with or without one. TLM's smoke check relies on that. It sends `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'`. `frame-ancestors` stops other sites framing the page to trick a click, and `base-uri` stops an injected `<base>` tag redirecting the form. The form posts to `/setup` with no query string, so the token travels in the request body, not in a URL.

`POST /setup` takes JSON `{"token": "...", "password": "..."}`, or the form's `application/x-www-form-urlencoded` fields `token`, `password` and `password_confirm`. Both kinds of request get a JSON answer, with `Cache-Control: no-store`:

| Response | Meaning |
|---|---|
| `200 {"state":"active"}` | The password is set, the account is `active` and the token is used up |
| `400 {"error":"weak_password"}` | The password fails the policy. The token is left untouched |
| `400 {"error":"invalid_token"}` | An unknown, used or expired token. All three give the same body |
| `400 {"error":"invalid_request"}` | A bad body, or the form's two passwords differ |
| `503 {"error":"busy"}` with `Retry-After: 1` | Both hashing slots are taken. The token is left untouched |
| `503 {"error":"unavailable"}` | The store failed |

A password has 12 to 72 bytes in UTF-8 and isn't only whitespace. We hash it with bcrypt at cost `PASSWORD_BCRYPT_COST` (10 by default). We chose bcrypt over argon2id because argon2id's recommended memory cost would use most of the pod's 64 MiB per request. We look the token's hash up first. An unknown, used or expired token gets `invalid_token` without running bcrypt, so a flood of bad requests costs only a database lookup each. That makes a dead token answer faster than a live one. The difference tells an attacker nothing useful, because a token is 256 random bits and can't be guessed. We run at most two hashes at once (`accounts.MaxConcurrentHashes`). One hash at cost 10 takes about 0.5 s of the pod's 0.1 CPU, so a burst of valid setups would otherwise starve every other request. A request that finds both slots taken gets `503 busy` at once instead of queueing. We hash before the transaction, so the row lock stays short. Then, in one transaction, we lock the token row if it's unused and unexpired, set the password hash and `state = 'active'`, and mark the token used. Two concurrent uses of one token can't both succeed.

### `POST /login`

It takes `{"email": "...", "password": "..."}` and answers with `Cache-Control: no-store`:

| Response | Meaning |
|---|---|
| `200 {"token":"<jwt>","tokenType":"Bearer","expiresAt":"<RFC 3339>"}` | Signed in |
| `401 {"error":"invalid_credentials"}` | An unknown email, a `pending` user or a wrong password. All three give the same body |
| `400 {"error":"invalid_request"}` | A bad body, or a password over 1024 bytes |
| `503 {"error":"busy"}` with `Retry-After: 1` | Both hashing slots are taken |
| `503 {"error":"unavailable"}` | The store failed |

We run exactly one bcrypt comparison per sign-in, in one of the two hashing slots that `POST /setup` uses. For an unknown email or a `pending` user we compare against a fixed dummy hash, so a refusal takes as long as a wrong password and the timing doesn't reveal which emails exist.

### `GET /validate`

It takes `Authorization: Bearer <jwt>` and answers `200 {"sub":"<user id>","role":"<role>","exp":<unix seconds>}`, or the `401` every service gives for a bad token. It needs no client allow-list: the token is the credential, and the answer holds nothing its holder can't read.

## Tokens

We sign session tokens as compact JWTs with HS256. Every service verifies them locally with the same key, so a request never waits on auth.

- The key is the UTF-8 bytes of `JWT_SECRET` exactly as given. We never base64-decode it.
- The header is `{"alg":"HS256","typ":"JWT"}`. The claims are `iss` (`nexus-auth`), `aud` (`nexus`), `sub` (the user's UUID), `tenant`, `role`, `iat` and `exp`, all required.
- A verifier accepts `alg` exactly `HS256` and nothing else, so `none`, `HS512` and `hs256` all fail. It compares the signature in constant time, then checks `iss`, `aud`, `tenant` against its own `TENANT_NAME`, and `exp` with 30 seconds of leeway for clock skew.
- A token lives for `JWT_TTL` (1 hour by default). There is no refresh: the user signs in again.
- A refused token gets `401 {"error":"unauthorized"}` with `WWW-Authenticate: Bearer`. The request span records `auth_outcome` (`ok`, `missing`, `expired` or `invalid`), never the token.

Because each tenant has its own random `auth-jwt` Secret and every verifier checks `tenant`, a token from one tenant is refused by every other tenant.

`tests/jwt/vectors.json` holds shared test vectors: one signed token, valid tokens and 20 invalid ones, each with the reason. The Go verifiers (auth, messaging, search), the Python one (workspace) and the Rust ones (realtime-gateway, video) all run them in their unit tests, so all implementations agree.

## Admin bootstrap

- The bootstrap starts only after the Tenant's TenantReady condition is True, meaning the namespace, every service CR and the tenant's route are ready.
- After TenantReady, the operator also runs a smoke check through the tenant URL, and the bootstrap starts only once it passes.
- The operator calls `POST /users` to create the admin from `spec.admin`, with the role `workspace-admin` and full access. The account is created as `pending`, with no password.
- Auth issues a single-use setup token, stored hashed, that expires after 72 hours (configurable through `SETUP_TOKEN_TTL`). The token is 32 random bytes in base64url without padding, 43 URL-safe characters. We store only its SHA-256: a 256-bit random token needs no salt or slow hash.
- `POST /setup` takes the token and a new password. It sets the password, marks the account `active`, and invalidates the token.
- Passwords are never generated by the platform or sent by email.

## Config

Env vars:

| Var | Default | Meaning |
|---|---|---|
| `TENANT_NAME` | required | The tenant, on every metric and span |
| `JWT_SECRET` | required | From the Secret `auth-jwt`, which the tenant operator generates from our blueprint's `generatedSecrets`. Auth refuses to start without it, and logs only that it's set |
| `PORT`, `ADMIN_PORT` | `8443`, `9090` | The mTLS port and the plain health and metrics port |
| `JWT_TTL` | `1h` | How long a session token works, a Go duration from 5m to 24h |
| `STORE_BACKEND` | `memory` | `postgres` in a tenant (the chart sets it), `memory` for tests |
| `SETUP_TOKEN_TTL` | `72h` | How long a setup token works, a Go duration from 1m to 720h |
| `INTERNAL_CLIENTS` | empty | Comma-separated client certificate DNS names allowed on the internal endpoints. Empty allows nobody |
| `PASSWORD_BCRYPT_COST` | `10` | bcrypt cost, 10 to 14 |
| `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` | `DB_PORT` 5432 | With `postgres`, from the Secret `pg-auth-app` (keys `host`, `port`, `database`, `username`, `password`) |
| `DB_SSLMODE` | `require` | We use `require`, not `verify-full`: the only CA Secret CloudNativePG gives us also holds the CA key, which we won't mount into auth |

Written in Go. Users and setup tokens are stored in the tenant's Postgres, through the `UserStore` interface (`internal/store`). It has two implementations, `memory` and `postgres` (pgx), and both pass one shared contract suite, `storetest`. We run the Postgres side with `make store-contract-test`, against a throwaway Postgres pod in the kind cluster. Auth creates its tables at startup from embedded SQL migrations, under a Postgres advisory lock, so two replicas can't race: `users` and `setup_tokens`, with one live token per user.

Logs and spans never carry an email, a name, a setup token, a session token or a password. Each onboarding and sign-in request logs one line, with the route and an `outcome` code, and its span gets the attributes `tenant` and `outcome`. Database errors are logged by their SQLSTATE only, because Postgres error details can quote row values.

## Scaling

Free gets 1 replica. Subscription gets 2 or more replicas, an HPA and a PDB.

## Helm chart and operator

- Chart at `/charts/auth`. Its `values.yaml` defaults are the image, `replicaCount: 1`, autoscaling off, the PDB off, resources, the JWT secret name, `storeBackend: postgres`, `postgres.secretName: pg-auth-app`, `setupTokenTTL: 72h`, `internalClients: [tlm-tenant-operator.tlm-system.svc]` and `bcryptCost: 10`. Its pods carry `tlm.quantaspace.com/service: auth`, outside the selector, so TLM's onboarding NetworkPolicy can select them.
- Its Helm operator lives at `/operators/helm/auth`, built with `operator-sdk init --plugins helm`, and watches the `AuthService` kind in `nexus.quantaspace.com/v1alpha1`.
- The tenant operator creates the `AuthService` CR first. The other service CRs wait until its status shows the release as deployed and the pods as ready.

## Default ServiceBlueprint

Auth depends only on the tenant's Postgres, so it's the first application service created. It's on for every plan.

```yaml
apiVersion: tlm.quantaspace.com/v1alpha1
kind: ServiceBlueprint
metadata:
  name: auth
spec:
  target:
    apiVersion: nexus.quantaspace.com/v1alpha1
    kind: AuthService
  dependsOn: [postgres]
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
    - {path: /login, pathType: Exact, servicePort: 8443}
    - {path: /setup, pathType: Exact, servicePort: 8443}
  # TLM creates this Secret with a random value before it creates the AuthService (decision 26).
  generatedSecrets:
    - {name: auth-jwt, key: JWT_SECRET}
  # The onboarding hooks TLM calls over mutual TLS to bootstrap the first admin. Neither path is routed.
  onboarding:
    provisionAdmin: {path: /users, servicePort: 8443, setupPath: /setup, fields: {role: workspace-admin}}
    adminStatus: {path: /users/status, servicePort: 8443}
```

TLM never names auth. It finds the admin bootstrap through `onboarding`: it calls `provisionAdmin` once the Tenant is TenantReady and `GET https://<host>/setup` returns 200 through the tenant route, and it builds the setup link `https://<host>/setup?token=<token>` from `setupPath`. It creates `auth-jwt` from `generatedSecrets`.

We route only the endpoints a browser or the public API needs, each to port 8443 (decision 33), and we map `podDisruptionBudget` and `podAntiAffinity` from `plan.pdb` (decision 32).

The validating webhook rejects disabling `auth` on a Tenant, because every other service depends on it.

# 054 — Access-Token Contract: Which Client May Use Which Service

**Status:** decided by the owner on 2026-12-22. Steps 1 to 4 of the rollout (§4) are live since 2026-12-22; step 5 is the documentation.
**Tracking:** `doemefu/homelab-auth-service#101`, `doemefu/homelab-device-service#81`, `doemefu/homelab-data-service#25`
**Producer:** `homelab-auth-service`. **Consumers:** auth-service's own API, `homelab-device-service`, `homelab-data-service`.
**Unchanged:** the MCP hub and the club MCP server (spec 080 §4), IoT device clients (spec 053), every ID token.

## 1. Decision

auth-service decides **when it issues an access token** which services the token is for, and writes their names into
`aud`. Each service checks one fixed value: its own name. No service keeps a list of clients.

- The rule lives in auth-service's `application.yaml`: a map from service scope to service, and the services of
  `furchert-ch`'s user tokens. *Which client holds which scope* stays in the client registration, where it is
  already enforced; there is no second table.
- The client id **stays in `aud` permanently**, as the first value. An older release of a service that still checks
  it keeps working, so each service can be rolled back alone.
- Services keep rejecting ID tokens (`azp` claim, `fleet-invariants.md` INV-LOGOUT-1).
- A change reaches running sessions with the next token, at most 15 minutes later. Asking auth-service on every
  request (introspection) was considered and not chosen.

## 2. Services and their names

| Service | Audience | Required by |
|---|---|---|
| auth-service API | `https://auth.furchert.ch/api/v1` | `/api/v1/**` only. `/userinfo` has no audience check; every OIDC client needs it |
| device-service | `https://device.furchert.ch` | REST and STOMP `CONNECT` |
| data-service | `https://data.furchert.ch` (identifier only: no DNS record, no tunnel route) | `/api/netmon/**` and `/api/webanalytics/**` |

Compared exactly, no trailing-slash normalisation. A name must never equal a client id or the issuer
(`https://auth.furchert.ch`). `aud` with several values is an array; with one value it may be a string.

## 3. Who gets what

| Access token | `aud` | Why |
|---|---|---|
| `furchert-ch`, signed-in user | `furchert-ch`, auth-service API, device-service | `/dashboard/auth` and `/dashboard/devices` forward the user's token |
| `furchert-ch`, `netmon:read` / `analytics:write` / `analytics:read` | `furchert-ch`, data-service | `/dashboard/network`, event forwarding, `/dashboard/analytics` |
| `device-service`, `clients:admin` | `device-service`, auth-service API | device client administration |
| `data-service`, `login-events:read` | `data-service`, auth-service API | login-event pull |
| `litellm`; `device-service` sign-in | the client id only | sign-in and `/userinfo` only |
| IoT device clients (`mqtt:*`) | the client id only | no HTTP API |
| `claude-mcp-hub`, `claude-club-mcp` | only their own server's URL, no client id (unchanged) | spec 080 §4.2 |

Rules for auth-service:
- `client_credentials`: the audiences of the **granted** scopes. User grants (sign-in and refresh): the client's
  `user-token-audiences`. Nothing mapped: `aud` stays the client id. The `resource` request parameter never adds a value.
- Access tokens only. `typ`, `role`, `scope`, `sub` and lifetimes do not change. Tokens do **not** become `at+jwt`, so
  the ordering constraint of spec 080 §4.5 is not touched.
- `aud` is stored with the authorization and read back on every refresh; it must be a mutable list (spec 080 §4.2).
- A client missing from the database must not stop the start-up. The mapping is checked by tests on the production YAML.

| Key in auth-service `application.yaml` | Content |
|---|---|
| `app.oidc.scope-audiences` | service scope → audience; keys in brackets (`"[netmon:read]"`), otherwise Boot drops the colon |
| `app.oidc.clients[].user-token-audiences` | audiences of this client's user tokens; default empty |

## 4. Rollout

A merge to `main` deploys. "Live" means the new pod is ready **and the old one is gone**.

**Live since 2026-12-22**, each step checked by the owner on the dashboard: step 1 `homelab-auth-service#199`,
step 2 `homelab-device-service#157`, step 3 `homelab-data-service#92`, step 4 `homelab-auth-service#203`. The table is kept as the record of the
order and for the rollback column.

| Step | Repo | Change | Before merging | Must hold afterwards | Rollback |
|---|---|---|---|---|---|
| 1 | auth-service | Issue the audiences of §3 next to the client id. No service checks them yet | this contract | Sign-in and all dashboard pages work, **and still work 20 minutes later** (first refresh); login-event pull, LiteLLM and hub sign-in unchanged. **The issued `aud` values match §3** for `furchert-ch` (user and service token) and `data-service`: read-only query in auth-service `DEPLOYMENT.md`, "Service audiences". The pages alone cannot show this | Revert. Only while 2 and 3 are not live |
| 2 | device-service | `audiences: https://device.furchert.ch` instead of `furchert-ch`. Issuer, ID-token and ADMIN checks stay | **step 1 live for ≥ 20 minutes** and all its checks passed, the query included | `/dashboard/devices` loads; a token with only `furchert-ch` in `aud` gets 401 (test) | Revert, at any time, independent of 3 and 4 |
| 3 | data-service | `audiences: https://data.furchert.ch` instead of `furchert-ch`; the three client lists (`netmon.api.allowed-clients`, `webanalytics.api.write-clients`, `read-clients`) go. Issuer, ID-token and scope checks stay, and so does the 403 for any token with a `ROLE_*` authority on `/api/webanalytics/**` (100 §6.1, §8.1); `/api/netmon/**` answers it as well now | as step 2 | `/dashboard/network` and `/dashboard/analytics` load; the furchert-ch queue reports no 401 (a second 401 drops a batch) | Revert, at any time, independent of 2 and 4 |
| 4 | auth-service | `/api/v1/**` requires its own audience instead of the three client ids. **Issued tokens do not change** | as step 2; recommended after 2 and 3 | `/dashboard/auth` loads; login-event pull works; device-service's `clients:admin` token is still accepted (test `existingServiceTokenStillAcceptedOnAdminApi`) | Revert `#203`, at any time |
| 5 | homelab, furchert-ch | Documents that describe today's state: 052 (device-service), 060 §7.5, 080 §4.5, 100 §6.1/§8.1/§11 | 2 to 4 live | — | — |

- **Why 20 minutes:** tokens live 15 minutes, plus 60 seconds clock skew and a margin. Callers reuse a token until
  shortly before it expires, so older tokens are in use for that long. Steps 2 to 4 need no wait between them, only their checks.
- **Why the client lists could go in step 3**, although 060 §7.5 had them as a second check: auth-service issues service
  scopes only through `client_credentials` (`ServiceScopes`), and only such tokens carry the data-service name.
- **Rollback floor (active):** while step 2 (`homelab-device-service#157`) or step 3 (`homelab-data-service#92`) is live,
  **auth-service must not go back behind step 1 (`homelab-auth-service#199`)**, not even for an unrelated reason. Tokens would
  lose the service names, and both services would answer 401. If it cannot be avoided, revert 2 and 3 first, wait until
  that is live, then revert auth-service. Step 4 (`homelab-auth-service#203`) can be reverted at any time.
- No step needs a new secret, environment variable, playbook or database migration.

## 5. Adding a client or a service later

**A client for an existing service.** Only auth-service changes.
1. Service-to-service: register the client with the scope it needs. For a client that is already in the database the
   scope needs a Flyway migration, because the seeder skips existing clients. The audience follows from the scope.
2. Acting for a signed-in user: set `user-token-audiences` on the client, with only the services it calls.

**A new scope.** Add it to auth-service's `ServiceScopes` and to `scope-audiences`; the service checks the scope.

**A new service.** Pick a URL-style name and add it to §2 and §3. Map its scopes, or add it to a client's
`user-token-audiences`, and let auth-service go live first. The service then requires its own audience and the issuer,
rejects ID tokens, and maps its endpoints to roles or scopes. If a caller already uses the service, wait 20 minutes in between.

**A server for third-party connectors** (like the hub) uses `access-token-audience` instead (spec 080 §4).

## 6. Owner decisions settled

| # | Decision |
|---|---|
| D1 | Names are URLs, as in §2. They cannot collide with client ids, and the MCP servers already use this form |
| D6 | One user token of `furchert-ch` is valid at auth-service **and** device-service, because both dashboard pages use it. Accepted while the token stays on the furchert-ch server. **Decide again before a token is sent to the browser** (for example for a live STOMP stream) |

The former D2 to D5 are not part of this contract. `role` in the tokens of sign-in-only clients (D2, D3) stays as it
is. Device control is ADMIN only and live (D4). A separate netmon client (D5, `homelab-auth-service#102`) is optional;
with it, only the client registration changes.

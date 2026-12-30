# ADR-022: OpenID Connect hardening: accounts, administrators, sessions and sign-out

- Status: accepted (2026-12-30)
- Builds on [ADR-013](ADR-013-server-mode-auth-rbac-audit.md) (sign-in, roles, audit) and [ADR-021](ADR-021-https-reverse-proxy.md) (canonical https origin). Guide: [deployment/oidc.md](../deployment/oidc.md).

## Context

ADR-013 implemented the authorization code flow with PKCE (S256), `state` bound to the browser by a short-lived cookie (login CSRF), a single-use attempt, and ID-token checks: JWKS signature with asymmetric algorithms only, `iss`, `aud`/`azp`, `exp`/`iat`/`nbf` with 60 s leeway, and the nonce. It also covered verified-email domain rules, sessions stored as SHA-256 hashes with idle and absolute limits, deny-by-default project RBAC and a hash-chained audit log. A review against the hardening request found these gaps:

1. **Administrators came from the e-mail claim alone**, recomputed on every request. Any account that presented a verified, listed address was an administrator: a second account at the same provider, an address reassigned to someone else, or a provider that lets users set their own address and marks it verified.
2. **Adding a member by e-mail picked the first match** when several accounts shared a verified address, so access went to whichever account happened to sort first.
3. **Accounts could not be disabled or signed out** except by editing the database. `disabled_at` was checked, but nothing set it.
4. **A completed sign-in left the browser's previous session alive** (session fixation, if a cookie had been planted or left behind).
5. **Sign-out ended only Axiom's session.** The provider's session stayed, so "Sign in" logged straight back in.
6. **Smaller points:**
   - provider endpoints could be `http://` anywhere;
   - a token without `kid` was matched to the first key in the JWKS;
   - a non-JSON token response raised an unhandled error;
   - an old ID token with a valid signature could be presented again until `exp`;
   - subject and e-mail lengths were unbounded;
   - removing a domain from `AXIOM_OIDC_ALLOWED_DOMAINS` did not affect existing sessions.
7. **Projects created in local mode** have no members, so they are invisible in server mode. That is safe, but there was no controlled way to give them an owner.

## Decision

1. **Accounts are (issuer, subject); e-mail never links accounts.** A new subject is a new account even if its address matches an existing one. Nothing is merged automatically, because an address does not prove who owns an account.
2. **Administrators need a grant bound to their account** (`admin_grants`, migration `0017`). An account is an administrator only while all three hold:
   - it has an active grant;
   - its e-mail is verified;
   - that address is still on `AXIOM_ADMIN_EMAILS`, so removing it takes effect on the next request.

   Grants are made by `AXIOM_ADMIN_PROVISIONING`:
   - `sign_in` (default): at sign-in, for a verified listed address. A grant is refused, and audited as `admin_grant` `denied` with a reason, in four cases:
     - another account already holds a grant for that address;
     - several verified accounts share it;
     - the account's grant was revoked earlier (only the CLI restores it);
     - the account is disabled.
   - `cli`: only `axiom-admin admin-grant <user id>`.

   `axiom-admin admin-grant` resolves the conflicts above and still requires a verified, listed address, and no other account may hold an active grant for it. An unverified address never counts.

   Administrators see the user list and the audit log. As before, they get **no** access to project data.
3. **Member invitations refuse ambiguous addresses** with `409 ambiguous_user`. The operator disables the wrong account (`axiom-admin users`, `user-disable`).
4. **Operator commands** (`axiom-admin`):
   - `users`, `admins`;
   - `user-disable` (also ends every session), `user-enable`;
   - `sessions-revoke`;
   - `admin-grant`, `admin-revoke`;
   - `project-owner <project> <user>`, which works only for a project with **no** owner, so it cannot be used to enter a project that has one.

   Each change is an audit event (`admin <command>`).
5. **Sessions.**
   - A completed sign-in ends the session whose cookie the browser sent (session fixation).
   - Sessions also end when the account is disabled, or when its address is no longer in an allowed domain. This is checked on every request.
   - The existing idle (`AXIOM_SESSION_IDLE_MINUTES`) and absolute (`AXIOM_SESSION_MAX_HOURS`) limits stay.
6. **Sign-out.**
   - `POST /auth/logout` ends this browser's session, or every session of the account with `{"everywhere": true}`, and clears the cookie.
   - It returns `provider_logout_url` when the provider publishes `end_session_endpoint` and `AXIOM_OIDC_PROVIDER_LOGOUT=auto`. That is OpenID Connect RP-Initiated Logout 1.0, with `client_id` and `post_logout_redirect_uri=<public url>/sign-in?signed_out=1`. The UI then goes there.
   - No ID token is stored, so there is no `id_token_hint`, and providers may ask the user to confirm (Keycloak does).
   - Axiom's sessions are already ended either way.
   - An `end_session_endpoint` that is not https is ignored.
7. **Token and provider checks added:**
   - endpoints must be `https://`; `http://` only for loopback with `AXIOM_ALLOW_LOOPBACK_HTTP=1`;
   - without `kid`, a token is accepted only if the JWKS has exactly one signing key, and keys with `use` other than `sig` are ignored;
   - `iat` no more than 60 s in the future and no older than 10 minutes, the lifetime of a sign-in attempt, so an old token cannot be replayed into a new attempt;
   - a non-empty nonce is required;
   - `sub` is 1–255 characters, and an e-mail that is over 320 characters or malformed is treated as absent;
   - a token response that is not JSON, has no `id_token`, or has one over 16 KiB is refused;
   - settings validation: `AXIOM_ADMIN_EMAILS` must be full addresses and `AXIOM_OIDC_ALLOWED_DOMAINS` bare domain names. Matching is exact: `sub.example.org` is not `example.org`.
8. **Audit events** (never tokens, codes, e-mail addresses, subjects or other claims; only ids and reason codes):
   - `account_created` (with `email_verified`);
   - `sign_in` ok/failed with a reason;
   - `admin_grant` ok/denied with a reason;
   - `sign_out` with its scope, the number of sessions and whether provider logout was offered;
   - `admin <command>` for operator actions.

## Consequences

- **Existing administrators lose their rights until their next sign-in** after the upgrade (in `sign_in` mode), or until `axiom-admin admin-grant` (in `cli` mode). The migration grants nothing, so it cannot make anyone an administrator.
- **Breaking API change:** `SignedOut` gains `sessions_ended` and `provider_logout_url`, and `AdminUser` gains `is_admin`. The generated TypeScript types are regenerated.
- **The provider must allow the post-logout return address** `https://<host>/sign-in?signed_out=1`. Otherwise it shows an error after sign-out; Axiom's session is still ended.
- Two accounts with one address now need an operator decision before either becomes an administrator or is added to a project by that address.

## Not done (documented limitations)

- **Back-channel and front-channel logout** (the provider telling Axiom that a session ended) are not implemented. An account removed or disabled at the provider keeps its Axiom sessions until they idle out (default 60 minutes) or reach their maximum age (default 12 hours). Use `axiom-admin user-disable` or `sessions-revoke` for immediate effect, or shorten `AXIOM_SESSION_IDLE_MINUTES`.
- **No refresh or re-check against the provider** during a session (no userinfo polling or token refresh).
- **No `id_token_hint`**, because ID tokens are not stored. Keycloak and others ask the user to confirm the sign-out.
- **Providers without `email_verified`.** Microsoft Entra ID does not put `email_verified` in ID tokens, as far as its documentation shows. With Entra, `AXIOM_OIDC_ALLOWED_DOMAINS` and `AXIOM_ADMIN_EMAILS` will not match anyone, which fails closed. Axiom has **not** been tested against Entra ID; see the guide.
- **Signed-in users do not have a UI to see and end their other sessions** beyond "Sign out everywhere".

## Verification

- `tests/integration/test_identity.py` (fake provider with real RSA signatures and PKCE): 25 tests. They cover:
  - grant binding, refusal reasons, list removal, CLI-only provisioning, revoked grants not restored by sign-in, migration semantics;
  - users cannot raise their own role, and administrators do not see project data;
  - ambiguous addresses; domain removal and look-alike domains;
  - session fixation; CLI disable/enable/revoke; ownerless projects;
  - sign-out, everywhere, provider logout off/absent/non-https;
  - old/future `iat`, `kid` ambiguity, malformed answers, https-only endpoints;
  - no secrets in auth audit events.
- `tests/integration/test_server_mode.py` (existing, all passing): PKCE, browser binding, forged and misdirected responses (bad signature, wrong audience/issuer/nonce, expired, `alg: none`, HS256 with the public key, metadata issuer mix-up), `return_to` open-redirect cases, sessions, roles and isolation on every route.
- **Live, against Keycloak 26.8.4** (`deploy/test/compose.yaml`, `AXIOM_TEST_SERVICES=1`, the CI `server-services` job). These use real tokens from a real provider; no external tenant or production provider has been used.
  - `test_keycloak.py`: sign-in, roles, sign-out; refusals (wrong password, unverified address, code replay); RP-initiated logout ending Keycloak's session, so the next sign-in needs the password again; the admin grant bound to Keycloak's subject; disable and enable.
  - `pnpm test:e2e:server` (Playwright with Chromium) exercises the same flows in a browser: sign in, share, audit, sign out through Keycloak's confirmation page.

## References

- OpenID Connect Core 1.0 §3.1.2.1 (`state`, `nonce`), §3.1.3.7 (ID token validation); RFC 7636 (PKCE); OpenID Connect RP-Initiated Logout 1.0; RFC 9700 (OAuth 2.0 Security Best Current Practice): PKCE, exact redirect URIs, mix-up defence.
- PyJWT 2.x documentation (`PyJWKSet`, `decode` options).
- Keycloak 26 server administration guide: clients, valid redirect and post-logout redirect URIs.

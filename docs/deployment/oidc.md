# Sign-in with an OpenID Connect provider

This guide is for operators setting up server mode (`AXIOM_AUTH=oidc`) with their organisation's identity provider. The design is in [ADR-013](../adr/ADR-013-server-mode-auth-rbac-audit.md) and [ADR-022](../adr/ADR-022-oidc-hardening.md). Finish [https-reverse-proxy.md](https-reverse-proxy.md) first: sign-in needs the canonical `https://` address.

**What has been tested:** Keycloak 26.8.4 with real tokens, on every CI run (`deploy/test/compose.yaml`) and in browser tests. No other provider has been tested. The generic section lists what any provider must do, and the Microsoft Entra ID notes say where it differs. Test your own provider with the checklist at the end before inviting users.

## How Axiom signs people in

1. "Continue to sign-in" sends the browser to the provider with the authorization code flow:
   - PKCE (S256);
   - a random `state` (single use, ten minutes) tied to that browser by a cookie;
   - a random `nonce`;
   - the scopes in `AXIOM_OIDC_SCOPES` (default `openid email profile`).
2. The provider sends the browser back to `https://<host>/api/axiom/auth/callback`. Axiom exchanges the code, authenticating with the client secret if one is set. It then checks the ID token:
   - **signature:** with a key from the provider's JWKS, asymmetric algorithms only;
   - **claims:** `iss`, `aud`/`azp`, expiry, issue time (no more than 10 minutes old) and the nonce.
3. **The account is the pair (issuer, `sub`).** The e-mail address is stored for display and for the rules below, but it never links two accounts.
4. A new session cookie is issued (`__Host-axiom_session`, Secure, HttpOnly, SameSite=Lax). Any session the browser already had is ended.
5. A new account has no projects until a project owner adds it. Project roles (viewer, editor, owner) decide everything inside a project. Administrators see the account list and the audit log, not project data.

## Generic provider

Register Axiom at the provider as a **web application (confidential client)**:

| Provider setting | Value |
| --- | --- |
| Grant type | Authorization code only (no implicit, no password/direct grant) |
| PKCE | S256 required, if the provider can enforce it |
| Redirect URI | `https://axiom.example.org/api/axiom/auth/callback` (exact; no wildcards) |
| Post-logout redirect URI | `https://axiom.example.org/sign-in?signed_out=1` |
| Client authentication | client secret (HTTP Basic), or a public client with PKCE only (leave `AXIOM_OIDC_CLIENT_SECRET` unset) |
| ID token signing | RS256, PS256 or ES256 (any asymmetric algorithm); never HS256 |
| Claims in the ID token | `sub`, `email`, `email_verified`, and `name` or `preferred_username` |

The provider must publish `https://<issuer>/.well-known/openid-configuration`. Its `issuer` must equal `AXIOM_OIDC_ISSUER` exactly, without a trailing slash, and every endpoint must be https. `end_session_endpoint` is optional; without it, sign-out ends only Axiom's session.

Axiom's settings for the API (`/etc/axiom/api.env`) and the web server (`/etc/axiom/web.env`), both root-owned with mode 0600:

```sh
AXIOM_AUTH=oidc
AXIOM_PUBLIC_URL=https://axiom.example.org
AXIOM_OIDC_ISSUER=https://idp.example.org/realms/example   # exactly the metadata's "issuer"
AXIOM_OIDC_CLIENT_ID=axiom
AXIOM_OIDC_CLIENT_SECRET=<from the provider; API only; never commit>
AXIOM_OIDC_SCOPES=openid email profile
AXIOM_OIDC_ALLOWED_DOMAINS=example.org            # verified addresses in these domains only
AXIOM_ADMIN_EMAILS=it-ops@example.org             # candidate administrators (see below)
AXIOM_ADMIN_PROVISIONING=sign_in                  # or "cli"
AXIOM_OIDC_PROVIDER_LOGOUT=auto                   # "off": sign out of Axiom only
AXIOM_SESSION_IDLE_MINUTES=60
AXIOM_SESSION_MAX_HOURS=12
```

The web server needs `AXIOM_AUTH`, `AXIOM_PUBLIC_URL`, `AXIOM_OIDC_ISSUER` and `AXIOM_TRUSTED_PROXY_HOPS`, but not the client secret.

### Who may sign in

- `AXIOM_OIDC_ALLOWED_DOMAINS` (comma-separated): only addresses the provider marks `email_verified: true` in exactly these domains. `sub.example.org` does not match `example.org`. The rule is checked at every sign-in and on every request, so removing a domain signs its users out.
- **Leave it empty only if the provider itself admits only your organisation**, for example a single-tenant directory with self-registration off. Otherwise anyone the provider authenticates gets an account. Without a project membership that account sees nothing, but it can still create projects unless `AXIOM_PROJECT_CREATORS=admins`.
- Turn off self-registration at the provider, and use its brute-force protection. Axiom never sees passwords.

### Administrators

An account is an administrator only while all of these hold:

1. its e-mail is verified and on `AXIOM_ADMIN_EMAILS`;
2. it holds an active **grant** bound to that account, not just to the address.

How grants are made depends on `AXIOM_ADMIN_PROVISIONING`:

- **`sign_in` (default):** the first account that signs in with a verified listed address gets the grant. Another account that later shows the same address does not. Neither does an address shared by several accounts, or an account whose grant was revoked. These refusals are in the audit log (`admin_grant`, `denied`, with the reason) and the API log.
- **`cli`:** nobody becomes an administrator by signing in. After the person has signed in once, grant it:

  ```sh
  axiom-admin users                     # find the account id; check email_verified
  axiom-admin admin-grant <user id>
  axiom-admin admins                    # grants and whether each is in effect
  axiom-admin admin-revoke <user id>
  ```

Use `cli` when the provider lets users edit their own e-mail address, or when the address list is long-lived and accounts are recreated.

### Accounts, sessions and sign-out

```sh
axiom-admin user-disable <user id>      # cannot sign in; every session ends at once
axiom-admin user-enable <user id>
axiom-admin sessions-revoke <user id>   # sign out everywhere (lost laptop)
axiom-admin project-owner <project id> <user id>   # first owner of a project with no owner
```

- **Disable the account at the provider *and* in Axiom when someone leaves.** Axiom does not receive back-channel logout. A provider-side disable stops new sign-ins, but sessions Axiom has already issued last until their idle (default 60 min) or maximum (default 12 h) limit. Shorten `AXIOM_SESSION_IDLE_MINUTES` if that is too long.
- **Sign out** ends Axiom's session; "Sign out everywhere" ends all of the account's sessions. Then the browser goes to the provider's sign-out page, so the next sign-in asks for credentials again. Axiom keeps no ID token, so the provider may ask the user to confirm.
- **Projects created in local mode** (before you switched to server mode) have no members and are invisible to everyone, administrators included. Give each its first owner with `axiom-admin project-owner`; the owner then adds members in the app. The command refuses projects that already have an owner.

Every command above is recorded in the audit log as an operator action.

## Example: Keycloak

Tested with Keycloak 26.8.4; the test realm is `deploy/test/keycloak/axiom-test-realm.json`.

1. **Realm.** Create a realm (e.g. `example`).
   - Realm settings → Login: **User registration off**; **Verify email on** if users add their own addresses.
   - Realm settings → Security defenses → **Brute force detection on**.
2. **Client.** Clients → Create client.
   - Client type `OpenID Connect`, Client ID `axiom`.
   - **Client authentication on**. Authentication flow: **Standard flow only** (turn off Direct access grants, Implicit flow and Service accounts).
   - Valid redirect URIs: `https://axiom.example.org/api/axiom/auth/callback`.
   - Valid post logout redirect URIs: `https://axiom.example.org/sign-in?signed_out=1`.
   - Web origins: leave empty (the browser never calls Keycloak from Axiom's pages).
   - Advanced → **Proof Key for Code Exchange Code Challenge Method: S256**.
   - Credentials tab: copy the client secret into `AXIOM_OIDC_CLIENT_SECRET`.
3. **Scopes.** The default client scopes `email` and `profile` put `email`, `email_verified`, `name` and `preferred_username` in the ID token. Keep them as default scopes.
4. **Users.** Make sure each person's e-mail is verified (Users → user → Email verified), or let Keycloak verify it. Unverified users can sign in only when `AXIOM_OIDC_ALLOWED_DOMAINS` is empty, and are never administrators.
5. **Axiom:**

   ```sh
   AXIOM_OIDC_ISSUER=https://keycloak.example.org/realms/example
   AXIOM_OIDC_CLIENT_ID=axiom
   AXIOM_OIDC_CLIENT_SECRET=<client secret>
   ```

6. **Check:** `curl -s https://keycloak.example.org/realms/example/.well-known/openid-configuration | jq -r .issuer,.end_session_endpoint` prints the issuer exactly as configured, and a `/protocol/openid-connect/logout` URL.

## Notes for Microsoft Entra ID (not tested)

These points come from Microsoft's public documentation. Axiom has not been run against an Entra tenant, so verify each one in yours.

- **Issuer** for a single-tenant app: `https://login.microsoftonline.com/<tenant id>/v2.0`. Multi-tenant (`common`/`organizations`) endpoints publish a templated issuer, which Axiom's exact issuer check rejects. **Use a single-tenant registration.**
- **Platform.** Register a *Web* platform with the redirect URI above and a client secret. Front-channel logout URL: leave empty (Axiom does not implement it).
- **Verified e-mail.** Entra ID's ID tokens do not carry `email_verified`. Axiom then treats every address as unverified, so `AXIOM_OIDC_ALLOWED_DOMAINS` and `AXIOM_ADMIN_EMAILS` match nobody, which fails closed.
  - Restrict sign-in in Entra instead: "Assignment required" on the enterprise application, with users or groups assigned.
  - Leave `AXIOM_OIDC_ALLOWED_DOMAINS` empty.
  - Accept that `AXIOM_ADMIN_EMAILS` cannot be used with Entra today.
  - Do **not** work around this by mapping some other claim to `email_verified`, unless you can show that the directory controls the address.
- **Sign-out:** Entra publishes `end_session_endpoint`, so Axiom's provider sign-out applies. Add the post-logout redirect URI to the app registration.

## Before inviting users: checklist

Run these against your provider with real accounts:

- [ ] A user in an allowed domain with a verified address signs in and lands on Projects with no projects.
- [ ] A user outside the allowed domains, or with an unverified address, gets "This account is not allowed".
- [ ] The listed administrator signs in and sees Admin pages; a second account with the same address does not (if your provider can produce one).
- [ ] Sign out returns to the sign-in page through the provider. Signing in again asks for credentials.
- [ ] `axiom-admin user-disable` signs the user out at once and blocks sign-in; `user-enable` restores it.
- [ ] `axiom-admin audit-verify` passes, and the audit log shows `account_created`, `sign_in`, `sign_out` and `admin_grant` with no addresses or tokens in `target`.
- [ ] Changing the redirect URI at the provider (e.g. adding a path) makes sign-in fail. The redirect URI must match exactly.

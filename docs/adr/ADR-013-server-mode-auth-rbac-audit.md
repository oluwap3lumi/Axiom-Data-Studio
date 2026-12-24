# ADR-013: Server mode — sign-in, project roles and audit log

- Status: accepted (P8.1, 2026-12-24)

## Context

Build.md P8 asks for OIDC sign-in, project RBAC, a tenancy threat model and audit events, with cross-tenant isolation tested before any public deployment. Until P8, Axiom had one user per machine. Local mode must keep working unchanged and without Docker.

## Decisions

1. **Two modes, chosen by `AXIOM_AUTH`.** `local` (default) is unchanged: one implicit user, no sign-in, loopback only. `oidc` is server mode. The setting is checked at start-up: server mode needs `AXIOM_PUBLIC_URL`, `AXIOM_OIDC_ISSUER` and `AXIOM_OIDC_CLIENT_ID`, and both URLs must use https unless they point at loopback (tests and trials).
2. **Tenancy: one organisation per deployment.** Isolation is between projects and between people, not between organisations sharing one installation. Each organisation runs its own deployment with its own database and storage. This keeps every query free of a tenant column and removes the riskiest class of multi-tenant bug. If sharing one installation between organisations is ever needed, it needs a new ADR and new isolation tests.
3. **OIDC authorization code flow with PKCE (S256), run by the API.** Axiom never sees passwords. The BFF passes `/api/axiom/auth/*` through. ID tokens are verified with PyJWT: provider keys only (JWKS, refetched once for an unknown key id), asymmetric algorithms only (`none` and HMAC are refused), issuer, audience, `azp` when several audiences, expiry, issued-at and a nonce compared in constant time. The discovery document's issuer must equal the configured one.
4. **Sign-in is bound to the browser that started it.** `/auth/login` stores the state (hashed), nonce and PKCE verifier server-side and sets a 10-minute `axiom_login` cookie that holds a separate random value; the callback requires both and uses the state once. A sign-in link made by someone else cannot sign a victim into the attacker's account.
5. **Server-side sessions.** A random 256-bit token in an HttpOnly, SameSite=Lax cookie (`__Host-axiom_session` over https). Only its SHA-256 is stored. Sessions end after 60 idle minutes or 12 hours, on sign-out, or when the user is disabled; each sign-in creates a new token.
6. **Who may sign in.** Optional allowed e-mail domains; an address the provider has not verified never passes the domain rule and never makes anyone an administrator (`AXIOM_ADMIN_EMAILS`). Users are identified by issuer + subject, not by e-mail.
7. **Three project roles.** Viewer: read and download. Editor: also every change and run (every POST). Owner: also members and the project audit log. A project always keeps one owner. Members are added by the verified address of someone who has signed in once. `AXIOM_PROJECT_CREATORS=admins` restricts project creation.
8. **Deny by default, decided in one place.** A dependency on every router (`routes/deps.authorize`) maps the matched route to a rule: public, any signed-in user (catalogue routes and `/projects`), administrators, or a project role. Project routes are resolved from the path: every path id is looked up in its own table (`auth/access.RESOLVERS`) and must belong to the same project. A route without a rule returns 500 `route_not_classified`; a test fails if any route in the OpenAPI schema lacks one. Ids in request bodies are checked by the existing services against the project (workflows, SQL, reports at render time, schedules, copilot tools).
9. **Not found, not forbidden.** People outside a project get the same 404 as for an id that does not exist, so ids and project names cannot be probed. In server mode project names are unique per creator for the same reason. Members with too low a role get 403, since they already know the project exists.
10. **Copilot conversations are private** to the person who started them, even within a project, because they can contain rows that person approved for sending.
11. **Append-only audit log with a hash chain.** Recorded: sign-in (success and failure with a reason), sign-out, every refused request, every allowed POST, every download (non-JSON GET) and every read of an audit log. Never recorded: bodies, data values, cookies or tokens; targets are path ids only. Each event's SHA-256 covers its fields and the previous hash; `axiom-admin audit-verify` finds the first broken link. The chain shows tampering but cannot prevent it: anyone with write access to the database can rewrite it. Events for allowed changes are written right after the change commits, so a crash between the two can lose an event; such failures are logged.
12. **Keycloak only for tests.** `deploy/test/compose.yaml` runs Keycloak 26.8.4 with a test realm. Tests against it run in the Linux CI job `server-services`; the full suite uses an in-process fake provider that signs real RSA tokens and checks PKCE.

## Consequences

- Server mode is **not** yet approved for internet deployment. Still missing: PostgreSQL metadata and object storage (P8.2), worker isolation between projects (P8.3), rate limiting of sign-in, a deployment review (P8.5), and evidence from load and security tests. See `docs/security/multi-user-threat-model.md`.
- Jobs of all projects still share one runner process pool and one data directory; isolation between projects is enforced by the API and by project-scoped artifacts, not by the operating system.
- Users are created on first sign-in and never deleted (audit events refer to them); administrators can disable them in the database. A user-management screen is future work.
- Single sign-out at the provider is not implemented: signing out of Axiom ends the Axiom session only.

## References

- OpenID Connect Core 1.0 (ID token validation, nonce): https://openid.net/specs/openid-connect-core-1_0.html
- RFC 7636 (PKCE), RFC 9700 (OAuth 2.0 Security Best Current Practice)
- PyJWT documentation (PyJWKClient, algorithms): https://pyjwt.readthedocs.io/

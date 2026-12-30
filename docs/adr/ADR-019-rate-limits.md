# ADR-019: Rate limits and sign-in lock-out

- Status: accepted (2026-12-30)
- Partly closes threat model open item 4.

## Context

Server mode (ADR-013) had no rate limiting. A signed-in user, or a stolen session, could start uploads, SQL queries and jobs without limit, and sign-in could be driven in a loop. The deployment review left everything to the reverse proxy.

Axiom never sees passwords: people sign in at the organisation's OpenID Connect provider. Locking an *account* after failed passwords is the provider's job (for example, Keycloak's Brute Force Detection). What Axiom can observe are failed sign-in *responses*: forged, replayed, expired or misdirected callbacks.

Browsers never call the API directly. The Next.js web server (the BFF) calls it with the service token, so the API's TCP peer is always the web server, and the web server itself sits behind the reverse proxy.

## Decision

1. **Per-user budgets.** For signed-in users there is a token bucket per user for reads (GET; default 600 a minute) and one for writes (POST; default 120 a minute). Writes cover changes, uploads, SQL, job starts and copilot turns. The burst equals the per-minute value. Going over returns `429 rate_limited` with `Retry-After`.
   - Classing by method avoids a list of "expensive" routes that would drift as routes are added.
   - The check runs after authorisation, so it knows the user.
2. **Per-address sign-in budget.** `GET /auth/login` and `GET /auth/callback` get a token bucket per client address (default 20 a minute).
3. **Lock-out.** After 10 failed sign-ins (default) from one address within 15 minutes, that address gets `429 locked_out` on the sign-in routes for 15 minutes.
   - Failures are recorded wherever the callback refuses a response.
   - A user cancelling at the provider (`access_denied`) is not a failure.
   - A lock-out increments `axiom_signin_lockouts_total` and is logged with a hashed address only.
4. **Client address.** The web server derives it from `X-Forwarded-For`, using `AXIOM_TRUSTED_PROXY_HOPS`, the number of proxies in front of it that append to that header. It takes the entry added by the outermost trusted proxy; entries further left can be written by the client and are ignored. It sends the address as `X-Axiom-Client-IP`.
   - The header is not on the web server's list of forwarded browser headers, so a browser cannot set it.
   - The API accepts it only on requests that carry the service token.
   - IPv6 addresses are limited per /64.
   - Requests without a usable address share the key `unattributed`: the sign-in budget applies to it, but the lock-out never does, so one attacker cannot lock everyone out.
5. **Storage.** Buckets are kept in memory in each API process, with at most 50,000 keys per table and the least recently used dropped first. No database writes per request and no new service or dependency.
6. **Modes.** `AXIOM_RATE_LIMIT=auto` (the default) turns limits on in server mode and off in local mode, which has one user. `on` and `off` force the choice.

## Consequences

- One user cannot monopolise the API, the job queue or the uploads. Sign-in abuse from one address is slowed and then refused.
- **The limits are per process.** With N API processes the effective limit is N times higher. A shared store (PostgreSQL or Redis) would make the limits exact but costs a write per request or another service. The reverse proxy's per-address limits stay the first line and also cover unauthenticated floods.
- Behind NAT, many people share one address and so one sign-in budget. The defaults allow 20 sign-ins a minute per address, and lock-out needs 10 *failed* responses.
- Without `AXIOM_TRUSTED_PROXY_HOPS`, every client shares one sign-in budget. The deployment checklist requires setting it.

## Verification

- `tests/unit/test_ratelimit.py` covers bucket arithmetic with a fake clock, refill, the memory bound, the lock-out window and its expiry, the unattributed key never being locked out, address normalisation (IPv4-mapped addresses and IPv6 /64), and address redaction.
- `tests/integration/test_rate_limits.py` runs in server mode with sign-in through the fake provider. It covers per-user read and write budgets with `Retry-After`, users being independent, the per-address sign-in budget, lock-out after forged callbacks while other people still sign in, cancelling not counting, local mode unaffected, and invalid settings refused.
- `apps/web/tests/policy.test.ts` covers address selection from `X-Forwarded-For` (spoofed left entries ignored, too few entries, invalid values, oversized headers), the header never being forwarded from the browser, and validation of `AXIOM_TRUSTED_PROXY_HOPS`.

## Alternatives considered

- **A dependency such as slowapi or limits.** More than this needs, and the per-user key needs the principal after authorisation anyway.
- **Database-backed counters.** Exact across processes, but a write per request on the metadata database.
- **Locking user accounts in Axiom.** Not possible correctly: Axiom does not see password attempts.

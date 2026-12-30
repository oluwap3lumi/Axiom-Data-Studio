# ADR-021: HTTPS and the reverse proxy

- Status: accepted (2026-12-30)
- Narrows threat model open item 8 (HSTS and TLS settings). Guide: [deployment/https-reverse-proxy.md](../deployment/https-reverse-proxy.md).

## Context

In server mode Axiom is reached through a TLS reverse proxy. The web/BFF server (Next.js, `127.0.0.1:3000`) and the API (`127.0.0.1:8000`) listen on loopback, and runners listen on no port. Before this decision:

- the API checked that `AXIOM_PUBLIC_URL` was `https://`, but accepted any `http://localhost` address without being asked, and accepted a path, query or credentials in it;
- the web server parsed `AXIOM_PUBLIC_URL` without checking its scheme at all;
- nothing in Axiom checked that a request had arrived over TLS. A proxy that also served plain HTTP, or a web port reachable without the proxy, served Axiom over HTTP;
- HSTS, TLS versions, forwarding headers and the hiding of `/metrics` were advice in the deployment review, with no configuration or test;
- the BFF would proxy `/api/axiom/metrics` to the API. It sends the service token, not the metrics token, so it got a 404, but only as long as the two tokens differed. Nothing enforced that;
- uvicorn trusts `X-Forwarded-*` from loopback by default. Axiom did not use the values, but nothing prevented it.

## Decision

1. **One rule for public URLs, in both servers** (`settings._check_https_url`, `policy.httpsUrl`).
   - In server mode, `AXIOM_PUBLIC_URL` must be an absolute `https://` origin: a host, no credentials, path, query or fragment, and a valid port. `AXIOM_OIDC_ISSUER` must be an absolute `https://` URL.
   - `http://` is accepted only for a loopback host (`127.0.0.1`, `localhost`, `::1`), and only with `AXIOM_ALLOW_LOOPBACK_HTTP=1`. This switch exists for tests on one computer. It never makes a non-loopback http address acceptable.
   - Either server refuses to start (API) or to answer (web) with a bad value. It never falls back to http.
   - The OIDC redirect URI and the cookie flags are derived from this one value, so sign-in and callbacks always use the canonical https origin. With https: `__Host-axiom_session`, `Secure`, `HttpOnly`, `SameSite=Lax`, `Path=/`. The sign-in cookie is `Secure`, `HttpOnly` and `SameSite=Lax`, which the cross-site return from the identity provider needs.
2. **The web server checks transport on every request** (`src/proxy.ts`, Next.js 16's proxy hook, which runs on Node.js).
   - An https public URL needs `AXIOM_TRUSTED_PROXY_HOPS ≥ 1`, because Next.js does not terminate TLS, so there must be a proxy and it must be trusted.
   - A request passes only if the trusted proxy's `X-Forwarded-Proto` is exactly `https` and `Host` is the public host. A list such as `https, http` counts as not https.
   - Otherwise, GET and HEAD get a `308` redirect to the canonical address, built from `AXIOM_PUBLIC_URL` and the path only, never from request headers. Other methods get `403 https_required` or `403 forbidden_host`; a body is never redirected.
   - Passing https responses carry `Strict-Transport-Security` from `AXIOM_HSTS_MAX_AGE` (default 31536000; 0 = not sent), `AXIOM_HSTS_INCLUDE_SUBDOMAINS` and `AXIOM_HSTS_PRELOAD`. Preload is refused unless subdomains are included and max-age is at least a year.
   - Local mode, and the loopback test switch, are unchanged.

   This is defence in depth behind the proxy. It turns a proxy that also serves http, or a web port opened by mistake, into redirects and refusals instead of a working http site.
3. **A shipped nginx configuration** (`deploy/nginx/`), tested by running it.
   - Port 80 serves only ACME challenges and a fixed `308` to `https://<host>`.
   - Port 443 uses TLS 1.2 and 1.3 with forward-secret AEAD suites (Mozilla "intermediate"), and no session tickets.
   - Unknown SNI names are refused at the handshake (`ssl_reject_handshake`). A mismatched `Host` gets `444`.
   - HSTS, `nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy: no-referrer` are sent once each, also on nginx's own errors. The upstream copies are hidden, and the page CSP comes from the web server.
   - Forwarding headers are **replaced**: `X-Forwarded-For $remote_addr`, `X-Forwarded-Proto https`, `Host $server_name`, with `X-Forwarded-Host`, `Forwarded`, `X-Real-IP` and `X-Axiom-Client-Ip` cleared.
   - `/api/v1/` and `/api/axiom/metrics` (any case, `%`-encoded or with doubled slashes) return 404 at nginx.
   - Limits: body size, header and body timeouts, upstream timeouts, `limit_req`/`limit_conn` (stricter on sign-in). Streaming without buffering on `/api/axiom/`.
   - An optional metrics server block for a private monitoring network, disabled by default.
4. **Metrics never pass through the browser path.** The BFF refuses `metrics` as an API path. The API refuses to start if `AXIOM_METRICS_TOKEN` equals the service token, because that would let any signed-in browser read metrics through the BFF.
5. **The API ignores forwarding headers:** `uvicorn.run(proxy_headers=False, forwarded_allow_ips="")`. The client address still reaches the API only through the BFF's own header with the service token (ADR-019).
6. **Ports.** The API already refuses non-loopback binds. The guide adds `HOSTNAME=127.0.0.1` for the web server, systemd `IPAddressDeny=any` / `IPAddressAllow=localhost` for the web and API units, and a host firewall that opens only 80 and 443.

## Consequences

- **Breaking change for test setups.** Server mode over `http://127.0.0.1` now needs `AXIOM_ALLOW_LOOPBACK_HTTP=1`. The test suites, Playwright server-mode configuration and load test set it.
- **Breaking change for server deployments.** An https deployment needs `AXIOM_TRUSTED_PROXY_HOPS ≥ 1` on the web server; without it the web server answers every request with an error. ADR-019 already recommended 1.
- The web server's own health probe through `http://127.0.0.1:3000` is now redirected in server mode. Probe the API's `/api/v1/ready` on loopback, or the public https address.
- The proxy hook runs for every request, including static assets. It does a few string comparisons and no I/O.

## Not done here (operator or later work)

- Certificates and DNS. Nothing here issues, renews or monitors certificates; the guide covers ACME HTTP-01 with certbot as one option.
- OCSP stapling is left out, because public CAs are ending OCSP (Let's Encrypt did in 2025). Enable it only if your CA still runs OCSP.
- No mutual TLS between proxy and web server. They are on the same host over loopback. A proxy on another host needs a private network or TLS to the upstream, which this configuration does not provide.
- Proxies other than nginx (Caddy, HAProxy, cloud load balancers) are not tested. The guide lists what any proxy must do.
- HSTS preload submission is the domain owner's decision.

## Verification

- `tests/integration/test_server_mode.py`: URL rules (11 cases), the loopback switch, `from_env`, the metrics-token clash, uvicorn options.
- `apps/web/tests/policy.test.ts`: URL rules, the transport decision (redirect, deny, spoofed host, `//` and `/\` paths), forwarded-scheme parsing, HSTS rules, the metrics block. `apps/web/tests/proxy-hook.test.ts`: the hook with real `NextRequest` objects. `apps/web/tests/security-headers.test.ts`: the production CSP and fixed headers.
- `tests/integration/test_nginx_proxy.py` (Docker, `nginx:1.28-alpine`, in the `server-services` CI job) runs the shipped configuration unchanged with a test certificate and an echoing upstream. It covers:
  - redirects for GET, HEAD and POST, and with a spoofed Host;
  - TLS 1.3 by default, TLS 1.2 with ECDHE AEAD, TLS 1.0/1.1 refused;
  - unknown SNI refused;
  - each security header exactly once;
  - spoofed `X-Forwarded-*`, `Forwarded` and `X-Axiom-Client-Ip` replaced;
  - seven API and metrics paths never reaching the upstream;
  - `413` before the upstream.
- Built web server, checked by hand with curl in server mode: plain http gets `308`, a spoofed host is redirected to the canonical host, http POST gets `403 https_required`, HSTS is sent only on https requests, and `/api/axiom/metrics` is refused.

## References

- nginx documentation: `ngx_http_ssl_module` (`ssl_protocols`, `ssl_reject_handshake`), `ngx_http_proxy_module` (`proxy_set_header`, `proxy_hide_header`, `proxy_buffering`, `proxy_request_buffering`), `ngx_http_headers_module` (`add_header ... always` and its inheritance), `ngx_http_limit_req_module`.
- Mozilla Server Side TLS guidelines, "intermediate" configuration.
- RFC 6797 (HSTS); https://hstspreload.org for preload requirements.
- Next.js 16 documentation: "Proxy" (formerly Middleware), which runs on the Node.js runtime by default.

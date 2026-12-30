# HTTPS and reverse proxy for a server deployment (nginx)

How to put Axiom behind HTTPS with the nginx configuration in [`deploy/nginx/`](../../deploy/nginx/). It is for operators running Axiom in server mode (`AXIOM_AUTH=oidc`) on Linux. The design is in [ADR-021](../adr/ADR-021-https-reverse-proxy.md). [server-review.md](server-review.md) covers the rest of a deployment.

This guide assumes nothing exists yet: no DNS record, no certificate. The steps below create them; until they are done, Axiom is not reachable, which is the intended safe state.

## What you end up with

```
internet ──80──►  nginx: ACME challenges + 308 to https://axiom.example.org (nothing proxied)
internet ──443──► nginx: TLS 1.2/1.3, HSTS, headers, limits
                    └──► web/BFF 127.0.0.1:3000 (loopback; checks X-Forwarded-Proto=https and Host)
                           └──► API 127.0.0.1:8000 (loopback; never proxied directly)
monitoring ─────► API /api/v1/metrics on each host, over loopback or a private network only
```

Runners open no ports. Only 80 and 443 are reachable from outside.

## 1. DNS and certificate

1. Choose the public host name, e.g. `axiom.example.org`. This is the host of `AXIOM_PUBLIC_URL`.
2. Create `A`/`AAAA` records pointing at the proxy host. Check with `dig +short axiom.example.org` from outside your network.
3. Get a certificate for exactly that name. One option is ACME HTTP-01 with certbot, using the webroot that the port-80 block serves:

   ```sh
   sudo mkdir -p /var/www/acme
   # Port 80 must be open and the axiom.conf below installed (its port-80 block serves the challenge).
   sudo certbot certonly --webroot -w /var/www/acme -d axiom.example.org
   sudo mkdir -p /etc/nginx/tls/axiom.example.org
   sudo ln -s /etc/letsencrypt/live/axiom.example.org/fullchain.pem /etc/nginx/tls/axiom.example.org/fullchain.pem
   sudo ln -s /etc/letsencrypt/live/axiom.example.org/privkey.pem  /etc/nginx/tls/axiom.example.org/privkey.pem
   ```

   nginx will not start without the certificate files. To start the port-80 block first, issue the certificate with `certbot --standalone` before installing nginx, or temporarily comment out the two 443 server blocks.
   An organisation CA works the same way: put the full chain and the key at those two paths, with the key readable by root only.
4. Renew automatically (certbot installs a timer) and reload nginx after renewal (`--deploy-hook "systemctl reload nginx"`). Alert on expiry: Axiom does not watch certificates.

## 2. Install the nginx configuration

Needs nginx 1.25.1 or later (`http2 on`, `ssl_reject_handshake`). CI tests it with `nginx:1.28-alpine`.

```sh
sudo cp deploy/nginx/axiom.conf /etc/nginx/conf.d/axiom.conf
sudo mkdir -p /etc/nginx/snippets
sudo cp deploy/nginx/snippets/axiom-*.conf /etc/nginx/snippets/
sudo sed -i 's/axiom\.example\.org/YOUR.HOST.NAME/g' /etc/nginx/conf.d/axiom.conf
sudo rm -f /etc/nginx/sites-enabled/default /etc/nginx/conf.d/default.conf  # no second default server
sudo nginx -t && sudo systemctl reload nginx
```

Review before going live:

| Setting | Where | Default | Change when |
| --- | --- | --- | --- |
| `client_max_body_size` | `axiom.conf` | `101m` | Keep slightly above `AXIOM_MAX_UPLOAD_BYTES` (100 MiB), so Axiom reports its own limit and nginx's `413` is only the backstop. |
| `proxy_read_timeout` / `proxy_send_timeout` | per location | 30 s sign-in, 300 s `/api/axiom/`, 60 s pages | Large uploads or exports over slow links. Jobs run in the background and do not need long timeouts. |
| `limit_req` zones | top of `axiom.conf` | 20 req/s per address (burst 60–120); sign-in 30/min (burst 10) | Many users behind one NAT address. Axiom's per-user limits (ADR-019) still apply. |
| `limit_conn` | server block | 64 per address | As above. |
| HSTS | `snippets/axiom-headers.conf` | `max-age=31536000` | See step 5. |

## 3. Configure Axiom for the proxy

The web server (`/etc/axiom/web.env`, root-owned, mode `0600`):

```sh
AXIOM_AUTH=oidc
AXIOM_PUBLIC_URL=https://axiom.example.org     # origin only: no path, no trailing parts
AXIOM_OIDC_ISSUER=https://idp.example.org/realms/example
AXIOM_TRUSTED_PROXY_HOPS=1                      # nginx above is the one trusted proxy
AXIOM_SERVICE_TOKEN=<same as the API's>
AXIOM_API_URL=http://127.0.0.1:8000
# AXIOM_HSTS_MAX_AGE=31536000                   # keep equal to nginx's value
```

The API (`/etc/axiom/api.env`) gets the same `AXIOM_AUTH`, `AXIOM_PUBLIC_URL` and `AXIOM_OIDC_*` values. Register `https://axiom.example.org/api/axiom/auth/callback` as the only redirect URI at the identity provider.

What Axiom does with these settings:

- **Both servers refuse an unsafe address.** That covers `http://` (other than loopback with the test-only `AXIOM_ALLOW_LOOPBACK_HTTP=1`), a path, query, fragment, credentials or an invalid port. The API exits at start; the web server answers every request with an error. Neither falls back to http. **Never set `AXIOM_ALLOW_LOOPBACK_HTTP` on a server.**
- **An https address needs `AXIOM_TRUSTED_PROXY_HOPS` of at least 1.** Next.js does not terminate TLS, so only the trusted proxy can say a request arrived over https.
- **The web server checks every request**, as a second line behind nginx:
  - `X-Forwarded-Proto` must be exactly `https` and `Host` must be the public host.
  - Otherwise GET and HEAD get a `308` to the canonical address, and other methods get `403 https_required`.
  - https responses carry HSTS.
- **Cookies and callbacks follow the public URL.** The session cookie is `__Host-axiom_session` with `Secure; HttpOnly; SameSite=Lax; Path=/`. The sign-in redirect URI is `https://<host>/api/axiom/auth/callback`.

## 4. Keep internal ports internal

- **API:** binds to loopback only, and refuses anything else (`AXIOM_API_HOST`).
- **Web server:** bind it to loopback with `HOSTNAME=127.0.0.1`. The standalone `server.js` otherwise listens on all interfaces. With `next start`, use `--hostname 127.0.0.1`.
- **Enforce it in systemd as well**, so a wrong bind address is still unreachable:

  ```ini
  # /etc/systemd/system/axiom-web.service
  [Service]
  User=axiom-web
  EnvironmentFile=/etc/axiom/web.env
  Environment=NODE_ENV=production HOSTNAME=127.0.0.1 PORT=3000
  ExecStart=/usr/bin/node /opt/axiom/web/server.js
  IPAddressDeny=any
  IPAddressAllow=localhost
  NoNewPrivileges=yes
  ProtectSystem=strict
  ProtectHome=yes
  PrivateTmp=yes
  Restart=on-failure
  ```

  Add `IPAddressDeny=any` and `IPAddressAllow=localhost` to the API unit too, but only if the API reaches PostgreSQL, object storage, connector sources and the identity provider on this host. Otherwise add those addresses to `IPAddressAllow=`.
- **Host firewall:** allow inbound 80 and 443 (and SSH from your admin network), and deny everything else. For example with ufw:

  ```sh
  sudo ufw default deny incoming
  sudo ufw allow 80/tcp && sudo ufw allow 443/tcp
  sudo ufw allow from 10.0.0.0/24 to any port 22 proto tcp   # your admin network
  sudo ufw enable
  ```

- **Check from another machine:** `nc -vz <public-ip> 3000` and `nc -vz <public-ip> 8000` must fail.

## 5. HSTS: start short, then lengthen

HSTS makes browsers refuse plain http for the host until max-age expires. Undoing it is slow, so:

1. Start with `max-age=300` in `snippets/axiom-headers.conf` and `AXIOM_HSTS_MAX_AGE=300`, and check that everything works over https.
2. Raise both to `31536000` (one year).
3. Add `includeSubDomains` (nginx, plus `AXIOM_HSTS_INCLUDE_SUBDOMAINS=1`) only if **every** subdomain of this host name is served over https.
4. Add `preload` (`AXIOM_HSTS_PRELOAD=1`) only for a registrable domain you control entirely, after reading https://hstspreload.org. Browsers take months to drop a preloaded domain. Axiom refuses preload without `includeSubDomains` and a one-year max-age.

## 6. Metrics

- `/api/axiom/metrics` and everything under `/api/v1/` return 404 at nginx. The BFF also refuses the metrics path.
- The API refuses to start if `AXIOM_METRICS_TOKEN` equals the service token.
- Scrape each API host from inside, with the bearer token:
  - **On the host** (a Prometheus agent or node exporter textfile): `curl -H "Authorization: Bearer $AXIOM_METRICS_TOKEN" http://127.0.0.1:8000/api/v1/metrics`.
  - **From a Prometheus server on a private network:** enable the commented-out metrics block at the end of `axiom.conf`. It listens on the private address only, `allow`s only the scraper, uses its own certificate and keeps the token requirement. Never open its port in the firewall to the internet.

## 7. Check it (after DNS and certificate exist)

Replace the host name and run from outside your network:

```sh
H=axiom.example.org
curl -sI http://$H/projects | grep -i -E '^HTTP|^location'          # 308 -> https://$H/projects
curl -sI https://$H/ | grep -i -E '^strict-transport|^x-frame|^x-content|^content-security|^referrer'
curl -s -o /dev/null -w '%{http_code}\n' https://$H/api/axiom/metrics   # 404
curl -s -o /dev/null -w '%{http_code}\n' https://$H/api/v1/ready         # 404
openssl s_client -connect $H:443 -servername $H -tls1_1 </dev/null      # handshake fails
openssl s_client -connect $H:443 -servername $H </dev/null 2>/dev/null | grep -E 'Protocol|Cipher'  # TLSv1.3
curl -s -o /dev/null -w '%{http_code}\n' https://$H/ -H 'X-Forwarded-Proto: http'   # still works: replaced by nginx
```

An external scanner (for example SSL Labs) should report no protocol below TLS 1.2. A certificate for another name, or a direct IP connection, should get no TLS handshake.

## Other proxies

Only the nginx configuration is shipped and tested. Any other proxy or load balancer must:

1. Terminate TLS 1.2+ for the public name, and redirect port 80 to a fixed https address.
2. **Replace** `X-Forwarded-Proto` with `https` and `X-Forwarded-For` with the client address it saw, rather than appending to what the client sent. Clear `X-Forwarded-Host`, `Forwarded` and `X-Axiom-Client-Ip`, and set `Host` to the public host.
3. Send HSTS and the security headers (or pass the web server's), and block `/api/v1/` and `/api/axiom/metrics`.
4. Limit body size, timeouts and request rates.

With two proxies (a cloud load balancer in front of nginx), only the outermost may replace the headers. nginx must then append (`$proxy_add_x_forwarded_for`, pass `X-Forwarded-Proto` through), and `AXIOM_TRUSTED_PROXY_HOPS=2`. Make sure nginx accepts connections only from the load balancer, or clients can bypass it with forged headers.

## Rollback

- **nginx:** restore the previous `/etc/nginx/conf.d` file and run `nginx -t && systemctl reload nginx`.
- **Web server:** `AXIOM_HSTS_MAX_AGE=0` stops Axiom's own HSTS header. Browsers that already saw a long max-age keep using https until it expires, which is why step 5 starts short.
- **Axiom's https checks cannot be switched off for a public address.** To go back to the previous behaviour, deploy the previous release. No database migration is involved.

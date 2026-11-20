# 05 · Service integration contract

Everything a service must do to join MM OS. Deliberately small — five things — because a
contract nobody can implement in an afternoon gets bypassed.

## The contract

| # | Requirement | Why |
|---|---|---|
| 1 | Mount the MM OS client middleware | verifies tokens, holds the deny-list, exposes `/_mmos/accept` |
| 2 | Serve `GET /_mmos/health` | registry health dot, and it proves the service key works |
| 3 | Send a heartbeat every 5 minutes | liveness, LLM visibility, kill-switch pickup |
| 4 | Include `embed.js` in the page shell | the Back-to-MM-OS bar and app switcher |
| 5 | Put every write endpoint under one guarded prefix | the dual-mode safety rule below |

**Access.** What a person may do inside a service follows the access contract
`mmos-access/1` — [17-access-contract.md](17-access-contract.md): the service declares its
permissions at `GET /_mmos/manifest`, MM OS decides which role holds which and who holds each
role, and the service enforces the token's permissions on the server and in its screens.
Admin → Services shows whether a service does (D-2026-09-30-1).

## Python service (the ATT / Item Code Studio pattern)

```python
from fastapi import FastAPI, Depends
from mmos_client import MMOS, require_role, CurrentUser

app = FastAPI()

mmos = MMOS(
    slug="itemcode",
    os_url="https://os.m-mines.com",
    service_key=os.environ["MMOS_SERVICE_KEY"],
    public_paths=["/", "/lookup", "/api/public"],   # anonymous surface, explicit
)
mmos.install(app)      # adds /_mmos/accept, /_mmos/health, deny-list poller, heartbeat loop

@app.get("/api/public/lookup")                      # no auth: the public code checker
def lookup(q: str): ...

@app.get("/api/admin/items")
def list_items(user: CurrentUser = Depends(mmos.user)): ...

@app.post("/api/admin/items")
def create_item(payload: ItemIn, user: CurrentUser = Depends(require_role("admin"))):
    ...   # user.employee_code, user.department, user.band available for the audit row
```

`require_role("admin")` returns `403` with `{"error":"role_required","need":"admin","have":["viewer"]}`.
The service does not know or care how that role was decided.

### Reporting LLM usage

```python
from mmos_client import llm_guard, report_usage

@app.post("/api/admin/match")
def match(rows: list[str], user: CurrentUser = Depends(require_role("admin"))):
    llm_guard()                       # raises 503 llm_disabled if MM OS turned it off
    result = matcher.run(rows)
    report_usage(requests=1, input_tokens=result.in_tok, output_tokens=result.out_tok)
    return result
```

`llm_guard()` reads a cached flag refreshed by the heartbeat — no network call in the
request path. `report_usage` accumulates in memory and ships with the next heartbeat, so
losing MM OS costs you counters, never requests.

For the full per-feature contract — how a service fetches its allowed AI policy
(providers/models + kill switch + a `config_version` to poll) and reports per-feature usage,
and the hard boundary that **provider API keys stay in the service and MM OS holds none** —
see **[docs/15 · LLM control plane](15-llm-control-plane.md)**.

## Frontend

```html
<script src="https://os.m-mines.com/embed.js" defer></script>
```

That is the whole integration. The bar reads the service session, renders in a shadow root,
and needs no configuration — it learns the current service from the hostname.

## Keeping the pass alive

A tile hands the service a **15-minute pass** (the JWT in the service's own cookie). Before
November 2026 nothing renewed it, so anyone who spent more than 15 minutes on a form lost
their access on submit. Add one tag to the service's page:

```html
<script src="https://m-mines.in/keepalive.js" defer></script>
```

What people get: **the app stays signed in while they are working in it, and times out after
15 minutes without activity** (typing, clicking, scrolling, touching, moving the mouse).
In practice the pass runs out 15 to about 18 minutes after the last activity. After that,
reopening the tile or reloading the page starts a new pass, as long as the MM OS sign-in
(12 hours) is still alive. Without the tag, a service keeps today's fixed 15 minutes.

How it works (`packages/embed/keepalive.js`):

1. Every 30 s, if there was activity since the pass was issued and the pass is at least
   3 minutes old, the page calls `POST https://m-mines.in/api/token/renew` with the MM OS
   session cookie, then hands the new pass to `POST /_mmos/session` — the same endpoint the
   tile's `/_mmos/accept` page uses.
2. MM OS mints a pass **only for the registered service whose exact origin is asking**
   (https, matching the service's `base_url`; external services never qualify). It runs
   the tile's own checks — live MM OS session, active person, unexpired grant, no pending
   PIN change — and audits it as `token.renew`. Admin → kill revokes renewed passes too.
3. Each renewal is an ordinary 15-minute token, so `mmos-client` verification, the 900 s
   lifetime cap and the 60 s revocation SLA are all unchanged.
4. The script stops at once if MM OS refuses (signed out, access removed) or the service
   has no working `/_mmos/session`; network errors back off and retry.

**Requirements for a service:** a `/_mmos/session` endpoint (every `mmos.install(app)`
service has one), a registered `base_url` whose origin is the page's real origin, and, if
the service sends a Content-Security-Policy, `https://m-mines.in` in `script-src` and
`connect-src`.

**Rollout:** deploy MM OS first (it serves `/keepalive.js` and the renew endpoint), then add
the tag to each service and redeploy it. Order is safe either way: before MM OS has the
file the tag just fails to load and the service behaves as today. To check a service after
deploy, open it from its tile, wait 4 minutes while clicking around, and look for a
`POST /api/token/renew` returning 200 in the browser's network tab; `window.MMOSKeepAlive`
in the console shows the script's state (`stopped` stays `null` while it is working).

## Dual-mode services: the structural rule

Item Code Studio is one app with a public lookup and an admin console. That is the chosen
design, and it has exactly one failure mode: a routing mistake exposes item-code creation to
anyone. Discipline does not prevent that; structure does.

**Three rules, non-negotiable:**

1. **One prefix for writes.** Every mutating endpoint lives under `/api/admin/*`. A single
   middleware guards the prefix. There is no mutating endpoint anywhere else, so a new route
   cannot accidentally be born unprotected — it is either under the guard or it cannot write.
2. **The anonymous surface is an allowlist, never a denylist.** `public_paths` enumerates
   what is open. Anything not listed requires a token. A forgotten route fails closed.
3. **The public surface reads through a read-only Postgres role.** Even a total logic
   failure on the public path cannot write, because the database connection it holds has no
   `INSERT`, `UPDATE` or `DELETE` grant.

```sql
CREATE ROLE itemcode_public LOGIN PASSWORD '…';
GRANT CONNECT ON DATABASE itemcode TO itemcode_public;
GRANT USAGE ON SCHEMA public TO itemcode_public;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO itemcode_public;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO itemcode_public;
```

Rule 3 is the one that actually saves you, because it holds even when rules 1 and 2 are
broken by a future edit.

## Registering a new service

```bash
# 1. create it in MM OS admin (or via API) and take the key — shown once
curl -X POST https://os.m-mines.com/api/admin/services \
  -H 'Content-Type: application/json' -b mmos_session=… \
  -d '{"slug":"analytics","name":"Analytics Hub","base_url":"https://analytics.m-mines.com",
       "category":"commercial","icon":"bar-chart","launch_mode":"handoff"}'

# 2. define its roles
curl -X POST https://os.m-mines.com/api/admin/services/analytics/roles \
  -d '{"key":"viewer","name":"Viewer","is_default":true}'

# 3. put MMOS_SERVICE_KEY in the Coolify env for that container, deploy
# 4. grant people access — the tile appears on their homepage, no redeploy
```

Step 4 is the payoff: access changes are data, not deployments.

## Non-Python and third-party services

| Service | Integration |
|---|---|
| **ERPNext** (Frappe Cloud) | Google social login pointed at the same Workspace, so it is the same identity. MM OS holds only the tile and the grant. Back-link added via **Navbar Settings → custom navbar items**. Token handoff is not used — Frappe owns its own session. |
| **Twenty CRM** (self-hosted) | Google auth, plus the `embed.js` tag in its build. |
| **Node / other runtimes** | Verify the JWT with any standard JWKS library (`jose`), poll `/api/revocations`, POST the heartbeat. The contract is HTTP, not Python — `mmos-client-py` is a convenience, not the interface. |

## Checklist before a service is called integrated

- [ ] verifies `aud` — confirm a token minted for another slug is rejected
- [ ] rejects an expired token (set skew to 0 and test)
- [ ] rejects a revoked subject within 60s (remove a grant and watch)
- [ ] `/_mmos/health` returns 200 and the registry dot goes green
- [ ] heartbeat visible in `/api/admin/llm` (or shows `unreported` on purpose)
- [ ] OS bar renders and Back-to-MM-OS works
- [ ] `keepalive.js` tag present; after 4 minutes of clicking around, `POST /api/token/renew` returns 200
- [ ] no mutating endpoint outside `/api/admin/*`
- [ ] public path list is complete and minimal, public DB role is read-only
- [ ] `/_mmos/manifest` is served and Admin → Services shows "Follows MM OS"

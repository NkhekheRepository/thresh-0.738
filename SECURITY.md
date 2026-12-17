# Security policy

This repository contains a live-trading stack (Bybit V5 mainnet executor) and
must never contain exchange credentials.

## Secrets handling

- **Never committed:** `bybit_alpha4.env`, `live.env`, any API key/secret, any
  `*.env` other than `.template` files. `.gitignore` enforces this.
- The bundle's `bootstrap.ps1` creates `bybit_alpha4.env` from
  `deploy/live_bybit/bybit_alpha4.env.template`; fill it in locally.
- Bybit API key requirements: **Read + Trade (linear) only**, no Spot, no
  Withdraw, no Transfer, IP allow-listed, 2FA on the account.
- The Alpha Command Center (`deploy/live_bybit/web_dashboard/`) makes **no
  signed exchange calls**; it reads local state files only.
- The browser dashboard binds `:8501` on `0.0.0.0` by default (accessible on
  your LAN). Restrict with `--server.address 127.0.0.1` if that is not wanted.

## Reporting

If you believe a credential has been exposed, rotate it in the Bybit account
centre first, then open an issue describing the affected path without including
the secret itself.

## Scope

This is a personal research and live-execution repository. It is not a
multi-tenant service and has no bug-bounty program. Do not point the bundled
launchers at an account holding funds you cannot afford to lose; the mirror has
no per-ticket cap while `ALPHA4_BYBIT_MAX_TICKET_MARGIN=0`.

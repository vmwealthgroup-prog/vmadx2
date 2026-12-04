# Hardening changes (branch `institutional-hardening`)

One commit per step so you can cherry-pick or revert. Nothing here changes strategy behaviour
except **Step 4** (ADX filter fix) - review that one on its own.

| Step | Commit | What it fixes |
|---|---|---|
| 1 | durable state, restart recovery, reconciliation | restart reset the daily loss/trade caps and forgot open positions; `positions()`/`orders()` were called but never defined |
| 2 | exit safety | partial exit fill -> next Square off re-sold the full quantity (short); kill switch stuck behind network fetches; STOP abandoned an open position; missing live fill price silently skipped the loss cap |
| 3 | intrabar stop, loss kill, stale guards | stop only checked once per candle; daily loss ignored the open trade; stale data / restart could trigger an old signal; gap-aware exit existed but was never used |
| 4 | ADX rising fix (**behaviour change**) | the "rising" test skipped the signal candle: entries fired while ADX was falling (6 of 6 in a synthetic sweep) |
| 5 | realistic backtest | entry at signal close, no costs, no windows, no out-of-sample split |
| 6 | sizing + expiry | fixed lots only; expiry-day 0DTE allowed; unparseable expiry silently picked an arbitrary row |
| 7 | dashboard + secrets | any local page/process could POST `/api/live` or `/api/squareoff`; secrets could reach logs |

## How the bot behaves now (operator view)

* **Restart is always safe.** State is saved to `logs/state.json` (atomic). After a restart the bot is
  **stopped and disarmed**, today's trade count / P&L / halts are restored, and an open position is
  restored. Log in, check the reconcile line, then press Start (stops and 15:15 square-off apply again).
* **Reconcile** compares the bot's position with Kotak's position book (read-only, never places orders).
  Mismatch or unreadable -> new entries paused + red banner. Arming LIVE and every live entry require OK.
* **Halt banner.** If the bot cannot be sure of broker state it stops sending orders and shows a banner.
  Check Kotak, then press *"I verified in Kotak - resume"* (or *"Position already closed - clear local
  record"*). Neither button sends an order.
* **Stop = stop new entries.** An open position stays protected until it exits or you Square off.
* **Exits never sell what the broker no longer holds** (once the position has matched the broker's book).

## New settings (dashboard -> Settings)

| Setting | Default | Meaning |
|---|---|---|
| `intrabar_stop` / `stop_confirm_ticks` | on / 2 | stop also checked on the live price; needs 2 distinct fresh ticks beyond the stop |
| `max_signal_age_sec` | 90 | ignore a signal whose candle closed longer ago (restart / lagging data) |
| `min_days_to_expiry` | 1 | nearest expiry at least this far away (1 = skip expiry-day 0DTE) |
| `risk_per_trade_rs` | 0 (off) | size lots so a stop-out costs about this much; skips the trade if 1 lot is too big |
| `max_lots` | 5 | hard cap |
| `max_premium_outlay_rs` | 0 (off) | cap premium x lot size x lots |
| `reconcile_every_sec` | 60 | LIVE: periodic broker reconcile |

Defaults keep the old sizing (1 fixed lot). Daily loss now includes the open position.

## Security

* Dashboard POSTs need a per-process token (embedded in the page); Host and Origin are checked
  (DNS-rebinding / CSRF). Binding to a non-loopback `HOST` is refused unless `ALLOW_NON_LOOPBACK=true`.
* Secrets are masked in `logs/bot.log` and the console. `.env` is written owner-only on POSIX.
  Optional: `pip install keyring` and store `KOTAK_MPIN` / `KOTAK_TOTP_SECRET` in the OS credential store.
* Scripts can set `VMADX_API_TOKEN` to use the API.

## NOT verified here (needs your 1-lot live test)

1. **Kotak position-book field names** (`trdSym`, `flBuyQty`, `flSellQty`, `cfBuyQty`, `cfSellQty`, `prod`).
   If they differ, reconcile reports `UNKNOWN` and live entries stay paused - it fails closed, it does not guess.
   The trading symbol from `search_scrip` must also match the position book's symbol; if not you will see a
   MISMATCH right after the first live entry (exits still work: the check only trusts the book once it matched).
2. **Kotak expiry format** in scrip data. If it cannot be parsed the bot raises and asks you to set `Expiry`.
3. **Cost model** in `config.COSTS`: STT 0.15% on option sell premium from 1 Apr 2026 is confirmed (NSE circular
   31 Mar 2026); brokerage, exchange, SEBI, stamp rates are approximate - set yours.
4. **Strategy edge.** The backtest is an underlying-based proxy (no theta/IV/real spreads). Judge parameters on
   out-of-sample results only, with far more than 30 trades.
5. Static-IP whitelisting and SEBI algo-registration requirements for your account.

## Suggested first-day checklist (1 lot, LIVE)
1. Login -> reconcile shows `OK` with no position.
2. Take one entry; confirm reconcile stays `OK` and the symbol matches Kotak's position book.
3. Kill the process mid-trade, restart: position restored, bot stopped/disarmed; reconcile OK; Start.
4. Square off from the dashboard; confirm a single sell in the order book.
5. Check `logs/bot.log` contains no MPIN / TOTP secret.

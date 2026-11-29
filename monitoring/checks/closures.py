"""Source evidence for a business-confirmed store-day closure.

A closure record in monitor.toml (closures.store_days) is a business INPUT, not a
verdict. HME and Revel accept a store-day as closed only when BOTH are true:

  * the record is complete (reason, confirmed_by, confirmed_at) for exactly that
    establishment and business date (config.closure_record), and
  * the sources independently show a genuine absence of trading:
      - Revel has synced the store PAST the date (a REAL order on a later
        business date exists), so "no orders" is an observed absence, not a sync gap;
      - Revel has no REAL order for the store-day at or after the trading cutoff
        (pickup_time, else created_date, Chicago time; earlier orders are the
        previous night's tail and are listed as evidence);
      - HME has NO stored figures for the store-day (no row in the trust view, any
        status): a closure is an absence, so any stored HME row contradicts it.

Each check calls the verdict-specific gates itself (HME: NO_DATA / absent result,
no ingest or access error, no mismatch; Revel: a no_data verdict only).
Read-only: one bounded SELECT per configured closure, nothing else.
"""
from __future__ import annotations

from ..config import closure_record, parse_hhmm
from ..pg import rows

_EVIDENCE_SQL = """
/* closure_evidence */
WITH o AS (
    SELECT c.business_date,
           COALESCE(c.pickup_time, c.created_date) AT TIME ZONE 'America/Chicago' AS stamp_local
    FROM v_orders_classified c
    WHERE c.establishment_id = %(est)s AND c.txn_class = 'REAL'
      AND c.business_date BETWEEN %(d)s AND (%(d)s::date + 7)
)
SELECT
  (SELECT COUNT(*) FROM o WHERE business_date = %(d)s) AS revel_real_orders,
  (SELECT COUNT(*) FROM o WHERE business_date = %(d)s
                            AND stamp_local >= %(d)s::date + %(cutoff)s::time) AS revel_trading_orders,
  (SELECT MIN(stamp_local)::text FROM o WHERE business_date = %(d)s) AS revel_first_order_local,
  (SELECT MAX(stamp_local)::text FROM o WHERE business_date = %(d)s) AS revel_last_order_local,
  EXISTS (SELECT 1 FROM o WHERE business_date > %(d)s) AS revel_synced_past_date,
  (SELECT COUNT(*) FROM v_hme_store_day_trust_llm t
    WHERE t.establishment_id = %(est)s AND t.business_date = %(d)s) AS hme_stored_rows
"""


def evidence(ctx, establishment_id, business_date: str) -> tuple[dict | None, list[str], dict]:
    """(record, reasons_not_accepted, evidence) for one store-day.

    record is None when no complete confirmed closure exists (nothing is queried).
    reasons_not_accepted is empty only when the sources support the closure."""
    rec = closure_record(ctx.cfg, establishment_id, business_date)
    if rec is None:
        return None, ["no business-confirmed closure record"], {}
    cutoff = parse_hhmm(ctx.cfg["closures"]["trading_cutoff_local"]).strftime("%H:%M")
    try:
        r = rows(ctx.pg(), _EVIDENCE_SQL, {"est": int(establishment_id), "d": business_date,
                                           "cutoff": cutoff})[0]
    except Exception as e:  # fail closed: no evidence, no acceptance
        try:
            ctx.pg().rollback()          # leave the shared read-only session usable
        except Exception:
            pass
        return rec, [f"closure evidence unavailable ({type(e).__name__})"], {"closure": rec}
    ev = {"closure": rec, "trading_cutoff_local": cutoff, **{k: r[k] for k in r}}
    why = []
    if not r["revel_synced_past_date"]:
        why.append("Revel has not synced the store past the date (absence not proven)")
    if int(r["revel_trading_orders"] or 0) > 0:
        why.append(f"Revel shows {int(r['revel_trading_orders'])} REAL order(s) after "
                   f"{cutoff} on the date (the store traded)")
    if int(r["hme_stored_rows"] or 0) > 0:
        why.append("HME has stored figures for the store-day")
    return rec, why, ev

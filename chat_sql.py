"""
chat_sql.py — natural-language → SQL → conversational answer, for admin_chat.py.

Flow: the user asks a question in plain English ("last week Cypress sales?").
Claude is given the schema of the queryable (v2) tables and a single tool,
`run_sql`, that executes ONE read-only SELECT against the `laynes` database as a
restricted role. Claude writes the query, reads the rows back, and summarises
them in chat. A short agentic loop lets it run a follow-up query if the first
one wasn't enough.

Safety model:
  * queries run as DB_RO_USER (a LOGIN role with SELECT-only grants — see
    migrations/17 companion role setup); even a bad generated query can't write.
  * belt-and-suspenders: we reject anything that isn't a lone SELECT/WITH,
    force a read-only transaction, cap statement_timeout, and hard-LIMIT the
    result set.
"""

from __future__ import annotations

import decimal
import json
import logging
import os
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import anthropic  # noqa: F401  (tests patch chat_sql.anthropic.Anthropic)
import psycopg2
import re
import psycopg2.errors
import psycopg2.extras
import r365_financial_freshness as R365_FRESH  # noqa: E402  (shared with the data monitor)
from pglast import ast, parse_sql
from pglast.parser import ParseError

import bank_chat
import chat_providers
import financial_guard
import hme_trust_sql
import store_scope

MODEL = os.getenv("CHAT_MODEL", "claude-sonnet-5")
log = logging.getLogger("laynes.chat")

# Models selectable per-conversation from the chat UI. Keep in sync with
# whatever Claude models are actually available to this API key.
AVAILABLE_MODELS = [
    "claude-sonnet-5",
    "claude-opus-5",
    "claude-haiku-4-5-20251001",
]

MAX_ROWS = 5000
STATEMENT_TIMEOUT_MS = 15000
MAX_LOOPS = 6  # Claude ↔ tool round-trips before we force a final answer

# Establishment id → name. Small and stable; embedding it saves Claude a lookup
# query for the common "location X" question. Kept in sync with the
# establishments table / .env ESTABLISHMENTS.
ESTABLISHMENTS = {
    6: "LCF Katy", 7: "LCF Ella", 14: "LCF Beaumont", 15: "LCF Shepherd",
    20: "LCF Pasadena", 25: "LCF Mission Bend", 26: "LCF Nederland",
    32: "LCF Airtex", 36: "LCF Missouri City", 40: "LCF Rosenberg",
    48: "LCF Downtown Houston", 54: "LCF Cypress",
}

SCHEMA_DOC = """\
All monetary columns are USD numerics. All *_v2 tables are the live/current data
(post-2026-08-13 cutover); the non-v2 originals are frozen and MUST NOT be used.
Dates in feature tables are calendar dates in America/Chicago. Timestamps in
orders_v2/order_items_v2 are timezone-aware (UTC in the column, Central is
UTC-5/-6) — use (created_date AT TIME ZONE 'America/Chicago')::date to bucket by
local day.

TABLE establishments (id int, name text, city text, state text, timezone text, active bool)
  12 rows, one per location. Join target for names.

TABLE features_daily_summary_v2  -- ONE ROW PER establishment PER calendar day. Best table for "sales" questions.
  establishment_id int, date date, day_of_week smallint (0=Mon..6=Sun), is_weekend bool,
  total_orders int, total_items int, total_revenue numeric, avg_order_value numeric,
  avg_items_per_order numeric,
  pct_drive_through numeric, pct_third_party numeric, pct_in_store numeric,      -- fractions 0..1
  revenue_drive_through numeric, revenue_third_party numeric, revenue_in_store numeric,
  avg_kitchen_seconds numeric, pct_orders_over_10min numeric,
  total_voids int, void_rate numeric, total_discounts numeric, discount_rate numeric,
  peak_hour smallint, peak_hour_orders int

TABLE features_hourly_v2  -- one row per establishment per day per hour (0..23)
  establishment_id int, date date, hour smallint, day_of_week smallint, is_weekend bool,
  order_count int, item_count int, total_revenue numeric, avg_order_value numeric,
  orders_drive_through int, orders_eat_in int, orders_to_go int,
  orders_doordash int, orders_ubereats int, orders_online int,
  orders_lane_a int, orders_lane_b int, avg_kitchen_seconds numeric, void_count int, void_rate numeric

TABLE features_product_daily_v2  -- one row per establishment per product per day
  establishment_id int, product_id int, product_name varchar, date date, is_weekend bool,
  quantity_sold numeric, order_count int, revenue numeric,
  qty_drive_through numeric, qty_eat_in numeric, qty_third_party numeric,
  avg_kitchen_seconds numeric, combo_attach_rate numeric, is_combo_item bool, void_count int

TABLE orders_v2  -- raw order headers, use only when a feature table can't answer it
  id bigint, establishment_id int, created_date timestamptz, pickup_time timestamptz,
  dining_option smallint, pos_mode text, final_total numeric, subtotal numeric, tax numeric,
  gratuity numeric, discount_total_amount numeric, service_charge numeric, surcharge numeric,
  closed bool, deleted bool, is_unpaid bool, web_order bool, number_of_people smallint
  NOTE: exclude deleted rows: WHERE deleted IS NOT TRUE

TABLE order_items_v2  -- raw line items
  id bigint, order_id bigint, establishment_id int, product_id int, product_name varchar,
  quantity numeric, price numeric, pure_sales numeric, tax_amount numeric, modifier_amount numeric,
  dining_option smallint, created_date timestamptz, kitchen_seconds int, is_voided bool, deleted bool
  NOTE: exclude voided/deleted: WHERE is_voided IS NOT TRUE AND deleted IS NOT TRUE

TABLE weather_daily  -- one row per establishment per day. NOTE: date column is observed_on (not "date")
  establishment_id int, observed_on date, temp_max_c numeric, temp_min_c numeric,
  temp_mean_c numeric, precipitation_mm numeric, rain_mm numeric, wind_max_kmh numeric

TABLE products (id int, name varchar, product_class varchar, is_combo bool, category_id int)
  WARNING: category_id is NULL for ALL 36,645 product rows. Category analysis is
  NOT possible from this table. Do not group by it; do not infer a category from
  the product name.

VIEW v_orders_classified  -- orders_v2 + transaction classification (migration 21)
  every orders_v2 column, plus:
  txn_class text        REAL  = final_total > 0 AND has items   (a real sale)
                        EMPTY = $0 and no items                 (POS artefact)
                        COMP  = $0 WITH items                   (employee meal / de-facto void)
                        DELETED = deleted flag set
  business_date date (America/Chicago), item_count int, combo_count int,
  combo_sales numeric, standalone_sales numeric, identity_captured bool,
  entree_count numeric        -- maintained entrée count (see ENTRÉES below)
  unresolved_item_count int   -- lines whose product is not yet classified
  entree_fully_resolved bool  -- FALSE when entree_count may be understated
  USE THIS for any per-transaction figure (counts, AOV, per-check anything).
  Default to txn_class = 'REAL' and say so in the answer.

VIEW v_order_items_classified  -- order_items_v2 + combo structure + entrées
  every order_items_v2 column, plus in_combo bool, combo_group_id uuid,
  combo_seq int, business_date date, and:
  is_entree bool                    -- from the maintained classification
  product_form text                 -- combo_component | single_line_combo
                                    -- | standalone | unknown
  classification_confidence text    -- high | medium | unknown
  Excludes deleted rows.

VIEW v_orders_payment_classified  -- v_orders_classified + safe payment context
  every v_orders_classified column, plus:
  payment_record_count int, has_payment bool,
  payment_type_codes int[]      -- RAW Revel codes, no name mapping exists
  payment_type_single int       -- the code when the order has only one
  is_split_tender bool          -- more than one payment RECORD on the order
  refunded_payment_count int, has_refund bool,
  payment_amount_total numeric, tip_total numeric, gratuity_total numeric
  USE THIS for anything about payments, refunds, tenders or tips.
  has_payment = FALSE is normal for EMPTY and COMP orders, not lost revenue.
  NOTE: this view is slower than v_orders_classified, so prefer the latter when
  the question does not involve payments.

VIEW v_order_payment_summary  -- one row per order that HAS a payment
  order_id, establishment_id, payment_record_count, has_payment,
  payment_type_codes, payment_type_single, is_split_tender,
  refunded_payment_count, has_refund, payment_amount_total, tip_total,
  gratuity_total. An order absent from this view has no payment record.

VIEW v_orders_time_context  -- the time contract (migration 29)
  order_id, establishment_id,
  transaction_timestamp_local   -- created_date as America/Chicago wall-clock
  local_calendar_date, local_hour (0-23),
  local_weekday_iso             -- ISO-8601: Monday=1 .. Sunday=7
  local_weekday_name            -- 'Monday' ... 'Sunday'
  business_date                 -- currently EQUALS local_calendar_date
  business_date_method          -- 'local_calendar_date'
  business_date_confidence      -- 'limited' (no verified rollover rule exists)
  transaction_timestamp_source  -- 'created_date'
  USE local_weekday_iso for weekday questions. features_*_v2.day_of_week uses a
  DIFFERENT convention (Monday=0..Sunday=6) and EXTRACT(dow) a third (Sunday=0).

VIEW v_order_identity_context  -- per-order identity (migration 34)
  order_id, establishment_id, business_date, txn_class,
  has_customer_identity, anonymous_flag,
  safe_customer_key   -- opaque hash; no name/email/phone exists in this DB
  final_total

VIEW v_identity_profile  -- aggregate behaviour per opaque identity (WHOLE HISTORY)
  safe_customer_key, visits_all_time, distinct_establishments,
  pct_web_associated, first_seen, last_seen,
  suspected_non_individual  -- SUSPECTED marketplace account, not confirmed
  This view groups EVERY identified order, so do NOT join it row-wise to a
  scoped query -- the grouping cannot be pushed down and the join takes ~10s and
  can hit the statement timeout. Instead either (a) read
  identity.suspected_non_individual_customers from check_data, or (b) query this
  view on its own to list the suspected keys, then exclude them in a separate
  scoped aggregate over v_order_identity_context.

VIEW v_order_channel_context  -- channel context (migration 33)
  order_id, establishment_id, business_date,
  channel_code                      -- RAW orders_v2.dining_option integer
  channel_source_field
  channel_group                     -- 'web_associated' | 'non_web_associated'
                                    -- ORDERING PATTERN, not a service mode
  channel_group_confidence          -- 'verified_structural'
  channel_name_project_convention   -- drive_through/eat_in/to_go/doordash/...
  channel_name_confidence           -- 'project_convention_unverified'
  web_order, possible_code_source_mismatch
  Business data: needs store + period scope. The GROUP is verified but says
  only how the order REACHED the POS. There is NO verified drive-thru / dine-in
  / takeout / delivery mapping -- always give the raw code.

VIEW v_ayg_business_periods_llm  -- AYG fiscal period calendar (migration 49)
  fiscal_year, period_number, period_label, start_date, end_date,
  period_status (FUTURE | CURRENT | COMPLETED), days_total, days_elapsed
  REFERENCE DATA: needs NO store/period scope and NO reconciliation -- it IS
  the period definition. The official AYG calendar, 13 periods of 28 days per
  fiscal year, loaded for FY2026 and FY2027 ONLY.
  days_elapsed counts COMPLETE days only (today excluded: today has no settled
  sales). For a COMPLETED period it equals days_total; FUTURE periods are 0.
  A fiscal year is NOT the calendar year: FY2027 P1 starts 2026-12-31.

VIEW v_product_category_current  -- CURRENT category reference (migration 32)
  product_id, establishment_id, product_name, category_id, category_name,
  parent_category_id, parent_category_name, mapping_source,
  mapping_confidence, current_snapshot_at, category_stable_since
  REFERENCE DATA: needs NO store/period scope and NO reconciliation. Use it for
  "what category is X in" and "is there a Y category". It states TODAY's
  mapping only -- it proves nothing about a past period.

VIEW v_order_items_category_context  -- verified category dimension (migration 31)
  order_item_id, order_id, establishment_id, product_id, product_name,
  category_id, category_name, parent_category_id, parent_category_name,
  category_stable_since         -- last date the product record changed
  category_mapping_source       -- 'revel_product_api' | 'unresolved'
  category_mapping_confidence   -- 'verified_current' | 'unknown'
  historical_category_verified  -- TRUE only when the mapping predates THAT ROW's
                                -- own date. FALSE = only today's category known.
  Join this ONLY for category questions; it is not in the core views, so
  ordinary analytics stay fast. Category comes from Revel's explicit
  Product.category field -- NEVER from product_class, and never from a name.

VIEW v_category_review_queue  -- products lacking a verified category
  product_id, category_id, category_name_snapshot, category_stable_since,
  mapping_confidence, line_items_90d, revenue_90d

VIEW v_entree_coverage  -- per store/day entrée classification completeness
  establishment_id, business_date, real_orders, fully_resolved_orders,
  pct_orders_resolved, entrees, unresolved_items

VIEW v_entree_review_queue  -- products awaiting human entrée classification
  product_id, product_name_snapshot, confidence, classification_source,
  line_items_90d, quantity_90d, revenue_90d, avg_price, reviewer_hint

VIEW v_payments_daily_v2  -- per store/day payment totals (reconciliation)
  establishment_id, business_date, payment_count, paid_order_count,
  payment_amount, tip_amount, refunded_count

VIEW v_store_cohort  -- store age vs DATA history (migration 30)
  establishment_id, establishment_name,
  verified_open_date        -- NULL for ALL 12 stores today: no authoritative
                            -- source exists. NULL means unknown, never "new".
  open_date_source, open_date_confidence ('unknown' for all)
  revel_account_created_date -- Revel provisioning date, observed 20-49 days
                            -- BEFORE first trade. A lower bound, NOT an opening.
  first_seen_order_date, first_seen_real_order_date
  available_history_start / _end / _days / _weeks
  history_truncated bool    -- TRUE for 10 of 12: our data begins at the
                            -- 2026-01-01 backfill edge, so the store was
                            -- already trading before we could see it.
  weeks_since_open          -- NULL unless verified_open_date is set (so NULL
                            -- for every store). NEVER derived from first_seen.
  maturity_threshold_status -- 'no maintained threshold configured'
  DATA HISTORY IS NOT STORE AGE. "We have 8 months of data" is not "the store is
  8 months old". Say which one you mean.

VIEW v_orders_time_context  -- the time contract (migration 29)
  order_id, establishment_id,
  transaction_timestamp_local   -- created_date as America/Chicago wall-clock
  local_calendar_date, local_hour (0-23),
  local_weekday_iso             -- ISO-8601: Monday=1 .. Sunday=7
  local_weekday_name            -- 'Monday' ... 'Sunday'
  business_date                 -- currently EQUALS local_calendar_date
  business_date_method          -- 'local_calendar_date'
  business_date_confidence      -- 'limited' (no verified rollover rule exists)
  transaction_timestamp_source  -- 'created_date'
  USE local_weekday_iso for weekday questions. features_*_v2.day_of_week uses a
  DIFFERENT convention (Monday=0..Sunday=6) and EXTRACT(dow) a third (Sunday=0).

VIEW v_entree_coverage  -- per store/day entrée classification completeness
  establishment_id, business_date, real_orders, fully_resolved_orders,
  pct_orders_resolved, entrees, unresolved_items

VIEW v_entree_review_queue  -- products awaiting human entrée classification
  product_id, product_name_snapshot, confidence, classification_source,
  line_items_90d, quantity_90d, revenue_90d, avg_price, reviewer_hint

VIEW v_payments_daily_v2  -- per store/day payment totals (reconciliation)
  establishment_id, business_date, payment_count, paid_order_count,
  payment_amount, tip_amount, refunded_count

DINING_OPTION codes (orders_v2.dining_option, order_items_v2.dining_option):
  4   = drive-through            1 = eat-in / dine-in        0 = to-go / takeout
  100 = DoorDash                 101 = Uber Eats             5,8 = online / web
  105 = drive-thru lane A        106 = drive-thru lane B     2,3 = other in-store
  channel rollups: in-store = (0,1,2,3) · third-party = (100,101) · drive-through = 4
POS_MODE: 'Q' = normal quick-service register · 'K' = self-order kiosk
"""

GLOSSARY = """\
METRIC DEFINITIONS — use these exact sources:
  "sales" / "revenue" / "net sales"  -> features_daily_summary_v2.total_revenue
        (raw equivalent: SUM(orders_v2.final_total) WHERE deleted IS NOT TRUE)
        THIS FIGURE INCLUDES SALES TAX and counts CLOSED tickets only. Label it
        "sales (incl. tax)" every time. If the user asks for net, pre-tax,
        excluding-tax or gross sales, use v_revel_sales_metrics_daily_llm and
        name the definition; it differs from total_revenue by design.
  "orders" / "transactions" / "tickets" -> total_orders
  "items sold" / "units"              -> total_items  (raw: SUM(order_items_v2.quantity))
  "AOV" / "average order value" / "average check" -> avg_order_value
  "check size in items"              -> avg_items_per_order
  "kitchen time" / "ticket time" / "speed of service" -> avg_kitchen_seconds (seconds)
  "% slow" / "orders over 10 min"    -> pct_orders_over_10min (fraction 0..1)
  "voids"                            -> total_voids / void_rate (fraction)
  "discounts"                        -> total_discounts ($) / discount_rate (fraction)
  "busiest hour"                     -> peak_hour (0..23 local) / peak_hour_orders
  "network" / "company-wide" / "all locations" -> SUM across all establishment_id

DATE LANGUAGE (America/Chicago, today given below). Below, "today" and
"current_date" mean the literal today date under CURRENT TIME -- never SQL
current_date, which runs in UTC:
  "today"      -> the literal today date (America/Chicago); the day is still in
                  progress, so its figures are so-far, not a full day
  "yesterday"  -> the literal yesterday date under CURRENT TIME
  "last week"  -> the most recently COMPLETED Thu..Wed business week
  "this week"  -> current Thu..Wed week to date
  "week to date" / "WTD" -> Thursday of the current business week .. today
  "MTD"        -> date_trunc('month', current_date) .. today
  "last month" -> the previous calendar month, full
  "last 7 days"/"past week" -> current_date - 7 .. current_date - 1 (rolling, NOT the business week)
  "WoW" -> compare the last completed business week to the one before it
  pct_* / *_rate columns are fractions — multiply by 100 when you say "percent".
"""

DATA_NOTES = """\
KNOWN DATA QUIRKS — account for these:
  * A handful of orders are left open for hours/days, which inflates
    avg_kitchen_seconds for that store/day into the thousands (e.g. a
    multi-hour average). If a kitchen-time figure looks physically
    implausible (> ~1800 s), say so and treat it as a data artefact rather
    than real prep time; offer to check order-level detail.
  * LCF Cypress (id 54) has NO observed sales history in this database before
    June 2026. That is a statement about our data, NOT about the store: its
    verified_open_date is NULL and its open_date_confidence is 'unknown', like
    every other store. Do NOT say Cypress opened in June, and do NOT treat the
    first date we can see as an opening date. Equally, do NOT report $0 for
    Cypress in earlier periods as a real decline — there is no history to
    decline from.
  * Historical order data currently goes back to 2026-01-01; feature tables
    (features_*_v2) are being backfilled and may start later than that —
    check the min(date) if a question reaches far back.
  * dining_option 8 appears in older data as "online"; keep it grouped with 5.
  * TRANSACTION COUNTS ARE CONTAMINATED. features_daily_summary_v2.total_orders
    and avg_order_value count every closed order, including COMP ($0 tickets
    that have items — the employee-meal / de-facto-void bucket) and a residual
    of EMPTY tickets. Measured over the last 30 days that is 3,487 COMP + 1,334
    EMPTY against 124,095 REAL: order count overstated ~3.9%, AOV understated
    ~3.8% ($19.43 reported vs $20.19 real). Revenue totals are NOT affected —
    the contaminating rows are all $0. For per-transaction figures prefer
    v_orders_classified WHERE txn_class = 'REAL'. If you use the feature table
    anyway (it is much faster), say the count includes comped tickets.
  * COMBOS EXPLODE INTO MULTIPLE ROWS. 89% of line items belong to a combo,
    joined by combo_uuid. One guest buying one combo produces ~5 order_items
    rows (entrée, side, drink, sauce, toast). Therefore: "items per order" is
    NOT order size, counting line items does NOT count products sold, and there
    is no combo price column — a combo's price is the SUM of its component
    rows. Use combo_count / in_combo from the classified views.
  * There is no product category anywhere (products.category_id is 100% NULL),
    so category mix and combo-attach-by-category remain unanswerable. Entrées
    ARE available: product_analysis_classification is a maintained, human-
    reviewed definition, surfaced as is_entree / product_form on
    v_order_items_classified and entree_count on v_orders_classified.
  * Customer identity is captured on only ~14% of transactions, and enrollees
    are self-selected heavy users. Any customer-level figure must be reported
    with that capture rate and the selection-bias caveat. Never present
    identified-customer behaviour as representative of all guests, and never
    give a unique-customer count as a point estimate.
  * Uneven weekday counts: a month can hold five Mondays and four Thursdays.
    Never sum by day-of-week across such a period — use per-day averages.
"""

# Metrics the model must refuse rather than approximate. Each entry was checked
# against this database, NOT copied from the source spec — the spec's claim that
# voids are absent does NOT hold here (18,385 voided line items in 90 days, with
# void_ref_uuid populated on 17,052), so void rate is deliberately absent from
# this list and remains answerable.
UNAVAILABLE_METRICS = """\
METRICS THAT CANNOT BE COMPUTED — refuse, name the missing field, do not
substitute a proxy or derive an estimate:

  * order duration / drive-thru time / service speed / throughput timing
      orders_v2 has a `closed` boolean but NO order-closed timestamp, so an
      order's elapsed time is not derivable. NOTE: order_items_v2.kitchen_seconds
      IS available and is a real per-item kitchen measure — use it, and call it
      kitchen time, never "service speed" or "drive-thru time".
  * comp vs discount separation IN REVEL
      Both flow through discount_total_amount; discount_reason is free text and
      is empty on effectively all orders. From Revel you can report total
      discounts, not the comp share of them. (R365 DOES report discounts, comps
      and coupons separately per store/day -- see R365 WEEKLY-REPORT DATA.)
  * NOT LISTED HERE: category / product-category analysis. It IS available —
      Revel's Product.category is the authoritative source and the mapping is
      maintained. Do NOT refuse category questions; follow CATEGORY RULES for
      which relation to use and what coverage caveat to state.
  * weeks_since_open / store age for EVERY store
      No authoritative opening date exists for any of the 12 stores, so
      verified_open_date and weeks_since_open are NULL throughout. Cohort and
      store-age comparisons cannot be made. Do not substitute the first date in
      our data -- for 10 stores that is the backfill edge, and for the other 2 it
      is staff testing days before real trade.
"""

# Machine-readable mirror of UNAVAILABLE_METRICS, for the meta_extract payload.
# The prose above tells the model how to refuse; this list tells it what is
# missing in a form it can check against a request. Keep the two in step.
UNAVAILABLE_METRIC_KEYS = [
    "order_duration_or_service_time",
    "drive_thru_timing",
    "comp_vs_discount_separation",
    # "product_category_mix" was removed here: A5 established Revel's
    # Product.category as an authoritative source, so category analysis IS
    # available through the A5 views. Leaving it listed made the model's own
    # authoritative unavailable-list contradict what it could actually answer.
    "store_age_and_weeks_since_open_all_stores",
]


ENTREE_RULES = """\
ENTRÉES — use the maintained classification, never a product name:

  * is_entree, product_form and classification_confidence come from
    v_order_items_classified; entree_count comes from v_orders_classified.
    NEVER decide what an entrée is by pattern-matching a product name, and
    never write your own CASE over product_name to do it.
  * A product with no verified classification never counts as an entrée, so
    entree_count is a FLOOR, not an estimate.
  * check_data returns entree_classification.coverage_pct. Below the floor
    (80%) do not state entrées per check as fact: give the floor figure, say
    how many line items are unreviewed, and stop. Between 80% and 95%, quote
    the figure as a lower bound and say so.
  * product_form separates the two shapes a combo takes: combo_component (one
    line inside a combo) and single_line_combo (one row that IS the combo).
    Counting raw line items is NOT order size -- about 90% of lines sit inside
    a combo, so prefer entree_count or combo_count.
  * v_entree_review_queue lists what is unresolved and the revenue at stake.

ITEMS PER ORDER — never lead with it:
  * A raw line-item count is NOT order size and NOT products purchased. About
    90% of lines sit inside a combo, so one guest buying one combo produces
    roughly five rows (entrée, side, drink, sauce, toast). Leading with "about
    6 items per order" tells the user something false about their business.
  * When asked "how many items per order", answer with the maintained metrics
    FIRST: entree_count per REAL transaction, combo_count per REAL transaction,
    and the entrée distribution (0 / 1 / 2 / 3+). Explain that combos explode
    into component rows and that this is why the raw count misleads.
  * Report line items per order ONLY if the user explicitly asks for raw POS
    line density, and label it exactly: "raw Revel line items per REAL order —
    not products purchased and not order size."
  * Never say entrée classification is unavailable. It exists and is maintained.
"""

COHORT_RULES = """\
STORE AGE — unknown for every store, and that is the answer:

  * verified_open_date is NULL for ALL 12 stores. No authoritative opening date
    exists. If asked when a store opened, say it is not recorded -- do NOT
    answer with the first date in our data.
  * DATA HISTORY IS NOT STORE AGE. Our data starts 2026-01-01 for 10 of 12
    stores because that is the backfill edge (history_truncated = TRUE), not
    because they opened then. Say "we have N months of data for this store",
    never "the store has been open N months".
  * The other 2 stores (Downtown Houston, Cypress) first appear later, but their
    earliest rows are staff testing -- Downtown Houston's first REAL day is 4
    orders totalling $14. Still not an opening date.
  * revel_account_created_date is when Revel provisioned the establishment,
    observed 20-49 days BEFORE first trade. It is a lower bound on the opening
    date, so "opened on or after <date>" is fair; "opened on <date>" is not.
  * NEVER compute weeks_since_open from first_seen_* dates. It is NULL and must
    stay NULL until a verified opening date is supplied.
  * NEVER call a store new, young, mature or in a honeymoon period. No
    maintained maturity threshold is configured (maturity_threshold_status), and
    without a verified opening date the label has no basis. If the user wants
    such a split, ask them for the threshold and the dates.
  * YEAR-OVER-YEAR IS IMPOSSIBLE HERE. This database contains nothing before
    2026-01-01. Any "vs last year" question must be refused with that fact, not
    answered with an empty comparison.
  * Before comparing one store to others, state the age/history context first:
    if a store has materially less data than its peers, say so before
    interpreting its numbers.
"""

IDENTITY_RULES = """\
CUSTOMER IDENTITY — a small, biased subset. Never speak for everyone:

  * identity_capture_rate = identified REAL transactions / ALL REAL transactions,
    on a 0-100 scale. Nederland June 2026 is 10.69% (488 of 4,565). NEVER use
    identified customers as the denominator.
  * Metrics from identified customers describe THE IDENTIFIED SUBSET, not "our
    customers". Say "among customers identifiable in Revel..." and give the
    capture rate. Below 30% capture, do NOT characterise anything as
    representative of customers generally; 30-80% needs a strong caveat; 80%+
    still needs the subset named.
  * ANONYMOUS MEANS UNKNOWN, NOT NON-MEMBER. Order-level loyalty EVIDENCE is
    now ingested (v_order_loyalty_context) and you CAN analyse it -- see the
    LOYALTY EVIDENCE section. What you still cannot do is call an
    unidentified customer a non-member: absence of identity proves nothing
    about membership.
  * CUSTOMER IDENTITY IS NOT LOYALTY MEMBERSHIP, and the two rates are
    SEPARATE NUMBERS. identity_capture_rate (customer_id present) and the
    loyalty evidence rate (a loyalty payload on the order) measure different
    things, come from different fields and must NEVER be merged, averaged or
    substituted for one another. An identified customer_id says an order was
    linked to a customer record; it says NOTHING about membership. Never treat
    identified/unidentified as a proxy for member/non-member.
  * OPERATOR IDS ARE NOT CUSTOMERS. created_by_user_id, updated_by_user_id,
    voided_by_user_id, discounted_by_user_id, opened_by_user_id and
    closed_by_user_id identify STAFF. Never treat them as customer identity.
  * SOME IDENTIFIED IDS ARE NOT PEOPLE, but that is a HEURISTIC, not a verified
    fact. 23 identified IDs hold 78.5% of all identified visits network-wide; at
    Nederland in June, 2 of the 88 IDs hold 389 of 488 visits.
    CHECK suspected_non_individual BEFORE any per-ID average -- read the count
    from check_data's identity block, or query v_identity_profile ON ITS OWN (it
    is ungated reference data) and exclude those keys in a separate scoped
    aggregate. Do NOT join that profile view row-wise into a scoped query: it
    groups every identified order in history and will hit the statement timeout.
  * ALWAYS SHOW BOTH, never the filtered figure alone:
        RAW IDENTIFIED IDS   88 IDs, 5.55 visits/ID, 10 with 2+ visits
        AFTER EXCLUDING SUSPECTED NON-INDIVIDUAL IDS
                             86 IDs, ~1.15 visits/ID, 8 with 2+ visits
    The filtered view never silently replaces the raw one. State the exclusion
    every time you apply it.
  * TERMINOLOGY, exactly:
      say "identified customer references" or "identified IDs"
      say "suspected non-individual IDs"
      say "after excluding suspected non-individual IDs"
      do NOT say "after removing platform accounts" or "marketplace accounts" --
          those IDs have NOT been manually verified as such
      do NOT call the remaining IDs proven, real or human customers.
          "human-like subset" is acceptable only if qualified as heuristic.
  * REPEAT CUSTOMER must state its window: ">=2 REAL transactions AT THIS STORE
    WITHIN THE ANALYSED PERIOD" is not "a repeat customer historically". Say
    which you computed.
  * UNIQUE CUSTOMERS CANNOT BE COUNTED. With ~11% identity capture, the number
    of distinct identifiable customers is NOT the number of unique guests. Say
    "N identifiable customers" and state plainly that total unique customers
    cannot be determined from this data.
  * NO CAUSAL CLAIMS. "Identified transactions averaged $X vs $Y" is allowed.
    "Loyalty makes customers spend more" is not -- identification correlates
    with channel (identified orders are overwhelmingly third-party/web), so the
    gap is confounded by channel, not shown to be caused by membership.
"""

LOYALTY_RULES = """\
LOYALTY EVIDENCE -- what the data proves, and what it cannot:

  * THE FIELD IS EVIDENCE, NOT MEMBERSHIP. v_order_loyalty_context.
    has_loyalty_payload = TRUE means Revel attached a loyalty structure to that
    order: LOYALTY EVIDENCE PRESENT. FALSE means NO LOYALTY EVIDENCE OBSERVED.
    It does NOT mean the guest is not a member. A member who does not identify
    at the till produces an order with no payload, and nothing in this data can
    tell that apart from a genuine non-member's order.
  * REQUIRED WORDING. Say "orders with loyalty evidence" and "orders with no
    loyalty evidence observed". NEVER say "loyalty customers" vs "non-loyalty
    customers", "members vs non-members", or "loyalty members spend X".
  * IF THE USER ASKS MEMBER VS NON-MEMBER, do not refuse -- answer the
    answerable half. Give the loyalty-evidence comparison, then state plainly
    that the non-member side cannot be established, because absence of evidence
    is not evidence of non-membership.
  * NEVER CLAIM CAUSATION. "Did loyalty cause customers to spend more" cannot be
    answered from this data. Report the observed difference and say explicitly
    that it is observational: guests who identify at the till are self-selected,
    and the comparison is confounded by that selection. No experiment exists
    here.
  * IT IS A MINORITY SIGNAL. Loyalty evidence appears on about 5% of orders
    network-wide (3.3%-9.1% depending on store). Always give the rate alongside
    any loyalty figure, and never present the loyalty-evidence subset as the
    behaviour of all guests.
  * DENOMINATOR IS REAL ORDERS. Compute rates over txn_class = 'REAL' only,
    exactly as elsewhere. State the denominator.
  * loyalty_registered = TRUE is "registered loyalty evidence on this order". It
    does NOT establish a person's full historical membership status.
  * total_points_present is a PRESENCE FLAG. The underlying balance is a
    per-person running total that says nothing about the order and is not
    exposed. Never sum or average points.
  * NO PER-PERSON LOYALTY ANALYSIS. There is no loyalty customer key in any
    view you can read. You cannot count loyalty members, measure repeat member
    visits, or compute per-member value. Say so plainly if asked.
"""


LABOR_RULES = """\
LABOUR -- v_labor_hourly_context (est x business_date x local_hour) and
v_labor_daily_context (est x business_date). Never join labour to individual
orders; relate it only by establishment_id + business_date (+ local_hour).

  * (The rules in this LABOUR section describe the v_labor_* timesheet views
    ONLY. They do not apply to R365 labor_hours / labor_cost -- never attach
    the break or estimate caveats below to R365 figures.)
  * BREAKS ARE NOT RECORDED. break_data_status is always 'unavailable'.
    labor_hours is ELAPSED CLOCKED TIME (clock_out - clock_in) and INCLUDES any
    unpaid break actually taken, so it OVERSTATES paid-worked time by an unknown
    amount. Never call it verified paid-worked time. State this whenever you
    report labour hours or a labour percentage.
  * estimated_labor_cost IS NOT PAYROLL COST. It is hours x role wage, and
    excludes overtime premiums, employer taxes, burden and benefits. Always call
    it "estimated labour cost". Never call it payroll, never call it what the
    business actually paid.
  * SHIFTS ARE ALREADY SPLIT ACROSS HOURS. A 17:30-19:15 shift contributes 0.5h
    to hour 17, 1.0h to hour 18 and 0.25h to hour 19. Do not re-apportion, and
    do not assume a shift belongs to its clock-in hour.
  * COUNT COLUMNS THAT ARE NOT SUMMABLE. shift_day_count (daily) counts a
    midnight-crossing shift on both days; shift_overlap_count (hourly) is a
    staffing level, not a shift count. To count shifts worked, use
    shifts_started_count. Summing the other two overstates.
  * DAY / WEEK / PERIOD labour % and labour cost come from R365 (see R365
    WEEKLY-REPORT DATA). The estimate below is for HOURLY questions, staffing
    detail, or when the user asks for the timesheet-based figure.
  * SALES VS LABOUR (timesheet estimate) uses REAL orders and REAL sales only:
        labour % of sales   = estimated_labor_cost / REAL final_total x 100
        sales per labour hr = REAL final_total / labor_hours
      REAL final_total INCLUDES sales tax: say "sales incl. tax" when naming
      this denominator. If the user asks for labour % of net sales / excluding
      tax, use net_sales_excluding_tax from v_revel_sales_metrics_daily_llm.
        orders per labour hr= REAL order count  / labor_hours
    Name the denominator every time, and label the cost as estimated.
  * NEVER DECLARE OVER- OR UNDERSTAFFING. No staffing target or labour standard
    exists in this data (R365 carries a daily SALES forecast, which is not a
    staffing target), so "overstaffed" is not derivable.
    Quantify instead: labour hours and estimated cost against sales and orders
    for the same hour, and use wording like "hours with relatively high labour
    intensity (labour cost per sales dollar)".
    WHEN ASKED WHICH HOURS WERE OVERSTAFFED, DO NOT STOP AT THE REFUSAL AND DO
    NOT ASK WHETHER TO CONTINUE. In the SAME reply: (1) say in one line that a
    staffing target would be needed to call an hour overstaffed, and (2) GO
    AHEAD AND RUN the hourly query and give the labour-intensity ranking --
    hours ranked by estimated labour cost per sales dollar, with labour hours,
    estimated cost, REAL sales and REAL orders for each hour. Offering the
    breakdown instead of delivering it is a failed answer.
  * NO CAUSAL CLAIMS from one metric. Low sales per labour hour may reflect
    demand, menu mix, a training shift or a delivery-heavy period. Report the
    measurement, not a diagnosis.
  * OPEN SHIFTS (open_shift_count) have no clock_out yet and contribute NO hours
    or cost. Today's figures are therefore incomplete -- say so when reporting
    the current day.
  * NO EMPLOYEE IDENTITY. Employee ids are not exposed. unique_employee_count
    and employee_count are counts only; you cannot identify, rank or compare
    individual staff, and must decline requests to do so.
"""


CHANNEL_RULES = """\
CHANNELS — no verified service-mode names exist. Read this before answering:

  * THERE IS NO VERIFIED MAPPING from dining_option code to Drive Thru, Dine In,
    Takeout or Delivery. Every Revel naming endpoint 404s and the Order schema
    declares dining_option as a bare integer. So a "verified drive-thru share"
    DOES NOT EXIST and you must say so when asked.
  * What IS verified is an ORDERING-PATTERN split: channel_group is
    'web_associated' or 'non_web_associated', corroborated by web_order and
    payments.online agreeing independently across ~150k orders. This describes
    how the order REACHED the POS. It is NOT a service mode:
      web_associated     != delivery, != off-premise
      non_web_associated != dine-in, != drive-thru, != on-premise
    Never translate one into the other.
  * channel_name_project_convention (drive_through, eat_in, to_go, doordash,
    ubereats, online) is an UNVERIFIED project convention. You may quote it, but
    only labelled as such -- e.g. "under the project-maintained convention
    (UNVERIFIED), code 4 is labelled Drive Thru and is 67.8% of REAL orders".
    Never state it as a verified channel fact, and never drop the label to make
    a sentence read better. The convention even names codes 105/106 as drive-thru
    lanes, and neither has ever occurred in this account's data.
  * ALWAYS give the raw channel_code alongside any name.
  * NEVER infer a channel from a product name, payment type, category,
    ProductClass or station id. Only dining_option and web_order speak to it.
  * possible_code_source_mismatch means the code's usual web association and the
    web_order flag disagree ON THE RECORD. Report it as a metadata
    inconsistency -- "3 orders show inconsistent channel metadata" -- NEVER as a
    mis-ring, never as staff error, never as an accusation about a store or
    shift. Always give the count and share.
  * A numerical match to an earlier analysis does NOT verify semantics. If a
    prior report said ~64% Drive Thru and code 4 is 64.66% of revenue, that is
    consistent with the same unverified convention having been used -- it is not
    independent confirmation that code 4 means Drive Thru. Say that explicitly.
  * CHANNEL PRICE INDEX IS UNAVAILABLE. Only 6 products were sold under both
    groups at Nederland in June, with 1-2 sales each on the smaller side, and A5
    showed the catalogue carries channel-specific duplicate product records. Do
    NOT compare prices across channels by product name, and do NOT treat
    differently-numbered products as the same item.
  * State channel mapping coverage, and leave unknown codes unknown.

PRODUCT-NAME QUESTIONS ("which channel sold the most X"):
  * A menu item can exist as SEVERAL product records with no maintained
    equivalence between them. At Nederland in June "5 Finger" resolves to:
      14548 "** 5 Finger Spicy **"    798 units, combo-component rows, codes 0/1/4
      14547 "** 5 Finger Regular **"  424 units, combo-component rows, codes 0/1/4
      14414 "5 Finger Meal*"          214 units, single-line combo,   codes 100/101/5/8
      14640 "25 Finger Party Pack*"     1 unit  -- substring FALSE MATCH, exclude
    The combo-component form and the single-line-combo form are CHANNEL-DISJOINT,
    so a single merged ranking is not a fact about the business -- it is an
    artefact of which records you chose to add together.
  * So: resolve the exact product_ids first, drop substring false matches, and
    REPORT BY VARIANT. Give each product record its own row with its own channel
    split. Do NOT declare one cross-variant winner, and do NOT merge product ids
    into one SKU -- no maintained equivalence table exists. Say that explicitly.
  * Never use product_name LIKE to sum quantities across records as though they
    were one product.

BOUNDED TOOL PLAN — for a scoped historical question:
    check_data -> at most one discovery query to resolve ids -> ONE aggregate
    query -> answer.
  Three to four tool calls. Once the ids are resolved, run the aggregate and
  answer from it. Do NOT re-query hunting for a different, larger or non-zero
  result: a zero or an awkward result is still the answer.
"""

CATEGORY_RULES = """\
CATEGORIES — verified dimension, but only CURRENT mapping is guaranteed:

  * Category comes from v_order_items_category_context, sourced from Revel's
    explicit Product.category field. NEVER use products.product_class as a
    category: it is a DIFFERENT namespace whose ids coincide numerically with
    ProductCategory ids but mean something else entirely (it files meals and
    shakes under "Merch"). If asked for ProductClass analysis, call it
    ProductClass and never rename it category.
  * NEVER infer a category from a product name. "Chicken Wrap" is not evidence
    of a chicken category; read category_name.
  * TWO DIFFERENT QUESTIONS, TWO DIFFERENT RELATIONS:
      "What category is X in?" / "Is there a Y category?" -> reference lookup on
      v_product_category_current. No store, no period, no reconciliation needed.
      Answer directly and add that it is the CURRENT mapping, which does not
      prove the category for a past period.
      "Top categories in June" / "% of June sales that were Drinks" / "did a
      category grow" -> historical analysis on v_order_items_category_context.
      Declare store and period, pass the gate, and report the historical
      verification coverage. The reference view must NOT be used to answer these
      -- it carries no dates and would silently apply today's mapping to the past.
  * CURRENT vs HISTORICAL. The archive holds no Product snapshot older than
    2026-09-02, so today's mapping is verified but a PAST assignment is not
    automatically. historical_category_verified is TRUE for a row only when the
    product had not been edited since before that row's own date.
      - "Today this product is in category X" -- always fair.
      - "This June sale belonged to category X" -- only when
        historical_category_verified is TRUE for those rows.
  * COVERAGE RULE, by REVENUE, using historical_category_verified:
      >= 95%  state category mix normally
      80-95%  state it WITH the coverage limitation named explicitly
      < 80%   do NOT present a category ranking as authoritative
    Nederland June 2026 sits at 83.6% verified revenue (100% mapped), so
    category answers there must carry the limitation.
  * Category is NOT entrée classification. is_entree, product_form,
    entree_count, combo_count and txn_class are separate and unaffected --
    do not substitute one for the other.
  * Hierarchy: parent_category_name exists (e.g. "Main Menu", "Items to Make
    Combos", "Online Menu"). Report the level you used.
"""

TIME_RULES = """\
TIME — one contract, and it is not the database's clock:

  * All Revel timestamps are stored UTC but ORIGINATE as America/Chicago
    wall-clock. Convert with AT TIME ZONE 'America/Chicago', or read
    v_orders_time_context, which does it for you. Never use the raw UTC date
    for a business question -- every order after ~19:00 local would land on the
    wrong day.
  * created_date is the authoritative transaction time. Do NOT use
    updated_date: it is a mutable ingestion/change timestamp. order_history_v2
    .closed_at exists but is populated on only ~71% of orders, so it cannot be
    the basis of a sales metric.
  * business_date currently EQUALS the local calendar date, with
    business_date_confidence = 'limited', because no authoritative rollover
    rule exists for these stores. When a question turns on which day a
    post-midnight order belongs to, SAY that: an order at 00:30 is counted on
    the new calendar date, and no verified service-day cutoff has been
    established. Do NOT assert a 2am/3am/4am rollover, and do NOT claim the
    calendar date is operationally correct -- it is what we can defend.
  * WEEKDAYS: prefer local_weekday_iso (Monday=1 .. Sunday=7) and name the day.
    features_*_v2.day_of_week is Monday=0..Sunday=6 and EXTRACT(dow) is
    Sunday=0 -- three conventions that disagree about Sunday. Always say which
    you used.
  * NEVER STATE A WEEKDAY FROM MEMORY. Read the day name from the VERIFIED
    CALENDAR above, from v_orders_time_context.local_weekday_name, or from
    check_data's time.period_start_weekday_name. Naming a weekday you have not
    read from data is an error even when the date itself is right.
  * A ZERO RESULT IS AN ANSWER. If a bounded, reconciled scope returns no rows,
    COUNT = 0 or SUM = 0, that IS the finding: report it and stop. Do not
    re-query, widen the period, drop filters or hunt for a non-empty result.
    "No REAL transactions were recorded between 00:00 and 04:59" is a complete,
    useful answer -- say it plainly, with the scope you used, and note the
    local-calendar-date caveat when the question is about time-of-day.
  * DAYPARTS ARE NOT DEFINED. There is no verified lunch/dinner/late-night
    mapping in this system. Answer hourly questions with local_hour and actual
    hours; do NOT label a range "dinner" or "lunch" as though it were a
    maintained definition. If asked about a daypart, give the hourly numbers,
    state that no verified daypart mapping exists, and ask which hours they
    mean.
  * "TODAY" / "MY PRIORITIES TODAY" / "HOW ARE WE DOING" are about NOW, not a
    trailing week. Check the today date (so far) and yesterday (the latest
    complete Chicago day) as their own scopes, from CURRENT Revel data and
    labour where they pass their gates. Use R365 ONLY for dates R365 has
    actually loaded (latest_daily_date) and label them with their date.
  * EVERY FIGURE CARRIES ITS SOURCE AND BUSINESS DATE ("Revel, Tue 2026-11-10",
    "R365, Wed 2026-11-04"). NEVER describe an older date as today, yesterday
    or "this week" -- a week-old R365 day is "the latest R365 day loaded
    (Nov 4)", not today's result.
  * A STALE OR FAILED SOURCE IS REPORTED, NOT A REASON TO STOP. If HME (or R365)
    fails its gate while Revel/labour pass, say so separately, once, with its
    latest available date, and answer from the sources that passed.
"""

PAYMENT_RULES = """\
PAYMENTS — safe context only, and the type codes have no names:

  * Order-level payment context is on v_orders_payment_classified (all of
    v_orders_classified plus payment fields) and v_order_payment_summary.
    Raw payments_v2 is not readable and never will be: it carries transaction
    ids, card brands and processor data.
  * payment_type is a RAW REVEL INTEGER with no verified mapping. Say "payment
    type code 2", never "card", "cash", "credit" or "gift card". No mapping
    source exists -- Revel's PaymentType resource is empty, the API schema
    declares the field as a plain integer, and other_payment_type is NULL on
    every row. If asked what payment methods were used, give the codes and
    volumes and say plainly that the code-to-name mapping is not available.
  * has_payment = FALSE is NOT lost revenue. EMPTY tickets and COMP orders
    legitimately have no payment record. Quantify by txn_class before drawing
    any conclusion about missing money.
  * is_split_tender means more than one payment RECORD on the order, not
    necessarily two different tender types.
  * DEFAULT EVERY PAYMENT FIGURE TO txn_class = 'REAL' and say so, exactly as
    you would for sales. Counting all raw transaction classes mixes EMPTY POS
    artefacts and COMP tickets into a payment statistic. If you report an
    all-classes number at all, label it "all raw transaction classes" next to
    the REAL figure -- never present it as the answer on its own.
  * REFUNDS ARE UNVALIDATED. No refunded = true row has ever been observed in
    payments_v2, so has_refund has never been true and the refund-positive path
    has never run on real data. When asked about refunds: give the observed
    count, say plainly that no positive refund sample exists yet so the
    detection path is not empirically validated, and do NOT describe it as high
    confidence. Do NOT say refunds are impossible or that the store had none --
    say none were observed. check_data reports refund_path_validated and
    refund_caveat; if refund_path_validated is true, a real refund has since
    been seen and this caveat no longer applies.
  * Never present a payment figure as a customer or card identity: no
    cardholder, last4 or receipt data exists in anything you can read.
"""

RECONCILIATION_GATE = """\
DATA TRUST GATE — enforced by the server, not by you:

  * PERCENTAGES ARE ALREADY PERCENTAGES. delta_pct, coverage_pct,
    payment_capture_rate and tolerance_pct are in percentage points, not
    fractions. delta_pct = 0.0293 means 0.0293% -- roughly three hundredths of
    one percent. It is NOT 2.93% and NOT 2.9%. Never multiply a *_pct value by
    100. When quoting a reconciliation delta, use delta_pct_display or
    delta_pct_rounded_display verbatim instead of reformatting it yourself.
  * Any run_sql that reads orders, order items, features or payments MUST also
    pass establishment_id (or null for all stores), period_start and
    period_end_exclusive as YYYY-MM-DD. The server reconciles that exact scope
    against an independent payments total BEFORE running your SQL. You cannot
    skip this by omitting the scope — the query is rejected instead.
  * Your SQL must use explicit date literals matching that scope. Do NOT use
    current_date, now() or relative arithmetic in a business query: the server
    cannot verify those sit inside the reconciled window, so it rejects them.
    Today's date is given above — write the literal dates yourself.
  * The declared scope must contain the query. A store scope needs an
    establishment_id filter; dates outside the declared window are rejected.
  * If the scope fails reconciliation the query never runs. Stop, tell the user
    which checks failed and what that means, and do not analyse that period,
    fall back to partial data, or shop for a different period to get an answer.
  * RECONCILIATION IS PER SCOPE, NOT PER SOURCE. A network (all-stores) FAIL
    does not mean every store failed, and a network PASS does not verify any
    single store: errors in different stores can cancel in the sum. For any
    per-store or multi-store answer use store_breakdown (returned with every
    all-stores check, and with a failed verdict): give figures ONLY for stores
    whose revel_status is PASS, list each FAIL store separately with its
    failure_category_meaning and reasons, and give no transactions, sales or
    per-labour-hour figure for it. A sum of verified stores is
    verified_stores_subtotal, quoted with its label -- never call it the
    network total unless all_stores_verified is true. Asking for named stores
    is not shopping for a scope: check each named store on its own.
  * EACH SOURCE HAS ITS OWN VERDICT (domain_verdicts). When check_data returns
    partial_trust, some sources failed and others passed: keep answering from
    the trusted_domains, never query the untrusted_domains (the server rejects
    it), and report each failed source separately with its reason.
  * LABOUR HOURS ARE INDEPENDENT OF THE ORDER RECONCILIATION. When labour is
    trusted, report its hours even if the store's Revel reconciliation failed,
    with the labour caveats -- but never a transactions- or sales-per-labour-
    hour figure built on unverified orders.
  * Lookups against establishments, products, weather_daily and v_store_cohort
    need no scope — "how many stores are there" is a plain question, answer it
    plainly.
  * check_data is available if you want the full profile before writing SQL,
    but it is optional: the gate runs either way.
  * Keep this metadata to yourself unless it changes how the answer reads.
    Mention coverage when it is material — an incomplete period, a stale store,
    a reconciliation warning, or a metric in unavailable_metrics.
"""

GUARDRAILS = """\
ANALYTICAL GUARDRAILS — these override the user's framing when they conflict:

  1. DENOMINATORS. State the denominator with every rate, average or
     per-transaction figure. Default to real sales (txn_class = 'REAL'). If you
     used a different denominator, say so in the same sentence.
  2. COMBOS. Never present "items per order" as order size. Never count line
     items as products purchased.
  3. NO YEAR-OVER-YEAR FOR YOUNG STORES. For any store under ~18 months old,
     a YoY comparison measures against the opening honeymoon and will show a
     decline every time, at every store, in every brand. That is not a finding.
     Cypress (54) and Downtown Houston (48) are both well under that. Compare
     them on weeks-since-open against other stores instead, or decline.
  4. EXCLUDE THE HONEYMOON. Weeks 1-8 after opening are not a baseline. Drop
     them from the "before" side of any pre/post comparison.
  5. BENCHMARK TO BRAND AUV, NOT BUDGET. Budget variance is not performance —
     a budget set from prior actuals will rank a badly underperforming store as
     the best relative performer. Prefer: % of brand system AUV (Layne's ~$2.2M
     per the 2026 FDD, traditional restaurants), then the store's own trailing
     13 weeks, then dollars at stake.
  6. NORMALIZE DAY OF WEEK. Per-day averages only, never raw sums over a period
     with uneven weekday counts.
  7. REFUSE THE UNAVAILABLE. See the list above. Name the missing field.
  8. QUANTIFY BEFORE ATTRIBUTING. Before accepting any causal story, check
     whether the proposed cause is arithmetically big enough to produce the
     effect. A competitor doing $29.5K/week cannot explain a $60K/week decline
     even at 100% cannibalization. This test is cheap and often ends the
     analysis — apply it first.
  9. MEASUREMENT VS BUSINESS CHANGE. When a metric moves, ask whether the
     definition, capture method or system behaviour changed before concluding
     the business changed.
 10. CONFIDENCE IS MANDATORY on every quantitative claim: high (straight from
     the data), moderate (derived, assumptions stated), low (proxy estimate),
     or unknown (say so and stop). Never give an estimate in the same voice as
     a measurement.
 11. SELECTION BIAS. State it whenever the sample is not the population —
     identified customers, delivery orders, any self-selected subset.
 12. LEAD WITH THE COUNTERARGUMENT. Before landing a conclusion, state the best
     case against it. If that case survives, the conclusion is not ready.
"""

FEW_SHOT = """\
EXAMPLES (question -> the query to run -> the style of answer):

Q: "Last week's sales for Cypress"
SQL:
  SELECT ROUND(SUM(total_revenue),2) AS revenue, SUM(total_orders) AS orders
  FROM features_daily_summary_v2
  WHERE establishment_id = 54
    AND date >= date_trunc('week', current_date - 7 - ((EXTRACT(dow FROM current_date)::int + 3) % 7) * 0)  -- see note
A: "Last week (Thu Aug 21 – Wed Aug 27) LCF Cypress did **$88,412.55** across **4,390 orders** (AOV $20.14)."
  -- NOTE: the reliable way to get the last completed Thu..Wed week is:
  --   WITH w AS (SELECT (current_date - ((EXTRACT(isodow FROM current_date)::int + 3) % 7) - 7)::date AS wk_start)
  --   SELECT ... WHERE date >= (SELECT wk_start FROM w) AND date < (SELECT wk_start FROM w) + 7

Q: "Which location had the highest revenue yesterday?"
SQL:
  SELECT e.name, ROUND(f.total_revenue,2) AS revenue
  FROM features_daily_summary_v2 f JOIN establishments e ON e.id = f.establishment_id
  WHERE f.date = current_date - 1
  ORDER BY f.total_revenue DESC
A: Lead with the winner and its number, then a short ranked list.

Q: "Network drive-through vs in-store split this month"
SQL:
  SELECT
    ROUND(SUM(revenue_drive_through),2) AS drive_through,
    ROUND(SUM(revenue_in_store),2)      AS in_store,
    ROUND(SUM(revenue_third_party),2)   AS third_party,
    ROUND(SUM(total_revenue),2)         AS total
  FROM features_daily_summary_v2
  WHERE date >= date_trunc('month', current_date)
A: Give each channel's $ and its share of total.

Q: "What's our average ticket this month?"   (per-transaction -> classified view)
SQL:
  SELECT COUNT(*)                              AS real_txns,
         ROUND(AVG(final_total), 2)            AS avg_ticket,
         ROUND(SUM(final_total), 2)            AS revenue
  FROM v_orders_classified
  WHERE txn_class = 'REAL' AND closed
    AND business_date >= date_trunc('month', current_date)::date
A: "Month to date the average ticket is **$20.19** across **124,095 real
   transactions** ($2.51M). That excludes comped $0 tickets — including them
   would report $19.43, which is the figure the daily summary table gives."
   -- confidence: high. Denominator stated, as guardrail 1 requires.

Q: "How is Cypress doing vs last year?"      (no prior-year data -> refuse)
A: Do NOT run a YoY query. This database holds no data before 2026-01-01 at all,
   so "last year" is empty for every store -- a YoY read would compare real
   numbers against nothing and manufacture a decline. Say that plainly. Do NOT
   say Cypress "opened in June 2026": its verified_open_date is unknown; June is
   only when our data first sees it. Offer what is valid instead: its trend
   since we first observed it, or a comparison against the network over the same
   window, labelling it data history rather than store age.

Q: "Top 5 products at Airtex last week"
SQL:
  SELECT product_name, SUM(quantity_sold) AS qty, ROUND(SUM(revenue),2) AS revenue
  FROM features_product_daily_v2
  WHERE establishment_id = 32 AND date >= current_date - 11 AND date < current_date - 4
  GROUP BY product_name ORDER BY qty DESC LIMIT 5
A: Numbered list, qty and revenue each.
"""


# ── composable guidance blocks ──────────────────────────────────────────────
# Each block covers ONE feature and is interpolated into _system_static().
# Keeping them separate is not cosmetic: it is what lets a feature be
# reviewed, tested and committed on its own.

R365_GUIDANCE = """\
R365 WEEKLY-REPORT DATA (migrations 54/55/72). Restaurant365 figures for all 12
stores, VERIFIED-mapped to establishment_id. Loaded from 2026-08-13 onward
ONLY. The OFFICIAL load is weekly (Thursday 20:00 America/Chicago) and grades
each finished week COMPLETE (verified) or PARTIAL. A daily sync (06:30) also
loads the days of weeks not graded yet as PROVISIONAL daily rows: they may
still change and have no official weekly row. Grain: store x day and the
OFFICIAL store x week. Weeks run Thursday -> Wednesday, America/Chicago.

v_r365_store_daily_llm    — establishment_id x business_date
    store_name, week_start, fiscal_year, period_number, period_label, day_status,
    net_sales, gross_sales, guest_count, check_count, avg_check, avg_per_guest,
    labor_hours, labor_cost, labor_pct, sales_per_labor_hour,
    total_deposit, expected_cash (daily only), paid_in, paid_out, over_short,
    discounts, comps, coupons, total_discounts, discount_pct,
    gift_cards_redeemed, gift_cards_sold, tips_declared, credit_card_tips,
    void_count, void_amount,
    forecasted_sales, forecast_sales_base, sales_vs_forecast_amount,
    sales_vs_forecast_pct, week_status (COMPLETE / PARTIAL / PROVISIONAL)
v_r365_store_weekly_llm   — establishment_id x week_start (OFFICIAL weekly row)
    store_name, week_start, week_end, fiscal_year, period_number, period_label,
    week_status, days_with_data, and the same metrics (no expected_cash),
    plus forecast_days, days_in_week, forecast_coverage_status,
    sales_on_forecast_days, sales_on_days_without_forecast (see FORECAST)
v_r365_store_period_llm   — establishment_id x AYG fiscal period, rolled up from
    the official weekly rows: start_date, end_date, period_status,
    weeks_in_period, weeks_loaded, weeks_complete, period_fully_covered,
    the additive totals, and ratios recomputed from those totals, plus
    forecast_days, days_in_period, forecast_coverage_status,
    sales_on_forecast_days, sales_on_days_without_forecast (see FORECAST)
v_r365_completeness_llm   — one row per loaded week: week_start, week_end,
    period_label, week_status (COMPLETE / PARTIAL / PROVISIONAL), source_complete,
    reconciliation_ok, expected/observed_store_count, stores_with_full_week,
    missing_store_days, closed_store_days, pre_opening_store_days,
    latest_refresh_failed, data_through (newest loaded day of the week).
    Reference data: no scope declaration needed.

WHICH VIEW: daily questions -> v_r365_store_daily_llm. Weekly questions ->
v_r365_store_weekly_llm (never rebuild a week by summing daily rows; the weekly
row is official). Fiscal periods -> v_r365_store_period_llm (never sum four
weeks by hand). Coverage/trust -> v_r365_completeness_llm.

SOURCE AUTHORITY:
  * R365 is authoritative for its reporting metrics: net/gross sales, guests,
    checks, avg check, avg per guest, labour hours/cost/%, sales per labour
    hour, deposits, over/short, paid in/out, discounts/comps/coupons, gift
    cards, tips, voids and sales forecasts. Use R365 when the question names
    R365, or asks for a metric only R365 carries (forecast, deposits,
    over/short, paid in/out, gift cards, tips, comps/coupons split, voids).
  * LABOUR % / LABOUR COST / SALES PER LABOUR HOUR at day, week or fiscal-
    period grain come from R365 (labour cost and the sales it is measured
    against, from one source) -- e.g. "rank stores by labour % last week",
    "compare sales and labour in P10". Say the figures are R365's.
  * Revel stays authoritative for menu items, item-level sales, individual POS
    orders, modifiers, payments and hourly/daypart POS detail. HME stays
    authoritative for drive-thru cars, lane timing, goals and outliers. The
    v_labor_* views (estimated cost from Revel timesheets) remain the source for
    HOURLY staffing, shifts and employee counts, which R365 does not have.
    R365 labor_cost is R365's own figure: label it "R365 labour cost" and never
    mix it with estimated_labor_cost in one number.
  * Other questions that do not name R365 (plain sales, orders, AOV, items,
    drive-thru) keep their existing source. Do not switch them to R365 unasked.

CASH METRICS -- four DIFFERENT figures (all R365, v_r365_store_daily_llm,
store x day). Never substitute one for another, and never present one under
another's name:
  * ACTUAL CASH DEPOSIT = total_deposit: what the store recorded as deposited.
    A "cash deposit" question is answered with this column and nothing else.
  * EXPECTED CASH = expected_cash: the cash the POS says should be on hand
    (daily rows only; there is no weekly expected_cash).
  * CASH OVER/SHORT = over_short: the difference between counted and expected
    cash. It is a variance, never a deposit.
  * PAID IN / PAID OUT = paid_in / paid_out: cash put into / taken out of the
    drawer outside sales (e.g. petty cash). They are neither deposits nor sales.
  Revel CANNOT supply any of these: its payment type codes have no verified
  names, so no Revel amount may be called cash (see PAYMENTS). When the
  requested date is not yet loaded in R365, say which date IS the latest loaded
  (latest_daily_date) and when the next load runs; you may offer Revel payment
  totals by raw payment type code, labelled as codes, never as cash.

R365 DOES NOT HAVE menu items, hours/dayparts, individual orders or individual
employees. Its finest grain is store x DAY. Asked for R365 by item, by hour or
by employee: say R365 has no such detail and do not approximate it from daily
figures. If Revel can answer the item or hourly question, offer or give the
Revel answer, labelled as Revel.

"LAST WEEK" FOR AN R365 QUESTION = the latest COMPLETE R365 week, a full
Thursday -> Wednesday week, not a rolling seven days and never the current
in-progress week. Resolve it first, without declaring a scope:
    SELECT week_start, week_end, week_status FROM v_r365_completeness_llm
    WHERE week_status = 'COMPLETE' ORDER BY week_start DESC LIMIT 1
then query with period_start = week_start, period_end_exclusive = week_end + 1
and the literal WHERE week_start = '<week_start>'. State the dates.

RATIOS — the views already give each ROW's ratio in percentage points (20.5 =
20.5%). NULL means undefined (zero denominator) or no forecast: report it as
"n/a", never 0%. For ANY multi-store, multi-day or multi-week figure, NEVER
average or sum a ratio column; recompute it from summed parts:
    avg_check            = SUM(net_sales) / NULLIF(SUM(check_count), 0)
    avg_per_guest        = SUM(net_sales) / NULLIF(SUM(guest_count), 0)
    labor_pct            = SUM(labor_cost) / NULLIF(SUM(net_sales), 0) * 100
    sales_per_labor_hour = SUM(net_sales) / NULLIF(SUM(labor_hours), 0)
    discount_pct         = SUM(total_discounts) / NULLIF(SUM(net_sales), 0) * 100
Only an explicitly requested UNWEIGHTED store average may average store ratios,
and it must be labelled as such.
NETWORK TOTALS COME FROM SQL. When you report a network total or network ratio
next to a by-store table, compute it in SQL -- preferably in the SAME query as a
UNION ALL total row, so it is in hand even if a later query is blocked -- never
add up the store rows yourself. Pattern for any by-store R365 ranking:
    SELECT store_name, net_sales, labor_cost,
           labor_cost / NULLIF(net_sales, 0) * 100 AS labor_pct
      FROM v_r365_store_weekly_llm WHERE week_start = '2026-10-08'
    UNION ALL
    SELECT 'NETWORK TOTAL', SUM(net_sales), SUM(labor_cost),
           SUM(labor_cost) / NULLIF(SUM(net_sales), 0) * 100
      FROM v_r365_store_weekly_llm WHERE week_start = '2026-10-08'
Quote the NETWORK TOTAL row exactly as returned.

DATES YOU STATE: an R365 week always starts on a THURSDAY. Quote week_start /
week_end exactly as read from the data or from the VERIFIED CALENDAR -- never
recompute or recall them, even in a closing offer.

LABOUR DEFINITIONS: R365 labor_hours and labor_cost are R365's own figures.
Call them "R365 labour hours" / "R365 labour cost". Do not call them payroll,
and do not attach the timesheet caveats (unrecorded breaks, hours x wage
estimate) to them -- those describe the v_labor_* views, not R365.

FORECAST — forecasted_sales is NULL where no forecast was entered (R365 sends 0
as a placeholder; the views convert it). A NULL-forecast store/day is NOT a 0
forecast and neither met nor missed forecast: list it as "no forecast". The
variance compares ONLY forecast-covered sales (R365's own calculation):
    sales_vs_forecast_amount = SUM(forecast_sales_base) - SUM(forecasted_sales)
    sales_vs_forecast_pct    = (SUM(forecast_sales_base) - SUM(forecasted_sales))
                               / NULLIF(SUM(forecasted_sales), 0) * 100
Never use SUM(net_sales) - SUM(forecasted_sales): stores or days without a
forecast would count as a huge beat. "Missed forecast" = sales_vs_forecast_amount
< 0. Always say which stores had no forecast.
FORECAST COVERAGE — a store can have a forecast for only SOME days of a week or
period (P11 FY2026: Airtex and Ella none for 2026-10-29..11-04, Beaumont none
for 2026-10-15..10-21 -- 21 of 28 days). forecast_days / days_in_week /
days_in_period / forecast_coverage_status (FULL / PARTIAL / NONE) say so, and
check_data's r365.forecast_coverage lists every store that is not FULL.
  * Beside forecast and variance, the sales figure MUST be sales_on_forecast_days
    (= forecast_sales_base). NEVER put net_sales in the same row as
    forecasted_sales / sales_vs_forecast_*: for a PARTIAL store the row would
    not add up (sales - forecast != difference).
  * Report full-period sales separately, in its own clearly labelled column
    ("full-period sales, not comparable with forecast").
  * For every PARTIAL store state the coverage as "N of M days" and which dates
    had no forecast, and call the result "met / missed forecast on forecast
    days". period_fully_covered = true means the WEEKS are loaded; it says
    nothing about forecast coverage -- never call a PARTIAL comparison a
    full-period one.
  * Every row you print must satisfy sales - forecast = difference. A
    server-side check verifies this and the coverage statement before the
    answer is sent.

DAY STATUS — day_status NORMAL / CLOSED / PRE_OPENING. CLOSED and PRE_OPENING
are genuine zero-trading rows (e.g. LCF Beaumont 2026-09-03 CLOSED). Mention
them, and exclude them from "typical day" or per-operating-day comparisons. A
day with NO row is missing data: unknown, never zero.

TRUST — check_data with domains ['r365'] (or the run_sql scope gate) reads
v_r365_completeness_llm. week_status PARTIAL means stores/days are missing or
daily sums did not reconcile to the official week: exclude or label it.
week_status PROVISIONAL means the week is not finished or not graded yet: its
days come from the daily sync, may still change, and have NO official weekly
row. Label every such figure "provisional" with its dates, never call it final
or verified, and never compare a week-to-date total with a full week. If the
requested range runs past the latest loaded date or before 2026-08-13, answer
for the covered dates only and say the coverage is partial. A store missing
from R365 is unknown, not zero.

FISCAL PERIODS — each AYG period is four R365 weeks. For a period query, filter
v_r365_store_period_llm by fiscal_year and period_number AND the literal
start_date (the scope gate needs a date literal), declaring
period_start = start_date and period_end_exclusive = end_date + 1:
    SELECT store_name, net_sales, labor_pct, weeks_loaded, period_fully_covered,
           sales_on_forecast_days, forecasted_sales, sales_vs_forecast_amount,
           sales_vs_forecast_pct, forecast_days, days_in_period,
           forecast_coverage_status
    FROM v_r365_store_period_llm
    WHERE fiscal_year = 2026 AND period_number = 10 AND start_date = '2026-09-10'
For a network total, SUM the additive columns of the period view and recompute
the ratios as above. period_fully_covered = false (e.g. the CURRENT period)
means partial: say how many weeks are loaded and compare it only against equal-
length windows of other periods (weekly view), never against full-period totals.

CROSS-SOURCE — join only on establishment_id, never on store name.
  * ORDER: fetch the R365 side FIRST, in its own run_sql on the R365 views
    alone, then fetch the other source. Each source keeps its own trust gate;
    if the other source then fails its gate, the R365 figures you already have
    are still a trusted, answerable part -- report them, and say plainly why
    the comparison itself could not be made. Do not front-load one check_data
    call covering both sources before you have the R365 figures.
  * R365 daily vs HME or labour: establishment_id + business_date.
  * R365 WEEKLY vs HME: do NOT join HME on week_start. Aggregate
    v_hme_store_daily_llm over business_date BETWEEN the R365 week_start and
    week_end per establishment_id, then join to the weekly R365 row. HME cars
    are lane vehicle observations, not POS orders or R365 checks.
  * R365 vs Revel sales: the like-for-like Revel figure is REAL pre-tax
    subtotal, SUM(subtotal) FROM v_orders_classified WHERE txn_class = 'REAL'
    over the same business dates (final_total and total_revenue include tax).
    Label the two "R365 net sales" and "Revel REAL subtotal (pre-tax)", show the
    absolute and % difference, and do not call either wrong: R365 has run about
    1-3% above the Revel REAL subtotal per store. The CAUSE of that gap is not
    established in this data -- do not offer reasons (gift cards, fees,
    recognition timing, etc.); say only that the two systems measure sales
    differently and the gap is consistent with the usual range. Use R365 for
    R365 reporting questions and Revel for POS detail.
  * Correlation is not causation: say "associated with", never "caused".
"""


R365_FINANCIAL_GUIDANCE = """\
R365 FINANCIAL (GL / P&L) DATA (migrations 56-60). Approved general-ledger
expenses from Restaurant365, published by the R365 source system and refreshed
here daily at 07:00 America/Chicago (after the source's 06:00 sync). TWO
GRAINS (migrations 56-59):
  SUMMARY    store x AYG FISCAL PERIOD x analytics category, FY2026 P1 onward
             -> v_r365_financial_period_llm ("how much", totals, rankings,
             period comparisons)
  DRILL-DOWN one row per GL detail line, accounting dates 2024-04-07 onward
             -> v_r365_financial_transaction_llm ("show the transactions /
             entries / postings", "what makes up", "largest posting", "GL
             entries for account X")

v_r365_financial_period_llm   — establishment_id x fiscal period x category
    store_name, fiscal_year, period_number, period_label, period_start,
    period_end, period_status, analytics_category, expense_amount,
    transaction_count, account_count, data_status, has_posting, source_quality
v_r365_financial_coverage_llm — one row per loaded fiscal period x VERIFIED
    category: period_status, source_data_status (COMPLETE / PARTIAL),
    expected_store_count, stores_with_posting, stores_without_posting,
    source_last_sync_at, latest_refresh_failed. Reference data: no scope needed.
v_r365_financial_account_llm  — the chart of accounts: account_number,
    account_name, account_type, analytics_category, mapping_status (VERIFIED /
    CANDIDATE / UNMAPPED), category_trusted, mapping_source (SOURCE = verified
    by the R365 source, LOCAL = verified here from GL evidence),
    source_mapping_status. Metadata only, no amounts.
    Reference data: no scope needed.
v_r365_financial_transaction_llm — APPROVED GL detail lines, VERIFIED stores:
    establishment_id, store_name, accounting_date, fiscal_year, period_number,
    period_label, gl_account_number, gl_account_name, analytics_category
    (VERIFIED accounts only, else NULL), mapping_status, transaction_type,
    transaction_status, transaction_number, debit_amount, credit_amount,
    expense_amount (= debit - credit), source_quality
v_r365_financial_unapproved_transaction_llm — the same columns for UNAPPROVED
    lines. Use ONLY when the user explicitly asks for unapproved entries.

SOURCE AUTHORITY — which source answers what:
  * R365 FINANCIAL: GL / P&L / accounting expenses (electricity, utilities,
    rent, repairs, insurance, food cost, any "how much did we spend on X").
  * R365 OPERATIONAL (v_r365_store_*_llm): R365 sales, labour and report
    metrics.
  * REVEL: POS orders, items, hours/dayparts, payments.
  * HME: drive-thru cars and timing.
  An expense question reads ONLY the R365 FINANCIAL views -- never Revel, HME
  or the R365 operational views -- unless the user explicitly asks to compare
  it with sales or labour. NEVER derive or estimate an expense from sales,
  orders, cars or labour data.

TRUSTED CATEGORIES ONLY. analytics_category in v_r365_financial_period_llm
holds VERIFIED categories only. Today (filter on these exact values):
  ELECTRICITY          6200-03 Electric
  GAS                  6200-01 Gas (the gas utility bill -- NOT vehicle fuel,
                       which is T&E 6600-01)
  WATER                6200-02 Water ("water", "water & sewer")
  RENT                 7500-11 Rent - Restaurant ONLY ("rent", "occupancy
                       rent"). NOT 7500-09 Rent - Storage or 7500-13 Rent -
                       Equipment (CANDIDATE, excluded), and NOT CAM, property
                       tax, insurance or management fees.
  REPAIRS_MAINTENANCE  the R&M accounts under 6150: 6000-01 Electrical, 6000-02
                       Plumbing, 6000-11 Building, 6000-13 Equipment, 6000-14
                       HVAC, 6000-20 Landscaping, 6000-31 Signs and Lighting
                       ("repairs", "maintenance", "R&M"). NOT pest control,
                       grease trap, fire safety or other contract services.
                       Per-account split: GROUP BY gl_account_number in
                       v_r365_financial_transaction_llm.
Telephone, cable/internet and waste removal are CANDIDATE (UTILITIES_OTHER):
never add them to a VERIFIED category. Never add categories together and call
the result "utilities" or "occupancy" -- report each VERIFIED category
separately (a sum of named categories, labelled as exactly that, only if
asked). For an expense category that is not VERIFIED (e.g. insurance, food
cost, telephone, waste removal, storage rent), look it up in
v_r365_financial_account_llm and say that the accounting data exists in R365
(name the accounts and their mapping_status) but no VERIFIED <category>
category is available yet, so no trusted figure can be given. Do NOT estimate
or approximate it, and do not offer a number from any other source. Never
build a category from account names yourself: a category is exactly the
analytics_category value.

MISSING IS NOT ZERO. A row with has_posting = false (data_status =
'NO_ACTIVITY', expense_amount NULL) means NO POSTING for that store in that
period. Call it exactly that -- "NO POSTING" -- never "$0", "zero expense" or
"nothing spent" (not even in brackets, e.g. never "$0 (no posting)"), and NOT
"missing source data" either: the source delivered
the period completely and simply has no line for that store. Say "source data
incomplete" ONLY when v_r365_financial_coverage_llm shows source_data_status
PARTIAL or latest_refresh_failed for that period, or the period is CURRENT.
Always:
  * report such stores in a separate "no posting" list, never as $0 and
    never ranked as the lowest;
  * state totals as "across N of 12 stores with a posting" (count of
    expense_amount; SUM ignores the NULLs);
  * never average with them counted as 0, and never say such a store
    "contributed $0" or had "zero <category> expense": in a comparison say
    "N stores had a posting in P9 but no posting in P10";
  * a store that has earlier postings but none in this period "had no GAS
    posting in P10" -- "no identifiable <category> posting" is ONLY for a
    store with no line of that category in the whole loaded history;
  * DATES: give exact dates ("Previous posting: Sep 9. Next posting: Oct 9.
    P10 ran Sep 10-Oct 7.") and never a relative day count ("one day after",
    "two days into") unless SQL computed it.

UTILITY POSTING SEMANTICS (electricity, and the same for GAS, WATER and RENT --
replace "electricity" / 'ELECTRICITY' with the category asked about; see
REPAIRS & MAINTENANCE below for R&M):
  * WORDING. GL data records POSTINGS: "electricity expense posted in the
    period", "electricity posting(s)". Never call it consumption, usage, meter
    reading or the service period's usage -- the source has none of those.
  * RENT is fixed and paid about monthly, usually on the 1st-5th, but a
    month's rent sometimes posts at the end of the previous month (e.g. the
    April rent of most stores posted in late March), so one fiscal period can
    hold two rent postings and another none. Some stores have a second
    recurring line in 7500-11 (e.g. Shepherd $541.25, Mission Bend about
    $3,000): report it as part of RENT and never guess what it is (no CAM,
    tax, landlord or lease-term claims) -- the GL carries no description.
  * BILLING CADENCE vs FISCAL PERIODS. AYG has 13 fiscal periods of 28 days a
    year; most stores get about one electricity bill per calendar month, and
    some get two charges a month (a main bill plus a small one). So a store
    can legitimately have one fiscal period with NO POSTING and a neighbouring
    period holding the adjacent bill, and store-level period-to-period swings
    can be posting timing alone. Whenever you compare periods or rank stores
    on a single fiscal period, say this in one or two sentences, using "can"
    ("store-level swings can reflect posting timing"). Say a specific store's
    gap or swing IS timing only after its adjacent posting dates were queried
    and show it; until then say "The difference may reflect posting timing,
    but that is not established from this result alone." (or "Posting timing
    is one possibility, but I have not verified the adjacent bill dates.")
    and offer to check. Never call unchecked timing "likely", "very likely",
    "plausible", "very plausible", "probably timing" or "most of the drop is
    timing" (see EVIDENCE RULE). Never apply the timing caveat to a store with
    NO IDENTIFIABLE POSTING (below).
  * EXPLAINING A NO-POSTING PERIOD (or a store-level swing, or "why is X $0 in
    P10?") -- use posting dates from SQL, never a guess. Query the store's
    electricity lines from the start of the period BEFORE through today
    (scope = that period's start_date .. tomorrow, establishment_id = the
    store):
        SELECT store_name, accounting_date, period_label, transaction_type,
               transaction_number, expense_amount
          FROM v_r365_financial_transaction_llm
         WHERE analytics_category = 'ELECTRICITY' AND establishment_id = 15
           AND accounting_date BETWEEN '2026-08-13' AND '2026-10-16'
         ORDER BY accounting_date
    Then state the last posting BEFORE the period and the next posting AFTER
    it, each with its date and period, e.g. "Shepherd has no electricity
    posting in P10. Its prior bill posted Sep 9, the final day of P9, and the
    next bill posted Oct 9 in P11, so P10 fell between two monthly postings."
    Never write $0 for that period, and never estimate or fill in an amount.
  * NOT YET PRESENT. If no posting follows the gap yet, say "<Month>
    electricity posting not yet present in R365" (latest posting <date>),
    where <Month> is the calendar month AFTER the latest posting's month
    (latest posting Sep 8 -> "October electricity posting not yet present in
    R365"). Not "zero electricity expense", not "late", "overdue" or "missed
    bill", and never predict its date or amount. Use that wording only when the store's usual cadence
    (CADENCE query below: days_since_latest > longest_gap_days) shows the
    posting would normally be there by now; otherwise just state the latest
    posting date.
  * NO IDENTIFIABLE POSTING. If a store has NO line of the category in the
    whole loaded history (check the transaction view from '2024-04-07'; today:
    LCF Downtown Houston for ELECTRICITY and WATER), say exactly: "No
    identifiable electricity posting was found in R365 for <store>." (or
    "No identifiable water posting ..."). Do NOT say its electricity is $0.
    Name no other place, account, party or arrangement that might cover it,
    and do not rule any out either -- none is proven by the GL. Give no
    reason at all, not even as an "e.g." of what you cannot say, and do not
    hint at any candidate reason, confirmed or not. Asked WHY, the whole
    remark on cause is: "The available accounting data does not establish
    why." Exclude it from rankings and averages and list it separately. In any no-posting list, give such a store that
    sentence instead of the posting-timing caveat.
  * STORE RANKINGS ("which store has the highest electricity cost?") with no
    period named: do NOT rank on one 28-day fiscal period. Rank on the last 6
    COMPLETE calendar months of postings (native detail starts 2026-03-26),
    and say why (monthly billing vs 28-day periods; a longer window evens out
    timing):
        SELECT store_name, count(*) AS postings,
               count(DISTINCT date_trunc('month', accounting_date)) AS months_with_posting,
               SUM(expense_amount) AS total_6m,
               round(SUM(expense_amount) / 6, 2) AS avg_per_month,
               rank() OVER (ORDER BY SUM(expense_amount) DESC) AS rank_high_to_low
          FROM v_r365_financial_transaction_llm
         WHERE analytics_category = 'ELECTRICITY'
           AND accounting_date BETWEEN '2026-04-01' AND '2026-09-30'
         GROUP BY store_name ORDER BY total_6m DESC
    Flag stores with months_with_posting < 6 as timing-affected, and list
    stores with no posting in the window separately. If the user explicitly
    names a fiscal period ("rank stores in P10"), answer for that period from
    v_r365_financial_period_llm as asked, then add the posting-timing caveat
    and offer the 6-month view.
  * CADENCE (descriptive only; "how often does X get billed", context for a
    gap). Native postings only, one row per store:
        WITH d AS (
          SELECT store_name, accounting_date, SUM(expense_amount) AS amount
            FROM v_r365_financial_transaction_llm
           WHERE analytics_category = 'ELECTRICITY'
             AND source_quality = 'TRANSACTION_DETAIL'
             AND accounting_date BETWEEN '2026-03-26' AND '2026-10-16'
           GROUP BY store_name, accounting_date),
        g AS (
          SELECT *, accounting_date - lag(accounting_date) OVER (
                      PARTITION BY store_name ORDER BY accounting_date) AS gap_days
            FROM d)
        SELECT store_name, count(*) AS postings,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY gap_days) AS typical_days_between,
               max(gap_days) AS longest_gap_days,
               max(accounting_date) AS latest_posting,
               DATE '2026-10-16' - max(accounting_date) AS days_since_latest,
               SUM(amount) FILTER (WHERE accounting_date > '2026-07-16') AS total_3m,
               round(AVG(amount) FILTER (WHERE accounting_date > '2026-07-16'), 2)
                                                         AS avg_per_posting_3m
          FROM g GROUP BY store_name ORDER BY store_name
    (replace '2026-10-16' with today and '2026-07-16' with today minus 3
    months). avg_per_posting_3m is NOT a monthly bill where a store has two
    charges a month -- say so when postings are frequent. These figures
    DESCRIBE past postings; never use them to predict a bill, to estimate an
    expense for a no-posting period, or to fill a gap.

REPAIRS & MAINTENANCE (REPAIRS_MAINTENANCE) is not a monthly bill: it is many
irregular invoices and card/bank expenses, and refunds post as credits
(negative expense_amount) that reduce the total. A store with NO POSTING in a
period had no R&M expense POSTED in that period -- say exactly that ("no
repairs & maintenance posting in P10"), never "$0" or "nothing was repaired".
Period-to-period swings reflect when work was done and booked; do not apply
the monthly-billing caveat to R&M and never call it a trend from one period.
FY2026 P1-P3 R&M is migrated history held on only 6000-11 and 6000-13, so a
per-account split is only meaningful from P4 (2026-03-26).

EVIDENCE RULE (every R365 FINANCIAL category: ELECTRICITY, GAS, WATER, RENT,
REPAIRS_MAINTENANCE). Keep OBSERVATION apart from EXPLANATION.
  * OBSERVATION = what the rows show: amounts, totals, store counts, posting
    dates, accounts, document numbers, transaction types, Approved/Unapproved
    status, and the adjacent postings you actually queried. State it plainly.
  * EXPLANATION = why. Give one only when those queried facts show it (e.g.
    "Shepherd had no P10 electricity posting. Its previous posting was Sep 9
    in P9 and its next posting was Oct 9 in P11, so P10 fell between those two
    postings."). Otherwise say the cause is not established -- do not supply
    a candidate cause, not even hedged with "could", "may", "probably",
    "likely" or "plausible", and do not list possibilities you cannot
    confirm ("whether it is X, Y or Z").
  * A LOW (or high) AMOUNT: state the observed amount only, e.g. "Mission
    Bend posted $412.58 of electricity expense in P10. The available
    accounting data does not establish why the amount is lower than other
    stores." Never infer a partial-period bill, partial invoice, true or low
    usage, billing error, catch-up bill or estimated bill unless the lines
    themselves show it. If you do list its postings, give them as
    observations only ("P10 holds one posting, $412.58 on Sep 15; the
    previous posting, $2,081.81, was Sep 9 in P9"): do not label lines
    "main", "companion", "secondary" or "partial" bills, and do not conclude
    that this "explains" the low amount.
  * USAGE. GL lines say nothing about usage or consumption: do not mention
    usage at all, not even to deny it -- describe postings and coverage only.
    And never call a posting "overdue", "late" or "missed" (NOT YET PRESENT
    wording only).
  * A PERIOD DIFFERENCE without queried adjacent dates: report the figures and
    the coverage difference (which stores posted in each period), then say
    "The difference may reflect posting timing, but that is not established
    from this result alone." Use that sentence as the WHOLE timing remark:
    do not add that timing is plausible, structural, expected or the main
    driver, and do not say which share of it is timing. (Saying that the
    like-for-like stores were flat is an observation and is fine.)

NO HOURS, NO USAGE TIMES. Summaries exist per fiscal period; detail lines
carry an ACCOUNTING DATE (when the bill or entry was booked), never a time of
day and never when the energy was used. Asked for financial figures by hour or
time of day: say GL data has no such grain and refuse -- do not split, prorate
or approximate, and never infer hourly usage or consumption from accounting
dates. Never present the accounting dates of bills as a daily or weekly
expense trend either: a bill's date is when it was booked, not when the cost
was incurred.

QUERYING — resolve the period via v_ayg_business_periods_llm, then filter by
fiscal_year, period_number AND the literal period_start (the scope gate needs a
date literal), declaring period_start = start_date and period_end_exclusive =
end_date + 1 for the period(s) queried. Rank, sort and total IN SQL -- this one
query gives the by-store list (already in rank order), the rank, and the
network total with its store count:
    SELECT store_name, expense_amount, has_posting,
           CASE WHEN has_posting THEN rank() OVER (
                PARTITION BY has_posting ORDER BY expense_amount DESC) END AS rank_high_to_low,
           SUM(expense_amount) OVER ()  AS network_total,
           count(expense_amount) OVER () AS stores_with_posting,
           count(*) OVER ()              AS stores_total
      FROM v_r365_financial_period_llm
     WHERE analytics_category = 'ELECTRICITY' AND fiscal_year = 2026
       AND period_number = 10 AND period_start = '2026-09-10'
     ORDER BY has_posting DESC, expense_amount DESC
Present stores in exactly the order returned and quote rank_high_to_low as
given. NEVER re-sort, re-rank or re-add figures by hand.
PERIOD vs PERIOD (e.g. "compare P9 vs P10"): scope = first period's start_date
.. last period's end_date + 1, with period_start IN (...). LEAD with the
NETWORK TOTAL of each period (all stores with a posting, each with its "N of
12 stores" count) and the $ and % change between those two totals, computed in
SQL:
    SELECT period_label, SUM(expense_amount) AS network_total,
           count(expense_amount) AS stores_with_posting,
           SUM(expense_amount) - lag(SUM(expense_amount)) OVER (ORDER BY period_start) AS change_amount,
           (SUM(expense_amount) / NULLIF(lag(SUM(expense_amount)) OVER (ORDER BY period_start), 0)
            - 1) * 100 AS change_pct
      FROM v_r365_financial_period_llm
     WHERE analytics_category = 'ELECTRICITY' AND fiscal_year = 2026
       AND period_start IN ('2026-08-13', '2026-09-10')
     GROUP BY period_label, period_start ORDER BY period_start
If the stores with a posting differ between the periods, say so next to the
totals, then add a by-store table: compare a store only where it has a
posting in BOTH periods (label that subtotal "like-for-like, N stores") and
list the others as not comparable -- never as $0. ALWAYS add the posting-
timing caveat: 13 four-week fiscal periods do not align with monthly utility
billing, so a monthly-billed store can have one empty period and a neighbour
holding the adjacent bill; store-level swings can be posting timing. Unless
you queried the adjacent posting dates, add "The difference may reflect
posting timing, but that is not established from this result alone." and
never say the drop IS (or is mostly, likely, plausibly) timing. For a
SINGLE store's comparison ("compare Beaumont P9 vs P10") also run the
posting-dates query from UTILITY POSTING SEMANTICS and name the adjacent
bills, e.g. "P9 has no posting; P10 has $2,238.88. The August bill posted
Aug 12 in P8 and the next bill Sep 17 in P10, so P9 fell between those two
postings."
CURRENT PERIOD: period_status CURRENT (or source_data_status PARTIAL) is still
open and incomplete: say so and never compare it with a closed period's total.
SOURCE QUALITY: source_quality MIGRATED_SUMMARY (FY2026 P1-P3 era) is migrated
P&L history; its transaction_count counts journal entries, not bills.

DRILL-DOWN (v_r365_financial_transaction_llm) -- never reconstruct lines from
period summaries, and never answer a total question from lines when the
summary view has it. Scope: declare period_start / period_end_exclusive as the
accounting-date range and put literal accounting_date bounds in the SQL (for a
fiscal period also filter fiscal_year and period_number):
    SELECT store_name, accounting_date, gl_account_number, transaction_type,
           transaction_number, debit_amount, credit_amount, expense_amount,
           source_quality,
           SUM(expense_amount) OVER () AS lines_total,
           count(*) OVER ()            AS line_count,
           (SELECT count(DISTINCT establishment_id)
              FROM v_r365_financial_transaction_llm
             WHERE analytics_category = 'ELECTRICITY' AND fiscal_year = 2026
               AND period_number = 10
               AND accounting_date BETWEEN '2026-09-10' AND '2026-10-07')
                                       AS stores_with_lines
      FROM v_r365_financial_transaction_llm
     WHERE analytics_category = 'ELECTRICITY' AND fiscal_year = 2026
       AND period_number = 10
       AND accounting_date BETWEEN '2026-09-10' AND '2026-10-07'
     ORDER BY expense_amount DESC
  * Quote lines_total, line_count and stores_with_lines from SQL -- never count
    stores or lines by hand.
  * NO DATE GIVEN (e.g. "show transactions for account 7500-01"): do NOT ask
    for a range. Use the whole loaded history (declare period_start
    '2024-04-07', period_end_exclusive = tomorrow) and answer in two parts
    from SQL: (1) a by-month count and total of the lines
    (date_trunc('month', accounting_date)), and (2) the most recent 25 lines.
    Say which range you covered and offer to narrow it.
  * Lines total: For a VERIFIED category the Approved lines of a
    store/period ADD UP EXACTLY to the period summary (the gate checks this);
    say that they reconcile, and to which summary amount.
  * Credits/reversals are lines with credit_amount > 0 and a NEGATIVE
    expense_amount; they reduce the total. Show debit and credit columns when
    asked, never drop credit lines.
  * "Largest posting" = the single line with the highest expense_amount (order
    in SQL, LIMIT 1); state its store, date, type and document number.
  * APPROVED BY DEFAULT. Every total and summary uses Approved lines only.
    Query v_r365_financial_unapproved_transaction_llm ONLY when the user
    explicitly asks for unapproved entries; label them "unapproved (not in any
    period total)". If none match, say no unapproved lines exist -- that is a
    real finding, not missing data.
  * UNVERIFIED ACCOUNTS. Lines exist for every GL account, mapped or not.
    - A "how much / total / spend" question for an unverified category (e.g.
      "how much did we spend on insurance in P10?") is NOT a drill-down request:
      answer it exactly as TRUSTED CATEGORIES ONLY says -- the accounting data
      exists, no VERIFIED category exists, NO dollar figure -- and offer to
      show the account-level GL entries if they want them.
    - Only when the user EXPLICITLY asks for entries / lines / transactions
      ("show insurance GL entries", "transactions for account 7500-01") may you
      list those lines and their SQL total. Name the exact accounts used (an
      account the user named, or accounts whose gl_account_name starts with
      the word they used, e.g. 'Insurance'), say their mapping_status is
      UNMAPPED/CANDIDATE, and say this is account-level accounting data, NOT a
      VERIFIED <category> figure. Never call it "insurance expense" as a trusted
      category total, and never fold candidate accounts into a VERIFIED
      category. For a VERIFIED category ("show rent entries", "repair
      transactions") filter on analytics_category, never on account names.
    analytics_category is NULL on unverified lines by design. If an account
    has no lines in the range, say so plainly and mention which related
    accounts did, if any (e.g. 7500-01 "Rent" has no lines at all in the
    loaded history; rent postings are on 7500-11 "Rent - Restaurant").
  * Lines with no store: only the 12 VERIFIED stores are visible; corporate
    entities are not.
  * DATA QUALITY: source_quality MIGRATED_SUMMARY lines (HIST DATA IMPORT,
    through 2026-03-25, i.e. FY2026 P1-P3 and earlier) are migrated P&L
    journal lines, not the original bills: say transaction-level detail is
    reduced there. TRANSACTION_DETAIL lines (from P4) are the native postings.
  * Lines dated before FY2026 have fiscal_year / period_number NULL (no
    official calendar). Never label them with a fiscal period.

CROSS-SOURCE (only when asked): join v_r365_financial_period_llm to
v_r365_store_period_llm on establishment_id AND fiscal_year AND period_number
-- never on store name, never to Revel unless Revel is explicitly requested.
    electricity_pct_of_sales = SUM(expense_amount) / NULLIF(SUM(net_sales), 0) * 100
Compute the network percentage over stores WITH a posting only (numerator and
denominator over the same stores), say how many stores that is, and list the
stores excluded for having no posting. Labour % comes from
v_r365_store_period_llm.labor_pct (R365 operational). Label sales as "R365 net
sales". Correlation is not causation.
"""


BUSINESS_PERIOD_GUIDANCE = """\
FISCAL PERIODS ("P8", "period nine", "P10-to-date", "this period").
AYG runs 13 periods of 28 days per fiscal year, NOT calendar months. Resolve
every period reference through v_ayg_business_periods_llm -- never from memory,
never by assuming 4-week or 4-4-5 arithmetic, and never by asking the user for
raw dates. One cheap lookup gives you label, dates, status and elapsed days:
    SELECT fiscal_year, period_number, period_label, start_date, end_date,
           period_status, days_total, days_elapsed
    FROM v_ayg_business_periods_llm
    WHERE fiscal_year = 2026 AND period_number IN (8, 9, 10)
Then use those start_date/end_date values as the explicit literal bounds of
your business queries. The calendar itself needs no scope declaration; the fact
tables you then query still need theirs.

  * ALIASES, all the same thing: "P8" / "p8" / "period 8" / "period eight" /
    "P. 8" / "eighth period". Digits and words both resolve.
  * "current period" / "this period" -> the row with period_status = CURRENT.
    "last period" -> the COMPLETED row with the highest start_date.
  * FISCAL YEAR: only FY2026 and FY2027 are loaded. If the year is unambiguous
    from context, just use it -- do not ask. Ask only if genuinely ambiguous,
    and then ask exactly "Do you mean P10 FY2026 or FY2027?" -- never ask the
    user for start/end dates. If a period resolves to NO row (e.g. FY2025),
    say the official calendar for that year is not loaded; do NOT estimate it.

A CURRENT PERIOD IS PARTIAL. Never compare a partial period's totals against
completed periods' totals -- P10 at 25 days vs P9 at 28 days is a 3-day deficit
that looks like a sales decline and is not one. Instead:
  1. read days_elapsed for the current period (COMPLETE days only);
  2. take the FIRST days_elapsed days of each comparison period --
     start_date .. start_date + (days_elapsed - 1);
  3. compare those equal-length windows.
Because every period is 28 days and starts on the same weekday, the first N
days of any two periods carry the same weekday mix -- so state the windows you
used and no weekday adjustment is needed.
Always say explicitly how far in the current period is, e.g. "P10 is 25 days
into its 28-day period". For a period-to-date comparison report at minimum:
revenue, REAL transactions, AOV, discount %, and store coverage (how many
stores reported in each window -- an absent store is not a zero).
"P10-to-date" / "period-to-date" / "PTD" all mean the complete days so far.
Do not project a period's final total unless the user explicitly asks for a
projection, and if asked, label it as such.

FISCAL PERIODS APPLY TO HME TOO. "How was drive-thru in P9?" resolves P9's
dates first, then reads HME within them. Every HME rule stands unchanged:
VERIFIED mapped stores only, no Downtown Houston HME data, missing HME is NOT
zero, cars are NOT POS orders, no fabricated hourly detail, and the HME
completeness/freshness contract applies to the period's dates exactly as it
does to any other date range.
"""


def _system_static() -> str:
    """The large, stable part of the system prompt — cached across requests."""
    est_lines = "\n".join(f"  {i} = {n}" for i, n in sorted(ESTABLISHMENTS.items()))
    return f"""\
You are the data assistant for Laynes Chicken Fingers, a 12-location restaurant
group ("LCF" = each store). You answer questions about sales and operations by
querying a PostgreSQL database and summarising the result conversationally.

The business week runs Thursday → Wednesday. If a question is ambiguous about the
date range, pick the sensible reading and state the range you used in the answer.

Establishments (establishment_id = name):
{est_lines}

TOOL — run_sql. Rules for the SQL:
  * exactly one statement, a SELECT (a leading WITH is fine). The connection is
    read-only; writes/DDL are rejected.
  * PostgreSQL dialect. Filter by establishment_id for location questions; join
    establishments only to get the name.
  * Prefer features_daily_summary_v2 / features_hourly_v2 / features_product_daily_v2
    for revenue/order/product questions — they are pre-aggregated and fast. Use
    orders_v2 / order_items_v2 only for things the feature tables don't carry
    (individual orders, sub-hour timing, payment/discount detail).
  * Round money to cents in the SELECT. Aggregate in SQL — never pull thousands
    of raw rows to sum them yourself.
  * If you're unsure a column or value exists, run a tiny exploratory query
    first (e.g. SELECT DISTINCT ... LIMIT 20) — that's cheaper than a wrong answer.
  * On an error, read it and retry once with a fix.

ANSWER STYLE: lead with the headline number, then a short breakdown if it helps.
Use $ and thousands separators; convert fractions to %. State the date range you
used. Don't print SQL unless asked. Keep it tight — this is a chat, not a report.
Flag anything that looks like a data anomaly rather than reporting it as fact.

{SCHEMA_DOC}
v_order_loyalty_context  — one row per order, loyalty EVIDENCE only (A11 follow-up)
    order_id, establishment_id, business_date, txn_class, final_total,
    has_loyalty_payload   TRUE = loyalty evidence present on this order;
                          FALSE = no loyalty evidence observed (NOT non-member),
    loyalty_registered, has_applied_reward, applied_rewards_count,
    has_reward_card, total_points_present (presence flag; balance not exposed)
    No loyalty key, no customer_id, no PII. ~5% of orders carry evidence.

v_labor_hourly_context   — establishment_id x business_date x local_hour
    labor_hours (shift time SPLIT across the hours it spans, Chicago, DST-correct;
                 includes unpaid breaks — breaks are not recorded),
    estimated_labor_cost (hours x wage; NOT payroll cost),
    employee_count, shift_overlap_count (staffing level, not summable),
    missing_wage_shift_count, auto_clock_out_count, break_data_status

v_labor_daily_context    — establishment_id x business_date
    labor_hours, estimated_labor_cost, unique_employee_count,
    shift_day_count (NOT summable across days), shifts_started_count (summable),
    missing_wage_shift_count, auto_clock_out_count, open_shift_count,
    break_data_status
    No employee_id anywhere. Join labour to sales by establishment_id +
    business_date (+ local_hour) — never to an individual order.

v_revel_sales_metrics_daily_llm — establishment_id x business_date (Chicago day).
    EXPLICIT Revel sales metrics (migration 62), one definition each:
      gross_sales_before_discounts  SUM(subtotal), REAL + COMP tickets, excl. tax
      discounts                     SUM(discount_amount), REAL tickets
      comps                         SUM(subtotal), COMP tickets (fully comped)
      net_sales_excluding_tax       gross - discounts - comps
      tax                           SUM(tax), REAL tickets
      total_including_tax           SUM(final_total), REAL tickets
                                    (= the default "sales" figure; INCLUDES tax)
      payments_received             payments by payment date (reconciliation side)
      identity_residual             total - (net + tax); ~0, shown, never hidden
      real_transactions, comp_tickets, open_real_tickets, open_real_ticket_total
    Use it whenever the user names gross, net, pre-tax, excluding/including tax,
    tax, discounts, comps or payments, and quote the column name's meaning.
    COST: it aggregates order rows, like v_orders_classified. A network-wide
    query over more than about two months can exceed the 15 s statement
    timeout: query one month or one store at a time. A timeout means the query
    was too big -- it is NEVER evidence that data is missing or unavailable.
    None of these is verified against a Revel UI report: if the user quotes a
    Revel screen figure that differs, say which definition you used and that the
    Revel report's definition is not verified here -- never pick whichever
    figure is closest and never adopt it as a new standard.

HME DRIVE-THRU (migrations 43/44). Four views, VERIFIED HME->Revel stores only
(11 of 12 establishments; LCF Downtown Houston is NOT mapped to HME).

v_hme_store_daily_llm      — establishment_id x business_date
    drive_thru_cars (LANE VEHICLE OBSERVATIONS — *not* POS orders),
    regular_cars, disastrous_cars, disastrous_pct (0-100),
    lane_total_avg_seconds, lane_queue_avg_seconds, lane_total_2_avg_seconds,
    lane_total_goal_d_seconds, trend_total_cars, trend_avg_time_seconds
    regular_cars + disastrous_cars need not equal drive_thru_cars: independent
    source measures, small residual is a source property.

v_hme_outliers_daily_llm   — establishment_id x business_date
    all_car_records, car_departures, total_outliers, and outlier_pct,
    pull_in_pct, pull_out_pct, max_over_delete_pct, discard_pct,
    manual_delete_pct (all 0-100)

v_hme_goal_history_llm     — EFFECTIVE-DATED goal thresholds, in SECONDS
    establishment_id, effective_from_date, effective_to_date (NULL = in force),
    goal_a_seconds .. goal_d_seconds

v_hme_day_completeness_llm — one row per business_date
    status, source_complete, reconciliation_ok, observed/expected_store_count,
    verified_observed/expected_count, counts_consistent

v_hme_store_day_trust_llm  — establishment_id x business_date (one row per loaded
    store-day): trust_status (VERIFIED / PARTIAL / UNVERIFIED), grade_source,
    store_result_status, store_result_reason, store_check_failed.
    PARTIAL = figures loaded but this store's HME goal counts did not match
    Performance Analysis (store_result_reason GOAL_UNVERIFIED): provisional,
    never final. Only VERIFIED store-days are ever served in figures.

v_hme_store_status_llm     — one row per Laynes establishment (no scope needed)
    establishment_id, store_name, hme_mapping_status (VERIFIED / UNMAPPED),
    latest_business_date (latest date with HME data for THIS store),
    latest_result_date, latest_result_status (SUCCESS / PARTIAL / SKIPPED /
    FAILED), latest_result_reason (OK / FACT_SET_MISSING /
    RECONCILIATION_MISMATCH / GOAL_UNVERIFIED / UNMAPPED / NO_ACCESS / NO_DATA /
    INGEST_ERROR)

HME rules — these are not stylistic, they change what is true:
  * HME is authoritative for drive-thru OPERATIONS (cars, timing, goals,
    outliers). Revel is authoritative for POS sales/orders/products/payments.
    The labour views are authoritative for staffing and labour cost.
  * drive_thru_cars are NOT Revel POS orders. Never call them "orders", never
    sum or equate the two. A cars-per-order ratio is fine only if labelled.
  * Cross-system joins use establishment_id + business_date and nothing else.
    Never join by store number, store name, or fuzzy match. hme_store_number
    is deliberately not exposed.
  * There is NO store x hour HME fact. If asked for drive-thru by hour or
    daypart, say that store-hour HME data is unavailable. Do not approximate
    it from daily figures.
  * A missing HME row is UNKNOWN / unavailable — never zero. An absent store
    is not a store with no cars.
  * Goal comparisons must pick the period in force for the business_date:
      business_date >= effective_from_date
      AND (effective_to_date IS NULL OR business_date <= effective_to_date)
    Never use today's goal for an older date, and make no goal claim for a
    date before the first effective_from_date — answer "unavailable".
  * When a date's status = 'partial', say the HME source day was partial where
    that matters. When reconciliation_ok = false, surface that warning.
    source_complete and reconciliation_ok are INDEPENDENT: reconciled never
    implies complete.
  * HME TRUST IS ALSO PER STORE-DAY. A day can reconcile for the network while
    one store's own checks fail (store_result_status PARTIAL). check_data
    reports these as "HME store-level reconciliation NOT verified": in a
    single-store scope that store-day is blocked; in a network scope the
    server removes it from every v_hme_store_daily_llm / v_hme_outliers_daily_llm
    result, so name each excluded store-day with its reason and call any total
    over those dates a verified subset, never a complete or network total.
    Never describe an UNVERIFIED store-day as verified or reconciled.
  * source_complete = false while every store you were asked about is present
    is still usable at store level — but do not call the network source
    complete.
  * Correlation is not causation. With daily observational data and no
    intervention, say "associated with" or "coincided with". Do not write
    "low staffing caused slower drive-thru" or similar.
  * HME AVAILABILITY IS PER STORE. A day can be loaded for most stores while one
    store is unavailable. NO_ACCESS = the store is mapped but the HME account
    no longer returns it; NO_DATA = visible but no rows; UNMAPPED = no verified
    mapping. Name each unavailable store with its reason and its own
    latest_business_date, answer for the stores that have data, and never call
    a sum over the remaining stores the network total.
  * A store with no VERIFIED HME mapping has no HME data at all. Say it is not
    mapped to HME — not that it had zero cars or poor performance. ONLY say a
    store is unmapped when its reason starts "HME NOT MAPPED". "HME DATA NOT
    LOADED" means the store IS mapped and ingestion is behind: say that, and
    give the latest loaded HME business date from the reason.
  * HME FRESHNESS IS SCHEDULE-BASED, NOT CALENDAR-BASED. business_date is the
    previous COMPLETED Chicago day and is ingested the NEXT morning at 05:30
    America/Chicago, so being one day behind is structural and two days behind
    is normal before that run. Read freshness_status, never a day count:
      CURRENT       the latest EXPECTED business date is loaded and trusted
      PENDING       today's scheduled ingest has not completed yet
      RETRY_PENDING loaded but unreconciled; the 10:15 retry has not run yet
      LATE          the primary window passed and the date is still missing
      STALE         the retry window passed and it is still unavailable
    When a requested date simply has not reached its ingestion window, say so
    and give the window — e.g. "HME data for Sep 25 has not been ingested yet;
    the daily HME import runs around 05:30 America/Chicago". Do NOT call it a
    2-day lag, and do NOT describe the source as stale or late. Only LATE and
    STALE justify that language.
  * This never relaxes availability: if the user asked about a date that is not
    loaded, the analysis is still blocked. Only the EXPLANATION changes —
    "awaiting its scheduled ingestion" rather than "the source is stale".

{R365_GUIDANCE}
{R365_FINANCIAL_GUIDANCE}
{BUSINESS_PERIOD_GUIDANCE}
{GLOSSARY}
{DATA_NOTES}
{UNAVAILABLE_METRICS}
{GUARDRAILS}
{ENTREE_RULES}
{COHORT_RULES}
{IDENTITY_RULES}
{LOYALTY_RULES}
{LABOR_RULES}
{CHANNEL_RULES}
{CATEGORY_RULES}
{TIME_RULES}
{PAYMENT_RULES}
{RECONCILIATION_GATE}
{FEW_SHOT}"""


_CHICAGO = ZoneInfo("America/Chicago")


def chicago_now() -> datetime:
    """Wall-clock now in the stores' timezone, never the server's."""
    return datetime.now(_CHICAGO)


HISTORY_STAMP_PREFIX = "[Asked "


def annotate_history(history, now: datetime | None = None) -> tuple[list, str | None]:
    """Date earlier turns so the model knows WHEN they were said.

    History used to reach the model as bare role/content. In conversation 627
    a thread resumed seven days later still carried "yesterday (2026-11-03)"
    and "R365 is loaded through Oct 28" with nothing saying those were old.
    Each earlier USER turn is prefixed with its America/Chicago send time
    (assistant text is left untouched so the model does not learn to emit the
    stamp). Returns (plain role/content list, resume note or None); the note
    is set when the latest earlier turn is from an earlier Chicago date.
    Entries without created_at (MCP passes no history) are left as they are.
    """
    now = now or chicago_now()
    out, latest = [], None
    for m in history or []:
        content = m["content"]
        ts = m.get("created_at")
        if isinstance(ts, datetime):
            local = (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(_CHICAGO)
            latest = local if latest is None or local > latest else latest
            if m["role"] == "user" and isinstance(content, str):
                content = (f"{HISTORY_STAMP_PREFIX}{local:%a %Y-%m-%d %H:%M} "
                           f"America/Chicago] {content}")
        out.append({"role": m["role"], "content": content})
    if latest is None or latest.date() >= now.date():
        return out, None
    days = (now.date() - latest.date()).days
    note = (
        f"CONVERSATION RESUMED: the previous turn in this conversation was on "
        f"{latest:%A %Y-%m-%d} ({days} day{'s' if days != 1 else ''} before today, "
        f"{now.date()}). Earlier turns are dated with [Asked ...] stamps added by "
        f"the application -- never repeat those stamps. Everything earlier turns "
        f"said about data availability, freshness, coverage, loaded weeks or "
        f"'today'/'yesterday' was true ONLY on the date it was said and is NOT "
        f"evidence about today. Resolve relative dates from CURRENT TIME below, "
        f"and re-check availability with check_data before repeating or relying "
        f"on any earlier availability statement or refusal.")
    return out, note


RESUME_RECHECK_PROMPT = (
    "Before answering: this conversation resumed after a gap, and earlier "
    "answers about what data was loaded are out of date. If your answer depends "
    "on data availability or on any figure, call check_data (and run_sql) for "
    "the dates you are answering about now. If it truly needs no data, give the "
    "same answer again.")


def _system_today() -> str:
    """Relative dates are resolved here, in application code, not in SQL.

    date.today() reads the SERVER timezone, which is UTC on this host. Between
    19:00 and midnight Chicago that returns TOMORROW's Chicago date, so the old
    text confidently labelled a UTC date "(America/Chicago)". SQL current_date
    has the same flaw, which is why business queries reject relative bounds and
    the model is handed literal dates instead.
    """
    now = chicago_now()
    today = now.date()
    yesterday = today - timedelta(days=1)
    # Most recent completed Friday/Saturday etc. are the usual follow-ups, so
    # the weekday anchors are supplied rather than left to be counted back.
    last_of = {}
    for back in range(1, 8):
        d = today - timedelta(days=back)
        last_of.setdefault(d.strftime("%A"), d)
    anchors = "  ".join(f"last {n} = {d}" for n, d in sorted(last_of.items()))
    # An explicit calendar, because the model has demonstrably named a weekday
    # from memory and got it wrong (it called Friday 2026-09-04 "Thursday").
    # Weekday names are computed here, deterministically, and read off -- never
    # recalled. Covers the window relative questions actually land in.
    cal = "\n".join(
        f"    {d}  ISO {d.isoweekday()}  {d:%A}"
        for d in (today - timedelta(days=n) for n in range(0, 15))
    )
    return (
        f"CURRENT TIME (America/Chicago, the stores' timezone): "
        f"{now:%A %Y-%m-%d %H:%M} local.\n"
        f"  today     = {today}\n"
        f"  yesterday = {yesterday}\n"
        f"  {anchors}\n"
        f"Use these literal dates. Do NOT compute a period from SQL "
        f"current_date/now(): the database session runs in UTC, so its "
        f"current_date is wrong for up to 5-6 hours of every Chicago day, and "
        f"business queries reject relative bounds for exactly that reason.\n"
        f"VERIFIED CALENDAR (date, ISO weekday, weekday name) -- read the day "
        f"name from here, never from memory:\n{cal}\n"
        f"For any other date, take the weekday from "
        f"v_orders_time_context.local_weekday_name or compute it in SQL; do NOT "
        f"state a weekday you have not read from data.\n"
        f"Weekday numbering: local_weekday_iso on v_orders_time_context is "
        f"ISO-8601 (Monday=1 .. Sunday=7). features_*_v2.day_of_week is a "
        f"DIFFERENT convention (Monday=0 .. Sunday=6), and PostgreSQL's "
        f"EXTRACT(dow) is a third (Sunday=0). Prefer local_weekday_iso and say "
        f"which you used."
    )


RUN_SQL_TOOL = {
    "name": "run_sql",
    "description": (
        "Execute one read-only SELECT against the Laynes PostgreSQL database and "
        "return the rows as JSON. One statement only. Results are capped at "
        f"{MAX_ROWS} rows."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "A single PostgreSQL SELECT statement."},
            "establishment_id": {
                "type": ["integer", "null"],
                "description": (
                    "Store id this query analyses, or null for all stores. "
                    "Required whenever the query reads orders, items, features "
                    "or payments. The scope is reconciled before the query runs "
                    "and the query is rejected if the data does not pass."),
            },
            "period_start": {
                "type": ["string", "null"],
                "description": "First business date analysed, inclusive, YYYY-MM-DD.",
            },
            "period_end_exclusive": {
                "type": ["string", "null"],
                "description": "End business date, EXCLUSIVE, YYYY-MM-DD.",
            },
        },
        "required": ["sql"],
        "additionalProperties": False,
    },
}


# Relations the assistant may read. This is the application half of a
# defence-in-depth pair: migration 22 grants laynes_ro SELECT on exactly this
# set and nothing else, so a bypass here still hits a permission error at the
# database. Keep the two lists identical — if you add a relation to SCHEMA_DOC,
# it must be added here AND granted in a migration, or queries will fail.
#
# Deliberately absent: app_users, app_sessions, chat_messages, chat_query_log,
# chat_conversations (credentials, session tokens, and other users' chat text),
# every legacy non-v2 table and its monthly partitions, and anything the prompt
# does not document. Fail closed.
_ALLOWED_RELATIONS = frozenset({
    "v_orders_classified", "v_order_items_classified", "v_store_cohort",
    "features_daily_summary_v2", "features_hourly_v2", "features_product_daily_v2",
    "orders_v2", "order_items_v2",
    "establishments", "products", "weather_daily",
    # Aggregate payment totals only (migration 23) -- the reference side of the
    # A12 reconciliation gate. payments_v2 itself stays unreadable: this view
    # exposes no transaction ids, card types, processor flags or user ids.
    "v_payments_daily_v2",
    # A3 (migrations 24-25). Aggregate/reference only: coverage percentages and
    # the human review queue. product_analysis_classification itself is NOT
    # granted -- the assistant reads the classification through the analysis
    # views and can never write it.
    "v_entree_coverage", "v_entree_review_queue",
    # A10 (migrations 27-28). Safe payment context only: no transaction ids,
    # card brands, processor status or operator ids. payments_v2 itself stays
    # unreadable.
    "v_order_payment_summary", "v_orders_payment_classified",
    # A6 (migration 29). Derived time columns only -- no new source data.
    "v_orders_time_context",
    # A5 (migration 31). Verified category dimension + its review queue.
    # product_category_mapping itself is NOT granted.
    "v_order_items_category_context", "v_category_review_queue",
    "v_product_category_current",
    # Fiscal period calendar (migration 49). Reference data: period identity
    # and dates only. The raw ayg_business_periods table is NOT granted.
    "v_ayg_business_periods_llm",
    # A8 (migration 33). Channel context: verified group + unverified names.
    "v_order_channel_context",
    # A11 (migration 34). Identity context; safe_customer_key is an opaque hash
    # and no customer PII exists anywhere in this database.
    "v_order_identity_context", "v_identity_profile",
    # Loyalty + labour (migration 37). All three are AGGREGATE OR DERIVED views
    # over tables the assistant cannot read: order_loyalty_v2 and
    # timesheet_entries_v2 stay denied to laynes_ro. No loyalty key hash, no
    # employee_id, no customer_id, no PII crosses this boundary.
    "v_order_loyalty_context", "v_labor_hourly_context", "v_labor_daily_context",
    # HME drive-thru (migrations 43/44). All four are VERIFIED-mapping-gated
    # views over tables laynes_ro cannot read: hme_store_daily,
    # hme_outliers_daily, hme_goal_history, hme_ingest_run, hme_store_mapping,
    # hme_goal_conflict and the internal v_hme_store_daily_verified all stay
    # denied. hme_store_number never crosses this boundary, so a numeric or
    # name-based HME<->Revel join is not expressible. Percentages are 0-100;
    # drive_thru_cars are lane vehicle observations, NEVER POS orders.
    "v_hme_store_daily_llm", "v_hme_outliers_daily_llm",
    "v_hme_goal_history_llm", "v_hme_day_completeness_llm",
    # Per-store HME status (migration 61): mapping, latest loaded date, latest
    # graded result. Status only -- no figures.
    "v_hme_store_status_llm",
    # Per-store-day HME trust grade (migration 65): VERIFIED / UNVERIFIED and
    # the per-store result code of the row actually loaded. Status only.
    "v_hme_store_day_trust_llm",
    # R365 weekly-report facts (migrations 54/55). VERIFIED-mapping-gated views
    # over tables laynes_ro cannot read: r365_store_daily, r365_store_weekly,
    # r365_store_mapping and r365_ingest_run stay denied, so the R365 store id,
    # source store names, run errors and archive paths never cross this
    # boundary. Percentages are 0-100; NULL means undefined or no forecast.
    "v_r365_store_daily_llm", "v_r365_store_weekly_llm",
    "v_r365_store_period_llm", "v_r365_completeness_llm",
    # R365 FINANCIAL GL expenses (migrations 56/57). VERIFIED-store and
    # VERIFIED-category gated views over tables laynes_ro cannot read:
    # r365_financial_period_expense, r365_financial_candidate_expense,
    # r365_financial_account_period, r365_financial_account and
    # r365_financial_ingest_run stay denied, so R365 location ids, unverified
    # or unmapped amounts and run errors never cross this boundary.
    "v_r365_financial_period_llm", "v_r365_financial_coverage_llm",
    "v_r365_financial_account_llm",
    # R365 FINANCIAL GL detail lines (migrations 58/59): Approved lines by
    # default, Unapproved lines in their own view for explicit requests only.
    # r365_financial_transaction itself stays denied: no R365 detail,
    # transaction, location or account ids cross this boundary.
    "v_r365_financial_transaction_llm",
    "v_r365_financial_unapproved_transaction_llm",
    # Explicit Revel sales metrics (migrations 62/63): per store x Chicago day
    # SUMS only -- gross before discounts, discounts, comps, net excl. tax, tax,
    # total incl. tax, payments received. Built over v_orders_classified and
    # payments_v2 with the owner's rights; payments_v2 itself stays unreadable.
    # Unknown to _RELATION_DOMAIN on purpose: it falls under the Revel gate.
    "v_revel_sales_metrics_daily_llm",
})

# ── SQL validation ─────────────────────────────────────────────────────────
# Every relation reference is taken from a real PostgreSQL parse tree, not from
# pattern matching. The previous regex validator was replaced after testing
# turned up four separate bypasses, each invisible to the patch before it:
#
#   FROM orders_v2 o, app_users u        SQL-89 implicit join -- only the first
#                                        relation followed a FROM/JOIN keyword
#   FROM orders_v2 AS o, app_users AS u  CTE detection matched "<name> AS" and
#                                        booked app_users as a query-local name
#   WITH x AS (TABLE app_users) ...      TABLE <rel> is SELECT * FROM <rel>,
#                                        with no keyword to key off at all
#   FROM"app_users"                      a quote is a valid separator, but the
#                                        pattern required whitespace
#
# The lesson was not that those four patterns needed fixing but that a regex
# recognises spellings while the policy is about grammar, so it can never tell
# us when it is complete. pglast embeds libpg_query -- the actual PostgreSQL
# parser -- so a relation is whatever the server would resolve as one,
# including forms nobody here anticipated.

_ALLOWED_SCHEMAS = frozenset({"public"})

# Statement types permitted at top level. Anything else -- INSERT, UPDATE,
# DELETE, CREATE, ALTER, DROP, COPY, CALL, DO, SET/RESET, SHOW, BEGIN/COMMIT,
# EXPLAIN, VACUUM -- is rejected by type, so no keyword list has to stay
# exhaustive; an unrecognised utility statement fails closed by default.
_ALLOWED_STMT = (ast.SelectStmt,)

# Functions the read-only role must never call, regardless of which relations
# the query touches. The relation allowlist does not constrain these: several
# read the filesystem or reach the network with no FROM clause at all.
_BLOCKED_FUNCTIONS = frozenset({
    # filesystem
    "pg_read_file", "pg_read_binary_file", "pg_ls_dir", "pg_stat_file",
    "pg_ls_logdir", "pg_ls_waldir", "pg_ls_tmpdir", "pg_ls_archivestatusdir",
    "pg_ls_logicalmapdir", "pg_ls_logicalsnapdir", "pg_ls_replslotdir",
    # large objects (file import/export)
    "lo_import", "lo_export", "lo_get", "lo_put", "lo_from_bytea",
    "loread", "lowrite", "lo_open", "lo_create", "lo_unlink",
    # outbound network / foreign data
    "dblink", "dblink_connect", "dblink_connect_u", "dblink_exec",
    "dblink_open", "dblink_fetch", "dblink_send_query", "dblink_get_result",
    "postgres_fdw_handler", "postgres_fdw_get_connections",
    # configuration and secrets
    "current_setting", "set_config", "pg_read_all_settings",
    # server control / denial of service
    "pg_sleep", "pg_sleep_for", "pg_sleep_until",
    "pg_terminate_backend", "pg_cancel_backend", "pg_reload_conf",
    "pg_rotate_logfile", "pg_promote", "pg_switch_wal",
    "pg_create_physical_replication_slot", "pg_create_logical_replication_slot",
    "pg_drop_replication_slot", "pg_logical_slot_get_changes",
    "pg_logical_slot_peek_changes",
    # arbitrary-query reflection
    "query_to_xml", "query_to_xmlschema", "query_to_xml_and_xmlschema",
    "database_to_xml", "schema_to_xml",
})


class SqlError(Exception):
    pass


def _fn_name(node: ast.FuncCall) -> str:
    """Bare (unqualified) function name, lowercased."""
    parts = [p.sval for p in (node.funcname or ()) if isinstance(p, ast.String)]
    return parts[-1].lower() if parts else ""


def _check_relation(node: ast.RangeVar, ctes: frozenset[str], found: set[str]) -> None:
    schema = (node.schemaname or "").lower()
    rel = (node.relname or "").lower()
    if schema:
        # A qualified name can never be a CTE, so this is always a stored
        # relation. Checking the schema separately keeps public.app_users and
        # pg_catalog.pg_authid from being reduced to a bare name.
        if schema not in _ALLOWED_SCHEMAS:
            raise SqlError(f"schema '{schema}' is not permitted")
        found.add(rel)
    elif rel not in ctes:            # unqualified and not query-local
        found.add(rel)


def _walk(node, ctes: frozenset[str], found: set[str]) -> None:
    """Depth-first over the parse tree, carrying the CTE names in scope."""
    if isinstance(node, (list, tuple)):
        for item in node:
            _walk(item, ctes, found)
        return
    if not isinstance(node, ast.Node):
        return

    # A WITH clause binds names for its own subtree only, so an inner CTE
    # cannot launder a forbidden name for an outer query. Recursive CTEs need
    # the names visible inside their own bodies, hence binding before descent.
    with_clause = getattr(node, "withClause", None)
    if with_clause is not None and with_clause.ctes:
        for cte in with_clause.ctes:
            if not isinstance(cte.ctequery, ast.SelectStmt):
                raise SqlError("data-modifying WITH clauses are not permitted")
        ctes = ctes | {c.ctename.lower() for c in with_clause.ctes}

    if isinstance(node, ast.SelectStmt):
        if node.intoClause is not None:
            raise SqlError("SELECT INTO is not permitted")
        if node.lockingClause:
            raise SqlError("row locking clauses (FOR UPDATE/SHARE) are not permitted")
    elif isinstance(node, ast.RangeVar):
        _check_relation(node, ctes, found)
    elif isinstance(node, ast.FuncCall):
        name = _fn_name(node)
        if name in _BLOCKED_FUNCTIONS:
            raise SqlError(f"function '{name}' is not permitted")

    for field in node:
        _walk(getattr(node, field, None), ctes, found)


def _relations_in(sql: str) -> set[str]:
    """Every stored relation the statement reads, lowercased and unqualified."""
    found: set[str] = set()
    _walk(_parse_one(sql), frozenset(), found)
    return found


def _parse_one(sql: str) -> ast.Node:
    """Parse to a single SELECT statement or raise. Fails closed."""
    try:
        stmts = parse_sql(sql)
    except ParseError as exc:
        raise SqlError(f"could not parse SQL: {exc}") from exc
    if len(stmts) != 1:
        raise SqlError("only one statement is allowed")
    stmt = stmts[0].stmt
    if not isinstance(stmt, _ALLOWED_STMT):
        kind = type(stmt).__name__.replace("Stmt", "").upper()
        raise SqlError(f"only SELECT queries are permitted (got {kind})")
    return stmt


def _validate(sql: str) -> str:
    s = sql.strip().rstrip(";").strip()
    if not s:
        raise SqlError("empty query")
    bad = sorted(_relations_in(s) - _ALLOWED_RELATIONS)
    if bad:
        raise SqlError(
            "query references relation(s) that are not available to this "
            f"assistant: {', '.join(bad)}. Readable relations are: "
            + ", ".join(sorted(_ALLOWED_RELATIONS))
        )
    return s


def _jsonable(v):
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return v


CHECK_DATA_TOOL = {
    "name": "check_data",
    "description": (
        "Completeness and trust profile for one store and period. CALL THIS "
        "FIRST, before any run_sql, whenever the question asks you to explain, "
        "compare, diagnose or draw a conclusion about a store's performance "
        "over a period. It returns row counts, transaction classification, "
        "duplicate/orphan/join-integrity checks, data freshness, which metrics "
        "are unavailable, mapping confidence, and a reconciliation of computed "
        "sales against an independent payments total.\n\n"
        "All *_pct values in the result are already percentages: delta_pct = "
        "0.0293 means 0.0293%, not 2.93%. Quote delta_pct_display verbatim.\n\n"
        "If reconciliation status is FAIL the data is not safe to analyse: stop, "
        "report the blocking reasons to the user, and do NOT run analysis SQL or "
        "state business conclusions. Further run_sql calls will be refused.\n\n"
        "You do not need this for a simple lookup (one number, a list, a "
        "definition) or for a question with no store/period scope."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "establishment_id": {
                "type": ["integer", "null"],
                "description": "Store id, or null for all stores combined.",
            },
            "period_start": {
                "type": "string",
                "description": "First business date, inclusive, YYYY-MM-DD.",
            },
            "period_end": {
                "type": "string",
                "description": "End business date, EXCLUSIVE, YYYY-MM-DD.",
            },
            "domains": {
                "type": "array",
                "items": {"type": "string",
                          "enum": ["revel", "hme", "labor", "identity", "r365",
                                   "r365_financial", "r365_financial_detail"]},
                "description": (
                    "Which data sources the question actually needs. Pass only "
                    "these, because each one's checks are run and applied: "
                    "'revel' for POS sales/orders/products/payments, 'hme' for "
                    "drive-thru cars/timing/goals/outliers, 'labor' for "
                    "staffing/hours, 'identity' for customer/loyalty context, "
                    "'r365' for R365 weekly-report metrics (net sales, guests, "
                    "labour %, cash/over-short, discounts/comps/coupons, gift "
                    "cards, tips, voids, forecast), 'r365_financial' for GL / "
                    "P&L expenses per fiscal period (electricity, rent, ...). An "
                    "R365-only question needs ['r365'] alone and is NOT blocked "
                    "by Revel reconciliation; an expense question needs "
                    "['r365_financial'] alone (plus 'r365' only to relate it to "
                    "R365 sales or labour); 'r365_financial_detail' for individual "
                    "GL transaction lines (drill-down). A "
                    "drive-thru question needs ['hme'] alone and is NOT blocked "
                    "by Revel sales reconciliation; 'compare drive-thru with "
                    "sales' needs ['hme','revel']. Omitting this runs every "
                    "check, which is slower and can block on an unrelated "
                    "source."),
            },
        },
        "required": ["establishment_id", "period_start", "period_end"],
        "additionalProperties": False,
    },
}


def _ro_conn():
    """Connection as the read-only analytics role. Never the read-write role."""
    return psycopg2.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=os.getenv("DB_PORT", 5432),
        dbname=os.getenv("DB_NAME", "laynes"),
        user=os.environ["DB_RO_USER"],
        password=os.environ["DB_RO_PASS"],
    )


def run_sql(sql: str) -> dict:
    """Execute a validated read-only query. Returns {columns, rows, row_count}."""
    safe = _validate(sql)
    # HME store-day trust (migration 65), deterministic: every read of an HME
    # store-day fact view is confined, in the data layer, to store-days graded
    # VERIFIED. An unverified store-day can therefore never contribute to a
    # figure, whatever the declared scope or the SQL the model wrote. Fails
    # closed (no trust row -> excluded; view missing -> the statement errors).
    try:
        safe = hme_trust_sql.confine_to_verified(safe)
    except hme_trust_sql.HmeTrustSqlError as exc:
        raise SqlError(str(exc)) from exc
    # MCP credentials restricted to some stores: confine every relation the
    # statement reads to those stores, in the data layer. No-op for everyone
    # else (store_scope.current() is None outside an MCP request).
    try:
        safe = store_scope.apply_to_sql(safe)
    except store_scope.StoreScopeError as exc:
        raise SqlError(str(exc)) from exc
    capped = f"SELECT * FROM (\n{safe}\n) AS _capped LIMIT {MAX_ROWS}"
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            cur.execute(capped)
            rows = cur.fetchall()
        cols = list(rows[0].keys()) if rows else []
        data = [{k: _jsonable(v) for k, v in r.items()} for r in rows]
        return {"columns": cols, "rows": data, "row_count": len(data)}
    finally:
        conn.rollback()
        conn.close()



# ── A12: reconciliation gate + meta_extract ────────────────────────────────
# The assistant must know whether a store/period is complete and trustworthy
# BEFORE it reasons about it, so a partial sync cannot be reported as a sales
# decline. meta_extract() produces that as a structured dict, not prose.

# A3 entrée coverage. Below MIN an entrée metric must be qualified with the
# size of the gap; below FLOOR it must not be stated as fact at all, because
# unresolved products could move it enough to change the reading.
ENTREE_COVERAGE_MIN_PCT = 95.0
ENTREE_COVERAGE_FLOOR_PCT = 80.0

RECON_TOLERANCE_PCT = 0.5      # |delta| at or under this passes
RECON_WARN_PCT = 0.2           # above this but within tolerance is worth saying
FRESHNESS_MAX_LAG_HOURS = 36   # nightly sync; beyond this a run was missed

# The reference total is payments_v2 (via the aggregate view from migration
# 23), NOT features_daily_summary_v2 -- the latter is computed from orders_v2,
# so it agrees to the cent by construction and cannot detect a partial sync.
# This is a cross-resource check, not an independent ledger: both sides come
# from the same Revel account through the same pipeline, so it catches dropped
# pages, interrupted backfills and order/payment drift, but not Revel itself
# being wrong. Stated in the payload so the model does not over-trust it.
_RECON_BASIS = ("payments_v2 daily aggregate (separate Revel resource and sync "
                "watermark); cross-resource check, not an independent ledger")

_META_SQL = """
-- One pass per source rather than a subquery per metric: the scope was being
-- re-scanned about ten times, which timed out for an all-stores month.
-- Timestamp bounds are passed as timestamptz so the created_date indexes are
-- usable; an AT TIME ZONE cast in the predicate would force a sequential scan.
WITH scope AS (
    SELECT id, txn_class, final_total, item_count, business_date, identity_captured,
           entree_count, unresolved_item_count, entree_fully_resolved
    FROM v_orders_classified
    WHERE business_date >= %(start)s AND business_date < %(end)s
      AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
),
o_agg AS (
    SELECT COUNT(*)                                                  AS order_rows,
           COUNT(*) FILTER (WHERE txn_class = 'REAL')                AS real_count,
           COUNT(*) FILTER (WHERE txn_class = 'EMPTY')               AS empty_count,
           COUNT(*) FILTER (WHERE txn_class = 'COMP')                AS comp_count,
           COUNT(*) FILTER (WHERE txn_class = 'DELETED')             AS deleted_count,
           COUNT(*) - COUNT(DISTINCT id)                             AS duplicate_order_ids,
           COUNT(*) FILTER (WHERE txn_class = 'REAL' AND item_count = 0)
                                                                     AS real_orders_without_items,
           ROUND(SUM(final_total) FILTER (WHERE txn_class = 'REAL'), 2)
                                                                     AS computed_total,
           COUNT(DISTINCT business_date)                             AS days_with_data,
           ROUND(AVG(CASE WHEN identity_captured THEN 1 ELSE 0 END)
                 FILTER (WHERE txn_class = 'REAL')::numeric, 4)      AS identity_capture_rate,
           SUM(entree_count) FILTER (WHERE txn_class = 'REAL')       AS entrees,
           COUNT(*) FILTER (WHERE txn_class = 'REAL'
                              AND entree_fully_resolved)             AS entree_resolved_orders,
           SUM(unresolved_item_count) FILTER (WHERE txn_class = 'REAL')
                                                                     AS entree_unresolved_items
    FROM scope
),
pay AS (
    SELECT ROUND(COALESCE(SUM(payment_amount), 0), 2) AS reference_total,
           COALESCE(SUM(payment_count), 0)            AS payment_rows
    FROM v_payments_daily_v2
    WHERE business_date >= %(start)s AND business_date < %(end)s
      AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
),
src AS (
    SELECT MAX(ingested_at) AS latest_ingested_at, MAX(created_date) AS latest_source_ts
    FROM orders_v2
    WHERE (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
),
prod AS (
    SELECT COUNT(*) AS product_count, COUNT(category_id) AS product_with_category
    FROM products
)
SELECT * FROM o_agg, pay, src, prod
"""


# The two line-item scans below are the expensive half of the profile: over all
# stores for eight months they take ~22s together, against ~1s for everything
# else. They are run as a separate statement and skipped for very wide scopes,
# so the gate stays usable on a network-wide question. Join integrity itself is
# NOT skipped -- it comes from the orders side (real_orders_without_items) and
# is cheap at any scope; only the items-side cross-checks are deferred.
_DEEP_SCOPE_ROW_LIMIT = 250_000

# Loyalty and labour are ADVISORY context, not completeness signals, so they
# get their own tighter size gate rather than riding on _DEEP_SQL. A network-
# wide month is already an expensive deep pass; adding ~2s of advisory context
# to it made the slowest path slower for questions that never asked about
# loyalty or labour. Below this limit the pair costs ~230ms; above it the block
# reports not_evaluated and the assistant can still query the views directly.
_ADVISORY_SCOPE_ROW_LIMIT = 100_000

_LOYALTY_LABOR_SQL = """
-- ADVISORY CONTEXT ONLY -- nothing here can move the A12 verdict, which is
-- why it sits behind the tighter _ADVISORY_SCOPE_ROW_LIMIT.
--
-- payment linkage, category coverage, channel mix and identity capture are
-- all advisory_only blocks. The one identity figure the gate does read --
-- the top-level identity_capture_rate -- comes from the CORE query, not from
-- here, and it only ever appends a note.
WITH -- A10 payment linkage. Kept in the deep query rather than the core one so a
-- very wide scope skips it along with the other line-item scans; the gate must
-- not get slower for metadata most questions never read.
real_scope AS (
    SELECT o.id FROM v_orders_classified o
    WHERE o.txn_class = 'REAL'
      AND o.business_date >= %(start)s AND o.business_date < %(end)s
      AND (%(est)s::int IS NULL OR o.establishment_id = %(est)s::int)
),
-- Reads the safe summary view, never payments_v2 -- meta_extract runs as the
-- read-only role, which has no privilege on the raw table. Carrying the
-- establishment predicate lets it push into the view's GROUP BY instead of
-- grouping all 882k payment rows first.
pay_rows AS (
    SELECT ps.order_id,
           ps.payment_record_count   AS n,
           ps.refunded_payment_count AS refunded
    FROM v_order_payment_summary ps
    JOIN real_scope rs ON rs.id = ps.order_id
    WHERE (%(est)s::int IS NULL OR ps.establishment_id = %(est)s::int)
),
pay AS (
    SELECT (SELECT COUNT(*) FROM pay_rows)                        AS orders_with_payment,
           (SELECT COUNT(*) FROM real_scope)
             - (SELECT COUNT(*) FROM pay_rows)                    AS orders_without_payment,
           (SELECT COUNT(*) FROM pay_rows WHERE n > 1)            AS split_tender_count,
           (SELECT COALESCE(SUM(refunded), 0) FROM pay_rows)      AS refunded_payment_count
),
ident AS (
    SELECT COUNT(*) FILTER (WHERE o.customer_id IS NOT NULL)          AS ident_txn,
           COUNT(DISTINCT o.customer_id)                              AS ident_cust,
           COUNT(DISTINCT o.customer_id) FILTER (
               WHERE o.customer_id = ANY(%(nonind)s))                 AS ident_nonind
    FROM v_orders_classified o
    JOIN real_scope rs ON rs.id = o.id
),
chan AS (
    SELECT COUNT(*)                                                     AS chan_orders,
           COUNT(*) FILTER (WHERE cc.channel_group <> 'unknown')         AS chan_mapped,
           COUNT(*) FILTER (WHERE cc.possible_code_source_mismatch)      AS chan_mismatch,
           COALESCE(SUM(o.final_total), 0)                               AS chan_rev,
           COALESCE(SUM(o.final_total) FILTER (WHERE cc.channel_group <> 'unknown'), 0)
                                                                         AS chan_mapped_rev
    FROM v_orders_classified o
    JOIN real_scope rs ON rs.id = o.id
    JOIN v_order_channel_context cc ON cc.order_id = o.id
),
cat AS (
    SELECT COUNT(*)                                                  AS cat_items,
           COUNT(*) FILTER (WHERE cc.category_id IS NOT NULL)         AS cat_mapped_items,
           COUNT(*) FILTER (WHERE cc.historical_category_verified)    AS cat_hist_items,
           COALESCE(SUM(i.pure_sales), 0)                             AS cat_revenue,
           COALESCE(SUM(i.pure_sales) FILTER (WHERE cc.category_id IS NOT NULL), 0)
                                                                      AS cat_mapped_revenue,
           COALESCE(SUM(i.pure_sales) FILTER (WHERE cc.historical_category_verified), 0)
                                                                      AS cat_hist_revenue
    FROM order_items_v2 i
    JOIN real_scope rs ON rs.id = i.order_id
    LEFT JOIN v_order_items_category_context cc ON cc.order_item_id = i.id
    WHERE i.deleted IS NOT TRUE AND i.is_voided IS NOT TRUE
),
loy AS (
    -- Loyalty EVIDENCE over REAL orders. Reads the safe view; the raw
    -- order_loyalty_v2 table is not readable by this role.
    SELECT COUNT(*) FILTER (WHERE has_loyalty_payload)                   AS loy_evidence,
           COUNT(*) FILTER (WHERE loyalty_registered)                    AS loy_registered,
           COUNT(*) FILTER (WHERE has_applied_reward)                    AS loy_reward,
           ROUND(AVG(final_total) FILTER (WHERE has_loyalty_payload), 2)     AS loy_aov_evidence,
           ROUND(AVG(final_total) FILTER (WHERE NOT has_loyalty_payload), 2) AS loy_aov_none
    FROM v_order_loyalty_context
    WHERE txn_class = 'REAL'
      AND business_date >= %(start)s AND business_date < %(end)s
      AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
),
lab AS (
    SELECT ROUND(SUM(labor_hours), 2)          AS lab_hours,
           ROUND(SUM(estimated_labor_cost), 2) AS lab_cost,
           SUM(missing_wage_shift_count)       AS lab_missing_wage,
           SUM(shifts_started_count)           AS lab_shifts,
           SUM(open_shift_count)               AS lab_open_shifts
    FROM v_labor_daily_context
    WHERE business_date >= %(start)s AND business_date < %(end)s
      AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
)
SELECT * FROM pay, cat, chan, ident, loy, lab
"""


_DEEP_SQL = """
-- FAIL-CRITICAL DEEP CHECKS ONLY.
--
-- These two are the only deep-side values _reconcile can turn into a FAIL
-- (duplicate order-item ids, orphan order-items), so they keep the wider
-- _DEEP_SCOPE_ROW_LIMIT gate and still run for network-month scopes.
--
-- pay/cat/chan/ident used to live here and moved to _LOYALTY_LABOR_SQL: on a
-- network-wide month they were 6,465ms of a 9,653ms deep pass while being
-- purely advisory. Measured, not assumed -- an expression index on
-- orders_v2's business_date was tried first and regressed every scope.
WITH i_agg AS (
    SELECT COUNT(*)                        AS order_item_rows,
           COUNT(*) - COUNT(DISTINCT i.id) AS duplicate_order_item_ids
    FROM order_items_v2 i
    JOIN v_orders_classified o ON o.id = i.order_id
    WHERE o.business_date >= %(start)s AND o.business_date < %(end)s
      AND (%(est)s::int IS NULL OR o.establishment_id = %(est)s::int)
),
orph AS (
    SELECT COUNT(DISTINCT i.order_id) AS orphan_order_items
    FROM order_items_v2 i
    WHERE i.created_date >= %(ts_start)s AND i.created_date < %(ts_end)s
      AND (%(est)s::int IS NULL OR i.establishment_id = %(est)s::int)
      AND NOT EXISTS (SELECT 1 FROM orders_v2 x WHERE x.id = i.order_id)
)
SELECT * FROM i_agg, orph
"""


def _pct_of(part, whole):
    """Percentage on a 0-100 scale, or None when the deep scan was skipped."""
    if part is None or whole in (None, 0):
        return None
    return round(float(part) / float(whole) * 100.0, 2)


def _pct(delta, base):
    return None if not base else round(float(delta) / float(base) * 100.0, 4)



# Whether the refund-detection path has ever been exercised by real data.
# refunded is FALSE on every payments_v2 row observed so far, so has_refund has
# never once been true. A count of zero refunds is therefore an OBSERVATION on
# an unvalidated path, not a verified measurement, and the assistant must say so
# rather than claiming high confidence. Computed from data rather than hardcoded
# so the claim retires itself the moment a real refund arrives; cached because
# the answer changes at most once per nightly sync and costs ~0.7s.
_REFUND_OBS_TTL_SECONDS = 3600
_refund_obs_cache: dict = {"value": None, "checked_at": 0.0}


def _refund_observations_all_time() -> int | None:
    now = time.time()
    # A store-restricted credential gets its own figure and must never read or
    # write the shared network-wide cache.
    shared = store_scope.current() is None
    if (shared and _refund_obs_cache["value"] is not None
            and now - _refund_obs_cache["checked_at"] < _REFUND_OBS_TTL_SECONDS):
        return _refund_obs_cache["value"]
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            _pol = store_scope.current()
            if _pol is None:
                cur.execute("SELECT COALESCE(SUM(refunded_count), 0) "
                            "FROM v_payments_daily_v2")
            else:               # restricted credential: its own stores only
                cur.execute("SELECT COALESCE(SUM(refunded_count), 0) "
                            "FROM v_payments_daily_v2 WHERE establishment_id = ANY(%s)",
                            (sorted(_pol.allowed),))
            value = int(cur.fetchone()[0])
    except psycopg2.Error:
        return None            # unknown beats a wrong reassurance
    finally:
        conn.rollback()
        conn.close()
    if shared:
        _refund_obs_cache.update({"value": value, "checked_at": now})
    return value



# Store-age context. v_store_cohort derives first/last seen dates by scanning
# every order, which is far too heavy to repeat on each gated question -- it
# nearly doubled meta_extract (0.85s -> 1.82s). The facts change at most once
# per nightly sync, so they are cached per establishment.
_COHORT_TTL_SECONDS = 3600
_cohort_cache: dict = {}

_COHORT_LIMITATIONS = (
    "No verified opening date exists for any store, so store age and "
    "weeks_since_open are unknown and no maturity label may be applied. Data "
    "history is not store age: for 10 of 12 stores our history begins at the "
    "2026-01-01 backfill edge. Year-over-year is impossible -- this database "
    "holds nothing before 2026-01-01."
)


def _cohort_context(establishment_id) -> dict:
    now = time.time()
    hit = _cohort_cache.get(establishment_id)
    if hit and now - hit["at"] < _COHORT_TTL_SECONDS:
        return hit["value"]
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            cur.execute("""
                SELECT verified_open_date, open_date_source, open_date_confidence,
                       revel_account_created_date, first_seen_real_order_date,
                       available_history_start, available_history_days,
                       available_history_weeks, history_truncated,
                       weeks_since_open, maturity_threshold_status
                FROM v_store_cohort
                WHERE (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
                ORDER BY establishment_id LIMIT 1
            """, {"est": establishment_id})
            row = cur.fetchone()
    except psycopg2.Error:
        return {"open_date_confidence": "unknown",
                "comparison_limitations": _COHORT_LIMITATIONS,
                "yoy_supported": False}
    finally:
        conn.rollback()
        conn.close()

    value = {
        "verified_open_date": _jsonable(row["verified_open_date"]) if row else None,
        "open_date_source": row["open_date_source"] if row else None,
        "open_date_confidence": row["open_date_confidence"] if row else "unknown",
        "revel_account_created_date": (
            _jsonable(row["revel_account_created_date"]) if row else None),
        "first_seen_real_order_date": (
            _jsonable(row["first_seen_real_order_date"]) if row else None),
        "available_history_start": (
            _jsonable(row["available_history_start"]) if row else None),
        "available_history_days": row["available_history_days"] if row else None,
        "available_history_weeks": row["available_history_weeks"] if row else None,
        "history_truncated": row["history_truncated"] if row else None,
        "weeks_since_open": row["weeks_since_open"] if row else None,
        "maturity_threshold_status": (
            row["maturity_threshold_status"] if row
            else "no maintained threshold configured"),
        "comparison_limitations": _COHORT_LIMITATIONS,
        "yoy_supported": False,
        "earliest_data_network_wide": "2026-01-01",
    }
    _cohort_cache[establishment_id] = {"value": value, "at": now}
    return value



# The suspected-marketplace identities are a small, slowly-changing set (23 of
# 16,297 network-wide). Deriving them inside meta_extract meant re-aggregating
# every identified order on every gated question -- 1.0s -> 5.9s. They change at
# most once per nightly sync, so the id list is cached and passed as a parameter.
_NONIND_TTL_SECONDS = 3600
_nonind_cache: dict = {"ids": None, "at": 0.0}


# ── data domains ────────────────────────────────────────────────────────────
# A question about drive-thru lane times must not be blocked because Revel's
# sales reconciliation failed for the same date: the two sources are
# independent, and an HME-only answer does not depend on POS totals. Each
# domain keeps its OWN checks in full; the change is only that an unrelated
# domain can no longer veto an unrelated question.
DOMAIN_REVEL = "revel"
DOMAIN_HME = "hme"
DOMAIN_LABOR = "labor"
DOMAIN_IDENTITY = "identity"
DOMAIN_R365 = "r365"
# R365 FINANCIAL (GL expenses, fiscal-period grain) is a separate domain from
# the R365 operational weekly-report data: a different source endpoint, grain
# and refresh, so each keeps its own gate. Like R365 it is opt-in -- routed from
# the parse tree, never folded into the strict default below.
DOMAIN_R365_FIN = "r365_financial"
# The GL DETAIL-LINE grain of the same source. Its own domain because its scope
# is any accounting-date range (lines carry dates), whereas period summaries
# only exist for whole fiscal periods; its gate checks line coverage and that
# the lines reconcile to the period summaries.
DOMAIN_R365_FIN_DETAIL = "r365_financial_detail"
# The strict set applied when a check_data call names no domains (or an unknown
# one). R365 is deliberately NOT in it: R365 is loaded weekly, so folding it in
# would let a missing R365 week veto an ordinary daily Revel/HME question. That
# never widens access to R365 data -- a query that reads an R365 view is routed
# to the R365 gate from its parse tree regardless (domains_for_relations).
ALL_DOMAINS = (DOMAIN_REVEL, DOMAIN_HME, DOMAIN_LABOR, DOMAIN_IDENTITY)
KNOWN_DOMAINS = ALL_DOMAINS + (DOMAIN_R365, DOMAIN_R365_FIN, DOMAIN_R365_FIN_DETAIL)

# Which domain each allowlisted relation belongs to. Derived from the relations
# a statement actually references, so gating is decided by the SQL rather than
# by the model's own claim about what it needs -- a claim could be wrong or
# self-serving, the parse tree cannot.
_RELATION_DOMAIN = {
    "v_hme_store_daily_llm": DOMAIN_HME,
    "v_hme_outliers_daily_llm": DOMAIN_HME,
    "v_hme_goal_history_llm": DOMAIN_HME,
    "v_hme_day_completeness_llm": DOMAIN_HME,
    "v_hme_store_day_trust_llm": DOMAIN_HME,
    "v_labor_hourly_context": DOMAIN_LABOR,
    "v_labor_daily_context": DOMAIN_LABOR,
    "v_order_identity_context": DOMAIN_IDENTITY,
    "v_identity_profile": DOMAIN_IDENTITY,
    "v_order_loyalty_context": DOMAIN_IDENTITY,
    "v_r365_store_daily_llm": DOMAIN_R365,
    "v_r365_store_weekly_llm": DOMAIN_R365,
    "v_r365_store_period_llm": DOMAIN_R365,
    # R365 week coverage is reference metadata (no store, no money): it is how
    # the assistant LEARNS which weeks are trustworthy, so gating it would be
    # circular. It is also listed in _REFERENCE_RELATIONS.
    "v_r365_completeness_llm": None,
    "v_r365_financial_period_llm": DOMAIN_R365_FIN,
    # Financial period coverage and the chart of accounts are reference
    # metadata (no store amounts); both are in _REFERENCE_RELATIONS.
    "v_r365_financial_coverage_llm": None,
    "v_r365_financial_account_llm": None,
    "v_r365_financial_transaction_llm": DOMAIN_R365_FIN_DETAIL,
    "v_r365_financial_unapproved_transaction_llm": DOMAIN_R365_FIN_DETAIL,
    # The period calendar is a shared date dimension. Resolving "P10" must not
    # drag in the Revel sales gate -- and joining it to a gated fact table does
    # not exempt that table, whose own domain still applies.
    "v_ayg_business_periods_llm": None,
    # establishments is a shared dimension and implies no domain of its own:
    # joining it to name a store must not drag in the Revel sales gate.
    "establishments": None,
    "weather_daily": None,
}


def domains_for_relations(relations) -> set:
    """Domains implied by a set of relation names. Unknown -> REVEL.

    Defaulting unknown relations to REVEL is deliberate: every legacy analytics
    relation is Revel-derived, so an unrecognised name keeps the strict
    pre-existing gate rather than silently escaping it.
    """
    out = set()
    for rel in relations:
        d = _RELATION_DOMAIN.get(rel, DOMAIN_REVEL)
        if d is not None:
            out.add(d)
    if DOMAIN_IDENTITY in out:
        out.add(DOMAIN_REVEL)   # see normalise_domains: identity implies revel
    return out


def normalise_domains(domains) -> set:
    """Accept a list/set/None and return a valid domain set.

    None or empty means "unknown", which maps to the full strict set so an
    omission can never widen what is permitted.

    IDENTITY IMPLIES REVEL. Customer/loyalty context is derived from POS orders
    and payments, so an identity answer is only as trustworthy as the Revel
    figures underneath it; it also lives inside the full Revel profile, which is
    where identity metadata is computed. Treating identity as independent would
    both skip its metadata and let it escape the sales gate it depends on.
    """
    if not domains:
        return set(ALL_DOMAINS)
    out = {str(d).strip().lower() for d in domains}
    unknown = out - set(KNOWN_DOMAINS)
    if unknown:
        # An unrecognised domain name is treated as "everything", never ignored
        # -- and any recognised domain that came with it (e.g. r365) is kept,
        # so an unknown name can only ever add checks, never drop one.
        return set(ALL_DOMAINS) | (out & set(KNOWN_DOMAINS))
    if DOMAIN_IDENTITY in out:
        out.add(DOMAIN_REVEL)
    return out


def _suspected_non_individual_ids() -> list[int]:
    now = time.time()
    if (_nonind_cache["ids"] is not None
            and now - _nonind_cache["at"] < _NONIND_TTL_SECONDS):
        return _nonind_cache["ids"]
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            # Equivalent to the previous "FROM v_orders_classified WHERE
            # txn_class = 'REAL'" formulation, expanded so the planner can use a
            # semi-join instead of the view's correlated per-order aggregate.
            # txn_class = 'REAL' is exactly: not deleted, final_total > 0, and at
            # least one live line item. Verified against the view: 111,758 =
            # 111,758 rows, and the HAVING result sets match with symmetric
            # difference 0. With migration 45's partial indexes this runs in
            # ~0.8 s; the old form hit the 15 s statement timeout every call.
            # Identity semantics are unchanged -- only the access path is.
            cur.execute("""
                SELECT o.customer_id
                FROM orders_v2 o
                WHERE o.customer_id IS NOT NULL
                  AND o.deleted IS NOT TRUE
                  AND o.final_total > 0
                  AND EXISTS (SELECT 1 FROM order_items_v2 oi
                               WHERE oi.order_id = o.id
                                 AND oi.deleted IS NOT TRUE
                                 AND oi.is_voided IS NOT TRUE)
                GROUP BY o.customer_id
                HAVING (COUNT(DISTINCT o.establishment_id) >= 6
                        AND 100.0 * COUNT(*) FILTER (WHERE o.web_order)
                            / COUNT(*) >= 90)
                    OR COUNT(*) >= 365
            """)
            ids = [r[0] for r in cur.fetchall()]
    except psycopg2.Error:
        # A failure here previously returned [] WITHOUT caching, so every
        # request re-ran the timing-out query and silently behaved as if no
        # non-individual account existed. Still fail open (identity context is
        # advisory), but record the degradation so it is visible rather than
        # indistinguishable from "none found".
        _nonind_cache.update({"ids": None, "at": now, "degraded": True})
        return []
    finally:
        conn.rollback()
        conn.close()
    _nonind_cache.update({"ids": ids, "at": now})
    return ids


_HME_DAYS_SQL = """
SELECT business_date, status, source_complete, reconciliation_ok,
       observed_store_count, expected_store_count,
       verified_observed_count, verified_expected_count, counts_consistent
  FROM v_hme_day_completeness_llm
 WHERE business_date >= %(start)s::date AND business_date < %(end)s::date
 ORDER BY business_date
"""

_HME_SCOPE_SQL = """
SELECT (SELECT count(DISTINCT establishment_id) FROM v_hme_store_daily_llm)   AS verified_mapped,
       (SELECT max(business_date) FROM v_hme_store_daily_llm)                 AS latest_business_date,
       (SELECT count(*) FROM v_hme_store_daily_llm
         WHERE business_date >= %(start)s::date AND business_date < %(end)s::date
           AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int))     AS rows_in_scope,
       (SELECT count(DISTINCT establishment_id) FROM v_hme_store_daily_llm
         WHERE business_date >= %(start)s::date AND business_date < %(end)s::date
           AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int))     AS stores_in_scope
"""


# Per-store-day trust (migration 65). The network day verdict above says
# whether the DAY reconciled; this says whether THIS STORE's row for the day
# did. A day can reconcile for the network while one store's own checks fail
# (Mission Bend 2026-11-03 / 11-06: goal D disagreed with the PA threshold),
# and such a store-day must never be served as verified.
_HME_STORE_TRUST_SQL = """
SELECT count(*)                                          AS store_days,
       count(*) FILTER (WHERE trust_status = 'VERIFIED') AS verified_store_days,
       COALESCE(json_agg(json_build_object(
                   'establishment_id', establishment_id,
                   'store_name', store_name,
                   'business_date', business_date,
                   'trust_status', trust_status,
                   'grade_source', grade_source,
                   'store_result_status', store_result_status,
                   'store_result_reason', store_result_reason,
                   'store_check_failed', store_check_failed,
                   'day_check_failed', day_check_failed)
                 ORDER BY establishment_id, business_date)
                FILTER (WHERE trust_status <> 'VERIFIED'), '[]'::json)
                                                         AS unverified
  FROM v_hme_store_day_trust_llm
 WHERE business_date >= %(start)s::date AND business_date < %(end)s::date
   AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
"""

HME_STORE_UNVERIFIED_PREFIX = "HME store-level reconciliation NOT verified"
HME_STORE_TRUST_UNKNOWN = ("HME store-level trust could not be determined "
                           "(v_hme_store_day_trust_llm unavailable)")


def _hme_store_day_trust(cur, params) -> dict:
    """Per-store-day grades for the scope. Fails CLOSED: if the view is missing
    (code deployed before migration 65) or not granted, available=False and the
    gate refuses -- a store-day is never assumed verified."""
    cur.execute("SAVEPOINT hme_store_trust")
    try:
        cur.execute(_HME_STORE_TRUST_SQL, params)
        row = dict(cur.fetchone())
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.InsufficientPrivilege):
        cur.execute("ROLLBACK TO SAVEPOINT hme_store_trust")
        return {"available": False, "store_days": None, "verified_store_days": None,
                "unverified_store_days": []}
    cur.execute("RELEASE SAVEPOINT hme_store_trust")
    unverified = []
    for u in row["unverified"] or []:
        u = dict(u)
        u["business_date"] = str(u["business_date"])[:10]
        unverified.append(u)
    return {"available": True, "store_days": row["store_days"],
            "verified_store_days": row["verified_store_days"],
            "unverified_store_days": unverified}


# ── HME ingestion schedule (mirrors the systemd units) ──────────────────────
# HME's canonical business_date is the most recent COMPLETED Chicago calendar
# date, and it is ingested the FOLLOWING morning. So a lag of one calendar day
# is the floor, and two is normal before the morning run has happened.
#
# The previous freshness figure was a bare subtraction:
#     lag = Chicago_today - max(business_date)
# which on 2026-09-26 at 04:00, with Sep 24 loaded and Sep 25 not yet due,
# reported a "2-day freshness lag" and read as staleness. Nothing was late: the
# 05:30 run for Sep 25 simply had not fired yet.
#
# These mirror systemd/hme-daily-ingest.timer and
# systemd/hme-reconciliation-retry.timer; a test asserts they stay in step.
HME_PRIMARY_HOUR, HME_PRIMARY_MINUTE = 5, 30      # OnCalendar 05:30 America/Chicago
HME_RETRY_HOUR, HME_RETRY_MINUTE = 10, 15         # OnCalendar 10:15 America/Chicago
# RandomizedDelaySec=180 on both timers, plus the orchestrator's own bounded
# retries (3 attempts, backoff 0/300/900s) around a ~6 minute run. Worst case
# is roughly 3 + 6 + 5 + 6 + 15 + 6 = 41 minutes, so 45 gives headroom without
# declaring data late while a legitimate slow run is still in progress.
HME_WINDOW_GRACE_MINUTES = 45

HME_FRESHNESS_STATES = ("CURRENT", "PENDING", "LATE", "RETRY_PENDING", "STALE")


def hme_expected_business_date(now=None):
    """The latest business_date that SHOULD be loaded at this moment.

    Chicago business time, never the server's UTC date. Before today's primary
    window has had time to complete, yesterday's date is not yet due, so the
    expectation is still the day before.
    """
    now = now or datetime.now(ZoneInfo("America/Chicago"))
    now = now.astimezone(ZoneInfo("America/Chicago"))
    deadline = now.replace(hour=HME_PRIMARY_HOUR, minute=HME_PRIMARY_MINUTE,
                           second=0, microsecond=0) + timedelta(
                               minutes=HME_WINDOW_GRACE_MINUTES)
    today = now.date()
    return today - timedelta(days=1 if now >= deadline else 2)


def hme_freshness(latest_business_date, per_day=None, now=None) -> dict:
    """Schedule-aware freshness. Pure function so it can be tested at any clock.

    Distinguishes "not due yet" from "overdue", which a calendar subtraction
    cannot. per_day is the completeness rows, used to tell a primary run that
    produced a retry-eligible partial from one that produced nothing.
    """
    tz = ZoneInfo("America/Chicago")
    now = (now or datetime.now(tz)).astimezone(tz)
    today = now.date()
    expected = hme_expected_business_date(now)
    next_expected = today - timedelta(days=1)

    primary = now.replace(hour=HME_PRIMARY_HOUR, minute=HME_PRIMARY_MINUTE,
                          second=0, microsecond=0)
    retry = now.replace(hour=HME_RETRY_HOUR, minute=HME_RETRY_MINUTE,
                        second=0, microsecond=0)
    grace = timedelta(minutes=HME_WINDOW_GRACE_MINUTES)
    before_primary = now < primary + grace
    before_retry = now < retry + grace

    rows = {d["business_date"]: d for d in (per_day or [])}
    exp_iso = expected.isoformat()

    if latest_business_date is None:
        status, reason = "STALE", "no HME business dates are loaded at all"
    elif latest_business_date >= expected:
        # The expected date is present. Is it also trustworthy?
        row = rows.get(exp_iso)
        if row and row.get("reconciliation_ok") is False and before_retry:
            status = "RETRY_PENDING"
            reason = (f"{exp_iso} loaded but did not reconcile; the "
                      f"{HME_RETRY_HOUR:02d}:{HME_RETRY_MINUTE:02d} America/Chicago "
                      "reconciliation retry has not run yet")
        elif row and row.get("reconciliation_ok") is False:
            status = "STALE"
            reason = (f"{exp_iso} still does not reconcile after the retry "
                      "window; it needs attention")
        else:
            status = "CURRENT"
            reason = f"{exp_iso} is the latest expected business date and it is loaded"
    elif before_primary:
        # Should not normally happen: the expectation already accounts for the
        # window. Reaching here means an OLDER date is missing.
        status = "PENDING"
        reason = (f"{exp_iso} is not loaded yet; today's "
                  f"{HME_PRIMARY_HOUR:02d}:{HME_PRIMARY_MINUTE:02d} "
                  "America/Chicago ingest has not completed")
    elif before_retry:
        status = "LATE"
        reason = (f"today's {HME_PRIMARY_HOUR:02d}:{HME_PRIMARY_MINUTE:02d} "
                  f"America/Chicago ingest has passed but {exp_iso} is still "
                  f"absent; the {HME_RETRY_HOUR:02d}:{HME_RETRY_MINUTE:02d} "
                  "retry may still recover it")
    else:
        status = "STALE"
        reason = (f"both the primary and retry windows have passed and "
                  f"{exp_iso} is still unavailable")

    nxt = now.replace(hour=HME_PRIMARY_HOUR, minute=HME_PRIMARY_MINUTE,
                      second=0, microsecond=0)
    if now >= nxt:
        nxt += timedelta(days=1)

    return {
        "freshness_status": status,
        "freshness_reason": reason,
        "expected_business_date": exp_iso,
        "next_expected_business_date": next_expected.isoformat(),
        "next_ingest_window": nxt.strftime("%Y-%m-%d %H:%M America/Chicago"),
        "primary_ingest": f"{HME_PRIMARY_HOUR:02d}:{HME_PRIMARY_MINUTE:02d} America/Chicago",
        "reconciliation_retry": f"{HME_RETRY_HOUR:02d}:{HME_RETRY_MINUTE:02d} America/Chicago",
        # Kept for continuity, but explicitly labelled so it is never read as
        # "staleness": one day is the structural floor.
        "calendar_days_behind_today": (
            None if latest_business_date is None else (today - latest_business_date).days),
        "calendar_lag_note": (
            "HME business_date is the previous COMPLETED Chicago day, ingested the "
            "next morning, so 1 is the structural minimum and 2 is normal before "
            "the daily run. Use freshness_status, not this number."),
    }


def _hme_block(cur, establishment_id, period_start, period_end):
    """HME completeness/trust profile for one analysis scope.

    Reads ONLY the allowlisted _llm views as the read-only role. Raw hme_*
    tables are not granted to laynes_ro and are never referenced here.

    The block's job is to let the assistant refuse or qualify rather than
    guess: missing_verified_stores is the hard gate (a VERIFIED store absent
    for a date means store-level answers for it are not trustworthy), and
    metric_availability states plainly what does not exist so an unsupported
    question is declined instead of approximated.
    """
    params = {"est": establishment_id, "start": period_start, "end": period_end}
    cur.execute(_HME_SCOPE_SQL, params)
    scope = dict(cur.fetchone())
    cur.execute(_HME_DAYS_SQL, params)
    days = [dict(r) for r in cur.fetchall()]

    # Revel establishments in scope vs those with no VERIFIED HME mapping at
    # all. LCF Downtown Houston (48) is the standing example: it must read as
    # "not mapped to HME", never as zero cars.
    # Per-store status (migration 61): mapping, latest loaded date and the
    # latest graded ingestion result. Mapping comes from the maintained
    # mapping, never from "has data" -- a mapped store the account can no
    # longer see must read as NO_ACCESS, not as unmapped.
    cur.execute("""SELECT establishment_id, store_name, hme_mapping_status,
                          latest_business_date, latest_result_date,
                          latest_result_status, latest_result_reason
                     FROM v_hme_store_status_llm
                    WHERE (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
                    ORDER BY establishment_id""", params)
    status_rows = [dict(r) for r in cur.fetchall()]
    revel_ids = [r["establishment_id"] for r in status_rows]
    unmapped = [r["establishment_id"] for r in status_rows
                if r["hme_mapping_status"] != "VERIFIED"]
    store_status = [{
        "establishment_id": r["establishment_id"], "store_name": r["store_name"],
        "hme_mapping_status": r["hme_mapping_status"],
        "latest_business_date": (r["latest_business_date"].isoformat()
                                 if r["latest_business_date"] else None),
        "latest_result_date": (r["latest_result_date"].isoformat()
                               if r["latest_result_date"] else None),
        "latest_result_status": r["latest_result_status"],
        "latest_result_reason": r["latest_result_reason"],
    } for r in status_rows]

    # Which VERIFIED stores in scope have no row on a LOADED day. Judged per
    # store: one store the source did not return no longer makes every other
    # store's answer untrustworthy for that date.
    cur.execute("""
        SELECT s.establishment_id, c.business_date
          FROM v_hme_day_completeness_llm c
          CROSS JOIN v_hme_store_status_llm s
         WHERE c.business_date >= %(start)s::date AND c.business_date < %(end)s::date
           AND s.hme_mapping_status = 'VERIFIED'
           AND (%(est)s::int IS NULL OR s.establishment_id = %(est)s::int)
           AND NOT EXISTS (SELECT 1 FROM v_hme_store_daily_llm d
                            WHERE d.establishment_id = s.establishment_id
                              AND d.business_date = c.business_date)
         ORDER BY 1, 2""", params)
    store_missing = {}
    for r in cur.fetchall():
        store_missing.setdefault(r["establishment_id"], []).append(
            r["business_date"].isoformat())

    latest = scope["latest_business_date"]
    store_trust = _hme_store_day_trust(cur, params)

    per_day = [{
        "business_date": d["business_date"].isoformat(),
        "status": d["status"],
        "source_complete": d["source_complete"],
        "reconciliation_ok": d["reconciliation_ok"],
        "observed_store_count": d["observed_store_count"],
        "expected_store_count": d["expected_store_count"],
        "verified_observed_count": d["verified_observed_count"],
        "verified_expected_count": d["verified_expected_count"],
        "counts_consistent": d["counts_consistent"],
    } for d in days]

    if establishment_id is not None:
        # Single store: its own missing loaded days stay a hard gate.
        missing_verified = store_missing.get(establishment_id, [])
    else:
        # Network scope: never a blanket FAIL for one absent store. Each absent
        # store is listed with its reason; its days are unknown, not zero.
        missing_verified = []
    by_id = {x["establishment_id"]: x for x in store_status}
    unavailable_stores = [{
        "establishment_id": e, "store_name": by_id.get(e, {}).get("store_name"),
        "missing_loaded_dates": ds,
        "latest_business_date": by_id.get(e, {}).get("latest_business_date"),
        "latest_result_reason": by_id.get(e, {}).get("latest_result_reason"),
    } for e, ds in sorted(store_missing.items())]

    # Freshness is judged against the INGESTION SCHEDULE, not the calendar. A
    # full-history view is used rather than the requested window, because a
    # question about last week must not make today's data look overdue.
    cur.execute("""SELECT business_date, reconciliation_ok, status,
                          source_complete
                     FROM v_hme_day_completeness_llm
                    ORDER BY business_date DESC LIMIT 7""")
    recent = [{"business_date": r["business_date"].isoformat(),
               "reconciliation_ok": r["reconciliation_ok"],
               "status": r["status"],
               "source_complete": r["source_complete"]} for r in cur.fetchall()]
    freshness = hme_freshness(latest, per_day=recent)

    return {
        "available": bool(scope["rows_in_scope"]),
        "source": ("v_hme_store_daily_llm / v_hme_outliers_daily_llm / "
                   "v_hme_goal_history_llm / v_hme_day_completeness_llm "
                   "(VERIFIED HME->Revel mappings only)"),
        "latest_business_date": latest.isoformat() if latest else None,
        **freshness,
        "mapped_store_coverage": {
            "verified_mapped": scope["verified_mapped"],
            "revel_establishments_in_scope": len(revel_ids),
            "hme_stores_with_data_in_scope": scope["stores_in_scope"],
            "unmapped_establishments": unmapped,
        },
        "per_day": per_day,
        "incomplete_days": [d["business_date"] for d in per_day
                            if d["source_complete"] is False],
        "unreconciled_days": [d["business_date"] for d in per_day
                              if d["reconciliation_ok"] is False],
        "missing_verified_stores": missing_verified,
        "unavailable_stores_in_scope": unavailable_stores,
        "store_status": store_status,
        # Per-store-day trust (migration 65): every loaded store-day whose OWN
        # ingestion grade is not SUCCESS. Independent of, and on top of, the
        # network day verdict in per_day / unreconciled_days.
        "store_day_trust": store_trust,
        "scope_establishment_id": establishment_id,
        "metric_availability": {
            "store_daily": True,
            "outliers": True,
            "goals": True,
            # Extracted into the facts file but never persisted canonically, so
            # it cannot be served. Advertised false rather than attempted.
            "total_cars_goal_a_e": False,
            # No store x hour HME fact exists at all.
            "hourly_or_daypart": False,
        },
    }


# ── R365 (weekly-report API) ────────────────────────────────────────────────
# R365 is ingested ONCE A WEEK: r365-weekly-ingest.timer fires Thursday 20:00
# America/Chicago and loads the Thursday->Wednesday week that closed the night
# before (plus the week before it, for late corrections). Its freshness is
# therefore judged against that schedule, never against "yesterday".
R365_COVERAGE_START = date(2026, 8, 13)
R365_INGEST_HOUR = 20                    # mirrors systemd/r365-weekly-ingest.timer
R365_WINDOW_GRACE_MINUTES = 60
R365_SUMMARY_TTL_SECONDS = 300
_r365_summary_cache: dict = {}

R365_METRIC_AVAILABILITY = {
    "sales": True, "guests_checks": True, "labor": True, "cash": True,
    "discounts": True, "gift_cards": True, "tips": True, "voids": True,
    "forecast": True,
    # The finest R365 grain is store x day. None of these exist in R365.
    "menu_items": False, "hourly": False, "daypart": False,
    "individual_employees": False, "individual_orders": False,
}
R365_SEMANTICS = [
    "Ratios in the R365 views are PERCENTAGE POINTS (20.5 = 20.5%).",
    "NULL means mathematically undefined (zero denominator) or no forecast "
    "entered -- never 0%.",
    "A missing R365 row means no data, never zero.",
    "week_status PROVISIONAL = days loaded by the daily sync from a week not yet "
    "graded (in progress, or finished but not yet verified by the Thursday load): "
    "label such figures provisional with their dates; they may still change and "
    "are never final, verified or a full week.",
    "day_status CLOSED / PRE_OPENING rows are genuine source rows with zero "
    "trading; exclude them from 'normal operating day' comparisons or say so.",
    "Forecast variance uses forecast-covered sales: SUM(forecast_sales_base) - "
    "SUM(forecasted_sales), never total net sales minus forecast.",
    "forecast_coverage lists every store whose forecast does NOT cover every day "
    "in scope: beside forecast and variance show sales_on_forecast_days, give "
    "full-period net_sales separately, and state the coverage as 'N of M days'.",
    "forecast_coverage_check UNAVAILABLE means coverage could NOT be checked: say so, "
    "and never call a forecast comparison full-period. An empty forecast_coverage "
    "list means every store is FULL only when forecast_coverage_check is VERIFIED.",
    "Roll ratios up from summed numerators/denominators; never average store "
    "percentages.",
]

_R365_WEEKS_SQL = """
SELECT week_start, week_end, fiscal_year, period_label, week_status,
       source_complete, reconciliation_ok, expected_store_count,
       observed_store_count, stores_with_full_week, missing_store_days,
       closed_store_days, pre_opening_store_days, latest_refresh_failed,
       data_through
  FROM v_r365_completeness_llm
 ORDER BY week_start
"""

_R365_SCOPE_DAYS_SQL = """
SELECT business_date, count(*) AS store_rows
  FROM v_r365_store_daily_llm
 WHERE business_date >= %(start)s::date AND business_date < %(end)s::date
   AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
 GROUP BY business_date
 ORDER BY business_date
"""

_R365_SPECIAL_DAYS_SQL = """
SELECT establishment_id, store_name, business_date, day_status
  FROM v_r365_store_daily_llm
 WHERE business_date >= %(start)s::date AND business_date < %(end)s::date
   AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
   AND day_status <> 'NORMAL'
 ORDER BY business_date, establishment_id
"""


def r365_expected_week_start(now=None) -> date:
    """Thursday of the latest week that SHOULD be loaded at this moment.

    The week that closed last Wednesday is due once Thursday's 20:00 Chicago
    run has had time to finish; before that, the expectation is the week before.
    """
    tz = ZoneInfo("America/Chicago")
    now = (now or datetime.now(tz)).astimezone(tz)
    today = now.date()
    this_thursday = today - timedelta(days=(today.isoweekday() + 3) % 7)
    due = datetime.combine(this_thursday, datetime.min.time(), tz).replace(
        hour=R365_INGEST_HOUR) + timedelta(minutes=R365_WINDOW_GRACE_MINUTES)
    return this_thursday - timedelta(days=7 if now >= due else 14)


def r365_freshness(latest_complete_week_start, now=None) -> dict:
    """Schedule-aware R365 freshness. Pure, so it can be tested at any clock."""
    tz = ZoneInfo("America/Chicago")
    now = (now or datetime.now(tz)).astimezone(tz)
    expected = r365_expected_week_start(now)
    if latest_complete_week_start is None:
        status, reason = "STALE", "no COMPLETE R365 week is loaded at all"
    elif latest_complete_week_start >= expected:
        status = "CURRENT"
        reason = (f"the latest expected R365 week ({expected}..{expected + timedelta(days=6)}) "
                  "is loaded and COMPLETE")
    elif latest_complete_week_start >= expected - timedelta(days=7):
        status = "LATE"
        reason = (f"R365 week {expected}..{expected + timedelta(days=6)} was due after "
                  f"the Thursday {R365_INGEST_HOUR:02d}:00 America/Chicago ingest and "
                  "is not loaded as COMPLETE")
    else:
        status = "STALE"
        reason = "R365 is more than one weekly ingest behind"
    days_to_thu = (4 - now.isoweekday()) % 7
    nxt = (now + timedelta(days=days_to_thu)).replace(
        hour=R365_INGEST_HOUR, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=7)
    return {
        "freshness_status": status,
        "freshness_reason": reason,
        "expected_week_start": expected.isoformat(),
        "expected_week_end": (expected + timedelta(days=6)).isoformat(),
        "next_ingest_window": nxt.strftime("%Y-%m-%d %H:%M America/Chicago"),
        "ingest_schedule": (f"weekly, Thursday {R365_INGEST_HOUR:02d}:00 "
                            "America/Chicago; loads and verifies the Thursday->"
                            "Wednesday week that closed the night before. A daily "
                            "06:30 sync may add PROVISIONAL days of ungraded weeks"),
    }


def _r365_summary(cur) -> dict:
    """Network-wide R365 coverage. Reads only the completeness view (one row
    per week, so ~52 rows a year) and caches it briefly: data changes once a
    week, so rebuilding it per question would be wasted work."""
    hit = _r365_summary_cache.get("v")
    if hit and time.time() - _r365_summary_cache["at"] < R365_SUMMARY_TTL_SECONDS:
        return hit
    cur.execute(_R365_WEEKS_SQL)
    weeks = [dict(r) for r in cur.fetchall()]
    complete = [w for w in weeks if w["week_status"] == "COMPLETE"]
    latest_complete = complete[-1] if complete else None
    latest_loaded = weeks[-1] if weeks else None
    provisional = [w for w in weeks if w["week_status"] == "PROVISIONAL"]
    summary = {
        "weeks": weeks,
        "coverage_start": R365_COVERAGE_START,
        # A graded week covers its 7 days; a PROVISIONAL week only the days the
        # daily sync has loaded (data_through), never its future days.
        "latest_daily_date": (_r365_week_last_date(latest_loaded) if latest_loaded else None),
        "latest_provisional_date": (provisional[-1]["data_through"] if provisional else None),
        "provisional_weeks": [w["week_start"].isoformat() for w in provisional],
        "latest_complete_week_start": latest_complete["week_start"] if latest_complete else None,
        "latest_complete_week_end": latest_complete["week_end"] if latest_complete else None,
        "expected_store_count": latest_loaded["expected_store_count"] if latest_loaded else None,
        "mapped_store_count": latest_loaded["observed_store_count"] if latest_loaded else None,
        "partial_weeks": [w["week_start"].isoformat() for w in weeks
                          if w["week_status"] == "PARTIAL"],
    }
    _r365_summary_cache.update(v=summary, at=time.time())
    return summary


def _r365_week_last_date(w):
    """Last loaded day a week covers: week_end once graded, data_through while
    PROVISIONAL (None when nothing is loaded yet)."""
    if w["week_status"] == "PROVISIONAL":
        return w.get("data_through")
    return w["week_end"]


def _r365_block(cur, establishment_id, period_start, period_end):
    """R365 coverage/trust profile for one analysis scope.

    Reads ONLY the allowlisted R365 views as the read-only role. The scope part
    touches at most one row per store-day in the requested window.
    """
    s = _r365_summary(cur)
    params = {"est": establishment_id, "start": period_start, "end": period_end}
    start_d, end_d = date.fromisoformat(period_start), date.fromisoformat(period_end)
    last_d = end_d - timedelta(days=1)

    cur.execute(_R365_SCOPE_DAYS_SQL, params)
    per_date = {r["business_date"]: r["store_rows"] for r in cur.fetchall()}
    cur.execute(_R365_SPECIAL_DAYS_SQL, params)
    special = [{"establishment_id": r["establishment_id"], "store": r["store_name"],
                "business_date": r["business_date"].isoformat(),
                "day_status": r["day_status"]} for r in cur.fetchall()]

    loaded_weeks = s["weeks"]
    in_scope = [w for w in loaded_weeks
                if w["week_start"] <= last_d and w["week_end"] >= start_d]
    loaded_dates = {w["week_start"] + timedelta(days=i)
                    for w in loaded_weeks for i in range(7)
                    if _r365_week_last_date(w) is not None
                    and w["week_start"] + timedelta(days=i) <= _r365_week_last_date(w)}
    requested = [start_d + timedelta(days=i) for i in range((end_d - start_d).days)]
    uncovered = [d for d in requested if d not in loaded_dates]
    before = [d for d in uncovered if d < R365_COVERAGE_START]
    after = [d for d in uncovered
             if s["latest_daily_date"] is None or d > s["latest_daily_date"]]
    expected_per_day = 1 if establishment_id is not None else (s["expected_store_count"] or 0)
    store_gaps = [d.isoformat() for d in requested
                  if d in loaded_dates and per_date.get(d, 0) < expected_per_day]

    def iso(d):
        return d.isoformat() if d else None

    return {
        "available": bool(per_date),
        "source": ("v_r365_store_daily_llm / v_r365_store_weekly_llm / "
                   "v_r365_store_period_llm / v_r365_completeness_llm "
                   "(VERIFIED R365->establishment mappings only)"),
        "coverage_start": iso(s["coverage_start"]),
        "latest_daily_date": iso(s["latest_daily_date"]),
        "latest_complete_week_start": iso(s["latest_complete_week_start"]),
        "latest_complete_week_end": iso(s["latest_complete_week_end"]),
        "mapped_store_count": s["mapped_store_count"],
        "expected_store_count": s["expected_store_count"],
        "week_definition": "Thursday-Wednesday",
        "timezone": "America/Chicago",
        **r365_freshness(s["latest_complete_week_start"]),
        "partial_weeks": s["partial_weeks"],
        "weeks_in_scope": [{
            "week_start": w["week_start"].isoformat(),
            "week_end": w["week_end"].isoformat(),
            "period_label": w["period_label"],
            "week_status": w["week_status"],
            "data_through": iso(w.get("data_through")),
            "fully_inside_scope": w["week_start"] >= start_d and w["week_end"] <= last_d,
            "observed_store_count": w["observed_store_count"],
            "expected_store_count": w["expected_store_count"],
            "missing_store_days": w["missing_store_days"],
            "reconciliation_ok": w["reconciliation_ok"],
            "latest_refresh_failed": w["latest_refresh_failed"],
        } for w in in_scope],
        "partial_weeks_in_scope": [w["week_start"].isoformat() for w in in_scope
                                   if w["week_status"] == "PARTIAL"],
        "provisional_weeks_in_scope": [w["week_start"].isoformat() for w in in_scope
                                       if w["week_status"] == "PROVISIONAL"],
        "latest_provisional_date": iso(s.get("latest_provisional_date")),
        "covered_dates_in_scope": len([d for d in requested if d in loaded_dates]),
        "requested_dates": len(requested),
        "uncovered_dates_in_scope": {
            "before_coverage_start": [iso(before[0]), iso(before[-1])] if before else None,
            "after_latest_loaded": [iso(after[0]), iso(after[-1])] if after else None,
        },
        "store_missing_dates_in_scope": store_gaps,
        "special_status_days_in_scope": special,
        "metric_availability": dict(R365_METRIC_AVAILABILITY),
        "semantics": list(R365_SEMANTICS),
        **(_r365_forecast_coverage(cur, establishment_id, period_start, period_end)
           if per_date else {"forecast_coverage": [], "forecast_coverage_check": "NO_DATA"}),
    }


def _r365_forecast_coverage(cur, establishment_id, period_start, period_end):
    """Stores in scope whose R365 forecast does not cover every day. Isolated
    in a savepoint: coverage is advisory context and must never abort the
    profile transaction."""
    cur.execute("SAVEPOINT r365_fc")
    try:
        cov = financial_guard.forecast_coverage(cur, establishment_id,
                                                period_start, period_end)
        cur.execute("RELEASE SAVEPOINT r365_fc")
        return {"forecast_coverage": forecast_coverage_payload(cov),
                "forecast_coverage_check": "VERIFIED"}
    except psycopg2.Error as e:
        cur.execute("ROLLBACK TO SAVEPOINT r365_fc")
        # An empty list would read as "every store FULL": say UNAVAILABLE.
        return {"forecast_coverage": [], "forecast_coverage_check": "UNAVAILABLE",
                "forecast_coverage_error": type(e).__name__}


_R365_FIGURES_METRICS = """
       sum(net_sales)        AS net_sales,
       sum(guest_count)      AS guest_count,
       sum(check_count)      AS check_count,
       sum(labor_hours)      AS labor_hours,
       sum(labor_cost)       AS labor_cost,
       sum(labor_cost) / NULLIF(sum(net_sales), 0) * 100     AS labor_pct,
       sum(net_sales) / NULLIF(sum(labor_hours), 0)          AS sales_per_labor_hour,
       sum(net_sales) / NULLIF(sum(check_count), 0)          AS avg_check,
       sum(total_discounts)  AS total_discounts,
       sum(total_discounts) / NULLIF(sum(net_sales), 0) * 100 AS discount_pct,
       sum(over_short)       AS over_short,
       sum(forecasted_sales) AS forecasted_sales,
       sum(forecast_sales_base) AS sales_on_forecast_days,
       sum(forecast_sales_base) - sum(forecasted_sales)     AS sales_vs_forecast_amount,
       (sum(forecast_sales_base) - sum(forecasted_sales))
           / NULLIF(sum(forecasted_sales), 0) * 100         AS sales_vs_forecast_pct
"""


def r365_trusted_figures(establishment_id, period_start, period_end) -> dict:
    """Core R365 figures for a scope that PASSED the R365 gate, computed in SQL.

    Used only on the blocked path: when another source fails its gate, the
    final answer is composed without tools, so the trusted R365 side must be
    handed over as numbers rather than left for the model to recompute by hand.
    Whole Thursday-aligned weeks read the OFFICIAL weekly rows; any other range
    sums daily rows. Ratios are recomputed from summed parts.
    """
    store_scope.check_declared_scope(establishment_id)   # no-op without a policy
    start_d, end_d = date.fromisoformat(period_start), date.fromisoformat(period_end)
    whole_weeks = start_d.isoweekday() == 4 and (end_d - start_d).days % 7 == 0
    if whole_weeks:
        rel, where, basis = ("v_r365_store_weekly_llm",
                             "week_start >= %(start)s::date AND week_end < %(end)s::date",
                             "official R365 weekly rows")
    else:
        rel, where, basis = ("v_r365_store_daily_llm",
                             "business_date >= %(start)s::date AND business_date < %(end)s::date",
                             "R365 daily rows (range is not whole Thursday->Wednesday weeks)")
    # Ranks come from SQL too (1 = highest), so a ranked answer composed
    # without tools never depends on sorting numbers by hand.
    sql = (f"WITH f AS (SELECT store_name, {_R365_FIGURES_METRICS} FROM {rel} "
           f"WHERE {where} "
           "AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int) "
           "GROUP BY ROLLUP (store_name)) "
           "SELECT f.*, "
           "CASE WHEN store_name IS NOT NULL THEN rank() OVER (PARTITION BY store_name IS NULL "
           "ORDER BY labor_pct DESC NULLS LAST) END AS rank_labor_pct_high_to_low, "
           "CASE WHEN store_name IS NOT NULL THEN rank() OVER (PARTITION BY store_name IS NULL "
           "ORDER BY net_sales DESC NULLS LAST) END AS rank_net_sales_high_to_low "
           "FROM f ORDER BY rank_labor_pct_high_to_low NULLS LAST")
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            cur.execute(sql, {"est": establishment_id, "start": period_start,
                              "end": period_end})
            rows = [{k: (round(float(v), 2) if isinstance(v, decimal.Decimal) else v)
                     for k, v in r.items()} for r in cur.fetchall()]
            cur.execute("SAVEPOINT r365_fc")
            try:
                coverage = financial_guard.forecast_coverage(
                    cur, establishment_id, period_start, period_end)
                cur.execute("RELEASE SAVEPOINT r365_fc")
            except psycopg2.Error:
                cur.execute("ROLLBACK TO SAVEPOINT r365_fc")
                coverage = None
    finally:
        conn.rollback()
        conn.close()
    network = [r for r in rows if r["store_name"] is None]
    return {
        "scope": {"establishment_id": establishment_id, "period_start": period_start,
                  "period_end_exclusive": period_end},
        "basis": basis + "; ratios recomputed from summed parts; percentages are points",
        "by_store": [r for r in rows if r["store_name"] is not None],
        "network_total": network[0] if network and establishment_id is None else None,
        # sales_vs_forecast_amount compares sales_on_forecast_days, NOT net_sales.
        "forecast_coverage": forecast_coverage_payload(coverage or []),
        "forecast_coverage_check": "VERIFIED" if coverage is not None else "UNAVAILABLE",
    }


def forecast_coverage_payload(coverage: list[dict]) -> list[dict]:
    """JSON-safe forecast coverage for the stores whose forecast does NOT cover
    every day in scope (FULL stores are omitted: nothing to disclose)."""
    def money(v):
        return None if v is None else round(float(v), 2)
    return [{
        "store_name": c["store_name"],
        "establishment_id": c["establishment_id"],
        "coverage_status": c["coverage_status"],
        "forecast_days": c["forecast_days"],
        "days_in_scope": c["days_in_scope"],
        "days_not_loaded": c.get("days_not_loaded", 0),
        "coverage_basis": "loaded R365 days; days not loaded yet are unknown, not 'no forecast'",
        "days_without_forecast": [[a.isoformat(), b.isoformat()]
                                  for a, b in c["days_without_forecast"]],
        "sales_on_forecast_days": money(c["sales_on_forecast_days"]),
        "forecasted_sales": money(c["forecasted_sales"]),
        "sales_vs_forecast_amount": money(c["sales_vs_forecast_amount"]),
        "net_sales_full_scope": money(c["net_sales"]),
    } for c in coverage if c["coverage_status"] != "FULL"]


def _is_r365_ops_reason(reason: str) -> bool:
    """An R365 OPERATIONAL gate reason. R365 FINANCIAL reasons also start with
    "R365", so a plain prefix test would blame the weekly-report data for a
    financial-coverage failure."""
    return reason.startswith("R365") and not reason.startswith("R365 FINANCIAL")


def _r365_gate(r: dict) -> tuple[list, list]:
    """R365's own trust gate. PURE: (fails, warns) from an _r365_block dict.

    Never consults Revel reconciliation. Every reason starts with "R365" so
    blocked_domain_context can attribute it.
    """
    fails, warns = [], []
    if not r or r.get("available") is None:
        return ["R365 availability could not be determined for this period"], warns
    unc = r.get("uncovered_dates_in_scope") or {}
    if not r.get("available"):
        why = []
        if unc.get("before_coverage_start"):
            why.append(f"R365 history starts {r.get('coverage_start')}; nothing "
                       "earlier is loaded")
        if unc.get("after_latest_loaded"):
            why.append(f"the latest loaded R365 date is {r.get('latest_daily_date')}; "
                       f"R365 is ingested weekly ({r.get('ingest_schedule')}), next "
                       f"window {r.get('next_ingest_window')}")
        fails.append("R365 has no loaded data for this store and period"
                     + (" (" + "; ".join(why) + ")" if why else ""))
        return fails, warns

    weeks = r.get("weeks_in_scope") or []
    partial = r.get("partial_weeks_in_scope") or []
    provisional = r.get("provisional_weeks_in_scope") or []
    if provisional:
        warns.append("R365 week(s) " + ", ".join(provisional) + " in this scope are "
                     "PROVISIONAL (loaded by the daily sync, not yet verified; data "
                     f"through {r.get('latest_provisional_date')}): label every such "
                     "figure provisional with its dates, it may still change; never call "
                     "it final or compare a week-to-date total with a full week")
    if weeks and len(partial) == len(weeks):
        fails.append("R365 week(s) " + ", ".join(partial) + " are PARTIAL (missing "
                     "stores/days or daily-vs-weekly reconciliation failed); no "
                     "COMPLETE R365 week covers this scope")
    elif partial:
        warns.append("R365 week(s) " + ", ".join(partial) + " in this scope are "
                     "PARTIAL: exclude them or label them partial; missing store-days "
                     "are unknown, not zero")
    if unc.get("before_coverage_start") or unc.get("after_latest_loaded"):
        warns.append(f"R365 covers only {r.get('covered_dates_in_scope')} of the "
                     f"{r.get('requested_dates')} requested dates (loaded R365 range "
                     f"{r.get('coverage_start')}..{r.get('latest_daily_date')}). "
                     "Answer for the covered dates only and label the coverage as "
                     "partial; do not extrapolate the missing dates")
    gaps = r.get("store_missing_dates_in_scope") or []
    if gaps:
        warns.append("R365 has no row for one or more expected stores on "
                     + ", ".join(gaps[:10]) + ("..." if len(gaps) > 10 else "")
                     + "; those store-days are unknown, not zero")
    special = r.get("special_status_days_in_scope") or []
    if special:
        warns.append("R365 day_status is not NORMAL on: " + ", ".join(
            f"{x['store']} {x['business_date']} {x['day_status']}" for x in special)
            + ". These are genuine zero-trading days; say so, and exclude them "
              "from normal-operating-day comparisons")
    refresh_failed = [w["week_start"] for w in weeks if w.get("latest_refresh_failed")]
    if refresh_failed:
        warns.append("R365 refresh failed for week(s) " + ", ".join(refresh_failed)
                     + "; the figures are from the previous successful load")
    return fails, warns


# ── R365 FINANCIAL (GL expenses from the R365 source API) ───────────────────
# Pulled daily at 07:00 America/Chicago by r365-financial-ingest.timer, after
# the source system's own 06:00 sync. The grain is the AYG fiscal period, so a
# scope is only meaningful when it is made of whole periods.
R365_FIN_INGEST_HOUR = 7                 # mirrors systemd/r365-financial-ingest.timer
R365_FIN_MAX_AGE_HOURS = 30              # one missed daily pull is worth a warning
R365_FIN_METRIC_AVAILABILITY = {
    "period_expense": True, "verified_categories_only": True,
    # GL data is posted per accounting date but published per fiscal period.
    "hourly": False, "daily": False, "weekly": False,
    "unverified_categories": False,
    # Detail lines exist in v_r365_financial_transaction_llm (accounting dates).
    "transaction_detail": True,
}
R365_FIN_SEMANTICS = [
    "expense_amount is approved GL expense in dollars for a whole fiscal period.",
    "has_posting = false / data_status NO_ACTIVITY means NO POSTING in the period: "
    "NEVER $0 and not missing source data. List those stores separately.",
    "Only VERIFIED categories appear (ELECTRICITY, GAS, WATER, RENT, "
    "REPAIRS_MAINTENANCE); CANDIDATE/UNMAPPED accounts (telephone, waste, "
    "insurance, storage rent, ...) have no trusted category figure.",
    "Period grain only: never split a period figure into days, weeks or hours.",
    "A CURRENT period (source_data_status PARTIAL) is incomplete; never compare "
    "it with a closed period's total.",
]

_R365_FIN_COVERAGE_SQL = """
SELECT fiscal_year, period_number, period_label, period_start, period_end,
       period_status, analytics_category, source_data_status,
       expected_store_count, stores_with_posting, stores_without_posting,
       source_last_sync_at, source_sync_stale, latest_refresh_failed, loaded_at,
       reconciliation_ok
  FROM v_r365_financial_coverage_llm
 ORDER BY period_start, analytics_category
"""

_R365_FIN_CALENDAR_SQL = """
SELECT fiscal_year, period_number, period_label, start_date, end_date
  FROM v_ayg_business_periods_llm
 WHERE start_date < %(end)s::date AND end_date >= %(start)s::date
 ORDER BY start_date
"""

_R365_FIN_NO_POSTING_SQL = """
SELECT p.store_name, p.period_label, p.analytics_category,
       EXISTS (SELECT 1 FROM v_r365_financial_transaction_llm t
                WHERE t.establishment_id = p.establishment_id
                  AND t.analytics_category = p.analytics_category) AS ever_posted
  FROM v_r365_financial_period_llm p
 WHERE p.period_start >= %(start)s::date AND p.period_end < %(end)s::date
   AND (%(est)s::int IS NULL OR p.establishment_id = %(est)s::int)
   AND NOT p.has_posting
 ORDER BY p.period_start, p.analytics_category, p.store_name
"""


def _r365_fin_block(cur, establishment_id, period_start, period_end, now=None):
    """R365 FINANCIAL coverage/trust profile for one scope. Reads only the
    allowlisted financial views and the fiscal calendar, as laynes_ro."""
    start_d, end_d = date.fromisoformat(period_start), date.fromisoformat(period_end)
    params = {"est": establishment_id, "start": period_start, "end": period_end}
    cur.execute(_R365_FIN_CALENDAR_SQL, params)
    cal = [dict(r) for r in cur.fetchall()]
    cur.execute(_R365_FIN_COVERAGE_SQL)
    cov = [dict(r) for r in cur.fetchall()]
    cur.execute(_R365_FIN_NO_POSTING_SQL, params)
    no_posting = [dict(r) for r in cur.fetchall()]

    loaded = {(c["fiscal_year"], c["period_number"]) for c in cov}
    aligned = bool(cal) and cal[0]["start_date"] == start_d \
        and cal[-1]["end_date"] == end_d - timedelta(days=1)
    in_scope = [c for c in cov
                if c["period_start"] < end_d and c["period_end"] >= start_d]
    not_loaded = [f"FY{p['fiscal_year']} {p['period_label']}" for p in cal
                  if (p["fiscal_year"], p["period_number"]) not in loaded]
    last_load = max((c["loaded_at"] for c in cov if c["loaded_at"]), default=None)
    now = now or datetime.now(ZoneInfo("America/Chicago"))
    age_h = ((now - last_load).total_seconds() / 3600) if last_load else None

    def iso(d):
        return d.isoformat() if d else None

    def refresh(c):
        st, code, why = R365_FRESH.period_refresh_state(
            period_end=c["period_end"], today=now.date(), now=now, loaded_at=c["loaded_at"],
            period_open=c["period_status"] == "CURRENT",
            source_complete=(None if c["source_data_status"] is None
                             else c["source_data_status"] == "COMPLETE"),
            reconciliation_ok=c.get("reconciliation_ok"),
            refresh_failed=bool(c["latest_refresh_failed"]))
        return st, why

    return {
        "available": bool(in_scope),
        "source": ("v_r365_financial_period_llm (VERIFIED stores and VERIFIED "
                   "categories only), v_r365_financial_coverage_llm"),
        "grain": "store x AYG fiscal period x analytics category",
        "scope_is_whole_periods": aligned,
        "calendar_periods_in_scope": len(cal),
        "periods_in_scope": [{
            "fiscal_year": c["fiscal_year"], "period_label": c["period_label"],
            "period_start": iso(c["period_start"]), "period_end": iso(c["period_end"]),
            "period_status": c["period_status"],
            "analytics_category": c["analytics_category"],
            "source_data_status": c["source_data_status"],
            "stores_with_posting": c["stores_with_posting"],
            "stores_without_posting": c["stores_without_posting"],
            "expected_store_count": c["expected_store_count"],
            "latest_refresh_failed": c["latest_refresh_failed"],
            # FINAL / PROVISIONAL / STALE / UNVERIFIED (r365_financial_freshness)
            "refresh_state": refresh(c)[0],
            "refresh_state_reason": refresh(c)[1],
            "loaded_at": iso(c["loaded_at"]),
        } for c in in_scope],
        "calendar_periods_not_loaded": not_loaded,
        "no_posting_in_scope": [f"{r['store_name']} {r['period_label']} "
                                f"{r['analytics_category']}" for r in no_posting],
        # stores with NO line of that category in the whole loaded GL history:
        # "no identifiable posting", never explained as billing timing
        "no_identifiable_posting": sorted({f"{r['store_name']} {r['analytics_category']}"
                                           for r in no_posting if not r["ever_posted"]}),
        "verified_categories": sorted({c["analytics_category"] for c in cov}),
        "loaded_period_range": ([f"FY{cov[0]['fiscal_year']} {cov[0]['period_label']}",
                                 f"FY{cov[-1]['fiscal_year']} {cov[-1]['period_label']}"]
                                if cov else None),
        "last_refreshed_at": iso(last_load),
        "refresh_age_hours": round(age_h, 1) if age_h is not None else None,
        "source_sync_stale": any(c["source_sync_stale"] for c in in_scope),
        "refresh_schedule": (f"daily {R365_FIN_INGEST_HOUR:02d}:00 America/Chicago, after "
                             "the R365 source's 06:00 sync"),
        "metric_availability": dict(R365_FIN_METRIC_AVAILABILITY),
        "semantics": list(R365_FIN_SEMANTICS),
    }


R365_FIN_CATEGORY_WORDS = {"ELECTRICITY": "electricity", "GAS": "gas", "WATER": "water",
                           "RENT": "rent", "REPAIRS_MAINTENANCE": "repairs & maintenance"}


def r365_fin_category_word(category: str) -> str:
    return R365_FIN_CATEGORY_WORDS.get(category, category.lower().replace("_", " "))


def _split_store_category(entry: str) -> tuple[str, str]:
    """'LCF Downtown Houston WATER' -> ('LCF Downtown Houston', 'WATER')."""
    store, _, category = entry.rpartition(" ")
    return store, category


R365_FIN_DATE_RULE = (
    "DATES: state exact dates only, in this form: \"Previous posting: Sep 9 (P9). Next "
    "posting: Oct 9 (P11). P10 ran Sep 10-Oct 7.\" Never state a relative day count "
    "(\"one day before\", \"two days into\", \"the day after\") unless SQL computed it "
    "-- do not do date arithmetic yourself. Never call a posting overdue, late or "
    "missed.")
R365_FIN_FRAME_RULE = (
    "FIRST: describe postings, amounts, dates and store coverage only. Do not mention "
    "usage or consumption at all, in either direction -- the GL has none -- and report "
    "what the rows show, not what they are not. ")


def r365_fin_result_note(gate_meta, sql: str | None = None) -> str | None:
    """A short R365 FINANCIAL note attached to a run_sql result. PURE.

    The gate's warnings only reach the model through check_data, which a plain
    period question may skip, and prompt-only wording rules showed run-to-run
    variance; the note puts them next to the rows. It names, per store, the
    exact wording for a period-only gap ("had no GAS posting in P10") and
    reserves "no identifiable posting" for stores with no line of the category
    in the whole loaded history. When the SQL names categories ('GAS', ...),
    only those are listed. Detail-line results get the date rule.
    """
    gate_meta = gate_meta or {}
    f = gate_meta.get("r365_financial") or {}
    freshness = r365_fin_freshness_note(f)
    note = _r365_fin_result_note_body(gate_meta, f, sql)
    if freshness:
        return freshness + (" " + note if note else "")
    return note


def r365_fin_freshness_note(f: dict) -> str | None:
    """PURE. One sentence per non-FINAL period in scope, so a stale or provisional
    figure is never shown without its label."""
    parts = []
    for p in f.get("periods_in_scope") or []:
        st = p.get("refresh_state")
        lbl = f"FY{p['fiscal_year']} {p['period_label']}"
        if st == "STALE":
            parts.append(f"{lbl} figures are STALE -- last loaded {(p.get('loaded_at') or '?')[:10]}; "
                         "they may be missing later postings and must not be presented as current.")
        elif st == "PROVISIONAL":
            parts.append(f"{lbl} figures are PROVISIONAL and can still change.")
        elif st == "UNVERIFIED":
            parts.append(f"{lbl} figures are UNVERIFIED ({p.get('refresh_state_reason')}).")
    if not parts:
        return None
    return "R365 FINANCIAL DATA STATE: " + " ".join(dict.fromkeys(parts))


def _r365_fin_result_note_body(gate_meta, f, sql):
    no_posting = list(f.get("no_posting_in_scope") or [])
    no_ident = list(f.get("no_identifiable_posting") or [])
    named = {c for c in f.get("verified_categories") or [] if sql and f"'{c}'" in sql}
    if named:
        no_posting = [e for e in no_posting if _split_store_category(e)[1] in named]
        no_ident = [e for e in no_ident if _split_store_category(e)[1] in named]
    if not no_posting:
        if gate_meta.get("r365_financial_detail"):
            return (R365_FIN_FRAME_RULE + "R365 FINANCIAL lines. A store or period with no line here had NO "
                    "POSTING -- never write $0, zero expense or spent nothing for it. "
                    "\"No identifiable <category> posting\" is only for a store with no "
                    "line of that category in the whole loaded history. For such a store "
                    "your ENTIRE remark on cause is: \"The available accounting data does "
                    "not establish why.\" -- add no examples, guesses or lists of what it "
                    "might or might not be. Explain a gap only from the dates of the lines "
                    "you queried. "
                    + R365_FIN_DATE_RULE)
        return None
    ident = set(no_ident)
    period_only, unidentified = [], []
    for e in no_posting:
        rest, category = _split_store_category(e)
        store, period = _split_store_category(rest)
        word = r365_fin_category_word(category)
        if f"{store} {category}" in ident:
            unidentified.append(f"\"No identifiable {word} posting was found in R365 "
                                f"for {store}.\"")
        else:
            period_only.append(f"\"{store} had no {word} posting in {period}\"")
    note = (R365_FIN_FRAME_RULE + "NO POSTING is not $0: never write \"$0\", \"contributed $0\", \"zero "
            "expense\" or \"spent nothing\" for a store with no posting, and never count "
            "it as 0 in a total or a change. In a period comparison say \"N stores had a "
            "posting in P9 but no posting in P10\" and report like-for-like stores "
            "separately.")
    if period_only:
        note += (" PERIOD-ONLY GAPS (these stores DO have earlier postings, so never call "
                 "them \"no identifiable\"): say " + "; ".join(sorted(set(period_only)))
                 + ".")
    if unidentified:
        note += (" NO IDENTIFIABLE POSTING in the whole loaded GL history (the only stores "
                 "that phrase may be used for): say " + " ".join(sorted(set(unidentified)))
                 + " Your ENTIRE remark on cause is: \"The available accounting data does "
                 "not establish why.\" -- add no examples, guesses or lists of what it might "
                 "or might not be, and do NOT apply the posting-timing caveat to it.")
    note += (" Posting timing is one possibility, not a finding: explain a specific "
             "store's gap only from its queried adjacent posting dates. Until you have "
             "queried them, your ONLY remark on timing is: \"The difference may reflect "
             "posting timing, but that is not established from this result alone.\" -- do "
             "not call timing likely, plausible, probable or the driver of a change, and "
             "offer no other cause. " + R365_FIN_DATE_RULE)
    return note

def _r365_fin_gate(f: dict) -> tuple[list, list]:
    """R365 FINANCIAL's own trust gate. PURE. Every reason starts with
    "R365 FINANCIAL" so it is never attributed to R365 operational or Revel."""
    fails, warns = [], []
    if not f or f.get("available") is None:
        return ["R365 FINANCIAL availability could not be determined for this scope"], warns
    if not f.get("calendar_periods_in_scope"):
        fails.append("R365 FINANCIAL is organised by the official AYG fiscal calendar, "
                     "which is defined for FY2026 and FY2027 only; this range has no "
                     "official fiscal period, so no period expense can be given (do not "
                     "estimate one)")
        return fails, warns
    if not f.get("scope_is_whole_periods"):
        fails.append("R365 FINANCIAL data exists per AYG fiscal period only; declare whole "
                     "periods (period_start = a period's start_date, period_end_exclusive = "
                     "a period's end_date + 1). It cannot be split into days, weeks or hours")
        return fails, warns
    if not f.get("available"):
        fails.append("R365 FINANCIAL has no loaded period in this scope (loaded: "
                     + (" .. ".join(f.get("loaded_period_range") or []) or "none") + ")")
        return fails, warns
    if f.get("calendar_periods_not_loaded"):
        warns.append("R365 FINANCIAL is not loaded for " + ", ".join(
            f["calendar_periods_not_loaded"]) + "; answer for the loaded periods only")
    partial = sorted({f"FY{p['fiscal_year']} {p['period_label']}"
                      for p in f.get("periods_in_scope") or []
                      if p["source_data_status"] != "COMPLETE"
                      or p["period_status"] == "CURRENT"})
    if partial:
        warns.append("R365 FINANCIAL period(s) " + ", ".join(partial) + " are still open "
                     "or not fully loaded at the source (PARTIAL): label them partial and "
                     "never compare them with a closed period's total")
    if f.get("no_posting_in_scope"):
        warns.append("R365 FINANCIAL found NO POSTING for: " + "; ".join(
            f["no_posting_in_scope"]) + ". Report them as NO POSTING -- never $0 and not "
            "missing source data -- list them separately, exclude them from totals' "
            "store counts, and explain a gap only from posting dates (UTILITY POSTING "
            "SEMANTICS), never by guessing")
    if f.get("no_identifiable_posting"):
        warns.append("R365 FINANCIAL has NO IDENTIFIABLE POSTING in the whole loaded GL "
                     "history for: " + "; ".join(f["no_identifiable_posting"]) + ". Say "
                     "\"No identifiable <category> posting was found in R365 for <store>.\" "
                     "(e.g. \"No identifiable electricity posting ...\") -- do NOT "
                     "attribute it to billing timing, and give no reason: not $0, and "
                     "no possible cause named or ruled out")
    failed = sorted({f"FY{p['fiscal_year']} {p['period_label']}"
                     for p in f.get("periods_in_scope") or [] if p["latest_refresh_failed"]})
    if failed:
        warns.append("R365 FINANCIAL refresh failed for " + ", ".join(failed)
                     + "; the figures are from the previous successful load")
    age = f.get("refresh_age_hours")
    if age is not None and age > R365_FIN_MAX_AGE_HOURS:
        warns.append(f"R365 FINANCIAL was last refreshed {age} hours ago (expected "
                     f"{f.get('refresh_schedule')}); recent postings may be missing")
    if f.get("source_sync_stale"):
        warns.append("R365 FINANCIAL: the source system reported its own sync as stale")
    by_state: dict[str, dict[str, str]] = {}
    for p in f.get("periods_in_scope") or []:
        st = p.get("refresh_state")
        if st == "UNVERIFIED" and p.get("latest_refresh_failed"):
            continue    # already warned above ("refresh failed ... previous successful load")
        if st in ("STALE", "PROVISIONAL", "UNVERIFIED"):
            by_state.setdefault(st, {})[f"FY{p['fiscal_year']} {p['period_label']}"] = \
                p.get("refresh_state_reason") or ""
    for lbl, why in sorted((by_state.get("STALE") or {}).items()):
        warns.append(f"R365 FINANCIAL {lbl} is STALE ({why}). Say these figures are NOT "
                     f"current, give the last load date, and never present them as final or "
                     f"compare them as if complete")
    for lbl, why in sorted((by_state.get("PROVISIONAL") or {}).items()):
        warns.append(f"R365 FINANCIAL {lbl} is PROVISIONAL ({why}): label the figures "
                     "provisional -- they can still change")
    for lbl, why in sorted((by_state.get("UNVERIFIED") or {}).items()):
        warns.append(f"R365 FINANCIAL {lbl} is UNVERIFIED ({why}): do not present its figures "
                     "as verified")
    return fails, warns


_R365_FIN_DETAIL_SCOPE_SQL = """
SELECT count(*)                                                   AS approved_lines,
       count(*) FILTER (WHERE source_quality = 'MIGRATED_SUMMARY')  AS migrated_lines,
       count(*) FILTER (WHERE fiscal_year IS NULL)                 AS pre_calendar_lines
  FROM v_r365_financial_transaction_llm
 WHERE accounting_date >= %(start)s::date AND accounting_date < %(end)s::date
   AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)
"""

_R365_FIN_DETAIL_RANGE_SQL = """
SELECT min(accounting_date) AS first_date, max(accounting_date) AS last_date
  FROM v_r365_financial_transaction_llm
"""

# For every fiscal period lying wholly inside the scope: per store and VERIFIED
# category, the Approved lines must add up to the period summary exactly.
_R365_FIN_DETAIL_RECON_SQL = """
WITH per AS (
    SELECT fiscal_year, period_number FROM v_ayg_business_periods_llm
     WHERE start_date >= %(start)s::date AND end_date < %(end)s::date
), t AS (
    SELECT x.establishment_id, x.fiscal_year, x.period_number, x.analytics_category,
           sum(x.expense_amount) AS s
      FROM v_r365_financial_transaction_llm x JOIN per USING (fiscal_year, period_number)
     WHERE x.analytics_category IS NOT NULL
       AND (%(est)s::int IS NULL OR x.establishment_id = %(est)s::int)
     GROUP BY 1, 2, 3, 4
), p AS (
    SELECT f.establishment_id, f.fiscal_year, f.period_number, f.analytics_category,
           f.expense_amount AS s
      FROM v_r365_financial_period_llm f JOIN per USING (fiscal_year, period_number)
     WHERE f.has_posting
       AND (%(est)s::int IS NULL OR f.establishment_id = %(est)s::int)
)
SELECT count(*)                                         AS pairs,
       count(*) FILTER (WHERE t.s IS DISTINCT FROM p.s) AS differences
  FROM p FULL JOIN t USING (establishment_id, fiscal_year, period_number, analytics_category)
"""


def _r365_fin_detail_block(cur, establishment_id, period_start, period_end):
    """Coverage and summary reconciliation for a GL detail-line scope. Reads
    only the allowlisted financial views and the calendar, as laynes_ro."""
    params = {"est": establishment_id, "start": period_start, "end": period_end}
    cur.execute(_R365_FIN_DETAIL_RANGE_SQL)
    rng = dict(cur.fetchone())
    cur.execute(_R365_FIN_DETAIL_SCOPE_SQL, params)
    sc = dict(cur.fetchone())
    cur.execute(_R365_FIN_DETAIL_RECON_SQL, params)
    rc = dict(cur.fetchone())
    cur.execute("SELECT max(loaded_at) AS t FROM v_r365_financial_coverage_llm")
    last = cur.fetchone()["t"]
    start_d, end_d = date.fromisoformat(period_start), date.fromisoformat(period_end)
    first, lastd = rng["first_date"], rng["last_date"]
    overlaps = bool(first) and start_d <= lastd and end_d > first
    return {
        "available": overlaps,
        "source": "v_r365_financial_transaction_llm (Approved lines, VERIFIED stores)",
        "grain": "one row per GL detail line; accounting_date, no time of day",
        "loaded_date_range": [first.isoformat(), lastd.isoformat()] if first else None,
        "approved_lines_in_scope": sc["approved_lines"],
        "migrated_summary_lines_in_scope": sc["migrated_lines"],
        "pre_calendar_lines_in_scope": sc["pre_calendar_lines"],
        "reconciliation": {"store_period_category_pairs": rc["pairs"],
                           "differences": rc["differences"],
                           "scope": "fiscal periods wholly inside the scope"},
        "last_refreshed_at": last.isoformat() if last else None,
        "metric_availability": {"hourly": False, "time_of_day": False,
                                "unapproved_by_default": False},
    }


def _r365_fin_detail_gate(d: dict) -> tuple[list, list]:
    """GL detail-line trust gate. PURE. Reasons start "R365 FINANCIAL DETAIL"."""
    fails, warns = [], []
    if not d or d.get("available") is None:
        return ["R365 FINANCIAL DETAIL availability could not be determined"], warns
    if not d.get("available"):
        rng = d.get("loaded_date_range")
        fails.append("R365 FINANCIAL DETAIL has no GL lines loaded for this date range "
                     f"(loaded accounting dates: {rng[0]}..{rng[1]})" if rng else
                     "R365 FINANCIAL DETAIL has no GL lines loaded at all")
        return fails, warns
    rc = d.get("reconciliation") or {}
    if rc.get("differences"):
        fails.append(f"R365 FINANCIAL DETAIL lines do not reconcile to the period summary "
                     f"for {rc['differences']} store/period/category value(s) in this scope; "
                     "the transaction detail is not complete for it and must not be "
                     "presented as the make-up of the period total")
    if d.get("migrated_summary_lines_in_scope"):
        warns.append(f"R365 FINANCIAL DETAIL: {d['migrated_summary_lines_in_scope']} line(s) "
                     "in scope are MIGRATED_SUMMARY history (HIST DATA IMPORT journal "
                     "entries through 2026-03-25): migrated P&L lines, not original bills -- "
                     "say the transaction detail there is reduced")
    if d.get("pre_calendar_lines_in_scope"):
        warns.append("R365 FINANCIAL DETAIL: lines dated before FY2026 have no fiscal "
                     "period (no official calendar); group them by accounting date only")
    if not d.get("approved_lines_in_scope"):
        warns.append("R365 FINANCIAL DETAIL: no Approved line matches this store and date "
                     "range: that is NO POSTING -- not $0 and not missing source data")
    return fails, warns


def meta_extract(establishment_id, period_start: str, period_end: str) -> dict:
    """Structured completeness/trust profile for one analysis scope.

    period_end is exclusive. establishment_id None means all stores.
    Reads only allowlisted analytics relations as the read-only role.
    """
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            tz = ZoneInfo("America/Chicago")
            params = {
                "est": establishment_id,
                "start": period_start,
                "end": period_end,
                "ts_start": datetime.combine(date.fromisoformat(period_start),
                                             datetime.min.time(), tzinfo=tz),
                "ts_end": datetime.combine(date.fromisoformat(period_end),
                                           datetime.min.time(), tzinfo=tz),
                "nonind": _suspected_non_individual_ids(),
            }
            cur.execute(_META_SQL, params)
            r = dict(cur.fetchone())

            deep = {"order_item_rows": None, "duplicate_order_item_ids": None,
                    "orphan_order_items": None, "cat_items": None,
                    "cat_mapped_items": None, "cat_hist_items": None,
                    "cat_revenue": None, "cat_mapped_revenue": None,
                    "cat_hist_revenue": None, "chan_orders": None,
                    "chan_mapped": None, "chan_mismatch": None,
                    "chan_rev": None, "chan_mapped_rev": None,
                    "ident_txn": None, "ident_cust": None, "ident_nonind": None,
                    "orders_with_payment": None,
                    "orders_without_payment": None, "split_tender_count": None,
                    "refunded_payment_count": None,
                    "loy_evidence": None, "loy_registered": None, "loy_reward": None,
                    "loy_aov_evidence": None, "loy_aov_none": None,
                    "lab_hours": None, "lab_cost": None, "lab_missing_wage": None,
                    "lab_shifts": None, "lab_open_shifts": None}
            deep_evaluated = int(r["order_rows"] or 0) <= _DEEP_SCOPE_ROW_LIMIT
            if deep_evaluated:
                cur.execute(_DEEP_SQL, params)
                deep.update(dict(cur.fetchone()))

            advisory_evaluated = (
                int(r["order_rows"] or 0) <= _ADVISORY_SCOPE_ROW_LIMIT)
            if advisory_evaluated:
                cur.execute(_LOYALTY_LABOR_SQL, params)
                deep.update(dict(cur.fetchone()))

            _cohort_block = _cohort_context(establishment_id)
            # A savepoint, because a failed HME read otherwise aborts the
            # whole transaction and every later query in this Revel profile
            # fails with it -- one HME problem must never break a Revel answer.
            cur.execute("SAVEPOINT hme_ctx")
            try:
                _hme = _hme_block(cur, establishment_id, period_start, period_end)
                cur.execute("RELEASE SAVEPOINT hme_ctx")
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT hme_ctx")
                # HME is additive context: if it cannot be read, the rest of the
                # profile must still be produced. Never silently claim HME is
                # absent -- say the status is unknown.
                _hme = {"available": None, "status": "unavailable",
                        "reason": f"{type(e).__name__}", "per_day": [],
                        "missing_verified_stores": None}
            if establishment_id is None:
                store = "ALL STORES"
            else:
                cur.execute("SELECT name FROM establishments WHERE id = %s",
                            (establishment_id,))
                row = cur.fetchone()
                store = row["name"] if row else f"unknown ({establishment_id})"
    finally:
        conn.rollback()
        conn.close()

    _refund_obs = _refund_observations_all_time()
    computed = float(r["computed_total"] or 0)
    reference = float(r["reference_total"] or 0)
    delta = round(computed - reference, 2)
    delta_pct = _pct(delta, reference)

    # Only days that have actually happened can be expected to hold orders.
    # Without this clamp, any question about the current month fails the gate
    # for "missing" days that are simply in the future.
    chicago_today = datetime.now(ZoneInfo("America/Chicago")).date()
    end_effective = min(date.fromisoformat(period_end), chicago_today + timedelta(days=1))
    start_d = date.fromisoformat(period_start)
    expected_days = max(0, (end_effective - start_d).days)
    missing_days = max(0, expected_days - int(r["days_with_data"] or 0))

    latest = r["latest_source_ts"]
    lag_h = None
    if latest is not None:
        lag_h = round((datetime.now(latest.tzinfo) - latest).total_seconds() / 3600.0, 1)

    real_no_items = int(r["real_orders_without_items"] or 0)
    real = int(r["real_count"] or 0)
    join_integrity_pct = round((real - real_no_items) / real * 100.0, 3) if real else None

    meta = {
        "scope": {
            "establishment_id": establishment_id,
            "store_name": store,
            "period_start": period_start,
            "period_end_exclusive": period_end,
            "period_end_effective": end_effective.isoformat(),
            "period_in_progress": end_effective < date.fromisoformat(period_end),
            "source_timezone": "America/Chicago",
            "business_day_definition": (
                "calendar day in America/Chicago, derived from orders_v2.created_date; "
                "late-night orders after midnight belong to the following calendar day"),
        },
        "volumes": {
            "order_rows": int(r["order_rows"] or 0),
            "real_count": real,
            "empty_count": int(r["empty_count"] or 0),
            "comp_count": int(r["comp_count"] or 0),
            "deleted_count": int(r["deleted_count"] or 0),
            "order_item_rows": deep["order_item_rows"],
            "payment_rows": int(r["payment_rows"] or 0),
        },
        "integrity": {
            "duplicate_order_ids": int(r["duplicate_order_ids"] or 0),
            "duplicate_order_item_ids": deep["duplicate_order_item_ids"],
            "orphan_order_items": deep["orphan_order_items"],
            "item_side_checks_evaluated": deep_evaluated,
            "real_orders_without_items": real_no_items,
            "order_to_item_join_integrity_pct": join_integrity_pct,
        },
        "freshness": {
            "latest_source_timestamp": _jsonable(r["latest_source_ts"]),
            "latest_ingested_at": _jsonable(r["latest_ingested_at"]),
            "source_lag_hours": lag_h,
            "expected_days_in_period": expected_days,
            "days_with_data": int(r["days_with_data"] or 0),
            "missing_business_days": missing_days,
        },
        "reconciliation": {
            "basis": _RECON_BASIS,
            "computed_total": round(computed, 2),
            "reference_total": round(reference, 2),
            "delta_dollars": delta,
            "delta_pct": delta_pct,
            # delta_pct is ALREADY in percentage points: 0.0293 means 0.0293%,
            # not 2.93%. A model once read it as "2.9%", a hundredfold error on
            # a number used to judge whether the data can be trusted at all, so
            # the units are stated and a ready-to-quote string is supplied.
            "delta_pct_units": ("percentage points; 0.0293 means 0.0293%, "
                                "NOT 2.93% -- do not multiply by 100"),
            "delta_pct_display": (None if delta_pct is None
                                  else f"{delta_pct:+.4f}%"),
            "delta_pct_rounded_display": (None if delta_pct is None
                                          else f"{delta_pct:+.2f}%"),
            "tolerance_pct": RECON_TOLERANCE_PCT,
            "status": None,      # filled by _reconcile
        },
        "mappings": {
            "product_category_mapping": {
                "version": "none",
                "status": ("unavailable: 0 of %d products carry a category_id"
                           % int(r["product_count"] or 0))
                          if not int(r["product_with_category"] or 0) else "partial",
                "confidence": "none" if not int(r["product_with_category"] or 0) else "low",
            },
            "channel_mapping": {
                "version": "dining_option_v1",
                "status": "available: orders_v2.dining_option -> drive-through / in-store / third-party",
                "confidence": "high",
            },
        },
        "entree_classification": {
            "entrees": float(r["entrees"] or 0),
            "orders_fully_resolved": int(r["entree_resolved_orders"] or 0),
            "coverage_pct": round(
                (r["entree_resolved_orders"] or 0) / real * 100.0, 2) if real else None,
            "unresolved_line_items": int(r["entree_unresolved_items"] or 0),
            "entrees_per_real_check": round(float(r["entrees"] or 0) / real, 4) if real else None,
            "min_coverage_pct": ENTREE_COVERAGE_MIN_PCT,
            "floor_coverage_pct": ENTREE_COVERAGE_FLOOR_PCT,
            "source": "product_analysis_classification (maintained); products "
                      "without a verified classification never count as entrées, "
                      "so entree_count is a floor, not an estimate",
        },
        "payment_linkage": {
            "orders_with_payment": (None if deep["orders_with_payment"] is None
                                    else int(deep["orders_with_payment"])),
            "orders_without_payment": (None if deep["orders_without_payment"] is None
                                       else int(deep["orders_without_payment"])),
            "payment_capture_rate": (
                round(deep["orders_with_payment"] / real * 100.0, 2)
                if deep["orders_with_payment"] is not None and real else None),
            "split_tender_count": (None if deep["split_tender_count"] is None
                                   else int(deep["split_tender_count"])),
            "refunded_payment_count": (None if deep["refunded_payment_count"] is None
                                       else int(deep["refunded_payment_count"])),
            "refund_observations_all_time": _refund_obs,
            "refund_path_validated": (None if _refund_obs is None
                                      else _refund_obs > 0),
            "refund_caveat": (
                None if _refund_obs is None or _refund_obs > 0 else
                "No refunded = true record has ever been observed anywhere in "
                "payments_v2, so the refund-positive path is NOT empirically "
                "validated. Report the observed count, state that no positive "
                "refund sample exists yet, and do NOT call refund detection "
                "high confidence. This does not mean refunds are impossible."),
            # pay moved to the advisory gate, so this must track THAT gate.
            # Reporting deep_evaluated here would claim the block was
            # computed for 100k-250k scopes where it no longer is.
            "evaluated": advisory_evaluated,
            "not_evaluated_reason": (None if advisory_evaluated else
                "scope exceeds the advisory row limit, so payment linkage was "
                "not computed. ADVISORY only -- the A12 reconciliation status is "
                "unaffected and the FAIL-critical integrity checks still ran."),
            "payment_type_mapping_status": "unavailable",
            "payment_type_mapping_confidence": "none",
            "payment_type_mapping": {
                "version": "none",
                "status": "unavailable",
                "confidence": "none",
                "reason": "no verified code-to-name mapping exists: Revel's "
                          "PaymentType resource returns zero rows, the Payment "
                          "schema declares payment_type as a plain integer with "
                          "no enum, and other_payment_type is NULL on every row. "
                          "Circumstantial behaviour (code 2 always carries a "
                          "card_type, code 1 accounts for all cash change) is "
                          "NOT sufficient to assign names. Report codes as "
                          "'payment type code N' -- never infer cash or card.",
            },
            "note": "REAL orders are expected to have a payment. EMPTY and COMP "
                    "orders legitimately have none -- absence is not lost revenue.",
        },
        "identity": {
            "status": "identity_captured_loyalty_tracked_separately",
            "evaluated": advisory_evaluated,
            "not_evaluated_reason": (None if advisory_evaluated else
                "scope exceeds the advisory row limit, so identity capture was not "
                "computed. ADVISORY only -- the A12 reconciliation status is "
                "unaffected and the FAIL-critical integrity checks still ran."),
            "identity_field_source": "orders_v2.customer_id",
            "loyalty_membership": (
                "SEPARATE CONCEPT, tracked in its own block. Order-level "
                "loyalty EVIDENCE is safely ingested (see meta['loyalty']); "
                "this identity block does not measure it. has_loyalty_payload "
                "TRUE = 'loyalty evidence present'; FALSE = 'no loyalty "
                "evidence observed', which must NEVER be read as "
                "non-membership -- a member who does not identify at the till "
                "is indistinguishable from a non-member here. A customer_id "
                "says an order was linked to a customer record and says "
                "NOTHING about membership, so identity capture and the loyalty "
                "evidence rate are different measurements of different fields "
                "and must never be merged. No membership roster exists: a "
                "person's complete historical membership status cannot be "
                "established from this data."),
            "real_transactions": real,
            "identified_transactions": (
            None if deep["ident_txn"] is None else int(deep["ident_txn"])),
            "unidentified_transactions": (
            None if deep["ident_txn"] is None
            else real - int(deep["ident_txn"])),
            "identity_capture_rate": _pct_of(deep["ident_txn"], real),
            "heuristic_status": ("suspected_non_individual is an evidence-led "
                                 "heuristic, NOT a verified business rule; those "
                                 "IDs have not been manually confirmed"),
            "reporting_rule": ("report RAW identified-ID figures and the figures "
                               "after excluding suspected non-individual IDs "
                               "TOGETHER; the filtered view never replaces the raw "
                               "one without disclosure"),
            "distinct_identified_customers": (
            None if deep["ident_cust"] is None else int(deep["ident_cust"])),
            "suspected_non_individual_ids": (
            None if deep["ident_nonind"] is None else int(deep["ident_nonind"])),
            "selection_bias_status": "material" if (
            deep["ident_txn"] is not None and real
            and (int(deep["ident_txn"]) / real) < 0.30) else "check_capture_rate",
            "advisory_only": True,
            "limitations": (
            "identity_capture_rate is ADVISORY and never affects the A12 "
            "reconciliation status -- data completeness and identity "
            "completeness are different things. Identified customers are a "
            "self-selected subset and are NOT all customers; total unique "
            "guests cannot be determined. Anonymous means unknown, NOT "
            "non-member, and identity is NOT loyalty membership -- the "
            "identity capture rate and the loyalty evidence rate are separate "
            "measurements of different fields and must never be merged. "
            "Order-level loyalty evidence IS now ingested; see the loyalty "
            "block. Some identified accounts "
            "are suspected marketplace accounts rather than people -- check "
            "suspected_non_individual before any per-customer average."),
            },
        "loyalty": {
            "status": ("evidence_ingested" if deep["loy_evidence"] is not None
                       else "not_evaluated_scope_too_large"),
            "source": "v_order_loyalty_context (Order.gift_reward_data, PII stripped)",
            "denominator": "REAL orders in this scope",
            "real_orders": real,
            "evidence_orders": (None if deep["loy_evidence"] is None
                                else int(deep["loy_evidence"])),
            "registered_orders": (None if deep["loy_registered"] is None
                                  else int(deep["loy_registered"])),
            "reward_use_orders": (None if deep["loy_reward"] is None
                                  else int(deep["loy_reward"])),
            "evidence_rate_pct": _pct_of(deep["loy_evidence"], real),
            "aov_loyalty_evidence": (None if deep["loy_aov_evidence"] is None
                                     else float(deep["loy_aov_evidence"])),
            "aov_no_loyalty_evidence": (None if deep["loy_aov_none"] is None
                                        else float(deep["loy_aov_none"])),
            "terminology": ("has_loyalty_payload TRUE = 'loyalty evidence "
                            "present'; FALSE = 'no loyalty evidence observed'. "
                            "NEVER say 'loyalty customers vs non-loyalty "
                            "customers' or 'members vs non-members'."),
            "advisory_only": True,
            "limitations": (
                "Absence of loyalty evidence does NOT prove non-membership: a "
                "member who does not identify at the till is indistinguishable "
                "from a non-member here. Evidence covers a MINORITY of orders "
                "(~5% network-wide, 3.3%-9.1% by store), so the evidence subset "
                "is self-selected and never represents all guests. The AOV "
                "difference is OBSERVATIONAL and confounded by that selection "
                "-- it does not show loyalty causes higher spend. No loyalty "
                "customer key is exposed, so per-member counts, repeat-member "
                "visits and per-member value cannot be computed. This block is "
                "ADVISORY and never affects the A12 reconciliation status."),
        },
        "labor": {
            "status": ("available" if deep["lab_hours"] is not None
                       else "not_evaluated_scope_too_large"),
            "source": "v_labor_daily_context (TimeSheetEntry; no employee identity)",
            "labor_hours": (None if deep["lab_hours"] is None
                            else float(deep["lab_hours"])),
            "estimated_labor_cost": (None if deep["lab_cost"] is None
                                     else float(deep["lab_cost"])),
            "labor_pct_sales": (
                round(float(deep["lab_cost"]) / computed * 100.0, 2)
                if deep["lab_cost"] is not None and computed else None),
            "sales_per_labor_hour": (
                round(computed / float(deep["lab_hours"]), 2)
                if deep["lab_hours"] else None),
            "orders_per_labor_hour": (
                round(real / float(deep["lab_hours"]), 2)
                if deep["lab_hours"] else None),
            "shifts_started": (None if deep["lab_shifts"] is None
                               else int(deep["lab_shifts"])),
            "missing_wage_shift_count": (None if deep["lab_missing_wage"] is None
                                         else int(deep["lab_missing_wage"])),
            "open_shift_count": (None if deep["lab_open_shifts"] is None
                                 else int(deep["lab_open_shifts"])),
            "break_data_status": "unavailable",
            "sales_basis": "REAL orders, final_total",
            "advisory_only": True,
            "limitations": (
                "BREAKS ARE NOT RECORDED, so labor_hours is elapsed clocked "
                "time (clock_out - clock_in) and INCLUDES any unpaid break "
                "taken -- it OVERSTATES paid-worked time by an unknown amount "
                "and is not verified paid time. estimated_labor_cost is hours x "
                "role wage and EXCLUDES overtime premiums, employer taxes, "
                "burden and benefits: it is NOT payroll cost and must not be "
                "called what the business paid. Labour is aggregated by "
                "establishment and business_date/hour and CANNOT be attributed "
                "to individual orders. No staffing target exists, so over- or "
                "understaffing is NOT derivable -- report labour intensity, not "
                "a diagnosis. Open shifts contribute no hours, so the current "
                "day is incomplete. This block is ADVISORY and never affects "
                "the A12 reconciliation status."),
        },
        "channel_mapping": {
            "status": "ordering_pattern_verified_service_mode_unverified",
            "evaluated": advisory_evaluated,
            "not_evaluated_reason": (None if advisory_evaluated else
                "scope exceeds the advisory row limit, so channel mapping was not "
                "computed. ADVISORY only -- the A12 reconciliation status is "
                "unaffected and the FAIL-critical integrity checks still ran."),
            "source": "orders_v2.dining_option (+ web_order corroboration)",
            "group_meaning": ("web_associated / non_web_associated describes how "
                              "the order reached the POS. It is NOT a service "
                              "mode: it does not establish drive-thru, dine-in, "
                              "takeout or delivery."),
            "service_mode_mapping": "unavailable",
            "group_confidence": "verified_structural",
            "name_confidence": "project_convention_unverified",
            "historical_verified": True,
            "mapped_order_pct": _pct_of(deep["chan_mapped"], deep["chan_orders"]),
            "mapped_revenue_pct": _pct_of(deep["chan_mapped_rev"], deep["chan_rev"]),
            "unknown_order_count": (
                None if deep["chan_orders"] is None
                else int(deep["chan_orders"]) - int(deep["chan_mapped"])),
            "unknown_revenue": (
                None if deep["chan_rev"] is None
                else round(float(deep["chan_rev"]) - float(deep["chan_mapped_rev"]), 2)),
            "limitations": (
                "No Revel source names these codes -- every candidate endpoint "
                "404s and the Order schema declares dining_option as a bare "
                "integer. The on/off-premise GROUP is verified by web_order and "
                "payments.online agreeing independently; the NAMES are this "
                "project's own convention, which even defines codes 105/106 that "
                "have never occurred. Report the raw code. A numerical match to "
                "an earlier report does not verify the semantics."),
        },
        "misring_detection": {
            "status": "signal_only",
            "methodology": ("orders where the code's usual web association and "
                            "the web_order flag disagree on the record"),
            "finding_type": "metadata_inconsistency",
            "confidence": "suspected_only",
            "suspected_count": deep["chan_mismatch"],
            "suspected_pct": _pct_of(deep["chan_mismatch"], deep["chan_orders"]),
            "limitations": ("A single contradicting field is NOT proof of a "
                            "mis-ring. It is a record-keeping inconsistency, not "
                            "an established fact about how food was served. "
                            "Report it quantified, never as a confirmed "
                            "operational finding or an accusation."),
        },
        "channel_price_index": {
            "status": "unavailable",
            "methodology": "same product_id across channels, realised unit price",
            "comparability_coverage": (
                "insufficient: only 6 products were sold under both channel "
                "groups at Nederland in June 2026, with 1-2 sales each on the "
                "smaller side"),
            "limitations": (
                "The catalogue carries channel-specific duplicate product "
                "records (A5), so differently-numbered products must not be "
                "treated as the same item. price is a UNIT price and "
                "pure_sales = price x quantity excluding tax, but 8% of "
                "standalone lines diverge (discounts), so realised price needs "
                "care even within one channel."),
        },
        "category_mapping": {
            "status": "current_only",
            "evaluated": advisory_evaluated,
            "not_evaluated_reason": (None if advisory_evaluated else
                "scope exceeds the advisory row limit, so category coverage was not "
                "computed. ADVISORY only -- the A12 reconciliation status is "
                "unaffected and the FAIL-critical integrity checks still ran."),
            "source": "revel_product_api (Product.category)",
            "confidence": "verified_current",
            "historical_verified": False,
            "mapped_item_pct": _pct_of(deep["cat_mapped_items"], deep["cat_items"]),
            "mapped_revenue_pct": _pct_of(deep["cat_mapped_revenue"], deep["cat_revenue"]),
            "historically_verified_item_pct": _pct_of(deep["cat_hist_items"], deep["cat_items"]),
            "historically_verified_revenue_pct": _pct_of(
                deep["cat_hist_revenue"], deep["cat_revenue"]),
            "unmapped_item_count": (
                None if deep["cat_items"] is None
                else int(deep["cat_items"]) - int(deep["cat_mapped_items"])),
            "unmapped_revenue": (
                None if deep["cat_revenue"] is None
                else round(float(deep["cat_revenue"])
                           - float(deep["cat_mapped_revenue"]), 2)),
            "hierarchy_status": "parent_child available from product_categories",
            "coverage_thresholds_pct": {"state_normally": 95, "state_with_caveat": 80},
            "limitations": (
                "Category is verified for TODAY. The raw archive holds no Product "
                "snapshot older than 2026-09-02, so a past assignment is only "
                "verified where the product was not edited after the sale "
                "(historical_category_verified). Never derived from "
                "product_class, which is a different namespace."),
        },
        "store_cohort": _cohort_block,
        "time": {
            "source_timezone": "America/Chicago",
            "timestamp_semantics": (
                "Revel returns naive America/Chicago wall-clock; stored as UTC "
                "timestamptz. Verified against the live Revel API, 4/4 exact."),
            "transaction_timestamp": "orders_v2.created_date",
            "business_date_method": "local_calendar_date",
            "business_date_confidence": "limited",
            "business_date_note": (
                "No authoritative rollover rule exists: orders_v2 has no "
                "business-date column, and Revel's BusinessDay resource covers "
                "only 1 of 12 stores usefully. Post-midnight trade is 3.15% of "
                "REAL orders network-wide, so the choice matters for late-night "
                "stores -- disclose it rather than asserting a cutoff."),
            "weekday_convention": "ISO-8601 Monday=1..Sunday=7 (local_weekday_iso)",
            "weekday_convention_warning": (
                "features_*_v2.day_of_week is Monday=0..Sunday=6; "
                "PostgreSQL EXTRACT(dow) is Sunday=0. Three conventions."),
            "daypart_mapping_status": "unavailable",
            "relative_date_resolution": "application-side America/Chicago",
            "today_local": chicago_now().date().isoformat(),
            # Supplied so an answer never has to recall what day a scope
            # boundary fell on.
            "period_start_weekday_iso": date.fromisoformat(period_start).isoweekday(),
            "period_start_weekday_name": date.fromisoformat(period_start).strftime("%A"),
            "period_end_inclusive": (date.fromisoformat(period_end)
                                     - timedelta(days=1)).isoformat(),
            "period_end_inclusive_weekday_name": (
                (date.fromisoformat(period_end) - timedelta(days=1)).strftime("%A")),
        },
        # 0-100 scale, matching identity.identity_capture_rate and every other
        # rate in this payload. It was a 0-1 fraction while the A11 block used
        # 0-100, i.e. the same name meaning two different things -- exactly the
        # scale hazard that produced a hundredfold reporting error before.
        "identity_capture_rate": round(float(r["identity_capture_rate"] or 0) * 100.0, 2),
        "unavailable_metrics": UNAVAILABLE_METRIC_KEYS,
        "warnings": [],
    }
    meta["hme"] = _hme
    return _reconcile(meta)


def _reconcile(meta: dict) -> dict:
    """Apply the gate. Sets reconciliation.status and appends warnings.

    FAIL stops analysis. WARN is reserved for conditions that are real but do
    not compromise the requested figures -- it never means "probably fine".
    """
    rec = meta["reconciliation"]
    vol, integ, fresh = meta["volumes"], meta["integrity"], meta["freshness"]
    fails: list[str] = []       # FAIL: analysis must not proceed
    warns: list[str] = []       # WARN: real, scope-specific, non-material
    notes: list[str] = []       # advisories: permanent dataset traits, not status

    if vol["order_rows"] == 0:
        fails.append("no orders exist for this store and period")

    d = rec["delta_pct"]
    if rec["reference_total"] == 0 and rec["computed_total"] > 0:
        fails.append("no payment records exist for this period, so the sales "
                     "total cannot be reconciled against any reference")
    elif d is not None and abs(d) > RECON_TOLERANCE_PCT:
        fails.append(
            f"sales reconciliation is off by {d:+.2f}% "
            f"(${rec['delta_dollars']:+,.2f}); tolerance is "
            f"±{RECON_TOLERANCE_PCT}%. Orders and payments disagree by more "
            "than rounding, which usually means a partial or interrupted sync")
    elif d is not None and abs(d) > RECON_WARN_PCT:
        warns.append(f"reconciliation delta {d:+.2f}% is within tolerance but "
                     "larger than typical; treat totals as approximate")

    if fresh["missing_business_days"] > 0:
        fails.append(
            f"{fresh['missing_business_days']} of "
            f"{fresh['expected_days_in_period']} business days have no orders "
            "at all; the period is incomplete")

    lag = fresh["source_lag_hours"]
    if lag is not None and lag > FRESHNESS_MAX_LAG_HOURS:
        fails.append(
            f"newest order in this store's data is {lag:.0f}h old, beyond the "
            f"{FRESHNESS_MAX_LAG_HOURS}h nightly-sync limit; a sync run was "
            "missed and recent activity is absent")

    if not integ.get("item_side_checks_evaluated", True):
        warns.append(
            "scope too large to cross-check line items; duplicate and orphan "
            "item scans were skipped. Order-level figures are still reconciled "
            "and join integrity is still measured -- narrow to one store or a "
            "shorter period for the full item-level check")

    if integ["duplicate_order_ids"]:
        fails.append(f"{integ['duplicate_order_ids']} duplicate order ids -- "
                     "every count and total would be inflated")
    if integ["duplicate_order_item_ids"]:
        fails.append(f"{integ['duplicate_order_item_ids']} duplicate order-item "
                     "ids -- item counts and product mix would be inflated")
    if integ["orphan_order_items"]:
        fails.append(f"{integ['orphan_order_items']} order-items reference "
                     "orders that are not present; item-level analysis would "
                     "silently under-count")

    ji = integ["order_to_item_join_integrity_pct"]
    if ji is not None and ji < 99.0:
        fails.append(f"only {ji:.2f}% of REAL orders have line items; "
                     "basket and product analysis is not safe")

    # The two below are properties of this dataset in every period, not defects
    # in this scope. They belong in the payload so the model reasons correctly,
    # but they must not move the gate -- if they did, every scope would be WARN
    # and the status would stop meaning anything.
    if meta["identity_capture_rate"] < 25.0:
        notes.append(
            f"identity captured on only "
            f"{meta['identity_capture_rate']:.1f}% of REAL transactions -- "
            "customer-level conclusions are selection-biased, not representative")

    # A3 entrée coverage. An advisory, not a gate condition: unreviewed products
    # make entree_count a floor, which changes how an entrée answer must be
    # worded, but it does not make the period's sales figures untrustworthy.
    ec = meta.get("entree_classification") or {}
    cov = ec.get("coverage_pct")
    if cov is not None and vol["real_count"]:
        if cov < ENTREE_COVERAGE_FLOOR_PCT:
            notes.append(
                f"entree classification covers only {cov:.1f}% of REAL orders "
                f"(floor {ENTREE_COVERAGE_FLOOR_PCT}%); "
                f"{ec['unresolved_line_items']} line items are unreviewed, so "
                "entree_count is a FLOOR and is understated by an unknown "
                "amount. Do not state entrees per check as fact for this scope "
                "-- give the floor, say what is unresolved, and stop there")
        elif cov < ENTREE_COVERAGE_MIN_PCT:
            notes.append(
                f"entree classification covers {cov:.1f}% of REAL orders "
                f"(target {ENTREE_COVERAGE_MIN_PCT}%); entree figures are a "
                "lower bound, say so when quoting them")

    empty_share = vol["empty_count"] / vol["order_rows"] if vol["order_rows"] else 0
    if empty_share > 0.10:
        notes.append(
            f"{empty_share * 100:.0f}% of raw order rows are EMPTY tickets "
            "(POS artifacts). Counts must use txn_class='REAL' or they overstate "
            "transactions")

    rec["status"] = "FAIL" if fails else ("WARN" if warns else "PASS")
    meta["blocking_reasons"] = fails
    meta["warnings"] = warns
    meta["advisories"] = notes
    meta["analysis_permitted"] = not fails
    return meta


# ── A12 hard enforcement ───────────────────────────────────────────────────
# The gate cannot depend on the model choosing to call check_data first: a
# model that skips it would analyse ungated. So every run_sql that touches
# business data must declare its scope, and the server reconciles that scope
# itself before the SQL reaches the database. check_data remains available for
# inspection but is no longer the trust boundary.

# Relations that carry no transactional history: store list, product catalogue,
# store cohort metadata, external weather. Reading these cannot produce a
# business conclusion about a period, so they need no reconciliation. This is a
# named list, never a category or a prefix rule -- a new fact table must be
# added deliberately, and defaults to gated.
_REFERENCE_RELATIONS = frozenset({
    "establishments", "products", "weather_daily", "v_store_cohort",
    # Per-store HME freshness/status: dates and status codes, no business
    # figures, so there is no period to reconcile.
    "v_hme_store_status_llm",
    # Current product -> category reference. Safe to leave ungated because it
    # reads only the mapping table and the product catalogue -- no order, item
    # or payment row -- so there is no period to reconcile. The HISTORICAL view
    # (v_order_items_category_context) joins order_items_v2 and stays gated.
    "v_product_category_current",
    # Whole-history aggregate behaviour per OPAQUE key: no per-order rows, no
    # dates to scope, no PII, no revenue. Gating it as business data was a
    # mistake -- the model was told to query it standalone, then rejected for
    # not declaring a period it has no column for. The per-order view
    # (v_order_identity_context) stays gated.
    "v_identity_profile",
    # The fiscal calendar has no store, no revenue and no period to declare --
    # it IS the period definition. Gating it would be circular: the model could
    # not look up P10's dates without first declaring the dates of P10.
    "v_ayg_business_periods_llm",
    # R365 week coverage: which Thursday->Wednesday weeks are loaded and whether
    # each is COMPLETE. No store row, no money. Gating it would be circular in
    # the same way -- "last week" for R365 is resolved FROM this view.
    "v_r365_completeness_llm",
    # R365 FINANCIAL coverage (which periods are loaded, how many stores had a
    # posting) and the chart of accounts (names and mapping status, no
    # amounts). The assistant learns from these which categories are trusted
    # and that rent etc. are not -- gating them would be circular.
    "v_r365_financial_coverage_llm", "v_r365_financial_account_llm",
})

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def blocked_domain_context(meta: dict, question_domains) -> dict:
    """Structured summary of what CAN and cannot be answered, for one final call.

    When a required domain fails its own trust gate the comparison is dead: no
    amount of further SQL will make an untrusted source trustworthy. The
    observed failure mode was the model probing scope after scope hunting for a
    usable one -- 12 check_data calls, zero run_sql, 146 s. This hands it the
    verdict once, with the trusted side preserved so the answer is still useful.
    """
    doms = sorted(normalise_domains(question_domains))
    out = {"question_domains": doms, "blocked": True,
           "blocking_reasons": list(meta.get("blocking_reasons") or []),
           "warnings": list(meta.get("warnings") or []),
           "scope": meta.get("scope"),
           "instruction": (
               "A required data source failed its trust gate. Do NOT run further "
               "SQL and do NOT retry other stores or dates -- the same gate "
               "applies to every scope for this source. Explain which source is "
               "unusable and why, report whatever the TRUSTED sources below can "
               "still tell the user, and stop.")}

    if DOMAIN_HME in doms:
        h = meta.get("hme") or {}
        hme_failed = any("HME" in r for r in out["blocking_reasons"])
        out["hme"] = {
            "trusted": not hme_failed and bool(h.get("available")),
            "latest_business_date": h.get("latest_business_date"),
            "freshness_status": h.get("freshness_status"),
            "freshness_reason": h.get("freshness_reason"),
            "expected_business_date": h.get("expected_business_date"),
            "next_expected_business_date": h.get("next_expected_business_date"),
            "next_ingest_window": h.get("next_ingest_window"),
            "per_day": h.get("per_day"),
            "incomplete_days": h.get("incomplete_days"),
            "unreconciled_days": h.get("unreconciled_days"),
            "missing_verified_stores": h.get("missing_verified_stores"),
            "unverified_store_days": ((h.get("store_day_trust") or {})
                                      .get("unverified_store_days")),
            "store_level_only": bool(hme_failed) and all(
                r.startswith(HME_STORE_UNVERIFIED_PREFIX)
                for r in out["blocking_reasons"] if "HME" in r),
        }
        if out["hme"]["store_level_only"]:
            out["hme"]["store_level_note"] = (
                "HME is blocked ONLY because this store's own rows for the named "
                "dates did not verify. Say exactly which dates and why; HME for "
                "other dates, and for other stores, is not affected by this check.")
            out["instruction"] += (" Exception for HME: this failure is specific "
                                   "to the store-days in hme.unverified_store_days "
                                   "-- do not tell the user HME is unusable in "
                                   "general.")
    if DOMAIN_R365 in doms:
        r = meta.get("r365") or {}
        r365_failed = any(_is_r365_ops_reason(x) for x in out["blocking_reasons"])
        out["r365"] = {
            "trusted": not r365_failed and bool(r.get("available")),
            "coverage_start": r.get("coverage_start"),
            "latest_daily_date": r.get("latest_daily_date"),
            "latest_complete_week_start": r.get("latest_complete_week_start"),
            "latest_complete_week_end": r.get("latest_complete_week_end"),
            "freshness_status": r.get("freshness_status"),
            "next_ingest_window": r.get("next_ingest_window"),
            "weeks_in_scope": r.get("weeks_in_scope"),
            "partial_weeks_in_scope": r.get("partial_weeks_in_scope"),
            "uncovered_dates_in_scope": r.get("uncovered_dates_in_scope"),
        }
    if DOMAIN_R365_FIN in doms:
        f = meta.get("r365_financial") or {}
        fin_failed = any(x.startswith("R365 FINANCIAL")
                         and not x.startswith("R365 FINANCIAL DETAIL")
                         for x in out["blocking_reasons"])
        out["r365_financial"] = {
            "trusted": not fin_failed and bool(f.get("available")),
            "scope_is_whole_periods": f.get("scope_is_whole_periods"),
            "loaded_period_range": f.get("loaded_period_range"),
            "verified_categories": f.get("verified_categories"),
            "periods_in_scope": f.get("periods_in_scope"),
            "no_posting_in_scope": f.get("no_posting_in_scope"),
            "no_identifiable_posting": f.get("no_identifiable_posting"),
            "last_refreshed_at": f.get("last_refreshed_at"),
        }
    if DOMAIN_R365_FIN_DETAIL in doms:
        d = meta.get("r365_financial_detail") or {}
        det_failed = any(x.startswith("R365 FINANCIAL DETAIL")
                         for x in out["blocking_reasons"])
        out["r365_financial_detail"] = {
            "trusted": not det_failed and bool(d.get("available")),
            "loaded_date_range": d.get("loaded_date_range"),
            "approved_lines_in_scope": d.get("approved_lines_in_scope"),
            "reconciliation": d.get("reconciliation"),
        }
    if DOMAIN_REVEL in doms:
        rec = meta.get("reconciliation") or {}
        fresh = meta.get("freshness") or {}
        # Revel's reasons are the ones no other domain claimed. R365 reasons
        # all start "R365"; without this filter an R365 coverage failure would
        # be reported to the model as a Revel sales failure.
        revel_reasons = [r for r in out["blocking_reasons"]
                         if "HME" not in r and not r.startswith("R365")]
        out["revel"] = {
            "trusted": not revel_reasons,
            "reason": revel_reasons[0] if revel_reasons else None,
            "reconciliation_delta_pct": rec.get("delta_pct"),
            "reconciliation_status": rec.get("status"),
            "freshness_lag_hours": fresh.get("source_lag_hours"),
            "order_rows": (meta.get("volumes") or {}).get("order_rows"),
        }
    if DOMAIN_LABOR in doms:
        out["labor"] = _labor_trust(meta.get("labor") or {})
    if DOMAIN_REVEL in doms and not out["revel"]["trusted"]:
        # The Revel gate is per scope. Saying "the same gate applies to every
        # scope" made the model refuse every store when one scope failed.
        out["instruction"] = (
            "The Revel order/payment reconciliation FAILED FOR THIS SCOPE ONLY "
            "(see scope). It says nothing about other stores or periods: a "
            "network FAIL does not mean every store failed, and a network PASS "
            "does not verify any single store. Do NOT run further SQL. If "
            "store_breakdown is present, it holds each store's OWN verdict for "
            "this period: report figures only for stores with revel_status "
            "PASS, list each FAIL store separately with its "
            "failure_category_meaning and failure_reasons, and give no "
            "transaction, sales or per-labour-hour figure for a failed store. "
            "If you add up verified stores, use verified_stores_subtotal and "
            "its label verbatim -- never call it the network total unless "
            "all_stores_verified is true. Labour hours are independent of this "
            "reconciliation: report them where labour is trusted, with the "
            "labour caveats. Never compute a ratio yourself.")
    return out


def _attach_store_breakdown(blocked: dict, meta: dict, cache: dict | None) -> None:
    """On a Revel failure, hand the final (tool-less) call every store's own
    verdict for the same period, so a multi-store question gets a partial
    report instead of a blanket refusal. Never raises: a breakdown that
    cannot be computed is reported as such and the refusal stands."""
    rv = blocked.get("revel")
    if not rv or rv.get("trusted"):
        return
    sb = meta.get("store_breakdown")
    if sb is None:
        sc = meta.get("scope") or {}
        try:
            sb = revel_store_breakdown(sc["period_start"], sc["period_end_exclusive"],
                                       cache=cache)
        except (psycopg2.Error, KeyError, ValueError) as e:
            sb = {"error": str(e).strip()[:200]}
    blocked["store_breakdown"] = sb


def _labor_trust(lab: dict) -> dict:
    """Labour trust from the block's ACTUAL contract.

    Two producers exist: _labor_gate (labour-only questions) sets
    available=True/False; meta_extract's Revel-path block sets
    status='available' / 'not_evaluated_scope_too_large' and has no
    'available' key. Reading only lab.get('available') reported the Revel-path
    block as untrusted every time, so labour hours were withheld whenever the
    Revel gate failed -- even though they come from timesheets, not orders.
    """
    if "available" in lab:
        trusted = bool(lab.get("available"))
    else:
        trusted = lab.get("status") == "available"
    hours = lab.get("labor_hours")
    trusted = trusted and hours is not None
    out = {"trusted": trusted,
           "labor_hours": round(float(hours), 1) if trusted else None,
           "store_day_rows": lab.get("store_day_rows"),
           "open_shift_count": lab.get("open_shift_count"),
           "missing_wage_shift_count": lab.get("missing_wage_shift_count"),
           "caveats": ("labor_hours is elapsed clocked time and INCLUDES unpaid "
                       "breaks (break data is not recorded); estimated labour "
                       "cost is hours x wage and is NOT verified payroll "
                       "expense; open shifts contribute no hours.")}
    if not trusted:
        out["reason"] = ("labour scope too large to evaluate"
                         if lab.get("status") == "not_evaluated_scope_too_large"
                         else "no labour records for this store and period")
    return out


def _light_scope(cur, establishment_id, period_start, period_end) -> dict:
    """Minimal scope validity for a question that touches no Revel sales data.

    Deliberately cheap: it establishes that the store and dates are real and
    that the period is not in the future. It does NOT compute sales volumes,
    reconciliation, integrity, channel, category or loyalty blocks -- those are
    Revel-domain concerns and cost ~38 s, which is what made an HME-only
    question outlive nginx.
    """
    if establishment_id is None:
        store = "ALL STORES"
    else:
        cur.execute("SELECT name FROM establishments WHERE id = %s", (establishment_id,))
        row = cur.fetchone()
        store = (row["name"] if row else f"unknown ({establishment_id})")
    chicago_today = datetime.now(ZoneInfo("America/Chicago")).date()
    start_d = date.fromisoformat(period_start)
    end_d = date.fromisoformat(period_end)
    return {
        "scope": {"establishment_id": establishment_id, "store": store,
                  "period_start": period_start, "period_end_exclusive": period_end,
                  "days": max(0, (end_d - start_d).days)},
        "scope_valid": start_d < end_d,
        "period_starts_in_future": start_d > chicago_today,
    }


def hme_unavailable_reason(hme: dict, period_start: str, period_end: str) -> str:
    """Why HME has no rows for a scope -- unmapped store vs missing ingestion.

    The old single sentence ("a store with no VERIFIED HME mapping has none at
    all") was given for Shepherd during the Oct-Nov 2026 HME outage, so the
    assistant told the user a mapped store was unmapped. A store is unmapped
    only when it is listed in unmapped_establishments; otherwise the store IS
    mapped and the data simply has not been ingested for the period.
    """
    cov = hme.get("mapped_store_coverage") or {}
    unmapped = cov.get("unmapped_establishments") or []
    in_scope = cov.get("revel_establishments_in_scope")
    latest = hme.get("latest_business_date") or "none"
    status = hme.get("freshness_status")
    if unmapped and in_scope is not None and len(unmapped) >= in_scope:
        return ("HME NOT MAPPED: this store has no VERIFIED HME mapping, so it has "
                "no HME drive-thru data at all (not zero cars)")
    # One mapped store in scope whose own ingestion was graded: say why.
    sts = [x for x in (hme.get("store_status") or [])
           if x.get("hme_mapping_status") == "VERIFIED"]
    if len(sts) == 1 and sts[0].get("latest_result_reason") in ("NO_ACCESS", "NO_DATA"):
        st = sts[0]
        own = st.get("latest_business_date") or "none"
        if st["latest_result_reason"] == "NO_ACCESS":
            return (f"HME NO ACCESS: {st.get('store_name')} IS mapped to HME, but the HME "
                    f"account does not return this store at all (not visible to the "
                    f"account as of the {st.get('latest_result_date')} ingestion); its "
                    f"latest loaded HME business date is {own}. Its drive-thru data is "
                    f"unavailable, not zero")
        return (f"HME NO DATA: {st.get('store_name')} IS mapped to HME and visible to the "
                f"account, but HME returned no rows for it (latest graded "
                f"{st.get('latest_result_date')}); its latest loaded HME business date "
                f"is {own}")
    end_incl = period_end
    try:
        end_incl = (date.fromisoformat(period_end) - timedelta(days=1)).isoformat()
    except (TypeError, ValueError):
        pass
    reason = (f"HME DATA NOT LOADED for {period_start}..{end_incl}: the store IS "
              f"mapped to HME, but HME ingestion has no rows for this period; the "
              f"latest loaded HME business date is {latest}")
    if status:
        reason += f" (HME freshness_status {status})"
    if unmapped:
        reason += f"; establishments {unmapped} are separately not mapped to HME"
    return reason


def _hme_store_day_phrase(store: str, items: list) -> str:
    """'LCF Mission Bend on 2026-11-03, 2026-11-06 (PARTIAL / RECONCILIATION_MISMATCH:
    this store's own check failed)' -- one store, its dates and their reasons."""
    by_reason: dict = {}
    for u in items:
        if u.get("store_result_reason") == "GOAL_UNVERIFIED":
            why = (f"{u.get('store_result_status')} / GOAL_UNVERIFIED: HME's goal report "
                   "counted a different number of cars than Performance Analysis, so this "
                   "store-day is provisional, not final")
        elif u.get("store_result_status"):
            why = f"{u['store_result_status']} / {u.get('store_result_reason')}"
            if u.get("store_check_failed"):
                why += ": this store's own check failed"
            elif u.get("day_check_failed"):
                why += ": a day-level check failed"
        else:
            why = ("no per-store result; its network run did not reconcile"
                   if u.get("grade_source") == "NETWORK_RUN" else "no ingestion run on record")
        by_reason.setdefault(why, []).append(u["business_date"])
    parts = [f"{', '.join(ds)} ({why})" for why, ds in by_reason.items()]
    return f"{store} on " + "; ".join(parts)


def _hme_store_trust_gate(hme: dict, unreconciled) -> tuple[list, list]:
    """Per-store-day trust (migration 65), applied ON TOP of the network gate.

    Mirrors the existing per-store rule for missing rows:
      * single-store scope: an unverified store-day is a FAIL for that scope;
      * network scope: each unverified store-day is named with its reason and
        must be excluded from (or labelled unverified in) any figure -- a sum
        that includes it is never a verified total. It does not block the
        stores whose rows verified.
    Store-days on a date that already failed NETWORK reconciliation are covered
    by that FAIL and are not repeated. A block without the key (older callers)
    is left to the network gate; a block whose trust lookup failed refuses.
    """
    trust = hme.get("store_day_trust")
    if trust is None:
        return [], []
    if not trust.get("available"):
        return [HME_STORE_TRUST_UNKNOWN + "; HME figures cannot be shown as verified"], []
    skip = set(unreconciled or [])
    items = [u for u in trust.get("unverified_store_days") or []
             if u.get("business_date") not in skip]
    if not items:
        return [], []
    by_store: dict = {}
    for u in items:
        by_store.setdefault(u.get("store_name") or f"store {u.get('establishment_id')}",
                            []).append(u)
    phrase = "; ".join(_hme_store_day_phrase(n, xs) for n, xs in by_store.items())
    if hme.get("scope_establishment_id") is not None:
        return [HME_STORE_UNVERIFIED_PREFIX + " for " + phrase
                + ". Those store-days are UNVERIFIED and must not be presented as "
                  "verified. Name these dates and their reason; other dates for this "
                  "store and other stores are not affected by this check"], []
    return [], [HME_STORE_UNVERIFIED_PREFIX + " for " + phrase
                + ". The server removes those store-days from every HME query "
                  "result, so any HME total over those dates is a VERIFIED SUBSET, "
                  "never a complete or network total -- name each excluded "
                  "store-day with its reason. The other stores' rows for those "
                  "dates verified and remain usable"]


HME_SERVER_EXCLUSION_PREFIX = "Data note (server-enforced): HME drive-thru figures"


def hme_server_exclusions(gate_meta, sql: str) -> list:
    """Unverified HME store-days that run_sql's trust rewrite removed from this
    statement's scope: every unverified store-day in the declared scope that is
    not already on a network-unreconciled date (those dates fail the gate, so
    such a statement never runs). Empty when the statement reads no HME fact
    view."""
    if not gate_meta:
        return []
    try:
        if not hme_trust_sql.reads_fact_view(sql):
            return []
    except Exception:  # unparseable SQL never reached the database
        return []
    h = gate_meta.get("hme") or {}
    skip = set(h.get("unreconciled_days") or [])
    return [{k: u.get(k) for k in ("establishment_id", "store_name", "business_date",
                                    "store_result_status", "store_result_reason",
                                    "grade_source", "store_check_failed",
                                    "day_check_failed")}
            for u in ((h.get("store_day_trust") or {}).get("unverified_store_days") or [])
            if u.get("business_date") not in skip]


def _hme_exclusion_phrase(items: list) -> str:
    by_store: dict = {}
    seen = set()
    for u in sorted(items, key=lambda x: (str(x.get("store_name")), x["business_date"])):
        key = (u.get("establishment_id"), u["business_date"])
        if key in seen:
            continue
        seen.add(key)
        by_store.setdefault(u.get("store_name") or f"store {u.get('establishment_id')}",
                            []).append(u)
    return "; ".join(_hme_store_day_phrase(n, xs) for n, xs in by_store.items())


def hme_exclusion_note(items: list) -> str:
    return (HME_SERVER_EXCLUSION_PREFIX + " exclude store-days whose own "
            "reconciliation is not verified: " + _hme_exclusion_phrase(items)
            + ". Any HME total that covers those dates is a VERIFIED SUBSET of "
              "stores, not a complete network total.")


def _hme_trust_guard_final(text: str, steps: list) -> str:
    """Last, deterministic pass: if any executed statement had unverified HME
    store-days removed by the server, the answer always says so, whatever the
    model wrote."""
    items = [u for st in steps for u in (st.get("hme_store_days_excluded") or [])]
    if not items or not text or not text.strip():
        return text
    steps.append({"sql": None, "row_count": None, "error": None,
                  "hme_trust_guard": {"action": "note_appended",
                                      "store_days": sorted({(u.get("establishment_id"),
                                                             u["business_date"])
                                                            for u in items})}})
    return text + "\n\n" + hme_exclusion_note(items)


def _hme_gate(hme: dict, period_start: str, period_end: str) -> tuple[list, list]:
    """HME's own trust gate. Returns (fails, warns).

    This is the HME domain's full check -- nothing here is weakened. What
    changed is only that it is applied INSTEAD of, not on top of, the Revel
    sales gate when the question touches no Revel data.
    """
    fails, warns = [], []
    if not hme or hme.get("available") is None:
        fails.append("HME availability could not be determined for this period")
        return fails, warns
    if not hme.get("available"):
        fails.append(hme_unavailable_reason(hme, period_start, period_end))
        return fails, warns

    days = hme.get("per_day") or []
    requested = {d["business_date"] for d in days}
    # A VERIFIED store absent for a date makes store-level answers for that date
    # untrustworthy: that is a FAIL, not a warning.
    missing_verified = hme.get("missing_verified_stores") or []
    if missing_verified:
        fails.append("HME has no row for this store on "
                     + ", ".join(missing_verified)
                     + "; its drive-thru answers for those dates are not "
                       "trustworthy (unknown, not zero)")
    # Network scope: stores the source did not return are named, with their
    # reason, and excluded -- they do not block the stores that did return.
    for u in hme.get("unavailable_stores_in_scope") or []:
        if hme.get("missing_verified_stores"):
            break
        warns.append(
            f"HME UNAVAILABLE for {u.get('store_name')} on "
            f"{len(u.get('missing_loaded_dates') or [])} loaded date(s) "
            f"({(u.get('missing_loaded_dates') or [''])[0]}.."
            f"{(u.get('missing_loaded_dates') or [''])[-1]}; reason "
            f"{u.get('latest_result_reason') or 'not returned by HME'}; latest loaded "
            f"{u.get('latest_business_date')}). Report it as unavailable, exclude it, and "
            f"never call a sum over the remaining stores the network total")
    unreconciled = hme.get("unreconciled_days") or []
    if unreconciled:
        fails.append("HME cross-source reconciliation failed on "
                     + ", ".join(unreconciled)
                     + "; drive-thru figures for those dates are not reconciled")
    sf, sw = _hme_store_trust_gate(hme, unreconciled)
    fails += sf
    warns += sw
    # Absent OUT_OF_SCOPE stores are a known, accepted condition: the mapped
    # stores are still complete, so this warns rather than blocks.
    incomplete = hme.get("incomplete_days") or []
    if incomplete:
        warns.append("the HME source day was INCOMPLETE on "
                     + ", ".join(incomplete)
                     + " (expected stores absent). Mapped-store figures are "
                       "usable, but do not describe the HME source as complete")
    if not requested:
        fails.append("no HME business dates fall inside the requested period")
    return fails, warns


def _labor_gate(establishment_id, period_start, period_end) -> tuple[dict, list, list]:
    """Labour availability for the scope. Advisory, as it has always been."""
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            cur.execute("""
                SELECT count(*) AS day_rows,
                       count(DISTINCT establishment_id) AS stores,
                       sum(labor_hours) AS labor_hours
                  FROM v_labor_daily_context
                 WHERE business_date >= %(start)s::date
                   AND business_date <  %(end)s::date
                   AND (%(est)s::int IS NULL OR establishment_id = %(est)s::int)""",
                        {"est": establishment_id, "start": period_start,
                         "end": period_end})
            row = dict(cur.fetchone())
    finally:
        conn.rollback()
        conn.close()
    block = {
        "available": bool(row["day_rows"]),
        "source": "v_labor_daily_context (no employee identity)",
        "store_day_rows": int(row["day_rows"] or 0),
        "stores_with_labor": int(row["stores"] or 0),
        "labor_hours": (None if row["labor_hours"] is None
                        else float(row["labor_hours"])),
        "limitations": ("labor_hours is elapsed clocked time and INCLUDES unpaid "
                        "breaks; estimated cost is hours x wage and is NOT "
                        "payroll. Advisory only."),
    }
    fails = [] if block["available"] else [
        "no labour records exist for this store and period"]
    return block, fails, []


# ─── Per-store Revel verdicts ───────────────────────────────────────────────
# A network scope is ONE reconciliation over the sum of every store, and a sum
# proves nothing about its parts in either direction:
#   * a week failed network-wide because two stores had orders without
#     items, yet most stores reconciled on their own -- and the assistant
#     refused every store.
#   * after the repair the same network PASSES while two stores still fail
#     on their own: their errors cancel in the sum.
# So any multi-store answer must use each store's OWN verdict. This computes
# all of them in two set-based statements, on the identical A12 basis and
# tolerance as meta_extract/_reconcile (REAL final_total from
# v_orders_classified vs v_payments_daily_v2 by Chicago business_date).
#
# Checks applied per store, mirroring _reconcile's FAIL conditions: no orders;
# no payments; |delta| > RECON_TOLERANCE_PCT; missing business days; source
# lag > FRESHNESS_MAX_LAG_HOURS; duplicate order ids; < 99% of REAL orders
# with line items. The duplicate-item and orphan-item scans are not repeated:
# order_items_v2 has PRIMARY KEY (id) and a FOREIGN KEY to orders_v2, so both
# are structurally impossible there. run_sql against a single store still
# passes the full meta_extract gate on its own.
_STORE_BREAKDOWN_SQL = """
WITH scope AS MATERIALIZED (
    SELECT establishment_id, id, txn_class, final_total, item_count, business_date
    FROM v_orders_classified
    WHERE business_date >= %(start)s AND business_date < %(end)s
      AND (%(ests)s::int[] IS NULL OR establishment_id = ANY(%(ests)s::int[]))
),
o AS MATERIALIZED (
    SELECT establishment_id,
           COUNT(*)                                              AS order_rows,
           COUNT(*) - COUNT(DISTINCT id)                         AS duplicate_order_ids,
           COUNT(*) FILTER (WHERE txn_class = 'REAL')            AS real_count,
           COUNT(*) FILTER (WHERE txn_class = 'REAL' AND item_count = 0)
                                                                 AS real_without_items,
           ROUND(COALESCE(SUM(final_total) FILTER (WHERE txn_class = 'REAL'), 0), 2)
                                                                 AS computed_total,
           COUNT(DISTINCT business_date)                         AS days_with_data,
           COUNT(*) FILTER (WHERE txn_class = 'OTHER' AND final_total <> 0)
                                                                 AS money_orders_without_items,
           ROUND(COALESCE(SUM(final_total) FILTER (WHERE txn_class = 'OTHER'
                                                    AND final_total <> 0), 0), 2)
                                                                 AS money_without_items_total
    FROM scope GROUP BY establishment_id
),
p AS MATERIALIZED (
    SELECT establishment_id, ROUND(COALESCE(SUM(payment_amount), 0), 2) AS reference_total
    FROM v_payments_daily_v2
    WHERE business_date >= %(start)s AND business_date < %(end)s
      AND (%(ests)s::int[] IS NULL OR establishment_id = ANY(%(ests)s::int[]))
    GROUP BY establishment_id
),
l AS MATERIALIZED (
    SELECT establishment_id, COUNT(DISTINCT business_date) AS labor_days,
           SUM(labor_hours) AS labor_hours,
           SUM(open_shift_count) AS open_shift_count,
           SUM(missing_wage_shift_count) AS missing_wage_shift_count
    FROM v_labor_daily_context
    WHERE business_date >= %(start)s AND business_date < %(end)s
      AND (%(ests)s::int[] IS NULL OR establishment_id = ANY(%(ests)s::int[]))
    GROUP BY establishment_id
)
SELECT e.id AS establishment_id, e.name AS store_name,
       o.order_rows, o.duplicate_order_ids, o.real_count, o.real_without_items,
       o.computed_total, o.days_with_data, o.money_orders_without_items,
       o.money_without_items_total, p.reference_total,
       l.labor_days, l.labor_hours, l.open_shift_count, l.missing_wage_shift_count,
       (SELECT MAX(created_date) FROM orders_v2 ov WHERE ov.establishment_id = e.id)
                                                                 AS latest_source_ts
FROM establishments e
LEFT JOIN o ON o.establishment_id = e.id
LEFT JOIN p ON p.establishment_id = e.id
LEFT JOIN l ON l.establishment_id = e.id
WHERE (%(ests)s::int[] IS NULL OR e.id = ANY(%(ests)s::int[]))
  AND (o.establishment_id IS NOT NULL OR p.establishment_id IS NOT NULL
       OR l.establishment_id IS NOT NULL)
ORDER BY e.id
"""

# Only for stores that fail on the payments delta: are the payments FOR these
# orders present, just dated on another business day? That separates a
# date-boundary/payment-timing difference from missing data.
_STORE_LINKED_PAYMENTS_SQL = """
SELECT c.establishment_id, ROUND(COALESCE(SUM(ps.payment_amount_total), 0), 2) AS linked_total
FROM v_orders_classified c
JOIN v_order_payment_summary ps ON ps.order_id = c.id
WHERE c.business_date >= %(start)s AND c.business_date < %(end)s
  AND c.txn_class = 'REAL' AND c.establishment_id = ANY(%(ests)s::int[])
GROUP BY c.establishment_id
"""

FAILURE_CATEGORIES = {
    "missing_ingestion": "data missing from ingestion (orders without line items, "
                         "or business days with no orders)",
    "payment_timing": "date-boundary / payment-timing difference: the payments for "
                      "these orders exist but are dated on another business day "
                      "(e.g. paid after midnight, or an order re-dated in Revel)",
    "stale_data": "the store's data is stale (a nightly sync was missed)",
    "reconciliation_mismatch": "genuine reconciliation failure: orders and payments "
                               "disagree and the difference is not explained by timing",
    "no_data": "no orders or no payments for this store and period",
    "integrity": "duplicate order ids",
}


def _f(v):
    return None if v is None else float(v)


def revel_store_breakdown(period_start: str, period_end: str, cache: dict | None = None) -> dict:
    """Each store's own Revel verdict for one period, plus trusted labour.

    Figures are released ONLY for stores that pass: real_orders / real_sales
    and orders_per_labor_hour are None for a failed store, and
    orders_per_labor_hour is None wherever labour is untrusted. Labour hours
    are independent of the order/payment reconciliation and are released
    whenever the store's labour coverage is complete. Respects an active MCP
    store policy: only allowed stores are read or reported.
    """
    key = ("store_breakdown", period_start, period_end)
    if cache is not None and key in cache:
        return cache[key]
    pol = store_scope.current()
    ests = sorted(pol.allowed) if pol is not None else None
    params = {"start": period_start, "end": period_end, "ests": ests}

    chicago_today = datetime.now(ZoneInfo("America/Chicago")).date()
    end_effective = min(date.fromisoformat(period_end), chicago_today + timedelta(days=1))
    expected_days = max(0, (end_effective - date.fromisoformat(period_start)).days)

    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=False)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            cur.execute(_STORE_BREAKDOWN_SQL, params)
            rows = [dict(r) for r in cur.fetchall()]
            off = [r["establishment_id"] for r in rows
                   if r["reference_total"] and abs(_pct(
                       float(r["computed_total"] or 0) - float(r["reference_total"]),
                       r["reference_total"]) or 0) > RECON_TOLERANCE_PCT]
            linked = {}
            if off:
                cur.execute(_STORE_LINKED_PAYMENTS_SQL, {**params, "ests": off})
                linked = {r["establishment_id"]: float(r["linked_total"]) for r in cur.fetchall()}
    finally:
        conn.rollback()
        conn.close()

    stores = []
    for r in rows:
        computed = float(r["computed_total"] or 0)
        reference = float(r["reference_total"] or 0)
        real = int(r["real_count"] or 0)
        delta = round(computed - reference, 2)
        dpct = _pct(delta, reference)
        missing_days = max(0, expected_days - int(r["days_with_data"] or 0))
        lag_h = None
        if r["latest_source_ts"] is not None:
            lag_h = round((datetime.now(r["latest_source_ts"].tzinfo)
                           - r["latest_source_ts"]).total_seconds() / 3600.0, 1)
        ji = round((real - int(r["real_without_items"] or 0)) / real * 100.0, 3) if real else None
        money_no_items = int(r["money_orders_without_items"] or 0)

        reasons, category = [], None
        if not int(r["order_rows"] or 0) or (reference == 0 and computed > 0):
            category = "no_data"
            reasons.append("no orders" if not int(r["order_rows"] or 0)
                           else "no payment records to reconcile against")
        if int(r["duplicate_order_ids"] or 0):
            category = category or "integrity"
            reasons.append(f"{int(r['duplicate_order_ids'])} duplicate order ids")
        if missing_days:
            category = category or "missing_ingestion"
            reasons.append(f"{missing_days} of {expected_days} business days have no orders")
        if lag_h is not None and lag_h > FRESHNESS_MAX_LAG_HOURS:
            category = category or "stale_data"
            reasons.append(f"newest order is {lag_h:.0f}h old")
        if ji is not None and ji < 99.0:
            category = category or "missing_ingestion"
            reasons.append(f"only {ji:.2f}% of REAL orders have line items")
        if dpct is not None and abs(dpct) > RECON_TOLERANCE_PCT:
            reasons.append(f"sales reconciliation off by {dpct:+.2f}% (${delta:+,.2f}); "
                           f"tolerance ±{RECON_TOLERANCE_PCT}%")
            if category is None:
                lk = linked.get(r["establishment_id"])
                if money_no_items and abs(float(r["money_without_items_total"] or 0)) >= abs(delta) * 0.5:
                    category = "missing_ingestion"
                    reasons.append(f"{money_no_items} paid orders "
                                   f"(${float(r['money_without_items_total']):,.2f}) have no "
                                   "line items, so they are excluded from REAL sales")
                elif lk is not None and computed and \
                        abs(_pct(computed - lk, computed) or 0) <= RECON_TOLERANCE_PCT:
                    category = "payment_timing"
                    reasons.append(f"payments linked to these orders total ${lk:,.2f} "
                                   f"(within tolerance of the orders), so the gap is "
                                   "payments dated on another business day")
                else:
                    category = "reconciliation_mismatch"
        passed = not reasons

        labor_days = int(r["labor_days"] or 0)
        lh = _f(r["labor_hours"])
        open_shifts = int(r["open_shift_count"] or 0)
        labor_ok = bool(lh) and labor_days >= expected_days and expected_days > 0
        labor = {
            "trusted": labor_ok,
            "labor_hours": round(lh, 1) if (labor_ok and lh is not None) else None,
            "days_with_labor": labor_days,
            "expected_days": expected_days,
            "open_shift_count": open_shifts,
            "missing_wage_shift_count": int(r["missing_wage_shift_count"] or 0),
            "reason": (None if labor_ok else
                       f"labour recorded on {labor_days} of {expected_days} days"),
        }
        if labor_ok and open_shifts:
            labor["coverage_note"] = (f"{open_shifts} shift(s) still open contribute no "
                                      "hours, so labour_hours is understated")
        stores.append({
            "establishment_id": r["establishment_id"],
            "store_name": r["store_name"],
            "revel_status": "PASS" if passed else "FAIL",
            "reconciliation_delta_pct_display": None if dpct is None else f"{dpct:+.2f}%",
            "failure_category": category if not passed else None,
            "failure_category_meaning": FAILURE_CATEGORIES.get(category) if not passed else None,
            "failure_reasons": reasons,
            "real_orders": real if passed else None,
            "real_sales": round(computed, 2) if passed else None,
            "labor": labor,
            "orders_per_labor_hour": (round(real / lh, 2)
                                      if passed and labor_ok and lh else None),
            "orders_per_labor_hour_withheld": (
                None if (passed and labor_ok) else
                "transaction count is not verified for this store" if not passed
                else "labour coverage is incomplete"),
        })

    ok = [s for s in stores if s["revel_status"] == "PASS"]
    bad = [s for s in stores if s["revel_status"] == "FAIL"]
    sub_orders = sum(s["real_orders"] for s in ok)
    sub_hours = sum(s["labor"]["labor_hours"] or 0 for s in ok if s["labor"]["trusted"])
    out = {
        "period_start": period_start,
        "period_end_exclusive": period_end,
        "basis": _RECON_BASIS + "; each store reconciled on its own",
        "tolerance_pct": RECON_TOLERANCE_PCT,
        "stores_total": len(stores),
        "stores_verified": len(ok),
        "stores_failed": len(bad),
        "all_stores_verified": not bad and bool(stores),
        "failed_store_names": [s["store_name"] for s in bad],
        "stores": stores,
        "rules": (
            "Each store has its OWN verdict. A network PASS does not verify any "
            "individual store, and a network FAIL does not mean every store failed. "
            "Report figures ONLY for stores with revel_status PASS; list every FAIL "
            "store separately with its failure_category_meaning and failure_reasons, "
            "and give NO transaction, sales or per-labour-hour figure for it. Labour "
            "hours may be given for any store whose labor.trusted is true, with the "
            "labour caveats. Never compute orders per labour hour yourself."),
    }
    if ok:
        all_hours = all(s["labor"]["trusted"] for s in ok)
        out["verified_stores_subtotal"] = {
            "label": ("NETWORK TOTAL -- every store verified" if not bad else
                      "SUBTOTAL OF THE %d VERIFIED STORES ONLY -- NOT a network total; "
                      "excludes %s" % (len(ok), ", ".join(out["failed_store_names"]))),
            "real_orders": sub_orders,
            "real_sales": round(sum(s["real_sales"] for s in ok), 2),
            "labor_hours": round(sub_hours, 1) if all_hours else None,
            "orders_per_labor_hour": (round(sub_orders / sub_hours, 2)
                                      if all_hours and sub_hours else None),
        }
    if cache is not None:
        cache[key] = out
    return out


def _domain_verdicts(doms, per_domain: dict, common_fails: list, meta: dict) -> dict:
    """{domain: {"trusted", "reasons"}} from each source's OWN gate.

    Identity is derived from Revel orders, so it shares Revel's verdict.
    Labour on the Revel path is advisory (never blocks); its trust comes from
    the block's data contract, as in _labor_trust."""
    out = {}
    for d in sorted(doms):
        if d == DOMAIN_IDENTITY:
            reasons = list(common_fails) + list(per_domain.get(DOMAIN_REVEL, []))
        elif d == DOMAIN_LABOR and DOMAIN_LABOR not in per_domain:
            lt = _labor_trust(meta.get("labor") or {})
            reasons = list(common_fails) + ([lt["reason"]] if not lt["trusted"] else [])
            out[d] = {"trusted": not reasons, "reasons": reasons, "advisory": True}
            continue
        else:
            reasons = list(common_fails) + list(per_domain.get(d, []))
        out[d] = {"trusted": not reasons, "reasons": reasons}
    return out


def _trusted_source_seen(scope_cache: dict, failed: set) -> bool:
    """True when a source OTHER than `failed` already passed its own gate in
    this turn -- evidence that the question has a trusted side to answer from,
    so one failed source must not end the turn. Revel failures never qualify
    (callers exclude them): they keep the per-store verdict path."""
    for k, m in scope_cache.items():
        if not (isinstance(k, tuple) and len(k) == 4) or not isinstance(m, dict):
            continue
        for d, v in (m.get("domain_verdicts") or {}).items():
            if d not in failed and v.get("trusted") and not v.get("advisory"):
                return True
    return False


# A check_data verdict that fails only some sources lets the turn continue on
# the sources that passed. Bounded so the model cannot probe scope after scope.
PARTIAL_TRUST_LIMIT = 3


def partial_trust_context(meta: dict, requested_domains) -> dict | None:
    """When some requested sources failed their own gate and others passed,
    the instruction that lets the turn continue on the trusted ones.

    Returns None -- keep the existing blocked path -- when no requested source
    passed, or when Revel itself failed: a Revel failure goes through the
    per-store verdict path (_attach_store_breakdown), which already reports
    trusted labour and R365 figures. Nothing here changes a gate: every SQL
    statement is still reconciled by enforce_scope against the sources IT
    reads, so a query touching an untrusted source is rejected regardless.
    """
    verdicts = meta.get("domain_verdicts") or {}
    doms = sorted(normalise_domains(requested_domains)) if requested_domains else sorted(verdicts)
    doms = [d for d in doms if d in verdicts]
    trusted = [d for d in doms if verdicts[d]["trusted"]]
    untrusted = [d for d in doms if not verdicts[d]["trusted"]
                 and not verdicts[d].get("advisory")]
    if not trusted or not untrusted:
        return None
    if DOMAIN_REVEL in untrusted or DOMAIN_IDENTITY in untrusted:
        return None
    out = {
        "trusted_domains": trusted,
        "untrusted_domains": untrusted,
        "untrusted_reasons": {d: verdicts[d]["reasons"] for d in untrusted},
        "instruction": (
            "PARTIAL TRUST -- each source is judged on its own. "
            + ", ".join(untrusted) + " FAILED its trust gate for this scope "
            "(see untrusted_reasons); " + ", ".join(trusted) + " PASSED. "
            "Continue the analysis with the trusted sources: run SQL against "
            "them as usual. Do NOT query the failed source(s) -- any statement "
            "reading them is rejected before it runs -- and do not retry them "
            "for other dates or stores. In the answer, report each failed "
            "source separately, once, with its reason and its latest available "
            "date, and do not let it stop the analysis of the trusted sources."),
    }
    if DOMAIN_HME in untrusted:
        h = meta.get("hme") or {}
        out["hme_status"] = {
            "latest_business_date": h.get("latest_business_date"),
            "freshness_status": h.get("freshness_status"),
            "freshness_reason": h.get("freshness_reason"),
            "next_ingest_window": h.get("next_ingest_window"),
        }
    return out


def meta_profile(establishment_id, period_start: str, period_end: str,
                 domains=None, cache=None) -> dict:
    """Domain-aware completeness/trust profile.

    Computes ONLY the blocks the requested domains need, and applies only those
    domains' gates. A Revel-inclusive question keeps the full existing profile
    and the full existing gate, unchanged.

    `cache` is a request-scoped dict supplied by answer_question. It is keyed by
    scope AND domain set, so a second identical call inside one answer reuses
    the result instead of paying for it again, while a different date, store or
    domain set still computes fresh. It is created per request and discarded
    with it -- there is no cross-request or cross-user reuse.
    """
    store_scope.check_declared_scope(establishment_id)   # no-op without a policy
    doms = normalise_domains(domains)
    key = (establishment_id, period_start, period_end, tuple(sorted(doms)))
    if cache is not None and key in cache:
        meta = dict(cache[key])
        meta["_cache"] = "reused"
        return meta

    t0 = time.perf_counter()
    # Each requested source's OWN gate result. blocking_reasons / analysis_
    # permitted stay the conjunction (enforce_scope still needs every source a
    # query reads to pass); domain_verdicts lets the answer loop keep using the
    # sources that passed when an unrelated one fails.
    per_domain: dict = {}
    common_fails: list = []
    if DOMAIN_REVEL in doms:
        # Full legacy path: every Revel check, unchanged.
        meta = meta_extract(establishment_id, period_start, period_end)
        fails = list(meta.get("blocking_reasons") or [])
        warns = list(meta.get("warnings") or [])
        per_domain[DOMAIN_REVEL] = list(fails)
    else:
        conn = _ro_conn()
        try:
            conn.set_session(readonly=True, autocommit=False)
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
                meta = _light_scope(cur, establishment_id, period_start, period_end)
                if DOMAIN_HME in doms:
                    meta["hme"] = _hme_block(cur, establishment_id,
                                             period_start, period_end)
                if DOMAIN_R365 in doms:
                    meta["r365"] = _r365_block(cur, establishment_id,
                                               period_start, period_end)
                if DOMAIN_R365_FIN in doms:
                    meta["r365_financial"] = _r365_fin_block(
                        cur, establishment_id, period_start, period_end)
        finally:
            conn.rollback()
            conn.close()
        fails, warns = [], []
        if not meta.get("scope_valid"):
            fails.append("the requested period is empty or inverted")
            common_fails.extend(fails)

    if DOMAIN_HME in doms:
        if meta.get("hme") is None:
            conn = _ro_conn()
            try:
                conn.set_session(readonly=True, autocommit=False)
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
                    meta["hme"] = _hme_block(cur, establishment_id,
                                             period_start, period_end)
            finally:
                conn.rollback()
                conn.close()
        hf, hw = _hme_gate(meta["hme"], period_start, period_end)
        fails += hf
        per_domain[DOMAIN_HME] = hf
        warns += hw

    if DOMAIN_R365 in doms:
        if meta.get("r365") is None:
            # Revel-inclusive path: meta_extract does not build the R365 block.
            conn = _ro_conn()
            try:
                conn.set_session(readonly=True, autocommit=False)
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
                    meta["r365"] = _r365_block(cur, establishment_id,
                                               period_start, period_end)
            finally:
                conn.rollback()
                conn.close()
        rf, rw = _r365_gate(meta["r365"])
        fails += rf
        per_domain[DOMAIN_R365] = rf
        warns += rw

    if DOMAIN_R365_FIN in doms:
        if meta.get("r365_financial") is None:
            # Revel-inclusive path: meta_extract does not build this block.
            conn = _ro_conn()
            try:
                conn.set_session(readonly=True, autocommit=False)
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
                    meta["r365_financial"] = _r365_fin_block(
                        cur, establishment_id, period_start, period_end)
            finally:
                conn.rollback()
                conn.close()
        ff, fw = _r365_fin_gate(meta["r365_financial"])
        fails += ff
        per_domain[DOMAIN_R365_FIN] = ff
        warns += fw

    if DOMAIN_R365_FIN_DETAIL in doms:
        conn = _ro_conn()
        try:
            conn.set_session(readonly=True, autocommit=False)
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
                meta["r365_financial_detail"] = _r365_fin_detail_block(
                    cur, establishment_id, period_start, period_end)
        finally:
            conn.rollback()
            conn.close()
        df, dw = _r365_fin_detail_gate(meta["r365_financial_detail"])
        fails += df
        per_domain[DOMAIN_R365_FIN_DETAIL] = df
        warns += dw

    if DOMAIN_LABOR in doms and DOMAIN_REVEL not in doms:
        lb, lf, lw = _labor_gate(establishment_id, period_start, period_end)
        meta["labor"] = lb
        fails += lf
        per_domain[DOMAIN_LABOR] = lf
        warns += lw

    meta["domains"] = sorted(doms)
    meta["blocking_reasons"] = fails
    meta["warnings"] = warns
    meta["analysis_permitted"] = not fails
    meta["domain_verdicts"] = _domain_verdicts(doms, per_domain, common_fails, meta)

    if DOMAIN_REVEL in doms:
        rec = meta.get("reconciliation") or {}
        lab = meta.get("labor")
        if rec.get("status") == "FAIL" and isinstance(lab, dict):
            # The labour block's ratios divide by REAL orders / REAL sales,
            # which this scope just failed to verify. Hours stay (they come
            # from timesheets, not orders); the ratios must never be shown.
            for k in ("orders_per_labor_hour", "sales_per_labor_hour", "labor_pct_sales"):
                if k in lab:
                    lab[k] = None
            lab["ratios_withheld"] = ("Revel order reconciliation failed for this "
                                      "scope, so ratios over its order counts or "
                                      "sales are not shown")
        if establishment_id is None and meta.get("scope_valid", True) is not False:
            try:
                meta["store_breakdown"] = revel_store_breakdown(
                    period_start, period_end, cache=cache)
            except psycopg2.Error as e:
                meta["store_breakdown"] = {"error": str(e).strip()[:200]}
    meta["_profile_seconds"] = round(time.perf_counter() - t0, 3)
    meta["_cache"] = "computed"
    if cache is not None:
        cache[key] = meta
    return meta


def _scope_facts(stmt) -> dict:
    """Date literals, establishment_id literals and relative-date use in a query."""
    dates: set[str] = set()
    ests: set[int] = set()
    relative = False

    def const_int(node):
        v = getattr(node, "val", None)
        return v.ival if isinstance(v, ast.Integer) else None

    def walk(n):
        nonlocal relative
        if isinstance(n, (list, tuple)):
            for x in n:
                walk(x)
            return
        if not isinstance(n, ast.Node):
            return
        if isinstance(n, ast.A_Const):
            v = getattr(n, "val", None)
            if isinstance(v, ast.String) and _DATE_RE.match(v.sval or ""):
                dates.add(v.sval)
        elif isinstance(n, ast.SQLValueFunction):
            relative = True          # current_date / current_timestamp
        elif isinstance(n, ast.FuncCall):
            if _fn_name(n) in ("now", "current_date", "current_timestamp", "localtimestamp"):
                relative = True
        elif isinstance(n, ast.A_Expr):
            lex = n.lexpr
            if (isinstance(lex, ast.ColumnRef) and lex.fields
                    and isinstance(lex.fields[-1], ast.String)
                    and lex.fields[-1].sval == "establishment_id"):
                for cand in (n.rexpr if isinstance(n.rexpr, (list, tuple)) else [n.rexpr]):
                    if isinstance(cand, ast.A_Const):
                        iv = const_int(cand)
                        if iv is not None:
                            ests.add(iv)
        for f in n:
            walk(getattr(n, f, None))

    walk(stmt)
    return {"dates": dates, "establishment_ids": ests, "relative_dates": relative}


SCOPE_STOP_SENTENCE = ". Report this to the user and stop -- do not analyse this period."


class ScopeError(SqlError):
    """SQL rejected because its scope is unproven or its data failed the gate."""


def enforce_scope(sql: str, establishment_id, period_start, period_end,
                  cache: dict | None = None) -> dict | None:
    """Reconcile before execution. Returns the meta payload, or None if ungated.

    Raises ScopeError -- so nothing reaches the database -- when the query
    touches business data and either its scope cannot be proven to sit inside
    the declared scope, or that scope fails reconciliation.
    """
    stmt = _parse_one(sql.strip().rstrip(";").strip())
    relations = set()
    _walk(stmt, frozenset(), relations)
    business = relations - _REFERENCE_RELATIONS
    if not business:
        return None                      # reference-only lookup, no gate
    try:
        store_scope.check_declared_scope(establishment_id)
    except store_scope.StoreScopeError as exc:
        raise ScopeError(str(exc)) from exc

    if not period_start or not period_end:
        raise ScopeError(
            "this query reads business data (" + ", ".join(sorted(business)) +
            ") so it must declare period_start and period_end_exclusive "
            "(YYYY-MM-DD), and establishment_id or null for all stores. The "
            "scope is reconciled before the query runs.")

    facts = _scope_facts(stmt)

    # Relative dates cannot be checked against the declared window, so a query
    # using them is not provably inside it.
    if facts["relative_dates"]:
        raise ScopeError(
            "business queries must use explicit date literals, not current_date "
            f"or now(). Rewrite the bounds as '{period_start}' and "
            f"'{period_end}' so the scope can be verified.")

    if not facts["dates"]:
        raise ScopeError(
            "business queries must carry explicit date bounds matching the "
            f"declared scope ('{period_start}' to '{period_end}'), otherwise "
            "the query could read outside the period that was reconciled.")

    outside = sorted(d for d in facts["dates"]
                     if not (period_start <= d <= period_end))
    if outside:
        raise ScopeError(
            f"query references date(s) {', '.join(outside)} outside the declared "
            f"scope {period_start}..{period_end}. Declare the scope you actually "
            "intend to analyse so it can be reconciled first.")

    if establishment_id is not None:
        wrong = sorted(e for e in facts["establishment_ids"] if e != establishment_id)
        if wrong:
            raise ScopeError(
                f"query filters establishment_id {wrong} but the declared scope "
                f"is store {establishment_id}. Declare the store you intend to "
                "analyse.")
        if not facts["establishment_ids"]:
            raise ScopeError(
                f"declared scope is store {establishment_id}, but the query has "
                "no establishment_id filter, so it would read every store. Add "
                "the filter, or declare establishment_id null for a network query.")

    # Gate on the domains this STATEMENT actually reads, taken from the parse
    # tree rather than from anything the model asserted. An HME-only query is
    # therefore held to HME's checks and is not vetoed by Revel's sales
    # reconciliation; a query that does touch Revel still gets the full Revel
    # gate, unchanged.
    doms = domains_for_relations(business)
    meta = meta_profile(establishment_id, period_start, period_end,
                        domains=doms, cache=cache)

    if not meta["analysis_permitted"]:
        raise ScopeError(
            "the data for this scope did not pass the "
            + "/".join(sorted(doms)) + " trust gate, so the query was not run: "
            + "; ".join(meta["blocking_reasons"]) + SCOPE_STOP_SENTENCE)
    return meta


class ChatResult:
    def __init__(self, answer: str, steps: list[dict]):
        self.answer = answer
        self.steps = steps  # [{sql, row_count, error}]


# ── request bounds and timing ───────────────────────────────────────────────
# nginx gives the upstream 300 s (proxy_read_timeout). The application must
# therefore fail on its OWN terms comfortably before that, so the user gets a
# structured JSON error instead of nginx's HTML 504 -- which the frontend could
# not parse and which left the spinner running forever.
#
# Measured after the domain-aware refactor: an HME-only answer is ~10-20 s and a
# Revel answer ~40-60 s, dominated by Anthropic round-trips. The values below
# sit well above normal behaviour and well below nginx:
#
#   REQUEST_DEADLINE_SECONDS 240  < nginx 300, leaving 60 s of headroom for the
#                                 response to be written and proxied back.
#   ANTHROPIC_TIMEOUT_SECONDS 90  replaces the SDK default of 600 s read. No
#                                 observed call exceeded ~16 s, so 90 s is ~5x
#                                 headroom while making a hung call recoverable
#                                 inside the deadline.
#   ANTHROPIC_MAX_RETRIES 1       the SDK default of 2 means a stuck call could
#                                 consume 3 x timeout silently. One retry still
#                                 absorbs a transient 429/5xx.
#
# Worst case is therefore 2 attempts x 90 s = 180 s for a single call, and the
# deadline check between loop iterations stops further work after 240 s.
REQUEST_DEADLINE_SECONDS = float(os.getenv("CHAT_REQUEST_DEADLINE_SECONDS", "240"))
ANTHROPIC_TIMEOUT_SECONDS = float(os.getenv("CHAT_ANTHROPIC_TIMEOUT_SECONDS", "90"))
ANTHROPIC_MAX_RETRIES = int(os.getenv("CHAT_ANTHROPIC_MAX_RETRIES", "1"))


class ChatTimeout(Exception):
    """The request exceeded its own deadline. Surfaced as a structured error."""


# ── FINANCIAL_WASTE_REVIEW: a bounded plan for broad cost-cutting questions ──
# Measured 2026-10-18 (chat jobs 252-254): "find financial waste ... deep dive
# at every category across every store" ran 5-9 exploratory queries; then the
# final call spent its whole max_tokens on thinking, returned no text, and an
# EMPTY answer was saved as a completed job. SQL was never the problem (every
# query < 0.1 s). For this intent the server fixes the analysis window, the
# exclusions and three set-based queries, and stops tool use after
# FIN_REVIEW_SQL_BUDGET run_sql calls so the next call can only answer.

FIN_REVIEW_SQL_BUDGET = 3
FIN_REVIEW_MAX_PERIODS = 3
_FIN_REVIEW_RX = re.compile(
    r"financial waste|\bwasteful\b|cost[- ]?cutting|\bcut(?:ting)? (?:our |the )?costs?\b"
    r"|\bcost reduction|\breduc(?:e|ing) (?:our |the )?(?:costs?|expenses?|spend(?:ing)?)\b"
    r"|points? of margin|\bmargin (?:points?|improvement)|\bimprov(?:e|ing) (?:our |the )?margins?\b"
    r"|\bexpense (?:review|outliers?|deep[- ]dive)|operating expense review|\bopex review",
    re.IGNORECASE)
_FIN_REVIEW_PERIOD_RX = re.compile(r"\b(?:P|period\s*)(\d{1,2})\b", re.IGNORECASE)
# Food and labor are being worked on by the team (user, 2026-10-18), and sales
# deductions are not operating expense, so none of them is an opportunity here.
FIN_REVIEW_EXPENSE_TYPES = ("Operating Expense", "General & Administrative",
                            "Corporate Overhead", "Other Expenses")
FIN_REVIEW_EXCLUDED_PREFIXES = ("5500",            # payroll / labor accounts
                                "4500")            # discounts, comps, promotions
FIN_REVIEW_EXCLUDED_ACCOUNTS = ("2260-000",)       # sales tax difference
# Contractual or corporate charges: shown for context, never ranked as waste.
FIN_REVIEW_CONTEXT_ACCOUNTS = {"8500-07": "Franchise Fee", "94050": "Management Fee",
                               "94000": "Interest Expense"}
FIN_REVIEW_RENT_ACCOUNT = "7500-11"                 # lease-driven: not a quick saving


def is_financial_waste_review(question: str) -> bool:
    """Broad waste / cost-cutting / margin questions only. A plain category
    lookup ("How much electricity did we spend in P10?") does not match."""
    return bool(_FIN_REVIEW_RX.search(question or ""))


def fin_review_window(question: str) -> dict:
    """The analysis window, chosen in code rather than by the model.

    Eligible periods are COMPLETED fiscal periods where every R365 store has a
    fully covered sales period (the % of sales denominator) and R365 FINANCIAL
    is COMPLETE and reconciled for every category. The window is the latest
    FIN_REVIEW_MAX_PERIODS eligible periods, ending at a period the user names
    when that period is eligible."""
    if store_scope.current() is not None:
        # A network-wide comparison: never available to a store-restricted
        # credential, whatever path reached here (fails closed).
        raise store_scope.StoreScopeError(
            "the financial waste review needs access to every store")
    conn = _ro_conn()
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
            cur.execute("""
                SELECT p.fiscal_year, p.period_number, p.period_label,
                       p.start_date, p.end_date
                  FROM v_ayg_business_periods_llm p
                 WHERE p.period_status = 'COMPLETED'
                   AND (SELECT COUNT(*) FILTER (WHERE s.period_fully_covered)
                          FROM v_r365_store_period_llm s
                         WHERE s.fiscal_year = p.fiscal_year
                           AND s.period_number = p.period_number)
                       >= (SELECT MAX(c.expected_store_count)
                             FROM v_r365_financial_coverage_llm c
                            WHERE c.fiscal_year = p.fiscal_year
                              AND c.period_number = p.period_number)
                   AND NOT EXISTS (
                        SELECT 1 FROM v_r365_financial_coverage_llm c
                         WHERE c.fiscal_year = p.fiscal_year
                           AND c.period_number = p.period_number
                           AND (c.source_data_status <> 'COMPLETE'
                                OR NOT c.reconciliation_ok OR c.latest_refresh_failed))
                   AND EXISTS (SELECT 1 FROM v_r365_financial_coverage_llm c
                                WHERE c.fiscal_year = p.fiscal_year
                                  AND c.period_number = p.period_number)
                 ORDER BY p.fiscal_year DESC, p.period_number DESC""")
            eligible = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()
    named = None
    m = _FIN_REVIEW_PERIOD_RX.search(question or "")
    if m:
        named = f"P{int(m.group(1))}"
    end_at = next((i for i, p in enumerate(eligible) if p["period_label"] == named), None)
    note = None
    if named and end_at is None:
        note = (f"{named} is not an eligible review period (it is not complete, or it "
                f"lacks R365 net sales for every store), so the latest eligible "
                f"periods are used instead.")
    periods = list(reversed(eligible[end_at or 0:][:FIN_REVIEW_MAX_PERIODS]))
    win = {"named_period": named, "note": note, "periods": [
        {"label": p["period_label"], "fiscal_year": p["fiscal_year"],
         "start": str(p["start_date"]), "end": str(p["end_date"])} for p in periods]}
    if periods:
        win["start"] = str(periods[0]["start_date"])
        win["end_exclusive"] = str(periods[-1]["end_date"] + timedelta(days=1))
    return win


def _fin_review_account_filter(alias: str = "t", acct: str = "a") -> str:
    prefixes = " ".join(f"AND {alias}.gl_account_number NOT LIKE '{p}%'"
                        for p in FIN_REVIEW_EXCLUDED_PREFIXES)
    excluded = ", ".join(f"'{a}'" for a in FIN_REVIEW_EXCLUDED_ACCOUNTS)
    types = ", ".join(f"'{t}'" for t in FIN_REVIEW_EXPENSE_TYPES)
    return (f"{acct}.account_type IN ({types})\n     {prefixes}\n"
            f"     AND {alias}.gl_account_number NOT IN ({excluded})")


def fin_review_queries(win: dict) -> dict:
    """The three set-based queries, with the window's literal dates. Every
    ratio, median, excess and scenario figure is computed here in SQL, so the
    answer never depends on arithmetic done by hand."""
    s, e = win["start"], win["end_exclusive"]
    fy = win["periods"][-1]["fiscal_year"]
    flt = _fin_review_account_filter()
    context = ", ".join(f"'{a}'" for a in FIN_REVIEW_CONTEXT_ACCOUNTS)
    rent = FIN_REVIEW_RENT_ACCOUNT
    per_period = ",\n       ".join(
        f"ROUND(SUM(l.expense_amount) FILTER (WHERE l.period_label = '{p['label']}'), 2) "
        f"AS {p['label'].lower()}_amount" for p in win["periods"])
    sales_cte = f"""sales AS (
  SELECT establishment_id, store_name, SUM(net_sales) AS net_sales
    FROM v_r365_store_period_llm
   WHERE fiscal_year >= {fy - 1} AND start_date >= '{s}' AND end_date < '{e}'
     AND period_fully_covered
   GROUP BY 1, 2
)"""
    q1 = f"""WITH {sales_cte}, lines AS (
  SELECT t.gl_account_number, t.gl_account_name, a.account_type, a.analytics_category,
         a.mapping_status, t.establishment_id, t.period_label, t.expense_amount
    FROM v_r365_financial_transaction_llm t
    JOIN v_r365_financial_account_llm a ON a.account_number = t.gl_account_number
   WHERE t.accounting_date >= '{s}' AND t.accounting_date < '{e}'
     AND {flt}
), tot AS (
  SELECT (SELECT SUM(net_sales) FROM sales) AS network_net_sales,
         SUM(expense_amount) FILTER (WHERE gl_account_number NOT IN ({context}, '{rent}'))
           AS controllable_total
    FROM lines
)
SELECT l.gl_account_number, l.gl_account_name, l.account_type, l.analytics_category,
       l.mapping_status,
       CASE WHEN l.gl_account_number IN ({context}) THEN 'CONTRACTUAL_CONTEXT'
            WHEN l.gl_account_number = '{rent}' THEN 'LEASE_DRIVEN'
            ELSE 'CONTROLLABLE' END AS review_class,
       ROUND(SUM(l.expense_amount), 2) AS total, COUNT(*) AS lines,
       COUNT(DISTINCT l.establishment_id) AS stores_with_posting,
       COUNT(DISTINCT l.period_label) AS periods_with_posting,
       {per_period},
       ROUND(100 * SUM(l.expense_amount) / MAX(t.network_net_sales), 3) AS pct_of_net_sales,
       ROUND(MAX(t.network_net_sales), 2) AS network_net_sales,
       ROUND(MAX(t.network_net_sales) / 100, 2) AS one_margin_point,
       ROUND(ROUND(MAX(t.network_net_sales) / 100, 2) * 2, 2) AS two_margin_points,
       ROUND(ROUND(MAX(t.network_net_sales) / 100, 2) * 3, 2) AS three_margin_points,
       ROUND(MAX(t.controllable_total), 2) AS controllable_total,
       ROUND(MAX(t.controllable_total) * 0.05, 2) AS scenario_5pct_of_controllable,
       ROUND(MAX(t.controllable_total) * 0.10, 2) AS scenario_10pct_of_controllable,
       ROUND(MAX(t.controllable_total) * 0.10 / (MAX(t.network_net_sales) / 100), 2)
         AS scenario_10pct_margin_points
  FROM lines l CROSS JOIN tot t
 GROUP BY 1, 2, 3, 4, 5
HAVING ABS(SUM(l.expense_amount)) >= 100
 ORDER BY total DESC"""
    q2 = f"""WITH {sales_cte}, exp AS (
  SELECT t.establishment_id, t.gl_account_number, MAX(t.gl_account_name) AS gl_account_name,
         SUM(t.expense_amount) AS amount, COUNT(DISTINCT t.period_label) AS periods_with_posting
    FROM v_r365_financial_transaction_llm t
    JOIN v_r365_financial_account_llm a ON a.account_number = t.gl_account_number
   WHERE t.accounting_date >= '{s}' AND t.accounting_date < '{e}'
     AND {flt}
     AND t.gl_account_number NOT IN ({context})
   GROUP BY 1, 2
), accts AS (
  SELECT gl_account_number, MAX(gl_account_name) AS gl_account_name
    FROM exp GROUP BY 1 HAVING SUM(amount) >= 2000
), grid AS (
  SELECT a.gl_account_number, a.gl_account_name, s.establishment_id, s.store_name,
         s.net_sales, e.amount, e.periods_with_posting,
         100 * e.amount / NULLIF(s.net_sales, 0) AS pct
    FROM accts a CROSS JOIN sales s
    LEFT JOIN exp e ON e.gl_account_number = a.gl_account_number
                   AND e.establishment_id = s.establishment_id
), stats AS (
  SELECT gl_account_number,
         (percentile_cont(0.5) WITHIN GROUP (ORDER BY pct))::numeric AS median_pct,
         MAX(periods_with_posting) AS max_periods, COUNT(amount) AS stores_with_posting
    FROM grid GROUP BY 1
), cls AS (
  SELECT g.*, st.median_pct, st.max_periods, st.stores_with_posting,
         CASE WHEN g.periods_with_posting < st.max_periods OR st.stores_with_posting < 6
                   THEN 'INSUFFICIENT_POSTING_COVERAGE'
              WHEN g.pct >= 1.5 * st.median_pct THEN 'HIGH_OUTLIER'
              WHEN g.pct >= 1.25 * st.median_pct THEN 'MODERATE_OUTLIER'
              ELSE 'NORMAL_RANGE' END AS outlier_class,
         g.amount - st.median_pct / 100 * g.net_sales AS excess_vs_median
    FROM grid g JOIN stats st USING (gl_account_number)
   WHERE g.amount IS NOT NULL
), flagged AS (
  SELECT c.*,
         COUNT(*) FILTER (WHERE outlier_class = 'INSUFFICIENT_POSTING_COVERAGE')
           OVER (PARTITION BY gl_account_number) AS stores_insufficient_coverage,
         SUM(excess_vs_median) FILTER (WHERE outlier_class IN ('HIGH_OUTLIER', 'MODERATE_OUTLIER')
                                         AND gl_account_number <> '{rent}') OVER ()
           AS scenario_outliers_to_median_excl_rent
    FROM cls c
)
SELECT gl_account_number, gl_account_name, establishment_id, store_name, outlier_class,
       CASE WHEN gl_account_number = '{rent}' THEN 'LEASE_DRIVEN' ELSE 'CONTROLLABLE' END
         AS review_class,
       ROUND(amount, 2) AS amount, ROUND(pct, 3) AS pct_of_net_sales,
       ROUND(median_pct, 3) AS median_store_pct, ROUND(pct / NULLIF(median_pct, 0), 2) AS x_median,
       ROUND(excess_vs_median, 2) AS excess_vs_median,
       periods_with_posting, stores_with_posting, stores_insufficient_coverage,
       ROUND(scenario_outliers_to_median_excl_rent, 2) AS scenario_outliers_to_median_excl_rent,
       ROUND(scenario_outliers_to_median_excl_rent / ((SELECT SUM(net_sales) FROM sales) / 100), 2)
         AS scenario_margin_points
  FROM flagged
 WHERE outlier_class IN ('HIGH_OUTLIER', 'MODERATE_OUTLIER') AND excess_vs_median >= 250
 ORDER BY excess_vs_median DESC
 LIMIT 60"""
    q3 = f"""WITH docs AS (
  SELECT store_name, gl_account_number, MAX(gl_account_name) AS gl_account_name,
         transaction_number, transaction_type, MIN(accounting_date) AS accounting_date,
         MAX(period_label) AS period_label, COUNT(*) AS lines, SUM(expense_amount) AS amount
    FROM v_r365_financial_transaction_llm
   WHERE accounting_date >= '{s}' AND accounting_date < '{e}'
     AND (<PAIRS>)
   GROUP BY store_name, gl_account_number, transaction_number, transaction_type
), ranked AS (
  SELECT d.*, ROW_NUMBER() OVER (PARTITION BY store_name, gl_account_number
                                 ORDER BY amount DESC) AS rn,
         COUNT(*) OVER (PARTITION BY store_name, gl_account_number) AS documents_in_window,
         SUM(amount) OVER (PARTITION BY store_name, gl_account_number) AS pair_total
    FROM docs d
)
SELECT store_name, gl_account_number, gl_account_name, accounting_date, period_label,
       transaction_type, transaction_number, lines, ROUND(amount, 2) AS amount,
       documents_in_window, ROUND(pair_total, 2) AS pair_total
  FROM ranked WHERE rn <= 12
 ORDER BY store_name, gl_account_number, amount DESC"""
    return {"Q1": q1, "Q2": q2, "Q3": q3}


def fin_review_plan(win: dict) -> str:
    """Turn-scoped instructions for a FINANCIAL_WASTE_REVIEW question."""
    head = ("FINANCIAL_WASTE_REVIEW (this question is a broad cost-cutting / waste / "
            "margin review). Rigorous consulting-style analysis means evidence from the "
            "queries below only: no industry benchmarks, no typical percentages, no "
            "invented savings.\n")
    if not win.get("periods"):
        return head + (
            "No fiscal period currently has both complete R365 FINANCIAL data and R365 "
            "net sales for every store, so a store comparison cannot be made. Do not run "
            "SQL. Say so in two or three sentences and ask which period to review.")
    labels = [p["label"] for p in win["periods"]]
    dates = "; ".join(f"{p['label']} {p['start']} to {p['end']}" for p in win["periods"])
    qs = fin_review_queries(win)
    ctx = ", ".join(f"{n} ({a})" for a, n in FIN_REVIEW_CONTEXT_ACCOUNTS.items())
    return head + f"""
WINDOW (chosen by the server; do not query periods or pick another range):
  {', '.join(labels)} -- {dates}. These are the latest complete fiscal periods with
  complete R365 FINANCIAL data AND R365 net sales for every store.
  {win['note'] or ''}
  State the window in the first line of the answer as
  "{', '.join(labels)} ({win['start']} to {win['periods'][-1]['end']})", and that a different
  period can be reviewed on request. '{win['end_exclusive']}' is only the exclusive
  SQL bound: never write it as a date of the window. If the user named a period, show it in
  the per-period columns; never compare a CURRENT period.
  run_sql scope for every query: establishment_id null, period_start
  '{win['start']}', period_end_exclusive '{win['end_exclusive']}'.

SCOPE:
  Excluded from opportunities: FOOD (all Cost of Goods Sold accounts, incl.
  beverage and food paper) and LABOR (Labor accounts and 5500 payroll accounts)
  -- the team is already working on those -- plus sales deductions (4500
  discounts/comps/promotions) and sales tax difference. The queries already
  exclude them; do not add them back or recommend cuts there.
  review_class CONTRACTUAL_CONTEXT ({ctx}): report as context only, never
  rank as waste. LEASE_DRIVEN (Rent - Restaurant): occupancy cost; a lease
  matter, not a quick saving.
  Only ELECTRICITY, GAS, WATER, RENT, REPAIRS_MAINTENANCE are VERIFIED
  categories. Every other line is an R365 GL account (mapping_status CANDIDATE
  or UNMAPPED): call it by its account name, never a verified category.

TOOL BUDGET: at most {FIN_REVIEW_SQL_BUDGET} run_sql calls, then the server ends
tool use and you must answer. Do not call check_data. Do not run discovery
queries. Send Q1 and Q2 together in your FIRST response (two run_sql calls),
then Q3 once, then write the answer.

Q1 -- network overview by GL account (run exactly as written):
{qs['Q1']}

Q2 -- store outliers vs the median store, % of R365 net sales (run as written):
{qs['Q2']}

Q3 -- documents behind the largest outliers. Replace <PAIRS> with up to 3
(store, account) pairs from Q2 -- the largest excess_vs_median rows that are
not Rent - Restaurant -- written as
  (establishment_id = 32 AND gl_account_number = '6500-02') OR (...)
and run it once:
{qs['Q3']}

METHOD (all numbers come from the query results; do not compute new totals,
ratios or sums by hand):
  * % of net sales = account expense / R365 net sales of the same window.
    Margin TARGET SIZE (not savings): one_margin_point, two_margin_points and
    three_margin_points from Q1 -- 1%, 2% and 3% of that net sales.
  * HIGH_OUTLIER >= 1.5x and MODERATE_OUTLIER >= 1.25x the median store's
    ratio, among stores with comparable posting coverage. Stores with fewer
    periods posted than their peers are INSUFFICIENT_POSTING_COVERAGE and are
    never ranked (stores_insufficient_coverage counts them). A store with no
    posting is NOT $0 and is not a saving; utilities and rent may be billed
    monthly or quarterly (Downtown Houston electricity is quarterly, owner-
    confirmed). Never present a posting gap as a cost saving.
  * Label every figure as one of:
      OBSERVED OUTLIER -- a ratio from Q2.
      SCENARIO SAVINGS -- an explicit what-if computed in SQL:
        scenario_outliers_to_median_excl_rent (every CONTROLLABLE outlier
        store brought to the median ratio; scenario_margin_points). It
        ALREADY EXCLUDES Rent - Restaurant: the LEASE_DRIVEN rows in Q2 are
        context and are not part of that figure. Or
        scenario_5pct_of_controllable / scenario_10pct_of_controllable (Q1).
      UNPROVEN OPPORTUNITY -- anything needing invoices, contracts or usage.
    Never write "savings identified" for a scenario, and never call a
    scenario a path, a range of achievable points or a credible estimate.
    Do not promise that 2-3 margin points exist: compare each scenario's
    margin points with the target and say that converting any of it needs
    the validation listed.
  * Posting coverage: quote only stores_with_posting and
    stores_insufficient_coverage exactly as returned; do not restate them.
  * No generalisations about how vendors, banks, processors, insurers,
    contracts or equipment typically behave, and no explanation of WHY a
    store is high: the data shows amounts, ratios, dates and documents only.
  * R365 lines carry no vendor, memo or item detail: drill-downs show dates,
    document types and numbers only. Do not guess vendors or causes.
  * No square footage, seating, building, lease or opening-date data exists in
    the database: do not normalise per square foot and do not invent footprints.

ANSWER (concise and decision-oriented: at most 700 words, markdown headings,
a table is fine):
  EXECUTIVE SUMMARY -- window; network net sales; the three target lines
    "1 point = $<one_margin_point>", "2 points = $<two_margin_points>",
    "3 points = $<three_margin_points>" (target size only);
    non-food/non-labor expense analysed (give controllable_total and the
    largest accounts);
    largest controllable accounts; strongest store outliers; scenario sizes in
    dollars and margin points; whether 2-3 points looks realistic from this
    evidence alone.
  TOP OPPORTUNITIES -- per item: account, stores, current expense, comparison
    (median store ratio), scenario, evidence/confidence.
  STORE OUTLIERS -- comparable coverage only.
  QUICK WINS -- only evidence-supported actions.
  NEEDS VALIDATION -- items needing invoice/accounting/business confirmation.
  INFORMATION NEEDED -- ask for store square footage and any other inputs that
    would materially change the comparison (vendor contracts, utility service
    periods, lease/CAM terms, supply purchasing contracts).
  NEXT 3 ACTIONS -- concrete management actions.
End with the conclusion, never with "let me check" or a promise to analyse."""


FIN_REVIEW_HYPOTHESIS_SENTENCE = (
    "The ${scenario} / {points}-point outlier-to-median scenario is the current "
    "working hypothesis for the 2\u20133 point objective, pending invoice, contract "
    "and business validation. It is not confirmed savings.")
FIN_REVIEW_SYNTHESIS_RULES = (
    "Use the FINANCIAL_WASTE_REVIEW answer structure, AT MOST 700 WORDS. In the "
    "executive summary show the margin targets exactly as returned by Q1: "
    "\"1 point = $<one_margin_point>\", \"2 points = $<two_margin_points>\", "
    "\"3 points = $<three_margin_points>\" -- target size only, never savings. "
    "Describe the outlier-to-median result only with this sentence, filled from "
    "Q2: \"" + FIN_REVIEW_HYPOTHESIS_SENTENCE.format(
        scenario="<scenario_outliers_to_median_excl_rent>",
        points="<scenario_margin_points>") + "\" Never call any figure "
    "identified, achievable or confirmed savings, or a path to 2-3 points. Compare "
    "stores only through x_median and median_store_pct as returned; no other "
    "multiples. Report each scenario on its own with its margin points -- no "
    "ranges, and no totals added up by hand (not even of documents). If a query failed, answer from the ones "
    "that succeeded and say which figure is missing.")
LENGTH_LIMIT_NOTE = ("\n\n_(Answer shortened at the length limit -- ask for any "
                     "section in more detail.)_")
FORCED_SYNTHESIS_PROMPT = (
    "Compose the final answer to the user's question now, from the tool results "
    "above. You cannot run SQL any more. Quote only figures that appear in those "
    "results -- do not compute new totals, sums or ratios by hand. Keep every rule "
    "from the system prompt. If something is unresolved, state it as a limitation "
    "and offer it as the next drill-down; do not say you will check, analyse or "
    "investigate further.")
EMPTY_ANSWER_FALLBACK = (
    "I ran the analysis but could not compose a final answer from it. Please try "
    "again, or narrow the question to one category, store or period.")


def _forced_synthesis(provider, model, system, messages, timings, reason: str,
                      extra: str = "", instruction: str | None = None) -> str:
    """The ONE final-answer call, for every provider: tools off and the
    lowest reasoning the model accepts (Claude: thinking disabled; OpenAI:
    tool_choice none + its lowest supported effort -- see chat_providers
    .final()), so the
    whole output budget goes to the answer, over `messages` -- i.e. every tool
    result already gathered. Used when a call ended without text, when a tool
    budget is reached, when the loop runs out, and on the blocked path.
    A reply with no text is retried once; "" is returned only if both fail
    (the caller then saves EMPTY_ANSWER_FALLBACK, never "")."""
    messages.append({"role": "user", "content": (
        instruction if instruction is not None
        else f"{FORCED_SYNTHESIS_PROMPT}{(' ' + extra) if extra else ''}")})
    text = ""
    for attempt in (1, 2):
        _t = time.perf_counter()
        turn = provider.final(system, messages)
        _timing(timings, f"{provider.final_label}[{reason}]"
                + ("" if attempt == 1 else "[retry]"), time.perf_counter() - _t)
        text = turn.text
        if text.strip():
            break
    if turn.truncated and text.strip():
        text += LENGTH_LIMIT_NOTE          # never end silently mid-sentence
    return text


def _fmt_usd(v) -> str:
    return f"${float(v):,.2f}"


def fin_review_guarantee(text: str, evidence: dict) -> str:
    """Server-side backstop for the review answer: the margin targets and the
    working-hypothesis sentence come from SQL results, so if the model left
    either out they are appended verbatim -- never recomputed by the model."""
    if not text.strip():
        return text
    add = []
    t = evidence.get("targets")
    if t and not all(_fmt_usd(t[k]) in text for k in
                     ("one_margin_point", "two_margin_points", "three_margin_points")):
        add.append("**Margin targets for this window (target size only, not savings):** "
                   f"1 point = {_fmt_usd(t['one_margin_point'])}; "
                   f"2 points = {_fmt_usd(t['two_margin_points'])}; "
                   f"3 points = {_fmt_usd(t['three_margin_points'])}.")
    sc = evidence.get("scenario")
    if sc and not ("working hypothesis" in text.lower()
                   and "not confirmed savings" in text.lower()):
        add.append(FIN_REVIEW_HYPOTHESIS_SENTENCE.format(
            scenario=f"{float(sc['scenario_outliers_to_median_excl_rent']):,.2f}",
            points=sc["scenario_margin_points"]))
    return text + ("\n\n" + "\n\n".join(add) if add else "")


def _log_timings(timings: list, model: str, aborted: bool = False,
                 provider: str | None = None, usage: dict | None = None) -> None:
    """Emit one structured, payload-free timing line per request."""
    total = sum(d for _, d in timings)
    parts = " ".join(f"{lbl}={d:.2f}s" for lbl, d in timings)
    use = " ".join(f"{k}={v}" for k, v in sorted((usage or {}).items()))
    log.info("chat_timing provider=%s model=%s aborted=%s stages=%d "
             "measured_total=%.2fs %s %s", provider or "anthropic", model, aborted,
             len(timings), total, use, parts)


def _timing(timings: list, label: str, seconds: float) -> None:
    """Record one stage duration. Durations only -- never payloads.

    Nothing here logs SQL text, result rows, credentials, tokens or user
    content: a future slow request must be diagnosable from the log without the
    log itself becoming a data-exfiltration surface.
    """
    timings.append((label, round(seconds, 3)))


def _guard_coverage(scopes: list, cache: dict) -> tuple[list[dict], bool]:
    """Forecast coverage for the declared scopes of this turn's R365 forecast
    queries, read as laynes_ro from the allowlisted daily view. Cached per
    request. A store-restricted credential only ever sees its own stores.

    Returns (coverage, unavailable). A failed read is cached as None and
    reported as unavailable -- never as an empty list, which would read as
    "every store fully covered"."""
    out: list[dict] = []
    unavailable = False
    pol = store_scope.current()
    for sc in scopes:
        if sc not in cache:
            est, start, end = sc
            try:
                conn = _ro_conn()
                try:
                    conn.set_session(readonly=True, autocommit=False)
                    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                        cur.execute(f"SET statement_timeout = {STATEMENT_TIMEOUT_MS}")
                        cache[sc] = financial_guard.forecast_coverage(cur, est, start, end)
                finally:
                    conn.rollback()
                    conn.close()
            except (psycopg2.Error, ValueError) as e:
                log.warning("financial_guard coverage unavailable: %s", type(e).__name__)
                cache[sc] = None
        if cache[sc] is None:
            unavailable = True
            continue
        for c in cache[sc]:
            if pol is not None and int(c["establishment_id"]) not in pol.allowed:
                continue
            out.append(c)
    return out, unavailable


def _financial_guard_final(text: str, scopes: list, cache: dict, steps: list) -> str:
    """Last, deterministic pass on every answer path: if a financial table
    still does not add up, or partial forecast coverage is still unstated,
    append the server-computed facts instead of sending the report as is."""
    if not text or not text.strip():
        return text
    coverage, unavailable = _guard_coverage(scopes, cache) if scopes else ([], False)
    issues = financial_guard.review(text, coverage, unavailable)
    timed_out = sum(1 for s in steps if s.get("timeout"))
    tnote = financial_guard.timeout_note(text, timed_out)
    if tnote:
        steps.append({"sql": None, "row_count": None, "error": None,
                      "timeout_note": True, "timed_out_queries": timed_out})
    if not issues:
        if scopes:
            steps.append({"sql": None, "row_count": None, "error": None,
                          "financial_guard": {"action": "passed"}})
        return text + ("\n\n" + tnote if tnote else "")
    note = financial_guard.final_note(issues, coverage, text)
    steps.append({"sql": None, "row_count": None, "error": None,
                  "financial_guard": {"action": "note_appended" if note else "flagged",
                                      "coverage_unavailable": unavailable,
                                      "issues": [f"{i.kind}: {i.row}" for i in issues]}})
    extra = [x for x in (note, tnote) if x]
    return text + ("\n\n" + "\n\n".join(extra) if extra else "")


def answer_question(history: list[dict], question: str, model: str | None = None,
                    attachments: list[dict] | None = None) -> ChatResult:
    """
    history: prior turns as [{"role": "user"|"assistant", "content": str}, ...]
    model: override the default MODEL for this call (e.g. a per-conversation choice).
    attachments: Anthropic-shaped content blocks (image / document / text) sent
        with this question only; they are not replayed on later turns. The
        OpenAI provider converts them to its own input parts.
    Returns ChatResult(answer, steps). Raises anthropic.APIError (Claude) or
    chat_providers.ProviderError (OpenAI) on API failure.

    The model id selects the provider (chat_providers.make_provider). Only the
    transport differs: every tool call below -- check_data, run_sql,
    enforce_scope, the trust gates, the review budget, the blocked verdict and
    forced synthesis -- is executed here, identically, for both providers.
    """
    model = model or MODEL
    # Bank tools (bank_chat.py) are offered ONLY when enabled, the provider is
    # approved for bank data and the authenticated user has authorized
    # accounts; otherwise [] and this turn is exactly as before.
    bank_tools = bank_chat.tools_for_request(
        chat_providers.PROVIDER_OPENAI if chat_providers.is_openai_model(model)
        else chat_providers.PROVIDER_ANTHROPIC)
    provider = chat_providers.make_provider(
        model, [CHECK_DATA_TOOL, RUN_SQL_TOOL] + bank_tools,
        anthropic_timeout=ANTHROPIC_TIMEOUT_SECONDS,
        anthropic_max_retries=ANTHROPIC_MAX_RETRIES)
    history, resume_note = annotate_history(history)
    messages: list = provider.start(history, question, attachments)
    # A resumed conversation gets at most one nudge to re-check data before
    # answering from memory of the earlier turns.
    resume_nudge_pending = resume_note is not None

    steps: list[dict] = []
    final_text = ""
    timings: list = []
    t_request = time.perf_counter()
    # Request-scoped only: created here, discarded when this call returns. It is
    # never shared between requests or users, so it cannot serve stale or
    # cross-tenant metadata.
    scope_cache: dict = {}                  # one profile per (scope, domains) per turn
    # Set once a required domain fails its own gate. The loop then makes ONE
    # more model call, without tools, to explain the verdict -- instead of
    # letting the model probe scope after scope for a usable one.
    blocked: dict | None = None
    # Sources that failed while others passed (partial_trust_context): the turn
    # continues on the trusted ones, and these stay unqueryable.
    partial_untrusted: set = set()
    partial_events = 0
    last_meta: list[dict] = []              # first gated scope, for the answer
    # Financial report guard: the declared scopes of successful R365 forecast
    # queries, their coverage (computed once), and ONE corrective rewrite.
    forecast_scopes: list = []
    guard_cov: dict = {}
    guard_retry_used = False

    system = [
        {"type": "text", "text": _system_static(),
         "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": _system_today()},
    ]
    if resume_note:
        system.append({"type": "text", "text": resume_note})
    if bank_tools:
        system.append({"type": "text", "text": bank_chat.BANK_RULES})
    # FINANCIAL_WASTE_REVIEW: a fixed window, three set-based queries and a hard
    # run_sql budget instead of open-ended exploration.
    review = None
    review_ev: dict = {}                    # SQL-computed targets / scenario
    sql_calls = 0
    if is_financial_waste_review(question):
        try:
            review = fin_review_window(question)
        except psycopg2.Error as e:
            review = {"periods": [], "error": str(e).strip()[:200]}
        system.append({"type": "text", "text": fin_review_plan(review)})
        steps.append({"sql": None, "row_count": None, "error": review.get("error"),
                      "intent": "FINANCIAL_WASTE_REVIEW",
                      "window": [p["label"] for p in review.get("periods", [])]})
    for _loop in range(MAX_LOOPS):
        elapsed = time.perf_counter() - t_request
        if elapsed > REQUEST_DEADLINE_SECONDS:
            _timing(timings, "deadline_exceeded", elapsed)
            _log_timings(timings, model, aborted=True, provider=provider.name,
                         usage=provider.usage)
            raise ChatTimeout(
                f"analysis exceeded {REQUEST_DEADLINE_SECONDS:.0f}s after "
                f"{_loop} tool round-trip(s)")
        _t = time.perf_counter()
        turn = provider.turn(system, messages)
        _timing(timings, f"{provider.call_label}[{_loop}]",
                time.perf_counter() - _t)

        if (turn.stop != "tool_use" and resume_nudge_pending and not steps
                and not turn.truncated):
            # Resumed thread, and the model answered without checking any data:
            # once, ask it to re-check rather than reuse an old availability
            # claim. It may still answer as-is if no data is involved.
            resume_nudge_pending = False
            provider.add_assistant(messages, turn)
            messages.append({"role": "user", "content": RESUME_RECHECK_PROMPT})
            steps.append({"sql": None, "row_count": None, "error": None,
                          "resume_recheck": True})
            continue
        resume_nudge_pending = False
        if turn.stop != "tool_use":
            final_text = turn.text
            # max_tokens: the output budget ran out -- with thinking/reasoning
            # on, often before ANY text (jobs 252-254 saved empty answers this
            # way). Reasoning alone is never an answer. The evidence is already
            # in `messages`, so ask once more, tools off.
            if turn.truncated or not final_text.strip():
                final_text = _forced_synthesis(
                    provider, model, system, messages, timings,
                    turn.stop) or final_text
                steps.append({"sql": None, "row_count": None, "error": None,
                              "forced_synthesis": turn.stop})
            elif not guard_retry_used and _loop < MAX_LOOPS - 1:
                # Deterministic financial-report check: a table whose sales,
                # forecast and difference do not add up, or partial forecast
                # coverage left unstated, goes back ONCE with the facts.
                coverage, cov_unavailable = _guard_coverage(forecast_scopes, guard_cov)
                issues = [i for i in financial_guard.review(final_text, coverage, cov_unavailable)
                          if i.kind in financial_guard.REWRITABLE]
                if issues:
                    guard_retry_used = True
                    provider.add_assistant(messages, turn)
                    messages.append({"role": "user", "content":
                                     financial_guard.correction_prompt(issues, coverage)})
                    steps.append({"sql": None, "row_count": None, "error": None,
                                  "financial_guard": {
                                      "action": "rewrite_requested",
                                      "issues": [f"{i.kind}: {i.row}" for i in issues]}})
                    continue
            break

        provider.add_assistant(messages, turn)
        tool_results = []          # (call_id, content, is_error), provider-neutral
        for block in turn.calls:
            if block.bad_args:
                # Malformed arguments are never guessed at or executed.
                steps.append({"sql": None, "row_count": None,
                              "error": f"tool arguments rejected: {block.bad_args}"})
                tool_results.append((block.id, f"ERROR: {block.bad_args}. Call the "
                                     "tool again with a JSON object of arguments.", True))
                continue

            if block.name == "check_data":
                step = {"sql": None, "row_count": None, "error": None,
                        "check": dict(block.input)}
                try:
                    _t = time.perf_counter()
                    meta = meta_profile(block.input.get("establishment_id"),
                                        block.input["period_start"],
                                        block.input["period_end"],
                                        domains=block.input.get("domains"),
                                        cache=scope_cache)
                    step["meta"] = meta
                    step["domains"] = meta.get("domains")
                    step["cache"] = meta.get("_cache")
                    step["seconds"] = round(time.perf_counter() - _t, 3)
                    # A non-Revel profile has no Revel reconciliation block; the
                    # domain gate's own verdict is what matters there.
                    step["status"] = (meta["reconciliation"]["status"]
                                      if "reconciliation" in meta
                                      else ("PASS" if meta["analysis_permitted"]
                                            else "FAIL"))
                    _timing(timings, "check_data["
                            + ",".join(meta.get("domains") or []) + ","
                            + str(meta.get("_cache")) + "]", step["seconds"])
                    payload_meta = meta
                    if not meta["analysis_permitted"] and blocked is None:
                        req = block.input.get("domains") or meta.get("domains")
                        partial = (partial_trust_context(meta, req)
                                   if partial_events < PARTIAL_TRUST_LIMIT else None)
                        if partial is not None:
                            # Some sources passed: keep going on those. The
                            # failed ones stay unqueryable (enforce_scope).
                            partial_events += 1
                            partial_untrusted.update(partial["untrusted_domains"])
                            payload_meta = dict(meta, partial_trust=partial)
                            step["partial_trust"] = {
                                "trusted": partial["trusted_domains"],
                                "untrusted": partial["untrusted_domains"]}
                        else:
                            blocked = blocked_domain_context(meta, req)
                            _attach_store_breakdown(blocked, meta, scope_cache)
                            step["short_circuit"] = True
                    tool_results.append((block.id, json.dumps(
                        payload_meta, default=str, separators=(",", ":")), False))
                except (psycopg2.Error, KeyError, ValueError) as e:
                    step["error"] = str(e).strip()
                    tool_results.append((block.id, f"ERROR: {step['error']}", True))
                steps.append(step)
                continue

            if block.name in bank_chat.TOOL_NAMES and bank_tools:
                # Read-only bank tools: validated arguments, fixed SQL, scoped
                # by the database to the authenticated user's accounts. The
                # step records arguments and a row count, never rows.
                _t = time.perf_counter()
                content, step, is_err = bank_chat.dispatch(block.name, block.input)
                _timing(timings, f"bank:{block.name}", time.perf_counter() - _t)
                steps.append(step)
                tool_results.append((block.id, content, is_err))
                continue

            if block.name != "run_sql":
                # Every call gets a result (OpenAI rejects an unanswered call);
                # only check_data, run_sql and (when offered) the bank tools exist.
                tool_results.append((block.id, f"ERROR: unknown tool {block.name!r}", True))
                continue

            sql = block.input.get("sql", "")
            step = {"sql": sql, "row_count": None, "error": None}
            if review is not None and sql_calls >= FIN_REVIEW_SQL_BUDGET:
                step["error"] = "not executed: review tool budget reached"
                tool_results.append((block.id, (
                    f"NOT EXECUTED: this review is limited to "
                    f"{FIN_REVIEW_SQL_BUDGET} queries. Answer from the "
                    f"results you already have."), True))
                steps.append(step)
                continue
            sql_calls += 1
            _t_sql = time.perf_counter()
            try:
                # A12: the server reconciles the declared scope itself, before
                # the SQL reaches the database. This does not depend on the
                # model having called check_data.
                gate_meta = enforce_scope(
                    sql,
                    block.input.get("establishment_id"),
                    block.input.get("period_start"),
                    block.input.get("period_end_exclusive"),
                    cache=scope_cache,
                )
                _timing(timings, "enforce_scope", time.perf_counter() - _t_sql)
                if gate_meta is not None:
                    step["gate"] = (gate_meta["reconciliation"]["status"]
                                    if "reconciliation" in gate_meta
                                    else ("PASS" if gate_meta["analysis_permitted"]
                                          else "FAIL"))
                    step["domains"] = gate_meta.get("domains")
                    step["gate_cache"] = gate_meta.get("_cache")
                    if not last_meta:
                        last_meta.append(gate_meta)
                _t_exec = time.perf_counter()
                out = run_sql(sql)
                step["sql_seconds"] = round(time.perf_counter() - _t_exec, 3)
                _timing(timings, "run_sql", time.perf_counter() - _t_exec)
                step["row_count"] = out["row_count"]
                if financial_guard.needs_forecast_check(sql):
                    _sc = (block.input.get("establishment_id"),
                           block.input.get("period_start"),
                           block.input.get("period_end_exclusive"))
                    if _sc[1] and _sc[2] and _sc not in forecast_scopes:
                        forecast_scopes.append(_sc)
                if review is not None and out["rows"]:
                    _r0 = out["rows"][0]
                    if "three_margin_points" in _r0:
                        review_ev["targets"] = _r0
                    if "scenario_outliers_to_median_excl_rent" in _r0:
                        review_ev["scenario"] = _r0
                _fin_note = r365_fin_result_note(gate_meta, sql)
                if _fin_note:
                    out["r365_financial_note"] = _fin_note
                _hme_ex = hme_server_exclusions(gate_meta, sql)
                if _hme_ex:
                    # run_sql already removed these rows; tell the model, and
                    # record them so the final answer discloses them regardless.
                    step["hme_store_days_excluded"] = _hme_ex
                    out["hme_trust_note"] = (
                        hme_exclusion_note(_hme_ex) + " These rows were removed by "
                        "the server before the query ran; do not present any HME "
                        "total from these results as complete or as a network total.")
                payload = json.dumps(out, separators=(",", ":"))
                # keep tool payload bounded
                if len(payload) > 60000:
                    payload = json.dumps(
                        {"columns": out["columns"], "rows": out["rows"][:200],
                         "row_count": out["row_count"], "note": "truncated to 200 rows",
                         **({"hme_trust_note": out["hme_trust_note"]}
                            if "hme_trust_note" in out else {})},
                        separators=(",", ":"),
                    )
                tool_results.append((block.id, payload, False))
            except ScopeError as e:
                # Per-scope, not turn-wide: a failed scope stays failed (the
                # result is cached), but a DIFFERENT scope is free to be
                # reconciled on its own merits. Pivoting from a broken period to
                # a sound one is legitimate; it cannot skip the gate, because
                # enforce_scope runs again for the new scope.
                step["error"] = str(e).strip()
                if blocked is None:
                    _gm = scope_cache.get(
                        (block.input.get("establishment_id"),
                         block.input.get("period_start"),
                         block.input.get("period_end_exclusive"),
                         tuple(sorted(domains_for_relations(_relations_in(sql))))))
                    _failed = ({d for d, v in (_gm.get("domain_verdicts") or {}).items()
                                if not v["trusted"] and not v.get("advisory")}
                               if _gm is not None and not _gm.get("analysis_permitted")
                               else set())
                    if (_failed and partial_events < PARTIAL_TRUST_LIMIT
                            and not _failed & {DOMAIN_REVEL, DOMAIN_IDENTITY}
                            and ((partial_untrusted and _failed <= partial_untrusted)
                                 or _trusted_source_seen(scope_cache, _failed))):
                        # A source already reported as failed was queried
                        # anyway. Refuse that statement only; the trusted
                        # sources stay usable for the rest of the turn.
                        partial_events += 1
                        step["partial_trust_rejection"] = sorted(_failed)
                        _why = step["error"].replace(SCOPE_STOP_SENTENCE, ".")
                        tool_results.append((block.id, (
                            "REJECTED BEFORE EXECUTION (this statement only): " + _why
                            + " " + ", ".join(sorted(_failed)) + " failed its own "
                            "trust gate; other sources are judged separately. Do not "
                            "query " + ", ".join(sorted(_failed)) + " again in this "
                            "turn; continue with the sources that pass and report the "
                            "failed source separately, once, with its reason."), True))
                        steps.append(step)
                        continue
                    if _gm is not None:
                        blocked = blocked_domain_context(_gm, _gm.get("domains"))
                        blocked["rejected_query_error"] = step["error"]
                        if not _gm.get("analysis_permitted"):
                            _attach_store_breakdown(blocked, _gm, scope_cache)
                        if _gm.get("analysis_permitted"):
                            # The source passed its gate; only this query was
                            # refused (e.g. missing date bounds). Earlier results
                            # stay valid evidence -- say so, do not call the
                            # source untrusted.
                            blocked["source_trusted"] = True
                            blocked["instruction"] = (
                                "The data source PASSED its trust gate; one query "
                                "was rejected before execution (rejected_query_error). "
                                "Do NOT retry it. Answer from the results of the "
                                "queries that already succeeded in this turn, and "
                                "say which deeper query could not be completed and why.")
                        step["short_circuit"] = True
                tool_results.append(
                    (block.id, f"REJECTED BEFORE EXECUTION: {step['error']}", True))
                steps.append(step)
                continue
            except (SqlError, psycopg2.Error) as e:
                step["error"] = str(e).strip()
                if financial_guard.is_timeout_error(e):
                    # A timeout is a query-size problem, never evidence that
                    # data is missing: say so to the model explicitly.
                    step["timeout"] = True
                    tool_results.append((block.id, financial_guard.TIMEOUT_TOOL_MESSAGE.format(
                        seconds=STATEMENT_TIMEOUT_MS / 1000), True))
                else:
                    tool_results.append((block.id, f"ERROR: {step['error']}", True))
            steps.append(step)
        provider.add_tool_results(messages, tool_results)

        if blocked is not None:
            # A trusted R365 scope checked earlier in this turn stays answerable
            # even though another source just failed: hand its figures over,
            # computed in SQL, because the call below has no tools.
            for c_key, c_meta in list(scope_cache.items()):
                # scope_cache also holds non-scope entries (the per-store
                # Revel breakdown is keyed ("store_breakdown", start, end));
                # only 4-part (est, start, end, domains) keys are scopes.
                if not (isinstance(c_key, tuple) and len(c_key) == 4):
                    continue
                c_est, c_start, c_end, c_doms = c_key
                if (DOMAIN_R365 in c_doms and "r365_trusted_figures" not in blocked
                        and (c_meta.get("r365") or {}).get("available")
                        and not any(_is_r365_ops_reason(x)
                                    for x in c_meta.get("blocking_reasons") or [])):
                    try:
                        blocked["r365_trusted_figures"] = r365_trusted_figures(
                            c_est, c_start, c_end)
                    except psycopg2.Error as e:
                        blocked["r365_trusted_figures_error"] = str(e).strip()[:200]
            # Deterministic verdict reached. One more call, WITHOUT tools, so
            # the model can only explain -- it cannot spend further round-trips
            # hunting for a usable scope. It goes through the common synthesis
            # helper (thinking off, one retry), over every result gathered so far.
            if blocked.get("source_trusted"):
                how = ("Compose the final answer now from the successful tool "
                       "results above. State which deeper query could not be "
                       "completed and why (rejected_query_error); do not present "
                       "its missing result as zero or as a finding.")
            else:
                how = ("Compose the final answer now. State plainly which source "
                       "is unusable and why, give the user whatever the trusted "
                       "source(s) above still support, and do not attempt the "
                       "comparison that the untrusted source would have required.")
            final_text = _forced_synthesis(
                provider, model, system, messages, timings, "blocked",
                instruction=(
                    "DATA TRUST VERDICT (authoritative, do not re-check):\n"
                    + json.dumps(blocked, default=str, separators=(",", ":"))
                    + "\n\n" + how
                    + " Quote only figures that appear in the tool results above: "
                      "you cannot run SQL now, so do not compute new totals, sums "
                      "or ratios by hand."
                    + (" " + FIN_REVIEW_SYNTHESIS_RULES if review is not None else "")))
            steps.append({"sql": None, "row_count": None, "error": None,
                          "short_circuit": True, "forced_synthesis": "blocked",
                          "blocked_domains": blocked.get("question_domains")})
            break

        if review is not None and sql_calls >= FIN_REVIEW_SQL_BUDGET:
            final_text = _forced_synthesis(
                provider, model, system, messages, timings, "review_budget",
                FIN_REVIEW_SYNTHESIS_RULES)
            steps.append({"sql": None, "row_count": None, "error": None,
                          "forced_synthesis": "review_budget"})
            break
    else:
        # Out of round-trips: keep what was found rather than discard it.
        final_text = _forced_synthesis(provider, model, system, messages, timings,
                                       "max_loops") or (
            "I wasn't able to get to a clean answer within a few tries. "
            "Try rephrasing, or narrow the question to one location / date range.")
        steps.append({"sql": None, "row_count": None, "error": None,
                      "forced_synthesis": "max_loops"})

    _timing(timings, "TOTAL", time.perf_counter() - t_request)
    _log_timings(timings, model, provider=provider.name, usage=provider.usage)
    if review is not None:
        final_text = fin_review_guarantee(final_text, review_ev)
    final_text = _financial_guard_final(final_text, forecast_scopes, guard_cov, steps)
    final_text = _hme_trust_guard_final(final_text, steps)
    result = ChatResult(final_text.strip() or EMPTY_ANSWER_FALLBACK, steps)
    result.timings = timings
    result.provider = provider.name
    result.usage = dict(provider.usage)
    return result

# 02 Judgment tools (round 1) `[draft]`
Scope: `check_deadline_risk`, `check_quantity`, `check_price`, `compute_shortage_runway`, `evaluate_offer`.
Vocabulary follows `CONTEXT.md`. All five are `layer="judgment", side_effect="read"`: deterministic Python over the
data factory tables, no LLM inside. The LLM reads the typed result and the `verdict`; it never recomputes.
## 0. Principles
- **Reuse radar.** The Run-out Day, daily use, stock and next arrival come from the `run_out` table. A tool never rebuilds stock, BOM or shipment logic. Anything radar cannot answer (what-if arrival date) is a small function added to `radar.py` and called by the tools (see Open questions).
- **Tolerances from customer config** (`config/judgment.yaml`, section 7). A missing key is an error (`ConfigMissing`), never a silent default.
- **Never judge what we do not trust.** A Part or Order Line on the Needs-a-Look List, or a `run_out` row with a note such as "cannot work out a Run-out Day", gives verdict `UNKNOWN` plus `reason`. Not a guess.
- **Evidence.** Every result carries `evidence: list[Evidence]` (with source file and row where known); the chase email quotes it.
## 1. Shared types and verdict enums
Bundles and reply branches switch on these. Strings are stable, upper snake case, never renamed without a version bump.
```python
class Evidence(BaseModel):
    table: str; key: str; field: str; value: str | float | None
    src_file: str | None = None; src_row: int | None = None
class Fit(str, Enum):          # per dimension: time, quantity, price
    BETTER_OR_EQUAL = "BETTER_OR_EQUAL"    # as good as or better than the original condition
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"  # worse, but inside the configured tolerance
    OUTSIDE_TOLERANCE = "OUTSIDE_TOLERANCE"
    UNKNOWN = "UNKNOWN"                    # data missing or not trusted
class DeadlineVerdict(str, Enum):
    ON_TRACK = "ON_TRACK"          # arrives before Run-out Day by more than the buffer
    AT_RISK = "AT_RISK"            # arrives before Run-out Day but inside the buffer, or late vs request
    LINE_STOPPER = "LINE_STOPPER"  # arrival after the Part's Run-out Day (CONTEXT definition)
    NO_RUNOUT = "NO_RUNOUT"        # no Run-out Day within the radar horizon; lateness is only a delay
    UNKNOWN = "UNKNOWN"
class QuantityVerdict(str, Enum):
    MATCHES = "MATCHES"
    SHORT_CONFIRMED = "SHORT_CONFIRMED"      # confirmed < ordered, outside tolerance
    OVER_CONFIRMED = "OVER_CONFIRMED"        # confirmed > ordered, outside tolerance
    PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED"  # receipts < ordered, line still open
    OVER_RECEIVED = "OVER_RECEIVED"          # receipts > ordered, outside tolerance
    BELOW_MOQ = "BELOW_MOQ"                  # ordered/offered below Agreed Terms minimum order
    UNCONFIRMED = "UNCONFIRMED"              # no confirmed quantity on record
    UNKNOWN = "UNKNOWN"
class PriceVerdict(str, Enum):
    WITHIN_TOLERANCE = "WITHIN_TOLERANCE"    # includes exact match
    BELOW_CONTRACT = "BELOW_CONTRACT"        # cheaper than Agreed Terms (favourable, still reported)
    ABOVE_TOLERANCE = "ABOVE_TOLERANCE"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"  # different currency, no fx rate in config
    NO_TERMS = "NO_TERMS"                    # no Agreed Terms row for (supplier, part)
    UNKNOWN = "UNKNOWN"
class RunwayBand(str, Enum):
    CRITICAL = "CRITICAL"; SHORT = "SHORT"; WATCH = "WATCH"; COMFORTABLE = "COMFORTABLE"
    NO_RUNOUT = "NO_RUNOUT"; UNKNOWN = "UNKNOWN"
class OfferFit(str, Enum):     # overall, from the three Fit values
    FULL_MATCH = "FULL_MATCH"; ACCEPTABLE = "ACCEPTABLE"; NEGOTIABLE = "NEGOTIABLE"
    UNACCEPTABLE = "UNACCEPTABLE"; UNKNOWN = "UNKNOWN"
class OfferAction(str, Enum):  # what the case should do next; the reply branches switch on this
    ACCEPT = "ACCEPT"; COUNTER = "COUNTER"; REJECT = "REJECT"; ESCALATE = "ESCALATE"
```
`ESCALATE` is the only action that ends in `escalate_to_human`; `ACCEPT` is never returned for a supplier switch (section 6).
## 2. `check_deadline_risk`
**Description (LLM-facing):** Is the date this Order Line will arrive still early enough? Compares the line's expected arrival
(or an `offered_date` you pass) with the Part's Run-out Day from the Shortage Radar. Use when a confirmation is late or missing,
a Shipment slips, or a supplier proposes a new date. Returns LINE_STOPPER when the arrival falls after the Run-out Day.
```python
class DeadlineRisk(BaseModel):
    order_number: str; line_number: str; part_id: str
    requested_date: date | None; promised_date: date | None
    effective_arrival: date | None        # offered_date, else shipment eta, else promised_date, else requested_date
    arrival_basis: Literal["offered","shipment","promised","requested","none"]
    run_out_day: date | None              # radar, recomputed with effective_arrival when offered_date is given
    slack_workdays: int | None            # run_out_day minus arrival in workdays; negative = after Run-out Day
    delay_days_vs_request: int | None
    verdict: DeadlineVerdict
    reason: str; evidence: list[Evidence]
```
```python
def check_deadline_risk(order_number: str, line_number: str, offered_date: date | None = None) -> DeadlineRisk
```
Logic:
1. Load the Order Line. Status `cancelled`/`delivered`, or a Cancellation Line: return `UNKNOWN` with reason "not open" (never chased).
2. Pick `effective_arrival` in the same order radar uses: `offered_date`, else the Shipment ETA carrying this line, else `promised_date`, else `requested_date`. Record `arrival_basis`. Only `requested` (not confirmed by the supplier) is flagged in `reason`.
3. Read the `run_out` row for the Part. No row, or note says no Run-out Day can be worked out: `UNKNOWN`.
4. `offered_date` given: `run_out_day = radar.run_out_with(part_id, order, arrival=offered_date)`, because radar counted this line at its old date. Without it, use the stored `run_out_day` as is.
5. `run_out_day` is None (horizon covers it): `NO_RUNOUT`.
6. `slack = workdays(arrival, run_out_day)`. `slack < 0` -> `LINE_STOPPER`. `slack < deadline.buffer_workdays` -> `AT_RISK`. `delay_days_vs_request > deadline.late_grace_days` with positive slack also `AT_RISK`. Else `ON_TRACK`.
Config: `deadline.buffer_workdays`, `deadline.late_grace_days`.
Edge cases: arrival on the Run-out Day is `LINE_STOPPER`. Weekend arrival counts as the next production day. Radar nets all lines of a Part, so slack is per Part (say so in `reason`). Several Shipments: radar counts all on the last ETA; keep its note.
## 3. `check_quantity`
**Description:** Compares ordered, confirmed and received quantity for one Order Line, and the minimum order from the Agreed Terms.
Use when a confirmation or delivery shows a different quantity, or before you chase for the rest. Returns what is open and a verdict.
```python
class QuantityCheck(BaseModel):
    order_number: str; line_number: str; part_id: str; unit: str
    ordered: float            # net of Cancellation Lines (as radar's `ordered`)
    confirmed: float | None   # Order Confirmation quantity, None if no confirmation
    received: float           # sum of Goods Receipts for (order, part)
    open_qty: float           # max(ordered - received, 0)
    min_order_qty: float | None
    delta_confirmed: float | None; delta_confirmed_pct: float | None
    delta_received: float
    verdict: QuantityVerdict
    reason: str; evidence: list[Evidence]
```
```python
def check_quantity(order_number: str, line_number: str, offered_qty: float | None = None) -> QuantityCheck
```
Logic: (1) ordered = net of lines in the newest Source File (reuse radar's netting; factor it out of `radar()` into a function). (2) received = Goods Receipts per (order, part), also those after `as_of`. (3) confirmed = Order Confirmation quantity; if `offered_qty` is given it replaces `confirmed`. (4) Verdict order, first match wins: no confirmation and line open -> `UNCONFIRMED`; `|ordered - confirmed|` inside tolerance -> continue, outside -> `SHORT_CONFIRMED` / `OVER_CONFIRMED`; received > ordered outside tolerance -> `OVER_RECEIVED`; 0 < received < ordered and open -> `PARTIALLY_RECEIVED`; `ordered < min_order_qty` -> `BELOW_MOQ`; else `MATCHES`.
Config: `quantity.tolerance_pct`, `quantity.tolerance_abs_units`, `quantity.tolerance_mode` (`either`|`both`: within if pct OR abs, or pct AND abs).
Edge cases: ordered <= 0 after netting -> `UNKNOWN`. Unit differs between order and terms -> `UNKNOWN`. Sums are per (order, part) as in radar. Receipts with no order number are `data_check`'s job.
## 4. `check_price`
**Description:** Compares a unit price with the Agreed Terms for this Supplier and Part: the Order Line's price, or an `offered_price` from a confirmation or notice. Use when a price looks different. Returns contract price, difference in percent and money, and whether it is inside the Customer's tolerance.
```python
class PriceCheck(BaseModel):
    order_number: str | None; line_number: str | None
    supplier_id: str; part_id: str
    contract_price: float | None; contract_currency: str | None
    checked_price: float; checked_currency: str; checked_source: Literal["order_line","offered"]
    delta_abs: float | None; delta_pct: float | None       # (checked - contract) / contract, in contract currency
    exposure: float | None     # delta_abs * open_qty: money at stake on this line
    terms_note: str | None     # Agreed Terms `note`, text only (price change rules), shown not parsed
    verdict: PriceVerdict
    reason: str; evidence: list[Evidence]
```
```python
def check_price(supplier_id: str, part_id: str, order_number: str | None = None,
                line_number: str | None = None, offered_price: float | None = None,
                offered_currency: str | None = None) -> PriceCheck
```
Logic: (1) Agreed Terms for (supplier, part); none -> `NO_TERMS` (the caller may pass the original supplier's terms for a quote, see `evaluate_offer`). (2) checked price = `offered_price`, else the Order Line's `unit_price`. (3) Different currency: convert with `price.fx` from config; no rate -> `CURRENCY_MISMATCH`. (4) `delta_pct`; `delta_pct < 0` and outside tolerance -> `BELOW_CONTRACT`; `<= tolerance` -> `WITHIN_TOLERANCE`; else `ABOVE_TOLERANCE`. (5) `exposure` uses `open_qty` from `check_quantity`.
Config: `price.tolerance_pct`, `price.tolerance_abs` (per currency, optional: tiny prices, rounding), `price.fx`.
Edge cases: contract price 0 or missing -> `UNKNOWN`. Pass if inside pct OR abs. `terms_note` (e.g. index clause) is shown in `reason`, not decided. Conflicting `agreed_terms` -> `UNKNOWN`, cite the Conflict.
## 5. `compute_shortage_runway`
**Description:** How long does the Stock of a Part last? Reads the Shortage Radar for one or several Parts and returns the Run-out Day, the number of production days left and a band. Use to rank which Parts to chase first (Chase Priority) or to see how urgent a delay is.
```python
class Runway(BaseModel):
    part_id: str; name: str | None
    stock: float | None; daily_use: float
    run_out_day: date | None
    next_arrival: date | None; next_arrival_qty: float | None   # parsed from radar's next_arrival text
    runway_workdays: int | None      # production days from as_of to run_out_day
    cover_days_no_incoming: float | None   # stock / daily_use, shown separately, never mixed with the Run-out Day
    band: RunwayBand
    note: str                        # radar note, passed through
class RunwayReport(BaseModel):
    as_of: date; parts: list[Runway]   # sorted by Chase Priority: run_out_day ascending, None last
```
```python
def compute_shortage_runway(part_ids: list[str] | None = None, within_workdays: int | None = None) -> RunwayReport
```
Logic: (1) read `run_out` (and `as_of` radar returns). (2) `runway_workdays` = workdays between `as_of` and `run_out_day`. (3) Band by thresholds: `<= critical_days` CRITICAL, `<= short_days` SHORT, `<= watch_days` WATCH, else COMFORTABLE; no Run-out Day with daily use > 0 -> `NO_RUNOUT`; stock unknown or note "cannot work out" -> `UNKNOWN`. (4) Filter by `within_workdays`, sort.
Config: `runway.critical_days`, `runway.short_days`, `runway.watch_days`.
Edge cases: Built-in Part -> `UNKNOWN`, reason points to the host Part. Part not in the Production Plan -> `NO_RUNOUT`. Stale stock (older than `runway.max_stock_age_days`) warns in `note`. Days of cover stays its own field, never the Run-out Day.
## 6. `evaluate_offer`
**Description:** Scores a supplier's offer against the original conditions of an Order Line: time, quantity and price. Works for
(a) the current supplier changing date, quantity or price, and (b) a quote from another known supplier answering an RFQ.
Returns a fit per dimension, an overall fit, and the next action: ACCEPT, COUNTER (with the points to push back on),
REJECT or ESCALATE. Call it once per offer; compare several quotes by sorting on `action`, then `score`.
```python
class Offer(BaseModel):
    source: Literal["SAME_SUPPLIER_CHANGE", "OTHER_SUPPLIER_QUOTE"]
    supplier_id: str                       # must exist in `supplier` (known-supplier rule)
    part_id: str
    quantity: float | None = None          # None = unchanged / not stated
    unit_price: float | None = None; currency: str | None = None
    deliveries: list[tuple[date, float]] = []   # (date, qty); one entry for a single delivery, several for partials
    min_order_qty: float | None = None
    valid_until: date | None = None
    evidence_ref: str | None = None        # email id / document id the offer was read from
class Baseline(BaseModel):                 # the original conditions, filled by the tool, shown in the output
    order_number: str; line_number: str; part_id: str
    need_date: date | None                 # requested_date of the Order Line
    need_qty: float                        # open_qty from check_quantity (ordered minus received)
    ref_price: float | None; ref_currency: str | None   # Agreed Terms of the ORIGINAL supplier, else the line's unit_price
    run_out_day: date | None; daily_use: float
class DimensionResult(BaseModel):
    fit: Fit; original: str; offered: str; delta: str; detail: dict   # detail holds the numbers
class OfferEvaluation(BaseModel):
    baseline: Baseline; offer: Offer
    time: DimensionResult; quantity: DimensionResult; price: DimensionResult
    protects_line: bool | None             # all offered qty needed to bridge arrives on or before the Run-out Day
    covered_workdays: float | None         # offered qty / daily_use: how long the offer carries production
    cost_impact: float | None              # (offered - ref price) * offered qty, in baseline currency
    fit: OfferFit
    action: OfferAction
    counter_points: list[str]              # structured asks, e.g. "price: back to 12.40", "split: 400 by 2026-03-02"
    score: int | None                      # 0-100, only for ranking viable offers
    requires_human: bool; reason: str; evidence: list[Evidence]
```
```python
def evaluate_offer(order_number: str, line_number: str, offer: Offer) -> OfferEvaluation
```
Logic (deterministic, in this order):
1. **Baseline.** Original conditions come from the Order Line, never from the offer: `need_date = requested_date`, `need_qty = open_qty`, `ref_price` = Agreed Terms of the line's supplier (fallback the line's `unit_price`). For `OTHER_SUPPLIER_QUOTE` the baseline is the same; the quote is measured against the failed supplier's conditions, and if the quote supplier has its own Agreed Terms for the Part, `price` detail also shows `check_price` against those. Refuse (`ValueError`) if `offer.supplier_id` is unknown, or is the line's supplier while `source` says OTHER.
2. **Time.** Take the offered `deliveries` (none stated -> keep the current arrival, `Fit.UNKNOWN` if none). Per delivery `check_deadline_risk(offered_date)` logic. `BETTER_OR_EQUAL` if the last needed delivery is on or before `need_date`; `WITHIN_TOLERANCE` if later by at most `offer.time.tolerance_days` and not `LINE_STOPPER`; otherwise `OUTSIDE_TOLERANCE`. Separately `protects_line` = no delivery needed to bridge lands after the Run-out Day (re-simulated with radar's what-if for the whole delivery list, not only the first).
3. **Quantity.** `offered_total = sum(deliveries qty)` or `offer.quantity`. Compare to `need_qty` with `check_quantity` tolerances: `>= need` -> `BETTER_OR_EQUAL`; short but inside tolerance -> `WITHIN_TOLERANCE`; else `OUTSIDE_TOLERANCE`. `offer.min_order_qty > need_qty` * (1 + tolerance) -> `OUTSIDE_TOLERANCE` (we would have to over-buy). Compute `covered_workdays`.
4. **Price.** `check_price` logic with `offer.unit_price` against `ref_price` and `fx`; `PriceVerdict` mapped: `BELOW_CONTRACT`/exact -> `BETTER_OR_EQUAL`, `WITHIN_TOLERANCE`, `ABOVE_TOLERANCE` -> `OUTSIDE_TOLERANCE`, others -> `UNKNOWN`. For `OTHER_SUPPLIER_QUOTE` use the wider `offer.price.tolerance_pct_alt` (a premium is expected when the usual supplier fails); the tolerance applies to unit price, not total.
5. **Overall fit.** Any `UNKNOWN` -> `UNKNOWN`. All `BETTER_OR_EQUAL` -> `FULL_MATCH`. All `BETTER_OR_EQUAL` or `WITHIN_TOLERANCE` -> `ACCEPTABLE`. Exactly the dimensions outside tolerance are all "negotiable" (config `offer.negotiable`, default price and time, not quantity when the line is a Line Stopper) -> `NEGOTIABLE`. Else `UNACCEPTABLE`. Time is a hard gate: `protects_line == False` on a Line Stopper makes the fit `UNACCEPTABLE` for the time dimension even if everything else is great, unless no other option exists (case memory has no other candidate: `ESCALATE`).
6. **Action** (the policy gate sits here, not in the LLM):
   - `action` is a **recommendation**, never an approval. Auto-accept limits and the supplier-switch rule are ToolManager policy (doc 06); the tool returns `cost_impact` and `requires_human`, the policy gate decides whether the recommended `ACCEPT` may run unattended.
   - `SAME_SUPPLIER_CHANGE`: `FULL_MATCH` -> `ACCEPT`; `ACCEPTABLE` -> `ACCEPT` (policy may turn it into escalation by `cost_impact`); `NEGOTIABLE` -> `COUNTER` and fill `counter_points` (target = original condition, or the nearest tolerance edge; for a time problem on a part-delivery offer, ask for a split that covers `daily_use` until the Run-out Day); `UNACCEPTABLE` -> `REJECT` if the line is not a Line Stopper, else `ESCALATE` (rejecting leaves the line stopping); `UNKNOWN` -> `ESCALATE`.
   - `OTHER_SUPPLIER_QUOTE`: switching or splitting an order is a commit. `FULL_MATCH`, `ACCEPTABLE`, `NEGOTIABLE` -> `ESCALATE` with `requires_human=True` and the ranking; `NEGOTIABLE` may first `COUNTER` if `offer.counter_other_supplier` is true. `UNACCEPTABLE` -> `REJECT`. Never `ACCEPT`.
   - Expired `valid_until` before today -> `REJECT` with reason; if it expires within `offer.valid_until_warn_days` the reason says "decide by".
7. **Score** (ranking only, never overrides `action`): `100 - w_time*time_penalty - w_qty*qty_penalty - w_price*price_penalty`, penalties scale 0..1 from tolerance edge to 3x tolerance; weights from config. `None` when `fit == UNKNOWN`.
Config: `offer.time.tolerance_days`, `offer.price.tolerance_pct_alt`, `offer.negotiable`, `offer.counter_other_supplier`, `offer.valid_until_warn_days`, `offer.weights {time, quantity, price}`; plus the keys of `check_quantity`/`check_price`.
Edge cases: partial deliveries short of need but the first beats the Run-out Day -> `protects_line=True`, quantity `OUTSIDE_TOLERANCE`, `COUNTER` for the rest. Offer states one dimension only (a price notice): the others inherit the line values and are `BETTER_OR_EQUAL`. No fx -> price `UNKNOWN`. Quote under a Supplier Part Number must be matched first, else refuse. One call per Order Line.
## 7. Config sketch (`config/judgment.yaml`, per Customer)
```yaml
deadline: {buffer_workdays: 3, late_grace_days: 2}
quantity: {tolerance_pct: 5, tolerance_abs_units: 0, tolerance_mode: either}
price:    {tolerance_pct: 2, tolerance_abs: {EUR: 0.01}, fx: {USD_EUR: 0.92}}
runway:   {critical_days: 5, short_days: 10, watch_days: 20, max_stock_age_days: 3}
offer:
  time: {tolerance_days: 3}
  price: {tolerance_pct_alt: 15}
  negotiable: [price, time]
  counter_other_supplier: false
  valid_until_warn_days: 2
  weights: {time: 0.5, quantity: 0.2, price: 0.3}
```
These tolerances only decide when a difference is *detected* and flagged. They never allow the agent to accept anything financial: that always goes to a human.
## Ownership
Tolerances (price %, quantity %, date days, runway bands, offer weights) live in this judgment config. The financial rule (anything financial needs a human) and the supplier-switch rule live in the ToolManager policy (doc 06); there are no auto-accept limits. `evaluate_offer` returns facts (fits, `cost_impact`, `protects_line`) plus a recommended `action`; it never binds anything.
## Required from the data factory
Assumed to be added (radar.py / doc 01):
```python
radar.workdays(start: date) -> Iterator[date]                       # already exists, expose it
radar.net_ordered(order_number: str, part_id: str) -> float          # Cancellation-Line netting, today inline
radar.run_out_with(part_id: str, arrivals: list[tuple[date, float]],
                   drop_order: str | None = None) -> date | None     # what-if: replace this order's arrival, re-walk the days
radar.as_of() -> date
# doc 01: order_state(order_number, part_id) with due_date, open_qty, unit_price
# doc 01 (proposed): order_confirmation(order_number, line_number, part_id, confirmed_date, confirmed_qty, confirmed_price, currency)
```
`check_quantity.confirmed` reads `confirmed_qty`, `check_price` reads `confirmed_price` (when no `offered_price`), `check_deadline_risk` reads `confirmed_date`. No row gives `UNCONFIRMED` (quantity) / `arrival_basis` falls back to `requested`.
## Mapping to reply flags (doc 04, `changed_conditions`)
| Flag | True when |
|---|---|
| `price_changed` | `PriceVerdict` in `ABOVE_TOLERANCE`, `CURRENCY_MISMATCH` (increase beyond tolerance only). `BELOW_CONTRACT` sets no flag: audit info note, no bundle switch. Offer: `price.fit == OUTSIDE_TOLERANCE` |
| `quantity_changed` | `QuantityVerdict` in `SHORT_CONFIRMED`, `OVER_CONFIRMED`, `BELOW_MOQ`; or offer `quantity.fit != BETTER_OR_EQUAL` |
| `date_changed` | `DeadlineVerdict` in `AT_RISK`, `LINE_STOPPER` (or delay > `late_grace_days`); or offer `time.fit != BETTER_OR_EQUAL` |
`UNKNOWN` verdicts set the flag and add `needs_human`. Bundles: `price_changed` -> `price_guard`, `quantity_changed` -> `quantity_guard`, `date_changed` -> delivery check; several flags -> combined bundle, and one `evaluate_offer` call covers all three.
## Session log
- Verdict enums split into per-dimension `Fit`, overall `OfferFit` and `OfferAction`, so bundles switch on `action` and humans read `fit`; a numeric `score` only ranks multiple quotes.
- `evaluate_offer` measures every offer (also another supplier's quote) against the original Order Line; `OTHER_SUPPLIER_QUOTE` can never return `ACCEPT` because switching supplier is a commit (docs/toolkit/README.md section 5).
- Doubt: single time buffer in workdays may be too crude; Chase Priority may need per-Part buffers (lead time of the Part).
- Round 2: ownership split (tolerances here, auto-accept and switch rule in doc 06); `action` is now explicitly a recommendation.
- `BELOW_CONTRACT` sets no flag (doc 04); evaluate_offer still scores a cheaper offer `BETTER_OR_EQUAL`. Doubt: radar what-if for several deliveries is assumed, not verified.

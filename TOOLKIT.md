# Toolkit & ToolManager (working draft)

Living document. Revise freely. Status markers: `[draft]` `[agreed]` `[open]`.

## 1. Architecture in one picture

```
raw data (portal files, emails, scans)
        |
        v
  DATA FACTORY  --->  typed records (Contract, Order, Confirmation, Shipment, StockLevel, Supplier, ...)
        |
        v
  STATE / READ TOOLS  (query the processed records, scoped per escalation type)
        |
        v
  JUDGMENT TOOLS      (checks that decide which case applies)
        |
        v
  ACTION TOOLS        (email, RFQ, escalate)   <-- gated by ToolManager policy
        |
        v
  CASE MEMORY         (case state, email thread, next follow-up)
```

Agents come from the agent factory. Each agent is created for a trigger and gets
a toolset from the ToolManager, never the full tool list.

## 2. Data Factory (already built, on `main`) `[agreed]`

The data factory exists: `sync.py` -> `pipeline.py` -> `radar.py`. See `docs/architecture.md` and `CONTEXT.md`.
The toolkit does **not** rebuild it. It only reads its output.

- Raw files are turned into **Claims** (with source file and row) in `data/claims.sqlite`, in `claim_<object>` tables. `radar.py` resolves them into one row per key under the plain names below.
- Newest Claim wins; disagreements stay visible in the `conflicts` table.
- Rows it will not trust go to `needs_a_look`. The toolkit never uses those.
- `radar.py` adds `run_out`: one row per Part with the Run-out Day, next arrival and a note.
- Tools do not parse files. They read these tables.
- Vocabulary follows `CONTEXT.md`: Part, Supplier, Agreed Terms, Order Line, Goods Receipt, Shipment, Stock, Run-out Day, Line Stopper, Chase Priority, Claim, Conflict.

Tables the tools can read:

| Table | Key fields (from `OBJECTS` in `pipeline.py`) |
|---|---|
| `part` | part_id, name, unit |
| `supplier` | supplier_id, name, country, **email**, language |
| `agreed_terms` | part_id, supplier_id, unit_price, currency, lead_time_days, min_order_qty, note |
| `order_line` | order_number, line_number, supplier_id, part_id, quantity, unit_price, order_date, requested_date, **promised_date** (supplier's confirmation), delivered_date, status |
| `goods_receipt` | order_number, part_id, quantity, receipt_date |
| `shipment` | reference, order_numbers, part_ids, quantity, eta, status |
| `stock` | part_id, quantity, as_of |
| `production_plan`, `bom` | what each product needs |
| `run_out` (radar) | part_id, stock, daily_use, run_out_day, next_arrival, note |
| `conflicts`, `needs_a_look` | disagreements, and rows waiting for a person |

Not covered by the tables yet: Order Confirmation documents and Supplier Notices as their own objects (today only `promised_date` on the Order Line). `[open]`

## 3. State tools (read access) `[agreed]`

Read-only tools over the tables above. Same underlying data, **different views per escalation type**,
so each agent only sees what its case needs.

| Escalation / trigger | State tools exposed |
|---|---|
| Late or missing confirmation | `get_order_line`, `get_agreed_terms`, `get_supplier`, `get_case_history` |
| Shipment delay | `get_order_line`, `get_shipments`, `get_run_out`, `get_supplier` |
| Price change | `get_agreed_terms`, `get_order_line`, `get_price_history` |
| Quantity change | `get_order_line`, `get_receipts`, `get_run_out` |
| Supplier cannot deliver | `get_bom_and_plan`, `get_run_out`, `get_agreed_terms`, `list_known_suppliers` |
| Data mismatch | `get_order_line`, `get_receipts`, `get_stock`, `get_conflicts` |

Chase order comes from the factory's Chase Priority (earliest Run-out Day first). Line Stoppers (a late Order Line arriving after its Part's Run-out Day) are the first triggers.

`[open]` Exact tool names and return shapes. `get_price_history` needs a source (older order lines for the same Part and Supplier).

## 4. Judgment tools `[agreed for now]`

| Tool | Purpose |
|---|---|
| `check_deadline_risk` | Is the need date still reachable? |
| `check_quantity` | Ordered vs confirmed vs received vs contract |
| `check_price` | Order/confirmation price vs contract, with tolerance |
| `compute_shortage_runway` | Days of stock left per part |
| `evaluate_offer` | Score an offer (time, quantity, price) against the original order conditions. Used for current-supplier changes and alternative-supplier offers |

Tolerances and thresholds come from customer config, not code.

## 5. Action tools

| Tool | Notes |
|---|---|
| `send_email` / `reply_email` | Registered sender only. Template per case type |
| `draft_email` | Writes, does not send. Used where approval is needed |
| `send_rfq` | Request for quote with the original conditions |
| `escalate_to_human` | Summary plus options for Head of Procurement / Senior Buyer |
| `update_case` | Write outcome back to case memory |

### Supplier restriction `[agreed]`
Agents may only contact suppliers **we hold in memory**: the rows of the `supplier` table (which also gives the email address and language to write in).
- `send_email`, `send_rfq` validate the recipient against the known-supplier list.
- `find_alternative_suppliers` searches only the known list, e.g. suppliers that deliver other parts and might also cover this one. Matching by part category / capability.
- Chosen candidates are attached to the **case** (case memory). The supplier store stays read-only for agents.
- RFQs to candidates are allowed. Placing the order or switching supplier is a `commit` and goes through `escalate_to_human`.
- Suppliers outside the data: out of scope for v1.

## 6. Memory `[agreed for now, refine later]`

| Tool | Purpose |
|---|---|
| `case_store` | One record per case: state, email thread, open questions, next check time |
| `schedule_followup` | "Ask again in N hours if no reply" |
| `audit_log` | Every tool call with inputs, outputs, decision |

## 7. Tool anatomy `[draft]`

Every tool has three parts:

| Part | What it is |
|---|---|
| **Definition** | Name, layer, `side_effect`, typed inputs and outputs (schema). Inputs are IDs, outputs are typed objects. |
| **Description** | Plain-language text the LLM reads: what it does, when to use it, what it returns. Written like a prompt. |
| **Implementation** | The function. Loads records from the data factory, does the work, returns the typed result. |

```python
@tool(layer="judgment", side_effect="read")
def check_price(order_number: str, line_number: str) -> PriceCheck:
    """Compare the Order Line's unit price to the Agreed Terms price.
    Use when an order or confirmation may differ from the Agreed Terms.
    Returns contract price, ordered price, delta % and whether it is within tolerance."""
    line = db.order_line(order_number, line_number)
    terms = db.agreed_terms(line.supplier_id, line.part_id)
    ...
```

## 8. Registry

A dict `name -> Tool(definition, description, implementation)`, filled when tools are imported (the `@tool` decorator).
It holds tools only. It knows nothing about bundles.

## 9. ToolManager = bundler `[draft]`

The ToolManager takes the tools in the registry and **reorders, combines and arranges them into bundles**.
It is deterministic code, not an agent. The agent factory asks for a bundle by trigger, and the agent only sees that bundle.

### Bundle anatomy

| Part | What it is |
|---|---|
| **Name** | e.g. `price_guard` |
| **Description** | High-level summary for fast access: what situation the bundle is for, what the agent can do with it, what it cannot do. Read by the agent factory (and by the agent) without opening every tool. |
| **Tools** | List of tool names per layer (state, judgment, action, memory) |
| **Policy** | Gates that apply (allowed side effects, approval limits) |

Example (config, not code):

```yaml
price_guard:
  description: >
    A supplier's order or confirmation price differs from the contract.
    Verify the difference, decide accept / counter / escalate.
    Can read orders and contracts, email the known supplier, escalate to a human.
    Cannot place orders or switch supplier.
  state: [get_agreed_terms, get_order, get_confirmation, get_price_history]
  judgment: [check_price, evaluate_offer]
  action: [draft_email, send_email, escalate_to_human]
  memory: [case_store, schedule_followup, audit_log]
  policy: {max_price_delta_pct: 5, commit: escalate}
```

Bundles (initial, `[draft]`):

| Bundle | Trigger | state | judgment | action |
|---|---|---|---|---|
| `confirmation_chase` | confirmation missing / late | order, agreed terms, supplier profile | deadline risk | send_email, schedule_followup |
| `delivery_watch` | shipment slip | order, shipments, stock runway | deadline risk, shortage runway | send_email, escalate |
| `price_guard` | price differs from contract | agreed terms, order, confirmation | price check, evaluate offer | draft_email, send_email (counter), escalate |
| `quantity_guard` | quantity differs | order, confirmation, receipts | quantity check, evaluate offer | send_email, escalate |
| `supplier_fallback` | supplier cannot deliver | part requirements, agreed terms, known suppliers | evaluate offer, shortage runway | send_rfq, escalate |
| `data_check` | systems disagree | order, receipts, stock, reconcile | quantity check | update_case, escalate |

Bundle rules:
- A bundle is a config entry, not code. New bundles do not need new classes.
- Bundles can be **combined** (e.g. `price_guard` + `supplier_fallback`), de-duplicated and re-ordered by the manager. A combined bundle gets a combined description.
- A bundle can be **swapped mid-case** when the reply classifier finds a different situation. Case memory stays.
- The ToolManager applies the policy gates: `side_effect` flags, the known-supplier check, the registered-sender check (outgoing mail must come from an address registered in the portal, otherwise nobody replies; the list comes from config), approval limits, idempotency, logging.

## 10. MCP server `[draft]`

The registry and ToolManager are exposed to the agent as an MCP server.

```
Agent (from factory)  <--MCP-->  Toolkit MCP server
                                   |- ToolManager (bundle + policy gates)
                                   |- Registry (tools)
                                   `- Data factory, case store, email
```

- The bundle is chosen **per connection** (`bundle`, `case_id`). `list_tools` returns only that bundle, and `call_tool` rejects anything outside it.
- Policy gates live in the server, so the agent cannot bypass them.
- Swapping bundles mid-case: reconnect with the new bundle (start here), or use `tools/list_changed` later.
- Tools stay plain functions. MCP is a thin layer, so the same ToolManager can be called in-process if needed.
- `[open]` How the agent factory passes `bundle` and `case_id` on connect.

## 11. Reply branches (after a supplier answers)

1. Confirms as per contract: close case, log.
2. Cannot deliver: contact other known suppliers with original conditions, `evaluate_offer`, escalate if needed.
3. Changed conditions (price, quantity, date): `check_*`, `evaluate_offer`, accept / counter / escalate.
4. No reply: `schedule_followup`, then escalate.

## 12. Open questions

- Approval limits and tolerances: ask Dr. Vogt (who signs what) and Felix Brunner (how it runs today).
- Which bundles exist in v1? Start with Line Stoppers. (see section 9)
- Which bundle combinations are common enough to predefine?
- Mapping from the data factory records to state tool return types.
- Build order: thin vertical slice first (`get_order`, `get_agreed_terms`, `check_price`, `check_deadline_risk`, `send_email`, `read reply`, `case_store`).

# SuperPower_CSEE_2026

A supplier-chasing agent for manufacturers. Built for the Lio challenge "Keep the Line Running" at the CSEE x OpenAI Hackathon 2026. Acme Corporation is our pilot customer, not our product.

> Status: in progress. Built so far: portal sync, Recipes, Claims and the Shortage Radar (see [docs/architecture.md](docs/architecture.md)). The rest is spec. Sections marked **Owner** are the contract each person builds against.

## The problem

Every manufacturer that assembles its products from bought parts has the same risk: one missing part stops the line. Take Acme, our pilot: it assembles electric coolant pumps in one plant and buys every part from a handful of suppliers on three continents. A pump ships complete, so a missing label stops the line as surely as a missing motor board.

Chasing suppliers is how a buyer keeps that from happening, and today it is manual:

- A buyer has to notice that an order has no confirmation, that the promised date is later than the requested one, or that a due order has no shipment booked.
- They write to the supplier, in a language that is often not the supplier's own, and wait.
- The answer comes back as free text or a PDF in Korean, Chinese, Polish or English. Somebody has to read it and update the system by hand.
- Nobody tracks how many times a supplier has been asked, so a slip turns into a shortage before anyone escalates.

Our pilot data from Acme shows this at scale. Dozens of open order lines are promised later than requested, several have no confirmation on file, and the confirmations that do exist sometimes disagree with the ERP on date, price or drawing revision.

## What the agent does

For every open order line the agent decides whether it needs chasing, chases, reads the reply and closes the loop.

1. **Detect.** After each data sync, find order lines that need attention: no confirmation, promised date after requested date, due soon with no shipment, past due, or a confirmation that disagrees with the order.
2. **Prioritise.** Rank by what the customer cares about, in this order:
   1. **Time.** Will the part arrive before the line runs out? Days of cover against the plan.
   2. **Quantity.** Is the right amount coming? Partial and short deliveries.
   3. **Price.** Is the confirmed price the contracted one?
3. **Chase.** Write to the supplier contact by email, in their preferred language, with the order facts attached. Ask one clear question with a deadline.
4. **Read the reply.** Parse the supplier's answer into structured facts (new date, quantity, price, reason) and attach the evidence.
5. **Review.** A reviewer step checks every outbound email and every parsed reply against hard rules before anything is sent or recorded.
6. **Decide.**
   - **Resolved.** The answer meets the need. Close the case and record the new facts.
   - **Chase again.** No answer, or a vague one. Follow up on a fixed cadence, up to the attempt limit.
   - **Escalate.** The attempt limit is reached, or the answer means a shortage. Hand the case to the right person at the customer, as the customer's approval policy defines it, with a short brief.

The agent acts on its own for routine chasing. It never agrees to a price, cancels an order or commits the customer to money. Those go to a human.

### Case lifecycle

```
           detect
             │
             ▼
   ┌──────► OPEN ──draft──► REVIEW ──approved──► CONTACTED ──reply──► PARSED ──review──┐
   │                          │ rejected → redraft      │ no reply by deadline         │
   │                          ▼                         ▼                              ▼
   │                        OPEN                     FOLLOW_UP (attempt n+1)     RESOLVED / ESCALATED
   └──────────────────────────────────────────────── attempt < max ◄──┘
                                                     attempt = max ──► ESCALATED
```

Defaults: up to **5** attempts, follow-up after **2 business days** without an answer, sooner when days of cover are short. All values live in config.

## Architecture

```
  Lio portal API ─┐                                              ┌─► Email (send / receive)
  Supplier emails ├─► DATA FACTORY ──► Store ──► AGENT FACTORY ──┼─► Case updates
  PDFs, scans    ─┘    loaders +        cases,     spec → agent   └─► Escalation briefs
                       generic records  messages   ReAct loop
                                          ▲        + reviewer
                                          │             │
                                          └──── TOOLS ◄─┘
                                                     │
                                          UI (FastAPI + web, 3D plant view)
```

Each box is one owner and one folder. They talk through the data shapes below, not through each other's internals.

### Data shapes

These are the shared contract. Change them only by agreement.

```python
Supplier     { supplier_id, name, country, language, contact_name, contact_email, lead_time_days }
OrderLine    { po_number, po_line, supplier_id, material_id, quantity, unit_price, currency,
               order_date, requested_date, promised_date, status, buyer }
Confirmation { po_number, po_line, confirmed_date, confirmed_qty, confirmed_price,
               source_doc, language }
Shipment     { shipment_id, po_numbers[], material_ids[], mode, etd, eta, status, updated_at }
StockCover   { material_id, usable_qty, daily_need, days_of_cover }

ChaseCase    { case_id, po_number, po_line, supplier_id, material_id,
               reason: missing_confirmation | date_slip | no_shipment | past_due | doc_mismatch,
               priority: float,              # lower days of cover → higher priority
               state: open | review | contacted | follow_up | parsed | resolved | escalated,
               attempts: int, next_action_at, owner_email, evidence: [Evidence] }
Message      { message_id, case_id, direction: out | in, to, subject, body, language,
               sent_at, parsed: { date?, qty?, price?, reason? } }
Evidence     { source_doc, field, value, observed_at }
```

Every fact the agent states must point to an `Evidence` record. That is what the reviewer checks and what the UI shows on click.

## Components and owners

### 1. Data Factory. **Owner: Davin**

Turns every source into the generic records above, so agents never see raw CSVs, PDFs or emails.

As built so far (sync, Recipes, Claims, Shortage Radar): see [docs/architecture.md](docs/architecture.md).

- **Sources.** The portal API (`/api/v1/files`, `/api/v1/archive.zip`), CSV exports (two order formats), XLSX trackers, PDFs and scans, inbound email.
- **Loader contract.** Each loader has two steps: `fetch()` gets raw bytes, `parse()` returns records. Loaders are registered in one explicit list and run in order; a later loader may read an earlier one's output.
- **Extraction.** Text-based files are parsed in code. PDFs, scans and foreign-language documents go through an OpenAI vision/structured-output call that returns the target record type, with the source path kept as evidence.
- **Sync.** `sync.py` pulls the portal on a schedule and is idempotent: re-running on the same data changes nothing. New or changed files produce new records; nothing is hand-patched.
- **Rule.** Build for data we have not seen. No per-file or per-supplier special cases.

### 2. Agent Factory. **Owner: Jackson**

Creates agents from a declarative spec and runs them. One shared loop, many agents.

- **Agent spec.** An agent is config, not a subclass:
  - `name`, `model`, `instructions` (prompt template)
  - `context`: which records and case fields are rendered into the prompt
  - `tools`: the explicit list this agent may call
  - `max_turns`, `output_type` (a typed result, e.g. a drafted email or a parsed reply)
  - optional `before` / `after` hooks for custom logic
- **Loop.** ReAct: think → call tool → observe, until the model returns its typed output or hits `max_turns`. Built on the OpenAI SDK.
- **Reviewer.** A separate review agent approves or rejects with a reason. Deterministic checks run first and can reject without a model call:
  - every date, quantity and price in an email matches an `Evidence` record
  - the recipient is the supplier's registered contact
  - the language matches the supplier's preferred language (English copy included)
  - no commitment on price, cancellation or money
  - attempt count and cadence are within limits

  A rejection goes back to the drafting agent once; a second rejection escalates the case.
- **Agents for this product.**
  - `chaser`: drafts the first email or a follow-up for one case.
  - `reply_reader`: turns an inbound email or attachment into `Message.parsed`.
  - `escalator`: writes a short brief for the person at the customer who owns the case when it escalates.
  - `reviewer`: gates the three above.
- **Guards.** Hard step cap per run, per-tool call counts, and a hook before each tool call that can block it and return the reason to the model.
- **Tracing.** Every run logs its steps, tool calls, review decisions and cost, keyed by `case_id`.

### 3. Tools. **Owner: Chia**

Each tool has a **definition** the model sees and an **implementation** the runtime calls. They are kept apart so a tool can be mocked in tests and swapped (API, MCP server or local function) without touching the agent.

- **Definition.** Name, one-line purpose, typed parameters with descriptions, return shape. The schema is generated from type hints and the docstring.
- **Implementation.** A plain function. It never raises to the model: it returns `{"ok": true, "data": ...}` or `{"ok": false, "error": "..."}`.
- **Registry.** One explicit list. Each agent spec picks from it.
- **First tools.**

  | Tool | Purpose |
  |---|---|
  | `get_case(case_id)` | Case with its order line, supplier, evidence and message history |
  | `get_order_line(po_number, po_line)` | Order facts and their sources |
  | `get_stock_cover(material_id)` | Usable stock and days of cover |
  | `get_supplier(supplier_id)` | Contact, language, lead time, contract terms |
  | `find_documents(po_number)` | Confirmations, delivery notes and notices for an order |
  | `send_email(case_id, to, subject, body)` | Sends from a registered sender; only callable after review approval |
  | `read_inbox(since)` | New inbound messages, matched to cases by order number or thread |
  | `update_case(case_id, state, fields)` | Records the outcome; validated against the state machine |
  | `escalate(case_id, brief)` | Routes to the owner the approval policy names |

### 4. UI and 3D. **Owner: Wen**

The buyer's view of what the agent is doing, built on the FastAPI backend.

- **Case board.** Open cases by priority: reason, supplier, days of cover, attempt count, next action time.
- **Case detail.** The email thread, the parsed facts, and the evidence behind each fact, one click from the source document.
- **Controls.** Run now, approve or edit a draft, take over a case, close it.
- **3D plant view.** A view of the plant and inbound flows: parts as stock levels, shipments moving along their routes, cases glowing where a line is at risk.
- **Rule.** Every number on screen comes from the store. No mock data.

## Repository layout (planned)

The code built so far (`sync.py`, `pipeline.py`, `radar.py`) still sits in the root.

```
data_factory/   loaders, extraction, sync.py           (Davin)
agent_factory/  agent specs, runner, reviewer          (Jackson)
tools/          definitions + implementations          (Chia)
app/            FastAPI routes                         (Wen, Jackson)
web/            frontend and 3D view                   (Wen)
data/           Acme data, git-ignored
docs/CONTRACT.md  the names the packages share
```

The agent package is `agent_factory/`, not `agents/`, because `agents` is the import name of the OpenAI Agents SDK.

## Setup

```bash
cp .env.example .env    # fill in LIO_TOKEN and OPENAI_API_KEY
uv venv && uv pip install -r requirements.txt
```

The Acme data lives in `data/` and is git-ignored. Lio's rules: use it only for this hackathon and never share it outside the team.

## Tech stack

- [OpenAI SDK](https://github.com/openai/openai-python): LLM calls and document extraction
- [OpenAI Agents SDK](https://github.com/openai/openai-agents-python): agent loop, tools, typed outputs
- [FastAPI](https://fastapi.tiangolo.com/): backend

## Business model

Who pays: the head of procurement, out of the cost of line stops and expediting. A pilot charges per active supplier per month. The pitch number is shortages prevented and buyer hours saved per month. Every manufacturer that buys parts has the same chasing problem, so the product sells beyond Acme without changes: it reads whatever orders, documents and emails the next customer has.

## Open questions

- **Inbound email.** The portal registers our sender addresses. Which mailbox do the replies land in, and how does `read_inbox` reach it?
- **Agents SDK or plain SDK.** The OpenAI Agents SDK (`openai-agents`) already provides agents, typed outputs, tool schemas from type hints, turn limits and guardrails. Use it under the Agent Factory, or keep a thin loop on the plain SDK? Jackson decides.
- **Human in the loop for the demo.** Should first emails auto-send after review, or wait for a click?
- **Interviews.** Ask Felix Brunner and Raj Patel how they chase today, what cadence they use, and what they would never let an agent send.

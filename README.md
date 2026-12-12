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

A case lives in `cases.sqlite` (`toolkit/casestore.py`, design in [docs/toolkit/04-case-memory.md](docs/toolkit/04-case-memory.md)):

```
detect ──► opened ──send──► awaiting_reply ──reply──► reply_received ──► closed (outcome)
              │                  │ no reply: scheduled follow-up            │
              │                  ▼                                          ▼
              └──────────► awaiting_human ◄──── money, unclear reply, review rejected
                                 │
                                 └──► sourcing (alternative supplier) ──► closed
```

Follow-up cadence, attempt limits and working hours come from the Customer's config (`toolkit/config/<customer>.yaml`).

## Architecture

One implementation per layer. Each layer reads the one below it and nothing else.

```
  Lio portal ──► sync.py ──► pipeline.py + documents.py ──► radar.py ──► claims.sqlite
                 mirror      Recipes → Claims; PDFs → Claims   resolve      order_state, shipment_state,
                                                                            order_confirmation, run_out, conflicts
                                                                    │
                                                                    ▼
                         toolkit/  state · judgment · action · case tools, ToolManager bundles + gates
                                                                    │
                                                                    ▼
                         agent_factory/  detect → one case per Order Line → bundle agent (Agents SDK) → review → send
                                                                    │
                                                                    ▼
                         app/ + web/  case board, case detail, Data health, 3D plant view
```

- **Words.** [CONTEXT.md](CONTEXT.md) defines Part, Order Line, Run-out Day, Line Stopper, Claim and the rest. Code and UI use them.
- **Evidence.** Every value an agent states comes from a Claim with its source file and row. The review step checks emails against it, and the UI links each fact to its file.

## Components and owners

### 1. Data. **Owner: Davin**

`sync.py`, `pipeline.py`, `documents.py`, `radar.py`. See [docs/architecture.md](docs/architecture.md).

- Tables are read through AI-written Recipes found by content (ADR 0001). PDFs are sorted and read once per fingerprint.
- Raw Claims live in `claim_<object>` tables. `radar.py` resolves them, newest Claim wins (ADR 0002), into the tables the toolkit reads.
- Rows we refuse to trust go to the Needs-a-Look List. Nothing is guessed.

### 2. Tools. **Owner: Chia**

`toolkit/`. See [docs/toolkit/README.md](docs/toolkit/README.md) and [docs/toolkit/](docs/toolkit/).

- Tools in four layers: state (reads), judgment (checks), action (email, RFQ, escalate), cases (memory).
- The ToolManager gives each agent one bundle per trigger (`toolkit/bundles.yaml`) and gates every call. Anything financial needs a human.
- Mail goes through a transport: dry run by default, SMTP/IMAP when `SMTP_HOST` is set. Also served over MCP.

### 3. Agent framework. **Owner: Jackson**

`agent_factory/`, on the OpenAI Agents SDK.

- **Agent = spec.** `AgentSpec(name, instructions, output_type, bundle, max_turns, model)`, one per bundle in `specs.py`. The factory builds an SDK Agent whose tools are exactly its bundle, routed through `ToolManager.call`.
- **Detect.** Finds triggers with the judgment tools and opens one case per Order Line, idempotently. Chase Priority puts Line Stoppers first, then the earliest Run-out Day.
- **Review.** Deterministic checks on every outgoing mail before it leaves: facts match the data, the recipient is the Supplier's known address, an English copy is included, no commitments. A rejection sends nothing and hands the case to a person.
- **Runner.** `python -m agent_factory.runner [--limit N] [--case ID]` reads inbound mail, detects, runs due cases and follow-ups.

### 4. UI and 3D. **Owner: Wen**

`app/` (FastAPI) and `web/` (no build step, three.js globe from `globes/`).

- **Cases.** Board in Chase Priority order with the Run-out Day and Line Stoppers; case detail with the thread, questions, held drafts, evidence links and the audit trail. Human actions go through the case store as `human`.
- **Data.** Conflicts and the Needs-a-Look List: the Customer's data health check.
- **Plant.** The globe with Suppliers, lanes and Parts by Run-out Day.
- **Rule.** Every number on screen comes from `claims.sqlite` or `cases.sqlite`. No mock data.

## Repository layout

```
data_factory/    sync, pipeline, documents, radar, backend: portal -> Claims -> resolved tables   (Davin)
toolkit/         tools, bundles, case store, MCP   (Chia)
agent_factory/   agent specs, detect, review, runner (Jackson)
app/, web/, globes/   API, UI, 3D           (Wen)
tests/           one folder per package (data_factory, toolkit, agent_factory, app); made-up Customers only
docs/            architecture, ADRs, toolkit design docs
data/            Customer data, git-ignored
```

The agent package is `agent_factory/`, not `agents/`, because `agents` is the import name of the OpenAI Agents SDK.

## Setup

```bash
cp .env.example .env    # fill in LIO_TOKEN and OPENAI_API_KEY
uv venv && uv pip install -r requirements.txt
python -m data_factory.sync && python -m data_factory.pipeline && python -m data_factory.radar   # build data/claims.sqlite
python -m agent_factory.runner --limit 5                  # one chase cycle
uvicorn app.main:app                                      # UI on http://localhost:8000
python e2e.py --offline                                   # whole chain on a made-up Customer, prints a transcript
python e2e.py --live                                      # same on real data with the OpenAI API (dry-run mail; --send for SMTP)
```

The Acme data lives in `data/` and is git-ignored. Lio's rules: use it only for this hackathon and never share it outside the team.

## Tech stack

- [OpenAI SDK](https://github.com/openai/openai-python): LLM calls and document extraction
- [OpenAI Agents SDK](https://github.com/openai/openai-agents-python): agent loop, tools, typed outputs
- [FastAPI](https://fastapi.tiangolo.com/): backend

Globe icons: plane and truck from [Font Awesome Free](https://fontawesome.com) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)); cargo ship by Delapouite from [game-icons.net](https://game-icons.net) ([CC BY 3.0](https://creativecommons.org/licenses/by/3.0/)).

## Business model

Who pays: the head of procurement, out of the cost of line stops and expediting. A pilot charges per active supplier per month. The pitch number is shortages prevented and buyer hours saved per month. Every manufacturer that buys parts has the same chasing problem, so the product sells beyond Acme without changes: it reads whatever orders, documents and emails the next customer has.

## Open questions

- **Inbound email.** The portal registers our sender addresses. Which mailbox do the replies land in, and how does `read_inbox` reach it?
- **Agents SDK or plain SDK.** The OpenAI Agents SDK (`openai-agents`) already provides agents, typed outputs, tool schemas from type hints, turn limits and guardrails. Use it under the Agent Factory, or keep a thin loop on the plain SDK? Jackson decides.
- **Human in the loop for the demo.** Should first emails auto-send after review, or wait for a click?
- **Interviews.** Ask Felix Brunner and Raj Patel how they chase today, what cadence they use, and what they would never let an agent send.

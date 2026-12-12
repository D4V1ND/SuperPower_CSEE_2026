# The AI accepts what the data proves; a person answers only the rest

Three judgements change the numbers the Shortage Radar and the Supplier Chaser work with: how a Layout is read (Recipe), whether a Part is a Built-in Part, and which Part a Supplier Part Number means. For all three, the AI proposes an answer and then tests it against evidence, not against its own second opinion (same blind spots): plain checks, other columns, other Source Files, contracts and Order Confirmations. When the evidence proves the answer it is accepted without a person; when nothing can prove it, the AI asks one specific question on the Needs-a-Look List and the affected rows are not used until a person answers. Accepted answers stay visible with their evidence so a person can overrule them, and plain code reuses every settled answer on later runs.

Examples from Acme: "GL = delivered" is proven (all 315 GL rows have a delivery date, all 8 LO rows have none); "LO = cancellation line" is proven (each LO row negates another line of the same order, and the newer export labels the same pattern `cancelled`); ProRotor's PR-IM-0312 = CMP-ECP-003 is proven by the cross-reference table in its contract; the magnet is a Built-in Part (two years of production with magnet Stock 0 and no magnet Goods Receipts, plus ProRotor's note "fitted into CMP-ECP-004"). A Supplier Part Number matched only by description, or a never-ordered Part with no such evidence, goes to a person.

## Considered Options

- **A person confirms every answer once** (our first decision, 11 Dec): safest, but asks people to rubber-stamp what the data already proves, and onboarding a Customer becomes a long review.
- **The AI decides alone**: no human step, but a wrong unprovable call (reading cancelled lines as open) makes the Chaser accuse a Supplier over orders the Customer cancelled, the worst error this product can make.

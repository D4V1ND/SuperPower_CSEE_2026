# The AI accepts what the data proves; a person answers only the rest

Three judgements change the numbers the Shortage Radar and the Supplier Chaser work with: how a Layout is read (Recipe), whether a Part is a Built-in Part, and which Part a Supplier Part Number means. For all three, the AI proposes an answer and then tests it against evidence, not against its own second opinion (same blind spots): plain checks, other columns, other Source Files, contracts and Order Confirmations. When the evidence proves the answer it is accepted without a person; when nothing can prove it, the AI asks one specific question on the Needs-a-Look List and the affected rows are not used until a person answers. Accepted answers stay visible with their evidence so a person can overrule them, and plain code reuses every settled answer on later runs.

Examples (made up): "ERL = delivered" is proven (all 120 ERL rows have a delivery date, all 6 STO rows have none); "STO = cancellation line" is proven (each STO row negates another line of the same order, and a newer export labels the same pattern `cancelled`); a supplier's `R-7781` = the Customer's `P-1001` is proven by a cross-reference table in its contract; a magnet is a Built-in Part (two years of production with magnet Stock 0 and no magnet Goods Receipts, plus the supplier's note that it comes fitted into the rotor). A Supplier Part Number matched only by description, or a never-ordered Part with no such evidence, goes to a person.

## Considered Options

- **A person confirms every answer once** (our first decision, 11 Dec): safest, but asks people to rubber-stamp what the data already proves, and onboarding a Customer becomes a long review.
- **The AI decides alone**: no human step, but a wrong unprovable call (reading cancelled lines as open) makes the Chaser accuse a Supplier over orders the Customer cancelled, the worst error this product can make.

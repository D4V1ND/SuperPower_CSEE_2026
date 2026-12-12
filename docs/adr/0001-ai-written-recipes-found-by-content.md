# Tables are read through AI-written Recipes, found by content

Every Customer stores the same business objects in different files and Layouts (one Customer can have two order exports: one with English column names and ISO dates, another with German column names, decimal commas, US dates and supplier `19` where other tables write `S-0019`). We decided that an AI writes one Recipe per Layout from its column names and first 25 rows, never from file or folder names; it is accepted when the data proves it, a person answers only what the data cannot prove (ADR 0003); plain code then applies it on every sync. A new Customer means new Recipes, not new code, and the same input always gives the same numbers, which matters when a chase email accuses a Supplier of overcharging.

## Considered Options

- **Hand-written converter per Customer** (`row["Bestell-Nr."]`): fastest for the first Customer, but hard-coded, and every new Customer needs a developer.
- **AI converts every row on every sync**: least code, but slow, paid per sync, and a price may be read differently from one run to the next.

## Consequences

- A Recipe is tied to a fingerprint of its Layout's column names. Lio guarantees a file keeps its Layout when replaced (confirmed on the first live sync: every changed file kept its Layout); a new Layout arrives as a new file and gets a new Recipe.
- PDFs and Word files have no Layout. The AI reads every one of them once, sorts it (Order Confirmation, contract, Supplier Notice, other) and extracts fields with a page reference; results are saved by the file's fingerprint, so an update only reads new or changed documents. We do not pick documents by file name either.

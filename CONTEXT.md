# Keep the Line Running

A procurement product for manufacturers: it watches open purchase orders against stock and contracts, and chases suppliers before a missing part stops a production line.

## Language

### Who

**Customer**:
A manufacturer that uses our product and gives it access to its procurement data. Acme Corporation is the first Customer, not the only one.
_Avoid_: client, tenant, Acme (when the general case is meant)

### Features

**Shortage Radar**:
The feature that works out, for each Part, the Run-out Day.
_Avoid_: stock monitor, inventory alert

**Supplier Chaser**:
The feature that finds late, unconfirmed or off-contract Order Lines and chases their Suppliers, most urgent first.
_Avoid_: contract guard (for this feature), dunning

**Data Sources**:
The page where the Customer sees how we read each of its Layouts (their column, our field, a raw example and how we read it), what the AI proved on its own, and the questions it asks. It is also the Customer's data health check.
_Avoid_: recipe review, onboarding screen, health check page

### Urgency

**Run-out Day**:
The first day on which a Part's Stock, plus what is due to arrive, no longer covers what production consumes, so the line that needs it stops.
_Avoid_: stock-out date, days of cover (that is a stock figure, not a date)

**Chase Priority**:
The order in which the Supplier Chaser chases: by the Run-out Day of the Part the Order Line supplies, earliest first.
_Avoid_: urgency score, severity

**Line Stopper**:
A late Order Line whose expected arrival falls after its Part's Run-out Day. Line Stoppers are chased first.
_Avoid_: critical order, red order

### Procurement data

**Part**:
Something the Customer buys and puts into its products, such as an impeller.
_Avoid_: component, material, item (Customers' own words for it)

**Built-in Part**:
A Part in the Bill of Materials that arrives already fitted inside another Part, so the Customer never orders, receives or stocks it on its own (for example, magnets that come already fitted inside a supplier's rotor assembly). The Shortage Radar follows the Part it is built into. Accepted when the data proves it; otherwise a person decides.
_Avoid_: phantom part, sub-component

**Supplier**:
A company that sells Parts to the Customer.
_Avoid_: vendor, creditor

**Supplier Part Number**:
The number a Supplier uses for a Part in its own documents, such as a supplier's `R-7781` for the Customer's part `P-1001`. It is matched to the Part once: by proof such as a cross-reference table in a document, otherwise by a person.
_Avoid_: alias, vendor material number

**Agreed Terms**:
What a Supplier and the Customer agreed for one Part: price, currency, lead time, minimum order, and the rules for changing them.
_Avoid_: contract price, conditions, price list (a price list is a Supplier Notice)

**Order Line**:
One Part on one purchase order, with quantity, price and dates. Chasing happens per Order Line.
_Avoid_: PO (when one line is meant), position, item

**Cancellation Line**:
An Order Line that cancels another line of the same order by repeating it with a negative quantity (one export may mark it with a code such as `STO`, a newer one `cancelled`). It is never chased and never counted as open.
_Avoid_: reversal, storno, negative line

**Order Confirmation**:
A Supplier's written promise for an Order Line: date, quantity, price.
_Avoid_: acknowledgement, OA, AB

**Goods Receipt**:
The Customer's record that a quantity of a Part arrived on a given day.
_Avoid_: delivery, GR, delivery note (the delivery note is the paper; the Goods Receipt is the booking)

**Shipment**:
Goods that have left the Supplier and not yet arrived, with an expected arrival date.
_Avoid_: delivery, consignment, inbound

**Stock**:
The quantity of a Part the Customer holds today.
_Avoid_: inventory, days of cover (derived, not stock)

**Production Plan**:
How many of each product the Customer plans to make per day.
_Avoid_: forecast, demand, schedule

**Bill of Materials**:
Which Parts, and how many of each, go into one product.
_Avoid_: recipe, parts list

**Supplier Notice**:
A document a Supplier sends outside any single order, such as a new price list or a shutdown announcement.
_Avoid_: letter, announcement, circular

### Getting the Customer's data in

**Source File**:
One file the Customer gives us, as it is, such as an ERP export, a spreadsheet or a scanned delivery note. One Source File can hold several business objects, and one business object can come from several Source Files.
_Avoid_: input, dataset, document (for tables)

**Layout**:
The shape of a table in a Source File: its columns and how its values are written (date format, decimal comma, ID style). Each CSV and each spreadsheet sheet has one Layout; a Layout stays the same when the Customer's data is updated.
_Avoid_: format, schema, template

**Recipe**:
The written-down translation of one Layout into business objects: which objects it holds, what each column means and how its values are written. An AI writes it from the Layout's content, never from file names, and accepts it when the data proves it; a person answers only what the data cannot prove.
_Avoid_: mapping, adapter, importer, parser

**Claim**:
What one Source File says about one fact, together with where it says it (file and row, or file and page). Every value in a business object comes from a Claim, which is also the evidence in a chase email.
_Avoid_: value, version, record

**Conflict**:
Two or more Claims about the same fact that disagree, such as one container that the ERP has at the port and the logistics tracker still has at sea. The newest Claim is used; the Conflict stays visible.
_Avoid_: mismatch, discrepancy, duplicate

**Needs-a-Look List**:
Everything waiting for a person: rows and files we refused to trust, each with the reason, and the questions the data cannot answer (about a Recipe, a Built-in Part or a Supplier Part Number). Nothing on it is used until a person decides; it is never guessed.
_Avoid_: quarantine, error log, rejects

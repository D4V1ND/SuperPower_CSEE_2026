# When sources disagree, the newest Claim wins

A Customer's sources disagree about the same fact (Acme, 11 Dec 2026: the ERP and the weekly plan say the rotor container NHSU4471921 is at the port with a truck slot on 12 Dec; the hand-kept logistics tracker still says "in transit"). We decided the newest Claim wins: its own timestamp if the row has one, otherwise the time its Source File last changed, which our sync history records for every Customer. On a tie we take the more cautious Claim (later date, smaller quantity). Every Conflict stays visible with all its Claims, and a Conflict on a Line Stopper is something to clarify.

## Considered Options

- **The ERP (system of record) always wins**, or another fixed ranking set per Customer at onboarding: predictable, but manual for every Customer and blind when the "best" source goes stale.
- **Always the most cautious Claim**: never too optimistic, but it raised a false Line Stopper for rotors already at the port, and false alarms teach users to ignore the Radar.

## Update, 12 Dec 2026: how "newest" is measured

First the time the Source File last changed, then the row's own timestamp. Our sync time is always later than any time written in a row, so comparing a row's own timestamp with another file's sync time made every undated file look newest. In the first real run, the hand-kept tracker's "in transit" and the weekly plan's older stock outranked the ERP. Now, when two files arrive in the same sync, the row that says when it was true (an ERP `updated_at`, a stock count's date) beats the row that says nothing. A file that changed in a later sync still wins.

# Scope Changes from the Design Report

Changes between the original design report and what this prototype builds.

| Cut from design report     | What the prototype does instead                          | Reason |
|----------------------------|----------------------------------------------------------|--------|
| Native offline app         | Mobile-first web page (typed or browser dictation)       |        |
| Audio timestamps           | Character spans in the note text for every field         |        |
| Invoice posting            | No path to post an invoice exists in the code            |        |
| Reconciliation queue       | Not built                                                |        |
| SSO                        | Not built                                                |        |

## Changes made during the build

| Date | Change | Reason |
|---|---|---|
| 2026-11-14 | Quotes now include sales tax per line (rate from the catalog row; 0 = untaxed). The subtotal includes tax. | A read-only review of the distributor's real CRM showed every quote carries line-level tax. Pre-tax quotes would not match what the business sends. |
| 2026-11-14 | Discount changed from a percentage to a dollar amount, applied once after tax, never larger than the subtotal. Any discount is still Red. | The same review showed discounts are entered as flat dollar amounts on the quote. |
| 2026-12-31 | New deals go to a named pipeline and stage ("Sales", "New Deal") instead of "Qualification". Zoho's names moved from the code to `src/fieldnote/zoho_names.json`. Updating a deal no longer sends its stage. | The distributor reorganized its CRM: deals now need a pipeline, and the old stage was retired. |
| 2026-12-31 | The salesperson picks the customer from the CRM, or says it is new, before a note can be written. An existing customer is linked and never changed. Two green rows in the policy table: `crm.search`, `crm.choose_account`. | Every note used to create its company again, even one already in the CRM. |
| 2026-12-31 | The salesperson also picks the contact, or says it is new. An existing contact is never overwritten: only an empty email or phone is filled in, and differences are shown. A new deal copies the contact's lead source. One green row in the policy table: `crm.choose_contact`; `crm.search` also covers contacts. | A note with a known email used to replace that person's name and phone and move them to the note's company. |
| 2026-12-31 | A note with a deal asks the salesperson for the parts of the customer's billing and shipping addresses that the CRM does not have. He types them (never the AI), or says he does not have them yet. An existing customer now gets its empty address parts filled in, and nothing else about it changes. One green row in the policy table: `crm.enter_address`. | The CRM cannot make an estimate without both addresses. |
| 2026-12-31 | What the app creates in the CRM (customer, contact, deal, task) belongs to the salesperson who wrote the note. The setup script asks which Zoho user each app user is. An existing record keeps its owner. | Everything belonged to the login the app was connected with, not to the person who made the visit. |
| 2026-11-14 | Pricing rules written down in `docs/PRICING_SPEC.md`. | The independent validation module must be written from a spec, without reading the pricing code. |

# Level 0 cost teardown: Sample Logistics (fictional)

Workflow type detected: logistics
Site classification: logistics (evidence: book now, courier, delivery, dispatch, logistic, opening hours, rider)

## Plain verdict
Estimated current cost (base) is ₦453.33 per order. Optimized target is ₦226.67 per order. Gross saving ₦226.67 per order; after a 50% haircut, conservative saving is ₦113.33 per order, about ₦589,333.33 per month at 5,200 orders. Across low/base/high estimate scenarios the conservative monthly saving ranges ₦10,400.00 to ₦6,435,000.00. Drivers were estimated independently (ranges and rationale below); this is an outside-in model, not company data.

## Estimated cost drivers (low / base / high)
Independent estimate: public website/research evidence first, workflow benchmark ranges where evidence is thin. Every driver is a low/base/high range with rationale; manual inputs only override.
- volume_per_day: 50 / 200 / 600. Basis: logistics workflow benchmark range. Daily repeatable units. Sized from public scale signals when found, otherwise the workflow benchmark range for a mid-size operator.
- manual_minutes_per_unit: 6 / 8 / 12. Basis: logistics workflow benchmark range. Staff minutes one unit takes end to end today across intake, checking, chasing and reconciliation.
- target_minutes_per_unit: 3 / 4 / 6. Basis: logistics workflow benchmark range. Pilot target after one intake queue and an exception desk remove repeat checking and chasing. A target, not a promise.
- wage_per_hour: 1500 / 2500 / 4000. Basis: logistics workflow benchmark range. Fully loaded staff cost per hour for the people doing this handling (pay, overhead, supervision).
- failure_rate: 0.04 / 0.08 / 0.15. Basis: logistics workflow benchmark range. Share of units needing exception or rework handling: delays, duplicates, no-shows, refunds, failed units.
- cost_per_failure: 800 / 1500 / 3000. Basis: logistics workflow benchmark range. Blended cost of one failure: rework time, refund/rescue cost and lost-customer risk.
A ₦350,000.00 pilot breaks even after about 3,088 orders (15.4 days at modelled volume) on conservative saving.

## Evidence signals from outside data
- WhatsApp is a visible intake or support channel
- Spreadsheet mentioned in notes: likely manual tracking
- Manual process mentioned in notes
- Phone handling mentioned
- No-rider exceptions observed
- Delays observed in outside data
- Public reviews available as evidence


## Evidence (sourced, not assumption)
- [supplied notes] Logistics delivery dispatch rider courier.
- [supplied notes] Delivery requests come by WhatsApp and phone.
- [supplied notes] Public reviews mention delay and no rider.
- [supplied notes] Status tracked in a spreadsheet.
- [supplied notes] Manual confirmation for every order.
- [supplied notes] Book now, opening hours.

## Competitors
- None evidenced in public/supplied text or grounded research, so none are named or compared. Guessing competitors would be invention.

## Workflow inference (inferred, confirm with team)
Stages below are inferred from the workflow type and the evidence above. They are not observed internal process.

## Current workflow map
1. Request received
2. Price and availability checked
3. Rider or driver assigned
4. Pickup confirmed
5. In transit updates
6. Delivery confirmed
7. Exception handled (no rider, delay, failed delivery)
8. Payment reconciled

## Likely cost leaks
- No-rider and late-assignment exceptions handled by phone/chat
- Status scattered across chat, calls and spreadsheets
- Customers chase updates, creating repeat support work
- Failed deliveries discovered late, after cost is sunk

## Cost model (base scenario), with rationale
- Current handling: 8 min / 60 x ₦2,500.00/hour = ₦333.33 per order.
- Current failure cost: 8% x ₦1,500.00 = ₦120.00 per order.
- Current total: ₦453.33 per order, ₦2,357,333.33 per month.
- Optimized handling: 4 min / 60 x ₦2,500.00/hour = ₦166.67 per order.
- Optimized failure cost: 8% x (1 - 50%) x ₦1,500.00 = ₦60.00 per order.
- Optimized total: ₦226.67 per order, ₦1,178,666.67 per month.
- Gross saving: ₦226.67 per order. Conservative saving after 50% haircut: ₦113.33 per order, ₦589,333.33 per month.

### Low / base / high stress scenarios (all drivers move together; conservative monthly saving, haircut applied)
- low: ₦10,400.00 per month at 1,300 orders.
- base: ₦589,333.33 per month at 5,200 orders.
- high: ₦6,435,000.00 per month at 15,600 orders.

## Assumptions
- volume_per_day: low 50, base 200, high 600. Basis: logistics workflow benchmark range. Daily repeatable units. Sized from public scale signals when found, otherwise the workflow benchmark range for a mid-size operator.
- manual_minutes_per_unit: low 6, base 8, high 12. Basis: logistics workflow benchmark range. Staff minutes one unit takes end to end today across intake, checking, chasing and reconciliation.
- target_minutes_per_unit: low 3, base 4, high 6. Basis: logistics workflow benchmark range. Pilot target after one intake queue and an exception desk remove repeat checking and chasing. A target, not a promise.
- wage_per_hour: low 1500, base 2500, high 4000. Basis: logistics workflow benchmark range. Fully loaded staff cost per hour for the people doing this handling (pay, overhead, supervision).
- failure_rate: low 4.0%, base 8.0%, high 15.0%. Basis: logistics workflow benchmark range. Share of units needing exception or rework handling: delays, duplicates, no-shows, refunds, failed units.
- cost_per_failure: low 800, base 1500, high 3000. Basis: logistics workflow benchmark range. Blended cost of one failure: rework time, refund/rescue cost and lost-customer risk.
- Operating days: 26 per month. Currency: NGN.
- Optimized workflow cuts failures by 50% (pilot target assumption).
- A 50% haircut is applied to gross saving in every scenario before any headline figure is quoted, because outside-in models overstate.
- No internal company data was used. Every estimate above must be qualified with the business before quoting it as real; any driver can be overridden with a known figure and the maths re-runs deterministically.

## Optimized workflow
- One intake queue with required fields and zone
- Assignment exception desk: auto-flag unassigned after a time limit
- Rescue callback list ranked by age and value
- Customer status updates from one source of truth
- Daily exception report: cause, cost, owner

## Qualification questions before quoting this as real
- Confirm the estimated volume: about 200 orders per day, split by channel?
- Confirm handling time: about 8 staff minutes per order today, end to end?
- Where does work wait longest, and who notices first?
- What does one failure actually cost: rework, refund, rescue, lost customer?
- Which system is the current source of truth, if any?
- Who owns exceptions today, and how are they reported?

## 14-day pilot plan
- Days 1-3: confirm volume, channel split, manual minutes, wage and failure cost with the team. Replace every estimate with a measured figure and re-run the model.
- Days 4-7: one intake queue for one segment or hub only. Required fields, duplicate check, status in one place.
- Days 8-11: exception desk. Auto-flag anything waiting past the agreed limit, ranked by age and value, human approves every customer message.
- Days 12-14: measure minutes per unit, failure rate and exception age against the baseline. Report low/base/high and haircut figures side by side.
- Kill rule: if confirmed volume or failure cost makes break-even longer than 90 days, stop and say so plainly.
- Scale rule: expand only if the pilot beats the conservative (low scenario, haircut) saving, not the gross saving.

## Guardrails
- Outside data only until the business grants access.
- No customer message is sent without human approval.
- Estimates are labelled with ranges and rationale; model figures are never presented as company data.


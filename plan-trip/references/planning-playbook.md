# Trip Planning Playbook

A repeatable methodology for producing calm, realistic, low-regret itineraries instead of overcrowded AI wishlists.

## 1. Single Source of Truth & Multi-Folder Workspace

For weekend trips (1–3 days), a single `itinerary.md` + `trip-handbook.html` is enough. For longer or multi-stop trips (5+ days, roadtrips, international travel), keep concerns cleanly separated via `build_trip_plan.py init`:

- `preferences.md` (reusable across trips): pacing, transport, lodging, food, budget trade-offs, and when each preference applies.
- `plan/`: **the only active itinerary** (`itinerary.md` + `trip-handbook.html`). Never leave conflicting draft versions mixed into the main plan.
- `research/`: focused trade-off comparisons (e.g. self-drive vs private transfer, rental car insurance deductible comparison, hotel neighborhood choice) citing source IDs and applicability conditions.
- `raw/`: numbered source index (`SRC-01`, `SRC-02`, …) with source type (`official` vs `community`), URL or local receipt reference, and checked date.
- `reference/`: archived drafts or rejected routes kept for price baselines without cluttering `plan/`.

## 2. Two-Track Verification (Community Pitfalls + Official Facts)

1. **Community / traveler reports (`community`)** are best for:
   - Real crowd patterns, parking bottlenecks, and "looks great in photos but takes 2h to queue" traps;
   - Seasonal clothing/gear realities (wind, rain, altitude cold, UV);
   - Practical tips (seat selection, rental pickup shuttle wait times, supermarket stops before remote towns).
2. **Official sources (`official`)** are required for:
   - Opening hours, seasonal closures, ferry/train timetables, national park permits;
   - Cancellation policies, luggage limits, insurance excess/deductible terms, visa/entry requirements.
3. **Strict honesty (`unverified`)**:
   - Whenever live lookup is unavailable or prices/schedules fluctuate seasonally, mark the item `unverified` and note exactly what the traveler should double-check before booking.
   - Never fabricate opening hours, ticket prices, or confirmation details.

## 3. Pacing, Routing & Fatigue Guardrails

- **No backtracking**: Prefer a clockwise/counter-clockwise loop or point-to-point route unless a fixed base city makes day trips clearly less tiring than repacking.
- **Arrival & handover buffer**: Keep Day 1 driving under **3.0 hours** after a flight, border crossing, or rental car pickup.
- **Daily driving ceiling**: Aim for **2.5–4.0 hours** of real driving on scenic roadtrip days (remember photo stops and mountain roads add 25–40% to map estimates). Flag **4.5h+** as requiring rest/fuel buffers and **5.5h+** as fatigue risk.
- **Core activity cap**: Limit each day to **2–3 major anchors** (plus optional stops) so meals, weather delays, and spontaneous detours stay enjoyable.
- **Weather / Crowds Plan B**: Every outdoor-dependent day (mountain viewpoints, boat tours, hikes, stargazing) should name a concrete indoor or low-weather fallback.
- **Departure buffer**: On early-flight departure days, sleep near the airport/station the night before and note fuel refill + car-return buffer (typically 60–90 min before check-in).

## 4. Locked vs Estimated Budget Ledger

Track every major cost with an explicit lifecycle status:

- `confirmed`: Ticketed / paid or firmly booked (`paid_amount` + any `due_later_amount` such as pay-at-pickup car rental).
- `reserved`: Held with free cancellation or pay-on-arrival (`due_later_amount`).
- `planned`: Chosen option not yet booked (`estimated_amount` + booking `deadline`).
- `optional`: Nice-to-have / Plan B activity (tracked separately so it doesn't distort core budget).

## 5. Incremental Updates & Merging Tips

When travelers come back with new friend recommendations, shopping lists, or review comments:

1. Preserve every existing `confirmed` / `reserved` record verbatim unless explicitly cancelled or replaced.
2. Place time-specific reminders onto the exact day (`notes` or activity `pitfall`).
3. Group gear, clothing, and souvenir tips into a dedicated `shopping_and_gear` section rather than scattering them across unrelated day paragraphs.
4. Keep actionable pre-departure tasks (visa, insurance, international driving permit, seat selection, offline maps, eSIM) in `checklists` so nothing gets buried in prose.

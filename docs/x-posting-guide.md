# Posting on X (@TheFormAnalystX)

Read this before helping write or review a post for the X account. It comes
from a review of all 547 posts on the account (Jan to Dec 2026), using X's own
view and like counts.

## What works best

Big race-day tip lists with prices, posted the night before or early on the day.

Top posts by interactions:

| Post | Views | Likes |
|---|---|---|
| "Early Saturday Tips" for Cox Plate day (23 Oct 2026). A price on every horse. Stokke $35 won. | 9,691 | 16 (plus 3 bookmarks) |
| "GOLDEN EAGLE DAY AT RANDWICK" (30 Oct 2026). 4 horses, race and price each. | 1,885 | 9 |
| "DERBY DAY AT FLEMINGTON" (30 Oct 2026). Same layout. | 1,600 | 3 |
| "Sending tomorrow's tips early as I'll be at the AFL Grand Final" (25 Sep 2026) | 750 | 3 |
| "The Roaring Sun 🦁🐯☀️🌞 🤑💰" winner reply (31 Oct 2026) | 742 | 5 |

Typical views by post type:

| Type | Posts | Typical views | Typical interactions |
|---|---|---|---|
| Handpicked tips and opinions | 69 | 213 | 1.6 |
| Chat posts | 25 | 215 | 0.9 |
| "BET ALERT" posts | 277 | 55 | 0.4 |
| Winner and loser replies | 162 | 50 | 0.3 |

## Rules for a new post

1. Lead with the big day: "DERBY DAY AT FLEMINGTON", "Cox Plate Today!".
2. One clean line per horse: `R3 – Ruination $3.10`.
3. A price on every selection. Add a roughie or two at big odds.
4. Post the night before or that morning, so people can save it before they bet.
5. When one wins, quote the tip with the horse's name and a few emojis.
   Under 10 words. A negative reply ("as sick as it gets") gets no likes.
6. Keep reasoning to one or two short lines. Long write-ups get views but no likes.
7. Don't use the old "BET ALERT" layout with a date code ("260131_EAGLE FARM")
   and "Predicted Price". It reads like a machine and gets the fewest views.
8. Keep the gambling line: "Gamble Responsibly | 1800 858 858".

Template:

```
CAULFIELD GUINEAS DAY 🏆

R4 – Horse Name $3.20
R6 – Horse Name $5.50
R8 – Horse Name $2.80 & Roughie $21.00
R9 – Horse Name $4.40

Good luck all 🍀
```

## Track record to quote honestly

Flat 1 unit on every post that has a price in the tip or the reply. A bet counts
as a winner only if a positive reply or post confirmed it.

- All time (2026): 572 bets, 129 winners, 22.6% strike rate, −127.8 units, −22.3% ROI.
- Handpicked horse tips: 124 bets, +30.5 units, +24.6% ROI.
- "BET ALERT" posts: 395 bets, −146.7 units, −37.1% ROI.
- Aug to Dec 2026: 171 bets, 39 winners, +15.0 units, +8.8% ROI.

Don't call any of this a proven profit. Say the number of bets.
The full list is in `x_tips_results.csv`.

## Caveats

- Small numbers: 305 interactions across all 547 posts. One big day can skew things.
- Views grew a lot over the year: typical views went from 14 in January to about
  140 from October, so newer posts do better partly from more followers.

## Getting fresh numbers

The X API Bearer Token is saved as a network secret for `api.x.com` on the
"James Website" cloud environment. The app is on the Pay Per Use plan, and
each request uses credits. User id: `2011386680071319553`.
`GET https://api.x.com/2/users/{id}/tweets?tweet.fields=public_metrics`
returns views (`impression_count`), likes, reposts, replies, quotes and bookmarks.

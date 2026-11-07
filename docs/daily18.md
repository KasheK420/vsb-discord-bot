# Daily18 — daily 18+ posts

## Rooms

| Key | Name | Source |
|-----|------|--------|
| `holka` | 💃 Holka dne (Girl of the day) | RedGIFs, verified (`verified`) creators only |
| `anime` | 🐱 Kočkoholka dne (Catgirl of the day) | Danbooru / Konachan / yande.re |

The `kluk` and `sranda` rooms have been removed. Their historical DB rows remain
and the CHECK constraints still allow them, but the bot posts nothing to them,
doesn't offer them in commands and doesn't compute learning for them. The
`DAILY18_CHANNEL_BOY` and `DAILY18_CHANNEL_FUN` variables are no longer read.

The scheduled hour `DAILY18_HOUR` is compared in **Europe/Prague** time (without
tzdata it falls back to UTC with a warning in the log).

## Catgirl of the day

- Danbooru: `rating:explicit cat_girl` (anonymous users are only allowed 2 tags).
- Konachan, yande.re: `rating:explicit nekomimi`.
- After download the post must have at least one of the tags `cat_girl`,
  `cat_ears`, `nekomimi`, `cat_tail`, `animal_ear_fluff`; the rating must be
  explicit or questionable, and **a missing rating is rejected**.
- The shared blocklist (`ZAKAZANE_TAGY`) additionally contains `young`,
  `toddler`, `kindergarten`, `elementary_school_student` (plus `aged_down`,
  `child`, `loli`…).
- The same rules apply to user submissions for this room.

## Learning from reactions

- 90-day window; only server members of ≥ 7 days vote; each voter's last vote
  counts.
- `signal = (like − dislike) / (like + dislike + 8)`.
- RedGIFs query weight: `clamp(1 + 1.2 · signal, 0.40, 2.00)`.
- Tag affinity: `0.75 · signal`, only with ≥ 3 distinct voters; a candidate's sum
  of affinities is limited to `[-2, 2]`.
- Girl: query rules (weight) — Solo Female 4, Natural Tits 3, MILF 2, Amateur 2,
  Lingerie 2, Boobs 1, Redhead 1, Blonde 1, Brunette 1, Curvy 1, Big Ass 1,
  Shower 1, Outdoor 1. New rules also require a female signal (`female`,
  `natural tits`, `milf`, `boobs`, `tits`, `pussy`). Age-ambiguous categories
  (Teen, Petite…) are intentionally not used.
- Catgirl: from the first page that returns anything, up to 20 candidates that
  passed all filters are collected; score = sum of the affinities of allowlisted
  tags, and the pick is random among candidates within 1.0 of the best. Without a
  profile, on a DB error or when frozen (`/daily18 algorithm frozen:true`) the
  pick is neutrally random.

## Commands

- `/nsfw-submit feed url [note]` — the only user command (a submission to the
  queue).
- `/daily18 status|preview|queue|review|post_now|algorithm|pause` — admins only
  (`default_permissions = manage_guild`).

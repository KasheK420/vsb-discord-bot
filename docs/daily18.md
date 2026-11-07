# Daily18 — denní 18+ příspěvky

## Místnosti

| Klíč | Název | Zdroj |
|------|-------|-------|
| `holka` | 💃 Holka dne | RedGIFs, jen ověření (`verified`) tvůrci |
| `anime` | 🐱 Kočkoholka dne | Danbooru / Konachan / yande.re |

Místnosti `kluk` a `sranda` jsou zrušené. Jejich historické řádky v DB zůstávají
a CHECK constrainty je dál povolují, ale bot do nich nic neposílá, nenabízí je
v příkazech a nepočítá pro ně learning. Proměnné `DAILY18_CHANNEL_BOY` a
`DAILY18_CHANNEL_FUN` se už nečtou.

Plánovaná hodina `DAILY18_HOUR` se porovnává v čase **Europe/Prague** (bez tzdata
spadne na UTC s varováním v logu).

## Kočkoholka dne

- Danbooru: `rating:explicit cat_girl` (nepřihlášeným jsou povolené jen 2 tagy).
- Konachan, yande.re: `rating:explicit nekomimi`.
- Po stažení musí příspěvek mít aspoň jeden z tagů `cat_girl`, `cat_ears`,
  `nekomimi`, `cat_tail`, `animal_ear_fluff`; rating musí být explicit nebo
  questionable a **chybějící rating se zamítá**.
- Sdílený blocklist (`ZAKAZANE_TAGY`) navíc obsahuje `young`, `toddler`,
  `kindergarten`, `elementary_school_student` (a dál `aged_down`, `child`, `loli`…).
- Stejná pravidla platí pro uživatelské návrhy do této místnosti.

## Learning z reakcí

- Okno 90 dní, hlasují jen členové serveru ≥ 7 dní, poslední hlas každého voliče.
- `signal = (like − dislike) / (like + dislike + 8)`.
- Váha RedGIFs dotazu: `clamp(1 + 1.2 · signal, 0.40, 2.00)`.
- Tagová afinita: `0.75 · signal`, jen při ≥ 3 různých voličích; součet afinit
  kandidáta je omezen na `[-2, 2]`.
- Holka: dotazová pravidla (váha) — Solo Female 4, Natural Tits 3, MILF 2,
  Amateur 2, Lingerie 2, Boobs 1, Redhead 1, Blonde 1, Brunette 1, Curvy 1,
  Big Ass 1, Shower 1, Outdoor 1. Nová pravidla vyžadují i ženský signál
  (`female`, `natural tits`, `milf`, `boobs`, `tits`, `pussy`). Věkově dvojznačné
  kategorie (Teen, Petite…) se záměrně nepoužívají.
- Kočkoholka: z první stránky, která něco vrátí, se posbírá až 20 kandidátů,
  kteří prošli všemi filtry; skóre = součet afinit allowlistovaných tagů a vybírá
  se náhodně mezi kandidáty do 1.0 od nejlepšího. Bez profilu, při chybě DB nebo
  při zmrazení (`/daily18 algorithm frozen:true`) je výběr neutrálně náhodný.

## Příkazy

- `/nsfw-submit feed url [note]` — jediný uživatelský příkaz (návrh do fronty).
- `/daily18 status|preview|queue|review|post_now|algorithm|pause` — jen pro
  správce (`default_permissions = manage_guild`).

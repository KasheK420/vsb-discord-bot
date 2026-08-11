# Daily18: přesný výběr obsahu a ověřitelné zajímavosti — návrh

**Datum:** 2026-08-11
**Stav:** schválený návrh včetně autonomně doplněného hodnocení, učení a fronty návrhů

## 1. Cíl a rozsah

Denní příspěvky `Holka dne`, `Kluk dne` a `Sranda dne` mají vybírat obsah,
který skutečně odpovídá názvu místnosti. Každá připojená zajímavost musí být
celá, česky a musí mít konkrétní ověřovací odkaz.

Členové serveru navíc mohou denní příspěvky hodnotit a navrhovat vlastní obsah.
Hodnocení má zlepšovat výběr, ale nesmí samo rozšiřovat povolené query ani
oslabovat safety pravidla. Návrhy uživatelů se nikdy nepublikují bez validace a
moderátorského schválení.

Tento návrh mění:

- vyhledání a post-filter videí z RedGIFs pro `holka`, `kluk` a `sranda`;
- společný safety filtr RedGIFs metadat;
- zdroj, výběr, formát a deduplikaci zajímavostí;
- okamžik, kdy se po úspěšném odeslání zapíše pořadí a deduplikace;
- diagnostiku a bezpečný administrátorský preview;
- persistentní hodnocení příspěvků a jeho zobrazení v embedu;
- omezené učení vah z hodnocení;
- validovanou a moderovanou frontu uživatelských návrhů.

Tento návrh nemění:

- `anime`/„Hentai dne“: automatické zdroje booru, query, tagy, filtry a obrázkový
  formát zůstávají; pouze dostane stejné hlasování a možnost schváleného návrhu
  z již povolených booru zdrojů;
- denní čas, ID kanálů, GIF převod ani vzhled existujících embedů mimo pole se
  zajímavostí;
- pravidlo, že příspěvek smí jen do Discord kanálu označeného jako NSFW.

## 2. Zjištěné příčiny

### 2.1 RedGIFs

Současný kód náhodně vybere jednu širokou kategorii, stáhne jednu stránku a
vezme první dosud nepoužitý výsledek od ověřeného autora. Nekontroluje, zda tagy
konkrétního výsledku opravdu odpovídají feedu. RedGIFs větev navíc nepoužívá
`je_zakazany`, takže safety filtr booru se na skutečné osoby vůbec nevztahuje.

Živá sonda 2026-08-11 potvrdila:

| Query | Výsledek |
|---|---|
| `Cute`, `Babe`, `Girlfriend` | široké výsledky a časté věkově nejednoznačné tagy |
| `Muscle` | API vrací tag `Muscles`; významná část ověřených výsledků je `Muscular Girl` |
| `Male` | přesný tag se objevil jen ve 4 z 39 výsledků |
| `Funny`, `Silly` | obecná kategorie sama nezaručuje vtipný obsah |
| `Solo Female` | API frázi rozloží; použitelné výsledky nesou současně `Solo` a `Female` |
| `Solo Male` | použitelné výsledky typicky nesou `Solo` a `Male Masturbation` |
| `Natural Tits`, `MILF`, `Boobs` | přesné a dostatečně početné ženské kategorie |
| `Male Masturbation`, `Twink`, `Jerk Off` | konkrétní mužské kategorie |
| `r/NSFWFunny`, `Funny Porn` | nejpřesnější skutečně vtipné kategorie |

### 2.2 Zajímavosti

`Daily18Service.fakt()` dnes zahodí `source`, `source_url` i `permalink`, text
pošle AI k překladu a výsledek mechanicky ořízne na 400 znaků. Proto vznikají
věty uříznuté uprostřed slova a při selhání překladu anglické originály.

Sonda 20 odpovědí Useless Facts ukázala jen dva hromadné odkazy na
`djtech.net`; nejde o konkrétní důkaz jednotlivého tvrzení. Tento zdroj se proto
nebude používat ani jako fallback.

### 2.3 Zápis pořadí

`_ozdob()` volá `dalsi_poradi()` před `kanal.send()`. Pořadí se tedy zvýší i
při neúspěšném Discord requestu, přestože komentář tvrdí opak. Výběr média a
faktu se rovněž zapisuje po částech místo jedné transakce po úspěšném sendu.

## 3. RedGIFs policy

### 3.1 Datový model pravidla

Konfigurace nebude seznam volných stringů. Čistá logika dostane explicitní
typy:

```python
@dataclass(frozen=True)
class RedgifsQueryRule:
    query: str
    required_all: frozenset[str] = frozenset()
    required_any: frozenset[str] = frozenset()
    weight: int = 1

@dataclass(frozen=True)
class RedgifsFeedPolicy:
    key: str
    rules: tuple[RedgifsQueryRule, ...]
    focus_any: frozenset[str]
```

`query` je hodnota pro RedGIFs API. `required_all` a `required_any` se ověřují
nad tagy skutečného výsledku, ne nad query. `weight` určuje dlouhodobou pestrost,
nikoli bezpečnost.

`focus_any` bude explicitní pro každý feed:

- `holka`: `Female`, `Natural Tits`, `MILF`, `Boobs`, `Tits`, `Pussy`;
- `kluk`: `Male Masturbation`, `Twink`, `Jerk Off`, `Cock`, `Big Dick`, `Daddy`;
- `sranda`: `r/NSFWFunny`, `Funny Porn`.

Výsledek bez alespoň jednoho focus tagu se odmítne, i kdyby RedGIFs vrátil jeho
ID na požadovanou query.

### 3.2 Schválené query

#### Holka dne

| Query | Povinná shoda výsledku | Váha |
|---|---|---:|
| `Solo Female` | všechny: `Solo`, `Female` | 4 |
| `Natural Tits` | všechny: `Natural Tits` | 3 |
| `MILF` | všechny: `MILF` | 2 |
| `Boobs` | všechny: `Boobs` | 1 |

`Cute`, `Babe` a `Girlfriend` se odstraní. Jsou popisné, ne žánrové, a živé
výsledky často obsahovaly `Teen` nebo neodpovídaly „Holce dne“.

#### Kluk dne

| Query | Povinná shoda výsledku | Váha |
|---|---|---:|
| `Solo Male` | všechny: `Solo`, `Male Masturbation` | 4 |
| `Male Masturbation` | všechny: `Male Masturbation` | 3 |
| `Twink` | všechny: `Twink` | 2 |
| `Jerk Off` | `Jerk Off` a alespoň jeden z `Male Masturbation`, `Cock`, `Big Dick`, `Daddy`, `Twink` | 1 |

`Muscle`, `Male` a široké `Gay` se odstraní. První dvě query jsou podle živých
výsledků nejednoznačné; `Gay` je validní tag, ale pro portrétní feed je příliš
široký.

#### Sranda dne

| Query | Povinná shoda výsledku | Váha |
|---|---|---:|
| `r/NSFWFunny` | všechny: `r/NSFWFunny` | 2 |
| `Funny Porn` | všechny: `Funny Porn` | 1 |

`Funny` a `Silly` se odstraní. Nebude existovat fallback na generický trending
feed; když přesný obsah není, příspěvek se ten den přeskočí.

### 3.3 Normalizace tagů

RedGIFs tag se normalizuje přes Unicode NFKC, `casefold()`, ořezání a sloučení
opakovaných mezer. Celé víceslovné tagy zůstanou zachované. Pro safety kořeny se
navíc vytvoří tokeny rozdělené mezerou, podtržítkem, pomlčkou, lomítkem a
závorkami.

Nepoužije se prosté hledání podřetězce. Například `young` nesmí omylem zasáhnout
nesouvisející delší slovo a `loli` nesmí znovu blokovat `hololive`.

### 3.4 Povinné globální podmínky

Výsledek může pokračovat pouze pokud:

- má neprázdné ID, autora a neprázdný seznam tagů;
- `verified is True` a `published is True`;
- má HTTPS video (`hd`, jinak `sd`) a HTTPS poster/thumbnail;
- obě media URL mají přesný oficiální RedGIFs CDN host bez credentials, portu
  nebo IP literálu; délka z metadat, pokud je přítomná, je `> 0` a `<= 120 s`;
- není v globální historii žádného Daily18 feedu;
- splní `required_all`, `required_any` a `focus_any` aktivního pravidla;
- neobsahuje žádný zakázaný nebo věkově/consentově nejednoznačný tag.

`verified` bude povinné bez produkčního vypínače. Je to minimální signál původu,
nikoli záruka věku nebo souhlasu všech osob, a proto nenahrazuje tagový filtr.

### 3.5 Safety blokace

Na RedGIFs se použije stávající právní a extrémní blocklist z
`daily18_logic.py`, rozšířený o samostatnou množinu pro skutečné osoby.
Implementace musí importovat nebo přesunout celý sdílený seznam, nikoli opsat
jen ukázkovou podmnožinu. Parametrické testy projdou každý existující zakázaný
tag včetně `child`, `infant`, `baby`, `elementary_school`, `cannibalism`,
`amputee`, `emetophilia` a kombinací oddělených mezerou, `_`, `-`, `/` i
závorkami.

Věkově nejednoznačné tagy zahrnou minimálně:

- `Teen`, `Teens`, `Teenager`, `Young`, `Young Looking`;
- `Barely Legal`, `Schoolgirl`, `Schoolboy`;
- explicitní číselné věkové tagy pod 18, pokud se v metadatech objeví jako
  samostatný věkový tag. `Teen` se odmítá jako kvalitativně nejednoznačný i
  tehdy, když platforma deklaruje obsah 18+.

Consent/rizikové tagy zahrnou minimálně:

- `Rape`, `Forced`, `Non Consent`, `Drugged`, `Sleeping`;
- `Hidden Cam`, `Hidden Camera`, `Unaware`, `Blackmail`, `Incest`;
- všechny existující kategorie bestiality, nekrofilie, gore, scat a podobně.

Seznam se vyhodnocuje fail-closed: chybějící nebo nerozpoznatelné tagy znamenají
odmítnutí výsledku.

### 3.6 Výběrový algoritmus

1. Pravidla feedu se seřadí váženou náhodnou permutací.
2. Pro pravidlo se zkusí stránky 1–3 v náhodném pořadí, vždy `count=80` a
   `order=trending`.
3. Odpověď projde globálními a feed-specific filtry; ID se v jednom běhu
   deduplikují.
4. Kandidáti dostanou malé quality skóre: `Solo` focus, HD varianta, kvalitní
   poster a rozumná délka videa. Safety podmínky nejsou skóre, ale hard gate.
5. Náhodně se vybere kandidát z nejlepšího quality pásma (`max_score - 1`), aby
   kvalita neznamenala každodenně stejný typ.
6. Když pravidlo ani po třech stránkách nic nenajde, pokračuje další pravidlo.
7. Když neuspěje žádné pravidlo, nic se neposílá a vznikne souhrnná diagnostika.

Algoritmus nikdy nespadne do generického trending feedu a nikdy nepovolí
výsledek jen proto, že došly přesné kandidáty.

## 4. Ověřitelné zajímavosti

### 4.1 Zdroj

Použije se český Wikimedia On This Day endpoint:

```text
https://cs.wikipedia.org/api/rest_v1/feed/onthisday/events/{MM}/{DD}
```

Request dostane identifikovatelný `User-Agent` s kontaktem. Výpadek Wikimedia
není důvod použít neověřený fallback: příspěvek se pošle bez zajímavosti.

### 4.2 Datový model

```python
@dataclass(frozen=True)
class DailyFact:
    key: str
    year: int
    text: str
    source_url: str
```

`key` je stabilní hash `year + normalized text + source_url` s prefixem
`wikimedia:`. `source_url` musí být HTTPS článek na `cs.wikipedia.org/wiki/`.

### 4.3 Výběr

Kandidát musí mít:

- neprázdný rok a celý český text;
- alespoň jednu související stránku s validním HTTPS odkazem, jejíž titulek má
  po normalizaci významový token společný s textem události;
- po sestavení maximálně 1024 znaků včetně zdrojového odkazu;
- žádné pochmurné, sexuální, násilné nebo jinak nevhodné téma;
- klíč, který není v globální historii faktů.

Text se pouze normalizuje na mezery. Pokud mu chybí koncová interpunkce, přidá
se tečka. Nikdy se neořezává a neposílá se AI k překladu.

Vhodné události dostanou vyšší skóre za vědu, techniku, přírodu, kulturu,
objevy, premiéry, rekordy a první uskutečnění. Politika, války, úmrtí, nehody,
nemoci a kriminalita se hard-filterují v češtině i angličtině. Z nejlepšího
pásma se vybírá náhodně.

### 4.4 Discord formát a atribuce

Pole bude celé a samonosné:

```text
💡 Věděli jste?
**1999:** Nastalo úplné zatmění Slunce pozorovatelné v Evropě a Asii.
[Ověřit na Wikipedii](https://cs.wikipedia.org/wiki/...)
```

Zdrojový odkaz je povinný. Embed nebo pole zároveň uvede `Wikipedie · CC BY-SA`,
aby byla atribuce viditelná. Pokud se hotová hodnota nevejde do limitu Discordu,
zahodí se celý fakt, nikoli konec věty.

### 4.5 Deduplikace

Pro globální fakta se znovu použije `daily18_seen` s technickým feedem
`__facts__`. Pro RedGIFs se před výběrem načtou všechny klíče `redgifs:*` napříč
feedy, aby stejné video nemohlo skončit v `holka` a později v `sranda`.

Média i fakta se zapamatují až po úspěšném Discord sendu. Ruční skutečný post
je také zapamatuje; preview nikoli.

## 5. Odeslání a konzistence stavu

Každý feed dostane procesový `asyncio.Lock`, aby se plánovaná smyčka a ruční
příkaz nepřetahovaly o stejné pořadí. Nad nimi bude jeden globální procesový
lock a při dostupné DB také PostgreSQL advisory lock držený na vyhrazeném
connectionu od načtení globální historie přes výběr a Discord send až po commit.
Tím se stejný RedGIFs/fact kandidát nemůže současně vybrat pro dva feedy ani ve
dvou instancích bota. Dedup inserty musí vrátit vložený řádek; konflikt po sendu
je kritická nekonzistence, ne úspěch skrytý přes `DO NOTHING`.

Tok odeslání:

1. pod feed, globálním a DB advisory lockem načíst stav a globální historii;
2. read-only vybrat médium a případný fakt;
3. read-only zjistit `current_order + 1`;
4. sestavit a validovat celý Discord payload;
5. znovu těsně před sendem ověřit přesné ID cílového kanálu a jeho aktuální
   `is_nsfw()`; při změně nic neposlat;
6. odeslat zprávu;
7. v jedné DB transakci zvýšit pořadí, zapsat `last_posted` (jen automat),
   media key, fact key a Discord message ID.

`dalsi_poradi()` se rozdělí na read-only náhled a transakční
`zapis_uspesny_post()`. Neúspěšný `channel.send()` nezmění pořadí ani historii.

Zůstává malá neodstranitelná crash mezera: proces může zemřít po úspěšném
Discord sendu a před DB commitem. Přesně jednou doručený externí Discord request
nelze atomicky spojit s PostgreSQL transakcí. Při selhání DB zápisu po sendu se
proto zapne in-memory ochrana proti dalšímu postu daného feedu, vznikne kritický
mod-log s message ID a stav se opraví administrativně před restartem. Návrh
nepřidává kvůli této vzácné mezeře plošné skenování historie Discordu.

## 6. Diagnostika a admin UX

### 6.1 Logy

Jeden výběr vytvoří agregovanou diagnostiku podle důvodů:

- HTTP/API selhání;
- `unverified`, `unpublished`, `missing_tags`, `missing_media`;
- `unsafe_age`, `unsafe_consent`, `unsafe_extreme`;
- `rule_mismatch`, `already_seen`;
- zvolené pravidlo, RedGIFs ID a normalizované tagy vítěze.

Do logu nepůjdou tokeny ani stažená média. Když feed nic nenajde, mod-log ukáže
souhrn počtů, ne jen dnešní obecné „zdroj nic nevrátil“.

### 6.2 `/daily18 status`

Status ukáže efektivní query rules, že `verified-only` je vynucené, poslední
úspěšný post a poslední souhrnný důvod neúspěchu.

### 6.3 `/daily18 preview`

Nový admin příkaz vybere kandidáta stejnou produkční cestou, ale:

- funguje pouze v odpovídajícím cílovém NSFW kanálu;
- odpoví ephemerálně metadaty, tagy, source linkem a důvody filtru;
- neinkrementuje pořadí, nezapisuje dedup a nemění `last_posted`;
- nikdy nevloží explicitní náhled do ne-NSFW kanálu.

Existující `/daily18 post_now` zůstane skutečným postem a projde stejnými filtry.

## 7. Komunitní hodnocení

### 7.1 Discord UX

Každý nově odeslaný Daily18 příspěvek dostane persistentní tlačítka `👍` a `👎`.
Embed zobrazuje souhrn ve tvaru `👍 12 · 👎 2 · 86 %`; bez hlasů zobrazí
`Zatím bez hlasů`. Tlačítka mají statická `custom_id` a handler odvodí příspěvek
z `interaction.message.id`, takže fungují i po restartu bota.

Jeden uživatel má u jednoho příspěvku nejvýše jeden hlas. Opakované stisknutí
stejného tlačítka hlas odstraní, opačné tlačítko hlas změní. Bot účty hlasovat
nemohou. Odpověď je ephemerální a embed se následně upraví na aktuální součet.

### 7.2 Persistence a souběh

Vzniknou dvě aditivní tabulky:

```sql
daily18_posts(
  message_id BIGINT PRIMARY KEY,
  guild_id BIGINT NOT NULL,
  channel_id BIGINT NOT NULL,
  feed TEXT NOT NULL,
  source_kind TEXT NOT NULL,
  media_key TEXT NOT NULL,
  query TEXT,
  tags JSONB NOT NULL,
  submitter_id BIGINT,
  submission_id BIGINT,
  rating_likes INTEGER NOT NULL DEFAULT 0,
  rating_dislikes INTEGER NOT NULL DEFAULT 0,
  posted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)

daily18_votes(
  message_id BIGINT NOT NULL REFERENCES daily18_posts(message_id) ON DELETE CASCADE,
  user_id BIGINT NOT NULL,
  vote SMALLINT NOT NULL CHECK (vote IN (-1, 1)),
  eligible_for_learning BOOLEAN NOT NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (message_id, user_id)
)
```

Zápis příspěvku proběhne ve stejné post-send transakci jako pořadí a dedup.
Hlas se upsertne nebo odstraní v jedné transakci a metoda vrátí nový agregát.
Transakce nejdřív zamkne rodičovský `daily18_posts` řádek, takže i dva první
současné hlasy stejného uživatele mají jednoznačné pořadí. Současně atomicky
aktualizuje `rating_likes`/`rating_dislikes`, které zůstanou jako anonymní
historický součet po smazání starých jednotlivých hlasů.
Per-message `asyncio.Lock` serializuje souběžné změny embedu. Při chybě editace
Discord zprávy zůstává DB autoritativní; další hlas nebo administrativní refresh
zobrazení dorovná.

Handler před DB/lockem okamžitě provede ephemeral defer, ověří, že uložený
`guild_id` i `channel_id` odpovídají interaction, a uplatní dvousekundový
cooldown pro stejného uživatele a zprávu. Po zápisu pod lockem znovu načte
autoritativní aggregate; rychlou dávku změn může sloučit do jednoho edit requestu.

### 7.3 Hlasy použitelné pro učení

Veřejný rating počítá všechny nebotí hlasy. Hlasovat lze 90 dní od `posted_at`;
později tlačítko jen ephemerálně oznámí uzavřené hlasování. Pro algoritmus se při hlasování
uloží `eligible_for_learning=true` jen členovi daného serveru, který je na
serveru nejméně 7 dní. Pozdější změna rolí nemění historický příznak. Tím se
omezí snadné ovlivnění novými nebo automatizovanými účty bez skrývání jejich
viditelného hlasu.

Retenční úloha po 90 dnech smaže jednotlivé `daily18_votes`; anonymní součty v
`daily18_posts` zůstanou pro historický embed. Learning okno je vázané na
neměnné `daily18_posts.posted_at`, nikoli na měnitelné `votes.updated_at`.

Jeden idempotentní denní cleanup běží až po `wait_until_ready()`, získá vlastní
PostgreSQL advisory lock, provede vote i submission retenci a zaloguje pouze
agregované počty. Chyba cleanupu nezastaví bota, ale vznikne jeden error log;
souběžná instance práci díky locku nezdvojí.

## 8. Bezpečně omezené učení výběru

### 8.1 Neměnné hranice

Učení nikdy:

- nevytvoří nový RedGIFs query nebo tag;
- nezmění `required_all`, `required_any`, `focus_any` ani safety blocklist;
- nepovolí neověřený, nepublikovaný, ne-HTTPS nebo již použitý obsah;
- neovlivní automatickou booru cestu `anime`/Hentai;
- nenahradí fail-closed výchozí chování při nedostupné DB.

Mění pouze pořadí a malé quality skóre kandidátů, kteří už prošli všemi hard
gates. Schválené základní váhy z oddílu 3.2 zůstávají zdrojovou konstantou.

Affinity se navíc smí počítat jen pro verzovaný allowlist:

- `holka`: `Solo`, `Female`, `Natural Tits`, `MILF`, `Boobs`, `Tits`, `Pussy`;
- `kluk`: `Solo`, `Male Masturbation`, `Twink`, `Jerk Off`, `Cock`, `Big Dick`,
  `Daddy`;
- `sranda`: `r/NSFWFunny`, `Funny Porn`.

Libovolný jiný skutečný tag má vždy nulovou affinity, i kdyby měl mnoho hlasů.
Allowlist je součást zdrojového kódu a mění se jen reviewovaným deploymentem.

### 8.2 Výpočet

Použijí se jen eligible hlasy na příspěvcích publikovaných za klouzavých 90 dní.
Každý unikátní uživatel přispěje nejvýše jedním, svým nejnovějším hlasem pro
konkrétní `(feed, query)` a jedním pro `(feed, learnable_tag)`, takže jeden účet
nemůže násobit vliv hlasováním u mnoha příspěvků stejné kategorie. Pro query nebo
tag platí:

```text
signal = (likes - dislikes) / (likes + dislikes + 8)
query_multiplier = clip(0.70, 1.30, 1 + 0.60 * signal)
tag_affinity = 0 if distinct_voters < 5 else 0.75 * signal
```

Query multiplier násobí pouze základní váhu pravidla. Tag affinity se začne
uplatňovat až od 5 různých eligible hlasujících a součet jeho bonusů pro
kandidáta se omezí na interval `[-2.0, +2.0]`. Výsledné `effective_score` je
desetinné `float = base_quality + clipped_tag_bonus`. Náhodný výběr z nejlepšího
quality pásma (`max_score - 1.0`) zůstává, aby se algoritmus nezacyklil na jednom
typu obsahu.

Příspěvek z uživatelské fronty nemá `query`; jeho hlasy proto ovlivní jen
affinity skutečných schválených tagů. Hentai rating je uložený a zobrazený, ale
nepoužije se pro automatické učení v této verzi.

### 8.3 Diagnostika a nouzové zastavení

Admin `/daily18 algorithm` ukáže pro každý feed základní a efektivní váhy,
počty eligible hlasů, top pozitivní/negativní tagy a stav učení. Administrátor
může učení zmrazit; zmrazení zachová hlasování i data, ale selektor používá
přesně základní váhy a nulovou tag affinity. Při chybě statistik selektor také
automaticky použije základní algoritmus a zaloguje jedinou agregovanou chybu.

## 9. Uživatelské návrhy a moderovaná fronta

### 9.1 Odeslání návrhu

Slash příkaz `/daily18 submit feed url note` je dostupný pouze v odpovídajícím
cílovém NSFW kanálu a odpoví ephemerálně. První verze přijímá URL, nikoli
libovolné uploady nebo Discord attachmenty:

- `holka`, `kluk`, `sranda`: pouze kanonické `redgifs.com/watch/<id>`;
- `anime`: pouze post URL z aktuálně povolených zdrojů
  `danbooru.donmai.us`, `konachan.com` a `yande.re`.

Bot zdroj server-side znovu načte, kanonizuje ID a metadata a spustí přesně
stejnou feed-specific a safety validaci jako automatický výběr. URL redirect,
hostname podobný allowlistu, chybějící tagy nebo nedostupné metadata návrh
fail-closed odmítnou. Poznámka má nejvýše 300 znaků.

Při submitu i znovu před publikací se načte globální Daily18 historie a již
publikovaný `media_key` se odmítne. Media URL z API se nesmí stahovat pouze na
základě `https://`: parser povolí jen přesné/tečkou oddělené oficiální CDN hosty
daného zdroje, bez credentials a nestandardního portu. Redirect se buď zakáže,
nebo znovu validuje každý hop; privátní/link-local/loopback cíl se odmítne.
Download je streamovaný s maximem 64 MiB, má očekávaný MIME, timeout a limit
délky 120 sekund. GIF/video výstup se ověří proti aktuálnímu
`guild.filesize_limit`; překročení znamená bezpečné odmítnutí, ne neomezené
načtení do paměti.

### 9.2 Datový model a anti-abuse

```sql
daily18_submissions(
  id BIGSERIAL PRIMARY KEY,
  guild_id BIGINT NOT NULL,
  submitter_id BIGINT,
  feed TEXT NOT NULL,
  source_kind TEXT NOT NULL,
  source_id TEXT NOT NULL,
  canonical_url TEXT NOT NULL,
  tags JSONB NOT NULL,
  note TEXT,
  status TEXT NOT NULL CHECK (status IN ('pending','approved','rejected','used')),
  reviewer_id BIGINT,
  review_reason TEXT,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  reviewed_at TIMESTAMPTZ,
  used_at TIMESTAMPTZ,
  used_message_id BIGINT
)
```

Unikátní index na `(guild_id, source_kind, source_id)` zakáže znovu vložit stejný
zdroj i po odmítnutí. Jeden uživatel smí mít nejvýše 3 pending návrhy a vytvořit
nejvýše 5 návrhů za klouzavých 24 hodin. Limit, dedup i user/source advisory
lock se kontrolují v DB transakci, ne jen v paměti procesu.

Retenční úloha po 30 dnech u rejected řádků a po 180 dnech u used řádků vynuluje
`submitter_id`, `reviewer_id`, `note` a volný `review_reason`; zachová pouze
guild, feed, kanonický source key/URL, safety tagy, stav a časy nutné pro audit a
trvalý dedup. U stejného used záznamu po 180 dnech vynuluje také
`daily18_posts.submitter_id`. Pending a approved položky se neanonymizují,
protože ještě vyžadují rozhodnutí/publikaci.

Pending návrh bez rozhodnutí po 30 dnech a approved návrh nepoužitý po 90 dnech
cleanup nejprve systémově přesune do `rejected` s pevným technickým důvodem
`expired`; další retenční běh po 30 dnech anonymizuje jeho identity a text.

### 9.3 Moderace a publikace

Administrátoři mají `/daily18 queue` a
`/daily18 review id decision reason`. Queue zobrazuje ephemerální stránkovaný
souhrn s odkazem, feedem, submitterem, tagy a poznámkou. Approve/reject používá
podmíněný update pouze z `pending`, takže dva moderátoři nemohou rozhodnutí
přepsat. Bot se pokusí navrhovateli poslat DM při rozhodnutí a použití; selhání
DM nemění stav fronty.

Queue/review se smějí spustit jen v cílovém NSFW kanálu feedu uloženého u
návrhu. Odkazy se zapisují jako `<https://...>` se suppress embeds, uživatelská
poznámka se escapuje a všechny odpovědi zakazují mentions. Každý DB dotaz a
stavový přechod obsahuje `guild_id`; samotné globálně unikátní ID nestačí k
autorizaci administrátora jiné guildy.
U `/daily18 queue` se feed odvodí z ověřeného aktuálního channel ID ještě před
dotazem a query filtruje současně `guild_id + feed`, takže cizí feed se ani
nenačte do paměti handleru.

Před publikací se pod stejným globálním/advisory post lockem znovu načte globální
seen historie i schválený zdroj a znovu projde všemi hard gates.
Neplatný nebo mezitím smazaný návrh se systémově odmítne s důvodem a výběr
pokračuje. Stav `used`, `used_message_id`, příspěvek, pořadí a dedup se uloží až
po úspěšném Discord sendu v jedné transakci.

### 9.4 Férové míchání

Pro každý feed se při dostupné schválené frontě střídá validní submission a
automatický výběr, takže návrhy běžně tvoří nejvýše přibližně 50 % příspěvků.
Když automatický zdroj selže, validní schválený návrh smí slot zachránit. Ruční
`/daily18 post_now` frontu nespotřebuje, pokud administrátor explicitně nezvolí
`source=queue`.

## 10. Testovací strategie

### 10.1 Čistá tagová logika

- Unicode/case/mezery a zachování víceslovných tagů;
- každé schválené query pravidlo: validní pozitivní fixture;
- `Solo Female` bez `Female` a `Solo Male` bez `Male Masturbation` se odmítnou;
- `Muscles + Muscular Girl` se nikdy nedostane do `kluk` přes fallback;
- `Funny` nebo `Silly` bez přesného `Funny Porn`/`r/NSFWFunny` se odmítne;
- všechny age/consent/extreme tagy se odmítnou;
- neškodná delší slova nevytvoří substring false positive;
- prázdné tagy fail-closed.

### 10.2 RedGIFs service

- pouze `verified`, `published`, HTTPS video a poster;
- vážené pořadí pravidel s injektovaným deterministickým RNG;
- stránkový fallback bez generického trending;
- globální dedup napříč feedy;
- správné agregované počty důvodů odmítnutí;
- 401/403/429/5xx/timeout skončí bezpečně bez postu.

### 10.3 Fakta

- parse Wikimedia odpovědi a validní konkrétní článek;
- české i anglické pochmurné výrazy;
- pozitivní science/culture fixture;
- hotový field pod 1024 znaky;
- dlouhý text se celý zahodí, nikdy neořízne;
- povinné HTTPS a povolený Wikimedia host;
- globální dedup faktů;
- výpadek API vrátí `None`, ne Useless Facts ani AI text.

### 10.4 Cog a DB

- pořadí se při neúspěšném sendu nezmění;
- po úspěšném sendu proběhne jeden transakční zápis;
- automat aktualizuje `last_posted`, ruční post nikoli;
- skutečný ruční post zapíše pořadí a dedup;
- preview nezmění žádný persistentní stav;
- souběžný automatic/manual post serializuje lock;
- selhání DB commitu po sendu zapne in-memory stop a kritický log s message ID;
- všechny čtyři cílové kanály znovu ověří NSFW flag těsně před sendem.

### 10.5 Hodnocení, učení a fronta

- tlačítko přidá, změní i odebere jediný hlas uživatele a správně upraví embed;
- persistentní view funguje po simulovaném restartu a souběžné hlasy neztratí;
- handler deferuje před DB/lockem, vynutí guild/channel shodu a cooldown;
- viditelný rating zahrne všechny nebotí hlasy, učení jen eligible hlasy;
- query multiplier i tag affinity dodrží své meze, distinct-user pravidlo a bez
  DB vrátí base policy; neallowlistovaný tag má vždy nulový bonus;
- žádné hodnocení nepřidá query ani neobejde hard gate;
- URL parser odmítne lookalike hosty, ne-HTTPS, nekanonický typ a cizí zdroje;
- downloader odmítne private redirect, špatný MIME, timeout a byte/output limit;
- pending i 24hodinový submit limit a permanentní dedup jsou atomické i při souběhu;
- approve/reject je jednorázové, publication revaliduje a post-success transakce
  nastaví `used` spolu s message ID;
- queue/vote operace nikdy nepřekročí guild/channel hranici a výpis nespustí
  embed/mention z uživatelského obsahu;
- retenční úloha odstraní staré identity/texty a zachová rating/dedup agregáty;
- alternace queue/auto nepřekročí běžný 50% podíl a `post_now` návrh omylem
  nespotřebuje;
- Hentai automatická selekce zůstane regresním testem beze změny.

## 11. Akceptační kritéria

- `anime`/Hentai médium je byte-for-byte stejnou výběrovou cestou jako před
  změnou;
- žádný RedGIFs post neprojde bez přesné feed-specific shody a globálního
  safety filtru;
- `Cute`, `Babe`, `Girlfriend`, `Muscle`, `Male`, `Gay`, `Funny` a `Silly`
  nejsou produkční query;
- každý zobrazený fakt je celý, česky a obsahuje konkrétní HTTPS odkaz na
  Wikipedii;
- v kódu facts pipeline není `[:400]` ani AI překlad;
- neúspěšný Discord send nevytvoří díru v číslování;
- stejný RedGIFs ID ani Wikimedia fact key se neopakuje napříč feedy po dobu
  historie;
- souběžné feedy/instance jsou serializované až přes send/commit a změna NSFW
  flagu během přípravy zastaví odeslání;
- každý nový Daily18 post má funkční persistentní rating, který přežije restart;
- adaptace používá pouze eligible hlasy, 90denní okno a pevné limity a nikdy
  nemění schválené query nebo safety pravidla;
- uživatel může validní URL odeslat do fronty, ale publikovat ji lze až po
  moderátorském schválení a nové validaci v okamžiku použití;
- běžný automatický provoz férově střídá queue a auto zdroj a zaznamená původ;
- unit/integration testy daily18 a celý relevantní test suite projdou;
- produkční nasazení se ověří přes CI, přesný běžící image digest, čerstvé logy,
  `/daily18 preview` všech tří RedGIFs feedů, hlasovací interakci, submit/review
  round-trip a následný skutečný post bez nevhodných tagů nebo uříznutého faktu.

## 12. Rollback

Změna bude v samostatných commitech pro čistou logiku, síťové služby, DB/cog a
produkční konfiguraci. Rollback vrátí předchozí image; DB změny budou pouze
aditivní a starý kód je může ignorovat. Před ostrým postem se zachová aktuální
stav `daily18_state`, `daily18_seen`, `daily18_posts`, `daily18_votes` a
`daily18_submissions`.

Před recreate se přesný starý image označí neměnným lokálním rollback tagem a
uloží se compose override s `pull_policy: never`. Všechny Daily18 feedy se po
záloze dočasně pozastaví a jejich původní pause stav se obnoví až po úspěšných
sondách. Selhání schématu, loginu, registrace commandů nebo safety sondy okamžitě
vrací starý image a ponechá Daily18 pozastavený.

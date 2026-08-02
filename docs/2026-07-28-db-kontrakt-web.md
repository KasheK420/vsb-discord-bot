# Kontrakt bot ↔ web: sdílené tabulky (2026-07-28)

Bot vlastní schéma `public` a všechny tabulky níže — **vytváří je jeho
migrační krok při startu** (stejně jako ostatní tabulky). Web do nich smí
zapisovat jen tam, kde to kontrakt výslovně říká. Cíl: logy, moderační fronta,
konfigurace, čítače varování, publikace panelů a plánované zprávy přestanou žít
jen v paměti/na Discordu a web je může číst a obsluhovat.

Obsah: §1 `bot_logs`, §2 `moderation_queue`, §3 `bot_config` (+ §3.1 `economy`,
§3.2 `messages`, §3.3 `tickets`), §4 `user_warning_state`,
§5 `panel_publish_queue`, §6 proměnné v textech, §7 `scheduled_messages`,
§8 rank karta, §9 přepis ticketů, §10 re-verifikační kampaň,
§11 `bot_incidents`.

Zásady:
- Idempotentní DDL (`CREATE TABLE IF NOT EXISTS`, `ALTER … ADD COLUMN IF NOT EXISTS`).
- Discord ID vždy `BIGINT` (ne text), časy `timestamptz`.
- Žádná IP ani port serveru v kódu — jen env proměnné.

## 1. `bot_logs` — log stream

```sql
CREATE TABLE IF NOT EXISTS bot_logs (
    id           BIGSERIAL PRIMARY KEY,
    created_at   timestamptz NOT NULL DEFAULT now(),
    level        text NOT NULL CHECK (level IN ('DEBUG','INFO','WARNING','ERROR','CRITICAL')),
    source       text NOT NULL,              -- logger name / cog
    message      text NOT NULL,
    meta         jsonb NOT NULL DEFAULT '{}',
    repeat_count int  NOT NULL DEFAULT 1     -- sbalené opakované řádky
);
CREATE INDEX IF NOT EXISTS bot_logs_created_idx ON bot_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS bot_logs_level_idx   ON bot_logs (level, created_at DESC);
```

- **Bot zapisuje** přes `logging.Handler` s asynchronní dávkou (flush ≤ 2 s
  nebo 50 řádků; při pádu DB řádky zahazovat, logování nesmí shodit bota —
  a NIKDY nelogovat vlastní chyby zápisu logů do téhle tabulky, jinak smyčka).
- Po sobě jdoucí identické (level, source, message) do 60 s → `repeat_count + 1`
  místo nového řádku (v paměti handleru, ne SELECTem).
- Denní úklid: smazat řádky starší 30 dní (kromě ERROR/CRITICAL — ty 90 dní).
- Discord vlákna (`log_threads`) zůstávají beze změny; DB je paralelní sink.
- **Web jen čte.**

## 2. `moderation_queue` — fronta ke schválení

```sql
CREATE TABLE IF NOT EXISTS moderation_queue (
    id             BIGSERIAL PRIMARY KEY,
    created_at     timestamptz NOT NULL DEFAULT now(),
    message_id     BIGINT,
    channel_id     BIGINT NOT NULL,
    user_id        BIGINT NOT NULL,
    content        text NOT NULL,
    reason         text NOT NULL,             -- proč to AI/pravidlo označilo
    severity       text NOT NULL DEFAULT 'medium'
                   CHECK (severity IN ('low','medium','high')),
    ai_meta        jsonb NOT NULL DEFAULT '{}',  -- model, skóre, kategorie
    status         text NOT NULL DEFAULT 'pending'
                   CHECK (status IN ('pending','approved','rejected','expired')),
    decided_by     BIGINT,                    -- discord id rozhodujícího
    decided_source text CHECK (decided_source IN ('discord','web')),
    decided_at     timestamptz,
    executed_at    timestamptz,               -- kdy bot rozhodnutí provedl
    error          text                       -- proč se provedení nepovedlo
);
CREATE INDEX IF NOT EXISTS mq_status_idx ON moderation_queue (status, created_at);
```

Významy: `approved` = zásah schválen (zprávu smazat / potrestat),
`rejected` = falešný poplach (nic nedělat, zprávu nechat).

- **Bot:** při zařazení do fronty INSERT; při startu načte `pending`
  (starší 48 h → `expired`). Každých ~15 s: řádky se `status IN
  ('approved','rejected') AND executed_at IS NULL` provede a nastaví
  `executed_at` (při chybě vyplní `error`, `executed_at` nastaví taky —
  žádné nekonečné opakování). Rozhodnutí z Discord tlačítek zapisuje
  stejným způsobem (`decided_source='discord'`, provede rovnou).
- **Web smí:** UPDATE `pending → approved/rejected` + `decided_by`,
  `decided_source='web'`, `decided_at` (nic jiného; `WHERE status='pending'`
  jako optimistický zámek).

## 3. `bot_config` — konfigurace čitelná a editovatelná z webu

```sql
CREATE TABLE IF NOT EXISTS bot_config (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now(),
    updated_by text NOT NULL DEFAULT 'bot'   -- 'bot' | discord id admina z webu
);
```

- **Bot:** při startu vezme defaulty z `moderation.json`, přes ně přeloží
  hodnoty z `bot_config`, a **výsledný efektivní stav zapíše zpátky** pod
  klíče s prefixem `effective.` + klíč `effective._meta` = `{"version": …,
  "loaded_at": …}`. Každých 60 s zkontroluje `max(updated_at)` neefektivních
  klíčů a při změně přenačte (bez restartu).
- **Web smí:** upsert klíčů BEZ prefixu `effective.` — a jen klíče, které bot
  zná (whitelist = klíče z defaults). `effective.*` je jen ke čtení; web tak
  vždy vidí, co bot skutečně používá, i kdyby overlay selhal.

### 3.1 Sekce `economy` — sběr XP a bodů

Whitelist není jen `moderation.json`: cog si může vlastní sekci zaregistrovat
(`BotConfigService.register_defaults`). Ekonomika to dělá jako první — klíč
`economy` je tedy plnohodnotný overlay klíč s deep-merge (stačí poslat jen to,
co měníš; zbytek si drží default).

```jsonc
{
  "enabled": true,                  // hlavní vypínač sběru XP
  "message": {
    "xp": 5,                        // XP za zprávu
    "points": 1,                    // body za zprávu
    "cooldown_sec": 15              // 0 = bez cooldownu
  },
  "reaction": {
    "xp": 2,                        // XP za OBDRŽENOU reakci
    "points": 1,
    "cooldown_sec": 60,             // per dvojice (reagující, autor)
    "weight": 1.0,                  // násobek celé odměny za reakci (0.0–10.0)
    "ignore_bot_reactors": false,   // ignorovat reakce od botů
    "min_account_age_days": 0       // 0 = vypnuto; jinak ignoruj mladší účty
  },
  "daily_cap_xp": 500,              // 0 = bez stropu
  "daily": {                        // `/xp daily` — denní odměna v bodech
    "base": 100,                    // 0–100 000
    "streak_bonus": 25,             // přírůstek za každý den série, 0–100 000
    "cooldown_hours": 24            // 1–8760; nula by byla nekonečná odměna
  },
  "diminishing": {                  // klesající výnos
    "enabled": false,
    "window_min": 10,               // okno v minutách
    "steps": [                      // poslední vyhovující krok vyhrává
      {"after": 10, "factor": 0.5},
      {"after": 20, "factor": 0.25}
    ]
  },
  "length_bonus": {                 // prémie za delší zprávu
    "enabled": false,
    "min_chars": 120,               // měřeno po očištění textu
    "bonus_xp": 2,
    "bonus_points": 0
  }
}
```

Pravidla, na která se web může spolehnout:

- **Defaulty = dnešní chování.** Dokud web nic nezapíše, bot počítá přesně
  jako dřív (5 XP + 1 bod / zpráva, 2 XP + 1 bod / reakce, strop 500 XP/den).
  Env proměnné (`XP_PER_MESSAGE` …) tvoří základ, na který se overlay merguje.
- Bot čte sekci až z `effective.economy`, takže web vidí i to, co si vynutily
  env proměnné.
- Neznámé hodnoty se **ořežou, nikdy neshodí bota**: `xp`/`points` 0–1000,
  `cooldown_sec` 0–86400, `weight` 0–10, `daily_cap_xp` 0–1 000 000,
  `window_min` 1–1440, max 10 kroků žebříčku, `factor` 0.0–1.0.
- Změna se projeví do ~60 s (poll overlay), bez restartu.
- Délková prémie se měří na **očištěném** textu: pryč jdou odkazy, emoji
  (unicode i custom), zmínky, bloky kódu; tři a více stejných znaků za sebou
  se srazí na dva. „aaaa…“ tedy prémii nedostane.
- `factor` se aplikuje jen na základní odměnu, prémie za délku se přičítá až
  po něm. Odměna se nikdy neškáluje na nulu, dokud je základ i faktor kladný.
- Reakce sama na sebe je ignorovaná vždy (není konfigurovatelná).
- **Denní odměna** (`daily`) byla do 2026-07-28 zadrátovaná v cogu. Výchozí
  hodnoty jsou pořád ty dosavadní a env proměnné (`DAILY_REWARD_BASE` …) je
  dál přebíjejí jako základ, takže existující nasazení se nikam nepohne.
  `cooldown_hours` má minimum 1 — nula by z denní odměny udělala tlačítko na
  nekonečno bodů.

### 3.2 Sekce `messages` — uvítání, rozloučení, autorole, klíčová slova

Druhá sekce zaregistrovaná cogem (`bot/cogs/messages_cog.py` přes
`register_defaults`), takže i tady platí deep-merge: stačí poslat, co měníš.
**Všechny výchozí hodnoty jsou vypnuté a všechny seznamy prázdné** — dokud web
nic nezapíše, bot se chová přesně jako dřív.

```jsonc
{
  "welcome": {
    "enabled": false,             // hlavní vypínač
    "channel_id": 0,              // 0 = nenastaveno; bez kanálu se neposílá nic
    "ping_user": true,            // zmínka na nováčka v `content` (kvůli notifikaci)
    "replaces_poem": true,        // zapnutá vlastní uvítačka umlčí AI básničku
                                  // z welcome_cog; false = pošlou se OBĚ
    "dm": false,                  // poslat tutéž zprávu i do soukromé zprávy
    "payload": {}                 // tvar podle §5.1, ale BEZ `components`
  },
  "goodbye": {
    "enabled": false,
    "channel_id": 0,
    "replaces_poem": true,        // umlčí i rozlučku při odchodu i při banu
    "payload": {}
  },
  "autorole": {
    "enabled": false,
    "role_ids": [],               // role pro lidi, max 25 Discord id
    "bot_role_ids": [],           // role pro nově příchozí BOTY, max 25
    "verified_only": false,       // true = role až ve chvíli, kdy člověk získá
                                  //        některou z ověřovacích rolí
                                  //        (týká se lidí; bot se neověří nikdy,
                                  //         takže ten je dostane hned)
    "verified_role_ids": [],      // prázdné = student/vyučující/erasmus/absolvent
                                  //           podle konfigurace bota
    "delay_sec": 0,               // 0–3600; odklad proti join-and-leave vlnám
    "skip_bots": true             // true = boti nedostanou nic, ani z bot_role_ids
  },
  "keywords": {
    "enabled": false,
    "rules": [                    // max 50 pravidel
      {
        "id": "menza",            // POVINNÉ, ^[a-z0-9][a-z0-9_-]{0,39}$, unikátní
        "enabled": true,
        "match": "contains",      // contains | word | regex
        "pattern": "kde je menza",// max 500 znaků
        "case_sensitive": false,
        "cooldown_sec": 60,       // 0–86400, per (pravidlo, kanál)
        "channels": [],           // prázdné = všude
        "ignore_channels": [],
        "reply": {},              // payload podle §5.1 bez `components` (volitelné)
        "reaction": "🍽️",         // unicode nebo "<:name:id>" (volitelné)
        "delete_message": false,
        "ignore_bots": true
      }
    ]
  }
}
```

Pravidla, na která se web může spolehnout:

- **Payload zprávy = §5.1 minus `components`.** Tlačítko na uvítačce by
  potřebovalo persistent view a ta má svůj život v `panel_publish_queue`;
  payload s `components` se proto odmítne s českou hláškou. Role panel se
  publikuje editorem panelů.
- Payload se validuje **až při odeslání**, ne při načtení konfigurace:
  rozepsaná uvítačka uložená z webu nesmí shodit celou sekci.
- **Jedna zpráva spustí nejvýš jedno pravidlo** klíčových slov (první, které
  sedí, v pořadí seznamu). Tři pravidla na tutéž větu by vypadala jako spam.
- Pravidlo, které nic nedělá (bez `reply`, `reaction` i `delete_message`), se
  zahodí. Stejně tak pravidlo s vadným regulárním výrazem, duplicitním `id`
  nebo neplatným `reply` — **zbytek pravidel běží dál** a důvod je v logu.
- `contains` a `word` se escapují, takže `c++` je hledaný text, ne regex.
  `word` používá hranici slova, takže „ban“ nechytne „banán“.
- Text zprávy se prohledává jen do 4000 znaků (ochrana proti regexu, který na
  dlouhém vstupu běží exponenciálně).
- Neznámé hodnoty se **ořezávají, nikdy neshodí bota**: `channel_id` a role id
  musí být kladná čísla (přijímá se i text s číslicemi), `delay_sec` 0–3600,
  `cooldown_sec` 0–86400, max 25 rolí, max 50 pravidel, max 50 kanálů v seznamu.
- Změna se projeví do ~60 s (poll overlay), bez restartu. Pravidla se
  překompilují při přenačtení, ne u každé zprávy.

### 3.2.1 Automatické role mají jediný zdroj pravdy

Do 2026-07-28 měly automatické role **dva nezávislé zdroje**: tabulku
`autorole_config` (spravovanou slash příkazem `/autorole`) a tuhle sekci
(spravovanou z webu). Obě cesty se spouštěly při vstupu a nový člen dostal
**součet** obou seznamů — takže admin, který upravil jeden z nich, měnil ve
skutečnosti jen půlku a druhá polovina mu roli dál rozdávala.

Od teď platí:

- **Zdroj pravdy je `messages.autorole`.** Role při vstupu přiděluje jen
  `bot/cogs/messages_cog.py`; `onboarding_extras_cog` je už nerozdává vůbec.
- **Slash příkaz `/autorole add|remove|list` funguje dál**, ale je to tenká
  fasáda: čte a zapisuje tutéž sekci (overlay klíč `messages`, deep-merge, pole
  `updated_by = discord:<id admina>`). `/autorole list` navíc vypíše, jestli je
  sekce zapnutá a kdy se role přidělují — seznam ve vypnuté sekci vypadá jako
  funkční nastavení.
- **`/autorole add` sekci zároveň zapne**, když byla vypnutá (a povolí boty,
  když se přidává role pro boty). Stará cesta žádný vypínač neměla; zapsat id
  do vypnuté sekce by znamenalo roli, která nikdy nepřijde.
- Když konfigurační služba zrovna neběží, příkaz to **řekne** a nic nezapíše —
  nezapisuje do mrtvé tabulky.

**Co se stane při prvním startu po nasazení.** Bot jednou přečte
`autorole_config`; když v ní něco je, zapíše do `messages.autorole`
**sjednocení** obou seznamů (`role_ids`, `bot_role_ids`), nastaví
`enabled: true` (a `skip_bots: false`, pokud byly v tabulce role pro boty)
a **tabulku vyprázdní**. Sjednocení, ne náhrada: dneska se rozdávají role
z obou zdrojů, takže cokoli jiného by někomu tiše sebralo roli, kterou dosud
dostával. `enabled: true` ze stejného důvodu — stará cesta neměla vypínač.

Prázdná tabulka *je* příznak „migrováno", takže se migrace nemůže spustit
podruhé a vzkřísit role, které admin mezitím z konfigurace smazal. Když se
zápis do konfigurace nepovede, tabulka se nemaže a zkusí se to při dalším
startu; opakované sjednocení je idempotentní.

Jeden důsledek, o kterém je dobré vědět: pokud měl někdo v konfiguraci
rozepsaný, ale **vypnutý** seznam rolí a zároveň neprázdnou starou tabulku,
migrace obojí sloučí a zapne. Výsledek je vidět v administraci na jednom místě
a dá se vypnout jedním přepínačem — což je pořád lepší než dva seznamy, o nichž
nikdo neví, který zrovna platí.

## 4. `user_warning_state` — čítače eskalace (dnes jen v paměti)

```sql
CREATE TABLE IF NOT EXISTS user_warning_state (
    user_id    BIGINT PRIMARY KEY,
    count      int NOT NULL DEFAULT 0,
    last_at    timestamptz,
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

- **Bot:** čte při prvním použití po startu, zapisuje při každé změně;
  stávající pravidla úpadku/vypršení čítačů zůstávají, jen stav přežije restart.
- **Web jen čte** (profil uživatele v administraci).

## 5. `panel_publish_queue` — publikace embedů a role panelů z webu

Web má MEE6-style editor embedů a role panelů. **Web nikdy nemluví s Discordem**
— zapíše řádek do fronty a bot ho do ~10 s provede.

```sql
CREATE TABLE IF NOT EXISTS panel_publish_queue (
    id                BIGSERIAL PRIMARY KEY,
    created_at        timestamptz NOT NULL DEFAULT now(),
    requested_by      BIGINT,                    -- discord id admina z webu
    channel_id        BIGINT NOT NULL,
    message_id        BIGINT,                    -- NULL = nová zpráva, jinak edit živé
    payload           jsonb NOT NULL DEFAULT '{}',
    action            text NOT NULL DEFAULT 'publish'
                      CHECK (action IN ('publish','update','unpublish')),
    status            text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending','done','failed')),
    processed_at      timestamptz,
    error             text,                      -- čitelný důvod selhání
    result_message_id BIGINT                     -- id zprávy, kterou bot poslal/upravil
);
CREATE INDEX IF NOT EXISTS ppq_status_idx ON panel_publish_queue (status, created_at);
CREATE INDEX IF NOT EXISTS ppq_live_idx   ON panel_publish_queue (result_message_id, id DESC)
    WHERE status = 'done' AND result_message_id IS NOT NULL;
```

Význam akcí:

| `action` | `message_id` | co bot udělá |
|----------|--------------|--------------|
| `publish` | NULL | pošle novou zprávu, vrátí `result_message_id` |
| `publish` | vyplněné | edituje tu zprávu (idempotentní re-publish) |
| `update` | **povinné** | edituje živou zprávu; bez `message_id` → `failed` |
| `unpublish` | **povinné** | smaže zprávu; už smazaná = úspěch |

- **Bot:** každých ~10 s načte `pending` (FIFO podle `id`, dávka 10), zvaliduje
  payload, provede a zapíše `status` + `processed_at` + `result_message_id`
  nebo `error`. `processed_at` se plní i při selhání — **žádný řádek se
  neopakuje donekonečna**. Oprava = web vloží NOVÝ řádek.
- Řádky se nemažou, tabulka je zároveň audit toho, co bylo publikováno.
- Při startu bot načte nejnovější `done` řádek pro každou `result_message_id`
  (kromě `unpublish`) a z jeho payloadu **znovu zaregistruje persistent view** —
  tlačítka fungují i po restartu.
- **Web smí:** INSERT (`channel_id`, `message_id`, `payload`, `action`,
  `requested_by`). Sloupce `status`, `processed_at`, `error`,
  `result_message_id` patří výhradně botovi.

### 5.1 Schéma `payload` (podle tohohle se staví editor)

```jsonc
{
  "panel_id": "hry-2026",       // POVINNÉ. ^[a-z0-9][a-z0-9_-]{0,39}$
                                // Stabilní ID panelu — je součástí custom_id
                                // tlačítek. Změna = staré komponenty přestanou
                                // fungovat. Nikdy ho needituj u živého panelu.

  "content": "prostý text",     // volitelné, max 2000 znaků

  "embed": {                    // volitelné, ale musí být buď embed, nebo content
    "title": "Nadpis",                       // max 256
    "description": "Popis s **markdownem**", // max 4096
    "url": "https://…",                      // jen http/https
    "color": 5793266,                        // int 0–16777215 NEBO "#5865F2"
    "timestamp": "2026-07-28T10:00:00Z",     // ISO 8601
    "author":    {"name": "…",               // max 256
                  "url": "https://…",
                  "icon_url": "https://…"},
    "footer":    {"text": "…",               // max 2048
                  "icon_url": "https://…"},
    "image":     "https://…",                // nebo {"url": "https://…"}
    "thumbnail": "https://…",                // nebo {"url": "https://…"}
    "fields": [                              // max 25 polí
      {"name": "Nadpis pole",                // max 256, povinné
       "value": "Text pole",                 // max 1024, povinné
       "inline": false}
    ]
  },

  "components": [               // volitelné, max 5 řádků
    {                           // ŘÁDEK TLAČÍTEK: 1–5 tlačítek
      "type": "buttons",
      "buttons": [
        {                       // role tlačítko (přepínač)
          "key": "unlock",                   // POVINNÉ, ^[a-z0-9][a-z0-9_-]{0,39}$
                                             // unikátní v rámci panelu
          "action": "toggle_role",           // zatím jediná akce tlačítka
          "role_id": 895558055767457822,     // int nebo string s číslicemi
          "label": "Odemknout 18+",          // max 80; label NEBO emoji povinné
          "emoji": "🔞",                      // unicode nebo "<:name:id>"
          "style": "success"                 // primary|secondary|success|danger
        },
        {                       // odkazové tlačítko — bez key, bez interakce
          "label": "Mapa VŠB",
          "emoji": "🗺️",
          "url": "https://mapy.vsb.cz/maps/"
        }
      ]
    },
    {                           // ŘÁDEK SE SELECTEM: přesně jeden select na řádek
      "type": "select",
      "key": "fakulta",                      // POVINNÉ, unikátní v panelu
      "action": "set_roles",                 // zatím jediná akce selectu
      "placeholder": "Vyber fakultu…",       // max 150
      "min_values": 0,                       // 0–počet voleb
      "max_values": 1,                       // 1–počet voleb, ≥ min_values
      "options": [                           // 1–25 voleb
        {"label": "EKF",                     // max 100, povinné
         "role_id": 787052684821528636,      // povinné, v rámci selectu unikátní
         "emoji": "<:ekf:888178929691660298>",
         "description": "Ekonomická fakulta",// max 100
         "default": false}
      ]
    }
  ]
}
```

Ověřované limity (odmítnutí = `status='failed'`, `error` = seznam problémů
česky, žádný pád a žádné volání Discordu):

- embed: nadpis 256, popis 4096, 25 polí, název pole 256, hodnota pole 1024,
  patička 2048, autor 256, **součet všech textů 6000**;
- URL smí být jen `http://` nebo `https://` (chrání proti `javascript:`);
- komponenty: max **5 řádků**, řádek = **max 5 tlačítek NEBO 1 select**,
  select má 1–25 voleb, `min_values ≤ max_values ≤ počet voleb`;
- `key` musí být unikátní napříč celým panelem, `role_id` se v jednom selectu
  nesmí opakovat;
- `custom_id` vzniká jako `vsb:web:<panel_id>:<key>` a musí se vejít do 100
  znaků (proto limit 40 + 40).

### 5.2 Jak fungují persistent views

Interaktivní komponenty používají `custom_id` ve tvaru
**`vsb:web:<panel_id>:<key>`** — čtyři segmenty, žádné `message_id`. Důsledky:

- view přežije restart bota (bot ji při startu znovu zaregistruje z payloadu
  posledního `done` řádku), přežije edit i re-publish zprávy;
- čtyři segmenty se nemohou srazit s ručně psanými panely ve `vsb_panels_cog`
  (`vsb:<panel>:<row>`, tři segmenty) ani s jejich tlačítky (`vsbb:…`);
- přidělování rolí jde přes **stejný** `_apply_role_diff` jako fakultní panely,
  včetně kontroly „role je výš než bot" a efemérního potvrzení uživateli;
- tlačítko `toggle_role` roli přepíná (má → odebrat, nemá → přidat), select
  `set_roles` nastaví přesně vybranou množinu ze svých voleb (odznačení =
  odebrání role).

Odkazová tlačítka `custom_id` nemají, takže view zůstává persistentní i s nimi.

## 6. Proměnné v textech (`{user}`, `{server}`, …)

Do téhle verze bot proměnné **nedosazoval** — na Discord odešel doslovný text
`{user}`. Od teď je dosazuje jedno místo (`bot/utils/variables.py`) a platí to
pro panely, uvítací a rozlučkové zprávy, odpovědi na klíčová slova i plánované
zprávy.

| token | co dosadí | kde má hodnotu |
|-------|-----------|----------------|
| `{user}` | zmínka na člověka (`<@id>`) | uvítání, rozloučení, odpověď na klíčové slovo |
| `{server}` | název serveru | všude |
| `{počet_členů}` | počet členů serveru, s oddělenými tisíci | všude |
| `{role}` | role, o kterou v daném místě jde | popisky tlačítek a voleb panelu; uvítání, rozloučení a odpověď na klíčové slovo (viz níž) |

Tři pravidla, na kterých web staví náhled:

1. **Neznámá proměnná zůstává doslova.** `{tohle_neznám}` projde beze změny a
   bez výjimky. Totéž platí pro proměnnou, která v daném kontextu nemá hodnotu:
   panel je hromadná zpráva bez adresáta, takže `{user}` v panelu zůstane
   viditelně nedosazený — a je hned jasné, že tam nepatří.
2. **`{{` a `}}` jsou literální `{` a `}`.** Bez toho by nešlo napsat ukázku
   JSONu ani vysvětlit, jak se proměnné píšou.
3. **Dosazuje se AŽ po validaci** a výsledek se ořezává na limity Discordu.
   Kdyby se dosazovalo dřív, počítal by se limit nadpisu z osmi znaků
   „{server}“ místo z názvu serveru a zprávu by odmítl až Discord.

Detaily: jméno proměnné se porovnává bez ohledu na velikost písmen, mezery
uvnitř závorek a diakritiku, takže `{počet_členů}`, `{Počet_Členů}`
i `{pocet_clenu}` jsou totéž. Dosazuje se do `content` a do všech **textů**
embedu (nadpis, popis, jméno autora, patička, názvy i hodnoty polí) a do
popisků komponent; **do adres se nedosazuje** — proměnná uvnitř URL by z ní
udělala neplatnou adresu a Discord by odmítl celý embed.

### `{role}` — co znamená a odkud se bere

`{role}` znamená **„role, o kterou v daném místě jde"** a má právě dva zdroje:

1. **U komponenty panelu** roli, kterou to tlačítko nebo ta volba **uděluje**
   (`components[].buttons[].role_id`, `options[].role_id`). Dosazuje se do
   popisku (`label`) a u volby i do `description`, takže „Chci {role}" na dvou
   tlačítkách dá dvě různá tlačítka. Tohle je jednoznačné: komponenta má právě
   jednu roli.
2. **U zprávy adresované konkrétnímu člověku** (uvítání, rozloučení, odpověď
   na klíčové slovo) jeho **nejvyšší skutečnou roli** — tedy tu nejvýš
   postavenou kromě `@everyone`. „Ověřený student", ne „@everyone".

Dosazuje se **název role jako obyčejný text**, ne zmínka `<@&id>`. Důvod je
praktický: tatáž hodnota jde i do popisku tlačítka, kde Discord zmínku
nevykreslí, a dvojí tvar téže proměnné by byl horší než jednotný text. (Ukázková
hodnota v náhledu je proto `Ověřený student`, ne `@Ověřený student`.)

Kde ani jeden zdroj neplatí, **token zůstane doslova** — podle pravidla 1 výš.
Konkrétně:

- ve **společném textu panelu** (`content`, embed): panel uděluje rolí víc a
  vybrat z nich jednu by byla lež;
- u **plánované zprávy**: nemá adresáta ani komponenty;
- u **nováčka, který má zatím jen `@everyone`**;
- u **role, kterou guilda nezná** (smazaná mezi uložením a publikací panelu).

Prázdný řetězec se nedosazuje nikdy: „Vítej mezi " bez konce věty je horší než
viditelné „Vítej mezi {role}", protože na první pohled nevypadá jako chyba.

## 7. `scheduled_messages` — plánované a opakované zprávy

```sql
CREATE TABLE IF NOT EXISTS scheduled_messages (
    id            BIGSERIAL PRIMARY KEY,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    name          text NOT NULL,             -- lidský název pro seznam ve webu
    channel_id    BIGINT NOT NULL,
    payload       jsonb NOT NULL DEFAULT '{}',   -- §5.1 bez `components`
    schedule_kind text NOT NULL DEFAULT 'once'
                  CHECK (schedule_kind IN ('once','cron','interval')),
    run_at        timestamptz,               -- jen pro 'once'
    cron_expr     text,                      -- jen pro 'cron'
    interval_min  int,                       -- jen pro 'interval'
    enabled       boolean NOT NULL DEFAULT false,
    last_run_at   timestamptz,
    next_run_at   timestamptz,               -- NULL = „přepočítej“
    last_error    text,                      -- česky, k zobrazení u řádku
    run_count     int NOT NULL DEFAULT 0,
    created_by    BIGINT                     -- discord id admina z webu
);
CREATE INDEX IF NOT EXISTS sched_msg_due_idx
    ON scheduled_messages (next_run_at) WHERE enabled;
CREATE INDEX IF NOT EXISTS sched_msg_updated_idx
    ON scheduled_messages (updated_at DESC);
```

Rozdělení vlastnictví:

- **Web smí** INSERT / UPDATE / DELETE nad `name`, `channel_id`, `payload`,
  `schedule_kind`, `run_at`, `cron_expr`, `interval_min`, `enabled`,
  `created_by`, `updated_at`.
- **Bot vlastní** `next_run_at`, `last_run_at`, `run_count`, `last_error` a smí
  jako jediný nastavit `enabled = false` (po odeslání jednorázové zprávy nebo
  u neproveditelného plánu).
- **Když web změní cokoli z plánu, nastaví `next_run_at = NULL`.** To je jediný
  signál „přepočítej“, který mezi webem a botem existuje; bot ho při nejbližším
  průchodu dopočítá. Bez toho by úprava cronu neměla efekt až do dalšího běhu.

Smyčka bota (~30 s):

1. Načte zapnuté řádky, které jsou splatné (`next_run_at <= now()`) nebo
   nespočítané (`next_run_at IS NULL`).
2. Řádek s `next_run_at IS NULL` se **jen naplánuje, v tomtéž průchodu se
   neodešle** — uložení plánu ve webu nesmí být zároveň odeslání. (Výjimka:
   jednorázová zpráva, jejíž čas už uplynul a je v toleranci, odejde hned.)
3. Splatný řádek se odešle, doplní se `last_run_at`, `run_count` a nový
   `next_run_at`. `once` se po odeslání vypne.

Politika selhání (žádný řádek se neopakuje donekonečna):

| situace | co bot udělá |
|---------|--------------|
| vadný payload | `last_error` + `enabled = false` (sám se neopraví) |
| neplatný cron / nemožný termín (31. února) | `last_error` + `enabled = false` |
| jednorázová zpráva propásla termín o víc než 24 h | `last_error` + `enabled = false` |
| kanál neexistuje nebo do něj bot nevidí | `last_error`, `next_run_at` na další termín, plán běží dál |
| Discord odmítl (výpadek, oprávnění) | totéž — zkusí se v dalším termínu |

### 7.1 Cron: co parser umí

Pět polí oddělených mezerami: `minuta hodina den měsíc den_v_týdnu`.

| zápis | význam |
|-------|--------|
| `*` | cokoli |
| `5` | konkrétní hodnota |
| `1,5,9` | seznam |
| `1-5` | rozsah |
| `*/15` | krok přes celý rozsah |
| `0-30/10` | krok v rozsahu |

Rozsahy: minuta 0–59, hodina 0–23, den 1–31, měsíc 1–12, den v týdnu 0–6
(neděle je 0, `7` se přijímá jako synonymum).

**Neumí** jména (`MON`, `JAN`), `@daily`, `L`, `W`, `#`, vteřiny ani roky.
Neplatný výraz vrátí českou větu, která pojmenuje pole („Pole „hodina“:
hodnoty musí být mezi 0 a 23.“) — web ji ukáže u pole, bot podle ní plán vypne.

Dvě sémantiky, na kterých záleží:

- **Čas je lokální (Europe/Prague).** „Každý den v 9:00“ znamená devět ráno
  v Ostravě. Do databáze se ukládá `timestamptz`, tedy správný okamžik.
- **Den v měsíci a den v týdnu se SJEDNOCUJÍ**, když jsou omezené oba —
  `0 0 13 * 5` znamená „třináctého a k tomu každý pátek“, ne „pátek
  třináctého“. Je to překvapivé, ale dělá to tak cron všude jinde.

Interval: minimálně 5 minut, maximálně 31 dní. Zmeškané časy se **přeskakují** —
po čtyřhodinovém výpadku dorazí jedna další zpráva, ne dvacet čtyři.

## 8. Rank karta

Rank kartu bot **už umí** a nic se na ní nemění: `/level rank`, `/level me`
a prefixové `!rank` / `!levels` vykreslují PNG (avatar v kroužku, jméno, level,
pořadí, ukazatel postupu) v `bot/cogs/leveling_cog.py` přes Pillow, které je
v `requirements.txt` a v produkčním image (`python:3.11-slim` + `fonts-dejavu-core`).
Když Pillow nebo vykreslení selže, cog pošle textovou variantu s unicode
ukazatelem — `render_bar()` v `leveling_queries.py`. Web tedy o rank kartě nic
nekonfiguruje a nic nezobrazuje; je to funkce Discordu, ne administrace.

## 9. `support_ticket_messages` — přepis ticketů (od 29. 7. 2026)

```sql
support_tickets(id, guild_id, channel_id, thread_id, opener_id, subject,
                state, claimed_by, created_at, closed_at, closed_by)

support_ticket_messages(id, ticket_id, author_id, kind, content, at)
```

Do 29. 7. 2026 byla druhá tabulka navzdory jménu jen audit: čtyři řádky na
ticket (`open`, `claim`, `close`, `reopen`) a nic víc. Ticket cog teď má
`on_message` listener, takže se ukládá i to, co si člen s týmem doopravdy
napsal, a web může ticket zobrazit celý.

### 9.1 Co se ukládá a co ne

| Ukládá se | Neukládá se |
|---|---|
| text zprávy | obsah souborů (příloha se nestahuje) |
| id autora (`author_id`) | editace zpráv |
| čas (`at`) | reakce |
| u příloh **název a odkaz** | smazání zprávy |

Přílohy jdou do **téže řádky** jako text zprávy, formátem
`[příloha] název — odkaz` pod textem. Vlastní `kind='attachment'` schválně
není: příloha bez věty, která k ní patří, nedává smysl, a dvě řádky se stejným
autorem a časem by web musel zase slepovat do jedné bubliny.

**Odkazy na přílohy jsou podepsané a expirují.** Discord od roku 2024 přidává
do CDN adres `?ex=&is=&hm=` a po zhruba 24 hodinách je odmítá. Ukládá se celá
adresa, protože bez podpisu nefunguje vůbec — web u ní ale musí říct, že
starší odkaz nemusí otevřít nic, jinak to vypadá jako jeho chyba.

Ořez: 2000 znaků, stejný strop, jaký `add_message` používal u `open` od
začátku. Nově je z ořezu poznat, že proběhl — obsah končí `… [zkráceno]`.
Ořezává se přednostně text, ne seznam příloh.

### 9.2 Druhy záznamů (`kind`)

| `kind` | Kdo ho píše | Co v `content` |
|---|---|---|
| `open` | zakladatel | `[kategorie] předmět` + popis z formuláře |
| `message` | zakladatel nebo tým | text zprávy + řádky s přílohami |
| `claim` / `close` / `reopen` | tým | pevná anglická značka, ne text ke čtení |
| `notice` | bot | znění upozornění o archivaci (viz §9.3) |
| `purged` | bot (`author_id = 0`) | náhrobek po retenci (viz §9.4) |

Web musí `message` a `open` kreslit jako bubliny s textem, zbytek jako
služební události. `author_id = 0` znamená bota, ne uživatele s id nula.

### 9.3 Členové o archivaci vědí dopředu

Ukládat lidem soukromý rozhovor s moderátorem a neříct jim to je za čarou, i
když jde „jen“ o support. Věta je proto na třech místech:

1. **v panelu**, kde se ticket zakládá — odrážka v „Dobré vědět“, tedy dřív,
   než kdo klikne;
2. **v zakládacím embedu ticketu** — pole „🔒 Než začneš psát“ v prvním
   příspěvku vlákna, i s délkou retence;
3. **jednorázovou zprávou do už otevřených vláken**, která vznikla dřív, než
   se archivace zapnula.

Bod 3 je idempotentní přes databázi, ne přes příznak v paměti: po odeslání
vznikne řádek `kind='notice'` a výběr vláken k obeslání se ptá
`NOT EXISTS (… kind='notice')`. Restart bota tedy nepošle hlášku podruhé.
Pořadí „nejdřív pošli, pak zapiš“ je zvolené schválně — když selže zápis,
upozornění se zopakuje, což je lepší chyba než upozornění, které nedorazí.

### 9.4 Retence: 90 dní od zavření

Konverzace v ticketu jsou osobní údaje — student popisuje svůj problém,
občas i se snímkem vlastního rozvrhu. Denní úklid (`purge_loop`, 24 h) proto
maže **obsah** přepisu u ticketů zavřených před více než `retention_days`.
Metadata ticketu (kdo, kdy, předmět, stav, kdo zavřel) zůstávají — statistiky
a historie se tím neztratí.

**Proč 90 dní:** zavřený ticket se v praxi otevírá znovu do pár týdnů
(odvolání proti banu, „to samé se mi děje zas“), po čtvrtletí prakticky
nikdy. Zároveň je to dost krátko na to, aby na serveru neležel rok starý
soukromý rozhovor, který k ničemu neslouží.

Po úklidu zbyde u ticketu **jeden řádek `kind='purged'`**. Bez něj by smazaný
přepis vypadal úplně stejně jako ticket z doby, kdy se ještě nearchivovalo —
a web by musel obě situace popsat jednou, tedy nutně nepřesnou větou.
Opakované spuštění je bezpečné: řádky `purged` se nikdy nemažou a nikdy
nevznikají podruhé.

### 9.5 Sekce `tickets` v `bot_config` (§3)

```json
{
  "archive_messages": true,
  "retention_days": 90,
  "purge_enabled": true
}
```

- `archive_messages` — vypínač celé archivace. Když je `false`, `on_message`
  nic nezapisuje; upozornění ve vlákně zůstává, což nikomu neublíží.
- `retention_days` — 1 až 3650, mimo rozsah se ořízne, nesmysl spadne na 90.
  Hodnota se propisuje do textu upozornění, aby vlákno neříkalo něco jiného,
  než co bot dělá.
- `purge_enabled` — úklid se dá vypnout zvlášť (ladění), aniž by se přestalo
  archivovat.

Sekci registruje ticket cog přes `register_defaults("tickets", …)`, takže je
plnohodnotný overlay klíč s deep-merge a zrcadlí se do `effective.tickets`.

### 9.6 Výkon: `on_message` běží na každé zprávě

Na tříapůltisícovém serveru je „je tohle ticket?“ dotaz, který padne
statisíckrát denně. Nesmí to být SELECT. Cog proto drží v paměti mapu
`thread_id -> ticket_id` všech **nezavřených** ticketů:

- plní se při `cog_load` (a znovu při `on_ready`, kdyby při startu ještě
  neběžel databázový pool),
- doplňuje se při založení ticketu (**před** prvním `send`, aby se neztratila
  zpráva napsaná hned po otevření vlákna) a při znovuotevření,
- vyhazuje se při zavření a při smazání vlákna.

Listener tedy neudělá ani jeden SELECT; jediné I/O je INSERT, a to až ve
chvíli, kdy je jisté, že jde o ticket a že je co uložit. Zavřené tickety
v mapě nejsou schválně — vlákno je archivované a zamčené, nikdo do něj
nenapíše. Selhání zápisu se jen zaloguje (`debug`), nikdy nebublá ven:
`on_message` ostatních cogů běží nezávisle, ale výjimka odsud by se objevila
v logu při každém řádku, který kdo v ticketu napíše.

Rozpoznání ticketu jde **výhradně podle `thread_id`**, nikdy podle názvu
vlákna — název si smí kdokoli s právem spravovat vlákna přejmenovat.

### 9.7 Co web musí unést

- Ticket **založený před nasazením** archivace nemá a nikdy mít nebude žádný
  řádek `message`. Zpětně to dopočítat nejde. Web to musí říct větou
  („archivace běží od …“), ne prázdným oknem.
- Ticket s řádkem `purged` má říct, že přepis smazala retence.
- Obsah zpráv je text od uživatelů. React ho escapuje sám; vkládání syrového
  HTML (`dangerously…InnerHTML`) se na něj nesmí použít, ani na odkazy
  z příloh.

## 10. Re-verifikační kampaň (od 2. 8. 2026)

Roční kampaň, která odebírá ověření a vyzývá lidi, aby se ověřili znovu. Do
srpna 2026 žil celý její stav v JSON souborech uvnitř kontejneru, který nemá
mountnutý `/app/data` — první update přes Watchtower by zálohy rolí 2 939 lidí
tiše zahodil. Proto je stav v databázi a proto ho vidí i web.

**Web tyhle tabulky jen ČTE.** Kampaň smí ovládat jen staff přes Discord
(`/auth campaign`), protože jde o jedinou operaci bota, která naráz sáhne na
tisíce lidí, a mít pro ni dvě ovládací místa je způsob, jak ji spustit omylem.

### `reverification_backups` — co komu bylo odebráno

| sloupec | typ | význam |
|---|---|---|
| `discord_id` | BIGINT PK | uživatel |
| `role_ids` | BIGINT[] | odebrané role |
| `campaign` | TEXT | označení kampaně, `YYYY-MM` |
| `removed_at` | timestamptz | kdy se odebralo |
| `restored_at` | timestamptz | NULL = pořád čeká na vrácení |
| `restored_via` | TEXT | `sso` \| `claim` \| `staff` |

Řádky s `restored_at IS NULL` jsou lidé, kteří pořád nemají své role zpět.
Pro web je to nejužitečnější číslo z celé kampaně.

### `reverification_state` — stav běhu (jediný řádek, `id = 1`)

`campaign`, `in_progress`, `queue` (BIGINT[] zbývajících), `total`,
`processed`, `started_at`, `finished_at`, a od 2. 8. sloupce vln:
`wave_index`, `wave_remaining`, `wave_started_at`, `paused`.

Kampaň jede po vlnách: první je pilotní (50 lidí) a po ní se `paused` samo
přepne na `true` — čeká se na lidské potvrzení. Web má tenhle stav zobrazit
výrazně, protože „pozastaveno" znamená, že se čeká na člověka.

### `reverification_notices` — komu výzva došla

PK `(discord_id, campaign)`, sloupce `method` (`dm` \| `unreachable`), `error`,
`attempts`, `notified_at`. `method <> 'dm'` jsou lidé, které se nepodařilo
zastihnout — v srpnu 2026 jich bylo 1 123 z 3 298.

### `reverification_optouts` — kdo místo ověření zvolil Host/Absolvent

PK `(discord_id, campaign)`, sloupec `role` (`host` \| `absolvent`).

## 11. `bot_incidents` — opakované chyby

`EmbedLogger.log_error` označuje každou chybu jako CRITICAL, takže upozorňovat
na jednotlivé chyby nedává smysl. Incident vzniká až při **opakování** téhož
otisku (výchozí práh 5× za 10 minut, pak hodina ticha).

| sloupec | typ | význam |
|---|---|---|
| `fingerprint` | TEXT PK | md5 z (služba, typ výjimky, normalizovaná zpráva), 12 znaků |
| `service`, `error_type`, `message`, `context` | TEXT | co se stalo |
| `occurrences` | INTEGER | kolikrát celkem |
| `alerts` | INTEGER | kolikrát se upozorňovalo |
| `status` | TEXT | `open` \| `ack` \| `closed` |
| `first_seen`, `last_seen` | timestamptz | |

Otisk je md5, **ne** `hash()` — vestavěný hash je mezi procesy náhodný
(PYTHONHASHSEED), takže by stejná chyba měla po každém restartu jiné ID.
Stejné `fingerprint` se objevuje i jako „Error ID" v Discord embedu, takže
podle něj jde dohledat konkrétní incident.

Web smí `status` **zapisovat** (odbavení incidentu z administrace) — jako
jediné pole v této tabulce. Zbytek vlastní bot. Když se uzavřený incident
znovu objeví, bot ho sám vrátí na `open`.

## Pořadí nasazení

1. Bot s migrací + zápisy (tabulky vzniknou při startu bota).
2. Web čte/zapisuje podle kontraktu — stránky musí unést i stav „tabulka ještě
   neexistuje" (bot ještě nezmigroval): `undefined_table` → poctivá hláška,
   ne pád.

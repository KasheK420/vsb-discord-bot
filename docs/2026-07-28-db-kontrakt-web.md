# Kontrakt bot ↔ web: sdílené tabulky (2026-07-28)

Bot vlastní schéma `public` a všech pět tabulek níže — **vytváří je jeho
migrační krok při startu** (stejně jako ostatní tabulky). Web do nich smí
zapisovat jen tam, kde to kontrakt výslovně říká. Cíl: logy, moderační fronta,
konfigurace, čítače varování a publikace panelů přestanou žít jen v paměti/na
Discordu a web je může číst a obsluhovat.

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

## Pořadí nasazení

1. Bot s migrací + zápisy (tabulky vzniknou při startu bota).
2. Web čte/zapisuje podle kontraktu — stránky musí unést i stav „tabulka ještě
   neexistuje" (bot ještě nezmigroval): `undefined_table` → poctivá hláška,
   ne pád.

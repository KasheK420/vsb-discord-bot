# Kontrakt bot ↔ web: sdílené tabulky (2026-07-28)

Bot vlastní schéma `public` a všechny čtyři tabulky níže — **vytváří je jeho
migrační krok při startu** (stejně jako ostatní tabulky). Web do nich smí
zapisovat jen tam, kde to kontrakt výslovně říká. Cíl: logy, moderační fronta,
konfigurace a čítače varování přestanou žít jen v paměti/na Discordu a web
je může číst a obsluhovat.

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

## Pořadí nasazení

1. Bot s migrací + zápisy (tabulky vzniknou při startu bota).
2. Web čte/zapisuje podle kontraktu — stránky musí unést i stav „tabulka ještě
   neexistuje" (bot ještě nezmigroval): `undefined_table` → poctivá hláška,
   ne pád.

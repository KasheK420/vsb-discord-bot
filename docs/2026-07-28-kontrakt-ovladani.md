# Kontrakt: ovládání bota z webu (2026-07-28)

Doplněk k `2026-07-28-db-kontrakt-web.md`. Web dosud botem jen **koukal** —
každá moderační akce odkazovala na slash příkaz na Discordu. Tenhle dokument
zavádí jedinou cestu, kterou smí web botovi něco **uložit**.

## Proč fronta v databázi, a ne HTTP volání

Bot má webserver, takže by web mohl volat přímo. Fronta je ale lepší ze tří
důvodů: přežije restart bota (akce se neztratí, jen počká), je sama o sobě
auditem (kdo, co, kdy, s jakým výsledkem) a nevyžaduje sdílené tajemství mezi
dvěma kontejnery. Cena je latence — tu řeší „šťouch" níže.

## `bot_actions`

```sql
CREATE TABLE IF NOT EXISTS bot_actions (
    id           BIGSERIAL PRIMARY KEY,
    created_at   timestamptz NOT NULL DEFAULT now(),
    requested_by BIGINT NOT NULL,            -- discord id admina/moderátora z webu
    kind         text   NOT NULL,            -- viz katalog níž
    target_id    BIGINT,                     -- uživatel/kanál/zpráva, podle druhu
    payload      jsonb  NOT NULL DEFAULT '{}',
    reason       text   NOT NULL,            -- povinné, jde i do Discord auditu
    status       text   NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending','done','failed','refused')),
    started_at   timestamptz,
    finished_at  timestamptz,
    error        text,
    result       jsonb NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS bot_actions_pending_idx
    ON bot_actions (created_at) WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS bot_actions_target_idx ON bot_actions (target_id, created_at DESC);
```

`refused` ≠ `failed`: *refused* znamená „bot to odmítl provést" (nemá práva,
cíl má vyšší roli, akce by porušila pravidlo) — je to platná odpověď, ne porucha.
*failed* je neočekávaná chyba. V UI se liší tónem: refused jantarově s důvodem,
failed červeně.

## Katalog druhů

| `kind` | `target_id` | `payload` | co bot udělá |
|---|---|---|---|
| `timeout` | uživatel | `{minutes:int}` | umlčí na N minut (max 40320 = 28 dní) |
| `untimeout` | uživatel | `{}` | zruší umlčení |
| `kick` | uživatel | `{}` | vyhodí ze serveru |
| `ban` | uživatel | `{delete_days:0..7}` | zabanuje |
| `unban` | uživatel | `{}` | odbanuje |
| `role_add` | uživatel | `{role_id:"…"}` | přidá roli |
| `role_remove` | uživatel | `{role_id:"…"}` | odebere roli |
| `message_delete` | zpráva | `{channel_id:"…"}` | smaže zprávu |
| `warning_reset` | uživatel | `{}` | vynuluje eskalační čítač (`user_warning_state`) |
| `honeypot_reset` | uživatel | `{}` | vynuluje počítadlo pastí |
| `ip_ban` | — | `{ip:"…", hours:int\|null, note:"…"}` | přidá IP pravidlo (vč. propsání do Cloudflare) |
| `ip_unban` | — | `{ip:"…"}` | zruší IP pravidlo |
| `reload_config` | — | `{}` | přenačte `bot_config` hned, nečeká na 60s cyklus |
| `resync_panels` | — | `{}` | znovu zaregistruje persistent views panelů |

Neznámý `kind` → `refused` s vysvětlením. Bot **nikdy** nespadne na obsahu řádku.

## Pravidla, která bot vymáhá sám (web na ně nesmí spoléhat)

1. **Hierarchie rolí.** Cíl s rolí vyšší nebo rovnou botově → `refused`
   („Má na Discordu vyšší roli než bot").
2. **Nikdy na sebe ani na bota.** `requested_by == target_id` → `refused`.
3. **Zkušební režim** (`dry_run` v konfiguraci) → akce se **neprovede**,
   zapíše se `refused` s poznámkou, že běží zkušební režim. Tichý úspěch by
   byl horší než odmítnutí.
4. **Meze payloadu** se ořezávají, ne odmítají: `minutes` 1–40320,
   `delete_days` 0–7, `hours` 1–8760.
5. **Důvod je povinný** a jde do Discord audit logu ve tvaru
   `web: <důvod> (<jméno žadatele>)`, aby bylo i na Discordu vidět, že zásah
   přišel z webu a od koho.
6. **Idempotence:** `unban` už odbanovaného, `untimeout` neumlčeného,
   `role_remove` role, kterou cíl nemá → `done` s `result.noop = true`.
   Opakovaný pokus nesmí skončit chybou.

## Zpracování

Smyčka **každých 5 s** vybere nejstarší `pending` (dávka max 10, FIFO),
nastaví `started_at`, provede, zapíše `finished_at` + `status` (+ `error`
nebo `result`). `finished_at` se plní **i při selhání** — žádné nekonečné
opakování; oprava = nový řádek. Řádky se nemažou (audit), úklid po 180 dnech.

Po startu bot dokončí `pending` řádky starší 10 minut jako `failed`
(„bot byl mimo provoz"), aby se den staré bany neprováděly zpětně.

## Šťouch — `POST /internal/nudge`

Aby moderátor nečekal 5 vteřin, vystavuje bot na svém interním webserveru:

```
POST /internal/nudge
Authorization: Bearer <BOT_INTERNAL_TOKEN>
{"co": "actions" | "panels" | "config"}
→ 202 {"ok": true}
```

- Poslouchá **jen na docker síti**, nikdy přes proxy (žádný veřejný hostname).
- Token je sdílené tajemství v env obou kontejnerů (`BOT_INTERNAL_TOKEN`).
  Chybí-li v botovi, endpoint se nezaregistruje vůbec.
- Šťouch jen **probudí** smyčku. Nenese data a nesmí být jediná cesta:
  když selže (bot restartuje, síť), web to ignoruje a řádek vyzvedne
  pravidelný cyklus. Web na odpověď šťouchu nikdy nečeká déle než 1 s.

## Co smí web

- **INSERT** do `bot_actions` (`requested_by`, `kind`, `target_id`, `payload`,
  `reason`). Nic víc — `status`, časy, `error` a `result` patří botovi.
- **SELECT** pro zobrazení stavu a historie zásahů.
- Autorizace na straně webu: `timeout`/`untimeout`/`warning_reset`/
  `honeypot_reset`/`message_delete`/`ip_ban`/`ip_unban` = **moderátor**;
  `kick`/`ban`/`unban`/`role_add`/`role_remove`/`reload_config`/
  `resync_panels` = **admin**. Bot si hierarchii hlídá tak jako tak.

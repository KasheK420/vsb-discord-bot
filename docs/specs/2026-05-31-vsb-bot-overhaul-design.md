# VSB Discord Moderation Bot — Kompletní přepracování (Design)

**Datum:** 2026-05-31
**Autor:** Claude (autonomní engagement, zadal Lukáš Majoros)
**Větev:** `overhaul/2026-05-vsb-bot`
**Stav:** Návrh k implementaci

---

## 0. Shrnutí — co bylo *skutečně* špatně

Majitel hlásil: „všechno je špatně" — SSO nefunguje nikomu, moderace banuje/mutuje náhodné lidi, AI je tupá, point systém k ničemu. Diagnostika (5 paralelních code-explorer agentů + živý průzkum serveru) ukázala **dvě vrstvy problémů**:

### Vrstva A — Infrastruktura (láme víc věcí jedním problémem)
1. **Bot není na Docker síti `db-net`.** Běží na `proxy-net` + `vsb-net`. `shared-postgres` je jen na `db-net` (aliasy `shared-postgres`, `postgres`, IP 172.20.0.2). Bot navíc má `DB_HOST=db` — což **není** platný alias. → Bot fyzicky neumí najít databázi → `socket.gaierror: Temporary failure in name resolution` při **každé** DB operaci. To láme: ekonomiku/XP, perzistenci warningů, **a SSO** (button handler hned volá DB). Tohle je pravděpodobně jednotný root-cause většiny „všechno je špatně".
2. **Běžící image je z 2025-09-01, kontejner naběhl 2025-10-08** → 8 měsíců starý kód. Žádný z commitů „Fixed Auth Service" (×5), „Fixed moderation", „Fixed AI queries" **není nasazený**.
3. **Chybí Watchtower label** (`com.centurylinklabs.watchtower.enable=true`) → CI buildí `kashek420/vsb_bot:PROD`, ale na server se to nikdy automaticky nedostane.
4. **Flaky interní DNS** (Docker embedded resolver 127.0.0.11 → systemd-resolved) — sekundární, primární je bod 1.

### Vrstva B — Kód (desítky konkrétních bugů, viz níže po subsystémech)

**Pořadí oprav podle dopadu:** Infra (A) odblokuje DB → pak SSO + moderace (bezpečnost) → pak AI + points + testy.

---

## 1. Auth / SSO

### Skutečnost o protokolu
VŠB SSO je **CAS v3** (Apereo, namespace `http://www.yale.edu/tp/cas`), **NE OAuth2**. Potvrzeno proti funkční referenční implementaci `py_vsb_gatekeeper`, která stejný flow používá v provozu. OAuth2 hodnoty v `.env` (`OAUTH_CLIENT_ID=discordfei`, secret, `www.vsb.cz/oauth2/*`) jsou **mrtvé legacy** — endpointy vrací 404. CAS server `www.sso.vsb.cz` umí i OIDC (`/oidc/.well-known/openid-configuration` → 200), ale neměníme protokol; ověřená cesta je CAS.

Endpointy (potvrzené):
```
CAS_SERVER_URL   = https://www.sso.vsb.cz
CAS_LOGIN_URL    = https://www.sso.vsb.cz/login
CAS_VALIDATE_URL = https://www.sso.vsb.cz/p3/serviceValidate
SERVICE_URL      = https://sso.vsb-discord.cz/callback   (proxováno Cloudflare → container:80)
```

### Root-cause „nefunguje nikomu"
1. **DB nedostupná** (Vrstva A) — `handle_auth_button` (`auth_service.py:124`) hned volá `user_queries.get_user_by_id` → DB → exception → tlačítko nic neudělá. Pro všechny.
2. **State jen v paměti** — `self.pending_auths` dict (`auth_service.py:87`); při restartu/multi-instance se ztratí. Gatekeeper perzistuje `VerificationState` do DB s `sha256(state:discord_id:secret)`.
3. **`@bot.event on_interaction`** (`auth_service.py:110`) přepisuje ostatní handlery — fragile, koliduje s `onboarding_service` listenerem.
4. **`service` parametr musí být bytově identický** při `/login` i `/p3/serviceValidate` (vč. `?state=`), jinak CAS validace selže.
5. **Type bug** `auth_management_cog.py:183` — `str(member.id)` proti BIGINT sloupci.
6. `service_url` hardcoded (`auth_service.py:84`) — nemá env override.

### Cílový návrh
- **Sjednotit s ověřeným gatekeeper flow:** CAS v3, DB-perzistovaný state s hashem, callback cesty `/callback` i `/auth/callback`, identický `service` string, audit do DB.
- **`CAS_SERVICE_URL` jako env** (default `https://sso.vsb-discord.cz/callback`).
- **`on_interaction` přes `bot.add_listener`**, ne `@bot.event`; jeden centrální dispatcher pro všechny custom_id.
- **Resilience:** pokud DB nedostupná, button odpoví uživateli srozumitelně („dočasný výpadek, zkus za chvíli") místo tichého selhání; health-gating.
- Identita z CAS XML: `cas:user`, `mail`, `givenName`, `sn`, `cn`, `groups`, `eduPersonAffiliation`. Student vs. teacher dle `eduPersonAffiliation`/`groups` (employee/faculty/staff/teacher → teacher). Role assignment dle typu (STUDENT_ROLE_ID / TEACHER_ROLE_ID). Host/Absolvent zůstávají ruční.
- Opravit type bug (int místo str).
- **Externí závislost (nutno ověřit/eskalovat majiteli):** `https://sso.vsb-discord.cz/callback` musí být u VŠB IT zaregistrovaná jako povolená CAS `service` URL, jinak CAS vrátí `INVALID_SERVICE` bez ohledu na náš kód. Ověříme živým requestem; pokud INVALID_SERVICE → blokující úkol na VŠB IT.

---

## 2. Moderace

### Root-cause náhodných banů/mutů (NEJVYŠŠÍ PRIORITA — bezpečnost uživatelů)
1. **Email/telefon regex → false-positive `personal_data_leak` → HIGH severity → timeout/ban.** Email regex matchuje cokoli s `@` (vč. `@everyone`, GitHub handle), phone regex matchuje IP adresy, čísla verzí, indexy, PSČ. `personal_data_leak` je v `severity_mapping.high` → s jedním warningem timeout 1 h. **Toto je hlavní mechanismus trestání nevinných.** (`moderation.json`, `smart_moderation_service.py:~545`)
2. **Žádný confidence threshold u AI moderace.** Slabý model `llama-3.1-8b-instant`; jakýkoli `suspicion_score > 0` (i `excessive_caps`, `emoji_spam`) volá AI a jeho `is_appropriate=False` jde rovnou do trestu bez prahu jistoty. (`smart_moderation_service.py:371-405`, `ai_service.py:606-635`)
3. **`severity_mapping` mismatch** — violations mají suffix `_detected` (`hate_speech_detected`), ale mapping i `extreme_conditions` keys ho nemají → high/extreme přes violations nikdy nematchne, eskalace teče přes nekontrolovaný AI severity string.
4. **`warning_count >= 2` (OR) eskaluje na timeout bez ohledu na severitu** — 2 false-positive warningy → každá další zpráva = timeout. Death-spiral přes `_is_trusted_user` (po 1 warningu už není trusted → moderuje se vše).
5. **`datetime.utcnow()`** (naive) předáván do `member.timeout()` — discord.py chce tz-aware; nekonzistentní chování. (`:823, 1099, 1165`)
6. **Warningy jen in-memory** — restart = reset; žádná perzistence, žádný audit.

### Cílový návrh — přesná, konzervativní, auditovatelná moderace
- **Vrstvený pipeline s jasnými prahy:**
  1. *Hard rules* (pouze jednoznačné: normalizované slury, zakázané přílohy) → akce.
  2. *Heuristiky* (spam/caps/zalgo/flood) → jen rate-limit/varování, **nikdy** ban.
  3. *AI klasifikace* jen jako **doplněk**, vrací `{categories, severity, confidence, reason}`; akce jen při `confidence >= práh` (konfig, default 0.85) **a** odpovídající kategorii.
- **PII detekce přepracovat:** přesné prahy (telefon ≥9 číslic s word-boundary, email mimo Discord mentiony), a PII **nikdy nevede k automatickému banu** — jen smazání + review queue.
- **Human-in-the-loop pro ban/kick:** místo přímé akce → post do staff kanálu s tlačítky Confirm/Dismiss. Auto bez člověka: max smazání + timeout (krátký).
- **Dry-run / shadow mód** (config `mod_dry_run`): jen loguje „co by udělal", nic neprovede. Default zapnuto prvních 48 h po nasazení.
- **Pojistky:** whitelist rolí (admin/mod/staff) striktně před AI; per-user action rate-limit (max 1 punitivní akce / 60 s); konfidence; eskalace AND ne OR; tz-aware časy.
- **Perzistence + audit:** warningy a všechny akce do DB; každá akce embed do mod-log kanálu s důvodem, evidence, a kdo/co rozhodlo (rule vs AI vs human).
- **Konzistentní severity:** jednotné názvy kategorií, validace AI JSON schématu.

---

## 3. AI chat agent

### Root-cause „tupý"
1. **Generický anglický system prompt** bez VŠB kontextu (`ai_service.py:730`). `default_language`/`config` se do promptu nepropaguje (mrtvé proměnné).
2. **Žádná per-user paměť** — kontext = posledních ~5 zpráv z kanálu, ztrácí se mezi turny i při restartu.
3. **Náhodné persony** (pirát/Shakespeare/haiku) na seriózní dotazy — heuristika „serious" je příliš úzká (jen kód/docker/sql).
4. **`smart_reply()` obchází `generate_chat_reply()`** a tvrdě řeže na 1–2 věty (`max_tokens=200`).
5. **Žádný caching, duplicitní system messages, žádný KB grounding** v mention handleru (přitom help-center má správný vzor).

### Cílový návrh
- **Jeden český system prompt s VŠB identitou** (student community VŠB-TUO Ostrava), řízený `DEFAULT_LANGUAGE` (env je `auto` → detekce jazyka vstupu s fallbackem `cs`). Vždy odpovídá jazykem uživatele, default čeština; konzistentní přátelský studentský styl.
- **Per-user konverzační paměť:** `dict[user_id, deque]` (posl. ~10 turnů, TTL 30 min) v paměti + volitelná DB perzistence pro cross-restart. Vkládá se jako `messages`, ne ad-hoc kanálový kontext.
- **Caching pro úsporu tokenů:**
  - *Exact/normalized-match cache* (hash promptu+dotazu, TTL 5–10 min) pro časté dotazy.
  - *KB grounding* — při mention nejdřív `kb.search`, hits → grounded odpověď (méně halucinací, kratší prompt).
  - Groq nemá server-side prompt cache → client-side cache + minimalizace system tokenů (jeden system message, žádné duplicity).
- **Limity na odpovědi:** jednotný `max_tokens` (~350–500), tvrdý strop délky, rate-limit per user, denní strop AI volání (už existuje `ai_calls_today`).
- **Persony** vypnuté v seriózních/informačních kanálech (konfig allow-list zábavných kanálů), default off.
- **Model:** Llama 4 Scout pro chat OK; pro help-center zvážit `llama-3.3-70b-versatile` (přesnost). Hloupost je v promptu, ne modelu.

---

## 4. Point / XP systém

### Root-cause + co je špatně
1. **Award XP padá na DB DNS** (Vrstva A) — `Error awarding message/reaction XP: name resolution`. Každý event = 2 `pool.acquire()` → DNS `db` → fail. Opraví infra fix + guard `if pool is None: return`.
2. **Leveling je mrtvý** — `level` se nikdy nepočítá ani neupdatuje (zůstává 1).
3. **XP vs points chaos** — dvě měny míchané nekonzistentně; casino dává jen points, leaderboard jen xp; `xp_events` mají `delta_xp=0` u casina.
4. **Reaction exploit** — žádný cooldown na reakce; vzájemné reakce farmí body.
5. **Cooldown jen in-memory** — restart resetuje.
6. **Lottery jen in-memory** — restart = ztráta poolu i ticketů (zaplacené body propadnou).
7. **Casino race / double-spend** — RPS/Coinflip/Dice views nemají `_processing` guard; dvojklik = dvojitá sázka (částečně chráněno `FOR UPDATE`, ale stale read mezi kroky).

### Cílový návrh
- **Jasné oddělení:** XP = pasivní metrika aktivity (leveling, leaderboard); Points = herní měna (casino/shop). Nikdy nemíchat v jednom awardu. Definovat křivku levelů (`level = floor(sqrt(xp/K))`) a počítat ji při awardu.
- **Anti-abuse:** cooldown na zprávy i reakce (perzistovaný nebo dostatečně dlouhý in-memory), denní capy, min. délka zprávy pro XP.
- **Atomicita:** všechny změny balance přes `adjust_points` s `FOR UPDATE`; přidat `_processing` guard do všech herních views; idempotence interakcí.
- **Perzistence:** lottery do DB; transakční integrita shop/casino.
- **Transparence:** zdokumentovat RTP her, house edge.

---

## 5. Průřezové — config, logování, testy

- **Config:** přidat chybějící env do `docker-compose.yml` (`VERIFICATION_CHANNEL_ID`, `CAS_SERVICE_URL`, `DB_HOST` fix), validace povinných proměnných při startu (fail-fast s jasnou hláškou).
- **Logování na Discord:** jednotný `EmbedLogger` — strukturované embedy do mod-log/admin-log/auth-log kanálů (úroveň, aktér, akce, důvod, evidence, čas tz-aware). Health stav a chyby do admin kanálu.
- **Testy (požadavek majitele — smoke / e2e / Discord test funkce):**
  - *Unit:* moderace (prahy, žádný false-positive na `@everyone`/IP/index), severity mapping, PII regex, leveling matematika, points atomicita, jazyková detekce.
  - *Smoke:* import všech cogů, config validace, DB connectivita, webserver `/health`.
  - *E2E (mockovaný Discord + CAS):* SSO flow (button→state→callback→role), moderace pipeline (vstup → rozhodnutí, dry-run), AI reply (mock Groq).
  - *Discord test příkazy* (omezené na `TESTER_IDS`): `!selftest` (proběhne smoke + nahlásí stav do kanálu), `!modtest <text>` (ukáže klasifikaci bez akce), `!authtest` (vygeneruje test CAS URL), `!aitest <dotaz>`.

---

## 6. Dekompozice na workstreamy + priority

| # | Workstream | Priorita | Závisí na |
|---|-----------|----------|-----------|
| W0 | **Infra:** db-net + `DB_HOST=shared-postgres`, watchtower label, redeploy pipeline | P0 | — |
| W1 | **Auth/SSO:** CAS sjednocení s gatekeeperem, DB state, listener, env, type bug | P0 | W0 |
| W2 | **Moderace:** prahy, confidence, dry-run, human-in-loop, PII, tz, perzistence | P0 | W0 |
| W3 | **AI:** český prompt, per-user paměť, cache, KB grounding, limity, persony off | P1 | W0 |
| W4 | **Points:** XP/points split, leveling, anti-abuse, atomicita, lottery DB | P1 | W0 |
| W5 | **Config/Logging:** env validace, EmbedLogger sjednocení | P1 | — |
| W6 | **Testy:** unit + smoke + e2e + Discord test příkazy | P1 | W1–W4 |
| W7 | **Review + Security + Deploy + živá verifikace** | P0 | vše |

Každý workstream: malé, izolované jednotky; TDD u logiky s prahy/matematikou; review agentem; runtime self-check.

## 7. Rizika
- **VŠB CAS `service` registrace** — externí závislost, může vyžadovat VŠB IT (eskalace majiteli, pokud INVALID_SERVICE).
- **Změna `db-net` u běžícího prod kontejneru** — krátký výpadek při reconnectu; provést řízeně, ověřit.
- **Token náklady AI** — mitigace cachingem + limity.
- **Subagenti tvrdí „hotovo" bez runtime ověření** — povinný manuální self-check po každé vlně (viz feedback memory).

## 8. Rollout
1. Infra fix (W0) — odblokuje DB, ověřit připojení.
2. Kód na větvi `overhaul/2026-05-vsb-bot`, po workstreamech, s testy + review.
3. Build image, deploy do `:STAGING` nebo přímo `:PROD` s watchtower; **moderace v dry-run** prvních 48 h.
4. Živá verifikace: SSO přihlášení, `!modtest`, AI reply, XP award.
5. Vypnout dry-run po ověření, sledovat mod-log.

---

## 9. Dodatky po spec review (APPROVED WITH CHANGES)

Spec reviewer (subagent) označil 3 nepřekročitelné body + upřesnění. Zapracováno:

### 9.1 Bezpečnost — vyřešeno hned
- Soubor `s` (živý Discord secret aplikace „Prefect", App ID 1418670816224215152) **nikdy nebyl commitnutý** (`git log --all -- s` prázdné). Přidán do `.gitignore` (`/s`, `*.secret`, `secrets*`, `*credentials*`, `.env.local`).
- **AKCE PRO MAJITELE (nemůžu udělat sám):** rotovat tento Discord secret v Developer Portalu — plaintext v pracovním stromě = nutno považovat za kompromitovaný.

### 9.2 CAS service registrace — ověřeno, NENÍ blokující
- Živý request na `p3/serviceValidate` se `service=https://sso.vsb-discord.cz/callback` vrátil **`INVALID_TICKET`** (ne `INVALID_SERVICE`) → VŠB CAS tuto service URL **akceptuje**. W1 je plně opravitelný v kódu, žádná závislost na VŠB IT.

### 9.3 Data migrace + rollback (NOVÝ workstream W0b, P0)
- **Zdroj pravdy o ověření = Discord role + tabulka `users` (4731 řádků).** Ověření uživatelé NEztratí status — nová CAS `state` tabulka je jen pro *probíhající* flow, ne pro historii. Žádný nucený re-verify.
- **Alembic `versions/` je prázdný** → schéma se autogeneruje za běhu proti živé DB. Každá změna modelu (level, lottery, perzistované cooldowny, mod audit, cas_state) se musí otestovat jako autogenerovaná migrace proti **kopii prod dumpu**, ne naživo.
- **XP/points při změnách:** existující hodnoty se **zachovají** (žádný reset); leveling se dopočítá z existujícího XP (lidé prostě dostanou level odpovídající nasbíranému XP). XP/points split: stávající `points` zůstávají herní měnou, `xp` metrikou — žádné přerozdělení.
- **Povinné před deploy:** `pg_dump` záloha DB + zapsat si aktuální image digest pro rollback (pin). Watchtower dočasně pozastavit během migrace.

### 9.4 Raid/anti-spam fast-path (doplněno do W2, P0)
- Oddělený **automatický** mechanismus mimo per-message AI + human-in-loop: detekce join-rate spike, identické zprávy napříč účty, known-bad invite linky → auto timeout/kick + lockdown. Tohle banovat AUTOMATICKY smí (jednoznačný signál), aby oprava „nebanuje nevinné" nevytvořila „nebanuje ani raid".
- **Panic switch** pro adminy (`!lockdown` / `!mod panic`) — okamžité zpřísnění během dry-run okna.

### 9.5 TTL + single-use + AI-limit chování
- CAS `state` i `ticket`: TTL (15 min) + **single-use** (smazat po prvním použití), binding state↔discord_id (hash) — anti-replay/CSRF.
- AI při vyčerpání limitu/cache-miss-rate: **viditelná hláška** uživateli („teď mám moc dotazů, zkus za chvíli"), nikdy tichý fail.

### 9.6 YAGNI trims (odloženo, ne P0/P1)
- DB-perzistovaná AI paměť cross-restart → jen in-memory deque + TTL.
- Z test příkazů P1 jen `!modtest` a `!authtest`; `!selftest`/`!aitest` později.
- AI cache + KB grounding → nice-to-have po českém promptu + limitech (hlavní fix tuposti).

### 9.7 Přesuny mezi workstreamy
- **Fail-fast config/DB validace → do W0** (předpoklad spolehlivého startu).
- **Prahové unit testy (PII, severity, leveling) → do příslušných workstreamů** (skutečné TDD), ne až do koncového W6.

### 9.8 AI cost governance (požadavek majitele — doplněno do W3)
- **Rule-first, AI-second:** rule-based vrstva (regex, délka, normalizace, multi-jazyk slovníky) řeší vše, co umí jednoznačně. AI (Groq) se volá **jen při nejistotě** (rule signál bez jasného verdiktu) — šetří tokeny.
- **Self-throttling rozpočet:** `GroqUsageService` účtuje tokeny z `usage` v každé Groq odpovědi × cena-za-model (tabulka cen per model, konfig), persistuje do DB (`ai_usage` tabulka: ts, model, prompt_tokens, completion_tokens, est_cost_usd, purpose). Měsíční strop `GROQ_MONTHLY_BUDGET_USD` (default 12). Při dosažení ~80 % → varování do admin kanálu; při 100 % → **hard cut-off** AI volání (moderace degraduje na pure-rule-based, chat odpoví „dnes mám vyčerpaný AI rozpočet"). Reset měsíčně.
  - Groq nemá veřejné billing API → účtování je lokální (token×cena). Pokud Groq billing endpoint existuje, doplnit jako cross-check, ne jako zdroj pravdy.
- **Admin příkaz** `!aiusage` (+ slash): tokeny a odhad útraty tento měsíc, rozpad podle modelu a účelu (moderation vs chat vs welcome), zbývající rozpočet, % vyčerpání.
- **Vícejazyčná moderace:** rule-based slovníky CS/SK/EN (min. slury/hard terms), délkové/format heuristiky jazykově agnostické; AI dostává jazykově neutrální instrukci „posuď toxicitu bez ohledu na jazyk".

### Revidované workstreamy
W0 (infra + fail-fast) · **W0b (záloha/migrace/rollback)** · W1 (auth) · W2 (moderace + raid fast-path) · W3 (AI) · W4 (points) · W5 (logging) · W6 (e2e + test příkazy) · W7 (review/security/deploy/verify).

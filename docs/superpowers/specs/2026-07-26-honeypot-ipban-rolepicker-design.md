# Honeypot, IP banlist a náhrada Vrátného — návrh

**Datum:** 2026-07-26
**Stav:** schváleno, k implementaci

Tři nezávislé subsystémy, které spolu nesdílí stav ani kód. Každý se dá nasadit
a vrátit zpět samostatně.

---

## 1. Honeypot — detekce hacknutého účtu

### Problém

Hacknuté Discord účty rozesílají spam automaticky do všech místností, kam
dosáhnou. Než si toho někdo všimne, je server zanesený. Chceme past: veřejnou
místnost úplně nahoře, kterou automatický spam zasáhne mezi prvními, ale kam
žádný člověk nemá důvod psát.

### Místnost

`1530954116191490098` — veřejně přístupná, nahoře v seznamu.

### Varovný embed

Trvalá zpráva na začátku místnosti, česky i anglicky, s výrazným červeným
varováním, že se sem nemá psát. Bot ji při startu zajistí (idempotentně: pokud
už tam jeho embed je, jen ho aktualizuje, nezakládá druhý).

### Eskalace

Čítač prohapšků je **per uživatel, persistentní v DB, bez klouzavého okna**. Do
nástražné místnosti není důvod psát nikdy; kdo tam napsal podruhé po půl roce,
je buď zase kompromitovaný, nebo to zkouší schválně — eskalace sedí v obou
případech.

| Prohapšek | Akce |
|---|---|
| 1. | smazat zprávu → smazat všechny jeho zprávy za posledních 30 min → timeout 24 h → DM s vysvětlením |
| 2. | kick |
| 3. | ban |

### Hledání zpráv k promazání

Discord API neumí „dej mi zprávy uživatele X za posledních 30 minut" — umí jen
číst historii po kanálech. Volíme **průběžný index v paměti**: pro každou
zprávu si držíme `(user_id, channel_id, message_id, timestamp)` s TTL 30 minut.

Promazání je pak okamžité a přesné. Cena: pár tisíc záznamů v paměti. Slepá
skvrna — zprávy poslané před posledním restartem bota — je přijata vědomě, jde
o zanedbatelný případ: aby bot spam vůbec detekoval, musí běžet.

U třetího stupně index nepotřebujeme; `guild.ban(delete_message_seconds=...)`
smaže až 7 dní zpráv napříč serverem nativně.

### Archiv před smazáním

Obsah mazaných zpráv (autor, kanál, čas, text zkrácený na rozumnou délku) jde
před smazáním do mod-log embedu. Bez toho je promaz nevratný a neviditelný;
s ním jde po incidentu rozhodnout, jestli šlo o skutečný hack, nebo o falešný
poplach — a podle toho ladit prahy.

### Imunita

Vyjmuti jsou nositelé admin/mod rolí a všichni boti a webhooky. U imunních se
místo trestu pošle jen informativní hláška do mod-logu.

Není to zdvořilost: Discord technicky nedovolí botovi dát timeout, kick ani ban
uživateli, jehož nejvyšší role je nad botovou. Bez explicitní imunity by pokus
skončil `Forbidden` a zbytečnou výjimkou v error logu.

### Komponenty

- `bot/cogs/honeypot_cog.py` — listener, eskalace, `/honeypot` příkazy
- `bot/services/message_index_service.py` — index message_id s TTL
- `bot/database/queries/honeypot_queries.py` — tabulka `honeypot_offenses`

---

## 2. Auto-ban IP + Cloudflare

### Napojení

`bot/utils/webserver.py` už abuse detekuje: `WebserverStats.record()` vrací
`True`, když IP překročí práh, a `_emit_abuse_alert()` pošle embed. Auto-ban se
věší na tentýž signál — nová logika, žádná nová detekce.

### Banlist

Tabulka `webserver_ip_bans`: IP, důvod, kdo přidal (`auto` / discord user id),
kdy, kdy expiruje (NULL = trvale), stav propisu do Cloudflare.

Dvě vrstvy vynucení:
1. **Lokálně** — middleware webserveru odmítne request z banované IP dřív, než
   se dostane k handleru. Funguje okamžitě a i kdyby Cloudflare selhal.
2. **Na Cloudflare** — Zone IP Access Rules (`mode: block`) pro zónu
   `vsb-discord.cz` (`a4f489f97ace2c593338e868df925230`), aby se provoz
   zastavil na okraji sítě a vůbec nedorazil na server.

### Discord příkazy

- `/ipban list` — výpis banlistu se stránkováním
- `/ipban add <ip> [důvod] [doba]` — ruční přidání
- `/ipban remove <ip>` — odebrání (i z Cloudflare)
- `/ipban check <ip>` — stav konkrétní IP

### GEO block — ODLOŽENO

Požadavek zněl „jen evropské země, bez UA/BY/RU". To je **allowlist**, který
IP Access Rules neumí — ty jen vyjmenují, co blokovat. Čistě se to řeší jedním
WAF custom rule: `(not ip.geoip.country in {"CZ" "SK" …})` → Block.

Ověřeno voláním API: stávající `CF_API_TOKEN` na WAF custom rules **nemá
práva** (`request is not authorized`), zatímco IP Access Rules i account IP
Lists mu projdou. GEO block se tedy odkládá, dokud token nedostane
`Zone → Firewall Services → Edit`.

### Komponenty

- `bot/services/ip_ban_service.py` — banlist, Cloudflare klient
- `bot/cogs/ip_ban_cog.py` — `/ipban` příkazy
- `bot/database/queries/ip_ban_queries.py` — tabulka `webserver_ip_bans`
- úprava `bot/utils/webserver.py` — blokující middleware + napojení na abuse signál

---

## 3. Role picker a náhrada Vrátného

### Stav

Starý bot **Vrátný** (`691388911137587230`) spadl 2026-07-19 v 10:00 (jeho
poslední zápis do `#logs`). Účet je pořád členem serveru a jeho zprávy dál
vykreslují tlačítka, ale kliknutí nic nedělá.

Inventář vznikl dvěma nezávislými metodami se shodným výsledkem: sken
prvních/posledních 25 zpráv a pinů ve všech 81 textových kanálech, plus
průchod `#logs` oběma směry (32 100 zpráv). Vrátný do logu zapisoval každý klik
i s `custom_id`, takže log je úplný index jeho panelů — včetně těch, které leží
uprostřed frekventovaných kanálů a sken okrajů by je minul.

Formát jeho custom_id: `[set.role]<channel_id>_<message_id>_<idx>{"<role_id>"}`
— díky tomu je mapování všech 27 rolí rekonstruovatelné z Discordu, bez ručního
dohledávání.

### Živé panely k nahrazení

| Kanál | Msg ID | Panel | Role |
|---|---|---|---|
| `#volba-studia` `888174112361545778` | `888184250472484925` | Fakulta | FS, EKF, FAST, FBI, FEI, HGF, FMT |
| | `888185790750928936` | Volba ročníku | 1B, 2B, 3B, 1M, 2M |
| | `888186709274157107` | Typ studia | Prezenční, Kombinovaní |
| `#unlock` `895289302420959303` | `895556968423505951` | Unlock 18+ | 18+ |
| `#pick-your-game` `761992051922829342` | `889227782062751754` | FPS hry | CSGO, VALORANT, APEX, R6 |
| | `889228735990079568` | Ostatní Hry | ROCKET, MC, HS, WOT, FALLGUYS, GTAV |
| | `889229807609589772` | Moba hry | LOL, DOTA2, SMITE |
| | `889229269673336862` | MMO Hry | WOW (+ GW2 — role smazána) |

### Další Vrátného obsah

- `#informace` `754122278203031697` — 2 embedy
- `#rules` `707533998305574952` — 13 samostatných plain-text zpráv
- `#všb-novinky` `690959697867571250` — 6 news postů z 2020

Rozhodnuto: **maže se všechno včetně novinek.** Obsah se před smazáním
zazálohuje do JSON souboru, aby existovala nouzová kopie.

### Co se opravuje mimochodem

Vrátného panel „Volba ročníku" má pět tlačítek s popisky `1. Ročník`,
`2. Ročník`, `3. Ročník`, `1. Ročník`, `2. Ročník` — bakalář a magistr se liší
jen barvou emoji. Nové panely popisky rozliší (`Bc. 1. ročník` /
`NMgr. 1. ročník`).

Role **GW2** (`889230788246269974`) na serveru neexistuje; tlačítko je rozbité
i kdyby Vrátný běžel. Zahazuje se.

### Řešení

Stavíme na tom, co v botovi už je — nový systém panelů se nepíše:

- `self_roles_cog` (dropdowny, custom_id `srm:`) už umí `min_values`/`max_values`
  a diff výběru proti kandidátům. `max_values=1` tedy dá exkluzivní volbu zadarmo:
  kliknutí na FEI odebere EKF bez jediného řádku navíc.
- `reaction_roles_cog` (tlačítka, custom_id `rr:`) pokrývá binární přepínače.

Mapování panelů:

| Panel | Mechanismus | Bounds |
|---|---|---|
| Fakulta | dropdown | `max=1` (exkluzivní) |
| Ročník | dropdown | `max=1` (exkluzivní) |
| Typ studia | dropdown | `max=1` (exkluzivní) |
| 18+ | tlačítko | toggle |
| Hry | 4 dropdowny v jedné zprávě | multi-select po kategoriích |

### Nutné rozšíření

`self_roles_cog` dnes drží custom_id `srm:<message_id>`, tedy **jedno menu na
zprávu**. Panel her potřebuje čtyři menu v jedné zprávě (Discord povoluje 5
řádků). Rozšíření: custom_id na `srm:<message_id>:<slot>` se zpětně
kompatibilním parsováním, aby stávající publikované panely dál fungovaly.

### Nové embedy

`#informace` dostane odkazy jako Discord **link buttons** místo zdi URL.
`#rules` se z 13 plain-text zpráv sloučí do jednoho strukturovaného embedu.

### Komponenty

- `bot/cogs/vsb_panels_cog.py` — definice VŠB panelů, `/vsb_panels` setup příkazy
- úprava `bot/cogs/self_roles_cog.py` — víc select menu na zprávu
- `bot/utils/vratny_cleanup.py` — záloha a smazání Vrátného zpráv

---

## Pořadí nasazení

1. Honeypot — nezávislý, nejvyšší bezpečnostní přínos
2. Role picker — nahrazuje aktuálně rozbitou funkčnost
3. IP banlist — nejmenší dopad na uživatele

Každý krok se nasazuje a ověřuje samostatně.

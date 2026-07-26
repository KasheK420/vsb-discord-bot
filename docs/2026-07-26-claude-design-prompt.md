# Prompt pro Claude Design — webová aplikace vsb-discord.cz

Vygenerováno 2026-07-26. Zkopíruj obsah bloku níže do Claude Design.

---

Navrhni webovou aplikaci pro komunitu VŠB-TUO Discord (vsb-discord.cz, ~3000 členů).
Aplikace má dvě zóny: VEŘEJNOU STUDENTSKOU a INTERNÍ ADMINISTRAČNÍ. Sdílejí jeden
design systém, jednu identitu a jednu bodovou peněženku, ale mají oddělený shell,
navigaci a hustotu informací.

Nenavrhuj technologický stack. Navrhni obrazovky, informační architekturu, vizuální
systém, stavy a mikrointerakce.

## 1. Výchozí stav a kontext

Dnes existuje jen Discord bot v Pythonu a na doméně běží dvě holé HTML stránky
(health + návratová stránka SSO). Celá administrace bota se dělá slash příkazy
v Discordu — to je pomalé, nedohledatelné a nejde v tom listovat historií.
Web má tohle nahradit.

Bot dnes umí a jeho data budou v UI: AI moderace zpráv, honeypot past na spamboty,
IP banlist s propisem do Cloudflare, ticket systém, role panely, logování do
Discord vláken, hall of shame, ekonomika bodů, leveling, verifikace studentů přes
univerzitní SSO.

## 2. Publikum

**Admini a moderátoři (interní zóna)** — 5 až 15 lidí. Jsou to STUDENTI, ne
profesionální SRE ani bezpečnostní analytici. Dělají to zadarmo, ve volných chvílích,
často z mobilu. Neumí číst grafanové dashboardy a nechtějí se to učit. Typické denní
úlohy:

- „Někdo si stěžuje, že ho bot umlčel — proč a bylo to správně?" (do 30 sekund)
- „Přišla spam vlna, kdo to je a co s tím?" (potvrdit/zamítnout ban)
- „Zavřít tři tickety, které jsem včera vyřešil."
- „Student píše, že se nemůže ověřit — kde to spadlo?"
- „Server Zomboid nikdo nehraje / spadl, restartuj."
- Jednou za měsíc: přepsat práh moderace, přidat roli do panelu, zkontrolovat útratu za AI.

Kritérium úspěchu interní zóny: incident se vyřeší z telefonu, jednou rukou, bez
čtení dokumentace. Rychlá orientace a čitelnost jsou důležitější než efekt.

**Studenti (veřejná zóna)** — stovky až tisíce. Chodí sem pro studijní materiály
a pro informace o herních serverech. Používají to nárazově, mezi přednáškami, hodně
z mobilu. Jsou zvyklí na Discord, ne na enterprise software.

## 3. Autentizace — pozor, je to CAS, ne OAuth2 a ne SAML

Univerzitní SSO VŠB-TUO je Apereo CAS verze 3. NENÍ to OAuth2 ani SAML. Nekresli
tedy nic, co má „consent screen se scopes", „Sign in with…" tlačítka poskytovatelů
ani seznam oprávnění aplikace. Reálný tok, který UI musí obsloužit:

1. Uživatel klikne „Přihlásit přes VŠB" → přesměrování na univerzitní CAS login.
2. Přihlásí se univerzitními údaji NA STRÁNCE UNIVERZITY (naši appku nevidí).
3. Vrátí se zpět s jednorázovým lístkem (ticket), platnost cca sekundy.
4. Aplikace lístek ověří na straně univerzity a dostane atributy identity:
   login (uid), jméno (cn / givenName / sn), e-mail, příslušnost
   (eduPersonAffiliation) a skupiny.
5. Z příslušnosti se odvodí, jestli je to STUDENT nebo VYUČUJÍCÍ.
6. Identita se spáruje s Discord účtem (párování se iniciuje z Discordu, stav páru
   drží aplikace, platnost 15 minut, jednorázově).

Návrhový důsledek: přihlašovací obrazovka je JEDNO tlačítko a vysvětlení, kam
uživatele posílá a co se o něm dozvíme. Navrhni také mezistav „ověřuji lístek…"
(trvá vteřinu až dvě) a tři koncové stavy: úspěch (s výpisem, co se propojilo),
lístek vypršel/neplatný (s jasným „zkus to znovu z Discordu"), a technická chyba.
Nikdy nezobrazuj hodnotu lístku ani hash stavu.

### Oprávnění — čtyři úrovně, UI je musí odlišovat

- **Host** (nepřihlášený) — jen veřejná zóna, prohlížení skladu bez stahování.
- **Student / vyučující** (ověřený CAS) — plná veřejná zóna, peněženka, uploady,
  vlastní profil, vlastní historie zásahů („co se mnou bot udělal a proč").
- **Moderátor** (ověřený CAS + moderátorská role na Discordu) — celá interní zóna
  ke čtení; akce: zavřít/převzít ticket, potvrdit nebo zamítnout doporučenou akci,
  zrušit umlčení, schválit/odmítnout materiál ve skladu, restart herního serveru.
- **Admin** (ověřený CAS + admin role na Discordu) — navíc: editace konfigurace bota,
  IP banlist, správa role panelů, rozpočet na AI, konzole herního serveru,
  destruktivní operace (wipe světa, mazání dat).

Klíčové pravidlo pro návrh: role se určuje kombinací CAS identity A rolí na Discordu.
Navrhni proto v profilu i v horní liště jasný indikátor „jsi přihlášen jako X, tvoje
role je Y, odvozeno z Discord role Z". Když někdo přijde o Discord roli, UI to musí
ukázat srozumitelně, ne ho jen vyhodit.

Akce, na které uživatel nemá právo, NESKRÝVEJ úplně — zobraz je neaktivní s
vysvětlením „vyžaduje roli Admin". Moderátor pak ví, koho má poprosit. Výjimka:
celé sekce, kam nemá přístup vůbec, v navigaci nezobrazuj.

## 4. Informační architektura

Dva shelly, jedna doména, jasný přepínač.

**Veřejná zóna** — horizontální navigace, vzdušná, obsahově orientovaná:

    Sklad materiálů | Herní servery | Žebříčky | Můj profil
    (vpravo: peněženka s počtem bodů jako stálý prvek + avatar)

**Interní zóna** — levý postranní panel, sbalitelný na ikony, hustý:

    PŘEHLED
      Dashboard
    MODERACE
      Fronta ke schválení   (badge s počtem čekajících — nejdůležitější číslo)
      Historie zásahů
      Uživatelé
      Hall of shame
    PODPORA
      Tickety               (badge s počtem otevřených)
    PROVOZ
      Prohlížeč logů
      Herní servery
      Stav systému
    ZABEZPEČENÍ
      IP banlist
      Honeypot
      Audit přihlášení
    SKLAD
      Schvalování materiálů (badge)
      Nahlášený obsah
    NASTAVENÍ
      Konfigurace moderace
      Role panely
      AI a náklady
      Kanály a role

Globální prvky interní zóny:

- Command palette (Ctrl+K) — skok na uživatele podle Discord jména/ID, na ticket
  podle čísla, na kanál, na akci. Pro moderátora na mobilu je to zbytečné, pro
  admina na desktopu hlavní způsob navigace. Navrhni obojí cestu.
- Trvalý „live" indikátor — připojeno / odpojeno / znovu se připojuji.
- Globální vyhledávání uživatele je nejčastější vstupní bod. Dej mu prominentní místo.

## 5. Obrazovky — interní zóna

### 5.1 Dashboard

Ne zeď grafů. Odpovídá na jedinou otázku: „musím teď něco udělat?"

Nahoře pás akčních položek (jen to, co čeká na člověka): N zásahů čeká na potvrzení
(vede do fronty), N otevřených ticketů z toho N nepřevzatých, N materiálů čeká na
schválení, aktivní výstrahy (raid detekce, server offline, rozpočet AI přes 80 %).
Když je všechno vyřízené, ukaž to jako výrazný pozitivní prázdný stav, ne jako
prázdnou tabulku.

Pod tím kompaktní řádek stavu: bot online + latence, databáze, veřejný web, herní
servery (malé tečky se jménem), útrata za AI tento měsíc vůči rozpočtu.

Pod tím časová osa posledních 24 hodin: sloučené události (zásahy, bany, verifikace,
tickety) v jednom proudu, filtrovatelném typem. Toto je hlavní „co se dělo, když jsem spal".

Vpravo (nebo pod tím na mobilu) malý graf aktivity za 7 dní — zprávy, zásahy, nové
ověřené účty. Tři čáry, ne dvacet.

### 5.2 Moderační fronta

Nejdůležitější obrazovka celé aplikace. Bot NIKDY nebanuje ani nekopne sám — kick
a ban vždy potvrzuje člověk. Fronta je přesně tohle rozhraní.

Každá položka fronty musí na jedné kartě, bez rozkliknutí, ukázat:

- Uživatele (avatar, jméno, ID, jak dlouho je na serveru, kolik má varování)
- Kanál a čas
- Doslovný text zprávy — zvýrazněnou pasáž, která spustila detekci
- Co detekce našla: kategorie (nenávistný projev, spam, podvod, osobní údaje),
  závažnost (nízká/střední/vysoká), skóre pravidel, a JISTOTA AI v procentech
- Zdůvodnění AI vlastními slovy — proč to označila (pro moderátora nejcennější
  informace, dej mu prostor, ne tooltip)
- Doporučenou akci: jen varování / umlčení na X / kopnout / zabanovat
- Historii uživatele v jednom řádku: „3 varování, poslední před 2 dny"

Akce na kartě: POTVRDIT (destruktivní barva) / ZMĚNIT AKCI (rozbalí volby s délkami
umlčení) / ZAMÍTNOUT (bot se spletl) / OTEVŘÍT PROFIL. U zamítnutí nabídni jedním
klikem důvod („falešně pozitivní", „kontext ok", „citace") — to je zpětná vazba,
která se má počítat.

Fronta musí být zpracovatelná klávesnicí: J/K procházení, Enter potvrdit, X zamítnout.
Na mobilu švihnutím doleva/doprava, ale destruktivní směr vyžaduje dotažení do konce
plus potvrzení, ne pouhé švihnutí.

Návrhový detail, který se často pokazí: v jednu chvíli tam může být 0 položek nebo
40 při spam vlně. Navrhni obojí. Při vlně nabídni hromadný výběr a „potvrdit všech 12
od stejného uživatele" jako jednu operaci s jedním potvrzením.

### 5.3 Historie zásahů

Prohledávatelný, filtrovatelný záznam všeho, co bot nebo moderátor udělal. Sloupce:
čas, uživatel, akce (varování / umlčení / kopnutí / ban / smazání zprávy), důvod,
kdo to schválil (bot automaticky vs. jméno moderátora), zda šlo o zkušební režim.
Filtry: časové okno, typ akce, moderátor, kategorie porušení, „jen zrušené".

Každý řádek se rozbaluje do plného kontextu (původní zpráva, verdikt AI, jistota).
U aktivních umlčení nabídni „zrušit umlčení" přímo z řádku.

Přidej přepínač „zobrazit jen zkušební režim" — bot umí běžet v režimu, kdy jen
loguje, co by udělal, a nic nevykoná. Tenhle stav MUSÍ být v UI vidět jako globální
proužek nahoře, ne schovaný v nastavení. Když je zkušební režim zapnutý, moderátor si
musí být jistý, že jeho potvrzení nic neudělá.

### 5.4 Detail uživatele

Jedna stránka, která odpoví na všechno, co moderátor potřebuje vědět.

Hlavička: avatar, Discord jméno + ID, ověřená VŠB identita (jméno, login, student
nebo vyučující), datum ověření, stáří Discord účtu, datum vstupu na server, role.
Pokud ověřený není, ukaž to výrazně — neověřený účet s krátkou historií je jiný
rizikový profil než ověřený student třetího ročníku.

Karty pod tím:

- Sankce a varování — časová osa, počty (varování / umlčení / kopnutí / bany)
- Aktuální stav — je umlčen? do kdy? proč? s tlačítkem zrušit
- Aktivita — počet zpráv, poslední aktivita, úroveň a body, XP
- Tickety, které otevřel
- Historie ověření — pokusy o přihlášení přes CAS, včetně neúspěšných
- Sklad — co nahrál, jak je to hodnocené, kolik utratil a vydělal bodů
- Poznámky moderátorů — volná interní poznámka s podpisem a časem. Toto je v praxi
  nejužitečnější funkce a většina nástrojů ji nemá.

Vpravo trvale dostupný panel akcí: varovat, umlčet (s předvolbami délky), kopnout,
zabanovat, resetovat počítadlo honeypotu, odebrat ověření.

### 5.5 Tickety

Ticket je soukromé vlákno na Discordu. Web na něj dává čitelnější rozhraní.
Stavy: OTEVŘENÝ → PŘEVZATÝ → ZAVŘENÝ (a zpět na otevřený při znovuotevření).
Kategorie: studium, technický problém, nahlášení, návrh, jiné. Každý uživatel může mít
jen jeden nezavřený ticket — UI to musí vysvětlit, když někdo narazí na limit.

Seznam: kanban se třemi sloupci NEBO hustá tabulka — navrhni tabulku jako výchozí
(je jich málo a moderátoři hledají konkrétní), kanban jako alternativní pohled.
Zvýrazni tickety bez odezvy déle než 24 hodin.

Detail ticketu: přepis konverzace, který se čte jako chat (autor, čas, obsah),
odlišené systémové události (převzato, zavřeno). Postranní panel: zakladatel s odkazem
na jeho profil, kategorie, kdo převzal, jak dlouho běží, odkaz do Discord vlákna.
Akce: převzít, zavřít s poznámkou, znovu otevřít, přiřadit někomu jinému.

### 5.6 Prohlížeč logů

Bot dnes loguje do Discord vláken, jedno vlákno na kategorii. Web má být lepší.

Kategorie logů (použij přesně tyto): Startup, Authentication, Moderation, AI Service,
Economy, Member, Security, Error, System, Server Events, Database, Web Server, Command.
Úrovně (mají barvu a ikonu): INFO, SUCCESS, WARNING, ERROR, CRITICAL, AUTH, SECURITY,
PERFORMANCE, DATABASE, SYSTEM.

Rozvržení: úzký levý sloupec s kategoriemi a živými počty, hlavní plocha se streamem
záznamů, pravý panel s detailem vybraného záznamu (strukturovaná pole klíč-hodnota,
ne surový JSON).

Musí zvládnout:

- Živý režim s automatickým posunem + tlačítko PAUZA (a automatická pauza, jakmile
  uživatel odscrolluje nahoru — detail, který rozhoduje o použitelnosti)
- Filtr podle kategorie, úrovně, časového okna, fulltext
- Sbalování opakujících se záznamů („×47" místo 47 řádků)
- Trvalý odkaz na jeden záznam ke sdílení s kolegou
- Export výběru

Vizuálně: monospace jen na hodnoty a identifikátory, ne na celý řádek. Nedělej z toho
terminál s černým pozadím a zeleným písmem.

### 5.7 Konfigurace bota

Nejcitlivější obrazovka. Dnes je to jeden velký konfigurační soubor a jeho neopatrná
změna může umlčet celý server.

Rozděl do sekcí s vlastní stránkou, ne jeden dlouhý formulář:

- **Hlavní vypínač a zkušební režim** — nahoře, výrazně, s vysvětlením dopadu
- **Limity** — maximum zpráv za 10 s, maximum zmínek, poměr velkých písmen, délka
  zprávy, počet emoji, okno pro duplicitní zprávy, prahy pro cross-channel spam
- **Eskalace** — žebříček délek umlčení. Aktuálně: 5 min → 10 min → 30 min → 1 h →
  3 h → 6 h → 24 h → 3 dny → 7 dní. Navrhni to jako VIZUÁLNÍ ŽEBŘÍČEK s přetahovatelnými
  kroky, ne jako pole s čísly oddělenými čárkou. Ukaž, na kterém stupni začínají různé
  závažnosti, a kde jsou prahy pro kopnutí (6 varování) a ban (10 varování).
- **Kategorie a slovníky** — 13 kategorií zakázaných výrazů (nenávistný projev,
  toxicita, obtěžování, obsah pro dospělé, spam, podvody, akademické podvádění, osobní
  údaje, drogy, zbraně a násilí, plus jazykové). Editace seznamů výrazů. Toto MUSÍ mít
  náhled dopadu: „tato změna by za posledních 7 dní označila o 34 zpráv víc".
- **Výjimky** — kanály a role, na které se moderace nevztahuje
- **Odkazy** — blokované/povolené domény, zkracovače, podezřelé TLD
- **Anti-raid** — prahy pro nárazové připojení, automatický slowmode, minimální stáří účtu
- **AI** — práh jistoty pro zásah (aktuálně 0.85), denní limit volání

Pro každé pole: aktuální hodnota, výchozí hodnota, jednořádkové vysvětlení co dělá,
a co se stane, když to zvýším nebo sníbem. Neukazuj názvy proměnných.

Zásadní vzor: NEUKLÁDEJ AUTOMATICKY. Nasbírej změny do „nevyřízených změn" a dej
souhrnný krok „zkontrolovat a nasadit" s diffem před/po. Po nasazení ukaž, kdo a kdy
změnu provedl. Nabídni vrácení na předchozí verzi a historii verzí konfigurace.

### 5.8 IP banlist

Veřejný web má vlastní banlist, který se zrcadlí do Cloudflare na okraj sítě. Toto je
nejsnáze pokazitelná obrazovka, protože zablokovat rozsah univerzitní sítě nebo NAT
kolejí odřízne stovky studentů.

Tabulka: IP nebo rozsah, důvod, kdo přidal (automat vs. jméno), kdy, do kdy (nebo
„trvale"), kolik požadavků už zablokoval, a STAV PROPSÁNÍ DO CLOUDFLARE.

Stav propsání je vlastní vizuální prvek se třemi hodnotami:

- jen lokálně (blokuje aplikace, na okraji ne — propsání selhalo nebo neproběhlo)
- propsáno na okraj (blokuje se dřív, než to dorazí k nám)
- rozchází se (lokálně je, na okraji ne, nebo naopak)

Rozejití je incident — musí být vidět bez najetí myší.

Automatické bany vznikají při překročení 60 požadavků za 60 sekund z jedné IP a jsou
záměrně na 24 hodin, ne trvale. UI musí odlišit automatický a ruční ban a u
automatického nabídnout „prodloužit na trvalý" i „to byl omyl, odbanovat".

Formulář pro přidání: pole na IP nebo rozsah s okamžitou validací, výběr délky
(30 min / 12 h / 7 dní / 2 týdny / trvale), povinný důvod. Když někdo zadá privátní,
lokální nebo vyhrazený rozsah, zablokuj to s vysvětlením „tohle je adresa naší vlastní
infrastruktury". Když zadá rozsah větší než /24, vyžádej explicitní potvrzení s odhadem
„tímto zablokuješ až N adres".

### 5.9 Honeypot

Past na spamboty: kdo napíše do určeného kanálu, dostane sankci. Žebříček:

1. přestupek → smazání všeho, co za posledních 30 minut napsal + umlčení na 24 h
   + soukromá zpráva „tvůj účet je asi kompromitovaný"
2. přestupek → kopnutí
3. a další → trvalý ban se smazáním zpráv za 7 dní

Obrazovka: stav pasti (zapnuto/vypnuto, který kanál), tabulka provinilců (uživatel,
počet přestupků, poprvé, naposled, poslední akce, JAKÁ AKCE PŘIJDE PŘÍŠTĚ). Počítadlo
se nikdy neresetuje samo — dej k tomu tlačítko „vynulovat" s potvrzením a vysvětlením,
proč by to někdo dělal (uživatel se prokázal, že šlo o hacknutý účet). Ukaž seznam
imunních rolí.

### 5.10 Audit přihlášení

Kompletní záznam pokusů o ověření přes CAS. Sloupce: čas, Discord účet, VŠB login,
výsledek (úspěch / selhání), chybová zpráva, IP adresa, prohlížeč.

Toto je bezpečnostní přehled i nástroj podpory zároveň. Navrhni ho pro obě použití:

- **Podpora:** „student píše, že to nejde" → vyhledat podle Discord jména, uvidět
  poslední pokusy a přesný důvod selhání, ideálně s návrhem, co mu odpovědět.
- **Bezpečnost:** vzorce — jeden Discord účet zkoušející více VŠB loginů, jeden VŠB
  login na více Discord účtech, série neúspěchů z jedné IP, ověření z neobvyklé země.
  Navrhni pro tohle upozorňovací pruh nad tabulkou, ne skrytý filtr.

Vedle toho záložka „historie atributů" — jak se v čase měnily údaje z CAS u jednoho
člověka (změna příslušnosti student→absolvent je důvod ke změně rolí).

NIKDY nezobrazuj: hodnotu lístku, hash stavu, e-mail v seznamu (jen v detailu, po
rozkliknutí, s poznámkou že přístup je auditován).

### 5.11 Role panely

Správa dvou typů samoobslužných panelů na Discordu: tlačítkové panely a rozbalovací
menu. Seznam panelů (název, kanál, počet rolí, kdy vytvořen), editor s živým náhledem,
JAK TO BUDE VYPADAT V DISCORDU — to je celý smysl téhle obrazovky. Přiřazení rolí
k tlačítkům/položkám, popisky, u menu minimální a maximální počet výběrů.

### 5.12 AI a náklady

AI běží na placeném rozhraní s měsíčním rozpočtem (aktuálně 12 USD). Ukaž: útratu
tento měsíc vůči rozpočtu jako jasný ukazatel s prahem varování na 80 %, rozpad podle
účelu (moderace, odpovědi, překlady, uvítací básničky) a podle modelu, počet volání
a tokenů, a projekci „při současném tempu dojde rozpočet za N dní".

Výběr výchozího modelu s tabulkou: název, kontext, rychlost, cena za vstup a výstup.
Ukaž záložní řetězec modelů. Když je rozpočet vyčerpán, moderace přestane používat AI
a zprávy jdou do fronty k ručnímu posouzení — tenhle důsledek MUSÍ být napsaný přímo
u ukazatele rozpočtu, ne v dokumentaci.

### 5.13 Stav systému

Kompaktní stránka bez ambicí být monitoringem: bot (doba běhu, latence brány, počet
serverů, načtené moduly), databáze (dostupnost + odezva), internet, kontejner (CPU,
paměť, disk), hostitel (zátěž, paměť), a seznam interních služeb se stavem OK/FAIL/N/A
a stářím poslední aktualizace. Zelená/oranžová/červená, žádné grafy s pěti osami.

## 6. Herní servery

Sekce má DVA pohledy nad stejnými daty: veřejný (studenti — kam se připojit, kdo tam
je) a administrační (restart, konzole, whitelist). Navrhni to jako jednu sadu obrazovek,
kde se administrační vrstva objeví podle role, ne jako dvě oddělené sekce.

Známé servery, ale seznam MUSÍ být rozšiřitelný — navrhni to jako katalog, kam se
přidávají další hry, ne jako tři natvrdo dané karty:

- **Project Zomboid** — privátní, cca 6 hráčů, desítky modů, přístup na heslo
  a whitelist, NEMÁ živou mapu (hra to neumí)
- **Minecraft (Paper)** — veřejná živá mapa přes BlueMap na vlastním portu
- starší CS2 věci

### Přehled serverů

Mřížka karet, jedna karta na server. Karta obsahuje:

- Ikonu/obrázek hry a název serveru
- STAV jako první vizuální informace: běží / spadlý / restartuje se / nedostupný
  (a jak dlouho v tom stavu je)
- Hráči online jako N/max, plus avatary nebo jména, když jich je málo (u šestičlenného
  privátního serveru je „kdo tam právě je" hlavní informace, u veřejného Minecraftu
  spíš číslo)
- Mapu/svět a verzi hry
- Adresu pro připojení s tlačítkem kopírovat — u soukromých serverů jen pro oprávněné,
  a NIKDY nezobrazuj heslo serveru v otevřeném textu; nabídni „zobrazit heslo" jako
  vědomou akci
- Dobu běhu a čas posledního restartu
- Malý indikátor „má živou mapu / nemá" — a když nemá, kartu tím nezmršuj, prostě tam
  ta dlaždice není

### Detail serveru

- Živá mapa, když ji hra umí — velká, vloženě, na celou šířku, s možností otevřít na
  celou obrazovku. Když ji hra neumí, nahraď to smysluplným obsahem (statistiky světa,
  dny přežití, poslední události), ne prázdným rámečkem s nápisem „nedostupné".
- Seznam hráčů: jméno, jak dlouho hraje, případně herní statistiky
- Modpack / seznam pluginů, sbalený, s vyhledáváním (desítky položek)
- Historie dostupnosti za 30 dní jako pruhový kalendář, ne graf
- Nedávné události serveru: připojení, odpojení, smrti, restarty, chyby

### Administrační akce (jen pro oprávněné, vše auditované)

Rozděl je do dvou vizuálně oddělených skupin.

**Běžné (moderátor)** — v hlavní ploše, normální tlačítka: restart serveru, uložit
svět, poslat zprávu hráčům, vyhodit hráče, správa whitelistu (přidat/odebrat, seznam).

**Nebezpečná zóna (admin)** — samostatná karta dole, orámovaná, jiná barva: vymazat
svět, obnovit ze zálohy, změnit modpack, zastavit server.

Konzole: textový vstup s historií příkazů a výstupem. Navrhni k ní varování, že jde
o přímý přístup k serveru, a nabídni sadu předpřipravených bezpečných příkazů jako
tlačítka, aby moderátor nemusel psát syntaxi zpaměti.

Potvrzování: restart stačí jednoduché potvrzení s odhadem „hráči budou odpojeni na cca
60 s, právě jsou online 3". Wipe světa vyžaduje NAPSAT NÁZEV SERVERU a explicitně
odškrtnout „vím, že tím zmizí veškerý postup". U wipe ukaž, kdy byla poslední záloha —
když je stará, řekni to červeně.

Po každé akci: neblokující oznámení „restart spuštěn", karta serveru přejde do stavu
„restartuje se" a sama se aktualizuje. Nezamrzni na modálu s točítkem.

## 7. Sklad studijních materiálů (veřejná zóna)

Inspirace je vsbsklad.cz — platforma pro sdílení studijních materiálů mezi studenty
VŠB, přes 17 000 souborů, obsah typu přednášky / písemky / domácí úkoly / taháky,
navigace Předměty / Učitelé / Uživatelé / Fórum, možnost sledovat předměty a hodnotit
předměty i vyučující.

DŮLEŽITÉ: vsbsklad NEMÁ žádný bodový ani kreditový systém. To je NOVÁ věc, kterou
přidáváme, ne něco, co se má kopírovat. Bodová ekonomika je hlavní odlišnost a musí být
navržena tak, aby působila férově, ne jako paywall.

### Ekonomika — pravidla, která má UI komunikovat

- Body se ZÍSKÁVAJÍ nahráváním materiálů. Odměna není fixní — škáluje podle kvality:
  hodnocení od ostatních, počet stažení, úplnost metadat, unikátnost.
- Body se dají KOUPIT za peníze.
- Body se UTRÁCEJÍ za stahování.
- Body sdílí peněženku s ekonomikou Discord bota (aktivita na serveru → body).

### Problém k vyřešení v návrhu: balast

Bodová odměna za upload nevyhnutelně vyvolá zaplavení nekvalitním obsahem (rozmazané
fotky, duplikáty, prázdné soubory, cizí materiály). Toto se řeší V ROZHRANÍ, ne až
v kódu. Zapracuj tyto mechanismy a udělej je vizuálně čitelné:

1. **Odměna v úschově.** Body se po nahrání nepřipíšou hned. Nahrávající vidí „čeká na
   ověření: +40 bodů" a připíšou se až po schválení a prvních stažení. Ukaž průběh:
   nahráno → kontrola → čeká na schválení → publikováno → odměna vyplacena.
2. **Detekce duplikátů při nahrávání.** Ještě než uživatel dokončí formulář, ukaž
   „tenhle materiál už tu podle všeho je" s náhledem existujícího a nabídkou „přidat
   jako novější verzi" místo nového záznamu. Duplikát nedostane plnou odměnu a UI to
   musí říct předem, ne až po nahrání.
3. **Povinná metadata.** Bez předmětu, typu, akademického roku a vyučujícího nejde
   publikovat. Formulář to má vynutit přívětivě (napovídání, ne chybové hlášky).
4. **Viditelná reputace.** U každého souboru je autor s jeho reputací („34 materiálů,
   průměr 4.6"). Nahrávající balastu si tím kazí vlastní profil a vidí to.
5. **Hodnocení a nahlášení.** Palec dolů a „nahlásit" u každého souboru. Nahlášené
   položky jdou do interní zóny. Špatné hodnocení může body zpětně odebrat — řekni to
   v podmínkách nahrávání dopředu, ne až při odebrání.
6. **Náhled zdarma.** První strana / miniatura / několik snímků je vždy zdarma. Nikdo
   neplatí naslepo. To samo o sobě zlikviduje většinu motivace nahrávat balast.
7. **Vrácení bodů.** Tlačítko „tohle neodpovídalo popisu" do 24 hodin od stažení vrátí
   body a započítá se autorovi.

### Transparentnost ceny

U každého souboru rozepiš, PROČ stojí tolik, ne jen číslo. Například jako rozbalitelný
rozpad: základ za typ (písemka > přednáška > tahák), příplatek za hodnocení, sleva za
stáří materiálu, sleva pro sledující předmětu, vlastní materiály zdarma. Cena, která se
dá pochopit, se nevnímá jako vydírání.

Vždy zobraz „máš N bodů, po stažení ti zbyde M" ještě před potvrzením.

### Obrazovky skladu

**7.1 Rozcestník** — vyhledávací pole jako dominantní prvek, pod ním rychlé vstupy:
moje sledované předměty, nedávno přidané, nejlépe hodnocené tento semestr, „blíží se
zkouškové z…". Pro přihlášeného personalizované podle jeho předmětů.

**7.2 Procházení podle předmětů** — seznam/mřížka fakult → kateder → předmětů.
U předmětu: kód, název, počet materiálů podle typu, hodnocení předmětu, vyučující,
tlačítko sledovat. Fasetové filtry: typ materiálu, rok, vyučující, hodnocení, cena
v bodech, formát souboru.

**7.3 Procházení podle vyučujících** — seznam s hodnocením, předměty, které učí, počet
materiálů. Detail vyučujícího s materiály a hodnoceními. Toto je citlivé: navrhni
hodnocení tak, aby to bylo užitečné (obtížnost, srozumitelnost, férovost zkoušení)
a ne pranýř. Zvaž strukturované hodnocení místo volného textu.

**7.4 Detail předmětu** — materiály seskupené podle typu, tlačítko sledovat, hodnocení
předmětu, vlákno diskuze, „nahrát materiál k tomuto předmětu".

**7.5 Detail souboru** — nejdůležitější obrazovka veřejné zóny:

- Náhled — pro PDF listovatelný prohlížeč prvních stran, pro obrázky galerie, pro
  archivy výpis obsahu. Náhled je hlavní obsah stránky, ne miniatura v rohu.
- Metadata: předmět, typ, akademický rok, vyučující, velikost, formát, počet stran
- Autor s reputací, datum nahrání, počet stažení
- Hodnocení s rozpadem hvězdiček a komentáři
- Cena s rozpadem (viz výše) a stav peněženky
- Velké tlačítko STÁHNOUT ZA N BODŮ, nebo „už vlastníš — stáhnout" u opakovaného
  stažení (za opakované stažení se neplatí, řekni to)
- Související materiály ze stejného předmětu
- Nahlásit

**7.6 Nahrávání** — vícekrokový, ale ne mistrovský průvodce:

- Krok 1: přetažení souborů, hromadně. Okamžitě: název, velikost, kontrola limitu,
  varování při překročení kvóty, detekce duplikátů.
- Krok 2: metadata — předmět (našeptávač s kódy), typ, rok, vyučující, popis. Při
  hromadném nahrání nabídni „použít pro všechny".
- Krok 3: odhad odměny s vysvětlením, jak se dá zvýšit („přidej popis: +5 bodů",
  „vyplň vyučujícího: +5"). Toto je nejlepší místo, jak vychovat kvalitu.
- Krok 4: průběh nahrávání a stav kontroly.

Soubory jsou v EXTERNÍM ÚLOŽIŠTI, ne na aplikačním serveru. Návrhový důsledek:

- Průběh nahrávání po souborech, s možností pokračovat po výpadku sítě
- Stav kontroly jako samostatná fáze po nahrání: „kontrolujeme soubor" (antivirus,
  čitelnost, duplicita) → schváleno / zamítnuto s důvodem
- Uživatel může ze stránky odejít, nahrávání běží dál — dej mu to najevo a nabídni
  oznámení, až to doběhne
- Kvóta: kolik místa má k dispozici, kolik zabral, limit velikosti jednoho souboru,
  povolené formáty — všechno viditelné PŘED zahájením nahrávání, ne jako chyba potom
- Chyby úložiště mají vlastní znění: „soubor se nepodařilo uložit, zkus to znovu" je
  něco jiného než „tenhle formát nepřijímáme"

**7.7 Peněženka** — zůstatek jako dominantní číslo, pod ním:

- Historie transakcí: datum, popis (co jsem stáhl / nahrál / koupil), změna se
  znaménkem a barvou, výsledný zůstatek. Filtr podle typu.
- Body v úschově, které čekají na schválení, s odhadem, kdy dorazí
- Karta „jak vydělat body" — nahrát materiál, aktivita na Discordu, denní odměna
- Tlačítko koupit body

**7.8 Nákup bodů** — balíčky s jasnou cenou a bonusem u větších. Uveď, na co body
stačí („2000 bodů ≈ 40 materiálů"), to je srozumitelnější než abstraktní číslo. Souhrn
objednávky, výběr platební metody, potvrzení, doklad. Buď věcný a nudný — u placení je
střídmost důvěryhodnější než animace. Nepoužívej žádné techniky naléhání (odpočty,
„zbývají 3 balíčky"). Studenti nemají peníze a manipulace by komunitu poškodila.

**7.9 Schvalování materiálů (interní zóna)** — fronta s náhledem, metadaty, výsledkem
automatické kontroly, tlačítky schválit / zamítnout s důvodem / označit jako duplikát.
Stejná ergonomie jako moderační fronta, včetně klávesových zkratek.

## 8. Vizuální směr

**Výchozí režim: tmavý.** Publikum je discordová komunita a moderátoři to používají
večer. Světlý režim ale musí být plnohodnotný, ne dodatek — ve skladu materiálů se
čtou PDF a to se dělá líp na světlém. Navrhni obojí od začátku a přepínač dej na dosah.

**Barvy:**

- Základ: univerzitní modrá VŠB-TUO jako primární akcentní barva. Použij ji střídmě —
  na primární akce, aktivní stav navigace a značku. NEDĚLEJ z ní pozadí velkých ploch.
- Neutrály: v tmavém režimu tmavé modrošedé (ne čistá čerň, ne fialový nádech),
  v světlém teplá bílá s šedomodrými odstíny. Navrhni plnou škálu (9–11 kroků), protože
  hustá administrace potřebuje jemné odstupňování povrchů.
- Sémantické barvy pro stavy a závažnost jsou tady FUNKČNÍ, ne dekorativní: zelená (ok,
  schváleno, server běží), jantarová (varování, čeká na akci), červená (chyba, ban,
  server spadlý), fialová/indigo (autentizace), šedá (neaktivní, zkušební režim).
- Pět úrovní závažnosti logů a čtyři stavy serverů musí být rozlišitelné i pro
  barvoslepé — použij vždy dvojité kódování barvou A tvarem/ikonou/textem. U výpadku
  serveru se nesmí spoléhat na červenou tečku samotnou.

**Typografie:**

- Jedno bezpatkové písmo s dobrou českou diakritikou a čitelné v malých velikostech
  (aplikace je hustá, hodně textu je 13–14 px). Diakritika je podmínka, ne detail —
  ěščřžýáíé musí sedět.
- Jedno monospace písmo pro identifikátory, IP adresy, hashe, výstup konzole a časová
  razítka v logu.
- Interní zóna: kompaktní řádkování, výrazné rozlišení nadpisů tabulek.
- Veřejná zóna: větší základní velikost, vzdušnější řádkování, delší texty se čtou.

**Hustota** — hlavní rozdíl mezi zónami, musí být na první pohled patrný:

- Interní zóna hustá jako mailový klient. Tabulky s 30+ řádky bez scrollování na
  desktopu. Malé odsazení. Žádné velké prázdné plochy. Přidej ale globální přepínač
  hustoty (kompaktní / pohodlná) — na mobilu se moderuje jinak.
- Veřejná zóna vzdušná, obrázková, karty s náhledy, prostor kolem obsahu.

**Pohyb:** minimální. Přechody 120–200 ms. Žádné parallaxy, žádné vjezdy odspodu, žádné
animované ilustrace. Jediné, co se smí hýbat výrazněji, je živý stream logů a průběh
nahrávání — tam je pohyb informace.

**Mobil:** interní zóna musí být na mobilu plně použitelná, protože incident se řeší
z telefonu. To znamená: fronta jako karty, tabulky se překlápějí do řádkových karet
s klíčovými poli, destruktivní akce mají větší dotykové cíle a tvrdší potvrzení.
Nedělej „mobilní verzi = schovat sloupce".

## 9. Stavy — navrhni je pro každou obrazovku, ne obecně

**Prázdné stavy** jsou tady většinou DOBRÁ zpráva a mají to dávat najevo:

- Prázdná moderační fronta = „nic nečeká na schválení" s klidnou pozitivní grafikou
- Prázdný banlist = „žádné blokované adresy"
- Prázdné tickety = „všechno vyřízené"
- Prázdný sklad u předmětu = výzva k akci „buď první, kdo sem něco nahraje (+N bodů)"
- Prázdné výsledky hledání = návrhy, co zkusit jinak, ne jen „nic nenalezeno"

Rozliš „nikdy tu nic nebylo" (onboarding, vysvětli k čemu obrazovka je) od „filtr nic
nenašel" (nabídni zrušení filtru).

**Načítání:**

- Kostry (skeleton) pro tabulky a karty, ne točítka
- Tabulky mají známý tvar → kostra má mít správný počet a šířku sloupců
- Detail uživatele načítá karty postupně, hlavička je hned
- Akce, které něco mění, mají stav tlačítka „provádím" a NEBLOKUJÍ zbytek stránky
- Nad 300 ms ukaž zpětnou vazbu, pod 300 ms nic (blikání je horší než čekání)

**Chyby:**

- Rozliš tři druhy: nedostupná služba (bot offline, databáze nedostupná), odmítnutá
  operace (nemáš právo, uživatel má vyšší roli než bot), chyba vstupu (neplatná IP,
  chybějící metadata)
- U každé napiš CO SE STALO, PROČ, a CO S TÍM. Nikdy nezobrazuj technický text chyby
  v hlavní ploše — schovej ho pod „technické podrobnosti" pro admina.
- Časté reálné chyby, na které navrhni konkrétní hlášení: bot nemůže potrestat uživatele
  s vyšší rolí (hierarchie Discordu), rozpočet AI vyčerpán, ověřovací lístek vypršel,
  uživatel už má otevřený ticket, herní server neodpovídá na konzoli, externí úložiště
  nedostupné při nahrávání.
- Chyba na dílčí kartě nesmí položit celou stránku — každá karta má vlastní chybový stav.

**Chybějící oprávnění:** neaktivní ovládací prvek s vysvětlením, jaká role je potřeba
a kdo ji má. Nikdy „403" ani prázdná obrazovka.

**Živé aktualizace:**

- Fronta, logy, tickety a stav serverů se aktualizují samy
- Nové položky vplují nahoru s krátkým zvýrazněním, které dohasne — nikdy nepřeskládej
  pod rukou položku, na kterou uživatel míří kurzorem
- Když uživatel scrolluje nebo má otevřený detail, automatický posun se pozastaví
  a nabídne „N nových položek" jako tlačítko
- Trvalý indikátor spojení; při ztrátě nenápadný proužek „ztraceno spojení, zkouším
  znovu" a po obnovení dopočítání zmeškaného
- Konflikt: když dva moderátoři otevřou stejnou položku fronty, druhý musí vidět „Petr
  právě zpracovává" a po vyřízení „vyřídil Petr před chvílí" místo prázdné akce nebo chyby

## 10. Bezpečnost viditelná v rozhraní

**Potvrzování** — odstupňuj podle dopadu, nepoužívej jeden modál na všechno:

- Vratné a malé (zavřít ticket, převzít, schválit materiál) → bez potvrzení, s možností
  „vrátit zpět" po dobu několika sekund
- Trestající jednotlivce (umlčet, kopnout, varovat) → jednoduché potvrzení s rekapitulací
  koho, jak dlouho a proč, a povinným důvodem
- Vážné (ban, trvalý IP ban, restart serveru s hráči online) → potvrzení s uvedením
  dopadu („odpojí 3 hráče", „zablokuje až 256 adres")
- Nevratné (wipe světa, smazání dat, hromadný ban) → nutnost napsat název objektu
  a zaškrtnout prohlášení o pochopení důsledku

Nikdy nedávej destruktivní tlačítko vedle bezpečného ve stejné velikosti a stylu.
Nebezpečná zóna má být fyzicky oddělená a viditelně jiná.

**Audit:**

- Každá akce provedená z webu má autora, čas a důvod. Ukaž to u položky, ne jen
  v odděleném logu.
- Karta „poslední akce v této sekci" na obrazovkách konfigurace a banlistu
- Změny konfigurace mají diff, autora a možnost vrátit
- Auditovaný přístup k citlivým údajům (e-maily, IP, historie ověření) — dej uživateli
  rozhraní najevo, že se jeho nahlédnutí zaznamenává

**Tajemství se nikdy nezobrazují:**

- Tokeny, klíče, hesla, hashe stavu, ověřovací lístky — nikdy, ani zamaskované
  s tlačítkem „odhalit". U konfigurace ukaž jen „nastaveno / nenastaveno" a datum
  poslední změny, plus akci „přepsat hodnotu" (zapsat, ne přečíst).
- Hesla herních serverů: samostatná akce „zobrazit heslo" s časovým limitem a záznamem
  do auditu
- IP adresy a e-maily zkracuj v seznamech, plné jen v detailu

**Ochrana proti omylu:**

- Když se moderátor chystá potrestat sám sebe, kolegu moderátora nebo admina, ukaž to
  výrazně před potvrzením
- Zkušební režim jako trvalý globální proužek, aby nikdo nepotvrzoval akce v domnění,
  že se něco děje
- U hromadných akcí vždy vypiš, kolika objektů se to týká, číslem

## 11. Co nedělat

- ŽÁDNÁ generická administrační šablona. Konkrétně: nechci fialovo-modrý gradient
  v hlavičce, čtyři stejné kartičky s velkým číslem a ikonkou v kroužku, koláčový graf
  bez účelu, „Welcome back, Admin!" pozdrav, ani sloupcový graf tržeb.
- Žádná imitace Discordu. Aplikace je doplněk Discordu, ne jeho klon. Nekopíruj jeho
  barvy, tvary ani rozvržení.
- Žádný „hacker" nebo „cyberpunk" vzhled. Toto není bezpečnostní operační centrum. Žádné
  černé pozadí se zeleným monospace, neonové rámečky, mřížky ani terminálová estetika.
- Žádné dashboardy pro dashboardy. Každý graf musí odpovídat na otázku, kterou si
  moderátor reálně klade. Když nevíš jakou, graf tam nepatří.
- Žádná gamifikace administrace. Odznaky, série a body patří studentské zóně, ne do
  moderace. Moderování není zábava a nemá se tak tvářit.
- Žádné manipulativní vzory u nákupu bodů — odpočty, umělý nedostatek, předvybrané
  dražší balíčky, těžko dohledatelné zrušení.
- Žádné hluboké zanoření. Nic důležitého nesmí být dál než tři kliknutí od dashboardu.
- Žádné modály nad modály. Detail se otevírá v postranním panelu nebo na vlastní stránce,
  modál je jen pro potvrzení.
- Žádné nekonečné scrollování v administraci. Stránkování s viditelným počtem.
- Žádná ikonografie bez popisků v hlavní navigaci. Sbalený postranní panel může mít jen
  ikony, rozbalený musí mít text.
- Žádné surové technické názvy v rozhraní — žádné názvy proměnných, tabulek, ID kanálů
  ani anglické enum hodnoty tam, kde má být česká věta.

## 12. Co odevzdat

1. Design systém: barevná škála (světlá i tmavá), typografická stupnice, odstupňování
   povrchů a rámečků, stavové barvy se sémantikou, ikonografie stavů a závažností.
2. Komponenty: hustá tabulka s filtry a stránkováním, karta fronty s akcemi, karta
   serveru, řádek logu, ukazatel stavu, ukazatel rozpočtu, karta materiálu, položka
   peněženky, průběh nahrávání, potvrzovací dialogy ve třech stupních závažnosti,
   prázdné a chybové stavy, indikátor role a oprávnění.
3. Obrazovky v obou zónách, v tmavém i světlém režimu, na desktopu i mobilu: přednostně
   dashboard, moderační fronta, detail uživatele, prohlížeč logů, konfigurace moderace,
   IP banlist, audit přihlášení, přehled a detail herního serveru, rozcestník skladu,
   detail souboru, nahrávání, peněženka.
4. Popis navigačních toků: řešení incidentu od upozornění po vyřízení, ověření studenta
   od Discordu po web, nahrání materiálu od přetažení po vyplacení bodů, restart herního
   serveru.
5. Čeština v celém rozhraní, včetně mikrotextů, chybových hlášení a prázdných stavů.
   Piš věcně a lidsky, nikoho neinfantilizuj a nedělej si z ničeho legraci.

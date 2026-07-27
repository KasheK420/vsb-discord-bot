# Revize a doplněk promptu pro Claude Design

Navazuje na `2026-07-26-claude-design-prompt.md`. Vlož jako pokračování konverzace
s Claude Design — odkazuje na už navržené obrazovky a mění/doplňuje je.

---

Návrh je dobrý základ, ale potřebuje šest zásahů. Dva z nich mění věci, které jsi
už navrhl — přepracuj je, nepřidávej vedle.

## 1. ZMĚNA: dvě oddělené věci — přihlášení a ověření

Tohle je nejdůležitější oprava celého návrhu, protože jsi to sloučil do jednoho.
Jsou to **dva nezávislé mechanismy, které spolu nesouvisí a musí fungovat každý sám**:

| | **PŘIHLÁŠENÍ** | **OVĚŘENÍ** |
|---|---|---|
| Čím | Discord OAuth2 | univerzitní SSO (Apereo **CAS v3** — v zadání zmiňováno jako SAML, ale technicky je to CAS) |
| Odpovídá na otázku | „kdo jsi a co smíš" | „jsi opravdu student VŠB?" |
| Kdy se děje | při každém příchodu na web | jednou, a pak když se změní údaje |
| Kde začíná | tlačítko na webu | **v botovi i na webu** |
| Výsledek | relace + role | ověřený stav + přidělené role |

**Zahoď CAS přihlašovací obrazovku.** Do webu se člověk dostane výhradně přes
**Discord OAuth2**. Web si stáhne účet a role a tím zná identitu i oprávnění.

Co se z Discordu při přihlášení načte a UI to má umět zobrazit:
- Discord účet: jméno, avatar, ID
- Členství na našem serveru (kdo na něm není, dovnitř nesmí — navrhni pro to
  samostatnou obrazovku „nejsi členem serveru" s pozvánkou, ne chybu 403)
- **Seznam rolí**, ze kterých se odvozují všechna oprávnění
- Kdy uživatel na server vstoupil

### Ověření VŠB zůstává, a má dvě rovnocenné cesty

Po přihlášení Discordem uživatel **vidí svůj stav ověření** a může ho odtud zařídit.
Zároveň **musí dál fungovat stávající cesta z bota** — jednorázový odkaz s platností
15 minut, který si člověk vyžádá na Discordu. Obě cesty končí stejně a produkují
stejný výsledek; návrh nesmí jednu zvýhodnit tak, aby druhá vypadala rozbitě.

**Karta „Ověření VŠB" v profilu** — navrhni ji pro tři stavy:

1. **Ověřeno** — zelený stav. Ukaž: školní login (`abc0123`), jméno z univerzitní
   evidence, příslušnost (student / vyučující / absolvent), fakultu, datum ověření,
   a **které role z toho vyplynuly**. Akce: „ověřit znovu" (když se změnil ročník
   nebo se stal absolventem).
2. **Neověřeno** — neutrální, ne poplašný stav. Vysvětli, co ověření odemkne
   (přístup do skladu, studentské role, kanály fakulty), a dej **tlačítko
   „Ověřit přes VŠB"**, které rovnou spustí CAS tok z webu.
3. **Vypršelo / údaje se změnily** — jantarový stav. Ukaž, co se změnilo
   (např. `Student` → `Absolvent`) a co to znamená pro role.

**Průběh ověření z webu** — navrhni tyhle mezistavy, každý má svou obrazovku:
- odchod na univerzitní přihlášení (krátká stránka „přesměrováváme tě na VŠB",
  ať uživatel nemá pocit, že spadl na cizí web)
- návrat a ověřování lístku (vteřina až dvě)
- úspěch: co se propojilo a jaké role přibyly, s odkazem zpět do aplikace
- neúspěch: vypršelý lístek, odmítnuté přihlášení, technická chyba — každý s jiným
  textem a jinou nabídkou, co dál

**Průběh ověření z bota** (existující cesta, návrh ji musí respektovat): uživatel
dostane na Discordu jednorázový odkaz platný 15 minut, klikne, projde CAS a přistane
na potvrzovací stránce. **Tahle stránka je pro nepřihlášeného návštěvníka** — přišel
z e-mailu nebo z Discordu, na web se nikdy nepřihlásil. Nesmí ho tedy nutit
k přihlášení Discordem, aby se dozvěděl, že ověření prošlo. Navrhni ji jako
samostatnou, plnohodnotnou stránku mimo shell aplikace, s nabídkou „pokračovat na web"
až na konci.

**Nikdy nezobrazuj** hodnotu jednorázového lístku ani stav párování.

### Oprávnění se odvozují z rolí

Nahraď dřívější čtyři úrovně tímto — role jsou skutečné role na serveru:

| Role na Discordu | Co smí |
|---|---|
| bez ověření (jen `@everyone`) | přihlásí se, ale vidí jen výzvu „ověř se na Discordu" |
| `Student` / `Absolvent` / `Host` | veřejné zóny, peněženka, stahování, nahrávání |
| `Teacher` | navíc: označení u svých předmětů, možnost nechat materiál stáhnout |
| `MOD` | interní zóna ke čtení + moderační akce |
| `ADMIN` / `DEV` | vše včetně konfigurace, Cloudflare, Groq, nebezpečných operací |

Navrhni v profilu i v hlavičce **viditelný indikátor odvozených oprávnění**:
„přihlášen jako X · role `Student`, `FEI`, `3B` · přístup: veřejná zóna". Uživatel
musí pochopit, proč něco nevidí, aniž by se ptal.

Role se mohou změnit, zatímco je uživatel přihlášený. Navrhni pro to nenápadné
upozornění „tvoje role se změnily, obnov přihlášení" a stav, kdy někdo o přístup
přijde uprostřed práce — nesmí to vypadat jako chyba aplikace.

CAS v návrhu úplně nezmizí: v interní zóně zůstává **audit ověření** (kdo se kdy
ověřoval, s jakým výsledkem), protože ta data bot sbírá a moderátoři je potřebují
při podpoře. Jen to není přihlašovací cesta do webu.

## 2. ZMĚNA: rozděl studentskou část na oddělené aplikace

Tohle je největší výtka k dosavadnímu návrhu — **splynulo ti to do jedné velké
aplikace**. Student, který si přišel stáhnout skripta, nemá vidět nic o herních
serverech, a naopak.

Navrhni to jako **tři samostatné aplikace pod jedním střešním rozhraním**, každá
s vlastní navigací, vlastním domovem a vlastním barevným akcentem:

```
┌──┬──────────────────────────────────────────────────┐
│📚│  SKLAD — studijní materiály                       │
│💬│  KOMUNITA — profil, kredity, žebříčky, role       │
│🎮│  HRY — herní servery                              │
│──│                                                   │
│⚙️│  ADMINISTRACE (jen pro MOD a ADMIN)               │
└──┴──────────────────────────────────────────────────┘
```

Vlevo úzká svislá lišta jako přepínač aplikací (podobný princip, jakým se v Discordu
přepínají servery — ale **nekopíruj jeho vzhled**). Vedle ní teprve navigace zvolené
aplikace.

Co je společné napříč aplikacemi a zůstává v horní liště vždy:
- identita a avatar
- **peněženka s kredity** (je jedna pro všechno)
- přepínač světlý/tmavý
- notifikace

Co je vlastní každé aplikaci: navigace, domovská obrazovka, akcentní barva,
prázdné stavy, tón textů.

Administrace je čtvrtá aplikace ve stejném přepínači, ale vizuálně jasně odlišená
(hustší, střízlivější) a lidem bez role se v liště vůbec nezobrazí.

Navrhni také **rozcestník po přihlášení**, když uživatel nemá preferovanou aplikaci —
tři velké dlaždice s tím, co v každé najde.

## 3. NOVÉ: kreditový systém propojený s Discordem

Pracovní název „social credit system" (nadsázka odkazující na Čínu) — v rozhraní
to má být hravé, ale ne cynické. Body se **získávají za přínos komunitě**, nikdy se
neodebírají za trest.

### Dvě oddělené veličiny — toto je klíčové rozhodnutí návrhu

| | XP | Kredity |
|---|---|---|
| K čemu je | status, level, žebříček | utrácení ve skladu |
| Získává se | aktivitou na Discordu | levelem, nahráváním, nákupem |
| Utrácí se | **nikdy** | ano |
| Vidí ostatní | ano | ne |

Kdyby to byla jedna měna, stažení souboru by uživateli sebralo level a žebříček by
říkal „kdo nejmíň utrácí" místo „kdo je nejaktivnější". Návrh je musí vizuálně
odlišit natolik, aby si je nikdo nespletl — jiná ikona, jiná barva, jiné místo.

### Jak se XP a kredity získávají

Výchozí hodnoty k vyladění, ale návrh je má umět zobrazit konkrétně:

| Činnost | XP | Kredity | Omezení |
|---|---|---|---|
| Zpráva na Discordu | +1 | — | max 1× za 60 s |
| Obdržená reakce na tvou zprávu | +2 | — | max 20 denně |
| Meme/obrázek s 5+ reakcemi | +25 | +10 | 1× za zprávu |
| Denní návštěva | +5 | +10 | |
| Level up | — | +100 | |
| Hlas v místnosti | +1/10 min | — | jen když nejsi sám |
| **Nahraný materiál po schválení** | +50 | +30 až +150 | podle kvality |
| Tvůj materiál někdo stáhl | +2 | +5 | |
| Nákup | — | dle balíčku | |

Návrhový důsledek: **reakce, které dostaneš, váží víc než zprávy, které napíšeš.**
To je záměr — odměňuje se to, co ostatní ocenili, ne objem. Ať je to v rozhraní
vysvětlené, protože to lidi mění chování.

### Obrazovky, které k tomu patří (aplikace KOMUNITA)

- **Můj profil** — level s postupem k dalšímu, XP, kredity, odznaky, statistiky
  aktivity (zprávy, reakce, hlasové minuty), moje role, moje nahrané materiály
- **Peněženka** — zůstatek, historie transakcí se znaménkem a barvou, kredity
  v úschově čekající na schválení materiálu, „jak vydělat víc"
- **Žebříčky** — podle XP, podle nahraných materiálů, podle obdržených reakcí.
  Tři samostatné, ne jeden složený. Vlastní pozice vždy viditelná, i když je stá.
- **Jak to funguje** — otevřeně vysvětlená pravidla zisku. Neprůhledná ekonomika
  vyvolá podezření, že je zmanipulovaná.

### Čeho se v návrhu vyvarovat

**Neodebírej kredity za prohřešky.** Nabízí se to („social credit"), ale vytváří to
dvojí trest a pocit, že se dá chování koupit. Moderační zásah ať ovlivní nanejvýš
násobič zisku po dobu trestu — a i to ať je viditelné a časově omezené.

**Nedělej z farmení jediný způsob.** Rozhraní má ukazovat, že se kredity dají získat
i jednorázově kvalitním materiálem, ne jen dlouhodobým sezením na Discordu.

## 4. NOVÉ: modulární tvorba Discord zpráv a role panelů

Dnes se panely s výběrem rolí definují v kódu. Admin je má umět postavit na webu.
**Inspiruj se tím, co umí MEE6** — jeho editor vlastních zpráv a reaction rolí je
dobrý referenční bod.

### 4.1 Editor embedů — nejdůležitější obrazovka administrace

Dvousloupcové rozvržení: vlevo formulář, vpravo **živý náhled, který vypadá přesně
jako Discord**. Ne přibližně — přesně, včetně šířky, odsazení, barevného proužku
vlevo, velikostí písma a toho, jak Discord zalamuje.

Editovatelné části embedu: barva proužku, autor (jméno, ikona, odkaz), nadpis
a jeho odkaz, popis (s podporou Discord markdownu), pole (název, hodnota, inline
ano/ne, přetahovatelné pořadí), velký obrázek, náhledový obrázek, patička, časové
razítko.

Rozhraní musí hlídat a **zobrazovat limity Discordu průběžně**, ne až při uložení:
nadpis 256 znaků, popis 4096, pole nejvýš 25, hodnota pole 1024, celkem 6000.
Navrhni to jako nenápadné počítadlo u každého pole, které zčervená až u hranice.

Vlož podporu **proměnných** — `{user}`, `{server}`, `{počet_členů}`, `{role}` —
s našeptávačem a s tím, že se v náhledu vykreslí ukázkovou hodnotou.

### 4.2 Stavebnice interaktivních prvků

Pod embedem se skládají řádky komponent. Discord dovolí 5 řádků, v každém buď
5 tlačítek, nebo 1 rozbalovací menu — návrh to musí vynutit vizuálně (do plného
řádku prostě nejde přidat další prvek).

**Tlačítko:** popisek, emoji, styl (šedé / modré / zelené / červené / odkaz),
a co dělá — přidat roli, přepnout roli, otevřít odkaz, otevřít ticket, spustit
vlastní akci.

**Rozbalovací menu:** placeholder, minimum a maximum voleb, a položky (popisek,
popis, emoji, přiřazená role). Přepínač **„výběr je výlučný"** — u fakulty chceš,
aby nová volba nahradila starou; u her ne.

Navrhni k tomu **knihovnu šablon**: hotové předlohy „výběr fakulty", „výběr ročníku",
„herní role", „pravidla s potvrzením", „ticket panel". Admin začne šablonou a upraví,
ne od prázdné plochy.

### 4.3 Správa publikovaných panelů

Seznam všeho, co bot na server poslal: název, kanál, typ, počet rolí, kdy vytvořeno,
kolikrát na to lidé klikli. Akce: upravit (a znovu publikovat na stejné místo),
duplikovat, přesunout do jiného kanálu, zrušit publikaci.

Návrh musí počítat s tím, že **úprava mění existující zprávu na Discordu**. Ať je
před uložením jasné, jestli se edituje živá zpráva, nebo se vytváří nová.

### 4.4 Další věci ve stylu MEE6, které do stavebnice patří

- **Uvítací a rozlučkové zprávy** — embed + kam se pošle + proměnné
- **Automatické role při vstupu**
- **Plánované a opakované zprávy** — např. připomínka zkouškového každé pondělí
- **Vlastní příkazy** — spouštěč a odpověď (embed nebo text)
- **Reakce na klíčová slova**
- **Rank karta** — vzhled obrázku s levelem, který bot posílá

Návrh nemusí rozkreslit všechno do detailu, ale **informační architektura s tím musí
počítat**, aby to nebylo později přišroubované bokem.

## 5. NOVÉ: Cloudflare v administraci

Samostatná sekce pod ZABEZPEČENÍ, výhradně pro `ADMIN`. Pracuje s API klíčem
omezeným jen na naši doménu — návrh to má dát najevo („tento klíč má přístup pouze
k zóně vsb-discord.cz").

Obrazovky:

- **Firewall a bany** — IP pravidla (už navrženo), plus jejich stav propsání
- **GEO blokace** — mapa nebo seznam zemí s přepínači povoleno/blokováno.
  Cílový stav: povolena Evropa bez Ukrajiny, Běloruska a Ruska. Návrh musí zvládnout
  ukázat, kolik zemí je povoleno a co se stane s návštěvníkem odjinud. Přidej
  varování, když někdo chce zablokovat Česko nebo Slovensko.
- **Provoz a útoky** — požadavky za období, kolik zablokoval firewall, odkud,
  nejčastěji napadané cesty. Toto je jediné místo v celé aplikaci, kde graf dává
  smysl bez ptaní.
- **Cache** — poměr trefy do cache, tlačítko vymazat (s potvrzením a odhadem dopadu)
- **Stav zóny** — certifikát a jeho platnost, DNS záznamy jen ke čtení, stav tunelu

Kritické pro návrh: **nikdy nezobrazuj hodnotu API klíče.** Jen „nastaven / chybí",
datum poslední změny, jaká má oprávnění a tlačítko „přepsat" (zapsat, ne přečíst).
A ukaž, když klíč nemá potřebné oprávnění — s konkrétním návodem, co v Cloudflare
doplnit.

## 6. NOVÉ: Groq a náklady na AI

Rozšiř dřívější obrazovku „AI a náklady" o skutečné napojení na Groq:

- **Útrata** vůči měsíčnímu rozpočtu, s prahem varování a projekcí, kdy dojde
- **Rozpad podle účelu** (moderace, odpovědi, překlady, uvítací básničky) a podle
  modelu — dvě různá dělení téhož čísla, obě užitečná
- **Živý seznam dostupných modelů** načtený z Groq, s cenou za vstup a výstup,
  rychlostí a velikostí kontextu. Návrh musí umět **označit model, který zmizel** —
  Groq modely vyřazuje k oznámenému datu a pak vrací chybu.
- **Záložní řetězec modelů** — přetahovatelné pořadí, na které se přepne, když
  hlavní model selže
- **Poslední volání** — čas, model, účel, tokeny, cena, latence, úspěch/chyba
- **Co se stane při vyčerpání rozpočtu** — napsané přímo u ukazatele, ne
  v dokumentaci: moderace přestane používat AI a zprávy jdou do fronty k ručnímu
  posouzení

Návrh musí počítat i se stavem **„klíč nefunguje"** a **„model byl vyřazen"** —
obojí se reálně stalo a moderátor musí hned vidět proč.

## 7. NOVÉ: katalog předmětů a vyučujících s hodnocením

Katalog předmětů, oborů a vyučujících se **naplní automaticky crawlerem** ze
školních stránek — popisy předmětů, sylaby, kdo je učí, na které fakultě a katedře.

To má zásadní návrhový důsledek, který změní obrazovky skladu: **předměty existují
dřív než soubory.** Katalog není vedlejší produkt nahrávání, je to páteř celé
studentské části. Student přijde hledat „Matematická analýza 1" a najde ji vždy —
i když k ní zatím nikdo nic nenahrál.

### Skutečná data, se kterými návrh počítá

Crawler je hotový a ověřený na živých datech. Pro jeden akademický rok:

| | Počet |
|---|---|
| studijní programy | **155** |
| studijní plány | **241** |
| unikátní předměty | **4 000 – 8 000** |
| sekcí sylabu u jednoho předmětu | **15 – 17** |
| vyučujících u jednoho předmětu | až **9** |

Struktura jednoho předmětu, jak ji dostaneme:
- **kód** ve tvaru `470-2110/05` (katedra–číslo/**verze**), zkratka `MA1`, název
- metadata: garantující katedra, kredity, garant, úroveň studia, jazyk výuky,
  **rok zavedení**, **rok zrušení**, určeno pro fakulty a typy studia
- **vyučující**: jméno a příznaky **cvičící** / **přednášející** (rozlišené!)
- **16 sekcí sylabu**: Anotace, Cíle předmětu, Vyučovací metody, Povinná literatura,
  Doporučená literatura, Další studijní materiály, Forma ověření výsledků,
  E-learning, Další požadavky, Prerekvizity, Korekvizity, **Osnova předmětu**,
  Podmínky absolvování, Výskyt ve studijních plánech, Hodnocení výuky

### Tři důsledky, které musí návrh vyřešit

**1. Týž předmět má v různých plánech jiné hodnoty.** Kredity, zakončení, ročník
i semestr nejsou vlastností předmětu, ale **vazby předmět↔plán**. Matematická
analýza 1 je v **160 studijních plánech** a leckde jinak.

Rozhraní tedy nesmí ukázat jedno globální číslo. Když je student přihlášený a známe
jeho fakultu a ročník, ukaž **jeho hodnoty** („ve tvém programu: 6 kreditů,
zakončení Zk, 1. ročník ZS") a ostatní varianty nabídni pod tím. Když ho neznáme,
ukaž rozptyl („4–7 kreditů podle programu"), ne průměr.

**2. Předmět má verzi a verze se mění.** `470-2110/05` se příští rok může stát
`/06`. Kdyby materiály visely na plné verzi, po aktualizaci katalogu by student
u nové verze neviděl nic a starší materiály by osiřely.

Návrh proto musí pracovat s předmětem jako s **kontinuitou napříč verzemi**
(`470-2110`), a verzi ukazovat jako údaj, ne jako identitu. U staršího materiálu
ať je vidět, ke které verzi vznikl. Přidej stav pro **zrušený předmět** (má
vyplněný rok zrušení) — nemá zmizet, ale má být označený jako dobíhající.

**3. Sylabus je 16 sekcí, ne odstavec.** Návrh ho nesmí vysypat pod sebe.
Navrhni strukturu, kde je nahoře to, co student hledá nejčastěji (**Anotace**,
**Osnova**, **Podmínky absolvování**, **Povinná literatura**), a zbytek je
rozbalitelný. Sekce bývají různě dlouhé i prázdné — počítej s obojím.

### Hledání

Student hledá předmět třemi způsoby a všechny musí fungovat v jednom poli:
- **zkratkou** — `MA1` (nejčastější)
- **kódem** — `470-2110`
- **názvem** — „matematická analýza", i bez diakritiky a s překlepem

Návrh napovídání má u výsledku ukázat zkratku, kód, název a fakultu naráz —
zkratky se napříč fakultami opakují.

### Osobní údaje vyučujících

Crawler sbírá i **osobní čísla** vyučujících (interní identifikátor typu `BOU10`).
Ta se **nikde nezobrazují** — slouží jen k párování záznamů uvnitř systému, aby
šly rozlišit dva vyučující téhož jména. Veřejně jde jen jméno, katedra a předměty,
tedy to, co škola sama zveřejňuje.

Rozlišení **cvičící vs. přednášející** naopak využij — u hodnocení dává smysl
hodnotit zvlášť přednášky a zvlášť cvičení, protože je často vedou jiní lidé
a student má na každé jiný názor.

### Detail předmětu — přepracovat

Rozšiř dřívější návrh o data z katalogu:
- kód a plný název, fakulta, katedra, kredity, semestr, forma zakončení
- oficiální popis a sylabus (z crawleru, jasně označené jako převzaté ze školy)
- kdo předmět učí (odkazy na profily vyučujících)
- **hodnocení předmětu** — souhrn i rozpad
- materiály ve skladu, seskupené podle typu
- tlačítko sledovat, diskuzní vlákno

Prázdný stav je tady důležitý: předmět bez materiálů má vypadat jako **pozvánka
k nahrání** („k tomuhle předmětu tu zatím nic není — buď první, +N kreditů"),
ne jako chyba.

### Profil vyučujícího

Jméno, katedra, předměty které učí, kontakt (jen to, co je veřejné na školním webu),
materiály k jeho předmětům, a hodnocení.

### Hodnocení — nejcitlivější část celé aplikace

Hodnotí se **skutečné, jmenovitě identifikovatelné osoby**. Špatně navržené
rozhraní z toho udělá pranýř a přinese komunitě problém. Návrh to musí aktivně
bránit, ne jen doufat.

Pravidla, která má rozhraní vynutit a zviditelnit:

1. **Strukturované škály, ne volný text jako hlavní obsah.** Navrhni čtyři
   nezávislé osy hodnocené 1–5, každá s vysvětlením, co znamená krajní hodnota:
   - náročnost předmětu
   - srozumitelnost výkladu
   - férovost zkoušení
   - ochota poradit a komunikovat

   Data rozlišují **cvičícího** a **přednášejícího** — u předmětu, kde to jsou
   různí lidé, ať jde hodnotit každá role zvlášť. Student má na přednášky a na
   cvičení běžně jiný názor a slévat to do jednoho čísla informaci ničí.

   Volný komentář může být doplněk, ale nesmí být to první, co člověk vidí.
   Číselné osy se hůř zneužívají k útoku a líp se z nich čte trend.

2. **Souhrn se nezobrazí pod určitým počtem hodnocení.** Průměr ze dvou hodnocení
   je hodnota, která uškodí, ne informace. Navrhni stav „zatím málo hodnocení
   (3 z 5 potřebných)" a co uživatel uvidí místo čísla.

3. **Vždy ukaž rozdělení, ne jen průměr.** Sloupečky 1–5. Předmět s hodnocením
   3,0 poskládaným ze samých trojek je něco úplně jiného než ze samých jedniček
   a pětek — a to druhé je informace, kterou student potřebuje.

4. **Jeden člověk, jedno hodnocení na dvojici předmět+vyučující**, s možností ho
   změnit. Hodnotit smí jen **ověřený student** (viz sekce 1).

5. **Kontext akademického roku.** Hodnocení staré pět let ať je viditelně starší
   a ať jde filtrovat. Vyučující se mění.

6. **Nahlášení hodnocení** u každého záznamu, mířící do interní zóny. Navrhni
   moderační frontu i pro tohle — stejná ergonomie jako u zpráv a materiálů.

7. **Právo na reakci.** Navrhni stav, kdy se vyučující ozve. Nemusí být hotová
   funkce, ale informační architektura s tím musí počítat, jinak se to bude
   dolepovat pod tlakem.

Tón textů kolem hodnocení ať je věcný a dospělý. Žádné „zničte je" ani hravé
formulace — tohle je jediná část aplikace, kde humor škodí.

### Interní zóna: správa katalogu

Crawler běží několik hodin (drží 1 požadavek za sekundu, protože jde o produkční
systém univerzity) a spouští se jednou za semestr, ne denně. Návrh tomu má
odpovídat — je to dávková úloha, ne živý přenos.

- **Stav běhu**: kdy naposled, jak dlouho trval, kolik programů/plánů/předmětů
  prošlo, kolik přibylo, změnilo se a zmizelo. U běžícího crawlu průběh po krocích.
- **Přehled změn od minula** — co je nové, co se přejmenovalo, co dostalo rok
  zrušení. Tohle admin reálně čte, protože podle toho ví, co se stalo se
  studijními plány.
- **Chyby** — předměty, které se nepodařilo stáhnout nebo rozparsovat. Server
  vrací i pro neexistující předmět odpověď 200, takže „nenalezeno" je stav, který
  se pozná až podle prázdného obsahu — návrh to má umět zobrazit jako varování,
  ne jako pád.
- **Ruční úprava záznamu** — crawler nesežene všechno správně a některé programy
  na svůj studijní plán vůbec neodkazují
- **Slučování duplicit vyučujících** (různé zápisy téhož jména)
- Fronta nahlášených hodnocení

## 8. ZMĚNA: provozovatelem je spolek, kredity nejsou zboží

**Zahoď obrazovku „koupit kredity" s balíčky.** Projekt neprovozuje soukromá osoba,
ale **zapsaný spolek** (česká forma neziskové organizace s vlastním IČO). To mění
model peněz i to, jak o něm rozhraní mluví.

### Rozdíl, který musí být z návrhu zřejmý

Není to e-shop s virtuální měnou. Je to **členství ve spolku**, se kterým jsou
spojené členské výhody.

| Špatně (prodej) | Správně (členství) |
|---|---|
| „Kup 2000 kreditů za 200 Kč" | „Staň se členem spolku — 200 Kč na rok" |
| balíčky s cenou za kus | jeden roční příspěvek |
| převodní tabulka peníze → kredity | výčet členských výhod, kredity jsou jednou z nich |
| košík a pokladna | přihláška ke členství |

Rozhraní tedy **nesmí nikde obsahovat převodní kurz** mezi korunami a kredity, ani
nákup po množstvích. Kdo platí, **vstupuje do spolku**; kredity dostává jako jednu
z výhod, ne jako zakoupené zboží.

### Tři úrovně účasti

Navrhni je jako jasně odlišené, ne jako ceník se sloupci:

1. **Uživatel** — přihlášený Discordem, ověřený VŠB. Zdarma. Kredity si vydělává
   aktivitou a nahráváním materiálů. Tohle je plnohodnotný stav, ne „free verze" —
   návrh nesmí vyvolávat pocit, že bez placení je člověk občan druhé kategorie.
2. **Člen spolku** — platí roční členský příspěvek. Navíc dostává měsíční příděl
   kreditů, odznak, barevnou roli na Discordu a **hlas na členské schůzi**.
3. **Podporovatel** — přispěje jednorázově bez členství. Dostane poděkování
   a jméno na stránce podporovatelů, žádné kredity.

To právo hlasovat je u spolku skutečné a stojí za to ho v návrhu zdůraznit —
odlišuje členství od předplatného líp než jakákoli výhoda.

### Stránka „Spolek"

Nahoře **otevřený rozpočet**: kolik provoz reálně stojí (úložiště, VPS, doména, AI)
a jak je pokrytý. Tohle je hlavní obsah, ne vedlejší graf. U neziskovky to není
marketing, ale doklad, že se vybírá na náklady.

Pod tím přihláška ke členství a možnosti platby — žádná z nich nesmí vypadat jako
ta „správná":
- **QR kód k naskenování** pro převod na účet spolku (v Česku nejrozšířenější
  a bez poplatků — navrhni ho jako plnohodnotnou variantu, ne poslední v seznamu)
- platební karta
- externí platforma typu Ko-fi
- krypto (okrajové, ale ať tam je)

### Povinná identita spolku v rozhraní

Spolek je právnická osoba a musí být v aplikaci dohledatelný. Navrhni v patičce
a na samostatné stránce:
- název spolku, **IČO**, sídlo, spisová značka u rejstříkového soudu
- **stanovy** ke stažení
- výroční zpráva o hospodaření
- kontakt a jméno statutárního orgánu
- zásady zpracování osobních údajů — **správcem je spolek**, ne fyzická osoba

Tyhle odkazy nemají být schované v drobném písmu. U neziskovky, která vybírá peníze
od studentů, je dohledatelnost součástí důvěryhodnosti.

### Stránka členů a podporovatelů

Zeď jmen s možností zůstat anonymní. Věcně a vděčně, **bez úrovní typu
„bronzový / zlatý sponzor"** — to z členství dělá ceník a popírá celý model.

### Stav v profilu

Karta „Členství" — od kdy, do kdy platí, jaký příspěvek, kdy se obnovuje, odkaz
na správu a na **ukončení členství**. Vystoupit musí být stejně snadné jako
vstoupit a nesmí se schovávat. Navrhni i stav „členství brzy vyprší" a „vypršelo"
(kredity nasbírané dřív zůstávají, jen přestane chodit měsíční příděl).

### Administrace: správa členské základny

V interní zóně přibude sekce **Spolek** (jen pro `ADMIN`):
- seznam členů, stav zaplacení, datum vzniku a konce členství
- přijaté příspěvky a dary, spárované platby vs. nespárované
- evidence pro výroční zprávu
- ruční potvrzení platby, která dorazila převodem (párování podle variabilního
  symbolu — navrhni obrazovku, kde admin dopáruje, co automat nepoznal)

---

## Shrnutí toho, co se mění oproti prvnímu návrhu

1. **Přihlášení a ověření jsou dvě různé věci.** Do webu se vchází přes Discord
   OAuth2; ověření VŠB přes CAS zůstává jako samostatná funkce se dvěma vstupy
   (z webu i stávajícím jednorázovým odkazem z bota) a se stavovou kartou v profilu.
2. Studentská část = **tři oddělené aplikace** (Sklad / Komunita / Hry) v přepínači,
   ne jedna splynulá plocha. Administrace jako čtvrtá.
3. **XP a kredity jsou dvě různé veličiny** a nesmí se plést.
4. Přidat **editor embedů a stavebnici role panelů** ve stylu MEE6, s přesným
   živým náhledem.
5. Přidat sekci **Cloudflare** (firewall, GEO, provoz, cache) pro adminy.
6. Rozšířit **AI a náklady** o skutečné napojení na Groq včetně stavů selhání.
7. Přidat **katalog předmětů a vyučujících** plněný crawlerem, s hodnocením na
   strukturovaných škálách. Předměty existují dřív než soubory — katalog je páteř
   studentské části, ne vedlejší produkt nahrávání.

8. **Provozovatelem je zapsaný spolek, ne soukromá osoba.** Nákup kreditů se ruší
   a nahrazuje **členstvím ve spolku** s ročním příspěvkem, kde jsou kredity jednou
   z členských výhod (spolu s hlasem na členské schůzi). Rozhraní nesmí nikde
   obsahovat převodní kurz koruny → kredity ani nákup po množstvích. Ekonomika musí
   fungovat i pro nečlena, který si kredity vydělá výhradně přínosem — návrh nesmí
   vzbuzovat dojem, že bez placení je člověk uživatel druhé kategorie. K tomu
   povinná identita spolku (IČO, sídlo, stanovy, výroční zpráva) a v administraci
   správa členské základny.

Vše ostatní z prvního zadání platí — zejména zákaz generické administrační šablony,
odstupňované potvrzování destruktivních akcí, a čeština v celém rozhraní.

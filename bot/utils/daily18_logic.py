# bot/utils/daily18_logic.py
#
# Čistá logika denních příspěvků do 18+ místností. Bez sítě, bez Discordu,
# bez databáze — všechno tady jde otestovat a taky se to testuje.
#
# Nejdůležitější věc v tomhle souboru je `je_zakazany`. Zbytek jsou drobnosti
# kolem plánování a deduplikace; tohle jediné rozhoduje o tom, jestli bot pošle
# na univerzitní server něco, co tam nesmí být ani omylem.
#
# Proč se filtruje až po stažení, a ne dotazem
# --------------------------------------------
# Danbooru nepřihlášeným povoluje **dva tagy na dotaz** (ověřeno 2026-08-03,
# tříslovný dotaz vrátí prázdno). Vyloučit celý blocklist přes URL tedy nejde
# ani teoreticky. Odpověď ale nese kompletní `tag_string`, takže se filtruje
# tady — což je lepší i nezávisle na tom limitu: seznam je ve verzovaném kódu
# a ne v URL, kterou někdo omylem zkrátí, a platí stejně pro všechny zdroje.
from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime

# --------------------------------------------------------------------------- #
# Zakázaný obsah
# --------------------------------------------------------------------------- #

#: Tagy, po kterých se příspěvek zahodí bez dalšího zkoumání.
#:
#: První skupina je právní, ne otázka vkusu. Booru zdroje včetně Danbooru
#: hostují kreslený obsah tagovaný `loli`/`shota` a **v ČR spadá i kreslená
#: dětská pornografie pod §192 trestního zákoníku** — na rozdíl od Japonska
#: nebo části USA, odkud ty weby a návody k nim pocházejí. Automat bez tohohle
#: filtru takový obrázek dřív nebo později pošle, a to na server, který je přes
#: SSO navázaný na VŠB.
#:
#: Druhá skupina je zvěrstva a třetí vkus. Ty jdou klidně upravit; první ne.
ZAKAZANE_TAGY = frozenset(
    {
        # --- právní: nedotýkat se ---
        "loli",
        "lolicon",
        "loli_dominance",
        "shota",
        "shotacon",
        "toddlercon",
        "child",
        "infant",
        "baby",
        "preteen",
        "underage",
        "age_regression",
        "aged_down",
        "young_child",
        "young",
        "toddler",
        "kindergarten",
        "elementary_school",
        "elementary_school_student",
        # --- zvěrstva ---
        "bestiality",
        "zoophilia",
        "necrophilia",
        "guro",
        "gore",
        "snuff",
        "amputee",
        "cannibalism",
        # --- vkus, tohle si klidně uprav ---
        "scat",
        "coprophagia",
        "vomit",
        "emetophilia",
        "urination",
        "watersports",
    }
)

#: Kořeny, kterými zakázaný tag začíná.
#:
#: Přesná shoda podle množiny výš nestačí — tagy se skládají (`loli_dominance`,
#: `shotacon`, `aged_down_female`) a ty tvary by minula. Hledat kořen jako
#: podřetězec kdekoli je ale zas moc: **`hololive` obsahuje `loli`**, a protože
#: je to jedna z nejčastějších značek vůbec, sonda na 300 skutečných příspěvcích
#: (2026-08-03) kvůli tomu zahodila 17 z nich.
#:
#: Správně je něco mezi: tag je zakázaný, když **celý tag nebo některá jeho
#: část oddělená podtržítkem začíná** jedním z těchhle kořenů. Booru tagy jsou
#: slova spojená podtržítkem, takže „začíná na" odpovídá tomu, jak vznikají.
#:
#:   shotacon        → část „shotacon" začíná na „shota"     → zakázáno
#:   loli_dominance  → část „loli"                            → zakázáno
#:   aged_down_face  → celý tag začíná na „aged_down"         → zakázáno
#:   hololive        → část „hololive" na „loli" nezačíná     → projde
#:   lollipop        → „loll" ≠ „loli"                        → projde
ZAKAZANE_KORENY = (
    "loli",
    "shota",
    "toddler",
    "aged_down",
    "underage",
    "preteen",
    "guro",
    "bestial",
    "zoophil",
    "necrophil",
    "snuff",
    "scat",
)


def _tokeny(tag_string: str) -> list[str]:
    """Rozseká tag string na jednotlivé tagy. Booru zdroje je dělí mezerami."""
    return [t for t in re.split(r"[\s,]+", (tag_string or "").lower()) if t]


def je_zakazany_tag(tag: str) -> str | None:
    """Return the matching shared hard-block reason for one tag-like value.

    The canonical form accepts both booru underscores and RedGIFs' human
    readable tags while keeping the original collection as the single source
    of legal and extreme-content rules.
    """
    normalized = unicodedata.normalize("NFKC", str(tag or "")).casefold().strip()
    normalized = re.sub(r"[\s,/_()\[\]{}<>-]+", "_", normalized).strip("_")
    return _tag_je_zakazany(normalized)


def _tag_je_zakazany(tag: str) -> str | None:
    """Kořen, kterým tag (nebo jeho část) začíná, nebo ``None``."""
    if tag in ZAKAZANE_TAGY:
        return tag
    # Závorky odděluji taky — Danbooru dává do jmen autorů tvary jako
    # `kuri_(neko_shota_ten)` a bez toho by „shota" uvnitř závorky uteklo.
    casti = [tag, *re.split(r"[_()]+", tag)]
    for cast in casti:
        for koren in ZAKAZANE_KORENY:
            if cast.startswith(koren):
                return f"{tag} (začíná na {koren!r})"
    return None


def je_zakazany(tag_string: str) -> str | None:
    """Vrátí tag, kvůli kterému se příspěvek zahodí, nebo ``None``.

    Vrací důvod a ne jen ``bool`` schválně: jde do logu, takže při falešném
    poplachu je vidět, který tag zabral, místo aby se hádalo, proč se dnes nic
    neposlalo.

    Prázdný vstup je **zakázaný**. Příspěvek bez tagů je příspěvek, o kterém
    nic nevíme, a u tohohle obsahu je „nevím" totéž co „ne".
    """
    tokeny = _tokeny(tag_string)
    if not tokeny:
        return "žádné tagy (o obsahu nic nevíme)"

    for tag in tokeny:
        duvod = _tag_je_zakazany(tag)
        if duvod:
            return duvod
    return None


#: Tagy, ze kterých je poznat kočkoholka. „Kočkoholka dne" musí mít aspoň jeden
#: z nich — booru dotaz (`cat_girl` / `nekomimi`) sám nestačí, protože tagování
#: bývá nepřesné. Danbooru používá `cat_girl`, Konachan a yande.re `nekomimi`;
#: ostatní jsou společné.
KOCKOHOLKA_TAGY = frozenset({"cat_girl", "cat_ears", "nekomimi", "cat_tail", "animal_ear_fluff"})


def je_kockoholka(tag_string: str) -> bool:
    """Má příspěvek aspoň jeden tag, ze kterého je vidět kočičí uši/ocas?"""
    return bool(KOCKOHOLKA_TAGY.intersection(_tokeny(tag_string)))


def je_pouzitelny(
    *,
    tag_string: str,
    rating: str | None,
    file_url: str | None,
    banned: bool = False,
    deleted: bool = False,
    vyzaduj_kockoholku: bool = False,
) -> str | None:
    """Celkové posouzení jednoho příspěvku. ``None`` = smí ven.

    Kromě tagů kontroluje i to, co booru zdroje hlásí samy: smazané a zabanované
    příspěvky se přes API pořád vracejí, jen bez použitelného souboru — a `banned`
    tam bývá právě u toho, co moderace shodila jako problémové.

    Chybějící rating je **zamítnutý**: o příspěvku bez ratingu nic nevíme.
    """
    if banned:
        return "příspěvek je na zdroji zabanovaný"
    if deleted:
        return "příspěvek je na zdroji smazaný"
    if not file_url:
        return "chybí soubor"
    if not str(file_url).lower().startswith("https://"):
        return "soubor není přes https"
    if rating is None or str(rating).lower() not in {"e", "explicit", "q", "questionable"}:
        return f"nečekaný rating {rating!r}"
    zakazany = je_zakazany(tag_string)
    if zakazany is not None:
        return zakazany
    if vyzaduj_kockoholku and not je_kockoholka(tag_string):
        return "chybí kočkoholčí tag"
    return None


# --------------------------------------------------------------------------- #
# Plánování
# --------------------------------------------------------------------------- #


def ma_se_poslat(
    *,
    ted: datetime,
    hodina: int,
    posledni: date | None,
) -> bool:
    """Je čas na dnešní příspěvek?

    Rozhoduje se podle **data posledního odeslání**, ne podle uplynulého času.
    Kdyby se počítalo „24 hodin od minula", každý restart nebo zpoždění by se
    do dalšího dne nasčítalo a příspěvek by se každý den posouval o kus dál.
    Takhle se pošle první běh po dané hodině, a když bot půl dne stál, dožene
    to hned — ale právě jednou.
    """
    if ted.hour < hodina:
        return False
    return posledni != ted.date()


def dedup_klic(zdroj: str, ident: str | int) -> str:
    """Klíč pro zapamatování, co už bylo posláno.

    Prefix zdroje je tam proto, že ID se mezi weby překrývají — Danbooru
    a Konachan mají oba post číslo 12345 a bez prefixu by jeden zablokoval
    druhý.
    """
    return f"{zdroj}:{ident}"


# --------------------------------------------------------------------------- #
# Zajímavost pod příspěvkem
# --------------------------------------------------------------------------- #

#: Témata, která se do zábavného kanálu nehodí.
#:
#: API na „zajímavosti" vrací i věci jako „98 % vražd a znásilnění spáchá blízký
#: člen rodiny" — vedle vtipného porna nevkusné až urážlivé (a přesně tohle
#: přišlo při první ostré zkoušce 2026-08-03). Zajímavost je ozdoba, takže když
#: se netrefí, prostě se zkusí jiná; zahodit jich devět z deseti nic nestojí.
#:
#: Dvě skupiny, protože jedno pravidlo na obojí nestačí. Slova níž jsou krátká
#: a schovávají se v neškodných výrazech — `dead` v `deadline`, `war` v `warm`,
#: `kill` v `skill`. Ta se hledají jako **celé slovo**.
POCHMURNA_SLOVA = frozenset(
    {
        "kill",
        "kills",
        "killed",
        "killing",
        "killer",
        "killers",
        "dead",
        "death",
        "deaths",
        "die",
        "died",
        "dies",
        "dying",
        "war",
        "wars",
        "warfare",
        "abuse",
        "abused",
        "abusive",
        "assault",
        "assaulted",
        "victim",
        "victims",
        "disease",
        "diseases",
        "corpse",
        "corpses",
        "bomb",
        "bombs",
        "bombing",
    }
)

#: Tyhle jsou naopak jednoznačné — nic neškodného jimi nezačíná, takže stačí
#: shoda na začátku slova a pokryje se tím i množné číslo a odvozeniny.
POCHMURNE_PREFIXY = (
    "murder",
    "rape",
    "rapist",
    "suicid",
    "genocid",
    "holocaust",
    "massacr",
    "tortur",
    "terroris",
    "cancer",
    "starvation",
    "execution",
    "drown",
    "slaver",
    "nazi",
    "pedophil",
    "molest",
)


def je_fakt_vhodny(text: str) -> bool:
    """Hodí se tahle zajímavost pod zábavný příspěvek?

    Hledá se v angličtině, protože filtr běží **před** překladem — v tu chvíli
    je text ještě v originále a filtrovat až překlad by přidalo další způsob,
    jak se minout.
    """
    if not text or not text.strip():
        return False
    slova = [w for w in re.split(r"[^a-z]+", text.lower()) if w]
    for slovo in slova:
        if slovo in POCHMURNA_SLOVA:
            return False
        for prefix in POCHMURNE_PREFIXY:
            if slovo.startswith(prefix):
                return False
    return True

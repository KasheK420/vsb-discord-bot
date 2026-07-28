# bot/utils/ticket_transcript.py
#
# Přepis ticketů: čistá část (bez Discordu a bez databáze).
#
# PROČ TENHLE MODUL EXISTUJE
# --------------------------
# Do 29. 7. 2026 se do `support_ticket_messages` zapisovaly jen čtyři události
# životního cyklu (open / claim / close / reopen). Vlastní rozhovor člena
# s týmem nikde nezůstal, takže „přečíst si ticket“ na webu znamenalo otevřít
# Discord. Listener `on_message` v ticket cogu to mění — a protože běží na
# KAŽDÉ zprávě na tříapůltisícovém serveru, je všechno, co jde spočítat bez
# I/O, tady: čisté funkce se dají otestovat a hlavně se dají číst.
#
# CO SE UKLÁDÁ A CO NE (rozhodnuto se zadavatelem)
# ------------------------------------------------
#   ukládá se:  text zprávy, id autora, čas, u příloh NÁZEV a ODKAZ
#   neukládá se: obsah souborů, editace zpráv, reakce, smazání
#
# Přílohy jdou do TÉŽE řádky jako text, ne do vlastního `kind='attachment'`.
# Důvod: příloha bez věty, která k ní patří, nedává smysl („tady to je“ +
# screenshot jsou jedna myšlenka), a dvě řádky se stejným autorem a časem se
# na webu musí zase spojovat, aby bublina nevypadala rozseknutá. Jedna zpráva
# = jeden řádek je zároveň to, co dělá retenci a mazání triviálním.
#
# ODKAZY NA PŘÍLOHY MAJÍ OMEZENOU ŽIVOTNOST. Discord od roku 2024 podepisuje
# CDN adresy (`?ex=&is=&hm=`) a po zhruba 24 hodinách je odmítá. Ukládáme je
# celé, protože bez podpisu nefungují vůbec, ale web u nich musí říct, že
# starší odkaz nemusí otevřít nic — jinak to vypadá jako rozbitá aplikace.
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

# --------------------------------------------------------------------------- #
# Druhy záznamů (`support_ticket_messages.kind`)
# --------------------------------------------------------------------------- #

KIND_OPEN = "open"
KIND_CLAIM = "claim"
KIND_CLOSE = "close"
KIND_REOPEN = "reopen"
#: Skutečná zpráva ve vlákně — to nové.
KIND_MESSAGE = "message"
#: Jednorázové upozornění, že se konverzace archivuje. Slouží zároveň jako
#: příznak „tenhle ticket už upozornění dostal“, viz :func:`needs_archive_notice`.
KIND_NOTICE = "notice"
#: Náhrobek po retenčním úklidu — bez něj by smazaný přepis vypadal stejně
#: jako ticket z doby, kdy se ještě nearchivovalo.
KIND_PURGED = "purged"

#: Druhy, které nese psaný text člověka (a smí se tedy zobrazit jako bublina).
TEXT_KINDS: frozenset[str] = frozenset({KIND_OPEN, KIND_MESSAGE})

# --------------------------------------------------------------------------- #
# Délky
# --------------------------------------------------------------------------- #

#: Stejný strop, jaký `add_message` používá u `open` od začátku. Discord pustí
#: 2000 znaků na zprávu (4000 s Nitrem), takže tenhle limit ořízne opravdu jen
#: výjimku, ne běžný provoz.
MAX_CONTENT_LEN = 2000

#: Ořez musí být VIDĚT. Tichý `[:2000]` udělá z „ne, tohle nedělej“ větu
#: „ne, tohle“ a nikdo nepozná, že chybí zbytek.
TRUNCATION_SUFFIX = "… [zkráceno]"

#: Kolik znaků textu má smysl nechat, když přílohy sežerou skoro celý strop.
#: Pod tímhle číslem se radši ořízne všechno dohromady, ať zbyde aspoň začátek
#: věty; jinak by u deseti dlouhých CDN odkazů zbyla na text jedna slabika.
MIN_BODY_BUDGET = 120

ATTACHMENT_PREFIX = "[příloha] "
STICKER_PREFIX = "[nálepka] "
#: Zpráva bez textu i bez přílohy, ve které je jen vložený obsah. Prázdný
#: řádek by na webu byl horší než nic — vypadal by jako chyba zápisu.
EMBED_MARKER = "[vložený obsah bez textu]"

_MAX_LABEL = 100

# --------------------------------------------------------------------------- #
# Konfigurace (sekce `tickets` v `bot_config`)
# --------------------------------------------------------------------------- #

#: Výchozí retence. 90 dní ≈ čtvrtletí: zavřený ticket se v praxi otevírá
#: znovu do pár týdnů (odvolání proti banu, „to samé se mi děje zas“), po
#: čtvrtletí už prakticky nikdy. Zároveň je to dost krátko na to, aby na
#: serveru neležel rok starý soukromý rozhovor, který k ničemu neslouží —
#: minimalizace údajů není jen fráze, tohle jsou zprávy studentů o jejich
#: problémech. Metadata ticketu (kdo, kdy, předmět, stav) zůstávají navždy,
#: maže se jen obsah.
DEFAULT_RETENTION_DAYS = 90

TICKETS_DEFAULTS: dict[str, Any] = {
    # Vypínač archivace. Kdyby se ukázalo, že to lidem vadí, jde to zhasnout
    # z webu bez nasazování nové verze bota.
    "archive_messages": True,
    "retention_days": DEFAULT_RETENTION_DAYS,
    # Úklid se dá vypnout zvlášť — třeba když se ladí, proč něco chybí.
    "purge_enabled": True,
}

_MIN_RETENTION_DAYS = 1
_MAX_RETENTION_DAYS = 3650


def _as_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "ano", "yes", "on"}:
            return True
        if low in {"false", "0", "ne", "no", "off"}:
            return False
    return fallback


def normalize_tickets_config(raw: Any) -> dict[str, Any]:
    """
    Vezmi, co zapsal web, a vrať ÚPLNOU a bezpečnou konfiguraci ticketů.

    Nikdy nevyhazuje a nikdy nevrací poloviční slovník — volající ho smí
    indexovat bez `.get()`. Stejný vzorec jako `normalize_messages_config`.
    """
    src: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}

    days: Any = src.get("retention_days", DEFAULT_RETENTION_DAYS)
    try:
        days_int = int(days)
    except (TypeError, ValueError):
        days_int = DEFAULT_RETENTION_DAYS
    days_int = max(_MIN_RETENTION_DAYS, min(_MAX_RETENTION_DAYS, days_int))

    return {
        "archive_messages": _as_bool(src.get("archive_messages"), True),
        "retention_days": days_int,
        "purge_enabled": _as_bool(src.get("purge_enabled"), True),
    }


# --------------------------------------------------------------------------- #
# Upozornění členům
# --------------------------------------------------------------------------- #


def archive_notice(retention_days: int = DEFAULT_RETENTION_DAYS) -> str:
    """
    Věta, kterou musí člen vidět DŘÍV, než začne psát.

    Ukládat lidem soukromý rozhovor s moderátorem a neříct jim to je hodně
    za čarou, i když je to „jen“ support. Text schválně říká tři věci: že se
    ukládá, kdo to uvidí (tým, i mimo Discord) a jak dlouho to tam zůstane.
    """
    return (
        "Zprávy z tohohle vlákna se ukládají do databáze bota a tým si je může "
        "přečíst i ve webové administraci — u příloh se ukládá název a odkaz. "
        f"Po zavření ticketu se přepis po {retention_days} dnech maže. "
        "Neposílej sem hesla ani nic, co nechceš mít zapsané."
    )


#: Zkrácená varianta do panelu, kde se ticket zakládá. Odrážka musí být krátká,
#: ale musí padnout dřív, než člověk klikne — ne až ve vlákně.
PANEL_NOTICE_LINE = (
    "• Zprávy ve vlákně se **ukládají** a tým je vidí i ve webové administraci"
)


def needs_archive_notice(existing_kinds: Iterable[str]) -> bool:
    """
    Má se do tohohle (už běžícího) ticketu poslat upozornění o archivaci?

    Idempotence stojí na záznamu ``kind='notice'`` v databázi, ne na příznaku
    v paměti — restart bota nesmí znamenat druhou kopii téže hlášky ve vlákně.
    """
    return KIND_NOTICE not in {str(k) for k in existing_kinds}


# --------------------------------------------------------------------------- #
# Rozpoznání ticketového vlákna
# --------------------------------------------------------------------------- #


def is_ticket_thread(channel_id: Any, known_threads: Mapping[int, int]) -> bool:
    """
    Je tohle vlákno ticket? Odpověď z paměti, bez dotazu do databáze.

    ``known_threads`` mapuje ``thread_id -> ticket_id`` a drží ho cog: plní se
    při startu a mění při založení/zavření/znovuotevření ticketu. Rozpoznávat
    ticket podle NÁZVU vlákna by bylo lákavé a špatně — název si smí kdokoli
    s právem spravovat vlákna přejmenovat.
    """
    try:
        return int(channel_id) in known_threads
    except (TypeError, ValueError):
        return False


def should_archive_message(
    *,
    in_guild: bool,
    is_thread: bool,
    thread_id: Any,
    known_threads: Mapping[int, int],
    author_is_bot: bool,
    is_system_message: bool,
    archiving_enabled: bool = True,
) -> bool:
    """
    Celý filtr `on_message` na jednom místě, aby se dal otestovat bez Discordu.

    Pořadí je schválně od nejlevnějšího: drtivá většina zpráv na serveru není
    ve vlákně a skončí na prvním `if`.
    """
    if not is_thread or not in_guild:
        return False
    if not is_ticket_thread(thread_id, known_threads):
        return False
    if author_is_bot or is_system_message:
        return False
    return archiving_enabled


# --------------------------------------------------------------------------- #
# Sestavení obsahu
# --------------------------------------------------------------------------- #


def truncate_content(text: str, limit: int = MAX_CONTENT_LEN) -> str:
    """Ořízni na ``limit`` znaků tak, aby bylo z výsledku poznat, že se ořezalo."""
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATION_SUFFIX):
        # Tak malý strop, že se do něj značka nevejde; radši holý ořez než
        # výstup delší, než volající povolil.
        return text[:limit]
    return text[: limit - len(TRUNCATION_SUFFIX)].rstrip() + TRUNCATION_SUFFIX


def _label(name: Any) -> str:
    """Název přílohy na jeden bezpečný řádek."""
    text = " ".join(str(name or "").split()).strip()
    if not text:
        return "soubor"
    return text[:_MAX_LABEL]


def format_attachment(name: Any, url: Any) -> str:
    """Jedna příloha jako řádek `[příloha] název — odkaz`."""
    link = " ".join(str(url or "").split()).strip()
    if not link:
        return f"{ATTACHMENT_PREFIX}{_label(name)}"
    return f"{ATTACHMENT_PREFIX}{_label(name)} — {link}"


def build_message_content(
    text: Any,
    attachments: Sequence[tuple[Any, Any]] = (),
    *,
    sticker_names: Sequence[Any] = (),
    embed_count: int = 0,
    limit: int = MAX_CONTENT_LEN,
) -> str | None:
    """
    Slož obsah jedné zprávy k uložení, nebo vrať ``None``, když není co uložit.

    ``None`` je důležité: zpráva, ze které nezbude nic (prázdný text, žádná
    příloha), nesmí do přepisu zapsat prázdný řádek. Prázdná bublina na webu
    vypadá jako ztracená zpráva, což je horší než chybějící záznam.

    Ořezává se PŘEDNOSTNĚ text, ne seznam příloh — o odkaz na screenshot je
    škoda přijít kvůli tomu, že někdo nalepil do ticketu celý stack trace.
    """
    body = str(text or "").strip()

    extras: list[str] = [format_attachment(name, url) for name, url in attachments]
    extras += [f"{STICKER_PREFIX}{_label(name)}" for name in sticker_names]

    if not body and not extras and int(embed_count or 0) > 0:
        extras.append(EMBED_MARKER)

    if not body and not extras:
        return None
    if not extras:
        return truncate_content(body, limit)
    extra_block = "\n".join(extras)
    if not body:
        return truncate_content(extra_block, limit)

    budget = limit - len(extra_block) - 1  # -1 za oddělovací nový řádek
    if budget < MIN_BODY_BUDGET:
        # Samotné přílohy zabírají skoro celý strop — ořízni to jako celek.
        return truncate_content(f"{body}\n{extra_block}", limit)
    return f"{truncate_content(body, budget)}\n{extra_block}"


# --------------------------------------------------------------------------- #
# Retence
# --------------------------------------------------------------------------- #


def retention_cutoff(now: datetime, retention_days: int = DEFAULT_RETENTION_DAYS) -> datetime:
    """Okamžik, před kterým zavřené tickety přijdou o přepis."""
    days = normalize_tickets_config({"retention_days": retention_days})["retention_days"]
    return now - timedelta(days=days)


def is_expired(
    closed_at: datetime | None, now: datetime, retention_days: int = DEFAULT_RETENTION_DAYS
) -> bool:
    """
    Má se přepis tohohle ticketu smazat?

    Otevřený ticket (``closed_at is None``) nikdy — dokud se řeší, je přepis
    pracovní materiál, ne archiv.
    """
    if closed_at is None:
        return False
    return closed_at < retention_cutoff(now, retention_days)


def purge_tombstone(retention_days: int = DEFAULT_RETENTION_DAYS) -> str:
    """Text náhrobku, který po úklidu zůstane místo přepisu."""
    return f"transcript purged after {retention_days} days"

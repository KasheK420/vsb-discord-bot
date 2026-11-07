# Znalostní báze bota

Každý soubor `*.md` v téhle složce se při startu bota nahraje do tabulky
`kb_articles` a AI z něj čerpá u zmínek, `/ai ask`, soukromých odpovědí
a v help-center fóru. Stačí soubor upravit, commitnout a nasadit; články,
které ze složky zmizí, bot sám smaže. Ručně přidané články (`/kb-admin add`)
synchronizace nemění.

## Formát

```markdown
# Hlavní název
url: https://odkaz.ke.zdroji      (nepovinné)
tags: edison, zápis, předměty      (nepovinné, pomáhá vyhledávání)

Úvodní text…

## Podsekce
Text podsekce…
```

Každá sekce `##` je samostatný článek („Hlavní název - Podsekce“). Piš proto
krátké sekce k jedné otázce: vyhledávání vrátí jen tu sekci a model dostane
nejvýš ~900 znaků z každé nalezené.

## Co sem patří

- ověřené informace: studijní řád, harmonogram, kontakty na studijní oddělení,
  návody (EDISON, SSO, Wi-Fi, tisk), pravidla a fungování Discordu,
- vždy s odkazem na oficiální zdroj (`url:`), aby šlo údaj ověřit.

Nepiš sem nic, co se rychle mění a nikdo to nebude udržovat (termíny konkrétních
zkoušek, rozvrhy). Osobní údaje sem nepatří.

Hledání: `/kb faq dotaz` (kdokoli), `/kb-admin search dotaz` (správci).

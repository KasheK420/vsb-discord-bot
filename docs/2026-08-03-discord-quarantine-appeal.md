# Discord app quarantine appeal — PivoTron (1332469216720322712)

Podat na **https://dis.gd/app-quarantine** pod Discord účtem vlastníka aplikace.

Chyba, kterou API vrací: `403 / code 20026 — "Your bot has been flagged by our
anti-spam system for abusive behavior."` Projevuje se u `POST /users/@me/channels`,
tedy při zakládání nové DM konverzace. Ostatní funkce (příkazy, role, zprávy
v kanálech) běží normálně.

---

## Text odvolání

> **Application:** PivoTron — `1332469216720322712`
> **Server:** VŠB-TUO Student Community — `631124326522945546` (~4,700 members)
>
> Hello,
>
> Our bot was flagged by the anti-spam system on 2 August 2026 at approximately
> 03:00 UTC. I understand why the pattern looked abusive, and I want to explain
> what happened and what we have already changed so it cannot happen again.
>
> **What the bot is.** PivoTron serves a single Discord server: the student
> community of VŠB – Technical University of Ostrava, Czech Republic. Its main
> job is to verify that members are genuinely students or staff of the
> university. Verification happens through the university's official Single
> Sign-On (CAS at `sso.vsb.cz`); the bot never handles passwords. Verified
> members receive a "Student" role that grants access to the server.
>
> **What happened.** Verification is refreshed once a year so that people who
> have left the university do not keep access indefinitely. On 1 August the
> yearly refresh ran for the first time under new code. It removed the Student
> role from 3,083 members and sent each of them a direct message explaining
> what happened and how to verify again.
>
> Those DMs went out over roughly four hours, about 1,830 of them before the
> flag was applied. Every recipient was a member of our server who had
> previously completed university SSO verification. The message was a one-time,
> non-promotional notice about their own account status. There was no
> advertising, no external links other than our own verification channel, and
> no repeat messaging — each person received exactly one DM.
>
> I now recognise that sending that volume in that time window is
> indistinguishable from mass unsolicited messaging from the outside, and that
> the automated action was a reasonable response to the pattern.
>
> **What we have already changed.** Before submitting this appeal we rewrote
> the notification system so the same volume cannot occur again:
>
> - The yearly refresh now runs in **waves of 100 members per day** instead of
>   processing everyone at once, with a 24-hour gap between waves. A campaign
>   covering 3,000 members now takes about a month.
> - The **first wave is limited to 25 members** and the campaign then pauses
>   automatically and waits for a human to confirm before continuing.
> - The delay between individual DMs was increased from 1.2 seconds to
>   **5 seconds**, so the bot sends at most about 8 minutes of messages per day.
> - Staff can pause or stop a running campaign at any time with a command.
> - Automated tests enforce these limits so they cannot be raised by accident.
>
> These changes are already deployed to production.
>
> **What we are asking for.** We would like the DM restriction lifted so the
> bot can continue to notify members about their own verification status.
> Roughly 1,100 of our members currently cannot be reached at all, and they are
> the ones who lost access and do not know why.
>
> If any additional limits or conditions would help, we are glad to apply them.
> We are also happy to provide the message content, the source code, or logs of
> what was sent — the project is maintained openly and we have nothing to hide
> about what the bot does.
>
> Thank you for taking the time to review this.
>
> *[jméno], maintainer*

---

## Poznámky k podání

**Přilož, pokud formulář dovolí:** znění té jedné DM (je krátké a je z něj
zjevné, že jde o oznámení o vlastním účtu, ne o reklamu).

**Čemu se v odvolání vyhnout:**
- Neomlouvat se přehnaně ani nepsat, že šlo o „chybu v kódu" — nešlo. Kód
  dělal přesně to, co měl; špatně byla zvolená rychlost.
- Netvrdit, že to byla jednorázová výjimka, která se nemůže opakovat sama od
  sebe. Opakovala by se — proto ta změna na vlny, a proto stojí za to ji zmínit
  konkrétně, s čísly.
- Nezmiňovat, že jde o „jen" 4 700 členů. Velikost serveru není argument.

**Co čekat:** odpověď obvykle přijde do několika dnů. Do té doby bot funguje
normálně **kromě zakládání nových DM konverzací** — příkazy, role, moderace
i zprávy v kanálech jedou dál.

**Až odvolání projde:** ověřit, že DM zase procházejí, **než** se spustí
cokoli hromadného. Stačí jedna zpráva jednomu člověku.

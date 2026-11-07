# Security policy

The bot verifies students against the university's single sign-on and stores
personal data (names and university logins), so security reports are welcome
and taken seriously.

## Reporting a vulnerability

Please **do not open a public issue**. Report privately through
[GitHub security advisories](https://github.com/KasheK420/py_VSB_Discord_Moderation_BOT/security/advisories/new)
or by e-mail to majoros.lukas@pm.me. Include steps to reproduce and the impact
you expect. You will get an answer within a few days.

Especially interesting:

- ways to verify a Discord account as somebody else, or to reuse a CAS ticket,
- reaching `/internal/*` from outside the Docker network,
- making the bot ping `@everyone` / roles, or post into the honeypot channel,
- leaking data from the database or the AI memory of another user,
- prompt injection that changes moderation or verification outcomes.

## Scope

This repository only. The university SSO, Discord and third-party APIs are out
of scope; report issues there to their owners.

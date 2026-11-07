# Bot knowledge base

Every `*.md` file in this folder is loaded into the `kb_articles` table when the
bot starts, and the AI draws on it for mentions, `/ai ask`, private replies and in
the help-center forum. Just edit the file, commit and deploy; articles that
disappear from the folder are deleted by the bot automatically. Manually added
articles (`/kb-admin add`) are not affected by the sync.

## Format

```markdown
# Main title
url: https://link.to.source      (optional)
tags: edison, zápis, předměty     (optional, helps search)

Intro text…

## Subsection
Subsection text…
```

Each `##` section is a separate article ("Main title - Subsection"). So write
short sections, each answering one question: search returns only that section,
and the model gets at most ~900 characters from each match.

## What belongs here

- verified information: study regulations, the academic calendar, contacts for
  the study department, guides (EDISON, SSO, Wi-Fi, printing), rules and how the
  Discord works,
- always with a link to the official source (`url:`), so the information can be
  verified.

Don't put anything here that changes quickly and that nobody will maintain
(dates of specific exams, timetables). Personal data does not belong here.

Search: `/kb faq query` (anyone), `/kb-admin search query` (admins).

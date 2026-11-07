# Provoz bota (Clanker) – nasazení, vypínání, zálohy, závislosti

Stav k 7. 11. 2026. Tenhle dokument popisuje, jak bot skutečně běží. Starší
části `README.md`, `TECHNICAL_GUIDE.md` a `DB_SETUP.md` o Alembicu,
Kubernetes nebo `make prod-up` jsou historické.

## Kde běží

| | |
| --- | --- |
| Host | Contabo `vmi3166007` (`ssh -p 2222 root@77.237.243.195`) |
| Adresář | `/opt/VSB_BOT` (`docker-compose.yml` + `docker-compose.override.yml`) |
| Kontejner | `vsb_bot-bot-1`, sítě `vsb-net`, `db-net`, `proxy-net` |
| Web/SSO | `sso.vsb-discord.cz` → NPM → `vsb_bot-bot-1:80` |
| DB | `shared-postgres`, databáze `db` (host `shared-postgres`, nikdy `db`) |
| Logy na hostu | `/opt/VSB_BOT/var/log/discord-bot` → `/app/logs` |

Watchtower na Contabu neběží. Override připíná konkrétní tag image
a má label `com.centurylinklabs.watchtower.enable=false`.

## Nasazení

1. Merge do `main` → workflow *Build & Push Docker Image* postaví
   `kashek420/vsb_bot:<sha7>` (a `:PROD`). PR se jen staví (amd64, bez pushe).
2. Na hostu:

   ```sh
   cd /opt/VSB_BOT
   d=deployments/ci-$(date -u +%Y%m%d)-<sha7>/before
   mkdir -p "$d" && cp docker-compose.override.yml "$d/"
   sed -i 's#kashek420/vsb_bot:<starý>#kashek420/vsb_bot:<sha7>#' docker-compose.override.yml
   docker compose pull bot && docker compose up -d --force-recreate bot
   ```

3. Ověření: `docker logs vsb_bot-bot-1 --tail 50` musí obsahovat
   `Logged in as Clanker` a `Synced 46 guild slash command(s)` a nesmí v něm
   být traceback.
4. Rollback: vrátit override ze zálohy a znovu spustit `up -d --force-recreate bot`.

Po změně `.env` vždy použij `--force-recreate`, protože `docker restart` env nenačte.

## Kontejner běží jako neprivilegovaný uživatel

Od PR #16 image běží jako `app` (uid 10001). Port 80 jde nabindovat, protože
Docker nastavuje `net.ipv4.ip_unprivileged_port_start=0`. Bot zapisuje do
`/app` (vlastní ho `app`) a do bind mountu `/app/logs` (`vratny_backup.json`).
Adresář na hostu proto musí patřit uid 10001:

```sh
chown -R 10001:10001 /opt/VSB_BOT/var/log/discord-bot
```

## Vypínání

`docker stop` pošle SIGTERM a Docker čeká 10 s. `VSBBot.close()` je
idempotentní (SIGTERM i `finally` v `main()` čekají na stejné vypnutí)
a postupuje takto:

1. embed „Bot Shutting Down“ a zastavení webserveru,
2. zastavení moderace a obnovy seznamu AI modelů,
3. uvolnění cogů (celkový limit 4 s, nejvýš 2 s na cog; zaseknutý cog se přeskočí),
4. `background.drain()`: nedokončené úlohy dostanou 2 s, zbytek se zruší,
5. zastavení config pollingu a poslední flush DB log sinku,
6. odpojení od Discordu a **až nakonec** zavření DB poolu.

V logu musí být `Shutdown: cogs unloaded`, `Shutdown: gateway and database
closed` a `Bot shutdown complete`. Celé vypnutí trvá asi 2,5 s.

## Úlohy na pozadí

Nikdy nepiš holé `asyncio.create_task(...)` bez uložené reference. asyncio
drží na úlohu jen slabou referenci, takže ji může zrušit garbage collector
a výjimka se ztratí. Použij:

```python
from bot.utils.background import spawn

spawn(self.embed_logger.log_custom(...), name="auth-log")
```

Dlouho běžící smyčky patří do atributu (`self._task = asyncio.create_task(...)`)
a ruší se v `stop()` / `cog_unload()`.

Kreslení přes Pillow (rank karta, uvítací karta, karta Hall of Fame) se dělá
v `asyncio.to_thread`. Na event loopu se jen stahují data.

## Schéma databáze

Alembic se za běhu nepoužívá. Každá služba si své tabulky vytváří a rozšiřuje
idempotentně v `ensure_schema()` (`CREATE … IF NOT EXISTS`,
`ADD COLUMN IF NOT EXISTS`) při startu. Kontrakt s webem je popsaný v
[2026-07-28-db-kontrakt-web.md](2026-07-28-db-kontrakt-web.md).

## Zálohy databáze

Na hostu běží systemd timer `shared-postgres-backup.timer` (denně kolem
02:20 UTC). Spouští skript `/opt/backups/scripts/shared-postgres-backup.sh`.

- Zálohuje **všechny** databáze v `shared-postgres` (`pg_dump -Fc`) plus
  `globals.sql` (role).
- Výstup jde do `/opt/backups/postgres/<UTC razítko>/` (práva 0700) spolu se
  souborem `SHA256SUMS`. Každý dump se ověří přes `pg_restore --list`.
- Retence je 14 dní. Poslední úspěch poznáš podle mtime souboru `/opt/backups/postgres/last-success`.
- Ruční spuštění: `systemctl start shared-postgres-backup.service`,
  výsledek: `journalctl -u shared-postgres-backup -n 5`.

Obnova do dočasné DB (ověřeno 7. 11. 2026: 113 tabulek a 5316 uživatelů
sedí se zdrojem):

```sh
d=$(ls -1d /opt/backups/postgres/*Z | tail -n 1)
docker exec -u postgres shared-postgres createdb restore_test_tmp
docker exec -i -u postgres shared-postgres pg_restore --no-owner --no-privileges \
  -d restore_test_tmp < "$d/db.dump"
# … kontrola …
docker exec -u postgres shared-postgres dropdb restore_test_tmp
```

Zálohy leží na **stejném** disku. Kopie mimo server zatím chybí.

## Závislosti

- `requirements.txt` obsahuje lidsky udržované spodní hranice. Upravuje se ručně.
- `requirements.lock` obsahuje přesné verze s hashi pro Linux / CPython 3.11
  (univerzální resolve). Instaluje se z něj image (`pip install --require-hashes`)
  i CI testy.
- Po změně `requirements.txt`, nebo když chceš povýšit verze, spusť:

  ```sh
  sh scripts/lock-deps.sh            # zachová piny, doplní změny
  sh scripts/lock-deps.sh --upgrade  # povýší vše
  ```

  Skript potřebuje Docker. Když lock neodpovídá `requirements.txt`, CI
  (*Tests (uv)*) spadne.
- Dependabot čte `pyproject.toml`, takže verze tam drž v souladu
  s `requirements.txt`.

## Secrets

- `.env` na hostu není v gitu a do image se nedostane (`.dockerignore`).
- `CAS_STATE_SECRET` je povinný. Podepisuje se jím stav CAS přihlášení.
  Když chybí, bot použije náhodný secret platný jen pro daný proces (rozpracovaná
  přihlášení pak nepřežijí restart). Z bot tokenu se už **neodvozuje**.

## Lokální vývoj na Windows

- Testy: `./.venv/Scripts/python.exe -m pytest tests/ -q`.
- Instalace závislostí: `PYTHONUTF8=1` (setup `kupiapi` jinak spadne na
  dekódování README v cp1250).
- Před pushem spusť `black bot/ tests/` z `.venv`. Pre-commit hook black na Windows potichu přeskočí.

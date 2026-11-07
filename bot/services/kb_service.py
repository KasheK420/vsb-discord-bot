# bot/services/kb_service.py
"""
KBService: Manage a lightweight knowledge base and perform fast PostgreSQL FTS retrieval.
- No embeddings required; uses to_tsvector + unaccent + trigram similarity for multi-language.
- Works great for CZ/PL/EN docs when unaccent + 'simple' config are used.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg

from bot.utils.kb_markdown import SOURCE_PREFIX, KBDoc, load_directory, or_tsquery

logger = logging.getLogger(__name__)


@dataclass
class KBArticle:
    id: int
    title: str
    url: str | None
    category: str | None
    body: str
    tags: list[str]


KB_DIRECTORY = Path(__file__).resolve().parents[2] / "kb"


async def sync_kb_directory(pool: asyncpg.Pool, directory: Path = KB_DIRECTORY) -> dict[str, int]:
    """Load kb/*.md into kb_articles at startup. Never raises."""
    try:
        from bot.database.queries.kb_queries import KBQueries

        await KBQueries.ensure_schema(pool)
        stats = await KBService(pool).sync_markdown(load_directory(directory))
        logger.info("[KB] markdown sync: %s", stats)
        return stats
    except Exception as e:
        logger.warning("[KB] markdown sync failed: %s", e)
        return {}


class KBService:
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool

    # ---------- CRUD ----------

    async def upsert_article(
        self,
        *,
        title: str,
        body: str,
        url: str | None = None,
        category: str | None = None,
        tags: list[str] | None = None,
        article_id: int | None = None,
    ) -> int:
        """Insert or update a KB article. Returns the article id."""
        tags = tags or []
        async with self.pool.acquire() as conn:
            if article_id:
                q = """
                update kb_articles
                   set title = $1,
                       url = $2,
                       category = $3,
                       body = $4,
                       tags = $5,
                       updated_at = now(),
                       content_fts = to_tsvector('simple', unaccent($1 || ' ' || $4 || ' ' || coalesce(array_to_string($5, ' '), '')))
                 where id = $6
                 returning id
                """
                row = await conn.fetchrow(q, title, url, category, body, tags, article_id)
            else:
                q = """
                insert into kb_articles (title, url, category, body, tags, content_fts)
                values ($1, $2, $3, $4, $5,
                        to_tsvector('simple', unaccent($1 || ' ' || $4 || ' ' || coalesce(array_to_string($5, ' '), '')))
                       )
                returning id
                """
                row = await conn.fetchrow(q, title, url, category, body, tags)
        return int(row["id"])

    async def get_article(self, article_id: int) -> KBArticle | None:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow("select * from kb_articles where id = $1", article_id)
        if not row:
            return None
        return KBArticle(
            id=row["id"],
            title=row["title"],
            url=row["url"],
            category=row["category"],
            body=row["body"],
            tags=list(row["tags"] or []),
        )

    async def list_articles(self, limit: int = 50, offset: int = 0) -> list[KBArticle]:
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                "select * from kb_articles order by updated_at desc limit $1 offset $2",
                limit,
                offset,
            )
        return [
            KBArticle(
                id=r["id"],
                title=r["title"],
                url=r["url"],
                category=r["category"],
                body=r["body"],
                tags=list(r["tags"] or []),
            )
            for r in rows
        ]

    async def delete_article(self, article_id: int) -> bool:
        async with self.pool.acquire() as conn:
            r = await conn.execute("delete from kb_articles where id = $1", article_id)
        return r and r.upper().startswith("DELETE")

    # ---------- SEARCH ----------

    async def search(
        self,
        query: str,
        *,
        limit: int = 5,
        min_rank: float = 0.02,
        min_trgm: float = 0.15,
    ) -> list[dict[str, Any]]:
        """
        Hybrid search:
          1) Full-text rank on 'simple' + unaccent.
          2) Trigram similarity to tolerate typos/inflections.
        Returns: [{id, title, url, category, snippet, rank, similarity}]
        """
        # OR of stemmed words (see kb_markdown.or_tsquery): the old AND query
        # needed every word of a natural question to appear and raised a
        # syntax error on "?" or ":".
        ts_text = or_tsquery(query)
        if not ts_text:
            return []
        async with self.pool.acquire() as conn:
            rows = await conn.fetch(
                """
                with q as (
                    select
                        to_tsquery('simple', immutable_unaccent($3)) as ts,
                        immutable_unaccent($1) as uq
                )
                select
                    a.id, a.title, a.url, a.category,
                    ts_rank_cd(a.content_fts, q.ts) as rank,
                    greatest(similarity(immutable_unaccent(a.title), q.uq),
                             word_similarity(q.uq, immutable_unaccent(a.body))) as sim,
                    left(a.body, 250) as snippet,
                    left(a.body, 1500) as body
                from kb_articles a, q
                where a.content_fts @@ q.ts
                   or immutable_unaccent(a.title) % q.uq
                order by (ts_rank_cd(a.content_fts, q.ts) * 0.7
                          + greatest(similarity(immutable_unaccent(a.title), q.uq),
                                     word_similarity(q.uq, immutable_unaccent(a.body))) * 0.3) desc
                limit $2
                """,
                query,
                limit,
                ts_text,
            )

        out = []
        for r in rows:
            rank = float(r["rank"] or 0.0)
            sim = float(r["sim"] or 0.0)
            if rank < min_rank and sim < min_trgm:
                continue
            out.append(
                {
                    "id": int(r["id"]),
                    "title": r["title"],
                    "url": r["url"],
                    "category": r["category"],
                    "rank": rank,
                    "similarity": sim,
                    "snippet": r["snippet"],
                    "body": r["body"],
                }
            )
        return out

    # ---------- Markdown sync (kb/*.md in the repo) ----------

    async def sync_markdown(self, docs: list[KBDoc]) -> dict[str, int]:
        """Make the file-sourced articles match ``docs`` exactly.

        File articles are recognised by ``category = 'file:<name>'``; articles
        added by hand (/kb-admin add) are never touched.
        """
        stats = {"inserted": 0, "updated": 0, "deleted": 0}
        wanted = {(d.source, d.title): d for d in docs}
        async with self.pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "select id, title, category, body, url, tags from kb_articles "
                "where category like $1",
                SOURCE_PREFIX + "%",
            )
            seen: set[tuple[str, str]] = set()
            for r in rows:
                key = (r["category"], r["title"])
                doc = wanted.get(key)
                if doc is None or key in seen:
                    await conn.execute("delete from kb_articles where id = $1", r["id"])
                    stats["deleted"] += 1
                    continue
                seen.add(key)
                if (
                    r["body"] != doc.body
                    or r["url"] != doc.url
                    or list(r["tags"] or []) != doc.tags
                ):
                    await conn.execute(
                        "update kb_articles set body = $1, url = $2, tags = $3, "
                        "updated_at = now() where id = $4",
                        doc.body,
                        doc.url,
                        doc.tags,
                        r["id"],
                    )
                    stats["updated"] += 1
            for key, doc in wanted.items():
                if key in seen:
                    continue
                await conn.execute(
                    "insert into kb_articles (title, url, category, body, tags) "
                    "values ($1, $2, $3, $4, $5)",
                    doc.title,
                    doc.url,
                    doc.source,
                    doc.body,
                    doc.tags,
                )
                stats["inserted"] += 1
        return stats

    # ---------- Auto-replies bookkeeping ----------

    async def mark_replied(self, thread_id: int, post_message_id: int, kb_ids: list[int]) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                insert into kb_auto_replies(thread_id, post_message_id, kb_ids)
                values ($1, $2, $3)
                on conflict (thread_id) do update
                set kb_ids = excluded.kb_ids, updated_at = now()
                """,
                thread_id,
                post_message_id,
                kb_ids,
            )

    async def was_replied(self, thread_id: int) -> bool:
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "select 1 from kb_auto_replies where thread_id = $1", thread_id
            )
        return bool(row)

    async def record_feedback(self, thread_id: int, helpful: bool, user_id: int) -> None:
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                insert into kb_feedback(thread_id, user_id, helpful)
                values ($1, $2, $3)
                on conflict (thread_id, user_id) do update
                set helpful = excluded.helpful, updated_at = now()
                """,
                thread_id,
                user_id,
                helpful,
            )

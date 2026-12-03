"""Casino games (blackjack, roulette, mines, crash, ...) and the lottery, played with economy points."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
from typing import ClassVar

import discord
from discord import Interaction, app_commands
from discord.ext import commands, tasks

from bot.database.database_service import database_service
from bot.database.queries.economy_queries import EconomyQueries, LotteryQueries
from bot.services.logging_service import LogLevel
from bot.utils.background import spawn


# ----------------- Helpers: economy -----------------
async def _get_points(user_id: int) -> int:
    st = await EconomyQueries.get_stats(database_service.pool, user_id)
    return int(st["points"]) if st and "points" in st else 0


# ----------------- Safe interaction View mixin -----------------
class _SafeView(discord.ui.View):
    async def _safe_edit(
        self,
        itx: Interaction,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
        view: discord.ui.View | None = None,
    ):
        try:
            if itx.response.is_done():
                await itx.edit_original_response(content=content, embed=embed, view=view)
            else:
                await itx.response.edit_message(content=content, embed=embed, view=view)
        except discord.HTTPException:
            await self._safe_send(itx, content or "", embed=embed, ephemeral=True)

    async def _safe_send(
        self,
        itx: Interaction,
        content: str,
        *,
        embed: discord.Embed | None = None,
        ephemeral: bool = False,
    ):
        try:
            if itx.response.is_done():
                await itx.followup.send(content, embed=embed, ephemeral=ephemeral)
            else:
                await itx.response.send_message(content, embed=embed, ephemeral=ephemeral)
        except discord.HTTPException:
            pass


# ----------------- Cards/Blackjack -----------------
SUITS = ["♠", "♥", "♦", "♣"]
RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]


def _card_value(rank: str) -> list[int]:
    if rank == "A":
        return [1, 11]
    if rank in ("J", "Q", "K"):
        return [10]
    return [int(rank)]


def _hand_total(cards: list[str]) -> tuple[int, bool]:
    """
    Returns (best_total, is_blackjack)
    cards like "A♠", "10♦"
    """
    totals = [0]
    for c in cards:
        r = c[:-1] if c[:-1] != "" else c[0]
        vals = _card_value(r)
        new_totals = []
        for t in totals:
            for v in vals:
                new_totals.append(t + v)
        totals = new_totals
    # choose best <=21 if possible else smallest
    best = max([t for t in totals if t <= 21], default=min(totals))
    is_bj = (len(cards) == 2) and (best == 21)
    return best, is_bj


def _draw_deck(num_decks: int = 4) -> list[str]:
    deck = []
    for _ in range(num_decks):
        for s in SUITS:
            for r in RANKS:
                deck.append(f"{r}{s}")
    secrets.SystemRandom().shuffle(deck)
    return deck


def _cards_str(cards: list[str]) -> str:
    # fallback emoji style
    return " ".join(cards)


def _baccarat_total(cards: list[str]) -> int:
    """Baccarat hand total: 10/J/Q/K = 0, A = 1, others face value, mod 10.

    Single source of truth used by both the live display and the settlement
    logic (the old display path mistakenly scored an Ace as 10)."""
    t = 0
    for c in cards:
        r = c[:-1]
        if r in ("10", "J", "Q", "K"):
            v = 0
        elif r == "A":
            v = 1
        else:
            v = int(r)
        t += v
    return t % 10


# ----------------- Casino Cog -----------------
class CasinoCog(commands.Cog):
    """More casino games (Blackjack, RPS, Coinflip, Mines) via embeds & buttons (ephemeral)."""

    # User-facing casino games grouped under /casino. Declared at class level so
    # discord.py auto-registers it; the central guild-only sync in
    # main._sync_app_commands (copy_global_to) scopes it to the guild. No
    # per-cog tree.add_command / tree.sync here.
    casino = app_commands.Group(name="casino", description="Casino games", guild_only=True)

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.embed_logger = getattr(bot, "embed_logger", None)
        cfg = getattr(bot, "config", None)
        # limits: optional in the config, otherwise defaults
        self.min_bet = getattr(cfg, "casino_min_bet", 1) if cfg else 1
        self.max_bet = getattr(cfg, "casino_max_bet", 1000) if cfg else 1000
        self.channel_id = getattr(cfg, "gambling_channel_id", 0) if cfg else 0
        # Lottery runtime (in-memory)
        self.lottery_ticket_price = getattr(cfg, "lottery_ticket_price", 10) if cfg else 10
        self.lottery_interval_minutes = getattr(cfg, "lottery_interval_minutes", 60) if cfg else 60
        self.lottery_announce_channel_id = (
            getattr(cfg, "lottery_announce_channel_id", 0) if cfg else 0
        )
        # In-memory mirror of the persisted lottery round. Source of truth lives
        # in the DB (lottery_state / lottery_tickets); this is hydrated on load
        # so a restart no longer eats already-paid tickets.
        self.lottery_pool: int = 0
        self.lottery_tickets: dict[int, int] = {}

    async def cog_load(self):
        """Hydrate the persisted lottery round (graceful if DB is down) and
        start the draw loop. The loop was previously defined but never started,
        so the lottery never actually paid out."""
        try:
            await LotteryQueries.ensure_schema(database_service.pool)
            state = await LotteryQueries.load_state(database_service.pool)
            self.lottery_pool = state["pool"]
            self.lottery_tickets = state["tickets"]
        except Exception:
            # DB unavailable: start empty, never crash the cog.
            self.lottery_pool = 0
            self.lottery_tickets = {}
        if not self.draw_lottery.is_running():
            self.draw_lottery.start()

    async def cog_unload(self):
        """Stop the draw loop cleanly on reload/shutdown."""
        if self.draw_lottery.is_running():
            self.draw_lottery.cancel()

    # -------------- utility --------------
    def _check_channel(self, itx: Interaction) -> bool:
        return self.channel_id == 0 or itx.channel_id == self.channel_id

    def _lottery_build_status_embed(self, note: str = "") -> discord.Embed:
        total_tickets = sum(self.lottery_tickets.values())
        emb = discord.Embed(title="🎟️ Lottery / Jackpot", color=discord.Color.purple())
        emb.add_field(name="Cena losu", value=str(self.lottery_ticket_price))
        emb.add_field(name="V banku", value=str(self.lottery_pool))
        emb.add_field(name="Počet losů (celkem)", value=str(total_tickets))
        if note:
            emb.add_field(name="Info", value=note, inline=False)
        emb.set_footer(text=f"Losování každých {self.lottery_interval_minutes} min (in-memory).")
        return emb

    @tasks.loop(minutes=1)
    async def draw_lottery(self):
        # run only when interval elapsed
        # simplistic “tick” counter using task.current_loop
        try:
            if self.draw_lottery.current_loop % max(1, self.lottery_interval_minutes) != 0:
                return
        except Exception:
            return

        if not self.lottery_tickets:
            return  # nothing to draw

        # Snapshot and immediately clear the in-memory round *before* any await,
        # so a concurrent /lottery buy cannot be folded into this draw or get the
        # winner paid twice. The pool/tickets are local snapshots from here on.
        tickets: list[tuple[int, int]] = list(self.lottery_tickets.items())  # (user_id, count)
        pool_snapshot = self.lottery_pool
        self.lottery_tickets = {}
        self.lottery_pool = 0

        # weighted pick (secrets-backed, money outcome); walk the cumulative
        # counts instead of materialising one list entry per ticket
        total_tickets = sum(cnt for _, cnt in tickets)
        roll = secrets.randbelow(total_tickets)
        winner = tickets[-1][0]
        for uid, cnt in tickets:
            if roll < cnt:
                winner = uid
                break
            roll -= cnt
        prize = int(pool_snapshot * 0.9)  # 90% to winner, 10% carries over
        carry = pool_snapshot - prize

        # pay
        if prize > 0:
            try:
                await EconomyQueries.award_points(
                    database_service.pool, winner, prize, meta="lottery:win"
                )
            except Exception:
                # Payout failed (DB hiccup): restore the round so tickets and pool
                # are not lost, and keep the loop alive for the next tick.
                for uid, cnt in tickets:
                    self.lottery_tickets[uid] = self.lottery_tickets.get(uid, 0) + cnt
                self.lottery_pool += pool_snapshot
                return

        # announce
        chan_id = self.lottery_announce_channel_id or self.channel_id
        if chan_id:
            ch = self.bot.get_channel(chan_id)
            if isinstance(ch, discord.TextChannel):
                try:
                    u = self.bot.get_user(winner) or await self.bot.fetch_user(winner)
                    emb = discord.Embed(
                        title="🎉 Lottery — Výsledek losování",
                        description=f"Výherce: {u.mention if u else winner}\nVýhra: **{prize}** bodů\nZůstatek banku převeden: {carry} bodů",
                        color=discord.Color.purple(),
                    )
                    await ch.send(embed=emb)
                except Exception:
                    pass

        # carryover: in-memory round already cleared above; fold the carry back
        # in (a concurrent buy during the awaits may have already grown the pool,
        # so add rather than overwrite) and persist so it survives a restart.
        self.lottery_pool += carry
        with contextlib.suppress(Exception):
            await LotteryQueries.reset_round(database_service.pool, self.lottery_pool)

    @draw_lottery.before_loop
    async def _before_draw_lottery(self):
        # Don't tick until the gateway is ready (channels/users resolvable).
        await self.bot.wait_until_ready()

    # -------------- BLACKJACK --------------
    @casino.command(name="blackjack", description="Play blackjack (21)")
    @app_commands.describe(bet="Bet in points")
    async def blackjack(self, itx: Interaction, bet: int):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        if bet < self.min_bet or bet > self.max_bet:
            return await itx.response.send_message(
                f"Sázka musí být mezi {self.min_bet} a {self.max_bet}.", ephemeral=True
            )

        # Balance check
        bal = await _get_points(itx.user.id)
        if bal < bet:
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        # Spend initial bet
        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, bet, meta="blackjack:bet"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        # Create game view
        view = BlackjackView(self, itx.user.id, initial_bet=bet)
        await view.start_game()

        await itx.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Casino",
                title="Blackjack started",
                description=f"user={itx.user} bet={bet}",
                level=LogLevel.INFO,
            )

    # -------------- RPS (rock-paper-scissors) --------------
    @casino.command(name="rps", description="Rock–Paper–Scissors for points")
    @app_commands.describe(bet="Bet in points")
    async def rps(self, itx: Interaction, bet: int):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        if bet < self.min_bet or bet > self.max_bet:
            return await itx.response.send_message(
                f"Sázka musí být mezi {self.min_bet} a {self.max_bet}.", ephemeral=True
            )

        bal = await _get_points(itx.user.id)
        if bal < bet:
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, bet, meta="rps:bet"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        view = RPSView(self, itx.user.id, bet)
        emb = view.build_embed(state="Vyber si: ✊/✋/✌️")
        await itx.response.send_message(embed=emb, view=view, ephemeral=True)

    # -------------- Coinflip --------------
    @casino.command(name="coinflip", description="Heads or tails (1:1)")
    @app_commands.describe(bet="Bet in points")
    async def coinflip(self, itx: Interaction, bet: int):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        if bet < self.min_bet or bet > self.max_bet:
            return await itx.response.send_message(
                f"Sázka musí být mezi {self.min_bet} a {self.max_bet}.", ephemeral=True
            )

        bal = await _get_points(itx.user.id)
        if bal < bet:
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, bet, meta="coinflip:bet"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        view = CoinflipView(self, itx.user.id, bet)
        await itx.response.send_message(
            embed=view.build_embed("Vyber stranu"), view=view, ephemeral=True
        )

    # -------------- Mines 5x5 --------------
    @casino.command(name="mines", description="Mines 5×5 – avoid the mines, cash out in time")
    @app_commands.describe(mines="Number of mines (1–8)", bet="Bet in points")
    async def mines(self, itx: Interaction, mines: int, bet: int):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        if not (1 <= mines <= 8):
            return await itx.response.send_message("Počet min musí být 1–8.", ephemeral=True)
        if bet < self.min_bet or bet > self.max_bet:
            return await itx.response.send_message(
                f"Sázka musí být mezi {self.min_bet} a {self.max_bet}.", ephemeral=True
            )

        bal = await _get_points(itx.user.id)
        if bal < bet:
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, bet, meta=f"mines:bet:{mines}"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        view = MinesView(self, itx.user.id, bet, mines)
        await itx.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

    # -------------- Roulette --------------
    @casino.command(name="roulette", description="Roulette (European, 0–36) with button betting")
    async def roulette(self, itx: Interaction):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        bal = await _get_points(itx.user.id)
        view = RouletteView(self, itx.user.id, bal, unit_bet=max(10, self.min_bet))
        await itx.response.send_message(embed=view.build_embed(), view=view, ephemeral=True)

    # -------------- Baccarat --------------
    @casino.command(name="baccarat", description="Baccarat — bet on Player/Banker/Tie")
    @app_commands.describe(bet="Bet in points", side="Side to bet on")
    @app_commands.choices(
        side=[
            app_commands.Choice(name="Player", value="player"),
            app_commands.Choice(name="Banker", value="banker"),
            app_commands.Choice(name="Tie", value="tie"),
        ]
    )
    async def baccarat(self, itx: Interaction, bet: int, side: app_commands.Choice[str]):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        if bet < self.min_bet or bet > self.max_bet:
            return await itx.response.send_message(
                f"Sázka musí být mezi {self.min_bet} a {self.max_bet}.", ephemeral=True
            )
        bal = await _get_points(itx.user.id)
        if bal < bet:
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, bet, meta=f"baccarat:bet:{side.value}"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        view = BaccaratView(self, itx.user.id, bet, side.value)
        await itx.response.send_message(
            embed=view.build_embed("Připraveno — stiskni **Deal**."), view=view, ephemeral=True
        )

    # -------------- Crash --------------
    @casino.command(name="crash", description="Crash — cash out before the graph crashes!")
    @app_commands.describe(bet="Bet in points")
    async def crash(self, itx: Interaction, bet: int):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        if bet < self.min_bet or bet > self.max_bet:
            return await itx.response.send_message(
                f"Sázka musí být mezi {self.min_bet} a {self.max_bet}.", ephemeral=True
            )
        bal = await _get_points(itx.user.id)
        if bal < bet:
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, bet, meta="crash:bet"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        view = CrashView(self, itx.user.id, bet)
        await itx.response.send_message(embed=view.build_embed(1.00), view=view, ephemeral=True)
        view.start(itx)

    # -------------- Higher / Lower --------------
    @casino.command(
        name="higher-lower",
        description="Higher or Lower — guess the next card, cash out in time",
    )
    @app_commands.describe(bet="Bet in points")
    async def hol(self, itx: Interaction, bet: int):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )
        if bet < self.min_bet or bet > self.max_bet:
            return await itx.response.send_message(
                f"Sázka musí být mezi {self.min_bet} a {self.max_bet}.", ephemeral=True
            )
        bal = await _get_points(itx.user.id)
        if bal < bet:
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, bet, meta="hol:bet"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        view = HigherLowerView(self, itx.user.id, bet)
        view.new_round()
        await itx.response.send_message(
            embed=view.build_embed("Vyber **Higher** nebo **Lower**."), view=view, ephemeral=True
        )

    # -------------- Lottery / Jackpot --------------
    @casino.command(name="lottery", description="Lottery/Jackpot — buy tickets or show the pool")
    @app_commands.describe(buy="Number of tickets to buy (leave empty to show the status)")
    async def lottery(self, itx: Interaction, buy: int | None = None):
        if not self._check_channel(itx):
            return await itx.response.send_message(
                "Použij prosím vyhrazený gambling kanál.", ephemeral=True
            )

        if buy is None:
            emb = self._lottery_build_status_embed()
            return await itx.response.send_message(embed=emb, ephemeral=True)

        # purchase
        if buy <= 0:
            return await itx.response.send_message("Počet losů musí být kladný.", ephemeral=True)

        cost = buy * self.lottery_ticket_price
        bal = await _get_points(itx.user.id)
        if bal < cost:
            return await itx.response.send_message(
                f"Nedostatek bodů. Cena: {cost}, zůstatek: {bal}.", ephemeral=True
            )
        try:
            await EconomyQueries.spend_points(
                database_service.pool, itx.user.id, cost, meta=f"lottery:buy:{buy}"
            )
        except Exception:
            bal = await _get_points(itx.user.id)
            return await itx.response.send_message(
                f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
            )

        # persist tickets first; refund if persistence fails so we never take
        # points without recording the tickets.
        try:
            await LotteryQueries.add_tickets(database_service.pool, itx.user.id, buy, cost)
        except Exception:
            await EconomyQueries.award_points(
                database_service.pool, itx.user.id, cost, meta="lottery:refund"
            )
            return await itx.response.send_message(
                "Nákup losů se nezdařil, body byly vráceny.", ephemeral=True
            )

        # update in-memory mirror
        self.lottery_pool += cost
        self.lottery_tickets[itx.user.id] = self.lottery_tickets.get(itx.user.id, 0) + buy
        emb = self._lottery_build_status_embed(
            note=f"Zakoupeno **{buy}** losů (cena {cost}). Děkujeme!"
        )
        await itx.response.send_message(embed=emb, ephemeral=True)


# ================= BLACKJACK VIEW =================
class BlackjackView(_SafeView):
    def __init__(self, cog: CasinoCog, user_id: int, initial_bet: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.bet = initial_bet
        self.double_used = False
        self.closed = False
        # double-click / double-spend guard for the action buttons
        self._processing = False

        # fairness
        self.server_seed = secrets.token_hex(16)
        self.deck = _draw_deck(4)
        self.deck_hash = hashlib.sha256(
            (self.server_seed + ":" + ",".join(self.deck)).encode()
        ).hexdigest()

        # hands
        self.player: list[str] = []
        self.dealer: list[str] = []
        self.revealed = False
        # populated by _finish so the result line survives into build_embed()
        # (needed for the immediate-blackjack path where start_game settles
        # before the first message is even sent).
        self.result_line: str | None = None

    async def interaction_check(self, itx: Interaction) -> bool:
        if itx.user.id != self.user_id:
            await self._safe_send(itx, "Tohle není tvoje session.", ephemeral=True)
            return False
        return True

    async def start_game(self):
        # deal 2/2
        self.player.append(self.deck.pop())
        self.dealer.append(self.deck.pop())
        self.player.append(self.deck.pop())
        self.dealer.append(self.deck.pop())

        _p_total, p_bj = _hand_total(self.player)
        _d_total, d_bj = _hand_total(self.dealer)

        if p_bj or d_bj:
            await asyncio.sleep(0.5)
            await self._finish(final=True)

    def build_embed(self) -> discord.Embed:
        p_total, p_bj = _hand_total(self.player)
        if self.revealed:
            d_total, d_bj = _hand_total(self.dealer)
            dealer_line = (
                f"{_cards_str(self.dealer)}  (**{d_total}**{' blackjack' if d_bj else ''})"
            )
        else:
            dealer_line = f"{self.dealer[0]}  [🂠 skrytá]"

        emb = discord.Embed(
            title="🃏 Blackjack",
            color=discord.Color.green() if not self.revealed else discord.Color.gold(),
        )
        emb.add_field(
            name="Tvoje ruka",
            value=f"{_cards_str(self.player)}  (**{p_total}**{' blackjack' if p_bj else ''})",
            inline=False,
        )
        emb.add_field(name="Dealer", value=dealer_line, inline=False)

        bal_hint = f"💰 Sázka: **{self.bet}**  •  Zůstatek: **{self._balance_hint()}**"
        emb.add_field(name="Stav", value=bal_hint, inline=False)

        if self.result_line:
            emb.add_field(name="Výsledek", value=self.result_line, inline=False)

        emb.set_footer(
            text=f"Fairness: SHA256 = {self.deck_hash}"
            + (" • odhalen seed níže" if self.revealed else "")
        )

        # buttons state
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = False

        # disable ineligible buttons
        if self.revealed or self.closed:
            self._disable_all()
        else:
            if self.double_used or len(self.player) != 2:
                self._button("double").disabled = True

        return emb

    def _button(self, key: str) -> discord.ui.Button:
        for b in self.children:
            if isinstance(b, discord.ui.Button) and b.custom_id == key:
                return b  # type: ignore
        raise KeyError(key)

    def _disable_all(self):
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

    def _balance_hint(self) -> str:
        # we don’t fetch every time (just hint); accurate deltas are sent in the result
        return "viz výsledek"

    async def _finish(self, final: bool = False, itx: Interaction | None = None):
        """Reveal dealer and settle if final."""
        self.revealed = True

        # Dealer draws if not final immediate BJ
        p_total, p_bj = _hand_total(self.player)
        d_total, d_bj = _hand_total(self.dealer)

        if not (p_bj or d_bj):
            # dealer stands on soft 17+
            while True:
                d_total, _ = _hand_total(self.dealer)
                # treat soft: if any ace counted as 11 and total==17, we stand (S17)
                if d_total >= 17:
                    break
                self.dealer.append(self.deck.pop())

        # Compute result
        p_total, p_bj = _hand_total(self.player)
        d_total, d_bj = _hand_total(self.dealer)
        bet_total = self.bet + (self.bet if self.double_used else 0)

        result = ""
        payout = 0

        def _lose():
            return "❌ Prohra – sázka propadá."

        def _push():
            return "➖ Push – vrácení sázky."

        def _win(mult: float = 1.0):
            return f"✅ Výhra ×{mult:.2f}"

        if p_bj and d_bj:
            # push
            payout = bet_total
            result = _push()
        elif p_bj:
            payout = int(bet_total + bet_total * 1.5)
            result = _win(1.5)
        elif d_bj:
            payout = 0
            result = _lose()
        else:
            if p_total > 21:
                payout = 0
                result = _lose()
            elif d_total > 21 or p_total > d_total:
                payout = bet_total * 2
                result = _win(1.00)
            elif p_total == d_total:
                payout = bet_total
                result = _push()
            else:
                payout = 0
                result = _lose()

        # Award payout (already spent bet upfront)
        delta = payout - bet_total
        if payout > 0:
            await EconomyQueries.award_points(
                database_service.pool, self.user_id, payout, meta="blackjack:payout"
            )

        bal = await _get_points(self.user_id)

        # Stash the result so build_embed renders it (covers the immediate-BJ
        # path where the first message is sent by the command after settling).
        self.result_line = f"{result}\nBilance: **{delta:+d}**  •  Nový zůstatek: **{bal}**"

        # Final embed
        final_emb = self.build_embed()
        final_emb.set_footer(text=f"Fairness: SHA256={self.deck_hash} • seed={self.server_seed}")

        self._disable_all()
        if itx:
            await self._safe_edit(itx, embed=final_emb, view=self)
        # If called from timeout or start_game immediate BJ, will be re-rendered by caller.

    # Buttons
    @discord.ui.button(label="Hit", style=discord.ButtonStyle.primary, custom_id="hit")
    async def hit(self, itx: Interaction, _: discord.ui.Button):
        if self._processing or self.revealed or self.closed:
            return
        self._processing = True
        try:
            self.player.append(self.deck.pop())
            p_total, _ = _hand_total(self.player)
            if p_total > 21:
                # bust → finish
                await self._finish(final=True, itx=itx)
                return
            await self._safe_edit(itx, embed=self.build_embed(), view=self)
        finally:
            self._processing = False

    @discord.ui.button(label="Stand", style=discord.ButtonStyle.success, custom_id="stand")
    async def stand(self, itx: Interaction, _: discord.ui.Button):
        if self._processing or self.revealed or self.closed:
            return
        self._processing = True
        try:
            await self._finish(final=True, itx=itx)
        finally:
            self._processing = False

    @discord.ui.button(label="Double", style=discord.ButtonStyle.danger, custom_id="double")
    async def double(self, itx: Interaction, btn: discord.ui.Button):
        if self._processing or self.revealed or self.closed:
            return
        # Only first action
        if self.double_used or len(self.player) != 2:
            return await self._safe_send(itx, "Double nyní nelze.", ephemeral=True)
        self._processing = True
        try:
            # Charge extra bet
            try:
                await EconomyQueries.spend_points(
                    database_service.pool, self.user_id, self.bet, meta="blackjack:double"
                )
            except Exception:
                bal = await _get_points(self.user_id)
                return await self._safe_send(
                    itx, f"Nedostatek bodů pro double. Zůstatek: {bal}.", ephemeral=True
                )

            self.double_used = True
            # draw one and stand
            self.player.append(self.deck.pop())
            await self._finish(final=True, itx=itx)
        finally:
            self._processing = False

    async def on_timeout(self) -> None:
        if self.closed or self.revealed:
            return
        self.closed = True
        # auto-stand
        with contextlib.suppress(Exception):
            await self._finish(final=True)


# ================= RPS VIEW =================
class RPSView(_SafeView):
    CHOICES: ClassVar[list[tuple[str, str]]] = [("✊", "rock"), ("✋", "paper"), ("✌️", "scissors")]

    def __init__(self, cog: CasinoCog, user_id: int, bet: int):
        super().__init__(timeout=90)
        self.cog = cog
        self.user_id = user_id
        self.bet = bet
        # double-click / double-spend guard
        self._processing = False
        self._done = False

    def build_embed(self, state: str) -> discord.Embed:
        emb = discord.Embed(
            title="✊✋✌️ Kámen–Nůžky–Papír", description=state, color=discord.Color.blurple()
        )
        emb.add_field(name="Sázka", value=str(self.bet))
        return emb

    async def _resolve(self, itx: Interaction, player: str):
        # Guard against double-clicks resolving the same round twice.
        if self._processing or self._done:
            return
        self._processing = True
        # Mark done up front: if anything after the payout raises (e.g. a DB read
        # for the balance), a retry click must not pay the same round again.
        self._done = True
        try:
            await self._resolve_inner(itx, player)
        finally:
            self._processing = False

    async def _resolve_inner(self, itx: Interaction, player: str):
        # animate
        await self._safe_edit(
            itx, embed=self.build_embed(f"Zvoleno: {player}. Bot přemýšlí…"), view=self
        )
        await asyncio.sleep(1.0)

        bot = secrets.choice([c for _, c in self.CHOICES])
        res = {
            ("rock", "scissors"): 1,
            ("paper", "rock"): 1,
            ("scissors", "paper"): 1,
            ("scissors", "rock"): -1,
            ("rock", "paper"): -1,
            ("paper", "scissors"): -1,
        }.get((player, bot), 0)

        delta = 0
        if res > 0:
            delta = self.bet  # net
            await EconomyQueries.award_points(
                database_service.pool, self.user_id, self.bet * 2, meta="rps:win"
            )
        elif res == 0:
            delta = 0
            await EconomyQueries.award_points(
                database_service.pool, self.user_id, self.bet, meta="rps:tie"
            )
        else:
            delta = -self.bet  # already paid

        bal = await _get_points(self.user_id)
        text = f"Ty: **{player}**  •  Bot: **{bot}**\nBilance: **{delta:+d}**  •  Nový zůstatek: **{bal}**"
        emb = self.build_embed(text)
        for ch in self.children:
            if isinstance(ch, discord.ui.Button):
                ch.disabled = True
        await self._safe_edit(itx, embed=emb, view=self)

    @discord.ui.button(label="✊", style=discord.ButtonStyle.secondary)
    async def rock(self, itx: Interaction, _: discord.ui.Button):
        await self._resolve(itx, "rock")

    @discord.ui.button(label="✋", style=discord.ButtonStyle.secondary)
    async def paper(self, itx: Interaction, _: discord.ui.Button):
        await self._resolve(itx, "paper")

    @discord.ui.button(label="✌️", style=discord.ButtonStyle.secondary)
    async def scissors(self, itx: Interaction, _: discord.ui.Button):
        await self._resolve(itx, "scissors")


# ================= COINFLIP VIEW =================
class CoinflipView(_SafeView):
    def __init__(self, cog: CasinoCog, user_id: int, bet: int):
        super().__init__(timeout=60)
        self.cog = cog
        self.user_id = user_id
        self.bet = bet
        # double-click / double-spend guard
        self._processing = False
        self._done = False

    def build_embed(self, state: str) -> discord.Embed:
        emb = discord.Embed(title="🪙 Coinflip", description=state, color=discord.Color.gold())
        emb.add_field(name="Sázka", value=str(self.bet))
        return emb

    async def _flip(self, itx: Interaction, pick: str):
        # Guard against double-clicks resolving the same round twice.
        if self._processing or self._done:
            return
        self._processing = True
        # Mark done up front so a failure after the payout cannot be retried.
        self._done = True
        try:
            await self._flip_inner(itx, pick)
        finally:
            self._processing = False

    async def _flip_inner(self, itx: Interaction, pick: str):
        # simple animation
        await self._safe_edit(
            itx, embed=self.build_embed(f"Zvoleno: **{pick}**\nTočím mincí…"), view=self
        )
        for _ in range(3):
            await asyncio.sleep(0.4)
            await self._safe_edit(itx, embed=self.build_embed("…"), view=self)

        outcome = secrets.choice(["Heads", "Tails"])
        win = outcome == pick

        delta = 0
        if win:
            delta = self.bet
            await EconomyQueries.award_points(
                database_service.pool, self.user_id, self.bet * 2, meta="coinflip:win"
            )
        else:
            delta = -self.bet

        bal = await _get_points(self.user_id)
        txt = f"Výsledek: **{outcome}**\nBilance: **{delta:+d}**  •  Nový zůstatek: **{bal}**"
        emb = self.build_embed(txt)
        for ch in self.children:
            if isinstance(ch, discord.ui.Button):
                ch.disabled = True
        await self._safe_edit(itx, embed=emb, view=self)

    @discord.ui.button(label="Heads", style=discord.ButtonStyle.primary)
    async def heads(self, itx: Interaction, _: discord.ui.Button):
        await self._flip(itx, "Heads")

    @discord.ui.button(label="Tails", style=discord.ButtonStyle.primary)
    async def tails(self, itx: Interaction, _: discord.ui.Button):
        await self._flip(itx, "Tails")


# ================= MINES VIEW =================
class MinesView(_SafeView):
    SIZE = 5

    def __init__(self, cog: CasinoCog, user_id: int, bet: int, mines: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = user_id
        self.bet = bet
        self.mines = mines
        self.grid: list[list[str]] = [
            [" "] * self.SIZE for _ in range(self.SIZE)
        ]  # " " hidden, "💣" mine, "💎" safe
        self.revealed = [[False] * self.SIZE for _ in range(self.SIZE)]
        self.placed = False
        self.safe_count = 0
        self.dead = False
        # set once the round is settled (boom or cashout) so a double-click on
        # Cash Out / a final tile can't pay out / resolve twice.
        self._settled = False
        self._processing = False

        # Precompute random order for placement fairness
        self._seed = secrets.token_hex(8)
        self._rng = secrets.SystemRandom()

        # Cashout button
        self.cash_btn = discord.ui.Button(label="Cash Out", style=discord.ButtonStyle.success)
        self.cash_btn.callback = self.cashout  # type: ignore
        self.add_item(self.cash_btn)

        # Add 25 field buttons
        for r in range(self.SIZE):
            for c in range(self.SIZE):
                btn = discord.ui.Button(
                    label=f"{chr(65+r)}{c+1}",
                    style=discord.ButtonStyle.secondary,
                    row=r,
                    custom_id=f"m{r}_{c}",
                )

                async def handler(itx: Interaction, rr=r, cc=c, _btn=btn):
                    await self.pick(itx, rr, cc, _btn)

                btn.callback = handler  # type: ignore
                self.add_item(btn)

    def build_embed(self, note: str = "") -> discord.Embed:
        emb = discord.Embed(
            title="💣 Mines (5×5)",
            color=discord.Color.red() if self.dead else discord.Color.green(),
        )
        emb.add_field(name="Sázka", value=str(self.bet))
        emb.add_field(name="Miny", value=str(self.mines))
        emb.add_field(name="Bezpečné odhaleno", value=str(self.safe_count))
        if not self.dead and self.safe_count > 0:
            emb.add_field(
                name="Aktuální výplata",
                value=f"{self._multiplier():.2f}× → **{self._payout()}** bodů",
                inline=False,
            )
        if note:
            emb.add_field(name="Info", value=note, inline=False)
        emb.set_footer(text=f"Seed: {self._seed}")
        return emb

    def _multiplier(self) -> float:
        """Fair Mines multiplier with a house edge.

        After revealing ``safe_count`` safe tiles on a 25-tile board with
        ``mines`` mines, the probability of having survived this far is
        ``prod_{i=0..k-1} (safe_tiles - i) / (total_tiles - i)``. The zero-edge
        fair multiplier is the reciprocal of that survival probability; we then
        multiply by (1 - edge) so the house keeps a small margin. Returns 1.0
        when nothing safe has been revealed yet (so a 0-reveal cashout is just a
        refund, never disabled — but see cashout()).
        """
        # WATCH OUT for the first tile: mines are placed only AFTER the first
        # click and skip the clicked tile (see `pick`), so the first reveal is
        # safe with 100% certainty. The original formula computed survival over
        # all 25 tiles, as if the first move were a risk too, and paid
        # (1-edge)*25/(25-mines) for it. With 8 mines that is 1.41: a player bet
        # 1,000, clicked once on a guaranteed-safe tile, cashed out 1,411 and
        # could repeat it forever. A risk-free infinite source of points.
        #
        # Correct: the first reveal earns nothing (it is free); risk starts with
        # the second tile, and at that point there are 24 unknown tiles, not 25.
        if self.safe_count <= 1:
            return 1.0  # nothing won -> cashout is a plain refund of the bet
        unknown = self.SIZE * self.SIZE - 1  # 24 tiles after the first reveal
        safe_unknown = unknown - self.mines
        survival = 1.0
        for i in range(self.safe_count - 1):  # only the risky reveals
            survival *= (safe_unknown - i) / (unknown - i)
        if survival <= 0:
            return 1.0
        return (1.0 - CRASH_HOUSE_EDGE) / survival

    def _payout(self) -> int:
        return int(self.bet * self._multiplier())

    async def pick(self, itx: Interaction, r: int, c: int, btn: discord.ui.Button):
        if self.dead or self._settled:
            return await self._safe_send(itx, "Hra skončila.", ephemeral=True)
        if self.revealed[r][c]:
            return await self._safe_send(itx, "Už odhaleno.", ephemeral=True)

        # Place mines after first safe click
        if not self.placed:
            cells = [
                (rr, cc)
                for rr in range(self.SIZE)
                for cc in range(self.SIZE)
                if not (rr == r and cc == c)
            ]
            self._rng.shuffle(cells)
            for mr, mc in cells[: self.mines]:
                self.grid[mr][mc] = "💣"
            self.placed = True

        # Reveal
        self.revealed[r][c] = True
        if self.grid[r][c] == "💣":
            # Boom
            self.dead = True
            # disable all field buttons
            for item in self.children:
                if (
                    isinstance(item, discord.ui.Button)
                    and item.custom_id
                    and item.custom_id.startswith("m")
                ):
                    item.disabled = True
            self.cash_btn.disabled = True

            delta = -self.bet  # already spent
            bal = await _get_points(self.user_id)
            emb = self.build_embed(
                note=f"💥 Narazil jsi na minu! Bilance: **{delta:+d}** • Zůstatek: **{bal}**"
            )
            return await self._safe_edit(itx, embed=emb, view=self)

        # Safe
        self.grid[r][c] = "💎"
        self.safe_count += 1
        btn.style = discord.ButtonStyle.success
        btn.label = "💎"
        await self._safe_edit(
            itx, embed=self.build_embed(note="Bezpečné! Můžeš pokračovat nebo Cash Out."), view=self
        )

    async def cashout(self, itx: Interaction):
        if self.dead or self._settled or self._processing:
            return
        if self.safe_count <= 0:
            return await self._safe_send(
                itx, "Nejdřív odhal aspoň jedno bezpečné pole.", ephemeral=True
            )
        self._processing = True
        try:
            self._settled = True
            payout = self._payout()
            delta = payout - self.bet
            if payout > 0:
                await EconomyQueries.award_points(
                    database_service.pool, self.user_id, payout, meta=f"mines:cashout:{self.mines}"
                )
            bal = await _get_points(self.user_id)

            # lock board
            for item in self.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True

            emb = self.build_embed(
                note=f"💰 Cash Out: výplata **{payout}** • Bilance: **{delta:+d}** • Nový zůstatek: **{bal}**"
            )
            await self._safe_edit(itx, embed=emb, view=self)
        finally:
            self._processing = False


# ================= ROULETTE VIEW =================
class RouletteView(_SafeView):
    REDS: ClassVar[set[int]] = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
    BLACKS = set(range(1, 37)) - REDS

    def __init__(self, cog: CasinoCog, user_id: int, balance: int, unit_bet: int = 10):
        super().__init__(timeout=300)
        self.cog = cog
        self.user_id = user_id
        self.unit = unit_bet
        self.balance_hint = balance
        # bets: list of dicts {"type":..., "value":..., "amt":...}
        self.bets: list[dict] = []
        # Frozen copy of the bets from the moment points were charged (see `_spin`).
        # Only this copy is evaluated, never the live `self.bets`.
        self.locked_bets: list[dict] = []
        self.spun = False
        self._processing = False

        # Controls
        self.add_item(
            discord.ui.Button(label="-10", style=discord.ButtonStyle.secondary, custom_id="ru_dec")
        )
        self.add_item(
            discord.ui.Button(label="+10", style=discord.ButtonStyle.secondary, custom_id="ru_inc")
        )
        self.add_item(
            discord.ui.Button(label="Red", style=discord.ButtonStyle.danger, custom_id="ru_red")
        )
        self.add_item(
            discord.ui.Button(
                label="Black", style=discord.ButtonStyle.primary, custom_id="ru_black"
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Clear", style=discord.ButtonStyle.secondary, custom_id="ru_clear"
            )
        )

        self.add_item(
            discord.ui.Button(label="Odd", style=discord.ButtonStyle.secondary, custom_id="ru_odd")
        )
        self.add_item(
            discord.ui.Button(
                label="Even", style=discord.ButtonStyle.secondary, custom_id="ru_even"
            )
        )
        self.add_item(
            discord.ui.Button(label="1–18", style=discord.ButtonStyle.secondary, custom_id="ru_low")
        )
        self.add_item(
            discord.ui.Button(
                label="19–36", style=discord.ButtonStyle.secondary, custom_id="ru_high"
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Confirm & Spin", style=discord.ButtonStyle.success, custom_id="ru_spin"
            )
        )

        self.add_item(
            discord.ui.Button(
                label="Dozen 1", style=discord.ButtonStyle.secondary, custom_id="ru_dz1"
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Dozen 2", style=discord.ButtonStyle.secondary, custom_id="ru_dz2"
            )
        )
        self.add_item(
            discord.ui.Button(
                label="Dozen 3", style=discord.ButtonStyle.secondary, custom_id="ru_dz3"
            )
        )
        self.add_item(
            discord.ui.Button(label="Col 1", style=discord.ButtonStyle.secondary, custom_id="ru_c1")
        )
        self.add_item(
            discord.ui.Button(label="Col 2", style=discord.ButtonStyle.secondary, custom_id="ru_c2")
        )

        self.add_item(
            discord.ui.Button(label="Col 3", style=discord.ButtonStyle.secondary, custom_id="ru_c3")
        )

        sel = discord.ui.Select(
            placeholder="Přidat Straight (číslo 0–36)",
            options=[discord.SelectOption(label=str(n), value=str(n)) for n in range(37)],
            min_values=1,
            max_values=1,
            custom_id="ru_num",
        )

        async def on_select(itx: Interaction):
            if not await self._guard(itx):
                return
            # The select has its own callback, so it bypasses the router. It needs
            # the same lock, otherwise Straight would stay open even after the spin
            # (and Straight pays 36×, the most expensive variant of the exploit).
            if self.spun or self._processing:
                return await self._safe_send(
                    itx, "Kolo už se točí — sázky jsou uzavřené.", ephemeral=True
                )
            n = int(sel.values[0])
            self.bets.append({"type": "STRAIGHT", "value": n, "amt": self.unit})
            await self._safe_edit(itx, embed=self.build_embed(), view=self)

        sel.callback = on_select  # type: ignore
        self.add_item(sel)

        # Wire every control button to the central router. Without this the
        # buttons had no callback at all, so clicking any of them produced an
        # "interaction failed" error (only the Straight select worked).
        for item in self.children:
            if isinstance(item, discord.ui.Button) and item.custom_id:

                async def _btn_cb(itx: Interaction, _cid=item.custom_id):
                    await self.interaction_check_and_route(itx, _cid)

                item.callback = _btn_cb  # type: ignore

    async def interaction_check(self, itx: Interaction) -> bool:
        return itx.user.id == self.user_id

    async def _guard(self, itx: Interaction) -> bool:
        if itx.user.id != self.user_id:
            await self._safe_send(itx, "Tohle není tvoje session.", ephemeral=True)
            return False
        return True

    def _bets_summary(self) -> tuple[str, int]:
        if not self.bets:
            return "Zatím žádné sázky.", 0
        lines = []
        total = 0
        for b in self.bets:
            kind = b["type"]
            val = b["value"]
            amt = b["amt"]
            total += amt
            label = kind if kind != "STRAIGHT" else f"Straight {val}"
            lines.append(f"• {label}: {amt}")
        return "\n".join(lines), total

    def build_embed(self, result_text: str = "") -> discord.Embed:
        bets_text, total = self._bets_summary()
        emb = discord.Embed(title="🎡 Roulette (evropská)", color=discord.Color.dark_teal())
        emb.add_field(name="Jednotka sázky", value=str(self.unit))
        emb.add_field(name="Zůstatek (orientační)", value=str(self.balance_hint))
        emb.add_field(name=f"Sázky (celkem {total})", value=bets_text, inline=False)
        if result_text:
            emb.add_field(name="Výsledek", value=result_text, inline=False)
        emb.set_footer(text="Typy: Red/Black/Odd/Even/Low/High • Dozens/Columns • Straight (0–36)")
        return emb

    # --- Button routing ---
    async def interaction_check_and_route(self, itx: Interaction, cid: str):
        if not await self._guard(itx):
            return
        # WATCH OUT: the betting router had to get the same lock that `_spin` has.
        # It only checked the user ID, and after charging points `_spin` waits
        # `asyncio.sleep(1.2)` for the animation. During those 1.2 s one could
        # click Red + Black + Odd + Even + dozens; the bets were added to the live
        # `self.bets`, which was only evaluated afterwards, so they were **paid
        # out but never charged** (three of those six chances win every time
        # zero does not come up). This guard + the frozen `locked_bets` in `_spin`
        # are two independent safeguards against the same thing; keep both.
        if self.spun or self._processing:
            return await self._safe_send(
                itx, "Kolo už se točí — sázky jsou uzavřené.", ephemeral=True
            )
        if cid == "ru_dec":
            self.unit = max(1, self.unit - 10)
        elif cid == "ru_inc":
            self.unit = min(self.cog.max_bet, self.unit + 10)
        elif cid == "ru_red":
            self.bets.append({"type": "RED", "value": None, "amt": self.unit})
        elif cid == "ru_black":
            self.bets.append({"type": "BLACK", "value": None, "amt": self.unit})
        elif cid == "ru_odd":
            self.bets.append({"type": "ODD", "value": None, "amt": self.unit})
        elif cid == "ru_even":
            self.bets.append({"type": "EVEN", "value": None, "amt": self.unit})
        elif cid == "ru_low":
            self.bets.append({"type": "LOW", "value": None, "amt": self.unit})
        elif cid == "ru_high":
            self.bets.append({"type": "HIGH", "value": None, "amt": self.unit})
        elif cid == "ru_dz1":
            self.bets.append({"type": "DOZEN", "value": 1, "amt": self.unit})
        elif cid == "ru_dz2":
            self.bets.append({"type": "DOZEN", "value": 2, "amt": self.unit})
        elif cid == "ru_dz3":
            self.bets.append({"type": "DOZEN", "value": 3, "amt": self.unit})
        elif cid == "ru_c1":
            self.bets.append({"type": "COL", "value": 1, "amt": self.unit})
        elif cid == "ru_c2":
            self.bets.append({"type": "COL", "value": 2, "amt": self.unit})
        elif cid == "ru_c3":
            self.bets.append({"type": "COL", "value": 3, "amt": self.unit})
        elif cid == "ru_clear":
            self.bets.clear()
        elif cid == "ru_spin":
            await self._spin(itx)
            return
        await self._safe_edit(itx, embed=self.build_embed(), view=self)

    async def _spin(self, itx: Interaction):
        if self.spun or self._processing:
            return await self._safe_send(itx, "Kolo se už točilo.", ephemeral=True)
        self._processing = True
        try:
            # charge total
            _, total = self._bets_summary()
            if total <= 0:
                return await self._safe_send(itx, "Žádné sázky.", ephemeral=True)

            # Freeze exactly the set of bets that points are charged for now.
            # Evaluation runs only after the animation, so iterating the live
            # `self.bets` meant paying out bets added in the meantime too (see
            # the comment in `interaction_check_and_route`).
            self.locked_bets = [dict(b) for b in self.bets]

            # check balance fresh
            bal = await _get_points(itx.user.id)
            if bal < total:
                return await self._safe_send(
                    itx, f"Nedostatek bodů. Potřeba: {total}, zůstatek: {bal}.", ephemeral=True
                )
            try:
                await EconomyQueries.spend_points(
                    database_service.pool, itx.user.id, total, meta="roulette:bet"
                )
            except Exception:
                bal = await _get_points(itx.user.id)
                return await self._safe_send(
                    itx, f"Nedostatek bodů. Zůstatek: {bal}.", ephemeral=True
                )

            # past the point of no refund: lock the round in
            self.spun = True

            # spin anim
            await self._safe_edit(itx, embed=self.build_embed("Točím… 🎲"), view=self)
            await asyncio.sleep(1.2)

            n = secrets.randbelow(37)  # 0–36, secrets-backed (real points at stake)
            color = "🟢" if n == 0 else ("🔴" if n in self.REDS else "⚫")
            outcome = f"{color} **{n}**"
            win_total = 0

            for b in self.locked_bets:  # NEVER self.bets; see the lock above
                amt = b["amt"]
                kind = b["type"]
                val = b["value"]
                if kind == "STRAIGHT":
                    if n == val:
                        win_total += amt * 36
                elif kind in ("RED", "BLACK"):
                    ok = (n in self.REDS) if kind == "RED" else (n in self.BLACKS)
                    if n != 0 and ok:
                        win_total += amt * 2
                elif kind in ("ODD", "EVEN"):
                    if n != 0:
                        ok = (n % 2 == 1) if kind == "ODD" else (n % 2 == 0)
                        if ok:
                            win_total += amt * 2
                elif kind in ("LOW", "HIGH"):
                    if kind == "LOW" and (1 <= n <= 18):
                        win_total += amt * 2
                    if kind == "HIGH" and (19 <= n <= 36):
                        win_total += amt * 2
                elif kind == "DOZEN":
                    if val == 1 and (1 <= n <= 12):
                        win_total += amt * 3
                    if val == 2 and (13 <= n <= 24):
                        win_total += amt * 3
                    if val == 3 and (25 <= n <= 36):
                        win_total += amt * 3
                elif kind == "COL":
                    mod = n % 3
                    if n != 0:
                        if val == 1 and mod == 1:
                            win_total += amt * 3
                        if val == 2 and mod == 2:
                            win_total += amt * 3
                        if val == 3 and mod == 0:
                            win_total += amt * 3

            if win_total > 0:
                await EconomyQueries.award_points(
                    database_service.pool, itx.user.id, win_total, meta="roulette:win"
                )

            new_bal = await _get_points(itx.user.id)
            delta = win_total - total
            text = f"Výsledek: {outcome}\nBilance: **{delta:+d}** • Nový zůstatek: **{new_bal}**"
            # lock bets after round
            for c in self.children:
                if isinstance(c, (discord.ui.Button, discord.ui.Select)):
                    c.disabled = True
            await self._safe_edit(itx, embed=self.build_embed(text), view=self)
        finally:
            self._processing = False

    async def on_timeout(self) -> None:
        for c in self.children:
            if isinstance(c, (discord.ui.Button, discord.ui.Select)):
                c.disabled = True


# ================= BACCARAT VIEW =================
class BaccaratView(_SafeView):
    def __init__(self, cog: CasinoCog, user_id: int, bet: int, side: str):
        super().__init__(timeout=120)
        self.cog = cog
        self.user_id = user_id
        self.bet = bet
        self.side = side  # 'player' | 'banker' | 'tie'
        self.deck = _draw_deck(6)
        self.player: list[str] = []
        self.banker: list[str] = []
        self.ended = False
        self._processing = False

        self.deal_btn = discord.ui.Button(label="Deal", style=discord.ButtonStyle.success)
        self.deal_btn.callback = self.deal  # type: ignore
        self.add_item(self.deal_btn)

    def build_embed(self, note: str = "") -> discord.Embed:
        emb = discord.Embed(title="🎴 Baccarat", color=discord.Color.blue())
        emb.add_field(name="Sázka", value=str(self.bet))
        emb.add_field(name="Strana", value=self.side.capitalize())
        if self.player:
            p_total = _baccarat_total(self.player)
            b_total = _baccarat_total(self.banker)
            emb.add_field(
                name="Player", value=f"{_cards_str(self.player)}  (**{p_total}**)", inline=False
            )
            emb.add_field(
                name="Banker", value=f"{_cards_str(self.banker)}  (**{b_total}**)", inline=False
            )
        if note:
            emb.add_field(name="Info", value=note, inline=False)
        return emb

    async def deal(self, itx: Interaction):
        if self.ended or self._processing:
            return
        self._processing = True
        # Initial two each
        self.player = [self.deck.pop(), self.deck.pop()]
        self.banker = [self.deck.pop(), self.deck.pop()]
        await self._safe_edit(itx, embed=self.build_embed("Rozdáno…"), view=self)
        await asyncio.sleep(1.0)

        p = _baccarat_total(self.player)
        b = _baccarat_total(self.banker)

        # Naturals
        if p in (8, 9) or b in (8, 9):
            await self._finish(itx)
            return

        # Player draw rule
        third_player: str | None = None
        if p <= 5:
            third_player = self.deck.pop()
            self.player.append(third_player)
            await self._safe_edit(
                itx, embed=self.build_embed("Player bere třetí kartu…"), view=self
            )
            await asyncio.sleep(1.0)
            p = _baccarat_total(self.player)

        # Banker draw rule (simplified correct rules)
        def banker_drawn(b_total: int, p_third: str | None) -> bool:
            if p_third is None:
                # if player stood: banker draws on <=5
                return b_total <= 5
            # map third card value 0-9
            r = p_third[:-1]
            v = 0
            if r in ("10", "J", "Q", "K"):
                v = 0
            elif r == "A":
                v = 1
            else:
                v = int(r)
            if b_total <= 2:
                return True
            if b_total == 3:
                return v != 8
            if b_total == 4:
                return 2 <= v <= 7
            if b_total == 5:
                return 4 <= v <= 7
            if b_total == 6:
                return v in (6, 7)
            return False

        if banker_drawn(b, third_player):
            self.banker.append(self.deck.pop())
            await self._safe_edit(
                itx, embed=self.build_embed("Banker bere třetí kartu…"), view=self
            )
            await asyncio.sleep(1.0)

        await self._finish(itx)

    async def _finish(self, itx: Interaction):
        self.ended = True
        self._processing = False
        # lock button
        for i in self.children:
            if isinstance(i, discord.ui.Button):
                i.disabled = True

        p = _baccarat_total(self.player)
        b = _baccarat_total(self.banker)

        if p > b:
            winner = "player"
        elif b > p:
            winner = "banker"
        else:
            winner = "tie"

        payout = 0
        note = ""
        if winner == "tie":
            if self.side == "tie":
                payout = self.bet * 9  # 8:1 + return bet
                note = "✅ Tie 8:1"
            else:
                payout = self.bet  # push for P/B on tie
                note = "➖ Tie — push (vrácení sázky)."
        else:
            if self.side == winner:
                if winner == "banker":
                    payout = int(self.bet + self.bet * 0.95)  # 0.95:1 + return bet
                    note = "✅ Banker 0.95:1"
                else:
                    payout = self.bet * 2  # 1:1 + return bet
                    note = "✅ Player 1:1"
            else:
                payout = 0
                note = "❌ Prohra."

        if payout > 0:
            await EconomyQueries.award_points(
                database_service.pool, self.user_id, payout, meta="baccarat:payout"
            )

        bal = await _get_points(self.user_id)
        emb = self.build_embed(f"{note}\nNový zůstatek: **{bal}**")
        await self._safe_edit(itx, embed=emb, view=self)


# ================= CRASH VIEW =================
# House edge applied to the multiplier-style games (crash, mines). 4% keeps the
# games fun but ensures the casino is a slow net sink rather than a money printer.
CRASH_HOUSE_EDGE = 0.04


def _crash_point(edge: float = CRASH_HOUSE_EDGE, cap: float = 25.0) -> float:
    """Provably-fair-style crash multiplier with a real house edge.

    Uses the standard crash formula m = (1 - edge) / (1 - U), U ~ U[0,1).
    With this distribution P(crash >= x) = (1 - edge) / x for x >= 1, so the
    expected payout for a player who would cash out at any fixed target is
    exactly (1 - edge) — i.e. the house keeps `edge` on average regardless of
    strategy. Drawn from `secrets` because real points are at stake.
    """
    u = secrets.SystemRandom().random()
    # guard against u extremely close to 1 producing inf
    m = (1.0 - edge) / max(1e-9, (1.0 - u))
    return float(min(cap, max(1.0, m)))


class CrashView(_SafeView):
    def __init__(self, cog: CasinoCog, user_id: int, bet: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.user_id = user_id
        self.bet = bet
        # Crash point drawn with a proper house edge (see _crash_point).
        self.crash_at = _crash_point()
        self.running = False
        self.stopped = False
        self.current = 1.00
        # guard so a fast double-click can't cash out twice
        self._processing = False

        self.cash_btn = discord.ui.Button(label="Cash Out", style=discord.ButtonStyle.success)
        self.cash_btn.callback = self.cashout  # type: ignore
        self.add_item(self.cash_btn)

    def build_embed(self, mult: float, crashed: bool = False, note: str = "") -> discord.Embed:
        txt = f"Multiplikátor: **{mult:.2f}×**"
        if crashed:
            txt += f"\n💥 Crash na **{self.crash_at:.2f}×**"
        if note:
            txt += f"\n{note}"
        emb = discord.Embed(title="📈 Crash", description=txt, color=discord.Color.orange())
        emb.add_field(name="Sázka", value=str(self.bet))
        return emb

    def start(self, itx: Interaction):
        self.running = True
        spawn(self._run(itx))

    async def _run(self, itx: Interaction):
        # increment ~ every 0.6s
        while self.running and not self.stopped:
            await asyncio.sleep(0.6)
            if self.stopped:
                # Cashed out while sleeping: don't overwrite the cashout message.
                return
            self.current *= 1.07  # growth step
            if self.current >= self.crash_at:
                # crash
                self.stopped = True
                self.cash_btn.disabled = True
                await self._safe_edit(
                    itx,
                    embed=self.build_embed(self.crash_at, crashed=True, note="❌ Prohra."),
                    view=self,
                )
                return
            await self._safe_edit(itx, embed=self.build_embed(self.current), view=self)

    async def cashout(self, itx: Interaction):
        if self.stopped or self._processing:
            return
        self._processing = True
        self.stopped = True
        self.cash_btn.disabled = True
        try:
            payout = int(self.bet * self.current)
            delta = payout - self.bet
            if payout > 0:
                await EconomyQueries.award_points(
                    database_service.pool, self.user_id, payout, meta="crash:cashout"
                )
            bal = await _get_points(self.user_id)
            await self._safe_edit(
                itx,
                embed=self.build_embed(
                    self.current,
                    note=f"💰 Cashout @ **{self.current:.2f}×** → **{payout}** • Bilance: **{delta:+d}** • Nový zůstatek: **{bal}**",
                ),
                view=self,
            )
        finally:
            self._processing = False


# ================= HIGHER / LOWER VIEW =================
class HigherLowerView(_SafeView):
    DECKS = 4  # how many decks are in play (52 * DECKS cards)

    def __init__(self, cog: CasinoCog, user_id: int, bet: int):
        super().__init__(timeout=180)
        self.cog = cog
        self.user_id = user_id
        self.bet = bet
        self.deck = _draw_deck(self.DECKS)
        self.current: str | None = None
        # The multiplier grows by `_step_mult()`, i.e. by the ACTUAL odds of the
        # given guess, not by a fixed constant (see the comment on `_step_mult`).
        self.mult = 1.0
        self.guesses = 0  # how many times the player actually guessed (for cashout)
        self.ended = False
        self._processing = False

        self.btn_hi = discord.ui.Button(label="Higher", style=discord.ButtonStyle.primary)
        self.btn_lo = discord.ui.Button(label="Lower", style=discord.ButtonStyle.primary)
        self.btn_cash = discord.ui.Button(label="Cash Out", style=discord.ButtonStyle.success)

        self.btn_hi.callback = self.pick_higher  # type: ignore
        self.btn_lo.callback = self.pick_lower  # type: ignore
        self.btn_cash.callback = self.cashout  # type: ignore

        self.add_item(self.btn_hi)
        self.add_item(self.btn_lo)
        self.add_item(self.btn_cash)

    def _rank_val(self, card: str) -> int:
        r = card[:-1]
        order = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
        return order.index(r)

    def _win_prob(self, higher: bool) -> float:
        """Chance that the guess wins, computed from the cards actually remaining.

        The current card has already been drawn from the deck, so `self.deck` is
        exactly the set the next card is drawn from. A tie loses (that is the
        source of the house edge on extreme cards), so only strictly higher/lower
        cards count.
        """
        if self.current is None or not self.deck:
            return 0.0
        cur = self._rank_val(self.current)
        if higher:
            good = sum(1 for c in self.deck if self._rank_val(c) > cur)
        else:
            good = sum(1 for c in self.deck if self._rank_val(c) < cur)
        return good / len(self.deck)

    def _step_mult(self, higher: bool) -> float:
        """Multiplier for one correct guess = (1 - edge) / P(guess wins).

        WATCH OUT, there was an exploit here: it used to multiply by a fixed 1.2×
        regardless of the card on the table. The real odds range from ~46 % (a
        seven) to ~92 % (an ace), so the EV of one step went from −44 % to
        **+11 %**. The strategy "guess only on an ace/king, otherwise cash out
        immediately" therefore had positive EV and the casino could be milked
        forever. Deriving it from the actual probability keeps the step EV at a
        constant (1 - edge) for every card, the same principle used by Mines
        (`MinesView._multiplier`) and Crash (`_crash_point`).
        """
        p = self._win_prob(higher)
        if p <= 0.0:
            # The guess cannot win (e.g. Higher on a king): the player loses
            # anyway, the multiplier is moot. Above all, do not divide by zero.
            return 1.0
        return (1.0 - CRASH_HOUSE_EDGE) / p

    def new_round(self):
        self.current = self.deck.pop()

    def build_embed(self, note: str = "") -> discord.Embed:
        cur = self.current or "?"
        emb = discord.Embed(title="⬆️⬇️ Higher / Lower", color=discord.Color.dark_gold())
        emb.add_field(name="Aktuální karta", value=cur)
        emb.add_field(name="Multiplikátor", value=f"{self.mult:.2f}×")
        emb.add_field(name="Sázka", value=str(self.bet))
        if self.current and self.deck and not self.ended:
            # Odds are shown openly: the player sees that a safer guess pays
            # less, so "only play on an ace" is no longer a hidden advantage.
            emb.add_field(
                name="Kurz dalšího tipu",
                value=(
                    f"⬆️ Higher **{self._step_mult(True):.2f}×** "
                    f"({self._win_prob(True) * 100:.0f} %)\n"
                    f"⬇️ Lower **{self._step_mult(False):.2f}×** "
                    f"({self._win_prob(False) * 100:.0f} %)"
                ),
                inline=False,
            )
        if note:
            emb.add_field(name="Info", value=note, inline=False)
        return emb

    async def pick_higher(self, itx: Interaction):
        await self._resolve(itx, higher=True)

    async def pick_lower(self, itx: Interaction):
        await self._resolve(itx, higher=False)

    async def _resolve(self, itx: Interaction, *, higher: bool):
        if self.ended or self._processing:
            return
        if not self.deck:
            return await self._safe_send(
                itx, "Balíček došel — vyber výhru tlačítkem Cash Out.", ephemeral=True
            )
        self._processing = True
        try:
            # The odds MUST be computed before drawing the card, otherwise they
            # would be computed from a deck the drawn result is already gone from.
            step = self._step_mult(higher)
            # draw next
            nxt = self.deck.pop()
            assert self.current is not None
            self.guesses += 1
            ok = (
                (self._rank_val(nxt) > self._rank_val(self.current))
                if higher
                else (self._rank_val(nxt) < self._rank_val(self.current))
            )

            if ok:
                self.mult *= step
                self.current = nxt
                await self._safe_edit(
                    itx,
                    embed=self.build_embed(note=f"✅ Správně! Nová karta: **{nxt}**"),
                    view=self,
                )
            else:
                # Loss. A tie loses too, which is already accounted for in
                # `_win_prob` (it does not count as a favorable card), so the
                # player is paid fairly for it; the casino margin is CRASH_HOUSE_EDGE.
                self.ended = True
                for b in self.children:
                    if isinstance(b, discord.ui.Button):
                        b.disabled = True
                await self._safe_edit(
                    itx,
                    embed=self.build_embed(note=f"❌ Špatně! Byla karta **{nxt}**. Prohra."),
                    view=self,
                )
        finally:
            self._processing = False

    async def cashout(self, itx: Interaction):
        if self.ended or self._processing:
            return
        # Cashout without a single guess = full refund of the bet, i.e. a risk-free
        # peek at the first card. Combined with the fixed multiplier this formed
        # the whole strategy "look at the card; if it is extreme, guess, otherwise
        # cash out". MinesView.cashout has the same guard (`safe_count <= 0`).
        if self.guesses <= 0:
            return await self._safe_send(
                itx, "Nejdřív aspoň jednou tipni (Higher/Lower).", ephemeral=True
            )
        self._processing = True
        self.ended = True
        try:
            for b in self.children:
                if isinstance(b, discord.ui.Button):
                    b.disabled = True
            payout = int(self.bet * self.mult)
            delta = payout - self.bet
            if payout > 0:
                await EconomyQueries.award_points(
                    database_service.pool, self.user_id, payout, meta="hol:cashout"
                )
            bal = await _get_points(self.user_id)
            await self._safe_edit(
                itx,
                embed=self.build_embed(
                    note=f"💰 Cash Out: **{payout}** • Bilance: **{delta:+d}** • Nový zůstatek: **{bal}**"
                ),
                view=self,
            )
        finally:
            self._processing = False

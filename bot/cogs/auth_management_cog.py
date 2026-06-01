"""
bot/cogs/auth_management_cog.py
Comprehensive authentication management system with yearly re-verification
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Set

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.services.logging_service import LogLevel

logger = logging.getLogger(__name__)


def _clean_role_id_set(*role_ids) -> Set[int]:
    """Build a set of valid role IDs, dropping ``None`` and ``0``.

    ``0`` is the "unset" sentinel for optional roles (moderator/vip default to
    ``"0"`` in config). No real Discord role has id 0, so leaving it in the
    protected/admin sets is at best dead weight and at worst masks bugs. Pure +
    testable.
    """
    out: Set[int] = set()
    for rid in role_ids:
        if rid is None:
            continue
        try:
            rid_int = int(rid)
        except (TypeError, ValueError):
            continue
        if rid_int > 0:
            out.add(rid_int)
    return out


def user_is_active(row) -> bool:
    """Pure helper: is a ``users`` row an active (verified) account?

    Tolerates ``None`` (user not in DB) and mapping-like rows. Used by
    ``claim_role`` and friends so the gate is unit-testable without a DB.
    """
    if not row:
        return False
    try:
        return row["activity"] == 1
    except (KeyError, TypeError):
        return False


def estimate_purge_minutes(queue_len: int, batch_size: int = 100, interval_minutes: int = 5) -> float:
    """Pure helper: estimate purge ETA in minutes for ``queue_len`` users."""
    if queue_len <= 0 or batch_size <= 0:
        return 0.0
    import math

    batches = math.ceil(queue_len / batch_size)
    return round(batches * interval_minutes, 1)


class AuthManagementCog(commands.Cog):
    """Manages yearly re-verification and authentication enforcement"""
    
    def __init__(self, bot, db_pool, config, embed_logger):
        self.bot = bot
        self.db_pool = db_pool
        self.config = config
        self.embed_logger = embed_logger
        
        # Paths for persistent storage
        self.role_backup_file = Path("data/role_backups.json")
        self.purge_state_file = Path("data/purge_state.json")
        
        # Create data directory
        self.role_backup_file.parent.mkdir(exist_ok=True)
        
        # In-memory caches
        self.role_backups: Dict[str, List[int]] = {}  # user_id -> [role_ids]
        self.purge_in_progress = False
        self.purge_queue: List[str] = []
        self.protected_roles: Set[int] = set()  # Roles that prevent de-verification
        
        # Load state
        self.load_state()
        
        # Start background tasks
        self.daily_check.start()
        self.purge_processor.start()
        
    def cog_unload(self):
        """Clean up when cog unloads"""
        self.daily_check.cancel()
        self.purge_processor.cancel()
        self.save_state()
        
    def load_state(self):
        """Load persistent state from files.

        Corrupt/partial JSON must not crash cog construction (which would abort
        the whole bot startup), so each read is wrapped and degrades to empty
        defaults with a warning.
        """
        # Load role backups
        if self.role_backup_file.exists():
            try:
                with open(self.role_backup_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                self.role_backups = data if isinstance(data, dict) else {}
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to load role backups ({e}); starting empty")
                self.role_backups = {}

        # Load purge state
        if self.purge_state_file.exists():
            try:
                with open(self.purge_state_file, 'r', encoding='utf-8') as f:
                    state = json.load(f)
                self.purge_in_progress = bool(state.get("in_progress", False))
                queue = state.get("queue", [])
                self.purge_queue = list(queue) if isinstance(queue, list) else []
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"Failed to load purge state ({e}); starting idle")
                self.purge_in_progress = False
                self.purge_queue = []

        # Set protected roles from config (drops None and the 0 "unset" sentinel)
        self.protected_roles = _clean_role_id_set(
            self.config.admin_role_id,
            getattr(self.config, 'moderator_role_id', None),
            getattr(self.config, 'host_role_id', None),
            getattr(self.config, 'absolvent_role_id', None),
            getattr(self.config, 'vip_role_id', None),
        )
        
    def save_state(self):
        """Save persistent state to files (best-effort; never raises)."""
        try:
            with open(self.role_backup_file, 'w', encoding='utf-8') as f:
                json.dump(self.role_backups, f)
        except OSError as e:
            logger.warning(f"Failed to save role backups: {e}")

        try:
            with open(self.purge_state_file, 'w', encoding='utf-8') as f:
                json.dump({
                    "in_progress": self.purge_in_progress,
                    "queue": self.purge_queue
                }, f)
        except OSError as e:
            logger.warning(f"Failed to save purge state: {e}")
            
    def backup_user_roles(self, member: discord.Member):
        """Backup user's current roles before removal"""
        role_ids = [r.id for r in member.roles if r.id != member.guild.default_role.id]
        self.role_backups[str(member.id)] = role_ids
        self.save_state()
        
    async def restore_user_roles(self, member: discord.Member) -> List[str]:
        """Restore user's backed up roles after re-verification.

        Returns the list of role names that were actually re-applied (empty if
        none). The backup is cleared regardless, so a second call is a no-op.
        """
        user_id = str(member.id)
        if user_id not in self.role_backups:
            return []

        guild = member.guild
        restored: List[str] = []

        for role_id in self.role_backups[user_id]:
            role = guild.get_role(role_id)
            if role and role not in member.roles:
                try:
                    await member.add_roles(role, reason="Restore roles after re-verification")
                    restored.append(role.name)
                except discord.Forbidden:
                    logger.warning(f"No permission to restore role {role_id} for {member.id}")
                except Exception as e:
                    logger.warning(f"Failed to restore role {role_id} for {member.id}: {e}")

        if restored:
            logger.info(f"Restored roles for {member.id}: {', '.join(restored)}")

        # Clean up backup
        del self.role_backups[user_id]
        self.save_state()
        return restored
        
    async def notify_user(self, user_id: str, message: str, embed: Optional[discord.Embed] = None):
        """Notify user via DM, fallback to channel ping"""
        try:
            user = await self.bot.fetch_user(int(user_id))
            await user.send(message, embed=embed)
            logger.info(f"Sent DM to user {user_id}")
            return True
        except:
            # DM failed, try channel ping
            try:
                guild = self.bot.get_guild(int(self.config.guild_id))
                channel = guild.get_channel(int(self.config.verification_channel_id))
                
                if channel:
                    msg = await channel.send(f"<@{user_id}> {message}", embed=embed)
                    # Delete after 5 seconds (they see ping but message disappears)
                    await asyncio.sleep(5)
                    await msg.delete()
                    logger.info(f"Pinged user {user_id} in channel")
                    return True
            except:
                pass
                
        logger.warning(f"Failed to notify user {user_id}")
        return False
        
    def is_protected(self, member: discord.Member) -> bool:
        """Check if member has protected roles"""
        return any(role.id in self.protected_roles for role in member.roles)

    def _admin_role_ids(self) -> Set[int]:
        """Role IDs that grant management access (admin + moderator), 0 dropped."""
        return _clean_role_id_set(
            self.config.admin_role_id,
            getattr(self.config, 'moderator_role_id', None),
        )

    def is_admin(self, member: discord.Member) -> bool:
        """True if member holds an admin/mod role OR has the admin permission.

        Falling back to the Discord ``administrator`` permission means a freshly
        set-up server (moderator role unset / role IDs not yet correct) still
        lets real admins use these commands instead of locking everyone out.
        """
        admin_ids = self._admin_role_ids()
        if any(r.id in admin_ids for r in getattr(member, "roles", [])):
            return True
        perms = getattr(member, "guild_permissions", None)
        return bool(perms and perms.administrator)
        
    async def remove_verification(self, member: discord.Member, backup_roles: bool = True):
        """Remove verification from a member"""
        if backup_roles:
            self.backup_user_roles(member)
            
        # Remove student/teacher roles
        roles_to_remove = []
        if hasattr(self.config, 'student_role_id'):
            role = member.guild.get_role(self.config.student_role_id)
            if role in member.roles:
                roles_to_remove.append(role)
                
        if hasattr(self.config, 'teacher_role_id'):
            role = member.guild.get_role(self.config.teacher_role_id)
            if role in member.roles:
                roles_to_remove.append(role)
                
        # Remove all other roles except @everyone and protected
        for role in member.roles:
            if role != member.guild.default_role and role.id not in self.protected_roles:
                roles_to_remove.append(role)
                
        if roles_to_remove:
            try:
                await member.remove_roles(*roles_to_remove, reason="Yearly re-verification required")
            except discord.Forbidden:
                logger.error(f"Missing permission to remove roles from {member.id}")
            except Exception as e:
                logger.error(f"Failed to remove roles from {member.id}: {e}")

        # Update database (users.id is BIGINT — pass an int, not a str)
        if self.db_pool is None:
            logger.warning(f"remove_verification: db_pool is None, skipped DB update for {member.id}")
            return
        try:
            async with self.db_pool.acquire() as conn:
                await conn.execute(
                    "UPDATE users SET activity = 0 WHERE id = $1",
                    member.id
                )
        except Exception as e:
            logger.error(f"remove_verification: DB update failed for {member.id}: {e}")
            
    @tasks.loop(hours=24)
    async def daily_check(self):
        """Daily check for August purge and pre-purge notifications"""
        now = datetime.now(timezone.utc)
        if self.db_pool is None:
            return
        
        # Check if it's August 1st - start yearly purge
        if now.month == 8 and now.day == 1 and not self.purge_in_progress:
            await self.start_yearly_purge()
            
        # Check if it's July 1st - start 30-day warning
        if now.month == 7 and now.day == 1:
            await self.send_reverification_warnings()
            
    @tasks.loop(minutes=5)
    async def purge_processor(self):
        """Process purge queue gradually (100 users per 5 minutes)"""
        if not self.purge_in_progress or not self.purge_queue:
            return
            
        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return
            
        batch_size = 100
        batch = self.purge_queue[:batch_size]
        self.purge_queue = self.purge_queue[batch_size:]
        
        for user_id in batch:
            try:
                member = guild.get_member(int(user_id))
                if member and not self.is_protected(member):
                    await self.remove_verification(member)
                    await self.notify_user(
                        user_id,
                        "**Yearly Re-verification Required**\n\n"
                        "Your verification has expired. Please re-verify your VSB account to regain access.\n"
                        "Use the verification channel to authenticate again."
                    )
                    await asyncio.sleep(0.5)  # Rate limit
            except Exception as e:
                logger.error(f"Error processing purge for {user_id}: {e}")
                
        # Save progress
        self.save_state()
        
        # Check if done
        if not self.purge_queue:
            self.purge_in_progress = False
            self.save_state()
            logger.info("Yearly purge completed")
            
            if self.embed_logger:
                await self.embed_logger.log_system_event(
                    title="Yearly Purge Completed",
                    description="All non-protected users have been de-verified",
                    level=LogLevel.SUCCESS
                )

    @daily_check.before_loop
    async def _before_daily_check(self):
        """Wait until the bot is ready so guild/member lookups work."""
        await self.bot.wait_until_ready()

    @purge_processor.before_loop
    async def _before_purge_processor(self):
        """Wait until the bot is ready so guild/member lookups work."""
        await self.bot.wait_until_ready()

    async def start_yearly_purge(self):
        """Start the yearly verification purge"""
        logger.info("Starting yearly verification purge")

        if self.db_pool is None:
            logger.warning("start_yearly_purge: db_pool is None, cannot build queue")
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        # Get all verified users from database
        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id FROM users WHERE activity = 1"
                )
        except Exception as e:
            logger.error(f"start_yearly_purge: failed to fetch verified users: {e}")
            return

        # Build purge queue
        self.purge_queue = []
        for row in rows:
            user_id = row['id']
            member = guild.get_member(int(user_id))
            if member and not self.is_protected(member):
                self.purge_queue.append(user_id)

        self.purge_in_progress = True
        self.save_state()

        logger.info(f"Purge queue built with {len(self.purge_queue)} users")

        if self.embed_logger:
            await self.embed_logger.log_system_event(
                title="Yearly Purge Started",
                description=f"Beginning de-verification of {len(self.purge_queue)} users",
                level=LogLevel.WARNING,
                fields=[
                    ("Total Users", str(len(self.purge_queue)), True),
                    ("Batch Size", "100 per 5 minutes", True),
                    ("Estimated Time", f"{estimate_purge_minutes(len(self.purge_queue))} minutes", True)
                ]
            )
            
    async def send_reverification_warnings(self):
        """Send 30-day warning before purge"""
        if self.db_pool is None:
            logger.warning("send_reverification_warnings: db_pool is None, skipped")
            return

        guild = self.bot.get_guild(int(self.config.guild_id))
        if not guild:
            return

        # Get users who haven't verified recently
        cutoff = datetime.now(timezone.utc) - timedelta(days=335)  # ~11 months

        try:
            async with self.db_pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT id FROM users WHERE activity = 1 AND (verified_at IS NULL OR verified_at < $1)",
                    cutoff
                )
        except Exception as e:
            logger.error(f"send_reverification_warnings: query failed: {e}")
            return
            
        notified = 0
        for row in rows:
            user_id = row['id']
            member = guild.get_member(int(user_id))
            
            if member and not self.is_protected(member):
                embed = discord.Embed(
                    title="⚠️ Verification Expiring Soon",
                    description=(
                        "Your VSB verification will expire in **30 days**.\n\n"
                        "Please re-verify before August 1st to maintain your access and roles.\n"
                        "You can verify now using the verification channel."
                    ),
                    color=discord.Color.yellow(),
                    timestamp=datetime.now(timezone.utc)
                )
                
                if await self.notify_user(user_id, "", embed=embed):
                    notified += 1
                    
                await asyncio.sleep(1)  # Rate limit
                
        logger.info(f"Sent {notified} re-verification warnings")
        
    # === SLASH COMMANDS ===
    
    @app_commands.command(name="force_reverify", description="Force user(s) to re-verify")
    @app_commands.describe(
        user="Specific user to force re-verify",
        all_users="Force ALL users to re-verify (dangerous!)"
    )
    async def force_reverify(self, interaction: discord.Interaction, 
                           user: Optional[discord.Member] = None,
                           all_users: bool = False):
        """Force re-verification for user(s)"""
        # Admin/Mod only
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná. / Database is unavailable.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        if all_users:
            # Confirm dangerous action
            await interaction.followup.send(
                "⚠️ This will force ALL users to re-verify. Starting purge...",
                ephemeral=True
            )
            await self.start_yearly_purge()

        elif user:
            await self.remove_verification(user)
            await self.notify_user(
                str(user.id),
                "**Re-verification Required**\n\n"
                "An administrator has requested you to re-verify your VSB account.\n"
                "Please use the verification channel to authenticate."
            )
            await interaction.followup.send(f"Forced re-verification for {user.mention}", ephemeral=True)

        else:
            await interaction.followup.send("Please specify a user or use all_users=True", ephemeral=True)
            
    @app_commands.command(name="user_cas_info", description="View user's CAS attributes")
    @app_commands.describe(user="User to check")
    async def user_cas_info(self, interaction: discord.Interaction, user: discord.Member):
        """View user's CAS authentication data"""
        # Admin/Mod only
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná. / Database is unavailable.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            async with self.db_pool.acquire() as conn:
                record = await conn.fetchrow(
                    "SELECT * FROM users WHERE id = $1",
                    user.id
                )
        except Exception as e:
            logger.error(f"user_cas_info: query failed for {user.id}: {e}")
            await interaction.followup.send(
                "❌ Nepodařilo se načíst data z databáze. / Failed to load data.",
                ephemeral=True,
            )
            return

        if not record:
            await interaction.followup.send(
                "Uživatel není v databázi (neověřený). / User not found in database (not verified).",
                ephemeral=True,
            )
            return

        # asyncpg.Record supports .get() but be defensive across row types.
        row = dict(record)

        # Build info embed
        embed = discord.Embed(
            title=f"CAS Info: {user.name}",
            color=discord.Color.blue(),
            timestamp=datetime.now(timezone.utc)
        )

        embed.add_field(name="Discord ID", value=str(row.get('id')), inline=True)
        embed.add_field(name="VSB Login", value=row.get('login') or "N/A", inline=True)
        embed.add_field(
            name="Activity",
            value="✅ Active" if row.get('activity') == 1 else "❌ Inactive",
            inline=True,
        )
        embed.add_field(name="Type", value="Teacher" if row.get('type') == 2 else "Student", inline=True)
        embed.add_field(name="Real Name", value=row.get('real_name') or "N/A", inline=False)

        verified_at = row.get('verified_at')
        if verified_at and hasattr(verified_at, "strftime"):
            embed.add_field(name="Verified At", value=verified_at.strftime("%Y-%m-%d %H:%M UTC"), inline=True)

        # Parse attributes
        attrs = row.get('attributes')
        if attrs:
            if isinstance(attrs, str):
                try:
                    attrs = json.loads(attrs)
                except (json.JSONDecodeError, TypeError):
                    attrs = None
            if isinstance(attrs, dict):
                cas_fields = ['mail', 'eduPersonAffiliation', 'groups', 'cn']
                for field in cas_fields:
                    if field in attrs:
                        value = attrs[field]
                        if isinstance(value, list):
                            value = ', '.join(str(v) for v in value)
                        if value:
                            embed.add_field(name=field, value=str(value)[:1024], inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)
        
    @app_commands.command(name="restore_roles", description="Restore backed up roles for a user")
    @app_commands.describe(user="User to restore roles for")
    async def restore_roles(self, interaction: discord.Interaction, user: discord.Member):
        """Manually restore backed up roles"""
        # Admin/Mod only
        if not self.is_admin(interaction.user):
            await interaction.response.send_message(
                "❌ Nemáš oprávnění k tomuto příkazu. / Insufficient permissions.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        if str(user.id) not in self.role_backups:
            await interaction.followup.send(f"No role backup found for {user.mention}", ephemeral=True)
            return

        restored = await self.restore_user_roles(user)
        if restored:
            await interaction.followup.send(
                f"Restored {len(restored)} role(s) for {user.mention}: {', '.join(restored)}",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"Backup cleared for {user.mention}, but no roles could be re-applied "
                "(they may already have them or the roles no longer exist).",
                ephemeral=True,
            )
        
    @app_commands.command(name="purge_status", description="Check yearly purge status")
    async def purge_status(self, interaction: discord.Interaction):
        """Check status of yearly purge"""
        embed = discord.Embed(
            title="Yearly Purge Status",
            color=discord.Color.orange() if self.purge_in_progress else discord.Color.green()
        )
        
        embed.add_field(name="Status", value="🔄 In Progress" if self.purge_in_progress else "✅ Idle", inline=True)
        embed.add_field(name="Queue Size", value=str(len(self.purge_queue)), inline=True)
        embed.add_field(name="Role Backups", value=str(len(self.role_backups)), inline=True)
        
        if self.purge_in_progress and self.purge_queue:
            eta = estimate_purge_minutes(len(self.purge_queue))
            embed.add_field(name="Estimated Time", value=f"{eta} minutes", inline=True)
            
        await interaction.response.send_message(embed=embed, ephemeral=True)
        
    @app_commands.command(name="claim_role", description="Claim Host or Absolvent role")
    @app_commands.describe(role_type="Role to claim")
    @app_commands.choices(role_type=[
        app_commands.Choice(name="Host", value="host"),
        app_commands.Choice(name="Absolvent", value="absolvent")
    ])
    async def claim_role(self, interaction: discord.Interaction, role_type: str):
        """Allow verified users to claim Host or Absolvent roles."""
        user_id = str(interaction.user.id)

        if self.db_pool is None:
            await interaction.response.send_message(
                "⚠️ Databáze je nedostupná, zkus to prosím později. / Database is unavailable.",
                ephemeral=True,
            )
            return

        # Check if user is verified (users.id is BIGINT — query with int)
        try:
            async with self.db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    "SELECT activity FROM users WHERE id = $1",
                    interaction.user.id
                )
        except Exception as e:
            logger.error(f"claim_role: verification check failed for {user_id}: {e}")
            await interaction.response.send_message(
                "❌ Nepodařilo se ověřit tvůj stav. Zkus to prosím později.",
                ephemeral=True,
            )
            return

        if not user_is_active(row):
            await interaction.response.send_message(
                "Nejprve se musíš ověřit, než si můžeš nárokovat speciální role.\n"
                "You must be verified first before claiming special roles.",
                ephemeral=True
            )
            return

        # Resolve the requested role
        if role_type == "host":
            role_id = getattr(self.config, 'host_role_id', None)
            role_name = "Host"
        else:
            role_id = getattr(self.config, 'absolvent_role_id', None)
            role_name = "Absolvent"

        if not role_id:
            await interaction.response.send_message(
                f"Role {role_name} není nakonfigurována. / {role_name} role not configured.",
                ephemeral=True,
            )
            return

        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "⚠️ Tento příkaz lze použít jen na serveru.", ephemeral=True
            )
            return

        role = guild.get_role(int(role_id))
        if not role:
            await interaction.response.send_message(
                f"Role {role_name} nebyla nalezena. / {role_name} role not found.",
                ephemeral=True,
            )
            return

        if role in interaction.user.roles:
            await interaction.response.send_message(
                f"Roli {role_name} už máš. / You already have the {role_name} role.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        try:
            await interaction.user.add_roles(role, reason=f"Claimed {role_name} role")
        except discord.Forbidden:
            logger.error(f"claim_role: missing permission to add {role_name} to {user_id}")
            await interaction.followup.send(
                "⛔ Nemám oprávnění přiřadit tuto roli. Kontaktuj moderátory.",
                ephemeral=True,
            )
            return
        except Exception as e:
            logger.error(f"claim_role: failed to add {role_name} to {user_id}: {e}")
            await interaction.followup.send(
                "❌ Roli se nepodařilo přiřadit. Zkus to prosím znovu.",
                ephemeral=True,
            )
            return

        # Restore other roles if user had them backed up. Capture the result
        # BEFORE it clears the backup so the log/message reflect reality.
        had_backup = user_id in self.role_backups
        restored: List[str] = []
        if had_backup:
            restored = await self.restore_user_roles(interaction.user)

        if restored:
            msg = (
                f"✅ Byla ti přiřazena role **{role_name}** a obnoveno {len(restored)} dalších rolí.\n"
                f"Assigned **{role_name}** and restored {len(restored)} other role(s)."
            )
        else:
            msg = (
                f"✅ Byla ti přiřazena role **{role_name}**.\n"
                f"You have been assigned the **{role_name}** role."
            )
        await interaction.followup.send(msg, ephemeral=True)

        if self.embed_logger:
            await self.embed_logger.log_custom(
                service="Role Management",
                title=f"{role_name} Role Claimed",
                description=f"User claimed {role_name} role",
                level=LogLevel.INFO,
                fields={
                    "User": f"<@{user_id}>",
                    "Role": role_name,
                    "Roles Restored": ", ".join(restored) if restored else "None",
                }
            )


async def setup(bot):
    """Extension entrypoint — intentionally a no-op.

    ``AuthManagementCog`` needs ``db_pool``, ``config`` and ``embed_logger``,
    which are not available through the bare ``load_extension(bot)`` hook. It is
    therefore constructed explicitly in ``service_loader.py`` with those
    dependencies. This stub exists only so ``load_extension`` does not raise
    "no setup function"; it deliberately does NOT add the cog (doing so would
    double-register the commands).
    """
    logger.debug(
        "auth_management_cog.setup() called via load_extension; cog is loaded "
        "explicitly in service_loader.py, so this is a no-op."
    )
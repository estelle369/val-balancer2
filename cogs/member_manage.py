import discord
from discord import app_commands
from discord.ext import commands

from config import TIER_SCORES
from database import add_or_update_member, load_members, delete_member


class MemberManageCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def _require_guild(self, interaction: discord.Interaction) -> int | None:
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "❌ 이 명령어는 서버 채널에서만 사용할 수 있습니다.",
                ephemeral=True,
            )
            return None
        return interaction.guild_id

    @app_commands.command(name="등록", description="본인의 이름과 티어를 등록/수정합니다.")
    @app_commands.describe(이름="본인 이름 입력", tier="티어 선택")
    @app_commands.choices(tier=[app_commands.Choice(name=t, value=t) for t in TIER_SCORES.keys()])
    async def register(
        self,
        interaction: discord.Interaction,
        이름: str,
        tier: app_commands.Choice[str],
    ):
        guild_id = await self._require_guild(interaction)
        if guild_id is None:
            return

        await interaction.response.defer(ephemeral=True)
        user_id = str(interaction.user.id)
        selected_tier = tier.value

        try:
            score = add_or_update_member(guild_id, user_id, 이름, selected_tier)

            embed = discord.Embed(title="✅ 등록 완료 (DB 영구 저장)", color=discord.Color.green())
            embed.add_field(name="디스코드 유저", value=f"<@{user_id}>", inline=False)
            embed.add_field(name="이름", value=이름, inline=True)
            embed.add_field(name="티어", value=f"{selected_tier} ({score}점)", inline=True)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            print(f"❌ 등록 중 DB 에러 발생: {e}")
            await interaction.followup.send(
                "❌ 데이터베이스 저장 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
                ephemeral=True,
            )

    @app_commands.command(
        name="대리등록",
        description="다른 유저나 디스코드에 없는 용병의 이름을 등록합니다.",
    )
    @app_commands.describe(
        이름="등록할 유저 이름 (예: 홍길동)",
        tier="티어 선택",
        대상_유저="디스코드 유저 지목 (용병일 경우 비워둠)",
    )
    @app_commands.choices(tier=[app_commands.Choice(name=t, value=t) for t in TIER_SCORES.keys()])
    async def register_proxy(
        self,
        interaction: discord.Interaction,
        이름: str,
        tier: app_commands.Choice[str],
        대상_유저: discord.User = None,
    ):
        guild_id = await self._require_guild(interaction)
        if guild_id is None:
            return

        await interaction.response.defer(ephemeral=True)
        target_id = str(대상_유저.id) if 대상_유저 else f"guest_{이름}"
        display_user = f"<@{target_id}>" if 대상_유저 else "**용병 (디스코드 미가입)**"
        selected_tier = tier.value

        try:
            score = add_or_update_member(guild_id, target_id, 이름, selected_tier)

            embed = discord.Embed(title="✅ 대리 등록 완료 (DB 영구 저장)", color=discord.Color.green())
            embed.add_field(name="대상 유저", value=display_user, inline=False)
            embed.add_field(name="이름", value=이름, inline=True)
            embed.add_field(name="티어", value=f"{selected_tier} ({score}점)", inline=True)
            await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            print(f"❌ 대리 등록 중 DB 에러 발생: {e}")
            await interaction.followup.send(
                "❌ 데이터베이스 저장 중 오류가 발생했습니다.",
                ephemeral=True,
            )

    @app_commands.command(name="목록", description="등록된 모든 유저 목록을 조회합니다.")
    async def member_list(self, interaction: discord.Interaction):
        guild_id = await self._require_guild(interaction)
        if guild_id is None:
            return

        await interaction.response.defer()
        members = load_members(guild_id)
        if not members:
            await interaction.followup.send("❌ 아직 등록된 유저가 없습니다.", ephemeral=True)
            return

        embed = discord.Embed(title="📋 내전 등록 유저 목록 (DB 연동)", color=discord.Color.blue())
        lines = []
        for user_id, info in members.items():
            user_display = "**용병**" if str(user_id).startswith("guest_") else f"<@{user_id}>"
            lines.append(f"{user_display} | **{info['riot_id']}** | {info['tier']} ({info['score']}점)")

        embed.description = "\n".join(lines)[:4096]
        await interaction.followup.send(embed=embed)

    @app_commands.command(name="삭제", description="본인의 등록 정보를 삭제합니다.")
    async def unregister(self, interaction: discord.Interaction):
        guild_id = await self._require_guild(interaction)
        if guild_id is None:
            return

        await interaction.response.defer(ephemeral=True)
        user_id = str(interaction.user.id)
        if delete_member(guild_id, user_id):
            await interaction.followup.send(
                "✅ 등록 정보가 데이터베이스에서 성공적으로 삭제되었습니다.",
                ephemeral=True,
            )
        else:
            await interaction.followup.send("❌ 등록된 정보가 없습니다.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(MemberManageCog(bot))
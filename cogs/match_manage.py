import asyncio
import itertools
import random
import time

import discord
from discord import app_commands
from discord.ext import commands

from database import load_members, load_all_guild_settings
from utils.balancer import calculate_best_teams


def lineup_key(team_a, team_b):
    """A/B 진영만 맞바꾼 편성은 같은 편성으로 취급합니다."""
    return frozenset({
        frozenset(str(p["id"]) for p in team_a),
        frozenset(str(p["id"]) for p in team_b),
    })


def make_lineup(team_a, team_b):
    score_a = sum(p["score"] for p in team_a)
    score_b = sum(p["score"] for p in team_b)
    return {
        "team_a": list(team_a),
        "team_b": list(team_b),
        "score_a": score_a,
        "score_b": score_b,
        "diff": abs(score_a - score_b),
    }


def next_lineup(players, used):
    """아직 안 나온 편성 중 점수 차가 가장 작은 것을 고릅니다. 모두 나왔으면 None."""
    first, rest = players[0], players[1:]
    candidates = []
    # 첫 번째 유저를 한쪽에 고정하면 중복 없는 126가지가 됩니다.
    for combo in itertools.combinations(range(len(rest)), 4):
        team_a = [first] + [rest[i] for i in combo]
        team_b = [p for i, p in enumerate(rest) if i not in combo]
        if lineup_key(team_a, team_b) not in used:
            candidates.append(make_lineup(team_a, team_b))

    if not candidates:
        return None

    best_diff = min(c["diff"] for c in candidates)
    chosen = random.choice([c for c in candidates if c["diff"] == best_diff])
    if random.random() < 0.5:  # 공수 진영은 무작위
        chosen = make_lineup(chosen["team_b"], chosen["team_a"])
    return chosen


def build_result_embed(lineup, number):
    embed = discord.Embed(
        title="⚔️ 발로란트 내전 5:5 최적 팀 밸런스 결과",
        description=(
            f"**두 팀 점수 차이:** {lineup['diff']}점\n"
            "💡 *B팀만 아래 음성 채널로 이동하려면 `/팀이동`을 입력하세요.*"
        ),
        color=discord.Color.gold(),
    )

    def format_team(team):
        text_list = []
        for p in team:
            is_guest = str(p["id"]).startswith("guest_")
            display = f"**{p['riot_id']}**" if is_guest else f"<@{p['id']}> (**{p['riot_id']}**)"
            text_list.append(f"• {display} ({p['tier']})")
        return "\n".join(text_list)

    for key, label in (("a", "🔵 A 팀 [선수비 (Defender)]"), ("b", "🔴 B 팀 [선공격 (Attacker)]")):
        score = lineup[f"score_{key}"]
        embed.add_field(
            name=f"{label} (총점: {score}점 / 평균: {score // 5}점)",
            value=format_team(lineup[f"team_{key}"]),
            inline=False,
        )

    embed.set_footer(text=f"편성 #{number}")
    return embed


class BalanceView(discord.ui.View):
    """결과 메시지에 붙는 버튼. custom_id가 고정이라 재시작 후에도 클릭을 받습니다."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(
        label="다시 뽑기",
        emoji="🎲",
        style=discord.ButtonStyle.primary,
        custom_id="valbalancer:reroll",
    )
    async def reroll(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_button(interaction, "reroll")

    @discord.ui.button(
        label="이전 편성",
        emoji="↩️",
        style=discord.ButtonStyle.secondary,
        custom_id="valbalancer:previous",
    )
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.handle_button(interaction, "previous")


class MatchManageCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.target_channels = {}      # { guild_id: channel_id }
        self.result_channels = {}      # { guild_id: result_channel_id }
        self.reload_guild_settings()
        self.active_matches = {}       # 진행 중인 내전 모집 데이터
        self.last_balanced_match = {}  # { guild_id: {"team_a", "team_b"} }
        self.balance_sessions = {}     # { guild_id: 결과 메시지와 편성 기록 }
        self.balance_locks = {}        # { guild_id: asyncio.Lock }

    def reload_guild_settings(self):
        """DB에서 서버별 채널 설정을 다시 읽어옵니다."""
        target_ch, result_ch, _, _ = load_all_guild_settings()
        self.target_channels = {int(k): int(v) for k, v in target_ch.items() if v}
        self.result_channels = {int(k): int(v) for k, v in result_ch.items() if v}
        print(f"⚙️ 채널 설정 로드 완료: target={self.target_channels}, result={self.result_channels}")

    async def cog_load(self):
        self.bot.add_view(BalanceView(self))

    def get_balance_lock(self, guild_id):
        return self.balance_locks.setdefault(guild_id, asyncio.Lock())

    def get_target_output_channel(self, guild_id, fallback_channel):
        if guild_id in self.result_channels:
            channel_obj = self.bot.get_channel(self.result_channels[guild_id])
            if channel_obj:
                return channel_obj
        return fallback_channel

    # --- [모집 현황 메시지] ---
    async def render_status(self, match_data):
        """호출 시점의 최신 명단으로 현황 메시지를 수정합니다."""
        status_lock = match_data.setdefault("status_lock", asyncio.Lock())
        async with status_lock:
            participants = match_data["participants"]
            output_channel = self.get_target_output_channel(match_data["guild_id"], match_data["channel"])
            is_full = len(participants) >= 10

            mentions = []
            for i, p in enumerate(participants):
                user_display = p["name"] if p.get("is_guest") else f"<@{p['id']}> (**{p['name']}**)"
                mentions.append(f"{i+1}. {user_display} ({p['tier']}, {p['score']}점)")

            user_list = "\n".join(mentions) if mentions else "현재 참가자가 없습니다."

            embed = discord.Embed(
                title=f"🎮 내전 참가 모집 {'[모집 완료!]' if is_full else f'({len(participants)}/10)'}",
                description=f"**[현재 참가자 명단]**\n{user_list}",
                color=discord.Color.gold() if is_full else discord.Color.blue(),
            )
            if is_full:
                embed.set_footer(text="10명이 모두 모였습니다! 최적 팀 밸런싱을 시작합니다.")

            status_msg = match_data.get("status_msg")
            if status_msg:
                try:
                    await status_msg.edit(embed=embed)
                    return
                except discord.NotFound:
                    pass
            match_data["status_msg"] = await output_channel.send(embed=embed)

    async def update_match_status(self, match_data):
        # 대기 중인 디바운스만 취소합니다(전송 중인 작업은 취소하지 않음).
        pending = match_data.get("debounce_task")
        if pending and not pending.done():
            pending.cancel()
        match_data["debounce_task"] = None

        try:
            if len(match_data["participants"]) >= 10:
                await self.render_status(match_data)
                output_channel = self.get_target_output_channel(match_data["guild_id"], match_data["channel"])
                await self.run_balance_and_send(output_channel, match_data["participants"], match_data)
            else:
                async def delayed_update():
                    await asyncio.sleep(0.8)
                    match_data["debounce_task"] = None
                    try:
                        await self.render_status(match_data)
                    except Exception as e:
                        print(f"상태 업데이트 중 에러: {e}")

                match_data["debounce_task"] = asyncio.create_task(delayed_update())
        except Exception as e:
            print(f"상태 업데이트 중 에러: {e}")

    # --- [팀 밸런스 결과] ---
    async def run_balance_and_send(self, channel, participants, match_data=None):
        selected_players = [
            {"id": p["id"], "riot_id": p["name"], "tier": p["tier"], "score": p["score"]}
            for p in participants
        ]
        guild_id = channel.guild.id
        roster = frozenset((str(p["id"]), p["score"]) for p in selected_players)

        async with self.get_balance_lock(guild_id):
            session = self.balance_sessions.get(guild_id)
            same_match = session is not None and match_data is not None and session["match"] is match_data

            # 같은 모집에서 명단이 그대로면 새로 뽑지 않습니다.
            if same_match and session["roster"] == roster:
                return

            team_a, team_b, _, _, _ = calculate_best_teams(selected_players)
            lineup = make_lineup(team_a, team_b)
            new_session = {
                "match": match_data,
                "roster": roster,
                "players": selected_players,
                "history": [(1, lineup)],  # 마지막 항목이 현재 화면
                "count": 1,
                "used": {lineup_key(team_a, team_b)},
                "message": None,
                "last_click": 0.0,
            }

            embed = build_result_embed(lineup, 1)
            view = BalanceView(self)
            # 같은 모집에서 멤버가 바뀐 경우에는 기존 결과 메시지를 수정합니다.
            prev_msg = session.get("message") if same_match and session else None
            if prev_msg:
                try:
                    await prev_msg.edit(embed=embed, view=view)
                    new_session["message"] = prev_msg
                except discord.NotFound:
                    pass
            if new_session["message"] is None:
                new_session["message"] = await channel.send(embed=embed, view=view)

            self.balance_sessions[guild_id] = new_session
            self.last_balanced_match[guild_id] = {"team_a": lineup["team_a"], "team_b": lineup["team_b"]}

    async def handle_button(self, interaction: discord.Interaction, action: str):
        await interaction.response.defer()  # 3초 응답 제한 방지
        guild_id = interaction.guild_id

        async def notice(text):
            await interaction.followup.send(text, ephemeral=True)

        async with self.get_balance_lock(guild_id):
            session = self.balance_sessions.get(guild_id)
            session_msg = session.get("message") if session else None
            if not session or not session_msg or session_msg.id != interaction.message.id:
                await notice("❌ 지난 결과이거나 봇이 재시작되어 편성 기록이 없습니다.")
                return

            if time.monotonic() - session["last_click"] < 1.0:
                await notice("⏳ 잠시 후 다시 눌러주세요.")
                return

            history = list(session["history"])
            count = session["count"]
            used = set(session["used"])

            if action == "previous":
                if len(history) == 1:
                    await notice("↩️ 더 이전 편성이 없습니다.")
                    return
                history.pop()
            else:
                lineup = next_lineup(session["players"], used)
                if lineup is None:  # 126가지를 모두 본 경우
                    current = history[-1][1]
                    used = {lineup_key(current["team_a"], current["team_b"])}
                    lineup = next_lineup(session["players"], used)
                used.add(lineup_key(lineup["team_a"], lineup["team_b"]))
                count += 1
                history.append((count, lineup))

            number, lineup = history[-1]
            # 메시지 수정에 성공한 뒤에만 기록을 반영합니다.
            await interaction.message.edit(embed=build_result_embed(lineup, number))
            session.update(history=history, count=count, used=used, last_click=time.monotonic())
            self.last_balanced_match[guild_id] = {"team_a": lineup["team_a"], "team_b": lineup["team_b"]}

    # --- [이벤트: 이모지 및 메시지 감지] ---
    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return

        guild_id = message.guild.id
        expected_channel_id = self.target_channels.get(guild_id)
        if expected_channel_id is None:
            return
        if message.channel.id != expected_channel_id:
            return

        try:
            # 반응을 달기 전에 먼저 등록해야 그 사이의 참가가 누락되지 않습니다.
            self.active_matches[message.id] = {
                "channel": message.channel,
                "guild_id": guild_id,
                "message": message,
                "participants": [],
                "status_msg": None,
                "lock": asyncio.Lock(),
                "debounce_task": None,
            }
            await message.add_reaction("✅")
            await message.add_reaction("❌")
        except discord.Forbidden:
            print(f"❌ 이모지 권한 부족(Add Reactions 확인 필요): guild={guild_id}, channel={message.channel.id}")
        except Exception as e:
            self.active_matches.pop(message.id, None)
            print(f"❌ 이모지 반응 추가 에러: {e}")

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent):
        await self.handle_reaction_change(payload, is_add=True)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent):
        await self.handle_reaction_change(payload, is_add=False)

    async def handle_reaction_change(self, payload: discord.RawReactionActionEvent, is_add: bool):
        if self.bot.user and payload.user_id == self.bot.user.id:
            return
        if payload.message_id not in self.active_matches:
            return

        emoji = str(payload.emoji)
        if emoji not in ["✅", "❌"]:
            return

        match_data = self.active_matches[payload.message_id]
        if payload.guild_id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if not guild:
            return
        member = guild.get_member(payload.user_id)
        if not member:
            return

        user_id = str(member.id)

        async with match_data["lock"]:
            participants = match_data["participants"]
            joined = any(p["id"] == user_id for p in participants)

            if emoji == "✅" and is_add:
                if joined or len(participants) >= 10:
                    return
                # DB 조회는 별도 스레드에서 실행해 봇이 멈추지 않게 합니다.
                members = await asyncio.to_thread(load_members, payload.guild_id)
                if user_id not in members:
                    output_channel = self.get_target_output_channel(payload.guild_id, match_data["channel"])
                    try:
                        await output_channel.send(
                            f"⚠️ <@{user_id}> 님은 아직 등록되지 않았습니다! `/등록` 명령어로 본인 이름과 티어를 먼저 등록해 주세요.",
                            delete_after=5,
                        )
                    except Exception:
                        pass
                    return
                info = members[user_id]
                participants.append({
                    "id": user_id,
                    "name": info["riot_id"],
                    "tier": info["tier"],
                    "score": info["score"],
                    "is_guest": False,
                })
            elif (emoji == "❌" and is_add) or (emoji == "✅" and not is_add):
                if not joined:
                    return
                match_data["participants"] = [p for p in participants if p["id"] != user_id]
            else:
                return

            await self.update_match_status(match_data)

    # --- [슬래시 커맨드: /교체] ---
    @app_commands.command(
        name="교체",
        description="현재 진행 중인 내전의 유저/용병을 신규 유저로 교체하고 밸런스를 재계산합니다.",
    )
    @app_commands.describe(
        기존유저="명단에서 제외할 유저 (@유저 선택 또는 용병 이름/ID)",
        신규유저="대신 들어올 유저 (@유저 선택)",
        용병이름="디스코드에 없는 용병일 경우 이름 직접 입력 (신규유저 선택 시 생략)",
    )
    async def replace_participant(
        self,
        interaction: discord.Interaction,
        기존유저: str,
        신규유저: discord.User = None,
        용병이름: str = None,
    ):
        guild_id = interaction.guild_id
        if guild_id is None:
            await interaction.response.send_message(
                "❌ 서버 내에서만 사용할 수 있는 명령어입니다.",
                ephemeral=True,
            )
            return

        # 1. 신규 유저 정보 검증
        if not 신규유저 and not 용병이름:
            await interaction.response.send_message(
                "❌ `신규유저`(@유저 지목) 또는 `용병이름`(텍스트 입력) 중 하나는 반드시 입력해야 합니다.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True)

        async def fail(text):
            await interaction.followup.send(text, ephemeral=True)

        members = await asyncio.to_thread(load_members, guild_id)
        new_id = str(신규유저.id) if 신규유저 else f"guest_{용병이름}"
        if new_id not in members:
            if 신규유저:
                await fail(f"❌ <@{new_id}> 님은 DB에 등록되어 있지 않습니다. 먼저 `/등록`을 진행해 주세요.")
            else:
                await fail(f"❌ 용병 '{용병이름}' 정보가 DB에 없습니다. 먼저 `/대리등록`으로 등록해 주세요.")
            return

        info = members[new_id]
        new_player_data = {
            "id": new_id,
            "name": info["riot_id"],
            "tier": info["tier"],
            "score": info["score"],
            "is_guest": 신규유저 is None,
        }

        # 2. 해당 서버의 활성화된 내전 세션 찾기 (가장 최근 세션 탐색)
        target_match = None
        for match in reversed(list(self.active_matches.values())):
            if match.get("guild_id") == guild_id:
                target_match = match
                break

        if not target_match:
            await fail("❌ 현재 진행 중인 내전 모집 세션이 없습니다.")
            return

        # 3. 기존 유저 대상 탐색 및 교체
        target_id_clean = 기존유저.replace("<@", "").replace(">", "").replace("!", "").strip()

        async with target_match["lock"]:
            participants = target_match["participants"]
            found_idx = -1
            for idx, p in enumerate(participants):
                if str(p["id"]) == target_id_clean or p["name"] == 기존유저:
                    found_idx = idx
                    break

            if found_idx == -1:
                await fail(f"❌ 현재 참가 명단에서 '{기존유저}' 유저를 찾을 수 없습니다.")
                return

            if any(p["id"] == new_id for p in participants):
                await fail("❌ 신규 유저가 이미 참가 명단에 있습니다.")
                return

            old_player = participants[found_idx]
            participants[found_idx] = new_player_data

            # 4. 명단 갱신 (10명이면 밸런스도 여기서 한 번만 다시 계산)
            await self.update_match_status(target_match)

        old_disp = old_player["name"] if old_player.get("is_guest") else f"<@{old_player['id']}>"
        new_disp = new_player_data["name"] if new_player_data.get("is_guest") else f"<@{new_player_data['id']}>"

        embed = discord.Embed(
            title="🔄 내전 멤버 교체 완료",
            description=f"**퇴장:** {old_disp}\n**입장:** {new_disp}",
            color=discord.Color.green(),
        )
        output_channel = self.get_target_output_channel(guild_id, target_match["channel"])
        await output_channel.send(embed=embed)
        await interaction.followup.send("✅ 교체했습니다.", ephemeral=True)


async def setup(bot):
    await bot.add_cog(MatchManageCog(bot))
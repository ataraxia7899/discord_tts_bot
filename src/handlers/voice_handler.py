"""퇴장, 채널 이동, 연결 손실 시 이전 채널의 음성이 새 채널로 넘어가지 않게 합니다."""
import asyncio
import logging

from src.config import Config, SettingsSaveError
from src.tts.audio_cache import audio_cache
from src.utils.access import connection_issue
from src.handlers.message_handler import (
    _clear_playback_locked, get_playback_state, invalidate_engine_cache, playback_states,
)


def register_voice_handler(bot):
    @bot.event
    async def on_voice_state_update(member, before, after):
        guild = member.guild
        state = playback_states.get(guild.id)
        if state and state.text_channel and after.channel and state.channel_id == after.channel.id:
            if (connection_issue(state.text_channel, after.channel)
                    or (member.id == bot.user.id and after.mute)):
                async with state.lock:
                    await _clear_playback_locked(state, guild.voice_client)
                return
        if before.channel == after.channel or not before.channel:
            return
        client = guild.voice_client
        moved_bot = member.id == bot.user.id
        if not moved_bot and not member.bot and state and state.joining == before.channel:
            async with state.lock:
                if state.joining == before.channel:
                    state.revise(lambda item: item.author_id == member.id)
                    if not any(not user.bot for user in before.channel.members):
                        await _clear_playback_locked(state, guild.voice_client)
                    return
            client = guild.voice_client
        if not moved_bot and (member.bot or not client or before.channel != client.channel):
            return
        state = get_playback_state(guild.id)
        async with state.lock:
            client = guild.voice_client
            if moved_bot:
                if state.channel_id is not None and state.channel_id != before.channel.id:
                    return
                await _clear_playback_locked(state, client)
                state.channel_id = after.channel.id if after.channel else None
                invalidate_engine_cache(guild.id)
                if not after.channel:
                    return
            elif client and before.channel == client.channel:
                state.revise(lambda item: item.author_id == member.id)
            else:
                return
            channel = after.channel if moved_bot else before.channel
            if client and not any(not user.bot for user in channel.members):
                await _clear_playback_locked(state, client)
                await client.disconnect()

    @bot.event
    async def on_guild_remove(guild):
        state = playback_states.get(guild.id)
        client = guild.voice_client
        if state:
            async with state.lock:
                await _clear_playback_locked(state, client)
                if state.idle_timer:
                    state.idle_timer.cancel()
                playback_states.pop(guild.id, None)
        invalidate_engine_cache(guild.id)
        audio_cache.purge(guild.id)
        if client and guild.voice_client is client:
            await client.disconnect(force=True)

    @bot.event
    async def on_thread_delete(thread):
        await on_guild_channel_delete(thread)

    @bot.event
    async def on_guild_channel_delete(channel):
        guild = channel.guild
        config = Config()
        settings = config.get_guild_settings(guild.id)
        if settings and settings['channel_id'] == channel.id:
            state = get_playback_state(guild.id)
            async with state.lock:
                await _clear_playback_locked(state, guild.voice_client)
                state.text_channel = None
                audio_cache.purge(guild.id)
                invalidate_engine_cache(guild.id)
                try:
                    await asyncio.to_thread(config.disable_if_channel, guild.id, channel.id)
                except SettingsSaveError:
                    logging.getLogger(__name__).warning("삭제된 TTS 채널 설정 저장 실패")
            return
        state = playback_states.get(guild.id)
        client = guild.voice_client
        if not (state and state.channel_id == channel.id) and not (client and client.channel == channel):
            return
        state = get_playback_state(guild.id)
        async with state.lock:
            if state.channel_id not in (None, channel.id):
                return
            await _clear_playback_locked(state, client)
            if client and guild.voice_client is client and client.channel == channel:
                await client.disconnect(force=True)
            invalidate_engine_cache(guild.id)

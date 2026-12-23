"""길드별 단일 재생 작업과 크기가 제한된 TTS 대기열."""
import asyncio
from dataclasses import dataclass, field
import logging
from typing import Optional

import discord
import imageio_ffmpeg

from src.config import Config
from src.tts import EdgeTTSEngine
from src.tts.streaming import Speech, StreamingOpusAudio
from src.utils.text_preprocessor import preprocess_text

logger = logging.getLogger(__name__)
MAX_MESSAGE_LENGTH = 200
MAX_QUEUE_SIZE = 20
FFMPEG_EXECUTABLE = imageio_ffmpeg.get_ffmpeg_exe()
PLAYBACK_TIMEOUT = 60.0


@dataclass
class PlaybackState:
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(MAX_QUEUE_SIZE))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    worker: Optional[asyncio.Task] = None
    generation: Optional[Speech] = None
    playing: Optional[Speech] = None


playback_states: dict[int, PlaybackState] = {}
tts_engines: dict[int, EdgeTTSEngine] = {}


def get_playback_state(guild_id: int) -> PlaybackState:
    if guild_id not in playback_states:
        playback_states[guild_id] = PlaybackState()
    return playback_states[guild_id]


def invalidate_engine_cache(guild_id: int) -> None:
    tts_engines.pop(guild_id, None)


def get_tts_engine(guild_id: int, config: Config) -> EdgeTTSEngine:
    if guild_id not in tts_engines:
        tts_engines[guild_id] = EdgeTTSEngine(
            voice=config.get_voice(guild_id), rate=config.get_speed(guild_id),
            pitch=config.get_pitch(guild_id),
        )
    return tts_engines[guild_id]


async def play_audio(voice_client: discord.VoiceClient, speech: Speech) -> None:
    """첫 MP3 조각부터 재생하고 취소 시 FFmpeg를 정리합니다."""
    loop = asyncio.get_running_loop()
    finished = loop.create_future()
    source = None

    def resolve(error):
        # 완료 여부 확인과 결과 설정을 모두 이벤트 루프에서 수행합니다.
        if not finished.done():
            if error:
                finished.set_exception(error)
            else:
                finished.set_result(None)

    def after_callback(error):
        loop.call_soon_threadsafe(resolve, error)

    try:
        if not voice_client.is_connected():
            return
        source = StreamingOpusAudio(speech, executable=FFMPEG_EXECUTABLE)
        voice_client.play(source, after=after_callback)
        await asyncio.wait_for(finished, timeout=PLAYBACK_TIMEOUT)
    except Exception:
        logger.exception("TTS 스트리밍 재생 오류")
    finally:
        if source is not None:
            if voice_client.source is source:
                voice_client.stop()
            await asyncio.to_thread(source.cleanup)


def start_next_generation(guild_id: int, state: PlaybackState, config: Config) -> None:
    if state.generation is not None:
        return
    try:
        text = state.queue.get_nowait()
    except asyncio.QueueEmpty:
        return
    state.queue.task_done()
    state.generation = Speech(guild_id, get_tts_engine(guild_id, config), text)


async def play_tts_loop(guild_id: int, voice_client: discord.VoiceClient,
                        config: Config, state: PlaybackState) -> None:
    try:
        while voice_client.is_connected():
            start_next_generation(guild_id, state, config)
            current = state.generation
            if current is None:
                break
            await current.ready.wait()
            if not voice_client.is_connected():
                break
            state.generation = None
            if not current.size:
                continue
            state.playing = current
            try:
                # 수신이 끝나면 같은 문장도 방금 저장한 캐시를 사용할 수 있습니다.
                def prefetch(_, speech=current):
                    if state.playing is speech and voice_client.is_connected():
                        start_next_generation(guild_id, state, config)

                current.task.add_done_callback(prefetch)
                await play_audio(voice_client, current)
            finally:
                state.playing = None
                await current.close()
    except Exception:
        logger.exception("TTS 재생 작업 오류: guild_id=%s", guild_id)
    finally:
        if state.generation is not None:
            await state.generation.close()
            state.generation = None
        state.worker = None


async def _clear_playback_locked(state: PlaybackState, voice_client) -> int:
    cleared = state.queue.qsize() + int(state.generation is not None)
    while not state.queue.empty():
        state.queue.get_nowait()
        state.queue.task_done()
    if state.worker is not None:
        state.worker.cancel()
        await asyncio.gather(state.worker, return_exceptions=True)
        state.worker = None
    if voice_client and (voice_client.is_playing() or voice_client.is_paused()):
        voice_client.stop()
    return cleared


async def clear_playback(guild_id: int, voice_client=None) -> int:
    state = get_playback_state(guild_id)
    # 정리 완료 전 새 메시지가 이전 작업에 합류하지 못하게 합니다.
    async with state.lock:
        return await _clear_playback_locked(state, voice_client)


async def disconnect_playback(guild_id: int, voice_client) -> None:
    state = get_playback_state(guild_id)
    async with state.lock:
        await _clear_playback_locked(state, voice_client)
        await voice_client.disconnect()


def enqueue_tts(guild_id: int, text: str, voice_client, config: Config,
                state: PlaybackState) -> bool:
    """호출자는 state.lock을 보유해야 합니다. 작업 등록 전에는 yield하지 않습니다."""
    try:
        state.queue.put_nowait(text)
    except asyncio.QueueFull:
        return False
    if state.worker is None or state.worker.done():
        state.worker = asyncio.create_task(play_tts_loop(guild_id, voice_client, config, state))
    elif state.playing is not None and state.playing.task.done():
        start_next_generation(guild_id, state, config)
    return True


def register_message_handler(bot) -> None:
    config = Config()

    @bot.event
    async def on_message(message: discord.Message) -> None:
        if message.author.bot or not message.guild:
            return
        guild_id = message.guild.id
        settings = config.get_guild_settings(guild_id)
        if not settings or message.channel.id != settings['channel_id']:
            return
        if not message.author.voice:
            embed = discord.Embed(
                title="🎤 음성 채널 필요",
                description="TTS를 사용하려면 음성 채널에 먼저 접속해주세요.",
                color=discord.Color.orange(),
            )
            await message.channel.send(embed=embed, delete_after=5)
            return
        text = message.content[:MAX_MESSAGE_LENGTH]
        if config.get_read_username(guild_id):
            text = f"{message.author.display_name} 님, {text}"
        text = preprocess_text(text)
        if not text:
            return
        user_voice_channel = message.author.voice.channel
        state = get_playback_state(guild_id)
        async with state.lock:
            # /setup 비활성화나 채널 변경이 대기 중 일어난 경우 다시 확인합니다.
            settings = config.get_guild_settings(guild_id)
            if not settings or message.channel.id != settings['channel_id']:
                return
            voice_client = message.guild.voice_client
            if voice_client and not voice_client.is_connected():
                await _clear_playback_locked(state, voice_client)
                await voice_client.disconnect(force=True)
                voice_client = None
            if not voice_client:
                try:
                    voice_client = await user_voice_channel.connect(reconnect=True)
                except Exception:
                    logger.exception("음성 채널 접속 오류")
                    return
            elif voice_client.channel != user_voice_channel:
                embed = discord.Embed(
                    title="🚫 다른 채널 사용 중",
                    description=f"봇이 이미 **{voice_client.channel.name}** 채널에 있습니다.",
                    color=discord.Color.red(),
                )
                await message.channel.send(embed=embed, delete_after=5)
                return
            accepted = enqueue_tts(guild_id, text, voice_client, config, state)
        if not accepted:
            await message.channel.send(
                f"TTS 대기열이 가득 찼습니다. (최대 {MAX_QUEUE_SIZE}개) 잠시 후 다시 보내주세요.",
                delete_after=5,
            )

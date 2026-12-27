"""길드별 FIFO 대기열과 재생 작업. 동시에 한 문장만 미리 준비합니다."""
import asyncio
from collections import deque
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
import logging
import time

import discord
import imageio_ffmpeg

from src.config import Config
from src.tts import EdgeTTSEngine
from src.tts.audio_cache import audio_cache
from src.tts.metrics import PlaybackTrace, metrics
from src.tts.streaming import CachedOpusAudio, PacketClock, Speech, StreamingOpusAudio
from src.utils.message_text import message_text
from src.utils.text_preprocessor import display_name
from src.utils.access import connection_issue

logger = logging.getLogger(__name__)
MAX_QUEUE_SIZE = 20
FFMPEG_EXECUTABLE = imageio_ffmpeg.get_ffmpeg_exe()
PLAYBACK_IDLE_TIMEOUT = 15.0
PLAYBACK_CHECK_INTERVAL = 1.0
RECONNECT_GRACE = 3.0
FFMPEG_SLOT = asyncio.Semaphore(1)
NAME_INTERVAL = 10.0
IDLE_TIMEOUT = 300


@dataclass
class Utterance:
    text: str
    message_id: int | None = None
    author_id: int | None = None
    name: str = ''
    created: float = field(default_factory=time.perf_counter)
    named_text: str | None = None
    mode: str = "일반"


def message_variants(message):
    """이름 설정에 따라 달라지는 답장과 멘션만 따로 준비합니다."""
    plain = message_text(message, False)
    if plain and (message.reference or '<@' in message.content):
        return plain, message_text(message, True)
    return plain, plain


@dataclass
class PlaybackState:
    queue: deque[Utterance] = field(default_factory=deque)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    worker: asyncio.Task | None = None
    pending: Utterance | None = None
    generation: Speech | None = None
    playing: Speech | None = None
    playing_client: discord.VoiceClient | None = None
    joining: discord.VoiceChannel | None = None
    channel_id: int | None = None
    text_channel: discord.abc.Messageable | None = None
    last_warning: float = -60
    last_end: float | None = None
    last_packet_end: float | None = None
    last_speaker: int | None = None
    last_time: float = 0
    idle_timer: asyncio.TimerHandle | None = None
    slot_waiter: asyncio.Task | None = None

    def drop_generation(self) -> None:
        if self.generation:
            self.generation.task.cancel()
            self.generation.ready.set()
            self.generation = None
        if self.slot_waiter:
            self.slot_waiter.cancel()

    def revise(self, matches, text: str | None = None, named_text: str | None = None) -> None:
        """대기 중인 항목만 수정합니다. 기존 순서를 유지하고 이전 합성 결과를 폐기합니다."""
        if (self.pending and matches(self.pending)
                and (self.pending.text, self.pending.named_text) != (text, named_text)):
            if text:
                self.pending.text, self.pending.named_text = text, named_text
            else:
                self.pending = None
            self.drop_generation()
        if text:
            for item in self.queue:
                if matches(item):
                    item.text, item.named_text = text, named_text
        else:
            self.queue = deque(item for item in self.queue if not matches(item))


playback_states: dict[int, PlaybackState] = {}
tts_engines: dict[int, EdgeTTSEngine] = {}


def _expire(guild_id: int, state: PlaybackState) -> None:
    if playback_states.get(guild_id) is not state:
        return
    if state.worker or state.lock.locked():
        state.idle_timer = asyncio.get_running_loop().call_later(IDLE_TIMEOUT, _expire, guild_id, state)
        return
    playback_states.pop(guild_id)
    invalidate_engine_cache(guild_id)


def get_playback_state(guild_id: int) -> PlaybackState:
    if guild_id not in playback_states:
        playback_states[guild_id] = PlaybackState()
    state = playback_states[guild_id]
    if state.idle_timer:
        state.idle_timer.cancel()
    state.idle_timer = asyncio.get_running_loop().call_later(IDLE_TIMEOUT, _expire, guild_id, state)
    return state


def invalidate_engine_cache(guild_id: int) -> None:
    tts_engines.pop(guild_id, None)
    state = playback_states.get(guild_id)
    if state:
        state.drop_generation()


def get_tts_engine(guild_id: int, config: Config) -> EdgeTTSEngine:
    if guild_id not in tts_engines:
        tts_engines[guild_id] = EdgeTTSEngine(
            voice=config.get_voice(guild_id), rate=config.get_speed(guild_id),
            pitch=config.get_pitch(guild_id),
        )
    return tts_engines[guild_id]


async def _wait_for_playback(finished: asyncio.Future, source, client=None) -> None:
    """긴 발화는 유지하고 연결 중단, 종료 콜백 누락, 패킷 정지를 구분합니다."""
    started = time.perf_counter()
    disconnected = None
    remaining = PLAYBACK_IDLE_TIMEOUT
    while not finished.done():
        done, _ = await asyncio.wait({finished}, timeout=min(remaining, PLAYBACK_CHECK_INTERVAL))
        if done:
            break
        now = time.perf_counter()
        remaining = PLAYBACK_IDLE_TIMEOUT - (now - (source.last_packet or started))
        if remaining <= 0:
            raise TimeoutError("음성 패킷 생성이 중단되었습니다.")
        if client is not None:
            if client.is_connected():
                disconnected = None
            elif disconnected is None:
                disconnected = now
            elif now - disconnected >= RECONNECT_GRACE:
                raise ConnectionError("음성 연결 복구 대기 시간 초과")
            # 정상 EOF와 플레이어 종료를 모두 확인한 경우만 콜백 누락으로 처리합니다.
            if (source.finished is True and (client.source is not source or not client.is_playing())
                    and now - (source.last_packet or started) >= PLAYBACK_CHECK_INTERVAL):
                logger.warning("재생 종료 콜백 누락, 정상 EOF 확인")
                return
    await finished


async def play_audio(voice_client: discord.VoiceClient, speech: Speech) -> bool:
    loop = asyncio.get_running_loop()
    finished = loop.create_future()
    source = None
    trace = speech.trace if isinstance(speech.trace, PlaybackTrace) else PlaybackTrace()
    trace.monitor()
    success = None

    def resolve(error):
        if not finished.done():
            if error:
                finished.set_exception(error)
            else:
                finished.set_result(None)

    def after_callback(error):
        try:
            loop.call_soon_threadsafe(resolve, error)
        except RuntimeError:
            # 종료 시 재생 스레드가 이벤트 루프보다 늦게 끝날 수 있습니다.
            if not loop.is_closed():
                raise

    try:
        if not voice_client.is_connected():
            success = False
            return False
        if speech.opus is not None:
            source = CachedOpusAudio(speech.opus)
        else:
            speech.encoder_started = time.perf_counter()
            source = StreamingOpusAudio(speech, executable=FFMPEG_EXECUTABLE)
        source.clock = PacketClock()
        voice_client.play(source, after=after_callback)
        await _wait_for_playback(finished, source, voice_client)
        if speech.opus is None:
            speech.onset = source.onset
        if source.last_packet and isinstance(speech.trace, PlaybackTrace):
            trace.packet_end = source.last_packet + .020
            if speech.sound_end is not None and source.clock.count:
                index = int(speech.sound_end / .020)
                starts = source.clock.start_times
                if index < len(starts):
                    trace.sound_at = starts[index] + speech.sound_end - index * .020
        success = (speech.complete and source.first_packet is not None
                   and source.finished and voice_client.is_connected())
        if success and speech.opus is None and source.recording:
            audio_cache.put(speech.key, source.recording, opus=True, guild_id=speech.guild_id,
                            message_id=speech.message_id, onset=speech.onset, sound_end=speech.sound_end)
        elif speech.opus is None and source.exit_code and source.exit_code > 0:
            audio_cache.discard(speech.key)
        return success
    except Exception as error:
        logger.error("TTS 재생 실패: %s", type(error).__name__)
        if speech.cache_hit or isinstance(error, discord.FFmpegProcessError):
            audio_cache.discard(speech.key)
        success = False
        return False
    finally:
        # 중단 직후 플레이어 스레드에서 도착하는 콜백을 무시합니다.
        finished.cancel()
        try:
            if source is not None:
                if voice_client.source is source:
                    voice_client.stop()
                if speech.opus is None:
                    await asyncio.to_thread(source.cleanup)
        finally:
            trace.stop()
        if success is not None:
            metrics.observe(speech, source.first_packet if success else None, source.clock if source else None)


def start_next_generation(guild_id: int, state: PlaybackState, config: Config) -> None:
    if state.generation is not None:
        return
    if state.pending is None:
        if not state.queue:
            return
        state.pending = state.queue.popleft()
    item = state.pending
    repeat = item.author_id == state.last_speaker and item.created - state.last_time < NAME_INTERVAL
    text = item.text
    if item.name and config.get_read_username(guild_id):
        text = item.named_text
        if not text:
            state.pending = None
            return
        if not repeat:
            text = f"{item.name} 님, {text}"
    state.generation = Speech(guild_id, get_tts_engine(guild_id, config), text,
                              message_id=item.message_id, received=item.created)
    state.generation.trace.mode = item.mode
    state.generation.trace.edge.on_wait = lambda: _warn(state, "음성 서비스 요청 제한으로 잠시 대기 중이에요.")


async def _connect(state: PlaybackState):
    channel = state.joining
    try:
        return await channel.connect(reconnect=True, timeout=15)
    except BaseException:
        client = channel.guild.voice_client
        if client and client.channel == channel:
            await client.disconnect(force=True)
        raise
    finally:
        state.joining = None


def _in_channel(client, state: PlaybackState) -> bool:
    return bool(client and client.is_connected() and (
        state.channel_id is None or (client.channel and client.channel.id == state.channel_id)))


async def _wait_connected(client, state: PlaybackState) -> bool:
    """일시적인 음성 연결 손실에는 discord.py의 자동 복구를 잠시 기다립니다."""
    if not client.is_connected():
        start = time.perf_counter()
        await asyncio.to_thread(client.wait_until_connected, RECONNECT_GRACE)
        logger.info("음성 연결 복구=%s 대기(ms)=%d", _in_channel(client, state),
                    round((time.perf_counter() - start) * 1000))
    return _in_channel(client, state)


async def _warn(state: PlaybackState, message: str) -> None:
    if not state.text_channel or time.monotonic() - state.last_warning < 30:
        return
    state.last_warning = time.monotonic()
    try:
        await state.text_channel.send(message, delete_after=8)
    except Exception as error:
        logger.warning("음성 오류 안내 실패: %s", type(error).__name__)


@asynccontextmanager
async def _encoder_slot(state: PlaybackState):
    """다른 서버의 긴 재생을 기다리던 문장이 바뀌면 즉시 다음 준비로 넘어갑니다."""
    semaphore = FFMPEG_SLOT
    waiter = state.slot_waiter = asyncio.create_task(semaphore.acquire())
    released = False

    def release():
        nonlocal released
        if not released and waiter.done() and not waiter.cancelled() and waiter.exception() is None:
            released = True
            semaphore.release()

    try:
        try:
            await waiter
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            # 대기 중 문장이 바뀌었으므로 호출자가 동일성을 다시 확인합니다.
        finally:
            state.slot_waiter = None
        yield release
    finally:
        release()


async def play_tts_loop(guild_id: int, voice_client: discord.VoiceClient | None,
                        config: Config, state: PlaybackState) -> None:
    issue = None
    try:
        if state.joining:
            start_next_generation(guild_id, state, config)
            joining_at = time.perf_counter()
            voice_client = await _connect(state)
            if state.generation:
                state.generation.trace.join = time.perf_counter() - joining_at
            if not _in_channel(voice_client, state):
                return
            if not any(not m.bot for m in voice_client.channel.members):
                await voice_client.disconnect(force=True)
                return
        while state.generation or state.pending or state.queue:
            if not await _wait_connected(voice_client, state):
                issue = "음성 연결이 끊어졌어요. 다음 메시지에서 다시 연결합니다."
                break
            start_next_generation(guild_id, state, config)
            current = state.generation
            if current is None:
                continue
            if current.trace.mode == '연속' and current.ready_at is not None:
                current.trace.previous = max(0, time.perf_counter() - current.ready_at)
            await current.ready.wait()
            if state.generation is not current:
                continue
            if not current.size:
                metrics.observe(current, None)
                state.generation = state.pending = None
                await current.close()
                await _warn(state, "음성을 생성하지 못했어요. 잠시 후 다시 시도해주세요.")
                continue
            if not await _wait_connected(voice_client, state):
                issue = "음성 연결이 끊어졌어요. 다음 메시지에서 다시 연결합니다."
                break
            if state.generation is not current:
                continue
            current.refresh_opus()
            slot_at = time.perf_counter()
            async with _encoder_slot(state) if current.opus is None else nullcontext() as release:
                if current.opus is None:
                    current.trace.slot = time.perf_counter() - slot_at
                    loop = asyncio.get_running_loop()
                    current.on_encoded = lambda done=release: loop.call_soon_threadsafe(done)
                # 수정·삭제와 강제 이동은 인코더를 기다리는 동안에도 일어날 수 있습니다.
                if state.generation is not current:
                    continue
                if not _in_channel(voice_client, state):
                    issue = "음성 채널 연결이 변경되어 재생을 중단했어요."
                    break
                if state.text_channel:
                    issue = connection_issue(state.text_channel, voice_client.channel)
                    if issue:
                        break
                item = state.pending
                named = item.name and config.get_read_username(guild_id)
                state.last_speaker = item.author_id if named else None
                state.last_time = item.created
                state.generation = state.pending = None
                state.playing = current
                state.playing_client = voice_client
                try:
                    def prefetch(_, speech=current):
                        if state.playing is speech and _in_channel(voice_client, state):
                            start_next_generation(guild_id, state, config)

                    if current.task.done():
                        prefetch(current.task)
                    else:
                        current.task.add_done_callback(prefetch)
                    current.trace.prior_sound = state.last_end
                    current.trace.prior_packet = state.last_packet_end
                    success = await play_audio(voice_client, current)
                    state.last_end = current.trace.sound_at if success else None
                    state.last_packet_end = current.trace.packet_end if success else None
                finally:
                    state.playing = state.playing_client = None
                    await current.close()
            if success is False:
                if state.last_speaker is not None and state.pending and state.pending.author_id == state.last_speaker:
                    state.drop_generation()
                state.last_speaker = None
                reason = "음성 재생이 중단됐어요." if current.complete else "음성 수신이 중단됐어요."
                await _warn(state, reason + " 다음 메시지부터 다시 시도합니다.")
    except Exception as error:
        logger.error("TTS 연결 또는 재생 실패: guild_id=%s, error=%s", guild_id, type(error).__name__)
        issue = "음성 채널에 연결하거나 재생하지 못했어요. 채널 권한과 연결을 확인해주세요."
    finally:
        # 외부 I/O를 기다리기 전에 기존 작업만 분리합니다. 이후 새 작업은 건드리지 않습니다.
        if state.worker is asyncio.current_task():
            old = state.generation
            state.generation = state.pending = state.joining = None
            state.queue.clear()
            state.worker = None
            if issue:
                state.last_speaker = state.last_end = state.last_packet_end = None
            if old is not None:
                await old.close()
    if issue:
        await _warn(state, issue)


async def _clear_playback_locked(state: PlaybackState, voice_client) -> int:
    cleared = len(state.queue) + int(state.pending is not None)
    state.queue.clear()
    if state.worker is not None:
        state.worker.cancel()
        await asyncio.gather(state.worker, return_exceptions=True)
        state.worker = None
    state.joining = state.last_speaker = None
    state.last_end = state.last_packet_end = None
    if voice_client and (voice_client.is_playing() or voice_client.is_paused()):
        voice_client.stop()
    return cleared


async def clear_playback(guild_id: int, voice_client=None) -> int:
    state = get_playback_state(guild_id)
    async with state.lock:
        return await _clear_playback_locked(state, voice_client)


async def disconnect_playback(guild_id: int, voice_client) -> None:
    state = get_playback_state(guild_id)
    async with state.lock:
        await _clear_playback_locked(state, voice_client)
        if voice_client.is_connected():
            await voice_client.disconnect()


def enqueue_tts(guild_id: int, text: Utterance | str, voice_client, config: Config,
                state: PlaybackState) -> bool:
    """호출자는 state.lock을 보유합니다. 새 항목으로 기존 메시지를 덮어쓰지 않습니다."""
    if len(state.queue) >= MAX_QUEUE_SIZE:
        return False
    item = Utterance(text) if isinstance(text, str) else text
    busy = state.worker is not None and not state.worker.done()
    item.mode = '연속' if busy else '입장' if state.joining else '일반'
    state.queue.append(item)
    if state.worker is None or state.worker.done():
        state.worker = asyncio.create_task(play_tts_loop(guild_id, voice_client, config, state))
    elif state.playing is not None and state.playing.task.done():
        start_next_generation(guild_id, state, config)
    return True


def register_message_handler(bot) -> None:
    config = Config()
    notices = {}
    disconnected_at = None
    resumes = 0

    async def notify(message, reason, description):
        key = (message.guild.id, message.channel.id, reason, description)
        now = time.monotonic()
        if now - notices.get(key, -60) < 15:
            return
        if len(notices) >= 256:
            notices.pop(next(iter(notices)))
        notices[key] = now
        embed = discord.Embed(title=reason, description=description, color=discord.Color.orange())
        try:
            await message.channel.send(embed=embed, delete_after=5)
        except Exception as error:
            logger.warning("TTS 안내 전송 실패: %s", type(error).__name__)

    @bot.event
    async def on_message(message: discord.Message) -> None:
        received = time.perf_counter()
        if getattr(bot, 'shutting_down', False) or message.author.bot or not message.guild:
            return
        guild_id = message.guild.id
        settings = config.get_guild_settings(guild_id)
        if not settings or message.channel.id != settings['channel_id']:
            return
        channel = getattr(getattr(message.author, 'voice', None), 'channel', None)
        if not channel:
            await notify(message, "🎤 음성 채널 필요", "먼저 음성 채널에 접속해주세요.")
            return
        issue = connection_issue(message.channel, channel)
        if issue:
            await notify(message, "음성 재생 대기", issue)
            return
        text, named_text = message_variants(message)
        if not (named_text if config.get_read_username(guild_id) else text):
            return
        name = display_name(message.author.display_name)
        item = Utterance(text, message.id, message.author.id, name, received, named_text)
        state = get_playback_state(guild_id)
        async with state.lock:
            if getattr(bot, 'shutting_down', False):
                return
            settings = config.get_guild_settings(guild_id)
            if not settings or message.channel.id != settings['channel_id']:
                return
            if getattr(message.author.voice, 'channel', None) != channel:
                return
            client = message.guild.voice_client
            # 복구가 끝나기 전에 새 항목을 종료 중인 재생 작업에 붙이지 않습니다.
            if (client and state.worker and not state.joining and not client.is_connected()
                    and state.channel_id == channel.id):
                await _wait_connected(client, state)
                client = message.guild.voice_client
                if (getattr(message.author.voice, 'channel', None) != channel
                        or connection_issue(message.channel, channel)):
                    return
                if client and not client.is_connected() and not state.joining:
                    await _clear_playback_locked(state, client)
            if client and not state.worker and not client.is_connected():
                await _clear_playback_locked(state, client)
                await client.disconnect(force=True)
                replacement = message.guild.voice_client
                client = replacement if replacement is not client else None
                if getattr(message.author.voice, 'channel', None) != channel or connection_issue(message.channel, channel):
                    return
            occupied = state.joining or (client and client.channel)
            if occupied and occupied != channel:
                notice = ("🚫 다른 채널 사용 중", "이미 다른 음성 채널에 접속 중입니다.")
            else:
                if not client and not state.joining:
                    # 강제 퇴장 이벤트보다 새 메시지가 먼저 들어올 수 있습니다.
                    if state.worker:
                        await _clear_playback_locked(state, None)
                    state.joining = channel
                state.channel_id = channel.id
                state.text_channel = message.channel
                if enqueue_tts(guild_id, item, client, config, state):
                    return
                notice = ("TTS 대기열 가득 참", f"최대 {MAX_QUEUE_SIZE}개입니다. 잠시 후 다시 보내주세요.")
        await notify(message, *notice)

    async def revise(guild_id, message_ids, message=None):
        audio_cache.purge(guild_id, message_ids)
        state = playback_states.get(guild_id)
        if state is None:
            return
        async with state.lock:
            for speech in (state.playing, state.generation):
                if speech and speech.message_id in message_ids:
                    speech.forget()
            if message is not None:
                settings = config.get_guild_settings(guild_id)
                if not settings or message.channel.id != settings['channel_id']:
                    return
                text, named_text = message_variants(message)
            else:
                text = named_text = None
            state.revise(lambda item: item.message_id in message_ids, text, named_text)
            # 수정된 미리 읽기 항목도 앞 음성 재생 중 바로 준비합니다.
            if (state.playing and state.playing.task.done() and _in_channel(state.playing_client, state)
                    and state.text_channel and not connection_issue(state.text_channel, state.playing_client.channel)):
                start_next_generation(guild_id, state, config)

    async def check_audience(guild):
        state = playback_states.get(guild.id)
        if not state or not state.text_channel:
            return
        async with state.lock:
            # 다시 연결되면 discord.py가 채널 객체를 새로 만들 수 있습니다.
            source = guild.get_channel_or_thread(state.text_channel.id)
            if source is None:
                await _clear_playback_locked(state, guild.voice_client)
                state.text_channel = None
                return
            state.text_channel = source
            client = guild.voice_client
            if state.joining:
                if connection_issue(state.text_channel, state.joining):
                    await _clear_playback_locked(state, client)
                return
            if state.worker and (not _in_channel(client, state)
                                 or connection_issue(state.text_channel, client.channel)):
                await _clear_playback_locked(state, client)

    def new_session():
        nonlocal disconnected_at, resumes
        disconnected_at = None
        resumes = 0

    bot.reset_gateway_stats = new_session

    @bot.event
    async def on_disconnect():
        nonlocal disconnected_at
        if disconnected_at is None:
            disconnected_at = time.monotonic()

    @bot.event
    async def on_resumed():
        nonlocal resumes, disconnected_at
        resumes += 1
        elapsed = round((time.monotonic() - disconnected_at) * 1000) if disconnected_at is not None else '-'
        disconnected_at = None
        if resumes == 1 or resumes % 10 == 0 or elapsed == '-' or elapsed >= 2000:
            logger.info("Gateway 세션 복구 누적=%d 복구시간(ms)=%s", resumes, elapsed)
        for guild in bot.guilds:
            try:
                await check_audience(guild)
            except Exception as error:
                logger.error("복구 후 채널 확인 실패: guild_id=%s, error=%s", guild.id, type(error).__name__)
                await clear_playback(guild.id, guild.voice_client)

    @bot.event
    async def on_thread_member_remove(member):
        await check_audience(member.parent.guild)

    @bot.event
    async def on_guild_channel_update(before, after):
        await check_audience(after.guild)

    @bot.event
    async def on_guild_role_update(before, after):
        await check_audience(after.guild)

    @bot.event
    async def on_member_update(before, after):
        if before.roles != after.roles:
            await check_audience(after.guild)

    @bot.event
    async def on_raw_message_edit(payload):
        if 'content' in payload.data or 'attachments' in payload.data:
            await revise(payload.guild_id, {payload.message_id}, payload.message)

    @bot.event
    async def on_raw_message_delete(payload):
        await revise(payload.guild_id, {payload.message_id})

    @bot.event
    async def on_raw_bulk_message_delete(payload):
        await revise(payload.guild_id, payload.message_ids)

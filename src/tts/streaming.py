"""Edge TTS 수신 작업과 discord.py의 FFmpeg 입력 스레드를 연결합니다."""
import asyncio
import logging
import subprocess
from time import perf_counter
from queue import SimpleQueue
from threading import Lock

import discord
import imageio_ffmpeg

from .audio_cache import MAX_CLIP_BYTES, audio_cache, cache_key
from .edge_tts_engine import EdgeTTSEngine

logger = logging.getLogger(__name__)
MAX_AUDIO_BYTES = 512 * 1024


def _input_pacing() -> str:
    # 처음부터 속도를 제한하면 짧은 문장의 첫 패킷이 늦어집니다.
    # 구버전 FFmpeg나 버전을 확인할 수 없는 배포본은 기존 입력 방식을 유지합니다.
    try:
        major = int(imageio_ffmpeg.get_ffmpeg_version().split('.')[0])
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        return ''
    return '-readrate 1 -readrate_initial_burst 0.65' if major >= 7 else ''


INPUT_PACING = _input_pacing()


class Speech:
    """한 메시지의 MP3 조각을 순서대로 전달합니다. 빈 바이트는 EOF입니다."""

    def __init__(self, guild_id: int, engine: EdgeTTSEngine, text: str, *,
                 message_id=None, received=None):
        self.started = perf_counter()
        self.received = received if received is not None else self.started
        self.first_audio = self.encoder_started = None
        self.guild_id = guild_id
        self.message_id = message_id
        self.key = cache_key(guild_id, text, engine.voice, engine.rate, engine.pitch)
        self.opus = None
        self.complete = False
        self.cache_hit = False
        self.ready = asyncio.Event()
        self.chunks: SimpleQueue[bytes] = SimpleQueue()
        self.size = 0
        self.task = asyncio.create_task(self._produce(guild_id, engine, text))

    def _feed(self, data: bytes) -> None:
        if not data:
            return
        if self.size + len(data) > MAX_AUDIO_BYTES:
            raise ValueError("TTS 음성 크기 제한 초과")
        if self.size == 0 and not self.cache_hit:
            self.first_audio = perf_counter()
        self.size += len(data)
        self.chunks.put(data)
        self.ready.set()

    async def _produce(self, guild_id: int, engine: EdgeTTSEngine, text: str) -> None:
        try:
            key = self.key
            cached = audio_cache.get(key)
            if cached:
                self.cache_hit = self.complete = True
                if audio_cache.has_opus(key):
                    self.opus = cached
                    self.size = len(cached)
                else:
                    self._feed(cached)
                return
            clip = bytearray()

            def receive(data: bytes) -> None:
                self._feed(data)
                if key and self.size <= MAX_CLIP_BYTES:
                    clip.extend(data)

            await engine.stream(text, receive)
            self.complete = True
            if self.size <= MAX_CLIP_BYTES:
                audio_cache.put(self.key, clip, guild_id=guild_id, message_id=self.message_id)
        except Exception as error:
            # WebSocket 예외에는 인증 정보가 포함된 요청 주소가 들어갈 수 있습니다.
            logger.error("TTS 수신 실패: guild_id=%s, error=%s, status=%s",
                         guild_id, type(error).__name__, getattr(error, "status", None))
        finally:
            self.chunks.put(b'')
            self.ready.set()

    def forget(self):
        audio_cache.discard(self.key)
        self.key = None

    def refresh_opus(self) -> None:
        # 미리 받은 MP3가 앞 문장의 재생 중 Opus로 교체된 경우도 활용합니다.
        if self.opus is None and audio_cache.has_opus(self.key):
            self.opus = audio_cache.get(self.key)

    async def close(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


class CachedOpusAudio(discord.AudioSource):
    """패킷 길이(2바이트)와 Opus 데이터를 차례대로 읽습니다."""

    def __init__(self, data: bytes):
        self.data = data
        self.offset = 0
        self.first_packet = self.last_packet = None

    def is_opus(self) -> bool:
        return True

    def read(self) -> bytes:
        if self.offset == len(self.data):
            return b''
        self.last_packet = perf_counter()
        if self.first_packet is None:
            self.first_packet = self.last_packet
        start = self.offset + 2
        size = int.from_bytes(self.data[self.offset:start])
        self.offset = start + size
        if not size or self.offset > len(self.data):
            raise ValueError("잘못된 Opus 캐시")
        return self.data[start:self.offset]


class StreamingOpusAudio(discord.FFmpegOpusAudio):
    def __init__(self, speech: Speech, executable: str):
        self.first_packet = self.last_packet = None
        self.recording = bytearray() if speech.key else None
        self.finished = False
        self._cleanup_lock = Lock()
        self._chunks = speech.chunks
        super().__init__(
            speech.chunks, pipe=True, executable=executable, bitrate=64,
            before_options=f"-f mp3 -probesize 1024 -analyzeduration 1 -threads 1 {INPUT_PACING}",
            options="-threads 1 -compression_level 3 -page_duration 20000 -flush_packets 1",
        )

    def _pipe_writer(self, chunks: SimpleQueue[bytes]) -> None:
        # discord.py 2.7.1의 기본 writer는 작은 조각을 stdin에 버퍼링합니다.
        stdin = self._stdin
        if not stdin:
            return
        try:
            with stdin:
                while data := chunks.get():
                    stdin.write(data)
                    stdin.flush()
        except (OSError, ValueError):
            # 재생 중단 시 FFmpeg가 먼저 종료될 수 있습니다.
            if not self._stopped:
                logger.warning("FFmpeg 입력 파이프 종료", exc_info=True)

    def _kill_process(self) -> None:
        # discord.py 기본 구현의 무기한 communicate() 대신 종료 시간을 제한합니다.
        process = self._process
        try:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired) as error:
            logger.error("FFmpeg 종료 확인 실패 (%s)", type(error).__name__)

    def cleanup(self) -> None:
        # Discord의 재생 스레드와 /clear가 동시에 정리를 요청할 수 있습니다.
        with self._cleanup_lock:
            if not getattr(self, "_process", None):
                return
            self._chunks.put(b'')
            process = self._process
            super().cleanup()
            if process.poll() is not None:
                process.stdout.close()

    def read(self) -> bytes:
        packet = super().read()
        while packet.startswith((b'OpusHead', b'OpusTags')):
            packet = super().read()
        if not packet:
            self.finished = not self._stopped and self._current_error is None
        else:
            self.last_packet = perf_counter()
            if self.first_packet is None:
                self.first_packet = self.last_packet
            if self.recording is not None:
                if len(self.recording) + 2 + len(packet) > MAX_CLIP_BYTES:
                    self.recording = None
                else:
                    self.recording.extend(len(packet).to_bytes(2))
                    self.recording.extend(packet)
        return packet

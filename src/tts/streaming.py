"""Edge TTS 수신 작업과 discord.py의 FFmpeg 입력 스레드를 연결합니다."""
import asyncio
import logging
from queue import SimpleQueue
from threading import Lock

import discord

from .audio_cache import MAX_CLIP_BYTES, audio_cache, cache_key
from .edge_tts_engine import EdgeTTSEngine

logger = logging.getLogger(__name__)
MAX_AUDIO_BYTES = 512 * 1024


class Speech:
    """한 메시지의 MP3 조각을 순서대로 전달합니다. 빈 바이트는 EOF입니다."""

    def __init__(self, guild_id: int, engine: EdgeTTSEngine, text: str):
        self.ready = asyncio.Event()
        self.chunks: SimpleQueue[bytes] = SimpleQueue()
        self.size = 0
        self.task = asyncio.create_task(self._produce(guild_id, engine, text))

    def _feed(self, data: bytes) -> None:
        if not data:
            return
        if self.size + len(data) > MAX_AUDIO_BYTES:
            raise ValueError("TTS 음성 크기 제한 초과")
        self.size += len(data)
        self.chunks.put(data)
        self.ready.set()

    async def _produce(self, guild_id: int, engine: EdgeTTSEngine, text: str) -> None:
        try:
            key = cache_key(guild_id, text, engine.voice, engine.rate, engine.pitch)
            cached = audio_cache.get(key)
            if cached:
                self._feed(cached)
                return
            clip = bytearray()

            def receive(data: bytes) -> None:
                self._feed(data)
                if key and self.size <= MAX_CLIP_BYTES:
                    clip.extend(data)

            await engine.stream(text, receive)
            if self.size <= MAX_CLIP_BYTES:
                audio_cache.put(key, clip)
        except Exception as error:
            # WebSocket 예외에는 인증 정보가 포함된 요청 주소가 들어갈 수 있습니다.
            logger.error("TTS 수신 실패: guild_id=%s, error=%s, status=%s",
                         guild_id, type(error).__name__, getattr(error, "status", None))
        finally:
            self.chunks.put(b'')
            self.ready.set()

    async def close(self) -> None:
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)


class StreamingOpusAudio(discord.FFmpegOpusAudio):
    def __init__(self, speech: Speech, executable: str):
        self._cleanup_lock = Lock()
        self._chunks = speech.chunks
        super().__init__(
            speech.chunks, pipe=True, executable=executable,
            before_options="-f mp3 -probesize 1024 -analyzeduration 1 -threads 1",
            options="-threads 1 -page_duration 20000 -flush_packets 1",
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

    def cleanup(self) -> None:
        # Discord의 재생 스레드와 /clear가 동시에 정리를 요청할 수 있습니다.
        with self._cleanup_lock:
            if not getattr(self, "_process", None):
                return
            self._chunks.put(b'')
            process = self._process
            super().cleanup()
            # 닫힌 stdin 때문에 discord.py의 communicate()가 일찍 끝날 수 있습니다.
            process.wait()
            process.stdout.close()

    def read(self) -> bytes:
        packet = super().read()
        while packet.startswith((b'OpusHead', b'OpusTags')):
            packet = super().read()
        return packet

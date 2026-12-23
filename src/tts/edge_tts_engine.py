"""Edge TTS 생성: 요청 직렬화, 제한된 재시도 및 공통 429 대기시간."""
import asyncio
from collections.abc import Callable
from contextlib import aclosing
from contextvars import ContextVar
from time import perf_counter
import socket
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
from pathlib import Path
import random

import aiohttp
import edge_tts
from edge_tts.exceptions import NoAudioReceived

from .base import TTSEngine

logger = logging.getLogger(__name__)
request_start: ContextVar[float | None] = ContextVar('edge_request_start', default=None)
_generation_semaphore = asyncio.Semaphore(1)
_cooldown_until = 0.0
_outage_count = 0
MAX_RETRIES = 3
BASE_RETRY_DELAY = 2.0
MAX_RETRY_DELAY = 30.0
REQUEST_TIMEOUT = 60.0
AUDIO_IDLE_TIMEOUT = 12.0
OUTAGE_COOLDOWN = 15.0


def retry_after_seconds(value: str | None) -> float:
    """Retry-After의 초 단위 값과 HTTP-date를 모두 지원합니다."""
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 0.0
    return max(0.0, seconds) if math.isfinite(seconds) else 0.0


class EdgeResolver(aiohttp.ThreadedResolver):
    """연속 합성 중 마지막 DNS 결과만 30초간 보관합니다."""

    cached = None

    async def resolve(self, host, port=0, family=socket.AF_INET):
        key = host, port, family
        if self.cached:
            previous, expires, addresses = self.cached
            if key == previous and perf_counter() < expires:
                return [entry.copy() for entry in addresses]
        addresses = await super().resolve(host, port, family)
        if addresses:
            self.cached = key, perf_counter() + 30, [entry.copy() for entry in addresses]
        return addresses


class EdgeTTSEngine(TTSEngine):
    def __init__(self, voice: str = "ko-KR-SunHiNeural",
                 rate: str = "+0%", pitch: str = "+0Hz"):
        self.voice = voice
        self.rate = rate
        self.pitch = pitch
        self.startup_buffer = 0.0
        self._resolver = None

    async def generate(self, text: str, filename: str) -> None:
        """완성된 음성만 반환합니다. 실패·취소 시 부분 파일을 삭제합니다."""
        path = Path(filename)
        try:
            await self._request(text, path)
        except BaseException:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.exception("TTS 부분 파일 삭제 실패")
            raise

    async def stream(self, text: str, on_audio: Callable[[bytes], None]) -> None:
        """메타데이터를 제외한 MP3 조각을 도착 즉시 전달합니다."""
        token = request_start.set(None)
        try:
            await self._request(text, on_audio)
        finally:
            request_start.reset(token)

    def _communicate(self, text, **kwargs):
        return edge_tts.Communicate(text, self.voice, rate=self.rate, pitch=self.pitch, **kwargs)

    async def _chunks(self, text):
        # edge-tts는 세션을 직접 닫으므로 WebSocket과 커넥터는 재사용하지 않습니다.
        if len(text) > 256:
            async for chunk in self._communicate(text).stream():
                yield chunk
            return
        if self._resolver is None:
            self._resolver = EdgeResolver()
        received = False
        async with aiohttp.TCPConnector(resolver=self._resolver) as connector:
            try:
                async for chunk in self._communicate(text, connector=connector).stream():
                    if chunk['type'] == 'audio' and chunk['data']:
                        received = True
                    yield chunk
                return
            except RuntimeError as error:
                # 7.3.1의 403 시각 보정 후 내부 재연결은 이미 닫힌 커넥터를 쓸 수 있습니다.
                if received or not connector.closed or str(error) != 'Session is closed':
                    raise
        async for chunk in self._communicate(text).stream():
            yield chunk

    async def _request(self, text: str, target: Path | Callable[[bytes], None]) -> None:
        global _cooldown_until, _outage_count
        started = False
        # 429와 최종 실패에는 공통 대기시간을 둡니다. 개별 연결 재시도는 슬롯 밖에서 기다립니다.
        for attempt in range(MAX_RETRIES + 1):
            async with _generation_semaphore:
                loop = asyncio.get_running_loop()
                remaining = _cooldown_until - loop.time()
                if remaining > 0:
                    await asyncio.sleep(remaining)
                try:
                    async with asyncio.timeout(REQUEST_TIMEOUT):
                        if isinstance(target, Path):
                            await self._communicate(text).save(str(target))
                            if not target.is_file() or not target.stat().st_size:
                                raise NoAudioReceived("TTS returned no audio data")
                        else:
                            request_start.set(perf_counter())
                            async with (asyncio.timeout(AUDIO_IDLE_TIMEOUT) as idle,
                                        aclosing(self._chunks(text)) as chunks):
                                async for chunk in chunks:
                                    if chunk["type"] == "audio" and chunk["data"]:
                                        target(chunk["data"])
                                        started = True
                                        idle.reschedule(loop.time() + AUDIO_IDLE_TIMEOUT)
                            if not started:
                                raise NoAudioReceived("TTS returned no audio data")
                    _outage_count = 0
                    return
                except (aiohttp.ClientError, TimeoutError, NoAudioReceived) as error:
                    self._resolver = None
                    status = getattr(error, "status", None)
                    retryable = (
                        status in (429, 500, 502, 503, 504)
                        or isinstance(error, (aiohttp.ClientConnectionError,
                                              TimeoutError, NoAudioReceived))
                    )
                    if not retryable:
                        raise
                    delay = min(MAX_RETRY_DELAY, BASE_RETRY_DELAY * 2 ** attempt)
                    delay += random.uniform(0.0, 1.0)
                    if status == 429:
                        headers = getattr(error, "headers", None) or {}
                        delay = max(delay, retry_after_seconds(headers.get("Retry-After")))
                        # 최종 실패나 /clear 취소 뒤에도 다른 길드의 요청을 늦춥니다.
                        _cooldown_until = max(
                            _cooldown_until, asyncio.get_running_loop().time() + delay
                        )
                    # 전달한 음성을 처음부터 다시 재생하지 않습니다.
                    if not started and attempt == MAX_RETRIES and status != 429:
                        wait = OUTAGE_COOLDOWN * (2 ** _outage_count)
                        _outage_count = min(2, _outage_count + 1)
                        _cooldown_until = max(_cooldown_until, loop.time() + wait)
                    if started or attempt == MAX_RETRIES:
                        raise
                    logger.warning(
                        "TTS 요청 실패 (%s, status=%s). %.1f초 후 재시도 %s/%s",
                        type(error).__name__, status, delay, attempt + 1, MAX_RETRIES,
                    )
            if status != 429:
                await asyncio.sleep(delay)

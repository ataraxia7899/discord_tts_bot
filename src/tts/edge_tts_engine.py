"""Edge TTS 생성: 요청 직렬화, 제한된 재시도 및 공통 429 대기시간."""
import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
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
_empty_streak = 0
MAX_RETRIES = 3
BASE_RETRY_DELAY = 2.0
MAX_RETRY_DELAY = 30.0
REQUEST_TIMEOUT = 60.0
DNS_TTL = 60.0
FIRST_AUDIO_TIMEOUT = 6.0
FIRST_AUDIO_BUDGET = 16.0
AUDIO_IDLE_TIMEOUT = 12.0
OUTAGE_COOLDOWN = 15.0


@dataclass
class EdgeTiming:
    attempts: int = 0
    on_wait: Callable[[], Awaitable[None]] | None = None
    failure_phase: str = ''
    slot_wait: float = 0
    recovery: float | None = None
    mode: str = ''
    interrupted_at: float | None = None
    received_bytes: int = 0
    errors: list[str] = field(default_factory=list)
    backoff: float = 0.0
    cooldown: float = 0.0
    dns: float | None = None
    connect: float | None = None
    connected_at: float | None = None


request_info: ContextVar[EdgeTiming | None] = ContextVar('edge_info', default=None)


def retry_delay(error, attempt):
    if isinstance(error, NoAudioReceived):
        low, spread = ((.3, .2), (.8, .4), (1.5, .5))[min(attempt, 2)]
        return low + random.uniform(0, spread)
    if isinstance(error, (aiohttp.ClientConnectionError, TimeoutError)):
        return min(3, .5 * 2 ** attempt) + random.uniform(0, .25)
    return min(MAX_RETRY_DELAY, BASE_RETRY_DELAY * 2 ** attempt) + random.uniform(0, 1)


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
    """연속 합성 중 마지막 DNS 결과만 60초간 보관합니다."""

    cached = None

    async def resolve(self, host, port=0, family=socket.AF_INET):
        info = request_info.get()
        key = host, port, family
        if self.cached:
            previous, expires, addresses = self.cached
            if key == previous and perf_counter() < expires:
                if info:
                    info.dns = 0.0
                return [entry.copy() for entry in addresses]
        start = perf_counter()
        try:
            addresses = await super().resolve(host, port, family)
        except OSError:
            if info:
                info.failure_phase = 'DNS'
            raise
        if info:
            info.dns = perf_counter() - start
        if addresses:
            self.cached = key, perf_counter() + DNS_TTL, [entry.copy() for entry in addresses]
        return addresses


class TimedConnector(aiohttp.TCPConnector):
    """DNS를 포함한 TCP/TLS 연결과 이후 첫 음성 수신을 구분합니다."""

    async def connect(self, *args, **kwargs):
        start = perf_counter()
        connection = await super().connect(*args, **kwargs)
        info = request_info.get()
        if info:
            info.connected_at = perf_counter()
            info.connect = info.connected_at - start
        return connection


class EdgeTTSEngine(TTSEngine):
    def __init__(self, voice: str = "ko-KR-SunHiNeural",
                 rate: str = "+0%", pitch: str = "+0Hz"):
        self.voice = voice
        self.rate = rate
        self.pitch = pitch
        self.startup_buffer = 0.0
        self._last_request = self._failed_at = None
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
        async with TimedConnector(resolver=self._resolver) as connector:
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
        # 최초 슬롯과 공통 대기를 포함해 첫 음성 수신까지 제한합니다. 스트리밍 시작 후에는 기존 유휴 제한만 적용합니다.
        async with asyncio.timeout(None if isinstance(target, Path) else FIRST_AUDIO_BUDGET) as budget:
            try:
                await self._attempts(text, target, budget)
            except asyncio.CancelledError:
                if budget.expired():
                    info = request_info.get()
                    if info:
                        info.errors.append("FirstAudioDeadline")
                        if info.attempts == 0:
                            info.failure_phase = '공통대기' if info.cooldown else '슬롯대기'
                        elif _cooldown_until > asyncio.get_running_loop().time():
                            info.failure_phase = '공통대기'
                        elif not info.failure_phase:
                            info.failure_phase = '첫수신' if info.connected_at else '연결'
                raise

    async def _attempts(self, text, target, budget):
        global _cooldown_until, _outage_count, _empty_streak
        info = request_info.get()
        started = False
        loop = asyncio.get_running_loop()
        if info:
            info.mode = ('최초' if self._last_request is None else
                         '휴식후' if loop.time() - self._last_request >= 60 else '연속요청')
        # 429와 최종 실패에는 공통 대기시간을 둡니다. 개별 연결 재시도는 슬롯 밖에서 기다립니다.
        for attempt in range(MAX_RETRIES + 1):
            slot_at = loop.time()
            async with _generation_semaphore:
                if info:
                    info.slot_wait += loop.time() - slot_at
                remaining = _cooldown_until - loop.time()
                if remaining > 0:
                    start = loop.time()
                    try:
                        if info and info.on_wait and remaining >= 5:
                            try:
                                await asyncio.wait_for(info.on_wait(), 1)
                            except TimeoutError:
                                logger.warning("요청 제한 안내 시간 초과")
                        await asyncio.sleep(max(0, _cooldown_until - loop.time()))
                    finally:
                        if info:
                            info.cooldown += loop.time() - start
                self._last_request = loop.time()
                if info:
                    info.attempts += 1
                    info.dns = info.connect = info.connected_at = None
                try:
                    async with asyncio.timeout(REQUEST_TIMEOUT):
                        if isinstance(target, Path):
                            await self._communicate(text).save(str(target))
                            if not target.is_file() or not target.stat().st_size:
                                raise NoAudioReceived("TTS returned no audio data")
                        else:
                            request_start.set(perf_counter())
                            async with (asyncio.timeout(min(FIRST_AUDIO_TIMEOUT, AUDIO_IDLE_TIMEOUT)) as idle,
                                        aclosing(self._chunks(text)) as chunks):
                                async for chunk in chunks:
                                    if chunk["type"] == "audio" and chunk["data"]:
                                        if not started:
                                            budget.reschedule(None)
                                            if info and self._failed_at is not None:
                                                info.recovery = loop.time() - self._failed_at
                                        target(chunk["data"])
                                        if info:
                                            info.received_bytes += len(chunk["data"])
                                        started = True
                                        idle.reschedule(loop.time() + AUDIO_IDLE_TIMEOUT)
                            if not started:
                                raise NoAudioReceived("TTS returned no audio data")
                    _outage_count = _empty_streak = 0
                    self._failed_at = None
                    return
                except (aiohttp.ClientError, TimeoutError, NoAudioReceived) as error:
                    if self._failed_at is None:
                        self._failed_at = loop.time()
                    if info:
                        if started:
                            info.interrupted_at = perf_counter() - request_start.get()
                            info.failure_phase = '수신유휴초과' if idle.expired() else '수신중'
                        elif isinstance(error, NoAudioReceived):
                            info.failure_phase = '빈응답'
                        elif getattr(error, 'status', None):
                            info.failure_phase = 'HTTP'
                        elif info.failure_phase != 'DNS':
                            info.failure_phase = '첫수신' if info.connected_at else '연결'
                    self._resolver = None
                    status = getattr(error, "status", None)
                    if info:
                        info.errors.append(str(status) if status else type(error).__name__)
                    retryable = (
                        status in (429, 500, 502, 503, 504)
                        or isinstance(error, (aiohttp.ClientConnectionError,
                                              TimeoutError, NoAudioReceived))
                    )
                    if not retryable:
                        raise
                    delay = retry_delay(error, attempt)
                    if status == 429:
                        headers = getattr(error, "headers", None) or {}
                        delay = max(delay, retry_after_seconds(headers.get("Retry-After")))
                        # 최종 실패나 /clear 취소 뒤에도 다른 길드의 요청을 늦춥니다.
                        _cooldown_until = max(
                            _cooldown_until, asyncio.get_running_loop().time() + delay
                        )
                    # 전달한 음성을 처음부터 다시 재생하지 않습니다.
                    empty = isinstance(error, NoAudioReceived)
                    if not started and attempt == MAX_RETRIES and empty:
                        _empty_streak += 1
                    if (not started and attempt == MAX_RETRIES and status != 429
                            and (not empty or _empty_streak >= 2)):
                        # 한 문장에서만 반복된 빈 응답으로 다른 서버까지 멈추지 않습니다.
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
                start = loop.time()
                try:
                    await asyncio.sleep(delay)
                finally:
                    if info:
                        info.backoff += loop.time() - start

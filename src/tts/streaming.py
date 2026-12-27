"""Edge TTS 수신 작업과 discord.py의 FFmpeg 입력 스레드를 연결합니다."""
import asyncio
import logging
import math
import shlex
import tempfile
import subprocess
from time import perf_counter, sleep
from queue import Empty, Full, Queue, SimpleQueue
from threading import Event, Lock, Thread

import discord

from .audio_cache import MAX_CLIP_BYTES, audio_cache, cache_key
from .edge_tts_engine import EdgeTTSEngine, request_info, request_start
from .metrics import PlaybackTrace

logger = logging.getLogger(__name__)
MAX_AUDIO_BYTES = 512 * 1024


# edge-tts 7.3.1의 출력은 24kHz 모노 48kbps 고정 비트레이트 MP3입니다.
MP3_BYTES_PER_SECOND = 48000 // 8
INITIAL_BYTES = 3600  # 0.6초
BATCH_BYTES = 360  # 60ms
BATCH_INTERVAL = BATCH_BYTES / MP3_BYTES_PER_SECOND
# 0.25코어 기준. 수신 완료 후에도 한 번에 최대 240ms 분량만 인코딩합니다.
SHORT_BATCH_BYTES = 4 * BATCH_BYTES
SHORT_CLIP_BYTES = MP3_BYTES_PER_SECOND * 3

# 첫 소리 앞의 무음만 줄입니다. 약한 첫 자음을 위해 직전 60ms까지 보존합니다.
LEADING_SILENCE_FILTER = (
    "silenceremove=start_periods=1:start_threshold=-56dB:"
    "start_silence=0.060:detection=peak:window=0.005"
)


# 전체가 도착한 짧은 음성만 역순으로 끝을 검사한 뒤 원래 순서로 되돌립니다.
# 중간의 쉼과 약한 끝소리를 남기기 위해 마지막 감지 지점 뒤 180ms를 보존합니다.
TRAILING_SILENCE_FILTER = (
    "areverse,silenceremove=start_periods=1:start_threshold=-56dB:"
    "start_silence=0.180:detection=peak:window=0.005,areverse"
)
# 매 프레임의 통계를 기록하지 않고 무음의 시작과 끝만 받습니다.
# MP3 한 프레임(24ms)보다 긴 감지 창을 사용합니다.
ONSET_FILTER = (
    # 발음 시각은 기존 -50dB 기준을 유지하며 .1 접미사로 끝 감지와 구분합니다.
    "asetpts=N/SR/TB,silencedetect=noise=-50dB:d=0.010:mono=1,"
    r"ametadata=mode=print:file='pipe\:2':direct=1:enable='lt(t,1)',"
    "ametadata=mode=delete,silencedetect=noise=-56dB:d=0.050,"
    r"ametadata=mode=print:file='pipe\:2':direct=1"
)
METADATA_LIMIT = 32768


def last_sound(lines: bytes, packet_count: int) -> float | None:
    """FFmpeg 종료, 출력 길이, 무음 전환 순서를 모두 확인한 경우만 끝을 줄입니다."""
    if len(lines) >= METADATA_LIMIT or not lines.endswith(b'progress=end\n'):
        return None
    start = duration = None
    previous = 0.0
    try:
        for line in lines.splitlines():
            key, _, value = line.partition(b'=')
            if key == b'out_time_us':
                duration = int(value) / 1_000_000
            elif key in (b'lavfi.silence_start', b'lavfi.silence_end'):
                pos = float(value)
                if not previous <= pos <= packet_count * .020:
                    return None
                previous = pos
                if key == b'lavfi.silence_start':
                    if start is not None:
                        return None
                    start = pos
                else:
                    if start is None or pos <= start:
                        return None
                    start = None
            elif not line.startswith((b'frame:', b'lavfi.silence_duration', b'bitrate=',
                                      b'lavfi.silence_start.1=', b'lavfi.silence_end.1=',
                                      b'total_size=', b'out_time_ms=', b'out_time=', b'dup_frames=',
                                      b'drop_frames=', b'speed=', b'progress=')):
                return None
    except (ValueError, OverflowError):
        return None
    if not start or not duration or not 0 <= packet_count * .020 - duration < .045:
        return None
    if duration - start < .05:
        return None
    return start + 312 / 48000


def first_sound(lines: bytes) -> float | None:
    """FFmpeg가 첫 1초 동안 감지한 시작 무음의 종료 시각입니다."""
    for line in lines.splitlines():
        try:
            if line.startswith(b'lavfi.silence_start=') and float(line.split(b'=')[1]) > 0:
                return 0.0
            if line.startswith(b'lavfi.silence_end='):
                offset = float(line.split(b'=')[1])
                return offset if 0 <= offset <= 1 else None
        except ValueError:
            return None
    return None if b'lavfi.silence_start=' in lines else 0.0


class PacketClock:
    """재생 스레드에서 지연된 패킷을 따라잡으려고 몰아서 보내지 않도록 합니다."""

    def __init__(self):
        self.due = self.previous = None
        self.late = 0
        self.max_gap = 0.0
        self.worst_at = None
        self.start_times = []
        self.count = 0
        self.first_late = None
        self.early_late = self.wait_late = 0
        self.early_gap = 0.0

    def tick(self, read_wait=0.0) -> float:
        now = perf_counter()
        due = self.due
        if due is not None:
            if now < due:
                sleep(due - now)
                now = perf_counter()
            gap = now - self.previous
            if now - self.start_times[0] <= .300:
                self.early_gap = max(self.early_gap, gap)
                self.early_late += int(gap > .060)
            if gap > self.max_gap:
                self.max_gap = gap
                self.worst_at = now - self.start_times[0]
            if gap > 0.060:
                self.late += 1
                self.wait_late += int(read_wait >= .040)
                if self.first_late is None:
                    self.first_late = now - self.start_times[0]
        if self.count < 160:
            self.start_times.append(now)
        self.count += 1
        self.previous = now
        # 작은 스케줄링 오차는 누적하지 않고, 큰 지연 뒤에는 기준 시각을 옮깁니다.
        self.due = max(now + 0.018, due + 0.020) if due is not None else now + 0.020
        return now


# 키에는 서버·화자·속도·높이가 포함됩니다. 재생과 취소는 공유하지 않습니다.
_inflight: dict[bytes, asyncio.Task] = {}


class Speech:
    """한 메시지의 MP3 조각을 순서대로 전달합니다. 빈 바이트는 EOF입니다."""

    def __init__(self, guild_id: int, engine: EdgeTTSEngine, text: str, *,
                 message_id=None, received=None):
        self.started = perf_counter()
        self.received = received if received is not None else self.started
        self.first_audio = self.encoder_started = None
        self.onset = self.sound_end = None
        self.on_encoded = None
        self.voice = engine.voice
        self.ready_at = None
        self.trace = PlaybackTrace()
        self.guild_id = guild_id
        self.message_id = message_id
        self.key = cache_key(guild_id, text, engine.voice, engine.rate, engine.pitch)
        self.opus = None
        self.complete = False
        self.cache_hit = False
        self.ready = asyncio.Event()
        self.chunks: SimpleQueue[bytes] = SimpleQueue()
        self.size = 0
        self._buffer_timer = None
        self._shortfall = 0.0
        # 오래된 수신 지연은 다음 대화에 적용하지 않습니다.
        recent = self.started - getattr(engine, 'buffer_at', self.started) < 30
        self._buffer = getattr(engine, 'startup_buffer', 0.0) if recent else 0.0
        self.task = asyncio.create_task(self._produce(guild_id, engine, text))

    def _mark_ready(self):
        if self.ready_at is None:
            self.ready_at = perf_counter()
            self.ready.set()

    def _feed(self, data: bytes) -> None:
        if not data:
            return
        if self.size + len(data) > MAX_AUDIO_BYTES:
            raise ValueError("TTS 음성 크기 제한 초과")
        if not self.cache_hit:
            now = perf_counter()
            if self.first_audio is None:
                self.first_audio = now
                self.trace.request = request_start.get() or self.started
                if self._buffer:
                    self._buffer_timer = asyncio.get_running_loop().call_later(self._buffer, self._mark_ready)
            elif self.size >= 576:
                # 4프레임 이상 받은 뒤, 디코더가 먼저 읽어 두는 약 0.2초를 제외합니다.
                available = max(0, self.size / MP3_BYTES_PER_SECOND - 0.2)
                self._shortfall = max(self._shortfall, now - self.first_audio - available)
        self.size += len(data)
        self.chunks.put(data)
        if self._buffer_timer and not self.ready.is_set():
            # 첫 수신 후 이미 경과한 시간만큼 추가 버퍼의 필요량이 줄어듭니다.
            remaining = max(0, self._buffer - (perf_counter() - self.first_audio))
            if self.size < INITIAL_BYTES + remaining * MP3_BYTES_PER_SECOND:
                return
        self._mark_ready()

    async def _produce(self, guild_id: int, engine: EdgeTTSEngine, text: str) -> None:
        key = self.key
        try:
            if key:
                # 선행 작업이 취소되거나 실패하면 뒤의 요청이 직접 합성합니다.
                while key in _inflight:
                    await asyncio.wait({_inflight[key]})
                _inflight[key] = asyncio.current_task()
            cached = audio_cache.get(key)
            if cached:
                self.cache_hit = self.complete = True
                if audio_cache.has_opus(key):
                    self.opus = cached
                    self.onset = audio_cache.onset(key)
                    self.sound_end = audio_cache.sound_end(key)
                    self.size = len(cached)
                else:
                    self._feed(cached)
                return
            clip = bytearray()

            def receive(data: bytes) -> None:
                self._feed(data)
                if key and self.size <= MAX_CLIP_BYTES:
                    clip.extend(data)
                elif clip:
                    clip.clear()

            token = request_info.set(self.trace.edge)
            try:
                await engine.stream(text, receive)
            finally:
                request_info.reset(token)
            self.complete = True
            # 평소에는 즉시 시작합니다. 이전 수신이 재생보다 느렸을 때만 잠시 모읍니다.
            if hasattr(engine, 'startup_buffer'):
                engine.buffer_at = perf_counter()
                engine.startup_buffer = min(0.6, self._shortfall + 0.04) if self._shortfall > 0.06 else 0.0
            if self.key and self.size > MAX_CLIP_BYTES:
                audio_cache.stats["oversize"] += 1
            if self.size <= MAX_CLIP_BYTES:
                audio_cache.put(self.key, clip, guild_id=guild_id, message_id=self.message_id)
        except Exception as error:
            # WebSocket 예외에는 인증 정보가 포함된 요청 주소가 들어갈 수 있습니다.
            logger.error("TTS 수신 실패: guild_id=%s, error=%s, status=%s",
                         guild_id, type(error).__name__, getattr(error, "status", None))
        finally:
            if key and _inflight.get(key) is asyncio.current_task():
                del _inflight[key]
            if self._buffer_timer:
                self._buffer_timer.cancel()
            self.chunks.put(b'')
            self._mark_ready()

    def forget(self):
        audio_cache.discard(self.key)
        self.key = None

    def refresh_opus(self) -> None:
        # 미리 받은 MP3가 앞 문장의 재생 중 Opus로 교체된 경우도 활용합니다.
        if self.opus is None and audio_cache.has_opus(self.key):
            self.opus = audio_cache.get(self.key)
            self.onset = audio_cache.onset(self.key)
            self.sound_end = audio_cache.sound_end(self.key)
            if self.opus and self.complete:
                self.chunks = SimpleQueue()
                self.chunks.put(b'')

    async def close(self) -> None:
        if not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.complete:
            self.chunks = SimpleQueue()
            self.chunks.put(b'')
        self.on_encoded = None
        self.trace.edge.on_wait = None


class CachedOpusAudio(discord.AudioSource):
    """패킷 길이(2바이트)와 Opus 데이터를 차례대로 읽습니다."""

    def __init__(self, data: bytes):
        self.data = data
        self.offset = 0
        self.finished = False
        self.clock = None
        self.first_packet = self.last_packet = None

    def is_opus(self) -> bool:
        return True

    def read(self) -> bytes:
        if self.offset == len(self.data):
            self.finished = True
            return b''
        self.last_packet = self.clock.tick() if self.clock else perf_counter()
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
        self.clock = None
        self.first_packet = self.last_packet = None
        self.recording = bytearray() if speech.key else None
        self.finished = False
        self._cleanup_lock = Lock()
        self._closed = Event()
        self._chunks = speech.chunks
        self._packets = Queue(maxsize=128)
        self._reader = None
        self._slow = False
        self._sent = 0
        self._eof = False
        self._limit = None
        self._produced = 0
        self._encoded = False
        self._read_error = None
        self._speech = speech
        self.exit_code = None
        self._short = speech.complete and 0 < speech.size <= SHORT_CLIP_BYTES
        speech.trace.trim_tail = self._short
        filters = LEADING_SILENCE_FILTER
        if self._short:
            filters += ',' + TRAILING_SILENCE_FILTER + ',asetnsamples=n=576:p=0'
        self._metadata = None
        self.onset = None
        if speech.trace.play_start is not None:
            try:
                self._metadata = tempfile.TemporaryFile()
            except OSError:
                pass  # 진단용 파일을 만들 수 없어도 재생합니다.
            else:
                filters += ',' + ONSET_FILTER
        try:
            self._start_encoder(speech, executable, filters)
            speech.trace.ffmpeg_pid = self._process.pid
        except BaseException:
            if self._metadata:
                self._metadata.close()
            raise

    def _start_encoder(self, speech, executable, filters):
        super().__init__(
            speech.chunks, pipe=True, executable=executable, bitrate=64,
            stderr=self._metadata,
            before_options=(
                ("-stats_period 300 -progress pipe:2 " if self._metadata else "")
                + "-filter_threads 1 -f mp3 -probesize 512 -analyzeduration 1 -threads 1"
            ),
            options=(
                f"-af {shlex.quote(filters)} "
                "-threads 1 -compression_level 3 -page_duration 20000 -flush_packets 1"
            ),
        )

    def _pipe_writer(self, chunks: SimpleQueue[bytes]) -> None:
        # discord.py 2.7.1의 기본 writer는 작은 조각을 stdin에 버퍼링합니다.
        stdin = self._stdin
        if not stdin:
            return
        try:
            with stdin:
                # 첫 조각은 즉시 전달하고, 앞서 받은 데이터만 60ms 분량씩 나눕니다.
                # 다음 전송 시각은 절대 시각으로 계산해 반복 대기의 오차를 누적하지 않습니다.
                due = perf_counter()
                # 역순 필터는 EOF가 필요합니다. 완성된 짧은 입력은 대기 없이 보냅니다.
                remaining = SHORT_CLIP_BYTES if self._short else INITIAL_BYTES
                sent = 0
                speech = getattr(self, "_speech", None)
                while data := chunks.get():
                    view = memoryview(data)
                    while view:
                        if self._closed.is_set():
                            return
                        if not remaining:
                            due += BATCH_INTERVAL
                            delay = due - perf_counter()
                            if delay > 0 and self._closed.wait(delay):
                                return
                            # 긴 문장도 마지막 1.5초만 미리 처리합니다. 재생 여유가 있고
                            # CPU 제한이나 지연이 관측되면 다음 묶음의 크기를 줄입니다.
                            if (speech and speech.complete and sent >= INITIAL_BYTES + 2 * BATCH_BYTES
                                    and (speech.size <= SHORT_CLIP_BYTES
                                         or speech.size - sent <= SHORT_CLIP_BYTES // 2)):
                                due = max(due, perf_counter())
                                if getattr(self, '_slow', False):
                                    remaining = 2 * BATCH_BYTES
                                elif speech.size > SHORT_CLIP_BYTES:
                                    remaining = 3 * BATCH_BYTES
                                else:
                                    remaining = SHORT_BATCH_BYTES
                            else:
                                remaining = BATCH_BYTES
                        size = min(remaining, len(view))
                        stdin.write(view[:size])
                        stdin.flush()
                        sent += size
                        remaining -= size
                        view = view[size:]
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
            self._closed.set()
            self._chunks.put(b'')
            process = self._process
            super().cleanup()
            writer = getattr(self, '_pipe_writer_thread', None)
            if writer and writer.is_alive():
                writer.join(timeout=.25)
                if writer.is_alive():
                    logger.warning("FFmpeg 입력 스레드 종료 지연")
            if self._reader and self._reader.is_alive():
                self._reader.join(timeout=.5)
                if self._reader.is_alive():
                    logger.warning("FFmpeg 출력 스레드 종료 지연")
            if self._metadata:
                self._metadata.close()
            self._packets = Queue(maxsize=1)
            self._chunks = SimpleQueue()
            if process.poll() is not None:
                process.stdout.close()

    def _put(self, packet):
        while not self._closed.is_set():
            try:
                self._packets.put(packet, timeout=.05)
                return
            except Full:
                continue

    def _pump(self):
        """재생과 독립적으로 출력을 읽습니다. 긴 입력은 writer의 속도 제한을 따릅니다."""
        count = 0
        try:
            while not self._closed.is_set():
                packet = super().read()
                if not packet:
                    break
                if not packet.startswith((b'OpusHead', b'OpusTags')):
                    count += 1
                    self._put(packet)
            if self._closed.is_set() or self._stopped:
                return
            self.exit_code = self._process.wait(timeout=.5)
            if self.exit_code or self._current_error:
                logger.warning("FFmpeg %s code=%s",
                               "신호 종료" if self.exit_code < 0 else "변환 실패", self.exit_code)
                return
            speech = self._speech
            if speech.on_encoded:
                speech.on_encoded()
            if self._metadata:
                try:
                    self._metadata.seek(0)
                    lines = self._metadata.read(METADATA_LIMIT)
                    self.onset = first_sound(b'\n'.join(
                        line.replace(b'.1=', b'=') for line in lines.splitlines() if b'.1=' in line
                    ))
                    if speech.complete:
                        speech.sound_end = last_sound(lines, count)
                        if speech.sound_end is not None and not self._short:
                            keep = math.ceil((speech.sound_end + .180) / .020)
                            if keep < count:
                                self._limit = keep
                                speech.trace.trim_tail = True
                                self._produced = count
                except (OSError, ValueError):
                    pass
            self._encoded = True
        except Exception as error:
            if not self._closed.is_set():
                self._read_error = error
        finally:
            self._put(b'')

    def read(self) -> bytes:
        if self._eof or self._closed.is_set():
            return b''
        if self._reader is None:
            self._reader = Thread(target=self._pump, daemon=True, name='tts-opus-reader')
            self._reader.start()
        read_start = perf_counter()
        while not self._closed.is_set():
            try:
                packet = self._packets.get(timeout=.25)
                break
            except Empty:
                continue
        else:
            return b''
        if not packet and self._read_error:
            self._eof = True
            raise self._read_error
        if self._encoded and self._limit is not None and self._sent >= self._limit:
            packet = b''
        if not packet:
            self._eof = True
            self.finished = self._encoded and not self._closed.is_set()
            if self.finished and self._limit is not None:
                self._speech.trace.trim_ms = (self._produced - self._sent) * 20
                # 수신이 늦어 일부 무음이 이미 재생됐더라도 캐시에는 필요한 패킷만 남깁니다.
                if self.recording and self._sent > self._limit:
                    pos = 0
                    for _ in range(self._limit):
                        pos += 2 + int.from_bytes(self.recording[pos:pos + 2])
                    del self.recording[pos:]
        else:
            self._sent += 1
            ready = perf_counter()
            self.last_packet = self.clock.tick(ready - read_start) if self.clock else ready
            if self.first_packet is None:
                self.first_packet = self.last_packet
            elif self.clock:
                trace = self._speech.trace
                trace.read_wait = max(trace.read_wait, ready - read_start)
                if self.clock.late or trace.throttled:
                    self._slow = self._packets.qsize() >= 6
            if self.recording is not None:
                if len(self.recording) + 2 + len(packet) > MAX_CLIP_BYTES:
                    self.recording = None
                    self._speech.trace.opus_oversize = True
                else:
                    self.recording.extend(len(packet).to_bytes(2))
                    self.recording.extend(packet)
        return packet

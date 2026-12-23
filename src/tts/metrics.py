"""본문·사용자 식별자를 제외한 건별 재생 정보와 제한된 집계값을 기록합니다."""
import asyncio
from dataclasses import dataclass
from collections import deque
from math import ceil
from pathlib import Path
import logging
import time

try:
    import resource
except ImportError:  # Windows
    resource = None

logger = logging.getLogger(__name__)


def memory_usage(peak=False) -> int | None:
    # Linux cgroup 사용량에는 FFmpeg와 파일 캐시도 포함됩니다.
    names = ('memory.peak', 'memory/memory.max_usage_in_bytes') if peak else (
        'memory.current', 'memory/memory.usage_in_bytes')
    for name in names:
        path = '/sys/fs/cgroup/' + name
        try:
            return int(Path(path).read_text())
        except (OSError, ValueError):
            continue
    return None


def mib(value):
    return f'{value / 2**20:.1f} MiB' if value is not None else 'N/A'


def throttled_count() -> str:
    for folder in ('', 'cpu', 'cpu,cpuacct', 'cpuacct,cpu'):
        try:
            lines = (Path('/sys/fs/cgroup') / folder / 'cpu.stat').read_text().splitlines()
            for row in lines:
                key, value = row.split()
                if key == 'nr_throttled' and value.isdigit():
                    return value
        except (OSError, ValueError):
            continue
    return 'N/A'


def cpu_time():
    """프로세스 전체 CPU 시간입니다. 지원되는 환경에서는 종료된 자식도 포함합니다."""
    seconds = time.process_time()
    if resource:
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        seconds += children.ru_utime + children.ru_stime
    return seconds


def peak_rss():
    try:
        for line in Path('/proc/self/status').read_text().splitlines():
            if line.startswith('VmHWM:'):
                return f'{int(line.split()[1]) / 1024:.1f} MiB'
    except (OSError, ValueError, IndexError):
        pass
    return 'N/A'


def ms(value):
    return '-' if value is None else str(round(value * 1000))


@dataclass
class PlaybackTrace:
    mode: str = '일반'
    trim_tail: bool = False
    join: float = 0.0
    previous: float = 0.0
    slot: float = 0.0
    finish_wait: float = 0.0
    lag: float = 0.0
    request: float | None = None
    memory_sample: int = 0
    cpu_start: float | None = None
    play_start: float | None = None

    def monitor(self):
        """재생 중 100ms 타이머가 늦게 실행된 정도를 측정합니다."""
        loop = asyncio.get_running_loop()
        self.play_start = time.perf_counter()
        self.cpu_start = cpu_time()
        self._sample_at = loop.time()
        self._loop = loop
        self._next = loop.time() + 0.1
        self._timer = loop.call_at(self._next, self._tick)

    def _tick(self):
        now = self._loop.time()
        self.lag = max(self.lag, now - self._next)
        if now >= self._sample_at:
            self.memory_sample = max(self.memory_sample, memory_usage() or 0)
            self._sample_at = now + 1
        self._next = now + 0.1
        self._timer = self._loop.call_at(self._next, self._tick)

    def stop(self):
        self._timer.cancel()
        self.lag = max(self.lag, self._loop.time() - self._next)


def sound_delay(speech, clock):
    # FFmpeg의 PCM 감지 위치에 libopus의 48kHz 기본 선행 지연 312샘플을 더합니다.
    if speech.onset is None or clock is None:
        return None
    position = speech.onset + 312 / 48000
    index = int(position / 0.020)
    if index >= len(clock.start_times):
        return None
    return clock.start_times[index] - speech.received + position - index * 0.020


def log_item(sequence, speech, first_packet, clock):
    trace = speech.trace
    first = speech.first_audio
    request = trace.request
    cpu = cpu_time() - trace.cpu_start if trace.cpu_start is not None else None
    elapsed = time.perf_counter() - trace.play_start if trace.play_start is not None else None
    usage = f'{ms(cpu)}ms({100 * cpu / elapsed:.1f}%)' if elapsed else '-'
    cache = 'Opus' if speech.opus is not None else 'MP3' if speech.cache_hit else '없음'
    logger.info(
        'TTS #%d %s %s 캐시=%s 끝무음검사=%s (ms) 합성전=%s 요청전=%s Edge첫수신=%s 버퍼=%s 짧은말대기=%s '
        '입장=%s 앞문장잔여=%s FFmpeg대기=%s 인코딩=%s 첫패킷=%s 발음추정=%s '
        '재생구간=%s 지연횟수=%d 첫지연위치=%s 최대간격=%s 최대위치=%s 루프지연=%s CPU=%s',
        sequence, trace.mode, '성공' if first_packet is not None else '실패', cache,
        '적용' if trace.trim_tail else '생략',
        ms(speech.started - speech.received), ms(request - speech.started if request else None),
        ms(first - request if first and request else None),
        ms(speech.ready_at - first if first and speech.ready_at else None),
        ms(trace.finish_wait), ms(trace.join), ms(trace.previous), ms(trace.slot),
        ms(first_packet - speech.encoder_started if first_packet and speech.encoder_started else None),
        ms(first_packet - speech.received if first_packet else None),
        ms(sound_delay(speech, clock) if first_packet else None),
        ms(elapsed), clock.late if clock else 0, ms(clock.first_late if clock else None),
        ms(clock.max_gap if clock else None),
        ms(clock.worst_at if clock else None), ms(trace.lag), usage,
    )


def mean_ms(values) -> str:
    return f'{1000 * sum(values) / len(values):.0f}' if values else 'N/A'


class PlaybackMetrics:
    def __init__(self):
        self.total = self.hits = self.opus = self.failed = 0
        self.late = 0
        self.max_gap = 0.0
        self.wait = deque(maxlen=128)
        self.generation = deque(maxlen=128)
        self.encoding = deque(maxlen=128)
        self.total_delay = deque(maxlen=128)
        self.by_mode = {name: deque(maxlen=128) for name in ('입장', '일반', '연속')}
        self.memory_peak = 0
        self.last = 0.0
        self.previous_throttled = None

    def observe(self, speech, first_packet: float | None, clock=None) -> None:
        if clock is not None:
            self.late += clock.late
            self.max_gap = max(self.max_gap, clock.max_gap)
        self.total += 1
        if isinstance(speech.trace, PlaybackTrace):
            log_item(self.total, speech, first_packet, clock)
            self.memory_peak = max(self.memory_peak, speech.trace.memory_sample)
        current = memory_usage()
        if current is not None:
            self.memory_peak = max(self.memory_peak, current)
        self.hits += int(speech.cache_hit)
        self.opus += int(speech.opus is not None)
        if first_packet is None or not speech.complete:
            self.failed += 1
        else:
            self.wait.append(speech.started - speech.received)
            self.total_delay.append(first_packet - speech.received)
            self.by_mode[speech.trace.mode].append(first_packet - speech.received)
            if speech.first_audio is not None:
                self.generation.append(speech.first_audio - speech.started)
            if speech.encoder_started is not None:
                self.encoding.append(first_packet - speech.encoder_started)
        now = time.monotonic()
        if now - self.last >= 60 or self.total == 1:
            self.last = now
            samples = sorted(self.total_delay)
            p95 = f'{1000 * samples[ceil(0.95 * len(samples)) - 1]:.0f}' if samples else 'N/A'
            throttled = throttled_count()
            delta = 'N/A'
            if throttled.isdigit():
                if self.previous_throttled is not None:
                    delta = str(max(0, int(throttled) - self.previous_throttled))
                self.previous_throttled = int(throttled)
            peak = mib(memory_usage(peak=True))
            if peak == 'N/A' and self.memory_peak:
                peak = f'표본 {mib(self.memory_peak)}'
            logger.info(
                'TTS 누적 %d건, 실패 %d건 (%.1f%%), 캐시 %.1f%% (MP3 %d건, Opus %d건), '
                '최근 평균(ms) 대기 %s, 합성 첫 수신(제한 대기 포함) %s, 인코딩 첫 패킷 %s, '
                '패킷 지연(60ms 초과) 누적 %d건, 최대 간격 %.1fms, '
                '메시지 수신부터 첫 패킷까지 %s (p95 %s), 유형별 평균(ms) %s, '
                'cgroup 메모리 %s (최대 %s), Python 최대 RSS %s, CPU 제한 누적 %s (직전 기록 이후 %s)',
                self.total, self.failed, self.failed * 100 / self.total, self.hits * 100 / self.total,
                self.hits - self.opus, self.opus, mean_ms(self.wait), mean_ms(self.generation),
                mean_ms(self.encoding), self.late, self.max_gap * 1000, mean_ms(samples), p95,
                ' '.join(f'{name} {mean_ms(values)}({len(values)}건)' for name, values in self.by_mode.items()),
                mib(current), peak, peak_rss(), throttled, delta,
            )


metrics = PlaybackMetrics()

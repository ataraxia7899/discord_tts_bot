"""본문·사용자 식별자를 제외한 건별 재생 정보와 제한된 집계값을 기록합니다."""
import asyncio
from dataclasses import dataclass, field
from collections import Counter, deque
from statistics import median
from math import ceil
from pathlib import Path
import logging
import time

from .edge_tts_engine import EdgeTiming
from .audio_cache import audio_cache
from .resources import (Memory, counters, cpu_counters, cpu_info, disk_usage, limit_bytes,
                        mib, peak_rss, resource, rss)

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


def throttled_count() -> str:
    return cpu_info()[1]


def cpu_time():
    """프로세스 전체 CPU 시간입니다. 지원되는 환경에서는 종료된 자식도 포함합니다."""
    seconds = time.process_time()
    if resource:
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        seconds += children.ru_utime + children.ru_stime
    return seconds


def ms(value):
    return '-' if value is None else str(round(value * 1000))


@dataclass
class PlaybackTrace:
    mode: str = '일반'
    trim_tail: bool = False
    trim_ms: int = 0
    read_wait: float = 0.0
    throttled: int | None = None
    ffmpeg_pid: int | None = None
    peak_rss_pair: tuple = (None, None)
    prior_sound: float | None = None
    prior_packet: float | None = None
    sound_at: float | None = None
    packet_end: float | None = None
    opus_oversize: bool = False
    join: float = 0.0
    previous: float = 0.0
    slot: float = 0.0
    lag: float = 0.0
    request: float | None = None
    edge: EdgeTiming = field(default_factory=EdgeTiming)
    memory_before: int | None = None
    memory_sample: int = 0
    memory_parts: Memory | None = None
    cpu_start: float | None = None
    play_start: float | None = None

    def monitor(self):
        """재생 중 100ms 타이머가 늦게 실행된 정도를 측정합니다."""
        loop = asyncio.get_running_loop()
        self.memory_before = memory_usage()
        self.play_start = time.perf_counter()
        self.cpu_start = cpu_time()
        self._cpu_count = cpu_counters().get('nr_throttled')
        self._sample_at = loop.time()
        self._loop = loop
        self._next = loop.time() + 0.1
        self._timer = loop.call_at(self._next, self._tick)

    def _tick(self):
        now = self._loop.time()
        self.lag = max(self.lag, now - self._next)
        if now >= self._sample_at:
            self._check_cpu()
            usage = memory_usage() or 0
            if usage > self.memory_sample:
                self.memory_sample = usage
                if usage > metrics.memory_peak:
                    self.memory_parts = Memory.sample(usage)
                    self.peak_rss_pair = (rss('self'), rss(self.ffmpeg_pid) if self.ffmpeg_pid else None)
            self._sample_at = now + 1
        self._next = now + 0.1
        self._timer = self._loop.call_at(self._next, self._tick)

    def _check_cpu(self):
        if self._cpu_count is not None:
            count = cpu_counters().get('nr_throttled')
            if count is not None:
                self.throttled = max(0, count - self._cpu_count)

    def stop(self):
        self._timer.cancel()
        self._check_cpu()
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
    edge = trace.edge
    delay = first_packet - speech.received if first_packet is not None else None
    onset = sound_delay(speech, clock) if delay is not None else None
    gaps = ''
    if trace.mode == '연속' and first_packet is not None and trace.prior_packet:
        gap = first_packet - trace.prior_packet
        sound_gap = speech.received + onset - trace.prior_sound if onset and trace.prior_sound else None
        gaps = f' 패킷사이={ms(gap)} 발음사이={ms(sound_gap)}'
    extra = f" 끝단축={trace.trim_ms}{gaps}" if trace.trim_ms or gaps else ''
    if (delay is not None and delay < 1.5 and not edge.errors and not edge.cooldown
            and trace.lag < .06 and clock and not clock.late and edge.recovery is None):
        log = logger.debug if cache == 'Opus' and delay < .1 and not gaps else logger.info
        log("TTS #%d %s 성공 캐시=%s 첫패킷=%s 발음추정=%s Edge첫수신=%s CPU=%s%s",
            sequence, trace.mode, cache, ms(delay), ms(onset),
            ms(first - request if first and request else None), usage, extra)
        return
    extra += (f" 출력대기최대={ms(trace.read_wait)}"
              f" 구간CPU제한={trace.throttled if trace.throttled is not None else 'N/A'}")
    logger.info(
        'TTS #%d %s %s 캐시=%s 끝무음검사=%s (ms) 합성전=%s 요청전=%s Edge첫수신=%s 버퍼=%s '
        '입장=%s 앞문장잔여=%s FFmpeg대기=%s 인코딩=%s 첫패킷=%s 발음추정=%s '
        '재생구간=%s 지연횟수=%d 첫지연위치=%s 최대간격=%s 최대위치=%s 루프지연=%s CPU=%s '
        '초기300ms지연=%d 초기최대간격=%s 시도=%d 오류=%s 재시도대기=%s 공통대기=%s '
        'DNS=%s 연결(DNS포함)=%s 연결후첫수신=%s '
        '합성슬롯=%s 실패단계=%s 복구=%s 중단시점=%s 수신바이트=%d%s',
        sequence, trace.mode, '성공' if first_packet is not None else '실패', cache,
        '적용' if trace.trim_tail else '생략',
        ms(speech.started - speech.received), ms(request - speech.started if request else None),
        ms(first - request if first and request else None),
        ms(speech.ready_at - first if first and speech.ready_at else None),
        ms(trace.join), ms(trace.previous), ms(trace.slot),
        ms(first_packet - speech.encoder_started if first_packet and speech.encoder_started else None),
        ms(first_packet - speech.received if first_packet else None),
        ms(onset),
        ms(elapsed), clock.late if clock else 0, ms(clock.first_late if clock else None),
        ms(clock.max_gap if clock else None),
        ms(clock.worst_at if clock else None), ms(trace.lag), usage, clock.early_late if clock else 0,
        ms(clock.early_gap if clock else None), edge.attempts, ','.join(edge.errors) or '-',
        ms(edge.backoff), ms(edge.cooldown), ms(edge.dns), ms(edge.connect),
        ms(first - edge.connected_at if first and edge.connected_at else None),
        ms(edge.slot_wait), edge.failure_phase or '-', ms(edge.recovery), ms(edge.interrupted_at),
        edge.received_bytes, extra,
    )


def mean_ms(values) -> str:
    return f'{1000 * sum(values) / len(values):.0f}' if values else 'N/A'


def distribution(values):
    if not values:
        return 'N/A'
    samples = sorted(values)
    return '/'.join((mean_ms(samples), ms(median(samples)), ms(samples[ceil(.95 * len(samples)) - 1]),
                     ms(samples[-1])))


class PlaybackMetrics:
    def __init__(self):
        self.total = self.hits = self.opus = self.failed = 0
        self.late = self.early_late = self.wait_late = self.intervals = 0
        self.uncached = deque(maxlen=128)
        self.peak_rss_pair = (None, None)
        self.previous_disk = None
        self.memory_history = deque(maxlen=60)
        self.errors = Counter()
        self.retries = self.recovered = 0
        self.onsets = deque(maxlen=128)
        self.normal = deque(maxlen=128)
        self.retried = deque(maxlen=128)
        self.peak_parts = Memory(None, None, None)
        self.baseline = None
        self.by_voice = {}
        self.by_request = {}
        self.last_stop = self.last_cpu = self.idle_cpu = None
        self.pressure_baseline = None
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
            self.intervals += max(0, clock.count - 1)
            self.wait_late += clock.wait_late
            self.late += clock.late
            self.early_late += clock.early_late
            self.max_gap = max(self.max_gap, clock.max_gap)
        self.total += 1
        edge = speech.trace.edge if isinstance(speech.trace, PlaybackTrace) else EdgeTiming()
        self.retries += max(0, edge.attempts - 1)
        self.errors.update(edge.errors)
        trace = speech.trace
        if isinstance(trace, PlaybackTrace):
            if trace.play_start and trace.cpu_start is not None:
                if self.last_stop and trace.play_start - self.last_stop >= 1:
                    self.idle_cpu = 100 * (trace.cpu_start - self.last_cpu) / (trace.play_start - self.last_stop)
                self.last_stop, self.last_cpu = time.perf_counter(), cpu_time()
            if trace.request and speech.first_audio:
                latency = speech.first_audio - trace.request
                voice = getattr(speech, 'voice', None)
                if isinstance(voice, str) and voice.startswith('ko-KR-') and voice.isascii() and len(voice) < 64:
                    if voice in self.by_voice or len(self.by_voice) < 16:
                        self.by_voice.setdefault(voice, deque(maxlen=64)).append(latency)
                if edge.mode:
                    self.by_request.setdefault(edge.mode, deque(maxlen=64)).append(latency)
            log_item(self.total, speech, first_packet, clock)
            if speech.trace.opus_oversize:
                audio_cache.stats["opus_oversize"] += 1
            if speech.trace.memory_sample > self.memory_peak:
                self.peak_parts = speech.trace.memory_parts or Memory(None, None, None)
                self.memory_peak = speech.trace.memory_sample
                self.peak_rss_pair = trace.peak_rss_pair
        current = memory_usage()
        if current is not None and current > self.memory_peak:
            self.memory_peak = current
            self.peak_parts = Memory.sample(current)
            self.peak_rss_pair = (rss("self"), None)
        self.hits += int(speech.cache_hit)
        self.opus += int(speech.opus is not None)
        if first_packet is None or not speech.complete:
            self.failed += 1
        else:
            if edge.attempts > 1:
                self.recovered += 1
                self.retried.append(first_packet - speech.received)
            elif not speech.cache_hit:
                self.normal.append(first_packet - speech.received)
            if clock and isinstance(speech.trace, PlaybackTrace):
                onset = sound_delay(speech, clock)
                if onset is not None:
                    self.onsets.append(onset)
            self.wait.append(speech.started - speech.received)
            self.total_delay.append(first_packet - speech.received)
            self.by_mode[speech.trace.mode].append(first_packet - speech.received)
            if speech.trace.mode == '일반' and not speech.cache_hit:
                self.uncached.append(first_packet - speech.received)
            if speech.first_audio is not None:
                self.generation.append(speech.first_audio - speech.started)
            if speech.encoder_started is not None:
                self.encoding.append(first_packet - speech.encoder_started)
        now = time.monotonic()
        if now - self.last >= 60 or self.total == 1:
            self.last = now
            samples = sorted(self.total_delay)
            p95 = f'{1000 * samples[ceil(0.95 * len(samples)) - 1]:.0f}' if samples else 'N/A'
            cpu_limit, throttled, throttle_time = cpu_info()
            limit = limit_bytes()
            memory = Memory.sample(current)
            if self.baseline is None:
                self.baseline = current
            trend = current - self.baseline if current is not None else None
            before = audio_cache.disk_bytes()
            pressure = memory.pressure(limit)
            if limit and current is not None and memory.working is None and current >= .90 * limit:
                pressure = True
            if current is not None:
                self.memory_history.append((now, current))
            trend_window = 'N/A'
            if len(self.memory_history) > 1:
                t0, initial = self.memory_history[0]
                t1, latest = self.memory_history[-1]
                trend_window = f'{mib(latest - initial)}/{(t1 - t0)/60:.0f}분'
            disk = disk_usage()
            disk_delta = None
            if disk:
                if self.previous_disk is not None:
                    disk_delta = disk.used - self.previous_disk
                self.previous_disk = disk.used
            audio_cache.maintain(pressure)
            change = memory.working - self.pressure_baseline if (
                self.pressure_baseline is not None and memory.working is not None) else None
            self.pressure_baseline = memory.working if pressure else None
            start = trace.memory_before if isinstance(trace, PlaybackTrace) else None
            logger.info(
                'Edge평균(ms) 음성=%s 요청=%s 재생전=%s 재생후=%s 대기구간CPU=%s '
                '캐시디스크=%s→%s 직전축소후작업량변화=%s',
                {k: mean_ms(v) for k, v in self.by_voice.items()},
                {k: mean_ms(v) for k, v in self.by_request.items()},
                mib(start), mib(current), f'{self.idle_cpu:.1f}%' if self.idle_cpu is not None else 'N/A',
                mib(before), mib(audio_cache.disk_bytes()), mib(change))
            logger.info(
                '캐시제외일반 평균(ms)=%s(%d건) 지연비율=%.2f%%(%d/%d) 출력대기40ms이상동반=%d '
                '메모리추이=%s 최대표본동시RSS Python=%s FFmpeg=%s 파일시스템 사용=%s 전체=%s 증감=%s',
                mean_ms(self.uncached), len(self.uncached), 100 * self.late / max(1, self.intervals),
                self.late, self.intervals, self.wait_late, trend_window, *map(mib, self.peak_rss_pair),
                mib(disk.used if disk else None), mib(disk.total if disk else None), mib(disk_delta))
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

            logger.info(
                '최근 평균/중앙/p95/최대(ms) 발음추정=%s 최초성공=%s 재시도후첫패킷=%s '
                '누적 재시도=%d 복구=%d 오류=%s 초기300ms지연=%d 이후=%d 캐시통계=%s',
                distribution(self.onsets), distribution(self.normal), distribution(self.retried),
                self.retries, self.recovered, dict(self.errors), self.early_late,
                self.late - self.early_late, dict(audio_cache.stats))
            logger.info(
                '메모리 한도=%s 시작대비=%s 현재작업량추정=%s 최대표본시 익명=%s 파일=%s 작업량추정=%s '
                '자식최대RSS=%s OOM종료=%s CPU운영기준=25%% 호스트CPU한도=%s 제한누적시간=%s',
                mib(limit), mib(trend), mib(memory.working), mib(self.peak_parts.anon),
                mib(self.peak_parts.file), mib(self.peak_parts.working), peak_rss(child=True),
                counters('memory.events', 'memory/memory.oom_control').get('oom_kill', 'N/A'),
                cpu_limit, throttle_time)


metrics = PlaybackMetrics()

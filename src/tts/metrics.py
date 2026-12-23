"""콘솔에 집계값만 남기며 문장과 사용자 정보는 저장하지 않습니다."""
from collections import deque
from math import ceil
from pathlib import Path
import logging
import time

logger = logging.getLogger(__name__)


def memory_usage(peak=False) -> str:
    # Linux cgroup 사용량에는 FFmpeg와 파일 캐시도 포함됩니다.
    names = ('memory.peak', 'memory/memory.max_usage_in_bytes') if peak else (
        'memory.current', 'memory/memory.usage_in_bytes')
    for name in names:
        path = '/sys/fs/cgroup/' + name
        try:
            return f'{int(Path(path).read_text()) / 2**20:.1f} MiB'
        except (OSError, ValueError):
            continue
    return 'N/A'


def throttled_count() -> str:
    try:
        rows = Path('/sys/fs/cgroup/cpu.stat').read_text().splitlines()
        return dict(row.split() for row in rows).get('nr_throttled', 'N/A')
    except (OSError, ValueError):
        return 'N/A'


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
        self.last = 0.0
        self.previous_throttled = None

    def observe(self, speech, first_packet: float | None, clock=None) -> None:
        if clock is not None:
            self.late += clock.late
            self.max_gap = max(self.max_gap, clock.max_gap)
        self.total += 1
        self.hits += int(speech.cache_hit)
        self.opus += int(speech.opus is not None)
        if first_packet is None or not speech.complete:
            self.failed += 1
        else:
            self.wait.append(speech.started - speech.received)
            self.total_delay.append(first_packet - speech.received)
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
            logger.info(
                'TTS 누적 %d건, 실패 %d건 (%.1f%%), 캐시 %.1f%% (MP3 %d건, Opus %d건), '
                '최근 평균(ms) 대기 %s, 합성 첫 수신(제한 대기 포함) %s, 인코딩 첫 패킷 %s, '
                '패킷 지연(60ms 초과) 누적 %d건, 최대 간격 %.1fms, '
                '메시지 수신부터 첫 패킷까지 %s (p95 %s), cgroup 메모리 %s (최대 %s), CPU 제한 누적 %s (직전 기록 이후 %s)',
                self.total, self.failed, self.failed * 100 / self.total, self.hits * 100 / self.total,
                self.hits - self.opus, self.opus, mean_ms(self.wait), mean_ms(self.generation),
                mean_ms(self.encoding), self.late, self.max_gap * 1000, mean_ms(samples), p95,
                memory_usage(), memory_usage(peak=True), throttled, delta,
            )


metrics = PlaybackMetrics()

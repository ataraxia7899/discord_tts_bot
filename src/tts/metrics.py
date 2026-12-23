"""콘솔에 집계값만 남기며 문장과 사용자 정보는 저장하지 않습니다."""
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


class PlaybackMetrics:
    def __init__(self):
        self.total = self.hits = self.opus = self.failed = 0
        self.delay = 0.0
        self.last = 0.0

    def observe(self, speech, first_packet: float | None) -> None:
        self.total += 1
        self.hits += int(speech.cache_hit)
        self.opus += int(speech.opus is not None)
        if first_packet is None or not speech.complete:
            self.failed += 1
        else:
            self.delay += first_packet - speech.started
        now = time.monotonic()
        if now - self.last >= 60 or self.total == 1:
            self.last = now
            logger.info(
                'TTS 누적 %d건, 실패 %d건 (%.1f%%), 캐시 %.1f%% (Opus %d건), '
                '생성 시작부터 첫 패킷까지 평균 %.0fms (대기 포함), 컨테이너 메모리 %s (최대 %s)',
                self.total, self.failed, self.failed * 100 / self.total, self.hits * 100 / self.total, self.opus,
                self.delay * 1000 / max(1, self.total - self.failed), memory_usage(), memory_usage(peak=True),
            )


metrics = PlaybackMetrics()

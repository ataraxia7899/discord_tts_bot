"""Linux cgroup 통계. 읽을 수 없는 항목은 추정하지 않습니다."""
from dataclasses import dataclass
from pathlib import Path
import sys

try:
    import resource
except ImportError:
    resource = None


def read(*names):
    for name in names:
        try:
            return (Path('/sys/fs/cgroup') / name).read_text().strip()
        except OSError:
            continue
    return ''


def counters(*names):
    return {parts[0]: int(parts[1]) for row in read(*names).splitlines()
            if len(parts := row.split()) == 2 and parts[1].isdigit()}


def limit_bytes():
    raw = read('memory.max', 'memory/memory.limit_in_bytes')
    return int(raw) if raw.isdigit() and 0 < int(raw) < 2**60 else None


def cpu_info():
    folders = ('', 'cpu/', 'cpu,cpuacct/', 'cpuacct,cpu/')
    fields = counters(*(f + 'cpu.stat' for f in folders))
    quota = read('cpu.max').split()
    if len(quota) != 2:
        quota = [read(*(f + 'cpu.cfs_' + key + '_us' for f in folders)) for key in ('quota', 'period')]
    limit = 'N/A'
    if all(v.isdigit() for v in quota) and int(quota[1]):
        limit = f'{100 * int(quota[0]) / int(quota[1]):.1f}%'
    us = fields.get('throttled_usec')
    if us is None and 'throttled_time' in fields:
        us = fields['throttled_time'] // 1000
    return limit, str(fields.get('nr_throttled', 'N/A')), 'N/A' if us is None else f'{us / 1000:.0f}ms'


def mib(value):
    return f'{value / 2**20:.1f} MiB' if value is not None else 'N/A'


def peak_rss(child=False):
    if not child:
        try:
            for line in Path('/proc/self/status').read_text().splitlines():
                if line.startswith('VmHWM:'):
                    return mib(int(line.split()[1]) * 1024)
        except (OSError, ValueError, IndexError):
            pass
    if resource:
        try:
            who = resource.RUSAGE_CHILDREN if child else resource.RUSAGE_SELF
            value = resource.getrusage(who).ru_maxrss
            if value:
                return mib(value if sys.platform == 'darwin' else value * 1024)
        except (AttributeError, OSError, ValueError):
            pass
    return 'N/A'


@dataclass(frozen=True)
class Memory:
    anon: int | None
    file: int | None
    working: int | None

    @classmethod
    def sample(cls, usage):
        fields = counters('memory.stat', 'memory/memory.stat')
        inactive = fields.get('total_inactive_file', fields.get('inactive_file'))
        working = usage - inactive if usage is not None and inactive is not None and usage >= inactive else None
        return cls(fields.get('anon', fields.get('total_rss', fields.get('rss'))),
                   fields.get('file', fields.get('total_cache', fields.get('cache'))), working)

    def pressure(self, limit):
        return bool(limit and self.working and self.working >= .85 * limit)

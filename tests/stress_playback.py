"""Linux Docker에서 네트워크 없이 실제 FFmpeg와 Opus 캐시를 반복 검사합니다."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from bot import TTSBot
from src.handlers.message_handler import FFMPEG_EXECUTABLE
from src.tts.audio_cache import audio_cache, MAX_ENTRIES
from src.tts.streaming import CachedOpusAudio, Speech, StreamingOpusAudio


def rss(pid='self'):
    try:
        status = Path(f'/proc/{pid}/status').read_text()
        return int(status.split('VmRSS:')[1].split()[0]) / 1024
    except (OSError, IndexError):
        return 0


def limits():
    root = Path('/sys/fs/cgroup')
    if (root / 'memory.max').exists():
        memory = (root / 'memory.max').read_text().strip()
        quota, period = (root / 'cpu.max').read_text().split()
        print('memory.max', memory, 'cpu.max', quota, period)
        return memory == str(128 * 1024**2) and quota != 'max' and int(quota) * 4 == int(period)
    return False


async def main():
    confirmed = limits()
    print('128MiB / 0.25 CPU confirmed:', confirmed)
    if '--require-plan' in sys.argv:
        assert confirmed, 'CPU 25%와 메모리 128MiB 제한이 필요합니다.'
    bot = TTSBot()
    mp3 = subprocess.check_output([
        FFMPEG_EXECUTABLE, '-loglevel', 'error', '-f', 'lavfi', '-i', 'sine=frequency=480:duration=0.6',
        '-ar', '24000', '-ac', '1', '-b:a', '48k', '-f', 'mp3', 'pipe:1',
    ], timeout=20)

    async def stream(text, receive):
        receive(mp3)

    engine = SimpleNamespace(stream=stream, rate='0', voice='test', pitch='0')
    peak = ff_peak = hits = 0
    try:
        for index in range(10000):
            # 처음 1,000건은 기존 비율 유지, 이후 최근 64개를 순환해 장기 재사용을 확인합니다.
            key = index // 4 if index < 1000 else 250 - MAX_ENTRIES + index % MAX_ENTRIES
            speech = Speech(10, engine, f'테스트 {key}')
            await speech.task
            hits += int(speech.opus is not None)
            source = (CachedOpusAudio(speech.opus) if speech.opus
                      else StreamingOpusAudio(speech, FFMPEG_EXECUTABLE))
            packets = []
            try:
                while packet := source.read():
                    packets.append(packet)
                    if not speech.opus and len(packets) % 6 == 1:
                        child = rss(source._process.pid)
                        ff_peak = max(ff_peak, child)
                        peak = max(peak, rss() + child)
                assert len(packets) >= 30
                if index < 1000 and index % 4 == 0:
                    assert source.finished and source.recording
                    expected = packets
                    audio_cache.put(speech.key, source.recording, opus=True, guild_id=10)
                else:
                    assert packets == expected
            finally:
                source.cleanup()
                await speech.close()
            if index in (3, 99, 499, 999, 4999, 9999):
                files = len(os.listdir('/proc/self/fd'))
                if index == 3:
                    initial = files
                print('played', index + 1, 'Python RSS MiB', round(rss(), 1), 'fds', files)
                assert files <= initial + 2
                if index == 999:
                    assert hits == 750
                    warm_rss = rss()
                if index > 999:
                    assert rss() <= warm_rss + 8, '반복 재생 중 RSS 증가'
        assert hits == 9750 and len(audio_cache._clips) <= MAX_ENTRIES
        print('cache hits', hits, 'sampled peak RSS MiB', round(peak, 1), 'FFmpeg', round(ff_peak, 1))
        for name in ('memory.peak', 'cpu.stat'):
            path = Path('/sys/fs/cgroup') / name
            if path.exists():
                print(name, path.read_text().strip())
    finally:
        await bot.close()


if __name__ == '__main__':
    asyncio.run(main())

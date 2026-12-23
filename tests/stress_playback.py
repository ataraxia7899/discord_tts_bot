"""Linux Docker에서 네트워크 없이 실제 FFmpeg와 Opus 캐시를 반복 검사합니다."""
import asyncio
import os
from pathlib import Path
import subprocess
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
    print('128MiB / 0.25 CPU confirmed:', limits())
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
        for index in range(1000):
            speech = Speech(10, engine, f'테스트 {index // 4}')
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
                if index % 4 == 0:
                    assert source.finished and source.recording
                    expected = packets
                    audio_cache.put(speech.key, source.recording, opus=True, guild_id=10)
                else:
                    assert packets == expected
            finally:
                source.cleanup()
                await speech.close()
            if index in (3, 99, 499, 999):
                files = len(os.listdir('/proc/self/fd'))
                if index == 3:
                    initial = files
                print('played', index + 1, 'Python RSS MiB', round(rss(), 1), 'fds', files)
                assert files <= initial + 2
        assert hits == 750 and len(audio_cache._clips) <= MAX_ENTRIES
        print('cache hits', hits, 'sampled peak RSS MiB', round(peak, 1), 'FFmpeg', round(ff_peak, 1))
        for name in ('memory.peak', 'cpu.stat'):
            path = Path('/sys/fs/cgroup') / name
            if path.exists():
                print(name, path.read_text().strip())
    finally:
        await bot.close()


if __name__ == '__main__':
    asyncio.run(main())

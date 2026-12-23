"""discord.py의 실제 AudioPlayer로 재생합니다. 네트워크 송신만 로컬에서 대체합니다."""
import asyncio
from hashlib import sha256
from math import ceil
from pathlib import Path
import resource
import subprocess
from time import perf_counter, process_time
from types import SimpleNamespace

import discord
from discord.player import OPUS_SILENCE

from bot import TTSBot
from src.handlers.message_handler import FFMPEG_EXECUTABLE, play_audio
from src.tts.streaming import Speech


class LocalVoice:
    is_playing = discord.VoiceClient.is_playing
    stop = discord.VoiceClient.stop
    source = discord.VoiceClient.source

    def __init__(self):
        self._player = None
        self.client = SimpleNamespace(loop=asyncio.get_running_loop())
        self.ws = self
        self.times = []
        self.thread = None
        self.digest = sha256()

    def play(self, source, *, after):
        discord.VoiceClient.play(self, source, after=after)
        self.thread = self._player

    def is_connected(self):
        return True

    async def speak(self, state):
        pass

    def send_audio_packet(self, data, *, encode):
        assert not encode
        if data != OPUS_SILENCE:
            self.times.append(perf_counter())
            self.digest.update(data)


def make_clip(seconds):
    return subprocess.check_output([
        FFMPEG_EXECUTABLE, '-loglevel', 'error', '-f', 'lavfi', '-i',
        f'anoisesrc=color=pink:amplitude=0.25:seed=42:sample_rate=24000:duration={seconds}',
        '-ar', '24000', '-ac', '1', '-b:a', '48k', '-f', 'mp3', 'pipe:1',
    ], timeout=30)


def child_cpu():
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


async def measure(seconds, mp3, expected=None):
    async def stream(text, receive):
        # 첫 조각 이후에도 수신 중인 상태에서 재생하도록 입력을 나눕니다.
        for offset in range(0, len(mp3), 3072):
            if offset:
                await asyncio.sleep(0.04)
            receive(mp3[offset:offset + 3072])

    engine = SimpleNamespace(stream=stream, rate='0', pitch='0', voice='test')
    voice = LocalVoice()
    cpu, python = child_cpu(), process_time()
    speech = Speech(1, engine, f'속도 시험 {seconds}')
    try:
        await asyncio.wait_for(speech.ready.wait(), 5)
        assert (speech.opus is not None) == (expected is not None)
        ok = await asyncio.wait_for(play_audio(voice, speech), seconds + 15)
    finally:
        await speech.close()
        if voice.thread:
            await asyncio.to_thread(voice.thread.join, 3)
            assert not voice.thread.is_alive()
    times = voice.times
    assert len(times) > 2
    gaps = [(end - start) * 1000 for start, end in zip(times, times[1:])]
    p95 = sorted(gaps)[ceil(len(gaps) * 0.95) - 1]
    elapsed = times[-1] - times[0]
    print(f'paced seconds={seconds} cached={expected is not None} ok={ok} packets={len(times)} '
          f'first_ms={(times[0] - speech.started) * 1000:.1f} elapsed_s={elapsed:.3f} '
          f'p95_gap_ms={p95:.2f} max_gap_ms={max(gaps):.2f} gaps_over_40ms={sum(x > 40 for x in gaps)} '
          f'ffmpeg_cpu_ms={(child_cpu() - cpu) * 1000:.1f} python_cpu_ms={(process_time() - python) * 1000:.1f}',
          flush=True)
    result = len(times), voice.digest.digest()
    if expected:
        assert result == expected, '캐시 재생 패킷 불일치'
    assert ok and seconds * 50 <= len(times) <= seconds * 50 + 6, '재생이 끝까지 진행되지 않았습니다.'
    assert abs(elapsed - seconds) < 1, '실시간 재생 간격 이탈'
    return result


async def main():
    bot = TTSBot()
    try:
        root = Path('/sys/fs/cgroup')
        for name in ('memory.max', 'cpu.max'):
            if (root / name).exists():
                print(name, (root / name).read_text().strip())
        for seconds in (5, 15, 30, 60):
            clip = make_clip(seconds)
            result = await measure(seconds, clip)
            if seconds == 5:
                await measure(seconds, clip, result)
    finally:
        await bot.close()


if __name__ == '__main__':
    asyncio.run(main())

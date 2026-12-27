"""discord.py의 실제 AudioPlayer로 재생합니다. 네트워크 송신만 로컬에서 대체합니다."""
import asyncio
from hashlib import sha256
from math import ceil
from pathlib import Path
import resource
import subprocess
import sys
from time import perf_counter, process_time
from types import SimpleNamespace
from unittest.mock import patch

import discord
from discord.player import OPUS_SILENCE

from bot import TTSBot
from src.handlers import message_handler as handler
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


async def measure(seconds, mp3, expected=None, *, delay=None, initial=3072, engine=None):
    async def stream(text, receive):
        if delay is not None:
            receive(mp3[:initial])
            await asyncio.sleep(delay)
            receive(mp3[initial:])
            return
        # 첫 조각 이후에도 수신 중인 상태에서 재생하도록 입력을 나눕니다.
        for offset in range(0, len(mp3), 3072):
            if offset:
                await asyncio.sleep(0.04)
            receive(mp3[offset:offset + 3072])

    engine = engine or SimpleNamespace(rate='0', pitch='0', voice='test')
    engine.stream = stream
    voice = LocalVoice()
    cpu, python = child_cpu(), process_time()
    label = f'속도 시험 {seconds}' if delay is None else f'수신 시험 {delay} {initial} {engine.startup_buffer}'
    speech = Speech(1, engine, label)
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
    bursts = sum(x < 5 for x in gaps)
    if delay is not None:
        print(f'jitter delay_ms={delay * 1000:.0f} initial={initial} buffer_ms={speech._buffer * 1000:.0f}', end=' ')
    print(f'paced seconds={seconds} cached={expected is not None} ok={ok} packets={len(times)} '
          f'first_ms={(times[0] - speech.started) * 1000:.1f} elapsed_s={elapsed:.3f} '
          f'under_5ms={bursts} p95_gap_ms={p95:.2f} max_gap_ms={max(gaps):.2f} gaps_over_40ms={sum(x > 40 for x in gaps)} '
          f'ffmpeg_cpu_ms={(child_cpu() - cpu) * 1000:.1f} python_cpu_ms={(process_time() - python) * 1000:.1f}',
          flush=True)
    result = len(times), voice.digest.digest()
    if expected:
        assert result == expected, '캐시 재생 패킷 불일치'
    assert ok and seconds * 50 <= len(times) <= seconds * 50 + 6, '재생이 끝까지 진행되지 않았습니다.'
    assert abs(elapsed - seconds) < 1, '실시간 재생 간격 이탈'
    assert bursts <= 1 and p95 < 35, '패킷 송신 간격 이탈'
    if delay is not None:
        assert speech.opus is None
        if delay == 0.04:
            assert times[0] - speech.started < 0.5
        return result, max(gaps)
    return result


async def short_burst(profile=False, replay=False):
    """실제 FIFO와 재생 스레드로 긴 끝 무음이 있는 짧은 음성 6건을 처리합니다."""
    mp3 = subprocess.check_output([
        FFMPEG_EXECUTABLE, '-loglevel', 'error', '-f', 'lavfi',
        '-i', 'sine=frequency=480:sample_rate=24000:duration=0.32,adelay=250,apad=pad_dur=1.15',
        '-ac', '1', '-b:a', '48k', '-f', 'mp3', 'pipe:1',
    ], timeout=30)
    # #8~12 완료 시각에서 첫 패킷과 재생 구간을 빼고 중복 인코딩 구간을 더한 근삿값입니다.
    offsets = (0, 1.670, 3.995, 4.953, 6.023)
    first_audio = (1.067, 1.204, .805, .962, .815)
    arrivals = []
    generated = []
    starts = []
    voice = LocalVoice()
    state = handler.PlaybackState()

    async def stream(text, receive):
        generated.append(text)
        if profile or replay:
            await asyncio.sleep(first_audio[len(generated) - 1] if replay else .9)
            for offset in range(0, len(mp3), 720):
                receive(mp3[offset:offset + 720])
                await asyncio.sleep(.014)
            return
        await asyncio.sleep(0.2)
        receive(mp3[:3072])
        await asyncio.sleep(0.04)
        receive(mp3[3072:])

    def play(source, *, after):
        starts.append(len(voice.times))
        LocalVoice.play(voice, source, after=after)

    voice.play = play
    engine = SimpleNamespace(stream=stream, rate='0', pitch='0', voice='burst')
    items = list('사아자차카' if replay else '가나다라마바')
    cpu_start = process_time() + child_cpu()
    with patch.object(handler, 'get_tts_engine', return_value=engine):
        for i, text in enumerate(items):
            if replay and arrivals:
                await asyncio.sleep(max(0, arrivals[0] + offsets[i] - perf_counter()))
            if profile and arrivals:
                await asyncio.sleep(.85)
            arrivals.append(perf_counter())
            assert handler.enqueue_tts(2, text, voice, None, state)
        await asyncio.wait_for(state.worker, 20)
    starts.append(len(voice.times))
    counts = [b - a for a, b in zip(starts, starts[1:])]
    elapsed = perf_counter() - arrivals[0]
    cpu = process_time() + child_cpu() - cpu_start
    gaps = [b - a for start, end in zip(starts, starts[1:])
            for a, b in zip(voice.times[start:end], voice.times[start + 1:end])]
    print(f'short pacing cpu_pct={100 * cpu / elapsed:.2f} gaps_over_60ms={sum(g > .06 for g in gaps)} '
          f'max_gap_ms={1000 * max(gaps, default=0):.1f}', flush=True)
    print('short burst packets', counts, flush=True)
    assert generated == items and len(counts) == len(items)
    if replay:
        assert all(27 <= n <= 33 for n in counts), counts
        print('replay delays_ms', [round(1000 * (voice.times[pos] - t))
                                  for pos, t in zip(starts, arrivals)])
    elif profile:
        assert all(27 <= n <= 33 or 75 <= n <= 95 for n in counts), counts
        delays = [round(1000 * (voice.times[index] - sent))
                  for index, sent in zip(starts, arrivals)]
        print('profile delays_ms', delays, 'mean_ms', round(sum(delays) / len(delays)), flush=True)
    else:
        assert all(27 <= n <= 33 for n in counts), counts


async def korean_replay(fixtures: Path):
    """테스트용으로 합성한 가~바만 사용합니다. 서버 두 곳에서 동시에 순서와 캐시를 검사합니다."""
    clips = [(fixtures / f'syllable-{i}.mp3').read_bytes() for i in range(6)]
    offsets = (0, 1.670, 3.995, 4.953, 6.023, 7.173)
    first = (1.067, 1.204, .805, .962, .815, .887)
    # 두 서버가 하나의 Edge 합성 슬롯을 사용하도록 모사합니다.
    slot = asyncio.Semaphore(1)
    started = perf_counter()
    cpu = process_time() + child_cpu()

    async def guild(gid, count):
        voice = LocalVoice()
        state = handler.PlaybackState()
        arrivals, generated, starts, threads = [], [], [], []

        async def stream(text, receive):
            i = '가나다라마바'.index(text)
            generated.append(i)
            async with slot:
                await asyncio.sleep(first[i] if gid == 20 else .25)
                for offset in range(0, len(clips[i]), 720):
                    receive(clips[i][offset:offset + 720])
                    await asyncio.sleep(.014)

        def play(source, *, after):
            starts.append(len(voice.times))
            LocalVoice.play(voice, source, after=after)
            threads.append(voice.thread)

        voice.play = play
        engines[gid] = SimpleNamespace(stream=stream, voice='ko-KR-SunHiNeural', rate='+0%', pitch='+0Hz')
        for i, text in enumerate('가나다라마바'[:count]):
            await asyncio.sleep(max(0, started + offsets[i] - perf_counter()))
            arrivals.append(perf_counter())
            assert handler.enqueue_tts(gid, text, voice, None, state)
        await state.worker
        for thread in threads:
            await asyncio.to_thread(thread.join, 2)
            assert not thread.is_alive()
        assert generated == list(range(count)) and len(starts) == count
        ends = starts[1:] + [len(voice.times)]
        sizes = [b - a for a, b in zip(starts, ends)]
        assert all(15 <= n <= 62 for n in sizes), sizes
        delays = [round(1000 * (voice.times[j] - t)) for j, t in zip(starts, arrivals)]
        print(f'korean guild={gid} packets={sizes} delays_ms={delays}', flush=True)
        return delays

    engines = {}
    with patch.object(handler, 'get_tts_engine', side_effect=lambda gid, cfg: engines[gid]):
        results = await asyncio.wait_for(asyncio.gather(guild(20, 6), guild(21, 3)), 35)
    assert not handler.FFMPEG_SLOT.locked()
    delays = results[0] + results[1]
    cpu_ms = round(1000 * (process_time() + child_cpu() - cpu))
    high = Path('/sys/fs/cgroup/memory.peak')
    peak = high.read_text().strip() if high.exists() else 'N/A'
    print('korean profile', round(sum(delays) / len(delays)), cpu_ms, peak, flush=True)


async def main():
    bot = TTSBot()
    try:
        root = Path('/sys/fs/cgroup')
        for name in ('memory.max', 'cpu.max'):
            if (root / name).exists():
                print(name, (root / name).read_text().strip())
        if '--require-plan' in sys.argv:
            quota, period = map(int, (root / 'cpu.max').read_text().split())
            assert quota > 0 and quota * 4 == period, 'CPU 25% 제한이 필요합니다.'
            assert int((root / 'memory.max').read_text()) == 128 * 1024**2, '메모리 128MiB 제한이 필요합니다.'
        if '--profile' in sys.argv:
            await short_burst(profile=True)
            if '--korean' in sys.argv:
                await korean_replay(Path(sys.argv[sys.argv.index('--korean') + 1]))
            return
        if '--jitter' in sys.argv:
            clip = make_clip(3)
            engine = SimpleNamespace(rate='0', pitch='0', voice='test', startup_buffer=0.0)
            reference = None
            for pause, initial in ((0.04, 3072), (0.35, 3072), (0.65, 3072), (0.85, 3072), (0.65, 1024)):
                engine.startup_buffer = 0.0
                data, gap = await measure(3, clip, delay=pause, initial=initial, engine=engine)
                reference = reference or data
                assert data == reference
                if pause == 0.85:
                    assert 0 < engine.startup_buffer <= 0.6
                    data, buffered_gap = await measure(3, clip, delay=pause, engine=engine)
                    assert data == reference and buffered_gap < gap / 2
            return
        await short_burst()
        await short_burst(replay=True)
        if '--korean' in sys.argv:
            await korean_replay(Path(sys.argv[sys.argv.index('--korean') + 1]))
        for seconds in (5, 15, 30, 60):
            clip = make_clip(seconds)
            result = await measure(seconds, clip)
            if seconds == 5:
                await measure(seconds, clip, result)
    finally:
        await bot.close()
        if (root / 'memory.peak').exists():
            print('memory.peak', (root / 'memory.peak').read_text().strip())


if __name__ == '__main__':
    asyncio.run(main())

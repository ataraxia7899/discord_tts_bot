"""실제 FFmpeg의 Opus 출력을 확인합니다. 네트워크·Discord 연결은 없습니다."""
import asyncio
from array import array
import subprocess
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import discord

from src.handlers import message_handler as handler
from src.tts.audio_cache import audio_cache
from src.tts.streaming import LEADING_SILENCE_FILTER, TRAILING_SILENCE_FILTER, Speech


class LeadingSilenceTests(unittest.TestCase):
    def test_only_long_leading_silence_is_shortened(self):
        # 24kHz 모노. 첫 40ms는 감지 기준보다 작은 자음을 모사합니다.
        phrase = [10] * 960 + [3000] * 2400 + [0] * 6000 + [4000] * 2400 + [0] * 2400
        for silence_ms in (0, 10, 60, 120, 300, 600):
            with self.subTest(silence_ms=silence_ms):
                raw = array('h', [0] * (24 * silence_ms) + phrase)
                result = subprocess.check_output([
                    handler.FFMPEG_EXECUTABLE, '-loglevel', 'error',
                    '-f', 's16le', '-ar', '24000', '-ac', '1', '-i', 'pipe:0',
                    '-af', LEADING_SILENCE_FILTER, '-f', 's16le', 'pipe:1',
                ], input=raw.tobytes(), timeout=10)
                samples = array('h', result)
                first = samples.index(3000)
                self.assertAlmostEqual(first, 24 * min(silence_ms + 40, 60), delta=3)
                self.assertGreaterEqual(samples[:first].count(10), 957)
                # 첫 소리 이후에는 중간의 250ms 쉼과 끝의 100ms까지 유지합니다.
                self.assertEqual(samples[-10800:], raw[-10800:])
                self.assertAlmostEqual(len(samples) - first, 13200, delta=3)


    def test_end_trim_preserves_internal_pause_and_quiet_ending(self):
        phrase = [3200] * 2400 + [0] * 12000 + [4200] * 2400 + [20] * 2400
        raw = array('h', phrase + [0] * 18000)
        output = subprocess.check_output([
            handler.FFMPEG_EXECUTABLE, '-loglevel', 'error', '-f', 's16le', '-ar', '24000',
            '-ac', '1', '-i', 'pipe:0', '-af', TRAILING_SILENCE_FILTER, '-f', 's16le', 'pipe:1',
        ], input=raw.tobytes(), timeout=10)
        samples = array('h', output)
        self.assertEqual(samples[:14400], raw[:14400])
        self.assertAlmostEqual(samples.count(20), 2400, delta=3)
        self.assertAlmostEqual(len(samples), 16800 + 180 * 24, delta=3)


class LocalPlayer:
    def __init__(self, source, client, after):
        self.source = source
        self.client = client
        self.after = after
        client.source = source

    def start(self):
        def read():
            error = None
            try:
                while packet := self.source.read():
                    self.client.packets.append(packet)
                    self.client.loop.call_soon_threadsafe(self.client.first.set)
            except Exception as exception:
                error = exception
            finally:
                self.source.cleanup()
                self.after(error)
        threading.Thread(target=read, daemon=True).start()


class LocalClient:
    play = discord.VoiceClient.play

    def __init__(self):
        self.source = None
        self.packets = []
        self.loop = asyncio.get_running_loop()
        self.first = asyncio.Event()

    def is_connected(self):
        return True

    def is_playing(self):
        return False

    def is_paused(self):
        return False

    def stop(self):
        self.source = None


class FFmpegTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addCleanup(audio_cache.close)
        self.client = LocalClient()
        self.release = asyncio.Event()
        self.mp3 = subprocess.check_output(
            [handler.FFMPEG_EXECUTABLE, '-hide_banner', '-loglevel', 'error',
             '-f', 'lavfi', '-i', 'sine=frequency=440:duration=2',
             '-ar', '24000', '-ac', '1', '-b:a', '48k', '-f', 'mp3', 'pipe:1'],
            timeout=15, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )

    async def stream(self, text, receive):
        receive(self.mp3[:3072])
        await self.release.wait()
        receive(self.mp3[3072:])

    async def test_real_opus_before_mp3_complete_without_python_opus_encoder(self):
        engine = NS(voice='test', rate='0', pitch='0', stream=self.stream)
        speech = Speech(1, engine, 'test')
        self.addAsyncCleanup(speech.close)
        await speech.ready.wait()
        with patch('discord.voice_client.opus.Encoder', side_effect=discord.opus.OpusNotLoaded()) as encoder, \
             patch('discord.voice_client.AudioPlayer', LocalPlayer):
            task = asyncio.create_task(handler.play_audio(self.client, speech))
            try:
                await asyncio.wait_for(self.client.first.wait(), timeout=3)
                self.assertFalse(speech.task.done())
                self.assertFalse(self.client.packets[0].startswith(b'Opus'))
            finally:
                self.release.set()
                await asyncio.wait_for(task, timeout=5)
        encoder.assert_not_called()
        self.assertGreater(len(self.client.packets), 95)

    async def test_clear_while_waiting_for_more_input(self):
        engine = NS(voice='test', rate='0', pitch='0', stream=self.stream)
        state = handler.get_playback_state(77)
        with patch.object(handler, 'get_tts_engine', return_value=engine), \
             patch('discord.voice_client.AudioPlayer', LocalPlayer):
            handler.enqueue_tts(77, 'stop', self.client, None, state)
            try:
                await asyncio.wait_for(self.client.first.wait(), timeout=3)
                process = self.client.source._process
                writer = self.client.source._pipe_writer_thread
                reader = self.client.source._reader
                producer = state.playing.task
            finally:
                await asyncio.wait_for(handler.clear_playback(77, self.client), timeout=3)
        self.assertTrue(producer.cancelled())
        self.assertIsNotNone(process.poll())
        writer.join(timeout=1)
        self.assertFalse(writer.is_alive())
        self.assertFalse(reader.is_alive())
        self.assertIsNone(state.worker)

    async def test_live_tail_cache_and_internal_pause(self):
        # 중간 400ms 무음 뒤 약한 끝소리, 그 다음 900ms 무음만 단축합니다.
        samples = array('h', [0] * 4800 + [3400] * 4800 + [0] * 9600 + [500] * 4800 + [0] * 21600)
        self.mp3 = subprocess.check_output([
            handler.FFMPEG_EXECUTABLE, '-loglevel', 'error', '-f', 's16le', '-ar', '24000',
            '-ac', '1', '-i', 'pipe:0', '-b:a', '48k', '-f', 'mp3', 'pipe:1',
        ], input=samples.tobytes(), timeout=10)

        async def stream(text, receive):
            receive(self.mp3[:3072])
            await asyncio.sleep(.08)
            receive(self.mp3[3072:])

        engine = NS(voice='test', rate='0', pitch='0', stream=stream)
        with patch('discord.voice_client.AudioPlayer', LocalPlayer):
            speech = Speech(10, engine, '끝 검사')
            await speech.ready.wait()
            self.assertFalse(speech.complete)
            self.assertTrue(await asyncio.wait_for(handler.play_audio(self.client, speech), 5))
            packets = self.client.packets[:]
            self.assertGreater(speech.trace.trim_ms, 500)
            self.assertTrue(51 <= len(packets) <= 60, len(packets))
            self.assertGreater(speech.sound_end, .83)
            self.client.packets.clear()
            cached = Speech(10, engine, '끝 검사')
            await cached.task
            self.assertEqual(cached.sound_end, speech.sound_end)
            self.assertIsNotNone(cached.opus)
            self.assertTrue(await handler.play_audio(self.client, cached))
            self.assertEqual(packets, self.client.packets)
            self.client.packets.clear()
            done = Speech(10, engine, '완료 후 검사')
            await done.task
            self.assertTrue(await handler.play_audio(self.client, done))
            self.assertLessEqual(abs(len(packets) - len(self.client.packets)), 2)

    async def test_long_tail_keeps_last_syllable_after_pause(self):
        # 1.4초 발화, 0.8초 중간 쉼, 0.5초 약한 발화, 1.1초 끝 무음.
        samples = array('h', [3500] * 33600 + [0] * 19200 + [500] * 12000 + [0] * 26400)
        self.mp3 = subprocess.check_output([
            handler.FFMPEG_EXECUTABLE, '-loglevel', 'error', '-f', 's16le', '-ar', '24000',
            '-ac', '1', '-i', 'pipe:0', '-b:a', '48k', '-f', 'mp3', 'pipe:1',
        ], input=samples.tobytes(), timeout=10)
        self.release.set()
        speech = Speech(10, NS(voice='test', rate='0', pitch='0', stream=self.stream), '긴 문장')
        self.addAsyncCleanup(speech.close)
        await speech.task
        self.assertGreater(speech.size, 18000)
        with patch('discord.voice_client.AudioPlayer', LocalPlayer):
            self.assertTrue(await asyncio.wait_for(handler.play_audio(self.client, speech), 7))
        self.assertGreater(speech.trace.trim_ms, 650)
        self.assertTrue(2.65 <= speech.sound_end <= 2.85)
        self.assertTrue(142 <= len(self.client.packets) <= 153)

    async def test_finished_audio_replays_identical_packets_without_ffmpeg_or_edge(self):
        # 앞에 300ms 무음이 있는 1초짜리 소리로 실제 인코딩과 캐시 경로를 확인합니다.
        self.mp3 = subprocess.check_output([
            handler.FFMPEG_EXECUTABLE, '-loglevel', 'error', '-f', 'lavfi',
            '-i', 'sine=frequency=440:sample_rate=24000:duration=1,adelay=300',
            '-ac', '1', '-b:a', '48k', '-f', 'mp3', 'pipe:1',
        ], timeout=15)
        engine = NS(voice='test', rate='0', pitch='0', stream=self.stream)
        self.release.set()
        with patch('discord.voice_client.AudioPlayer', LocalPlayer):
            first = Speech(1, engine, '다시')
            await first.task
            # 재생 도중 같은 문장이 미리 생성된 경우도 검증합니다.
            prepared = Speech(1, engine, '다시')
            await prepared.task
            self.assertIsNone(prepared.opus)
            await asyncio.wait_for(handler.play_audio(self.client, first), 3)
            self.assertIn(len(self.client.packets), range(53, 57))
            self.assertAlmostEqual(first.onset, 0.06, delta=0.015)
            prepared.refresh_opus()
            self.assertTrue(prepared.opus)
            with patch.object(handler, 'StreamingOpusAudio') as ffmpeg, \
                 patch.object(engine, 'stream') as stream:
                second = Speech(1, engine, '다시')
                await second.task
                for speech in (prepared, second):
                    other = LocalClient()
                    await asyncio.wait_for(handler.play_audio(other, speech), 3)
                    self.assertEqual(other.packets, self.client.packets)
                    self.assertEqual(speech.onset, first.onset)
                stream.assert_not_called()
                ffmpeg.assert_not_called()

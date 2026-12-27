"""Edge TTS 스트림 및 짧은 음성 캐시 회귀 테스트."""
import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

from src.tts import audio_cache as cache
from src.tts import edge_tts_engine as edge
from src.tts.streaming import Speech


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.cache = cache.AudioCache()
        self.addCleanup(self.cache.close)

    def test_keys_isolate_guild_voice_rate_pitch_and_text(self):
        args = [1, '안녕', 'voice', '+0%', '+0Hz']
        key = cache.cache_key(*args)
        for index, other in enumerate([2, '안녕하세요', 'voice2', '+25%', '+25Hz']):
            changed = args.copy()
            changed[index] = other
            self.assertNotEqual(key, cache.cache_key(*changed))
        self.assertIsNone(cache.cache_key(1, '가' * 33, *args[2:]))

    def test_lru_and_size_limits(self):
        with patch.object(cache, 'MAX_ENTRIES', 2):
            self.cache.put(b'1', b'one')
            self.cache.put(b'2', b'two')
            self.assertEqual(self.cache.get(b'1'), b'one')
            self.cache.put(b'3', b'three')
            self.assertIsNone(self.cache.get(b'2'))
            self.cache.put(b'4', b'x' * (cache.MAX_CLIP_BYTES + 1))
            self.assertIsNone(self.cache.get(b'4'))
            self.assertEqual(self.cache.get(b'1'), b'one')
            self.cache.close()
            self.assertIsNone(self.cache.get(b'3'))

    def test_full_disk_does_not_fail_generation(self):
        with patch.object(cache.tempfile, 'TemporaryFile', side_effect=OSError()), \
             self.assertLogs(cache.logger, 'WARNING'):
            self.cache.put(b'1', b'data')
        self.assertIsNone(self.cache.get(b'1'))


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        edge._generation_semaphore = asyncio.Semaphore(1)
        edge._cooldown_until = 0
        self.addCleanup(cache.audio_cache.close)
        self.engine = edge.EdgeTTSEngine()

    async def collect(self, text='안녕'):
        speech = Speech(1, self.engine, text)
        await asyncio.wait_for(speech.task, 1)
        return b''.join(iter(speech.chunks.get_nowait, b''))

    async def test_complete_audio_reused_even_during_cooldown(self):
        async def stream():
            yield {'type': 'WordBoundary'}
            yield {'type': 'audio', 'data': b'one'}
            yield {'type': 'audio', 'data': b'two'}

        with patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=stream)) as factory:
            self.assertEqual(await self.collect(), b'onetwo')
            edge._cooldown_until = asyncio.get_running_loop().time() + 30
            self.assertEqual(await self.collect(), b'onetwo')
            factory.assert_called_once()

    async def test_buffer_releases_on_completion_and_cancellation(self):
        self.engine.startup_buffer = 0.6
        arrived = asyncio.Event()
        finish = asyncio.Event()

        async def stream(text, receive):
            receive(b'first')
            arrived.set()
            await finish.wait()

        with patch.object(self.engine, 'stream', stream):
            for cancel in (True, False):
                arrived.clear()
                speech = Speech(1, self.engine, '버퍼')
                await asyncio.wait_for(arrived.wait(), 1)
                self.assertFalse(speech.ready.is_set())
                if cancel:
                    await speech.close()
                else:
                    finish.set()
                    await asyncio.wait_for(speech.task, 0.25)
                    self.assertEqual(self.engine.startup_buffer, 0)
                self.assertTrue(speech.ready.is_set())
                self.assertTrue(speech._buffer_timer.cancelled())

    async def test_retry_empty_stream_then_success(self):
        async def stream(data):
            yield {'type': 'audio', 'data': data}

        with patch.object(edge.edge_tts, 'Communicate', side_effect=[
                NS(stream=lambda: stream(b'')), NS(stream=lambda: stream(b'ok'))]) as factory, \
             patch.object(edge.asyncio, 'sleep', AsyncMock()):
            self.assertEqual(await self.collect(), b'ok')
            self.assertEqual(factory.call_count, 2)

    async def test_no_replay_or_cache_after_partial_failure(self):
        async def stream():
            yield {'type': 'audio', 'data': b'partial'}
            raise aiohttp.ClientConnectionError()

        with patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=stream)) as factory, \
             self.assertLogs('src.tts.streaming', 'ERROR'):
            self.assertEqual(await self.collect(), b'partial')
            self.assertEqual(factory.call_count, 1)
            self.assertEqual(await self.collect(), b'partial')
            self.assertEqual(factory.call_count, 2)

    async def test_cancelled_stream_is_not_cached(self):
        async def stream():
            yield {'type': 'audio', 'data': b'partial'}
            await asyncio.Event().wait()

        with patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=stream)) as factory:
            for _ in range(2):
                speech = Speech(1, self.engine, '안녕')
                await asyncio.wait_for(speech.ready.wait(), 1)
                await speech.close()
                self.assertTrue(speech.task.cancelled())
                self.assertEqual(speech.chunks.get_nowait(), b'partial')
                self.assertEqual(speech.chunks.get_nowait(), b'')
            self.assertEqual(factory.call_count, 2)

    async def test_long_text_bypasses_cache_and_excess_audio_is_bounded(self):
        async def stream():
            yield {'type': 'audio', 'data': b'ok'}
            yield {'type': 'audio', 'data': b'tail'}

        with patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=stream)) as factory:
            for _ in range(2):
                self.assertEqual(await self.collect('가' * 33), b'oktail')
            with patch('src.tts.streaming.MAX_AUDIO_BYTES', 4), self.assertLogs('src.tts.streaming', 'ERROR'):
                self.assertEqual(await self.collect(), b'ok')
            self.assertEqual(await self.collect(), b'oktail')
            self.assertEqual(factory.call_count, 4)

    async def test_other_guild_can_generate_during_connection_backoff(self):
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def sleep(delay):
            waiting.set()
            await release.wait()

        async def success():
            yield {'type': 'audio', 'data': b'ok'}

        with patch.object(edge.asyncio, 'sleep', sleep), patch.object(
            edge.edge_tts, 'Communicate',
            side_effect=[aiohttp.ClientConnectionError(), NS(stream=success), NS(stream=success)]
        ):
            first = Speech(1, self.engine, 'first')
            await asyncio.wait_for(waiting.wait(), 1)
            other = Speech(2, self.engine, 'other')
            try:
                await asyncio.wait_for(other.task, 1)
                self.assertTrue(other.complete)
            finally:
                release.set()
                await asyncio.wait_for(first.task, 1)
            self.assertTrue(first.complete)

    async def test_corrupt_packet_restarts_generation(self):
        key = cache.cache_key(1, '안녕', self.engine.voice, self.engine.rate, self.engine.pitch)
        store = cache.audio_cache
        store.put(key, b'\x00\x03abc', opus=True)
        store._file.seek(0)
        store._file.write(b'wrong')
        async def stream():
            yield {'type': 'audio', 'data': b'fresh'}
        with patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=stream)):
            self.assertEqual(await self.collect(), b'fresh')
        self.assertFalse(store.has_opus(key))

    async def test_stream_idle_timeout_and_outage_cooldown(self):
        async def stream():
            await asyncio.Event().wait()
            yield {}
        with patch.object(edge, 'AUDIO_IDLE_TIMEOUT', 0.01), patch.object(edge, 'MAX_RETRIES', 0), \
             patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=stream)):
            with self.assertRaises(TimeoutError):
                await self.engine.stream('테스트', lambda _: None)
        self.assertGreater(edge._cooldown_until, asyncio.get_running_loop().time())

    async def test_corrupt_opus_frame_length_rebuilds_from_edge(self):
        key = cache.cache_key(1, '안녕', self.engine.voice, self.engine.rate, self.engine.pitch)
        cache.audio_cache.put(key, b'\x00\x08short', opus=True, guild_id=1)

        async def stream():
            yield {'type': 'audio', 'data': b'fresh'}
        with patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=stream)):
            self.assertEqual(await self.collect(), b'fresh')

    async def test_persistent_outage_backoff_resets_after_success(self):
        async def success():
            yield {'type': 'audio', 'data': b'ok'}

        with patch.object(edge, '_outage_count', 0), patch.object(edge, 'MAX_RETRIES', 0):
            with patch.object(edge.edge_tts, 'Communicate', side_effect=aiohttp.ClientConnectionError()):
                for delay in (15, 30, 60, 60):
                    edge._cooldown_until = 0
                    with self.assertRaises(aiohttp.ClientConnectionError):
                        await self.engine.stream('테스트', lambda _: None)
                    self.assertAlmostEqual(edge._cooldown_until - asyncio.get_running_loop().time(), delay, delta=0.2)
            edge._cooldown_until = 0
            with patch.object(edge.edge_tts, 'Communicate', return_value=NS(stream=success)):
                await self.engine.stream('복구', lambda _: None)
            self.assertEqual(edge._outage_count, 0)


class WriterTests(unittest.TestCase):
    def run_writer(self, *pieces, cancel=False, elapsed=0, short=False, completed=False):
        from queue import SimpleQueue
        from unittest.mock import MagicMock
        from src.tts.streaming import StreamingOpusAudio

        chunks = SimpleQueue()
        for piece in (*pieces, b''):
            chunks.put(piece)
        pipe = MagicMock()
        stopped = MagicMock()
        stopped.is_set.return_value = False
        waits = []
        now = 10.0

        def wait(delay):
            nonlocal now
            waits.append(delay)
            now += delay
            return cancel

        stopped.wait.side_effect = wait
        source = NS(_stdin=pipe, _closed=stopped, _short=short,
                    _speech=NS(complete=completed, size=sum(map(len, pieces))))
        start = iter([now])
        now += elapsed
        with patch('src.tts.streaming.perf_counter', side_effect=lambda: next(start, now)):
            StreamingOpusAudio._pipe_writer(source, chunks)
        return [bytes(call.args[0]) for call in pipe.write.call_args_list], waits

    def test_fragmented_audio_keeps_order_and_initial_burst(self):
        from src.tts.streaming import INITIAL_BYTES, BATCH_BYTES
        data = bytes(range(256)) * 27
        pieces, waits = self.run_writer(data[:100], data[100:3000], data[3000:])
        self.assertEqual(b''.join(pieces), data)
        self.assertEqual(list(map(len, pieces[:4])), [100, 2900, INITIAL_BYTES - 3000, BATCH_BYTES])
        self.assertEqual([round(x, 3) for x in waits], [0.06] * 10)

    def test_completed_stream_paces_tail_on_quarter_core(self):
        from src.tts.streaming import SHORT_CLIP_BYTES
        raw = bytes(range(250)) * 72
        self.assertEqual(len(raw), SHORT_CLIP_BYTES)
        pieces, waits = self.run_writer(raw, completed=True)
        self.assertEqual(b''.join(pieces), raw)
        self.assertEqual(list(map(len, pieces[:3])), [3600, 360, 360])
        self.assertEqual(max(map(len, pieces[3:])), 1440)
        self.assertEqual([round(t, 3) for t in waits], [.06] * 12)
        # 재생 중 뒤늦게 수신이 끝난 경우에도 남은 입력 전체를 몰아서 보내지 않습니다.
        pieces, waits = self.run_writer(raw, completed=True, elapsed=1)
        self.assertEqual(b''.join(pieces), raw)
        self.assertEqual([round(t, 3) for t in waits], [.06] * 9)

    def test_no_extra_delay_for_short_or_late_input(self):
        self.assertEqual(self.run_writer(b'first'), ([b'first'], []))
        self.assertEqual(self.run_writer(bytes(12000), short=True), ([bytes(12000)], []))
        pieces, waits = self.run_writer(bytes(5000), elapsed=1)
        self.assertEqual(b''.join(pieces), bytes(5000))
        self.assertFalse(waits)

    def test_cancellation_interrupts_wait_before_next_write(self):
        from src.tts.streaming import INITIAL_BYTES
        pieces, waits = self.run_writer(bytes(7000), cancel=True)
        self.assertAlmostEqual(waits[0], 0.06)
        self.assertEqual(len(waits), 1)
        self.assertEqual(pieces, [bytes(INITIAL_BYTES)])

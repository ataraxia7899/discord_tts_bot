"""첫 응답 예산, 음성 준비, 캐시 수명, 진단 정보에 대한 회귀 검사."""
import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from src.tts import edge_tts_engine as edge, resources
from src.tts.audio_cache import AudioCache, audio_cache
from src.tts.metrics import PlaybackMetrics, distribution
from src.tts.streaming import CachedOpusAudio, PacketClock, Speech


class RetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = edge.EdgeTTSEngine()
        self.enterContext(patch.object(edge, '_cooldown_until', 0.0))
        self.enterContext(patch.object(edge, '_generation_semaphore', asyncio.Semaphore(1)))
        self.addCleanup(audio_cache.close)

    async def test_empty_audio_recovery_and_stats(self):
        calls = 0

        async def chunks(text):
            nonlocal calls
            calls += 1
            if calls == 4:
                yield {'type': 'audio', 'data': b'ok'}

        with patch.object(self.engine, '_chunks', chunks), patch.object(edge.asyncio, 'sleep', AsyncMock()) as wait:
            speech = Speech(2, self.engine, '다시')
            await speech.task
        self.assertTrue(speech.complete)
        self.assertEqual(wait.await_count, 3)
        for call, bounds in zip(wait.await_args_list, ((.3, .5), (.8, 1.2), (1.5, 2))):
            self.assertTrue(bounds[0] <= call.args[0] <= bounds[1])
        stats = PlaybackMetrics()
        stats.observe(speech, speech.ready_at)
        self.assertEqual((stats.failed, stats.retries, stats.recovered), (0, 3, 1))
        self.assertEqual(stats.errors['NoAudioReceived'], 3)
        self.assertEqual(len(stats.normal), 0)
        self.assertEqual(len(stats.retried), 1)

    async def test_deadline_releases_slot_and_retains_retry_after(self):
        async def chunks(text):
            raise edge.aiohttp.ClientResponseError(None, (), status=429, headers={'Retry-After': '30'})
            yield

        with patch.object(self.engine, '_chunks', chunks), patch.object(edge, 'FIRST_AUDIO_BUDGET', .03):
            speech = Speech(1, self.engine, '한도')
            await asyncio.wait_for(speech.task, 1)
        self.assertFalse(speech.complete)
        self.assertEqual(speech.trace.edge.errors, ['429', 'FirstAudioDeadline'])
        self.assertGreater(edge._cooldown_until - asyncio.get_running_loop().time(), 28)
        self.assertFalse(edge._generation_semaphore.locked())

    async def test_first_audio_deadline_does_not_cut_off_live_speech(self):
        async def chunks(text):
            yield {'type': 'audio', 'data': b'1'}
            await asyncio.sleep(.04)
            yield {'type': 'audio', 'data': b'2'}

        output = []
        with patch.object(self.engine, '_chunks', chunks), patch.object(edge, 'FIRST_AUDIO_BUDGET', .01):
            await self.engine.stream('진행', output.append)
        self.assertEqual(output, [b'1', b'2'])

    async def test_empty_sentence_isolated(self):
        async def chunks(text):
            if text == '다음':
                yield {'type': 'audio', 'data': b'ok'}

        with patch.object(self.engine, '_chunks', chunks), patch.object(edge.asyncio, 'sleep', AsyncMock()) as wait:
            with self.assertRaises(edge.NoAudioReceived):
                await self.engine.stream('빈 값', self.fail)
            await self.engine.stream('다음', lambda data: self.assertEqual(data, b'ok'))
            self.assertEqual(wait.await_count, 3)

    async def test_short_budget_is_bounded(self):
        async def stream(text, receive):
            receive(b'words')
            await asyncio.sleep(.19)

        with patch.object(self.engine, 'stream', stream):
            first = Speech(1, self.engine, '앞')
            await first.task
            second = Speech(1, self.engine, '뒤')
            self.assertEqual(first.short_budget, .15)
            self.assertTrue(.2 <= second.short_budget <= .3)
            await second.close()

    async def test_connection_timing(self):
        info = edge.EdgeTiming()
        token = edge.request_info.set(info)
        try:
            async with edge.TimedConnector() as connector:
                with patch.object(edge.aiohttp.TCPConnector, 'connect', AsyncMock(return_value=123)):
                    self.assertEqual(await connector.connect(), 123)
            self.assertIsNotNone(info.connected_at)
            self.assertGreaterEqual(info.connect, 0)
        finally:
            edge.request_info.reset(token)


class DiagnosticsTests(unittest.TestCase):
    def test_cache_pressure_and_expiry(self):
        cache = AudioCache()
        self.addCleanup(cache.close)
        cache.capacity = 4
        with patch('src.tts.audio_cache.time.monotonic', return_value=0):
            for key in (b'a', b'b', b'c', b'd'):
                cache.put(key, key)
            cache.get(b'a')
            cache.maintain(True)
            self.assertEqual(list(cache._clips), [b'd', b'a'])
        with patch('src.tts.audio_cache.time.monotonic', return_value=3601):
            self.assertIsNone(cache.get(b'd'))
            cache.maintain()
            self.assertFalse(cache._clips)
            self.assertEqual(cache.stats['expired'], 2)

    def test_cached_requires_eof(self):
        source = CachedOpusAudio(b'\x00\x01A\x00\x01B')
        self.assertEqual(source.read(), b'A')
        self.assertFalse(source.finished)
        self.assertEqual(source.read(), b'B')
        self.assertEqual(source.read(), b'')
        self.assertTrue(source.finished)

    def test_cpu_memory_and_pressure(self):
        with patch.object(resources, 'read', side_effect=['nr_throttled 18\nthrottled_usec 9000', '25000 100000']):
            self.assertEqual(resources.cpu_info(), ('25.0%', '18', '9ms'))
        with patch.object(resources, 'read', return_value='anon 50\nfile 60\ninactive_file 45'):
            snap = resources.Memory.sample(110)
            self.assertEqual(snap, resources.Memory(50, 60, 65))
            self.assertFalse(snap.pressure(100))
            self.assertTrue(snap.pressure(70))
            self.assertFalse(snap.pressure(None))
        with patch.object(resources, 'read', return_value='total_rss 52\ntotal_cache 40\ntotal_inactive_file 10'):
            self.assertEqual(resources.Memory.sample(99), resources.Memory(52, 40, 89))

    def test_rss_fallback(self):
        fake = NS(RUSAGE_SELF=0, RUSAGE_CHILDREN=-1, getrusage=lambda who: NS(ru_maxrss=1024))
        with patch.object(resources.Path, 'read_text', side_effect=PermissionError()), \
             patch.object(resources, 'resource', fake), patch.object(resources.sys, 'platform', 'linux'):
            self.assertEqual(resources.peak_rss(), '1.0 MiB')

    def test_packet_window(self):
        clock = PacketClock()
        with patch('src.tts.streaming.perf_counter', side_effect=[1, 1.08, 1.10, 1.4]):
            for _ in range(4):
                clock.tick()
        self.assertEqual((clock.early_late, clock.late), (1, 2))
        self.assertAlmostEqual(clock.early_gap, .08)
        self.assertEqual(distribution([.1, .3, .2, .4]), '250/250/400/400')

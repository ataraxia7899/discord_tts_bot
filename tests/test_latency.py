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
        self.enterContext(patch.object(edge, '_empty_streak', 0))
        self.enterContext(patch.object(edge, '_outage_count', 0))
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

    async def test_shared_wait_counts_against_deadline_and_warns(self):
        edge._cooldown_until = asyncio.get_running_loop().time() + 30
        with patch.object(edge, 'FIRST_AUDIO_BUDGET', .06), patch.object(self.engine, '_chunks') as stream:
            speech = Speech(1, self.engine, '대기')
            speech.trace.edge.on_wait = AsyncMock()
            await asyncio.wait_for(speech.task, 1)
            stream.assert_not_called()
            speech.trace.edge.on_wait.assert_awaited_once()
            self.assertFalse(speech.complete)
            self.assertIn('FirstAudioDeadline', speech.trace.edge.errors)
            self.assertGreater(edge._cooldown_until, asyncio.get_running_loop().time())

    async def test_repeated_empty_requests_back_off(self):
        async def empty(text):
            if False:
                yield

        with patch.object(edge, 'MAX_RETRIES', 0), patch.object(self.engine, '_chunks', empty):
            for _ in range(2):
                with self.assertRaises(edge.NoAudioReceived):
                    await self.engine.stream('테스트', self.fail)
        self.assertGreater(edge._cooldown_until, asyncio.get_running_loop().time())

    async def test_old_buffer_does_not_delay_new_session(self):
        self.engine.startup_buffer = .6
        self.engine.buffer_at = -60
        speech = Speech(1, self.engine, '휴식')
        self.assertEqual(speech._buffer, 0)
        await speech.close()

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

    async def test_complete_tail_record_is_required(self):
        from src.tts.streaming import last_sound
        lines = (b'lavfi.silence_start=0\nlavfi.silence_end=0.072\n'
                 b'lavfi.silence_start=0.504\nout_time_us=864000\nprogress=end\n')
        self.assertAlmostEqual(last_sound(lines, 44), .5105)
        for broken in (lines[:-1], lines[:30], lines.replace(b'end=0.072', b'end=0.604'),
                       lines.replace(b'0.504', b'nan'), lines.replace(b'864000', b'300000'),
                       lines.replace(b'progress=end', b'lavfi.silence_end=0.8\nprogress=end'),
                       lines.replace(b'out_time', b'warning\nout_time')):
            self.assertIsNone(last_sound(broken, 44))

    async def test_duplicate_inflight_generation_isolated_by_guild(self):
        calls = []
        gate = asyncio.Event()

        async def stream(text, receive):
            calls.append(text)
            await gate.wait()
            receive(b'complete')

        with patch.object(self.engine, 'stream', stream):
            a, b, c = [Speech(gid, self.engine, '반복') for gid in (1, 1, 2)]
            await asyncio.sleep(0)
            self.assertEqual(len(calls), 2)
            gate.set()
            await asyncio.wait_for(asyncio.gather(a.task, b.task, c.task), 1)
            self.assertEqual(len(calls), 2)
            self.assertTrue(b.cache_hit)
            self.assertEqual(b.chunks.get_nowait(), b'complete')

    async def test_cancelled_follower_does_not_cancel_leader(self):
        gate = asyncio.Event()

        async def stream(text, receive):
            await gate.wait()
            receive(b'complete')

        with patch.object(self.engine, 'stream', stream):
            leader, follower = [Speech(1, self.engine, '취소') for _ in range(2)]
            await asyncio.sleep(0)
            await follower.close()
            self.assertFalse(leader.task.done())
            gate.set()
            await asyncio.wait_for(leader.task, 1)
            self.assertTrue(leader.complete)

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

    def test_disk_compaction_keeps_lru_and_content(self):
        cache = AudioCache()
        self.addCleanup(cache.close)
        for key in (b'a', b'b', b'c', b'd'):
            cache.put(key, key * 4000)
        cache.get(b'a')
        initial = cache._file.seek(0, 2)
        cache.discard(b'b')
        self.assertLess(cache._file.seek(0, 2), initial)
        self.assertEqual(list(cache._clips), [b'c', b'd', b'a'])
        for key in (b'c', b'd', b'a'):
            self.assertEqual(cache.get(key), key * 4000)
            cache.discard(key)
        self.assertEqual(cache.disk_bytes(), 0)
        self.assertIsNone(cache._file)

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

    def test_server_revision_only_accepts_hex(self):
        import bot
        with patch.dict('os.environ', {'GITHUB_SHA': '1234567890fedcba'}):
            self.assertEqual(bot.revision(), '커밋 1234567890')
        with patch.dict('os.environ', {'GITHUB_SHA': 'invalid-secret-token'}, clear=True):
            self.assertNotIn('invalid-secret-token', bot.revision())

    def test_packet_window(self):
        clock = PacketClock()
        with patch('src.tts.streaming.perf_counter', side_effect=[1, 1.08, 1.10, 1.4]):
            for _ in range(4):
                clock.tick()
        self.assertEqual((clock.early_late, clock.late), (1, 2))
        self.assertAlmostEqual(clock.early_gap, .08)
        self.assertEqual(distribution([.1, .3, .2, .4]), '250/250/400/400')

"""재생 유형별 지연, 음성 감지와 제한된 호스팅 환경의 측정값을 확인합니다."""
import asyncio
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp

from src.tts import metrics
from src.tts.edge_tts_engine import EdgeResolver, EdgeTTSEngine
from src.tts.streaming import PacketClock, first_sound


class MetricsTests(unittest.TestCase):
    def test_korean_time_is_independent_of_server_timezone(self):
        import bot
        self.assertEqual(bot.KoreaFormatter().formatTime(NS(created=0)), '1970-01-01 09:00:00.000+09:00')

    def test_onset_uses_actual_packet_times_and_codec_delay(self):
        clock = PacketClock()
        with patch('src.tts.streaming.perf_counter', side_effect=[10.0, 10.02, 10.12, 10.14]):
            for _ in range(4):
                clock.tick()
        self.assertEqual(clock.late, 1)
        self.assertAlmostEqual(clock.first_late, .12)
        self.assertAlmostEqual(clock.worst_at, .12)
        self.assertAlmostEqual(clock.max_gap, .10)
        speech = NS(onset=.060, received=9.0)
        self.assertAlmostEqual(metrics.sound_delay(speech, clock), 1.1465)
        self.assertIsNone(metrics.sound_delay(NS(onset=None), clock))

    def test_metadata_does_not_count_an_internal_pause_as_start(self):
        self.assertEqual(first_sound(b'lavfi.silence_start=0.5\nlavfi.silence_end=0.6'), 0)
        self.assertEqual(first_sound(b'lavfi.silence_start=0\nlavfi.silence_end=0.08'), .08)
        self.assertIsNone(first_sound(b'lavfi.silence_start=0\n'))
        self.assertIsNone(first_sound(b'lavfi.silence_end=invalid'))

    def test_individual_and_bounded_group_stats_do_not_disclose_content(self):
        stats = metrics.PlaybackMetrics()
        speech = NS(trace=metrics.PlaybackTrace(), received=1, started=1.1, first_audio=1.4,
                    ready_at=1.5, encoder_started=1.6, onset=None, complete=True, cache_hit=False,
                    opus=None, text='비공개본문', guild_id=9988776655, message_id=1122334455)
        speech.trace.request = 1.2
        with patch.object(metrics, 'memory_usage', side_effect=lambda peak=False: None if peak else 2**20), \
             self.assertLogs(metrics.logger, 'INFO') as logs:
            for name in ('입장', '연속', '일반'):
                speech.trace.mode = name
                stats.observe(speech, 1.7)
            stats.observe(speech, None)
        output = '\n'.join(logs.output)
        for field in ('#1 입장', '#2 연속', '#3 일반', '#4 일반 실패', '요청전=100',
                      'Edge첫수신=200', '버퍼=100', '첫패킷=700', '표본 1.0 MiB'):
            self.assertIn(field, output)
        for value in ('비공개본문', '9988776655', '1122334455'):
            self.assertNotIn(value, output)
        for window in stats.by_mode.values():
            self.assertEqual(len(window), 1)
            self.assertEqual(window.maxlen, 128)
        self.assertEqual(stats.failed, 1)
        self.assertEqual(list(stats.uncached), [.7])
        self.assertIn('지연비율=', output)
        self.assertIn('파일시스템 사용=', output)

    def test_cgroup_v1_throttling_and_unavailable_counters(self):
        with patch.object(metrics.Path, 'read_text', side_effect=[FileNotFoundError(), 'nr_throttled 17\n', '25000 100000']):
            self.assertEqual(metrics.throttled_count(), '17')
        with patch.object(metrics.Path, 'read_text', side_effect=PermissionError()):
            self.assertEqual(metrics.throttled_count(), 'N/A')
            self.assertIsNone(metrics.memory_usage())
            with patch('src.tts.resources.resource', None):
                self.assertEqual(metrics.peak_rss(), 'N/A')


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolver_expires_and_isolates_results(self):
        resolver = EdgeResolver()
        with patch.object(aiohttp.ThreadedResolver, 'resolve', AsyncMock(return_value=[{'host': 'test'}])) as dns:
            answer = await resolver.resolve('tts.example', 443)
            answer[0]['host'] = 'changed'
            self.assertEqual(await resolver.resolve('tts.example', 443), [{'host': 'test'}])
            self.assertEqual(dns.await_count, 1)
            with patch('src.tts.edge_tts_engine.perf_counter', return_value=float('inf')):
                await resolver.resolve('tts.example', 443)
            await resolver.resolve('tts.example', 8443)
            self.assertEqual(dns.await_count, 3)

    async def test_closed_session_fallback_does_not_repeat_partial_speech(self):
        for partial in (False, True):
            def factory(text, **kwargs):
                async def stream():
                    if 'connector' in kwargs:
                        if partial:
                            yield {'type': 'audio', 'data': b'first'}
                        await kwargs['connector'].close()
                        raise RuntimeError('Session is closed')
                    yield {'type': 'audio', 'data': b'retry'}
                return NS(stream=stream)
            engine = EdgeTTSEngine()
            audio = []
            with patch.object(engine, '_communicate', side_effect=factory):
                if partial:
                    with self.assertRaises(RuntimeError):
                        await engine.stream('test', audio.append)
                    self.assertEqual(audio, [b'first'])
                else:
                    await engine.stream('test', audio.append)
                    self.assertEqual(audio, [b'retry'])

    async def test_throttle_delta_for_playback_only(self):
        trace = metrics.PlaybackTrace()
        with patch.object(metrics, 'cpu_counters', side_effect=[
                {'nr_throttled': 7}, {'nr_throttled': 10}, {'nr_throttled': 12}]):
            trace.monitor()
            trace._check_cpu()
            self.assertEqual(trace.throttled, 3)
            trace.stop()
            self.assertEqual(trace.throttled, 5)

    async def test_timer_released_on_stop(self):
        trace = metrics.PlaybackTrace()
        trace.monitor()
        await asyncio.sleep(0)
        trace.stop()
        self.assertTrue(trace._timer.cancelled())

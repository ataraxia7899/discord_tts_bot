"""메시지, 음성 상태 이벤트는 로컬 대역으로 재현합니다."""
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from src.config import Config
from src.handlers import message_handler as handler
from src.handlers.voice_handler import register_voice_handler
from src.tts.audio_cache import audio_cache
from src.utils.message_text import message_text
from src.utils.text_preprocessor import preprocess_text


def message(content, mid=10):
    return NS(content=content, id=mid, author=NS(id=1, display_name='철수', bot=False),
              mentions=[], channel_mentions=[], role_mentions=[], reference=None,
              attachments=[], stickers=[])


class TextTests(unittest.TestCase):
    def test_korean_and_numbers(self):
        cases = {
            '1111': '일 일 일 일', '10000원': '만 원', '30,000원': '삼만 원',
            '2026년': '이천이십육 년', '01012345678': '영 일 영 일 이 삼 사 오 육 칠 팔',
            '10분뒤': '십 분뒤', '3:30': '세 시 삼십 분', '14:05': '오후 두 시 오 분',
            '144Hz 50ms': '백사십사 헤르츠 오십 밀리초', '3vs3 1ㄷ1': '삼대삼 일대일',
            '지금 뭐해?': '지금 뭐해?', 'ㄱㄱ!!!': '고고!', '???': '물음표',
            'ㄱㄱㄱㄱ ㅈㅈ ㄴㅇㅅ ㅠㅠㅠㅠ ㄱㄷ': '고고고 지지 나이스 흐엉 기다려',
            'ㅋㅋㅋㅋㅋㅋ': '크크크', 'ㄲㅂ': '까비', 'ㄹㅇㅋㅋ': '리얼 크크',
            'AFK gg GGEZ LOL FPS': '에이에프케이 지지 지지이지 롤 에프피에스',
            'Discord Steam YouTube GPT': '디스코드 스팀 유튜브 지피티',
            'logger': 'logger', '<a:dance_34:12345>': 'dance',
            '<t:0:t>': '오전 아홉 시', '<t:0:d>': '천구백칠십 년 일 월 일 일',
            '<t:9999999999999>': '시간', 'https://x.me/a.png?v=1': '이미지',
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(preprocess_text(raw), expected)

    def test_mask_before_truncation(self):
        for raw in ('||숨김\n본문||', '||숨김' + '본문' * 200 + '||', '||숨김'):
            self.assertEqual(message_text(message(raw), False), '스포일러')
        block = chr(96) * 3
        self.assertEqual(message_text(message(block + 'x' * 300 + block), False), '코드')

    def test_attachments_stickers_and_spoiler_files(self):
        msg = message('')
        msg.attachments = [
            NS(content_type=mime, filename='file', is_spoiler=lambda: False)
            for mime in ('image/gif', 'image/png', 'video/mp4', None)
        ] + [NS(is_spoiler=lambda: True)]
        msg.stickers = [NS(name='웃음')]
        self.assertEqual(message_text(msg, True), '움짤 이미지 동영상 첨부파일 스포일러 웃음')

    def test_mentions_and_reply(self):
        msg = message('<@!2> <#3> <@&4> <@5>')
        msg.mentions = [NS(id=2, display_name='영희')]
        msg.role_mentions = [NS(id=4, name='관리자')]
        msg.channel_mentions = [NS(id=3, name='일반', guild=NS(default_role=None), overwrites={},
                                  permissions_for=lambda _: NS(view_channel=True))]
        msg.reference = NS(resolved=NS(author=NS(id=6, display_name='민수')))
        self.assertEqual(message_text(msg, False), '영희 일반 관리자 사용자')
        self.assertEqual(message_text(msg, True), '민수 님에게 답장, 영희 일반 관리자 사용자')

    def test_toggle_preserves_preferences_after_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = object.__new__(Config)
            cfg.SETTINGS_FILE = str(Path(directory) / 'settings.json')
            cfg.guild_settings = {1: {'channel_id': 123, 'voice': 'ko-KR-InJoonNeural', 'speed': '+25%',
                                      'pitch': '-25Hz', 'read_username': True}}
            Path(cfg.SETTINGS_FILE).write_text(json.dumps(cfg.guild_settings))
            before = cfg.get_all_settings(1)
            cfg.remove_guild_settings(1)
            cfg.guild_settings = {}
            cfg._load_settings()
            self.assertIsNone(cfg.get_guild_settings(1))
            cfg.set_guild_settings(1, 321)
            self.assertEqual(cfg.get_guild_settings(1)['channel_id'], 321)
            self.assertEqual(cfg.get_all_settings(1), before)


class HandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = NS(user=NS(id=99))
        self.bot.event = lambda fn: setattr(self.bot, fn.__name__, fn)
        self.config = NS(get_guild_settings=lambda _: {'channel_id': 5}, get_read_username=lambda _: True)
        self.channel = NS(id=5, send=AsyncMock(), permissions_for=lambda _: NS(view_channel=True))
        self.guild = NS(id=11, me=NS(id=99, voice=None))
        self.room = NS(id=55, guild=self.guild, members=[NS(id=1, bot=False)], voice_states={1: None},
                       user_limit=0, permissions_for=lambda _: NS(view_channel=True, connect=True, speak=True))
        self.voice = NS(channel=self.room, is_connected=Mock(return_value=True),
                        is_playing=lambda: False, is_paused=lambda: False, disconnect=AsyncMock())
        self.guild.voice_client = self.voice
        self.enterContext(patch.object(handler, 'Config', return_value=self.config))
        self.enterContext(patch('src.handlers.voice_handler.Config', return_value=self.config))
        handler.register_message_handler(self.bot)
        register_voice_handler(self.bot)
        self.state = handler.get_playback_state(11)
        self.streamed = []
        self.played = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()

        async def stream(text, receive):
            self.streamed.append(text)
            receive(text.encode())

        async def play(voice, speech):
            self.played.append(speech.chunks.get_nowait().decode())
            self.started.set()
            await self.release.wait()

        self.engine = NS(voice='test', rate='0', pitch='0', stream=stream)
        self.enterContext(patch.object(handler, 'get_tts_engine', return_value=self.engine))
        self.enterContext(patch.object(handler, 'play_audio', play))

    async def asyncTearDown(self):
        await handler.clear_playback(11, self.voice)
        handler.playback_states.pop(11)
        audio_cache.close()

    def msg(self, text, mid=10, author=1):
        msg = message(text, mid)
        msg.guild = self.guild
        msg.channel = self.channel
        msg.author.voice = NS(channel=self.room)
        msg.author.guild = self.guild
        msg.author.id = author
        return msg

    async def test_parallel_join_and_single_connection(self):
        self.guild.voice_client = None
        joining = asyncio.Event()
        ready = asyncio.Event()

        async def connect(**kwargs):
            joining.set()
            await ready.wait()
            self.guild.voice_client = self.voice
            return self.voice

        self.room.connect = AsyncMock(side_effect=connect)
        await self.bot.on_message(self.msg('하나'))
        await asyncio.wait_for(joining.wait(), 1)
        self.assertEqual(self.streamed, ['철수 님, 하나'])
        self.assertFalse(self.played)
        await self.bot.on_message(self.msg('둘', 11))
        ready.set()
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)
        self.room.connect.assert_awaited_once()
        self.assertEqual(self.played, ['철수 님, 하나', '둘'])

    async def test_stream_backlogged_short_clips_without_waiting_and_classify_idle_message(self):
        seen = []

        async def stream(text, receive):
            receive(b'first')
            await asyncio.sleep(0.02)
            receive(b'last')

        async def play(voice, speech):
            seen.append((speech.trace.mode, speech.complete))

        self.engine.stream = stream
        with patch.object(handler, 'play_audio', play):
            for mid, text in enumerate(['첫째', '둘째', '셋째', '넷째']):
                await self.bot.on_message(self.msg(text, mid))
            await asyncio.wait_for(self.state.worker, 1)
            await self.bot.on_message(self.msg('테스트', 5))
            await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual([row[0] for row in seen], ['일반', '연속', '연속', '연속', '일반'])
        self.assertEqual([row[1] for row in seen], [False] * 5)

    async def test_edit_prefetch_delete_and_preserve_order(self):
        await self.bot.on_message(self.msg('시작'))
        await asyncio.wait_for(self.started.wait(), 1)
        for mid in range(11, 16):
            await self.bot.on_message(self.msg(f'대기 {mid}', mid))
        await asyncio.sleep(0)
        self.assertIn('대기 11', self.streamed)
        await self.bot.on_raw_message_edit(NS(guild_id=11, data={'content': '수정'}, message_id=11,
                                              message=self.msg('수정', 11)))
        await asyncio.sleep(0)
        self.assertIn('수정', self.streamed)
        await self.bot.on_raw_message_delete(NS(guild_id=11, message_id=12))
        await self.bot.on_raw_bulk_message_delete(NS(guild_id=11, message_ids={13, 14}))
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['철수 님, 시작', '수정', '대기 15'])

    async def test_delete_while_waiting_for_first_audio(self):
        ready = asyncio.Event()

        async def stream(text, receive):
            if '삭제' in text:
                ready.set()
                await asyncio.Event().wait()
            receive(text.encode())

        self.engine.stream = stream
        await self.bot.on_message(self.msg('삭제'))
        await asyncio.wait_for(ready.wait(), 1)
        await self.bot.on_message(self.msg('남김', 11))
        await self.bot.on_raw_message_delete(NS(guild_id=11, message_id=10))
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['철수 님, 남김'])

    async def test_announcement_cooldown(self):
        msg = self.msg('내용')
        msg.author.voice = None
        await self.bot.on_message(msg)
        await self.bot.on_message(msg)
        self.channel.send.assert_awaited_once()

    async def test_departure_removes_only_authors_pending_items(self):
        await self.bot.on_message(self.msg('시작'))
        await asyncio.wait_for(self.started.wait(), 1)
        msg = self.msg('나감', 11, 2)
        await self.bot.on_message(msg)
        await self.bot.on_message(self.msg('남김', 12))
        await self.bot.on_voice_state_update(msg.author, NS(channel=self.room), NS(channel=None))
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['철수 님, 시작', '남김'])
        self.voice.disconnect.assert_not_awaited()

    async def test_disconnect_when_only_bots_remain(self):
        self.room.members = [NS(bot=True), NS(bot=True)]
        await self.bot.on_voice_state_update(self.msg('내용').author, NS(channel=self.room), NS(channel=None))
        self.voice.disconnect.assert_awaited_once()

    async def test_forced_move_stops_old_chat(self):
        await self.bot.on_message(self.msg('이동'))
        await asyncio.wait_for(self.started.wait(), 1)
        member = NS(id=99, guild=self.guild, bot=True)
        moved = NS(id=56, members=[NS(bot=False)])
        self.voice.channel = moved
        await self.bot.on_voice_state_update(member, NS(channel=self.room), NS(channel=moved))
        self.assertIsNone(self.state.worker)
        self.assertEqual(self.state.channel_id, 56)

    async def test_deleted_channel_and_idle_release(self):
        await self.bot.on_message(self.msg('삭제'))
        await asyncio.wait_for(self.started.wait(), 1)
        await self.bot.on_guild_channel_delete(self.room)
        self.voice.disconnect.assert_awaited_once_with(force=True)
        self.assertIsNone(self.state.worker)
        handler._expire(11, self.state)
        self.assertNotIn(11, handler.playback_states)

    async def test_stale_connection_replaced_before_playback(self):
        stale = NS(channel=self.room, is_connected=lambda: False, disconnect=AsyncMock(),
                   is_playing=lambda: False, is_paused=lambda: False)
        self.guild.voice_client = stale
        self.room.connect = AsyncMock(return_value=self.voice)
        self.release.set()
        await self.bot.on_message(self.msg('복구'))
        await asyncio.wait_for(self.state.worker, 1)
        stale.disconnect.assert_awaited_once_with(force=True)
        self.assertEqual(self.played, ['철수 님, 복구'])

    async def test_transient_connection_loss_during_generation(self):
        def reconnect(timeout):
            self.voice.is_connected.return_value = True

        async def stream(text, receive):
            self.voice.is_connected.return_value = False
            receive(text.encode())

        self.voice.wait_until_connected = Mock(side_effect=reconnect)
        self.engine.stream = stream
        self.release.set()
        await self.bot.on_message(self.msg('연결'))
        await asyncio.wait_for(self.state.worker, 1)
        self.voice.wait_until_connected.assert_called_once()
        self.assertEqual(self.played, ['철수 님, 연결'])

    async def test_clear_during_connection(self):
        self.guild.voice_client = None
        connecting = asyncio.Event()

        async def connect(**kwargs):
            connecting.set()
            await asyncio.Event().wait()

        self.room.connect = connect
        await self.bot.on_message(self.msg('입장'))
        await asyncio.wait_for(connecting.wait(), 1)
        await handler.clear_playback(11)
        self.assertIsNone(self.state.joining)
        self.assertIsNone(self.state.worker)
        self.assertIsNone(self.state.generation)
        self.assertFalse(self.played)

    async def test_name_returns_after_ten_seconds(self):
        self.release.set()
        for mid in (10, 11):
            await self.bot.on_message(self.msg('안녕', mid))
            await asyncio.wait_for(self.state.worker, 1)
        self.state.last_time -= 11
        await self.bot.on_message(self.msg('안녕', 12))
        await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['철수 님, 안녕', '안녕', '철수 님, 안녕'])

    async def test_failed_playback_restores_name_even_if_prefetched(self):
        async def fail_once(voice, speech):
            self.played.append(speech.chunks.get_nowait().decode())
            self.started.set()
            await self.release.wait()
            return len(self.played) > 1

        with patch.object(handler, 'play_audio', fail_once):
            await self.bot.on_message(self.msg('실패'))
            await asyncio.wait_for(self.started.wait(), 1)
            await self.bot.on_message(self.msg('다음', 11))
            await self.state.generation.task
            self.assertEqual(self.streamed[-1], '다음')
            self.release.set()
            await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['철수 님, 실패', '철수 님, 다음'])

    async def test_name_toggle_applies_to_prefetched_reply_and_queued_edit(self):
        await self.bot.on_message(self.msg('시작'))
        await asyncio.wait_for(self.started.wait(), 1)
        reply = self.msg('답변', 11)
        reply.reference = NS(resolved=NS(author=NS(id=3, display_name='영희')))
        await self.bot.on_message(reply)
        await self.state.generation.task
        await self.bot.on_message(self.msg('변경 전', 12, 2))
        await self.bot.on_raw_message_edit(NS(guild_id=11, data={'content': '수정'}, message_id=12,
                                              message=self.msg('수정', 12, 2)))
        self.assertEqual(self.streamed[-1], '영희 님에게 답장, 답변')
        self.config.get_read_username = lambda _: False
        self.state.drop_generation()
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['철수 님, 시작', '답변', '수정'])

    async def test_engine_change_replaces_only_unplayed_audio(self):
        self.config.get_read_username = lambda _: False
        await self.bot.on_message(self.msg('시작'))
        await asyncio.wait_for(self.started.wait(), 1)
        await self.bot.on_message(self.msg('대기', 11))
        await self.state.generation.task

        async def changed(text, receive):
            receive(('새 음성 ' + text).encode())

        self.engine.voice = 'new'
        self.engine.stream = changed
        self.config.get_read_username = lambda _: True
        handler.invalidate_engine_cache(11)
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['시작', '새 음성 철수 님, 대기'])

    async def test_deleted_waiter_does_not_block_cached_playback(self):
        slot = asyncio.Semaphore(0)
        cached = handler.Speech(11, self.engine, '철수 님, 캐시')
        await cached.task
        audio_cache.put(cached.key, b'\x00\x01a', opus=True)
        with patch.object(handler, 'FFMPEG_SLOT', slot), patch.object(handler, 'play_audio', AsyncMock()) as play:
            await self.bot.on_message(self.msg('삭제'))
            async with asyncio.timeout(1):
                while not self.state.slot_waiter:
                    await asyncio.sleep(0)
            await self.bot.on_message(self.msg('캐시', 11))
            await self.bot.on_raw_message_delete(NS(guild_id=11, message_id=10))
            await asyncio.wait_for(self.state.worker, 1)
            self.assertEqual(play.await_count, 1)
            self.assertEqual(play.await_args.args[1].opus, b'\x00\x01a')
            self.assertTrue(slot.locked())

    async def test_skip_deleted_message_waiting_for_ffmpeg(self):
        slot = asyncio.Semaphore(0)
        with patch.object(handler, 'FFMPEG_SLOT', slot):
            await self.bot.on_message(self.msg('삭제'))
            await asyncio.sleep(0)
            await asyncio.wait_for(self.state.generation.ready.wait(), 1)
            await self.bot.on_raw_message_delete(NS(guild_id=11, message_id=10))
            slot.release()
            await asyncio.wait_for(self.state.worker, 1)
        self.assertFalse(self.played)

    async def test_private_chat_not_sent_to_edge(self):
        self.channel.permissions_for = lambda _: NS(view_channel=False)
        await self.bot.on_message(self.msg('비공개'))
        self.assertFalse(self.streamed)
        self.channel.send.assert_awaited_once()

    async def test_new_listener_without_access_stops_playback(self):
        self.channel.permissions_for = lambda user: NS(view_channel=user.id == 1)
        await self.bot.on_message(self.msg('기존'))
        await asyncio.wait_for(self.started.wait(), 1)
        stranger = NS(id=2, bot=False, guild=self.guild)
        self.room.members.append(stranger)
        self.room.voice_states[2] = None
        await self.bot.on_voice_state_update(stranger, NS(channel=None), NS(channel=self.room))
        self.assertIsNone(self.state.worker)

    async def test_permissions_rechecked_after_generation(self):
        async def change_permissions(text, receive):
            receive(b'audio')
            self.channel.permissions_for = lambda _: NS(view_channel=False)
        self.engine.stream = change_permissions
        await self.bot.on_message(self.msg('테스트'))
        await asyncio.wait_for(self.state.worker, 1)
        self.assertFalse(self.played)

    async def test_connection_errors_are_reported_without_generation(self):
        self.room.user_limit = 1
        self.room.permissions_for = lambda _: NS(view_channel=True, connect=True,
                                                  speak=True, move_members=False)
        await self.bot.on_message(self.msg('가득 참'))
        self.guild.me.voice = NS(mute=True)
        await self.bot.on_message(self.msg('음소거'))
        self.room.permissions_for = lambda _: NS(view_channel=True, connect=False)
        await self.bot.on_message(self.msg('연결 제한'))
        self.assertEqual(self.channel.send.await_count, 3)
        self.assertFalse(self.streamed)

    async def test_deleted_source_disables_only_associated_binding(self):
        self.config.disable_if_channel = Mock()
        await self.bot.on_guild_channel_delete(NS(id=5, guild=self.guild))
        self.config.disable_if_channel.assert_called_once_with(11, 5)

    async def test_last_user_leaves_before_join_completes(self):
        self.guild.voice_client = None
        started = asyncio.Event()

        async def connect(**kwargs):
            started.set()
            await asyncio.Event().wait()

        self.room.connect = connect
        msg = self.msg('입장 대기')
        await self.bot.on_message(msg)
        await asyncio.wait_for(started.wait(), 1)
        self.room.members.clear()
        self.room.voice_states.clear()
        await self.bot.on_voice_state_update(msg.author, NS(channel=self.room), NS(channel=None))
        self.assertIsNone(self.state.worker)
        self.assertIsNone(self.state.joining)
        self.assertFalse(self.played)

    async def test_voice_room_deleted_while_joining(self):
        self.guild.voice_client = None
        entered = asyncio.Event()

        async def connect(**kwargs):
            entered.set()
            await asyncio.Event().wait()

        self.room.connect = connect
        await self.bot.on_message(self.msg('입장'))
        await asyncio.wait_for(entered.wait(), 1)
        await self.bot.on_guild_channel_delete(self.room)
        self.assertIsNone(self.state.worker)
        self.assertFalse(self.played)

    async def test_guild_removal_purges_only_this_guild(self):
        await self.bot.on_message(self.msg('내용'))
        await asyncio.wait_for(self.started.wait(), 1)
        key = self.state.playing.key
        self.assertIsNotNone(audio_cache.get(key))
        audio_cache.put(b'other', b'other guild', guild_id=12)
        await self.bot.on_guild_remove(self.guild)
        self.assertNotIn(11, handler.playback_states)
        self.assertIsNone(audio_cache.get(key))
        self.assertEqual(audio_cache.get(b'other'), b'other guild')
        self.voice.disconnect.assert_awaited_once_with(force=True)

    async def test_resume_revalidates_channel_and_permissions(self):
        await self.bot.on_message(self.msg('재개'))
        await asyncio.wait_for(self.started.wait(), 1)
        self.bot.guilds = [self.guild]
        self.guild.get_channel_or_thread = Mock(return_value=NS(id=5, permissions_for=lambda _: NS(view_channel=False)))
        await self.bot.on_disconnect()
        await self.bot.on_disconnect()
        with self.assertLogs(handler.logger, 'INFO') as logs:
            await self.bot.on_resumed()
        self.assertIn('세션 복구 누적=1', logs.output[0])
        self.bot.reset_gateway_stats()
        with self.assertLogs(handler.logger, 'INFO') as restarted:
            await self.bot.on_resumed()
        self.assertIn('누적=1 복구시간(ms)=-', restarted.output[0])
        self.assertIsNone(self.state.worker)

    async def test_speak_permission_revoked_while_playing(self):
        await self.bot.on_message(self.msg('권한'))
        await asyncio.wait_for(self.started.wait(), 1)
        self.guild.get_channel_or_thread = Mock(return_value=self.channel)
        self.room.permissions_for = lambda _: NS(view_channel=True, connect=True, speak=False)
        await self.bot.on_guild_channel_update(None, self.room)
        self.assertIsNone(self.state.worker)

    async def test_deleted_audio_is_not_cached_again(self):
        await self.bot.on_message(self.msg('지우기'))
        await asyncio.wait_for(self.started.wait(), 1)
        speech = self.state.playing
        key = speech.key
        self.assertTrue(audio_cache.get(key))
        await self.bot.on_raw_message_delete(NS(guild_id=11, message_id=10))
        self.assertIsNone(audio_cache.get(key))
        self.assertIsNone(speech.key)
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)

    async def test_sensitive_and_shutdown_messages_do_not_reach_edge(self):
        await self.bot.on_message(self.msg('https://discord.com/api/webhooks/0/example'))
        self.bot.shutting_down = True
        await self.bot.on_message(self.msg('종료 중'))
        self.assertIsNone(self.state.worker)
        self.assertFalse(self.streamed)

    async def test_cancel_100_consecutive_playbacks(self):
        for mid in range(100):
            self.started.clear()
            await self.bot.on_message(self.msg('시작', mid))
            await asyncio.wait_for(self.started.wait(), 1)
            await handler.clear_playback(11, self.voice)
            self.assertIsNone(self.state.worker)
            self.assertIsNone(self.state.generation)
            self.assertIsNone(self.state.playing)
            self.assertFalse(self.state.queue)
        self.assertEqual(len(self.played), 100)

    async def test_recovery_preserves_channel_and_order(self):
        await self.bot.on_message(self.msg('처음'))
        await asyncio.wait_for(self.started.wait(), 1)
        self.voice.is_connected.return_value = False
        self.voice.wait_until_connected = Mock(side_effect=lambda _: setattr(self.voice.is_connected, 'return_value', True))
        await self.bot.on_message(self.msg('다음', 11))
        self.release.set()
        await asyncio.wait_for(self.state.worker, 1)
        self.assertEqual(self.played, ['철수 님, 처음', '다음'])
        self.voice.wait_until_connected.assert_called_once()

    async def test_new_message_while_terminal_warning_is_in_flight(self):
        entered = asyncio.Event()
        resume = asyncio.Event()

        async def hold(*args, **kwargs):
            entered.set()
            await resume.wait()

        self.channel.send.side_effect = hold
        with patch.object(handler, '_wait_connected', AsyncMock(return_value=False)):
            await self.bot.on_message(self.msg('이전'))
            old = self.state.worker
            await asyncio.wait_for(entered.wait(), 1)
        await self.bot.on_message(self.msg('새 문장', 11))
        new = self.state.worker
        await asyncio.wait_for(self.started.wait(), 1)
        resume.set()
        await asyncio.wait_for(old, 1)
        self.assertIs(self.state.worker, new)
        self.release.set()
        await asyncio.wait_for(new, 1)
        self.assertEqual(self.played, ['철수 님, 새 문장'])

    async def test_failed_warning_does_not_discard_next_message(self):
        self.channel.send.side_effect = OSError()
        with patch.object(handler, 'play_audio', AsyncMock(side_effect=[False, True])) as play:
            await self.bot.on_message(self.msg('시작'))
            await self.bot.on_message(self.msg('끝', 11))
            await asyncio.wait_for(self.state.worker, 1)
            self.assertEqual(play.await_count, 2)

    async def test_encode_release_is_idempotent(self):
        slot = asyncio.Semaphore(1)
        with patch.object(handler, 'FFMPEG_SLOT', slot):
            async with handler._encoder_slot(self.state) as done:
                self.assertTrue(slot.locked())
                done()
                self.assertFalse(slot.locked())
                await slot.acquire()
            done()
            self.assertTrue(slot.locked())
            slot.release()

    async def test_playback_error_notice(self):
        with patch.object(handler, 'play_audio', AsyncMock(return_value=False)):
            await self.bot.on_message(self.msg('오류'))
            await asyncio.wait_for(self.state.worker, 1)
        self.channel.send.assert_awaited_once()

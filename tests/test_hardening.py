"""설정 복구, DM 차단, 명령 권한 및 채팅 전처리 회귀 테스트."""
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import discord
from src.commands import setup
from src.config import Config, SettingsSaveError
from src.utils.message_text import message_text
from src.utils.text_preprocessor import display_name, preprocess_text
from src.tts.audio_cache import cache_key


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'settings.json'
        self.backup = self.path.with_name('settings.json.bak')

    def load(self):
        cfg = object.__new__(Config)
        cfg.SETTINGS_FILE = str(self.path)
        cfg.guild_settings = {}
        cfg._load_settings()
        return cfg

    def test_restore_backup_and_preserve_broken_file(self):
        config = self.load()
        config.set_guild_settings(1, 123)
        config.set_speed(1, '+25%')
        config.set_guild_settings(1, 456)
        self.path.write_text('{broken')
        restored = self.load()
        self.assertIsNone(restored.get_guild_settings(1))
        self.assertEqual(restored.get_speed(1), '+25%')
        self.assertIsNone(json.loads(self.path.read_bytes())['1']['channel_id'])
        self.assertEqual(json.loads(self.backup.read_bytes())['1']['channel_id'], 123)
        self.assertEqual(next(self.path.parent.glob('*.corrupt-*')).read_text(), '{broken')

    def test_disabled_channel_stays_off_if_main_file_disappears(self):
        cfg = self.load()
        cfg.set_guild_settings(1, 123)
        cfg.remove_guild_settings(1)
        self.path.unlink()
        self.assertIsNone(self.load().get_guild_settings(1))
        restored = self.load()
        self.assertIsNone(restored.get_guild_settings(1))
        restored.set_guild_settings(1, 777)
        self.assertEqual(self.load().get_guild_settings(1)['channel_id'], 777)

    def test_restart_after_interrupted_replace_ignores_partial_files(self):
        cfg = self.load()
        cfg.set_guild_settings(1, 123)
        stale = self.path.with_name('.settings.json.test.tmp')
        stale.write_text('{"1":{"channel_id":456}}')
        os.utime(stale, (1, 1))
        with self.assertLogs('src.config', 'WARNING') as messages:
            restored = self.load()
        self.assertEqual(restored.get_guild_settings(1)['channel_id'], 123)
        self.assertIn('1개', messages.output[0])
        self.assertTrue(stale.exists())

        # 백업 교체 후 본 파일을 바꾸기 직전에 저장 작업이 중단됐을 때도 기존 값을 보존합니다.
        replace = os.replace

        def interrupt(src, dest):
            if dest == self.path:
                raise InterruptedError()
            replace(src, dest)

        with patch('src.config.os.replace', side_effect=interrupt), self.assertRaises(SettingsSaveError):
            restored.set_guild_settings(1, 456)
        self.assertEqual(self.load().get_guild_settings(1)['channel_id'], 123)
        self.assertEqual(json.loads(self.backup.read_bytes())['1']['channel_id'], 123)

    def test_bad_server_does_not_remove_other_servers(self):
        self.path.write_text(json.dumps({'null': {}, 'a': 1, '7': {'channel_id': '777',
            'voice': [], 'pitch': '+900Hz', 'speed': '+5%', 'read_username': 'yes'}}))
        cfg = self.load()
        self.assertEqual(cfg.guild_settings, {7: {'channel_id': 777}})
        self.assertEqual(cfg.get_voice(7), Config.DEFAULT_VOICE)
        self.assertFalse(cfg.get_read_username(7))
        cfg.set_read_username(7, True)
        self.assertTrue(self.load().get_read_username(7))

    def test_bad_files_not_overwritten(self):
        self.path.write_bytes(b'{broken')
        self.backup.write_bytes(b'[]')
        cfg = self.load()
        with self.assertRaises(SettingsSaveError):
            cfg.set_guild_settings(1, 2)
        self.assertEqual(self.path.read_bytes(), b'{broken')
        self.assertEqual(self.backup.read_bytes(), b'[]')

    def test_invalid_input_and_external_change(self):
        cfg = self.load()
        for gid in (None, False, -1, 0):
            with self.assertRaises(SettingsSaveError):
                cfg.set_guild_settings(gid, 2)
        cfg.set_guild_settings(1, 2)
        with self.assertRaises(SettingsSaveError):
            cfg.set_voice(1, 'invalid')
        self.path.write_text('{')
        with self.assertRaises(SettingsSaveError):
            cfg.set_pitch(1, '+25Hz')
        self.assertEqual(self.path.read_text(), '{')

    def test_unchanged_setting_preserves_backup_and_checks_external_changes(self):
        cfg = self.load()
        cfg.set_guild_settings(1, 123)
        cfg.set_speed(1, '+25%')
        with patch.object(cfg, '_atomic_write') as write:
            cfg.set_speed(1, '+25%')
            write.assert_not_called()
            self.path.write_text('{}')
            with self.assertRaises(SettingsSaveError):
                cfg.set_speed(1, '+25%')

    def test_disk_full_and_channel_deleted_after_rebind(self):
        cfg = self.load()
        cfg.set_guild_settings(1, 2)
        cfg.disable_if_channel(1, 3)
        self.assertEqual(cfg.get_guild_settings(1)['channel_id'], 2)
        with patch('src.config.os.fsync', side_effect=OSError(28, 'full')):
            with self.assertRaisesRegex(SettingsSaveError, '저장 공간'):
                cfg.set_speed(1, '+25%')
        self.assertEqual(cfg.get_speed(1), Config.DEFAULT_SPEED)
        cfg.disable_if_channel(1, 2)
        self.assertIsNone(self.load().get_guild_settings(1))


class CommandSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tree = discord.app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
        with patch.object(setup, 'Config', return_value=NS(get_guild_settings=lambda _: None)):
            setup.register_commands(NS(tree=self.tree))
        self.ia = NS(response=NS(send_message=AsyncMock()), guild_id=None, guild=None)

    async def test_server_only_commands_are_blocked_in_dm(self):
        for cmd in self.tree.get_commands():
            if cmd.name != 'help':
                self.assertTrue(cmd.guild_only, cmd.name)
                await cmd.callback(self.ia)
        self.assertEqual(self.ia.response.send_message.await_count, 8)

    async def test_disabled_status(self):
        self.ia.guild_id = 321
        self.ia.guild = NS()
        await self.tree.get_command('status').callback(self.ia)
        kwargs = self.ia.response.send_message.await_args.kwargs
        self.assertIn('비활성화', kwargs['embed'].description)
        self.assertTrue(kwargs['ephemeral'])

    async def test_setup_permission_and_clear_during_join(self):
        self.assertTrue(self.tree.get_command('setup').default_permissions.manage_guild)
        self.ia.guild_id = 2
        self.ia.guild = NS(voice_client=None)
        self.ia.user = NS(voice=None, guild_permissions=NS(manage_guild=False))
        with patch.dict(setup.playback_states, {2: NS(joining='A')}):
            await self.tree.get_command('clear').callback(self.ia)
        self.assertIn('같은 음성 채널', self.ia.response.send_message.await_args.args[0])

    async def test_disk_full_message(self):
        def full():
            raise SettingsSaveError('저장 공간이 부족합니다.')
        self.ia.response.is_done = lambda: False
        self.assertFalse(await setup.save_config(self.ia, full))
        self.assertIn('저장 공간', self.ia.response.send_message.await_args.args[0])

    async def test_foreign_voice_channel(self):
        self.ia.guild_id = 1
        self.ia.guild = NS(voice_client=NS(channel='A'))
        self.ia.user = NS(voice=NS(channel='B'), guild_permissions=NS(manage_guild=False))
        for cmd in ('leave', 'clear'):
            await self.tree.get_command(cmd).callback(self.ia)
        self.assertEqual(self.ia.response.send_message.await_count, 2)


class ChatTests(unittest.TestCase):
    def test_digit_groups_and_hours(self):
        self.assertEqual(preprocess_text('010-1234-5678'), '영 일 영 일 이 삼 사 오 육 칠 팔')
        self.assertEqual(preprocess_text('방 번호: 023'), '방 번호 영 이 삼')
        self.assertEqual(preprocess_text('23시 23시간'), '오후 열한 시 스물세 시간')

    def test_phrases(self):
        cases = {
            'ㅈㅅㅈㅅ': '죄송죄송', 'ㅇㅋㅇㅋ': '오키오키', 'ㄹㅇㅋㅋㅋㅋ': '리얼 크크크',
            'ㅋㅋㄱㄱ': '크크 고고', 'ㅎㅏㅇㅣ': '하이', '하이': '하이', 'ｇｇ': '지지',
            '2명 3개 1판 5번 더': '두 명 세 개 한 판 다섯 번 더',
            '3:10으로 졌어': '삼 대 십으로 졌어', '3:10에 만나': '세 시 십 분에 만나',
            '10분20초': '십 분 이십 초', '1.5초': '일 점 오 초', '-15도': '영하 십오 도',
            '99.9%': '구십구 점 구 퍼센트', '16GB': '십육 기가바이트', '4K': '포케이',
            '2v2': '이대이', '2026-12-31': '이천이십육 년 십이 월 삼십일 일',
            'discord.gg/abc': '디스코드 초대 링크', 'discord.com/channels/1/2/3': '디스코드 메시지 링크',
            '[여기](https://example.org)': '여기', 'https://tenor.com/view/example': '움짤',
            '<:cat_1:123><:dog:234>': 'cat dog', '😂': '웃음', 'ㄱㄱ  \nㅋㅋ': '고고 크크',
            '# 제목\n> 인용': '제목 인용', '👍': '좋아요',
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(preprocess_text(raw), expected)
        self.assertEqual(display_name('『⚡철수⚡』'), '철수')
        self.assertEqual(cache_key(1, '가  나', 'a', 'b', 'c'), cache_key(1, '가 나', 'a', 'b', 'c'))

    def test_private_mentions_and_truncation(self):
        private = NS(id=3, name='비밀방', guild=NS(default_role=None),
                     permissions_for=lambda _: NS(view_channel=False))
        msg = NS(content='<#3>', mentions=[], channel_mentions=[private], role_mentions=[],
                 attachments=[], stickers=[], reference=None)
        self.assertEqual(message_text(msg, False), '채널')
        private.permissions_for = lambda _: NS(view_channel=True)
        private.overwrites = {12: NS(view_channel=False)}
        self.assertEqual(message_text(msg, False), '채널')
        for tag in ('<@123456789012345678>', '<t:1735693200:t>'):
            msg.content = '가나다라 ' * 39 + tag
            self.assertNotIn('<', message_text(msg, False))
        msg.content = '!play 노래'
        self.assertIsNone(message_text(msg, False))

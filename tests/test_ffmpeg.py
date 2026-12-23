"""실제 FFmpeg의 Opus 출력을 확인합니다. 네트워크·Discord 연결은 없습니다."""
import asyncio
import subprocess
import threading
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

import discord

from src.handlers import message_handler as handler
from src.tts.audio_cache import audio_cache
from src.tts.streaming import Speech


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
                producer = state.playing.task
            finally:
                await asyncio.wait_for(handler.clear_playback(77, self.client), timeout=3)
        self.assertTrue(producer.cancelled())
        self.assertIsNotNone(process.poll())
        writer.join(timeout=1)
        self.assertFalse(writer.is_alive())
        self.assertIsNone(state.worker)

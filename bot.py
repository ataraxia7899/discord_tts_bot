"""
Discord TTS Bot

텍스트를 음성으로 변환하여 재생하는 Discord 봇입니다.

디자인 패턴:
- Singleton: 설정 관리 (Config)
- Strategy: TTS 엔진 (EdgeTTSEngine)
- Command: 명령어 핸들러
"""
import discord
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import os
import platform
import re
import subprocess
import edge_tts
from src.handlers.message_handler import FFMPEG_EXECUTABLE
from src.tts.resources import cpu_info, limit_bytes, mib
from discord.ext import commands
from src.config import Config
from src.tts.audio_cache import audio_cache
from src.commands import register_commands
from src.handlers import register_message_handler, register_voice_handler
from src.handlers.message_handler import clear_playback, playback_states

KST = timezone(timedelta(hours=9), 'KST')


class KoreaFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        instant = datetime.fromtimestamp(record.created, KST)
        return instant.strftime(datefmt) if datefmt else instant.isoformat(' ', timespec='milliseconds')


def configure_logging():
    handler = logging.StreamHandler()
    handler.setFormatter(KoreaFormatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    # 복구 통계는 on_resumed에서 별도로 기록합니다.
    logging.getLogger('discord.gateway').addFilter(
        lambda record: record.levelno > logging.INFO or 'has successfully RESUMED session' not in record.getMessage()
    )



logger = logging.getLogger(__name__)
logging.getLogger("discord.player").setLevel(logging.WARNING)


def revision():
    root = Path(__file__).resolve().parent
    for name in ('GITHUB_SHA', 'GIT_COMMIT', 'SOURCE_VERSION'):
        value = os.getenv(name, '')
        if re.fullmatch(r'[a-fA-F0-9]{7,64}', value):
            return '커밋 ' + value[:10]
    try:
        if (root / '.git').exists():
            result = subprocess.run(['git', 'rev-parse', '--short=10', 'HEAD'], cwd=root, timeout=2,
                                    capture_output=True, text=True)
            if result.returncode == 0 and re.fullmatch('[0-9a-f]{10,40}', result.stdout.strip()):
                return '커밋 ' + result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    # ZIP 배포처럼 Git 이력이 없어도 동일한 파일 구성인지 비교할 수 있습니다.
    digest = hashlib.sha256()
    try:
        for path in [root / 'bot.py', *sorted((root / 'src').rglob('*.py'))]:
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
        return '코드 식별값 ' + digest.hexdigest()[:12]
    except OSError:
        return '버전 확인 불가'


def log_runtime():
    version = 'N/A'
    try:
        probe = subprocess.run([FFMPEG_EXECUTABLE, '-version'], timeout=3, capture_output=True, text=True)
        if probe.returncode == 0:
            version = probe.stdout.split()[2]
    except (OSError, IndexError, subprocess.TimeoutExpired):
        pass
    logger.info("TTS 봇 %s | Python %s | Edge %s | FFmpeg %s (%s) | CPU 운영 기준 25%% | 호스트 CPU 한도 %s | 메모리 %s",
                revision(), platform.python_version(), edge_tts.__version__, version,
                FFMPEG_EXECUTABLE, cpu_info()[0], mib(limit_bytes()))


class TTSBot(commands.Bot):
    """TTS 기능을 제공하는 Discord Bot 클래스"""
    
    def __init__(self):
        """봇 초기화"""
        self.shutting_down = False
        intents = discord.Intents.none()
        intents.guilds = True
        intents.guild_messages = True
        intents.message_content = True
        intents.voice_states = True
        
        # 수정·삭제는 raw 이벤트, 답장은 메시지에 포함된 참조만 사용합니다.
        super().__init__(command_prefix="!", intents=intents, max_messages=None)
    
    async def setup_hook(self):
        """슬래시 커맨드 트리를 디스코드 서버에 동기화합니다."""
        await self.tree.sync()
        logger.info("Command tree synced!")
    
    async def on_ready(self):
        """봇이 준비되면 상태 메시지 설정"""
        if hasattr(self, "reset_gateway_stats"):
            self.reset_gateway_stats()
        await self.change_presence(
            activity=discord.Game(name="/setup으로 시작")
        )
        logger.info(f"Bot is ready! Logged in as {self.user}")

    async def close(self):
        """종료 시 생성 중인 음성과 FFmpeg 작업을 정리합니다."""
        self.shutting_down = True
        try:
            for guild_id in list(playback_states):
                guild = self.get_guild(guild_id)
                await clear_playback(guild_id, guild.voice_client if guild else None)
        finally:
            audio_cache.close()
            await super().close()


def main():
    """메인 함수"""
    configure_logging()
    config = Config()
    
    # 봇 인스턴스 생성
    bot = TTSBot()
    
    # 명령어 및 이벤트 핸들러 등록
    register_commands(bot)
    register_message_handler(bot)
    register_voice_handler(bot)
    
    # 봇 실행
    log_runtime()
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    main()

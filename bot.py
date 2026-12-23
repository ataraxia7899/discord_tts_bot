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
from discord.ext import commands
from src.config import Config
from src.tts.audio_cache import audio_cache
from src.commands import register_commands
from src.handlers import register_message_handler, register_voice_handler
from src.handlers.message_handler import clear_playback, playback_states

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)
logging.getLogger("discord.player").setLevel(logging.WARNING)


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
    # 설정 로드
    config = Config()
    
    # 봇 인스턴스 생성
    bot = TTSBot()
    
    # 명령어 및 이벤트 핸들러 등록
    register_commands(bot)
    register_message_handler(bot)
    register_voice_handler(bot)
    
    # 봇 실행
    logger.info("Starting bot...")
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    main()

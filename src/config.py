"""
설정 관리 모듈 (Singleton 패턴 적용)

봇의 전역 설정을 관리하는 Singleton 클래스입니다.
환경 변수 로드, 길드별 설정 저장/조회 기능을 제공합니다.
"""
import os
import json
import logging
from copy import deepcopy
from pathlib import Path
import tempfile
import time
import errno
from threading import RLock
from typing import Dict, Optional, Any
from dotenv import load_dotenv

# 로깅 설정
logger = logging.getLogger(__name__)


class SettingsSaveError(Exception):
    """설정 저장 실패. 기존 파일과 메모리 설정은 변경되지 않습니다."""


class Config:
    """
    봇 설정을 관리하는 Singleton 클래스
    """
    _instance: Optional['Config'] = None
    _write_lock = RLock()
    _blocked = False
    ALLOWED = {
        'voice': ('ko-KR-SunHiNeural', 'ko-KR-InJoonNeural', 'ko-KR-HyunsuNeural'),
        'speed': ('-50%', '-25%', '+0%', '+25%', '+50%', '+100%'),
        'pitch': ('-50Hz', '-25Hz', '+0Hz', '+25Hz', '+50Hz'),
    }
    
    # 상수 정의
    SETTINGS_FILE = "guild_settings.json"
    DEFAULT_VOICE = "ko-KR-SunHiNeural"
    DEFAULT_SPEED = "+0%"
    DEFAULT_PITCH = "+0Hz"
    
    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        # 이미 초기화된 경우 재초기화 방지
        if self._initialized:
            return
            
        # .env 파일에서 환경 변수 로드
        load_dotenv()
        
        # Discord 봇 토큰
        self.discord_token = os.getenv("DISCORD_BOT_TOKEN")
        
        # 토큰 검증
        if not self.discord_token:
            raise ValueError(
                "DISCORD_BOT_TOKEN 환경 변수가 설정되지 않았습니다. "
                ".env 파일에 DISCORD_BOT_TOKEN=your_token 형식으로 추가해주세요."
            )
        
        # 길드별 설정 저장소: {guild_id: {'channel_id': int, 'voice': str, ...}}
        self.guild_settings: Dict[int, Dict[str, Any]] = {}
        
        # 저장된 설정 로드
        self._load_settings()
        
        self._initialized = True
    
    @staticmethod
    def _id(value):
        if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
            value = int(value)
        return value if type(value) is int and 0 < value < 2**64 else None

    @classmethod
    def _parse(cls, raw: bytes) -> dict:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("잘못된 설정 형식")
        clean = {}
        for key, entry in data.items():
            guild_id = cls._id(key)
            if not guild_id or not isinstance(entry, dict):
                continue
            # 이전 버전의 문자열 채널 ID도 읽습니다. 잘못된 채널로는 전송하지 않습니다.
            settings = {'channel_id': cls._id(entry.get('channel_id'))}
            for field, choices in cls.ALLOWED.items():
                if entry.get(field) in choices:
                    settings[field] = entry[field]
            if isinstance(entry.get('read_username'), bool):
                settings['read_username'] = entry['read_username']
            clean[guild_id] = settings
        if data and not clean:
            raise ValueError("유효한 서버가 없습니다.")
        return clean

    @staticmethod
    def _atomic_write(destination: Path, data: dict) -> None:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=destination.parent,
                prefix=f'.{destination.name}.', suffix='.tmp', delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, destination)
            # Linux에서 전원 중단 시 파일 이름 교체도 디스크에 남도록 합니다.
            if hasattr(os, 'O_DIRECTORY'):
                try:
                    fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
                except OSError:
                    # 이미 교체한 파일을 실패로 보고하면 메모리와 디스크가 달라집니다.
                    logger.warning("설정 디렉터리 동기화 실패")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _check_interrupted_writes(path):
        # 다른 인스턴스가 사용 중일 수 있어 오래된 임시 파일도 삭제하거나 복원하지 않습니다.
        cutoff = time.time() - 86400
        try:
            count = sum(1 for file in path.parent.glob(f'.{path.name}.*.tmp')
                        if not file.is_symlink() and file.is_file() and file.stat().st_mtime < cutoff)
            if count:
                logger.warning("하루 이상 지난 설정 임시 파일 %d개 발견. 원본과 백업만 사용합니다.", count)
        except OSError:
            logger.debug("설정 임시 파일 확인 불가")

    def _load_settings(self):
        path = Path(self.SETTINGS_FILE)
        self._check_interrupted_writes(path)
        backup = path.with_name(path.name + '.bak')
        self._blocked = False
        original = None
        try:
            try:
                original = path.read_bytes()
                self.guild_settings = self._parse(original)
                if json.loads(original) == {str(k): v for k, v in self.guild_settings.items()}:
                    return
                logger.warning("유효하지 않은 항목을 제외하고 설정을 복구합니다.")
            except (ValueError, RecursionError, FileNotFoundError):
                if original is None and not backup.exists():
                    return
                # 이전 버전의 백업에는 사용자가 이미 해제한 채널이 남아 있을 수 있습니다.
                self.guild_settings = self._parse(backup.read_bytes())
                for settings in self.guild_settings.values():
                    settings['channel_id'] = None
                logger.warning("백업에서 음성 설정을 복구했습니다. 채널은 /setup으로 다시 켜주세요.")
            if original is not None:
                with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + '.corrupt-',
                                                 delete=False) as archive:
                    archive.write(original)
                    archive.flush()
                    os.fsync(archive.fileno())
            self._atomic_write(path, self.guild_settings)
        except (OSError, ValueError, RecursionError):
            self._blocked = True
            logger.error("설정을 안전하게 복구하지 못했습니다. 원본 확인 전까지 저장을 차단합니다.")

    def _save_settings(self, candidate):
        if self._blocked:
            raise SettingsSaveError("설정 파일을 복구할 수 없습니다. 기존 파일을 확인해주세요.")
        path = Path(self.SETTINGS_FILE)
        backup = path.with_name(path.name + '.bak')
        try:
            # 실행 도중 외부에서 변경되거나 손상된 파일을 덮어쓰지 않습니다.
            if path.exists():
                current = json.loads(path.read_bytes())
                if current != {str(k): v for k, v in self.guild_settings.items()}:
                    raise SettingsSaveError("설정 파일이 외부에서 변경됐습니다. 파일을 확인해주세요.")
                if candidate == self.guild_settings and backup.exists():
                    return
                self._atomic_write(backup, self.guild_settings)
            elif self.guild_settings:
                raise SettingsSaveError("기존 설정 파일을 찾을 수 없습니다.")
            self._atomic_write(path, candidate)
        except (OSError, TypeError, ValueError, RecursionError) as error:
            logger.error("설정 저장 실패: %s", type(error).__name__)
            if getattr(error, 'errno', None) in (errno.ENOSPC, getattr(errno, 'EDQUOT', -1)):
                raise SettingsSaveError("저장 공간이 부족합니다. 기존 설정을 유지합니다.") from error
            raise SettingsSaveError("설정을 저장하지 못했습니다. 기존 설정을 유지합니다.") from error
        self.guild_settings = candidate
        if not backup.exists():
            try:
                self._atomic_write(backup, candidate)
            except OSError:
                logger.warning("설정 저장은 완료했지만 최초 백업을 만들지 못했습니다.")

    def _update_guild_settings(self, guild_id: int, **changes) -> None:
        if not self._id(guild_id) or type(guild_id) is not int:
            raise SettingsSaveError("서버에서만 설정할 수 있습니다.")
        if any(k in self.ALLOWED and v not in self.ALLOWED[k] for k, v in changes.items()):
            raise SettingsSaveError("지원되지 않는 음성 설정입니다.")
        with self._write_lock:
            candidate = deepcopy(self.guild_settings)
            candidate.setdefault(guild_id, {}).update(changes)
            self._save_settings(candidate)

    def set_guild_settings(self, guild_id: int, channel_id: int) -> None:
        """
        길드의 TTS 설정을 저장합니다.
        
        Args:
            guild_id: 길드 ID
            channel_id: TTS를 사용할 채널 ID
        """
        if not self._id(channel_id):
            raise SettingsSaveError("채널을 확인할 수 없습니다.")
        self._update_guild_settings(guild_id, channel_id=int(channel_id))
    
    def disable_if_channel(self, guild_id: int, channel_id: int) -> None:
        with self._write_lock:
            settings = self.get_guild_settings(guild_id)
            if settings and settings['channel_id'] == channel_id:
                self.remove_guild_settings(guild_id)

    def remove_guild_settings(self, guild_id: int) -> None:
        """활성 채널만 해제하고 음성 환경 설정은 보존합니다."""
        if guild_id in self.guild_settings:
            self._update_guild_settings(guild_id, channel_id=None)
    
    def get_guild_settings(self, guild_id: int) -> Optional[Dict[str, Any]]:
        """길드의 TTS 설정을 조회합니다."""
        settings = self.guild_settings.get(guild_id)
        return settings if settings and settings.get('channel_id') is not None else None
    
    # 음성 설정
    def set_voice(self, guild_id: int, voice: str) -> None:
        """길드의 TTS 음성을 설정합니다."""
        if guild_id in self.guild_settings:
            self._update_guild_settings(guild_id, voice=voice)
    
    def get_voice(self, guild_id: int) -> str:
        """길드의 TTS 음성을 반환합니다."""
        settings = self.guild_settings.get(guild_id, {})
        return settings.get('voice', self.DEFAULT_VOICE)
    
    # 속도 설정
    def set_speed(self, guild_id: int, speed: str) -> None:
        """길드의 TTS 속도를 설정합니다."""
        if guild_id in self.guild_settings:
            self._update_guild_settings(guild_id, speed=speed)
    
    def get_speed(self, guild_id: int) -> str:
        """길드의 TTS 속도를 반환합니다."""
        settings = self.guild_settings.get(guild_id, {})
        return settings.get('speed', self.DEFAULT_SPEED)
    
    # 작성자 이름 읽기 설정
    def set_read_username(self, guild_id: int, enabled: bool) -> None:
        """길드의 작성자 이름 읽기 설정을 변경합니다."""
        if guild_id in self.guild_settings:
            self._update_guild_settings(guild_id, read_username=enabled)
    
    def get_read_username(self, guild_id: int) -> bool:
        """길드의 작성자 이름 읽기 설정을 반환합니다."""
        settings = self.guild_settings.get(guild_id, {})
        return settings.get('read_username', False)  # 기본값: 꺼짐
    
    # 피치 설정
    def set_pitch(self, guild_id: int, pitch: str) -> None:
        """길드의 TTS 피치를 설정합니다."""
        if guild_id in self.guild_settings:
            self._update_guild_settings(guild_id, pitch=pitch)
    
    def get_pitch(self, guild_id: int) -> str:
        """길드의 TTS 피치를 반환합니다."""
        settings = self.guild_settings.get(guild_id, {})
        return settings.get('pitch', self.DEFAULT_PITCH)
    
    def get_all_settings(self, guild_id: int) -> Dict[str, Any]:
        """길드의 모든 TTS 설정을 한 번에 반환합니다."""
        s = self.guild_settings.get(guild_id, {})
        return {
            'voice': s.get('voice', self.DEFAULT_VOICE),
            'speed': s.get('speed', self.DEFAULT_SPEED),
            'pitch': s.get('pitch', self.DEFAULT_PITCH),
            'read_username': s.get('read_username', False),
        }

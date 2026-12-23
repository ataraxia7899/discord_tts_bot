"""
텍스트 전처리 모듈

TTS 변환 전 텍스트를 전처리하는 기능을 제공합니다.
- 한국어 초성 약어 변환
- URL/이미지 링크 처리
- Discord 이모지 처리
- 스포일러 태그 처리
- 반복 문자 단축
- 숫자 읽기 개선
"""
import re
import unicodedata
from typing import Dict, Optional

from .pronunciation import TIMESTAMP, pronounce, timestamp

# 정규식 패턴 (모듈 레벨에서 컴파일하여 성능 향상)
URL_PATTERN = re.compile(
    r'(?:https?://|(?<![\w@])(?:www\.|(?:[\w-]+\.)+(?:com|net|org|kr|io|gg|me|tv|co|dev|be)(?=/|\s|$)))[^\s<>]*',
    re.IGNORECASE,
)
# 민감한 값이 일부라도 남지 않도록 해당 메시지 전체를 합성 대상에서 제외합니다.
SECRET = re.compile(
    r'(?:인증\s*(?:번호|코드)|비밀\s*번호|비번|일회용\s*암호|(?:password|otp|passcode|api[_ -]?key)\b)'
    r'(?:는|은|가|이)?[\s:*＝=\x60_-]+[^\s?!]'
    r'|(?:discord(?:app)?\.com/api/(?:v\d+/)?webhooks/|mfa\.[\w-]{20,})'
    r'|(?:[a-z0-9_-]{20,30}\.[a-z0-9_-]{6}\.[a-z0-9_-]{20,})'
    r'|(?:gh[pousr]_|github_pat_|sk-)[a-z0-9_-]{20,}'
    r'|(?:인증\s*(?:번호|코드)|비밀\s*번호|비번|otp)(?:는|은|가|이)?\d+',
    re.I,
)
EMOJI_WORDS = {'😂': '웃음', '🤣': '웃음', '😭': '엉엉', '👍': '좋아요', '❤': '하트',
               '😀': '웃음', '😊': '미소', '🔥': '불', '👏': '박수', '🎉': '축하', '👎': '싫어요'}
EMOJI_RUN = re.compile('([' + ''.join(EMOJI_WORDS) + r'])\1*')
DISCORD_EMOJI_PATTERN = re.compile(r'<a?:(\w+):\d+>')
SPOILER_PATTERN = re.compile(r'\|\|.*?(?:\|\||\Z)', re.S)
KOREAN_CONTENT_PATTERN = re.compile(r'[가-힣ㄱ-ㅎㅏ-ㅣa-zA-Z0-9]')

# 멘션 패턴
USER_MENTION_PATTERN = re.compile(r'<@!?(\d+)>')  # 사용자 멘션
CHANNEL_MENTION_PATTERN = re.compile(r'<#(\d+)>')  # 채널 멘션
ROLE_MENTION_PATTERN = re.compile(r'<@&(\d+)>')  # 역할 멘션

# 특수 멘션 패턴
EVERYONE_PATTERN = re.compile(r'@everyone', re.IGNORECASE)
HERE_PATTERN = re.compile(r'@here', re.IGNORECASE)

# 코드 블록 패턴
CODE_BLOCK_PATTERN = re.compile(r'```[\s\S]*?(?:```|\Z)')  # 멀티라인 코드 블록
INLINE_CODE_PATTERN = re.compile(r'`[^`]+`')  # 인라인 코드

# 특수문자/마크다운 패턴
MARKDOWN_PATTERN = re.compile(r'[*_~\\]')  # 마크다운 장식 문자 (백틱 제외)

# 한국어 초성 약어 사전
KOREAN_ABBREVIATIONS: Dict[str, str] = {
    # 인사/감사 표현
    'ㄱㅅ': '감사',
    'ㄱㅅㄱㅅ': '감사감사',
    
    # 사과 표현
    'ㅈㅅ': '죄송',
    'ㅁㅇ': '미안',
    
    # 긍정/동의 표현
    'ㅇㅇ': '응응',
    'ㅇㅋ': '오키',
    'ㄱ': '고',
    'ㄱㄱ': '고고',
    'ㄱㄱㄱ': '고고고',
    'ㅈㅈ': '지지',
    'ㄴㅇㅅ': '나이스',
    'ㅠㅠ': '흐엉',
    'ㅠㅠㅠ': '흐엉',
    'ㄴ': '노',
    'ㄴㄴ': '노노',
    'ㄹㅇ': '리얼',
    'ㅇㅎ': '아하',
    'ㅎㄹ': '헐렝',
    'ㅂㅂㅂㄱ': '반박불가',
    
    # 감탄/반응 표현
    'ㅋㅋ': '크크',
    'ㅋㅋㅋ': '크크크',
    'ㅎㅎ': '하하',
    'ㅎㅎㅎ': '하하하',
    'ㄷㄷ': '덜덜',
    'ㅎㄷㄷ': '후덜덜',
    'ㅗㅜㅑ': '오우야',
    'ㅂㄷㅂㄷ': '부들부들',
    
    # 축약 표현
    'ㅂㅂ': '바이바이',
    'ㅂㅇ': '바이',
    'ㅎㅇ': '하이',
    'ㄹㅇㄹㅇ': '리얼리얼',
    
    # 기타 자주 쓰는 표현
    'ㅊㅋ': '축하',
    'ㅊㅊ': '축축',
    'ㄱㅊ': '괜찮아',
    'ㄱㅊㄱㅊ': '괜찮아괜찮아',
    'ㅇㄷ': '어디',
    'ㅇㄱㄹㅇ': '이거레알',
    'ㅁㅊ': '미친',
    'ㅅㄱ': '수고',
    'ㅅㅂ': '시발',
    'ㅂㅅ': '병신',
    'ㄷㅊ': '닥쳐',
    'ㅈㄴ': '존나',
    
    # 시간/대기 관련
    'ㄱㄷ': '기다려',
    'ㄱㄷㄱㄷ': '기다려 기다려',
    'ㅈㅁ': '잠만',
    
    # 감정/평가 표현
    'ㄲㅂ': '까비',
    'ㅁㄹ': '몰라',
    'ㄱㅇㄷ': '개이득',
    'ㄴㅈ': '노잼',
    'ㅇㅈ': '인정',
    
    # 게임/인터넷 용어
    'ㅌㅌ': '튀튀',
    'ㅋㅋㄹㅃㅃ': '쿠쿠루삥뽕',
    'ㅈㄹ': '지랄',
    'ㅗ': '엿',
    
    # 기타 일상 표현
    'ㅎㅇㅇ': '하이요',
    'ㅁㅈㅁㅈ': '맞아맞아',
    'ㅇㅋㄷㅋ': '오키도키',
    'ㅅㄱㄹ': '수고링',
    'ㅅㄱㅇ': '수고여',
    'ㅈㅂ': '제발',
    'ㅉㅉ': '쯧쯧',
    'ㄴㄱ': '누구',
    'ㄱㄴ': '가능',
    'ㅆㄱㄴ': '쌉가능',
    'ㅈㄱㅊㅇ': '정글 차이',
    'ㅁㄷㅊㅇ': '미드 차이',
}

# 특수기호 변환 (초성 약어 처리와 별도로 동작)
SPECIAL_CHARS: Dict[str, str] = {
    '?': '물음표',
    '!': '느낌표',
    '^^': '웃음웃음',
}

# 겹자음 변환 사전
DOUBLE_CONSONANTS: Dict[str, str] = {
    'ㄳ': 'ㄱㅅ',
    'ㄵ': 'ㄴㅈ',
    'ㄶ': 'ㄴㅎ',
    'ㄺ': 'ㄹㄱ',
    'ㄻ': 'ㄹㅁ',
    'ㄼ': 'ㄹㅂ',
    'ㄽ': 'ㄹㅅ',
    'ㄾ': 'ㄹㅌ',
    'ㄿ': 'ㄹㅍ',
    'ㅀ': 'ㄹㅎ',
    'ㅄ': 'ㅂㅅ',
}

# 이미지 확장자
IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.gif', '.webp', '.bmp', '.svg')


def expand_double_consonants(text: str) -> str:
    """겹자음을 분리된 자음으로 변환합니다."""
    for double, separated in DOUBLE_CONSONANTS.items():
        text = text.replace(double, separated)
    return text


def normalize(text: str) -> str:
    # 호환 자모(ㅋㅋ 등)는 보존하고 전각 문자와 분해된 완성형만 정리합니다.
    text = unicodedata.normalize('NFC', text)
    text = re.sub(r'[！-～]', lambda m: chr(ord(m[0]) - 0xFEE0), text)
    return re.sub(r'[\u200b-\u200f\u2060\ufeff\ufe0f]', '', text)


def display_name(text: str) -> str:
    text = normalize(text)
    if SECRET.search(text):
        return '사용자'
    text = re.sub(r'^\s*\[[^\]\n]{1,10}\]\s*(?=\S)', '', text)
    text = re.sub(r'[^가-힣ㄱ-ㅎㅏ-ㅣa-zA-Z0-9 ]+', ' ', text).strip()[:16]
    return (preprocess_text(text) or '사용자')[:16].rstrip()


def shorten_repeated_chars(text: str, max_repeat: int = 3) -> str:
    """연속 반복 문자를 최대 max_repeat개로 줄입니다."""
    result = []
    prev_char: Optional[str] = None
    count = 0
    
    for char in text:
        if char == prev_char and not char.isdecimal():
            count += 1
            if count <= max_repeat:
                result.append(char)
        else:
            result.append(char)
            prev_char = char
            count = 1
    
    return ''.join(result)


def process_urls(text: str) -> str:
    """URL을 이미지 또는 링크로 변환합니다."""
    def replace_url(match: re.Match) -> str:
        url = match.group(0).lower().split('?')[0].split('#')[0]
        host = re.sub(r'^(?:https?://)?(?:www\.)?', '', url).split('/')[0]
        if host in ('discord.gg', 'discord.com', 'discordapp.com'):
            if host == 'discord.gg' or '/invite/' in url:
                return '디스코드 초대 링크'
            if '/channels/' in url:
                return '디스코드 메시지 링크'
        if host in ('tenor.com', 'giphy.com') or url.endswith('.gif'):
            return '움짤'
        if url.endswith(IMAGE_EXTENSIONS):
            return '이미지'
        return '링크'
    
    def label(match):
        # 쉼표 뒤 일반 채팅은 남기고 쿼리 문자열은 읽지 않습니다.
        url = match[0]
        suffix = re.search(r'[,，](?=[가-힣])', url) if '?' not in url else None
        return ' ' + replace_url(match) + ' ' + (url[suffix.end():] if suffix else '')
    return URL_PATTERN.sub(label, text).strip()


def process_discord_emoji(text: str) -> str:
    """Discord 커스텀 이모지를 이름으로 변환합니다."""
    def name(match):
        return re.sub(r'[_\d]+', ' ', match[1]).strip() or '이모지'
    return DISCORD_EMOJI_PATTERN.sub(lambda m: ' ' + name(m) + ' ', text)


def process_spoiler(text: str) -> str:
    """스포일러 태그를 처리합니다."""
    return SPOILER_PATTERN.sub('스포일러', text)


def _jamo(match: re.Match) -> str:
    block = match[0]
    if block in KOREAN_ABBREVIATIONS:
        return KOREAN_ABBREVIATIONS[block]
    if block == 'ㄷㄷㄷ':
        return '덜덜덜'
    if re.fullmatch(r'ㅂ{3,}', block):
        return '바이바이'
    if re.fullmatch(r'(?:[ㄱ-ㅎ][ㅏ-ㅣ])+', block):
        joined = unicodedata.normalize('NFKC', block)
        if re.fullmatch('[가-힣]+', joined):
            return joined
    # 전체를 사전 단어로 나눌 수 있을 때만 변환합니다.
    end = len(block)
    next_index = {end: end}
    for start in reversed(range(end)):
        for pos in range(min(start + 5, end), start + 1, -1):
            if pos in next_index and block[start:pos] in KOREAN_ABBREVIATIONS:
                next_index[start] = pos
                break
    if 0 not in next_index:
        return block
    words = []
    i = 0
    while i < end:
        pos = next_index[i]
        words.append(KOREAN_ABBREVIATIONS[block[i:pos]])
        i = pos
    return ('' if len(set(words)) == 1 else ' ').join(words)


def process_jamo_abbreviations(text: str) -> str:
    return re.sub('[ㄱ-ㅎㅏ-ㅣ]+', _jamo, text)


def is_empty_message(text: str) -> bool:
    """메시지가 비어있거나 의미없는 내용인지 확인합니다."""
    stripped = text.strip()
    
    if not stripped:
        return True
    
    # 한글, 영문, 숫자가 있으면 빈 메시지가 아님
    if KOREAN_CONTENT_PATTERN.search(stripped):
        return False
    
    return True


def process_mentions(text: str) -> str:
    """Discord 멘션을 처리합니다."""
    # @everyone -> 에브리원
    text = EVERYONE_PATTERN.sub('에브리원', text)
    # @here -> 히어
    text = HERE_PATTERN.sub('히어', text)
    # 사용자 멘션 <@123456> 또는 <@!123456> -> 사용자
    text = USER_MENTION_PATTERN.sub('사용자', text)
    # 채널 멘션 <#123456> -> 채널
    text = CHANNEL_MENTION_PATTERN.sub('채널', text)
    # 역할 멘션 <@&123456> -> 역할
    text = ROLE_MENTION_PATTERN.sub('역할', text)
    return text


def remove_code_blocks(text: str) -> str:
    """코드 블록을 제거합니다."""
    # 멀티라인 코드 블록 ```code``` -> 코드
    text = CODE_BLOCK_PATTERN.sub('코드', text)
    # 인라인 코드 `code` -> 해당 내용 유지하되 백틱만 제거
    text = INLINE_CODE_PATTERN.sub(lambda m: m.group(0)[1:-1], text)
    return text


def remove_markdown(text: str) -> str:
    """마크다운 장식 문자를 제거합니다."""
    # 마크다운을 지울 때 범위와 양쪽 숫자를 붙이지 않습니다.
    text = re.sub(r'(?<=\d)(\s*)~(?=\s*\d)', r'\1∼', text)
    text = re.sub(r'(?<=\d)[*_~\\]+(?=\d)', ' ', text)
    return MARKDOWN_PATTERN.sub('', text)


def process_special_chars(text: str) -> str:
    text = re.sub(r'([?!])\1+', r'\1', text.strip())
    if re.fullmatch(r'[?!]+', text):
        return ' '.join(SPECIAL_CHARS[c] for c in text)
    return text.replace('^^', SPECIAL_CHARS['^^'])


def preprocess_text(text: str) -> Optional[str]:
    if not text:
        return None
    text = normalize(text)
    if SECRET.search(text):
        return None
    text = remove_code_blocks(process_spoiler(text))
    text = re.sub(r'(?m)^[ \t]*(?:#{1,6}|>{1,3}|[-+*])\s+', '', text)
    text = re.sub(r'\[([^\]\n]+)\]\(https?://[^\s)]+\)', r'\1', text)
    text = re.sub(r'<(https?://[^\s<>]+)>', r' \1 ', text)
    text = re.sub('[🏻-🏿\u20e3]', '', text)
    text = EMOJI_RUN.sub(lambda m: ' ' + EMOJI_WORDS[m[1]] + ' ', text)
    text = re.sub(r'(<a?:\w+:\d+>)(?:\s*\1)+', r'\1', text)
    text = TIMESTAMP.sub(timestamp, text)
    text = process_mentions(process_urls(text))
    # 비공개·링크·시각 구간을 모두 처리한 뒤에만 긴 입력의 연산량을 줄입니다.
    text = ' '.join(text.split())[:4096]
    text = remove_markdown(process_discord_emoji(text))
    text = shorten_repeated_chars(text)
    text = pronounce(expand_double_consonants(text))
    text = process_special_chars(process_jamo_abbreviations(text))
    return None if is_empty_message(text) else ' '.join(text.split())

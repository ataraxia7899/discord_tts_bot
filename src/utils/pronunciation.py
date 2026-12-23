"""게임 채팅, 한국어 단위와 디스코드 시각 표기."""
from datetime import datetime, timedelta, timezone
import re

KST = timezone(timedelta(hours=9))
WORDS = {
    'afk': '에이에프케이', 'gg': '지지', 'ggez': '지지이지', 'lol': '롤',
    'fps': '에프피에스', 'discord': '디스코드', 'steam': '스팀',
    'youtube': '유튜브', 'gpt': '지피티',
}
UNITS = {'원': '원', '년': '년', '분': '분', '초': '초', 'hz': '헤르츠', 'ms': '밀리초'}
DIGITS = '영일이삼사오육칠팔구'
HOURS = ('열두', '한', '두', '세', '네', '다섯', '여섯', '일곱', '여덟', '아홉', '열', '열한')
WORD = re.compile(r'(?<![A-Za-z])(' + '|'.join(WORDS) + r')(?![A-Za-z])', re.I)
QUANTITY = re.compile(r'(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d+)\s*(원|년|분|초|hz|ms)(?![a-z])', re.I)
MATCHUP = re.compile(r'(\d+)\s*(?:ㄷ|vs)\s*(\d+)', re.I)
CLOCK = re.compile(r'(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])')
TIMESTAMP = re.compile(r'<t:(-?\d{1,13})(?::([tTdDfFR]))?>')


def number(raw: str) -> str:
    digits = raw.replace(',', '')
    if len(digits) > 12 or (len(digits) > 1 and digits.startswith('0')):
        return ' '.join(DIGITS[int(d)] for d in digits)
    parts = []
    for end, unit in zip(range(len(digits), 0, -4), ('', '만', '억')):
        group = digits[max(0, end - 4):end]
        spoken = ''
        for i, digit in enumerate(reversed(group)):
            n = int(digit)
            if n:
                prefix = '' if n == 1 and i else DIGITS[n]
                spoken = prefix + ('', '십', '백', '천')[i] + spoken
        if spoken:
            parts.append(('' if spoken == '일' and unit == '만' else spoken) + unit)
    return ''.join(reversed(parts)) or '영'


def clock(hour: int, minute: int) -> str:
    # 24시간 표기에서 오후 정보가 사라지지 않도록 합니다.
    prefix = '오전 ' if hour == 0 else '오후 ' if hour > 12 else ''
    return prefix + HOURS[hour % 12] + ' 시' + (f' {number(str(minute))} 분' if minute else '')


def timestamp(match: re.Match) -> str:
    try:
        date = datetime.fromtimestamp(int(match[1]), KST)
    except (ValueError, OverflowError, OSError):
        return '시간'
    fmt = match[2]
    day = f'{date.year}년 {date.month}월 {date.day}일'
    time = f'{"오전" if date.hour < 12 else "오후"} {clock(date.hour % 12 or 12, date.minute)}'
    if fmt == 'T':
        time += f' {date.second}초'
    if fmt in ('t', 'T'):
        return time
    return day if fmt in ('d', 'D') else f'{day} {time}'


def pronounce(text: str) -> str:
    text = MATCHUP.sub(lambda m: number(m[1]) + '대' + number(m[2]), text)
    text = CLOCK.sub(lambda m: clock(int(m[1]), int(m[2])), text)
    text = QUANTITY.sub(lambda m: f'{number(m[1])} {UNITS[m[2].lower()]}', text)
    text = WORD.sub(lambda m: WORDS[m[1].lower()], text)
    return re.sub(r'\d{4,}', lambda m: ' '.join(DIGITS[int(d)] for d in m[0]), text)

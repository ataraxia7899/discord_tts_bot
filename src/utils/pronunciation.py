"""게임 채팅, 한국어 단위와 디스코드 시각 표기."""
from datetime import datetime, timedelta, timezone
import re

KST = timezone(timedelta(hours=9))
WORDS = {
    'afk': '에이에프케이', 'gg': '지지', 'ggez': '지지이지', 'lol': '롤',
    'fps': '에프피에스', 'discord': '디스코드', 'steam': '스팀',
    'youtube': '유튜브', 'gpt': '지피티', 'fhd': '에프에이치디',
    'cpu': '씨피유', 'gpu': '지피유', 'ram': '램',
}
UNITS = {'원': '원', '년': '년', '분': '분', '초': '초', 'hz': '헤르츠', 'ms': '밀리초',
         'gb': '기가바이트', 'mb': '메가바이트', 'tb': '테라바이트', 'mbps': '메가비피에스',
         'fps': '에프피에스', '%': '퍼센트', '도': '도', 'km': '킬로미터', '일': '일',
         '월': '월', 'kg': '킬로그램', 'ghz': '기가헤르츠', '만 원': '만 원'}
DIGITS = '영일이삼사오육칠팔구'
HOURS = ('열두', '한', '두', '세', '네', '다섯', '여섯', '일곱', '여덟', '아홉', '열', '열한')
WORD = re.compile(r'(?<![A-Za-z])(' + '|'.join(WORDS) + r')(?![A-Za-z])', re.I | re.ASCII)
QUANTITY = re.compile(
    r'(?<![\d.,])(-?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*('
    + '|'.join(UNITS) + r')(?![a-z])', re.I | re.ASCII)
MATCHUP = re.compile(r'(?<!\d)(\d+)\s*(?:ㄷ|vs|v)\s*(\d+)', re.I | re.ASCII)
CLOCK = re.compile(r'(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?![\d:])')
TIMESTAMP = re.compile(r'<t:(-?\d{1,13})(?::([tTdDfFR]))?>')


def digit_sequence(raw: str) -> str:
    return ' '.join(DIGITS[int(d)] for d in raw if d.isdecimal())


def number(raw: str) -> str:
    digits = raw.replace(',', '')
    if len(digits) > 12 or (len(digits) > 1 and digits.startswith('0')):
        return digit_sequence(digits)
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


def quantity(match: re.Match) -> str:
    negative, whole, fraction, unit = match.groups()
    prefix = ('영하 ' if unit == '도' else '마이너스 ') if negative else ''
    if unit == '월' and whole in ('6', '10') and not fraction:
        return '유월' if whole == '6' else '시월'
    spoken = number(whole)
    if fraction:
        spoken += ' 점 ' + digit_sequence(fraction)
    return f'{prefix}{spoken} {UNITS[unit.lower()]}'


def count(match: re.Match) -> str:
    raw, unit = match.groups()
    n = int(raw)
    if unit == '시' and n <= 23:
        return clock(n, 0)
    if n == 20:
        spoken = '스무'
    elif 1 <= n <= 99 and not raw.startswith('0'):
        tens = ('', '열', '스물', '서른', '마흔', '쉰', '예순', '일흔', '여든', '아흔')
        spoken = tens[n // 10] + (HOURS[n % 10] if n % 10 else '')
    else:
        spoken = number(raw)
    return spoken + ' ' + unit


def pronounce(text: str) -> str:
    text = re.sub(r'(?<![a-zA-Z0-9])4[kK](?![a-zA-Z0-9])', '포케이', text)
    text = re.sub(r'(?<!\d)0\d{1,2}-\d{3,4}-\d{4}(?!\d)', lambda m: digit_sequence(m[0]), text)
    text = re.sub(r'(방\s*번호|방\s*코드|인증\s*번호)\s*[:：]?\s*(\d+)',
                  lambda m: m[1] + ' ' + digit_sequence(m[2]), text)
    text = re.sub(r'(?<!\d)(\d{4})[-/.](1[0-2]|0?[1-9])[-/.](3[01]|[12]\d|0?[1-9])(?!\d)',
                  lambda m: f'{m[1]}년 {int(m[2])}월 {int(m[3])}일', text)
    text = re.sub(r'(?<![\d:])(\d{1,3}):(\d{1,3})(?![\d:])(?=\s*(?:으로|로|승|패|이겼|졌|동점|스코어))',
                  lambda m: number(m[1]) + ' 대 ' + number(m[2]), text)
    text = MATCHUP.sub(lambda m: number(m[1]) + '대' + number(m[2]), text)
    text = CLOCK.sub(lambda m: clock(int(m[1]), int(m[2])), text)
    text = re.sub(r'(?<![\d.,])(\d{1,2})\s*(명|개|판|번|마리|잔|살|시간|시(?!간))', count, text)
    text = re.sub(r'(?<=\d)(분|시간|시|초)(?=\d)', r'\1 ', text)
    text = QUANTITY.sub(quantity, text)
    text = re.sub(r'(?<![\d.,])\d{1,3}(?:,\d{3})+(?![\d.,])', lambda m: number(m[0]), text)
    text = WORD.sub(lambda m: WORDS[m[1].lower()], text)
    return re.sub(r'\d{4,}', lambda m: digit_sequence(m[0]), text)

"""게임 채팅, 한국어 단위와 디스코드 시각 표기."""
from datetime import date, datetime, timedelta, timezone
import re

KST = timezone(timedelta(hours=9))
WORDS = {
    'afk': '에이에프케이', 'gg': '지지', 'ggez': '지지이지', 'lol': '롤',
    'fps': '에프피에스', 'discord': '디스코드', 'steam': '스팀',
    'youtube': '유튜브', 'gpt': '지피티', 'fhd': '에프에이치디',
    'ssd': '에스에스디', 'hdd': '에이치디디', 'wi-fi': '와이파이', 'wifi': '와이파이',
    'qhd': '큐에이치디', 'uhd': '유에이치디', 'usb': '유에스비', 'hdmi': '에이치디엠아이',
    'pubg': '배틀그라운드', 'valorant': '발로란트', 'minecraft': '마인크래프트',
    'rtx': '알티엑스', 'gtx': '지티엑스',
    'cpu': '씨피유', 'gpu': '지피유', 'ram': '램',
}
UNITS = {'강': '강', '단계': '단계', '승': '승', '패': '패', '어시': '어시', '인큐': '인큐', '인팟': '인팟',
         'kb': '킬로바이트', 'gbps': '기가비피에스', 'kbps': '킬로비피에스',
         '원': '원', '년': '년', '분': '분', '초': '초', 'hz': '헤르츠', 'ms': '밀리초',
         'gb': '기가바이트', 'mb': '메가바이트', 'tb': '테라바이트', 'mbps': '메가비피에스',
         'fps': '에프피에스', '%': '퍼센트', '도': '도', 'km': '킬로미터', '일': '일',
         '월': '월', 'kg': '킬로그램', 'ghz': '기가헤르츠', '만 원': '만 원',
         'mm': '밀리미터', 'cm': '센티미터', 'ml': '밀리리터', 'km/h': '킬로미터 퍼 아워',
         '층': '층', '등': '등', '박': '박', '배속': '배속', '킬': '킬', '데스': '데스',
         '연승': '연승', '연패': '연패', '인분': '인분', '렙': '레벨', '핑': '핑'}
DIGITS = '영일이삼사오육칠팔구'
HOURS = ('열두', '한', '두', '세', '네', '다섯', '여섯', '일곱', '여덟', '아홉', '열', '열한')
WORD = re.compile(r'(?<![A-Za-z])(' + '|'.join(WORDS) + r')(?![A-Za-z])', re.I | re.ASCII)
QUANTITY = re.compile(
    r'(?<![\d.,])(-?)(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*('
    + '|'.join(sorted(UNITS, key=len, reverse=True)) + r')(?![a-z])', re.I | re.ASCII)
MATCHUP = re.compile(r'(?<!\d)(\d+)\s*(?:ㄷ|vs|v)\s*(\d+)', re.I | re.ASCII)
CLOCK = re.compile(
    r'(?<![\d:])(?:(오전|오후|스코어|점수|결과)\s*)?(\d{1,3}):(\d{1,3})(?![\d:])')
KOREAN_CLOCK = re.compile(
    r'(?<![\d.,])(?:(오전|오후)\s*)?([01]?\d|2[0-3])\s*시(?!간)(?:\s*([0-5]?\d)\s*분)?')
COUNTERS = '명|개|판|번|마리|잔|살|시간'
RANGE = re.compile(r'(?<![\d.,])(\d{1,9})\s*[~∼–-]\s*(\d{1,9})\s*('
                   + COUNTERS + r'|시|킬|렙|핑)')
RANGE_SEPARATOR = r'\s*[~∼–-]\s*'
AMOUNT = r'(?:\d{1,3}(?:,\d{3}){1,3}|\d{1,9})(?:\.\d{1,4})?'
MONEY_RANGE = re.compile(
    rf'(?<![\d.,])({AMOUNT})\s*([천만]?)\s*(원?){RANGE_SEPARATOR}({AMOUNT})\s*([천만]?)\s*원')
TIME_PART = r'(?:[01]?\d|2[0-3])(?::[0-5]\d|\s*시(?!간)(?:\s*(?:[0-5]?\d\s*분|반))?)'
TIME_RANGE = re.compile(rf'(?<![\d:])({TIME_PART}){RANGE_SEPARATOR}((?:오전\s*|오후\s*)?{TIME_PART})(?![\d:])(?:\s*까지)?')
UNIT_RANGE = re.compile(
    rf'(?<![\d.,:])(-?{AMOUNT})\s*(분|초|일|도|%|km|kg|ms|cm|gb|mb|hz|fps|ghz|mbps|gbps)?{RANGE_SEPARATOR}'
    rf'(-?{AMOUNT})\s*(분|초|일|도|%|km|kg|ms|cm|gb|mb|hz|fps|ghz|mbps|gbps)(?![a-z])', re.I | re.ASCII)
SCORE_SUFFIX = re.compile(r'\s*(?:승|패|이겼|졌|동점|스코어|역전|(?:으로|로)\s*(?:승|패|이겼|졌|이김|짐|끝|역전))')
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
    if unit in ('분', '초') and len(whole) == 2 and not fraction:
        whole = str(int(whole))
    spoken = number(whole)
    if fraction:
        spoken += ' 점 ' + digit_sequence(fraction)
    return f'{prefix}{spoken} {UNITS[unit.lower()]}'


def count(raw: str, unit: str) -> str:
    n = int(raw)
    if n == 20:
        spoken = '스무'
    elif 1 <= n <= 99 and not raw.startswith('0'):
        tens = ('', '열', '스물', '서른', '마흔', '쉰', '예순', '일흔', '여든', '아흔')
        spoken = tens[n // 10] + (HOURS[n % 10] if n % 10 else '')
    else:
        spoken = number(raw)
    return spoken + ' ' + unit


def time_or_score(match: re.Match) -> str:
    hint, left, right = match.groups()
    a, b = int(left), int(right)
    suffix = match.string[match.end():]
    if not hint and len(right) == 2 and b < 60 and re.match(r'\s*(?:남았|남음|남은|경과|소요)', suffix):
        parts = [f'{number(str(a))} 분'] if a else []
        if b or not a:
            parts.append(f'{number(str(b))} 초')
        return ' '.join(parts)
    explicit = hint in ('오전', '오후') or re.match(r'\s*(?:에|부터|까지|쯤)', suffix)
    valid_time = (a < 24 and b < 60 and len(left) <= 2
                  and (len(right) == 2 or (len(right) == 1 and explicit)))
    if hint in ('오전', '오후') or (valid_time and not hint and not
            SCORE_SUFFIX.match(match.string, match.end())):
        if not valid_time:
            return match[0]
        return spoken_time(hint, a, b)
    prefix = hint + ' ' if hint else ''
    return prefix + number(str(a)) + ' 대 ' + number(str(b))


def spoken_time(period, hour, minute):
    if period == '오후' and hour == 12:
        return '낮 ' + clock(hour, minute)
    if period and 1 <= hour <= 12:
        return period + ' ' + clock(hour, minute)
    return clock(hour, minute)


def spoken_range(match: re.Match) -> str:
    a, b, unit = match.groups()
    if unit in COUNTERS.split('|'):
        combined = {('1', '2'): '한두', ('2', '3'): '두세', ('3', '4'): '서너'}.get((a, b))
        if combined:
            return combined + ' ' + unit
        return count(a, unit) + '에서 ' + count(b, unit)
    if unit == '시' and int(a) < 24 and int(b) < 24:
        return clock(int(a), 0) + '에서 ' + clock(int(b), 0)
    label = UNITS.get(unit, unit)
    return number(a) + ' ' + label + '에서 ' + number(b) + ' ' + label


def money_range(match: re.Match) -> str:
    a, scale_a, won, b, scale_b = match.groups()
    if not scale_a and not won:
        scale_a = scale_b
    return f'{a}{scale_a}원에서 {b}{scale_b}원'


def unit_range(match: re.Match) -> str:
    a, first, b, second = match.groups()
    if second.lower() in ('%', 'fps', 'hz', 'ghz', 'mbps', 'gbps') and not first and a.isdigit() and b.isdigit():
        return number(a) + '에서 ' + number(b) + ' ' + UNITS[second.lower()]
    if second == '일' and first in (None, '일'):
        return f'{a}일부터 {b}일까지'
    return f'{a}{first or second}에서 {b}{second}'


def money(match: re.Match) -> str:
    whole, fraction = match.groups()
    won = int(whole.replace(',', '')) * 10000 + int((fraction or '').ljust(4, '0'))
    return re.sub(r'만(?=.)', '만 ', number(str(won))) + ' 원'


def short_date(match):
    month, day = map(int, match.groups())
    try:
        date(2000, month, day)
    except ValueError:
        return match[0]
    return f'{month}월 {day}일'


def fractional_hours(match):
    hours = int(match[1])
    minutes, remainder = divmod(int(match[2]) * 60, 10 ** len(match[2]))
    if remainder:
        return match[0]
    parts = [f'{hours}시간'] if hours or not minutes else []
    if minutes:
        parts.append(f'{minutes}분')
    return ' '.join(parts)


def full_clock(match):
    period, hours, minutes, seconds = match.groups()
    h, m, s = int(hours), int(minutes), int(seconds)
    if not period and re.match(r'\s*(?:남|걸|경과|소요|지났|동안|짜리|재생)', match.string[match.end():]):
        pieces = [count(str(h), '시간')] if h else []
        if m:
            pieces.append(number(str(m)) + ' 분')
        if s or not pieces:
            pieces.append(number(str(s)) + ' 초')
        return ' '.join(pieces)
    if h >= 24:
        return match[0]
    return spoken_time(period, h, m) + f' {s}초'


def bit_rate(match):
    whole, _, decimal = match[1].partition('.')
    value = number(whole) + (' 점 ' + digit_sequence(decimal) if decimal else '')
    return '초당 ' + value + ' ' + {'K': '킬로', 'M': '메가', 'G': '기가'}[match[2]] + '비트'


def date_range(match):
    month, day, month2, day2 = map(int, match.groups())
    try:
        date(2000, month, day)
        date(2000, month2, day2)
    except ValueError:
        return match[0]
    return f'{month}월 {day}일부터 {month2}월 {day2}일까지'


def equation(match):
    left, right, result = map(number, match.groups())
    suffix = '은 ' if (ord(right[-1]) - 0xAC00) % 28 else '는 '
    return left + ' 더하기 ' + right + suffix + result


def signed_stat(match):
    name, sign, whole, decimal, percent = match.groups()
    value = number(whole) + (' 점 ' + digit_sequence(decimal) if decimal else '')
    return name + (' 플러스 ' if sign == '+' else ' 마이너스 ') + value + (' 퍼센트' if percent else '')


def contextual_numbers(text):
    part = r'(\d{1,2})(?:/|월\s*)(\d{1,2})일?'
    text = re.sub(rf'(?<![\d/]){part}{RANGE_SEPARATOR}{part}(?![\d/])(?:\s*까지)?', date_range, text)
    # 날짜·전적·분수는 같은 슬래시를 쓰므로 용도가 드러나는 경우만 바꿉니다.
    text = re.sub(r'(?<![\d/])(\d{1,2})/(\d{1,2})(?:일|(?=에|부터|까지|\s*(?:일정|약속|출시|생일)))',
                  short_date, text)
    text = re.sub(r'(전적|KDA)\s*[:：]?\s*(\d{1,3})\s*/\s*(\d{1,3})\s*/\s*(\d{1,3})(?![\d/])',
                  r'\1 \2킬 \3데스 \4어시', text, flags=re.I)
    text = re.sub(r'(체력|마나|HP|MP)\s*(\d{1,6})/(\d{1,6})(?![\d/])',
                  lambda m: f'{m[1]} {number(m[3])} 중 {number(m[2])}', text, flags=re.I)
    text = re.sub(r'(?<![\d/])(\d{1,4})/([1-9]\d{0,3})(?=\s*(?:가격|확률|배|분량|만큼))',
                  lambda m: number(m[2]) + '분의 ' + number(m[1]), text)
    text = re.sub(r'(?<![\d.,])(\d{1,3})\.(\d{1,2})\s*시간', fractional_hours, text)
    text = re.sub(r'(?<![\d:])(?:(오전|오후)\s*)?(\d{1,2}):([0-5]\d):([0-5]\d)(?![\d:])',
                  full_clock, text)
    text = re.sub(r'(?<![\d.])(\d+(?:\.\d+)?)\s*([KMG])b/s(?![a-zA-Z])',
                  bit_rate, text)
    text = re.sub(r'(?<![\d.])(\d+(?:\.\d+)?)\s*([KMG]B)/s(?![a-zA-Z])', r'초당 \1\2', text)
    text = re.sub(r'(버전|패치|(?<![a-z])v)\s*(\d{1,4}(?:\.\d{1,4}){1,3})(?!\d|\.\d)',
                  lambda m: ('버전' if m[1].lower() == 'v' else m[1]) + ' ' +
                  ' 점 '.join(number(v) for v in m[2].split('.')), text, flags=re.I)
    text = re.sub(r'(공속|공격력|방어력|체력|이속|치명타|데미지|대미지)\s*([+-])\s*'
                  r'(\d{1,6})(?:\.(\d{1,4}))?(?!\d|\.\d)(%?)', signed_stat, text)
    text = re.sub(r'(?<![\d.])([1-9]\d{0,3})\s*분의\s*(\d{1,4})(?!\d|\.\d)',
                  lambda m: number(m[1]) + '분의 ' + number(m[2]), text)
    text = re.sub(r'(?<![\d.+])\+(\d{1,3})\s*강', r'플러스 \1강', text)
    text = re.sub(r'(?<![\d.+])(\d{1,5})\s*\+\s*(\d{1,5})\s*=\s*(\d{1,5})(?!\d|\.\d)',
                  equation, text)
    text = re.sub(r'(?<![\d:])(\d{1,3})\s*:\s*(\d{1,3})(?=\s*(?:화면|비율|모니터|해상도))',
                  lambda m: number(m[1]) + ' 대 ' + number(m[2]), text)
    return re.sub(r'(?<![\d.+])(\d{1,5})\s*\+\s*(\d{1,5})(?![\d.+%])',
                  lambda m: number(m[1]) + ' 더하기 ' + number(m[2]), text)


def pronounce(text: str) -> str:
    text = contextual_numbers(text)
    text = re.sub(r'(?<![a-zA-Z0-9])4[kK](?![a-zA-Z0-9])', '포케이', text)
    text = re.sub(r'(?<![a-z])(rtx|gtx)\s*(\d{3,4})(?!\d)(?:\s*(ti)(?![a-z]))?',
                  lambda m: WORDS[m[1].lower()] + ' ' + digit_sequence(m[2]).replace(' ', '').replace('영', '공')
                  + (' 티아이' if m[3] else ''),
                  text, flags=re.I | re.ASCII)
    text = re.sub(r'(?<!\d)0\d{1,2}-\d{3,4}-\d{4}(?!\d)', lambda m: digit_sequence(m[0]), text)
    text = re.sub(r'(방\s*번호|방\s*코드)\s*[:：]?\s*(\d+)',
                  lambda m: m[1] + ' ' + digit_sequence(m[2]), text)
    text = re.sub(r'(?<!\d)(\d{4})[-/.](1[0-2]|0?[1-9])[-/.](3[01]|[12]\d|0?[1-9])(?!\d)',
                  lambda m: f'{m[1]}년 {int(m[2])}월 {int(m[3])}일', text)
    text = re.sub(r'(?<=\d)\s*(?:°[cC]|℃)', '도', text)
    text = re.sub(r'(?<![\da-z])(\d{3,4})\s*[x×]\s*(\d{3,4})(?![\da-z])',
                  lambda m: number(m[1]) + ' 곱하기 ' + number(m[2]), text, flags=re.I | re.ASCII)
    text = re.sub(r'(?<![\d.,])(\d{1,3})\s*번\s*방', lambda m: number(m[1]) + ' 번 방', text)
    text = TIME_RANGE.sub(r'\1부터 \2까지', text)
    text = MONEY_RANGE.sub(money_range, text)
    text = UNIT_RANGE.sub(unit_range, text)
    text = re.sub(r'(?<=\d)일까지\s*까지', '일까지', text)
    text = RANGE.sub(spoken_range, text)
    text = re.sub(r'(?<![\d.,])(\d{1,8})\s*만\s*(\d)\s*천\s*원',
                  lambda m: number(str(int(m[1]) * 10000)) + ' ' + number(m[2] + '000') + ' 원', text)
    text = re.sub(r'(?<![\d.,])(\d{1,8})(?:\.(\d{1,3}))?\s*천\s*원',
                  lambda m: number(str(int(m[1] + (m[2] or '').ljust(3, '0')))) + ' 원', text)
    text = re.sub(r'(?<![\d.,])(\d{1,8}|\d{1,3}(?:,\d{3}){1,2})(?:\.(\d{1,4}))?\s*만\s*원', money, text)
    text = re.sub(r'(?<!\d)(\d{1,4})(?=억|천만\s*원)', lambda m: number(m[1]), text)
    text = re.sub(r'천만\s*원', '천만 원', text)
    text = MATCHUP.sub(lambda m: number(m[1]) + '대' + number(m[2]), text)
    text = CLOCK.sub(time_or_score, text)
    text = KOREAN_CLOCK.sub(lambda m: spoken_time(m[1], int(m[2]), int(m[3] or 0)), text)
    text = re.sub(r'(?<=\d)(분|시간|시|초|박|승|패|킬|데스)(?=\d)', r'\1 ', text)
    text = re.sub(r'(?<![\d.,])(\d{1,3})\s*(' + COUNTERS + ')', lambda m: count(m[1], m[2]), text)
    text = QUANTITY.sub(quantity, text)
    text = re.sub(r'(?<![\d.,])\d{1,3}(?:,\d{3})+(?![\d.,])', lambda m: number(m[0]), text)
    text = WORD.sub(lambda m: WORDS[m[1].lower()], text)
    return re.sub(r'\d{4,}', lambda m: digit_sequence(m[0]), text)

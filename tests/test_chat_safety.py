"""한국어 발음·민감 정보·Discord 메시지 처리 회귀 검사."""
import random
from types import SimpleNamespace as NS
import unittest

from bot import TTSBot
from src.utils.message_text import message_text
from src.utils.text_preprocessor import display_name, preprocess_text
from test_messages import message


class PronunciationTests(unittest.TestCase):
    def check_phrases(self, pairs):
        for raw, expected in pairs.items():
            with self.subTest(raw=raw):
                self.assertEqual(preprocess_text(raw), expected)

    def test_game_numbers_ranges_and_units(self):
        self.check_phrases({
            '안녕 !!!': '안녕!', '안녕 ?': '안녕?',
            '2승 1패': '이 승 일 패', '2인큐 3인팟': '이 인큐 삼 인팟',
            '10킬 2데스 5어시': '십 킬 이 데스 오 어시', '전적 15/3/7': '전적 십오 킬 삼 데스 칠 어시',
            '15/3/7': '15/3/7', '체력 100/200': '체력 이백 중 백',
            '공속 +15%': '공속 플러스 십오 퍼센트', '공격력 -20%': '공격력 마이너스 이십 퍼센트',
            '50~60fps': '오십에서 육십 에프피에스', '144~240Hz': '백사십사에서 이백사십 헤르츠',
            '100MB/s': '초당 백 메가바이트', '1Gbps': '일 기가비피에스',
            'RTX 4070 Ti': '알티엑스 사공칠공 티아이', '패치 1.20.4': '패치 일 점 이십 점 사',
            '12/24에 보자': '십이 월 이십사 일에 보자', '2/31에': '2/31에',
            '오전 9:30~오후 2:00': '오전 아홉 시 삼십 분부터 오후 두 시까지',
            '12:30:15': '열두 시 삼십 분 십오 초', '1.5시간 뒤': '한 시간 삼십 분 뒤',
            '0.25시간': '십오 분', '1/2 가격': '이분의 일 가격', '1+1': '일 더하기 일',
        })

    def test_duration_units_and_context(self):
        self.check_phrases({
            '오전 10시~오후 2시까지': '오전 열 시부터 오후 두 시까지',
            '2시 반~4시 반': '두 시 반부터 네 시 반까지',
            '1:30:00 걸림': '한 시간 삼십 분 걸림',
            '00:01:20 남았어': '일 분 이십 초 남았어',
            '00:00:00 남음': '영 초 남음', '공속 +10.5%': '공속 플러스 십 점 오 퍼센트',
            '1+1=2': '일 더하기 일은 이', '1+2=3': '일 더하기 이는 삼',
            '3분의 1': '삼분의 일', '1Gb/s': '초당 일 기가비트', '1GB/s': '초당 일 기가바이트',
            '1.5Mb/s': '초당 일 점 오 메가비트', '12/25일': '십이 월 이십오 일',
            '12/25~12/30까지': '십이 월 이십오 일부터 십이 월 삼십 일까지',
            '1월 1일~2월 1일까지': '일 월 일 일부터 이 월 일 일까지',
            '7강에서 8강': '칠 강에서 팔 강', '+15강': '플러스 십오 강', '2단계': '이 단계',
            '16:10 화면': '십육 대 십 화면', '16:10에': '오후 네 시 십 분에',
            '버전 1.20.4.': '버전 일 점 이십 점 사.', '전적: 2 / 1 / 3': '전적 이 킬 일 데스 삼 어시',
        })

    def test_initials(self):
        self.check_phrases({
            'ㄴㄱㅁ': 'ㄴㄱㅁ', 'ㅈㅁ': '잠만', 'ㅈㅁㅁ': 'ㅈㅁㅁ',
            'ㄹㅇㅋㅋ': '리얼 크크', 'ㄹㅇㅋㅋㅋ': '리얼 크크크',
            'ㅈㄱㅊㅇ': '정글 차이', 'ㅁㄷㅊㅇ': '미드 차이',
            'ㅇㅈ ㄱㄴ ㅆㄱㄴ': '인정 가능 쌉가능', 'ㄷㄷㄷㄷ': '덜덜덜',
        })

    def test_ranges(self):
        self.check_phrases({
            '2~3명': '두세 명', '10~20분': '십 분에서 이십 분',
            '20 ~ 30%': '이십에서 삼십 퍼센트',
            '1~2시간': '한두 시간', '1~2판': '한두 판',
            '1~2분': '일 분에서 이 분', '3~5명': '세 명에서 다섯 명',
            '10-15분': '십 분에서 십오 분', '~~취소~~': '취소',
            '~~1~~2개': '1 두 개', '14~16시': '오후 두 시에서 오후 네 시',
        })

    def test_money_clocks_and_fractional_ranges(self):
        self.check_phrases({
            '5천~1만원': '오천 원에서 만 원', '1만원~2만원': '만 원에서 이만 원',
            '1만 2천원': '만 이천 원', '10~20만 원': '십만 원에서 이십만 원',
            '3,000원 ~ 5,000원': '삼천 원에서 오천 원', '1.5~2.5만원': '만 오천 원에서 이만 오천 원',
            '9시~11시': '아홉 시부터 열한 시까지', '7일~10일': '칠 일부터 십 일까지',
            '9:30~11:30': '아홉 시 삼십 분부터 열한 시 삼십 분까지',
            '2:00 남았어': '이 분 남았어', '0:05 남음': '오 초 남음',
            '9:5에 보자': '아홉 시 오 분에 보자', '3번방': '삼 번 방',
            '1920x1080': '천구백이십 곱하기 천팔십', '1.5~2.5초': '일 점 오 초에서 이 점 오 초',
            '-10~-5도': '영하 십 도에서 영하 오 도', '-5°C~10°C': '영하 오 도에서 십 도',
            '500MB~1GB': '오백 메가바이트에서 일 기가바이트',
            '[공략](https://example.org/a_(b)) 확인': '공략 확인',
        })

    def test_score_and_time(self):
        self.check_phrases({
            '스코어 3:10': '스코어 삼 대 십', '5:5': '오 대 오', '3:2 역전': '삼 대 이 역전',
            '오후 3:10으로 변경': '오후 세 시 십 분으로 변경', '3:10으로 이김': '삼 대 십으로 이김',
            '오전 0시': '오전 열두 시', '오후 13시': '오후 한 시', '오후 12시': '낮 열두 시',
            '14시05분': '오후 두 시 오 분', '2시간30분': '두 시간 삼십 분',
            '1분05초': '일 분 오 초', '2박3일': '이 박 삼 일',
        })

    def test_units_and_names(self):
        self.check_phrases({
            '3.5만원': '삼만 오천 원', '1억 2천만원': '일억 이천만 원',
            '1.5배속': '일 점 오 배속', '30°C': '삼십 도', '170cm': '백칠십 센티미터',
            '60km/h': '육십 킬로미터 퍼 아워', '500ml': '오백 밀리리터', '3층 1등': '삼 층 일 등',
            'RTX 4070': '알티엑스 사공칠공', 'GTX 1660': '지티엑스 일육육공',
            'Wi-Fi SSD USB': '와이파이 에스에스디 유에스비', 'PUBG': '배틀그라운드',
            'Valorant Minecraft': '발로란트 마인크래프트', '2킬 1데스': '이 킬 일 데스',
            '1인분 20렙 30핑': '일 인분 이십 레벨 삼십 핑',
        })

    def test_links_and_emoji(self):
        self.check_phrases({
            '여기https://example.com/test': '여기 링크',
            '<https://example.com>안녕': '링크 안녕',
            'https://example.com,안녕': '링크 안녕',
            '👍🏽👍🏽👍🏻': '좋아요', '<:hi:123><:hi:123>': 'hi',
        })
        self.assertEqual(display_name('[TEAM] 철수🔥'), '철수')
        self.assertLessEqual(len(display_name('가나다라마' * 6)), 16)

    def test_overlong_and_random_input(self):
        rng = random.Random(71)
        chars = '나다ㅎㅏㅈㅁㄱㄴㅅㅊㅌ:~%+-._*?!>|@#0123456789 abc\t\n❤️👍'
        for _ in range(300):
            raw = ''.join(rng.choices(chars, k=rng.randrange(1, 512)))
            self.assertLessEqual(len(message_text(message(raw), False) or ''), 200)
        self.assertEqual(message_text(message('||' + '숨김' * 2000 + '||끝'), False), '스포일러끝')


class ChatSafetyTests(unittest.TestCase):
    def test_password_and_code_conversations_are_read(self):
        for value in ('비밀번호 바꾸자', '인증번호 안 왔어', '비번 까먹음', '비밀번호 설정했어?',
                      '비밀번호: abc', '비번=abcd', 'OTP 1234', '인증번호 123456',
                      '인증\u200b번호123456', '비밀번호는 12345', '일회용 암호 알려줘'):
            with self.subTest(value=value):
                self.assertTrue(message_text(message(value), False))
        self.assertEqual(message_text(message('방 코드 032'), False), '방 코드 영 삼 이')
        self.assertEqual(message_text(message('||비밀번호: abc||'), False), '스포일러')

    def test_tokens_and_webhooks_stay_blocked(self):
        for value in ('https://discord.com/api/webhooks/0/example',
                      'https://discordapp.com/api/v10/webhooks/0/example',
                      'a' * 24 + '.' + 'b' * 6 + '.' + 'c' * 30,
                      'ghp_' + 'x' * 32, 'sk-' + 'x' * 32, 'api_key: example'):
            with self.subTest(value=value):
                self.assertIsNone(message_text(message(value), False))

    def test_attachments_links_and_poll(self):
        msg = message('https://example.org https://example.net')
        picture = NS(content_type='image/png', filename='image.png', is_spoiler=lambda: False)
        msg.attachments = [picture, picture, NS(duration=4, is_spoiler=lambda: False)]
        msg.poll = NS(question='오늘 2시?')
        msg.message_snapshots = [NS(content='원문')]
        self.assertEqual(message_text(msg, False), '링크 두 개 이미지 두 개 음성 메시지 투표 오늘 두 시? 전달된 메시지')

    def test_reply_and_self_mention(self):
        msg = message('<@2> 안녕')
        target = NS(id=2, display_name='민수')
        msg.mentions = [target]
        msg.reference = NS(resolved=NS(author=target))
        self.assertEqual(message_text(msg, True), '민수 님에게 답장, 안녕')
        self.assertEqual(message_text(msg, False), '민수 안녕')
        msg.reference = None
        msg.content = '<@1> 안녕'
        msg.mentions = [msg.author]
        self.assertEqual(message_text(msg, True), '안녕')

    def test_raw_events_without_message_cache(self):
        bot = TTSBot()
        state = bot._connection
        events = []
        state.dispatch = lambda event, *args: events.append(event)
        data = dict(id='123456789012345678', channel_id='223456789012345678', type=0,
                    author=dict(id='333456789012345678', username='가', discriminator='0', avatar=None),
                    attachments=[], embeds=[], edited_timestamp=None, mention_everyone=False,
                    mentions=[], mention_roles=[], pinned=False, tts=False, content='처음')
        state.parse_message_create(data)
        state.parse_message_update(dict(data, content='수정'))
        state.parse_message_delete(data)
        self.assertEqual(events, ['message', 'raw_message_edit', 'raw_message_delete'])
        self.assertFalse(bot.cached_messages)

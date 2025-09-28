import discord
from discord.ext import commands
import gspread
from google.oauth2.service_account import Credentials
import random
import os
import json
import logging
from typing import Optional, Dict, Any, Tuple, List
from dataclasses import dataclass
from functools import wraps
import asyncio
import time
from datetime import datetime, timedelta

# 로깅 설정
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# 상수 정의
class Config:
    SHEET_ID = '1D6yYvO7PTFnwKbuvMuUvjoIkP2n56JU4AH7dkWznn4M'
    SCOPES = ['https://www.googleapis.com/auth/spreadsheets']
    CACHE_TTL = 300  # 5분 캐시
    MAX_RETRIES = 3
    MAX_CACHE_SIZE = 1000  # 최대 캐시 아이템 수

@dataclass
class Character:
    name: str
    ANA: int
    INS: int
    IMA: int
    group: str
    keyward_get: str = ""
    row_number: int = 0  # 스프레드시트 행 번호 저장

@dataclass
class KeywordData:
    keyword: str
    score: int
    type: str
    group: str
    description: str

@dataclass
class HackData:
    keyword: str
    password: str
    description: str
    difficulty: str

@dataclass
class HackStatus:
    character_name: str
    keyword: str
    attempts_used: int
    last_attempt: str
    success: bool
    cooldown_until: str
    current_game_data: str

@dataclass
class JudgmentResult:
    success: bool
    total_score: int
    target_score: int
    roll_detail: str

# 에러 처리 데코레이터
def handle_errors(default_return=None):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                logger.error(f"Error in {func.__name__}: {e}")
                return default_return
        return wrapper
    return decorator

class SheetManager:
    """구글 시트 관리 클래스 - 최적화된 캐싱 및 에러 처리"""
    
    def __init__(self):
        self._sheet = None
        self._member_cache = {}
        self._keyword_cache = {}
        self._special_cache = {}  # 특별 응답 캐시 추가
        self._hack_cache = {}  # 해킹 데이터 캐시 추가
        self._hack_status_cache = {}  # 해킹 상태 캐시 추가
        self._cache_time = 0
        self._column_map = {}  # 동적 컬럼 매핑
    
    def _get_credentials(self):
        """인증 정보 가져오기"""
        creds_json = os.getenv('GOOGLE_CREDENTIALS')
        if creds_json:
            creds_dict = json.loads(creds_json)
            return Credentials.from_service_account_info(creds_dict, scopes=Config.SCOPES)
        else:
            return Credentials.from_service_account_file('credentials.json', scopes=Config.SCOPES)
    
    @handle_errors(default_return=False)
    async def _connect_sheet(self):
        """구글 시트 연결 (재시도 로직 포함)"""
        for attempt in range(Config.MAX_RETRIES):
            try:
                creds = self._get_credentials()
                client = gspread.authorize(creds)
                self._sheet = client.open_by_key(Config.SHEET_ID)
                return True
            except Exception as e:
                logger.warning(f"Sheet connection attempt {attempt + 1} failed: {e}")
                if attempt < Config.MAX_RETRIES - 1:
                    await asyncio.sleep(2 ** attempt)
        return False
    
    def _build_column_map(self, worksheet):
        """동적 컬럼 매핑 생성"""
        try:
            headers = worksheet.row_values(1)
            return {header.lower(): idx + 1 for idx, header in enumerate(headers)}
        except Exception as e:
            logger.error(f"Failed to build column map: {e}")
            return {}
    
    def _cleanup_cache(self):
        """캐시 크기 제한"""
        if len(self._special_cache) > Config.MAX_CACHE_SIZE:
            # 오래된 캐시 항목 절반 제거
            items = list(self._special_cache.items())
            self._special_cache = dict(items[len(items)//2:])
    
    @handle_errors(default_return=False)
    async def _refresh_cache(self):
        """캐시 갱신 - 최적화된 버전"""
        if not self._sheet and not await self._connect_sheet():
            return False
        
        try:
            # Member 데이터 캐시
            member_sheet = self._sheet.worksheet('member')
            self._column_map = self._build_column_map(member_sheet)
            
            member_records = member_sheet.get_all_records()
            self._member_cache = {}
            
            for idx, record in enumerate(member_records, start=2):  # 데이터는 2행부터
                if record.get('name'):
                    character = Character(
                        name=record['name'],
                        ANA=int(record.get('ANA', 0)),
                        INS=int(record.get('INS', 0)),
                        IMA=int(record.get('IMA', 0)),
                        group=record.get('group', ''),
                        keyward_get=record.get('keyward_get', ''),
                        row_number=idx
                    )
                    self._member_cache[character.name.lower()] = character
            
            # Keyword 데이터 캐시
            general_sheet = self._sheet.worksheet('general')
            keyword_records = general_sheet.get_all_records()
            self._keyword_cache = {
                record['keyword'].lower(): KeywordData(
                    keyword=record['keyword'],
                    score=int(record.get('score', 0)),
                    type=record.get('type', '일반'),
                    group=record.get('group', 'common'),
                    description=record.get('description', '')
                ) for record in keyword_records if record.get('keyword')
            }
            
            # Special responses 캐시 (안전한 시트 접근)
            try:
                special_sheet = self._sheet.worksheet('special_responses')
                special_records = special_sheet.get_all_records()
                self._special_cache = {}
                
                for record in special_records:
                    char_name = record.get('character_name', '').lower()
                    keyword = record.get('keyword', '').lower()
                    special_text = record.get('special_text', '')
                    
                    if char_name and keyword and special_text:
                        cache_key = f"{char_name}:{keyword}"
                        self._special_cache[cache_key] = special_text
                        
            except gspread.WorksheetNotFound:
                logger.warning("special_responses 시트가 없습니다. 특별 응답 기능이 비활성화됩니다.")
                self._special_cache = {}
            
            # Hack 데이터 캐시
            try:
                hack_sheet = self._sheet.worksheet('hack')
                hack_records = hack_sheet.get_all_records()
                self._hack_cache = {
                    record['keyword'].lower(): HackData(
                        keyword=record['keyword'],
                        password=record['password'],
                        description=record['description'],
                        difficulty=record.get('difficulty', 'easy')
                    ) for record in hack_records if record.get('keyword')
                }
            except gspread.WorksheetNotFound:
                logger.warning("hack 시트가 없습니다. 해킹 기능이 비활성화됩니다.")
                self._hack_cache = {}
            
            # Hack status 캐시
            try:
                hack_status_sheet = self._sheet.worksheet('hack_status')
                hack_status_records = hack_status_sheet.get_all_records()
                self._hack_status_cache = {}
                
                for record in hack_status_records:
                    char_name = record.get('character_name', '').lower()
                    keyword = record.get('keyword', '').lower()
                    if char_name and keyword:
                        cache_key = f"{char_name}:{keyword}"
                        self._hack_status_cache[cache_key] = HackStatus(
                            character_name=record['character_name'],
                            keyword=record['keyword'],
                            attempts_used=int(record.get('attempts_used', 0)),
                            last_attempt=record.get('last_attempt', ''),
                            success=record.get('success', 'false').lower() == 'true',
                            cooldown_until=record.get('cooldown_until', ''),
                            current_game_data=record.get('current_game_data', '')
                        )
            except gspread.WorksheetNotFound:
                logger.warning("hack_status 시트가 없습니다. 자동 생성됩니다.")
                self._hack_status_cache = {}
            
            self._cache_time = time.time()
            self._cleanup_cache()
            
            logger.info(f"Cache updated: {len(self._member_cache)} members, "
                       f"{len(self._keyword_cache)} keywords, "
                       f"{len(self._special_cache)} special responses, "
                       f"{len(self._hack_cache)} hack targets")
            return True
            
        except Exception as e:
            logger.error(f"Cache refresh failed: {e}")
            return False
    
    async def get_character(self, name: str) -> Optional[Character]:
        """캐릭터 조회 (캐시 사용)"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        return self._member_cache.get(name.lower())
    
    async def get_keyword(self, keyword: str) -> Optional[KeywordData]:
        """키워드 조회 (캐시 사용)"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        return self._keyword_cache.get(keyword.lower())
    
    async def get_special_response(self, character_name: str, keyword: str) -> Optional[str]:
        """특별 응답 조회 (캐시 사용)"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        
        cache_key = f"{character_name.lower()}:{keyword.lower()}"
        return self._special_cache.get(cache_key)
    
    async def get_hack_data(self, keyword: str) -> Optional[HackData]:
        """해킹 데이터 조회 (캐시 사용)"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        return self._hack_cache.get(keyword.lower())
    
    async def get_hack_status(self, character_name: str, keyword: str) -> Optional[HackStatus]:
        """해킹 상태 조회 (캐시 사용)"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        
        cache_key = f"{character_name.lower()}:{keyword.lower()}"
        return self._hack_status_cache.get(cache_key)
    
    def generate_terminal_display(self, words: List[str], word_length: int) -> str:
        """터미널 화면 생성"""
        junk_chars = "!@#$%^&*(){}[]<>?/.,;:+-=_|\\~`"
        lines = []
        
        for i in range(4):  # 4줄 생성
            left_addr = f"0x{(0x09F0 + i*8):04X}"
            right_addr = f"0x{(0x30C7 + i*8):04X}"
            
            # 왼쪽 줄 생성
            if i*2 < len(words):
                word = words[i*2]
                junk_before = ''.join(random.choices(junk_chars, k=4))
                junk_after = ''.join(random.choices(junk_chars, k=12-len(word)))
                left_line = f"{junk_before}{word}{junk_after}"
            else:
                left_line = ''.join(random.choices(junk_chars, k=16))
            
            # 오른쪽 줄 생성
            if i*2+1 < len(words):
                word = words[i*2+1]
                junk_before = ''.join(random.choices(junk_chars, k=6))
                junk_after = ''.join(random.choices(junk_chars, k=10-len(word)))
                right_line = f"{junk_before}{word}{junk_after}"
            else:
                right_line = ''.join(random.choices(junk_chars, k=16))
            
            lines.append(f"{left_addr} {left_line}   {right_addr} {right_line}")
        
        return '\n'.join(lines)
    
    def generate_word_pool(self, target_word: str, difficulty: str, character_name: str, keyword: str) -> List[str]:
        """단어 풀 생성 - 캐릭터별 고정"""
        word_length = len(target_word)
        
        # 시드 생성 (캐릭터명 + 키워드로 고정)
        seed_string = f"{character_name.lower()}_{keyword.lower()}"
        seed_value = hash(seed_string) % (2**32)
        rng = random.Random(seed_value)
        
        if difficulty == 'easy':
            count = 8
            if word_length == 4:
                all_words = [
                    "FIRE", "HACK", "CODE", "BOOT", "QUIT", "SAVE", "LOAD", "LOCK",
                    "DATA", "DISK", "FILE", "MAIN", "ROOT", "USER", "PASS", "WORD",
                    "TERM", "TECH", "GRID", "NODE", "LINK", "PORT", "HOST", "CORE",
                    "BANK", "CHIP", "MESH", "SYNC", "FLOW", "ZONE"
                ]
            else:
                all_words = ["CODES", "BOOTS", "FIRES", "LOADS", "SAVES", "LOCKS"]
        elif difficulty == 'medium':
            count = 10
            if word_length == 5:
                all_words = [
                    "LOGIN", "ADMIN", "USERS", "CACHE", "DEBUG", "ERROR", "MOUNT", "SHELL",
                    "BYTES", "CLEAR", "POWER", "RESET", "ARRAY", "BREAK", "CLASS", "CONST",
                    "ENTER", "FIELD", "GRAPH", "INDEX", "MACRO", "NODES", "ORDER", "PARSE",
                    "QUERY", "RULES", "STACK", "TABLE", "UNION", "VALUE", "WHILE", "XPATH"
                ]
            else:
                all_words = ["LOGINS", "ADMINS", "CACHES", "DEBUGS", "ERRORS", "MOUNTS"]
        else:
            return []  # hard는 단어 풀 사용 안 함
        
        # 타겟 단어 제외하고 선택
        available_words = [w for w in all_words if w != target_word.upper()]
        if len(available_words) < count - 1:
            # 단어가 부족하면 추가 생성
            for i in range(count - 1 - len(available_words)):
                # 간단한 랜덤 단어 생성
                chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                word = ''.join(rng.choices(chars, k=word_length))
                if word not in available_words and word != target_word.upper():
                    available_words.append(word)
        
        # 고정된 순서로 선택
        selected_words = rng.sample(available_words, min(count-1, len(available_words)))
        selected_words.append(target_word.upper())
        
        # 고정된 순서로 섞기
        rng.shuffle(selected_words)
        
        return selected_words
    
    def check_word_match(self, guess: str, target: str) -> tuple:
        """단어 매칭 체크 (글자 일치, 위치 일치)"""
        if len(guess) != len(target):
            return 0, 0
        
        char_matches = sum(1 for g, t in zip(guess, target) if g == t)
        position_matches = char_matches  # 폴아웃에서는 같은 값
        
        return char_matches, position_matches
    
    @handle_errors(default_return=False)
    async def update_character_keywords(self, character: Character, new_keyword: str):
        """캐릭터의 조사한 키워드 목록 업데이트 - 최적화된 버전"""
        try:
            if not self._sheet and not await self._connect_sheet():
                return False
            
            member_sheet = self._sheet.worksheet('member')
            
            # 동적 컬럼 찾기
            keyward_col = self._column_map.get('keyward_get')
            if not keyward_col:
                logger.error("keyward_get 컬럼을 찾을 수 없습니다")
                return False
            
            # 현재 키워드 목록 확인
            keyword_list = [k.strip() for k in character.keyward_get.split(',') if k.strip()]
            
            if new_keyword not in keyword_list:
                keyword_list.append(new_keyword)
                updated_keywords = ','.join(keyword_list)
                
                # 시트 업데이트 (행 번호 사용)
                member_sheet.update_cell(character.row_number, keyward_col, updated_keywords)
                
                # 캐시 업데이트
                character.keyward_get = updated_keywords
                
                logger.info(f"Updated keywords for {character.name}: {updated_keywords}")
            
            return True
            
        except Exception as e:
            logger.error(f"Failed to update keywords for {character.name}: {e}")
            return False

class JudgmentEngine:
    """판정 엔진 - 모든 판정 로직 통합"""
    
    @staticmethod
    def roll_d6() -> int:
        return random.randint(1, 6)
    
    @classmethod
    def stat_judgment(cls, character: Character, stat_name: str) -> JudgmentResult:
        """능력치 판정"""
        stat_mapping = {'통찰': 'ANA', '분석': 'INS', '상상력': 'IMA'}
        stat_attr = stat_mapping.get(stat_name)
        
        if not stat_attr:
            raise ValueError(f"Invalid stat: {stat_name}")
        
        stat_value = getattr(character, stat_attr)
        dice_roll = cls.roll_d6()
        total_roll = dice_roll * stat_value
        
        # 판정 기준
        if total_roll >= stat_value * 5:
            result = "성공"
        elif total_roll >= stat_value * 3:
            result = "일부 성공"
        else:
            result = "실패"
        
        return JudgmentResult(
            success=result != "실패",
            total_score=total_roll,
            target_score=0,
            roll_detail=f"{stat_name} {stat_value} × D6({dice_roll}) = {total_roll} → {result}"
        )
    
    @classmethod
    def keyword_judgment(cls, character: Character, keyword_data: KeywordData) -> JudgmentResult:
        """키워드 판정"""
        # 기본 판정값
        ana_roll = cls.roll_d6()
        ins_roll = cls.roll_d6()
        ima_roll = cls.roll_d6()
        
        base_score = (character.ANA * ana_roll + 
                      character.INS * ins_roll + 
                      character.IMA * ima_roll)
        
        # 타입별 가중치
        bonus_score = 0
        bonus_detail = ""
        
        if keyword_data.type.upper() in ['ANA', 'INS', 'IMA']:
            stat_value = getattr(character, keyword_data.type.upper())
            bonus_roll = cls.roll_d6()
            bonus_score = stat_value * bonus_roll
            bonus_detail = f" + {keyword_data.type.upper()}({stat_value}×{bonus_roll})"
        
        total_score = base_score + bonus_score
        
        # 고정 점수 기준 판정 (어려운 난이도)
        if total_score <= 15:
            result = "실패"
            success = False
        elif total_score <= 22:
            result = "부분 성공"
            success = True
        else:
            result = "성공"
            success = True
        
        roll_detail = (f"ANA({character.ANA}×{ana_roll}) + "
                      f"INS({character.INS}×{ins_roll}) + "
                      f"IMA({character.IMA}×{ima_roll}){bonus_detail} = {total_score} → {result}")
        
        return JudgmentResult(
            success=success,
            total_score=total_score,
            target_score=keyword_data.score,
            roll_detail=roll_detail
        )

class TRPGBot:
    """통합 TRPG 봇 클래스 - 최종 최적화 버전"""
    
    def __init__(self):
        self.sheet_manager = SheetManager()
        self.judgment_engine = JudgmentEngine()
        
        intents = discord.Intents.default()
        intents.message_content = True
        self.bot = commands.Bot(command_prefix='!', intents=intents)
        
        self._setup_events()
    
    def _setup_events(self):
        """이벤트 핸들러 설정"""
        
        @self.bot.event
        async def on_ready():
            logger.info('아이디어에 대한 아이디어')
            await self.sheet_manager._refresh_cache()
        
        @self.bot.event
        async def on_message(message):
            if message.author.bot or self.bot.user not in message.mentions:
                return
            
            await self._handle_message(message)
    
    async def _handle_message(self, message):
        """메시지 처리 라우터"""
        content = message.content.lower()
        words = [word for word in message.content.split() if not word.startswith('<@')]
        username = message.author.display_name
        
        # 능력치 판정 확인
        stat_keywords = ['통찰', '분석', '상상력']
        for stat in stat_keywords:
            if stat in content:
                await self._handle_stat_judgment(message, username, stat)
                return
        
        # 키워드 검색 또는 해킹
        if words:
            if words[0] == "인프라" and len(words) > 1 and words[1] == "해킹":
                await self._handle_hack_menu(message, username)
            elif len(words) > 1 and words[0] == "해킹":
                await self._handle_hack_command(message, username, words[1])
            else:
                await self._handle_keyword_search(message, username, words[0])
    
    @handle_errors()
    async def _handle_stat_judgment(self, message, username: str, stat_name: str):
        """능력치 판정 처리"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        try:
            result = self.judgment_engine.stat_judgment(character, stat_name)
            emoji_map = {"성공": "🟢", "일부 성공": "🟡", "실패": "🔴"}
            emoji = emoji_map.get(result.roll_detail.split(' → ')[-1], "⚪")
            
            response = f"{stat_name} 🎲 {result.roll_detail} {emoji}"
            await message.reply(response)
    
    @handle_errors()
    async def _handle_hack_menu(self, message, username: str):
        """해킹 메뉴 표시"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        # 해킹 가능한 대상 목록 표시
        hack_targets = []
        for keyword, hack_data in self.sheet_manager._hack_cache.items():
            hack_targets.append(hack_data.keyword)
        
        if not hack_targets:
            await message.reply("❌ 해킹 가능한 대상이 없습니다.")
            return
        
        target_list = " / ".join(hack_targets)
        response = f"🔒 **해킹 가능한 대상:**\n{target_list}\n\n사용법: @봇 해킹 [대상명]"
        await message.reply(response)
    
    @handle_errors()
    async def _handle_hack_command(self, message, username: str, target: str):
        """해킹 명령 처리"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        # 해킹 대상 확인
        hack_data = await self.sheet_manager.get_hack_data(target)
        if not hack_data:
            await message.reply(f"❌ '{target}' 해킹 대상을 찾을 수 없습니다.")
            return
        
        # 해킹 상태 확인
        hack_status = await self.sheet_manager.get_hack_status(character.name, hack_data.keyword)
        
        # 이미 성공한 경우
        if hack_status and hack_status.success:
            await message.reply(hack_data.description)
            return
        
        # 쿨다운 확인
        if hack_status and hack_status.cooldown_until:
            try:
                cooldown_time = datetime.fromisoformat(hack_status.cooldown_until)
                if datetime.now() < cooldown_time:
                    remaining = cooldown_time - datetime.now()
                    hours = int(remaining.total_seconds() // 3600)
                    minutes = int((remaining.total_seconds() % 3600) // 60)
                    
                    response = ("🔒 THE VAULT TERMINAL\n"
                              "TERMINAL LOCKED\n"
                              "PLEASE CONTACT AN ADMINISTRATOR\n"
                              f"(retry available in {hours}h {minutes}m)")
                    await message.reply(response)
                    return
            except:
                pass  # 날짜 파싱 실패시 계속 진행
        
        # 새 게임 시작 또는 기존 게임 계속
        if not hack_status or not hack_status.current_game_data:
            await self._start_new_hack_game(message, character, hack_data)
        else:
            await self._continue_hack_game(message, character, hack_data, hack_status)
    
    async def _start_new_hack_game(self, message, character: Character, hack_data: HackData):
        """새 해킹 게임 시작"""
        if hack_data.difficulty == 'hard':
            # Hard: 문장 입력
            attempts = 3
            response = ("🔒 THE VAULT TERMINAL\n"
                       "ENTER PASSWORD NOW\n"
                       f"{attempts} attempt(s) left: " + "■" * attempts)
            
            game_data = {
                "target": hack_data.password,
                "attempts_left": attempts,
                "difficulty": "hard"
            }
        else:
            # Easy/Medium: 단어 선택
            attempts = 5 if hack_data.difficulty == 'easy' else 4
            word_length = len(hack_data.password)
            words = self.sheet_manager.generate_word_pool(hack_data.password, hack_data.difficulty, character.name, hack_data.keyword)
            terminal_display = self.sheet_manager.generate_terminal_display(words, word_length)
            
            response = (f"🔒 THE VAULT TERMINAL\n"
                       f"ENTER PASSWORD NOW\n"
                       f"{word_length}글자 패스워드\n"
                       f"{attempts} attempt(s) left: " + "■" * attempts + "\n\n"
                       f"```\n{terminal_display}\n```")
            
            game_data = {
                "target": hack_data.password,
                "words": words,
                "attempts_left": attempts,
                "difficulty": hack_data.difficulty,
                "terminal_display": terminal_display
            }
        
        # 게임 상태 저장
        await self._save_hack_status(character.name, hack_data.keyword, 0, False, "", json.dumps(game_data))
        await message.reply(response)
    
    async def _continue_hack_game(self, message, character: Character, hack_data: HackData, hack_status: HackStatus):
        """기존 해킹 게임 계속"""
        try:
            game_data = json.loads(hack_status.current_game_data)
        except:
            await self._start_new_hack_game(message, character, hack_data)
            return
        
        if game_data["difficulty"] == "hard":
            response = ("🔒 THE VAULT TERMINAL\n"
                       "ENTER PASSWORD NOW\n"
                       f"{game_data['attempts_left']} attempt(s) left: " + "■" * game_data["attempts_left"])
        else:
            response = (f"🔒 THE VAULT TERMINAL\n"
                       f"ENTER PASSWORD NOW\n"
                       f"{len(game_data['target'])}글자 패스워드\n"
                       f"{game_data['attempts_left']} attempt(s) left: " + "■" * game_data["attempts_left"] + "\n\n"
                       f"```\n{game_data['terminal_display']}\n```")
        
        await message.reply(response)
    
    async def _save_hack_status(self, character_name: str, keyword: str, attempts_used: int, 
                               success: bool, cooldown_until: str, current_game_data: str):
        """해킹 상태 저장"""
        # 여기서는 간단히 캐시만 업데이트 (실제로는 스프레드시트에도 저장해야 함)
        cache_key = f"{character_name.lower()}:{keyword.lower()}"
        self.sheet_manager._hack_status_cache[cache_key] = HackStatus(
            character_name=character_name,
            keyword=keyword,
            attempts_used=attempts_used,
            last_attempt=datetime.now().isoformat(),
            success=success,
            cooldown_until=cooldown_until,
            current_game_data=current_game_data
        )
            
        except ValueError as e:
            await message.reply(f"❌ {str(e)}")
    
    @handle_errors()
    async def _handle_keyword_search(self, message, username: str, keyword: str):
        """키워드 검색 처리"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        keyword_data = await self.sheet_manager.get_keyword(keyword)
        if not keyword_data:
            await message.reply(f"❌ '{keyword}' 키워드를 찾을 수 없습니다.")
            return
        
        # 그룹 권한 확인
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            await message.reply("🤔 생각나지 않는다.")
            return
        
        # 판정 실행
        result = self.judgment_engine.keyword_judgment(character, keyword_data)
        
        if result.success:
            # 키워드 기록
            await self.sheet_manager.update_character_keywords(character, keyword_data.keyword)
            
            # 기본 설명
            response = keyword_data.description
            
            # 특별 응답 확인
            special_text = await self.sheet_manager.get_special_response(character.name, keyword)
            if special_text:
                response += f"\n\n{special_text}"
        else:
            response = "🤷‍♂️ 생각나는 게 없다."
        
        await message.reply(response)
    
    def run(self, token: str):
        """봇 실행"""
        self.bot.run(token)

# 메인 실행
if __name__ == "__main__":
    bot_token = os.getenv('DISCORD_TOKEN')
    if not bot_token:
        logger.error("DISCORD_TOKEN 환경변수가 설정되지 않았습니다!")
        exit(1)
    
    trpg_bot = TRPGBot()
    trpg_bot.run(bot_token)
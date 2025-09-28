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
import re

# 로깅 설정
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# 상수 정의
class Config:
    SHEET_ID = '1D6yYvO7PTFnwKbuvMuUvjoIkP2n56JU4AH7dkWznn4M'
    SCOPES = ['https://www.googleapis.com/auth/spreadsheets']
    CACHE_TTL = 5  # 5분 캐시
    MAX_RETRIES = 3
    MAX_CACHE_SIZE = 1000
    HACK_COOLDOWN_HOURS = 3

@dataclass
class Character:
    name: str
    ANA: int
    INS: int
    IMA: int
    group: str
    keyward_get: str = ""
    row_number: int = 0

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
    row_number: int = 0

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
    """구글 시트 관리 클래스"""
    
    def __init__(self):
        self._sheet = None
        self._member_cache = {}
        self._keyword_cache = {}
        self._special_cache = {}
        self._hack_cache = {}
        self._hack_status_cache = {}
        self._cache_time = 0
        self._column_maps = {}
    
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
        """구글 시트 연결"""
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
        """컬럼 매핑 생성"""
        try:
            headers = worksheet.row_values(1)
            return {str(header).lower().strip(): idx + 1 for idx, header in enumerate(headers) if header}
        except Exception as e:
            logger.error(f"Failed to build column map: {e}")
            return {}
    
    def _ensure_hack_status_sheet(self):
        """hack_status 시트 생성 (없는 경우)"""
        try:
            return self._sheet.worksheet('hack_status')
        except gspread.WorksheetNotFound:
            logger.info("Creating hack_status sheet...")
            headers = ['character_name', 'keyword', 'attempts_used', 'last_attempt', 
                      'success', 'cooldown_until', 'current_game_data']
            worksheet = self._sheet.add_worksheet(title='hack_status', rows=1000, cols=len(headers))
            worksheet.update('A1:G1', [headers])
            return worksheet
    
    def _cleanup_cache(self):
        """캐시 크기 제한"""
        for cache in [self._special_cache, self._hack_status_cache]:
            if len(cache) > Config.MAX_CACHE_SIZE:
                items = list(cache.items())
                cache.clear()
                cache.update(dict(items[len(items)//2:]))
    
    @handle_errors(default_return=False)
    async def _refresh_cache(self):
        """캐시 갱신 - 안전한 문자열 변환"""
        if not self._sheet and not await self._connect_sheet():
            return False
        
        try:
            # Member 데이터
            member_sheet = self._sheet.worksheet('member')
            self._column_maps['member'] = self._build_column_map(member_sheet)
            member_records = member_sheet.get_all_records()
            self._member_cache = {}
            
            for idx, record in enumerate(member_records, start=2):
                name = str(record.get('name', '')).strip()
                if name:
                    character = Character(
                        name=name,
                        ANA=int(record.get('ANA', 0)) if str(record.get('ANA', 0)).isdigit() else 0,
                        INS=int(record.get('INS', 0)) if str(record.get('INS', 0)).isdigit() else 0,
                        IMA=int(record.get('IMA', 0)) if str(record.get('IMA', 0)).isdigit() else 0,
                        group=str(record.get('group', '')).strip(),
                        keyward_get=str(record.get('keyward_get', '')).strip(),
                        row_number=idx
                    )
                    self._member_cache[character.name.lower()] = character
            
            # Keyword 데이터
            general_sheet = self._sheet.worksheet('general')
            keyword_records = general_sheet.get_all_records()
            self._keyword_cache = {}
            
            for record in keyword_records:
                keyword = str(record.get('keyword', '')).strip()
                if keyword:
                    self._keyword_cache[keyword.lower()] = KeywordData(
                        keyword=keyword,
                        score=int(record.get('score', 0)) if str(record.get('score', 0)).isdigit() else 0,
                        type=str(record.get('type', '일반')).strip(),
                        group=str(record.get('group', 'common')).strip(),
                        description=str(record.get('description', '')).strip()
                    )
            
            # Special responses
            try:
                special_sheet = self._sheet.worksheet('special_responses')
                special_records = special_sheet.get_all_records()
                self._special_cache = {}
                
                for record in special_records:
                    char_name = str(record.get('character_name', '')).lower().strip()
                    keyword = str(record.get('keyword', '')).lower().strip()
                    special_text = str(record.get('special_text', '')).strip()
                    
                    if char_name and keyword and special_text:
                        cache_key = f"{char_name}:{keyword}"
                        self._special_cache[cache_key] = special_text
            except gspread.WorksheetNotFound:
                logger.warning("special_responses 시트가 없습니다.")
                self._special_cache = {}
            
            # Hack 데이터
            try:
                hack_sheet = self._sheet.worksheet('hack')
                hack_records = hack_sheet.get_all_records()
                self._hack_cache = {}
                
                for record in hack_records:
                    keyword = str(record.get('keyword', '')).strip()
                    if keyword:
                        self._hack_cache[keyword.lower()] = HackData(
                            keyword=keyword,
                            password=str(record.get('password', '')).upper().strip(),
                            description=str(record.get('description', '')).strip(),
                            difficulty=str(record.get('difficulty', 'easy')).lower().strip()
                        )
            except gspread.WorksheetNotFound:
                logger.warning("hack 시트가 없습니다.")
                self._hack_cache = {}
            
            # Hack status
            try:
                hack_status_sheet = self._ensure_hack_status_sheet()
                self._column_maps['hack_status'] = self._build_column_map(hack_status_sheet)
                hack_status_records = hack_status_sheet.get_all_records()
                self._hack_status_cache = {}
                
                for idx, record in enumerate(hack_status_records, start=2):
                    char_name = str(record.get('character_name', '')).lower().strip()
                    keyword = str(record.get('keyword', '')).lower().strip()
                    if char_name and keyword:
                        cache_key = f"{char_name}:{keyword}"
                        self._hack_status_cache[cache_key] = HackStatus(
                            character_name=str(record.get('character_name', '')).strip(),
                            keyword=str(record.get('keyword', '')).strip(),
                            attempts_used=int(record.get('attempts_used', 0)) if str(record.get('attempts_used', 0)).isdigit() else 0,
                            last_attempt=str(record.get('last_attempt', '')).strip(),
                            success=str(record.get('success', 'false')).lower().strip() == 'true',
                            cooldown_until=str(record.get('cooldown_until', '')).strip(),
                            current_game_data=str(record.get('current_game_data', '')).strip(),
                            row_number=idx
                        )
            except Exception as e:
                logger.error(f"hack_status 로딩 실패: {e}")
                self._hack_status_cache = {}
            
            self._cache_time = time.time()
            self._cleanup_cache()
            
            logger.info(f"Cache updated: {len(self._member_cache)} members, "
                       f"{len(self._keyword_cache)} keywords, "
                       f"{len(self._hack_cache)} hack targets")
            return True
            
        except Exception as e:
            logger.error(f"Cache refresh failed: {e}")
            return False
    
    async def get_character(self, name: str) -> Optional[Character]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        return self._member_cache.get(str(name).lower().strip())
    
    async def get_keyword(self, keyword: str) -> Optional[KeywordData]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        return self._keyword_cache.get(str(keyword).lower().strip())
    
    async def get_special_response(self, character_name: str, keyword: str) -> Optional[str]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        cache_key = f"{str(character_name).lower().strip()}:{str(keyword).lower().strip()}"
        return self._special_cache.get(cache_key)
    
    async def get_hack_data(self, keyword: str) -> Optional[HackData]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        return self._hack_cache.get(str(keyword).lower().strip())
    
    async def get_hack_status(self, character_name: str, keyword: str) -> Optional[HackStatus]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self._refresh_cache()
        cache_key = f"{str(character_name).lower().strip()}:{str(keyword).lower().strip()}"
        return self._hack_status_cache.get(cache_key)
    
    def generate_word_pool(self, target_word: str, difficulty: str, character_name: str, keyword: str) -> List[str]:
        """캐릭터별 고정 단어 풀 생성"""
        word_length = len(target_word)
        seed_string = f"{str(character_name).lower().strip()}_{str(keyword).lower().strip()}"
        seed_value = abs(hash(seed_string)) % (2**31)
        rng = random.Random(seed_value)
        
        if difficulty == 'easy':
            count = 8
            all_words = [
                "FIRE", "HACK", "CODE", "BOOT", "QUIT", "SAVE", "LOAD", "LOCK",
                "DATA", "DISK", "FILE", "MAIN", "ROOT", "USER", "PASS", "WORD",
                "TERM", "TECH", "GRID", "NODE", "LINK", "PORT", "HOST", "CORE",
                "BANK", "CHIP", "MESH", "SYNC", "FLOW", "ZONE", "PATH", "WORK"
            ]
        elif difficulty == 'medium':
            count = 10
            all_words = [
                "LOGIN", "ADMIN", "USERS", "CACHE", "DEBUG", "ERROR", "MOUNT", "SHELL",
                "BYTES", "CLEAR", "POWER", "RESET", "ARRAY", "BREAK", "CLASS", "CONST",
                "ENTER", "FIELD", "GRAPH", "INDEX", "MACRO", "NODES", "ORDER", "PARSE",
                "QUERY", "RULES", "STACK", "TABLE", "UNION", "VALUE", "WHILE", "XPATH"
            ]
        else:
            return []
        
        # 같은 길이의 단어만 필터링
        same_length_words = [w for w in all_words if len(w) == word_length and w != target_word.upper()]
        
        if len(same_length_words) < count - 1:
            # 부족하면 랜덤 생성
            chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
            while len(same_length_words) < count - 1:
                word = ''.join(rng.choices(chars, k=word_length))
                if word not in same_length_words and word != target_word.upper():
                    same_length_words.append(word)
        
        selected_words = rng.sample(same_length_words, min(count-1, len(same_length_words)))
        selected_words.append(target_word.upper())
        rng.shuffle(selected_words)
        
        return selected_words
    
    def generate_terminal_display(self, words: List[str]) -> str:
        """터미널 화면 생성"""
        if not words:
            return "ERROR: NO DATA"
        
        junk_chars = "!@#$%^&*(){}[]<>?/.,;:+-=_|\\~`"
        lines = []
        rng = random.Random(42)  # 고정 시드로 일관된 화면
        
        for i in range(4):
            left_addr = f"0x{(0x09F0 + i*8):04X}"
            right_addr = f"0x{(0x30C7 + i*8):04X}"
            
            # 왼쪽 줄
            if i*2 < len(words):
                word = words[i*2]
                junk_before = ''.join(rng.choices(junk_chars, k=4))
                junk_after = ''.join(rng.choices(junk_chars, k=max(1, 12-len(word))))
                left_line = f"{junk_before}{word}{junk_after}"[:16]
            else:
                left_line = ''.join(rng.choices(junk_chars, k=16))
            
            # 오른쪽 줄
            if i*2+1 < len(words):
                word = words[i*2+1]
                junk_before = ''.join(rng.choices(junk_chars, k=6))
                junk_after = ''.join(rng.choices(junk_chars, k=max(1, 10-len(word))))
                right_line = f"{junk_before}{word}{junk_after}"[:16]
            else:
                right_line = ''.join(rng.choices(junk_chars, k=16))
            
            lines.append(f"{left_addr} {left_line}   {right_addr} {right_line}")
        
        return '\n'.join(lines)
    
    def check_word_match(self, guess: str, target: str) -> tuple:
        """단어 매칭 체크"""
        if len(guess) != len(target):
            return 0, 0
        
        char_matches = sum(1 for g, t in zip(str(guess).upper(), str(target).upper()) if g == t)
        return char_matches, char_matches
    
    @handle_errors(default_return=False)
    async def update_character_keywords(self, character: Character, new_keyword: str):
        """키워드 목록 업데이트"""
        try:
            if not self._sheet and not await self._connect_sheet():
                return False
            
            member_sheet = self._sheet.worksheet('member')
            keyward_col = self._column_maps['member'].get('keyward_get')
            if not keyward_col:
                logger.error("keyward_get 컬럼을 찾을 수 없습니다")
                return False
            
            keyword_list = [k.strip() for k in str(character.keyward_get).split(',') if k.strip()]
            
            if str(new_keyword).strip() not in keyword_list:
                keyword_list.append(str(new_keyword).strip())
                updated_keywords = ','.join(keyword_list)
                
                member_sheet.update_cell(character.row_number, keyward_col, updated_keywords)
                character.keyward_get = updated_keywords
                logger.info(f"Updated keywords for {character.name}: {updated_keywords}")
            
            return True
        except Exception as e:
            logger.error(f"Failed to update keywords: {e}")
            return False
    
    @handle_errors(default_return=False)
    async def save_hack_status(self, hack_status: HackStatus):
        """해킹 상태 저장"""
        try:
            if not self._sheet and not await self._connect_sheet():
                return False
            
            hack_status_sheet = self._ensure_hack_status_sheet()
            
            data = [
                str(hack_status.character_name),
                str(hack_status.keyword),
                str(hack_status.attempts_used),
                str(hack_status.last_attempt),
                str(hack_status.success).lower(),
                str(hack_status.cooldown_until),
                str(hack_status.current_game_data)
            ]
            
            if hack_status.row_number > 0:
                # 기존 행 업데이트
                hack_status_sheet.update(f'A{hack_status.row_number}:G{hack_status.row_number}', [data])
            else:
                # 새 행 추가
                hack_status_sheet.append_row(data)
                hack_status.row_number = len(hack_status_sheet.get_all_values())
            
            # 캐시 업데이트
            cache_key = f"{str(hack_status.character_name).lower()}:{str(hack_status.keyword).lower()}"
            self._hack_status_cache[cache_key] = hack_status
            
            return True
        except Exception as e:
            logger.error(f"Failed to save hack status: {e}")
            return False

class JudgmentEngine:
    """판정 엔진"""
    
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
        ana_roll = cls.roll_d6()
        ins_roll = cls.roll_d6()
        ima_roll = cls.roll_d6()
        
        base_score = (character.ANA * ana_roll + 
                      character.INS * ins_roll + 
                      character.IMA * ima_roll)
        
        bonus_score = 0
        bonus_detail = ""
        
        if keyword_data.type.upper() in ['ANA', 'INS', 'IMA']:
            stat_value = getattr(character, keyword_data.type.upper())
            bonus_roll = cls.roll_d6()
            bonus_score = stat_value * bonus_roll
            bonus_detail = f" + {keyword_data.type.upper()}({stat_value}×{bonus_roll})"
        
        total_score = base_score + bonus_score
        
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
    """통합 TRPG 봇"""
    
    def __init__(self):
        self.sheet_manager = SheetManager()
        self.judgment_engine = JudgmentEngine()
        
        intents = discord.Intents.default()
        intents.message_content = True
        self.bot = commands.Bot(command_prefix='!', intents=intents)
        
        self._setup_events()
    
    def _setup_events(self):
        @self.bot.event
        async def on_ready():
            logger.info('아이디어에 대한 아이디어')
            await self.sheet_manager._refresh_cache()
        
        @self.bot.event
        async def on_message(message):
            if message.author.bot or self.bot.user not in message.mentions:
                return
            
            await self._handle_message(message)
    
    def _parse_message(self, content: str) -> Dict[str, Any]:
        """메시지 파싱"""
        content = str(content).strip()
        words = [word for word in content.split() if not word.startswith('<@')]
        
        result = {
            'type': 'unknown',
            'stat': None,
            'keyword': None,
            'hack_target': None,
            'hack_guess': None
        }
        
        content_lower = content.lower()
        
        # 능력치 판정 체크
        for stat in ['통찰', '분석', '상상력']:
            if stat in content_lower:
                result['type'] = 'stat_judgment'
                result['stat'] = stat
                return result
        
        # 해킹 명령 체크
        if len(words) >= 2:
            if words[0] == "인프라" and words[1] == "해킹":
                result['type'] = 'hack_menu'
                return result
            elif words[0] == "해킹":
                if len(words) == 2:
                    result['type'] = 'hack_start'
                    result['hack_target'] = words[1]
                else:
                    result['type'] = 'hack_guess'
                    result['hack_guess'] = ' '.join(words[1:])
                return result
        
        # 일반 키워드 검색
        if words:
            result['type'] = 'keyword_search'
            result['keyword'] = words[0]
        
        return result
    
    async def _handle_message(self, message):
        """메시지 처리"""
        parsed = self._parse_message(message.content)
        username = str(message.author.display_name)
        
        if parsed['type'] == 'stat_judgment':
            await self._handle_stat_judgment(message, username, parsed['stat'])
        elif parsed['type'] == 'hack_menu':
            await self._handle_hack_menu(message, username)
        elif parsed['type'] == 'hack_start':
            await self._handle_hack_start(message, username, parsed['hack_target'])
        elif parsed['type'] == 'hack_guess':
            await self._handle_hack_guess(message, username, parsed['hack_guess'])
        elif parsed['type'] == 'keyword_search':
            await self._handle_keyword_search(message, username, parsed['keyword'])
    
    @handle_errors()
    async def _handle_stat_judgment(self, message, username: str, stat_name: str):
        """능력치 판정"""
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
        except ValueError as e:
            await message.reply(f"❌ {str(e)}")
    
    @handle_errors()
    async def _handle_keyword_search(self, message, username: str, keyword: str):
        """키워드 검색"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        keyword_data = await self.sheet_manager.get_keyword(keyword)
        if not keyword_data:
            await message.reply(f"❌ '{keyword}' 키워드를 찾을 수 없습니다.")
            return
        
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            await message.reply("🤔 생각나지 않는다.")
            return
        
        result = self.judgment_engine.keyword_judgment(character, keyword_data)
        
        if result.success:
            await self.sheet_manager.update_character_keywords(character, keyword_data.keyword)
            response = keyword_data.description
            
            special_text = await self.sheet_manager.get_special_response(character.name, keyword)
            if special_text:
                response += f"\n\n{special_text}"
        else:
            response = "🤷‍♂️ 생각나는 게 없다."
        
        await message.reply(response)
    
    @handle_errors()
    async def _handle_hack_menu(self, message, username: str):
        """해킹 메뉴"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        hack_targets = list(self.sheet_manager._hack_cache.keys())
        if not hack_targets:
            await message.reply("❌ 해킹 가능한 대상이 없습니다.")
            return
        
        target_list = " / ".join([self.sheet_manager._hack_cache[k].keyword for k in hack_targets])
        response = f"🔒 **해킹 가능한 대상:**\n{target_list}\n\n사용법: @봇 해킹 [대상명]"
        await message.reply(response)
    
    @handle_errors()
    async def _handle_hack_start(self, message, username: str, target: str):
        """해킹 시작"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        hack_data = await self.sheet_manager.get_hack_data(target)
        if not hack_data:
            await message.reply(f"❌ '{target}' 해킹 대상을 찾을 수 없습니다.")
            return
        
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
            except ValueError:
                pass  # 날짜 파싱 실패시 계속 진행
        
        # 새 게임 시작
        await self._start_new_hack_game(message, character, hack_data)
    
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
            words = self.sheet_manager.generate_word_pool(
                hack_data.password, hack_data.difficulty, character.name, hack_data.keyword
            )
            terminal_display = self.sheet_manager.generate_terminal_display(words)
            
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
        hack_status = HackStatus(
            character_name=character.name,
            keyword=hack_data.keyword,
            attempts_used=0,
            last_attempt=datetime.now().isoformat(),
            success=False,
            cooldown_until="",
            current_game_data=json.dumps(game_data)
        )
        
        await self.sheet_manager.save_hack_status(hack_status)
        await message.reply(response)
    
    @handle_errors()
    async def _handle_hack_guess(self, message, username: str, guess: str):
        """해킹 추측 처리"""
        character = await self.sheet_manager.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        # 현재 진행 중인 게임 찾기
        current_game = None
        current_hack_data = None
        
        for keyword, hack_data in self.sheet_manager._hack_cache.items():
            hack_status = await self.sheet_manager.get_hack_status(character.name, hack_data.keyword)
            if hack_status and hack_status.current_game_data and not hack_status.success:
                try:
                    game_data = json.loads(hack_status.current_game_data)
                    if game_data.get("attempts_left", 0) > 0:
                        current_game = hack_status
                        current_hack_data = hack_data
                        break
                except:
                    continue
        
        if not current_game or not current_hack_data:
            await message.reply("❌ 진행 중인 해킹 게임이 없습니다. `@봇 인프라 해킹`으로 새 게임을 시작하세요.")
            return
        
        try:
            game_data = json.loads(current_game.current_game_data)
        except:
            await message.reply("❌ 게임 데이터가 손상되었습니다. 새 게임을 시작하세요.")
            return
        
        target = str(game_data["target"]).strip()
        attempts_left = int(game_data["attempts_left"])
        
        # 정답 확인
        if str(guess).upper().strip() == target.upper():
            # 성공!
            current_game.success = True
            current_game.current_game_data = ""
            current_game.last_attempt = datetime.now().isoformat()
            
            await self.sheet_manager.save_hack_status(current_game)
            
            response = (f"🔒 THE VAULT TERMINAL\n"
                       f"> {str(guess).upper()}\n"
                       f"> ACCESS GRANTED\n\n"
                       f"{current_hack_data.description}")
            await message.reply(response)
            return
        
        # 틀림 - 시도 횟수 감소
        attempts_left -= 1
        game_data["attempts_left"] = attempts_left
        
        if attempts_left <= 0:
            # 시도 횟수 소진
            cooldown_time = datetime.now() + timedelta(hours=Config.HACK_COOLDOWN_HOURS)
            current_game.cooldown_until = cooldown_time.isoformat()
            current_game.current_game_data = ""
            current_game.attempts_used = (5 if current_hack_data.difficulty == 'easy' else 
                                        4 if current_hack_data.difficulty == 'medium' else 3)
            current_game.last_attempt = datetime.now().isoformat()
            
            await self.sheet_manager.save_hack_status(current_game)
            
            response = ("🔒 THE VAULT TERMINAL\n"
                       "TERMINAL LOCKED\n"
                       "PLEASE CONTACT AN ADMINISTRATOR\n"
                       f"(retry available in {Config.HACK_COOLDOWN_HOURS}h 0m)")
            await message.reply(response)
            return
        
        # 힌트 제공 (easy/medium만)
        if game_data["difficulty"] != "hard":
            char_matches, pos_matches = self.sheet_manager.check_word_match(guess, target)
            
            response = (f"🔒 THE VAULT TERMINAL\n"
                       f"> {str(guess).upper()}\n"
                       f"> {char_matches}/{len(target)} 글자 일치, 올바른 위치: {pos_matches}개\n"
                       f"> {attempts_left} attempt(s) left: " + "■" * attempts_left + "\n\n"
                       f"```\n{game_data['terminal_display']}\n```")
        else:
            # Hard 난이도는 힌트 없음
            response = (f"🔒 THE VAULT TERMINAL\n"
                       f"> INCORRECT PASSWORD\n"
                       f"> {attempts_left} attempt(s) left: " + "■" * attempts_left)
        
        # 게임 상태 업데이트
        current_game.current_game_data = json.dumps(game_data)
        current_game.last_attempt = datetime.now().isoformat()
        await self.sheet_manager.save_hack_status(current_game)
        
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


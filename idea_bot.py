"""
IDEA TRPG 판정 봇
- 통합 판정 시스템
- 키워드 검색 시스템
- 최적화된 캐싱 및 데이터 관리
"""

import discord
from discord.ext import commands
import gspread
from google.oauth2.service_account import Credentials
import random
import os
import json
import logging
from typing import Optional, Dict, Tuple
from dataclasses import dataclass
from functools import lru_cache
import asyncio
import time

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# 상수
class Config:
    SHEET_ID = '1D6yYvO7PTFnwKbuvMuUvjoIkP2n56JU4AH7dkWznn4M'
    SCOPES = ['https://www.googleapis.com/auth/spreadsheets']
    CACHE_TTL = 30  # 30초 캐시 (개발/테스트용)
    MAX_RETRIES = 3
    RETRY_DELAY = 1

# 데이터 클래스
@dataclass(frozen=True, slots=True)
class Character:
    name: str
    ANA: int
    INS: int
    IMA: int
    group: str
    keyward_get: str
    row_number: int

@dataclass(frozen=True, slots=True)
class KeywordData:
    keyword: str
    score: int
    type: str
    group: str
    description: str

@dataclass
class JudgmentResult:
    success: bool
    total_score: int
    roll_detail: str
    result_text: str

class SheetCache:
    """효율적인 구글 시트 캐싱 시스템"""
    
    __slots__ = ('_sheet', '_member_cache', '_keyword_cache', '_special_cache', 
                 '_cache_time', '_column_maps', '_lock')
    
    def __init__(self):
        self._sheet = None
        self._member_cache: Dict[str, Character] = {}
        self._keyword_cache: Dict[str, KeywordData] = {}
        self._special_cache: Dict[str, str] = {}
        self._cache_time = 0.0
        self._column_maps: Dict[str, Dict[str, int]] = {}
        self._lock = asyncio.Lock()
    
    def _get_credentials(self) -> Credentials:
        """인증 정보 로드"""
        creds_json = os.getenv('GOOGLE_CREDENTIALS')
        if creds_json:
            return Credentials.from_service_account_info(
                json.loads(creds_json), 
                scopes=Config.SCOPES
            )
        return Credentials.from_service_account_file('credentials.json', scopes=Config.SCOPES)
    
    async def _connect(self) -> bool:
        """구글 시트 연결 (재시도 로직)"""
        for attempt in range(Config.MAX_RETRIES):
            try:
                creds = self._get_credentials()
                client = gspread.authorize(creds)
                self._sheet = client.open_by_key(Config.SHEET_ID)
                return True
            except Exception as e:
                logger.warning(f"Connection attempt {attempt + 1} failed: {e}")
                if attempt < Config.MAX_RETRIES - 1:
                    await asyncio.sleep(Config.RETRY_DELAY * (2 ** attempt))
        return False
    
    @staticmethod
    def _safe_int(value, default=0) -> int:
        """안전한 정수 변환"""
        try:
            return int(value) if str(value).strip().lstrip('-').isdigit() else default
        except (ValueError, TypeError):
            return default
    
    @staticmethod
    def _safe_str(value, default='') -> str:
        """안전한 문자열 변환"""
        return str(value).strip() if value else default
    
    def _build_column_map(self, worksheet) -> Dict[str, int]:
        """컬럼 매핑 생성"""
        try:
            headers = worksheet.row_values(1)
            return {self._safe_str(h).lower(): idx + 1 for idx, h in enumerate(headers) if h}
        except Exception as e:
            logger.error(f"Column map build failed: {e}")
            return {}
    
    async def refresh(self) -> bool:
        """캐시 갱신 (최적화)"""
        async with self._lock:
            if not self._sheet and not await self._connect():
                return False
            
            try:
                # Member 캐싱
                member_sheet = self._sheet.worksheet('member')
                self._column_maps['member'] = self._build_column_map(member_sheet)
                
                member_records = member_sheet.get_all_records()
                self._member_cache = {
                    self._safe_str(rec['name']).lower(): Character(
                        name=self._safe_str(rec['name']),
                        ANA=self._safe_int(rec.get('ANA')),
                        INS=self._safe_int(rec.get('INS')),
                        IMA=self._safe_int(rec.get('IMA')),
                        group=self._safe_str(rec.get('group')),
                        keyward_get=self._safe_str(rec.get('keyward_get')),
                        row_number=idx
                    )
                    for idx, rec in enumerate(member_records, start=2)
                    if rec.get('name')
                }
                
                # Keyword 캐싱
                general_sheet = self._sheet.worksheet('general')
                keyword_records = general_sheet.get_all_records()
                self._keyword_cache = {
                    self._safe_str(rec['keyword']).lower(): KeywordData(
                        keyword=self._safe_str(rec['keyword']),
                        score=self._safe_int(rec.get('score')),
                        type=self._safe_str(rec.get('type', '일반')),
                        group=self._safe_str(rec.get('group', 'common')),
                        description=self._safe_str(rec.get('description'))
                    )
                    for rec in keyword_records
                    if rec.get('keyword')
                }
                
                # Special responses 캐싱
                try:
                    special_sheet = self._sheet.worksheet('special_responses')
                    special_records = special_sheet.get_all_records()
                    self._special_cache = {
                        f"{self._safe_str(rec.get('character_name')).lower()}:{self._safe_str(rec.get('keyword')).lower()}": 
                        self._safe_str(rec.get('special_text'))
                        for rec in special_records
                        if rec.get('character_name') and rec.get('keyword') and rec.get('special_text')
                    }
                except gspread.WorksheetNotFound:
                    logger.warning("special_responses sheet not found")
                    self._special_cache = {}
                
                self._cache_time = time.time()
                logger.info(f"Cache updated: {len(self._member_cache)} members, {len(self._keyword_cache)} keywords")
                return True
                
            except Exception as e:
                logger.error(f"Cache refresh failed: {e}")
                return False
    
    async def get_character(self, name: str) -> Optional[Character]:
        """캐릭터 조회"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        return self._member_cache.get(self._safe_str(name).lower())
    
    async def get_keyword(self, keyword: str) -> Optional[KeywordData]:
        """키워드 조회"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        return self._keyword_cache.get(self._safe_str(keyword).lower())
    
    async def get_special_response(self, char_name: str, keyword: str) -> Optional[str]:
        """특별 응답 조회"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        key = f"{self._safe_str(char_name).lower()}:{self._safe_str(keyword).lower()}"
        return self._special_cache.get(key)
    
    async def update_keywords(self, character: Character, new_keyword: str) -> bool:
        """키워드 기록 업데이트"""
        try:
            if not self._sheet and not await self._connect():
                return False
            
            member_sheet = self._sheet.worksheet('member')
            col = self._column_maps.get('member', {}).get('keyward_get')
            
            if not col:
                logger.error("keyward_get column not found")
                return False
            
            keywords = [k.strip() for k in character.keyward_get.split(',') if k.strip()]
            new_kw = self._safe_str(new_keyword).strip()
            
            if new_kw and new_kw not in keywords:
                keywords.append(new_kw)
                updated = ','.join(keywords)
                member_sheet.update_cell(character.row_number, col, updated)
                logger.info(f"Keywords updated for {character.name}")
                return True
            
            return True
            
        except Exception as e:
            logger.error(f"Keyword update failed: {e}")
            return False

class JudgmentEngine:
    """판정 엔진 - 최적화된 주사위 시스템"""
    
    __slots__ = ()
    
    @staticmethod
    @lru_cache(maxsize=128)
    def _calculate_thresholds(total: int) -> Tuple[str, str]:
        """판정 기준 계산 (캐싱)"""
        if total <= 15:
            return "실패", "🔴"
        elif total <= 22:
            return "부분 성공", "🟡"
        else:
            return "성공", "🟢"
    
    @classmethod
    def unified_judgment(cls, character: Character) -> JudgmentResult:
        """통합 판정: ANA×D6 + INS×D6 + IMA×D6"""
        ana_roll = random.randint(1, 6)
        ins_roll = random.randint(1, 6)
        ima_roll = random.randint(1, 6)
        
        total = (character.ANA * ana_roll + 
                character.INS * ins_roll + 
                character.IMA * ima_roll)
        
        result_text, emoji = cls._calculate_thresholds(total)
        
        detail = (f"ANA({character.ANA}×{ana_roll}) + "
                 f"INS({character.INS}×{ins_roll}) + "
                 f"IMA({character.IMA}×{ima_roll}) = {total}")
        
        return JudgmentResult(
            success=result_text != "실패",
            total_score=total,
            roll_detail=detail,
            result_text=f"{detail} → {result_text} {emoji}"
        )
    
    @classmethod
    def keyword_judgment(cls, character: Character, keyword: KeywordData) -> JudgmentResult:
        """키워드 판정 (type 가중치 포함)"""
        ana_roll = random.randint(1, 6)
        ins_roll = random.randint(1, 6)
        ima_roll = random.randint(1, 6)
        
        base = (character.ANA * ana_roll + 
               character.INS * ins_roll + 
               character.IMA * ima_roll)
        
        bonus = 0
        bonus_detail = ""
        
        # 타입별 가중치 (플레이어는 모름)
        if keyword.type.upper() == 'ANA':
            bonus_roll = random.randint(1, 6)
            bonus = character.ANA * bonus_roll
            bonus_detail = f" + ANA({character.ANA}×{bonus_roll})"
        elif keyword.type.upper() == 'INS':
            bonus_roll = random.randint(1, 6)
            bonus = character.INS * bonus_roll
            bonus_detail = f" + INS({character.INS}×{bonus_roll})"
        elif keyword.type.upper() == 'IMA':
            bonus_roll = random.randint(1, 6)
            bonus = character.IMA * bonus_roll
            bonus_detail = f" + IMA({character.IMA}×{bonus_roll})"
        
        total = base + bonus
        result_text, emoji = cls._calculate_thresholds(total)
        
        detail = (f"ANA({character.ANA}×{ana_roll}) + "
                 f"INS({character.INS}×{ins_roll}) + "
                 f"IMA({character.IMA}×{ima_roll}){bonus_detail} = {total}")
        
        return JudgmentResult(
            success=result_text != "실패",
            total_score=total,
            roll_detail=detail,
            result_text=f"{detail} → {result_text} {emoji}"
        )

class JudgmentBot:
    """판정 봇 메인 클래스"""
    
    def __init__(self):
        self.cache = SheetCache()
        self.engine = JudgmentEngine()
        
        intents = discord.Intents.default()
        intents.message_content = True
        self.bot = commands.Bot(command_prefix='!', intents=intents)
        
        self._setup_events()
    
    def _setup_events(self):
        """이벤트 핸들러 설정"""
        
        @self.bot.event
        async def on_ready():
            logger.info('아이디어에 대한 아이디어')
            await self.cache.refresh()
        
        @self.bot.event
        async def on_message(message):
            if message.author.bot or self.bot.user not in message.mentions:
                return
            
            try:
                await self._handle_message(message)
            except Exception as e:
                logger.error(f"Message handling error: {e}")
                await message.reply("❌ 처리 중 오류가 발생했습니다.")
    
    async def _handle_message(self, message):
        """메시지 라우팅"""
        content = message.content.lower()
        username = message.author.name  # 닉네임이 아닌 ID 사용
        
        # 판정 체크
        if '판정' in content:
            await self._handle_judgment(message, username)
            return
        
        # 키워드 검색
        words = [w for w in message.content.split() if not w.startswith('<@')]
        if words:
            await self._handle_keyword(message, username, words[0])
    
    async def _handle_judgment(self, message, username: str):
        """통합 판정 처리"""
        character = await self.cache.get_character(username)
        
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        result = self.engine.unified_judgment(character)
        await message.reply(f"판정 🎲 {result.result_text}")
    
    async def _handle_keyword(self, message, username: str, keyword: str):
        """키워드 검색 처리"""
        character = await self.cache.get_character(username)
        
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        keyword_data = await self.cache.get_keyword(keyword)
        
        if not keyword_data:
            await message.reply(f"❌ '{keyword}' 키워드를 찾을 수 없습니다.")
            return
        
        # 그룹 권한 체크
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            await message.reply("🤔 생각나지 않는다.")
            return
        
        # 판정 실행
        result = self.engine.keyword_judgment(character, keyword_data)
        
        if result.success:
            # 성공한 키워드 기록
            await self.cache.update_keywords(character, keyword_data.keyword)
            
            # 기본 설명
            response = keyword_data.description
            
            # 특별 응답 추가
            special = await self.cache.get_special_response(character.name, keyword)
            if special:
                response += f"\n\n{special}"
        else:
            response = "🤷‍♂️ 생각나는 게 없다."
        
        await message.reply(response)
    
    def run(self, token: str):
        """봇 실행"""
        self.bot.run(token)

# 메인 실행
if __name__ == "__main__":
    token = os.getenv('DISCORD_TOKEN_IDEA')
    if not token:
        logger.error("DISCORD_TOKEN_IDEA environment variable not set")
        exit(1)
    
    bot = JudgmentBot()
    bot.run(token)


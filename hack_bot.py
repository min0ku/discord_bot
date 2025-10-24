"""
IDEA TRPG 능력치 판정 봇
- 분석/통찰/상상력 개별 판정
- 28점 기준 성공/실패
"""

import discord
from discord.ext import commands
import gspread
from google.oauth2.service_account import Credentials
import random
import os
import json
import logging
from typing import Optional, Dict
from dataclasses import dataclass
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
    CACHE_TTL = 30  # 30초 캐시
    MAX_RETRIES = 3
    RETRY_DELAY = 1
    SUCCESS_THRESHOLD = 28  # 성공 기준점

# 데이터 클래스
@dataclass(frozen=True, slots=True)
class Character:
    name: str
    ANA: int
    INS: int
    IMA: int
    row_number: int

@dataclass
class JudgmentResult:
    stat_name: str
    total_score: int
    success: bool

class SheetCache:
    """구글 시트 캐싱 시스템"""
    
    __slots__ = ('_sheet', '_member_cache', '_cache_time', '_lock')
    
    def __init__(self):
        self._sheet = None
        self._member_cache: Dict[str, Character] = {}
        self._cache_time = 0.0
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
        """구글 시트 연결"""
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
    
    async def refresh(self) -> bool:
        """캐시 갱신"""
        async with self._lock:
            if not self._sheet and not await self._connect():
                return False
            
            try:
                member_sheet = self._sheet.worksheet('member')
                member_records = member_sheet.get_all_records()
                
                self._member_cache = {
                    self._safe_str(rec['name']).lower(): Character(
                        name=self._safe_str(rec['name']),
                        ANA=self._safe_int(rec.get('ANA')),
                        INS=self._safe_int(rec.get('INS')),
                        IMA=self._safe_int(rec.get('IMA')),
                        row_number=idx
                    )
                    for idx, rec in enumerate(member_records, start=2)
                    if rec.get('name')
                }
                
                self._cache_time = time.time()
                logger.info(f"Cache updated: {len(self._member_cache)} members")
                return True
                
            except Exception as e:
                logger.error(f"Cache refresh failed: {e}")
                return False
    
    async def get_character(self, name: str) -> Optional[Character]:
        """캐릭터 조회"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        return self._member_cache.get(self._safe_str(name).lower())

class JudgmentEngine:
    """능력치 판정 엔진"""
    
    __slots__ = ()
    
    @staticmethod
    def roll_dice(count: int) -> int:
        """주사위 굴리기"""
        return sum(random.randint(1, 6) for _ in range(count))
    
    @classmethod
    def judge_stat(cls, character: Character, stat_type: str) -> JudgmentResult:
        """능력치 판정
        
        Args:
            character: 캐릭터 정보
            stat_type: 'ANA', 'INS', 'IMA' 중 하나
        """
        # 해당 능력치는 2D6, 나머지는 1D6
        if stat_type == 'ANA':
            ana_roll = cls.roll_dice(2)
            ins_roll = cls.roll_dice(1)
            ima_roll = cls.roll_dice(1)
            stat_name = "분석"
        elif stat_type == 'INS':
            ana_roll = cls.roll_dice(1)
            ins_roll = cls.roll_dice(2)
            ima_roll = cls.roll_dice(1)
            stat_name = "통찰"
        else:  # IMA
            ana_roll = cls.roll_dice(1)
            ins_roll = cls.roll_dice(1)
            ima_roll = cls.roll_dice(2)
            stat_name = "상상력"
        
        total = (character.ANA * ana_roll + 
                character.INS * ins_roll + 
                character.IMA * ima_roll)
        
        success = total >= Config.SUCCESS_THRESHOLD
        
        return JudgmentResult(
            stat_name=stat_name,
            total_score=total,
            success=success
        )

class StatJudgmentBot:
    """능력치 판정 봇"""
    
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
            logger.info('능력치 판정 봇 시작')
            await self.cache.refresh()
        
        @self.bot.event
        async def on_message(message):
            if message.author.bot:
                return
            
            try:
                await self._handle_message(message)
            except Exception as e:
                logger.error(f"Message handling error: {e}")
                await message.reply("❌ 처리 중 오류가 발생했습니다.")
    
    async def _handle_message(self, message):
        """메시지 처리"""
        content = message.content.lower()
        username = message.author.name
        
        # 명령어 체크
        if '!분석' in content:
            await self._handle_judgment(message, username, 'ANA')
        elif '!통찰' in content:
            await self._handle_judgment(message, username, 'INS')
        elif '!상상력' in content:
            await self._handle_judgment(message, username, 'IMA')
    
    async def _handle_judgment(self, message, username: str, stat_type: str):
        """능력치 판정 처리"""
        character = await self.cache.get_character(username)
        
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        # 판정 실행
        result = self.engine.judge_stat(character, stat_type)
        
        # 결과 포맷팅
        if result.success:
            comparison = f"(≥{Config.SUCCESS_THRESHOLD})"
            status = "✅ 성공"
        else:
            comparison = f"(<{Config.SUCCESS_THRESHOLD})"
            status = "❌ 실패"
        
        response = f"🎲 {result.stat_name}: {result.total_score}점 {comparison}\n{status}"
        
        await message.reply(response)
    
    def run(self, token: str):
        """봇 실행"""
        self.bot.run(token)

# 메인 실행
if __name__ == "__main__":
    token = os.getenv('DISCORD_TOKEN_STAT')
    if not token:
        logger.error("DISCORD_TOKEN_STAT environment variable not set")
        exit(1)
    
    bot = StatJudgmentBot()
    bot.run(token)

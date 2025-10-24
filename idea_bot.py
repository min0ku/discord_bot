"""
IDEA TRPG 키워드 봇
- 키워드 검색 시스템 (자동 판정 포함)
- 최적화된 캐싱 및 데이터 관리
- JSON 기반 메시지 관리
- Discord 버튼 UI
"""

import discord
from discord.ext import commands
from discord import ui
import gspread
from google.oauth2.service_account import Credentials
import random
import os
import json
import logging
from typing import Optional, Dict, Tuple, List
from dataclasses import dataclass
from functools import lru_cache
import asyncio
import time
from pathlib import Path
import re

# 로깅 설정
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# 메시지 로더
class MessageLoader:
    """JSON 파일에서 메시지 로드"""
    
    _messages = None
    
    @classmethod
    def load(cls, json_path: str = 'research_messages.json') -> Dict:
        """메시지 JSON 파일 로드"""
        if cls._messages is None:
            try:
                # 여러 경로 시도
                possible_paths = [
                    json_path,
                    Path(__file__).parent / json_path,
                    Path.cwd() / json_path
                ]
                
                for path in possible_paths:
                    if Path(path).exists():
                        with open(path, 'r', encoding='utf-8') as f:
                            cls._messages = json.load(f)
                        logger.info(f"Messages loaded from {path}")
                        break
                
                if cls._messages is None:
                    logger.warning(f"Messages file not found, using defaults")
                    cls._messages = cls._get_defaults()
                    
            except Exception as e:
                logger.error(f"Failed to load messages: {e}")
                cls._messages = cls._get_defaults()
        
        return cls._messages
    
    @classmethod
    def _get_defaults(cls) -> Dict:
        """기본 메시지 (폴백)"""
        return {
            "errors": {
                "character_not_found": "❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.",
                "keyword_not_found": "❌ '{keyword}' 키워드를 찾을 수 없습니다.",
                "processing_error": "❌ 처리 중 오류가 발생했습니다.",
                "no_access": "🤔 생각나지 않는다."
            },
            "judgment": {
                "failure_message": "🤷‍♂️ 생각나는 게 없다.",
                "success_format": "🎲 {result_text}\n\n{description}",
                "failure_format": "🎲 {result_text}\n\n🤷‍♂️ 생각나는 게 없다."
            },
            "thresholds": {
                "fail": {"text": "실패", "emoji": "🔴"},
                "partial": {"text": "부분 성공", "emoji": "🟡"},
                "success": {"text": "성공", "emoji": "🟢"}
            },
            "logging": {
                "bot_ready": "아이디어에 대한 아이디어 - 키워드 시스템"
            }
        }
    
    @classmethod
    def get(cls, *keys, **kwargs) -> str:
        """중첩된 키로 메시지 가져오기"""
        messages = cls.load()
        value = messages
        
        for key in keys:
            value = value.get(key, {})
        
        if isinstance(value, str) and kwargs:
            return value.format(**kwargs)
        
        return value if isinstance(value, str) else str(value)

# 상수
class Config:
    SHEET_ID = '1D6yYvO7PTFnwKbuvMuUvjoIkP2n56JU4AH7dkWznn4M'
    SCOPES = ['https://www.googleapis.com/auth/spreadsheets']
    CACHE_TTL = 60  # 60초 캐시 (테스트용)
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
    keyward_failed: str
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
                logger.warning(MessageLoader.get('logging', 'connection_failed', attempt=attempt + 1, error=e))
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
            logger.error(MessageLoader.get('logging', 'column_map_failed', error=e))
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
                        keyward_failed=self._safe_str(rec.get('keyward_failed', '')),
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
                    logger.warning(MessageLoader.get('logging', 'special_responses_not_found'))
                    self._special_cache = {}
                
                self._cache_time = time.time()
                logger.info(MessageLoader.get('logging', 'cache_updated', 
                           members=len(self._member_cache), keywords=len(self._keyword_cache)))
                return True
                
            except Exception as e:
                logger.error(MessageLoader.get('logging', 'cache_refresh_failed', error=e))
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
        """키워드 기록 업데이트 (성공)"""
        try:
            if not self._sheet and not await self._connect():
                return False
            
            member_sheet = self._sheet.worksheet('member')
            col = self._column_maps.get('member', {}).get('keyward_get')
            
            if not col:
                logger.error(MessageLoader.get('logging', 'keyward_get_not_found'))
                return False
            
            keywords = [k.strip() for k in character.keyward_get.split(',') if k.strip()]
            new_kw = self._safe_str(new_keyword).strip()
            
            if new_kw and new_kw not in keywords:
                keywords.append(new_kw)
                updated = ','.join(keywords)
                member_sheet.update_cell(character.row_number, col, updated)
                logger.info(MessageLoader.get('logging', 'keywords_updated', character=character.name))
                
                # 캐시 무효화 - 다음 조회 시 새로 로드
                self._cache_time = 0
                
                return True
            
            return True
            
        except Exception as e:
            logger.error(MessageLoader.get('logging', 'keyword_update_failed', error=e))
            return False
    
    async def update_failed_keywords(self, character: Character, failed_keyword: str) -> bool:
        """실패한 키워드 기록"""
        try:
            if not self._sheet and not await self._connect():
                return False
            
            member_sheet = self._sheet.worksheet('member')
            col = self._column_maps.get('member', {}).get('keyward_failed')
            
            if not col:
                logger.error("keyward_failed column not found")
                return False
            
            failed_keywords = [k.strip() for k in character.keyward_failed.split(',') if k.strip()]
            new_kw = self._safe_str(failed_keyword).strip()
            
            if new_kw and new_kw not in failed_keywords:
                failed_keywords.append(new_kw)
                updated = ','.join(failed_keywords)
                member_sheet.update_cell(character.row_number, col, updated)
                logger.info(f"Failed keyword recorded for {character.name}: {failed_keyword}")
                
                # 캐시 무효화 - 다음 조회 시 새로 로드
                self._cache_time = 0
                
                return True
            
            return True
            
        except Exception as e:
            logger.error(f"Failed keyword update failed: {e}")
            return False

class KeywordButton(ui.Button):
    """키워드 버튼"""
    def __init__(self, keyword: str, bot_instance):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label=keyword[:80],  # Discord 라벨 길이 제한
            custom_id=f"kw_{keyword[:80]}"
        )
        self.keyword = keyword
        self.bot_instance = bot_instance
    
    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        username = interaction.user.name
        await self.bot_instance._handle_keyword_from_button(
            interaction, username, self.keyword
        )

class KeywordView(ui.View):
    """키워드 버튼 뷰"""
    def __init__(self, keywords: List[str], bot_instance, timeout=300):
        super().__init__(timeout=timeout)
        
        # 최대 25개 버튼 (Discord 제한)
        for keyword in keywords[:25]:
            self.add_item(KeywordButton(keyword, bot_instance))

class JudgmentEngine:
    """판정 엔진 - 키워드 조사용"""
    
    __slots__ = ()
    
    @staticmethod
    @lru_cache(maxsize=128)
    def _calculate_thresholds(total: int) -> Tuple[str, str]:
        """판정 기준 계산 (캐싱)"""
        msg = MessageLoader.load()
        thresholds = msg['thresholds']
        
        if total <= 15:
            return thresholds['fail']['text'], thresholds['fail']['emoji']
        elif total <= 22:
            return thresholds['partial']['text'], thresholds['partial']['emoji']
        else:
            return thresholds['success']['text'], thresholds['success']['emoji']
    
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

class KeywordBot:
    """키워드 봇 메인 클래스"""
    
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
            logger.info(MessageLoader.get('logging', 'bot_ready'))
            await self.cache.refresh()
        
        @self.bot.event
        async def on_message(message):
            if message.author.bot or self.bot.user not in message.mentions:
                return
            
            try:
                await self._handle_message(message)
            except Exception as e:
                logger.error(MessageLoader.get('logging', 'message_handling_error', error=e))
                await message.reply(MessageLoader.get('errors', 'processing_error'))
    
    async def _handle_message(self, message):
        """메시지 라우팅"""
        username = message.author.name  # 닉네임이 아닌 ID 사용
        
        # 키워드 검색
        words = [w for w in message.content.split() if not w.startswith('<@')]
        if words:
            await self._handle_keyword(message, username, words[0])
    
    def _extract_keywords_from_description(self, text: str) -> List[str]:
        """설명에서 [키워드] 추출"""
        keywords = re.findall(r'\[([^\]]+)\]', text)
        # 중복 제거하되 순서 유지
        seen = set()
        unique = []
        for kw in keywords:
            if kw not in seen:
                seen.add(kw)
                unique.append(kw)
        return unique
    
    async def _handle_keyword(self, message, username: str, keyword: str):
        """키워드 검색 처리 (조건부 판정 + 재시도 제한 + 버튼 UI)"""
        character = await self.cache.get_character(username)
        
        if not character:
            await message.reply(MessageLoader.get('errors', 'character_not_found'))
            return
        
        keyword_data = await self.cache.get_keyword(keyword)
        
        if not keyword_data:
            await message.reply(MessageLoader.get('errors', 'keyword_not_found', keyword=keyword))
            return
        
        # 그룹 권한 체크
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            await message.reply(MessageLoader.get('errors', 'no_access'))
            return
        
        # score에 따라 판정 여부 결정
        if keyword_data.score == 0:
            # 판정 없이 바로 설명 표시 (무제한 재시도 가능)
            await self._show_keyword_result(message, character, keyword_data)
        else:
            # score > 0: 재시도 체크
            acquired_keywords = [k.strip() for k in character.keyward_get.split(',') if k.strip()]
            failed_keywords = [k.strip() for k in character.keyward_failed.split(',') if k.strip()]
            
            if keyword_data.keyword in acquired_keywords:
                await message.reply(MessageLoader.get('errors', 'already_acquired'))
                return
            
            if keyword_data.keyword in failed_keywords:
                await message.reply(MessageLoader.get('errors', 'already_failed'))
                return
            
            # 첫 시도: 판정 실행
            result = self.engine.keyword_judgment(character, keyword_data)
            
            if result.success:
                # 성공: 키워드 기록 + 결과 표시
                await self.cache.update_keywords(character, keyword_data.keyword)
                await self._show_keyword_result(message, character, keyword_data, success=True)
            else:
                # 실패: 실패 기록 + 실패 메시지
                await self.cache.update_failed_keywords(character, keyword_data.keyword)
                response = "❌ 실패\n\n" + MessageLoader.get('judgment', 'failure_message')
                await message.reply(response)
    
    async def _handle_keyword_from_button(self, interaction: discord.Interaction, 
                                          username: str, keyword: str):
        """버튼에서 호출된 키워드 처리"""
        character = await self.cache.get_character(username)
        
        if not character:
            await interaction.followup.send(MessageLoader.get('errors', 'character_not_found'), ephemeral=True)
            return
        
        keyword_data = await self.cache.get_keyword(keyword)
        
        if not keyword_data:
            await interaction.followup.send(MessageLoader.get('errors', 'keyword_not_found', keyword=keyword), ephemeral=True)
            return
        
        # 그룹 권한 체크
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            await interaction.followup.send(MessageLoader.get('errors', 'no_access'))
            return
        
        # score에 따라 판정 여부 결정
        if keyword_data.score == 0:
            # 판정 없이 바로 설명 표시
            await self._show_keyword_result(interaction, character, keyword_data)
        else:
            # score > 0: 재시도 체크
            acquired_keywords = [k.strip() for k in character.keyward_get.split(',') if k.strip()]
            failed_keywords = [k.strip() for k in character.keyward_failed.split(',') if k.strip()]
            
            if keyword_data.keyword in acquired_keywords:
                await interaction.followup.send(MessageLoader.get('errors', 'already_acquired'))
                return
            
            if keyword_data.keyword in failed_keywords:
                await interaction.followup.send(MessageLoader.get('errors', 'already_failed'))
                return
            
            # 첫 시도: 판정 실행
            result = self.engine.keyword_judgment(character, keyword_data)
            
            if result.success:
                # 성공: 키워드 기록 + 결과 표시
                await self.cache.update_keywords(character, keyword_data.keyword)
                await self._show_keyword_result(interaction, character, keyword_data, success=True)
            else:
                # 실패: 실패 기록 + 실패 메시지
                await self.cache.update_failed_keywords(character, keyword_data.keyword)
                response = "❌ 실패\n\n" + MessageLoader.get('judgment', 'failure_message')
                await interaction.followup.send(response)
    
    async def _show_keyword_result(self, message_or_interaction, character: Character, 
                                   keyword_data: KeywordData, success: bool = False):
        """키워드 결과 표시 (버튼 포함)"""
        # 기본 설명
        if success:
            response = "✅ 성공\n\n" + keyword_data.description
        else:
            response = keyword_data.description
        
        # 특별 응답 추가
        special = await self.cache.get_special_response(character.name, keyword_data.keyword)
        if special:
            response += f"\n\n{special}"
        
        # 응답에서 키워드 추출
        related_keywords = self._extract_keywords_from_description(response)
        
        # 버튼이 있으면 View 추가
        if related_keywords:
            view = KeywordView(related_keywords, self)
            if hasattr(message_or_interaction, 'followup'):
                await message_or_interaction.followup.send(response, view=view)
            else:
                await message_or_interaction.reply(response, view=view)
        else:
            if hasattr(message_or_interaction, 'followup'):
                await message_or_interaction.followup.send(response)
            else:
                await message_or_interaction.reply(response)
    
    def run(self, token: str):
        """봇 실행"""
        self.bot.run(token)

# 메인 실행
if __name__ == "__main__":
    token = os.getenv('DISCORD_TOKEN_IDEA')
    if not token:
        logger.error("DISCORD_TOKEN_IDEA environment variable not set")
        exit(1)
    
    bot = KeywordBot()
    bot.run(token)

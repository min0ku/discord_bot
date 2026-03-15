"""
IDEA TRPG 키워드 봇 - 최종본 (score 플래그 + 버튼 오류 해결)
- score(0, 1, 2)를 난이도 플래그로 사용
- 획득 키워드 재조사 시 판정 결과 메시지 출력 X
- 난이도별(score) 판정 결과 출력 수준 차등 적용
- special_responses에 포함된 키워드도 버튼으로 추출
"""

import discord
from discord.ext import commands
from discord import ui # Discord UI (버튼) 사용을 위한 import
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
import re # 키워드 추출을 위한 정규식 import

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
        # research_messages.json 구조 기반
        return {
            "errors": {
                "character_not_found": "❌ 캐릭터 정보를 찾을 수 없습니다. 관리자에게 문의하세요.",
                "keyword_not_found": "❌ '{keyword}' 키워드를 찾을 수 없습니다.",
                "processing_error": "❌ 처리 중 오류가 발생했습니다.",
                "no_access": "🤔 접근 권한이 없는 키워드입니다.",
                "already_failed": "🤷‍♂️ 이미 실패했습니다. 재조사는 할 수 없습니다."
            },
            "judgment": {
                "failure_message": "🤷‍♂️ 생각나는 게 없다.",
                "success_format": "{result_text}\n\n{description}",
                "failure_format": "{result_text}\n\n🤷‍♂️ 생각나는 게 없다."
            },
            "thresholds": {
                "fail": {"text": "실패", "emoji": "🔴"},
                "partial": {"text": "부분 성공", "emoji": "🟡"},
                "success": {"text": "성공", "emoji": "🟢"}
            },
            "logging": {
                "bot_ready": "아이디어에 대한 아이디어 - 키워드 시스템",
                "cache_updated": "Cache updated: {members} members, {keywords} keywords",
                "keywords_updated": "Keywords updated for {character}",
                "connection_failed": "Connection attempt {attempt} failed: {error}",
                "cache_refresh_failed": "Cache refresh failed: {error}",
                "keyword_update_failed": "Keyword update failed: {error}"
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
    SHEET_ID = '1D**********wKbuvMuUvjo********************' #   여러분의 구글 시트 토큰 입력
    SCOPES = ['https://www.googleapis.com/auth/spreadsheets']
    CACHE_TTL = 60  # 60초 캐시
    MAX_RETRIES = 3
    RETRY_DELAY = 1

# 데이터 클래스 (유지)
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
    """효율적인 구글 시트 캐싱 시스템 (기존 로직 유지)"""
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
            logger.error(f"Column map build failed: {e}")
            return {}
    
    async def refresh(self) -> bool:
        """캐시 갱신 (기존 로직 유지)"""
        async with self._lock:
            if not self._sheet and not await self._connect():
                return False
            
            try:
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
                        row_number=idx + 2 
                    )
                    for idx, rec in enumerate(member_records)
                    if rec.get('name')
                }
                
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
    
    def _update_keywords_list(self, current: str, new_keyword: str) -> str:
        """키워드 목록 (획득 또는 실패) 업데이트"""
        keywords = {k.strip() for k in current.split(',') if k.strip()}
        new_kw = self._safe_str(new_keyword).strip()
        
        if new_kw and new_kw not in keywords:
            keywords.add(new_kw)
        
        return ','.join(sorted(list(keywords)))
    
    async def update_keywords(self, character: Character, new_keyword: str) -> bool:
        """키워드 기록 업데이트 (획득)"""
        try:
            if not self._sheet and not await self._connect():
                return False
            
            member_sheet = self._sheet.worksheet('member')
            col = self._column_maps.get('member', {}).get('keyward_get')
            
            if not col:
                logger.error("keyward_get column not found")
                return False
            
            updated = self._update_keywords_list(character.keyward_get, new_keyword)
            
            if updated != character.keyward_get:
                member_sheet.update_cell(character.row_number, col, updated)
                logger.info(MessageLoader.get('logging', 'keywords_updated', character=character.name))
                self._cache_time = 0
            
            return True
            
        except Exception as e:
            logger.error(f"Keyword update failed: {e}")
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
            
            updated = self._update_keywords_list(character.keyward_failed, failed_keyword)
            
            if updated != character.keyward_failed:
                member_sheet.update_cell(character.row_number, col, updated)
                logger.info(f"Failed keyword recorded for {character.name}: {failed_keyword}")
                self._cache_time = 0
            
            return True
            
        except Exception as e:
            logger.error(f"Failed keyword update failed: {e}")
            return False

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
    def get_concise_result(cls, total_score: int, keyword_score: int) -> str:
        """난이도별 간결한 판정 결과 텍스트만 추출"""
        
        # score가 0이면 판정 결과 텍스트를 출력하지 않음 (난이도 '하' 효과)
        if keyword_score == 0: 
            return "" 

        # score 1 (중) 또는 2 (상)일 경우: 간결한 성공/실패 텍스트만 표시
        text, emoji = cls._calculate_thresholds(total_score)
        
        if text == '부분 성공':
            return f"부분 성공 {emoji}"
        else:
            return f"{text} {emoji}"
    
    @classmethod
    def keyword_judgment(cls, character: Character, keyword: KeywordData) -> JudgmentResult:
        """키워드 판정 (type 가중치 및 score 난이도 플래그 반영)"""
        
        # [SCORE 0 로직]: score가 0이면 판정을 건너뛰고 강제 성공 처리
        if keyword.score == 0:
             return JudgmentResult(
                success=True,
                total_score=100,
                roll_detail="SCORE 0: 별도 판정 없이 성공 처리",
                result_text="" 
            )
        
        # 주사위 굴림
        ana_roll = random.randint(1, 6)
        ins_roll = random.randint(1, 6)
        ima_roll = random.randint(1, 6)
        
        base = (character.ANA * ana_roll + 
               character.INS * ins_roll + 
               character.IMA * ima_roll)
        
        bonus = 0
        bonus_detail = ""
        
        # 타입별 가중치 (유지)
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

        # [SCORE 1, 2 보정 로직]
        actual_bonus = 0
        if keyword.score == 2: # 난이도 상
            actual_bonus = -10 
        # score 1 (난이도 중)은 actual_bonus = 0
        
        total = base + bonus + actual_bonus
        
        # 상세 텍스트 (로그용)
        result_text_detail, emoji = cls._calculate_thresholds(total)
        
        detail = (f"ANA({character.ANA}×{ana_roll}) + "
                 f"INS({character.INS}×{ins_roll}) + "
                 f"IMA({character.IMA}×{ima_roll}){bonus_detail} + "
                 f"Keyword Bonus({actual_bonus}) = {total} → {result_text_detail} {emoji}")
        
        return JudgmentResult(
            success=result_text_detail != "실패",
            total_score=total,
            roll_detail=detail,
            result_text=cls.get_concise_result(total, keyword.score) 
        )

# Discord Button UI (유지)
class KeywordButton(ui.Button):
    # ... (기존 로직 유지) ...
    def __init__(self, keyword: str, bot_instance: 'KeywordBot'):
        super().__init__(label=f"🔎 {keyword[:70]}", style=discord.ButtonStyle.secondary, custom_id=f"kw_{keyword[:70]}_{random.randint(0, 9999)}")
        self.keyword = keyword
        self.bot_instance = bot_instance

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        username = interaction.user.name 
        await self.bot_instance._handle_keyword_from_button(interaction, username, self.keyword)

class KeywordView(ui.View):
    # ... (기존 로직 유지) ...
    def __init__(self, keywords: List[str], bot_instance: 'KeywordBot', *, timeout=300):
        super().__init__(timeout=timeout)
        for keyword in keywords[:25]:
            self.add_item(KeywordButton(keyword, bot_instance))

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
        """이벤트 핸들러 설정 (유지)"""
        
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
                logger.error(f"Message handling error: {e}")
                await message.reply(MessageLoader.get('errors', 'processing_error'))
    
    async def _handle_message(self, message):
        """메시지 라우팅"""
        username = message.author.name
        
        words = [w for w in message.content.split() if not w.startswith('<@')]
        if words:
            await self._handle_keyword(message, username, words[0])

    def _extract_keywords_from_description(self, text: str) -> List[str]:
        """설명에서 [키워드] 추출 (유지)"""
        keywords = re.findall(r'\[([^\]]+)\]', text)
        seen = set()
        unique = []
        for kw in keywords:
            if kw not in seen:
                seen.add(kw)
                unique.append(kw)
        return unique

    async def _show_keyword_result(self, message_or_interaction, 
                                   character: Character, 
                                   keyword_data: KeywordData, 
                                   result_text: Optional[str] = None):
        """키워드 결과 표시 (버튼 포함)"""
        
        # 1. 기본 메시지 생성
        if not result_text:
            # result_text가 없으면 설명만 출력 (score=0 또는 재조사)
            response = keyword_data.description
        else:
            # result_text가 있으면 성공 포맷 사용 (score=1/2 성공)
            response = MessageLoader.get('judgment', 'success_format', 
                                        result_text=result_text,
                                        description=keyword_data.description)
        
        # 2. 특별 응답 추가
        special = await self.cache.get_special_response(character.name, keyword_data.keyword)
        if special:
            # special_responses는 항상 최종 메시지에 추가됨
            response += f"\n\n{special}"
        
        # 3. [버튼 오류 해결 로직] 최종 메시지에서 키워드 추출
        # description + special_responses 모두에서 키워드 추출
        related_keywords = self._extract_keywords_from_description(response)
        
        # 4. 응답 전송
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
    
    async def _handle_keyword(self, message, username: str, keyword: str):
        """키워드 검색 처리 (메시지 기반)"""
        character = await self.cache.get_character(username)
        if not character: return await message.reply(MessageLoader.get('errors', 'character_not_found'))
        keyword_data = await self.cache.get_keyword(keyword)
        if not keyword_data: return await message.reply(MessageLoader.get('errors', 'keyword_not_found', keyword=keyword))
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            return await message.reply(MessageLoader.get('errors', 'no_access'))

        acquired_keywords = {k.strip() for k in character.keyward_get.split(',') if k.strip()}
        failed_keywords = {k.strip() for k in character.keyward_failed.split(',') if k.strip()}

        # 재조사 로직 (score=0과 동일하게 result_text=""로 처리)
        if keyword_data.keyword in acquired_keywords:
            await self._show_keyword_result(message, character, keyword_data) 
            return

        if keyword_data.keyword in failed_keywords:
            return await message.reply(MessageLoader.get('errors', 'already_failed'))

        # 판정 실행
        result = self.engine.keyword_judgment(character, keyword_data)
        concise_result = result.result_text # score 0이면 "" 반환, 1/2 성공/실패 텍스트 반환

        if result.success:
            await self.cache.update_keywords(character, keyword_data.keyword)
            # 성공 시 _show_keyword_result로 이동 (score 0 / 재조사 시 result_text=""로 처리됨)
            await self._show_keyword_result(message, character, keyword_data, result_text=concise_result)
        else:
            await self.cache.update_failed_keywords(character, keyword_data.keyword)
            # 실패 시 failure_format 사용
            response = MessageLoader.get('judgment', 'failure_format', result_text=concise_result)
            # 특별 응답은 실패 시 출력되지 않으므로, 이 시점에서 바로 응답
            await message.reply(response)


    async def _handle_keyword_from_button(self, interaction: discord.Interaction, 
                                          username: str, keyword: str):
        """키워드 검색 처리 (버튼 기반)"""
        character = await self.cache.get_character(username)
        if not character: return await interaction.followup.send(MessageLoader.get('errors', 'character_not_found'), ephemeral=True)
        keyword_data = await self.cache.get_keyword(keyword)
        if not keyword_data: return await interaction.followup.send(MessageLoader.get('errors', 'keyword_not_found', keyword=keyword), ephemeral=True)
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            return await interaction.followup.send(MessageLoader.get('errors', 'no_access'))

        acquired_keywords = {k.strip() for k in character.keyward_get.split(',') if k.strip()}
        failed_keywords = {k.strip() for k in character.keyward_failed.split(',') if k.strip()}

        # 재조사 로직
        if keyword_data.keyword in acquired_keywords:
            await self._show_keyword_result(interaction, character, keyword_data) 
            return

        if keyword_data.keyword in failed_keywords:
            return await interaction.followup.send(MessageLoader.get('errors', 'already_failed'))

        # 판정 실행
        result = self.engine.keyword_judgment(character, keyword_data)
        concise_result = result.result_text
        
        if result.success:
            await self.cache.update_keywords(character, keyword_data.keyword)
            await self._show_keyword_result(interaction, character, keyword_data, result_text=concise_result)
        else:
            await self.cache.update_failed_keywords(character, keyword_data.keyword)
            response = MessageLoader.get('judgment', 'failure_format', result_text=concise_result)
            await interaction.followup.send(response)
    
    def run(self, token: str):
        """봇 실행"""
        self.bot.run(token)

# 메인 실행
if __name__ == "__main__":
    token = os.getenv('DISCORD_TOKEN_IDEA')
    if not token:
        logger.error("DISCORD_TOKEN_IDEA 환경 변수가 설정되지 않았습니다.")
        exit(1)
    
    bot = KeywordBot()
    bot.run(token)

"""
IDEA TRPG 판정 봇
- Disco Elysium 스타일 키워드 판정 시스템
- 통합 판정 시스템
- 키워드 버튼 UI
- 스레드 지원
- trait 기반 보너스 시스템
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
import re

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
    JUDGMENT_THRESHOLD = 18  # 판정 기준값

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
    trait: str  # ana, ins, ima, com

@dataclass
class JudgmentResult:
    success: bool
    stat_name: str

class StatButton(ui.Button):
    """능력치 판정 버튼"""
    def __init__(self, stat_name: str, stat_value: int, success_rate: int, 
                 stat_key: str, has_bonus: bool, bot_instance):
        label = f"{stat_name} | {success_rate}%"
        if has_bonus:
            label += " ⭐"
        
        super().__init__(
            style=discord.ButtonStyle.primary if has_bonus else discord.ButtonStyle.secondary,
            label=label,
            custom_id=f"stat_{stat_key}"
        )
        self.stat_name = stat_name
        self.stat_value = stat_value
        self.success_rate = success_rate
        self.stat_key = stat_key
        self.has_bonus = has_bonus
        self.bot_instance = bot_instance
    
    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        username = interaction.user.name
        await self.bot_instance._execute_stat_judgment(
            interaction, username, self.stat_key, self.stat_name, 
            self.stat_value, self.has_bonus
        )

class KeywordButton(ui.Button):
    """키워드 버튼"""
    def __init__(self, keyword: str, bot_instance):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            label=keyword[:80],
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

class StatView(ui.View):
    """능력치 선택 뷰"""
    def __init__(self, character: Character, trait: str, bot_instance, timeout=180):
        super().__init__(timeout=timeout)
        
        # trait 정규화
        trait_lower = trait.lower().strip()
        
        # 각 능력치 버튼 추가
        stats = [
            ('분석', character.ANA, 'ana'),
            ('통찰', character.INS, 'ins'),
            ('상상력', character.IMA, 'ima')
        ]
        
        for stat_name, stat_value, stat_key in stats:
            has_bonus = (trait_lower == stat_key)
            success_rate = self._calculate_success_rate(stat_value, has_bonus)
            self.add_item(StatButton(
                stat_name, stat_value, success_rate, stat_key, has_bonus, bot_instance
            ))
    
    @staticmethod
    def _calculate_success_rate(stat: int, has_bonus: bool) -> int:
        """성공 확률 계산"""
        success_count = 0
        total_cases = 0
        
        if has_bonus:
            # 보너스 있음: stat × D6 + D6 >= 18
            for roll in range(1, 7):
                for bonus in range(1, 7):
                    total_cases += 1
                    if stat * roll + bonus >= Config.JUDGMENT_THRESHOLD:
                        success_count += 1
        else:
            # 보너스 없음: stat × D6 >= 18
            for roll in range(1, 7):
                total_cases += 1
                if stat * roll >= Config.JUDGMENT_THRESHOLD:
                    success_count += 1
        
        return int((success_count / total_cases) * 100)

class KeywordView(ui.View):
    """키워드 버튼 뷰"""
    def __init__(self, keywords: List[str], bot_instance, timeout=300):
        super().__init__(timeout=timeout)
        
        # 최대 25개 버튼 (Discord 제한)
        for keyword in keywords[:25]:
            self.add_item(KeywordButton(keyword, bot_instance))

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
    
    @staticmethod
    def _normalize_keyword(keyword: str) -> str:
        """키워드 정규화 - 괄호 제거"""
        return keyword.strip().strip('[]').strip()
    
    def _build_column_map(self, worksheet) -> Dict[str, int]:
        """컬럼 매핑 생성"""
        try:
            headers = worksheet.row_values(1)
            return {self._safe_str(h).lower(): idx + 1 for idx, h in enumerate(headers) if h}
        except Exception as e:
            logger.error(f"Column map build failed: {e}")
            return {}
    
    async def refresh(self) -> bool:
        """캐시 갱신"""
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
                
                # Keyword 캐싱 (trait 포함)
                general_sheet = self._sheet.worksheet('general')
                keyword_records = general_sheet.get_all_records()
                self._keyword_cache = {
                    self._normalize_keyword(self._safe_str(rec['keyword'])).lower(): KeywordData(
                        keyword=self._normalize_keyword(self._safe_str(rec['keyword'])),
                        score=self._safe_int(rec.get('score')),
                        type=self._safe_str(rec.get('type', '일반')),
                        group=self._safe_str(rec.get('group', 'common')),
                        description=self._safe_str(rec.get('description')),
                        trait=self._safe_str(rec.get('trait', 'com')).lower()
                    )
                    for rec in keyword_records
                    if rec.get('keyword')
                }
                
                # Special responses 캐싱
                try:
                    special_sheet = self._sheet.worksheet('special_responses')
                    special_records = special_sheet.get_all_records()
                    self._special_cache = {
                        f"{self._safe_str(rec.get('character_name')).lower()}:{self._normalize_keyword(self._safe_str(rec.get('keyword'))).lower()}": 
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
        normalized = self._normalize_keyword(keyword).lower()
        return self._keyword_cache.get(normalized)
    
    async def get_special_response(self, char_name: str, keyword: str) -> Optional[str]:
        """특별 응답 조회"""
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        key = f"{self._safe_str(char_name).lower()}:{self._normalize_keyword(keyword).lower()}"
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
    """판정 엔진"""
    
    __slots__ = ()
    
    @staticmethod
    def unified_judgment(character: Character) -> bool:
        """통합 판정: ANA×D6 + INS×D6 + IMA×D6 >= 18"""
        ana_roll = random.randint(1, 6)
        ins_roll = random.randint(1, 6)
        ima_roll = random.randint(1, 6)
        
        total = (character.ANA * ana_roll + 
                character.INS * ins_roll + 
                character.IMA * ima_roll)
        
        return total >= Config.JUDGMENT_THRESHOLD
    
    @staticmethod
    def stat_judgment(stat_value: int, has_bonus: bool) -> bool:
        """능력치 판정"""
        roll = random.randint(1, 6)
        total = stat_value * roll
        
        if has_bonus:
            bonus = random.randint(1, 6)
            total += bonus
        
        return total >= Config.JUDGMENT_THRESHOLD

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
            if message.author.bot:
                return
                
            # 스레드에서는 : 봇이 멤버로 있을 때만 반응
            if isinstance(message.channel, discord.Thread):
                #봇이 스레드 멤버인지 확인 
                try: 
                    # 스레드 멤버 목록 가져오기
                    thread_members = [member async for member in message.channel.fetch_members()]
                    bot_in_thread = any(member.id == self.bot.user.id for member in thread_members)
                    
                    if bot_in_thread:
                        logger.info(f"Processing message in thread from {message.author.name}")
                        await self._handle_message(message) 
                    else:
                        logger.info(f"Bot not in thread, ignoring")
                except Exception as e:
                    logger.error(f"Thread check error: {e}")
                return
                
            #일반 체널에서는 맨션
            if self.bot.user not in message.mentions:
                return
            
            try:
                await self._handle_message(message)
            except Exception as e:
                logger.error(f"Message handling error: {e}")
                await message.reply("❌ 처리 중 오류가 발생했습니다.")
    
    def _extract_keyword_from_message(self, content: str) -> Optional[str]:
        """메시지에서 키워드 추출"""
        # 멘션 제거
        content = re.sub(r'<@!?\d+>', '', content).strip()
        
        # 패턴 1: [키워드] 형태
        match = re.search(r'\[([^\]]+)\]', content)
        if match:
            return match.group(1).strip()
        
        # 패턴 2: 판정 명령어 제거 후 나머지
        content = content.replace('판정', '').strip()
        
        # 남은 텍스트가 있으면 키워드로 간주
        if content:
            return content.strip()
        
        return None
    
    def _extract_keywords_from_description(self, description: str) -> List[str]:
        """설명에서 [키워드] 추출"""
        keywords = re.findall(r'\[([^\]]+)\]', description)
        # 중복 제거하되 순서 유지
        seen = set()
        unique = []
        for kw in keywords:
            if kw not in seen:
                seen.add(kw)
                unique.append(kw)
        return unique
    
    async def _handle_message(self, message):
        """메시지 라우팅"""
        content = message.content.lower()
        username = message.author.name
        
        # 판정 체크
        if '판정' in content:
            keyword = self._extract_keyword_from_message(message.content)
            if not keyword or keyword == '판정':
                # 통합 판정
                await self._handle_unified_judgment(message, username)
                return
        
        # 키워드 검색
        keyword = self._extract_keyword_from_message(message.content)
        if keyword:
            await self._handle_keyword(message, username, keyword)
    
    async def _handle_unified_judgment(self, message, username: str):
        """통합 판정 처리"""
        character = await self.cache.get_character(username)
        
        if not character:
            await message.reply("정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        success = self.engine.unified_judgment(character)
        
        if success:
            await message.reply("🎲 판정\n\n→ 성공 🟢")
        else:
            await message.reply("🎲 판정\n\n→ 실패 🔴")
    
    async def _handle_keyword(self, message, username: str, keyword: str):
        """키워드 검색 처리"""
        character = await self.cache.get_character(username)
        
        if not character:
            await message.reply("정보를 찾을 수 없습니다. 관리자에게 문의하세요.")
            return
        
        keyword_data = await self.cache.get_keyword(keyword)
        
        if not keyword_data:
            await message.reply(f"'{keyword}'를 찾을 수 없습니다.")
            return
        
        # 그룹 권한 체크
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            await message.reply("생각나지 않는다.")
            return
        
        # score가 0이면 판정 없이 바로 정보 제공
        if keyword_data.score == 0:
            await self._show_keyword_result(message, character, keyword_data, force_success=True)
            return
        
        # score > 0이면 판정 필요
        view = StatView(character, keyword_data.trait, self)
        await message.reply("🎲 판정", view=view)
    
    async def _execute_stat_judgment(self, interaction: discord.Interaction, 
                                     username: str, stat_key: str, stat_name: str,
                                     stat_value: int, has_bonus: bool):
        """능력치 판정 실행"""
        character = await self.cache.get_character(username)
        
        if not character:
            await interaction.followup.send("정보를 찾을 수 없습니다.", ephemeral=True)
            return
        
        # 원본 메시지에서 키워드 추출
        original_message = interaction.message.reference
        if not original_message:
            # interaction.message에서 직접 찾기
            # 이전 메시지 검색 필요
            pass
        
        # 간단하게: 최근 메시지에서 키워드 찾기
        # 실제로는 interaction context에 키워드 저장 필요
        # 임시: 마지막 입력 키워드 재사용
        
        # 판정 실행
        success = self.engine.stat_judgment(stat_value, has_bonus)
        
        if success:
            result_msg = f"🎲 {stat_name} 판정\n\n→ 성공 🟢"
            await interaction.followup.send(result_msg)
            
            # 키워드 정보는 버튼 콜백에 저장 필요
            # 임시로 생략
        else:
            result_msg = f"🎲 {stat_name} 판정\n\n→ 실패 🔴\n\n생각나는 게 없다."
            await interaction.followup.send(result_msg)
    
    async def _show_keyword_result(self, message_or_interaction, character: Character, 
                                   keyword_data: KeywordData, force_success: bool = False):
        """키워드 결과 표시"""
        # 성공한 키워드 기록
        await self.cache.update_keywords(character, keyword_data.keyword)
        
        # 기본 설명
        description_text = keyword_data.description
        
        # 특별 응답 추가
        special = await self.cache.get_special_response(character.name, keyword_data.keyword)
        if special:
            description_text += f"\n\n{special}" 
        
        # 응답에서 키워드 추출
        related_keywords = self._extract_keywords_from_description(description_text)

        #본문에서 키워드 굵은 글씨로 표시 
        description_display = re.sub(r'\[([^\]]+)\]', r'**\1**', description_text)
        response = f"**{keyword_data.keyword}**\n\n{description_display}"
        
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
    
    async def _handle_keyword_from_button(self, interaction: discord.Interaction, 
                                          username: str, keyword: str):
        """버튼에서 호출된 키워드 처리"""
        character = await self.cache.get_character(username)
        
        if not character:
            await interaction.followup.send("정보를 찾을 수 없습니다.", ephemeral=True)
            return
        
        keyword_data = await self.cache.get_keyword(keyword)
        
        if not keyword_data:
            await interaction.followup.send(f"'{keyword}'를 찾을 수 없습니다.", ephemeral=True)
            return
        
        # 그룹 권한 체크
        if keyword_data.group != 'common' and character.group != keyword_data.group:
            await interaction.followup.send("생각나지 않는다.")
            return
        
        # score가 0이면 판정 없이 바로 정보 제공
        if keyword_data.score == 0:
            await self._show_keyword_result(interaction, character, keyword_data, force_success=True)
            return
        
        # score > 0이면 판정 필요
        view = StatView(character, keyword_data.trait, self)
        await interaction.followup.send("🎲 판정", view=view)
    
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







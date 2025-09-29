"""
IDEA TRPG 해킹 봇
- 폴아웃 스타일 터미널 해킹
- 특수문자 시스템
- 난이도별 쿨다운
- 최적화된 게임 상태 관리
"""

import discord
from discord.ext import commands
import gspread
from google.oauth2.service_account import Credentials
import random
import os
import json
import logging
from typing import Optional, Dict, List, Tuple
from dataclasses import dataclass
from datetime import datetime, timedelta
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
    
    # 난이도별 설정
    DIFFICULTY_SETTINGS = {
        'easy': {'attempts': 3, 'words': 8, 'cooldown_min': 5},
        'medium': {'attempts': 3, 'words': 10, 'cooldown_min': 10},
        'hard': {'attempts': 3, 'words': 0, 'cooldown_min': 15}
    }

# 데이터 클래스
@dataclass(frozen=True, slots=True)
class Character:
    name: str
    row_number: int

@dataclass(frozen=True, slots=True)
class HackTarget:
    keyword: str
    password: str
    description: str
    difficulty: str

@dataclass
class GameState:
    target: str
    words: List[str]
    special_chars: List[str]
    attempts_left: int
    difficulty: str
    terminal_display: str

@dataclass
class HackStatus:
    character_name: str
    keyword: str
    success: bool
    cooldown_until: str
    current_game: Optional[str]
    row_number: int

class SheetCache:
    """해킹 봇용 캐시"""
    
    __slots__ = ('_sheet', '_member_cache', '_hack_cache', '_status_cache',
                 '_cache_time', '_column_maps', '_lock')
    
    def __init__(self):
        self._sheet = None
        self._member_cache: Dict[str, Character] = {}
        self._hack_cache: Dict[str, HackTarget] = {}
        self._status_cache: Dict[str, HackStatus] = {}
        self._cache_time = 0.0
        self._column_maps: Dict[str, Dict[str, int]] = {}
        self._lock = asyncio.Lock()
    
    def _get_credentials(self) -> Credentials:
        creds_json = os.getenv('GOOGLE_CREDENTIALS')
        if creds_json:
            return Credentials.from_service_account_info(
                json.loads(creds_json), scopes=Config.SCOPES
            )
        return Credentials.from_service_account_file('credentials.json', scopes=Config.SCOPES)
    
    async def _connect(self) -> bool:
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
    def _safe_str(value, default='') -> str:
        return str(value).strip() if value else default
    
    def _build_column_map(self, worksheet) -> Dict[str, int]:
        try:
            headers = worksheet.row_values(1)
            return {self._safe_str(h).lower(): idx + 1 for idx, h in enumerate(headers) if h}
        except Exception as e:
            logger.error(f"Column map failed: {e}")
            return {}
    
    def _ensure_hack_status_sheet(self):
        """hack_status 시트 확인/생성"""
        try:
            return self._sheet.worksheet('hack_status')
        except gspread.WorksheetNotFound:
            logger.info("Creating hack_status sheet")
            headers = ['character_name', 'keyword', 'success', 'cooldown_until', 'current_game']
            ws = self._sheet.add_worksheet(title='hack_status', rows=1000, cols=len(headers))
            ws.update('A1:E1', [headers])
            return ws
    
    async def refresh(self) -> bool:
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
                        row_number=idx
                    )
                    for idx, rec in enumerate(member_records, start=2)
                    if rec.get('name')
                }
                
                # Hack targets 캐싱
                hack_sheet = self._sheet.worksheet('hack')
                hack_records = hack_sheet.get_all_records()
                
                self._hack_cache = {
                    self._safe_str(rec['keyword']).lower(): HackTarget(
                        keyword=self._safe_str(rec['keyword']),
                        password=self._safe_str(rec.get('password', rec.get('pw', ''))).upper(),
                        description=self._safe_str(rec.get('description', '')),
                        difficulty=self._safe_str(rec.get('difficulty', 'easy')).lower()
                    )
                    for rec in hack_records
                    if rec.get('keyword')
                }
                
                # Hack status 캐싱
                try:
                    status_sheet = self._ensure_hack_status_sheet()
                    self._column_maps['hack_status'] = self._build_column_map(status_sheet)
                    status_records = status_sheet.get_all_records()
                    
                    self._status_cache = {
                        f"{self._safe_str(rec['character_name']).lower()}:{self._safe_str(rec['keyword']).lower()}": 
                        HackStatus(
                            character_name=self._safe_str(rec['character_name']),
                            keyword=self._safe_str(rec['keyword']),
                            success=self._safe_str(rec.get('success')).lower() == 'true',
                            cooldown_until=self._safe_str(rec.get('cooldown_until')),
                            current_game=self._safe_str(rec.get('current_game')) or None,
                            row_number=idx
                        )
                        for idx, rec in enumerate(status_records, start=2)
                        if rec.get('character_name') and rec.get('keyword')
                    }
                except Exception as e:
                    logger.error(f"Status cache failed: {e}")
                    self._status_cache = {}
                
                self._cache_time = time.time()
                logger.info(f"Cache updated: {len(self._hack_cache)} targets")
                return True
                
            except Exception as e:
                logger.error(f"Cache refresh failed: {e}")
                return False
    
    async def get_character(self, name: str) -> Optional[Character]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        return self._member_cache.get(self._safe_str(name).lower())
    
    async def get_hack_target(self, keyword: str) -> Optional[HackTarget]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        return self._hack_cache.get(self._safe_str(keyword).lower())
    
    async def get_hack_status(self, char_name: str, keyword: str) -> Optional[HackStatus]:
        if time.time() - self._cache_time > Config.CACHE_TTL:
            await self.refresh()
        key = f"{self._safe_str(char_name).lower()}:{self._safe_str(keyword).lower()}"
        return self._status_cache.get(key)
    
    async def save_hack_status(self, status: HackStatus) -> bool:
        try:
            if not self._sheet and not await self._connect():
                return False
            
            sheet = self._ensure_hack_status_sheet()
            data = [
                status.character_name,
                status.keyword,
                str(status.success).lower(),
                status.cooldown_until,
                status.current_game or ''
            ]
            
            if status.row_number > 0:
                sheet.update(f'A{status.row_number}:E{status.row_number}', [data])
            else:
                sheet.append_row(data)
                status.row_number = len(sheet.get_all_values())
            
            # 캐시 업데이트
            key = f"{status.character_name.lower()}:{status.keyword.lower()}"
            self._status_cache[key] = status
            
            return True
        except Exception as e:
            logger.error(f"Status save failed: {e}")
            return False
    
    def get_all_targets(self) -> List[str]:
        return [t.keyword for t in self._hack_cache.values()]

class TerminalGenerator:
    """폴아웃 스타일 터미널 생성기"""
    
    __slots__ = ()
    
    JUNK_CHARS = "!@#$%^&*(){}<>?/.,;:+-=_|\\~`"
    SPECIAL_PAIRS = [('[]', 'bracket'), ('{}', 'brace'), ('()', 'paren'), ('<>', 'angle')]
    
    @classmethod
    def generate_word_pool(cls, target: str, difficulty: str, seed_str: str) -> List[str]:
        """캐릭터별 고정 단어 풀 - 무한루프 방지"""
        settings = Config.DIFFICULTY_SETTINGS[difficulty]
        count = settings['words']
        
        if count == 0:  # Hard 난이도
            return []
        
        word_length = len(target)
        rng = random.Random(abs(hash(seed_str)) % (2**31))
        
        all_words = [
            "FIRE", "HACK", "CODE", "BOOT", "QUIT", "SAVE", "LOAD", "LOCK",
            "DATA", "DISK", "FILE", "MAIN", "ROOT", "USER", "PASS", "WORD",
            "TERM", "TECH", "GRID", "NODE", "LINK", "PORT", "HOST", "CORE",
            "BANK", "CHIP", "MESH", "SYNC", "FLOW", "ZONE", "PATH", "WORK",
            "LOGIN", "ADMIN", "USERS", "CACHE", "DEBUG", "ERROR", "MOUNT",
            "SHELL", "BYTES", "CLEAR", "POWER", "RESET", "ARRAY", "BREAK"
        ]
        
        same_length = [w for w in all_words if len(w) == word_length and w != target.upper()]
        
        # 부족하면 랜덤 생성 (최대 시도 제한으로 무한루프 방지)
        chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
        max_attempts = 1000
        attempts = 0
        
        while len(same_length) < count - 1 and attempts < max_attempts:
            attempts += 1
            word = ''.join(rng.choices(chars, k=word_length))
            if word not in same_length and word != target.upper():
                same_length.append(word)
        
        # 충분한 단어를 못 모았으면 있는 것만 사용
        if len(same_length) < count - 1:
            logger.warning(f"Could only generate {len(same_length)} words for length {word_length}")
        
        selected = rng.sample(same_length, min(count - 1, len(same_length)))
        selected.append(target.upper())
        rng.shuffle(selected)
        
        return selected
    
    @classmethod
    def generate_special_chars(cls, rng: random.Random) -> List[str]:
        """특수문자 쌍 생성"""
        pairs = rng.sample(cls.SPECIAL_PAIRS, k=rng.randint(3, 5))
        return [pair[0] for pair in pairs]
    
    @classmethod
    def generate_display(cls, words: List[str], special_chars: List[str]) -> str:
        """터미널 화면 생성"""
        if not words:
            return "ERROR: NO DATA"
        
        rng = random.Random(42)
        lines = []
        
        # 단어와 특수문자를 랜덤 위치에 배치
        items = words + special_chars
        rng.shuffle(items)
        
        for i in range(4):
            left_addr = f"0x{(0x09F0 + i*8):04X}"
            right_addr = f"0x{(0x30C7 + i*8):04X}"
            
            # 왼쪽 줄
            if i*2 < len(items):
                item = items[i*2]
                junk_before = ''.join(rng.choices(cls.JUNK_CHARS, k=4))
                junk_after = ''.join(rng.choices(cls.JUNK_CHARS, k=max(1, 12-len(item))))
                left_line = f"{junk_before}{item}{junk_after}"[:16]
            else:
                left_line = ''.join(rng.choices(cls.JUNK_CHARS, k=16))
            
            # 오른쪽 줄
            if i*2+1 < len(items):
                item = items[i*2+1]
                junk_before = ''.join(rng.choices(cls.JUNK_CHARS, k=6))
                junk_after = ''.join(rng.choices(cls.JUNK_CHARS, k=max(1, 10-len(item))))
                right_line = f"{junk_before}{item}{junk_after}"[:16]
            else:
                right_line = ''.join(rng.choices(cls.JUNK_CHARS, k=16))
            
            lines.append(f"{left_addr} {left_line}   {right_addr} {right_line}")
        
        return '\n'.join(lines)

class HackBot:
    """해킹 봇 메인 클래스"""
    
    def __init__(self):
        self.cache = SheetCache()
        self.terminal = TerminalGenerator()
        
        intents = discord.Intents.default()
        intents.message_content = True
        self.bot = commands.Bot(command_prefix='!', intents=intents)
        
        self._setup_events()
    
    def _setup_events(self):
        @self.bot.event
        async def on_ready():
            logger.info('아이디어에 대한 아이디어 - 해킹 시스템')
            await self.cache.refresh()
        
        @self.bot.event
        async def on_message(message):
            if message.author.bot or self.bot.user not in message.mentions:
                return
            
            try:
                await self._handle_message(message)
            except Exception as e:
                logger.error(f"Message error: {e}")
                await message.reply("❌ 처리 중 오류가 발생했습니다.")
    
    async def _handle_message(self, message):
        content = message.content.lower()
        words = [w for w in message.content.split() if not w.startswith('<@')]
        username = message.author.name
        
        if '인프라' in content and '해킹' in content:
            await self._show_targets(message, username)
        elif '해킹시작' in content or (words and words[0] == '해킹시작'):
            await self._start_hack(message, username)
        elif words and words[0] == '해킹' and len(words) > 1:
            if words[1].lower() == 'back':
                await self._handle_back(message, username)
            else:
                await self._handle_guess(message, username, ' '.join(words[1:]))
    
    async def _show_targets(self, message, username: str):
        """대상 목록 표시"""
        character = await self.cache.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다.")
            return
        
        targets = self.cache.get_all_targets()
        if not targets:
            await message.reply("❌ 해킹 가능한 대상이 없습니다.")
            return
        
        target_list = " / ".join(targets)
        response = (f"🔒 **해킹 가능한 대상:**\n{target_list}\n\n"
                   f"시작: @봇 해킹시작")
        await message.reply(response)
    
    async def _start_hack(self, message, username: str):
        """해킹 시작 - 대상 목록 표시"""
        character = await self.cache.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다.")
            return
        
        # 진행 중인 게임 확인
        active_game = await self._find_active_game(username)
        
        if active_game:
            await message.reply(
                "⚠️ **WARNING: ACTIVE SESSION DETECTED**\n"
                "Terminating current hack will result in complete data loss.\n"
                "All progress will be reset.\n\n"
                "Continue? Reply 'yes' to terminate or 'no' to resume."
            )
            return
        
        # 대상 목록 표시
        targets = self.cache.get_all_targets()
        if not targets:
            await message.reply("❌ 해킹 가능한 대상이 없습니다.")
            return
        
        target_list = " / ".join(targets)
        await message.reply(
            f"🔒 **해킹 대상 선택:**\n{target_list}\n\n"
            f"사용법: @봇 해킹 [대상명]"
        )
    
    async def _find_active_game(self, username: str) -> Optional[HackStatus]:
        """진행 중인 게임 찾기"""
        for key, status in self.cache._status_cache.items():
            if status.character_name.lower() == username.lower() and status.current_game:
                return status
        return None
    
    async def _handle_back(self, message, username: str):
        """Back - 대상 목록으로"""
        active_game = await self._find_active_game(username)
        
        if active_game:
            await message.reply(
                "⚠️ **WARNING: SESSION TERMINATION**\n"
                "Returning to target list will erase all current progress.\n\n"
                "Confirm termination? (yes/no)"
            )
        else:
            await self._show_targets(message, username)
    
    async def _handle_guess(self, message, username: str, guess: str):
        """추측 처리"""
        character = await self.cache.get_character(username)
        if not character:
            await message.reply("❌ 캐릭터 정보를 찾을 수 없습니다.")
            return
        
        # 진행 중인 게임 찾기
        active = await self._find_active_game(username)
        
        if not active:
            # 새 게임 시작 (대상 선택)
            target = await self.cache.get_hack_target(guess)
            if not target:
                await message.reply(f"❌ '{guess}' 대상을 찾을 수 없습니다.")
                return
            
            # 쿨다운 체크
            status = await self.cache.get_hack_status(character.name, target.keyword)
            if status:
                if status.success:
                    await message.reply(target.description)
                    return
                
                if status.cooldown_until:
                    try:
                        cooldown_time = datetime.fromisoformat(status.cooldown_until)
                        if datetime.now() < cooldown_time:
                            remaining = cooldown_time - datetime.now()
                            hours = int(remaining.total_seconds() // 3600)
                            minutes = int((remaining.total_seconds() % 3600) // 60)
                            
                            await message.reply(
                                "🔒 THE VAULT TERMINAL\n"
                                "TERMINAL LOCKED\n"
                                "PLEASE CONTACT AN ADMINISTRATOR\n"
                                f"(retry available in {hours}h {minutes}m)"
                            )
                            return
                    except ValueError:
                        pass
            
            # 새 게임 시작
            await self._create_game(message, character, target)
        else:
            # 기존 게임 진행
            await self._process_guess(message, character, active, guess)
    
    async def _create_game(self, message, character: Character, target: HackTarget):
        """새 게임 생성"""
        settings = Config.DIFFICULTY_SETTINGS[target.difficulty]
        
        if target.difficulty == 'hard':
            game_state = GameState(
                target=target.password,
                words=[],
                special_chars=[],
                attempts_left=settings['attempts'],
                difficulty='hard',
                terminal_display=''
            )
            
            response = (
                "🔒 THE VAULT TERMINAL\n"
                "ENTER PASSWORD NOW\n"
                f"{settings['attempts']} attempt(s) left: " + "■ " * settings['attempts'] + "\n\n"
                "[<back]"
            )
        else:
            seed = f"{character.name}_{target.keyword}"
            rng = random.Random(abs(hash(seed)) % (2**31))
            
            words = self.terminal.generate_word_pool(target.password, target.difficulty, seed)
            special_chars = self.terminal.generate_special_chars(rng)
            terminal = self.terminal.generate_display(words, special_chars)
            
            game_state = GameState(
                target=target.password,
                words=words,
                special_chars=special_chars,
                attempts_left=settings['attempts'],
                difficulty=target.difficulty,
                terminal_display=terminal
            )
            
            response = (
                f"🔒 THE VAULT TERMINAL\n"
                f"ENTER PASSWORD NOW\n"
                f"{len(target.password)}글자 패스워드\n"
                f"{settings['attempts']} attempt(s) left: " + "■ " * settings['attempts'] + "\n\n"
                f"```\n{terminal}\n```\n"
                f"[<back]"
            )
        
        # 상태 저장
        status = HackStatus(
            character_name=character.name,
            keyword=target.keyword,
            success=False,
            cooldown_until='',
            current_game=json.dumps(game_state.__dict__),
            row_number=0
        )
        
        await self.cache.save_hack_status(status)
        await message.reply(response)
    
    async def _process_guess(self, message, character: Character, status: HackStatus, guess: str):
        """추측 처리"""
        try:
            game_data = json.loads(status.current_game)
            game = GameState(**game_data)
        except:
            await message.reply("❌ 게임 데이터 오류. 새로 시작하세요.")
            return
        
        target_data = await self.cache.get_hack_target(status.keyword)
        if not target_data:
            return
        
        guess_upper = guess.upper().strip()
        
        # 정답 체크
        if guess_upper == game.target.upper():
            status.success = True
            status.current_game = None
            await self.cache.save_hack_status(status)
            
            await message.reply(
                f"🔒 THE VAULT TERMINAL\n"
                f"> {guess_upper}\n"
                f"> ACCESS GRANTED\n\n"
                f"{target_data.description}"
            )
            return
        
        # 특수문자 체크
        if guess_upper in game.special_chars:
            game.special_chars.remove(guess_upper)
            game.attempts_left = min(game.attempts_left + 1, 
                                    Config.DIFFICULTY_SETTINGS[game.difficulty]['attempts'])
            
            status.current_game = json.dumps(game.__dict__)
            await self.cache.save_hack_status(status)
            
            await message.reply(
                f"🔒 THE VAULT TERMINAL\n"
                f"> DUD REMOVED\n"
                f"> {game.attempts_left} attempt(s) left: " + "■ " * game.attempts_left + "\n\n"
                f"```\n{game.terminal_display}\n```\n"
                f"[<back]"
            )
            return
        
        # 단어 풀에 없는 입력
        if game.difficulty != 'hard' and guess_upper not in game.words:
            game.attempts_left -= 1
            
            if game.attempts_left <= 0:
                await self._fail_hack(message, character, status, target_data)
                return
            
            status.current_game = json.dumps(game.__dict__)
            await self.cache.save_hack_status(status)
            
            await message.reply(
                f"🔒 THE VAULT TERMINAL\n"
                f"> INVALID ENTRY\n"
                f"> {game.attempts_left} attempt(s) left: " + "■ " * game.attempts_left
            )
            return
        
        # 틀린 답
        game.attempts_left -= 1
        
        if game.attempts_left <= 0:
            await self._fail_hack(message, character, status, target_data)
            return
        
        # 힌트 제공
        if game.difficulty != 'hard':
            matches = sum(1 for g, t in zip(guess_upper, game.target.upper()) if g == t)
            
            response = (
                f"🔒 THE VAULT TERMINAL\n"
                f"> {guess_upper}\n"
                f"> {matches}/{len(game.target)} 글자 일치\n"
                f"> {game.attempts_left} attempt(s) left: " + "■ " * game.attempts_left + "\n\n"
                f"```\n{game.terminal_display}\n```\n"
                f"[<back]"
            )
        else:
            response = (
                f"🔒 THE VAULT TERMINAL\n"
                f"> INCORRECT PASSWORD\n"
                f"> {game.attempts_left} attempt(s) left: " + "■ " * game.attempts_left + "\n\n"
                f"[<back]"
            )
        
        status.current_game = json.dumps(game.__dict__)
        await self.cache.save_hack_status(status)
        await message.reply(response)
    
    async def _fail_hack(self, message, character: Character, status: HackStatus, target: HackTarget):
        """해킹 실패"""
        cooldown_min = Config.DIFFICULTY_SETTINGS[target.difficulty]['cooldown_min']
        cooldown_time = datetime.now() + timedelta(minutes=cooldown_min)
        
        status.cooldown_until = cooldown_time.isoformat()
        status.current_game = None
        await self.cache.save_hack_status(status)
        
        await message.reply(
            "🔒 THE VAULT TERMINAL\n"
            "TERMINAL LOCKED\n"
            "PLEASE CONTACT AN ADMINISTRATOR\n"
            f"(retry available in {cooldown_min}m)"
        )
    
    def run(self, token: str):
        self.bot.run(token)

if __name__ == "__main__":
    token = os.getenv('DISCORD_TOKEN_HACK')
    if not token:
        logger.error("DISCORD_TOKEN_HACK not set")
        exit(1)
    
    bot = HackBot()
    bot.run(token)

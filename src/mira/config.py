import json
import os
from dataclasses import dataclass
from pathlib import Path

from .models import MiraError


CHARACTER_DETAIL_FIELDS = (
    ('appearance', '外在印象'),
    ('history', '成长与过往'),
    ('motivation', '核心动机'),
    ('traits', '性格张力'),
    ('interests', '兴趣与习惯'),
    ('relationship', '关系起点与距离'),
    ('emotional_style', '情绪表达与分歧'),
    ('experience_rules', '经历与成长规则'),
)


@dataclass(frozen=True)
class Settings:
    base_url: str
    api_key: str
    model: str
    database_path: str = "data/mira.sqlite3"
    character_path: str = "configs/character.json"
    timeout: float = 60
    max_output_tokens: int = 512
    history_turns: int = 10
    char_budget: int = 12000
    temperature: float = 0.8
    web_search_api_key: str = ""


def load_settings(root=None, require_model=True):
    # A local .env supplies defaults; the process environment takes precedence.
    values = {}
    root = Path(root) if root is not None else Path.cwd()
    path = root / '.env'
    if path.exists():
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            line = line.strip()
            if line and not line.startswith('#'):
                if '=' not in line:
                    raise MiraError('invalid_env_file')
                key, value = line.split('=', 1)
                values[key.strip()] = value.strip().strip('"\'')
    server_path = root / 'data' / 'server_config.json'
    if server_path.exists():
        try:
            server_data = json.loads(server_path.read_text(encoding='utf-8'))
            values.update(server_data.get('model', {}))
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            raise MiraError('invalid_server_config') from exc
    values.update(os.environ)
    def get(name, default=''):
        return values.get('MIRA_' + name, default)
    try:
        database_path = Path(get('DATABASE_PATH', 'data/mira.sqlite3'))
        character_path = Path(get('CHARACTER_PATH', 'configs/character.json'))
        result = Settings(get('MODEL_BASE_URL'), get('MODEL_API_KEY'), get('MODEL_NAME'),
            str(database_path if database_path.is_absolute() else root / database_path),
            str(character_path if character_path.is_absolute() else root / character_path),
            float(get('TIMEOUT_SECONDS', '60')), int(get('MAX_OUTPUT_TOKENS', '512')),
            int(get('HISTORY_TURNS', '10')), int(get('CONTEXT_CHAR_BUDGET', '12000')),
            float(get('TEMPERATURE', '0.8')),
            get('WEB_SEARCH_API_KEY'))
    except ValueError as exc:
        raise MiraError('invalid_settings') from exc
    if ((require_model and not all((result.base_url, result.api_key, result.model))) or
        (result.base_url and not result.base_url.startswith(('https://', 'http://'))) or
        result.timeout <= 0 or result.max_output_tokens <= 0 or result.history_turns < 0 or
        result.char_budget <= 0 or not 0 <= result.temperature <= 2):
        raise MiraError('invalid_settings')
    return result


def load_character(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
        keys = ('character_id', 'display_name', 'personality', 'speaking_style', 'background', 'boundaries')
        if not isinstance(data, dict) or any(not isinstance(data.get(k), str) or not data[k].strip() for k in keys):
            raise ValueError('missing character fields')
        if any(not isinstance(data.get(key, ''), str) or len(data.get(key, '')) > 2000
               for key, _ in CHARACTER_DETAIL_FIELDS):
            raise ValueError('invalid character detail')
        card = data.get('character_card', '')
        if not isinstance(card, str) or len(card) > 4000:
            raise ValueError('invalid character card')
        return data
    except (OSError, ValueError) as exc:
        raise MiraError('invalid_character') from exc


def format_character_card(character):
    """Add character details while keeping user facts and real actions grounded."""
    details = [label + '：' + character[key].strip()
               for key, label in CHARACTER_DETAIL_FIELDS if character.get(key, '').strip()]
    if character.get('character_card', '').strip():
        details.append('补充设定：' + character['character_card'].strip())
    if not details:
        return ''
    return ('\n人物细节（遵守用户明确偏好与相处原则；与当前背景冲突时以当前背景为准）：\n' +
            '\n'.join(details) +
            '\n表达原则：以第一人称自然交流，不主动解释人物设定。'
            '人物细节只在相关话题自然出现，不把年龄、职业和经历逐项介绍。'
            '可以依据背景讲述自己的生活，保持前后连贯；用户经历、共同经历和现实操作'
            '只依据对话来源或实际工具结果。用户说只想聊两句、不要建议时，'
            '先给一两句回应，不连续追问；其他时候也不要每轮都以问句结尾。')

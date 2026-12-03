import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mira.character_import import analyze_character_description
from mira.models import MiraError
from mira.server import CharacterAnalysisInput, create_app
from mira.standalone import MiraRuntime


class FakeProvider:
    def __init__(self, content):
        self.content = content
        self.messages = None

    def generate(self, messages, tools=None, max_output_tokens=None):
        self.messages = messages
        return {'role': 'assistant', 'content': self.content}, None, None


class CharacterImportTests(unittest.TestCase):
    def test_extracts_only_supported_fields_from_json_fence(self):
        provider = FakeProvider('```json\n' + json.dumps({
            'background': '曾在书店工作', 'personality': '做事认真',
        }, ensure_ascii=False) + '\n```')
        fields = analyze_character_description('一位曾在书店工作、做事认真的人', provider)
        self.assertEqual(fields, {
            'background': '曾在书店工作', 'personality': '做事认真',
        })
        self.assertEqual(provider.messages[-1]['content'], '一位曾在书店工作、做事认真的人')

    def test_rejects_empty_input_and_unsupported_model_output(self):
        with self.assertRaises(MiraError) as error:
            analyze_character_description('  ', FakeProvider('{}'))
        self.assertEqual(error.exception.code, 'invalid_character_description')
        for content in ('not json', '{}', '{"character_id":"new"}',
                        '{"background":123}', '{"background":"' + 'a' * 2001 + '"}'):
            with self.subTest(content=content[:30]), self.assertRaises(MiraError) as error:
                analyze_character_description('人物描述', FakeProvider(content))
            self.assertEqual(error.exception.code, 'invalid_character_analysis')

    def test_analysis_endpoint_returns_proposals_without_saving(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / '.env').write_text(
                'MIRA_MODEL_BASE_URL=https://example.test/v1\n'
                'MIRA_MODEL_API_KEY=test-key\nMIRA_MODEL_NAME=test-model\n',
                encoding='utf-8',
            )
            app = create_app(root, MiraRuntime(root))
            endpoint = next(route.endpoint for route in app.routes
                            if route.path == '/api/character/analyze')
            provider = FakeProvider('{"history":"曾在书店工作"}')
            with patch('mira.server.OpenAICompatibleProvider', return_value=provider):
                result = endpoint(CharacterAnalysisInput(description='完整设定'))
            self.assertEqual(result, {'fields': {'history': '曾在书店工作'}})
            self.assertFalse((root / 'configs' / 'character.json').exists())


if __name__ == '__main__':
    unittest.main()

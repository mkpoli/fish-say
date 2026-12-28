import contextlib
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

import fish_models
import fish_say


class Models(unittest.TestCase):
    def shown(self, cfg, as_json=True):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            fish_say.cmd_models(SimpleNamespace(json=as_json), cfg)
        return out.getvalue()

    def test_one_table_and_no_sign_twice(self):
        signs = [model.sign for model in fish_models.MODELS.values()]
        self.assertEqual(len(signs), len(set(signs)))
        self.assertEqual({key for key, _ in fish_say._MODEL_PATTERNS}, set(fish_models.MODELS))
        rows = json.loads(self.shown(fish_say.Config()))
        self.assertEqual([(row["name"], row["sign"]) for row in rows], list(fish_models.MODELS.values()))

    def test_signs_set_by_the_configuration_are_shown(self):
        text = self.shown(fish_say.Config(model_emojis={"claude": "A", "custom": "🦉", "gpt": ""}), as_json=False)
        self.assertEqual(text, "A\tClaude\n🦉\tcustom\n")

    def test_modules_are_all_packaged(self):
        root = Path(fish_say.__file__).resolve().parent
        packaged = (root / "pyproject.toml").read_text()
        self.assertEqual([path.name for path in root.glob("fish_*.py") if f'"{path.name}"' not in packaged], [])

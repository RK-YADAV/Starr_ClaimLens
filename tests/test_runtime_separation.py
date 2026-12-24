import ast
from pathlib import Path
import unittest


class RuntimeSeparationTests(unittest.TestCase):
    def test_runtime_package_never_imports_gold_or_eval_modules(self):
        for path in Path("copilot").rglob("*.py"):
            contents = path.read_text(encoding="utf-8")
            with self.subTest(path=path, marker="eval/gold"):
                self.assertNotIn("eval/gold", contents.casefold())
            tree = ast.parse(contents, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                else:
                    continue
                with self.subTest(path=path, line=node.lineno):
                    self.assertFalse(any(name == "eval" or name.startswith("eval.") for name in modules))


if __name__ == "__main__":
    unittest.main()

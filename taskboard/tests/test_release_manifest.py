"""Согласованность релиза: VERSION ↔ release.json ↔ CHANGELOG.md.

Релиз объявляется четырьмя фактами в одном коммите: файл VERSION, манифест
release.json, верхняя секция CHANGELOG.md и git-тег. Без CI это ручной ритуал,
который забывается — поэтому три из четырёх сверяются тестом (про тег знает
только сам git, его здесь не трогаем: тесты не запускают подпроцессы).

Манифест дублирует заметки из CHANGELOG намеренно: его читают по сети, когда
репозитория у пользователя нет. Дубль без проверки разъедется, отсюда сверка.
"""

import hashlib
import json
import re
import unittest

from backend import version

ROOT = version.VERSION_FILE.resolve().parent.parent
MANIFEST = ROOT / "release.json"
CHANGELOG = ROOT / "CHANGELOG.md"

# Секция версии в CHANGELOG: «## [1.4.0] — 2026-08-01» до следующей такой же
_SECTION = re.compile(r"^## \[(?P<version>[^\]]+)\][^\n]*\n(?P<body>.*?)(?=^## \[|\Z)",
                      re.S | re.M)


def _top_section() -> re.Match:
    text = CHANGELOG.read_text(encoding="utf-8")
    match = _SECTION.search(text)
    assert match is not None, "в CHANGELOG.md нет ни одной секции вида «## [версия]»"
    return match


class TestManifest(unittest.TestCase):

    def setUp(self):
        self.assertTrue(MANIFEST.is_file(), f"нет манифеста: {MANIFEST}")
        self.manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))

    def test_поля_на_месте(self):
        for key in ("version", "tag", "date", "notes"):
            with self.subTest(key=key):
                self.assertIn(key, self.manifest)
                self.assertTrue(str(self.manifest[key]).strip(), f"пустое поле {key}")

    def test_версия_совпадает_с_файлом_VERSION(self):
        self.assertEqual(self.manifest["version"], version.current())

    def test_тег_это_версия_с_префиксом_v(self):
        self.assertEqual(self.manifest["tag"], "v" + self.manifest["version"])

    def test_версия_разбирается(self):
        self.assertTrue(version.is_valid(self.manifest["version"]))

    def test_дата_в_формате_ггггммдд(self):
        self.assertRegex(self.manifest["date"], r"^\d{4}-\d{2}-\d{2}$")


class TestChangelog(unittest.TestCase):

    def test_верхняя_секция_это_текущая_версия(self):
        # Классический промах релиза: версию подняли, changelog забыли
        self.assertEqual(_top_section().group("version"), version.current())

    def test_заметки_манифеста_совпадают_с_секцией(self):
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        expected = _top_section().group("body").strip()
        self.assertEqual(manifest["notes"].strip(), expected,
                         "release.json и CHANGELOG.md разошлись — "
                         "манифест собирается из верхней секции changelog")

    def test_секция_не_пустая(self):
        self.assertTrue(_top_section().group("body").strip())


class TestLicense(unittest.TestCase):
    """Файл лицензии — часть поставки: без него условия использования не заданы."""

    # Официальный текст BUSL 1.1 из каталога SPDX, пробелы и переносы сведены к одному
    # пробелу. Менять можно только параметры: этого требует сам текст лицензии.
    OFFICIAL_SHA256 = "17c024314a81ee56e00897c96c92b864dc50d9622e988882b917a3b9e3051c72"
    PARAMETERS = ("Licensor", "Licensed Work", "Additional Use Grant",
                  "Change Date", "Change License")

    def setUp(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        found = re.fullmatch(r"(?P<head>.*?)^Parameters$(?P<parameters>.*?)(?P<terms>^Terms$.*)",
                             text, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(found, "в LICENSE нет разделов Parameters и Terms")
        self.official = found["head"] + found["terms"]
        self.parameters = found["parameters"]

    def test_официальный_текст_не_изменён(self):
        text = " ".join(self.official.split())
        self.assertEqual(hashlib.sha256(text.encode("utf-8")).hexdigest(), self.OFFICIAL_SHA256)

    def test_параметры_заполнены(self):
        names = "|".join(self.PARAMETERS)
        filled = re.findall(rf"^({names}): +\S", self.parameters, re.MULTILINE)
        self.assertEqual(tuple(filled), self.PARAMETERS)


if __name__ == "__main__":
    unittest.main()

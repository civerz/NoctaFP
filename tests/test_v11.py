from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.core_brain import CoreBrain, _normalize_game_title, normalize_steam_region, parse_steam_target
from plugins import plugin_repricer, plugin_profit_checker


class TestSteamParsing(unittest.TestCase):
    def test_colon_and_slash_targets(self):
        self.assertEqual(parse_steam_target("app:1245620"), ("app", "1245620"))
        self.assertEqual(parse_steam_target("APP: 1245620"), ("app", "1245620"))
        self.assertEqual(parse_steam_target("sub/12345"), ("sub", "12345"))
        self.assertEqual(parse_steam_target("https://store.steampowered.com/app/1245620/"), ("app", "1245620"))

    def test_steam_regions_are_normalized(self):
        for region in ("ru", "kz", "ua", "us", "RU", "KZ", "UA", "US"):
            self.assertEqual(normalize_steam_region(region), region.lower())
        with self.assertRaises(ValueError):
            normalize_steam_region("tr")

    def test_title_normalizer_removes_symbols_and_spaces(self):
        self.assertEqual(_normalize_game_title("  Baldur's Gate 3™! "), "baldursgate3")


class TestRatesAndSearch(unittest.TestCase):
    def test_cbr_rates_are_loaded_once_for_all_regions(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            brain = CoreBrain(Path(temp_dir))
            rates = {"KZT": 0.17, "UAH": 2.4, "USD": 90.0}
            with patch("core.core_brain._rates_from_cbr", return_value=rates) as fetch:
                self.assertEqual(brain.get_fx_to_rub("KZT"), 0.17)
                self.assertEqual(brain.get_fx_to_rub("UAH"), 2.4)
                self.assertEqual(brain.get_fx_to_rub("USD"), 90.0)
                self.assertEqual(brain.get_fx_to_rub("RUB"), 1.0)
                self.assertEqual(fetch.call_count, 1)

    def test_search_only_returns_exact_normalized_match(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            brain = CoreBrain(Path(temp_dir))
            response = Mock()
            response.json.return_value = {
                "items": [
                    {"id": 11, "name": "A Game: Definitive Edition"},
                    {"id": 12, "name": "A Game"},
                ]
            }
            with patch("core.core_brain.requests.get", return_value=response) as get:
                match = brain.search_steam_app("A Game")
            self.assertEqual(match, ("app:12", "A Game"))
            self.assertEqual(get.call_args.kwargs["params"], {"term": "A Game", "l": "english", "cc": "kz"})

    def test_search_returns_none_for_ambiguous_or_unmatched_title(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            brain = CoreBrain(Path(temp_dir))
            response = Mock()
            response.json.return_value = {"items": [{"id": 1, "name": "Some Other Game"}]}
            with patch("core.core_brain.requests.get", return_value=response):
                self.assertIsNone(brain.search_steam_app("Completely Different"))


class TestRepricerHelpers(unittest.TestCase):
    def test_regions_from_funpay_signatures(self):
        cases = {
            "Подарком, Россия": "ru",
            "Регион: Россия": "ru",
            "Подарком, Казахстан": "kz",
            "Регион: Казахстан": "kz",
            "Подарком, Украина": "ua",
            "Регион: Украина": "ua",
            "Подарком, СНГ": "us",
            "Подарком, Турция": "us",
            "Подарком, Аргентина": "us",
            "Только название игры": "kz",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(plugin_repricer.detect_lot_region(text), expected)

    def test_clean_lot_title(self):
        self.assertEqual(
            plugin_repricer.clean_lot_title("⭐ Cyberpunk 2077 (Standard Edition) Подарком, Россия 🎮 🌌💙", "🌌💙"),
            "Cyberpunk 2077",
        )
        self.assertEqual(plugin_repricer.clean_lot_title("⭐ Half-Life 2 (VR) ⭐", "🌌💙"), "Half-Life 2")
        self.assertEqual(plugin_repricer.clean_lot_title("Portal 2 | Регион: Казахстан", "🌌💙"), "Portal 2")

    def test_import_adds_auto_and_manual_lines_with_markup(self):
        class FakeBrain:
            def __init__(self, root):
                self.root = root
                self.config = {"title_separator": "🌌💙"}
                self.lookups = []

            def reload_config(self):
                return self.config

            def search_steam_app(self, title):
                self.lookups.append(title)
                if title == "Game One":
                    return "app:100", "Game One"
                return None

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "games.csv").write_text("# existing\n", encoding="utf-8")
            brain = FakeBrain(root)
            showcase = [
                ("1", "⭐ Game One (Standard Edition) Подарком, Россия", "Game One Подарком, Россия"),
                ("2", "Game Two 🌌💙 Подарком, Украина", "Game Two 🌌💙 Подарком, Украина"),
            ]
            with patch("plugins.plugin_repricer._load_showcase", return_value=showcase), patch("builtins.input", return_value=""), patch("builtins.print"):
                plugin_repricer._import_new_lots(brain)
            content = (root / "games.csv").read_text(encoding="utf-8-sig")
            self.assertIn("1;Game One;app:100;ru;15", content)
            self.assertIn("# [ПРОВЕРИТЬ] 2;Game Two;;ua;15", content)
            self.assertEqual(brain.lookups, ["Game One", "Game Two"])
            self.assertNotIn("\ufeff# [ПРОВЕРИТЬ]", content)


class TestPluginRegistration(unittest.TestCase):
    def test_all_plugins_load_and_new_menu_item_registers(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            plugins_dir = root / "plugins"
            plugins_dir.mkdir()
            for source in (PROJECT_ROOT / "plugins").glob("plugin_*.py"):
                (plugins_dir / source.name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
            brain = CoreBrain(root)
            names = brain.load_plugins()
            self.assertEqual(brain.plugin_errors, [])
            self.assertIn("Калькулятор прибыли и проверка гифта", names)
            titles = [item[0] for item in brain.menu_items]
            self.assertIn("Калькулятор прибыли и проверка гифта (межрегион)", titles)
            self.assertIn("Добавить только новые лоты с витрины в games.csv", titles)


class TestProfitChecker(unittest.TestCase):
    def test_profit_calculator_accounts_for_topup_and_withdraw_fees(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            brain = CoreBrain(Path(temp_dir))
            brain.config.update({"topup_fee_percent": 3.0, "withdraw_fee_percent": 3.0})
            brain.get_steam_price = Mock(return_value=(100.0, "USD"))
            brain.get_fx_to_rub = Mock(return_value=90.0)
            stream = io.StringIO()
            with patch("builtins.input", side_effect=["app:42", "kz", "1", "15"]), contextlib.redirect_stdout(stream):
                plugin_profit_checker.calculate_profit(brain)
            output = stream.getvalue()
            self.assertIn("Эквивалент цены Steam", output)
            self.assertIn("Себестоимость с topup fee", output)
            self.assertIn("Рекомендуемая цена FunPay", output)
            self.assertIn("Чистая прибыль", output)
            self.assertIn("+1 390.50 ₽", output)

    def test_gift_thresholds_and_recipient_unavailable_status(self):
        class FakeBrain:
            def __init__(self, source_price, recipient_price):
                self.prices = {"ru": source_price, "kz": recipient_price}

            def get_steam_price(self, target, region):
                return self.prices[region]

            def get_fx_to_rub(self, currency):
                return 1.0

        cases = [
            (91.0, 100.0, "🟢 МОЖНО ОТПРАВИТЬ"),
            (90.0, 100.0, "🟡 РИСК / НА ГРАНИ"),
            (89.0, 100.0, "🔴 НЕЛЬЗЯ ОТПРАВИТЬ"),
            (100.0, None, "НЕЛЬЗЯ ОТПРАВИТЬ (игра заблокирована в регионе получателя)"),
        ]
        for source_price, recipient_price, expected in cases:
            with self.subTest(source_price=source_price, recipient_price=recipient_price):
                stream = io.StringIO()
                recipient_quote = None if recipient_price is None else (recipient_price, "RUB")
                with patch("builtins.input", side_effect=["app:42", "ru", "kz"]), contextlib.redirect_stdout(stream):
                    plugin_profit_checker.check_gift(FakeBrain((source_price, "RUB"), recipient_quote))
                self.assertIn(expected, stream.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)

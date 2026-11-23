"""Regression coverage for data access, complete aggregates and agent recovery."""
import copy
import unittest
from unittest.mock import Mock

import pandas as pd

from modules.analytics_agent import answer_question
from modules.analytics_tools import AnalysisError, AnalysisTools
from test_analytics import response, snapshot


class CapabilityTests(unittest.TestCase):
    def test_products_search_needs_neither_recipe_nor_materials(self):
        data = snapshot()
        data["frames"] = {"Products": data["frames"]["Products"]}
        result = AnalysisTools(data).execute("products", {"name": "bReA"})
        self.assertEqual(result["rows"][0]["Product_ID"], "P1")
        self.assertEqual(result["rows"][0]["Utpris"], 30)
        self.assertEqual(result["sources"], ["Products"])

    def test_product_name_filter_and_recipe_scaling(self):
        tools = AnalysisTools(snapshot())
        production = tools.execute("production", {"product_name": "bread"})
        self.assertEqual(production["rows"][0]["Quantity_Produced"], 3)
        self.assertEqual(tools.execute("production", {"product_name": "unknown"})["rows"], [])
        recipe = tools.execute("recipe", {"product_name": "BREAD", "quantity": 2.5})
        self.assertEqual(recipe["rows"][0]["Required_Qty"], 500)
        self.assertEqual(recipe["rows"][0]["Component_Name"], "Flour")
        self.assertEqual(recipe["rows"][0]["Unit"], "g")

    def test_recipe_needs_no_prices_or_production(self):
        data = snapshot()
        del data["frames"]["Production_Log"]
        del data["frames"]["Insatsvara"]["Pris (Kr)"]
        result = AnalysisTools(data).execute("recipe", {"product_id": "P1"})
        self.assertEqual(result["rows"][0]["Required_Qty"], 200)
        self.assertNotIn("Production_Log", result["sources"])

    def test_ambiguous_names_keep_all_candidates(self):
        data = snapshot()
        data["frames"]["Products"].loc[1] = ["P2", "Bread special", 40]
        result = AnalysisTools(data).execute("products", {"name": "bread"})
        self.assertEqual({row["Product_ID"] for row in result["rows"]}, {"P1", "P2"})

    def test_targeted_stock_ignores_unrelated_invalid_rows(self):
        data = snapshot()
        data["frames"]["Insatsvara"]["Antal"] = pd.Series([10, "bad"], dtype=object)
        data["frames"]["Inbound_Log"]["Total_Base_Qty"] = pd.Series([1000, "bad"], dtype=object)
        original = copy.deepcopy(data)
        result = AnalysisTools(data).execute("current_stock", {"item_name": "flour"})
        self.assertEqual(result["rows"][0]["Current_Stock"], 10300)
        for name in data["frames"]:
            pd.testing.assert_frame_equal(data["frames"][name], original["frames"][name])
        with self.assertRaises(AnalysisError):
            AnalysisTools(data).execute("current_stock", {"item_id": "502"})

    def test_targeted_margin_keeps_nested_dependencies_only(self):
        data = snapshot()
        data["frames"]["Products"].loc[1] = ["P2", "Two breads", 50]
        data["frames"]["Products"].loc[2] = ["BROKEN", "No recipe", 10]
        data["frames"]["BOM"].loc[1] = ["P2", "P1", 2]
        data["frames"]["Insatsvara"]["Pris (Kr)"] = pd.Series([50, "bad"], dtype=object)
        result = AnalysisTools(data).execute("margins", {"product_id": "P2"})
        self.assertEqual(result["rows"][0]["Kostpris"], 20)
        with self.assertRaises(AnalysisError):
            AnalysisTools(data).execute("margins", {"product_id": "BROKEN"})
        data["frames"]["BOM"].loc[0, "SI"] = "P2"
        with self.assertRaisesRegex(AnalysisError, "Cykel"):
            AnalysisTools(data).execute("margins", {"product_id": "P2"})

    def test_numeric_validation_follows_product_date_and_supplier_filters(self):
        data = snapshot()
        data["frames"]["Production_Log"].loc[1] = ["2025-01-01", "BAD", "bad"]
        tools = AnalysisTools(data)
        self.assertEqual(tools.execute("production", {"product_name": "bread"})["rows"][0]["Quantity_Produced"], 3)
        self.assertEqual(tools.execute("production", {"start_date": "2026-01-01"})["rows"][0]["Quantity_Produced"], 3)
        data["frames"]["Inbound_Log"].loc[1, "Leverantör"] = "Other"
        data["frames"]["Inbound_Log"]["Total_Base_Qty"] = pd.Series([1000, "bad"], dtype=object)
        result = AnalysisTools(data).execute("inbound", {"supplier": "S1"})
        self.assertEqual(result["rows"][0]["Total_Base_Qty"], 1000)

    def test_inventory_value_uses_base_units_and_complete_total(self):
        tools = AnalysisTools(snapshot())
        result = tools.execute("inventory_value", {"summary": "sum", "metric": "Stock_Value_SEK"})
        # 10,300 g * 0.05 SEK/g + 12 boxes * 2 SEK/box.
        self.assertEqual(result["rows"][0]["Value"], 539)
        self.assertEqual(result["rows"][0]["Unknown_Count"], 0)
        data = snapshot()
        data["frames"]["Insatsvara"]["Pris (Kr)"] = pd.Series([50, None], dtype=object)
        result = AnalysisTools(data).execute("inventory_value", {"summary": "sum", "metric": "Stock_Value_SEK"})
        self.assertIsNone(result["rows"][0]["Value"])
        self.assertEqual(result["rows"][0]["Unknown_Count"], 1)

    def test_pages_rankings_and_summary_use_more_than_one_hundred_rows(self):
        data = snapshot()
        data["frames"]["Production_Log"] = pd.DataFrame([
            {"Datum": "2026-10-01", "Product_ID": f"P{i:03}", "Quantity_Produced": i}
            for i in range(1, 206)])
        tools = AnalysisTools(data)
        first = tools.execute("production", {})
        second = tools.execute("production", {"offset": first["next_offset"]})
        third = tools.execute("production", {"offset": second["next_offset"]})
        self.assertEqual([len(page["rows"]) for page in (first, second, third)], [100, 100, 5])
        self.assertIsNone(third["next_offset"])
        self.assertEqual(len({row["Product_ID"] for page in (first, second, third) for row in page["rows"]}), 205)
        ranked = tools.execute("production", {"sort_by": "Quantity_Produced", "sort_order": "desc", "limit": 1})
        self.assertEqual(ranked["rows"][0]["Product_ID"], "P205")
        for operation, expected in [("sum", 21115), ("average", 103), ("max", 205), ("min", 1)]:
            result = tools.execute("production", {"summary": operation, "metric": "Quantity_Produced", "limit": 1})
            self.assertEqual(result["rows"][0]["Value"], expected)
        self.assertEqual(tools.execute("production", {"summary": "count"})["rows"][0]["Row_Count"], 205)

    def test_summary_preserves_units_and_unknowns(self):
        result = AnalysisTools(snapshot()).execute("current_stock", {"summary": "sum", "metric": "Current_Stock"})
        self.assertEqual({(row["Typ"], row["Value"]) for row in result["rows"]}, {("g", 10300), ("st", 12)})
        data = snapshot()
        data["frames"]["Insatsvara"] = data["frames"]["Insatsvara"].iloc[:0]
        data["frames"]["BOM"]["SI"] = "unknown"
        with self.assertRaisesRegex(AnalysisError, "Enhet saknas"):
            AnalysisTools(data).execute("recipe", {"product_id": "P1", "summary": "sum", "metric": "Required_Qty"})

    def test_new_arguments_are_validated(self):
        for tool, args in [
            ("production", {"offset": True}), ("production", {"offset": -1}),
            ("production", {"sort_by": "__class__"}), ("production", {"sort_order": "bad"}),
            ("production", {"summary": "sum"}), ("production", {"metric": "Utpris"}),
            ("margins", {"summary": "sum", "metric": "Vinstmarginal (%)"}),
            ("recipe", {}), ("recipe", {"product_id": "P1", "quantity": True}),
            ("recipe", {"product_id": "P1", "quantity": float("inf")}),
        ]:
            with self.subTest(tool=tool, args=args), self.assertRaises(AnalysisError):
                AnalysisTools(snapshot()).execute(tool, args)

    def test_completely_empty_sheets_are_supported(self):
        data = snapshot()
        data["frames"] = {name: pd.DataFrame() for name in data["frames"]}
        tools = AnalysisTools(data)
        for name in ("products", "materials", "inventory_value", "margins", "production"):
            with self.subTest(name=name):
                self.assertEqual(tools.execute(name, {})["rows"], [])
        self.assertEqual(tools.execute("recipe", {"product_id": "P1"})["rows"], [])

    def test_new_tools_do_not_mutate_snapshot(self):
        data = snapshot()
        original = copy.deepcopy(data)
        tools = AnalysisTools(data)
        for name, args in [("products", {"name": "bread"}), ("recipe", {"product_id": "P1", "quantity": 10}),
                           ("inventory_value", {"summary": "sum", "metric": "Stock_Value_SEK"})]:
            tools.execute(name, args)
        for name in data["frames"]:
            pd.testing.assert_frame_equal(data["frames"][name], original["frames"][name])

    def test_unrelated_recipe_errors_do_not_block_targeted_consumption(self):
        data = snapshot()
        data["frames"]["BOM"].loc[1] = ["BROKEN", "502", "bad"]
        data["frames"]["Production_Log"].loc[1] = ["2026-10-02", "BROKEN", "bad"]
        result = AnalysisTools(data).execute("consumption", {"item_name": "flour"})
        self.assertEqual(result["rows"][0]["Consumed_Qty"], 600)
        with self.assertRaises(AnalysisError):
            AnalysisTools(data).execute("consumption", {"item_name": "box"})

    def test_recipe_keeps_subproduct_metadata_without_expanding_it(self):
        data = snapshot()
        data["frames"]["Products"].loc[1] = ["P2", "Two breads", 50]
        data["frames"]["BOM"].loc[1] = ["P2", "P1", 2]
        data["frames"]["BOM"]["Enhet"] = "st"
        result = AnalysisTools(data).execute("recipe", {"product_id": "P2"})
        self.assertEqual(len(result["rows"]), 1)
        self.assertEqual(result["rows"][0]["Component_Name"], "Bread")
        self.assertEqual(result["rows"][0]["Required_Qty"], 2)


class RecoveryTests(unittest.TestCase):
    def ask(self, client):
        return answer_question("Vad kostar artikel 501?", [], AnalysisTools(snapshot()), "fake", "fake", client=client)

    def test_no_tool_refusal_is_recovered_with_evidence(self):
        client = Mock()
        client.models.generate_content.side_effect = [
            response("Jag saknar verktyg."), response(calls=[("materials", {"item_id": "501"})]),
            response("50 SEK per förpackning.")]
        result = self.ask(client)
        self.assertEqual(result["evidence"][0]["rows"][0]["Pris (Kr)"], 50)
        self.assertEqual(client.models.generate_content.call_count, 3)

    def test_invalid_tool_arguments_can_be_corrected(self):
        client = Mock()
        client.models.generate_content.side_effect = [
            response(calls=[("production", {"name": "Bread"})]), response("Cannot retrieve."),
            response(calls=[("production", {"product_name": "Bread"})]), response("3 st.")]
        result = self.ask(client)
        self.assertTrue(result["evidence"][0]["error"])
        self.assertEqual(result["evidence"][1]["rows"][0]["Quantity_Produced"], 3)

    def test_cached_tool_does_not_block_a_different_lookup(self):
        client = Mock()
        client.models.generate_content.side_effect = [
            response(calls=[("materials", {"item_id": "501"})]),
            response(calls=[("materials", {"item_id": "501"})]),
            response(calls=[("current_stock", {"item_id": "501"})]), response("Svar med underlag.")]
        result = self.ask(client)
        self.assertEqual([entry["tool"] for entry in result["evidence"]], ["materials", "current_stock"])
        self.assertEqual(client.models.generate_content.call_count, 4)

    def test_clarification_preserves_a_specific_question(self):
        client = Mock()
        client.models.generate_content.return_value = response(calls=[("request_clarification", {"question": "Menar du inköpspris per hink eller per förpackning?"})])
        result = self.ask(client)
        self.assertIn("per hink", result["answer"])
        self.assertEqual(result["evidence"], [])
        self.assertEqual(client.models.generate_content.call_count, 1)

    def test_invalid_clarification_is_rejected(self):
        client = Mock()
        client.models.generate_content.return_value = response(calls=[("request_clarification", {"question": ""})])
        with self.assertRaisesRegex(AnalysisError, "följdfråga"):
            self.ask(client)

"""Run with python tests/light_mapping_browser.py after installing Playwright and Chromium."""

import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

FRONTEND = Path(__file__).resolve().parents[1] / "custom_components/ads_multi/frontend"


class LightMappingTests(unittest.TestCase):
    def setUp(self):
        playwright = self.enterContext(sync_playwright())
        browser = self.enterContext(playwright.chromium.launch())
        self.page = page = browser.new_page()
        page.route(
            "http://manager.test/*",
            lambda route: route.fulfill(
                path=FRONTEND / route.request.url.split("/")[-1]
            ),
        )
        page.route(
            "http://manager.test/",
            lambda route: route.fulfill(
                content_type="text/html",
                body='<script type="module" src="/plc-symbol-browser.js"></script>',
            ),
        )
        page.goto("http://manager.test/")

    def test_picker_shows_the_same_function_block_symbols_as_the_browser(self):
        page = self.page
        page.evaluate(
            """() => {
                const panel = document.createElement("ads-multi-symbol-browser");
                panel.dialog = document.createElement("dialog");
                panel.configuration = {templates: []};
                panel.editor = {mode: "light", mapping: {}, name: "Test", base: ""};
                panel.catalogs.set(panel.entryId, {symbols: [
                    {name: "MAIN.fbLight", type: "FB_Light"},
                    {name: "MAIN.fbLight.bOn", type: "BOOL", supported_type: "BOOL"},
                    {name: "MAIN.fbLight.fbDim.level", type: "T_LEVEL", supported_type: "BYTE"},
                    {name: "MAIN.fbLight.fbDim.raw", type: "UINT"},
                    {name: "MAIN.fbLight.states[1]", type: "STRING", supported_type: "STRING"},
                ]});
                document.body.replaceChildren(panel.symbolBrowser(), panel.renderEditor(), panel.dialog);
            }"""
        )
        browser = page.locator(".browser")
        dialog = page.locator("dialog")

        def paths(container):
            return container.locator(".symbol-name").evaluate_all(
                "items => items.map(item => item.title)"
            )

        browser.locator('input[type="search"]').fill("fblight")
        expected = paths(browser)
        level = "MAIN.fbLight.fbDim.level"
        state = "MAIN.fbLight.bOn"
        self.assertIn(level, expected)
        self.assertIn("MAIN.fbLight.fbDim.raw", expected)
        self.assertIn("MAIN.fbLight.states[1]", expected)

        for index, valid, invalid in ((0, state, level), (1, level, state)):
            command = page.locator(".mapping-role").nth(index).locator(".signal").first
            command.locator("button").click()
            search = dialog.locator('input[type="search"]')
            search.fill("fblight")
            self.assertEqual(paths(dialog), expected)
            self.assertTrue(dialog.get_by_title(invalid, exact=True).is_disabled())
            search.fill("fbDim.raw")
            self.assertIn("MAIN.fbLight.fbDim.raw", paths(dialog))
            search.fill("")
            for path in ("MAIN", "MAIN.fbLight", "MAIN.fbLight.fbDim"):
                dialog.get_by_title(path, exact=True).click()
            dialog.get_by_title(valid, exact=True).click()
            self.assertFalse(dialog.is_visible())
            self.assertEqual(command.locator("input").input_value(), valid)
        self.assertEqual(command.locator("select").input_value(), "BYTE")

    def test_saved_types_match_the_form(self):
        page = self.page
        for mode in ("light", "template", "batch"):
            with self.subTest(mode=mode):
                page.evaluate(
                    """mode => {
                    const panel = document.createElement("ads-multi-symbol-browser");
                    const mapping = {};
                    panel.configuration = {templates: [{name: "Basic"}]};
                    panel.editor = {
                        mode, mapping, name: "Test", base: "", template: "Basic",
                        items: [{name: "Test", path: "GVL.Light", override: mapping}],
                    };
                    window.saved = null;
                    panel.mutate = (_, data) => {
                        window.saved = data.template?.mapping ?? data.lights[0].mapping;
                    };
                    document.body.replaceChildren(panel.renderEditor());
                }""",
                    mode,
                )
                roles = page.locator(".mapping-role")
                roles.first.locator('input[type="text"]').first.fill("bOn")
                for role in (roles.nth(1), roles.nth(2)):
                    fields = role.locator('input[type="text"]')
                    fields.first.fill("command")
                    role.locator("select").first.select_option("REAL")
                    fields.last.fill("feedback")
                    self.assertEqual(role.locator("select").last.input_value(), "INT")
                page.locator('button[type="submit"]').click()
                saved = page.evaluate("window.saved")
                for key in ("brightness", "color_temp"):
                    self.assertEqual(saved[key]["type"], "REAL")
                    self.assertEqual(saved[key]["feedback"]["type"], "INT")
                self.assertNotIn("feedback", saved["on_off"])

                types = roles.nth(1).locator("select")
                types.last.select_option("BYTE")
                types.first.select_option("DINT")
                page.locator('button[type="submit"]').click()
                brightness = page.evaluate("window.saved.brightness")
                self.assertEqual(brightness["type"], "DINT")
                self.assertEqual(brightness["feedback"]["type"], "BYTE")


if __name__ == "__main__":
    unittest.main()

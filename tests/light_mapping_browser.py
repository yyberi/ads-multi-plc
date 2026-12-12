"""Run with python tests/light_mapping_browser.py after installing Playwright and Chromium."""

import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright

FRONTEND = Path(__file__).resolve().parents[1] / "custom_components/ads_multi/frontend"


class LightMappingTests(unittest.TestCase):
    def test_saved_types_match_the_form(self):
        playwright = self.enterContext(sync_playwright())
        browser = self.enterContext(playwright.chromium.launch())
        page = browser.new_page()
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

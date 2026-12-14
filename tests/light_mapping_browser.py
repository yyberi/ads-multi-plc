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

    def test_room_editor_sensor_choices_and_mode_mapping(self):
        page = self.page
        page.set_default_timeout(3000)
        page.evaluate(
            """() => {
                const panel = window.panel = document.createElement("ads-multi-symbol-browser");
                panel.configuration = {templates: [], climate_templates: []};
                panel.status = document.createElement("div");
                panel.render = () => document.body.replaceChildren(panel.renderEditor(), panel.status);
                panel.mutate = (command, fields) => { window.saved = {command, ...fields}; };
                panel.openEditor("climate", {name: "Office"});
            }"""
        )
        page.get_by_label("Temperature sensors", exact=True).select_option("both")
        page.get_by_label("Wall sensor (°C)", exact=True).fill("MAIN.wall")
        page.get_by_label("Floor sensor (°C)", exact=True).fill("MAIN.floor")
        page.get_by_label("Temperature shown on thermostat", exact=True).select_option("floor")
        page.get_by_label("Command", exact=True).fill("MAIN.target")
        page.get_by_label("Operating mode control", exact=True).select_option("mapped")
        page.get_by_label("Command", exact=True).last.fill("MAIN.mode")
        page.get_by_label("Feedback", exact=True).last.fill("MAIN.actual")
        page.get_by_label("Heat", exact=True).fill("10")
        page.get_by_label("Cool", exact=True).fill("20")
        page.get_by_role("button", name="Save", exact=True).click()
        saved = page.evaluate("window.saved")
        self.assertEqual(saved["command"], "save_climates")
        mapping = saved["climates"][0]["mapping"]
        self.assertEqual(mapping["primary"], "floor")
        self.assertEqual(mapping["wall"]["name"], "MAIN.wall")
        self.assertEqual(mapping["mode"]["values"], {"heat": 10, "cool": 20})
        self.assertEqual(mapping["mode"]["feedback"]["name"], "MAIN.actual")
        self.assertNotIn("fixed_mode", mapping)
        page.get_by_label("Temperature sensors", exact=True).select_option("floor")
        page.get_by_label("Operating mode control", exact=True).select_option("cool")
        page.get_by_role("button", name="Save", exact=True).click()
        mapping = page.evaluate("window.saved.climates[0].mapping")
        self.assertNotIn("wall", mapping)
        self.assertNotIn("mode", mapping)
        self.assertEqual(mapping["fixed_mode"], "cool")

    def test_finnish_room_template_with_floor_only_override(self):
        page = self.page
        page.set_default_timeout(4000)
        page.evaluate(
            """() => {
                const panel = window.panel = document.createElement("ads-multi-symbol-browser");
                panel.hass = {language: "fi", callWS: async ({type}) => ({
                    get: {name: "ADS"},
                    plcs: [{id: "test", name: "Test", entity_count: 0}],
                    configuration: {templates: [], entities: [], climate_templates: [{
                        name: "Huone", mapping: {
                            target: {name: "set", type: "REAL", feedback: {name: "act", type: "REAL"}},
                            wall: {name: "wall", type: "REAL"}, floor: {name: "floor", type: "REAL"},
                            primary: "wall", fixed_mode: "heat",
                            preset: {name: "preset", type: "INT", values: {Home: 10, Away: 20}},
                        }
                    }]},
                })[type.split("/").pop()]};
                panel.mutate = (command, fields) => { window.saved = {command, ...fields}; };
                document.body.replaceChildren(panel);
            }"""
        )
        page.get_by_role("button", name="Entiteetit", exact=True).click()
        page.get_by_role("button", name="Monta huonetta").click()
        page.get_by_label("Malli", exact=True).select_option("Huone")
        page.get_by_placeholder("GVL_HA.Rooms[1]").fill("Rooms[1]")
        page.get_by_role("button", name="Lisää polku").click()
        page.get_by_role("button", name="Ohita mallin kytkentä").click()
        page.get_by_label("Lämpötila-anturit", exact=True).select_option("floor")
        page.get_by_role("button", name="Luo termostaatit").click()
        mapping = page.evaluate("window.saved.climates[0].mapping")
        self.assertEqual(mapping["floor"]["name"], "Rooms[1].floor")
        self.assertEqual(mapping["target"]["feedback"]["name"], "Rooms[1].act")
        self.assertEqual(mapping["preset"]["values"], {"Home": 10, "Away": 20})
        self.assertIsNone(mapping["wall"])
        self.assertEqual(mapping["primary"], "floor")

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
        page.locator(".light-options input").first.check()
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

    def test_select_boolean_from_browser_and_light_picker(self):
        page = self.page
        name = "LIGHTS.fbRoom.bRemoteControl"
        page.evaluate(
            """name => {
                const panel = document.createElement("ads-multi-symbol-browser");
                const catalog = {symbols: [{name, type: "BOOL", supported_type: "BOOL"}]};
                panel.hass = {language: "fi", callWS: async ({type}) => ({
                    get: {name: "ADS"},
                    plcs: [{id: "test", name: "Test", entity_count: 0}],
                    configuration: {templates: [], entities: []},
                    symbols: catalog,
                    preview: {[name]: true},
                })[type.split("/").pop()]};
                document.body.replaceChildren(panel);
            }""",
            name,
        )
        page.get_by_role("button", name="Symboliselain").click()
        page.locator(".browser input[type=search]").fill(name)
        row = page.locator(".browser .symbol-row").filter(has_text="bRemoteControl")
        row.get_by_title(name).click()
        self.assertEqual(row.locator("output").inner_text(), "TRUE")
        row.get_by_role("button", name="Käytä polkua").click()
        signals = page.locator(".mapping-role").first.locator(".signal")
        command = signals.first.locator("input")
        self.assertEqual(command.input_value(), name)
        command.fill("")
        signals.first.locator("button").click()
        dialog = page.locator("dialog")
        dialog.locator("input[type=search]").fill("bRemoteControl")
        dialog.get_by_text("Valitse", exact=True).click()
        self.assertFalse(dialog.is_visible())
        self.assertEqual(command.input_value(), name)

        signals.last.locator("button").click()
        dialog.locator("input[type=search]").fill(name)
        dialog.get_by_text("BOOL", exact=True).click(timeout=2500)
        self.assertFalse(dialog.is_visible())
        self.assertEqual(signals.last.locator("input").input_value(), name)
        self.assertEqual(signals.last.locator("select").input_value(), "BOOL")

    def test_light_rgb_and_extra_entities(self):
        page = self.page
        page.evaluate(
            """() => {
                const panel = document.createElement("ads-multi-symbol-browser");
                window.panel = panel;
                panel.hass = {language: "fi", callWS: async ({type}) => ({
                    get: {name: "ADS"},
                    plcs: [{id: "test", name: "Test", entity_count: 0}],
                    configuration: {templates: [], entities: []},
                    symbols: {symbols: [
                        {name: "MAIN.seconds", type: "DWORD", supported_type: "DWORD"},
                        {name: "MAIN.reset", type: "BOOL", supported_type: "BOOL"}
                    ]}
                })[type.split("/").pop()]};
                panel.mutate = (_, data) => { window.saved = structuredClone(data.lights[0]); };
                document.body.replaceChildren(panel);
            }"""
        )
        page.get_by_role("button", name="Hallitse entiteettejä").click()
        page.get_by_role("button", name="Lisää entiteetti").click()
        page.get_by_role("button", name="Valo", exact=True).click()
        page.get_by_label("Valon nimi").fill("Test")
        roles = page.locator(".mapping-role")
        self.assertEqual(roles.count(), 1)
        roles.first.locator("input").first.fill("MAIN.on")
        page.get_by_label("RGB").check()
        for index, key in enumerate(("red", "green", "blue"), start=1):
            roles.nth(index).locator("input").first.fill("MAIN." + key)
        for label, name, symbol, invalid in (
            ("Lisää sensori", "Käyttöaika", "MAIN.seconds", "MAIN.reset"),
            ("Lisää painike", "Nollaus", "MAIN.reset", "MAIN.seconds"),
        ):
            page.get_by_role("button", name=label).click()
            row = page.locator(".light-extra").last
            row.locator("input").first.fill(name)
            row.locator(".signal button").click()
            dialog = page.locator("dialog")
            dialog.locator("input[type=search]").fill("MAIN")
            self.assertTrue(dialog.get_by_title(invalid, exact=True).is_disabled())
            dialog.get_by_title(symbol, exact=True).click()
        # A manual path must obey the same rules as the picker, even after
        # type inference or a later change of the type selector.
        sensor, command = page.locator(".light-extra .signal input").all()
        submit = page.locator('button[type="submit"]')
        sensor.fill("MAIN.manualCount")
        command.fill(" main.Seconds ")
        submit.click()
        self.assertIsNone(page.evaluate("window.saved"))
        self.assertIn("DWORD", page.evaluate("panel.status.textContent"))
        command.fill("MAIN.manualReset")
        submit.click()
        self.assertEqual(
            page.evaluate("window.saved.mapping.entities[1].name"), "MAIN.manualReset"
        )
        page.evaluate("window.saved = null")
        sensor.fill("MAIN.seconds")
        page.locator(".light-extra .signal select").first.select_option("INT")
        submit.click()
        self.assertIsNone(page.evaluate("window.saved"))
        page.locator(".light-extra .signal select").first.select_option("DWORD")
        command.fill("MAIN.reset")
        page.get_by_label("Yksikkö").fill("s")
        page.get_by_label("Laskurin tilastointi").select_option("total_increasing")
        page.locator('button[type="submit"]').click()
        saved = page.evaluate("window.saved.mapping")
        self.assertEqual(
            saved["red"], {"name": "MAIN.red", "type": "BYTE", "min": 0, "max": 255}
        )
        self.assertEqual(saved["entities"][0]["type"], "DWORD")
        self.assertEqual(saved["entities"][0]["state_class"], "total_increasing")
        self.assertEqual(saved["entities"][1]["type"], "BOOL")
        page.evaluate(
            'panel.openEditor("light", {name: "Test", id: "test", ...saved.mapping})'
        )
        self.assertTrue(page.get_by_label("RGB").is_checked())
        self.assertEqual(page.locator(".light-extra").count(), 2)
        page.get_by_label("RGB").uncheck()
        page.locator(".light-extra").first.get_by_role("button", name="Poista").click()
        page.locator('button[type="submit"]').click()
        changed = page.evaluate("window.saved.mapping")
        self.assertEqual(set(changed), {"on_off", "entities"})
        self.assertEqual(changed["entities"], saved["entities"][1:])

    def test_template_type_check_uses_current_sample_path_at_save(self):
        page = self.page
        page.set_default_timeout(3000)
        page.evaluate(
            """() => {
                const panel = document.createElement("ads-multi-symbol-browser");
                panel.status = document.createElement("p");
                panel.editor = {mode: "template", mapping: {}, name: "Test", base: ""};
                panel.catalogs.set(panel.entryId, {symbols: [
                    {name: "MAIN.level", type: "T_LEVEL", supported_type: "BYTE"},
                    {name: "OTHER.level", type: "UINT", supported_type: null}
                ]});
                window.saved = null;
                panel.mutate = (_, data) => { window.saved = structuredClone(data); };
                document.body.replaceChildren(panel.status, panel.renderEditor());
            }"""
        )
        page.locator(".mapping-role .signal input").first.fill("level")
        sample = page.get_by_label("Sample structure path", exact=True)
        for base, kind in (("MAIN", "BYTE"), ("OTHER", "UINT")):
            sample.fill(base)
            page.locator('button[type="submit"]').click()
            self.assertIsNone(page.evaluate("window.saved"))
            self.assertIn(
                f"{base}.level ({kind})",
                page.locator("p[data-error=true]").inner_text(),
            )
        sample.fill("UNKNOWN")
        page.locator('button[type="submit"]').click()
        saved = page.evaluate("window.saved")
        self.assertEqual(saved["base"], "UNKNOWN")
        self.assertEqual(saved["template"]["mapping"]["on_off"]["name"], "level")

    def test_template_example_protects_unsaved_mapping(self):
        page = self.page
        page.set_default_timeout(3000)
        page.evaluate(
            """() => {
                const panel = document.createElement("ads-multi-symbol-browser");
                window.panel = panel;
                panel.hass = {language: "fi", callWS: async ({type}) => ({
                    get: {name: "ADS"},
                    plcs: [{id: "test", name: "Test", entity_count: 0}],
                    configuration: {templates: [], entities: []},
                    symbols: {symbols: [{name:"MAIN.bOn", type:"BOOL", supported_type:"BOOL"}]}
                })[type.split("/").pop()]};
                document.body.replaceChildren(panel);
            }"""
        )
        page.get_by_role("button", name="Mallit", exact=True).click()
        page.get_by_role("button", name="Uusi malli").click()
        example = page.get_by_role("button", name="Käytä esimerkkikytkentää")
        self.assertTrue(example.is_enabled())
        for label, name, symbol in (
            ("Lisää sensori", "Käyttöaika", "seconds"),
            ("Lisää painike", "Nollaus", "reset"),
        ):
            page.get_by_role("button", name=label).click()
            self.assertTrue(example.is_disabled())
            row = page.locator(".light-extra").last
            row.locator("input").first.fill(name)
            row.locator(".signal input").fill(symbol)
        before = page.evaluate("window.panel.editor.mapping")
        example.dispatch_event("click")
        self.assertEqual(page.evaluate("window.panel.editor.mapping"), before)
        remove = page.locator(".light-extra").get_by_role("button", name="Poista")
        remove.first.click()
        self.assertTrue(example.is_disabled())
        remove.first.click()
        self.assertTrue(example.is_enabled())
        command = page.locator(".mapping-role .signal").first
        command.locator("input").fill("bCmd")
        self.assertTrue(example.is_disabled())
        command.locator("input").fill("")
        self.assertTrue(example.is_enabled())
        command.locator("button").click()
        dialog = page.locator("dialog")
        dialog.locator("input[type=search]").fill("bOn")
        dialog.get_by_title("MAIN.bOn", exact=True).click()
        self.assertTrue(example.is_disabled())
        command.locator("input").fill("")
        example.click()
        self.assertEqual(command.locator("input").input_value(), "bCmdOn")

    def test_homekit_cross_plc_export_and_disable(self):
        page = self.page
        page.set_default_timeout(3000)
        page.evaluate(
            """() => {
                const panel = document.createElement("ads-multi-symbol-browser");
                window.requests = [];
                const config = {
                    enabled: false, manual: ["light.etuovi"], domains: [], revision: "a", selected: ["light.mh4"],
                    message: "hkReloadFailed",
                    plcs: [
                        {name: "TALO-CX7000", entities: [
                            {name: "Etuovi", id:"light.etuovi", platform:"light"},
                            {name: "Piha", id:"light.piha", platform:"light"},
                            {name: "Nollaus", id:"button.reset", platform:"button"},
                        ]},
                        {name: "AUTOTALLI", entities: [
                            {name: "Ovi", id:"binary_sensor.ovi", platform:"binary_sensor"},
                            {name: "MH4", id:"light.mh4", disabled:true, platform:"light"},
                            {name: "Valo", id:null, disabled:true, platform:"light"},
                        ]}
                    ]
                };
                panel.hass = {language: "fi", callWS: async (req) => {
                    const op = req.type.split("/").pop();
                    if (op === "homekit") {
                        const result = {...config};
                        delete config.message;
                        return result;
                    }
                    if (op === "save_homekit") {
                        window.requests.push(req);
                        Object.assign(config, { enabled:req.enabled, selected:req.selected, revision:"b", message:"saved" });
                    }
                    return {get:{name:"Beckhoff ADS (Multi-PLC)"}, plcs:[{id:"test",name:"PLC",entity_count:5}],
                        configuration:{templates:[], entities:[]}, homekit:config, save_homekit:config}[op];
                }};
                document.body.replaceChildren(panel);
            }"""
        )
        page.get_by_role("button", name="HomeKit", exact=True).click()
        warning = page.get_by_text("HomeKitin uudelleenlataus epäonnistui", exact=False)
        warning.wait_for()
        page.locator(".homekit").get_by_role(
            "button", name="Lataa näkymä uudelleen"
        ).click()
        warning.wait_for(state="hidden")
        toggle = page.get_by_label("Ota ADS-vienti käyttöön")
        self.assertFalse(toggle.is_checked())
        self.assertTrue(page.get_by_label("Piha").is_disabled())
        toggle.check()
        self.assertTrue(page.get_by_label("Etuovi").is_checked())
        self.assertTrue(page.get_by_label("Etuovi").is_disabled())
        page.get_by_label("Piha").check()
        search = page.locator(".homekit input[type=search]")
        search.fill("autotalli")
        self.assertFalse(page.get_by_label("Piha").is_visible())
        page.get_by_label("binary_sensor.ovi").check()
        search.fill("")
        self.assertTrue(page.get_by_label("MH4").is_checked())
        self.assertTrue(page.get_by_label("MH4").is_disabled())
        self.assertEqual(page.locator(".hk-count").inner_text(), "Valittu 3")
        save = page.get_by_role("button", name="Tallenna ja lataa HomeKit uudelleen")
        save.click()
        self.assertEqual(
            page.evaluate("requests[0].selected"),
            ["light.piha", "binary_sensor.ovi", "light.mh4"],
        )
        self.assertTrue(page.get_by_label("Piha").is_checked())
        self.assertFalse(page.get_by_label("Nollaus").is_checked())
        page.set_viewport_size({"width": 390, "height": 844})
        self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 390)
        toggle.uncheck()
        save.click()
        self.assertFalse(page.evaluate("requests[1].enabled"))
        self.assertIn("light.mh4", page.evaluate("requests[1].selected"))
        self.assertEqual(page.evaluate("requests[1].revision"), "b")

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
                page.locator(".light-options input").nth(0).check()
                page.locator(".light-options input").nth(1).check()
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

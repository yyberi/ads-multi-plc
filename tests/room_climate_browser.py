"""Run with Playwright and Chromium against a temporary Home Assistant instance."""

import asyncio
import json
import re
import socket
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import Mock, patch

import pyads
import yaml
from homeassistant import auth, bootstrap, loader
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from playwright.async_api import async_playwright, expect

from custom_components import ads_multi
from custom_components.ads_multi.climate_profiles import validate_climate_profile
from custom_components.ads_multi.const import DOMAIN

CARD = "ads-room-climate-card"
PLUS = re.compile("increment|Nosta tavoitelämpötilaa")
MINUS = re.compile("decrement|Laske tavoitelämpötilaa")
# minimum, step, initial setpoint, ADS type
GRIDS = {
    "offset": (15.1, 0.2, 20.1, "REAL"),
    "quarter": (5, 0.25, 20.25, "REAL"),
    "fine": (5, 0.05, 20.15, "REAL"),
    "shifted": (15.25, 0.5, 20.25, "REAL"),
    "half": (5, 0.5, 20, "REAL"),
    "whole": (5, 1, 20, "INT"),
    "tenth": (5, 0.1, 20.1, "REAL"),
}


async def check_grid(page, plc, coordinator, key, *, fahrenheit=False):
    minimum, step, initial, kind = GRIDS[key]
    entity = f"climate.{key}"
    card = page.locator(CARD).first
    native = page.locator("hui-thermostat-card").filter(has_text="Native")
    await card.evaluate("(el, entity) => el.setConfig({entity})", entity)

    def display(value):
        return round(value * 1.8 + 32, 6) if fahrenheit else value

    async def wait_target(value):
        await page.wait_for_function(
            """([id, value]) => document.querySelector("home-assistant").hass
                .states[id].attributes.temperature === value""",
            arg=[entity, display(value)],
            timeout=3000,
        )

    await wait_target(initial)

    async def click(width, direction, expected):
        if width:
            await card.evaluate("(el,w) => el.style.width = w + 'px'", width)
            await expect(card.get_by_role("spinbutton")).to_have_count(
                int(width == 200)
            )
            if key == "shifted" and width == 340 and direction == 1:
                reading = "68,45 °F" if fahrenheit else "20,25 °C"
                await expect(card.locator(".exact")).to_contain_text(reading)
            container = card
        else:
            container = native
        if width == 200:
            button = container.get_by_role(
                "button", name=PLUS if direction > 0 else MINUS
            )
        else:
            button = container.get_by_role("button", name="", exact=True).nth(
                int(direction > 0)
            )
        count = plc.write_by_name.call_count
        await button.click()
        await page.wait_for_function(
            "() => window.temperatures.length > 0", timeout=3000
        )
        sent = await page.evaluate("window.temperatures.splice(0)")
        assert len(sent) == 1 and isclose(sent[0], display(expected), abs_tol=1e-9), (
            key,
            width,
            sent,
            display(expected),
        )
        await wait_target(expected)
        assert plc.write_by_name.call_count == count + 1
        plc.write_by_name.assert_called_with(
            key, expected, pyads.PLCTYPE_INT if kind == "INT" else pyads.PLCTYPE_REAL
        )

    if key == "offset" and not fahrenheit:
        for width, direction, expected in [
            (340, 1, 20.3),
            (200, 1, 20.5),
            (200, 1, 20.7),
            (340, -1, 20.5),
            (200, -1, 20.3),
            (340, -1, 20.1),
        ]:
            await click(width, direction, expected)
    else:
        for width in [0, 340, 200] if key == "half" and fahrenheit else [340, 200]:
            await click(width, 1, round(initial + step, 5))
            await click(width, -1, initial)
    if key in ("offset", "half"):
        for edge, direction in ((minimum, -1), (34.9 if key == "offset" else 35, 1)):
            before = round(edge - direction * step, 5)
            coordinator.async_set_updated_data({**coordinator.data, key: before})
            await wait_target(before)
            await click(200, direction, edge)
            await expect(
                card.get_by_role("button", name=PLUS if direction > 0 else MINUS)
            ).to_be_disabled()
            await click(340, -direction, before)
        coordinator.async_set_updated_data({**coordinator.data, key: initial})
        await wait_target(initial)


async def check_card(hass, host, plc, coordinator):
    owner = await hass.auth.async_create_user(
        "Test", group_ids=[auth.const.GROUP_ID_ADMIN]
    )
    refresh = await hass.auth.async_create_refresh_token(owner, client_id=host + "/")
    tokens = {
        "access_token": hass.auth.async_create_access_token(refresh),
        "refresh_token": refresh.token,
        "hassUrl": host,
        "clientId": host + "/",
        "expires": int((time() + 1200) * 1000),
        "expires_in": 1200,
    }
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        errors = []

        async def open_view(path, width):
            page = await browser.new_page(
                viewport={"width": width, "height": 930},
                reduced_motion="reduce",
                color_scheme="dark",
                locale="fi-FI",
            )
            page.set_default_timeout(10000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            await page.add_init_script(
                "localStorage.setItem('hassTokens', "
                + json.dumps(json.dumps(tokens))
                + ")"
            )
            await page.add_init_script(
                """localStorage.setItem("selectedLanguage", '"fi"')"""
            )
            await page.goto(host + "/lovelace/" + path)
            return page

        page = await open_view("0", 390)
        card = page.locator(CARD).first
        await expect(card.locator(".output strong")).to_have_text("35 %")
        await expect(card.locator(".fill")).to_have_attribute("style", "width: 35%;")
        await expect(card.get_by_role("slider")).to_have_count(1)
        await expect(card.locator(".sensors strong")).to_have_text("24,2 °C")
        await expect(card.get_by_role("radio", name="Lämmitys")).to_be_checked()
        await expect(card.get_by_text("Toimintatila", exact=True)).to_be_hidden()
        await expect(card.get_by_role("button", name="Kotona")).to_be_visible()
        assert await card.evaluate("""card =>
            ["climate.tyohuone", "climate.bath", "climate.makuuhuone_3"].includes(card.constructor.getStubConfig(card._hass).entity) &&
            card.scrollWidth <= card.clientWidth
        """)
        plc.write_by_name.assert_not_called()
        await card.get_by_role("button", name="", exact=True).nth(1).click()
        await expect(card.get_by_text("21 °C", exact=True)).to_be_visible()

        async def expect_target(value):
            await page.wait_for_function(
                """value => document.querySelector("home-assistant").hass
                    .states["climate.tyohuone"].attributes.temperature === value""",
                arg=value,
            )
            plc.write_by_name.assert_called_with("target", value, pyads.PLCTYPE_REAL)

        await expect_target(21.0)
        # Resize only the card, as in a desktop grid with multiple columns.
        controls = card.get_by_role("spinbutton", name="Tavoitelämpötila")
        await expect(controls).to_have_count(0)
        for width in (267, 180, 160):
            await card.evaluate("(el, width) => el.style.width = width + 'px'", width)
            await expect(controls).to_be_visible()
            await expect(card.get_by_role("button", name=MINUS)).to_be_visible()
            await expect(card.get_by_role("button", name=PLUS)).to_be_visible()
            assert await card.evaluate("card => card.scrollWidth <= card.clientWidth")
        await card.get_by_role("button", name=MINUS).click()
        await expect_target(20.5)
        await card.get_by_role("button", name=PLUS).click()
        await expect_target(21.0)
        await card.evaluate("el => el.style.width = '268px'")
        await expect(controls).to_have_count(0)
        await expect(card.get_by_role("button", name="", exact=True)).to_have_count(2)
        await card.evaluate("el => el.style.removeProperty('width')")
        await card.get_by_role("radio", name="Jäähdytys").click()
        await expect(card.locator(".output.cool")).to_be_visible()
        plc.write_by_name.assert_called_with("mode", 2, pyads.PLCTYPE_INT)
        for raw, text in [(0, "0 %"), (None, "—"), (32.5, "32,5 %")]:
            coordinator.async_set_updated_data({**coordinator.data, "output": raw})
            await expect(card.locator(".output strong")).to_have_text(text)

        await page.set_viewport_size({"width": 1200, "height": 900})
        await page.emulate_media(color_scheme="light")
        await card.evaluate("""card => {
          const editor = card.constructor.getConfigElement();
          editor.hass = card._hass;
          editor.setConfig(card.config);
          editor.style.cssText = "background:var(--card-background-color);position:fixed;inset:0;z-index:100;padding:15px;overflow:auto";
          document.querySelector("home-assistant").shadowRoot.append(editor);
          editor.addEventListener("config-changed", event => {
             card.setConfig(event.detail.config);
             editor.setConfig(event.detail.config);
          });
        }""")
        editor = page.locator(CARD + "-editor")
        await editor.get_by_role("textbox", name="Lähdön nimi").fill("Ohjaus")
        await expect(card.locator(".output span")).to_have_text("Ohjaus")
        await editor.get_by_role("switch", name="Näytä lähtöpalkki").click()
        await expect(card.locator(".track")).to_be_hidden()
        await expect(card.locator(".output strong")).to_have_text("32,5 %")
        await editor.get_by_role("switch", name="Näytä toimintatilat").click()
        await expect(card.get_by_role("radiogroup")).to_have_count(0)
        await editor.get_by_role("switch", name="Näytä säätimen lähtö").click()
        await expect(card.locator(".output")).to_be_hidden()
        await editor.get_by_role("switch", name="Näytä säätimen lähtö").click()
        await expect(card.locator(".output span")).to_have_text("Ohjaus")
        await expect(card.locator(".track")).to_be_hidden()
        assert await card.evaluate(
            "card => card.config.type === 'custom:ads-room-climate-card'"
        )
        assert plc.write_by_name.call_count == 4
        await card.evaluate("""card => card.setConfig({entity: "climate.bath"})""")
        await expect(card.locator(".output")).to_be_hidden()
        await expect(card.locator(".sensors button")).to_have_count(0)
        await expect(card.get_by_role("slider")).to_have_count(1)
        await expect(card.get_by_role("radiogroup")).to_have_count(0)
        # A fixed mode is informational, even when there is no mode control.
        mode = card.locator(".mode")
        await expect(mode).to_be_visible()
        await expect(mode.locator("span")).to_have_text("Toimintatila")
        await expect(mode.locator("strong")).to_have_text("Lämmitys")
        await editor.evaluate(
            """editor => editor.setConfig({entity: "climate.bath"})"""
        )
        toggle = editor.get_by_role("switch", name="Näytä toimintatilat")
        await toggle.click()
        await expect(mode).to_be_hidden()
        await toggle.click()
        await expect(mode).to_be_visible()
        await editor.evaluate("editor => editor.remove()")
        await page.set_viewport_size({"width": 360, "height": 800})
        await expect(mode).to_be_in_viewport()
        assert plc.write_by_name.call_count == 4
        await page.close()
        page = await open_view("rooms", 1904)
        cards = page.locator(CARD)
        await expect(cards).to_have_count(3)
        wide, short_label, long_label = (cards.nth(i) for i in range(3))
        await expect(wide.get_by_role("button", name="", exact=True)).to_have_count(2)
        await expect(wide.get_by_role("spinbutton")).to_have_count(0)
        for narrow in (short_label, long_label):
            await expect(narrow.get_by_role("button", name=MINUS)).to_be_visible()
            await expect(narrow.get_by_role("button", name=PLUS)).to_be_visible()
            await expect(narrow.locator(".mode span")).to_have_text("Toimintatila")
            # Standard Finnish labels should fit without breaking words.
            assert await narrow.locator(".mode span, .output span").evaluate_all(
                """labels => labels.every(label => {
                    const range = document.createRange();
                    range.selectNodeContents(label);
                    return range.getClientRects().length === 1;
                })"""
            )
        heights = await cards.evaluate_all("cards => cards.map(c => c.offsetHeight)")
        assert heights[1] == heights[2], heights
        await short_label.get_by_role("button", name=PLUS).click()
        await page.wait_for_function(
            """() => document.querySelector("home-assistant").hass
                .states["climate.makuuhuone_3"].attributes.temperature === 22.5"""
        )
        plc.write_by_name.assert_called_with("bed_target", 22.5, pyads.PLCTYPE_REAL)
        await page.close()
        for fahrenheit in (False, True):
            if fahrenheit:
                hass.config.units = US_CUSTOMARY_SYSTEM
                coordinator.async_set_updated_data(dict(coordinator.data))
            page = await open_view("steps", 1200)
            await expect(page.locator(CARD).get_by_role("slider")).to_have_count(1)
            await page.evaluate("""() => {
                const hass = document.querySelector("home-assistant").hass;
                const send = hass.connection.sendMessagePromise.bind(hass.connection);
                window.temperatures = [];
                hass.connection.sendMessagePromise = (msg, ...args) => {
                    if (msg.type === "call_service" && msg.domain === "climate" && msg.service === "set_temperature") {
                        if (window.rejectNext) {
                            window.rejectNext = false;
                            return Promise.reject({message: "Simulated service failure"});
                        }
                        window.temperatures.push(msg.service_data.temperature);
                    }
                    return send(msg, ...args);
                };
            }""")
            for key in ("half", "whole", "shifted") if fahrenheit else GRIDS:
                await check_grid(page, plc, coordinator, key, fahrenheit=fahrenheit)
            if not fahrenheit:
                card = page.locator(CARD)
                count = plc.write_by_name.call_count
                await page.evaluate("window.rejectNext = true")
                await card.get_by_role("button", name=PLUS).click()
                await expect(card.get_by_role("alert")).to_have_text(
                    "Lämpötilan asetus epäonnistui."
                )
                assert plc.write_by_name.call_count == count
                spinner = card.get_by_role("spinbutton")
                await spinner.press("ArrowUp")
                await expect(spinner).to_have_attribute("aria-valuenow", "20.2")
                await expect(card.get_by_role("alert")).to_be_hidden()
                plc.write_by_name.assert_called_with("tenth", 20.2, pyads.PLCTYPE_REAL)
            await page.close()
        await browser.close()
        assert not errors, errors


async def main():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "custom_components").mkdir()
        (root / "custom_components" / DOMAIN).symlink_to(
            Path(ads_multi.__file__).parent
        )
        (root / ".storage").mkdir()
        (root / ".storage/onboarding").write_text(
            json.dumps(
                {
                    "version": 4,
                    "minor_version": 1,
                    "key": "onboarding",
                    "data": {
                        "done": ["user", "core_config", "analytics", "integration"]
                    },
                }
            )
        )
        card = {
            "type": f"custom:{CARD}",
            "entity": "climate.tyohuone",
            "name": "Työhuone",
            "sensors": ["sensor.tyohuone_lattialampotila"],
        }
        bedroom = {"type": f"custom:{CARD}", "entity": "climate.makuuhuone_3"}
        narrow = {**bedroom, "grid_options": {"columns": 6, "rows": "auto"}}
        rooms = {
            "type": "sections",
            "path": "rooms",
            "max_columns": 4,
            "sections": [
                {
                    "type": "grid",
                    "column_span": 4,
                    "cards": [
                        {**bedroom, "grid_options": {"columns": 9, "rows": "auto"}},
                        {**narrow, "output_name": "Ohjaus %"},
                        narrow,
                    ],
                }
            ],
        }
        (root / "ui-lovelace.yaml").write_text(
            yaml.safe_dump(
                {
                    "views": [
                        {"title": "Rooms", "cards": [card]},
                        rooms,
                        {
                            "path": "steps",
                            "cards": [
                                {"type": f"custom:{CARD}", "entity": "climate.offset"},
                                {
                                    "type": "thermostat",
                                    "entity": "climate.half",
                                    "name": "Native",
                                },
                            ],
                        },
                    ]
                }
            )
        )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        hass = HomeAssistant(directory)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        plc = Mock()
        plc.add_device_notification.side_effect = [(index, 0) for index in range(1, 64)]
        plc.notification.return_value = lambda callback: callback
        samples = dict(
            wall=22.1,
            floor=24.2,
            target=20.5,
            output=35,
            mode=1,
            preset=1,
            humidity=45,
            bed_target=22,
            bed_output=4.6,
        )
        plc.read_by_name.side_effect = lambda name, _: samples[name]
        profile = validate_climate_profile(
            {
                "profile_type": "climate",
                "name": "Työhuone",
                "id": "office",
                **{
                    key: {"name": key}
                    for key in ("wall", "floor", "target", "output", "humidity")
                },
                "mode": {"name": "mode", "values": {"off": 0, "heat": 1, "cool": 2}},
                "preset": {"name": "preset", "values": {"Kotona": 1, "Poissa": 2}},
            }
        )
        bath = validate_climate_profile(
            {
                "profile_type": "climate",
                "name": "Bath",
                "id": "bath",
                "floor": {"name": "floor"},
                "target": {"name": "target"},
            }
        )
        bedroom_profile = validate_climate_profile(
            {
                "profile_type": "climate",
                "name": "Makuuhuone 3",
                "id": "bedroom",
                "wall": {"name": "wall"},
                "target": {"name": "bed_target"},
                "output": {"name": "bed_output"},
            }
        )
        grids = []
        for key, (minimum, step, initial, kind) in GRIDS.items():
            samples[key] = initial
            grids.append(
                validate_climate_profile(
                    {
                        "profile_type": "climate",
                        "name": key,
                        "id": key,
                        "wall": {"name": "wall"},
                        "target": {
                            "name": key,
                            "min": minimum,
                            "step": step,
                            "type": kind,
                        },
                    }
                )
            )
        with (
            patch.object(ads_multi, "create_plc_connection", return_value=plc),
            patch.object(ads_multi, "resolve_local_ip", return_value="192.0.2.20"),
        ):
            try:
                await bootstrap.async_from_config_dict(
                    {
                        "frontend": {},
                        "recorder": {},
                        "lovelace": {"mode": "yaml"},
                        "http": {"server_host": "127.0.0.1", "server_port": port},
                        DOMAIN: {},
                    },
                    hass,
                )
                await hass.async_start()
                hass.config.language = "fi"
                result = await hass.config_entries.flow.async_init(
                    DOMAIN,
                    context={"source": "import"},
                    data={
                        "plc_name": "PLC",
                        "ams_net_id": "192.0.2.1.1.1",
                        "ip_address": "192.0.2.1",
                    },
                )
                entry = result["result"]
                hass.config_entries.async_update_entry(
                    entry,
                    options={
                        "device_profiles": [profile, bath, bedroom_profile, *grids]
                    },
                )
                await hass.async_block_till_done()
                coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
                await check_card(hass, f"http://127.0.0.1:{port}", plc, coordinator)
            finally:
                await hass.async_stop(force=True)


if __name__ == "__main__":
    asyncio.run(main())

import { button, element, icon } from "./ui.js";

const CARD = "ads-room-climate-card";
// HA hides the dial buttons below 250px of content plus 8px padding on each side.
const DIAL_BUTTON_WIDTH = 250 + 2 * 8;
const DEFAULTS = {
  show_current_as_primary: false,
  show_modes: true,
  show_presets: true,
  show_output: true,
  show_output_bar: true,
};
const LABELS = {
  target: ["Target temperature", "Tavoitelämpötila"],
  increase: ["Increase target temperature", "Nosta tavoitelämpötilaa"],
  decrease: ["Decrease target temperature", "Laske tavoitelämpötilaa"],
  failed: ["Could not set the temperature.", "Lämpötilan asetus epäonnistui."],
  entity: ["Thermostat", "Termostaatti"],
  name: ["Room name", "Huoneen nimi"],
  show_current_as_primary: ["Emphasize current temperature", "Korosta nykyistä lämpötilaa"],
  show_modes: ["Show operating modes", "Näytä toimintatilat"],
  mode: ["Operating mode", "Toimintatila"],
  show_presets: ["Show presets", "Näytä esiasetukset"],
  show_output: ["Show controller output", "Näytä säätimen lähtö"],
  output_name: ["Output label", "Lähdön nimi"],
  show_output_bar: ["Show output bar", "Näytä lähtöpalkki"],
  sensors: ["Additional sensors", "Lisäanturit"],
  output: ["Controller output", "Säätimen lähtö"],
};
const label = (hass, key) => LABELS[key][hass.language === "fi" ? 1 : 0];

function setpoint(attributes, requested, direction = 0) {
  const { min_temp: min, max_temp: max, target_temp_step: step } = attributes;
  if (![min, max, step, requested].every(Number.isFinite) || step <= 0) return requested;
  const index = Math.round((requested - min) / step);
  const last = Math.round((max - min) / step);
  const next = Math.max(0, Math.min(last, index + direction));
  return Number((min + next * step).toPrecision(15));
}

// HA can replace both HTMLElement and the custom element registry during startup.
// Wait before defining either class so they use the same registry as the dashboard.
await customElements.whenDefined("home-assistant");

class RoomClimateEditor extends HTMLElement {
  constructor() {
    super();
    this.form = element("ha-form");
    this.attachShadow({ mode: "open" }).append(this.form);
    this.form.schema = [
      { name: "entity", required: true, selector: { entity: { domain: "climate" } } },
      { name: "name", selector: { text: {} } },
      ...Object.keys(DEFAULTS).map(name => ({ name, selector: { boolean: {} } })),
      { name: "output_name", selector: { text: {} } },
      { name: "sensors", selector: { entity: { domain: "sensor", multiple: true } } },
    ];
    this.form.addEventListener("value-changed", event => {
      event.stopPropagation();
      this.dispatchEvent(new CustomEvent("config-changed", {
        bubbles: true, composed: true, detail: { config: event.detail.value },
      }));
    });
  }

  set hass(hass) {
    if (this.form.hass?.language !== hass.language) {
      this.form.computeLabel = field => label(hass, field.name);
    }
    this.form.hass = hass;
  }

  setConfig(config) {
    this.form.data = { ...DEFAULTS, ...config };
  }
}

class RoomClimateCard extends HTMLElement {
  static getConfigElement() {
    return element(CARD + "-editor");
  }

  static getStubConfig(hass) {
    const rooms = Object.keys(hass.states).filter(id => id.startsWith("climate."));
    const entity = rooms.find(id => hass.entities?.[id]?.platform === "ads_multi")
      ?? rooms.find(id => "control_output" in hass.states[id].attributes) ?? rooms[0];
    return { entity: entity ?? "" };
  }

  constructor() {
    super();
    this.control = element("div", { class: "control" });
    this.compact = false;
    this.resizeObserver = new ResizeObserver(([entry]) => {
      const width = entry.contentRect.width;
      const compact = width < DIAL_BUTTON_WIDTH;
      if (width > 0 && compact !== this.compact) {
        this.compact = compact;
        this.update();
      }
    });
    this.minus = button("", () => this.adjust(-1), {}, "minus");
    this.plus = button("", () => this.adjust(1), {}, "plus");
    this.target = element("span", { role: "spinbutton", tabindex: 0 });
    this.target.addEventListener("keydown", event => {
      const direction = { ArrowUp: 1, ArrowDown: -1, Home: -Infinity, End: Infinity }[event.key];
      if (direction === undefined) return;
      event.preventDefault();
      this.adjust(direction);
    });
    this.buttons = element("div", { class: "buttons", hidden: true }, this.minus, this.target, this.plus);
    this.exact = element("div", { class: "exact", hidden: true });
    this.error = element("div", { class: "error", role: "alert", hidden: true });
    this.modeLabel = element("span");
    this.modeValue = element("strong");
    this.mode = element("div", { class: "mode", hidden: true },
      element("div", { class: "row" }, icon("tune-variant"), this.modeLabel, this.modeValue));
    this.outputLabel = element("span");
    this.outputValue = element("strong");
    this.fill = element("div", { class: "fill" });
    this.track = element("div", { class: "track", "aria-hidden": true }, this.fill);
    this.output = element("div", { class: "output", hidden: true },
      element("div", { class: "row" }, icon("gauge"), this.outputLabel, this.outputValue), this.track);
    this.sensors = element("div", { class: "sensors" });
    this.attachShadow({ mode: "open" }).append(
      element("link", { rel: "stylesheet", href: new URL("./ads-room-climate-card.css", import.meta.url) }),
      element("ha-card", {}, this.control, this.buttons, this.exact, this.error, this.mode, this.output, this.sensors),
    );
  }

  connectedCallback() {
    this.resizeObserver.observe(this.control);
  }

  disconnectedCallback() {
    this.resizeObserver.disconnect();
  }

  setConfig(config) {
    if (!/^climate\.\w+$/.test(config.entity)) throw new Error("Select a climate entity.");
    if (config.sensors != null && (!Array.isArray(config.sensors)
      || config.sensors.some(id => !/^sensor\.\w+$/.test(id)))) {
      throw new Error("sensors must be a list of sensor entity IDs.");
    }
    this.error.hidden = true;
    this.config = { ...DEFAULTS, ...config };
    this.sensorRows = (config.sensors ?? []).map(id => {
      const row = button("", () => this.dispatchEvent(new CustomEvent("hass-more-info", {
        bubbles: true, composed: true, detail: { entityId: id },
      })), { class: "row" });
      const name = element("span");
      const value = element("strong");
      row.append(name, value);
      return { id, row, name, value };
    });
    this.sensors.replaceChildren(...this.sensorRows.map(sensor => sensor.row));
    this.update();
  }

  set hass(hass) {
    const previous = this._hass;
    this._hass = hass;
    if (!this.config || !hass) return;
    if (previous && previous.locale === hass.locale && previous.language === hass.language
        && previous.states[this.config.entity] === hass.states[this.config.entity]
        && this.sensorRows.every(({ id }) => previous.states[id] === hass.states[id])) {
      if (this.thermostat) this.updateDial();
      return;
    }
    this.update();
  }

  getCardSize() {
    return 8 + (this.sensorRows?.length ?? 0);
  }

  // HA's compact target-temperature feature rounds relative to zero. Use
  // the same minimum and increment as the PLC, in HA's display units.
  updateButtons(room) {
    const hass = this._hass;
    const { min_temp: min, max_temp: max, target_temp_step: step, temperature } = room?.attributes ?? {};
    const available = [min, max, step, temperature].every(Number.isFinite)
      && step > 0 && max > min && room.state !== "unavailable";
    this.buttons.hidden = !this.compact || !available;
    // The HA dial formats the target using the decimal places of the step
    // alone. A minimum of 15.25 with a 0.5 step needs one more digit.
    const digits = String(step).split(".")[1]?.length ?? 0;
    this.exact.hidden = this.compact || !available || Number(temperature.toFixed(digits)) === temperature;
    if (this.buttons.hidden && this.exact.hidden) return;
    const unit = hass.config.unit_system.temperature;
    const value = new Intl.NumberFormat(hass.language, { maximumFractionDigits: 12 }).format(temperature);
    if (!this.exact.hidden) {
      this.exact.textContent = label(hass, "target") + " " + value + " " + unit;
      return;
    }
    this.minus.setAttribute("aria-label", label(hass, "decrease"));
    this.plus.setAttribute("aria-label", label(hass, "increase"));
    this.minus.disabled = !!this.pending || temperature <= min;
    this.plus.disabled = !!this.pending || temperature >= max;
    this.target.textContent = value;
    this.target.setAttribute("aria-label", label(hass, "target"));
    this.target.setAttribute("aria-valuetext", this.target.textContent + " " + unit);
    this.target.setAttribute("aria-valuenow", temperature);
    this.target.setAttribute("aria-valuemin", min);
    this.target.setAttribute("aria-valuemax", max);
    this.target.setAttribute("aria-busy", String(!!this.pending));
  }

  async adjust(direction) {
    if (this.buttons.hidden || this.pending || (direction > 0 ? this.plus : this.minus).disabled) return;
    const { entity } = this.config;
    const room = this._hass.states[entity];
    const value = setpoint(room.attributes, room.attributes.temperature, direction);
    this.pending = true;
    this.updateButtons(room);
    try {
      await this.sendTemperature({ entity_id: entity, temperature: value });
    } finally {
      this.pending = false;
      this.updateButtons(this._hass.states[this.config.entity]);
    }
  }

  async sendTemperature(data) {
    this.error.hidden = true;
    try {
      return await this._hass.callService("climate", "set_temperature", data);
    } catch {
      if (data.entity_id === this.config.entity) {
        this.error.textContent = label(this._hass, "failed");
        this.error.hidden = false;
        // Drop the dial's optimistic value after a rejected request.
        this.controlKey = undefined;
        this.update();
      }
    }
  }

  updateDial() {
    // Scope the adapter to this one child card. HA also rounds drag gestures
    // relative to zero. Never modify the shared hass object or other services.
    const hass = this._hass;
    const { entity } = this.config;
    this.thermostat.hass = {
      ...hass,
      callService: (domain, service, data, ...rest) => {
        if (domain === "climate" && service === "set_temperature" && data?.entity_id === entity
            && Number.isFinite(data.temperature)) {
          const temperature = setpoint(hass.states[entity].attributes, data.temperature);
          return this.sendTemperature({ ...data, temperature });
        }
        return hass.callService(domain, service, data, ...rest);
      },
    };
  }

  // Keep the native dial, mode and preset controls.
  updateControl(attributes) {
    if (!this.helpers) {
      this.loading ??= window.loadCardHelpers().then(helpers => {
        this.helpers = helpers;
        this.update();
      }).catch(error => {
        this.control.textContent = error.message;
      });
      return;
    }
    const { entity, name, show_current_as_primary, show_modes, show_presets } = this.config;
    const features = [];
    if (show_modes && attributes.hvac_modes?.length > 1) {
      features.push({ type: "climate-hvac-modes" });
    }
    if (show_presets && attributes.preset_modes?.length) {
      features.push({ type: "climate-preset-modes" });
    }
    const config = { type: "thermostat", entity, name: name || undefined, show_current_as_primary, features };
    const key = JSON.stringify(config);
    if (key !== this.controlKey) {
      this.controlKey = key;
      this.thermostat = this.helpers.createCardElement(config);
      this.control.replaceChildren(this.thermostat);
    }
    this.updateDial();
  }

  update() {
    const hass = this._hass;
    const config = this.config;
    if (!hass || !config) return;
    const room = hass.states[config.entity];
    const attributes = room?.attributes ?? {};
    this.updateControl(attributes);
    this.updateButtons(room);

    // A single HVAC mode is still useful information, but offers no choice.
    this.mode.hidden = !config.show_modes || attributes.hvac_modes?.length !== 1;
    if (!this.mode.hidden) {
      this.modeLabel.textContent = label(hass, "mode");
      this.modeValue.textContent = hass.formatEntityState(room);
    }

    this.output.hidden = !config.show_output || !("control_output" in attributes);
    if (!this.output.hidden) {
      const raw = attributes.control_output;
      const available = room.state !== "unavailable" && Number.isFinite(raw);
      this.outputLabel.textContent = config.output_name || label(hass, "output");
      if (this.language !== hass.language || !this.percent) {
        this.language = hass.language;
        this.percent = new Intl.NumberFormat(hass.language, { style: "percent", maximumFractionDigits: 1 });
      }
      this.outputValue.textContent = available ? this.percent.format(raw / 100) : "—";
      this.track.hidden = !config.show_output_bar || !available;
      this.fill.style.width = available ? Math.min(100, Math.abs(raw)) + "%" : "0%";
      this.output.classList.toggle("cool", attributes.hvac_action === "cooling" || room.state === "cool");
    }
    for (const { id, name, value } of this.sensorRows) {
      const sensor = hass.states[id];
      name.textContent = sensor?.attributes.friendly_name ?? id;
      value.textContent = sensor ? hass.formatEntityState(sensor) : "—";
    }
  }
}

if (!customElements.get(CARD)) {
  customElements.define(CARD + "-editor", RoomClimateEditor);
  customElements.define(CARD, RoomClimateCard);
  window.customCards ??= [];
  window.customCards.push({
    type: CARD, name: "ADS Room Climate", preview: true,
    description: "ADS Multi-PLC · Room thermostat with controller output",
  });
}

import { button, element, field, select, text } from "./ui.js";

const MODES = ["heat", "cool", "heat_cool", "auto"];
const INTEGER = ["BYTE", "WORD", "DWORD", "INT", "DINT"];
const NUMERIC = [...INTEGER, "REAL", "LREAL"];
const SIGNALS = ["wall", "floor", "target", "mode", "preset", "heating", "cooling", "humidity", "output"];
const KEYS = [...SIGNALS, "primary", "fixed_mode"];

export function roomMapping(profile) {
  return structuredClone(Object.fromEntries(KEYS.filter((key) => profile[key] != null).map((key) => [key, profile[key]])));
}

export function resolveRoom(mapping, resolve) {
  const result = roomMapping(mapping);
  for (const role of SIGNALS) {
    const point = result[role];
    if (!point) continue;
    point.name = resolve(point.name);
    if (point.feedback) point.feedback.name = resolve(point.feedback.name);
  }
  return result;
}

function codeFields(point, role, t) {
  const group = element("div", { class: "room-codes" });
  point.values ||= {};
  const code = (name, value, change) => text(value, change, {
    type: "number", step: 1, "aria-label": name,
  });
  if (role === "mode") {
    for (const key of ["off", ...MODES]) {
      group.append(field(t(key), code(t(key), point.values[key], (value) => {
        if (value === "") delete point.values[key];
        else point.values[key] = Number(value);
      })));
    }
    return group;
  }
  point.rows ||= Object.entries(point.values);
  const add = (row) => {
    const label = text(row[0], (value) => { row[0] = value; }, { required: true });
    const value = code(t("plcCode"), row[1], (input) => { row[1] = input; });
    value.required = true;
    const line = element("div", { class: "inline" }, field(t("presetName"), label), field(t("plcCode"), value),
      button(t("remove"), () => { point.rows.splice(point.rows.indexOf(row), 1); line.remove(); }, { class: "small" }, "close"));
    group.append(line);
  };
  point.rows.forEach(add);
  return element("div", { class: "room-presets" }, group, button(t("addPreset"), () => {
    const row = ["", ""];
    point.rows.push(row);
    add(row);
  }, { class: "small" }, "plus"));
}

export function roomFields(panel, mapping, relative) {
  const t = (key) => panel.t(key);
  const signal = (point, label, kinds = NUMERIC) => {
    point.type ||= kinds.includes("REAL") ? "REAL" : kinds.includes("INT") ? "INT" : "BOOL";
    return panel.signalField(point, label, kinds, relative);
  };
  const pair = (point, kinds = NUMERIC) => {
    const command = signal(point, "command", kinds);
    point.feedback ||= { type: point.type };
    return [command, signal(point.feedback, "feedback", kinds)];
  };
  const section = (key, ...items) => element("div", { class: "mapping-role" }, element("h3", {}, t(key)), items);
  const form = element("fieldset", {}, element("legend", {}, t("mapping")));
  const target = mapping.target ||= {};
  if (!mapping.floor && !mapping.wall) mapping.wall = {};
  const sensors = mapping.wall && mapping.floor ? "both" : mapping.floor ? "floor" : "wall";
  const choices = (keys) => keys.map((key) => [key, t(key)]);
  const sensorPoints = { wall: mapping.wall || {}, floor: mapping.floor || {} };
  const sensorInputs = section("temperatures");
  const showSensors = (value) => {
    sensorInputs.replaceChildren();
    for (const role of ["wall", "floor"]) {
      if (value === role || value === "both") {
        mapping[role] = sensorPoints[role];
        sensorInputs.append(signal(mapping[role], role));
      } else delete mapping[role];
    }
    if (value !== "both") mapping.primary = value;
    else {
      mapping.primary ||= "wall";
      sensorInputs.append(field(t("primary"), select(mapping.primary, choices(["wall", "floor"]),
        (key) => { mapping.primary = key; }, t("primary"))));
    }
  };
  showSensors(sensors);
  form.append(field(t("temperatures"), select(sensors, choices(["wall", "floor", "both"]), showSensors, t("temperatures"))),
    sensorInputs, element("p", { class: "hint" }, t("primaryHelp")));
  const limits = ["min", "max", "step"].map((key, index) => field(t(key), text(target[key] ?? [5, 35, ""][index],
    (value) => { target[key] = value; }, { type: "number", step: "any", required: key !== "step", placeholder: t("automatic") })));
  form.append(section("target", pair(target), element("div", { class: "room-codes" }, limits),
    element("p", { class: "hint" }, t("stepHelp"))));

  const modePoint = mapping.mode || {};
  const modeInputs = element("div", {});
  const showMode = (mode) => {
    modeInputs.replaceChildren();
    if (mode === "mapped") {
      delete mapping.fixed_mode;
      mapping.mode = modePoint;
      modeInputs.append(section("mode", pair(modePoint, INTEGER), codeFields(modePoint, "mode", t)),
        element("p", { class: "hint" }, t("modeHelp")));
    } else {
      mapping.fixed_mode = mode;
      delete mapping.mode;
    }
  };
  const mode = mapping.mode ? "mapped" : mapping.fixed_mode || "heat";
  showMode(mode);
  form.append(field(t("modeControl"), select(mode, choices([...MODES, "mapped"]), showMode, t("modeControl"))), modeInputs);
  const toggles = element("div", { class: "actions light-options" });
  form.append(toggles);
  for (const role of ["heating", "cooling", "humidity", "output", "preset"]) {
    const point = mapping[role] || {};
    const toggle = element("input", { type: "checkbox" });
    const block = element("div", {});
    toggle.checked = Boolean(mapping[role]);
    const update = () => {
      block.replaceChildren();
      if (!toggle.checked) {
        delete mapping[role];
        return;
      }
      mapping[role] = point;
      if (role === "preset") {
        block.append(section(role, pair(point, INTEGER), codeFields(point, role, t)));
      } else {
        const kinds = ["heating", "cooling"].includes(role) ? ["BOOL"] : NUMERIC;
        block.append(element("div", { class: "mapping-role" }, signal(point, role, kinds)));
      }
    };
    toggle.addEventListener("change", update);
    toggles.append(element("label", { class: "check-field" }, toggle, t(role)));
    form.append(block);
    update();
  }
  return form;
}

export function cleanRoom(panel, mapping, base = "", override = false) {
  const result = roomMapping(mapping);
  for (const role of SIGNALS) {
    const point = result[role];
    if (!point) continue;
    if (!point.feedback?.name?.trim()) delete point.feedback;
    for (const signal of [point, point.feedback].filter(Boolean)) {
      signal.name = signal.name?.trim();
      if (!signal.name) throw new Error(panel.t(role) + " – " + panel.t("path"));
      if (panel.editor.mode !== "template" || base) panel.validateSignalType(signal, base);
    }
    if (point.step === "") delete point.step;
    if (role === "preset" && point.rows) {
      point.values = Object.fromEntries(point.rows.map(([name, value]) => [name.trim(), Number(value)]));
      if (Object.keys(point.values).length !== point.rows.length) throw new Error(panel.t("invalidCodes"));
      delete point.rows;
    }
    if (["mode", "preset"].includes(role) && !Object.keys(point.values || {}).length) throw new Error(panel.t("invalidCodes"));
  }
  if (override) for (const key of KEYS) result[key] ??= null;
  return result;
}

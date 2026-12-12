export function element(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value !== undefined && value !== false) node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat(Infinity).filter((child) => child != null));
  return node;
}

export function icon(name) {
  return element("ha-icon", { icon: "mdi:" + name, "aria-hidden": "true" });
}

export function button(label, action, attrs = {}, glyph) {
  return element("button", { type: "button", onclick: action, ...attrs }, glyph ? icon(glyph) : null, label);
}

export function field(label, input) {
  return element("label", { class: "field" }, element("span", {}, label), input);
}

export function text(value, onChange, attrs = {}) {
  const input = element("input", { type: "text", ...attrs, oninput: (event) => onChange(event.target.value) });
  input.value = value ?? "";
  return input;
}

export function select(value, choices, onChange, label) {
  const input = element("select", { "aria-label": label, onchange: (event) => onChange(event.target.value) },
    choices.map(([id, name]) => element("option", { value: id }, name)));
  input.value = value;
  return input;
}

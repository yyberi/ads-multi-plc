import { cleanRoom, resolveRoom, roomFields, roomMapping } from "./climate.js";
import { homekitView } from "./homekit.js";
import { strings } from "./strings.js";
import { SymbolTree } from "./symbol-tree.js";
import { button, element, field, icon, select, text } from "./ui.js";

const DOMAIN = "ads_multi";
const API = DOMAIN + "/symbol_browser/";
const HA_SETTINGS = "/config/integrations/integration/ads_multi";
const TABS = ["controllers", "entities", "templates", "homekit", "symbols", "diagnostics"];
const RGB = ["red", "green", "blue"];
const ROLES = ["on_off", "brightness", "color_temp", ...RGB];
const NUMERIC_TYPES = ["BYTE", "WORD", "DWORD", "INT", "DINT", "REAL", "LREAL"];
const VARIABLE_TYPES = ["BOOL", ...NUMERIC_TYPES, "STRING", "TIME"];
const RANGES = { brightness: [0, 100], color_temp: [2700, 6500], red: [0, 255], green: [0, 255], blue: [0, 255] };
const MAX_BATCH = 100;
const ENTITY_PAGE_SIZE = 12;
const EXAMPLE_MAPPING = {
  on_off: { name: "bCmdOn", type: "BOOL", feedback: { name: "bStateOn", type: "BOOL" } },
  brightness: {
    name: "nCmdLevel", type: "BYTE", min: 0, max: 100,
    feedback: { name: "nStateLevel", type: "BYTE" },
  },
};

function fullPath(base, name) {
  return base + (name.startsWith("[") ? "" : ".") + name;
}

function resolveMapping(mapping, base) {
  if (mapping.target) return resolveRoom(mapping, (name) => fullPath(base, name));
  const resolve = (point) => ({ ...point, name: fullPath(base, point.name) });
  const result = {};
  for (const role of ROLES) {
    const point = mapping[role];
    if (!point) continue;
    result[role] = resolve(point);
    if (point.feedback) result[role].feedback = resolve(point.feedback);
  }
  if (mapping.entities) result.entities = mapping.entities.map(resolve);
  return result;
}

function makeEditor(mode, profile = {}) {
  const mapping = Object.fromEntries([...ROLES, "entities"].filter((key) => profile[key]).map((key) => [key, profile[key]]));
  return { mode, id: profile.id, name: profile.name || "", base: "", template: "", mapping: structuredClone(mapping), items: [] };
}

function installLink(label, href, glyph) {
  return element("a", { class: "button-link", href }, icon(glyph), label);
}

function routeInputs(route = {}) {
  const enabled = element("input", { type: "checkbox" });
  enabled.checked = Boolean(route.enable_route_config);
  return {
    enable_route_config: enabled,
    route_username: text(route.route_username, () => {}, { autocomplete: "off" }),
    route_password: text("", () => {}, { type: "password", autocomplete: "new-password" }),
    route_name: text(route.route_name, () => {}),
    route_host: text(route.route_host, () => {}),
  };
}

function formValues(inputs) {
  return Object.fromEntries(Object.entries(inputs).map(([key, input]) => [
    key, input.type === "checkbox" ? input.checked : input.value,
  ]));
}

function variableClassGroup({ type, writable }) {
  if (type === "BOOL") return writable ? "switch" : "binary_sensor";
  if (type === "TIME") return "time";
  if (type === "STRING") return "string";
  return "sensor";
}

function unitForClass(units, currentUnit) {
  if (units.includes(currentUnit)) return currentUnit;
  return units.length === 1 ? units[0] : units.includes("") ? "" : undefined;
}

class AdsMultiManager extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.tab = "controllers";
    this.plcs = [];
    this.entryId = new URLSearchParams(window.location.search).get("config_entry") || "";
    this.configuration = null;
    this.catalogs = new Map();
    this.catalogRequests = new Map();
    this.values = new Map();
    this.selected = new Map();
    this.entityQuery = "";
    this.page = 0;
    this.revision = 0;
  }

  set hass(hass) {
    this._hass = hass;
    if (this.isConnected && !this.ready) this.start();
    this.updateAvailability();
  }

  connectedCallback() {
    if (this._hass && !this.ready) this.start();
    else if (this.ready) this.watchRegistry();
  }

  disconnectedCallback() {
    this.registrySubscription?.then((unsubscribe) => unsubscribe()).catch(() => {});
    this.registrySubscription = null;
    clearTimeout(this.registryRefresh);
  }

  t = (key) => strings[this.language]?.[key] || strings.en[key] || key;

  call(command, fields = {}) {
    return this._hass.callWS({ type: API + command, ...fields });
  }

  start() {
    this.ready = true;
    this.language = (this._hass.locale?.language || this._hass.language || "en").split("-")[0];
    this.nav = element("nav", { class: "manager-tabs", "aria-label": this.t("sections") });
    this.summary = element("div", { class: "summary" });
    this.workspace = element("div", {});
    this.status = element("p", { class: "message", role: "status" });
    this.dialog = element("dialog", { "aria-labelledby": "manager-dialog-title" });
    const title = element("h1", {}, "Beckhoff ADS (Multi-PLC)");
    const version = element("p", { class: "integration-version" });
    const stylesheet = element("link", { rel: "stylesheet", href: new URL("./plc-symbol-browser.css", import.meta.url).href });
    this.shadowRoot.replaceChildren(stylesheet, element("main", {},
      element("header", { class: "heading" },
        element("div", {}, title, version),
        installLink(this.t("backToIntegration"), HA_SETTINGS, "arrow-left")),
      this.nav, this.summary, this.status, this.workspace, this.dialog));
    this.render();
    this.loadPlcs();
    this._hass.callWS({ type: "manifest/get", integration: DOMAIN }).then((manifest) => {
      title.textContent = manifest.name;
      if (manifest.version) version.textContent = this.t("version") + " " + manifest.version;
    }).catch(() => { version.textContent = this.t("versionUnavailable"); });
    this.watchRegistry();
  }

  tell(node, text = "", error = false) {
    node.textContent = text;
    node.dataset.error = String(error);
  }

  async loadPlcs({ keepEditor = false, requestedEntry = this.entryId } = {}) {
    try {
      this.plcs = await this.call("plcs");
      const missing = requestedEntry && !this.plcs.some(({ id }) => id === requestedEntry);
      const entryId = missing ? "" : requestedEntry || this.plcs[0]?.id || "";
      if (keepEditor && entryId === this.entryId) {
        this.renderSummary();
        return;
      }
      await this.selectPlc(entryId);
      if (missing) this.tell(this.status, this.t("plcNotFound"), true);
    } catch (error) {
      this.tell(this.status, error.message || this.t("failed"), true);
    }
  }

  async selectPlc(id) {
    const revision = ++this.revision;
    this.entryId = id;
    this.configuration = null;
    this.editor = null;
    this.searchTree = null;
    this.symbolStatus = null;
    this.page = 0;
    this.selected.clear();
    this.values.clear();
    if (this.dialog.open) this.dialog.close();
    this.tell(this.status);
    this.render();
    if (!id) return;
    try {
      const configuration = await this.call("configuration", { entry_id: id });
      if (revision !== this.revision) return;
      this.configuration = configuration;
      if (this.tab !== "symbols" && this.tab !== "homekit") this.render();
    } catch (error) {
      if (revision === this.revision) this.tell(this.status, error.message || this.t("failed"), true);
    }
  }

  go(tab) {
    this.tab = tab;
    this.editor = null;
    this.tell(this.status);
    this.render();
  }

  render() {
    this.availability = [];
    this.nav.replaceChildren(...TABS.map((tab) => button(this.t(tab === "symbols" ? "symbolBrowser" : tab), () => this.go(tab),
      { "aria-current": tab === this.tab ? "page" : undefined, disabled: this.busy })));
    this.renderSummary();
    if (this.tab === "controllers" || this.tab === "diagnostics") {
      this.workspace.replaceChildren(this.controllers(this.tab === "diagnostics"));
      return;
    }
    if (this.tab === "homekit") {
      this.workspace.replaceChildren(homekitView(this));
      return;
    }
    const toolbar = element("div", { class: "toolbar" }, this.plcSelector());
    this.workspace.replaceChildren(toolbar);
    if (!this.entryId) {
      this.workspace.append(element("p", { class: "hint" }, this.t(this.plcs.length ? "choosePlc" : "noPlcs")));
      return;
    }
    if (this.tab === "symbols") {
      this.workspace.append(this.symbolBrowser());
      return;
    }
    if (!this.configuration) {
      this.workspace.append(element("p", { class: "hint" }, this.t("loading")));
      return;
    }
    this.workspace.append(this.editor ? this.renderEditor() : this.tab === "templates" ? this.renderTemplates() : this.renderEntities(toolbar));
  }

  renderSummary() {
    const online = this.plcs.filter((plc) => plc.online).length;
    const entityCount = this.plcs.reduce((sum, plc) => sum + plc.entity_count, 0);
    const discovered = this.plcs.map((plc) => this.catalogs.get(plc.id)?.symbols.length ?? plc.symbol_count)
      .filter((count) => count != null);
    const stats = [
      [this.t("plcConnections"), online + " / " + this.plcs.length, "server-network", true],
      [this.t("entities"), entityCount, "view-grid-outline", false],
      [this.t("discovered"), discovered.length ? discovered.reduce((sum, count) => sum + count, 0) : "—", "file-tree-outline", false],
    ];
    this.summary.replaceChildren(...stats.map(([label, value, glyph, connection]) => element("div", { class: "stat" },
      element("span", { class: "stat-label" }, icon(glyph), label),
      element("strong", { class: connection && online ? "positive" : "" }, String(value)))));
  }

  plcSelector() {
    const choices = this.plcs.map(({ id, name }) => [id, name]);
    if (!this.entryId) choices.unshift(["", this.t(this.plcs.length ? "choosePlc" : "noPlcs")]);
    const input = select(this.entryId, choices, (id) => this.selectPlc(id), this.t("plc"));
    input.disabled = Boolean(this.busy);
    return field(this.t("plc"), input);
  }

  controllers(diagnostics) {
    const actions = element("div", { class: "actions" },
      diagnostics ? null : button(this.t("addPlc"), () => this.openAddPlc(), { class: "primary" }, "plus"),
      button(this.t("reload"), () => this.loadPlcs(), {}, "refresh"));
    if (!diagnostics) actions.append(
      button(this.t("export"), () => this.openYaml("export"), {}, "download"),
      button(this.t("import"), () => this.openYaml("import"), {}, "upload"));
    const cards = this.plcs.map((plc) => {
      const rows = [
        ["ams", plc.ams_net_id], ["ip", plc.ip_address], ["port", plc.ads_port],
      ];
      if (diagnostics) rows.push(
        ["localIp", plc.current_ip_address], ["pyads", plc.pyads_version],
        ["subscriptionsConfigured", plc.configured_subscriptions], ["subscriptionsActive", plc.active_subscriptions],
        ["subscriptionsFailed", plc.failed_subscriptions], ["discovered", this.catalogs.get(plc.id)?.symbols.length ?? plc.symbol_count],
      );
      return element("article", { class: "card controller", "data-selected": String(!diagnostics && plc.id === this.entryId) },
        element("div", { class: "card-heading" }, element("h2", {}, plc.name), this.connectionStatus(plc)),
        element("dl", {}, rows.map(([key, value]) => [
          element("dt", {}, this.t(key)), element("dd", {}, String(value ?? "—")),
        ])),
        diagnostics ? null : element("div", { class: "row-actions" },
          button(this.t("routeSettings"), () => this.openRouteSettings(plc), {}, "cog-outline"),
          button(this.t("openEntities"), async () => {
            this.go("entities");
            await this.selectPlc(plc.id);
          }, {}, "view-grid-outline"),
          button(this.t("removePlc"), () => this.confirmRemovePlc(plc), { class: "danger" }, "delete-outline")));
    });
    return element("section", {}, actions,
      cards.length ? element("div", { class: "controller-grid" }, cards) : element("p", { class: "hint" }, this.t("noPlcs")));
  }

  confirmRemovePlc(plc) {
    if (this.busy) return;
    const status = element("p", { class: "message", role: "status" });
    const cancel = button(this.t("cancel"), () => this.dialog.close(), { autofocus: true });
    const confirm = button(this.t("removePlc"), async () => {
      if (this.busy) return;
      this.busy = true;
      confirm.disabled = cancel.disabled = true;
      this.tell(status, this.t("removingPlc"));
      try {
        const { require_restart: restart, backup_updated: backupUpdated } = await this.call("remove_plc", { entry_id: plc.id });
        this.catalogs.delete(plc.id);
        this.plcs = this.plcs.filter(({ id }) => id !== plc.id);
        const selected = this.entryId === plc.id ? this.plcs[0]?.id || "" : this.entryId;
        const url = new URL(window.location.href);
        if (url.searchParams.get("config_entry") === plc.id) {
          if (selected) url.searchParams.set("config_entry", selected);
          else url.searchParams.delete("config_entry");
          window.history.replaceState(window.history.state, "", url);
        }
        this.busy = false;
        await this.selectPlc(selected);
        const message = this.t(restart ? "plcRemovedRestart" : "plcRemoved");
        const backupNote = backupUpdated === false ? " " + this.t("plcRemovalBackupFailed") : "";
        this.tell(this.status, message + backupNote, Boolean(restart || backupNote));
      } catch (error) {
        this.tell(status, error.message || this.t("failed"), true);
      } finally {
        this.busy = false;
        confirm.disabled = cancel.disabled = false;
      }
    }, { class: "primary danger" });
    this.showDialog(this.t("removePlc"), element("div", {},
      element("strong", {}, plc.name + " · " + plc.ams_net_id),
      element("p", { class: "hint" }, this.t("removePlcHelp")),
      status, element("div", { class: "form-actions" }, cancel, confirm)));
  }

  routeFields(inputs) {
    return [
      element("label", { class: "check-field" }, inputs.enable_route_config, this.t("enableRoute")),
      field(this.t("routeUsername"), inputs.route_username),
      field(this.t("routePassword"), inputs.route_password),
      field(this.t("routeName"), inputs.route_name),
      field(this.t("routeHost"), inputs.route_host),
    ];
  }

  showFormErrors(inputs, status, errors) {
    const invalid = Object.entries(errors || {});
    if (!invalid.length) return false;
    for (const [key] of invalid) inputs[key]?.setAttribute("aria-invalid", "true");
    inputs[invalid[0][0]]?.focus();
    this.tell(status, invalid.map(([, message]) => this.t(message)).join(" "), true);
    return true;
  }

  openAddPlc() {
    if (this.addingPlc) return;
    const status = element("p", { class: "message", role: "status" });
    const inputs = {
      plc_name: text("", () => {}, { required: true }),
      ams_net_id: text("", () => {}, { required: true, placeholder: "192.168.1.100.1.1", autocapitalize: "none", spellcheck: "false" }),
      ip_address: text("", () => {}, { required: true, placeholder: "192.168.1.100", autocapitalize: "none", spellcheck: "false" }),
      ip_port: element("input", { type: "number", min: 1, max: 65535, value: 851 }),
      ...routeInputs(),
    };
    const submit = element("button", { type: "submit", class: "primary" }, this.t("addPlc"));
    const form = element("form", { onsubmit: async (event) => {
      event.preventDefault();
      if (this.addingPlc) return;
      this.addingPlc = true;
      submit.disabled = true;
      this.tell(status, this.t("testingConnection"));
      for (const input of Object.values(inputs)) input.removeAttribute("aria-invalid");
      try {
        const plc = formValues(inputs);
        plc.plc_name = plc.plc_name.trim();
        plc.ams_net_id = plc.ams_net_id.trim();
        plc.ip_address = plc.ip_address.trim();
        if (!plc.ip_port) delete plc.ip_port;
        const missing = Object.fromEntries(
          ["plc_name", "ams_net_id", "ip_address"].filter((key) => !plc[key]).map((key) => [key, "requiredConnectionField"]),
        );
        if (this.showFormErrors(inputs, status, missing)) return;
        const result = await this.call("add_plc", { plc });
        if (this.showFormErrors(inputs, status, result.errors)) return;
        inputs.route_password.value = "";
        if (form.isConnected && this.dialog.open) this.dialog.close();
        await this.loadPlcs({ requestedEntry: result.entry_id });
        this.tell(this.status, this.t("plcAdded"));
      } catch (error) {
        this.tell(status, error.message || this.t("failed"), true);
      } finally {
        this.addingPlc = false;
        submit.disabled = false;
      }
    } },
    element("p", { class: "hint" }, this.t("newPlcHelp")),
    field(this.t("plcName"), inputs.plc_name),
    field(this.t("ams"), inputs.ams_net_id),
    field(this.t("ip"), inputs.ip_address),
    field(this.t("port"), inputs.ip_port),
    this.routeFields(inputs),
    status,
    element("div", { class: "form-actions" }, button(this.t("cancel"), () => this.dialog.close()), submit));
    this.showDialog(this.t("addPlc"), form);
    this.dialog.addEventListener("close", () => { inputs.route_password.value = ""; }, { once: true });
    inputs.plc_name.focus();
  }

  async openRouteSettings(plc) {
    const status = element("p", { class: "message", role: "status" }, this.t("loading"));
    const body = element("div", {}, element("p", { class: "hint" }, plc.name), status);
    this.showDialog(this.t("routeSettings"), body);
    try {
      const route = await this.call("route_settings", { entry_id: plc.id });
      if (!body.isConnected || !this.dialog.open) return;
      this.tell(status);
      const inputs = {
        ...routeInputs(route),
        clear_route_password: element("input", { type: "checkbox" }),
      };
      const submit = element("button", { type: "submit", class: "primary" }, this.t("save"));
      body.append(element("form", { onsubmit: async (event) => {
        event.preventDefault();
        submit.disabled = true;
        this.tell(status, this.t("saving"));
        for (const input of Object.values(inputs)) input.removeAttribute("aria-invalid");
        try {
          const settings = formValues(inputs);
          const { errors } = await this.call("save_route_settings", { entry_id: plc.id, ...settings });
          if (!body.isConnected || !this.dialog.open) return;
          if (this.showFormErrors(inputs, status, errors)) return;
          inputs.route_password.value = "";
          this.dialog.close();
          this.catalogs.delete(plc.id);
          await this.loadPlcs();
          this.tell(this.status, this.t("routeSaved"));
        } catch (error) {
          this.tell(status, error.message || this.t("failed"), true);
        } finally {
          submit.disabled = false;
        }
      } },
      this.routeFields(inputs),
      element("p", { class: "hint" }, this.t("keepRoutePassword")),
      element("label", { class: "check-field" }, inputs.clear_route_password, this.t("clearRoutePassword")),
      status,
      element("div", { class: "form-actions" }, button(this.t("cancel"), () => this.dialog.close()), submit)));
    } catch (error) {
      this.tell(status, error.message || this.t("failed"), true);
    }
  }

  connectionStatus(plc) {
    return element("span", { class: "status", "data-connected": String(plc.online) },
      this.t(plc.online ? "connected" : plc.loaded ? "unavailable" : "notLoaded"));
  }

  async requestSymbols({ refresh = false } = {}) {
    const id = this.entryId;
    if (!refresh && this.catalogs.has(id)) return this.catalogs.get(id);
    if (this.catalogRequests.has(id)) return this.catalogRequests.get(id);
    const request = this.call("symbols", { entry_id: id, refresh }).then((catalog) => {
      this.catalogs.set(id, catalog);
      if (id === this.entryId) this.renderSummary();
      return catalog;
    }).finally(() => this.catalogRequests.delete(id));
    this.catalogRequests.set(id, request);
    return request;
  }

  symbolBrowser() {
    if (!this.searchTree) {
      this.searchTree = new SymbolTree({
        t: this.t, values: this.values, showValues: true,
        onPick: (node) => this.preview([node.path]),
        onUse: (node) => {
          this.go("entities");
          if (node.symbol?.supported_type === "BOOL") {
            this.openEditor("light", { on_off: { name: node.path, type: "BOOL" } });
          } else {
            this.openEditor("light", {}, node.path);
          }
        },
      });
    }
    const tree = this.searchTree;
    this.symbolStatus = element("p", { class: "message", role: "status" });
    const status = this.symbolStatus;
    const preview = button(this.t("readValues"), () => this.preview(tree.visibleScalars), {}, "eye-outline");
    const refresh = button(this.t("refresh"), () => refreshSymbols(true), {}, "refresh");
    const refreshSymbols = async (force = false) => {
      refresh.disabled = true;
      preview.disabled = true;
      this.tell(status, this.t("loading"));
      try {
        const catalog = await this.requestSymbols({ refresh: force });
        if (this.searchTree !== tree) return;
        this.values.clear();
        tree.setCatalog(catalog.symbols);
        this.tell(status, !catalog.symbols.length ? this.t("empty") : catalog.limited ? this.t("limited") : "");
      } catch (error) {
        if (this.searchTree === tree) this.tell(status, error.message || this.t("failed"), true);
      } finally {
        refresh.disabled = false;
        preview.disabled = false;
      }
    };
    void refreshSymbols();
    return element("section", { class: "card browser" },
      element("div", { class: "card-heading" }, element("h2", {}, this.t("symbols")), refresh),
      status, tree.body, element("div", { class: "form-actions" }, preview));
  }

  async preview(names) {
    const id = this.entryId;
    const revision = this.revision;
    if (!names.length) return;
    try {
      const visible = names.slice(0, 12);
      const values = await this.call("preview", { entry_id: id, names: visible });
      if (revision !== this.revision) return;
      for (const name of visible) this.values.set(name, values[name] ?? null);
      this.searchTree?.render();
    } catch (error) {
      if (revision === this.revision && this.symbolStatus) this.tell(this.symbolStatus, error.message || this.t("failed"), true);
    }
  }

  showDialog(title, body) {
    if (this.dialog.open) this.dialog.close();
    this.dialog.replaceChildren(
      element("div", { class: "card-heading" }, element("h2", { id: "manager-dialog-title" }, title),
        button(this.t("close"), () => this.dialog.close(), { class: "small" }, "close")), body);
    this.dialog.showModal();
  }

  pickSymbol({ input, accepts, scope = "", relative = false, choosePath = false, onPick }) {
    const status = element("p", { class: "message", role: "status" });
    const tree = new SymbolTree({
      t: this.t, choosePath,
      accepts: (symbol) => accepts(symbol) && (!scope || symbol.name.startsWith(scope + ".") || symbol.name.startsWith(scope + "[")),
      onPick: (node) => {
        if (input) {
          input.value = relative
            ? scope ? node.path.slice(scope.length).replace(/^\./, "") : node.label
            : node.path;
          input.dispatchEvent(new Event("input", { bubbles: true }));
        }
        this.dialog.close();
        onPick?.(node);
      },
    });
    const body = element("div", {},
      element("p", { class: "hint" }, this.plcs.find(({ id }) => id === this.entryId)?.name || ""),
      !choosePath ? element("p", { class: "hint" }, this.t("pickerHelp")) : null,
      status, tree.body);
    this.showDialog(this.t(choosePath ? "chooseStructure" : "selectSymbol"), body);
    tree.search.focus();
    this.tell(status, this.t("loading"));
    this.requestSymbols().then((catalog) => {
      tree.setCatalog(catalog.symbols);
      this.tell(status, !catalog.symbols.length ? this.t("empty") : catalog.limited ? this.t("limited") : "");
    }).catch((error) => this.tell(status, error.message || this.t("failed"), true));
  }

  renderEntities(toolbar) {
    const search = text(this.entityQuery, (value) => {
      this.entityQuery = value;
      this.page = 0;
      this.updateEntityTable();
    }, { type: "search", placeholder: this.t("entitySearch"), "aria-label": this.t("entitySearch") });
    toolbar.append(field(this.t("findEntities"), search));
    this.deleteSelected = button(this.t("deleteSelected"), () => this.confirmRemove([...this.selected.values()]), { disabled: true }, "delete-outline");
    const actions = element("div", { class: "actions" },
      button(this.t("addEntity"), () => this.chooseEntityType(), { class: "primary" }, "plus"),
      button(this.t("batchRooms"), () => this.openEditor("batch", {}, "", true), {}, "home-thermometer-outline"),
      button(this.t("batch"), () => this.openEditor("batch"), {}, "layers-outline"),
      button(this.t("import"), () => this.openYaml("import"), {}, "upload"),
      this.deleteSelected);
    this.entityTable = element("div", {});
    this.updateEntityTable();
    return element("section", {}, actions, this.entityTable);
  }

  updateEntityTable() {
    this.availability = [];
    const query = this.entityQuery.trim().toLocaleLowerCase();
    const filtered = this.configuration.entities.filter((row) =>
      [row.name, row.path, ...(row.entity_ids || [])].some((value) => value.toLocaleLowerCase().includes(query)));
    this.page = Math.min(this.page, Math.max(0, Math.ceil(filtered.length / ENTITY_PAGE_SIZE) - 1));
    const offset = this.page * ENTITY_PAGE_SIZE;
    const visible = filtered.slice(offset, offset + ENTITY_PAGE_SIZE);
    const keys = visible.map((row) => [JSON.stringify([row.kind, row.id]), row]);
    const toggleAll = element("input", { type: "checkbox", "aria-label": this.t("selectPage"), onchange: () => {
      for (const [key, row] of keys) {
        if (toggleAll.checked && this.selected.size < MAX_BATCH) this.selected.set(key, row);
        else if (!toggleAll.checked) this.selected.delete(key);
      }
      this.updateEntityTable();
    } });
    toggleAll.checked = keys.length > 0 && keys.every(([key]) => this.selected.has(key));
    toggleAll.indeterminate = !toggleAll.checked && keys.some(([key]) => this.selected.has(key));
    const columns = [toggleAll, this.t("entityName"), this.t("type"), this.t("plcIndex"), "ADS", this.t("actions")];
    const rows = keys.map(([key, row]) => this.entityRow(row, key));
    const table = element("table", { class: "inventory" },
      element("thead", {}, element("tr", {}, columns.map((col) => element("th", { scope: "col" }, col)))),
      element("tbody", {}, rows));
    this.entityTable.replaceChildren(
      rows.length ? element("div", { class: "table-wrap" }, table) : element("p", { class: "hint" }, this.t(query ? "noMatches" : "noEntities")),
      visible.length ? element("div", { class: "pagination" },
        element("span", {}, String(offset + 1) + "–" + (offset + visible.length) + " / " + filtered.length),
        button(this.t("previous"), () => { this.page -= 1; this.updateEntityTable(); }, { disabled: this.page === 0 }, "chevron-left"),
        button(this.t("next"), () => { this.page += 1; this.updateEntityTable(); }, { disabled: offset + visible.length >= filtered.length }, "chevron-right")) : null);
    this.deleteSelected.disabled = !this.selected.size || this.busy;
    this.updateAvailability();
  }

  entityRow(row, key) {
    const check = element("input", { type: "checkbox", "aria-label": this.t("select") + " " + row.name, onchange: () => {
      if (check.checked && this.selected.size < MAX_BATCH) this.selected.set(key, row);
      else this.selected.delete(key);
      this.updateEntityTable();
    } });
    check.checked = this.selected.has(key);
    check.disabled = !check.checked && this.selected.size >= MAX_BATCH;
    const status = element("span", { class: "status" });
    this.availability.push([status, row]);
    const platforms = [...new Set(row.platforms)].map((type) => {
      const count = row.platforms.filter((platform) => platform === type).length;
      return this.t(type) + (count > 1 ? " × " + count : "");
    }).join(" · ") || "—";
    const index = [...row.path.matchAll(/\[(-?\d+(?:\s*,\s*-?\d+)*)\]/g)].at(-1)?.[1] || "—";
    return element("tr", {},
      element("td", {}, check),
      element("td", {}, element("strong", {}, row.name), element("small", { class: "path" }, row.path)),
      element("td", {}, platforms), element("td", {}, index), element("td", {}, status),
      element("td", {}, element("div", { class: "row-actions" },
        button(this.t("edit"), () => this.openEditor(row.kind, row.kind !== "variable"
          ? this.configuration[row.kind === "climate" ? "climates" : "lights"].find(({ id }) => id === row.id)
          : this.configuration.variables.find(({ name }) => name === row.id)), { class: "small" }),
        button(this.t("delete"), () => this.confirmRemove([row]), { class: "small danger" }))));
  }

  updateAvailability() {
    for (const [node, row] of this.availability || []) {
      const available = this._hass.states ? row.entity_ids.some((id) => {
        const state = this._hass.states[id]?.state;
        return state && state !== "unavailable" && state !== "unknown";
      }) : row.available;
      node.dataset.connected = String(available);
      node.textContent = row.entity_ids.length ? this.t(available ? "connected" : "unavailable") : "—";
    }
  }

  watchRegistry() {
    if (this.registrySubscription || !this._hass.connection?.subscribeEvents) return;
    this.registrySubscription = this._hass.connection.subscribeEvents(() => {
      clearTimeout(this.registryRefresh);
      this.registryRefresh = setTimeout(() => this.refreshRegistryRows(), 200);
    }, "entity_registry_updated");
    this.registrySubscription.catch(() => { this.registrySubscription = null; });
  }

  async refreshRegistryRows() {
    if (!this.isConnected || !this.configuration || this.tab !== "entities" || this.editor || this.busy) return;
    const revision = this.revision;
    try {
      const current = await this.call("configuration", { entry_id: this.entryId });
      if (revision !== this.revision || this.tab !== "entities" || this.editor || this.busy) return;
      this.configuration = current;
      this.updateEntityTable();
    } catch (error) {
      if (revision === this.revision) this.tell(this.status, error.message || this.t("failed"), true);
    }
  }

  renderTemplates() {
    const rows = [];
    for (const climate of [false, true]) {
      const templates = climate ? this.configuration.climate_templates || [] : this.configuration.templates;
      for (const template of templates) {
        const paths = Object.values(template.mapping).flat().map((point) => point.name).filter(Boolean);
        rows.push(element("li", {},
          element("div", {}, element("strong", {}, template.name),
            element("small", { class: "path" }, [this.t(climate ? "climate" : "light"), ...paths].join(" · "))),
          button(this.t("edit"), () => this.openEditor("template", template, "", climate), { class: "small" }),
          button(this.t("delete"), () => this.confirmRemove([{
            kind: climate ? "climate_template" : "template", id: template.name, name: template.name,
          }]), { class: "small danger" })));
      }
    }
    return element("section", {},
      element("div", { class: "actions" },
        button(this.t("newTemplate"), () => this.openEditor("template"), { class: "primary" }, "plus"),
        button(this.t("roomTemplate"), () => this.openEditor("template", {}, "", true), {}, "plus")),
      rows.length ? element("ul", { class: "template-list" }, rows) : element("p", { class: "hint" }, this.t("noTemplates")));
  }

  chooseEntityType() {
    this.showDialog(this.t("addEntity"), element("div", { class: "actions" },
      button(this.t("light"), () => { this.dialog.close(); this.openEditor("light"); }, { class: "primary" }, "lightbulb-outline"),
      button(this.t("climate"), () => { this.dialog.close(); this.openEditor("climate"); }, {}, "home-thermometer-outline"),
      button(this.t("variable"), () => { this.dialog.close(); this.openEditor("variable"); }, {}, "variable")));
  }

  openEditor(mode, profile = {}, base = "", climate = mode === "climate") {
    this.editor = { ...makeEditor(mode, profile), base, climate };
    if (mode === "climate") this.editor.mapping = roomMapping(profile);
    if (mode === "template") {
      this.editor.original = profile.name;
      this.editor.mapping = structuredClone(profile.mapping || {});
    }
    if (mode === "variable") {
      this.editor.original = profile.name;
      const { name = "", type = "BOOL", friendly_name, unit, device_class, writable, async_read } = profile;
      this.editor.variable = { name, type, friendly_name, unit: unit ?? "", device_class, writable, async_read };
    }
    this.tell(this.status);
    this.render();
  }

  renderEditor() {
    const mode = this.editor.mode;
    const title = this.editor.climate ? { climate: "climate", template: "roomTemplate", batch: "batchRooms" }[mode] : { light: "light", variable: "variable", template: "template", batch: "batch" }[mode];
    const form = element("form", { onsubmit: (event) => { event.preventDefault(); this.save(); } });
    if (mode === "light" || mode === "climate") this.renderProfile(form);
    if (mode === "variable") this.renderVariable(form);
    if (mode === "template") this.renderTemplate(form);
    if (mode === "batch") this.renderBatch(form);
    form.append(element("div", { class: "form-actions" },
      button(this.t("cancel"), () => { this.editor = null; this.render(); }, { disabled: this.busy }),
      element("button", { type: "submit", class: "primary", disabled: this.busy || (mode === "batch" && !this.editor.items.length) },
        this.t(mode === "batch" ? (this.editor.climate ? "createRooms" : "createLights") : "save"))));
    return element("section", { class: "card editor" }, element("h2", {}, this.t(title)), form);
  }

  get currentTemplates() {
    return this.editor.climate ? this.configuration.climate_templates || [] : this.configuration.templates;
  }

  templateSelect(value, onChange) {
    return field(this.t("template"), select(value, [
      ["", this.t("selectTemplate")], ...this.currentTemplates.map(({ name }) => [name, name]),
    ], onChange, this.t("template")));
  }

  template(name) {
    return this.currentTemplates.find((item) => item.name === name);
  }

  withPicker(label, input, options, enabled = true) {
    return element("div", { class: "input-picker" }, field(label, input),
      enabled ? button(this.t("browse"), () => this.pickSymbol({
        input, ...options, scope: options.scope?.(),
      }), { class: "small", "aria-label": this.t("browse") + " " + label }, "file-search-outline") : null);
  }

  structureField(label, onChange) {
    return this.withPicker(label, text(this.editor.base, onChange, { placeholder: this.editor.climate ? "GVL_HA.Rooms[1]" : "GVL_HA.Lights[1]" }),
      { choosePath: true, onPick: () => this.render() });
  }

  renderProfile(form) {
    const editor = this.editor;
    form.append(field(this.t(editor.climate ? "roomName" : "lightName"), text(editor.name, (name) => { editor.name = name; }, { required: true })));
    if (this.currentTemplates.length) {
      const fill = button(this.t("fill"), () => {
        const template = this.template(editor.template);
        if (!template || !editor.base.trim()) return;
        editor.mapping = resolveMapping(template.mapping, editor.base.trim());
        this.render();
      }, { disabled: !editor.base.trim() || !editor.template });
      form.append(element("div", { class: "template-fill" }, this.templateSelect(editor.template, (name) => {
        editor.template = name;
        fill.disabled = !editor.base.trim() || !name;
      }), this.structureField(this.t("basePath"), (base) => {
        editor.base = base;
        fill.disabled = !base.trim() || !editor.template;
      }), fill));
    }
    form.append(this.mappingFields(editor.mapping));
  }

  renderVariable(form) {
    const { variable, original } = this.editor;
    const deviceClasses = this.panel?.config?.variable_device_classes;
    const metadata = element("div", { class: "two-fields" });
    const updateKind = (changes) => {
      const previousGroup = variableClassGroup(variable);
      Object.assign(variable, changes);
      const group = variableClassGroup(variable);
      if (group === previousGroup) return;
      const classes = deviceClasses?.[group];
      const units = classes && Object.hasOwn(classes, variable.device_class) ? classes[variable.device_class] : null;
      if (deviceClasses && !units) {
        variable.device_class = "";
      }
      if (variable.type === "BOOL") variable.unit = "";
      else variable.unit = units ? unitForClass(units, variable.unit) : variable.unit ?? "";
      this.renderVariableMetadata(metadata, variable, deviceClasses);
    };
    const type = select(variable.type, VARIABLE_TYPES.map((kind) => [kind, kind]),
      (kind) => updateKind({ type: kind }), this.t("type"));
    const symbol = text(variable.name, (name) => { variable.name = name; }, { required: true, readonly: Boolean(original) });
    const writable = element("input", { type: "checkbox", onchange: (event) => updateKind({ writable: event.target.checked }) });
    const asyncRead = element("input", { type: "checkbox", onchange: (event) => { variable.async_read = event.target.checked; } });
    writable.checked = Boolean(variable.writable);
    asyncRead.checked = Boolean(variable.async_read);
    form.append(this.withPicker(this.t("path"), symbol, {
      accepts: (item) => VARIABLE_TYPES.includes(item.supported_type),
      onPick: ({ symbol }) => { updateKind({ type: symbol.supported_type }); type.value = variable.type; },
    }, !original),
    field(this.t("type"), type),
    field(this.t("entityName"), text(variable.friendly_name, (name) => { variable.friendly_name = name; })),
    metadata,
    element("label", { class: "check-field" }, writable, this.t("writable")),
    element("label", { class: "check-field" }, asyncRead, this.t("asyncRead")));
    this.renderVariableMetadata(metadata, variable, deviceClasses);
    if (!deviceClasses) form.append(element("p", { class: "message", "data-error": "true" },
      this.t("deviceClassesUnavailable")));
  }

  renderVariableMetadata(fields, variable, deviceClasses) {
    const group = variableClassGroup(variable);
    const classes = deviceClasses?.[group] ?? {};
    const classLabel = this.t("deviceClass");
    const unitLabel = this.t("unit");
    const updateUnit = (unit) => { variable.unit = unit; };
    const platform = group === "time" ? "sensor" : group;
    const choices = Object.keys(classes).map((id) => [
      id,
      this._hass.localize?.(`component.${platform}.entity_component.${id}.name`) || id.replaceAll("_", " "),
    ]).sort((a, b) => a[1].localeCompare(b[1], this.language));
    choices.unshift(["", this.t("noDeviceClass")]);
    if (variable.device_class && !Object.hasOwn(classes, variable.device_class)) {
      choices.push([variable.device_class, variable.device_class]);
    }

    const unitField = element("div", {});
    const showUnits = () => {
      const units = Object.hasOwn(classes, variable.device_class) ? classes[variable.device_class] : null;
      let input;
      if (units) {
        const options = units.map((unit) => [unit, unit || this.t("noUnit")]);
        const missing = variable.unit === undefined;
        const currentUnit = variable.unit ?? "";
        if (!units.includes(currentUnit)) {
          options.unshift([currentUnit, currentUnit || this.t(missing ? "chooseUnit" : "noUnit")]);
        }
        input = select(currentUnit, options, updateUnit, unitLabel);
        input.required = missing;
        input.disabled = options.length === 1 && currentUnit === "";
      } else if (variable.type !== "BOOL" || variable.unit) {
        input = text(variable.unit, updateUnit);
      }
      unitField.replaceChildren(input ? field(unitLabel, input) : null);
      unitField.hidden = !input;
    };
    const deviceClass = select(variable.device_class ?? "", choices, (value) => {
      variable.device_class = value;
      variable.unit = Object.hasOwn(classes, value) ? unitForClass(classes[value], variable.unit) : variable.unit ?? "";
      showUnits();
    }, classLabel);
    deviceClass.disabled = !deviceClasses;
    fields.replaceChildren(field(classLabel, deviceClass), unitField);
    showUnits();
  }

  renderTemplate(form) {
    const editor = this.editor;
    const fields = this.mappingFields(editor.mapping, { relative: true });
    if (editor.climate) {
      form.append(field(this.t("templateName"), text(editor.name, (name) => { editor.name = name; }, { required: true })),
        this.structureField(this.t("samplePath"), (base) => { editor.base = base; }),
        element("p", { class: "hint" }, this.t("relativeHelp")), fields);
      return;
    }
    const hasMapping = () => {
      const { entities, on_off, brightness, color_temp } = editor.mapping;
      return Boolean(entities.length || on_off.name || on_off.feedback.name ||
        brightness || color_temp || RGB.some((role) => editor.mapping[role]));
    };
    const example = button(this.t("example"), () => {
      if (hasMapping()) return;
      editor.mapping = structuredClone(EXAMPLE_MAPPING);
      this.render();
    }, { disabled: hasMapping() });
    const updateExample = () => { example.disabled = hasMapping(); };
    fields.addEventListener("input", updateExample);
    fields.addEventListener("change", updateExample);
    form.append(field(this.t("templateName"), text(editor.name, (name) => { editor.name = name; }, { required: true })),
      this.structureField(this.t("samplePath"), (base) => { editor.base = base; }),
      element("p", { class: "hint" }, this.t("relativeHelp")), example, fields);
  }

  addBatchPath(path) {
    const editor = this.editor;
    if (!path || editor.items.some((item) => item.path === path)) return;
    if (editor.items.length >= MAX_BATCH) {
      this.tell(this.status, this.t("batchLimit"), true);
      return;
    }
    const suffix = path.match(/\[([^\]]+)\]$/)?.[1] || path.split(".").at(-1);
    editor.items.push({ path, name: this.t(editor.climate ? "room" : "light") + " " + suffix });
  }

  renderBatch(form) {
    const editor = this.editor;
    const template = this.template(editor.template);
    form.append(this.templateSelect(editor.template, (name) => { editor.template = name; this.render(); }),
      element("p", { class: "hint" }, this.t("batchHelp")));
    const path = text(editor.base, (value) => { editor.base = value; }, { placeholder: this.editor.climate ? "GVL_HA.Rooms[1]" : "GVL_HA.Lights[1]", "aria-label": this.t("basePath") });
    form.append(element("div", { class: "inline" }, path,
      button(this.t("browse"), () => this.pickSymbol({
        choosePath: true,
        onPick: (node) => {
          const elements = [...node.children.values()].filter((child) =>
            child.label.startsWith("[") && (child.children.size || !child.symbol?.supported_type));
          for (const item of elements.length ? elements : [node]) this.addBatchPath(item.path);
          this.render();
        },
      }), {}, "file-search-outline"),
      button(this.t("add"), () => {
        this.addBatchPath(path.value.trim());
        editor.base = "";
        this.render();
      })));
    for (const item of editor.items) {
      const row = element("div", { class: "batch-row" }, element("strong", {}, item.path),
        button(this.t("remove"), () => {
          editor.items = editor.items.filter((draft) => draft !== item);
          this.render();
        }, { class: "small" }, "close"),
        field(this.t(editor.climate ? "roomName" : "lightName"), text(item.name, (name) => { item.name = name; }, { required: true })));
      if (item.override) {
        row.append(this.mappingFields(item.override), button(this.t("resetMapping"), () => {
          delete item.override;
          this.render();
        }));
      } else if (template) {
        row.append(button(this.t("override"), () => {
          item.override = resolveMapping(template.mapping, item.path);
          this.render();
        }));
      }
      form.append(row);
    }
  }

  mappingFields(mapping, { relative = false } = {}) {
    if (this.editor.climate) return roomFields(this, mapping, relative);
    const group = element("fieldset", {}, element("legend", {}, this.t("mapping")));
    mapping.on_off ||= {};
    group.append(this.lightPoint("on_off", mapping.on_off, relative));
    const controls = element("div", { class: "actions light-options" });
    group.append(controls);
    for (const [label, roles] of [["brightness", ["brightness"]], ["color_temp", ["color_temp"]], ["rgb", RGB]]) {
      const section = element("div", {});
      const points = roles.map((role) => mapping[role] || {});
      const toggle = element("input", { type: "checkbox" });
      toggle.checked = roles.some((role) => Boolean(mapping[role]));
      const update = () => {
        section.replaceChildren();
        for (const [i, role] of roles.entries()) {
          if (toggle.checked) {
            mapping[role] = points[i];
            section.append(this.lightPoint(role, points[i], relative));
          } else delete mapping[role];
        }
      };
      toggle.addEventListener("change", update);
      controls.append(element("label", { class: "check-field" }, toggle, this.t(label)));
      group.append(section);
      update();
    }
    group.append(this.extraEntities(mapping, relative));
    return group;
  }

  lightPoint(role, point, relative) {
    const feedback = point.feedback ||= {};
    const kinds = role === "on_off" ? ["BOOL"] : NUMERIC_TYPES;
    point.type ||= role === "on_off" ? "BOOL" : RGB.includes(role) ? "BYTE" : "INT";
    feedback.type ||= point.type;
    const section = element("div", { class: "mapping-role" }, element("h3", {}, this.t(role)),
      this.signalField(point, "command", kinds, relative),
      this.signalField(feedback, "feedback", kinds, relative));
    if (RANGES[role]) {
      for (const [index, bound] of ["min", "max"].entries()) {
        const input = element("input", { type: "number", step: "any", oninput: (event) => { point[bound] = event.target.value; } });
        input.value = point[bound] ?? RANGES[role][index];
        section.append(field(this.t(bound), input));
      }
    }
    return section;
  }

  knownSymbol(name, base = "") {
    const catalog = this.catalogs.get(this.entryId);
    if (!catalog || !name?.trim()) return undefined;
    catalog.byName ??= new Map(catalog.symbols.map((symbol) => [symbol.name.toLowerCase(), symbol]));
    const path = base ? fullPath(base, name.trim()) : name.trim();
    return catalog.byName.get(path.toLowerCase());
  }

  validateSignalType(signal, base = "") {
    const symbol = this.knownSymbol(signal.name, base);
    if (symbol && symbol.supported_type !== signal.type) {
      const actual = symbol.supported_type || symbol.type;
      throw new Error(`${symbol.name} (${actual}) ${this.t("incompatibleType")} ${signal.type}.`);
    }
  }

  validateMappingTypes(mapping, base = "") {
    for (const role of ROLES) {
      const point = mapping[role];
      if (!point) continue;
      this.validateSignalType(point, base);
      if (point.feedback) this.validateSignalType(point.feedback, base);
    }
    for (const entity of mapping.entities || []) this.validateSignalType(entity, base);
  }

  signalField(signal, key, kinds, relative) {
    const type = select(signal.type, kinds.map((kind) => [kind, kind]),
      (kind) => { signal.type = kind; }, this.t(key) + " " + this.t("type"));
    const accepts = (symbol) => kinds.includes(symbol?.supported_type);
    const setType = (symbol) => { signal.type = symbol.supported_type; type.value = signal.type; };
    const input = text(signal.name, (name) => {
      signal.name = name;
      const symbol = this.knownSymbol(name, relative ? this.editor.base.trim() : "");
      if (accepts(symbol)) setType(symbol);
    }, { required: key !== "feedback", placeholder: this.t(key === "feedback" ? "sameAsCommand" : "path") });
    const picker = this.withPicker(this.t(key), input, {
      relative, scope: () => relative ? this.editor.base.trim() : "", accepts,
      onPick: ({ symbol }) => setType(symbol),
    });
    return element("div", { class: "signal" }, picker, field(this.t("type"), type));
  }

  extraEntities(mapping, relative) {
    const entities = mapping.entities ||= [];
    const list = element("div", {});
    const renderRow = (item) => {
      const sensor = item.kind === "sensor";
      const name = text(item.friendly_name, (value) => { item.friendly_name = value; }, { required: true });
      const row = element("div", { class: "light-extra" },
        element("div", { class: "card-heading" }, element("h3", {}, this.t(item.kind)),
          button(this.t("remove"), () => {
            entities.splice(entities.indexOf(item), 1);
            row.remove();
            list.dispatchEvent(new Event("change", { bubbles: true }));
          }, { class: "small" }, "close")),
        field(this.t("entityName"), name),
        this.signalField(item, "path", sensor ? NUMERIC_TYPES : ["BOOL"], relative));
      if (sensor) {
        const asyncRead = element("input", { type: "checkbox", onchange: () => { item.async_read = asyncRead.checked; } });
        asyncRead.checked = Boolean(item.async_read);
        row.append(field(this.t("unit"), text(item.unit, (value) => { item.unit = value; }, { placeholder: this.t("unitHint") })),
          field(this.t("statistics"), select(item.state_class || "", [["", this.t("noStatistics")],
            ["total", this.t("total")], ["total_increasing", this.t("resettable")]],
          (value) => { if (value) item.state_class = value; else delete item.state_class; }, this.t("statistics"))),
          element("label", { class: "check-field" }, asyncRead, this.t("asyncRead")));
      } else {
        row.append(element("p", { class: "hint" }, this.t("buttonHelp")));
      }
      list.append(row);
      return name;
    };
    const add = (kind) => {
      const item = { kind, type: kind === "sensor" ? "DINT" : "BOOL" };
      entities.push(item);
      renderRow(item).focus();
      list.dispatchEvent(new Event("change", { bubbles: true }));
    };
    entities.forEach(renderRow);
    return element("section", { class: "light-extras" }, element("h3", {}, this.t("extras")), list,
      element("div", { class: "actions" },
        button(this.t("addSensor"), () => add("sensor"), {}, "plus"),
        button(this.t("addButton"), () => add("button"), {}, "plus")));
  }

  cleanMapping(mapping, override = false) {
    if (this.editor.climate) return cleanRoom(this, mapping, this.editor.mode === "template" ? this.editor.base.trim() : "", override);
    const result = {};
    for (const role of ROLES) {
      const point = mapping[role];
      const name = point?.name?.trim();
      const feedback = point?.feedback?.name?.trim();
      if (!name) {
        if (feedback || role === "on_off") throw new Error(this.t("missingCommand") + " " + this.t(role));
        if (override) result[role] = null;
        continue;
      }
      const type = point.type || (role === "on_off" ? "BOOL" : "INT");
      result[role] = { name, type };
      if (feedback) result[role].feedback = { name: feedback, type: point.feedback.type || type };
      if (RANGES[role]) {
        const [low, high] = RANGES[role];
        result[role].min = point.min === "" ? low : point.min ?? low;
        result[role].max = point.max === "" ? high : point.max ?? high;
      }
    }
    if (mapping.entities?.length) result.entities = mapping.entities;
    else if (override) result.entities = null;
    // Templates without a sample path are checked when applied to a structure.
    if (this.editor.mode !== "template") this.validateMappingTypes(result);
    else if (this.editor.base.trim()) this.validateMappingTypes(result, this.editor.base.trim());
    return result;
  }

  async mutate(command, fields) {
    if (this.busy || !this.configuration) return;
    this.busy = true;
    this.tell(this.status, this.t("saving"));
    this.render();
    try {
      this.configuration = await this.call(command, {
        entry_id: this.entryId, revision: this.configuration.revision, ...fields,
      });
      this.editor = null;
      this.selected.clear();
      this.tell(this.status, this.t(command === "remove_items" ? "deleted" : "saved"));
      await this.loadPlcs({ keepEditor: true });
    } catch (error) {
      this.tell(this.status, error.message || this.t("failed"), true);
    } finally {
      this.busy = false;
      this.render();
    }
  }

  save() {
    const editor = this.editor;
    try {
      if (editor.mode === "variable") {
        this.validateSignalType(editor.variable);
        void this.mutate("save_variable", { original_name: editor.original, variable: editor.variable });
      } else if (editor.mode === "template") {
        void this.mutate("save_template", {
          ...(editor.climate ? { profile_type: "climate" } : {}),
          original_name: editor.original, base: editor.base.trim(),
          template: { name: editor.name, mapping: this.cleanMapping(editor.mapping) },
        });
      } else if (editor.mode === "batch") {
        const template = this.template(editor.template);
        if (!template) throw new Error(this.t("selectTemplate"));
        if (editor.climate) {
          const climates = editor.items.map((item) => {
            const room = { name: item.name, base: item.path };
            if (item.override) room.mapping = this.cleanMapping(item.override, true);
            else cleanRoom(this, template.mapping, item.path);
            return room;
          });
          void this.mutate("save_climates", { template: editor.template, climates });
          return;
        }
        const lights = editor.items.map((item) => {
          const light = { name: item.name, base: item.path };
          if (item.override) light.mapping = this.cleanMapping(item.override, true);
          else this.validateMappingTypes(template.mapping, item.path);
          return light;
        });
        void this.mutate("save_lights", { template: editor.template, lights });
      } else if (editor.climate) {
        void this.mutate("save_climates", { climates: [{ name: editor.name, id: editor.id, mapping: this.cleanMapping(editor.mapping) }] });
      } else {
        void this.mutate("save_lights", { lights: [{ name: editor.name, id: editor.id, mapping: this.cleanMapping(editor.mapping) }] });
      }
    } catch (error) {
      this.tell(this.status, error.message || this.t("failed"), true);
    }
  }

  confirmRemove(rows) {
    if (!rows.length || this.busy) return;
    const caption = rows.every(({ kind }) => kind.endsWith("template")) ? "deleteTemplateHelp" : "deleteEntityHelp";
    this.showDialog(this.t("confirmDelete"), element("div", {},
      element("p", { class: "hint" }, this.t(caption)),
      element("ul", { class: "confirm-list" }, rows.map((row) => element("li", {}, row.name))),
      element("div", { class: "form-actions" },
        button(this.t("cancel"), () => this.dialog.close(), { autofocus: true }),
        button(this.t("delete"), () => {
          this.dialog.close();
          void this.mutate("remove_items", { items: rows.map(({ kind, id }) => ({ kind, id })) });
        }, { class: "primary danger" }))));
  }

  openYaml(action) {
    const importing = action === "import";
    const path = text("", () => {}, { placeholder: "/config/ads_multi_settings.yaml" });
    const overwrite = element("input", { type: "checkbox" });
    const status = element("p", { class: "message", role: "status" });
    const submit = element("button", { type: "submit", class: "primary" }, this.t(action));
    const form = element("form", { onsubmit: async (event) => {
      event.preventDefault();
      submit.disabled = true;
      this.tell(status, this.t("loading"));
      try {
        const file = path.value.trim();
        await this._hass.callService("ads_multi", importing ? "import_settings" : "export_settings", {
          ...(importing ? { overwrite_existing: overwrite.checked } : {}),
          ...(file ? { file_path: file } : {}),
        });
        this.dialog.close();
        if (importing) {
          this.catalogs.clear();
          await this.loadPlcs();
        }
        this.tell(this.status, this.t(importing ? "imported" : "exported"));
      } catch (error) {
        this.tell(status, error.message || this.t("failed"), true);
      } finally {
        submit.disabled = false;
      }
    } }, field(this.t("filePath"), path),
    importing ? element("label", { class: "check-field" }, overwrite, this.t("overwrite")) : null,
    status, element("div", { class: "form-actions" }, button(this.t("cancel"), () => this.dialog.close()), submit));
    this.showDialog(this.t(action), form);
  }
}

// The resource directory is shared by this version of the panel and its imports.
const panelDirectory = new URL(import.meta.url).pathname.split("/").at(-2);
const panelElement = panelDirectory.startsWith("ads-multi-symbol-browser-")
  ? panelDirectory : "ads-multi-symbol-browser";
customElements.define(panelElement, AdsMultiManager);

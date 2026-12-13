import { button, element, text } from "./ui.js";

export function homekitView(manager) {
  const { t } = manager;
  const panel = element("section", { class: "card homekit" });
  const status = element("p", { class: "message", role: "status" });
  const body = element("div", {});
  const refresh = button(t("reload"), () => load(), { class: "small" }, "refresh");
  panel.append(element("div", { class: "card-heading" }, element("h2", {}, "HomeKit Bridge"), refresh),
    element("p", { class: "hint" }, t("hkHelp")), status, body);

  const load = async () => {
    refresh.disabled = true;
    manager.tell(status, t("loading"));
    try {
      render(await manager.call("homekit"));
    } catch (error) {
      manager.tell(status, error.message || t("failed"), true);
    } finally {
      refresh.disabled = false;
    }
  };

  function render(data) {
    const { enabled, revision, plcs, error, message } = data;
    const manual = new Set(data.manual);
    const domains = new Set(data.domains);
    const selected = new Set(data.selected);
    const exportIds = new Set();
    const rows = [];
    const toggle = element("input", { type: "checkbox", disabled: Boolean(error) });
    toggle.checked = Boolean(enabled);
    const count = element("strong", { class: "hk-count" });
    const search = text("", filter, { type: "search", placeholder: t("hkSearch"), "aria-label": t("hkSearch") });
    const save = button(t("hkSave"), submit, { class: "primary" }, "content-save-outline");
    const groups = element("div", { class: "controller-grid" });
    const form = element("fieldset", { class: "hk-form" },
      element("div", { class: "hk-controls" },
        element("label", { class: "check-field" }, toggle, t("hkEnable")), count, save),
      element("details", { class: "hk-details", open: Boolean(error) },
        element("summary", {}, t("hkDetails")), element("p", { class: "hint" }, t("hkFiles")),
        element("code", {}, "homekit: !include homekit.yaml")),
      search, groups);
    toggle.addEventListener("change", update);
    for (const plc of plcs) {
      const group = element("article", { class: "card" }, element("h3", {}, plc.name));
      for (const item of plc.entities) {
        const { id, platform, name } = item;
        const included = manual.has(id) || domains.has(platform);
        const selectable = id && !item.disabled && !included;
        const check = element("input", { type: "checkbox" });
        check.checked = included || selected.has(id);
        if (id && !included && (selectable || selected.has(id))) exportIds.add(id);
        if (selectable) {
          check.addEventListener("change", () => {
            if (check.checked) selected.add(id);
            else selected.delete(id);
            update();
          });
        }
        const note = included ? "homekit.yaml" : item.disabled ? t("hkUnavailable")
          : platform === "number" ? t("hkNumber") : platform === "sensor" ? t("hkSupport")
          : platform === "button" ? t("hkButton") : "";
        const row = element("label", { class: "hk-entity" }, check,
          element("span", {}, name, element("small", { class: "path" }, id || t(platform))),
          note ? element("small", { class: "hk-note" }, note) : null);
        group.append(row);
        rows.push({ row, check, selectable, query: [plc.name, name, id].join(" ").toLocaleLowerCase() });
      }
      if (!plc.entities.length) group.append(element("p", { class: "hint" }, t("noEntities")));
      groups.append(group);
    }
    const ids = () => [...exportIds].filter((id) => selected.has(id));
    function update() {
      for (const { check, selectable } of rows) check.disabled = !toggle.checked || !selectable || Boolean(error);
      count.textContent = t("hkCount") + " " + ids().length;
      save.disabled = Boolean(error) || (!toggle.checked && !enabled);
    }
    function filter(value) {
      const query = value.toLocaleLowerCase().trim();
      for (const item of rows) item.row.hidden = !item.query.includes(query);
      for (const group of groups.children) group.hidden = query && !group.querySelector(".hk-entity:not([hidden])");
    }
    async function submit() {
      form.disabled = refresh.disabled = true;
      manager.tell(status, t("saving"));
      try {
        const result = await manager.call("save_homekit", {
          enabled: toggle.checked, revision, selected: ids(),
        });
        render(result);
      } catch (failure) {
        manager.tell(status, t(failure.message || "failed"), true);
      } finally {
        form.disabled = refresh.disabled = false;
      }
    }
    if (!plcs.length) groups.append(element("p", { class: "hint" }, t("noPlcs")));
    body.replaceChildren(form);
    update();
    const notices = [data.reselect && "hkReselect", error || message].filter(Boolean);
    manager.tell(status, notices.map((key) => t(key)).join(" "), notices.some((key) => key !== "saved"));
  }

  void load();
  return panel;
}

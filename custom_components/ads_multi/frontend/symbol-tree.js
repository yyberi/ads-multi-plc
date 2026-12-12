import { button, element, icon, text } from "./ui.js";

const PAGE_SIZE = 120;
const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

function buildTree(symbols) {
  const root = { children: new Map() };
  for (const symbol of symbols) {
    let node = root;
    for (const token of symbol.name.matchAll(/\[[^\]]+\]|[^.[\]]+/g)) {
      const path = symbol.name.slice(0, token.index + token[0].length);
      if (!node.children.has(path)) node.children.set(path, { path, label: token[0], children: new Map() });
      node = node.children.get(path);
    }
    node.symbol = symbol;
  }
  const sort = (node) => {
    node.sorted = [...node.children.values()].sort((a, b) => collator.compare(a.label, b.label));
    node.sorted.forEach(sort);
  };
  sort(root);
  return root;
}

export class SymbolTree {
  constructor({ t, onPick, onUse, accepts = () => true, choosePath = false, values, showValues = false }) {
    Object.assign(this, { t, onPick, onUse, accepts, choosePath, values, showValues });
    this.expanded = new Set();
    this.searchExpansion = new Map();
    this.limit = PAGE_SIZE;
    this.root = buildTree([]);
    this.list = element("div", { class: "tree", "aria-label": t("symbols") });
    this.search = text("", () => {
      this.searchExpansion.clear();
      this.limit = PAGE_SIZE;
      this.render();
    }, { type: "search", placeholder: t("search"), "aria-label": t("search") });
    this.body = element("div", { class: showValues ? "symbol-browser" : "symbol-browser picker-tree" },
      this.search,
      element("div", { class: "tree-heading", "aria-hidden": "true" },
        element("span", {}, t("symbol")), element("span", {}, t("type")),
        showValues ? element("span", {}, t("value")) : null),
      this.list);
    this.visibleScalars = [];
  }

  setCatalog(symbols) {
    this.root = buildTree(symbols);
    this.render();
  }

  isBranch(node) {
    return node.children.size > 0;
  }

  canPick(node) {
    if (this.choosePath) return this.isBranch(node) || Boolean(node.symbol && !node.symbol.supported_type);
    return Boolean(node.symbol?.supported_type && this.accepts(node.symbol));
  }

  render(focusPath) {
    const scroll = this.list.scrollTop;
    const query = this.search.value.trim().toLocaleLowerCase();
    const visible = new Set();
    const matching = new Set();
    const mark = (node) => {
      // Field compatibility controls selection only. Both views search the full tree.
      const own = !query || node.path?.toLocaleLowerCase().includes(query);
      let included = own;
      for (const child of node.sorted) included = mark(child) || included;
      if (own) matching.add(node);
      if (included) visible.add(node);
      return included;
    };
    mark(this.root);
    this.visibleScalars = [];
    let rows = 0;
    let hasMore = false;
    const group = (parent, depth) => {
      const list = element("ul", { class: depth ? "tree-group" : "tree-root" });
      for (const node of parent.sorted) {
        if (!visible.has(node)) continue;
        if (rows >= this.limit) {
          hasMore = true;
          break;
        }
        rows += 1;
        const hasChildren = node.sorted.some((child) => visible.has(child));
        const open = hasChildren && (query ? this.searchExpansion.get(node.path) ?? true : this.expanded.has(node.path));
        if (this.showValues && node.symbol?.supported_type) this.visibleScalars.push(node.path);
        const row = this.row(node, hasChildren, open, query, matching.has(node));
        list.append(element("li", {}, row, open ? group(node, depth + 1) : null));
      }
      return list;
    };
    this.list.replaceChildren(group(this.root, 0));
    if (!rows && (query || this.root.sorted.length)) this.list.append(element("p", { class: "hint" }, this.t("noMatches")));
    if (hasMore) this.list.append(button(this.t("more"), () => { this.limit += PAGE_SIZE; this.render(); }));
    this.list.scrollTop = scroll;
    if (focusPath) {
      [...this.list.querySelectorAll("button.symbol-name")].find((item) => item.title === focusPath)?.focus({ preventScroll: true });
    }
  }

  row(node, hasChildren, open, query, isMatch) {
    const pickable = this.canPick(node) && isMatch;
    const selectNode = () => {
      this.selected = node.path;
      this.onPick(node);
      if (this.showValues) this.render(node.path);
    };
    const toggle = () => {
      if (query) this.searchExpansion.set(node.path, !open);
      else if (open) this.expanded.delete(node.path);
      else this.expanded.add(node.path);
      this.render(node.path);
    };
    const glyphs = [
      icon(hasChildren ? open ? "chevron-down" : "chevron-right" : "circle-small"),
      icon(hasChildren ? open ? "folder-open-outline" : "folder-outline" : "variable"),
    ];
    const typeLabel = element("span", { class: "symbol-type" }, node.symbol?.type || "");
    if (pickable && !hasChildren && !this.showValues && !this.choosePath) {
      return element("button", { type: "button", class: "symbol-row", onclick: selectNode },
        element("span", { class: "symbol-name", title: node.path }, glyphs, node.label),
        typeLabel, element("span", { class: "pick-action" }, this.t("select")));
    }
    const label = element("button", {
      type: "button", class: "symbol-name", title: node.path,
      disabled: !hasChildren && !pickable,
      onclick: hasChildren ? toggle : selectNode,
      "aria-expanded": hasChildren ? String(open) : undefined,
    }, glyphs, node.label);
    const use = this.onUse && (hasChildren || this.canPick(node)) && (hasChildren || this.showValues)
      ? button(this.t("usePath"), () => this.onUse(node), { class: "small" })
      : (hasChildren || this.choosePath) && pickable && !this.showValues
        ? button(this.t(this.choosePath ? "chooseStructure" : "selectSymbol"), selectNode, { class: "small" })
        : null;
    const value = this.values?.get(node.path);
    const preview = this.values?.has(node.path)
      ? value == null ? "—" : typeof value === "boolean" ? String(value).toUpperCase() : String(value)
      : "";
    return element("div", {
      class: "symbol-row", "data-selected": String(this.selected === node.path),
    }, label, typeLabel,
    this.showValues ? element("output", { class: "symbol-value", "data-on": String(value === true) }, preview) : null,
    use);
  }
}

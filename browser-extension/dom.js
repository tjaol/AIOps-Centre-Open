// Page elements, as the panel's scripts make them.

export function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null && c !== false));
  return node;
}

export const button = (label, onclick, className = "") => el("button", { type: "button", textContent: label, onclick, className });

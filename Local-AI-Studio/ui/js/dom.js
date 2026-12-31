export const $ = id => document.getElementById(id);
export const all = (selector, root = document) => [...root.querySelectorAll(selector)];
export function el(tag, content, cls) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (content != null) node.textContent = content;
  return node;
}
export function button(label, fn, cls) {
  const node = el("button", label, cls);
  node.type = "button";
  node.addEventListener("click", fn);
  return node;
}
export const pct = value => Number.isFinite(value) ? Math.round(100 * value) + "%" : "—";
export const human = score => score?.status === "ok" ? score.probs?.human : null;
export const pretty = text => String(text ?? "—").replaceAll("_", " ");
export const lines = text => [...new Set(text.split(/\r?\n/).map(t => t.trim()).filter(Boolean))];
export const uuid = () => crypto.randomUUID();
export function ask(title, note) {
  const dialog = $("confirm");
  if (dialog.open) return Promise.resolve(false);
  $("confirm-title").textContent = title;
  $("confirm-note").textContent = note;
  dialog.setAttribute("aria-labelledby", "confirm-title");
  dialog.returnValue = "";
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), {once:true});
    dialog.showModal();
  });
}
export function navigate(page) {
  document.body.dataset.page = page;
  document.body.classList.remove("focused");
  $("focus").setAttribute("aria-pressed", "false");
  for (const item of all("nav button")) {
    $(item.dataset.page).hidden = item.dataset.page !== page;
    if (item.dataset.page === page) item.setAttribute("aria-current","page");
    else item.removeAttribute("aria-current");
  }
  document.dispatchEvent(new Event("navigate"));
}
export function toast(message, error = false) {
  if (!globalThis.document) return;
  const item = el("div", null, error ? "toast error" : "toast");
  item.append(el("span", message), button("Dismiss", () => item.remove(), "flat"));
  const root = document.querySelector("dialog[open]") ?? $("notices");
  root.append(item);
  if (root === $("notices") && root.children.length > 4) root.firstChild.remove();
  setTimeout(() => item.remove(), error ? 13000 : 5500);
}
export async function copyText(text) {
  if (!text) return toast("Nothing to copy.");
  await navigator.clipboard.writeText(text);
  toast("Copied to clipboard.");
}
export function formatLabel(node, label) {
  for (const child of [...node.childNodes]) if (child.nodeType === 3) child.remove();
  node.append(label);
}

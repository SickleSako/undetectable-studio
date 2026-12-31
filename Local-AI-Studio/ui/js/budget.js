import {el} from "./dom.js";

export function budgetFields(root) {
  const mode = el("select");
  for (const [value,text] of [["flexible","Flexible"],["range","Range"],["exact","Exact"]]) {
    mode.add(new Option(text,value));
  }
  const label = el("label","Word target");
  label.append(mode);
  root.append(label);
  const inputs = {};
  for (const [key,name] of [["min_words","Minimum"],["max_words","Maximum"],["target_words","Exact words"]]) {
    const field = el("label",name), input = el("input");
    input.type = "number";
    input.min = key === "target_words" ? 1 : 0;
    inputs[key] = input;
    field.append(input);
    root.append(field);
  }
  function sync() {
    for (const [key,input] of Object.entries(inputs)) {
      input.parentElement.hidden = input.disabled = mode.value !== (key === "target_words" ? "exact" : "range");
      input.required = key === "target_words" && !input.disabled;
    }
  }
  mode.addEventListener("change",sync);
  sync();
  return {
    set(b) {
      mode.value = b.word_count_mode;
      for (const [k,input] of Object.entries(inputs)) input.value = b[k] ?? "";
      sync();
    },
    get() {
      const b = {word_count_mode:mode.value};
      for (const [k,input] of Object.entries(inputs)) {
        if (input.disabled) continue;
        if (!input.reportValidity()) return null;
        if (input.value !== "") {
          if (!Number.isSafeInteger(input.valueAsNumber)) throw Error("Use whole numbers for word limits.");
          b[k] = input.valueAsNumber;
        }
      }
      if (mode.value === "range" && (b.min_words == null && b.max_words == null || b.min_words > b.max_words)) {
        throw Error("Enter at least one bound and keep minimum at or below maximum.");
      }
      return b;
    }
  };
}
export function budgetInfo(b,n) {
  const min = b.target_words ?? b.min_words ?? 0;
  const max = b.target_words ?? b.max_words;
  const pass = n >= min && (max == null || n <= max);
  const label = b.word_count_mode === "exact" ? "Exact " + min :
    b.word_count_mode === "range" ? min + "–" + (max ?? "∞") : "Flexible";
  const note = n < min ? (min-n) + " short" : n > max ? (n-max) + " over" :
    max == null ? (min ? "In range" : "") : max === n ? "At target" : (max-n) + " left";
  return {pass,label,note,limit:max ?? min};
}

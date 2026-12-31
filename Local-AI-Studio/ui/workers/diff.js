// Align unchanged lines first, then compare tokens only inside changed runs.
// Common edges and unique anchors keep the quadratic table bounded on large inputs.
function align(a,b,write) {
  let start = 0, left = a.length, right = b.length;
  while (start < left && start < right && a[start] === b[start]) write("same",a[start++]);
  while (left > start && right > start && a[left-1] === b[right-1]) { left--; right--; }
  const n = left-start, m = right-start;
  if (!n || !m) {
    for (let i = start; i < left; i++) write("del",a[i]);
    for (let j = start; j < right; j++) write("ins",b[j]);
  } else if (n*m <= 1500000) {
    const stride = m+1, table = new Uint32Array((n+1)*stride);
    for (let i = n-1; i >= 0; i--) for (let j = m-1; j >= 0; j--) {
      const k = i*stride+j;
      table[k] = a[i+start] === b[j+start] ? 1 + table[k+stride+1] : Math.max(table[k+1],table[k+stride]);
    }
    let i = 0,j = 0;
    while (i < n || j < m) {
      const k = i*stride+j;
      if (i < n && j < m && a[start+i] === b[start+j]) { write("same",a[start+i++]); j++; }
      else if (j === m || (i < n && table[k+stride] >= table[k+1])) write("del",a[start+i++]);
      else write("ins",b[start+j++]);
    }
  } else {
    const positions = new Map();
    for (let j = start; j < right; j++) positions.set(b[j],positions.has(b[j]) ? -1 : j);
    let x = start, y = start;
    for (let i = start; i < left; i++) {
      const j = positions.get(a[i]);
      if (j >= y) {
        align(a.slice(x,i),b.slice(y,j),write);
        write("same",a[i]);
        x = i+1; y = j+1;
      }
    }
    if (x > start || y > start) {
      align(a.slice(x,left),b.slice(y,right),write);
    } else {
      for (; x < left; x++) write("del",a[x]);
      for (; y < right; y++) write("ins",b[y]);
    }
  }
  for (; left < a.length; left++) write("same",a[left]);
}
const paragraphs = s => s.match(/[^\n]+|\n/g) ?? [];
const words = s => s.match(/\s+|[\p{L}\p{M}\p{N}_]+|[^\s]/gu) ?? [];
export function diff(source,draft) {
  if (source === draft) return {changes:0, parts:[{kind:"same",text:source}]};
  const parts = [];
  function write(kind,text) {
    if (parts.at(-1)?.kind === kind) parts.at(-1).text += text;
    else parts.push({kind,text});
  }
  let old = "", next = "";
  function flush() {
    if (old || next) align(words(old),words(next),write);
    old = next = "";
  }
  align(paragraphs(source),paragraphs(draft),(kind,text) => {
    if (kind === "same") { flush(); write(kind,text); }
    if (kind === "del") old += text;
    if (kind === "ins") next += text;
  });
  flush();
  return {parts,changes:parts.filter(p => p.kind !== "same").length};
}
if (typeof self !== "undefined" && typeof document === "undefined") {
  self.addEventListener("message",({data}) => self.postMessage({rev:data.rev,...diff(data.source,data.draft)}));
}

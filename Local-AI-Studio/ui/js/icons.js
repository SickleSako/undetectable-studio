import {all} from "./dom.js";

// All icons are local, stroked paths on a 24-unit grid.
const paths = {
  brand:"M3 8 13 2l8 5-10 6z M3 13l8 5 10-6M3 18l8 5 10-6",
  pen:"M14 5l5 5M4 20l5-1L21 7a2 2 0 0 0-4-4L5 15zM13 20h8",
  layers:"m2 7 10-5 10 5-10 5z M2 12l10 5 10-5M2 17l10 5 10-5",
  books:"M4 4v16M8 4v16M12 4v16M16 4l4 16M4 8h4M4 16h4",
  cube:"m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10M8 4.5l9 5",
  settings:"M3 6h6m4 0h8M3 12h12m4 0h2M3 18h3m4 0h11M9 4v4m6 2v4M6 16v4",
  shield:"M12 2 3 6v5q0 7 9 11 9-4 9-11V6zM8 11l3 3 5-5",
  file:"M5 2h9l5 5v15H5zM14 2v6h5M9 12h6M9 16h4",
  focus:"M3 9V3h6m6 0h6v6m0 6v6h-6m-6 0H3v-6",
  save:"M4 3h13l4 4v14H3V3zM8 3v6h8V3M7 21v-7h10v7",
  upload:"M12 16V3m-5 5 5-5 5 5M4 15v5h16v-5",
  download:"M12 3v13m-5-5 5 5 5-5M4 15v5h16v-5",
  panel:"M3 4h18v16H3zM15 4v16",
  type:"M2 18 8 4l6 14M5 13h6M16 10q6-3 5 4v5m0-5q-7-1-5 4 2 2 5-1",
  target:"M21 12a9 9 0 1 1-9-9M17 12a5 5 0 1 1-5-5M12 12l9-9m-4 0v4h4",
  scan:"M3 8V4h5m8 0h5v4M3 16v4h5m8 0h5v-4M3 12h18M8 8h8M8 16h8",
  spark:"M10 3Q10 12 2 12q8 0 8 9 0-9 8-9-8 0-8-9zM19 2v6m-3-3h6M19 16v5m-2.5-2.5h5",
  lock:"M5 10h14v11H5zM8 10V7a4 4 0 0 1 8 0v3M12 14v3",
  plus:"M5 12h14M12 5v14", x:"M6 6l12 12M6 18 18 6",
  copy:"M9 9h12v12H9zM15 5V3H3v12h2",
  clipboard:"M8 4H5v17h14V4h-3M8 2h8v5H8zM9 12h6M9 16h4",
  trash:"M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7",
  undo:"M9 5 3 11l6 6M3 11h11q6 0 6 7", redo:"M15 5l6 6-6 6M21 11H10q-6 0-6 7",
  info:"M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 11v5m0-9v.5",
  activity:"M2 12h5l3-9 4 18 3-9h5", play:"M6 4v16l14-8z",
  refresh:"M4 11a8 8 0 0 1 14-4l2 2m0-6v6h-6M20 13a8 8 0 0 1-14 4l-2-2m0 6v-6h6",
  folder:"M2 5h8l2 2h10v13H2z",
  draft:"M15 5H6a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h11a2 2 0 0 0 2-2v-7M8 11h4m-4 4h7M18 1q0 6-5 6 5 0 5 5 0-5 5-5-5 0-5-6Z",
  winMin:"M5 12h14",
  winMax:"M5 5h14v14H5z",
  winClose:"M6 6l12 12M18 6 6 18"
};
export function icons() {
  for (const node of all("[data-icon]")) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg","svg");
    svg.setAttribute("viewBox","0 0 24 24");
    svg.setAttribute("aria-hidden","true");
    const path = document.createElementNS(svg.namespaceURI,"path");
    path.setAttribute("d",paths[node.dataset.icon]);
    svg.append(path);
    node.prepend(svg);
  }
}

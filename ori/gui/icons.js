// All geometry and icon names are local, independent of forge-provided labels.
const paths = {
  folder: "M3 19V5q0-1 1-1h6l3 3h7q1 0 1 1v11q0 1-1 1H4q-1 0-1-1ZM3 10h18",
  server: "M3 4h18v6H3ZM3 14h18v6H3ZM6 7h1m-1 10h1m4-10h6m-6 10h6",
  book: "M12 6q-5-3-10-1v14q5-2 10 1 5-3 10-1V5q-5-2-10 1Zm0 0v14",
  disk: "M4 6a8 3 0 1 0 16 0 8 3 0 1 0-16 0Zm0 0v12c0 4 16 4 16 0V6M4 12c0 4 16 4 16 0",
  chart: "M3 3v18h18M8 16v-5m5 5V6m5 10V9",
  journal: "M5 3h15v18H5Zm-2 5h4m-4 8h4m4-9h5m-5 5h5m-5 5h3",
  up: "m6 15 6-6 6 6",
  back: "M20 12H4m7-7-7 7 7 7",
  sliders: "M3 7h3m5 0h10M3 17h10m5 0h3M6 7a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0M13 17a2.5 2.5 0 1 0 5 0 2.5 2.5 0 1 0-5 0",
  phone: "M7 2h10q2 0 2 2v16q0 2-2 2H7q-2 0-2-2V4q0-2 2-2ZM11 18h2",
  exit: "M9 3H4v18h5M9 12h13m-5-5 5 5-5 5",
  pull: "M5 8v8m0-14a3 3 0 1 0 0 6 3 3 0 1 0 0-6Zm0 14a3 3 0 1 0 0 6 3 3 0 1 0 0-6Zm14 0a3 3 0 1 0 0 6 3 3 0 1 0 0-6Zm0 0V9a4 4 0 0 0-4-4h-4m3-3-3 3 3 3",
  layers: "m12 2 10 5-10 5L2 7ZM2 12l10 5 10-5M2 17l10 5 10-5",
  panel: "M4 3h16q2 0 2 2v14q0 2-2 2H4q-2 0-2-2V5q0-2 2-2Zm5 0v18",
  inspector: "M4 3h16q2 0 2 2v14q0 2-2 2H4q-2 0-2-2V5q0-2 2-2Zm11 0v18",
  keyboard: "M3 5h18q2 0 2 2v10q0 2-2 2H3q-2 0-2-2V7q0-2 2-2ZM5 9h.1M9 9h.1M13 9h.1M17 9h1M5 12h.1M9 12h.1M13 12h.1M17 12h1M8 15h8",
  search: "M18 10.5a7.5 7.5 0 1 0-15 0 7.5 7.5 0 1 0 15 0ZM16 16l5 5",
  refresh: "M21 4v6h-6M3 20v-6h6M3.3 9A9 9 0 0 1 19 6l2 4M3 14l2 4a9 9 0 0 0 15.7-3",
  pulse: "M1 12h6l3-9 4 18 3-9h6",
  pause: "M8 5v14m8-14v14",
  all: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  close: "M6 6l12 12M6 18 18 6",
  down: "m6 9 6 6 6-6", right: "m9 6 6 6-6 6",
  fold: "m7 3 5 5 5-5M4 12h16M7 21l5-5 5 5",
  expand: "m7 8 5-5 5 5M4 12h16M7 16l5 5 5-5",
  copy: "M10 9h9q2 0 2 2v8q0 2-2 2h-9q-2 0-2-2v-8q0-2 2-2ZM4 15H3V3h12v2",
  arrow: "M5 19 19 5M6 5h13v13",
  chat: "M8 19H3l1-5a9 8.5 0 1 1 4 5ZM8 10h8m-8 4h5",
  branch: "M6 3v12m12-6a9 9 0 0 1-9 9m-3-3a3 3 0 1 1 0 6 3 3 0 1 1 0-6ZM18 3a3 3 0 1 1 0 6 3 3 0 1 1 0-6Z",
  user: "M4 21a8 7 0 0 1 16 0M8 7a4 4 0 1 1 8 0 4 4 0 1 1-8 0",
  clock: "M12 6v6l4 2M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0",
  check: "m5 12 4 4L19 6",
  complete: "M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0m5 0 3 3 6-7",
  error: "M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0M9 9l6 6m-6 0 6-6",
  waiting: "M5 3h14M5 21h14M6 3c0 11 12 7 12 18M18 3c0 11-12 7-12 18",
  running: "M12 2a10 10 0 1 1-10 10M3 8l.4-.8M6 4l.8-.5",
  idle: "M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0",
  partial: "M2 12a10 10 0 1 0 20 0 10 10 0 1 0-20 0M12 7v6m0 4v-.3",
}

export function icon(name, size = 16) {
  return `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24"
    fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"
    stroke-linejoin="round"><path d="${paths[name] || paths.idle}"/></svg>`
}

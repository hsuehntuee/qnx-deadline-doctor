// shoot.mjs - screenshots and frame sequences of a web page with headless Chrome (CDP).
//
//   node --experimental-websocket tools/media/shoot.mjs --url http://127.0.0.1:8766/ --out a.png
//   node --experimental-websocket tools/media/shoot.mjs --url file:///.../cover.html --out cover.png \
//        --width 1500 --height 1000
//   node --experimental-websocket tools/media/shoot.mjs --url http://127.0.0.1:8766/ \
//        --frames 120 --interval 250 --outdir frames/      (for the README hero GIF)
//
// Options: --wait MS before the first capture (default 1500), --scale N device pixel ratio,
// --eval JS run in the page before capturing (then --eval-wait MS, default 800),
// --chrome PATH. No npm packages: Node 20's WebSocket (flag above) and the DevTools protocol.
//
// SPDX-License-Identifier: MIT
import { spawn } from "node:child_process";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const args = Object.fromEntries(process.argv.slice(2).reduce((acc, a, i, all) => {
  if (a.startsWith("--")) acc.push([a.slice(2), all[i + 1] && !all[i + 1].startsWith("--") ? all[i + 1] : "1"]);
  return acc;
}, []));
const W = +(args.width || 1440), H = +(args.height || 900), scale = +(args.scale || 1);
const chrome = args.chrome || (process.platform === "win32"
  ? "C:/Program Files/Google/Chrome/Application/chrome.exe" : "google-chrome");
const port = 9333 + Math.floor(Math.random() * 500);
const prof = mkdtempSync(join(tmpdir(), "ddoc-shoot-"));
const proc = spawn(chrome, ["--headless=new", `--remote-debugging-port=${port}`, `--user-data-dir=${prof}`,
  `--window-size=${W},${H}`, "--hide-scrollbars", "--no-first-run", "--no-default-browser-check", "about:blank"],
  { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function target() {
  for (let i = 0; i < 50; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
      const page = list.find((t) => t.type === "page");
      if (page) return page.webSocketDebuggerUrl;
    } catch { /* not up yet */ }
    await sleep(200);
  }
  throw new Error("chrome did not start");
}

const ws = new WebSocket(await target());
await new Promise((r) => ws.addEventListener("open", r, { once: true }));
let id = 0;
const pending = new Map();
ws.addEventListener("message", (ev) => {
  const m = JSON.parse(ev.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
});
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const n = ++id;
  pending.set(n, (m) => (m.error ? reject(new Error(`${method}: ${m.error.message}`)) : resolve(m.result)));
  ws.send(JSON.stringify({ id: n, method, params }));
});

try {
  await send("Page.enable");
  await send("Emulation.setDeviceMetricsOverride", { width: W, height: H, deviceScaleFactor: scale, mobile: false });
  await send("Page.navigate", { url: args.url });
  await sleep(+(args.wait || 1500));
  if (args.scroll) await send("Runtime.evaluate", { expression: `window.scrollTo(0, ${+args.scroll})` });
  if (args.eval) {   // e.g. --eval "document.querySelector('#rcc').click()" (open the drawer)
    await send("Runtime.evaluate", { expression: args.eval });
    await sleep(+(args["eval-wait"] || 800));
  }
  const shot = async (file) => {
    const r = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: false });
    writeFileSync(file, Buffer.from(r.data, "base64"));
  };
  if (args.frames) {
    mkdirSync(args.outdir || "frames", { recursive: true });
    const n = +args.frames, every = +(args.interval || 250);
    const t0 = Date.now();
    for (let i = 0; i < n; i++) {
      await shot(join(args.outdir || "frames", `f${String(i).padStart(5, "0")}.png`));
      const next = t0 + (i + 1) * every;
      await sleep(Math.max(0, next - Date.now()));
    }
    console.log(`${n} frames -> ${args.outdir || "frames"}`);
  } else {
    await shot(args.out || "shot.png");
    console.log(`wrote ${args.out || "shot.png"}`);
  }
} finally {
  ws.close();
  proc.kill();
}

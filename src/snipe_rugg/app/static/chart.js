// The runners as soundings on a chart: when they peaked, and how high (log scale).
import { day, percent, span, times, whole } from "./words.js";

const NS = "http://www.w3.org/2000/svg";
const BANDS = [1, 3, 10, 30, 100, 300, 1000, 3000, 10000];
const HIGH = 340, LEFT = 58, RIGHT = 24, TOP = 14, BOTTOM = 30;

function draw(name, attributes, ...children) {
  const node = document.createElementNS(NS, name);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

export function soundings(runners, open) {
  const box = document.createElement("div");
  box.className = "chart";
  const tip = document.createElement("div");
  tip.className = "tip";
  tip.hidden = true;

  function paint() {
    const width = Math.max(320, box.clientWidth || 800);
    const top = BANDS.find((step) => step >= Math.max(...runners.map((r) => r.climb))) || 10000;
    const from = Math.min(...runners.map((r) => r.peak_at)), to = Math.max(...runners.map((r) => r.peak_at));
    const margin = Math.max(3600, (to - from) * 0.04);
    const x = (at) => LEFT + (at - from + margin) / (to - from + 2 * margin) * (width - LEFT - RIGHT);
    const y = (climb) => TOP + (1 - Math.log(Math.min(climb, top)) / Math.log(top)) * (HIGH - TOP - BOTTOM);

    const svg = draw("svg", { viewBox: `0 0 ${width} ${HIGH}`, role: "group", "aria-label": "Runners selon la date de leur sommet et leur hausse. La page Runners donne les mêmes en tableau." });
    const steps = BANDS.filter((step) => step <= top);
    steps.slice(1).forEach((step, i) => {
      const height = y(steps[i]) - y(step);
      svg.append(
        draw("rect", { x: LEFT, y: y(step), width: width - LEFT - RIGHT, height, fill: `var(--depth-${Math.min(5, i + 1)})` }),
        draw("text", { x: LEFT - 10, y: y(step) + 5, "text-anchor": "end", class: "axis" }, `x${whole(step)}`),
      );
    });
    const ticks = Math.min(6, Math.floor(width / 150));
    for (let i = 0; i < ticks; i++) {
      const at = from + (to - from) * (ticks > 1 ? i / (ticks - 1) : 0.5);
      const anchor = i === 0 ? "start" : i === ticks - 1 ? "end" : "middle";
      svg.append(draw("text", { x: x(at), y: HIGH - 8, "text-anchor": anchor, class: "axis" }, day(at)));
    }

    const taken = [];
    const names = [];
    [...runners].sort((a, b) => a.climb - b.climb).forEach((runner) => {
      const cx = x(runner.peak_at), cy = y(runner.climb);
      const dot = draw("g", { role: "button", tabindex: "0", "aria-label": `${runner.symbol} sur ${runner.chain_name}, ${times(runner.climb)}` },
        draw("circle", { cx, cy, r: 14, class: "halo" }),
        draw("circle", { cx, cy, r: 6, class: runner.now_vs_peak < 0.5 ? "dot fallen" : "dot" }));
      const show = () => {
        const name = document.createElement("strong");
        name.textContent = `${runner.symbol} sur ${runner.chain_name}`;
        const born = runner.born_at ? `, ${span(runner.peak_at - runner.born_at)} après sa création` : "";
        tip.replaceChildren(name, `Monté à ${times(runner.climb)}${born}. Il vaut encore ${percent(runner.now_vs_peak)} de son sommet.`);
        tip.hidden = false;
        const scale = box.clientWidth / width;
        tip.style.left = `${Math.max(0, Math.min(cx * scale + 16, box.clientWidth - tip.offsetWidth))}px`;
        tip.style.top = `${cy * scale > tip.offsetHeight + 16 ? cy * scale - tip.offsetHeight - 14 : cy * scale + 18}px`;
      };
      const hide = () => { tip.hidden = true; };
      dot.addEventListener("pointerenter", show);
      dot.addEventListener("focus", show);
      dot.addEventListener("pointerleave", hide);
      dot.addEventListener("blur", hide);
      dot.addEventListener("click", () => open(runner));
      dot.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(runner); }
      });
      svg.append(dot);
      names.unshift([runner, cx, cy]);
    });
    for (const [runner, cx, cy] of names.slice(0, 8)) {  // the highest ones, where there is room
      const long = runner.symbol.length * 8 + 12;
      const right = cx + 12 + long < width - RIGHT;
      const place = { left: right ? cx + 10 : cx - 10 - long, top: cy - 9, long };
      if (taken.some((t) => place.left < t.left + t.long && t.left < place.left + long && Math.abs(t.top - place.top) < 17)) continue;
      if (names.some(([other, ox, oy]) => other !== runner && ox > place.left - 6 && ox < place.left + long && Math.abs(oy - cy) < 13)) continue;
      taken.push(place);
      svg.append(draw("text", { x: right ? cx + 11 : cx - 11, y: cy + 5, "text-anchor": right ? "start" : "end" }, runner.symbol));
    }
    box.replaceChildren(svg, tip);
  }

  let wide = 0;
  new ResizeObserver(() => {
    if (Math.abs(box.clientWidth - wide) > 4) { wide = box.clientWidth; paint(); }
  }).observe(box);
  return box;
}

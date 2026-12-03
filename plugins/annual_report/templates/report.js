/* 群聊、个人的月报和年报：读内嵌的统计和文案，拼成一页页翻看的故事页。
   所有外来文字（昵称、原话、模型写的文案）都用文本节点插入，不拼 HTML。 */
(() => {
  "use strict";

  const D = JSON.parse(document.getElementById("report-data").textContent);
  const GROUP = D.kind === "group";
  const YEAR = D.span === "year";
  const C = D.copy || {};
  const T = D.totals || {};
  const ME = D.subject ? D.subject.name : "";
  const SPAN = YEAR ? "这一年" : "这个月";
  const REDUCED = !!(window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches);
  const stage = document.getElementById("stage");
  const SVGNS = "http://www.w3.org/2000/svg";

  // 每页一套颜色：底色、文字、强调、辅色。其余变量由 paint() 推出来。
  // 彩色页的底色是原来亮色的低饱和、偏浅版本（饱和度约八成，亮度往上提），深色页和纸色页不变
  const THEMES = {
    night: { bg: "#0b0c11", fg: "#f3f1ea", acc: "#c5f04a", acc2: "#38d6b4", dots: true },
    lime: { bg: "#cae57e", fg: "#0b0c11", acc: "#0b0c11", acc2: "#1f7a5a" },
    ink: { bg: "#120f26", fg: "#eeeaff", acc: "#b6a0ff", acc2: "#ff7dc0", dots: true },
    coral: { bg: "#f19e8f", fg: "#1d0b07", acc: "#fff1d6", acc2: "#6a1c0d" },
    sky: { bg: "#88d8f0", fg: "#04161f", acc: "#04161f", acc2: "#0b6a88" },
    amber: { bg: "#efc17d", fg: "#1d1204", acc: "#1d1204", acc2: "#9a5200" },
    teal: { bg: "#72d2bd", fg: "#03201a", acc: "#03201a", acc2: "#0b6b58" },
    pink: { bg: "#f4a7ce", fg: "#2a0619", acc: "#2a0619", acc2: "#8c1f5a" },
    violet: { bg: "#b8a6f4", fg: "#140b30", acc: "#140b30", acc2: "#fff3a8" },
    paper: { bg: "#efece3", fg: "#16171c", acc: "#ff6f61", acc2: "#2f6fd0", card: "#faf8f2" },
  };
  const PAIRS = [["#c5f04a", "#38d6b4"], ["#ff7d66", "#7a8cff"], ["#5ad8ff", "#9b7bff"], ["#a68bff", "#ff7dc0"], ["#ffb648", "#ff6f61"]];

  // 8×8 像素图标，# 是实心格。
  const ICONS = {
    conv: [".######.", "########", "########", "########", ".######.", "..##....", ".##.....", "........"],
    calendar: [".#....#.", "########", "########", "#......#", "#.##.#.#", "#......#", "#.#.##.#", "########"],
    fire: ["...#....", "..##....", "..###.#.", ".#####..", ".######.", "##.####.", "##..###.", ".######."],
    clock: [".######.", "#..#...#", "#..#...#", "#..###.#", "#......#", "#......#", ".######.", "........"],
    moon: ["..###...", ".###....", "###.....", "###.....", "###....#", ".###..##", "..#####.", "........"],
    sun: ["...#....", ".#...#..", "..###...", "#.###.#.", "..###...", ".#...#..", "...#....", "........"],
    spark: ["...#....", "...#....", "..###...", "#######.", "..###...", "...#....", "...#....", "........"],
    crown: ["........", "#..##..#", "##.##.##", "########", "########", ".######.", ".######.", "........"],
    heart: ["........", ".##.##..", "#######.", "#######.", ".#####..", "..###...", "...#....", "........"],
    at: [".#####..", "#.....#.", "#.###.#.", "#.#.#.#.", "#.####..", "#.......", ".#####..", "........"],
    link: ["....###.", "...#...#", "..#..#.#", ".#..#.#.", "#.#..#..", "#...#...", ".###....", "........"],
    image: ["########", "#......#", "#.##...#", "#.##...#", "#....#.#", "#...####", "#..#####", "########"],
    mic: ["..###...", "..###...", "..###...", "#.###.#.", "#.###.#.", ".#...#..", "..###...", "...#...."],
    ask: [".####...", "#....#..", ".....#..", "...##...", "...#....", "........", "...#....", "........"],
    smile: [".######.", "#......#", "#.#..#.#", "#......#", "#.#..#.#", "#..##..#", "#......#", ".######."],
    pen: ["......##", ".....###", "....###.", "...###..", "..###...", ".###....", "###.....", "##......"],
    ice: ["...#....", ".#.#.#..", "..###...", "#######.", "..###...", ".#.#.#..", "...#....", "........"],
    echo: [".#####..", "#.....#.", "#....###", "#.....#.", ".#.....#", "###....#", ".#.....#", "..#####."],
    reply: ["..#.....", ".##.....", "#######.", ".##....#", "..#....#", "......#.", ".....#..", "........"],
    star: ["...##...", "...##...", "########", ".######.", "..####..", ".##..##.", "##....##", "........"],
    lock: ["..####..", ".#....#.", ".#....#.", "########", "###..###", "###..###", "########", "........"],
    book: ["#######.", "#.....##", "#.###.##", "#.....##", "#.###.##", "#.....##", "#######.", ".######."],
    mail: ["########", "##....##", "#.#..#.#", "#..##..#", "#......#", "#......#", "########", "........"],
    grid: ["###.###.", "###.###.", "###.###.", "........", "###.###.", "###.###.", "###.###.", "........"],
    up: ["........", "...##...", "..####..", ".##..##.", "##....##", "........", "........", "........"],
    quote: ["........", ".##..##.", "#...#...", "###.###.", "###.###.", ".##..##.", "........", "........"],
    people: [".##...##", ".##...##", "........", "####.###", "####.###", "####.###", "........", "........"],
    close: [".#....#.", "..#..#..", "...##...", "...##...", "..#..#..", ".#....#.", "........", "........"],
    copy: ["######..", "#....#..", "#.##.###", "#.##.#.#", "#....#.#", "#....#.#", "######.#", ".....###"],
    replay: ["..####..", ".#....#.", "#......#", "#...#..#", "#...##.#", ".#..###.", "..#.##..", "....#..."],
  };

  // 封面上的小机器人，12×12：a 天线、h 头、e 眼睛、m 嘴、b 身体。
  const ROBOT = [
    ".....aa.....", "......k.....", "..hhhhhhhh..", ".hhhhhhhhhh.", ".hheehheehh.", ".hheehheehh.",
    ".hhhhhhhhhh.", ".hhhmmmmhhh.", "..hhhhhhhh..", "...bbbbbb...", "..bbbbbbbb..", "...b....b...",
  ];

  // ---------------- 小工具 ----------------

  /** 建一个元素。props 里 class、text、on* 事件、a（入场动画种类）、d（延迟毫秒，SVG 元素上仍是路径）有特殊含义，其余当属性。 */
  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    applyProps(el, props);
    appendKids(el, kids);
    return el;
  }

  /** 建一个 SVG 元素。 */
  function s(tag, props, ...kids) {
    const el = document.createElementNS(SVGNS, tag);
    applyProps(el, props);
    appendKids(el, kids);
    return el;
  }

  /** 把属性、事件和入场动画写到元素上。 */
  function applyProps(el, props) {
    if (!props) return;
    for (const key of Object.keys(props)) {
      const value = props[key];
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") el.setAttribute("class", (el.getAttribute("class") || "") + " " + value);
      else if (key === "text") el.textContent = value;
      else if (key === "a") el.setAttribute("class", (el.getAttribute("class") || "") + " a" + (value ? " a-" + value : ""));
      else if (key === "d" && !(el instanceof SVGElement)) el.style.setProperty("--d", value + "ms");
      else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value);
    }
  }

  /** 依次放入子节点：字符串和数字一律当纯文本。 */
  function appendKids(el, kids) {
    for (const kid of kids.flat(3)) {
      if (kid === null || kid === undefined || kid === false || kid === "") continue;
      el.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
  }

  /** 千分位数字。 */
  function fmt(value) {
    return Math.round(Number(value) || 0).toLocaleString("zh-CN");
  }

  /** 比例写成百分数，小于 10% 保留一位小数。 */
  function pct(value) {
    const n = (Number(value) || 0) * 100;
    return (n > 0 && n < 10 ? n.toFixed(1) : Math.round(n)) + "%";
  }

  /** 把 2026-11-23 拆成数字。 */
  function parts(day) {
    const [y, m, d] = String(day).split("-").map(Number);
    return { y, m, d };
  }

  /** 日期写成「11 月 23 日」。 */
  function md(day) {
    const { m, d } = parts(day);
    return `${m} 月 ${d} 日`;
  }

  /** 日期写成「11.23」。 */
  function dot(day) {
    const { m, d } = parts(day);
    return `${m}.${String(d).padStart(2, "0")}`;
  }

  /** 本地时区的日期对象，避免按 UTC 解析差一天。 */
  function dayOf(text) {
    const { y, m, d } = parts(text);
    return new Date(y, m - 1, d);
  }

  /** 日期对象写回 2026-11-23。 */
  function iso(date) {
    return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
  }

  /** 字符串哈希，给头像和装饰挑稳定的颜色和位置。 */
  function hash(text) {
    let value = 2166136261;
    for (const char of String(text)) {
      value ^= char.codePointAt(0);
      value = Math.imul(value, 16777619);
    }
    return value >>> 0;
  }

  /** 按种子生成可重复的随机数。 */
  function rng(seed) {
    let a = hash(seed) || 1;
    return () => {
      a |= 0;
      a = (a + 0x6d2b79f5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  /** 十六进制颜色加透明度。 */
  function rgba(hex, alpha) {
    const n = parseInt(hex.slice(1), 16);
    return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${alpha})`;
  }

  /** 颜色的相对亮度，0 最暗 1 最亮。 */
  function luminance(hex) {
    const n = parseInt(hex.slice(1), 16);
    return (0.299 * ((n >> 16) & 255) + 0.587 * ((n >> 8) & 255) + 0.114 * (n & 255)) / 255;
  }

  /** 夹在上下限之间。 */
  function clamp(value, low, high) {
    return Math.max(low, Math.min(high, value));
  }

  /** 安卓上轻轻震一下，不支持就算了。 */
  function buzz(pattern) {
    try {
      if (navigator.vibrate) navigator.vibrate(pattern);
    } catch (error) { /* 沙箱或系统不允许时忽略 */ }
  }

  // ---------------- 像素图形 ----------------

  /** 8×8 像素图标，颜色跟着文字走。 */
  function icon(name, cls) {
    const rows = ICONS[name] || ICONS.spark;
    let path = "";
    rows.forEach((row, y) => {
      for (let x = 0; x < row.length; x++) if (row[x] === "#") path += `M${x} ${y}h1v1h-1z`;
    });
    return s("svg", { viewBox: "0 0 8 8", width: "1em", height: "1em", class: cls || null, "aria-hidden": "true", "shape-rendering": "crispEdges" },
      s("path", { d: path, fill: "currentColor" }));
  }

  /** 头像加载失败或没有时用的 5×5 对称马赛克。 */
  function mosaic(name) {
    const seed = hash(name || "?");
    const [one, two] = PAIRS[seed % PAIRS.length];
    let first = "";
    let second = "";
    for (let y = 0; y < 5; y++) {
      for (let x = 0; x < 3; x++) {
        if (!((seed >> (y * 3 + x)) & 1)) continue;
        const cell = (cx) => `M${cx} ${y}h1v1h-1z`;
        const pick = (seed >> (16 + ((y + x) % 15))) & 1;
        const piece = cell(x) + (x < 2 ? cell(4 - x) : "");
        if (pick) first += piece;
        else second += piece;
      }
    }
    return s("svg", { viewBox: "0 0 5 5", "shape-rendering": "crispEdges", "aria-hidden": "true" },
      s("rect", { width: 5, height: 5, fill: "#1a1d26" }), s("path", { d: first, fill: one }), s("path", { d: second, fill: two }));
  }

  /** 圆形头像：只认 http(s) 地址，加载失败换成马赛克。 */
  function avatar(person, size) {
    const box = h("span", { class: "av" });
    if (size) box.style.setProperty("--z", size + "px");
    const url = person && person.avatar;
    if (url && /^https?:\/\//i.test(url)) {
      const img = document.createElement("img");
      img.alt = "";
      img.decoding = "async";
      img.referrerPolicy = "no-referrer";
      img.addEventListener("error", () => img.replaceWith(mosaic(person.name)), { once: true });
      img.src = url;
      box.append(img);
    } else {
      box.append(mosaic(person && person.name));
    }
    return box;
  }

  /** 头像加名字。 */
  function who(person, size) {
    return h("span", { class: "who" }, avatar(person, size), h("span", { text: person.name || "群成员" }));
  }

  /** 像素化的一团圆，用作背景装饰。 */
  function pixelBlob(seed, cells, color) {
    const random = rng(seed);
    const center = (cells - 1) / 2;
    let path = "";
    for (let y = 0; y < cells; y++) {
      for (let x = 0; x < cells; x++) {
        const distance = Math.hypot(x - center, y - center) / (cells / 2);
        if (distance < 0.78 || (distance < 1 && random() > 0.45)) path += `M${x} ${y}h1v1h-1z`;
      }
    }
    return s("svg", { viewBox: `0 0 ${cells} ${cells}`, "shape-rendering": "crispEdges", "aria-hidden": "true" },
      s("path", { d: path, fill: color }));
  }

  /** 封面的小机器人。 */
  function robotSvg() {
    const colors = { a: "#ff7d66", k: "rgba(243,241,234,.55)", h: "#c5f04a", m: "#0b0c11", b: "#38d6b4" };
    const paths = {};
    let eyes = "";
    ROBOT.forEach((row, y) => {
      for (let x = 0; x < row.length; x++) {
        const key = row[x];
        if (key === "e") eyes += `M${x} ${y}h1v1h-1z`;
        else if (key !== ".") paths[key] = (paths[key] || "") + `M${x} ${y}h1v1h-1z`;
      }
    });
    const svg = s("svg", { viewBox: "0 0 12 12", "shape-rendering": "crispEdges", "aria-hidden": "true" });
    for (const key of Object.keys(paths)) svg.append(s("path", { d: paths[key], fill: colors[key] }));
    svg.append(s("g", { class: "eyes" }, s("path", { d: eyes, fill: "#0b0c11" })));
    return svg;
  }

  // ---------------- 特效 ----------------

  const fx = { canvas: null, ctx: null, parts: [], running: false, ratio: 1 };

  /** 准备全屏的粒子画布。 */
  function setupFx() {
    fx.canvas = h("canvas", { class: "fx", "aria-hidden": "true" });
    document.body.append(fx.canvas);
    fx.ctx = fx.canvas.getContext("2d");
    sizeFx();
  }

  /** 画布跟着窗口大小和像素密度。 */
  function sizeFx() {
    if (!fx.canvas) return;
    fx.ratio = Math.min(2, window.devicePixelRatio || 1);
    fx.canvas.width = innerWidth * fx.ratio;
    fx.canvas.height = innerHeight * fx.ratio;
  }

  /** 在某点炸开一团像素小方块。 */
  function burst(x, y, options) {
    if (REDUCED || !fx.ctx) return;
    const opt = Object.assign({ count: 46, speed: 7, colors: ["#c5f04a", "#38d6b4", "#ff7d66", "#5ad8ff", "#ffb648", "#ff7dc0", "#f3f1ea"], gravity: 0.18, size: 7, up: 0 }, options);
    for (let k = 0; k < opt.count; k++) {
      const angle = Math.random() * Math.PI * 2;
      const speed = opt.speed * (0.35 + Math.random() * 0.75);
      fx.parts.push({
        x, y, vx: Math.cos(angle) * speed, vy: Math.sin(angle) * speed - opt.up, g: opt.gravity,
        size: opt.size * (0.5 + Math.random() * 0.8), life: 1, decay: 0.008 + Math.random() * 0.014,
        spin: (Math.random() - 0.5) * 0.3, turn: Math.random() * Math.PI, color: opt.colors[(Math.random() * opt.colors.length) | 0],
      });
    }
    if (!fx.running) {
      fx.running = true;
      requestAnimationFrame(tick);
    }
  }

  /** 从顶上撒下一阵彩色方块。 */
  function confetti() {
    if (REDUCED) return;
    for (let k = 0; k < 5; k++) {
      setTimeout(() => burst(innerWidth * (0.15 + Math.random() * 0.7), -20, { count: 34, speed: 5, gravity: 0.12, up: -2 }), k * 120);
    }
  }

  /** 几处接连炸开的烟花。 */
  function fireworks() {
    if (REDUCED) return;
    for (let k = 0; k < 6; k++) {
      setTimeout(() => burst(innerWidth * (0.2 + Math.random() * 0.6), innerHeight * (0.18 + Math.random() * 0.35), { count: 60, speed: 8, gravity: 0.1 }), k * 260);
    }
  }

  /** 每帧更新和绘制粒子，没有粒子时停下。 */
  function tick() {
    const { ctx, canvas, ratio } = fx;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    fx.parts = fx.parts.filter((p) => p.life > 0 && p.y < innerHeight + 40);
    for (const p of fx.parts) {
      p.vx *= 0.985;
      p.vy = p.vy * 0.985 + p.g;
      p.x += p.vx;
      p.y += p.vy;
      p.turn += p.spin;
      p.life -= p.decay;
      ctx.save();
      ctx.globalAlpha = Math.max(0, Math.min(1, p.life * 1.6));
      ctx.translate(p.x * ratio, p.y * ratio);
      ctx.rotate(p.turn);
      ctx.fillStyle = p.color;
      const size = p.size * ratio;
      ctx.fillRect(-size / 2, -size / 2, size, size);
      ctx.restore();
    }
    if (fx.parts.length) requestAnimationFrame(tick);
    else {
      fx.running = false;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
    }
  }

  let toastEl = null;
  let toastTimer = 0;

  /** 底部弹一句提示。 */
  function toast(text) {
    if (!toastEl) return;
    toastEl.textContent = text;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("show"), 2200);
  }

  /** 元素中心在窗口里的坐标，给粒子当起点。 */
  function centerOf(el) {
    const box = el.getBoundingClientRect();
    return [box.left + box.width / 2, box.top + box.height / 2];
  }

  /** 页面进入时让带 data-n 的数字从 0 滚到目标值。 */
  function runCounters(root) {
    root.querySelectorAll("[data-n]").forEach((el) => {
      const target = Number(el.dataset.n) || 0;
      const kind = el.dataset.f || "i";
      const show = (value) => { el.textContent = kind === "p" ? pct(value) : kind === "d" ? value.toFixed(1) : fmt(value); };
      if (REDUCED) {
        show(target);
        return;
      }
      show(0);
      const begin = performance.now() + 260 + Number(el.dataset.d || 0);
      const duration = 1300;
      const step = (now) => {
        const t = clamp((now - begin) / duration, 0, 1);
        show(target * (1 - Math.pow(1 - t, 3)));
        if (t < 1) requestAnimationFrame(step);
      };
      requestAnimationFrame(step);
    });
  }

  /** 会滚动的数字。 */
  function num(value, kind, delay) {
    const el = h("b", { class: "num" });
    el.dataset.n = String(value);
    if (kind) el.dataset.f = kind;
    if (delay) el.dataset.d = String(delay);
    el.textContent = kind === "p" ? pct(value) : fmt(value);
    return el;
  }

  /** 逐字打出一段文字，点一下直接显示全部。返回停止函数。 */
  function typeOut(el, text, speed, caret) {
    let index = 0;
    let timer = 0;
    const cursor = caret ? h("i", { class: "caret" }) : null;
    const render = () => {
      el.textContent = text.slice(0, index);
      if (cursor) el.append(cursor);
    };
    const finish = () => {
      clearTimeout(timer);
      index = text.length;
      render();
    };
    if (REDUCED) {
      finish();
      return finish;
    }
    const step = () => {
      index += 1;
      render();
      if (index < text.length) timer = setTimeout(step, /[，。！？、；]/.test(text[index - 1]) ? speed * 7 : speed);
    };
    render();
    timer = setTimeout(step, 420);
    el.addEventListener("click", finish, { once: true });
    return finish;
  }

  // ---------------- 页面骨架 ----------------

  /** 给一页涂上主题色。 */
  function paint(el, name) {
    const t = THEMES[name];
    const dark = luminance(t.bg) < 0.45;
    const vars = {
      "--bg": t.bg, "--fg": t.fg, "--acc": t.acc, "--acc2": t.acc2,
      "--sub": rgba(t.fg, dark ? 0.62 : 0.66), "--card": t.card || (dark ? "rgba(255,255,255,.065)" : rgba(t.fg, 0.08)),
      "--line": rgba(t.fg, dark ? 0.14 : 0.16), "--soft": rgba(t.acc, dark ? 0.22 : 0.16),
      "--l0": rgba(t.fg, 0.07), "--l1": rgba(t.acc, 0.3), "--l2": rgba(t.acc, 0.52), "--l3": rgba(t.acc, 0.76), "--l4": t.acc,
    };
    for (const key of Object.keys(vars)) el.style.setProperty(key, vars[key]);
    if (t.dots) {
      el.style.backgroundImage = `radial-gradient(${rgba(t.fg, 0.06)} 1px, transparent 1.2px)`;
      el.style.backgroundSize = "16px 16px";
    }
  }

  /** 背景装饰：两团像素云和几个慢慢上浮的小方块，位置按页名固定。 */
  function decorate(el, seed) {
    const random = rng(seed);
    for (let k = 0; k < 2; k++) {
      const size = Math.round(120 + random() * 130);
      const blob = pixelBlob(seed + k, 10 + Math.floor(random() * 6), k ? "var(--acc2)" : "var(--acc)");
      blob.setAttribute("class", "deco blob");
      const place = k ? `left:${-size * 0.38}px;bottom:${(6 + random() * 22).toFixed(1)}%;` : `right:${-size * 0.32}px;top:${(5 + random() * 18).toFixed(1)}%;`;
      blob.style.cssText = `${place}width:${size}px;height:${size}px;opacity:${(0.1 + random() * 0.14).toFixed(2)};--t:${(14 + random() * 10).toFixed(1)}s;--dx:${Math.round(random() * 30 - 15)}px;--dy:${Math.round(random() * 30 - 15)}px;--r:${Math.round(random() * 20 - 10)}deg`;
      el.append(blob);
    }
    for (let k = 0; k < 7; k++) {
      const square = h("i", { class: "deco sq", "aria-hidden": "true" });
      square.style.cssText = `left:${(random() * 100).toFixed(1)}%;bottom:${(random() * 40).toFixed(1)}%;--s:${Math.round(4 + random() * 7)}px;--c:${k % 2 ? "var(--acc)" : "var(--fg)"};--t:${(7 + random() * 8).toFixed(1)}s;--w:${(-random() * 10).toFixed(1)}s;--o:${(0.16 + random() * 0.28).toFixed(2)};--dx:${Math.round(random() * 40 - 20)}px`;
      el.append(square);
    }
  }

  /** 建一页：外层 section、居中的内容列和装饰。页名加 s- 前缀，免得和组件的类名（book、card 等）撞上。 */
  function slide(theme, kids, cls) {
    const wrap = h("div", { class: "wrap" }, kids);
    const el = h("section", { class: "slide s-" + (cls || theme), "aria-hidden": "true" }, wrap);
    paint(el, theme);
    decorate(el, (cls || theme) + D.period);
    return el;
  }

  /** 页面顶上的小标题。 */
  function kick(name, text, delay) {
    return h("p", { class: "kick", a: "d", d: delay || 0 }, icon(name), text);
  }

  // ---------------- 各页 ----------------

  /** 封面：年份或月份、报告种类、书名和会说话的小机器人。 */
  function pageCover() {
    const number = YEAR ? D.period.slice(0, 4) : String(Number(D.period.slice(5, 7)));
    const kids = [
      h("div", { class: "chip room", a: "d", d: 0 }, icon("conv"), D.room),
      ME ? h("div", { class: "cover-me", a: "l", d: 100 }, avatar(D.subject, 64), h("b", { text: ME })) : null,
      !YEAR ? h("p", { class: "small", a: "f", d: 160, text: D.period.slice(0, 4) + " 年" }) : null,
      h("h1", { class: "cover-year", a: "s", d: 200 }, h("span", { class: "ghost", "aria-hidden": "true", text: number }), number, YEAR ? null : h("small", { text: "月" })),
      h("p", { class: "cover-kind", a: "", d: 360, text: (GROUP ? "群聊" : "个人") + (YEAR ? "年度报告" : "月度报告") }),
      C.title ? h("p", { class: "cover-title", a: "", d: 500, text: "《" + C.title + "》" }) : null,
      C.subtitle ? h("p", { class: "cover-sub", a: "", d: 600, text: C.subtitle }) : null,
      h("div", { class: "credit", a: "f", d: 760 }, avatar(D.bot, 24), `${D.bot.name} 为${GROUP ? "你们" : "你"}整理`),
    ];
    const el = slide("night", kids, "cover");
    const lines = [
      `嗨，我是 ${D.bot.name}，${SPAN}的聊天我都记着呢`,
      GROUP ? `${SPAN}你们一共说了 ${fmt(T.messages)} 句话，我数到手软` : `${SPAN}你说了 ${fmt(T.messages)} 句话，我一句没落下`,
      D.peak ? `${md(D.peak.date)}那天，消息多到我差点没接住` : "往上滑，好戏在后头",
      D.words && D.words[0] ? `偷偷剧透：「${D.words[0][0]}」出现了 ${fmt(D.words[0][1])} 次` : "再戳我一下试试？",
      "别戳啦，再戳要掉零件了！",
    ];
    const say = h("span", { class: "say" });
    const robot = h("button", { class: "robot", "aria-label": "小机器人" }, robotSvg(), say);
    let taps = 0;
    let timer = 0;
    robot.addEventListener("click", () => {
      say.textContent = lines[taps % lines.length];
      say.classList.add("show");
      robot.classList.remove("jump");
      void robot.offsetWidth;
      robot.classList.add("jump");
      buzz(15);
      taps += 1;
      if (taps % lines.length === 0) {
        const [x, y] = centerOf(robot);
        burst(x, y, { count: 70, speed: 9 });
      }
      clearTimeout(timer);
      timer = setTimeout(() => say.classList.remove("show"), 2600);
    });
    el.append(robot);
    return { name: "封面", el };
  }

  /** 开场数字：说了多少句话，以及几行好懂的换算。 */
  function pageNumbers() {
    const chars = T.chars || 0;
    const paper = chars < 800 ? ["不到一页 A4 纸"] : ["打印出来约 ", num(Math.round(chars / 800)), " 页 A4 纸"];
    const rows = GROUP ? [
      ["people", [num(T.members), " 位群友轮流冒泡"]],
      ["calendar", [num(T.days), " 天都有人在说话"]],
      ["pen", ["一共 ", num(chars), " 个字，", ...paper]],
    ] : [
      ["crown", ["占全群的 ", num(D.share, "p"), "，排第 ", h("b", { class: "num", text: String(D.rank) }), " 名"]],
      ["calendar", [num(T.days), " 天都有你的消息"]],
      ["pen", ["一共 ", num(chars), " 个字，", ...paper]],
    ];
    const media = Object.entries(T.media || {}).sort((a, b) => b[1] - a[1]).slice(0, 4);
    const units = { image: "张图片", sticker: "个表情包", voice: "条语音", video: "个视频", link: "条链接", music: "首音乐", file: "个文件", forward: "份聊天记录" };
    const special = [["1314", "一生一世"], ["520", "懂的都懂"], ["666", "六六六"], ["888", "发发发"], ["233", "笑出声"], ["1024", "程序员狂喜"], ["999", "久久久"]]
      .find(([key]) => String(T.messages).includes(key));
    const big = h("div", { class: "big", a: "s", d: 120 }, num(T.messages), h("small", { text: "句话" }));
    let taps = 0;
    big.addEventListener("click", () => {
      taps += 1;
      buzz(10);
      if (taps % 3 === 0) {
        confetti();
        toast(special ? `含 ${special[0]}，${special[1]}` : `${fmt(T.messages)} 句话，每一句都算数`);
      }
    });
    const kids = [
      kick("conv", GROUP ? `${SPAN}，我们一起说了` : `${SPAN}，你在群里说了`),
      h("div", { style: "position:relative" }, big, special ? h("span", { class: "sticker special a a-p", style: "--d:900ms", text: `含 ${special[0]}` }) : null),
      h("div", { class: "rows" }, rows.map(([name, line], k) => h("div", { class: "row", a: "l", d: 420 + k * 130 }, h("span", { class: "ico" }, icon(name)), h("span", {}, line)))),
      media.length ? h("div", { class: "media-row", a: "", d: 860 }, h("p", { class: "small", text: "还有" }),
        media.map(([kind, count]) => h("span", { class: "chip" }, h("b", { text: fmt(count) }), units[kind] || kind))) : null,
    ];
    return { name: "开场", el: slide("lime", kids, "numbers") };
  }

  /** 故事的开头：时段里记下的第一句话。 */
  function pageFirst() {
    const first = D.first_words;
    if (!first) return null;
    const bubble = chatBubble(first.text);
    const late = D.data_start > D.start;
    const kids = [
      kick("spark", "故事的开头"),
      h("h2", { class: "h1", a: "", d: 120 }, `${md(first.date)}，`, h("span", { class: "hl", text: first.time })),
      h("p", { class: "p sub", a: "", d: 220, text: GROUP ? `${SPAN}，群里的第一句话来自 ${first.name}` : `你在群里说了${SPAN}的第一句话` }),
      h("div", { class: "row", a: "l", d: 420, style: "align-items:flex-start;margin-top:18px" }, avatar(first, 40),
        h("div", { style: "min-width:0;flex:1" }, h("p", { class: "small", style: "margin:0 0 4px", text: first.name }), bubble.box)),
      late ? h("p", { class: "small", a: "f", d: 1300, style: "margin-top:26px", text: `我从 ${md(D.data_start)} 才开始记录，在那之前的故事，就当作是你们的秘密吧。` }) : null,
    ];
    let timer = 0;
    return {
      name: "第一句话", el: slide("ink", kids, "first"),
      enter() {
        bubble.reset();
        timer = setTimeout(bubble.show, REDUCED ? 0 : 1300);
      },
      leave() { clearTimeout(timer); },
    };
  }

  /** 聊天气泡：先显示正在输入，再换成原话。隐形的一份原话先占好位置，换字时页面不跳。 */
  function chatBubble(text) {
    const dots = () => h("span", { class: "typing" }, h("i"), h("i"), h("i"));
    const live = h("div", { class: "bubble" }, text);
    const box = h("div", { class: "say-box" }, h("div", { class: "bubble ghost", "aria-hidden": "true", text }), live);
    return {
      box,
      reset() { live.replaceChildren(dots()); },
      show() {
        live.replaceChildren(text);
        if (live.animate && !REDUCED) live.animate([{ transform: "scale(.86)", opacity: 0.4 }, { transform: "none", opacity: 1 }], { duration: 380, easing: "cubic-bezier(.34,1.56,.64,1)" });
      },
    };
  }

  /** 日历：年报是 12 个小月历，月报是一整张月历；点格子看当天条数。 */
  function pageCalendar() {
    const counts = D.calendar || {};
    const values = Object.values(counts);
    if (!values.length) return null;
    const most = Math.max(1, ...values);
    const today = D.generated.slice(0, 10);
    const level = (n) => (n ? Math.min(4, Math.ceil((n / most) * 4)) : 0);
    let index = 0;
    const cell = (day, withText) => {
      const key = iso(day);
      const n = counts[key] || 0;
      const classes = [];
      if (key < D.data_start || key > today) classes.push("pre");
      else if (n) classes.push("l" + level(n));
      if (D.peak && key === D.peak.date) classes.push("peak");
      const el = h("i", { class: classes.join(" "), "data-day": key, "data-n": null });
      el.dataset.count = String(n);
      el.style.setProperty("--i", String(index++));
      if (withText) {
        el.append(h("em", { text: String(day.getDate()) }));
        if (n) el.append(h("b", { text: n > 999 ? "999+" : String(n) }));
      }
      return el;
    };
    const blanks = (day) => Array.from({ length: (day.getDay() + 6) % 7 }, () => h("i", { class: "blank" }));
    let grid;
    if (YEAR) {
      const year = Number(D.period.slice(0, 4));
      grid = h("div", { class: "months", a: "f", d: 200 }, Array.from({ length: 12 }, (_, month) => {
        const first = new Date(year, month, 1);
        const days = new Date(year, month + 1, 0).getDate();
        return h("div", { class: "month" }, h("b", { text: `${month + 1} 月` }),
          h("div", { class: "days" }, blanks(first), Array.from({ length: days }, (_, k) => cell(new Date(year, month, k + 1), false))));
      }));
    } else {
      const first = dayOf(D.start);
      const days = new Date(first.getFullYear(), first.getMonth() + 1, 0).getDate();
      grid = h("div", { class: "mcal", a: "f", d: 200 }, "一二三四五六日".split("").map((w) => h("i", { class: "head", text: w })),
        blanks(first), Array.from({ length: days }, (_, k) => cell(new Date(first.getFullYear(), first.getMonth(), k + 1), true)));
    }
    grid.addEventListener("click", (event) => {
      const target = event.target.closest("[data-day]");
      if (!target) return;
      const key = target.dataset.day;
      const n = Number(target.dataset.count);
      if (key < D.data_start) toast(`${md(key)} · 那时我还没开始记录`);
      else if (key > today) toast(`${md(key)} · 还没到呢`);
      else if (D.peak && key === D.peak.date) {
        const [x, y] = centerOf(target);
        burst(x, y, { count: 40, speed: 6 });
        toast(`${md(key)} · ${fmt(n)} 条，最热闹的一天`);
      } else toast(n ? `${md(key)} · ${fmt(n)} 条` : `${md(key)} · 静悄悄`);
    });
    const begin = D.data_start > D.start ? D.data_start : D.start;
    const finish = D.end < today ? D.end : today;
    const recorded = Math.max(1, Math.round((dayOf(finish) - dayOf(begin)) / 86400000) + 1);
    const streak = D.streak;
    const late = D.data_start > D.start;
    const ahead = D.end > today;
    const blank = late && ahead ? "没记录 / 还没到" : late ? "还没开始记录" : ahead ? "还没到" : "";
    const kids = [
      kick("calendar", YEAR ? "年历" : "月历"),
      h("h2", { class: "h1", a: "", d: 80 }, num(T.days), GROUP ? " 天，群里有人在说话" : " 天，你在群里出现"),
      h("p", { class: "p sub", a: "", d: 160 }, `在我记录的 ${recorded} 天里，有 ${pct(Math.min(1, T.days / recorded))} 的日子${GROUP ? "不冷场" : "有你"}`,
        streak ? `；最长连续 ${streak.days} 天（${dot(streak.from)}–${dot(streak.to)}）` : ""),
      grid,
      h("div", { class: "legend", a: "f", d: 900 }, h("span", { text: "少" }), [1, 2, 3, 4].map((n) => h("i", { style: `background:var(--l${n})` })),
        h("span", { text: "多" }), blank ? [h("i", { style: "box-shadow:inset 0 0 0 1px var(--line)" }), h("span", { text: blank })] : null),
    ];
    return { name: "日历", el: slide("night", kids, "calendar") };
  }

  /** 最热闹的一天：日期、条数、当天 24 小时和模型写的那天发生了什么。 */
  function pagePeak() {
    const peak = D.peak;
    if (!peak || peak.count < 2) return null;
    const story = (D.stories || []).find((item) => item.peak_day);
    const hours = peak.hours || [];
    const top = Math.max(1, ...hours);
    const active = hours.map((n, hour) => (n ? hour : -1)).filter((hour) => hour >= 0);
    const busiest = hours.indexOf(Math.max(...hours));
    const fallback = active.length > 1 ? `那天从 ${active[0]} 点一直聊到 ${active[active.length - 1]} 点，${busiest} 点最密集。` : `那天的消息都挤在 ${busiest} 点。`;
    const date = h("span", { class: "big", a: "s", d: 120, text: dot(peak.date) });
    date.addEventListener("click", () => {
      const [x, y] = centerOf(date);
      burst(x, y, { count: 60, speed: 8 });
      buzz([10, 30, 10]);
    });
    const kids = [
      kick("fire", "最热闹的一天"),
      h("div", { class: "peak-date" }, date, h("span", { class: "chip solid", a: "p", d: 420, text: "周" + peak.weekday }),
        peak.holiday ? h("span", { class: "chip", a: "p", d: 520, text: peak.holiday }) : null),
      h("p", { class: "h2", a: "", d: 300, style: "margin-top:12px" }, GROUP ? [num(peak.count), " 条消息刷屏"] : ["你一口气发了 ", num(peak.count), " 条"]),
      h("div", { class: "hours", "aria-hidden": "true" }, hours.map((n, hour) => {
        const bar = h("i", { class: hour === busiest ? "top" : "" });
        bar.style.setProperty("--h", Math.max(3, (n / top) * 100) + "%");
        bar.style.setProperty("--i", String(hour));
        return bar;
      })),
      h("div", { class: "axis" }, ["0", "6", "12", "18", "24"].map((label) => h("span", { text: label }))),
      h("p", { class: "p", a: "", d: 700, style: "margin-top:14px", text: story ? story.peak_day : fallback }),
      GROUP && peak.top && peak.top.length ? h("div", { a: "", d: 860 }, h("p", { class: "small", text: "那天的主角" }),
        h("div", { class: "cast" }, peak.top.map((person) => h("div", { class: "who" }, avatar(person, 44), h("span", { text: person.name }), h("span", { class: "small", text: fmt(person.count) + " 条" }))))) : null,
    ];
    return { name: "最热闹的一天", el: slide("coral", kids, "peak") };
  }

  /** 作息：24 小时的环形图、作息人设、深夜和清晨之最。 */
  function pageClock() {
    const persona = D.persona_time || {};
    const hours = D.hours || [];
    const top = Math.max(1, ...hours);
    const nightish = persona.key === "night" || persona.key === "late" || !!D.night;
    const svg = s("svg", { class: "clock", viewBox: "0 0 240 240", "aria-hidden": "true" },
      s("circle", { class: "ring", cx: 120, cy: 120, r: 40 }), s("circle", { class: "ring", cx: 120, cy: 120, r: 112, "stroke-dasharray": "2 5" }));
    hours.forEach((n, hour) => {
      const angle = (hour / 24) * Math.PI * 2 - Math.PI / 2;
      const inner = 46;
      const outer = inner + 6 + (n / top) * 58;
      const line = s("line", {
        class: "h" + (hour === persona.peak_hour ? " top" : ""), pathLength: 1,
        x1: (120 + Math.cos(angle) * inner).toFixed(1), y1: (120 + Math.sin(angle) * inner).toFixed(1),
        x2: (120 + Math.cos(angle) * outer).toFixed(1), y2: (120 + Math.sin(angle) * outer).toFixed(1),
      });
      line.style.setProperty("--i", String(hour));
      svg.append(line);
    });
    [[0, "0"], [6, "6"], [12, "12"], [18, "18"]].forEach(([hour, label]) => {
      const angle = (hour / 24) * Math.PI * 2 - Math.PI / 2;
      svg.append(s("text", { x: (120 + Math.cos(angle) * 124).toFixed(1), y: (120 + Math.sin(angle) * 124).toFixed(1) }, label));
    });
    svg.append(s("text", { class: "mid", x: 120, y: 116 }, String(persona.peak_hour)), s("text", { class: "mid2", x: 120, y: 138 }, "点最活跃"));
    const moon = h("button", { class: "moon", "aria-label": nightish ? "月亮" : "太阳" }, icon(nightish ? "moon" : "sun"));
    const moment = D.night || D.late;
    const weekdays = D.weekdays || [];
    const weekTop = Math.max(1, ...weekdays);
    const busiestDay = weekdays.indexOf(Math.max(...weekdays));
    const kids = [
      kick("clock", GROUP ? "群聊作息" : "你的作息"),
      h("div", { class: "persona-title", a: "", d: 80 }, moon, h("h2", { class: "h1", style: "margin:0", text: persona.label })),
      h("p", { class: "p sub", a: "", d: 160, text: `${persona.line}。` }),
      h("div", { a: "s", d: 220 }, svg),
      moment ? h("div", { class: "moment", a: "", d: 900 },
        h("p", { class: "small" }, icon("moon"), D.night ? `凌晨 ${moment.time}，${GROUP ? moment.name : "你"}还在说` : `最晚的一条在 ${moment.time}，来自${GROUP ? " " + moment.name : "你"}`),
        h("div", { class: "bubble soft", text: moment.text })) : null,
      D.dawn ? h("p", { class: "small", a: "", d: 1050, style: "margin-top:10px" }, `最早的一条在清晨 ${D.dawn.time}，${GROUP ? D.dawn.name : "你"}说：「${D.dawn.text}」`) : null,
      h("div", { class: "week", a: "", d: 1100 }, weekdays.map((n, k) => {
        const bar = h("i", { class: k === busiestDay ? "top" : "" });
        bar.style.setProperty("--h", Math.max(4, (n / weekTop) * 100) + "%");
        bar.style.setProperty("--i", String(k));
        return h("div", {}, bar, "周" + "一二三四五六日"[k]);
      })),
      C.rhythm ? h("p", { class: "p", a: "", d: 1200, style: "margin-top:8px", text: C.rhythm }) : null,
    ];
    const el = slide("ink", kids, "clock");
    if (nightish) {
      const random = rng("stars" + D.period);
      for (let k = 0; k < 26; k++) {
        const star = h("i", { class: "star", "aria-hidden": "true" });
        star.style.cssText = `left:${(random() * 100).toFixed(1)}%;top:${(random() * 70).toFixed(1)}%;--t:${(2 + random() * 3).toFixed(1)}s;--w:${(-random() * 3).toFixed(1)}s`;
        el.append(star);
      }
    }
    moon.addEventListener("click", () => {
      buzz(12);
      const streak = h("i", { class: "shoot", "aria-hidden": "true" });
      streak.style.cssText = `right:${Math.round(Math.random() * 30)}%;top:${Math.round(8 + Math.random() * 20)}%`;
      el.append(streak);
      setTimeout(() => streak.remove(), 1200);
      toast(nightish ? (D.night ? `嘘，凌晨 ${D.night.time} 还有人醒着` : "许个愿吧") : "早睡早起，身体好");
    });
    return { name: "作息", el };
  }

  /** 关键词：模型挑的关键词、词云、口头禅和最常用的表情。 */
  function pageWords() {
    const words = (D.words || []).slice(0, 26);
    const keyword = (C.keyword && C.keyword.word) || (words[0] && words[0][0]);
    if (!keyword) return null;
    const cloud = h("div", { class: "cloud", a: "f", d: 260 });
    const counts = words.map((item) => item[1]);
    const most = Math.max(1, ...counts);
    const least = Math.min(most, ...counts);
    const colors = ["var(--fg)", "var(--acc2)", "#ffffff"];
    const spans = words.map(([word, count], k) => {
      const span = h("span", { text: word });
      const weight = Math.sqrt((count - least) / Math.max(1, most - least));
      span.style.fontSize = Math.round(13 + weight * 25) + "px";
      span.style.color = k < 3 ? "var(--fg)" : colors[k % colors.length];
      span.style.setProperty("--o", (0.62 + weight * 0.38).toFixed(2));
      span.style.setProperty("--i", String(k));
      span.dataset.word = word;
      span.dataset.count = String(count);
      return span;
    });
    cloud.append(...spans);
    cloud.addEventListener("click", (event) => {
      const span = event.target.closest("span[data-word]");
      if (!span) return;
      span.classList.remove("pop");
      void span.offsetWidth;
      span.classList.add("pop");
      const word = span.dataset.word;
      let best = null;
      for (const period of D.periods || []) {
        const value = (period.trend || {})[word] || 0;
        if (value && (!best || value > best[1])) best = [period.label, value];
      }
      toast(`「${word}」出现了 ${fmt(span.dataset.count)} 次` + (best ? `，${best[0]}最多` : ""));
    });
    const catchphrase = D.catchphrase;
    let echo = null;
    if (catchphrase) {
      echo = h("button", { class: "chip solid", "aria-label": "口头禅" }, icon("echo"), `口头禅「${catchphrase.text}」× ${fmt(catchphrase.count)}`);
      echo.addEventListener("click", () => {
        buzz([8, 40, 8, 40, 8]);
        const box = echo.getBoundingClientRect();
        for (let k = 0; k < 6; k++) {
          const clone = h("span", { class: "echo-fly", text: catchphrase.text });
          clone.style.cssText = `left:${box.left + box.width / 2 - 20}px;top:${box.top}px;--fx:${Math.round((Math.random() - 0.5) * 240)}px;--fy:${Math.round(-60 - Math.random() * 180)}px;--fr:${Math.round((Math.random() - 0.5) * 40)}deg;animation-delay:${k * 70}ms;position:fixed;color:var(--fg)`;
          slideOf(echo).append(clone);
          setTimeout(() => clone.remove(), 1200 + k * 70);
        }
        toast("人类复读机，启动！");
      });
    }
    const emoji = (D.emoji || [])[0];
    const kids = [
      kick("spark", `${SPAN}的关键词`),
      h("p", { class: "keyword", a: "s", d: 100, text: keyword }),
      C.keyword && C.keyword.reason ? h("p", { class: "p", a: "", d: 220, text: C.keyword.reason }) : null,
      cloud,
      h("div", { a: "", d: 1100 }, echo, emoji ? h("span", { class: "chip" }, `最爱用的表情 ${emoji[0]} × ${fmt(emoji[1])}`) : null),
    ];
    return { name: "关键词", el: slide("sky", kids, "words"), ready: () => layoutCloud(cloud, spans) };
  }

  /** 词云排版：从中心按螺旋找空位，放不下的词藏起来。 */
  function layoutCloud(box, spans) {
    const width = box.clientWidth;
    const height = box.clientHeight;
    if (!width) return;
    const placed = [];
    for (const span of spans) {
      span.style.display = "";
      const w = span.offsetWidth + 8;
      const tall = span.offsetHeight + 4;
      let done = false;
      for (let t = 0; t < 900 && !done; t++) {
        const theta = t * 0.28;
        const radius = 2.6 * theta;
        const x = width / 2 + radius * Math.cos(theta) * (width / height) * 0.82 - w / 2;
        const y = height / 2 + radius * Math.sin(theta) - tall / 2;
        if (x < 0 || y < 0 || x + w > width || y + tall > height) continue;
        if (placed.some((p) => x < p.x + p.w && x + w > p.x && y < p.y + p.h && y + tall > p.y)) continue;
        placed.push({ x, y, w, h: tall });
        span.style.setProperty("--x", x.toFixed(1) + "px");
        span.style.setProperty("--y", y.toFixed(1) + "px");
        done = true;
      }
      if (!done) span.style.display = "none";
    }
  }

  /** 话痨榜：前三名领奖台和第四到第十名。 */
  function pageLeaders() {
    const leaders = D.leaders || [];
    if (leaders.length < 2) return null;
    const order = [leaders[1], leaders[0], leaders[2]];
    const heights = [86, 116, 64];
    const podium = h("div", { class: "podium" }, order.map((person, k) => {
      if (!person) return h("div");
      const step = h("div", { class: "step", text: String([2, 1, 3][k]) });
      step.style.setProperty("--h", heights[k] + "px");
      step.style.setProperty("--d", [300, 120, 480][k] + "ms");
      return h("div", { class: "col", a: "", d: [500, 300, 680][k] }, avatar(person), h("div", { class: "name", text: person.name }),
        h("div", { class: "cnt", text: `${fmt(person.count)} 条 · ${pct(person.share)}` }), step);
    }));
    const most = leaders[0].count || 1;
    const ranks = h("div", { class: "ranks" }, leaders.slice(3, 10).map((person, k) => {
      const line = h("i");
      line.style.setProperty("--w", Math.max(4, (person.count / most) * 100) + "%");
      line.style.setProperty("--d", 900 + k * 80 + "ms");
      return h("div", { class: "r", a: "l", d: 800 + k * 80 }, h("em", { text: String(k + 4) }), avatar(person, 28),
        h("div", { class: "line" }, h("span", { text: person.name }), line), h("b", { text: fmt(person.count) }));
    }));
    const gap = leaders[0].count >= leaders[1].count * 2;
    const kids = [
      kick("crown", "话痨榜"),
      h("h2", { class: "h1", a: "", d: 80 }, h("span", { class: "hl", text: leaders[0].name }), YEAR ? " 拿下年度话痨王" : " 拿下本月话痨王"),
      h("div", { style: "position:relative" }, podium, gap ? h("span", { class: "sticker gap-sticker a a-p", style: "--d:1300ms", text: "断层第一" }) : null),
      ranks,
    ];
    return { name: "话痨榜", el: slide("amber", kids, "leaders") };
  }

  /** 个人的说话风格：和全群平均对照。 */
  function pageStyle() {
    const mine = D.style;
    const group = D.group_style;
    if (!mine || !group) return null;
    const label = mine.avg >= Math.max(25, group.avg * 1.6) ? ["长文输出型", "一开口就是小作文，信息量拉满"]
      : mine.short >= 0.55 ? ["短句连发型", "一句话分三条发，节奏感满分"]
        : mine.question >= 0.2 ? ["灵魂提问型", "问号是你最常用的标点"]
          : mine.laugh >= 0.15 ? ["气氛担当型", "哈哈声里藏着群聊一半的快乐"]
            : mine.exclaim >= 0.15 ? ["情绪饱满型", "感叹号用得比谁都真诚"]
              : ["稳定输出型", "不急不躁，说一句是一句"];
    const rows = [["平均字数", mine.avg, group.avg, "d"], ["短句", mine.short, group.short, "p"], ["提问", mine.question, group.question, "p"],
      ["感叹", mine.exclaim, group.exclaim, "p"], ["哈哈", mine.laugh, group.laugh, "p"]];
    const longest = D.longest;
    const kids = [
      kick("pen", "说话风格"),
      h("h2", { class: "h1", a: "", d: 80, text: label[0] }),
      h("p", { class: "p sub", a: "", d: 160, text: label[1] }),
      h("div", { class: "versus-legend", a: "f", d: 240 }, h("span", {}, h("i"), "你"), h("span", {}, h("i", { class: "g" }), "全群平均")),
      h("div", { class: "versus" }, rows.map(([name, me, all, kind], k) => {
        const top = Math.max(me, all) || 1;
        const bar = (value, cls) => {
          const el = h("i", { class: cls, text: kind === "p" ? pct(value) : value.toFixed(1) });
          el.style.setProperty("--w", Math.max(12, (value / top) * 100) + "%");
          el.style.setProperty("--d", 400 + k * 110 + "ms");
          return el;
        };
        return h("div", { class: "v", a: "l", d: 300 + k * 110 }, h("span", { text: name }), h("div", { class: "bars" }, bar(me, ""), bar(all, "g")));
      })),
      longest && longest.chars > 20 ? h("div", { class: "card", a: "", d: 1000 }, h("p", { class: "small", style: "margin:0 0 6px" }, `最长的一条有 ${fmt(longest.chars)} 字 · ${md(longest.date)}`),
        h("p", { class: "p", style: "margin:0", text: longest.text })) : null,
    ];
    return { name: "说话风格", el: slide("amber", kids, "style") };
  }

  /** 群聊颁奖典礼：卡片先盖着，进页后一张张翻开。 */
  function pageAwards() {
    const awards = (D.awards || []).slice(0, 6);
    if (!awards.length) return null;
    const lines = C.awards || {};
    const cards = awards.map((award, k) => {
      const card = h("div", { class: "award", a: "p", d: 200 + k * 90, role: "button", "aria-label": award.title },
        h("div", { class: "face front" }, icon(award.icon), h("b", { text: award.title }), h("em", { text: "?" })),
        h("div", { class: "face back" }, h("div", { class: "t" }, h("span", { text: award.title }), h("span", { class: "val", text: `${fmt(award.value)} ${award.unit}` })),
          who(award, 30), h("p", { text: lines[award.id] || "" })));
      card.addEventListener("click", () => {
        card.classList.toggle("flip");
        buzz(8);
        if (card.classList.contains("flip")) {
          const [x, y] = centerOf(card);
          burst(x, y, { count: 24, speed: 5 });
        }
      });
      return card;
    });
    const wins = {};
    for (const award of awards) wins[award.name] = (wins[award.name] || 0) + 1;
    const slam = Object.entries(wins).find(([, count]) => count >= 3);
    const timers = [];
    const kids = [
      kick("crown", `${YEAR ? "年度" : "本月"}群聊颁奖典礼`),
      h("h2", { class: "h1", a: "", d: 80, text: `${awards.length} 个奖项，花落谁家？` }),
      h("p", { class: "small", a: "f", d: 160, text: "卡片会自己翻开，也可以点一下" }),
      h("div", { class: "awards" }, cards),
      slam ? h("p", { class: "chip solid slam", a: "p", d: 600 + awards.length * 420, text: `大满贯：${slam[0]} 一人拿下 ${slam[1]} 个奖` }) : null,
    ];
    return {
      name: "颁奖典礼", el: slide("night", kids, "awards"),
      enter() {
        cards.forEach((card, k) => timers.push(setTimeout(() => card.classList.add("flip"), REDUCED ? 0 : 900 + k * 420)));
      },
      leave() {
        timers.splice(0).forEach(clearTimeout);
        cards.forEach((card) => card.classList.remove("flip"));
      },
    };
  }

  /** 个人成就墙：解锁的亮着，没解锁的灰着并写出差什么。 */
  function pageBadges() {
    const badges = D.badges || [];
    if (!badges.length) return null;
    const earned = badges.filter((badge) => badge.earned).length;
    const grid = h("div", { class: "badges" }, badges.map((badge, k) => {
      const el = h("button", { class: "badge" + (badge.earned ? " got" : ""), a: "p", d: 260 + k * 60 },
        h("i", {}, icon(badge.icon), badge.earned ? null : icon("lock", "lock")), h("span", { text: badge.title }));
      el.style.setProperty("--d", 260 + k * 60 + "ms");
      el.addEventListener("click", () => {
        buzz(8);
        toast(badge.earned ? `${badge.title}：${badge.detail}` : `「${badge.title}」还没解锁，目前 ${badge.detail}`);
        if (badge.earned) {
          const [x, y] = centerOf(el);
          burst(x, y, { count: 20, speed: 4 });
        }
      });
      return el;
    }));
    const won = D.awards || [];
    const lines = C.awards || {};
    const kids = [
      kick("star", "成就墙"),
      h("h2", { class: "h1", a: "", d: 80 }, "解锁了 ", h("span", { class: "hl" }, num(earned)), ` / ${badges.length} 个成就`),
      h("p", { class: "small", a: "f", d: 160, text: "点开每个徽章看看细节" }),
      grid,
      won.length ? h("div", { a: "", d: 1100, style: "margin-top:16px" },
        h("p", { class: "small", text: `还在群聊颁奖里拿了 ${won.length} 个奖，点开看颁奖词` }),
        h("div", { class: "prizes" }, won.map((award) => {
          // 奖项只摆标题和数字，颁奖词点开再看，几个奖也能和徽章一起放进一屏
          const el = h("button", { class: "prize" }, icon("crown"), h("b", { text: award.title }),
            h("span", { text: `${fmt(award.value)} ${award.unit}` }));
          el.addEventListener("click", () => {
            buzz(8);
            toast(lines[award.id] ? `${award.title}：${lines[award.id]}` : award.title);
          });
          return el;
        }))) : null,
    ];
    return { name: "成就墙", el: slide("night", kids, "badges") };
  }

  /** 群聊关系网：发言最多的几个人围成一圈，连线越粗互动越多。 */
  function pageNetwork() {
    const net = D.network;
    if (!net) return null;
    const box = h("div", { class: "net", a: "f", d: 120 });
    const best = (D.pairs || [])[0];
    const kids = [
      kick("people", "关系网"),
      h("h2", { class: "h1", a: "", d: 80, text: "谁和谁最聊得来" }),
      box,
      best ? h("div", { class: "card pair", a: "", d: 1300 }, h("div", { class: "avs" }, avatar(best.a, 46), avatar(best.b, 46)),
        h("div", {}, h("b", { text: `${best.a.name} 和 ${best.b.name}` }), h("p", { class: "small", style: "margin:2px 0 0", text: `最佳拍档 · @ 了 ${best.mentions} 次 · 接话 ${best.replies} 次` }))) : null,
      C.interaction ? h("p", { class: "p", a: "", d: 1450, style: "margin-top:12px", text: C.interaction }) : null,
    ];
    return { name: "关系网", el: slide("teal", kids, "network"), ready: () => layoutNetwork(box, net) };
  }

  /** 关系网排版：成员等分放在圆上，连线向圆心弯一点。 */
  function layoutNetwork(box, net) {
    box.replaceChildren();
    const width = box.clientWidth;
    const height = box.clientHeight;
    if (!width) return;
    const nodes = net.nodes;
    const most = Math.max(1, ...nodes.map((node) => node.count));
    const heaviest = Math.max(1, ...net.edges.map((edge) => edge[2]));
    const radius = Math.min(width, height) / 2 - 34;
    const cx = width / 2;
    const cy = height / 2;
    const points = nodes.map((_, k) => {
      const angle = -Math.PI / 2 + (k / nodes.length) * Math.PI * 2;
      return [cx + Math.cos(angle) * radius * (width > height ? 1.22 : 1), cy + Math.sin(angle) * radius];
    });
    const svg = s("svg", { "aria-hidden": "true" });
    net.edges.forEach(([left, right, weight], k) => {
      const [x1, y1] = points[left];
      const [x2, y2] = points[right];
      const mx = (x1 + x2) / 2 + (cx - (x1 + x2) / 2) * 0.35;
      const my = (y1 + y2) / 2 + (cy - (y1 + y2) / 2) * 0.35;
      const path = s("path", { d: `M${x1.toFixed(1)} ${y1.toFixed(1)}Q${mx.toFixed(1)} ${my.toFixed(1)} ${x2.toFixed(1)} ${y2.toFixed(1)}`, class: k === 0 ? "best" : "" });
      path.style.strokeWidth = (1.4 + (weight / heaviest) * 6).toFixed(1);
      path.style.setProperty("--i", String(k));
      svg.append(path);
    });
    box.append(svg);
    svg.querySelectorAll("path").forEach((path) => path.style.setProperty("--len", Math.ceil(path.getTotalLength() + 2)));
    nodes.forEach((node, k) => {
      const size = Math.round(30 + Math.sqrt(node.count / most) * 22);
      const el = h("div", { class: "node" }, avatar(node, size), h("span", { text: node.name }));
      el.style.setProperty("--x", points[k][0].toFixed(1) + "px");
      el.style.setProperty("--y", points[k][1].toFixed(1) + "px");
      el.style.setProperty("--size", size + "px");
      el.style.setProperty("--i", String(k));
      box.append(el);
    });
  }

  /** 个人的聊天搭子：最佳搭子和四个方向各是谁。 */
  function pageFriends() {
    const friends = D.friends || {};
    const pair = (D.pairs || [])[0];
    const keys = [["mention_out", "你最常 @ 的人"], ["mention_in", "最常 @ 你的人"], ["reply_to", "你最常接谁的话"], ["reply_from", "最常接你话的人"]]
      .filter(([key]) => friends[key]);
    if (!pair && !keys.length) return null;
    const other = pair ? pair.b : null;
    const kids = [
      kick("people", "聊天搭子"),
      h("h2", { class: "h1", a: "", d: 80 }, other ? ["你和 ", h("span", { class: "hl", text: other.name }), " 最聊得来"] : "你的聊天搭子们"),
      pair ? h("div", { class: "card pair", a: "", d: 220 }, h("div", { class: "avs" }, avatar(D.subject, 46), avatar(other, 46)),
        h("div", {}, h("b", { text: "最佳搭子" }), h("p", { class: "small", style: "margin:2px 0 0", text: `互相 @ ${pair.mentions} 次 · 接话 ${pair.replies} 次` }))) : null,
      keys.length ? h("div", { class: "friends" }, keys.map(([key, label], k) => h("div", { class: "card", a: "s", d: 420 + k * 110 },
        h("p", { class: "small", text: label }), who(friends[key], 32), h("p", { class: "small", style: "margin:6px 0 0" }, h("b", { text: fmt(friends[key].count) }), " 次")))) : null,
      C.interaction ? h("p", { class: "p", a: "", d: 900, style: "margin-top:14px", text: C.interaction }) : null,
    ];
    return { name: "聊天搭子", el: slide("teal", kids, "friends") };
  }

  /** 冷知识：最长冷场、复读链、消失的日子、表情和最长的一条。 */
  function pageFacts() {
    const items = [];
    const quote = (text) => h("q", { text });
    if (D.silence) {
      items.push(["ice", ["最长的一次冷场持续了 ", h("b", { text: D.silence.text }), `，最后是 ${D.silence.breaker.name} 打破了沉默：`, quote(D.silence.breaker.text)]]);
    }
    if (D.echo) items.push(["echo", ["最长的复读链：", quote(D.echo.text), `，${D.echo.people} 个人接力复读`]]);
    if (D.absence) items.push(["moon", ["你曾经消失了 ", h("b", { text: String(D.absence.days) }), " 天，回来的第一句是：", quote(D.absence.back.text)]]);
    const emoji = (D.emoji || [])[0];
    if (emoji && emoji[1] >= 3) items.push(["smile", [`最常用的表情是 ${emoji[0]}，一共用了 `, h("b", { text: fmt(emoji[1]) }), " 次"]]);
    if (GROUP && D.longest && D.longest.chars >= 60) items.push(["pen", ["最长的一条消息有 ", h("b", { text: fmt(D.longest.chars) }), ` 字，出自 ${D.longest.name} 之手`]]);
    const media = T.media || {};
    if ((media.sticker || 0) + (media.image || 0) >= 10) items.push(["image", [GROUP ? "大家一共发了 " : "你一共发了 ", h("b", { text: fmt((media.sticker || 0) + (media.image || 0)) }), " 张图和表情包"]]);
    if (items.length < 2) return null;
    const kids = [
      kick("spark", "冷知识"),
      h("h2", { class: "h1", a: "", d: 80, text: "还有一些，你可能没注意到" }),
      h("div", { class: "facts" }, items.slice(0, 4).map(([name, line], k) => h("div", { class: "card", a: "l", d: 260 + k * 160 },
        h("span", { class: "ico" }, icon(name)), h("p", {}, line)))),
    ];
    return { name: "冷知识", el: slide("pink", kids, "facts") };
  }

  /** 时光机：按月或按周的回忆卡，左右滑动。 */
  function pageStories() {
    const stories = D.stories || [];
    if (!stories.length) return null;
    const reel = h("div", { class: "reel", a: "r", d: 200 }, stories.map((story) => {
      const quote = (story.quotes || [])[0];
      return h("article", { class: "story" },
        h("header", {}, h("b", { text: story.label }), h("span", { text: `${dot(story.from)}–${dot(story.to)} · ${fmt(story.count)} 条` })),
        story.mood ? h("span", { class: "chip", text: story.mood }) : null,
        h("h3", { text: story.title || (story.words && story.words.length ? story.words.slice(0, 3).join(" · ") : story.label) }),
        story.summary ? h("p", { text: story.summary }) : null,
        story.topics && story.topics.length ? h("div", {}, story.topics.map((topic) => h("span", { class: "chip", text: "#" + topic }))) : null,
        story.highlight ? h("div", { class: "hi" }, icon("spark"), h("span", { text: story.highlight })) : null,
        quote ? h("blockquote", {}, h("b", { text: quote.name }), `：「${quote.text}」`) : null);
    }));
    const dots = h("div", { class: "dots" }, stories.map((_, k) => h("i", { class: k ? "" : "cur" })));
    reel.addEventListener("scroll", () => {
      const width = reel.firstChild ? reel.firstChild.offsetWidth + 12 : 1;
      const current = clamp(Math.round(reel.scrollLeft / width), 0, stories.length - 1);
      [...dots.children].forEach((dotEl, k) => dotEl.classList.toggle("cur", k === current));
    }, { passive: true });
    const kids = [
      kick("book", YEAR ? "逐月足迹" : "每周故事"),
      h("h2", { class: "h1", a: "", d: 80, text: YEAR ? "一个月一个月，翻回去看看" : "一周一周，翻回去看看" }),
      stories.length > 1 ? h("p", { class: "small", a: "f", d: 160, text: `${stories.length} 段回忆，左右滑动` }) : null,
      reel,
      stories.length > 1 ? dots : null,
    ];
    return { name: YEAR ? "逐月足迹" : "每周故事", el: slide("paper", kids, "stories") };
  }

  /** 金句：模型从核对过的原话里挑几句，像聊天一样一条条冒出来。 */
  function pageQuotes() {
    const quotes = (C.quotes || []).slice(0, 5);
    if (!quotes.length) return null;
    const bubbles = [];
    const rows = quotes.map((quote, k) => {
      const bubble = chatBubble(quote.text);
      bubbles.push(bubble);
      return h("div", { class: "quote", a: "l", d: 200 + k * 520 }, avatar(quote, 36),
        h("div", { style: "min-width:0" }, h("p", { class: "meta", text: `${quote.name} · ${md(quote.date)}` }), bubble.box,
          quote.comment ? h("p", { class: "note", text: "—— " + quote.comment }) : null));
    });
    const timers = [];
    const kids = [
      kick("quote", `${YEAR ? "年度" : "本月"}金句`),
      h("h2", { class: "h1", a: "", d: 80, text: "这些话，值得被记住" }),
      h("div", { class: "quotes" }, rows),
    ];
    return {
      name: "金句", el: slide("violet", kids, "quotes"),
      enter() {
        bubbles.forEach((bubble, k) => {
          bubble.reset();
          timers.push(setTimeout(bubble.show, REDUCED ? 0 : 900 + k * 520));
        });
      },
      leave() { timers.splice(0).forEach(clearTimeout); },
    };
  }

  /** 群聊：写成一本书；个人：一张人设卡。 */
  function pagePersona() {
    const persona = C.persona || {};
    if (GROUP) {
      const book = h("div", { class: "book", role: "button", "aria-label": "年度之书" },
        h("div", { class: "cover-face" }, h("small", { text: `${D.room} · ${D.label}` }), h("h3", { text: C.title || D.room }),
          C.subtitle ? h("p", { text: C.subtitle }) : null,
          h("div", { class: "chips" }, (C.tags || []).map((tag) => h("span", { class: "chip", text: tag }))), pixelBlob("book" + D.period, 8, "rgba(0,0,0,.22)")),
        h("div", { class: "pages" }));
      book.querySelector(".cover-face svg").setAttribute("class", "pix");
      book.addEventListener("click", () => {
        book.classList.toggle("open");
        buzz(10);
        const [x, y] = centerOf(book);
        burst(x, y, { count: 30, speed: 5 });
      });
      const kids = [
        kick("book", `如果把${SPAN}写成一本书`),
        h("div", { class: "book-stage", a: "s", d: 160 }, book),
        persona.name ? h("p", { class: "chip solid", a: "p", d: 600, text: "群人设 · " + persona.name }) : null,
        persona.desc ? h("p", { class: "p sub", a: "", d: 700, text: persona.desc }) : null,
        C.narrative ? h("p", { class: "p", a: "", d: 800, text: C.narrative }) : null,
      ];
      return { name: "年度之书", el: slide("night", kids, "book") };
    }
    const serial = "NO." + String(hash(ME + D.period) % 100000).padStart(5, "0");
    const card = h("div", { class: "idcard", a: "s", d: 160 },
      h("span", { class: "serial", text: serial }),
      h("div", { class: "top" }, avatar(D.subject, 56), h("div", {}, h("b", { text: ME }), h("span", { text: `${D.room} · ${D.label}` }))),
      h("p", { class: "role", text: persona.name || (D.persona_time || {}).label || "群友" }),
      persona.desc ? h("p", { class: "desc", text: persona.desc }) : null,
      h("div", {}, (C.tags || []).map((tag) => h("span", { class: "chip", text: tag }))),
      h("div", { class: "stats" }, h("div", {}, h("b", { text: fmt(T.messages) }), h("span", { text: "条发言" })),
        h("div", {}, h("b", { text: fmt(T.days) }), h("span", { text: "天在线" })), h("div", {}, h("b", { text: "#" + D.rank }), h("span", { text: "群内排名" }))));
    card.addEventListener("pointermove", (event) => {
      const box = card.getBoundingClientRect();
      card.style.setProperty("--ry", (((event.clientX - box.left) / box.width - 0.5) * 16).toFixed(1) + "deg");
      card.style.setProperty("--rx", (-((event.clientY - box.top) / box.height - 0.5) * 12).toFixed(1) + "deg");
    });
    card.addEventListener("pointerleave", () => {
      card.style.setProperty("--rx", "0deg");
      card.style.setProperty("--ry", "0deg");
    });
    card.addEventListener("click", () => {
      const [x, y] = centerOf(card);
      burst(x, y, { count: 36, speed: 6 });
      buzz(10);
    });
    const kids = [
      kick("star", `${YEAR ? "年度" : "本月"}人设卡`),
      card,
      C.narrative ? h("p", { class: "p", a: "", d: 700, style: "margin-top:18px", text: C.narrative }) : null,
    ];
    return { name: "人设卡", el: slide("night", kids, "card") };
  }

  /** 一封信：模型以机器人口吻写的短信，逐字打出来。 */
  function pageLetter() {
    if (!C.letter) return null;
    const text = h("div", { class: "typed" }, C.letter);
    let stop = null;
    const kids = [
      kick("mail", GROUP ? "写给全体群友" : `写给 ${ME}`),
      h("div", { class: "letter", a: "", d: 120 }, robotStamp(),
        h("div", { class: "text" }, h("div", { class: "ghost", "aria-hidden": "true", text: C.letter }), text),
        h("p", { class: "sign", text: `—— ${D.bot.name} · ${D.generated.slice(0, 10).replace(/-/g, ".")}` })),
    ];
    return {
      name: "一封信", el: slide("paper", kids, "letter"),
      enter() {
        if (stop) {
          stop();
          return;
        }
        stop = typeOut(text, C.letter, 34, true);
      },
    };
  }

  /** 信纸角上的像素机器人邮票。 */
  function robotStamp() {
    const box = h("span", { class: "stamp", "aria-hidden": "true" });
    box.append(robotSvg());
    return box;
  }

  /** 结尾：一句话、长按封存、再看一遍和统计口径。 */
  function pageFinale() {
    const ring = s("svg", { viewBox: "0 0 100 100", "aria-hidden": "true" },
      s("circle", { class: "track", cx: 50, cy: 50, r: 46 }), s("circle", { class: "fill", cx: 50, cy: 50, r: 46, pathLength: 1 }));
    const fill = ring.lastChild;
    const core = h("span", { class: "core" }, "长按", h("br"), "封存" + (YEAR ? "这一年" : "这个月"));
    const seal = h("button", { class: "seal", "aria-label": "长按封存" }, ring, core);
    let start = 0;
    let frame = 0;
    let done = false;
    const progress = (value) => { fill.style.strokeDashoffset = String(1 - value); };
    const run = (now) => {
      const value = clamp((now - start) / 1400, 0, 1);
      progress(value);
      if (value >= 1) {
        done = true;
        seal.classList.remove("hold");
        seal.classList.add("done");
        core.replaceChildren("已封存", h("br"), D.label);
        fireworks();
        buzz([30, 40, 80]);
        toast(`${D.label}，已封存。${YEAR ? "明年见" : "下个月见"}`);
        return;
      }
      frame = requestAnimationFrame(run);
    };
    const hold = (event) => {
      event.preventDefault();
      if (done) {
        const [x, y] = centerOf(seal);
        burst(x, y, { count: 50, speed: 7 });
        return;
      }
      seal.classList.add("hold");
      start = performance.now();
      frame = requestAnimationFrame(run);
    };
    const release = () => {
      if (done) return;
      cancelAnimationFrame(frame);
      seal.classList.remove("hold");
      fill.style.transition = "stroke-dashoffset .4s";
      progress(0);
      setTimeout(() => { fill.style.transition = ""; }, 420);
    };
    seal.addEventListener("pointerdown", hold);
    seal.addEventListener("pointerup", release);
    seal.addEventListener("pointerleave", release);
    seal.addEventListener("pointercancel", release);
    seal.addEventListener("contextmenu", (event) => event.preventDefault());
    const again = h("button", { class: "btn main" }, icon("replay"), "再看一遍");
    again.addEventListener("click", () => go(0));
    const share = h("button", { class: "btn" }, icon("copy"), "复制链接");
    share.addEventListener("click", copyLink);
    const range = D.range || {};
    // 跨年失效时带上年份，免得年报的读者以为是今年；无有效期（本地独立文件）时省略失效提示
    const until = D.expires
      ? (D.expires.slice(0, 4) !== D.generated.slice(0, 4) ? D.expires.slice(0, 4) + " 年 " : "") + md(D.expires)
      : "";
    const expireNote = until ? `持有链接的人都能打开，${until}后失效。` : "";
    const kids = [
      h("p", { class: "kick", a: "d", style: "justify-content:center;display:flex" }, icon("spark"), D.label),
      h("h2", { class: "h1 center", a: "", d: 120, text: C.closing || (YEAR ? "明年，继续热闹" : "下个月，接着聊") }),
      h("p", { class: "p sub center", a: "", d: 220, text: GROUP ? "谢谢每一位冒泡的群友" : "谢谢你，让群里一直有声音" }),
      h("div", { a: "s", d: 360 }, seal),
      h("div", { class: "actions", a: "", d: 520 }, again, share),
      h("p", { class: "foot", a: "f", d: 700 },
        `统计 ${range.first || ""} 至 ${range.last || ""} 的 ${fmt(T.messages)} 条文字发言，AI 读了其中 ${fmt(D.sampled)} 条。`, h("br"),
        `内容由 AI 根据提供的聊天记录生成，仅供娱乐。${expireNote}`),
    ];
    return { name: "结尾", el: slide("night", kids, "finale") };
  }

  /** 复制当前地址，剪贴板不可用时退回选中复制。 */
  function copyLink() {
    const url = location.href.split("#")[0];
    const fallback = () => {
      const area = h("textarea", { style: "position:fixed;opacity:0;top:0;left:0" });
      area.value = url;
      document.body.append(area);
      area.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (error) { ok = false; }
      area.remove();
      toast(ok ? "链接已复制" : "复制不了，点右上角菜单分享吧");
    };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(url).then(() => toast("链接已复制"), fallback);
        return;
      }
    } catch (error) { /* 沙箱里没有剪贴板权限时走下面 */ }
    fallback();
  }

  /** 找到元素所在的那一页。 */
  function slideOf(el) {
    return el.closest(".slide") || stage;
  }

  // ---------------- 翻页 ----------------

  const pages = [];
  let current = 0;
  let busy = false;
  let flips = 0;
  let ui = null;
  let bar = null;
  let hint = null;
  let menu = null;

  /** 按报告种类拼出全部页面，没有数据的页自动跳过。 */
  function buildPages() {
    const builders = GROUP
      ? [pageCover, pageNumbers, pageFirst, pageCalendar, pagePeak, pageClock, pageWords, pageLeaders, pageAwards, pageNetwork, pageFacts, pageStories, pageQuotes, pagePersona, pageLetter, pageFinale]
      : [pageCover, pageNumbers, pageFirst, pageCalendar, pagePeak, pageClock, pageWords, pageStyle, pageBadges, pageFriends, pageFacts, pageStories, pageQuotes, pagePersona, pageLetter, pageFinale];
    for (const build of builders) {
      let page = null;
      try {
        page = build();
      } catch (error) {
        console.warn("页面没有生成", build.name, error);
      }
      if (!page) continue;
      page.el.setAttribute("aria-label", page.name);
      page.el.setAttribute("role", "region");
      stage.append(page.el);
      pages.push(page);
    }
  }

  /** 内容比一屏高时整体缩小到放得下。 */
  function fit(page) {
    const wrap = page.el.querySelector(".wrap");
    wrap.style.setProperty("--fit", "1");
    const style = getComputedStyle(page.el);
    const room = page.el.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom);
    const need = wrap.offsetHeight;
    if (need > room && room > 0) wrap.style.setProperty("--fit", Math.max(0.6, room / need).toFixed(3));
  }

  /** 排版和适配全部页面。 */
  function layoutAll() {
    for (const page of pages) {
      if (page.ready) page.ready();
      fit(page);
    }
  }

  /** 进入一页：开动入场动画、滚动数字和这一页自己的效果。 */
  function enter(page) {
    page.el.classList.add("on");
    page.el.setAttribute("aria-hidden", "false");
    runCounters(page.el);
    if (page.enter) page.enter();
  }

  /** 离开一页：复位，下次进来再播一遍。 */
  function leave(page) {
    page.el.classList.remove("on", "show");
    page.el.setAttribute("aria-hidden", "true");
    page.el.style.transform = "";
    page.el.style.opacity = "";
    if (page.leave) page.leave();
  }

  /** 翻到第 index 页：新页从下面（或上面）推进来，旧页退后变暗。 */
  function go(index) {
    index = clamp(index, 0, pages.length - 1);
    if (busy || index === current || !pages.length) return;
    const from = pages[current];
    const to = pages[index];
    const dir = index > current ? 1 : -1;
    busy = true;
    flips += 1;
    current = index;
    to.el.classList.add("show");
    to.el.style.zIndex = "3";
    from.el.style.zIndex = "2";
    enter(to);
    updateUi();
    const finish = () => {
      leave(from);
      from.el.style.zIndex = "";
      to.el.style.zIndex = "";
      busy = false;
    };
    if (REDUCED || !to.el.animate) {
      finish();
      return;
    }
    const easing = "cubic-bezier(.22,.8,.18,1)";
    const startFrom = from.el.style.transform || "translate3d(0,0,0)";
    const incoming = to.el.animate([{ transform: `translate3d(0,${dir * 100}%,0)` }, { transform: "translate3d(0,0,0)" }], { duration: 640, easing });
    from.el.animate([{ transform: startFrom, opacity: 1 }, { transform: `translate3d(0,${-dir * 22}%,0) scale(.92)`, opacity: 0.3 }], { duration: 640, easing, fill: "forwards" });
    let finished = false;
    const once = () => {
      if (finished) return;
      finished = true;
      from.el.getAnimations().forEach((animation) => animation.cancel());
      finish();
    };
    incoming.onfinish = once;
    setTimeout(once, 900);
  }

  /** 顶上的进度、按钮颜色、提示和桌面背景跟着当前页走。 */
  function updateUi() {
    const page = pages[current];
    const fg = page.el.style.getPropertyValue("--fg");
    const bg = page.el.style.getPropertyValue("--bg");
    ui.style.setProperty("--ui", fg);
    document.body.style.setProperty("--glow", bg);
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", bg);
    [...bar.children].forEach((button, k) => {
      button.classList.toggle("done", k < current);
      button.classList.toggle("cur", k === current);
    });
    hint.classList.toggle("off", current === pages.length - 1 || (flips > 3 && current > 0));
    if (menu) [...menu.querySelectorAll("li button")].forEach((button, k) => button.classList.toggle("cur", k === current));
  }

  /** 拖动时当前页跟着手指走一点，到头时阻力更大。 */
  function drag(dy) {
    const page = pages[current];
    const edge = (dy > 0 && current === 0) || (dy < 0 && current === pages.length - 1);
    page.el.style.transform = `translate3d(0,${(dy * (edge ? 0.12 : 0.3)).toFixed(1)}px,0)`;
  }

  /** 松手：拖得够远或够快就翻页，否则弹回原位。 */
  function release(dy, speed) {
    if ((dy < -56 || speed < -0.45) && current < pages.length - 1) return go(current + 1);
    if ((dy > 56 || speed > 0.45) && current > 0) return go(current - 1);
    const el = pages[current].el;
    const from = el.style.transform;
    el.style.transform = "";
    if (from && el.animate && !REDUCED) el.animate([{ transform: from }, { transform: "translate3d(0,0,0)" }], { duration: 380, easing: "cubic-bezier(.34,1.56,.64,1)" });
  }

  /** 触摸、滚轮、键盘三种翻页方式。 */
  function bindInput() {
    let touch = null;
    stage.addEventListener("touchstart", (event) => {
      if (event.touches.length !== 1) {
        touch = null;
        return;
      }
      const point = event.touches[0];
      touch = { x: point.clientX, y: point.clientY, t: performance.now(), mode: "", reel: !!event.target.closest(".reel") };
    }, { passive: true });
    stage.addEventListener("touchmove", (event) => {
      if (!touch) return;
      const point = event.touches[0];
      const dx = point.clientX - touch.x;
      const dy = point.clientY - touch.y;
      if (!touch.mode) {
        if (Math.abs(dx) < 8 && Math.abs(dy) < 8) return;
        touch.mode = Math.abs(dy) > Math.abs(dx) ? "v" : "h";
      }
      if (touch.mode === "v") {
        event.preventDefault();
        if (!busy) drag(dy);
      }
    }, { passive: false });
    const end = (event) => {
      if (!touch) return;
      const start = touch;
      touch = null;
      if (start.mode !== "v" || busy) return;
      const point = event.changedTouches[0];
      const dy = point.clientY - start.y;
      release(dy, dy / Math.max(1, performance.now() - start.t));
    };
    stage.addEventListener("touchend", end);
    stage.addEventListener("touchcancel", end);

    let total = 0;
    let quiet = 0;
    let lockUntil = 0;
    window.addEventListener("wheel", (event) => {
      if (menu && menu.classList.contains("open")) return;
      if (event.target.closest && event.target.closest(".reel") && Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
      event.preventDefault();
      const now = performance.now();
      if (now < lockUntil) {
        lockUntil = Math.max(lockUntil, now + 220);
        return;
      }
      total += event.deltaY;
      clearTimeout(quiet);
      quiet = setTimeout(() => { total = 0; }, 200);
      if (Math.abs(total) > 46) {
        go(current + Math.sign(total));
        total = 0;
        lockUntil = now + 760;
      }
    }, { passive: false });

    let typed = "";
    window.addEventListener("keydown", (event) => {
      if (menu && menu.classList.contains("open")) {
        if (event.key === "Escape") toggleMenu(false);
        return;
      }
      const next = ["ArrowDown", "ArrowRight", "PageDown", " ", "Enter"];
      const prev = ["ArrowUp", "ArrowLeft", "PageUp"];
      if (next.includes(event.key)) {
        event.preventDefault();
        go(current + 1);
      } else if (prev.includes(event.key)) {
        event.preventDefault();
        go(current - 1);
      } else if (event.key === "Home") go(0);
      else if (event.key === "End") go(pages.length - 1);
      else if (event.key.length === 1) {
        typed = (typed + event.key.toLowerCase()).slice(-5);
        if (typed === "party") {
          confetti();
          toast("派对开始！");
        }
      }
    });
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        sizeFx();
        layoutAll();
      }, 160);
    });
  }
  let resizeTimer = 0;

  /** 打开或关上目录。 */
  function toggleMenu(open) {
    menu.classList.toggle("open", open);
    menu.setAttribute("aria-hidden", open ? "false" : "true");
  }

  /** 顶部进度条、目录按钮、上滑提示、提示气泡和目录浮层。 */
  function buildUi() {
    ui = h("div", { class: "ui" });
    bar = h("nav", { class: "bar", "aria-label": "页码" }, pages.map((page, k) => h("button", { "aria-label": `第 ${k + 1} 页：${page.name}`, onclick: () => go(k) }, h("i"))));
    const menuButton = h("button", { class: "menu-btn", "aria-label": "目录", onclick: () => toggleMenu(true) }, icon("grid"));
    hint = h("button", { class: "hint", "aria-label": "下一页", onclick: () => go(current + 1) }, icon("up"), "上滑继续");
    toastEl = h("div", { class: "toast", role: "status" });
    ui.append(bar, menuButton, hint, toastEl);
    document.body.append(ui);
    const close = h("button", { class: "close", "aria-label": "关闭目录", onclick: () => toggleMenu(false) }, icon("close"));
    menu = h("div", { class: "menu", "aria-hidden": "true", role: "dialog", "aria-label": "目录" }, close,
      h("h3", { text: GROUP ? `${D.room} · ${D.label}` : `${ME} · ${D.label}` }),
      h("p", { text: `共 ${pages.length} 页，点哪页去哪页` }),
      h("ol", {}, pages.map((page, k) => h("li", {}, h("button", { onclick: () => { toggleMenu(false); go(k); } }, h("em", { text: String(k + 1) }), page.name)))));
    menu.addEventListener("click", (event) => { if (event.target === menu) toggleMenu(false); });
    document.body.append(menu);
    document.body.append(h("div", { class: "keys", text: "↑ ↓ 或滚轮翻页 · 空格下一页" }));
  }

  /** 启动：建页、建界面、绑定操作，等一帧后播第一页。 */
  function boot() {
    buildPages();
    if (!pages.length) return;
    buildUi();
    setupFx();
    bindInput();
    layoutAll();
    pages[0].el.classList.add("show");
    updateUi();
    requestAnimationFrame(() => requestAnimationFrame(() => enter(pages[0])));
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(layoutAll, () => {});
    try {
      console.log("%c你好，喜欢翻控制台的人。在页面上敲 party 试试。", "color:#c5f04a;font-size:13px");
    } catch (error) { /* 没有控制台时忽略 */ }
  }

  boot();
})();

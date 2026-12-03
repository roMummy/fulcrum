/*
 * Fulcrum Glisse Liquid Glass 光学与物理交互引擎（基于 0kzh/glisse MIT 协议核心算法移植）。
 *
 * 面向 FastAPI + Jinja2 SSR 纯原生前端架构，零框架依赖，提供五项核心能力：
 *   1. 深浅主题管理（跟随系统 prefers-color-scheme + data-theme 显式切换 + localStorage 持久化）；
 *   2. 精确解析阻尼谐振弹簧求解器（严格解析解，规避帧率波动与标签页切后台后的数值发散）；
 *   3. 交互式液态玻璃按压反馈（指针高光追踪 --lg-x/--lg-y、微弹性缩放与键盘回车/空格高亮）；
 *   4. 双模式高光边缘贴图（对角高光 rimMap / 控件上下沿高光 alongRimMap + 9-Slice 切片缓存）与
 *      Chromium 实时背景 Snell 折射/RGB 色散 SVG 滤镜（非 Chromium 自动优雅降级为高光 + 磨砂）；
 *   5. 嵌套玻璃检测（[data-within] 避免玻璃叠玻璃变脏）与分段导航滑动液态指示条。
 *
 * 性能护栏：
 *   - 仅对 L1 级悬浮玻璃壳体与关键交互控件启用光学边缘与实时折射，大面积数据卡片与表格保持轻量 L2/L3；
 *   - 首屏拟合受每周期时间预算约束，超额或屏外元素自动延后至 requestIdleCallback；
 *   - 任意子树声明 data-glisse-refraction="off" 可关闭位移折射，仅保留高光与磨砂；
 *   - 自动响应 prefers-reduced-motion / prefers-reduced-transparency / prefers-contrast 无障碍偏好。
 */
(() => {
  "use strict";

  const THEME_STORAGE_KEY = "fulcrum-theme";
  const THEME_COLOR_LIGHT = "#eef2fa";
  const THEME_COLOR_DARK = "#0c101b";

  const clamp = (value, min, max) => Math.min(max, Math.max(min, value));

  const prefersReducedMotion = () =>
    typeof window.matchMedia === "function" &&
    window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const prefersReducedTransparency = () =>
    typeof window.matchMedia === "function" &&
    (window.matchMedia("(prefers-reduced-transparency: reduce)").matches ||
      window.matchMedia("(prefers-contrast: more)").matches);

  /** 只有 Chromium 支持把 SVG 滤镜用于 backdrop-filter 实时折射页面背景。 */
  const supportsBackdropRefraction = () => /Chrom(?:e|ium)\//.test(navigator.userAgent);

  /** 空闲调度封装，兼容不支持 requestIdleCallback 的浏览器。 */
  const whenIdle = (callback) => {
    if (typeof window.requestIdleCallback === "function") {
      const id = window.requestIdleCallback(callback, { timeout: 450 });
      return () => window.cancelIdleCallback(id);
    }
    const id = window.setTimeout(callback, 48);
    return () => window.clearTimeout(id);
  };

  /* ==========================================================================
   * 1. 主题管理（跟随系统 + data-theme 显式切换）
   * ========================================================================== */

  const themeListeners = new Set();

  const resolveEffectiveTheme = () => {
    const explicit = document.documentElement.dataset.theme;
    if (explicit === "light" || explicit === "dark") return explicit;
    return typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  };

  const syncThemeChrome = () => {
    const effective = resolveEffectiveTheme();
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute("content", effective === "dark" ? THEME_COLOR_DARK : THEME_COLOR_LIGHT);
    }
    document.querySelectorAll("[data-theme-toggle]").forEach((button) => {
      const nextLabel = effective === "dark" ? "切换到浅色外观" : "切换到深色外观";
      button.setAttribute("aria-label", nextLabel);
      button.setAttribute("title", nextLabel);
      button.setAttribute("aria-pressed", effective === "dark" ? "true" : "false");
      button.dataset.effectiveTheme = effective;
    });
  };

  const notifyThemeChange = () => {
    syncThemeChrome();
    themeListeners.forEach((listener) => {
      try {
        listener();
      } catch (_error) {
        // 单个面板重绘异常不得阻塞其余玻璃面同步主题。
      }
    });
  };

  const setTheme = (mode) => {
    if (mode === "light" || mode === "dark") {
      document.documentElement.dataset.theme = mode;
      try {
        localStorage.setItem(THEME_STORAGE_KEY, mode);
      } catch (_error) {
        // 隐私模式禁用存储时仍保持当前页有效。
      }
    } else {
      delete document.documentElement.dataset.theme;
      try {
        localStorage.removeItem(THEME_STORAGE_KEY);
      } catch (_error) {}
    }
    notifyThemeChange();
  };

  const toggleTheme = () => {
    setTheme(resolveEffectiveTheme() === "dark" ? "light" : "dark");
  };

  window.fulcrumTheme = {
    get: resolveEffectiveTheme,
    set: setTheme,
    toggle: toggleTheme,
  };

  /* ==========================================================================
   * 2. 精确解析阻尼谐振弹簧求解器（移植自 glisse/src/internal/spring.ts）
   * ========================================================================== */

  const activeSprings = new Set();
  let springFrame = 0;
  let springLastTime = 0;

  const advanceSpring = (state, dt) => {
    const x = state.value - state.target;
    const v = state.velocity;
    const half = state.damping / 2;
    const discriminant = half * half - state.stiffness;

    if (Math.abs(discriminant) < 1e-4) {
      const decay = Math.exp(-half * dt);
      const b = v + half * x;
      state.value = state.target + decay * (x + b * dt);
      state.velocity = decay * (v - half * b * dt);
    } else if (discriminant > 0) {
      const root = Math.sqrt(discriminant);
      const r1 = -half + root;
      const r2 = -half - root;
      const a = (v - r2 * x) / (r1 - r2);
      const b = x - a;
      state.value = state.target + a * Math.exp(r1 * dt) + b * Math.exp(r2 * dt);
      state.velocity = a * r1 * Math.exp(r1 * dt) + b * r2 * Math.exp(r2 * dt);
    } else {
      const omega = Math.sqrt(-discriminant);
      const decay = Math.exp(-half * dt);
      const cos = Math.cos(omega * dt);
      const sin = Math.sin(omega * dt);
      state.value = state.target + decay * (x * cos + ((v + half * x) / omega) * sin);
      state.velocity = decay * (v * cos - ((half * v + state.stiffness * x) / omega) * sin);
    }
  };

  const tickSprings = (now) => {
    springFrame = 0;
    const dt = Math.min(0.1, Math.max(0, (now - springLastTime) / 1000));
    springLastTime = now;
    activeSprings.forEach((state) => {
      advanceSpring(state, dt);
      if (Math.abs(state.value - state.target) < 1e-4 && Math.abs(state.velocity) < 1e-3) {
        state.value = state.target;
        state.velocity = 0;
        activeSprings.delete(state);
      }
      state.paint(state.value);
    });
    if (activeSprings.size > 0) {
      springFrame = window.requestAnimationFrame(tickSprings);
    }
  };

  const createSpring = (initial, stiffness, damping, paint) => {
    const state = {
      value: initial,
      target: initial,
      velocity: 0,
      stiffness,
      damping,
      paint,
    };
    return {
      set(target, instant = false, velocity) {
        state.target = target;
        if (velocity !== undefined) state.velocity = velocity;
        if (instant || document.hidden || prefersReducedMotion()) {
          state.value = target;
          state.velocity = 0;
          activeSprings.delete(state);
          paint(target);
          return;
        }
        activeSprings.add(state);
        if (!springFrame) {
          springLastTime = performance.now();
          springFrame = window.requestAnimationFrame(tickSprings);
        }
      },
      tune(nextStiffness, nextDamping) {
        state.stiffness = nextStiffness;
        state.damping = nextDamping;
      },
      stop() {
        activeSprings.delete(state);
      },
    };
  };

  /* ==========================================================================
   * 3. 交互式按压弹簧与指针光斑（移植自 glisse/src/internal/press.ts）
   * ========================================================================== */

  // 鼠标保持企业控制台克制触感；触控端保留更鲜明的 iOS 26 液态回弹。
  const FEEL_MOUSE = { grow: 3.5, press: [430, 30], release: [240, 24] };
  const FEEL_TOUCH = { grow: 10, press: [515, 27.3], release: [250, 12.6] };
  const KEY_HELD_MS = 120;

  const pressedBindings = new WeakSet();

  const attachPress = (element) => {
    if (!(element instanceof HTMLElement) || pressedBindings.has(element)) return;
    pressedBindings.add(element);

    const values = [1, 1, 0, 0];
    const paint = () => {
      // 静止回归时清除行内属性，避免影响其他动画或布局层。
      if (values[0] === 1 && values[1] === 1 && values[2] === 0 && values[3] === 0) {
        element.style.removeProperty("scale");
        element.style.removeProperty("translate");
        return;
      }
      element.style.scale = `${values[0].toFixed(4)} ${values[1].toFixed(4)}`;
      element.style.translate = `${values[2].toFixed(2)}px ${values[3].toFixed(2)}px`;
    };

    const springs = values.map((initial, index) =>
      createSpring(initial, FEEL_MOUSE.release[0], FEEL_MOUSE.release[1], (next) => {
        values[index] = next;
        paint();
      }),
    );

    const aim = (targets, feelPair) => {
      springs.forEach((spring, index) => {
        spring.tune(feelPair[0], feelPair[1]);
        spring.set(targets[index] ?? 0);
      });
    };

    let activePointer = null;
    let activeKey = null;

    const isDisabled = () =>
      element.matches(":disabled, .is-disabled, [aria-disabled='true'], [aria-busy='true']");

    const allowsStretch = () =>
      getComputedStyle(element).getPropertyValue("--lg-press-stretch").trim() !== "none";

    const trackPointer = (event) => {
      if (!activePointer) return;
      const { box, feel, stretches } = activePointer;
      const width = Math.max(box.width, 1);
      const height = Math.max(box.height, 1);
      element.style.setProperty("--lg-x", `${clamp(((event.clientX - box.left) / width) * 100, 0, 100).toFixed(1)}%`);
      element.style.setProperty("--lg-y", `${clamp(((event.clientY - box.top) / height) * 100, 0, 100).toFixed(1)}%`);

      const base = 1 + feel.grow / Math.max(width, height);
      const aspect = width / height;
      const dx = (event.clientX - activePointer.x) / aspect;
      const dy = event.clientY - activePointer.y;
      const length = Math.hypot(dx, dy);
      if (!length || !stretches) {
        aim([base, base, 0, 0], feel.press);
        return;
      }
      const nx = dx / length;
      const ny = dy / length;
      const rubber = 1 - 1 / (1 + length / height / (5 * aspect));
      const stretch = 1 + (4 / height) * rubber * Math.abs(Math.abs(nx) - Math.abs(ny));
      const horizontal = Math.abs(nx) > Math.abs(ny);
      aim(
        [
          base * (horizontal ? stretch : 1 / stretch),
          base * (horizontal ? 1 / stretch : stretch),
          nx * 5 * rubber,
          ny * 5 * rubber,
        ],
        feel.press,
      );
    };

    const onPointerMove = (event) => {
      if (activePointer && event.pointerId === activePointer.id) trackPointer(event);
    };

    const endPointer = (event) => {
      if (event && activePointer && event.pointerId !== activePointer.id) return;
      const feel = activePointer ? activePointer.feel : FEEL_MOUSE;
      activePointer = null;
      delete element.dataset.pressed;
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", endPointer);
      window.removeEventListener("pointercancel", endPointer);
      aim([1, 1, 0, 0], feel.release);
    };

    const liftKey = () => {
      if (!activeKey) return;
      window.clearTimeout(activeKey.timer);
      activeKey = null;
      window.removeEventListener("keyup", onKeyUp);
      if (activePointer) return;
      delete element.dataset.pressed;
      aim([1, 1, 0, 0], FEEL_MOUSE.release);
    };

    const onKeyUp = (event) => {
      if (!activeKey || (event && event.key !== activeKey.key)) return;
      window.clearTimeout(activeKey.timer);
      const wait = Math.max(0, KEY_HELD_MS - (performance.now() - activeKey.since));
      activeKey.timer = window.setTimeout(liftKey, wait);
    };

    element.addEventListener("pointerdown", (event) => {
      if (!event.isPrimary || event.button !== 0 || activePointer || isDisabled()) return;
      liftKey();
      activePointer = {
        id: event.pointerId,
        x: event.clientX,
        y: event.clientY,
        box: element.getBoundingClientRect(),
        feel: event.pointerType === "mouse" ? FEEL_MOUSE : FEEL_TOUCH,
        stretches: allowsStretch(),
      };
      element.dataset.pressed = "";
      window.addEventListener("pointermove", onPointerMove);
      window.addEventListener("pointerup", endPointer);
      window.addEventListener("pointercancel", endPointer);
      trackPointer(event);
    });

    element.addEventListener("keydown", (event) => {
      if (event.repeat || activeKey || activePointer || event.metaKey || event.ctrlKey || event.altKey) return;
      if (event.key !== "Enter" && event.key !== " ") return;
      if (isDisabled() || (event.key === " " && element.tagName === "A")) return;
      const box = element.getBoundingClientRect();
      element.style.setProperty("--lg-x", "50%");
      element.style.setProperty("--lg-y", "50%");
      element.dataset.pressed = "";
      const grown = 1 + FEEL_MOUSE.grow / Math.max(box.width, box.height, 1);
      aim([grown, grown, 0, 0], FEEL_MOUSE.press);
      activeKey = { key: event.key, since: performance.now(), timer: 0 };
      window.addEventListener("keyup", onKeyUp);
    });

    element.addEventListener("focusout", () => onKeyUp());
    window.addEventListener("blur", () => {
      endPointer();
      liftKey();
    });
  };

  /* ==========================================================================
   * 4. 光学边缘高光（rimMap / alongRimMap）与 Snell 折射 SVG 滤镜
   * ========================================================================== */

  const RIM_WIDTH = 1.22;
  const EDGE_WIDTH = 0.5;
  const GLOW = 0.31;
  const GLOW_FALL = 2.1;
  const GLOW_REACH = 7;
  const SLICE_PAST = 3;
  const SLICE_BETWEEN = 2;

  const rimCache = new Map();
  const refractionCache = new Map();
  let colorCanvasCtx = null;
  let svgDefsContainer = null;

  /** 圆角矩形有向距离函数（内部为负）。 */
  const signedDistance = (x, y, halfWidth, halfHeight, radius) => {
    const qx = Math.abs(x) - halfWidth + radius;
    const qy = Math.abs(y) - halfHeight + radius;
    return Math.hypot(Math.max(qx, 0), Math.max(qy, 0)) + Math.min(Math.max(qx, qy), 0) - radius;
  };

  /** 预计算 Snell 定律（折射率 n=1.5）在超椭圆斜边上的折射偏移查找表。 */
  const BEZEL_LUT = (() => {
    const samples = new Float32Array(256);
    let maxVal = 0;
    for (let i = 0; i < samples.length; i += 1) {
      const t = Math.max(0.004, i / (samples.length - 1));
      const surface = Math.pow(1 - Math.pow(1 - t, 4), 0.25);
      const incident = Math.atan(Math.pow(1 - t, 3) / Math.pow(surface, 3));
      const refracted = Math.asin(Math.sin(incident) / 1.5);
      samples[i] = Math.tan(incident - refracted) * (0.6 + surface);
      if (samples[i] > maxVal) maxVal = samples[i];
    }
    for (let i = 0; i < samples.length; i += 1) {
      samples[i] = maxVal > 0 ? samples[i] / maxVal : 0;
    }
    return samples;
  })();

  const sampleBezel = (t) => {
    const at = clamp(t, 0, 1) * (BEZEL_LUT.length - 1);
    const lower = Math.floor(at);
    const a = BEZEL_LUT[lower];
    const b = BEZEL_LUT[Math.min(lower + 1, BEZEL_LUT.length - 1)];
    return a + (b - a) * (at - lower);
  };

  const parseColor = (cssColor) => {
    if (!colorCanvasCtx) {
      const canvas = document.createElement("canvas");
      canvas.width = 1;
      canvas.height = 1;
      colorCanvasCtx = canvas.getContext("2d");
    }
    if (!colorCanvasCtx) return [0, 0, 0, 0];
    colorCanvasCtx.fillStyle = "rgba(0, 0, 0, 0)";
    colorCanvasCtx.fillStyle = cssColor || "transparent";
    const parsed = String(colorCanvasCtx.fillStyle);
    if (parsed.startsWith("#")) {
      const hex = parsed.slice(1);
      if (hex.length === 6) {
        return [
          parseInt(hex.slice(0, 2), 16),
          parseInt(hex.slice(2, 4), 16),
          parseInt(hex.slice(4, 6), 16),
          1,
        ];
      }
    }
    const nums = (parsed.match(/[\d.]+/g) || []).map(Number);
    return [nums[0] || 0, nums[1] || 0, nums[2] || 0, nums[3] === undefined ? 1 : nums[3]];
  };

  const shapeOf = (element, style) => {
    const width = Math.round(element.offsetWidth);
    const height = Math.round(element.offsetHeight);
    if (width < 4 || height < 4) return null;
    const corner = style.borderTopLeftRadius || "0px";
    const parsed = parseFloat(corner) || 0;
    const radius = Math.min(
      width / 2,
      height / 2,
      corner.endsWith("%") ? (Math.min(width, height) * parsed) / 100 : parsed,
    );
    return { width, height, radius: Math.round(radius * 2) / 2 };
  };

  /** 对角光源高光贴图（面板、浮层、弹窗、顶栏容器）。 */
  const buildDiagonalRim = (shape, shine, edge, density) => {
    const columns = Math.max(1, Math.round(shape.width * density));
    const rows = Math.max(1, Math.round(shape.height * density));
    const data = new Uint8ClampedArray(columns * rows * 4);
    const hw = shape.width / 2;
    const hh = shape.height / 2;
    const corner = clamp(shape.radius, 0, Math.min(hw, hh));
    const half = 0.5 / density;
    const band = 2 * RIM_WIDTH + 2 / density;

    for (let row = 0; row < rows; row += 1) {
      const y = ((row + 0.5) / rows) * shape.height - hh;
      const down = hh - Math.abs(y);
      const inner = down > band ? hw - Math.max(band, down < corner ? corner : 0) : 0;
      const skipFrom = inner > 0 ? Math.ceil(((hw - inner) / shape.width) * columns) : columns;
      const skipTo = columns - skipFrom;

      for (let col = 0; col < columns; col += 1) {
        if (col === skipFrom && skipTo > skipFrom) col = skipTo;
        const x = ((col + 0.5) / columns) * shape.width - hw;
        const depth = -signedDistance(x, y, hw, hh, corner);
        if (depth < -half || depth > 2 * RIM_WIDTH) continue;

        const qx = Math.abs(x) - hw + corner;
        const qy = Math.abs(y) - hh + corner;
        let nx = 0;
        let ny = 0;
        if (qx > 0 && qy > 0) {
          const len = Math.hypot(qx, qy);
          nx = (Math.sign(x) * qx) / len;
          ny = (Math.sign(y) * qy) / len;
        } else if (qx > qy) {
          nx = Math.sign(x);
        } else {
          ny = Math.sign(y);
        }

        const facing = Math.abs(nx + ny);
        const along = Math.max(0, depth) / (RIM_WIDTH * Math.sqrt(Math.max(1, facing)));
        const cover = clamp((depth + half) * density, 0, 1);
        const lined = clamp((Math.min(EDGE_WIDTH, depth + half) - Math.max(0, depth - half)) * density, 0, 1);
        const light = along < 1 ? shine * Math.pow(Math.min(1, facing), 1.5) * (1 - Math.pow(along, 1.5)) * cover : 0;
        const line = edge[3] * lined * (1 - light);
        const alpha = light + line;
        if (alpha <= 0) continue;

        const i = (row * columns + col) * 4;
        data[i] = Math.round((255 * light + edge[0] * line) / alpha);
        data[i + 1] = Math.round((255 * light + edge[1] * line) / alpha);
        data[i + 2] = Math.round((255 * light + edge[2] * line) / alpha);
        data[i + 3] = Math.round(clamp(alpha, 0, 1) * 255);
      }
    }
    return { columns, rows, data };
  };

  /** 上下沿平光高光贴图（按钮、输入框、下拉触发器、胶囊工具栏）。 */
  const buildAlongRim = (shape, shine, density) => {
    const columns = Math.max(1, Math.round(shape.width * density));
    const rows = Math.max(1, Math.round(shape.height * density));
    const data = new Uint8ClampedArray(columns * rows * 4);
    const hw = shape.width / 2;
    const hh = shape.height / 2;
    const corner = clamp(shape.radius, 0, Math.min(hw, hh));
    const half = 0.5 / density;
    const band = GLOW_REACH + 2 / density;

    for (let row = 0; row < rows; row += 1) {
      const y = ((row + 0.5) / rows) * shape.height - hh;
      if (hh - Math.abs(y) > band) continue;
      for (let col = 0; col < columns; col += 1) {
        const x = ((col + 0.5) / columns) * shape.width - hw;
        const depth = -signedDistance(x, y, hw, hh, corner);
        if (depth < -half || depth > GLOW_REACH) continue;

        const qx = Math.abs(x) - hw + corner;
        const qy = Math.abs(y) - hh + corner;
        const facing = qx > 0 && qy > 0 ? qy / Math.hypot(qx, qy) : qx > qy ? 0 : 1;
        if (facing <= 0) continue;

        const inside = Math.max(0, depth);
        const along = inside / RIM_WIDTH;
        const line = along < 1 ? 1 - Math.pow(along, 1.5) : 0;
        const glow = GLOW * Math.exp(-inside / GLOW_FALL) * (1 - inside / GLOW_REACH);
        const alpha = shine * Math.pow(facing, 3) * Math.max(line, glow) * clamp((depth + half) * density, 0, 1);
        if (alpha <= 0) continue;

        const i = (row * columns + col) * 4;
        data[i] = 255;
        data[i + 1] = 255;
        data[i + 2] = 255;
        data[i + 3] = Math.round(clamp(alpha, 0, 1) * 255);
      }
    }
    return { columns, rows, data };
  };

  const renderRimTile = (shape, shine, edge, density) => {
    const key = [shape.width, shape.height, shape.radius, shine.toFixed(2), edge ? edge.join(",") : "along", density].join("|");
    let url = rimCache.get(key);
    if (url) return url;

    const bitmap = edge
      ? buildDiagonalRim(shape, shine, edge, density)
      : buildAlongRim(shape, shine, density);
    const canvas = document.createElement("canvas");
    canvas.width = bitmap.columns;
    canvas.height = bitmap.rows;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    const img = ctx.createImageData(bitmap.columns, bitmap.rows);
    img.data.set(bitmap.data);
    ctx.putImageData(img, 0, 0);
    url = canvas.toDataURL();
    if (rimCache.size > 160) {
      rimCache.delete(rimCache.keys().next().value);
    }
    rimCache.set(key, url);
    return url;
  };

  /** 对大尺寸面板采用 9-Slice SVG 拉伸平直边，只绘制紧凑四角位图以节约显存。 */
  const renderSlicedRim = (shape, shine, edge, density) => {
    const corner = clamp(shape.radius, 0, Math.min(shape.width, shape.height) / 2);
    const past = edge ? SLICE_PAST : GLOW_REACH;
    const compactSize = 2 * (corner + past) + SLICE_BETWEEN;
    const wide = shape.width > compactSize;
    const tall = shape.height > compactSize;
    if (!wide && !tall) return renderRimTile(shape, shine, edge, density);

    const tile = {
      width: wide ? Math.ceil(compactSize) : shape.width,
      height: tall ? Math.ceil(compactSize) : shape.height,
      radius: corner,
    };
    const tileUrl = renderRimTile(tile, shine, edge, density);
    if (!tileUrl) return null;

    const segments = (size, tiled, stretched) => {
      const end = stretched ? (tiled - SLICE_BETWEEN) / 2 : size / 2;
      const list = [
        [0, end, 0, end],
        [size - end, end, tiled - end, end],
      ];
      if (stretched) list.push([end, size - 2 * end, end, SLICE_BETWEEN]);
      return list;
    };

    let pieces = "";
    for (const [x, w, fx, fw] of segments(shape.width, tile.width, wide)) {
      for (const [y, h, fy, fh] of segments(shape.height, tile.height, tall)) {
        pieces += `<svg x='${x}' y='${y}' width='${w}' height='${h}' viewBox='${fx} ${fy} ${fw} ${fh}' preserveAspectRatio='none'><use href='#t'/></svg>`;
      }
    }
    const svgText =
      `<svg xmlns='http://www.w3.org/2000/svg' width='${shape.width}' height='${shape.height}'>` +
      `<defs><image id='t' width='${tile.width}' height='${tile.height}' preserveAspectRatio='none' href='${tileUrl}'/></defs>${pieces}</svg>`;
    return `data:image/svg+xml,${encodeURIComponent(svgText)}`;
  };

  const ensureSvgContainer = () => {
    if (svgDefsContainer && document.body.contains(svgDefsContainer)) return svgDefsContainer;
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.id = "lg-svg-filters";
    svg.setAttribute("aria-hidden", "true");
    svg.style.cssText = "position:fixed;width:0;height:0;pointer-events:none;overflow:hidden;";
    const defs = document.createElementNS(ns, "defs");
    svg.appendChild(defs);
    document.body.appendChild(svg);
    svgDefsContainer = defs;
    return defs;
  };

  const createSvgEl = (tag, attrs) => {
    const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
    Object.entries(attrs).forEach(([key, val]) => el.setAttribute(key, String(val)));
    return el;
  };

  /** 为 Chromium 生成基于 Snell 斜边的 RGB 色散位移 SVG 滤镜，按尺寸与圆角复用缓存。 */
  const getRefractionFilter = (shape, dispersion) => {
    // 量化尺寸到 2px 粒度提高缓存命中率，避免微小排版抖动重复生成贴图。
    const width = Math.max(8, Math.round(shape.width / 2) * 2);
    const height = Math.max(8, Math.round(shape.height / 2) * 2);
    const radius = Math.min(width / 2, height / 2, Math.round(shape.radius));
    const key = `${width}x${height}r${radius}d${dispersion.toFixed(2)}`;
    const cached = refractionCache.get(key);
    if (cached) return cached;

    // 贴图分辨率限幅在 256px 边长内，保证生成耗时 < 2ms 且边缘光滑。
    const maxDim = Math.max(width, height);
    const scaleDown = maxDim > 256 ? 256 / maxDim : 1;
    const cw = Math.max(16, Math.round(width * scaleDown));
    const ch = Math.max(16, Math.round(height * scaleDown));
    const bezel = clamp(Math.min(width, height) * 0.22, 5, 22);
    const hw = width / 2;
    const hh = height / 2;
    const round = clamp(Math.max(radius, bezel), 0, Math.min(hw, hh));

    const canvas = document.createElement("canvas");
    canvas.width = cw;
    canvas.height = ch;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    const field = ctx.createImageData(cw, ch);

    for (let y = 0; y < ch; y += 1) {
      const py = ((y + 0.5) / ch) * height - hh;
      for (let x = 0; x < cw; x += 1) {
        const px = ((x + 0.5) / cw) * width - hw;
        const edgeDist = -signedDistance(px, py, hw, hh, radius);
        let nx = 0;
        let ny = 0;
        let amount = 0;
        if (edgeDist > 0 && edgeDist < bezel) {
          const qx = Math.abs(px) - hw + round;
          const qy = Math.abs(py) - hh + round;
          if (qx > 0 && qy > 0) {
            const len = Math.hypot(qx, qy);
            nx = (Math.sign(px) * qx) / len;
            ny = (Math.sign(py) * qy) / len;
          } else if (qx > qy) {
            nx = Math.sign(px);
          } else {
            ny = Math.sign(py);
          }
          amount = sampleBezel(edgeDist / bezel);
        }
        const i = (y * cw + x) * 4;
        field.data[i] = Math.round(127.5 + nx * amount * 127.5);
        field.data[i + 1] = Math.round(127.5 + ny * amount * 127.5);
        field.data[i + 2] = 128;
        field.data[i + 3] = 255;
      }
    }
    ctx.putImageData(field, 0, 0);
    const displacementUrl = canvas.toDataURL();

    const id = `lg-refract-${refractionCache.size + 1}`;
    const reach = clamp(bezel * 0.72, 6, 16);
    const filter = createSvgEl("filter", {
      id,
      x: 0,
      y: 0,
      width,
      height,
      filterUnits: "userSpaceOnUse",
      primitiveUnits: "userSpaceOnUse",
      "color-interpolation-filters": "sRGB",
    });

    filter.appendChild(
      createSvgEl("feImage", {
        href: displacementUrl,
        x: 0,
        y: 0,
        width,
        height,
        preserveAspectRatio: "none",
        result: "field",
      }),
    );

    if (dispersion > 0.05) {
      const split = 0.045 * dispersion;
      const channels = [
        ["r", 1 + split, "1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 1 0"],
        ["g", 1, "0 0 0 0 0 0 1 0 0 0 0 0 0 0 0 0 0 0 1 0"],
        ["b", 1 - split, "0 0 0 0 0 0 0 0 0 0 0 0 1 0 0 0 0 0 1 0"],
      ];
      channels.forEach(([name, factor, matrix]) => {
        filter.appendChild(
          createSvgEl("feDisplacementMap", {
            in: "SourceGraphic",
            in2: "field",
            scale: (reach * factor).toFixed(2),
            xChannelSelector: "R",
            yChannelSelector: "G",
            result: `${name}-ray`,
          }),
        );
        filter.appendChild(
          createSvgEl("feColorMatrix", {
            in: `${name}-ray`,
            type: "matrix",
            values: matrix,
            result: name,
          }),
        );
      });
      filter.appendChild(
        createSvgEl("feComposite", { in: "r", in2: "g", operator: "arithmetic", k2: 1, k3: 1, result: "rg" }),
      );
      filter.appendChild(
        createSvgEl("feComposite", { in: "rg", in2: "b", operator: "arithmetic", k2: 1, k3: 1 }),
      );
    } else {
      filter.appendChild(
        createSvgEl("feDisplacementMap", {
          in: "SourceGraphic",
          in2: "field",
          scale: reach.toFixed(2),
          xChannelSelector: "R",
          yChannelSelector: "G",
        }),
      );
    }

    ensureSvgContainer().appendChild(filter);
    const refUrl = `url("#${id}")`;
    refractionCache.set(key, refUrl);
    return refUrl;
  };

  /* 玻璃元素注册表与预算调度 */
  const glassRegistry = new Map();
  const BUDGET_MS = 45;
  const BUDGET_WINDOW_MS = 1000;
  let budgetWindowStart = -Infinity;
  let budgetSpent = 0;

  const isOnScreen = (element) => {
    const rect = element.getBoundingClientRect();
    return (
      rect.width > 0 &&
      rect.height > 0 &&
      rect.bottom > 0 &&
      rect.right > 0 &&
      rect.top < window.innerHeight &&
      rect.left < window.innerWidth
    );
  };

  /** 检测当前玻璃控件是否位于另一层磨砂表面内部，自动标记 data-within 避免双层浑浊。 */
  const updateWithinState = (element) => {
    if (
      element.matches(
        ".app-topbar-inner, .marketing-header-inner, .nav-popover, .ui-select-panel, .app-modal-card, .app-dialog-card, .app-toast, .access-hub, .access-back",
      )
    ) {
      element.removeAttribute("data-within");
      return false;
    }
    const parentGlass = element.parentElement?.closest(
      ".lg-glass, .page-section, .panel, .work-surface, .editor-surface, .metric-band, .app-modal-card, .app-dialog-card, .access-layout",
    );
    if (parentGlass) {
      element.setAttribute("data-within", "");
      return true;
    }
    element.removeAttribute("data-within");
    return false;
  };

  const paintGlass = (element) => {
    if (!element.isConnected) return;
    const within = updateWithinState(element);
    if (prefersReducedTransparency()) {
      element.style.removeProperty("--lg-rim");
      element.style.removeProperty("--lg-filter");
      element.removeAttribute("data-rim");
      return;
    }
    const style = getComputedStyle(element);
    const shape = shapeOf(element, style);
    if (!shape) return;

    const rawShine = parseFloat(style.getPropertyValue("--lg-rim-shine"));
    const shine = Number.isFinite(rawShine) ? clamp(rawShine, 0, 1) : 0.24;
    const isAlong = style.getPropertyValue("--lg-rim-lit").trim() === "along";
    const edge = isAlong ? null : parseColor(style.getPropertyValue("--lg-edge").trim() || "transparent");
    const density = Math.min(window.devicePixelRatio || 1, 2);

    const rimUrl = renderSlicedRim(shape, shine, edge, density);
    if (rimUrl) {
      element.style.setProperty("--lg-rim", `url("${rimUrl}")`);
      element.setAttribute("data-rim", "");
    }

    // 只有 L1 悬浮玻璃且未嵌套在玻璃内部、未显式关闭折射，才启用 Chromium 实时 SVG 折射滤镜。
    const wantsRefraction =
      element.hasAttribute("data-lg-refract") &&
      !within &&
      supportsBackdropRefraction() &&
      element.closest('[data-glisse-refraction="off"]') === null;

    if (wantsRefraction) {
      const dispRaw = parseFloat(style.getPropertyValue("--lg-glass-dispersion"));
      const dispersion = Number.isFinite(dispRaw) ? clamp(dispRaw, 0, 1.5) : 0.6;
      const filterRef = getRefractionFilter(shape, dispersion);
      if (filterRef) {
        element.style.setProperty("--lg-filter", `${filterRef} var(--lg-finish)`);
        return;
      }
    }
    element.style.removeProperty("--lg-filter");
  };

  const registerGlass = (element) => {
    if (!(element instanceof HTMLElement) || glassRegistry.has(element)) return;

    let timer = 0;
    let cancelIdle = null;
    const schedule = (immediate) => {
      window.clearTimeout(timer);
      if (cancelIdle) {
        cancelIdle();
        cancelIdle = null;
      }
      if (immediate) {
        const now = performance.now();
        if (now - budgetWindowStart > BUDGET_WINDOW_MS) {
          budgetWindowStart = now;
          budgetSpent = 0;
        }
        if (budgetSpent < BUDGET_MS && isOnScreen(element)) {
          paintGlass(element);
          budgetSpent += performance.now() - now;
          return;
        }
      }
      timer = window.setTimeout(() => {
        cancelIdle = whenIdle(() => paintGlass(element));
      }, 120);
    };

    const observer =
      typeof ResizeObserver === "function"
        ? new ResizeObserver(() => schedule(false))
        : null;
    observer?.observe(element);

    const entry = {
      repaint: () => paintGlass(element),
      destroy: () => {
        window.clearTimeout(timer);
        if (cancelIdle) cancelIdle();
        observer?.disconnect();
      },
    };
    glassRegistry.set(element, entry);
    schedule(true);
  };

  /* ==========================================================================
   * 5. 分段控制器与导航滑动液态指示条（平滑跟随激活项）
   * ========================================================================== */

  const segmentedRegistry = new WeakSet();

  const enhanceSegmented = (container) => {
    if (!(container instanceof HTMLElement) || segmentedRegistry.has(container)) return;
    segmentedRegistry.add(container);

    const indicator = document.createElement("span");
    indicator.className = "lg-seg-indicator";
    indicator.setAttribute("aria-hidden", "true");
    container.prepend(indicator);

    const syncIndicator = (instant = false) => {
      const active = container.querySelector(".active, .is-selected, [aria-current='page']");
      if (!(active instanceof HTMLElement) || active.offsetWidth === 0 || active.offsetHeight === 0) {
        indicator.style.opacity = "0";
        return;
      }
      // 仅在单行可见且父容器允许定位时启用滑动药丸；窄屏垂直折叠菜单自动隐藏。
      const cRect = container.getBoundingClientRect();
      const aRect = active.getBoundingClientRect();
      if (cRect.width === 0 || aRect.width === 0 || getComputedStyle(container).flexDirection === "column") {
        indicator.style.opacity = "0";
        return;
      }
      const x = aRect.left - cRect.left + container.scrollLeft;
      const y = aRect.top - cRect.top + container.scrollTop;
      if (instant || prefersReducedMotion()) {
        indicator.style.transition = "none";
      } else {
        indicator.style.removeProperty("transition");
      }
      indicator.style.width = `${aRect.width}px`;
      indicator.style.height = `${aRect.height}px`;
      indicator.style.transform = `translate3d(${x.toFixed(1)}px, ${y.toFixed(1)}px, 0)`;
      indicator.style.opacity = "1";
      if (instant) {
        // 强制回流后恢复过渡动画，确保首次渲染无跳动。
        void indicator.offsetWidth;
        indicator.style.removeProperty("transition");
      }
    };

    syncIndicator(true);
    container.addEventListener("change", () => window.requestAnimationFrame(() => syncIndicator(false)));
    container.addEventListener("click", () => window.requestAnimationFrame(() => syncIndicator(false)));
    if (typeof ResizeObserver === "function") {
      new ResizeObserver(() => syncIndicator(true)).observe(container);
    }
    window.addEventListener("load", () => syncIndicator(true), { once: true });
  };

  /* ==========================================================================
   * 5.5 iOS 26 / Glisse Liquid Glass 开关增强（按压抬升透镜 + 阻尼弹簧滑动 + 拖拽切换）
   * ========================================================================== */

  const switchRegistry = new WeakSet();

  const enhanceSwitch = (wrapper) => {
    if (!(wrapper instanceof HTMLElement) || switchRegistry.has(wrapper)) return;
    const input = wrapper.querySelector('input[type="checkbox"]');
    const track = wrapper.querySelector(".ui-switch-track");
    if (!(input instanceof HTMLInputElement) || !(track instanceof HTMLElement)) return;
    switchRegistry.add(wrapper);

    // 注入平滑填色层与 Glisse 液态透镜滑块节点（不改变原生 checkbox 提交和无障碍语义）。
    const fill = document.createElement("span");
    fill.className = "ui-switch-fill";
    fill.setAttribute("aria-hidden", "true");
    const thumb = document.createElement("span");
    thumb.className = "lg-switch-thumb";
    thumb.setAttribute("aria-hidden", "true");
    const face = document.createElement("span");
    face.className = "lg-thumb-face";
    thumb.appendChild(face);
    track.append(fill, thumb);
    wrapper.setAttribute("data-lg-switch", "");

    let currentPos = input.checked ? 1 : 0;
    let currentLift = 0;
    let bloomTimer = 0;

    const applyVars = () => {
      wrapper.style.setProperty("--lg-pos", clamp(currentPos, -0.08, 1.08).toFixed(4));
      wrapper.style.setProperty("--lg-lift", clamp(currentLift, 0, 1).toFixed(4));
    };

    const posSpring = createSpring(currentPos, 420, 24, (val) => {
      currentPos = val;
      applyVars();
    });
    const liftSpring = createSpring(0, 520, 28, (val) => {
      currentLift = val;
      applyVars();
    });
    applyVars();

    let drag = null;
    let suppressNextClick = false;

    const endDrag = (event) => {
      if (!drag || (event && event.pointerId !== drag.id)) return;
      const state = drag;
      drag = null;
      window.removeEventListener("pointermove", onDragMove);
      window.removeEventListener("pointerup", endDrag);
      window.removeEventListener("pointercancel", endDrag);

      if (state.moved) {
        const nextChecked = state.pos >= 0.5;
        suppressNextClick = true;
        window.setTimeout(() => {
          suppressNextClick = false;
        }, 60);
        liftSpring.set(0);
        if (nextChecked !== input.checked && !input.disabled) {
          input.checked = nextChecked;
          posSpring.set(nextChecked ? 1 : 0);
          input.dispatchEvent(new Event("change", { bubbles: true }));
        } else {
          posSpring.set(input.checked ? 1 : 0);
        }
      } else {
        // 短按点击：短暂保留液态透镜抬升光晕再优雅回落，确保桌面端轻点也有清晰玻璃触感。
        window.clearTimeout(bloomTimer);
        bloomTimer = window.setTimeout(() => liftSpring.set(0), 150);
      }
    };

    const onDragMove = (event) => {
      if (!drag || event.pointerId !== drag.id) return;
      const dx = event.clientX - drag.startX;
      if (!drag.moved && Math.abs(dx) >= 4) {
        drag.moved = true;
      }
      if (!drag.moved) return;
      const travel = Math.max(drag.travel, 12);
      drag.pos = clamp(drag.startPos + dx / travel, 0, 1);
      posSpring.set(drag.pos, true);
    };

    input.addEventListener("pointerdown", (event) => {
      if (!event.isPrimary || event.button !== 0 || input.disabled) return;
      window.clearTimeout(bloomTimer);
      const rect = wrapper.getBoundingClientRect();
      drag = {
        id: event.pointerId,
        startX: event.clientX,
        startPos: input.checked ? 1 : 0,
        pos: input.checked ? 1 : 0,
        // 与 CSS --lg-sw-travel（约 36% 轨道宽度）保持 1:1 拖拽跟手行程。
        travel: Math.max(14, rect.width * 0.36),
        moved: false,
      };
      liftSpring.set(1);
      window.addEventListener("pointermove", onDragMove);
      window.addEventListener("pointerup", endDrag);
      window.addEventListener("pointercancel", endDrag);
    });

    input.addEventListener(
      "click",
      (event) => {
        if (!suppressNextClick) return;
        suppressNextClick = false;
        event.preventDefault();
        event.stopImmediatePropagation();
      },
      true,
    );

    const syncFromInput = (withBloom) => {
      posSpring.set(input.checked ? 1 : 0);
      if (withBloom && !drag) {
        window.clearTimeout(bloomTimer);
        liftSpring.set(1);
        bloomTimer = window.setTimeout(() => liftSpring.set(0), 160);
      }
    };

    input.addEventListener("change", () => syncFromInput(true));
    input.addEventListener("autosave:failed", () => syncFromInput(false));
    input.form?.addEventListener("reset", () => window.setTimeout(() => syncFromInput(false), 0));
  };

  /* ==========================================================================
   * 6. 自动发现与挂载（支持 SSR 首屏及动态插入的弹窗/下拉/提示条）
   * ========================================================================== */

  const L1_REFRACT_SELECTOR = [
    ".lg-glass[data-lg-refract]",
    ".app-topbar-inner",
    ".marketing-header-inner",
    ".nav-popover",
    ".ui-select-panel",
    ".wechat-context-menu",
    ".app-dialog-card",
    ".app-toast",
    ".marketing-hero-signal",
    ".access-hub",
    ".access-back",
  ].join(", ");

  const GLASS_SELECTOR = [
    ".lg-glass",
    ".app-topbar-inner",
    ".marketing-header-inner",
    ".nav-popover",
    ".ui-select-panel",
    ".wechat-context-menu",
    ".app-modal-card",
    ".app-dialog-card",
    ".app-toast",
    ".marketing-hero-signal",
    ".access-hub",
    ".access-channel",
    ".access-back",
    ".theme-toggle-btn",
    ".page-back",
  ].join(", ");

  const PRESS_SELECTOR = [
    ".lg-glass[data-interactive]",
    ".btn",
    ".page-back",
    ".theme-toggle-btn",
    ".account-menu-trigger",
    ".app-nav-trigger",
    ".app-modal-close",
  ].join(", ");

  const SEGMENTED_SELECTOR = ".section-tabs, .chatroom-tabs, .gf-mode-list";
  const SWITCH_SELECTOR = ".ui-switch";

  const scanSubtree = (root) => {
    if (!(root instanceof Element || root instanceof Document)) return;

    const matchAndSelf = (selector, fn) => {
      if (root instanceof HTMLElement && root.matches(selector)) fn(root);
      root.querySelectorAll(selector).forEach(fn);
    };

    matchAndSelf(L1_REFRACT_SELECTOR, (el) => {
      el.classList.add("lg-glass");
      el.setAttribute("data-lg-refract", "");
    });

    matchAndSelf(GLASS_SELECTOR, (el) => {
      el.classList.add("lg-glass");
      registerGlass(el);
    });

    matchAndSelf(PRESS_SELECTOR, (el) => {
      attachPress(el);
    });

    matchAndSelf(SEGMENTED_SELECTOR, (el) => {
      enhanceSegmented(el);
    });

    matchAndSelf(SWITCH_SELECTOR, (el) => {
      enhanceSwitch(el);
    });
  };

  const boot = () => {
    syncThemeChrome();

    // 绑定所有主题切换按钮（支持动态插入）。
    document.addEventListener("click", (event) => {
      const target = event.target instanceof Element ? event.target.closest("[data-theme-toggle]") : null;
      if (!target) return;
      event.preventDefault();
      toggleTheme();
    });

    // 监听系统深浅外观和 <html data-theme> 变化，实时重绘所有玻璃边缘高光。
    themeListeners.add(() => {
      glassRegistry.forEach((entry) => entry.repaint());
    });

    if (typeof window.matchMedia === "function") {
      const darkMedia = window.matchMedia("(prefers-color-scheme: dark)");
      const onMediaChange = () => notifyThemeChange();
      if (typeof darkMedia.addEventListener === "function") {
        darkMedia.addEventListener("change", onMediaChange);
      }
      const transparencyMedia = window.matchMedia("(prefers-reduced-transparency: reduce)");
      if (typeof transparencyMedia.addEventListener === "function") {
        transparencyMedia.addEventListener("change", onMediaChange);
      }
    }

    if (typeof MutationObserver === "function") {
      new MutationObserver(() => notifyThemeChange()).observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme"],
      });

      new MutationObserver((records) => {
        for (const record of records) {
          record.addedNodes.forEach((node) => {
            if (node instanceof HTMLElement) scanSubtree(node);
          });
          record.removedNodes.forEach((node) => {
            if (!(node instanceof HTMLElement)) return;
            const entry = glassRegistry.get(node);
            if (entry) {
              entry.destroy();
              glassRegistry.delete(node);
            }
          });
        }
      }).observe(document.body, { childList: true, subtree: true });
    }

    // 移动端导航抽屉按 Esc 自动收起，提升键盘可用性。
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      const toggle = document.getElementById("app-nav-toggle");
      if (toggle instanceof HTMLInputElement && toggle.checked) {
        toggle.checked = false;
      }
    });

    scanSubtree(document);
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();

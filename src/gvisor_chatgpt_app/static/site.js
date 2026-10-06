"use strict";

// Interactive hero demo: replays an example conversation with ATL Sandbox and
// ends on the artifact it produced. All content is static example data and is
// built with DOM methods and textContent only.
(() => {
  const root = document.querySelector("[data-demo]");
  if (!root) return;
  const chat = root.querySelector("[data-demo-chat]");
  const picks = [...document.querySelectorAll("[data-demo-pick]")];
  const replay = root.querySelector("[data-demo-replay]");
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const append = (parent, ...children) => {
    parent.append(...children);
    return parent;
  };

  function card(title, meta) {
    const box = el("figure", "artifact enter");
    append(box, append(el("figcaption", "artifact-head"), el("strong", "", title), el("span", "", meta)));
    return box;
  }

  // Artifacts ---------------------------------------------------------------
  function framesArtifact() {
    const box = card("renders/frames.zip", "48 frames · 1920×1080 · CUDA");
    const grid = el("div", "frames");
    for (const number of [1, 16, 32, 48]) {
      const frame = el("div", "frame");
      frame.append(el("span", "ball"), el("span", "label", `#${String(number).padStart(2, "0")}`));
      grid.append(frame);
    }
    box.append(grid);
    return box;
  }

  function chartArtifact() {
    const box = card("charts/growth.png", "Revenue growth, Q2 → Q3");
    const chart = el("div", "chart");
    for (const [region, value, top] of [["West", 31, true], ["North", 11], ["East", 8], ["South", 5]]) {
      const bar = el("span", top ? "bar top" : "bar");
      bar.style.setProperty("--value", `${(value / 31) * 100}%`);
      chart.append(append(el("div", "row"), el("span", "name", region), append(el("span", "track"), bar), el("span", "value", `+${value}%`)));
    }
    box.append(chart);
    return box;
  }

  function siteArtifact() {
    const box = card("bakery · published", "Static site · 3 pages");
    const browser = el("div", "browser");
    append(browser, append(el("div", "browser-bar"), el("i"), el("i"), el("i"), el("span", "address", "your public site link")));
    const page = el("div", "site");
    append(page,
      append(el("div", "site-nav"), el("strong", "", "Golden Crust"), el("span", "", "Menu · Visit · Order")),
      append(el("div", "site-hero"), el("h4", "", "Fresh bread, every morning."), el("span", "site-button", "See today's bakes")),
      append(el("div", "site-tiles"), el("span", "tile sourdough", "Sourdough"), el("span", "tile croissant", "Croissants"), el("span", "tile tart", "Fruit tarts")));
    browser.append(page);
    box.append(browser);
    return box;
  }

  function scheduleArtifact() {
    const box = card("metrics-report", "Scheduled job");
    const list = el("ul", "schedule");
    for (const [when, what, done] of [
      ["Just now", "reports/daily.md · 12,480 rows", true],
      ["Tomorrow 08:00", "Next run"],
      ["Thu 08:00", "Upcoming"],
      ["Fri 08:00", "Upcoming"],
    ]) {
      list.append(append(el("li", done ? "done" : ""), el("strong", "", when), el("span", "", what)));
    }
    box.append(append(el("div", "schedule-head"), el("span", "pill", "Daily at 08:00"), el("span", "", "Runs in an isolated sandbox")), list);
    return box;
  }

  const scenarios = {
    render: {
      prompt: "Render my Blender scene on a GPU and send me the frames.",
      steps: ["Create GPU sandbox · blender-gpu", "Render frames 1–48 on CUDA", "Save frames to your storage"],
      reply: ["Done.", " All 48 frames rendered on the GPU in about three minutes and are saved in your storage."],
      artifact: framesArtifact,
    },
    analyze: {
      prompt: "Analyze sales.csv and tell me which region grew fastest.",
      steps: ["Create Python sandbox", "Run pandas analysis on sales.csv", "Save chart to your storage"],
      reply: ["West grew fastest,", " up 31% from Q2 to Q3 — almost three times the next region."],
      artifact: chartArtifact,
    },
    site: {
      prompt: "Build a simple landing page for my bakery and publish it.",
      steps: ["Create Node sandbox", "Build the site", "Publish static website"],
      reply: ["Your site is live.", " Here's a preview — share the link whenever you're ready."],
      artifact: siteArtifact,
    },
    schedule: {
      prompt: "Every morning at 8, refresh my metrics report.",
      steps: ["Create daily automation · 08:00", "Run it once now"],
      reply: ["Scheduled.", " The report refreshes every day at 8:00, and today's copy is already done."],
      artifact: scheduleArtifact,
    },
  };
  const order = Object.keys(scenarios);

  let run = 0;
  let auto = true;
  let cycleTimer = 0;
  const wait = (ms, id) => new Promise((resolve, reject) => {
    if (reduced) return resolve();
    setTimeout(() => (id === run ? resolve() : reject(new Error("stale"))), ms);
  });

  function select(name) {
    for (const button of picks) {
      const active = button.dataset.demoPick === name;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
  }

  async function play(name) {
    const id = ++run;
    clearTimeout(cycleTimer);
    const scenario = scenarios[name];
    select(name);
    chat.replaceChildren();
    try {
      chat.append(el("div", "bubble user enter", scenario.prompt));
      await wait(600, id);
      const work = el("div", "work-steps enter");
      chat.append(work);
      for (const text of scenario.steps) {
        const step = append(el("div", "work-step running"), el("span", "step-icon"), el("span", "", text));
        work.append(step);
        await wait(850, id);
        step.className = "work-step done";
      }
      await wait(300, id);
      const reply = el("div", "bubble agent enter");
      reply.append(el("strong", "", scenario.reply[0]), scenario.reply[1]);
      chat.append(reply);
      await wait(450, id);
      chat.append(scenario.artifact());
    } catch {
      return; // another example took over
    }
    if (auto && !reduced) {
      cycleTimer = setTimeout(() => {
        if (id === run) play(order[(order.indexOf(name) + 1) % order.length]);
      }, 6500);
    }
  }

  for (const button of picks) {
    button.addEventListener("click", () => {
      auto = false;
      play(button.dataset.demoPick);
    });
  }
  replay?.addEventListener("click", () => {
    auto = false;
    const current = picks.find((button) => button.classList.contains("active"));
    play(current ? current.dataset.demoPick : order[0]);
  });

  const start = () => play(order[0]);
  if ("IntersectionObserver" in window && !reduced) {
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        observer.disconnect();
        start();
      }
    }, { threshold: 0.35 });
    observer.observe(root);
  } else {
    start();
  }
})();

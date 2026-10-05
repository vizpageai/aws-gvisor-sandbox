"use strict";

// Interactive hero demo: replays an example conversation and the sandbox
// session behind it. All content is static example data, rendered with
// textContent only.
(() => {
  const root = document.querySelector("[data-demo]");
  if (!root) return;
  const chat = root.querySelector("[data-demo-chat]");
  const term = root.querySelector("[data-demo-terminal]");
  const label = root.querySelector("[data-demo-label]");
  const picks = [...document.querySelectorAll("[data-demo-pick]")];
  const replay = document.querySelector("[data-demo-replay]");
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  // Each step pairs a tool call in the chat with the log lines it produces.
  const scenarios = {
    render: {
      sandbox: "render-studio",
      prompt: "Render my Blender scene on a GPU and send me the frames.",
      steps: [
        { tool: "create_gpu_sandbox · blender-gpu", lines: [
          ["prompt", "create sandbox ", ["value", "render-studio"], " --gpu l4"],
          ["out", "isolation  ", ["ok", "enabled"]],
          ["out", "gpu        ", ["value", "NVIDIA L4"]],
          ["out", "status     ", ["ok", "ready in 6.7s"]],
        ] },
        { tool: "run_command · blender -b scene.blend -a", lines: [
          ["prompt", "blender -b scene.blend -a"],
          ["out", "device     ", ["value", "CUDA"]],
          ["out", "frames     ", ["value", "48 / 48"]],
        ] },
        { tool: "save_workspace_file_to_object_storage", lines: [
          ["prompt", "save frames.zip to storage"],
          ["out", ["ok", "saved"], " renders/frames.zip"],
        ] },
      ],
      reply: ["Done.", " All 48 frames rendered on the GPU and saved to your storage as renders/frames.zip."],
    },
    analyze: {
      sandbox: "sales-analysis",
      prompt: "Analyze sales.csv and tell me which region grew fastest.",
      steps: [
        { tool: "create_sandbox · python", lines: [
          ["prompt", "create sandbox ", ["value", "sales-analysis"], " --instant"],
          ["out", "status     ", ["ok", "ready in 1.3s"]],
        ] },
        { tool: "run_python · pandas growth by region", lines: [
          ["prompt", "python analyze.py sales.csv"],
          ["out", "region   q2      q3      growth"],
          ["out", "west     412k    540k    ", ["ok", "+31%"]],
          ["out", "north    388k    431k    ", ["value", "+11%"]],
          ["out", "south    296k    310k    ", ["value", "+5%"]],
        ] },
        { tool: "save_workspace_file_to_object_storage", lines: [
          ["prompt", "save growth.png to storage"],
          ["out", ["ok", "saved"], " charts/growth.png"],
        ] },
      ],
      reply: ["West grew fastest", ", up 31% from Q2 to Q3. I saved a chart to charts/growth.png."],
    },
    site: {
      sandbox: "bakery-site",
      prompt: "Build a simple landing page for my bakery and publish it.",
      steps: [
        { tool: "create_sandbox · node", lines: [
          ["prompt", "create sandbox ", ["value", "bakery-site"], " --instant"],
          ["out", "status     ", ["ok", "ready in 1.1s"]],
        ] },
        { tool: "run_command · npm run build", lines: [
          ["prompt", "npm run build"],
          ["out", "dist/index.html   ", ["value", "6.2 kB"]],
          ["out", "dist/styles.css   ", ["value", "3.8 kB"]],
          ["out", ["ok", "built"], " in 1.9s"],
        ] },
        { tool: "publish_static_website · bakery", lines: [
          ["prompt", "publish dist/ as ", ["value", "bakery"]],
          ["out", ["ok", "live"], " at your public site link"],
        ] },
      ],
      reply: ["Your site is live.", " I published it to a public link you can share, and kept the source in your workspace."],
    },
    schedule: {
      sandbox: "metrics-report",
      prompt: "Every morning at 8, refresh my metrics report.",
      steps: [
        { tool: "create_sandbox_automation · daily 08:00", lines: [
          ["prompt", "schedule ", ["value", "metrics-report"], " cron 0 8 * * *"],
          ["out", "next run   ", ["value", "tomorrow 08:00"]],
        ] },
        { tool: "submit_sandbox_job · run once now", lines: [
          ["prompt", "python report.py"],
          ["out", "rows       ", ["value", "12,480"]],
          ["out", ["ok", "saved"], " reports/daily.md"],
        ] },
      ],
      reply: ["Scheduled.", " The report refreshes every day at 8:00. I ran it once now so today's copy is ready."],
    },
  };
  const order = Object.keys(scenarios);

  let run = 0; // bumps on every start so stale timers stop
  let auto = true;
  let cycleTimer = 0;

  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const wait = (ms, id) => new Promise((resolve, reject) => {
    if (reduced) return resolve();
    setTimeout(() => (id === run ? resolve() : reject(new Error("stale"))), ms);
  });

  function line(spec) {
    const [kind, ...parts] = spec;
    const row = document.createDocumentFragment();
    if (kind === "prompt") row.append(el("span", "prompt", "› "));
    else row.append("  ");
    for (const part of parts) {
      row.append(Array.isArray(part) ? el("span", part[0], part[1]) : part);
    }
    row.append("\n");
    return row;
  }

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
    root.classList.add("playing");
    chat.replaceChildren(el("span", "chat-label", "In your assistant"));
    term.replaceChildren(el("span", "comment", "# what runs behind the conversation\n"));
    label.textContent = `sandbox · ${scenario.sandbox}`;
    try {
      chat.append(el("div", "bubble user enter", scenario.prompt));
      await wait(650, id);
      for (const step of scenario.steps) {
        const typing = el("div", "typing enter");
        typing.append(el("i"), el("i"), el("i"));
        chat.append(typing);
        await wait(520, id);
        typing.replaceWith(el("span", "tool-chip enter", step.tool));
        for (const spec of step.lines) {
          term.append(line(spec));
          await wait(170, id);
        }
        term.append("\n");
        await wait(280, id);
      }
      const reply = el("div", "bubble agent enter");
      reply.append(el("strong", "", scenario.reply[0]), scenario.reply[1]);
      chat.append(reply);
    } catch {
      return; // another scenario took over
    }
    root.classList.remove("playing");
    if (auto && !reduced) {
      cycleTimer = setTimeout(() => {
        if (id === run) play(order[(order.indexOf(name) + 1) % order.length]);
      }, 5200);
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

  // Start when the demo scrolls into view; the static markup stays until then.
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

// field.js - animated isometric "compute field" (shared with www.vizpageai.com).
// Usage: <canvas class="field" data-seed="3"></canvas>  (any number per page)
{
  const reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;
  const N = 18;

  function rng(seed) { // small deterministic PRNG so the scene is the same on every visit
    let s = seed >>> 0 || 1;
    return () => ((s = (s * 1664525 + 1013904223) >>> 0) / 4294967296);
  }

  function field(canvas) {
    const ctx = canvas.getContext('2d');
    const rand = rng(Number(canvas.dataset.seed || 7));
    const cells = [];
    for (let i = 0; i < N; i++) for (let j = 0; j < N; j++) {
      const r = rand();
      cells.push({ i, j, block: r < 0.3, gpu: r < 0.045, amp: 0.5 + rand() * 1.4, ph: rand() * 6.28 });
    }
    const packets = Array.from({ length: 9 }, () => ({ lane: Math.floor(rand() * N), off: rand() * N, sp: 0.6 + rand() * 0.9, dir: rand() < 0.5 }));
    let W = 0, H = 0, w = 0, cx = 0, oy = 0, visible = true, last = 0;

    function size() {
      const dpr = Math.min(devicePixelRatio || 1, 2);
      W = canvas.clientWidth; H = canvas.clientHeight;
      canvas.width = W * dpr; canvas.height = H * dpr;
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      w = Math.max(W * 0.62 / N, H * 1.15 / N);
      cx = W * 0.62; oy = H * 0.5 - (N * w) / 2 - w * 1.5;
    }
    const P = (i, j) => [cx + (i - j) * w, oy + (i + j) * w / 2];
    function poly(pts, fill) { ctx.beginPath(); ctx.moveTo(pts[0][0], pts[0][1]); for (const p of pts.slice(1)) ctx.lineTo(p[0], p[1]); ctx.closePath(); ctx.fillStyle = fill; ctx.fill(); }

    function draw(t) {
      const g = ctx.createLinearGradient(0, 0, 0, H);
      g.addColorStop(0, '#0b0c10'); g.addColorStop(1, '#151821');
      ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
      ctx.lineWidth = 1;
      for (const c of cells) { // grid
        const [x, y] = P(c.i, c.j);
        ctx.strokeStyle = 'rgba(255,255,255,0.055)';
        ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x + w, y + w / 2); ctx.lineTo(x, y + w); ctx.lineTo(x - w, y + w / 2); ctx.closePath(); ctx.stroke();
      }
      for (const p of packets) { // data moving along lanes
        const pos = (p.off + t * 0.0012 * p.sp) % N;
        const [x, y] = p.dir ? P(pos, p.lane) : P(p.lane, pos);
        ctx.fillStyle = 'rgba(244,61,50,0.9)';
        ctx.beginPath(); ctx.arc(x, y + w / 2, Math.max(2, w * 0.07), 0, 6.283); ctx.fill();
      }
      const order = cells.filter(c => c.block).sort((a, b) => (a.i + a.j) - (b.i + b.j));
      for (const c of order) { // blocks, back to front
        const [x, y] = P(c.i, c.j);
        const h = w * c.amp * (0.45 + 0.55 * (0.5 + 0.5 * Math.sin(t * 0.0007 + c.ph)));
        const top = [[x, y - h], [x + w, y + w / 2 - h], [x, y + w - h], [x - w, y + w / 2 - h]];
        const left = [[x - w, y + w / 2 - h], [x, y + w - h], [x, y + w], [x - w, y + w / 2]];
        const right = [[x, y + w - h], [x + w, y + w / 2 - h], [x + w, y + w / 2], [x, y + w]];
        if (c.gpu) {
          ctx.globalAlpha = 0.18; poly([[x, y - w * 0.6], [x + w * 1.8, y + w / 2], [x, y + w * 1.6], [x - w * 1.8, y + w / 2]], '#F43D32'); ctx.globalAlpha = 1;
          poly(left, '#c22a21'); poly(right, '#8e1d16'); poly(top, '#ff6a5f');
        } else {
          poly(left, '#232733'); poly(right, '#181b23'); poly(top, '#353a48');
        }
        ctx.strokeStyle = c.gpu ? 'rgba(255,255,255,0.55)' : 'rgba(255,255,255,0.14)';
        ctx.beginPath(); ctx.moveTo(...top[3]); ctx.lineTo(...top[2]); ctx.lineTo(...top[1]); ctx.stroke();
      }
    }

    function loop(t) {
      if (visible && t - last > 33) { draw(t); last = t; }
      requestAnimationFrame(loop);
    }
    const ro = new ResizeObserver(() => { size(); draw(last || 0); });
    ro.observe(canvas);
    const io = new IntersectionObserver(es => { visible = es[0].isIntersecting; });
    io.observe(canvas);
    size(); draw(0);
    if (!reduce) requestAnimationFrame(loop);
  }

  document.querySelectorAll('canvas.field').forEach(field);
}

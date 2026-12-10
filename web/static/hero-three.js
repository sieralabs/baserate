(function () {
  "use strict";

  const reduceMq =
    typeof window.matchMedia === "function"
      ? window.matchMedia("(prefers-reduced-motion: reduce)")
      : null;
  let reducedMotion = Boolean(reduceMq && reduceMq.matches);

  /* ---------- 1. Parallax scroll motion + progressive reveals ---------- */
  const hero = document.getElementById("overview");
  const heroStage = hero ? hero.querySelector(".hero-stage") : null;
  const heroCopy = hero ? hero.querySelector(".hero-copy") : null;
  const heroPanel = hero ? hero.querySelector(".hero-panel") : null;
  const progressBar = document.getElementById("scroll-progress");

  let targetScroll = window.scrollY || 0;
  let smoothScroll = targetScroll;
  let pointerClientX = 0;
  let pointerClientY = 0;
  let pointerNormX = 0;
  let pointerNormY = 0;
  let scheduleTick = function () {};
  let rafId = 0;
  let progressRaf = 0;
  let refreshProgress = function () {};

  window.addEventListener(
    "scroll",
    function () {
      targetScroll = window.scrollY || 0;
      if (reducedMotion || !(heroInView && renderer)) {
        refreshProgress();
      }
      scheduleTick();
    },
    { passive: true }
  );

  window.addEventListener(
    "pointermove",
    function (e) {
      pointerClientX = e.clientX;
      pointerClientY = e.clientY;
      pointerNormX = (e.clientX / Math.max(1, window.innerWidth) - 0.5) * 2;
      pointerNormY = (e.clientY / Math.max(1, window.innerHeight) - 0.5) * 2;
    },
    { passive: true }
  );

  // Subtle hover light tracking for Tier-1 cards
  document.querySelectorAll(".hero-panel, .cal-kpi, .uc-card, .biz-card, .m-item").forEach(function (card) {
    card.addEventListener(
      "pointermove",
      function (e) {
        if (reducedMotion) return;
        const r = card.getBoundingClientRect();
        card.style.setProperty("--mx", (e.clientX - r.left).toFixed(1) + "px");
        card.style.setProperty("--my", (e.clientY - r.top).toFixed(1) + "px");
      },
      { passive: true }
    );
  });

  // Progressive reveal only on elements below initial fold so static tests never fail
  let pendingReveals = [];
  function sweepReveals() {
    if (!pendingReveals.length) return;
    const cutoff = (window.innerHeight || 800) * 0.96;
    pendingReveals = pendingReveals.filter(function (el) {
      if (el.getBoundingClientRect().top <= cutoff) {
        el.classList.add("is-in");
        return false;
      }
      return true;
    });
  }

  if (!reducedMotion && typeof IntersectionObserver !== "undefined") {
    const targets = Array.from(
      document.querySelectorAll(
        ".workspace-lower > *, .calibration .section-head, .cal-kpi, .cal-table-wrap, .usecases .section-head, .uc-card, .business .section-head, .biz-card, .biz-moat, .faq .section-head, .faq-item, .method .section-head, .m-item"
      )
    );
    const vh = window.innerHeight || 800;
    const io = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting || entry.boundingClientRect.top <= vh) {
            entry.target.classList.add("is-in");
            io.unobserve(entry.target);
          }
        });
      },
      { rootMargin: "0px 0px -4% 0px", threshold: 0.02 }
    );

    targets.forEach(function (el, idx) {
      const rect = el.getBoundingClientRect();
      if (rect.top > vh * 0.94) {
        el.classList.add("reveal");
        const step = idx % 3;
        if (step === 1) el.classList.add("reveal-d1");
        if (step === 2) el.classList.add("reveal-d2");
        io.observe(el);
        pendingReveals.push(el);
      }
    });
  }

  // Smooth parallax driver (works even if WebGL is unavailable)
  function applyParallax(scrollVal) {
    sweepReveals();
    const doc = document.documentElement;
    const maxScroll = Math.max(1, doc.scrollHeight - window.innerHeight);
    const ratio = Math.min(1, Math.max(0, scrollVal / maxScroll));

    if (progressBar) {
      progressBar.style.transform = "scaleX(" + ratio.toFixed(4) + ")";
    }

    if (reducedMotion || !hero) return;

    const heroH = Math.max(360, hero.offsetHeight || 560);
    const p = Math.min(1.35, Math.max(0, scrollVal / heroH));
    const narrow = window.innerWidth < 768;

    if (heroStage) {
      heroStage.style.transform = "translate3d(0," + (p * (narrow ? 24 : 44)).toFixed(2) + "px,0)";
    }
    if (heroCopy) {
      heroCopy.style.transform = "translate3d(0," + (-p * (narrow ? 10 : 24)).toFixed(2) + "px,0)";
    }
    if (heroPanel) {
      heroPanel.style.transform = "translate3d(0," + (p * (narrow ? 8 : 22)).toFixed(2) + "px,0)";
    }
  }

  /* ---------- 2. Three.js WebGL Survival Manifold ---------- */
  const canvas = document.getElementById("hero-canvas");
  let renderer = null;
  let scene = null;
  let camera = null;
  let root = null;
  let ptGeo = null;
  let dustGeo = null;
  let lineMat = null;
  let COLS = 44;
  let ROWS = 28;
  let COUNT = COLS * ROWS;
  let DUST = 90;
  let baseCoords = null;
  let dustSeed = null;

  function survivalShape(u, v, t) {
    const decay = Math.exp(-1.15 * Math.max(0, u + 0.6));
    const ridge = Math.cos(v * 2.1) * 0.45 + 0.55;
    const wave =
      Math.sin(u * 2.8 - t * 0.65 + v * 1.4) * 0.34 +
      Math.cos(v * 3.1 + t * 0.45) * 0.22;
    return decay * ridge * 2.15 - 0.75 + wave;
  }

  if (canvas && typeof window.THREE !== "undefined") {
    const THREE = window.THREE;
    try {
      renderer = new THREE.WebGLRenderer({
        canvas,
        antialias: true,
        alpha: true,
        powerPreference: "high-performance",
      });
    } catch (_) {
      canvas.style.display = "none";
      renderer = null;
    }

    if (renderer) {
      renderer.setClearColor(0x000000, 0);
      scene = new THREE.Scene();
      camera = new THREE.PerspectiveCamera(44, 1, 0.1, 100);
      camera.position.set(1.1, 3.9, 10.2);
      camera.lookAt(0.6, -0.35, 0);

      root = new THREE.Group();
      root.rotation.x = -0.18;
      scene.add(root);

      const WIDTH = 18;
      const DEPTH = 11;
      const positions = new Float32Array(COUNT * 3);
      const colors = new Float32Array(COUNT * 3);
      baseCoords = new Float32Array(COUNT * 2);

      const mint = new THREE.Color(0x5eead4);
      const lav = new THREE.Color(0xd6adf2);
      const dim = new THREE.Color(0x3a4350);

      let idx = 0;
      for (let r = 0; r < ROWS; r++) {
        const v = (r / (ROWS - 1)) * 2 - 1;
        for (let c = 0; c < COLS; c++) {
          const u = (c / (COLS - 1)) * 2 - 1;
          const x = u * (WIDTH * 0.5);
          const z = v * (DEPTH * 0.5);
          const y = survivalShape(u, v, 0);

          positions[idx * 3] = x;
          positions[idx * 3 + 1] = y;
          positions[idx * 3 + 2] = z;

          baseCoords[idx * 2] = u;
          baseCoords[idx * 2 + 1] = v;

          const crest = Math.max(0, Math.min(1, (y + 0.9) / 2.6));
          const cMix = dim
            .clone()
            .lerp(lav, crest * 0.55)
            .lerp(mint, Math.pow(crest, 1.35));
          colors[idx * 3] = cMix.r;
          colors[idx * 3 + 1] = cMix.g;
          colors[idx * 3 + 2] = cMix.b;

          idx++;
        }
      }

      ptGeo = new THREE.BufferGeometry();
      ptGeo.setAttribute("position", new THREE.BufferAttribute(positions, 3));
      ptGeo.setAttribute("color", new THREE.BufferAttribute(colors, 3));

      const ptMat = new THREE.PointsMaterial({
        size: 0.095,
        vertexColors: true,
        transparent: true,
        opacity: 0.9,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
      });
      root.add(new THREE.Points(ptGeo, ptMat));

      const lineIndices = [];
      for (let r = 0; r < ROWS; r += 2) {
        for (let c = 0; c < COLS - 1; c++) {
          const a = r * COLS + c;
          lineIndices.push(a, a + 1);
        }
      }
      const lineGeo = new THREE.BufferGeometry();
      lineGeo.setAttribute("position", ptGeo.attributes.position);
      lineGeo.setAttribute("color", ptGeo.attributes.color);
      lineGeo.setIndex(lineIndices);

      lineMat = new THREE.LineBasicMaterial({
        vertexColors: true,
        transparent: true,
        opacity: 0.24,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
      });
      root.add(new THREE.LineSegments(lineGeo, lineMat));

      const dustPos = new Float32Array(DUST * 3);
      dustSeed = new Float32Array(DUST);
      for (let i = 0; i < DUST; i++) {
        dustPos[i * 3] = (Math.random() - 0.5) * 20;
        dustPos[i * 3 + 1] = Math.random() * 4.6 - 0.8;
        dustPos[i * 3 + 2] = (Math.random() - 0.5) * 11;
        dustSeed[i] = Math.random() * Math.PI * 2;
      }
      dustGeo = new THREE.BufferGeometry();
      dustGeo.setAttribute("position", new THREE.BufferAttribute(dustPos, 3));
      const dustMat = new THREE.PointsMaterial({
        size: 0.055,
        color: 0xd6adf2,
        transparent: true,
        opacity: 0.46,
        depthWrite: false,
        blending: THREE.AdditiveBlending,
      });
      root.add(new THREE.Points(dustGeo, dustMat));

      let width = 0;
      let height = 0;
      function resize() {
        const parent = canvas.parentElement || canvas;
        const rect = parent.getBoundingClientRect();
        const w = Math.max(240, Math.round(rect.width || window.innerWidth));
        const h = Math.max(240, Math.round(rect.height || 520));
        if (w === width && h === height) return;
        width = w;
        height = h;
        renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
        renderer.setSize(w, h, false);
        camera.aspect = w / h;
        camera.updateProjectionMatrix();
        if (reducedMotion) {
          renderer.render(scene, camera);
        }
      }

      const ro =
        typeof ResizeObserver !== "undefined" ? new ResizeObserver(resize) : null;
      if (ro && canvas.parentElement) ro.observe(canvas.parentElement);
      window.addEventListener("resize", () => {
        resize();
        scheduleTick();
      }, { passive: true });
      resize();
    }
  }

  let heroInView = true;
  if (canvas && typeof IntersectionObserver !== "undefined") {
    const heroTarget = canvas.closest("section") || canvas;
    const heroIo = new IntersectionObserver(
      (entries) => {
        entries.forEach((entry) => {
          heroInView = entry.isIntersecting;
          if (heroInView) {
            if (reducedMotion && renderer && scene && camera) {
              renderer.render(scene, camera);
            } else {
              scheduleTick();
            }
          }
        });
      },
      { threshold: 0.01 },
    );
    heroIo.observe(heroTarget);
  }

  let smoothX = 0;
  let smoothY = 0;
  const start = performance.now();

  function tick(now) {
    rafId = 0;
    const t = reducedMotion ? 0 : (now - start) * 0.001;
    const scrollDelta = Math.abs(targetScroll - smoothScroll);
    const scrollChanging = !reducedMotion && scrollDelta >= 0.05;
    if (scrollChanging) {
      smoothScroll += (targetScroll - smoothScroll) * 0.095;
      if (Math.abs(targetScroll - smoothScroll) < 0.05) smoothScroll = targetScroll;
    } else {
      smoothScroll = targetScroll;
    }

    applyParallax(smoothScroll);

    const webglActive = Boolean(heroInView && renderer && scene && camera && root);
    if (webglActive) {
      const heroScroll = Math.min(1.6, Math.max(0, smoothScroll / Math.max(1, window.innerHeight)));
      const w = canvas ? canvas.clientWidth : window.innerWidth;
      const baseZ = w < 760 ? 11.4 : 10.2;
      const baseY = w < 760 ? 4.4 : 3.9;
      const baseX = w < 760 ? 0.3 : 1.1;

      if (!reducedMotion) {
        const posAttr = ptGeo.attributes.position;
        const arr = posAttr.array;
        for (let i = 0; i < COUNT; i++) {
          const u = baseCoords[i * 2];
          const v = baseCoords[i * 2 + 1];
          arr[i * 3 + 1] = survivalShape(u, v, t);
        }
        posAttr.needsUpdate = true;

        const dArr = dustGeo.attributes.position.array;
        for (let i = 0; i < DUST; i++) {
          dArr[i * 3 + 1] += Math.sin(t * 0.9 + dustSeed[i]) * 0.0022;
        }
        dustGeo.attributes.position.needsUpdate = true;

        smoothX += (pointerNormX - smoothX) * 0.045;
        smoothY += (pointerNormY - smoothY) * 0.045;
        root.rotation.y = smoothX * 0.16 + heroScroll * 0.22 + Math.sin(t * 0.15) * 0.04;
        root.rotation.x = -0.18 + smoothY * 0.06 + heroScroll * 0.28;
        root.position.y = -heroScroll * 1.1;
        camera.position.set(baseX + smoothX * 0.35, baseY - heroScroll * 0.7, baseZ + heroScroll * 2.1);
        camera.lookAt(w < 760 ? 0 : 0.6, -0.35 - heroScroll * 0.4, 0);
        if (lineMat) lineMat.opacity = Math.max(0.08, 0.24 - heroScroll * 0.12);
      }

      renderer.render(scene, camera);
    }

    if (!reducedMotion && !document.hidden && (scrollChanging || (heroInView && renderer))) {
      scheduleTick();
    }
  }

  scheduleTick = function () {
    if (document.hidden || rafId) return;
    const scrollChanged = Math.abs(targetScroll - smoothScroll) >= 0.05;
    if (!scrollChanged && (reducedMotion || !(heroInView && renderer))) return;
    rafId = window.requestAnimationFrame(tick);
  };

  refreshProgress = function () {
    if (document.hidden || rafId || progressRaf) return;
    progressRaf = window.requestAnimationFrame(function () {
      progressRaf = 0;
      if (document.hidden || rafId) return;
      targetScroll = window.scrollY || 0;
      if (reducedMotion || !(heroInView && renderer)) {
        smoothScroll = targetScroll;
      }
      applyParallax(smoothScroll);
    });
  };

  window.addEventListener("resize", refreshProgress, { passive: true });
  document.addEventListener("toggle", refreshProgress, true);
  if (typeof ResizeObserver !== "undefined" && document.body) {
    try {
      new ResizeObserver(refreshProgress).observe(document.body);
    } catch (_) {}
  }

  if (reduceMq) {
    const onReduceChange = function (e) {
      reducedMotion = Boolean(e && e.matches);
      if (reducedMotion) {
        if (rafId) {
          window.cancelAnimationFrame(rafId);
          rafId = 0;
        }
        smoothScroll = targetScroll;
        applyParallax(smoothScroll);
        if (heroInView && renderer && scene && camera) {
          renderer.render(scene, camera);
        }
      } else {
        refreshProgress();
        if (!document.hidden && heroInView) {
          scheduleTick();
        }
      }
    };
    if (typeof reduceMq.addEventListener === "function") {
      reduceMq.addEventListener("change", onReduceChange);
    } else if (typeof reduceMq.addListener === "function") {
      reduceMq.addListener(onReduceChange);
    }
  }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      if (rafId) {
        window.cancelAnimationFrame(rafId);
        rafId = 0;
      }
      if (progressRaf) {
        window.cancelAnimationFrame(progressRaf);
        progressRaf = 0;
      }
      return;
    }
    refreshProgress();
    if (!reducedMotion) {
      scheduleTick();
    }
  });

  tick(start);
})();

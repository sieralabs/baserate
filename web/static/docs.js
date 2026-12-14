"use strict";

(() => {
  const healthBadge = document.getElementById("docs-health-badge");
  const statusEl = document.getElementById("status");
  const pulseEl = document.getElementById("pulse");

  fetch("/api/health")
    .then((res) => (res.ok ? res.json() : null))
    .then((data) => {
      if (!data) return;
      if (statusEl) {
        const pools = Number(data.registry_pools || 0);
        statusEl.textContent = pools ? `${pools.toLocaleString("en-US")} pools` : "live";
      }
      if (pulseEl) pulseEl.classList.add("on");
      if (healthBadge && data.registry_pools) {
        healthBadge.textContent = `LIVE · ${Number(data.registry_pools).toLocaleString("en-US")} births · Brier ${data.heldout_brier}`;
      }
    })
    .catch(() => {});

  // Mobile TOC toggle
  const tocBtn = document.getElementById("docs-toc-toggle");
  const tocDrawer = document.getElementById("docs-toc-drawer");
  if (tocBtn && tocDrawer) {
    tocBtn.addEventListener("click", () => {
      const open = tocDrawer.hidden;
      tocDrawer.hidden = !open;
      tocBtn.setAttribute("aria-expanded", open ? "true" : "false");
    });
    tocDrawer.querySelectorAll("a[href^='#']").forEach((link) => {
      link.addEventListener("click", () => {
        tocDrawer.hidden = true;
        tocBtn.setAttribute("aria-expanded", "false");
      });
    });
  }

  // Filter sections across sidebar and mobile drawer
  const filterInputs = Array.from(document.querySelectorAll("[data-docs-filter]"));
  const navGroups = Array.from(document.querySelectorAll("[data-docs-group]"));
  const applyFilter = (val) => {
    const q = val.trim().toLowerCase();
    filterInputs.forEach((inp) => {
      if (inp.value !== val) inp.value = val;
    });
    navGroups.forEach((group) => {
      let visibleCount = 0;
      group.querySelectorAll("li").forEach((li) => {
        const text = (li.textContent || "").toLowerCase();
        const kw = (li.getAttribute("data-keywords") || "").toLowerCase();
        const show = !q || text.includes(q) || kw.includes(q);
        li.hidden = !show;
        if (show) visibleCount += 1;
      });
      group.hidden = visibleCount === 0;
    });
  };
  filterInputs.forEach((inp) => {
    inp.addEventListener("input", () => applyFilter(inp.value));
  });

  // Scroll-spy for section highlights
  const sectionIds = [
    "overview",
    "quickstart",
    "calibration",
    "rest-api",
    "sdk",
    "mcp",
    "blinks",
    "billing",
  ];
  const navLinks = Array.from(document.querySelectorAll(".br-docs-nav-link"));
  const updateActive = () => {
    const probeY = window.scrollY + 140;
    let active = sectionIds[0];
    for (const id of sectionIds) {
      const el = document.getElementById(id);
      if (!el) continue;
      const top = el.getBoundingClientRect().top + window.scrollY;
      if (probeY >= top) active = id;
    }
    navLinks.forEach((a) => {
      a.classList.toggle("is-active", a.getAttribute("href") === `#${active}`);
    });
  };
  window.addEventListener("scroll", updateActive, { passive: true });
  updateActive();

  // Copy buttons
  document.querySelectorAll("[data-copy-target]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const id = btn.getAttribute("data-copy-target");
      const target = id ? document.getElementById(id) : null;
      if (!target) return;
      try {
        await navigator.clipboard.writeText(target.textContent || "");
        const prev = btn.textContent;
        btn.textContent = "Copied ✓";
        setTimeout(() => {
          btn.textContent = prev;
        }, 1600);
      } catch {}
    });
  });
})();

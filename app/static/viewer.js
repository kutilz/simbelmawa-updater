/* Zoom & pan viewer untuk nota (gambar / PDF yang sudah dirender jadi PNG).
   Dipakai dengan markup:
     <div class="zoompan"><img src="..."></div>
   Tombol opsional di dalam .zoompan: <button data-zoom="0.4">  data-zoom="0" = reset.
   Aman dipanggil ulang: hanya memasang sekali per elemen (flag data-zp).
   Re-init otomatis setelah swap HTMX (drawer nota di-inject via HTMX). */
(function () {
  function clamp(v, lo, hi) { return Math.min(hi, Math.max(lo, v)); }

  function setup(el) {
    if (el.dataset.zp) return;
    el.dataset.zp = "1";
    var img = el.querySelector("img");
    if (!img) return;

    var scale = 1, tx = 0, ty = 0;
    var panning = false, startX = 0, startY = 0, moved = false;

    function apply() {
      img.style.transform =
        "translate(" + tx + "px," + ty + "px) scale(" + scale + ")";
      el.classList.toggle("zoomed", scale > 1.01);
    }
    function reset() { scale = 1; tx = 0; ty = 0; apply(); }
    function zoomBy(f) {
      scale = clamp(scale + f, 1, 6);
      if (scale === 1) { tx = 0; ty = 0; }
      apply();
    }

    // wheel = zoom (di sekitar tengah, cukup untuk verifikasi nota)
    el.addEventListener("wheel", function (e) {
      e.preventDefault();
      zoomBy(-e.deltaY * 0.0016 * scale);
    }, { passive: false });

    // pan dengan pointer (mouse + sentuh) saat sudah di-zoom
    el.addEventListener("pointerdown", function (e) {
      if (e.target.closest("[data-zoom]")) return;
      if (scale <= 1.01) return;
      panning = true; moved = false;
      startX = e.clientX - tx; startY = e.clientY - ty;
      el.setPointerCapture(e.pointerId);
      el.classList.add("grabbing");
    });
    el.addEventListener("pointermove", function (e) {
      if (!panning) return;
      tx = e.clientX - startX; ty = e.clientY - startY; moved = true;
      apply();
    });
    function endPan() { panning = false; el.classList.remove("grabbing"); }
    el.addEventListener("pointerup", endPan);
    el.addEventListener("pointercancel", endPan);

    // dobel klik / ketuk = toggle zoom
    el.addEventListener("dblclick", function () {
      if (scale > 1.01) reset(); else { scale = 2.4; apply(); }
    });

    el.querySelectorAll("[data-zoom]").forEach(function (b) {
      b.addEventListener("click", function (e) {
        e.preventDefault();
        var f = parseFloat(b.dataset.zoom);
        if (f === 0) reset(); else zoomBy(f);
      });
    });

    apply();
  }

  function initZoomPan(root) {
    (root || document).querySelectorAll(".zoompan").forEach(setup);
  }

  // pemilih warna blok rencana: klik bulatan warna -> set input tersembunyi
  function initWarna(root) {
    (root || document).querySelectorAll(".warna-pick").forEach(function (box) {
      if (box.dataset.wp) return;
      box.dataset.wp = "1";
      var input = box.querySelector('input[name="warna"]');
      box.querySelectorAll(".sw").forEach(function (b) {
        b.addEventListener("click", function () {
          box.querySelectorAll(".sw").forEach(function (x) { x.classList.remove("on"); });
          b.classList.add("on");
          if (input) input.value = b.dataset.w;
        });
      });
    });
  }

  function initAll(root) { initZoomPan(root); initWarna(root); }

  window.initZoomPan = initZoomPan;
  document.addEventListener("DOMContentLoaded", function () { initAll(); });
  // drawer / fragmen disuntik lewat HTMX -> pasang ulang setelah konten masuk
  document.addEventListener("htmx:afterSwap", function (e) { initAll(e.target); });
  document.addEventListener("htmx:afterOnLoad", function () { initAll(); });
})();

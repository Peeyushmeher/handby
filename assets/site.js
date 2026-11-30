// Handby site: the orb (home), copy buttons and "this computer" tag (Get started). No network, no storage.
(function () {
  'use strict';

  // ---- the orb: a port of the iPhone app's PebbleOrb (ios/BossVoice/Orb.swift) to canvas.
  // Same jelly outline (four travelling sine waves on the radius), breathing, drifting highlight and halo;
  // colours come from tokens.css (--orb-*), the logo's palette, so the site has one colour system.
  var cv = document.getElementById('orb');
  if (cv && cv.getContext) {
    var ctx = cv.getContext('2d');
    var css = getComputedStyle(document.documentElement);
    var col = function (n) { return css.getPropertyValue(n).trim(); };
    var C = { hi: col('--orb-highlight'), amber: col('--orb-amber'), orange: col('--orb-orange'), coral: col('--orb-coral') };
    var reduce = window.matchMedia('(prefers-reduced-motion: reduce)');
    var size = 0, lv = 0;

    var resize = function () {
      var r = cv.getBoundingClientRect(), d = Math.min(window.devicePixelRatio || 1, 2);
      size = r.width; cv.width = Math.round(r.width * d); cv.height = Math.round(r.height * d);
      ctx.setTransform(d, 0, 0, d, 0, 0);
    };
    // the app's "speaking"-like wobble, driven by a slow pretend voice level instead of a microphone
    var radius = function (th, t, a, w) {
      return 1 + a * Math.sin(2 * th + w * t + 0.3)
        + a * 0.7 * Math.sin(3 * th - w * t * 1.3 + 0.63)
        + a * 0.45 * Math.sin(5 * th + w * t * 1.9 + 0.21)
        + a * 0.25 * Math.sin(7 * th - w * t * 2.6 + 0.48);
    };
    var hex = function (h, a) {
      var n = parseInt(h.slice(1), 16);
      return 'rgba(' + (n >> 16) + ',' + (n >> 8 & 255) + ',' + (n & 255) + ',' + a + ')';
    };
    var draw = function (t) {
      var s = size; if (!s) return;
      var target = 0.35 + 0.3 * Math.sin(t * 0.9) * Math.sin(t * 0.37 + 1);
      lv += (Math.max(0, target) - lv) * 0.05;
      var cx = s / 2, cy = s / 2 + s * 0.018 * Math.sin(t * 0.8);          // floats up and down
      var R = s * 0.30 * (1 + 0.02 * Math.sin(t * 1.2) + lv * 0.06);
      var a = 0.035 + lv * 0.05, w = 1.0;
      ctx.clearRect(0, 0, s, s);

      // soft halo
      var g = ctx.createRadialGradient(cx, cy, R * 0.6, cx, cy, R * 1.6);
      g.addColorStop(0, hex(C.orange, 0.26 + lv * 0.25)); g.addColorStop(1, hex(C.orange, 0));
      ctx.fillStyle = g; ctx.fillRect(0, 0, s, s);

      // the jelly body
      ctx.beginPath();
      for (var i = 0; i <= 120; i++) {
        var th = i / 120 * 2 * Math.PI, rr = R * radius(th, t, a, w);
        ctx[i ? 'lineTo' : 'moveTo'](cx + rr * Math.cos(th), cy + rr * Math.sin(th));
      }
      ctx.closePath();
      var ang = t * 0.4;                                                  // highlight drifts round the top
      var hx = cx + Math.cos(ang) * R * 0.35, hy = cy - R * 0.35 + Math.sin(ang) * R * 0.15;
      var b = ctx.createRadialGradient(hx, hy, R * 0.05, hx, hy, R * 1.45);
      b.addColorStop(0, C.hi); b.addColorStop(0.25, C.amber); b.addColorStop(0.55, C.orange); b.addColorStop(0.9, C.coral);
      ctx.fillStyle = b; ctx.fill();

      // the drifting inner lobe ("life" layer), warm light instead of the old sage
      ctx.save(); ctx.clip();
      var lx = cx + Math.cos(-t * 0.7) * R * 0.45, ly = cy + R * 0.45 + Math.sin(-t * 0.7) * R * 0.2;
      var l = ctx.createRadialGradient(lx, ly, 0, lx, ly, R * (0.8 + lv * 0.3));
      l.addColorStop(0, hex(C.hi, 0.45)); l.addColorStop(1, hex(C.hi, 0));
      ctx.fillStyle = l; ctx.fillRect(0, 0, s, s);
      ctx.restore();
    };

    var raf = 0, t0 = performance.now();
    var loop = function (now) { draw((now - t0) / 1000 + 3); raf = requestAnimationFrame(loop); };
    var start = function () {
      cancelAnimationFrame(raf); resize();
      if (reduce.matches) { lv = 0.3; draw(3); }                          // one still frame, like the app with Reduce Motion
      else raf = requestAnimationFrame(loop);
    };
    // only animate while it is on screen
    if ('IntersectionObserver' in window) {
      new IntersectionObserver(function (e) {
        if (e[0].isIntersecting) start(); else cancelAnimationFrame(raf);
      }).observe(cv);
    } else start();
    window.addEventListener('resize', start);
    if (reduce.addEventListener) reduce.addEventListener('change', start);
  }

  // ---- copy buttons (hidden without JS; the command stays selectable)
  document.querySelectorAll('.cmd').forEach(function (box) {
    var btn = box.querySelector('.copy'), pre = box.querySelector('pre');
    if (!btn || !pre || !navigator.clipboard) return;
    btn.hidden = false;
    btn.addEventListener('click', function () {
      navigator.clipboard.writeText(btn.dataset.copy || pre.textContent.trim()).then(function () {
        btn.textContent = 'Copied';
        setTimeout(function () { btn.textContent = 'Copy'; }, 1800);
      }, function () { btn.textContent = 'Select it'; });
    });
  });

  // ---- tag the visitor's computer (both stay visible either way)
  var ua = navigator.userAgent, os = /Windows/.test(ua) ? 'win' : /Macintosh|Mac OS X/.test(ua) && !/iPhone|iPad/.test(ua) ? 'mac' : '';
  if (os) document.querySelectorAll('[data-os="' + os + '"]').forEach(function (box) {
    var h = box.querySelector('h3,h4'), s = document.createElement('span');
    s.className = 'os-tag'; s.textContent = 'This computer'; if (h) h.appendChild(s);
    box.parentNode.insertBefore(box, box.parentNode.firstElementChild);   // this computer's command first
    box.parentNode.querySelectorAll('.copy.acc').forEach(function (b) { b.classList.remove('acc'); });
    var c = box.querySelector('.copy'); if (c && box.closest('.main')) c.classList.add('acc');   // one orange Copy
  });
})();

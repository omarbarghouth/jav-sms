/* Theme toggle, menu, responsive tables and chart colours. No page reload. */
(function () {
  var root = document.documentElement;

  function css(name) { return getComputedStyle(root).getPropertyValue(name).trim(); }

  function paintCharts() {
    if (!window.Chart) return;
    var ink = css('--sub'), line = css('--ln');
    Chart.defaults.color = ink;
    Chart.defaults.borderColor = line;
    Object.values(Chart.instances || {}).forEach(function (c) {
      Object.values(c.options.scales || {}).forEach(function (s) {
        if (s.ticks) s.ticks.color = ink;
        if (s.grid) s.grid.color = line;
        if (s.title) s.title.color = ink;
      });
      var legend = c.options.plugins && c.options.plugins.legend;
      if (legend && legend.labels) legend.labels.color = ink;
      c.update('none');
    });
  }

  /* The choice is kept for each signed-in person on this browser. */
  window.toggleTheme = function () {
    var next = root.getAttribute('data-t') === 'light' ? 'dark' : 'light';
    root.setAttribute('data-t', next);
    document.cookie = root.getAttribute('data-key') + '=' + next + ';path=/;max-age=31536000;samesite=lax';
    document.querySelectorAll('.theme-btn').forEach(function (b) { b.setAttribute('aria-pressed', next === 'light'); });
    paintCharts();
  };

  window.toggleMenu = function () { root.classList.toggle('mc-open'); };
  window.toggleSidebar = function () {
    var on = !root.classList.contains('mc-col');
    root.classList.toggle('mc-col', on);
    try { localStorage.setItem('sms_sb_col', on ? '1' : '0'); } catch (e) {}
  };
  try { if (localStorage.getItem('sms_sb_col') === '1') root.classList.add('mc-col'); } catch (e) {}

  /* On a phone each table row becomes a card and every cell keeps its label. */
  function labelTables() {
    document.querySelectorAll('.content table:not(.mtx)').forEach(function (t) {
      var heads = t.querySelectorAll('thead th');
      if (!heads.length || t.classList.contains('rs') || t.querySelector('[colspan] input, thead tr + tr')) return;
      t.classList.add('rs');
      t.querySelectorAll('tbody tr').forEach(function (tr) {
        Array.prototype.forEach.call(tr.children, function (td, i) {
          if (td.colSpan > 1 || !heads[i]) return;
          var label = heads[i].textContent.trim();
          if (label) td.setAttribute('data-l', label);
        });
      });
    });
  }

  document.addEventListener('DOMContentLoaded', function () { labelTables(); paintCharts(); });
  window.addEventListener('load', paintCharts);

  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    document.querySelectorAll('details.mc-menu[open]').forEach(function (d) { d.open = false; d.querySelector('summary').focus(); });
    root.classList.remove('mc-open');
  });
  document.addEventListener('click', function (e) {
    document.querySelectorAll('details.mc-menu[open]').forEach(function (d) { if (!d.contains(e.target)) d.open = false; });
  });
})();

/* ── Register (sortable, filterable list with side drawer) and record tabs ── */
(function () {
  function all(el, sel) { return Array.prototype.slice.call(el.querySelectorAll(sel)); }
  function text(el) { return el ? (el.getAttribute('data-v') || el.textContent).trim().replace(/\s+/g, ' ') : ''; }

  function drawer(row, heads, opener) {
    var shade = document.createElement('button');
    shade.type = 'button'; shade.className = 'scr'; shade.setAttribute('aria-label', 'Close details');
    var box = document.createElement('aside');
    box.className = 'dr'; box.setAttribute('role', 'dialog'); box.setAttribute('aria-modal', 'true'); box.setAttribute('aria-label', 'Details');
    var close = document.createElement('button');
    close.type = 'button'; close.className = 'btn btn-sm'; close.textContent = 'Close'; close.style.alignSelf = 'flex-end';
    var list = document.createElement('dl'); list.className = 'dl';
    heads.forEach(function (h, i) {
      var label = h.textContent.trim(), cell = row.children[i];
      if (!label || !cell || h.hasAttribute('data-nodrawer')) return;
      var dt = document.createElement('dt'), dd = document.createElement('dd');
      dt.textContent = label; dd.textContent = cell.innerText.trim() || '—';
      list.appendChild(dt); list.appendChild(dd);
    });
    var open = document.createElement('a');
    open.className = 'btn p'; open.href = row.getAttribute('data-href'); open.textContent = 'Open record';
    box.appendChild(close); box.appendChild(list); box.appendChild(open);
    function shut() { box.remove(); shade.remove(); document.removeEventListener('keydown', key); if (opener) opener.focus(); }
    function key(e) { if (e.key === 'Escape') shut(); }
    shade.onclick = close.onclick = shut; document.addEventListener('keydown', key);
    document.body.appendChild(shade); document.body.appendChild(box); close.focus();
  }

  /* a second scrollbar above the table, step buttons, and "show all columns" */
  function sideways(reg, table, menu) {
    var box = table.parentNode, bar = document.createElement('div');
    bar.className = 'reg-hbar';
    bar.innerHTML = '<button type="button" class="btn btn-sm" aria-label="Scroll columns left">&#9664;</button>' +
      '<div class="reg-top" aria-hidden="true"><div></div></div>' +
      '<button type="button" class="btn btn-sm" aria-label="Scroll columns right">&#9654;</button>';
    box.parentNode.insertBefore(bar, box);
    var buttons = bar.querySelectorAll('button'), top = bar.querySelector('.reg-top'), inner = top.firstChild;
    box.tabIndex = 0; box.setAttribute('aria-label', 'Risk register table, scrolls sideways');
    function size() { inner.style.width = (top.clientWidth + box.scrollWidth - box.clientWidth) + 'px'; ends(); }
    function ends() {
      buttons[0].disabled = box.scrollLeft <= 0;
      buttons[1].disabled = box.scrollLeft >= box.scrollWidth - box.clientWidth - 1;
    }
    top.addEventListener('scroll', function () { if (Math.abs(box.scrollLeft - top.scrollLeft) > 1) box.scrollLeft = top.scrollLeft; });
    box.addEventListener('scroll', function () { if (Math.abs(top.scrollLeft - box.scrollLeft) > 1) top.scrollLeft = box.scrollLeft; ends(); });
    buttons[0].onclick = function () { box.scrollBy({ left: -box.clientWidth * 0.6, behavior: 'smooth' }); };
    buttons[1].onclick = function () { box.scrollBy({ left: box.clientWidth * 0.6, behavior: 'smooth' }); };
    if (window.ResizeObserver) { var watch = new ResizeObserver(size); watch.observe(box); watch.observe(table); }
    window.addEventListener('resize', size); size();
    if (menu) {
      var every = document.createElement('button'); every.type = 'button'; every.className = 'pi'; every.textContent = 'Show all columns';
      every.onclick = function () { all(menu, 'input[type=checkbox]').forEach(function (c) { if (!c.checked) c.click(); }); };
      menu.insertBefore(every, menu.firstChild);
    }
  }

  function register(reg) {
    var table = reg.querySelector('table.reg-tb'); if (!table) return;
    var body = table.tBodies[0], heads = all(table, 'thead th'), rows = all(body, 'tr[data-href]');
    var size = +reg.getAttribute('data-page') || 0, page = 0, picks = {};
    var search = reg.querySelector('[data-search]'), selects = all(reg, 'select[data-filter]');

    selects.forEach(function (s) {
      var name = 'data-f-' + s.getAttribute('data-filter');
      rows.map(function (r) { return r.getAttribute(name); })
        .filter(function (v, i, a) { return v && a.indexOf(v) === i; }).sort()
        .forEach(function (v) { s.add(new Option(v, v)); });
      s.addEventListener('change', function () { page = 0; draw(); });
    });
    if (search) search.addEventListener('input', function () { page = 0; draw(); });

    function matches(r) {
      if (search && search.value && r.textContent.toLowerCase().indexOf(search.value.toLowerCase()) < 0) return false;
      for (var k in picks) if (picks[k] && r.getAttribute('data-f-' + k) !== picks[k]) return false;
      return selects.every(function (s) { return !s.value || r.getAttribute('data-f-' + s.getAttribute('data-filter')) === s.value; });
    }
    function draw() {
      var found = all(body, 'tr[data-href]').filter(matches);
      var pages = size ? Math.max(1, Math.ceil(found.length / size)) : 1;
      page = Math.min(page, pages - 1);
      var shown = size ? found.slice(page * size, page * size + size) : found;
      rows.forEach(function (r) { r.style.display = shown.indexOf(r) < 0 ? 'none' : ''; });
      var empty = reg.querySelector('[data-empty]'); if (empty) empty.hidden = found.length > 0 || !rows.length;
      var range = reg.querySelector('[data-range]');
      if (range) range.textContent = found.length ? (size ? (page * size + 1) + '–' + (page * size + shown.length) + ' of ' : '') + found.length + (found.length === 1 ? ' record' : ' records') : '';
      var prev = reg.querySelector('[data-prev]'), next = reg.querySelector('[data-next]');
      if (prev) { prev.hidden = next.hidden = pages < 2; prev.disabled = page === 0; next.disabled = page >= pages - 1; }
    }
    var p = reg.querySelector('[data-prev]'), n = reg.querySelector('[data-next]');
    if (p) p.onclick = function () { page--; draw(); };
    if (n) n.onclick = function () { page++; draw(); };
    var clear = reg.querySelector('[data-clear]');
    if (clear) clear.onclick = function () {
      selects.forEach(function (s) { s.value = ''; }); if (search) search.value = ''; picks = {};
      all(reg, '[data-pick]').forEach(function (b) { b.setAttribute('aria-pressed', 'false'); }); page = 0; draw();
    };
    /* matrix cells and tiles that filter the list */
    all(reg, '[data-pick]').forEach(function (b) {
      b.addEventListener('click', function () {
        var pair = b.getAttribute('data-pick').split(':'), on = picks[pair[0]] !== pair[1];
        all(reg, '[data-pick^="' + pair[0] + ':"]').forEach(function (x) { x.setAttribute('aria-pressed', 'false'); });
        picks[pair[0]] = on ? pair[1] : ''; b.setAttribute('aria-pressed', on); page = 0; draw();
      });
    });

    heads.forEach(function (h, i) {
      if (!h.hasAttribute('data-sort')) return;
      var b = document.createElement('button'); b.type = 'button'; b.className = 'srt'; b.innerHTML = h.innerHTML; h.innerHTML = ''; h.appendChild(b);
      b.onclick = function () {
        var dir = h.getAttribute('aria-sort') === 'ascending' ? -1 : 1;
        heads.forEach(function (x) { x.removeAttribute('aria-sort'); });
        h.setAttribute('aria-sort', dir > 0 ? 'ascending' : 'descending');
        rows.sort(function (a, c) { return dir * text(a.children[i]).localeCompare(text(c.children[i]), undefined, { numeric: true }); });
        rows.forEach(function (r) { body.appendChild(r); }); draw();
      };
    });

    /* column choice, remembered per page on this browser */
    var menu = reg.querySelector('[data-columns]');
    if (menu) {
      var key = 'av_cols_' + location.pathname, off = [];
      try { off = JSON.parse(localStorage.getItem(key) || '[]'); } catch (e) {}
      var show = function (i, on) { all(table, 'tr').forEach(function (tr) { if (tr.children[i] && tr.children[i].colSpan === 1) tr.children[i].hidden = !on; }); };
      heads.forEach(function (h, i) {
        if (!h.hasAttribute('data-col')) return;
        var label = document.createElement('label'), box = document.createElement('input');
        label.className = 'pi'; box.type = 'checkbox'; box.checked = off.indexOf(i) < 0;
        label.appendChild(box); label.appendChild(document.createTextNode(' ' + h.textContent.trim())); menu.appendChild(label);
        show(i, box.checked);
        box.onchange = function () {
          show(i, box.checked); off = off.filter(function (x) { return x !== i; }); if (!box.checked) off.push(i);
          try { localStorage.setItem(key, JSON.stringify(off)); } catch (e) {}
        };
      });
    }

    if (reg.classList.contains('reg-wide')) sideways(reg, table, menu);

    body.addEventListener('click', function (e) {
      var row = e.target.closest('tr[data-href]');
      if (!row || e.target.closest('a,button,input,select,form,label')) return;
      if (reg.hasAttribute('data-open')) { location.href = row.getAttribute('data-href'); return; }
      drawer(row, heads, row.querySelector('a'));
    });
    draw();
  }

  function tabs(box) {
    var buttons = all(box, '[data-tab]'), panels = all(box, '[data-panel]');
    function open(name) {
      buttons.forEach(function (b) { b.setAttribute('aria-selected', b.getAttribute('data-tab') === name); });
      panels.forEach(function (p) { p.hidden = p.getAttribute('data-panel').split(' ').indexOf(name) < 0; });
    }
    buttons.forEach(function (b) {
      b.addEventListener('click', function () { open(b.getAttribute('data-tab')); history.replaceState(null, '', '#' + b.getAttribute('data-tab')); });
    });
    var want = location.hash.slice(1);
    if (buttons.length) open(buttons.some(function (b) { return b.getAttribute('data-tab') === want; }) ? want : buttons[0].getAttribute('data-tab'));
  }

  document.addEventListener('DOMContentLoaded', function () {
    all(document, '.reg').forEach(register);
    all(document, '[data-tabs]').forEach(tabs);
  });
})();

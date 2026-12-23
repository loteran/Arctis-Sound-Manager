// gui/search_pick_dialog.py: a filter field over a list, OK / Cancel.
// pick(asm, title, entries [{key, label, color?}], current) → key or null.
// Also popupMenu(): the QMenu the app tags and the profile chips open.

export function pick(asm, title, entries, current) {
  const { h, t } = asm;
  return new Promise(resolve => {
    const back = h('div', { class: 'dialog-backdrop' });
    let selected = null;
    const search = h('input', { type: 'text', class: 'pick-search', placeholder: t('ui', 'search_dots') });
    const list = h('div', { class: 'pick-list', tabindex: '0' });
    const close = v => { back.remove(); document.removeEventListener('keydown', onKey, true); resolve(v); };
    const accept = () => close(selected ? selected.dataset.key : null);
    function fill() {
      list.replaceChildren();
      const q = search.value.toLowerCase();
      selected = null;
      for (const e of entries) {
        if (!e.label.toLowerCase().includes(q)) continue;
        const item = h('div', { class: 'pick-item', 'data-key': e.key }, e.label);
        if (e.color) item.style.color = e.color;
        item.addEventListener('click', () => select(item));
        item.addEventListener('dblclick', () => { select(item); accept(); });
        list.append(item);
        if (e.key === current) select(item);
      }
    }
    function select(item) {
      selected?.classList.remove('selected');
      selected = item;
      item?.classList.add('selected');
      item?.scrollIntoView({ block: 'nearest' });
    }
    function onKey(ev) {
      if (ev.key === 'Escape') { ev.preventDefault(); close(null); }
      else if (ev.key === 'Enter') { ev.preventDefault(); accept(); }
      else if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
        const items = [...list.children];
        let i = items.indexOf(selected) + (ev.key === 'ArrowDown' ? 1 : -1);
        i = Math.max(0, Math.min(items.length - 1, i));
        if (items[i]) select(items[i]);
        ev.preventDefault();
      }
    }
    search.addEventListener('input', fill);
    document.addEventListener('keydown', onKey, true);
    const box = h('div', { class: 'dialog pick-dialog' },
      h('div', { class: 'pick-title' }, title), search, list,
      h('div', { class: 'buttons' },
        h('button', { onclick: accept }, 'OK'),
        h('button', { onclick: () => close(null) }, t('ui', 'cancel'))));
    back.append(box);
    back.addEventListener('click', e => { if (e.target === back) close(null); });
    document.body.append(back);
    fill();
    search.focus();
  });
}

// popupMenu(asm, x, y, items) — items: {label, swatch?, checked?, disabled?,
// separator?, onclick?, widget?}; checked (true or false) leaves room for a
// tick; closes on choice or outside click.
// keepOpen items (widgets) leave the menu up, like a QWidgetAction.
export function popupMenu(asm, x, y, items) {
  const { h } = asm;
  document.querySelector('.home-menu')?.remove();
  const menu = h('div', { class: 'home-menu' });
  const close = () => { menu.remove(); document.removeEventListener('pointerdown', outside, true); };
  const outside = ev => { if (!menu.contains(ev.target)) close(); };
  for (const it of items) {
    if (it.separator) { menu.append(h('div', { class: 'sep' })); continue; }
    if (it.widget) { menu.append(h('div', { class: 'widget' }, it.widget)); continue; }
    const row = h('div', { class: 'item' + (it.disabled ? ' disabled' : '') },
      it.checked === undefined ? null : h('span', { class: 'tick' }, it.checked ? '✓' : ''),
      it.swatch ? h('span', { class: 'swatch', style: { background: it.swatch } }) : null, it.label);
    if (!it.disabled) row.addEventListener('click', () => { close(); it.onclick?.(); });
    menu.append(row);
  }
  document.body.append(menu);
  const r = menu.getBoundingClientRect();
  menu.style.left = Math.max(0, Math.min(x, innerWidth - r.width - 4)) + 'px';
  menu.style.top = Math.max(0, Math.min(y, innerHeight - r.height - 4)) + 'px';
  setTimeout(() => document.addEventListener('pointerdown', outside, true), 0);
  return close;
}

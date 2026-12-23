// help_page.HelpPage: the user manual, in the app's language (English when
// the manual has no translation). Content: help_content.json, generated from
// HELP_CONTENT by server/testdata/help/gen_help_content.py.

import { loadCSS, openURL } from './settings/common.js';

loadCSS('pages/help.css');

let content = null;

function bodyHTML(body) {
  const esc = body.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  // "── Title ──" lines are sub-headings, "• " lines a list
  const html = esc.split('\n').map(line => {
    const sub = line.match(/^\s*[─—-]{2,}\s*(.+?)\s*[─—-]{2,}\s*$/);
    if (sub) return `<div class="help-sub">${sub[1]}</div>`;
    const item = line.match(/^\s*[•·]\s*(.*)$/);
    if (item) return `<div class="help-li">${item[1]}</div>`;
    return line ? `<div class="help-p">${line}</div>` : '<div class="help-gap"></div>';
  }).join('');
  return html.replace(/(https?:\/\/[^\s<]+)/g, '<a href="$1" class="help-link">$1</a>');
}

export async function mount(el, asm) {
  const { h, t } = asm;
  const title = h('div', { class: 'help-title' }, 'Help');
  const report = h('button', { class: 'help-report' }, t('ui', 'report_bug'));
  report.addEventListener('click', async () => {
    const { openReportDialog } = await import('./settings/report_dialog.js');
    openReportDialog(asm);
  });
  const subtitle = h('div', { class: 'help-subtitle' }, 'Arctis Sound Manager — User Manual');
  const header = h('div', { class: 'help-header' }, h('div', { class: 'help-title-row' }, title, report), subtitle);
  const list = h('div', { class: 'help-content' });
  const scroll = h('div', { class: 'help-scroll' }, list);
  el.append(h('div', { class: 'help-page' }, header, h('div', { class: 'help-divider' }), scroll));

  list.addEventListener('click', e => {
    const a = e.target.closest('a.help-link');
    if (!a) return;
    e.preventDefault();
    openURL(a.getAttribute('href'));
  });

  if (!content) content = await fetch(new URL('./help_content.json', import.meta.url)).then(r => r.json());

  const render = () => {
    let lang = asm.language();
    if (!(lang in content)) lang = 'en';
    const data = content[lang];
    title.textContent = data.title;
    subtitle.textContent = data.subtitle;
    report.textContent = t('ui', 'report_bug');
    list.replaceChildren(...data.sections.map(s => {
      const body = h('div', { class: 'help-body' });
      body.innerHTML = bodyHTML(s.body);
      return h('div', { class: 'help-card' }, h('div', { class: 'help-heading' }, s.heading), h('div', { class: 'help-sep' }), body);
    }));
    scroll.scrollTop = 0;
  };
  render();
  asm.on('language-applied', render);
}

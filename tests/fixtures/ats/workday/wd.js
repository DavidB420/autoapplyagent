// Minimal Workday-like behaviour for the synthetic fixtures: listbox dropdowns,
// required-field validation, and "Save and Continue" that stores the page's
// values in localStorage (so tests can assert what was filled) and navigates.
function closeAll() { document.querySelectorAll('[role=listbox]').forEach(l => { l.hidden = true; }); }
const GROUP_RE = /^(workExperience|education)-\d+$/;
document.addEventListener('click', (e) => {
  // "Add" / "Add Another" in a repeating section: append an entry from its <template>.
  const add = e.target.closest('[data-automation-id="Add"], [data-automation-id="Add Another"]');
  if (add) {
    const section = add.closest('[data-automation-id$="Section"]');
    const kind = section.dataset.automationId.replace(/Section$/, '');
    const n = Array.from(section.querySelectorAll('[data-automation-id]'))
      .filter(el => GROUP_RE.test(el.dataset.automationId)).length + 1;
    add.insertAdjacentHTML('beforebegin', document.getElementById('tpl-' + kind).innerHTML.replaceAll('__N__', n));
    add.setAttribute('data-automation-id', 'Add Another');
    add.textContent = 'Add Another';
    return;
  }
  const btn = e.target.closest('button[aria-haspopup=listbox]');
  if (btn) { closeAll(); document.getElementById(btn.getAttribute('aria-controls')).hidden = false; return; }
  const opt = e.target.closest('[role=option]');
  if (opt) {
    const list = opt.closest('[role=listbox]');
    const b = document.querySelector(`[aria-controls="${list.id}"]`);
    b.textContent = opt.textContent.trim();
    b.dataset.value = opt.textContent.trim();
    list.hidden = true;
  }
});
// Like Workday: ticking "I currently work here" removes the To date.
document.addEventListener('change', (e) => {
  if (!e.target.matches('[data-automation-id=currentlyWorkHere]')) return;
  const end = e.target.closest('[data-automation-id^="workExperience-"]').querySelector('[data-automation-id="formField-endDate"]');
  if (end) end.hidden = e.target.checked;
});
document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeAll(); });

function valueOf(container) {
  const vals = [];
  container.querySelectorAll('input, textarea, button[aria-haspopup=listbox]').forEach((el) => {
    if (el.type === 'radio') { if (el.checked) vals.push(el.value); }
    else if (el.type === 'checkbox') { if (el.checked) vals.push('true'); }
    else if (el.type === 'file') { if (el.files.length) vals.push(el.files[0].name); }
    else if (el.tagName === 'BUTTON') { if (el.dataset.value) vals.push(el.dataset.value); }
    else if (el.value) vals.push(el.value);
  });
  return vals.join('/');
}

function wdNext(pageName, target) {
  document.querySelectorAll('[data-automation-id=errorMessage]').forEach(e => e.remove());
  const values = {}, missing = [];
  document.querySelectorAll('[data-automation-id^="formField-"]').forEach((c) => {
    if (c.closest('[hidden]')) return;
    const group = Array.from(document.querySelectorAll('[data-automation-id]'))
      .find(g => GROUP_RE.test(g.dataset.automationId) && g.contains(c));
    const key = (group ? group.dataset.automationId + '.' : '') + c.dataset.automationId.replace('formField-', '');
    values[key] = valueOf(c);
    if (c.querySelector('abbr[title=required]') && !values[key]) missing.push(key);
  });
  if (missing.length) {
    const err = document.createElement('div');
    err.setAttribute('data-automation-id', 'errorMessage');
    err.textContent = 'Error: required: ' + missing.join(', ');
    document.body.appendChild(err);
    return;
  }
  localStorage.setItem('wd:' + pageName, JSON.stringify(values));
  location.href = '/fx/' + target;
}

// Minimal iCIMS-like behaviour for the synthetic fixtures: required-field
// validation with .iCIMS_Error, values stored in localStorage, then navigate.
function icNext(pageName, target) {
  document.querySelectorAll('.iCIMS_Error').forEach(e => e.remove());
  const values = {}, missing = [];
  document.querySelectorAll('input, select, textarea').forEach((el) => {
    const key = el.name || el.id;
    if (!key || el.type === 'submit' || el.type === 'button') return;
    let v;
    if (el.type === 'radio') { if (!(key in values)) values[key] = ''; if (el.checked) values[key] = el.value; return; }
    else if (el.type === 'checkbox') v = el.checked;
    else if (el.type === 'file') v = el.files.length ? el.files[0].name : '';
    else v = el.value;
    values[key] = v;
  });
  document.querySelectorAll('[required]').forEach((el) => {
    const key = el.name || el.id;
    if (!values[key]) missing.push(key);
  });
  if (missing.length) {
    const err = document.createElement('div');
    err.className = 'iCIMS_Error';
    err.textContent = 'Please complete: ' + [...new Set(missing)].join(', ');
    document.body.prepend(err);
    return;
  }
  localStorage.setItem('ic:' + pageName, JSON.stringify(values));
  location.href = '/fx/' + target;
}

// "Add Another" / "Add Education": append an entry from the section's <template>.
function addEntry(sectionId, templateId) {
  const section = document.getElementById(sectionId);
  const n = section.querySelectorAll('.entry').length + 1;
  const html = document.getElementById(templateId).innerHTML.replaceAll('__N__', n);
  section.querySelector('button').insertAdjacentHTML('beforebegin', html);
}

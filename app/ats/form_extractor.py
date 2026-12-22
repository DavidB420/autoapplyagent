"""Generic label -> input extraction and filling for any ATS page or iframe.

extract_fields() walks the visible form controls inside `root` (a CSS selector,
default the whole document), works out each control's label from
label[for] / wrapping <label> / aria-labelledby / aria-label / fieldset legend,
classifies it, and stamps the element with a `data-aa-key` attribute. fill()
then locates controls by that attribute, so adapters never need per-field
selectors. ATS adapters add navigation, auth and custom-widget handling on top.
"""
import re
from pathlib import Path
from typing import Any

from playwright.async_api import Frame, Page

from .base import FieldType, FormField

_EXTRACT_JS = r"""
(rootSelector) => {
  const doc = document;
  const root = rootSelector ? doc.querySelector(rootSelector) : doc.body;
  if (!root) return [];
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const stripReq = (t) => clean(t).replace(/\s*\*+\s*$/, '').replace(/\s*\(required\)\s*$/i, '');
  const visible = (el) => {
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 || r.height > 0;
  };
  const textById = (id) => { const e = doc.getElementById(id); return e ? clean(e.innerText || e.textContent) : ''; };
  const chrome = (el) => !!el.closest('header, nav, footer, [role=navigation], [role=banner], [role=search]');
  const GROUP_RE = /^(workExperience|education|language|certification|website|socialNetwork)-\d+$/i;

  const ownLabel = (el) => {
    if (el.id) {
      const l = doc.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (l && clean(l.innerText)) return clean(l.innerText);
    }
    const wrap = el.closest('label');
    if (wrap) {
      const copy = wrap.cloneNode(true);
      copy.querySelectorAll('input, select, textarea').forEach((n) => n.remove());
      if (clean(copy.innerText || copy.textContent)) return clean(copy.innerText || copy.textContent);
    }
    return '';
  };
  const containerLabel = (el) => {
    // Workday wraps each control in [data-automation-id^=formField-] with a <label> inside.
    const c = el.closest('[data-automation-id^="formField-"], [role=group], [role=radiogroup], fieldset');
    if (!c) return '';
    if (c.getAttribute('aria-labelledby')) {
      const t = clean(c.getAttribute('aria-labelledby').split(/\s+/).map(textById).join(' '));
      if (t) return t;
    }
    const legend = c.querySelector('legend');
    if (legend && clean(legend.innerText)) return clean(legend.innerText);
    const l = c.querySelector('label');
    if (l && !l.contains(el) && !l.getAttribute('for')) return clean(l.innerText);
    if (l && c.matches('[data-automation-id^="formField-"]')) return clean(l.innerText);
    return '';
  };
  const labelOf = (el) => {
    let t = '';
    if (el.closest('[data-automation-id^="formField-"]')) t = containerLabel(el);
    if (!t) t = ownLabel(el);
    if (!t && el.getAttribute('aria-labelledby'))
      t = clean(el.getAttribute('aria-labelledby').split(/\s+/).map(textById).join(' '));
    if (!t && el.getAttribute('aria-label')) t = clean(el.getAttribute('aria-label'));
    if (!t) t = containerLabel(el);
    if (!t) t = clean(el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || '');
    return t;
  };
  const isRequired = (el, label) => {
    if (el.required || el.getAttribute('aria-required') === 'true') return true;
    if (/\*\s*$/.test(label)) return true;
    const c = el.closest('[data-automation-id^="formField-"], fieldset, [role=radiogroup], [role=group]');
    if (c && (c.getAttribute('aria-required') === 'true' || c.querySelector('abbr[title="required" i], [aria-required="true"]'))) return true;
    return false;
  };
  const groupOf = (el) => {
    for (let n = el.parentElement; n && n !== root.parentElement; n = n.parentElement) {
      const a = n.getAttribute && n.getAttribute('data-automation-id');
      if (a && GROUP_RE.test(a)) return a;
    }
    return null;
  };

  const used = new Set();
  const keyFor = (el, prefix) => {
    let base = el.getAttribute('data-automation-id') || el.id || el.getAttribute('name') || prefix;
    const g = groupOf(el);
    if (g && !base.startsWith(g)) base = `${g}--${base}`;
    let key = base, i = 2;
    while (used.has(key)) key = `${base}#${i++}`;
    used.add(key);
    return key;
  };

  const out = [];
  const seenGroups = new Set();
  const controls = root.querySelectorAll(
    'input, select, textarea, button[aria-haspopup="listbox"], [role="combobox"]:not(input)'
  );
  let n = 0;
  for (const el of controls) {
    n++;
    if (chrome(el) || el.disabled) continue;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (tag === 'input' && ['hidden', 'submit', 'button', 'image', 'reset', 'password', 'search'].includes(type)) continue;
    // File inputs are usually visually hidden behind a styled button; keep them anyway.
    if (type !== 'file' && !visible(el)) continue;

    if (type === 'radio' || type === 'checkbox') {
      const name = el.getAttribute('name');
      const siblings = name
        ? Array.from(root.querySelectorAll(`input[type="${type}"][name="${CSS.escape(name)}"]`)).filter((e) => !e.disabled)
        : [el];
      if (type === 'radio' || siblings.length > 1) {
        if (seenGroups.has(`${type}:${name}`)) continue;
        seenGroups.add(`${type}:${name}`);
        const key = keyFor(siblings[0].closest('[role=radiogroup], fieldset') || siblings[0], `${type}${n}`);
        const options = [];
        let current = [];
        siblings.forEach((s, i) => {
          s.setAttribute('data-aa-key', key);
          s.setAttribute('data-aa-option', String(i));
          const opt = ownLabel(s) || clean(s.getAttribute('aria-label') || s.value);
          options.push(opt);
          if (s.checked) current.push(opt);
        });
        const groupLabel = containerLabel(siblings[0]) || clean(name || '');
        out.push({
          id: key, label: stripReq(groupLabel), required: isRequired(siblings[0], groupLabel),
          type: type === 'radio' ? 'radio' : 'multiselect', options,
          current_value: current.length ? current.join('; ') : null, group: groupOf(el),
        });
        continue;
      }
      const key = keyFor(el, `checkbox${n}`);
      el.setAttribute('data-aa-key', key);
      const label = labelOf(el);
      out.push({ id: key, label: stripReq(label), required: isRequired(el, label), type: 'checkbox',
                 options: null, current_value: el.checked ? 'true' : 'false', group: groupOf(el) });
      continue;
    }

    const key = keyFor(el, `field${n}`);
    el.setAttribute('data-aa-key', key);
    const label = labelOf(el);
    let kind = 'text', options = null, current = null;
    if (tag === 'select') {
      kind = el.multiple ? 'multiselect' : 'select';
      options = Array.from(el.options).filter((o) => o.value !== '').map((o) => clean(o.text));
      const sel = Array.from(el.selectedOptions).filter((o) => o.value !== '').map((o) => clean(o.text));
      current = sel.length ? sel.join('; ') : null;
    } else if (tag === 'textarea') {
      kind = 'textarea'; current = el.value || null;
    } else if (tag === 'button' || el.getAttribute('role') === 'combobox') {
      kind = 'select'; current = clean(el.innerText) || null;
    } else if (type === 'file') {
      kind = 'file';
    } else if (type === 'date') {
      kind = 'date'; current = el.value || null;
    } else {
      current = el.value || null;
    }
    out.push({ id: key, label: stripReq(label), required: isRequired(el, label), type: kind,
               options, current_value: current, group: groupOf(el) });
  }
  return out;
}
"""

_CLEAR_KEYS_JS = "() => document.querySelectorAll('[data-aa-key]').forEach(e => { e.removeAttribute('data-aa-key'); e.removeAttribute('data-aa-option'); })"


async def extract_fields(target: Page | Frame, root: str | None = None,
                         section: str | None = None) -> list[FormField]:
    await target.evaluate(_CLEAR_KEYS_JS)
    raw = await target.evaluate(_EXTRACT_JS, root)
    return [
        FormField(
            id=item["id"],
            label=item["label"] or item["id"],
            type=FieldType(item["type"]),
            required=bool(item["required"]),
            options=item["options"],
            section=section,
            current_value=item["current_value"],
            group=item["group"],
        )
        for item in raw
    ]


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def match_option(value: Any, options: list[str] | None) -> str | None:
    """Return the option that `value` refers to, or None. Exact match first, then prefix/containment."""
    if value is None or not options:
        return None
    want = _norm(value)
    if not want:
        return None
    normed = [(_norm(o), o) for o in options]
    for n, o in normed:
        if n == want:
            return o
    # Prefix only on a word boundary: "united states" -> "united states of america",
    # but never "not applicable" -> "no".
    for n, o in normed:
        if n and (n.startswith(want + " ") or want.startswith(n + " ")):
            return o
    hits = [o for n, o in normed if want in n]
    return hits[0] if len(hits) == 1 else None


def _truthy(value: Any) -> bool:
    return str(value).strip().lower() in {"true", "yes", "y", "1", "checked", "on", "agree", "i agree"}


def _locator(target: Page | Frame, field_id: str):
    return target.locator(f'[data-aa-key="{field_id}"]')


async def fill_field(target: Page | Frame, field: FormField, value: Any) -> None:
    """Fill a standard HTML control previously tagged by extract_fields()."""
    loc = _locator(target, field.id)
    if field.type in (FieldType.TEXT, FieldType.TEXTAREA):
        await loc.first.fill("" if value is None else str(value))
    elif field.type == FieldType.DATE:
        await loc.first.fill(str(value))
    elif field.type == FieldType.FILE:
        await loc.first.set_input_files(str(Path(value)))
    elif field.type == FieldType.CHECKBOX:
        if _truthy(value):
            await loc.first.check()
        else:
            await loc.first.uncheck()
    elif field.type == FieldType.RADIO:
        choice = match_option(value, field.options)
        if choice is None:
            raise ValueError(f"{value!r} is not one of the options for {field.label!r}")
        await loc.nth(field.options.index(choice)).check()
    elif field.type in (FieldType.SELECT, FieldType.MULTISELECT):
        values = value if isinstance(value, list) else [v.strip() for v in str(value).split(";")]
        choices = [match_option(v, field.options) for v in values]
        if any(c is None for c in choices):
            raise ValueError(f"{value!r} is not among the options for {field.label!r}")
        tag = await loc.first.evaluate("e => e.tagName.toLowerCase()")
        if tag == "select":
            await loc.first.select_option(label=choices)
        else:  # checkbox group presented as multiselect
            for i, option in enumerate(field.options):
                box = loc.nth(i)
                if option in choices:
                    await box.check()
                else:
                    await box.uncheck()
    else:
        raise ValueError(f"Field type {field.type.value} cannot be filled generically")


# ---- repeating sections without stable markup (iCIMS and similar) ----------------

# Mark containers whose heading names a repeating section, and map each tagged control
# (data-aa-key) to its section kind. A heading's parent is the section, unless that parent
# is the whole form/page or also holds sibling headings of the same level.
_MARK_SECTIONS_JS = r"""
(patterns) => {
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  document.querySelectorAll('[data-aa-section]').forEach((e) => e.removeAttribute('data-aa-section'));
  const keys = {};
  for (const h of document.querySelectorAll('legend, h1, h2, h3, h4, h5, h6')) {
    const text = clean(h.innerText || h.textContent);
    for (const [kind, source] of Object.entries(patterns)) {
      if (!new RegExp(source, 'i').test(text)) continue;
      const section = h.parentElement;
      if (!section || section === document.body || section.tagName === 'FORM') continue;
      if (Array.from(section.querySelectorAll(h.tagName)).some((o) => o !== h)) continue;
      section.setAttribute('data-aa-section', kind);
      section.querySelectorAll('[data-aa-key]').forEach((e) => { keys[e.getAttribute('data-aa-key')] = kind; });
    }
  }
  return keys;
}
"""


async def mark_sections(target: Page | Frame, patterns: dict[str, str]) -> dict[str, str]:
    """Tag repeating sections (`data-aa-section=<kind>`); return {field id: kind}. Run after extract_fields()."""
    return await target.evaluate(_MARK_SECTIONS_JS, patterns)


def group_by_recurrence(fields: list[FormField], kinds: dict[str, str]) -> dict[str, int]:
    """Assign `group = "<kind>-<n>"` to fields inside repeating sections; return entries per kind.

    Within a section (fields in DOM order) a new entry starts whenever the label of the
    entry's first field appears again, e.g. Employer, Title, Start, End, Employer, ... This
    needs no per-ATS markup and keeps repeated sub-labels (Month, Year) inside one entry.
    """
    counts: dict[str, int] = {}
    first_label: dict[str, str] = {}
    for f in fields:
        kind = kinds.get(f.id)
        if kind is None or f.group:
            continue
        label = re.sub(r"[^a-z0-9]+", " ", f.label.lower()).strip()
        if kind not in counts:
            counts[kind], first_label[kind] = 1, label
        elif label == first_label[kind]:
            counts[kind] += 1
        f.group = f"{kind}-{counts[kind]}"
    return counts

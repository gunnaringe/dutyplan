import { Account, call, fetched, get, Org, Plan, write } from './api';
import { h, icon, locale, say, store } from './core';
import { render } from './main';
import { ME, deadLink, dropdown, go, initials, link } from './shell';
import { closeBtn, field, foot, infoBtn, modal, setRefreshKey } from './ui';
import type { PlanFile } from './gen/dutyplan/v1/dutyplan_pb';
import { enc, pickPlanFile } from './util';

// ---- the start page and the organisation ----------------------------------------------------------------------------

export async function pageHome() {
  const orgs = await get(Account.listOrgs, {}, 'orgs');
  const last = store.get('org');
  if (last && !location.search.includes('switch') && !location.search.includes('link=') && orgs.some((o) => o.slug === last)) return go('/o/' + enc(last));
  const name = h('input', { type: 'text', placeholder: t('home.name_placeholder'), maxlength: '80', required: true, 'aria-label': t('home.name_placeholder') });
  return h('div', {},
    deadLink(),
    h('h1', {}, t('home.title')),
    orgs.length ? h('div', { class: 'org-cards' }, orgs.map((o) => {
      const a = link('/o/' + enc(o.slug), '', { class: 'org-card' });
      a.append(h('span', { class: 'org-tile', 'aria-hidden': 'true' }, initials(o.name)), h('span', { class: 'nm' }, o.name), icon('chevron'));
      return a;
    })) : h('p', { class: 'muted' }, t('home.none')),
    ME && ME.login && !ME.user ? '' : h('h2', {}, t('home.new')),
    ME && ME.login && !ME.user ? '' : h('form', { class: 'row new-org', onsubmit: async (e) => {
      e.preventDefault();
      let o;
      if (await write(async () => { o = await call(Account.createOrg, { name: name.value }, 'org'); })) { store.set('org', o.slug); go('/o/' + enc(o.slug)); }
    } }, name, h('button', { type: 'submit' }, t('common.create'))),
    ME && ME.login ? '' : h('p', { class: 'muted small' }, t('home.warning')));
}

// The organisation: its plans. Each plan has its own people and tasks, added from its table; a new plan copies them from
// another plan (or starts empty), and ⋯ on a plan's row duplicates it.
export async function pageOrg(r, org) {
  if (new URLSearchParams(location.search).has('joined')) {  // just joined through an invitation (/s/<token>)
    history.replaceState({}, '', location.pathname);
    setTimeout(() => say(t('invite.joined', { org: org.name })), 0);
  }
  if (org.plan) return go(`/o/${enc(r.org)}/p/${enc(org.plan)}`);  // a link to one plan: that plan is all there is
  const plans = await get(Plan.listPlans, { org: r.org }, 'plans');

  if (copied && (copied.org !== r.org || !plans.some((p) => p.slug === copied!.slug))) copied = null;

  // A new plan copies the people and tasks of another plan (the newest by default), starts empty, or is a plan file from
  // this or another server (2026-12-03, the user: "make a import/export feature for a plan"); the file's name fills in the
  // name when none is typed.
  function newPlanForm() {
    const name = h('input', { type: 'text', placeholder: t('org.new_plan_placeholder'), maxlength: '80', required: true, 'aria-label': t('org.new_plan_placeholder') });
    let file: { name: string; plan: PlanFile } | null = null;
    const chosen = h('span', { class: 'small muted file-name' });
    const choose = async () => {
      try {
        const f = await pickPlanFile();
        if (!f) return;
        file = f;
        chosen.textContent = f.name;
        if (!name.value.trim()) name.value = f.plan.name;
        say('');
      } catch (e) {
        say(e.message, 'err');
      }
    };
    const pick = h('button', { type: 'button', class: 'ghost pick-file', hidden: true, onclick: choose }, t('org.choose_file'));
    const from = h('select', { 'aria-label': t('org.copy_from'), onchange: () => {
      const isFile = from.value === FROM_FILE;
      pick.hidden = !isFile;
      chosen.hidden = !isFile;
      if (isFile && !file) choose();
    } },
      plans.map((p, i) => h('option', { value: p.slug, selected: i === 0 }, t('org.copy_from_plan', { name: p.name }))),
      h('option', { value: '' }, t('org.start_empty')),
      h('option', { value: FROM_FILE }, t('org.from_file'))) as HTMLSelectElement;
    return h('form', { class: 'row new-plan', onsubmit: async (e) => {
      e.preventDefault();
      let p;
      if (from.value === FROM_FILE) {
        if (!file) return choose();
        const plan = file.plan;
        if (await write(async () => { p = await call(Plan.importPlan, { org: r.org, name: name.value, file: plan }, 'plan'); })) go(`/o/${enc(r.org)}/p/${enc(p.slug)}`);
        return;
      }
      if (await write(async () => { p = await call(Plan.createPlan, { org: r.org, name: name.value, from: from.value }, 'plan'); })) go(`/o/${enc(r.org)}/p/${enc(p.slug)}`);
    } }, name, from, pick, chosen, infoBtn(t('org.copy_from'), plans.length ? [t('org.copy_from_info'), t('org.from_file_info')] : [t('org.from_file_info')]),
    h('button', { type: 'submit' }, t('common.create')));
  }

  // ⋯ Duplicate: a copy of the plan under a new name, with or without its filled-in table. The copy is not opened: it is
  // marked in the list, with a button that deletes it again.
  function duplicate(p) {
    const name = h('input', { type: 'text', class: 'wide', value: t('org.copy_name', { name: p.name }), maxlength: '80', required: true, 'aria-label': t('org.duplicate_name') });
    const table = h('input', { type: 'checkbox' });
    const dlg = modal(t('org.duplicate_title', { name: p.name }), { info: [t('org.duplicate_info'), t('org.duplicate_info_table')] },
      h('form', { class: 'stack', onsubmit: async (e) => {
        e.preventDefault();
        let made;
        if (await write(async () => { made = await call(Plan.duplicatePlan, { org: r.org, plan: p.slug, name: name.value, table: table.checked }, 'plan'); })) {
          copied = { org: r.org, slug: made.slug };
          dlg.close();
          await render();
          say(t('org.duplicated', { name: made.name }));
        }
      } }, field(t('org.duplicate_name'), name), h('label', { class: 'check' }, table, ' ', t('org.keep_table')),
      foot('', h('button', { type: 'button', class: 'ghost', onclick: () => dlg.close() }, t('common.cancel')), h('button', { type: 'submit', class: 'solid' }, t('org.duplicate')))));
    name.focus();
    name.select();
  }
  async function undoCopy(p) {
    if (await write(() => call(Plan.deletePlan, { org: r.org, plan: p.slug }))) { copied = null; await render(); say(t('org.copy_deleted', { name: p.name })); }
  }

  const editor = org.level !== 'view';
  const row = (p) => {
    const isNew = copied && copied.slug === p.slug;
    return h('div', { class: 'plan-item' + (isNew ? ' new' : '') }, h('span', { class: 'nm' }, p.name),
      isNew ? h('button', { type: 'button', class: 'ghost undo-copy', onclick: () => undoCopy(p) }, t('org.undo_copy')) : '',
      editor ? dropdown('plan-menu', icon('more'), t('org.plan_menu', { name: p.name }),
        h('button', { type: 'button', class: 'drop-item', onclick: (e) => { e.currentTarget.closest('details').open = false; duplicate(p); } }, h('span', {}, t('org.duplicate')))) : '',
      link(`/o/${enc(r.org)}/p/${enc(p.slug)}`, t('org.open'), { class: 'button', onclick: () => { copied = null; } }));
  };
  const root = h('div', { class: 'org-page' },
    h('h1', {}, org.name),
    h('h2', {}, t('org.plans')),
    h('div', { class: 'plans' },
      plans.length ? plans.map(row) : h('p', { class: 'muted' }, t('org.no_plans')),
      editor ? newPlanForm() : ''),
    viewOnly(org));
  return root;
}
// the choice «From a file…» of a new plan (a slug never has a space)
const FROM_FILE = ' file';
// the plan just duplicated, marked in the list until it is opened, deleted or the organisation is left
let copied: { org: string; slug: string } | null = null;

// The organisation's settings (admins): rename (the address stays) or delete. Deleting needs the organisation to have no
// plans, and its name typed in.
export async function pageSettings(r, org) {
  if (org.role !== 'admin') return go('/o/' + enc(r.org));
  const plans = await get(Plan.listPlans, { org: r.org }, 'plans');
  {
    const name = h('input', { type: 'text', value: org.name, maxlength: '80', 'aria-label': t('org.rename_label') });
    let del;
    if (plans.length) del = h('p', { class: 'muted small' }, t('org.delete_has_plans'));
    else {
      const typed = h('input', { type: 'text', placeholder: t('org.delete_type'), 'aria-label': t('org.delete_type'), autocomplete: 'off', maxlength: '80' });
      const button = h('button', { type: 'submit', class: 'danger', disabled: true }, t('org.delete_button'));
      typed.addEventListener('input', () => { button.disabled = typed.value.trim() !== org.name; });
      del = h('form', { class: 'stack', onsubmit: async (e) => {
        e.preventDefault();
        if (typed.value.trim() !== org.name) return;
        if (await write(() => call(Org.deleteOrg, { org: r.org, confirm: r.org }))) { store.set('org', ''); go('/?switch'); say(t('org.deleted', { name: org.name })); }
      } }, h('p', { class: 'muted small' }, t('org.delete_hint')), h('div', { class: 'row-inline' }, typed, button));
    }
    return h('div', { class: 'org-page settings-page' },
      backBar(r, org),
      h('h1', {}, t('settings.title')),
      h('h2', {}, t('org.rename_label')),
      h('form', { class: 'row', onsubmit: async (e) => {
        e.preventDefault();
        if (await write(() => call(Org.renameOrg, { org: r.org, name: name.value }, 'org'))) { await render(); say(t('org.renamed')); }
      } }, name, h('button', { type: 'submit' }, t('common.rename'))),
      h('h2', {}, t('org.delete_title')), del);
  }
}

// The way back from Members and Settings (2026-11-23, the user: "The member and settings page does not have a easy way to go back
// to the plan. Esc doesn't work either."): ‹ the plan you came from (remembered in this tab when a plan opens), else the
// organisation; Esc does the same when no dialog or menu is open and nothing is being typed in.
export const rememberPlan = (org, path, name) => { try { sessionStorage.setItem('from:' + org, JSON.stringify({ path, name })); } catch (e) { /* private mode */ } };
function backBar(r, org) {
  let to = { path: '/o/' + enc(r.org), name: org.name };
  try { const x = JSON.parse(sessionStorage.getItem('from:' + r.org) || 'null'); if (x && x.path && x.name) to = x; } catch (e) { /* none */ }
  const a = link(to.path, '‹ ' + to.name, { class: 'back small', 'aria-label': t('common.back', { name: to.name }) });
  const onKey = (e) => {
    if (!a.isConnected) return document.removeEventListener('keydown', onKey);
    if (e.key !== 'Escape' || e.defaultPrevented || document.querySelector('dialog[open], details[open]')) return;
    const el = e.target as HTMLElement;
    if (el && el.closest && el.closest('input, textarea, select, [contenteditable=true]')) return;
    e.preventDefault();
    go(to.path);
  };
  document.addEventListener('keydown', onKey);
  return a;
}

// ---- sharing: links and members ------------------------------------------------------------------------------------
// A link to one plan lets whoever opens it in (no account needed): view or edit. An invitation (join) makes whoever opens
// it, signed in, a member. Members share plans; admins change members and invite. The page asks the server what this
// person may do (org.role, org.level, org.plan from GET /orgs/{org}); someone with a link never makes links.

export const ROLE = { admin: 'members.role_admin', member: 'members.role_member' };
export const viewOnly = (org) => (org.level === 'view' ? h('p', { class: 'view-only' }, icon('info'), ' ', t('share.view_only')) : '');
export const linkURL = (l) => location.origin + '/s/' + l.token;
// redraws an open dialog in place (modal() fills the dialog whose key is refreshKey)
export async function redraw(dlg, build) {
  const key = 'again:' + Math.random();
  dlg.dataset.key = key;
  try { await build(key); } finally { delete dlg.dataset.key; }
}

// A round button with an icon; its name is its title and its label for screen readers.
export const iconBtn = (ic, label, onclick, cls = '') => h('button', { type: 'button', class: 'iconbtn ' + cls, title: label, 'aria-label': label, onclick }, icon(ic));

// «Are you sure?» in a dialog of the page's own: resolves true when the person says yes.
export function ask(title, text, yes) {
  return new Promise((resolve) => {
    let ok = false;
    const dlg = modal(title, h('p', {}, text),
      foot('', h('button', { type: 'button', class: 'ghost', onclick: () => dlg.close() }, t('common.cancel')),
        h('button', { type: 'button', class: 'danger solid yes', onclick: () => { ok = true; dlg.close(); } }, yes)));
    dlg.classList.add('ask');
    dlg.addEventListener('close', () => resolve(ok));
  });
}

export async function copyLink(l, button) {
  const join = l.level === 'join';
  try {
    await navigator.clipboard.writeText(linkURL(l));
    button.classList.add('done');
    button.replaceChildren(icon('check'));
    setTimeout(() => { button.classList.remove('done'); button.replaceChildren(icon('copy')); }, 1500);
    say(t(join ? 'members.invite_copied' : 'share.copied'));
  } catch (e) {
    // no clipboard (an old browser, or not https): the link selected in a dialog, to copy by hand
    const input = h('input', { type: 'text', class: 'wide', readonly: true, value: linkURL(l), 'aria-label': t('share.copy_prompt'), onfocus: (ev) => ev.target.select() });
    modal(t('share.copy_prompt'), input, foot('', closeBtn())).classList.add('copy-by-hand');
    input.focus();
  }
}

export const LINK_ICON = { view: 'eye', answer: 'check', edit: 'hand', join: 'join' };
export const LINK_ACCESS = { view: 'share.access_view', answer: 'share.access_answer', edit: 'share.access_edit', join: 'share.access_join' };
// A link: what it is (the plan and its label, or whom an invitation is for) on top, what it gives and how long under it,
// then share (where the device can), copy and delete.
export function linkRow(l, org: string, again, withPlan?) {
  const gone = l.expiresAt && new Date(l.expiresAt) < new Date();
  const join = l.level === 'join';
  const name = join ? (l.label ? t('members.invite_for', { name: l.label }) : t('members.invite_link')) : l.label || t('share.no_label');
  const share = !gone && navigator.share ? iconBtn('share', t('share.share'), () => navigator.share({ title: name, url: linkURL(l) }).catch(() => {})) : '';
  return h('li', { class: 'link-row' + (gone ? ' gone' : '') },
    h('span', { class: 'link-ic ' + l.level, 'aria-hidden': 'true' }, icon(LINK_ICON[l.level])),
    h('span', { class: 'what' },
      h('span', { class: 'title' }, withPlan && l.planName ? h('strong', {}, l.planName) : '', withPlan && l.planName ? ' · ' : '',
        h('span', { class: l.label || l.level === 'join' ? '' : 'muted' }, name)),
      h('span', { class: 'meta muted small' }, h('span', { class: 'lvl ' + l.level }, t(LINK_ACCESS[l.level])), ' · ',
        join ? [h('span', { class: 'uses' }, t(l.singleUse ? 'members.invite_once_meta' : 'members.invite_many_meta')), ' · '] : '',
        gone ? t('share.ran_out') : l.expiresAt ? t('share.until', { date: new Date(l.expiresAt).toLocaleDateString(locale()) }) : t('share.forever'),
        l.createdBy ? ' · ' + t('share.by', { name: l.createdBy }) : '')),
    h('span', { class: 'acts' }, share,
      gone ? '' : iconBtn('copy', t('share.copy'), (e) => copyLink(l, e.currentTarget)),
      iconBtn('trash', t(join ? 'members.invite_delete_aria' : 'share.delete_aria', { name }), async () => {
        if (!(await ask(t(join ? 'members.invite_delete_title' : 'share.delete_title'), t(join ? 'share.delete_join' : 'share.delete_text', { name }), t('common.remove')))) return;
        if (await write(() => call(Org.deleteLink, { org, id: l.id }))) again();
      }, 'danger')));
}

export const expirySelect = (dflt) => h('select', { 'aria-label': t('share.expires') },
  [[0, 'share.never'], [7, 'share.days_7'], [30, 'share.days_30'], [90, 'share.days_90']].map(([d, k]) => h('option', { value: String(d), selected: d === dflt }, t(k as string))));

// Share one plan: its links, and a new one.
export async function shareDialog(orgSlug, org, plan) {
  let dlg;
  const build = async (key?) => {
    const all = await call(Org.listLinks, { org: orgSlug }, 'links');
    const mine = all.filter((l) => l.level !== 'join' && l.plan === plan.slug);
    const level = h('select', { 'aria-label': t('share.level') }, ['view', 'answer', 'edit'].map((x) => h('option', { value: x }, t(LINK_ACCESS[x]))));
    const label = h('input', { type: 'text', maxlength: '80', placeholder: t('share.label_placeholder'), 'aria-label': t('share.label') });
    const expires = expirySelect(0);
    const title = t('share.title_plan', { name: plan.name });
    if (key) setRefreshKey(key);
    dlg = modal(title, { info: [t('share.info'), t('share.info_levels')] },
      mine.length ? h('ul', { class: 'plain links' }, mine.map((l) => linkRow(l, orgSlug, () => redraw(dlg, build)))) : h('p', { class: 'muted' }, t('share.none')),
      h('h3', {}, t('share.new')),
      h('form', { class: 'new-link', onsubmit: async (e) => {
        e.preventDefault();
        let made;
        if (await write(async () => { made = await call(Org.createLink, { org: orgSlug, plan: plan.slug, level: level.value, label: label.value, expiresDays: Number(expires.value) }, 'link'); })) {
          redraw(dlg, build);
          try { await navigator.clipboard.writeText(linkURL(made)); say(t('share.made_copied')); } catch (err) { say(t('share.made')); }
        }
      } }, field(t('share.label'), label), field(t('share.level'), level), field(t('share.expires'), expires), h('button', { type: 'submit' }, t('share.create'))),
      foot('', closeBtn()));
  };
  await build();
}

// The members page: who is in the organisation, how to invite more, and the links that share its plans (made under
// «Share» on each plan; listed here so they can be seen and deleted in one place). An admin changes roles and invites;
// everyone may leave. Leaving, removing someone and changing one's own role are asked about first.
export async function pageMembers(r, org) {
  if (!org.role) return go('/o/' + enc(r.org));
  const admin = org.role === 'admin';
  const [members, links] = await Promise.all([call(Org.listMembers, { org: r.org }, 'members'), call(Org.listLinks, { org: r.org }, 'links')]);
  const again = () => render();
  const invites = links.filter((l) => l.level === 'join');
  const shared = links.filter((l) => l.level !== 'join');
  const leave = async (m) => {
    const yes = m.you ? await ask(t('members.leave_title'), t('members.leave_confirm', { name: org.name }), t('members.leave'))
      : await ask(t('members.remove_title'), t('members.remove_confirm', { name: m.name }), t('members.remove'));
    if (!yes) return;
    if (await write(() => call(Org.removeMember, { org: r.org, id: m.id }))) { if (m.you) { store.set('org', ''); fetched.clear(); go('/?switch'); } else again(); }
  };
  const row = (m) => h('li', { class: 'member' },
    h('span', { class: 'avatar sm', 'aria-hidden': 'true' }, initials(m.name)),
    h('span', { class: 'what' }, h('span', { class: 'title' }, m.name, m.you ? h('span', { class: 'muted small' }, ' ' + t('members.you')) : ''),
      m.email ? h('span', { class: 'meta muted small' }, m.email) : ''),
    h('span', { class: 'acts' },
      admin ? h('select', { 'aria-label': t('members.role_aria', { name: m.name }), onchange: async (e) => {
        const to = e.target.value;
        if (m.you && !(await ask(t('members.own_role_title'), t('members.own_role_confirm', { role: t(ROLE[to]).toLowerCase() }), t('members.own_role_yes')))) { e.target.value = m.role; return; }
        if (await write(() => call(Org.setMemberRole, { org: r.org, id: m.id, role: to }))) again(); else e.target.value = m.role;
      } }, ['admin', 'member'].map((x) => h('option', { value: x, selected: x === m.role }, t(ROLE[x])))) : h('span', { class: 'muted small' }, t(ROLE[m.role])),
      admin || m.you ? iconBtn(m.you ? 'logout' : 'trash', m.you ? t('members.leave') : t('members.remove_aria', { name: m.name }), () => leave(m), 'danger') : ''));
  const expires = expirySelect(7);
  // an invitation is for a person: whom it is for, as its label (a name, or a role), so the list says who has not joined yet
  const who = h('input', { type: 'text', maxlength: '80', placeholder: t('members.invite_who_placeholder') });
  // for one person (ends when someone joins with it), or for anyone who has it until it runs out
  const uses = h('select', { 'aria-label': t('members.invite_uses') },
    h('option', { value: 'once', selected: true }, t('members.invite_once')), h('option', { value: 'many' }, t('members.invite_many')));
  return h('div', { class: 'org-page members-page' },
    backBar(r, org),
    h('h1', {}, t('nav.members'), infoBtn(t('nav.members'), [t('members.info')])),
    h('ul', { class: 'plain members' }, members.map(row)),
    admin ? [h('h2', {}, t('members.invite')),
      h('p', { class: 'muted small lead' }, t('members.invite_hint')),
      invites.length ? h('ul', { class: 'plain links' }, invites.map((l) => linkRow(l, r.org, again))) : '',
      h('form', { class: 'new-link', onsubmit: async (e) => {
        e.preventDefault();
        let made;
        if (await write(async () => { made = await call(Org.createLink, { org: r.org, level: 'join', label: who.value.trim(), singleUse: uses.value === 'once', expiresDays: Number(expires.value) }, 'link'); })) {
          again();
          try { await navigator.clipboard.writeText(linkURL(made)); say(t('members.invite_made_copied')); } catch (err) { say(t('members.invite_made')); }
        }
      } }, field(t('members.invite_who'), who), field(t('members.invite_uses'), uses), field(t('share.expires'), expires), h('button', { type: 'submit' }, t('members.invite_create')))] : '',
    h('h2', {}, t('members.plan_links')),
    h('p', { class: 'muted small lead' }, t('members.plan_links_hint')),
    shared.length ? h('ul', { class: 'plain links' }, shared.map((l) => linkRow(l, r.org, again, true))) : h('p', { class: 'muted' }, t('share.none')));
}

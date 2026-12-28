'use strict';
const list = document.querySelector('#repositories');
const notice = document.querySelector('#notice');
const filter = document.querySelector('#filter');
const refresh = document.querySelector('#refresh');
const registrySize = document.querySelector('#registry-size');
const maintenance = document.querySelector('#maintenance');
const settings = document.querySelector('#settings');
const gcForm = document.querySelector('#gc-form');
const gcFields = document.querySelector('#gc-fields');
const gcEnabled = document.querySelector('#gc-enabled');
const gcTime = document.querySelector('#gc-time');
const gcTimezone = document.querySelector('#gc-timezone');
const gcStatus = document.querySelector('#gc-status');
const deleteResult = document.querySelector('#delete-result');
let gcTimer;
let inventory = null;
// Bulk-delete selection, per repository: repo name -> Set of row keys (see rowKey).
// Kept outside the DOM so it survives re-renders while the filter is typed;
// pruned against each loaded inventory and cleared on sign-out.
const selectionByRepo = new Map();
// The server holds the session; the browser only has an HttpOnly cookie this
// script cannot read. The password is sent once, to sign in, and never stored.
let session = null; // { username, role } from /api/session
const signin = document.querySelector('#signin');
const app = document.querySelector('#app');
const signout = document.querySelector('#signout');
const signinForm = document.querySelector('#signin-form');
const signinError = document.querySelector('#signin-error');
const signinSubmit = document.querySelector('#signin-submit');

function formatted(value, timeZone) {
  if (!value) return 'Unavailable';
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return 'Unavailable';
  try {
    return new Intl.DateTimeFormat(undefined, { year:'numeric', month:'short', day:'numeric', hour:'2-digit', minute:'2-digit', timeZone }).format(parsed);
  } catch { return parsed.toISOString(); }
}
function el(name, className, value) {
  const item = document.createElement(name);
  if (className) item.className = className;
  if (value !== undefined) item.textContent = value;
  return item;
}
// Every API call sends the session cookie (same origin only). State-changing
// calls add X-Registreasy-Action, which a cross-site page cannot send.
function api(path, method, action, body, signal) {
  const headers = {};
  if (action) headers['X-Registreasy-Action'] = action;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  return fetch(path, {
    method: method || 'GET', cache: 'no-store', credentials: 'same-origin', headers, signal,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
}
const EXPIRED = 'Your session has expired. Please sign in again.';
async function callDelete(body) {
  const response = await api('/api/delete', 'POST', 'delete', body);
  const payload = await response.json().catch(() => ({}));
  if (response.status === 401) { showSignin(EXPIRED); throw Error('signed out'); }
  if (!response.ok || typeof payload.preview !== 'boolean') {
    const error = Error(payload.message || payload.error || ('Delete request returned HTTP ' + response.status));
    error.definite = response.status < 500 && !response.ok;
    throw error;
  }
  return payload;
}
function showNotice(message, isError) {
  notice.textContent = message;
  notice.classList.toggle('error', !!isError);
  notice.classList.remove('hidden');
}
// A successful delete is confirmed by a toast that fades after a few seconds; anything the user has to
// act on (a partial or unknown outcome, a collected failure) stays until dismissed.
const TOAST_MS = 6000;
// Per-manifest outcomes are only listed when some of them need attention; a clean delete is one line.
const OUTCOME_WORDS = { deleted: 'deleted', refused: 'refused', aliased: 'has other tags', unknown: 'unknown' };
function outcomeCounts(outcomes) {
  const counts = new Map();
  for (const entry of outcomes) counts.set(entry.status, (counts.get(entry.status) || 0) + 1);
  return [...counts].map(([status, count]) => {
    const word = OUTCOME_WORDS[status] || status;
    return count + ' ' + (count === 1 ? 'manifest' : 'manifests') + ' ' + word;
  }).join(', ');
}
let toastTimer;
function hideDeleteResult() {
  clearTimeout(toastTimer);
  deleteResult.classList.add('hidden');
}
function showDeleteResult(message, detail, isError) {
  const body = el('div', 'toast-body');
  body.append(el('strong', '', message));
  if (isError && detail.length) body.append(el('div', '', outcomeCounts(detail)));
  deleteResult.replaceChildren(body, document.querySelector('#delete-result-close'));
  deleteResult.classList.toggle('error', isError);
  deleteResult.classList.remove('hidden');
  clearTimeout(toastTimer);
  const sticky = isError || detail.some(entry => entry.status !== 'deleted');
  if (!sticky) toastTimer = setTimeout(hideDeleteResult, TOAST_MS);
}
document.querySelector('#delete-result-close').addEventListener('click', hideDeleteResult);
const deleteDialog = document.querySelector('#delete-dialog');
const deleteButtons = [...deleteDialog.querySelectorAll('[data-delete]')];
const deleteError = document.querySelector('#delete-error');
// Only what the preview itself guarantees is shown here: the digests and tags the server will act on.
// Dates from the rendered inventory would be as old as the last load, so they are left in the table.
function deleteSummary(selection, plan) {
  const lines = [];
  if (selection?.tag) {
    lines.push('Removes ' + plan.digests.join(', '));
  } else {
    lines.push(plan.tags.length + (plan.tags.length === 1 ? ' tag: ' : ' tags: ') + plan.tags.join(', '));
    lines.push('Removes ' + plan.digests.length + (plan.digests.length === 1 ? ' manifest' : ' manifests'));
  }
  return lines;
}
const deleteBusy = document.querySelector('#delete-busy');
const deleteCancel = document.querySelector('#delete-cancel');
// A poll is abandoned after this long. The registry's nginx accepts the connection and then holds it while
// it drains, so a request can outlive the deadline instead of failing; every wait below re-checks the
// deadline and the session after a timed-out poll rather than waiting on one fetch forever.
const POLL_TIMEOUT_MS = 5000;
async function maintenanceState(timeout) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await api('/api/maintenance', 'GET', undefined, undefined, controller.signal);
    if (response.status === 401) { showSignin(EXPIRED); throw Error('Session expired'); }
    if (!response.ok) throw Error('HTTP ' + response.status);
    return await response.json();
  } finally { clearTimeout(timer); }
}
// Server bounds: 30s drain + 30s lock + 900s collection (GC_*_SECONDS defaults), plus slack.
const GC_WAIT_MS = 20 * 60 * 1000;
// Plain-language last-run outcomes (entrypoint.sh); unknown values fall back to the raw token.
const GC_OUTCOMES = {
  completed: 'completed',
  drain_timeout: 'skipped because the registry was busy; nothing was freed',
  lock_timeout: 'skipped because a delete was still in progress; nothing was freed',
  timed_out: 'stopped after exceeding its time limit',
  failed: 'failed',
  interrupted: 'interrupted by a restart',
};
// What happened to the delete carried by a finished run.
function queuedDeleteText(last) {
  const { repo, tag, tags, status, message } = last.delete;
  const label = tag ? repo + ':' + tag : tags ? tags.length + (tags.length === 1 ? ' selected tag' : ' selected tags') + ' in ' + repo : repo;
  const reason = GC_OUTCOMES[last.outcome] || last.outcome;
  if (status === 'confirmed') {
    return last.outcome === 'completed' ? 'Deleted ' + label + ' and garbage collection completed.'
      : 'Deleted ' + label + ', but garbage collection did not complete: ' + reason + '.';
  }
  if (status === 'queued') return 'Nothing was deleted from ' + label + ' (collection ' + reason + '). Preview again to retry.';
  if (status === 'not_deleted') return 'Nothing was deleted from ' + label + ': ' + message + '. Preview again to retry.';
  if (status === 'partial') return 'Partially deleted ' + label + '. Review the result before retrying.';
  if (status === 'refused') return 'The registry refused the delete for ' + label + '.';
  return 'Delete outcome unknown for ' + label + '. Preview again before retrying.';
}
// Poll (the registry is offline for a while) until the run holding the queued delete has finished.
// Polls fail or hang while nginx drains, so only the overall deadline (or the user) ends a stuck wait.
async function waitForRun(wait, startedAt) {
  const deadline = Date.now() + GC_WAIT_MS;
  for (;;) {
    await new Promise(resolve => setTimeout(resolve, 2000));
    if (!session) throw Error('Signed out');
    if (wait.background) return 'background';
    if (Date.now() > deadline) throw Error('still running or the server is unreachable; check Settings');
    let state;
    try { state = await maintenanceState(Math.min(POLL_TIMEOUT_MS, Math.max(1000, deadline - Date.now()))); }
    catch (error) {
      if (!session) throw error;
      continue; // registry offline or a hung poll; the next pass re-checks the deadline
    }
    const last = state.last_run;
    if (!state.active) {
      if (last?.started_at === startedAt) return last;
      throw Error('its result is no longer available');
    }
  }
}
let deleteSeq = 0;
async function deleteFlow(repo, selection) {
  hideDeleteResult();
  const tag = selection?.tag || null;
  const tags = selection?.tags ? [...selection.tags] : null;
  const selector = tag ? { tag } : tags ? { tags } : {};
  const target = tag ? repo + ':' + tag : repo;
  const label = tag ? target : tags ? tags.length + (tags.length === 1 ? ' selected tag' : ' selected tags') + ' in ' + repo : repo;
  document.querySelector('#delete-title').textContent = tag ? 'Delete:' : tags ? 'Delete selected tags in:' : 'Delete all in:';
  const meta = document.querySelector('#delete-meta');
  meta.replaceChildren(el('code', '', target));
  deleteError.classList.add('hidden');
  for (const button of deleteButtons) button.disabled = true;
  document.querySelector('#delete-body').hidden = true;
  const flow = ++deleteSeq;
  deleteDialog.showModal();
  let plan;
  try {
    plan = await callDelete({ repo, ...selector, preview: true });
  } catch (error) {
    if (flow !== deleteSeq || !deleteDialog.open) return;
    if (!session) return deleteDialog.close();
    deleteError.textContent = error.message;
    deleteError.classList.remove('hidden');
    return;
  }
  // A preview that returns after Cancel (or after another delete opened) must not take over the dialog.
  if (flow !== deleteSeq || !deleteDialog.open) return;
  meta.replaceChildren(el('code', '', target), ...deleteSummary(selector, plan).map(line => el('div', '', line)));
  document.querySelector('#delete-body').hidden = false;
  for (const button of deleteButtons) button.disabled = false;
  const run = async collect => {
    for (const button of deleteButtons) button.disabled = true;
    deleteCancel.disabled = true;
    deleteError.classList.add('hidden');
    const busy = text => { deleteBusy.querySelector('span').textContent = text; deleteBusy.classList.remove('hidden'); };
    const stopBusy = () => { deleteBusy.classList.add('hidden'); deleteCancel.disabled = false; deleteCancel.textContent = 'Cancel'; };
    const wait = { background: false };
    try {
      busy(collect ? 'Queuing delete…' : 'Deleting…');
      const done = await callDelete({ repo, ...selector, plan_id: plan.plan_id, ...(collect && { collect }) });
      const message = {
        confirmed: 'Deleted ' + label + '. Disk space is reclaimed at the next garbage collection.',
        partial: 'Partially deleted ' + label + '. Review the result before retrying.',
        unknown: 'Delete outcome unknown for ' + label + '. Preview again before retrying.',
        refused: 'The registry refused the delete for ' + label + '.',
      };
      let text = message[done.outcome], outcomes = done.outcomes, failed = !done.deleted;
      if (done.queued) {
        busy('Waiting for transfers to finish, then deleting and collecting; the registry is briefly offline…');
        try {
          deleteCancel.textContent = 'Continue in background';
          deleteCancel.disabled = false;
          deleteWait = wait;
          const last = await waitForRun(wait, done.started_at);
          if (last === 'background') {
            text = 'Delete of ' + label + ' is queued and continues in the background; its result will appear in Settings.';
            outcomes = []; failed = false;
          } else {
            text = queuedDeleteText(last);
            outcomes = last.delete.outcomes || [];
            failed = last.delete.status !== 'confirmed' || last.outcome !== 'completed';
          }
        } catch (error) {
          if (!session) return deleteDialog.close();
          stopBusy();
          deleteError.textContent = 'Delete of ' + label + ' was queued, but its result is not known: ' + error.message + '. Check Settings.';
          deleteError.classList.remove('hidden');
          await load();
          return;
        } finally {
          deleteWait = null;
        }
      }
      stopBusy();
      deleteDialog.close();
      showDeleteResult(text, outcomes, failed);
      await load();
    } catch (error) {
      stopBusy();
      if (!session) return deleteDialog.close();
      deleteDialog.close();
      showDeleteResult(!error.definite ? 'Delete outcome unknown. Preview again before retrying.' : error.message, [], true);
    }
  };
  deleteDialog.querySelector('[data-delete="confirm"]').onclick = () => run(false);
  deleteDialog.querySelector('[data-delete="collect"]').onclick = () => run(true);
}
// While "Delete and collect now" waits, the Cancel button reads "Continue in background": stop waiting but
// keep the dialog open until runGc notices (within one poll), so the closing notice explains what happened.
let deleteWait = null;
deleteCancel.addEventListener('click', () => {
  if (!deleteWait) return deleteDialog.close();
  deleteWait.background = true;
  deleteCancel.disabled = true;
  deleteBusy.querySelector('span').textContent = 'Leaving it running…';
});
deleteDialog.addEventListener('cancel', event => {
  if (!deleteCancel.disabled && !deleteWait) return;
  event.preventDefault();
  if (!deleteCancel.disabled) deleteCancel.click();
});
async function loadMaintenance(action, body) {
  const currentSession = session;
  gcFields.disabled = true;
  try {
    let state;
    if (action) {
      const response = await api('/api/maintenance', 'POST', action, body);
      if (session !== currentSession || !maintenance.open) return;
      if (response.status === 401) return showSignin(EXPIRED);
      state = await response.json();
      if (!response.ok) {
        const error = Error(state.message || 'Garbage collection status unavailable.');
        error.definite = response.status < 500;
        throw error;
      }
    } else state = await maintenanceState(POLL_TIMEOUT_MS).catch(error => {
      throw Error(error?.name === 'AbortError' ? 'The registry did not answer in time.' : error.message);
    });
    if (session !== currentSession || !maintenance.open) return;
    gcEnabled.checked = state.enabled;
    gcTime.value = state.time;
    gcTimezone.value = state.timezone;
    const next = state.next_run ? 'Next window: ' + formatted(state.next_run, state.timezone) + '.' : 'Schedule disabled.';
    const last = state.last_run;
    gcStatus.textContent = [
      state.active ? 'Maintenance requested. Registry access will be interrupted.' : next,
      'Time zone: ' + state.timezone + '.',
      state.cleanup_pending ? 'Some deleted data still uses disk space; the next run collects it.' : '',
      last ? 'Last run (' + formatted(last.finished_at, state.timezone) + '): ' + (GC_OUTCOMES[last.outcome] || last.outcome) + '.' : '',
      last?.delete ? queuedDeleteText(last) : '',
    ].filter(Boolean).join(' ');
    if (state.active) {
      gcTimer = setTimeout(watchMaintenance, 2000);
      return;
    }
    if (action === 'gc-settings') gcStatus.textContent = 'Schedule saved. ' + gcStatus.textContent;
    gcFields.disabled = false;
    return !state.active;
  } catch (error) {
    if (session !== currentSession || !maintenance.open) return;
    gcStatus.textContent = error.message;
    if (action === 'gc-run' && !error.definite) {
      gcStatus.textContent = 'Checking whether maintenance started…';
      gcTimer = setTimeout(watchMaintenance, 2000);
    } else {
      gcFields.disabled = false;
    }
  }
}
async function watchMaintenance() {
  if (!session?.can_delete || !maintenance.open) return;
  const ready = await loadMaintenance();
  if (ready) await load();
  else if (!gcFields.disabled) {
    gcFields.disabled = true;
    gcStatus.textContent = 'Waiting for the registry to return…';
    gcTimer = setTimeout(watchMaintenance, 2000);
  }
}
const zones = ['UTC', ...(Intl.supportedValuesOf ? Intl.supportedValuesOf('timeZone') : [])];
document.querySelector('#timezones').replaceChildren(...zones.map(zone => {
  const option = document.createElement('option');
  option.value = zone;
  return option;
}));
settings.addEventListener('click', () => {
  maintenance.showModal();
  showTab(session?.can_delete ? 'maintenance' : 'privacy');
  if (session?.can_delete) {
    gcStatus.textContent = 'Loading settings…';
    loadMaintenance();
  }
  loadTelemetry();
});
// --- Settings tabs ---
const tabs = [...document.querySelectorAll('#maintenance [role=tab]')];
function showTab(name) {
  for (const tab of tabs) {
    const on = tab.dataset.tab === name;
    tab.setAttribute('aria-selected', String(on));
    tab.tabIndex = on ? 0 : -1;
    document.querySelector('#' + tab.getAttribute('aria-controls')).hidden = !on;
  }
}
for (const tab of tabs) {
  tab.addEventListener('click', () => showTab(tab.dataset.tab));
  tab.addEventListener('keydown', event => {
    const visible = tabs.filter(t => !t.hidden);
    const at = visible.indexOf(tab);
    const next = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!next) return;
    const target = visible[(at + next + visible.length) % visible.length];
    showTab(target.dataset.tab);
    target.focus();
    event.preventDefault();
  });
}
// --- Telemetry consent (banner + Privacy & Telemetry tab) ---
const banner = document.querySelector('#telemetry-banner');
const telStatus = document.querySelector('#tel-status');
const LEVELS = { 0: 'Disabled', 1: 'Enabled: install count only', 2: 'Enabled: usage metadata' };
let telemetry = null;
function previewBlocks(state) {
  return [['1', 'Count my install'], ['2', 'Share usage metadata']].map(([level, title]) => {
    const box = el('div', 'tel-preview');
    box.append(el('strong', '', title), el('pre', '', state.previews[level] ? JSON.stringify(state.previews[level], null, 2) : 'Preview unavailable on this server.'));
    return box;
  });
}
function renderTelemetry(state) {
  telemetry = state;
  const undecided = state.level === null;
  banner.classList.toggle('hidden', !(undecided && !state.do_not_track && session?.can_delete));
  document.querySelector('#tel-choice').classList.toggle('hidden', !session?.can_delete);
  for (const body of document.querySelectorAll('[data-preview-body]')) body.replaceChildren(...previewBlocks(state));
  document.querySelector('#tel-catalog').replaceChildren(...state.catalog.map(m => {
    const row = el('tr');
    row.append(el('td', '', m.name), el('td', '', m.kind), el('td', '', m.description));
    return row;
  }));
  document.querySelector('#tel-never').textContent = 'Never collected: ' + state.never_collected;
  const lines = [undecided ? 'No choice made yet. Nothing is sent.' : LEVELS[state.level] + '.'];
  if (!session?.can_delete) lines.push('Only the publisher account can change this choice.');
  if (state.do_not_track) lines.push('DO_NOT_TRACK is set on the server, so nothing is sent whatever you choose.');
  else if (state.level > 0 && !state.reporting) lines.push('Your choice is saved, but nothing is being sent: the data directory is not writable, or the collector client could not start.');
  telStatus.textContent = lines.join(' ');
  for (const b of document.querySelectorAll('[data-consent]')) b.setAttribute('aria-pressed', String(String(state.level) === b.dataset.consent));
}
function telemetryError(message) {
  for (const box of document.querySelectorAll('[data-telemetry-error]')) {
    box.textContent = message || '';
    box.classList.toggle('hidden', !message);
  }
}
async function loadTelemetry() {
  const currentSession = session;
  try {
    const response = await api('/api/telemetry');
    if (session !== currentSession) return;
    if (response.status === 401) return showSignin(EXPIRED);
    if (!response.ok) throw Error('Telemetry settings unavailable.');
    renderTelemetry(await response.json());
  } catch (error) {
    if (session === currentSession) { telStatus.textContent = error.message; telemetryError(''); }
  }
}
async function chooseTelemetry(level) {
  const currentSession = session;
  telemetryError('');
  try {
    const response = await api('/api/telemetry', 'POST', 'telemetry-consent', { level });
    if (session !== currentSession) return;
    if (response.status === 401) return showSignin(EXPIRED);
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(payload.message || 'Could not save the choice.');
    renderTelemetry(payload);
  } catch (error) {
    if (session === currentSession) telemetryError(error.message);
  }
}
for (const b of document.querySelectorAll('[data-consent]')) b.addEventListener('click', () => chooseTelemetry(Number(b.dataset.consent)));
// --- Feedback ---
const feedbackDialog = document.querySelector('#feedback-dialog');
const feedbackForm = document.querySelector('#feedback-form');
const feedbackError = document.querySelector('#feedback-error');
const feedbackSubmit = document.querySelector('#feedback-submit');
const feedbackThanks = document.querySelector('#feedback-thanks');
const feedbackIntro = document.querySelector('#feedback-intro');
document.querySelector('#feedback-open').addEventListener('click', () => {
  feedbackForm.hidden = false;
  feedbackIntro.hidden = false;
  feedbackThanks.hidden = true;
  feedbackError.classList.add('hidden');
  feedbackDialog.showModal();
});
document.querySelector('#feedback-close').addEventListener('click', () => feedbackDialog.close());
document.querySelector('#feedback-cancel').addEventListener('click', () => feedbackDialog.close());
document.querySelector('#feedback-ok').addEventListener('click', () => feedbackDialog.close());
feedbackDialog.addEventListener('close', () => { feedbackForm.hidden = false; feedbackIntro.hidden = false; feedbackThanks.hidden = true; });
feedbackForm.elements.message.addEventListener('input', event => {
  document.querySelector('#feedback-count').textContent = event.target.value.length.toLocaleString() + ' / 5,000';
});
feedbackForm.addEventListener('submit', async event => {
  event.preventDefault();
  const currentSession = session;
  feedbackSubmit.disabled = true;
  feedbackSubmit.textContent = 'Sending…';
  feedbackError.classList.add('hidden');
  const body = Object.fromEntries(new FormData(feedbackForm));
  try {
    const response = await api('/api/feedback', 'POST', 'feedback', body);
    if (response.status === 401) return showSignin(EXPIRED);
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(payload.message || 'Feedback could not be sent.');
    feedbackForm.reset();
    document.querySelector('#feedback-count').textContent = '0 / 5,000';
    feedbackForm.hidden = true;
    feedbackIntro.hidden = true;
    feedbackThanks.hidden = false;
    document.querySelector('#feedback-ok').focus();
  } catch (error) {
    if (session === currentSession) { feedbackError.textContent = error.message; feedbackError.classList.remove('hidden'); }
  } finally {
    feedbackSubmit.disabled = false;
    feedbackSubmit.textContent = 'Submit feedback';
  }
});
document.querySelector('#settings-close').addEventListener('click', () => maintenance.close());
maintenance.addEventListener('close', () => clearTimeout(gcTimer));
gcForm.addEventListener('submit', event => {
  event.preventDefault();
  loadMaintenance('gc-settings', { enabled: gcEnabled.checked, time: gcTime.value, timezone: gcTimezone.value.trim() });
});
document.querySelector('#gc-run').addEventListener('click', () => {
  if (window.confirm('Run garbage collection now? Pushes and pulls will be interrupted.')) {
    loadMaintenance('gc-run', {});
  }
});
function button(label, className, onClick) {
  const b = el('button', className, label);
  b.type = 'button';
  b.addEventListener('click', onClick);
  return b;
}
function imageGroups(tags) {
  const groups = [];
  const byDigest = new Map();
  for (const tag of tags) {
    let group = tag.digest && byDigest.get(tag.digest);
    if (!group) {
      group = [];
      groups.push(group);
      if (tag.digest) byDigest.set(tag.digest, group);
    }
    group.push(tag);
  }
  return groups;
}
function rowKey(group) {
  return group[0].digest || group.map(item => item.tag).sort().join('\n');
}
function selectionFor(repoName) {
  let selection = selectionByRepo.get(repoName);
  if (!selection) selectionByRepo.set(repoName, selection = new Set());
  return selection;
}
function selectedTagsFor(repoName) {
  const selection = selectionByRepo.get(repoName);
  const repo = inventory?.repositories.find(item => item.name === repoName);
  if (!selection?.size || !repo) return [];
  const tags = [];
  for (const group of imageGroups(repo.tags)) {
    if (selection.has(rowKey(group))) tags.push(...group.map(item => item.tag));
  }
  return tags.sort();
}
function pruneSelections() {
  if (!inventory) return;
  for (const [repoName, selection] of selectionByRepo) {
    const repo = inventory.repositories.find(item => item.name === repoName);
    if (!repo) { selectionByRepo.delete(repoName); continue; }
    const valid = new Set(imageGroups(repo.tags).map(rowKey));
    for (const key of selection) if (!valid.has(key)) selection.delete(key);
    if (!selection.size) selectionByRepo.delete(repoName);
  }
}
function sizeLabel(bytes) {
  if (!Number.isSafeInteger(bytes) || bytes < 0) return 'Unavailable';
  if (bytes < 1024) return bytes + ' B';
  const units = ['KiB', 'MiB', 'GiB', 'TiB'];
  let unit = -1;
  do { bytes /= 1024; unit++; } while (bytes >= 1024 && unit < units.length - 1);
  return bytes.toFixed(1) + ' ' + units[unit];
}
const imageDate = new Intl.DateTimeFormat(undefined, { year:'numeric', month:'short', day:'numeric' });
const imageTime = new Intl.DateTimeFormat(undefined, { hour:'2-digit', minute:'2-digit' });
const folded = new Set();
const fold = document.querySelector('#fold');
function syncFold() {
  fold.disabled = !list.children.length;
  fold.textContent = list.querySelector('[aria-expanded="true"]') ? 'Collapse all' : 'Expand all';
}
fold.addEventListener('click', () => {
  const collapse = !!list.querySelector('[aria-expanded="true"]');
  for (const card of list.children) {
    if (collapse) folded.add(card.dataset.name);
    else folded.delete(card.dataset.name);
  }
  render();
});
document.addEventListener('keydown', event => {
  if (event.key !== '/' || event.ctrlKey || event.altKey || event.metaKey ||
      app.classList.contains('hidden') || document.querySelector('dialog[open]') || event.target === filter) return;
  event.preventDefault();
  filter.focus();
  filter.select();
});

function icon(path) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('aria-hidden', 'true');
  const shape = document.createElementNS(svg.namespaceURI, 'path');
  shape.setAttribute('d', path);
  svg.append(shape);
  return svg;
}
function tagButton(repo, tag) {
  const reference = location.host + '/' + repo + ':' + tag;
  const label = 'Copy pull command for ' + reference;
  const displayTag = tag.replace(/^(rev-[a-f0-9]{7})[a-f0-9]{9,}(?=$|[-_.])/i, '$1…');
  const control = button('', /^rev-[a-f0-9]{7,}/i.test(tag) ? 'tag-sha' : 'tag', async () => {
    const command = 'docker pull ' + reference;
    try {
      await navigator.clipboard.writeText(command);
      noticeCopy.textContent = 'Copied ' + command;
      control.classList.add('copied');
      setTimeout(() => control.classList.remove('copied'), 1400);
    } catch {
      window.prompt('Copy the pull command', command);
    }
  });
  control.title = label;
  control.setAttribute('aria-label', label);
  control.append(el('span', '', displayTag), icon('M9 9h11v12H9z M15 6V3H4v12h2'));
  return control;
}
const noticeCopy = el('div', 'sr-only');
noticeCopy.setAttribute('role', 'status');
app.append(noticeCopy);

function render() {
  list.replaceChildren();
  if (!inventory) return;
  const search = filter.value.trim().toLowerCase();
  const canDelete = inventory.can_delete === true;
  let shown = 0;
  for (const repo of inventory.repositories) {
    const match = repo.name.toLowerCase().includes(search);
    const groups = imageGroups(repo.tags).filter(group => match || group.some(tag => tag.tag.toLowerCase().includes(search)));
    if (!match && !groups.length) continue;
    const tags = groups.flat();
    shown++;
    const card = el('article', 'repo');
    card.dataset.name = repo.name;
    const head = el('div','repo-head');
    const actions = el('div','repo-actions');
    const toggle = button('', 'repo-toggle', () => {
      if (folded.has(repo.name)) folded.delete(repo.name);
      else folded.add(repo.name);
      syncCard();
      syncFold();
    });
    function syncCard() {
      const collapsed = folded.has(repo.name);
      toggle.setAttribute('aria-expanded', String(!collapsed));
      card.lastElementChild.hidden = collapsed;
    }
    toggle.append(icon('M6 9l6 6 6-6'), icon('M3 7l9-5 9 5v10l-9 5-9-5z M3 7l9 5 9-5 M12 12v10 M8 4.25l9 5'),
      el('span','repo-title',repo.name), el('span','repo-meta',tags.length + (tags.length === 1 ? ' tag':' tags')));
    const lastTagged = 'Last tagged ' + formatted(repo.updated_at);
    toggle.title = lastTagged;
    actions.append(el('span','last-tagged', lastTagged));
    const selection = canDelete ? selectionFor(repo.name) : null;
    const rowChecks = [];
    let bulkButton = null;
    let selectAll = null;
    const syncSelection = () => {
      const visibleKeys = groups.map(rowKey);
      const visibleSelected = selection ? visibleKeys.filter(key => selection.has(key)).length : 0;
      if (selectAll) {
        selectAll.checked = visibleKeys.length > 0 && visibleSelected === visibleKeys.length;
        selectAll.indeterminate = visibleSelected > 0 && visibleSelected < visibleKeys.length;
      }
      if (bulkButton) {
        const count = selectedTagsFor(repo.name).length;
        bulkButton.textContent = count ? 'Delete selected (' + count + ')' : 'Delete selected';
        bulkButton.hidden = !count;
      }
    };
    if (canDelete && tags.length) {
      bulkButton = button('Delete selected', 'danger', () => {
        const chosen = selectedTagsFor(repo.name);
        if (chosen.length) deleteFlow(repo.name, { tags: chosen });
      });

      actions.append(bulkButton);
    }
    if (canDelete && repo.tags.length) actions.append(button('Delete all', 'danger', () => deleteFlow(repo.name, null)));
    head.append(toggle, actions);
    card.append(head);
    if (tags.length) {
      const wrapper = el('div','table-wrap');
      const table = el('table');
      const thead = el('thead');
      const titles = el('tr');
      if (canDelete) {
        const selectHead = el('th','select-col');
        selectAll = el('input','select-all');
        selectAll.type = 'checkbox';
        selectAll.setAttribute('aria-label', 'Select all visible tags in ' + repo.name);
        selectAll.addEventListener('change', () => {
          for (const { key, check } of rowChecks) {
            if (selectAll.checked) selection.add(key); else selection.delete(key);
            check.checked = selectAll.checked;
          }
          syncSelection();
        });
        const selectLabel = el('label');
        selectLabel.append(selectAll, el('span','select-all-label','Select all'));
        selectHead.append(selectLabel);
        titles.append(selectHead);
      }
      for (const [title, className] of [['Tags & versions','col-tag'],['Tag updated¹','col-updated'],['Image built²','col-built'],['Size³','col-size'],['Platforms','col-platforms'],['Digest','col-digest']]) titles.append(el('th',className,title));
      if (canDelete) titles.append(el('th','actions',''));
      thead.append(titles); table.append(thead);
      const tbody = el('tbody');
      for (const group of groups) {
        const tag = group[0];
        const row = el('tr');
        const key = rowKey(group);
        if (canDelete) {
          const cell = el('td','select-col');
          const check = el('input','row-check');
          check.type = 'checkbox';
          check.checked = selection.has(key);
          check.setAttribute('aria-label', 'Select ' + group.map(item => item.tag).join(', ') + ' for deletion');
          check.addEventListener('change', () => {
            if (check.checked) selection.add(key); else selection.delete(key);
            syncSelection();
          });
          const hitArea = el('label');
          hitArea.append(check);
          cell.append(hitArea);
          row.append(cell);
          rowChecks.push({ key, check });
        }
        const tagCell = el('td','tags');
        const tagList = el('div', 'tag-list');
        for (const item of group) tagList.append(tagButton(repo.name, item.tag));
        tagCell.append(tagList);
        row.append(tagCell);
        for (const [label, value] of [['Tag updated¹', tag.tag_updated_at], ['Image built²', tag.built_at]]) {
          const date = new Date(value);
          const valid = value && !Number.isNaN(date.getTime());
          const cell = el('td', valid ? 'timestamp' : 'missing');
          if (valid) {
            cell.append(imageDate.format(date),
              el('small', 'clock', imageTime.format(date)));
          } else cell.textContent = 'Unavailable';
          cell.dataset.label = label;
          row.append(cell);
        }
        const size = el('td', tag.size_bytes == null ? 'missing' : '', sizeLabel(tag.size_bytes));
        if (tag.platform) size.append(el('small', 'platform', 'For ' + tag.platform));
        size.dataset.label = 'Size³';
        row.append(size);
        row.append(el('td', tag.platforms?.length ? 'platforms-cell' : 'platforms-cell missing', tag.platforms?.join(', ') || 'Unavailable'));
        const digestCell = el('td');
        digestCell.dataset.label = 'Digest';
        const digest = el('code','',tag.digest ? tag.digest.slice(0,23) + '…' : 'Unavailable');
        if (tag.digest) digest.title = tag.digest;
        digestCell.append(digest); row.append(digestCell);
        if (canDelete) {
          const cell = el('td','actions');
          // Tags sharing a row share a manifest, and the server only deletes it with all of them.
          const names = group.map(item => item.tag);
          const remove = button('', 'danger small', () =>
            deleteFlow(repo.name, names.length > 1 ? { tags: names } : { tag: tag.tag }));
          remove.title = 'Delete ' + repo.name + ':' + names.join(', ');
          remove.setAttribute('aria-label', remove.title);
          remove.append(icon('M3 6h18 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7 M14 10v7'));
          cell.append(remove);
          row.append(cell);
        }
        tbody.append(row);
      }
      syncSelection();
      table.append(tbody);wrapper.append(table);card.append(wrapper);
    } else card.append(el('div','no-tags', repo.error ? 'Tags could not be read' : 'No tags found'));
    syncCard();
    list.append(card);
  }
  syncFold();
  notice.classList.toggle('hidden', shown > 0);
  if (!shown) notice.textContent = search ? 'No matching repositories or tags.' : 'No images have been pushed yet.';
}
async function getHealth() {
  const dot = document.querySelector('#status-dot');
  const label = document.querySelector('#status-text');
  try {
    const response = await fetch('/healthz',{cache:'no-store'});
    const state = await response.json();
    const healthy = response.ok && state.status === 'ok';
    dot.className = 'dot '+(healthy?'ok':'bad');
    label.textContent = healthy ? 'Registry healthy' : 'Registry degraded';
  } catch { dot.className='dot bad'; label.textContent='Health unavailable'; }
}
function applyInventory() {
  document.querySelector('#repo-count').textContent=inventory.repository_count;
  document.querySelector('#repo-label').textContent = inventory.repository_count === 1 ? 'repository' : 'repositories';
  document.querySelector('#tag-label').textContent = inventory.tag_count === 1 ? 'tag' : 'tags';
  document.querySelector('#tag-count').textContent=inventory.tag_count;
  document.querySelector('#last-checked').textContent=formatted(inventory.generated_at);
  document.querySelector('#access').textContent = inventory.can_delete ? 'Publisher access' : 'Read-only';
  pruneSelections();
  render();
}
async function load() {
  if (!session) return showSignin();
  refresh.disabled=true;
  showNotice('Loading inventory…', false);
  try {
    const response = await api('/api/inventory');
    if (response.status === 401) { showSignin(EXPIRED); return; }
    if (response.status === 429) throw Error('Too many requests; wait a few seconds and refresh.');
    if (!response.ok) {
      const state = await response.json().catch(() => ({}));
      if (state.error === 'inventory_limit') {
        throw Error('Inventory is limited to ' + state.limit.toLocaleString() + ' repositories or tags. Use Docker to access images.');
      }
      throw Error('Inventory unavailable (HTTP ' + response.status + ')');
    }
    inventory=await response.json();
    applyInventory();
  } catch(error) {
    inventory = null;
    list.replaceChildren();
    syncFold();
    showNotice(error.message || 'Inventory unavailable', true);
  } finally { refresh.disabled=false; }
  await getHealth();
}
// The sign-in card is in the initial markup, visible, and only hidden once a
// session is found: password managers scan the page at load and ignore fields
// inside a display:none section, so a card revealed later is never autofilled.
// firstRender keeps that initial card free of programmatic focus, which would
// suppress the browser's autofill dropdown.
let firstRender = true;
function resetSigninForm() {
  signinError.classList.add('hidden');
  // On the first render, leave the field alone: the browser may already have
  // autofilled the saved password, and clearing it would discard that.
  if (firstRender) { firstRender = false; return; }
  document.querySelector('#password').value = '';
  const username = document.querySelector('#username');
  (username.value ? document.querySelector('#password') : username).focus();
}
function showSignin(message) {
  session = null;
  inventory = null;
  registrySize.textContent = '—';
  clearTimeout(gcTimer);
  if (maintenance.open) maintenance.close();
  if (feedbackDialog.open) feedbackDialog.close();
  // A delete in progress may still be awaiting a fetch; make sure it cannot reopen or write to the dialog.
  ++deleteSeq;
  selectionByRepo.clear();
  document.querySelector('#access').textContent = '';
  folded.clear();
  filter.value = '';
  noticeCopy.textContent = '';
  deleteWait = null;
  if (deleteDialog.open) deleteDialog.close();
  deleteBusy.classList.add('hidden');
  deleteCancel.disabled = false;
  deleteCancel.textContent = 'Cancel';
  banner.classList.add('hidden');
  document.querySelector('#feedback-open').classList.add('hidden');
  deleteResult.classList.add('hidden');
  list.replaceChildren();
  app.classList.add('hidden');
  refresh.classList.add('hidden');
  signout.classList.add('hidden');
  settings.classList.add('hidden');
  signin.classList.remove('hidden');
  resetSigninForm();
  if (message) { signinError.textContent = message; signinError.classList.remove('hidden'); }
}
function showApp() {
  signin.classList.add('hidden');
  app.classList.remove('hidden');
  refresh.classList.remove('hidden');
  signout.classList.remove('hidden');
  settings.classList.remove('hidden');
  document.querySelector('#feedback-open').classList.remove('hidden');
  document.querySelector('#tab-maintenance').hidden = !session?.can_delete;
  document.querySelector('#panel-maintenance').hidden = !session?.can_delete;
  loadTelemetry();
  measureRegistrySize();
}
signinForm.addEventListener('submit', async event => {
  event.preventDefault();
  const pw = document.querySelector('#password').value;
  const user = document.querySelector('#username').value.trim();
  if (!pw || !user) return;
  signinSubmit.disabled = true;
  signinError.classList.add('hidden');
  try {
    const response = await api('/api/session', 'POST', 'signin', { username: user, password: pw });
    document.querySelector('#password').value = '';
    if (response.status === 401) {
      signinError.textContent = 'That username or password was not accepted.';
      signinError.classList.remove('hidden');
      document.querySelector('#password').focus();
      return;
    }
    if (response.status === 429) throw Error('too many attempts; wait a while and try again');
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw Error(payload.message || ('HTTP ' + response.status));
    session = payload;
    showApp();
    await load();
  } catch (error) {
    signinError.textContent = 'Sign-in failed: ' + error.message;
    signinError.classList.remove('hidden');
  } finally {
    signinSubmit.disabled = false;
  }
});
signout.addEventListener('click', async () => {
  try { await api('/api/session', 'DELETE', 'signout'); } catch { /* signed out locally regardless */ }
  showSignin();
});
filter.addEventListener('input', () => {
  folded.clear();
  render();
});
refresh.addEventListener('click',load);
async function measureRegistrySize() {
  const currentSession = session;
  registrySize.textContent = 'Measuring…';
  try {
    const response = await api('/api/registry-size');
    if (session !== currentSession) return;
    if (response.status === 401) return showSignin(EXPIRED);
    if (response.status === 409) throw Error('Measurement in progress');
    if (!response.ok) throw Error('Unavailable');
    const { size_bytes } = await response.json();
    if (session === currentSession) registrySize.textContent = sizeLabel(size_bytes);
  } catch (error) {
    if (session === currentSession) registrySize.textContent = error.message;
  }
}
// Resume an existing session (e.g. after a reload) without asking again.
async function start() {
  getHealth();
  try {
    const response = await api('/api/session');
    if (response.ok) { session = await response.json(); showApp(); await load(); return; }
  } catch { /* fall through to the sign-in form */ }
  showSignin();
}
start();

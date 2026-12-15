/* AutoCoverMaster 网页版前端 —— 支持多任务并存 / 运行中追加 / 逐任务取消 */

const JOBS = new Map();      // jobId -> { id, kind, title, status, stage, current, total,
                             //            items, summary, error, logFrom, finished }
const state = {
  activeTab: 'cover',
  pollTimer: null,
  browser: { target: null, path: null, parent: null },
};

const $ = (id) => document.getElementById(id);

/* ══════════ 基础工具 ══════════ */

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (_) { }
    throw new Error(detail);
  }
  return res.json();
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

const LOG_KEEP = 600;          // 单个日志框最多保留的行数
const LOG_CLEAR_MS = 10 * 60 * 1000;   // 每 10 分钟自动清理一次

function log(kind, text, isError = false) {
  const box = $(kind === 'cover' ? 'cover-log' : 'dl-log');
  const line = document.createElement('div');
  if (isError) line.className = 'err';
  const t = new Date().toLocaleTimeString('zh-CN', { hour12: false });
  const total = activeJobs().length;
  const prefix = total > 1 ? `<span class="t">[${kind === 'cover' ? '封面' : '下载'}]</span>` : '';
  line.innerHTML = `${prefix}<span class="t">${t}</span>${escapeHtml(text)}`;
  box.appendChild(line);

  // 超出上限就砍掉最旧的，避免无限堆叠
  while (box.childElementCount > LOG_KEEP) {
    box.removeChild(box.firstElementChild);
  }
  box.scrollTop = box.scrollHeight;
}

/** 清空两个日志框（可留一条说明） */
function clearAllLogs(notice = '') {
  ['cover-log', 'dl-log'].forEach((id) => { $(id).innerHTML = ''; });
  if (notice) log('download', notice);
}

/* 定时自动清理日志 */
setInterval(() => {
  clearAllLogs(`（自动清理）已清空 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })} 之前的日志`);
}, LOG_CLEAR_MS);

function clearLog(kind) {
  $(kind === 'cover' ? 'cover-log' : 'dl-log').innerHTML = '';
}

function hint(id, text, isError = false) {
  const el = $(id);
  el.textContent = text;
  el.style.color = isError ? 'var(--red)' : '';
}

function fmtBytes(n) {
  if (!n) return '0B';
  const u = [['GB', 1024 ** 3], ['MB', 1024 ** 2], ['KB', 1024]];
  for (const [name, size] of u) {
    if (n >= size) return (n / size).toFixed(n / size >= 100 ? 0 : 1) + name;
  }
  return n + 'B';
}

function fmtSpeed(bps) {
  if (!bps) return '0B/s';
  const u = [['MB/s', 1024 ** 2], ['KB/s', 1024]];
  for (const [name, size] of u) {
    if (bps >= size) return (bps / size).toFixed(1) + name;
  }
  return bps + 'B/s';
}

function activeJobs() {
  return [...JOBS.values()].filter((j) => !j.finished);
}

/* ══════════ 选项卡 ══════════ */

document.querySelectorAll('.tab').forEach((btn) => {
  btn.onclick = () => {
    document.querySelectorAll('.tab').forEach((b) => b.classList.remove('active'));
    document.querySelectorAll('.panel').forEach((p) => p.classList.remove('active'));
    btn.classList.add('active');
    state.activeTab = btn.dataset.tab;
    $(`panel-${state.activeTab}`).classList.add('active');
  };
});

/* ══════════ 初始化 ══════════ */

async function init() {
  try {
    const sys = await api('/api/system');
    const badge = $('ffmpeg-badge');
    if (sys.ffmpeg) {
      badge.textContent = sys.libtorrent ? 'FFmpeg + libtorrent 就绪' : 'FFmpeg 就绪';
      badge.className = 'badge ok';
    } else {
      badge.textContent = 'FFmpeg 缺失（首次运行自动下载）';
      badge.className = 'badge bad';
    }
    renderPikpak(sys.pikpak || {});
    refreshBadCount();

    if (sys.pikpak && !sys.pikpak.cli) {
      const opt = $('dl-engine').querySelector('option[value="pikpak"]');
      if (opt) { opt.disabled = true; opt.textContent = 'PikPak 云端（CLI 未安装）'; }
    }

    if (!sys.libtorrent) {
      // 没装 libtorrent 就提示一下，不影响使用
      const sel = $('dl-engine');
      if (sel) {
        sel.options[1].disabled = true;
        sel.options[1].textContent = 'libtorrent（未安装）';
        sel.value = 'aria2c';
      }
    }
    const cfg = sys.settings || {};
    if (cfg.pikpak_dir) $('pk-dir').value = cfg.pikpak_dir;
    if (cfg.download_dir) $('dl-folder').value = cfg.download_dir;
    if (cfg.cover_dir) $('cover-folder').value = cfg.cover_dir;
    applyPrefs(cfg.prefs || {});
    // 恢复服务端已有任务（例如刷新页面后）
    (sys.jobs || []).forEach((j) => adoptSnapshot(j));
    if (activeJobs().length) startPolling();
    renderAll();
  } catch (e) {
    log('cover', '初始化失败: ' + e.message, true);
  }
}

/* ══════════ 设置持久化 ══════════ */

/* 控件 id → prefs 键（刷新后自动恢复） */
const PREFS = {
  'dl-workers': 'dl_workers',
  'dl-stall': 'dl_stall',
  'dl-engine': 'dl_engine',
  'pk-dir': 'pikpak_dir',
  'dl-uncensored': 'dl_uncensored',
  'dl-autocover': 'dl_autocover',
  'dl-infer-res': 'dl_infer_res',
  'dl-skip-existing': 'dl_skip_existing',
  'cover-workers': 'cover_workers',
  'cover-mkv': 'cover_mkv',
  'cover-rename': 'cover_rename',
  'cover-skip': 'cover_skip',
};

function collectPrefs() {
  const prefs = {};
  for (const [id, key] of Object.entries(PREFS)) {
    const el = $(id);
    if (!el) continue;
    prefs[key] = el.type === 'checkbox' ? el.checked : el.value;
  }
  return prefs;
}

function applyPrefs(prefs) {
  for (const [id, key] of Object.entries(PREFS)) {
    if (!(key in prefs)) continue;
    const el = $(id);
    if (!el) continue;
    if (el.type === 'checkbox') el.checked = !!prefs[key];
    else el.value = prefs[key];
  }
}

let saveTimer = null;
/** 保存目录 + 界面选项（防抖） */
function saveSettings(extra = {}) {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    api('/api/settings', {
      method: 'POST',
      body: JSON.stringify({ prefs: collectPrefs(), ...extra }),
    }).catch(() => { /* 设置保存失败不影响主流程 */ });
  }, 400);
}

/* ══════════ PikPak 账号 ══════════ */

function renderPikpak(info) {
  const bar = $('pikpak-bar');
  const txt = $('pk-status-text');
  const loginBtn = $('pk-login-btn');
  const logoutBtn = $('pk-logout-btn');
  bar.classList.remove('ok', 'bad');

  if (!info.cli) {
    txt.innerHTML = '<span class="muted2">PikPak CLI 未安装（放到 app/pikpak_bin/）</span>';
    bar.classList.add('bad');
    if (loginBtn) loginBtn.classList.add('hidden');
    if (logoutBtn) logoutBtn.classList.add('hidden');
    return;
  }

  if (!info.logged_in) {
    txt.innerHTML = '<span class="muted2">PikPak 未登录</span>';
    bar.classList.add('bad');
    loginBtn.classList.remove('hidden');
    logoutBtn.classList.add('hidden');
    return;
  }

  bar.classList.add('ok');
  const vip = info.vip
    ? `<span class="vip">${escapeHtml(info.vip_type || info.vip)} ${escapeHtml(info.expire || '')} 到期</span>`
    : '<span class="muted2">非会员</span>';
  const storage = info.storage_used
    ? `<span class="muted2">${escapeHtml(info.storage_used)} / ${escapeHtml(info.storage_total || '?')}</span>`
    : '';
  txt.innerHTML = `<b>${escapeHtml(info.name || '')}</b> · ${vip} · ${storage}`;
  loginBtn.classList.add('hidden');
  logoutBtn.classList.remove('hidden');
}

async function pikpakLogin() {
  const btn = $('pk-login-btn');
  btn.disabled = true;
  btn.textContent = '获取设备码…';
  try {
    const data = await api('/api/pikpak/login', {
      method: 'POST',
      body: JSON.stringify({ method: 'device' }),
    });

    // 优先用后端拼好的完整链接（含 user_code），避免激活页报"缺少 Client ID"
    const url = data.activate_url || data.verification_uri;
    const code = data.user_code || '';
    const token = data.device_code;

    if (!url) throw new Error('未拿到激活链接');

    $('pk-status-text').innerHTML =
      `<span class="muted2">点此授权：</span>
       <a href="${escapeHtml(url)}" target="_blank" style="color:#38bdf8">打开激活页</a>
       <span class="muted2">　验证码</span>
       <b style="font-size:15px;letter-spacing:2px">${escapeHtml(code)}</b>`;

    let tries = 0;
    const limit = Math.ceil((data.expires_in || 300) / 2) + 10;
    const timer = setInterval(async () => {
      tries++;
      if (tries > limit) {
        clearInterval(timer);
        btn.disabled = false;
        btn.textContent = '重新登录';
        return;
      }
      try {
        const r = await api('/api/pikpak/login/poll', {
          method: 'POST',
          body: JSON.stringify({ method: 'device', continue_token: token }),
        });
        const status = (r.status || r.result || '').toString().toLowerCase();
        if (status === 'ok' || r.logged_in === true) {
          clearInterval(timer);
          await refreshPikpak();
          btn.disabled = false;
          btn.textContent = '登录';
        }
      } catch (_) { /* 继续等 */ }
    }, 2500);
  } catch (e) {
    $('pk-status-text').textContent = '登录失败: ' + e.message;
    btn.disabled = false;
    btn.textContent = '重试';
  }
}

async function pikpakOrganize() {
  const dir = ($('pk-dir').value || 'av').trim();
  if (!confirm(`整理云端 /${dir} 目录？

会做的事：
· 把子文件夹里的视频搬到根层
· 删除广告图/广告视频
· 删除空文件夹和纯广告文件夹

（删除进回收站，30 天内可恢复）`)) return;

  const btn = $('pk-organize-btn');
  btn.disabled = true;
  btn.textContent = '整理中…';
  try {
    const r = await api('/api/pikpak/organize', {
      method: 'POST',
      body: JSON.stringify({ dir, dry_run: false }),
    });
    (r.logs || []).forEach((line) => log('download', line));
    const st = r.stat || {};
    log('download',
      `整理完成：拍平 ${st.flattened || 0} 个视频，清理 ${st.cleaned || 0} 个广告，删除 ${st.emptied || 0} 个文件夹`);
    alert(`整理完成

拍平视频：${st.flattened || 0}
清理广告：${st.cleaned || 0}
删除文件夹：${st.emptied || 0}`);
  } catch (e) {
    alert('整理失败: ' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = '整理云端';
  }
}

async function refreshPikpak() {
  try {
    renderPikpak(await api('/api/pikpak/status'));
    refreshBadCount();
  } catch (_) { }
}

async function refreshBadCount() {
  try {
    const s = await api('/api/magnet-memory');
    const el = $('pk-bad-count');
    if (el) el.textContent = s.total || 0;
  } catch (_) { }
}

async function clearBadMagnets() {
  const n = $('pk-bad-count')?.textContent || '0';
  if (!confirm(`清空 ${n} 条失效磁力记录？

清空后，之前失败的番号会重新尝试所有磁力（包括已知死种）。`)) return;
  try {
    await api('/api/magnet-memory/clear', { method: 'POST' });
    await refreshBadCount();
    log('download', '已清空失效磁力记录');
  } catch (e) {
    alert('清空失败: ' + e.message);
  }
}

async function pikpakLogout() {
  if (!confirm('确定退出 PikPak 登录？')) return;
  try {
    await api('/api/pikpak/logout', { method: 'POST' });
    await refreshPikpak();
  } catch (e) {
    alert('退出失败: ' + e.message);
  }
}

/* ══════════ 目录浏览 ══════════ */

async function openBrowser(targetInputId) {
  state.browser.target = targetInputId;
  const current = $(targetInputId).value.trim();
  $('browser-modal').classList.remove('hidden');
  await browseTo(current || '');
}

function closeBrowser() { $('browser-modal').classList.add('hidden'); }

async function browseTo(path) {
  try {
    const data = await api('/api/browse?path=' + encodeURIComponent(path));
    state.browser.path = data.path;
    state.browser.parent = data.parent;
    $('browser-path').textContent = data.path || '此电脑';

    const box = $('browser-list');
    box.innerHTML = '';

    data.dirs.forEach((d) => {
      const el = document.createElement('div');
      el.className = 'item clickable';
      el.innerHTML = `<span class="name">📁 ${escapeHtml(d.name)}</span>`;
      el.onclick = () => browseTo(d.path);
      box.appendChild(el);
    });

    data.files.slice(0, 300).forEach((f) => {
      const el = document.createElement('div');
      el.className = 'item';
      el.innerHTML = `<span class="name">🎞 ${escapeHtml(f.name)}</span>
        <span class="state">${f.size_gb}GB ${f.fanhao ? '· ' + escapeHtml(f.fanhao) : ''}</span>`;
      box.appendChild(el);
    });

    if (!data.dirs.length && !data.files.length) {
      box.innerHTML = '<div class="item"><span class="state">（空目录）</span></div>';
    }
  } catch (e) {
    $('browser-list').innerHTML =
      `<div class="item"><span class="state bad">${escapeHtml(e.message)}</span></div>`;
  }
}

function browserUp() { if (state.browser.parent) browseTo(state.browser.parent); }

async function browserMkdir() {
  const name = $('browser-newname').value.trim();
  if (!name) return;
  try {
    const { path } = await api('/api/mkdir', {
      method: 'POST',
      body: JSON.stringify({ parent: state.browser.path || '', name }),
    });
    $('browser-newname').value = '';
    await browseTo(path);          // 直接进入新目录
  } catch (e) {
    alert('新建文件夹失败: ' + e.message);
  }
}

function browserPick() {
  if (!state.browser.path) return;
  const input = $(state.browser.target);
  input.value = state.browser.path;
  closeBrowser();
  persistDir(state.browser.target, state.browser.path);
}

/** 目录变化后写入设置 */
function persistDir(inputId, path) {
  if (!path) return;
  if (inputId === 'dl-folder') saveSettings({ download_dir: path });
  else if (inputId === 'cover-folder') saveSettings({ cover_dir: path });
}

/* ══════════ 预览番号 ══════════ */

async function scanFolder() {
  const folder = $('cover-folder').value.trim();
  if (!folder) return hint('cover-hint', '请先选择目录', true);

  hint('cover-hint', '扫描中…');
  try {
    const data = await api('/api/scan', {
      method: 'POST',
      body: JSON.stringify({ folder }),
    });
    hint('cover-hint', `共 ${data.count} 个视频`);
  } catch (e) {
    hint('cover-hint', e.message, true);
  }
}

/* ══════════ 提交任务 ══════════ */

async function startCover() {
  const folder = $('cover-folder').value.trim();
  if (!folder) return hint('cover-hint', '请先选择目录', true);

  hint('cover-hint', '提交中…');
  try {
    const { job_id } = await api('/api/cover', {
      method: 'POST',
      body: JSON.stringify({
        folder,
        max_workers: Number($('cover-workers').value) || 3,
        convert_mkv: $('cover-mkv').checked,
        auto_rename: $('cover-rename').checked,
        skip_existing: $('cover-skip').checked,
      }),
    });
    saveSettings({ cover_dir: folder });
    await adopt(job_id);
    hint('cover-hint', '任务已提交，可继续提交其他目录');
  } catch (e) {
    hint('cover-hint', e.message, true);
  }
}

function parseFanhaos(text) {
  return text.split(/[\s,;、，；|]+/).map((s) => s.trim()).filter(Boolean);
}

/**
 * 开始下载
 * @param {boolean} forceNew true=强制新建独立任务；false=有运行中的下载任务时追加
 */
async function startDownload(forceNew = false) {
  if (typeof forceNew !== 'boolean') forceNew = false;

  const fanhaos = parseFanhaos($('dl-fanhaos').value);
  const downloadDir = $('dl-folder').value.trim();

  if (!fanhaos.length) return hint('dl-hint', '请输入番号', true);
  if (!downloadDir) return hint('dl-hint', '请选择下载目录', true);

  const running = activeJobs().filter((j) => j.kind === 'download');
  const appendTo = (!forceNew && running.length === 1) ? running[0].id : null;

  hint('dl-hint', '提交中…');
  try {
    const res = await api('/api/download', {
      method: 'POST',
      body: JSON.stringify({
        fanhaos,
        download_dir: downloadDir,
        max_workers: Number($('dl-workers').value) || 2,
        auto_cover: $('dl-autocover').checked,
        prefer_uncensored: $('dl-uncensored').checked,
        infer_resolution: $('dl-infer-res').checked,
        stall_minutes: Number($('dl-stall').value) || 0,
        engine: $('dl-engine').value,
        pikpak_dir: $('pk-dir').value.trim() || 'av',
        skip_existing: $('dl-skip-existing').checked,
        append_to: appendTo,
      }),
    });

    saveSettings({ download_dir: downloadDir });
    await adopt(res.job_id);
    hint('dl-hint', res.created
      ? `已新建任务，共 ${fanhaos.length} 个番号`
      : `已追加 ${(res.appended || []).length} 个番号到运行中的任务`);
    $('dl-fanhaos').value = '';
  } catch (e) {
    hint('dl-hint', e.message, true);
  }
}

/* ══════════ 任务跟踪 ══════════ */

function ensureJob(id, kind = 'download') {
  if (!JOBS.has(id)) {
    JOBS.set(id, {
      id, kind, title: '', status: 'pending', stage: '', current: 0, total: 0,
      items: [], summary: {}, error: '', logFrom: 0, finished: false, at: Date.now(),
    });
  }
  return JOBS.get(id);
}

async function adopt(jobId) {
  const job = ensureJob(jobId);
  try {
    const snap = await api(`/api/jobs/${jobId}?log_from=0`);
    adoptSnapshot(snap, true);
  } catch (e) {
    log(job.kind, '获取任务状态失败: ' + e.message, true);
  }
  startPolling();
  renderAll();
}

function adoptSnapshot(snap, fresh = false) {
  const job = ensureJob(snap.id, snap.kind);
  job.kind = snap.kind;
  job.title = snap.title;
  job.dir = snap.dir || '';
  job.status = snap.status;
  job.stage = snap.stage;
  job.current = snap.current;
  job.total = snap.total;
  job.bytes_done = snap.bytes_done || 0;
  job.bytes_total = snap.bytes_total || 0;
  job.items = snap.items || [];
  job.summary = snap.summary || {};
  job.error = snap.error || '';
  const wasFinished = job.finished;
  job.finished = ['done', 'cancelled', 'error'].includes(snap.status);
  if (job.finished && !wasFinished) job.finishedAt = Date.now();

  (snap.logs || []).forEach(([, text]) => log(snap.kind, text));
  job.logFrom = snap.log_count ?? job.logFrom;
  return job;
}

function startPolling() {
  if (state.pollTimer) return;
  state.pollTimer = setInterval(pollAll, 700);
}

function stopPollingIfIdle() {
  if (activeJobs().length === 0 && state.pollTimer) {
    clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
}

async function pollAll() {
  const active = activeJobs();
  if (!active.length) {
    stopPollingIfIdle();
    renderAll();
    return;
  }

  await Promise.all(active.map(async (job) => {
    try {
      const snap = await api(`/api/jobs/${job.id}?log_from=${job.logFrom}`);
      adoptSnapshot(snap);
    } catch (e) {
      // 404 = 后端已回收该任务，直接从界面移除
      if (String(e.message).includes('不存在')) {
        JOBS.delete(job.id);
      } else {
        job.status = 'error';
        job.error = e.message;
        job.finished = true;
      }
    }
  }));

  renderAll();
  stopPollingIfIdle();
}

/* ══════════ 渲染 ══════════ */

/** 移除已完成超过 10 分钟的任务卡片 */
function pruneFinishedJobs(maxAgeMs = 10 * 60 * 1000) {
  const now = Date.now();
  let removed = 0;
  for (const [id, job] of JOBS) {
    if (job.finished && job.finishedAt && now - job.finishedAt > maxAgeMs) {
      JOBS.delete(id);
      removed++;
    }
  }
  return removed;
}

setInterval(() => {
  if (pruneFinishedJobs()) renderAll();
}, 60 * 1000);

function renderAll() {
  renderJobs('download', 'dl-jobs');
  renderJobs('cover', 'cover-jobs');
  updateFooter();
  updateDownloadButton();
}

function updateDownloadButton() {
  const running = activeJobs().filter((j) => j.kind === 'download');
  const btn = $('dl-start');
  if (running.length === 1) {
    btn.textContent = '追加到进行中的任务';
    btn.title = `当前任务 ${running[0].id} 正在运行`;
  } else {
    btn.textContent = '开始下载';
    btn.title = '';
  }
  $('dl-new').classList.toggle('hidden', running.length === 0);
}

function renderJobs(kind, containerId) {
  const box = $(containerId);
  const jobs = [...JOBS.values()]
    .filter((j) => j.kind === kind)
    .sort((a, b) => b.at - a.at)
    .slice(0, 12);

  const countEl = $(kind === 'cover' ? 'cover-count' : 'dl-count');
  const runningCount = jobs.filter((j) => !j.finished).length;
  countEl.textContent = jobs.length
    ? `${runningCount} 个进行中 / 共 ${jobs.length} 个`
    : '';

  box.innerHTML = '';
  if (!jobs.length) {
    box.innerHTML = '<div class="job-more">暂无任务</div>';
    return;
  }
  jobs.forEach((job) => box.appendChild(buildJobCard(job)));
}

function buildJobCard(job) {
  const card = document.createElement('div');
  card.className = 'job' + (job.finished ? ' finished' : '');

  const percent = job.bytes_total > 0
    ? Math.round(job.bytes_done / job.bytes_total * 100)
    : (job.total ? Math.round(job.current / job.total * 100) : 0);
  let speedText = '';
  if (!job.finished) {
    const sp = (job.items || []).reduce((n, it) => n + ((it.live || {}).speed || 0), 0);
    if (sp > 0) speedText = ' · ' + fmtSpeed(sp);
  }
  const doneText = job.bytes_total > 0
    ? `${fmtBytes(job.bytes_done)} / ${fmtBytes(job.bytes_total)}`
    : `${job.current}/${job.total}`;
  const stateText = job.finished
    ? (job.status === 'done' ? `✅ 完成`
      : job.status === 'cancelled' ? '⏹ 已取消' : '❌ 出错')
    : `${job.stage || '进行中'} · ${doneText}${speedText}`;
  const stateCls = job.finished
    ? (job.status === 'done' ? 'ok' : job.status === 'cancelled' ? '' : 'bad')
    : 'run';

  const head = document.createElement('div');
  head.className = 'job-head';
  head.innerHTML = `
    <span class="job-title">${escapeHtml(job.title || job.id)}</span>
    <span class="job-id">#${job.id}</span>
    <span class="job-state ${stateCls}">${escapeHtml(stateText)}</span>`;

  if (!job.finished) {
    const btn = document.createElement('button');
    btn.className = 'btn tiny danger';
    btn.textContent = '取消';
    btn.onclick = () => cancelJob(job.id);
    head.appendChild(btn);
  }
  card.appendChild(head);

  if (job.dir) {
    const dir = document.createElement('div');
    dir.className = 'job-dir';
    dir.textContent = '📂 ' + job.dir;
    dir.title = job.dir;
    card.appendChild(dir);
  }

  const bar = document.createElement('div');
  bar.className = 'job-bar';
  bar.innerHTML = `<i style="width:${percent}%"></i>`;
  card.appendChild(bar);

  // 摘要
  const s = job.summary || {};
  const parts = [];
  if (s.success != null) parts.push(`成功 ${s.success}`);
  if (s.fail != null) parts.push(`失败 ${s.fail}`);
  if (s.skip != null) parts.push(`跳过 ${s.skip}`);
  if (job.error) parts.push(job.error);
  if (parts.length) {
    const sub = document.createElement('div');
    sub.className = 'job-more';
    sub.textContent = parts.join(' · ');
    card.appendChild(sub);
  }

  // 条目
  if (job.items.length) {
    const list = document.createElement('div');
    list.className = 'job-items';
    job.items.forEach((it) => {
      const el = document.createElement('div');
      el.className = 'item';
      const st = it.status || '';
      const cls = st.includes('✅') ? 'ok' : st.includes('❌') ? 'bad'
        : (st.includes('⬇') || st.includes('⏳') || st.includes('搜索')
           || st.includes('排队')) ? 'run' : '';
      const live = it.live || null;
      let bar = '';
      if (live && live.total > 0) {
        bar = `<span class="mini-bar"><i style="width:${live.percent}%"></i></span>`;
      }
      el.innerHTML = `<span class="name">${escapeHtml(it.name)}</span>
        ${bar}<span class="state ${cls}">${escapeHtml(st)}</span>`;
      if (it.message) el.title = it.message;
      list.appendChild(el);
    });
    card.appendChild(list);
  }

  return card;
}

function updateFooter() {
  const active = activeJobs();
  const wrap = $('progress-wrap');
  if (!active.length) {
    wrap.classList.add('hidden');
    return;
  }
  wrap.classList.remove('hidden');

  const bDone = active.reduce((n, j) => n + (j.bytes_done || 0), 0);
  const bTotal = active.reduce((n, j) => n + (j.bytes_total || 0), 0);
  const cur = active.reduce((n, j) => n + (j.current || 0), 0);
  const total = active.reduce((n, j) => n + (j.total || 0), 0);

  const useBytes = bTotal > 0;
  const pct = useBytes
    ? Math.round(bDone / bTotal * 100)
    : (total ? Math.round(cur / total * 100) : 0);

  $('progress-fill').style.width = `${pct}%`;
  $('progress-text').textContent = useBytes
    ? `${fmtBytes(bDone)} / ${fmtBytes(bTotal)}`
    : `${cur} / ${total}`;
  $('progress-stage').textContent =
    `${active.length} 个任务进行中${active.length === 1 ? ' · ' + (active[0].stage || '') : ''}`;
}

/* ══════════ 取消 ══════════ */

async function cancelJob(jobId) {
  const job = JOBS.get(jobId);
  try {
    await api(`/api/jobs/${jobId}/cancel`, { method: 'POST' });
  } catch (e) {
    log(job?.kind || 'download', '取消失败: ' + e.message, true);
    return;
  }

  // 取消后直接从页面移除该任务
  JOBS.delete(jobId);
  renderAll();
  stopPollingIfIdle();

  // 没有任何任务了 → 整页清空（任务列表 + 日志）
  if (activeJobs().length === 0 && JOBS.size === 0) {
    clearAllLogs('（已取消）任务与日志已清空');
  }
}

/** 取消某类（或全部）任务，并清空页面 */
async function cancelAllJobs(kind) {
  const targets = kind
    ? activeJobs().filter((j) => j.kind === kind)
    : activeJobs();
  if (!targets.length) return;

  await Promise.all(targets.map(async (j) => {
    try {
      await api(`/api/jobs/${j.id}/cancel`, { method: 'POST' });
    } catch (_) { /* 忽略单个失败 */ }
  }));

  targets.forEach((j) => JOBS.delete(j.id));
  renderAll();
  stopPollingIfIdle();

  if (activeJobs().length === 0) {
    clearAllLogs('（已取消）任务与日志已清空');
  }
}

/* ══════════ 选项变化自动保存 ══════════ */

Object.keys(PREFS).forEach((id) => {
  const el = $(id);
  if (el) el.addEventListener('change', () => saveSettings());
});

[['dl-folder', 'download_dir'], ['cover-folder', 'cover_dir'],
 ['pk-dir', 'pikpak_dir']].forEach(([id, key]) => {
  const el = $(id);
  if (!el) return;
  el.addEventListener('change', () => {
    const v = el.value.trim();
    if (v) saveSettings({ [key]: v });
  });
});

/* ══════════ 启动 ══════════ */
init();

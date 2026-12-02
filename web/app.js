/* WeChat AI Exporter · 前端控制台
 *
 * 安全铁律：所有来自后端/聊天记录的文本一律经 textContent 写入，
 * 本文件不出现任何把字符串当 HTML 解析的赋值。
 */

'use strict';

// ---------------------------------------------------------------- 基础工具

const TOKEN = (document.querySelector('meta[name="session-token"]') || {}).content || '';

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function clear(node) {
  while (node && node.firstChild) node.removeChild(node.firstChild);
}

function $(id) {
  return document.getElementById(id);
}

function toast(message, bad) {
  const box = $('toast');
  box.textContent = message;
  box.className = bad ? 'toast is-bad is-show' : 'toast is-show';
  box.hidden = false;
  window.clearTimeout(toast._timer);
  toast._timer = window.setTimeout(() => {
    box.className = bad ? 'toast is-bad' : 'toast';
    window.setTimeout(() => { box.hidden = true; }, 220);
  }, 3600);
}

function fmtTime(value) {
  if (!value) return '—';
  const date = typeof value === 'number' ? new Date(value * 1000) : new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const pad = (n) => String(n).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

function joinWinPath(base, leaf) {
  const cleaned = String(base || '').replace(/[\\/]+$/, '');
  return cleaned ? `${cleaned}\\${leaf}` : leaf;
}

async function pickDirectory(inputId) {
  const bridge = window.pywebview && window.pywebview.api;
  if (!bridge || typeof bridge.pick_directory !== 'function') {
    toast('当前为浏览器模式，请直接粘贴文件夹路径', true);
    return;
  }
  try {
    const picked = await bridge.pick_directory();
    if (picked) {
      $(inputId).value = picked;
      toast('已选择目录');
    }
  } catch (err) {
    toast('选择目录失败', true);
  }
}

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (TOKEN) headers['X-Session-Token'] = TOKEN;
  if (options.body !== undefined && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  const response = await fetch(path, Object.assign({}, options, { headers }));
  let payload = null;
  const text = await response.text();
  if (text) {
    try { payload = JSON.parse(text); } catch (err) { payload = { raw: text }; }
  }
  if (!response.ok) {
    const detail = payload && payload.error ? payload.error : payload || {};
    const message = detail.message || (detail.detail && detail.detail[0] && detail.detail[0].msg) || `请求失败（HTTP ${response.status}）`;
    const error = new Error(message);
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function sseUrl(path) {
  const glue = path.includes('?') ? '&' : '?';
  return TOKEN ? `${path}${glue}token=${encodeURIComponent(TOKEN)}` : path;
}

function openStream(path, handlers) {
  const source = new EventSource(sseUrl(path));
  const bind = (name) => {
    const fn = handlers[name];
    if (!fn) return;
    source.addEventListener(name, (event) => {
      let data = {};
      try { data = JSON.parse(event.data); } catch (err) { data = { raw: event.data }; }
      fn(data, event);
    });
  };
  ['progress', 'warning', 'error', 'completed', 'cancelled', 'message'].forEach(bind);
  source.onerror = () => {
    if (handlers.closed) handlers.closed();
  };
  return () => source.close();
}

const PHASE_LABELS = {
  init: '正在初始化…',
  hook_installing: '正在连接微信进程并安装 Hook…',
  hook_installed: 'Hook 已就绪！请立即在微信点击登录（若已登录请先退出再重登）…',
  waiting_login: '等待微信登录打开数据库以捕获密钥…',
  polling_key: '正在监听微信数据库密钥（请在微信点击登录）…',
  key_captured: '已成功捕获 64 位数据库密钥！',
  hook_cleaned: '已安全清理 Hook 现场',
  hook_cleanup_failed: 'Hook 清理未确认，建议重启微信',
  decrypting: '正在增量解密数据库…',
  messages: '正在导出消息与附件…',
  done: '已完成',
  completed: '已完成',
  failed: '执行失败',
  cancelled: '已取消',
};

function formatEventText(data) {
  if (!data || typeof data !== 'object') return '处理中…';
  if (data.error && data.error.message) return data.error.message;
  if (data.message) return data.message;
  const counters = data.counters || {};
  const phase = String(data.phase || '');
  const baseLabel = PHASE_LABELS[phase] || phase || '处理中…';
  if (counters.total > 0) {
    return `${baseLabel}（${counters.processed || 0}/${counters.total}）`;
  }
  if (data.sessions_total > 0) {
    return `${baseLabel} · 会话 ${data.sessions_done || 0}/${data.sessions_total} · 消息 ${data.messages_done || 0}`;
  }
  return baseLabel;
}

function formatEventPercent(data) {
  if (!data || typeof data !== 'object') return 15;
  const counters = data.counters || {};
  if (counters.total > 0) {
    return Math.round((Number(counters.processed || 0) / Number(counters.total)) * 100);
  }
  if (data.sessions_total > 0) {
    return Math.round((Number(data.sessions_done || 0) / Number(data.sessions_total)) * 100);
  }
  if (data.phase === 'hook_installed' || data.phase === 'polling_key') return 45;
  if (data.phase === 'key_captured') return 90;
  return 20;
}

// ---------------------------------------------------------------- 状态

const state = {
  view: 'source',
  config: null,
  secrets: {},
  defaultExportRoot: '',
  accounts: [],
  sessions: [],
  currentSession: null,
  previewTab: 'messages',
  previewData: null,
  exportTaskId: '',
  exportDir: '',
  streams: {},
  selectedSessions: new Set(),
};

// ---------------------------------------------------------------- 视图切换

const VIEW_META = {
  source: ['数据源与解密', '按「① 选账号目录 → ② 获取密钥 → ③ 增量解密」三步完成准备。'],
  sessions: ['会话筛选与预览', '勾选目标客户/群聊，右侧实时预览聊天记录、AI 话术对与附件。'],
  export: ['导出与归档', '选择 AI 客服学习格式与附件归档模板，支持增量导出与脱敏。'],
  aics: ['AI 客服与游标', '把导出的聊天记录一键直推给本地 wechat-ai-cs，并管理增量游标。'],
};

function switchView(view) {
  state.view = view;
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.classList.toggle('is-active', btn.dataset.view === view);
  });
  document.querySelectorAll('.view').forEach((section) => {
    section.classList.toggle('is-active', section.dataset.view === view);
  });
  const meta = VIEW_META[view] || VIEW_META.source;
  $('viewTitle').textContent = meta[0];
  $('viewSub').textContent = meta[1];
  if (view === 'sessions' && !state.sessions.length) {
    loadSessions(true);
  }
  if (view === 'aics') {
    loadHistory();
  }
}

// ---------------------------------------------------------------- 健康与原生库

async function refreshHealth() {
  try {
    await api('/health');
    $('healthDot').className = 'dot is-ok';
    $('healthText').textContent = '本地服务已连接';
  } catch (err) {
    $('healthDot').className = 'dot is-bad';
    $('healthText').textContent = '本地服务未连接';
  }
}

function renderNative(payload) {
  const pill = $('nativePill');
  const status = payload && payload.ready !== undefined ? payload : (payload && payload.binaries) || {};
  const ready = !!status.ready;
  const binaries = status.binaries;
  const names = Array.isArray(binaries) ? binaries.map((item) => item && item.name) : Object.keys(binaries || {});
  const found = Array.isArray(binaries)
    ? binaries.filter((item) => item && item.found !== false).length
    : names.filter((name) => !binaries[name] || binaries[name].found !== false).length;
  const missing = status.missing || [];
  pill.className = ready ? 'pill is-ok' : 'pill is-bad';
  pill.textContent = ready
    ? `原生库就绪（${found}/${names.length || found}）`
    : `缺少原生库：${missing.join('、') || '未知'}`;
}

function renderKeyBadge() {
  const hasKey = !!(state.secrets.has_db_key || (state.config && state.config.has_db_key));
  $('keyBadge').className = hasKey ? 'badge is-ok' : 'badge';
  $('keyBadge').textContent = hasKey ? '已保存密钥' : '未配置';
}

// ---------------------------------------------------------------- 第 1 步：探测与账号

function selectAccount(account) {
  if (!account) return;
  if (account.data_dir) {
    $('decryptSource').value = account.data_dir;
  }
  if (state.defaultExportRoot && !$('decryptOutput').value.trim()) {
    const folderName = account.wxid || 'account';
    $('decryptOutput').value = joinWinPath(joinWinPath(state.defaultExportRoot, 'decrypted'), folderName);
  }
  toast(`已选中账号：${account.wxid || account.nickname}`);
}

function renderAccounts(accounts) {
  state.accounts = accounts || [];
  $('accountCount').textContent = `${state.accounts.length} 个`;
  const box = $('accountList');
  clear(box);
  if (!state.accounts.length) {
    box.appendChild(el('p', 'empty', '未自动发现微信账号目录。请确认微信已登录，或在第 3 步点「浏览」手动选择 xwechat_files 下的账号文件夹。'));
    return;
  }
  state.accounts.forEach((account, idx) => {
    const item = el('div', idx === 0 ? 'list-item is-active' : 'list-item');
    item.appendChild(el('strong', null, account.nickname || account.wxid || '微信账号'));
    item.appendChild(el('small', null, account.data_dir || account.db_dir || ''));
    item.addEventListener('click', () => {
      document.querySelectorAll('#accountList .list-item').forEach((n) => n.classList.remove('is-active'));
      item.classList.add('is-active');
      selectAccount(account);
    });
    box.appendChild(item);
  });
  // 自动预填第一个探测到的账号（若输入框为空）
  if (!$('decryptSource').value.trim() && state.accounts[0]) {
    selectAccount(state.accounts[0]);
  }
}

async function discover() {
  const button = $('btnDiscover');
  button.disabled = true;
  try {
    const payload = await api('/api/env/discover');
    if (payload.default_export_root) {
      state.defaultExportRoot = payload.default_export_root;
      if (!$('exportDir').value.trim()) {
        $('exportDir').value = joinWinPath(state.defaultExportRoot, 'out');
      }
      if (!$('decryptOutput').value.trim()) {
        const firstWxid = (payload.wechat_accounts && payload.wechat_accounts[0] && payload.wechat_accounts[0].wxid) || 'account';
        $('decryptOutput').value = joinWinPath(joinWinPath(state.defaultExportRoot, 'decrypted'), firstWxid);
      }
    }
    const accounts = payload.wechat_accounts || payload.accounts || [];
    renderAccounts(accounts);
    renderNative(payload.native || {});
    const pids = payload.wechat_pids || [];
    $('discoverHint').textContent = pids.length
      ? `检测到 ${pids.length} 个微信进程正在运行。若需自动提取密钥，请先退出微信再点第 2 步「一键提取密钥」并重新登录。`
      : '当前未检测到微信进程运行；可先启动微信登录界面，再点第 2 步「一键提取密钥」。';
    toast(accounts.length ? `环境探测完成，发现 ${accounts.length} 个微信账号` : '环境探测完成');
  } catch (err) {
    toast(err.message, true);
  } finally {
    button.disabled = false;
  }
}

// ---------------------------------------------------------------- 通用进度流

function setProgress(prefix, percent, text) {
  const bar = $(`${prefix}ProgressBar`);
  const label = $(`${prefix}ProgressText`);
  if (bar && percent !== undefined && percent !== null) {
    bar.style.width = `${Math.max(0, Math.min(100, percent))}%`;
  }
  if (label && text) label.textContent = text;
}

function watchTask(prefix, eventsPath, callbacks) {
  const cb = typeof callbacks === 'function' ? { onDone: callbacks } : (callbacks || {});
  setProgress(prefix, 8, '任务已启动…');
  if (state.streams[prefix]) state.streams[prefix]();
  let settled = false;
  const closeNow = () => {
    if (state.streams[prefix]) {
      state.streams[prefix]();
      state.streams[prefix] = null;
    }
  };
  state.streams[prefix] = openStream(eventsPath, {
    progress(data) {
      const text = formatEventText(data);
      setProgress(prefix, formatEventPercent(data), text);
      if (cb.onProgress) cb.onProgress(data, text);
    },
    warning(data) {
      const text = formatEventText(data);
      setProgress(prefix, undefined, text);
      if (cb.onProgress) cb.onProgress(data, text);
    },
    error(data) {
      settled = true;
      const msg = formatEventText(data);
      setProgress(prefix, 100, `失败：${msg}`);
      closeNow();
      toast(msg, true);
      if (cb.onError) cb.onError(msg, data);
    },
    completed(data) {
      settled = true;
      const msg = formatEventText(data);
      setProgress(prefix, 100, msg);
      closeNow();
      if (cb.onDone) cb.onDone(data);
    },
    cancelled(data) {
      settled = true;
      setProgress(prefix, 0, '已取消');
      closeNow();
      if (cb.onCancelled) cb.onCancelled(data);
    },
    closed() {
      if (!settled) {
        closeNow();
        if (cb.onError) cb.onError('进度连接已断开', {});
      }
    },
  });
}

// ---------------------------------------------------------------- 第 2 步：密钥

async function extractKey() {
  const button = $('btnExtractKey');
  button.disabled = true;
  $('keyProgressWrap').hidden = false;
  $('keyBadge').className = 'badge is-run';
  $('keyBadge').textContent = '监听中';
  try {
    const payload = await api('/api/key/extract', { method: 'POST', body: JSON.stringify({ timeout_seconds: 60 }) });
    watchTask('key', payload.events_url, {
      onDone() {
        button.disabled = false;
        state.secrets.has_db_key = true;
        renderKeyBadge();
        $('keyGuide').textContent = '已成功捕获并保存 64 位数据库密钥！现在可以直接点击下方第 3 步「开始增量解密」。';
        toast('64 位数据库密钥已自动捕获并保存！现在可以执行第 3 步增量解密');
      },
      onError(msg) {
        button.disabled = false;
        renderKeyBadge();
        $('keyGuide').textContent = `提取未成功：${msg}。提示：请先退出微信 → 点「一键提取密钥」→ 再重新打开并登录微信（或直接粘贴 64 位密钥保存）。`;
      },
      onCancelled() {
        button.disabled = false;
        renderKeyBadge();
      },
    });
  } catch (err) {
    button.disabled = false;
    renderKeyBadge();
    setProgress('key', 0, `失败：${err.message}`);
    toast(err.message, true);
  }
}

async function saveManualKey() {
  const rawKey = $('manualDbKey').value.trim();
  if (!/^[0-9a-fA-F]{64}$/.test(rawKey)) {
    toast('请输入正确的 64 位十六进制密钥（0-9 / a-f）', true);
    return;
  }
  try {
    const payload = await api('/api/config', {
      method: 'POST',
      body: JSON.stringify({ db_key: rawKey, replace_secret: true }),
    });
    state.config = payload.config || state.config;
    state.secrets.has_db_key = true;
    $('manualDbKey').value = '';
    renderKeyBadge();
    toast('64 位数据库密钥已安全保存到本机状态库');
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------- 第 3 步：解密

async function runDecrypt() {
  const sourceDir = $('decryptSource').value.trim();
  let outputDir = $('decryptOutput').value.trim();
  if (!sourceDir) {
    toast('请先在第 1 步点击你的微信账号，或点「浏览」选择微信数据目录', true);
    $('decryptBadge').className = 'badge is-bad';
    $('decryptBadge').textContent = '缺少源目录';
    return;
  }
  if (!outputDir && state.defaultExportRoot) {
    outputDir = joinWinPath(joinWinPath(state.defaultExportRoot, 'decrypted'), 'account');
    $('decryptOutput').value = outputDir;
  }

  const button = $('btnDecryptRun');
  $('decryptProgressWrap').hidden = false;
  $('decryptBadge').className = 'badge is-run';
  $('decryptBadge').textContent = '解密中';
  $('decryptHint').textContent = '正在只读解密微信数据库，请稍候…';
  button.disabled = true;

  try {
    const body = { source_dir: sourceDir, output_dir: outputDir };
    const manualKey = $('manualDbKey').value.trim();
    if (/^[0-9a-fA-F]{64}$/.test(manualKey)) {
      body.hex_key = manualKey;
    }
    const payload = await api('/api/decrypt/run', { method: 'POST', body: JSON.stringify(body) });
    watchTask('decrypt', payload.events_url, {
      onDone(data) {
        button.disabled = false;
        $('decryptBadge').className = 'badge is-ok';
        $('decryptBadge').textContent = '已完成';
        const c = (data && data.counters) || {};
        $('decryptHint').textContent = `解密完成（新解密 ${c.decrypted || 0} 个、跳过未变更 ${c.skipped || 0} 个），已自动配置为当前数据源。`;
        $('btnGoSessions').hidden = false;
        toast('数据库增量解密完成！可前往「2. 会话筛选与预览」查看聊天记录');
      },
      onError(msg) {
        button.disabled = false;
        $('decryptBadge').className = 'badge is-bad';
        $('decryptBadge').textContent = '失败';
        $('decryptHint').textContent = `解密失败：${msg}`;
      },
      onCancelled() {
        button.disabled = false;
        $('decryptBadge').className = 'badge';
        $('decryptBadge').textContent = '已取消';
      },
    });
  } catch (err) {
    button.disabled = false;
    $('decryptBadge').className = 'badge is-bad';
    $('decryptBadge').textContent = '失败';
    $('decryptHint').textContent = `无法启动解密：${err.message}`;
    setProgress('decrypt', 0, `失败：${err.message}`);
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------- 会话

function sessionKey(session) {
  return (session && (session.username || session.session_id)) || '';
}

function renderSessions(sessions) {
  state.sessions = sessions || [];
  $('sessionCount').textContent = `${state.sessions.length} 个（已选 ${state.selectedSessions.size} 个）`;
  const box = $('sessionList');
  clear(box);
  if (!state.sessions.length) {
    box.appendChild(el('p', 'empty', '没有匹配的会话。请确认已完成第 3 步增量解密。'));
    return;
  }
  state.sessions.forEach((session) => {
    const sid = sessionKey(session);
    const item = el('div', 'list-item');
    if (state.currentSession === sid) item.classList.add('is-active');

    const topRow = el('div', 'row');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = state.selectedSessions.has(sid);
    cb.addEventListener('click', (e) => e.stopPropagation());
    cb.addEventListener('change', () => {
      if (cb.checked) state.selectedSessions.add(sid);
      else state.selectedSessions.delete(sid);
      $('sessionCount').textContent = `${state.sessions.length} 个（已选 ${state.selectedSessions.size} 个）`;
    });
    topRow.appendChild(cb);
    topRow.appendChild(el('strong', null, session.display_name || session.remark || session.nick_name || sid));
    item.appendChild(topRow);

    const meta = [
      session.is_group ? '群聊' : '私聊',
      session.last_timestamp ? fmtTime(session.last_timestamp) : '—',
      session.last_exported_at ? `上次导出 ${fmtTime(session.last_exported_at)}` : '未导出',
    ];
    item.appendChild(el('small', null, meta.join(' · ')));
    item.addEventListener('click', () => selectSession(sid));
    box.appendChild(item);
  });
}

async function loadSessions(silent) {
  const search = $('sessionSearch').value.trim();
  const kind = $('sessionKind').value;
  try {
    const query = new URLSearchParams();
    if (search) query.set('search', search);
    if (kind) query.set('kind', kind);
    const payload = await api(`/api/sessions?${query.toString()}`);
    renderSessions(payload.sessions || []);
  } catch (err) {
    if (!silent) toast(err.message, true);
  }
}

async function selectSession(sessionId) {
  if (!sessionId) return;
  state.currentSession = sessionId;
  document.querySelectorAll('#sessionList .list-item').forEach((node, index) => {
    const session = state.sessions[index];
    node.classList.toggle('is-active', !!session && sessionKey(session) === sessionId);
  });
  const pane = $('previewPane');
  clear(pane);
  pane.appendChild(el('p', 'empty', '正在加载该会话的聊天记录与 AI 话术对…'));
  try {
    const payload = await api(`/api/sessions/${encodeURIComponent(sessionId)}/preview`, {
      method: 'POST',
      body: JSON.stringify({ limit: 200, style_pairs: true }),
    });
    state.previewData = payload;
    $('previewTabs').hidden = false;
    renderPreview();
  } catch (err) {
    clear(pane);
    pane.appendChild(el('p', 'empty', `加载失败：${err.message}`));
    toast(err.message, true);
  }
}

function renderPreview() {
  const box = $('previewPane');
  clear(box);
  const data = state.previewData;
  if (!data) {
    box.appendChild(el('p', 'empty', '左侧点选一个会话即可预览消息、话术对与附件。'));
    return;
  }
  if (state.previewTab === 'messages') {
    const messages = data.messages || [];
    if (!messages.length) box.appendChild(el('p', 'empty', '这个会话没有可显示的消息。'));
    messages.forEach((message) => {
      const bubble = el('div', message.from_me || message.is_send ? 'msg is-self' : 'msg');
      const head = el('div', 'msg-head');
      head.appendChild(el('span', null, `${message.sender_name || '未知'} · ${message.role || ''}`));
      head.appendChild(el('span', null, fmtTime(message.created_at_iso || message.created_at)));
      bubble.appendChild(head);
      bubble.appendChild(el('div', 'msg-body', message.content || ''));
      box.appendChild(bubble);
    });
  } else if (state.previewTab === 'pairs') {
    const pairs = data.style_pairs || [];
    if (!pairs.length) box.appendChild(el('p', 'empty', '还没有可用的话术对（需要成对的客户问 → 我回复）。'));
    pairs.forEach((pair, index) => {
      const card = el('div', 'msg');
      card.appendChild(el('div', 'msg-head', `话术对 #${index + 1} · ${fmtTime(pair.timestamp)}`));
      card.appendChild(el('div', 'msg-body', `问：${pair.question || ''}`));
      card.appendChild(el('div', 'msg-body', `答：${pair.answer || ''}`));
      box.appendChild(card);
    });
  } else {
    const attachments = data.attachments || [];
    if (!attachments.length) box.appendChild(el('p', 'empty', '这个会话没有附件。'));
    attachments.forEach((attachment) => {
      const card = el('div', 'msg');
      card.appendChild(el('div', 'msg-head', `${attachment.kind || 'file'} · ${attachment.status || ''}`));
      card.appendChild(el('div', 'msg-body', attachment.file_name || attachment.archived_rel_path || ''));
      box.appendChild(card);
    });
  }
}

// ---------------------------------------------------------------- 导出

function selectedFormats() {
  return Array.from(document.querySelectorAll('#formatChips input:checked')).map((input) => input.value);
}

function renderExportSummary(task) {
  const box = $('exportSummary');
  clear(box);
  const rows = [
    ['会话', `${task.sessions_done || 0}/${task.sessions_total || 0}`],
    ['消息', `${task.messages_exported || 0}`],
    ['话术对', `${task.style_pairs_extracted || 0}`],
    ['附件', `${task.attachments_archived || 0}（去重 ${task.attachments_deduped || 0}）`],
    ['失败', `${(task.errors || []).length}`],
  ];
  rows.forEach(([label, value]) => {
    const line = el('div');
    line.appendChild(el('span', null, label));
    line.appendChild(el('span', null, value));
    box.appendChild(line);
  });
}

function appendLog(line) {
  const box = $('exportLog');
  box.textContent = `${box.textContent}${line}\n`;
  box.scrollTop = box.scrollHeight;
}

async function startExport() {
  const formats = selectedFormats();
  if (!formats.length) {
    toast('至少选一种导出格式', true);
    return;
  }
  const sessionIds = state.selectedSessions.size
    ? Array.from(state.selectedSessions)
    : state.sessions.map(sessionKey).filter(Boolean);
  if (!sessionIds.length) {
    toast('请先在「2. 会话筛选与预览」里加载并勾选会话', true);
    return;
  }
  let exportDir = $('exportDir').value.trim();
  if (!exportDir && state.defaultExportRoot) {
    exportDir = joinWinPath(state.defaultExportRoot, 'out');
    $('exportDir').value = exportDir;
  }
  const wantPush = $('optPush').checked;
  if (wantPush && !(state.secrets.has_aics_password || (state.config && state.config.has_aics_password))) {
    const typedPwd = $('aicsPassword') ? $('aicsPassword').value : '';
    if (typedPwd) {
      try {
        await saveAicsConfig(true);
      } catch (err) {
        toast(`保存 AI 客服配置失败：${err.message}`, true);
        return;
      }
    } else {
      toast('已勾选「导出后直推 AI 客服」，请先到「4. AI 客服与游标」填写管理员密码并点「保存配置」（若只导出到本地，请取消该勾选）', true);
      return;
    }
  }
  const body = {
    session_ids: sessionIds,
    export_dir: exportDir,
    formats,
    incremental: $('optIncremental').checked,
    mask_pii: $('optMaskPii').checked,
    dedup_attachments: $('optDedup').checked,
    push_to_aics: wantPush,
    attachment_path_template: $('exportTemplate').value.trim(),
  };
  $('btnStartExport').disabled = true;
  $('btnCancelExport').disabled = false;
  $('exportBadge').className = 'badge is-run';
  $('exportBadge').textContent = '运行中';
  $('exportLog').textContent = '';
  setProgress('export', 5, '正在提交导出任务…');
  try {
    const payload = await api('/api/export/tasks', { method: 'POST', body: JSON.stringify(body) });
    state.exportTaskId = payload.task_id;
    state.exportDir = exportDir;
    watchTask('export', `/api/export/tasks/${encodeURIComponent(payload.task_id)}/events`, {
      onProgress(data, text) {
        appendLog(`[进度] ${text}`);
      },
      onDone() {
        $('btnStartExport').disabled = false;
        $('btnCancelExport').disabled = true;
        $('exportBadge').className = 'badge is-ok';
        $('exportBadge').textContent = '已完成';
        appendLog('[完成] 导出任务已完成');
        refreshExportTask();
        loadHistory();
        toast('导出完成！可点击「打开导出目录」查看文件');
      },
      onError(msg) {
        $('btnStartExport').disabled = false;
        $('btnCancelExport').disabled = true;
        $('exportBadge').className = 'badge is-bad';
        $('exportBadge').textContent = '失败';
        appendLog(`[错误] ${msg}`);
        refreshExportTask();
      },
      onCancelled() {
        $('btnStartExport').disabled = false;
        $('btnCancelExport').disabled = true;
        $('exportBadge').className = 'badge';
        $('exportBadge').textContent = '已取消';
        appendLog('[已取消] 导出任务已停止');
        refreshExportTask();
      },
    });
  } catch (err) {
    $('btnStartExport').disabled = false;
    $('btnCancelExport').disabled = true;
    $('exportBadge').className = 'badge is-bad';
    $('exportBadge').textContent = '失败';
    setProgress('export', 0, `失败：${err.message}`);
    appendLog(`[错误] ${err.message}`);
    toast(err.message, true);
  }
}

async function refreshExportTask() {
  if (!state.exportTaskId) return;
  try {
    const payload = await api(`/api/export/tasks/${encodeURIComponent(state.exportTaskId)}`);
    renderExportSummary(payload.task || payload);
  } catch (err) {
    /* 忽略 */
  }
}

async function cancelExport() {
  if (!state.exportTaskId) return;
  try {
    const res = await api(`/api/export/tasks/${encodeURIComponent(state.exportTaskId)}/cancel`, { method: 'POST' });
    if (res.accepted) {
      $('exportBadge').textContent = '取消中';
      toast('已请求取消，等待当前会话收尾');
    } else {
      toast(`当前任务状态：${res.status}`);
    }
  } catch (err) {
    toast(err.message, true);
  }
}

async function openExportDir() {
  const path = state.exportDir || $('exportDir').value.trim();
  if (!path) {
    toast('还没有导出目录', true);
    return;
  }
  try {
    await api('/api/system/open-path', { method: 'POST', body: JSON.stringify({ path }) });
  } catch (err) {
    toast(err.message, true);
  }
}

async function loadHistory() {
  try {
    const payload = await api('/api/export/history?limit=20');
    const box = $('historyList');
    clear(box);
    const items = payload.tasks || payload.items || payload.history || [];
    if (!items.length) {
      box.appendChild(el('p', 'empty', '还没有导出历史。'));
      return;
    }
    items.forEach((item) => {
      const row = el('div', 'list-item');
      row.appendChild(el('strong', null, `任务 ${String(item.task_id || '').slice(0, 8)} · ${item.messages_exported || 0} 条消息`));
      row.appendChild(el('small', null, `${item.status || ''} · ${fmtTime(item.updated_at || item.finished_at)}`));
      box.appendChild(row);
    });
  } catch (err) {
    /* 忽略 */
  }
}

async function clearCursors() {
  try {
    await api('/api/export/cursors', { method: 'DELETE' });
    toast('游标已清空，下次导出会从头开始');
    loadHistory();
  } catch (err) {
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------- AI 客服

function fillConfig() {
  const config = state.config || {};
  if (!$('exportDir').value && config.default_export_dir) $('exportDir').value = config.default_export_dir;
  if (!$('exportTemplate').value && config.attachment_path_template) $('exportTemplate').value = config.attachment_path_template;
  if (!$('aicsBase').value) $('aicsBase').value = config.aics_base_url || 'http://127.0.0.1:8000';
  if (!$('aicsAccount').value && config.aics_account_id) $('aicsAccount').value = config.aics_account_id;
  if (!$('decryptSource').value && config.wechat_data_dir) $('decryptSource').value = config.wechat_data_dir;
  if (!$('decryptOutput').value && config.decrypted_db_dir) $('decryptOutput').value = config.decrypted_db_dir;
  if (config.decrypted_db_dir) $('btnGoSessions').hidden = false;
  renderKeyBadge();
}

async function loadConfig() {
  try {
    const payload = await api('/api/config');
    state.config = payload.config || {};
    state.secrets = payload.secrets || {};
    fillConfig();
  } catch (err) {
    /* 忽略 */
  }
}

function aicsBody() {
  const body = {
    base_url: $('aicsBase').value.trim() || 'http://127.0.0.1:8000',
    account_id: $('aicsAccount').value.trim(),
  };
  const password = $('aicsPassword').value;
  if (password) body.password = password;
  return body;
}

async function saveAicsConfig(silent) {
  const patch = {
    aics_base_url: $('aicsBase').value.trim() || 'http://127.0.0.1:8000',
    aics_account_id: $('aicsAccount').value.trim(),
  };
  const password = $('aicsPassword').value;
  if (password) {
    patch.aics_password = password;
    patch.replace_secret = true;
  }
  const payload = await api('/api/config', { method: 'POST', body: JSON.stringify(patch) });
  state.config = payload.config || state.config;
  state.secrets = payload.secrets || state.secrets;
  if (password) {
    state.secrets.has_aics_password = true;
    $('aicsPassword').value = '';
  }
  if (!silent) {
    $('aicsBadge').className = 'badge is-ok';
    $('aicsBadge').textContent = state.secrets.has_aics_password ? '已保存配置' : '已保存地址';
    $('aicsHint').textContent = state.secrets.has_aics_password
      ? 'AI 客服地址与管理员密码已保存，现在可以在第 3 页勾选「导出后直推 AI 客服」或直接点「推送选中会话」。'
      : '地址已保存；若要推送，请同时填写管理员密码并点「保存配置」。';
    toast('AI 客服配置已保存');
  }
}

async function testAics() {
  try {
    const body = aicsBody();
    const payload = await api('/api/aics/test', { method: 'POST', body: JSON.stringify(body) });
    // 测试通过时顺带把地址与密码持久化，方便第 3 页直接勾选「导出后直推」
    await saveAicsConfig(true);
    $('aicsBadge').className = 'badge is-ok';
    $('aicsBadge').textContent = '连接正常';
    const info = payload.result || {};
    $('aicsHint').textContent = payload.message || `连接成功（服务可达，配置已自动保存${info.status_code ? `，HTTP ${info.status_code}` : ''}）`;
    toast('AI 客服连接正常，配置已自动保存');
  } catch (err) {
    $('aicsBadge').className = 'badge is-bad';
    $('aicsBadge').textContent = '连接失败';
    $('aicsHint').textContent = `连接失败：${err.message}`;
    toast(err.message, true);
  }
}

async function pushAics() {
  const sessionIds = Array.from(state.selectedSessions);
  if (!sessionIds.length && state.currentSession) sessionIds.push(state.currentSession);
  if (!sessionIds.length) {
    toast('请先在「2. 会话筛选与预览」勾选要推送的会话', true);
    return;
  }
  try {
    const payload = await api('/api/aics/push', {
      method: 'POST',
      body: JSON.stringify(Object.assign(aicsBody(), { session_ids: sessionIds })),
    });
    const list = payload.sessions || [];
    const totalInserted = list.reduce((acc, s) => acc + Number(s.inserted_messages || 0), 0);
    const totalPairs = list.reduce((acc, s) => acc + Number(s.extracted_style_pairs || 0), 0);
    $('aicsBadge').className = 'badge is-ok';
    $('aicsBadge').textContent = '已推送';
    $('aicsHint').textContent = `推送完成：${list.length} 个会话，入库消息 ${totalInserted} 条、话术对 ${totalPairs} 对。`;
    toast(`推送完成（入库 ${totalInserted} 条消息）`);
  } catch (err) {
    $('aicsBadge').className = 'badge is-bad';
    $('aicsBadge').textContent = '推送失败';
    $('aicsHint').textContent = `推送失败：${err.message}`;
    toast(err.message, true);
  }
}

// ---------------------------------------------------------------- 事件绑定

function bind() {
  document.querySelectorAll('.nav-item').forEach((btn) => {
    btn.addEventListener('click', () => switchView(btn.dataset.view));
  });
  document.querySelectorAll('#previewTabs .tab').forEach((tab) => {
    tab.addEventListener('click', () => {
      state.previewTab = tab.dataset.tab;
      document.querySelectorAll('#previewTabs .tab').forEach((node) => {
        node.classList.toggle('is-active', node === tab);
      });
      renderPreview();
    });
  });

  $('btnRefreshAll').addEventListener('click', refreshAll);
  $('btnDiscover').addEventListener('click', discover);
  $('btnExtractKey').addEventListener('click', extractKey);
  $('btnSaveKey').addEventListener('click', saveManualKey);
  $('btnPickSource').addEventListener('click', () => pickDirectory('decryptSource'));
  $('btnPickOutput').addEventListener('click', () => pickDirectory('decryptOutput'));
  $('btnPickExportDir').addEventListener('click', () => pickDirectory('exportDir'));
  $('btnDecryptRun').addEventListener('click', runDecrypt);
  $('btnGoSessions').addEventListener('click', () => {
    switchView('sessions');
    loadSessions();
  });
  $('btnLoadSessions').addEventListener('click', () => loadSessions(false));
  $('btnSelectAllSessions').addEventListener('click', () => {
    state.sessions.forEach((s) => {
      const sid = sessionKey(s);
      if (sid) state.selectedSessions.add(sid);
    });
    renderSessions(state.sessions);
  });
  $('btnClearSessions').addEventListener('click', () => {
    state.selectedSessions.clear();
    renderSessions(state.sessions);
  });
  $('sessionSearch').addEventListener('keydown', (event) => {
    if (event.key === 'Enter') loadSessions(false);
  });
  $('btnStartExport').addEventListener('click', startExport);
  $('btnCancelExport').addEventListener('click', cancelExport);
  $('btnOpenExportDir').addEventListener('click', openExportDir);
  $('btnClearCursors').addEventListener('click', clearCursors);
  $('btnAicsSave').addEventListener('click', () => saveAicsConfig(false).catch((err) => toast(err.message, true)));
  $('btnAicsTest').addEventListener('click', testAics);
  $('btnAicsPush').addEventListener('click', pushAics);
}

async function refreshAll() {
  await refreshHealth();
  await loadConfig();
  await discover();
  await loadHistory();
}

bind();
refreshAll().catch((err) => toast(err.message, true));

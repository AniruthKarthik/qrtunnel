function escapeHtml(str) {
    if (!str) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

let activeTab = "send";
function switchMainTab(tab) {
    if (tab !== 'send' && tab !== 'receive' && tab !== 'history') {
        tab = 'send';
    }
    activeTab = tab;
    const isSend = tab === 'send';
    const isRec = tab === 'receive';
    const isHist = tab === 'history';

    document.getElementById('tab-btn-send').classList.toggle('active', isSend);
    document.getElementById('tab-btn-receive').classList.toggle('active', isRec);
    document.getElementById('tab-btn-history').classList.toggle('active', isHist);

    document.getElementById('panel-send').classList.toggle('active', isSend);
    document.getElementById('panel-receive').classList.toggle('active', isRec);
    document.getElementById('panel-history').classList.toggle('active', isHist);

    for (const button of document.querySelectorAll('[role="tab"]')) {
        const selected = button.id === 'tab-btn-' + tab;
        button.setAttribute('aria-selected', String(selected));
        button.tabIndex = selected ? 0 : -1;
    }
    window.location.hash = '#' + tab;

    if (isHist) {
        loadHistoryData();
    }
}

const dashboardTabs = [...document.querySelectorAll('[role="tab"]')];
dashboardTabs.forEach((button, index) => {
    button.addEventListener('keydown', event => {
        const count = dashboardTabs.length;
        const indices = {ArrowLeft: (index + count - 1) % count, ArrowRight: (index + 1) % count,
            Home: 0, End: count - 1};
        if (!(event.key in indices)) return;
        event.preventDefault();
        const next = dashboardTabs[indices[event.key]];
        switchMainTab(next.id.replace('tab-btn-', ''));
        next.focus();
    });
});

function setPinDigits(pinStr, prefix) {
    const s = String(pinStr || '----').padEnd(4, '-');
    for (let i = 0; i < 4; i++) {
        const el = document.getElementById(prefix + '-d-' + i);
        if (el) el.textContent = s[i] || '-';
    }
}

let selectedFiles = [];
const fileInput = document.getElementById('file-input');
const dropArea = document.getElementById('drop-area');
const dropText = document.getElementById('drop-text');
const previewArea = document.getElementById('file-preview-area');
const listPreview = document.getElementById('file-list-preview');
const fileSummary = document.getElementById('file-summary');
const fileCountBadge = document.getElementById('file-count-badge');
const submitBtn = document.getElementById('submit-btn');
const clearBtn = document.getElementById('clear-btn');

const selectionView = document.getElementById('selection-view');
const activeFilesView = document.getElementById('active-files-view');
const qrWrapper = document.getElementById('qr-wrapper');
const pinVal = document.getElementById('pin-val');
const targetUrlText = document.getElementById('target-url-text');
const copyBtn = document.getElementById('copy-btn');
const activeFileCountBadge = document.getElementById('active-file-count-badge');
const activeFileList = document.getElementById('active-file-list');
const activeActions = document.getElementById('active-actions');

const progressContainer = document.getElementById('progress-container');
const progressSpinner = document.getElementById('progress-spinner');
const progressStatusText = document.getElementById('progress-status-text');
const progressBar = document.getElementById('progress-bar');
const progressPct = document.getElementById('progress-pct');
const progressSpeed = document.getElementById('progress-speed');
const progressStats = document.getElementById('progress-stats');
const progressEta = document.getElementById('progress-eta');
const stopBtn = document.getElementById('stop-btn');

function formatDuration(sec) {
    if (!sec || !isFinite(sec) || sec <= 0) return '--:--';
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return (m < 10 ? '0' : '') + m + ':' + (s < 10 ? '0' : '') + s;
}

function updateFileList() {
    listPreview.innerHTML = '';
    if (selectedFiles.length > 0) {
        let total = 0;
        selectedFiles.forEach((file, idx) => {
            total += file.size;
            const li = document.createElement('li');
            li.innerHTML = `
              <div class="manifest-item-left">
                @@ICON_FILE@@
                <span class="manifest-name mono" title="${escapeHtml(file.name)}">${escapeHtml(file.name)}</span>
              </div>
              <div class="manifest-meta">
                <span class="manifest-size mono">${formatBytes(file.size)}</span>
                <button type="button" class="remove-btn" data-idx="${idx}" title="Remove file">✕</button>
              </div>`;
            listPreview.appendChild(li);
        });
        fileCountBadge.textContent = selectedFiles.length;
        fileSummary.textContent = `${selectedFiles.length} ${selectedFiles.length === 1 ? 'FILE' : 'FILES'} (${formatBytes(total)})`;
        submitBtn.textContent = `SHARE ${selectedFiles.length} ${selectedFiles.length === 1 ? 'FILE' : 'FILES'}`;
        submitBtn.classList.add('enabled');
        previewArea.style.display = 'block';
        dropText.textContent = 'ADD MORE FILES';
    } else {
        fileCountBadge.textContent = '0';
        previewArea.style.display = 'none';
        submitBtn.textContent = 'SHARE FILES';
        submitBtn.classList.remove('enabled');
        dropText.textContent = 'CLICK OR DRAG FILES HERE';
    }
}

fileInput.addEventListener('change', () => {
    selectedFiles = selectedFiles.concat(Array.from(fileInput.files));
    fileInput.value = '';
    updateFileList();
});

listPreview.addEventListener('click', (e) => {
    if (e.target.classList.contains('remove-btn')) {
        const idx = parseInt(e.target.getAttribute('data-idx'), 10);
        selectedFiles.splice(idx, 1);
        updateFileList();
    }
});

clearBtn.addEventListener('click', () => {
    selectedFiles = [];
    updateFileList();
});

['dragenter', 'dragover'].forEach(n => dropArea.addEventListener(n, (e) => {
    e.preventDefault();
    dropArea.classList.add('dragover');
}));
['dragleave', 'drop'].forEach(n => dropArea.addEventListener(n, (e) => {
    e.preventDefault();
    dropArea.classList.remove('dragover');
}));
dropArea.addEventListener('drop', (event) => {
    selectedFiles = selectedFiles.concat(Array.from(event.dataTransfer.files));
    updateFileList();
});

const portInput = document.getElementById('port-input');
const applyPortBtn = document.getElementById('apply-port-btn');
const portFeedback = document.getElementById('port-feedback');
const lanSwitchNotice = document.getElementById('lan-switch-notice');
const lanModeNotice = document.getElementById('lan-mode-notice');

if (applyPortBtn && portInput) {
    applyPortBtn.addEventListener('click', () => {
        const newPort = parseInt(portInput.value, 10);
        if (!newPort || newPort < 1 || newPort > 65535) {
            portFeedback.style.display = 'block';
            portFeedback.style.background = 'var(--bh-red-subtle)';
            portFeedback.style.color = 'var(--bh-red)';
            portFeedback.textContent = 'Please enter a valid port number (1–65535).';
            return;
        }
        applyPortBtn.textContent = '...';
        applyPortBtn.style.pointerEvents = 'none';

        fetch('/api/sender/port', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ port: newPort })
        })
        .then(r => r.json())
        .then(data => {
            applyPortBtn.textContent = 'SET';
            applyPortBtn.style.pointerEvents = 'auto';
            if (data.success) {
                portFeedback.style.display = 'block';
                portFeedback.style.background = 'var(--bh-green-subtle)';
                portFeedback.style.color = 'var(--bh-green)';
                portFeedback.textContent = `✓ Port set to ${data.port}`;
                if (recPortInput) recPortInput.value = data.port;
                if (portInput) portInput.value = data.port;
                currentRecPort = data.port;
                if (typeof initialState !== 'undefined' && initialState) initialState.port = data.port;
                setTimeout(() => { portFeedback.style.display = 'none'; }, 3500);
            } else {
                portFeedback.style.display = 'block';
                portFeedback.style.background = 'var(--bh-red-subtle)';
                portFeedback.style.color = 'var(--bh-red)';
                portFeedback.textContent = data.error || 'Failed to update port.';
            }
        })
        .catch(() => {
            applyPortBtn.textContent = 'SET';
            applyPortBtn.style.pointerEvents = 'auto';
            portFeedback.style.display = 'block';
            portFeedback.style.background = 'var(--bh-red-subtle)';
            portFeedback.style.color = 'var(--bh-red)';
            portFeedback.textContent = 'Error contacting server to update port.';
        });
    });

    portInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            applyPortBtn.click();
        }
    });
}

document.querySelectorAll('input[name="mode"]').forEach(radio => {
    radio.addEventListener('change', () => {
        document.querySelectorAll('.mode-tile').forEach(l => {
            if (l.tagName.toLowerCase() === 'label') l.classList.remove('selected');
        });
        radio.closest('label').classList.add('selected');
        if (radio.value === 'LAN') {
            const hasLan = initialState.lan_ip && initialState.lan_ip !== '127.0.0.1' && initialState.lan_ip !== 'localhost' && initialState.lan_ip !== 'None';
            if (!hasLan) {
                if (lanModeNotice) {
                    lanModeNotice.style.display = 'block';
                    lanModeNotice.textContent = 'No LAN address available. Select a public mode to share over the internet.';
                }
            } else if (lanModeNotice) {
                lanModeNotice.style.display = 'none';
            }
        } else if (lanModeNotice) {
            lanModeNotice.style.display = 'none';
        }
    });
});

submitBtn.addEventListener('click', () => {
    if (!selectedFiles.length || submitBtn.disabled) return;
    submitBtn.disabled = true;
    submitBtn.classList.remove('enabled');
    submitBtn.textContent = 'PREPARING DISPATCH...';

    const selectedMode = document.querySelector('input[name="mode"]:checked').value;
    const chosenPort = (portInput && parseInt(portInput.value, 10)) || (initialState && initialState.port) || 6969;
    const formData = new FormData();
    selectedFiles.forEach(f => formData.append('file', f));

    const xhr = new XMLHttpRequest();
    xhr.open('POST', `/api/sender/share?mode=${encodeURIComponent(selectedMode)}&port=${chosenPort}`, true);

    function shareFailed(message) {
        submitBtn.disabled = false;
        updateFileList();
        alert(message);
    }
    xhr.onload = () => {
        let response;
        try { response = JSON.parse(xhr.responseText); } catch (err) {}
        if (xhr.status === 200 && response && response.success) {
            switchToActiveView(response);
        } else {
            shareFailed('Failed to start sharing: ' + (response?.error || 'Try again.'));
        }
    };
    xhr.onerror = () => shareFailed('Network error while starting transfer. Try again.');
    xhr.onabort = () => shareFailed('Share cancelled. Try again.');
    xhr.send(formData);
});

function switchToActiveView(data) {
    selectionView.style.display = 'none';
    activeFilesView.style.display = 'block';
    activeActions.style.display = 'block';
    progressContainer.style.display = 'block';

    document.getElementById('page-title').textContent = data.is_send !== false ? 'SHARING FILES' : 'RECEIVING FILES';
    document.getElementById('page-subtitle').textContent = data.is_send !== false ? 'Scan QR code with phone camera to download' : 'Scan to send files';

    if (data.qr_svg) {
        qrWrapper.innerHTML = data.qr_svg;
    }
    pinVal.textContent = data.pin || '----';
    setPinDigits(data.pin, 'send');
    targetUrlText.textContent = data.target_url || '';

    if (data.notice && lanSwitchNotice) {
        lanSwitchNotice.textContent = data.notice;
        lanSwitchNotice.style.display = 'block';
    } else if (lanSwitchNotice) {
        lanSwitchNotice.style.display = 'none';
    }

    if (data.mode_name) {
        const metaMode = document.getElementById('active-meta-mode');
        if (metaMode) metaMode.textContent = data.mode_name;
    }
    if (data.port) {
        const metaPort = document.getElementById('active-meta-port');
        if (metaPort) metaPort.textContent = data.port;
    }

    activeFileList.innerHTML = '';
    const files = data.files || [];
    activeFileCountBadge.textContent = files.length;
    files.forEach(f => {
        const li = document.createElement('li');
        li.innerHTML = `
          <div class="manifest-item-left">
            @@ICON_FILE@@
            <span class="manifest-name mono" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</span>
          </div>
          <div class="manifest-meta">
            <span class="manifest-size mono">${formatBytes(f.size)}</span>
          </div>`;
        activeFileList.appendChild(li);
    });

    progressStatusText.textContent = 'Waiting for recipient to connect...';
}

copyBtn.addEventListener('click', () => {
    const url = targetUrlText.textContent;
    if (navigator.clipboard) {
        navigator.clipboard.writeText(url).then(() => {
            copyBtn.textContent = 'COPIED!';
            setTimeout(() => copyBtn.textContent = 'COPY LINK', 1500);
        });
    }
});

/* ── RECEIVER VIEW LOGIC ── */
let currentRecMode = "LAN";
let currentRecPort = (typeof __INITIAL_STATE__ !== 'undefined' && __INITIAL_STATE__ && __INITIAL_STATE__.port) || 6969;
let currentRecUrl = "";

const recQrWrapper = document.getElementById('rec-qr-wrapper');
const pinDisplay = document.getElementById('pin-display');
const recTargetUrlText = document.getElementById('rec-target-url-text');
const recCopyBtn = document.getElementById('rec-copy-btn');
const recPortInput = document.getElementById('rec-port-input');
const portApplyBtn = document.getElementById('port-apply-btn');
const recNoticeBox = document.getElementById('rec-notice-box');
const recLoadingSpinner = document.getElementById('rec-loading-spinner');
const recLoadingText = document.getElementById('rec-loading-text');
const receivedList = document.getElementById('received-list');
const emptyState = document.getElementById('empty-state');
const recProgressCard = document.getElementById('rec-progress-card');
const recProgressBarFill = document.getElementById('rec-progress-bar-fill');
const recProgressPct = document.getElementById('rec-progress-pct');
const recProgressLabel = document.getElementById('rec-progress-label');
const closeSessionBtn = document.getElementById('close-session-btn');

function updateRecUi(data) {
    if (!data) return;
    if (data.mode_name) {
        currentRecMode = data.mode_name;
        document.querySelectorAll('.mode-tile').forEach(btn => {
            if (btn.hasAttribute('data-mode')) {
                btn.classList.toggle('active', btn.getAttribute('data-mode') === data.mode_name);
            }
        });
    }
    if (data.port) {
        currentRecPort = data.port;
        if (recPortInput) recPortInput.value = data.port;
        if (portInput) portInput.value = data.port;
    }
    if (data.pin) {
        pinDisplay.textContent = data.pin;
        setPinDigits(data.pin, 'rec');
    }
    if (data.target_url) {
        currentRecUrl = data.target_url;
        recTargetUrlText.textContent = data.target_url;
    }
    if (data.qr_svg) {
        recQrWrapper.innerHTML = data.qr_svg;
    }
    if (data.notice) {
        recNoticeBox.textContent = data.notice;
        recNoticeBox.style.display = 'block';
    } else {
        recNoticeBox.style.display = 'none';
    }
    if (data.received_files && Array.isArray(data.received_files)) {
        renderReceivedFiles(data.received_files);
    }
}

function renderReceivedFiles(files) {
    receivedList.innerHTML = '';
    if (files.length === 0) {
        emptyState.style.display = 'flex';
    } else {
        emptyState.style.display = 'none';
        files.forEach(f => {
            const li = document.createElement('li');
            li.innerHTML = `
              <div class="manifest-item-left">
                @@ICON_CHECK@@
                <span class="manifest-name mono" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</span>
              </div>
              <div class="manifest-meta">
                <span class="manifest-size mono">${formatBytes(f.size)}</span>
              </div>`;
            receivedList.appendChild(li);
        });
    }
}

function addReceivedFile(f) {
    emptyState.style.display = 'none';
    const li = document.createElement('li');
    li.innerHTML = `
      <div class="manifest-item-left">
        @@ICON_CHECK@@
        <span class="manifest-name mono" title="${escapeHtml(f.name)}">${escapeHtml(f.name)}</span>
      </div>
      <div class="manifest-meta">
        <span class="manifest-size mono">${formatBytes(f.size)}</span>
      </div>`;
    receivedList.prepend(li);
}

function switchRecMode(newMode, portVal) {
    recLoadingText.textContent = `CONNECTING ${newMode}...`;
    recLoadingSpinner.style.display = 'flex';
    const port = portVal || currentRecPort;

    requestJson(`/api/receiver/mode?mode=${encodeURIComponent(newMode)}&port=${port}`, { method: 'POST' })
        .then(data => {
            if (data.success) {
                updateRecUi(data);
            } else {
                alert('Could not switch mode: ' + (data.error || 'Unknown error'));
            }
        })
        .catch(error => {
            recNoticeBox.textContent = error.message;
            recNoticeBox.style.display = 'block';
        })
        .finally(() => {
            recLoadingSpinner.style.display = 'none';
        });
}

document.querySelectorAll('.mode-tile').forEach(btn => {
    if (btn.hasAttribute('data-mode')) {
        btn.addEventListener('click', () => {
            const mode = btn.getAttribute('data-mode');
            switchRecMode(mode, currentRecPort);
        });
    }
});

if (portApplyBtn && recPortInput) {
    portApplyBtn.addEventListener('click', () => {
        const val = parseInt(recPortInput.value, 10);
        if (!val || val < 1 || val > 65535) {
            alert('Please enter a valid port between 1 and 65535');
            return;
        }
        switchRecMode(currentRecMode, val);
    });
    recPortInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            portApplyBtn.click();
        }
    });
}

recCopyBtn.addEventListener('click', () => {
    if (!currentRecUrl) return;
    if (navigator.clipboard) {
        navigator.clipboard.writeText(currentRecUrl).then(() => {
            recCopyBtn.textContent = 'COPIED!';
            setTimeout(() => { recCopyBtn.textContent = 'COPY LINK'; }, 1500);
        });
    }
});

let sessionEnded = false;

function showSessionEnded() {
    if (sessionEnded) return;
    sessionEnded = true;
    clearInterval(heartbeatTimer);
    evtSource.close();
    document.body.innerHTML = `
      <div class="app-frame" style="max-width:480px;margin:40px auto;text-align:center;padding:48px 32px;">
        <div class="brand-emblem-box" style="margin:0 auto 16px;">
          @@ICON_STOP@@
        </div>
        <div class="micro-label" style="margin-bottom:6px;">SESSION COMPLETED</div>
        <h1 style="font-size:22px;font-weight:800;color:var(--bh-ink);margin-bottom:8px;">Session Ended</h1>
        <p class="subtitle" style="margin-bottom:24px;">qrtunnel has stopped. You can safely close this window.</p>
        <div class="app-footer mono" style="justify-content:center;">QRTUNNEL TERMINATED</div>
      </div>`;
}

async function stopSession(path) {
    const status = document.getElementById('stop-status');
    stopBtn.disabled = closeSessionBtn.disabled = true;
    status.hidden = true;
    try {
        const response = await fetch(path, { method: 'POST' });
        if (!response.ok) throw new Error('Stop request failed');
        showSessionEnded();
    } catch (err) {
        if (sessionEnded) return;
        status.textContent = 'Could not stop the session. Try again.';
        status.hidden = false;
        stopBtn.disabled = closeSessionBtn.disabled = false;
    }
}

stopBtn.addEventListener('click', () => stopSession('/api/sender/stop'));
closeSessionBtn.addEventListener('click', () => stopSession('/api/sender/close'));

const heartbeatTimer = setInterval(() => {
    fetch('/api/sender/heartbeat', { method: 'POST', keepalive: true }).catch(() => {});
}, 1500);

/* History Loader */
let currentHistoryData = [];
let historyCursor = null;
let historyLoad = 0;
const historyMore = document.getElementById('history-more');

async function loadHistoryData(older = false) {
    const request = ++historyLoad;
    const path = older && historyCursor ? '/api/history?before=' + historyCursor : '/api/history';
    historyMore.disabled = true;
    try {
        const data = await requestJson(path);
        if (request !== historyLoad) return;
        const entries = data.history || [];
        currentHistoryData = older ? entries.concat(currentHistoryData) : entries;
        historyCursor = data.next_before;
        historyMore.hidden = !historyCursor;
        const filter = document.querySelector('.filter-btn.active[data-filter]')?.dataset.filter || 'all';
        filterHistory(filter);
    } catch (err) {
        if (request === historyLoad) {
            document.getElementById('history-tbody').innerHTML =
                '<tr><td colspan="6" style="text-align:center;">Failed to retrieve history logs.</td></tr>';
        }
    } finally {
        if (request === historyLoad) historyMore.disabled = false;
    }
}

historyMore.addEventListener('click', () => loadHistoryData(true));

function renderHistoryRows(entries) {
    const tbody = document.getElementById('history-tbody');
    tbody.innerHTML = '';
    if (!entries.length) {
        tbody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:28px;color:var(--bh-ink-muted);">No recorded transfers found.</td></tr>';
        return;
    }
    entries.slice().reverse().forEach(item => {
        const tr = document.createElement('tr');
        const isSend = (item.direction || '').toLowerCase() === 'send';
        const dirBadge = isSend ? '<span class="dir-badge send">SENT</span>' : '<span class="dir-badge receive">RECEIVED</span>';
        const ts = item.timestamp ? item.timestamp.replace('T', ' ').substring(0, 19) : '-';
        tr.innerHTML = `
            <td class="mono" style="color:var(--bh-ink-muted);font-size:11px;">${escapeHtml(ts)}</td>
            <td>${dirBadge}</td>
            <td class="mono" style="font-weight:600;">${escapeHtml(item.filename || '-')}</td>
            <td class="mono">${formatBytes(item.size || 0)}</td>
            <td class="mono" style="color:var(--bh-ink-secondary);">${escapeHtml(item.client_ip || '-')}</td>
            <td class="mono" title="${escapeHtml(item.sha256 || '')}">${escapeHtml(item.sha256?.slice(0, 12) || '-')}</td>
        `;
        tbody.appendChild(tr);
    });
}

function filterHistory(filter) {
    document.querySelectorAll('.filter-btn').forEach(b => {
        b.classList.toggle('active', b.getAttribute('data-filter') === filter);
    });
    if (filter === 'all') {
        renderHistoryRows(currentHistoryData);
    } else {
        const filtered = currentHistoryData.filter(i => (i.direction || '').toLowerCase() === filter);
        renderHistoryRows(filtered);
    }
}

function clearHistoryLogs() {
    if (!confirm('Clear all transfer history logs?')) return;
    requestJson('/api/history/clear', { method: 'POST' })
        .then(data => {
            if (data.success) {
                historyLoad++;
                currentHistoryData = [];
                historyCursor = null;
                historyMore.hidden = true;
                historyMore.disabled = false;
                renderHistoryRows([]);
            }
        })
        .catch(() => {
            alert('Failed to clear history logs.');
        });
}

// Initialize with current server state
const initialState = __INITIAL_STATE__;
const initialPort = (initialState && initialState.port) || "__PORT_VAL__";
if (portInput && !portInput.value) portInput.value = initialPort;
if (recPortInput && !recPortInput.value) recPortInput.value = initialPort;

if (initialState) {
    if (initialState.is_active && initialState.is_send !== false) {
        switchToActiveView(initialState);
    }
    if (initialState.is_send === false) {
        updateRecUi(initialState);
    } else if (initialState.rec_initial) {
        updateRecUi(initialState.rec_initial);
    }
}

const requestedTab = "__DEFAULT_TAB__";
const hash = window.location.hash.toLowerCase();
if (hash === '#receive' || requestedTab === 'receive') {
    switchMainTab('receive');
} else if (hash === '#history') {
    switchMainTab('history');
} else {
    switchMainTab('send');
}

const evtSource = new EventSource('/api/sender/events');

evtSource.addEventListener('state', (e) => {
    try {
        const state = JSON.parse(e.data);
        if (state.closed) { showSessionEnded(); return; }
        if (state.is_send !== false && state.is_active) {
            switchToActiveView(state);
        } else if (state.is_send === false) {
            updateRecUi(state);
        }
        const latest = Object.values(state.transfers || {});
        for (const direction of ["send", "receive"]) {
            const progress = latest.filter(item => item.direction === direction).pop();
            if (progress) renderProgress(progress);
        }
    } catch (err) {}
});

function renderProgress(data) {
    const pct = data.pct || 0;
    const speed = data.speed || 0;
    const total = data.total || 0;
    const trans = data.transferred || 0;

    if (data.direction === 'receive') {
        recProgressCard.style.display = 'block';
        recProgressLabel.textContent = data.status === 'ended' ? 'Upload ended' : data.label || 'Uploading';
        recProgressPct.textContent = pct + '%';
        recProgressBarFill.style.width = pct + '%';
        return;
    }

    progressBar.style.width = pct + '%';
    progressPct.textContent = pct + '%';
    progressSpeed.textContent = formatBytes(speed) + '/s';
    progressStats.textContent = `${formatBytes(trans)} / ${formatBytes(total)}`;
    progressEta.textContent = speed > 0 && total > trans
        ? formatDuration((total - trans) / speed)
        : (pct >= 100 ? '00:00' : '--:--');

    const running = data.status === 'transferring';
    progressSpinner.style.display = running ? 'inline-block' : 'none';
    progressBar.style.background = data.status === 'completed' ? 'var(--bh-green)' : 'var(--bh-blue)';
    if (data.status === 'completed') {
        progressStatusText.textContent = '✓ Transfer Complete!';
    } else if (running) {
        progressStatusText.textContent = data.label || 'Transferring';
    } else {
        progressStatusText.textContent = 'Transfer ended';
    }
}

evtSource.addEventListener('progress', (e) => {
    try { renderProgress(JSON.parse(e.data)); } catch (err) {}
});

evtSource.addEventListener('received', (e) => {
    try {
        const data = JSON.parse(e.data);
        addReceivedFile(data);
    } catch (err) {}
});

evtSource.addEventListener('close', () => {
    showSessionEnded();
});

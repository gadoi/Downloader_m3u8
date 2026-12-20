// UI Elements
const tabs = document.querySelectorAll('.tab-btn');
const panels = document.querySelectorAll('.tab-panel');
const pageUrlInput = document.getElementById('pageUrl');
const m3u8UrlInput = document.getElementById('m3u8Url');
const extractBtn = document.getElementById('extractBtn');
const probeBtn = document.getElementById('probeBtn');
const probeInfoCard = document.getElementById('probeInfoCard');
const qualitySection = document.getElementById('qualitySection');
const qualityContainer = document.getElementById('qualityContainer');

const outputPathInput = document.getElementById('outputPath');
const threadsInput = document.getElementById('threads');
const advancedToggleBtn = document.getElementById('advancedToggleBtn');
const advancedContent = document.getElementById('advancedContent');
const customHeadersInput = document.getElementById('customHeaders');
const cookiesInput = document.getElementById('cookies');
const refererInput = document.getElementById('referer');
const convertToMp4Checkbox = document.getElementById('convertToMp4');
const resumeDownloadCheckbox = document.getElementById('resumeDownload');
const ffmpegStatus = document.getElementById('ffmpegStatus');

const addToQueueBtn = document.getElementById('addToQueueBtn');
const startBtn = document.getElementById('startBtn');
const cancelBtn = document.getElementById('cancelBtn');
const progressSection = document.getElementById('progressSection');
const statusBadge = document.getElementById('statusBadge');
const segmentsCount = document.getElementById('segmentsCount');
const downloadSpeed = document.getElementById('downloadSpeed');
const timeRemaining = document.getElementById('timeRemaining');
const fileOutputPath = document.getElementById('fileOutputPath');
const currentJobName = document.getElementById('currentJobName');
const progressBar = document.getElementById('progressBar');
const progressPercent = document.getElementById('progressPercent');

const queueList = document.getElementById('queueList');
const consoleOutput = document.getElementById('consoleOutput');
const clearLogsBtn = document.getElementById('clearLogsBtn');

let progressInterval = null;
let queueInterval = null;
let lastLogLength = 0;
let currentSelectedM3u8Url = ''; // Used to track the URL after quality selection

// Setup on load
document.addEventListener('DOMContentLoaded', () => {
    outputPathInput.value = 'C:\\Users\\gd\\Downloads\\video';
    checkFFmpeg();
    checkStatus();
    fetchQueue();
    // Start polling queue
    queueInterval = setInterval(fetchQueue, 2000);
});

// Helper: Add message to console log
function appendLog(message, type = 'normal') {
    const line = document.createElement('div');
    line.className = `console-line ${type === 'error' ? 'error-msg' : type === 'system' ? 'system-msg' : type === 'warning' ? 'warning-msg' : ''}`;
    line.textContent = message;
    consoleOutput.appendChild(line);
    consoleOutput.scrollTop = consoleOutput.scrollHeight;
}

// Clear Console logs
clearLogsBtn.addEventListener('click', () => {
    consoleOutput.innerHTML = '';
    appendLog('[Hệ thống] Đã xóa nhật ký.', 'system');
});

// Tab switching logic
tabs.forEach(tab => {
    tab.addEventListener('click', () => {
        tabs.forEach(t => t.classList.remove('active'));
        panels.forEach(p => p.classList.remove('active'));
        
        tab.classList.add('active');
        const target = tab.getAttribute('data-target');
        document.getElementById(target).classList.add('active');
    });
});

// Advanced Options Toggle
advancedToggleBtn.addEventListener('click', () => {
    advancedToggleBtn.classList.toggle('open');
    advancedContent.classList.toggle('open');
});

// Check FFmpeg
async function checkFFmpeg() {
    try {
        const res = await fetch('/api/check_ffmpeg');
        const data = await res.json();
        if (data.available) {
            ffmpegStatus.textContent = 'Sẵn sàng';
            ffmpegStatus.className = 'badge completed ml-2';
            convertToMp4Checkbox.disabled = false;
        } else {
            ffmpegStatus.textContent = 'Không tìm thấy';
            ffmpegStatus.className = 'badge failed ml-2';
            convertToMp4Checkbox.checked = false;
            convertToMp4Checkbox.disabled = true;
            appendLog('[Cảnh báo] Không tìm thấy FFmpeg. Chức năng chuyển đổi MP4 đã bị tắt.', 'warning');
        }
    } catch (e) {
        ffmpegStatus.textContent = 'Lỗi kiểm tra';
        ffmpegStatus.className = 'badge error ml-2';
    }
}

// Extract M3U8 from Page
let extractedUseYtdlp = false;
let extractedYtdlpUrl = '';
let extractedYtdlpFormat = '';

function sanitizeFilename(name) {
    return name
        .replace(/[<>:"/\\|?*]+/g, '')
        .replace(/\s+/g, ' ')
        .trim()
        .slice(0, 120);
}

extractBtn.addEventListener('click', async () => {
    const url = pageUrlInput.value.trim();
    if (!url) return alert('Vui lòng nhập URL trang phim!');
    
    extractBtn.disabled = true;
    extractBtn.textContent = 'Đang trích xuất...';
    appendLog(`[Hệ thống] Đang trích xuất video từ ${url}...`, 'system');
    
    // Reset yt-dlp state
    extractedUseYtdlp = false;
    extractedYtdlpUrl = '';
    extractedYtdlpFormat = '';
    
    try {
        const res = await fetch('/api/extract', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url })
        });
        const data = await res.json();
        
        if (data.success) {
            appendLog(`[Thành công] Trích xuất thành công bằng phương thức: ${data.method_used}`, 'system');
            if (data.title) {
                appendLog(`[Hệ thống] Tiêu đề video: ${data.title}`, 'system');
                const currentOut = outputPathInput.value.trim();
                if (!currentOut || currentOut === 'C:\\Users\\gd\\Downloads\\video') {
                    const safeTitle = sanitizeFilename(data.title);
                    if (safeTitle) {
                        outputPathInput.value = `C:\\Users\\gd\\Downloads\\${safeTitle}.mp4`;
                    }
                }
            }
            m3u8UrlInput.value = data.m3u8_url;
            currentSelectedM3u8Url = data.m3u8_url;
            
            if (data.referer) refererInput.value = data.referer;
            if (data.extra_headers && Object.keys(data.extra_headers).length > 0) {
                try { customHeadersInput.value = JSON.stringify(data.extra_headers, null, 2); } catch (e) {}
            }
            
            // Check if yt-dlp download is needed
            if (data.use_ytdlp) {
                extractedUseYtdlp = true;
                extractedYtdlpUrl = data.ytdlp_url || url;
                if (data.method_used === 'bilibili_ytdlp') {
                    appendLog(`[Hệ thống] Video BiliBili (DASH) — sẽ tải & ghép hình + tiếng MP4 bằng yt-dlp + FFmpeg`, 'system');
                } else {
                    appendLog(`[Hệ thống] ⚠ Video sẽ được tải bằng yt-dlp`, 'system');
                }
                appendLog(`[Hệ thống] Bấm "Tải ngay" để bắt đầu download qua yt-dlp`, 'system');
            }
            
            if (data.is_custom_encrypted) {
                appendLog(`[Cảnh báo] M3U8 dùng AES-GCM inline — không tương thích HLS downloader`, 'system');
            }
            
            // Switch to Direct tab
            tabs[1].click();
            
            // Show qualities if available
            renderQualities(data.qualities);
        } else {
            appendLog(`[Lỗi] Không thể trích xuất: ${data.error}`, 'error');
            alert('Trích xuất thất bại: ' + data.error);
        }
    } catch (e) {
        appendLog(`[Lỗi] Kết nối thất bại: ${e.message}`, 'error');
    } finally {
        extractBtn.disabled = false;
        extractBtn.textContent = 'Trích xuất Video';
    }
});

// Probe Direct URL
probeBtn.addEventListener('click', async () => {
    const url = m3u8UrlInput.value.trim();
    if (!url) return alert('Vui lòng nhập URL M3U8!');
    
    probeBtn.disabled = true;
    probeBtn.textContent = 'Đang phân tích...';
    appendLog(`[Hệ thống] Đang phân tích ${url}...`, 'system');
    
    let headers = {};
    try { if (customHeadersInput.value) headers = JSON.parse(customHeadersInput.value); } catch(e){}
    
    try {
        const res = await fetch('/api/probe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ url, headers })
        });
        const data = await res.json();
        
        if (data.success) {
            appendLog(`[Thành công] Phân tích hoàn tất.`, 'system');
            currentSelectedM3u8Url = url; // Base url unless changed by quality selector
            
            // Update Info Card
            document.getElementById('infoType').textContent = data.type || 'Không xác định';
            document.getElementById('infoSegments').textContent = data.segment_count || 'Không rõ';
            
            const duration = data.estimated_duration ? Math.round(data.estimated_duration/60) + ' phút' : 'Không rõ';
            document.getElementById('infoDuration').textContent = duration;
            
            const encrypt = data.has_encryption ? (data.encryption_method || 'Có') : 'Không';
            document.getElementById('infoEncryption').textContent = encrypt;
            
            probeInfoCard.classList.remove('hidden');
            renderQualities(data.qualities);
        } else {
            appendLog(`[Lỗi] Phân tích thất bại: ${data.error}`, 'error');
        }
    } catch (e) {
        appendLog(`[Lỗi] Phân tích thất bại: ${e.message}`, 'error');
    } finally {
        probeBtn.disabled = false;
        probeBtn.textContent = 'Phân tích URL';
    }
});

// Render Qualities
function renderQualities(qualities) {
    if (!qualities || qualities.length === 0) {
        qualitySection.classList.add('hidden');
        return;
    }
    
    qualitySection.classList.remove('hidden');
    qualityContainer.innerHTML = '';
    
    // Sort descending by bandwidth or resolution height
    qualities.sort((a, b) => (b.bandwidth || 0) - (a.bandwidth || 0));
    
    qualities.forEach((q, index) => {
        const pill = document.createElement('div');
        pill.className = `quality-pill ${index === 0 ? 'selected' : ''}`;
        pill.textContent = q.label || q.resolution || `${Math.round(q.bandwidth/1024)}kbps`;
        
        if (index === 0) {
            currentSelectedM3u8Url = q.url;
            if (q.format_id) extractedYtdlpFormat = q.format_id;
        }
        
        pill.addEventListener('click', () => {
            document.querySelectorAll('.quality-pill').forEach(p => p.classList.remove('selected'));
            pill.classList.add('selected');
            currentSelectedM3u8Url = q.url;
            m3u8UrlInput.value = q.url;
            if (q.format_id) extractedYtdlpFormat = q.format_id;
            appendLog(`[Hệ thống] Đã chọn chất lượng: ${pill.textContent}`, 'system');
        });
        
        qualityContainer.appendChild(pill);
    });
}

// Build payload for download/queue
function getPayload() {
    let url = currentSelectedM3u8Url || m3u8UrlInput.value.trim();
    if (!url) url = m3u8UrlInput.value.trim(); // fallback
    
    const outputPath = outputPathInput.value.trim();
    const threads = parseInt(threadsInput.value) || 10;
    const convertToMp4 = convertToMp4Checkbox.checked;
    const resume = resumeDownloadCheckbox.checked;
    
    let headers = {};
    if (customHeadersInput.value.trim()) {
        try { headers = JSON.parse(customHeadersInput.value); } 
        catch (e) { alert('Headers JSON không hợp lệ!'); return null; }
    }
    
    const cookies = cookiesInput.value.trim();
    const referer = refererInput.value.trim();
    
    if (!url || !outputPath) {
        alert('Vui lòng điền URL và Đường dẫn xuất file!');
        return null;
    }
    
    return { url, outputPath, threads, headers, cookies, referer, convertToMp4, resume,
             use_ytdlp: extractedUseYtdlp, ytdlp_url: extractedYtdlpUrl, ytdlp_format: extractedYtdlpFormat };
}

// Queue Job
addToQueueBtn.addEventListener('click', async () => {
    const payload = getPayload();
    if (!payload) return;
    
    addToQueueBtn.disabled = true;
    try {
        const res = await fetch('/api/queue/add', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await res.json();
        
        if (res.ok && data.success) {
            appendLog(`[Hệ thống] Đã thêm vào hàng đợi.`, 'system');
            fetchQueue();
            checkStatus(); // Start polling if not already
        } else {
            alert(`Lỗi: ${data.error}`);
        }
    } catch(e) {
        alert(`Lỗi: ${e.message}`);
    } finally {
        addToQueueBtn.disabled = false;
    }
});

// Start Immediate Download
startBtn.addEventListener('click', async () => {
    const payload = getPayload();
    if (!payload) return;
    
    startBtn.disabled = true;
    try {
        const res = await fetch('/api/download', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await res.json();
        
        if (res.ok && data.success) {
            appendLog(`[Hệ thống] Bắt đầu tải ngay lập tức.`, 'system');
            lastLogLength = 0;
            if (!progressInterval) progressInterval = setInterval(checkStatus, 500);
            fetchQueue();
        } else {
            alert(`Lỗi: ${data.error}`);
            startBtn.disabled = false;
        }
    } catch(e) {
        alert(`Lỗi: ${e.message}`);
        startBtn.disabled = false;
    }
});

// Cancel Download
cancelBtn.addEventListener('click', async () => {
    try {
        cancelBtn.disabled = true;
        const res = await fetch('/api/cancel', { method: 'POST' });
        const data = await res.json();
        if (res.ok && data.success) {
            appendLog('[Hệ thống] Đã yêu cầu hủy...', 'warning');
        }
    } catch(e) {
        appendLog(`[Lỗi] Hủy thất bại: ${e.message}`, 'error');
        cancelBtn.disabled = false;
    }
});

// Remove from Queue
async function removeJob(jobId) {
    try {
        const res = await fetch('/api/queue/remove', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ jobId })
        });
        if (res.ok) fetchQueue();
    } catch(e) {
        console.error("Remove failed", e);
    }
}

// Fetch Queue Data
async function fetchQueue() {
    try {
        const res = await fetch('/api/queue');
        if (!res.ok) return;
        const data = await res.json();
        
        if (!data.jobs || data.jobs.length === 0) {
            queueList.innerHTML = '<div class="empty-queue-msg">Hàng đợi trống</div>';
            return;
        }
        
        queueList.innerHTML = '';
        data.jobs.forEach(job => {
            const item = document.createElement('div');
            item.className = 'queue-item';
            
            const badgeClass = job.status === 'completed' ? 'completed' : 
                               job.status === 'failed' ? 'failed' : 
                               job.status === 'running' ? 'downloading' : 'queued';
            
            const statusTxt = job.status === 'running' ? `${Math.round(job.progress_pct)}%` : job.status;
            
            // Truncate URL for display
            let displayUrl = job.url;
            if (displayUrl.length > 50) displayUrl = displayUrl.substring(0, 47) + '...';
            
            item.innerHTML = `
                <div class="queue-info">
                    <div class="queue-url" title="${job.url}">${displayUrl}</div>
                    <div class="queue-meta">
                        <span class="badge ${badgeClass}">${statusTxt}</span>
                        <span>${job.output_path.split(/[\\/]/).pop()}</span>
                    </div>
                </div>
                <div class="queue-actions">
                    <button class="btn-remove" onclick="removeJob('${job.id}')" title="Xóa">
                        <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
                    </button>
                </div>
            `;
            queueList.appendChild(item);
        });
    } catch(e) {}
}

// Check Progress Status
async function checkStatus() {
    try {
        const response = await fetch('/api/progress');
        if (!response.ok) return;
        
        const state = await response.json();
        updateBadge(state.status);
        
        const isRunning = ['fetching', 'downloading', 'merging'].includes(state.status);
        startBtn.disabled = isRunning;
        cancelBtn.disabled = !isRunning;
        
        if (state.status !== 'idle' || isRunning) {
            progressSection.classList.remove('hidden');
        }
        
        // Update Job Info
        if (state.current_job) {
            let urlName = state.current_job.url;
            if (urlName && urlName.length > 40) urlName = urlName.substring(0, 40) + '...';
            currentJobName.textContent = urlName || 'Đang tải...';
        } else {
            currentJobName.textContent = '--';
        }
        
        fileOutputPath.textContent = state.output_file || '--';
        
        // Update stats
        if (state.total_segments > 0) {
            const pct = Math.round((state.completed_segments / state.total_segments) * 100);
            progressBar.style.width = `${pct}%`;
            progressPercent.textContent = `${pct}%`;
            segmentsCount.textContent = `${state.completed_segments} / ${state.total_segments}`;
        } else {
            progressBar.style.width = '0%';
            progressPercent.textContent = '0%';
            segmentsCount.textContent = '0 / 0';
        }
        
        if (typeof state.speed === 'string') {
            downloadSpeed.textContent = state.speed;
        } else {
            downloadSpeed.textContent = state.speed ? `${state.speed} seg/s` : '0.0 seg/s';
        }
        
        if (typeof state.eta === 'string' && state.eta.trim() && isRunning) {
            timeRemaining.textContent = state.eta;
        } else if (typeof state.eta === 'number' && state.eta > 0 && isRunning) {
            const minutes = Math.floor(state.eta / 60);
            const seconds = state.eta % 60;
            timeRemaining.textContent = `${minutes.toString().padStart(2, '0')}:${seconds.toString().padStart(2, '0')}`;
        } else {
            timeRemaining.textContent = '--:--';
        }
        
        // Update Console Logs
        if (state.log && state.log.length > lastLogLength) {
            for (let i = lastLogLength; i < state.log.length; i++) {
                let type = 'normal';
                if (state.log[i].includes('Lỗi') || state.log[i].includes('Thất bại')) type = 'error';
                else if (state.log[i].includes('Cảnh báo')) type = 'warning';
                else if (state.log[i].includes('[Hệ thống]') || state.log[i].includes('phân đoạn')) type = 'system';
                appendLog(state.log[i], type);
            }
            lastLogLength = state.log.length;
        }
        
        // Polling management
        if (isRunning && !progressInterval) {
            progressInterval = setInterval(checkStatus, 500);
        } else if (!isRunning && progressInterval && state.status !== 'idle') {
            // Give it one last check to ensure final state
            clearInterval(progressInterval);
            progressInterval = null;
            setTimeout(checkStatus, 1000); // Check once more after stopping
        }
        
    } catch (error) {
        console.error('Lỗi kiểm tra tiến trình:', error);
    }
}

function updateBadge(status) {
    statusBadge.className = 'badge';
    let text = 'Sẵn sàng';
    switch (status) {
        case 'idle':
            statusBadge.classList.add('idle'); text = 'Sẵn sàng'; break;
        case 'fetching':
            statusBadge.classList.add('fetching'); text = 'Đang phân tích...'; break;
        case 'downloading':
            statusBadge.classList.add('downloading'); text = 'Đang tải...'; break;
        case 'merging':
            statusBadge.classList.add('merging'); text = 'Đang ghép file...'; break;
        case 'completed':
            statusBadge.classList.add('completed'); text = 'Hoàn thành'; break;
        case 'failed':
            statusBadge.classList.add('failed'); text = 'Lỗi tải'; break;
        case 'cancelled':
            statusBadge.classList.add('cancelled'); text = 'Đã hủy'; break;
    }
    statusBadge.textContent = text;
}

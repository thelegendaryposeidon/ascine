/**
 * ASCINE ENGINE - Pure & Performant Logic
 * =========================================
 * No decorative animations. Pure WebSocket streaming
 * and high-performance canvas rendering.
 * Includes an "Invisible Selection Layer" for text selection.
 */

const player    = document.getElementById('ascii-player');
const canvas    = document.getElementById('ascii-canvas');
const ctx       = canvas.getContext('2d');
const statusEl  = document.getElementById('status');
const uploadStatusEl = document.getElementById('status-indicator');
const container = document.getElementById('player-container');
const overlay   = document.getElementById('play-overlay');
const audioEl   = document.getElementById('ascii-audio');
const volumeSlider = document.getElementById('volume-slider');
const paletteInput = document.getElementById('palette-input');
const loopModeCheckbox = document.getElementById('loop-mode');
const settingsToggle = document.getElementById('settings-toggle');
const settingsPanel = document.getElementById('settings-panel');
const renderModeSelect = document.getElementById('render-mode');
const pixelModeCheckbox = document.getElementById('pixel-mode');
const colsInput = document.getElementById('cols-input');
const rowsInput = document.getElementById('rows-input');
const applySettingsBtn = document.getElementById('apply-settings');
const fpsDisplay = document.getElementById('fps-display');
const uploadField = document.getElementById('upload-field');
const uploadInput = document.getElementById('upload-input');
const logConsole = document.getElementById('log-console');

// ── STATE ──
let state = 'IDLE'; // IDLE | PLAYING
let ws = null;
const sessionId = Math.random().toString(36).substring(2) + Date.now().toString(36);
const frameBuffer = [];
const MAX_BUFFER_SIZE = 120;
const MIN_BUFFER_FRAMES = 24;
const BUFFER_UNDERRUN = 4;
let isBuffering = false;
let streamEnded = false;
let pausedTime = 0;
let pauseStart = 0;
let targetFps = 24;
let frameInterval = 1000 / targetFps;
let renderMode = 1;
let pixelMode = false;
let readyToRender = false;

// Grid & Dimensions
let gridCols = 0, gridRows = 0;
let charWidth = 0, charHeight = 0;
let xPos = null, yPos = null;

// Pixel Mode (--pixel) — ImageData pixel buffer
let dotImageData = null;

// Selection Layer optimization
const textDecoder = new TextDecoder();
let selectionBuffer = null;

// Timing & Metrics
let lastRenderTime = 0;
let frameCount = 0, currentFps = 0, lastFpsUpdate = 0;
let streamStartTime = 0;
let logPollTimer = null;
let lastLogSignature = '';

const CHAR_LUT = new Array(128);
for (let i = 0; i < 128; i++) CHAR_LUT[i] = String.fromCharCode(i);

// ═══════════════════════════════════════
//  CANVAS SETUP
// ═══════════════════════════════════════

function buildCanvas(cols, rows) {
    gridCols = cols;
    gridRows = rows;

    // Sizing and positioning for both layers
    const syncSize = (el) => {
        el.style.width  = container.clientWidth + 'px';
        el.style.height = container.clientHeight + 'px';
        el.style.objectFit = 'contain';
        el.style.position = 'absolute';
        el.style.top = '0';
        el.style.left = '0';
    };

    if (pixelMode) {
        // ── DOT MODE: 1 canvas pixel = 1 grid cell ──
        canvas.width  = cols;
        canvas.height = rows;
        canvas.style.display = 'block';
        canvas.style.imageRendering = 'pixelated';
        dotImageData = ctx.createImageData(cols, rows);
        // Pre-fill alpha channel to 255 (fully opaque)
        const d = dotImageData.data;
        for (let i = 3; i < d.length; i += 4) d[i] = 255;
        syncSize(canvas);
        // Hide selection layer — no text to select in dot mode
        player.style.display = 'none';
    } else {
        // ── STANDARD ASCII MODES (1-5) ──
        canvas.style.imageRendering = '';
        dotImageData = null;
        ctx.font = 'bold 8px Courier New';
        charWidth = ctx.measureText('M').width;
        charHeight = 8;
        canvas.width  = cols * charWidth;
        canvas.height = rows * charHeight;
        canvas.style.display = 'block';

        // Selection Layer Buffer
        selectionBuffer = new Uint8Array((cols + 1) * rows);
        for (let r = 0; r < rows; r++) selectionBuffer[r * (cols + 1) + cols] = 10;

        syncSize(canvas);

        // Selection layer: match canvas object-fit:contain position exactly
        const containerW = container.clientWidth;
        const containerH = container.clientHeight;
        const fitScaleX = containerW / canvas.width;
        const fitScaleY = containerH / canvas.height;
        const fitScale  = Math.min(fitScaleX, fitScaleY);
        const renderedW = canvas.width  * fitScale;
        const renderedH = canvas.height * fitScale;
        const offsetX   = (containerW - renderedW) / 2;
        const offsetY   = (containerH - renderedH) / 2;

        player.style.width  = canvas.width + 'px';
        player.style.height = canvas.height + 'px';
        player.style.position = 'absolute';
        player.style.top = '0';
        player.style.left = '0';
        player.style.transformOrigin = 'top left';
        player.style.transform = `translate(${offsetX}px, ${offsetY}px) scale(${fitScale})`;
        player.style.fontSize = '8px';
        player.style.lineHeight = '8px';

        ctx.font = 'bold 8px Courier New';
        ctx.textBaseline = 'top';
        xPos = new Float32Array(cols);
        yPos = new Float32Array(rows);
        for (let c = 0; c < cols; c++) xPos[c] = c * charWidth;
        for (let r = 0; r < rows; r++) yPos[r] = r * charHeight;
    }
}

// ═══════════════════════════════════════
//  STREAM CONTROL
// ═══════════════════════════════════════

function startStream() {
    if (state !== 'IDLE') return;
    overlay.classList.add('hidden');
    statusEl.textContent = 'Connecting...';
    statusEl.style.color = 'var(--accent-color)';
    // Read UI settings and pass them as query params to the server
    const opts = {
        cols: parseInt(colsInput ? colsInput.value : 0) || undefined,
        rows: parseInt(rowsInput ? rowsInput.value : 0) || undefined,
        mode: renderModeSelect ? renderModeSelect.value : undefined,
        pixel: pixelModeCheckbox && pixelModeCheckbox.checked ? 1 : 0,
        vol: volumeSlider ? volumeSlider.value : undefined,
        palette: paletteInput && paletteInput.value ? paletteInput.value : undefined,
        loop: loopModeCheckbox && loopModeCheckbox.checked ? 1 : 0
    };
    connectWebSocket(opts);
}

async function uploadAndPlay(file) {
    if (!file) return;
    if (uploadField) uploadField.value = file.name;
    if (uploadStatusEl) {
        uploadStatusEl.textContent = 'Uploading...';
        uploadStatusEl.style.color = 'var(--accent-color)';
    }

    const formData = new FormData();
    formData.append('file', file);
    formData.append('mode', renderModeSelect ? renderModeSelect.value : '1');
    formData.append('pixel', pixelModeCheckbox && pixelModeCheckbox.checked ? 'true' : 'false');
    formData.append('cols', colsInput ? colsInput.value : '0');
    formData.append('rows', rowsInput ? rowsInput.value : '0');
    formData.append('vol', volumeSlider ? volumeSlider.value : '1');
    formData.append('palette', paletteInput && paletteInput.value ? paletteInput.value : '');
    formData.append('loop', loopModeCheckbox && loopModeCheckbox.checked ? 'true' : 'false');
    formData.append('replace', 'false');
    formData.append('session_id', sessionId);

    const response = await fetch('/upload', {
        method: 'POST',
        body: formData
    });

    if (!response.ok) {
        const text = await response.text();
        let errMsg = 'Upload failed';
        try {
            const json = JSON.parse(text);
            errMsg = json.detail || json.message || text;
        } catch(e) {
            errMsg = text || errMsg;
        }
        throw new Error(errMsg);
    }

    if (state !== 'PLAYING') {
        startStream();
    } else {
        if (uploadStatusEl) {
            uploadStatusEl.textContent = 'Queued';
            uploadStatusEl.style.color = 'rgba(255,255,255,0.6)';
            setTimeout(() => {
                if (uploadStatusEl) {
                    uploadStatusEl.textContent = 'Ready';
                    uploadStatusEl.style.color = 'rgba(255,255,255,0.4)';
                }
            }, 2000);
        }
        refreshPlaylist();
    }
}

// UI wiring: toggle settings panel, apply, and volume control
if (settingsToggle && settingsPanel) {
    settingsToggle.addEventListener('click', (e) => {
        const isHidden = settingsPanel.classList.contains('hidden');
        if (!isHidden) {
            settingsPanel.classList.add('hidden');
            return;
        }
        // Position the fixed panel below the toggle button and keep it inside viewport
        const rect = settingsToggle.getBoundingClientRect();
        const panelW = settingsPanel.offsetWidth || 300;
        const panelH = settingsPanel.offsetHeight || 220;
        const margin = 8;
        let left = rect.left;
        // Align panel left edge with the toggle button; clamp to viewport
        if (left + panelW > window.innerWidth - margin) left = Math.max(margin, window.innerWidth - panelW - margin);
        if (left < margin) left = margin;
        let top = rect.bottom + margin;
        // If not enough space below, show above
        if (top + panelH > window.innerHeight - margin) {
            top = rect.top - panelH - margin;
            if (top < margin) top = margin;
        }
        settingsPanel.style.left = left + 'px';
        settingsPanel.style.top = top + 'px';
        settingsPanel.classList.remove('hidden');
    });
    // Close panel when clicking outside
    document.addEventListener('click', (ev) => {
        if (!settingsPanel.classList.contains('hidden') && !settingsPanel.contains(ev.target) && ev.target !== settingsToggle) {
            settingsPanel.classList.add('hidden');
        }
    });
}

if (uploadField && uploadInput) {
    uploadField.addEventListener('click', () => uploadInput.click());
    uploadField.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
            event.preventDefault();
            uploadInput.click();
        }
    });
    uploadInput.addEventListener('change', async () => {
        const file = uploadInput.files && uploadInput.files[0];
        if (!file) return;
        try {
            await uploadAndPlay(file);
            if (uploadStatusEl) {
                uploadStatusEl.textContent = 'Upload ready';
                uploadStatusEl.style.color = 'var(--accent-color)';
            }
        } catch (error) {
            console.error(error);
            if (uploadStatusEl) {
                uploadStatusEl.textContent = 'Upload failed';
                uploadStatusEl.style.color = '#ff0000';
            }
        } finally {
            uploadInput.value = '';
        }
    });
}

// Restart logic: when controls change, reload feed (debounced)
let restartTimer = null;
const scheduleRestart = (delay = 300) => {
    if (restartTimer) clearTimeout(restartTimer);
    restartTimer = setTimeout(() => {
        restartTimer = null;
        // If playing, restart feed with new options
        if (state === 'PLAYING') {
            finishStream();
            // small delay to allow sockets/processes to close
            setTimeout(() => startStream(), 150);
        }
    }, delay);
};

if (applySettingsBtn && settingsPanel) {
    applySettingsBtn.addEventListener('click', () => {
        settingsPanel.classList.add('hidden');
        // Apply immediately
        scheduleRestart(0);
    });
}

if (volumeSlider) {
    volumeSlider.addEventListener('input', () => {
        if (audioEl) audioEl.volume = parseFloat(volumeSlider.value);
    });
}

async function refreshLogs() {
    if (!logConsole) return;
    try {
        const response = await fetch('/logs', { cache: 'no-store' });
        if (!response.ok) return;
        const payload = await response.json();
        const lines = Array.isArray(payload.lines) ? payload.lines : [];
        const signature = lines.join('\n');
        if (signature !== lastLogSignature) {
            lastLogSignature = signature;
            logConsole.textContent = lines.length ? lines.join('\n') : 'Logs will appear here.';
            logConsole.scrollTop = logConsole.scrollHeight;
        }
    } catch (error) {
        console.error(error);
    }
}

if (logConsole) {
    refreshLogs();
    logPollTimer = setInterval(refreshLogs, 1000);
    window.addEventListener('beforeunload', () => {
        if (logPollTimer) clearInterval(logPollTimer);
    });
}

function connectWebSocket(opts = {}) {
    frameBuffer.length = 0;
    frameCount = 0;
    currentFps = 0;
    streamEnded = false;
    isBuffering = true;
    pausedTime = 0;
    pauseStart = 0;

    // Audio is loaded later in INIT handler (Audio Ready Gate).
    // Don't preload here — causes race conditions with vol=0 (204 response).

    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    // Append selected options as query parameters (server may read these)
    const qs = new URLSearchParams();
    if (opts.cols) qs.set('cols', String(opts.cols));
    if (opts.rows) qs.set('rows', String(opts.rows));
    if (opts.mode) qs.set('mode', String(opts.mode));
    if (typeof opts.pixel !== 'undefined') qs.set('pixel', String(opts.pixel));
    if (typeof opts.vol !== 'undefined') qs.set('vol', String(opts.vol));
    if (opts.palette) qs.set('palette', String(opts.palette));
    if (typeof opts.loop !== 'undefined') qs.set('loop', String(opts.loop));
    qs.set('session_id', sessionId);
    const url = `${protocol}//${location.host}/ws` + (qs.toString() ? ('?' + qs.toString()) : '');
    ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';

    ws.onmessage = (event) => {
        if (typeof event.data === 'string') {
            if (event.data.startsWith('Error:')) {
                statusEl.textContent = event.data;
                statusEl.style.color = '#ff0000';
                if (ws) ws.close();
                setTimeout(() => finishStream(), 3000);
                return;
            }
            if (event.data.startsWith('INIT:')) {
                const p = event.data.split(':');
                targetFps = parseFloat(p[1]);
                frameInterval = 1000 / targetFps;
                renderMode = parseInt(p[2]);
                pixelMode = (p.length > 5 && parseInt(p[5]) === 1);
                buildCanvas(parseInt(p[3]), parseInt(p[4]));

                // ── AUDIO READY GATE ──
                // Buffer video frames but don't render until audio is ready.
                // This prevents the 0.5s initial stutter.
                readyToRender = false;
                state = 'PLAYING';
                isBuffering = true;

                const beginRendering = () => {
                    readyToRender = true;
                    streamStartTime = performance.now();
                    lastRenderTime = streamStartTime;
                    lastFpsUpdate = streamStartTime;
                    pauseStart = streamStartTime;
                    requestAnimationFrame(renderFrame);
                };

                if (audioEl) {
                    audioEl.pause();
                    audioEl.src = '/audio?session_id=' + sessionId + '&_t=' + Date.now();
                    audioEl.volume = volumeSlider ? volumeSlider.value : 1.0;
                    audioEl.load();
                    audioEl.play().catch(() => {});

                    // Wait for audio to actually start playing
                    if (audioEl.readyState >= 3) {
                        beginRendering();
                    } else {
                        audioEl.addEventListener('playing', beginRendering, { once: true });
                        // Fallback: if audio fails to load (vol=0 / 204), start after 500ms
                        setTimeout(() => {
                            if (!readyToRender) beginRendering();
                        }, 500);
                    }
                } else {
                    // No audio element at all → start immediately
                    beginRendering();
                }
                return;
            }
            
            // Mode 1: Text Frame with Timestamp
            const text = event.data;
            const newlineIdx = text.indexOf('\n');
            const frameIndex = parseInt(text.substring(0, newlineIdx));
            const frameTime = frameIndex / targetFps;
            const frameData = text.substring(newlineIdx + 1);
            frameBuffer.push({ data: frameData, time: frameTime });
        } else {
            // Binary Frames with 4-byte header
            const buffer = event.data;
            const view = new DataView(buffer);
            const frameIndex = view.getUint32(0, false); // Big-endian
            const frameTime = frameIndex / targetFps;
            const frameData = new Uint8Array(buffer, 4);
            frameBuffer.push({ data: frameData, time: frameTime });
        }

        while (frameBuffer.length > MAX_BUFFER_SIZE) frameBuffer.shift();
    };

    ws.onopen = () => { statusEl.textContent = 'Connecting...'; };

    ws.onclose = () => {
        streamEnded = true;
    };

    ws.onerror = () => {
        statusEl.textContent = 'Connection Error!';
        statusEl.style.color = '#ff0000';
        setTimeout(() => finishStream(), 2000);
    };
}

// ═══════════════════════════════════════
//  RENDER LOOP
// ═══════════════════════════════════════

function renderFrame(now) {
    if (state !== 'PLAYING' || !readyToRender) return;
    requestAnimationFrame(renderFrame);

    if (isBuffering) {
        if (streamEnded && frameBuffer.length === 0) {
            statusEl.textContent = 'Stream Ended.';
            statusEl.style.color = '#888';
            setTimeout(() => finishStream(), 800);
            return;
        }
        if (frameBuffer.length >= MIN_BUFFER_FRAMES || streamEnded) {
            isBuffering = false;
            pausedTime += (now - pauseStart);
            if (audioEl && audioEl.readyState >= 1 && audioEl.paused) {
                audioEl.play().catch(e => console.warn(e));
            }
        } else {
            statusEl.textContent = `Buffering... ${Math.round((frameBuffer.length / MIN_BUFFER_FRAMES) * 100)}%`;
            return;
        }
    } else {
        if (frameBuffer.length === 0 && streamEnded) {
            statusEl.textContent = 'Stream Ended.';
            statusEl.style.color = '#888';
            if (audioEl) audioEl.pause();
            setTimeout(() => finishStream(), 800);
            return;
        }
        if (frameBuffer.length < BUFFER_UNDERRUN && !streamEnded) {
            isBuffering = true;
            pauseStart = now;
            if (audioEl && !audioEl.paused) {
                audioEl.pause();
            }
            return;
        }
    }

    // ── MASTER CLOCK LOGIC ──
    let masterClock;
    if (audioEl && audioEl.readyState >= 1 && !audioEl.paused) {
        masterClock = audioEl.currentTime;
    } else {
        masterClock = (now - streamStartTime - pausedTime) / 1000.0;
    }

    if (frameBuffer.length === 0) return;

    // A/V Sync: Drop frames that are too far behind the master clock (catch up)
    while (frameBuffer.length > 1 && frameBuffer[0].time < masterClock - 0.1) {
        frameBuffer.shift();
    }

    // A/V Sync: Wait if the frame is in the future
    if (frameBuffer[0].time > masterClock + 0.05) {
        return;
    }

    const frameObj = frameBuffer.shift();
    const frame = frameObj.data;

    frameCount++;
        if (now - lastFpsUpdate >= 1000) {
        currentFps = frameCount;
        frameCount = 0;
        lastFpsUpdate = now;
        const modes = { 2: '512 Color', 3: '32K Color', 4: '262K Color', 5: '16M Ultra' };
        const label = (modes[renderMode] || 'B&W') + (pixelMode ? ' PIXEL' : '');
        if (fpsDisplay) fpsDisplay.textContent = `FPS: ${currentFps}/${Math.round(targetFps)}`;
        statusEl.textContent = `Buf: ${frameBuffer.length} | ${label}`;
    }

    lastRenderTime = now;

    if (renderMode === 1) {
        player.style.display = 'block';
        player.style.color = '#fff';
        player.textContent = frame;
    } else if (pixelMode) {
        // ── ZERO-COPY PIXEL MODE ──
        // Server sends raw BGR (3 bytes/pixel). We swap B↔R here.
        const view = frame; // Already a Uint8Array
        const data = dotImageData.data;
        // view: [B,G,R, B,G,R, ...] → data: [R,G,B,A, R,G,B,A, ...]
        for (let src = 0, dst = 0; src < view.length; src += 3, dst += 4) {
            data[dst]     = view[src + 2]; // R (from BGR)
            data[dst + 1] = view[src + 1]; // G
            data[dst + 2] = view[src];     // B
            // Alpha already set to 255 in buildCanvas
        }
        ctx.putImageData(dotImageData, 0, 0);
    } else {
        // ── STANDARD COLOR MODES (2-5): fillText per character ──
        const view = frame; // Already a Uint8Array
        
        // 1. Draw Canvas (Background)
        ctx.fillStyle = '#050505';
        ctx.fillRect(0, 0, canvas.width, canvas.height);
        ctx.font = 'bold 8px Courier New';
        ctx.textBaseline = 'top';

        let col = 0, row = 0, prevPacked = -1;
        for (let idx = 0; idx < view.length; idx += 4) {
            const packed = (view[idx+1] << 16) | (view[idx+2] << 8) | view[idx+3];
            if (packed !== prevPacked) {
                ctx.fillStyle = `rgb(${view[idx+1]},${view[idx+2]},${view[idx+3]})`;
                prevPacked = packed;
            }
            ctx.fillText(CHAR_LUT[view[idx]], xPos[col], yPos[row]);
            
            // Fill Selection Buffer (char code is at view[idx])
            selectionBuffer[row * (gridCols + 1) + col] = view[idx];

            col++;
            if (col >= gridCols) { col = 0; row++; }
        }

        // 2. Update Selection Layer (Foreground)
        player.style.display = 'block';
        player.style.color = 'transparent';
        player.textContent = textDecoder.decode(selectionBuffer);
    }
}

// ═══════════════════════════════════════
//  CLEANUP
// ═══════════════════════════════════════

function finishStream() {
    state = 'IDLE';
    if (ws) { ws.onclose = null; ws.close(); ws = null; }
    if (audioEl) { audioEl.pause(); audioEl.src = ''; }
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    player.textContent = '';
    player.style.display = 'none';
    overlay.classList.remove('hidden');
    statusEl.textContent = 'Ready';
    statusEl.style.color = 'rgba(255,255,255,0.6)';
    readyToRender = false;
    frameBuffer.length = 0;
}

// ── EVENT LISTENERS ──
overlay.addEventListener('click', (e) => {
    e.stopPropagation();
    startStream();
});

if (volumeSlider) {
    volumeSlider.addEventListener('input', () => {
        if (audioEl) audioEl.volume = volumeSlider.value;
    });
}

window.addEventListener('resize', () => {
    const syncSize = (el) => {
        if (!el) return;
        el.style.width  = container.clientWidth + 'px';
        el.style.height = container.clientHeight + 'px';
    };
    syncSize(canvas);
    syncSize(player);
});

// ── PLAYLIST LOGIC ──
const playlistList = document.getElementById('playlist-list');
const clearQueueBtn = document.getElementById('clear-queue-btn');
let playlistTimer = null;

async function refreshPlaylist() {
    if (!playlistList) return;
    try {
        const res = await fetch('/playlist?session_id=' + sessionId + '&t=' + Date.now());
        if (!res.ok) return;
        const data = await res.json();
        
        if (data.queue.length === 0) {
            playlistList.innerHTML = '<li class="empty-msg">No videos in queue</li>';
            return;
        }

        playlistList.innerHTML = '';
        data.queue.forEach((item, index) => {
            const li = document.createElement('li');
            li.textContent = item.name;
            if (index === data.current_index) {
                li.classList.add('active');
            }
            li.addEventListener('click', async () => {
                await fetch('/play/' + index + '?session_id=' + sessionId, { method: 'POST' });
                refreshPlaylist();
                if (state === 'PLAYING') {
                    finishStream();
                    setTimeout(() => startStream(), 150);
                } else {
                    startStream();
                }
            });
            playlistList.appendChild(li);
        });
    } catch (e) {
        console.error('Failed to fetch playlist', e);
    }
}

if (clearQueueBtn) {
    clearQueueBtn.addEventListener('click', async () => {
        await fetch('/queue/clear?session_id=' + sessionId, { method: 'POST' });
        if (state === 'PLAYING') {
            finishStream();
        }
        refreshPlaylist();
    });
}

// Periodically refresh the playlist
refreshPlaylist();
playlistTimer = setInterval(refreshPlaylist, 2000);

// Imperatively flush the session when exiting the interface
window.addEventListener('beforeunload', () => {
    navigator.sendBeacon('/session/terminate?session_id=' + sessionId);
});

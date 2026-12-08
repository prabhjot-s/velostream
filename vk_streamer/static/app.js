(() => {
  const resolveForm = document.getElementById('resolve-form');
  const urlInput = document.getElementById('video-url');
  const pasteUrlBtn = document.getElementById('paste-url-btn');
  const concurrencySelect = document.getElementById('concurrency-select');
  const lookaheadSelect = document.getElementById('lookahead-select');
  const resolveBtn = document.getElementById('resolve-btn');
  const resolveFeedback = document.getElementById('resolve-feedback');

  const formatSection = document.getElementById('format-section');
  const videoMeta = document.getElementById('video-meta');
  const formatSelect = document.getElementById('format-select');
  const streamBtn = document.getElementById('stream-btn');
  const downloadBtn = document.getElementById('download-btn');

  const videoFrame = document.getElementById('video-frame');
  const videoPlayer = document.getElementById('video-player');
  const videoSubtitleOverlay = document.getElementById('video-subtitle-overlay');
  const seekOsdLeft = document.getElementById('seek-osd-left');
  const seekOsdRight = document.getElementById('seek-osd-right');
  const centerOsd = document.getElementById('center-osd');
  const seekSlider = document.getElementById('seek-slider');
  const seekBuffered = document.getElementById('seek-buffered');
  const playPauseBtn = document.getElementById('play-pause-btn');
  const seekBackBtn = document.getElementById('seek-back-btn');
  const seekFwdBtn = document.getElementById('seek-fwd-btn');
  const muteBtn = document.getElementById('mute-btn');
  const volumeSlider = document.getElementById('volume-slider');
  const timeDisplay = document.getElementById('time-display');
  const speedSelect = document.getElementById('speed-select');
  const ccToggleBtn = document.getElementById('cc-toggle-btn');
  const pipBtn = document.getElementById('pip-btn');
  const fullscreenBtn = document.getElementById('fullscreen-btn');
  const streamModeBadge = document.getElementById('stream-mode-badge');
  const streamUrlBar = document.getElementById('stream-url-bar');
  const localStreamUrlInput = document.getElementById('local-stream-url');
  const copyUrlBtn = document.getElementById('copy-url-btn');
  const vlcHint = document.getElementById('vlc-hint');

  const statSpeed = document.getElementById('stat-speed');
  const statCache = document.getElementById('stat-cache');
  const statHits = document.getElementById('stat-hits');
  const statWorkers = document.getElementById('stat-workers');

  const sourceLangSelect = document.getElementById('source-lang-select');
  const modelSelect = document.getElementById('model-select');
  const voiceSelect = document.getElementById('voice-select');
  const duckVolumeRange = document.getElementById('duck-volume');
  const duckVolumeVal = document.getElementById('duck-volume-val');
  const enableSubsChk = document.getElementById('enable-subs-chk');
  const enableDubChk = document.getElementById('enable-dub-chk');
  const startTranslateBtn = document.getElementById('start-translate-btn');
  const stopTranslateBtn = document.getElementById('stop-translate-btn');
  const exportVttLink = document.getElementById('export-vtt-link');
  const exportSrtLink = document.getElementById('export-srt-link');
  const translateStatusBadge = document.getElementById('translate-status-badge');
  const liveCaptionBox = document.getElementById('live-caption-box');
  const translateEmptyHint = document.getElementById('translate-empty-hint');
  const cuesList = document.getElementById('cues-list');

  const healthPill = document.getElementById('health-pill');
  const downloadDirLabel = document.getElementById('download-dir-label');
  const downloadsEmpty = document.getElementById('downloads-empty');
  const downloadsList = document.getElementById('downloads-list');
  const announcer = document.getElementById('sr-announcer');

  let currentResolved = null;
  let activeSessionId = null;
  let activeHls = null;
  let syncAudio = null;
  let statsTimer = null;

  // Live translation & dubbing state
  let activeTranslationId = null;
  let lastCueId = 0;
  let allCues = [];
  let cueNodes = new Map();
  let liveTrack = null;
  let translatePollTimer = null;
  let playheadSyncTimer = null;
  let dubAudio = new Audio();
  let dubBlobCache = new Map();
  let spokenCueIds = new Set();
  let activeDubCueId = null;
  let lastHighlightedCueId = null;
  let userNormalVolume = 1.0;

  // Custom player control state
  let isSeekingSlider = false;
  let seekOsdTimer = null;
  let seekOsdAccum = 0;
  let seekOsdSide = null;
  let centerOsdTimer = null;
  let controlsIdleTimer = null;
  let clickToggleTimer = null;

  const syncSliderVars = (slider) => {
    slider.style.setProperty('--attr-min', slider.min || 0);
    slider.style.setProperty('--attr-max', slider.max || 100);
    slider.style.setProperty('--control-value', slider.value);
  };

  syncSliderVars(seekSlider);
  syncSliderVars(volumeSlider);
  if (!document.pictureInPictureEnabled) {
    pipBtn.hidden = true;
  }

  const showCenterOsd = (text) => {
    centerOsd.textContent = text;
    centerOsd.classList.add('is-visible');
    clearTimeout(centerOsdTimer);
    centerOsdTimer = setTimeout(() => centerOsd.classList.remove('is-visible'), 750);
  };

  const showSeekOsd = (deltaSeconds) => {
    const side = deltaSeconds < 0 ? 'left' : 'right';
    if (seekOsdSide === side) {
      seekOsdAccum += deltaSeconds;
    } else {
      seekOsdAccum = deltaSeconds;
      seekOsdSide = side;
    }
    seekOsdLeft.classList.remove('is-visible');
    seekOsdRight.classList.remove('is-visible');
    if (side === 'left') {
      seekOsdLeft.textContent = `⏪ ${seekOsdAccum}s`;
      seekOsdLeft.classList.add('is-visible');
    } else {
      seekOsdRight.textContent = `+${seekOsdAccum}s ⏩`;
      seekOsdRight.classList.add('is-visible');
    }
    clearTimeout(seekOsdTimer);
    seekOsdTimer = setTimeout(() => {
      seekOsdLeft.classList.remove('is-visible');
      seekOsdRight.classList.remove('is-visible');
      seekOsdAccum = 0;
      seekOsdSide = null;
    }, 750);
  };

  const bumpControlsActive = () => {
    videoFrame.classList.add('controls-active');
    clearTimeout(controlsIdleTimer);
    controlsIdleTimer = setTimeout(() => {
      videoFrame.classList.remove('controls-active');
    }, 2400);
  };

  // Sync :user-invalid with ARIA attributes per accessibility best practices
  const linkError = (el, shown) => {
    const errorId = el.dataset.error;
    if (!errorId) return;
    const ids = (el.getAttribute('aria-describedby') || '')
      .split(/\s+/)
      .filter((id) => id && id !== errorId);
    if (shown) ids.push(errorId);
    if (ids.length) el.setAttribute('aria-describedby', ids.join(' '));
    else el.removeAttribute('aria-describedby');
  };

  const syncValidationAria = (el, shouldAnnounce = false) => {
    if (!el.matches?.('input, select, textarea')) return;
    const supportsUserInvalid = CSS.supports('selector(:user-invalid)');
    const invalid = supportsUserInvalid
      ? el.matches(':user-invalid')
      : el.classList.contains('user-invalid-fallback');
    el.setAttribute('aria-invalid', invalid ? 'true' : 'false');
    linkError(el, invalid);
    if (shouldAnnounce && invalid && el.dataset.error) {
      const errNode = document.getElementById(el.dataset.error);
      if (errNode) announcer.textContent = errNode.textContent.trim();
    }
  };

  urlInput.setAttribute('aria-invalid', 'false');
  urlInput.addEventListener('blur', () => {
    if (!CSS.supports('selector(:user-invalid)') && urlInput.value.trim()) {
      urlInput.classList.toggle('user-invalid-fallback', !urlInput.validity.valid);
    }
    syncValidationAria(urlInput, true);
  });
  urlInput.addEventListener('input', () => {
    if (!CSS.supports('selector(:user-invalid)')) {
      urlInput.classList.toggle('user-invalid-fallback', !urlInput.validity.valid);
    }
    syncValidationAria(urlInput, false);
  });

  pasteUrlBtn.addEventListener('click', async () => {
    let text = '';
    try {
      if (window.pywebview?.api?.read_clipboard) {
        text = await window.pywebview.api.read_clipboard();
      } else if (navigator.clipboard?.readText) {
        text = await navigator.clipboard.readText();
      }
    } catch {
      text = '';
    }

    const trimmed = String(text || '').trim();
    if (!trimmed) {
      showFeedback('Clipboard is empty or clipboard access was denied. Press Cmd+V / Ctrl+V in the URL box.', true);
      urlInput.focus();
      return;
    }

    urlInput.value = trimmed;
    urlInput.classList.remove('user-invalid-fallback');
    syncValidationAria(urlInput, false);
    clearFeedback();
    pasteUrlBtn.textContent = 'Pasted!';
    setTimeout(() => {
      pasteUrlBtn.textContent = 'Paste';
    }, 1200);
    resolveBtn.focus();
  });

  const formatBytes = (bytes) => {
    if (bytes == null || Number.isNaN(bytes)) return '—';
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
  };

  const formatSpeed = (bps) => `${((bps || 0) / (1024 * 1024)).toFixed(2)} MB/s`;

  const formatDuration = (secs) => {
    if (secs == null || Number.isNaN(secs)) return '0:00';
    const total = Math.max(0, Math.round(secs));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
    return `${m}:${String(s).padStart(2, '0')}`;
  };

  const showFeedback = (message, isError = false) => {
    resolveFeedback.textContent = message;
    resolveFeedback.classList.toggle('is-error', isError);
    resolveFeedback.hidden = false;
  };

  const clearFeedback = () => {
    resolveFeedback.hidden = true;
    resolveFeedback.textContent = '';
  };

  const getSelectedFormat = () => {
    if (!currentResolved || !currentResolved.formats?.length) return null;
    const selectedId = formatSelect.value;
    return currentResolved.formats.find((f) => f.format_id === selectedId) || currentResolved.formats[0];
  };

  const checkHealth = async () => {
    try {
      const resp = await fetch('/api/health');
      const data = await resp.json();
      const parts = ['Engine ready'];
      if (data.ffmpeg_available) parts.push('ffmpeg');
      if (data.whisper_available) parts.push('whisper');
      healthPill.textContent = parts.join(' · ');
      downloadDirLabel.textContent = `Saves to ${data.download_dir}`;

      if (window.pywebview?.api?.open_downloads_folder && !document.getElementById('open-folder-btn')) {
        const openBtn = document.createElement('button');
        openBtn.type = 'button';
        openBtn.id = 'open-folder-btn';
        openBtn.className = 'btn-secondary';
        openBtn.textContent = 'Open Folder';
        openBtn.addEventListener('click', () => {
          window.pywebview.api.open_downloads_folder();
        });
        downloadDirLabel.after(openBtn);
      }

      if (Array.isArray(data.models) && data.models.length) {
        modelSelect.replaceChildren();
        for (const m of data.models) {
          const opt = document.createElement('option');
          opt.value = m.id;
          opt.textContent = m.label;
          modelSelect.append(opt);
        }
      }

      if (Array.isArray(data.voices) && data.voices.length) {
        voiceSelect.replaceChildren();
        for (const v of data.voices) {
          const opt = document.createElement('option');
          opt.value = v.id;
          opt.textContent = v.label;
          voiceSelect.append(opt);
        }
      }
    } catch {
      healthPill.textContent = 'Engine offline';
    }
  };

  const renderResolvedMedia = (data) => {
    currentResolved = data;
    videoMeta.replaceChildren();

    const titleEl = document.createElement('strong');
    titleEl.textContent = data.title || 'Resolved Video';
    videoMeta.append(titleEl);

    const details = [];
    if (data.uploader) details.push(data.uploader);
    if (data.duration) details.push(`Duration ${formatDuration(data.duration)}`);
    details.push(`${data.formats.length} format(s)`);

    const subEl = document.createElement('span');
    subEl.className = 'hint';
    subEl.textContent = details.join(' · ');
    videoMeta.append(subEl);

    formatSelect.replaceChildren();
    for (const fmt of data.formats) {
      const opt = document.createElement('option');
      opt.value = fmt.format_id;
      opt.textContent = fmt.label;
      if (fmt.format_id === data.recommended_format_id) opt.selected = true;
      formatSelect.append(opt);
    }

    formatSection.hidden = false;
  };

  resolveForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    clearFeedback();

    if (!urlInput.checkValidity()) {
      if (!CSS.supports('selector(:user-invalid)')) {
        urlInput.classList.add('user-invalid-fallback');
      }
      syncValidationAria(urlInput, true);
      urlInput.focus();
      return;
    }

    resolveBtn.disabled = true;
    resolveBtn.textContent = 'Resolving…';
    try {
      const resp = await fetch('/api/resolve', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url: urlInput.value.trim() }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showFeedback(data.error || 'Failed to resolve URL.', true);
        formatSection.hidden = true;
        return;
      }
      renderResolvedMedia(data);
      showFeedback('Resolved successfully. Click "Stream in Browser" or "Download to Disk".');
    } catch (err) {
      showFeedback(`Network error: ${err.message}`, true);
    } finally {
      resolveBtn.disabled = false;
      resolveBtn.textContent = 'Resolve & Prepare Stream';
    }
  });

  const clearLiveTrack = () => {
    if (!liveTrack) return;
    while (liveTrack.cues && liveTrack.cues.length > 0) {
      liveTrack.removeCue(liveTrack.cues[0]);
    }
    liveTrack.mode = 'disabled';
  };

  const ensureLiveTrack = () => {
    if (!liveTrack) {
      liveTrack = videoPlayer.addTextTrack('captions', 'English (Live)', 'en');
    }
    // Render captions via #video-subtitle-overlay to avoid overlapping native track text and custom controls
    liveTrack.mode = 'hidden';
    return liveTrack;
  };

  const applyPlayerVolume = (vol) => {
    videoPlayer.volume = vol;
    if (syncAudio) {
      syncAudio.volume = vol;
    }
  };

  const applyPlayerMuted = (muted) => {
    videoPlayer.muted = muted;
    if (syncAudio) {
      syncAudio.muted = muted;
    }
  };

  const teardownDubAudio = () => {
    dubAudio.pause();
    dubAudio.removeAttribute('src');
    activeDubCueId = null;
    for (const blobUrl of dubBlobCache.values()) {
      URL.revokeObjectURL(blobUrl);
    }
    dubBlobCache.clear();
    spokenCueIds.clear();
    applyPlayerVolume(userNormalVolume);
  };

  const teardownTranslation = async () => {
    if (translatePollTimer) {
      clearInterval(translatePollTimer);
      translatePollTimer = null;
    }
    if (playheadSyncTimer) {
      clearInterval(playheadSyncTimer);
      playheadSyncTimer = null;
    }
    teardownDubAudio();
    clearLiveTrack();
    allCues = [];
    lastCueId = 0;
    lastHighlightedCueId = null;
    cueNodes.clear();
    cuesList.replaceChildren();
    cuesList.hidden = true;
    videoSubtitleOverlay.hidden = true;
    videoSubtitleOverlay.replaceChildren();
    translateEmptyHint.hidden = false;
    stopTranslateBtn.hidden = true;
    exportVttLink.hidden = true;
    exportSrtLink.hidden = true;
    translateStatusBadge.textContent = 'Idle';

    if (activeTranslationId) {
      const prevTid = activeTranslationId;
      activeTranslationId = null;
      fetch(`/api/translate/${prevTid}`, { method: 'DELETE' }).catch(() => {});
    }
  };

  const teardownPlayer = async () => {
    await teardownTranslation();
    startTranslateBtn.disabled = true;

    if (statsTimer) {
      clearInterval(statsTimer);
      statsTimer = null;
    }
    if (activeHls) {
      activeHls.destroy();
      activeHls = null;
    }
    if (syncAudio) {
      syncAudio.pause();
      syncAudio.removeAttribute('src');
      syncAudio.load();
      syncAudio = null;
    }
    videoPlayer.pause();
    videoPlayer.removeAttribute('src');
    videoPlayer.load();

    if (activeSessionId) {
      const prevId = activeSessionId;
      activeSessionId = null;
      fetch(`/api/sessions/${prevId}`, { method: 'DELETE' }).catch(() => {});
    }
  };

  const pollStats = async () => {
    if (!activeSessionId) return;
    try {
      const resp = await fetch(`/api/sessions/${activeSessionId}/stats`);
      if (!resp.ok) return;
      const s = await resp.json();
      statSpeed.textContent = formatSpeed(s.throughput_bps);
      statCache.textContent = `${s.cached_mb} MB (${s.cached_chunks} blocks)`;
      statHits.textContent = `${s.cache_hits} / ${s.cache_misses}`;
      statWorkers.textContent = `${s.active_workers} / ${s.concurrency}`;
    } catch {
      // Ignore transient polling errors
    }
  };

  streamBtn.addEventListener('click', async () => {
    const fmt = getSelectedFormat();
    if (!fmt) return;

    clearFeedback();
    streamBtn.disabled = true;
    streamBtn.textContent = 'Starting proxy…';

    try {
      await teardownPlayer();
      const concurrency = Number(concurrencySelect.value);
      const lookaheadMb = Number(lookaheadSelect.value);

      const resp = await fetch('/api/sessions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          url: fmt.url,
          stream_type: fmt.stream_type,
          headers: fmt.headers || {},
          audio_url: fmt.audio_url || null,
          audio_stream_type: fmt.audio_stream_type || null,
          audio_headers: fmt.audio_headers || {},
          width: fmt.width || null,
          height: fmt.height || null,
          tbr: fmt.tbr || null,
          concurrency,
          lookahead_mb: lookaheadMb,
          lookahead_segments: Math.max(6, Math.round(lookaheadMb / 3)),
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showFeedback(data.error || 'Failed to start stream session.', true);
        return;
      }

      activeSessionId = data.session_id;
      const streamUrl = data.stream_url;
      localStreamUrlInput.value = streamUrl;
      streamUrlBar.hidden = false;
      vlcHint.hidden = false;
      streamModeBadge.textContent = data.audio_stream_url
        ? 'MP4 + Audio Range Proxy'
        : data.stream_type === 'hls'
          ? 'HLS Parallel Prefetch'
          : 'MP4 Range Accelerator';
      streamModeBadge.hidden = false;
      startTranslateBtn.disabled = false;

      if (data.audio_stream_url) {
        syncAudio = new Audio(data.audio_stream_url);
        syncAudio.preload = 'auto';
        syncAudio.volume = userNormalVolume;
        syncAudio.muted = videoPlayer.muted;
        syncAudio.playbackRate = videoPlayer.playbackRate || 1;
      }

      if (data.stream_type === 'hls') {
        if (window.Hls && window.Hls.isSupported()) {
          activeHls = new window.Hls({
            maxBufferLength: 60,
            maxMaxBufferLength: 120,
          });
          activeHls.loadSource(streamUrl);
          activeHls.attachMedia(videoPlayer);
          activeHls.on(window.Hls.Events.MANIFEST_PARSED, () => {
            videoPlayer.play().catch(() => {});
          });
          activeHls.on(window.Hls.Events.ERROR, (_event, errData) => {
            if (!errData?.fatal) return;
            if (errData.type === window.Hls.ErrorTypes.NETWORK_ERROR) {
              activeHls?.startLoad();
            } else if (errData.type === window.Hls.ErrorTypes.MEDIA_ERROR) {
              activeHls?.recoverMediaError();
            } else {
              showFeedback(
                `HLS playback error (${errData.details || 'codec unsupported'}). Try another format (e.g. H.264) or copy the URL into VLC/MPV.`,
                true
              );
            }
          });
        } else if (videoPlayer.canPlayType('application/vnd.apple.mpegurl')) {
          videoPlayer.src = streamUrl;
          videoPlayer.play().catch(() => {});
        } else {
          showFeedback('HLS playback is unavailable in this browser; copy the URL into VLC or MPV.', true);
        }
      } else {
        videoPlayer.src = streamUrl;
        videoPlayer.play().catch(() => {});
      }

      await pollStats();
      statsTimer = setInterval(pollStats, 1000);
      videoFrame.focus({ preventScroll: true });
      announcer.textContent = 'Accelerated stream started.';
    } catch (err) {
      showFeedback(`Failed to start stream: ${err.message}`, true);
    } finally {
      streamBtn.disabled = false;
      streamBtn.textContent = 'Stream in Browser';
    }
  });

  // Live translation & dubbing orchestration
  const preloadDubAudio = async (cue) => {
    if (!enableDubChk.checked || dubBlobCache.has(cue.cue_id)) return;
    try {
      const resp = await fetch(cue.dub_url);
      if (!resp.ok) return;
      const blob = await resp.blob();
      if (activeTranslationId && !dubBlobCache.has(cue.cue_id)) {
        dubBlobCache.set(cue.cue_id, URL.createObjectURL(blob));
      }
    } catch {
      // On-demand fallback remains available
    }
  };

  const appendTranslatedCues = (newCues) => {
    if (!newCues || !newCues.length) return;
    translateEmptyHint.hidden = true;
    cuesList.hidden = false;
    const track = ensureLiveTrack();

    for (const cue of newCues) {
      if (cue.cue_id > lastCueId) lastCueId = cue.cue_id;
      allCues.push(cue);

      if (typeof window.VTTCue === 'function') {
        try {
          track.addCue(new window.VTTCue(cue.start, cue.end, cue.text));
        } catch {
          // Ignore malformed cue ranges
        }
      }

      const li = document.createElement('li');
      li.className = 'cue-item';

      const jumpBtn = document.createElement('button');
      jumpBtn.type = 'button';
      jumpBtn.className = 'cue-jump';
      jumpBtn.textContent = formatDuration(cue.start);
      jumpBtn.addEventListener('click', () => {
        videoPlayer.currentTime = cue.start;
        videoPlayer.play().catch(() => {});
      });

      const txt = document.createElement('span');
      txt.textContent = cue.text;

      li.append(jumpBtn, txt);
      cuesList.append(li);
      cueNodes.set(cue.cue_id, li);

      if (cue.dub_ready) {
        preloadDubAudio(cue);
      }
    }

    allCues.sort((a, b) => a.start - b.start);
  };

  const pollTranslationCues = async () => {
    if (!activeTranslationId) return;
    try {
      const resp = await fetch(`/api/translate/${activeTranslationId}/cues?after=${lastCueId}`);
      if (!resp.ok) return;
      const data = await resp.json();

      if (data.status === 'downloading_model') {
        translateStatusBadge.textContent = 'Downloading Whisper model…';
      } else if (data.status === 'translating') {
        translateStatusBadge.textContent = `Translating · up to ${formatDuration(data.translated_up_to)}`;
      } else if (data.status === 'idle') {
        translateStatusBadge.textContent = `Buffered · up to ${formatDuration(data.translated_up_to)}`;
      } else if (data.status === 'completed') {
        translateStatusBadge.textContent = 'Translation complete';
      } else if (data.status === 'failed') {
        translateStatusBadge.textContent = 'Error';
        showFeedback(`Translation error: ${data.error || 'Unknown failure'}`, true);
      } else {
        translateStatusBadge.textContent = data.status;
      }

      appendTranslatedCues(data.cues);
    } catch {
      // Ignore transient poll failures
    }
  };

  const syncDubAndActiveCue = async () => {
    const t = videoPlayer.currentTime;
    let currentCue = null;

    for (const cue of allCues) {
      if (t >= cue.start - 0.05 && t <= cue.end + 0.15) {
        currentCue = cue;
        break;
      }
    }

    if (currentCue && enableSubsChk.checked) {
      if (videoSubtitleOverlay.textContent !== currentCue.text || videoSubtitleOverlay.hidden) {
        const span = document.createElement('span');
        span.textContent = currentCue.text;
        videoSubtitleOverlay.replaceChildren(span);
        videoSubtitleOverlay.hidden = false;
      }
    } else if (!videoSubtitleOverlay.hidden) {
      videoSubtitleOverlay.hidden = true;
      videoSubtitleOverlay.replaceChildren();
    }

    const activeId = currentCue ? currentCue.cue_id : null;
    if (activeId !== lastHighlightedCueId) {
      if (lastHighlightedCueId !== null) {
        cueNodes.get(lastHighlightedCueId)?.classList.remove('is-active');
      }
      lastHighlightedCueId = activeId;
      if (activeId !== null) {
        const activeNode = cueNodes.get(activeId);
        if (activeNode) {
          activeNode.classList.add('is-active');
          // Scroll only the inner transcript container so the outer page never jumps away from the video
          const targetTop = Math.max(
            0,
            activeNode.offsetTop - liveCaptionBox.offsetTop - liveCaptionBox.clientHeight / 3
          );
          liveCaptionBox.scrollTo({ top: targetTop, behavior: 'smooth' });
        }
      }
    }

    if (!activeTranslationId || !enableDubChk.checked || videoPlayer.paused) {
      return;
    }

    // Preload next 2 upcoming cues
    const upcoming = allCues.filter((c) => c.start >= t && c.start <= t + 20).slice(0, 2);
    for (const up of upcoming) {
      preloadDubAudio(up);
    }

    if (currentCue && !spokenCueIds.has(currentCue.cue_id)) {
      spokenCueIds.add(currentCue.cue_id);
      activeDubCueId = currentCue.cue_id;

      // Duck original audio while English voice plays
      const duckRatio = Number(duckVolumeRange.value) / 100;
      applyPlayerVolume(Math.min(userNormalVolume, duckRatio));

      const srcUrl = dubBlobCache.get(currentCue.cue_id) || currentCue.dub_url;
      dubAudio.src = srcUrl;
      dubAudio.onloadedmetadata = () => {
        const slot = Math.max(1.0, currentCue.end - currentCue.start);
        if (dubAudio.duration > slot && Number.isFinite(dubAudio.duration)) {
          dubAudio.playbackRate = Math.min(1.4, (dubAudio.duration / slot) * videoPlayer.playbackRate);
        } else {
          dubAudio.playbackRate = videoPlayer.playbackRate;
        }
      };
      dubAudio.play().catch(() => {});
    }
  };

  dubAudio.addEventListener('ended', () => {
    activeDubCueId = null;
    applyPlayerVolume(userNormalVolume);
  });

  const updatePlayerChrome = () => {
    const dur = Number.isFinite(videoPlayer.duration) && videoPlayer.duration > 0 ? videoPlayer.duration : 0;
    const cur = videoPlayer.currentTime || 0;

    if (!isSeekingSlider) {
      seekSlider.max = String(dur || 100);
      seekSlider.value = String(dur ? cur : 0);
      syncSliderVars(seekSlider);
    }

    timeDisplay.textContent = `${formatDuration(cur)} / ${formatDuration(dur)}`;
    playPauseBtn.textContent = videoPlayer.paused ? '▶' : '⏸';
    videoFrame.classList.toggle('is-playing', !videoPlayer.paused);

    // Visualize buffered lookahead bar in timeline
    let bufferedEnd = 0;
    if (dur > 0 && videoPlayer.buffered && videoPlayer.buffered.length > 0) {
      for (let i = 0; i < videoPlayer.buffered.length; i += 1) {
        if (videoPlayer.buffered.start(i) <= cur + 1 && videoPlayer.buffered.end(i) > bufferedEnd) {
          bufferedEnd = videoPlayer.buffered.end(i);
        }
      }
      seekBuffered.style.width = `${Math.min(100, (bufferedEnd / dur) * 100).toFixed(2)}%`;
    } else {
      seekBuffered.style.width = '0%';
    }
  };

  const seekBy = (deltaSec) => {
    if (!videoPlayer.src && !activeHls) return;
    const dur = Number.isFinite(videoPlayer.duration) ? videoPlayer.duration : Infinity;
    const target = Math.max(0, Math.min(dur, (videoPlayer.currentTime || 0) + deltaSec));
    videoPlayer.currentTime = target;
    showSeekOsd(deltaSec);
    bumpControlsActive();
    updatePlayerChrome();
  };

  const togglePlayPause = () => {
    if (!videoPlayer.src && !activeHls) return;
    if (videoPlayer.paused) {
      videoPlayer.play().catch(() => {});
      showCenterOsd('▶ Play');
    } else {
      videoPlayer.pause();
      showCenterOsd('⏸ Pause');
    }
    bumpControlsActive();
  };

  const setUserVolume = (vol01) => {
    const clamped = Math.max(0, Math.min(1, vol01));
    userNormalVolume = clamped;
    applyPlayerMuted(clamped === 0);
    if (activeDubCueId === null) {
      applyPlayerVolume(clamped);
    } else {
      const duckRatio = Number(duckVolumeRange.value) / 100;
      applyPlayerVolume(Math.min(clamped, duckRatio));
    }
    volumeSlider.value = String(Math.round(clamped * 100));
    syncSliderVars(volumeSlider);
    muteBtn.textContent = videoPlayer.muted || clamped === 0 ? '🔇' : '🔊';
  };

  const toggleMute = () => {
    if (videoPlayer.muted || userNormalVolume === 0) {
      applyPlayerMuted(false);
      setUserVolume(userNormalVolume > 0 ? userNormalVolume : 0.8);
      showCenterOsd('🔊 Unmuted');
    } else {
      applyPlayerMuted(true);
      muteBtn.textContent = '🔇';
      volumeSlider.value = '0';
      syncSliderVars(volumeSlider);
      showCenterOsd('🔇 Muted');
    }
  };

  const setPseudoFullscreen = (enabled) => {
    videoFrame.classList.toggle('is-pseudo-fullscreen', enabled);
    document.body.classList.toggle('has-pseudo-fullscreen', enabled);
    fullscreenBtn.textContent = enabled ? '✕' : '⛶';
    fullscreenBtn.setAttribute('aria-pressed', enabled ? 'true' : 'false');
  };

  const toggleFullscreen = async () => {
    const inPseudo = videoFrame.classList.contains('is-pseudo-fullscreen');
    const inNativeDomFs = Boolean(document.fullscreenElement);

    // Desktop app path (pywebview WKWebView / WebView2)
    if (window.pywebview?.api?.toggle_fullscreen) {
      const wantFs = !inPseudo;
      setPseudoFullscreen(wantFs);
      try {
        await window.pywebview.api.toggle_fullscreen(wantFs);
      } catch {
        // Pseudo-fullscreen still fills the window even if OS fullscreen call is ignored
      }
      videoFrame.focus({ preventScroll: true });
      return;
    }

    // Standard browser Fullscreen API with pseudo-fullscreen fallback
    try {
      if (inNativeDomFs) {
        await document.exitFullscreen();
        setPseudoFullscreen(false);
        return;
      }
      if (inPseudo) {
        setPseudoFullscreen(false);
        return;
      }
      if (typeof videoFrame.requestFullscreen === 'function') {
        await videoFrame.requestFullscreen();
        return;
      }
    } catch {
      // Fall through to pseudo-fullscreen if browser rejects native fullscreen
    }
    setPseudoFullscreen(!inPseudo);
  };

  document.addEventListener('fullscreenchange', () => {
    const active = Boolean(document.fullscreenElement);
    fullscreenBtn.textContent = active ? '✕' : '⛶';
    fullscreenBtn.setAttribute('aria-pressed', active ? 'true' : 'false');
  });

  const toggleCaptions = () => {
    enableSubsChk.checked = !enableSubsChk.checked;
    enableSubsChk.dispatchEvent(new Event('change'));
    ccToggleBtn.setAttribute('aria-pressed', enableSubsChk.checked ? 'true' : 'false');
    showCenterOsd(enableSubsChk.checked ? 'CC On' : 'CC Off');
  };

  playPauseBtn.addEventListener('click', togglePlayPause);
  seekBackBtn.addEventListener('click', () => seekBy(-10));
  seekFwdBtn.addEventListener('click', () => seekBy(10));
  muteBtn.addEventListener('click', toggleMute);
  ccToggleBtn.addEventListener('click', toggleCaptions);
  fullscreenBtn.addEventListener('click', toggleFullscreen);
  pipBtn.addEventListener('click', async () => {
    try {
      if (document.pictureInPictureElement) {
        await document.exitPictureInPicture();
      } else if (videoPlayer.readyState >= 1) {
        await videoPlayer.requestPictureInPicture();
      }
    } catch {
      // Ignore PiP failure
    }
  });

  seekSlider.addEventListener('input', () => {
    isSeekingSlider = true;
    syncSliderVars(seekSlider);
    const dur = Number.isFinite(videoPlayer.duration) ? videoPlayer.duration : 0;
    timeDisplay.textContent = `${formatDuration(Number(seekSlider.value))} / ${formatDuration(dur)}`;
  });

  seekSlider.addEventListener('change', () => {
    videoPlayer.currentTime = Number(seekSlider.value);
    isSeekingSlider = false;
    updatePlayerChrome();
  });

  volumeSlider.addEventListener('input', () => {
    setUserVolume(Number(volumeSlider.value) / 100);
  });

  speedSelect.addEventListener('change', () => {
    const rate = Number(speedSelect.value) || 1;
    videoPlayer.playbackRate = rate;
    showCenterOsd(`${rate}x`);
  });

  videoFrame.addEventListener('mousemove', bumpControlsActive);

  videoPlayer.addEventListener('click', () => {
    clearTimeout(clickToggleTimer);
    clickToggleTimer = setTimeout(() => {
      togglePlayPause();
    }, 200);
  });

  videoPlayer.addEventListener('dblclick', (event) => {
    clearTimeout(clickToggleTimer);
    const rect = videoPlayer.getBoundingClientRect();
    const relX = (event.clientX - rect.left) / Math.max(1, rect.width);
    if (relX < 0.35) {
      seekBy(-10);
    } else if (relX > 0.65) {
      seekBy(10);
    } else {
      toggleFullscreen();
    }
  });

  // Global keyboard shortcuts when a stream is loaded and user isn't typing in a text field
  document.addEventListener('keydown', (event) => {
    const target = event.target;
    const isTextInput =
      target instanceof HTMLTextAreaElement ||
      (target instanceof HTMLInputElement && target.type !== 'range' && target.type !== 'checkbox') ||
      (target instanceof HTMLSelectElement && target !== speedSelect) ||
      target?.isContentEditable;

    if (isTextInput || event.metaKey || event.ctrlKey || event.altKey) {
      return;
    }

    if (!videoPlayer.src && !activeHls) {
      return;
    }

    const key = event.key;
    if (key === 'ArrowLeft' || key === 'j' || key === 'J') {
      event.preventDefault();
      seekBy(-10);
    } else if (key === 'ArrowRight' || key === 'l' || key === 'L') {
      event.preventDefault();
      seekBy(10);
    } else if (key === ' ' || key === 'k' || key === 'K') {
      // Avoid hijacking Space when focused on another button
      if (key === ' ' && target instanceof HTMLButtonElement && target !== playPauseBtn) {
        return;
      }
      event.preventDefault();
      togglePlayPause();
    } else if (key === 'ArrowUp') {
      event.preventDefault();
      setUserVolume(userNormalVolume + 0.1);
      showCenterOsd(`🔊 ${Math.round(userNormalVolume * 100)}%`);
    } else if (key === 'ArrowDown') {
      event.preventDefault();
      setUserVolume(userNormalVolume - 0.1);
      showCenterOsd(`🔊 ${Math.round(userNormalVolume * 100)}%`);
    } else if (key === 'm' || key === 'M') {
      event.preventDefault();
      toggleMute();
    } else if (key === 'f' || key === 'F') {
      event.preventDefault();
      toggleFullscreen();
    } else if (key === 'Escape' && videoFrame.classList.contains('is-pseudo-fullscreen')) {
      event.preventDefault();
      toggleFullscreen();
    } else if (key === 'c' || key === 'C') {
      event.preventDefault();
      toggleCaptions();
    } else if (key === '>' || key === '<') {
      event.preventDefault();
      const opts = [...speedSelect.options].map((o) => Number(o.value));
      const idx = opts.indexOf(Number(speedSelect.value));
      const nextIdx = key === '>' ? Math.min(opts.length - 1, idx + 1) : Math.max(0, idx - 1);
      speedSelect.value = String(opts[nextIdx]);
      videoPlayer.playbackRate = opts[nextIdx];
      showCenterOsd(`${opts[nextIdx]}x`);
    } else if (/^[0-9]$/.test(key) && Number.isFinite(videoPlayer.duration)) {
      event.preventDefault();
      const pct = Number(key) * 0.1;
      videoPlayer.currentTime = videoPlayer.duration * pct;
      showCenterOsd(`${Number(key) * 10}%`);
    }
  });

  videoPlayer.addEventListener('volumechange', () => {
    // Track user's preferred baseline volume when dubbing isn't actively ducking it
    if (activeDubCueId === null) {
      userNormalVolume = videoPlayer.volume;
    }
  });

  videoPlayer.addEventListener('loadedmetadata', updatePlayerChrome);
  videoPlayer.addEventListener('progress', updatePlayerChrome);

  videoPlayer.addEventListener('timeupdate', () => {
    updatePlayerChrome();
    if (syncAudio && !videoPlayer.paused && syncAudio.readyState >= 2) {
      const drift = Math.abs((syncAudio.currentTime || 0) - (videoPlayer.currentTime || 0));
      if (drift > 0.25) {
        syncAudio.currentTime = videoPlayer.currentTime || 0;
      }
      if (syncAudio.paused) {
        syncAudio.play().catch(() => {});
      }
    }
    syncDubAndActiveCue();
  });

  videoPlayer.addEventListener('ratechange', () => {
    if (syncAudio) {
      syncAudio.playbackRate = videoPlayer.playbackRate || 1;
    }
  });

  videoPlayer.addEventListener('waiting', () => {
    if (syncAudio) {
      syncAudio.pause();
    }
  });

  videoPlayer.addEventListener('playing', () => {
    if (syncAudio) {
      syncAudio.currentTime = videoPlayer.currentTime || 0;
      syncAudio.playbackRate = videoPlayer.playbackRate || 1;
      syncAudio.play().catch(() => {});
    }
  });

  videoPlayer.addEventListener('pause', () => {
    if (syncAudio) {
      syncAudio.pause();
    }
    dubAudio.pause();
    applyPlayerVolume(userNormalVolume);
    updatePlayerChrome();
  });

  videoPlayer.addEventListener('play', () => {
    if (syncAudio) {
      syncAudio.currentTime = videoPlayer.currentTime || 0;
      syncAudio.playbackRate = videoPlayer.playbackRate || 1;
      syncAudio.play().catch(() => {});
    }
    if (activeDubCueId !== null && enableDubChk.checked && dubAudio.src && !dubAudio.ended) {
      dubAudio.play().catch(() => {});
    }
    updatePlayerChrome();
    bumpControlsActive();
  });

  videoPlayer.addEventListener('seeked', () => {
    if (syncAudio) {
      syncAudio.currentTime = videoPlayer.currentTime || 0;
    }
    dubAudio.pause();
    activeDubCueId = null;
    applyPlayerVolume(userNormalVolume);
    const t = videoPlayer.currentTime;
    // Allow future cues from the seeked point onward to speak again
    for (const cue of allCues) {
      if (cue.end >= t) {
        spokenCueIds.delete(cue.cue_id);
      }
    }
    if (activeTranslationId) {
      fetch(`/api/translate/${activeTranslationId}/state`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ seek_sec: t }),
      }).catch(() => {});
    }
  });

  enableSubsChk.addEventListener('change', () => {
    ccToggleBtn.setAttribute('aria-pressed', enableSubsChk.checked ? 'true' : 'false');
    if (!enableSubsChk.checked) {
      videoSubtitleOverlay.hidden = true;
      videoSubtitleOverlay.replaceChildren();
    } else {
      syncDubAndActiveCue();
    }
  });

  enableDubChk.addEventListener('change', () => {
    if (!enableDubChk.checked) {
      dubAudio.pause();
      activeDubCueId = null;
      applyPlayerVolume(userNormalVolume);
    }
    if (activeTranslationId) {
      fetch(`/api/translate/${activeTranslationId}/state`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ dubbing_enabled: enableDubChk.checked }),
      }).catch(() => {});
    }
  });

  voiceSelect.addEventListener('change', () => {
    for (const blobUrl of dubBlobCache.values()) {
      URL.revokeObjectURL(blobUrl);
    }
    dubBlobCache.clear();
    if (activeTranslationId) {
      fetch(`/api/translate/${activeTranslationId}/state`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ voice_id: voiceSelect.value }),
      }).catch(() => {});
    }
  });

  duckVolumeRange.addEventListener('input', () => {
    duckVolumeVal.textContent = `${duckVolumeRange.value}%`;
    if (activeDubCueId !== null) {
      applyPlayerVolume(Math.min(userNormalVolume, Number(duckVolumeRange.value) / 100));
    }
  });

  startTranslateBtn.addEventListener('click', async () => {
    if (!activeSessionId) return;
    startTranslateBtn.disabled = true;
    try {
      await teardownTranslation();
      const resp = await fetch('/api/translate', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: activeSessionId,
          source_lang: sourceLangSelect.value,
          model: modelSelect.value,
          voice_id: voiceSelect.value,
          dubbing_enabled: enableDubChk.checked,
          duration: currentResolved?.duration || null,
          start_time: videoPlayer.currentTime || 0,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showFeedback(data.error || 'Failed to start live translation.', true);
        return;
      }

      activeTranslationId = data.translation_id;
      stopTranslateBtn.hidden = false;
      exportVttLink.href = `/api/translate/${activeTranslationId}/subtitles.vtt`;
      exportSrtLink.href = `/api/translate/${activeTranslationId}/subtitles.srt`;
      exportVttLink.hidden = false;
      exportSrtLink.hidden = false;

      ensureLiveTrack();
      translateStatusBadge.textContent = 'Starting Whisper…';
      translatePollTimer = setInterval(pollTranslationCues, 1500);
      playheadSyncTimer = setInterval(() => {
        if (!activeTranslationId) return;
        fetch(`/api/translate/${activeTranslationId}/state`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ playhead_sec: videoPlayer.currentTime || 0 }),
        }).catch(() => {});
      }, 2500);
      await pollTranslationCues();
      announcer.textContent = 'Live English translation started.';
    } catch (err) {
      showFeedback(`Translation error: ${err.message}`, true);
    } finally {
      startTranslateBtn.disabled = !activeSessionId;
    }
  });

  stopTranslateBtn.addEventListener('click', async () => {
    await teardownTranslation();
    announcer.textContent = 'Live English translation stopped.';
  });

  const wireDesktopSubtitleSave = (linkEl, fmt) => {
    linkEl.addEventListener('click', (event) => {
      if (activeTranslationId && window.pywebview?.api?.save_subtitles) {
        event.preventDefault();
        window.pywebview.api.save_subtitles(activeTranslationId, fmt);
      }
    });
  };
  wireDesktopSubtitleSave(exportVttLink, 'vtt');
  wireDesktopSubtitleSave(exportSrtLink, 'srt');

  copyUrlBtn.addEventListener('click', async () => {
    if (!localStreamUrlInput.value) return;
    try {
      await navigator.clipboard.writeText(localStreamUrlInput.value);
      copyUrlBtn.textContent = 'Copied!';
      announcer.textContent = 'Local stream URL copied to clipboard.';
      setTimeout(() => {
        copyUrlBtn.textContent = 'Copy URL for VLC / MPV';
      }, 1500);
    } catch {
      localStreamUrlInput.select();
    }
  });

  const renderDownloads = (jobs) => {
    if (!jobs || jobs.length === 0) {
      downloadsEmpty.hidden = false;
      downloadsList.hidden = true;
      return;
    }

    downloadsEmpty.hidden = true;
    downloadsList.hidden = false;
    downloadsList.replaceChildren();

    for (const job of jobs) {
      const li = document.createElement('li');
      li.className = 'download-item';

      const top = document.createElement('div');
      top.className = 'download-top';

      const nameEl = document.createElement('strong');
      nameEl.textContent = job.filename;
      top.append(nameEl);

      const statusBadge = document.createElement('span');
      statusBadge.className = 'badge';
      statusBadge.textContent = job.status;
      top.append(statusBadge);
      li.append(top);

      const progress = document.createElement('progress');
      progress.max = 100;
      if (job.progress_pct != null) {
        progress.value = job.progress_pct;
      }
      li.append(progress);

      const meta = document.createElement('div');
      meta.className = 'download-meta';

      const pctText = job.progress_pct != null ? `${job.progress_pct}%` : 'Working…';
      const sizeText = job.total_bytes
        ? `${formatBytes(job.downloaded_bytes)} / ${formatBytes(job.total_bytes)}`
        : job.segments_total
          ? `${job.segments_done} / ${job.segments_total} segments (${formatBytes(job.downloaded_bytes)})`
          : formatBytes(job.downloaded_bytes);

      const infoSpan = document.createElement('span');
      infoSpan.textContent = `${pctText} · ${sizeText} · ${formatSpeed(job.speed_bps)}`;
      meta.append(infoSpan);

      if (job.eta_seconds != null && job.status === 'downloading') {
        const etaSpan = document.createElement('span');
        etaSpan.textContent = `ETA ${job.eta_seconds}s`;
        meta.append(etaSpan);
      }

      if (job.error) {
        const errSpan = document.createElement('span');
        errSpan.textContent = `Error: ${job.error}`;
        meta.append(errSpan);
      }

      if (job.status === 'downloading' || job.status === 'queued') {
        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'btn-secondary';
        cancelBtn.textContent = 'Cancel';
        cancelBtn.addEventListener('click', async () => {
          await fetch(`/api/downloads/${job.job_id}/cancel`, { method: 'POST' });
          await pollDownloads();
        });
        meta.append(cancelBtn);
      }

      li.append(meta);
      downloadsList.append(li);
    }
  };

  const pollDownloads = async () => {
    try {
      const resp = await fetch('/api/downloads');
      if (!resp.ok) return;
      const data = await resp.json();
      renderDownloads(data.jobs);
    } catch {
      // Ignore transient errors
    }
  };

  downloadBtn.addEventListener('click', async () => {
    const fmt = getSelectedFormat();
    if (!fmt || !currentResolved) return;

    downloadBtn.disabled = true;
    try {
      const resp = await fetch('/api/downloads', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title: currentResolved.title,
          url: fmt.url,
          stream_type: fmt.stream_type,
          headers: fmt.headers || {},
          audio_url: fmt.audio_url || null,
          audio_stream_type: fmt.audio_stream_type || null,
          audio_headers: fmt.audio_headers || {},
          ext: fmt.ext || 'mp4',
          concurrency: Number(concurrencySelect.value),
        }),
      });
      const data = await resp.json();
      if (!resp.ok) {
        showFeedback(data.error || 'Could not start download.', true);
        return;
      }
      showFeedback(`Download started: ${data.job.filename}`);
      await pollDownloads();
    } catch (err) {
      showFeedback(`Download failed to start: ${err.message}`, true);
    } finally {
      downloadBtn.disabled = false;
    }
  });

  checkHealth();
  pollDownloads();
  setInterval(pollDownloads, 1000);
})();

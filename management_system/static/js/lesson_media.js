/* Shared student lesson media initialization.
 * Video.js owns the transport for audio and video where HLS is not native.
 * Safari/iOS keeps the browser's native HLS controls as the compatibility
 * path, and failed initialization always falls back to those controls.
 */
(function () {
    'use strict';

    const translations = window.lessonMediaTranslations || {};

    const pdfAssets = window.pdfViewerAssets || {};
    const PDF_WORKER_SRC = pdfAssets.workerSrc || '/static/vendor/pdfjs/3.11.174/pdf.worker.min.js';
    const PDF_CMAP_URL = pdfAssets.cMapUrl || '/static/vendor/pdfjs/3.11.174/cmaps/';
    const PDF_STANDARD_FONT_URL = pdfAssets.standardFontDataUrl || '/static/vendor/pdfjs/3.11.174/standard_fonts/';

    function ensurePdfWorker() {
        try {
            if (window.pdfjsLib?.GlobalWorkerOptions) {
                // Set unconditionally before every document load so no
                // navigation/swap ordering can leave workerSrc empty.
                pdfjsLib.GlobalWorkerOptions.workerSrc = PDF_WORKER_SRC;
            } else if (!window.pdfjsLib) {
                console.error('PDF viewer library is unavailable.');
            }
        } catch (_) {
            // Worker setup is best-effort; rendering still attempts without it.
        }
    }

    function pdfDocumentOptions(url) {
        ensurePdfWorker();
        return {
            url,
            cMapUrl: PDF_CMAP_URL,
            cMapPacked: true,
            standardFontDataUrl: PDF_STANDARD_FONT_URL,
            useSystemFonts: true,
        };
    }

    function translate(key, fallback) {
        return translations[key] || (typeof gettext === 'function' ? gettext(fallback) : fallback);
    }

    // Edge-gate tokens live in memory only. Video.js VHS requests the
    // /g/<token>/...ts paths written into the authorized manifest; after a gate
    // rotation those paths still carry the previous token, so the request hook
    // swaps in the token this page currently holds. Manifests (.m3u8) are never
    // rewritten.
    const GATE_TOKEN_RE = /^[A-Za-z0-9_-]{16}$/;
    const GATE_SEGMENT_RE = /^(.*\/g\/)([A-Za-z0-9_-]{16})(\/[^?#]*\.ts)$/i;
    const gateOrigins = new Set();
    const knownGateTokens = [];
    let heldGateToken = '';

    function isKnownGateToken(token) {
        return knownGateTokens.includes(token);
    }

    function pageOrigin() {
        try {
            return window.location?.href ? new URL(window.location.href).origin : null;
        } catch (_) {
            return null;
        }
    }

    function gateSegmentRequest(rawUri) {
        if (typeof rawUri !== 'string' || !rawUri) return null;
        let parsed;
        try {
            parsed = new URL(rawUri, window.location?.href || undefined);
        } catch (_) {
            return null;
        }
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
        const match = parsed.pathname.match(GATE_SEGMENT_RE);
        if (!match) return null;
        return {parsed, prefix: match[1], token: match[2], suffix: match[3]};
    }

    function rewriteGateSegmentUrl(rawUri) {
        if (!heldGateToken) return rawUri;
        const request = gateSegmentRequest(rawUri);
        if (!request) return rawUri;
        const origin = request.parsed.origin;
        if (origin !== pageOrigin() && !gateOrigins.has(origin)) {
            // The authorized manifest is the only source of these requests. A
            // request that carries a token this page has held teaches us the
            // media-edge origin, which is a different host from the application
            // by design. URLs on any other cross-origin host are left untouched.
            if (!isKnownGateToken(request.token)) return rawUri;
            gateOrigins.add(origin);
        }
        if (request.token === heldGateToken) return rawUri;
        const path = `${request.prefix}${heldGateToken}${request.suffix}`;
        if (/^[a-z][a-z0-9+.-]*:/i.test(rawUri)) {
            return `${origin}${path}${request.parsed.search}${request.parsed.hash}`;
        }
        if (rawUri.startsWith('//')) {
            return `${request.parsed.protocol}//${request.parsed.host}${path}${request.parsed.search}${request.parsed.hash}`;
        }
        if (rawUri.startsWith('/')) {
            return `${path}${request.parsed.search}${request.parsed.hash}`;
        }
        return `${origin}${path}${request.parsed.search}${request.parsed.hash}`;
    }

    function gateBeforeRequest(options) {
        if (!options || typeof options !== 'object') return options;
        const rewritten = rewriteGateSegmentUrl(options.uri);
        if (rewritten !== options.uri) options.uri = rewritten;
        return options;
    }
    gateBeforeRequest.__lessonMediaGateHook = true;

    function installGateXhrHook() {
        const xhr = window.videojs?.Vhs?.xhr;
        if (!xhr || xhr.beforeRequest?.__lessonMediaGateHook) return;
        xhr.beforeRequest = gateBeforeRequest;
    }

    function rememberGateToken(value) {
        heldGateToken = typeof value === 'string' && GATE_TOKEN_RE.test(value) ? value : '';
        if (heldGateToken) {
            if (!knownGateTokens.includes(heldGateToken)) {
                knownGateTokens.push(heldGateToken);
                // Bound the history; it only needs to cover manifests fetched
                // before a rotation.
                if (knownGateTokens.length > 8) knownGateTokens.shift();
            }
            installGateXhrHook();
        }
        return heldGateToken || null;
    }

    function isNativeHls(media) {
        if (!media || typeof media.canPlayType !== 'function') return false;
        return Boolean(
            media.canPlayType('application/vnd.apple.mpegurl')
            || media.canPlayType('application/x-mpegURL')
        );
    }

    function isVideo(media) {
        return media?.tagName?.toLowerCase() === 'video';
    }

    function mediaErrorStatus(error) {
        return Number(
            error?.status
            || error?.statusCode
            || error?.response?.status
            || error?.response?.code
            || error?.xhr?.status
        );
    }

    function mediaWrapper(media) {
        return media?.closest?.('.sd-live-player') || media?.parentElement || null;
    }

    function clearMediaReloaderTimer(media) {
        if (media?._mediaReloaderTimeoutId) {
            window.clearTimeout(media._mediaReloaderTimeoutId);
            media._mediaReloaderTimeoutId = null;
        }
    }

    function showMediaReloader(media, mode = 'reloading') {
        clearMediaReloaderTimer(media);
        const wrapper = mediaWrapper(media);
        if (!wrapper) return;
        wrapper.dataset.mediaReloadState = mode;
        let overlay = wrapper.querySelector('.media-reload-overlay');
        if (!overlay) {
            overlay = document.createElement('div');
            overlay.className = 'media-reload-overlay';
            overlay.setAttribute('role', 'status');
            overlay.setAttribute('aria-live', 'polite');
            wrapper.appendChild(overlay);
        }
        overlay.replaceChildren();
        if (mode === 'failed') {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'media-reload-retry';
            button.textContent = translate('retry', 'Retry');
            button.addEventListener('click', () => requestMediaRefresh(media, { force: true }));
            overlay.appendChild(button);
        } else {
            const spinner = document.createElement('div');
            spinner.className = 'media-reload-spinner';
            spinner.setAttribute('aria-hidden', 'true');
            const label = document.createElement('span');
            label.className = 'media-reload-label';
            label.textContent = translate('reloading', 'Loading...');
            overlay.appendChild(spinner);
            overlay.appendChild(label);
        }
        wrapper.classList.add('is-media-reloading');
    }

    function showMediaRetryPrompt(media) {
        clearMediaReloaderTimer(media);
        showMediaReloader(media, 'failed');
    }

    function hideMediaReloader(media) {
        clearMediaReloaderTimer(media);
        const wrapper = mediaWrapper(media);
        if (!wrapper) return;
        wrapper.classList.remove('is-media-reloading');
        delete wrapper.dataset.mediaReloadState;
        const overlay = wrapper.querySelector('.media-reload-overlay');
        if (overlay) overlay.remove();
    }

    function requestMediaRefresh(media, { force = false } = {}) {
        const source = media?.querySelector('source');
        const url = media?._mediaSourceUrl || source?.src || '';
        if (!media) return;
        const now = Date.now();
        if (
            !force
            && media._lastRefreshRequestUrl === url
            && now - (media._lastRefreshRequestAt || 0) < 1200
        ) {
            return;
        }
        media._lastRefreshRequestUrl = url;
        media._lastRefreshRequestAt = now;
        // Playback can outlive a signed segment or R2 URL. Swap in a fresh
        // viewing session behind a spinner instead of surfacing an error.
        showMediaReloader(media, 'reloading');
        media.dispatchEvent(new CustomEvent('media-auth-expired', {
            bubbles: true,
            detail: {element: media, sourceUrl: url, force: Boolean(force)},
        }));
    }

    function handleMediaError(media, player) {
        const error = player?.error?.() || media?.error;
        if (!error || error?.code === 1) return;
        const status = mediaErrorStatus(error);
        // Video.js/VHS surfaces failed 302 -> R2 segment or manifest fetches as
        // 401/403/5xx, status 0 network errors, or MEDIA_ERR_NETWORK (2) /
        // MEDIA_ERR_DECODE (3) / MEDIA_ERR_SRC_NOT_SUPPORTED (4).
        if (
            status === 401
            || status === 403
            || status === 404
            || status === 408
            || status === 410
            || status === 429
            || status >= 500
            || status === 0
            || Number.isNaN(status)
            || error.code === 2
            || error.code === 3
            || error.code === 4
        ) {
            requestMediaRefresh(media);
        }
    }

    function registerVideoJsLanguage() {
        if (!window.videojs || typeof videojs.addLanguage !== 'function') return;
        const language = translations.language || 'en';
        videojs.addLanguage(language, {
            Play: translate('play', 'Play'),
            Pause: translate('pause', 'Pause'),
            Mute: translate('mute', 'Mute'),
            Unmute: translate('unmute', 'Unmute'),
            Fullscreen: translate('fullscreen', 'Enter fullscreen'),
            'Exit Fullscreen': translate('exitFullscreen', 'Exit fullscreen'),
            'Playback Rate': translate('playbackRate', 'Playback speed'),
            'Rewind 10 Seconds': translate('rewind', 'Rewind 10 seconds'),
            'Forward 10 Seconds': translate('forward', 'Forward 10 seconds'),
        });
    }

    function nativeFallback(media, url) {
        if (!media || !url) return;
        media.classList.remove('video-js', 'vjs-theme-city');
        media.controls = true;
        media._mediaSourceUrl = url;
        media.src = url;
        media.load();
    }

    function armPlaybackRestore(media, preservePosition) {
        if (!preservePosition || !media) return null;
        const rawTime = Number.isFinite(media.currentTime) && media.currentTime > 0
            ? media.currentTime
            : Number(media._lastKnownTime);
        const currentTime = Number.isFinite(rawTime) && rawTime > 0 ? rawTime : 0;
        const wasPlaying = (!media.paused && !media.ended) || Boolean(media._wasActivelyPlaying);
        let restored = false;
        const restore = () => {
            if (restored) return;
            restored = true;
            media.removeEventListener('loadedmetadata', restore);
            try {
                const player = media.player;
                if (currentTime > 0) {
                    if (player && typeof player.currentTime === 'function') {
                        player.currentTime(currentTime);
                    } else {
                        media.currentTime = currentTime;
                    }
                }
                if (wasPlaying) {
                    const playResult = player && typeof player.play === 'function'
                        ? player.play()
                        : media.play();
                    if (playResult?.catch) playResult.catch(() => {});
                }
            } catch (_) {
                // The source may still be changing; the next media error can refresh it again.
            }
        };
        media.addEventListener('loadedmetadata', restore);
        window.setTimeout(restore, 1500);
        return restore;
    }

    function withoutGateRefreshParam(rawUrl) {
        const value = String(rawUrl || '');
        const hashIndex = value.indexOf('#');
        const hash = hashIndex >= 0 ? value.slice(hashIndex) : '';
        const base = hashIndex >= 0 ? value.slice(0, hashIndex) : value;
        const queryIndex = base.indexOf('?');
        if (queryIndex < 0) return value;
        const path = base.slice(0, queryIndex);
        const query = base.slice(queryIndex + 1);
        if (!query) return value;
        const kept = query.split('&').filter(pair => {
            if (!pair) return false;
            try {
                return decodeURIComponent(pair.split('=')[0] || '') !== '_gate_refresh';
            } catch (_) {
                return true;
            }
        });
        return `${path}${kept.length ? `?${kept.join('&')}` : ''}${hash}`;
    }

    function refreshNativeGateSource(media, token) {
        if (!media || !token || media._gateRefreshInProgress || media.error) return;
        if (!isNativeHls(media)) return;
        const source = media.querySelector('source');
        const canonicalUrl = withoutGateRefreshParam(media._mediaSourceUrl || source?.src || '');
        if (!canonicalUrl) return;
        const rawPosition = Number.isFinite(media.currentTime) && media.currentTime > 0
            ? media.currentTime
            : Number(media._lastKnownTime);
        const previousPosition = Number.isFinite(rawPosition) && rawPosition > 0 ? rawPosition : 0;
        const wasPlaying = (!media.paused && !media.ended) || Boolean(media._wasActivelyPlaying);
        const separator = canonicalUrl.includes('?') ? '&' : '?';
        const refreshUrl = `${canonicalUrl}${separator}_gate_refresh=${encodeURIComponent(token)}`;

        media._gateRefreshInProgress = true;
        media._mediaSourceUrl = canonicalUrl;
        let timerId = null;
        const cleanup = () => {
            media.removeEventListener('loadedmetadata', onLoadedMetadata);
            media.removeEventListener('error', onRefreshError);
            if (timerId !== null) {
                window.clearTimeout(timerId);
                timerId = null;
            }
            media._gateRefreshCleanup = null;
        };
        const finish = () => {
            cleanup();
            media._gateRefreshInProgress = false;
        };
        const onRefreshError = () => finish();
        const onLoadedMetadata = () => {
            cleanup();
            media._mediaSourceUrl = canonicalUrl;
            // Reassigning media.src here would start a second load and reset
            // playback; restoring the <source> child keeps later recovery on the
            // canonical session URL while the already-loaded stream continues.
            if (source) source.src = canonicalUrl;
            const seekTarget = Math.max(0, previousPosition - 2);
            try {
                const player = media.player;
                if (player && typeof player.currentTime === 'function') player.currentTime(seekTarget);
                else media.currentTime = seekTarget;
                if (wasPlaying) {
                    const playback = player && typeof player.play === 'function'
                        ? player.play()
                        : media.play();
                    if (playback?.catch) playback.catch(() => {});
                }
            } catch (_) {
                // The existing media error/recovery path handles a failed load.
            }
            media._gateRefreshInProgress = false;
        };
        media._gateRefreshCleanup = () => {
            cleanup();
            media._gateRefreshInProgress = false;
        };
        media.addEventListener('loadedmetadata', onLoadedMetadata);
        media.addEventListener('error', onRefreshError);
        timerId = window.setTimeout(() => {
            if (media._gateRefreshInProgress) finish();
        }, 15000);
        if (source) source.src = refreshUrl;
        media.src = refreshUrl;
        if (typeof media.load === 'function') media.load();
    }

    function handleGateRefresh(media, event) {
        const detail = event?.detail || {};
        if (!media || (detail.element && detail.element !== media)) return;
        const token = rememberGateToken(detail.token);
        if (!token) return;
        const previousToken = media._gateToken || '';
        media._gateToken = token;
        const changed = detail.tokenChanged === true
            || (detail.tokenChanged !== false && token !== previousToken);
        if (!changed) return;
        refreshNativeGateSource(media, token);
    }

    function videoJsOptions(media) {
        const controls = [
            'playToggle',
            'volumePanel',
            'currentTimeDisplay',
            'timeDivider',
            'durationDisplay',
            'progressControl',
            'playbackRateMenuButton',
        ];
        if (isVideo(media)) controls.push('fullscreenToggle');
        return {
            controls: true,
            fluid: isVideo(media),
            responsive: isVideo(media),
            preload: 'auto',
            playbackRates: [0.75, 1, 1.25, 1.5, 2],
            language: translations.language || 'en',
            userActions: { hotkeys: true },
            html5: {
                vhs: { overrideNative: true },
                nativeAudioTracks: false,
                nativeVideoTracks: false,
            },
            controlBar: { children: controls },
        };
    }

    function initializeVideoJs(media, url, preservePosition = false) {
        if (!media || !url) return null;
        if (!window.videojs || typeof videojs !== 'function') {
            nativeFallback(media, url);
            return null;
        }

        media.classList.add('video-js', 'vjs-theme-city');
        try {
            const player = media.player || videojs(media, videoJsOptions(media));
            player.controls(true);
            if (typeof player.error === 'function') player.error(null);
            player.src({ src: url, type: 'application/x-mpegURL' });
            if (typeof player.seekButtons === 'function') {
                player.seekButtons({ forward: 10, back: 10 });
            }
            if (!player._lessonMediaErrorBound) {
                player._lessonMediaErrorBound = true;
                player.on('error', () => handleMediaError(media, player));
            }
            media._mediaSourceUrl = url;
            return player;
        } catch (error) {
            console.warn('Video.js initialization failed; using native controls.', error);
            const player = media.player;
            if (player && typeof player.dispose === 'function') player.dispose();
            nativeFallback(media, url);
            return null;
        }
    }

    function disposeMedia(media) {
        clearMediaReloaderTimer(media);
        media._mediaErrorCleanup?.();
        media._gateRefreshCleanup?.();
        media._gateRefreshCleanup = null;
        media._gateToken = null;
        media._gateRefreshInProgress = false;
        const player = media.player;
        if (player && typeof player.dispose === 'function') player.dispose();
        media._mediaSourceUrl = null;
        media._lastRefreshRequestUrl = null;
        media._lessonMediaInitialized = false;
    }

    function disposeVideoJsPlayers(container) {
        container.querySelectorAll('video, audio').forEach(disposeMedia);
    }

    function attachMediaSource(media, url, preservePosition = false, forceReload = false) {
        const source = media?.querySelector('source');
        if (!media || !source || !url) return;
        if (media._mediaSourceUrl === url && !forceReload) return;
        // A fresh authorized session source supersedes a pending native gate reload.
        media._gateRefreshCleanup?.();
        media._lastRefreshRequestUrl = null;
        armPlaybackRestore(media, preservePosition);
        source.src = url;

        if (isNativeHls(media)) {
            nativeFallback(media, url);
            return;
        }

        initializeVideoJs(media, url, preservePosition);
    }

    function initializeMediaElement(media) {
        if (!media || media._lessonMediaInitialized) return;
        media._lessonMediaInitialized = true;
        media.controls = true;
        media.setAttribute('controlsList', 'nodownload');

        const errorHandler = () => handleMediaError(media, media.player);
        const timeHandler = () => {
            if (!media.seeking && Number.isFinite(media.currentTime) && media.currentTime > 0) {
                media._lastKnownTime = media.currentTime;
            }
        };
        const playHandler = () => { media._wasActivelyPlaying = true; };
        const pauseHandler = () => {
            const wrapper = mediaWrapper(media);
            if (!media.error && !media.player?.error?.() && !wrapper?.classList.contains('is-media-reloading')) {
                media._wasActivelyPlaying = false;
            }
        };
        const endedHandler = () => { media._wasActivelyPlaying = false; };
        const gateHandler = event => handleGateRefresh(media, event);
        media.addEventListener('error', errorHandler);
        media.addEventListener('timeupdate', timeHandler);
        media.addEventListener('play', playHandler);
        media.addEventListener('playing', playHandler);
        media.addEventListener('pause', pauseHandler);
        media.addEventListener('ended', endedHandler);
        media.addEventListener('media-gate-refresh', gateHandler);
        media._mediaErrorCleanup = () => {
            media.removeEventListener('error', errorHandler);
            media.removeEventListener('timeupdate', timeHandler);
            media.removeEventListener('play', playHandler);
            media.removeEventListener('playing', playHandler);
            media.removeEventListener('pause', pauseHandler);
            media.removeEventListener('ended', endedHandler);
            media.removeEventListener('media-gate-refresh', gateHandler);
            media._gateRefreshCleanup?.();
            media._gateRefreshCleanup = null;
            media._gateRefreshInProgress = false;
            delete media._mediaErrorCleanup;
        };

        const source = media.querySelector('source');
        if (source?.src) attachMediaSource(media, source.src);
    }

    async function initializePdfViewer(viewer) {
        if (!viewer || viewer._pdfInitializing) return;

        const canvas = viewer.querySelector('.pdf-canvas');
        const stage = viewer.querySelector('.pdf-stage');
        const pageInfo = viewer.querySelector('.page-info');
        const prevBtn = viewer.querySelector('.prev');
        const nextBtn = viewer.querySelector('.next');
        const zoomOutBtn = viewer.querySelector('.pdf-zoom-out');
        const zoomInBtn = viewer.querySelector('.pdf-zoom-in');
        const fitWidthBtn = viewer.querySelector('.pdf-fit-width');
        const fullscreenBtn = viewer.querySelector('.pdf-fullscreen');
        const zoomLabel = viewer.querySelector('.pdf-zoom-level');
        if (!canvas || !stage || !pageInfo) return;

        const bookTitle = viewer.closest('.lesson-media-card')?.querySelector('.lesson-media-header h6')
            || viewer.closest('.sn-lesson-part')?.querySelector('.sn-lesson-part-head h3');
        if (bookTitle) stage.dir = getComputedStyle(bookTitle).direction;

        let currentPage = 1;
        let zoom = 1;
        let pdfDoc = null;
        let loadingTask = null;
        let renderTask = null;
        let renderVersion = 0;
        let disposed = false;
        viewer._pdfInitializing = true;

        const updateControls = () => {
            if (prevBtn) prevBtn.disabled = currentPage <= 1;
            if (nextBtn && pdfDoc) nextBtn.disabled = currentPage >= pdfDoc.numPages;
            if (zoomLabel) zoomLabel.textContent = `${Math.round(zoom * 100)}%`;
        };

        const renderPage = async (num) => {
            if (!pdfDoc || disposed) return;
            currentPage = Math.max(1, Math.min(pdfDoc.numPages, num));
            const version = ++renderVersion;
            if (renderTask) {
                renderTask.cancel();
                renderTask = null;
            }
            updateControls();
            pageInfo.textContent = `${translate('page', 'Page')} ${currentPage} / ${pdfDoc.numPages}`;

            try {
                const page = await pdfDoc.getPage(currentPage);
                if (disposed || version !== renderVersion) return;
                const baseViewport = page.getViewport({scale: 1});
                const availableWidth = Math.max(240, stage.clientWidth - 16);
                const fitScale = availableWidth / baseViewport.width;
                const viewport = page.getViewport({scale: fitScale * zoom});
                const pixelRatio = Math.min(Math.max(window.devicePixelRatio || 1, 1), 2.5);
                canvas.width = Math.ceil(viewport.width * pixelRatio);
                canvas.height = Math.ceil(viewport.height * pixelRatio);
                canvas.style.width = `${viewport.width}px`;
                canvas.style.height = `${viewport.height}px`;
                // PDF canvas must stay LTR: the stage takes its direction from
                // the (often Arabic) book title, and an RTL canvas disturbs
                // pdf.js fillText positioning for visually-ordered glyph runs.
                canvas.dir = 'ltr';
                canvas.style.direction = 'ltr';
                const context = canvas.getContext('2d', {alpha: false});
                if (context && 'direction' in context) context.direction = 'ltr';
                renderTask = page.render({
                    canvasContext: context,
                    viewport,
                    transform: pixelRatio === 1 ? null : [pixelRatio, 0, 0, pixelRatio, 0, 0],
                });
                await renderTask.promise;
                if (version === renderVersion) renderTask = null;
            } catch (error) {
                if (error?.name !== 'RenderingCancelledException' && !disposed) {
                    console.error('Error rendering PDF page:', error);
                    pageInfo.textContent = translate('pdfError', 'Error loading PDF.');
                }
            }
        };

        let cssFullscreenFallback = false;

        const isFullscreenActive = () => document.fullscreenElement === viewer || cssFullscreenFallback;

        const updateFullscreenUI = () => {
            const isFullscreen = isFullscreenActive();
            const root = document.documentElement;
            if (isFullscreen && !root.classList.contains('pdf-fs-open')) {
                viewer.dataset.lockedScroll = String(window.scrollY || window.pageYOffset || 0);
                if (window.scrollY) window.scrollTo(0, 0);
            } else if (!isFullscreen && root.classList.contains('pdf-fs-open')) {
                const locked = parseInt(viewer.dataset.lockedScroll || '0', 10) || 0;
                delete viewer.dataset.lockedScroll;
                if (locked) window.scrollTo(0, locked);
            }
            viewer.classList.toggle('is-fullscreen', isFullscreen);
            root.classList.toggle('pdf-fs-open', isFullscreen);
            fullscreenBtn?.setAttribute('aria-pressed', String(isFullscreen));
            const label = translate(
                isFullscreen ? 'exitFullscreen' : 'fullscreen',
                isFullscreen ? 'Exit fullscreen' : 'Enter fullscreen',
            );
            if (fullscreenBtn) {
                fullscreenBtn.setAttribute('aria-label', label);
                fullscreenBtn.title = label;
                const text = fullscreenBtn.querySelector('span');
                if (text) text.textContent = label;
                const icon = fullscreenBtn.querySelector('i');
                if (icon) {
                    icon.classList.toggle('fa-expand', !isFullscreen);
                    icon.classList.toggle('fa-compress', isFullscreen);
                }
                const iconUse = fullscreenBtn.querySelector('svg use');
                if (iconUse) {
                    iconUse.setAttribute('href', isFullscreen ? '#i-compress' : '#i-expand');
                }
            }
        };

        const resetStageScroll = () => {
            stage.scrollTop = 0;
            stage.scrollLeft = 0;
        };

        const toggleFullscreen = async () => {
            if (disposed) return;
            if (document.fullscreenElement === viewer) {
                try {
                    await document.exitFullscreen();
                } catch (_) {
                    cssFullscreenFallback = false;
                    updateFullscreenUI();
                    renderPage(currentPage);
                }
                return;
            }
            if (cssFullscreenFallback) {
                cssFullscreenFallback = false;
                updateFullscreenUI();
                renderPage(currentPage);
                resetStageScroll();
                return;
            }
            const request = viewer.requestFullscreen?.bind(viewer)
                || viewer.webkitRequestFullscreen?.bind(viewer);
            if (request) {
                try {
                    await request();
                } catch (_) {
                    cssFullscreenFallback = true;
                    updateFullscreenUI();
                }
            } else {
                cssFullscreenFallback = true;
                updateFullscreenUI();
            }
            renderPage(currentPage);
            resetStageScroll();
        };

        const onFullscreenChange = () => {
            if (document.fullscreenElement && document.fullscreenElement !== viewer) return;
            if (disposed) return;
            cssFullscreenFallback = false;
            updateFullscreenUI();
            renderPage(currentPage);
            resetStageScroll();
        };

        const onKeyDown = event => {
            if (event.key === 'Escape' && viewer.classList.contains('is-fullscreen')) {
                toggleFullscreen();
                fullscreenBtn?.focus();
            }
        };

        const resizeObserver = typeof ResizeObserver === 'function'
            ? new ResizeObserver(() => renderPage(currentPage))
            : null;
        resizeObserver?.observe(stage);

        prevBtn?.addEventListener('click', () => {
            renderPage(currentPage - 1);
            resetStageScroll();
        });
        nextBtn?.addEventListener('click', () => {
            renderPage(currentPage + 1);
            resetStageScroll();
        });
        zoomOutBtn?.addEventListener('click', () => {
            zoom = Math.max(0.5, Math.round((zoom - 0.2) * 100) / 100);
            renderPage(currentPage);
            resetStageScroll();
        });
        zoomInBtn?.addEventListener('click', () => {
            zoom = Math.min(4, Math.round((zoom + 0.2) * 100) / 100);
            renderPage(currentPage);
            resetStageScroll();
        });
        fitWidthBtn?.addEventListener('click', () => {
            zoom = 1;
            renderPage(currentPage);
            resetStageScroll();
        });
        fullscreenBtn?.addEventListener('click', toggleFullscreen);
        viewer.addEventListener('keydown', onKeyDown);
        viewer.addEventListener('fullscreenchange', onFullscreenChange);

        viewer._pdfCleanup = () => {
            disposed = true;
            viewer.classList.remove('is-fullscreen');
            try {
                if (document.fullscreenElement === viewer && typeof document.exitFullscreen === 'function') {
                    const pending = document.exitFullscreen();
                    if (pending?.catch) pending.catch(() => {});
                }
            } catch (_) {
                // Leaving fullscreen on teardown is best-effort.
            }
            if (!document.querySelector('.pdf-viewer.is-fullscreen')) {
                const locked = parseInt(viewer.dataset.lockedScroll || '0', 10) || 0;
                delete viewer.dataset.lockedScroll;
                document.documentElement.classList.remove('pdf-fs-open');
                if (locked) window.scrollTo(0, locked);
            }
            resizeObserver?.disconnect();
            if (renderTask) renderTask.cancel();
            loadingTask?.destroy();
            viewer.removeEventListener('keydown', onKeyDown);
            viewer.removeEventListener('fullscreenchange', onFullscreenChange);
            delete viewer._pdfCleanup;
            delete viewer._pdfInitializing;
        };

        try {
            // The document endpoint streams the authorized PDF from the app
            // origin. pdf.js sends the session cookie itself, so no
            // object-store URL is ever handed to the browser.
            const documentUrl = viewer.dataset.url;
            if (!documentUrl) throw new Error('PDF source is unavailable');
            loadingTask = pdfjsLib.getDocument(pdfDocumentOptions(documentUrl));
            pdfDoc = await loadingTask.promise;
            if (disposed) {
                loadingTask.destroy();
                return;
            }
            viewer.pdfDoc = pdfDoc;
            updateControls();
            await renderPage(currentPage);
        } catch (error) {
            if (!disposed) {
                console.error('Error loading PDF:', error);
                pageInfo.textContent = translate('pdfError', 'Error loading PDF.');
            }
        } finally {
            viewer._pdfInitializing = false;
        }
    }

    function disposePdfViewers(container) {
        if (!container) return;
        const viewers = [];
        if (container.matches?.('.pdf-viewer')) viewers.push(container);
        viewers.push(...(container.querySelectorAll?.('.pdf-viewer') || []));
        viewers.forEach(viewer => viewer._pdfCleanup?.());
    }

    function initializeAllElements(container = document) {
        installGateXhrHook();
        registerVideoJsLanguage();
        container.querySelectorAll('video, audio').forEach(initializeMediaElement);
        container.querySelectorAll('.pdf-viewer').forEach(initializePdfViewer);
    }

    document.addEventListener('media-session-ready', event => {
        const media = event.detail?.element;
        const gateToken = rememberGateToken(event.detail?.gateToken);
        if (media) media._gateToken = gateToken || '';
        attachMediaSource(
            media,
            event.detail?.url,
            Boolean(event.detail?.refresh),
            Boolean(event.detail?.forceReload),
        );
        if (media) {
            clearMediaReloaderTimer(media);
            const settle = () => {
                media.removeEventListener('loadeddata', settle);
                media.removeEventListener('canplay', settle);
                media.removeEventListener('playing', settle);
                hideMediaReloader(media);
            };
            media.addEventListener('loadeddata', settle);
            media.addEventListener('canplay', settle);
            media.addEventListener('playing', settle);
            // Only clear an active spinner on timeout; keep a Retry button intact.
            media._mediaReloaderTimeoutId = window.setTimeout(() => {
                media.removeEventListener('loadeddata', settle);
                media.removeEventListener('canplay', settle);
                media.removeEventListener('playing', settle);
                if (mediaWrapper(media)?.dataset.mediaReloadState === 'reloading') {
                    hideMediaReloader(media);
                }
            }, 12000);
        }
    });

    document.addEventListener('media-recovery-starting', event => {
        const media = event.detail?.element;
        if (media) showMediaReloader(media, 'reloading');
    });

    document.addEventListener('media-recovery-failed', event => {
        const media = event.detail?.element;
        if (media) showMediaRetryPrompt(media);
    });

    function swapTarget(event) {
        return event.detail?.ctx?.target || event.detail?.target || null;
    }

    function isMediaSwapTarget(target) {
        return Boolean(target) && (target.id === 'display-page' || target.id === 'content');
    }

    document.body.addEventListener('htmx:before:swap', event => {
        const target = swapTarget(event);
        if (isMediaSwapTarget(target)) {
            disposeVideoJsPlayers(target);
            disposePdfViewers(target);
        }
    });

    document.body.addEventListener('htmx:after:swap', event => {
        const target = swapTarget(event);
        if (isMediaSwapTarget(target)) {
            initializeAllElements(target);
        }
    });

    initializeAllElements();
})();

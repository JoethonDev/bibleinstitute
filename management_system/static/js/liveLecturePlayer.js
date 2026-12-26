(function () {
    'use strict';

    function csrfToken() {
        const meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.content) return meta.content;
        const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : '';
    }

    function queryUrl(url, values) {
        const parsed = new URL(url, window.location.href);
        Object.entries(values).forEach(([key, value]) => parsed.searchParams.set(key, value));
        return parsed.toString();
    }

    function initLiveLectureCard(card) {
        if (card.dataset.liveInitialized === 'true') return;
        card.dataset.liveInitialized = 'true';
        const joinButton = card.querySelector('[data-live-join]');
        const message = card.querySelector('[data-live-message]');
        const video = card.querySelector('[data-live-video]');
        const joinUrl = card.dataset.joinUrl;
        if (!joinButton || !message || !video || !joinUrl) return;

        let viewer = null;
        let player = null;
        let heartbeatTimer = null;
        let statusTimer = null;
        let retryTimer = null;
        let sequence = 0;
        let timelineStartMs = 0;
        let previousPositionMs = null;
        let lastPlayingAt = 0;
        let activeMs = 0;
        let stopped = false;

        function setMessage(text) {
            message.textContent = text;
        }

        function clearTimers() {
            [heartbeatTimer, statusTimer, retryTimer].forEach((timer) => {
                if (timer) window.clearInterval(timer);
            });
            heartbeatTimer = statusTimer = retryTimer = null;
        }

        function sourceUrl() {
            return queryUrl(viewer.manifest_url, {
                viewer_session: viewer.viewer_session_id
            });
        }

        function statusUrl() {
            return queryUrl(viewer.status_url, {
                viewer_session: viewer.viewer_session_id
            });
        }

        function stopForEnd() {
            if (stopped) return;
            stopped = true;
            clearTimers();
            try {
                if (player) player.pause();
                else video.pause();
            } catch (_) {}
            setMessage(gettext('Live lecture ended. Please wait for the recording.'));
            joinButton.disabled = true;
            video.hidden = true;
        }

        async function checkStatus() {
            if (!viewer || stopped) return;
            try {
                const response = await fetch(statusUrl(), {
                    credentials: 'same-origin',
                    cache: 'no-store',
                    headers: { 'X-Live-Viewing-Token': viewer.token }
                });
                if (response.status === 410) {
                    stopForEnd();
                    return;
                }
                if (!response.ok) return;
                const body = await response.json();
                if (body.live_state === 'ended') stopForEnd();
                else if (body.viewer_state === 'expired') {
                    clearTimers();
                    setMessage(gettext('Your live session expired. Join again to continue.'));
                    joinButton.disabled = false;
                    video.hidden = true;
                }
            } catch (_) {
                // A temporary status failure does not make watched intervals eligible.
            }
        }

        async function sendHeartbeat() {
            if (!viewer || stopped) return;
            const requestedActiveMs = Math.min(15000, activeMs);
            activeMs = 0;
            const currentPosition = !video.ended && Number.isFinite(video.currentTime)
                ? Math.max(0, Math.floor(timelineStartMs + video.currentTime * 1000))
                : null;
            const ranges = [];
            if (requestedActiveMs > 0 && currentPosition !== null && previousPositionMs !== null) {
                const start = previousPositionMs;
                const positionDelta = currentPosition - start;
                if (positionDelta > 0 && positionDelta <= requestedActiveMs + 2000) {
                    const creditedEnd = Math.min(currentPosition, start + requestedActiveMs);
                    if (creditedEnd > start) ranges.push([start, creditedEnd]);
                }
            }
            if (currentPosition !== null) previousPositionMs = currentPosition;
            sequence += 1;
            const body = {
                version: 1,
                viewer_session_id: viewer.viewer_session_id,
                token: viewer.token,
                sequence,
                active_ms: requestedActiveMs,
                watched_ranges_ms: ranges
            };
            try {
                const response = await fetch(viewer.heartbeat_url, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': csrfToken()
                    },
                    body: JSON.stringify(body)
                });
                if (response.status === 410) stopForEnd();
                else if (response.status === 401) {
                    clearTimers();
                    setMessage(gettext('Your live session expired. Join again to continue.'));
                    joinButton.disabled = false;
                    video.hidden = true;
                }
            } catch (_) {
                setMessage(gettext('Live playback is continuing; attendance will update when the connection returns.'));
            }
        }

        async function loadManifest() {
            const url = sourceUrl();
            const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
            if (response.status === 410) {
                stopForEnd();
                return false;
            }
            if (!response.ok) {
                let code = '';
                try { code = (await response.json())?.error?.code || ''; } catch (_) {}
                if (code === 'live_waiting_for_media' || response.status === 503) {
                    setMessage(gettext('Waiting for live media...'));
                    return false;
                }
                setMessage(gettext('Live media could not be opened. Please retry.'));
                return false;
            }
            // A resumed cursor may wait for missing fragments to backfill.
            // Refresh the playlist origin immediately before first playback.
            if (video.paused && viewer) {
                try {
                    const statusResponse = await fetch(statusUrl(), {
                        credentials: 'same-origin',
                        cache: 'no-store',
                        headers: { 'X-Live-Viewing-Token': viewer.token }
                    });
                    if (statusResponse.ok) {
                        const status = await statusResponse.json();
                        const start = Number(status.timeline_start_ms);
                        if (Number.isFinite(start) && start >= 0) timelineStartMs = start;
                    }
                } catch (_) {}
            }
            if (window.videojs) {
                if (!player) player = window.videojs(video, { controls: true, liveui: true, fluid: true, preload: 'none' });
                player.src({ src: url, type: 'application/x-mpegURL' });
            } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
                video.src = url;
            } else {
                setMessage(gettext('This browser cannot play the live stream.'));
                return false;
            }
            video.hidden = false;
            setMessage(gettext('Live lecture connected.'));
            return true;
        }

        async function join() {
            if (joinButton.disabled) return;
            joinButton.disabled = true;
            setMessage(gettext('Connecting to the live lecture...'));
            try {
                const response = await fetch(joinUrl, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'X-CSRFToken': csrfToken() }
                });
                if (!response.ok) {
                    setMessage(response.status === 410
                        ? gettext('Live lecture ended. Please wait for the recording.')
                        : gettext('Live lecture could not be opened. Please retry.'));
                    joinButton.disabled = response.status === 410;
                    return;
                }
                viewer = await response.json();
                timelineStartMs = Number(viewer.timeline_start_ms) || 0;
                previousPositionMs = viewer.resume_position_ms !== null
                    && Number.isFinite(Number(viewer.resume_position_ms))
                    ? Number(viewer.resume_position_ms)
                    : null;
                stopped = false;
                const opened = await loadManifest();
                if (!opened && !stopped) {
                    retryTimer = window.setInterval(async () => {
                        if (await loadManifest()) {
                            window.clearInterval(retryTimer);
                            retryTimer = null;
                        }
                    }, 5000);
                }
                heartbeatTimer = window.setInterval(sendHeartbeat, 15000);
                statusTimer = window.setInterval(checkStatus, 15000);
                joinButton.textContent = gettext('Connected');
            } catch (_) {
                setMessage(gettext('Live lecture could not be opened. Please retry.'));
                joinButton.disabled = false;
            }
        }

        video.addEventListener('play', () => { lastPlayingAt = Date.now(); });
        video.addEventListener('timeupdate', () => {
            if (video.paused || document.visibilityState !== 'visible') return;
            if (!lastPlayingAt) lastPlayingAt = Date.now();
            const now = Date.now();
            activeMs += Math.min(1000, Math.max(0, now - lastPlayingAt));
            lastPlayingAt = now;
        });
        video.addEventListener('pause', () => { lastPlayingAt = 0; });
        joinButton.addEventListener('click', join);
    }

    function init() {
        document.querySelectorAll('[data-live-lecture]').forEach(initLiveLectureCard);
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init, { once: true });
    else init();
    document.body?.addEventListener('htmx:afterSwap', init);
})();

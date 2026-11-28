const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const sourcePath = path.resolve(
    __dirname,
    '..',
    '..',
    'management_system',
    'static',
    'js',
    'alpine',
    'components',
    'progressTracker.js',
);
const source = fs.readFileSync(sourcePath, 'utf8');
const storedEntries = new Map();
const context = vm.createContext({
    document: {querySelector: () => null},
    localStorage: {
        get length() { return storedEntries.size; },
        key: index => Array.from(storedEntries.keys())[index] || null,
        getItem: key => storedEntries.has(key) ? storedEntries.get(key) : null,
        setItem: (key, value) => storedEntries.set(key, value),
        removeItem: key => storedEntries.delete(key),
    },
});
vm.runInContext(`${source}\nthis.queueChecks = {
    normalize: progressQueueNormalizeRanges,
    reconcile: progressQueueReconcilePending,
    key: progressQueueKey,
    tracker: progressTracker,
};`, context);

assert.equal(
    JSON.stringify(context.queueChecks.normalize([[0, 1], [0.5, 2], [3, 4]])),
    JSON.stringify([[0, 2], [3, 4]]),
);
assert.equal(
    context.queueChecks.key('12', '34', '56', 'session-a'),
    'lms:progress:v1:12:34:56:session-a',
);
// The first session is preceded by the init() reconcile for stored entries, so
// startSession must not repeat it (that re-posted a deferred entry on every load).
assert.match(
    source,
    /if \(hadSession\) this\.reconcilePendingProgressQueues\(\);/,
    'the first session must not repeat the page-load queue reconcile',
);

const pending = {
    payload: {
        session_id: 'session-a',
        sequence: 3,
        ranges: [[0, 4], [6, 8]],
        active_seconds: 7.5,
        ended: false,
    },
};
const partial = context.queueChecks.reconcile(pending, {
    status: 'ok',
    session_id: 'session-a',
    sequence: 3,
    accepted_ranges: [[0, 1]],
    already_saved_ranges: [[1, 2]],
    credited_active_seconds: 3,
});
assert.equal(JSON.stringify(partial.remainingRanges), JSON.stringify([[2, 4], [6, 8]]));
assert.equal(partial.remainingActiveSeconds, 0);
assert.equal(partial.unreconciledActiveSeconds, 4.5);
assert.equal(partial.nextSequence, 4);

const resync = context.queueChecks.reconcile(pending, {
    status: 'resync',
    reason: 'stale_sequence',
    session_id: 'session-a',
    sequence: 3,
    last_sequence: 4,
    already_saved_ranges: [[0, 2]],
});
assert.equal(JSON.stringify(resync.remainingRanges), JSON.stringify([[2, 4], [6, 8]]));
assert.equal(resync.remainingActiveSeconds, 0);
assert.equal(resync.unreconciledActiveSeconds, 7.5);
assert.equal(resync.nextSequence, 5);

const replayActivity = context.queueChecks.reconcile(pending, {
    status: 'ok',
    reason: 'replay_activity_not_credited',
    session_id: 'session-a',
    sequence: 3,
    accepted_ranges: [[0, 4], [6, 8]],
    already_saved_ranges: [],
    credited_active_seconds: 0,
});
assert.equal(replayActivity.remainingActiveSeconds, 0);
assert.equal(replayActivity.unreconciledActiveSeconds, 7.5);

// A live session's budget-deferred suffix is kept for the next normal
// heartbeat; it must not be scheduled as immediate work.
const exhausted = context.queueChecks.reconcile(pending, {
    status: 'ok',
    reason: 'credit_budget_exhausted',
    session_id: 'session-a',
    sequence: 3,
    accepted_ranges: [],
    already_saved_ranges: [],
    credited_active_seconds: 0,
});
assert.equal(exhausted.deferRetry, true);
assert.equal(JSON.stringify(exhausted.remainingRanges), JSON.stringify([[0, 4], [6, 8]]));

const outside = context.queueChecks.reconcile(pending, {
    status: 'ok',
    reason: 'outside_media_timeline',
    session_id: 'session-a',
    sequence: 3,
    accepted_ranges: [],
    already_saved_ranges: [],
    credited_active_seconds: 0,
});
assert.equal(outside.deferRetry, false);
assert.equal(JSON.stringify(outside.remainingRanges), JSON.stringify([]));

const previousKey = context.queueChecks.key('12', 'old-lesson', 'old-part', 'session-a');
storedEntries.set(previousKey, JSON.stringify({
    version: 1,
    key: previousKey,
    studentId: '12',
    lessonId: 'old-lesson',
    partId: 'old-part',
    sessionId: 'session-a',
    pending: {payload: pending.payload},
    bufferedRanges: [],
    bufferedActiveSeconds: 0,
    bufferedEnded: false,
}));
const tracker = context.queueChecks.tracker();
tracker.studentId = '12';
tracker.lessonId = 'current-lesson';
tracker.partId = 'current-part';
tracker.queueMemory = Object.create(null);
tracker.queueMessages = {terminal: 'invalid queue'};
tracker.sessionId = 'fresh-session';
tracker.heartbeatUrl = '/heartbeat';
tracker.queueDispatching = Object.create(null);
tracker.accountSuspended = false;
assert.equal(tracker.readProgressQueue(previousKey).sessionId, 'session-a');
const dispatched = [];
context.fetch = async (url, request) => {
    dispatched.push({url, payload: JSON.parse(request.body)});
    return {
        ok: true,
        json: async () => ({
            status: 'ok',
            session_id: 'session-a',
            sequence: 3,
            accepted_ranges: [[0, 4], [6, 8]],
            already_saved_ranges: [],
            credited_active_seconds: 7.5,
            percent: 50,
        }),
    };
};
storedEntries.set(previousKey, JSON.stringify({
    version: 1,
    key: previousKey,
    studentId: '12',
    lessonId: 'old-lesson',
    partId: 'old-part',
    sessionId: 'session-a',
    pending: {payload: pending.payload, fingerprint: JSON.stringify(pending.payload)},
    bufferedRanges: [],
    bufferedActiveSeconds: 0,
    bufferedEnded: false,
}));
const queueDispatchCheck = tracker.reconcilePendingProgressQueues().then(async () => {
    assert.equal(dispatched.length, 1);
    assert.equal(dispatched[0].url, '/heartbeat');
    assert.equal(dispatched[0].payload.session_id, 'session-a');
    assert.equal(storedEntries.has(previousKey), false);

    // A session whose ended flag was acknowledged has nothing left to send.
    // Re-arming bufferedEnded from that ack made the dispatcher reschedule
    // itself forever (the 2026-11-23 progress-heartbeat flood).
    const endedKey = context.queueChecks.key('12', 'other-lesson', 'other-part', tracker.sessionId);
    storedEntries.set(endedKey, JSON.stringify({
        version: 1,
        key: endedKey,
        studentId: '12',
        lessonId: 'other-lesson',
        partId: 'other-part',
        sessionId: tracker.sessionId,
        nextSequence: 4,
        pending: null,
        bufferedRanges: [],
        bufferedActiveSeconds: 0,
        bufferedEnded: true,
        terminal: false,
        closed: false,
    }));
    let endedPosts = 0;
    context.fetch = async (url, request) => {
        endedPosts += 1;
        const body = JSON.parse(request.body);
        assert.equal(body.ended, true);
        assert.equal(body.ranges.length, 0);
        return {
            ok: true,
            json: async () => ({
                status: 'ok',
                session_id: body.session_id,
                sequence: body.sequence,
                accepted_ranges: [],
                already_saved_ranges: [],
                credited_active_seconds: 0,
                percent: 40,
            }),
        };
    };
    const moreWork = await tracker.dispatchProgressQueueLocked(endedKey);
    assert.equal(moreWork, false, 'an acknowledged end must not report more work');
    assert.equal(endedPosts, 1, 'the ended heartbeat must be sent once, not replayed');
    assert.equal(storedEntries.has(endedKey), false, 'the closed queue entry must be removed');

    // Budget-exhausted live ranges are retained but not retried at 1 Hz.
    const deferredKey = context.queueChecks.key('12', 'budget-lesson', 'budget-part', 'session-b');
    const deferredPayload = {
        session_id: 'session-b', sequence: 1, ranges: [[0, 30]],
        active_seconds: 0, ended: false,
    };
    storedEntries.set(deferredKey, JSON.stringify({
        version: 1, key: deferredKey, studentId: '12',
        lessonId: 'budget-lesson', partId: 'budget-part', sessionId: 'session-b',
        nextSequence: 1, pending: null,
        bufferedRanges: [[0, 30]], bufferedActiveSeconds: 0,
        bufferedEnded: false, terminal: false, closed: false,
    }));
    let deferredPosts = 0;
    context.fetch = async () => {
        deferredPosts += 1;
        return {
            ok: true,
            json: async () => ({
                status: 'ok', reason: 'credit_budget_exhausted',
                session_id: 'session-b', sequence: 1,
                accepted_ranges: [], already_saved_ranges: [],
                remaining_ranges: [[0, 30]],
                credited_active_seconds: 0, percent: 10, terminal: false,
            }),
        };
    };
    const deferredMoreWork = await tracker.dispatchProgressQueueLocked(deferredKey);
    assert.equal(deferredMoreWork, false, 'budget-exhausted ranges must not reschedule at 1s');
    assert.equal(deferredPosts, 1);
    const deferredEntry = JSON.parse(storedEntries.get(deferredKey));
    assert.equal(deferredEntry.pending, null);
    assert.equal(JSON.stringify(deferredEntry.bufferedRanges), JSON.stringify([[0, 30]]));
    assert.equal(tracker.progressQueueHasWork(deferredEntry), true);

    // Any terminal acknowledgement removes the stale queue entry.
    const terminalKey = context.queueChecks.key('12', 'dead-lesson', 'dead-part', 'session-c');
    const terminalPayload = {
        session_id: 'session-c', sequence: 1, ranges: [[0, 30]],
        active_seconds: 0, ended: false,
    };
    storedEntries.set(terminalKey, JSON.stringify({
        version: 1, key: terminalKey, studentId: '12',
        lessonId: 'dead-lesson', partId: 'dead-part', sessionId: 'session-c',
        nextSequence: 1,
        pending: {payload: terminalPayload, fingerprint: JSON.stringify(terminalPayload)},
        bufferedRanges: [], bufferedActiveSeconds: 0,
        bufferedEnded: false, terminal: false, closed: false,
    }));
    context.fetch = async () => ({
        ok: true,
        json: async () => ({
            status: 'rejected', reason: 'credit_budget_exhausted',
            session_id: 'session-c', sequence: 1, terminal: true,
            accepted_ranges: [], already_saved_ranges: [],
            remaining_ranges: [[0, 30]],
            credited_active_seconds: 0, percent: 10,
        }),
    });
    const terminalMoreWork = await tracker.dispatchProgressQueueLocked(terminalKey);
    assert.equal(terminalMoreWork, false);
    assert.equal(storedEntries.has(terminalKey), false, 'terminal ack removes the stale queue');

    // The client keys on terminal, not on the status string.
    const okTerminalKey = context.queueChecks.key('12', 'ok-dead-lesson', 'ok-part', 'session-d');
    storedEntries.set(okTerminalKey, JSON.stringify({
        version: 1, key: okTerminalKey, studentId: '12',
        lessonId: 'ok-dead-lesson', partId: 'ok-part', sessionId: 'session-d',
        nextSequence: 1,
        pending: {payload: terminalPayload, fingerprint: JSON.stringify(terminalPayload)},
        bufferedRanges: [], bufferedActiveSeconds: 0,
        bufferedEnded: false, terminal: false, closed: false,
    }));
    context.fetch = async () => ({
        ok: true,
        json: async () => ({
            status: 'ok', reason: 'partial_progress', terminal: true,
            session_id: 'session-c', sequence: 1,
            accepted_ranges: [], already_saved_ranges: [],
            remaining_ranges: [[0, 30]],
            credited_active_seconds: 0, percent: 10,
        }),
    });
    assert.equal(await tracker.dispatchProgressQueueLocked(okTerminalKey), false);
    assert.equal(storedEntries.has(okTerminalKey), false, 'a terminal ok ack also clears the queue');

    // An HTTP refusal is permanent for these ranges: remove the entry instead
    // of leaving a tombstone that counts against the storage cap forever.
    const httpKey = context.queueChecks.key('12', 'gone-lesson', 'gone-part', 'session-f');
    const httpPayload = {
        session_id: 'session-f', sequence: 1, ranges: [[0, 10]],
        active_seconds: 0, ended: false,
    };
    storedEntries.set(httpKey, JSON.stringify({
        version: 1, key: httpKey, studentId: '12',
        lessonId: 'gone-lesson', partId: 'gone-part', sessionId: 'session-f',
        nextSequence: 1,
        pending: {payload: httpPayload, fingerprint: JSON.stringify(httpPayload)},
        bufferedRanges: [], bufferedActiveSeconds: 0,
        bufferedEnded: false, terminal: false, closed: false,
    }));
    context.fetch = async () => ({ok: false, status: 403, json: async () => ({})});
    assert.equal(await tracker.dispatchProgressQueueLocked(httpKey), false);
    assert.equal(storedEntries.has(httpKey), false, 'a refused entry is removed');

    // Legacy tombstones are cleared on sight, and overlapping reconcile passes
    // (page init plus session start) post a queued entry only once.
    storedEntries.clear();
    tracker.queueMemory = Object.create(null);
    const tombstoneKey = context.queueChecks.key('12', 'dead-lesson', 'dead-part', 'session-old');
    storedEntries.set(tombstoneKey, JSON.stringify({
        version: 1, key: tombstoneKey, studentId: '12',
        lessonId: 'dead-lesson', partId: 'dead-part', sessionId: 'session-old',
        nextSequence: 1,
        pending: {payload: terminalPayload, fingerprint: JSON.stringify(terminalPayload)},
        bufferedRanges: [], bufferedActiveSeconds: 0,
        bufferedEnded: false, terminal: true, closed: false,
    }));
    const onceKey = context.queueChecks.key('12', 'once-lesson', 'once-part', 'session-e');
    storedEntries.set(onceKey, JSON.stringify({
        version: 1, key: onceKey, studentId: '12',
        lessonId: 'once-lesson', partId: 'once-part', sessionId: 'session-e',
        nextSequence: 1, pending: null,
        bufferedRanges: [[5, 10]], bufferedActiveSeconds: 0,
        bufferedEnded: false, terminal: false, closed: false,
    }));
    let oncePosts = 0;
    context.fetch = async () => {
        oncePosts += 1;
        return {
            ok: true,
            json: async () => ({
                status: 'ok', reason: 'credit_budget_exhausted',
                session_id: 'session-e', sequence: 1,
                accepted_ranges: [], already_saved_ranges: [],
                remaining_ranges: [[5, 10]],
                credited_active_seconds: 0, percent: 5,
            }),
        };
    };
    await Promise.all([
        tracker.reconcilePendingProgressQueues(),
        tracker.reconcilePendingProgressQueues(),
    ]);
    assert.equal(oncePosts, 1, 'overlapping reconcile passes must post once');
    assert.equal(storedEntries.has(tombstoneKey), false, 'a legacy tombstone is removed');
    assert.equal(storedEntries.has(onceKey), true);
    assert.equal(JSON.parse(storedEntries.get(onceKey)).pending, null);

    console.log('Phase 8 browser queue contract checks passed.');
}).catch(error => {
    console.error(error);
    process.exitCode = 1;
});

for (const template of [
    'management_system/templates/partials/lesson_stream_content.html',
    'management_system/templates/student_next/partials/lesson_body.html',
]) {
    const markup = fs.readFileSync(path.resolve(__dirname, '..', '..', template), 'utf8');
    assert.match(markup, /data-student-id="\{% if request\.user\.is_authenticated/);
    assert.match(markup, /@seeked="onSeek"/);
    assert.match(markup, /x-show="queueStatusMessage"/);
}
for (const template of [
    'management_system/templates/base.html',
    'management_system/templates/student_next/base.html',
]) {
    const markup = fs.readFileSync(path.resolve(__dirname, '..', '..', template), 'utf8');
    assert.match(markup, /data-progress-queue-pending=/);
    assert.match(markup, /data-progress-queue-terminal=/);
}
const arabicCatalog = fs.readFileSync(
    path.resolve(__dirname, '..', '..', 'locale/ar/LC_MESSAGES/django.po'),
    'utf8',
);
for (const message of [
    'Saved progress is waiting to sync.',
    'This browser could not save progress for later. Keep this page open until it syncs.',
    'The progress queue on this device is full. Keep this page open and sync before closing it.',
    'Some progress could not be saved because this session can no longer accept it. Contact support if progress is missing.',
    'Progress syncing paused because this browser switched to another student account.',
    'Some activity time could not be confirmed and was not counted.',
]) assert.ok(arabicCatalog.includes(`msgid "${message}"`), `Missing Arabic catalog entry: ${message}`);

queueDispatchCheck;

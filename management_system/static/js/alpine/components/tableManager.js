/**
 * Alpine.js Component: tableManager
 *
 * Manages the admin table: column visibility, bulk row selection, and pagination.
 * Template-specific data (column list, view key) must be provided via the spread pattern:
 *
 *   x-data="{ ...tableManager(),
 *              columns: [{% for col in columns %}{ name: '{{ col|escapejs }}', visible: true }{% endfor %}],
 *              viewKey: '{{ view|default:'default'|escapejs }}' }"
 *
 * Extracted from table_and_pagination.html so the function is globally available
 * BEFORE Alpine.initTree() is called after an HTMX swap.
 */
function tableManager() {
    return {
        columns: [],        // overridden by template via spread
        viewKey: 'default', // overridden by template via spread
        bulkDeleteUrl: '',  // overridden by template via spread
        selectionToken: '', // signed view+filter+actor token, server-issued
        tableTotal: 0,      // full filtered result count, server-supplied
        selected: [],
        selectAll: false,
        allMatching: false,
        excluded: [],
        pageSize: 15,
        quizRecalculateUrl: '',
        operatorId: '',
        recalculationBusy: false,
        recalculationStatus: '',
        recalculationStatusUrl: '',
        recalculationTimer: null,
        statusTimer: null,
        jobStartedHandler: null,
        discoveryTimer: null,

        init() {
            this.loadColumnPreferences();
            if (this.quizRecalculateUrl) {
                this.jobStartedHandler = event => {
                    if (String(event.detail.operator) !== String(this.operatorId) || !this.$root.isConnected) return;
                    this.recalculationStatusUrl = event.detail.url;
                    this.pollRecalculation();
                };
                window.addEventListener('quiz-operation-started', this.jobStartedHandler);
                try {
                    const url = sessionStorage.getItem(this.recalculationKey());
                    if (url && url.startsWith(this.quizRecalculateUrl)) {
                        this.recalculationStatusUrl = url;
                        this.pollRecalculation();
                    }
                } catch (error) { /* Storage is optional; the job runs on the worker. */ }
                this.discoveryDelay = 5000;
                this.maxDiscoveryDelay = 60000;
                this.wakeHandler = () => {
                    if (document.hidden) return;
                    this.discoveryDelay = 5000;
                    if (this.recalculationStatusUrl) this.pollRecalculation();
                    this.scheduleDiscovery(0);
                };
                document.addEventListener('visibilitychange', this.wakeHandler);
                window.addEventListener('focus', this.wakeHandler);
                this.discoverJob();
            }
        },

        destroy() {
            clearTimeout(this.recalculationTimer);
            clearTimeout(this.statusTimer);
            clearTimeout(this.discoveryTimer);
            if (this.jobStartedHandler) window.removeEventListener("quiz-operation-started", this.jobStartedHandler);
            if (this.wakeHandler) {
                document.removeEventListener('visibilitychange', this.wakeHandler);
                window.removeEventListener('focus', this.wakeHandler);
            }
        },

        scheduleDiscovery(delay = this.discoveryDelay) {
            clearTimeout(this.discoveryTimer);
            this.discoveryTimer = null;
            // Active status polling owns the loop; hidden tabs make no requests.
            if (!this.$root.isConnected || document.hidden || this.recalculationStatusUrl) return;
            this.discoveryTimer = setTimeout(() => this.discoverJob(), delay);
        },

        async discoverJob() {
            if (!this.$root.isConnected || this.recalculationBusy || this.recalculationStatusUrl) {
                this.scheduleDiscovery();
                return;
            }
            let found = false;
            try {
                const response = await fetch(this.quizRecalculateUrl, {cache: 'no-store'});
                if (!response.ok) {
                    this.discoveryDelay = Math.min(this.discoveryDelay * 2, this.maxDiscoveryDelay);
                    this.scheduleDiscovery();
                    return;
                }
                const data = await response.json();
                if (!data.status_url || !this.$root.isConnected || this.recalculationStatusUrl) {
                    // No active job: back off idle discovery instead of polling every cycle.
                    this.discoveryDelay = Math.min(this.discoveryDelay * 2, this.maxDiscoveryDelay);
                    this.scheduleDiscovery();
                    return;
                }
                let completed = '';
                try { completed = sessionStorage.getItem(this.recalculationKey() + '-completed'); } catch (error) { /* Optional. */ }
                if (data.status_url === completed) {
                    this.discoveryDelay = Math.min(this.discoveryDelay * 2, this.maxDiscoveryDelay);
                    this.scheduleDiscovery();
                    return;
                }
                this.recalculationStatusUrl = data.status_url;
                found = true;
            } catch (error) {
                this.discoveryDelay = Math.min(this.discoveryDelay * 2, this.maxDiscoveryDelay);
            }
            if (found) {
                this.discoveryDelay = 5000;
                this.pollRecalculation();
            } else {
                this.scheduleDiscovery();
            }
        },

        recalculationKey() {
            return `admin-quiz-recalculation-${this.operatorId}`;
        },

        recalculateQuizzes(mode, quizId = null, kind = 'recalculate') {
            if (!this.quizRecalculateUrl || this.recalculationBusy || this.recalculationStatusUrl) return;
            const all = mode === 'all' || (mode === 'selected' && this.allMatching);
            const ids = mode === 'single' ? [quizId] : (all ? [] : this.selected);
            const count = mode === 'single' ? 1 : (mode === 'all' ? this.tableTotal : this.selectionCount());
            if (!count) return;
            const payload = {kind, selection_token: this.selectionToken, select_all: all,
                ids: ids.map(Number), excluded_ids: mode === 'selected' && all ? this.excluded.map(Number) : []};
            const message = interpolate(kind === 'reconcile' ? gettext('Finalize saved attempts whose time limit has expired for %(count)s quizzes?') : gettext('Recalculate saved submissions for %(count)s quizzes? Manually awarded grades will be preserved.'), {count}, true);
            const start = () => this.startRecalculation(payload);
            if (typeof window.appConfirm === 'function') window.appConfirm(message, start);
            else start();
        },

        async startRecalculation(payload) {
            if (this.recalculationBusy || this.recalculationStatusUrl) return;
            this.recalculationBusy = true;
            this.recalculationStatus = gettext('Starting quiz operation...');
            const csrf = document.querySelector('[name=csrfmiddlewaretoken]')?.value
                || (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || '';
            try {
                const response = await fetch(this.quizRecalculateUrl, {method: 'POST',
                    headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf}, body: JSON.stringify(payload)});
                const data = await response.json();
                if (!response.ok) throw new Error(data.error || gettext('Unable to start quiz operation.'));
                this.recalculationStatusUrl = data.status_url;
                try { sessionStorage.setItem(this.recalculationKey(), data.status_url); } catch (error) { /* Optional. */ }
                window.dispatchEvent(new CustomEvent("quiz-operation-started", {detail: {operator: this.operatorId, url: data.status_url}}));
            } catch (error) {
                this.recalculationStatus = error.message || gettext('Unable to start quiz operation.');
                this.recalculationBusy = false;
            }
        },

        async pollRecalculation() {
            if (!this.recalculationStatusUrl || !this.$root.isConnected || document.hidden) return;
            this.recalculationBusy = true;
            clearTimeout(this.recalculationTimer);
            try {
                const response = await fetch(this.recalculationStatusUrl, {cache: 'no-store'});
                if (response.status === 404) {
                    this.recalculationStatusUrl = '';
                    try { sessionStorage.removeItem(this.recalculationKey()); } catch (error) { /* Optional. */ }
                    throw new Error(gettext('The selection has expired. Reload the list and try again.'));
                }
                if (!response.ok) throw new Error(gettext('Unable to read quiz operation progress. Refresh the status to try again.'));
                const data = await response.json();
                if (!this.$root.isConnected) return;
                const progress = interpolate(data.kind === 'reconcile' ? gettext('%(done)s / %(total)s quizzes; %(answers)s snapshots submitted.') : gettext('%(done)s / %(total)s quizzes; %(answers)s answers recalculated.'),
                    {done: data.processed, total: data.total, answers: data.answers}, true);
                this.recalculationStatus = data.status === 'queued' ? gettext('Quiz operation is queued.') : progress;
                if (data.status === 'completed' || data.status === 'failed') {
                    this.recalculationStatus = data.status === 'failed' ? `${data.error} ${progress}`
                        : `${gettext('Quiz operation completed.')} ${progress} `
                          + interpolate(gettext('%(count)s quizzes no longer matched the selection.'), {count: data.skipped}, true);
                    try { sessionStorage.setItem(this.recalculationKey() + '-completed', this.recalculationStatusUrl); } catch (error) { /* Optional. */ }
                    this.recalculationBusy = false;
                    this.recalculationStatusUrl = '';
                    try { sessionStorage.removeItem(this.recalculationKey()); } catch (error) { /* Optional. */ }
                    // A finished job is history, not an alert: clear the strip
                    // shortly after the operator has had a chance to read it.
                    this.clearStatusLater();
                    this.discoveryDelay = 5000;
                    this.scheduleDiscovery(0);
                } else {
                    this.recalculationTimer = setTimeout(() => this.pollRecalculation(), 2000);
                }
            } catch (error) {
                this.recalculationStatus = error.message;
                this.recalculationBusy = false;
            }
        },

        dismissRecalculationStatus() {
            clearTimeout(this.statusTimer);
            this.statusTimer = null;
            this.recalculationStatus = '';
        },

        clearStatusLater() {
            clearTimeout(this.statusTimer);
            this.statusTimer = setTimeout(() => {
                this.recalculationStatus = '';
                this.statusTimer = null;
            }, 12000);
        },

        rowCheckboxes() {
            // $el is the element the expression is evaluated on (the header
            // checkbox); $root is always the table component root.
            return Array.from(this.$root.querySelectorAll('.row-checkbox'));
        },

        toggleAll(event) {
            if (event.target.checked) {
                this.allMatching = false;
                this.excluded = [];
                this.selected = this.rowCheckboxes().map(cb => cb.value);
                this.selectAll = true;
            } else {
                this.clearSelection();
            }
        },

        updateSelectAll() {
            const checkboxes = this.rowCheckboxes();
            this.selectAll = checkboxes.length > 0 && this.selected.length === checkboxes.length;
            if (this.allMatching) {
                this.excluded = checkboxes.filter(cb => !cb.checked).map(cb => cb.value);
            }
        },

        clearSelection() {
            this.selected = [];
            this.selectAll = false;
            this.allMatching = false;
            this.excluded = [];
        },

        // NOTE: the template composes this component with object spread
        // (x-data="{ ...tableManager(), ... }"). Object spread snapshots
        // accessor properties, so every computed value below must be a
        // method and be invoked from the template with parentheses.
        canSelectAllMatching() {
            return !!(this.bulkDeleteUrl && this.selectionToken && this.tableTotal > this.selected.length);
        },

        showSelectAllHint() {
            return this.selectAll && !this.allMatching && this.canSelectAllMatching();
        },

        selectAllMatching() {
            if (!this.canSelectAllMatching()) return;
            this.allMatching = true;
            this.excluded = [];
            this.selected = this.rowCheckboxes().map(cb => cb.value);
        },

        selectionCount() {
            return this.allMatching
                ? Math.max(this.tableTotal - this.excluded.length, 0)
                : this.selected.length;
        },

        selectionLabel() {
            if (this.allMatching) {
                return interpolate(gettext('%(count)s matching records selected'), { count: this.selectionCount() }, true);
            }
            if (this.selected.length > 0) {
                return interpolate(gettext('%(count)s selected on this page'), { count: this.selected.length }, true);
            }
            return '';
        },

        selectAllMatchingLabel() {
            return interpolate(gettext('Select all %(total)s matching records'), { total: this.tableTotal }, true);
        },

        deleteSelected() {
            if (!this.bulkDeleteUrl) {
                if (window.Alpine && Alpine.store('notifications')) {
                    Alpine.store('notifications').add(gettext('Bulk delete is not supported for this view.'), 'warning');
                }
                return;
            }

            if (!this.selectionToken || this.selectionCount() === 0) {
                if (window.Alpine && Alpine.store('notifications')) {
                    Alpine.store('notifications').add(gettext('The selection has expired. Reload the list and try again.'), 'warning');
                }
                return;
            }

            const message = this.viewKey === 'user'
                ? interpolate(
                    gettext('Deactivate %(count)s selected account(s)? All academic records are kept.'),
                    { count: this.selectionCount() },
                    true
                )
                : interpolate(
                    gettext('Delete %(count)s selected item(s)? This action cannot be undone.'),
                    { count: this.selectionCount() },
                    true
                );
            if (typeof window.appConfirm === 'function') window.appConfirm(message, () => this.confirmDelete());
            else this.confirmDelete();
        },

        async confirmDelete() {
            if (!this.bulkDeleteUrl || this.selectionCount() === 0) return;

            const toIds = values => values
                .map(value => parseInt(value, 10))
                .filter(id => !isNaN(id));

            const payload = this.allMatching
                ? {
                      select_all: true,
                      excluded_ids: toIds(this.excluded),
                      selection_token: this.selectionToken,
                  }
                : {
                      select_all: false,
                      ids: toIds(this.selected),
                      selection_token: this.selectionToken,
                  };

            const csrfToken = document.querySelector('[name=csrfmiddlewaretoken]')?.value
                || (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || '';

            try {
                const response = await fetch(this.bulkDeleteUrl, {
                    method: 'DELETE',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-CSRFToken': csrfToken,
                    },
                    body: JSON.stringify(payload),
                });

                const data = await response.json();

                if (response.ok) {
                    if (window.Alpine && Alpine.store('notifications')) {
                        const deactivated = Number(data.deactivated || 0);
                        Alpine.store('notifications').add(
                            deactivated
                                ? interpolate(gettext('%(count)s account(s) deactivated; history kept.'), { count: deactivated }, true)
                                : interpolate(gettext('%(count)s item(s) deleted successfully.'), { count: data.deleted || 0 }, true),
                            'success'
                        );
                    }
                    if (window.htmx) {
                        htmx.ajax('GET', window.location.pathname + window.location.search, {
                            target: '#content',
                            select: '#content',
                            swap: 'outerHTML'
                        });
                    } else {
                        window.location.reload();
                    }
                } else {
                    if (window.Alpine && Alpine.store('notifications')) {
                        Alpine.store('notifications').add(data.error || gettext('Delete failed. Please try again.'), 'danger');
                    }
                }
            } catch (err) {
                console.error('Bulk delete error:', err);
                if (window.Alpine && Alpine.store('notifications')) {
                    Alpine.store('notifications').add(gettext('Delete failed. Please try again.'), 'danger');
                }
            } finally {
                this.clearSelection();
            }
        },

        loadColumnPreferences() {
            const saved = localStorage.getItem(`admin-table-columns-${this.viewKey}`);
            if (saved) {
                try {
                    const savedColumns = JSON.parse(saved);
                    const lookup = {};
                    savedColumns.forEach(sc => { lookup[sc.name] = sc.visible; });
                    this.columns = this.columns.map(col => {
                        if (col.name in lookup) {
                            col.visible = lookup[col.name];
                        }
                        return col;
                    });
                } catch (e) {
                    console.error('tableManager: failed to load column preferences', e);
                }
            }
        },

        saveColumnPreferences() {
            const prefs = this.columns.map(col => ({ name: col.name, visible: col.visible }));
            localStorage.setItem(
                `admin-table-columns-${this.viewKey}`,
                JSON.stringify(prefs)
            );
        },

        resetColumns() {
            this.columns.forEach(col => col.visible = true);
            this.saveColumnPreferences();
        }
    };
}

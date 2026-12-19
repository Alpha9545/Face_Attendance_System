// Teacher dashboard: matrix search/sort/filter, date-range checks, loading state, mobile menu.
// Everything here is a convenience: the server validates every range and builds every total.
(function () {
    'use strict';

    var body = document.body;

    // ---------- Loading indicator for filter forms and page links ----------
    function startLoading() { body.classList.add('is-loading'); }
    document.querySelectorAll('form[data-loading]').forEach(function (form) {
        form.addEventListener('submit', function (event) {
            if (!event.defaultPrevented) { startLoading(); }
        });
    });
    document.querySelectorAll('a[data-loading]').forEach(function (link) {
        link.addEventListener('click', function (event) {
            if (!event.ctrlKey && !event.metaKey && !event.shiftKey && event.button === 0) { startLoading(); }
        });
    });
    // Back/forward cache restores the page as it was: clear the overlay
    window.addEventListener('pageshow', function () { body.classList.remove('is-loading'); });

    // ---------- Custom date range: instant feedback (server re-checks) ----------
    var rangeForm = document.getElementById('rangeForm');
    var startInput = document.getElementById('startDate');
    var endInput = document.getElementById('endDate');
    var rangeError = document.getElementById('rangeError');

    function showRangeError(message) {
        rangeError.querySelector('span').textContent = message;
        rangeError.classList.add('show');
    }

    if (rangeForm) {
        rangeForm.addEventListener('submit', function (event) {
            var start = startInput.value, end = endInput.value, today = endInput.max;
            var message = '';
            if (!start || !end) { message = 'Please choose both a start date and an end date.'; }
            else if (start > end) { message = 'The start date cannot be after the end date.'; }
            else if (end > today) { message = 'The end date cannot be in the future.'; }
            if (message) {
                event.preventDefault();
                showRangeError(message);
            } else {
                rangeError.classList.remove('show');
            }
        });
        [startInput, endInput].forEach(function (input) {
            input.addEventListener('input', function () { rangeError.classList.remove('show'); });
        });
    }

    var customChip = document.getElementById('customChip');
    if (customChip) {
        customChip.addEventListener('click', function () { startInput.focus(); });
    }

    // ---------- Matrix: search, sort, low-attendance filter ----------
    var table = document.getElementById('matrixTable');
    if (table) {
        var tbody = table.tBodies[0];
        var noMatch = document.getElementById('noMatch');
        var rows = Array.prototype.slice.call(tbody.querySelectorAll('tr[data-roll]'));
        var search = document.getElementById('matrixSearch');
        var sort = document.getElementById('matrixSort');
        var lowOnly = document.getElementById('lowOnly');

        var rollNumber = function (row) {
            var n = parseInt(row.dataset.roll, 10);
            return isNaN(n) ? Number.MAX_SAFE_INTEGER : n;
        };
        var comparators = {
            'roll-asc': function (a, b) { return rollNumber(a) - rollNumber(b); },
            'roll-desc': function (a, b) { return rollNumber(b) - rollNumber(a); },
            'name-asc': function (a, b) { return a.dataset.name.localeCompare(b.dataset.name); },
            'name-desc': function (a, b) { return b.dataset.name.localeCompare(a.dataset.name); },
            'pct-asc': function (a, b) { return parseFloat(a.dataset.pct) - parseFloat(b.dataset.pct) || rollNumber(a) - rollNumber(b); }
        };

        var applyFilters = function () {
            var query = search.value.trim().toLowerCase();
            var visible = 0;
            rows.forEach(function (row) {
                var matches = !query || row.dataset.name.indexOf(query) !== -1 || row.dataset.roll.toLowerCase().indexOf(query) !== -1;
                var show = matches && (!lowOnly.checked || row.dataset.low === '1');
                row.hidden = !show;
                if (show) { visible++; }
            });
            noMatch.hidden = visible !== 0;
        };

        var applySort = function () {
            rows.sort(comparators[sort.value] || comparators['roll-asc']);
            rows.forEach(function (row) { tbody.insertBefore(row, noMatch); });
        };

        search.addEventListener('input', applyFilters);
        lowOnly.addEventListener('change', applyFilters);
        sort.addEventListener('change', applySort);
    }

    // ---------- Live "duration since class started" ----------
    // Uses the server's clock as the reference, so a wrong clock on this computer does not matter.
    function formatDuration(seconds) {
        seconds = Math.max(0, Math.floor(seconds));
        var h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60);
        if (h) { return h + ' h ' + (m < 10 ? '0' : '') + m + ' min'; }
        if (m) { return m + ' min'; }
        return 'less than a minute';
    }
    var loadedAt = Date.now();
    var timers = Array.prototype.slice.call(document.querySelectorAll('[data-started][data-server-now]'));
    timers.forEach(function (el) {
        var started = new Date(el.dataset.started).getTime();
        var serverNow = new Date(el.dataset.serverNow).getTime();
        if (isNaN(started) || isNaN(serverNow)) { return; }
        var tick = function () { el.textContent = formatDuration((serverNow - started + Date.now() - loadedAt) / 1000); };
        tick();
        setInterval(tick, 15000);
    });

    var printBtn = document.getElementById('printBtn');
    if (printBtn) {
        printBtn.addEventListener('click', function () { window.print(); });
    }

    // ---------- Mobile / tablet menu ----------
    var navToggle = document.getElementById('navToggle');
    var scrim = document.getElementById('navScrim');
    function setNav(open) {
        body.classList.toggle('nav-open', open);
        navToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    }
    if (navToggle) {
        navToggle.addEventListener('click', function () { setNav(!body.classList.contains('nav-open')); });
        scrim.addEventListener('click', function () { setNav(false); });
        document.querySelectorAll('.sidebar a[href^="#"]').forEach(function (link) {
            link.addEventListener('click', function () { setNav(false); });
        });
    }

    // Open a collapsed section when its sidebar link is used
    document.querySelectorAll('.sidebar a[href^="#"]').forEach(function (link) {
        link.addEventListener('click', function () {
            var target = document.querySelector(link.getAttribute('href'));
            if (target && target.tagName === 'DETAILS') { target.open = true; }
            document.querySelectorAll('.side-nav a.active').forEach(function (a) { a.classList.remove('active'); });
            link.classList.add('active');
        });
    });
}());

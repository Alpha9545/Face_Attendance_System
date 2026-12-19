// Toast notifications: manual dismissal everywhere, automatic for success/info.
(function () {
    'use strict';
    var AUTOHIDE_MS = 6000;

    function dismiss(toast) {
        if (!toast || toast.classList.contains('hiding')) { return; }
        toast.classList.add('hiding');
        setTimeout(function () { if (toast.parentNode) { toast.parentNode.removeChild(toast); } }, 260);
    }

    function wire(toast) {
        var close = toast.querySelector('.toast-close');
        if (close) { close.addEventListener('click', function () { dismiss(toast); }); }
        if (toast.dataset.autohide === '1') {
            var timer = setTimeout(function () { dismiss(toast); }, AUTOHIDE_MS);
            // Keep it while the pointer is on it
            toast.addEventListener('mouseenter', function () { clearTimeout(timer); });
            toast.addEventListener('mouseleave', function () { timer = setTimeout(function () { dismiss(toast); }, 2000); });
        }
    }

    document.querySelectorAll('.toast').forEach(wire);

    // For scripts that need to show a message without a page load
    window.Notify = function (kind, text) {
        var stack = document.getElementById('toastStack');
        if (!stack) { return; }
        var icons = { success: 'fa-circle-check', error: 'fa-circle-exclamation', warning: 'fa-triangle-exclamation', info: 'fa-circle-info' };
        var toast = document.createElement('div');
        toast.className = 'toast toast-' + (icons[kind] ? kind : 'info');
        toast.setAttribute('role', kind === 'error' || kind === 'warning' ? 'alert' : 'status');
        toast.dataset.autohide = kind === 'success' || kind === 'info' ? '1' : '0';
        var icon = document.createElement('i');
        icon.className = 'fas ' + (icons[kind] || icons.info);
        var body = document.createElement('div');
        body.className = 'toast-text';
        body.textContent = text;
        var close = document.createElement('button');
        close.type = 'button';
        close.className = 'toast-close';
        close.setAttribute('aria-label', 'Dismiss notification');
        close.textContent = '×';
        toast.appendChild(icon);
        toast.appendChild(body);
        toast.appendChild(close);
        stack.appendChild(toast);
        wire(toast);
    };
}());

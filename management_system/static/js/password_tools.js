/* Generate a password for the signup and profile forms only.
 * The login form is deliberately excluded: it must never overwrite a typed
 * password. */
(function () {
    'use strict';

    function generate(strength) {
        var letters = 'abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ';
        var digits = '23456789';
        var symbols = '!@#$%*-_=+?';
        var pool = letters + digits + (strength === 'strong' ? symbols : '');
        var length = strength === 'strong' ? 16 : 12;
        var values = new Uint32Array(length);
        window.crypto.getRandomValues(values);
        var out = '';
        for (var i = 0; i < length; i += 1) {
            out += pool[values[i] % pool.length];
        }
        return out;
    }

    function addTools(input) {
        if (input.dataset.passwordTools) return;
        var form = input.closest('form');
        if (!form || !form.querySelector('input[name="full_name"]')) return;
        input.dataset.passwordTools = '1';

        var wrap = document.createElement('div');
        wrap.className = 'password-tools';

        var select = document.createElement('select');
        select.className = 'password-tools__select';
        select.setAttribute('aria-label', gettext('Password complexity'));
        [
            ['simple', gettext('Letters and numbers')],
            ['strong', gettext('Letters, numbers and symbols')],
        ].forEach(function (option) {
            var node = document.createElement('option');
            node.value = option[0];
            node.textContent = option[1];
            select.appendChild(node);
        });

        var button = document.createElement('button');
        button.type = 'button';
        button.className = 'password-tools__button';
        button.textContent = gettext('Generate');
        button.addEventListener('click', function () {
            input.value = generate(select.value);
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new Event('change', { bubbles: true }));
            input.focus();
        });

        wrap.appendChild(select);
        wrap.appendChild(button);
        input.insertAdjacentElement('afterend', wrap);
    }

    function scan() {
        document.querySelectorAll('input[type="password"]').forEach(addTools);
    }

    document.addEventListener('DOMContentLoaded', scan);
    document.body.addEventListener('htmx:after:swap', scan);
}());

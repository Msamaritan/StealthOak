(function () {
    const root = document.getElementById('salary-ledger');
    const accountForm = document.getElementById('ledger-account-form');
    const recipientForm = document.getElementById('ledger-recipient-form');
    const entryForm = document.getElementById('ledger-entry-form');
    const currencySymbols = JSON.parse(document.getElementById('ledger-currencies').textContent);
    const base = '/salary-manager/ledger';
    let state = {accounts: [], recipients: [], entries: []};
    let editingAccount = null;
    let originalBalance = null;
    let editingRecipient = null;
    let editingEntry = null;
    let quoteTimer = null;
    let quoteVersion = 0;
    let historyVersion = 0;
    let hoveredActivity = null;
    let focusedActivity = null;

    function escapeHtml(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, character => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[character]));
    }
    function field(form, name) { return form.elements[name]; }
    function setField(form, name, value) { field(form, name).value = value == null ? '' : value; }
    function setCurrency(form, currency) {
        const select = field(form, 'currency');
        select.querySelectorAll('[data-legacy-currency]').forEach(option => option.remove());
        if (![...select.options].some(option => option.value === currency)) {
            const option = new Option(currency, currency);
            option.dataset.legacyCurrency = 'true';
            select.add(option);
        }
        select.value = currency;
    }
    function options(select, records, placeholder, label) {
        select.replaceChildren(new Option(placeholder, ''));
        records.forEach(record => select.add(new Option(label(record), String(record.id))));
    }
    function dateText(value) {
        if (!value) return '—';
        const parts = value.split('-');
        return parts.length === 3 ? parts[2] + '/' + parts[1] + '/' + parts[0] : value;
    }
    function localToday() {
        const now = new Date();
        return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
    }
    function find(records, id) { return records.find(record => record.id === Number(id)); }
    function accountName(account) { return account.name.trim().toLowerCase(); }
    function accountOrder(account) {
        const name = accountName(account);
        if (account.is_salary_account) return 0;
        if (name === 's-pankki' && account.kind === 'bank') return 1;
        if (name === 'wise main account' && account.kind === 'wise') return 2;
        return account.kind === 'jar' ? 3 : 4;
    }
    function accountColor(account) {
        const colors = {green: ' ledger-color-green', red: ' ledger-color-red', purple: ' ledger-color-purple',
            blue: ' ledger-color-blue', yellow: ' ledger-color-yellow', peach: ' ledger-color-peach'};
        return colors[account.color] || '';
    }
    function currencySymbol(currency) {
        return currencySymbols[currency] || currency;
    }
    function displayMoney(value) {
        return (value || '—').replace(/^([A-Z]{3}) (-?)(.+)$/, (match, currency, sign, amount) =>
            currencySymbols[currency] ? sign + currencySymbol(currency) + amount : match);
    }
    function money(value) {
        return '<span class="pv ledger-amount">' + escapeHtml(displayMoney(value)) + '</span>';
    }
    function action(name, id, label, style) {
        return '<button type="button" class="btn btn-small ' + (style || 'btn-secondary') + '" data-ledger-action="' + name + '" data-id="' + id + '">' + label + '</button>';
    }
    function historyButton(type, record) {
        const label = 'View ' + record.name + ' history and trend';
        return '<button type="button" class="ledger-history-button" data-ledger-action="' + type + '-history" data-id="' + record.id + '" aria-label="' + escapeHtml(label) + '" title="' + escapeHtml(label) + '">' +
            '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 13h12M3 11l3-3 3 2 4-6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></button>';
    }
    async function request(url, method, data) {
        const response = await fetch(url, {
            method: method || 'GET',
            headers: data ? {'Content-Type': 'application/json'} : {},
            body: data ? JSON.stringify(data) : undefined,
        });
        if (response.redirected) throw new Error('Your session expired. Please sign in again.');
        const payload = await response.json().catch(() => null);
        if (!response.ok) {
            const detail = payload && payload.detail;
            throw new Error(Array.isArray(detail) ? detail.map(item => item.msg).join('\n') : (detail || 'Unable to save. Please try again.'));
        }
        return payload;
    }
    function showFormError(form, error) {
        const target = form.querySelector('.salary-error');
        target.textContent = error.message;
        target.hidden = false;
    }
    function showRootError(error) {
        const target = document.getElementById('ledger-error');
        target.textContent = error.message;
        target.hidden = false;
    }
    function showDialog(form, id) {
        form.querySelector('.salary-error').hidden = true;
        document.getElementById(id).showModal();
    }
    async function loadState() {
        const error = document.getElementById('ledger-error');
        try {
            state = await request(base + '?month=' + encodeURIComponent(root.dataset.month));
            error.textContent = state.salary_setup_error || '';
            error.hidden = !state.salary_setup_error;
            render();
        } catch (failure) { showRootError(failure); }
    }
    function render() {
        hoveredActivity = null;
        focusedActivity = null;
        document.getElementById('ledger-as-of').textContent = 'As of ' + dateText(state.as_of);
        const sortedAccounts = [...state.accounts].sort((a, b) => accountOrder(a) - accountOrder(b) || a.name.localeCompare(b.name));
        document.getElementById('ledger-accounts').innerHTML = sortedAccounts.length ? '<div class="ledger-list">' + sortedAccounts.map(account => {
            const description = (account.is_salary_account ? 'Salary account · ' : '') + (account.kind === 'jar' ? 'Wise Jar' + (account.parent_name ? ' · ' + account.parent_name : '') : account.kind === 'wise' ? 'Wise' : account.kind === 'bank' ? 'Bank' : 'Other account') + ' · ' + currencySymbol(account.currency);
            return '<div class="ledger-row ledger-account' + accountColor(account) + '" data-account-id="' + account.id + '"><div class="ledger-row-main"><strong>' + escapeHtml(account.name) + '</strong><span class="ledger-secondary">' + escapeHtml(description) + '</span></div>' +
                '<div class="ledger-row-value"><strong>' + money(account.monthly_inflow_display) + '</strong><span class="ledger-total-line"><span class="ledger-secondary' + (account.negative ? ' ledger-warning' : '') + '">Balance ' + money(account.balance_display) + '</span>' + historyButton('account', account) + '</span></div>' +
                '<div class="ledger-actions">' + action('edit-account', account.id, 'Edit') + action('delete-account', account.id, 'Delete', 'btn-danger') + '</div></div>';
        }).join('') + '</div>' : '<div class="salary-empty">No accounts or jars yet.</div>';

        const kinds = {transfer: 'Transfer', expense: 'Expense', income: 'Other income', refund: 'Refund', adjustment: 'Balance adjustment'};
        document.getElementById('ledger-entries').innerHTML = state.entries.length ? '<div class="ledger-list">' + state.entries.map(entry => {
            const direction = entry.kind === 'transfer' ? (entry.source + ' → ' + entry.destination) : (entry.source || entry.destination || '');
            const received = entry.received_display && entry.received_display !== entry.amount_display ? '<span class="ledger-secondary">Received ' + money(entry.received_display) + '</span>' : '';
            const source = find(state.accounts, entry.source_account_id);
            const target = find(state.accounts, entry.destination_account_id) || find(state.recipients, entry.recipient_id);
            const rate = entry.exchange_rate && source && target ? ' · ' + currencySymbol(target.currency) + '/' + currencySymbol(source.currency) + ' ' + entry.exchange_rate : '';
            const note = entry.notes ? ' · ' + entry.notes : '';
            const sourceAttributes = source ? ' class="ledger-row ledger-activity-source" data-source-account-id="' + source.id + '" tabindex="0"' : ' class="ledger-row"';
            return '<div' + sourceAttributes + '><div class="ledger-row-main"><strong>' + escapeHtml(kinds[entry.kind]) + ' · ' + escapeHtml(direction) + '</strong><span class="ledger-secondary">' + escapeHtml(dateText(entry.transaction_date) + rate + note) + '</span></div><div class="ledger-row-value"><strong>' + money(entry.amount_display) + '</strong>' + received + '</div><div class="ledger-actions">' + action('edit-entry', entry.id, 'Edit') + action('delete-entry', entry.id, 'Delete', 'btn-danger') + '</div></div>';
        }).join('') + '</div>' : '<div class="salary-empty">No activity for this month.</div>';

        document.getElementById('ledger-recipients').innerHTML = state.recipients.length ? '<div class="ledger-list">' + state.recipients.map(recipient =>
            '<div class="ledger-row"><div class="ledger-row-main"><strong>' + escapeHtml(recipient.name) + '</strong><span class="ledger-secondary">' + escapeHtml(currencySymbol(recipient.currency)) + '</span></div><div class="ledger-row-value"><strong>' + money(recipient.monthly_received_display) + '</strong><span class="ledger-total-line"><span class="ledger-secondary">Received ' + money(recipient.received_display) + '</span>' + historyButton('recipient', recipient) + '</span></div><div class="ledger-actions">' + action('edit-recipient', recipient.id, 'Edit') + action('delete-recipient', recipient.id, 'Delete', 'btn-danger') + '</div></div>'
        ).join('') + '</div>' : '<div class="salary-empty">No recipients yet.</div>';

        const allocation = state.salary_allocation;
        const allocationContent = document.getElementById('ledger-allocation');
        if (!allocation.has_payslips) {
            allocationContent.innerHTML = '<div class="salary-empty">No payslip for this salary month.</div>';
        } else {
            const notes = '<p class="ledger-secondary">Based on assigned activity, not today’s balance. Allocations to your own accounts and jars are not spending. Excludes non-salary activity, other income and balance adjustments; includes future-dated activity. For mixed foreign-currency funds, EUR attribution is estimated proportionally; same-day order is inferred.</p>';
            const inflow = allocation.salary_has_amount && !allocation.issues.some(issue => !issue.entry_id)
                ? '<h4 class="ledger-allocation-heading">Cash inflow</h4><div class="ledger-allocation-row"><span>Net salary</span><strong class="ledger-inflow">' + money(allocation.salary_display) + '</strong></div>' : '';
            if (allocation.issues.length) {
                allocationContent.innerHTML = notes + inflow + '<p class="ledger-warning" role="status">Allocation needs attention. Set each activity’s Salary month, mark non-salary activity, or split activity funded by multiple months.</p><ul>' +
                    allocation.issues.map(issue => '<li>' + escapeHtml(issue.message) +
                        (issue.entry_id && find(state.entries, issue.entry_id) ? ' ' + action('edit-entry', issue.entry_id, 'Edit activity') :
                            issue.activity_month ? ' <a href="/salary-manager?month=' + encodeURIComponent(issue.activity_month) + '">View activity</a>' : '') + '</li>').join('') + '</ul>';
            } else {
                const rows = (items, color) => items.map(item =>
                    '<div class="ledger-allocation-row"><span>' + escapeHtml(item.label) + '</span><div class="ledger-row-value"><strong class="' + color + '">' + money(item.amount_display) + '</strong>' +
                    (item.amount_display !== item.salary_basis_display ? '<span class="ledger-secondary">Salary attributed ' + money(item.salary_basis_display) + '</span>' : '') + '</div></div>'
                ).join('');
                const outflows = allocation.items.filter(item => item.category === 'outflow');
                const remaining = allocation.items.filter(item => item.category === 'remaining');
                allocationContent.innerHTML = notes + inflow +
                    (outflows.length ? '<h4 class="ledger-allocation-heading">Cash outflow</h4>' + rows(outflows, 'ledger-outflow') : '') +
                    (remaining.length ? '<h4 class="ledger-allocation-heading">Remaining in salary account</h4>' + rows(remaining, '') : '') +
                    (!allocation.salary_has_amount ? '<div class="salary-empty">No salary amount to allocate.</div>' : '');
            }
        }
        document.querySelectorAll('#ledger-entries .ledger-activity-source').forEach(row => {
            row.addEventListener('mouseenter', () => { hoveredActivity = row; highlightSource(); });
            row.addEventListener('mouseleave', () => { hoveredActivity = null; highlightSource(); });
            row.addEventListener('focusin', () => { focusedActivity = row; highlightSource(); });
            row.addEventListener('focusout', event => {
                if (!row.contains(event.relatedTarget)) { focusedActivity = null; highlightSource(); }
            });
        });
        if (typeof window._applyPrivacyToDOM === 'function') window._applyPrivacyToDOM(window._privacyMode);
    }
    function highlightSource() {
        root.querySelectorAll('.ledger-linked-highlight').forEach(element => element.classList.remove('ledger-linked-highlight'));
        const row = hoveredActivity || focusedActivity;
        if (!row) return;
        const account = root.querySelector('#ledger-accounts [data-account-id="' + row.dataset.sourceAccountId + '"]');
        row.classList.add('ledger-linked-highlight');
        if (account) account.classList.add('ledger-linked-highlight');
    }
    function updateAccountParent() {
        const isJar = field(accountForm, 'kind').value === 'jar';
        document.getElementById('ledger-account-parent-group').hidden = !isJar;
        field(accountForm, 'parent_account_id').required = isJar;
        if (!isJar) field(accountForm, 'parent_account_id').value = '';
    }
    function openAccount(record) {
        accountForm.reset();
        setCurrency(accountForm, record ? record.currency : 'EUR');
        editingAccount = record ? record.id : null;
        originalBalance = record ? record.balance : null;
        document.getElementById('ledger-account-balance-group').hidden = !record;
        document.getElementById('ledger-salary-account-group').hidden = !record;
        field(accountForm, 'use_for_salary').checked = !!(record && record.is_salary_account);
        field(accountForm, 'use_for_salary').disabled = !record || !!record.is_salary_account;
        field(accountForm, 'balance').disabled = !record;
        field(accountForm, 'balance').required = !!record;
        document.getElementById('ledger-account-title').textContent = record ? 'Edit account' : 'Add account';
        options(field(accountForm, 'parent_account_id'), state.accounts.filter(account => account.kind === 'wise' && (!record || account.id !== record.id)), 'Select account', account => account.name + ' · ' + currencySymbol(account.currency));
        if (record) Object.keys(record).forEach(name => { if (accountForm.elements[name]) setField(accountForm, name, record[name]); });
        updateAccountParent();
        updateColorPreview();
        showDialog(accountForm, 'ledger-account-dialog');
    }
    function openRecipient(record) {
        recipientForm.reset();
        setCurrency(recipientForm, record ? record.currency : 'INR');
        editingRecipient = record ? record.id : null;
        document.getElementById('ledger-recipient-title').textContent = record ? 'Edit recipient' : 'Add recipient';
        if (record) Object.keys(record).forEach(name => { if (recipientForm.elements[name]) setField(recipientForm, name, record[name]); });
        showDialog(recipientForm, 'ledger-recipient-dialog');
    }
    function updateColorPreview() {
        document.getElementById('ledger-color-preview').className = 'ledger-color-preview' + accountColor({color: field(accountForm, 'color').value});
    }
    function setGroup(id, name, active, required) {
        document.getElementById(id).hidden = !active;
        field(entryForm, name).disabled = !active;
        field(entryForm, name).required = active && required;
    }
    function updateEntryFields() {
        const kind = field(entryForm, 'kind').value;
        const transfer = kind === 'transfer';
        const sourceNeeded = transfer || kind === 'expense';
        document.getElementById('ledger-entry-allocation-group').hidden = !sourceNeeded;
        field(entryForm, 'exclude_from_salary_allocation').disabled = !sourceNeeded;
        if (!sourceNeeded) field(entryForm, 'exclude_from_salary_allocation').checked = false;
        const recipientNeeded = transfer && field(entryForm, 'target_type').value === 'recipient';
        const destinationNeeded = (!sourceNeeded || transfer) && !recipientNeeded;
        setGroup('ledger-entry-source-group', 'source_account_id', sourceNeeded, true);
        setGroup('ledger-entry-target-type-group', 'target_type', transfer, true);
        setGroup('ledger-entry-destination-group', 'destination_account_id', destinationNeeded, true);
        setGroup('ledger-entry-recipient-group', 'recipient_id', recipientNeeded, true);
        const source = find(state.accounts, field(entryForm, 'source_account_id').value);
        const target = recipientNeeded ? find(state.recipients, field(entryForm, 'recipient_id').value) : find(state.accounts, field(entryForm, 'destination_account_id').value);
        const currency = sourceNeeded ? source && source.currency : target && target.currency;
        document.getElementById('ledger-entry-amount-label').textContent = (kind === 'adjustment' ? 'Adjustment (+ / −)' : 'Amount') + (currency ? ' (' + currencySymbol(currency) + ')' : '');
        const crossCurrency = !!(transfer && source && target && source.currency !== target.currency);
        setGroup('ledger-entry-rate-group', 'exchange_rate', crossCurrency, true);
        setGroup('ledger-entry-received-group', 'received_amount', crossCurrency, false);
        document.getElementById('ledger-entry-rate-label').textContent = crossCurrency ? 'Rate (' + currencySymbol(target.currency) + ' per ' + currencySymbol(source.currency) + ')' : 'Exchange rate';
        document.getElementById('ledger-entry-received-label').textContent = crossCurrency ? 'Actual received (' + currencySymbol(target.currency) + ', optional)' : 'Actual received (optional)';
        scheduleQuote();
    }
    function openEntry(record) {
        entryForm.reset();
        editingEntry = record ? record.id : null;
        document.getElementById('ledger-entry-title').textContent = record ? 'Edit activity' : 'Add activity';
        const label = account => account.name + ' · ' + currencySymbol(account.currency);
        options(field(entryForm, 'source_account_id'), state.accounts, 'Select account', label);
        options(field(entryForm, 'destination_account_id'), state.accounts, 'Select account', label);
        options(field(entryForm, 'recipient_id'), state.recipients, 'Select recipient', recipient => recipient.name + ' · ' + currencySymbol(recipient.currency));
        setField(entryForm, 'transaction_date', localToday());
        if (record) {
            Object.keys(record).forEach(name => { if (entryForm.elements[name] && name !== 'exclude_from_salary_allocation') setField(entryForm, name, record[name]); });
            field(entryForm, 'exclude_from_salary_allocation').checked = record.exclude_from_salary_allocation;
            setField(entryForm, 'target_type', record.recipient_id ? 'recipient' : 'account');
        }
        updateEntryFields();
        showDialog(entryForm, 'ledger-entry-dialog');
    }
    function entryPayload() {
        const kind = field(entryForm, 'kind').value;
        const transfer = kind === 'transfer';
        const hasSource = transfer || kind === 'expense';
        const hasRecipient = transfer && field(entryForm, 'target_type').value === 'recipient';
        const hasDestination = (!hasSource || transfer) && !hasRecipient;
        const rateActive = !field(entryForm, 'exchange_rate').disabled;
        return {
            kind, transaction_date: field(entryForm, 'transaction_date').value,
            salary_month: field(entryForm, 'salary_month').value || null,
            exclude_from_salary_allocation: !field(entryForm, 'exclude_from_salary_allocation').disabled && field(entryForm, 'exclude_from_salary_allocation').checked,
            source_account_id: hasSource ? Number(field(entryForm, 'source_account_id').value) || null : null,
            destination_account_id: hasDestination ? Number(field(entryForm, 'destination_account_id').value) || null : null,
            recipient_id: hasRecipient ? Number(field(entryForm, 'recipient_id').value) || null : null,
            amount: field(entryForm, 'amount').value,
            received_amount: rateActive && field(entryForm, 'received_amount').value ? field(entryForm, 'received_amount').value : null,
            exchange_rate: rateActive ? field(entryForm, 'exchange_rate').value || null : null,
            notes: field(entryForm, 'notes').value || null,
        };
    }
    function scheduleQuote() {
        const output = document.getElementById('ledger-quote');
        const version = ++quoteVersion;
        clearTimeout(quoteTimer);
        output.textContent = '';
        if (field(entryForm, 'exchange_rate').disabled) return;
        const data = entryPayload();
        if (!data.transaction_date || !data.amount || !data.exchange_rate || !data.source_account_id || !(data.destination_account_id || data.recipient_id)) return;
        quoteTimer = setTimeout(async () => {
            try {
                const quote = await request(base + '/quote', 'POST', data);
                if (version !== quoteVersion) return;
                output.innerHTML = 'Calculated received: ' + money(quote.currency + ' ' + quote.expected_received) + (quote.warnings.length ? ' · ' + escapeHtml(quote.warnings.join(' ')) : '');
                if (typeof window._applyPrivacyToDOM === 'function') window._applyPrivacyToDOM(window._privacyMode);
            } catch (failure) { if (version === quoteVersion) output.textContent = failure.message; }
        }, 200);
    }
    function historyChart(points) {
        if (!points.length) return '<div class="salary-empty">No activity included in the total yet.</div>';
        const values = points.map(point => Number(point.value));
        const dates = points.map(point => Date.parse(point.date + 'T00:00:00Z'));
        const minimum = values.reduce((result, value) => Math.min(result, value), 0);
        const maximum = values.reduce((result, value) => Math.max(result, value), 0);
        const range = maximum - minimum || 1;
        const duration = dates[dates.length - 1] - dates[0];
        const coordinates = points.map((point, index) => ({
            x: duration ? 10 + (dates[index] - dates[0]) / duration * 580 : 300,
            y: 160 - (values[index] - minimum) / range * 140,
            point,
        }));
        const line = coordinates.map((point, index) => index ? 'H' + point.x + ' V' + point.y : 'M' + point.x + ' ' + point.y).join(' ');
        const dots = coordinates.map(item => '<circle cx="' + item.x + '" cy="' + item.y + '" r="3"><title>' +
            escapeHtml(dateText(item.point.date) + ' · ' + displayMoney(item.point.balance_display)) + '</title></circle>').join('');
        const highest = points[values.indexOf(values.reduce((result, value) => Math.max(result, value), -Infinity))];
        const lowest = points[values.indexOf(values.reduce((result, value) => Math.min(result, value), Infinity))];
        const zero = 160 - (0 - minimum) / range * 140;
        return '<div class="ledger-chart-privacy-message ledger-secondary">Chart hidden in privacy mode.</div>' +
            '<div class="ledger-history-chart"><div class="ledger-chart-extremes ledger-secondary"><span>High ' + money(highest.balance_display) + '</span><span>Low ' + money(lowest.balance_display) + '</span></div>' +
            '<svg viewBox="0 0 600 180" preserveAspectRatio="none" role="img" aria-label="End-of-day total trend">' +
            '<line x1="10" x2="590" y1="' + zero + '" y2="' + zero + '" class="ledger-chart-zero"/>' +
            '<path d="' + line + '" class="ledger-chart-line"/>' + dots + '</svg>' +
            '<div class="ledger-chart-extremes ledger-secondary"><span>' + escapeHtml(dateText(points[0].date)) + '</span><span>' + escapeHtml(dateText(points[points.length - 1].date)) + '</span></div></div>';
    }
    async function openHistory(type, id) {
        const dialog = document.getElementById('ledger-history-dialog');
        const content = document.getElementById('ledger-history-content');
        const version = ++historyVersion;
        content.textContent = 'Loading...';
        document.getElementById('ledger-history-title').textContent = 'History and trend';
        dialog.showModal();
        try {
            const history = await request(base + '/' + (type === 'account' ? 'accounts' : 'recipients') + '/' + id + '/history');
            if (version !== historyVersion || !dialog.open) return;
            document.getElementById('ledger-history-title').textContent = history.name + ' · History and trend';
            const rows = [...history.history].reverse().map(item => {
                const rate = item.exchange_rate ? ' · ' + currencySymbol(item.destination_currency) + '/' + currencySymbol(item.source_currency) + ' ' + item.exchange_rate : '';
                const note = item.notes ? ' · ' + item.notes : '';
                const counterpart = item.sent_display ? '<span class="ledger-secondary">Sent ' + money(item.sent_display) + '</span>' :
                    item.counterpart_display ? '<span class="ledger-secondary">' + escapeHtml(item.counterpart_label) + ' ' + money(item.counterpart_display) + '</span>' : '';
                const total = item.included ? '<span class="ledger-secondary">' + (type === 'account' ? 'Balance ' : 'Total received ') + money(item.balance_display) + '</span>' : '<span class="ledger-secondary">Scheduled · not included in total</span>';
                return '<div class="ledger-row"><div class="ledger-row-main"><strong>' + escapeHtml(item.label) + '</strong><span class="ledger-secondary">' + escapeHtml(dateText(item.date) + rate + note) + '</span></div><div class="ledger-row-value"><strong>' + (item.positive ? '+' : '') + money(item.change_display) + '</strong>' + counterpart + total + '</div><div class="ledger-actions"><a href="/salary-manager?month=' + encodeURIComponent(item.salary_month) + '">View month</a></div></div>';
            }).join('');
            content.innerHTML = '<p class="ledger-secondary">End-of-day totals through ' + escapeHtml(dateText(history.as_of)) + '. Hover over a point for its value.</p>' +
                historyChart(history.points) + '<h4 class="ledger-history-heading">Transactions</h4>' +
                (rows ? '<p class="ledger-secondary">Same-day order is illustrative; end-of-day totals are exact.</p><div class="ledger-list">' + rows + '</div>' : '<div class="salary-empty">No transactions yet.</div>');
            if (typeof window._applyPrivacyToDOM === 'function') window._applyPrivacyToDOM(window._privacyMode);
        } catch (failure) { if (version === historyVersion && dialog.open) content.textContent = failure.message; }
    }
    async function saveForm(form, path, method, data, dialog) {
        try {
            const result = await request(base + path, method, data);
            document.getElementById(dialog).close();
            await loadState();
            if (result.warnings && result.warnings.length) alert(result.warnings.join('\n'));
        } catch (failure) { showFormError(form, failure); }
    }
    async function remove(path, label) {
        if (!confirm('Delete ' + label + '?')) return;
        try {
            const result = await request(base + path, 'DELETE');
            await loadState();
            if (result.warnings && result.warnings.length) alert(result.warnings.join('\n'));
        }
        catch (failure) { showRootError(failure); }
    }
    document.getElementById('ledger-add-account').addEventListener('click', () => openAccount(null));
    document.getElementById('ledger-add-recipient').addEventListener('click', () => openRecipient(null));
    document.getElementById('ledger-add-entry').addEventListener('click', () => openEntry(null));
    document.querySelectorAll('[data-ledger-close]').forEach(button => button.addEventListener('click', () => document.getElementById(button.dataset.ledgerClose).close()));
    field(accountForm, 'kind').addEventListener('change', updateAccountParent);
    field(accountForm, 'color').addEventListener('change', updateColorPreview);
    field(accountForm, 'parent_account_id').addEventListener('change', () => {
        const parent = find(state.accounts, field(accountForm, 'parent_account_id').value);
        if (parent) { setCurrency(accountForm, parent.currency); setField(accountForm, 'precision', parent.precision); }
    });
    entryForm.addEventListener('input', updateEntryFields);
    entryForm.addEventListener('change', updateEntryFields);
    root.addEventListener('click', event => {
        const button = event.target.closest('[data-ledger-action]');
        if (!button) return;
        const id = Number(button.dataset.id);
        const handlers = {
            'edit-account': () => openAccount(find(state.accounts, id)),
            'delete-account': () => remove('/accounts/' + id, 'this account'),
            'account-history': () => openHistory('account', id),
            'edit-recipient': () => openRecipient(find(state.recipients, id)),
            'delete-recipient': () => remove('/recipients/' + id, 'this recipient'),
            'recipient-history': () => openHistory('recipient', id),
            'edit-entry': () => openEntry(find(state.entries, id)),
            'delete-entry': () => remove('/entries/' + id, 'this activity'),
        };
        if (handlers[button.dataset.ledgerAction]) handlers[button.dataset.ledgerAction]();
    });
    accountForm.addEventListener('submit', event => {
        event.preventDefault();
        const data = Object.fromEntries(new FormData(accountForm));
        data.currency = data.currency.trim().toUpperCase();
        data.precision = Number(data.precision);
        data.parent_account_id = data.parent_account_id ? Number(data.parent_account_id) : null;
        if (editingAccount) data.use_for_salary = field(accountForm, 'use_for_salary').checked;
        else delete data.use_for_salary;
        if (editingAccount && data.balance !== originalBalance) data.expected_balance = originalBalance;
        else delete data.balance;
        saveForm(accountForm, '/accounts' + (editingAccount ? '/' + editingAccount : ''), editingAccount ? 'PUT' : 'POST', data, 'ledger-account-dialog');
    });
    recipientForm.addEventListener('submit', event => {
        event.preventDefault();
        const data = Object.fromEntries(new FormData(recipientForm));
        data.currency = data.currency.trim().toUpperCase();
        data.precision = Number(data.precision);
        saveForm(recipientForm, '/recipients' + (editingRecipient ? '/' + editingRecipient : ''), editingRecipient ? 'PUT' : 'POST', data, 'ledger-recipient-dialog');
    });
    entryForm.addEventListener('submit', event => {
        event.preventDefault();
        saveForm(entryForm, '/entries' + (editingEntry ? '/' + editingEntry : ''), editingEntry ? 'PUT' : 'POST', entryPayload(), 'ledger-entry-dialog');
    });
    loadState();
}());
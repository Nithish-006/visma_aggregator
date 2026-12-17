/* ============================================================================
   BILL PROCESSOR - FRONTEND JAVASCRIPT
   ============================================================================ */

// State
let storedBills = [];
let flaggedOnly = false;        // review-queue filter: show only validation_status='review'
let searchQuery = '';           // free-text search across invoice #, vendor, buyer, project, GSTIN
let addedSort = null;           // sort by "Added" (created_at): null = server order, 'desc', 'asc'
let allProjects = [];          // historical (from /api/bills/projects) — filter dropdown only
let canonicalProjects = [];    // canonical (from /api/projects) — used by the per-row edit picker
let canonicalProjectSet = new Set();
let selectedProjects = [];
let projectDropdownOpen = false;
let currentAddedFilter = '';
let fileQueue = [];
let processedResults = [];
let rawResults = [];
let processingLog = [];        // persisted copy of the progress log so it survives into the results view
let activeProjectEdit = null;

// Max bills extracted concurrently during bulk upload. Bounded pool keeps us
// well under the paid-tier RPM while making bulk runs ~Nx faster.
const MAX_CONCURRENT_UPLOADS = 5;

// Edit Modal State
let currentEditBill = null;
let editLineItems = [];
let pdfDoc = null;
let currentPdfPage = 1;
let totalPdfPages = 1;
let currentZoom = 1;

// DOM Elements
const uploadModal = document.getElementById('uploadModal');
const detailModal = document.getElementById('detailModal');
const uploadArea = document.getElementById('uploadArea');
const fileInput = document.getElementById('fileInput');
const fileQueueEl = document.getElementById('fileQueue');
const queueList = document.getElementById('queueList');
const clearQueueBtn = document.getElementById('clearQueue');
const processBtn = document.getElementById('processBtn');
const toast = document.getElementById('toast');

// Initialize
document.addEventListener('DOMContentLoaded', init);


function init() {
    // Load data on page load
    loadProjects();
    loadCanonicalProjects();
    loadSummary();
    loadStoredBills();

    // Date range filters
    document.getElementById('filterDateFrom').addEventListener('change', handleFilterChange);
    document.getElementById('filterDateTo').addEventListener('change', handleFilterChange);

    // Added filter
    document.getElementById('addedFilter').addEventListener('change', (e) => {
        currentAddedFilter = e.target.value;
        handleFilterChange();
    });

    // Reset filters
    document.getElementById('resetFilters').addEventListener('click', resetAllFilters);

    // Mobile filter toggle -- the panel is CSS-collapsed on phones only, so on
    // a desktop this button is display:none and the class is inert.
    const bpFilterToggle = document.getElementById('bpFilterToggle');
    const bpFilters = document.getElementById('bpFilters');
    if (bpFilterToggle && bpFilters) {
        bpFilterToggle.addEventListener('click', () => {
            const open = bpFilters.classList.toggle('expanded');
            bpFilterToggle.setAttribute('aria-expanded', open ? 'true' : 'false');
        });
    }

    // Project multi-select dropdown
    initProjectDropdown();

    // Mobile time filter chips
    initMobileTimeFilters();

    // Header buttons
    document.getElementById('newBillBtn').addEventListener('click', openUploadModal);
    document.getElementById('refreshBtn').addEventListener('click', refreshData);
    document.getElementById('exportAllBtn').addEventListener('click', exportAllBills);

    // Validation / review-queue controls
    document.getElementById('validateBtn').addEventListener('click', runValidation);
    document.getElementById('reprocessFlaggedBtn').addEventListener('click', bulkReprocessFlagged);
    document.getElementById('flaggedOnlyToggle').addEventListener('change', (e) => {
        flaggedOnly = e.target.checked;
        renderInvoicesTable();
    });

    // Free-text bill search (client-side, filters the already-loaded bills)
    initBillSearch();

    // Sort by "Added" column (client-side)
    const addedHeader = document.getElementById('addedSortHeader');
    if (addedHeader) addedHeader.addEventListener('click', toggleAddedSort);

    // Reprocess modal controls
    document.getElementById('closeReprocessModal').addEventListener('click', closeReprocessModal);
    document.getElementById('reprocessCancelBtn').addEventListener('click', closeReprocessModal);

    // Event delegation for project cell clicks
    document.getElementById('invoicesBody').addEventListener('click', handleTableClick);

    // Close project edit on outside click
    document.addEventListener('click', handleOutsideClick);

    // Upload modal events
    document.getElementById('closeUploadModal').addEventListener('click', closeUploadModal);
    document.getElementById('cancelUpload').addEventListener('click', closeUploadModal);
    uploadArea.addEventListener('click', () => fileInput.click());
    uploadArea.addEventListener('dragover', handleDragOver);
    uploadArea.addEventListener('dragleave', handleDragLeave);
    uploadArea.addEventListener('drop', handleDrop);
    fileInput.addEventListener('change', handleFileSelect);
    clearQueueBtn.addEventListener('click', clearQueue);
    processBtn.addEventListener('click', processFiles);

    // Detail modal events
    document.getElementById('closeDetailModal').addEventListener('click', closeDetailModal);
    detailModal.addEventListener('click', (e) => {
        if (e.target === detailModal) closeDetailModal();
    });

    // Close modals on escape
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            closeUploadModal();
            closeDetailModal();
            closeEditModal();
            closeReviewModal();
        }
    });

    // Review modal: click the backdrop to dismiss, like the other modals.
    const reviewModal = document.getElementById('reviewModal');
    if (reviewModal) {
        reviewModal.addEventListener('click', (e) => {
            if (e.target === reviewModal) closeReviewModal();
        });
    }

    // Edit modal events
    const editModal = document.getElementById('editModal');
    document.getElementById('closeEditModal').addEventListener('click', closeEditModal);
    document.getElementById('cancelEditBtn').addEventListener('click', closeEditModal);
    document.getElementById('saveEditBtn').addEventListener('click', saveEditChanges);
    document.getElementById('addLineItemBtn').addEventListener('click', addLineItem);
    editModal.addEventListener('click', (e) => {
        if (e.target === editModal) closeEditModal();
    });

    // Document viewer controls
    document.getElementById('zoomInBtn').addEventListener('click', () => adjustZoom(0.25));
    document.getElementById('zoomOutBtn').addEventListener('click', () => adjustZoom(-0.25));
    document.getElementById('zoomResetBtn').addEventListener('click', resetZoom);
    document.getElementById('prevPageBtn').addEventListener('click', () => changePdfPage(-1));
    document.getElementById('nextPageBtn').addEventListener('click', () => changePdfPage(1));

    // Close upload modal when clicking outside
    uploadModal.addEventListener('click', (e) => {
        if (e.target === uploadModal) closeUploadModal();
    });
}

// ============================================================================
// DATA LOADING
// ============================================================================

async function loadProjects() {
    try {
        const response = await fetch('/api/bills/projects');
        const data = await response.json();

        if (data.success) {
            allProjects = data.projects;
            populateProjectFilter();
        }
    } catch (error) {
        console.error('Error loading projects:', error);
    }
}

async function loadCanonicalProjects() {
    // Canonical list — only these are valid when EDITING a bill's project.
    try {
        const response = await fetch('/api/projects');
        const data = await response.json();
        canonicalProjects = (data.projects || []).map(p => p.display);
        canonicalProjectSet = new Set(canonicalProjects.map(s => s.toLowerCase()));
    } catch (error) {
        console.error('Error loading canonical projects:', error);
    }
}

function handleFilterChange() {
    loadSummary();
    loadStoredBills();
}

function getDateFilters() {
    const dateFrom = document.getElementById('filterDateFrom').value || null;
    const dateTo = document.getElementById('filterDateTo').value || null;
    return { dateFrom, dateTo };
}

function getAddedDateRange() {
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const fmt = d => d.toISOString().split('T')[0];
    let addedFrom = null, addedTo = null;

    switch (currentAddedFilter) {
        case 'today':
            addedFrom = fmt(today); addedTo = fmt(today); break;
        case 'yesterday':
            const y = new Date(today); y.setDate(y.getDate() - 1);
            addedFrom = fmt(y); addedTo = fmt(y); break;
        case 'week':
            const ws = new Date(today); ws.setDate(ws.getDate() - ws.getDay());
            addedFrom = fmt(ws); addedTo = fmt(today); break;
        case 'month':
            addedFrom = fmt(new Date(today.getFullYear(), today.getMonth(), 1));
            addedTo = fmt(today); break;
        case '30days':
            const d30 = new Date(today); d30.setDate(d30.getDate() - 30);
            addedFrom = fmt(d30); addedTo = fmt(today); break;
        case '90days':
            const d90 = new Date(today); d90.setDate(d90.getDate() - 90);
            addedFrom = fmt(d90); addedTo = fmt(today); break;
        case 'year':
            addedFrom = fmt(new Date(today.getFullYear(), 0, 1));
            addedTo = fmt(today); break;
    }
    return { addedFrom, addedTo };
}

function resetAllFilters() {
    document.getElementById('filterDateFrom').value = '';
    document.getElementById('filterDateTo').value = '';
    document.getElementById('addedFilter').value = '';
    currentAddedFilter = '';
    selectedProjects = [];
    updateProjectTriggerText();
    // Sync mobile chips
    document.querySelectorAll('.time-chip').forEach(c => {
        c.classList.toggle('active', c.dataset.value === '');
    });
    handleFilterChange();
}

// ── Project Multi-Select Dropdown ──────────────────────────────────────

function initProjectDropdown() {
    const trigger = document.getElementById('projectTrigger');
    const searchInput = document.getElementById('projectSearchInput');

    trigger.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleProjectDropdown();
    });

    searchInput.addEventListener('input', () => {
        renderProjectOptions(searchInput.value.trim().toLowerCase());
    });

    searchInput.addEventListener('click', (e) => e.stopPropagation());

    // Escape closes the menu, as every dropdown does.
    searchInput.addEventListener('keydown', (e) => {
        if (e.key !== 'Escape') return;
        e.stopPropagation();
        closeProjectDropdown();
        searchInput.blur();
    });

    document.addEventListener('click', (e) => {
        if (!e.target.closest('#projectDropdown')) {
            closeProjectDropdown();
        }
    });
}

function toggleProjectDropdown() {
    const dropdown = document.getElementById('projectDropdown');
    projectDropdownOpen = !projectDropdownOpen;
    dropdown.classList.toggle('open', projectDropdownOpen);
    if (projectDropdownOpen) {
        document.getElementById('projectSearchInput').value = '';
        renderProjectOptions('');
        setTimeout(() => document.getElementById('projectSearchInput').focus(), 50);
    }
}

function closeProjectDropdown() {
    if (!projectDropdownOpen) return;
    projectDropdownOpen = false;
    document.getElementById('projectDropdown').classList.remove('open');
}

function populateProjectFilter() {
    renderProjectOptions('');
    updateProjectTriggerText();
}

function renderProjectOptions(search) {
    const container = document.getElementById('projectOptions');
    const filtered = search
        ? allProjects.filter(p => p.toLowerCase().includes(search))
        : allProjects;

    if (filtered.length === 0) {
        container.innerHTML = '<div class="bp-dd-empty">No projects found</div>';
        return;
    }

    container.innerHTML = filtered.map(p => {
        const isSelected = selectedProjects.includes(p);
        return `<div class="bp-dd-option ${isSelected ? 'selected' : ''}" data-value="${escapeForAttr(p)}">
            <div class="bp-dd-checkbox"></div>
            <span>${escapeHtml(p)}</span>
        </div>`;
    }).join('');

    container.querySelectorAll('.bp-dd-option').forEach(opt => {
        opt.addEventListener('click', (e) => {
            e.stopPropagation();
            const val = opt.dataset.value;
            if (selectedProjects.includes(val)) {
                selectedProjects = selectedProjects.filter(v => v !== val);
                opt.classList.remove('selected');
            } else {
                selectedProjects.push(val);
                opt.classList.add('selected');
            }
            updateProjectTriggerText();
            handleFilterChange();
        });
    });
}

function updateProjectTriggerText() {
    const trigger = document.getElementById('projectTrigger');
    const textEl = trigger.querySelector('.bp-dd-text');
    if (selectedProjects.length === 0) {
        textEl.textContent = 'All Projects';
        trigger.classList.remove('has-selection');
    } else if (selectedProjects.length === 1) {
        textEl.textContent = selectedProjects[0];
        trigger.classList.add('has-selection');
    } else {
        textEl.textContent = `${selectedProjects.length} projects`;
        trigger.classList.add('has-selection');
    }
}

function initMobileTimeFilters() {
    const chips = document.querySelectorAll('.time-chip');
    chips.forEach(chip => {
        chip.addEventListener('click', () => {
            chips.forEach(c => c.classList.remove('active'));
            chip.classList.add('active');

            // Sync with "Added" dropdown
            currentAddedFilter = chip.dataset.value;
            document.getElementById('addedFilter').value = currentAddedFilter;
            handleFilterChange();
        });
    });
}

function handleOutsideClick(e) {
    if (activeProjectEdit && !e.target.closest('.project-cell')) {
        closeProjectEdit();
    }
}

function handleTableClick(e) {
    // Handle project cell clicks
    const projectDisplay = e.target.closest('.project-display');
    if (projectDisplay) {
        const cell = projectDisplay.closest('.project-cell');
        if (cell) {
            const billId = parseInt(cell.dataset.billId);
            // A split bill's project cell edits the split, not a single project
            // (inline single-project editing would collapse the split).
            if (parseInt(cell.dataset.allocationCount || '1', 10) > 1) {
                openSplitModal(billId);
            } else {
                openProjectEdit(billId, cell.dataset.project || '');
            }
            e.stopPropagation();
            return;
        }
    }

    // Handle suggestion clicks
    const suggestion = e.target.closest('.project-suggestion');
    if (suggestion) {
        e.stopPropagation();
        return;
    }
}

async function loadSummary() {
    try {
        const params = new URLSearchParams();
        const { dateFrom, dateTo } = getDateFilters();
        if (dateFrom) params.set('date_from', dateFrom);
        if (dateTo) params.set('date_to', dateTo);
        const { addedFrom, addedTo } = getAddedDateRange();
        if (addedFrom) params.set('added_from', addedFrom);
        if (addedTo) params.set('added_to', addedTo);
        if (selectedProjects.length > 0) params.set('projects', selectedProjects.join(','));

        const qs = params.toString();
        const url = '/api/bills/summary' + (qs ? '?' + qs : '');
        const response = await fetch(url);
        const data = await response.json();

        if (data.success) {
            const s = data.summary;
            document.getElementById('statTotalInvoices').textContent = s.total_invoices || 0;
            document.getElementById('statTotalValue').textContent = formatIndianCurrency(s.total_value || 0);
            document.getElementById('statTotalGST').textContent = formatIndianCurrency(s.total_gst || 0);
            document.getElementById('statUniqueVendors').textContent = s.unique_vendors || 0;
            document.getElementById('statTotalCGST').textContent = formatIndianCurrency(s.total_cgst || 0);
            document.getElementById('statTotalSGST').textContent = formatIndianCurrency(s.total_sgst || 0);
            document.getElementById('statTotalIGST').textContent = formatIndianCurrency(s.total_igst || 0);
        }
    } catch (error) {
        console.error('Error loading summary:', error);
    }
}

// ============================================================================
// LOADING + PAGINATION
// ============================================================================

// The API returns one batch per call; keep asking until a short batch comes
// back so EVERY bill is in memory. Search, the flagged filter and the review
// queue all run client-side over storedBills, so they must see the full set,
// not just the newest few hundred (that cap is what hid bills older than
// ~March 2026).
const FETCH_BATCH = 500;
async function fetchAllStoredBills(endpoint, params) {
    const bills = [];
    for (let offset = 0; offset < 200000; offset += FETCH_BATCH) {
        params.set('limit', String(FETCH_BATCH));
        params.set('offset', String(offset));
        const res = await fetch(endpoint + '?' + params.toString());
        const data = await res.json();
        if (!data.success) return data;
        bills.push(...data.bills);
        if (data.bills.length < FETCH_BATCH) break;
    }
    return { success: true, bills };
}

// The table shows PAGE_SIZE rows at a time. A new search, filter or sort goes
// back to page 1; a reload after an edit (same view) stays on the same page.
const PAGE_SIZE = 50;
let currentPage = 1;
let pageViewKey = null;

function invoiceViewKey() {
    const val = (id) => (document.getElementById(id)?.value || '').trim();
    return [searchQuery, flaggedOnly, addedSort, currentAddedFilter,
            selectedProjects.join('|'), val('filterDateFrom'), val('filterDateTo')].join('\u0001');
}

function currentPageSlice(bills) {
    const key = invoiceViewKey();
    if (key !== pageViewKey) { pageViewKey = key; currentPage = 1; }
    const pages = Math.max(1, Math.ceil(bills.length / PAGE_SIZE));
    currentPage = Math.min(Math.max(1, currentPage), pages);
    const start = (currentPage - 1) * PAGE_SIZE;
    return bills.slice(start, start + PAGE_SIZE);
}

function renderPager(total) {
    const el = document.getElementById('invoicesPager');
    if (!el) return;
    const pages = Math.ceil(total / PAGE_SIZE);
    if (pages <= 1) { el.style.display = 'none'; el.innerHTML = ''; return; }
    const first = (currentPage - 1) * PAGE_SIZE + 1;
    const last = Math.min(currentPage * PAGE_SIZE, total);
    const atStart = currentPage === 1;
    const atEnd = currentPage === pages;
    el.style.display = 'flex';
    el.innerHTML = `
        <span class="pager-info">Showing ${first}&ndash;${last} of ${total}</span>
        <div class="pager-controls">
            <button class="btn btn-secondary btn-sm" onclick="goToInvoicePage(1)" ${atStart ? 'disabled' : ''} aria-label="First page">&laquo;</button>
            <button class="btn btn-secondary btn-sm" onclick="goToInvoicePage(${currentPage - 1})" ${atStart ? 'disabled' : ''} aria-label="Previous page">&lsaquo; Prev</button>
            <span class="pager-page">Page ${currentPage} of ${pages}</span>
            <button class="btn btn-secondary btn-sm" onclick="goToInvoicePage(${currentPage + 1})" ${atEnd ? 'disabled' : ''} aria-label="Next page">Next &rsaquo;</button>
            <button class="btn btn-secondary btn-sm" onclick="goToInvoicePage(${pages})" ${atEnd ? 'disabled' : ''} aria-label="Last page">&raquo;</button>
        </div>`;
}

function goToInvoicePage(page) {
    currentPage = page;
    renderInvoicesTable();
    const container = document.querySelector('#invoicesTab .table-container');
    if (container) container.scrollTop = 0;
    document.getElementById('invoicesTab')?.scrollIntoView({ block: 'start', behavior: 'smooth' });
}

async function loadStoredBills() {
    try {
        const params = new URLSearchParams();
        const { dateFrom, dateTo } = getDateFilters();
        if (dateFrom) params.set('date_from', dateFrom);
        if (dateTo) params.set('date_to', dateTo);
        const { addedFrom, addedTo } = getAddedDateRange();
        if (addedFrom) params.set('added_from', addedFrom);
        if (addedTo) params.set('added_to', addedTo);
        if (selectedProjects.length > 0) params.set('projects', selectedProjects.join(','));

        const data = await fetchAllStoredBills('/api/bills/stored', params);

        if (data.success) {
            storedBills = data.bills;
            renderInvoicesTable();
        } else {
            showEmptyState('invoices');
        }
    } catch (error) {
        console.error('Error loading bills:', error);
        showEmptyState('invoices');
    }
}

function refreshData() {
    loadProjects();
    loadSummary();
    loadStoredBills();
    showToast('Data refreshed', 'success');
}

// ============================================================================
// VALIDATION / REVIEW QUEUE
// ============================================================================

// Re-run the arithmetic reconciliation over every stored bill and reload.
async function runValidation() {
    const btn = document.getElementById('validateBtn');
    const prev = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = 'Validating…';
    try {
        const res = await fetch('/api/bills/revalidate', { method: 'POST' });
        const data = await res.json();
        if (data.success) {
            const p = data.summary.purchase || {};
            const s = data.summary.sales || {};
            showToast(`Validated ${p.total || 0} purchase (${p.review || 0} flagged), ${s.total || 0} sales (${s.review || 0} flagged)`, 'success');
            await loadStoredBills();
        } else {
            showToast(data.error || 'Validation failed', 'error');
        }
    } catch (e) {
        showToast('Validation failed: ' + e.message, 'error');
    } finally {
        btn.disabled = false;
        btn.innerHTML = prev;
    }
}

let currentReprocessId = null;
// The exact re-extracted values shown in the preview. Posted back verbatim on
// apply so we write what the user approved, not a fresh re-extraction.
let currentReprocessExtraction = null;

// Single-bill reprocess: preview the re-extraction diff, then let the user apply.
async function reprocessBill(billId) {
    currentReprocessId = billId;
    openReprocessModal();
    // Reset modal chrome in case it was last used in bulk-progress mode.
    document.getElementById('reprocessTitle').textContent = 'Reprocess Bill';
    document.getElementById('reprocessApplyBtn').style.display = '';
    document.getElementById('reprocessCancelBtn').textContent = 'Close';
    const body = document.getElementById('reprocessBody');
    const footer = document.getElementById('reprocessFooter');
    footer.style.display = 'none';
    body.innerHTML = '<div class="reprocess-loading"><div class="loading-spinner"></div> Re-extracting from the source PDF…</div>';
    try {
        const res = await fetch(`/api/bills/reprocess/${billId}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ apply: false })
        });
        const data = await res.json();
        if (!data.success) {
            body.innerHTML = `<div class="reprocess-error">⚠ ${escapeHtml(data.error || 'Reprocess failed')}</div>`;
            return;
        }
        renderReprocessDiff(data);
    } catch (e) {
        body.innerHTML = `<div class="reprocess-error">⚠ ${escapeHtml(e.message)}</div>`;
    }
}

function renderReprocessDiff(data) {
    const body = document.getElementById('reprocessBody');
    const footer = document.getElementById('reprocessFooter');
    const applyBtn = document.getElementById('reprocessApplyBtn');

    // Remember the previewed values so apply posts these exact numbers back.
    currentReprocessExtraction = data.extraction || null;

    const labels = {
        subtotal: 'Subtotal', total_cgst: 'CGST', total_sgst: 'SGST', total_igst: 'IGST',
        other_charges: 'Other charges', round_off: 'Round off', total_amount: 'Total',
        line_item_count: 'Line items', invoice_number: 'Invoice #'
    };
    const rows = Object.keys(labels).map(k => {
        const d = data.diff[k];
        if (!d) return '';
        const isNum = typeof d.old === 'number';
        const fmt = v => isNum ? formatIndianCurrency(v) : (v || '-');
        const cls = d.changed ? 'diff-changed' : '';
        return `<tr class="${cls}">
            <td>${labels[k]}</td>
            <td class="text-right">${fmt(d.old)}</td>
            <td class="text-right">${d.changed ? '→' : ''}</td>
            <td class="text-right">${fmt(d.new)}</td>
        </tr>`;
    }).join('');

    const nv = data.new_validation || {};
    const isOk = nv.status === 'ok';
    const statusBanner = isOk
        ? `<div class="reprocess-status ok">✓ Re-extraction reconciles (score ${nv.score})</div>`
        : `<div class="reprocess-status review">⚠ Still flagged after re-extraction (score ${nv.score})<br><small>${escapeHtml((nv.failures || []).join('; '))}</small></div>`;

    body.innerHTML = `
        <div class="reprocess-meta">
            Model: <strong>${escapeHtml(data.model || '—')}</strong> ·
            Project preserved: <strong>${escapeHtml(data.project_preserved || '(none)')}</strong>
        </div>
        ${statusBanner}
        <table class="reprocess-diff-table">
            <thead><tr><th>Field</th><th class="text-right">Stored</th><th></th><th class="text-right">Re-extracted</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>
        <p class="reprocess-note">Applying replaces the stored values with the re-extracted ones. The project tag is always kept.</p>
    `;

    footer.style.display = 'flex';
    if (isOk) {
        applyBtn.disabled = false;
        applyBtn.title = 'Apply the re-extracted values';
        applyBtn.textContent = 'Apply new values';
    } else {
        applyBtn.disabled = true;
        applyBtn.title = 'Clean-only policy: a still-flagged re-extraction cannot be applied';
        applyBtn.textContent = 'Cannot apply (still flagged)';
    }
    applyBtn.onclick = () => applyReprocess(data.invoice_id);
}

async function applyReprocess(billId) {
    const applyBtn = document.getElementById('reprocessApplyBtn');
    applyBtn.disabled = true;
    applyBtn.textContent = 'Applying…';
    try {
        const res = await fetch(`/api/bills/reprocess/${billId}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ apply: true, extraction: currentReprocessExtraction })
        });
        const data = await res.json();
        if (data.success && data.applied) {
            showToast('Bill reprocessed and corrected', 'success');
            closeReprocessModal();
            await loadStoredBills();
        } else {
            showToast(data.apply_blocked || data.error || 'Could not apply', 'error');
            applyBtn.disabled = false;
            applyBtn.textContent = 'Apply new values';
        }
    } catch (e) {
        showToast('Apply failed: ' + e.message, 'error');
        applyBtn.disabled = false;
        applyBtn.textContent = 'Apply new values';
    }
}

function openReprocessModal() {
    document.getElementById('reprocessModal').classList.add('show');
}
function closeReprocessModal() {
    document.getElementById('reprocessModal').classList.remove('show');
    currentReprocessId = null;
    currentReprocessExtraction = null;
}

// Bulk: re-extract every flagged bill (bounded pool) and auto-apply the clean ones.
async function bulkReprocessFlagged() {
    const flagged = storedBills.filter(b => b.validation_status === 'review');
    if (flagged.length === 0) {
        showToast('No flagged bills to reprocess', 'info');
        return;
    }
    if (!confirm(`Re-extract ${flagged.length} flagged bill(s) from their PDFs and apply the ones that now reconcile? Project tags are preserved.`)) {
        return;
    }
    const total = flagged.length;
    const btn = document.getElementById('reprocessFlaggedBtn');
    const prevBtn = btn.innerHTML;
    btn.disabled = true;

    // Open the modal as a live progress panel (bar + tally + per-bill log).
    openReprocessModal();
    document.getElementById('reprocessTitle').textContent = 'Reprocessing flagged bills';
    const footer = document.getElementById('reprocessFooter');
    footer.style.display = 'none';
    document.getElementById('reprocessBody').innerHTML = `
        <div class="bulk-progress">
            <div class="bulk-progress-bar"><div class="bulk-progress-fill" id="bulkFill"></div></div>
            <div class="bulk-progress-head">
                <span id="bulkCounter">0 / ${total}</span>
                <span class="bulk-tally" id="bulkTally"></span>
            </div>
            <div class="bulk-progress-log" id="bulkLog"></div>
            <div class="bulk-progress-summary" id="bulkSummary" style="display:none;"></div>
        </div>`;
    const fill = document.getElementById('bulkFill');
    const counter = document.getElementById('bulkCounter');
    const tally = document.getElementById('bulkTally');
    const log = document.getElementById('bulkLog');

    const queue = flagged.slice();
    let done = 0, applied = 0, stillFlagged = 0, failed = 0;
    let nextIndex = 0;

    function logLine(bill, cls, icon, msg) {
        const row = document.createElement('div');
        row.className = `bulk-log-row ${cls}`;
        row.innerHTML = `<span class="bulk-log-icon">${icon}</span> #${escapeHtml(String(bill.invoice_number || bill.id))} — ${escapeHtml(msg)}`;
        log.appendChild(row);
        log.scrollTop = log.scrollHeight;
    }
    function updateHead() {
        counter.textContent = `${done} / ${total}`;
        fill.style.width = `${Math.round(100 * done / total)}%`;
        tally.textContent = `${applied} corrected · ${stillFlagged} still flagged · ${failed} failed`;
    }

    async function worker() {
        while (true) {
            const i = nextIndex++;
            if (i >= queue.length) return;
            const bill = queue[i];
            try {
                const res = await fetch(`/api/bills/reprocess/${bill.id}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ apply: true })
                });
                const data = await res.json();
                if (data.success && data.applied) { applied++; logLine(bill, 'ok', '✓', 'corrected & applied'); }
                else if (data.success) { stillFlagged++; logLine(bill, 'review', '⚠', data.apply_blocked || 'still flagged'); }
                else { failed++; logLine(bill, 'fail', '✗', data.error || 'failed'); }
            } catch (e) {
                failed++;
                logLine(bill, 'fail', '✗', e.message || 'request failed');
            }
            done++;
            updateHead();
            btn.innerHTML = `Reprocessing ${done}/${total}…`;
        }
    }

    updateHead();
    const pool = Math.min(MAX_CONCURRENT_UPLOADS, queue.length);
    await Promise.all(Array.from({ length: pool }, () => worker()));

    // Done — show a summary line and let the user close.
    const summary = document.getElementById('bulkSummary');
    summary.textContent = `Done — ${applied} corrected, ${stillFlagged} still flagged, ${failed} failed.`;
    summary.style.display = 'block';
    footer.style.display = 'flex';
    document.getElementById('reprocessApplyBtn').style.display = 'none';  // no per-bill apply in bulk mode
    document.getElementById('reprocessCancelBtn').textContent = 'Close';

    btn.disabled = false;
    btn.innerHTML = prevBtn;
    showToast(`Reprocessed ${done}: ${applied} corrected, ${stillFlagged} still flagged, ${failed} failed`, applied ? 'success' : 'info');
    await loadStoredBills();
}

// ============================================================================
// RENDER TABLES
// ============================================================================

// Bills currently visible given the flagged-only toggle and the search box.
function getVisibleBills() {
    let bills = flaggedOnly
        ? storedBills.filter(b => b.validation_status === 'review')
        : storedBills;
    if (searchQuery) {
        bills = bills.filter(b => billMatchesSearch(b, searchQuery));
    }
    if (addedSort) {
        bills = bills.slice().sort((a, b) => {
            const ta = new Date(a.created_at).getTime() || 0;
            const tb = new Date(b.created_at).getTime() || 0;
            return addedSort === 'asc' ? ta - tb : tb - ta;
        });
    }
    return bills;
}

// Toggle the "Added" column sort: server order → newest first → oldest first.
function toggleAddedSort() {
    addedSort = addedSort === 'desc' ? 'asc' : 'desc';
    updateAddedSortIndicator();
    renderInvoicesTable();
}

function updateAddedSortIndicator() {
    const caret = document.getElementById('addedSortCaret');
    if (caret) caret.textContent = addedSort === 'asc' ? ' ▲' : addedSort === 'desc' ? ' ▼' : '';
}

// True if any of the bill's key fields contains the (already lower-cased) query.
function billMatchesSearch(bill, q) {
    const fields = [
        bill.invoice_number, bill.vendor_name, bill.vendor_gstin,
        bill.buyer_name, bill.buyer_gstin, bill.project,
        bill.invoice_date, bill.total_amount
    ];
    return fields.some(f => f != null && String(f).toLowerCase().includes(q));
}

// Wire the search input: filter as the user types, with a clear (×) button.
function initBillSearch() {
    const input = document.getElementById('billSearchInput');
    const clearBtn = document.getElementById('billSearchClear');
    if (!input) return;

    input.addEventListener('input', () => {
        searchQuery = input.value.trim().toLowerCase();
        if (clearBtn) clearBtn.style.display = input.value ? 'flex' : 'none';
        renderInvoicesTable();
    });

    input.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') {
            input.value = '';
            searchQuery = '';
            if (clearBtn) clearBtn.style.display = 'none';
            renderInvoicesTable();
        }
    });

    if (clearBtn) {
        clearBtn.addEventListener('click', () => {
            input.value = '';
            searchQuery = '';
            clearBtn.style.display = 'none';
            renderInvoicesTable();
            input.focus();
        });
    }
}

// Amber/green reconciliation badge. Clicking any checked bill opens the review
// dialog, which shows the full reconciliation working, every deviation with a
// proposed fix, and the accept / re-check / re-extract actions.
function validationBadge(bill) {
    const status = bill.validation_status;
    if (status === 'review') {
        const n = (bill.validation_notes || '').split(';').filter(s => s.trim()).length;
        const what = n ? `${n} deviation${n > 1 ? 's' : ''} found` : 'Failed reconciliation';
        return `<span class="val-badge val-review val-clickable" title="${what} — click to review in detail" onclick="event.stopPropagation(); openReviewModal(${bill.id})">⚠ Review</span>`;
    }
    if (status === 'approved') {
        return `<span class="val-badge val-ok val-approved val-clickable" title="Manually approved by a reviewer — click to see why and re-check" onclick="event.stopPropagation(); openReviewModal(${bill.id})">✓ OK ✋</span>`;
    }
    if (status === 'ok') {
        return `<span class="val-badge val-ok val-clickable" title="Reconciles — click to see the working" onclick="event.stopPropagation(); openReviewModal(${bill.id})">✓ OK</span>`;
    }
    return `<span class="val-badge val-unknown" title="Not checked yet">–</span>`;
}

// ============================================================================
// RECONCILIATION REVIEW DIALOG
// ============================================================================
// The tooltip used to dump raw equations at the auditor. This dialog does the
// explaining instead: the reconciliation worksheet, then one card per deviation
// (what it is, by how much, why it usually happens, what to do), then the
// actions — accept with a reason, re-check, re-extract, or edit.

const REVIEW_API = '/api/bills';       // purchase ledger
let currentReviewId = null;
let currentReviewData = null;

async function openReviewModal(billId) {
    currentReviewId = billId;
    currentReviewData = null;
    document.getElementById('reviewModal').classList.add('show');
    document.getElementById('reviewTitle').textContent = 'Reconciliation review';
    document.getElementById('reviewFooter').innerHTML = '';
    document.getElementById('reviewBody').innerHTML =
        '<div class="review-loading"><div class="loading-spinner"></div> Re-checking this bill…</div>';
    try {
        const res = await fetch(`${REVIEW_API}/${billId}/validation-detail`);
        const data = await res.json();
        if (!data.success) {
            document.getElementById('reviewBody').innerHTML =
                `<div class="review-error">⚠ ${escapeHtml(data.error || 'Could not load the review')}</div>`;
            return;
        }
        currentReviewData = data;
        renderReviewModal(data);
    } catch (e) {
        document.getElementById('reviewBody').innerHTML =
            `<div class="review-error">⚠ ${escapeHtml(e.message)}</div>`;
    }
}

function closeReviewModal() {
    document.getElementById('reviewModal').classList.remove('show');
    currentReviewId = null;
    currentReviewData = null;
}

// Signed rupee figure — the sign matters here, it tells the auditor which way
// the bill is out.
function reviewSigned(v) {
    const n = parseFloat(v) || 0;
    return (n > 0 ? '+' : n < 0 ? '-' : '') + formatIndianCurrency(Math.abs(n));
}

function renderReviewModal(d) {
    const issues = d.issues || [];
    const w = d.worksheet || {};
    const inv = d.invoice || {};
    const approved = d.stored_status === 'approved';
    const clean = issues.length === 0;

    const verdict = approved
        ? `<span class="review-verdict v-approved">✓ Accepted by reviewer</span>`
        : clean
            ? `<span class="review-verdict v-ok">✓ Reconciles</span>`
            : `<span class="review-verdict v-review">⚠ ${issues.length} deviation${issues.length > 1 ? 's' : ''}</span>`;

    const idLine = [
        inv.invoice_number ? `Invoice ${escapeHtml(inv.invoice_number)}` : null,
        inv.invoice_date ? escapeHtml(VismaDate.format(inv.invoice_date)) : null,
        inv.project_name ? `Project: ${escapeHtml(inv.project_name)}` : null,
        inv.filename ? escapeHtml(truncate(inv.filename, 40)) : null,
    ].filter(Boolean).join(' · ');

    const gap = (w.total_amount || 0) - (w.expected_total || 0);
    const gapClass = Math.abs(gap) <= (w.tolerance || 2) ? 'gap-ok' : 'gap-bad';

    const wsRow = (label, value, cls = '') =>
        `<tr class="${cls}"><td>${label}</td><td class="text-right">${formatIndianCurrency(value)}</td></tr>`;

    const worksheet = `
        <div class="review-section">
            <h4 class="review-h">The reconciliation</h4>
            <p class="review-hint">Every stored figure, added up the way the bill itself adds up. Anything that does not tie out is listed below.</p>
            <table class="review-worksheet">
                <tbody>
                    ${wsRow('Subtotal (taxable value)', w.subtotal)}
                    ${wsRow('CGST', w.cgst)}
                    ${wsRow('SGST', w.sgst)}
                    ${wsRow('IGST', w.igst)}
                    ${wsRow('Other charges (freight, packing…)', w.other_charges)}
                    ${wsRow('Round off', w.round_off)}
                    ${wsRow('<strong>Computed total</strong>', w.expected_total, 'ws-computed')}
                    ${wsRow('<strong>Total printed on the bill</strong>', w.total_amount, 'ws-printed')}
                    <tr class="ws-gap ${gapClass}">
                        <td><strong>Gap</strong></td>
                        <td class="text-right"><strong>${reviewSigned(gap)}</strong></td>
                    </tr>
                </tbody>
            </table>
            <p class="review-hint">${w.line_item_count || 0} line item(s) · ${w.checks_passed || 0} of ${w.checks_applicable || 0} checks passed · rounding allowance ₹${(w.tolerance || 2).toFixed(2)}</p>
        </div>`;

    const issueCards = clean
        ? `<div class="review-clean">✓ Nothing deviates. Every figure on this bill ties out within the rounding allowance.</div>`
        : issues.map(renderReviewIssue).join('');

    const approvedBanner = approved ? `
        <div class="review-approved-banner">
            <strong>✋ A reviewer accepted this bill despite the deviations below.</strong>
            ${d.reviewed_note ? `<div class="review-approved-note">Reason: ${escapeHtml(d.reviewed_note)}</div>` : '<div class="review-approved-note">No reason was recorded.</div>'}
        </div>` : '';

    const acceptPanel = (!clean && !approved) ? `
        <div class="review-section review-accept">
            <h4 class="review-h">Accept anyway</h4>
            <p class="review-hint">If you have checked this against the paper bill and the figures are right, mark it OK. The verdict sticks — re-running validation will not flag it again.</p>
            <textarea id="reviewNote" class="review-note-input" rows="2"
                placeholder="Reason (recommended) — e.g. checked against the printed bill, freight is genuinely outside GST"></textarea>
        </div>` : '';

    document.getElementById('reviewBody').innerHTML = `
        <div class="review-head">
            <div class="review-head-main">
                <div class="review-vendor">${escapeHtml(inv.vendor_name || 'Unknown vendor')}</div>
                <div class="review-sub">${idLine}</div>
            </div>
            <div class="review-head-side">
                ${verdict}
                <div class="review-score">Confidence ${d.score}%</div>
            </div>
        </div>
        ${approvedBanner}
        ${worksheet}
        <div class="review-section">
            <h4 class="review-h">${clean ? 'Deviations' : `Deviations found (${issues.length})`}</h4>
            ${issueCards}
        </div>
        ${acceptPanel}
    `;

    // Actions. Accept is the primary action only while the bill is flagged.
    const buttons = [
        `<button class="btn btn-secondary btn-sm" onclick="closeReviewModal()">Close</button>`,
        `<button class="btn btn-secondary btn-sm" onclick="reviewOpenEdit()">Edit bill</button>`,
        `<button class="btn btn-secondary btn-sm" onclick="reviewReExtract()">Re-extract from PDF</button>`,
    ];
    if (approved) {
        buttons.push(`<button class="btn btn-primary btn-sm" onclick="reviewRecheck()">Re-check against the rules</button>`);
    } else if (clean) {
        buttons.push(`<button class="btn btn-primary btn-sm" onclick="reviewRecheck()">Re-check</button>`);
    } else {
        buttons.push(`<button class="btn btn-primary btn-sm" onclick="reviewApprove()">✓ Mark as OK</button>`);
    }
    document.getElementById('reviewFooter').innerHTML = buttons.join('');
}

function renderReviewIssue(issue, i) {
    const terms = (issue.terms || []).length
        ? `<div class="ri-terms">${issue.terms.map(t =>
             `<span class="ri-term"><span class="ri-term-label">${escapeHtml(t.label)}</span><span class="ri-term-val">${formatIndianCurrency(t.value)}</span></span>`
           ).join('<span class="ri-plus">+</span>')}</div>`
        : '';
    // Sanity checks (a missing or negative figure) have no two-sided sum to
    // show, so they get the explanation without the equation block.
    const hasEq = issue.equation !== false;
    const equation = hasEq ? `
            <div class="ri-eq">
                <div class="ri-eq-side">
                    <div class="ri-eq-label">${escapeHtml(issue.actual_label)}</div>
                    <div class="ri-eq-val">${formatIndianCurrency(issue.actual)}</div>
                </div>
                <div class="ri-eq-op">should equal</div>
                <div class="ri-eq-side">
                    <div class="ri-eq-label">${escapeHtml(issue.expected_label)}</div>
                    <div class="ri-eq-val">${formatIndianCurrency(issue.expected)}</div>
                </div>
            </div>` : '';
    const delta = (hasEq && Math.abs(issue.delta) >= 0.01)
        ? `<span class="ri-delta">Off by ${reviewSigned(issue.delta)}</span>` : '';
    return `
        <div class="review-issue sev-${escapeHtml(issue.severity || 'medium')}">
            <div class="ri-head">
                <span class="ri-num">${i + 1}</span>
                <span class="ri-title">${escapeHtml(issue.title)}</span>
                ${delta}
            </div>
            ${equation}
            ${terms}
            <div class="ri-block">
                <div class="ri-block-h">What this usually means</div>
                <p>${escapeHtml(issue.meaning)}</p>
            </div>
            <div class="ri-block ri-fix">
                <div class="ri-block-h">Suggested fix</div>
                <p>${escapeHtml(issue.fix)}</p>
            </div>
        </div>`;
}

// --- Review dialog actions -------------------------------------------------

// Accept the bill despite its deviations, recording the reviewer's reason.
async function reviewApprove() {
    const id = currentReviewId;
    const noteEl = document.getElementById('reviewNote');
    const note = noteEl ? noteEl.value.trim() : '';
    try {
        const res = await fetch(`${REVIEW_API}/${id}/validation`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ action: 'approve', note })
        });
        const data = await res.json();
        if (data.success) {
            showToast('Marked OK — the deviations stay on record', 'success');
            closeReviewModal();
            await loadStoredBills();
        } else {
            showToast(data.error || 'Could not update', 'error');
        }
    } catch (e) {
        showToast('Update failed: ' + e.message, 'error');
    }
}

// Clear any manual approval and recompute the verdict from the stored figures.
async function reviewRecheck() {
    const id = currentReviewId;
    try {
        const res = await fetch(`${REVIEW_API}/${id}/validation`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ action: 'recheck' })
        });
        const data = await res.json();
        if (data.success) {
            showToast(`Re-checked — now: ${data.status === 'ok' ? 'OK' : 'Review'}`, 'success');
            await loadStoredBills();
            await openReviewModal(id);
        } else {
            showToast(data.error || 'Could not re-check', 'error');
        }
    } catch (e) {
        showToast('Re-check failed: ' + e.message, 'error');
    }
}

function reviewReExtract() {
    const id = currentReviewId;
    closeReviewModal();
    reprocessBill(id);
}

function reviewOpenEdit() {
    const id = currentReviewId;
    closeReviewModal();
    openEditModal(id);
}

function updateFlaggedCount() {
    const el = document.getElementById('flaggedCount');
    if (!el) return;
    const n = storedBills.filter(b => b.validation_status === 'review').length;
    el.textContent = n ? `(${n})` : '';
}

// "No invoices yet" only when nothing is stored at all. When a search, the
// flagged toggle, a date or project filter or an Added chip has hidden every
// bill, the empty page says so instead of claiming there are none.
function setEmptyStateText(emptyState) {
    const val = (id) => (document.getElementById(id)?.value || '').trim();
    const filtering = Boolean(searchQuery) || flaggedOnly || Boolean(currentAddedFilter)
        || selectedProjects.length > 0 || Boolean(val('filterDateFrom')) || Boolean(val('filterDateTo'));
    const title = emptyState.querySelector('h3');
    const hint = emptyState.querySelector('p');
    if (title) title.textContent = filtering ? 'No invoices match' : 'No invoices yet';
    if (hint) {
        hint.textContent = filtering
            ? 'Try a different search, filter or date range.'
            : 'Upload bills from desktop to view them here';
    }
}

function renderInvoicesTable() {
    const tbody = document.getElementById('invoicesBody');
    const emptyState = document.getElementById('invoicesEmpty');
    const tableContainer = document.querySelector('#invoicesTab .table-container');
    const mobileList = document.getElementById('mobileInvoiceList');

    updateFlaggedCount();
    const visible = getVisibleBills();
    const bills = currentPageSlice(visible);
    renderPager(visible.length);

    if (visible.length === 0) {
        tableContainer.style.display = 'none';
        if (mobileList) mobileList.innerHTML = '';
        setEmptyStateText(emptyState);
        emptyState.style.display = 'flex';
        return;
    }

    tableContainer.style.display = 'block';
    emptyState.style.display = 'none';

    // Render desktop table
    tbody.innerHTML = bills.map(bill => {
        const projectDisplay = bill.project || '';
        const projectClass = projectDisplay ? projectHue(projectDisplay) : 'empty';
        const projectText = projectDisplay || 'Click to add';
        const addedDisplay = formatAddedDate(bill.created_at);
        const allocCount = bill.allocation_count || 1;
        const isSplit = allocCount > 1;

        return `
            <tr>
                <td class="cell-link" onclick="viewInvoiceDetail(${bill.id})">${bill.invoice_number || '-'}</td>
                <td>${escapeHtml(VismaDate.format(bill.invoice_date, '-'))}</td>
                <td class="cell-wrap">${bill.vendor_name || '-'}</td>
                <td>${bill.vendor_gstin || '-'}</td>
                <td class="cell-wrap">${bill.buyer_name || '-'}</td>
                <td>${bill.line_item_count || 0}</td>
                <td class="text-right">${formatIndianCurrency(bill.subtotal)}</td>
                <td class="text-right">${formatIndianCurrency(bill.total_cgst)}</td>
                <td class="text-right">${formatIndianCurrency(bill.total_sgst)}</td>
                <td class="text-right">${formatIndianCurrency(bill.total_igst)}</td>
                <td class="text-right cell-amount">${formatIndianCurrency(bill.total_amount)}</td>
                <td class="cell-check">${validationBadge(bill)}</td>
                <td class="project-cell ${isSplit ? 'is-split' : ''}" data-bill-id="${bill.id}" data-project="${escapeForAttr(projectDisplay)}" data-allocation-count="${allocCount}">
                    <div class="project-display">
                        <span class="project-text ${projectClass}">${escapeHtml(projectText)}</span>
                        ${isSplit
                            ? `<span class="split-badge" title="Split across ${allocCount} projects — click to edit">⑂ ${bill.allocation_seq || ''}/${allocCount}</span>`
                            : `<svg class="edit-icon" xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path>
                            <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path>
                        </svg>`}
                    </div>
                </td>
                <td class="cell-added">${addedDisplay}</td>
                <td>
                    <div class="action-buttons">
                        <button class="btn-icon" onclick="viewInvoiceDetail(${bill.id})" title="View Details">
                            <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                <path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"></path>
                                <circle cx="12" cy="12" r="3"></circle>
                            </svg>
                        </button>
                        <button class="btn-icon btn-edit" onclick="openEditModal(${bill.id})" title="Edit Invoice">
                            <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path>
                                <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path>
                            </svg>
                        </button>
                        <button class="btn-icon btn-reprocess" onclick="reprocessBill(${bill.id})" title="Reprocess from PDF (re-extract, keeps project)">
                            <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                <polyline points="23 4 23 10 17 10"></polyline>
                                <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path>
                            </svg>
                        </button>
                        <button class="btn-icon btn-split" onclick="openSplitModal(${bill.id})" title="Split across projects">
                            <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                <line x1="6" y1="3" x2="6" y2="15"></line>
                                <circle cx="18" cy="6" r="3"></circle>
                                <circle cx="6" cy="18" r="3"></circle>
                                <path d="M18 9a9 9 0 0 1-9 9"></path>
                            </svg>
                        </button>
                        <button class="btn-icon btn-danger" onclick="deleteInvoice(${bill.id})" title="Delete">
                            <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                                <polyline points="3 6 5 6 21 6"></polyline>
                                <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
                            </svg>
                        </button>
                    </div>
                </td>
            </tr>
        `;
    }).join('');

    // Render mobile cards
    renderMobileInvoiceCards(bills);
}

// ============================================================================
// MOBILE INVOICE CARDS RENDERING
// ============================================================================

function renderMobileInvoiceCards(bills) {
    const mobileList = document.getElementById('mobileInvoiceList');
    if (!mobileList) return;

    mobileList.innerHTML = (bills || currentPageSlice(getVisibleBills())).map(bill => {
        const cgst = parseFloat(bill.total_cgst) || 0;
        const sgst = parseFloat(bill.total_sgst) || 0;
        const igst = parseFloat(bill.total_igst) || 0;
        const gst = cgst + sgst + igst;
        const projectDisplay = bill.project || '';
        const projectClass = projectDisplay ? projectHue(projectDisplay) : 'empty';
        const projectText = projectDisplay || 'No project';

        // Format date nicely
        const dateDisplay = formatMobileDate(bill.invoice_date);
        const addedAgo = formatRelativeTime(bill.created_at);

        // Build GST detail line
        const gstParts = [];
        if (cgst > 0) gstParts.push(`C: ${formatIndianCurrency(cgst)}`);
        if (sgst > 0) gstParts.push(`S: ${formatIndianCurrency(sgst)}`);
        if (igst > 0) gstParts.push(`I: ${formatIndianCurrency(igst)}`);
        const gstDetail = gstParts.length > 0 ? gstParts.join(' | ') : '';

        return `
            <div class="invoice-card" onclick="viewInvoiceDetail(${bill.id})">
                <div class="invoice-card-header">
                    <span class="invoice-card-number">#${escapeHtml(bill.invoice_number || 'N/A')}</span>
                    <span class="invoice-card-date">${dateDisplay} ${validationBadge(bill)}</span>
                </div>
                <div class="invoice-card-vendor">${escapeHtml(bill.vendor_name || 'Unknown Vendor')}</div>
                <div class="invoice-card-buyer">To: ${escapeHtml(bill.buyer_name || '-')}</div>
                <div class="invoice-card-meta">
                    <span class="invoice-meta-item">
                        <svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <line x1="8" y1="6" x2="21" y2="6"></line>
                            <line x1="8" y1="12" x2="21" y2="12"></line>
                            <line x1="8" y1="18" x2="21" y2="18"></line>
                            <line x1="3" y1="6" x2="3.01" y2="6"></line>
                            <line x1="3" y1="12" x2="3.01" y2="12"></line>
                            <line x1="3" y1="18" x2="3.01" y2="18"></line>
                        </svg>
                        ${bill.line_item_count || 0} ${Number(bill.line_item_count) === 1 ? 'item' : 'items'}
                    </span>
                    <span class="invoice-meta-item invoice-added">
                        <svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <circle cx="12" cy="12" r="10"></circle>
                            <polyline points="12 6 12 12 16 14"></polyline>
                        </svg>
                        ${addedAgo}
                    </span>
                </div>
                <div class="invoice-card-footer">
                    <span class="invoice-card-project ${projectClass}">
                        <svg xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                            <path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"></path>
                        </svg>
                        ${escapeHtml(projectText)}
                    </span>
                    <div class="invoice-card-amount">
                        <div class="invoice-card-total">${formatIndianCurrency(bill.total_amount)}</div>
                        ${gstDetail ? `<div class="invoice-card-gst">${gstDetail}</div>` : ''}
                    </div>
                </div>
            </div>
        `;
    }).join('');
}

function formatMobileDate(dateStr) {
    return VismaDate.format(dateStr, '-');
}

function formatAddedDate(dateStr) {
    if (!dateStr) return '-';
    try {
        const date = new Date(dateStr);
        if (isNaN(date.getTime())) return dateStr;

        const now = new Date();
        const diffTime = Math.abs(now - date);
        const diffDays = Math.floor(diffTime / (1000 * 60 * 60 * 24));

        // If today, show time
        if (diffDays === 0) {
            return 'Today ' + date.toLocaleTimeString('en-IN', {
                hour: '2-digit',
                minute: '2-digit',
                hour12: true
            });
        }

        // If yesterday
        if (diffDays === 1) {
            return 'Yesterday';
        }

        // If within this week (less than 7 days)
        if (diffDays < 7) {
            return `${diffDays} days ago`;
        }

        // Otherwise show date
        return VismaDate.format(date);
    } catch {
        return dateStr;
    }
}

function formatRelativeTime(dateStr) {
    if (!dateStr) return '-';
    try {
        const date = new Date(dateStr);
        if (isNaN(date.getTime())) return dateStr;

        const now = new Date();
        const diffTime = Math.abs(now - date);
        const diffMinutes = Math.floor(diffTime / (1000 * 60));
        const diffHours = Math.floor(diffTime / (1000 * 60 * 60));
        const diffDays = Math.floor(diffTime / (1000 * 60 * 60 * 24));

        // Just now (less than 1 minute)
        if (diffMinutes < 1) {
            return 'Just now';
        }

        // Minutes ago
        if (diffMinutes < 60) {
            return `${diffMinutes}m ago`;
        }

        // Hours ago (same day)
        if (diffHours < 24 && diffDays === 0) {
            return `${diffHours}h ago`;
        }

        // Yesterday
        if (diffDays === 1) {
            return 'Yesterday';
        }

        // Days ago (up to 7 days)
        if (diffDays < 7) {
            return `${diffDays}d ago`;
        }

        // Weeks ago (up to 4 weeks)
        if (diffDays < 30) {
            const weeks = Math.floor(diffDays / 7);
            return `${weeks}w ago`;
        }

        // Months ago
        const months = Math.floor(diffDays / 30);
        if (months < 12) {
            return `${months}mo ago`;
        }

        // Years ago
        const years = Math.floor(diffDays / 365);
        return `${years}y ago`;
    } catch {
        return dateStr;
    }
}

function showEmptyState() {
    renderPager(0);
    document.querySelector('#invoicesTab .table-container').style.display = 'none';
    document.getElementById('invoicesEmpty').style.display = 'flex';
}

// ============================================================================
// PROJECT EDITING
// ============================================================================

/* Same stable name -> hue mapping the bank dashboard uses, so a project is
   the same colour everywhere in the app. See hig.css section 8. */
function projectHue(name) {
    const k = String(name || '').trim().toLowerCase();
    if (!k) return '';
    let h = 0;
    for (let i = 0; i < k.length; i++) h = (h * 31 + k.charCodeAt(i)) >>> 0;
    return 'proj-c' + (h % 8);
}

function escapeHtml(text) {
    if (!text) return '';
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

function escapeForAttr(text) {
    if (!text) return '';
    return text.replace(/\\/g, '\\\\')
               .replace(/'/g, "\\'")
               .replace(/"/g, '&quot;')
               .replace(/\n/g, '\\n')
               .replace(/\r/g, '\\r');
}

function openProjectEdit(billId, currentProject) {
    // Close any existing edit
    closeProjectEdit();

    const cell = document.querySelector(`.project-cell[data-bill-id="${billId}"]`);
    if (!cell) {
        return;
    }

    activeProjectEdit = billId;

    // Create edit container
    const editHtml = `
        <div class="project-edit-container">
            <input type="text" class="project-input" id="projectInput-${billId}"
                   value="${escapeHtml(currentProject)}" placeholder="Enter project name">
            <div class="project-suggestions" id="projectSuggestions-${billId}"></div>
        </div>
    `;

    cell.innerHTML = editHtml;

    const input = document.getElementById(`projectInput-${billId}`);

    // Add event listeners
    input.addEventListener('keydown', (e) => handleProjectKeydown(e, billId));
    input.addEventListener('input', () => filterProjectSuggestions(billId));

    input.focus();
    input.select();

    // Show suggestions
    filterProjectSuggestions(billId);
}

function closeProjectEdit() {
    if (!activeProjectEdit) return;

    const cell = document.querySelector(`.project-cell[data-bill-id="${activeProjectEdit}"]`);
    if (cell) {
        const project = cell.dataset.project || '';
        const projectClass = project ? projectHue(project) : 'empty';
        const projectText = project || 'Click to add';

        cell.innerHTML = `
            <div class="project-display">
                <span class="project-text ${projectClass}">${escapeHtml(projectText)}</span>
                <svg class="edit-icon" xmlns="http://www.w3.org/2000/svg" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"></path>
                    <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"></path>
                </svg>
            </div>
        `;
    }

    activeProjectEdit = null;
}

let highlightedSuggestionIndex = -1;

function filterProjectSuggestions(billId) {
    const input = document.getElementById(`projectInput-${billId}`);
    const suggestionsEl = document.getElementById(`projectSuggestions-${billId}`);

    if (!input || !suggestionsEl) return;

    const value = input.value.toLowerCase().trim();

    // Canonical-only: filter the canonical project registry. No "(new)" option —
    // new projects are created on the Projects page.
    const filtered = canonicalProjects.filter(p => p.toLowerCase().includes(value));

    if (filtered.length === 0) {
        suggestionsEl.style.display = 'none';
        highlightedSuggestionIndex = -1;
        return;
    }

    // Reset highlight index
    highlightedSuggestionIndex = -1;

    suggestionsEl.innerHTML = filtered.map(project => {
        return `<div class="project-suggestion" data-value="${escapeForAttr(project)}">${escapeHtml(project)}</div>`;
    }).join('');

    // Add click handlers to suggestions
    suggestionsEl.querySelectorAll('.project-suggestion').forEach(el => {
        el.addEventListener('click', (e) => {
            e.stopPropagation();
            const value = el.dataset.value;
            selectProject(billId, value);
        });
    });

    suggestionsEl.style.display = 'block';
}

function updateSuggestionHighlight(billId) {
    const suggestionsEl = document.getElementById(`projectSuggestions-${billId}`);
    if (!suggestionsEl) return;

    const items = suggestionsEl.querySelectorAll('.project-suggestion');
    items.forEach((item, idx) => {
        item.classList.toggle('highlighted', idx === highlightedSuggestionIndex);
    });

    // Scroll highlighted item into view
    if (highlightedSuggestionIndex >= 0 && items[highlightedSuggestionIndex]) {
        items[highlightedSuggestionIndex].scrollIntoView({ block: 'nearest' });
    }
}

function handleProjectKeydown(event, billId) {
    const suggestionsEl = document.getElementById(`projectSuggestions-${billId}`);
    const items = suggestionsEl ? suggestionsEl.querySelectorAll('.project-suggestion') : [];
    const totalItems = items.length;

    if (event.key === 'ArrowDown') {
        event.preventDefault();
        if (totalItems > 0) {
            highlightedSuggestionIndex = (highlightedSuggestionIndex + 1) % totalItems;
            updateSuggestionHighlight(billId);
        }
    } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        if (totalItems > 0) {
            highlightedSuggestionIndex = highlightedSuggestionIndex <= 0 ? totalItems - 1 : highlightedSuggestionIndex - 1;
            updateSuggestionHighlight(billId);
        }
    } else if (event.key === 'Tab') {
        // Tab selects highlighted suggestion if any, otherwise moves to next
        if (highlightedSuggestionIndex >= 0 && items[highlightedSuggestionIndex]) {
            event.preventDefault();
            const value = items[highlightedSuggestionIndex].dataset.value;
            selectProject(billId, value);
        } else if (totalItems > 0) {
            event.preventDefault();
            // Select first suggestion on Tab
            const value = items[0].dataset.value;
            selectProject(billId, value);
        }
    } else if (event.key === 'Enter') {
        event.preventDefault();
        // If a suggestion is highlighted, select it; otherwise save current input value
        if (highlightedSuggestionIndex >= 0 && items[highlightedSuggestionIndex]) {
            const value = items[highlightedSuggestionIndex].dataset.value;
            selectProject(billId, value);
        } else {
            const input = document.getElementById(`projectInput-${billId}`);
            if (input) {
                saveProject(billId, input.value, true);
            }
        }
    } else if (event.key === 'Escape') {
        closeProjectEdit();
    }
}

function selectProject(billId, project) {
    saveProject(billId, project, true);
}

function getNextProjectBillId(currentBillId) {
    const cells = Array.from(document.querySelectorAll('.project-cell[data-bill-id]'));
    const currentIndex = cells.findIndex(c => String(c.dataset.billId) === String(currentBillId));
    if (currentIndex >= 0 && currentIndex < cells.length - 1) {
        return cells[currentIndex + 1].dataset.billId;
    }
    return null;
}


async function saveProject(billId, project, moveToNext = false) {
    const trimmedProject = project.trim();

    // Guard: reject non-canonical values client-side so the auditor gets immediate feedback
    // instead of round-tripping for a 400.
    if (trimmedProject && !canonicalProjectSet.has(trimmedProject.toLowerCase())) {
        showToast(`"${trimmedProject}" is not a canonical project. Pick one from the dropdown or add it on the Projects page.`, 'error');
        return;
    }

    try {
        const response = await fetch(`/api/bills/stored/${billId}/project`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ project: trimmedProject })
        });

        const data = await response.json();

        if (data.success) {
            // Update local state
            const bill = storedBills.find(b => b.id === billId);
            if (bill) {
                bill.project = trimmedProject;
            }

            // Update cell data attribute
            const cell = document.querySelector(`.project-cell[data-bill-id="${billId}"]`);
            if (cell) {
                cell.dataset.project = trimmedProject;
            }

            // Find next bill id before closing edit
            const nextBillId = moveToNext ? getNextProjectBillId(billId) : null;

            // Close edit and refresh display
            closeProjectEdit();

            // Add to projects list if new
            if (trimmedProject && !allProjects.includes(trimmedProject)) {
                allProjects.push(trimmedProject);
                allProjects.sort();
                populateProjectFilter();
            }

            showToast('Project updated', 'success');

            // Move to next row's project cell
            if (nextBillId) {
                const nextCell = document.querySelector(`.project-cell[data-bill-id="${nextBillId}"]`);
                const nextProject = nextCell ? (nextCell.dataset.project || '') : '';
                openProjectEdit(Number(nextBillId) || nextBillId, nextProject);
            }
        } else {
            showToast(data.error || 'Failed to update project', 'error');
        }
    } catch (error) {
        console.error('Error saving project:', error);
        showToast('Failed to save project', 'error');
    }
}

// ============================================================================
// SPLIT BILL ACROSS PROJECTS
// ============================================================================

let splitBillId = null;
let splitBillTotal = 0;
let splitRows = [];   // [{ project, amount }]

async function openSplitModal(billId) {
    try {
        const res = await fetch(`/api/bills/stored/${billId}/allocations`);
        const data = await res.json();
        if (!data.success) {
            showToast(data.error || 'Failed to load bill', 'error');
            return;
        }
        splitBillId = billId;
        splitBillTotal = parseFloat(data.total_amount) || 0;
        document.getElementById('splitInvoiceNo').textContent = data.invoice_number || '-';
        document.getElementById('splitVendor').textContent = data.vendor_name || '-';
        document.getElementById('splitBillTotal').textContent = formatIndianCurrency(splitBillTotal);

        if (data.is_split && Array.isArray(data.allocations) && data.allocations.length >= 2) {
            splitRows = data.allocations.map(a => ({
                project: a.project || '',
                amount: (parseFloat(a.alloc_total) || 0).toFixed(2)
            }));
            document.getElementById('unsplitBtn').style.display = '';
        } else {
            const current = (data.allocations && data.allocations[0] && data.allocations[0].project) || '';
            splitRows = [{ project: current, amount: '' }, { project: '', amount: '' }];
            document.getElementById('unsplitBtn').style.display = 'none';
        }

        renderSplitRows();
        updateSplitValidation();
        document.getElementById('splitModal').classList.add('show');
    } catch (e) {
        console.error('openSplitModal error:', e);
        showToast('Failed to open split editor', 'error');
    }
}

function closeSplitModal() {
    document.getElementById('splitModal').classList.remove('show');
    splitBillId = null;
    splitRows = [];
}

function renderSplitRows() {
    const container = document.getElementById('splitRowsContainer');
    container.innerHTML = splitRows.map((r, i) => `
        <div class="split-row">
            <select class="split-project" onchange="onSplitRowChange(${i}, 'project', this.value)">
                <option value="">Select project…</option>
                ${canonicalProjects.map(p =>
                    `<option value="${escapeForAttr(p)}" ${p === r.project ? 'selected' : ''}>${escapeHtml(p)}</option>`
                ).join('')}
            </select>
            <input type="number" step="0.01" min="0" class="split-amount" placeholder="Amount"
                   value="${r.amount !== '' && r.amount != null ? r.amount : ''}"
                   oninput="onSplitRowChange(${i}, 'amount', this.value)">
            <button class="btn-icon btn-danger" type="button" onclick="removeSplitRow(${i})"
                    ${splitRows.length <= 2 ? 'disabled' : ''} title="Remove">&times;</button>
        </div>
    `).join('');
}

// Update state WITHOUT re-rendering rows (keeps input focus while typing).
function onSplitRowChange(i, field, value) {
    if (!splitRows[i]) return;
    splitRows[i][field] = value;
    updateSplitValidation();
}

function addSplitRow() {
    splitRows.push({ project: '', amount: '' });
    renderSplitRows();
    updateSplitValidation();
}

function removeSplitRow(i) {
    if (splitRows.length <= 2) return;
    splitRows.splice(i, 1);
    renderSplitRows();
    updateSplitValidation();
}

function updateSplitValidation() {
    let sum = 0;
    let allFilled = true;
    const chosen = [];
    splitRows.forEach(r => {
        const amt = parseFloat(r.amount);
        if (!r.project || isNaN(amt) || amt <= 0) allFilled = false;
        if (!isNaN(amt)) sum += amt;
        if (r.project) chosen.push(r.project);
    });
    const remaining = splitBillTotal - sum;
    document.getElementById('splitAllocated').textContent = formatIndianCurrency(sum);
    document.getElementById('splitRemaining').textContent = formatIndianCurrency(remaining);

    const enough = splitRows.length >= 2;
    const noDup = new Set(chosen).size === chosen.length;
    const balanced = Math.abs(remaining) < 0.01;
    const ok = enough && noDup && allFilled && balanced;

    const msg = document.getElementById('splitStatusMsg');
    if (!enough) msg.textContent = 'Add at least 2 projects';
    else if (!noDup) msg.textContent = 'A project is used twice';
    else if (!allFilled) msg.textContent = 'Fill every row (project + amount)';
    else if (!balanced) msg.textContent = remaining > 0 ? 'Under-allocated' : 'Over-allocated';
    else msg.textContent = 'Balanced ✓';
    msg.className = 'split-status ' + (ok ? 'ok' : 'warn');

    document.getElementById('applySplitBtn').disabled = !ok;
}

async function saveSplit() {
    if (!splitBillId) return;
    const allocations = splitRows.map(r => ({
        project: r.project,
        amount: parseFloat(r.amount)
    }));
    try {
        const res = await fetch(`/api/bills/stored/${splitBillId}/split`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ allocations })
        });
        const data = await res.json();
        if (data.success) {
            showToast(data.message || 'Bill split saved', 'success');
            closeSplitModal();
            await loadStoredBills();
            await loadSummary();
        } else {
            showToast(data.error || 'Failed to split bill', 'error');
        }
    } catch (e) {
        console.error('saveSplit error:', e);
        showToast('Failed to split bill', 'error');
    }
}

// Un-split: assign the whole bill to a single project (the first chosen one).
async function unsplitBill() {
    if (!splitBillId) return;
    const target = splitRows.map(r => r.project).find(Boolean) || '';
    if (!target) {
        showToast('Pick a project to assign the whole bill to', 'error');
        return;
    }
    try {
        const res = await fetch(`/api/bills/stored/${splitBillId}/project`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ project: target })
        });
        const data = await res.json();
        if (data.success) {
            showToast('Bill un-split — assigned to one project', 'success');
            closeSplitModal();
            await loadStoredBills();
            await loadSummary();
        } else {
            showToast(data.error || 'Failed to un-split', 'error');
        }
    } catch (e) {
        console.error('unsplitBill error:', e);
        showToast('Failed to un-split', 'error');
    }
}

// ============================================================================
// INVOICE DETAIL
// ============================================================================

async function viewInvoiceDetail(invoiceId) {
    try {
        const response = await fetch(`/api/bills/stored/${invoiceId}`);
        const data = await response.json();

        if (!data.success) {
            showToast('Failed to load invoice details', 'error');
            return;
        }

        const bill = data.bill;
        const items = bill.line_items || [];

        document.getElementById('modalTitle').textContent = `Invoice: ${bill.invoice_number || 'N/A'}`;
        document.getElementById('modalBody').innerHTML = `
            <div class="detail-section">
                <div class="detail-section-title">Invoice Header</div>
                <div class="detail-grid">
                    ${detailItem('Invoice Number', bill.invoice_number)}
                    ${detailItem('Invoice Date', VismaDate.format(bill.invoice_date))}
                    ${detailItem('E-Way Bill', bill.eway_bill_number)}
                    ${detailItem('IRN', bill.irn)}
                    ${detailItem('Ack Number', bill.ack_number)}
                    ${detailItem('Vehicle Number', bill.vehicle_number)}
                </div>
            </div>

            <div class="detail-section">
                <div class="detail-section-title">Vendor Details</div>
                <div class="detail-grid">
                    ${detailItem('Name', bill.vendor_name)}
                    ${detailItem('GSTIN', bill.vendor_gstin)}
                    ${detailItem('Address', bill.vendor_address)}
                    ${detailItem('State', bill.vendor_state)}
                    ${detailItem('PAN', bill.vendor_pan)}
                    ${detailItem('Phone', bill.vendor_phone)}
                    ${detailItem('Bank', bill.vendor_bank_name)}
                    ${detailItem('Account', bill.vendor_bank_account)}
                    ${detailItem('IFSC', bill.vendor_bank_ifsc)}
                </div>
            </div>

            <div class="detail-section">
                <div class="detail-section-title">Buyer Details</div>
                <div class="detail-grid">
                    ${detailItem('Name', bill.buyer_name)}
                    ${detailItem('GSTIN', bill.buyer_gstin)}
                    ${detailItem('Address', bill.buyer_address)}
                    ${detailItem('State', bill.buyer_state)}
                </div>
            </div>

            <div class="detail-section">
                <div class="detail-section-title">Line Items (${items.length})</div>
                ${items.length > 0 ? `
                <div style="overflow-x: auto;">
                <table class="line-items-table">
                    <thead>
                        <tr>
                            <th>#</th>
                            <th>Description</th>
                            <th>HSN</th>
                            <th class="text-right">Qty</th>
                            <th>UOM</th>
                            <th class="text-right">Rate</th>
                            <th class="text-right">Taxable</th>
                            <th class="text-right">GST</th>
                            <th class="text-right">Amount</th>
                        </tr>
                    </thead>
                    <tbody>
                        ${items.map(item => `
                        <tr>
                            <td>${item.sl_no || '-'}</td>
                            <td style="max-width: 200px;">${item.description || '-'}</td>
                            <td>${item.hsn_sac_code || '-'}</td>
                            <td class="text-right">${item.quantity || 0}</td>
                            <td>${item.uom || '-'}</td>
                            <td class="text-right">${formatNumber(item.rate_per_unit)}</td>
                            <td class="text-right">${formatNumber(item.taxable_value)}</td>
                            <td class="text-right">${formatNumber((item.cgst_amount || 0) + (item.sgst_amount || 0) + (item.igst_amount || 0))}</td>
                            <td class="text-right">${formatNumber(item.amount)}</td>
                        </tr>
                        `).join('')}
                    </tbody>
                </table>
                </div>
                ` : '<p class="empty-text">No line items</p>'}
            </div>

            <div class="detail-section">
                <div class="detail-section-title">Tax Summary</div>
                <div class="detail-grid">
                    ${detailItem('Subtotal', formatIndianCurrency(bill.subtotal))}
                    ${detailItem('CGST', formatIndianCurrency(bill.total_cgst))}
                    ${detailItem('SGST', formatIndianCurrency(bill.total_sgst))}
                    ${detailItem('IGST', formatIndianCurrency(bill.total_igst))}
                    ${detailItem('Other Charges', formatIndianCurrency(bill.other_charges))}
                    ${detailItem('Round Off', formatNumber(bill.round_off))}
                    ${detailItem('Total Amount', formatIndianCurrency(bill.total_amount), true)}
                </div>
            </div>
        `;

        detailModal.classList.add('show');
    } catch (error) {
        console.error('Error loading invoice detail:', error);
        showToast('Failed to load invoice details', 'error');
    }
}

function detailItem(label, value, highlight = false) {
    const displayValue = value || '-';
    const emptyClass = !value ? 'empty' : '';
    const style = highlight ? 'font-size: 1.25rem; color: var(--success-color); font-weight: 600;' : '';

    return `
        <div class="detail-item">
            <span class="detail-label">${label}</span>
            <span class="detail-value ${emptyClass}" style="${style}">${displayValue}</span>
        </div>
    `;
}

async function deleteInvoice(invoiceId) {
    if (!confirm('Are you sure you want to delete this invoice?')) return;

    try {
        const response = await fetch(`/api/bills/stored/${invoiceId}`, { method: 'DELETE' });
        const data = await response.json();

        if (data.success) {
            showToast('Invoice deleted', 'success');
            refreshData();
        } else {
            showToast(data.error || 'Failed to delete', 'error');
        }
    } catch (error) {
        console.error('Error deleting invoice:', error);
        showToast('Failed to delete invoice', 'error');
    }
}

// ============================================================================
// UPLOAD MODAL
// ============================================================================

function openUploadModal() {
    resetUploadModal();
    uploadModal.classList.add('show');
}

function closeUploadModal() {
    uploadModal.classList.remove('show');
    resetUploadModal();
}

function resetUploadModal() {
    fileQueue = [];
    processedResults = [];
    rawResults = [];
    renderQueue();
    document.getElementById('processingStatus').style.display = 'none';
    document.getElementById('resultsPreview').style.display = 'none';
    document.getElementById('uploadArea').style.display = 'block';
    processBtn.disabled = true;
    processBtn.innerHTML = `
        <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <circle cx="12" cy="12" r="10"></circle>
            <polygon points="10 8 16 12 10 16 10 8"></polygon>
        </svg>
        Process Bills
    `;
}

function closeDetailModal() {
    detailModal.classList.remove('show');
}

// ============================================================================
// FILE HANDLING
// ============================================================================

function handleDragOver(e) {
    e.preventDefault();
    uploadArea.classList.add('dragover');
}

function handleDragLeave(e) {
    e.preventDefault();
    uploadArea.classList.remove('dragover');
}

function handleDrop(e) {
    e.preventDefault();
    uploadArea.classList.remove('dragover');
    addFilesToQueue(Array.from(e.dataTransfer.files));
}

function handleFileSelect(e) {
    addFilesToQueue(Array.from(e.target.files));
    fileInput.value = '';
}

function addFilesToQueue(files) {
    const validExtensions = ['.jpg', '.jpeg', '.png', '.pdf', '.webp'];

    files.forEach(file => {
        const ext = '.' + file.name.split('.').pop().toLowerCase();
        if (validExtensions.includes(ext)) {
            if (!fileQueue.some(f => f.name === file.name && f.size === file.size)) {
                fileQueue.push(file);
            }
        } else {
            showToast(`Skipped ${file.name}: Unsupported format`, 'error');
        }
    });

    renderQueue();
}

function renderQueue() {
    document.getElementById('fileCount').textContent = fileQueue.length;

    if (fileQueue.length === 0) {
        fileQueueEl.classList.remove('show');
        processBtn.disabled = true;
        return;
    }

    fileQueueEl.classList.add('show');
    processBtn.disabled = false;

    queueList.innerHTML = fileQueue.map((file, idx) => `
        <div class="queue-item">
            <div class="queue-item-icon">${getFileIcon(file.name)}</div>
            <div class="queue-item-info">
                <div class="queue-item-name">${file.name}</div>
                <div class="queue-item-size">${formatFileSize(file.size)}</div>
            </div>
            <button class="queue-item-remove" onclick="removeFromQueue(${idx})">
                <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><line x1="18" y1="6" x2="6" y2="18"></line><line x1="6" y1="6" x2="18" y2="18"></line></svg>
            </button>
        </div>
    `).join('');
}

function removeFromQueue(index) {
    fileQueue.splice(index, 1);
    renderQueue();
}

function clearQueue() {
    fileQueue = [];
    renderQueue();
}

function getFileIcon(filename) {
    const ext = filename.split('.').pop().toLowerCase();
    if (ext === 'pdf') {
        return `<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path><polyline points="14 2 14 8 20 8"></polyline></svg>`;
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"></rect><circle cx="8.5" cy="8.5" r="1.5"></circle><polyline points="21 15 16 10 5 21"></polyline></svg>`;
}

function formatFileSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

// ============================================================================
// PROCESSING
// ============================================================================

let processingStartTime = null;
let totalProcessingTime = 0;

const LOG_ICONS = { 'info': '○', 'success': '✓', 'error': '✗', 'duplicate': '⚠' };

function renderLogEntry(container, entry) {
    const el = document.createElement('div');
    el.className = `log-entry log-${entry.status}`;
    const icon = LOG_ICONS[entry.status] || '○';
    el.innerHTML = `<span class="log-time">${entry.time}</span> <span class="log-icon">${icon}</span> <span class="log-msg">${entry.message}</span>`;
    container.appendChild(el);
}

function addProcessingLog(message, status = 'info') {
    const timestamp = new Date().toLocaleTimeString('en-US', { hour12: false });
    const entry = { time: timestamp, status, message };
    processingLog.push(entry);   // keep a persistent copy for the results view

    const logsContainer = document.getElementById('processingLogs');
    if (logsContainer) {
        renderLogEntry(logsContainer, entry);
        logsContainer.scrollTop = logsContainer.scrollHeight;
    }
}

// Re-draw the whole captured log into a container (used by the results view so
// the full processing trace — including every failure reason — stays visible
// after processing finishes).
function renderProcessingLog(container) {
    if (!container) return;
    container.innerHTML = '';
    processingLog.forEach(entry => renderLogEntry(container, entry));
}

function clearProcessingLogs() {
    processingLog = [];
    document.getElementById('processingLogs').innerHTML = '';
}

function formatDuration(ms) {
    if (ms < 1000) return `${ms}ms`;
    const seconds = Math.floor(ms / 1000);
    const minutes = Math.floor(seconds / 60);
    const remainingSeconds = seconds % 60;
    if (minutes > 0) {
        return `${minutes}m ${remainingSeconds}s`;
    }
    return `${seconds}.${Math.floor((ms % 1000) / 100)}s`;
}

async function processFiles() {
    if (fileQueue.length === 0) return;

    // Show processing status
    document.getElementById('uploadArea').style.display = 'none';
    fileQueueEl.classList.remove('show');
    document.getElementById('processingStatus').style.display = 'block';
    processBtn.disabled = true;

    const total = fileQueue.length;
    let processed = 0;
    processedResults = [];
    rawResults = [];

    // Clear logs and start timer
    clearProcessingLogs();
    processingStartTime = Date.now();
    addProcessingLog(`Starting batch processing of ${total} file${total > 1 ? 's' : ''}...`, 'info');

    updateProgress(0, total);

    // Bounded concurrency pool: several files extract at once instead of
    // waiting for each Gemini round-trip in turn. Wall-clock ≈ the slowest
    // file, not the sum. Capped well under the paid-tier RPM, leaving room
    // for any A2 re-extraction calls.
    const files = fileQueue.slice();           // snapshot of the queue
    // Per-file result slots so the final order matches the queue order
    // regardless of which file's extraction finishes first.
    const rawSlots = new Array(total).fill(null);
    const displaySlots = new Array(total).fill(null);
    let nextIndex = 0;

    async function worker() {
        while (true) {
            const i = nextIndex++;
            if (i >= total) return;
            const file = files[i];
            const fileStartTime = Date.now();
            const tag = `<b>${file.name}</b>`;
            addProcessingLog(`${tag} — uploading &amp; extracting…`, 'info');

            try {
                const result = await uploadAndProcessFile(file);
                const fileTime = Date.now() - fileStartTime;

                if (result.success) {
                    rawSlots[i] = result.results;

                    // Log the two stages — EXTRACTION then DATABASE SAVE — as
                    // separate lines so it's obvious which one failed.
                    const items = result.display_data || [];
                    items.forEach((item, pi) => {
                        const pageTag = items.length > 1 ? ` (page ${item.page || pi + 1})` : '';
                        const inv = item.invoice_number || 'N/A';

                        if (!item.success) {
                            addProcessingLog(`${tag}${pageTag}: extraction failed — ${item.error || 'could not read bill'}`, 'error');
                            return;
                        }

                        // Extraction worked — show what was read, then the DB result.
                        addProcessingLog(`${tag}${pageTag}: extracted Invoice #${inv} — ${item.vendor_name || 'Unknown vendor'}, ${formatIndianCurrency(item.total_amount)}`, 'info');

                        if (item.is_duplicate) {
                            addProcessingLog(`&rarr; duplicate — Invoice #${inv} already in database, skipped`, 'duplicate');
                        } else if (item.db_saved) {
                            addProcessingLog(`&rarr; saved to database (ID ${item.invoice_id}) in ${formatDuration(fileTime)}`, 'success');
                        } else {
                            addProcessingLog(`&rarr; SAVE FAILED — ${item.db_error || 'database error'}`, 'error');
                        }
                    });
                    displaySlots[i] = items;
                } else {
                    addProcessingLog(`${tag}: processing failed — ${result.error || 'Unknown error'}`, 'error');
                    displaySlots[i] = [{
                        success: false,
                        error: result.error || 'Unknown error',
                        filename: file.name
                    }];
                }
            } catch (error) {
                addProcessingLog(`${tag}: request error — ${error.message || 'Processing failed'}`, 'error');
                displaySlots[i] = [{
                    success: false,
                    error: error.message || 'Processing failed',
                    filename: file.name
                }];
            }

            processed++;
            updateProgress(processed, total);
            document.getElementById('processingText').textContent =
                `Processed ${processed} of ${total}...`;
        }
    }

    const poolSize = Math.min(MAX_CONCURRENT_UPLOADS, total);
    await Promise.all(Array.from({ length: poolSize }, () => worker()));

    // Flatten the per-file slots back into queue order.
    for (let i = 0; i < total; i++) {
        if (rawSlots[i]) rawResults.push(...rawSlots[i]);
        if (displaySlots[i]) processedResults.push(...displaySlots[i]);
    }

    // Calculate total time
    totalProcessingTime = Date.now() - processingStartTime;
    addProcessingLog(`Completed in ${formatDuration(totalProcessingTime)}`, 'info');

    // Show results
    showProcessingResults();
}

// Client-side ceiling for a single file. Kept just above the server's gunicorn
// --timeout (300s) so the browser waits out a legitimately slow extraction but
// still gives a clean message instead of hanging forever on a dead connection.
const UPLOAD_TIMEOUT_MS = 310000;

// Read a response as JSON, but NEVER blindly call response.json(): when the
// server times out, a proxy/gateway returns an HTML error page, and JSON.parse
// on "<!DOCTYPE html>..." throws the cryptic "Unexpected token '<'". Surface a
// human-readable reason instead, derived from the HTTP status.
async function readJsonResponse(response) {
    const raw = await response.text();
    const looksLikeJson = raw.trim().startsWith('{') || raw.trim().startsWith('[');

    if (looksLikeJson) {
        try {
            return JSON.parse(raw);
        } catch (e) {
            // fall through to the friendly message below
        }
    }

    // Non-JSON body (HTML error page, empty, or proxy text). Map the status to
    // something the user can act on.
    if (response.status === 502 || response.status === 503 || response.status === 504) {
        throw new Error('Server timed out while reading this bill — it may be large or the AI service was slow. Try again, or split a multi-page PDF.');
    }
    if (response.status === 413) {
        throw new Error('File too large for the server to accept.');
    }
    if (response.status === 401 || response.status === 403) {
        throw new Error('Session expired — please log in again and retry.');
    }
    if (!response.ok) {
        throw new Error(`Server error ${response.status} while processing this bill.`);
    }
    throw new Error('Server returned an unexpected (non-JSON) response.');
}

async function uploadAndProcessFile(file) {
    const formData = new FormData();
    formData.append('file', file);

    // Abort a request that overruns the server budget so it fails cleanly
    // instead of leaving the worker slot and the UI hanging indefinitely.
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), UPLOAD_TIMEOUT_MS);

    let response;
    try {
        response = await fetch('/api/bills/process', {
            method: 'POST',
            body: formData,
            signal: controller.signal
        });
    } catch (err) {
        if (err.name === 'AbortError') {
            throw new Error('Timed out waiting for the server (over 5 minutes). The bill may be too large or the AI service is down.');
        }
        throw new Error(`Network error: ${err.message || 'could not reach the server'}`);
    } finally {
        clearTimeout(timer);
    }

    const data = await readJsonResponse(response);

    if (!response.ok) {
        throw new Error((data && data.error) || `Upload failed (HTTP ${response.status})`);
    }

    return data;
}

function updateProgress(current, total) {
    const percent = total > 0 ? (current / total) * 100 : 0;
    document.getElementById('progressFill').style.width = percent + '%';
    document.getElementById('progressText').textContent = `${current} / ${total}`;
}

function showProcessingResults() {
    document.getElementById('processingStatus').style.display = 'none';
    document.getElementById('resultsPreview').style.display = 'block';

    // "Success" means the bill actually landed in the database — not merely that
    // extraction worked. A bill that extracted but failed to save counts as an error.
    const isSaved = r => r.success && r.db_saved && !r.is_duplicate;
    const successCount = processedResults.filter(isSaved).length;
    const duplicateCount = processedResults.filter(r => r.is_duplicate).length;
    const errorCount = processedResults.filter(r => !isSaved(r) && !r.is_duplicate).length;

    // Carry the full progress log into the results view. Auto-expand it when
    // anything failed so the reason is visible without a click.
    renderProcessingLog(document.getElementById('resultsLog'));
    const logPanel = document.getElementById('resultsLogPanel');
    if (logPanel) logPanel.open = errorCount > 0;

    document.getElementById('successCount').textContent = successCount;

    // Show total processing time
    const timeDisplay = document.getElementById('totalTimeDisplay');
    if (totalProcessingTime > 0) {
        timeDisplay.innerHTML = `<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><polyline points="12 6 12 12 16 14"></polyline></svg> ${formatDuration(totalProcessingTime)}`;
    }
    document.getElementById('errorCount').textContent = errorCount + duplicateCount;

    document.getElementById('resultsList').innerHTML = processedResults.map(result => {
        // Determine the status class and icon
        let statusClass = 'error';
        let icon = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="15" y1="9" x2="9" y2="15"></line><line x1="9" y1="9" x2="15" y2="15"></line></svg>';

        const savedOk = result.success && result.db_saved;
        if (result.is_duplicate) {
            statusClass = 'duplicate';
            icon = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"></path><line x1="12" y1="9" x2="12" y2="13"></line><line x1="12" y1="17" x2="12.01" y2="17"></line></svg>';
        } else if (savedOk) {
            statusClass = 'success';
            icon = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path><polyline points="22 4 12 14.01 9 11.01"></polyline></svg>';
        }

        // Build the detail message
        let detailMessage = '';
        if (result.is_duplicate && result.existing_bill) {
            const existing = result.existing_bill;
            detailMessage = `<span class="duplicate-warning">DUPLICATE BILL</span> - Already processed on ${VismaDate.format(existing.created_at, 'N/A')}<br>Existing: Invoice #${existing.invoice_number} | ${existing.vendor_name || 'Unknown Vendor'} | ${formatIndianCurrency(existing.total_amount)}`;
        } else if (result.is_duplicate) {
            detailMessage = `<span class="duplicate-warning">DUPLICATE BILL</span> - Invoice #${result.invoice_number || 'N/A'} already exists`;
        } else if (savedOk) {
            detailMessage = `Invoice: ${result.invoice_number || 'N/A'} | ${result.vendor_name || 'Unknown Vendor'} | ${formatIndianCurrency(result.total_amount)}`;
        } else if (result.success) {
            // Extracted but the DB insert failed — this is the silent-loss case.
            detailMessage = `<span class="duplicate-warning">NOT SAVED</span> - Extracted Invoice #${result.invoice_number || 'N/A'} but could not save: ${result.db_error || 'database error'}`;
        } else {
            detailMessage = `Error: ${result.error}`;
        }

        return `
            <div class="result-item ${statusClass}">
                <div class="result-icon">${icon}</div>
                <div class="result-info">
                    <div class="result-filename">${result.filename || 'Unknown'}</div>
                    <div class="result-detail">${detailMessage}</div>
                </div>
            </div>
        `;
    }).join('');

    // Update button to close
    processBtn.disabled = false;
    processBtn.innerHTML = 'Done';
    processBtn.onclick = () => {
        closeUploadModal();
        refreshData();
    };

    fileQueue = [];
}

// ============================================================================
// EXPORT
// ============================================================================

async function exportAllBills() {
    if (storedBills.length === 0) {
        showToast('No bills to export', 'error');
        return;
    }

    showToast('Preparing export...', 'info');

    // Fetch all bill details for export
    const allBillData = [];
    for (const bill of storedBills) {
        try {
            const response = await fetch(`/api/bills/stored/${bill.id}`);
            const data = await response.json();
            if (data.success) {
                allBillData.push({
                    success: true,
                    data: {
                        invoice_header: {
                            invoice_number: data.bill.invoice_number,
                            invoice_date: data.bill.invoice_date,
                            irn: data.bill.irn,
                            ack_number: data.bill.ack_number,
                            eway_bill_number: data.bill.eway_bill_number
                        },
                        vendor: {
                            name: data.bill.vendor_name,
                            gstin: data.bill.vendor_gstin,
                            address: data.bill.vendor_address
                        },
                        buyer: {
                            name: data.bill.buyer_name,
                            gstin: data.bill.buyer_gstin
                        },
                        taxes: {
                            subtotal: data.bill.subtotal,
                            total_cgst: data.bill.total_cgst,
                            total_sgst: data.bill.total_sgst,
                            total_igst: data.bill.total_igst,
                            total_amount: data.bill.total_amount,
                            round_off: data.bill.round_off
                        },
                        transport: {
                            vehicle_number: data.bill.vehicle_number
                        },
                        project: data.bill.project,
                        line_items: data.bill.line_items
                    },
                    filename: data.bill.filename
                });
            }
        } catch (error) {
            console.error('Error fetching bill for export:', error);
        }
    }

    // Download
    try {
        const response = await fetch('/api/bills/download', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ results: allBillData })
        });

        if (!response.ok) throw new Error('Download failed');

        const blob = await response.blob();
        const url = window.URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = `all_bills_export_${new Date().toISOString().slice(0, 10)}.xlsx`;
        document.body.appendChild(a);
        a.click();
        window.URL.revokeObjectURL(url);
        document.body.removeChild(a);

        showToast('Export downloaded!', 'success');
    } catch (error) {
        console.error('Export error:', error);
        showToast('Export failed', 'error');
    }
}

// ============================================================================
// UTILITIES
// ============================================================================

function formatIndianCurrency(amount) {
    if (!amount || isNaN(amount)) return '0';
    const num = parseFloat(amount);
    const isNegative = num < 0;
    const absNum = Math.abs(num);

    const parts = absNum.toFixed(2).split('.');
    let intPart = parts[0];
    const decPart = parts[1];

    if (intPart.length > 3) {
        let result = intPart.slice(-3);
        intPart = intPart.slice(0, -3);
        while (intPart.length > 0) {
            result = intPart.slice(-2) + ',' + result;
            intPart = intPart.slice(0, -2);
        }
        intPart = result;
    }

    const formatted = decPart === '00' ? intPart : intPart + '.' + decPart;
    return (isNegative ? '-' : '') + formatted;
}

function formatNumber(num) {
    if (!num || isNaN(num)) return '0';
    return parseFloat(num).toLocaleString('en-IN', { maximumFractionDigits: 2 });
}

function truncate(str, maxLength) {
    if (!str) return '';
    if (str.length <= maxLength) return str;
    return str.substring(0, maxLength) + '...';
}

function showToast(message, type = 'info') {
    toast.textContent = message;
    toast.className = 'toast show ' + type;
    setTimeout(() => toast.classList.remove('show'), 3000);
}

// ============================================================================
// EDIT MODAL FUNCTIONS
// ============================================================================

async function openEditModal(invoiceId) {

    try {
        // Fetch full bill details
        const response = await fetch(`/api/bills/stored/${invoiceId}`);
        const data = await response.json();

        if (!data.success) {
            showToast('Failed to load invoice details', 'error');
            return;
        }

        currentEditBill = data.bill;
        editLineItems = [...(currentEditBill.line_items || [])];

        // Populate form fields
        populateEditForm(currentEditBill);

        // Render line items
        renderEditLineItems();

        // Populate project suggestions
        populateProjectSuggestions();

        // Load document viewer
        loadDocumentViewer(currentEditBill.filename);

        // Show modal
        document.getElementById('editModal').classList.add('show');
        document.getElementById('editModalTitle').textContent = `Edit Invoice: ${currentEditBill.invoice_number || 'N/A'}`;

    } catch (error) {
        console.error('Error opening edit modal:', error);
        showToast('Failed to open edit modal', 'error');
    }
}

function closeEditModal() {
    document.getElementById('editModal').classList.remove('show');
    currentEditBill = null;
    editLineItems = [];
    pdfDoc = null;
    currentPdfPage = 1;
    currentZoom = 1;

    // Clear document container
    document.getElementById('documentContainer').innerHTML = `
        <div class="document-placeholder">
            <svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1">
                <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                <polyline points="14 2 14 8 20 8"></polyline>
            </svg>
            <p>Loading document...</p>
        </div>
    `;
}

function populateEditForm(bill) {
    // Invoice Header
    document.getElementById('edit_invoice_number').value = bill.invoice_number || '';
    document.getElementById('edit_invoice_date').value = formatDateForInput(bill.invoice_date);
    document.getElementById('edit_irn').value = bill.irn || '';
    document.getElementById('edit_ack_number').value = bill.ack_number || '';
    document.getElementById('edit_eway_bill_number').value = bill.eway_bill_number || '';
    document.getElementById('edit_project').value = bill.project || '';

    // Vendor Details
    document.getElementById('edit_vendor_name').value = bill.vendor_name || '';
    document.getElementById('edit_vendor_gstin').value = bill.vendor_gstin || '';
    document.getElementById('edit_vendor_pan').value = bill.vendor_pan || '';
    document.getElementById('edit_vendor_address').value = bill.vendor_address || '';
    document.getElementById('edit_vendor_state').value = bill.vendor_state || '';
    document.getElementById('edit_vendor_phone').value = bill.vendor_phone || '';
    document.getElementById('edit_vendor_bank_name').value = bill.vendor_bank_name || '';
    document.getElementById('edit_vendor_bank_account').value = bill.vendor_bank_account || '';
    document.getElementById('edit_vendor_bank_ifsc').value = bill.vendor_bank_ifsc || '';

    // Buyer Details
    document.getElementById('edit_buyer_name').value = bill.buyer_name || '';
    document.getElementById('edit_buyer_gstin').value = bill.buyer_gstin || '';
    document.getElementById('edit_buyer_state').value = bill.buyer_state || '';
    document.getElementById('edit_buyer_address').value = bill.buyer_address || '';

    // Ship-To Details
    document.getElementById('edit_ship_to_name').value = bill.ship_to_name || '';
    document.getElementById('edit_ship_to_address').value = bill.ship_to_address || '';

    // Totals
    document.getElementById('edit_subtotal').value = bill.subtotal || 0;
    document.getElementById('edit_total_cgst').value = bill.total_cgst || 0;
    document.getElementById('edit_total_sgst').value = bill.total_sgst || 0;
    document.getElementById('edit_total_igst').value = bill.total_igst || 0;
    document.getElementById('edit_other_charges').value = bill.other_charges || 0;
    document.getElementById('edit_round_off').value = bill.round_off || 0;
    document.getElementById('edit_total_amount').value = bill.total_amount || 0;
    document.getElementById('edit_amount_in_words').value = bill.amount_in_words || '';

    // Transport
    document.getElementById('edit_vehicle_number').value = bill.vehicle_number || '';
    document.getElementById('edit_transporter_name').value = bill.transporter_name || '';
}

function formatDateForInput(dateStr) {
    // Server sends dd-mm-yyyy; the extractor may send anything. new Date()
    // can't read day-first strings, so parse explicitly. Local, not UTC.
    return VismaDate.iso(dateStr);
}

let editProjectHighlightIndex = -1;

function populateProjectSuggestions() {
    const input = document.getElementById('edit_project');
    const suggestionsEl = document.getElementById('editProjectSuggestions');
    if (!input || !suggestionsEl) return;

    // Remove old listeners to avoid duplicates
    input.removeEventListener('input', handleEditProjectInput);
    input.removeEventListener('keydown', handleEditProjectKeydown);
    input.removeEventListener('focus', handleEditProjectFocus);

    input.addEventListener('input', handleEditProjectInput);
    input.addEventListener('keydown', handleEditProjectKeydown);
    input.addEventListener('focus', handleEditProjectFocus);

    // Close on outside click
    document.addEventListener('click', (e) => {
        if (!e.target.closest('.edit-project-group')) {
            suggestionsEl.style.display = 'none';
        }
    });
}

function handleEditProjectFocus() {
    renderEditProjectSuggestions();
}

function handleEditProjectInput() {
    editProjectHighlightIndex = -1;
    renderEditProjectSuggestions();
}

function renderEditProjectSuggestions() {
    const input = document.getElementById('edit_project');
    const suggestionsEl = document.getElementById('editProjectSuggestions');
    if (!input || !suggestionsEl) return;

    const value = input.value.toLowerCase().trim();
    // Canonical-only suggestions in the full-bill edit modal
    let filtered = canonicalProjects.filter(p => p.toLowerCase().includes(value));

    if (filtered.length === 0 && !value) {
        filtered = [...canonicalProjects];
    }

    if (filtered.length === 0) {
        suggestionsEl.style.display = 'none';
        return;
    }

    suggestionsEl.innerHTML = filtered.map((project, idx) => {
        const highlightClass = idx === editProjectHighlightIndex ? 'highlighted' : '';
        return `<div class="project-suggestion ${highlightClass}" data-value="${escapeForAttr(project)}">${escapeHtml(project)}</div>`;
    }).join('');

    suggestionsEl.querySelectorAll('.project-suggestion').forEach(el => {
        el.addEventListener('click', (e) => {
            e.stopPropagation();
            input.value = el.dataset.value;
            suggestionsEl.style.display = 'none';
            editProjectHighlightIndex = -1;
        });
    });

    suggestionsEl.style.display = 'block';
}

function handleEditProjectKeydown(event) {
    const suggestionsEl = document.getElementById('editProjectSuggestions');
    const input = document.getElementById('edit_project');
    if (!suggestionsEl || suggestionsEl.style.display === 'none') return;

    const items = suggestionsEl.querySelectorAll('.project-suggestion');
    const totalItems = items.length;

    if (event.key === 'ArrowDown') {
        event.preventDefault();
        if (totalItems > 0) {
            editProjectHighlightIndex = (editProjectHighlightIndex + 1) % totalItems;
            updateEditProjectHighlight(items);
        }
    } else if (event.key === 'ArrowUp') {
        event.preventDefault();
        if (totalItems > 0) {
            editProjectHighlightIndex = editProjectHighlightIndex <= 0 ? totalItems - 1 : editProjectHighlightIndex - 1;
            updateEditProjectHighlight(items);
        }
    } else if (event.key === 'Tab') {
        if (editProjectHighlightIndex >= 0 && items[editProjectHighlightIndex]) {
            event.preventDefault();
            input.value = items[editProjectHighlightIndex].dataset.value;
            suggestionsEl.style.display = 'none';
            editProjectHighlightIndex = -1;
        } else if (totalItems > 0 && suggestionsEl.style.display === 'block') {
            // Let Tab move to next field naturally if nothing highlighted
        }
    } else if (event.key === 'Enter') {
        if (editProjectHighlightIndex >= 0 && items[editProjectHighlightIndex]) {
            event.preventDefault();
            input.value = items[editProjectHighlightIndex].dataset.value;
            suggestionsEl.style.display = 'none';
            editProjectHighlightIndex = -1;
        }
    } else if (event.key === 'Escape') {
        suggestionsEl.style.display = 'none';
        editProjectHighlightIndex = -1;
    }
}

function updateEditProjectHighlight(items) {
    items.forEach((item, idx) => {
        item.classList.toggle('highlighted', idx === editProjectHighlightIndex);
    });
    if (editProjectHighlightIndex >= 0 && items[editProjectHighlightIndex]) {
        items[editProjectHighlightIndex].scrollIntoView({ block: 'nearest' });
    }
}

function renderEditLineItems() {
    const tbody = document.getElementById('lineItemsBody');

    if (editLineItems.length === 0) {
        tbody.innerHTML = `
            <tr class="empty-row">
                <td colspan="12" class="text-center text-muted">
                    No line items. Click "Add Item" to add one.
                </td>
            </tr>
        `;
        return;
    }

    tbody.innerHTML = editLineItems.map((item, index) => `
        <tr data-index="${index}">
            <td>
                <input type="number" class="line-input line-input-sm" value="${item.sl_no || index + 1}"
                       onchange="updateLineItem(${index}, 'sl_no', this.value)">
            </td>
            <td>
                <input type="text" class="line-input line-input-desc" value="${escapeHtml(item.description || '')}"
                       onchange="updateLineItem(${index}, 'description', this.value)">
            </td>
            <td>
                <input type="text" class="line-input line-input-sm" value="${escapeHtml(item.hsn_sac_code || '')}"
                       onchange="updateLineItem(${index}, 'hsn_sac_code', this.value)">
            </td>
            <td>
                <input type="number" step="0.001" class="line-input line-input-num" value="${item.quantity || 0}"
                       onchange="updateLineItem(${index}, 'quantity', this.value)">
            </td>
            <td>
                <input type="text" class="line-input line-input-sm" value="${escapeHtml(item.uom || '')}"
                       onchange="updateLineItem(${index}, 'uom', this.value)">
            </td>
            <td>
                <input type="number" step="0.01" class="line-input line-input-num" value="${item.rate_per_unit || 0}"
                       onchange="updateLineItem(${index}, 'rate_per_unit', this.value)">
            </td>
            <td>
                <input type="number" step="0.01" class="line-input line-input-num" value="${item.taxable_value || 0}"
                       onchange="updateLineItem(${index}, 'taxable_value', this.value)">
            </td>
            <td>
                <input type="number" step="0.01" class="line-input line-input-sm" value="${item.cgst_rate || 0}"
                       onchange="updateLineItem(${index}, 'cgst_rate', this.value)">
            </td>
            <td>
                <input type="number" step="0.01" class="line-input line-input-sm" value="${item.sgst_rate || 0}"
                       onchange="updateLineItem(${index}, 'sgst_rate', this.value)">
            </td>
            <td>
                <input type="number" step="0.01" class="line-input line-input-sm" value="${item.igst_rate || 0}"
                       onchange="updateLineItem(${index}, 'igst_rate', this.value)">
            </td>
            <td>
                <input type="number" step="0.01" class="line-input line-input-num" value="${item.amount || 0}"
                       onchange="updateLineItem(${index}, 'amount', this.value)">
            </td>
            <td>
                <button type="button" class="btn-icon btn-danger btn-sm" onclick="removeLineItem(${index})" title="Remove Item">
                    <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <line x1="18" y1="6" x2="6" y2="18"></line>
                        <line x1="6" y1="6" x2="18" y2="18"></line>
                    </svg>
                </button>
            </td>
        </tr>
    `).join('');
}

function updateLineItem(index, field, value) {
    if (editLineItems[index]) {
        if (['sl_no', 'quantity', 'rate_per_unit', 'taxable_value', 'cgst_rate', 'cgst_amount',
             'sgst_rate', 'sgst_amount', 'igst_rate', 'igst_amount', 'amount',
             'discount_percent', 'discount_amount'].includes(field)) {
            editLineItems[index][field] = parseFloat(value) || 0;
        } else {
            editLineItems[index][field] = value;
        }
    }
}

function addLineItem() {
    const newItem = {
        sl_no: editLineItems.length + 1,
        description: '',
        hsn_sac_code: '',
        quantity: 0,
        uom: '',
        rate_per_unit: 0,
        discount_percent: 0,
        discount_amount: 0,
        taxable_value: 0,
        cgst_rate: 0,
        cgst_amount: 0,
        sgst_rate: 0,
        sgst_amount: 0,
        igst_rate: 0,
        igst_amount: 0,
        amount: 0
    };
    editLineItems.push(newItem);
    renderEditLineItems();

    // Scroll to the new item
    const tbody = document.getElementById('lineItemsBody');
    tbody.lastElementChild?.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function removeLineItem(index) {
    if (editLineItems.length === 1) {
        showToast('Cannot remove the last item', 'warning');
        return;
    }
    editLineItems.splice(index, 1);
    // Re-number items
    editLineItems.forEach((item, i) => item.sl_no = i + 1);
    renderEditLineItems();
}

// ============================================================================
// DOCUMENT VIEWER FUNCTIONS
// ============================================================================

async function loadDocumentViewer(filename) {
    const container = document.getElementById('documentContainer');
    const pdfControls = document.getElementById('pdfPageControls');

    if (!filename) {
        container.innerHTML = `
            <div class="document-placeholder">
                <svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1">
                    <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                    <polyline points="14 2 14 8 20 8"></polyline>
                </svg>
                <p>No document available</p>
            </div>
        `;
        pdfControls.style.display = 'none';
        return;
    }

    const fileUrl = `/api/bills/file/${encodeURIComponent(filename)}`;
    const ext = filename.toLowerCase().split('.').pop();

    if (ext === 'pdf') {
        // Load PDF
        pdfControls.style.display = 'flex';
        await loadPdfDocument(fileUrl);
    } else {
        // Load Image
        pdfControls.style.display = 'none';
        loadImageDocument(fileUrl);
    }
}

async function loadPdfDocument(url) {
    const container = document.getElementById('documentContainer');
    container.innerHTML = '<div class="document-loading"><div class="loading-spinner"></div><p>Loading PDF...</p></div>';

    try {
        // Set PDF.js worker
        pdfjsLib.GlobalWorkerOptions.workerSrc = 'https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.worker.min.js';

        pdfDoc = await pdfjsLib.getDocument(url).promise;
        totalPdfPages = pdfDoc.numPages;
        currentPdfPage = 1;

        document.getElementById('totalPages').textContent = totalPdfPages;
        document.getElementById('currentPage').textContent = currentPdfPage;

        // Create canvas for PDF rendering
        container.innerHTML = '<canvas id="pdfCanvas"></canvas>';
        await renderPdfPage(currentPdfPage);

    } catch (error) {
        console.error('Error loading PDF:', error);
        container.innerHTML = `
            <div class="document-placeholder error">
                <svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1">
                    <circle cx="12" cy="12" r="10"></circle>
                    <line x1="15" y1="9" x2="9" y2="15"></line>
                    <line x1="9" y1="9" x2="15" y2="15"></line>
                </svg>
                <p>Failed to load PDF</p>
            </div>
        `;
    }
}

async function renderPdfPage(pageNum) {
    if (!pdfDoc) return;

    try {
        const page = await pdfDoc.getPage(pageNum);
        const canvas = document.getElementById('pdfCanvas');
        const ctx = canvas.getContext('2d');

        // Calculate scale to fit container width
        const container = document.getElementById('documentContainer');
        const containerWidth = container.clientWidth - 20;
        const viewport = page.getViewport({ scale: 1 });
        const baseScale = containerWidth / viewport.width;
        const scaledViewport = page.getViewport({ scale: baseScale * currentZoom });

        canvas.width = scaledViewport.width;
        canvas.height = scaledViewport.height;

        await page.render({
            canvasContext: ctx,
            viewport: scaledViewport
        }).promise;

        document.getElementById('currentPage').textContent = pageNum;
        updateZoomDisplay();

    } catch (error) {
        console.error('Error rendering PDF page:', error);
    }
}

function changePdfPage(delta) {
    const newPage = currentPdfPage + delta;
    if (newPage >= 1 && newPage <= totalPdfPages) {
        currentPdfPage = newPage;
        renderPdfPage(currentPdfPage);
    }
}

function loadImageDocument(url) {
    const container = document.getElementById('documentContainer');
    container.innerHTML = `
        <div class="image-wrapper" id="imageWrapper">
            <img id="documentImage" src="${url}" alt="Invoice Document"
                 style="transform: scale(${currentZoom})"
                 onload="updateZoomDisplay()"
                 onerror="handleImageError()">
        </div>
    `;
}

function handleImageError() {
    const container = document.getElementById('documentContainer');
    container.innerHTML = `
        <div class="document-placeholder error">
            <svg xmlns="http://www.w3.org/2000/svg" width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1">
                <circle cx="12" cy="12" r="10"></circle>
                <line x1="15" y1="9" x2="9" y2="15"></line>
                <line x1="9" y1="9" x2="15" y2="15"></line>
            </svg>
            <p>Failed to load image</p>
        </div>
    `;
}

function adjustZoom(delta) {
    const newZoom = Math.max(0.25, Math.min(3, currentZoom + delta));
    if (newZoom !== currentZoom) {
        currentZoom = newZoom;
        applyZoom();
    }
}

function resetZoom() {
    currentZoom = 1;
    applyZoom();
}

function applyZoom() {
    const image = document.getElementById('documentImage');
    const canvas = document.getElementById('pdfCanvas');

    if (image) {
        image.style.transform = `scale(${currentZoom})`;
    } else if (canvas && pdfDoc) {
        renderPdfPage(currentPdfPage);
    }

    updateZoomDisplay();
}

function updateZoomDisplay() {
    document.getElementById('zoomLevel').textContent = Math.round(currentZoom * 100) + '%';
}

// ============================================================================
// SAVE EDIT CHANGES
// ============================================================================

async function saveEditChanges() {
    if (!currentEditBill) return;

    const saveBtn = document.getElementById('saveEditBtn');
    saveBtn.disabled = true;
    saveBtn.innerHTML = '<div class="btn-spinner"></div> Saving...';

    try {
        // Collect form data
        const formData = {
            invoice_number: document.getElementById('edit_invoice_number').value,
            invoice_date: document.getElementById('edit_invoice_date').value,
            irn: document.getElementById('edit_irn').value,
            ack_number: document.getElementById('edit_ack_number').value,
            eway_bill_number: document.getElementById('edit_eway_bill_number').value,
            project: document.getElementById('edit_project').value,

            vendor_name: document.getElementById('edit_vendor_name').value,
            vendor_gstin: document.getElementById('edit_vendor_gstin').value,
            vendor_pan: document.getElementById('edit_vendor_pan').value,
            vendor_address: document.getElementById('edit_vendor_address').value,
            vendor_state: document.getElementById('edit_vendor_state').value,
            vendor_phone: document.getElementById('edit_vendor_phone').value,
            vendor_bank_name: document.getElementById('edit_vendor_bank_name').value,
            vendor_bank_account: document.getElementById('edit_vendor_bank_account').value,
            vendor_bank_ifsc: document.getElementById('edit_vendor_bank_ifsc').value,

            buyer_name: document.getElementById('edit_buyer_name').value,
            buyer_gstin: document.getElementById('edit_buyer_gstin').value,
            buyer_state: document.getElementById('edit_buyer_state').value,
            buyer_address: document.getElementById('edit_buyer_address').value,

            ship_to_name: document.getElementById('edit_ship_to_name').value,
            ship_to_address: document.getElementById('edit_ship_to_address').value,

            subtotal: parseFloat(document.getElementById('edit_subtotal').value) || 0,
            total_cgst: parseFloat(document.getElementById('edit_total_cgst').value) || 0,
            total_sgst: parseFloat(document.getElementById('edit_total_sgst').value) || 0,
            total_igst: parseFloat(document.getElementById('edit_total_igst').value) || 0,
            other_charges: parseFloat(document.getElementById('edit_other_charges').value) || 0,
            round_off: parseFloat(document.getElementById('edit_round_off').value) || 0,
            total_amount: parseFloat(document.getElementById('edit_total_amount').value) || 0,
            amount_in_words: document.getElementById('edit_amount_in_words').value,

            vehicle_number: document.getElementById('edit_vehicle_number').value,
            transporter_name: document.getElementById('edit_transporter_name').value,

            line_items: editLineItems
        };

        const response = await fetch(`/api/bills/stored/${currentEditBill.id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(formData)
        });

        const result = await response.json();

        if (result.success) {
            showToast('Invoice updated successfully', 'success');
            closeEditModal();
            refreshData();
        } else {
            showToast(result.error || 'Failed to update invoice', 'error');
        }

    } catch (error) {
        console.error('Error saving changes:', error);
        showToast('Failed to save changes', 'error');
    } finally {
        saveBtn.disabled = false;
        saveBtn.innerHTML = `
            <svg xmlns="http://www.w3.org/2000/svg" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"></path>
                <polyline points="17 21 17 13 7 13 7 21"></polyline>
                <polyline points="7 3 7 8 15 8"></polyline>
            </svg>
            Save Changes
        `;
    }
}

// ============================================================================
// BULK UPLOAD FUNCTIONS
// ============================================================================

let bulkUploadFiles = [];

function initBulkUpload() {
    const bulkUploadModal = document.getElementById('bulkUploadModal');
    const bulkUploadArea = document.getElementById('bulkUploadArea');
    const bulkFileInput = document.getElementById('bulkFileInput');

    // Button to open modal
    document.getElementById('bulkUploadBtn').addEventListener('click', openBulkUploadModal);

    // Close modal events
    document.getElementById('closeBulkUploadModal').addEventListener('click', closeBulkUploadModal);
    document.getElementById('cancelBulkUpload').addEventListener('click', closeBulkUploadModal);
    bulkUploadModal.addEventListener('click', (e) => {
        if (e.target === bulkUploadModal) closeBulkUploadModal();
    });

    // Upload area events
    bulkUploadArea.addEventListener('click', () => bulkFileInput.click());
    bulkUploadArea.addEventListener('dragover', handleBulkDragOver);
    bulkUploadArea.addEventListener('dragleave', handleBulkDragLeave);
    bulkUploadArea.addEventListener('drop', handleBulkDrop);
    bulkFileInput.addEventListener('change', handleBulkFileSelect);

    // Start upload button
    document.getElementById('startBulkUpload').addEventListener('click', startBulkUpload);
}

function openBulkUploadModal() {
    bulkUploadFiles = [];
    document.getElementById('bulkUploadModal').classList.add('show');
    document.getElementById('bulkFileList').style.display = 'none';
    document.getElementById('bulkUploadProgress').style.display = 'none';
    document.getElementById('bulkUploadResults').style.display = 'none';
    document.getElementById('startBulkUpload').disabled = true;
    document.getElementById('bulkFileInput').value = '';
}

function closeBulkUploadModal() {
    document.getElementById('bulkUploadModal').classList.remove('show');
    bulkUploadFiles = [];
}

function handleBulkDragOver(e) {
    e.preventDefault();
    e.currentTarget.classList.add('drag-over');
}

function handleBulkDragLeave(e) {
    e.preventDefault();
    e.currentTarget.classList.remove('drag-over');
}

function handleBulkDrop(e) {
    e.preventDefault();
    e.currentTarget.classList.remove('drag-over');
    const files = Array.from(e.dataTransfer.files);
    addBulkFiles(files);
}

function handleBulkFileSelect(e) {
    const files = Array.from(e.target.files);
    addBulkFiles(files);
}

function addBulkFiles(files) {
    const allowedExtensions = ['.pdf', '.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'];

    files.forEach(file => {
        const ext = '.' + file.name.split('.').pop().toLowerCase();
        if (allowedExtensions.includes(ext)) {
            // Avoid duplicates
            if (!bulkUploadFiles.find(f => f.name === file.name)) {
                bulkUploadFiles.push(file);
            }
        }
    });

    renderBulkFileList();
}

function renderBulkFileList() {
    const container = document.getElementById('bulkFileListContainer');
    const fileList = document.getElementById('bulkFileList');
    const fileCount = document.getElementById('bulkFileCount');
    const uploadBtn = document.getElementById('startBulkUpload');

    if (bulkUploadFiles.length === 0) {
        fileList.style.display = 'none';
        uploadBtn.disabled = true;
        return;
    }

    fileList.style.display = 'block';
    fileCount.textContent = bulkUploadFiles.length;
    uploadBtn.disabled = false;

    container.innerHTML = bulkUploadFiles.map((file, index) => `
        <div class="bulk-file-item">
            <span class="file-name">${file.name}</span>
            <span class="file-size">${formatFileSize(file.size)}</span>
            <button type="button" class="btn-remove-file" onclick="removeBulkFile(${index})" title="Remove">
                <svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <line x1="18" y1="6" x2="6" y2="18"></line>
                    <line x1="6" y1="6" x2="18" y2="18"></line>
                </svg>
            </button>
        </div>
    `).join('');
}

function removeBulkFile(index) {
    bulkUploadFiles.splice(index, 1);
    renderBulkFileList();
}

function formatFileSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
    return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

async function startBulkUpload() {
    if (bulkUploadFiles.length === 0) return;

    const uploadBtn = document.getElementById('startBulkUpload');
    const progressSection = document.getElementById('bulkUploadProgress');
    const progressFill = document.getElementById('bulkProgressFill');
    const progressText = document.getElementById('bulkProgressText');
    const resultsSection = document.getElementById('bulkUploadResults');
    const resultSummary = document.getElementById('bulkResultSummary');

    // Show progress
    uploadBtn.disabled = true;
    progressSection.style.display = 'block';
    resultsSection.style.display = 'none';
    progressFill.style.width = '0%';
    progressText.textContent = 'Preparing upload...';

    try {
        const formData = new FormData();
        bulkUploadFiles.forEach(file => {
            formData.append('files', file);
        });

        progressText.textContent = `Uploading ${bulkUploadFiles.length} files...`;
        progressFill.style.width = '50%';

        const response = await fetch('/api/bills/upload-files', {
            method: 'POST',
            body: formData
        });

        progressFill.style.width = '100%';
        const data = await response.json();

        // Show results
        progressSection.style.display = 'none';
        resultsSection.style.display = 'block';

        if (data.success) {
            resultSummary.innerHTML = `
                <div class="result-success">
                    <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"></path>
                        <polyline points="22 4 12 14.01 9 11.01"></polyline>
                    </svg>
                    <div>
                        <strong>${data.uploaded} files uploaded successfully</strong>
                        ${data.skipped > 0 ? `<br><span class="text-muted">${data.skipped} files skipped</span>` : ''}
                    </div>
                </div>
                ${data.details && data.details.length > 0 ? `
                    <div class="result-details">
                        ${data.details.map(d => `
                            <div class="result-item ${d.status}">
                                <span class="filename">${d.filename}</span>
                                <span class="status-badge ${d.status}">${d.status}${d.reason ? ': ' + d.reason : ''}</span>
                            </div>
                        `).join('')}
                    </div>
                ` : ''}
            `;
            showToast(`${data.uploaded} files uploaded successfully`, 'success');
        } else {
            resultSummary.innerHTML = `
                <div class="result-error">
                    <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <circle cx="12" cy="12" r="10"></circle>
                        <line x1="15" y1="9" x2="9" y2="15"></line>
                        <line x1="9" y1="9" x2="15" y2="15"></line>
                    </svg>
                    <div>
                        <strong>Upload failed</strong>
                        <br><span class="text-muted">${data.error || 'Unknown error'}</span>
                    </div>
                </div>
            `;
            showToast('Upload failed: ' + (data.error || 'Unknown error'), 'error');
        }

        // Clear the file list
        bulkUploadFiles = [];
        document.getElementById('bulkFileList').style.display = 'none';

    } catch (error) {
        console.error('Bulk upload error:', error);
        progressSection.style.display = 'none';
        resultsSection.style.display = 'block';
        resultSummary.innerHTML = `
            <div class="result-error">
                <svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <circle cx="12" cy="12" r="10"></circle>
                    <line x1="15" y1="9" x2="9" y2="15"></line>
                    <line x1="9" y1="9" x2="15" y2="15"></line>
                </svg>
                <div>
                    <strong>Upload failed</strong>
                    <br><span class="text-muted">${error.message}</span>
                </div>
            </div>
        `;
        showToast('Upload failed: ' + error.message, 'error');
    }

    uploadBtn.disabled = false;
}

// Initialize bulk upload on page load
document.addEventListener('DOMContentLoaded', initBulkUpload);

// ============================================================================
// EXPOSE FUNCTIONS TO GLOBAL SCOPE (for remaining inline onclick handlers)
// ============================================================================
window.viewInvoiceDetail = viewInvoiceDetail;
window.deleteInvoice = deleteInvoice;
window.openEditModal = openEditModal;
window.updateLineItem = updateLineItem;
window.removeLineItem = removeLineItem;
window.handleImageError = handleImageError;
window.updateZoomDisplay = updateZoomDisplay;
window.removeBulkFile = removeBulkFile;
window.openReviewModal = openReviewModal;
window.closeReviewModal = closeReviewModal;
window.reviewApprove = reviewApprove;
window.reviewRecheck = reviewRecheck;
window.reviewReExtract = reviewReExtract;
window.reviewOpenEdit = reviewOpenEdit;

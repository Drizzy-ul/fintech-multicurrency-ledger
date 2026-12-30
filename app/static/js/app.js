/**
 * Antigravity FinTech - Interactive Multi-Currency Ledger Application
 * Hardened against DOM XSS (zero untrusted innerHTML sinks), accessible native <dialog> modals,
 * authenticated PDF Blob downloads, and strict quote consistency.
 */

const API_BASE = '/api/v1';

const DEMO_USERS = {
  sender: {
    email: 'demo.developer@antigravity.io',
    password: 'FintechDev2026!',
    full_name: 'Kofi Mensah',
  },
  peer: {
    email: 'ama.boateng@antigravity.io',
    password: 'FintechPeer2026!',
    full_name: 'Ama Boateng',
  },
};

const state = {
  token: localStorage.getItem('fintech_token') || null,
  user: null,
  wallets: [],
  currentQuote: null,
  quoteTimerInterval: null,
  quoteTimeRemaining: 0,
  authMode: 'login', // 'login' | 'register'
  stmtPollInterval: null,
};

const elements = {
  sidebar: document.getElementById('sidebar'),
  sidebarBackdrop: document.getElementById('sidebar-backdrop'),
  mobileMenuBtn: document.getElementById('mobile-menu-btn'),

  totalUsdEstimate: document.getElementById('total-usd-estimate'),
  usdBalance: document.getElementById('usd-balance'),
  ghsBalance: document.getElementById('ghs-balance'),
  gbpBalance: document.getElementById('gbp-balance'),

  tickerUsdGhs: document.getElementById('ticker-usd-ghs'),
  tickerUsdGbp: document.getElementById('ticker-usd-gbp'),
  tickerGbpGhs: document.getElementById('ticker-gbp-ghs'),

  userName: document.getElementById('user-name'),
  userEmail: document.getElementById('user-email'),
  userAvatar: document.getElementById('user-avatar'),

  // Convert Form
  convertSrcCurr: document.getElementById('convert-source-currency'),
  convertTgtCurr: document.getElementById('convert-target-currency'),
  btnSwapCurrencies: document.getElementById('btn-swap-currencies'),
  convertAmount: document.getElementById('convert-amount'),
  btnGetQuote: document.getElementById('btn-get-quote'),
  quotePreviewBox: document.getElementById('quote-preview-box'),
  quoteSourceText: document.getElementById('quote-source-text'),
  quoteRateText: document.getElementById('quote-rate-text'),
  quoteFeeText: document.getElementById('quote-fee-text'),
  quotePayoutText: document.getElementById('quote-payout-text'),
  quoteSecondsLeft: document.getElementById('quote-seconds-left'),
  quoteProgressBar: document.getElementById('quote-progress-bar'),
  btnExecuteConvert: document.getElementById('btn-execute-convert'),

  // P2P Form
  p2pRecipient: document.getElementById('p2p-recipient'),
  btnFillDemoPeer: document.getElementById('btn-fill-demo-peer'),
  p2pSrcCurr: document.getElementById('p2p-src-curr'),
  p2pTgtCurr: document.getElementById('p2p-tgt-curr'),
  p2pAmount: document.getElementById('p2p-amount'),
  p2pDesc: document.getElementById('p2p-desc'),
  btnSendP2P: document.getElementById('btn-send-p2p'),

  // Audit
  auditBadge: document.getElementById('audit-status-badge'),
  auditMessage: document.getElementById('audit-message'),
  auditDetails: document.getElementById('audit-details'),

  // Ledger Table
  ledgerTableBody: document.getElementById('ledger-table-body'),

  // Statement Form
  stmtWalletSelect: document.getElementById('stmt-wallet-select'),
  stmtStartDate: document.getElementById('stmt-start-date'),
  stmtEndDate: document.getElementById('stmt-end-date'),
  btnGenerateStmt: document.getElementById('btn-generate-statement'),
  stmtStatusBox: document.getElementById('stmt-status-box'),

  // Native Dialog Modals
  depositModal: document.getElementById('deposit-modal'),
  depositForm: document.getElementById('deposit-form'),
  depositCurrency: document.getElementById('deposit-currency'),
  depositAmount: document.getElementById('deposit-amount'),
  depositDesc: document.getElementById('deposit-desc'),
  btnCancelDeposit: document.getElementById('btn-cancel-deposit'),
  btnSubmitDeposit: document.getElementById('btn-submit-deposit'),

  authModal: document.getElementById('auth-modal'),
  authForm: document.getElementById('auth-form'),
  tabLogin: document.getElementById('tab-login'),
  tabRegister: document.getElementById('tab-register'),
  authNameGroup: document.getElementById('auth-name-group'),
  authFullName: document.getElementById('auth-full-name'),
  authEmail: document.getElementById('auth-email'),
  authPassword: document.getElementById('auth-password'),
  btnAuthSubmit: document.getElementById('btn-auth-submit'),
  btnSignOut: document.getElementById('btn-sign-out'),

  toastContainer: document.getElementById('toast-container'),
};

// Safe DOM Icon helper
function createIcon(iconClass) {
  const i = document.createElement('i');
  i.className = `fas ${iconClass}`;
  i.setAttribute('aria-hidden', 'true');
  return i;
}

function setButtonContent(button, iconClass, labelText) {
  button.replaceChildren(createIcon(iconClass), document.createTextNode(` ${labelText}`));
}

// XSS-Safe Toast Notification Helper
function showToast(message, type = 'info') {
  const toast = document.createElement('div');
  toast.className = `toast ${type}`;

  const iconName =
    type === 'success' ? 'fa-check-circle' :
    type === 'error' ? 'fa-exclamation-circle' :
    'fa-info-circle';

  const span = document.createElement('span');
  span.textContent = String(message);

  toast.append(createIcon(iconName), span);
  elements.toastContainer.appendChild(toast);

  setTimeout(() => {
    toast.style.opacity = '0';
    setTimeout(() => toast.remove(), 300);
  }, 4200);
}

// Format Currency
function formatMoney(amount, currency) {
  const num = Number.parseFloat(amount);
  const safeNum = Number.isFinite(num) ? num : 0;
  const symbols = { USD: '$', GBP: '£', GHS: 'GH₵ ' };
  const sym = symbols[currency] || `${currency} `;
  return `${sym}${safeNum.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

// Parse FastAPI error payloads (strings or Pydantic 422 validation error arrays)
function extractErrorMessage(data, fallback = 'Request failed') {
  if (!data || !data.detail) return fallback;
  if (typeof data.detail === 'string') return data.detail;
  if (Array.isArray(data.detail)) {
    return data.detail
      .map((item) => {
        const field = Array.isArray(item.loc) ? item.loc[item.loc.length - 1] : '';
        const msg = item.msg || 'Invalid value';
        return field ? `${field}: ${msg}` : msg;
      })
      .join('; ');
  }
  return fallback;
}

// Authenticated JSON Fetch Wrapper
async function apiRequest(endpoint, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) {
    headers['Authorization'] = `Bearer ${state.token}`;
  }
  if (!headers['Content-Type'] && !(options.body instanceof FormData)) {
    headers['Content-Type'] = 'application/json';
  }

  const response = await fetch(`${API_BASE}${endpoint}`, {
    ...options,
    headers,
  });

  if (response.status === 401) {
    state.token = null;
    state.user = null;
    localStorage.removeItem('fintech_token');
    showAuthModal();
    throw new Error('Session expired or unauthorized. Please sign in.');
  }

  const contentType = response.headers.get('content-type') || '';
  const data = contentType.includes('application/json') ? await response.json() : null;
  if (!response.ok) {
    throw new Error(extractErrorMessage(data, `HTTP ${response.status}`));
  }
  return data;
}

// Native <dialog> Modal Controls + Modern Web Guidance closedby="any" Fallback
function initDialogLightDismissFallbacks() {
  if (!('closedBy' in HTMLDialogElement.prototype)) {
    for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
      dialog.addEventListener('click', (event) => {
        if (event.target !== dialog) return;
        const rect = dialog.getBoundingClientRect();
        const isDialogContent = (
          rect.top <= event.clientY &&
          event.clientY <= rect.top + rect.height &&
          rect.left <= event.clientX &&
          event.clientX <= rect.left + rect.width
        );
        if (!isDialogContent) {
          dialog.close();
        }
      });
    }
  }

  for (const dialog of document.querySelectorAll('dialog')) {
    dialog.addEventListener('close', () => {
      dialog.returnValue = '';
    });
  }
}

function openDepositModal(curr = 'USD') {
  elements.depositCurrency.value = curr;
  if (!elements.depositModal.open) {
    elements.depositModal.showModal();
  }
}

function closeDepositModal() {
  if (elements.depositModal.open) {
    elements.depositModal.close();
  }
}

function setAuthTab(mode) {
  state.authMode = mode;
  const isRegister = mode === 'register';
  elements.tabLogin.classList.toggle('active', !isRegister);
  elements.tabLogin.setAttribute('aria-selected', String(!isRegister));
  elements.tabRegister.classList.toggle('active', isRegister);
  elements.tabRegister.setAttribute('aria-selected', String(isRegister));
  elements.authNameGroup.hidden = !isRegister;
  elements.authPassword.setAttribute('autocomplete', isRegister ? 'new-password' : 'current-password');
  setButtonContent(
    elements.btnAuthSubmit,
    isRegister ? 'fa-user-plus' : 'fa-right-to-bracket',
    isRegister ? 'Create Account' : 'Sign In'
  );
}

function showAuthModal() {
  setAuthTab('login');
  if (!elements.authModal.open) {
    elements.authModal.showModal();
  }
}

function closeAuthModal() {
  if (elements.authModal.open) {
    elements.authModal.close();
  }
}

// Seed or Sign In Demo User Account
async function ensureDemoAccountExists(account) {
  try {
    await fetch(`${API_BASE}/auth/register`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(account),
    });
  } catch (_) {
    // Ignore network or duplicate registration
  }
}

async function signInWithCredentials(email, password) {
  const res = await fetch(`${API_BASE}/auth/login`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email, password }),
  });
  const data = await res.json();
  if (!res.ok) {
    throw new Error(extractErrorMessage(data, 'Invalid credentials'));
  }
  state.token = data.access_token;
  localStorage.setItem('fintech_token', state.token);
  state.user = await apiRequest('/auth/me');
  updateUserUI();
}

async function ensureAuthenticated() {
  // Provision demo peer in background so P2P transfers work seamlessly out of the box
  await ensureDemoAccountExists(DEMO_USERS.peer);

  if (state.token) {
    try {
      state.user = await apiRequest('/auth/me');
      updateUserUI();
      return;
    } catch (_) {
      state.token = null;
      localStorage.removeItem('fintech_token');
    }
  }

  try {
    await ensureDemoAccountExists(DEMO_USERS.sender);
    await signInWithCredentials(DEMO_USERS.sender.email, DEMO_USERS.sender.password);
  } catch (err) {
    console.error('Demo auto-login error:', err);
    showAuthModal();
  }
}

function updateUserUI() {
  if (!state.user) {
    elements.userName.textContent = 'Not signed in';
    elements.userEmail.textContent = 'Click to sign in';
    elements.userAvatar.textContent = '?';
    return;
  }
  elements.userName.textContent = state.user.full_name;
  elements.userEmail.textContent = state.user.email;
  elements.userAvatar.textContent = (state.user.full_name || 'U').trim().charAt(0).toUpperCase();
}

async function refreshAllUserData() {
  if (!state.token) return;
  await Promise.all([
    refreshWallets(),
    refreshLedgerHistory(),
    runLedgerAudit(),
  ]);
}

// Lightweight Live FX Ticker Refresh (does NOT create locked quotes)
async function refreshLiveRates() {
  try {
    const res = await fetch(`${API_BASE}/transfers/rates`);
    if (!res.ok) return;
    const data = await res.json();
    const rates = data.rates || {};
    if (rates['USD:GHS']) {
      elements.tickerUsdGhs.textContent = `1 USD = ${Number.parseFloat(rates['USD:GHS']).toFixed(4)} GHS`;
    }
    if (rates['USD:GBP']) {
      elements.tickerUsdGbp.textContent = `1 USD = ${Number.parseFloat(rates['USD:GBP']).toFixed(4)} GBP`;
    }
    if (rates['GBP:GHS']) {
      elements.tickerGbpGhs.textContent = `1 GBP = ${Number.parseFloat(rates['GBP:GHS']).toFixed(4)} GHS`;
    }
  } catch (e) {
    console.warn('Rates refresh warning:', e);
  }
}

// Refresh User Wallets
async function refreshWallets() {
  try {
    const overview = await apiRequest('/wallets');
    state.wallets = overview.wallets || [];

    const usd = state.wallets.find((w) => w.currency === 'USD');
    const ghs = state.wallets.find((w) => w.currency === 'GHS');
    const gbp = state.wallets.find((w) => w.currency === 'GBP');

    elements.usdBalance.textContent = formatMoney(usd ? usd.balance : 0, 'USD');
    elements.ghsBalance.textContent = formatMoney(ghs ? ghs.balance : 0, 'GHS');
    elements.gbpBalance.textContent = formatMoney(gbp ? gbp.balance : 0, 'GBP');
    elements.totalUsdEstimate.textContent = formatMoney(overview.total_in_usd_estimate || 0, 'USD');

    const previousSelection = elements.stmtWalletSelect.value;
    elements.stmtWalletSelect.replaceChildren();
    state.wallets.forEach((w) => {
      const opt = document.createElement('option');
      opt.value = String(w.id);
      opt.textContent = `${w.currency} Wallet (#${w.id}): Bal ${formatMoney(w.balance, w.currency)}`;
      elements.stmtWalletSelect.appendChild(opt);
    });
    if (previousSelection && state.wallets.some((w) => String(w.id) === previousSelection)) {
      elements.stmtWalletSelect.value = previousSelection;
    }
  } catch (err) {
    console.error('Wallets error:', err);
  }
}

// XSS-Safe Double-Entry Ledger Table Rendering
async function refreshLedgerHistory() {
  try {
    const postings = await apiRequest('/ledger/history?limit=25');
    elements.ledgerTableBody.replaceChildren();

    if (!postings || postings.length === 0) {
      const tr = document.createElement('tr');
      const td = document.createElement('td');
      td.colSpan = 5;
      td.className = 'table-empty-cell';
      td.textContent = 'No ledger transactions recorded yet. Fund a wallet to see double-entry postings.';
      tr.appendChild(td);
      elements.ledgerTableBody.appendChild(tr);
      return;
    }

    postings.forEach((p) => {
      const tr = document.createElement('tr');
      const isDebit = p.direction === 'DEBIT';

      const thTime = document.createElement('th');
      thTime.scope = 'row';
      thTime.textContent = new Date(p.created_at).toLocaleString();

      const tdCurr = document.createElement('td');
      const currBadge = document.createElement('span');
      const currLower = String(p.currency || '').toLowerCase();
      currBadge.className = `currency-badge badge-${['usd', 'ghs', 'gbp'].includes(currLower) ? currLower : 'usd'}`;
      currBadge.textContent = p.currency;
      tdCurr.appendChild(currBadge);

      const tdLeg = document.createElement('td');
      const legSpan = document.createElement('span');
      legSpan.className = 'account-leg-tag';
      legSpan.textContent = `${p.direction} • ${p.account_type}`;
      tdLeg.appendChild(legSpan);

      const tdAmt = document.createElement('td');
      tdAmt.className = isDebit ? 'direction-debit' : 'direction-credit';
      tdAmt.textContent = `${isDebit ? '+' : '-'}${formatMoney(p.amount, p.currency)}`;

      const tdBal = document.createElement('td');
      tdBal.className = 'tabular-nums text-muted';
      tdBal.textContent = p.balance_after !== null && p.balance_after !== undefined
        ? formatMoney(p.balance_after, p.currency)
        : 'N/A';

      tr.append(thTime, tdCurr, tdLeg, tdAmt, tdBal);
      elements.ledgerTableBody.appendChild(tr);
    });
  } catch (err) {
    console.error('Ledger history error:', err);
  }
}

// XSS-Safe Double-Entry Audit Rendering
async function runLedgerAudit() {
  try {
    const audit = await apiRequest('/ledger/audit');
    if (audit.is_balanced) {
      elements.auditBadge.className = 'currency-badge badge-gbp';
      elements.auditBadge.replaceChildren(
        createIcon('fa-check-circle'),
        document.createTextNode(' ZERO-SUM BALANCED')
      );
      elements.auditMessage.textContent =
        `${audit.total_journal_entries} Journal Entries & ${audit.total_postings} Postings audited with 0 imbalances and 0 wallet discrepancies.`;
    } else {
      elements.auditBadge.className = 'currency-badge badge-ghs';
      elements.auditBadge.replaceChildren(
        createIcon('fa-exclamation-triangle'),
        document.createTextNode(' IMBALANCE DETECTED')
      );
      elements.auditMessage.textContent = audit.message;
    }

    elements.auditDetails.replaceChildren();
    for (const [curr, stats] of Object.entries(audit.currency_balances || {})) {
      const chip = document.createElement('div');
      chip.className = 'audit-chip';

      const strong = document.createElement('strong');
      strong.className = 'text-cyan';
      strong.textContent = `${curr}: `;

      const text = document.createTextNode(
        `Debits ${stats.total_debits} | Credits ${stats.total_credits} (Diff: ${stats.net_difference})`
      );
      chip.append(strong, text);
      elements.auditDetails.appendChild(chip);
    }
  } catch (err) {
    console.error('Audit error:', err);
  }
}

// Quote Invalidation Helper whenever inputs change
function clearActiveQuote() {
  if (state.quoteTimerInterval) {
    clearInterval(state.quoteTimerInterval);
    state.quoteTimerInterval = null;
  }
  state.currentQuote = null;
  elements.quotePreviewBox.classList.remove('active');
}

elements.convertSrcCurr.addEventListener('change', clearActiveQuote);
elements.convertTgtCurr.addEventListener('change', clearActiveQuote);
elements.convertAmount.addEventListener('input', clearActiveQuote);

elements.btnSwapCurrencies.addEventListener('click', () => {
  const prevSrc = elements.convertSrcCurr.value;
  elements.convertSrcCurr.value = elements.convertTgtCurr.value;
  elements.convertTgtCurr.value = prevSrc;
  clearActiveQuote();
});

// Request Live FX Quote
elements.btnGetQuote.addEventListener('click', async () => {
  const src = elements.convertSrcCurr.value;
  const tgt = elements.convertTgtCurr.value;
  const parsedAmount = Number.parseFloat(elements.convertAmount.value);

  if (!Number.isFinite(parsedAmount) || parsedAmount < 0.01) {
    showToast('Please enter an amount of at least 0.01 to convert.', 'error');
    return;
  }

  if (src === tgt) {
    showToast('Source and Target currencies must be different.', 'error');
    return;
  }

  try {
    elements.btnGetQuote.disabled = true;
    setButtonContent(elements.btnGetQuote, 'fa-spinner fa-spin', 'Locking Quote...');

    const quote = await apiRequest('/transfers/quote', {
      method: 'POST',
      body: JSON.stringify({
        source_currency: src,
        target_currency: tgt,
        amount: parsedAmount.toFixed(2),
      }),
    });

    state.currentQuote = quote;
    const expiresMs = new Date(quote.expires_at).getTime() - Date.now();
    const totalSeconds = Math.max(1, Math.round(expiresMs / 1000) || 60);
    state.quoteTimeRemaining = totalSeconds;

    elements.quoteSourceText.textContent = formatMoney(quote.source_amount, src);
    elements.quoteRateText.textContent = `1 ${src} = ${Number.parseFloat(quote.exchange_rate).toFixed(6)} ${tgt}`;
    elements.quoteFeeText.textContent = formatMoney(quote.fee_amount, src);
    elements.quotePayoutText.textContent = formatMoney(quote.target_amount, tgt);
    elements.quoteSecondsLeft.textContent = String(state.quoteTimeRemaining);
    elements.quotePreviewBox.classList.add('active');

    if (state.quoteTimerInterval) clearInterval(state.quoteTimerInterval);
    elements.quoteProgressBar.style.width = '100%';

    state.quoteTimerInterval = setInterval(() => {
      state.quoteTimeRemaining -= 1;
      elements.quoteSecondsLeft.textContent = String(Math.max(0, state.quoteTimeRemaining));
      const pct = Math.max(0, (state.quoteTimeRemaining / totalSeconds) * 100);
      elements.quoteProgressBar.style.width = `${pct}%`;

      if (state.quoteTimeRemaining <= 0) {
        clearActiveQuote();
        showToast('Quote expired. Please request a fresh rate.', 'info');
      }
    }, 1000);

    showToast('Live FX rate quote locked for 60 seconds!', 'success');
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    elements.btnGetQuote.disabled = false;
    setButtonContent(elements.btnGetQuote, 'fa-calculator', 'Get Live FX Quote');
  }
});

// Execute FX Conversion
elements.btnExecuteConvert.addEventListener('click', async () => {
  if (!state.currentQuote) {
    showToast('Quote has expired. Request a new quote first.', 'error');
    return;
  }

  try {
    elements.btnExecuteConvert.disabled = true;
    setButtonContent(elements.btnExecuteConvert, 'fa-spinner fa-spin', 'Executing Conversion...');

    const result = await apiRequest('/transfers/convert', {
      method: 'POST',
      body: JSON.stringify({
        source_currency: state.currentQuote.source_currency,
        target_currency: state.currentQuote.target_currency,
        amount: state.currentQuote.source_amount,
        quote_id: state.currentQuote.quote_id,
      }),
    });

    clearActiveQuote();
    elements.convertAmount.value = '';
    showToast(result.message, 'success');
    await refreshAllUserData();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    elements.btnExecuteConvert.disabled = false;
    setButtonContent(elements.btnExecuteConvert, 'fa-check', 'Confirm & Execute Conversion');
  }
});

// P2P Demo Recipient Quick-Fill
elements.btnFillDemoPeer.addEventListener('click', () => {
  const currentEmail = state.user ? state.user.email.toLowerCase() : '';
  const targetPeer = currentEmail === DEMO_USERS.peer.email
    ? DEMO_USERS.sender.email
    : DEMO_USERS.peer.email;
  elements.p2pRecipient.value = targetPeer;
  elements.p2pAmount.focus();
});

// P2P Transfer
elements.btnSendP2P.addEventListener('click', async () => {
  const recipient = elements.p2pRecipient.value.trim();
  const src = elements.p2pSrcCurr.value;
  const tgt = elements.p2pTgtCurr.value;
  const parsedAmount = Number.parseFloat(elements.p2pAmount.value);
  const desc = elements.p2pDesc.value.trim() || 'P2P Transfer';

  if (!recipient || !Number.isFinite(parsedAmount) || parsedAmount < 0.01) {
    showToast('Please specify a valid recipient email and an amount of at least 0.01.', 'error');
    return;
  }

  try {
    elements.btnSendP2P.disabled = true;
    setButtonContent(elements.btnSendP2P, 'fa-spinner fa-spin', 'Sending Transfer...');

    const res = await apiRequest('/transfers/p2p', {
      method: 'POST',
      body: JSON.stringify({
        recipient_email: recipient,
        source_currency: src,
        target_currency: tgt,
        amount: parsedAmount.toFixed(2),
        description: desc,
      }),
    });

    showToast(res.message, 'success');
    elements.p2pRecipient.value = '';
    elements.p2pAmount.value = '';
    elements.p2pDesc.value = '';
    await refreshAllUserData();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    elements.btnSendP2P.disabled = false;
    setButtonContent(elements.btnSendP2P, 'fa-paper-plane', 'Send Instant Transfer');
  }
});

// Deposit Modal Event Listeners
document.querySelectorAll('[data-deposit-currency]').forEach((btn) => {
  btn.addEventListener('click', () => {
    openDepositModal(btn.getAttribute('data-deposit-currency') || 'USD');
  });
});

elements.btnCancelDeposit.addEventListener('click', closeDepositModal);

elements.depositForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const curr = elements.depositCurrency.value;
  const parsedAmount = Number.parseFloat(elements.depositAmount.value);
  const desc = elements.depositDesc.value.trim() || 'Bank Wire Deposit';

  if (!Number.isFinite(parsedAmount) || parsedAmount < 0.01) {
    showToast('Please enter a deposit amount of at least 0.01.', 'error');
    return;
  }

  try {
    elements.btnSubmitDeposit.disabled = true;
    setButtonContent(elements.btnSubmitDeposit, 'fa-spinner fa-spin', 'Depositing...');

    await apiRequest('/wallets/deposit', {
      method: 'POST',
      body: JSON.stringify({
        currency: curr,
        amount: parsedAmount.toFixed(2),
        description: desc,
      }),
    });

    showToast(`Successfully deposited ${formatMoney(parsedAmount, curr)}!`, 'success');
    closeDepositModal();
    elements.depositAmount.value = '';
    await refreshAllUserData();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    elements.btnSubmitDeposit.disabled = false;
    setButtonContent(elements.btnSubmitDeposit, 'fa-check', 'Complete Deposit');
  }
});

// Authenticated PDF Blob Downloader (sends Bearer JWT properly!)
async function downloadStatementPdf(filename, triggerButton) {
  try {
    if (triggerButton) triggerButton.disabled = true;
    const response = await fetch(`${API_BASE}/statements/download/${encodeURIComponent(filename)}`, {
      headers: state.token ? { Authorization: `Bearer ${state.token}` } : {},
    });

    if (!response.ok) {
      const errData = await response.json().catch(() => null);
      throw new Error(extractErrorMessage(errData, 'Could not download statement PDF.'));
    }

    const blob = await response.blob();
    const blobUrl = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = blobUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 5000);
    showToast(`Downloaded ${filename}`, 'success');
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    if (triggerButton) triggerButton.disabled = false;
  }
}

// Statement Generation & Polling
elements.btnGenerateStmt.addEventListener('click', async () => {
  const walletId = Number.parseInt(elements.stmtWalletSelect.value, 10);
  const start = elements.stmtStartDate.value;
  const end = elements.stmtEndDate.value;

  if (!Number.isInteger(walletId) || !start || !end) {
    showToast('Please choose a wallet and date range.', 'error');
    return;
  }

  if (start > end) {
    showToast('Start date cannot be after end date.', 'error');
    return;
  }

  if (state.stmtPollInterval) {
    clearInterval(state.stmtPollInterval);
    state.stmtPollInterval = null;
  }

  try {
    elements.btnGenerateStmt.disabled = true;
    setButtonContent(elements.btnGenerateStmt, 'fa-spinner fa-spin', 'Compiling Statement...');

    const task = await apiRequest('/statements/generate', {
      method: 'POST',
      body: JSON.stringify({
        wallet_id: walletId,
        start_date: start,
        end_date: end,
      }),
    });

    elements.stmtStatusBox.hidden = false;
    const procCard = document.createElement('div');
    procCard.className = 'stmt-card-processing';
    const procTitle = document.createElement('p');
    const procStrong = document.createElement('strong');
    procStrong.textContent = ' Compiling PDF statement in background...';
    procTitle.append(createIcon('fa-cog fa-spin'), procStrong);
    const procSub = document.createElement('p');
    procSub.className = 'balance-sub mt-14';
    procSub.textContent = `Task ID: ${task.task_id}`;
    procCard.append(procTitle, procSub);
    elements.stmtStatusBox.replaceChildren(procCard);

    let attempts = 0;
    state.stmtPollInterval = setInterval(async () => {
      attempts += 1;
      try {
        const status = await apiRequest(`/statements/${encodeURIComponent(task.task_id)}/status`);
        if (status.status === 'SUCCESS' && status.filename) {
          clearInterval(state.stmtPollInterval);
          state.stmtPollInterval = null;

          const readyCard = document.createElement('div');
          readyCard.className = 'stmt-card-ready';

          const infoDiv = document.createElement('div');
          const readyTitle = document.createElement('p');
          readyTitle.className = 'text-emerald';
          readyTitle.style.fontWeight = '700';
          readyTitle.append(createIcon('fa-file-pdf'), document.createTextNode(' Statement Ready!'));

          const readyMeta = document.createElement('p');
          readyMeta.className = 'balance-sub';
          readyMeta.textContent = `${status.filename} (${Number(status.file_size_bytes || 0).toLocaleString()} bytes)`;
          infoDiv.append(readyTitle, readyMeta);

          const dlBtn = document.createElement('button');
          dlBtn.type = 'button';
          dlBtn.className = 'btn btn-primary btn-sm';
          setButtonContent(dlBtn, 'fa-download', 'Download PDF');
          dlBtn.addEventListener('click', () => downloadStatementPdf(status.filename, dlBtn));

          readyCard.append(infoDiv, dlBtn);
          elements.stmtStatusBox.replaceChildren(readyCard);

          showToast('Statement PDF compiled successfully!', 'success');
          elements.btnGenerateStmt.disabled = false;
          setButtonContent(elements.btnGenerateStmt, 'fa-file-pdf', 'Generate Monthly Statement');
        } else if (status.status === 'FAILED') {
          clearInterval(state.stmtPollInterval);
          state.stmtPollInterval = null;

          const errCard = document.createElement('div');
          errCard.className = 'stmt-card-error';
          errCard.textContent = `Generation failed: ${status.error || 'Unknown error'}`;
          elements.stmtStatusBox.replaceChildren(errCard);

          elements.btnGenerateStmt.disabled = false;
          setButtonContent(elements.btnGenerateStmt, 'fa-file-pdf', 'Generate Monthly Statement');
        } else if (attempts >= 20) {
          clearInterval(state.stmtPollInterval);
          state.stmtPollInterval = null;
          elements.btnGenerateStmt.disabled = false;
          setButtonContent(elements.btnGenerateStmt, 'fa-file-pdf', 'Generate Monthly Statement');
          showToast('Statement compilation is taking longer than expected.', 'info');
        }
      } catch (pollErr) {
        if (attempts >= 20) {
          clearInterval(state.stmtPollInterval);
          state.stmtPollInterval = null;
          elements.btnGenerateStmt.disabled = false;
          setButtonContent(elements.btnGenerateStmt, 'fa-file-pdf', 'Generate Monthly Statement');
          showToast(pollErr.message, 'error');
        }
      }
    }, 1000);
  } catch (err) {
    showToast(err.message, 'error');
    elements.btnGenerateStmt.disabled = false;
    setButtonContent(elements.btnGenerateStmt, 'fa-file-pdf', 'Generate Monthly Statement');
  }
});

// Authentication Modal Actions
document.getElementById('btn-open-auth').addEventListener('click', showAuthModal);
document.getElementById('btn-header-account').addEventListener('click', showAuthModal);
elements.tabLogin.addEventListener('click', () => setAuthTab('login'));
elements.tabRegister.addEventListener('click', () => setAuthTab('register'));

document.getElementById('btn-demo-kofi').addEventListener('click', async () => {
  try {
    await ensureDemoAccountExists(DEMO_USERS.sender);
    await signInWithCredentials(DEMO_USERS.sender.email, DEMO_USERS.sender.password);
    clearActiveQuote();
    elements.stmtStatusBox.hidden = true;
    closeAuthModal();
    showToast(`Switched to ${DEMO_USERS.sender.full_name}`, 'success');
    await refreshAllUserData();
  } catch (err) {
    showToast(err.message, 'error');
  }
});

document.getElementById('btn-demo-ama').addEventListener('click', async () => {
  try {
    await ensureDemoAccountExists(DEMO_USERS.peer);
    await signInWithCredentials(DEMO_USERS.peer.email, DEMO_USERS.peer.password);
    clearActiveQuote();
    elements.stmtStatusBox.hidden = true;
    closeAuthModal();
    showToast(`Switched to ${DEMO_USERS.peer.full_name}`, 'success');
    await refreshAllUserData();
  } catch (err) {
    showToast(err.message, 'error');
  }
});

elements.btnSignOut.addEventListener('click', () => {
  state.token = null;
  state.user = null;
  localStorage.removeItem('fintech_token');
  clearActiveQuote();
  updateUserUI();
  showToast('Signed out of current session.', 'info');
});

elements.authForm.addEventListener('submit', async (e) => {
  e.preventDefault();
  const email = elements.authEmail.value.trim();
  const password = elements.authPassword.value;
  const fullName = elements.authFullName.value.trim();

  if (!email || !password) {
    showToast('Please enter both email and password.', 'error');
    return;
  }

  try {
    elements.btnAuthSubmit.disabled = true;
    if (state.authMode === 'register') {
      if (fullName.length < 2) {
        showToast('Please enter your full name (at least 2 characters).', 'error');
        return;
      }
      const regRes = await fetch(`${API_BASE}/auth/register`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ email, password, full_name: fullName }),
      });
      const regData = await regRes.json();
      if (!regRes.ok) {
        throw new Error(extractErrorMessage(regData, 'Registration failed'));
      }
    }

    await signInWithCredentials(email, password);
    elements.authPassword.value = '';
    clearActiveQuote();
    elements.stmtStatusBox.hidden = true;
    closeAuthModal();
    showToast(`Welcome, ${state.user.full_name}!`, 'success');
    await refreshAllUserData();
  } catch (err) {
    showToast(err.message, 'error');
  } finally {
    elements.btnAuthSubmit.disabled = false;
  }
});

// Mobile Navigation Drawer & Active Nav Item Management
function toggleMobileSidebar(forceOpen) {
  const shouldOpen = typeof forceOpen === 'boolean'
    ? forceOpen
    : !elements.sidebar.classList.contains('open');
  elements.sidebar.classList.toggle('open', shouldOpen);
  elements.sidebarBackdrop.hidden = !shouldOpen;
  elements.mobileMenuBtn.setAttribute('aria-expanded', String(shouldOpen));
}

elements.mobileMenuBtn.addEventListener('click', () => toggleMobileSidebar());
elements.sidebarBackdrop.addEventListener('click', () => toggleMobileSidebar(false));

document.querySelectorAll('.nav-links .nav-item[href^="#"]').forEach((link) => {
  link.addEventListener('click', () => {
    document.querySelectorAll('.nav-links .nav-item').forEach((item) => item.classList.remove('active'));
    link.classList.add('active');
    toggleMobileSidebar(false);
  });
});

// Date Picker Initialization (covers UTC today regardless of local timezone offset)
function formatDateInput(dateObj) {
  const yyyy = dateObj.getUTCFullYear();
  const mm = String(dateObj.getUTCMonth() + 1).padStart(2, '0');
  const dd = String(dateObj.getUTCDate()).padStart(2, '0');
  return `${yyyy}-${mm}-${dd}`;
}

function initDates() {
  const now = new Date();
  const start = new Date(now);
  start.setUTCDate(now.getUTCDate() - 30);

  elements.stmtStartDate.value = formatDateInput(start);
  elements.stmtEndDate.value = formatDateInput(now);
}

// Application Boot
async function initApp() {
  initDialogLightDismissFallbacks();
  initDates();
  await Promise.all([
    ensureAuthenticated(),
    refreshLiveRates(),
  ]);
  await refreshAllUserData();

  setInterval(refreshLiveRates, 30000);
}

document.addEventListener('DOMContentLoaded', initApp);

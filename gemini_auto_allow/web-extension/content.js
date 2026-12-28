(() => {
  'use strict';

  const ALLOW_FOR_CHAT = new Set([
    '在此对话中允许', '允许在此对话中使用', '在此聊天中允许', '始终允许',
    'allow for this chat', 'allow in this chat', 'allow for this conversation', 'always allow'
  ]);
  const ALLOW = new Set(['允许', '继续', 'allow', 'continue']);
  const ALLOW_ONCE = new Set(['允许一次', 'allow once']);
  const NEGATIVE = new Set([
    '不允许', '拒绝', '跳过', '取消',
    "don't allow", 'do not allow', 'deny', 'reject', 'skip', 'decline', 'cancel'
  ]);

  function normalizeLabel(raw) {
    return String(raw || '').trim().replace(/\s+/g, ' ').toLowerCase();
  }

  function classifyLabel(label) {
    if (ALLOW_FOR_CHAT.has(label)) return { role: 'allow', priority: 1 };
    if (ALLOW.has(label)) return { role: 'allow', priority: 2 };
    if (ALLOW_ONCE.has(label)) return { role: 'allow', priority: 3 };
    if (NEGATIVE.has(label)) return { role: 'negative', priority: 99 };
    return { role: 'other', priority: 999 };
  }

  /**
   * Pure selector tested in Node and used in the browser.
   * items: Array<{ label: string, enabled: boolean, el?: Element }>
   */
  function pickTargetButton(items) {
    const enabledItems = items.filter(it => it.enabled);
    if (enabledItems.length < 2) return null;

    const hasNegative = enabledItems.some(it => classifyLabel(normalizeLabel(it.label)).role === 'negative');
    if (!hasNegative) return null;

    let best = null;
    for (const it of enabledItems) {
      const info = classifyLabel(normalizeLabel(it.label));
      if (info.role === 'allow' && (!best || info.priority < best.priority)) {
        best = { item: it, priority: info.priority };
      }
    }
    return best ? best.item : null;
  }

  // Allow Node.js unit self-tests without a browser DOM.
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = { normalizeLabel, classifyLabel, pickTargetButton };
    return;
  }

  const CONTAINER_SELECTOR = [
    '.button-group',
    '.button-row',
    '[data-test-id="gem-banner-description-slot"]',
    '[role="dialog"]',
    'mat-dialog-container'
  ].join(', ');

  const clickedAt = new WeakMap();
  const COOLDOWN_MS = 3000;

  function isButtonEnabled(btn) {
    if (btn.disabled) return false;
    if (btn.getAttribute('aria-disabled') === 'true') return false;
    if (btn.classList.contains('mat-mdc-button-disabled')) return false;
    if (btn.closest('.gem-button-disabled')) return false;
    const style = window.getComputedStyle(btn);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    return true;
  }

  function scanAndApprove() {
    const containers = document.querySelectorAll(CONTAINER_SELECTOR);
    const now = Date.now();
    let clickedCount = 0;

    for (const container of containers) {
      const buttons = [...container.querySelectorAll('button')];
      if (buttons.length < 2) continue;

      const items = buttons.map(el => ({
        el,
        label: el.innerText || el.textContent || el.getAttribute('aria-label') || '',
        enabled: isButtonEnabled(el)
      }));

      const target = pickTargetButton(items);
      if (!target || !target.el) continue;

      const prev = clickedAt.get(target.el) || 0;
      if (now - prev < COOLDOWN_MS) continue;

      clickedAt.set(target.el, now);
      clickedCount += 1;
      console.log('[Gemini Web Auto Allow] 自动点击:', normalizeLabel(target.label));
      target.el.click();
    }

    return clickedCount;
  }

  let scheduled = null;
  function scheduleScan() {
    if (scheduled !== null) return;
    scheduled = setTimeout(() => {
      scheduled = null;
      scanAndApprove();
    }, 120);
  }

  const observer = new MutationObserver(scheduleScan);
  if (document.body) {
    observer.observe(document.body, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ['disabled', 'aria-disabled', 'class']
    });
  }

  // Fallback timer catches state transitions even if an attribute mutation wasn't observed.
  setInterval(scanAndApprove, 1000);
  scanAndApprove();
})();

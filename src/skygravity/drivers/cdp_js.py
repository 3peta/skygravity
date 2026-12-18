"""CDP DOM extraction JavaScript, role/key tables, and browser window helpers."""

from __future__ import annotations

from dataclasses import dataclass

from skygravity.core.contracts import clean_ui_text


DEFAULT_CDP_URL = "http://127.0.0.1:9222"

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_BROWSER_APP_MARKERS: tuple[str, ...] = (
    "chrome",
    "chromium",
    "msedge",
    "edge",
    "brave",
    "vivaldi",
    "arc",
    "opera",
    "electron",
)

_BROWSER_TITLE_SUFFIXES: tuple[str, ...] = (
    " - google chrome",
    " - chromium",
    " - microsoft edge",
    " - brave",
    " - vivaldi",
    " - arc",
    " - opera",
)

_CDP_ROLE_MAP: dict[str, str] = {
    "button": "button",
    "link": "link",
    "a": "link",
    "textbox": "textbox",
    "input": "textbox",
    "textarea": "textbox",
    "searchbox": "searchbox",
    "checkbox": "checkbox",
    "radio": "checkbox",
    "combobox": "combobox",
    "select": "combobox",
    "menuitem": "menuitem",
    "tab": "tab",
    "heading": "heading",
    "h1": "heading",
    "h2": "heading",
    "h3": "heading",
    "h4": "heading",
    "dialog": "static",
    "article": "static",
    "canvas": "canvas",
}

_DOM_EXTRACT_JS = r"""
(() => {
  const maxNodes = __MAX_NODES__;
  const rootSelector = __ROOT_SELECTOR__;
  const excludeSelectors = __EXCLUDE_SELECTORS__;
  const vw = window.innerWidth || document.documentElement.clientWidth || 1280;
  const vh = window.innerHeight || document.documentElement.clientHeight || 720;
  const chromeTop = Math.max(0, (window.outerHeight || vh) - vh);
  const chromeLeft = Math.max(0, Math.floor(((window.outerWidth || vw) - vw) / 2));
  const winX = Number.isFinite(window.screenX) ? window.screenX : 0;
  const winY = Number.isFinite(window.screenY) ? window.screenY : 0;

  const selector = [
    'a[href]',
    'button',
    'input:not([type="hidden"])',
    'textarea',
    'select',
    '[role="button"]',
    '[role="link"]',
    '[role="textbox"]',
    '[role="searchbox"]',
    '[role="tab"]',
    '[role="menuitem"]',
    '[role="checkbox"]',
    '[role="combobox"]',
    '[role="dialog"]',
    '[contenteditable="true"]',
    'h1, h2, h3',
    'article',
    '[data-testid="tweetText"]',
    'canvas'
  ].join(',');

  let scopeRoot = document;
  if (rootSelector) {
    try {
      scopeRoot = document.querySelector(rootSelector) || document;
    } catch (_) {
      scopeRoot = document;
    }
  }

  const seen = new Set();
  const usedRefs = new Set();
  const nodes = [];
  const textNodes = [];
  const textSelector = 'th, td, dt, dd, p, [role="cell"], [role="gridcell"], [role="columnheader"], [role="rowheader"], [role="status"]';

  const getDeepActive = (doc) => {
    let a = doc ? doc.activeElement : null;
    let guard = 0;
    while (a && guard++ < 12) {
      if (a.shadowRoot && a.shadowRoot.activeElement) {
        a = a.shadowRoot.activeElement;
        continue;
      }
      if ((a.tagName || '').toLowerCase() === 'iframe') {
        try {
          if (a.contentDocument && a.contentDocument.activeElement) {
            a = a.contentDocument.activeElement;
            continue;
          }
        } catch (_) {}
      }
      break;
    }
    return a;
  };
  const deepActive = getDeepActive(document);

  const collectRoot = (root, offsetX, offsetY, prefixPath, depth) => {
    if (!root || nodes.length >= maxNodes || depth > 6) return;
    let allEls;
    try {
      allEls = root.querySelectorAll('*');
    } catch (_) {
      return;
    }
    const ownerWin = (root.ownerDocument || root).defaultView || window;
    for (let i = 0; i < allEls.length && nodes.length < maxNodes; i++) {
      const el = allEls[i];
      if (!el || seen.has(el)) continue;
      seen.add(el);

      if (Array.isArray(excludeSelectors) && excludeSelectors.length > 0) {
        let excluded = false;
        for (let k = 0; k < excludeSelectors.length; k++) {
          const exSel = excludeSelectors[k];
          if (!exSel) continue;
          try {
            if (el.closest && el.closest(exSel)) { excluded = true; break; }
          } catch (_) {}
        }
        if (excluded) continue;
      }

      const tag = (el.tagName || '').toLowerCase();

      // Recurse into open Shadow DOM
      if (el.shadowRoot) {
        collectRoot(el.shadowRoot, offsetX, offsetY, prefixPath + '/' + tag + ':shadow', depth + 1);
      }

      // Recurse into same-origin iframes (cross-origin throws SecurityError and is safely skipped)
      if (tag === 'iframe') {
        try {
          const idoc = el.contentDocument;
          if (idoc) {
            const ir = el.getBoundingClientRect();
            if (ir && ir.width >= 2 && ir.height >= 2) {
              const bx = el.clientLeft || 0;
              const by = el.clientTop || 0;
              collectRoot(idoc, offsetX + ir.left + bx, offsetY + ir.top + by, prefixPath + '/iframe[' + i + ']', depth + 1);
            }
          }
        } catch (_) {}
        continue;
      }

      let matched = false;
      try {
        matched = Boolean(el.matches && el.matches(selector));
      } catch (_) {
        matched = false;
      }
      // Reserve the original node budget for controls even on large tables.
      const passive = !matched && textNodes.length < maxNodes && el.matches(textSelector);
      if (!matched && !passive) continue;
      if (passive && (el.isContentEditable || el.closest(selector) || el.querySelector(selector))) continue;

      const r = el.getBoundingClientRect();
      if (!r || r.width < 2 || r.height < 2) continue;
      const absLeft = r.left + offsetX;
      const absTop = r.top + offsetY;
      const absRight = absLeft + r.width;
      const absBottom = absTop + r.height;
      if (absBottom < 0 || absRight < 0 || absTop > vh || absLeft > vw) continue;
      const style = ownerWin.getComputedStyle(el);
      if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) {
        continue;
      }

      const ariaRole = (el.getAttribute('role') || '').toLowerCase();
      const inputType = tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
      let rawRole = ariaRole || tag;
      if (tag === 'input') {
        if (inputType === 'search') rawRole = 'searchbox';
        else if (inputType === 'checkbox' || inputType === 'radio') rawRole = inputType;
        else if (inputType === 'submit' || inputType === 'button') rawRole = 'button';
        else rawRole = 'textbox';
      }

      const editable = (
        tag === 'textarea' ||
        tag === 'select' ||
        (tag === 'input' && !['button', 'submit', 'checkbox', 'radio'].includes(inputType)) ||
        el.isContentEditable === true ||
        ariaRole === 'textbox' ||
        ariaRole === 'searchbox'
      );

      const ariaLabel = el.getAttribute('aria-label') || '';
      const titleAttr = el.getAttribute('title') || '';
      const placeholder = el.getAttribute('placeholder') || '';
      const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      const label = (ariaLabel || placeholder || titleAttr || text).slice(0, 180);
      let val = '';
      if (tag === 'select') {
        const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
        val = (opt ? (opt.text || opt.value || '') : (el.value || '')).trim().slice(0, 180);
      } else {
        val = (typeof el.value === 'string' ? el.value : '').slice(0, 180);
      }

      if (!label && !val && !editable && rawRole !== 'canvas') continue;

      let ref = el.getAttribute('data-sky-ref');
      if (!ref || usedRefs.has(ref)) {
        window.__skyRefSeq = (window.__skyRefSeq || 0) + 1;
        ref = 'sky_' + window.__skyRefSeq + '_' + tag;
        try { el.setAttribute('data-sky-ref', ref); } catch (_) {}
      }
      usedRefs.add(ref);

      const dialogEl = el.closest ? el.closest('[role="dialog"], dialog') : null;
      const dialogCtx = dialogEl ? (dialogEl.getAttribute('aria-label') || 'dialog').slice(0, 80) : '';
      let region = '';
      if (el.closest) {
        if (el.closest('main, [role="main"], article, [role="article"]')) {
          region = 'main';
        } else if (el.closest('nav, [role="navigation"], header, [role="banner"], footer, [role="contentinfo"], aside, [role="complementary"]')) {
          region = 'chrome';
        }
      }

      const target = passive ? textNodes : nodes;
      target.push({
        ref,
        raw_role: rawRole,
        label,
        value: val,
        editable,
        enabled: !el.disabled && el.getAttribute('aria-disabled') !== 'true',
        focused: el === deepActive,
        dialog_context: dialogCtx,
        region,
        automation_id: el.id || el.getAttribute('data-testid') || el.getAttribute('name') || '',
        rect: [Math.round(absLeft), Math.round(absTop), Math.round(r.width), Math.round(r.height)],
        path: prefixPath + '/' + tag + '[' + i + ']'
      });
    }
  };

  collectRoot(scopeRoot, 0, 0, 'cdp', 0);

  return {
    title: document.title || '',
    url: location.href || '',
    viewport: [vw, vh],
    screen_origin: [winX + chromeLeft, winY + chromeTop],
    nodes: nodes.concat(textNodes.slice(0, maxNodes - nodes.length))
  };
})()
"""


@dataclass(slots=True)
class CDPNodeHandle:
    """Opaque handle stored in `SceneNode.native_handle` for Tier 0.5 DOM actuation."""

    ws_url: str
    ref: str
    automation_id: str = ""
    raw_role: str = ""
    tab_id: str = ""


def is_chromium_browser(app_name: str, window_title: str = "") -> bool:
    """Return True if the active window looks like a Chromium/Electron browser."""
    haystack = f"{app_name or ''} {window_title or ''}".lower()
    return any(marker in haystack for marker in _BROWSER_APP_MARKERS)


def strip_browser_title_suffix(title: str) -> str:
    """Remove trailing ' - Google Chrome' etc. from an OS window title for tab matching."""
    cleaned = clean_ui_text(title or "")
    low = cleaned.lower()
    for suffix in _BROWSER_TITLE_SUFFIXES:
        if low.endswith(suffix):
            return cleaned[: len(cleaned) - len(suffix)].strip()
    return cleaned



_CDP_KEY_DEFS: dict[str, tuple[str, str, int, str]] = {
    "enter": ("Enter", "Enter", 13, "\r"),
    "return": ("Enter", "Enter", 13, "\r"),
    "tab": ("Tab", "Tab", 9, ""),
    "esc": ("Escape", "Escape", 27, ""),
    "escape": ("Escape", "Escape", 27, ""),
    "backspace": ("Backspace", "Backspace", 8, ""),
    "delete": ("Delete", "Delete", 46, ""),
    "del": ("Delete", "Delete", 46, ""),
    "space": (" ", "Space", 32, " "),
    "up": ("ArrowUp", "ArrowUp", 38, ""),
    "down": ("ArrowDown", "ArrowDown", 40, ""),
    "left": ("ArrowLeft", "ArrowLeft", 37, ""),
    "right": ("ArrowRight", "ArrowRight", 39, ""),
    "home": ("Home", "Home", 36, ""),
    "end": ("End", "End", 35, ""),
    "pageup": ("PageUp", "PageUp", 33, ""),
    "page_up": ("PageUp", "PageUp", 33, ""),
    "pagedown": ("PageDown", "PageDown", 34, ""),
    "page_down": ("PageDown", "PageDown", 34, ""),
}

_CDP_MODIFIER_BITS: dict[str, int] = {
    "alt": 1,
    "option": 1,
    "ctrl": 2,
    "control": 2,
    "meta": 4,
    "cmd": 4,
    "command": 4,
    "super": 4,
    "win": 4,
    "shift": 8,
}

VALID_WAIT_UNTIL = frozenset({"none", "domcontentloaded", "load", "networkidle"})



__all__ = [
    "CDPNodeHandle",
    "DEFAULT_CDP_URL",
    "VALID_WAIT_UNTIL",
    "_BROWSER_APP_MARKERS",
    "_BROWSER_TITLE_SUFFIXES",
    "_CDP_KEY_DEFS",
    "_CDP_MODIFIER_BITS",
    "_CDP_ROLE_MAP",
    "_DOM_EXTRACT_JS",
    "_LOOPBACK_HOSTS",
    "is_chromium_browser",
    "strip_browser_title_suffix",
]

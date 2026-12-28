/**
 * 文字安全跳脫、Markdown 強調與 KaTeX 數學公式排版工具
 */
window.CLAFormat = (function () {
  function escapeHtml(str) {
    if (str == null) return "";
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function fallbackMathToText(tex) {
    return String(tex)
      .replace(/\\rightarrow|\\to/g, "→")
      .replace(/\\leftarrow/g, "←")
      .replace(/\\times/g, "×")
      .replace(/\\div/g, "÷")
      .replace(/\\approx/g, "≈")
      .replace(/\\neq/g, "≠")
      .replace(/\\leq/g, "≤")
      .replace(/\\geq/g, "≥")
      .replace(/\\cdot/g, "·")
      .replace(/\\pi/g, "π")
      .replace(/\\frac\{([^{}]+)\}\{([^{}]+)\}/g, "$1/$2")
      .replace(/\\left|\\right/g, "")
      .trim();
  }

  function buildFractionHtml(num, den) {
    return (
      '<span class="math-frac" aria-label="' + den + '分之' + num + '">' +
      '<span class="math-frac-num">' + num + "</span>" +
      '<span class="math-frac-den">' + den + "</span>" +
      "</span>"
    );
  }

  function formatInlineFractions(safeText) {
    if (!safeText || safeText.indexOf("/") === -1) return safeText || "";

    // 1. 先將運算子後方如 × (1/4) 的括號分數轉為直式分數
    safeText = safeText.replace(
      /([×÷+\-=＝]\s*)\(\s*([1-9]\d{0,3})\s*\/\s*([1-9]\d{0,3})\s*\)/g,
      function (_, op, num, den) {
        return op + buildFractionHtml(num, den);
      }
    );

    // 2. 再將其餘獨立分數轉為直式分數（排除 11/09、11/30～12/04、YYYY/MM/DD 與小數比例）
    safeText = safeText.replace(
      /(^|[^\d/\\.:])([1-9]\d{0,3})\s*\/\s*([1-9]\d{0,3})(?![\d/\\.:])/g,
      function (full, prefix, num, den, offset, str) {
        const before = str.slice(Math.max(0, offset - 4), offset + prefix.length);
        const after = str.slice(offset + full.length, offset + full.length + 4);
        if (/[～~]/.test(before) || /[～~月日]/.test(after)) {
          return full;
        }
        return prefix + buildFractionHtml(num, den);
      }
    );

    return safeText;
  }

  function renderTex(tex, displayMode) {
    if (window.katex && typeof window.katex.renderToString === "function") {
      try {
        return window.katex.renderToString(tex.trim(), {
          displayMode: Boolean(displayMode),
          throwOnError: false,
          strict: false,
        });
      } catch (_) {
        return '<span class="math-fallback">' + formatInlineFractions(escapeHtml(fallbackMathToText(tex))) + "</span>";
      }
    }
    return '<span class="math-fallback">' + formatInlineFractions(escapeHtml(fallbackMathToText(tex))) + "</span>";
  }

  function renderRichText(raw) {
    if (!raw) return "";
    const placeholders = [];
    let text = String(raw);

    // 1. 先抽離區塊公式 $$...$$
    text = text.replace(/\$\$([\s\S]+?)\$\$/g, function (_, inner) {
      const idx = placeholders.length;
      placeholders.push('<div class="math-display">' + renderTex(inner, true) + "</div>");
      return "\u0000MATH" + idx + "\u0000";
    });

    // 2. 抽離行內公式 $...$
    text = text.replace(/\$([^\n$]+?)\$/g, function (full, inner) {
      // 避免把純金額誤判，若內容全空白則保留
      if (!inner.trim()) return full;
      const idx = placeholders.length;
      placeholders.push('<span class="math-inline">' + renderTex(inner, false) + "</span>");
      return "\u0000MATH" + idx + "\u0000";
    });

    // 3. 安全跳脫 HTML，轉直式分數、**粗體**、Markdown 表格與換行
    let safe = escapeHtml(text);
    safe = formatInlineFractions(safe);
    safe = safe.replace(/\*\*([^*]+?)\*\*/g, "<strong>$1</strong>");

    // 3b. 將連續的 Markdown 表格列（| ... |）轉為結構化 HTML 表格
    if (safe.indexOf("\n|") !== -1 || safe.indexOf("| ") === 0) {
      const lines = safe.split("\n");
      const out = [];
      let i = 0;
      const isPipeRow = function (ln) {
        const t = ln.trim();
        return t.length >= 3 && t.charAt(0) === "|" && t.charAt(t.length - 1) === "|";
      };
      const isSepRow = function (ln) {
        return /^\|\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|$/.test(ln.trim());
      };
      const splitCells = function (ln) {
        return ln.trim().slice(1, -1).split("|").map(function (c) { return c.trim(); });
      };
      while (i < lines.length) {
        if (i + 1 < lines.length && isPipeRow(lines[i]) && isSepRow(lines[i + 1])) {
          const headers = splitCells(lines[i]);
          const bodyRows = [];
          i += 2;
          while (i < lines.length && isPipeRow(lines[i])) {
            bodyRows.push(splitCells(lines[i]));
            i += 1;
          }
          let tbl = '<div class="inline-table-wrap"><table class="inline-data-table"><thead><tr>';
          headers.forEach(function (h) { tbl += "<th>" + h + "</th>"; });
          tbl += "</tr></thead><tbody>";
          bodyRows.forEach(function (r) {
            tbl += "<tr>";
            r.forEach(function (c) { tbl += "<td>" + c + "</td>"; });
            tbl += "</tr>";
          });
          tbl += "</tbody></table></div>";
          out.push(tbl);
        } else {
          out.push(lines[i]);
          i += 1;
        }
      }
      safe = out.reduce(function (acc, cur, idx) {
        if (idx === 0) return cur;
        const prev = out[idx - 1];
        if (prev.indexOf('<div class="inline-table-wrap">') === 0 || cur.indexOf('<div class="inline-table-wrap">') === 0) {
          return acc + cur;
        }
        return acc + "<br>" + cur;
      }, "");
    } else {
      safe = safe.replace(/\n/g, "<br>");
    }

    // 4. 還原公式節點
    safe = safe.replace(/\u0000MATH(\d+)\u0000/g, function (_, idxStr) {
      return placeholders[Number(idxStr)] || "";
    });

    return safe;
  }

  function sanitizeUrl(raw, allowRelative) {
    if (!raw) return "";
    const s = String(raw).trim();
    if (!s || /[\u0000-\u001F\u007F]/.test(s)) return "";
    if (/^https:\/\//i.test(s)) return s;
    if (allowRelative && !/^[a-z][a-z0-9+.-]*:/i.test(s) && !s.startsWith("//")) {
      return s;
    }
    return "";
  }

  function setCookie(name, value, maxAgeSeconds) {
    if (typeof document === "undefined") return;
    const ttl = typeof maxAgeSeconds === "number" ? maxAgeSeconds : 15552000;
    const secure =
      typeof window !== "undefined" &&
      window.location &&
      window.location.protocol === "https:"
        ? "; Secure"
        : "";
    document.cookie =
      encodeURIComponent(name) +
      "=" +
      encodeURIComponent(String(value)) +
      "; path=/; max-age=" +
      Math.max(0, Math.floor(ttl)) +
      "; SameSite=Lax" +
      secure;
  }

  function getCookie(name) {
    if (typeof document === "undefined" || !document.cookie) return null;
    const encodedPrefix = encodeURIComponent(name) + "=";
    const parts = document.cookie.split(";");
    for (let i = 0; i < parts.length; i += 1) {
      const item = parts[i].trim();
      if (item.indexOf(encodedPrefix) === 0) {
        try {
          return decodeURIComponent(item.slice(encodedPrefix.length));
        } catch (_) {
          return null;
        }
      }
    }
    return null;
  }

  function deleteCookie(name) {
    setCookie(name, "", 0);
  }

  return {
    escapeHtml: escapeHtml,
    renderRichText: renderRichText,
    sanitizeUrl: sanitizeUrl,
    setCookie: setCookie,
    getCookie: getCookie,
    deleteCookie: deleteCookie,
  };
})();

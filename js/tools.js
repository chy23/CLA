/**
 * 課堂形成性評量隨手教具：
 * - 思考計時器 (T)
 * - 班級隨機抽號器 (R)
 * - 板書畫筆標記 (B)
 * - 圖片放大燈箱
 * - 投影字級縮放與全螢幕 (F)
 * - 快捷鍵一覽 (?)
 */
window.CLATools = (function () {
  const fmt = window.CLAFormat || {};
  const STORAGE_SCALE_KEY = "cla_stage_scale";
  const COOKIE_TIMER_KEY = "cla_timer_sec";
  const COOKIE_PICKER_KEY = "cla_picker_v2";
  const DEFAULT_ROSTER_SIZE = 25;

  let activePopover = null; // 'timer' | 'picker' | null
  let timerSeconds = 60;
  let timerRemaining = 60;
  let timerRunning = false;
  let timerInterval = null;
  let timerMuted = false;
  let sharedAudioCtx = null;
  let activeAlarmNodes = [];
  let alarmEndTimeout = null;
  let alarmRinging = false;

  let rosterSize = DEFAULT_ROSTER_SIZE;
  let vacantNumbers = new Set();
  let drawnNumbers = [];
  let lastDrawn = null;
  let vacantGridOpen = false;

  // 畫筆狀態
  let drawEnabled = false;
  let drawColor = "#B33A2E";
  let drawLineWidth = 3.5;
  let isDrawingStroke = false;
  let canvasEl = null;
  let ctx = null;
  let drawDockEl = null;

  function ensureAudioContext() {
    if (typeof window === "undefined") return null;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return null;
    try {
      if (!sharedAudioCtx || sharedAudioCtx.state === "closed") {
        sharedAudioCtx = new AudioCtx();
      }
      if (sharedAudioCtx.state === "suspended" && typeof sharedAudioCtx.resume === "function") {
        sharedAudioCtx.resume().catch(() => {});
      }
      return sharedAudioCtx;
    } catch (_) {
      return null;
    }
  }

  function playCountdownBeep(secLeft) {
    if (timerMuted) return;
    try {
      const ac = ensureAudioContext();
      if (!ac) return;
      const now = ac.currentTime;
      const freq = secLeft <= 2 ? 1046.5 : 880;
      const osc = ac.createOscillator();
      const gain = ac.createGain();
      osc.type = "triangle";
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.001, now);
      gain.gain.exponentialRampToValueAtTime(0.22, now + 0.015);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.14);
      osc.connect(gain);
      gain.connect(ac.destination);
      osc.start(now);
      osc.stop(now + 0.15);
    } catch (_) {
      // 忽略自動播放權限受限
    }
  }

  function stopAlarmSound() {
    if (alarmEndTimeout) {
      clearTimeout(alarmEndTimeout);
      alarmEndTimeout = null;
    }
    if (activeAlarmNodes.length) {
      activeAlarmNodes.forEach((node) => {
        try {
          if (node.osc && typeof node.osc.stop === "function") node.osc.stop();
          if (node.osc && typeof node.osc.disconnect === "function") node.osc.disconnect();
          if (node.gain && typeof node.gain.disconnect === "function") node.gain.disconnect();
        } catch (_) {
          // 忽略已結束之音源節點
        }
      });
      activeAlarmNodes = [];
    }
    if (alarmRinging) {
      alarmRinging = false;
      updateTimerUI();
    } else {
      alarmRinging = false;
    }
  }

  function playGentleChime() {
    stopAlarmSound();
    if (timerMuted) return;
    try {
      const ac = ensureAudioContext();
      if (!ac) return;
      const now = ac.currentTime;
      const melody = [523.25, 659.25, 783.99, 1046.5];
      const offsets = [0.0, 0.22, 0.44, 0.68];
      for (let cycle = 0; cycle < 4; cycle += 1) {
        const base = now + cycle * 2.0;
        melody.forEach((freq, idx) => {
          const osc = ac.createOscillator();
          const gain = ac.createGain();
          const startAt = base + offsets[idx];
          const dur = idx === melody.length - 1 ? 1.32 : 0.72;
          osc.type = "sine";
          osc.frequency.value = freq;
          gain.gain.setValueAtTime(0.001, startAt);
          gain.gain.exponentialRampToValueAtTime(0.24, startAt + 0.03);
          gain.gain.exponentialRampToValueAtTime(0.0001, startAt + dur - 0.04);
          osc.connect(gain);
          gain.connect(ac.destination);
          osc.start(startAt);
          osc.stop(startAt + dur);
          activeAlarmNodes.push({ osc: osc, gain: gain });
        });
      }
      alarmRinging = true;
      alarmEndTimeout = setTimeout(() => {
        alarmEndTimeout = null;
        alarmRinging = false;
        activeAlarmNodes = [];
        updateTimerUI();
      }, 8050);
    } catch (_) {
      // 忽略自動播放權限受限
    }
  }

  function formatMMSS(sec) {
    const s = Math.max(0, Math.floor(sec));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return String(m).padStart(2, "0") + ":" + String(r).padStart(2, "0");
  }

  /* --------------------------------------------------------------------------
     字級縮放 (標準 / 大 / 特大)
     -------------------------------------------------------------------------- */
  function applyScale(scale) {
    const valid = ["md", "lg", "xl"].includes(scale) ? scale : "md";
    if (valid === "md") {
      document.body.removeAttribute("data-scale");
    } else {
      document.body.setAttribute("data-scale", valid);
    }
    if (fmt.setCookie) fmt.setCookie(STORAGE_SCALE_KEY, valid);
    try {
      localStorage.setItem(STORAGE_SCALE_KEY, valid);
    } catch (_) {
      // 忽略私密瀏覽模式限制
    }
    document.querySelectorAll("[data-scale-choice]").forEach((btn) => {
      btn.classList.toggle("is-active", btn.getAttribute("data-scale-choice") === valid);
    });
  }

  function initScale() {
    let saved = fmt.getCookie ? fmt.getCookie(STORAGE_SCALE_KEY) : null;
    if (!saved) {
      try {
        saved = localStorage.getItem(STORAGE_SCALE_KEY);
      } catch (_) {
        saved = null;
      }
    }
    applyScale(saved || "md");
    document.querySelectorAll("[data-scale-choice]").forEach((btn) => {
      btn.addEventListener("click", () => {
        applyScale(btn.getAttribute("data-scale-choice"));
      });
    });
  }

  /* --------------------------------------------------------------------------
     計時器與抽號器 Popover UI
     -------------------------------------------------------------------------- */
  function loadTimerState() {
    if (!fmt.getCookie) return;
    const raw = fmt.getCookie(COOKIE_TIMER_KEY);
    if (!raw) return;
    const val = Number(raw);
    if (Number.isInteger(val) && val >= 1 && val <= 5999) {
      timerSeconds = val;
      timerRemaining = val;
    }
  }

  function saveTimerState() {
    if (fmt.setCookie) fmt.setCookie(COOKIE_TIMER_KEY, String(timerSeconds));
  }

  function updateTimerUI() {
    const badge = document.getElementById("headerTimerBadge");
    const display = document.getElementById("timerDisplay");
    const toggleBtn = document.getElementById("timerStartBtn");
    const minEl = document.getElementById("timerMinInput");
    const secEl = document.getElementById("timerSecInput");

    const isWarning = timerRunning && timerRemaining > 0 && timerRemaining <= 5;
    const isDone = timerRemaining === 0 && !timerRunning;

    if (display) {
      display.textContent = formatMMSS(timerRemaining);
      display.classList.toggle("is-warning", isWarning);
      display.classList.toggle("is-done", isDone);
    }
    if (toggleBtn) toggleBtn.textContent = timerRunning ? "暫停" : "開始倒數";

    if (minEl && secEl && document.activeElement !== minEl && document.activeElement !== secEl) {
      minEl.value = String(Math.floor(timerSeconds / 60));
      secEl.value = String(timerSeconds % 60);
    }

    if (badge) {
      const showBadge = timerRunning || timerRemaining !== timerSeconds || alarmRinging;
      badge.hidden = !showBadge;
      badge.textContent = alarmRinging ? "🔔 時間到（點擊靜音）" : "⏱ " + formatMMSS(timerRemaining);
      badge.title = alarmRinging ? "點擊停止鈴聲" : "點擊開啟計時器";
      badge.style.cursor = "pointer";
      badge.classList.toggle("is-warning", isWarning);
      badge.classList.toggle("is-done", isDone);
    }
  }

  function stopTimerInterval() {
    if (timerInterval) {
      clearInterval(timerInterval);
      timerInterval = null;
    }
    timerRunning = false;
  }

  function setTimerPreset(sec) {
    const clamped = Math.min(5999, Math.max(1, Math.floor(Number(sec) || 60)));
    stopAlarmSound();
    stopTimerInterval();
    timerSeconds = clamped;
    timerRemaining = clamped;
    saveTimerState();
    updateTimerUI();
  }

  function toggleTimerRun() {
    if (timerRunning) {
      stopAlarmSound();
      stopTimerInterval();
      updateTimerUI();
      return;
    }
    stopAlarmSound();
    ensureAudioContext();
    if (timerRemaining <= 0) {
      timerRemaining = timerSeconds;
    }
    timerRunning = true;
    updateTimerUI();
    timerInterval = setInterval(() => {
      timerRemaining -= 1;
      if (timerRemaining > 0 && timerRemaining <= 5) {
        playCountdownBeep(timerRemaining);
      } else if (timerRemaining <= 0) {
        timerRemaining = 0;
        stopTimerInterval();
        playGentleChime();
      }
      updateTimerUI();
    }, 1000);
  }

  function parseVacantText(raw, maxN) {
    const set = new Set();
    if (!raw) return set;
    const limit = Math.min(60, Math.max(1, Number(maxN) || DEFAULT_ROSTER_SIZE));
    const tokens = String(raw).split(/[,，、\s;；]+/);
    tokens.forEach((tok) => {
      const s = tok.trim();
      if (!s) return;
      const rangeM = s.match(/^(\d+)\s*[-～~]\s*(\d+)$/);
      if (rangeM) {
        const a = Math.max(1, Math.min(limit, Number(rangeM[1])));
        const b = Math.max(1, Math.min(limit, Number(rangeM[2])));
        const lo = Math.min(a, b);
        const hi = Math.max(a, b);
        for (let k = lo; k <= hi; k += 1) set.add(k);
        return;
      }
      if (/^\d+$/.test(s)) {
        const num = Number(s);
        if (num >= 1 && num <= limit) set.add(num);
      }
    });
    return set;
  }

  function sortedVacantList() {
    return Array.from(vacantNumbers).filter((n) => n >= 1 && n <= rosterSize).sort((a, b) => a - b);
  }

  function savePickerState() {
    if (!fmt.setCookie) return;
    const payload = {
      n: rosterSize,
      v: sortedVacantList(),
      d: drawnNumbers.filter((n) => n >= 1 && n <= rosterSize && !vacantNumbers.has(n)),
    };
    fmt.setCookie(COOKIE_PICKER_KEY, JSON.stringify(payload));
  }

  function loadPickerState() {
    rosterSize = DEFAULT_ROSTER_SIZE;
    vacantNumbers = new Set();
    drawnNumbers = [];
    lastDrawn = null;
    if (!fmt.getCookie) return;
    const raw = fmt.getCookie(COOKIE_PICKER_KEY);
    if (!raw) return;
    try {
      const data = JSON.parse(raw);
      if (data && typeof data === "object") {
        const nVal = Number(data.n);
        if (Number.isInteger(nVal) && nVal >= 1 && nVal <= 60) {
          rosterSize = nVal;
        }
        if (Array.isArray(data.v)) {
          data.v.forEach((x) => {
            const num = Number(x);
            if (Number.isInteger(num) && num >= 1 && num <= rosterSize) vacantNumbers.add(num);
          });
        }
        if (Array.isArray(data.d)) {
          const seen = new Set();
          data.d.forEach((x) => {
            const num = Number(x);
            if (Number.isInteger(num) && num >= 1 && num <= rosterSize && !vacantNumbers.has(num) && !seen.has(num)) {
              seen.add(num);
              drawnNumbers.push(num);
            }
          });
          if (drawnNumbers.length) {
            lastDrawn = drawnNumbers[drawnNumbers.length - 1];
          }
        }
      }
    } catch (_) {
      // 忽略損毀的抽號 Cookie
    }
  }

  function renderVacantGrid() {
    const gridEl = document.getElementById("pickerVacantGrid");
    const toggleBtn = document.getElementById("pickerVacantToggle");
    if (!gridEl) return;
    if (toggleBtn) {
      toggleBtn.setAttribute("aria-expanded", vacantGridOpen ? "true" : "false");
      toggleBtn.textContent = vacantGridOpen ? "收合 ▴" : "選號 ▾";
    }
    gridEl.hidden = !vacantGridOpen;
    if (!vacantGridOpen) return;

    gridEl.innerHTML = "";
    for (let i = 1; i <= rosterSize; i += 1) {
      const btn = document.createElement("button");
      btn.type = "button";
      const isVacant = vacantNumbers.has(i);
      const isDrawn = drawnNumbers.includes(i);
      btn.className = "picker-seat-btn" + (isVacant ? " is-vacant" : isDrawn ? " is-drawn" : "");
      btn.textContent = String(i);
      btn.title = isVacant ? `第 ${i} 號目前為空號（點擊恢復）` : `點擊將第 ${i} 號設為空號`;
      btn.setAttribute("aria-pressed", isVacant ? "true" : "false");
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        if (vacantNumbers.has(i)) {
          vacantNumbers.delete(i);
        } else {
          vacantNumbers.add(i);
          drawnNumbers = drawnNumbers.filter((n) => n !== i);
          if (lastDrawn === i) {
            lastDrawn = drawnNumbers.length ? drawnNumbers[drawnNumbers.length - 1] : null;
          }
        }
        savePickerState();
        updatePickerUI();
      });
      gridEl.appendChild(btn);
    }
  }

  function updatePickerUI() {
    const numEl = document.getElementById("pickerNum");
    const subEl = document.getElementById("pickerSub");
    const histEl = document.getElementById("pickerHistory");
    const inputEl = document.getElementById("pickerRosterInput");
    const vacantInputEl = document.getElementById("pickerVacantInput");

    const vacList = sortedVacantList();
    const validCount = Math.max(0, rosterSize - vacList.length);

    if (inputEl && Number(inputEl.value) !== rosterSize) {
      inputEl.value = String(rosterSize);
    }
    if (vacantInputEl && document.activeElement !== vacantInputEl) {
      vacantInputEl.value = vacList.join(", ");
    }
    if (numEl) {
      if (validCount === 0) {
        numEl.textContent = "無";
      } else {
        numEl.textContent = lastDrawn !== null ? String(lastDrawn) + " 號" : "--";
      }
    }
    if (subEl) {
      if (validCount === 0) {
        subEl.textContent = "目前所有座號皆設為空號";
      } else {
        const remain = Math.max(0, validCount - drawnNumbers.length);
        const vacSuffix = vacList.length ? `・空號 ${vacList.length} 位` : "";
        subEl.textContent = `有效 ${validCount} 位・已抽 ${drawnNumbers.length} 位・尚餘 ${remain} 位${vacSuffix}`;
      }
    }
    if (histEl) {
      const parts = [];
      parts.push(
        drawnNumbers.length
          ? "已抽座號：" + drawnNumbers.join("、")
          : "尚未抽出座號，點擊下方按鈕開始抽籤。"
      );
      if (vacList.length) {
        parts.push("已略過空號：" + vacList.join("、"));
      }
      histEl.textContent = parts.join("\n");
      histEl.style.whiteSpace = "pre-line";
    }
    renderVacantGrid();
  }

  function drawNextStudent() {
    const validSeats = [];
    for (let i = 1; i <= rosterSize; i += 1) {
      if (!vacantNumbers.has(i)) validSeats.push(i);
    }
    if (!validSeats.length) {
      lastDrawn = null;
      updatePickerUI();
      return;
    }
    let available = validSeats.filter((n) => !drawnNumbers.includes(n));
    if (!available.length) {
      drawnNumbers = [];
      available = validSeats.slice();
    }
    const pick = available[Math.floor(Math.random() * available.length)];
    drawnNumbers.push(pick);
    lastDrawn = pick;
    savePickerState();
    updatePickerUI();
  }

  function closePopovers() {
    activePopover = null;
    const tPop = document.getElementById("timerPopover");
    const pPop = document.getElementById("pickerPopover");
    const tBtn = document.getElementById("btnTimerTool");
    const pBtn = document.getElementById("btnPickerTool");
    if (tPop) tPop.hidden = true;
    if (pPop) pPop.hidden = true;
    if (tBtn) tBtn.classList.remove("is-active");
    if (pBtn) pBtn.classList.remove("is-active");
  }

  function togglePopover(name) {
    if (activePopover === name) {
      closePopovers();
      return;
    }
    closePopovers();
    activePopover = name;
    const pop = document.getElementById(name === "timer" ? "timerPopover" : "pickerPopover");
    const btn = document.getElementById(name === "timer" ? "btnTimerTool" : "btnPickerTool");
    if (pop) pop.hidden = false;
    if (btn) btn.classList.add("is-active");
  }

  /* --------------------------------------------------------------------------
     板書畫筆圖層 (Pointer Events)
     -------------------------------------------------------------------------- */
  function resizeCanvas() {
    if (!canvasEl) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = window.innerWidth;
    const h = window.innerHeight;
    canvasEl.width = w * dpr;
    canvasEl.height = h * dpr;
    canvasEl.style.width = w + "px";
    canvasEl.style.height = h + "px";
    ctx = canvasEl.getContext("2d");
    if (ctx) {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
    }
  }

  function clearBoardCanvas() {
    if (ctx && canvasEl) {
      ctx.clearRect(0, 0, canvasEl.width, canvasEl.height);
    }
  }

  function setDrawEnabled(enabled) {
    drawEnabled = Boolean(enabled);
    document.body.classList.toggle("is-drawing", drawEnabled);
    const btn = document.getElementById("btnDrawTool");
    if (btn) btn.classList.toggle("is-active", drawEnabled);
    if (drawDockEl) drawDockEl.hidden = !drawEnabled;
  }

  function initDrawBoard() {
    canvasEl = document.getElementById("drawCanvas");
    drawDockEl = document.getElementById("drawDock");
    if (!canvasEl) return;

    resizeCanvas();
    window.addEventListener("resize", resizeCanvas);

    canvasEl.addEventListener("pointerdown", (e) => {
      if (!drawEnabled || !ctx) return;
      isDrawingStroke = true;
      canvasEl.setPointerCapture(e.pointerId);
      ctx.beginPath();
      ctx.strokeStyle = drawColor;
      ctx.lineWidth = drawLineWidth;
      ctx.globalAlpha = drawColor === "rgba(250, 204, 21, 0.45)" ? 0.55 : 1;
      ctx.moveTo(e.clientX, e.clientY);
    });

    canvasEl.addEventListener("pointermove", (e) => {
      if (!isDrawingStroke || !drawEnabled || !ctx) return;
      ctx.lineTo(e.clientX, e.clientY);
      ctx.stroke();
    });

    const endStroke = () => {
      isDrawingStroke = false;
      if (ctx) ctx.closePath();
    };
    canvasEl.addEventListener("pointerup", endStroke);
    canvasEl.addEventListener("pointercancel", endStroke);

    document.querySelectorAll("[data-pen-color]").forEach((btn) => {
      btn.addEventListener("click", () => {
        drawColor = btn.getAttribute("data-pen-color");
        drawLineWidth = Number(btn.getAttribute("data-pen-width") || "3.5");
        document.querySelectorAll("[data-pen-color]").forEach((b) => {
          b.classList.toggle("is-active", b === btn);
        });
      });
    });

    const clearBtn = document.getElementById("btnClearBoard");
    if (clearBtn) clearBtn.addEventListener("click", clearBoardCanvas);

    const closeDrawBtn = document.getElementById("btnCloseDraw");
    if (closeDrawBtn) closeDrawBtn.addEventListener("click", () => setDrawEnabled(false));
  }

  /* --------------------------------------------------------------------------
     圖片放大燈箱 & 快捷鍵彈窗
     -------------------------------------------------------------------------- */
  let currentZoomPct = 100;

  function openLightbox(src, caption) {
    const cleanSrc = window.CLAFormat && window.CLAFormat.sanitizeUrl
      ? window.CLAFormat.sanitizeUrl(src, true)
      : "";
    if (!cleanSrc) return;
    const modal = document.getElementById("lightboxModal");
    const img = document.getElementById("lightboxImg");
    const cap = document.getElementById("lightboxCaption");
    if (!modal || !img) return;
    currentZoomPct = 100;
    img.src = cleanSrc;
    img.alt = caption || "試題配圖";
    img.style.width = "100%";
    if (cap) cap.textContent = caption || "試題配圖";
    modal.hidden = false;
    updateZoomButtons();
  }

  function closeLightbox() {
    const modal = document.getElementById("lightboxModal");
    if (modal) modal.hidden = true;
  }

  function updateZoomButtons() {
    const img = document.getElementById("lightboxImg");
    if (img) {
      img.style.width = currentZoomPct === 100 ? "100%" : currentZoomPct + "%";
      img.style.maxWidth = currentZoomPct === 100 ? "100%" : "none";
    }
    document.querySelectorAll("[data-lightbox-zoom]").forEach((b) => {
      b.classList.toggle("is-active", Number(b.getAttribute("data-lightbox-zoom")) === currentZoomPct);
    });
  }

  function toggleShortcutModal(force) {
    const modal = document.getElementById("shortcutModal");
    if (!modal) return;
    const next = typeof force === "boolean" ? force : modal.hidden;
    modal.hidden = !next;
  }

  function toggleFullscreen() {
    if (!document.fullscreenElement) {
      document.documentElement.requestFullscreen().catch(() => {});
    } else {
      document.exitFullscreen().catch(() => {});
    }
  }

  function init() {
    loadTimerState();
    loadPickerState();
    initScale();
    initDrawBoard();

    const btnTimer = document.getElementById("btnTimerTool");
    const btnPicker = document.getElementById("btnPickerTool");
    const btnDraw = document.getElementById("btnDrawTool");
    const btnFs = document.getElementById("btnFullscreen");
    const btnHelp = document.getElementById("btnShortcutHelp");

    if (btnTimer) btnTimer.addEventListener("click", (e) => { e.stopPropagation(); togglePopover("timer"); });
    if (btnPicker) btnPicker.addEventListener("click", (e) => { e.stopPropagation(); togglePopover("picker"); });
    if (btnDraw) btnDraw.addEventListener("click", () => setDrawEnabled(!drawEnabled));
    if (btnFs) btnFs.addEventListener("click", toggleFullscreen);
    if (btnHelp) btnHelp.addEventListener("click", () => toggleShortcutModal(true));

    document.querySelectorAll("[data-close-popover]").forEach((b) => {
      b.addEventListener("click", closePopovers);
    });

    // 計時器按鈕與自訂時間
    document.querySelectorAll("[data-timer-preset]").forEach((b) => {
      b.addEventListener("click", () => setTimerPreset(Number(b.getAttribute("data-timer-preset"))));
    });
    const tMinInput = document.getElementById("timerMinInput");
    const tSecInput = document.getElementById("timerSecInput");
    const tApplyBtn = document.getElementById("timerApplyBtn");
    function applyCustomTimerInput() {
      const mins = Math.min(99, Math.max(0, Math.floor(Number(tMinInput ? tMinInput.value : 0) || 0)));
      const secs = Math.min(59, Math.max(0, Math.floor(Number(tSecInput ? tSecInput.value : 0) || 0)));
      const total = Math.max(1, mins * 60 + secs);
      setTimerPreset(total);
    }
    if (tApplyBtn) tApplyBtn.addEventListener("click", applyCustomTimerInput);
    [tMinInput, tSecInput].forEach((inp) => {
      if (!inp) return;
      inp.addEventListener("change", applyCustomTimerInput);
      inp.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          applyCustomTimerInput();
          inp.blur();
        }
      });
    });

    const tStart = document.getElementById("timerStartBtn");
    const tReset = document.getElementById("timerResetBtn");
    const tMute = document.getElementById("timerMuteBtn");
    const tBadge = document.getElementById("headerTimerBadge");
    if (tStart) tStart.addEventListener("click", toggleTimerRun);
    if (tReset) tReset.addEventListener("click", () => setTimerPreset(timerSeconds));
    if (tMute) {
      tMute.addEventListener("click", () => {
        timerMuted = !timerMuted;
        tMute.textContent = timerMuted ? "靜音" : "鈴聲";
        if (timerMuted) stopAlarmSound();
      });
    }
    if (tBadge) {
      tBadge.addEventListener("click", (e) => {
        e.stopPropagation();
        if (alarmRinging) stopAlarmSound();
        else togglePopover("timer");
      });
    }

    // 抽號器按鈕與空號設定
    const pDraw = document.getElementById("pickerDrawBtn");
    const pReset = document.getElementById("pickerResetBtn");
    const pInput = document.getElementById("pickerRosterInput");
    const pVacantInput = document.getElementById("pickerVacantInput");
    const pVacantToggle = document.getElementById("pickerVacantToggle");

    function applyVacantInput() {
      if (!pVacantInput) return;
      vacantNumbers = parseVacantText(pVacantInput.value, rosterSize);
      drawnNumbers = drawnNumbers.filter((n) => !vacantNumbers.has(n));
      if (lastDrawn !== null && vacantNumbers.has(lastDrawn)) {
        lastDrawn = drawnNumbers.length ? drawnNumbers[drawnNumbers.length - 1] : null;
      }
      savePickerState();
      updatePickerUI();
    }

    if (pDraw) pDraw.addEventListener("click", drawNextStudent);
    if (pReset) {
      pReset.addEventListener("click", () => {
        drawnNumbers = [];
        lastDrawn = null;
        savePickerState();
        updatePickerUI();
      });
    }
    if (pInput) {
      pInput.addEventListener("change", () => {
        const val = Math.min(60, Math.max(1, Number(pInput.value) || DEFAULT_ROSTER_SIZE));
        rosterSize = val;
        vacantNumbers = new Set(Array.from(vacantNumbers).filter((n) => n <= rosterSize));
        drawnNumbers = drawnNumbers.filter((n) => n <= rosterSize && !vacantNumbers.has(n));
        if (lastDrawn && (lastDrawn > rosterSize || vacantNumbers.has(lastDrawn))) {
          lastDrawn = drawnNumbers.length ? drawnNumbers[drawnNumbers.length - 1] : null;
        }
        savePickerState();
        updatePickerUI();
      });
    }
    if (pVacantInput) {
      pVacantInput.addEventListener("change", applyVacantInput);
      pVacantInput.addEventListener("keydown", (e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          applyVacantInput();
          pVacantInput.blur();
        }
      });
    }
    if (pVacantToggle) {
      pVacantToggle.addEventListener("click", (e) => {
        e.stopPropagation();
        vacantGridOpen = !vacantGridOpen;
        renderVacantGrid();
      });
    }

    // 燈箱事件
    const lbModal = document.getElementById("lightboxModal");
    const lbClose = document.getElementById("lightboxCloseBtn");
    if (lbClose) lbClose.addEventListener("click", closeLightbox);
    if (lbModal) {
      lbModal.addEventListener("click", (e) => {
        if (e.target === lbModal) closeLightbox();
      });
    }
    document.querySelectorAll("[data-lightbox-zoom]").forEach((b) => {
      b.addEventListener("click", () => {
        currentZoomPct = Number(b.getAttribute("data-lightbox-zoom"));
        updateZoomButtons();
      });
    });

    // 快捷鍵說明彈窗
    const scModal = document.getElementById("shortcutModal");
    const scClose = document.getElementById("shortcutCloseBtn");
    if (scClose) scClose.addEventListener("click", () => toggleShortcutModal(false));
    if (scModal) {
      scModal.addEventListener("click", (e) => {
        if (e.target === scModal) toggleShortcutModal(false);
      });
    }

    // 點擊空白處關閉 Popover
    document.addEventListener("click", (e) => {
      if (!activePopover) return;
      const anchor = e.target.closest(".tool-anchor");
      if (!anchor) closePopovers();
    });

    updateTimerUI();
    updatePickerUI();
  }

  return {
    init: init,
    togglePopover: togglePopover,
    closePopovers: closePopovers,
    setDrawEnabled: setDrawEnabled,
    isDrawEnabled: function () { return drawEnabled; },
    clearBoardCanvas: clearBoardCanvas,
    openLightbox: openLightbox,
    closeLightbox: closeLightbox,
    toggleShortcutModal: toggleShortcutModal,
    toggleFullscreen: toggleFullscreen,
  };
})();

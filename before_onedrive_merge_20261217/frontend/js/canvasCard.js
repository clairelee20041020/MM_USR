/**
 * HTML5 Canvas 動態藥單圖卡繪製引擎 + Web Speech API (TTS) 語音朗讀模組
 */

window.MedCanvasCard = (() => {
  const TIMING_TEXT = {
    before_meal: '飯前',
    after_meal: '飯後',
    anytime: '不限飯前飯後',
    bedtime: '睡前',
    as_needed: '需要時依藥袋使用',
    as_prescribed: '依藥袋指示'
  };

  const USAGE_TEXT = {
    oral: '口服',
    eye: '點眼睛',
    ear: '點耳朵或塗抹耳部',
    topical: '外用塗抹',
    as_prescribed: '依藥袋指示'
  };

  function normalizedDose(value) {
    if (typeof value === 'number') return Number.isFinite(value) && value > 0 ? value : null;
    if (value === null || value === undefined || value === '') return null;
    const raw = String(value).normalize('NFKC').replace(/\s+/g, '');
    const pattern = '(?:\\d+\\/\\d+|\\d+(?:\\.\\d+)?|半|一|二|兩|三|四|五|六|七|八|九|十)';
    const parse = (token) => {
      if (token === '半') return 0.5;
      if (/^\d+\/\d+$/.test(token)) {
        const [numerator, denominator] = token.split('/').map(Number);
        return denominator ? numerator / denominator : null;
      }
      const chinese = { 一: 1, 二: 2, 兩: 2, 三: 3, 四: 4, 五: 5, 六: 6, 七: 7, 八: 8, 九: 9, 十: 10 };
      if (Object.prototype.hasOwnProperty.call(chinese, token)) return chinese[token];
      const amount = Number(token);
      return Number.isFinite(amount) && amount > 0 ? amount : null;
    };
    const perDose = raw.match(new RegExp(`(?:每次|每回)(?:服用|使用)?(${pattern})`));
    if (perDose) return parse(perDose[1]);
    if (raw.includes('適量')) {
      const printed = raw.match(new RegExp(`(${pattern})(?=適量)`));
      return printed ? (parse(printed[1]) || 1) : 1;
    }
    const amount = raw.match(new RegExp(`(${pattern})(?=(?:顆|錠|粒|片|包|滴|噴|吸|個|支|條|瓶|毫升|ml|mg|tabs?|caps?)|$)`, 'i'));
    return amount ? parse(amount[1]) : null;
  }

  function resolvedTiming(med) {
    if (med.timing === 'as_prescribed' && ['eye', 'ear', 'topical'].includes(med.usage)) return 'anytime';
    return med.timing || 'as_prescribed';
  }

  const medicationPhotoAtlas = new Image();
  let medicationPhotoAtlasReady = false;
  const canvasRefreshers = new Map();
  const PHOTO_CROPS = {
    oval_tablet: { x: 0, y: 225, width: 430, height: 340 },
    round_tablet: { x: 458, y: 225, width: 380, height: 340 },
    capsule: { x: 858, y: 220, width: 455, height: 345 },
    eye_drop: { x: 1340, y: 38, width: 292, height: 655 },
    ointment: { x: 1630, y: 195, width: 540, height: 350 }
  };
  medicationPhotoAtlas.addEventListener('load', () => {
    medicationPhotoAtlasReady = true;
    canvasRefreshers.forEach((refresh, canvas) => {
      if (canvas.isConnected) refresh();
      else canvasRefreshers.delete(canvas);
    });
  });
  medicationPhotoAtlas.src = new URL('../assets/medication-photos.png', document.currentScript.src).href;

  // ==================== TTS Controller (微軟 Edge-TTS 優先，失敗時退回瀏覽器語音) ====================
  let activeButton = null;
  let currentAudio = null;
  let speechRequestId = 0;

  function updateBanner(visible, text = '') {
    const banner = document.getElementById('ttsBanner');
    const bannerText = document.getElementById('ttsBannerText');
    const stopBtn = document.getElementById('stopAllSpeechBtn');
    if (!banner || !bannerText) return;

    if (visible) {
      bannerText.textContent = text;
      banner.classList.remove('hidden');
      if (stopBtn) stopBtn.hidden = false;
    } else {
      banner.classList.add('hidden');
      if (stopBtn) stopBtn.hidden = true;
    }
  }

  function stopSpeech() {
    speechRequestId += 1;

    if (currentAudio) {
      currentAudio.pause();
      currentAudio.src = '';
      currentAudio = null;
    }
    if ('speechSynthesis' in window) {
      window.speechSynthesis.cancel();
    }
    if (activeButton) {
      activeButton.classList.remove('is-speaking');
      activeButton = null;
    }
    updateBanner(false);
  }

  function speakWithBrowserFallback(text, triggerBtn, requestId) {
    if (!('speechSynthesis' in window)) {
      if (requestId === speechRequestId) stopSpeech();
      return;
    }

    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = 'zh-TW';
    utterance.rate = 0.88;
    utterance.pitch = 1.0;

    const voices = window.speechSynthesis.getVoices();
    const zhTwVoice = voices.find((v) => v.lang && v.lang.toLowerCase().includes('zh-tw'))
      || voices.find((v) => v.lang && v.lang.toLowerCase().startsWith('zh'));
    if (zhTwVoice) {
      utterance.voice = zhTwVoice;
    }

    utterance.onend = () => {
      if (requestId === speechRequestId) stopSpeech();
    };
    utterance.onerror = () => {
      if (requestId === speechRequestId) stopSpeech();
    };

    window.speechSynthesis.speak(utterance);
  }

  async function speakText(text, triggerBtn) {
    // If clicking the same active button, toggle stop
    if (activeButton && activeButton === triggerBtn) {
      stopSpeech();
      return;
    }

    stopSpeech();
    const myRequestId = speechRequestId;

    activeButton = triggerBtn || null;
    if (activeButton) {
      activeButton.classList.add('is-speaking');
    }
    updateBanner(true, `語音載入中… ${text}`);

    try {
      const ttsUrl = `/api/tts?text=${encodeURIComponent(text)}`;
      const res = await fetch(ttsUrl);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);

      const blob = await res.blob();
      if (myRequestId !== speechRequestId) return;

      const audioUrl = URL.createObjectURL(blob);
      const audio = new Audio(audioUrl);
      currentAudio = audio;

      updateBanner(true, text);

      audio.onended = () => {
        URL.revokeObjectURL(audioUrl);
        if (myRequestId === speechRequestId) stopSpeech();
      };
      audio.onerror = () => {
        URL.revokeObjectURL(audioUrl);
        if (myRequestId === speechRequestId) {
          speakWithBrowserFallback(text, triggerBtn, myRequestId);
        }
      };

      await audio.play();
    } catch (err) {
      console.warn('Edge-TTS API 暫時無法使用，改用瀏覽器內建語音：', err);
      if (myRequestId !== speechRequestId) return;
      updateBanner(true, text);
      speakWithBrowserFallback(text, triggerBtn, myRequestId);
    }
  }

  function buildMedSpeech(periodLabel, med) {
    const timing = TIMING_TEXT[resolvedTiming(med)] || '依醫囑';
    const usage = USAGE_TEXT[med.usage] || '使用';
    return `${periodLabel}，${med.name}，${doseSpeech(med)}，${timing}${usage}。`;
  }

  function doseSpeech(med) {
    const quantity = normalizedDose(med.quantity);
    if (quantity === null) return '數量尚未辨識';
    return `數量 ${quantity}${med.unit && !String(med.quantity).includes('適量') ? ` ${med.unit}` : ''}`;
  }

  function buildPeriodSpeech(schedule) {
    const count = schedule.medications.length;
    const parts = schedule.medications.map((med, idx) => {
      const timing = TIMING_TEXT[resolvedTiming(med)] || '依醫囑';
      const usage = USAGE_TEXT[med.usage] || '使用';
      return `第${idx + 1}種，${med.name}，${doseSpeech(med)}，${timing}${usage}`;
    });
    return `${schedule.periodLabel}用藥，共有${count}種藥物。${parts.join('。')}。`;
  }

  // ==================== Canvas Drawing Helpers ====================
  function roundRect(ctx, x, y, w, h, r) {
    const radius = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + w, y, x + w, y + h, radius);
    ctx.arcTo(x + w, y + h, x, y + h, radius);
    ctx.arcTo(x, y + h, x, y, radius);
    ctx.arcTo(x, y, x + w, y, radius);
    ctx.closePath();
  }

  function drawPeriodIcon(ctx, cx, cy, r, period) {
    // White circle backdrop
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.fillStyle = '#FFFFFF';
    ctx.fill();
    ctx.restore();

    ctx.save();
    if (period === 'morning') {
      // Sunrise
      ctx.fillStyle = '#F28B30';
      ctx.beginPath();
      ctx.arc(cx, cy + 5, r * 0.42, Math.PI, 0);
      ctx.fill();
      // Rays
      ctx.strokeStyle = '#F28B30';
      ctx.lineWidth = 2.6;
      ctx.lineCap = 'round';
      for (let i = 0; i <= 4; i++) {
        const angle = Math.PI + (Math.PI * i) / 4;
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(angle) * (r * 0.56), cy + 5 + Math.sin(angle) * (r * 0.56));
        ctx.lineTo(cx + Math.cos(angle) * (r * 0.74), cy + 5 + Math.sin(angle) * (r * 0.74));
        ctx.stroke();
      }
      // Horizon line
      ctx.strokeStyle = '#9D8EC4';
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(cx - r * 0.68, cy + 8);
      ctx.lineTo(cx + r * 0.68, cy + 8);
      ctx.stroke();
    } else if (period === 'noon') {
      // Full bright sun
      ctx.fillStyle = '#F2C12E';
      ctx.beginPath();
      ctx.arc(cx, cy, r * 0.42, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#F2C12E';
      ctx.lineWidth = 2.6;
      ctx.lineCap = 'round';
      for (let i = 0; i < 10; i++) {
        const angle = (Math.PI * 2 * i) / 10;
        ctx.beginPath();
        ctx.moveTo(cx + Math.cos(angle) * (r * 0.54), cy + Math.sin(angle) * (r * 0.54));
        ctx.lineTo(cx + Math.cos(angle) * (r * 0.74), cy + Math.sin(angle) * (r * 0.74));
        ctx.stroke();
      }
    } else if (period === 'evening') {
      // Sunset
      ctx.fillStyle = '#E07A5F';
      ctx.beginPath();
      ctx.arc(cx, cy + 4, r * 0.42, Math.PI, 0);
      ctx.fill();
      ctx.strokeStyle = '#5E7C94';
      ctx.lineWidth = 3;
      ctx.lineCap = 'round';
      ctx.beginPath();
      ctx.moveTo(cx - r * 0.68, cy + 7);
      ctx.lineTo(cx + r * 0.68, cy + 7);
      ctx.stroke();
    } else if (period === 'bedtime') {
      // Bedtime crescent moon
      ctx.fillStyle = '#5E6B9E';
      ctx.beginPath();
      ctx.arc(cx + 2, cy, r * 0.48, 0.25 * Math.PI, 1.85 * Math.PI);
      ctx.arc(cx + 11, cy - 3, r * 0.38, 1.75 * Math.PI, 0.35 * Math.PI, true);
      ctx.closePath();
      ctx.fill();
    } else {
      ctx.fillStyle = '#A35443';
      ctx.font = '700 23px "Noto Sans TC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('?', cx, cy + 1);
    }
    ctx.restore();
  }

  function drawSpeakerIcon(ctx, cx, cy, scale = 1) {
    ctx.save();
    ctx.translate(cx, cy);
    ctx.scale(scale, scale);
    ctx.fillStyle = '#3B8FA9';
    ctx.strokeStyle = '#3B8FA9';

    // Speaker body
    ctx.beginPath();
    ctx.moveTo(-12, -5);
    ctx.lineTo(-6, -5);
    ctx.lineTo(2, -12);
    ctx.lineTo(2, 12);
    ctx.lineTo(-6, 5);
    ctx.lineTo(-12, 5);
    ctx.closePath();
    ctx.fill();

    // Sound waves
    ctx.lineWidth = 2.2;
    ctx.lineCap = 'round';
    ctx.beginPath();
    ctx.arc(4, 0, 6, -0.35 * Math.PI, 0.35 * Math.PI);
    ctx.stroke();
    ctx.beginPath();
    ctx.arc(4, 0, 11, -0.38 * Math.PI, 0.38 * Math.PI);
    ctx.stroke();
    ctx.restore();
  }

  function drawMedicationTile(ctx, x, y, size, form) {
    ctx.save();
    roundRect(ctx, x, y, size, size, 10);
    ctx.fillStyle = '#EAF1EC';
    ctx.fill();

    if (medicationPhotoAtlasReady && PHOTO_CROPS[form]) {
      const crop = PHOTO_CROPS[form];
      const inset = 3;
      const scale = Math.min((size - inset * 2) / crop.width, (size - inset * 2) / crop.height);
      const drawWidth = crop.width * scale;
      const drawHeight = crop.height * scale;
      ctx.drawImage(
        medicationPhotoAtlas,
        crop.x, crop.y, crop.width, crop.height,
        x + (size - drawWidth) / 2, y + (size - drawHeight) / 2, drawWidth, drawHeight
      );
      ctx.restore();
      return;
    }

    const cx = x + size / 2;
    const cy = y + size / 2;

    if (form === 'unknown') {
      ctx.beginPath();
      ctx.arc(cx, cy, Math.min(size * 0.31, 17), 0, Math.PI * 2);
      ctx.fillStyle = '#3E95AE';
      ctx.fill();
      ctx.fillStyle = '#FFFFFF';
      ctx.font = '700 18px "Noto Sans TC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('?', cx, cy);
      ctx.restore();
      return;
    }

    if (form === 'oval_tablet') {
      roundRect(ctx, cx - 20, cy - 10, 40, 20, 10);
      ctx.fillStyle = '#F7F9FA';
      ctx.fill();
      ctx.strokeStyle = '#D1DCE0';
      ctx.lineWidth = 1.5;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(cx, cy - 8);
      ctx.lineTo(cx, cy + 8);
      ctx.stroke();
    } else if (form === 'capsule') {
      // Left half
      ctx.save();
      roundRect(ctx, cx - 20, cy - 9, 40, 18, 9);
      ctx.clip();
      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(cx - 20, cy - 9, 20, 18);
      ctx.fillStyle = '#D9C5F4';
      ctx.fillRect(cx, cy - 9, 20, 18);
      ctx.restore();
      roundRect(ctx, cx - 20, cy - 9, 40, 18, 9);
      ctx.strokeStyle = '#C9D6DB';
      ctx.lineWidth = 1.2;
      ctx.stroke();
    } else if (form === 'round_tablet') {
      ctx.beginPath();
      ctx.arc(cx, cy, 17, 0, Math.PI * 2);
      ctx.fillStyle = '#FFFDF7';
      ctx.fill();
      ctx.strokeStyle = '#D5D8DC';
      ctx.lineWidth = 1.5;
      ctx.stroke();
      ctx.beginPath();
      ctx.moveTo(cx, cy - 15);
      ctx.lineTo(cx, cy + 15);
      ctx.stroke();
    } else if (form === 'eye_drop') {
      // Dropper bottle
      ctx.fillStyle = '#FFFFFF';
      roundRect(ctx, cx - 10, cy - 6, 20, 22, 5);
      ctx.fill();
      ctx.fillStyle = '#D4EFF7';
      ctx.fillRect(cx - 8, cy, 16, 10);
      ctx.fillStyle = '#E5EFF2';
      roundRect(ctx, cx - 5, cy - 16, 10, 11, 3);
      ctx.fill();
    } else {
      // Ointment tube
      ctx.fillStyle = '#F2F6F7';
      roundRect(ctx, cx - 20, cy - 7, 32, 14, 4);
      ctx.fill();
      ctx.fillStyle = '#B5D96B';
      ctx.fillRect(cx - 14, cy - 5, 16, 10);
      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(cx + 12, cy - 4, 7, 8);
    }

    ctx.restore();
  }

  function drawMiniPill(ctx, x, y, angle = -0.7, scale = 1) {
    ctx.save();
    ctx.translate(x, y);
    ctx.rotate(angle);
    ctx.scale(scale, scale);
    // Keep the silhouette clearly capsule-shaped instead of a pointed tablet.
    roundRect(ctx, -12, -7, 24, 14, 7);
    ctx.fillStyle = '#F59E42';
    ctx.fill();
    ctx.save();
    roundRect(ctx, -12, -7, 24, 14, 7);
    ctx.clip();
    ctx.fillStyle = '#FFFFFF';
    ctx.fillRect(0, -7, 12, 14);
    ctx.restore();
    ctx.strokeStyle = '#E17F31';
    ctx.lineWidth = 1.25;
    ctx.beginPath();
    ctx.moveTo(0, -6);
    ctx.lineTo(0, 6);
    ctx.stroke();
    ctx.strokeStyle = '#173E4A';
    ctx.lineWidth = 1.25;
    roundRect(ctx, -12, -7, 24, 14, 7);
    ctx.stroke();
    ctx.restore();
  }

  function drawMiniBowl(ctx, x, y) {
    ctx.save();
    ctx.translate(x, y);
    // Bowl body
    ctx.beginPath();
    ctx.moveTo(-10, -2);
    ctx.lineTo(10, -2);
    ctx.quadraticCurveTo(7, 8, 0, 9);
    ctx.quadraticCurveTo(-7, 8, -10, -2);
    ctx.closePath();
    ctx.fillStyle = '#F4A640';
    ctx.fill();
    ctx.strokeStyle = '#173E4A';
    ctx.lineWidth = 1.25;
    ctx.stroke();
    // Rice surface and a few grains make it read as a meal bowl at small size.
    ctx.beginPath();
    ctx.ellipse(0, -2, 9.5, 4, 0, 0, Math.PI * 2);
    ctx.fillStyle = '#FFF9EC';
    ctx.fill();
    ctx.strokeStyle = '#173E4A';
    ctx.lineWidth = 1.1;
    ctx.stroke();
    ctx.fillStyle = '#E8C994';
    [[-4, -2], [0, -3], [4, -1], [-1, 0]].forEach(([riceX, riceY]) => {
      ctx.beginPath();
      ctx.ellipse(riceX, riceY, 1.2, 0.65, -0.25, 0, Math.PI * 2);
      ctx.fill();
    });
    ctx.restore();
  }

  function drawArrow(ctx, x1, y1, x2, y2, color = '#1E3C47', lineWidth = 2.5, headLength = 5, headWidth = headLength * 0.5) {
    const dx = x2 - x1;
    const dy = y2 - y1;
    const length = Math.hypot(dx, dy);
    if (!length) return;
    const unitX = dx / length;
    const unitY = dy / length;
    const perpendicularX = -unitY;
    const perpendicularY = unitX;
    const baseX = x2 - headLength * unitX;
    const baseY = y2 - headLength * unitY;
    const shaftHalfWidth = lineWidth / 2;
    ctx.save();
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(x1 + perpendicularX * shaftHalfWidth, y1 + perpendicularY * shaftHalfWidth);
    ctx.lineTo(baseX + perpendicularX * shaftHalfWidth, baseY + perpendicularY * shaftHalfWidth);
    ctx.lineTo(baseX + perpendicularX * headWidth, baseY + perpendicularY * headWidth);
    ctx.lineTo(x2, y2);
    ctx.lineTo(baseX - perpendicularX * headWidth, baseY - perpendicularY * headWidth);
    ctx.lineTo(baseX - perpendicularX * shaftHalfWidth, baseY - perpendicularY * shaftHalfWidth);
    ctx.lineTo(x1 - perpendicularX * shaftHalfWidth, y1 - perpendicularY * shaftHalfWidth);
    ctx.closePath();
    ctx.fill();
    ctx.restore();
  }

  function drawTimingBadge(ctx, cx, cy, r, timing) {
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.fillStyle = '#3B90AB';
    ctx.fill();

    if (timing === 'before_meal') {
      ctx.save();
      ctx.translate(cx, cy);
      ctx.scale(Math.min(1, r / 27) * 0.98, Math.min(1, r / 27) * 0.98);
      // Poster layout: pill at upper left, then arrow, then meal at lower right.
      ctx.strokeStyle = '#173E4A';
      ctx.lineWidth = 1.7;
      ctx.beginPath();
      ctx.moveTo(17, -19);
      ctx.lineTo(-18, 18);
      ctx.stroke();
      drawMiniPill(ctx, -10, -11, -0.78, 0.9);
      drawMiniBowl(ctx, 13, 13);
      drawArrow(ctx, -4, -4, 6, 6, '#F18432', 3.8, 7.5, 6.5);
      ctx.restore();
    } else if (timing === 'after_meal') {
      ctx.save();
      ctx.translate(cx, cy);
      ctx.scale(Math.min(1, r / 27) * 0.98, Math.min(1, r / 27) * 0.98);
      // Same diagonal composition, reversed so the arrow leads from meal to pill.
      ctx.strokeStyle = '#173E4A';
      ctx.lineWidth = 1.7;
      ctx.beginPath();
      ctx.moveTo(17, -19);
      ctx.lineTo(-18, 18);
      ctx.stroke();
      drawMiniBowl(ctx, -11, -11);
      drawMiniPill(ctx, 12, 13, -0.78, 0.9);
      drawArrow(ctx, -4, -4, 6, 6, '#F18432', 3.8, 7.5, 6.5);
      ctx.restore();
    } else if (timing === 'bedtime') {
      ctx.fillStyle = '#FFF3B0';
      ctx.beginPath();
      ctx.arc(cx - 8, cy, 9, 0.25 * Math.PI, 1.85 * Math.PI);
      ctx.arc(cx - 4, cy - 3, 8, 1.75 * Math.PI, 0.35 * Math.PI, true);
      ctx.closePath();
      ctx.fill();
    } else if (timing === 'anytime') {
      ctx.strokeStyle = '#FFFFFF';
      ctx.lineWidth = 4.5;
      ctx.lineCap = 'round';
      ctx.beginPath();
      ctx.moveTo(cx - 8, cy - 8);
      ctx.lineTo(cx + 8, cy + 8);
      ctx.moveTo(cx + 8, cy - 8);
      ctx.lineTo(cx - 8, cy + 8);
      ctx.stroke();
    } else if (timing === 'as_needed') {
      ctx.fillStyle = '#FFFFFF';
      ctx.font = '700 9px "Noto Sans TC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('需要時', cx, cy);
    } else {
      ctx.fillStyle = '#FFFFFF';
      ctx.font = '700 9px "Noto Sans TC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('依藥袋', cx, cy);
    }

    if (timing === 'bedtime') {
      ctx.fillStyle = '#FFFFFF';
      ctx.font = '700 9px "Noto Sans TC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('睡前', cx + 8, cy);
    }
    ctx.restore();
  }

  function drawUsageBadge(ctx, cx, cy, r, usage) {
    ctx.save();
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.fillStyle = '#3B90AB';
    ctx.fill();
    ctx.clip();

    if (usage === 'oral') {
      // Front-facing person: the pill and arrow line up with the centered mouth.
      ctx.fillStyle = '#5D6E75';
      ctx.beginPath();
      ctx.moveTo(cx - 14, cy + 25);
      ctx.quadraticCurveTo(cx - 14, cy + 12, cx - 6, cy + 10);
      ctx.lineTo(cx - 2, cy + 6);
      ctx.lineTo(cx + 5, cy + 6);
      ctx.lineTo(cx + 9, cy + 10);
      ctx.quadraticCurveTo(cx + 15, cy + 12, cx + 15, cy + 25);
      ctx.closePath();
      ctx.fill();

      ctx.fillStyle = '#F7C6A3';
      ctx.strokeStyle = '#173E4A';
      ctx.lineWidth = 1.3;
      ctx.beginPath();
      ctx.ellipse(cx + 1, cy - 5, 11, 12, 0, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();

      // Front-facing features are centered on the head so the mouth reads clearly.
      ctx.fillStyle = '#26343A';
      ctx.beginPath();
      ctx.arc(cx - 3, cy - 9, 1.35, 0, Math.PI * 2);
      ctx.arc(cx + 5, cy - 9, 1.35, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = '#D99670';
      ctx.beginPath();
      ctx.ellipse(cx + 1, cy - 2, 1.4, 2.1, 0, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = '#762C34';
      ctx.beginPath();
      ctx.ellipse(cx + 1, cy + 3, 3, 3.8, 0, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = '#FFFFFF';
      ctx.fillRect(cx - 1.2, cy + 1, 4.4, 1.2);

      drawMiniPill(ctx, cx - 18, cy + 3, 0, 0.65);
      drawArrow(ctx, cx - 9, cy + 3, cx - 2.5, cy + 3, '#F18432', 1.8, 3.5, 2);
    } else if (usage === 'eye') {
      // Eye outline
      ctx.strokeStyle = '#1C2B30';
      ctx.fillStyle = '#FFFFFF';
      ctx.lineWidth = 2.2;
      ctx.beginPath();
      ctx.moveTo(cx - 15, cy + 1);
      ctx.quadraticCurveTo(cx, cy - 11, cx + 15, cy + 1);
      ctx.quadraticCurveTo(cx, cy + 12, cx - 15, cy + 1);
      ctx.fill();
      ctx.stroke();
      // Pupil
      ctx.fillStyle = '#1C2B30';
      ctx.beginPath();
      ctx.arc(cx, cy + 1, 4.5, 0, Math.PI * 2);
      ctx.fill();
      // Droplet
      ctx.fillStyle = '#A8E6FA';
      ctx.beginPath();
      ctx.moveTo(cx + 8, cy - 13);
      ctx.quadraticCurveTo(cx + 13, cy - 5, cx + 8, cy - 4);
      ctx.quadraticCurveTo(cx + 3, cy - 5, cx + 8, cy - 13);
      ctx.fill();
    } else if (usage === 'ear') {
      // Ear contour
      ctx.strokeStyle = '#1C2B30';
      ctx.lineWidth = 2.6;
      ctx.lineCap = 'round';
      ctx.beginPath();
      ctx.arc(cx - 1, cy - 2, 10, -0.75 * Math.PI, 0.55 * Math.PI);
      ctx.quadraticCurveTo(cx - 2, cy + 14, cx - 8, cy + 8);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(cx - 1, cy - 1, 5, -0.6 * Math.PI, 0.45 * Math.PI);
      ctx.stroke();
    } else if (usage === 'topical') {
      // One connected hand and forearm silhouette, with the ointment tube above it.
      ctx.save();
      ctx.translate(0, 7);
      ctx.fillStyle = '#F7C6A3';
      ctx.strokeStyle = '#173E4A';
      ctx.lineWidth = 1.55;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      ctx.moveTo(cx + 21, cy + 7);
      ctx.lineTo(cx + 10, cy + 7);
      ctx.quadraticCurveTo(cx + 6, cy + 7, cx + 3, cy + 4);
      ctx.lineTo(cx - 15, cy + 4);
      ctx.quadraticCurveTo(cx - 19, cy + 4, cx - 19, cy + 1);
      ctx.quadraticCurveTo(cx - 19, cy - 2, cx - 15, cy - 2);
      ctx.lineTo(cx - 5, cy - 2);
      ctx.quadraticCurveTo(cx - 8, cy - 5, cx - 12, cy - 5);
      ctx.lineTo(cx - 18, cy - 5);
      ctx.quadraticCurveTo(cx - 21, cy - 5, cx - 21, cy - 8);
      ctx.quadraticCurveTo(cx - 21, cy - 11, cx - 18, cy - 11);
      ctx.lineTo(cx - 3, cy - 11);
      ctx.quadraticCurveTo(cx + 4, cy - 15, cx + 9, cy - 8);
      ctx.lineTo(cx + 13, cy - 2);
      ctx.lineTo(cx + 21, cy - 2);
      ctx.closePath();
      ctx.fill();
      ctx.stroke();

      // Finger creases keep the fingers readable without breaking the silhouette.
      ctx.strokeStyle = '#C77F65';
      ctx.lineWidth = 1;
      ctx.lineCap = 'round';
      ctx.beginPath();
      ctx.moveTo(cx - 15, cy + 1);
      ctx.lineTo(cx - 5, cy + 1);
      ctx.moveTo(cx - 16, cy - 4);
      ctx.lineTo(cx - 7, cy - 4);
      ctx.stroke();
      ctx.restore();

      // Angled tube points down toward the palm, as in the supplied reference.
      ctx.save();
      ctx.translate(cx + 3, cy - 9);
      ctx.rotate(0.27);
      ctx.beginPath();
      ctx.moveTo(-6, -15);
      ctx.lineTo(6, -15);
      ctx.lineTo(5.5, 2);
      ctx.lineTo(2.5, 7);
      ctx.lineTo(-2.5, 7);
      ctx.lineTo(-5.5, 2);
      ctx.closePath();
      ctx.fillStyle = '#EAF3F5';
      ctx.fill();
      ctx.strokeStyle = '#173E4A';
      ctx.lineWidth = 1.5;
      ctx.stroke();
      ctx.fillStyle = '#4BC2D7';
      ctx.fillRect(-5, -4, 10, 5);
      ctx.strokeStyle = '#173E4A';
      ctx.lineWidth = 1.1;
      ctx.beginPath();
      ctx.moveTo(-2.5, 7);
      ctx.lineTo(-2, 10);
      ctx.lineTo(2, 10);
      ctx.lineTo(2.5, 7);
      ctx.closePath();
      ctx.fillStyle = '#FFFFFF';
      ctx.fill();
      ctx.stroke();
      ctx.restore();

      // Cream rests directly on the lowered, flatter palm under the tube tip.
      ctx.fillStyle = '#FFF7E9';
      ctx.beginPath();
      ctx.ellipse(cx + 2, cy + 3.5, 3.5, 2.2, -0.15, 0, Math.PI * 2);
      ctx.fill();
    } else {
      ctx.fillStyle = '#173E4A';
      ctx.font = '700 9px "Noto Sans TC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('依藥袋', cx, cy);
    }

    ctx.restore();
  }

  /**
   * 核心渲染函式：把單一時段藥單繪製到 Canvas 上，並回傳喇叭按鈕座標（百分比）
   */
  function renderScheduleToCanvas(canvas, schedule, options = {}) {
    const { isThumbnail = false } = options;
    const meds = isThumbnail ? schedule.medications.slice(0, 3) : schedule.medications;

    const logicalWidth = 380;
    const headerHeight = 132;
    const rowHeight = 68;
    const bottomPadding = 16;
    const logicalHeight = headerHeight + meds.length * rowHeight + bottomPadding;

    const dpr = Math.max(window.devicePixelRatio || 1, 2);
    canvas.width = logicalWidth * dpr;
    canvas.height = logicalHeight * dpr;

    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);

    // 1. Warm Cream Background
    ctx.fillStyle = '#FFF3D6';
    ctx.fillRect(0, 0, logicalWidth, logicalHeight);

    // 2. Period Header Strip
    roundRect(ctx, 56, 26, 304, 38, 19);
    ctx.fillStyle = '#D6F0F8';
    ctx.fill();

    // Time-of-day Icon
    drawPeriodIcon(ctx, 48, 45, 28, schedule.period);

    // Period Title Text
    ctx.fillStyle = '#2B3A3F';
    ctx.font = '700 24px "Noto Sans TC", sans-serif';
    ctx.textBaseline = 'middle';
    ctx.textAlign = 'left';
    ctx.fillText(schedule.periodLabel, 88, 46, 220);

    // Period Speaker Coordinates
    const headerSpeakerPos = { x: 334, y: 45 };
    if (isThumbnail) {
      drawSpeakerIcon(ctx, headerSpeakerPos.x, headerSpeakerPos.y, 0.9);
    }

    // 3. Column Header Pills (數量 / 時間 / 用法)
    const pills = [
      { label: '數量', x: 102, w: 54 },
      { label: '時間', x: 168, w: 56 },
      { label: '用法', x: 236, w: 56 }
    ];
    pills.forEach((pill) => {
      roundRect(ctx, pill.x, 82, pill.w, 36, 12);
      ctx.fillStyle = '#6CC4DF';
      ctx.fill();
      ctx.fillStyle = '#1E3C47';
      ctx.font = '700 14px "Noto Sans TC", sans-serif';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(pill.label, pill.x + pill.w / 2, 100);
    });

    // 4. Medication Rows
    const speakerAnchors = [
      {
        type: 'period',
        xPct: (headerSpeakerPos.x / logicalWidth) * 100,
        yPct: (headerSpeakerPos.y / logicalHeight) * 100,
        speechText: buildPeriodSpeech(schedule),
        ariaLabel: `朗讀${schedule.periodLabel}全部用藥說明`
      }
    ];

    meds.forEach((med, index) => {
      const rowTop = headerHeight + index * rowHeight;
      const rowCy = rowTop + 28;

      // Subtle row separator
      if (index > 0) {
        ctx.strokeStyle = 'rgba(210, 188, 142, 0.35)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(20, rowTop - 5);
        ctx.lineTo(logicalWidth - 20, rowTop - 5);
        ctx.stroke();
      }

      // Med Illustration Tile
      drawMedicationTile(ctx, 24, rowTop + 2, 52, med.form);

      // Quantity
      ctx.fillStyle = '#3AA3C7';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      const quantity = normalizedDose(med.quantity);
      if (quantity === null) {
        ctx.font = '700 23px "Plus Jakarta Sans", "Noto Sans TC", sans-serif';
        ctx.fillText('×?', 128, rowCy);
      } else {
        ctx.font = '700 24px "Plus Jakarta Sans", "Noto Sans TC", sans-serif';
        ctx.fillText(`×${quantity}`, 128, rowCy);
      }

      // Timing Pictogram
      drawTimingBadge(ctx, 196, rowCy, 27, resolvedTiming(med));

      // Usage Pictogram
      drawUsageBadge(ctx, 264, rowCy, 27, med.usage);

      // Row Speaker Position
      const rowSpeakerX = 334;
      if (isThumbnail) {
        drawSpeakerIcon(ctx, rowSpeakerX, rowCy, 0.95);
      } else {
        speakerAnchors.push({
          type: 'medication',
          xPct: (rowSpeakerX / logicalWidth) * 100,
          yPct: (rowCy / logicalHeight) * 100,
          speechText: buildMedSpeech(schedule.periodLabel, med),
          ariaLabel: `朗讀${med.name}用藥說明`
        });
      }
    });

    return speakerAnchors;
  }

  /**
   * 建立包含 Canvas + 可點擊 TTS 喇叭覆蓋層的完整圖卡元件（用於第 3 頁藥單詳情）
   */
  function createInteractiveScheduleCard(schedule) {
    const container = document.createElement('div');
    container.className = 'schedule-canvas-container';

    const canvas = document.createElement('canvas');
    container.appendChild(canvas);

    const refreshCanvas = () => renderScheduleToCanvas(canvas, schedule, { isThumbnail: false });
    canvasRefreshers.set(canvas, refreshCanvas);
    const anchors = refreshCanvas();

    anchors.forEach((anchor) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'canvas-speaker-btn';
      btn.style.left = `${anchor.xPct}%`;
      btn.style.top = `${anchor.yPct}%`;
      btn.style.width = anchor.type === 'period' ? '40px' : '46px';
      btn.style.height = anchor.type === 'period' ? '40px' : '46px';
      btn.setAttribute('aria-label', anchor.ariaLabel);
      btn.title = anchor.ariaLabel;
      btn.innerHTML = `<span class="material-symbols-rounded">volume_up</span>`;

      btn.addEventListener('click', () => {
        speakText(anchor.speechText, btn);
      });

      container.appendChild(btn);
    });

    return container;
  }

  /**
   * 建立縮圖 Canvas（用於第 2 頁「我的藥單」預覽）
   */
  function createThumbnailCanvas(prescription) {
    const canvas = document.createElement('canvas');
    const firstSchedule = prescription.schedules[0];
    if (firstSchedule) {
      const refreshCanvas = () => renderScheduleToCanvas(canvas, firstSchedule, { isThumbnail: true });
      canvasRefreshers.set(canvas, refreshCanvas);
      refreshCanvas();
    }
    return canvas;
  }

  return {
    createInteractiveScheduleCard,
    createThumbnailCanvas,
    stopSpeech
  };
})();

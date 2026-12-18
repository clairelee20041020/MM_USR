/**
 * 用藥小幫手 — 前端互動主程式
 */

(() => {
  const Data = window.MedHelperData;
  const CanvasCard = window.MedCanvasCard;

  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  // ==================== App State ====================
  const state = {
    currentPage: 'home',
    selectedPrescriptionId: null,
    selectedUploadFile: null,
    selectedUploadUrl: null,
    allergiesData: deepClone(Data.getAllergies()),
    familyData: deepClone(Data.getFamilyHistory()),
    medReminders: deepClone(Data.getMedReminders()),
    followups: deepClone(Data.getFollowups()),
    calendarYear: new Date().getFullYear(),
    calendarMonth: new Date().getMonth(), // 0-indexed
    selectedCalendarDate: null,
    medicationHistory: [],
    medicationHistoryDate: null,
    medicationHistoryYear: new Date().getFullYear(),
    medicationHistoryMonth: new Date().getMonth(),
    suppressDayClickUntil: 0
  };

  // ==================== Toast / Snackbar ====================
  let snackbarTimer = null;
  function showSnackbar(message) {
    const el = document.getElementById('snackbar');
    if (!el) return;
    el.textContent = message;
    el.classList.add('show');
    clearTimeout(snackbarTimer);
    snackbarTimer = setTimeout(() => {
      el.classList.remove('show');
    }, 2800);
  }

  // ==================== SPA Navigation ====================
  function navigateTo(pageName, params = {}) {
    CanvasCard.stopSpeech();

    state.currentPage = pageName;
    if (params.prescriptionId) {
      state.selectedPrescriptionId = params.prescriptionId;
    }

    document.querySelectorAll('.page-view').forEach((view) => {
      view.classList.toggle('active', view.dataset.page === pageName);
    });

    // Update Top App Bar label
    const navLabel = document.getElementById('navBackLabel');
    const navIcon = document.getElementById('navBackIcon');
    if (pageName === 'prescription-detail') {
      navLabel.textContent = '我的藥單';
      navIcon.textContent = 'menu_book';
    } else {
      navLabel.textContent = '首頁';
      navIcon.textContent = 'menu_book';
    }

    // Page-specific renders (永遠重新從已儲存的資料載入，確保未按下「儲存」的修改不會殘留)
    if (pageName === 'prescriptions') {
      renderPrescriptionsGrid();
    } else if (pageName === 'prescription-detail') {
      renderPrescriptionDetail(state.selectedPrescriptionId);
    } else if (pageName === 'allergies') {
      state.allergiesData = deepClone(Data.getAllergies());
      renderAllergiesForm();
    } else if (pageName === 'family-history') {
      state.familyData = deepClone(Data.getFamilyHistory());
      renderFamilyHistoryForm();
    } else if (pageName === 'med-reminders') {
      state.medReminders = deepClone(Data.getMedReminders());
      renderMedRemindersPage();
    } else if (pageName === 'medication-history') {
      renderMedicationHistory();
    } else if (pageName === 'followup') {
      const now = new Date();
      state.followups = deepClone(Data.getFollowups());
      state.calendarYear = now.getFullYear();
      state.calendarMonth = now.getMonth();
      state.selectedCalendarDate = null;
      populateFollowupPrescriptionOptions();
      resetFollowupDateWheels(now);
      setFollowupFormOpen(false);
      renderCalendar();
    }

    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function initNavigation() {
    document.getElementById('navBackBtn').addEventListener('click', () => {
      if (state.currentPage === 'prescription-detail') {
        navigateTo('prescriptions');
      } else if (state.currentPage !== 'home') {
        navigateTo('home');
      } else {
        window.scrollTo({ top: 0, behavior: 'smooth' });
      }
    });

    document.querySelectorAll('[data-navigate]').forEach((btn) => {
      btn.addEventListener('click', () => {
        navigateTo(btn.dataset.navigate);
      });
    });

    // TTS stop buttons
    document.getElementById('ttsBannerStopBtn').addEventListener('click', () => {
      CanvasCard.stopSpeech();
    });
    document.getElementById('stopAllSpeechBtn').addEventListener('click', () => {
      CanvasCard.stopSpeech();
    });
  }

  // ==================== Page 1: 藥袋 OCR 與自動生成藥單 ====================
  /**
   * 保留 2600px 高解析度（確保點陣小字辨識不降準度），僅將過大的 4000x3000 原圖轉為 JPEG 瘦身檔案大小。
   */
  async function compressImageForOCR(file, maxSide = 2600) {
    return new Promise((resolve) => {
      const img = new Image();
      const url = URL.createObjectURL(file);
      img.onload = () => {
        URL.revokeObjectURL(url);
        let { width, height } = img;
        const longest = Math.max(width, height);
        if (longest > maxSide) {
          const scale = maxSide / longest;
          width = Math.round(width * scale);
          height = Math.round(height * scale);
        }
        const canvas = document.createElement('canvas');
        canvas.width = width;
        canvas.height = height;
        const ctx = canvas.getContext('2d');
        ctx.drawImage(img, 0, 0, width, height);
        canvas.toBlob(
          (blob) => resolve(blob ? new File([blob], 'prescription.jpg', { type: 'image/jpeg' }) : file),
          'image/jpeg',
          0.90
        );
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        resolve(file);
      };
      img.src = url;
    });
  }

  async function uploadPrescriptionToOCR(file) {
    const compressedFile = await compressImageForOCR(file, 2600);
    const formData = new FormData();
    formData.append('image', compressedFile);

    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 75000);

    try {
      const response = await fetch('/api/ocr', {
        method: 'POST',
        body: formData,
        signal: controller.signal
      });
      const contentType = response.headers.get('content-type') || '';
      if (!contentType.includes('application/json')) {
        throw new Error('後端暫時未回應 JSON（可能正在喚醒中），請等 15 秒後再試一次。');
      }
      const result = await response.json();
      if (!response.ok) throw new Error(result.error || `OCR 服務回應 ${response.status}`);

      const parsed = result.prescription || {};
      const medications = Array.isArray(parsed.medications) ? parsed.medications : [];
      if (!medications.length) {
        showSnackbar('目前無法可靠辨識藥名與用法；請重新拍攝，或先由藥師協助確認。');
        return;
      }

      const periodLabels = {
        morning: '早上', noon: '中午', evening: '晚上', bedtime: '睡前', pending: '時段待辨識'
      };
      const periodOrder = ['morning', 'noon', 'evening', 'bedtime', 'pending'];
      const schedules = periodOrder.map((period) => ({
        period,
        periodLabel: periodLabels[period],
        medications: medications.filter((med) => (periodLabels[med.period] ? med.period : 'pending') === period).map((med) => ({
          name: med.name || '藥名待辨識',
          form: med.form || 'unknown',
          quantity: med.quantity === '適量' ? 1 : (Number(med.quantity) > 0 ? Number(med.quantity) : null),
          unit: med.unit || '',
          timing: med.timing || 'as_prescribed',
          usage: med.usage || 'as_prescribed'
        }))
      })).filter((schedule) => schedule.medications.length);

      const prescription = {
        id: `rx-upload-${Date.now()}`,
        title: parsed.title || '新藥單',
        hospital: parsed.hospital || '',
        schedules,
        ocrWarnings: Array.isArray(result.warnings) ? result.warnings : []
      };
      Data.addPrescription(prescription);
      state.selectedPrescriptionId = prescription.id;
      navigateTo('prescription-detail', { prescriptionId: prescription.id });
    } catch (error) {
      console.warn('藥袋 OCR 暫時無法使用：', error);
      let message = error.message;
      if (error.name === 'AbortError') {
        message = '辨識逾時（免費雲端伺服器忙碌或照片較複雜），建議稍候重試或直接傳到 LINE 聊天室辨識。';
      } else if (error instanceof TypeError) {
        message = '無法連到 OCR 後端，請確認網路連線後再試。';
      }
      showSnackbar(`辨識失敗：${message}`);
    } finally {
      clearTimeout(timeoutId);
    }
  }

  function initUploadCard() {
    const uploadCard = document.getElementById('uploadCard');
    const fileInput = document.getElementById('prescriptionFileInput');
    const emptyState = document.getElementById('uploadEmptyState');
    const previewState = document.getElementById('uploadPreviewState');
    const previewImg = document.getElementById('uploadPreviewImg');
    const fileNameEl = document.getElementById('uploadFileName');
    const reselectBtn = document.getElementById('reselectImageBtn');
    const submitOcrBtn = document.getElementById('submitOcrBtn');

    function triggerPicker() {
      fileInput.click();
    }

    uploadCard.addEventListener('click', (e) => {
      if (!uploadCard.classList.contains('has-preview')) {
        triggerPicker();
      }
    });

    uploadCard.addEventListener('keydown', (e) => {
      if ((e.key === 'Enter' || e.key === ' ') && !uploadCard.classList.contains('has-preview')) {
        e.preventDefault();
        triggerPicker();
      }
    });

    fileInput.addEventListener('change', () => {
      const file = fileInput.files && fileInput.files[0];
      if (!file) return;

      state.selectedUploadFile = file;
      if (state.selectedUploadUrl) URL.revokeObjectURL(state.selectedUploadUrl);
      state.selectedUploadUrl = URL.createObjectURL(file);
      previewImg.src = state.selectedUploadUrl;
      fileNameEl.textContent = file.name;

      emptyState.classList.add('hidden');
      previewState.classList.remove('hidden');
      uploadCard.classList.add('has-preview');
    });

    reselectBtn.addEventListener('click', (e) => {
      e.stopPropagation();
      fileInput.value = '';
      triggerPicker();
    });

    submitOcrBtn.addEventListener('click', async (e) => {
      e.stopPropagation();
      if (!state.selectedUploadFile) return;
      submitOcrBtn.disabled = true;
      submitOcrBtn.querySelector('span:last-child').textContent = '影像辨識中…';
      try {
        await uploadPrescriptionToOCR(state.selectedUploadFile);
      } finally {
        submitOcrBtn.disabled = false;
        submitOcrBtn.querySelector('span:last-child').textContent = '送出辨識';
      }
    });
  }

  // ==================== Page 2: 我的藥單 ====================
  function renderPrescriptionsGrid() {
    const grid = document.getElementById('prescriptionsGrid');
    grid.innerHTML = '';

    const prescriptions = Data.getPrescriptions();
    if (!prescriptions.length) {
      const emptyState = document.createElement('p');
      emptyState.className = 'prescriptions-empty-state';
      emptyState.textContent = '目前沒有藥單紀錄。可回到首頁上傳藥袋，建立新的小藥單。';
      grid.appendChild(emptyState);
      return;
    }

    prescriptions.forEach((rx) => {
      const card = document.createElement('article');
      card.className = 'prescription-thumb-card';

      const openButton = document.createElement('button');
      openButton.type = 'button';
      openButton.className = 'prescription-thumb-open';
      openButton.setAttribute('aria-label', `查看${rx.title}藥單`);

      const canvasWrap = document.createElement('div');
      canvasWrap.className = 'thumb-canvas-wrap';
      canvasWrap.appendChild(CanvasCard.createThumbnailCanvas(rx));

      const title = document.createElement('span');
      title.className = 'thumb-title';
      title.textContent = rx.title;

      openButton.appendChild(canvasWrap);
      openButton.appendChild(title);
      openButton.addEventListener('click', () => {
        navigateTo('prescription-detail', { prescriptionId: rx.id });
      });

      const actions = document.createElement('div');
      actions.className = 'prescription-thumb-actions';

      const deleteButton = document.createElement('button');
      deleteButton.type = 'button';
      deleteButton.className = 'prescription-delete-btn';
      deleteButton.setAttribute('aria-label', `刪除「${rx.title}」藥單`);
      deleteButton.title = `刪除「${rx.title}」藥單`;
      deleteButton.innerHTML = '<span class="material-symbols-rounded" aria-hidden="true">delete</span>';
      deleteButton.addEventListener('click', () => {
        const confirmed = window.confirm(`確定刪除「${rx.title}」嗎？刪除後將無法復原。`);
        if (!confirmed) return;

        if (!Data.deletePrescription(rx.id)) {
          showSnackbar('找不到這份藥單，請重新整理清單。');
          renderPrescriptionsGrid();
          return;
        }

        renderPrescriptionsGrid();
        showSnackbar(`已刪除「${rx.title}」藥單`);
      });

      actions.appendChild(deleteButton);
      card.appendChild(actions);
      card.appendChild(openButton);
      grid.appendChild(card);
    });
  }

  // ==================== Page 3: 藥單詳情 ====================
  function renderPrescriptionDetail(prescriptionId) {
    const rx = Data.getPrescriptionById(prescriptionId) || Data.getPrescriptions()[0];
    if (!rx) return;

    document.getElementById('detailPrescriptionTitle').textContent = rx.title;
    document.getElementById('detailPrescriptionMeta').textContent = rx.hospital
      ? `${rx.hospital} · 點擊喇叭即可語音朗讀`
      : '點擊喇叭按鈕即可語音朗讀用藥說明';

    const ocrNotice = document.getElementById('detailOcrNotice');
    ocrNotice.textContent = Array.isArray(rx.ocrWarnings) ? rx.ocrWarnings.join(' ') : '';
    ocrNotice.classList.toggle('hidden', !ocrNotice.textContent);

    const list = document.getElementById('scheduleCardsList');
    list.innerHTML = '';

    rx.schedules.forEach((schedule) => {
      const cardEl = CanvasCard.createInteractiveScheduleCard(schedule);
      list.appendChild(cardEl);
    });
  }

  function initPrescriptionTitleEvents() {
    const dialog = document.getElementById('renamePrescriptionDialog');
    const form = document.getElementById('renamePrescriptionForm');
    const input = document.getElementById('renamePrescriptionInput');

    document.getElementById('editPrescriptionTitleBtn').addEventListener('click', () => {
      const prescription = Data.getPrescriptionById(state.selectedPrescriptionId);
      if (!prescription) return;
      input.value = prescription.title || '';
      dialog.showModal();
      input.focus();
      input.select();
    });

    document.getElementById('cancelRenamePrescriptionBtn').addEventListener('click', () => {
      dialog.close();
    });

    form.addEventListener('submit', (event) => {
      event.preventDefault();
      const title = input.value.trim();
      if (!title) {
        showSnackbar('請輸入藥單名稱');
        input.focus();
        return;
      }

      const saved = Data.updatePrescriptionTitle(state.selectedPrescriptionId, title);
      if (!saved) {
        dialog.close();
        showSnackbar('找不到這份藥單，請返回「我的藥單」重新開啟。');
        return;
      }

      dialog.close();
      renderPrescriptionDetail(state.selectedPrescriptionId);
      showSnackbar(`藥單名稱已更新為「${title}」`);
    });
  }

  // ==================== Page 4: 過敏史 ====================
  function renderAllergiesForm() {
    const listEl = document.getElementById('allergiesList');
    listEl.innerHTML = '';

    state.allergiesData.items.forEach((item, index) => {
      const card = document.createElement('div');
      card.className = 'record-item-card';
      card.innerHTML = `
        <div class="record-item-header">
          <span class="record-index-pill">紀錄 ${index + 1}</span>
          ${state.allergiesData.items.length > 1
            ? `<button type="button" class="record-delete-btn" data-remove-allergy="${index}" aria-label="刪除此筆紀錄">
                 <span class="material-symbols-rounded">delete_outline</span>
               </button>`
            : ''}
        </div>
        <div class="m3-field">
          <label>學名</label>
          <input type="text" data-allergy-field="drugName" data-index="${index}" placeholder="請輸入過敏藥品學名（例：Penicillin）" value="${escapeAttr(item.drugName)}" />
        </div>
        <div class="m3-field">
          <label>曾經症狀（選填）</label>
          <input type="text" data-allergy-field="symptoms" data-index="${index}" placeholder="例：皮膚起疹、呼吸不順" value="${escapeAttr(item.symptoms)}" />
        </div>
      `;
      listEl.appendChild(card);
    });

    document.getElementById('allergyEmergencyName').value = state.allergiesData.emergencyName || '';
    document.getElementById('allergyEmergencyPhone').value = state.allergiesData.emergencyPhone || '';

    listEl.querySelectorAll('[data-allergy-field]').forEach((input) => {
      input.addEventListener('input', (e) => {
        const idx = Number(e.target.dataset.index);
        const field = e.target.dataset.allergyField;
        state.allergiesData.items[idx][field] = e.target.value;
      });
    });

    listEl.querySelectorAll('[data-remove-allergy]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.removeAllergy);
        state.allergiesData.items.splice(idx, 1);
        renderAllergiesForm();
      });
    });
  }

  function initAllergiesEvents() {
    document.getElementById('addAllergyRowBtn').addEventListener('click', () => {
      state.allergiesData.items.push({ drugName: '', symptoms: '' });
      renderAllergiesForm();
    });

    document.getElementById('allergiesForm').addEventListener('submit', (e) => {
      e.preventDefault();
      state.allergiesData.emergencyName = document.getElementById('allergyEmergencyName').value.trim();
      state.allergiesData.emergencyPhone = document.getElementById('allergyEmergencyPhone').value.trim();
      Data.saveAllergies(state.allergiesData);
      showSnackbar('已儲存過敏史資料');
    });
  }

  // ==================== Page 5: 家族病史 ====================
  function renderFamilyHistoryForm() {
    const listEl = document.getElementById('familyHistoryList');
    listEl.innerHTML = '';

    state.familyData.items.forEach((item, index) => {
      const card = document.createElement('div');
      card.className = 'record-item-card';
      card.innerHTML = `
        <div class="record-item-header">
          <span class="record-index-pill">紀錄 ${index + 1}</span>
          ${state.familyData.items.length > 1
            ? `<button type="button" class="record-delete-btn" data-remove-family="${index}" aria-label="刪除此筆紀錄">
                 <span class="material-symbols-rounded">delete_outline</span>
               </button>`
            : ''}
        </div>
        <div class="m3-field">
          <label>病名</label>
          <input type="text" data-family-field="disease" data-index="${index}" placeholder="請輸入疾病名稱（例：高血壓、糖尿病）" value="${escapeAttr(item.disease)}" />
        </div>
        <div class="m3-field">
          <label>罹患家人</label>
          <input type="text" data-family-field="relation" data-index="${index}" placeholder="例：父親、外婆" value="${escapeAttr(item.relation)}" />
        </div>
      `;
      listEl.appendChild(card);
    });

    document.getElementById('familyEmergencyName').value = state.familyData.emergencyName || '';
    document.getElementById('familyEmergencyPhone').value = state.familyData.emergencyPhone || '';

    listEl.querySelectorAll('[data-family-field]').forEach((input) => {
      input.addEventListener('input', (e) => {
        const idx = Number(e.target.dataset.index);
        const field = e.target.dataset.familyField;
        state.familyData.items[idx][field] = e.target.value;
      });
    });

    listEl.querySelectorAll('[data-remove-family]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const idx = Number(btn.dataset.removeFamily);
        state.familyData.items.splice(idx, 1);
        renderFamilyHistoryForm();
      });
    });
  }

  function initFamilyHistoryEvents() {
    document.getElementById('addFamilyRowBtn').addEventListener('click', () => {
      state.familyData.items.push({ disease: '', relation: '' });
      renderFamilyHistoryForm();
    });

    document.getElementById('familyHistoryForm').addEventListener('submit', (e) => {
      e.preventDefault();
      state.familyData.emergencyName = document.getElementById('familyEmergencyName').value.trim();
      state.familyData.emergencyPhone = document.getElementById('familyEmergencyPhone').value.trim();
      Data.saveFamilyHistory(state.familyData);
      showSnackbar('已儲存家族病史資料');
    });
  }

  // ==================== Page 6: 用藥提醒（24 小時制 時：分 下拉選單） ====================
  const REMINDER_SLOTS = [
    { key: 'breakfast', label: '早餐時間', icon: 'wb_twilight' },
    { key: 'lunch', label: '午餐時間', icon: 'light_mode' },
    { key: 'dinner', label: '晚餐時間', icon: 'wb_sunny' },
    { key: 'bedtime', label: '睡前時間', icon: 'bedtime' }
  ];

  function buildNumberOptions(max, selected) {
    let html = '';
    for (let i = 0; i <= max; i++) {
      const val = String(i).padStart(2, '0');
      html += `<option value="${val}" ${val === selected ? 'selected' : ''}>${val}</option>`;
    }
    return html;
  }

  function renderMedRemindersPage() {
    const container = document.getElementById('reminderTimesList');
    container.innerHTML = '';

    REMINDER_SLOTS.forEach((slot) => {
      const currentVal = state.medReminders[slot.key] || '08:00';
      const [hh, mm] = currentVal.split(':');

      const row = document.createElement('div');
      row.className = 'reminder-time-row';
      row.innerHTML = `
        <div class="reminder-time-label-group">
          <span class="reminder-time-icon">
            <span class="material-symbols-rounded">${slot.icon}</span>
          </span>
          <span class="reminder-time-title">${slot.label}</span>
        </div>
        <div class="time-dropdown-pill" aria-label="${slot.label}選擇器">
          <span class="material-symbols-rounded pill-chevron">keyboard_arrow_down</span>
          <select class="time-select" data-slot="${slot.key}" data-part="hour" aria-label="${slot.label}小時">
            ${buildNumberOptions(23, hh)}
          </select>
          <span class="time-colon">:</span>
          <select class="time-select" data-slot="${slot.key}" data-part="minute" aria-label="${slot.label}分鐘">
            ${buildNumberOptions(59, mm)}
          </select>
        </div>
      `;
      container.appendChild(row);
    });

    container.querySelectorAll('.time-select').forEach((select) => {
      select.addEventListener('change', (e) => {
        const slot = e.target.dataset.slot;
        const hourEl = container.querySelector(`select[data-slot="${slot}"][data-part="hour"]`);
        const minEl = container.querySelector(`select[data-slot="${slot}"][data-part="minute"]`);
        state.medReminders[slot] = `${hourEl.value}:${minEl.value}`;
      });
    });
  }

  function initMedRemindersEvents() {
    document.getElementById('saveMedRemindersBtn').addEventListener('click', async () => {
      const synced = await Data.saveMedReminders(state.medReminders);
      showSnackbar(synced
        ? '提醒時間已儲存，LINE 推播伺服器已收到設定'
        : '時間已存在此裝置；請從 LINE LIFF 儲存，才能同步並收到提醒');
    });
  }

  function formatDateTimeHM(isoString, fallbackDate = '') {
    if (!isoString) return fallbackDate ? `${fallbackDate} --:--` : '時間未知';
    const d = new Date(isoString);
    if (Number.isNaN(d.getTime())) return fallbackDate ? `${fallbackDate} --:--` : '時間未知';
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    return `${y}-${m}-${day} ${hh}:${mm}`;
  }

  function syncMedicationHistoryPickers() {
    const nowYear = new Date().getFullYear();
    const calYear = document.getElementById('medHistoryYearSelect');
    const calMonth = document.getElementById('medHistoryMonthSelect');
    const jumpYear = document.getElementById('medHistoryJumpYear');
    const jumpMonth = document.getElementById('medHistoryJumpMonth');
    const jumpDay = document.getElementById('medHistoryJumpDay');
    if (!calYear || !calMonth || !jumpYear || !jumpMonth || !jumpDay) return;

    const minY = Math.min(nowYear - 5, state.medicationHistoryYear - 1);
    const maxY = Math.max(nowYear + 5, state.medicationHistoryYear + 1);
    let yHtml = '';
    for (let y = minY; y <= maxY; y++) {
      yHtml += `<option value="${y}" ${y === state.medicationHistoryYear ? 'selected' : ''}>${y}年</option>`;
    }
    calYear.innerHTML = yHtml;
    populateMonthOptions(calMonth, state.medicationHistoryMonth + 1);

    const activeDateStr = state.medicationHistoryDate || Data.formatDateKey(new Date());
    const [sy, sm, sd] = activeDateStr.split('-').map(Number);
    let jyHtml = '';
    for (let y = minY; y <= maxY; y++) {
      jyHtml += `<option value="${y}" ${y === sy ? 'selected' : ''}>${y}年</option>`;
    }
    jumpYear.innerHTML = jyHtml;
    populateMonthOptions(jumpMonth, sm);
    const maxDay = getDaysInMonth(sy, sm);
    const clampedDay = Math.min(sd, maxDay);
    let jdHtml = '';
    for (let d = 1; d <= maxDay; d++) {
      jdHtml += `<option value="${d}" ${d === clampedDay ? 'selected' : ''}>${d}日</option>`;
    }
    jumpDay.innerHTML = jdHtml;
  }

  async function renderMedicationHistory() {
    const now = new Date();
    const today = Data.formatDateKey(now);
    state.medicationHistoryYear = now.getFullYear();
    state.medicationHistoryMonth = now.getMonth();
    // 預設顯示今天（小綠框），未點選時不強迫塗紅；點選後變紅色滿框
    state.medicationHistoryDate = null;

    const container = document.getElementById('medicationHistoryList');
    container.innerHTML = '<p class="page-subtitle">讀取中…</p>';
    renderMedicationHistoryCalendar();
    try {
      state.medicationHistory = await Data.getMedicationConfirmations();
      renderMedicationHistoryCalendar();
    } catch (error) {
      state.medicationHistory = [];
      renderMedicationHistoryCalendar();
      container.replaceChildren();
      const message = document.createElement('p');
      message.className = 'page-subtitle';
      message.textContent = error.message || '目前無法讀取服藥紀錄。';
      container.appendChild(message);
    }
  }

  function renderMedicationHistoryCalendar(slideDirection = null) {
    const grid = document.getElementById('medHistoryCalendarGrid');
    const detailLabel = document.getElementById('medHistorySelectedDate');
    const container = document.getElementById('medicationHistoryList');
    if (!grid) return;

    syncMedicationHistoryPickers();

    grid.classList.remove('slide-left', 'slide-right');
    if (slideDirection) {
      void grid.offsetWidth;
      grid.classList.add(slideDirection === 'left' ? 'slide-left' : 'slide-right');
    }

    grid.replaceChildren();
    const year = state.medicationHistoryYear;
    const month = state.medicationHistoryMonth;
    const startWeekday = new Date(year, month, 1).getDay();
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const prevMonthDays = new Date(year, month, 0).getDate();
    const todayKey = Data.formatDateKey(new Date());

    function makeDayBtn(dateObj, isOtherMonth) {
      const dateKey = Data.formatDateKey(dateObj);
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'cal-day-btn';
      button.textContent = String(dateObj.getDate());
      if (isOtherMonth) button.classList.add('other-month');
      if (dateKey === todayKey) button.classList.add('is-today');
      // 過去日期就算有服藥紀錄也不標示；只有使用者點選的日期變成紅色滿框
      if (dateKey === state.medicationHistoryDate) button.classList.add('is-selected-fill');
      button.setAttribute('aria-label', `${dateKey}${dateKey === todayKey ? '（今天）' : ''}`);
      button.addEventListener('click', () => {
        if (Date.now() < state.suppressDayClickUntil) return;
        if (isOtherMonth) {
          state.medicationHistoryYear = dateObj.getFullYear();
          state.medicationHistoryMonth = dateObj.getMonth();
        }
        state.medicationHistoryDate = dateKey;
        renderMedicationHistoryCalendar();
      });
      return button;
    }

    for (let i = startWeekday - 1; i >= 0; i--) {
      grid.appendChild(makeDayBtn(new Date(year, month - 1, prevMonthDays - i), true));
    }
    for (let day = 1; day <= daysInMonth; day++) {
      grid.appendChild(makeDayBtn(new Date(year, month, day), false));
    }
    const totalCells = startWeekday + daysInMonth;
    const remainder = totalCells % 7;
    if (remainder !== 0) {
      for (let day = 1; day <= 7 - remainder; day++) {
        grid.appendChild(makeDayBtn(new Date(year, month + 1, day), true));
      }
    }

    const activeDate = state.medicationHistoryDate || todayKey;
    detailLabel.textContent = `${activeDate} 服藥紀錄`;
    container.replaceChildren();
    const dayRecords = (state.medicationHistory || []).filter((r) => r.med_date === activeDate);
    if (!dayRecords.length) {
      const empty = document.createElement('p');
      empty.className = 'reminder-empty-hint';
      empty.textContent = '這天沒有服藥確認紀錄';
      container.appendChild(empty);
      return;
    }

    const labels = { breakfast: '早餐', lunch: '午餐', dinner: '晚餐', bedtime: '睡前' };
    const slotOrder = { breakfast: 0, lunch: 1, dinner: 2, bedtime: 3 };
    dayRecords.sort((a, b) => (slotOrder[a.slot] ?? 99) - (slotOrder[b.slot] ?? 99));
    const list = document.createElement('ul');
    list.className = 'medication-checklist';
    dayRecords.forEach((record) => {
      const item = document.createElement('li');
      item.className = 'medication-checklist-item';
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.checked = true;
      checkbox.disabled = true;
      checkbox.setAttribute('aria-label', `${labels[record.slot] || record.slot}已吃藥`);
      const slotLabel = document.createElement('span');
      slotLabel.className = 'medication-checklist-label';
      slotLabel.textContent = `${labels[record.slot] || record.slot}已吃藥`;
      const timeBadge = document.createElement('span');
      timeBadge.className = 'medication-checklist-time';
      timeBadge.textContent = formatDateTimeHM(record.confirmed_at, record.med_date);
      item.setAttribute('aria-label', `${slotLabel.textContent}，${timeBadge.textContent}`);
      item.append(checkbox, slotLabel, timeBadge);
      list.appendChild(item);
    });
    container.appendChild(list);
  }

  function shiftMedicationHistoryMonth(delta) {
    const date = new Date(state.medicationHistoryYear, state.medicationHistoryMonth + delta, 1);
    state.medicationHistoryYear = date.getFullYear();
    state.medicationHistoryMonth = date.getMonth();
    renderMedicationHistoryCalendar(delta > 0 ? 'left' : 'right');
  }

  function initMedicationHistoryEvents() {
    const calYear = document.getElementById('medHistoryYearSelect');
    const calMonth = document.getElementById('medHistoryMonthSelect');
    const todayBtn = document.getElementById('medHistoryTodayBtn');
    const prevBtn = document.getElementById('medHistoryPrevMonth');
    const nextBtn = document.getElementById('medHistoryNextMonth');
    const jumpYear = document.getElementById('medHistoryJumpYear');
    const jumpMonth = document.getElementById('medHistoryJumpMonth');
    const jumpDay = document.getElementById('medHistoryJumpDay');
    const swipeArea = document.getElementById('medHistorySwipeArea');
    if (!calYear || !swipeArea) return;

    function applyJumpDate() {
      const y = Number(jumpYear.value);
      const m = Number(jumpMonth.value);
      const maxDay = getDaysInMonth(y, m);
      const d = Math.min(Number(jumpDay.value) || 1, maxDay);
      state.medicationHistoryYear = y;
      state.medicationHistoryMonth = m - 1;
      state.medicationHistoryDate = `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
      renderMedicationHistoryCalendar();
    }

    jumpYear.addEventListener('change', applyJumpDate);
    jumpMonth.addEventListener('change', applyJumpDate);
    jumpDay.addEventListener('change', applyJumpDate);

    calYear.addEventListener('change', () => {
      state.medicationHistoryYear = Number(calYear.value);
      renderMedicationHistoryCalendar();
    });
    calMonth.addEventListener('change', () => {
      state.medicationHistoryMonth = Number(calMonth.value) - 1;
      renderMedicationHistoryCalendar();
    });
    todayBtn.addEventListener('click', () => {
      const now = new Date();
      state.medicationHistoryYear = now.getFullYear();
      state.medicationHistoryMonth = now.getMonth();
      state.medicationHistoryDate = Data.formatDateKey(now);
      renderMedicationHistoryCalendar();
    });
    prevBtn.addEventListener('click', () => shiftMedicationHistoryMonth(-1));
    nextBtn.addEventListener('click', () => shiftMedicationHistoryMonth(1));

    // 左右滑動切換月份（觸控＋滑鼠拖曳）
    let touchStartX = null;
    let touchStartY = null;
    swipeArea.addEventListener('touchstart', (e) => {
      if (e.touches.length !== 1) return;
      touchStartX = e.touches[0].clientX;
      touchStartY = e.touches[0].clientY;
    }, { passive: true });
    swipeArea.addEventListener('touchend', (e) => {
      if (touchStartX === null || e.changedTouches.length !== 1) return;
      const dx = e.changedTouches[0].clientX - touchStartX;
      const dy = e.changedTouches[0].clientY - touchStartY;
      touchStartX = null;
      touchStartY = null;
      if (Math.abs(dx) > 45 && Math.abs(dx) > Math.abs(dy) * 1.2) {
        shiftMedicationHistoryMonth(dx < 0 ? 1 : -1);
      }
    }, { passive: true });

    let mouseDownX = null;
    let mouseDownY = null;
    swipeArea.addEventListener('mousedown', (e) => {
      if (e.target.closest('select, .cal-icon-btn')) return;
      mouseDownX = e.clientX;
      mouseDownY = e.clientY;
    });
    window.addEventListener('mouseup', (e) => {
      if (mouseDownX === null) return;
      const dx = e.clientX - mouseDownX;
      const dy = e.clientY - mouseDownY;
      mouseDownX = null;
      mouseDownY = null;
      if (Math.abs(dx) > 45 && Math.abs(dx) > Math.abs(dy) * 1.2) {
        state.suppressDayClickUntil = Date.now() + 250;
        shiftMedicationHistoryMonth(dx < 0 ? 1 : -1);
      }
    });
  }

  // ==================== Page 7: 定期回診提醒（收合式新增 + 滑輪日期 + 左右滑動日曆） ====================
  function getDaysInMonth(year, month1Based) {
    return new Date(year, month1Based, 0).getDate();
  }

  function populateYearOptions(selectEl, centerYear, selectedYear) {
    const startYear = centerYear - 5;
    const endYear = centerYear + 10;
    let html = '';
    for (let y = startYear; y <= endYear; y++) {
      html += `<option value="${y}" ${y === selectedYear ? 'selected' : ''}>${y}年</option>`;
    }
    selectEl.innerHTML = html;
  }

  function populateMonthOptions(selectEl, selectedMonth1Based) {
    let html = '';
    for (let m = 1; m <= 12; m++) {
      html += `<option value="${m}" ${m === selectedMonth1Based ? 'selected' : ''}>${m}月</option>`;
    }
    selectEl.innerHTML = html;
  }

  function populateFollowupDayOptions(year, month1Based, preferredDay) {
    const daySelect = document.getElementById('followupDaySelect');
    const maxDay = getDaysInMonth(year, month1Based);
    const clampedDay = Math.min(preferredDay, maxDay);
    let html = '';
    for (let d = 1; d <= maxDay; d++) {
      html += `<option value="${d}" ${d === clampedDay ? 'selected' : ''}>${d}日</option>`;
    }
    daySelect.innerHTML = html;
  }

  function resetFollowupDateWheels(dateObj = new Date()) {
    const y = dateObj.getFullYear();
    const m = dateObj.getMonth() + 1;
    const d = dateObj.getDate();

    const yearSelect = document.getElementById('followupYearSelect');
    const monthSelect = document.getElementById('followupMonthSelect');
    populateYearOptions(yearSelect, y, y);
    populateMonthOptions(monthSelect, m);
    populateFollowupDayOptions(y, m, d);
  }

  function setFollowupFormOpen(isOpen) {
    const panel = document.getElementById('followupFormPanel');
    const trigger = document.getElementById('toggleFollowupFormBtn');
    panel.classList.toggle('open', isOpen);
    panel.setAttribute('aria-hidden', String(!isOpen));
    trigger.setAttribute('aria-expanded', String(isOpen));

    if (isOpen) {
      resetFollowupDateWheels(new Date());
    }
  }

  function populateFollowupPrescriptionOptions() {
    const select = document.getElementById('followupPrescriptionSelect');
    const prescriptions = Data.getPrescriptions();
    select.innerHTML = prescriptions
      .map((rx) => `<option value="${escapeAttr(rx.title)}">${escapeHtml(rx.title)}</option>`)
      .join('');
  }

  function syncCalendarYearMonthControls() {
    const nowYear = new Date().getFullYear();
    const calYearSelect = document.getElementById('calYearSelect');
    const calMonthSelect = document.getElementById('calMonthSelect');
    const minY = Math.min(nowYear - 5, state.calendarYear - 1);
    const maxY = Math.max(nowYear + 10, state.calendarYear + 1);

    let yHtml = '';
    for (let y = minY; y <= maxY; y++) {
      yHtml += `<option value="${y}" ${y === state.calendarYear ? 'selected' : ''}>${y}年</option>`;
    }
    calYearSelect.innerHTML = yHtml;
    populateMonthOptions(calMonthSelect, state.calendarMonth + 1);
  }

  function renderCalendar(slideDirection = null) {
    const year = state.calendarYear;
    const month = state.calendarMonth; // 0..11

    syncCalendarYearMonthControls();

    const grid = document.getElementById('calendarDaysGrid');
    grid.classList.remove('slide-left', 'slide-right');
    if (slideDirection) {
      void grid.offsetWidth; // trigger reflow for smooth slide animation
      grid.classList.add(slideDirection === 'left' ? 'slide-left' : 'slide-right');
    }

    grid.innerHTML = '';

    const firstDay = new Date(year, month, 1);
    const startWeekday = firstDay.getDay(); // 0 (Sun) .. 6 (Sat)
    const daysInMonth = new Date(year, month + 1, 0).getDate();
    const prevMonthDays = new Date(year, month, 0).getDate();

    const todayKey = Data.formatDateKey(new Date());
    const reminderDateSet = new Set(state.followups.map((item) => item.date));

    // Leading days from previous month
    for (let i = startWeekday - 1; i >= 0; i--) {
      const dayNum = prevMonthDays - i;
      const dateObj = new Date(year, month - 1, dayNum);
      grid.appendChild(createCalendarDayButton(dateObj, true, todayKey, reminderDateSet));
    }

    // Current month days
    for (let day = 1; day <= daysInMonth; day++) {
      const dateObj = new Date(year, month, day);
      grid.appendChild(createCalendarDayButton(dateObj, false, todayKey, reminderDateSet));
    }

    // Trailing days from next month (fill to complete rows of 7)
    const totalCells = startWeekday + daysInMonth;
    const remainder = totalCells % 7;
    if (remainder !== 0) {
      const trailing = 7 - remainder;
      for (let day = 1; day <= trailing; day++) {
        const dateObj = new Date(year, month + 1, day);
        grid.appendChild(createCalendarDayButton(dateObj, true, todayKey, reminderDateSet));
      }
    }

    renderFollowupListPanel();
  }

  function shiftCalendarMonth(delta) {
    state.calendarMonth += delta;
    if (state.calendarMonth < 0) {
      state.calendarMonth = 11;
      state.calendarYear -= 1;
    } else if (state.calendarMonth > 11) {
      state.calendarMonth = 0;
      state.calendarYear += 1;
    }
    state.selectedCalendarDate = null;
    renderCalendar(delta > 0 ? 'left' : 'right');
  }

  function createCalendarDayButton(dateObj, isOtherMonth, todayKey, reminderDateSet) {
    const dateKey = Data.formatDateKey(dateObj);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'cal-day-btn';
    btn.textContent = String(dateObj.getDate());
    btn.dataset.date = dateKey;

    if (isOtherMonth) btn.classList.add('other-month');
    if (dateKey === todayKey) btn.classList.add('is-today');
    if (reminderDateSet.has(dateKey)) btn.classList.add('has-reminder');
    if (state.selectedCalendarDate === dateKey) btn.classList.add('is-selected');

    btn.addEventListener('click', () => {
      if (Date.now() < state.suppressDayClickUntil) return;
      if (isOtherMonth) {
        state.calendarYear = dateObj.getFullYear();
        state.calendarMonth = dateObj.getMonth();
      }
      state.selectedCalendarDate = state.selectedCalendarDate === dateKey ? null : dateKey;
      renderCalendar();
    });

    return btn;
  }

  function renderFollowupListPanel() {
    const labelEl = document.getElementById('selectedDateLabel');
    const listEl = document.getElementById('dateRemindersList');
    listEl.innerHTML = '';

    const monthPrefix = `${state.calendarYear}-${String(state.calendarMonth + 1).padStart(2, '0')}`;
    let itemsToShow = [];

    if (state.selectedCalendarDate) {
      labelEl.textContent = `${state.selectedCalendarDate} 的回診提醒`;
      itemsToShow = state.followups.filter((f) => f.date === state.selectedCalendarDate);
    } else {
      labelEl.textContent = `${state.calendarYear}年${state.calendarMonth + 1}月 回診提醒`;
      itemsToShow = state.followups
        .filter((f) => f.date.startsWith(monthPrefix))
        .sort((a, b) => a.date.localeCompare(b.date));
    }

    if (itemsToShow.length === 0) {
      listEl.innerHTML = `<p class="reminder-empty-hint">目前沒有排定的回診提醒，可點擊上方「建立新的提醒」新增。</p>`;
      return;
    }

    itemsToShow.forEach((item) => {
      const row = document.createElement('div');
      row.className = 'reminder-chip-row';
      row.innerHTML = `
        <div class="reminder-chip-info">
          <span class="reminder-chip-title">${escapeHtml(item.prescriptionTitle)} 回診</span>
          <span class="reminder-chip-date">${item.date}${item.time ? `・${escapeHtml(item.time)}` : item.timeRange && item.timeRange !== '未指定' ? `・${escapeHtml(item.timeRange)}` : '・時間未定'}</span>
        </div>
        <button type="button" class="record-delete-btn" data-delete-followup="${item.id}" aria-label="刪除此提醒">
          <span class="material-symbols-rounded">delete_outline</span>
        </button>
      `;
      listEl.appendChild(row);
    });

    listEl.querySelectorAll('[data-delete-followup]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.deleteFollowup;
        state.followups = state.followups.filter((f) => f.id !== id);
        Data.saveFollowups(state.followups);
        renderCalendar();
        showSnackbar('已刪除回診提醒');
      });
    });
  }

  function initFollowupEvents() {
    const toggleBtn = document.getElementById('toggleFollowupFormBtn');
    const cancelBtn = document.getElementById('cancelFollowupBtn');
    const confirmBtn = document.getElementById('confirmFollowupBtn');
    const panel = document.getElementById('followupFormPanel');
    const yearWheel = document.getElementById('followupYearSelect');
    const monthWheel = document.getElementById('followupMonthSelect');
    const dayWheel = document.getElementById('followupDaySelect');

    function syncDayWheel() {
      const y = Number(yearWheel.value);
      const m = Number(monthWheel.value);
      const currentDay = Number(dayWheel.value) || 1;
      populateFollowupDayOptions(y, m, currentDay);
    }

    yearWheel.addEventListener('change', syncDayWheel);
    monthWheel.addEventListener('change', syncDayWheel);

    toggleBtn.addEventListener('click', () => {
      const isCurrentlyOpen = panel.classList.contains('open');
      setFollowupFormOpen(!isCurrentlyOpen);
    });

    cancelBtn.addEventListener('click', () => {
      setFollowupFormOpen(false);
    });

    confirmBtn.addEventListener('click', () => {
      const prescriptionTitle = document.getElementById('followupPrescriptionSelect').value;
      const y = Number(yearWheel.value);
      const m = Number(monthWheel.value);
      const d = Number(dayWheel.value);
      const dateStr = `${y}-${String(m).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
      const appointmentTime = document.getElementById('followupTimeSelect').value;
      if (!appointmentTime) {
        showSnackbar('請設定看診時間');
        return;
      }

      const newReminder = {
        id: `fu-${Date.now()}`,
        prescriptionTitle,
        date: dateStr,
        time: appointmentTime
      };

      state.followups.push(newReminder);
      Data.saveFollowups(state.followups);

      // Jump calendar to the newly added reminder's month & select date
      state.calendarYear = y;
      state.calendarMonth = m - 1;
      state.selectedCalendarDate = dateStr;

      // Collapse panel back up after confirmation
      setFollowupFormOpen(false);
      renderCalendar();
      showSnackbar(`已建立 ${dateStr} ${appointmentTime}「${prescriptionTitle}」回診提醒（提前 4 小時通知）`);
    });

    // Calendar year/month dropdown selectors
    document.getElementById('calYearSelect').addEventListener('change', (e) => {
      state.calendarYear = Number(e.target.value);
      state.selectedCalendarDate = null;
      renderCalendar();
    });

    document.getElementById('calMonthSelect').addEventListener('change', (e) => {
      state.calendarMonth = Number(e.target.value) - 1;
      state.selectedCalendarDate = null;
      renderCalendar();
    });

    document.getElementById('calPrevMonthBtn').addEventListener('click', () => {
      shiftCalendarMonth(-1);
    });

    document.getElementById('calNextMonthBtn').addEventListener('click', () => {
      shiftCalendarMonth(1);
    });

    document.getElementById('calTodayBtn').addEventListener('click', () => {
      const now = new Date();
      state.calendarYear = now.getFullYear();
      state.calendarMonth = now.getMonth();
      state.selectedCalendarDate = null;
      renderCalendar();
    });

    // Left / Right Swipe support on Calendar (Touch + Mouse drag)
    const swipeArea = document.getElementById('calendarSwipeArea');
    let swipeStartX = null;
    let swipeStartY = null;

    swipeArea.addEventListener('touchstart', (e) => {
      if (e.touches.length !== 1) return;
      swipeStartX = e.touches[0].clientX;
      swipeStartY = e.touches[0].clientY;
    }, { passive: true });

    swipeArea.addEventListener('touchend', (e) => {
      if (swipeStartX === null || e.changedTouches.length !== 1) return;
      const dx = e.changedTouches[0].clientX - swipeStartX;
      const dy = e.changedTouches[0].clientY - swipeStartY;
      swipeStartX = null;
      swipeStartY = null;
      if (Math.abs(dx) > 45 && Math.abs(dx) > Math.abs(dy) * 1.2) {
        shiftCalendarMonth(dx < 0 ? 1 : -1);
      }
    }, { passive: true });

    // Mouse drag swipe for desktop testing (allow starting on day buttons too!)
    let mouseDownX = null;
    let mouseDownY = null;
    swipeArea.addEventListener('mousedown', (e) => {
      if (e.target.closest('select, .cal-icon-btn')) return;
      mouseDownX = e.clientX;
      mouseDownY = e.clientY;
    });
    window.addEventListener('mouseup', (e) => {
      if (mouseDownX === null) return;
      const dx = e.clientX - mouseDownX;
      const dy = e.clientY - mouseDownY;
      mouseDownX = null;
      mouseDownY = null;
      if (Math.abs(dx) > 45 && Math.abs(dx) > Math.abs(dy) * 1.2) {
        state.suppressDayClickUntil = Date.now() + 250;
        shiftCalendarMonth(dx < 0 ? 1 : -1);
      }
    });
  }

  // ==================== Utilities ====================
  function escapeHtml(str) {
    return String(str || '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  function escapeAttr(str) {
    return escapeHtml(str).replace(/"/g, '&quot;');
  }

  // ==================== LIFF & URL 參數直達分頁 ====================
  const LIFF_ID = '2013162437-13wjJG85';

  const PAGE_ALIAS_MAP = {
    upload: 'home',
    home: 'home',
    list: 'prescriptions',
    prescriptions: 'prescriptions',
    appointments: 'followup',
    followup: 'followup',
    allergies: 'allergies',
    family: 'family-history',
    'family-history': 'family-history',
    reminders: 'med-reminders',
    'med-reminders': 'med-reminders'
  };

  function resolveInitialPageFromUrl() {
    const searchParams = new URLSearchParams(window.location.search);
    let rawPage = searchParams.get('page');

    // LINE LIFF 登入跳轉時，參數可能會被包在 liff.state（例：?liff.state=%3Fpage%3Dlist）
    if (!rawPage) {
      const liffState = searchParams.get('liff.state');
      if (liffState) {
        const cleaned = liffState.replace(/^\/+/, '');
        const queryPart = cleaned.includes('?') ? cleaned.slice(cleaned.indexOf('?') + 1) : cleaned;
        const stateParams = new URLSearchParams(queryPart);
        rawPage = stateParams.get('page') || cleaned.replace(/^\?/, '');
      }
    }

    if (!rawPage && window.location.hash) {
      rawPage = window.location.hash.replace(/^#\/?/, '');
    }

    if (!rawPage) return 'home';
    const normalized = rawPage.trim().toLowerCase();
    return PAGE_ALIAS_MAP[normalized] || 'home';
  }

  async function initLiffSafely() {
    if (typeof window.liff === 'undefined') return;
    // LINE OAuth will reject localhost HTTP redirect URLs. Keep local browser
    // preview usable; use an HTTPS tunnel when testing LIFF authentication.
    if (['localhost', '127.0.0.1'].includes(window.location.hostname)) return;
    try {
      await window.liff.init({ liffId: LIFF_ID });
      if (!window.liff.isLoggedIn()) {
        window.liff.login({ redirectUri: window.location.href });
        return;
      }
      const idToken = window.liff.getIDToken();
      const lineUserId = window.liff.getDecodedIDToken()?.sub;
      if (idToken && await Data.connectBackend(idToken, lineUserId)) {
        state.allergiesData = deepClone(Data.getAllergies());
        state.familyData = deepClone(Data.getFamilyHistory());
        state.medReminders = deepClone(Data.getMedReminders());
        state.followups = deepClone(Data.getFollowups());
        navigateTo(resolveInitialPageFromUrl());
      }
      // liff.init 完成後網址可能從 ?liff.state=... 展開成 ?page=...，再檢查一次確保直達目標頁
      const targetPage = resolveInitialPageFromUrl();
      if (targetPage && targetPage !== state.currentPage) {
        navigateTo(targetPage);
      }
    } catch (err) {
      console.info('目前不在 LINE LIFF 環境或初始化略過：', err);
    }
  }

  // ==================== Init ====================
  document.addEventListener('DOMContentLoaded', () => {
    initNavigation();
    initUploadCard();
    initPrescriptionTitleEvents();
    initAllergiesEvents();
    initFamilyHistoryEvents();
    initMedRemindersEvents();
    initMedicationHistoryEvents();
    initFollowupEvents();
    const initialPage = resolveInitialPageFromUrl();
    navigateTo(initialPage);
    initLiffSafely();
  });
})();

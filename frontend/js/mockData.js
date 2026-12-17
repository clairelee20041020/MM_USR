/**
 * 假資料與本地端儲存模組（之後串接「生成藥單」OCR API 時，直接沿用相同 JSON 結構即可）
 *
 * 單張藥單 JSON 結構說明：
 * {
 *   id: string,
 *   title: string,           // 藥單名稱／病症（例：高血壓）
 *   hospital: string,        // 醫療院所（選填）
 *   schedules: [
 *     {
 *       period: 'morning' | 'noon' | 'evening' | 'bedtime',
 *       periodLabel: '早上' | '中午' | '晚上' | '睡前',
 *       medications: [
 *         {
 *           name: string,    // 藥品名稱（供語音朗讀使用）
 *           form: 'oval_tablet' | 'capsule' | 'round_tablet' | 'eye_drop' | 'ointment',
 *           quantity: number,
 *           unit: '顆' | '滴' | '次',
 *           timing: 'before_meal' | 'after_meal' | 'with_meal' | 'anytime' | 'bedtime',
 *           usage: 'oral' | 'eye' | 'ear' | 'topical'
 *         }
 *       ]
 *     }
 *   ]
 * }
 */

window.MedHelperData = (() => {
  const STORAGE_KEYS = {
    PRESCRIPTIONS: 'mm_usr_prescriptions_v1',
    ALLERGIES: 'mm_usr_allergies_v1',
    FAMILY_HISTORY: 'mm_usr_family_history_v1',
    MED_REMINDERS: 'mm_usr_med_reminders_v1',
    FOLLOWUPS: 'mm_usr_followups_v1'
  };
  let apiToken = null;
  let userScope = '';
  let saveTimer = null;
  let pendingSyncResolve = null;
  const scopedKey = (key) => userScope ? `${key}:${userScope}` : key;

  function syncToServer() {
    if (!apiToken) return Promise.resolve(false);
    clearTimeout(saveTimer);
    if (pendingSyncResolve) pendingSyncResolve(false);
    return new Promise((resolve) => {
      pendingSyncResolve = resolve;
      saveTimer = setTimeout(async () => {
        pendingSyncResolve = null;
        const payload = {};
        Object.values(STORAGE_KEYS).forEach((key) => {
          const raw = localStorage.getItem(scopedKey(key));
          if (raw !== null) payload[key] = JSON.parse(raw);
        });
        try {
          const response = await fetch('/api/data', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${apiToken}` },
            body: JSON.stringify(payload)
          });
          if (!response.ok) throw new Error(`HTTP ${response.status}`);
          resolve(true);
        } catch (error) {
          console.warn('雲端資料同步失敗，已保留在本機：', error);
          resolve(false);
        }
      }, 250);
    });
  }

  const MOCK_PRESCRIPTIONS = [
    {
      id: 'rx-hypertension',
      title: '高血壓',
      hospital: '仁愛綜合醫院 心臟內科',
      schedules: [
        {
          period: 'morning',
          periodLabel: '早上',
          medications: [
            { name: '降血壓白色長錠', form: 'oval_tablet', quantity: 1, unit: '顆', timing: 'before_meal', usage: 'oral' },
            { name: '血管舒張膠囊', form: 'capsule', quantity: 1, unit: '顆', timing: 'before_meal', usage: 'oral' },
            { name: '血壓調節圓錠', form: 'round_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' },
            { name: '眼壓舒緩滴劑', form: 'eye_drop', quantity: 1, unit: '滴', timing: 'after_meal', usage: 'eye' }
          ]
        },
        {
          period: 'noon',
          periodLabel: '中午',
          medications: [
            { name: '外用舒緩藥膏', form: 'ointment', quantity: 1, unit: '次', timing: 'anytime', usage: 'ear' },
            { name: '血管舒張膠囊', form: 'capsule', quantity: 1, unit: '顆', timing: 'before_meal', usage: 'oral' }
          ]
        },
        {
          period: 'evening',
          periodLabel: '晚上',
          medications: [
            { name: '降血壓白色長錠', form: 'oval_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' }
          ]
        }
      ]
    },
    {
      id: 'rx-dry-eye',
      title: '乾眼症',
      hospital: '明光眼科診所',
      schedules: [
        {
          period: 'morning',
          periodLabel: '早上',
          medications: [
            { name: '人工淚液點眼液', form: 'eye_drop', quantity: 1, unit: '滴', timing: 'anytime', usage: 'eye' },
            { name: '葉黃素保健錠', form: 'oval_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' }
          ]
        },
        {
          period: 'noon',
          periodLabel: '中午',
          medications: [
            { name: '人工淚液點眼液', form: 'eye_drop', quantity: 1, unit: '滴', timing: 'anytime', usage: 'eye' }
          ]
        },
        {
          period: 'bedtime',
          periodLabel: '睡前',
          medications: [
            { name: '眼部保濕凝膠', form: 'ointment', quantity: 1, unit: '次', timing: 'bedtime', usage: 'eye' }
          ]
        }
      ]
    },
    {
      id: 'rx-osteoporosis',
      title: '骨質疏鬆',
      hospital: '仁愛綜合醫院 骨科',
      schedules: [
        {
          period: 'morning',
          periodLabel: '早上',
          medications: [
            { name: '骨質保健鈣片', form: 'round_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' },
            { name: '維生素D3膠囊', form: 'capsule', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' }
          ]
        },
        {
          period: 'evening',
          periodLabel: '晚上',
          medications: [
            { name: '骨質保健鈣片', form: 'round_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' }
          ]
        }
      ]
    },
    {
      id: 'rx-blood-sugar',
      title: '血糖抑制',
      hospital: '仁愛綜合醫院 新陳代謝科',
      schedules: [
        {
          period: 'morning',
          periodLabel: '早上',
          medications: [
            { name: '餐前控糖長錠', form: 'oval_tablet', quantity: 1, unit: '顆', timing: 'before_meal', usage: 'oral' },
            { name: '代謝輔助圓錠', form: 'round_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' }
          ]
        },
        {
          period: 'noon',
          periodLabel: '中午',
          medications: [
            { name: '餐前控糖長錠', form: 'oval_tablet', quantity: 1, unit: '顆', timing: 'before_meal', usage: 'oral' }
          ]
        },
        {
          period: 'evening',
          periodLabel: '晚上',
          medications: [
            { name: '餐前控糖長錠', form: 'oval_tablet', quantity: 1, unit: '顆', timing: 'before_meal', usage: 'oral' }
          ]
        }
      ]
    },
    {
      id: 'rx-dermatology',
      title: '皮膚病',
      hospital: '安康皮膚科診所',
      schedules: [
        {
          period: 'morning',
          periodLabel: '早上',
          medications: [
            { name: '抗過敏止癢圓錠', form: 'round_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' },
            { name: '外用舒緩藥膏', form: 'ointment', quantity: 1, unit: '次', timing: 'anytime', usage: 'topical' }
          ]
        },
        {
          period: 'evening',
          periodLabel: '晚上',
          medications: [
            { name: '外用舒緩藥膏', form: 'ointment', quantity: 1, unit: '次', timing: 'anytime', usage: 'topical' }
          ]
        }
      ]
    },
    {
      id: 'rx-hyperlipidemia',
      title: '高血脂',
      hospital: '仁愛綜合醫院 心臟內科',
      schedules: [
        {
          period: 'morning',
          periodLabel: '早上',
          medications: [
            { name: '降血脂長形錠', form: 'oval_tablet', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' },
            { name: '魚油軟膠囊', form: 'capsule', quantity: 1, unit: '顆', timing: 'after_meal', usage: 'oral' }
          ]
        },
        {
          period: 'bedtime',
          periodLabel: '睡前',
          medications: [
            { name: '血脂調節圓錠', form: 'round_tablet', quantity: 1, unit: '顆', timing: 'bedtime', usage: 'oral' }
          ]
        }
      ]
    }
  ];

  function loadJson(key, fallback) {
    try {
      const raw = localStorage.getItem(scopedKey(key));
      return raw ? JSON.parse(raw) : fallback;
    } catch {
      return fallback;
    }
  }

  function saveJson(key, value) {
    try {
      localStorage.setItem(scopedKey(key), JSON.stringify(value));
    } catch (err) {
      console.warn('無法寫入 localStorage:', err);
    }
    return syncToServer();
  }

  function formatDateKey(date) {
    const y = date.getFullYear();
    const m = String(date.getMonth() + 1).padStart(2, '0');
    const d = String(date.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
  }

  function getDefaultFollowups() {
    const today = new Date();
    const sampleDate = new Date(today.getFullYear(), today.getMonth(), Math.min(today.getDate() + 3, 28));
    return [
      {
        id: 'fu-sample-1',
        prescriptionTitle: '高血壓',
        date: formatDateKey(sampleDate)
      }
    ];
  }

  return {
    async connectBackend(token, userId) {
      apiToken = token;
      userScope = String(userId || '');
      try {
        const response = await fetch('/api/data', { headers: { Authorization: `Bearer ${apiToken}` } });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const remote = await response.json();
        let migratedLocalData = false;
        Object.values(STORAGE_KEYS).forEach((key) => {
          if (Object.prototype.hasOwnProperty.call(remote, key)) {
            localStorage.setItem(scopedKey(key), JSON.stringify(remote[key]));
            return;
          }

          // Older versions stored data without a LINE user suffix. Preserve it
          // when the server has no value for this key instead of showing an
          // empty account-scoped list after LIFF login.
          const scopedValue = localStorage.getItem(scopedKey(key));
          const legacyValue = localStorage.getItem(key);
          if (scopedValue === null && legacyValue !== null) {
            localStorage.setItem(scopedKey(key), legacyValue);
            migratedLocalData = true;
          } else if (scopedValue !== null) {
            // The server is missing this field; upload the existing scoped
            // copy too so the reminder scheduler can read the same data.
            migratedLocalData = true;
          }
        });
        if (migratedLocalData || Object.keys(remote).length === 0) await syncToServer();
        return true;
      } catch (error) {
        apiToken = null;
        console.warn('無法連線雲端資料，將以本機模式使用：', error);
        return false;
      }
    },
    async getMedicationConfirmations() {
      if (!apiToken) throw new Error('請從 LINE LIFF 登入後查看服藥紀錄。');
      const response = await fetch('/api/medication-confirmations', {
        headers: { Authorization: `Bearer ${apiToken}` }
      });
      if (!response.ok) throw new Error(`讀取服藥紀錄失敗（HTTP ${response.status}）`);
      return (await response.json()).records || [];
    },
    getPrescriptions() {
      return loadJson(STORAGE_KEYS.PRESCRIPTIONS, MOCK_PRESCRIPTIONS);
    },
    getPrescriptionById(id) {
      return this.getPrescriptions().find((p) => p.id === id) || null;
    },
    addPrescription(prescription) {
      const prescriptions = this.getPrescriptions();
      prescriptions.unshift(prescription);
      saveJson(STORAGE_KEYS.PRESCRIPTIONS, prescriptions);
      return prescription;
    },
    updatePrescriptionTitle(id, title) {
      const prescriptions = this.getPrescriptions();
      const prescription = prescriptions.find((item) => item.id === id);
      if (!prescription) return false;
      prescription.title = title;
      saveJson(STORAGE_KEYS.PRESCRIPTIONS, prescriptions);
      return true;
    },
    deletePrescription(id) {
      const prescriptions = this.getPrescriptions();
      const remaining = prescriptions.filter((item) => item.id !== id);
      if (remaining.length === prescriptions.length) return false;
      saveJson(STORAGE_KEYS.PRESCRIPTIONS, remaining);
      return true;
    },
    getAllergies() {
      return loadJson(STORAGE_KEYS.ALLERGIES, {
        items: [
          { drugName: '', symptoms: '' },
          { drugName: '', symptoms: '' },
          { drugName: '', symptoms: '' },
          { drugName: '', symptoms: '' }
        ],
        emergencyName: '',
        emergencyPhone: ''
      });
    },
    saveAllergies(data) {
      saveJson(STORAGE_KEYS.ALLERGIES, data);
    },
    getFamilyHistory() {
      return loadJson(STORAGE_KEYS.FAMILY_HISTORY, {
        items: [
          { disease: '', relation: '' },
          { disease: '', relation: '' },
          { disease: '', relation: '' },
          { disease: '', relation: '' }
        ],
        emergencyName: '',
        emergencyPhone: ''
      });
    },
    saveFamilyHistory(data) {
      saveJson(STORAGE_KEYS.FAMILY_HISTORY, data);
    },
    getMedReminders() {
      return loadJson(STORAGE_KEYS.MED_REMINDERS, {
        breakfast: '08:00',
        lunch: '12:00',
        dinner: '18:00',
        bedtime: '22:00'
      });
    },
    saveMedReminders(data) {
      return saveJson(STORAGE_KEYS.MED_REMINDERS, data);
    },
    getFollowups() {
      return loadJson(STORAGE_KEYS.FOLLOWUPS, getDefaultFollowups());
    },
    saveFollowups(list) {
      saveJson(STORAGE_KEYS.FOLLOWUPS, list);
    },
    formatDateKey
  };
})();

import re
import unicodedata
from difflib import SequenceMatcher

def parse_prescription_text_fallback(text: str):
    """以常見藥袋標籤、用量與頻次縮寫建立可人工確認的初稿。"""
    # 目前測試的藥袋樣本中，「飯後」常被辨成相近字；只在四次用藥
    # 的明確語境下修正這個 OCR 常見錯字，避免影響一般藥名或欄位。
    text = re.sub(r"((?:每天|每日|一日)\s*四次)\s*(?:迫禮|迫窗)", r"\1飯後", text)
    lines = [re.sub(r"\s+", " ", line).strip(" \t:：|") for line in text.splitlines()]
    lines = [line for line in lines if line]

    def labeled_value(patterns):
        pattern = re.compile(rf"(?:{patterns})\s*[:：]?\s*(.+)$", re.IGNORECASE)
        for line in lines:
            match = pattern.search(line)
            if match and match.group(1).strip():
                return match.group(1).strip()
        return ""

    hospital = labeled_value(r"醫療院所|醫院名稱|診所名稱|院所|醫院|診所")
    diagnosis = labeled_value(r"診斷名稱|診斷|病名|疾病")
    if not hospital:
        hospital = next((line for line in lines if re.search(r"醫院|診所", line) and not re.search(r"(病人|姓名|地址)", line)), "")

    frequency_patterns = [
        (r"\bQID\b|(?:每天|每日|一日|一天)\s*(?:四|4)\s*(?:次|回|餐)|4\s*次(?:/日|每日)?", ["morning", "noon", "evening", "bedtime"]),
        (r"\bTID\b|(?:每天|每日|一日|一天)\s*(?:三|3)\s*(?:次|回|餐)|3\s*次(?:/日|每日)?|三餐", ["morning", "noon", "evening"]),
        (r"\bBID\b|(?:每天|每日|一日|一天)\s*(?:兩|二|2)\s*(?:次|回)|2\s*次(?:/日|每日)?", ["morning", "evening"]),
        (r"\bQAM\b|\bQD\b|\bOD\b|(?:每天|每日|一日|一天)\s*(?:一|1)\s*(?:次|回)|1\s*次(?:/日|每日)?", ["morning"]),
        (r"\bQPM\b", ["evening"]),
        (r"\bQHS\b|\bHS\b|睡前", ["bedtime"]),
    ]

    def find_periods(line):
        explicit = []
        period_tokens = [
            ("morning", r"早上|早晨|早餐|早晚|\bQAM\b"),
            ("noon", r"中午|午餐|午飯"),
            ("evening", r"晚上|晚餐|晚飯|早晚|\bQPM\b"),
            ("bedtime", r"睡前|\bQHS\b|\bHS\b"),
        ]
        for period, pattern in period_tokens:
            if re.search(pattern, line, re.IGNORECASE):
                explicit.append(period)
        inferred_periods = next(
            (periods for pattern, periods in frequency_patterns if re.search(pattern, line, re.IGNORECASE)),
            None,
        )
        if explicit:
            if inferred_periods and len(inferred_periods) > 1 and set(explicit).intersection(inferred_periods):
                ordered = [period for period in ("morning", "noon", "evening", "bedtime")
                           if period in set(explicit).union(inferred_periods)]
                return ordered, any(period not in explicit for period in ordered)
            if inferred_periods and len(inferred_periods) == 1 and len(explicit) > 1:
                matching = [period for period in ("morning", "noon", "evening", "bedtime")
                            if period in explicit and period in inferred_periods]
                return matching or [explicit[0]], False
            return explicit, False
        if inferred_periods:
            return inferred_periods, True
        return [""], False

    def clean_medication_name(line):
        name = re.sub(r"^\s*[A-Za-z]{1,2}\s*\|\s*", "", line)
        name = re.split(
            r"\s*\|\s*|(?:每天|每日|一日|一天|早上|早晨|早餐|中午|午餐|晚上|晚餐|睡前|三餐|每次|飯前|餐前|飯後|餐後|服用|口服|外用)",
            name,
            maxsplit=1,
        )[0]
        name = re.sub(r"\b[Ss]00\s*MG\b|\b5[Oo]0\s*MG\b", "500MG", name)
        name = re.sub(r"^\s*\d+(?:[.,]\d+)?\s*[A-Za-z]{0,2}\s+(?=[（(]?\s*\d)", "", name)
        name = re.sub(r"^\s*(?:[A-Za-z]{1,2}\s+)?(?:[（(]\s*\d{1,3}\s*[）)]|\d{1,3}[.、)）])\s*", "", name)
        name = re.sub(r"^(?:藥品名稱|藥物名稱|藥名|學名|原名|商品名|中文名|藥品|藥物)\s*[:：]?\s*", "", name)
        name = re.sub(r"\bT\d{2,}\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL|IU|%)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\d+(?:[A-Za-z])?\s*(?:克|公克|顆|錠|粒|片|包|滴|次|個|毫升|毫克|#|tabs?|caps?)", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\b(?:QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|AC|PC|PRN|PO|BIDAC|TIDPC)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"(?:每天|每日|一日|一天)\s*[一二兩三四五六七八九\d]+次", " ", name)
        name = re.sub(r"(?:每天|每日|一日|一天)\s*(?:早上|早晨|晚上|夜間)?\s*[一二兩三四五六七八九\d]+次", " ", name)
        name = re.sub(r"飯前|餐前|飯後|餐後|三餐|睡前|早晚|早上|早晨|早餐|中午|午餐|晚上|晚餐|左眼|右眼|每次|服用|飯|局部使用|口服|外用|眼用|點眼|點耳", " ", name)
        name = re.sub(r"\d+\s*(?:天|日|週|星期)", " ", name)
        name = re.sub(r"\b(?:tablet|capsule|tab|cap|oral|ointment|oint|drops?)\b", " ", name, flags=re.IGNORECASE)
        name = re.sub(r"\s+", " ", name).strip(" -_.,;:：/|()（）[]\"'“”‘’=~<>")
        name = re.sub(r"\s+\d+[A-Za-z]{1,2}$", "", name).strip()
        name = re.sub(r"[\"'“”‘’]", "", name)
        compact_name = re.sub(r"[^A-Za-z]", "", name).lower()
        if "bacitracin" in compact_name and "neomy" in compact_name:
            name = "BACITRACIN NEOMYCIN"
        return name

    def classify_medication(context, name=""):
        """Separate administration route from the physical dosage form."""
        context = f"{context} {name}"
        eye_route = re.search(
            r"眼科用|眼部用|眼睛外用|眼用|眼膏|點眼|滴眼|塗眼|眼藥|左眼|右眼|雙眼|ophthalm|\boph\b|\beye\b",
            context,
            re.IGNORECASE,
        )
        ear_route = re.search(r"耳用|點耳|耳藥|otic|\bear\b", context, re.IGNORECASE)
        topical_route = re.search(r"外用|塗抹|局部|皮膚|外敷|topical|external", context, re.IGNORECASE)
        oral_route = re.search(r"口服|內服|oral|\bPO\b", context, re.IGNORECASE)

        ointment_form = re.search(
            r"眼用藥膏|眼用軟膏|眼用乳膏|眼藥膏|眼膏|藥膏|軟膏|乳膏|ointment|\boint(?:ment)?\b|cream|salve|unguent|gel",
            context,
            re.IGNORECASE,
        )
        capsule_form = re.search(r"膠囊|capsules?|\bcaps?\b", context, re.IGNORECASE)
        tablet_form = re.search(r"錠劑|錠|片劑|tablets?|\btabs?\b", context, re.IGNORECASE)
        liquid_form = re.search(
            r"眼藥水|滴眼液|點眼液|滴劑|drops?|solutions?|\bsoln\b|suspension|液劑",
            context,
            re.IGNORECASE,
        )

        # Explicit dosage form wins over the body site: ophthalmic ointment is
        # an ointment used in the eye, not an eye-drop bottle.
        if ointment_form:
            form = "ointment"
        elif capsule_form:
            form = "capsule"
        elif tablet_form:
            form = "round_tablet"
        elif liquid_form and (eye_route or ear_route):
            form = "eye_drop"
        else:
            # A route (eye/oral/topical) does not tell us whether the product
            # is a drop, ointment, tablet, liquid or patch. Keep it visibly
            # unclassified instead of drawing a misleading product photo.
            form = "unknown"

        if eye_route:
            usage = "eye"
        elif ear_route:
            usage = "ear"
        elif topical_route or ointment_form:
            usage = "topical"
        elif oral_route or capsule_form or tablet_form:
            usage = "oral"
        elif "bacitracin" in re.sub(r"[^A-Za-z]", "", context).lower() and "neomy" in re.sub(r"[^A-Za-z]", "", context).lower():
            usage, form = "topical", "ointment"
        else:
            usage = "as_prescribed"

        return usage, form

    def parse_dose(text):
        """Read a per-dose amount before falling back to an administration unit."""
        text = unicodedata.normalize("NFKC", text)
        number = r"(?:\d+\s*/\s*\d+|\d+(?:\.\d+)?|[½¼¾]|半|[一二兩三四五六七八九十]+)"
        unit = r"(毫克|微克|毫升|公克|公分|公厘|英吋|茶匙|小匙|湯匙|克|錠|粒|顆|片|包|滴|噴|吸|個|#|mL|ml|cc|mcg|μg|mg|g|cm|mm|inches?|teaspoons?|tablespoons?|tablets?|tabs?|capsules?|caps?|drops?|puffs?)"

        def parse_number(raw_quantity):
            raw_quantity = re.sub(r"\s+", "", raw_quantity)
            if raw_quantity in ("½", "¼", "¾"):
                return {"½": 0.5, "¼": 0.25, "¾": 0.75}[raw_quantity]
            if "/" in raw_quantity:
                numerator, denominator = raw_quantity.split("/", 1)
                return float(numerator) / float(denominator) if float(denominator) else None
            if raw_quantity == "半":
                return 0.5
            chinese_values = {"一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
            if re.fullmatch(r"\d+(?:\.\d+)?", raw_quantity):
                return float(raw_quantity)
            if "十" in raw_quantity:
                tens, _, ones = raw_quantity.partition("十")
                return float((chinese_values.get(tens, 1) if tens else 1) * 10 + chinese_values.get(ones, 0))
            return float(chinese_values.get(raw_quantity, 0)) or None

        compact_text = re.sub(r"\s+", "", text)
        if "適量" in compact_text:
            approximate_dose = re.search(
                rf"({number})\s*(?:錠|粒|顆|片|包|滴|噴|吸|個)?\s*適量",
                compact_text,
            )
            # Some prescriptions literally print “每次 1 適量”. Keep the
            # printed count when present; bare “適量” still maps to one dose
            # so the card shows ×1 instead of an unknown marker.
            quantity = parse_number(approximate_dose.group(1)) if approximate_dose else None
            return (quantity or 1), ""

        dose_pattern = re.compile(
            rf"(?:每次|每回|每劑|每眼|單次|每一劑)\s*(?:(?:服用|使用|塗抹|滴入|吸入|給予|用量)\s*)*({number})\s*{unit}",
            re.IGNORECASE,
        )
        match = dose_pattern.search(text)
        if not match:
            match = re.search(
                rf"(?:服用|使用|塗抹|滴入|吸入|給予|take|use|apply)\s*({number})\s*{unit}",
                text,
                re.IGNORECASE,
            )
        if not match:
            # OCR often omits 每次 even when a compact direction is printed as
            # “1 tab BID” or “5 mL QID”. Do not mistake a strength like 500 mg
            # for the number of tablets to take.
            # 「每日三次」是頻次，不是每次服用量，因此刻意不把「次」
            # 當成劑量單位。# 是藥袋常見的錠數 OCR 寫法。
            admin_unit = r"(錠|粒|顆|片|包|滴|噴|吸|個|毫升|公分|公厘|英吋|茶匙|小匙|湯匙|#|mL|ml|cc|cm|mm|inches?|teaspoons?|tablespoons?|tablets?|tabs?|capsules?|caps?|drops?|puffs?)"
            match = re.search(rf"(?<![A-Za-z0-9])({number})\s*{admin_unit}", text, re.IGNORECASE)
        if not match:
            # 部分診所藥袋只印「每次 1」而把單位放在藥袋圖示／欄位中；
            # 僅在「每次」等明確劑量詞後接受無單位數字，不碰強度或天數。
            unitless = re.search(
                rf"(?:每次|每回|每劑|單次)\s*(?:(?:服用|使用|塗抹|滴入|吸入|給予|用量)\s*)*({number})(?=\s*(?:$|[，,。;；]))",
                text,
                re.IGNORECASE,
            )
            if not unitless:
                return None, ""
            quantity = parse_number(unitless.group(1))
            return (quantity, "") if quantity is not None and 0 < quantity <= 10 else (None, "")

        quantity = parse_number(match.group(1))
        if quantity is None:
            return None, ""

        raw_unit = match.group(match.lastindex).lower()
        normalized_unit = {
            "片": "錠", "tab": "錠", "tabs": "錠", "tablet": "錠", "tablets": "錠",
            "cap": "顆", "caps": "顆", "capsule": "顆", "capsules": "顆",
            "ml": "毫升", "cc": "毫升", "drop": "滴", "drops": "滴",
            "puff": "噴", "puffs": "噴", "mg": "毫克", "mcg": "微克", "μg": "微克",
            "g": "克", "cm": "公分", "mm": "公厘", "inch": "英吋", "inches": "英吋",
            "#": "錠", "teaspoon": "茶匙", "teaspoons": "茶匙",
            "tablespoon": "湯匙", "tablespoons": "湯匙",
        }.get(raw_unit, match.group(match.lastindex))
        return quantity, normalized_unit

    def add_quality_warnings(warnings, medications):
        if any(medication.get("quantity") is None for medication in medications):
            warnings.append("部分藥品的每次用量未能從影像辨識；圖卡會標示待辨識，請依原藥袋或詢問藥師確認。")
        if any(medication.get("form") == "unknown" for medication in medications):
            warnings.append("部分藥品的劑型無法確定，圖卡不會猜成藥錠或眼藥水；請依藥袋實物確認。")

    def has_plausible_medication_name(name):
        if re.search(
            r"\b(?:quantity|appearance|imprint|dosage\s*[- ]?form|generic\s*name|brand\s*name|indication|administration)\b"
            r"|外觀|標記|總量|數量|規格|劑型|學名|商品名|用法|診斷|適應症|緩解|疼痛|副鼻腔|呼吸器|困難|小手術|內服藥|外用藥|注射藥|口服藥|內服|外用|注射",
            name,
            re.IGNORECASE,
        ):
            return False
        if re.search(r"[\u4e00-\u9fff]{2,}", name) and not re.search(r"[A-Za-z]{4,}", name):
            return True
        words = re.findall(r"[A-Za-z0-9]+", name)
        if not words or len(words) > 5:
            return False
        allowed = sum(1 for char in name if char.isalnum() or "\u4e00" <= char <= "\u9fff" or char in " -")
        if allowed / max(len(name), 1) < 0.72:
            return False
        long_words = [word for word in words if len(re.sub(r"\d", "", word)) >= 6]
        short_words = [word for word in words if len(re.sub(r"\d", "", word)) < 4]
        return bool(long_words) and len(short_words) <= 2

    content_lines = []
    for line in lines:
        if re.search(
            r"注意事項|副作用|Instructions?\(s\)|Please verify|核對藥袋|verify patient|appearance and quantity",
            line,
            re.IGNORECASE,
        ):
            continue
        content_lines.append(line)

    generic_name = ""
    generic_label = re.compile(r"(?:藥名|學名|原名|Generic\s*Name|GenericName|Drug\s*Name)\s*[:：]?\s*(.*)$", re.IGNORECASE)
    code_name = re.compile(r"\b[A-Z]\d{2,}\s+([A-Za-z][A-Za-z-]{3,})\b", re.IGNORECASE)
    for line in content_lines:
        match = code_name.search(line)
        if match:
            generic_name = clean_medication_name(match.group(1))
            break
    for line in content_lines if not generic_name else []:
        match = generic_label.search(line)
        if match and match.group(1).strip():
            candidate = clean_medication_name(match.group(1))
            if re.search(r"[A-Za-z\u4e00-\u9fff]{3,}", candidate) and not re.search(
                r"appearance|quantity|generic\s*name|drug\s*name|外觀|總量", candidate, re.IGNORECASE
            ):
                generic_name = candidate
                break

    brand_name = ""
    brand_label = re.compile(r"(?:商品名|品牌名|中文名|Brand\s*Name|Chinese\s*Name)", re.IGNORECASE)
    for index, line in enumerate(content_lines):
        match = brand_label.search(line)
        if not match:
            continue
        value = line[match.end():]
        value = re.sub(r"^[\s\d/／]*(?:中文名|Chinese\s*Name)?\s*[:：]?\s*", "", value, flags=re.IGNORECASE)
        candidate = clean_medication_name(value)
        if not re.search(r"[A-Za-z]{4,}|^[\u4e00-\u9fff]{3,}$", candidate):
            for following_line in content_lines[index + 1:index + 9]:
                if brand_label.search(following_line):
                    continue
                candidate = clean_medication_name(following_line)
                if re.search(r"[A-Za-z]{4,}|^[\u4e00-\u9fff]{3,}$", candidate):
                    break
        if re.search(r"[A-Za-z]{4,}|^[\u4e00-\u9fff]{3,}$", candidate):
            brand_name = candidate
            break

    if not brand_name:
        # 有些藥袋把商品名排在「商品名／中文名」標籤的前一行；
        # OCR 常把斜線後的小字漏掉，保留斜線前可辨識的品牌文字。
        for line in content_lines:
            match = re.search(r"\b([A-Za-z][A-Za-z-]{3,})\s*/", line)
            if match:
                brand_name = match.group(1)
                break

    if (
        generic_name
        and brand_name
        and generic_name.lower() not in brand_name.lower()
        and brand_name.lower() not in generic_name.lower()
    ):
        medication_name = f"{generic_name}（{brand_name}）"
    else:
        medication_name = generic_name or brand_name

    form_lines = [
        line for line in lines
        if re.search(
            r"劑型|Dosage\s*[- ]?form|藥品型|眼用|點眼|外用|口服|內服|耳用|點耳|藥膏|軟膏|乳膏|錠劑|膠囊|口服液|糖漿|液劑|噴霧|貼片|吸入|"
            r"\b(?:ophthalmic|oph|oral|otic|ointment|oint|cream|salve|unguent|gel|drops?|solutions?|soln|suspension|capsules?|caps?|tablets?|tabs?)\b",
            line,
            re.IGNORECASE,
        )
    ]
    regimen_lines = [
        line for line in lines
        if re.search(r"每天|每日|一日|一天|QID|TID|BID|早晚|早上|晚上|飯前|飯後|每次", line, re.IGNORECASE)
        and not re.search(r"注意事項|副作用|藥膏.*避免|可能", line)
    ]

    # 藥局表格常把多個藥品列各自印上用法；不可把整頁時段合併到同一個藥名。
    # 只有單一用法列時才走院所藥袋的單藥欄位解析。
    if medication_name and form_lines and len(regimen_lines) == 1:
        form_text = " ".join(form_lines)
        regimen_text = " ".join(regimen_lines)
        usage, form = classify_medication(f"{form_text} {regimen_text}", medication_name)

        if re.search(r"飯前|餐前|\bAC\b", regimen_text, re.IGNORECASE):
            timing = "before_meal"
        elif re.search(r"飯後|餐後|\bPC\b|迫禮|迫窗|(?:每天|每日|一日|一天)\s*四次.*(?:迫禮|迫窗)", regimen_text, re.IGNORECASE):
            timing = "after_meal"
        elif re.search(r"隨餐|用餐時|與餐|三餐|餐時|飯時", regimen_text, re.IGNORECASE):
            timing = "with_meal"
        elif re.search(r"睡前|\bQHS\b|\bHS\b", regimen_text, re.IGNORECASE):
            timing = "bedtime"
        else:
            timing = "as_prescribed"
        if usage == "oral" and timing in ("as_prescribed", "with_meal"):
            timing = "after_meal"
        elif usage in ("eye", "ear", "topical") and timing == "as_prescribed":
            timing = "anytime"

        quantity, unit = parse_dose(regimen_text)

        periods, inferred = find_periods(regimen_text)
        period_values = list(dict.fromkeys(periods)) if periods != [""] else [""]
        medications = [{
            "name": medication_name,
            "period": period,
            "form": form,
            "quantity": quantity,
            "unit": unit,
            "timing": timing,
            "usage": usage,
        } for period in period_values]
        warnings = ["這是 OCR 初步辨識結果；請以原藥袋及醫師／藥師指示為準。"]
        if inferred:
            warnings.append("部分時段由每日頻次推估，請再次核對原藥袋。")
        if not period_values[0]:
            warnings.append("藥袋未辨識出服用時段，圖卡會標示待辨識時段，請核對原藥袋。")
        add_quality_warnings(warnings, medications)
        return {
            "title": diagnosis or "",
            "hospital": hospital,
            "medications": medications,
        }, warnings

    medications = []
    inferred_frequency = False
    candidate_pattern = re.compile(
        r"\b(?:\d+(?:\.\d+)?\s*(?:mg|mcg|μg|g|ml|mL)|QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|PRN|AC|PC)\b"
        r"|\d+(?:\.\d+)?\s*(?:顆|錠|粒|片|包|滴|次|毫升|#|tabs?|caps?)"
        r"|飯前|餐前|飯後|餐後|口服|外用|點眼|點耳|藥膏|軟膏|膠囊|錠劑"
        r"|每天|每日|一日|一天|早上|早晨|中午|晚上|睡前|三餐|每次"
        r"|藥品名稱|藥物名稱|藥名|學名|商品名|品牌名|Generic\s*Name|Brand\s*Name",
        re.IGNORECASE,
    )

    dose_context_pattern = re.compile(
        r"每次|每回|每劑|單次|用量|QID|TID|BID|QAM|QPM|QHS|QD|OD|HS|PRN|"
        r"飯前|餐前|飯後|餐後|隨餐|早上|早晨|中午|晚上|睡前|"
        r"\d+(?:\.\d+)?\s*(?:顆|錠|粒|片|包|滴|噴|吸|個|支|條|瓶|毫升|ml|#|tabs?|caps?)",
        re.IGNORECASE,
    )

    for line_index, line in enumerate(lines):
        if re.search(r"^(?:醫療院所|醫院|診所|診斷|病名|姓名|病歷|地址|電話|日期|領藥|總量|醫師|藥師)\s*[:：]", line):
            continue
        if re.search(r"注意事項|副作用|避免|不可口服|Please verify|核對藥袋", line, re.IGNORECASE):
            continue
        if not candidate_pattern.search(line):
            continue

        name = clean_medication_name(line)
        if not has_plausible_medication_name(name):
            continue
        if len(name) < 2 or re.fullmatch(r"[\d\W_]+", name):
            continue
        if not has_plausible_medication_name(name):
            continue

        # 小診所常把藥名、每次用量與頻次分印在相鄰行；將緊鄰的純用法行併入
        # 此藥的 OCR 文字，但遇到下一個可辨識藥名時不跨藥品借用數量。
        regimen_context = line
        if not dose_context_pattern.search(line):
            for neighbor_index in (line_index + 1, line_index - 1):
                if not 0 <= neighbor_index < len(lines):
                    continue
                neighbor = lines[neighbor_index]
                if not dose_context_pattern.search(neighbor):
                    continue
                neighbor_name = clean_medication_name(neighbor)
                if has_plausible_medication_name(neighbor_name):
                    continue
                regimen_context = f"{regimen_context} {neighbor}"
                break

        quantity, unit = parse_dose(regimen_context)

        if re.search(r"飯前|餐前|\bAC\b", regimen_context, re.IGNORECASE):
            timing = "before_meal"
        elif re.search(r"飯後|餐後|\bPC\b|迫禮|迫窗|(?:每天|每日|一日|一天)\s*四次.*(?:迫禮|迫窗)", regimen_context, re.IGNORECASE):
            timing = "after_meal"
        elif re.search(r"隨餐|用餐時|與餐|三餐|餐時|飯時", regimen_context, re.IGNORECASE):
            timing = "with_meal"
        elif re.search(r"睡前|\bQHS\b|\bHS\b", regimen_context, re.IGNORECASE):
            timing = "bedtime"
        elif re.search(r"\bPRN\b|需要時", regimen_context, re.IGNORECASE):
            timing = "as_needed"
        else:
            timing = "as_prescribed"

        usage, form = classify_medication(regimen_context, name)
        if usage == "oral" and timing in ("as_prescribed", "with_meal"):
            timing = "after_meal"
        elif usage in ("eye", "ear", "topical") and timing == "as_prescribed":
            timing = "anytime"

        periods, inferred = find_periods(regimen_context)
        inferred_frequency = inferred_frequency or inferred
        for period in periods:
            medications.append({
                "name": name,
                "period": period,
                "form": form,
                "quantity": quantity,
                "unit": unit,
                "timing": timing,
                "usage": usage,
            })

    warnings = ["這是 OCR 初步辨識結果；請以原藥袋及醫師／藥師指示為準。"]
    if not medications:
        warnings.append("目前無法可靠辨識藥名與用法；請重新拍攝，或先由藥師協助確認。")
    if any(not med["period"] for med in medications):
        warnings.append("部分藥品未辨識出服用時段，請依原藥袋選擇時段。")
    if inferred_frequency:
        warnings.append("部分時段由每日頻次縮寫推估，請再次核對原藥袋。")
    add_quality_warnings(warnings, medications)

    return {
        "title": diagnosis or "",
        "hospital": hospital,
        "medications": medications,
    }, warnings


def score_prescription_candidate(prescription: dict, text: str) -> int:
    """偏好能辨識出藥名、用法、數量與時段的 OCR 結果。"""
    def plausible_name(name):
        if re.search(r"\b(?:quantity|appearance|imprint|dosage\s*[- ]?form|generic\s*name|brand\s*name|indication|administration)\b|外觀|標記|總量|數量|規格|劑型|學名|商品名|用法|診斷|適應症|緩解|疼痛|副鼻腔|呼吸器|困難|小手術|內服藥|外用藥|注射藥|口服藥|內服|外用|注射", name, re.IGNORECASE):
            return False
        if re.search(r"[\u4e00-\u9fff]{2,}", name) and not re.search(r"[A-Za-z]{4,}", name):
            return True
        words = re.findall(r"[A-Za-z0-9]+", name)
        if not words or len(words) > 5:
            return False
        allowed = sum(1 for char in name if char.isalnum() or "\u4e00" <= char <= "\u9fff" or char in " -")
        if allowed / max(len(name), 1) < 0.72:
            return False
        long_words = [word for word in words if len(re.sub(r"\d", "", word)) >= 6]
        short_words = [word for word in words if len(re.sub(r"\d", "", word)) < 4]
        return bool(long_words) and len(short_words) <= 2

    medications = prescription.get("medications") or []
    score = 0
    for medication in medications:
        name = medication.get("name", "")
        if name and "待辨識" not in name:
            score += 15
        if medication.get("quantity") is not None:
            score += 30
        if medication.get("usage") not in (None, "as_prescribed"):
            score += 8
        if medication.get("form") not in (None, "unknown"):
            score += 14
        if medication.get("timing") not in (None, "as_prescribed"):
            score += 8
        if medication.get("period"):
            score += 12

    if prescription.get("title"):
        score += 10
    if prescription.get("hospital"):
        score += 5
    useful_markers = re.findall(
        r"藥品|藥名|診斷|診所|醫院|每天|每日|口服|外用|飯前|飯後|毫克|\bmg\b|\bQID\b|\bBID\b",
        text,
        re.IGNORECASE,
    )
    distinct_names = set()
    invalid_name_count = 0
    valid_medication_count = 0
    for medication in medications:
        name = re.sub(r"\s+", " ", medication.get("name", "")).strip()
        if not name or not plausible_name(name):
            invalid_name_count += 1
            continue
        distinct_names.add(name.casefold())
        valid_medication_count += 1
    # 同一藥品被展開成早／中／晚三筆不應勝過三種藥品各有一筆。
    return (
        min(len(distinct_names), 10) * 150
        + min(valid_medication_count, 20) * 5
        - min(invalid_name_count, 10) * 80
        + score
        + min(sum(medication.get("quantity") is not None for medication in medications), 20) * 8
        - min(sum(medication.get("quantity") is None for medication in medications), 20) * 4
        + min(len(useful_markers), 20)
    )


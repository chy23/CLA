#!/usr/bin/env python3
"""
115學年-1 課堂形成性評量試題解析與圖片擷取引擎
掃描 sources/{chinese,math,social}/ 內的 .docx / .pdf / .md / .json 檔案，
自動擷取圖片並輸出標準 JSON 至 data/，供靜態評量網站讀取。
"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import fitz  # PyMuPDF
except ImportError:
    fitz = None

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

ROOT = Path(__file__).resolve().parent.parent
SOURCES_DIR = ROOT / "sources"
ASSETS_IMG_DIR = ROOT / "assets" / "images"
DATA_DIR = ROOT / "data"

SUBJECTS = [
    ("chinese", "國語", "115學年-1 每週時事國語形成性評量"),
    ("math", "數學", "115學年-1 每週時事數學形成性評量"),
    ("social", "社會", "115學年-1 每週時事社會形成性評量"),
]

CN_NUM_MAP = {
    "零": 0, "〇": 0,
    "一": 1, "二": 2, "兩": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def parse_cn_or_int(raw: str) -> Optional[int]:
    s = raw.strip()
    if s.isdigit():
        return int(s)
    if not s:
        return None
    if s == "十":
        return 10
    if "十" in s:
        parts = s.split("十", 1)
        tens = 1 if parts[0] == "" else CN_NUM_MAP.get(parts[0], 0)
        ones = 0 if parts[1] == "" else CN_NUM_MAP.get(parts[1], 0)
        val = tens * 10 + ones
        return val if val > 0 else None
    val = 0
    for ch in s:
        if ch in CN_NUM_MAP:
            val = val * 10 + CN_NUM_MAP[ch]
        else:
            return None
    return val if val > 0 else None


def normalize_tf_answer(raw: str) -> str:
    s = raw.strip().strip("（）()。. ")
    if s in ("○", "O", "o", "〇", "正確", "對", "V", "✓"):
        return "○"
    if s in ("✕", "×", "X", "x", "✗", "✘", "錯誤", "錯"):
        return "✕"
    return s


def infer_section_type(title: str) -> str:
    if "是非" in title:
        return "true_false"
    if "單選" in title or "選擇" in title:
        return "choice"
    if "填空" in title or "填充" in title:
        return "fill_blank"
    if "計算" in title:
        return "calculation"
    if "應用" in title or "探究" in title or "情境" in title or "問答" in title or "思辨" in title:
        return "applied"
    return "applied"


def detect_week_variant(
    title: str,
    schedule: str,
    goals: str,
    filename: str,
    variant_hint: str = "",
) -> Tuple[str, str]:
    """辨識同週次的進階／補充試卷，回傳 (weekKey 後綴, weekLabel 後綴)。"""
    if (
        re.search(r"進階|高階|補充", f"{variant_hint} {filename}")
        or re.search(r"進階補充|進階思考|高階思考|高階推理|補充題", title)
        or re.search(r"進階深化|補充題", f"{schedule} {goals}")
    ):
        return "-adv", "（進階）"
    return "", ""


def split_score_info(text: str) -> Tuple[str, str]:
    m = re.match(r"^(.*?)(?:[（(]([^()（）]+)[）)])?\s*$", text.strip())
    if not m:
        return text.strip(), ""
    return m.group(1).strip(), (m.group(2) or "").strip()


def extract_points_from_score_info(score_info: str) -> Optional[int]:
    m = re.search(r"每題\s*(\d+)\s*分", score_info)
    return int(m.group(1)) if m else None


def parse_rubric_entries(lines: List[str]) -> List[Dict[str, str]]:
    """將評分規準文字解析為結構化的 [{score, text}] 列表。"""
    entries: List[Dict[str, str]] = []
    for raw in lines:
        line = re.sub(r"^[●•\-－]\s*", "", raw.strip())
        if not line or line in ("評分規準：", "評分規準:", "評分要點：", "評分要點:"):
            continue
        line = re.sub(r"^評分(?:規準|要點)[：:]\s*", "", line)
        # 若單行以分號隔開多項（如國語第11週「評分要點：...（4分）；...（6分）」）
        parts = [p.strip("；;。. ") for p in re.split(r"[；;]", line) if p.strip("；;。. ")]
        for part in parts:
            # 型式一：「8分：說明...」
            m1 = re.match(r"^(\d+(?:～\d+|-\d+)?\s*分)\s*[：:]\s*(.+)$", part)
            if m1:
                entries.append({"score": m1.group(1).replace(" ", ""), "text": m1.group(2).strip()})
                continue
            # 型式二：「說明文字（6 分）」
            m2 = re.match(r"^(.+?)[（(](\d+(?:～\d+|-\d+)?\s*分)[）)]\s*$", part)
            if m2:
                entries.append({"score": m2.group(2).replace(" ", ""), "text": m2.group(1).strip("：: ")})
                continue
            entries.append({"score": "", "text": part})
    return entries


def split_options_from_stem(stem: str) -> Tuple[str, List[Dict[str, str]]]:
    """僅從題幹（答案之前）擷取 (A)(B)(C)(D) 選項。"""
    pattern = re.compile(r"\(([A-D])\)\s*")
    matches = list(pattern.finditer(stem))
    if len(matches) < 2:
        return stem.strip(), []
    # 只取最後一組連續 A..D 避免題幹前面偶有 (A) 干擾
    start_idx = 0
    for idx in range(len(matches)):
        if matches[idx].group(1) == "A":
            start_idx = idx
    selected = matches[start_idx:]
    keys = [m.group(1) for m in selected]
    if "A" not in keys or "B" not in keys:
        return stem.strip(), []
    prompt = stem[: selected[0].start()].strip()
    options: List[Dict[str, str]] = []
    for i, m in enumerate(selected):
        end = selected[i + 1].start() if i + 1 < len(selected) else len(stem)
        opt_text = stem[m.end() : end].strip()
        options.append({"key": m.group(1), "text": opt_text})
    return prompt, options


def split_subquestions_and_material(stem: str) -> Tuple[str, str, List[Dict[str, Any]], List[str], List[Dict[str, str]], str]:
    """
    從非選擇題／應用題題幹中抽出：
    - material（【歷史情境故事】/【生活情境】等）
    - stances（立場甲/立場乙、傳統派/創新派）
    - bulletPrompts（企劃提案欄位）
    - prompt（主指導語）
    - subQuestions（(1) ... (2) ...）
    - stancePrompt（立場比較後之「請回答：...」提問）
    """
    text = stem.strip()
    material = ""
    stances: List[Dict[str, str]] = []
    bullet_prompts: List[str] = []
    stance_prompt = ""

    # 抽取【材料】區塊（僅在題幹中出現於請回答/子題之前）
    mat_markers = [
        "【歷史情境故事】",
        "【歷史與現代情境】",
        "【生活情境】",
        "【生活探究情境】",
        "【時事與探究材料】",
        "【真實生活思辨】",
        "【真實探究情境】",
        "【真實社會情境與討論】",
        "【真實校園情境】",
    ]
    for marker in mat_markers:
        if marker in text:
            idx = text.find(marker)
            before = text[:idx].strip()
            after = text[idx + len(marker) :].strip()
            # 找材料結束點：換行或引文結尾後的「結合/請.../身為.../你所就讀/如果你是/(1)」
            split_m = re.search(
                r"(?:\n+|\s+(?=(?:請(?:閱讀|根據|結合|回答|為|運用)|身為關心|你所就讀|如果你是|\(1\)))|(?<=[。！？」』])\s*(?=結合))",
                after,
            )
            if split_m:
                material = f"{marker} {after[:split_m.start()].strip()}"
                rest = after[split_m.end() :].strip()
                text = (before + ("\n" if before and rest else "") + rest).strip()
            else:
                material = f"{marker} {after}"
                text = before
            break

    # 抽出條列（立場對比 vs 一般欄位條列）
    before_stance_lines: List[str] = []
    after_stance_lines: List[str] = []
    seen_stance = False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        bm = re.match(r"^[●•]\s*(.+)$", s)
        if bm:
            content = bm.group(1).strip()
            sm = re.match(r"^((?:(?:立場|同學)[甲乙丙丁]|[^\s：:]{2,8}派)(?:[（(][^）)]+[）)])?)\s*[：:]\s*(.+)$", content)
            if sm:
                seen_stance = True
                stances.append({"label": sm.group(1).strip(), "text": sm.group(2).strip()})
            else:
                bullet_prompts.append(content)
        else:
            if seen_stance:
                after_stance_lines.append(s)
            else:
                before_stance_lines.append(s)

    text = "\n".join(before_stance_lines).strip()
    stance_prompt = "\n".join(after_stance_lines).strip()

    # 切分 (1) (2) (3) 子題（容許緊接在 ： 或 ） 之後，如「回答下列問題：(1)...（8分）(2)...」，
    # 但排除句中參照如「接第(1)、(2)題」並僅接受依序遞增的 1, 2, 3... 子題編號）
    raw_matches = list(re.finditer(r"(?<![A-Za-z0-9])[（(](\d)[）)]\s*", text))
    sub_matches = []
    expected_sub_num = 1
    for m in raw_matches:
        prev_ch = text[m.start() - 1] if m.start() > 0 else ""
        after_txt = text[m.end() :]
        if prev_ch in ("第", "、") or re.match(r"^(?:、|小?題)", after_txt):
            continue
        if int(m.group(1)) == expected_sub_num:
            sub_matches.append(m)
            expected_sub_num += 1

    sub_questions: List[Dict[str, Any]] = []
    if sub_matches:
        main_prompt = text[: sub_matches[0].start()].strip()
        for i, m in enumerate(sub_matches):
            end = sub_matches[i + 1].start() if i + 1 < len(sub_matches) else len(text)
            sub_raw = text[m.end() : end].strip()
            pt_m = re.search(r"[（(](\d+)\s*分[）)]\s*$", sub_raw)
            sub_pts = int(pt_m.group(1)) if pt_m else None
            sub_questions.append(
                {
                    "label": f"({m.group(1)})",
                    "text": sub_raw,
                    "points": sub_pts,
                }
            )
        text = main_prompt

    return text.strip(), material.strip(), sub_questions, bullet_prompts, stances, stance_prompt


def render_pdf_figure_to_png(pdf_path: Path, out_png: Path, dpi: int = 180) -> bool:
    """
    將單頁圖檔 PDF 轉為高解析 PNG，並自動裁切多餘白邊（保留適度留白）。
    """
    if fitz is None:
        return False
    try:
        doc = fitz.open(str(pdf_path))
        if len(doc) == 0:
            return False
        page = doc[0]
        zoom = max(1.0, dpi / 72.0)
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        out_png.parent.mkdir(parents=True, exist_ok=True)
        if Image is not None and ImageOps is not None:
            img = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
            mask = ImageOps.invert(img.convert("L")).point(lambda v: 255 if v > 12 else 0)
            bbox = mask.getbbox()
            if bbox:
                pad = 16
                left = max(0, bbox[0] - pad)
                top = max(0, bbox[1] - pad)
                right = min(img.width, bbox[2] + pad)
                bottom = min(img.height, bbox[3] + pad)
                img = img.crop((left, top, right, bottom))
            img.save(str(out_png), format="PNG", optimize=True)
        else:
            pix.save(str(out_png))
        return out_png.exists() and out_png.stat().st_size > 0
    except Exception:
        return False


def sync_local_images(subject: str) -> Dict[str, str]:
    """
    掃描 sources/{subject}/images/ 與 assets/images/{subject}/，
    將 sources 內的圖檔（含圖檔 PDF）同步／轉檔到 assets/images/{subject}/，並建立多重索引便於配圖自動對應。
    回傳 {匹配鍵: 相對網站路徑}。
    """
    src_img_dir = SOURCES_DIR / subject / "images"
    dst_img_dir = ASSETS_IMG_DIR / subject
    dst_img_dir.mkdir(parents=True, exist_ok=True)

    valid_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
    if src_img_dir.exists():
        for p in sorted(src_img_dir.iterdir()):
            if not p.is_file() or p.name.startswith("."):
                continue
            suf = p.suffix.lower()
            if suf in valid_exts:
                target = dst_img_dir / p.name
                shutil.copy2(p, target)
            elif suf == ".pdf":
                target_png = dst_img_dir / f"{p.stem}.png"
                if render_pdf_figure_to_png(p, target_png):
                    print(f"  [圖檔 PDF 轉圖] {p.name} -> {target_png.name}")

    mapping: Dict[str, str] = {}
    if dst_img_dir.exists():
        for p in sorted(dst_img_dir.iterdir()):
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in valid_exts:
                rel = f"assets/images/{subject}/{p.name}"
                mapping[p.name] = rel
                mapping[p.stem] = rel
                # 正規化支援 第11週_圖一 / w11_fig1 / 第十一週_第7題 / w11_q7 互換
                m_fig = re.match(r"^(?:第\s*([一二三四五六七八九十\d]+)\s*週[_-]圖([一二三四五\d]+)|w(\d+)[_-]fig(\d+))", p.stem, re.IGNORECASE)
                if m_fig:
                    if m_fig.group(1):
                        wk = parse_cn_or_int(m_fig.group(1))
                        fig_n = parse_cn_or_int(m_fig.group(2)) or m_fig.group(2)
                    else:
                        wk = int(m_fig.group(3))
                        fig_n = int(m_fig.group(4))
                    if wk is not None:
                        mapping[f"__wk_{wk}_fig_{fig_n}__"] = rel
                m_q = re.match(
                    r"^(?:第\s*([一二三四五六七八九十\d]+)\s*週(進階|高階|補充)?[_-]第\s*(\d+)\s*題|w(\d+)(?:_(adv))?[_-]q(\d+))",
                    p.stem,
                    re.IGNORECASE,
                )
                if m_q:
                    if m_q.group(1):
                        wk = parse_cn_or_int(m_q.group(1))
                        is_adv_img = bool(m_q.group(2))
                        qn = int(m_q.group(3))
                    else:
                        wk = int(m_q.group(4))
                        is_adv_img = bool(m_q.group(5))
                        qn = int(m_q.group(6))
                    if wk is not None:
                        q_map_key = f"__wk_{wk}_adv_q_{qn}__" if is_adv_img else f"__wk_{wk}_q_{qn}__"
                        mapping[q_map_key] = rel
    return mapping


def resolve_local_figure_src(
    caption: str,
    week_num: int,
    fig_idx_in_week: int,
    local_map: Dict[str, str],
    q_display_num: Optional[int] = None,
) -> str:
    clean = re.sub(r"^(?:圖片[：:]\s*)?查看配圖[：:]\s*", "", caption).strip()
    if clean in local_map:
        return local_map[clean]
    for stem, rel in local_map.items():
        if not stem.startswith("__") and stem in clean:
            return rel
    is_adv = any(tag in clean for tag in ("進階", "高階", "補充"))
    if q_display_num is not None:
        q_key = f"__wk_{week_num}_adv_q_{q_display_num}__" if is_adv else f"__wk_{week_num}_q_{q_display_num}__"
        if q_key in local_map:
            return local_map[q_key]
    if not is_adv:
        key = f"__wk_{week_num}_fig_{fig_idx_in_week}__"
        if key in local_map:
            return local_map[key]
    return ""


def make_drive_urls(raw_url: str) -> str:
    if not raw_url:
        return ""
    return raw_url


def check_choice_consistency(subject_label: str, week_num: int, q_num: int, answer: str, explanation: str, warnings: List[str]) -> None:
    if not answer or not explanation:
        return
    m = re.search(r"故選\s*[（(]([A-D])[）)]", explanation)
    if m and m.group(1) != answer:
        warnings.append(
            f"[{subject_label} 第{week_num}週 第{q_num}題] 答案為 ({answer})，但解析末句寫「故選 ({m.group(1)})」（已保留原文）。"
        )
    # 檢查常見解析與答案顯著不一致提示（例如社會第11週第2、3題內容檢核）
    if subject_label == "社會" and week_num == 11 and q_num == 2 and answer == "D" and "耕者有其田" in explanation:
        warnings.append(
            "[社會 第11週 第2題] 原檔答案標示為 (D)「農地重劃」，惟解析與選項內容對應 (C)「耕者有其田」，建議教師於原始 DOCX 複核。"
        )
    if subject_label == "社會" and week_num == 11 and q_num == 3 and answer == "A" and "改良土地" in explanation:
        warnings.append(
            "[社會 第11週 第3題] 原檔答案標示為 (A)，惟解析說明農民改良土地與增加投入對應選項 (B)，建議教師於原始 DOCX 複核。"
        )


# ==============================================================================
# DOCX 解析器（適用於社會科及一般 Word 試題檔）
# ==============================================================================
def _extract_docx_node_text(node: ET.Element) -> str:
    """遞迴抽取 Word 段落內文字，將 OMML 分數 (<m:f>) 轉寫為 '分子/分母'。"""
    etag = node.tag.split("}")[-1]
    if etag == "t":
        return node.text or ""
    if etag in ("br", "cr"):
        return "\n"
    if etag == "f":
        num_el = next((c for c in node if c.tag.split("}")[-1] == "num"), None)
        den_el = next((c for c in node if c.tag.split("}")[-1] == "den"), None)
        if num_el is not None and den_el is not None:
            n_txt = _extract_docx_node_text(num_el).strip()
            d_txt = _extract_docx_node_text(den_el).strip()
            return f"{n_txt}/{d_txt}"
    return "".join(_extract_docx_node_text(c) for c in node)


def parse_docx(path: Path, subject: str, subject_label: str, local_map: Dict[str, str], warnings: List[str]) -> Dict[str, Any]:
    ns = {
        "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
        "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    }
    with zipfile.ZipFile(path) as z:
        rels_xml = z.read("word/_rels/document.xml.rels")
        rels_root = ET.fromstring(rels_xml)
        rels: Dict[str, Tuple[str, str]] = {}
        for el in rels_root:
            rels[el.attrib["Id"]] = (el.attrib.get("Target", ""), el.attrib.get("Type", ""))

        # 若 DOCX 內有 word/media/ 內嵌圖片，先暫存位元組，待對應週次與圖號後寫出乾淨檔名
        embedded_media_bytes: Dict[str, Tuple[str, bytes]] = {}
        for name in z.namelist():
            if name.startswith("word/media/"):
                ext = Path(name).suffix.lower() or ".png"
                embedded_media_bytes[name] = (ext, z.read(name))

        doc_root = ET.fromstring(z.read("word/document.xml"))
        body = doc_root.find("w:body", ns)

    # 依序抽出結構化段落紀錄（保留段內 <w:br/> 軟換行與條列標記）
    items: List[Dict[str, Any]] = []
    for child in body:
        tag = child.tag.split("}")[-1]
        if tag == "tbl":
            rows = []
            for tr in child.findall("w:tr", ns):
                cells = [_extract_docx_node_text(tc).strip().replace("\n", " ") for tc in tr.findall("w:tc", ns)]
                rows.append(cells)
            if len(rows) >= 2 and len(rows[0]) >= 3 and "評分項目" in rows[0][0] and "配分" in rows[0][1]:
                for r in rows[1:]:
                    if len(r) >= 3 and r[0]:
                        items.append(
                            {
                                "text": f"{r[0]}：{r[2]}（{r[1]}）",
                                "links": [],
                                "images": [],
                                "is_list": False,
                            }
                        )
            elif len(rows) >= 2 and len(rows[0]) >= 2 and rows[0][0] not in ("週次", ""):
                col_cnt = max(len(r) for r in rows)
                def _fmt_row(r: List[str]) -> str:
                    padded = [c.replace("|", "｜").strip() for c in r] + [""] * (col_cnt - len(r))
                    return "| " + " | ".join(padded) + " |"
                table_lines = [_fmt_row(rows[0]), "| " + " | ".join(["---"] * col_cnt) + " |"]
                for r in rows[1:]:
                    if any(c.strip() for c in r):
                        table_lines.append(_fmt_row(r))
                for tln in table_lines:
                    items.append({"text": tln, "links": [], "images": [], "is_list": False})
            continue
        if tag != "p":
            continue

        is_list = child.find(".//w:numPr", ns) is not None
        links: List[Dict[str, str]] = []
        for hl in child.findall(".//w:hyperlink", ns):
            rid = hl.attrib.get(f"{{{ns['r']}}}id", "")
            ltxt = "".join(t.text or "" for t in hl.findall(".//w:t", ns)).strip()
            target, _ = rels.get(rid, ("", ""))
            if target:
                links.append({"text": ltxt, "url": target})
        images: List[str] = []
        for blip in child.findall(".//a:blip", ns):
            rid = blip.attrib.get(f"{{{ns['r']}}}embed", "")
            target, _ = rels.get(rid, ("", ""))
            if target:
                media_key = f"word/{target.lstrip('/')}"
                if media_key in embedded_media_bytes:
                    images.append(media_key)

        raw_text = _extract_docx_node_text(child)
        sub_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]

        if sub_lines:
            for li, ln in enumerate(sub_lines):
                items.append(
                    {
                        "text": ln,
                        "links": links if li == 0 else [],
                        "images": images if li == 0 else [],
                        "is_list": is_list,
                    }
                )
        elif links or images:
            items.append({"text": "", "links": links, "images": images, "is_list": is_list})

    return _parse_structured_items(path, subject, subject_label, items, embedded_media_bytes, local_map, warnings)


def _parse_structured_items(
    path: Path,
    subject: str,
    subject_label: str,
    items: List[Dict[str, Any]],
    embedded_media_bytes: Dict[str, Tuple[str, bytes]],
    local_map: Dict[str, str],
    warnings: List[str],
) -> Dict[str, Any]:
    doc_title = ""
    doc_subtitle = ""
    meta_notes: List[Dict[str, Any]] = []
    weeks: List[Dict[str, Any]] = []

    current_note: Optional[Dict[str, Any]] = None
    in_toc = False
    in_toc_bullets = False
    current_week: Optional[Dict[str, Any]] = None
    current_section: Optional[Dict[str, Any]] = None
    current_context: Optional[Dict[str, Any]] = None
    current_q: Optional[Dict[str, Any]] = None
    in_context_body = False
    ctx_in_excerpt = False
    ctx_intro_lines: List[str] = []
    ctx_excerpt_lines: List[str] = []
    in_answer_mode = False
    in_exp_mode = False
    in_rubric_mode = False
    stem_chunks: List[str] = []
    ans_chunks: List[str] = []
    exp_chunks: List[str] = []
    rubric_lines: List[str] = []
    week_fig_counter = 0
    skipped_empty_by_week: Dict[int, List[int]] = {}
    CN_FIG_LABELS = ["", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]
    DOCX_WEEK_RE = re.compile(r"^第\s*([一二三四五六七八九十\d]+)\s*週\s*((?:進階|高階|補充)[^：:（(]{0,8})?\s*[：:]\s*(.+)$")

    def save_embedded_image(
        media_key: str,
        wk_num: int,
        fig_idx: int,
        is_adv: bool = False,
        q_num: Optional[int] = None,
    ) -> str:
        ext, raw_bytes = embedded_media_bytes[media_key]
        prefix = f"w{wk_num}_adv" if is_adv else f"w{wk_num}"
        fname = f"{prefix}_q{q_num}{ext}" if q_num is not None else f"{prefix}_fig{fig_idx}{ext}"
        out_path = ASSETS_IMG_DIR / subject / fname
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw_bytes)
        return f"assets/images/{subject}/{fname}"

    def finalize_context() -> None:
        nonlocal in_context_body, ctx_intro_lines, ctx_excerpt_lines, ctx_in_excerpt
        if current_context is None or not in_context_body:
            return
        current_context["intro"] = "\n".join(ctx_intro_lines).strip()
        current_context["excerpt"] = "\n".join(ctx_excerpt_lines).strip()
        in_context_body = False
        ctx_intro_lines = []
        ctx_excerpt_lines = []
        ctx_in_excerpt = False

    def finalize_question() -> None:
        nonlocal current_q, current_section, stem_chunks, ans_chunks, exp_chunks, rubric_lines
        nonlocal in_answer_mode, in_exp_mode, in_rubric_mode
        if current_q is None or current_week is None:
            return
        stem = "\n".join(c for c in stem_chunks if c).strip()
        ans_raw = "\n".join(c for c in ans_chunks if c).strip()
        exp_raw = "\n".join(c for c in exp_chunks if c).strip()

        # 過濾原檔留白／待補佔位題（如無題目且無答案／選項）
        stem_stripped = re.sub(r"^[●•\s]*(?:題目?[：:]?)?\s*", "", stem).strip()
        if len(stem_stripped) < 3 and not ans_raw and not current_q["figures"]:
            src_num = current_q.get("sourceNumber", current_q["number"])
            skipped_empty_by_week.setdefault(current_week["weekNumber"], []).append(src_num)
            if current_week["questions"] and current_week["questions"][-1] is current_q:
                current_week["questions"].pop()
            current_q = None
            stem_chunks = []
            ans_chunks = []
            exp_chunks = []
            rubric_lines = []
            in_answer_mode = False
            in_exp_mode = False
            in_rubric_mode = False
            return

        # 處理數學 DOCX「題目：【標籤】內文」格式
        if not current_q["tag"]:
            m_tag = re.match(r"^【(.+?)】\s*(.*)$", stem, re.DOTALL)
            if m_tag:
                current_q["tag"] = m_tag.group(1).strip()
                stem = m_tag.group(2).strip()

        q_type = current_q["type"]
        if q_type == "choice":
            prompt, options = split_options_from_stem(stem)
            if not options:
                q_type = "applied"
                prompt, material, sub_qs, bullets, stances, stance_prompt = split_subquestions_and_material(stem)
                current_q["type"] = q_type
                current_q["prompt"] = prompt
                current_q["material"] = material
                current_q["subQuestions"] = sub_qs
                current_q["bulletPrompts"] = bullets
                current_q["stances"] = stances
                current_q["stancePrompt"] = stance_prompt
                secs = current_week["sections"]
                if (
                    len(secs) >= 2
                    and secs[-1]["id"] == current_q["sectionId"]
                    and secs[-1]["defaultType"] == "choice"
                    and secs[-2]["defaultType"] == "applied"
                    and not any(q is not current_q and q.get("sectionId") == secs[-1]["id"] for q in current_week["questions"])
                ):
                    secs.pop()
                    current_section = secs[-1]
                    current_q["sectionId"] = current_section["id"]
            else:
                current_q["prompt"] = prompt
                current_q["options"] = options
        elif q_type == "true_false":
            current_q["prompt"] = re.sub(r"[（(][\s\u3000]*[）)]\s*$", "", stem).strip()
        else:
            prompt, material, sub_qs, bullets, stances, stance_prompt = split_subquestions_and_material(stem)
            current_q["prompt"] = prompt
            current_q["material"] = material
            current_q["subQuestions"] = sub_qs
            current_q["bulletPrompts"] = bullets
            current_q["stances"] = stances
            current_q["stancePrompt"] = stance_prompt

        # 拆解答案與無「解析：」前綴之數學算式／說明區塊
        steps_list: List[str] = []
        ans_lines = [ln.strip() for ln in ans_raw.splitlines() if ln.strip()]

        if current_q["type"] == "choice":
            if ans_lines:
                first_line = ans_lines[0]
                m_ans = re.match(r"^[（(]?([A-D])[）)]?\s*(.*)$", first_line)
                if m_ans:
                    current_q["answer"] = m_ans.group(1)
                    inline_exp = m_ans.group(2).strip("。 ")
                    tail_lines = ([inline_exp] if inline_exp else []) + ans_lines[1:]
                    if tail_lines and not exp_raw:
                        exp_raw = "\n".join(tail_lines)
                        if len(tail_lines) > 1 or any(op in exp_raw for op in ("=", "＝", "×", "÷", "≈")):
                            steps_list = tail_lines
                else:
                    current_q["answerText"] = ans_raw
        elif current_q["type"] == "true_false":
            if ans_lines:
                first_line = ans_lines[0]
                m_tf = re.match(r"^([○◯O×✕X✗✘])[。.]?\s*(.*)$", first_line)
                if m_tf:
                    current_q["answer"] = normalize_tf_answer(m_tf.group(1))
                    inline_exp = m_tf.group(2).strip()
                    tail_lines = ([inline_exp] if inline_exp else []) + ans_lines[1:]
                    if tail_lines and not exp_raw:
                        exp_raw = "\n".join(tail_lines)
                else:
                    current_q["answer"] = normalize_tf_answer(first_line)
                    if len(ans_lines) > 1 and not exp_raw:
                        exp_raw = "\n".join(ans_lines[1:])
        else:
            # 應用題：
            # 1) 若 ans_raw 內嵌「- 評分規準：...」/「評分要點：...」（國語 DOCX 格式），先行分離
            clean_ans_lines: List[str] = []
            extra_rubric: List[str] = []
            hit_rubric_inline = False
            for ln in ans_lines:
                if re.match(r"^[●•\-－]?\s*評分(?:要點|規準)[：:]?", ln):
                    hit_rubric_inline = True
                    extra_rubric.append(ln)
                elif hit_rubric_inline:
                    extra_rubric.append(ln)
                else:
                    clean_ans_lines.append(re.sub(r"^-\s+(?=參考範例[：:])", "", ln))
            if extra_rubric:
                rubric_lines = extra_rubric + rubric_lines
                ans_lines = clean_ans_lines
                ans_raw = "\n".join(ans_lines).strip()

            # 2) 若無明確「解析：」且以 (1)(2)... 開頭為精簡答案（數學格式），後續無 (N) 開頭段落為計算步驟與解析
            if not exp_raw and len(ans_lines) > 1 and any(re.match(r"^\(\d+\)", ln) for ln in ans_lines):
                short_ans: List[str] = []
                calc_lines: List[str] = []
                in_calc = False
                for ln in ans_lines:
                    if not in_calc and re.match(r"^\(\d+\)", ln):
                        short_ans.append(ln)
                    else:
                        in_calc = True
                        calc_lines.append(ln)
                if short_ans and calc_lines:
                    current_q["answerText"] = "\n".join(short_ans)
                    steps_list = calc_lines
                    exp_raw = "\n".join(calc_lines)
                else:
                    current_q["answerText"] = ans_raw
            else:
                current_q["answerText"] = ans_raw

        current_q["steps"] = steps_list
        current_q["explanation"] = exp_raw
        current_q["rubric"] = parse_rubric_entries(rubric_lines)

        if current_q["type"] == "choice":
            check_choice_consistency(
                subject_label,
                current_week["weekNumber"],
                current_q["number"],
                current_q["answer"],
                current_q["explanation"],
                warnings,
            )

        current_q = None
        stem_chunks = []
        ans_chunks = []
        exp_chunks = []
        rubric_lines = []
        in_answer_mode = False
        in_exp_mode = False
        in_rubric_mode = False

    SECTION_CN_LABELS = ["壹", "貳", "參", "肆", "伍", "陸"]

    def ensure_section(default_type: str = "choice", force_new_for_type: bool = False) -> Dict[str, Any]:
        nonlocal current_section
        assert current_week is not None
        if current_section is not None:
            if not force_new_for_type or current_section["defaultType"] == default_type:
                return current_section
        sec_idx = len(current_week["sections"]) + 1
        title_map = {
            "true_false": "是非題",
            "choice": "選擇題",
            "applied": "應用題",
            "calculation": "計算題",
            "fill_blank": "填充題",
        }
        sec_label = SECTION_CN_LABELS[sec_idx - 1] if sec_idx <= len(SECTION_CN_LABELS) else str(sec_idx)
        sec = {
            "id": f"w{current_week['weekNumber']}_sec{sec_idx}",
            "label": sec_label,
            "title": title_map.get(default_type, "應用與探究情境題"),
            "scoreInfo": "",
            "defaultType": default_type,
        }
        current_week["sections"].append(sec)
        current_section = sec
        return sec

    for item in items:
        txt = item["text"]
        links = item["links"]
        imgs = item["images"]
        is_list = item.get("is_list", False)

        # 忽略頁首目錄（含國語 DOCX「各週目錄與試題導覽」）與班級座號列
        if txt == "各週目錄與試題導覽":
            in_toc_bullets = True
            continue
        if in_toc_bullets:
            if not DOCX_WEEK_RE.match(txt):
                continue
            in_toc_bullets = False
        if txt.startswith("班級："):
            continue

        # 檔首標題與著作權準則說明（第一週開始前）
        if current_week is None:
            m_wk_check = DOCX_WEEK_RE.match(txt)
            if not m_wk_check:
                if not doc_title and txt:
                    doc_title = re.sub(r"^#\s*", "", txt).strip()
                elif not doc_subtitle and txt and not txt.startswith("【") and not txt.startswith("#") and "週次目錄" not in txt:
                    doc_subtitle = txt
                elif txt.startswith("【") and txt.endswith("】"):
                    current_note = {"title": txt.strip("【】"), "items": []}
                    meta_notes.append(current_note)
                    in_toc = False
                elif "週次目錄" in txt:
                    in_toc = True
                    current_note = None
                elif not in_toc and current_note is not None and txt:
                    current_note["items"].append(txt)
                continue

        # 週次標題
        m_wk = DOCX_WEEK_RE.match(txt)
        if m_wk:
            finalize_question()
            finalize_context()
            wk_num = parse_cn_or_int(m_wk.group(1))
            if wk_num is None:
                continue
            current_week = {
                "weekNumber": wk_num,
                "weekKey": str(wk_num),
                "weekLabel": f"第 {wk_num} 週",
                "title": m_wk.group(3).strip(),
                "_variantHint": (m_wk.group(2) or "").strip(),
                "schedule": "",
                "goals": "",
                "sections": [],
                "contexts": [],
                "questions": [],
            }
            weeks.append(current_week)
            current_section = None
            current_context = None
            week_fig_counter = 0
            continue

        if current_week is None:
            continue

        # 檔尾資料來源與查證清單：結束試題解析，避免誤併入最後一題
        if re.match(r"^(?:第\s*[一二三四五六七八九十\d]+\s*週\s*)?資料來源與(?:字音)?查證清單\s*$", txt):
            finalize_question()
            finalize_context()
            current_q = None
            current_context = None
            break

        # 教學進度／教學單元／單元名稱／教材版本 與 核心情境綱要／評量目標／學習重點／結合時事（可能出現在週首或題與題之間）
        if re.match(r"^[•●·\s]*(?:教學進度|教學單元|單元名稱|教材版本)[：:]", txt):
            finalize_question()
            current_week["schedule"] = re.sub(r"^[•●·\s]*(?:教學進度|教學單元|單元名稱|教材版本)[：:]\s*", "", txt).strip()
            continue
        if re.match(r"^[•●·\s]*(?:核心情境綱要|評量目標|學習重點|結合時事)[：:]", txt):
            finalize_question()
            current_week["goals"] = re.sub(r"^[•●·\s]*(?:核心情境綱要|評量目標|學習重點|結合時事)[：:]\s*", "", txt).strip()
            continue

        # 大題標題（壹、貳、參...）
        m_sec = re.match(r"^([壹貳參肆伍陸])、\s*(.+)$", txt)
        if m_sec:
            finalize_question()
            finalize_context()
            current_context = None
            sec_title, score_info = split_score_info(m_sec.group(2))
            sec_idx = len(current_week["sections"]) + 1
            sec = {
                "id": f"w{current_week['weekNumber']}_sec{sec_idx}",
                "label": m_sec.group(1),
                "title": sec_title,
                "scoreInfo": score_info,
                "defaultType": infer_section_type(sec_title),
            }
            current_week["sections"].append(sec)
            current_section = sec
            continue

        # 共享情境區塊（國語 DOCX：【情境一：...】）
        m_ctx = re.match(r"^【情境[一二三四五六七八九十\d]+[：:].+?】$", txt)
        if m_ctx:
            finalize_question()
            finalize_context()
            ctx_idx = len(current_week["contexts"]) + 1
            current_context = {
                "id": f"w{current_week['weekNumber']}_ctx{ctx_idx}",
                "sectionId": current_section["id"] if current_section else "",
                "title": txt,
                "intro": "",
                "excerptTitle": "",
                "excerpt": "",
                "figures": [],
                "_assigned_count": 0,
                "_expected_count": None,
            }
            current_week["contexts"].append(current_context)
            in_context_body = True
            ctx_in_excerpt = False
            ctx_intro_lines = []
            ctx_excerpt_lines = []
            continue

        # 新題目開頭：1.【...】 | 題目 1：... | 第 1 題（是非題） | 16. 標題（15 分）... | 1. （　）... | 16. ...（應用題）
        m_q1 = re.match(r"^(\d+)\.\s*【(.+?)】(?:[（(](\d+)\s*分[）)])?(.*)$", txt)
        m_q2 = re.match(r"^題目\s*(\d+)\s*[：:]\s*(.+?)(?:[（(](\d+)\s*分[）)])?$", txt)
        m_q_math = re.match(r"^第\s*(\d+)\s*題\s*[（(](是非題|選擇題|單選題|應用題|計算題|填充題|填空題)[）)]\s*$", txt)
        m_q_num_pts = re.match(r"^(\d+)\.\s*(.+?)\s*[（(](\d+)\s*分[）)]\s*(.*)$", txt)
        m_q_paren = re.match(r"^(?:\d+\.\s*){0,2}[（(][\s\u3000]*[）)]\s*(.+)$", txt)
        m_q_plain_app = (
            re.match(r"^(\d+)\.\s+(.+)$", txt)
            if (
                current_section is not None
                and current_section["defaultType"] == "applied"
                and not in_answer_mode
                and not in_exp_mode
                and not in_rubric_mode
            )
            else None
        )

        if m_q1 or m_q2 or m_q_math or m_q_num_pts or m_q_paren or m_q_plain_app:
            finalize_question()
            if in_context_body:
                finalize_context()

            if m_q1:
                raw_num = int(m_q1.group(1))
                q_tag = m_q1.group(2).strip()
                q_pts = int(m_q1.group(3)) if m_q1.group(3) else None
                inline_rest = m_q1.group(4).strip()
                sec = ensure_section("choice")
                q_type = sec["defaultType"]
            elif m_q2:
                raw_num = int(m_q2.group(1))
                q_tag = m_q2.group(2).strip()
                q_pts = int(m_q2.group(3)) if m_q2.group(3) else None
                inline_rest = ""
                sec = ensure_section("applied")
                q_type = sec["defaultType"]
            elif m_q_math:
                raw_num = int(m_q_math.group(1))
                type_label = m_q_math.group(2).strip()
                q_tag = ""
                q_pts = None
                inline_rest = ""
                q_type = infer_section_type(type_label)
                sec = ensure_section(q_type, force_new_for_type=True)
            elif m_q_num_pts:
                raw_num = int(m_q_num_pts.group(1))
                q_tag = m_q_num_pts.group(2).strip()
                q_pts = int(m_q_num_pts.group(3))
                inline_rest = m_q_num_pts.group(4).strip()
                sec = ensure_section("applied")
                q_type = sec["defaultType"]
            elif m_q_paren:
                sec = ensure_section("choice")
                q_type = sec["defaultType"]
                raw_num = len(current_week["questions"]) + 1
                q_pts = None
                raw_after = m_q_paren.group(1).strip()
                m_br = re.match(r"^〔(.+?)〕\s*(.+)$", raw_after)
                if m_br:
                    q_tag = m_br.group(1).strip()
                    inline_rest = m_br.group(2).strip()
                elif q_type == "true_false" and len(raw_after) > 16:
                    q_tag = "是非判斷"
                    inline_rest = raw_after
                elif q_type == "choice" and (len(raw_after) > 20 or raw_after.endswith(("？", "?", "。", "：", ":"))):
                    q_tag = ""
                    inline_rest = raw_after
                else:
                    q_tag = raw_after
                    inline_rest = ""
            else:
                raw_num = int(m_q_plain_app.group(1))  # type: ignore[union-attr]
                q_tag = ""
                q_pts = None
                inline_rest = m_q_plain_app.group(2).strip()  # type: ignore[union-attr]
                sec = ensure_section("applied")
                q_type = sec["defaultType"]

            if q_pts is None:
                q_pts = extract_points_from_score_info(sec["scoreInfo"])
            q_num = len(current_week["questions"]) + 1

            assigned_ctx_id: Optional[str] = None
            if current_context is not None and current_context["sectionId"] == sec["id"]:
                exp_cnt = current_context.get("_expected_count")
                if exp_cnt is not None:
                    if current_context["_assigned_count"] < exp_cnt:
                        assigned_ctx_id = current_context["id"]
                        current_context["_assigned_count"] += 1
                elif current_context["figures"]:
                    if current_context["_assigned_count"] < 2:
                        assigned_ctx_id = current_context["id"]
                        current_context["_assigned_count"] += 1

            current_q = {
                "id": f"{subject}_w{current_week['weekNumber']}_q{q_num}",
                "number": q_num,
                "displayNumber": str(raw_num) if m_q_math else str(q_num),
                "sourceNumber": raw_num,
                "_math_fmt": bool(m_q_math),
                "sectionId": sec["id"],
                "contextId": assigned_ctx_id,
                "type": q_type,
                "points": q_pts,
                "tag": q_tag,
                "prompt": "",
                "material": "",
                "subQuestions": [],
                "bulletPrompts": [],
                "stances": [],
                "stancePrompt": "",
                "figures": [],
                "options": [],
                "answer": "",
                "answerText": "",
                "steps": [],
                "explanation": "",
                "rubric": [],
            }
            current_week["questions"].append(current_q)
            if inline_rest:
                stem_chunks.append(inline_rest)
            continue

        # 共享情境內容與內嵌圖片累積
        if in_context_body and current_context is not None:
            if imgs:
                wk_is_adv = bool(
                    detect_week_variant(
                        current_week["title"],
                        current_week.get("schedule", ""),
                        current_week.get("goals", ""),
                        path.name,
                        variant_hint=current_week.get("_variantHint", ""),
                    )[0]
                )
                for img_key in imgs:
                    week_fig_counter += 1
                    img_src = save_embedded_image(img_key, current_week["weekNumber"], week_fig_counter, is_adv=wk_is_adv)
                    current_context["figures"].append(
                        {
                            "id": f"w{current_week['weekNumber']}_fig{week_fig_counter}",
                            "caption": current_context["title"].strip("【】"),
                            "src": img_src,
                            "driveUrl": "",
                            "sourceNote": "",
                        }
                    )
            if not txt:
                continue
            m_rng = re.search(r"回答第\s*(\d+)\s*[～~-]\s*(\d+)\s*題|判斷第\s*(\d+)\s*[～~-]\s*(\d+)\s*題", txt)
            if m_rng:
                a = int(m_rng.group(1) or m_rng.group(3))
                b = int(m_rng.group(2) or m_rng.group(4))
                current_context["_expected_count"] = (b - a + 1)

            if re.match(
                r"^(?:展板資料|政策閱讀站|時事閱讀站|捷運導覽摺頁節錄|資訊閱讀站|文化局宣導文宣節錄|時事焦點|展板摘錄|藝文快訊)[：:]",
                txt,
            ):
                current_context["excerptTitle"] = txt
                ctx_in_excerpt = True
            elif ctx_in_excerpt:
                ctx_excerpt_lines.append(txt)
            else:
                ctx_intro_lines.append(txt)
            continue

        if current_q is None:
            continue

        # 題目內配圖連結與圖片來源說明（支援「查看配圖：」與「圖片：查看配圖：」）
        m_fig = re.match(r"^(?:圖片[：:]\s*)?查看配圖[：:]\s*(.*)$", txt)
        if m_fig or (not txt.startswith("題目") and links and any("drive.google.com" in l["url"] for l in links)):
            week_fig_counter += 1
            caption = (m_fig.group(1).strip() if m_fig else txt) or f"第{current_week['weekNumber']}週圖{week_fig_counter}"
            drive_links = [l["url"] for l in links if "drive.google.com" in l["url"]]
            drive_url = drive_links[0] if drive_links else (links[0]["url"] if links else "")
            local_src = resolve_local_figure_src(
                caption,
                current_week["weekNumber"],
                week_fig_counter,
                local_map,
                q_display_num=current_q.get("sourceNumber"),
            )
            current_q["figures"].append(
                {
                    "id": f"w{current_week['weekNumber']}_fig{week_fig_counter}",
                    "caption": caption,
                    "src": local_src,
                    "driveUrl": "" if local_src else make_drive_urls(drive_url),
                    "sourceNote": "",
                }
            )
            continue

        if imgs:
            wk_is_adv = bool(
                detect_week_variant(
                    current_week["title"],
                    current_week.get("schedule", ""),
                    current_week.get("goals", ""),
                    path.name,
                    variant_hint=current_week.get("_variantHint", ""),
                )[0]
            )
            for img_key in imgs:
                week_fig_counter += 1
                wk_num = current_week["weekNumber"]
                q_src_num = current_q.get("sourceNumber") if current_q.get("_math_fmt") else None
                img_src = save_embedded_image(
                    img_key,
                    wk_num,
                    week_fig_counter,
                    is_adv=wk_is_adv,
                    q_num=q_src_num,
                )
                stem_so_far = "\n".join(stem_chunks)
                m_cap = re.search(r"下方「([^」]{4,45})」", stem_so_far)
                if m_cap:
                    cap_core = m_cap.group(1).strip()
                else:
                    raw_tag = current_q.get("tag") or ""
                    if not raw_tag:
                        m_inline_tag = re.match(r"^【(.+?)】", stem_so_far)
                        if m_inline_tag:
                            raw_tag = m_inline_tag.group(1).strip()
                    cap_core = re.sub(r"^[^：:]+[：:]\s*", "", raw_tag).strip()
                if current_q.get("_math_fmt"):
                    adv_lbl = "（進階）" if wk_is_adv else ""
                    q_lbl = current_q.get("displayNumber") or current_q.get("number")
                    if cap_core:
                        caption = f"第{wk_num}週{adv_lbl} 第{q_lbl}題：{cap_core}"
                    else:
                        caption = f"第{wk_num}週{adv_lbl} 第{q_lbl}題配圖"
                elif cap_core:
                    cn_idx = CN_FIG_LABELS[week_fig_counter] if week_fig_counter < len(CN_FIG_LABELS) else str(week_fig_counter)
                    caption = f"第{wk_num}週 圖{cn_idx}：{cap_core}"
                else:
                    caption = f"第 {wk_num} 週配圖 {week_fig_counter}"
                current_q["figures"].append(
                    {
                        "id": f"w{wk_num}_fig{week_fig_counter}",
                        "caption": caption,
                        "src": img_src,
                        "driveUrl": "",
                        "sourceNote": "",
                    }
                )
            if not txt or re.fullmatch(r"(?:圖片|配圖|附圖)[：:]?", txt):
                continue

        if re.fullmatch(r"(?:圖片|配圖|附圖)[：:]?", txt):
            continue

        if txt.startswith("圖片來源與查證說明："):
            note = txt[len("圖片來源與查證說明：") :].strip()
            if current_q["figures"]:
                current_q["figures"][-1]["sourceNote"] = note
            continue

        if re.match(r"^圖\s*\d+\s*[：:]", txt) and current_q["figures"] and not in_answer_mode and not in_exp_mode and not in_rubric_mode:
            current_q["figures"][-1]["caption"] = txt
            continue

        # 答案 / 解析 / 評分規準區塊（同時支援 答案：、【答案】、【解析】、【(參考)答案與解析/評分規準】）
        if re.match(r"^【(?:參考)?答案與(?:解析|評分規準)】", txt):
            in_answer_mode = True
            in_exp_mode = False
            in_rubric_mode = False
            rest_ans = re.sub(r"^【(?:參考)?答案與(?:解析|評分規準)】[：:]?\s*", "", txt)
            if rest_ans:
                ans_chunks.append(rest_ans)
            continue

        if re.match(r"^(?:【答案】|答案[：:])", txt):
            in_answer_mode = True
            in_exp_mode = False
            in_rubric_mode = False
            rest_ans = re.sub(r"^(?:【答案】|答案)[：:]?\s*", "", txt)
            if rest_ans:
                ans_chunks.append(rest_ans)
            continue

        if re.match(r"^(?:【解析】|解析[：:])", txt):
            in_answer_mode = False
            in_exp_mode = True
            in_rubric_mode = False
            rest_exp = re.sub(r"^(?:【解析】|解析)[：:]?\s*", "", txt)
            if rest_exp:
                exp_chunks.append(rest_exp)
            continue

        if re.match(r"^[●•\-－]?\s*評分(?:規準|要點)[：:]?", txt):
            in_answer_mode = False
            in_exp_mode = False
            in_rubric_mode = True
            rest = re.sub(r"^[●•\-－]?\s*評分(?:規準|要點)[：:]?\s*", "", txt)
            if rest:
                rubric_lines.append(rest)
            continue

        if in_rubric_mode:
            rubric_lines.append(txt)
        elif in_exp_mode:
            exp_chunks.append(txt)
        elif in_answer_mode:
            clean_ans_line = re.sub(r"^[•●·]\s*", "", txt) if current_q.get("_math_fmt") else txt
            if clean_ans_line:
                ans_chunks.append(clean_ans_line)
        else:
            had_q_prefix = bool(re.match(r"^題目[：:]\s*", txt))
            clean_stem_line = re.sub(r"^題目[：:]\s*", "", txt)
            if (
                is_list
                and not current_q.get("_math_fmt")
                and not had_q_prefix
                and bool(stem_chunks)
                and current_q["type"] not in ("true_false", "choice")
                and not re.match(r"^(?:[●•【]|[(（]\d+[)）])", clean_stem_line)
            ):
                clean_stem_line = "● " + clean_stem_line
            stem_chunks.append(clean_stem_line)

    finalize_question()
    finalize_context()

    # 過濾掉沒有實質題目的空週（例如國語單週檔首舊副標）並清理暫存屬性與獨立進階週 ID
    weeks = [wk for wk in weeks if len(wk["questions"]) > 0]
    for wk in weeks:
        variant_hint = wk.pop("_variantHint", "")
        key_suffix, label_suffix = detect_week_variant(
            wk["title"],
            wk.get("schedule", ""),
            wk.get("goals", ""),
            path.name,
            variant_hint=variant_hint,
        )
        wk_key = f"{wk['weekNumber']}{key_suffix}"
        wk["weekKey"] = wk_key
        wk["weekLabel"] = f"第 {wk['weekNumber']} 週{label_suffix}"
        id_prefix = wk_key.replace("-", "_")

        sec_id_map: Dict[str, str] = {}
        for sec_idx, sec in enumerate(wk["sections"], start=1):
            new_sec_id = f"w{id_prefix}_sec{sec_idx}"
            sec_id_map[sec["id"]] = new_sec_id
            sec["id"] = new_sec_id

        fig_counter = 0
        ctx_id_map: Dict[str, str] = {}
        for ctx_idx, c in enumerate(wk["contexts"], start=1):
            c.pop("_assigned_count", None)
            c.pop("_expected_count", None)
            new_ctx_id = f"w{id_prefix}_ctx{ctx_idx}"
            ctx_id_map[c["id"]] = new_ctx_id
            c["id"] = new_ctx_id
            if c.get("sectionId") in sec_id_map:
                c["sectionId"] = sec_id_map[c["sectionId"]]
            for fig in c.get("figures", []):
                fig_counter += 1
                fig["id"] = f"w{id_prefix}_fig{fig_counter}"

        ctx_by_id = {c["id"]: c for c in wk["contexts"]}

        for idx, q in enumerate(wk["questions"], start=1):
            q.pop("_math_fmt", None)
            q["number"] = idx
            q["displayNumber"] = str(idx)
            q["id"] = f"{subject}_w{id_prefix}_q{idx}"
            if q.get("sectionId") in sec_id_map:
                q["sectionId"] = sec_id_map[q["sectionId"]]
            if q.get("contextId") and q["contextId"] in ctx_id_map:
                q["contextId"] = ctx_id_map[q["contextId"]]
            if q.get("contextId") and q["contextId"] in ctx_by_id:
                ctx = ctx_by_id[q["contextId"]]
                if ctx.get("figures") and not ctx.get("excerpt"):
                    combined_txt = (q.get("tag") or "") + " " + q["prompt"] + " " + " ".join(s["text"] for s in q.get("subQuestions", []))
                    if not any(k in combined_txt for k in ("圖", "現場", "舞台", "舞臺", "觀眾", "造型", "造形", "畫面")):
                        q["contextId"] = None
            for fig in q.get("figures", []):
                fig_counter += 1
                fig["id"] = f"w{id_prefix}_fig{fig_counter}"
                if fig.get("caption"):
                    fig["caption"] = re.sub(
                        r"(第\d+週(?:（進階）)?\s*第)\d+(題)",
                        rf"\g<1>{idx}\g<2>",
                        fig["caption"],
                    )

        skipped_nums = skipped_empty_by_week.get(wk["weekNumber"])
        if skipped_nums:
            nums_str = "、".join(str(n) for n in skipped_nums)
            warnings.append(
                f"[{subject_label} {wk['weekLabel']}] 略過原檔空白待補題目：第 {nums_str} 題（保留實有題 {len(wk['questions'])} 題）。"
            )

    return {
        "subject": subject,
        "subjectLabel": subject_label,
        "title": doc_title or f"115學年-1 每週時事{subject_label}試題",
        "subtitle": doc_subtitle,
        "sourceFiles": [path.name],
        "updatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "metaNotes": meta_notes,
        "weeks": weeks,
    }


# ==============================================================================
# PDF 解析器（適用於國語科及未來 PDF 試題檔）
# ==============================================================================
HARD_BREAK_RE = re.compile(
    r"^(?:"
    r"第\s*[一二三四五六七八九十\d]+\s*週\s*[：:]"
    r"|各週目錄與試題導覽"
    r"|教學進度[：:]"
    r"|評量目標[：:]"
    r"|核心情境綱要[：:]"
    r"|班級[：:]"
    r"|[壹貳參肆伍陸]、"
    r"|【情境[一二三四五六七八九十\d]+[：:]"
    r"|【答案與(?:解析|評分規準)】"
    r"|(?:捷運導覽摺頁節錄|資訊閱讀站|文化局宣導文宣節錄|時事焦點|展板摘錄|藝文快訊|展板資料|政策閱讀站|時事閱讀站)[：:]"
    r"|(?:\d+\.\s*){1,2}[（(]\s*[）)]"
    r"|題目\s*\d+\s*[：:]"
    r"|\d+\.\s*【"
    r"|\d+\.\s+[^\n]{2,50}[（(]\d+\s*分[）)]\s*$"
    r"|\([A-D]\)"
    r"|\(\d+\)"
    r"|[●•]\s+"
    r"|-\s+"
    r"|請回答[：:]?"
    r"|請(?:觀察|仔細觀察|閱讀|根據).+[：:]$"
    r"|評分(?:要點|規準)[：:]?"
    r"|(?:參考)?範例[：:]?"
    r"|答案[：:]|解析[：:]"
    r"|__PDF_IMAGE__"
    r")"
)


def extract_pdf_stream(pdf_path: Path, subject: str) -> List[Dict[str, Any]]:
    """
    利用 PyMuPDF 依頁內閱讀順序抽取文字行與內嵌插圖，並智慧合併軟換行。
    """
    if fitz is None:
        raise RuntimeError("需要 PyMuPDF (fitz) 才能解析 PDF 檔案，請先安裝 pymupdf。")

    doc = fitz.open(str(pdf_path))
    raw_entries: List[Dict[str, Any]] = []
    img_dir = ASSETS_IMG_DIR / subject
    img_dir.mkdir(parents=True, exist_ok=True)
    raw_img_idx = 0

    for page_idx, page in enumerate(doc):
        page_dict = page.get_text("dict")
        blocks = sorted(page_dict.get("blocks", []), key=lambda b: (round(b["bbox"][1], 1), round(b["bbox"][0], 1)))
        for b in blocks:
            if b.get("type") == 1:
                w = b.get("width", 0)
                h = b.get("height", 0)
                img_bytes = b.get("image")
                ext = b.get("ext", "png").lower()
                if ext == "jpeg":
                    ext = "jpg"
                # 過濾極細分隔線（例如第 12、14 頁的 453x3 橫線）
                if w < 80 or h < 40 or not img_bytes:
                    continue
                raw_img_idx += 1
                temp_name = f"pdf_{pdf_path.stem}_p{page_idx + 1}_{raw_img_idx}.{ext}"
                out_file = img_dir / temp_name
                out_file.write_bytes(img_bytes)
                raw_entries.append(
                    {
                        "kind": "image",
                        "temp_path": out_file,
                        "ext": ext,
                        "width": w,
                        "height": h,
                        "text": f"__PDF_IMAGE__:{temp_name}",
                        "x0": b["bbox"][0],
                        "x1": b["bbox"][2],
                    }
                )
            elif b.get("type") == 0:
                for line in b.get("lines", []):
                    txt = "".join(span.get("text", "") for span in line.get("spans", [])).replace("\u200b", "").replace("\ufeff", "").strip()
                    if not txt:
                        continue
                    raw_entries.append(
                        {
                            "kind": "text",
                            "text": txt,
                            "x0": line["bbox"][0],
                            "x1": line["bbox"][2],
                        }
                    )

    # 合併軟換行
    merged: List[Dict[str, Any]] = []
    for ent in raw_entries:
        if ent["kind"] == "image":
            merged.append(ent)
            continue
        txt = ent["text"]
        if not merged or merged[-1]["kind"] == "image":
            merged.append(ent)
            continue

        prev = merged[-1]
        prev_txt = prev["text"]

        # 若本行為明確新段落／題目／選項／條列，不合併
        if HARD_BREAK_RE.match(txt):
            merged.append(ent)
            continue

        # 單行題標題或單行引言結尾，不把下一行吞進來
        if re.match(r"^(?:\d+\.\s*){1,2}[（(]\s*[）)]\s*\S+$", prev_txt) and not prev_txt.endswith(("：", ":", "，", "、")):
            merged.append(ent)
            continue
        if re.match(r"^題目\s*\d+\s*[：:]", prev_txt):
            merged.append(ent)
            continue
        if re.match(r"^\d+\.\s+[^\n]{2,50}[（(]\d+\s*分[）)]\s*$", prev_txt):
            merged.append(ent)
            continue
        if re.match(r"^\d+\.\s+[^\n]{2,50}[（(]\d+\s*分[）)]\s*$", prev_txt):
            merged.append(ent)
            continue
        if re.match(r"^(?:第\s*[一二三四五六七八九十\d]+\s*週\s*[：:]|[壹貳參肆伍陸]、|【情境|各週目錄與試題導覽|班級[：:]|請回答[：:]?$|參考範例[：:]?$)", prev_txt):
            merged.append(ent)
            continue
        if prev_txt.startswith("教學進度：") or prev_txt.startswith("評量目標：") or prev_txt.startswith("核心情境綱要："):
            # 評量目標／教學進度若跨行（未到下一標頭），合併
            if not txt.startswith(("班級：", "評量目標：", "教學進度：")):
                joiner = " " if (prev_txt[-1].isascii() and prev_txt[-1].isalnum() and txt[0].isascii() and txt[0].isalnum()) else ""
                prev["text"] = prev_txt + joiner + txt
                prev["x1"] = ent["x1"]
                continue
            merged.append(ent)
            continue
        if re.match(r"^(?:捷運導覽摺頁節錄|資訊閱讀站|文化局宣導文宣節錄|時事焦點|展板摘錄|藝文快訊|展板資料|政策閱讀站)[：:]", prev_txt):
            merged.append(ent)
            continue

        # 短行結尾（如段落末句 `x1 < 460` 且句末標點結束），視為真正段落換行
        if prev["x1"] < 460 and prev_txt[-1] in "。！？：）」』" and not prev_txt.endswith("："):
            # 特殊例外：題幹內第一句結尾後通常接「請選出...」/「請問：」仍屬同一段落或視情況保留換行
            if txt.startswith(("請", "這", "依", "根", "作", "他", "她", "（", "(")):
                # 如果是 (作答時...) 或 題幹問句，保留換行讓排版更清楚；除非是跨行詞彙
                merged.append(ent)
                continue
            merged.append(ent)
            continue

        joiner = " " if (prev_txt[-1].isascii() and prev_txt[-1].isalnum() and txt[0].isascii() and txt[0].isalnum()) else ""
        prev["text"] = prev_txt + joiner + txt
        prev["x1"] = ent["x1"]

    return merged


def extract_math_pdf_items(pdf_path: Path) -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[str, bytes]]]:
    """抽取數學彙整 PDF（題目－圖片－答案格式）之結構化段落與內嵌配圖。"""
    if fitz is None:
        raise RuntimeError("需要 PyMuPDF (fitz) 才能解析 PDF 檔案，請先安裝 pymupdf。")

    doc = fitz.open(str(pdf_path))
    embedded_media_bytes: Dict[str, Tuple[str, bytes]] = {}
    items: List[Dict[str, Any]] = []
    img_counter = 0
    prev_trailing_space = False

    def is_non_mergeable_header(s: str) -> bool:
        if re.match(r"^\d+\s*學年.*試題", s):
            return True
        if re.match(r"^第\s*\d+\s*題\s*[（(]", s):
            return True
        if re.match(r"^(?:答案|圖片)[：:]\s*(?:○|✕|×|\([A-D]\))?$", s):
            return True
        if s.startswith("📑"):
            return True
        if re.match(r"^第\s*[一二三四五六七八九十\d]+\s*週", s):
            # 僅當左括號尚未閉合（例如跨行日期 `（11/30～12/0` + `4）`）時允許續行合併
            return s.count("（") <= s.count("）")
        return False

    def is_structural_start(s: str) -> bool:
        return bool(
            re.match(
                r"^(?:"
                r"第\s*[一二三四五六七八九十\d]+\s*週"
                r"|第\s*\d+\s*題\s*[（(]"
                r"|\([A-D]\)"
                r"|\(\d+\)"
                r"|\d+\.\s+第[十一二三四五六七八九十\d]+週"
                r"|📑"
                r"|本文件"
                r"|(?:題目|圖片|答案|解析|教學單元|學習重點)[：:]"
                r")",
                s,
            )
        )

    for page in doc:
        page_dict = page.get_text("dict")
        blocks = sorted(
            page_dict.get("blocks", []),
            key=lambda b: (round(b["bbox"][1], 1), round(b["bbox"][0], 1)),
        )
        for b in blocks:
            if b.get("type") == 1:
                bw = b["bbox"][2] - b["bbox"][0]
                bh = b["bbox"][3] - b["bbox"][1]
                img_bytes = b.get("image")
                # 排除頁面標題小圖示（13pt）、水平分隔線（453x3）與圖內重疊小圖示（如 73.7pt）
                if bw < 120 or bh < 40 or not img_bytes:
                    continue
                img_counter += 1
                ext_raw = str(b.get("ext", "png")).lower()
                if ext_raw == "jpeg":
                    ext_raw = "jpg"
                media_key = f"pdf/image{img_counter}.{ext_raw}"
                embedded_media_bytes[media_key] = (f".{ext_raw}", img_bytes)
                items.append({"text": "", "links": [], "images": [media_key], "is_list": True})
                prev_trailing_space = False
            elif b.get("type") == 0:
                for line in b.get("lines", []):
                    raw = "".join(span.get("text", "") for span in line.get("spans", []))
                    txt = raw.strip()
                    if not txt:
                        continue
                    trailing_space = raw.endswith(" ")

                    m_bul = re.match(r"^([●○■•])\s*(.*)$", txt)
                    has_bullet = bool(m_bul)
                    clean_txt = m_bul.group(2).strip() if m_bul else txt
                    if not clean_txt:
                        continue

                    start_new = (
                        not items
                        or bool(items[-1]["images"])
                        or has_bullet
                        or is_structural_start(clean_txt)
                        or is_non_mergeable_header(items[-1]["text"])
                    )
                    if start_new:
                        items.append({"text": clean_txt, "links": [], "images": [], "is_list": has_bullet})
                    else:
                        prev_txt = items[-1]["text"]
                        joiner = (
                            " "
                            if (
                                prev_trailing_space
                                and prev_txt
                                and clean_txt
                                and (prev_txt[-1].isascii() or clean_txt[0].isascii())
                            )
                            else ""
                        )
                        items[-1]["text"] = prev_txt + joiner + clean_txt
                    prev_trailing_space = trailing_space

    return items, embedded_media_bytes


def parse_pdf(path: Path, subject: str, subject_label: str, local_map: Dict[str, str], warnings: List[str]) -> Dict[str, Any]:
    if fitz is None:
        raise RuntimeError("需要 PyMuPDF (fitz) 才能解析 PDF 檔案，請先安裝 pymupdf。")

    with fitz.open(str(path)) as probe_doc:
        preview_text = "\n".join(probe_doc[i].get_text() for i in range(min(3, len(probe_doc))))
    if re.search(r"第\s*\d+\s*題\s*[（(](?:是非題|選擇題|應用題|計算題|填充題|填空題)[）)]", preview_text):
        items, embedded_media = extract_math_pdf_items(path)
        return _parse_structured_items(path, subject, subject_label, items, embedded_media, local_map, warnings)

    entries = extract_pdf_stream(path, subject)

    doc_title = ""
    weeks: List[Dict[str, Any]] = []
    current_week: Optional[Dict[str, Any]] = None
    current_section: Optional[Dict[str, Any]] = None
    current_context: Optional[Dict[str, Any]] = None
    current_q: Optional[Dict[str, Any]] = None

    in_toc_block = False
    in_context_body = False
    in_answer_mode = False
    in_exp_mode = False
    in_rubric_mode = False

    ctx_intro_lines: List[str] = []
    ctx_excerpt_lines: List[str] = []
    ctx_in_excerpt = False
    ctx_range: Optional[Tuple[int, int]] = None

    stem_chunks: List[str] = []
    ans_chunks: List[str] = []
    rubric_lines: List[str] = []
    week_fig_counter = 0

    def finalize_context() -> None:
        nonlocal current_context, in_context_body, ctx_intro_lines, ctx_excerpt_lines, ctx_in_excerpt, ctx_range
        if current_context is None or not in_context_body:
            return
        current_context["intro"] = "\n".join(ctx_intro_lines).strip()
        current_context["excerpt"] = "\n".join(ctx_excerpt_lines).strip()
        in_context_body = False
        ctx_intro_lines = []
        ctx_excerpt_lines = []
        ctx_in_excerpt = False

    def finalize_question() -> None:
        nonlocal current_q, stem_chunks, ans_chunks, rubric_lines, in_answer_mode, in_rubric_mode
        if current_q is None:
            return

        stem = "\n".join(c for c in stem_chunks if c).strip()
        ans_raw = "\n".join(c for c in ans_chunks if c).strip()
        q_type = current_q["type"]

        if q_type == "choice":
            prompt, options = split_options_from_stem(stem)
            current_q["prompt"] = prompt
            current_q["options"] = options
        elif q_type == "true_false":
            current_q["prompt"] = stem
        else:
            prompt, material, sub_qs, bullets, stances, stance_prompt = split_subquestions_and_material(stem)
            current_q["prompt"] = prompt
            current_q["material"] = material
            current_q["subQuestions"] = sub_qs
            current_q["bulletPrompts"] = bullets
            current_q["stances"] = stances
            current_q["stancePrompt"] = stance_prompt

        if q_type == "choice":
            m_ans = re.match(r"^[（(]?([A-D])[）)]?\s*(?:[。.]\s*)?(.*)$", ans_raw, re.DOTALL)
            if m_ans:
                current_q["answer"] = m_ans.group(1)
                current_q["explanation"] = m_ans.group(2).strip()
            else:
                current_q["answerText"] = ans_raw
        elif q_type == "true_false":
            m_tf = re.match(r"^([○◯O×✕X✗✘])[。.]?\s*(.*)$", ans_raw, re.DOTALL)
            if m_tf:
                current_q["answer"] = normalize_tf_answer(m_tf.group(1))
                current_q["explanation"] = m_tf.group(2).strip()
            else:
                current_q["answer"] = normalize_tf_answer(ans_raw)
        else:
            # 應用題答案中可能包含內嵌「評分要點：...」或「評分規準：...」
            clean_ans_lines: List[str] = []
            extra_rubric: List[str] = []
            hit_rubric_inline = False
            for ln in ans_raw.splitlines():
                s = ln.strip()
                if re.match(r"^[●•\-－]?\s*評分(?:要點|規準)[：:]?", s):
                    hit_rubric_inline = True
                    extra_rubric.append(s)
                elif hit_rubric_inline:
                    extra_rubric.append(s)
                else:
                    s_clean = re.sub(r"^-\s+(?=參考範例[：:])", "", s)
                    clean_ans_lines.append(s_clean)
            current_q["answerText"] = "\n".join(clean_ans_lines).strip()
            all_rubric_lines = extra_rubric + rubric_lines
            current_q["rubric"] = parse_rubric_entries(all_rubric_lines)

        if q_type == "choice" and current_week is not None:
            check_choice_consistency(
                subject_label,
                current_week["weekNumber"],
                current_q["number"],
                current_q["answer"],
                current_q["explanation"],
                warnings,
            )

        current_q = None
        stem_chunks = []
        ans_chunks = []
        rubric_lines = []
        in_answer_mode = False
        in_rubric_mode = False

    for ent in entries:
        # 圖片區塊處理
        if ent["kind"] == "image":
            temp_path: Path = ent["temp_path"]
            if current_week is not None:
                week_fig_counter += 1
                final_name = f"w{current_week['weekNumber']}_fig{week_fig_counter}.{ent['ext']}"
                final_path = temp_path.parent / final_name
                if final_path.exists():
                    final_path.unlink()
                temp_path.rename(final_path)
                fig_obj = {
                    "id": f"w{current_week['weekNumber']}_fig{week_fig_counter}",
                    "caption": (current_context["title"].strip("【】") if current_context else f"第 {current_week['weekNumber']} 週配圖"),
                    "src": f"assets/images/{subject}/{final_name}",
                    "driveUrl": "",
                    "sourceNote": "",
                }
                if in_context_body and current_context is not None:
                    current_context["figures"].append(fig_obj)
                elif current_q is not None:
                    current_q["figures"].append(fig_obj)
                elif current_context is not None:
                    current_context["figures"].append(fig_obj)
            else:
                temp_path.unlink(missing_ok=True)
            continue

        txt = ent["text"].strip()
        if not txt:
            continue

        # 忽略頁首目錄與班級座號列
        if txt == "各週目錄與試題導覽":
            in_toc_block = True
            continue
        if in_toc_block:
            if re.match(r"^[●•]\s*【第\s*\d+\s*週", txt):
                continue
            in_toc_block = False
        if txt.startswith("班級："):
            continue

        # 檔首標題
        if current_week is None:
            m_wk_head = re.match(r"^第\s*([一二三四五六七八九十\d]+)\s*週\s*[：:]\s*(.+)$", txt)
            if not m_wk_head:
                if not doc_title:
                    doc_title = txt
                continue

        # 週次標題
        m_wk = re.match(r"^第\s*([一二三四五六七八九十\d]+)\s*週\s*[：:]\s*(.+)$", txt)
        if m_wk:
            finalize_question()
            finalize_context()
            wk_num = parse_cn_or_int(m_wk.group(1))
            if wk_num is None:
                continue
            current_week = {
                "weekNumber": wk_num,
                "weekKey": str(wk_num),
                "weekLabel": f"第 {wk_num} 週",
                "title": m_wk.group(2).strip(),
                "schedule": "",
                "goals": "",
                "sections": [],
                "contexts": [],
                "questions": [],
            }
            weeks.append(current_week)
            current_section = None
            current_context = None
            ctx_range = None
            week_fig_counter = 0
            continue

        if current_week is None:
            continue

        # 教學進度與評量目標
        if current_q is None and txt.startswith("教學進度："):
            current_week["schedule"] = txt[len("教學進度：") :].strip()
            continue
        if current_q is None and (txt.startswith("評量目標：") or txt.startswith("核心情境綱要：")):
            current_week["goals"] = re.sub(r"^(?:評量目標|核心情境綱要)：\s*", "", txt).strip()
            continue

        # 大題標題
        m_sec = re.match(r"^([壹貳參肆伍陸])、\s*(.+)$", txt)
        if m_sec:
            finalize_question()
            finalize_context()
            current_context = None
            ctx_range = None
            sec_title, score_info = split_score_info(m_sec.group(2))
            sec_idx = len(current_week["sections"]) + 1
            sec = {
                "id": f"w{current_week['weekNumber']}_sec{sec_idx}",
                "label": m_sec.group(1),
                "title": sec_title,
                "scoreInfo": score_info,
                "defaultType": infer_section_type(sec_title),
            }
            current_week["sections"].append(sec)
            current_section = sec
            continue

        # 情境區塊標題
        m_ctx = re.match(r"^【情境[一二三四五六七八九十\d]+[：:].+?】$", txt)
        if m_ctx:
            finalize_question()
            finalize_context()
            ctx_idx = len(current_week["contexts"]) + 1
            current_context = {
                "id": f"w{current_week['weekNumber']}_ctx{ctx_idx}",
                "sectionId": current_section["id"] if current_section else "",
                "title": txt,
                "intro": "",
                "excerptTitle": "",
                "excerpt": "",
                "figures": [],
                "_assigned_count": 0,
                "_expected_count": None,
            }
            current_week["contexts"].append(current_context)
            in_context_body = True
            ctx_in_excerpt = False
            ctx_intro_lines = []
            ctx_excerpt_lines = []
            ctx_range = None
            continue

        # 題目開頭（含修復 Google Docs PDF `7. 1. （ ）...`、`4. （ ）...`、`題目 7：...`、`16. 標題（15 分）`）
        m_q_mc = re.match(r"^(?:\d+\.\s*){1,2}[（(]\s*[）)]\s*(.+)$", txt)
        m_q_app = re.match(r"^題目\s*(\d+)\s*[：:]\s*(.+?)(?:[（(](\d+)\s*分[）)])?$", txt)
        m_q_dx = re.match(r"^(\d+)\.\s*【(.+?)】(?:[（(](\d+)\s*分[）)])?(.*)$", txt)
        m_q_num_pts = re.match(r"^(\d+)\.\s*(.+?)\s*[（(](\d+)\s*分[）)]\s*$", txt)

        if m_q_mc or m_q_app or m_q_dx or m_q_num_pts:
            finalize_question()
            if in_context_body:
                finalize_context()

            if current_section is None:
                sec = {
                    "id": f"w{current_week['weekNumber']}_sec1",
                    "label": "壹",
                    "title": "試題評量",
                    "scoreInfo": "",
                    "defaultType": "choice",
                }
                current_week["sections"].append(sec)
                current_section = sec

            q_pts: Optional[int] = None
            inline_rest = ""
            q_type = current_section["defaultType"]
            if m_q_mc:
                raw_after_paren = m_q_mc.group(1).strip()
                if q_type == "true_false" and len(raw_after_paren) > 16:
                    q_tag = "是非判斷"
                    inline_rest = raw_after_paren
                else:
                    q_tag = raw_after_paren
            elif m_q_app:
                q_tag = m_q_app.group(2).strip()
                q_pts = int(m_q_app.group(3)) if m_q_app.group(3) else None
            elif m_q_dx:
                q_tag = m_q_dx.group(2).strip()
                q_pts = int(m_q_dx.group(3)) if m_q_dx.group(3) else None
                inline_rest = m_q_dx.group(4).strip()
            else:
                q_tag = m_q_num_pts.group(2).strip()  # type: ignore[union-attr]
                q_pts = int(m_q_num_pts.group(3))  # type: ignore[union-attr]

            if q_pts is None:
                q_pts = extract_points_from_score_info(current_section["scoreInfo"])

            q_num = len(current_week["questions"]) + 1

            # 判斷題目是否隸屬於當前情境
            assigned_ctx_id: Optional[str] = None
            if current_context is not None and current_context["sectionId"] == current_section["id"]:
                exp_cnt = current_context.get("_expected_count")
                if exp_cnt is not None:
                    if current_context["_assigned_count"] < exp_cnt:
                        assigned_ctx_id = current_context["id"]
                        current_context["_assigned_count"] += 1
                elif current_context["figures"]:
                    # 含插圖的情境三僅在題目初期（或最多前 2 題讀圖題）掛載，避免後續獨立企劃與思辨題重複顯示圖片
                    if current_context["_assigned_count"] < 2:
                        assigned_ctx_id = current_context["id"]
                        current_context["_assigned_count"] += 1

            current_q = {
                "id": f"{subject}_w{current_week['weekNumber']}_q{q_num}",
                "number": q_num,
                "displayNumber": str(q_num),
                "sectionId": current_section["id"],
                "contextId": assigned_ctx_id,
                "type": q_type,
                "points": q_pts,
                "tag": q_tag,
                "prompt": "",
                "material": "",
                "subQuestions": [],
                "bulletPrompts": [],
                "stances": [],
                "stancePrompt": "",
                "figures": [],
                "options": [],
                "answer": "",
                "answerText": "",
                "steps": [],
                "explanation": "",
                "rubric": [],
            }
            current_week["questions"].append(current_q)
            if inline_rest:
                stem_chunks.append(inline_rest)
            continue

        # 情境內容累積
        if in_context_body and current_context is not None:
            m_rng = re.search(r"回答第\s*(\d+)\s*[～~-]\s*(\d+)\s*題|判斷第\s*(\d+)\s*[～~-]\s*(\d+)\s*題", txt)
            if m_rng:
                a = int(m_rng.group(1) or m_rng.group(3))
                b = int(m_rng.group(2) or m_rng.group(4))
                current_context["_expected_count"] = (b - a + 1)

            if re.match(r"^(?:捷運導覽摺頁節錄|資訊閱讀站|文化局宣導文宣節錄|時事焦點|展板摘錄|藝文快訊|展板資料|政策閱讀站|時事閱讀站)[：:]", txt):
                current_context["excerptTitle"] = txt
                ctx_in_excerpt = True
            elif ctx_in_excerpt:
                ctx_excerpt_lines.append(txt)
            else:
                ctx_intro_lines.append(txt)
            continue

        if current_q is None:
            continue

        # 題目答案／解析／評分規準
        if txt.startswith("【答案與解析】：") or txt.startswith("【答案與評分規準】：") or txt.startswith("【答案與解析】") or txt.startswith("【答案與評分規準】"):
            in_answer_mode = True
            in_rubric_mode = False
            rest = re.sub(r"^【答案與(?:解析|評分規準)】[：:]?\s*", "", txt)
            if rest:
                ans_chunks.append(rest)
            continue

        if re.match(r"^[●•\-－]?\s*評分(?:規準|要點)[：:]?", txt):
            in_answer_mode = False
            in_rubric_mode = True
            rest = re.sub(r"^[●•\-－]?\s*評分(?:規準|要點)[：:]?\s*", "", txt)
            if rest:
                rubric_lines.append(rest)
            continue

        if in_rubric_mode:
            rubric_lines.append(txt)
        elif in_answer_mode:
            clean_ans_line = re.sub(r"^[•●·]\s*", "", txt) if current_q.get("_math_fmt") else txt
            if clean_ans_line:
                ans_chunks.append(clean_ans_line)
        else:
            stem_chunks.append(txt)

    finalize_question()
    finalize_context()

    # 清理暫存欄位、依實際順序重編題號，並二度確認含圖情境只綁定確實參考圖表的題目
    for wk in weeks:
        ctx_by_id = {c["id"]: c for c in wk["contexts"]}
        for c in wk["contexts"]:
            c.pop("_assigned_count", None)
            c.pop("_expected_count", None)
        for idx, q in enumerate(wk["questions"], start=1):
            q["number"] = idx
            q["displayNumber"] = str(idx)
            q["id"] = f"{subject}_w{wk['weekNumber']}_q{idx}"
            if q["contextId"] and q["contextId"] in ctx_by_id:
                ctx = ctx_by_id[q["contextId"]]
                if ctx.get("figures") and not ctx.get("excerpt"):
                    # 確保沒提及圖片/現場的題目不會誤掛配圖
                    combined_txt = (q.get("tag") or "") + " " + q["prompt"] + " " + " ".join(s["text"] for s in q["subQuestions"])
                    if not any(k in combined_txt for k in ("圖", "現場", "舞台", "舞臺", "觀眾", "造型", "造形", "畫面")):
                        q["contextId"] = None

    return {
        "subject": subject,
        "subjectLabel": subject_label,
        "title": doc_title or f"115學年-1 每週時事{subject_label}試題",
        "subtitle": "",
        "sourceFiles": [path.name],
        "updatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "metaNotes": [],
        "weeks": weeks,
    }


# ==============================================================================
# Markdown 解析器（適用於數學科或未來任何 .md 試題檔）
# ==============================================================================
def parse_markdown(path: Path, subject: str, subject_label: str, local_map: Dict[str, str], warnings: List[str]) -> Dict[str, Any]:
    lines = path.read_text(encoding="utf-8").splitlines()
    doc_title = ""
    weeks: List[Dict[str, Any]] = []
    current_week: Optional[Dict[str, Any]] = None
    current_section: Optional[Dict[str, Any]] = None
    current_context: Optional[Dict[str, Any]] = None
    current_q: Optional[Dict[str, Any]] = None

    mode = "meta"  # meta | context | stem | answer | steps | explanation | rubric
    ctx_lines: List[str] = []
    stem_lines: List[str] = []
    ans_lines: List[str] = []
    step_lines: List[str] = []
    exp_lines: List[str] = []
    rubric_lines: List[str] = []
    week_fig_counter = 0

    def finalize_context() -> None:
        nonlocal current_context, ctx_lines
        if current_context is not None and ctx_lines:
            current_context["excerpt"] = "\n".join(ctx_lines).strip()
            ctx_lines = []

    def finalize_question() -> None:
        nonlocal current_q, stem_lines, ans_lines, step_lines, exp_lines, rubric_lines, mode
        if current_q is None:
            return
        stem = "\n".join(stem_lines).strip()
        ans_raw = "\n".join(ans_lines).strip()
        exp_raw = "\n".join(exp_lines).strip()

        if current_q["type"] == "choice":
            prompt, options = split_options_from_stem(stem)
            current_q["prompt"] = prompt
            current_q["options"] = options
            m_ans = re.match(r"^[（(]?([A-D])[）)]?\s*(.*)$", ans_raw, re.DOTALL)
            if m_ans:
                current_q["answer"] = m_ans.group(1)
                if m_ans.group(2).strip() and not exp_raw:
                    exp_raw = m_ans.group(2).strip()
            else:
                current_q["answerText"] = ans_raw
        elif current_q["type"] == "true_false":
            current_q["prompt"] = stem
            current_q["answer"] = normalize_tf_answer(ans_raw)
        else:
            prompt, material, sub_qs, bullets, stances, stance_prompt = split_subquestions_and_material(stem)
            current_q["prompt"] = prompt
            current_q["material"] = material
            current_q["subQuestions"] = sub_qs
            current_q["bulletPrompts"] = bullets
            current_q["stances"] = stances
            current_q["stancePrompt"] = stance_prompt
            current_q["answerText"] = ans_raw

        clean_steps = [re.sub(r"^(?:\d+\.\s*|[-•]\s*)", "", s.strip()) for s in step_lines if s.strip()]
        current_q["steps"] = clean_steps
        current_q["explanation"] = exp_raw
        current_q["rubric"] = parse_rubric_entries(rubric_lines)

        if current_q["type"] == "choice" and current_week is not None:
            check_choice_consistency(subject_label, current_week["weekNumber"], current_q["number"], current_q["answer"], exp_raw, warnings)

        current_q = None
        stem_lines = []
        ans_lines = []
        step_lines = []
        exp_lines = []
        rubric_lines = []
        mode = "stem"

    for raw in lines:
        s = raw.strip()

        if s.startswith("# ") and current_week is None:
            doc_title = s[2:].strip()
            continue

        m_wk = re.match(r"^##\s*第\s*([一二三四五六七八九十\d]+)\s*週\s*[：:]\s*(.+)$", s)
        if m_wk:
            finalize_question()
            finalize_context()
            wk_num = parse_cn_or_int(m_wk.group(1))
            if wk_num is None:
                continue
            current_week = {
                "weekNumber": wk_num,
                "weekKey": str(wk_num),
                "weekLabel": f"第 {wk_num} 週",
                "title": m_wk.group(2).strip(),
                "schedule": "",
                "goals": "",
                "sections": [],
                "contexts": [],
                "questions": [],
            }
            weeks.append(current_week)
            current_section = None
            current_context = None
            week_fig_counter = 0
            mode = "meta"
            continue

        if current_week is None:
            continue

        if current_q is None and re.match(r"^-?\s*教學進度[：:]", s):
            current_week["schedule"] = re.sub(r"^-?\s*教學進度[：:]\s*", "", s)
            continue
        if current_q is None and re.match(r"^-?\s*(?:評量目標|核心情境綱要)[：:]", s):
            current_week["goals"] = re.sub(r"^-?\s*(?:評量目標|核心情境綱要)[：:]\s*", "", s)
            continue

        m_sec = re.match(r"^###\s*([壹貳參肆伍陸])、\s*(.+)$", s)
        if m_sec:
            finalize_question()
            finalize_context()
            current_context = None
            sec_title, score_info = split_score_info(m_sec.group(2))
            sec_idx = len(current_week["sections"]) + 1
            current_section = {
                "id": f"w{current_week['weekNumber']}_sec{sec_idx}",
                "label": m_sec.group(1),
                "title": sec_title,
                "scoreInfo": score_info,
                "defaultType": infer_section_type(sec_title),
            }
            current_week["sections"].append(current_section)
            mode = "meta"
            continue

        m_ctx = re.match(r"^####\s*(【.+】)$", s)
        if m_ctx:
            finalize_question()
            finalize_context()
            ctx_idx = len(current_week["contexts"]) + 1
            current_context = {
                "id": f"w{current_week['weekNumber']}_ctx{ctx_idx}",
                "sectionId": current_section["id"] if current_section else "",
                "title": m_ctx.group(1),
                "intro": "",
                "excerptTitle": "",
                "excerpt": "",
                "figures": [],
            }
            current_week["contexts"].append(current_context)
            mode = "context"
            continue

        m_q = re.match(r"^(\d+)\.\s*【(.+?)】(?:[（(](\d+)\s*分[）)])?(.*)$", s)
        if m_q:
            finalize_question()
            if mode == "context":
                finalize_context()
            if current_section is None:
                current_section = {
                    "id": f"w{current_week['weekNumber']}_sec1",
                    "label": "壹",
                    "title": "試題評量",
                    "scoreInfo": "",
                    "defaultType": "applied",
                }
                current_week["sections"].append(current_section)

            q_pts = int(m_q.group(3)) if m_q.group(3) else extract_points_from_score_info(current_section["scoreInfo"])
            q_num = len(current_week["questions"]) + 1
            ctx_id = current_context["id"] if (current_context and current_context["sectionId"] == current_section["id"]) else None
            current_q = {
                "id": f"{subject}_w{current_week['weekNumber']}_q{q_num}",
                "number": q_num,
                "displayNumber": str(q_num),
                "sectionId": current_section["id"],
                "contextId": ctx_id,
                "type": current_section["defaultType"],
                "points": q_pts,
                "tag": m_q.group(2).strip(),
                "prompt": "",
                "material": "",
                "subQuestions": [],
                "bulletPrompts": [],
                "stances": [],
                "stancePrompt": "",
                "figures": [],
                "options": [],
                "answer": "",
                "answerText": "",
                "steps": [],
                "explanation": "",
                "rubric": [],
            }
            current_week["questions"].append(current_q)
            if m_q.group(4).strip():
                stem_lines.append(m_q.group(4).strip())
            mode = "stem"
            continue

        # Markdown 圖片語法 ![說明](路徑)
        m_img = re.match(r"^!\[(.*?)\]\((.+?)\)$", s)
        if m_img and current_week is not None:
            week_fig_counter += 1
            img_ref = m_img.group(2).strip()
            img_name = Path(img_ref).name
            src = local_map.get(img_name) or local_map.get(Path(img_ref).stem) or ""
            fig_obj = {
                "id": f"w{current_week['weekNumber']}_fig{week_fig_counter}",
                "caption": m_img.group(1).strip() or f"第 {current_week['weekNumber']} 週配圖",
                "src": src,
                "driveUrl": "",
                "sourceNote": "",
            }
            if mode == "context" and current_context is not None:
                current_context["figures"].append(fig_obj)
            elif current_q is not None:
                current_q["figures"].append(fig_obj)
            continue

        if mode == "context":
            if s:
                ctx_lines.append(s)
            continue

        if current_q is None:
            continue

        if re.match(r"^答案[：:]", s):
            mode = "answer"
            rest = re.sub(r"^答案[：:]\s*", "", s)
            if rest:
                ans_lines.append(rest)
        elif re.match(r"^步驟[：:]", s):
            mode = "steps"
            rest = re.sub(r"^步驟[：:]\s*", "", s)
            if rest:
                step_lines.append(rest)
        elif re.match(r"^解析[：:]", s):
            mode = "explanation"
            rest = re.sub(r"^解析[：:]\s*", "", s)
            if rest:
                exp_lines.append(rest)
        elif re.match(r"^評分(?:規準|要點)[：:]", s):
            mode = "rubric"
            rest = re.sub(r"^評分(?:規準|要點)[：:]\s*", "", s)
            if rest:
                rubric_lines.append(rest)
        else:
            if not s:
                continue
            if mode == "answer":
                ans_lines.append(s)
            elif mode == "steps":
                step_lines.append(s)
            elif mode == "explanation":
                exp_lines.append(s)
            elif mode == "rubric":
                rubric_lines.append(s)
            else:
                stem_lines.append(s)

    finalize_question()
    finalize_context()

    return {
        "subject": subject,
        "subjectLabel": subject_label,
        "title": doc_title or f"115學年-1 每週時事{subject_label}試題",
        "subtitle": "",
        "sourceFiles": [path.name],
        "updatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "metaNotes": [],
        "weeks": weeks,
    }


SECTION_CN_LABELS_FULL = ["壹", "貳", "參", "肆", "伍", "陸", "柒", "捌", "玖", "拾"]


def merge_week_variants(
    subject: str,
    base_wk: Optional[Dict[str, Any]],
    adv_wk: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """將同一週次的基礎試卷與進階補充試卷合併為單一週次（基礎段落優先，進階段落接續並加上（進階）標示）。"""
    if base_wk is not None and adv_wk is None:
        for idx, q in enumerate(base_wk.get("questions", []), start=1):
            q["number"] = idx
            q["displayNumber"] = str(idx)
            q["id"] = f"{subject}_w{base_wk['weekNumber']}_q{idx}"
            for fig in q.get("figures", []):
                if fig.get("caption"):
                    fig["caption"] = re.sub(
                        r"(第\d+週(?:（進階）)?\s*第)\d+(題)",
                        rf"\g<1>{idx}\g<2>",
                        fig["caption"],
                    )
        return base_wk

    src_list = [w for w in (base_wk, adv_wk) if w is not None]
    primary = src_list[0]
    wk_num = primary["weekNumber"]
    merged: Dict[str, Any] = {
        "weekNumber": wk_num,
        "weekKey": str(wk_num),
        "weekLabel": f"第 {wk_num} 週",
        "title": primary["title"],
        "schedule": primary.get("schedule", ""),
        "goals": primary.get("goals", ""),
        "sections": [],
        "contexts": [],
        "questions": [],
    }

    if base_wk is not None and adv_wk is not None:
        adv_goals = (adv_wk.get("goals") or "").strip()
        if adv_goals and adv_goals not in merged["goals"]:
            merged["goals"] = f"{merged['goals']}\n【進階深化】{adv_goals}".strip()

    fig_counter = 0
    q_counter = 0

    for idx_part, part in enumerate(src_list):
        is_adv_part = (base_wk is not None and idx_part == 1)
        sec_map: Dict[str, str] = {}
        for sec in part.get("sections", []):
            new_sec_idx = len(merged["sections"]) + 1
            new_sec_id = f"w{wk_num}_sec{new_sec_idx}"
            sec_map[sec["id"]] = new_sec_id
            sec_copy = dict(sec)
            sec_copy["id"] = new_sec_id
            sec_copy["label"] = (
                SECTION_CN_LABELS_FULL[new_sec_idx - 1]
                if new_sec_idx <= len(SECTION_CN_LABELS_FULL)
                else str(new_sec_idx)
            )
            if is_adv_part and not sec_copy["title"].endswith("（進階）"):
                sec_copy["title"] = f"{sec_copy['title']}（進階）"
            merged["sections"].append(sec_copy)

        ctx_map: Dict[str, str] = {}
        for ctx in part.get("contexts", []):
            new_ctx_idx = len(merged["contexts"]) + 1
            new_ctx_id = f"w{wk_num}_ctx{new_ctx_idx}"
            ctx_map[ctx["id"]] = new_ctx_id
            ctx_copy = dict(ctx)
            ctx_copy["id"] = new_ctx_id
            if ctx_copy.get("sectionId") in sec_map:
                ctx_copy["sectionId"] = sec_map[ctx_copy["sectionId"]]
            new_figs = []
            for fig in ctx_copy.get("figures", []):
                fig_counter += 1
                f_copy = dict(fig)
                f_copy["id"] = f"w{wk_num}_fig{fig_counter}"
                new_figs.append(f_copy)
            ctx_copy["figures"] = new_figs
            merged["contexts"].append(ctx_copy)

        for q in part.get("questions", []):
            q_counter += 1
            q_copy = dict(q)
            q_copy["number"] = q_counter
            q_copy["displayNumber"] = str(q_counter)
            q_copy["id"] = f"{subject}_w{wk_num}_q{q_counter}"
            if q_copy.get("sectionId") in sec_map:
                q_copy["sectionId"] = sec_map[q_copy["sectionId"]]
            if q_copy.get("contextId") and q_copy["contextId"] in ctx_map:
                q_copy["contextId"] = ctx_map[q_copy["contextId"]]
            new_q_figs = []
            for fig in q_copy.get("figures", []):
                fig_counter += 1
                f_copy = dict(fig)
                f_copy["id"] = f"w{wk_num}_fig{fig_counter}"
                if f_copy.get("caption"):
                    f_copy["caption"] = re.sub(
                        r"(第\d+週(?:（進階）)?\s*第)\d+(題)",
                        rf"\g<1>{q_counter}\g<2>",
                        f_copy["caption"],
                    )
                new_q_figs.append(f_copy)
            q_copy["figures"] = new_q_figs
            merged["questions"].append(q_copy)

    return merged


def merge_subject_docs(subject: str, subject_label: str, default_title: str, docs: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not docs:
        return {
            "subject": subject,
            "subjectLabel": subject_label,
            "title": default_title,
            "subtitle": "尚未匯入試題檔案，請將 .docx / .pdf / .md 放入對應科目資料夾後執行更新。",
            "sourceFiles": [],
            "updatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
            "metaNotes": [],
            "weeks": [],
        }

    base_by_wk: Dict[int, Dict[str, Any]] = {}
    adv_by_wk: Dict[int, Dict[str, Any]] = {}
    source_files: List[str] = []
    meta_notes: List[Dict[str, Any]] = []
    title = docs[0].get("title") or default_title
    subtitle = docs[0].get("subtitle") or ""

    for d in docs:
        source_files.extend(d.get("sourceFiles", []))
        meta_notes.extend(d.get("metaNotes", []))
        for wk in d.get("weeks", []):
            if wk.get("questions"):
                wk_num = int(wk["weekNumber"])
                wk_key = str(wk.get("weekKey") or wk_num)
                if wk_key == str(wk_num):
                    base_by_wk[wk_num] = wk
                else:
                    adv_by_wk[wk_num] = wk

    sorted_weeks = [
        merge_week_variants(subject, base_by_wk.get(wk_num), adv_by_wk.get(wk_num))
        for wk_num in sorted(set(base_by_wk) | set(adv_by_wk))
    ]
    return {
        "subject": subject,
        "subjectLabel": subject_label,
        "title": title,
        "subtitle": subtitle,
        "sourceFiles": source_files,
        "updatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "metaNotes": meta_notes,
        "weeks": sorted_weeks,
    }


def build_all() -> int:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    warnings: List[str] = []
    manifest_subjects: Dict[str, Any] = {}

    print("============================================================")
    print("  115學年-1 形成性評量試題建置工具 (CLA Build Engine)")
    print("============================================================")

    for subject, label, default_title in SUBJECTS:
        subj_dir = SOURCES_DIR / subject
        subj_dir.mkdir(parents=True, exist_ok=True)
        local_map = sync_local_images(subject)

        files = sorted(
            p for p in subj_dir.iterdir()
            if p.is_file()
            and not p.name.startswith(("_", ".", "~$"))
            and p.suffix.lower() in {".docx", ".pdf", ".md", ".json"}
        )

        parsed_docs: List[Dict[str, Any]] = []
        for f in files:
            ext = f.suffix.lower()
            try:
                if ext == ".docx":
                    parsed_docs.append(parse_docx(f, subject, label, local_map, warnings))
                elif ext == ".pdf":
                    parsed_docs.append(parse_pdf(f, subject, label, local_map, warnings))
                elif ext == ".md":
                    parsed_docs.append(parse_markdown(f, subject, label, local_map, warnings))
                elif ext == ".json":
                    data = json.loads(f.read_text(encoding="utf-8"))
                    data.setdefault("sourceFiles", [f.name])
                    parsed_docs.append(data)
            except Exception as exc:
                warnings.append(f"[{label}] 解析檔案 {f.name} 失敗：{exc}")
                raise

        merged = merge_subject_docs(subject, label, default_title, parsed_docs)
        out_json = DATA_DIR / f"{subject}.json"
        out_json.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")

        weeks = merged.get("weeks", [])
        total_q = sum(len(w.get("questions", [])) for w in weeks)
        distinct_weeks = len({w["weekNumber"] for w in weeks})
        manifest_subjects[subject] = {
            "subject": subject,
            "label": label,
            "title": merged.get("title", default_title),
            "totalWeeks": distinct_weeks,
            "totalSets": len(weeks),
            "totalQuestions": total_q,
            "sourceFiles": merged.get("sourceFiles", []),
            "updatedAt": merged.get("updatedAt"),
            "weeks": [
                {
                    "weekNumber": w["weekNumber"],
                    "weekKey": str(w.get("weekKey") or w["weekNumber"]),
                    "weekLabel": w["weekLabel"],
                    "title": w["title"],
                    "schedule": w.get("schedule", ""),
                    "questionCount": len(w.get("questions", [])),
                }
                for w in weeks
            ],
        }

        week_summary = ", ".join(f"{w['weekLabel']}({len(w['questions'])}題)" for w in weeks) or "尚無試題"
        print(f"  [{label}] 來源檔：{len(files)} 份 | 週次：{distinct_weeks}（{len(weeks)} 份卷） | 總題數：{total_q} | {week_summary}")

    manifest = {
        "generatedAt": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "subjects": manifest_subjects,
    }
    (DATA_DIR / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if warnings:
        print("\n[提醒與資料檢核]")
        for w in warnings:
            print(f"  ! {w}")
    print("\n已完成資料建置：data/*.json 與 assets/images/ 已同步更新。")
    return 0


if __name__ == "__main__":
    sys.exit(build_all())

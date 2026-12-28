#!/usr/bin/env python3
"""
Weekly Automated Content Publisher for PlainSpeak IELTS Trainer.
Runs both locally (for initial Week 1 launch) and inside GitHub Actions every Monday at 08:00 CST.

What it does:
1. Reads weekly-automation/state.json and all queue_part*.json files.
2. Picks the next unpublished week (or creates a fresh curated weekly spotlight if queue is complete).
3. Writes target_dir/weekly-drops.js (merging all published weeks cleanly into PLAINSPEAK_DATA + setting PLAINSPEAK_WEEKLY).
4. Synthesizes US (en-US-JennyNeural) and UK (en-GB-SoniaNeural) MP3 audio for every new English line in the new week
   and merges those entries into target_dir/audio-manifest.js (skipping existing MP3s).
5. Updates weekly-automation/state.json so the next Monday publishes the next week automatically.
"""
import argparse
import asyncio
import hashlib
import json
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

import edge_tts

SCRIPT_DIR = Path(__file__).resolve().parent
CST = timezone(timedelta(hours=8))

VOICES = {
    "en-US": ("us", "en-US-JennyNeural"),
    "en-GB": ("uk", "en-GB-SoniaNeural"),
}


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def clean_for_tts(text: str) -> str:
    t = normalize_text(text)
    t = re.sub(r"\s*\+.*$", "", t).strip()
    t = re.sub(r"\s*\([^)]*\)", "", t).strip()
    t = t.replace(" / ", ", or ").replace("...", "").replace("____", "blank")
    t = re.sub(r"\s+", " ", t).strip(" ,")
    return t or normalize_text(text)


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]


def load_all_queue_packs() -> list[dict]:
    packs: list[dict] = []
    for p in sorted(SCRIPT_DIR.glob("queue_part*.json")):
        packs.extend(json.loads(p.read_text(encoding="utf-8")))
    packs.sort(key=lambda x: x["week"])
    return packs


def extract_pack_texts(pack: dict) -> list[str]:
    texts: set[str] = set()

    def add(s: str | None):
        if not s:
            return
        n = normalize_text(s)
        if n:
            texts.add(n)

    for c in pack.get("collocations", []):
        add(c.get("phrase"))
        add(re.sub(r"\+.*$", "", c.get("phrase", "")).strip())
        if c.get("blankSentence") and c.get("answer"):
            add(c["blankSentence"].replace("____", c["answer"]))
        for ex in c.get("examples", []):
            add(ex.get("en"))

    for row in pack.get("synonyms", []):
        # [cat, head, syns, zh, tags, example, note]
        head, syns = row[1], row[2]
        add(f"{head}: {', '.join(syns)}.")

    for d in pack.get("plainDrills", []):
        for v in d.get("versions", []):
            add(v.get("en"))

    sp = pack.get("speakingPrompt")
    if sp:
        add(sp.get("question"))
        for st in sp.get("starters", []):
            add(st)
        add(sp.get("modelPlain"))

    return sorted(texts)


async def synth_one(sem: asyncio.Semaphore, text: str, voice: str, out_path: Path) -> bool:
    if out_path.exists() and out_path.stat().st_size > 500:
        return True
    tts_str = clean_for_tts(text)
    async with sem:
        for attempt in range(3):
            try:
                comm = edge_tts.Communicate(tts_str, voice=voice)
                await comm.save(str(out_path))
                if out_path.exists() and out_path.stat().st_size > 500:
                    return True
            except Exception as e:
                if attempt == 2:
                    print(f"WARN TTS failed [{voice}] {text[:40]}: {e}", file=sys.stderr)
                await asyncio.sleep(0.8 * (attempt + 1))
    return False


def load_manifest_js(path: Path) -> dict:
    if not path.exists():
        return {"en-US": {}, "en-GB": {}}
    raw = path.read_text(encoding="utf-8").strip()
    prefix = "window.PLAINSPEAK_AUDIO_MAP ="
    if raw.startswith(prefix):
        raw = raw[len(prefix):].strip().rstrip(";")
    return json.loads(raw)


def save_manifest_js(path: Path, manifest: dict) -> None:
    content = (
        "window.PLAINSPEAK_AUDIO_MAP = "
        + json.dumps(manifest, ensure_ascii=False, separators=(",", ":"))
        + ";\n"
    )
    path.write_text(content, encoding="utf-8")


def write_weekly_drops_js(out_path: Path, version: str, published_packs: list[dict], history: list[dict], updated_at: str) -> None:
    payload = {
        "version": version,
        "updatedAt": updated_at,
        "scheduleNote": "每周一早 08:00 云端自动上新",
        "totalPublishedWeeks": len(published_packs),
        "history": history,
        "packs": published_packs,
    }
    js = (
        "(function () {\n"
        '  "use strict";\n'
        "  const D = window.PLAINSPEAK_DATA;\n"
        f"  const WEEKLY = {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))};\n"
        "  window.PLAINSPEAK_WEEKLY = WEEKLY;\n"
        "  if (!D) return;\n"
        "  const seenCol = new Set((D.collocations || []).map((c) => c.id));\n"
        "  const seenPlain = new Set((D.plainDrills || []).map((p) => p.id));\n"
        "  const seenSpk = new Set((D.speakingPrompts || []).map((s) => s.id));\n"
        "  const seenSyn = new Set((D.synonyms || []).map((s) => s.head.toLowerCase()));\n"
        "  (WEEKLY.packs || []).forEach((pack) => {\n"
        "    (pack.collocations || []).forEach((c) => {\n"
        "      if (!seenCol.has(c.id)) { seenCol.add(c.id); D.collocations.push(c); }\n"
        "    });\n"
        "    (pack.plainDrills || []).forEach((p) => {\n"
        "      if (!seenPlain.has(p.id)) { seenPlain.add(p.id); D.plainDrills.push(p); }\n"
        "    });\n"
        "    if (pack.speakingPrompt && !seenSpk.has(pack.speakingPrompt.id)) {\n"
        "      seenSpk.add(pack.speakingPrompt.id);\n"
        "      D.speakingPrompts.push(pack.speakingPrompt);\n"
        "    }\n"
        "    (pack.synonyms || []).forEach((row, idx) => {\n"
        "      const [cat, head, syns, zh, tags, example, note] = row;\n"
        "      if (seenSyn.has(head.toLowerCase())) return;\n"
        "      seenSyn.add(head.toLowerCase());\n"
        "      D.synonyms.push({\n"
        "        id: `w${String(pack.week).padStart(2, '0')}_syn_${idx + 1}`,\n"
        "        cat, head, syns, zh, tags, example, note,\n"
        "        audioLine: `${head}: ${syns.join(', ')}.`\n"
        "      });\n"
        "    });\n"
        "  });\n"
        "})();\n"
    )
    out_path.write_text(js, encoding="utf-8")


def compute_next_version(state: dict) -> tuple[str, int]:
    """Preserve current MAJOR.MINOR (e.g. v2.2.1 -> v2.2.2) instead of hardcoding v2.1.x."""
    cur_ver = str(state.get("version") or "v2.2.0").strip()
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)$", cur_ver)
    if m:
        major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
        next_patch = patch + 1
        return f"v{major}.{minor}.{next_patch}", next_patch
    next_patch = int(state.get("patchNumber", 0)) + 1
    return f"v2.2.{next_patch}", next_patch


async def run_update(target_dir: Path, bump_version: bool) -> dict:
    state_path = SCRIPT_DIR / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    all_packs = load_all_queue_packs()
    published_nums = set(state.get("publishedWeeks", []))

    next_pack = next((p for p in all_packs if p["week"] not in published_nums), None)
    now_dt = datetime.now(CST)
    now_cst_date = now_dt.strftime("%Y-%m-%d")
    now_cst_ts = now_dt.strftime("%Y-%m-%d %H:%M")

    if next_pack:
        published_nums.add(next_pack["week"])
        state["publishedWeeks"] = sorted(published_nums)
        if bump_version:
            new_ver, new_patch = compute_next_version(state)
            state["version"] = new_ver
            state["patchNumber"] = new_patch
        state["lastUpdated"] = now_cst_ts
        entry = {
            "week": next_pack["week"],
            "theme": next_pack["theme"],
            "summary": next_pack["summary"],
            "date": now_cst_date,
            "updatedAt": now_cst_ts,
            "version": state["version"],
            "stats": {
                "collocations": len(next_pack.get("collocations", [])),
                "synonyms": len(next_pack.get("synonyms", [])),
                "plainDrills": len(next_pack.get("plainDrills", [])),
                "speaking": 1 if next_pack.get("speakingPrompt") else 0,
            },
        }
        state.setdefault("history", []).insert(0, entry)
        print(f"Publishing Week {next_pack['week']}: {next_pack['theme']} ({state['version']} @ {now_cst_ts})")
    else:
        # Queue exhausted: rotate curated review spotlight cleanly without failing
        if bump_version:
            new_ver, new_patch = compute_next_version(state)
            state["version"] = new_ver
            state["patchNumber"] = new_patch
        state["lastUpdated"] = now_cst_ts
        rot_idx = int(state.get("patchNumber", 0)) % len(all_packs)
        spot = all_packs[rot_idx]
        state.setdefault("history", []).insert(0, {
            "week": len(state.get("history", [])) + 1,
            "theme": f"精选复盘特辑 · {spot['theme']}",
            "summary": "16 周主扩展包已全量开放，本周为你重点推荐本主题做深度复盘与脱敏巩固！",
            "date": now_cst_date,
            "updatedAt": now_cst_ts,
            "version": state["version"],
            "stats": {"collocations": 0, "synonyms": 0, "plainDrills": 0, "speaking": 0},
        })
        print(f"All {len(all_packs)} packs live; published review spotlight ({state['version']} @ {now_cst_ts})")

    published_packs = [p for p in all_packs if p["week"] in set(state["publishedWeeks"])]

    # Write weekly-drops.js
    write_weekly_drops_js(
        target_dir / "weekly-drops.js",
        state["version"],
        published_packs,
        state["history"][:12],
        state["lastUpdated"],
    )

    # Synthesize MP3 audio for all published packs (skips already-existing MP3s!)
    manifest_path = target_dir / "audio-manifest.js"
    manifest = load_manifest_js(manifest_path)

    all_new_texts: list[str] = []
    for p in published_packs:
        all_new_texts.extend(extract_pack_texts(p))
    unique_texts = sorted(set(all_new_texts))
    unique_tts = sorted({clean_for_tts(t) for t in unique_texts})

    sem = asyncio.Semaphore(12)
    tasks = []
    meta = []
    for accent, (folder, voice) in VOICES.items():
        (target_dir / "audio" / folder).mkdir(parents=True, exist_ok=True)
        for tts_str in unique_tts:
            rel = f"audio/{folder}/{text_hash(tts_str)}.mp3"
            tasks.append(synth_one(sem, tts_str, voice, target_dir / rel))
            meta.append((accent, tts_str, rel))

    results = await asyncio.gather(*tasks)
    ok_lookup = {"en-US": {}, "en-GB": {}}
    for ok, (accent, tts_str, rel) in zip(results, meta):
        if ok:
            ok_lookup[accent][tts_str] = rel

    added_keys = 0
    for accent in VOICES:
        manifest.setdefault(accent, {})
        for text in unique_texts:
            tts_str = clean_for_tts(text)
            if tts_str in ok_lookup[accent]:
                if text not in manifest[accent]:
                    added_keys += 1
                manifest[accent][text] = ok_lookup[accent][tts_str]

    save_manifest_js(manifest_path, manifest)

    # Bump ?v= cache-busting query strings and static fallback version/timestamp inside target_dir/index.html
    index_path = target_dir / "index.html"
    if index_path.exists():
        ver_str = str(state["version"])
        ver_tag = ver_str.lstrip("v")
        upd_str = str(state["lastUpdated"])
        latest_hist = (state.get("history") or [{}])[0]
        wk_label = f"Week {latest_hist.get('week', '')} · {latest_hist.get('theme', '')}"
        raw_html = index_path.read_text(encoding="utf-8")
        updated_html = re.sub(r'(\.(?:css|js))\?v=[^"]+', rf'\1?v={ver_tag}', raw_html)
        updated_html = re.sub(r'(id="hdr-site-version">)[^<]+(</span>)', rf'\g<1>{ver_str}\2', updated_html)
        updated_html = re.sub(r'(id="hdr-site-updated">)[^<]+(</span>)', rf'\g<1>更新于 {upd_str}\2', updated_html)
        updated_html = re.sub(r'(id="hdr-site-week">)[^<]+(</span>)', rf'\g<1>{wk_label}\2', updated_html)
        updated_html = re.sub(r'(id="ftr-site-version">)[^<]+(</strong>)', rf'\g<1>{ver_str}\2', updated_html)
        updated_html = re.sub(r'(id="ftr-site-updated">)[^<]+(</span>)', rf'\g<1>最近更新：{upd_str} (北京时间)\2', updated_html)
        if updated_html != raw_html:
            index_path.write_text(updated_html, encoding="utf-8")
            print(f"Bumped index.html assets & version display to {ver_str} ({upd_str})")

    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Weekly audio sync done: {len(unique_tts) * 2} clips verified, {added_keys} new manifest keys.")
    return state


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--target-dir", required=True, help="Site directory containing audio/ and audio-manifest.js")
    parser.add_argument("--bump-version", action="store_true", help="Increment release patch version (for automated weekly cron)")
    args = parser.parse_args()
    asyncio.run(run_update(Path(args.target_dir).resolve(), args.bump_version))


if __name__ == "__main__":
    main()

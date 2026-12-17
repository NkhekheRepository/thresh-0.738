from pathlib import Path
txt = Path("PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.txt").read_text(encoding="utf-8")
CHUNK = 15000  # ~6-7 files, each safe for ChatGPT paste
parts = [txt[i:i+CHUNK] for i in range(0, len(txt), CHUNK)]
print(f"total={len(txt)} parts={len(parts)}")
for idx, p in enumerate(parts, 1):
    Path(f"PHOENIXSCALPER_AUDIT_PART{idx}of{len(parts)}.txt").write_text(
        f"PHOENIXSCALPER V1 AUDIT - PART {idx}/{len(parts)} - paste parts in order to ChatGPT\n{'='*60}\n\n" + p, encoding="utf-8")
print("wrote parts")

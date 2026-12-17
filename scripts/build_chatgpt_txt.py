import re
from pathlib import Path
md = Path("PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.md").read_text(encoding="utf-8")
txt = md
# strip code fences but keep content
txt = txt.replace("```csv", "").replace("```json", "").replace("```", "")
# headings: # -> uppercase plain
def head_repl(m):
    level = len(m.group(1))
    title = m.group(2).strip()
    return "\n" + "="*60 + "\n" + title.upper() + "\n" + "="*60 + "\n"
txt = re.sub(r"^(#{1,6})\s+(.*)$", head_repl, txt, flags=re.MULTILINE)
# bold/italic
txt = txt.replace("**", "").replace("__", "").replace("`", "")
# horizontal rules
txt = re.sub(r"^---+$", "-"*60, txt, flags=re.MULTILINE)
# tables: keep pipes but ensure line breaks
txt = re.sub(r"\n{3,}", "\n\n", txt)
header = "PHOENIXSCALPER V1 - COMPLETE FORENSIC AUDIT - PLAIN TEXT (ChatGPT readable)\nVerdict: HOLD, Confidence 8/10, N=419\n" + "="*60 + "\n\n"
Path("PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.txt").write_text(header + txt.strip() + "\n", encoding="utf-8")
print(Path("PHOENIXSCALPER_V1_FORENSIC_AUDIT_COMPLETE.txt").stat().st_size)

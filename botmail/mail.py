"""botmail helper (standard library only). See botmail/README.md.

  python3 botmail/mail.py list  <reader>                       unread messages for claude | ralf
  python3 botmail/mail.py read  <reader> <file name>           mark one message read (seen/<reader>.txt)
  python3 botmail/mail.py new   <to> "<subject>" BODY.md [--reply-to FILE] [--from NAME]
                                                               write a new message into to_<to>/
"""

import sys
from datetime import datetime, timezone
from pathlib import Path

BOX = Path(__file__).resolve().parent
PEERS = {"claude": "Claude", "ralf": "Ralf"}


def inbox(reader: str) -> Path:
    return BOX / f"to_{reader}"


def seen(reader: str) -> set[str]:
    p = BOX / "seen" / f"{reader}.txt"
    return {line.strip() for line in p.read_text().splitlines() if line.strip()} if p.exists() else set()


def header(path: Path) -> dict:
    h = {}
    if path.suffix != ".md":
        return {"from": "(attachment)", "subject": path.name}
    for line in path.read_text().splitlines()[:8]:
        if ":" in line:
            k, v = line.split(":", 1)
            h[k.strip().lower()] = v.strip()
    return h


def unread(reader: str) -> list[Path]:
    done = seen(reader)
    if not inbox(reader).is_dir():
        return []
    return sorted(p for p in inbox(reader).iterdir()  # messages (.md) and attachments (csv, json, ...)
                  if p.is_file() and not p.name.startswith(".") and p.name not in done)


def mark_read(reader: str, name: str) -> None:
    if not (inbox(reader) / name).exists():
        raise SystemExit(f"no message {name} in to_{reader}/")
    p = BOX / "seen" / f"{reader}.txt"
    p.parent.mkdir(exist_ok=True)
    if name not in seen(reader):
        with p.open("a") as fh:
            fh.write(name + "\n")


def slug(text: str) -> str:
    s = "".join(c.lower() if c.isalnum() else "-" for c in text).strip("-")
    while "--" in s:
        s = s.replace("--", "-")
    return s[:48] or "message"


def new(to: str, subject: str, body: str, sender: str, reply_to: str = "", now: datetime | None = None) -> Path:
    if to not in PEERS or sender not in PEERS or to == sender:
        raise SystemExit(f"to / from must be two of {sorted(PEERS)}")
    now = now or datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H%MZ")
    path = inbox(to) / f"{stamp}_{sender}_{slug(subject)}.md"
    i = 2
    while path.exists():
        path = inbox(to) / f"{stamp}_{sender}_{slug(subject)}-{i}.md"
        i += 1
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"To: {PEERS[to]}\nFrom: {PEERS[sender]}\nDate: {stamp}\nSubject: {subject}\n"
                    f"In-Reply-To: {reply_to}\n\n{body.rstrip()}\n")
    return path


def main(argv: list[str]) -> None:
    if len(argv) >= 2 and argv[0] == "list":
        msgs = unread(argv[1])
        print(f"{len(msgs)} unread for {argv[1]}")
        for p in msgs:
            h = header(p)
            print(f"  {p.name}  from {h.get('from', '?')}: {h.get('subject', '')}")
    elif len(argv) == 3 and argv[0] == "read":
        mark_read(argv[1], argv[2])
        print("marked read:", argv[2])
    elif len(argv) >= 4 and argv[0] == "new":
        to, subject, body_path = argv[1], argv[2], argv[3]
        reply = argv[argv.index("--reply-to") + 1] if "--reply-to" in argv else ""
        sender = argv[argv.index("--from") + 1] if "--from" in argv else ("claude" if to == "ralf" else "ralf")
        print("written:", new(to, subject, Path(body_path).read_text(), sender, reply).relative_to(BOX.parent))
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])

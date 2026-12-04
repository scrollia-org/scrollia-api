"""Translate the pending text of an own translation with a local model, one block at a time.

For the translation backlog (docs/AGENTIC-PIPELINE.md): the expensive part of a
translation is the bulk of the text, and a small local model is good enough for
it when every request is small and closed. This script does the driving: for
every block (paragraph, heading, table cell, <title>) still identical to the
original, it sends the block with the glossary and the blocks before it,
checks that the answer keeps the same inline tags, and writes it in place.
The file is saved after every block, so a run that stops resumes where it was.

Before: the glossary is fixed (part 1, 'alto' tier: onboard next says when).
After: the editorial pass ('alto'), then onboard publish.

How the model is called is up to the machine: SCROLLIA_LLM_CMD is a shell
command that reads the prompt on stdin and prints the translation on stdout
(for example "ollama run MODEL" or "llm -m MODEL").

    python3 -m pipeline.translate_local SLUG LANG [--files chapter-2.xhtml ...] [--limit N] [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter

from . import content
from .onboard import TYPOGRAPHY, typography

LANGUAGE = {"en": "English", "es": "Spanish", "fr": "French", "de": "German", "pt": "Portuguese",
            "zh": "Simplified Chinese", "it": "Italian", "fi": "Finnish"}
BLOCK_TAGS = "p|h[1-6]|td|th|li|dt|dd|figcaption|title"
CONTAINERS = f"{BLOCK_TAGS}|div|blockquote|section|table|ul|ol|hgroup"
BLOCK = re.compile(rf"<({BLOCK_TAGS})\b([^>]*)>((?:(?!<(?:{CONTAINERS})\b).)*?)</\1>", re.S)
CONTEXT_BLOCKS = 2


class LocalError(Exception):
    pass


def blocks(text: str) -> list[re.Match]:
    return list(BLOCK.finditer(text))


def tags(fragment: str) -> Counter:
    return Counter(re.findall(r"<(\w+)", fragment))


def has_text(fragment: str) -> bool:
    return bool(re.search(r"[^\W\d_]{2,}", re.sub(r"<[^>]+>", "", fragment)))


def prompt(original: str, lang: str, glossary: str, context: list[tuple[str, str]], block: str,
           retry: str | None = None) -> str:
    shown = "\n\n".join(f"Original: {s}\nTranslation: {t}" for s, t in context) or "(start of the chapter)"
    return f"""You translate a public-domain book from {LANGUAGE.get(original, original)} into \
{LANGUAGE.get(lang, lang)} for Scrollia, a free digital library.
Follow the glossary exactly: names, forms of address, recurring terms, punctuation and typography.
Translate only the block at the end. Keep every XML tag and attribute exactly as it is and in the same \
order; translate only the text between tags. Answer with the translated block and nothing else.
{retry or ''}
## Glossary

{glossary}

## Previous blocks, already translated (context only)

{shown}

## Block to translate

{block}
"""


def clean(answer: str, tag: str) -> str:
    text = answer.strip()
    text = re.sub(r"^```\w*\n?|\n?```$", "", text).strip()
    if m := re.fullmatch(rf"<{tag}\b[^>]*>(.*)</{tag}>", text, re.S):
        text = m.group(1).strip()
    return text


def ask(cmd: str, text: str) -> str:
    done = subprocess.run(cmd, shell=True, input=text, capture_output=True, text=True, timeout=900)
    if done.returncode != 0:
        raise LocalError(f"SCROLLIA_LLM_CMD failed ({done.returncode}): {done.stderr.strip()[:300]}")
    return done.stdout


def translate(slug: str, lang: str, files: list[str], limit: int | None, dry_run: bool) -> None:
    work_dir = content.WORKSPACE / "works" / slug
    work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
    original = content.source_language(work)
    folder = work_dir / lang
    ed = json.loads((folder / "edition.json").read_text(encoding="utf-8"))
    if ed.get("origin") != "scrollia" or ed.get("status") != "draft":
        raise LocalError(f"{slug}/{lang} is not a draft own translation (python3 -m pipeline.onboard translate)")
    glossary = (folder / "GLOSARIO.md").read_text(encoding="utf-8")
    if "Título propuesto: **…**" in glossary or ed["title"].startswith("TODO"):
        raise LocalError("the glossary is not fixed yet: part 1 comes first (python3 -m pipeline.onboard next)")
    cmd = os.environ.get("SCROLLIA_LLM_CMD")
    if not cmd and not dry_run:
        raise LocalError("set SCROLLIA_LLM_CMD: a command that reads the prompt on stdin and prints the translation")
    state_path = content.WORKSPACE / "briefs" / f"{slug}.{lang}.local.json"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {"same": [], "failed": []}
    sent = 0
    for src_path in sorted((work_dir / original / "text").glob("*.xhtml")):
        if files and src_path.name not in files:
            continue
        path = folder / "text" / src_path.name
        src_blocks = [m.group(3) for m in blocks(src_path.read_text(encoding="utf-8"))]
        text = path.read_text(encoding="utf-8")
        if len(blocks(text)) != len(src_blocks):
            raise LocalError(f"{path.name}: {len(blocks(text))} blocks, the original has {len(src_blocks)}; "
                             "fix the structure (onboard check) before translating")
        pending = [i for i, (s, m) in enumerate(zip(src_blocks, blocks(text)))
                   if m.group(3) == s and has_text(s) and f"{path.name}#{i}" not in state["same"]]
        if not pending:
            continue
        print(f"{path.name}: {len(pending)} blocks to translate")
        for i in pending:
            if limit is not None and sent >= limit:
                print(f"stopped after --limit {limit}; run again to go on")
                return
            current = blocks(text)
            context = [(src_blocks[j], current[j].group(3)) for j in range(i)
                       if current[j].group(3) != src_blocks[j]][-CONTEXT_BLOCKS:]
            tag, source = current[i].group(1), src_blocks[i]
            request = prompt(original, lang, glossary, context, source)
            if dry_run:
                print(request)
                return
            answer = clean(ask(cmd, request), tag)
            if tags(answer) != tags(source):
                answer = clean(ask(cmd, prompt(original, lang, glossary, context, source,
                                               "Your previous answer changed the tags: keep them all.\n")), tag)
            key = f"{path.name}#{i}"
            if tags(answer) != tags(source) or not answer:
                state["failed"] = sorted(set(state["failed"]) | {key})
                print(f"  {key}: tags differ after a retry; left for the editorial pass")
            else:
                if answer == source:
                    state["same"].append(key)
                state["failed"] = [k for k in state["failed"] if k != key]
                m = current[i]
                text = text[:m.start(3)] + answer + text[m.end(3):]
                if lang in TYPOGRAPHY:
                    text = typography(text, lang)
                path.write_text(text, encoding="utf-8")
            state_path.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
            sent += 1
            if sent % 20 == 0:
                print(f"  {sent} blocks")
    print(f"done: {sent} blocks sent" + (f"; {len(state['failed'])} failed: {', '.join(state['failed'][:8])}"
                                         if state["failed"] else ""))
    print(f"next: python3 -m pipeline.onboard check {slug}; then the editorial pass (onboard next {slug})")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("slug")
    ap.add_argument("lang")
    ap.add_argument("--files", nargs="*", default=[], help="only these text files")
    ap.add_argument("--limit", type=int, help="stop after this many blocks")
    ap.add_argument("--dry-run", action="store_true", help="print the first prompt and stop")
    args = ap.parse_args(argv)
    try:
        translate(args.slug, args.lang, args.files, args.limit, args.dry_run)
    except LocalError as e:
        sys.exit(f"translate_local: {e}")


if __name__ == "__main__":
    main()

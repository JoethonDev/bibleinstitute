"""Refresh the Arabic catalog without dropping JavaScript or percent labels.

Django's ``makemessages`` extracts template labels as ``%%`` while the runtime
looks up the single-``%`` form, the default ``django`` domain does not keep
JavaScript ``gettext`` strings, and ``compilemessages`` resolves a string
locale one character at a time. This command snapshots the catalog, dedupes by
``(msgctxt, msgid)``, runs the normal extraction, keeps the reviewed
translation of every unchanged key, adds the JavaScript strings and the
single-``%`` runtime twins of ``%%`` labels, and compiles only ``ar``. It never
approves a fuzzy guess; the command stops and asks for review instead.

Run manually from the repository root after changing user-visible strings:

    python manage.py refresh_arabic_catalog
"""
from __future__ import annotations

import io
import os
import re

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

CATALOG = "locale/ar/LC_MESSAGES/django.po"
IGNORES = (
    "static/vendor/*",
    "node_modules/*",
    "docs/*",
    "prototype/*",
    "tmp/*",
    "load_tests/*",
)


def _read(path: str) -> str:
    return io.open(path, encoding="utf-8").read()


def _write(path: str, text: str) -> None:
    io.open(path, "w", encoding="utf-8", newline="\n").write(text)


def _field(block: str, field: str) -> str | None:
    match = re.search(
        r"^" + field + r' ((?:"(?:[^"\\]|\\.)*"\n?)+)', block, re.M
    )
    if not match:
        return None
    parts = re.findall(r'"((?:[^"\\]|\\.)*)"', match.group(1))
    raw = "".join(parts)
    if "\\" in raw:
        try:
            return (
                raw.encode("utf-8")
                .decode("unicode_escape")
                .encode("latin1")
                .decode("utf-8")
            )
        except UnicodeError:
            return raw
    return raw


def _js_blocks() -> list[str]:
    """Extract JavaScript gettext calls; Django's django domain reads JS as Python."""
    import subprocess
    import tempfile

    files = []
    for base, _, names in os.walk("management_system"):
        if "vendor" in base.replace("\\", "/").split("/"):
            continue
        files.extend(
            os.path.join(base, name)
            for name in names
            if name.endswith(".js") and not name.endswith(".min.js")
        )
    handle, pot = tempfile.mkstemp(suffix=".pot")
    os.close(handle)
    try:
        subprocess.run(
            [
                "xgettext",
                "--language=JavaScript",
                "--keyword=gettext",
                "--keyword=ngettext:1,2",
                "--from-code=UTF-8",
                "-o",
                pot,
                *files,
            ],
            check=True,
            capture_output=True,
        )
        return [block for block in _read(pot).split("\n\n") if _field(block, "msgid")]
    finally:
        os.remove(pot)



def _entry_key(block: str) -> tuple[str, str]:
    """Identify one catalog entry by context and whitespace-normalized msgid."""
    msgid = _field(block, "msgid") or ""
    return (_field(block, "msgctxt") or "", " ".join(msgid.split()))


def _dedupe(blocks: list[str]) -> list[str]:
    """Drop repeated msgids; msgmerge aborts on a catalog that already has them."""
    seen = set()
    unique = []
    for block in blocks:
        key = _entry_key(block)
        if key[1] and key in seen:
            continue
        seen.add(key)
        unique.append(block)
    return unique


class Command(BaseCommand):
    help = "Refresh the Arabic catalog while preserving JS and percent labels."

    def handle(self, *args, **options):
        before = _read(CATALOG)
        before_blocks = _dedupe(before.split("\n\n"))
        _write(CATALOG, "\n\n".join(before_blocks))
        call_command(
            "makemessages",
            locale=["ar"],
            extensions=["html", "py", "js", "txt"],
            no_obsolete=True,
            ignore=list(IGNORES),
            verbosity=0,
        )
        after = _read(CATALOG)
        blocks = after.split("\n\n")
        header = [block for block in before_blocks if not _entry_key(block)[1]]
        entries = [block for block in blocks if _entry_key(block)[1]]
        before_by_key = {}
        for block in before_blocks:
            key = _entry_key(block)
            if key[1]:
                before_by_key.setdefault(key, block)
        # msgmerge empties or fuzzes a translation it already had; an identical
        # msgid/msgctxt means the old translation is still correct.
        merged = []
        for block in entries:
            key = _entry_key(block)
            old = before_by_key.get(key)
            if (
                old
                and ('msgstr "' in old or "msgstr[" in old)
                and (
                    _field(block, "msgstr") in (None, "")
                    or "#, fuzzy" in block
                )
            ):
                merged.append(old)
            else:
                merged.append(block)
        entries = merged
        present = {_entry_key(block) for block in entries}
        added = 0
        for block in _js_blocks():
            key = _entry_key(block)
            if key[1] and key not in present:
                # Keep the translation of a JavaScript string that an earlier
                # refresh already added.
                entries.append(before_by_key.get(key) or block)
                present.add(key)
                added += 1
        # Templates extract percent labels as `%%` while the runtime looks
        # up the single-`%` form, so keep both spelled the same way.
        for block in list(entries):
            context, msgid = _entry_key(block)
            if (
                msgid
                and "%%" in msgid
                and "%(" not in msgid
                and not re.search(r"%(?!%)[A-Za-z(]", msgid)
            ):
                single = msgid.replace("%%", "%")
                single_key = (context, single)
                if single_key not in present:
                    twin = block.replace(
                        'msgid "' + msgid + '"', 'msgid "' + single + '"', 1
                    )
                    # The single-% runtime form is not a Python format string,
                    # so its translation must not keep the doubled percent or
                    # the python-format flag.
                    twin = twin.replace("%%", "%").replace("#, python-format\n", "")
                    entries.append(twin)
                    present.add(single_key)
                    added += 1
        entries = _dedupe(entries)
        normalized = []
        for block in entries:
            msgid = _field(block, "msgid")
            if (
                msgid
                and "%%" not in msgid
                and "%(" not in msgid
                and "%" in msgid
                and not _field(block, "msgid_plural")
            ):
                # A runtime single-% label never carries the template's
                # doubled percent or its Python format flag.
                block = block.replace("%%", "%").replace("#, python-format\n", "")
            normalized.append(block)
        entries = normalized
        fuzzy = [block for block in entries if "#, fuzzy" in block]
        _write(
            CATALOG,
            "\n\n".join(
                [block.strip("\n") for block in header + entries]
            )
            + "\n",
        )
        if fuzzy:
            raise CommandError(
                f"{len(fuzzy)} catalog entr(ies) are fuzzy and need review; "
                "translate them and rerun."
            )
        # Windows mtime resolution can make the old .mo look newer, so remove it
        # before compiling or the fresh catalog is skipped.
        compiled = CATALOG[:-3] + ".mo"
        if os.path.exists(compiled):
            os.remove(compiled)
        call_command("compilemessages", locale=["ar"], verbosity=0)
        self.stdout.write(f"Restored {added} catalog entr(ies).")

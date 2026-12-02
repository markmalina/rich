# SPDX-FileCopyrightText: 2026 System Rich contributors
# SPDX-License-Identifier: AGPL-3.0-only

"""Prepare a Sheets batch for the two group-revision formulas from a grid snapshot."""

import hashlib
import json
import sys

from .bootstrap import SPEC_PATH, cell, write_cells

# Coordinates are zero-based. Only the exact prior Rich formulas may be replaced.
FORMULAS = {
    "События": (1, 15, "83ca9cfe5cd46d01e9076101eec1535fa77f62b2ad71a8e22c318cbdfaaee4d7"),
    "Экспорт Faces": (1, 0, "735763a055557c746efdbf2016dbd0c1fb395ee649b5b9a033abc9d3f2d440a8"),
}
PRIOR_EXPORT = "e83604cb876f3cfadb059a13f3bea7c67f97a397b027c123f6fb3c11ffdb6557"


def group_revision_migration(snapshot):
    spec = {tab["title"]: tab for tab in json.loads(SPEC_PATH.read_text())["sheets"]}
    sheets = {sheet["properties"]["title"]: sheet for sheet in snapshot["sheets"]}
    updates = []
    for title, (row, column, old_digest) in FORMULAS.items():
        sheet = sheets[title]
        data, = sheet["data"]
        if (data.get("startRow", 0), data.get("startColumn", 0)) != (row, column):
            raise ValueError(f"expected a snapshot of the formula cell in {title}")
        entry, = data["rowData"]
        saved, = entry["values"]
        old = saved.get("userEnteredValue", {}).get("formulaValue", "")
        target = spec[title]["rows"][row - 1][column]
        if old == target["formula"]:
            continue
        accepted = {old_digest, PRIOR_EXPORT} if title == "Экспорт Faces" else {old_digest}
        if hashlib.sha256(old.encode()).hexdigest() not in accepted:
            raise ValueError(f"unrecognized formula in {title}")
        updates.append(write_cells(sheet["properties"]["sheetId"], row, column, [{"values": [cell(target)]}]))
    return {"requests": updates}


if __name__ == "__main__":
    json.dump(group_revision_migration(json.load(sys.stdin)), sys.stdout, ensure_ascii=False, indent=2)

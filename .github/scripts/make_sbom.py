#!/usr/bin/env python3
"""Write an SPDX 2.3 JSON SBOM for a DeskDora release.

Reads the declared dependencies from pyproject.toml and, when the
package is installed in the current environment, records the exact
installed version and licence of each dependency it can find. A
dependency that is only declared (platform extras for another OS)
is still listed, with its version specifier, so the SBOM never
silently drops a component.

Usage: make_sbom.py [output-path]   (default: deskdora.spdx.json)
"""

from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone
from importlib import metadata

import tomllib

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

SPEC_RE = re.compile(r"^([A-Za-z0-9_.-]+)(\[[^\]]*\])?\s*(.*)$")


def _normalise(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _installed(name):
    try:
        dist = metadata.distribution(name)
    except metadata.PackageNotFoundError:
        return None, None
    licence = dist.metadata.get("License") or ""
    if not licence or licence.upper() == "UNKNOWN":
        for classifier in dist.metadata.get_all("Classifier") or []:
            if classifier.startswith("License ::"):
                licence = classifier.rsplit("::", 1)[-1].strip()
                break
    return dist.version, licence or "NOASSERTION"


def build_sbom(root=ROOT):
    with open(os.path.join(root, "pyproject.toml"), "rb") as fh:
        project = tomllib.load(fh)["project"]
    specs = list(project.get("dependencies") or [])
    for extra_specs in (project.get("optional-dependencies") or {}).values():
        specs.extend(extra_specs)
    packages = []
    seen = set()
    for spec in specs:
        match = SPEC_RE.match(spec.strip())
        if not match:
            continue
        name = match.group(1)
        key = _normalise(name)
        if key in seen:
            continue
        seen.add(key)
        version, licence = _installed(name)
        packages.append(
            {
                "name": name,
                "SPDXID": f"SPDXRef-Package-{key}",
                "versionInfo": version or match.group(3).strip() or "NOASSERTION",
                "downloadLocation": "NOASSERTION",
                "filesAnalyzed": False,
                "licenseConcluded": licence or "NOASSERTION",
                "supplier": "NOASSERTION",
                "externalRefs": [
                    {
                        "referenceCategory": "PACKAGE-MANAGER",
                        "referenceType": "purl",
                        "referenceLocator": f"pkg:pypi/{key}@{version or 'declared'}",
                    }
                ],
            }
        )
    version = str(project.get("version") or "")
    return {
        "spdxVersion": "SPDX-2.3",
        "dataLicense": "CC0-1.0",
        "SPDXID": "SPDXRef-DOCUMENT",
        "name": f"deskdora-{version}",
        "documentNamespace": f"https://github.com/Abhisheklang/deskdora/sbom/{version}",
        "creationInfo": {
            "created": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "creators": ["Tool: deskdora-make-sbom"],
        },
        "packages": [
            {
                "name": "deskdora",
                "SPDXID": "SPDXRef-Package-deskdora",
                "versionInfo": version,
                "downloadLocation": "NOASSERTION",
                "filesAnalyzed": False,
                "licenseConcluded": "MIT",
            }
        ]
        + packages,
        "hasExtractedLicensingInfos": [],
        "relationships": [
            {
                "spdxElementId": "SPDXRef-DOCUMENT",
                "relationshipType": "DESCRIBES",
                "relatedSpdxElement": "SPDXRef-Package-deskdora",
            }
        ]
        + [
            {
                "spdxElementId": "SPDXRef-Package-deskdora",
                "relationshipType": "DEPENDS_ON",
                "relatedSpdxElement": package["SPDXID"],
            }
            for package in packages
        ],
    }


def main(argv):
    out_path = argv[1] if len(argv) > 1 else "deskdora.spdx.json"
    sbom = build_sbom()
    with open(out_path, "w", encoding="utf-8") as fh:
        json.dump(sbom, fh, indent=2)
        fh.write("\n")
    print(f"wrote {out_path} with {len(sbom['packages'])} packages")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

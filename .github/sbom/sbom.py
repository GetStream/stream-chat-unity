#!/usr/bin/env python3
"""Lists the third-party code that ships in this SDK, from vendored-dependencies.json next to this script.

  python3 .github/sbom/sbom.py generate --version 1.2.3 [--tag v1.2.3] [--output sbom.cdx.json]
      Writes a CycloneDX 1.6 JSON SBOM of the release.
  python3 .github/sbom/sbom.py check
      Fails when a binary in the shipped folders is missing from the manifest, a listed path does not exist,
      a Gradle or Unity package dependency is missing from the manifest, or a version taken from a
      package.json no longer matches it. Unity's built-in modules (com.unity.modules.*) are not listed.

Uses only the Python standard library.
"""

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
import uuid

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
MANIFEST = os.path.join(SCRIPT_DIR, "vendored-dependencies.json")

BINARY_EXTENSIONS = {".a", ".aar", ".bundle", ".dll", ".dylib", ".exe", ".jar", ".jslib", ".lib", ".so", ".xcframework"}
ARCHIVE_EXTENSIONS = {".aar", ".apk", ".jar", ".nupkg", ".unitypackage", ".zip"}
EXECUTABLE_MAGIC = (
    b"MZ",  # PE: Windows DLL or EXE
    b"\x7fELF",  # ELF: Linux and Android shared library
    b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce",  # Mach-O
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",  # Mach-O universal binary, Java class
    b"!<arch>\n",  # static library
)
GRADLE_DEPENDENCY = re.compile(
    r"""\b(?:api|implementation|runtimeOnly|compileOnly)\s*\(?\s*['"]([^'":\s]+):([^'":\s]+):([^'"\s]+)['"]""")


def load_manifest():
    with open(MANIFEST, encoding="utf-8") as f:
        return json.load(f)


def repo_path(path):
    return os.path.join(REPO_ROOT, *path.split("/"))


def is_compiled(path):
    """True for executables, shared and static libraries, and Java archives, recognized by their first bytes."""
    extension = os.path.splitext(path)[1].lower()
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return False
    if head.startswith(b"PK\x03\x04"):
        return extension in ARCHIVE_EXTENSIONS
    return head.startswith(EXECUTABLE_MAGIC)


def is_binary(path):
    return os.path.splitext(path)[1].lower() in BINARY_EXTENSIONS or is_compiled(path)


def walk(path):
    """Yields the files at or under a repository path, skipping Unity .meta files."""
    full = repo_path(path)
    if os.path.isfile(full):
        yield path
        return
    for directory, subdirectories, files in os.walk(full):
        subdirectories[:] = sorted(d for d in subdirectories if d != ".git")
        for name in sorted(files):
            if name.endswith(".meta"):
                continue
            yield os.path.relpath(os.path.join(directory, name), REPO_ROOT).replace(os.sep, "/")


def covered(path, listed):
    return any(path == p or path.startswith(p.rstrip("/") + "/") for p in listed)


def sha256(path):
    digest = hashlib.sha256()
    with open(repo_path(path), "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hashed_files(component):
    """The compiled files a component lists, or that are inside the folders it lists. Source files are not hashed,
    since their line endings depend on the machine that checked them out."""
    return [p for path in component.get("paths", []) for p in walk(path) if is_compiled(repo_path(p))]


def licenses(names):
    result = []
    for name in names:
        if isinstance(name, dict):
            result.append({"license": name})
        elif re.fullmatch(r"[A-Za-z0-9.+-]+", name):
            result.append({"license": {"id": name}})
        else:
            result.append({"license": {"name": name}})
    return result


def properties(values):
    return [{"name": k, "value": v} for k, v in values.items()]


def ancestor(entry, ref):
    component = {"type": "library", "bom-ref": ref, "name": entry["name"]}
    for key in ("version", "purl", "description"):
        if key in entry:
            component[key] = entry[key]
    return component


def component(entry, index):
    ref = entry.get("purl") or "vendored-%d-%s" % (index, re.sub(r"[^A-Za-z0-9.-]+", "-", entry["name"]))
    result = {"type": entry.get("type", "library"), "bom-ref": ref, "name": entry["name"]}
    for key in ("group", "version", "description", "purl"):
        if key in entry:
            result[key] = entry[key]
    if "supplier" in entry:
        result["supplier"] = {"name": entry["supplier"]}
    if "licenses" in entry:
        result["licenses"] = licenses(entry["licenses"])

    files = [(path, sha256(path)) for path in hashed_files(entry)]
    if len(files) == 1:
        result["hashes"] = [{"alg": "SHA-256", "content": files[0][1]}]
    elif files:
        result["components"] = [{
            "type": "file",
            "bom-ref": "%s#%s" % (ref, path),
            "name": path,
            "hashes": [{"alg": "SHA-256", "content": digest}],
        } for path, digest in files]

    if "pedigree" in entry:
        pedigree = {}
        if "ancestors" in entry["pedigree"]:
            pedigree["ancestors"] = [ancestor(a, "%s#ancestor-%d" % (ref, i))
                                     for i, a in enumerate(entry["pedigree"]["ancestors"])]
        if "notes" in entry["pedigree"]:
            pedigree["notes"] = entry["pedigree"]["notes"]
        result["pedigree"] = pedigree

    values = {"getstream:vendored": "true" if entry.get("vendored", True) else "false"}
    if "versionSource" in entry:
        values["getstream:version-source"] = entry["versionSource"]
    values.update(entry.get("properties", {}))
    result["properties"] = properties(values)

    if entry.get("paths"):
        result["evidence"] = {"occurrences": [{"location": p} for p in entry["paths"]]}
    return result


def package_json(path):
    with open(repo_path(path), encoding="utf-8") as f:
        return json.load(f)


def generate(args):
    manifest = load_manifest()
    root_entry = manifest["root"]
    if "packageJson" in root_entry:
        declared = package_json(root_entry["packageJson"]).get("version")
        if declared != args.version:
            print("warning: %s says version %s, not %s" % (root_entry["packageJson"], declared, args.version),
                  file=sys.stderr)
    tag = args.tag or args.version
    root_ref = "%s@%s" % (root_entry["purl"], tag)
    root = {
        "type": "library",
        "bom-ref": root_ref,
        "supplier": {"name": root_entry["supplier"]},
        "name": root_entry["name"],
        "version": args.version,
        "description": root_entry["description"],
        "purl": root_ref,
        "externalReferences": [{"type": "vcs", "url": root_entry["url"]}],
    }
    if "licenses" in root_entry:
        root["licenses"] = licenses(root_entry["licenses"])

    components = [component(entry, i) for i, entry in enumerate(manifest["components"])]
    bom = {
        "$schema": "http://cyclonedx.org/schema/bom-1.6.schema.json",
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": "urn:uuid:%s" % uuid.uuid4(),
        "version": 1,
        "metadata": {
            "timestamp": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tools": {"components": [{"type": "application", "name": "sbom.py",
                                      "description": "Turns .github/sbom/vendored-dependencies.json into this SBOM"}]},
            "component": root,
        },
        "components": components,
        "dependencies": [{"ref": root_ref, "dependsOn": [c["bom-ref"] for c in components]}]
                        + [{"ref": c["bom-ref"]} for c in components],
    }
    text = json.dumps(bom, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        sys.stdout.write(text)


def check(_args):
    manifest = load_manifest()
    errors = []
    listed = []
    for entry in manifest["components"]:
        for path in entry.get("paths", []):
            listed.append(path)
            if not os.path.exists(repo_path(path)):
                errors.append("%s: listed for %s, but it does not exist" % (path, entry["name"]))
        if "packageJson" in entry and os.path.isfile(repo_path(entry["packageJson"])):
            declared = package_json(entry["packageJson"]).get("version")
            if declared != entry.get("version"):
                errors.append("%s: says version %s, but the manifest lists %s %s"
                              % (entry["packageJson"], declared, entry["name"], entry.get("version")))

    root_package = manifest["root"].get("packageJson")
    if root_package:
        for name, version in package_json(root_package).get("dependencies", {}).items():
            if name.startswith("com.unity.modules."):
                continue
            if not any(e["name"] == name and e.get("version") == version for e in manifest["components"]):
                errors.append("%s: dependency %s %s is not listed" % (root_package, name, version))

    roots = manifest["shippedFolders"]
    for root in roots:
        if not os.path.isdir(repo_path(root)):
            errors.append("%s: shipped folder does not exist" % root)
            continue
        for path in walk(root):
            if is_binary(repo_path(path)) and not covered(path, listed):
                errors.append("%s: binary is not listed in %s" % (path, os.path.relpath(MANIFEST, REPO_ROOT)))
            if path.endswith(".gradle"):
                with open(repo_path(path), encoding="utf-8") as f:
                    for group, name, version in GRADLE_DEPENDENCY.findall(f.read()):
                        purl = "pkg:maven/%s/%s@%s" % (group, name, version)
                        if not any(e.get("purl") == purl for e in manifest["components"]):
                            errors.append("%s: Gradle dependency %s:%s:%s is not listed as %s"
                                          % (path, group, name, version, purl))

    for error in errors:
        print("error: " + error)
    if errors:
        print("\nAdd each library to %s, or fix its paths." % os.path.relpath(MANIFEST, REPO_ROOT))
        return 1
    print("OK: %d components, every binary under %s is listed." % (len(manifest["components"]), ", ".join(roots)))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    generate_parser = commands.add_parser("generate", help="write the CycloneDX SBOM")
    generate_parser.add_argument("--version", required=True, help="the SDK version, e.g. 1.2.3")
    generate_parser.add_argument("--tag", help="the release tag, if it differs from the version")
    generate_parser.add_argument("--output", help="the file to write; standard output if omitted")
    commands.add_parser("check", help="fail when the manifest does not match the shipped files")
    args = parser.parse_args()
    if args.command == "generate":
        generate(args)
        return 0
    return check(args)


if __name__ == "__main__":
    sys.exit(main())

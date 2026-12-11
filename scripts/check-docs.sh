#!/usr/bin/env bash
# Documentation consistency checks (run by the "Documentation checks" CI job).
#
#  1. Every doc under docs/{architecture,operations,tutorials} and every module
#     README is an English/Chinese pair; Chinese is not drastically shorter.
#  2. docs/README.md and docs/README.zh-CN.md link every doc of their language.
#  3. Relative links and images in all checked Markdown files resolve.
#  4. docs/assets/diagrams holds only PNG files and each one is referenced.
#  5. Removed architecture/control-plane terms do not come back.
#  6. Environment templates stay consistent (.env.example / .env.e2e / reference).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

exec python3 - <<'PY'
import re
import sys
from pathlib import Path

errors: list[str] = []
fail = errors.append

DOC_DIRS = [Path("docs/architecture"), Path("docs/operations"), Path("docs/tutorials")]
MODULE_READMES = [
    "README.md", "api/README.md", "ui/README.md", "sandbox/README.md", "mcp-runner/README.md",
    "ops-collector/README.md", "ops-actuator/README.md", "deploy/nginx/README.md",
    "deploy/scripts/README.md", "deploy/helm/opencitadel/README.md", "demo/ops-console/README.md",
    "demo/patrol/README.md", "e2e/README.md", "scripts/README.md", "docs/README.md",
    ".github/CONTRIBUTING.md", ".github/SECURITY.md", ".github/CODE_OF_CONDUCT.md",
    ".github/pull_request_template.md",
]
SINGLE_LANGUAGE = ["api/evaluation_gate/README.md", *map(str, Path("deploy/evaluation").glob("*.md"))]
PARITY_MIN = 0.6


def zh_of(en: Path) -> Path:
    return en.with_name(en.name[: -len(".md")] + ".zh-CN.md")


# 1. bilingual pairs + size parity
english_docs: list[Path] = []
for directory in DOC_DIRS:
    for path in sorted(directory.glob("*.md")):
        if path.name.endswith(".zh-CN.md"):
            if not Path(str(path).replace(".zh-CN.md", ".md")).is_file():
                fail(f"orphan Chinese doc without English pair: {path}")
            continue
        english_docs.append(path)
for name in MODULE_READMES:
    path = Path(name)
    if not path.is_file():
        fail(f"missing English doc: {path}")
        continue
    english_docs.append(path)
for en in english_docs:
    zh = zh_of(en)
    if not zh.is_file():
        fail(f"missing Chinese pair for {en} (expected {zh})")
        continue
    en_lines = len(en.read_text(encoding="utf-8").splitlines())
    zh_lines = len(zh.read_text(encoding="utf-8").splitlines())
    if en.parts[0] == "docs" and en_lines and zh_lines < en_lines * PARITY_MIN:
        fail(f"{zh} is only {zh_lines * 100 // en_lines}% of {en} by lines (min {int(PARITY_MIN * 100)}%)")

# 2. index coverage
for index, suffix in ((Path("docs/README.md"), ".md"), (Path("docs/README.zh-CN.md"), ".zh-CN.md")):
    text = index.read_text(encoding="utf-8") if index.is_file() else ""
    for directory in DOC_DIRS:
        for path in sorted(directory.glob("*.md")):
            is_zh = path.name.endswith(".zh-CN.md")
            if is_zh != (suffix == ".zh-CN.md"):
                continue
            rel = path.relative_to("docs").as_posix()
            if f"({rel})" not in text:
                fail(f"{index} does not link {rel}")

# 3. links and images resolve
checked = [*english_docs, *(zh_of(p) for p in english_docs), *map(Path, SINGLE_LANGUAGE)]
LINK = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~)")
referenced_images: set[Path] = set()
for doc in checked:
    if not doc.is_file():
        continue
    in_fence = False
    for number, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        if FENCE.match(line.strip()):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        for target in LINK.findall(line):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target) or target.startswith("#"):
                continue
            target_path = target.split("#", 1)[0]
            if not target_path:
                continue
            resolved = (doc.parent / target_path).resolve()
            try:
                relative = resolved.relative_to(Path.cwd())
            except ValueError:
                fail(f"{doc}:{number}: link escapes repository: {target}")
                continue
            if not resolved.exists():
                fail(f"{doc}:{number}: broken link {target}")
            elif relative.parts[:3] == ("docs", "assets", "diagrams"):
                referenced_images.add(relative)

# 4. diagrams: PNG only, no orphans
for asset in sorted(Path("docs/assets/diagrams").glob("*")):
    if asset.suffix.lower() != ".png":
        fail(f"{asset}: only PNG diagrams are kept in the repository")
    elif asset not in referenced_images:
        fail(f"{asset}: diagram is not referenced by any document")

# 5. removed terms
BANNED = [
    "dependency-injector", "dependency_injector", "app.container", "llm-endpoints-and-models",
    "/llm-endpoints", "/llm-models", "llm_model_preferences", "DEMO_LLM_", "feature_flags",
    "enable_ops_patrol", "PATROL_E2E", "acceptance_gate.py",
]
for doc in checked:
    if not doc.is_file():
        continue
    text = doc.read_text(encoding="utf-8")
    for term in BANNED:
        if term in text:
            fail(f"{doc}: contains removed term {term!r}")
for doc in (Path("docs/operations/deployment.md"), Path("docs/operations/deployment.zh-CN.md")):
    if doc.is_file() and re.search(r"^REDIS_PASSWORD=\s*$", doc.read_text(encoding="utf-8"), re.M):
        fail(f"{doc}: production example must not contain an empty REDIS_PASSWORD")

# 6. environment templates
KEY = re.compile(r"^([A-Z][A-Z0-9_]*)=", re.M)
KEY_COMMENTED = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=", re.M)


def keys(path: str, commented: bool = False) -> set[str]:
    return set((KEY_COMMENTED if commented else KEY).findall(Path(path).read_text(encoding="utf-8")))


local, e2e = keys(".env.example"), keys(".env.e2e")
schema = local | keys("deploy/config/.env.reference", commented=True)
for key in sorted(local - e2e):
    fail(f"local entrypoint key {key} is missing from .env.e2e")
for key in sorted(e2e - schema):
    if not key.startswith("ACCEPTANCE_"):
        fail(f".env.e2e key {key} is absent from the local template and advanced reference")
if re.search(r"^OPENCITADEL_ENV_FILE=(.*)$", Path(".env.example").read_text(), re.M).group(1) != ".env":
    fail("the local template must select .env, never load .env.example into services")

for message in errors:
    print(f"ERROR: {message}", file=sys.stderr)
if errors:
    print(f"Documentation check failed with {len(errors)} error(s).", file=sys.stderr)
    sys.exit(1)
print(f"Documentation checks passed ({len(checked)} files).")
PY

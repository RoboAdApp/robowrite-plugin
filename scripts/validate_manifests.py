#!/usr/bin/env python3
"""Validate plugin manifest structure, paths, size and version consistency.

Standard library only; image decoding and dimensions require platform validation.

Usage:
  python3 scripts/validate_manifests.py            # structure + version consistency
  python3 scripts/validate_manifests.py --tag v0.2.1  # also require the tag to match
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent

MCP_URL = "https://mcp.robowrite.ai/mcp"
# Clients name the remote endpoint differently (Gemini CLI uses `httpUrl`).
MCP_URL_KEYS = ("url", "httpUrl", "serverUrl")
# New installed connections request one disclosed discovery/content consent.
# Old grants stay pinned; no manifest may request publication implicitly.
CONNECTION_SCOPES = frozenset({
    "robowrite:organizations:read", "robowrite:content:all_orgs", "offline_access"
})
STRING_SCOPE_MANIFEST = ".mcp.json"
STATIC_SCOPE_PATHS = {
    STRING_SCOPE_MANIFEST: ("mcpServers", "robowrite", "oauth", "scopes"),
    "mcp.json": ("mcpServers", "robowrite", "auth", "scopes"),
    "gemini-extension.json": ("mcpServers", "robowrite", "oauth", "scopes"),
}

REGISTRY_NAME = "ai.robowrite/mcp"
OPENAI_MCP_FILE = "mcp.codex.json"
OPENAI_APP_ID = "asdk_app_6af5d3adb07c8191b49b773cc82b6c7c"
REGISTRY_DESCRIPTION_MAX = 100
OPENAI_TEXT_LIMITS = {
    "displayName": 30,
    "shortDescription": 30,
    "longDescription": 4000,
    "developerName": 80,
    "category": None,
}
OPENAI_LISTING_URLS = (
    "websiteURL", "supportURL", "privacyPolicyURL", "termsOfServiceURL"
)
OPENAI_REQUIRED_ICONS = ("logo", "composerIcon")
OPENAI_OPTIONAL_ICONS = ("logoDark", "composerIconDark")
OPENAI_ICON_MAX_BYTES = 5 * 1024 * 1024
OPENAI_CATEGORIES = {
    "Productivity", "Creativity", "Developer Tools", "Business & Operations",
    "Data & Analytics", "Communication", "Education & Research", "Security",
    "Finance", "Healthcare", "Travel", "Entertainment", "Other",
}


def single_line(value: str) -> bool:
    return not any(char in value for char in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def supported_text(value: str, *, multiline: bool = False) -> bool:
    """Reject documented controls without excluding language/emoji joiners."""
    return all(
        (multiline and char in "\r\n")
        or unicodedata.category(char) not in {"Cc", "Cs", "Zl", "Zp"}
        for char in value
    )


def has_text_content(value: str) -> bool:
    """Keep joiners in text, but do not count formatting alone as content."""
    return any(not char.isspace() and unicodedata.category(char) != "Cf" for char in value)


def valid_url_host(host: str, *, bracketed: bool = False) -> bool:
    """Check host syntax only; preserve IDNA, escaped reg-names and IPs."""
    try:
        decoded = unquote(host, errors="strict")
        if not decoded or not supported_text(decoded) or any(char.isspace() for char in decoded):
            return False
        if bracketed:
            ipaddress.IPv6Address(decoded)
            return True
        ascii_host = decoded.encode("idna").decode("ascii")
        # RFC3986 reg-name characters after percent-decoding and IDNA.
        return re.fullmatch(r"[A-Za-z0-9._~!$&'()*+,;=-]+", ascii_host) is not None
    except (ValueError, UnicodeError):
        return False


def contains_mcp_mention(value: str) -> bool:
    """Ignore valid bounded HTTP(S) URL spans, but retain neighboring text."""
    def ordinary_url(match: re.Match) -> str:
        candidate = match.group(0)
        suffix = ""
        # Apostrophes are URI sub-delimiters. Only treat one as a closing
        # quote when the URL has an explicit single-quote opener.
        if match.start() and value[match.start() - 1] == "'" and "'" in candidate:
            candidate, suffix = candidate.split("'", 1)
            suffix = "'" + suffix
        try:
            url = urlsplit(candidate)
            port = url.port
            if (
                url.scheme in {"http", "https"} and url.hostname
                and (port is None or 0 <= port <= 65535)
                and supported_text(candidate) and "\\" not in candidate
                and valid_url_host(url.hostname, bracketed=":" in url.hostname)
            ):
                return suffix
        except (ValueError, UnicodeError):
            pass
        return match.group(0)

    # Square brackets are allowed only around an IP literal, not as trailing
    # Markdown delimiters; parentheses, angle brackets, double quotes and
    # backticks also end the span. Unquoted apostrophes remain valid URI text.
    text = re.sub(r'\bhttps?://(?:\[[^\]\s<>()"`]+\]|[^\s<>()\[\]{}"`]+)[^\s<>()\[\]{}"`]*', ordinary_url, value, flags=re.IGNORECASE)
    return re.search(r"(?<![\w@])@\w[\w.-]*", text) is not None

# Every file that carries the release version. They must all agree.
VERSIONED = [
    "server.json",
    ".antigravity-plugin/plugin.json",
    ".claude-plugin/plugin.json",
    ".codex-plugin/plugin.json",
    ".cursor-plugin/plugin.json",
    ".grok-plugin/plugin.json",
    "gemini-extension.json",
]

# JSON files that must parse, whether or not they carry a version.
JSON_FILES = VERSIONED + [
    "preview/openai-app.json",
    ".mcp.json",
    "mcp.json",
    "mcp_config.json",
    OPENAI_MCP_FILE,
    "mcp.grok.json",
    ".agents/plugins/marketplace.json",
    ".claude-plugin/marketplace.json",
]

SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
# Anything that looks like a credential has no place in a public plugin repo.
SECRET_KEYS = re.compile(
    r"secret|password|api[_-]?key|private[_-]?key|bearer|"
    r"(?:access|refresh|session|id|auth)[_-]?token|^token$",
    re.I,
)

errors: list[str] = []


def fail(message: str) -> None:
    errors.append(message)


def load(relative: str):
    path = ROOT / relative
    if not path.is_file():
        fail(f"{relative}: missing")
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        fail(f"{relative}: invalid JSON ({exc})")
        return None


def walk(node, relative: str, trail: str = "") -> None:
    """Check every MCP URL and reject credential-looking keys."""
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{trail}.{key}" if trail else key
            if SECRET_KEYS.search(key):
                fail(f"{relative}: credential-like key `{here}`")
            if (
                key in MCP_URL_KEYS
                and isinstance(value, str)
                and value != MCP_URL
                and (here.startswith("mcpServers.") or "/api/mcp" in value)
            ):
                fail(f"{relative}: `{here}` is {value}, expected {MCP_URL}")
            walk(value, relative, here)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            walk(value, relative, f"{trail}[{index}]")


def check_connection_scopes(relative: str, manifest: dict) -> None:
    """Keep shipped static connections on the reviewed consent bundle."""
    path = STATIC_SCOPE_PATHS.get(relative)
    if path is None:
        return
    value = manifest
    for key in path:
        value = value.get(key) if isinstance(value, dict) else None
    expected_type = str if relative == STRING_SCOPE_MANIFEST else list
    if not isinstance(value, expected_type):
        fail(f"{relative}: scopes must use the client's {expected_type.__name__} format")
        return
    scopes = value.split() if isinstance(value, str) else value
    if (
        not isinstance(scopes, list)
        or not all(isinstance(scope, str) for scope in scopes)
        or len(scopes) != len(CONNECTION_SCOPES)
        or frozenset(scopes) != CONNECTION_SCOPES
    ):
        fail(f"{relative}: scopes must request only combined workspace discovery/content and offline access")


def check_references(relative: str, manifest: dict) -> None:
    """Relative paths named by a plugin manifest must exist."""
    if relative == ".claude-plugin/plugin.json":
        value = manifest.get("icon")
        icon = Path(value) if isinstance(value, str) else None
        if (
            icon is None or icon.parent != Path("assets") or icon.suffix.lower() != ".png"
            or (ROOT / "assets").is_symlink() or (ROOT / icon).is_symlink() or not (ROOT / icon).is_file()
        ):
            fail(f"{relative}: icon must reference an included PNG file in assets/")
    references = [(key, manifest.get(key)) for key in ("mcpServers", "apps", "logo", "skills")]
    interface = manifest.get("interface")
    if isinstance(interface, dict):
        references.extend(
            (f"interface.{key}", interface.get(key))
            for key in (*OPENAI_REQUIRED_ICONS, "logoDark", "composerIconDark")
        )
    for key, value in references:
        if isinstance(value, str) and not value.startswith(("http://", "https://")):
            if not (ROOT / value).exists():
                fail(f"{relative}: `{key}` points at missing path {value}")


def check_openai_registered_app(manifest: dict, registered: dict | None) -> None:
    """Validate the direct submission connection and the registered preview mapping."""
    if manifest.get("mcpServers") != f"./{OPENAI_MCP_FILE}":
        fail(f".codex-plugin/plugin.json: mcpServers must reference ./{OPENAI_MCP_FILE}")
    extensions = manifest.get("extensions")
    extension = extensions.get("com.openai") if isinstance(extensions, dict) else None
    if "apps" in manifest or (isinstance(extension, dict) and "apps" in extension):
        fail(".codex-plugin/plugin.json: apps are preview-only; submission must declare the MCP URL")
    if registered != {"apps": {"robowrite": {"id": OPENAI_APP_ID}}}:
        fail("preview/openai-app.json: must map only robowrite to the publisher-owned OpenAI app")


def check_openai_metadata(relative: str, manifest: dict) -> None:
    """Check listing fields and asset paths/sizes, without decoding images."""
    interface = manifest.get("interface")
    if not isinstance(interface, dict):
        fail(f"{relative}: interface must be an object")
        return
    for key, limit in OPENAI_TEXT_LIMITS.items():
        value = interface.get(key)
        if not isinstance(value, str) or not has_text_content(value):
            fail(f"{relative}: interface.{key} is required")
        elif limit is not None and len(value) > limit:
            fail(f"{relative}: interface.{key} exceeds {limit} characters")
        elif key != "longDescription" and not single_line(value):
            fail(f"{relative}: interface.{key} must fit on one line")
        elif not supported_text(value, multiline=key == "longDescription"):
            fail(f"{relative}: interface.{key} contains unsupported control characters")
    if isinstance(interface.get("category"), str) and interface["category"] not in OPENAI_CATEGORIES:
        fail(f"{relative}: interface.category must be a supported directory category")
    for key in OPENAI_LISTING_URLS:
        value = interface.get(key)
        try:
            url = urlsplit(value) if isinstance(value, str) else None
            port = url.port if url else None
            valid = bool(
                url and url.scheme == "https" and url.hostname
                and supported_text(value) and not any(char.isspace() for char in value)
                and "\\" not in value
                and valid_url_host(url.hostname, bracketed=url.netloc.startswith("["))
                and (port is None or 0 <= port <= 65535)
                and url.username is None and url.password is None
                and len(value) <= 1024
            )
        except ValueError:
            valid = False
        if not valid:
            fail(f"{relative}: interface.{key} must be a public HTTPS URL")
    capabilities = interface.get("capabilities")
    if (
        not isinstance(capabilities, list) or len(capabilities) > 20
        or any(not isinstance(value, str) or not has_text_content(value) or len(value) > 120 or not single_line(value) or not supported_text(value)
               for value in capabilities)
    ):
        fail(f"{relative}: interface.capabilities must contain at most 20 nonempty labels of 120 characters")
    for key in (*OPENAI_REQUIRED_ICONS, *OPENAI_OPTIONAL_ICONS):
        if key in OPENAI_OPTIONAL_ICONS and key not in interface:
            continue
        value = interface.get(key)
        if (
            not isinstance(value, str) or not value.startswith("./")
            or ".." in Path(value).parts
            or Path(value).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp", ".svg"}
            or not (ROOT / value).resolve().is_relative_to(ROOT.resolve())
            or not (ROOT / value).is_file()
        ):
            fail(f"{relative}: interface.{key} must reference an included asset")
        elif (ROOT / value).stat().st_size > OPENAI_ICON_MAX_BYTES:
            fail(f"{relative}: interface.{key} must not exceed 5 MiB")
    prompts = interface.get("defaultPrompt", [])
    if isinstance(prompts, str):
        prompts = [prompts]
    if (
        not isinstance(prompts, list) or len(prompts) > 3
        or any(not isinstance(value, str) or not has_text_content(value) or len(value) > 128 or not single_line(value) or not supported_text(value)
               for value in prompts)
    ):
        fail(f"{relative}: interface.defaultPrompt allows up to three nonempty prompts of 128 characters")
    elif len({" ".join(unicodedata.normalize("NFKC", value).split()) for value in prompts}) != len(prompts):
        fail(f"{relative}: interface.defaultPrompt must be unique after Unicode and whitespace normalization")
    elif any(contains_mcp_mention(value) for value in prompts):
        fail(f"{relative}: interface.defaultPrompt must not contain MCP server @mentions")
    extensions = manifest.get("extensions", {})
    openai = extensions.get("com.openai", {}) if isinstance(extensions, dict) else {}
    if isinstance(openai, dict) and "onboardingSkill" in openai:
        value = openai["onboardingSkill"]
        if (
            not isinstance(value, str) or not value.startswith("./skills/")
            or ".." in Path(value).parts
            or (ROOT / value).resolve().parent.parent != (ROOT / "skills").resolve()
            or not (ROOT / value).is_file() or Path(value).name != "SKILL.md"
        ):
            fail(f"{relative}: onboardingSkill must reference an included skill")


def check_skills() -> None:
    skills = sorted((ROOT / "skills").glob("*/SKILL.md"))
    if not skills:
        fail("skills/: no SKILL.md found")
    for skill in skills:
        relative = skill.relative_to(ROOT).as_posix()
        text = skill.read_text(encoding="utf-8")
        match = re.match(r"^---\n(.*?)\n---\n", text, re.S)
        if not match:
            fail(f"{relative}: missing YAML frontmatter")
            continue
        fields = dict(
            line.split(":", 1) for line in match.group(1).splitlines() if ":" in line
        )
        name = fields.get("name", "").strip()
        if name != skill.parent.name:
            fail(f"{relative}: frontmatter name `{name}` != directory `{skill.parent.name}`")
        if not fields.get("description", "").strip():
            fail(f"{relative}: frontmatter description is empty")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", help="release tag (vX.Y.Z) that every version must match")
    args = parser.parse_args()

    manifests = {relative: load(relative) for relative in JSON_FILES}

    versions: dict[str, str] = {}
    for relative, manifest in manifests.items():
        if manifest is None:
            continue
        walk(manifest, relative)
        check_connection_scopes(relative, manifest)
        if relative in VERSIONED:
            version = manifest.get("version")
            if not isinstance(version, str) or not SEMVER.match(version):
                fail(f"{relative}: version `{version}` is not X.Y.Z")
            else:
                versions[relative] = version
        if relative.endswith("plugin.json"):
            check_references(relative, manifest)
        if relative == ".codex-plugin/plugin.json":
            check_openai_metadata(relative, manifest)
            check_openai_registered_app(manifest, manifests.get("preview/openai-app.json"))

    if len(set(versions.values())) > 1:
        detail = ", ".join(f"{path}={version}" for path, version in versions.items())
        fail(f"version mismatch: {detail}")

    if args.tag:
        expected = args.tag.removeprefix("v")
        for relative, version in versions.items():
            if version != expected:
                fail(f"{relative}: version {version} does not match tag {args.tag}")

    server = manifests.get("server.json")
    if server:
        if server.get("name") != REGISTRY_NAME:
            fail(f"server.json: name must be {REGISTRY_NAME}")
        description = server.get("description", "")
        if not 1 <= len(description) <= REGISTRY_DESCRIPTION_MAX:
            fail(
                f"server.json: description is {len(description)} chars, "
                f"registry allows 1-{REGISTRY_DESCRIPTION_MAX}"
            )
        remotes = [remote.get("url") for remote in server.get("remotes", [])]
        if remotes != [MCP_URL]:
            fail(f"server.json: remotes must be exactly [{MCP_URL}], got {remotes}")

    check_skills()

    if errors:
        for message in errors:
            print(f"::error::{message}" if os.environ.get("GITHUB_ACTIONS") else f"FAIL {message}")
        return 1

    version = next(iter(versions.values()), "?")
    print(f"OK {len(JSON_FILES)} manifests valid, version {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

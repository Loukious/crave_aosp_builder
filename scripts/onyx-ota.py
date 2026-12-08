#!/usr/bin/env python3
"""Stage, verify and publish a completed local Onyx OTA."""

import argparse
import base64
from datetime import date, datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import BadZipFile, ZipFile


REPO = "Loukious/crdroid_onyx_patches"
BRANCHES = ("evolution-cnb-onyx618", "evolution-cnb")
FEED = "ota/onyx.json"
CHANGELOG = "changelogs/onyx.txt"
FORUM = "https://github.com/Loukious/crave_aosp_builder/discussions"
PROJECT = "onyx-evox-loukious"
DOWNLOAD_BASE = f"https://downloads.sourceforge.net/project/{PROJECT}/"
STAGING_ROOT = Path.home() / "Android/onyx-ota-staging"
BUILD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}")
SHA256 = re.compile(r"[0-9a-f]{64}")
ZIP_NAME = re.compile(
    r"EvolutionX-(?P<android>[0-9]+(?:\.[0-9]+)+)-(?P<day>[0-9]{8})-onyx-"
    r"(?P<version>[0-9][A-Za-z0-9._-]*?)-Unofficial(?:-[A-Za-z0-9._-]+)?\.zip"
)
HEADING = re.compile(r"^(\d{4}-\d{2}-\d{2}) \([^\n]+\)$", re.MULTILINE)


def root():
    return Path(os.environ.get("ONYX_OTA_STAGING_ROOT") or STAGING_ROOT).resolve()


def bundle_path(build_id):
    if not BUILD_ID.fullmatch(build_id):
        raise ValueError("Invalid build ID")
    directory = root() / build_id
    if directory.is_symlink():
        raise ValueError("A staged build must be a directory under the staging root")
    return directory


def product_at(directory):
    products = json.loads((directory / "onyx.json").read_text())["response"]
    if not isinstance(products, list) or len(products) != 1:
        raise ValueError("Expected one item in generated Onyx product metadata")
    product = products[0]
    name = product["filename"]
    match = ZIP_NAME.fullmatch(name)
    if not match or product["version"] != match["version"]:
        raise ValueError("The generated metadata does not name an Onyx OTA for its version")
    return product, match


def file_stamp(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def verify_bundle(directory, expected_sha):
    if not SHA256.fullmatch(expected_sha):
        raise ValueError("Expected a lowercase SHA-256 digest")
    if (directory / "build.exit").read_text().strip() != "0":
        raise ValueError("The local ROM build did not complete successfully")
    kernel = json.loads((directory / "onyx-source-build.json").read_text())
    if (kernel["feature_validation"]["status"] != "PASS"
            or not re.fullmatch(r"[0-9a-f]{40}", kernel["source"]["revision"])
            or not kernel["kernel_release"] or not kernel["variant"]["id"]):
        raise ValueError("The kernel build receipt is incomplete or failed validation")

    product, match = product_at(directory)
    path = directory / product["filename"]
    if path.is_symlink() or not path.is_file():
        raise ValueError("The OTA ZIP must be a regular file in the staged bundle")
    stamp = file_stamp(path)
    if (stamp[2] != product["size"] or product["sha256"] != expected_sha
            or product["buildtype"] not in ("user", "userdebug", "eng")):
        raise ValueError("The staged ZIP differs from the expected product metadata")
    expected_checksum = f"{expected_sha}  {path.name}\n"
    if (directory / (path.name + ".sha256sum")).read_text() != expected_checksum:
        raise ValueError("Staged checksum file differs from the expected ZIP checksum")
    digest = hashlib.sha256()
    md5 = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as archive:
        for chunk in iter(lambda: archive.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
            md5.update(chunk)
    if digest.hexdigest() != expected_sha or md5.hexdigest() != product["md5"]:
        raise ValueError("The staged ZIP failed its checksum verification")

    with ZipFile(path) as archive:
        archive.getinfo("payload.bin")
        archive.getinfo("payload_properties.txt")
        metadata = dict(line.split("=", 1) for line in
                        archive.read("META-INF/com/android/metadata").decode().splitlines())
    if (metadata["pre-device"] != "onyx" or metadata["ota-type"] != "AB"
            or int(metadata["post-timestamp"]) != product["timestamp"]
            or product["timestamp"] <= 0 or int(metadata["post-sdk-level"]) <= 0):
        raise ValueError("The ZIP metadata does not match the Onyx A/B build")
    patch_level = date.fromisoformat(metadata["post-security-patch-level"]).isoformat()
    day = datetime.strptime(match["day"], "%Y%m%d").date().isoformat()
    notes = (directory / "changelog.txt").read_text().strip()
    if not notes or HEADING.search(notes):
        raise ValueError("Provide changelog text without a dated OTA heading")
    if stamp != file_stamp(path):
        raise ValueError("The staged ZIP changed during verification")

    item = {key: product[key] for key in
            ("filename", "size", "sha256", "timestamp", "version", "buildtype", "md5")}
    item.update(
        maintainer="Loukious", oem="Xiaomi", device="POCO F7",
        download=DOWNLOAD_BASE + path.name, forum=FORUM,
        firmware=f"https://sourceforge.net/projects/{PROJECT}/files/",
        paypal="https://buymeacoffee.com/loukious", github="Loukious",
        os_sdk_level=int(metadata["post-sdk-level"]), os_patch_level=patch_level,
    )
    return {"zip": str(path), "stamp": stamp, "item": item, "day": day,
            "android": match["android"], "notes": notes}


def stage(args):
    destination = bundle_path(args.build_id or args.build_dir.name)
    if destination.exists():
        raise ValueError("This build ID is already staged")
    product, _ = product_at(args.product_out)
    name, sha = product["filename"], product["sha256"]
    source_checksum = (args.product_out / (name + ".sha256sum")).read_text().split()
    if source_checksum != [sha, name]:
        raise ValueError("The generated checksum and product metadata differ")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".onyx-ota-", dir=destination.parent) as temporary:
        candidate = Path(temporary) / destination.name
        candidate.mkdir(mode=0o700)
        for source, target in (
            (args.build_dir / "build.exit", "build.exit"),
            (args.product_out / "onyx.json", "onyx.json"),
            (args.product_out / "obj/KERNEL_OBJ/onyx-source-build.json", "onyx-source-build.json"),
            (args.changelog, "changelog.txt"),
        ):
            shutil.copyfile(source, candidate / target)
        subprocess.run(["cp", "--reflink=auto", "--", args.product_out / name, candidate / name],
                       check=True)
        (candidate / (name + ".sha256sum")).write_text(f"{sha}  {name}\n")
        verify_bundle(candidate, sha)
        candidate.rename(destination)
    print(json.dumps({"build_id": destination.name, "sha256": sha}))


class GitHubError(RuntimeError):
    def __init__(self, status, method, path):
        self.status = status
        super().__init__(f"GitHub API {method} {path} failed with HTTP {status}")


def api(token, method, path, data=None):
    request = Request(
        f"https://api.github.com/{path}", method=method,
        data=None if data is None else json.dumps(data).encode(),
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "X-GitHub-Api-Version": "2022-11-28"},
    )
    try:
        with urlopen(request, timeout=25) as response:
            return json.load(response)
    except HTTPError as error:
        raise GitHubError(error.code, method, path) from None


def feed_update(previous, item):
    feed = json.loads(previous)
    history = feed["response"]
    if not isinstance(history, list) or any(
            not isinstance(entry, dict) or type(entry.get("timestamp")) is not int
            for entry in history):
        raise ValueError("Unexpected existing OTA feed structure")
    for entry in history:
        if entry.get("filename") == item["filename"]:
            if entry.get("sha256") != item["sha256"]:
                raise ValueError(f"Filename already published with a different checksum: {item['filename']}")
            item = {**entry, **item}
    retained = [entry for entry in history if entry.get("filename") != item["filename"]]
    feed["response"] = sorted([item, *retained], key=lambda entry: entry["timestamp"], reverse=True)
    return json.dumps(feed, indent=2, ensure_ascii=False) + "\n"


def changelog_update(previous, state):
    day, version = state["day"], state["item"]["version"]
    title = f"Evolution X {state['android']} — POCO F7 (onyx) — unofficial builds by Loukious"
    heading = f"{day} ({version})"
    if previous.startswith("Evolution X 16.0 — POCO F7 (onyx) — unofficial builds by Loukious\n"):
        previous = title + previous[previous.index("\n"):]
    entry = f"{heading}\n{state['notes']}\n\n"
    headings = list(HEADING.finditer(previous))
    for index, match in enumerate(headings):
        if match.group() == heading:
            end = headings[index + 1].start() if index + 1 < len(headings) else len(previous)
            if previous[match.start():end].rstrip() == entry.rstrip():
                return previous
            return previous[:match.start()] + entry + previous[end:]
    start = next((m.start() for m in headings if m[1] <= day), len(previous))
    prefix = previous[:start].rstrip() or f"{title}\n{FORUM}"
    return prefix + "\n\n" + entry + previous[start:]


def branch_updates(token, branch, state, publish):
    ref = f"repos/{REPO}/git/ref/heads/{branch}"
    for attempt in range(4):
        base = api(token, "GET", ref)["object"]["sha"]
        changes = {}
        for path, transform in ((FEED, lambda old: feed_update(old, state["item"])),
                                (CHANGELOG, lambda old: changelog_update(old, state))):
            file = api(token, "GET", f"repos/{REPO}/contents/{path}?ref={base}")
            if file["encoding"] != "base64":
                raise ValueError(f"Unsupported GitHub file encoding: {path}")
            previous = base64.b64decode(file["content"]).decode()
            updated = transform(previous)
            if previous != updated:
                changes[path] = updated
        if not changes:
            print(f"{branch}: OTA and changelog already current")
            return
        if not publish:
            print(f"{branch}: would update {', '.join(changes)}")
            return
        entries = []
        for path, content in changes.items():
            blob = api(token, "POST", f"repos/{REPO}/git/blobs", {
                "content": base64.b64encode(content.encode()).decode(), "encoding": "base64",
            })
            entries.append({"path": path, "mode": "100644", "type": "blob", "sha": blob["sha"]})
        original = api(token, "GET", f"repos/{REPO}/git/commits/{base}")
        tree = api(token, "POST", f"repos/{REPO}/git/trees",
                   {"base_tree": original["tree"]["sha"], "tree": entries})
        identity = {"name": "onyx-ci", "email": "ci@users.noreply.github.com"}
        published = api(token, "POST", f"repos/{REPO}/git/commits", {
            "message": f"ota: onyx local build {state['day']} ({state['item']['version']})",
            "tree": tree["sha"], "parents": [base], "author": identity, "committer": identity,
        })
        try:
            api(token, "PATCH", ref.replace("/git/ref/", "/git/refs/"),
                {"sha": published["sha"], "force": False})
        except GitHubError as error:
            if error.status not in (409, 422) or attempt == 3:
                raise
            time.sleep(attempt + 1)
            continue
        print(f"Published {branch}: https://github.com/{REPO}/commit/{published['sha']}")
        return


def sourceforge_status(item):
    def probe(suffix, method, read):
        try:
            with urlopen(Request(item["download"] + suffix, method=method), timeout=25) as response:
                return read(response)
        except HTTPError as error:
            if error.code == 404:
                return None
            raise

    length = probe("", "HEAD", lambda r: int(r.headers["Content-Length"]))
    checksum = probe(".sha256sum", "GET", lambda r: r.read(512).decode().split())
    if length is not None and length != item["size"]:
        raise ValueError("SourceForge already has a ZIP with a different size")
    if checksum is not None and checksum != [item["sha256"], item["filename"]]:
        raise ValueError("SourceForge already has a different checksum")
    return length is not None, checksum is not None


def upload(state):
    item = state["item"]
    has_zip, has_checksum = sourceforge_status(item)
    if has_zip and has_checksum:
        print(f"Verified existing SourceForge upload: {item['download']}")
        return
    if has_zip:
        raise ValueError("A SourceForge ZIP already exists without a published checksum")

    if os.environ["SF_PROJECT"] != PROJECT or not os.environ["SF_USER"] or not os.environ["SF_SSH_KEY"]:
        raise ValueError("SourceForge credentials for the Onyx project are required")
    path = Path(state["zip"])
    if file_stamp(path) != state["stamp"]:
        raise ValueError("The staged ZIP changed before upload")

    def quote(value):
        value = str(value)
        if "\n" in value or "\r" in value:
            raise ValueError("SourceForge upload paths cannot contain newlines")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

    destination = f"/home/frs/project/{PROJECT}/{path.name}"
    checksum = destination + ".sha256sum"
    zip_temp = destination + ".uploading"
    sha_temp = checksum + ".uploading"
    with tempfile.TemporaryDirectory(prefix="onyx-ota-sftp-") as directory:
        key, hosts, batch, sums = (Path(directory) / name for name in ("key", "hosts", "batch", "sums"))
        key.write_text(os.environ["SF_SSH_KEY"].rstrip() + "\n")
        key.chmod(0o600)
        hosts.write_text("frs.sourceforge.net ssh-ed25519 "
                         "AAAAC3NzaC1lZDI1NTE5AAAAIOQD35Ujalhh+JJkPvMckDlhu4dS7WH6NsOJ15iGCJLC\n")
        sums.write_text(f"{item['sha256']}  {path.name}\n")

        def transfer(commands):
            batch.write_text("\n".join(commands) + "\n")
            subprocess.run([
                "sftp", "-b", batch, "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={hosts}", "-o", "ConnectTimeout=25",
                "-o", "ServerAliveInterval=30", "-i", key,
                f"{os.environ['SF_USER']}@frs.sourceforge.net",
            ], check=True)

        uploads = [f"put {quote(path)} {quote(zip_temp)}"]
        promotions = []
        if not has_checksum:
            uploads.append(f"put {quote(sums)} {quote(sha_temp)}")
            promotions.append(f"rename {quote(sha_temp)} {quote(checksum)}")
        transfer(uploads)
        if file_stamp(path) != state["stamp"]:
            raise ValueError("The staged ZIP changed during upload")
        transfer([*promotions, f"rename {quote(zip_temp)} {quote(destination)}"])

    for attempt in range(8):
        if all(sourceforge_status(item)):
            print(f"Verified SourceForge upload: {item['download']}")
            return
        if attempt < 7:
            time.sleep(15)
    raise RuntimeError("The SourceForge mirror did not expose both uploaded files")


def announce(state):
    item = state["item"]
    tag = f"onyx-{state['day'].replace('-', '')}-{item['version']}-local"
    title = f"Evolution X {state['android']} ({item['version']}) — POCO F7 — {state['day']}"
    body = ("Unofficial Evolution X build for the POCO F7 (onyx).\n\n"
            f"### Changelog\n\n{state['notes']}\n\n"
            f"### Download\n\n[Full OTA ZIP on SourceForge]({item['download']})\n\n"
            f"SHA-256 `{item['sha256']}`\n")
    repo = os.environ["GITHUB_REPOSITORY"]
    asset = item["filename"] + ".sha256sum"
    expected = f"{item['sha256']}  {item['filename']}\n"
    with tempfile.TemporaryDirectory(prefix="onyx-release-") as temporary:
        directory = Path(temporary)
        notes = directory / "notes.md"
        checksum = directory / asset
        notes.write_text(body)
        checksum.write_text(expected)
        existing = subprocess.run(["gh", "release", "view", tag, "-R", repo,
                                   "--json", "assets,body,isDraft,tagName"],
                                  capture_output=True, text=True)
        if existing.returncode:
            subprocess.run(["gh", "release", "create", tag, "-R", repo,
                            "--target", os.environ["GITHUB_SHA"], "--title", title,
                            "--notes-file", notes, checksum], check=True)
            return
        release = json.loads(existing.stdout)
        if release["body"].strip() != body.strip():
            raise ValueError(f"Release {tag} already exists with different notes or download")
        if any(entry["name"] == asset for entry in release["assets"]):
            downloaded = subprocess.check_output(["gh", "release", "download", tag, "-R", repo,
                                                  "--pattern", asset, "--output", "-"], text=True)
            if downloaded != expected:
                raise ValueError(f"Release {tag} already has a different checksum")
        else:
            subprocess.run(["gh", "release", "upload", tag, "-R", repo, checksum], check=True)
        if release["isDraft"]:
            subprocess.run(["gh", "release", "edit", tag, "-R", repo, "--draft=false"], check=True)
        print(f"Verified release: https://github.com/{repo}/releases/tag/{tag}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    staging = commands.add_parser("stage")
    staging.add_argument("--product-out", type=Path, required=True)
    staging.add_argument("--build-dir", type=Path, required=True)
    staging.add_argument("--changelog", type=Path, required=True)
    staging.add_argument("--build-id")
    verify = commands.add_parser("verify")
    verify.add_argument("--build-id", required=True)
    verify.add_argument("--sha256", required=True)
    verify.add_argument("--state", type=Path, required=True)
    for verb in ("preview", "upload", "publish", "announce"):
        commands.add_parser(verb).add_argument("--state", type=Path, required=True)
    args = parser.parse_args()

    if args.command == "stage":
        stage(args)
    elif args.command == "verify":
        state = verify_bundle(bundle_path(args.build_id), args.sha256)
        args.state.write_text(json.dumps(state) + "\n")
        print(f"Verified {state['item']['filename']} ({state['item']['size']} bytes)")
    else:
        state = json.loads(args.state.read_text())
        if args.command == "upload":
            upload(state)
        elif args.command == "announce":
            announce(state)
        else:
            token = os.environ.get("PATCHES_TOKEN")
            if not token:
                raise ValueError("PATCHES_TOKEN is required for the OTA feeds")
            for branch in BRANCHES:
                branch_updates(token, branch, state, publish=args.command == "publish")


if __name__ == "__main__":
    try:
        main()
    except (BadZipFile, KeyError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None

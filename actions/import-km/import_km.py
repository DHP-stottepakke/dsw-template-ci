#!/usr/bin/env python3
"""Import knowledge model bundles into a DSW instance.

Sources, in this order:
  1. local .km files (paths/globs, relative to the working directory)
  2. .km URLs
  3. the DSW registry: packages named in template.json allowedPackages[].id,
     newest version within [minVersion, maxVersion] (needs a registry token)

Failures for explicit files/URLs are fatal; registry problems only warn,
because the KMs are not needed to upload a template.

Configuration comes from environment variables (see action.yml).
Standard library only.
"""
from __future__ import annotations

import glob
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f'::warning::{msg}', flush=True)


def error(msg: str) -> None:
    print(f'::error::{msg}', flush=True)


def lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip() and not line.strip().startswith('#')]


def http(method: str, url: str, *, data: bytes | None = None,
         headers: dict[str, str] | None = None, timeout: int = 300) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(), resp.headers.get('Content-Type', '')


def package_key(pkg_id: str) -> str:
    """Package id without a trailing ':<version>' so 'org.km' and 'org.km:1.2.0' compare equal."""
    head, sep, tail = pkg_id.rpartition(':')
    if sep and version_key(tail):
        return head
    return pkg_id


def version_key(version: str) -> tuple[int, ...]:
    try:
        return tuple(int(p) for p in version.split('.'))
    except ValueError:
        return ()


class Dsw:
    def __init__(self, api_url: str, token: str):
        self.api_url = api_url.rstrip('/')
        self.token = token

    def import_bundle(self, content: bytes, filename: str):
        boundary = uuid.uuid4().hex
        body = b''.join([
            f'--{boundary}\r\n'.encode(),
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'.encode(),
            b'Content-Type: application/octet-stream\r\n\r\n',
            content,
            f'\r\n--{boundary}--\r\n'.encode(),
        ])
        url = f'{self.api_url}/knowledge-model-packages/bundle?tenant=true'
        try:
            _, resp, _ = http('POST', url, data=body, headers={
                'Authorization': f'Bearer {self.token}',
                'Content-Type': f'multipart/form-data; boundary={boundary}',
            })
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors='replace')[:2000]
            raise RuntimeError(f'DSW rejected {filename}: HTTP {e.code}: {detail}') from e
        try:
            return json.loads(resp)
        except ValueError:
            return None


def import_content(dsw: Dsw, content: bytes, name: str, imported: set[str]) -> None:
    result = dsw.import_bundle(content, name)
    # One package object, or a list when the server reports the whole parent chain.
    items = result if isinstance(result, list) else [result]
    coords = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get('id'), str):
            imported.add(package_key(item['id']))
            ver = item.get('version')
            coords.append(item['id'] if not ver or item['id'] != package_key(item['id']) else f'{item["id"]}:{ver}')
    log(f'Imported {name}: {", ".join(coords) or "(no package info in response)"}')


def import_files(dsw: Dsw, patterns: list[str], imported: set[str]) -> None:
    for pattern in patterns:
        matches = sorted(glob.glob(pattern, recursive=True))
        if not matches:
            raise RuntimeError(f'km-files pattern matched nothing: {pattern}')
        for path in matches:
            p = pathlib.Path(path)
            import_content(dsw, p.read_bytes(), p.name, imported)


def import_urls(dsw: Dsw, urls: list[str], imported: set[str]) -> None:
    for url in urls:
        try:
            _, content, _ = http('GET', url)
        except OSError as e:
            raise RuntimeError(f'Could not download {url}: {e}') from e
        name = pathlib.PurePosixPath(urllib.parse.urlparse(url).path).name or 'bundle.km'
        import_content(dsw, content, name, imported)


def allowed_packages(template_dir: str) -> list[dict]:
    data = json.loads((pathlib.Path(template_dir) / 'template.json').read_text(encoding='utf-8'))
    return [ap for ap in (data.get('allowedPackages') or []) if isinstance(ap, dict) and ap.get('id')]


def pick_version(packages: list[dict], pkg_id: str, min_v: str | None, max_v: str | None) -> str | None:
    candidates = []
    for pkg in packages:
        if package_key(pkg.get('id') or '') != package_key(pkg_id) or not version_key(pkg.get('version') or ''):
            continue
        key = version_key(pkg['version'])
        if min_v and key < version_key(min_v):
            continue
        if max_v and key > version_key(max_v):
            continue
        candidates.append(key)
    if not candidates:
        return None
    return '.'.join(str(p) for p in max(candidates))


def fetch_registry_bundle(registry_url: str, token: str, coords: str) -> bytes:
    headers = {'Authorization': f'Bearer {token}'}
    url = f'{registry_url}/knowledge-model-packages/{urllib.parse.quote(coords, safe=":")}/bundle'
    _, body, ctype = http('GET', url, headers=headers)
    # Newer registries answer with a presigned-URL descriptor, older ones with the bundle itself.
    if 'json' in ctype:
        try:
            descriptor = json.loads(body)
        except ValueError:
            descriptor = None
        if isinstance(descriptor, dict) and isinstance(descriptor.get('url'), str):
            _, body, _ = http('GET', descriptor['url'])
    return body


def import_registry(dsw: Dsw, template_dir: str, registry_url: str, token: str,
                    imported: set[str]) -> None:
    patterns = allowed_packages(template_dir)
    wanted = [ap for ap in patterns if package_key(ap['id']) not in imported]
    if not patterns:
        log('allowedPackages has no concrete package id; registry import skipped.')
        return
    if not wanted:
        log('All allowedPackages already imported from files/URLs; registry import skipped.')
        return
    if not token:
        warn('DSW_REGISTRY_TOKEN is not set; skipping registry import of '
             + ', '.join(ap['id'] for ap in wanted))
        return
    registry_url = registry_url.rstrip('/')
    try:
        _, body, _ = http('GET', f'{registry_url}/knowledge-model-packages',
                          headers={'Authorization': f'Bearer {token}'})
        packages = json.loads(body)
        if isinstance(packages, dict):  # paginated form
            packages = packages.get('_embedded', {}).get('knowledgeModelPackages', [])
        packages = [p for p in packages if isinstance(p, dict)]
    except (OSError, ValueError) as e:  # OSError covers URLError, timeouts, resets
        warn(f'Could not list registry packages: {e}')
        return
    for ap in wanted:
        version = pick_version(packages, ap['id'], ap.get('minVersion'), ap.get('maxVersion'))
        if version is None:
            warn(f'{ap["id"]} (minVersion {ap.get("minVersion")}) not found in the registry; skipped. '
                 'Provide it via km-files or km-urls instead.')
            continue
        coords = f'{ap["id"]}:{version}'
        try:
            content = fetch_registry_bundle(registry_url, token, coords)
            import_content(dsw, content, f'{coords}.km', imported)
        except (OSError, ValueError, RuntimeError) as e:
            warn(f'Registry import of {coords} failed: {e}')


def main() -> int:
    env = os.environ
    api_url = env.get('DSW_API_URL', '')
    token = env.get('DSW_API_KEY', '')
    if not api_url or not token:
        error('DSW_API_URL and DSW_API_KEY must be set (run the dsw-up action first)')
        return 1
    dsw = Dsw(api_url, token)
    imported: set[str] = set()
    try:
        import_files(dsw, lines(env.get('KM_FILES', '')), imported)
        import_urls(dsw, lines(env.get('KM_URLS', '')), imported)
    except (RuntimeError, OSError) as e:
        error(str(e))
        return 1
    if env.get('IMPORT_REGISTRY', 'true').lower() == 'true':
        import_registry(dsw, env.get('TEMPLATE_DIR', '.'),
                        env.get('REGISTRY_URL', 'https://api.registry.ds-wizard.org'),
                        env.get('REGISTRY_TOKEN', ''), imported)
    log(f'Knowledge models imported: {", ".join(sorted(imported)) or "none"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
